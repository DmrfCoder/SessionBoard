"""Cross-host Multi-Agent Orchestrator Engine & Live Timeline Splicer.

Coordinates multiple desktop/CLI host workers (`codex`, `claude`, `antigravity`)
under one unified Team Session (`root_session_id`), maintaining persistent per-role
worker sessions, cursor-based delta context sync, sequential pipelines with
`PASS`/`REVISE` review bounce-backs and human confirmation checkpoints, dynamic
`<tower-delegate>` fan-out/handoffs, and direct `@role` user routing.
"""
import concurrent.futures
import logging
import math
import os
from pathlib import Path
import re
import subprocess
import threading
import time
import uuid

import antigravity_followups as antigravity_queue
import antigravity_launch
from app_controls import interrupt_app_turn
from app_native_bridge import AppNativeBridge, relay_health
from app_server_bridge import AppServerBridge, query_app_server, resolve_codex_cli
import claude_launch
import cli_turn_runner
import followup_outbox
import session_hosts

from tatai import identity, paths
from tatai.core import archive_bridge, final_gate, goal_anchor, hook_bridge, teams
from tatai.core.approvals.policy import ASK as TIER_ASK, TURBO as TIER_TURBO
from tatai.core.ids import SESSION_ID_RE, UUID_TEXT
from tatai.core.observed import persist_observed
from tatai.core.permissions import board_approvals, board_permissions
from tatai.core.prompts import image_prompt, with_reply_language
from tatai.core.transcripts import read_raw_host_transcript
from tatai.core.turn_metrics import parse_timestamp_seconds
from tatai.hosts.antigravity import acp as agy_acp
from tatai.hosts.antigravity.app import (
    _bind_antigravity_app_launch,
    direct_bridge_available,
    dispatch_antigravity_sidecar_followup,
    run_direct_agentapi_job,
    schedule_hide_background_conversation,
    wake_antigravity_app,
)
from tatai.hosts.antigravity.state import (
    antigravity_launches,
    antigravity_sidecar,
    antigravity_stops,
    antigravity_waits,
    get_antigravity_transport_mode,
)
from tatai.hosts.antigravity.turns import _use_legacy_agy_cli, launch_antigravity_followup
from tatai.hosts.claude.hooks import mark_claude_stopped
from tatai.hosts.claude.state import claude_stops, claude_waits
from tatai.hosts.claude.turns import launch_claude_followup
from tatai.hosts.codex.projects import codex_project_for
from tatai.hosts.codex.turns import launch_codex_followup

_active_runs_lock = threading.Lock()
_active_stop_events = {}  # root_session_id -> threading.Event
_parallel_state_lock = threading.RLock()
_LOG = logging.getLogger(__name__)

WORKER_STEP_TIMEOUT = 7200.0  # 2h hard ceiling for actively progressing coding/testing steps
WORKER_IDLE_TIMEOUT = 1800.0  # 30m inactivity/stall timeout when zero activity heartbeats arrive
NATIVE_AUTO_RESUME_WINDOW = 1800
NATIVE_AUTO_RESUME_INTERVAL = 3.0
NATIVE_HARNESS_HOSTS = frozenset({'codex', 'antigravity'})
CLI_FALLBACK_NOTICE = '桌面原生未连接，已按主控授权改用命令行'
MAX_WORKER_WAITS = 12
CONVERGENCE_ROLE_CYCLE_LIMIT = 4  # Pause and ask user if the same sub-role is re-dispatched > 4 times in one turn
MAX_PARALLEL_NONWRITE_BATCH = 4
MAX_PARALLEL_WRITE_BATCH = 3
INTRA_TURN_ROTATE_CONTEXT_RATIO = 0.65
INTRA_TURN_ROTATE_FALLBACK_TOKENS = 260_000


class _HarnessUnavailablePause(Exception):
    """Raised when a role explicitly requires desktop native harness (`app`) that is currently offline (Plan A)."""

    def __init__(self, *, role, host, reason, can_fallback_cli=True, requires_sidecar=False):
        super().__init__(reason)
        self.role = role
        self.host = host
        self.reason = reason
        self.can_fallback_cli = bool(can_fallback_cli)
        self.requires_sidecar = requires_sidecar


class TeamBusyError(RuntimeError):
    pass


def is_team_run_active(session_id):
    """True while `session_id` has an active multi-agent orchestration thread running."""
    if not session_id:
        return False
    with _active_runs_lock:
        return session_id in _active_stop_events


def check_native_harness_ready(board, host):
    """Read the native channel status without starting either desktop client."""
    if host == 'codex':
        try:
            detail = relay_health() or {}
        except Exception:
            _LOG.exception('Unable to read the Codex native channel status')
            detail = {}
        status = detail.get('status') or 'disconnected'
        return status == 'ready' and detail.get('app_connected') is True, status, detail
    if host == 'antigravity':
        try:
            direct = direct_bridge_available()
        except Exception:
            _LOG.exception('Unable to read the Antigravity direct bridge status')
            direct = False
        sidecar = antigravity_sidecar(board).is_connected()
        ready = bool(direct or sidecar)
        return ready, 'ready' if ready else 'disconnected', {'direct': direct, 'sidecar': sidecar}
    return False, 'unsupported', {}


def _is_auto_resumable(state, now):
    cp = state.get('checkpoint') or {}
    if not isinstance(cp, dict):
        return False
    until = cp.get('auto_resume_until')
    return (
        state.get('status') == 'paused_checkpoint' and cp.get('kind') == 'harness_unavailable'
        and cp.get('blocked_host') in NATIVE_HARNESS_HOSTS and bool(cp.get('checkpoint_id'))
        and type(until) in (int, float) and math.isfinite(until) and now <= until
    )


def checkpoint_sidecar_missing(root_sid, cp, detail):
    """True when a paused checkpoint still strictly requires the Antigravity App Bridge sidecar.

    Non-root Antigravity worker sub-sessions can switch per-step models by starting a fresh hidden
    Desktop App conversation via `direct_bridge`, so only root-session model overrides still require
    an active sidecar when the direct hub bridge is already connected.
    """
    if not (isinstance(cp, dict) and cp.get('requires_sidecar')):
        return False
    if (detail or {}).get('sidecar'):
        return False
    if cp.get('blocked_host') == 'antigravity' and (detail or {}).get('direct'):
        blocked_role = cp.get('blocked_role_id')
        if blocked_role:
            tinfo = teams.get_team_session(root_sid) or {}
            worker = (tinfo.get('workers') or {}).get(blocked_role)
            if not worker or worker.get('worker_session_id') != root_sid:
                return False
    return True


def _poll_native_resume(board, candidates, previously_ready):
    ready_this_poll = set()
    health = {}
    for sid, cp in candidates.items():
        if time.time() > cp['auto_resume_until'] or is_team_run_active(sid):
            continue
        host = cp['blocked_host']
        if host not in health:
            health[host] = check_native_harness_ready(board, host)
        ready, _, detail = health[host]
        if not ready or checkpoint_sidecar_missing(sid, cp, detail):
            continue
        key = sid, cp['checkpoint_id'], cp['auto_resume_until']
        if key not in previously_ready:
            ready_this_poll.add(key)
            continue
        try:
            start_team_turn(
                board, sid, resume_checkpoint=True, expected_checkpoint_id=cp['checkpoint_id'],
                auto_resume_until=cp['auto_resume_until'], harness_override='app',
            )
        except TeamBusyError:
            # A manual action, expiry or a newer checkpoint won the race.
            pass
        except Exception:
            _LOG.exception('Failed to resume native channel checkpoint for %s', sid)
    return ready_this_poll


def _ensure_native_resume_watcher(board, session_ids):
    with board.lock:
        pending_ids = getattr(board, '_team_native_resume_ids', None)
        if pending_ids is None:
            pending_ids = board._team_native_resume_ids = set()
        pending_ids.update(session_ids)
        if getattr(board, '_team_native_resume_thread', None) is not None:
            return
        if not hasattr(board, '_team_native_resume_stop'):
            board._team_native_resume_stop = threading.Event()
        stop = board._team_native_resume_stop
        if stop.is_set():
            return

        def watch():
            previously_ready = set()
            try:
                while not stop.wait(NATIVE_AUTO_RESUME_INTERVAL):
                    with board.lock:
                        now = time.time()
                        candidates = {}
                        for sid in tuple(pending_ids):
                            state = (teams.get_team_session(sid) or {}).get('state') or {}
                            if _is_auto_resumable(state, now):
                                candidates[sid] = state['checkpoint']
                            else:
                                pending_ids.discard(sid)
                        if not candidates:
                            board._team_native_resume_thread = None
                            return
                    previously_ready = _poll_native_resume(board, candidates, previously_ready)
            finally:
                with board.lock:
                    if board._team_native_resume_thread is threading.current_thread():
                        board._team_native_resume_thread = None

        thread = threading.Thread(target=watch, daemon=True, name='team-native-auto-resume')
        board._team_native_resume_thread = thread
        try:
            thread.start()
        except RuntimeError:
            board._team_native_resume_thread = None
            _LOG.exception('Failed to start native channel checkpoint watcher')


def reconcile_interrupted_team_sessions(board):
    """On service startup, mark any previously `running` team sessions with no active thread as failed."""
    reconciled = 0
    watch_pauses = []
    err_msg = 'Tower 服务重启导致上一轮多模型协同中断，请点击「重试」继续。'
    for root_sid in teams.list_team_session_ids():
        if is_team_run_active(root_sid):
            continue
        info = teams.get_team_session(root_sid)
        st = (info or {}).get('state') or {}
        if st.get('status') == 'paused_checkpoint' and isinstance(st.get('checkpoint'), dict):
            cp = st['checkpoint']
            read_only = bool(st.get('turn_read_only') or cp.get('turn_read_only'))
            if cp.get('kind') == 'harness_unavailable' and 'auto_resume_until' not in cp:
                for entry in reversed(teams.list_ledger_entries(root_sid)):
                    if (entry.get('meta') or {}).get('checkpoint_id') == cp.get('checkpoint_id') and cp.get('checkpoint_id'):
                        paused_at = _timestamp_epoch(entry.get('created_at'))
                        if paused_at > 0:
                            cp = dict(cp, paused_at=paused_at, auto_resume_until=paused_at + NATIVE_AUTO_RESUME_WINDOW)
                            teams.update_team_state(root_sid, checkpoint=cp)
                            st['checkpoint'] = cp
                        break
            if _is_auto_resumable(st, time.time()):
                watch_pauses.append(root_sid)
            if st.get('turn_read_only') != read_only:
                teams.update_team_state(root_sid, turn_read_only=read_only)
            continue
        turn_id = st.get('turn_id')
        if st.get('status') != 'running':
            if st.get('status') == 'stopped' and turn_id and turn_id.startswith('workflow_'):
                followup_outbox.sync_from_followup(root_sid, turn_id, status='canceled')
            if st.get('turn_read_only') or turn_id or st.get('checkpoint') or st.get('workflow_actor_sid'):
                teams.update_team_state(root_sid, turn_read_only=False, turn_id=None, checkpoint=None, workflow_actor_sid=None)
            continue
        if turn_id and turn_id.startswith('workflow_'):
            followup_outbox.sync_from_followup(root_sid, turn_id, status='failed', error=err_msg)
        teams.update_team_state(
            root_sid,
            status='failed',
            turn_read_only=False,
            turn_id=None,
            workflow_actor_sid=None,
            checkpoint=None,
            active_role_id=None,
            active_role_name=None,
            active_role_host=None,
            active_worker_sid=None,
            active_roles=[],
            active_harness=None,
            phase_label=None,
            hold_coordinator_draft=False,
            final_gate_state=None if (st.get('final_gate_state') or {}).get('status') == 'running' else st.get('final_gate_state'),
            last_error=err_msg,
        )
        with board.lock:
            task = board.sessions.get(root_sid)
            if task and task.get('status') == 'running':
                now = time.time()
                task.update(
                    status='completed',
                    status_pending=False,
                    last_error=err_msg,
                    updated_at=now,
                    completed_at=now,
                )
        reconciled += 1
    if reconciled:
        try:
            persist_observed(board)
        except Exception:
            pass
    if watch_pauses:
        _ensure_native_resume_watcher(board, watch_pauses)
    try:
        reconcile_historical_workers(board)
    except Exception:
        pass
    return reconciled


def reconcile_historical_workers(board):
    """One-time startup sweep: mark known hidden workers and recover any legacy leaked worker sessions."""
    hidden = teams.all_hidden_worker_session_ids()
    checked = getattr(board, '_checked_team_worker_recovery', None)
    if checked is None:
        checked = set()
        setattr(board, '_checked_team_worker_recovery', checked)
    changed = False
    candidates = []
    with board.lock:
        for sid, task in list((getattr(board, 'sessions', None) or {}).items()):
            if not isinstance(task, dict):
                continue
            if sid in hidden:
                if not task.get('is_team_worker'):
                    task['is_team_worker'] = True
                    changed = True
                continue
            if task.get('is_team_worker') or task.get('is_team_root'):
                continue
            if not task.get('created_by_board') or sid in checked:
                continue
            candidates.append((sid, task.get('provider') or 'codex', task.get('native_session_id') or sid))

    for sid, provider, native_id in candidates:
        checked.add(sid)
        if teams.has_team_history(sid) or teams.root_for_worker_session(sid):
            continue
        tpath = None
        try:
            if provider == 'antigravity':
                import antigravity_sessions
                tpath = antigravity_sessions.find_transcript(native_id)
            elif provider == 'claude':
                import claude_sessions
                tpath = claude_sessions.find_transcript(native_id)
            elif provider == 'codex':
                from tatai.hosts.codex.transcript import _find_codex_rollout
                tpath = _find_codex_rollout(board, sid)
        except Exception:
            tpath = None
        if not tpath:
            continue
        root_sid = teams.recover_worker_from_transcript_file(
            sid, provider, tpath, native_session_id=native_id,
        )
        if root_sid and root_sid != sid:
            with board.lock:
                task = (getattr(board, 'sessions', None) or {}).get(sid)
                if isinstance(task, dict) and not task.get('is_team_worker'):
                    task['is_team_worker'] = True
                    changed = True
            if provider == 'antigravity' and native_id:
                try:
                    schedule_hide_background_conversation(native_id, force=True)
                except Exception:
                    pass
    if changed:
        try:
            persist_observed(board)
        except Exception:
            pass
    return changed


def _snapshot_workspace_files(cwd):
    """Capture a fast `{relpath: (status_code, mtime_ns, size)}` map of modified/untracked files."""
    if not cwd or not os.path.isdir(cwd):
        return {}
    if not os.path.exists(os.path.join(cwd, '.git')):
        return {}
    try:
        proc = subprocess.run(
            ['git', '--no-optional-locks', '-C', cwd, '-c', 'core.quotepath=false', 'status', '--porcelain=v1', '-z', '-uall'],
            capture_output=True,
            timeout=2.5,
            check=False,
        )
        if proc.returncode != 0:
            return {}
    except (OSError, subprocess.SubprocessError):
        return {}
    snap = {}
    entries = iter(proc.stdout.split(b'\0'))
    for entry in entries:
        if len(entry) < 4:
            continue
        code = entry[:2].decode('ascii')
        rel = os.fsdecode(entry[3:])
        if 'R' in code or 'C' in code:
            # In porcelain -z the destination comes first, followed by the old path.
            next(entries, None)
        full = os.path.join(cwd, rel)
        try:
            st = os.lstat(full)
            snap[rel] = (code, st.st_mtime_ns, st.st_size)
        except OSError:
            snap[rel] = (code, -1, -1)
    return snap


def _diff_workspace_snapshots(before, after):
    changed = []
    for rel, state in after.items():
        if before.get(rel) != state:
            changed.append(rel)
    for rel in before:
        if rel not in after:
            changed.append(f'{rel} (已删除/还原)')
    return sorted(changed)[:40]


def _filter_files_by_scope(changed_files, scope_paths, *, fallback=True):
    """Filter changed paths, optionally preserving the full list when there is no intersection."""
    if not changed_files:
        return []
    norm_scopes = teams.normalize_delegate_scope(scope_paths)
    if not norm_scopes:
        return list(changed_files)
    matched = []
    for entry in changed_files:
        raw = str(entry or '')
        if raw.endswith(' (已删除/还原)'):
            raw = raw[:-len(' (已删除/还原)')]
        norm_list = teams.normalize_delegate_scope([raw])
        if not norm_list:
            continue
        rel = norm_list[0]
        if any(rel == sc or rel.startswith(sc + '/') for sc in norm_scopes):
            matched.append(entry)
    return matched if matched or not fallback else list(changed_files)


def _exclude_scope_files(changed_files, scope_paths):
    if not scope_paths:
        return changed_files
    covered = set(_filter_files_by_scope(changed_files, scope_paths, fallback=False))
    return [path for path in changed_files if path not in covered]


_FULL_VERIFY_DEMAND_RE = re.compile(
    r'全量测试|全量回归|完整单测|完整回归|全部单测|跑完所有测试|打包|签名|发布|部署|make\s+test\b(?!-)',
    re.IGNORECASE,
)
_REVISION_BRIEF_RE = re.compile(r'返修|审查意见|复核修复|打回|re-?fix|revision', re.IGNORECASE)
_BENIGN_FAILURE_PHRASE_RE = re.compile(
    r'(?:'
    r'\b0\s*(?:failed|failures?|errors?|skipped|timed?\s*out)\b'
    r'|(?:failed|failures?|errors?|skipped)\s*[:=]\s*0\b'
    r'|(?:失败|报错|异常|错误|跳过|超时)\s*[:：]?\s*0\b'
    r'|(?:无|没有|未见|未发现|未出现)\s*(?:任何)?\s*(?:失败|报错|异常|超时|错误|failures?|errors?|timeouts?|skipped)'
    r'|(?:已?修复了?|解决了?|fixed|resolved)\s*[^\s，。,.;；:：\n]{0,16}?(?:报错|异常|超时|错误|bug|crash|error|timeout|failure)'
    r')',
    re.IGNORECASE,
)
_FAILURE_SIGNAL_RE = re.compile(
    r'(?:'
    r'Traceback\s*\(most recent call last\)'
    r'|\bFAILED\b'
    r'|\b[1-9]\d*\s*(?:failed|failures?|errors?|timed?\s*out|skipped)\b'
    r'|(?:failed|failures?|errors?|skipped)\s*[:=]\s*[1-9]\d*'
    r'|(?:exit\s*code|returncode|退出码)\s*[:：=]?\s*[1-9]\d*'
    r'|(?:测试|单测|回归|执行|构建|编译|运行|用例|检查|校验|验证|命令|脚本|部署)\s*(?:失败|报错|异常|超时)'
    r'|(?:失败|报错)\s*[:：]'
    r'|未通过|未能完成|未完成|无法运行'
    r'|超时|\btimed?\s*out\b|\btimeout\b'
    r'|跳过(?:了|该|部分)?(?:测试|检查|验证|用例)'
    r')',
    re.IGNORECASE,
)
_PASSING_VERIFICATION_RE = re.compile(
    r'(?:'
    r'\bRan\s+\d+\s+tests?\b[\s\S]{0,160}?\bOK\b'
    r'|\b\d+\s+passed\b'
    r'|\btests?\s+passed\b'
    r'|(?:exit\s*code|returncode|退出码)\s*[:：=]?\s*0\b'
    r'|(?:单测|单元测试|回归用例|回归测试|定向测试|局部测试|本地编译|编译|语法检查|类型检查|静态检查|lint|校验|自检|测试|py_compile|unittest|pytest|vitest|jest|node\s+--test|cargo\s+test|go\s+test|make\s+test[-a-z]*)'
    r'[^\n。；;]{0,40}?(?<![未没不])(?<!没有)(?<!未能)(?<!尚未)(?<!并未)(?:全部通过|均通过|已通过|通过|成功|\bOK\b|\bPASS(?:ED)?\b)'
    r'|(?<![未没不])(?<!没有)(?<!未能)(?<!尚未)(?<!并未)(?:全部通过|均通过|已通过|通过)\s*(?:全部|所有|\d+\s*(?:个|条|项))?\s*(?:单测|单元测试|回归用例|回归测试|定向测试|测试|用例|检查|校验)'
    r')',
    re.IGNORECASE,
)
_DOC_EXTENSIONS = ('.md', '.markdown', '.txt', '.rst', '.adoc')


def _resolve_step_verify_mode(
    role,
    explicit_verify,
    *,
    brief='',
    user_goal='',
    prior_calls=0,
    is_revision=False,
):
    """Resolve effective `(verify_mode, verify_source)` for a worker step."""
    explicit = teams.normalize_verify_mode(explicit_verify)
    if explicit:
        return (explicit, 'explicit')
    perm = str((role or {}).get('permission_mode') or 'standard').strip().lower()
    if perm == 'read_only' or perm != 'write':
        return (None, None)
    if _FULL_VERIFY_DEMAND_RE.search(brief or ''):
        return ('full', 'auto_full')
    if is_revision or prior_calls >= 1:
        return ('targeted', 'auto_revision')
    if _FULL_VERIFY_DEMAND_RE.search(user_goal or ''):
        return ('full', 'auto_full')
    return ('targeted', 'auto_targeted')


def _measure_turn_change_scope(cwd, initial_workspace, workspace, changed_files):
    """Return `(changed_file_count, changed_lines)` for the current turn, or `(None, None)` on fallback."""
    if not cwd or not os.path.isdir(cwd) or not os.path.exists(os.path.join(cwd, '.git')):
        return (None, None)
    initial_map = initial_workspace if isinstance(initial_workspace, dict) else {}
    current_map = workspace if isinstance(workspace, dict) else {}
    turn_paths = set()
    for rel in (changed_files or ()):
        clean = str(rel or '').removesuffix(' (已删除/还原)').strip()
        if clean:
            turn_paths.add(clean)
    for rel in _diff_workspace_snapshots(initial_map, current_map):
        clean = rel.removesuffix(' (已删除/还原)').strip()
        if clean:
            turn_paths.add(clean)
    if not turn_paths:
        return (0, 0)

    file_count = len(turn_paths)
    tracked_paths = []
    untracked_paths = []
    for rel in sorted(turn_paths):
        cur_state = current_map.get(rel)
        init_state = initial_map.get(rel)
        cur_code = cur_state[0] if cur_state else None
        init_code = init_state[0] if init_state else None
        if cur_code == '??':
            untracked_paths.append(rel)
        elif cur_state is None and init_code == '??':
            continue
        else:
            tracked_paths.append(rel)

    total_lines = 0
    if tracked_paths:
        try:
            proc = subprocess.run(
                [
                    'git', '--no-optional-locks', '-C', cwd, '-c', 'core.quotepath=false',
                    'diff', '--no-renames', '--numstat', 'HEAD', '--', *tracked_paths,
                ],
                capture_output=True,
                text=True,
                timeout=3.0,
                check=False,
            )
            if proc.returncode != 0:
                return (file_count, None)
        except (OSError, subprocess.SubprocessError):
            return (file_count, None)
        seen_paths = set()
        parsed_rows = 0
        for line in proc.stdout.splitlines():
            parts = line.split('\t', 2)
            if len(parts) < 3:
                continue
            added_s, deleted_s, rel_path = parts[0].strip(), parts[1].strip(), parts[2]
            if added_s == '-' or deleted_s == '-':
                return (file_count, None)
            try:
                total_lines += int(added_s) + int(deleted_s)
            except ValueError:
                return (file_count, None)
            seen_paths.add(rel_path)
            parsed_rows += 1
        if parsed_rows < len(tracked_paths) or not set(tracked_paths).issubset(seen_paths):
            return (file_count, None)

    for rel in untracked_paths:
        full_path = os.path.join(cwd, rel)
        if os.path.isdir(full_path):
            return (file_count, None)
        if not os.path.isfile(full_path):
            continue
        try:
            with open(full_path, 'rb') as fh:
                chunk = fh.read(256 * 1024 + 1)
        except OSError:
            return (file_count, None)
        if b'\x00' in chunk:
            return (file_count, None)
        if len(chunk) > 256 * 1024:
            total_lines += 200
        else:
            total_lines += min(200, len(chunk.splitlines()))
    return (file_count, total_lines)


def _receipts_have_failure_signal(receipt_entries):
    for entry in receipt_entries or ():
        meta = entry.get('meta') or {}
        verdict = str(meta.get('verdict') or '').strip().upper()
        if verdict in {'REVISE', 'FAIL', 'REJECT'}:
            return True
        text = str(entry.get('text') or '')
        cleaned = _BENIGN_FAILURE_PHRASE_RE.sub(' ', text)
        if _FAILURE_SIGNAL_RE.search(cleaned):
            return True
    return False


def _receipts_have_passing_verification(receipt_entries, *, changed_files=(), changed_file_count=None):
    clean_paths = [
        str(p).removesuffix(' (已删除/还原)').strip().lower()
        for p in (changed_files or ()) if str(p).strip()
    ]
    if clean_paths and all(p.endswith(_DOC_EXTENSIONS) for p in clean_paths):
        return True
    if changed_file_count == 0 and not clean_paths:
        return True
    for entry in receipt_entries or ():
        text = str(entry.get('text') or '')
        cleaned = _BENIGN_FAILURE_PHRASE_RE.sub(' ', text)
        if _PASSING_VERIFICATION_RE.search(cleaned):
            return True
    return False


def _worker_waiting_on_human(board, worker_sid):
    """True while the worker is paused waiting for user approval or structured question input."""
    if not worker_sid:
        return False
    approvals = board_approvals(board)
    if approvals.pending_count(worker_sid) > 0:
        return True
    if claude_waits(board).pending(worker_sid, 'question'):
        return True
    if antigravity_waits(board).pending(worker_sid, 'question'):
        return True
    with board.lock:
        fstate = board.followups.get(worker_sid) or {}
        if fstate.get('status') == 'needs_approval':
            return True
        bridge = fstate.get('bridge')
        wtask = board.sessions.get(worker_sid) or {}
        if wtask.get('desktop_awaiting_question'):
            return True
    pqs = getattr(bridge, 'pending_questions', None)
    if callable(pqs) and pqs():
        return True
    return False


def _extract_latest_assistant_reply(
    board, worker_sid, baseline_msg_count, *, flush_wait=3.0, final_only=False, with_cursor=False,
):
    """Extract the latest assistant reply text from `worker_sid` added at or after `baseline_msg_count`.

    Reads the raw host transcript (avoiding recursion when `worker_sid == root_sid`), waits briefly
    for host disk flush if needed, and never recycles pre-turn baseline messages as the new reply.
    """
    def is_final_answer(message):
        return message.get('phase', 'final_answer') == 'final_answer' and not message.get('tool_only')

    def result(text, index):
        return (text, baseline_msg_count + index + 1) if with_cursor else text

    deadline = time.monotonic() + max(0.0, float(flush_wait))
    new_msgs = []
    while True:
        try:
            tr = read_raw_host_transcript(board, worker_sid)
            new_msgs = (tr.get('messages') or [])[baseline_msg_count:]
        except Exception:
            # Keep the last readable transcript for fallback if a flush interrupts reading.
            pass

        # Only a reply after the latest user input, assistant activity or compaction is final now.
        for index in range(len(new_msgs) - 1, -1, -1):
            message = new_msgs[index]
            role = message.get('role')
            if role == 'assistant':
                if not is_final_answer(message):
                    break
                reply = (message.get('text') or '').strip()
                if reply:
                    return result(reply, index)
            elif role == 'user' or (role == 'system' and message.get('kind') == 'compaction'):
                break

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(0.25, remaining))

    if final_only:
        return result('', -1)

    latest_assistant = None
    for index in range(len(new_msgs) - 1, -1, -1):
        message = new_msgs[index]
        if message.get('role') != 'assistant':
            continue
        reply = (message.get('text') or '').strip()
        if reply and is_final_answer(message):
            return result(reply, index)
        if reply and latest_assistant is None:
            latest_assistant = reply, index
    if latest_assistant:
        return result(*latest_assistant)

    with board.lock:
        fstate = board.followups.get(worker_sid) or {}
        bridge = fstate.get('bridge')
    for attr in ('latest_agent_text', 'latest_text'):
        val = getattr(bridge, attr, None)
        if isinstance(val, str) and val.strip():
            return result(val.strip(), len(new_msgs) - 1)
    return result('', -1)


def compose_agy_model_effort(model, effort, orig_effort=None):
    from tatai.hosts.antigravity.adapter import BUILTIN_ANTIGRAVITY_MODELS

    model_ids = {entry['id'] for entry in BUILTIN_ANTIGRAVITY_MODELS}
    family, original_level = model.rsplit('-', 1) if model in model_ids else (model, None)
    candidate = f'{family}-{effort}'
    if candidate in model_ids and sum(item.rsplit('-', 1)[0] == family for item in model_ids) > 1:
        return candidate, effort
    return model, orig_effort if orig_effort is not None else original_level


def apply_step_effort_override(role, effort_override):
    """Resolve the role specification for this order without editing the catalog role."""
    effective = dict(role)
    effort = teams.normalize_delegate_effort(effort_override)
    if effort is None:
        return effective
    host = role['host']
    if host == 'codex':
        effective['effort'] = effort
    elif host == 'claude':
        try:
            cli_turn_runner.validate_model_effort('claude', role.get('model') or None, effort)
        except ValueError:
            return effective
        effective['effort'] = effort
    elif host == 'antigravity':
        effective['model'], effective['effort'] = compose_agy_model_effort(
            role.get('model'), effort, role.get('effort'),
        )
    return effective


def _normalize_codex_model_effort(board, model, effort):
    if not model and not effort:
        return None, None
    try:
        catalog = {item['id']: item for item in board.available_models()}
    except Exception:
        return model or None, effort or None
    if model and model not in catalog:
        model = None
    if model and not effort:
        effort = catalog[model].get('default_effort')
    if effort:
        allowed = set(catalog[model].get('efforts') or []) if model else {
            e for item in catalog.values() for e in (item.get('efforts') or [])
        }
        if allowed and effort not in allowed:
            effort = catalog[model].get('default_effort') if model else None
    return model or None, effort or None


def _launch_or_resume_codex_worker(
    board,
    root_sid,
    role,
    cwd,
    full_prompt,
    clean_prompt,
    image_paths,
    existing_worker,
    *,
    harness_override=None,
    codex_options=None,
    binding_role_id=None,
):
    bind_role_id = binding_role_id or role['id']
    read_only = role.get('permission_mode') == 'read_only'
    model, effort = codex_options if codex_options is not None else _normalize_codex_model_effort(
        board, role.get('model') or None, role.get('effort') or None,
    )
    effective_harness = harness_override or role.get('harness') or 'auto'
    want_app = effective_harness == 'app'
    app_ready = False
    if want_app:
        if read_only:
            raise RuntimeError('Codex 桌面原生通道无法强制执行只读权限，请为当前角色显式选择 CLI。')
        app_ready, _, _ = check_native_harness_ready(board, 'codex')
        if not app_ready:
            raise _HarnessUnavailablePause(
                role=role,
                host='codex',
                reason=(
                    f"角色「{role['name']}」（@{role['mention']}）指定了 Codex 桌面原生通道"
                    "（用于 Computer Use 实机操作与桌面浏览器审查），但当前本机 Codex App 原生中继未连接。"
                ),
                can_fallback_cli=bool(resolve_codex_cli()),
            )

    req_id = f"team_{uuid.uuid4().hex[:16]}"
    prompt_with_imgs = with_reply_language(image_prompt(full_prompt, image_paths or []))
    worker_sid = (existing_worker or {}).get('worker_session_id')

    if not worker_sid:
        project_id = None
        if cwd:
            if app_ready:
                project_id = codex_project_for(cwd)
            else:
                try:
                    project_id = codex_project_for(cwd)
                except Exception:
                    project_id = None
        start_params = {'cwd': cwd}
        if project_id:
            start_params['projectId'] = project_id
        if model:
            start_params['model'] = model
        if app_ready:
            result = query_app_server([('thread/start', start_params)], experimental=True)[0]
            if 'error' in result:
                raise RuntimeError(str(result['error']))
            worker_sid = (result.get('thread') or {}).get('id')
            if not isinstance(worker_sid, str) or not SESSION_ID_RE.fullmatch(f'{worker_sid}.jsonl'):
                raise RuntimeError('Codex 未返回有效会话 ID')
            now = time.time()
            with board.lock:
                board.sessions[worker_sid] = {
                    'session_id': worker_sid,
                    'provider': 'codex',
                    'title': f"[{role['name']}] {clean_prompt[:60]}",
                    'created_at': now,
                    'updated_at': now,
                    'last_activity_at': now,
                    'status': 'running',
                    'prompt_at': now,
                    'project_name': Path(cwd).name if cwd else '本地任务',
                    'cwd': cwd,
                    'created_by_board': True,
                    'observed_by_board': True,
                    'is_team_worker': True,
                    'status_pending': False,
                    'origin': 'app',
                    'endpoint': 'codex_app',
                }
            teams.bind_worker_session(root_sid, bind_role_id, worker_sid, 'codex', worker_sid)
            baseline_count = 0
            bridge = AppNativeBridge(
                worker_sid,
                prompt_with_imgs,
                board.update_followup,
                board.rollout_paths.get(worker_sid),
                paths.DATA_DIR / 'companion.log',
                model=model,
                effort=effort,
                request_id=req_id,
            )
            with board.lock:
                board.followups[worker_sid] = {
                    'provider': 'codex',
                    'internal_team_step': True,
                    'status': 'starting',
                    'error': None,
                    'updated_at': now,
                    'submitted_at': now,
                    'client_request_id': req_id,
                    'original_prompt': clean_prompt,
                    'bridge': bridge,
                }
            bridge.start()
            return worker_sid, baseline_count, 'app'

        perms = board_permissions(board)
        approvals = board_approvals(board)
        tier = perms.effective_tier_for('codex_cli')
        bridge = AppServerBridge(
            None,
            prompt_with_imgs,
            board.update_followup,
            paths.DATA_DIR / 'companion.log',
            model=model,
            effort=effort,
            start_params=start_params,
            cwd=cwd,
            read_only=read_only,
            clean_prompt=clean_prompt,
            permission_tier=tier,
            approval_store=approvals,
            endpoint='codex_cli',
            ticket_ttl=perms.ttl_for('codex_cli'),
            workspace_roots=[cwd] if cwd else (),
        )
        bridge.start()
        if not bridge.thread_ready.wait(timeout=40) or bridge.start_error:
            raise RuntimeError(bridge.start_error or 'Codex 创建子会话超时')
        worker_sid = bridge.task_id
        now = time.time()
        with board.lock:
            board.sessions[worker_sid] = {
                'session_id': worker_sid,
                'provider': 'codex',
                'title': f"[{role['name']}] {clean_prompt[:60]}",
                'created_at': now,
                'updated_at': now,
                'last_activity_at': now,
                'status': 'running',
                'prompt_at': now,
                'project_name': Path(cwd).name if cwd else '本地任务',
                'cwd': cwd,
                'created_by_board': True,
                'observed_by_board': True,
                'is_team_worker': True,
                'status_pending': False,
                'origin': 'board',
                'endpoint': 'codex_cli',
            }
            board.followups[worker_sid] = {
                'provider': 'codex',
                'internal_team_step': True,
                'status': 'running',
                'error': None,
                'updated_at': now,
                'submitted_at': now,
                'client_request_id': req_id,
                'original_prompt': clean_prompt,
                'bridge': bridge,
            }
        teams.bind_worker_session(root_sid, bind_role_id, worker_sid, 'codex', worker_sid)
        bridge.proceed.set()
        return worker_sid, 0, 'cli'

    baseline_count = len(read_raw_host_transcript(board, worker_sid).get('messages') or [])
    if app_ready:
        now = time.time()
        bridge = AppNativeBridge(
            worker_sid,
            prompt_with_imgs,
            board.update_followup,
            board.rollout_paths.get(worker_sid),
            paths.DATA_DIR / 'companion.log',
            model=model,
            effort=effort,
            request_id=req_id,
        )
        with board.lock:
            wtask = board.sessions.get(worker_sid)
            if wtask:
                wtask.pop('completed_at', None)
                wtask.update(status='running', worker_status='running', status_pending=False, updated_at=now, last_activity_at=now)
            board.followups[worker_sid] = {
                'provider': 'codex',
                'internal_team_step': True,
                'status': 'starting',
                'error': None,
                'updated_at': now,
                'submitted_at': now,
                'client_request_id': req_id,
                'original_prompt': clean_prompt,
                'bridge': bridge,
            }
        bridge.start()
        return worker_sid, baseline_count, 'app'

    with board.lock:
        wtask = board.sessions.get(worker_sid)
        if wtask:
            wtask['worker_status'] = 'running'
    launch_codex_followup(
        board,
        worker_sid,
        clean_prompt=clean_prompt,
        cwd=cwd,
        effort=effort,
        image_paths=image_paths or [],
        model=model,
        prompt=prompt_with_imgs,
        read_only=read_only,
        request_id=req_id,
        stage=None,
    )
    return worker_sid, baseline_count, 'cli'


def _launch_or_resume_claude_worker(
    board,
    root_sid,
    role,
    cwd,
    full_prompt,
    clean_prompt,
    image_paths,
    existing_worker,
    *,
    harness_override=None,
    binding_role_id=None,
):
    if cwd and not claude_launch.is_trusted(cwd):
        raise RuntimeError(f'Claude 尚未信任目录 {cwd}，请在新建任务或 Claude 中先信任该目录')
    bind_role_id = binding_role_id or role['id']
    read_only = role.get('permission_mode') == 'read_only'
    workflow_read_only = bool(role.get('workflow_read_only'))
    model = role.get('model') or None
    effort = role.get('effort') or None
    try:
        cli_turn_runner.validate_model_effort('claude', model, effort)
    except ValueError:
        model, effort = None, None
    req_id = f"team_{uuid.uuid4().hex[:16]}"
    prompt_with_imgs = with_reply_language(image_prompt(full_prompt, image_paths or [], tool='Read'))
    worker_sid = (existing_worker or {}).get('worker_session_id')

    if not worker_sid:
        native = str(uuid.uuid4())
        worker_sid = session_hosts.register('claude', native, cwd)
        teams.bind_worker_session(root_sid, bind_role_id, worker_sid, 'claude', native)
        perms = board_permissions(board)
        approvals = board_approvals(board)
        tier = TIER_ASK if workflow_read_only else perms.effective_tier_for('claude_cli')
        use_stdio = (tier != TIER_TURBO) or perms.configured

        def workflow_tool_denial(sid, native_id, tool_name, tool_input):
            return hook_bridge.runner_read_only_denial(board, sid, 'claude', native_id or native, tool_name, tool_input)

        cmd = cli_turn_runner.build_claude_command(
            cwd,
            prompt_with_imgs,
            mode='new',
            target_native_id=native,
            title=f"[{role['name']}] {clean_prompt[:50]}",
            model=model,
            effort=effort,
            read_only=read_only,
            readable=image_paths or [],
            upload_dirs=[paths.UPLOADS_DIR / root_sid],
            usage_path=paths.CLAUDE_USAGE_PATH,
            permission_tier=tier,
            stdio_control=use_stdio,
            workflow_read_only=workflow_read_only,
        )
        now = time.time()
        turn_id = f'claude-team-{native[:8]}'
        runner = cli_turn_runner.CliTurnRunner(
            'claude',
            root_session_id=worker_sid,
            cwd=cwd,
            command=cmd,
            env=cli_turn_runner.clean_cli_env(root_session_id=worker_sid, data_dir=paths.DATA_DIR, port=paths.PORT),
            target_native_id=native,
            clean_prompt=clean_prompt,
            turn_id=turn_id,
            data_dir=paths.DATA_DIR,
            on_change=board.update_followup,
            prompt=prompt_with_imgs if use_stdio else None,
            read_only=read_only,
            read_only_tool_denial=workflow_tool_denial if workflow_read_only else None,
            permission_tier=tier,
            stdio_control=use_stdio,
            approval_store=approvals,
            endpoint='claude_cli',
            question_waits=claude_waits(board),
            workspace_roots=[cwd] if cwd else (),
            ticket_ttl=perms.ttl_for('claude_cli'),
        )
        with board.lock:
            board.sessions[worker_sid] = {
                'session_id': worker_sid,
                'provider': 'claude',
                'native_session_id': native,
                'title': f"[{role['name']}] {clean_prompt[:60]}",
                'cwd': cwd,
                'project_name': Path(cwd).name if cwd else '本地任务',
                'created_at': now,
                'updated_at': now,
                'last_activity_at': now,
                'prompt_at': now,
                'turn_started_at': now,
                'turn_id': turn_id,
                'status': 'running',
                'status_pending': False,
                'created_by_board': True,
                'observed_by_board': True,
                'is_team_worker': True,
                'origin': 'board',
                'endpoint': 'claude_cli',
            }
            board.followups[worker_sid] = {
                'provider': 'claude',
                'internal_team_step': True,
                'status': 'running',
                'error': None,
                'updated_at': now,
                'submitted_at': now,
                'client_request_id': req_id,
                'original_prompt': clean_prompt,
                'bridge': runner,
            }
        runner.start()
        return worker_sid, 0, 'cli'

    baseline_count = len(read_raw_host_transcript(board, worker_sid).get('messages') or [])
    with board.lock:
        wtask = board.sessions.get(worker_sid)
        if wtask:
            wtask['worker_status'] = 'running'
        wtask_copy = dict(wtask or {})
    native = wtask_copy.get('native_session_id') or (existing_worker or {}).get('native_session_id') or worker_sid
    launch_claude_followup(
        board,
        worker_sid,
        clean_prompt=clean_prompt,
        cwd=cwd,
        effort=effort,
        image_paths=image_paths or [],
        model=model,
        native=native,
        prompt=prompt_with_imgs,
        read_only=read_only,
        request_id=req_id,
        stage=None,
        task=wtask_copy,
        workflow_read_only=workflow_read_only,
    )
    return worker_sid, baseline_count, 'cli'


def _launch_or_resume_antigravity_worker(
    board,
    root_sid,
    role,
    cwd,
    full_prompt,
    clean_prompt,
    image_paths,
    existing_worker,
    *,
    harness_override=None,
    override_app_model=False,
    binding_role_id=None,
):
    bind_role_id = binding_role_id or role['id']
    read_only = role.get('permission_mode') == 'read_only'
    workflow_read_only = bool(role.get('workflow_read_only'))
    model = role.get('model') or None
    effort = role.get('effort') or None
    try:
        cli_turn_runner.validate_model_effort('antigravity', model, effort)
    except ValueError:
        model, effort = None, None
    effective_harness = harness_override or role.get('harness') or 'auto'
    use_app = (effective_harness == 'app') or (effective_harness == 'auto' and get_antigravity_transport_mode() == 'app')
    sidecar = antigravity_sidecar(board)
    bridge_detail = {}
    app_ready = False
    if use_app:
        app_ready, _, bridge_detail = check_native_harness_ready(board, 'antigravity')
        # Absorb brief sidecar reconnect blips before pausing.
        for _ in range(10):
            if app_ready:
                break
            time.sleep(0.4)
            app_ready, _, bridge_detail = check_native_harness_ready(board, 'antigravity')
    direct = bool(bridge_detail.get('direct'))
    cli_available = bool(antigravity_launch.resolve_agy())
    if use_app and not app_ready:
        raise _HarnessUnavailablePause(
            role=role,
            host='antigravity',
            reason=(
                f"角色「{role['name']}」（@{role['mention']}）当前使用 Antigravity 桌面直连通道，"
                f"但 Antigravity 桌面桥接暂未连接（请确认 Antigravity 桌面端已打开并启用「{identity.ANTIGRAVITY_SIDECAR_TITLE}」）。"
            ),
            can_fallback_cli=cli_available,
        )

    req_id = f"team_{uuid.uuid4().hex[:16]}"
    prompt_with_imgs = with_reply_language(image_prompt(full_prompt, image_paths or [], tool='read_file'))
    worker_sid = (existing_worker or {}).get('worker_session_id')

    if not worker_sid:
        launch_id = str(uuid.uuid4())
        if use_app:
            prefix = f'请在工作目录 {cwd} 下处理以下任务：\n\n' if cwd else ''
            launch_req_id = 'launch_' + launch_id.replace('-', '')
            envelope = antigravity_queue.delivery_text(prefix + prompt_with_imgs, request_id=launch_req_id)
            with board.lock:
                antigravity_launches(board)[launch_id] = {
                    'session_id': None,
                    'cwd': cwd,
                    'images': [str(p) for p in (image_paths or [])],
                    'created_at': time.time(),
                    'title': f"[{role['name']}] {clean_prompt[:60]}",
                    'prompt': clean_prompt,
                    'launch_req_id': launch_req_id,
                    'transport': 'app_sidecar',
                    'is_team_worker': True,
                    'team_root_session_id': root_sid,
                    'team_role_id': bind_role_id,
                    **({'model': model} if model else {}),
                }
            sidecar.register_launch_request(launch_req_id, launch_id)
            if direct:
                result = run_direct_agentapi_job(
                    {
                        'job_id': 'direct_' + launch_id[:8],
                        'kind': 'new_conversation',
                        'prompt': envelope,
                        'model': model,
                        'cwd': cwd,
                        'launch_id': launch_id,
                        'launch_req_id': launch_req_id,
                    },
                    timeout=15.0,
                )
                done = True
            else:
                job = sidecar.enqueue(
                    'new_conversation',
                    prompt=envelope,
                    model=model,
                    launch_id=launch_id,
                    launch_req_id=launch_req_id,
                )
                if not sidecar.is_connected():
                    wake_antigravity_app()
                done, result, _ = sidecar.wait_result(job['job_id'], timeout=15.0)
            if not done:
                # Only an unclaimed, canceled request is safe to launch again on recovery.
                if not sidecar.cancel_unclaimed(job['job_id']):
                    raise RuntimeError('Antigravity 已领取创建会话请求但回执超时，请先核对桌面端是否已启动该任务。')
                raise _HarnessUnavailablePause(
                    role=role,
                    host='antigravity',
                    reason='Antigravity 桌面桥接等待超时，请确认 Antigravity 桌面端正常运行后重试。',
                    can_fallback_cli=cli_available,
                )
            if not result.get('ok'):
                err = (result.get('stderr') or result.get('stdout') or 'agentapi error').strip()[:240]
                raise RuntimeError('Antigravity 创建子会话失败：' + err)
            with board.lock:
                bound_sid = (antigravity_launches(board).get(launch_id) or {}).get('session_id')
            # Prefer the authoritative PreInvocation hook binding over regex-parsed stdout UUIDs,
            # because echoed prompts can contain `root_sid` or `launch_id`.
            for _ in range(10):
                if bound_sid:
                    break
                time.sleep(0.3)
                with board.lock:
                    bound_sid = (antigravity_launches(board).get(launch_id) or {}).get('session_id')
            conv_id = result.get('conversation_id')
            excluded_conv_ids = {str(root_sid or '').lower(), str(launch_id or '').lower()}
            if (
                not bound_sid
                and isinstance(conv_id, str)
                and UUID_TEXT.fullmatch(conv_id.lower())
                and conv_id.lower() not in excluded_conv_ids
            ):
                bound_sid = _bind_antigravity_app_launch(board, launch_id, conv_id.lower())
            for _ in range(24):
                if bound_sid:
                    break
                time.sleep(0.5)
                with board.lock:
                    bound_sid = (antigravity_launches(board).get(launch_id) or {}).get('session_id')
            if not bound_sid:
                raise RuntimeError('Antigravity 子会话未及时绑定 ID')
            with board.lock:
                bound_task = board.sessions.get(bound_sid)
                if isinstance(bound_task, dict):
                    bound_task['is_team_worker'] = True
                native_id = (bound_task or {}).get('native_session_id') or conv_id
            teams.bind_worker_session(root_sid, bind_role_id, bound_sid, 'antigravity', native_id, app_model=model)
            if bound_sid != root_sid and native_id:
                schedule_hide_background_conversation(native_id, force=True)
            return bound_sid, 0, 'app'

        extra_dirs = [paths.UPLOADS_DIR / root_sid] if image_paths else []
        turn_id = f'agy-team-{launch_id[:8]}'
        bound_holder = {'sid': None}

        def _bind_agy(native_id, active_runner):
            sid = session_hosts.register('antigravity', native_id, cwd)
            bound_holder['sid'] = sid
            now = time.time()
            with board.lock:
                active_runner.root_session_id = sid
                board.sessions[sid] = {
                    'session_id': sid,
                    'provider': 'antigravity',
                    'native_session_id': native_id,
                    'title': f"[{role['name']}] {clean_prompt[:60]}",
                    'cwd': cwd,
                    'project_name': Path(cwd).name if cwd else '本地任务',
                    'created_at': now,
                    'updated_at': now,
                    'last_activity_at': now,
                    'prompt_at': now,
                    'turn_started_at': now,
                    'turn_id': turn_id,
                    'status': 'running',
                    'status_pending': False,
                    'created_by_board': True,
                    'observed_by_board': True,
                    'is_team_worker': True,
                    'origin': 'board',
                    'endpoint': 'antigravity_cli',
                }
                board.followups[sid] = {
                    'provider': 'antigravity',
                    'internal_team_step': True,
                    'status': 'running',
                    'error': None,
                    'updated_at': now,
                    'submitted_at': now,
                    'original_prompt': clean_prompt,
                    'bridge': active_runner,
                }
            teams.bind_worker_session(root_sid, bind_role_id, sid, 'antigravity', native_id)
            if sid != root_sid and native_id:
                schedule_hide_background_conversation(native_id, force=True)

        env = cli_turn_runner.clean_cli_env(launch_id=launch_id, data_dir=paths.DATA_DIR, port=paths.PORT)
        if _use_legacy_agy_cli():
            cmd = cli_turn_runner.build_antigravity_command(
                cwd, prompt_with_imgs, mode='new', model=model, effort=effort,
                read_only=read_only, extra_dirs=extra_dirs, data_dir=paths.DATA_DIR,
            )
            runner = cli_turn_runner.CliTurnRunner(
                'antigravity', root_session_id=None, cwd=cwd, command=cmd, env=env,
                clean_prompt=clean_prompt, turn_id=turn_id, read_only=read_only,
                data_dir=paths.DATA_DIR, on_change=board.update_followup, on_session_id=_bind_agy,
            )
        else:
            perms = board_permissions(board)
            approvals = board_approvals(board)
            acp_tier = perms.effective_tier_for('antigravity_cli')
            def workflow_tool_denial(sid, native_id, tool_name, tool_input):
                return hook_bridge.runner_read_only_denial(board, sid, 'antigravity', native_id, tool_name, tool_input)

            runner = agy_acp.AcpTurnRunner(
                root_session_id=None, cwd=cwd, prompt=prompt_with_imgs, tier=acp_tier,
                model=model, effort=effort, read_only=read_only, extra_dirs=extra_dirs,
                read_only_tool_denial=workflow_tool_denial if workflow_read_only else None,
                env=env, turn_id=turn_id, data_dir=paths.DATA_DIR, store=approvals,
                endpoint='antigravity_cli', ticket_ttl=perms.ttl_for('antigravity_cli'),
                on_change=board.update_followup, on_session_id=_bind_agy, clean_prompt=clean_prompt,
            )
        runner.start()
        runner.session_ready.wait(timeout=15.0)
        for _ in range(20):
            if bound_holder['sid']:
                break
            time.sleep(0.3)
        if not bound_holder['sid']:
            raise RuntimeError('Antigravity CLI 子会话启动超时')
        return bound_holder['sid'], 0, 'cli'

    baseline_count = len(read_raw_host_transcript(board, worker_sid).get('messages') or [])
    with board.lock:
        wtask = board.sessions.get(worker_sid)
        wtask_copy = dict(wtask or {})
    app_followup = use_app and wtask_copy.get('endpoint') != 'antigravity_cli'
    app_model = model if app_followup and override_app_model else None
    if app_model and not sidecar.is_connected():
        raise _HarnessUnavailablePause(
            role=role,
            host='antigravity',
            reason=f'Antigravity 桌面续写需要启用 {identity.ANTIGRAVITY_SIDECAR_TITLE}，才能按单指定模型。',
            can_fallback_cli=cli_available,
            requires_sidecar=True,
        )
    with board.lock:
        wtask = board.sessions.get(worker_sid)
        if wtask:
            wtask['worker_status'] = 'running'
    native = wtask_copy.get('native_session_id') or (existing_worker or {}).get('native_session_id') or worker_sid
    if app_followup:
        envelope = antigravity_queue.delivery_text(prompt_with_imgs, request_id=req_id)
        spec = {
            'provider': 'antigravity',
            'transport': 'app_sidecar',
            'internal_team_step': True,
            'request_id': req_id,
            'prompt': envelope,
            'raw_prompt': prompt_with_imgs,
            'clean_prompt': clean_prompt,
            'model': model,
            'effort': effort,
            'stage': None,
            'image_paths': image_paths or [],
            **({'team_step_model': app_model} if app_model else {}),
        }
        dispatch_antigravity_sidecar_followup(board, worker_sid, spec)
        if worker_sid != root_sid and native:
            schedule_hide_background_conversation(native, force=True)
        return worker_sid, baseline_count, 'app'

    launch_antigravity_followup(
        board,
        worker_sid,
        clean_prompt=clean_prompt,
        cwd=cwd,
        effort=effort,
        image_paths=image_paths or [],
        model=model,
        native=native,
        prompt=prompt_with_imgs,
        read_only=read_only,
        request_id=req_id,
        stage=None,
        task=wtask_copy,
        workflow_read_only=workflow_read_only,
    )
    if worker_sid != root_sid and native:
        schedule_hide_background_conversation(native, force=True)
    return worker_sid, baseline_count, 'cli'


def _resume_trae_coordinator(board, sid, prompt, clean_prompt):
    from trae_native_bridge import TraeNativeBridge
    baseline = len(read_raw_host_transcript(board, sid).get('messages') or [])
    request_id = f'team_{uuid.uuid4().hex[:16]}'
    bridge = TraeNativeBridge(sid, with_reply_language(prompt), board.update_followup, request_id=request_id)
    with board.lock:
        task = board.sessions[sid]
        task['worker_status'] = 'running'
        board.followups[sid] = {
            'provider': 'trae', 'internal_team_step': True, 'status': 'starting', 'updated_at': time.time(),
            'client_request_id': request_id, 'original_prompt': clean_prompt, 'bridge': bridge,
        }
    bridge.start()
    return sid, baseline, 'app'


def _await_worker_completion(
    board, worker_sid, stop_event, *, is_root_worker=False, after_settle=None, deadline=None,
):
    """Wait for `worker_sid` to settle into `completed` or `failed`, respecting stop_event."""
    active_elapsed = 0.0
    idle_elapsed = 0.0
    last_activity_marker = None
    last_tick = time.monotonic()
    waiting_relay_since = None
    # Give fresh launches a brief window to flip status to running
    time.sleep(0.35)
    while True:
        if stop_event.is_set():
            raise InterruptedError('协同任务已停止')
        now_m = time.monotonic()
        dt = now_m - last_tick
        last_tick = now_m
        waiting_human = _worker_waiting_on_human(board, worker_sid)
        with board.lock:
            wtask = board.sessions.get(worker_sid) or {}
            fstate = board.followups.get(worker_sid) or {}
            t_status = wtask.get('status')
            w_status = wtask.get('worker_status')
            f_status = fstate.get('status')
            f_err = fstate.get('error')
            f_stopped = fstate.get('stopped')
            activity_marker = (
                wtask.get('last_activity_at'),
                wtask.get('updated_at'),
                wtask.get('subagent_activity_at'),
                fstate.get('updated_at'),
            )
        if activity_marker != last_activity_marker:
            last_activity_marker = activity_marker
            idle_elapsed = 0.0
        if not waiting_human:
            active_elapsed += dt
            idle_elapsed += dt
        if idle_elapsed > WORKER_IDLE_TIMEOUT:
            raise RuntimeError('当前角色长时间无响应（已超时）')
        if active_elapsed > WORKER_STEP_TIMEOUT or (deadline is not None and now_m >= deadline):
            raise RuntimeError('当前角色执行超时')
        if f_status == 'failed':
            if f_stopped or stop_event.is_set():
                raise InterruptedError('协同任务已停止')
            raise RuntimeError(f_err or '子角色执行失败')
        if f_status == 'canceled':
            raise InterruptedError('协同任务已取消')
        if f_status == 'waiting_relay':
            if waiting_relay_since is None:
                waiting_relay_since = now_m
            elif now_m - waiting_relay_since >= 15.0:
                raise RuntimeError(f_err or '桌面原生中继暂不可用，消息未发送')
        else:
            waiting_relay_since = None
        f_busy = f_status in {'starting', 'running', 'needs_approval', 'waiting_relay', 'waiting_session'}
        if is_root_worker:
            still_busy = f_busy or (w_status == 'running' and f_status not in {'completed', 'failed', 'canceled'})
        else:
            still_busy = (t_status == 'running') or f_busy
        if not still_busy:
            if after_settle is None:
                return
            reply = after_settle()
            if reply is not None:
                return reply
        stop_event.wait(0.35)


def _safe_nonneg_int(value):
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value >= 0:
        return int(value)
    return 0


def _role_routing_metadata(role, phase_label=''):
    role_level = teams.normalize_role_level(role.get('level'))
    effective_level = role.get('effective_level') or role_level
    phase = phase_label or role.get('phase_label')
    return {
        **({'role_level': role_level, 'effective_level': effective_level} if effective_level else {}),
        **({'action_mode': role['action_mode']} if role.get('action_mode') else {}),
        **({'phase_label': phase} if phase else {}),
    }


def _make_active_role_slot(
    role,
    *,
    harness=None,
    worker_sid=None,
    brief='',
    worker_baseline=0,
    slot_id=None,
    instance_index=None,
    slice_label=None,
    scope_paths=None,
    phase_label='',
):
    slot = {
        'role_id': role['id'],
        'role_name': role['name'],
        'mention': role['mention'],
        'color': role.get('color') or '#2563eb',
        'host': role['host'],
        'harness': harness or role.get('harness') or 'auto',
        'worker_sid': worker_sid,
        'worker_baseline': int(worker_baseline or 0),
        'brief': brief or '',
        **_role_routing_metadata(role, phase_label),
    }
    clean_slot_id = slot_id.strip() if isinstance(slot_id, str) and slot_id.strip() else None
    if clean_slot_id:
        slot['slot_id'] = clean_slot_id
    if isinstance(instance_index, int) and not isinstance(instance_index, bool) and instance_index > 0:
        slot['instance_index'] = instance_index
    clean_slice = teams.normalize_delegate_slice(slice_label)
    if clean_slice:
        slot['slice_label'] = clean_slice
    norm_scope = teams.normalize_delegate_scope(scope_paths)
    if norm_scope:
        slot['scope_paths'] = norm_scope
    return slot


def _head_fields_from_slots(slots):
    head = slots[0] if slots else None
    if not isinstance(head, dict):
        return {
            'active_role_id': None,
            'active_role_name': None,
            'active_role_host': None,
            'active_worker_sid': None,
            'active_worker_baseline': 0,
            'active_harness': None,
            'active_task_brief': None,
            'phase_label': None,
        }
    return {
        'active_role_id': head.get('role_id'),
        'active_role_name': head.get('role_name'),
        'active_role_host': head.get('host'),
        'active_worker_sid': head.get('worker_sid'),
        'active_worker_baseline': int(head.get('worker_baseline') or 0),
        'active_harness': head.get('harness'),
        'active_task_brief': head.get('brief') or None,
        'phase_label': head.get('phase_label') or None,
    }


def _update_parallel_role_slot(
    root_sid,
    role_id,
    state_lock,
    *,
    slot_id=None,
    slot=None,
    slot_patch=None,
    remove=False,
    worker_baseline=None,
    extra_updates=None,
):
    lock = state_lock or _parallel_state_lock
    match_key = slot_id or role_id
    with lock:
        cur_state = (teams.get_team_session(root_sid) or {}).get('state') or {}
        existing_slots = [
            dict(item)
            for item in (cur_state.get('active_roles') or [])
            if isinstance(item, dict) and item.get('role_id')
        ]
        new_slots = []
        matched = False
        for item in existing_slots:
            if (item.get('slot_id') or item.get('role_id')) == match_key:
                matched = True
                if remove:
                    continue
                if slot is not None:
                    updated = dict(slot)
                elif slot_patch is not None:
                    updated = dict(item)
                    updated.update(slot_patch)
                else:
                    updated = dict(item)
                if worker_baseline is not None:
                    updated['worker_baseline'] = int(worker_baseline)
                new_slots.append(updated)
            else:
                new_slots.append(item)
        if not remove and not matched:
            if slot is not None:
                added = dict(slot)
                if worker_baseline is not None:
                    added['worker_baseline'] = int(worker_baseline)
                new_slots.append(added)
            elif slot_patch is not None:
                added = dict(slot_patch, role_id=role_id)
                if isinstance(slot_id, str) and slot_id.strip():
                    added['slot_id'] = slot_id.strip()
                if worker_baseline is not None:
                    added['worker_baseline'] = int(worker_baseline)
                new_slots.append(added)
        updates = dict(extra_updates or {})
        updates['active_roles'] = new_slots
        updates.update(_head_fields_from_slots(new_slots))
        return teams.update_team_state(root_sid, **updates)


def _await_worker_reply(
    board,
    root_sid,
    worker_sid,
    baseline,
    stop_event,
    *,
    role_id=None,
    slot_id=None,
    parallel_group=False,
    state_lock=None,
):
    """Collect the reply for one role, including any explicit pauses before its final result."""
    deadline = time.monotonic() + WORKER_STEP_TIMEOUT
    is_root_worker = worker_sid == root_sid
    _await_worker_completion(board, worker_sid, stop_event, is_root_worker=is_root_worker)
    reply, cursor = _extract_latest_assistant_reply(board, worker_sid, baseline, with_cursor=True)
    waits = 0
    while True:
        if stop_event.is_set():
            raise InterruptedError('协同任务已停止')
        brief = teams.parse_wait_directive(reply)
        if brief is None:
            return reply
        waits += 1
        if waits > MAX_WORKER_WAITS:
            raise RuntimeError('当前角色等待后台回执次数已达上限')
        # Advance only through the wait reply we actually consumed. A later wakeup may already be on disk.
        wait_brief = '等待后台 · ' + brief
        if parallel_group and (slot_id or role_id):
            _update_parallel_role_slot(
                root_sid,
                role_id,
                state_lock,
                slot_id=slot_id,
                slot_patch={'brief': wait_brief},
                worker_baseline=cursor,
            )
        else:
            teams.update_team_state(root_sid, active_task_brief=wait_brief, active_worker_baseline=cursor)
        board.bump_event_seq()

        def read_wakeup_reply():
            candidate = _extract_latest_assistant_reply(
                board, worker_sid, cursor, flush_wait=0.0, final_only=True, with_cursor=True,
            )
            return candidate if candidate[0] else None

        reply, cursor = _await_worker_completion(
            board, worker_sid, stop_event, is_root_worker=is_root_worker,
            after_settle=read_wakeup_reply, deadline=deadline,
        )


def _should_call_archive_bridge(worker_executor):
    """Avoid real localhost HTTP calls from unit tests using `worker_executor` unless explicitly pointed at a test URL."""
    if callable(worker_executor) and not os.environ.get('LARKAI_BACKEND_URL'):
        return False
    return True


def _notify_role_delegation(
    board,
    root_sid,
    team_cfg,
    role,
    worker_sid,
    *,
    archive_mode,
    actual_harness,
    cwd='',
    worker_executor=None,
):
    if not worker_sid or not _should_call_archive_bridge(worker_executor):
        return None
    eff_harness = actual_harness or role.get('harness') or 'auto'
    try:
        resp = archive_bridge.notify_worker_delegation(
            worker_sid,
            root_session_id=root_sid,
            role_spec=role,
            archive_mode=archive_mode,
            host=role.get('host') or '',
            model=role.get('model') or '',
            harness=eff_harness,
            team_mode=(team_cfg or {}).get('mode') or 'dynamic',
            workspace=cwd or '',
        )
    except Exception:
        return None
    if isinstance(resp, dict) and resp.get('l4_blocked'):
        blocked_reason = str(resp.get('blocked_reason') or resp.get('reason') or '').strip()
        detail = f"（原因：{blocked_reason}）" if blocked_reason else ''
        warning_text = (
            f"⚠️ 安全隔离提示：当前问题档案为 L4 高敏级别，"
            f"已阻断向 @{role['mention']}（{role['name']}）注入 L4 问题档案上下文，"
            f"因为其模型或执行通道不符合 L4 合规要求{detail}。"
        )
        teams.append_ledger_entry(
            root_sid,
            'system',
            warning_text,
            role_id=role['id'],
            meta={
                'event': 'l4_archive_blocked',
                'l4_blocked': True,
                'blocked_reason': blocked_reason,
                'role_name': role['name'],
                'mention': role['mention'],
                'color': role.get('color') or '#dc2626',
                'host': role.get('host') or '',
                'harness': eff_harness,
                'model': role.get('model') or '',
                'worker_session_id': worker_sid,
            },
        )
        board.bump_event_seq()
    return resp


def _is_nonneg_int(value):
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _usage_signature(usage, fallback_tokens=None):
    """Normalize a usage dict or fallback integer into a comparable signature tuple."""
    if isinstance(usage, dict):
        tot = usage.get('tokens') if _is_nonneg_int(usage.get('tokens')) else usage.get('total_tokens')
        if _is_nonneg_int(tot):
            return (
                int(tot),
                int(usage['input_tokens']) if _is_nonneg_int(usage.get('input_tokens')) else 0,
                int(usage['cache_read_tokens']) if _is_nonneg_int(usage.get('cache_read_tokens')) else 0,
                int(usage['cache_write_tokens']) if _is_nonneg_int(usage.get('cache_write_tokens')) else 0,
                int(usage['output_tokens']) if _is_nonneg_int(usage.get('output_tokens')) else 0,
                int(usage['reasoning_tokens']) if _is_nonneg_int(usage.get('reasoning_tokens')) else 0,
            )
    if _is_nonneg_int(fallback_tokens):
        return ('tok', int(fallback_tokens))
    return None


def _sigs_match_stale(cand_sig, pre_sig):
    if cand_sig is None or pre_sig is None:
        return False
    if cand_sig == pre_sig:
        return True
    if pre_sig[0] == 'tok' and cand_sig == (pre_sig[1], 0, 0, 0, 0, 0):
        return True
    if cand_sig[0] == 'tok' and pre_sig == (cand_sig[1], 0, 0, 0, 0, 0):
        return True
    return False


def _extract_msg_token_usage(msg, field):
    if not isinstance(msg, dict) or msg.get('role') != 'assistant':
        return None
    src = msg.get(field)
    if not isinstance(src, dict):
        return None
    tok = src.get('tokens') if _is_nonneg_int(src.get('tokens')) else src.get('total_tokens')
    if not _is_nonneg_int(tok):
        return None
    out = {'tokens': int(tok)}
    for k in ('input_tokens', 'cache_read_tokens', 'cache_write_tokens', 'output_tokens'):
        if _is_nonneg_int(src.get(k)):
            out[k] = int(src[k])
    if _is_nonneg_int(src.get('reasoning_tokens')) and int(src['reasoning_tokens']) > 0:
        out['reasoning_tokens'] = int(src['reasoning_tokens'])
    return out


def _sum_token_usage_entries(entries):
    valid = [e for e in (entries or ()) if isinstance(e, dict) and _is_nonneg_int(e.get('tokens'))]
    if not valid:
        return None
    if len(valid) == 1:
        return dict(valid[0])
    merged = {'tokens': sum(int(e['tokens']) for e in valid)}
    for k in ('input_tokens', 'cache_read_tokens', 'cache_write_tokens', 'output_tokens'):
        if any(k in e for e in valid):
            merged[k] = sum(int(e.get(k) or 0) for e in valid)
    reason_sum = sum(int(e.get('reasoning_tokens') or 0) for e in valid)
    if reason_sum > 0:
        merged['reasoning_tokens'] = reason_sum
    return merged


def _extract_transcript_delta_usage(delta_msgs):
    if not isinstance(delta_msgs, list) or not delta_msgs:
        return None
    tm_entries = []
    for msg in delta_msgs:
        item = _extract_msg_token_usage(msg, 'turn_metrics')
        if item is not None:
            tm_entries.append(item)
    if tm_entries:
        return _sum_token_usage_entries(tm_entries)
    sub_turn_usages = []
    current_turn_usage = None
    for msg in delta_msgs:
        if not isinstance(msg, dict):
            continue
        if msg.get('role') == 'user':
            if current_turn_usage is not None:
                sub_turn_usages.append(current_turn_usage)
                current_turn_usage = None
            continue
        item = _extract_msg_token_usage(msg, 'usage')
        if item is not None:
            current_turn_usage = item
    if current_turn_usage is not None:
        sub_turn_usages.append(current_turn_usage)
    return _sum_token_usage_entries(sub_turn_usages)


def _extract_step_turn_metrics(
    board,
    worker_sid,
    *,
    baseline_count=0,
    pre_usage_sig=None,
    is_reused_worker=False,
    duration_ms=0,
    allow_flush_wait=True,
):
    """Extract per-step turn metrics, preferring transcript deltas and guarding against stale cached usage."""
    metrics = {'duration_ms': max(0, int(duration_ms or 0))}
    if not worker_sid:
        return metrics
    baseline = max(0, int(baseline_count or 0))
    attempts = 3 if (is_reused_worker and pre_usage_sig is not None and allow_flush_wait) else 1

    tx_usage = None
    mem_usage = None
    mem_tok = None
    mem_sig = None

    for attempt in range(attempts):
        try:
            transcript_msgs = (read_raw_host_transcript(board, worker_sid) or {}).get('messages') or []
        except Exception:
            transcript_msgs = []
        tx_usage = _extract_transcript_delta_usage(transcript_msgs[baseline:])
        with board.lock:
            wtask = dict(board.sessions.get(worker_sid) or {})
        mem_usage = wtask.get('last_turn_usage')
        mem_tok = wtask.get('last_turn_tokens')
        mem_sig = _usage_signature(mem_usage, mem_tok)

        if tx_usage is not None:
            tx_sig = _usage_signature(tx_usage)
            if (
                is_reused_worker
                and pre_usage_sig is not None
                and _sigs_match_stale(tx_sig, pre_usage_sig)
                and _sigs_match_stale(mem_sig, pre_usage_sig)
            ):
                if attempt + 1 < attempts:
                    time.sleep(0.15)
                    continue
                tx_usage = None
                break
            break
        if (
            is_reused_worker
            and pre_usage_sig is not None
            and _sigs_match_stale(mem_sig, pre_usage_sig)
            and attempt + 1 < attempts
        ):
            time.sleep(0.15)
            continue
        break

    if tx_usage is not None:
        metrics.update(tx_usage)
        return metrics

    if mem_sig is not None and (
        not is_reused_worker
        or pre_usage_sig is None
        or not _sigs_match_stale(mem_sig, pre_usage_sig)
    ):
        if isinstance(mem_usage, dict):
            tot = mem_usage.get('tokens') if _is_nonneg_int(mem_usage.get('tokens')) else mem_usage.get('total_tokens')
            if _is_nonneg_int(tot):
                metrics['tokens'] = int(tot)
                metrics['input_tokens'] = int(mem_usage['input_tokens']) if _is_nonneg_int(mem_usage.get('input_tokens')) else 0
                metrics['cache_read_tokens'] = int(mem_usage['cache_read_tokens']) if _is_nonneg_int(mem_usage.get('cache_read_tokens')) else 0
                metrics['cache_write_tokens'] = int(mem_usage['cache_write_tokens']) if _is_nonneg_int(mem_usage.get('cache_write_tokens')) else 0
                metrics['output_tokens'] = int(mem_usage['output_tokens']) if _is_nonneg_int(mem_usage.get('output_tokens')) else 0
                if _is_nonneg_int(mem_usage.get('reasoning_tokens')) and int(mem_usage['reasoning_tokens']) > 0:
                    metrics['reasoning_tokens'] = int(mem_usage['reasoning_tokens'])
                return metrics
        if _is_nonneg_int(mem_tok):
            metrics['tokens'] = int(mem_tok)
    return metrics


def _execute_role_step(
    board,
    root_sid,
    team_cfg,
    role,
    instruction_text,
    *,
    image_paths=None,
    allow_delegation=False,
    expect_verdict=False,
    step_index=None,
    total_steps=None,
    user_goal='',
    role_mandates=None,
    phase_label='',
    harness_override=None,
    allow_cli_fallback=False,
    root_req_id=None,
    stop_event=None,
    worker_executor=None,
    effort_override=None,
    codex_options=None,
    defer_terminal_commit=False,
    turn_start_seq=0,
    force_fresh=False,
    direct_user_target=False,
    parallel_group=False,
    defer_commit=False,
    state_lock=None,
    verify_mode=None,
    verify_source=None,
    slot_id=None,
    instance_index=None,
    slice_label=None,
    scope_paths=None,
    worker_binding_role_id=None,
    parallel_scope_note=None,
    sibling_scope_paths=None,
    parallel_batch_id=None,
    parallel_size=None,
):
    """Run one role turn, sync delta context, capture reply + changed files, and commit to ledger."""
    if stop_event is not None and stop_event.is_set():
        raise InterruptedError('协同任务已停止')
    info = teams.get_team_session(root_sid)
    state = (info or {}).get('state', {})
    turn_read_only = bool(state.get('turn_read_only'))
    coordinated_workflow = bool(root_req_id and root_req_id.startswith('workflow_') and team_cfg.get('mode') == 'dynamic')
    coord_key = team_cfg.get('coordinator_role')
    is_coordinator = (team_cfg.get('mode') != 'pipeline') and bool(
        coord_key and (role.get('id') == coord_key or role.get('mention') == coord_key)
    ) and not (worker_binding_role_id and role.get('action_mode') in {'research', 'plan', 'review'})
    defer_terminal_commit = bool(defer_terminal_commit and is_coordinator and not turn_read_only)
    phase_label = phase_label or role.get('phase_label', '')
    with board.lock:
        root_task = dict(board.sessions.get(root_sid) or {})
    cwd = root_task.get('cwd') or ''
    root_provider = root_task.get('provider') or 'codex'
    binding_role_id = worker_binding_role_id or role['id']
    existing_worker = (info['workers'] if info else {}).get(role['id'])
    if coordinated_workflow and is_coordinator:
        actor_sid = state.get('workflow_actor_sid') or root_sid
        with board.lock:
            actor = dict(board.sessions.get(actor_sid) or {})
        if actor_sid != root_sid and (not actor or (existing_worker or {}).get('worker_session_id') != actor_sid):
            raise RuntimeError('工作流绑定的主控原会话已变更或离线')
        provider = actor.get('provider') or root_provider
        cwd = actor.get('cwd') or cwd
        role = dict(role, host=provider, model=actor.get('model') or '',
                    effort=actor.get('effort') or '', harness='auto')
        existing_worker = {
            'worker_session_id': actor_sid, 'provider': provider,
            'native_session_id': actor.get('native_session_id') or actor_sid,
            'cursor_seq': (existing_worker or {}).get('cursor_seq', 0),
        }
        original = (state.get('last_user_prompt') or '').split('\n', 1)[0]
        if original.startswith('<larkai-workflow-request>') and original not in instruction_text:
            instruction_text = original + '\n' + instruction_text
    elif coordinated_workflow and existing_worker and existing_worker.get('worker_session_id') in {
        root_sid, state.get('workflow_actor_sid')
    }:
        existing_worker = None
    if worker_binding_role_id:
        existing_worker = None
    if turn_read_only:
        role = dict(role, permission_mode='read_only')
        if root_req_id and root_req_id.startswith('workflow_'):
            role['workflow_read_only'] = True
    norm_verify = teams.normalize_verify_mode(verify_mode)
    if turn_read_only or is_coordinator:
        effective_verify, effective_verify_source = None, None
    elif norm_verify is not None:
        effective_verify = norm_verify
        effective_verify_source = verify_source or 'explicit'
    else:
        effective_verify, effective_verify_source = _resolve_step_verify_mode(
            role, None, brief=instruction_text, user_goal=user_goal,
        )
    if role['host'] == 'codex' and codex_options is None and not callable(worker_executor):
        codex_options = _normalize_codex_model_effort(board, role.get('model'), role.get('effort'))
    if existing_worker and (existing_worker.get('provider') or '').strip().lower() != role.get('host'):
        existing_worker = None
    is_root_worker = bool(existing_worker and existing_worker.get('worker_session_id') == root_sid)
    session_policy = teams.resolve_role_session_policy(
        team_cfg,
        role,
        is_coordinator=is_coordinator,
        is_root_worker=is_root_worker,
    )
    session_rotated = False
    rotation_reason = None
    can_rotate = not (is_coordinator or is_root_worker or (coordinated_workflow and is_coordinator))
    if can_rotate and existing_worker is not None:
        if force_fresh:
            existing_worker = None
            session_rotated = True
            rotation_reason = 'delegate_fresh'
        elif session_policy == 'fresh' and not (
            direct_user_target and str(role.get('session_policy') or 'auto').strip().lower() != 'fresh'
        ):
            existing_worker = None
            session_rotated = True
            rotation_reason = 'role_fresh_policy'
        elif session_policy == 'reuse_within_turn':
            prev_cursor = _safe_nonneg_int(existing_worker.get('cursor_seq'))
            with board.lock:
                wsession = dict(board.sessions.get(existing_worker['worker_session_id']) or {})
            ctx_tokens = _safe_nonneg_int(wsession.get('context_tokens'))
            ctx_window = _safe_nonneg_int(wsession.get('context_window'))
            compaction_cnt = _safe_nonneg_int(wsession.get('compaction_count'))
            total_tokens = _safe_nonneg_int(wsession.get('total_tokens'))
            if (
                isinstance(turn_start_seq, int)
                and not isinstance(turn_start_seq, bool)
                and turn_start_seq > 0
                and prev_cursor < turn_start_seq
            ):
                if ctx_tokens >= 120_000 or compaction_cnt >= 1 or total_tokens >= 2_000_000:
                    existing_worker = None
                    session_rotated = True
                    rotation_reason = 'new_turn_high_context'
            elif (
                (ctx_window > 0 and ctx_tokens >= int(ctx_window * INTRA_TURN_ROTATE_CONTEXT_RATIO))
                or (ctx_window == 0 and ctx_tokens >= INTRA_TURN_ROTATE_FALLBACK_TOKENS)
                or compaction_cnt >= 1
            ):
                existing_worker = None
                session_rotated = True
                rotation_reason = 'intra_turn_high_context'
    cursor_seq = (existing_worker or {}).get('cursor_seq', 0)
    planned_harness = harness_override or role.get('harness') or 'auto'
    harness_notice = ''
    host = role['host']
    app_model = (existing_worker or {}).get('app_model')
    override_app_model = bool(
        host == 'antigravity' and role.get('model')
        and (effort_override or role.get('level_model_override') or (app_model and app_model != role['model']))
    )
    if (
        host == 'antigravity'
        and override_app_model
        and existing_worker
        and not is_root_worker
        and (planned_harness == 'app' or (planned_harness == 'auto' and get_antigravity_transport_mode() == 'app'))
    ):
        with board.lock:
            worker_task = board.sessions.get(existing_worker['worker_session_id']) or {}
            is_app_worker = worker_task.get('endpoint') != 'antigravity_cli'
        if is_app_worker:
            _, _, agy_detail = check_native_harness_ready(board, 'antigravity')
            if agy_detail.get('direct') and not agy_detail.get('sidecar'):
                # Direct hub bridge natively supports `--model` on `new_conversation` without needing
                # the external sidecar (`send-message --as-user --model`). Rotate non-root worker
                # sub-sessions cleanly with full shared-ledger context instead of pausing.
                existing_worker = None
                cursor_seq = 0
                override_app_model = False
    if allow_cli_fallback and not harness_override and host in NATIVE_HARNESS_HOSTS:
        sidecar_needed = False
        if host == 'antigravity' and override_app_model and existing_worker:
            with board.lock:
                worker_task = board.sessions.get(existing_worker['worker_session_id']) or {}
                sidecar_needed = worker_task.get('endpoint') != 'antigravity_cli'
            sidecar_needed = sidecar_needed and (
                planned_harness == 'app' or (
                    planned_harness == 'auto' and get_antigravity_transport_mode() == 'app'
                )
            )
        if planned_harness == 'app' or sidecar_needed:
            ready, _, detail = check_native_harness_ready(board, host)
            if not ready or (sidecar_needed and not detail.get('sidecar')):
                cli_available = resolve_codex_cli() if host == 'codex' else antigravity_launch.resolve_agy()
                if cli_available:
                    planned_harness = harness_override = 'cli'
                    harness_notice = CLI_FALLBACK_NOTICE
    archive_mode = teams.resolve_role_archive_mode(
        team_cfg,
        role,
        is_coordinator=is_coordinator,
        is_root_worker=is_root_worker,
    )
    pre_worker_sid = (existing_worker or {}).get('worker_session_id')
    is_reused_worker = bool(pre_worker_sid)
    pre_wtask = {}
    pre_usage_sig = None
    if is_reused_worker:
        with board.lock:
            pre_wtask = dict(board.sessions.get(pre_worker_sid) or {})
        pre_usage_sig = _usage_signature(
            pre_wtask.get('last_turn_usage'),
            pre_wtask.get('last_turn_tokens'),
        )
    original = state.get('last_user_prompt') or ''
    _, mentioned_prompt = teams.parse_user_mention(original, teams.active_roles(team_cfg))

    full_prompt, _ = teams.build_worker_prompt_with_delta(
        root_sid,
        team_cfg,
        role,
        instruction_text,
        cursor_seq=cursor_seq,
        allow_delegation=allow_delegation,
        expect_verdict=expect_verdict,
        user_goal=user_goal,
        role_mandates=role_mandates,
        phase_label=phase_label,
        effective_level=role.get('effective_level'),
        action_mode=role.get('action_mode'),
        harness=planned_harness,
        is_coordinator=is_coordinator,
        is_root_worker=is_root_worker,
        turn_read_only=turn_read_only,
        user_input=step_index == 1 and bool(original) and instruction_text in {original, mentioned_prompt},
        verify_mode=effective_verify,
        parallel_scope_note=parallel_scope_note,
    )

    before_files = _snapshot_workspace_files(cwd)
    step_started_at = time.time()
    step_started_monotonic = time.monotonic()

    clean_slot_id = slot_id.strip() if isinstance(slot_id, str) and slot_id.strip() else None
    valid_instance_index = (
        instance_index
        if isinstance(instance_index, int) and not isinstance(instance_index, bool) and instance_index > 0
        else None
    )
    clean_slice_label = teams.normalize_delegate_slice(slice_label)
    norm_scope_paths = teams.normalize_delegate_scope(scope_paths)

    first_line = next((ln.strip() for ln in (instruction_text or '').splitlines() if ln.strip()), '')
    brief_text = (f"{phase_label}：{first_line}" if phase_label and first_line else (phase_label or first_line))[:96]
    active_brief = f'{harness_notice} · {brief_text}' if harness_notice and brief_text else harness_notice or brief_text
    role_slot = _make_active_role_slot(
        role,
        harness=planned_harness,
        worker_sid=None,
        brief=active_brief,
        slot_id=clean_slot_id,
        instance_index=valid_instance_index,
        slice_label=clean_slice_label,
        scope_paths=norm_scope_paths,
        phase_label=phase_label,
    )
    if parallel_group:
        _update_parallel_role_slot(
            root_sid,
            role['id'],
            state_lock,
            slot_id=clean_slot_id,
            slot=role_slot,
            worker_baseline=0,
            extra_updates={
                'status': 'running',
                'hold_coordinator_draft': False,
                'active_role_can_delegate': bool(allow_delegation),
                'stage_index': step_index,
                'total_stages': total_steps,
                'checkpoint': None,
                'last_error': None,
            },
        )
    else:
        teams.update_team_state(
            root_sid,
            status='running',
            active_roles=[role_slot],
            active_role_id=role['id'],
            active_role_name=role['name'],
            active_role_host=role['host'],
            phase_label=phase_label or None,
            active_worker_sid=None,
            active_worker_baseline=0,
            hold_coordinator_draft=defer_terminal_commit,
            active_role_can_delegate=bool(allow_delegation),
            active_harness=planned_harness,
            active_task_brief=active_brief,
            stage_index=step_index,
            total_stages=total_steps,
            checkpoint=None,
            last_error=None,
        )
    board.bump_event_seq()

    actual_harness = planned_harness
    baseline_count = 0
    pre_transcript_msgs = None
    try:
        if callable(worker_executor):
            if is_reused_worker and pre_worker_sid:
                try:
                    pre_transcript_msgs = list((read_raw_host_transcript(board, pre_worker_sid) or {}).get('messages') or [])
                    baseline_count = len(pre_transcript_msgs)
                except Exception:
                    pre_transcript_msgs = None
                    baseline_count = 0
            raw_reply, worker_sid = worker_executor(role, full_prompt, instruction_text)
            if worker_sid != pre_worker_sid:
                baseline_count = 0
                is_reused_worker = False
                pre_usage_sig = None
                pre_transcript_msgs = None
            if worker_sid:
                teams.bind_worker_session(root_sid, binding_role_id, worker_sid, role['host'], worker_sid)
                if parallel_group:
                    _update_parallel_role_slot(
                        root_sid,
                        role['id'],
                        state_lock,
                        slot_id=clean_slot_id,
                        slot_patch={'worker_sid': worker_sid, 'harness': actual_harness},
                    )
                eff_archive_mode = (
                    teams.resolve_role_archive_mode(
                        team_cfg,
                        role,
                        is_coordinator=is_coordinator,
                        is_root_worker=True,
                    )
                    if (worker_sid == root_sid and not is_root_worker)
                    else archive_mode
                )
                _notify_role_delegation(
                    board,
                    root_sid,
                    team_cfg,
                    role,
                    worker_sid,
                    archive_mode=eff_archive_mode,
                    actual_harness=actual_harness,
                    cwd=cwd,
                    worker_executor=worker_executor,
                )
        else:
            host = role['host']
            if host == 'codex':
                worker_sid, baseline_count, actual_harness = _launch_or_resume_codex_worker(
                    board, root_sid, role, cwd, full_prompt, instruction_text, image_paths, existing_worker,
                    harness_override=harness_override, codex_options=codex_options,
                    binding_role_id=binding_role_id,
                )
            elif host == 'claude':
                worker_sid, baseline_count, actual_harness = _launch_or_resume_claude_worker(
                    board, root_sid, role, cwd, full_prompt, instruction_text, image_paths, existing_worker,
                    harness_override=harness_override, binding_role_id=binding_role_id,
                )
            elif host == 'antigravity':
                worker_sid, baseline_count, actual_harness = _launch_or_resume_antigravity_worker(
                    board, root_sid, role, cwd, full_prompt, instruction_text, image_paths, existing_worker,
                    harness_override=harness_override, override_app_model=override_app_model,
                    binding_role_id=binding_role_id,
                )
            elif host == 'trae' and coordinated_workflow and is_coordinator:
                worker_sid, baseline_count, actual_harness = _resume_trae_coordinator(
                    board, existing_worker['worker_session_id'], full_prompt, instruction_text,
                )
            else:
                raise RuntimeError(f'不支持的角色宿主：{host}')

            if parallel_group:
                _update_parallel_role_slot(
                    root_sid,
                    role['id'],
                    state_lock,
                    slot_id=clean_slot_id,
                    slot_patch={'worker_sid': worker_sid, 'harness': actual_harness},
                    worker_baseline=baseline_count,
                )
            else:
                updated_slot = _make_active_role_slot(
                    role,
                    harness=actual_harness,
                    worker_sid=worker_sid,
                    brief=active_brief,
                    worker_baseline=baseline_count,
                    slot_id=clean_slot_id,
                    instance_index=valid_instance_index,
                    slice_label=clean_slice_label,
                    scope_paths=norm_scope_paths,
                    phase_label=phase_label,
                )
                teams.update_team_state(
                    root_sid,
                    active_roles=[updated_slot],
                    active_worker_sid=worker_sid,
                    active_worker_baseline=baseline_count,
                    active_harness=actual_harness,
                )
            board.bump_event_seq()
            eff_archive_mode = (
                teams.resolve_role_archive_mode(
                    team_cfg,
                    role,
                    is_coordinator=is_coordinator,
                    is_root_worker=True,
                )
                if (worker_sid == root_sid and not is_root_worker)
                else archive_mode
            )
            _notify_role_delegation(
                board,
                root_sid,
                team_cfg,
                role,
                worker_sid,
                archive_mode=eff_archive_mode,
                actual_harness=actual_harness,
                cwd=cwd,
                worker_executor=worker_executor,
            )
            if parallel_group:
                raw_reply = _await_worker_reply(
                    board,
                    root_sid,
                    worker_sid,
                    baseline_count,
                    stop_event,
                    role_id=role['id'],
                    slot_id=clean_slot_id,
                    parallel_group=True,
                    state_lock=state_lock,
                )
            else:
                raw_reply = _await_worker_reply(board, root_sid, worker_sid, baseline_count, stop_event)
    finally:
        if parallel_group:
            _update_parallel_role_slot(root_sid, role['id'], state_lock, slot_id=clean_slot_id, remove=True)
            board.bump_event_seq()
        else:
            teams.update_team_state(root_sid, active_roles=[])

    if not (raw_reply or '').strip():
        raise RuntimeError(
            f"角色「{role['name']}」（@{role['mention']}）执行结束但未返回任何有效内容，协同流程已终止，请重试或检查该宿主日志。"
        )

    after_files = _snapshot_workspace_files(cwd)
    changed_files = _diff_workspace_snapshots(before_files, after_files)
    scoped_changed_files = None
    if parallel_group and norm_scope_paths:
        scoped_changed_files = _filter_files_by_scope(changed_files, norm_scope_paths, fallback=False)
        if sibling_scope_paths is not None:
            # Snapshots are shared. Unclaimed changes still count when no own-scope file changed.
            if not scoped_changed_files:
                scoped_changed_files = _exclude_scope_files(changed_files, sibling_scope_paths)
            changed_files = scoped_changed_files
        else:
            changed_files = scoped_changed_files or changed_files
    control_reply = teams.strip_acceptance_tags(raw_reply)
    verdict, verdict_reason = teams.parse_verdict(control_reply) if expect_verdict else (None, '')
    delegations = (
        teams.parse_delegations_v4(control_reply, teams.active_roles(team_cfg))
        if allow_delegation else []
    )
    if is_coordinator and not turn_read_only:
        teams.upsert_acceptance_items(
            root_sid, teams.parse_acceptance_directives(raw_reply, include_meta=True), source='lead', updated_by='lead',
        )
    if not is_coordinator:
        delegations = [
            (target, brief, False, *options)
            for target, brief, _, *options in delegations
        ]
    step_duration_ms = max(0, round((time.monotonic() - step_started_monotonic) * 1000))
    step_turn_metrics = {'duration_ms': step_duration_ms}
    if worker_sid:
        with board.lock:
            wtask = dict(board.sessions.get(worker_sid) or {})
        if role.get('host') == 'antigravity' and worker_sid != root_sid:
            w_native = wtask.get('native_session_id')
            if w_native:
                schedule_hide_background_conversation(w_native, force=True)
        metrics_baseline = baseline_count
        if (
            callable(worker_executor)
            and is_reused_worker
            and pre_transcript_msgs
            and worker_sid != root_sid
            and pre_usage_sig is None
            and not (existing_worker or {}).get('cursor_seq')
            and pre_wtask.get('is_team_worker')
            and _usage_signature(wtask.get('last_turn_usage'), wtask.get('last_turn_tokens')) is None
        ):
            try:
                cur_msgs = (read_raw_host_transcript(board, worker_sid) or {}).get('messages') or []
            except Exception:
                cur_msgs = []
            if cur_msgs == pre_transcript_msgs:
                metrics_baseline = 0
        step_turn_metrics = _extract_step_turn_metrics(
            board,
            worker_sid,
            baseline_count=metrics_baseline,
            pre_usage_sig=pre_usage_sig,
            is_reused_worker=is_reused_worker,
            duration_ms=step_duration_ms,
        )

    effective_model, effective_effort = codex_options or (role['model'], role['effort'])
    delegated_to = [
        target['mention']
        for target, *_ in delegations
        if isinstance(target, dict) and target.get('mention')
    ]
    if team_cfg.get('mode') == 'pipeline':
        is_pipeline_final = bool(
            (total_steps and step_index and step_index >= total_steps and verdict != 'REVISE')
            or (role.get('pause_after') and verdict != 'REVISE')
        )
        is_intermediate_reply = not is_pipeline_final
    else:
        is_intermediate_reply = bool(delegated_to) or (not is_coordinator and not direct_user_target)
    reply_meta = {
        'role_name': role['name'],
        'mention': role['mention'],
        'color': role['color'],
        'host': role['host'],
        'harness': role['harness'],
        'actual_harness': actual_harness,
        **({'harness_notice': harness_notice} if harness_notice else {}),
        'model': effective_model or '',
        'permission_mode': role['permission_mode'],
        'effort': effective_effort or '',
        'effective_effort': effective_effort or '',
        **({'effort_override': effort_override} if effort_override else {}),
        **({'verify_mode': effective_verify} if effective_verify else {}),
        **({'verify_source': effective_verify_source} if effective_verify and effective_verify_source else {}),
        **({'session_rotated': True, 'rotation_reason': rotation_reason} if session_rotated else {}),
        **({'slot_id': clean_slot_id} if clean_slot_id else {}),
        **({'instance_index': valid_instance_index} if valid_instance_index else {}),
        **({'slice_label': clean_slice_label} if clean_slice_label else {}),
        **({'scope_paths': norm_scope_paths} if norm_scope_paths else {}),
        **({'parallel_batch_id': parallel_batch_id, 'parallel_size': parallel_size} if parallel_batch_id is not None else {}),
        'is_intermediate': is_intermediate_reply,
        **({'delegated_to': delegated_to} if delegated_to else {}),
        'phase_label': phase_label or '',
        **_role_routing_metadata(role, phase_label),
        'changed_files': changed_files,
        **({'scoped_changed_files': scoped_changed_files} if scoped_changed_files is not None else {}),
        'verdict': verdict,
        'step_index': step_index,
        'total_steps': total_steps,
        'turn_metrics': step_turn_metrics,
    }
    result = {
        'reply_meta': reply_meta,
        'seq': None,
        'raw_reply': raw_reply,
        'clean_reply': teams.clean_display_reply(raw_reply),
        'changed_files': changed_files,
        'verdict': verdict,
        'verdict_reason': verdict_reason,
        'delegations': delegations,
        'actual_harness': actual_harness,
        'worker_binding_role_id': binding_role_id,
    }

    if not defer_commit and not (defer_terminal_commit and not delegations and not teams.parse_wait_directive(control_reply)):
        _commit_role_reply(board, root_sid, role, result, clear_active_worker=not parallel_group)
    if worker_sid == root_sid and not callable(worker_executor):
        # The live transcript must keep its final phase until the reply is in the ledger.
        now_reset = time.time()
        with board.lock:
            rt = board.sessions.get(root_sid)
            if rt:
                rt.pop('worker_status', None)
                rt.pop('completed_at', None)
                rt.update(status='running', updated_at=now_reset, last_activity_at=now_reset)
            board.followups[root_sid] = {
                'provider': root_provider,
                'team_turn': True,
                'internal_team_step': True,
                'status': 'running',
                'error': None,
                'approval': None,
                'updated_at': now_reset,
                'submitted_at': step_started_at,
                'client_request_id': root_req_id,
                'original_prompt': state.get('last_user_prompt') or '',
            }
    return result


def _commit_role_reply(board, root_sid, role, result, gate_meta=None, *, clear_active_worker=False):
    meta = dict(result['reply_meta'])
    if gate_meta is not None:
        meta['final_gate'] = gate_meta
    seq = teams.append_ledger_entry(root_sid, 'role_reply', result['raw_reply'], role_id=role['id'], meta=meta)
    if clear_active_worker:
        teams.update_team_state(
            root_sid, active_worker_sid=None, active_worker_baseline=0, hold_coordinator_draft=False,
        )
    cursor_role_id = result.get('worker_binding_role_id') or role['id']
    teams.advance_worker_cursor(root_sid, cursor_role_id, seq)
    result['seq'] = seq
    board.bump_event_seq()


def _build_handoff_instruction(prev_role, prev_res, next_role, *, next_phase_label='', user_goal='', role_mandates=None):
    """Build a concrete, task-grounded handoff instruction for the downstream stage."""
    mandates = role_mandates if isinstance(role_mandates, dict) else {}
    next_mandate = (mandates.get(next_role['id']) or '').strip()
    reply_excerpt = (prev_res.get('clean_reply') or '').strip()[:1400]
    changed = prev_res.get('changed_files') or []
    parts = [
        f"上一棒 @{prev_role['mention']}（{prev_role['name']}）已完成当前阶段执行。",
    ]
    if changed:
        parts.append(f"上一棒变更/产出文件：{', '.join(changed[:25])}")
    if reply_excerpt:
        parts.append(f"上一棒核心结论与发现摘录：\n{reply_excerpt}")
    if next_mandate:
        parts.append(f"请严格按用户为你指定的本轮分工定位推进：\n{next_mandate}")
    elif next_phase_label:
        parts.append(f"请结合共享上下文与工作区最新状态，完成「{next_phase_label}」阶段职责。")
    else:
        parts.append("请结合共享上下文与工作区最新状态，完成你的职责任务。")
    if user_goal and not next_mandate:
        parts.append(f"（参考用户原始总目标：{user_goal[:600]}）")
    return '\n\n'.join(parts)


def _record_harness_pause_checkpoint(
    board,
    root_sid,
    pause,
    *,
    next_stage_index=0,
    pending_instruction='',
    pending_stage_plan=None,
    dynamic_resume_role_id=None,
    dynamic_coordinator_role_id=None,
    dynamic_remaining_delegations=None,
    dynamic_feedback_blocks=None,
    dynamic_hops=0,
    dynamic_handoff_logged=False,
    allow_cli_fallback=False,
    effort_override=None,
    force_fresh=False,
    verify_mode=None,
    parallel_meta=None,
    routing_meta=None,
    user_goal='',
    role_mandates=None,
    role_harness_overrides=None,
    revisions_used=0,
):
    """Record a Plan A `harness_unavailable` checkpoint and transition team state to `paused_checkpoint`."""
    paused_at = time.time()
    p_meta = _normalize_parallel_meta(parallel_meta)
    checkpoint = {
        'checkpoint_id': uuid.uuid4().hex[:12],
        'kind': 'harness_unavailable',
        'paused_at': paused_at,
        'auto_resume_until': paused_at + NATIVE_AUTO_RESUME_WINDOW,
        'next_stage_index': next_stage_index,
        'blocked_role_id': pause.role['id'],
        'blocked_role_name': pause.role['name'],
        'blocked_role_mention': pause.role['mention'],
        'blocked_host': pause.host,
        'reason': pause.reason,
        'can_fallback_cli': bool(pause.can_fallback_cli),
        **({'requires_sidecar': True} if pause.requires_sidecar else {}),
        'pending_instruction': pending_instruction,
        'pending_stage_plan': pending_stage_plan or [],
        'dynamic_resume_role_id': dynamic_resume_role_id,
        'dynamic_coordinator_role_id': dynamic_coordinator_role_id,
        'dynamic_remaining_delegations': list(dynamic_remaining_delegations or []),
        'dynamic_feedback_blocks': list(dynamic_feedback_blocks or []),
        'dynamic_hops': int(dynamic_hops or 0),
        'dynamic_handoff_logged': bool(dynamic_handoff_logged),
        'allow_cli_fallback': bool(allow_cli_fallback),
        'effort_override': effort_override,
        **({'force_fresh': True} if force_fresh else {}),
        **({'verify_mode': verify_mode} if verify_mode else {}),
        **({'slice': p_meta['slice']} if p_meta.get('slice') else {}),
        **({'scope': list(p_meta['scope'])} if p_meta.get('scope') else {}),
        **({'parallel': False} if p_meta.get('parallel') is False else {}),
        **({'routing_meta': routing_meta} if routing_meta else {}),
        'user_goal': user_goal,
        'role_mandates': role_mandates or {},
        'role_harness_overrides': dict(role_harness_overrides or {}),
        'revisions_used': revisions_used,
    }
    hint = (
        '请打开对应桌面端后点击「重试桌面原生继续」，或点击「本轮改用命令行通道继续」降级执行。'
        if pause.can_fallback_cli
        else '请先打开并连接对应桌面端后，点击「重试继续」。'
    )
    existing_entries = teams.list_ledger_entries(root_sid) or []
    last_entry = existing_entries[-1] if existing_entries else None
    last_meta = (last_entry or {}).get('meta') or {}
    duplicate_pause = (
        isinstance(last_entry, dict)
        and last_entry.get('entry_kind') == 'checkpoint'
        and last_meta.get('kind') == 'harness_unavailable'
        and last_meta.get('blocked_role_id') == pause.role['id']
    )
    if duplicate_pause and last_meta.get('checkpoint_id'):
        checkpoint['checkpoint_id'] = last_meta['checkpoint_id']
        paused_at = _timestamp_epoch(last_meta.get('paused_at') or last_entry.get('created_at')) or paused_at
        checkpoint.update(paused_at=paused_at, auto_resume_until=paused_at + NATIVE_AUTO_RESUME_WINDOW)
    else:
        teams.append_ledger_entry(
            root_sid,
            'checkpoint',
            f"{pause.reason}\n{hint}",
            role_id=pause.role['id'],
            meta=checkpoint,
        )
    teams.update_team_state(
        root_sid,
        active_role_id=None,
        active_role_name=None,
        active_role_host=None,
        active_worker_sid=None,
        active_roles=[],
        active_harness=None,
        active_task_brief=None,
        checkpoint=checkpoint,
    )
    board.bump_event_seq()
    return 'paused_checkpoint'


def _resolve_stage_plan(roles, stage_plan=None):
    """Resolve `stage_plan` specs into `[(role_dict, review_gate, phase_label), ...]`."""
    role_by_id = {r['id']: r for r in roles}
    resolved = []
    if isinstance(stage_plan, list) and stage_plan:
        for item in stage_plan:
            if not isinstance(item, dict):
                continue
            r = role_by_id.get(item.get('role_id'))
            if r is None:
                continue
            resolved.append({
                'role': r,
                'review_gate': bool(item.get('review_gate')),
                'phase_label': str(item.get('phase_label') or ''),
            })
    if not resolved:
        for idx, r in enumerate(roles):
            is_gate = bool(r.get('review_gate')) and idx > 0
            resolved.append({
                'role': r,
                'review_gate': is_gate,
                'phase_label': '验收门禁' if is_gate else '',
            })
    return resolved


def _run_pipeline_flow(
    board,
    root_sid,
    team_cfg,
    user_instruction,
    *,
    start_idx=0,
    stage_plan=None,
    user_goal='',
    role_mandates=None,
    harness_override=None,
    role_harness_overrides=None,
    root_req_id=None,
    initial_revisions=0,
    image_paths=None,
    stop_event=None,
    worker_executor=None,
):
    roles = teams.active_roles(team_cfg)
    plan = _resolve_stage_plan(roles, stage_plan)
    if not plan:
        raise RuntimeError('当前协同编队没有可执行阶段')
    serialized_plan = [
        {'role_id': item['role']['id'], 'review_gate': item['review_gate'], 'phase_label': item['phase_label']}
        for item in plan
    ]
    max_revisions = team_cfg.get('max_revisions', 2)
    revisions_used = max(0, int(initial_revisions or 0))
    idx = max(0, min(int(start_idx or 0), len(plan) - 1))
    current_instruction = user_instruction
    first_step = True
    overrides = dict(role_harness_overrides or {})
    if harness_override and 0 <= idx < len(plan):
        overrides[plan[idx]['role']['id']] = harness_override

    teams.update_team_state(root_sid, total_stages=len(plan), revision_count=revisions_used)

    while idx < len(plan):
        stage = plan[idx]
        role = stage['role']
        is_gate = bool(stage['review_gate']) and idx > 0
        phase_label = stage['phase_label']
        active_override = overrides.get(role['id'])
        p_verify, p_verify_source = _resolve_step_verify_mode(
            role,
            None,
            brief=current_instruction,
            user_goal=user_goal,
            prior_calls=revisions_used,
            is_revision=(revisions_used > 0),
        )
        try:
            res = _execute_role_step(
                board,
                root_sid,
                team_cfg,
                role,
                current_instruction,
                image_paths=image_paths if first_step else None,
                allow_delegation=False,
                expect_verdict=is_gate,
                step_index=idx + 1,
                total_steps=len(plan),
                user_goal=user_goal,
                role_mandates=role_mandates,
                phase_label=phase_label,
                harness_override=active_override,
                root_req_id=root_req_id,
                stop_event=stop_event,
                worker_executor=worker_executor,
                verify_mode=p_verify,
                verify_source=p_verify_source,
            )
        except _HarnessUnavailablePause as pause:
            return _record_harness_pause_checkpoint(
                board,
                root_sid,
                pause,
                next_stage_index=idx,
                pending_instruction=current_instruction,
                pending_stage_plan=serialized_plan,
                user_goal=user_goal,
                role_mandates=role_mandates,
                role_harness_overrides=overrides,
                revisions_used=revisions_used,
            )
        first_step = False

        if is_gate and res['verdict'] == 'REVISE' and revisions_used < max_revisions:
            revisions_used += 1
            teams.update_team_state(root_sid, revision_count=revisions_used)
            bounce_idx = idx - 1
            while bounce_idx > 0 and plan[bounce_idx]['review_gate']:
                bounce_idx -= 1
            prev_role = plan[bounce_idx]['role']
            reason_summary = (res['verdict_reason'] or res['clean_reply'])[:1800]
            teams.append_ledger_entry(
                root_sid,
                'handoff',
                f"发现需修复问题，打回 @{prev_role['mention']} 进行第 {revisions_used} 次闭环返修",
                role_id=role['id'],
                meta={
                    'from_role': role['name'],
                    'from_mention': role['mention'],
                    'from_host': role['host'],
                    **({'from_role_level': role['level']} if role.get('level') else {}),
                    'to_role': prev_role['name'],
                    'to_mention': prev_role['mention'],
                    'to_host': prev_role['host'],
                    'verdict': 'REVISE',
                    'revision_round': revisions_used,
                    'changed_files': res['changed_files'],
                    **_role_routing_metadata(prev_role, plan[bounce_idx]['phase_label']),
                },
            )
            board.bump_event_seq()
            current_instruction = (
                f"@{role['mention']}（{role['name']}）审查后要求返修（第 {revisions_used}/{max_revisions} 次），"
                f"请针对以下问题逐项修复并重新自检：\n\n{reason_summary}"
            )
            idx = bounce_idx
            continue

        if idx + 1 < len(plan):
            next_stage = plan[idx + 1]
            next_role = next_stage['role']
            next_instruction = _build_handoff_instruction(
                role,
                res,
                next_role,
                next_phase_label=next_stage['phase_label'],
                user_goal=user_goal,
                role_mandates=role_mandates,
            )
            if role.get('pause_after'):
                checkpoint = {
                    'checkpoint_id': uuid.uuid4().hex[:12],
                    'kind': 'stage_confirm',
                    'completed_stage_index': idx,
                    'next_stage_index': idx + 1,
                    'completed_role_name': role['name'],
                    'next_role_name': next_role['name'],
                    'next_role_mention': next_role['mention'],
                    'pending_instruction': next_instruction,
                    'pending_stage_plan': serialized_plan,
                    'user_goal': user_goal,
                    'role_mandates': role_mandates or {},
                    'role_harness_overrides': overrides,
                    'revisions_used': revisions_used,
                }
                teams.append_ledger_entry(
                    root_sid,
                    'checkpoint',
                    f"阶段「{role['name']}」已完成，暂停等待你确认后再交由 @{next_role['mention']}（{next_role['name']}）继续。",
                    role_id=role['id'],
                    meta=checkpoint,
                )
                teams.update_team_state(
                    root_sid,
                    active_role_id=None,
                    active_role_name=None,
                    active_role_host=None,
                    active_worker_sid=None,
                    active_roles=[],
                    active_harness=None,
                    checkpoint=checkpoint,
                )
                board.bump_event_seq()
                return 'paused_checkpoint'

            handoff_note = (
                f"已完成「{phase_label or role['name']}」，交接给 @{next_role['mention']}（{next_role['name']}）"
                + (f"执行「{next_stage['phase_label']}」" if next_stage['phase_label'] else '继续执行')
            )
            teams.append_ledger_entry(
                root_sid,
                'handoff',
                handoff_note,
                role_id=role['id'],
                meta={
                    'from_role': role['name'],
                    'from_mention': role['mention'],
                    'from_host': role['host'],
                    **({'from_role_level': role['level']} if role.get('level') else {}),
                    'to_role': next_role['name'],
                    'to_mention': next_role['mention'],
                    'to_host': next_role['host'],
                    'verdict': res['verdict'],
                    'changed_files': res['changed_files'],
                    **_role_routing_metadata(next_role, next_stage['phase_label']),
                },
            )
            board.bump_event_seq()
            current_instruction = next_instruction
        idx += 1
    return 'completed'


_COMPLETION_CLAIM_RE = re.compile(
    r'(?:已(?:经|全部)?(?:完成|通过|实现|修复|部署|交付|验收)|全部达标|验收通过|回测通过|交付完成)'
)
_UNFINISHED_CLAIM_RE = re.compile(r'(?:尚未|未|还没|没有|待)完成|(?:尚未|还没|没有)通过')
_CLOSING_REQUEST_RE = re.compile(r'结单|验收|终验|按已有回执|交付汇报|收口')


def _audit_closing_reply(
    board, root_sid, team_cfg, role, result, gate_cfg, cwd, *, user_goal, turn_user_text,
    turn_start_seq, initial_workspace, round_number, emergency_hop, stop_event,
):
    entries = teams.list_ledger_entries(root_sid, after_seq=turn_start_seq)
    roles = {member['id']: member for member in teams.active_roles(team_cfg)}
    receipts, receipt_entries, executed_roles = [], [], []
    changed_files = list(result['changed_files'])
    last_executed_seq = 0
    for entry in entries:
        if entry['entry_kind'] != 'role_reply':
            continue
        role_id = entry['role_id']
        meta = entry['meta']
        current_files = meta.get('changed_files') or []
        changed_files.extend(current_files)
        # Earlier coordinator replies are intermediate plans, not raw verification evidence.
        if role_id == role['id']:
            continue
        permission = meta.get('permission_mode') or roles.get(role_id, {}).get('permission_mode')
        if permission in {'write', 'standard'}:
            executed_roles.append(role_id)
            last_executed_seq = entry['seq']
        receipt_entries.append(entry)
        receipts.append(_gate_receipt(entry))

    workspace = _snapshot_workspace_files(cwd)
    items = teams.list_acceptance_items(root_sid)
    draft = result['clean_reply']
    turn_read_only = ((teams.get_team_session(root_sid) or {}).get('state') or {}).get('turn_read_only')
    changed_file_count, changed_lines = _measure_turn_change_scope(
        cwd, initial_workspace, workspace, changed_files,
    )
    has_failure_signal = _receipts_have_failure_signal(receipt_entries)
    explicit_full_verification = bool(
        _FULL_VERIFY_DEMAND_RE.search(turn_user_text or '') or _FULL_VERIFY_DEMAND_RE.search(user_goal or '')
    )
    has_passing_verification = (not has_failure_signal) and _receipts_have_passing_verification(
        receipt_entries, changed_files=changed_files, changed_file_count=changed_file_count,
    )
    pure_query = teams.is_acceptance_query(turn_user_text)
    explicit_closing_request = (not pure_query) and bool(_CLOSING_REQUEST_RE.search(turn_user_text or ''))
    turn_ctx = {
        'turn_read_only': turn_read_only,
        'executed_roles': executed_roles,
        'changed_files': changed_files,
        'workspace_changed': bool(_diff_workspace_snapshots(initial_workspace, workspace)),
        'previous_rejection': round_number > 1,
        'acceptance_items': items,
        'pure_query': pure_query,
        'explicit_closing_request': explicit_closing_request,
        'claims_completion': bool(_COMPLETION_CLAIM_RE.search(_UNFINISHED_CLAIM_RE.sub('', draft))),
        'changed_file_count': changed_file_count,
        'changed_lines': changed_lines,
        'has_failure_signal': has_failure_signal,
        'explicit_full_verification': explicit_full_verification,
        'has_passing_verification': has_passing_verification,
    }
    gate_mode = final_gate.classify_gate_mode(team_cfg, turn_ctx)
    if gate_mode == 'skip' or not final_gate.should_run_final_gate(team_cfg, turn_ctx):
        return None

    # A direct @role turn may have produced the evidence before the closing turn.
    # Recover it only after the current-turn trigger decision.
    if not receipts and any(item['required'] and item['status'] in ('pending', 'failed') for item in items):
        for entry in reversed(teams.list_ledger_entries(root_sid)):
            meta = entry['meta']
            if entry['entry_kind'] == 'gate' and meta.get('gate_verdict') == 'PASS':
                break
            if (entry['entry_kind'] == 'role_reply' and entry['role_id'] not in (None, role['id'])
                    and not meta.get('imported_baseline')):
                receipts.append(_gate_receipt(entry))
                if len(receipts) == 6:
                    break
        receipts.reverse()

    target = final_gate.resolve_gate_target(
        team_cfg, cwd, coordinator_host=result['reply_meta'].get('host'), gate_mode=gate_mode,
    )
    audit_meta = {
        'round': round_number, 'max_rejections': gate_cfg['max_rejections'],
        'model': target['model'], 'effort': target['effort'], 'host': target['host'],
        'gate_tier': target.get('gate_tier', gate_mode),
        'same_family_fallback': target['same_family_fallback'],
    }
    teams.update_team_state(
        root_sid, active_role_id='__final_gate__', active_role_name='终验门禁', active_role_host=target['host'],
        active_harness='cli', active_worker_sid=None, active_roles=[], active_role_can_delegate=False,
        phase_label='终验门禁核对中', active_task_brief='正在以独立冷上下文核对验收清单与原始实测回执…',
        final_gate_state={'status': 'running', 'emergency_hop': emergency_hop, **audit_meta},
    )
    board.bump_event_seq()
    audit = final_gate.evaluate(
        target, cwd, user_goal=user_goal, items=items, receipts=receipts,
        workspace_status=[f'{state[0]} {path}' for path, state in sorted(workspace.items())],
        draft=draft, turn_user_prompt=turn_user_text or '', stop_event=stop_event,
    )
    if stop_event is not None and stop_event.is_set():
        raise InterruptedError('协同任务已停止')
    if audit['verdict'] == 'PASS':
        reviewed = {item['item_key']: (item['id'], item['updated_at']) for item in items}
        current_items = {item['item_key']: item for item in teams.list_acceptance_items(root_sid)}
        changed_items = [
            item for item in current_items.values()
            if item['required'] and item['status'] in ('pending', 'failed')
            and reviewed.get(item['item_key']) != (item['id'], item['updated_at'])
        ]
        last_rejection = next((
            entry for entry in reversed(entries) if entry['entry_kind'] == 'gate'
            and entry['meta'].get('gate_verdict') == 'REJECT'
        ), None)
        outstanding = []
        if last_rejection and last_executed_seq < last_rejection['seq'] and not result['changed_files']:
            for issue in last_rejection['meta'].get('hard_issues') or []:
                key = issue.get('item_key') or ''
                if issue['action_required'] == 'needs_execution' and (
                    not key or (key in current_items and current_items[key]['status'] != 'waived')
                ):
                    outstanding.append(issue)
        if outstanding:
            audit = {
                'verdict': 'REJECT',
                'summary': '上一轮要求返修或补测，仍缺少新的执行回执。',
                'hard_issues': outstanding,
            }
        elif changed_items:
            audit = {
                'verdict': 'REJECT',
                'summary': '审查期间验收清单已更新，请按最新要求核对。',
                'hard_issues': [{
                    'category': 'unmet_criterion', 'item_key': item['item_key'],
                    'reason': f"验收项已新增或重开，需核对新证据：{item['text']}",
                    'action_required': 'needs_execution',
                } for item in changed_items],
            }
    verdict = audit['verdict']
    if verdict in {'PASS', 'REJECT'}:
        updates = [
            update for update in audit.get('item_updates', ())
            if verdict == 'PASS' or update.get('status') == 'failed'
        ]
        if verdict == 'REJECT':
            updated_keys = {update['item_key'] for update in updates}
            updates.extend({
                'item_key': issue['item_key'], 'status': 'failed', 'evidence': issue['reason'],
            } for issue in audit.get('hard_issues', ()) if (
                issue['category'] == 'unmet_criterion' and issue['item_key'] not in updated_keys
            ))
        teams.apply_gate_acceptance_updates(root_sid, updates, snapshot=items)
    if verdict == 'REJECT' and round_number > gate_cfg['max_rejections']:
        verdict = 'FUSE_WARNING'
    compact_goal = ' '.join((turn_user_text or user_goal or '').strip().split())
    if len(compact_goal) > 120:
        compact_goal = compact_goal[:119] + '…'
    audit_meta['target_goal_snippet'] = compact_goal
    audit_meta['gate_verdict'] = verdict
    audit_meta.update({key: audit[key] for key in ('summary', 'hard_issues', 'error') if key in audit})
    if isinstance(audit_meta.get('hard_issues'), list):
        items_by_key = {
            item['item_key']: item for item in (items or ())
            if isinstance(item, dict) and item.get('item_key')
        }
        enriched_issues = []
        for issue in audit_meta['hard_issues']:
            if isinstance(issue, dict):
                copied = dict(issue)
                key = copied.get('item_key') or ''
                if key in items_by_key and 'item_text' not in copied:
                    copied['item_text'] = items_by_key[key]['text']
                enriched_issues.append(copied)
            else:
                enriched_issues.append(issue)
        audit_meta['hard_issues'] = enriched_issues
    if verdict == 'REJECT':
        audit_meta['next_step_hint'] = '已自动退回主控按上述问题补充处理，完成后将再次复核。'
    elif verdict == 'FUSE_WARNING':
        audit_meta['next_step_hint'] = (
            '已达到自动复核打回上限，上方已展示当前回复；你可直接采纳、继续追问，或在顶部验收清单中豁免/删除不适用项。'
        )
    title = {
        'PASS': '终验门禁通过',
        'REJECT': '终验门禁拦截打回',
        'FUSE_WARNING': '终验门禁熔断警示，待人工裁决',
        'ERROR': '终验门禁暂不可用',
    }[verdict]
    teams.append_ledger_entry(root_sid, 'gate', title, meta=audit_meta)
    teams.update_team_state(
        root_sid, active_role_id=None, active_role_name=None, active_role_host=None,
        active_roles=[], active_task_brief=None, active_harness=None, phase_label=None,
        final_gate_state={'status': verdict.lower(), 'emergency_hop': emergency_hop, **audit_meta},
    )
    board.bump_event_seq()
    return audit_meta


def _gate_receipt(entry):
    return {
        'role': entry['role_id'],
        'seq': entry['seq'],
        'reply': entry['text'],
        'changed_files': entry['meta'].get('changed_files') or [],
    }


def _gate_rework_instruction(audit):
    actions = {
        'needs_execution': '必须真实返修或补测并取得新回执',
        'needs_report_fix': '按照实际证据补齐报告的三栏披露',
        'needs_user_waiver': '确需豁免时通过 ask_question 解释原因并请用户明确裁决',
    }
    lines = [
        '终验门禁驳回单。刚才的草稿已暂扣，以下问题解决后才能再次申请结单。',
        audit.get('summary') or '',
    ]
    for index, issue in enumerate(audit.get('hard_issues') or [], 1):
        key = issue.get('item_key') or '覆盖或披露要求'
        action = actions.get(issue.get('action_required'), '核查原始回执后修复')
        lines.append(f"{index}. [{key}] {issue['reason']}。处理要求：{action}。")
    lines.append('可继续委派相关执行与验证角色。仅修改措辞无法替代真实执行，只有用户可豁免验收项。')
    return '\n'.join(lines)


def _normalize_parallel_meta(raw):
    if not isinstance(raw, dict):
        return {}
    out = {}
    slice_label = teams.normalize_delegate_slice(raw.get('slice'))
    if slice_label:
        out['slice'] = slice_label
    scope_paths = teams.normalize_delegate_scope(raw.get('scope'))
    if scope_paths:
        out['scope'] = scope_paths
    if raw.get('parallel') is False:
        out['parallel'] = False
    return out


def _normalize_routing_meta(raw):
    raw = raw if isinstance(raw, dict) else {}
    level = teams.normalize_role_level(raw.get('level'))
    action = teams.normalize_action_mode(raw.get('action_mode'))
    return {
        **({'level': level} if level else {}),
        **({'action_mode': action} if action else {}),
    }


def _normalize_delegation_tuple(item, *, include_parallel=False, include_routing=False):
    if len(item) >= 7:
        base = item[:6]
        p_meta = _normalize_parallel_meta(item[6])
    elif len(item) == 6:
        base = item
        p_meta = {}
    elif len(item) == 5:
        base = (*item, None)
        p_meta = {}
    else:
        base = (*item, False, None)
        p_meta = {}
    if include_routing:
        return (*base, p_meta, _normalize_routing_meta(item[7] if len(item) >= 8 else None))
    if include_parallel:
        return (*base, p_meta)
    return base


def _normalize_delegation_tuple_v3(item):
    return _normalize_delegation_tuple(item, include_parallel=True)


def _serialize_delegation_item(item, *, handoff_logged=False):
    role, brief, fallback, effort, fresh, verify_mode, parallel_meta, routing_meta = _normalize_delegation_tuple(
        item, include_routing=True,
    )
    data = {
        'role_id': role['id'],
        'brief': brief,
        'allow_cli_fallback': bool(fallback),
        'effort_override': effort,
    }
    if fresh:
        data['force_fresh'] = True
    norm_verify = teams.normalize_verify_mode(verify_mode)
    if norm_verify:
        data['verify_mode'] = norm_verify
    if parallel_meta.get('slice'):
        data['slice'] = parallel_meta['slice']
    if parallel_meta.get('scope'):
        data['scope'] = list(parallel_meta['scope'])
    if parallel_meta.get('parallel') is False:
        data['parallel'] = False
    if routing_meta:
        data['routing_meta'] = routing_meta
    if handoff_logged:
        data['handoff_logged'] = True
    return data


def _apply_level_and_mode_routing(target_role, *, level_override=None, action_mode=None, effort_override=None):
    role = dict(target_role)
    override = teams.normalize_role_level(level_override)
    level = override or teams.normalize_role_level(role.get('level'))
    action = teams.normalize_action_mode(action_mode)
    if level:
        role['effective_level'] = level
    if action:
        role['action_mode'] = action

    if action == 'research':
        if role['host'] != 'antigravity':
            role['worker_binding_role_id'] = f"{role['id']}#research"
        role.update(host='antigravity', harness='auto', model='gemini-4-neon-medium',
                    effort='medium', permission_mode='read_only', archive_mode='read_only',
                    session_policy='fresh', phase_label='只读调研')
    elif action == 'plan':
        role.update(permission_mode='read_only', archive_mode='read_only', phase_label='方案规划')
    elif action == 'review':
        role.update(permission_mode='read_only', archive_mode='read_only', session_policy='fresh',
                    review_gate=True, phase_label='代码审查')
    elif action == 'ops':
        if role.get('permission_mode') == 'write':
            role['permission_mode'] = 'standard'
        role['phase_label'] = '部署回测'
    elif action == 'code':
        role['phase_label'] = '轻量修改' if level == '1-2' else '核心实现'

    if action != 'research' and override and not teams.normalize_delegate_effort(effort_override):
        current_effort = teams.normalize_delegate_effort(role.get('effort'))
        target_effort = {'1-2': 'medium', '2-1': 'high', '2-2': 'high', '3-1': 'xhigh'}[override]
        if override != '1-2' or current_effort in {'high', 'xhigh', 'max'}:
            role = apply_step_effort_override(role, target_effort)
            if role['host'] == 'antigravity' and role.get('model') != target_role.get('model'):
                role['level_model_override'] = True
    return role


def _route_dynamic_delegation(item, coordinator_id):
    role, _, _, effort_override, _, _, _, routing = item
    routed = _apply_level_and_mode_routing(
        role, level_override=routing.get('level'), action_mode=routing.get('action_mode'),
        effort_override=effort_override,
    )
    if role['id'] == coordinator_id and routed.get('action_mode') in {'research', 'plan', 'review'}:
        routed.setdefault('worker_binding_role_id', f"{role['id']}#{routed['action_mode']}")
    return routed


def _prepare_dynamic_step_role(board, target_role, effort_override, worker_executor):
    step_role = apply_step_effort_override(target_role, effort_override)
    codex_options = None
    if step_role['host'] == 'codex' and (effort_override or not callable(worker_executor)):
        codex_options = _normalize_codex_model_effort(board, step_role.get('model'), step_role.get('effort'))
        step_role.update(model=codex_options[0] or '', effort=codex_options[1] or '')
    return step_role, codex_options


def _format_delegation_feedback(target_role, sub_res, *, slice_label=None):
    resolved_slice = teams.normalize_delegate_slice(
        slice_label if slice_label is not None else (sub_res.get('reply_meta') or {}).get('slice_label')
    )
    slice_part = f" · {resolved_slice}" if resolved_slice else ''
    files_info = f"\n变更文件：{', '.join(sub_res['changed_files'])}" if sub_res['changed_files'] else ''
    verdict_info = f"\n评审结论：{sub_res['verdict']}" if sub_res['verdict'] else ''
    return (
        f"[@{target_role['mention']} {target_role['name']}{slice_part} 执行反馈]{verdict_info}{files_info}\n"
        f"{sub_res['clean_reply'][:3000]}"
    )


def _build_handoff_meta(
    current_role,
    target_role,
    step_role,
    *,
    changed_files,
    effort_override,
    force_fresh=False,
    verify_mode=None,
    parallel_batch_id=None,
    parallel_size=None,
    slice_label=None,
    scope_paths=None,
    instance_index=None,
):
    meta = {
        'from_role': current_role['name'],
        'from_mention': current_role['mention'],
        'from_host': current_role['host'],
        **{f'from_{key}': value for key, value in _role_routing_metadata(current_role).items()},
        'to_role': target_role['name'],
        'to_mention': target_role['mention'],
        'to_host': step_role['host'],
        'changed_files': changed_files,
        'effort_override': effort_override,
        'effective_effort': step_role['effort'],
        'effective_model': step_role['model'],
        **_role_routing_metadata(step_role),
    }
    if verify_mode:
        meta['verify_mode'] = verify_mode
    if parallel_batch_id is not None:
        meta['parallel_batch_id'] = parallel_batch_id
        meta['parallel_size'] = parallel_size
    clean_slice = teams.normalize_delegate_slice(slice_label)
    if clean_slice:
        meta['slice_label'] = clean_slice
    norm_scope = teams.normalize_delegate_scope(scope_paths)
    if norm_scope:
        meta['scope_paths'] = norm_scope
    if isinstance(instance_index, int) and not isinstance(instance_index, bool) and instance_index > 0:
        meta['instance_index'] = instance_index
    if force_fresh:
        meta['force_fresh'] = True
        meta['session_rotated'] = True
        meta['rotation_reason'] = 'delegate_fresh'
    return meta


def _build_parallel_scope_note(batch, batch_slot_infos, b_idx):
    my_info = batch_slot_infos[b_idx]
    my_scopes = my_info.get('scope_paths') or []
    if not my_scopes:
        return None
    my_slice = my_info.get('slice_label') or f"切片#{my_info.get('instance_index') or (b_idx + 1)}"
    sibling_lines = []
    for sib_idx, sib_tuple in enumerate(batch):
        if sib_idx == b_idx:
            continue
        sib_role = sib_tuple[0]
        sib_info = batch_slot_infos[sib_idx]
        sib_scopes = sib_info.get('scope_paths') or []
        if not sib_scopes:
            continue
        sib_name = sib_info.get('slice_label') or f"@{sib_role['mention']}#{sib_info.get('instance_index') or (sib_idx + 1)}"
        sibling_lines.append(f"- {sib_name}（@{sib_role['mention']}）：{', '.join(sib_scopes)}")
    lines = [
        f"本分片【{my_slice}】允许修改的唯一文件边界（scope）：{', '.join(my_scopes)}",
    ]
    if sibling_lines:
        lines.append("同批其他并行切片负责的文件边界（严禁越界触碰）：\n" + "\n".join(sibling_lines))
    lines.append("请勿修改上述 scope 之外的共享入口或其他切片文件，并发期间勿执行全量测试或全局打包。")
    return "\n".join(lines)


def _run_dynamic_flow(
    board,
    root_sid,
    team_cfg,
    start_role,
    instruction_text,
    *,
    user_goal='',
    turn_start_seq=0,
    turn_user_text='',
    role_mandates=None,
    harness_override=None,
    resume_frame=None,
    root_req_id=None,
    image_paths=None,
    stop_event=None,
    worker_executor=None,
    direct_mention=False,
):
    max_hops = team_cfg.get('max_hops', 12)
    raw_cycle_limit = team_cfg.get('max_role_cycles', CONVERGENCE_ROLE_CYCLE_LIMIT)
    try:
        role_cycle_limit = max(0, min(20, int(CONVERGENCE_ROLE_CYCLE_LIMIT if raw_cycle_limit is None else raw_cycle_limit)))
    except (TypeError, ValueError):
        role_cycle_limit = CONVERGENCE_ROLE_CYCLE_LIMIT
    frame = dict(resume_frame) if isinstance(resume_frame, dict) else None
    hops = int((frame or {}).get('hops') or 0)
    current_role = start_role
    current_prompt = instruction_text
    first_step = frame is None
    step_harness_override = harness_override
    pending_coordinator_summary = False
    role_call_counts = {}
    state_lock = threading.RLock()
    initial_state = (teams.get_team_session(root_sid) or {}).get('state') or {}
    gate_state = initial_state.get('final_gate_state') or {}
    write_role_ids = set()

    def track_writer(role_id, permission, changed):
        if changed and permission in {'write', 'standard'} and not initial_state.get('turn_read_only'):
            write_role_ids.add(role_id)

    def track_step_writer(role, result):
        meta = result['reply_meta']
        track_writer(role['id'], meta['permission_mode'], meta.get('scoped_changed_files', result['changed_files']))

    if (frame is not None or gate_state.get('status') == 'reject') and not initial_state.get('turn_read_only'):
        entries = teams.list_ledger_entries(root_sid, after_seq=turn_start_seq)
        scopes_by_batch = {}
        for entry in entries:
            meta = entry['meta']
            if entry['entry_kind'] == 'handoff' and meta.get('parallel_batch_id') and meta.get('scope_paths'):
                scopes_by_batch.setdefault(meta['parallel_batch_id'], []).append(meta['scope_paths'])
        for entry in entries:
            if entry['entry_kind'] != 'role_reply':
                continue
            meta = entry['meta']
            changed = meta.get('scoped_changed_files', meta.get('changed_files'))
            if changed == [] and meta.get('permission_mode') == 'write' and meta.get('parallel_batch_id'):
                # Older replies kept the raw snapshot diff when scoped changes were empty.
                sibling_scopes = [
                    path for scope in scopes_by_batch.get(meta['parallel_batch_id'], ())
                    if scope != meta.get('scope_paths') for path in scope
                ]
                changed = _exclude_scope_files(meta.get('changed_files') or [], sibling_scopes)
            track_writer(entry['role_id'], meta.get('permission_mode'), changed)

    gate_rejects = int(gate_state.get('round') or 0) if gate_state.get('status') == 'reject' else 0
    emergency_hop = bool(gate_state.get('emergency_hop'))
    max_hops = min(40, max_hops + int(emergency_hop))
    gate_cfg = teams.normalize_final_gate(team_cfg.get('final_gate'))
    gate_enabled = gate_cfg['enabled'] and not initial_state.get('turn_read_only')
    with board.lock:
        gate_cwd = (board.sessions.get(root_sid) or {}).get('cwd') or ''
    initial_workspace = _snapshot_workspace_files(gate_cwd) if gate_enabled else {}

    while hops <= max_hops or pending_coordinator_summary:
        if frame is not None and frame.get('blocked_role') is not None:
            # Resuming mid-delegation batch: run the previously blocked sub-worker and any
            # remaining sibling delegations, then hand all collected feedback back to current_role.
            delegations = [(
                frame['blocked_role'], frame.get('blocked_brief') or current_prompt,
                frame.get('allow_cli_fallback') is True, frame.get('effort_override'),
                frame.get('force_fresh') is True,
                teams.normalize_verify_mode(frame.get('verify_mode')),
                _normalize_parallel_meta(frame.get('blocked_parallel_meta')),
                _normalize_routing_meta(frame.get('blocked_routing_meta')),
            ), *[
                _normalize_delegation_tuple(item, include_routing=True)
                for item in (frame.get('remaining_delegations') or [])
            ]]
            feedback_blocks = list(frame.get('feedback_blocks') or [])
            resumed_first_handoff_logged = bool(frame.get('handoff_logged'))
            prelogged_indices = set(frame.get('prelogged_indices') or ())
            if resumed_first_handoff_logged:
                prelogged_indices.add(0)
            resumed_first_override = step_harness_override
            step_harness_override = None
            res_changed_files = []
            frame = None
        else:
            pending_coordinator_summary = False
            can_del = bool(current_role.get('can_delegate')) and hops < max_hops and len(teams.active_roles(team_cfg)) > 1
            active_override = step_harness_override
            step_harness_override = None
            try:
                res = _execute_role_step(
                    board,
                    root_sid,
                    team_cfg,
                    current_role,
                    current_prompt,
                    image_paths=image_paths if first_step else None,
                    allow_delegation=can_del,
                    expect_verdict=False,
                    step_index=hops + 1,
                    total_steps=None,
                    user_goal=user_goal,
                    role_mandates=role_mandates,
                    harness_override=active_override,
                    root_req_id=root_req_id,
                    stop_event=stop_event,
                    worker_executor=worker_executor,
                    defer_terminal_commit=gate_enabled,
                    turn_start_seq=turn_start_seq,
                    direct_user_target=bool(direct_mention and first_step),
                    state_lock=state_lock,
                )
            except _HarnessUnavailablePause as pause:
                return _record_harness_pause_checkpoint(
                    board,
                    root_sid,
                    pause,
                    dynamic_resume_role_id=current_role['id'],
                    dynamic_hops=hops,
                    pending_instruction=current_prompt,
                    user_goal=user_goal,
                    role_mandates=role_mandates,
                )
            first_step = False
            track_step_writer(current_role, res)
            delegations = [
                _normalize_delegation_tuple(item, include_routing=True)
                for item in (res['delegations'] or [])
            ]
            if not delegations or not can_del:
                if res['seq'] is not None:
                    return 'completed'
                audit = _audit_closing_reply(
                    board, root_sid, team_cfg, current_role, res, gate_cfg, gate_cwd,
                    user_goal=user_goal, turn_user_text=turn_user_text, turn_start_seq=turn_start_seq,
                    initial_workspace=initial_workspace, round_number=gate_rejects + 1,
                    emergency_hop=emergency_hop, stop_event=stop_event,
                )
                if not audit or audit['gate_verdict'] != 'REJECT':
                    _commit_role_reply(board, root_sid, current_role, res, gate_meta=audit, clear_active_worker=True)
                    return 'completed'
                gate_rejects += 1
                if not emergency_hop and hops >= max_hops - 1 and max_hops < 40:
                    max_hops += 1
                    emergency_hop = True
                    teams.update_team_state(root_sid, final_gate_state={
                        'status': 'reject', 'emergency_hop': True, **audit,
                    })
                pending_coordinator_summary = True
                current_prompt = _gate_rework_instruction(audit)
                continue
            feedback_blocks = []
            resumed_first_handoff_logged = False
            prelogged_indices = set()
            resumed_first_override = None
            res_changed_files = res['changed_files']

        coord_id = teams.coordinator_role_id(team_cfg)
        routed_roles = [_route_dynamic_delegation(item, coord_id) for item in delegations]
        last_executed_role = None
        pos = 0
        while pos < len(delegations):
            target_role, brief, allow_cli_fallback, effort_override, force_fresh, explicit_verify, parallel_meta, routing_meta = delegations[pos]
            routed_role = routed_roles[pos]
            skip_handoff_log = pos in prelogged_indices
            if hops >= max_hops and not skip_handoff_log:
                break
            if routed_role.get('review_gate') and target_role['id'] in write_role_ids:
                if not skip_handoff_log:
                    hops += 1
                    teams.update_team_state(root_sid, hop_count=hops)
                feedback = (
                    f"已阻止 @{target_role['mention']} 审查自己在本轮的改动。"
                    '请将代码审查转交给本轮未参与写入的异构角色复核。'
                )
                meta = _build_handoff_meta(
                    current_role, target_role, routed_role,
                    changed_files=res_changed_files, effort_override=effort_override,
                )
                teams.append_ledger_entry(
                    root_sid, 'handoff', feedback, role_id=current_role['id'],
                    meta=dict(meta, self_review_blocked=True),
                )
                board.bump_event_seq()
                feedback_blocks.append(feedback)
                pos += 1
                continue
            prior_calls = role_call_counts.get(target_role['id'], 0)
            is_rev = bool(prior_calls >= 1 or gate_rejects > 0 or _REVISION_BRIEF_RE.search(brief or ''))
            eff_verify, eff_verify_source = _resolve_step_verify_mode(
                routed_role,
                explicit_verify,
                brief=brief,
                user_goal=user_goal,
                prior_calls=prior_calls,
                is_revision=is_rev,
            )
            if role_cycle_limit > 0 and not skip_handoff_log and prior_calls >= role_cycle_limit:
                remaining_ser = [
                    _serialize_delegation_item(delegations[k], handoff_logged=(k in prelogged_indices))
                    for k in range(pos + 1, len(delegations))
                ]
                checkpoint = {
                    'checkpoint_id': uuid.uuid4().hex[:12],
                    'kind': 'convergence_guard',
                    'next_stage_index': 0,
                    'next_role_id': target_role['id'],
                    'next_role_name': target_role['name'],
                    'next_role_mention': target_role['mention'],
                    'reason': (
                        f"角色「{target_role['name']}」（@{target_role['mention']}）在本轮已连续执行 "
                        f"{prior_calls} 轮仍未收敛，为避免反复拉锯消耗额度已自动暂停。"
                    ),
                    'pending_instruction': brief,
                    'dynamic_resume_role_id': target_role['id'],
                    'dynamic_coordinator_role_id': current_role['id'],
                    'dynamic_remaining_delegations': remaining_ser,
                    'dynamic_feedback_blocks': list(feedback_blocks),
                    'dynamic_hops': hops,
                    'dynamic_handoff_logged': False,
                    'allow_cli_fallback': allow_cli_fallback,
                    'effort_override': effort_override,
                    **({'force_fresh': True} if force_fresh else {}),
                    **({'verify_mode': eff_verify} if eff_verify else {}),
                    **({'slice': parallel_meta['slice']} if parallel_meta.get('slice') else {}),
                    **({'scope': list(parallel_meta['scope'])} if parallel_meta.get('scope') else {}),
                    **({'parallel': False} if parallel_meta.get('parallel') is False else {}),
                    **({'routing_meta': routing_meta} if routing_meta else {}),
                    'user_goal': user_goal,
                    'role_mandates': role_mandates or {},
                }
                teams.append_ledger_entry(
                    root_sid,
                    'checkpoint',
                    checkpoint['reason'] + '\n可点击「继续执行下一轮」放行，或在下方直接输入指令让主控拍板收口。',
                    role_id=target_role['id'],
                    meta=checkpoint,
                )
                teams.update_team_state(
                    root_sid,
                    active_role_id=None,
                    active_role_name=None,
                    active_role_host=None,
                    active_worker_sid=None,
                    active_roles=[],
                    active_harness=None,
                    active_task_brief=None,
                    checkpoint=checkpoint,
                )
                with board.lock:
                    rt = board.sessions.get(root_sid)
                    if rt:
                        now = time.time()
                        rt.update(status='completed', status_pending=False, updated_at=now, last_activity_at=now,
                                  completed_at=now)
                board.bump_event_seq()
                return 'paused_checkpoint'

            can_batch_base = (
                not skip_handoff_log
                and not (pos == 0 and resumed_first_override is not None)
                and parallel_meta.get('parallel') is not False
            )
            batch_end = pos + 1
            if can_batch_base:
                if routed_role.get('permission_mode') != 'write':
                    batch_cap = min(MAX_PARALLEL_NONWRITE_BATCH, max(1, max_hops - hops))
                    batch_role_counts = {target_role['id']: 1}
                    batch_writer_ids = {target_role['id']} if routed_role.get('permission_mode') == 'standard' else set()
                    while batch_end < len(delegations) and (batch_end - pos) < batch_cap:
                        if batch_end in prelogged_indices:
                            break
                        cand_role = routed_roles[batch_end]
                        cand_meta = delegations[batch_end][6]
                        cand_rid = cand_role['id']
                        if cand_role.get('review_gate') and (cand_rid in write_role_ids or cand_rid in batch_writer_ids):
                            break
                        if cand_role.get('permission_mode') == 'write':
                            break
                        if cand_meta.get('parallel') is False:
                            break
                        if cand_role.get('permission_mode') != 'read_only' and batch_role_counts.get(cand_rid, 0) >= 1:
                            break
                        if role_cycle_limit > 0 and (role_call_counts.get(cand_rid, 0) + batch_role_counts.get(cand_rid, 0)) >= role_cycle_limit:
                            break
                        batch_role_counts[cand_rid] = batch_role_counts.get(cand_rid, 0) + 1
                        if cand_role.get('permission_mode') == 'standard':
                            batch_writer_ids.add(cand_rid)
                        batch_end += 1
                else:
                    head_scope = parallel_meta.get('scope') or []
                    if not routed_role.get('review_gate') and teams.is_narrow_scope(head_scope):
                        batch_cap = min(MAX_PARALLEL_WRITE_BATCH, max(1, max_hops - hops))
                        batch_scopes = [head_scope]
                        batch_role_counts = {target_role['id']: 1}
                        while batch_end < len(delegations) and (batch_end - pos) < batch_cap:
                            if batch_end in prelogged_indices:
                                break
                            cand_role = routed_roles[batch_end]
                            cand_meta = delegations[batch_end][6]
                            if cand_role.get('permission_mode') != 'write' or cand_role.get('review_gate'):
                                break
                            if cand_meta.get('parallel') is False:
                                break
                            cand_scope = cand_meta.get('scope') or []
                            if not teams.is_narrow_scope(cand_scope):
                                break
                            if any(teams.scopes_overlap(prev, cand_scope) for prev in batch_scopes):
                                break
                            cand_rid = cand_role['id']
                            if role_cycle_limit > 0 and (role_call_counts.get(cand_rid, 0) + batch_role_counts.get(cand_rid, 0)) >= role_cycle_limit:
                                break
                            batch_scopes.append(cand_scope)
                            batch_role_counts[cand_rid] = batch_role_counts.get(cand_rid, 0) + 1
                            batch_end += 1

            batch = delegations[pos:batch_end]
            if len(batch) == 1:
                step_role, codex_options = _prepare_dynamic_step_role(board, routed_role, effort_override, worker_executor)
                single_slice = parallel_meta.get('slice')
                single_scope = list(parallel_meta.get('scope') or ())
                if not skip_handoff_log:
                    hops += 1
                    teams.update_team_state(root_sid, hop_count=hops)
                    teams.append_ledger_entry(
                        root_sid,
                        'handoff',
                        brief[:280],
                        role_id=current_role['id'],
                        meta=_build_handoff_meta(
                            current_role,
                            target_role,
                            step_role,
                            changed_files=res_changed_files,
                            effort_override=effort_override,
                            force_fresh=force_fresh,
                            verify_mode=eff_verify,
                            slice_label=single_slice,
                            scope_paths=single_scope,
                        ),
                    )
                    board.bump_event_seq()
                sub_override = resumed_first_override if pos == 0 else None
                try:
                    sub_res = _execute_role_step(
                        board,
                        root_sid,
                        team_cfg,
                        step_role,
                        brief,
                        allow_delegation=False,
                        expect_verdict=bool(step_role.get('review_gate')),
                        step_index=hops + 1,
                        total_steps=None,
                        user_goal=user_goal,
                        role_mandates=role_mandates,
                        harness_override=sub_override,
                        allow_cli_fallback=allow_cli_fallback,
                        effort_override=effort_override,
                        codex_options=codex_options,
                        root_req_id=root_req_id,
                        stop_event=stop_event,
                        worker_executor=worker_executor,
                        turn_start_seq=turn_start_seq,
                        force_fresh=force_fresh,
                        state_lock=state_lock,
                        verify_mode=eff_verify,
                        verify_source=eff_verify_source,
                        slice_label=single_slice,
                        scope_paths=single_scope,
                        worker_binding_role_id=step_role.get('worker_binding_role_id'),
                    )
                except _HarnessUnavailablePause as pause:
                    remaining_ser = [
                        _serialize_delegation_item(delegations[k], handoff_logged=(k in prelogged_indices))
                        for k in range(pos + 1, len(delegations))
                    ]
                    return _record_harness_pause_checkpoint(
                        board,
                        root_sid,
                        pause,
                        dynamic_resume_role_id=target_role['id'],
                        dynamic_coordinator_role_id=current_role['id'],
                        dynamic_remaining_delegations=remaining_ser,
                        dynamic_feedback_blocks=feedback_blocks,
                        dynamic_hops=hops,
                        dynamic_handoff_logged=True,
                        allow_cli_fallback=allow_cli_fallback,
                        effort_override=effort_override,
                        force_fresh=force_fresh,
                        verify_mode=eff_verify,
                        parallel_meta=parallel_meta,
                        routing_meta=routing_meta,
                        pending_instruction=brief,
                        user_goal=user_goal,
                        role_mandates=role_mandates,
                    )
                track_step_writer(step_role, sub_res)
                last_executed_role = step_role
                role_call_counts[target_role['id']] = prior_calls + 1
                feedback_blocks.append(_format_delegation_feedback(target_role, sub_res, slice_label=single_slice))
                pos = batch_end
                continue

            batch_id = uuid.uuid4().hex[:10]
            batch_size = len(batch)
            is_parallel_write_batch = routed_role.get('permission_mode') == 'write'
            batch_role_totals = {}
            for b_role, *_ in batch:
                rid = b_role['id']
                batch_role_totals[rid] = batch_role_totals.get(rid, 0) + 1
            role_ordinals_seen = {}
            batch_slot_infos = []
            for b_idx, (b_role, _, _, _, _, _, b_pmeta, _) in enumerate(batch):
                rid = b_role['id']
                binding_id = routed_roles[pos + b_idx].get('worker_binding_role_id')
                role_ordinals_seen[rid] = role_ordinals_seen.get(rid, 0) + 1
                ordinal = role_ordinals_seen[rid]
                needs_clone_slot = batch_role_totals[rid] > 1 or is_parallel_write_batch
                batch_slot_infos.append({
                    'slot_id': f"{rid}#{b_idx + 1}" if needs_clone_slot else None,
                    'instance_index': ordinal if needs_clone_slot else None,
                    'worker_binding_role_id': f"{binding_id or rid}#{batch_id}:{b_idx + 1}" if needs_clone_slot else binding_id,
                    'slice_label': b_pmeta.get('slice'),
                    'scope_paths': list(b_pmeta.get('scope') or ()),
                })

            prepared = [
                _prepare_dynamic_step_role(board, routed_roles[pos + b_idx], item[3], worker_executor)
                for b_idx, item in enumerate(batch)
            ]
            batch_verify = []
            for b_idx, (_, b_brief, _, _, _, b_explicit_verify, _, _) in enumerate(batch):
                b_role = routed_roles[pos + b_idx]
                if is_parallel_write_batch and teams.normalize_verify_mode(b_explicit_verify) is None:
                    batch_verify.append(('targeted', 'auto_targeted'))
                else:
                    batch_verify.append(_resolve_step_verify_mode(
                        b_role,
                        b_explicit_verify,
                        brief=b_brief,
                        user_goal=user_goal,
                        prior_calls=role_call_counts.get(b_role['id'], 0),
                        is_revision=bool(gate_rejects > 0 or _REVISION_BRIEF_RE.search(b_brief or '')),
                    ))
            base_hop = hops
            hops += batch_size
            batch_slots = []
            with state_lock:
                teams.update_team_state(root_sid, hop_count=hops)
                for b_idx, (b_role, b_brief, _, b_effort, b_fresh, _, _, _) in enumerate(batch):
                    s_role, _ = prepared[b_idx]
                    b_eff_verify, _ = batch_verify[b_idx]
                    s_info = batch_slot_infos[b_idx]
                    teams.append_ledger_entry(
                        root_sid,
                        'handoff',
                        b_brief[:280],
                        role_id=current_role['id'],
                        meta=_build_handoff_meta(
                            current_role,
                            b_role,
                            s_role,
                            changed_files=res_changed_files,
                            effort_override=b_effort,
                            force_fresh=b_fresh,
                            verify_mode=b_eff_verify,
                            parallel_batch_id=batch_id,
                            parallel_size=batch_size,
                            slice_label=s_info['slice_label'],
                            scope_paths=s_info['scope_paths'],
                            instance_index=s_info['instance_index'],
                        ),
                    )
                    first_line = next((ln.strip() for ln in (b_brief or '').splitlines() if ln.strip()), '')
                    batch_slots.append(_make_active_role_slot(
                        s_role,
                        harness=s_role.get('harness') or 'auto',
                        worker_sid=None,
                        brief=first_line[:96],
                        slot_id=s_info['slot_id'],
                        instance_index=s_info['instance_index'],
                        slice_label=s_info['slice_label'],
                        scope_paths=s_info['scope_paths'],
                    ))
                teams.update_team_state(
                    root_sid,
                    status='running',
                    active_roles=batch_slots,
                    **_head_fields_from_slots(batch_slots),
                    hold_coordinator_draft=False,
                    active_role_can_delegate=False,
                    stage_index=base_hop + 1,
                    total_stages=None,
                    checkpoint=None,
                    last_error=None,
                )
            board.bump_event_seq()

            def _run_parallel_item(b_idx):
                _, b_brief, b_fallback, b_effort, b_fresh, _, _, _ = batch[b_idx]
                s_role, c_opts = prepared[b_idx]
                b_eff_verify, b_verify_source = batch_verify[b_idx]
                s_info = batch_slot_infos[b_idx]
                scope_note = _build_parallel_scope_note(batch, batch_slot_infos, b_idx) if is_parallel_write_batch else None
                sibling_scopes = [
                    path for i, info in enumerate(batch_slot_infos) if i != b_idx for path in info['scope_paths']
                ] if is_parallel_write_batch else None
                try:
                    sub_res = _execute_role_step(
                        board,
                        root_sid,
                        team_cfg,
                        s_role,
                        b_brief,
                        allow_delegation=False,
                        expect_verdict=bool(s_role.get('review_gate')),
                        step_index=base_hop + b_idx + 1,
                        total_steps=None,
                        user_goal=user_goal,
                        role_mandates=role_mandates,
                        harness_override=None,
                        allow_cli_fallback=b_fallback,
                        effort_override=b_effort,
                        codex_options=c_opts,
                        root_req_id=root_req_id,
                        stop_event=stop_event,
                        worker_executor=worker_executor,
                        turn_start_seq=turn_start_seq,
                        force_fresh=b_fresh,
                        parallel_group=True,
                        defer_commit=True,
                        state_lock=state_lock,
                        verify_mode=b_eff_verify,
                        verify_source=b_verify_source,
                        slot_id=s_info['slot_id'],
                        instance_index=s_info['instance_index'],
                        slice_label=s_info['slice_label'],
                        scope_paths=s_info['scope_paths'],
                        worker_binding_role_id=s_info['worker_binding_role_id'],
                        parallel_scope_note=scope_note,
                        sibling_scope_paths=sibling_scopes,
                        parallel_batch_id=batch_id,
                        parallel_size=batch_size,
                    )
                    return (b_idx, sub_res, None, None)
                except _HarnessUnavailablePause as pause_exc:
                    return (b_idx, None, pause_exc, None)
                except BaseException as err_exc:
                    return (b_idx, None, None, err_exc)

            outcomes = [None] * batch_size
            with concurrent.futures.ThreadPoolExecutor(max_workers=batch_size) as pool:
                futures = [pool.submit(_run_parallel_item, b_idx) for b_idx in range(batch_size)]
                for fut in concurrent.futures.as_completed(futures):
                    b_idx, sub_res, pause_exc, err_exc = fut.result()
                    outcomes[b_idx] = (b_idx, sub_res, pause_exc, err_exc)

            paused_items = []
            fatal_errors = []
            for b_idx, sub_res, pause_exc, err_exc in outcomes:
                b_role = prepared[b_idx][0]
                s_info = batch_slot_infos[b_idx]
                if sub_res is not None:
                    _commit_role_reply(board, root_sid, b_role, sub_res)
                    track_step_writer(b_role, sub_res)
                    last_executed_role = b_role
                    with state_lock:
                        role_call_counts[b_role['id']] = role_call_counts.get(b_role['id'], 0) + 1
                    feedback_blocks.append(_format_delegation_feedback(
                        b_role, sub_res, slice_label=s_info['slice_label'],
                    ))
                elif pause_exc is not None:
                    paused_items.append((b_idx, pause_exc))
                elif err_exc is not None:
                    fatal_errors.append((b_idx, err_exc))

            if fatal_errors:
                intr = next((err for _, err in fatal_errors if isinstance(err, InterruptedError)), None)
                if intr is not None:
                    raise intr
                if stop_event is not None and stop_event.is_set():
                    raise InterruptedError('协同任务已停止')
                raise fatal_errors[0][1]

            if paused_items:
                first_b_idx, first_pause = paused_items[0]
                p_role, p_brief, p_fallback, p_effort, p_fresh, _, p_raw_meta, p_routing_meta = batch[first_b_idx]
                p_eff_verify, _ = batch_verify[first_b_idx]
                remaining_ser = [
                    _serialize_delegation_item(batch[other_idx], handoff_logged=True)
                    for other_idx, _ in paused_items[1:]
                ]
                remaining_ser.extend(
                    _serialize_delegation_item(delegations[k], handoff_logged=(k in prelogged_indices))
                    for k in range(batch_end, len(delegations))
                )
                return _record_harness_pause_checkpoint(
                    board,
                    root_sid,
                    first_pause,
                    dynamic_resume_role_id=p_role['id'],
                    dynamic_coordinator_role_id=current_role['id'],
                    dynamic_remaining_delegations=remaining_ser,
                    dynamic_feedback_blocks=feedback_blocks,
                    dynamic_hops=hops,
                    dynamic_handoff_logged=True,
                    allow_cli_fallback=p_fallback,
                    effort_override=p_effort,
                    force_fresh=p_fresh,
                    verify_mode=p_eff_verify,
                    parallel_meta=_normalize_parallel_meta(p_raw_meta),
                    routing_meta=p_routing_meta,
                    pending_instruction=p_brief,
                    user_goal=user_goal,
                    role_mandates=role_mandates,
                )

            pos = batch_end

        if not feedback_blocks:
            return 'completed'
        # Returning results to the coordinator does not consume a delegation hop.
        if last_executed_role is not None:
            teams.append_ledger_entry(
                root_sid,
                'handoff',
                f"子任务执行完毕，回传结果至主控 @{current_role['mention']} 汇总推进",
                role_id=last_executed_role['id'],
                meta=_build_handoff_meta(
                    last_executed_role, current_role, current_role,
                    changed_files=[], effort_override=None,
                ),
            )
            board.bump_event_seq()
        pending_coordinator_summary = True
        if hops >= max_hops:
            closing_hint = (
                "\n\n（注意：本轮已达单轮最大流转跳数上限，请勿再发起新的 <tower-delegate> 委派，"
                "请直接结合上述全部执行与验收结果，向用户输出清晰、完整的最终总结与遗留说明。）"
            )
        else:
            closing_hint = (
                "\n\n请检查上述结果：若还需要继续修改、补测或委派其他角色请按协议继续；"
                "若全部任务已达成，请直接输出给用户的最终总结。"
            )
        current_prompt = (
            "你委派的专职角色已完成执行，结果如下：\n\n"
            + "\n\n---\n\n".join(feedback_blocks)
            + closing_hint
        )
    return 'completed'


def start_team_turn(
    board,
    root_session_id,
    *,
    prompt='',
    image_paths=None,
    image_ids=None,
    quote=None,
    request_id=None,
    resume_checkpoint=False,
    expected_checkpoint_id=None,
    auto_resume_until=None,
    harness_override=None,
    record_user_entry=True,
    worker_executor=None,
    turn_read_only=False,
    display_text=None,
    user_meta=None,
    require_idle=False,
    workflow_actor_sid=None,
):
    """Start an asynchronous Multi-Agent orchestration turn on `root_session_id`."""
    info = teams.get_team_session(root_session_id)
    if not info or info['state'].get('enabled', True) is not True:
        raise RuntimeError('该会话未启用多 Agent 协同编队')
    team_cfg = info['config']
    roles = team_cfg.get('roles') or []
    if not roles:
        raise RuntimeError('当前编队没有可用角色')

    with board.lock:
        current = teams.get_team_session(root_session_id)
        state = (current or {}).get('state') or {}
        if not current or state.get('enabled', True) is not True:
            raise RuntimeError('该会话未启用多 Agent 协同编队')
        paused = state.get('status') == 'paused_checkpoint'
        checkpoint = state.get('checkpoint') if paused else None
        if expected_checkpoint_id is not None and (checkpoint or {}).get('checkpoint_id') != expected_checkpoint_id:
            raise TeamBusyError('该暂停检查点已变化，请刷新会话状态')
        if auto_resume_until is not None and (
            not _is_auto_resumable(state, time.time()) or checkpoint['auto_resume_until'] != auto_resume_until
            or getattr(board, '_team_native_resume_stop', None) is not None and board._team_native_resume_stop.is_set()
        ):
            raise TeamBusyError('该暂停检查点已取消或超过自动续跑窗口')
        if resume_checkpoint and not checkpoint:
            raise RuntimeError('当前会话没有可继续的检查点')
        if require_idle:
            from tatai.core.followup_state import session_busy
            if (paused or state.get('status') == 'running' or session_busy(board, root_session_id)
                    or (workflow_actor_sid and session_busy(board, workflow_actor_sid))):
                raise TeamBusyError('当前会话正在执行或等待继续')
        with _active_runs_lock:
            if root_session_id in _active_stop_events:
                raise TeamBusyError('当前协同编队正在执行中，请等待本轮完成或先点击停止')
            stop_event = threading.Event()
            _active_stop_events[root_session_id] = stop_event

    checkpoint = checkpoint or {}
    workflow_resume_id = checkpoint.get('workflow_turn_id') if resume_checkpoint else None
    req_id = workflow_resume_id or request_id or f"team_req_{uuid.uuid4().hex[:16]}"
    now = time.time()
    clean_text = (prompt or '').strip()

    try:
        user_text = (display_text or clean_text).strip()
        user_entry_seq = None
        if record_user_entry and (user_text or image_ids):
            user_meta = dict(user_meta or {})
            if image_ids:
                user_meta['image_ids'] = list(image_ids)
            if quote:
                user_meta['quote'] = quote
            user_entry_seq = teams.append_ledger_entry(root_session_id, 'user', user_text or '（查看图片）', meta=user_meta)

        turn_read_only = bool(turn_read_only or (resume_checkpoint and (
            checkpoint.get('turn_read_only') or state.get('turn_read_only')
        )))
        if record_user_entry and user_text and not turn_read_only:
            _, criteria_prompt = teams.parse_user_mention(user_text, roles)
            teams.upsert_acceptance_items(root_session_id, teams.extract_user_acceptance_items(criteria_prompt))
        turn_start_seq = None
        if resume_checkpoint or not record_user_entry:
            prev_seq = state.get('turn_start_seq')
            if isinstance(prev_seq, int) and not isinstance(prev_seq, bool) and prev_seq >= 0:
                turn_start_seq = prev_seq
        if turn_start_seq is None:
            turn_start_seq = user_entry_seq
        if turn_start_seq is None:
            entries = teams.list_ledger_entries(root_session_id)
            if not record_user_entry:
                last_user = next((e for e in reversed(entries) if e.get('entry_kind') == 'user'), None)
                turn_start_seq = last_user['seq'] if last_user is not None else (entries[-1]['seq'] if entries else 0)
            else:
                turn_start_seq = entries[-1]['seq'] if entries else 0
        prev_gate_state = state.get('final_gate_state')
        preserved_gate_state = (
            prev_gate_state
            if (resume_checkpoint or (not record_user_entry and isinstance(prev_gate_state, dict) and prev_gate_state.get('status') == 'reject'))
            else None
        )
        state_updates = {'status': 'running', 'last_error': None, 'turn_read_only': turn_read_only,
                         'turn_id': req_id, 'turn_start_seq': turn_start_seq,
                         'phase_label': None,
                         'active_roles': [],
                         'final_gate_state': preserved_gate_state,
                         'workflow_actor_sid': checkpoint.get('workflow_actor_sid') if resume_checkpoint else workflow_actor_sid}
        if clean_text and not resume_checkpoint:
            state_updates['last_user_prompt'] = clean_text
            state_updates['revision_count'] = 0
        teams.update_team_state(root_session_id, **state_updates)

        with board.lock:
            task = board.sessions.get(root_session_id)
            if task:
                task.update(
                    status='running',
                    status_pending=False,
                    prompt_at=now,
                    turn_started_at=now,
                    updated_at=now,
                    last_activity_at=now,
                    app_unread=False,
                )
                task.pop('last_error', None)
                task.pop('completed_at', None)
            board.followups[root_session_id] = {
                'provider': task.get('provider', 'team') if task else 'team',
                'team_turn': True,
                'status': 'running',
                'error': None,
                'approval': None,
                'updated_at': now,
                'submitted_at': now,
                'client_request_id': req_id,
                'original_prompt': clean_text,
            }
            board.record_followup_request(root_session_id, req_id)
        if record_user_entry and (clean_text or image_ids):
            followup_outbox.upsert(
                req_id,
                root_session_id,
                'team',
                user_text,
                image_ids=image_ids or [],
                quote=quote,
                state='delivered',
                baseline_count=0,
                baseline_matches=0,
                workflow={'display_text': user_text, 'read_only': turn_read_only} if require_idle else None,
                now=now,
            )
        board.bump_event_seq()
    except Exception:
        _abort_team_start(board, root_session_id, req_id, stop_event)
        raise

    def _orchestrate():
        outcome = 'completed'
        err_msg = None
        try:
            prior_entries = teams.list_ledger_entries(root_session_id)
            fresh_info = teams.get_team_session(root_session_id) or info
            cfg = fresh_info['config']
            cur_roles = teams.active_roles(cfg) or roles
            st = fresh_info['state'] or {}
            mentioned_role, stripped_prompt = teams.parse_user_mention(clean_text, cur_roles)
            prior_goals = [
                dict(entry, text=teams.parse_user_mention(entry['text'], cur_roles)[1])
                for entry in prior_entries if entry['entry_kind'] == 'user' and entry['seq'] != user_entry_seq
            ]

            if mentioned_role is not None and not resume_checkpoint:
                outcome = _run_dynamic_flow(
                    board,
                    root_session_id,
                    cfg,
                    mentioned_role,
                    stripped_prompt,
                    user_goal=goal_anchor.continue_team_goal(stripped_prompt, prior_goals),
                    turn_start_seq=turn_start_seq,
                    turn_user_text=user_text,
                    harness_override=harness_override,
                    root_req_id=req_id,
                    image_paths=image_paths,
                    stop_event=stop_event,
                    worker_executor=worker_executor,
                    direct_mention=True,
                )
            elif resume_checkpoint and isinstance(st.get('checkpoint'), dict):
                cp = st['checkpoint']
                extra = f"\n\n用户补充说明：{clean_text}" if clean_text else ''
                saved_goal = cp.get('user_goal') or st.get('last_user_prompt') or ''
                saved_mandates = cp.get('role_mandates') or {}
                if cp.get('dynamic_resume_role_id'):
                    dyn_role = next(
                        (r for r in cur_roles if r['id'] == cp['dynamic_resume_role_id']),
                        cur_roles[0],
                    )
                    resume_prompt = (cp.get('pending_instruction') or saved_goal or '请继续执行你的职责任务。') + extra
                    coord_id = cp.get('dynamic_coordinator_role_id')
                    start_for_resume = dyn_role
                    resume_frame = None
                    if coord_id:
                        coord_role = next((r for r in cur_roles if r['id'] == coord_id), None)
                        if coord_role is not None:
                            start_for_resume = coord_role
                            role_by_id = {r['id']: r for r in cur_roles}
                            rem_dels = []
                            prelogged_rem = []
                            for item in (cp.get('dynamic_remaining_delegations') or []):
                                if isinstance(item, dict) and item.get('role_id') in role_by_id:
                                    rem_dels.append((
                                        role_by_id[item['role_id']], str(item.get('brief') or ''),
                                        item.get('allow_cli_fallback') is True,
                                        teams.normalize_delegate_effort(item.get('effort_override')),
                                        item.get('force_fresh') is True,
                                        teams.normalize_verify_mode(item.get('verify_mode')),
                                        _normalize_parallel_meta(item),
                                        _normalize_routing_meta(item.get('routing_meta')),
                                    ))
                                    if item.get('handoff_logged') is True:
                                        prelogged_rem.append(len(rem_dels))
                            resume_frame = {
                                'blocked_role': dyn_role,
                                'blocked_brief': resume_prompt,
                                'allow_cli_fallback': cp.get('allow_cli_fallback') is True,
                                'effort_override': teams.normalize_delegate_effort(cp.get('effort_override')),
                                'force_fresh': cp.get('force_fresh') is True,
                                'verify_mode': teams.normalize_verify_mode(cp.get('verify_mode')),
                                'blocked_parallel_meta': _normalize_parallel_meta(cp),
                                'blocked_routing_meta': _normalize_routing_meta(cp.get('routing_meta')),
                                'remaining_delegations': rem_dels,
                                'prelogged_indices': prelogged_rem,
                                'feedback_blocks': list(cp.get('dynamic_feedback_blocks') or []),
                                'hops': int(cp.get('dynamic_hops') or 0),
                                'handoff_logged': bool(cp.get('dynamic_handoff_logged', True)),
                            }
                    elif cp.get('dynamic_hops'):
                        resume_frame = {'hops': int(cp.get('dynamic_hops') or 0)}
                    outcome = _run_dynamic_flow(
                        board,
                        root_session_id,
                        cfg,
                        start_for_resume,
                        resume_prompt,
                        user_goal=saved_goal,
                        turn_start_seq=turn_start_seq,
                        turn_user_text=st.get("last_user_prompt") or user_text,
                        role_mandates=saved_mandates,
                        harness_override=harness_override,
                        resume_frame=resume_frame,
                        root_req_id=req_id,
                        image_paths=image_paths,
                        stop_event=stop_event,
                        worker_executor=worker_executor,
                    )
                else:
                    next_idx = int(cp.get('next_stage_index', 0))
                    resume_prompt = (
                        cp.get('pending_instruction')
                        or '用户已确认上一阶段产物，请继续执行本阶段职责任务。'
                    ) + extra
                    outcome = _run_pipeline_flow(
                        board,
                        root_session_id,
                        cfg,
                        resume_prompt,
                        start_idx=next_idx,
                        stage_plan=cp.get('pending_stage_plan') or None,
                        user_goal=saved_goal,
                        role_mandates=saved_mandates,
                        harness_override=harness_override,
                        role_harness_overrides=cp.get('role_harness_overrides') or None,
                        root_req_id=req_id,
                        initial_revisions=int(cp.get('revisions_used') or st.get('revision_count') or 0),
                        image_paths=image_paths,
                        stop_event=stop_event,
                        worker_executor=worker_executor,
                    )
            else:
                parsed = teams.parse_prompt_role_assignments(clean_text, cur_roles)
                role_mandates = parsed.get('role_mandates') or {}
                user_goal = goal_anchor.continue_team_goal(parsed.get('user_goal') or clean_text, prior_goals)
                if cfg.get('mode') == 'pipeline' and parsed.get('custom_plan') and parsed.get('stage_plan'):
                    role_by_id = {r['id']: r for r in cur_roles}
                    plan_stages = []
                    for s in parsed['stage_plan']:
                        r = role_by_id.get(s['role_id'])
                        if not r:
                            continue
                        plan_stages.append({
                            'role_id': r['id'],
                            'role_name': r['name'],
                            'mention': r['mention'],
                            'host': r['host'],
                            'color': r['color'],
                            'review_gate': bool(s.get('review_gate')),
                            'phase_label': s.get('phase_label') or '',
                            'mandate': role_mandates.get(r['id']) or '',
                        })
                    plan_summary = ' → '.join(
                        f"@{ps['mention']}（{ps['phase_label'] or ps['role_name']}）" for ps in plan_stages
                    )
                    teams.append_ledger_entry(
                        root_session_id,
                        'plan',
                        f"已按你的提示词解析本轮多模型分工与执行顺序：{plan_summary}",
                        meta={
                            'stages': plan_stages,
                            'role_mandates': role_mandates,
                        },
                    )
                    board.bump_event_seq()
                    outcome = _run_pipeline_flow(
                        board,
                        root_session_id,
                        cfg,
                        clean_text or '请查看上传的图片并按你的职责处理。',
                        start_idx=0,
                        stage_plan=parsed['stage_plan'],
                        user_goal=user_goal,
                        role_mandates=role_mandates,
                        harness_override=harness_override,
                        root_req_id=req_id,
                        image_paths=image_paths,
                        stop_event=stop_event,
                        worker_executor=worker_executor,
                    )
                elif cfg.get('mode') == 'pipeline':
                    outcome = _run_pipeline_flow(
                        board,
                        root_session_id,
                        cfg,
                        clean_text or '请查看上传的图片并按你的职责处理。',
                        start_idx=0,
                        stage_plan=parsed.get('stage_plan') or None,
                        user_goal=user_goal,
                        role_mandates=role_mandates,
                        harness_override=harness_override,
                        root_req_id=req_id,
                        image_paths=image_paths,
                        stop_event=stop_event,
                        worker_executor=worker_executor,
                    )
                else:
                    coord_key = cfg.get('coordinator_role')
                    coord = next(
                        (r for r in cur_roles if r['mention'] == coord_key or r['id'] == coord_key),
                        cur_roles[0],
                    )
                    outcome = _run_dynamic_flow(
                        board,
                        root_session_id,
                        cfg,
                        coord,
                        clean_text or '请查看上传的图片并统筹处理。',
                        user_goal=user_goal,
                        turn_start_seq=turn_start_seq,
                        turn_user_text=user_text,
                        role_mandates=role_mandates,
                        harness_override=harness_override,
                        root_req_id=req_id,
                        image_paths=image_paths,
                        stop_event=stop_event,
                        worker_executor=worker_executor,
                    )
            if outcome == 'completed' and cfg.get('mode') == 'pipeline' and _should_call_archive_bridge(worker_executor):
                try:
                    turn_entries = teams.list_ledger_entries(root_session_id, after_seq=turn_start_seq)
                    last_reply = next(
                        (e for e in reversed(turn_entries) if e.get('entry_kind') == 'role_reply'),
                        None,
                    )
                    final_reply_text = teams.clean_display_reply((last_reply or {}).get('text') or '')
                    if final_reply_text:
                        with board.lock:
                            root_cwd = (board.sessions.get(root_session_id) or {}).get('cwd') or ''
                        summary_prompt = clean_text or st.get('last_user_prompt') or ''
                        archive_bridge.notify_pipeline_summary(
                            root_session_id,
                            turn_id=req_id,
                            prompt=summary_prompt,
                            answer=final_reply_text,
                            workspace=root_cwd,
                        )
                except Exception:
                    pass
        except InterruptedError as exc:
            outcome = 'stopped'
            err_msg = str(exc) or '已停止'
        except Exception as exc:
            outcome = 'failed'
            err_msg = str(exc)[:400]
        finally:
            if stop_event.is_set():
                outcome = 'stopped'
            gate_warning = None
            if outcome == 'completed':
                final_state = (teams.get_team_session(root_session_id) or {}).get('state') or {}
                last_gate = final_state.get('final_gate_state') or {}
                if last_gate.get('gate_verdict') == 'FUSE_WARNING':
                    detail = last_gate.get('summary') or '必检项仍需核对'
                    gate_warning = f'终验门禁熔断，待人工裁决。{detail}'[:400]
            done_at = time.time()
            with board.lock:
                task = board.sessions.get(root_session_id)
                if task:
                    started = task.pop('turn_started_at', None)
                    task.pop('current_turn_tokens', None)
                    task.pop('current_turn_usage', None)
                    task.pop('worker_status', None)
                    if isinstance(started, (int, float)):
                        task['last_turn_duration_ms'] = max(0, round((done_at - started) * 1000))
                    task.update(
                        status='completed',
                        status_pending=False,
                        updated_at=done_at,
                        completed_at=done_at,
                        last_activity_at=done_at,
                        last_event='team_turn_done',
                        app_unread=(outcome in {'completed', 'paused_checkpoint'}),
                        last_error=err_msg if outcome == 'failed' else gate_warning,
                    )
                fstate = board.followups.get(root_session_id)
                if fstate:
                    fstate.update(
                        status='failed' if outcome in {'failed', 'stopped'} else 'completed',
                        stopped=(outcome == 'stopped'),
                        error=err_msg,
                        updated_at=done_at,
                    )
            try:
                followup_outbox.sync_from_followup(
                    root_session_id,
                    req_id,
                    status='failed' if outcome == 'failed' else ('canceled' if outcome == 'stopped' else 'completed'),
                    error=err_msg,
                )
            except Exception:
                pass
            try:
                persist_observed(board)
            except Exception:
                pass
            with _active_runs_lock:
                try:
                    updates = {
                        'status': 'idle' if outcome == 'completed' else outcome,
                        'turn_read_only': outcome == 'paused_checkpoint' and turn_read_only,
                        'turn_id': None,
                        'workflow_actor_sid': None,
                        'active_role_id': None,
                        'active_role_can_delegate': False,
                        'active_worker_sid': None,
                        'active_roles': [],
                        'active_worker_baseline': 0,
                        'active_harness': None,
                        'active_role_name': None,
                        'active_role_host': None,
                        'phase_label': None,
                        'hold_coordinator_draft': False,
                        'active_task_brief': None,
                        'last_error': err_msg if outcome == 'failed' else None,
                    }
                    if outcome == 'paused_checkpoint' and (turn_read_only or req_id.startswith('workflow_')):
                        finished_info = teams.get_team_session(root_session_id)
                        checkpoint = finished_info['state'].get('checkpoint') if finished_info else None
                        checkpoint = dict(checkpoint or {}, turn_read_only=turn_read_only)
                        if req_id.startswith('workflow_'):
                            checkpoint['workflow_turn_id'] = req_id
                            checkpoint['workflow_actor_sid'] = state_updates['workflow_actor_sid']
                        updates['checkpoint'] = checkpoint
                    if outcome != 'paused_checkpoint':
                        updates['checkpoint'] = None
                        if outcome in {'stopped', 'failed'}:
                            current_state = (teams.get_team_session(root_session_id) or {}).get('state') or {}
                            if (current_state.get('final_gate_state') or {}).get('status') == 'running':
                                updates['final_gate_state'] = None
                    teams.update_team_state(root_session_id, **updates)
                finally:
                    if _active_stop_events.get(root_session_id) is stop_event:
                        _active_stop_events.pop(root_session_id, None)
            if outcome == 'paused_checkpoint':
                paused_state = (teams.get_team_session(root_session_id) or {}).get('state') or {}
                if _is_auto_resumable(paused_state, time.time()):
                    _ensure_native_resume_watcher(board, [root_session_id])
            board.bump_event_seq()
            notify = getattr(board, '_feishu_service', None)
            if notify is not None:
                try:
                    from tatai.core.board import _notify_feishu
                    _notify_feishu(board)
                except Exception:
                    pass

    try:
        threading.Thread(target=_orchestrate, daemon=True, name=f'team-orch-{root_session_id[:8]}').start()
    except RuntimeError:
        _abort_team_start(board, root_session_id, req_id, stop_event)
        raise
    return req_id


def _abort_team_start(board, root_session_id, req_id, stop_event):
    with board.lock, _active_runs_lock:
        try:
            task = board.sessions.get(root_session_id)
            followup = board.followups.get(root_session_id) or {}
            if followup.get('client_request_id') == req_id:
                if task:
                    now = time.time()
                    task.update(status='completed', status_pending=False, updated_at=now, completed_at=now)
                followup.update(status='failed')
            teams.update_team_state(root_session_id, status='failed', turn_read_only=False, turn_id=None, checkpoint=None,
                                    workflow_actor_sid=None, active_roles=[])
        finally:
            if _active_stop_events.get(root_session_id) is stop_event:
                _active_stop_events.pop(root_session_id, None)


def interrupt_team_session(board, root_session_id):
    """Stop the active Team Orchestrator loop AND interrupt its currently executing host worker(s)."""
    with board.lock, _active_runs_lock:
        ev = _active_stop_events.get(root_session_id)
        info = teams.get_team_session(root_session_id)
        state = (info or {}).get('state') or {}
        worker_sids = []
        seen_wsids = set()
        for wsid in [state.get('active_worker_sid'), *[
            slot.get('worker_sid')
            for slot in (state.get('active_roles') or [])
            if isinstance(slot, dict)
        ]]:
            if isinstance(wsid, str) and wsid and wsid not in seen_wsids:
                seen_wsids.add(wsid)
                worker_sids.append(wsid)
        if ev is not None:
            ev.set()
        else:
            checkpoint = state.get('checkpoint') or {}
            request_id = checkpoint.get('workflow_turn_id')
            if request_id:
                followup = board.followups.get(root_session_id) or {}
                if followup.get('client_request_id') == request_id:
                    followup.update(status='failed', stopped=True)
                followup_outbox.sync_from_followup(root_session_id, request_id, status='canceled')
        updates = {
            'status': 'stopped',
            'active_role_id': None,
            'active_worker_sid': None,
            'active_roles': [],
            'active_harness': None,
        }
        if ev is None:
            updates.update(
                turn_read_only=False, turn_id=None, checkpoint=None, workflow_actor_sid=None,
                phase_label=None, active_role_name=None, active_role_host=None, hold_coordinator_draft=False,
            )
            if (state.get('final_gate_state') or {}).get('status') == 'running':
                updates['final_gate_state'] = None
        teams.update_team_state(root_session_id, **updates)
    for worker_sid in worker_sids:
        with board.lock:
            wtask = board.sessions.get(worker_sid) or {}
            fstate = board.followups.get(worker_sid) or {}
            bridge = fstate.get('bridge')
            wprovider = wtask.get('provider')
            wturn = wtask.get('turn_id')
        for method_name in ('interrupt', 'stop', 'cancel'):
            fn = getattr(bridge, method_name, None)
            if callable(fn):
                try:
                    fn()
                    break
                except Exception:
                    pass
        if wprovider == 'antigravity':
            antigravity_stops(board)[worker_sid] = time.time()
        elif wprovider == 'claude':
            claude_stops(board)[worker_sid] = time.time()
            mark_claude_stopped(worker_sid)
        elif wprovider == 'codex' and wturn:
            try:
                interrupt_app_turn(worker_sid, wturn)
            except Exception:
                pass
    board.bump_event_seq()
    return {'ok': True, 'notice': '已停止当前多 Agent 协同任务'}


def _timestamp_epoch(value):
    try:
        seconds = parse_timestamp_seconds(value)
    except (OverflowError, OSError):
        return 0.0
    return seconds if seconds is not None and math.isfinite(seconds) else 0.0


def _sanitize_delta_messages(raw_messages):
    cleaned = []
    for msg in raw_messages or ():
        if not isinstance(msg, dict):
            continue
        if msg.get('role') == 'user':
            text = teams.sanitize_team_user_message(msg.get('text') or '')
            if text is None:
                continue
            if text != (msg.get('text') or ''):
                msg = dict(msg, text=text)
        cleaned.append(msg)
    return cleaned


def _extract_raw_delegation_mentions(raw_text):
    if not isinstance(raw_text, str) or '<tower-delegate' not in raw_text.lower():
        return []
    mentions = []
    for match in teams.DELEGATE_TAG_RE.finditer(teams.strip_acceptance_tags(raw_text)):
        attrs = {}
        rest = match.group(1)
        while rest.strip():
            attr = teams.DELEGATE_ATTR_RE.match(rest)
            if not attr or attr[1].lower() in attrs:
                break
            attrs[attr[1].lower()] = next(part for part in attr.groups()[1:] if part is not None)
            rest = rest[attr.end():]
        target = str(attrs.get('to') or '').strip().lstrip('@')
        if target:
            mentions.append(target)
    return mentions


def _resolve_reply_intermediate(entries, idx, entry, team_cfg):
    """Determine `(is_intermediate, delegated_to)` for a `role_reply` ledger entry."""
    meta = entry.get('meta') or {}
    delegated_to = list(meta.get('delegated_to') or ()) if isinstance(meta.get('delegated_to'), list) else []
    if not delegated_to:
        delegated_to = _extract_raw_delegation_mentions(entry.get('text') or '')
    if isinstance(meta.get('is_intermediate'), bool):
        return meta['is_intermediate'], delegated_to
    if meta.get('imported_baseline'):
        return bool(delegated_to), delegated_to
    if delegated_to:
        return True, delegated_to

    cfg = team_cfg if isinstance(team_cfg, dict) else {}
    mode = str(cfg.get('mode') or 'dynamic').strip().lower()
    coord_id = teams.coordinator_role_id(cfg) if cfg else 'lead'
    coord_mention = str(cfg.get('coordinator_role') or coord_id).strip().lstrip('@')
    role_id = teams.base_role_id(entry.get('role_id') or '')
    mention = str(meta.get('mention') or '').strip().lstrip('@')

    # Find turn boundary backward (latest human user message or mode divider).
    turn_user_idx = -1
    for back in range(idx - 1, -1, -1):
        prev = entries[back]
        p_kind = prev.get('entry_kind')
        p_meta = prev.get('meta') or {}
        if p_kind == 'system' and p_meta.get('kind') == 'mode_divider':
            break
        if p_kind == 'user':
            if teams.sanitize_team_user_message(prev.get('text') or '') is not None:
                turn_user_idx = back
                break

    if mode == 'pipeline':
        for fwd in range(idx + 1, len(entries)):
            nxt = entries[fwd]
            n_kind = nxt.get('entry_kind')
            n_meta = nxt.get('meta') or {}
            if n_kind == 'user' and teams.sanitize_team_user_message(nxt.get('text') or '') is not None:
                break
            if n_kind == 'system' and n_meta.get('kind') == 'mode_divider':
                break
            if n_kind == 'checkpoint':
                cp_kind = n_meta.get('checkpoint_kind') or n_meta.get('kind') or 'stage_confirm'
                if cp_kind == 'stage_confirm':
                    return False, delegated_to
            if n_kind in {'handoff', 'role_reply'}:
                return True, delegated_to
        return False, delegated_to

    is_coord_reply = bool(
        (role_id and role_id == coord_id)
        or (mention and mention in {coord_id, coord_mention})
    )
    if is_coord_reply:
        for fwd in range(idx + 1, len(entries)):
            nxt = entries[fwd]
            n_kind = nxt.get('entry_kind')
            n_meta = nxt.get('meta') or {}
            if n_kind == 'system' and n_meta.get('kind') != 'mode_divider':
                continue
            if n_kind == 'handoff':
                from_m = str(n_meta.get('from_mention') or '').strip().lstrip('@')
                if teams.base_role_id(nxt.get('role_id') or '') == coord_id or from_m in {coord_id, coord_mention}:
                    return True, delegated_to
            break
        return False, delegated_to

    # Non-coordinator sub-role: expanded only if directly @mentioned by user with no prior handoff in this turn.
    if turn_user_idx >= 0:
        has_prior_handoff = any(entries[k].get('entry_kind') == 'handoff' for k in range(turn_user_idx + 1, idx))
        if not has_prior_handoff:
            user_clean = teams.sanitize_team_user_message(entries[turn_user_idx].get('text') or '') or ''
            m_user = teams.USER_MENTION_PREFIX_RE.match(user_clean)
            if m_user:
                tok = m_user.group(1).strip().lower()
                role_name = str(meta.get('role_name') or '').strip().lower()
                if tok in {role_id.lower(), mention.lower(), role_name}:
                    return False, delegated_to
    return True, delegated_to


def read_single_model_delta(board, root_session_id, *, info=None, entries=None):
    """Read the native tail that has yet to be incorporated into the team ledger."""
    info = info if info is not None else teams.get_team_session(root_session_id)
    state = (info or {}).get('state') or {}
    target = teams.coordinator_worker_sid(info) or root_session_id
    with board.lock:
        task = board.sessions.get(target) or {}
        if target == root_session_id and (task.get('is_team_root') or state.get('virtual_root')):
            return {}
    try:
        raw = read_raw_host_transcript(board, target) or {}
    except (OSError, KeyError):
        return {}
    native_messages = raw.get('messages') or []
    baseline = state.get('single_model_baseline_count')
    if isinstance(baseline, int):
        delta = native_messages[baseline:]
    else:
        # Old releases deleted the team row. The surviving ledger timestamp
        # lets us recover later native messages without replaying the baseline.
        if entries is None:
            entries = teams.list_ledger_entries(root_session_id)
        cutoff = state.get('disabled_at') or max((e['created_at'] for e in entries), default=0)
        delta = [m for m in native_messages if _timestamp_epoch(m.get('timestamp')) > cutoff]
    return dict(raw, messages=_sanitize_delta_messages(delta), native_session_id=target)


def read_team_transcript(board, root_session_id, *, native_images=None):
    """Build the unified timeline from `team_ledger` + live streaming steps of any active worker."""
    info = teams.get_team_session(root_session_id)
    team_cfg = (info or {}).get('config') or {}
    entries = teams.list_ledger_entries(root_session_id)
    messages = []
    image_sources = {}
    for entry_idx, e in enumerate(entries):
        kind = e['entry_kind']
        meta = e.get('meta') or {}
        if isinstance(meta.get('single_model_message'), dict):
            imported = meta['single_model_message']
            if imported.get('role') == 'user':
                cleaned_user = teams.sanitize_team_user_message(imported.get('text') or '')
                if cleaned_user is None:
                    continue
                if cleaned_user != (imported.get('text') or ''):
                    imported = dict(imported, text=cleaned_user)
            messages.append(imported)
            image_sources[id(imported)] = meta.get('native_session_id')
        elif kind == 'user':
            cleaned_user = teams.sanitize_team_user_message(e['text'])
            if cleaned_user is None:
                continue
            msg = {
                'role': 'user',
                'text': cleaned_user,
                'timestamp': e['created_at'],
            }
            if meta.get('request_id'):
                msg['request_id'] = meta['request_id']
                msg['team_meta'] = {key: meta.get(key) for key in ('source', 'node_key', 'stage_mode')}
            img_ids = meta.get('image_ids') or []
            if img_ids:
                msg['images'] = [
                    {'url': f'/api/sessions/{root_session_id}/uploads/{iid}', 'alt': iid}
                    for iid in img_ids
                    if isinstance(iid, str) and iid
                ]
            messages.append(msg)
        elif kind in {'plan', 'gate'}:
            messages.append({
                'role': 'assistant',
                'phase': 'final_answer',
                'text': e['text'],
                'timestamp': e['created_at'],
                'team_meta': {
                    **meta,
                    'kind': kind,
                },
            })
        elif kind == 'handoff':
            messages.append({
                'role': 'assistant',
                'phase': 'final_answer',
                'text': e['text'],
                'timestamp': e['created_at'],
                'team_meta': {
                    **meta,
                    'kind': 'handoff',
                },
            })
        elif kind == 'checkpoint':
            messages.append({
                'role': 'assistant',
                'phase': 'final_answer',
                'text': e['text'],
                'timestamp': e['created_at'],
                'team_meta': {
                    **meta,
                    'kind': 'checkpoint',
                    'checkpoint_kind': meta.get('checkpoint_kind') or meta.get('kind') or 'stage_confirm',
                },
            })
        elif kind == 'role_reply':
            is_intermediate, delegated_to = _resolve_reply_intermediate(entries, entry_idx, e, team_cfg)
            reply_msg = {
                'role': 'assistant',
                'phase': 'final_answer',
                'text': teams.clean_display_reply(e['text']),
                'timestamp': e['created_at'],
                'team_meta': {
                    **meta,
                    'kind': 'role_reply',
                    'role_id': e['role_id'],
                    'is_intermediate': is_intermediate,
                    **({'delegated_to': delegated_to} if delegated_to else {}),
                },
            }
            if isinstance(meta.get('turn_metrics'), dict):
                reply_msg['turn_metrics'] = dict(meta['turn_metrics'])
            messages.append(reply_msg)
        elif kind == 'system':
            messages.append({
                'role': 'assistant',
                'phase': 'final_answer',
                'text': e['text'],
                'timestamp': e['created_at'],
                'team_meta': {
                    **meta,
                    'kind': meta.get('kind') or 'system',
                    'role_id': e['role_id'],
                },
            })

    # External system messages bypass orchestration. Project these turns from
    # the native log into the same timeline, after the imported baseline.
    with board.lock:
        root_task = dict(board.sessions.get(root_session_id) or {})
    st = (info or {}).get('state') or {}
    enabled = bool(info and st.get('enabled', True) is True)
    if root_task.get('provider') == 'antigravity' and not (root_task.get('is_team_root') or st.get('virtual_root')):
        baseline_at = max(
            (_timestamp_epoch(e['created_at']) for e in entries if (e.get('meta') or {}).get('imported_baseline')),
            default=0,
        )
        known_requests = {m['request_id'] for m in messages if m.get('request_id')}
        projected = []
        external_turn = False
        native_root = read_raw_host_transcript(board, root_session_id).get('messages') or []
        native_target = teams.coordinator_worker_sid(info) or root_session_id
        disabled_baseline = st.get('single_model_baseline_count') if not enabled and native_target == root_session_id else None
        for index, msg in enumerate(native_root):
            if isinstance(disabled_baseline, int) and index >= disabled_baseline:
                break
            if msg.get('kind') == 'compaction':
                projected.append(msg)
                continue
            if msg.get('role') == 'user':
                external_turn = bool(
                    msg.get('workflow_trigger') and msg.get('request_id') not in known_requests
                    and _timestamp_epoch(msg.get('timestamp')) >= baseline_at
                )
                if external_turn and msg.get('request_id'):
                    known_requests.add(msg['request_id'])
            if external_turn:
                projected.append(msg)
        if projected:
            image_sources.update((id(msg), root_session_id) for msg in projected)
            messages.extend(projected)
            messages.sort(key=lambda msg: _timestamp_epoch(msg.get('timestamp')))

    # Append live streaming process/tool steps from the currently active worker (including upgraded root workers!).
    active_worker_sid = st.get('active_worker_sid')
    active_role_id = st.get('active_role_id')
    active_worker_baseline = int(st.get('active_worker_baseline') or 0)
    active_harness = st.get('active_harness')
    active_worker_metrics = None
    if enabled and st.get('status') == 'running' and active_worker_sid:
        roles = ((info or {}).get('config') or {}).get('roles') or []
        role = next((r for r in roles if r['id'] == active_role_id), None)
        try:
            wtr = read_raw_host_transcript(board, active_worker_sid)
            if isinstance(wtr.get('current_turn_metrics'), dict):
                active_worker_metrics = dict(wtr['current_turn_metrics'])
            wmsgs = wtr.get('messages') or []
            if active_worker_baseline > 0:
                scoped = wmsgs[active_worker_baseline:] if len(wmsgs) > active_worker_baseline else []
            else:
                scoped = wmsgs
            last_user_idx = -1
            for idx in range(len(scoped) - 1, -1, -1):
                if scoped[idx].get('role') == 'user':
                    last_user_idx = idx
                    break
            live_tail = scoped[last_user_idx + 1:] if last_user_idx >= 0 else scoped
            last_assistant = next((msg for msg in reversed(live_tail) if msg.get('role') == 'assistant'), None)
            for lm in live_tail:
                if lm.get('role') != 'assistant':
                    continue
                copied = dict(lm)
                if st.get('hold_coordinator_draft') and (lm is last_assistant or lm.get('phase') == 'final_answer'):
                    if not lm.get('tool_steps'):
                        continue
                    copied.update(text='', phase='commentary', images=[])
                raw_live_text = copied.get('text') or ''
                live_has_delegate = '<tower-delegate' in raw_live_text.lower()
                if copied.get('text'):
                    copied['text'] = teams.clean_display_reply(copied['text'])
                if role:
                    live_mode = str((team_cfg or {}).get('mode') or 'dynamic').strip().lower()
                    live_coord = teams.coordinator_role_id(team_cfg) if team_cfg else 'lead'
                    live_is_subrole = (live_mode != 'pipeline') and role['id'] != live_coord
                    copied['team_meta'] = {
                        'kind': 'role_live',
                        'role_id': role['id'],
                        'role_name': role['name'],
                        'mention': role['mention'],
                        'color': role['color'],
                        'host': role['host'],
                        'harness': role['harness'],
                        'actual_harness': active_harness or role['harness'],
                        'model': role['model'],
                        'is_intermediate': bool(live_is_subrole or live_has_delegate),
                    }
                messages.append(copied)
                image_sources[id(copied)] = active_worker_sid
        except Exception:
            pass

    delta = read_single_model_delta(board, root_session_id, info=info, entries=entries) if not enabled else {}
    for msg in delta.get('messages') or []:
        messages.append(msg)
        image_sources[id(msg)] = delta['native_session_id']
    # Keep image requests scoped to the visible session, including after the
    # native tail is persisted in the ledger on re-entry.
    for index, message in enumerate(messages):
        if not message.get('images'):
            continue
        images = []
        for image_index, image in enumerate(message['images']):
            url = image.get('url', '')
            match = re.fullmatch(r'/api/sessions/([0-9a-f-]{36})/images/(\d+)/(\d+)', url)
            if match and match[1] == image_sources.get(id(message)):
                if native_images is not None:
                    native_images[index, image_index] = (match[1], int(match[2]), int(match[3]))
                image = dict(image, url=f'/api/sessions/{root_session_id}/images/{index}/{image_index}')
            images.append(image)
        messages[index] = dict(message, images=images)
    followup_outbox.reconcile(root_session_id, messages)
    revision = len(entries) * 100 + len(messages) + int(delta.get('revision') or 0)
    res = {'messages': messages, 'revision': revision}
    if not enabled:
        if delta.get('current_turn_metrics'):
            res['current_turn_metrics'] = delta['current_turn_metrics']
    elif st.get('status') == 'running' or root_task.get('status') == 'running':
        started_at = root_task.get('turn_started_at') or root_task.get('prompt_at')
        cur_m = dict(active_worker_metrics or {})
        if isinstance(started_at, (int, float)) and started_at > 0:
            cur_m['started_at'] = float(started_at)
            cur_m['duration_ms'] = max(0, int(round((time.time() - float(started_at)) * 1000)))
        cur_m['active'] = True
        if cur_m:
            res['current_turn_metrics'] = cur_m
    return res
