"""Cross-host Multi-Agent Orchestrator Engine & Live Timeline Splicer.

Coordinates multiple desktop/CLI host workers (`codex`, `claude`, `antigravity`)
under one unified Team Session (`root_session_id`), maintaining persistent per-role
worker sessions, cursor-based delta context sync, sequential pipelines with
`PASS`/`REVISE` review bounce-backs and human confirmation checkpoints, dynamic
`<tower-delegate>` fan-out/handoffs, and direct `@role` user routing.
"""
from __future__ import annotations

import atexit
import concurrent.futures
from collections import deque
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime, timezone
from http.server import HTTPServer
import hashlib
import inspect
import json
import logging
import sqlite3
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time
import uuid
from threading import Event as _ThreadEvent
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

import antigravity_app_sidecar
import antigravity_followups as antigravity_queue
import antigravity_launch
from app_controls import interrupt_app_turn
from app_native_bridge import AppNativeBridge, NativeBusy, NativeUnavailable, relay_health
import app_server_bridge
from app_server_bridge import AppServerBridge, BridgeError, query_app_server, resolve_codex_cli, start_named_thread
import claude_launch
import cli_turn_runner
import followup_outbox
import project_groups
import session_hosts

from tatai import identity, paths
from tatai.core.orchestration import runtime_bridge
from tatai.core import archive_bridge, compliance_sanitizer, final_gate, final_gate_evidence, goal_anchor, goal_ledger, hook_bridge, probe_wait, proposal_review, review_guard, schedule_store, step_state_sensor, team_policy, teams
from tatai.core.convergence_guard import (
    ConvergenceTracker as _ConvergenceTracker,
    _BENIGN_FAILURE_PHRASE_RE,
    _EVIDENCE_CANDIDATE_RE,
    _FAILURE_SIGNAL_RE,
    _PASSING_VERIFICATION_RE,
    _TOWER_TRACE_TAG_RE,
    _without_ephemeral_doc_fetch_changes,
    extract_failure_signature,
    external_progress_fingerprint as _external_progress_fingerprint,
    is_distinct_phase_brief as _is_distinct_phase_brief,
    normalize_review_rel_paths as _normalize_review_rel_paths,
    receipts_have_failure_signal as _receipts_have_failure_signal,
    review_slice_key as _review_slice_key,
    stall_trace_entry as _stall_trace_entry,
    step_changed_files as _raw_step_changed_files,
    step_evidence_keys as _step_evidence_keys,
    step_has_stall_signal as _step_has_stall_signal,
    step_status_and_progress as _step_status_and_progress,
)
from tatai.core import hook_protocol, turn_triggers
from tatai.core.dispatch import cli_dispatch_prompt, dispatch_antigravity_sidecar_followup, register_followup_intent
from tatai.core.events import content_stamp, raw_transcript_cache_stamp
from tatai.core.approvals.policy import ASK as TIER_ASK, TURBO as TIER_TURBO
from tatai.core.ids import SESSION_ID_RE, UUID_TEXT
from tatai.core.observed import persist_observed
from tatai.core.permissions import board_approvals, board_permissions
from tatai.core.uploads import readable_upload_paths, attachment_descriptor, is_video_id
from tatai.core.prompts import (
    editable_prompt, extract_referenced_sessions, image_prompt, public_referenced_sessions,
    strip_prompt_prefixes, with_reply_language,
)
from tatai.core.transcript_cache import (
    FORMATTED_CACHE_MAX_BYTES, _session_transcript_lock, estimate_item_bytes,
    get_formatted_transcript, put_formatted_transcript,
)
from tatai.core.transcripts import (
    human_outbox_messages, is_worktree_conflict_request, is_worktree_conflict_trigger,
    read_raw_host_transcript, with_system_trigger_messages,
)
from tatai.core.turn_metrics import parse_timestamp_seconds
from tatai.hosts.codex.transcript import codex_context_limit
from tatai.core.write_attribution import (
    ActiveWorkspaceClaims,
    _DELETION_SUFFIX,
    _exclude_scope_files,
    _external_path,
    _filter_files_by_scope,
    _local_scope_paths,
    _relative_path,
    attribute_step_changed_files,
    inspect_step_tool_trajectory,
    resolve_external_scope_roots,
)
from tatai.hosts.antigravity import acp as agy_acp
from tatai.hosts.antigravity.app import (
    _bind_antigravity_app_launch,
    cancel_antigravity_invocation,
    direct_bridge_available,
    sidecar_owns_conversation_hub,
    resolve_project_id_for_cwd,
    excluded_launch_conv_ids,
    run_direct_agentapi_job,
    schedule_hide_background_conversation,
    wake_antigravity_app,
)
from tatai.hosts.antigravity.state import (
    active_antigravity_desktop_takeover,
    antigravity_desktop_dispatch_lock,
    antigravity_desktop_takeovers,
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
from tatai.hosts.codex.app import schedule_archive_codex_background_thread
from tatai.hosts.codex.projects import codex_project_for
from tatai.hosts.codex.turns import launch_codex_followup

_active_runs_lock = threading.Lock()
_active_stop_events = {}  # root_session_id -> threading.Event
_active_runs = {}  # root_session_id -> _TeamRunContext
_parallel_state_lock = threading.RLock()
_LOG = logging.getLogger(__name__)
_PROBE_REJECTION_LIMIT = 2
_DELEGATION_PARSE_REJECTION_LIMIT = 2
_ASYNC_HANDOFF_REJECTION_LIMIT = 2
_WATCH_STOP_REASON = '用户手动停止会话，已自动暂停关联守望'
_CODEX_TOP_LEVEL_KEY_RE = re.compile(r'''(approval_policy|sandbox_mode)\s*=\s*["']([^"']*)["']\s*(?:#.*)?$''')
_PROBE_OPEN_SCAN_RE = re.compile(
    r'(?P<opening><tower-probe(?=[\s/>]|\Z))|' + teams._INLINE_CODE_PATTERN, re.DOTALL | re.IGNORECASE,
)

WORKER_STEP_TIMEOUT = 7200.0  # 2h hard ceiling for actively progressing coding/testing steps
WORKER_IDLE_TIMEOUT = 1800.0  # 30m inactivity/stall timeout when zero activity heartbeats arrive
NATIVE_AUTO_RESUME_WINDOW = 1800
RESTART_CONTROL_PLANE_READY_TIMEOUT = 120.0
NATIVE_AUTO_RESUME_INTERVAL = 3.0
NATIVE_HARNESS_HOSTS = frozenset({'codex', 'antigravity'})
RESTART_AUTO_RESUME_DELAY = 4.0
RESTART_AUTO_RESUME_MAX_AGE = 1800.0
RESTART_AUTO_RESUME_MAX_RETRIES = 5
RESTART_RECOVERY_WINDOW = 600.0
CLI_FALLBACK_NOTICE = '桌面原生未连接，已按主控授权改用命令行'
READONLY_CODEX_FAILOVER_NOTICE = 'Antigravity 不可用，已切换至 Codex CLI'
WORKSPACE_PROBE_TIMEOUT = 3.0
WORKSPACE_WAIT_INTERVAL = 3.0
ANTIGRAVITY_EMPTY_REPLY_REVERIFY_TIMEOUT = 45.0
ANTIGRAVITY_AWAITING_REPLY_TIMEOUT = 300.0
ANTIGRAVITY_EMPTY_REPLY_STOP_FLUSH_GRACE = 12.0
ANTIGRAVITY_EMPTY_REPLY_POLL_INTERVAL = 0.5
ANTIGRAVITY_EMPTY_REPLY_PROBE_INTERVAL = 2.0
ANTIGRAVITY_EMPTY_REPLY_CONFIRM_IDLE_POLLS = 3
_workspace_probes = {}  # path -> {'done': Event, 'ok': bool, 'reason': str}
_workspace_probe_lock = threading.Lock()


def workspace_access_hint(path):
    return (
        f'Tower 暂时无法访问工作目录 {path}。如果项目在外接硬盘上，macOS 可能正在等待「可移除宗卷」授权：'
        '请在系统弹窗中点「允许」，或到「系统设置 → 隐私与安全性 → 文件和文件夹 → Tower」打开「可移除宗卷」，'
        '授权后会自动继续。'
    )


def probe_workspace_access(path, timeout=WORKSPACE_PROBE_TIMEOUT):
    """Whether `path` can be listed within `timeout`, as `(ok, reason)`.

    File access by Tower can block indefinitely (e.g. macOS holds `open()` while a privacy prompt for a
    removable volume is pending), so the probe runs on a daemon thread and only one probe per path is ever
    in flight; a stuck probe is reused instead of piling up threads. `reason` is `blocked`, `denied` or
    `missing` when not ok.
    """
    if not path:
        return True, ''
    with _workspace_probe_lock:
        probe = _workspace_probes.get(path)
        if probe is None or probe['done'].is_set():
            probe = {'done': threading.Event(), 'ok': False, 'reason': 'blocked'}
            _workspace_probes[path] = probe

            def run(entry=probe):
                try:
                    with os.scandir(path) as items:
                        next(items, None)
                    entry.update(ok=True, reason='')
                except FileNotFoundError:
                    entry.update(ok=False, reason='missing')
                except OSError:
                    entry.update(ok=False, reason='denied')
                finally:
                    entry['done'].set()

            threading.Thread(target=run, daemon=True, name='workspace-access-probe').start()
    if not probe['done'].wait(timeout):
        return False, 'blocked'
    return probe['ok'], probe['reason']


MAX_WORKER_WAITS = 12
CONVERGENCE_ROLE_CYCLE_LIMIT = 3  # Consecutive stalled waves before pausing a delegation.
MAX_PARALLEL_NONWRITE_BATCH = 4
MAX_PARALLEL_WRITE_BATCH = 3
AUTO_REVIEW_SHARD_MAX_FILES = 12
AUTO_REVIEW_SHARD_MAX_LINES = 800
AUTO_REVIEW_SHARD_CAP = 2  # Never exceed MAX_PARALLEL_NONWRITE_BATCH
INTRA_TURN_ROTATE_CONTEXT_RATIO = 0.78
COORDINATOR_NEW_TURN_ROTATE_CONTEXT_RATIO = 0.78
COORDINATOR_INTRA_TURN_ROTATE_CONTEXT_RATIO = 0.78
COORDINATOR_SETTLED_BOUNDARY_WORKING_SET_TOKENS = 150_000
COORDINATOR_NEW_TURN_MAX_WORKING_SET_TOKENS = 220_000
COORDINATOR_INTRA_TURN_MAX_WORKING_SET_TOKENS = 260_000
DEFAULT_FALLBACK_CONTEXT_WINDOW = 200_000
WORKER_COLD_CACHE_TTL_SECS = 600.0  # 10m KV cache expiry threshold for non-coordinator workers
WORKER_COLD_ROTATE_MIN_TOKENS = 180_000
WORKER_MAX_COMPACTIONS = 2
COORDINATOR_COLD_ROTATE_MIN_TOKENS = 200_000
COORDINATOR_IDLE_EXPIRED_ROTATE_MIN_TOKENS = 100_000
COORDINATOR_COLD_CACHE_TTL_SECS = 600.0  # 10m KV cache expiry threshold
COORDINATOR_INTRA_TURN_COLD_MIN_TOKENS = 200_000
COORDINATOR_COLD_MISS_MIN_RATIO = 0.45
COORDINATOR_COLD_MISS_MAX_CACHE_RATIO = 0.25
REVIEW_WARM_CACHE_TTL_SECS = 600.0
REVIEW_WARM_HEAVY_CONTEXT_TOKENS = 100_000
REVIEW_WARM_HEAVY_TTL_SECS = 420.0
COORDINATOR_MAX_COMPACTIONS = 2
PASSIVE_HUMAN_WAIT_PROBE_INTERVAL = 30.0
RECENT_REVIEW_HISTORY_TTL_SECS = 6 * 3600.0
STAGE_SOFT_GATE_DURATION_SECS = teams.DEFAULT_STAGE_BUDGET_MINUTES * 60
STAGE_SOFT_GATE_UNCACHED_TOKENS = teams.DEFAULT_STAGE_BUDGET_UNCACHED_TOKENS
OPS_QA_ROTATE_CONTEXT_TOKENS = 180_000
OPS_QA_ROTATE_TOTAL_TOKENS = 3_000_000
DISJOINT_CODE_SLICE_MIN_CONTEXT_TOKENS = 80_000


class _HarnessUnavailablePause(Exception):
    """Pause a role until its configured execution channel is available."""

    def __init__(self, *, role, host, reason, can_fallback_cli=True, requires_sidecar=False,
                 pause_kind='harness_unavailable', recovery_mode='preflight',
                 pause_title=None, resume_hint=None, force_rotate_reason=None):
        super().__init__(reason)
        self.role = role
        self.host = host
        self.reason = reason
        self.can_fallback_cli = bool(can_fallback_cli)
        self.requires_sidecar = requires_sidecar
        self.pause_kind = pause_kind
        self.recovery_mode = recovery_mode
        self.pause_title = pause_title
        self.resume_hint = resume_hint
        self.force_rotate_reason = force_rotate_reason


class _ReadonlyCodexFailover(Exception):
    """Hand a failed Antigravity attempt back to the role step for a Codex retry."""

    def __init__(self, role, reason):
        super().__init__(reason)
        self.role = role


class _QuotaOnFallbackHost(RuntimeError):
    def __init__(self, host, error):
        super().__init__(str(error))
        self.host = host


class TeamBusyError(RuntimeError):
    pass


class MidTurnUnsupportedError(RuntimeError):
    pass


class _SubtaskCanceledByCoordinator(Exception):
    def __init__(self, step_changes=None):
        super().__init__()
        self.step_changes = step_changes or {}


@dataclass
class _SubtaskHandle:
    slot_id: str
    role: dict
    brief: str
    slice_label: str | None = None
    task_id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    worker_sid: str | None = None
    cancel_event: threading.Event = field(default_factory=threading.Event)
    canceled_by_coordinator: bool = False
    cancel_reason: str = ''
    started_at: float = field(default_factory=time.monotonic)
    future: concurrent.futures.Future | None = None

    def matches(self, target, selector):
        values = {
            'target': (self.task_id, self.slot_id, self.role['id'], self.role['mention'], self.slice_label),
            'slot': (self.task_id, self.slot_id),
            'role': (self.role['id'], self.role['mention']),
            'slice': (self.slice_label,),
        }
        return (selector == 'target' and target == 'all') or any(
            target == value.lstrip('@').casefold() for value in values[selector] if value
        )


@dataclass
class _MidTurnInjectionGuard:
    lock: threading.Lock = field(default_factory=threading.Lock)
    pending: bool = False
    closed: bool = False
    baseline: int | None = None
    injected_prompts: list[str] = field(default_factory=list)

    def accepts(self, cursor):
        return not self.pending and (self.baseline is None or cursor > self.baseline)


@dataclass
class _TeamRunContext:
    stop_event: threading.Event
    mode: str
    lock: threading.RLock = field(default_factory=threading.RLock)
    wakeup_event: threading.Event = field(default_factory=threading.Event)
    phase: str = 'settling'
    coordinator_busy: bool = False
    coordinator_worker_sid: str | None = None
    mid_turn_inject_guard: _MidTurnInjectionGuard | None = None
    mid_turn_inbox: deque = field(default_factory=deque)
    subtasks: list = field(default_factory=list)
    delivered: dict = field(default_factory=dict)
    canceled_worker_sids: set = field(default_factory=set)


_MID_TURN_UNSUPPORTED = '当前对话不支持运行中直接追问，请等待本轮结束或先手动停止当前任务'
_CANCEL_TASK_RE = re.compile(
    r'<tower-cancel-task\b(?P<attrs>(?:"[^"]*"|\'[^\']*\'|[^\'"<>])*)'
    r'(?:/\s*>|(?<!/)>(?P<body>.*?)</tower-cancel-task\s*>)',
    re.IGNORECASE | re.DOTALL,
)
_CANCEL_TASK_ATTR_RE = re.compile(r'''(\w+)\s*=\s*(["'])(.*?)\2''', re.DOTALL)


def _parse_cancel_tasks(text):
    directives = []
    for match in _CANCEL_TASK_RE.finditer(text or ''):
        attrs = {key.lower(): value.strip() for key, _, value in _CANCEL_TASK_ATTR_RE.findall(match['attrs'])}
        for selector in ('target', 'role', 'slot', 'slice'):
            if target := attrs.get(selector, '').lstrip('@').casefold():
                reason = attrs.get('reason') or (match['body'] or '').strip() or '主控取消'
                directives.append((selector, target, reason[:300]))
                break
    return directives


class _ServiceShutdownInterrupt(BaseException):
    """Raised during process shutdown so active team turns exit without wiping restart checkpoints."""


_service_shutting_down = threading.Event()


def begin_service_shutdown():
    """Signal Tower process shutdown and wake orchestration loops without flagging manual stop."""
    _service_shutting_down.set()
    with _active_runs_lock:
        contexts = list(_active_runs.values())
    for ctx in contexts:
        try:
            ctx.wakeup_event.set()
        except Exception:
            pass


def reset_service_shutdown():
    """Clear the process-shutdown signal (for isolated test cleanup)."""
    _service_shutting_down.clear()


def is_service_shutting_down():
    """True once Tower shutdown has started or Python is finalizing."""
    return bool(_service_shutting_down.is_set() or sys.is_finalizing())


def _is_interpreter_shutdown_error(exc):
    """True when `exc` (or its cause/context chain) stems from Python interpreter shutdown."""
    seen = set()
    cur = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, _ServiceShutdownInterrupt):
            return True
        msg = str(cur).lower()
        if isinstance(cur, RuntimeError) and (
            'interpreter shutdown' in msg
            or 'cannot schedule new futures' in msg
            or 'cannot create new thread' in msg
            or "can't start new thread" in msg
        ):
            return True
        if isinstance(cur, ImportError) and 'sys.meta_path is none' in msg:
            return True
        cur = cur.__cause__ or cur.__context__
    return False


atexit.register(begin_service_shutdown)


def _check_step_cancellation(stop_event, cancel_event=None):
    if stop_event is not None and stop_event.is_set():
        raise InterruptedError('协同任务已停止')
    if is_service_shutting_down():
        raise _ServiceShutdownInterrupt()
    if cancel_event is not None and cancel_event.is_set():
        raise _SubtaskCanceledByCoordinator()


def _active_run(root_session_id):
    with _active_runs_lock:
        return _active_runs.get(root_session_id)


def is_team_stopping(root_session_id):
    with _active_runs_lock:
        event = _active_stop_events.get(root_session_id)
        return event is not None and event.is_set()


def _has_running_subtasks(ctx):
    return any(handle.future is not None and not handle.future.done() for handle in ctx.subtasks)


def can_wake_coordinator_mid_turn(root_session_id):
    ctx = _active_run(root_session_id)
    if ctx is None:
        return False
    with ctx.lock:
        return (
            ctx.mode == 'dynamic' and not ctx.stop_event.is_set() and not ctx.coordinator_busy
            and (ctx.phase == 'probing' or ctx.phase == 'workers' and _has_running_subtasks(ctx))
        )


def _mid_turn_mode(board, ctx, state, *, antigravity_mode=None, antigravity_bridge_ready=None):
    if (ctx.mode != 'dynamic' or ctx.phase not in {'probing', 'workers', 'coordinator'}
            or ctx.stop_event.is_set() or state.get('status') != 'running'
            or state.get('active_internal_worktree_task') == 'resolve_conflict'
            or (state.get('final_gate_state') or {}).get('status') == 'running'):
        return None
    if not ctx.coordinator_busy:
        if ctx.phase == 'probing' or ctx.phase == 'workers' and _has_running_subtasks(ctx):
            return 'wake_coordinator'
        return None
    worker_sid = ctx.coordinator_worker_sid
    guard = ctx.mid_turn_inject_guard
    if not worker_sid or guard is None:
        return None
    with guard.lock:
        if guard.closed or guard.pending:
            return None
    try:
        from tatai.core.mid_turn import single_session_supports_mid_turn_followup
    except ImportError:
        return None
    if single_session_supports_mid_turn_followup(
        board, worker_sid, antigravity_mode=antigravity_mode, antigravity_bridge_ready=antigravity_bridge_ready,
    ):
        return 'inject_coordinator'
    return None


def team_mid_turn_capability(
    board, root_session_id, *, team_info=None, antigravity_mode=None, antigravity_bridge_ready=None,
):
    ctx = _active_run(root_session_id)
    if ctx is None:
        return False
    with board.lock, ctx.lock:
        info = team_info if team_info is not None else teams.get_team_session(root_session_id)
        return bool(_mid_turn_mode(
            board, ctx, (info or {}).get('state') or {},
            antigravity_mode=antigravity_mode, antigravity_bridge_ready=antigravity_bridge_ready,
        ))


def _team_goal_cwd(board, root_sid):
    cwd = (board.sessions.get(root_sid) or {}).get('cwd') or ''
    from tatai.web.handlers.worktree import bound_worktree

    checkout = bound_worktree(board, root_sid)
    if checkout and checkout['managed_by_tower']:
        cwd = checkout['worktree_path']
    return cwd


def _record_team_goal_message(board, root_sid, text, request_id, cfg, *, turn_entry_seq=None, cwd=None):
    if not text:
        return
    _, stripped_prompt = teams.parse_user_mention(editable_prompt(text), teams.active_roles(cfg))
    if cwd is None:
        cwd = _team_goal_cwd(board, root_sid)
    last_coord_excerpt = teams.latest_visible_role_reply_text(
        root_sid, before_seq=turn_entry_seq,
    )[-2400:]
    goal_ledger.record_user_message(
        root_sid, stripped_prompt, request_id=request_id, source='team',
        assistant_context=last_coord_excerpt, trigger_distill='lazy', distill_policy='team',
        team_cfg=cfg, cwd=cwd,
    )


def _record_mid_turn_followup(board, root_sid, spec, cfg, *, cwd):
    request_id = spec['request_id']
    text = spec.get('clean_prompt', spec.get('prompt')) or '（查看图片）'
    image_ids = list(spec.get('image_ids') or [])
    quote = spec.get('quote')
    meta = {'mid_turn': True, 'request_id': request_id}
    if image_ids:
        meta['image_ids'] = image_ids
    if quote:
        meta['quote'] = quote
    turn_entry_seq = teams.append_ledger_entry(root_sid, 'user', text, meta=meta)
    _record_team_goal_message(
        board, root_sid, spec.get('intent_text') or spec.get('clean_prompt') or spec.get('prompt'),
        request_id, cfg, turn_entry_seq=turn_entry_seq, cwd=cwd,
    )
    followup_outbox.upsert(request_id, root_sid, 'team', text, image_ids=image_ids, quote=quote, state='delivered')
    followup_outbox.reconcile(root_sid, [{'role': 'user', 'request_id': request_id}])
    board.record_followup_request(root_sid, request_id)


def _inject_team_coordinator(board, worker_sid, spec):
    with board.lock:
        task = board.sessions.get(worker_sid) or {}
        provider = task.get('provider')
        bridge = (board.followups.get(worker_sid) or {}).get('bridge')
    if provider == 'antigravity':
        from tatai.hosts.antigravity.app import send_antigravity_mid_turn_followup
        prompt = image_prompt(spec.get('prompt') or spec.get('clean_prompt') or '',
                              spec.get('image_paths') or [], tool='read_file')
        prompt = antigravity_queue.delivery_text(prompt, spec['request_id'])
        register_followup_intent(board, worker_sid, dict(spec, provider=provider, intent_source='team'), prompt)
        return send_antigravity_mid_turn_followup(board, worker_sid, dict(spec, prompt=prompt))
    if provider == 'codex' and callable(getattr(bridge, 'steer', None)):
        try:
            prompt = spec.get('prompt') or spec.get('clean_prompt') or ''
            register_followup_intent(board, worker_sid, dict(spec, provider=provider, intent_source='team'), prompt)
            return bridge.steer(prompt, spec.get('image_paths'))
        except BridgeError as exc:
            raise RuntimeError(str(exc)) from exc
    raise MidTurnUnsupportedError(_MID_TURN_UNSUPPORTED)


def send_team_mid_turn_followup(board, root_session_id, spec, *, inject=None):
    """Accept a queued message for the active controller without stopping its team."""
    request_id = spec['request_id']
    ctx = _active_run(root_session_id)
    if not request_id or ctx is None:
        raise MidTurnUnsupportedError(_MID_TURN_UNSUPPORTED)
    with board.lock, ctx.lock:
        antigravity = (board.sessions.get(ctx.coordinator_worker_sid) or {}).get('provider') == 'antigravity'
    agy_mode = bridge_ready = None
    if antigravity:
        from tatai.hosts.antigravity.app import antigravity_mid_turn_bridge_ready
        agy_mode = get_antigravity_transport_mode()
        bridge_ready = antigravity_mid_turn_bridge_ready(board)
    goal_cwd = _team_goal_cwd(board, root_session_id)
    with board.lock, ctx.lock:
        if request_id in ctx.delivered:
            return dict(ctx.delivered[request_id])
        info = teams.get_team_session(root_session_id)
        if not info:
            raise MidTurnUnsupportedError(_MID_TURN_UNSUPPORTED)
        state = info['state']
        mode = _mid_turn_mode(board, ctx, state, antigravity_mode=agy_mode, antigravity_bridge_ready=bridge_ready)
        if not mode:
            raise MidTurnUnsupportedError(_MID_TURN_UNSUPPORTED)
        result = {'ok': True, 'mid_turn': True, 'mode': mode, 'request_id': request_id}
        if mode == 'wake_coordinator':
            _record_mid_turn_followup(board, root_session_id, spec, info['config'], cwd=goal_cwd)
            ctx.delivered[request_id] = result
            ctx.mid_turn_inbox.append(dict(spec))
            ctx.wakeup_event.set()
        else:
            worker_sid = ctx.coordinator_worker_sid
            guard = ctx.mid_turn_inject_guard
            with guard.lock:
                if guard.closed or guard.pending:
                    raise MidTurnUnsupportedError(_MID_TURN_UNSUPPORTED)
                guard.pending = True
    if mode == 'inject_coordinator':
        baseline = None
        try:
            messages = (read_raw_host_transcript(board, worker_sid) or {}).get('messages') or []
            after_send = (inject or _inject_team_coordinator)(board, worker_sid, spec)
            if not after_send.get('ok'):
                raise RuntimeError('主控宿主未确认收到追问')
            baseline = len(messages)
            with board.lock, ctx.lock:
                _record_mid_turn_followup(board, root_session_id, spec, info['config'], cwd=goal_cwd)
                ctx.delivered[request_id] = result
        finally:
            with guard.lock:
                if baseline is not None:
                    guard.baseline = max(baseline, guard.baseline or 0)
                    guard.injected_prompts.append((spec.get('clean_prompt') or spec.get('prompt') or '').strip())
                guard.pending = False
    board.bump_event_seq()
    return dict(result)


def active_team_run_ids():
    """Read-only snapshot of active orchestration roots for batch readers."""
    with _active_runs_lock:
        return frozenset(_active_stop_events)


def is_team_run_active(session_id):
    """True while `session_id` has an active multi-agent orchestration thread running."""
    if not session_id:
        return False
    with _active_runs_lock:
        return session_id in _active_stop_events


def team_admission_state(root_session_id):
    """Read-only admission classification; persisted 'running' alone is not liveness."""
    record = teams.get_team_session(root_session_id, allow_migration=False)
    if not record:
        return 'not_team'
    state = record.get('state') or {}
    if state.get('enabled', True) is False:
        return 'disabled'
    if state.get('status') == 'paused_checkpoint':
        return 'paused_checkpoint'
    if is_team_run_active(root_session_id):
        return 'running'
    if state.get('status') == 'running':
        return 'stale_running'
    return 'idle'


def _notify_scheduler_idle(board, sid):
    notify = getattr(board, 'notify_scheduler_session_idle', None)
    if callable(notify):
        try:
            notify(sid)
        except Exception:
            pass


def codex_app_runs_unattended():
    """True when the Codex desktop App will run Tower-created threads without asking for approval.

    The App resumes a thread created elsewhere with the top-level `approval_policy` / `sandbox_mode`
    of ~/.codex/config.toml; per-thread `thread/start` settings and the App's own "Full access"
    composer choice do not carry over (verified with Codex 0.171). Anything else makes the first
    sandboxed command wait for a click in the App that the board never sees.
    """
    home = Path(os.environ.get('CODEX_HOME') or Path.home() / '.codex')
    try:
        text = (home / 'config.toml').read_text(encoding='utf-8')
    except (OSError, UnicodeDecodeError):
        return False
    top = {}
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith('['):
            break  # only top-level keys set the defaults
        match = _CODEX_TOP_LEVEL_KEY_RE.match(stripped)
        if match:
            top[match.group(1)] = match.group(2)
    return top.get('approval_policy') == 'never' and top.get('sandbox_mode') == 'danger-full-access'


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
        sidecar_q = antigravity_sidecar(board)
        sidecar = sidecar_q.is_connected()
        ready = bool(direct or sidecar)
        return ready, 'ready' if ready else 'disconnected', {'direct': direct, 'sidecar': sidecar,
            'sidecar_send_model': bool(sidecar and sidecar_q.supports_send_model())}
    return False, 'unsupported', {}


def _is_auto_resumable(state, now):
    cp = state.get('checkpoint') or {}
    if not isinstance(cp, dict):
        return False
    until = cp.get('auto_resume_until')
    if not (
        state.get('status') == 'paused_checkpoint'
        and bool(cp.get('checkpoint_id'))
        and type(until) in (int, float) and math.isfinite(until) and now <= until
    ):
        return False
    kind = cp.get('kind')
    if kind == 'harness_unavailable':
        if cp.get('recovery_mode') == 'manual':
            return False
        return cp.get('blocked_host') in NATIVE_HARNESS_HOSTS
    if kind == 'company_channel':
        return cp.get('company_recovery_mode') in {'preflight', 'aiden', 'same_channel'}
    if kind == 'service_restart':
        return True
    return False


def _required_native_hosts_for_checkpoint(cfg, cp, *, root_req_id=None, root_sid=None):
    """Return native desktop hosts that must be connected before auto-resuming `cp`."""
    if not isinstance(cfg, dict) or not isinstance(cp, dict):
        return []
    if teams.is_company_only_team(cfg) or cp.get('kind') == 'company_channel':
        return []
    roles_by_id = {r['id']: r for r in teams.active_roles(cfg)}
    role_ids = []
    if cp.get('dynamic_resume_role_id'):
        role_ids.append(cp['dynamic_resume_role_id'])
    elif isinstance(cp.get('pending_stage_plan'), list):
        idx = int(cp.get('next_stage_index') or 0)
        plan = cp['pending_stage_plan']
        if 0 <= idx < len(plan) and isinstance(plan[idx], dict) and plan[idx].get('role_id'):
            role_ids.append(plan[idx]['role_id'])
    if not role_ids:
        entry_id = teams.entry_role_id(cfg)
        if entry_id:
            role_ids.append(entry_id)
    agy_mode = get_antigravity_transport_mode()
    required = []
    for rid in role_ids:
        role = roles_by_id.get(rid)
        if not role:
            continue
        host = role.get('host')
        harness = (role.get('harness') or 'auto').strip().lower()
        if host == 'codex' and harness == 'app':
            if _personal_codex_cli_candidate(role) is not None:
                continue
            # Explicit Aiden roles execute through CLI while their personal fallback stays native.
            if not teams.is_company_only_team(cfg) and role.get('fallback_channels') and (
                role.get('model_provider') == 'aiden_gw'
                or app_server_bridge.parse_model_spec(role.get('model'))[0] == 'aiden_gw'
            ):
                degraded, excluded = _get_session_aiden_degradation(root_sid)
                if 'aiden_codex' not in degraded and app_server_bridge.resolve_aiden_model_availability(
                    role.get('model'), exclude_models=excluded,
                )['available']:
                    continue
            if host not in required:
                required.append(host)
        elif host == 'antigravity' and (harness == 'app' or (harness == 'auto' and agy_mode == 'app')):
            if host not in required:
                required.append(host)
    return required


def _worker_attach_key(role_id, slice_label=None, slot_id=None):
    parts = [str(role_id or '')]
    if slice_label:
        parts.append(f'slice={slice_label}')
    if slot_id:
        parts.append(f'slot={slot_id}')
    return '|'.join(parts)


def _save_inflight_checkpoint(root_sid, checkpoint_data, *, state_lock=None, preserve_attaches=False):
    """Persist live execution frame so a Tower restart can resume from the exact step."""
    if not root_sid or not isinstance(checkpoint_data, dict):
        return
    cp = dict(checkpoint_data)
    cp['updated_at'] = time.time()
    lock = state_lock or _parallel_state_lock
    with lock:
        if preserve_attaches:
            cur = ((teams.get_team_session(root_sid) or {}).get('state') or {}).get('inflight_checkpoint')
            if isinstance(cur, dict) and isinstance(cur.get('worker_attaches'), dict):
                merged = dict(cur['worker_attaches'])
                merged.update(cp.get('worker_attaches') or {})
                cp['worker_attaches'] = merged
        cp.setdefault('worker_attaches', {})
        teams.update_team_state(root_sid, inflight_checkpoint=cp)


def _record_inflight_worker_attach(root_sid, attach_key, attach_info, *, state_lock=None, cancel_event=None):
    """Attach a live worker session ID and baseline to the current inflight checkpoint."""
    if not root_sid or not attach_key or not isinstance(attach_info, dict) or not attach_info.get('worker_sid'):
        return
    lock = state_lock or _parallel_state_lock
    with lock:
        if cancel_event is not None and cancel_event.is_set():
            return
        cur = ((teams.get_team_session(root_sid) or {}).get('state') or {}).get('inflight_checkpoint')
        if not isinstance(cur, dict):
            return
        updated = dict(cur)
        attaches = dict(updated.get('worker_attaches') or {})
        attaches[attach_key] = dict(attach_info)
        updated['worker_attaches'] = attaches
        updated['updated_at'] = time.time()
        teams.update_team_state(root_sid, inflight_checkpoint=updated)


def _pop_resume_worker_attach(worker_attaches, role_id, *, slice_label=None, slot_id=None):
    """Consume a matching in-flight worker attach entry once during service-restart recovery."""
    if not isinstance(worker_attaches, dict) or not worker_attaches:
        return None
    for key in (
        _worker_attach_key(role_id, slice_label=slice_label, slot_id=slot_id),
        _worker_attach_key(role_id, slice_label=slice_label),
        _worker_attach_key(role_id),
    ):
        if key in worker_attaches:
            return worker_attaches.pop(key, None)
    return None


def _agy_detail_supports_send_model(detail):
    return bool((detail or {}).get('sidecar_send_model'))


class _AntigravitySendModelUnsupportedError(RuntimeError):
    pass


def checkpoint_sidecar_missing(root_sid, cp, detail):
    """Check command capability independently from Sidecar connection health."""
    if not (isinstance(cp, dict) and cp.get('requires_sidecar')):
        return False
    if _agy_detail_supports_send_model(detail):
        return False
    if cp.get('blocked_host') == 'antigravity' and ((detail or {}).get('direct') or (detail or {}).get('sidecar')):
        blocked_role = cp.get('blocked_role_id')
        if blocked_role:
            tinfo = teams.get_team_session(root_sid) or {}
            worker = (tinfo.get('workers') or {}).get(blocked_role)
            if not worker or worker.get('worker_session_id') != root_sid:
                return False
    return True


def _settle_team_board_session(board, sid, *, now, event, error=None, unread=None, stale_only=False,
                               preserve_business_activity=False, business_snapshot=None):
    """Release the board's activity flags after the team state has been persisted."""
    fields = {
        'status': 'completed',
        'status_pending': False,
        'needs_input': False,
        'desktop_awaiting_question': None,
        'updated_at': now,
        'completed_at': now,
        'last_event': event,
        'last_error': error,
    }
    if not preserve_business_activity:
        fields['last_activity_at'] = now
    if unread is not None and not preserve_business_activity:
        fields['app_unread'] = unread
    if business_snapshot is not None:
        fields.update(business_snapshot)
    with board.lock:
        task = board.sessions.get(sid)
        changed = bool(task and (not stale_only or task.get('status') == 'running' or task.get('status_pending')))
        if changed:
            started = task.pop('turn_started_at', None)
            if (not preserve_business_activity or business_snapshot is not None) and isinstance(started, (int, float)):
                task['last_turn_duration_ms'] = max(0, round((now - started) * 1000))
            task.pop('current_turn_tokens', None)
            task.pop('current_turn_usage', None)
            task.pop('worker_status', None)
            task.pop('_active_background_turn_kind', None)
            task.update(fields)
        reconcile = getattr(board, 'reconcile_created_team_thread', None)
        if reconcile is not None:
            try:
                changed = reconcile(sid, fields, stale_only=stale_only) or changed
            except Exception:
                _LOG.exception('Failed to settle persisted created thread for %s', sid)
    return changed


def _fail_interrupted_team_session(board, sid, reason, *, expected_checkpoint=None, expired=False):
    """Fail the interrupted turn if it has not been stopped, replaced or resumed."""
    with board.lock:
        if is_team_run_active(sid):
            return False
        state = (teams.get_team_session(sid) or {}).get('state') or {}
        if expected_checkpoint is None:
            if state.get('status') != 'running':
                return False
        else:
            current = state.get('checkpoint') or {}
            if (state.get('status') != 'paused_checkpoint' or not isinstance(current, dict)
                    or current.get('kind') != 'service_restart'
                    or current.get('checkpoint_id') != expected_checkpoint.get('checkpoint_id')):
                return False
            if expired and _is_auto_resumable(state, time.time()):
                now = time.time()
                ready_deadline = min(float(current['auto_resume_until']),
                                     float(current.get('paused_at') or now) + RESTART_CONTROL_PLANE_READY_TIMEOUT)
                if not expected_checkpoint.get('control_plane_blocked') or now < ready_deadline:
                    return False
        request_id = (expected_checkpoint or {}).get('workflow_turn_id') or state.get('turn_id')
        internal_conflict = state.get('active_internal_worktree_task') == 'resolve_conflict'
        teams.update_team_state(
            sid, status='failed', last_turn_outcome='failed', last_error=reason,
            checkpoint=None, inflight_checkpoint=None, turn_read_only=False, turn_id=None,
            active_internal_worktree_task=None,
            workflow_actor_sid=None, active_role_id=None, active_role_name=None, active_role_host=None,
            active_role_can_delegate=False, active_role_is_coordinator=False, active_task_brief=None,
            active_worker_sid=None, active_worker_baseline=0, active_roles=[], active_harness=None,
            phase_label=None, active_probe=None, hold_coordinator_draft=False,
            final_gate_state=None if (state.get('final_gate_state') or {}).get('status') == 'running'
            else state.get('final_gate_state'),
        )
        now = time.time()
        _settle_team_board_session(board, sid, now=now, event='team_restart_failed', error=reason,
                                   preserve_business_activity=internal_conflict)
        followup = board.followups.get(sid) or {}
        if followup.get('team_turn') and followup.get('status') in {
            'starting', 'running', 'waiting_relay', 'waiting_session', 'needs_approval',
        }:
            followup.update(status='failed', error=reason, updated_at=now)
    if request_id and request_id.startswith('workflow_'):
        followup_outbox.sync_from_followup(sid, request_id, status='failed', error=reason)
    return True


class _NoControlPlaneRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _probe_local_control_plane_ready(board, *, timeout=1.5) -> bool:
    """Confirm local HTTP acceptance without proxies or redirected token requests."""
    serving = getattr(board, '_http_serving', None)
    if isinstance(serving, _ThreadEvent) and not serving.is_set():
        return False
    if not isinstance(board, HTTPServer):
        return True
    headers = {}
    token = getattr(board, 'token', None)
    if token:
        headers['X-Board-Token'] = token
    request = Request(f'http://127.0.0.1:{board.server_port}/internal/team/control/tools', headers=headers)
    opener = build_opener(ProxyHandler({}), _NoControlPlaneRedirect())
    try:
        with opener.open(request, timeout=timeout) as response:
            return 200 <= response.status < 300 or 400 <= response.status < 500
    except HTTPError as exc:
        try:
            return 200 <= exc.code < 300 or 400 <= exc.code < 500
        finally:
            exc.close()
    except (URLError, OSError, TimeoutError):
        return False


def _expire_service_restart(board, sid, checkpoint):
    if checkpoint.get('control_plane_blocked'):
        detail = '本地编排控制面未能就绪'
    elif checkpoint.get('workspace_blocked'):
        detail = '工作目录仍不可访问'
    elif checkpoint.get('required_hosts'):
        detail = '所需宿主通道未能就绪'
    else:
        detail = '执行器未能启动续跑'
    return _fail_interrupted_team_session(
        board, sid, f'Tower 重启自动恢复超过时效窗口，{detail}。请点击「重试」继续。',
        expected_checkpoint=checkpoint, expired=True,
    )


def _publish_team_settlement(board):
    try:
        persist_observed(board)
    except Exception:
        _LOG.exception('Failed to persist observed sessions after settling a team turn')
    board.bump_event_seq()
    from tatai.core.dispatch import wake_worktree_waiters
    wake_worktree_waiters(board)


def _poll_native_resume(board, candidates, previously_ready):
    ready_this_poll = set()
    health = {}
    now = time.time()
    for sid, cp in candidates.items():
        if cp.get('recovery_mode') == 'manual' or cp.get('company_recovery_mode') == 'manual':
            continue
        if is_team_run_active(sid):
            continue
        kind = cp.get('kind')
        if kind == 'service_restart':
            control_plane_ready = _probe_local_control_plane_ready(board)
            if not _is_auto_resumable({'status': 'paused_checkpoint', 'checkpoint': cp}, now):
                if _expire_service_restart(board, sid, cp if control_plane_ready else dict(cp, control_plane_blocked=True)):
                    _publish_team_settlement(board)
                continue
            if not control_plane_ready:
                ready_deadline = min(float(cp['auto_resume_until']),
                                     float(cp.get('paused_at') or now) + RESTART_CONTROL_PLANE_READY_TIMEOUT)
                if now >= ready_deadline:
                    if _expire_service_restart(board, sid, dict(cp, control_plane_blocked=True)):
                        _publish_team_settlement(board)
                else:
                    hint = 'Tower 服务已重启，正在等待本地编排控制面就绪后自动续跑…'
                    if not cp.get('control_plane_blocked') or cp.get('reason') != hint:
                        with board.lock:
                            state = (teams.get_team_session(sid) or {}).get('state') or {}
                            if (state.get('status') == 'paused_checkpoint' and state.get('checkpoint') == cp
                                    and not is_team_run_active(sid)):
                                teams.update_team_state(sid, checkpoint=dict(
                                    cp, paused_at=cp.get('paused_at') or now,
                                    control_plane_blocked=True, reason=hint))
                                board.bump_event_seq()
                continue
            resume_at = cp.get('auto_resume_at')
            if isinstance(resume_at, (int, float)) and math.isfinite(resume_at) and now < resume_at:
                continue
            from tatai.core import worktree_integrator

            root, batch = worktree_integrator.active_deploy_batch_for_session(board, sid)
            if batch is not None:
                receipt = worktree_integrator._local_install_receipt_for_batch(board, root, batch) or {}
                if worktree_integrator._install_receipt_pid_alive(receipt):
                    continue
            req_hosts = [h for h in (cp.get('required_hosts') or []) if h in NATIVE_HARNESS_HOSTS]
            hosts_ready = True
            for host in req_hosts:
                if host not in health:
                    try:
                        health[host] = check_native_harness_ready(board, host)
                    except Exception:
                        _LOG.exception('Unable to check restart recovery channel for %s', host)
                        health[host] = False, 'disconnected', {}
                ready, _, detail = health[host]
                if not ready or checkpoint_sidecar_missing(sid, cp, detail):
                    hosts_ready = False
                    break
            if not hosts_ready:
                continue
            with board.lock:
                resume_cwd = (board.sessions.get(sid) or {}).get('cwd') or ''
            accessible, access_reason = probe_workspace_access(resume_cwd)
            if not accessible and access_reason == 'blocked':
                # Do not start a turn that would hang on the workspace; say why and keep waiting.
                hint = workspace_access_hint(resume_cwd)
                if cp.get('reason') != hint:
                    with board.lock:
                        state = (teams.get_team_session(sid) or {}).get('state') or {}
                        if (state.get('status') == 'paused_checkpoint' and state.get('checkpoint') == cp
                                and not is_team_run_active(sid)):
                            teams.update_team_state(sid, checkpoint=dict(cp, reason=hint, workspace_blocked=True))
                            board.bump_event_seq()
                continue
            key = sid, cp['checkpoint_id'], cp['auto_resume_until']
            if req_hosts and key not in previously_ready:
                ready_this_poll.add(key)
                continue
            try:
                start_team_turn(
                    board, sid, resume_checkpoint=True, expected_checkpoint_id=cp['checkpoint_id'],
                    auto_resume_until=cp['auto_resume_until'],
                )
            except TeamBusyError:
                pass
            except Exception as exc:
                _LOG.exception('Failed to auto-resume service_restart checkpoint for %s', sid)
                reason = f'Tower 重启后无法启动自动恢复执行器：{str(exc)[:300] or type(exc).__name__}。请点击「重试」继续。'
                if _fail_interrupted_team_session(board, sid, reason, expected_checkpoint=cp):
                    _publish_team_settlement(board)
            continue
        if now > cp['auto_resume_until']:
            continue
        company_pause = kind == 'company_channel'
        if company_pause:
            try:
                company_ready = _company_pause_ready(sid, cp, now, board=board)
            except (BridgeError, OSError, ValueError):
                company_ready = False
            if not company_ready:
                continue
        else:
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
                auto_resume_until=cp['auto_resume_until'], harness_override=None if company_pause else 'app',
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
                            cp = state.get('checkpoint') or {}
                            if (_is_auto_resumable(state, now) or
                                    (state.get('status') == 'paused_checkpoint' and isinstance(cp, dict)
                                     and cp.get('kind') == 'service_restart')):
                                candidates[sid] = cp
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
            failed_ids = tuple(pending_ids)
            pending_ids.clear()
        else:
            return
    changed = False
    for sid in failed_ids:
        cp = ((teams.get_team_session(sid) or {}).get('state') or {}).get('checkpoint') or {}
        if isinstance(cp, dict) and cp.get('kind') == 'service_restart':
            reason = 'Tower 重启后无法启动自动恢复监听器。请点击「重试」继续。'
            changed = _fail_interrupted_team_session(board, sid, reason, expected_checkpoint=cp) or changed
    if changed:
        _publish_team_settlement(board)


def _inflight_freshness_ts(root_sid, info, st, inflight):
    """Return the latest activity timestamp for an interrupted in-flight team turn."""
    last_ts = _timestamp_epoch(inflight.get('updated_at')) or _timestamp_epoch((info or {}).get('updated_at')) or 0.0
    if st.get('active_probe'):
        last_ts = max(last_ts, _timestamp_epoch((info or {}).get('updated_at')))
    attached_worker_sids = set()
    active_wsid = st.get('active_worker_sid')
    if isinstance(active_wsid, str) and active_wsid:
        attached_worker_sids.add(active_wsid)
    for attach in (inflight.get('worker_attaches') or {}).values():
        if isinstance(attach, dict) and isinstance(attach.get('worker_sid'), str) and attach['worker_sid']:
            attached_worker_sids.add(attach['worker_sid'])
    if attached_worker_sids:
        for worker in ((info or {}).get('workers') or {}).values():
            if isinstance(worker, dict) and worker.get('worker_session_id') in attached_worker_sids:
                last_ts = max(last_ts, _timestamp_epoch(worker.get('updated_at')))
    turn_start_seq = int(st.get('turn_start_seq') or 0)
    try:
        entries = teams.list_ledger_entries(root_sid, after_seq=turn_start_seq)
    except Exception:
        entries = []
    for entry in entries:
        if isinstance(entry, dict) and entry.get('entry_kind') == 'user_confirmation':
            last_ts = max(last_ts, _timestamp_epoch(entry.get('created_at')))
    return last_ts


def _is_resumable_inflight_checkpoint(inflight):
    return isinstance(inflight, dict) and bool(
        inflight.get('dynamic_resume_role_id') or
        isinstance(inflight.get('pending_stage_plan'), list) and inflight['pending_stage_plan'])


def _inspect_restart_external_progress(board, st, recovery_cp, roles_by_id, cwd=''):
    """Probe real worker evidence without issuing any external operation."""
    workers = {}
    active = [r for r in st.get('active_roles') or [] if isinstance(r, dict)]
    has_handle = bool(recovery_cp.get('external_handle') or any(r.get('external_handle') for r in active))

    def add_worker(item, role_id=None):
        if not isinstance(item, dict):
            return
        sid = item.get('worker_sid')
        if not isinstance(sid, str) or not sid or sid in workers:
            return
        rid = item.get('role_id') or role_id or st.get('active_role_id') or recovery_cp.get('dynamic_resume_role_id')
        role = dict(roles_by_id.get(rid) or {})
        if item.get('harness'):
            role['harness'] = item['harness']
        baseline = item.get('baseline_count', item.get('worker_baseline', 0))
        workers[sid] = (baseline, role, role.get('name') or rid or '子会话')

    attaches = recovery_cp.get('worker_attaches')
    if isinstance(attaches, dict):
        for key, item in attaches.items():
            # Parallel attach keys may carry a slot suffix; the explicit role wins.
            rid = key if key in roles_by_id else next(
                (r.get('role_id') for r in active if r.get('worker_sid') == (item or {}).get('worker_sid')), None
            ) if isinstance(item, dict) else None
            add_worker(item, rid)
    for item in active:
        add_worker(item)
    add_worker({'worker_sid': st.get('active_worker_sid'),
                'worker_baseline': st.get('worker_baseline', 0), 'harness': st.get('active_harness')})
    unresolved, completed = [], []
    completed_workers = 0
    if has_handle:
        unresolved.append('存在外部任务句柄，需先核验外部真实状态')
    for sid, (baseline, role, label) in workers.items():
        try:
            reply = _extract_latest_assistant_reply(board, sid, baseline, flush_wait=0.0, final_only=True)
        except Exception:
            reply = ''
        if reply:
            completed_workers += 1
            completed.append(f'{label}：已产出终稿，续跑时接回已有结果')
            continue
        try:
            transcript = read_raw_host_transcript(board, sid)
            if not isinstance(transcript, dict) or 'messages' not in transcript:
                raise ValueError('missing messages')
            progress = _classify_company_fallback_progress(board, sid, baseline, role, cwd)
        except Exception:
            unresolved.append(f'{label}：未能读取到中断前的底层工具明细，无法排除已有外部写入')
            continue
        if progress.get('state') == 'ambiguous_external_write':
            reasons = progress.get('ambiguous_reasons') or [progress.get('ambiguous_detail') or
                '未能读取到中断前的底层工具明细，无法排除已有外部写入']
            unresolved.extend(f'{label}：{reason}' for reason in reasons)
        else:
            completed.extend(f'{label}：{action}' for action in progress.get('actions') or [])
    if workers and completed_workers == len(workers):
        status, detail = 'completed', '全部中断子会话已产出终稿，正在接回已有结果'
    elif not workers:
        if has_handle:
            status, detail = 'ambiguous', '存在外部任务句柄，需先核验外部真实状态'
        elif _is_resumable_inflight_checkpoint(recovery_cp):
            status, detail = 'not_started', '中断前尚未启动子会话，未触发外部写操作'
        else:
            status, detail = 'ambiguous', '缺少可核验的断点执行记录'
            unresolved.append(detail)
    elif not unresolved:
        status, detail = 'not_started', '中断前仅有可核验的本地或只读动作，未触发外部写操作'
    else:
        status, detail = 'ambiguous', '；'.join(unresolved[:8])

    def safe_items(items):
        return list(dict.fromkeys(' '.join(compliance_sanitizer.redact_compliance_refs(item).split())
                                 for item in items if item))[:8]
    return {'status': status, 'unresolved_actions': safe_items(unresolved),
            'completed_actions': safe_items(completed),
            'detail': ' '.join(compliance_sanitizer.redact_compliance_refs(detail).split())}


def _build_external_restart_verify_context(external_verify):
    if not isinstance(external_verify, dict) or external_verify.get('status') != 'ambiguous':
        return ''
    actions = external_verify.get('unresolved_actions') or [
        '未能读取到中断前的底层工具明细，无法排除已有外部写入']
    actions = list(dict.fromkeys(compliance_sanitizer.redact_compliance_refs(a) for a in actions if a))[:8]
    return '\n'.join([
        '【Tower 重启自动续跑 · 外部操作先核验再动作】',
        '服务重启打断了执行；中断现场清单：',
        *(f'- {a}' for a in actions),
        '1. 严禁盲目重做外部写操作，先以只读方式核查外部真实状态（对象存储/远端服务/发布单/目标配置/幂等键回执）。',
        '2. 已落地且核验通过的直接复用跳过，未完成或半成品再补齐。',
        '3. 若外部状态无法查证或涉及不可逆/不可幂等高危操作，立刻停止写入并向用户汇报现状待确认。',
    ])


def _build_service_restart_context(board, root_session_id, cp):
    from tatai.core import worktree_integrator
    root, batch = worktree_integrator.active_deploy_batch_for_session(board, root_session_id)
    context = (worktree_integrator.build_deploy_restart_resume_context(board, root, batch) if batch else
        '【Tower 重启自动续跑】本轮此前因 Tower 服务重启中断，请先只读核对当前工作区或外部平台/页面已有进展，'
        '避免重复已完成改动或重复提交，核实后再继续完成未竟步骤。')
    verify = _build_external_restart_verify_context(cp.get('external_recovery_verify'))
    context = '\n\n'.join(part for part in (context, verify) if part)
    return '\n\n' + compliance_sanitizer.redact_compliance_refs(context) if context else ''


def reconcile_interrupted_team_sessions(board):
    """On service startup, schedule auto-resume for live checkpoints or mark stale `running` team sessions failed."""
    reconciled = 0
    board_changed = False
    watch_pauses = []
    now = time.time()
    err_msg = 'Tower 服务重启导致上一轮多模型协同中断，请点击「重试」继续。'
    for root_sid in teams.list_team_session_ids():
        if is_team_run_active(root_sid):
            continue
        info = teams.get_team_session(root_sid)
        cfg = (info or {}).get('config') or {}
        st = (info or {}).get('state') or {}
        if st.get('aiden_degraded_channels') or st.get('aiden_degraded_models'):
            recovered = _reconcile_session_aiden_recovery_for_new_turn(root_sid)
            if recovered['unlocked_channels'] or recovered['unlocked_models']:
                board_changed = True
                st = (teams.get_team_session(root_sid) or {}).get('state') or st
        async_rev = st.get('async_review_state')
        if isinstance(async_rev, dict) and async_rev.get('status') in {'running', 'queued', 'pending'}:
            from tatai.core import async_code_review
            if not async_code_review.is_async_review_active(root_sid):
                async_code_review.cancel_async_review(root_sid, reason='service_restart')
                st = (teams.get_team_session(root_sid) or {}).get('state') or st
        if st.get('manual_stop_active') and st.get('status') != 'stopped' and (
            st.get('last_turn_outcome') == 'stopped' or st.get('status') in {'running', 'paused_checkpoint'}
        ):
            # A late worker update can change the live status after the user has stopped the turn.
            st = teams.update_team_state(root_sid, status='stopped') or st
        inflight = st.get('inflight_checkpoint')
        auto_enabled = cfg.get('auto_resume_on_restart', True) is not False
        failure_reason = err_msg
        can_auto_resume = False
        recent_attempts = []
        if st.get('status') == 'running':
            if not auto_enabled:
                failure_reason = 'Tower 服务重启导致上一轮多模型协同中断（已关闭重启自动恢复），请点击「重试」继续。'
            elif not _is_resumable_inflight_checkpoint(inflight):
                failure_reason = 'Tower 服务重启打断任务，缺少可续跑断点，请手动核验后继续。'
            else:
                last_ts = _inflight_freshness_ts(root_sid, info, st, inflight)
                raw_attempts = st.get('restart_recovery_attempts') or []
                recent_attempts = [
                    float(t) for t in raw_attempts
                    if isinstance(t, (int, float)) and math.isfinite(t) and now - float(t) <= RESTART_RECOVERY_WINDOW
                ]
                if last_ts > 0 and (now - last_ts) > RESTART_AUTO_RESUME_MAX_AGE:
                    failure_reason = 'Tower 服务重启时任务已超过自动恢复时效窗口，请点击「重试」继续。'
                elif len(recent_attempts) >= RESTART_AUTO_RESUME_MAX_RETRIES:
                    failure_reason = (
                        f'Tower 短时间内连续重启已触发防循环保护（已自动恢复 {RESTART_AUTO_RESUME_MAX_RETRIES} 次），'
                        '请检查后手动点击「重试」继续。'
                    )
                else:
                    can_auto_resume = True

        ext_progress = None
        recovery_cp = st.get('inflight_checkpoint') or st.get('checkpoint') or {}
        if (isinstance(recovery_cp, dict) and not (st.get('status') == 'paused_checkpoint'
                and (st.get('checkpoint') or {}).get('kind') in {'service_restart', 'recovery_human_verify'})
                and st.get('status') in {'running', 'paused_checkpoint'}):
            recovery_roles = {r['id']: r for r in teams.active_roles(cfg)}
            rid = recovery_cp.get('dynamic_resume_role_id') or recovery_cp.get('next_role_id') or st.get('active_role_id')
            recovery_role = recovery_roles.get(rid) or {}
            active_recovery_roles = [{**(recovery_roles.get(r.get('role_id')) or {}), **r}
                                     for r in st.get('active_roles') or []]
            recovery_cp = dict(recovery_cp, active_roles=active_recovery_roles)
            if runtime_bridge.needs_external_recovery(root_sid, recovery_cp, recovery_role):
                ext_progress = _inspect_restart_external_progress(
                    board, st, recovery_cp, recovery_roles,
                    cwd=(getattr(board, 'sessions', {}).get(root_sid) or {}).get('cwd') or '')
                probe_fn = lambda _n: ({'completed': 'completed', 'not_started': 'not_started'}.get(
                    ext_progress['status'], 'unknown') if _is_resumable_inflight_checkpoint(recovery_cp) else 'unknown')
                evaluate = runtime_bridge.evaluate_restart_recovery
                recovery = evaluate(root_sid, recovery_cp, recovery_role,
                                    **({'probe_fn': probe_fn} if _accepts_kwarg(evaluate, 'probe_fn') else {}))
                if can_auto_resume and not recovery['safe_to_resume']:
                    runtime_bridge.clear_human_recovery_pause(root_sid)
                if not can_auto_resume and not recovery['safe_to_resume']:
                    reason = compliance_sanitizer.redact_compliance_refs(
                        f'服务重启打断任务；{failure_reason if st.get("status") == "running" else "当前为人工暂停，不能自动恢复"}'
                        f' 外部操作结果不明；{ext_progress["detail"]}')
                    resume_role = recovery_role or recovery_roles.get(teams.coordinator_role_id(cfg)) or {}
                    cp = dict(recovery_cp, kind='recovery_human_verify', reason=reason, external_recovery_verify=ext_progress,
                              checkpoint_id=uuid.uuid4().hex[:12], paused_at=now,
                              next_role_id=resume_role.get('id'), next_role_name=resume_role.get('name'),
                              next_role_mention=resume_role.get('mention'))
                    cp.pop('auto_resume_at', None)
                    cp.pop('auto_resume_until', None)
                    teams.update_team_state(root_sid, status='paused_checkpoint', checkpoint=cp,
                                            inflight_checkpoint=None, turn_id=None, phase_label='待核验外部回执',
                                            active_role_id=None, active_role_name=None, active_role_host=None,
                                            active_worker_sid=None, active_roles=[], active_harness=None)
                    teams.append_ledger_entry(root_sid, 'checkpoint', reason,
                                              role_id=resume_role['id'] if resume_role else None, meta=cp)
                    board_changed |= _settle_team_board_session(board, root_sid, now=now,
                        event='team_turn_paused', stale_only=True)
                    reconciled += 1
                    continue
        # Preserve unresolved external receipts until the recovery gate has inspected them.
        cancel_stale = getattr(runtime_bridge, 'cancel_stale_runs', None)
        if callable(cancel_stale) and recovery_cp.get('kind') != 'recovery_human_verify':
            cancel_stale(root_sid, reason='service_restart')
        internal_conflict = st.get('active_internal_worktree_task') == 'resolve_conflict'
        if st.get('status') == 'paused_checkpoint' and isinstance(st.get('checkpoint'), dict):
            cp = st['checkpoint']
            if cp.get('kind') == 'service_restart' and not _is_auto_resumable(st, now):
                reconciled += _expire_service_restart(board, root_sid, cp)
                continue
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
            if _is_auto_resumable(st, now):
                watch_pauses.append(root_sid)
            if st.get('turn_read_only') != read_only:
                teams.update_team_state(root_sid, turn_read_only=read_only)
            if internal_conflict and cp.get('kind') != 'service_restart':
                teams.update_team_state(root_sid, active_internal_worktree_task=None)
            board_changed |= _settle_team_board_session(
                board, root_sid, now=now, event='team_turn_paused', stale_only=True,
                preserve_business_activity=internal_conflict,
            )
            continue
        turn_id = st.get('turn_id')
        if st.get('status') != 'running':
            if st.get('status') == 'stopped' and turn_id and turn_id.startswith('workflow_'):
                followup_outbox.sync_from_followup(root_sid, turn_id, status='canceled')
            if (internal_conflict or st.get('turn_read_only') or turn_id or st.get('checkpoint')
                    or st.get('workflow_actor_sid') or st.get('inflight_checkpoint') or st.get('active_probe')):
                fields = {}
                cp = st.get('checkpoint')
                if st.get('active_probe') or isinstance(cp, dict) and cp.get('kind') == 'service_restart':
                    fields['phase_label'] = None
                teams.update_team_state(
                    root_sid, turn_read_only=False, turn_id=None, checkpoint=None,
                    workflow_actor_sid=None, inflight_checkpoint=None, active_internal_worktree_task=None,
                    active_probe=None,
                    **fields,
                )
            if st.get('status') in {'stopped', 'failed', 'completed'} or (
                st.get('status') == 'idle' and (st.get('virtual_root') or st.get('last_turn_outcome'))
            ):
                event = 'board_stopped' if st.get('status') == 'stopped' else 'team_turn_done'
                board_changed |= _settle_team_board_session(
                    board, root_sid, now=now, event=event, error=st.get('last_error'), stale_only=True,
                    preserve_business_activity=internal_conflict,
                )
            continue

        if can_auto_resume:
            attempt_no = len(recent_attempts) + 1
            req_hosts = _required_native_hosts_for_checkpoint(cfg, inflight, root_req_id=turn_id, root_sid=root_sid)
            roles_by_id = {r['id']: r for r in teams.active_roles(cfg)}
            resume_rid = inflight.get('dynamic_resume_role_id')
            if not resume_rid and isinstance(inflight.get('pending_stage_plan'), list):
                s_idx = int(inflight.get('next_stage_index') or 0)
                s_plan = inflight['pending_stage_plan']
                if 0 <= s_idx < len(s_plan) and isinstance(s_plan[s_idx], dict):
                    resume_rid = s_plan[s_idx].get('role_id')
            resume_role = roles_by_id.get(resume_rid) if resume_rid else None
            cp = dict(inflight)
            if inflight.get('kind') in {'hop_limit_guard', 'convergence_guard'}:
                cp['resume_guard_kind'] = inflight['kind']
            cp.update({
                'checkpoint_id': uuid.uuid4().hex[:12],
                'kind': 'service_restart',
                **({'company_only': True} if teams.is_company_only_team(cfg) else {}),
                'paused_at': now,
                'auto_resume_at': now + RESTART_AUTO_RESUME_DELAY,
                'auto_resume_until': now + NATIVE_AUTO_RESUME_WINDOW,
                'required_hosts': req_hosts,
                'restart_attempt': attempt_no,
                'restart_max_attempts': RESTART_AUTO_RESUME_MAX_RETRIES,
                'turn_read_only': bool(st.get('turn_read_only')),
                'reason': (
                    f'Tower 服务已重启，正在等待宿主通道就绪并自动从断点续跑'
                    f'（第 {attempt_no}/{RESTART_AUTO_RESUME_MAX_RETRIES} 次自动恢复）…'
                ),
            })
            if ext_progress:
                cp['external_recovery_verify'] = ext_progress
                progress_reason = {
                    'completed': '中断前已产出结果，正在接回已有结果，不重复派单',
                    'not_started': '中断前未触发外部写操作，正在自动从断点续跑',
                    'ambiguous': '中断前存在可能已发出的外部操作，正在自动唤醒原角色先只读核验外部状态后再继续',
                }[ext_progress['status']]
                cp['reason'] = f'Tower 服务重启打断任务；{progress_reason}（第 {attempt_no}/{RESTART_AUTO_RESUME_MAX_RETRIES} 次自动恢复）。'
            if resume_role:
                cp.setdefault('next_role_id', resume_role['id'])
                cp.setdefault('next_role_name', resume_role['name'])
                cp.setdefault('next_role_mention', resume_role['mention'])
            if turn_id and turn_id.startswith('workflow_'):
                cp['workflow_turn_id'] = turn_id
                cp['workflow_actor_sid'] = st.get('workflow_actor_sid')
            if internal_conflict:
                cp['active_internal_worktree_task'] = 'resolve_conflict'
                cp['worktree_conflict_request_id'] = turn_id
            existing_entries = teams.list_ledger_entries(root_sid) or []
            last_entry = existing_entries[-1] if existing_entries else None
            last_meta = (last_entry or {}).get('meta') or {}
            if not (
                isinstance(last_entry, dict)
                and last_entry.get('entry_kind') == 'checkpoint'
                and last_meta.get('kind') == 'service_restart'
                and last_meta.get('restart_attempt') == attempt_no
            ):
                teams.append_ledger_entry(
                    root_sid,
                    'checkpoint',
                    cp['reason'],
                    role_id=resume_role['id'] if resume_role else None,
                    meta=cp,
                )
            teams.update_team_state(
                root_sid,
                status='paused_checkpoint',
                checkpoint=cp,
                inflight_checkpoint=None,
                restart_recovery_attempts=recent_attempts + [now],
                turn_read_only=bool(st.get('turn_read_only')),
                turn_id=None,
                workflow_actor_sid=st.get('workflow_actor_sid') if (turn_id and turn_id.startswith('workflow_')) else None,
                active_role_id=None,
                active_role_name=None,
                active_role_host=None,
                active_worker_sid=None,
                active_roles=[],
                active_harness=None,
                phase_label='重启恢复中',
                active_probe=None,
                hold_coordinator_draft=False,
                final_gate_state=None if (st.get('final_gate_state') or {}).get('status') == 'running' else st.get('final_gate_state'),
                last_error=None,
            )
            _settle_team_board_session(board, root_sid, now=now, event='team_turn_paused',
                                       preserve_business_activity=internal_conflict)
            watch_pauses.append(root_sid)
            reconciled += 1
            continue

        reconciled += _fail_interrupted_team_session(board, root_sid, failure_reason)
    if reconciled or board_changed:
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
                with board.lock:
                    cur_task = dict((getattr(board, 'sessions', None) or {}).get(sid) or {})
                    cur_fstate = dict((getattr(board, 'followups', None) or {}).get(sid) or {})
                worker_active = (
                    cur_task.get('status') in {'running', 'launching'}
                    or cur_task.get('status_pending')
                    or cur_fstate.get('status') in {'starting', 'running', 'waiting_relay'}
                )
                if not worker_active:
                    try:
                        schedule_hide_background_conversation(native_id, force=False)
                    except Exception:
                        pass
    if changed:
        try:
            persist_observed(board)
        except Exception:
            pass
    return changed


_NON_GIT_SKIP_DIRS = frozenset({
    '.git', 'node_modules', '.venv', 'venv', '__pycache__', '.pytest_cache',
    '.mypy_cache', '.ruff_cache', 'dist', 'build', '.gradle', '.idea',
    '.ui-audit', 'Pods', 'DerivedData', 'target', '.next', 'artifacts',
    'logs', 'tmp', 'cache', 'doc-fetch-resources',
})

_TOWER_STATE_FILES = frozenset({
    'antigravity-integration.json', 'antigravity-launches.json', 'antigravity-plan-usage.json',
    'antigravity-prefs.json', 'archived-sessions.json', 'board-observed.json',
    'claude-plan-usage.json', 'claude-prefs.json', 'cli-continuations.json',
    'confirmation-pending.json', 'confirmation-settings.json', 'created-threads.json',
    'feishu-config.json', 'feishu-state.json', 'followup-outbox.json', 'followup-requests.json',
    'observed-sessions.json', 'pinned-sessions.json', 'read-markers.json', 'runtime-location.json',
    'service-disabled.json', 'session-state.json', 'team-catalog.json', 'trae-development-scope.json',
    'ui-preferences.json',
})


def _is_tower_state_file(name):
    return name in _TOWER_STATE_FILES or name.endswith(('.lock', '.sqlite3')) or '.sqlite3-' in name


def _snapshot_non_git_workspace(
    cwd, *, scope_paths=None, max_depth=6, max_files=4000, time_budget=0.35, files_only=False,
):
    """Capture a bounded `{relpath: ('FS', mtime_ns, size)}` snapshot for non-Git workspaces."""
    if not cwd or not os.path.isdir(cwd):
        return {}
    deadline = time.monotonic() + time_budget
    snap = {}
    real_cwd = Path(os.path.realpath(cwd))
    data_dirs = {Path(os.path.realpath(path)) for path in (paths.DATA_DIR, teams._db_file().parent)}
    nested_data_dirs = {path for path in data_dirs if real_cwd in path.parents}
    norm_scopes = teams.normalize_delegate_scope(scope_paths) if scope_paths else []
    if norm_scopes:
        roots = []
        for rel in norm_scopes:
            full = os.path.join(cwd, rel)
            if final_gate.is_ephemeral_doc_fetch_artifact(rel) or (
                rel.rsplit('/', 1)[-1].lower() == 'doc-fetch-resources' and os.path.isdir(full)
            ):
                continue
            real_dir = Path(os.path.realpath(os.path.dirname(full)))
            if any(real_dir.is_relative_to(path) for path in nested_data_dirs):
                continue
            if os.path.isfile(full):
                if _is_tower_state_file(os.path.basename(full)) and any(
                    real_dir.is_relative_to(path) for path in data_dirs
                ):
                    continue
                try:
                    st = os.lstat(full)
                    snap[rel] = ('FS', st.st_mtime_ns, st.st_size)
                except OSError:
                    pass
            elif not files_only and os.path.isdir(full) and not os.path.islink(full):
                real_dir = Path(os.path.realpath(full))
                if not any(real_dir.is_relative_to(path) for path in nested_data_dirs):
                    roots.append((full, '' if rel == '.' else rel, 0))
        stack = roots
    else:
        stack = [(cwd, '', 0)]
    while stack:
        if time.monotonic() > deadline:
            return {}
        cur_dir, rel_prefix, depth = stack.pop()
        real_dir = Path(os.path.realpath(cur_dir))
        inside_data_dir = any(real_dir.is_relative_to(path) for path in data_dirs)
        try:
            with os.scandir(cur_dir) as entries:
                for entry in entries:
                    if time.monotonic() > deadline:
                        return {}
                    name = entry.name
                    rel = f'{rel_prefix}/{name}' if rel_prefix else name
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            if (
                                name in _NON_GIT_SKIP_DIRS
                                or name.lower() == 'doc-fetch-resources'
                                or (not norm_scopes and name.startswith('.'))
                            ):
                                continue
                            if depth + 1 > max_depth:
                                continue
                            if Path(os.path.realpath(entry.path)) in data_dirs:
                                continue
                            stack.append((entry.path, rel, depth + 1))
                        elif entry.is_file(follow_symlinks=False):
                            if final_gate.is_ephemeral_doc_fetch_artifact(rel) or (
                                inside_data_dir and _is_tower_state_file(name)
                            ):
                                continue
                            st = entry.stat(follow_symlinks=False)
                            snap[rel] = ('FS', st.st_mtime_ns, st.st_size)
                            if len(snap) > max_files:
                                return {}
                    except OSError:
                        continue
        except OSError:
            continue
    return snap


def _snapshot_workspace_files(cwd, *, scope_paths=None, external_scope=False):
    """Capture a fast `{relpath: (status_code, mtime_ns, size)}` map of modified/untracked files."""
    if not cwd or not os.path.isdir(cwd):
        return {}
    if external_scope and os.path.realpath(cwd) in {os.path.abspath(os.sep), os.path.realpath(os.path.expanduser('~'))}:
        return _snapshot_non_git_workspace(cwd, scope_paths=scope_paths, files_only=True) if scope_paths else {}
    if not os.path.exists(os.path.join(cwd, '.git')):
        return _snapshot_non_git_workspace(cwd, scope_paths=scope_paths)
    command = [
        'git', '--no-optional-locks', '--literal-pathspecs', '-C', cwd,
        '-c', 'core.quotepath=false', 'status', '--porcelain=v1', '-z', '-uall',
    ]
    if external_scope and scope_paths:
        command.extend(['--', *scope_paths])
    try:
        proc = subprocess.run(
            command,
            capture_output=True,
            timeout=2.5,
            check=False,
        )
        if proc.returncode != 0:
            return _snapshot_non_git_workspace(cwd, scope_paths=scope_paths)
    except (OSError, subprocess.SubprocessError):
        return _snapshot_non_git_workspace(cwd, scope_paths=scope_paths)
    snap = {}
    entries = iter(proc.stdout.split(b'\0'))
    for entry in entries:
        if len(entry) < 4:
            continue
        code = entry[:2].decode('ascii')
        rel = os.fsdecode(entry[3:])
        if code == '??' and final_gate.is_ephemeral_doc_fetch_artifact(rel):
            continue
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


def _tracked_doc_fetch_changes(changed, before, after):
    """Keep tracked-file provenance when the snapshot is later reduced to ledger paths."""
    for entry in changed:
        path = entry.removesuffix(_DELETION_SUFFIX)
        if final_gate.is_ephemeral_doc_fetch_artifact(path) and any(
            snapshot.get(path, ('??',))[0] not in {'??', 'FS'} for snapshot in (before, after)
        ):
            yield path


def _delivery_blocker_fields(kind, summary, items):
    return {'blocker_kind': kind, 'blocker_summary': summary or '', 'blocker_items': list(items or [])}


def _step_changed_files(result, *, scoped=False, cwd=None):
    """Defensively sanitize old ledger entries at every orchestration consumer."""
    return [path for path in _raw_step_changed_files(result, scoped=scoped, cwd=cwd)
            if not team_policy.is_ephemeral_temp_path(path)]


def _collect_external_changes(cwd, roots, before, trajectory, *, tracked_doc_fetch=None):
    changes = {}
    for root, scopes in roots.items():
        if team_policy.is_ephemeral_temp_path(root):
            continue
        after = _snapshot_workspace_files(root, scope_paths=scopes, external_scope=True)
        scoped = _filter_files_by_scope(_diff_workspace_snapshots(before[root], after), scopes, fallback=False)
        if tracked_doc_fetch is not None:
            tracked_doc_fetch.update(
                absolute_path for path in _tracked_doc_fetch_changes(scoped, before[root], after)
                if (absolute_path := _external_path(cwd, os.path.join(root, path)))
            )
        for entry in scoped:
            path = _external_path(cwd, os.path.join(root, entry.removesuffix(_DELETION_SUFFIX)))
            if path and not team_policy.is_ephemeral_temp_path(path):
                changes[path] = path + (_DELETION_SUFFIX if entry.endswith(_DELETION_SUFFIX) else '')
    for path in trajectory.get('external_edited_paths', ()):
        if not team_policy.is_ephemeral_temp_path(path):
            changes.setdefault(path, path)
    return list(changes.values())


_FULL_VERIFY_DEMAND_RE = re.compile(
    r'全量测试|全量回归|完整单测|完整回归|全部单测|跑完所有测试|打包|签名|发布|部署|make\s+test\b(?!-)',
    re.IGNORECASE,
)
_REVISION_BRIEF_RE = re.compile(
    r'返修|审查意见|复核修复|打回|\bre-?fix\b|\brevision\s+(?:fix|pass|round|required)\b',
    re.IGNORECASE,
)
_DOC_EXTENSIONS = ('.md', '.markdown', '.txt', '.rst', '.adoc')
_BASELINE_ATTRIBUTION_RE = re.compile(
    r'基线对照|旧版(?:复现|对比|对照)|存量(?:失败|报错|问题).*(?:复现|对照|已确认)|baseline.*(?:reproduc|same|pre-existing)',
    re.IGNORECASE,
)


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


def _measure_turn_change_scope(cwd, initial_workspace, workspace, changed_files, *, include_snapshot_diff=True):
    """Count all changed paths and report unknown line counts for cross-repo changes."""
    if not cwd or not os.path.isdir(cwd):
        return (None, None)
    initial_map = initial_workspace if isinstance(initial_workspace, dict) else {}
    current_map = workspace if isinstance(workspace, dict) else {}
    has_git = os.path.exists(os.path.join(cwd, '.git'))
    has_fs_snapshot = any(
        state and state[0] == 'FS'
        for mapping in (initial_map, current_map)
        for state in mapping.values()
    )
    turn_paths = set()
    external_paths = set()
    paths_to_measure = list(changed_files or ())
    if include_snapshot_diff:
        paths_to_measure.extend(_diff_workspace_snapshots(initial_map, current_map))
    for entry in paths_to_measure:
        clean = str(entry or '').removesuffix(_DELETION_SUFFIX).strip()
        if not clean:
            continue
        relative = os.path.normpath(clean)
        if not os.path.isabs(relative) and relative not in {'.', '..'} and not relative.startswith('../'):
            turn_paths.add(relative)
        elif external := _external_path(cwd, clean):
            external_paths.add(external)
        elif relative := _relative_path(cwd, clean):
            turn_paths.add(relative)
    file_count = len(turn_paths) + len(external_paths)
    if external_paths:
        return (file_count, None)
    if not has_git and not has_fs_snapshot:
        return (None, None)
    if not turn_paths:
        return (file_count, 0)

    if not has_git or has_fs_snapshot:
        return (file_count, None)
    tracked_paths = []
    untracked_paths = []
    for rel in sorted(turn_paths):
        cur_state = current_map.get(rel) or current_map.get(rel + '/')
        init_state = initial_map.get(rel) or initial_map.get(rel + '/')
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


def _clean_unique_paths(paths):
    seen = {}
    for entry in paths or ():
        clean = str(entry or '').removesuffix(_DELETION_SUFFIX).strip()
        if clean and clean not in seen:
            seen[clean] = None
    return list(seen)


def _split_repo_paths(cwd, clean_paths):
    rel_paths, external_paths = [], []
    seen_rel, seen_ext = set(), set()
    for clean in clean_paths:
        norm = os.path.normpath(clean)
        if not os.path.isabs(norm) and norm not in {'.', '..'} and not norm.startswith('../'):
            if norm not in seen_rel:
                seen_rel.add(norm)
                rel_paths.append(norm)
        elif rel := _relative_path(cwd, clean):
            if rel not in seen_rel:
                seen_rel.add(rel)
                rel_paths.append(rel)
        else:
            ext = _external_path(cwd, clean) or clean
            if ext not in seen_ext:
                seen_ext.add(ext)
                external_paths.append(ext)
    return rel_paths, external_paths


_READONLY_GIT_TIMEOUT = 3.0
_SNAPSHOT_MAX_DIRTY_FILES = 100
_SNAPSHOT_MAX_FILE_BYTES = 2 * 1024 * 1024
_SNAPSHOT_DELETED_MARKER = '__DELETED__'


def _accepts_kwarg(fn, kw_name) -> bool:
    target = getattr(fn, 'side_effect', None)
    if not callable(target):
        target = fn
    try:
        params = inspect.signature(target).parameters
    except (TypeError, ValueError):
        return False
    return kw_name in params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())


def _run_readonly_git(cwd, args, *, timeout=_READONLY_GIT_TIMEOUT):
    """Run a strictly read-only git command without touching `.git/index` or `.git/objects`."""
    if not cwd or not isinstance(cwd, str) or not os.path.isdir(cwd):
        return None
    env = dict(os.environ, GIT_OPTIONAL_LOCKS='0')
    try:
        return subprocess.run(
            ['git', '-c', 'core.quotepath=false', '-C', cwd, *args],
            capture_output=True, text=True, timeout=timeout, check=False, env=env,
        )
    except (OSError, subprocess.SubprocessError):
        return None


def _git_toplevel(cwd) -> str:
    proc = _run_readonly_git(cwd, ['rev-parse', '--show-toplevel'])
    if proc is None or proc.returncode != 0:
        return ''
    return (proc.stdout or '').strip()


def _git_head_sha(cwd) -> str:
    """Return `HEAD` commit SHA for a valid git workspace, or `''` on non-git/error."""
    proc = _run_readonly_git(cwd, ['rev-parse', 'HEAD'])
    if proc is None or proc.returncode != 0:
        return ''
    return (proc.stdout or '').strip()


def _git_tree_sha(cwd) -> str:
    """Return `HEAD^{tree}` SHA for a valid git workspace, or `''` on non-git/error."""
    proc = _run_readonly_git(cwd, ['rev-parse', 'HEAD^{tree}'])
    if proc is None or proc.returncode != 0:
        return ''
    return (proc.stdout or '').strip()


def _unquote_git_path(raw) -> str:
    text = str(raw or '').strip()
    if len(text) >= 2 and text.startswith('"') and text.endswith('"'):
        text = text[1:-1]
    return text


def _git_changed_files_between(cwd, base_ref, target_ref='HEAD') -> list[str]:
    """Return repo-relative files changed between `base_ref` and `target_ref`."""
    if not cwd or not base_ref or not isinstance(base_ref, str):
        return []
    current_head = _git_head_sha(cwd)
    if not current_head:
        return []
    if (target_ref == 'HEAD' and base_ref == current_head) or base_ref == target_ref:
        return []
    def paths(args):
        proc = _run_readonly_git(cwd, args)
        if proc is None or proc.returncode != 0:
            return []
        return [path for line in (proc.stdout or '').splitlines()
                if (path := _unquote_git_path(line)) and not team_policy.is_ephemeral_temp_path(path)]

    ancestor = _run_readonly_git(cwd, ['merge-base', '--is-ancestor', base_ref, target_ref])
    merges = (_run_readonly_git(cwd, ['rev-list', '--merges', '--first-parent', f'{base_ref}..{target_ref}'])
              if ancestor is not None and ancestor.returncode == 0 else None)
    if merges is None or merges.returncode != 0 or not (merges.stdout or '').strip():
        return list(dict.fromkeys(paths(['diff', '--name-only', f'{base_ref}..{target_ref}'])))
    history = _run_readonly_git(cwd, ['rev-list', '--parents', '--first-parent', f'{base_ref}..{target_ref}'])
    if history is None or history.returncode != 0:
        return []
    changed = []
    for line in (history.stdout or '').splitlines():
        commit, *parents = line.split()
        if len(parents) < 2:
            changed.extend(paths(['diff-tree', '--no-commit-id', '--name-only', '-r', '--root', commit]))
            continue
        changed.extend(paths(['diff-tree', '--cc', '--no-commit-id', '--name-only', '-r', commit]))
        for other in parents[1:]:
            mb = _run_readonly_git(cwd, ['merge-base', parents[0], other])
            if mb is None or mb.returncode != 0 or not (mb.stdout or '').strip():
                continue
            base = mb.stdout.strip()
            ours = paths(['diff', '--name-only', f'{base}..{parents[0]}'])
            theirs = set(paths(['diff', '--name-only', f'{base}..{other}']))
            changed.extend(path for path in ours if path in theirs)
    return list(dict.fromkeys(changed))


def _hash_file_sha256(full_path, *, max_bytes=_SNAPSHOT_MAX_FILE_BYTES):
    if os.path.isdir(full_path) or not os.path.isfile(full_path):
        return None
    try:
        if os.path.getsize(full_path) > max_bytes:
            return None
        digest = hashlib.sha256()
        with open(full_path, 'rb') as fh:
            while True:
                chunk = fh.read(65536)
                if not chunk:
                    break
                digest.update(chunk)
        return digest.hexdigest()
    except OSError:
        return None


def _capture_verified_repo_snapshot(cwd) -> dict | None:
    """Capture a strictly read-only byte-level snapshot of HEAD, tree, and dirty files."""
    head_sha = _git_head_sha(cwd)
    tree_sha = _git_tree_sha(cwd)
    if not head_sha or not tree_sha:
        return None
    proc = _run_readonly_git(cwd, ['status', '--porcelain', '--untracked-files=all'])
    if proc is None or proc.returncode != 0:
        return None
    raw_lines = [ln for ln in (proc.stdout or '').splitlines() if len(ln) >= 4]
    if len(raw_lines) > _SNAPSHOT_MAX_DIRTY_FILES:
        return None
    repo_root = _git_toplevel(cwd) or cwd
    dirty_hashes = {}
    for raw_line in raw_lines:
        xy = raw_line[:2]
        path_part = raw_line[3:]
        if ('R' in xy or 'C' in xy) and ' -> ' in path_part:
            old_part, new_part = path_part.split(' -> ', 1)
            if 'R' in xy:
                old_rel = _unquote_git_path(old_part)
                if old_rel and not old_rel.endswith('/'):
                    dirty_hashes[old_rel] = _SNAPSHOT_DELETED_MARKER
            path_part = new_part
        rel_path = _unquote_git_path(path_part)
        if not rel_path or rel_path.endswith('/'):
            return None
        full_path = os.path.join(repo_root, rel_path)
        if xy[1] == 'D' or (xy[0] == 'D' and not os.path.lexists(full_path)) or not os.path.lexists(full_path):
            dirty_hashes[rel_path] = _SNAPSHOT_DELETED_MARKER
            continue
        digest = _hash_file_sha256(full_path)
        if digest is None:
            return None
        dirty_hashes[rel_path] = digest
    return {
        'head_sha': head_sha,
        'tree_sha': tree_sha,
        'dirty_hashes': dirty_hashes,
    }


def _goal_tree_fingerprint(cwd, current_head):
    snapshot = _capture_verified_repo_snapshot(cwd) if current_head else None
    if snapshot is None:
        # A dirty checkout whose files cannot be hashed must not inherit the
        # committed tree's proof.
        if current_head:
            status = _run_readonly_git(cwd, ['status', '--porcelain', '--untracked-files=all'])
            if status is None or status.returncode or status.stdout:
                return ''
        return _git_tree_sha(cwd) or current_head or ''
    return _verified_snapshot_fingerprint(snapshot)


def _verified_snapshot_fingerprint(snapshot):
    tree_sha = snapshot['tree_sha']
    if snapshot['dirty_hashes']:
        dirty = json.dumps(snapshot['dirty_hashes'], sort_keys=True, separators=(',', ':'))
        return f'{tree_sha}:{hashlib.sha256(dirty.encode()).hexdigest()}'
    return tree_sha


_UNMET_GOAL_STATUSES = {'pending', 'stale', 'failed'}
_GOAL_CATCHUP_CHECKPOINT = 'goal_ledger_catchup_failed'
_GOAL_DRIFT_REMINDER = (
    '【目标自检】先核对目标账本里的未达标总目标，优先补齐缺口。\n'
    '长耗时批跑前，先用小样本做一次冒烟验证。'
)


def _observe_goal_progress(root_sid, ledger, before_passed):
    stars = teams.filter_active_turn_acceptance_items(ledger['items'])
    after_passed = sum(item['status'] == 'passed' for item in stars)
    if any(item['status'] in _UNMET_GOAL_STATUSES for item in stars):
        return goal_ledger.bump_north_star_progress(root_sid, progressed=after_passed > before_passed)
    return ledger['north_star_progress_turns']


def _repo_matches_verified_snapshot(cwd, snapshot) -> bool:
    """Verify byte-for-byte whether `cwd` matches a previously verified repo snapshot."""
    if not isinstance(snapshot, dict):
        return False
    snap_head = snapshot.get('head_sha')
    snap_tree = snapshot.get('tree_sha')
    snap_dirty = snapshot.get('dirty_hashes')
    if not (isinstance(snap_head, str) and snap_head and isinstance(snap_tree, str) and snap_tree):
        return False
    if not isinstance(snap_dirty, dict):
        return False
    cur_snap = _capture_verified_repo_snapshot(cwd)
    if cur_snap is None:
        return False
    cur_head = cur_snap['head_sha']
    cur_tree = cur_snap['tree_sha']
    cur_dirty = cur_snap['dirty_hashes']
    if cur_tree == snap_tree and cur_dirty == snap_dirty:
        return True
    if cur_dirty or not snap_dirty or cur_head == snap_head:
        return False
    committed = _git_changed_files_between(cwd, snap_head, 'HEAD')
    if set(committed) != set(snap_dirty.keys()):
        return False
    repo_root = _git_toplevel(cwd) or cwd
    for rel_path, expected_hash in snap_dirty.items():
        full_path = os.path.join(repo_root, rel_path)
        if expected_hash == _SNAPSHOT_DELETED_MARKER:
            if os.path.lexists(full_path):
                return False
            cat_proc = _run_readonly_git(cwd, ['cat-file', '-e', f'HEAD:{rel_path}'])
            if cat_proc is None or cat_proc.returncode == 0:
                return False
        else:
            if not os.path.lexists(full_path):
                return False
            actual_hash = _hash_file_sha256(full_path)
            if actual_hash is None or actual_hash != expected_hash:
                return False
    return True


_REVIEW_EVIDENCE_LINE_RE = re.compile(
    r'(?:test|pass|通过|\bOK\b|pytest|unittest|check|守卫|回归|build|verify|0\s*failed)',
    re.IGNORECASE,
)


def _build_review_diff_context(
    cwd,
    changed_files,
    *,
    max_chars=24000,
    base_ref=None,
    objective_evidence=None,
) -> str:
    """Build a bounded tiered git diff packet (preferring function context) for review steps."""
    packet_text, _ = review_guard.build_function_context_diff_packet(
        cwd,
        changed_files,
        max_chars=max_chars,
        base_ref=base_ref,
        objective_evidence=objective_evidence,
    )
    return packet_text


def _collect_review_objective_evidence(root_sid, since_seq, *, max_chars=900) -> str:
    """Extract up to 2 concise verification-evidence lines per step from up to 3 recent non-review replies."""
    cap = max(0, int(max_chars)) if isinstance(max_chars, int) and not isinstance(max_chars, bool) else 900
    if not root_sid or cap == 0:
        return ''
    entries = teams.list_ledger_entries(root_sid, after_seq=since_seq) or []
    step_blocks = []
    for entry in reversed(entries):
        if not isinstance(entry, dict) or entry.get('entry_kind') != 'role_reply':
            continue
        meta = entry.get('meta') or {}
        if (
            meta.get('review_gate')
            or meta.get('action_mode') == 'review'
            or meta.get('step_status') == 'failed'
            or _receipts_have_failure_signal([entry])
        ):
            continue
        clean_text = teams.clean_display_reply(str(entry.get('text') or '')).strip()
        if not clean_text:
            continue
        role_id = str(entry.get('role_id') or meta.get('mention') or 'worker').strip()
        action_mode = str(meta.get('action_mode') or meta.get('permission_mode') or 'step').strip()
        matched_lines = []
        for raw_line in clean_text.splitlines():
            line = re.sub(r'^[\s\-*•]+', '', raw_line).strip()
            if not line or line.startswith('<tower-') or line.startswith('</tower-'):
                continue
            if _REVIEW_EVIDENCE_LINE_RE.search(line):
                compact = ' '.join(line.split())
                if len(compact) > 220:
                    compact = compact[:217].rstrip() + '...'
                matched_lines.append(f'- [@{role_id} {action_mode}] {compact}')
                if len(matched_lines) >= 2:
                    break
        if matched_lines:
            step_blocks.append(matched_lines)
            if len(step_blocks) >= 3:
                break
    if not step_blocks:
        return ''
    formatted_lines = [ln for block in reversed(step_blocks) for ln in block]
    out_lines = []
    used = 0
    for ln in formatted_lines:
        sep = 1 if out_lines else 0
        if used + sep + len(ln) <= cap:
            out_lines.append(ln)
            used += sep + len(ln)
        elif not out_lines:
            out_lines.append(ln[:cap])
            break
        else:
            break
    return '\n'.join(out_lines)


def _turn_changed_files_since(root_sid, since_seq, *, scope_paths=None, cwd=None, base_ref=None, fallback=True) -> list[str]:
    """Collect attributed changed files from non-reviewer role replies after `since_seq` and git commits since `base_ref`."""
    entries = teams.list_ledger_entries(root_sid, after_seq=since_seq) or []
    collected = []
    seen = set()
    for entry in entries:
        if entry.get('entry_kind') != 'role_reply':
            continue
        if (entry.get('seq') or 0) <= (since_seq or 0):
            continue
        meta = entry.get('meta') or {}
        if meta.get('review_gate') or meta.get('action_mode') == 'review' or meta.get('permission_mode') == 'read_only':
            continue
        local = meta.get('scoped_changed_files')
        if local is None:
            local = meta.get('changed_files') or ()
        external = meta.get('external_changed_files') or ()
        for path in (*local, *external):
            if isinstance(path, str) and path:
                norm_path = (teams.canonicalize_workspace_path(
                    path, cwd=cwd, preserve_deletion_suffix=True,
                ) if cwd else path)
                if norm_path and norm_path not in seen and not team_policy.is_ephemeral_temp_path(norm_path):
                    seen.add(norm_path)
                    collected.append(norm_path)
    if base_ref and cwd:
        for path in _git_changed_files_between(cwd, base_ref):
            if path and path not in seen:
                seen.add(path)
                collected.append(path)
    if scope_paths:
        norm_scope_paths = (_normalize_review_rel_paths(
            scope_paths, cwd=cwd, keep_full_scope=True,
        ) if cwd else scope_paths)
        return _filter_files_by_scope(collected, norm_scope_paths, fallback=fallback)
    return collected


_TEST_STEM_DOT_RE = re.compile(r'\.(?:test|spec)\.[^./]+$', re.IGNORECASE)


def _classify_review_file_unit(path):
    """Return `(norm_dir, stem, is_test)` so source files pair deterministically with direct tests."""
    norm = path.replace('\\', '/').lstrip('./')
    dir_part, _, name = norm.rpartition('/')
    lower_name = name.lower()
    is_test = False
    if _TEST_STEM_DOT_RE.search(lower_name):
        stem = _TEST_STEM_DOT_RE.sub('', lower_name)
        is_test = True
    else:
        base_no_ext, _ = os.path.splitext(name)
        lower_base = base_no_ext.lower()
        if lower_base.endswith('_test') and len(base_no_ext) > 5:
            stem = lower_base[:-5]
            is_test = True
        elif lower_base.startswith('test_') and len(base_no_ext) > 5:
            stem = lower_base[5:]
            is_test = True
        elif base_no_ext.endswith('Tests') and len(base_no_ext) > 5:
            stem = base_no_ext[:-5].lower()
            is_test = True
        elif base_no_ext.endswith('Test') and len(base_no_ext) > 4:
            stem = base_no_ext[:-4].lower()
            is_test = True
        else:
            stem = lower_base
    if dir_part.lower() == '__tests__':
        dir_part = ''
    elif dir_part.lower().endswith('/__tests__'):
        dir_part = dir_part[:-10]
    return dir_part, stem or lower_name, is_test


def _partition_review_files(files, shard_count) -> list[list[str]]:
    """Pair source files with matching tests into atomic units, then balance across `shard_count` disjoint buckets."""
    clean_files = _clean_unique_paths(files)
    if not clean_files:
        return []
    count = max(1, int(shard_count or 1))
    if count <= 1 or len(clean_files) <= 1:
        return [clean_files]

    unit_map = {}
    unit_meta = {}
    for path in clean_files:
        norm_dir, stem, is_test = _classify_review_file_unit(path)
        key = (norm_dir, stem)
        unit_map.setdefault(key, []).append(path)
        meta = unit_meta.setdefault(key, {'has_source': False, 'stem': stem})
        if not is_test:
            meta['has_source'] = True

    source_by_stem = {}
    for key, meta in unit_meta.items():
        if meta['has_source']:
            source_by_stem.setdefault(meta['stem'], []).append(key)

    merged_units = {key: list(paths) for key, paths in unit_map.items()}
    for key in list(merged_units):
        meta = unit_meta[key]
        if meta['has_source']:
            continue
        candidates = source_by_stem.get(meta['stem']) or ()
        if len(candidates) == 1:
            target_key = candidates[0]
            merged_units[target_key].extend(merged_units.pop(key))

    units = [sorted(paths) for paths in merged_units.values() if paths]
    units.sort(key=lambda u: (-len(u), u[0]))
    buckets = [[] for _ in range(min(count, len(units)))]
    for unit in units:
        idx = min(range(len(buckets)), key=lambda i: (len(buckets[i]), i))
        buckets[idx].extend(unit)
    return [bucket for bucket in buckets if bucket]


def _has_matching_revise_history(review_history, slice_label, scope_paths, actual_files=None, *, cwd=None) -> bool:
    """Return True if `review_history` already holds a REVISE entry matching this slice/scope."""
    if not isinstance(review_history, dict) or not review_history:
        return False
    rkey = _review_slice_key(slice_label, scope_paths)
    direct = review_history.get(rkey)
    if isinstance(direct, dict) and str(direct.get('verdict') or '').strip().upper() == 'REVISE':
        return True
    candidate_files = _normalize_review_rel_paths(scope_paths or actual_files, cwd=cwd)
    if not candidate_files:
        return False
    for entry in review_history.values():
        if not isinstance(entry, dict) or str(entry.get('verdict') or '').strip().upper() != 'REVISE':
            continue
        entry_files = _normalize_review_rel_paths(entry.get('reviewed_files'), cwd=cwd)
        if any(
            cand == ef or cand.startswith(ef.rstrip('/') + '/') or ef.startswith(cand.rstrip('/') + '/')
            for cand in candidate_files
            for ef in entry_files
        ):
            return True
    return False


def _expand_oversized_review_delegations(
    delegations,
    *,
    root_sid,
    turn_start_seq,
    cwd,
    turn_start_head,
    review_history,
    write_role_ids=None,
):
    """Auto-shard oversized parallelizable review delegations by real changed-file volume."""
    if not delegations:
        return delegations
    writers = set(write_role_ids or ())
    expanded = []
    for item in delegations:
        target_role, brief, allow_cli_fallback, effort_override, force_fresh, explicit_verify, parallel_meta, routing_meta = item
        p_meta = dict(parallel_meta or {})
        r_meta = dict(routing_meta or {})
        action_mode = r_meta.get('action_mode')
        is_review = (action_mode == 'review') or (not action_mode and bool((target_role or {}).get('review_gate')))
        if (
            not is_review
            or p_meta.get('parallel') is False
            or r_meta.get('auto_sharded_review')
            or (target_role or {}).get('id') in writers
        ):
            expanded.append(item)
            continue

        scope_paths = list(p_meta.get('scope') or ())
        slice_label = p_meta.get('slice')
        if _has_matching_revise_history(review_history, slice_label, scope_paths, cwd=cwd):
            expanded.append(item)
            continue

        actual_files = _turn_changed_files_since(
            root_sid,
            turn_start_seq,
            scope_paths=scope_paths or None,
            cwd=cwd,
            base_ref=turn_start_head,
            fallback=not scope_paths,
        )
        actual_files = _clean_unique_paths(actual_files)
        if not actual_files:
            expanded.append(item)
            continue
        if _has_matching_revise_history(review_history, slice_label, scope_paths, actual_files, cwd=cwd):
            expanded.append(item)
            continue

        chunks = None
        planner = getattr(review_guard, 'plan_review_shards_by_diff_budget', None)
        if callable(planner):
            planner_kwargs = {
                'base_ref': turn_start_head,
                'max_files': AUTO_REVIEW_SHARD_MAX_FILES,
                'max_lines': AUTO_REVIEW_SHARD_MAX_LINES,
                'max_packet_chars': 40000,
                'max_shards': min(AUTO_REVIEW_SHARD_CAP, MAX_PARALLEL_NONWRITE_BATCH),
            }
            if _accepts_kwarg(planner, 'separate_low_risk'):
                planner_kwargs['separate_low_risk'] = True
            if _accepts_kwarg(planner, 'is_low_risk_path_fn'):
                planner_kwargs['is_low_risk_path_fn'] = _is_low_risk_asset_path
            planned = planner(
                cwd,
                actual_files,
                **planner_kwargs,
            )
            if isinstance(planned, (list, tuple)) and len(planned) > 1:
                chunks = [list(c) for c in planned if c]
        if not chunks or len(chunks) <= 1:
            measured_files, total_lines = _measure_paths_change_scope(cwd, actual_files, base_ref=turn_start_head)
            file_count = measured_files if measured_files > 0 else len(actual_files)
            oversized = (
                len(actual_files) > AUTO_REVIEW_SHARD_MAX_FILES
                or (file_count >= 4 and total_lines > AUTO_REVIEW_SHARD_MAX_LINES)
            )
            if not oversized:
                expanded.append(item)
                continue

            shard_count = min(
                AUTO_REVIEW_SHARD_CAP,
                MAX_PARALLEL_NONWRITE_BATCH,
                max(2, math.ceil(len(actual_files) / AUTO_REVIEW_SHARD_MAX_FILES)),
            )
            chunks = _partition_review_files(actual_files, shard_count)
            if len(chunks) <= 1:
                expanded.append(item)
                continue

        base_slice = slice_label or 'review'
        total_shards = len(chunks)
        for idx, chunk in enumerate(chunks):
            shard_p_meta = dict(p_meta, slice=f'{base_slice}-p{idx + 1}', scope=list(chunk))
            shard_r_meta = dict(r_meta, auto_sharded_review=True, auto_review_shards=total_shards)
            shard_brief = (
                f'{brief}\n'
                f'（系统已按真实变更体积自动拆分为第 {idx + 1}/{total_shards} 片，共 {len(chunk)} 个文件；请聚焦本片差异包）'
            )
            expanded.append((
                target_role,
                shard_brief,
                allow_cli_fallback,
                effort_override,
                force_fresh,
                explicit_verify,
                shard_p_meta,
                shard_r_meta,
            ))
    return expanded


def _measure_paths_change_scope(cwd, paths, *, base_ref=None) -> tuple[int, int]:
    """Count `(file_count, added_plus_removed_lines)` for `paths`, fail-open `(len(paths), 999)` if non-git."""
    clean_paths = _clean_unique_paths(paths)
    if not clean_paths:
        return (0, 0)
    if not cwd or not os.path.isdir(cwd) or (not os.path.exists(os.path.join(cwd, '.git')) and not _git_toplevel(cwd)):
        return (len(clean_paths), 999)
    rel_paths, external_paths = _split_repo_paths(cwd, clean_paths)
    if external_paths or not rel_paths:
        return (len(clean_paths), 999)
    resolve_fn = getattr(review_guard, '_resolve_effective_diff_base', None)
    if base_ref and callable(resolve_fn):
        diff_base = resolve_fn(cwd, rel_paths, base_ref)
    else:
        current_head = _git_head_sha(cwd) if base_ref else ''
        diff_base = [base_ref] if (base_ref and current_head and base_ref != current_head) else []
    env = dict(os.environ, GIT_OPTIONAL_LOCKS='0')
    try:
        proc = subprocess.run(
            ['git', '-C', cwd, 'diff', '--numstat', *diff_base, '--', *rel_paths],
            capture_output=True, text=True, timeout=5.0, check=False, env=env,
        )
        if proc.returncode != 0:
            return (len(clean_paths), 999)
    except (OSError, subprocess.SubprocessError):
        return (len(clean_paths), 999)

    seen_paths = set()
    total_lines = 0
    for line in (proc.stdout or '').splitlines():
        parts = line.split('\t', 2)
        if len(parts) < 3:
            continue
        added_s, deleted_s, rel_path = parts[0].strip(), parts[1].strip(), parts[2]
        if added_s == '-' or deleted_s == '-':
            return (len(clean_paths), 999)
        try:
            total_lines += int(added_s) + int(deleted_s)
        except ValueError:
            return (len(clean_paths), 999)
        seen_paths.add(os.path.normpath(rel_path))

    missing = [rel for rel in rel_paths if os.path.normpath(rel) not in seen_paths]
    if missing:
        try:
            st_proc = subprocess.run(
                ['git', '-C', cwd, 'status', '--porcelain', '--', *missing],
                capture_output=True, text=True, timeout=5.0, check=False, env=env,
            )
            untracked_set = set()
            if st_proc.returncode == 0:
                for raw_line in (st_proc.stdout or '').splitlines():
                    if raw_line.startswith('?? '):
                        upath = raw_line[3:].strip().strip('"')
                        untracked_set.add(os.path.normpath(upath))
            if untracked_set and base_ref and diff_base:
                paths_in_tree_fn = getattr(review_guard, '_paths_in_git_tree', None)
                is_tree_fn = getattr(review_guard, '_is_git_tree_object', None)
                if callable(paths_in_tree_fn) and (
                    len(diff_base) >= 2 or (callable(is_tree_fn) and is_tree_fn(cwd, base_ref))
                ):
                    already_in_base = paths_in_tree_fn(cwd, base_ref, sorted(untracked_set))
                    if already_in_base:
                        untracked_set = {
                            p for p in untracked_set
                            if os.path.normpath(p).replace('\\', '/') not in already_in_base
                        }
            for rel in missing:
                if os.path.normpath(rel) not in untracked_set:
                    continue
                full = os.path.join(cwd, rel)
                if not os.path.isfile(full):
                    return (len(clean_paths), 999)
                with open(full, 'rb') as fh:
                    chunk = fh.read(256 * 1024 + 1)
                if b'\x00' in chunk or len(chunk) > 256 * 1024:
                    return (len(clean_paths), 999)
                total_lines += len(chunk.splitlines())
        except (OSError, subprocess.SubprocessError):
            return (len(clean_paths), 999)
    return (len(clean_paths), total_lines)


def _receipt_seq(entry, idx):
    raw_seq = entry.get('seq')
    return raw_seq if isinstance(raw_seq, int) and not isinstance(raw_seq, bool) else idx


def _receipt_role_flags(entry, role_map):
    role_id = entry.get('role_id') or ''
    meta = entry.get('meta') or {}
    role_cfg = role_map.get(role_id) or {}
    perm = str(meta.get('permission_mode') or role_cfg.get('permission_mode') or '').strip().lower()
    action_mode = str(meta.get('action_mode') or '').strip().lower()
    is_reviewer = (
        action_mode == 'review'
        or role_id == 'reviewer'
        or bool(role_cfg.get('review_gate'))
    )
    return role_id, meta, perm, action_mode, is_reviewer


def _write_receipt_files(entry, role_map, *, cwd=None):
    """Return (is_write, is_prod_write, changed_files) for a ledger receipt."""
    _, meta, perm, action_mode, is_reviewer = _receipt_role_flags(entry, role_map)
    if is_reviewer and perm == 'read_only':
        return False, False, []
    raw_files = [
        path for key in ('changed_files', 'scoped_changed_files', 'external_changed_files')
        for path in (meta.get(key) or ())
    ]
    raw_files.extend(
        path for delta in meta.get('commit_deltas') or () if isinstance(delta, dict)
        for path in delta.get('files') or ()
    )
    filtered_files = _step_changed_files(meta, cwd=cwd)
    only_ephemeral_doc_fetch = bool(raw_files) and not filtered_files
    if filtered_files:
        is_prod = not all(_is_low_risk_asset_path(path) for path in filtered_files)
        return True, is_prod, filtered_files
    if not only_ephemeral_doc_fetch and (perm == 'write' or action_mode == 'code'):
        return True, True, []
    return False, False, []


def _latest_write_receipt_seq(receipt_entries, roles=None, *, cwd=None):
    role_map = roles or {}
    latest_write_seq = 0
    for idx, entry in enumerate(receipt_entries or (), start=1):
        seq = _receipt_seq(entry, idx)
        is_write, _, _ = _write_receipt_files(entry, role_map, cwd=cwd)
        if is_write:
            latest_write_seq = max(latest_write_seq, seq)
    return latest_write_seq


def _latest_prod_write_receipt_seq(receipt_entries, roles=None, *, cwd=None):
    """Return the latest receipt seq that modified non-low-risk (or unknown-scope) files."""
    role_map = roles or {}
    latest_prod_seq = 0
    for idx, entry in enumerate(receipt_entries or (), start=1):
        seq = _receipt_seq(entry, idx)
        _, is_prod, _ = _write_receipt_files(entry, role_map, cwd=cwd)
        if is_prod:
            latest_prod_seq = max(latest_prod_seq, seq)
    return latest_prod_seq


def _receipts_have_unresolved_failure_signal(receipt_entries, roles=None, *, precise_receipts=False, cwd=None):
    """Ignore failures resolved by a later write, covering review, or passing verification."""
    role_map = roles or {}
    entries_list = list(receipt_entries or ())
    latest_write_seq = _latest_write_receipt_seq(entries_list, role_map, cwd=cwd)
    superseded_reviews = _superseded_review_seqs(entries_list, role_map, latest_write_seq, cwd=cwd)

    def has_failure(entry):
        if precise_receipts:
            return final_gate_evidence.extract_receipt_signals([entry], roles=role_map, cwd=cwd)['has_failure_signal']
        return _receipts_have_failure_signal([entry])

    indexed = []
    for idx, entry in enumerate(entries_list, start=1):
        seq = _receipt_seq(entry, idx)
        role_id, meta, perm, action_mode, is_reviewer = _receipt_role_flags(entry, role_map)
        indexed.append((seq, entry, role_id, meta, perm, action_mode, is_reviewer))

    for seq, entry, role_id, meta, _, action_mode, is_reviewer in indexed:
        if seq < latest_write_seq:
            continue
        if meta.get('worker_error'):
            return True
        verdict = str(meta.get('verdict') or '').strip().upper()
        if is_reviewer:
            if seq in superseded_reviews:
                continue
            if not verdict:
                verdict, _ = teams.parse_verdict(entry.get('text'), default=None)
            if verdict in {'REVISE', 'FAIL', 'REJECT', 'REQUEST_CHANGES'} or (
                (latest_write_seq <= 0 or not _review_entry_is_clean(entry))
                and has_failure(entry)
            ):
                return True
            continue
        if has_failure(entry):
            if latest_write_seq <= 0:
                return True
            def _same_actor(other_role, other_mode):
                if role_id and other_role == role_id:
                    return True
                if action_mode and other_mode == action_mode:
                    return True
                return not role_id and not action_mode and other_role == role_id

            recovered = any(
                seq2 > seq
                and not is_rev2
                and _same_actor(role2, mode2)
                and not has_failure(entry2)
                and _PASSING_VERIFICATION_RE.search(
                    _BENIGN_FAILURE_PHRASE_RE.sub(' ', str(entry2.get('text') or ''))
                )
                for seq2, entry2, role2, _, _, mode2, is_rev2 in indexed
            )
            if not recovered:
                return True
    return False


_VERIFICATION_SUMMARY_RE = re.compile(
    r'均退出(?:码)?\s*[:：=]?\s*0\b'
    r'|\b[1-9]\d*\s*项\s*[，,]\s*\d+(?:\.\d+)?\s*秒\s*[，,]\s*OK\b'
    r'|(?:差异检查|(?:专项|隔离|定向|回归)?验收)(?:已|均|全部)?通过|门禁全绿'
    r'|(?:回归(?:用例|测试)?|单测|单元测试|测试)\s*(?:已)?全过(?!\s*(?:后|时|才|就))',
    re.IGNORECASE,
)
_PLANNED_VERIFICATION_RE = re.compile(
    r'(?:^|[。；;！!？?，,\n])\s*(?:若|如果|预计|预期|假设|目标是)[^。；;！!？?\n]*',
)


def _receipts_have_passing_verification(
    receipt_entries, *, changed_files=(), changed_file_count=None, after_seq=0,
):
    clean_paths = [
        str(p).removesuffix(' (已删除/还原)').strip().lower()
        for p in (changed_files or ()) if str(p).strip()
    ]
    if clean_paths and all(p.endswith(_DOC_EXTENSIONS) for p in clean_paths):
        return True
    if changed_file_count == 0 and not clean_paths:
        return True
    min_seq = after_seq if isinstance(after_seq, int) and not isinstance(after_seq, bool) and after_seq > 0 else 0
    for idx, entry in enumerate(receipt_entries or (), start=1):
        seq = _receipt_seq(entry, idx)
        if min_seq > 0 and seq < min_seq:
            continue
        meta = entry.get('meta') or {}
        verification = meta.get('structured_verification')
        if (isinstance(verification, dict) and verification.get('exit_code') == 0
                and verification.get('passed_count', 0) > 0 and verification.get('failed_count', 0) == 0
                and meta.get('step_status') == 'ok' and not meta.get('worker_error')):
            return True
        if teams.normalize_action_mode(meta.get('action_mode')) in {'research', 'plan', 'review'}:
            continue
        _, body = teams.extract_and_strip_step_status(str(entry.get('text') or ''))
        text = body.replace('**', '').replace('__', '').replace('`', '')
        cleaned = _BENIGN_FAILURE_PHRASE_RE.sub(' ', _PLANNED_VERIFICATION_RE.sub(' ', text))
        if _PASSING_VERIFICATION_RE.search(cleaned) or _VERIFICATION_SUMMARY_RE.search(cleaned):
            if not final_gate_evidence.extract_receipt_signals([entry])['has_failure_signal']:
                return True
    return False


def _message_asks_question(msg):
    return msg.get('asks_question') is True or any(
        isinstance(step, dict) and (
            step.get('kind') == 'question' or str(step.get('name') or '').strip().lower() in {
                'ask_question', 'askuserquestion', 'request_user_input', 'request_user_input_async',
            }
        ) for step in (msg.get('tool_steps') or ())
    )


def _is_tool_only_assistant_step(msg):
    if msg.get('images'):
        return False
    text = teams.clean_display_reply(msg.get('text') or '')
    return not text or bool(msg.get('tool_steps') and '\n' not in text and re.match(r'^调用\s+`[^`]+`', text))


def _is_non_answer_assistant_message(message):
    """Structured tool/error steps are never deliverable assistant prose."""
    return bool(message.get('tool_only') or (
        message.get('tool_steps') and _is_tool_only_assistant_step(message)
    ))


def _split_question_explanation_indices(assistant_msgs, *, pending_question):
    explanation_indices = set()
    previous_explanation = None
    for index, msg in enumerate(assistant_msgs):
        # Delegation is a boundary even if its cleaned display text is empty.
        if _extract_raw_delegation_mentions(msg.get('text')):
            previous_explanation = None
        elif not _is_tool_only_assistant_step(msg):
            previous_explanation = index
        elif previous_explanation is not None and _message_asks_question(msg):
            explanation_indices.add(previous_explanation)
    if pending_question and previous_explanation is not None and previous_explanation < len(assistant_msgs) - 1:
        explanation_indices.add(previous_explanation)
    return explanation_indices


def _worker_has_pending_question(board, worker_sid):
    if not worker_sid:
        return False
    with board.lock:
        task = dict(board.sessions.get(worker_sid) or {})
        bridge = ((getattr(board, 'followups', None) or {}).get(worker_sid) or {}).get('bridge')
    if not task:
        return False
    if task.get('desktop_awaiting_question'):
        return True

    # The host wait stores and bridges have their own locks. A generic
    # needs_input flag also covers approvals, so confirm a question ticket.
    try:
        provider = task.get('provider') or 'codex'
        if provider == 'claude':
            return bool(claude_waits(board).pending(worker_sid, 'question'))
        if provider == 'antigravity':
            return bool(antigravity_waits(board).pending(worker_sid, 'question'))
        if provider == 'codex':
            pending = getattr(bridge, 'pending_questions', None)
            if callable(pending) and pending():
                return True
            if task.get('needs_input') or task.get('awaiting_question') or task.get('awaiting') == 'question':
                questions = board.questions.get(worker_sid) or {}
                return bool(questions.get('pending'))
    except Exception:
        _LOG.debug('Could not read pending worker question for %s', worker_sid, exc_info=True)
    return False


def _has_active_human_wait(board, worker_sid):
    """True while the worker has an active Tower approval or structured question ticket."""
    if not worker_sid:
        return False
    if board_approvals(board).pending_count(worker_sid) > 0:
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
    pqs = getattr(bridge, 'pending_questions', None)
    return bool(callable(pqs) and pqs())


def _worker_waiting_on_human(board, worker_sid):
    """True while the worker is paused waiting for user approval or structured question input."""
    if not worker_sid:
        return False
    if _has_active_human_wait(board, worker_sid):
        return True
    with board.lock:
        wtask = board.sessions.get(worker_sid) or {}
        return bool(wtask.get('desktop_awaiting_question'))


def _extract_latest_assistant_reply(
    board, worker_sid, baseline_msg_count, *, flush_wait=3.0, final_only=False, with_cursor=False,
):
    """Extract the latest assistant reply, retaining final segments from the same turn.

    Reads the raw host transcript (avoiding recursion when `worker_sid == root_sid`), waits briefly
    for host disk flush if needed, and never recycles pre-turn baseline messages as the new reply.
    """
    def is_final_answer(message):
        return (message.get('phase', 'final_answer') == 'final_answer'
                and not _is_non_answer_assistant_message(message))

    def result(text, index):
        return (text, baseline_msg_count + index + 1) if with_cursor else text

    def collect_reply(messages, *, require_final_tail):
        parts = []
        cursor = -1
        fallback = None
        for index in range(len(messages) - 1, -1, -1):
            message = messages[index]
            if turn_triggers.is_turn_boundary_message(message) or message.get('kind') == 'compaction':
                if not parts and fallback is None and not require_final_tail:
                    # The bridge's last text may belong to the preceding turn.
                    return '', -1
                break
            if message.get('role') != 'assistant':
                continue
            if _is_non_answer_assistant_message(message):
                if require_final_tail and not parts:
                    # A later tool/error step means earlier prose is not a settled final tail.
                    return None
                continue
            reply = (message.get('text') or '').strip()
            if not is_final_answer(message):
                if require_final_tail and not parts:
                    return None
                if reply and fallback is None and not _is_non_answer_assistant_message(message):
                    fallback = reply, index
                continue
            if not reply:
                continue
            explicit_final = message.get('phase') == 'final_answer'
            has_wait = bool(teams.parse_wait_directive(reply))
            if cursor < 0:
                if not explicit_final or has_wait:
                    # Keep an active wait directive intact for the caller to handle.
                    return reply, index
                cursor = index
            if explicit_final and not has_wait and (not parts or parts[-1] != reply):
                parts.append(reply)
        if parts:
            return '\n\n'.join(reversed(parts)), cursor
        return fallback

    deadline = time.monotonic() + max(0.0, float(flush_wait))
    new_msgs = []
    while True:
        try:
            tr = read_raw_host_transcript(board, worker_sid)
            new_msgs = (tr.get('messages') or [])[baseline_msg_count:]
        except Exception:
            # Keep the last readable transcript for fallback if a flush interrupts reading.
            pass

        reply = collect_reply(new_msgs, require_final_tail=True)
        if reply:
            return result(*reply)

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(0.25, remaining))

    if final_only:
        return result('', -1)

    reply = collect_reply(new_msgs, require_final_tail=False)
    if reply is not None:
        return result(*reply)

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


def _is_antigravity_gemini_role(role):
    model = str(role.get('model') or '').strip().lower()
    return role.get('host') == 'antigravity' and model.startswith('gemini-')


def _extract_antigravity_effort(model, effort):
    suffix = str(model or '').rsplit('-', 1)[-1]
    effort = teams.normalize_delegate_effort(effort) or teams.normalize_delegate_effort(suffix)
    return {'minimal': 'low', 'max': 'xhigh'}.get(effort, effort or 'medium')


_PLACEHOLDER_BOARD_TITLES = frozenset({'未命名任务', '协同会话', '虚拟会话', 'Antigravity 任务', 'Tower 任务'})
_TITLE_XML_TAG_RE = re.compile(r'<[^>]{1,160}>')


def _get_session_aiden_degradation_details(root_sid):
    """Return `(channels, models, channel_at, model_at)` persisted for `root_sid`."""
    if not root_sid:
        return set(), set(), {}, {}
    try:
        info = teams.get_team_session(root_sid, allow_migration=False)
    except Exception:
        info = None
    state = (info or {}).get('state') or {}
    channels = {
        str(ch).strip().lower()
        for ch in (state.get('aiden_degraded_channels') or ())
        if isinstance(ch, str) and ch.strip()
    }
    models = {
        str(m).strip().lower()
        for m in (state.get('aiden_degraded_models') or ())
        if isinstance(m, str) and m.strip()
    }
    raw_ch_at = state.get('aiden_degraded_channel_at')
    channel_at = {}
    if isinstance(raw_ch_at, dict):
        for k, v in raw_ch_at.items():
            if isinstance(k, str) and k.strip() and isinstance(v, (int, float)):
                channel_at[k.strip().lower()] = float(v)
    raw_m_at = state.get('aiden_degraded_model_at')
    model_at = {}
    if isinstance(raw_m_at, dict):
        for k, v in raw_m_at.items():
            if isinstance(k, str) and k.strip() and isinstance(v, (int, float)):
                model_at[k.strip().lower()] = float(v)
    return channels, models, channel_at, model_at


def _get_session_aiden_degradation(root_sid):
    """Return `(degraded_channels, degraded_models)` persisted for `root_sid`."""
    channels, models, _, _ = _get_session_aiden_degradation_details(root_sid)
    return channels, models


def _mark_session_aiden_degraded(root_sid, *, channel=None, model=None, reason=None, at=None):
    """Record Aiden gateway degradation and timestamp for `root_sid` until boundary recovery unlocks it."""
    if not root_sid or (not channel and not model):
        return
    clean_ch = str(channel).strip().lower() if isinstance(channel, str) and channel.strip() else None
    clean_model = str(model).strip().lower() if isinstance(model, str) and model.strip() else None
    clean_reason = ' '.join(str(reason).split())[:160].strip() if isinstance(reason, str) and reason.strip() else None
    if not clean_ch and not clean_model:
        return
    ts = float(time.time() if at is None else at)
    try:
        with _parallel_state_lock:
            channels, models, channel_at, model_at = _get_session_aiden_degradation_details(root_sid)
            updates = {}
            sticky_skip = clean_reason in {'session_degraded', 'excluded'}
            if clean_ch:
                already_locked = clean_ch in channels
                if not already_locked:
                    channels.add(clean_ch)
                    updates['aiden_degraded_channels'] = sorted(channels)
                if not (sticky_skip and already_locked) and ts > channel_at.get(clean_ch, 0.0):
                    channel_at[clean_ch] = ts
                    updates['aiden_degraded_channel_at'] = dict(channel_at)
            if clean_model:
                already_locked = clean_model in models
                if not already_locked:
                    models.add(clean_model)
                    updates['aiden_degraded_models'] = sorted(models)
                if not (sticky_skip and already_locked) and ts > model_at.get(clean_model, 0.0):
                    model_at[clean_model] = ts
                    updates['aiden_degraded_model_at'] = dict(model_at)
            state = (teams.get_team_session(root_sid) or {}).get('state') or {}
            if clean_reason and not (sticky_skip and state.get('aiden_degraded_reason')):
                updates['aiden_degraded_reason'] = clean_reason
            if updates:
                teams.update_team_state(root_sid, **updates)
    except Exception:
        _LOG.debug('Unable to persist session-sticky Aiden degradation for %s', root_sid, exc_info=True)


def _is_non_recoverable_aiden_policy_reason(reason):
    """Gateway liveness cannot establish recovery from a policy rejection."""
    return (compliance_sanitizer.is_privacy_compliance_error(reason)
            or str(reason or '').strip().lower() in {'privacy rejection', 'compliance'})


def _reconcile_session_aiden_recovery_for_new_turn(root_sid):
    """Unlock at turn/restart boundaries using newer evidence or read-only gateway preflight."""
    if not root_sid:
        return {'unlocked_channels': [], 'unlocked_models': []}
    try:
        with _parallel_state_lock:
            channels, models, channel_at, model_at = _get_session_aiden_degradation_details(root_sid)
            if not channels and not models:
                return {'unlocked_channels': [], 'unlocked_models': []}
            unlocked_channels = []
            for ch in sorted(channels):
                deg_ts = float(channel_at.get(ch, 0.0))
                rec_ts = app_server_bridge.get_aiden_last_recovery_at(channel=ch)
                if rec_ts <= deg_ts:
                    continue
                if ch == 'aiden_gemini' and app_server_bridge.is_aiden_model_in_cooldown(
                    app_server_bridge.AIDEN_GEMINI_MODEL
                ):
                    continue
                unlocked_channels.append(ch)
            unlocked_models = []
            for m in sorted(models):
                deg_ts = float(model_at.get(m, 0.0))
                rec_ts = app_server_bridge.get_aiden_last_recovery_at(model=m)
                ch = app_server_bridge.aiden_channel_for_model(m)
                # Unlock an individual model when it recovered directly, or when its whole channel recovered with no distinct model cooldown.
                model_recovered = rec_ts > deg_ts
                channel_wide_recovered = bool(
                    ch and ch in unlocked_channels and rec_ts == 0.0
                    and app_server_bridge.get_aiden_last_recovery_at(channel=ch) > deg_ts
                )
                if (model_recovered or channel_wide_recovered) and not app_server_bridge.is_aiden_model_in_cooldown(m):
                    unlocked_models.append(m)
            state = (teams.get_team_session(root_sid) or {}).get('state') or {}
            if (not _is_non_recoverable_aiden_policy_reason(state.get('aiden_degraded_reason'))
                    and (len(unlocked_channels) < len(channels) or len(unlocked_models) < len(models))
                    and app_server_bridge._read_aiden_gw_config()):
                probed_models = []
                probed_channels = []
                for m in sorted(models - set(unlocked_models)):
                    if app_server_bridge.is_aiden_model_in_cooldown(m):
                        continue
                    if app_server_bridge.resolve_aiden_model_availability(m, ensure_running=False).get('available'):
                        unlocked_models.append(m)
                        probed_models.append(m)
                for ch in sorted(channels - set(unlocked_channels)):
                    available = False
                    if ch == 'aiden_gemini':
                        if not app_server_bridge.is_aiden_model_in_cooldown(app_server_bridge.AIDEN_GEMINI_MODEL):
                            available = app_server_bridge.resolve_aiden_gemini_route(ensure_running=False).get('available')
                    elif ch == 'aiden_codex':
                        codex_models = {m for m in models if app_server_bridge.aiden_channel_for_model(m) == ch}
                        available = bool(codex_models.intersection(unlocked_models))
                        if not available:
                            cfg = (teams.get_team_session(root_sid) or {}).get('config') or {}
                            explicit_models = set()
                            for role in cfg.get('roles') or []:
                                model = role.get('model') or ''
                                provider, wire = app_server_bridge.parse_model_spec(model)
                                if (wire and (role.get('model_provider') or provider) == app_server_bridge.AIDEN_GW_PROVIDER
                                        and app_server_bridge.aiden_channel_for_model(
                                            f'{app_server_bridge.AIDEN_GW_PROVIDER}/{wire}') == ch):
                                    explicit_models.add(f'{app_server_bridge.AIDEN_GW_PROVIDER}/{wire}')
                            if explicit_models:
                                for m in sorted(explicit_models - codex_models):
                                    if (not app_server_bridge.is_aiden_model_in_cooldown(m)
                                            and app_server_bridge.resolve_aiden_model_availability(
                                                m, ensure_running=False).get('available')):
                                        available = True
                                        probed_models.append(m)
                                        break
                            elif not codex_models:
                                route = app_server_bridge.resolve_aiden_61_route(ensure_running=False)
                                available = route.get('provider') == app_server_bridge.AIDEN_GW_PROVIDER
                    if available:
                        unlocked_channels.append(ch)
                        probed_channels.append(ch)
                for m in probed_models:
                    app_server_bridge.record_aiden_recovery(model=m, reason='probe')
                for ch in probed_channels:
                    app_server_bridge.record_aiden_recovery(channel=ch, reason='probe')
            if not unlocked_channels and not unlocked_models:
                return {'unlocked_channels': [], 'unlocked_models': []}
            for ch in unlocked_channels:
                channels.discard(ch)
                channel_at.pop(ch, None)
            for m in unlocked_models:
                models.discard(m)
                model_at.pop(m, None)
            state_updates = {
                'aiden_degraded_channels': sorted(channels),
                'aiden_degraded_models': sorted(models),
                'aiden_degraded_channel_at': dict(channel_at),
                'aiden_degraded_model_at': dict(model_at),
            }
            if 'aiden_codex' in unlocked_channels:
                state_updates['aiden_codex_preflight_notified'] = False
            if not channels and not models:
                state_updates['aiden_degraded_reason'] = None
            teams.update_team_state(root_sid, **state_updates)
            _LOG.info(
                'Unlocked recovered Aiden channels=%s models=%s for new turn on %s',
                unlocked_channels, unlocked_models, root_sid,
            )
            return {'unlocked_channels': unlocked_channels, 'unlocked_models': unlocked_models}
    except Exception:
        _LOG.debug('Unable to reconcile Aiden recovery for %s', root_sid, exc_info=True)
        return {'unlocked_channels': [], 'unlocked_models': []}


def _clean_board_title_candidate(raw):
    if not isinstance(raw, str):
        return ''
    text = _TITLE_XML_TAG_RE.sub(' ', raw)
    first_line = next((ln.strip() for ln in text.splitlines() if ln.strip()), '')
    return ' '.join(first_line.split()).strip()


def _resolve_board_session_title(board, root_sid, *, fallback_prompt='', board_title_override=None):
    """Resolve the current Tower board display title for `root_sid` (preferring custom board title)."""
    if isinstance(board_title_override, str) and board_title_override.strip():
        cleaned = _clean_board_title_candidate(board_title_override)
        if cleaned:
            return cleaned
    custom_title = ''
    root_title = ''
    if board is not None and root_sid:
        try:
            with board.lock:
                custom_map = getattr(board, 'custom_titles', None)
                if isinstance(custom_map, dict):
                    custom_title = str(custom_map.get(root_sid) or '')
                root_task = board.sessions.get(root_sid) or {}
                root_title = str(root_task.get('custom_title') or root_task.get('title') or '')
        except Exception:
            pass
    for cand in (custom_title, root_title):
        cleaned = _clean_board_title_candidate(cand)
        if cleaned and cleaned not in _PLACEHOLDER_BOARD_TITLES:
            return cleaned
    if root_sid:
        try:
            st = ((teams.get_team_session(root_sid, allow_migration=False) or {}).get('state') or {})
            cleaned = _clean_board_title_candidate(st.get('last_user_prompt') or '')
            if cleaned:
                return cleaned
        except Exception:
            pass
    cleaned_fallback = _clean_board_title_candidate(fallback_prompt)
    return cleaned_fallback or 'Tower 会话'


def _format_worker_app_title(
    board,
    root_sid,
    role,
    *,
    binding_role_id=None,
    fallback_prompt='',
    board_title_override=None,
    max_len=80,
    sanitize_for_antigravity=False,
):
    """Align a native Gemini/Codex App worker title with its owning Tower board session title."""
    board_title = _resolve_board_session_title(
        board, root_sid, fallback_prompt=fallback_prompt, board_title_override=board_title_override,
    )
    mention = str((role or {}).get('mention') or (role or {}).get('id') or '').strip()
    role_tag = f'@{mention}' if mention else str((role or {}).get('name') or 'worker').strip()
    bind_str = str(binding_role_id or '').strip()
    if '#' in bind_str:
        suffix_parts = [
            part for part in bind_str.split('#')[1:]
            if part and part != 'aiden'
        ]
        if suffix_parts:
            role_tag = f"{role_tag}#{'#'.join(suffix_parts)}"
    suffix = f' · {role_tag}' if role_tag else ''
    limit = max(16, int(max_len or 80))
    if sanitize_for_antigravity:
        limit = min(limit, 80)
        clean_base = antigravity_app_sidecar.sanitize_title(board_title, max_len=limit) or 'Tower 会话'
        clean_suffix = antigravity_app_sidecar.sanitize_title(role_tag, max_len=32)
        suffix = f' · {clean_suffix}' if clean_suffix else ''
    else:
        clean_base = board_title
    base_budget = max(8, limit - len(suffix))
    if len(clean_base) > base_budget:
        clean_base = clean_base[: max(1, base_budget - 1)].rstrip() + '…'
    combined = f'{clean_base}{suffix}'
    if sanitize_for_antigravity:
        return antigravity_app_sidecar.sanitize_title(combined, max_len=limit)
    return combined[:limit]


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


def _codex_channel_options(role):
    return {key: role[key] for key in ('model_provider', 'codex_profile') if role.get(key)}


def _custom_codex_channel(role, model=None):
    provider = role.get('model_provider') or app_server_bridge.parse_model_spec(model)[0] or ''
    profile = role.get('codex_profile') or ''
    if profile and not provider:
        provider = (app_server_bridge.resolve_codex_profile(profile) or {}).get('model_provider') or ''
    return (provider, profile) if profile or role.get('model_provider') or provider not in ('', 'aiden_gw') else ()


_AIDEN_COMPANY_UNAVAILABLE = {
    'no_aiden_gw': 'Aiden 网关未配置',
    'aiden_gw_unavailable': 'Aiden 网关离线或启动失败',
    'model_missing': 'Aiden 网关未提供 Gemini 4 Neon',
    'cooldown': 'Aiden Gemini 正在冷却',
    'low_quota': 'Aiden Gemini 的 24 小时剩余额度不足',
}
_company_channel_success_at = {}


def _company_role_candidates(team_cfg, role):
    """Build ordered company-channel role copies [primary, *fallback_channels]."""
    targets = teams.role_company_channel_targets(role)
    if not targets:
        return [dict(role)]
    candidates = []
    for idx, target in enumerate(targets):
        cand = dict(role)
        cand['model'] = target.get('model') or ''
        cand['model_provider'] = target.get('model_provider') or ''
        cand['codex_profile'] = target.get('codex_profile') or ''
        cand['effort'] = target.get('effort') or ''
        if idx > 0:
            cand['harness'] = 'cli'
            cand.pop('company_channel_unavailable', None)
        candidates.append(cand)
    return candidates


def _format_company_cooldown_suffix(model_spec):
    if not model_spec:
        return ''
    try:
        info = app_server_bridge.get_aiden_model_cooldown_info(model_spec)
    except Exception:
        return ''
    if not isinstance(info, dict):
        return ''
    try:
        until = float(info.get('until') or 0.0)
    except (TypeError, ValueError):
        return ''
    now = time.time()
    if until <= now:
        return ''
    now_local = time.localtime(now)
    until_local = time.localtime(until)
    clock = time.strftime('%H:%M', until_local)
    if (until_local.tm_year, until_local.tm_yday) != (now_local.tm_year, now_local.tm_yday):
        return f'（预计次日 {clock} 恢复）'
    return f'（预计 {clock} 恢复）'


def _clear_company_checkpoint_aiden_cooldown(team_cfg, checkpoint):
    if not isinstance(team_cfg, dict) or not isinstance(checkpoint, dict):
        return False
    target_role_id = checkpoint.get('blocked_role_id') or checkpoint.get('dynamic_resume_role_id') or ''
    target_mention = str(checkpoint.get('blocked_role_mention') or '').lstrip('@').strip()
    roles = list(teams.active_roles(team_cfg))
    if not roles:
        roles = [r for r in (team_cfg.get('roles') or []) if isinstance(r, dict)]
    role = None
    if target_role_id:
        role = next((r for r in roles if r.get('id') == target_role_id), None)
    if role is None and target_mention:
        role = next(
            (r for r in roles if str(r.get('mention') or r.get('id') or '').lstrip('@').strip() == target_mention),
            None,
        )
    if role is None:
        return False
    cleared = False
    if teams.is_company_operator_app_exempt(team_cfg, role):
        with _quota_lock:
            cleared = _quota_exhausted_until.pop('codex', None) is not None
    for target in teams.role_company_channel_targets(role):
        if not isinstance(target, dict):
            continue
        provider = str(target.get('model_provider') or '').strip()
        model = str(target.get('model') or '').strip()
        if provider == 'aiden_gw' or model.lower().startswith('aiden_gw/'):
            if model and app_server_bridge.clear_aiden_model_cooldown(model):
                cleared = True
    return cleared


def _company_channel_target(team_cfg, role, *, ensure_running=False):
    model = role.get('model') or ''
    options = _codex_channel_options(role)
    if teams._agentplan_target_disabled(model=model, **options):
        return {'model_provider': options.get('model_provider') or 'aiden_gw'}, teams._AGENTPLAN_DISABLED_REASON
    try:
        channel = app_server_bridge.resolve_codex_launch_channel(model=model, **options)
    except (BridgeError, OSError, ValueError):
        return {}, '无法读取公司 Codex 档案或服务商配置'
    profile = channel['profile_info'] or {}
    provider = channel['model_provider']
    provider_info = channel['provider_info'] or {}
    profile_provider = profile.get('model_provider') or ''
    allowed, reason = teams.is_allowed_company_target(
        team_cfg, host=role.get('host'), model=model, profile_provider=profile_provider, **options,
    )
    if not allowed:
        return channel, reason
    if channel['codex_profile'] and channel['profile_info'] is None:
        return channel, '找不到指定的公司 Codex 档案'
    if not provider or (not provider_info and provider != 'aiden_gw'):
        return channel, '找不到档案使用的公司 Codex 服务商'
    wire_model = channel['wire_model'] or profile.get('model') or ''
    allowed, reason = teams.is_allowed_company_target(
        team_cfg, host=role.get('host'), model=wire_model, model_provider=provider,
        codex_profile=channel['codex_profile'], profile_provider=profile_provider,
    )
    if not allowed:
        return channel, reason
    if not _is_codex_cli_available():
        return channel, '本机 Codex 命令行暂不可用'
    if provider == 'aiden_gw':
        if not wire_model:
            return channel, 'Aiden 公司渠道缺少模型名称'
        if wire_model == app_server_bridge.AIDEN_NEON_MODEL:
            try:
                route = app_server_bridge.resolve_aiden_gemini_route(ensure_running=ensure_running)
            except (BridgeError, OSError, ValueError):
                return channel, _AIDEN_COMPANY_UNAVAILABLE['aiden_gw_unavailable']
            if not route.get('available'):
                base_msg = _AIDEN_COMPANY_UNAVAILABLE.get(route.get('reason'), 'Aiden Gemini 暂不可用')
                if route.get('reason') == 'cooldown':
                    base_msg += _format_company_cooldown_suffix(wire_model)
                return channel, base_msg
        elif app_server_bridge.is_aiden_model_in_cooldown(wire_model):
            return channel, 'Aiden 模型正在冷却' + _format_company_cooldown_suffix(wire_model)
        else:
            if teams._is_agentplan_model(wire_model):
                return channel, teams._AGENTPLAN_DISABLED_REASON
            try:
                route = app_server_bridge.resolve_aiden_model_availability(
                    f'aiden_gw/{wire_model}', ensure_running=ensure_running)
            except (BridgeError, OSError, ValueError):
                return channel, 'Aiden 网关暂不可用'
            if not route.get('available'):
                reason = route.get('reason')
                messages = {
                    'no_aiden_gw': '本机未配置 Aiden 网关',
                    'aiden_gw_unavailable': 'Aiden 网关暂不可用',
                    'model_missing': 'Aiden 网关未提供指定模型',
                    'cooldown': 'Aiden 模型正在冷却',
                    'low_quota': 'Aiden 模型的 24 小时剩余额度不足',
                    'agentplan_disabled': teams._AGENTPLAN_DISABLED_REASON,
                }
                message = messages.get(reason, 'Aiden 网关暂不可用')
                if reason == 'cooldown':
                    message += _format_company_cooldown_suffix(wire_model)
                return channel, message
    return channel, ''


def _company_personal_app_preflight(board, role):
    channel = {'model_provider': 'codex_app', 'codex_profile': '',
               'wire_model': role.get('model') or 'gpt-6.1-terra'}
    if role.get('company_channel_unavailable'):
        return channel, role['company_channel_unavailable'], None
    if host_quota_exhausted('codex'):
        with _quota_lock:
            reset_at = _quota_exhausted_until.get('codex')
        suffix = datetime.fromtimestamp(reset_at).strftime('%m-%d %H:%M') if reset_at else ''
        return channel, '个人 Codex 额度已耗尽' + (f'（预计 {suffix} 恢复）' if suffix else ''), reset_at
    if not codex_app_runs_unattended():
        return channel, 'Codex App 未配置免审批完全访问', None
    ready, _, _ = check_native_harness_ready(board, 'codex')
    return channel, '' if ready else 'Codex App 离线或原生中继未连接', None


def _aiden_company_preflight_unavailable(channel, error):
    return channel.get('model_provider') == 'aiden_gw' and bool(error) and (
        error.startswith('Aiden 模型正在冷却')
        or any(error.startswith(reason) for reason in _AIDEN_COMPANY_UNAVAILABLE.values())
        or error.startswith(('本机未配置 Aiden 网关', 'Aiden 网关暂不可用', 'Aiden 网关未提供指定模型',
                             'Aiden 模型的 24 小时剩余额度不足', teams._AGENTPLAN_DISABLED_REASON))
    )


def _company_pause(team_cfg, role, reason, *, recovery_mode='preflight', pause_title=None, resume_hint=None, force_rotate_reason=None):
    message = f"@{role.get('mention') or role['id']} 的公司渠道已暂停。{reason}。"
    if teams.company_channel_on_unavailable(team_cfg) != 'pause':
        raise RuntimeError(message)
    return _HarnessUnavailablePause(
        role=role, host='codex', reason=message, can_fallback_cli=False,
        pause_kind='company_channel', recovery_mode=recovery_mode,
        pause_title=pause_title, resume_hint=resume_hint, force_rotate_reason=force_rotate_reason,
    )


def _company_channel_key(channel):
    return channel['model_provider'], channel['codex_profile'], channel['wire_model']


def _company_pause_ready(sid, checkpoint, now, board=None):
    cfg = (teams.get_team_session(sid) or {}).get('config') or {}
    if not teams.is_company_only_team(cfg) or checkpoint.get('company_recovery_mode') == 'manual':
        return False
    role = next((r for r in teams.active_roles(cfg) if r['id'] == checkpoint.get('blocked_role_id')), None)
    if role is None or now < (checkpoint.get('company_retry_after') or 0):
        return False
    recovery_mode = checkpoint.get('company_recovery_mode')
    failure_at = checkpoint.get('company_failure_at') or 0
    candidates = _company_role_candidates(cfg, role)
    for idx, cand in enumerate(candidates):
        if idx == 0 and teams.is_company_operator_app_exempt(cfg, cand):
            channel, error, _ = _company_personal_app_preflight(board, cand)
            if not error:
                return True
            continue
        channel, error = _company_channel_target(cfg, cand)
        if error:
            continue
        if recovery_mode != 'same_channel':
            return True
        if idx == 0 and channel.get('model_provider') == 'aiden_gw':
            return True
        if _company_channel_success_at.get(_company_channel_key(channel), 0) > failure_at:
            return True
    return False


_CODEX_APP_DELIVERY_UNKNOWN_RE = re.compile(
    r'消息是否送达|尚未看到对应回合|无法确认原任务是否完成|'
    r'原会话记录已(?:替换|截断)|持续无法读取原会话记录',
)


_CODEX_APP_DISCONNECTED_RE = re.compile(
    r'Codex App.*(?:离线|未连接|断连|连接持续不可用|disconnected|offline)|原生(?:中继|通道|桥接).*(?:未连接|断开|超时)|'
    r'当前角色(?:长时间无响应（已超时）|执行超时)|'
    r'伴随进程(?:响应超时|连接失败)|本机伴随连接尚未就绪|等待 Codex App 伴随连接|'
    r'无法核对 Codex App 原会话状态.*消息未发送|'
    r'(?:bridge|app).*(?:disconnected|not connected|offline)', re.IGNORECASE,
)
_COMPANY_TIMEOUT_OR_GATEWAY_ERROR_RE = re.compile(
    r'timed?\s*out|timeout|bad\s+gateway|service\s+unavailable|gateway\s+timeout|'
    r'\b(?:502|503|504)\b|connection\s+(?:reset|refused|closed|aborted)|'
    r'unexpected\s+eof|代理连接提前关闭|网关不可用|连接超时|请求超时|服务暂不可用',
    re.IGNORECASE,
)
_EXTERNAL_WRITE_SHELL_RE = re.compile(
    r'(?:'
    r'\blark-cli\b[^|;&\n]*\b(?:send|reply|create|update|edit|write|delete|remove|patch|post|put|append|upload|approve|reject|comment|react|move|copy|import|revoke|add|set|close|complete|cancel|\+send|\+reply|\+create|\+update|\+delete|\+write|\+edit|\+append|\+patch|\+upload)\b|'
    r'\b(?:feishu|lark)\b[^|;&\n]*\b(?:send|post|webhook|reply)\b|'
    r'\b(?:curl|wget)\b[^|;&\n]*(?:(?:-X|--request)\s*(?:POST|PUT|PATCH|DELETE)\b|(?:^|\s)(?:-d|--data(?:-raw|-binary|-urlencode)?|-F|--form)\b)|'
    r'\bhttp\s+(?:POST|PUT|PATCH|DELETE)\b|'
    r'\bgit\s+(?:[^\n|;&]*\s)?push\b|'
    r'\b(?:adb)\b[^|;&\n]*\b(?:install|uninstall|push|reboot|monkey|backup|restore|shell\s+(?:input|am|pm|settings|svc|rm|mv|cp|mkdir|touch|echo|setprop|monkey))\b|'
    r'\b(?:bdc|dora)\b(?![^|;&\n]*\b(?:list|ls|status|info|get|show|help|--help)\b)|'
    r'\b(?:bytedcli|inf-cli)\b[^|;&\n]*(?:--yes\b|\b(?:create|update|delete|publish|deploy|submit|approve|reject|send|push|set|add|remove|enable|disable|whitelist|release|occupy|renew|apply|edit|write|patch|post|put|restart|scale|rollback)\b)|'
    r'\b(?:scp|rsync)\b[^|;&\n]*\S+@\S+:|'
    r'\bssh\b[^|;&\n]*(?:>>?|<<|\b(?:tee|rm|mv|cp|mkdir|touch|chmod|chown|sed\s+-i|systemctl|nginx|docker|kubectl|install|deploy|restart|reload|kill|pkill|rsync|scp|python|bash|sh)\b)'
    r')',
    re.IGNORECASE,
)
_INFLIGHT_TOOL_STATUSES = frozenset({
    'running', 'in_progress', 'pending', 'started', 'interrupted', 'aborted', 'incomplete', 'cancelled', 'canceled',
})
_COMPLETED_TOOL_STATUSES = frozenset({'completed', 'done', 'ok', 'success', 'succeeded', 'failed', 'error'})
_LOCAL_SAFE_TOOL_NAMES = frozenset({
    'read_file', 'view_file', 'view_file_outline', 'view_code_item', 'list_dir', 'find_by_name',
    'grep_search', 'search_files', 'glob', 'ls', 'cat', 'read', 'search', 'web_search', 'search_web',
    'edit_file', 'write_file', 'write_to_file', 'apply_patch', 'patch_file', 'create_file',
    'replace_file_content', 'multi_replace_file_content', 'str_replace_editor', 'delete_file',
    'update_plan', 'todo_write',
})
_COMMAND_TOOL_NAMES = frozenset({
    'bash', 'exec_command', 'shell', 'shell_command', 'run_command', 'write_stdin',
    'send_command_input', 'command_status', 'container.exec', 'terminal', 'commandexecution', 'command_execution',
})
_EXTERNAL_WRITE_TOOL_NAME_RE = re.compile(
    r'(?:^|_|\.)(?:send|reply|create|update|delete|remove|write|edit|patch|post|put|publish|deploy|submit|approve|reject|upload|move|copy|push|install|uninstall|click|tap|type|press|swipe|input|comment|react|revoke|occupy|release)(?:_|$)',
    re.IGNORECASE,
)
_CHROME_DEVTOOLS_WRITE_TOOL_RE = re.compile(
    r'(?:^|__|[_./-])(?:click|fill|fill_form|press_key|type_text|upload_file|handle_dialog|evaluate_script|drag|navigate_page|new_page|close_page)(?:$|[_./-])',
    re.IGNORECASE,
)
_CHROME_DEVTOOLS_READONLY_TOOL_RE = re.compile(
    r'(?:^|__|[_./-])(?:list_pages|take_snapshot|take_screenshot|list_console_messages|list_network_requests|wait_for|get_[a-z0-9_]*)(?:$|[_./-])',
    re.IGNORECASE,
)


def _is_company_fallback_eligible_error(exc, safe_error, channel):
    if compliance_sanitizer.is_privacy_compliance_error(getattr(exc, '_raw_compliance_error', exc)):
        return False
    if isinstance(exc, _ReadonlyCodexFailover):
        return False
    if _is_thread_safety_policy_error(exc) or app_server_bridge.is_payload_or_context_overflow_error(exc):
        return False
    if is_quota_exhausted_error(safe_error) or app_server_bridge.is_model_queue_or_quota_error(safe_error):
        return True
    if bool(getattr(exc, 'is_timeout', False)) or _COMPANY_TIMEOUT_OR_GATEWAY_ERROR_RE.search(safe_error):
        return True
    if channel.get('model_provider') == 'aiden_gw' and app_server_bridge.is_aiden_unavailable_error(safe_error):
        return True
    return False


def _format_reset_clock(reset_at):
    try:
        ts = float(reset_at)
    except (TypeError, ValueError):
        return ''
    if ts <= 0:
        return ''
    return time.strftime('%H:%M', time.localtime(ts))


def _record_company_channel_fallback(
    board,
    root_sid,
    role,
    *,
    from_channel,
    to_channel,
    reset_at,
    handoff_state,
    reason,
):
    from_model = from_channel.get('wire_model') or role.get('model') or from_channel.get('codex_profile') or '主通道'
    to_model = to_channel.get('wire_model') or to_channel.get('codex_profile') or '备用通道'
    reset_clock = _format_reset_clock(reset_at)
    reset_part = f'，预计 {reset_clock} 自动回切' if reset_clock else ''
    clean_reason = ' '.join(str(reason or '通道暂不可用').split())[:120]
    note = (
        f"@{role.get('mention') or role['id']} 公司渠道已自动降级：{from_model} → {to_model}"
        f"（{clean_reason}{reset_part}）。"
    )
    meta = {
        'kind': 'company_channel_fallback',
        'from_provider': from_channel.get('model_provider') or '',
        'from_model': from_model,
        'to_provider': to_channel.get('model_provider') or '',
        'to_profile': to_channel.get('codex_profile') or '',
        'to_model': to_model,
        'reset_at': float(reset_at) if reset_at else None,
        'handoff_state': handoff_state,
        'reason': clean_reason,
    }
    try:
        teams.append_ledger_entry(root_sid, 'system', note, role_id=role.get('id'), meta=meta)
        board.bump_event_seq()
    except Exception:
        _LOG.exception('Unable to record company channel fallback note for %s', root_sid)


def _extract_tool_args_dict(raw_args):
    if isinstance(raw_args, dict):
        return raw_args
    if isinstance(raw_args, str):
        text = raw_args.strip()
        if text.startswith('{'):
            try:
                parsed = json.loads(text)
                if isinstance(parsed, dict):
                    return parsed
            except Exception:
                pass
        return {'raw': text}
    return {}


def _extract_command_from_tool(args_dict, summary):
    for key in ('command', 'cmd', 'commandline', 'command_line', 'shell_command', 'CommandLine'):
        val = args_dict.get(key)
        if isinstance(val, list) and all(isinstance(x, str) for x in val):
            return ' '.join(val)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return str(summary or args_dict.get('raw') or '').strip()


def _is_external_write_command(command):
    if not command:
        return False
    return bool(_EXTERNAL_WRITE_SHELL_RE.search(str(command)))


def _is_external_write_tool(name, kind, args_dict, summary):
    low_name = str(name or '').strip().lower()
    low_kind = str(kind or '').strip().lower()
    short_name = low_name.rsplit('.', 1)[-1]
    if low_kind == 'command' or low_name in _COMMAND_TOOL_NAMES or short_name in _COMMAND_TOOL_NAMES:
        cmd = _extract_command_from_tool(args_dict, summary)
        return _is_external_write_command(cmd)
    if low_kind in {'read', 'search', 'edit'} or short_name in _LOCAL_SAFE_TOOL_NAMES:
        return False
    if 'cua_repl' in low_name or 'computer' in low_name:
        # Desktop JS is opaque: a completed call can still have clicked an external write.
        return True
    if 'chrome_isolated' in low_name:
        return False
    if 'chrome_devtools' in low_name:
        if _CHROME_DEVTOOLS_READONLY_TOOL_RE.search(low_name):
            return False
        if _CHROME_DEVTOOLS_WRITE_TOOL_RE.search(low_name):
            return True
    if low_name.startswith(('mcp__', 'mcp_', 'lark_', 'feishu_', 'adb_', 'dora_', 'byted_', 'inf_')) or low_kind == 'mcp':
        return bool(_EXTERNAL_WRITE_TOOL_NAME_RE.search(low_name))
    if _EXTERNAL_WRITE_TOOL_NAME_RE.search(short_name):
        return True
    return False


def _read_lightweight_git_status(cwd):
    if not cwd or not os.path.isdir(cwd):
        return ''
    try:
        proc = subprocess.run(
            ['git', '-C', str(cwd), 'status', '--short'],
            capture_output=True, text=True, timeout=3, check=False,
        )
    except Exception:
        return ''
    if proc.returncode != 0:
        return ''
    lines = [line.rstrip() for line in (proc.stdout or '').splitlines() if line.strip()]
    if not lines:
        return ''
    if len(lines) > 20:
        lines = lines[:20] + [f'...（共 {len(lines)} 项变更）']
    return '\n'.join(lines)


def _classify_company_fallback_progress(board, worker_sid, baseline_count, role, cwd):
    """Classify mid-step side effects into clean (A), verified_resume (B), or ambiguous_external_write (C)."""
    empty = {
        'state': 'clean',
        'actions': [],
        'ambiguous_detail': '',
        'ambiguous_reasons': [],
        'git_status_summary': '',
        'handoff_prefix': '',
    }
    if not worker_sid:
        return empty
    try:
        transcript = read_raw_host_transcript(board, worker_sid) or {}
    except Exception:
        if role.get('harness') == 'app':
            return dict(empty, state='ambiguous_external_write', ambiguous_detail='无法核验桌面 App 进展', ambiguous_reasons=['无法核验桌面 App 进展'])
        return empty
    if role.get('harness') == 'app' and 'messages' not in transcript:
        return dict(empty, state='ambiguous_external_write', ambiguous_detail='缺少桌面 App 工具回执', ambiguous_reasons=['缺少桌面 App 工具回执'])
    messages = [
        m for m in ((transcript.get('messages') or [])[max(0, int(baseline_count or 0)):])
        if isinstance(m, dict)
    ]
    if not messages:
        return empty

    actions = []
    pending_calls = {}  # call_id -> action_desc
    pending_anon = []   # list of action_desc without call_id
    ambiguous_reasons = []

    def _record_action(name, kind, raw_args, summary, *, status='', completed=None, call_id=None, track_completion=False):
        args_dict = _extract_tool_args_dict(raw_args)
        cmd_or_sum = _extract_command_from_tool(args_dict, summary) if (
            str(kind or '').lower() == 'command' or str(name or '').lower() in _COMMAND_TOOL_NAMES
        ) else str(summary or '').strip()
        desc = f'{name}: {cmd_or_sum[:100]}' if cmd_or_sum else str(name or 'tool')
        if desc not in actions:
            actions.append(desc)
        low_status = str(status or '').strip().lower()
        if completed is False or low_status in _INFLIGHT_TOOL_STATUSES:
            ambiguous_reasons.append(f'存在在途未返回的工具调用（{desc}）')
        elif track_completion and low_status not in _COMPLETED_TOOL_STATUSES:
            if call_id:
                pending_calls[str(call_id)] = desc
            else:
                pending_anon.append(desc)
        if _is_external_write_tool(name, kind, args_dict, summary):
            ambiguous_reasons.append(f'存在结果不可本地验真的外部写操作（{desc}）')

    def _complete_call(call_id=None):
        if call_id and str(call_id) in pending_calls:
            pending_calls.pop(str(call_id), None)
        elif pending_anon:
            pending_anon.pop(0)
        elif not call_id and pending_calls:
            first_key = next(iter(pending_calls))
            pending_calls.pop(first_key, None)

    for msg in messages:
        mtype = str(msg.get('type') or '').strip().lower()
        mrole = str(msg.get('role') or '').strip().lower()
        if mtype in {'tool_result', 'function_call_output', 'custom_tool_call_output', 'commandexecutionoutput', 'tool_output'} or mrole == 'tool':
            _complete_call(msg.get('call_id') or msg.get('tool_call_id') or msg.get('id'))
            continue
        if mtype in {'tool_call', 'function_call', 'custom_tool_call', 'commandexecution', 'command_execution', 'mcp_tool_call'} or mrole == 'tool_call':
            name = msg.get('name') or msg.get('tool') or ('commandExecution' if 'command' in mtype else mtype)
            kind = msg.get('kind') or ('command' if 'command' in mtype else '')
            raw_args = msg.get('arguments') or msg.get('args') or msg.get('input') or msg.get('command')
            summary = msg.get('summary') or (msg.get('command') if isinstance(msg.get('command'), str) else '')
            has_inline_result = any(k in msg and msg[k] is not None for k in ('output', 'result', 'exit_code'))
            status = msg.get('status') or ('completed' if has_inline_result else '')
            _record_action(
                name, kind, raw_args, summary,
                status=status,
                completed=msg.get('completed'),
                call_id=msg.get('call_id') or msg.get('id'),
                track_completion=not has_inline_result,
            )
            continue

        for step in (msg.get('tool_steps') or ()):
            if not isinstance(step, dict):
                continue
            _record_action(
                step.get('name') or 'tool',
                step.get('kind') or '',
                step.get('args') or step.get('input') or step.get('arguments'),
                step.get('summary') or '',
                status=step.get('status') or '',
                completed=step.get('completed'),
                call_id=step.get('call_id') or step.get('id'),
                track_completion=False,
            )

        for tc in (msg.get('tool_calls') or ()):
            if not isinstance(tc, dict):
                continue
            fn = tc.get('function') if isinstance(tc.get('function'), dict) else {}
            name = fn.get('name') or tc.get('name') or 'tool'
            raw_args = fn.get('arguments') or tc.get('arguments') or tc.get('args') or tc.get('input')
            _record_action(
                name, tc.get('kind') or '', raw_args, tc.get('summary') or '',
                status=tc.get('status') or '',
                completed=tc.get('completed'),
                call_id=tc.get('id') or tc.get('call_id'),
                track_completion=True,
            )

        content = msg.get('content')
        if isinstance(content, list):
            for block in content:
                if not isinstance(block, dict):
                    continue
                btype = str(block.get('type') or '').strip().lower()
                if btype in {'tool_use', 'tool_call', 'function_call', 'commandexecution'}:
                    _record_action(
                        block.get('name') or btype,
                        block.get('kind') or ('command' if 'command' in btype else ''),
                        block.get('input') or block.get('arguments') or block.get('args'),
                        block.get('summary') or '',
                        status=block.get('status') or '',
                        completed=block.get('completed'),
                        call_id=block.get('id') or block.get('call_id'),
                        track_completion=True,
                    )
                elif btype in {'tool_result', 'function_call_output'}:
                    _complete_call(block.get('tool_use_id') or block.get('call_id') or block.get('id'))

    for desc in list(pending_calls.values()) + pending_anon:
        ambiguous_reasons.append(f'存在在途未返回的工具调用（{desc}）')

    if not actions:
        return empty

    if ambiguous_reasons:
        return {
            'state': 'ambiguous_external_write',
            'actions': actions[:12],
            'ambiguous_detail': ambiguous_reasons[0],
            'ambiguous_reasons': list(dict.fromkeys(ambiguous_reasons))[:8],
            'git_status_summary': '',
            'handoff_prefix': '',
        }

    git_summary = _read_lightweight_git_status(cwd)
    action_lines = '\n'.join(f'- {item}' for item in actions[:12])
    prefix_parts = [
        '【公司渠道降级续跑交接】前序通道已执行以下已确认动作，请先核对当前工作区与文件最新状态，切勿重复已落地改动，仅补齐未完成项。',
        f'已执行动作：\n{action_lines}',
    ]
    if git_summary:
        prefix_parts.append(f'当前工作区变更（git status --short）：\n{git_summary}')
    return {
        'state': 'verified_resume',
        'actions': actions[:12],
        'ambiguous_detail': '',
        'ambiguous_reasons': [],
        'git_status_summary': git_summary,
        'handoff_prefix': '\n'.join(prefix_parts),
    }


def _attach_failed_worker_context(exc, worker_sid, baseline_count, cwd):
    if not worker_sid:
        return
    for attr, val in (
        ('_failed_worker_sid', worker_sid),
        ('_failed_baseline_count', baseline_count),
        ('_failed_cwd', cwd),
    ):
        try:
            setattr(exc, attr, val)
        except Exception:
            pass


def _company_step_route_options(team_cfg, role):
    if not teams.is_company_only_team(team_cfg):
        return {}
    profile = app_server_bridge.resolve_codex_profile(role.get('codex_profile')) or {}
    return dict(team_cfg=team_cfg, company_only=True, profile_provider=profile.get('model_provider') or '')


def _normalize_codex_model_effort(board, model, effort, *, role=None, model_provider=None, codex_profile=None):
    role = dict(role or {})
    if model_provider:
        role['model_provider'] = model_provider
    if codex_profile:
        role['codex_profile'] = codex_profile
    if _custom_codex_channel(role, model):
        return model or '', effort or None
    if not model and not effort:
        return None, None
    explicit_provider, wire_model = app_server_bridge.parse_model_spec(model)
    if explicit_provider == app_server_bridge.AIDEN_GW_PROVIDER and wire_model:
        model = f"{app_server_bridge.AIDEN_GW_PROVIDER}/{wire_model}"
        if not effort or effort not in {'low', 'medium', 'high', 'xhigh', 'max'}:
            effort = 'medium'
        return model, effort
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


def _step_dispatch_intent(board, root_sid, role, instruction_text, root_req_id, *, is_entry):
    entry_intent = None
    if is_entry:
        _, entry_intent = hook_protocol.resolve_user_input(
            board, {'dispatch_request_id': root_req_id}, host_root=root_sid, raw_prompt_text='',
        )
    input_kind = entry_intent['input_kind'] if entry_intent else 'team_internal'
    user_input = input_kind == 'human'
    return {
        'intent_text': entry_intent['raw_text'] if entry_intent and input_kind in {'human', 'scheduled'} else instruction_text,
        'input_kind': input_kind,
        'intent_source': 'schedule' if input_kind == 'scheduled' else 'team',
        'quote': True if entry_intent and entry_intent['quote_present'] else None,
        'team_meta': {'user_input': user_input, 'role_id': role['id'], 'root_session_id': root_sid},
    }


def _team_dispatch_spec(root_sid, role, clean_prompt, image_paths, intent):
    return {
        'provider': role['host'], 'clean_prompt': clean_prompt, 'image_paths': image_paths,
        'intent_source': 'team', 'input_kind': 'team_internal',
        'team_meta': {'user_input': False, 'role_id': role['id'], 'root_session_id': root_sid},
        **(intent or {}),
    }


_NATIVE_UUID_RE = re.compile(r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$', re.IGNORECASE)


def _find_native_worker_artifact(provider: str, native_id: str) -> tuple[bool, str | None]:
    """Check whether a team worker's underlying native conversation still exists on disk."""
    if not native_id:
        return False, None
    home = Path.home()
    if provider == 'antigravity':
        brain_dir = home / '.gemini' / 'antigravity' / 'brain' / native_id
        logs_dir = brain_dir / '.system_generated' / 'logs'
        for name in ('transcript.jsonl', 'transcript_full.jsonl'):
            tpath = logs_dir / name
            if tpath.is_file():
                return True, str(tpath)
        pb_path = home / '.gemini' / 'antigravity' / 'conversations' / f'{native_id}.pb'
        if pb_path.is_file():
            return True, None
        return False, None
    if provider == 'codex':
        sessions_root = home / '.codex' / 'sessions'
        if sessions_root.is_dir():
            for suffix in ('.jsonl', '.jsonl.zst'):
                hit = next(sessions_root.rglob(f'*{native_id}{suffix}'), None)
                if hit is not None and hit.is_file():
                    return True, str(hit)
        return False, None
    if provider == 'claude':
        projects_root = home / '.claude' / 'projects'
        if projects_root.is_dir():
            hit = next(projects_root.rglob(f'{native_id}.jsonl'), None)
            if hit is not None and hit.is_file():
                return True, str(hit)
        return False, None
    return False, None


def _ensure_existing_worker_registered(board, root_sid, role, cwd, existing_worker):
    """Ensure a persisted team worker is registered in `board.sessions` before resuming.

    If an older hidden worker aged out of `board.sessions` (e.g. after a restart or eviction)
    but its native conversation still exists on disk, rehydrate it in `board.sessions` so resume
    succeeds seamlessly. If the native conversation is gone from disk, return `None` so the
    caller cleanly rotates to a fresh worker session instead of failing with `任务未被看板收录`.
    """
    if not isinstance(existing_worker, dict):
        return existing_worker
    worker_sid = existing_worker.get('worker_session_id')
    if not worker_sid:
        return None
    provider = str(existing_worker.get('provider') or role.get('host') or '').strip().lower()
    native_id = str(existing_worker.get('native_session_id') or worker_sid).strip()
    with board.lock:
        in_board = worker_sid in (getattr(board, 'sessions', None) or {})
        existing_task = dict((getattr(board, 'sessions', None) or {}).get(worker_sid) or {}) if in_board else None
    if in_board:
        if (
            provider == 'antigravity'
            and _NATIVE_UUID_RE.fullmatch(native_id)
            and (Path.home() / '.gemini' / 'antigravity' / 'brain').is_dir()
            and (existing_worker.get('cursor_seq') or existing_task.get('observed_by_board'))
        ):
            exists, _ = _find_native_worker_artifact('antigravity', native_id)
            if not exists:
                _LOG.info(
                    'Persisted Antigravity worker %s (%s/%s) for %s has no native transcript on disk; rotating to fresh session',
                    worker_sid, native_id, role.get('id'), root_sid,
                )
                return None
        return existing_worker

    if provider not in {'antigravity', 'codex', 'claude'}:
        return existing_worker

    exists, artifact_path = _find_native_worker_artifact(provider, native_id)
    if not exists:
        _LOG.info(
            'Persisted worker %s (%s/%s) for %s is missing from board and disk; rotating to fresh session',
            worker_sid, provider, role.get('id'), root_sid,
        )
        return None

    now = time.time()
    entry = {
        'session_id': worker_sid,
        'provider': provider,
        'native_session_id': native_id,
        'title': role.get('name') or role.get('id') or '协同角色',
        'cwd': cwd or '',
        'project_name': Path(cwd).name if cwd else '本地任务',
        'created_at': existing_worker.get('created_at') or now,
        'updated_at': existing_worker.get('updated_at') or now,
        'last_activity_at': existing_worker.get('updated_at') or now,
        'status': 'completed',
        'status_pending': False,
        'created_by_board': True,
        'observed_by_board': True,
        'is_team_worker': True,
        'origin': 'board',
    }
    with board.lock:
        sessions = getattr(board, 'sessions', None)
        if isinstance(sessions, dict) and worker_sid not in sessions:
            sessions[worker_sid] = entry
        if provider == 'antigravity' and artifact_path:
            transcripts = getattr(board, 'antigravity_transcripts', None)
            if isinstance(transcripts, dict):
                transcripts.setdefault(worker_sid, artifact_path)
        elif provider == 'codex' and artifact_path:
            rollouts = getattr(board, 'rollout_paths', None)
            if isinstance(rollouts, dict):
                rollouts.setdefault(worker_sid, Path(artifact_path))
    try:
        persist_observed(board)
    except Exception:
        pass
    _LOG.info(
        'Rehydrated missing team worker %s (%s/%s) into board.sessions for %s',
        worker_sid, provider, role.get('id'), root_sid,
    )
    return existing_worker


def _cli_browser_tools_guidance(has_mcp: bool) -> str:
    if has_mcp:
        return (
            '<tower-cli-browser-tools>\n'
            '当前运行在独立 Codex CLI 模式，严禁调用依赖桌面端的 node_repl / cua 浏览器工具。\n'
            '- 需复用用户已登录 Mac Chrome（如内网 SSO 控制台、WebShell、Netlink、飞书网页）时，使用 chrome_devtools 工具（list_pages / select_page / take_snapshot / take_screenshot / click / fill 等）；若报 Could not find DevToolsActivePort，直接告知用户在 Chrome 新标签页打开 chrome://inspect/#remote-debugging 勾选启用远程调试并允许连接弹窗，严禁冒充或编造结果。\n'
            '- 需零干扰验收本地/公开页面并截图保存到工作区 .ui-audit/ 时，使用 chrome_isolated 工具。\n'
            '</tower-cli-browser-tools>'
        )
    return (
        '<tower-cli-browser-tools>\n'
        '当前运行在独立 Codex CLI 模式，本机未发现 chrome-devtools-mcp，无法直接复用用户已登录 Mac Chrome（严禁调用桌面端 node_repl / cua）；无头页面核验可用独立临时目录脚本完成。\n'
        '</tower-cli-browser-tools>'
    )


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
    dispatch_intent=None,
    team_cfg=None,
    on_before_turn_start=None,
    is_coordinator=False,
):
    bind_role_id = binding_role_id or role['id']
    read_only = role.get('permission_mode') == 'read_only' or bool(role.get('coordinator_delegate_only'))
    model, effort = codex_options if codex_options is not None else _normalize_codex_model_effort(
        board, role.get('model') or None, role.get('effort') or None, role=role,
    )
    channel_options = _codex_channel_options(role)
    effective_harness = harness_override or role.get('harness') or 'auto'
    company_only_team = teams.is_company_only_team(team_cfg)
    company_operator_app = company_only_team and teams.is_company_operator_app_exempt(
        team_cfg, role, harness_override=harness_override,
    )
    want_app = effective_harness == 'app' and not _custom_codex_channel(role, model) and (
        not company_only_team or company_operator_app
    )
    if want_app and (
        app_server_bridge.parse_model_spec(model)[0] == app_server_bridge.AIDEN_GW_PROVIDER
        or app_server_bridge.resolve_model_provider(model) == app_server_bridge.AIDEN_GW_PROVIDER
    ):
        want_app = False
    app_ready = False
    if want_app and not codex_app_runs_unattended():
        if company_operator_app:
            raise _HarnessUnavailablePause(
                role=role, host='codex', reason='Codex App 未配置免审批完全访问', can_fallback_cli=False,
            )
        if role.get('fallback_channels') or not resolve_codex_cli():
            raise _HarnessUnavailablePause(role=role, host='codex', reason='Codex App 未配置免审批完全访问',
                                           can_fallback_cli=False)
        # The desktop App would stop at its first sandboxed command for an approval the board cannot
        # see, then time out with no output. Run the step approval-free on the Codex CLI instead.
        _LOG.warning('Codex App does not run unattended (config.toml approval_policy/sandbox_mode); '
                     'role %s runs on the Codex CLI', role.get('id'))
        want_app = False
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
                can_fallback_cli=not company_only_team and bool(resolve_codex_cli()),
            )

    if company_only_team and not app_ready:
        channel, error = _company_channel_target(team_cfg, dict(role, model=model or role.get("model") or ""))
        if error:
            raise _company_pause(team_cfg, role, error)

    enable_browser_mcp = (not app_ready) and (not read_only) and teams.is_operator_role(role)
    if enable_browser_mcp:
        resolver = getattr(app_server_bridge, 'resolve_chrome_devtools_mcp', None)
        has_mcp = bool(resolver()) if callable(resolver) else False
        guidance = _cli_browser_tools_guidance(has_mcp)
        if guidance and '<tower-cli-browser-tools>' not in str(full_prompt or ''):
            full_prompt = f'{full_prompt}\n\n{guidance}' if full_prompt else guidance

    req_id = f"team_{uuid.uuid4().hex[:16]}"
    prompt_with_imgs = with_reply_language(image_prompt(full_prompt, image_paths or []))
    intent = _team_dispatch_spec(root_sid, role, clean_prompt, image_paths, dispatch_intent)
    intent['request_id'] = req_id
    worker_sid = (existing_worker or {}).get('worker_session_id')

    if not worker_sid:
        project_id = None
        project_dir = cwd
        if claude_launch.is_managed_worktree_path(cwd):
            from tatai.web.handlers.worktree import bound_worktree
            record = bound_worktree(board, root_sid)
            project_dir = record['repo_root'] if record else project_groups._git_root(cwd)
            if claude_launch.is_managed_worktree_path(project_dir):
                project_dir = None
        if project_dir:
            if app_ready:
                project_id = codex_project_for(project_dir)
            else:
                try:
                    project_id = codex_project_for(project_dir)
                except Exception:
                    project_id = None
        start_params = {'cwd': cwd}
        if project_id:
            start_params['projectId'] = project_id
        if model:
            start_params['model'] = model
        codex_worker_title = _format_worker_app_title(
            board, root_sid, role, binding_role_id=bind_role_id, fallback_prompt=clean_prompt, max_len=120,
        )
        if app_ready:
            # Name the thread right away: that persists its rollout so the desktop App can load and run it.
            try:
                thread = start_named_thread(start_params, codex_worker_title)
            except BridgeError as exc:
                raise RuntimeError(str(exc)) from exc
            worker_sid = thread.get('id')
            thread_path = thread.get('path') if isinstance(thread.get('path'), str) else None
            if not isinstance(worker_sid, str) or not SESSION_ID_RE.fullmatch(f'{worker_sid}.jsonl'):
                raise RuntimeError('Codex 未返回有效会话 ID')
            now = time.time()
            with board.lock:
                board.sessions[worker_sid] = {
                    'session_id': worker_sid,
                    'provider': 'codex',
                    'title': codex_worker_title,
                    'created_at': now,
                    'updated_at': now,
                    'last_activity_at': now,
                    'status': 'running',
                    'prompt_at': now,
                    'project_name': Path(project_dir).name if project_dir else '本地任务',
                    'cwd': cwd,
                    'created_by_board': True,
                    'observed_by_board': True,
                    'is_team_worker': True,
                    'team_role_id': bind_role_id,
                    'status_pending': False,
                    'origin': 'app',
                    'endpoint': 'codex_app',
                }
            teams.bind_worker_session(root_sid, bind_role_id, worker_sid, 'codex', worker_sid, app_model=model or None)
            baseline_count = 0
            if thread_path:
                with board.lock:
                    board.rollout_paths[worker_sid] = thread_path
            bridge = AppNativeBridge(
                worker_sid,
                prompt_with_imgs,
                board.update_followup,
                thread_path or board.rollout_paths.get(worker_sid),
                paths.DATA_DIR / 'companion.log',
                model=model,
                effort=effort,
                request_id=req_id,
            )
            with board.lock:
                board.followups[worker_sid] = {
                    'provider': 'codex',
                    'internal_team_step': True,
                    'team_role_id': bind_role_id,
                    'status': 'starting',
                    'error': None,
                    'updated_at': now,
                    'submitted_at': now,
                    'client_request_id': req_id,
                    'original_prompt': clean_prompt,
                    'bridge': bridge,
                }
            register_followup_intent(board, worker_sid, intent, prompt_with_imgs)
            if on_before_turn_start is not None:
                on_before_turn_start(worker_sid, 'app')
            bridge.start()
            return worker_sid, baseline_count, 'app'

        perms = board_permissions(board)
        approvals = board_approvals(board)
        # Team workers never stop for a human approval: the board's interactive tier does not apply here.
        tier = TIER_TURBO
        bridge = runtime_bridge.call_with_control(AppServerBridge,
            None,
            prompt_with_imgs,
            board.update_followup,
            paths.DATA_DIR / 'companion.log',
            model=model,
            effort=effort,
            lane='priority' if is_coordinator else 'worker',
            start_params=start_params,
            cwd=cwd,
            read_only=read_only,
            clean_prompt=clean_prompt,
            permission_tier=tier,
            approval_store=approvals,
            endpoint='codex_cli',
            ticket_ttl=perms.ttl_for('codex_cli'),
            workspace_roots=[cwd] if cwd else (),
            thread_name=codex_worker_title,
            team_root_session_id=root_sid,
            team_role_id=role['id'],
            team_role_mention=role.get('mention') or role['id'],
            enable_browser_mcp=enable_browser_mcp,
            **channel_options,
        )
        bridge.start()
        if not app_server_bridge.wait_for_bridge_thread_ready(bridge, startup_timeout=40) or bridge.start_error:
            raise RuntimeError(bridge.start_error or 'Codex 创建子会话超时')
        worker_sid = bridge.task_id
        now = time.time()
        with board.lock:
            board.sessions[worker_sid] = {
                'session_id': worker_sid,
                'provider': 'codex',
                'title': codex_worker_title,
                'created_at': now,
                'updated_at': now,
                'last_activity_at': now,
                'status': 'running',
                'prompt_at': now,
                'project_name': Path(project_dir).name if project_dir else '本地任务',
                'cwd': cwd,
                'created_by_board': True,
                'observed_by_board': True,
                'is_team_worker': True,
                'team_role_id': bind_role_id,
                'status_pending': False,
                'origin': 'board',
                'endpoint': 'codex_cli',
            }
            board.followups[worker_sid] = {
                'provider': 'codex',
                'internal_team_step': True,
                'team_role_id': bind_role_id,
                'status': 'running',
                'error': None,
                'updated_at': now,
                'submitted_at': now,
                'client_request_id': req_id,
                'original_prompt': clean_prompt,
                'bridge': bridge,
            }
        teams.bind_worker_session(root_sid, bind_role_id, worker_sid, 'codex', worker_sid, app_model=model or None)
        register_followup_intent(board, worker_sid, intent, prompt_with_imgs)
        if on_before_turn_start is not None:
            on_before_turn_start(worker_sid, 'cli')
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
                wtask.update(status='running', worker_status='running', status_pending=False, updated_at=now,
                             team_role_id=bind_role_id)
                if worker_sid != root_sid or not wtask.get('_active_background_turn_kind'):
                    wtask['last_activity_at'] = now
            board.followups[worker_sid] = {
                'provider': 'codex',
                'internal_team_step': True,
                'team_role_id': bind_role_id,
                'status': 'starting',
                'error': None,
                'updated_at': now,
                'submitted_at': now,
                'client_request_id': req_id,
                'original_prompt': clean_prompt,
                'bridge': bridge,
            }
        register_followup_intent(board, worker_sid, intent, prompt_with_imgs)
        bridge.start()
        return worker_sid, baseline_count, 'app'

    with board.lock:
        wtask = board.sessions.get(worker_sid)
        if wtask:
            wtask['worker_status'] = 'running'
            wtask['team_role_id'] = bind_role_id
    prompt_with_imgs = cli_dispatch_prompt(board, 'codex', worker_sid, prompt_with_imgs, req_id)
    register_followup_intent(board, worker_sid, intent, prompt_with_imgs)
    with identity.team_runner_identity(team_root_session_id=root_sid, team_role_id=role['id'],
                                       team_role_mention=role['mention']):
        runtime_bridge.call_with_control(
            launch_codex_followup,
            board,
            worker_sid,
            clean_prompt=clean_prompt,
            cwd=cwd,
            effort=effort,
            lane='priority' if is_coordinator else 'worker',
            image_paths=image_paths or [],
            model=model,
            prompt=prompt_with_imgs,
            read_only=read_only,
            request_id=req_id,
            stage=None,
            enable_browser_mcp=enable_browser_mcp,
            **channel_options,
        )
    with board.lock:
        followup = board.followups.get(worker_sid)
        if isinstance(followup, dict):
            followup['team_role_id'] = bind_role_id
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
    dispatch_intent=None,
):
    if cwd and not claude_launch.is_trusted(cwd) and not claude_launch.auto_trust_folder(cwd):
        raise RuntimeError(f'Claude 只能在个人目录下的项目中运行：{cwd}')
    bind_role_id = binding_role_id or role['id']
    read_only = role.get('permission_mode') == 'read_only' or bool(role.get('coordinator_delegate_only'))
    workflow_read_only = bool(role.get('workflow_read_only'))
    # Read-only team roles (reviewers, researchers) and delegate-only top-level coordinators keep a
    # vetted Bash for git diff / status / tests instead of losing the shell entirely; file-writing
    # tools and mutating/remote shell commands stay blocked.
    read_only_shell = read_only and not workflow_read_only
    read_only_shell_denied_message = (
        cli_turn_runner.COORDINATOR_DELEGATE_ONLY_DENIED if role.get('coordinator_delegate_only') else None
    )
    model = role.get('model') or None
    effort = role.get('effort') or None
    try:
        cli_turn_runner.validate_model_effort('claude', model, effort)
    except ValueError:
        model, effort = None, None
    req_id = f"team_{uuid.uuid4().hex[:16]}"
    prompt_with_imgs = with_reply_language(image_prompt(full_prompt, image_paths or [], tool='Read'))
    intent = _team_dispatch_spec(root_sid, role, clean_prompt, image_paths, dispatch_intent)
    intent['request_id'] = req_id
    worker_sid = (existing_worker or {}).get('worker_session_id')

    if not worker_sid:
        native = str(uuid.uuid4())
        worker_sid = session_hosts.register('claude', native, cwd)
        teams.bind_worker_session(root_sid, bind_role_id, worker_sid, 'claude', native)
        perms = board_permissions(board)
        approvals = board_approvals(board)
        # Read-only roles get automatic allow/deny for a vetted Bash; every other team worker runs approval-free.
        tier = TIER_ASK if (workflow_read_only or read_only_shell) else TIER_TURBO
        use_stdio = (tier != TIER_TURBO) or perms.configured

        def workflow_tool_denial(sid, native_id, tool_name, tool_input):
            return hook_bridge.runner_read_only_denial(board, sid, 'claude', native_id or native, tool_name, tool_input)

        claude_worker_title = _format_worker_app_title(
            board, root_sid, role, binding_role_id=bind_role_id, fallback_prompt=clean_prompt, max_len=100,
        )
        cmd = runtime_bridge.call_with_control(cli_turn_runner.build_claude_command,
            cwd,
            prompt_with_imgs,
            mode='new',
            target_native_id=native,
            title=claude_worker_title,
            model=model,
            effort=effort,
            read_only=read_only,
            readable=readable_upload_paths(image_paths),
            upload_dirs=[paths.UPLOADS_DIR / root_sid],
            usage_path=paths.CLAUDE_USAGE_PATH,
            permission_tier=tier,
            stdio_control=use_stdio,
            workflow_read_only=workflow_read_only,
            read_only_shell=read_only_shell,
            deny_subagents=True,
        )
        now = time.time()
        turn_id = f'claude-team-{native[:8]}'
        runner = cli_turn_runner.CliTurnRunner(
            'claude',
            root_session_id=worker_sid,
            cwd=cwd,
            command=cmd,
            env=cli_turn_runner.clean_cli_env(provider='claude', root_session_id=worker_sid,
                                             team_root_session_id=root_sid, team_role_id=role['id'],
                                             team_role_mention=role['mention'],
                                             data_dir=paths.DATA_DIR, port=paths.PORT),
            target_native_id=native,
            clean_prompt=clean_prompt,
            turn_id=turn_id,
            data_dir=paths.DATA_DIR,
            on_change=board.update_followup,
            prompt=prompt_with_imgs if use_stdio else None,
            read_only=read_only,
            read_only_tool_denial=workflow_tool_denial if workflow_read_only else None,
            read_only_shell=read_only_shell,
            read_only_shell_denied_message=read_only_shell_denied_message,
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
                'title': claude_worker_title,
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
                'team_role_id': bind_role_id,
                'origin': 'board',
                'endpoint': 'claude_cli',
            }
            board.followups[worker_sid] = {
                'provider': 'claude',
                'internal_team_step': True,
                'team_role_id': bind_role_id,
                'status': 'running',
                'error': None,
                'updated_at': now,
                'submitted_at': now,
                'client_request_id': req_id,
                'original_prompt': clean_prompt,
                'bridge': runner,
            }
        register_followup_intent(board, worker_sid, intent, prompt_with_imgs)
        runner.start()
        return worker_sid, 0, 'cli'

    baseline_count = len(read_raw_host_transcript(board, worker_sid).get('messages') or [])
    with board.lock:
        wtask = board.sessions.get(worker_sid)
        if wtask:
            wtask['worker_status'] = 'running'
            wtask['team_role_id'] = bind_role_id
        wtask_copy = dict(wtask or {})
    native = wtask_copy.get('native_session_id') or (existing_worker or {}).get('native_session_id') or worker_sid
    prompt_with_imgs = cli_dispatch_prompt(board, 'claude', worker_sid, prompt_with_imgs, req_id)
    register_followup_intent(board, worker_sid, intent, prompt_with_imgs)
    with identity.team_runner_identity(team_root_session_id=root_sid, team_role_id=role['id'],
                                       team_role_mention=role['mention']):
        runtime_bridge.call_with_control(
            launch_claude_followup,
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
            read_only_shell=read_only_shell,
            read_only_shell_denied_message=read_only_shell_denied_message,
        )
    with board.lock:
        followup = board.followups.get(worker_sid)
        if isinstance(followup, dict):
            followup['team_role_id'] = bind_role_id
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
    archive_mode=None,
    is_coordinator=False,
    team_mode='dynamic',
    scope_paths=None,
    dispatch_intent=None,
    allow_auto_deploy=True,
):
    from tatai.web.handlers.worktree import antigravity_worktree_prompt, bound_worktree

    bind_role_id = binding_role_id or role['id']
    team_permission_mode = role.get('permission_mode') or 'write'
    team_action_mode = role.get('action_mode') or ''
    norm_review_scope = (
        teams.normalize_delegate_scope(scope_paths)
        if team_action_mode == 'review' and scope_paths
        else []
    )
    read_only = team_permission_mode == 'read_only' or bool(role.get('coordinator_delegate_only'))
    workflow_read_only = bool(role.get('workflow_read_only'))
    allow_auto_deploy = bool(allow_auto_deploy and is_coordinator and not workflow_read_only)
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
    intent = _team_dispatch_spec(root_sid, role, clean_prompt, image_paths, dispatch_intent)
    intent['request_id'] = req_id
    record = bound_worktree(board, root_sid) if use_app else None
    worker_sid = (existing_worker or {}).get('worker_session_id')
    team_role_spec = {
        'id': role['id'],
        'mention': role.get('mention') or '',
        'name': role.get('name') or '',
        'host': role.get('host') or '',
        'model': role.get('model') or '',
    }

    if not worker_sid:
        launch_id = str(uuid.uuid4())
        agy_app_title = _format_worker_app_title(
            board, root_sid, role, binding_role_id=bind_role_id,
            fallback_prompt=clean_prompt, max_len=80, sanitize_for_antigravity=True,
        )
        agy_display_title = agy_app_title or _format_worker_app_title(
            board, root_sid, role, binding_role_id=bind_role_id, fallback_prompt=clean_prompt, max_len=80,
        )
        if use_app:
            project_id = resolve_project_id_for_cwd(record['repo_root']) if record else None
            if record and not project_id:
                raise _HarnessUnavailablePause(
                    role=role, host='antigravity',
                    reason='Antigravity 桌面端未找到主仓的已注册项目',
                    can_fallback_cli=cli_available,
                )
            prefix = f'请在工作目录 {cwd} 下处理以下任务：\n\n' if cwd else ''
            launch_req_id = 'launch_' + launch_id.replace('-', '')
            delivery_prompt = prefix + prompt_with_imgs
            if not teams.is_operator_role(role):
                delivery_prompt = antigravity_worktree_prompt(
                    delivery_prompt, record, board=board, allow_auto_merge=allow_auto_deploy,
                    allow_auto_deploy=allow_auto_deploy,
                )
            envelope = antigravity_queue.delivery_text(delivery_prompt, request_id=launch_req_id)
            excluded_conv_ids = excluded_launch_conv_ids(
                launch_id=launch_id,
                root_session_id=root_sid,
                texts=(envelope, full_prompt, clean_prompt),
            )
            with board.lock:
                antigravity_launches(board)[launch_id] = {
                    'session_id': None,
                    'cwd': cwd,
                    'images': [str(p) for p in (image_paths or [])],
                    'created_at': time.time(),
                    'title': agy_display_title,
                    'prompt': clean_prompt,
                    'launch_req_id': launch_req_id,
                    'transport': 'app_sidecar',
                    'is_team_worker': True,
                    'team_root_session_id': root_sid,
                    'team_role_id': bind_role_id,
                    'team_is_coordinator': bool(is_coordinator),
                    'team_archive_mode': archive_mode,
                    'team_permission_mode': team_permission_mode,
                    'team_action_mode': team_action_mode,
                    **({'team_review_scope': norm_review_scope} if norm_review_scope else {}),
                    'team_mode': team_mode,
                    **({'team_read_only': True} if read_only else {}),
                    'team_role_spec': dict(team_role_spec, harness='app'),
                    'excluded_conv_ids': excluded_conv_ids,
                    **({'model': model} if model else {}),
                }
            register_followup_intent(board, None, dict(intent, request_id=launch_req_id), envelope)
            sidecar.register_launch_request(launch_req_id, launch_id)
            if direct:
                result = run_direct_agentapi_job(
                    {
                        'job_id': 'direct_' + launch_id[:8],
                        'kind': 'new_conversation',
                        'prompt': envelope,
                        'model': model,
                        **({'title': agy_app_title} if agy_app_title else {}),
                        'cwd': record['repo_root'] if record else cwd,
                        **({'project_id': project_id} if project_id else {}),
                        'launch_id': launch_id,
                        'launch_req_id': launch_req_id,
                        'root_session_id': root_sid,
                        'exclude_ids': sorted(excluded_conv_ids),
                    },
                    timeout=15.0,
                )
                done = True
            else:
                job = sidecar.enqueue(
                    'new_conversation',
                    prompt=envelope,
                    model=model,
                    title=agy_app_title,
                    launch_id=launch_id,
                    launch_req_id=launch_req_id,
                    exclude_ids=sorted(excluded_conv_ids),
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
            with board.lock:
                bound_sid = (antigravity_launches(board).get(launch_id) or {}).get('session_id')
            if not result.get('ok'):
                if not bound_sid and result.get('returncode') == 124:
                    for _ in range(10):
                        time.sleep(0.1)
                        with board.lock:
                            bound_sid = (antigravity_launches(board).get(launch_id) or {}).get('session_id')
                        if bound_sid:
                            break
                if not bound_sid:
                    err = (result.get('stderr') or result.get('stdout') or 'agentapi error').strip()[:240]
                    raise RuntimeError('Antigravity 创建子会话失败：' + err)
            # Prefer the authoritative PreInvocation hook binding over regex-parsed stdout UUIDs,
            # because echoed prompts can contain `root_sid`, `launch_id`, or user-mentioned UUIDs.
            for _ in range(10):
                if bound_sid:
                    break
                time.sleep(0.3)
                with board.lock:
                    bound_sid = (antigravity_launches(board).get(launch_id) or {}).get('session_id')
            conv_id = result.get('conversation_id')
            if (
                not bound_sid
                and isinstance(conv_id, str)
                and UUID_TEXT.fullmatch(conv_id.lower())
                and conv_id.lower() not in excluded_conv_ids
            ):
                bound_sid = _bind_antigravity_app_launch(board, launch_id, conv_id.lower(), authoritative=False)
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
                    bound_task['team_role_id'] = bind_role_id
                followup = board.followups.get(bound_sid)
                if isinstance(followup, dict):
                    followup['team_role_id'] = bind_role_id
                safe_conv = conv_id.lower() if isinstance(conv_id, str) and conv_id.lower() not in excluded_conv_ids else None
                native_id = (bound_task or {}).get('native_session_id') or safe_conv
            teams.bind_worker_session(root_sid, bind_role_id, bound_sid, 'antigravity', native_id, app_model=model)
            return bound_sid, 0, 'app'

        extra_dirs = [paths.UPLOADS_DIR / root_sid] if image_paths else []
        turn_id = f'agy-team-{launch_id[:8]}'
        bound_holder = {'sid': None}

        def _bind_agy(native_id, active_runner):
            if not isinstance(native_id, str) or native_id.lower() == launch_id.lower():
                return
            native_id = native_id.lower()
            sid = session_hosts.register('antigravity', native_id, cwd)
            bound_holder['sid'] = sid
            now = time.time()
            with board.lock:
                active_runner.root_session_id = sid
                linfo = antigravity_launches(board).get(launch_id)
                if isinstance(linfo, dict):
                    linfo['session_id'] = sid
                    linfo['bound_authoritative'] = True
                existing = board.sessions.get(sid) or {}
                board.sessions[sid] = {
                    **existing,
                    'session_id': sid,
                    'provider': 'antigravity',
                    'native_session_id': native_id,
                    'title': existing.get('title') or agy_display_title,
                    'cwd': cwd,
                    'project_name': Path(cwd).name if cwd else '本地任务',
                    'created_at': existing.get('created_at') or now,
                    'updated_at': now,
                    'last_activity_at': now,
                    'prompt_at': existing.get('prompt_at') or now,
                    'turn_started_at': existing.get('turn_started_at') or now,
                    'turn_id': turn_id,
                    'launch_id': launch_id,
                    'status': 'running',
                    'status_pending': False,
                    'created_by_board': True,
                    'observed_by_board': True,
                    'is_team_worker': True,
                    'team_role_id': bind_role_id,
                    'origin': 'board',
                    'endpoint': 'antigravity_cli',
                }
                board.followups[sid] = {
                    'provider': 'antigravity',
                    'internal_team_step': True,
                    'team_role_id': bind_role_id,
                    'status': 'running',
                    'error': None,
                    'updated_at': now,
                    'submitted_at': now,
                    'original_prompt': clean_prompt,
                    'bridge': active_runner,
                }
            persist_observed(board)
            teams.bind_worker_session(root_sid, bind_role_id, sid, 'antigravity', native_id)

        prompt_with_imgs = cli_dispatch_prompt(board, 'antigravity', None, prompt_with_imgs, req_id)
        env = cli_turn_runner.clean_cli_env(provider='antigravity', launch_id=launch_id,
                                           team_root_session_id=root_sid, team_role_id=role['id'],
                                           team_role_mention=role['mention'],
                                           data_dir=paths.DATA_DIR, port=paths.PORT)
        if _use_legacy_agy_cli():
            cmd = runtime_bridge.call_with_control(cli_turn_runner.build_antigravity_command,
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
            acp_tier = TIER_TURBO  # team workers never stop for a human approval
            def workflow_tool_denial(sid, native_id, tool_name, tool_input):
                return hook_bridge.runner_read_only_denial(board, sid, 'antigravity', native_id, tool_name, tool_input)

            runner = runtime_bridge.call_with_control(agy_acp.AcpTurnRunner,
                root_session_id=None, cwd=cwd, prompt=prompt_with_imgs, tier=acp_tier,
                model=model, effort=effort, read_only=read_only, extra_dirs=extra_dirs,
                read_only_tool_denial=workflow_tool_denial if workflow_read_only else None,
                env=env, turn_id=turn_id, data_dir=paths.DATA_DIR, store=approvals,
                endpoint='antigravity_cli', ticket_ttl=perms.ttl_for('antigravity_cli'),
                on_change=board.update_followup, on_session_id=_bind_agy, clean_prompt=clean_prompt,
            )
        with board.lock:
            antigravity_launches(board)[launch_id] = {
                'session_id': None,
                'cwd': cwd,
                'images': [str(p) for p in (image_paths or [])],
                'created_at': time.time(),
                'title': agy_display_title,
                'prompt': clean_prompt,
                'transport': 'cli',
                'is_team_worker': True,
                'team_root_session_id': root_sid,
                'team_role_id': bind_role_id,
                'team_permission_mode': team_permission_mode,
                'team_action_mode': team_action_mode,
                **({'team_review_scope': norm_review_scope} if norm_review_scope else {}),
                'runner': runner,
            }
        register_followup_intent(board, None, intent, prompt_with_imgs)
        runner.start()
        runner.session_ready.wait(timeout=15.0)
        for _ in range(20):
            if bound_holder['sid']:
                break
            time.sleep(0.3)
        if not bound_holder['sid']:
            runner.interrupt()
            raise RuntimeError('Antigravity CLI 子会话启动超时')
        return bound_holder['sid'], 0, 'cli'

    baseline_count = len(read_raw_host_transcript(board, worker_sid).get('messages') or [])
    with board.lock:
        wtask = board.sessions.get(worker_sid)
        if wtask:
            wtask['team_role_id'] = bind_role_id
        wtask_copy = dict(wtask or {})
    app_followup = use_app and wtask_copy.get('endpoint') != 'antigravity_cli'
    app_model = model if app_followup and override_app_model else None
    if app_model and not sidecar.supports_send_model():
        raise _HarnessUnavailablePause(
            role=role,
            host='antigravity',
            reason=(f'Antigravity 桌面续写需要启用 {identity.ANTIGRAVITY_SIDECAR_TITLE}，才能按单指定模型。'
                    if not sidecar.is_connected() else
                    'Sidecar 已连接，但当前桌面端版本不支持续写切模型。'),
            can_fallback_cli=cli_available,
            requires_sidecar=True,
        )
    current_role_spec = dict(team_role_spec, harness='app' if app_followup else 'cli')
    with board.lock:
        wtask = board.sessions.get(worker_sid)
        if wtask:
            wtask['worker_status'] = 'running'
            wtask['team_role_id'] = bind_role_id
        for launch_info in antigravity_launches(board).values():
            if launch_info.get('session_id') == worker_sid:
                launch_info.update(
                    team_role_id=bind_role_id,
                    team_is_coordinator=bool(is_coordinator),
                    team_archive_mode=archive_mode,
                    team_permission_mode=team_permission_mode,
                    team_action_mode=team_action_mode,
                    team_role_spec=current_role_spec,
                    delegation_notified=True,
                    delegation_notified_sid=worker_sid,
                )
                if norm_review_scope:
                    launch_info['team_review_scope'] = norm_review_scope
                else:
                    launch_info.pop('team_review_scope', None)
                launch_info.pop('delegation_response', None)
    native = wtask_copy.get('native_session_id') or (existing_worker or {}).get('native_session_id') or worker_sid
    if app_followup:
        envelope = antigravity_queue.delivery_text(prompt_with_imgs, request_id=req_id)
        spec = {
            **intent,
            'provider': 'antigravity',
            'transport': 'app_sidecar',
            'internal_team_step': True,
            'team_role_id': bind_role_id,
            'coordinator_auto_deploy': allow_auto_deploy,
            'request_id': req_id,
            'prompt': envelope,
            'raw_prompt': prompt_with_imgs,
            'model': model,
            'effort': effort,
            'stage': None,
            **({'team_step_model': app_model} if app_model else {}),
        }
        dispatch_antigravity_sidecar_followup(board, worker_sid, spec)
        return worker_sid, baseline_count, 'app'

    prompt_with_imgs = cli_dispatch_prompt(board, 'antigravity', worker_sid, prompt_with_imgs, req_id)
    register_followup_intent(board, worker_sid, intent, prompt_with_imgs)
    with identity.team_runner_identity(team_root_session_id=root_sid, team_role_id=role['id'],
                                       team_role_mention=role['mention']):
        runtime_bridge.call_with_control(
            launch_antigravity_followup,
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
            lane='priority' if is_coordinator else 'worker',
        )
    with board.lock:
        followup = board.followups.get(worker_sid)
        if isinstance(followup, dict):
            followup['team_role_id'] = bind_role_id
    return worker_sid, baseline_count, 'cli'


def _resume_trae_coordinator(board, sid, prompt, clean_prompt, dispatch_intent):
    from trae_native_bridge import TraeNativeBridge
    baseline = len(read_raw_host_transcript(board, sid).get('messages') or [])
    request_id = f'team_{uuid.uuid4().hex[:16]}'
    delivered_prompt = with_reply_language(prompt)
    bridge = TraeNativeBridge(sid, delivered_prompt, board.update_followup, request_id=request_id)
    with board.lock:
        task = board.sessions[sid]
        task['worker_status'] = 'running'
        board.followups[sid] = {
            'provider': 'trae', 'internal_team_step': True, 'status': 'starting', 'updated_at': time.time(),
            'client_request_id': request_id, 'original_prompt': clean_prompt, 'bridge': bridge,
        }
    register_followup_intent(board, sid, {
        **dispatch_intent, 'provider': 'trae', 'request_id': request_id, 'clean_prompt': clean_prompt,
    }, delivered_prompt)
    bridge.start()
    return sid, baseline, 'app'


def _await_worker_completion(
    board, worker_sid, stop_event, *, is_root_worker=False, after_settle=None, deadline=None,
    wait_stats=None, cancel_event=None,
):
    """Wait for `worker_sid` to settle into `completed` or `failed`, respecting stop_event."""
    active_elapsed = 0.0
    idle_elapsed = 0.0
    human_wait_secs = 0.0
    passive_human_wait_secs = 0.0
    next_passive_probe_secs = PASSIVE_HUMAN_WAIT_PROBE_INTERVAL
    last_activity_marker = None
    last_tick = time.monotonic()
    waiting_relay_since = None
    # Give fresh launches a brief window to flip status to running
    time.sleep(0.35)
    try:
        while True:
            _check_step_cancellation(stop_event, cancel_event)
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
                w_provider = wtask.get('provider')
                desktop_question = bool(wtask.get('desktop_awaiting_question'))
                desktop_takeover = active_antigravity_desktop_takeover(board, worker_sid)
                w_native_id = str(wtask.get('native_session_id') or '').strip()
                activity_marker = (
                    wtask.get('last_activity_at'),
                    wtask.get('updated_at'),
                    wtask.get('subagent_activity_at'),
                    fstate.get('updated_at'),
                )
            if activity_marker != last_activity_marker:
                last_activity_marker = activity_marker
                idle_elapsed = 0.0
            if (waiting_human and desktop_question and not desktop_takeover
                    and not _has_active_human_wait(board, worker_sid)):
                passive_human_wait_secs += dt
                if w_provider == 'antigravity' and passive_human_wait_secs >= next_passive_probe_secs:
                    next_passive_probe_secs = passive_human_wait_secs + PASSIVE_HUMAN_WAIT_PROBE_INTERVAL
                    transcripts = getattr(board, 'antigravity_transcripts', None) or {}
                    transcript_hint = transcripts.get(worker_sid) or (
                        transcripts.get(w_native_id) if w_native_id else None
                    )
                    probe = _probe_antigravity_worker_status(board, worker_sid, w_native_id, transcript_hint)
                    if (
                        probe.get('known')
                        and probe.get('idle')
                        and not probe.get('running')
                        and not probe.get('tail_awaiting_reply')
                    ):
                        with board.lock:
                            sess = board.sessions.get(worker_sid)
                            if isinstance(sess, dict):
                                sess['desktop_awaiting_question'] = False
                                sess['status'] = 'completed'
                                sess['last_event'] = 'passive_question_stale_cleared'
                        t_status = 'completed'
                        waiting_human = False
            else:
                passive_human_wait_secs = 0.0
                next_passive_probe_secs = PASSIVE_HUMAN_WAIT_PROBE_INTERVAL
            if waiting_human:
                human_wait_secs += dt
            else:
                active_elapsed += dt
                idle_elapsed += dt
            if idle_elapsed > WORKER_IDLE_TIMEOUT:
                raise RuntimeError('当前角色长时间无响应（已超时）')
            if active_elapsed > WORKER_STEP_TIMEOUT or (deadline is not None and now_m >= deadline):
                raise RuntimeError('当前角色执行超时')
            if desktop_takeover:
                (cancel_event or stop_event).wait(0.35)
                continue
            restored_ag_desktop_q = (
                w_provider == 'antigravity' and waiting_human and desktop_question and not f_stopped
            )
            if f_status == 'failed' and not restored_ag_desktop_q:
                if f_stopped or stop_event.is_set():
                    raise InterruptedError('协同任务已停止')
                if fstate.get('error_code') == 'antigravity_send_model_unsupported':
                    raise _AntigravitySendModelUnsupportedError(f_err or '当前桌面端不支持续写切模型')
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
                still_busy = f_busy or restored_ag_desktop_q or (
                    w_status == 'running' and f_status not in {'completed', 'failed', 'canceled'}
                )
            else:
                still_busy = (t_status == 'running') or f_busy or restored_ag_desktop_q
            if not still_busy:
                if after_settle is None:
                    return
                reply = after_settle()
                if reply is not None:
                    return reply
            (cancel_event or stop_event).wait(0.35)
    finally:
        if isinstance(wait_stats, dict):
            wait_stats['human_wait_secs'] = float(wait_stats.get('human_wait_secs') or 0.0) + human_wait_secs


def _safe_nonneg_int(value):
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value >= 0:
        return int(value)
    return 0


def _role_routing_metadata(role, phase_label=''):
    role_level = teams.normalize_role_level(role.get('level'))
    effective_level = role.get('effective_level') or role_level
    phase = phase_label or role.get('phase_label')
    research_route = role.get('research_route_applied')
    failover_from = role.get('failover_from_host')
    auto_shards = _safe_nonneg_int(role.get('auto_review_shards'))
    return {
        **({'role_level': role_level, 'effective_level': effective_level} if effective_level else {}),
        **({'action_mode': role['action_mode']} if role.get('action_mode') else {}),
        **({'phase_label': phase} if phase else {}),
        **({'ops_demoted_from': role['ops_demoted_from']} if role.get('ops_demoted_from') else {}),
        **({'ops_effort_optimized': role['ops_effort_optimized']} if role.get('ops_effort_optimized') else {}),
        **({'effort_clamped_from': role['effort_clamped_from']} if role.get('effort_clamped_from') else {}),
        **({'effort_clamp_reason': role['effort_clamp_reason']} if role.get('effort_clamp_reason') else {}),
        **({'rework_effort_escalated': True} if role.get('rework_effort_escalated') else {}),
        **({'review_routed_from': role['review_routed_from']} if role.get('review_routed_from') else {}),
        **({'code_demoted_from': role['code_demoted_from']} if role.get('code_demoted_from') else {}),
        **({'code_demote_reason': role['code_demote_reason']} if role.get('code_demote_reason') else {}),
        **({'auto_sharded_review': True} if role.get('auto_sharded_review') else {}),
        **({'auto_review_shards': auto_shards} if auto_shards > 0 else {}),
        **({'review_snapshot_incremental': True} if role.get('review_snapshot_incremental') else {}),
        **({'research_route_applied': dict(research_route)} if research_route else {}),
        **({'aiden_route_tier': role['aiden_route_tier']} if role.get('aiden_route_tier') else {}),
        **({'aiden_fallback_from': role['aiden_fallback_from']} if role.get('aiden_fallback_from') else {}),
        **({'aiden_unavailable_reason': role['aiden_unavailable_reason']} if role.get('aiden_unavailable_reason') else {}),
        **({'research_aiden_offloaded': True} if role.get('research_aiden_offloaded') else {}),
        **({'review_aiden_offloaded': True} if role.get('review_aiden_offloaded') else {}),
        **({'aiden_gemini_origin_host': role['aiden_gemini_origin_host']} if role.get('aiden_gemini_origin_host') else {}),
        **({'aiden_gemini_fallback_from': role['aiden_gemini_fallback_from']} if role.get('aiden_gemini_fallback_from') else {}),
        **({'aiden_61_rework_escalated': True} if role.get('aiden_61_rework_escalated') else {}),
        **({'auto_chained_from': role['auto_chained_from']} if role.get('auto_chained_from') else {}),
        **({'failover': {
            'from_host': failover_from, 'to_host': role['host'], 'reason': role['failover_reason'],
        }} if failover_from else {}),
    }


def _make_active_role_slot(
    role,
    *,
    effective_model=None,
    harness=None,
    worker_sid=None,
    brief='',
    worker_baseline=0,
    slot_id=None,
    instance_index=None,
    slice_label=None,
    scope_paths=None,
    phase_label='',
    started_at=None,
):
    raw_started = started_at if isinstance(started_at, (int, float)) and not isinstance(started_at, bool) and started_at > 0 else time.time()
    slot_started = float(raw_started) if isinstance(raw_started, (int, float)) and not isinstance(raw_started, bool) and raw_started > 0 else 0.0
    slot = {
        'role_id': role['id'],
        'role_name': role['name'],
        'mention': role['mention'],
        'color': role.get('color') or '#2563eb',
        'host': role['host'],
        'model': effective_model or role.get('model') or '',
        'harness': harness or role.get('harness') or 'auto',
        'permission_mode': role.get('permission_mode') or 'write',
        'worker_sid': worker_sid,
        'worker_baseline': int(worker_baseline or 0),
        'brief': brief or '',
        'started_at': slot_started,
        **_role_routing_metadata(role, phase_label),
        **({'read_only': True} if role.get('permission_mode') == 'read_only' else {}),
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


def _probe_antigravity_worker_status(board, worker_sid, native_id, transcript_hint=None):
    """Probe live Antigravity Desktop App conversation status for empty-reply re-verification."""
    try:
        import antigravity_sessions
    except Exception:
        return {}
    probe_fn = getattr(antigravity_sessions, 'probe_conversation_status', None)
    if not callable(probe_fn):
        return {}
    try:
        result = probe_fn(native_id, transcript_path=transcript_hint)
        return result if isinstance(result, dict) else {}
    except Exception:
        _LOG.debug('Antigravity status probe failed for worker %s (%s)', worker_sid, native_id, exc_info=True)
        return {}


def _reverify_empty_antigravity_reply(
    board,
    worker_sid,
    baseline,
    stop_event,
    *,
    is_root_worker=False,
    deadline=None,
    wait_stats=None,
    cancel_event=None,
):
    """Guard against premature Antigravity App completion before the reply flushes to disk."""
    _check_step_cancellation(None, cancel_event)
    if stop_event is not None and stop_event.is_set():
        return '', baseline
    with board.lock:
        wtask = dict((getattr(board, 'sessions', None) or {}).get(worker_sid) or {})
        fstate = dict((getattr(board, 'followups', None) or {}).get(worker_sid) or {})
    if wtask.get('provider') != 'antigravity':
        return '', baseline
    if not (fstate.get('transport') == 'app_sidecar' or wtask.get('endpoint') == 'antigravity_app'):
        return '', baseline
    if (
        fstate.get('stopped')
        or fstate.get('error')
        or wtask.get('last_error')
        or fstate.get('status') in {'failed', 'canceled'}
    ):
        return '', baseline
    native_id = wtask.get('native_session_id')
    if not isinstance(native_id, str) or not native_id.strip():
        return '', baseline
    native_id = native_id.strip()
    transcripts = getattr(board, 'antigravity_transcripts', None) or {}
    transcript_hint = transcripts.get(worker_sid) or transcripts.get(native_id)

    probe = _probe_antigravity_worker_status(board, worker_sid, native_id, transcript_hint)
    if not probe.get('known') and not probe.get('has_transcript') and not probe.get('status_unknown'):
        return '', baseline

    now_m = time.monotonic()
    step_deadline = deadline if deadline is not None else (now_m + WORKER_STEP_TIMEOUT)
    def terminal_probe(value):
        return bool(
            not value.get('running') and not value.get('tail_awaiting_reply')
            and any(value.get(key) for key in ('terminal_non_idle', 'tail_is_error', 'tail_is_canceled'))
        )

    def grace_for_probe(value):
        if terminal_probe(value) or (
            wtask.get('last_event') == 'Stop' and not value.get('running')
            and not value.get('tail_awaiting_reply') and not value.get('status_unknown')
        ):
            return ANTIGRAVITY_EMPTY_REPLY_STOP_FLUSH_GRACE
        if wtask.get('last_event') != 'Stop' and (
            value.get('tail_awaiting_reply') or value.get('summary_stale')
        ):
            return ANTIGRAVITY_AWAITING_REPLY_TIMEOUT
        return ANTIGRAVITY_EMPTY_REPLY_REVERIFY_TIMEOUT

    def transcript_message_count():
        return len((read_raw_host_transcript(board, worker_sid) or {}).get('messages') or ())

    grace_secs = grace_for_probe(probe)
    progress = (float(probe.get('tail_step_at') or 0.0), int(probe.get('tail_step_index', -1)))
    message_count = transcript_message_count()
    grace_deadline = min(step_deadline, now_m + max(0.0, float(grace_secs)))
    last_probe_at = now_m
    confirmed_idle_polls = 0
    completion_kw = {'wait_stats': wait_stats} if _accepts_kwarg(_await_worker_completion, 'wait_stats') else {}

    while True:
        _check_step_cancellation(None, cancel_event)
        if stop_event is not None and stop_event.is_set():
            return '', baseline
        reply, cursor = _extract_latest_assistant_reply(
            board, worker_sid, baseline, flush_wait=0.0, final_only=True, with_cursor=True,
        )
        if (reply or '').strip():
            return reply, cursor

        with board.lock:
            cur_wtask = dict((getattr(board, 'sessions', None) or {}).get(worker_sid) or {})
            cur_fstate = dict((getattr(board, 'followups', None) or {}).get(worker_sid) or {})
        if (
            cur_fstate.get('stopped')
            or cur_fstate.get('error')
            or cur_wtask.get('last_error')
            or cur_fstate.get('status') in {'failed', 'canceled'}
        ):
            break
        if cur_wtask.get('status') == 'running' or cur_fstate.get('status') in {'starting', 'running'}:
            _await_worker_completion(
                board, worker_sid, stop_event, is_root_worker=is_root_worker,
                **({'cancel_event': cancel_event} if cancel_event is not None else {}),
                deadline=deadline, **completion_kw,
            )
            reply, cursor = _extract_latest_assistant_reply(
                board, worker_sid, baseline, final_only=True, with_cursor=True,
            )
            if (reply or '').strip():
                return reply, cursor
            now_m = time.monotonic()
            grace_deadline = min(step_deadline, max(grace_deadline, now_m + ANTIGRAVITY_EMPTY_REPLY_STOP_FLUSH_GRACE))

        now_m = time.monotonic()
        if not probe.get('running') and now_m >= grace_deadline:
            break
        if now_m >= step_deadline:
            break

        if now_m - last_probe_at >= ANTIGRAVITY_EMPTY_REPLY_PROBE_INTERVAL:
            last_probe_at = now_m
            transcripts = getattr(board, 'antigravity_transcripts', None) or {}
            transcript_hint = transcripts.get(worker_sid) or transcripts.get(native_id) or transcript_hint
            previous_probe = probe
            probe = _probe_antigravity_worker_status(board, worker_sid, native_id, transcript_hint)
            next_progress = (float(probe.get('tail_step_at') or 0.0), int(probe.get('tail_step_index', -1)))
            next_count = transcript_message_count()
            advanced = any(new > old for new, old in zip(next_progress, progress)) or next_count > message_count
            progress = tuple(max(old, new) for old, new in zip(progress, next_progress))
            message_count = max(message_count, next_count)
            terminal = terminal_probe(probe)
            if probe.get('running') or advanced:
                confirmed_idle_polls = 0
                grace = (ANTIGRAVITY_EMPTY_REPLY_REVERIFY_TIMEOUT if probe.get('running')
                         else grace_for_probe(probe))
                grace_deadline = min(step_deadline, now_m + grace)
            elif terminal:
                confirmed_idle_polls += 1
                grace_deadline = min(grace_deadline, now_m + ANTIGRAVITY_EMPTY_REPLY_STOP_FLUSH_GRACE)
                if confirmed_idle_polls >= ANTIGRAVITY_EMPTY_REPLY_CONFIRM_IDLE_POLLS:
                    break
            elif probe.get('status_unknown') or probe.get('tail_awaiting_reply') or probe.get('summary_stale'):
                confirmed_idle_polls = 0
                # A running -> thinking/stale transition receives its full inference window.
                if (probe.get('tail_awaiting_reply') or probe.get('summary_stale')) and (
                    previous_probe.get('running')
                    or not (previous_probe.get('tail_awaiting_reply') or previous_probe.get('summary_stale'))
                ):
                    grace_deadline = min(step_deadline, now_m + grace_for_probe(probe))
            elif probe.get('known') and probe.get('idle'):
                confirmed_idle_polls += 1
                if confirmed_idle_polls >= ANTIGRAVITY_EMPTY_REPLY_CONFIRM_IDLE_POLLS:
                    break

        remaining = (step_deadline - now_m) if probe.get('running') else (min(step_deadline, grace_deadline) - now_m)
        if remaining <= 0:
            break
        wait_secs = min(max(0.0, float(ANTIGRAVITY_EMPTY_REPLY_POLL_INTERVAL)), remaining)
        if cancel_event is not None or stop_event is not None:
            (cancel_event or stop_event).wait(wait_secs)
        else:
            time.sleep(wait_secs)

    if stop_event is None or not stop_event.is_set():
        reply, cursor = _extract_latest_assistant_reply(
            board, worker_sid, baseline, flush_wait=0.0, final_only=True, with_cursor=True,
        )
        if (reply or '').strip():
            return reply, cursor
    return '', baseline


_TOWER_DEPLOY_WAIT_RE = re.compile(
    r'部署|合回|主干|回调|第\s*\d+\s*批|批次|deploy|merge|callback',
    re.IGNORECASE,
)
_TOWER_WATCH_WAIT_RE = re.compile(
    r'守望|定时|schedule|watch|cron|异步唤醒',
    re.IGNORECASE,
)
_EXTERNAL_CALLBACK_BREAK = object()
_EXTERNAL_CALLBACK_CHECK_INTERVAL = 1.0


def _pending_tower_external_callback(board, root_sid, *, brief=''):
    """Detect a Tower-managed external callback that cannot deliver while `root_sid` is busy."""
    if not root_sid:
        return None
    try:
        from tatai.core import worktree_integrator
        from tatai.web.handlers.worktree import bound_worktree

        record = bound_worktree(board, root_sid, include_inactive=True)
        if record:
            meta = record.get('meta') or {}
            pending = meta.get('pending_post_deploy_continuation') or {}
            if pending.get('batch_id') and not pending.get('claimed'):
                seq = pending.get('batch_seq')
                label = f'第 {seq} 批主干部署回执' if seq is not None else '主干部署回执'
                return {
                    'kind': 'deploy_callback',
                    'state': 'pending',
                    'batch_id': pending.get('batch_id'),
                    'batch_seq': seq,
                    'summary': f'{label}已就绪，正在释放当前回合以接收自动回调',
                }
            callback = worktree_integrator.resolve_deploy_callback(record)
            if callback and callback.get('state') == 'pending':
                seq = callback.get('batch_seq')
                label = f'第 {seq} 批主干部署回执' if seq is not None else '主干部署回执'
                return {
                    'kind': 'deploy_callback',
                    'state': 'pending',
                    'batch_id': callback.get('batch_id'),
                    'batch_seq': seq,
                    'summary': f'{label}已就绪，正在释放当前回合以接收自动回调',
                }
            if (callback and callback.get('state') == 'armed'
                    and callback.get('batch_state') in {'merging', 'queued', 'started', 'deferred_waiting'}
                    and brief and _TOWER_DEPLOY_WAIT_RE.search(brief)):
                seq = callback.get('batch_seq')
                label = f'第 {seq} 批主干部署' if seq is not None else '主干部署'
                return {
                    'kind': 'deploy_callback',
                    'state': 'armed',
                    'batch_id': callback.get('batch_id'),
                    'batch_seq': seq,
                    'summary': f'{label}自动回调已挂起，已释放当前回合等待回调送达',
                }
    except Exception:
        pass

    try:
        from tatai.core import schedule_store

        for run in schedule_store.list_running_runs() or ():
            if run.get('target_session_id') == root_sid and not run.get('request_id'):
                return {
                    'kind': 'schedule_wakeup',
                    'state': 'pending',
                    'job_id': run.get('job_id'),
                    'run_id': run.get('run_id'),
                    'summary': '定时/异步守望唤醒已就绪，正在释放当前回合以接收唤醒',
                }
        if brief and _TOWER_WATCH_WAIT_RE.search(brief):
            watches = schedule_store.list_active_watches(root_sid) or ()
            if watches:
                return {
                    'kind': 'schedule_wakeup',
                    'state': 'armed',
                    'job_id': watches[0].get('job_id'),
                    'summary': '异步守望已登记，已释放当前回合等待唤醒送达',
                }
    except Exception:
        pass
    return None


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
    allow_wait=True,
    wait_stats=None,
    deadline=None,
    cancel_event=None,
    on_worker_bound=None,
    preserve_active_roles=False,
    mid_turn_inject_guard=None,
    wait_outcome=None,
):
    """Collect the reply for one role, including any explicit pauses before its final result."""
    deadline = deadline if deadline is not None else (time.monotonic() + WORKER_STEP_TIMEOUT)
    is_root_worker = worker_sid == root_sid
    if on_worker_bound is not None:
        on_worker_bound(worker_sid)
    completion_kw = {'wait_stats': wait_stats} if _accepts_kwarg(_await_worker_completion, 'wait_stats') else {}
    if cancel_event is not None:
        completion_kw['cancel_event'] = cancel_event
    deadline_kw = {'deadline': deadline} if _accepts_kwarg(_await_worker_completion, 'deadline') else {}
    _await_worker_completion(
        board, worker_sid, stop_event, is_root_worker=is_root_worker, **deadline_kw, **completion_kw,
    )
    guard = mid_turn_inject_guard
    with board.lock:
        wtask_prov = ((getattr(board, 'sessions', None) or {}).get(worker_sid) or {}).get('provider')
    prefer_final_first = (wtask_prov == 'antigravity')
    reply, cursor = _extract_latest_assistant_reply(
        board, worker_sid, baseline, final_only=prefer_final_first, with_cursor=True,
    )
    if not (reply or '').strip():
        reply, cursor = _reverify_empty_antigravity_reply(
            board, worker_sid, baseline, stop_event,
            is_root_worker=is_root_worker, deadline=deadline, wait_stats=wait_stats,
            **({'cancel_event': cancel_event} if cancel_event is not None else {}),
        )
        if not (reply or '').strip() and prefer_final_first:
            reply, cursor = _extract_latest_assistant_reply(
                board, worker_sid, baseline, flush_wait=0.0, final_only=False, with_cursor=True,
            )
    waits = 0
    validated_injection = None
    while True:
        _check_step_cancellation(stop_event, cancel_event)
        brief = teams.parse_wait_directive(reply)
        if guard is not None:
            with guard.lock:
                accepted = guard.accepts(cursor) and guard.baseline == validated_injection
                if accepted and (brief is None or not allow_wait):
                    guard.closed = True
            if not accepted:
                def read_injected_reply():
                    with guard.lock:
                        if guard.pending:
                            return None
                        injection_baseline = guard.baseline
                        minimum = max(baseline, injection_baseline or 0)
                    candidate = _extract_latest_assistant_reply(
                        board, worker_sid, minimum, flush_wait=0.0, final_only=True, with_cursor=True,
                    )
                    return (*candidate, injection_baseline) if candidate[0] else None

                reply, cursor, validated_injection = _await_worker_completion(
                    board, worker_sid, stop_event, is_root_worker=is_root_worker,
                    after_settle=read_injected_reply, deadline=deadline, **completion_kw,
                )
                continue
        if brief is None:
            return reply
        if not allow_wait:
            cleaned = teams.strip_wait_tags(teams.strip_hallucinated_turn_tail(reply)).strip()
            note = f'（注：当前执行通道不支持回合结束后自动异步唤醒，已将阶段进度直接交回继续推进；未完等待项：{brief}）'
            return f'{cleaned}\n\n{note}' if cleaned else note
        ext_cb = _pending_tower_external_callback(board, root_sid, brief=brief)
        if ext_cb is not None:
            if guard is not None:
                with guard.lock:
                    guard.closed = True
            if isinstance(wait_outcome, dict):
                wait_outcome['external_callback'] = ext_cb
            cleaned = teams.strip_wait_tags(teams.strip_hallucinated_turn_tail(reply)).strip()
            return cleaned or ext_cb['summary']
        waits += 1
        if waits > MAX_WORKER_WAITS:
            raise RuntimeError('当前角色等待后台回执次数已达上限')
        # Advance only through the wait reply we actually consumed. A later wakeup may already be on disk.
        last_wait_reply = reply
        wait_brief = '等待后台 · ' + brief
        if (parallel_group or preserve_active_roles or cancel_event is not None) and (slot_id or role_id):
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

        last_cb_check = [0.0]

        def read_wakeup_reply():
            candidate = _extract_latest_assistant_reply(
                board, worker_sid, cursor, flush_wait=0.0, final_only=True, with_cursor=True,
            )
            if candidate[0]:
                return candidate
            now_m = time.monotonic()
            if now_m - last_cb_check[0] >= _EXTERNAL_CALLBACK_CHECK_INTERVAL:
                last_cb_check[0] = now_m
                pending_cb = _pending_tower_external_callback(board, root_sid, brief='')
                if pending_cb is not None:
                    return (_EXTERNAL_CALLBACK_BREAK, pending_cb)
            return None

        reply, cursor = _await_worker_completion(
            board, worker_sid, stop_event, is_root_worker=is_root_worker,
            after_settle=read_wakeup_reply, deadline=deadline, **completion_kw,
        )
        if reply is _EXTERNAL_CALLBACK_BREAK:
            ext_cb = cursor
            if guard is not None:
                with guard.lock:
                    guard.closed = True
            if isinstance(wait_outcome, dict):
                wait_outcome['external_callback'] = ext_cb
            cleaned = teams.strip_wait_tags(teams.strip_hallucinated_turn_tail(last_wait_reply)).strip()
            return cleaned or ext_cb['summary']


def _should_call_archive_bridge(worker_executor):
    """Avoid real localhost HTTP calls from unit tests using `worker_executor` unless explicitly pointed at a test URL."""
    if callable(worker_executor) and not os.environ.get('LARKAI_BACKEND_URL'):
        return False
    return True


def _notify_completed_turn_archive(board, root_sid, cfg, req_id, turn_start_seq, summary_prompt, worker_executor):
    try:
        if not _should_call_archive_bridge(worker_executor):
            return
        replies = [entry for entry in teams.list_ledger_entries(root_sid, after_seq=turn_start_seq)
                   if entry.get('entry_kind') == 'role_reply']
        if not replies:
            return
        with board.lock:
            root_cwd = (board.sessions.get(root_sid) or {}).get('cwd') or ''
    except Exception:
        return

    notes = []
    try:
        notes = list(dict.fromkeys(
            note for entry in replies for note in teams.extract_runbook_notes(entry.get('text') or '')
        ))
        if notes:
            coordinator_id = next((entry.get('role_id') for entry in reversed(replies)
                                   if (entry.get('meta') or {}).get('is_coordinator')), None)
            coordinator_id = coordinator_id or teams.coordinator_role_id(cfg)
            workers = (teams.get_team_session(root_sid) or {}).get('workers') or {}
            worker_sid = (workers.get(coordinator_id) or {}).get('worker_session_id') or ''
            archive_bridge.notify_turn_runbook_notes(
                root_sid, turn_id=req_id, worker_session_id=worker_sid, notes=notes, workspace=root_cwd,
            )
    except Exception:
        pass

    if cfg.get('mode') == 'pipeline':
        try:
            final_reply = teams.clean_display_reply(replies[-1].get('text') or '')
            if final_reply:
                archive_bridge.notify_pipeline_summary(
                    root_sid, turn_id=req_id, prompt=summary_prompt, answer=final_reply,
                    workspace=root_cwd, runbook_notes=notes,
                )
        except Exception:
            pass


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
    policy_harness = teams.archive_policy_harness(
        role.get('host'), eff_harness, archive_mode=archive_mode,
    )
    try:
        resp = archive_bridge.notify_worker_delegation(
            worker_sid,
            root_session_id=root_sid,
            role_spec=role,
            archive_mode=archive_mode,
            host=role.get('host') or '',
            model=role.get('model') or '',
            harness=policy_harness,
            team_mode=(team_cfg or {}).get('mode') or 'dynamic',
            workspace=cwd or '',
        )
    except Exception:
        return None
    _record_archive_isolation_warning(board, root_sid, role, worker_sid, eff_harness, resp)
    return resp


def _record_worker_hook_diagnostics(board, root_sid, role, worker_sid):
    try:
        records = hook_bridge.get_policy_diagnostics(board, session_id=worker_sid, root_session_id=root_sid, clear=True)
        latest = {}
        for record in records:
            kind = record.get('kind', 'consecutive_block')
            key = (kind, record['extension_id'], record['hook_event_name'])
            if key not in latest or record.get('fused') or not latest[key].get('fused'):
                latest[key] = record
        for (kind, extension_id, event_name), record in latest.items():
            extension = extension_id or '旧版 Hook 扩展'
            if kind in {'entry_failure', 'jit_entry_failure'}:
                action = '同轮入口补查失败' if kind == 'jit_entry_failure' else '入口策略请求失败'
                details = ' '.join(f'{key}={record[key]}' for key in (
                    'error_kind', 'http_status', 'elapsed_ms', 'retryable', 'detail',
                ))
                message = f"@{role['mention']} 的 {event_name} 扩展 {extension} {action}（{details}）"
            else:
                state = '已熔断' if record['fused'] else '未熔断'
                message = (
                    f"@{role['mention']} 的 {event_name} 被扩展 {extension} 连续拦截"
                    f"（{record['consecutive_denials']} 次，{state}）。原因：{record['reason']}"
                )
            teams.append_ledger_entry(
                root_sid, 'system', message,
                role_id=role['id'],
                meta={'event': 'hook_policy_diagnostic', 'worker_session_id': worker_sid, **record},
            )
        if latest:
            board.bump_event_seq()
    except Exception:
        _LOG.exception('Failed to record hook policy diagnostics for worker %s', worker_sid)


def _record_archive_isolation_warning(board, root_sid, role, worker_sid, actual_harness, resp):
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
                'harness': actual_harness,
                'model': role.get('model') or '',
                'worker_session_id': worker_sid,
            },
        )
        board.bump_event_seq()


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


def _first_call_token_usage(usage):
    """Copy optional first-request observations without inventing legacy fields."""
    observed = {}
    for key in ('first_call_input_tokens', 'first_call_cache_read_tokens', 'first_call_cache_write_tokens'):
        value = usage.get(key)
        if _is_nonneg_int(value) and (key != 'first_call_cache_write_tokens' or value > 0):
            observed[key] = value
    return observed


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
    out.update(_first_call_token_usage(src))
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
    for entry in valid:
        first_call = _first_call_token_usage(entry)
        if first_call:
            merged.update(first_call)
            break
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
                metrics.update(_first_call_token_usage(mem_usage))
                return metrics
        if _is_nonneg_int(mem_tok):
            metrics['tokens'] = int(mem_tok)
    return metrics


def _wait_workspace_accessible(board, root_sid, cwd, stop_event, cancel_event=None):
    """Hold a step until its workspace is readable, showing why instead of hanging silently."""
    accessible, reason = probe_workspace_access(cwd)
    if accessible or reason != 'blocked':
        # Missing or explicitly denied folders keep failing the step the usual way; only wait on a hang.
        return
    hint = workspace_access_hint(cwd)
    teams.update_team_state(root_sid, phase_label='等待访问工作目录', active_task_brief=hint[:240])
    board.bump_event_seq()
    while True:
        _check_step_cancellation(stop_event, cancel_event)
        accessible, reason = probe_workspace_access(cwd)
        if accessible or reason != 'blocked':
            teams.update_team_state(root_sid, phase_label=None)
            board.bump_event_seq()
            return
        if cancel_event is not None or stop_event is not None:
            (cancel_event or stop_event).wait(WORKSPACE_WAIT_INTERVAL)
        else:
            time.sleep(WORKSPACE_WAIT_INTERVAL)


def _try_attach_inflight_worker(
    board,
    root_sid,
    role,
    attach_info,
    stop_event,
    *,
    effective_model=None,
    parallel_group=False,
    slot_id=None,
    state_lock=None,
    active_brief='',
    clean_slot_id=None,
    valid_instance_index=None,
    clean_slice_label=None,
    norm_scope_paths=None,
    phase_label='',
    cancel_event=None,
    on_worker_bound=None,
    mid_turn_inject_guard=None,
):
    """Try to recover an already-dispatched worker turn after a Tower service restart.

    Returns `(raw_reply, worker_sid, baseline_count, actual_harness, attached)`.
    If the worker already finished on disk, harvests its reply immediately without re-dispatching.
    If a persistent desktop-native worker is still running, attaches and awaits its completion.
    """
    if not isinstance(attach_info, dict):
        return None, None, 0, None, False
    worker_sid = str(attach_info.get('worker_sid') or '').strip()
    if not worker_sid:
        return None, None, 0, None, False
    baseline = _safe_nonneg_int(attach_info.get('baseline_count'))
    attach_host = str(attach_info.get('host') or role.get('host') or '').strip().lower()
    attach_harness = str(attach_info.get('harness') or role.get('harness') or 'auto').strip().lower()
    dispatched_at = _timestamp_epoch(attach_info.get('dispatched_at'))
    if attach_host and role.get('host') and attach_host != role.get('host'):
        return None, None, 0, None, False
    if attach_host == 'codex':
        model = effective_model or role.get('model')
        channel = _custom_codex_channel(role, model)
        previous_channel = tuple(attach_info.get('codex_channel') or ())
        if channel != previous_channel or (channel and attach_harness != 'cli'):
            return None, None, 0, None, False
        if 'app_model' in attach_info and _codex_model_provider_switched(
            attach_info['app_model'], model, prev_channel=previous_channel, next_channel=channel,
        ):
            return None, None, 0, None, False
    if dispatched_at > 0 and (time.time() - dispatched_at) > WORKER_STEP_TIMEOUT:
        return None, None, 0, None, False
    with board.lock:
        wtask = dict(board.sessions.get(worker_sid) or {})
        wfstate = dict(board.followups.get(worker_sid) or {})
        in_takeover = bool(active_antigravity_desktop_takeover(board, worker_sid))
    live_in_process = bool(attach_info.get('live_in_process'))
    f_busy = wfstate.get('status') in {'starting', 'running', 'waiting_relay', 'waiting_session', 'needs_approval'}
    t_status = wtask.get('status')
    # 1. If the worker turn already finished and wrote a final assistant reply on disk, harvest it directly.
    if t_status != 'running' and not (live_in_process and (in_takeover or f_busy)):
        try:
            finished_reply = _extract_latest_assistant_reply(
                board, worker_sid, baseline, flush_wait=0.0, final_only=True,
            )
        except Exception:
            finished_reply = ''
        if (finished_reply or '').strip():
            return finished_reply, worker_sid, baseline, attach_harness, True
        return None, None, 0, None, False
    # 1b. Pre-restart `running` status on an Antigravity App worker may be stale if the desktop conversation is already idle.
    if attach_host == 'antigravity' and attach_harness == 'app' and not (live_in_process and (in_takeover or f_busy)):
        native_id = str(wtask.get('native_session_id') or '').strip()
        transcripts = getattr(board, 'antigravity_transcripts', None) or {}
        transcript_hint = transcripts.get(worker_sid) or (transcripts.get(native_id) if native_id else None)
        probe = _probe_antigravity_worker_status(board, worker_sid, native_id, transcript_hint)
        if (
            probe.get('known')
            and probe.get('idle')
            and not probe.get('running')
            and not probe.get('tail_awaiting_reply')
        ):
            try:
                finished_reply = _extract_latest_assistant_reply(
                    board, worker_sid, baseline, flush_wait=0.0, final_only=True,
                )
            except Exception:
                finished_reply = ''
            if (finished_reply or '').strip():
                return finished_reply, worker_sid, baseline, attach_harness, True
            with board.lock:
                sess = board.sessions.get(worker_sid)
                if isinstance(sess, dict):
                    sess['status'] = 'completed'
                    sess['desktop_awaiting_question'] = False
                    sess['last_event'] = 'restart_stale_cleared'
            return None, None, 0, None, False
    # 2. If a desktop-native worker is still running in its host app, attach and wait instead of re-sending.
    if attach_harness != 'app' and attach_host != 'trae' and not live_in_process:
        return None, None, 0, None, False
    if parallel_group:
        _update_parallel_role_slot(
            root_sid,
            role['id'],
            state_lock,
            slot_id=clean_slot_id,
            slot_patch={'worker_sid': worker_sid, 'harness': attach_harness},
            worker_baseline=baseline,
        )
    else:
        updated_slot = _make_active_role_slot(
            role,
            effective_model=effective_model,
            harness=attach_harness,
            worker_sid=worker_sid,
            brief=active_brief,
            worker_baseline=baseline,
            slot_id=clean_slot_id,
            instance_index=valid_instance_index,
            slice_label=clean_slice_label,
            scope_paths=norm_scope_paths,
            phase_label=phase_label,
            started_at=dispatched_at or time.time(),
        )
        teams.update_team_state(
            root_sid,
            active_roles=[updated_slot],
            active_worker_sid=worker_sid,
            active_worker_baseline=baseline,
            active_harness=attach_harness,
        )
    board.bump_event_seq()
    wait_supported = teams.supports_async_wait(
        attach_host,
        attach_harness,
        antigravity_transport_mode=get_antigravity_transport_mode(),
    )
    attach_deadline = (
        time.monotonic() + max(30.0, WORKER_STEP_TIMEOUT - max(0.0, time.time() - dispatched_at))
        if dispatched_at > 0 else None
    )
    deadline_kw = (
        {'deadline': attach_deadline}
        if attach_deadline is not None and _accepts_kwarg(_await_worker_reply, 'deadline')
        else {}
    )
    if cancel_event is not None:
        deadline_kw['cancel_event'] = cancel_event
    if on_worker_bound is not None:
        deadline_kw['on_worker_bound'] = on_worker_bound
    if mid_turn_inject_guard is not None and _accepts_kwarg(_await_worker_reply, 'mid_turn_inject_guard'):
        deadline_kw['mid_turn_inject_guard'] = mid_turn_inject_guard
    try:
        if parallel_group:
            raw_reply = _await_worker_reply(
                board,
                root_sid,
                worker_sid,
                baseline,
                stop_event,
                role_id=role['id'],
                slot_id=clean_slot_id,
                parallel_group=True,
                state_lock=state_lock,
                **({} if wait_supported else {'allow_wait': False}),
                **deadline_kw,
            )
        elif wait_supported:
            raw_reply = _await_worker_reply(board, root_sid, worker_sid, baseline, stop_event, **deadline_kw)
        else:
            raw_reply = _await_worker_reply(
                board, root_sid, worker_sid, baseline, stop_event, allow_wait=False, **deadline_kw,
            )
    except (InterruptedError, _SubtaskCanceledByCoordinator):
        raise
    except Exception:
        if on_worker_bound is not None:
            on_worker_bound(None)
        _LOG.exception('Failed to await in-flight worker %s during restart recovery; falling back to dispatch', worker_sid)
        return None, None, 0, None, False
    if (raw_reply or '').strip():
        return raw_reply, worker_sid, baseline, attach_harness, True
    return None, None, 0, None, False


# --- Quota fallback -------------------------------------------------------------------------
# A subscription limit (Claude 5-hour/weekly, Codex usage, Gemini quota) must not end the team run:
# the same step reruns on another host, and later steps skip the exhausted host until it resets.
_QUOTA_EXHAUSTED_RE = re.compile(
    r"hit your (?:[\w-]+ )?(?:usage )?limit|usage limit (?:reached|exceeded)|out of (?:extra )?usage"
    r"|RESOURCE_EXHAUSTED|quota (?:exceeded|exhausted)|exceeded your current quota|insufficient_quota",
    re.IGNORECASE,
)
_QUOTA_RESET_RE = re.compile(
    r"resets?\s+(?:at\s+)?(?:(?P<mon>[A-Za-z]{3,9})\s+(?P<day>\d{1,2}),?\s+(?:at\s+)?)?"
    r"(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?\s*(?P<ampm>am|pm)\s*\((?P<tz>[A-Za-z_]+/[A-Za-z_/]+)\)",
    re.IGNORECASE,
)
QUOTA_FALLBACK_DEFAULT_SECONDS = 3600
QUOTA_FALLBACK_HOSTS = {
    'claude': ('antigravity', 'codex'),
    'codex': ('antigravity', 'claude'),
    'antigravity': ('claude', 'codex'),
}
_quota_lock = threading.Lock()
_quota_exhausted_until = {}


def is_quota_exhausted_error(message):
    """True when a worker error says the host's subscription quota is used up."""
    return bool(message and _QUOTA_EXHAUSTED_RE.search(str(message)))


def quota_reset_at(message, now=None):
    """Epoch seconds when the quota named in `message` resets, or a default window from `now`."""
    now = time.time() if now is None else now
    match = _QUOTA_RESET_RE.search(str(message or ''))
    if match:
        try:
            from zoneinfo import ZoneInfo
            zone = ZoneInfo(match.group('tz'))
            local_now = datetime.fromtimestamp(now, zone)
            hour = int(match.group('hour')) % 12 + (12 if match.group('ampm').lower() == 'pm' else 0)
            minute = int(match.group('minute') or 0)
            if match.group('mon'):
                month = datetime.strptime(match.group('mon')[:3].title(), '%b').month
                target = local_now.replace(month=month, day=int(match.group('day')), hour=hour,
                                           minute=minute, second=0, microsecond=0)
                if target.timestamp() < now - 86400:
                    target = target.replace(year=target.year + 1)
            else:
                target = local_now.replace(hour=hour, minute=minute, second=0, microsecond=0)
                if target.timestamp() <= now:
                    target = datetime.fromtimestamp(target.timestamp() + 86400, zone)
            if target.timestamp() > now:
                return target.timestamp()
        except Exception:
            _LOG.debug('Unable to parse quota reset time from %r', message, exc_info=True)
    return now + QUOTA_FALLBACK_DEFAULT_SECONDS


def mark_host_quota_exhausted(host, message, now=None):
    until = quota_reset_at(message, now)
    with _quota_lock:
        until = _quota_exhausted_until[host] = max(until, _quota_exhausted_until.get(host, 0))
    return until


def host_quota_exhausted(host, now=None):
    now = time.time() if now is None else now
    with _quota_lock:
        until = _quota_exhausted_until.get(host)
        if until is not None and until <= now:
            _quota_exhausted_until.pop(host, None)
            return False
        return until is not None


def _quota_fallback_role(team_cfg, role, now=None, *, excluded_hosts=()):
    """`role` moved onto a host with quota left, keeping its identity and mandate; None if none is left.

    A same-level role on another host in the team (e.g. a disabled "Gemini 备援" twin) supplies the
    host, model, effort and harness; otherwise the host default model at the role's effort is used.
    """
    if teams.is_company_only_team(team_cfg):
        return None
    origin = role.get('quota_fallback_from') or role.get('host')
    twins = [
        r for r in (team_cfg.get('roles') or [])
        if not teams.is_manual_only_role(r) and r.get('id') != role.get('id') and r.get('host') != origin
        and role.get('level') and r.get('level') == role.get('level')
    ]
    twins.sort(key=lambda r: (not str(r.get('id') or '').startswith(f"{role.get('id')}-"), not r.get('enabled')))
    candidates = [(r['host'], r) for r in twins]
    candidates += [(h, None) for h in QUOTA_FALLBACK_HOSTS.get(origin, ())]
    seen = set(excluded_hosts)
    for host, twin in candidates:
        if host in seen or host == origin or host not in QUOTA_FALLBACK_HOSTS or host_quota_exhausted(host, now):
            continue
        seen.add(host)
        effort = (twin or {}).get('effort') or role.get('effort') or 'high'
        if twin:
            model, harness = twin.get('model') or '', twin.get('harness') or 'cli'
        else:
            model = f'gemini-4-neon-{effort}' if host == 'antigravity' else ''
            harness = 'cli'
        return dict(role, host=host, model=model, effort=effort, harness=harness, quota_fallback_from=origin)
    return None


def _fallback_aiden_gemini_role(board, root_sid, role, reason, *, team_cfg=None):
    if teams.is_company_only_team(team_cfg):
        raise _company_pause(team_cfg, role, _AIDEN_COMPANY_UNAVAILABLE.get(reason, 'Aiden Gemini 暂不可用'),
                             recovery_mode='aiden')
    model = app_server_bridge.AIDEN_GEMINI_MODEL
    detail = {
        'aiden_gw_unavailable': 'Aiden 网关离线或启动失败',
        'model_missing': '网关未提供 Gemini 4 Neon',
        'low_quota': 'Aiden Gemini 的 24 小时剩余额度不足',
        'codex_cli_unavailable': '本机找不到 Codex CLI',
    }.get(reason, ' '.join(reason.split())[:160])
    app_server_bridge.mark_aiden_model_cooldown(model, reason=detail)
    _mark_session_aiden_degraded(root_sid, channel='aiden_gemini', model=model)
    local_role = dict(role, aiden_gemini_fallback_from=model)
    local_role.pop('aiden_gemini_unavailable_reason', None)
    if role.get('aiden_gemini_origin_host'):
        for field in ('host', 'harness', 'model', 'effort'):
            local_role[field] = local_role.pop(f'aiden_gemini_origin_{field}')
        local_role.pop('aiden_route_tier', None)
    note = (
        f"@{role['mention']} 所用的 Aiden Gemini 暂不可用（{detail}），"
        "本轮将继续在本地 Antigravity 执行，待探测到 Aiden 额度恢复后将于下轮新消息自动回切。"
    )
    try:
        teams.append_ledger_entry(
            root_sid, 'system', note, role_id=role.get('id'),
            meta={
                'kind': 'aiden_gemini_fallback', 'from_model': model,
                'to_host': local_role['host'], 'to_model': local_role['model'], 'reason': detail,
                'session_sticky_degraded': True,
            },
        )
        board.bump_event_seq()
    except Exception:
        _LOG.exception('Unable to record the Aiden Gemini fallback note')
    return local_role


_THREAD_SAFETY_POLICY_ERROR_RE = re.compile(
    r'misalignment_policy_violation|'
    r'blocked by our safety systems|'
    r'potentially unintended activity',
    re.IGNORECASE,
)


def _is_thread_safety_policy_error(exc_or_text):
    text = str(exc_or_text or '').strip()
    return bool(text and _THREAD_SAFETY_POLICY_ERROR_RE.search(text))


def _read_codex_rollout_last_error(board, worker_sid, *, _raw=False):
    """Inspect the tail of a Codex rollout file for an error on the latest completed/aborted turn."""
    if not worker_sid:
        return ''
    try:
        from tatai.hosts.codex.transcript import _find_codex_rollout
        rpath = _find_codex_rollout(board, worker_sid)
    except Exception:
        return ''
    if not isinstance(rpath, (str, os.PathLike)) or not rpath:
        return ''
    try:
        size = os.path.getsize(rpath)
        read_len = min(size, 65536)
        with open(rpath, 'rb') as fh:
            if size > read_len:
                fh.seek(size - read_len)
            chunk = fh.read().decode('utf-8', errors='replace')
    except OSError:
        return ''
    for line in reversed(chunk.splitlines()):
        line = line.strip()
        if not line.startswith('{'):
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        if obj.get('type') != 'event_msg':
            continue
        payload = obj.get('payload')
        if not isinstance(payload, dict):
            continue
        ev_type = payload.get('type')
        if ev_type == 'task_started':
            return ''
        if ev_type not in {'task_complete', 'turn_aborted', 'error'}:
            continue
        raw_err = payload.get('error') if ev_type != 'error' else (payload.get('error') or payload)
        if not raw_err:
            if ev_type == 'task_complete':
                return ''
            continue
        if isinstance(raw_err, str):
            return raw_err.strip() if _raw else compliance_sanitizer.redact_compliance_error(raw_err.strip())[:300]
        if isinstance(raw_err, dict):
            msg, code_str, http_status = app_server_bridge._extract_codex_error_details(raw_err)
            if not msg and not code_str and http_status is None:
                if ev_type == 'task_complete':
                    return ''
                continue
            parts = []
            if msg:
                parts.append(msg)
            if http_status is not None and str(http_status) not in msg:
                parts.append(f'HTTP {http_status}')
            if code_str and code_str.lower() != 'other' and code_str not in msg:
                parts.append(f'({code_str})')
            text = ' '.join(parts).strip()
            return text if _raw else compliance_sanitizer.redact_compliance_error(text)[:300]
        return ''
    return ''


_STALE_ANTIGRAVITY_UNDELIVERED_MARKER = 'Antigravity 原会话底层转录已过期或消息未投递'


def _resolve_worker_empty_reply_error(board, worker_sid, host, *, _raw=False):
    """Recover the underlying host error when a worker finishes with an empty reply."""
    if not worker_sid:
        return ''
    with board.lock:
        f_err = str((board.followups.get(worker_sid) or {}).get('error') or '').strip()
        wtask = dict((board.sessions.get(worker_sid) or {}))
        if not f_err:
            f_err = str(wtask.get('last_error') or '').strip()
    if not f_err and host == 'codex':
        f_err = _read_codex_rollout_last_error(board, worker_sid, _raw=_raw)
        if f_err:
            with board.lock:
                task = (getattr(board, 'sessions', None) or {}).get(worker_sid)
                if isinstance(task, dict) and not task.get('last_error'):
                    task['last_error'] = compliance_sanitizer.redact_compliance_error(f_err)[:300]
    elif not f_err and host == 'antigravity':
        native_id = str(wtask.get('native_session_id') or '').strip()
        if (
            wtask.get('last_event') == 'host_idle_verified'
            and _NATIVE_UUID_RE.fullmatch(native_id)
            and (Path.home() / '.gemini' / 'antigravity' / 'brain').is_dir()
            and not _find_native_worker_artifact('antigravity', native_id)[0]
        ):
            f_err = f'{_STALE_ANTIGRAVITY_UNDELIVERED_MARKER}（host_idle_verified）'
            with board.lock:
                task = (getattr(board, 'sessions', None) or {}).get(worker_sid)
                if isinstance(task, dict) and not task.get('last_error'):
                    task['last_error'] = f_err[:300]
    safe_error = compliance_sanitizer.redact_compliance_error(f_err)
    if safe_error != f_err:
        with board.lock:
            task = board.sessions.get(worker_sid)
            if isinstance(task, dict):
                task['last_error'] = safe_error[:300]
            followup = board.followups.get(worker_sid)
            if isinstance(followup, dict) and followup.get('error'):
                followup['error'] = safe_error
    return f_err if _raw else safe_error


def _fresh_worker_had_progress(board, worker_sid):
    """Return True if a newly started worker thread already produced assistant/tool output."""
    if not worker_sid:
        return False
    try:
        msgs = list((read_raw_host_transcript(board, worker_sid) or {}).get('messages') or [])
    except Exception:
        return False
    return any(
        isinstance(m, dict) and str(m.get('role') or '').strip().lower() in {'assistant', 'tool'}
        for m in msgs
    )


def _resolve_explicit_aiden_role(root_sid, role, targets, start=0):
    """Select ordered role channels; never invent a personal fallback for company teams."""
    degraded, excluded = _get_session_aiden_degradation(root_sid)
    primary_model = targets[0]['model']
    reason = 'unavailable'
    persistent_skips = start == 0
    for index in range(start, len(targets)):
        target = targets[index]
        provider, wire = app_server_bridge.parse_model_spec(target['model'])
        provider = target.get('model_provider') or provider or ''
        if teams._agentplan_target_disabled(model=target['model'], model_provider=provider,
                                           codex_profile=target.get('codex_profile')):
            reason = 'agentplan_disabled'
            continue
        selected = dict(role, **target)
        for key in ('aiden_fallback_from', 'aiden_route_tier', 'aiden_unavailable_reason'):
            selected.pop(key, None)
        if provider == 'aiden_gw':
            route = app_server_bridge.resolve_aiden_model_availability(target['model'], exclude_models=excluded)
            reason = route['reason']
            if start == 0 and reason != 'no_aiden_gw' and 'aiden_codex' in degraded:
                reason = 'session_degraded'
            if not route['available'] or reason == 'session_degraded':
                persistent_skips = persistent_skips and reason in {
                    'low_quota', 'all_exhausted', 'no_aiden_gw', 'aiden_gw_unavailable', 'session_degraded'}
                continue
            selected.update(model=route['model'], model_provider='aiden_gw',
                            aiden_route_tier='aiden_fallback' if index > 0 else 'aiden_primary')
            if index > 0:
                selected['aiden_fallback_from'] = primary_model
        else:
            selected.update(model=wire or target['model'], model_provider=provider,
                            codex_profile=target.get('codex_profile') or '')
            if reason != 'no_aiden_gw':
                selected.update(aiden_fallback_from=primary_model, aiden_route_tier='official')
                if persistent_skips and reason != 'session_degraded':
                    _mark_session_aiden_degraded(root_sid, channel='aiden_codex', model=primary_model, reason=reason)
        return selected, index, reason
    raise RuntimeError(f"@{role.get('mention') or role['id']} 没有可用的角色备用通道")


def _record_explicit_aiden_fallback(board, root_sid, role, from_model, reason, *, sticky=True):
    try:
        message = (f"@{role.get('mention') or role['id']} 本轮已降级至 {role['model']} 继续执行。"
                   if str(reason) in {'session_degraded', 'excluded'} else
                   f"@{role.get('mention') or role['id']} 网关暂不可用，本步切至 {role['model']} 继续执行。")
        teams.append_ledger_entry(root_sid, 'system', message,
            role_id=role['id'], meta=dict(kind='aiden_model_fallback', from_model=from_model,
                to_model=role['model'], to_tier=role.get('aiden_route_tier'), reason=str(reason)[:160],
                session_sticky_degraded=sticky))
        board.bump_event_seq()
    except Exception:
        _LOG.exception('Unable to record explicit Aiden role fallback')


def _personal_codex_cli_candidate(role):
    """Pick an explicitly configured, ready CLI channel without changing the role's identity."""
    if role.get('host') != 'codex' or role.get('model_provider') or role.get('codex_profile') or '/' in str(role.get('model') or ''):
        return None
    if not role.get('fallback_channels') or not _is_codex_cli_available():
        return None
    for target in teams.role_company_channel_targets(role)[1:]:
        provider = target.get('model_provider') or app_server_bridge.parse_model_spec(target['model'])[0]
        if teams._agentplan_target_disabled(model=target.get('model'), model_provider=provider,
                                           codex_profile=target.get('codex_profile')):
            continue
        if provider == 'aiden_gw':
            try:
                available = app_server_bridge.resolve_aiden_model_availability(target['model'])
            except (BridgeError, OSError, ValueError):
                continue
            if not available.get('available'):
                continue
        elif not provider and not target.get('codex_profile'):
            continue
        else:
            try:
                channel = app_server_bridge.resolve_codex_launch_channel(model=target['model'],
                    model_provider=target['model_provider'], codex_profile=target['codex_profile'])
            except (BridgeError, OSError, ValueError):
                continue
            if not channel.get('provider_info') or (target['codex_profile'] and not channel.get('profile_info')):
                continue
        return dict(role, **target, harness='cli')
    return None


def _record_personal_app_cli_fallback(board, root_sid, role, fallback, reason):
    try:
        teams.append_ledger_entry(root_sid, 'system',
            f"@{role.get('mention') or role['id']} 个人 Codex App 暂不可用，本步改用 {fallback['model']} CLI 备用通道。",
            role_id=role['id'], meta={'kind': 'personal_app_cli_fallback', 'from_model': role.get('model'),
                                    'to_model': fallback['model'], 'reason': str(reason)[:160]})
        board.bump_event_seq()
    except Exception:
        _LOG.exception('Unable to record personal App CLI fallback for %s', root_sid)


def _execute_role_step(board, root_sid, team_cfg, role, instruction_text, **kwargs):
    """Run one role step, moving it to another host when its host's subscription quota is used up."""
    if role.get('_orch_force_rotate_reason'):
        kwargs.update(force_rotate_reason=role['_orch_force_rotate_reason'], force_fresh=True, resume_attach=None)
    _check_step_cancellation(kwargs.get('stop_event'), kwargs.get('cancel_event'))
    workflow_actor = bool(
        str(kwargs.get('root_req_id') or '').startswith('workflow_')
        and role.get('id') in {teams.coordinator_role_id(team_cfg), teams.entry_role_id(team_cfg)}
    )
    if teams.is_company_only_team(team_cfg):
        prior_stage_exec_secs = float(kwargs.pop('stage_exec_secs', 0.0) or 0.0)
        stage_budget_minutes = team_cfg.get('stage_budget_minutes')
        try:
            stage_budget_secs = (
                float(stage_budget_minutes) * 60.0
                if stage_budget_minutes is not None and float(stage_budget_minutes) > 0
                else 0.0
            )
        except (TypeError, ValueError):
            stage_budget_secs = 0.0
        step_loop_started_at = time.monotonic()

        def _check_company_stage_budget(target_role):
            if stage_budget_secs <= 0:
                return
            elapsed = prior_stage_exec_secs + max(0.0, time.monotonic() - step_loop_started_at)
            if elapsed >= stage_budget_secs:
                raise _company_pause(
                    team_cfg,
                    target_role,
                    f'本阶段已运行 {elapsed / 60:.1f} 分钟，达到阶段时长上限（{stage_budget_minutes} 分钟），已停止自动切换并暂停',
                    recovery_mode='manual',
                    pause_title='阶段预算已耗尽 · 已暂停',
                    resume_hint='请确认是否继续推进，或点击「重试继续」/ 调整阶段预算后重启。',
                )

        turn_boundary_unknown = False
        if teams.is_operator_personal_app_channel(team_cfg, role):
            try:
                turn_read_only = bool(((teams.get_team_session(root_sid) or {}).get('state') or {}).get('turn_read_only'))
            except Exception:
                turn_boundary_unknown = True
            else:
                if turn_read_only:
                    role = dict(role, permission_mode='read_only')
        candidates = _company_role_candidates(team_cfg, role)
        candidate_errors = []

        def _find_next_valid_company_candidate(start_idx):
            for idx in range(start_idx, len(candidates)):
                cand = candidates[idx]
                ch, err = _company_channel_target(team_cfg, cand, ensure_running=True)
                if not err and not cand.get('company_channel_unavailable'):
                    return idx, cand, ch
                candidate_errors.append(err or cand.get('company_channel_unavailable') or '备用通道不可用')
                if (not teams.is_operator_personal_app_channel(team_cfg, role)
                        and not _aiden_company_preflight_unavailable(ch, err)):
                    return None
            return None

        current_instruction = instruction_text
        compliance_sanitized_retried = False
        cand_idx = 0
        while cand_idx < len(candidates):
            stop_event = kwargs.get('stop_event')
            _check_step_cancellation(stop_event, kwargs.get('cancel_event'))
            cand_role = candidates[cand_idx]
            primary_app = cand_idx == 0 and teams.is_operator_personal_app_channel(team_cfg, cand_role)
            app_exempt = primary_app and not turn_boundary_unknown and teams.is_company_operator_app_exempt(
                team_cfg, cand_role, harness_override=kwargs.get('harness_override'),
            )
            reset_at = None
            if app_exempt:
                channel, error, reset_at = _company_personal_app_preflight(board, cand_role)
            elif primary_app:
                channel = {'model_provider': 'codex_app', 'codex_profile': '',
                           'wire_model': cand_role.get('model') or 'gpt-6.1-terra'}
                if kwargs.get('harness_override') == 'cli':
                    error = '本步显式选择公司 CLI 备用通道'
                elif not teams.allows_operator_personal_app(team_cfg):
                    error = '未开启电脑操作员个人桌面 App 豁免'
                else:
                    error = '当前步骤不允许个人桌面 App'
            else:
                channel, error = _company_channel_target(team_cfg, cand_role, ensure_running=True)
            if error or cand_role.get('company_channel_unavailable'):
                if (
                    (primary_app or _aiden_company_preflight_unavailable(channel, error))
                    and (primary_app or not workflow_actor)
                    and not (stop_event is not None and stop_event.is_set())
                ):
                    nxt = _find_next_valid_company_candidate(cand_idx + 1)
                    if nxt is not None:
                        _check_company_stage_budget(cand_role)
                        cd_info = (app_server_bridge.get_aiden_model_cooldown_info(channel.get('wire_model') or '')
                                   if channel.get('model_provider') == 'aiden_gw' else {})
                        reset_at = reset_at or (cd_info.get('until') if isinstance(cd_info, dict) else None)
                        cd_reason = (cd_info.get('reason') if isinstance(cd_info, dict) else '') or error
                        _record_company_channel_fallback(
                            board,
                            root_sid,
                            cand_role,
                            from_channel=channel,
                            to_channel=nxt[2],
                            reset_at=reset_at,
                            handoff_state='preflight_app' if primary_app else 'preflight_cooldown',
                            reason=cd_reason,
                        )
                        kwargs.update(resume_attach=None, force_rotate_reason=None)
                        cand_idx = nxt[0]
                        continue
                if primary_app and not (stop_event is not None and stop_event.is_set()):
                    detail = candidate_errors[0] if candidate_errors else '未配置可用公司 CLI 备用通道'
                    detail = detail.replace('请指定允许的公司档案或服务商', '备用通道未配置有效公司渠道')
                    error = f'{error}；公司 CLI 备用通道不可用：{detail}'
                raise _company_pause(team_cfg, cand_role, error or cand_role['company_channel_unavailable'])

            _check_company_stage_budget(cand_role)
            exec_role = dict(cand_role, harness='app' if app_exempt else 'cli',
                             model_provider='' if app_exempt else channel['model_provider'])
            if app_exempt:
                exec_role['codex_profile'] = ''
            step_kwargs = dict(kwargs, harness_override='app' if app_exempt else 'cli',
                               allow_cli_fallback=False, codex_options=None)
            overflow_fresh_retried = False
            same_channel_timeout_retried = False
            switched_to_next = False
            while True:
                stop_event = step_kwargs.get('stop_event')
                _check_step_cancellation(stop_event, step_kwargs.get('cancel_event'))
                try:
                    result = _execute_role_step_once(
                        board, root_sid, team_cfg, exec_role, current_instruction, **step_kwargs,
                    )
                    _company_channel_success_at[_company_channel_key(channel)] = time.time()
                    if channel.get('model_provider') == 'aiden_gw' and channel.get('wire_model'):
                        app_server_bridge.record_aiden_recovery(model=channel['wire_model'], reason='success')
                    return result
                except (RuntimeError, BridgeError, OSError, _HarnessUnavailablePause, _ReadonlyCodexFailover) as exc:
                    _check_step_cancellation(stop_event, step_kwargs.get('cancel_event'))
                    if isinstance(exc, InterruptedError):
                        raise
                    raw_error = getattr(exc, '_raw_compliance_error', str(exc))
                    safe_error = app_server_bridge.redact_codex_error(compliance_sanitizer.redact_compliance_error(raw_error))
                    detail = ' '.join(safe_error.split())[:120]
                    if compliance_sanitizer.is_privacy_compliance_error(raw_error):
                        failed_wsid = getattr(exc, '_failed_worker_sid', None)
                        baseline = getattr(exc, '_failed_baseline_count', 0)
                        failed_cwd = getattr(exc, '_failed_cwd', '') or step_kwargs.get('cwd') or ''
                        with board.lock:
                            failed_session = board.sessions.get(failed_wsid)
                            if isinstance(failed_session, dict):
                                failed_session['last_error'] = safe_error[:300]
                            if failed_wsid:
                                state = ((teams.get_team_session(root_sid) or {}).get('state') or {})
                                tainted = list(dict.fromkeys(v for v in state.get('compliance_tainted_workers', [])
                                           if isinstance(v, str) and v != failed_wsid))
                                teams.update_team_state(root_sid, compliance_tainted_workers=[*tainted, failed_wsid][-32:])
                        progress = _classify_company_fallback_progress(
                            board, failed_wsid, baseline, exec_role, failed_cwd,
                        )
                        details = compliance_sanitizer.extract_compliance_error_details(raw_error)
                        evidence = compliance_sanitizer.collect_tainted_turn_evidence(
                            board, failed_wsid, baseline, raw_error, current_instruction)
                        action = compliance_sanitizer.summarize_tainted_action(evidence)
                        hint = '请直接回复跳过或替换材料的方案，补充脱敏信息，或 @deepseek 改用公司一方合规模型处理。'
                        diagnosis = {}
                        ambiguous = progress['state'] == 'ambiguous_external_write'
                        if (not ambiguous and not compliance_sanitized_retried and not workflow_actor
                                and not compliance_sanitizer.is_first_party_compliance_channel(channel)):
                            compliance_sanitized_retried = True
                            diagnosis = compliance_sanitizer.diagnose_and_sanitize_compliance_block(
                                board, team_cfg, cwd=failed_cwd, worker_sid=failed_wsid,
                                baseline_count=baseline, raw_error=raw_error,
                                instruction_text=current_instruction, role_name=exec_role.get('name') or '',
                            )
                            _check_step_cancellation(stop_event, step_kwargs.get('cancel_event'))
                        refs = list(dict.fromkeys([*details['extracted_refs'], *(diagnosis.get('excluded_refs') or ())]))
                        clean = lambda text: app_server_bridge.redact_codex_error(
                            compliance_sanitizer.redact_compliance_refs(text, excluded_refs=refs))
                        verdict = diagnosis.get('verdict') if diagnosis.get('ok') else 'uncertain'
                        labels = '、'.join(details['excluded_labels'])
                        compact_error = compliance_sanitizer.summarize_compliance_error(raw_error, excluded_refs=refs)
                        context = clean(f'409 隐私合规拦截；受限资产：{labels}；触发前动作：{action}；{compact_error}')
                        retry = verdict in {'sanitized', 'removable'}
                        if retry:
                            reason = '已脱敏移除并换干净线程重试一次'
                            if diagnosis.get('fallback_used'):
                                reason += '（清污调用未完成，程序确定性脱敏兜底）'
                        elif ambiguous:
                            reason = '前序存在在途或外部写操作，请先核验真实回执，禁止自动重跑'
                            hint = '请先核对外部操作的真实结果，再确认如何继续。'
                        elif verdict == 'required':
                            reason = '受限材料需要用户确认处理意见'
                        elif compliance_sanitized_retried and not diagnosis:
                            reason = '脱敏换新重跑后仍被拦截，已停止自动重试'
                        else:
                            reason = '当前通道无法自动脱敏换新，已暂停等待处理意见'
                        note = clean(f"@{exec_role.get('mention') or exec_role['id']} {context}；{reason}")
                        try:
                            teams.append_ledger_entry(root_sid, 'system', note, role_id=exec_role.get('id'),
                                meta={'kind': 'compliance_sanitize_retry' if retry else 'compliance_required_pause',
                                      'reason': clean(f'{context}；{reason}'),
                                      'fallback_used': bool(diagnosis.get('fallback_used'))})
                            board.bump_event_seq()
                        except Exception:
                            _LOG.warning('Unable to record compliance recovery for role %s', exec_role.get('id'))
                        if retry:
                            current_instruction = clean(f"{diagnosis['handoff_prefix']}\n\n{current_instruction}")
                            if progress['state'] == 'verified_resume' and progress.get('handoff_prefix'):
                                current_instruction = clean(f"{progress['handoff_prefix']}\n\n{current_instruction}")
                            step_kwargs.update(force_fresh=True, force_rotate_reason='compliance_policy_reset', resume_attach=None,
                                               compliance_excluded_refs=refs)
                            continue
                        hint = clean(f"{diagnosis.get('user_question') or ''} {hint}").strip()
                        raise _company_pause(team_cfg, exec_role, clean(f'{context}；{reason}'), recovery_mode='manual',
                            pause_title=('隐私合规拦截 · 已暂停' if diagnosis and verdict == 'uncertain'
                                         else '隐私合规拦截 · 需确认处理意见'), resume_hint=hint,
                            force_rotate_reason='compliance_policy_reset') from None
                    if app_server_bridge.is_payload_or_context_overflow_error(exc):
                        if (
                            not overflow_fresh_retried
                            and not workflow_actor
                            and not (stop_event is not None and stop_event.is_set())
                            and not step_kwargs.get('force_rotate_reason')
                            and not getattr(exc, '_fresh_worker_attempt', False)
                        ):
                            overflow_fresh_retried = True
                            note = (
                                f"@{exec_role.get('mention') or exec_role['id']} 原线程请求体或上下文超限（{detail}），"
                                "本步自动在同公司渠道新建干净线程重试。"
                            )
                            _LOG.warning(
                                'Payload/context overflow for company role %s; rotating to fresh worker thread',
                                exec_role.get('id'),
                            )
                            try:
                                teams.append_ledger_entry(
                                    root_sid, 'system', note, role_id=exec_role.get('id'),
                                    meta={
                                        'kind': 'payload_overflow_fresh_retry',
                                        'host': exec_role.get('host'),
                                        'model': exec_role.get('model') or '',
                                        'reason': detail,
                                    },
                                )
                                board.bump_event_seq()
                            except Exception:
                                _LOG.exception('Unable to record the payload overflow retry note')
                            step_kwargs.update(force_rotate_reason='payload_overflow_reset', resume_attach=None)
                            continue
                        _LOG.warning('公司 Codex 角色 %s 请求体或上下文超限：%s', exec_role.get('id'), detail)
                        reason = (
                            f'请求体或上下文超过公司网关上限（{detail}）'
                            if detail else '请求体或上下文超过公司网关上限'
                        )
                        raise _company_pause(
                            team_cfg,
                            exec_role,
                            reason,
                            recovery_mode='manual',
                            pause_title='请求体或上下文超限 · 已暂停',
                            resume_hint='请精简本步输入或减少单次大图后，点击「重试继续」或发送新指令。',
                        ) from None

                    if _is_thread_safety_policy_error(exc):
                        _LOG.warning('公司 Codex 角色 %s 触发安全策略：%s', exec_role.get('id'), detail)
                        raise _company_pause(
                            team_cfg,
                            exec_role,
                            '公司 Codex 触发安全策略，请核对任务后手动重试',
                            recovery_mode='manual',
                            pause_title='安全策略拦截 · 已暂停',
                            resume_hint='请核对任务内容后，点击「重试继续」或发送新指令。',
                        ) from None

                    if app_exempt and _CODEX_APP_DELIVERY_UNKNOWN_RE.search(safe_error):
                        raise _company_pause(team_cfg, exec_role,
                            '桌面 App 请求送达或执行结果未知，请先核验真实回执，已停止自动切换',
                            recovery_mode='manual', pause_title='通道中途受阻 · 待核对后继续') from None

                    personal_reset_at = None
                    if app_exempt and (is_quota_exhausted_error(safe_error) or app_server_bridge.is_model_queue_or_quota_error(safe_error)):
                        personal_reset_at = mark_host_quota_exhausted('codex', safe_error)
                    fallback_eligible = _is_company_fallback_eligible_error(exc, safe_error, channel)
                    if app_exempt and not isinstance(exc, _ReadonlyCodexFailover):
                        fallback_eligible = fallback_eligible or isinstance(exc, (_HarnessUnavailablePause, BridgeError)) or (
                            isinstance(exc, NativeUnavailable) and not isinstance(exc, NativeBusy)
                        ) or bool(
                            _CODEX_APP_DISCONNECTED_RE.search(safe_error)
                        )
                    if fallback_eligible:
                        fallback_progress = _classify_company_fallback_progress(
                            board, getattr(exc, '_failed_worker_sid', None),
                            getattr(exc, '_failed_baseline_count', 0), exec_role,
                            getattr(exc, '_failed_cwd', '') or step_kwargs.get('cwd') or '',
                        )
                        if fallback_progress['state'] == 'ambiguous_external_write':
                            raise _company_pause(team_cfg, exec_role,
                                '前序通道存在在途或外部写操作，请先核验真实回执，已停止自动切换',
                                recovery_mode='manual', pause_title='通道中途受阻 · 待核对后继续') from None
                    if (
                        fallback_eligible
                        and not workflow_actor
                        and not (stop_event is not None and stop_event.is_set())
                    ):
                        nxt = _find_next_valid_company_candidate(cand_idx + 1)
                        if (nxt is None and channel.get('model_provider') == 'aiden_gw'
                                and (bool(getattr(exc, 'is_timeout', False))
                                     or app_server_bridge._is_aiden_timeout_or_abort_reason(detail))
                                and fallback_progress['state'] == 'clean_retry'
                                and not same_channel_timeout_retried):
                            _check_company_stage_budget(exec_role)
                            same_channel_timeout_retried = True
                            teams.append_ledger_entry(root_sid, 'system',
                                '公司通道响应超时且无副作用，自动重建连接重试 1 次。',
                                role_id=exec_role['id'], meta={'kind': 'aiden_timeout_clean_retry'})
                            board.bump_event_seq()
                            step_kwargs.update(resume_attach=None, force_rotate_reason=None)
                            continue
                        if nxt is not None:
                            _check_company_stage_budget(exec_role)
                            until_ts = personal_reset_at
                            if channel.get('model_provider') == 'aiden_gw' and channel.get('wire_model'):
                                is_timeout_exc = isinstance(exc, (TimeoutError, subprocess.TimeoutExpired)) or bool(getattr(exc, 'is_timeout', False))
                                until_ts, _ = app_server_bridge.mark_aiden_model_exhausted(
                                    f"aiden_gw/{channel['wire_model']}",
                                    reason=detail,
                                    is_timeout=is_timeout_exc,
                                )
                                if not until_ts or until_ts <= 0:
                                    until_ts = None
                            progress = fallback_progress
                            if progress['state'] == 'verified_resume' and progress.get('handoff_prefix'):
                                current_instruction = f"{progress['handoff_prefix']}\n\n{current_instruction}"
                            _record_company_channel_fallback(
                                board,
                                root_sid,
                                exec_role,
                                from_channel=channel,
                                to_channel=nxt[2],
                                reset_at=until_ts,
                                handoff_state=progress['state'],
                                reason=detail or '通道暂不可用',
                            )
                            kwargs.update(resume_attach=None, force_rotate_reason=None)
                            cand_idx = nxt[0]
                            switched_to_next = True
                            break

                    recovery = 'preflight' if app_exempt and fallback_eligible else 'same_channel'
                    _LOG.warning('公司 Codex 角色 %s 执行失败：%s', exec_role.get('id'), detail)
                    reason = (
                        f'公司 Codex 执行失败（{detail}），请检查档案和服务状态后重试'
                        if detail else '公司 Codex 执行失败，请检查档案和服务状态后重试'
                    )
                    if is_quota_exhausted_error(safe_error) or app_server_bridge.is_model_queue_or_quota_error(safe_error):
                        reason = '公司模型服务繁忙、限流或额度不足'
                    if channel.get('model_provider') == 'aiden_gw':
                        if fallback_eligible and channel.get('wire_model') and channel['wire_model'] != app_server_bridge.AIDEN_NEON_MODEL:
                            app_server_bridge.mark_aiden_model_exhausted(
                                f"aiden_gw/{channel['wire_model']}",
                                reason=detail,
                                is_timeout=isinstance(exc, (TimeoutError, subprocess.TimeoutExpired)) or bool(getattr(exc, 'is_timeout', False)),
                            )
                        recovery = 'aiden'
                    raise _company_pause(
                        team_cfg,
                        exec_role,
                        reason,
                        recovery_mode=recovery,
                    ) from None
            if not switched_to_next:
                break
        raise _company_pause(team_cfg, role, '没有可用的公司渠道候选')
    attach = kwargs.get('resume_attach')
    _check_step_cancellation(kwargs.get('stop_event'), kwargs.get('cancel_event'))
    native_harness_override = kwargs.get('harness_override')
    explicit_aiden_role = (
        role.get('host') == 'codex' and bool(role.get('fallback_channels'))
        and (role.get('model_provider') == 'aiden_gw'
             or app_server_bridge.parse_model_spec(role.get('model'))[0] == 'aiden_gw')
    )
    explicit_targets = teams.role_company_channel_targets(role) if explicit_aiden_role else []
    explicit_target_index = 0
    if explicit_aiden_role and not workflow_actor:
        role, explicit_target_index, reason = _resolve_explicit_aiden_role(root_sid, role, explicit_targets)
        if role.get('model_provider') == 'aiden_gw':
            kwargs.update(harness_override='cli', codex_options=None)
        else:
            kwargs.update(harness_override=native_harness_override, codex_options=None, resume_attach=None)
            if reason != 'no_aiden_gw':
                _record_explicit_aiden_fallback(board, root_sid, role, explicit_targets[0]['model'], reason)
    if (
        not workflow_actor and not attach and not role.get('aiden_gemini_origin_host')
        and not (role.get('host') == 'codex' and role.get('model_provider') == 'aiden_gw')
        and host_quota_exhausted(role.get('host'))
    ):
        cli_fallback = _personal_codex_cli_candidate(role)
        if cli_fallback is not None:
            _record_personal_app_cli_fallback(board, root_sid, role, cli_fallback, '个人 Codex 额度已耗尽')
            role = cli_fallback
            kwargs.update(harness_override='cli', codex_options=None, resume_attach=None, force_rotate_reason=None)
        else:
            role = _quota_fallback_role(team_cfg, role)
            kwargs.update(harness_override=None, codex_options=None)
        if role is None:
            raise RuntimeError('编队备用宿主的订阅额度均已耗尽')
    attempts = 0
    unavailable_hosts = set()
    _, session_degraded_models = _get_session_aiden_degradation(root_sid)
    excluded_aiden_models = set(session_degraded_models)
    aiden_fallback_hops = 0
    aiden_timeout_retried = False
    overflow_fresh_retried = False
    safety_fresh_retried = False
    safety_host_fallback_hops = 0
    stale_worker_retried = False
    while True:
        _check_step_cancellation(kwargs.get('stop_event'), kwargs.get('cancel_event'))
        try:
            result = _execute_role_step_once(board, root_sid, team_cfg, role, instruction_text, **kwargs)
            if role.get('aiden_gemini_origin_host'):
                app_server_bridge.record_aiden_recovery(
                    channel='aiden_gemini', model=role.get('model'), reason='success',
                )
            elif (
                role.get('host') == 'codex'
                and app_server_bridge.parse_model_spec(role.get('model'))[0] == app_server_bridge.AIDEN_GW_PROVIDER
            ):
                app_server_bridge.record_aiden_recovery(
                    channel='aiden_codex', model=role.get('model'), reason='success',
                )
            return result
        except (RuntimeError, BridgeError, OSError, _HarnessUnavailablePause) as exc:
            stop_event = kwargs.get('stop_event')
            _check_step_cancellation(stop_event, kwargs.get('cancel_event'))
            if isinstance(exc, InterruptedError):
                raise
            if app_server_bridge.is_payload_or_context_overflow_error(exc):
                safe_error = app_server_bridge.redact_codex_error(str(exc))
                detail = ' '.join(safe_error.split())[:180]
                if (
                    not workflow_actor
                    and not overflow_fresh_retried
                    and not (stop_event is not None and stop_event.is_set())
                    and not kwargs.get('force_rotate_reason')
                    and not getattr(exc, '_fresh_worker_attempt', False)
                ):
                    overflow_fresh_retried = True
                    note = (
                        f"@{role.get('mention') or role['id']} 原线程请求体或上下文超限（{detail}），"
                        "本步自动新建干净线程重试。"
                    )
                    _LOG.warning(
                        'Payload/context overflow for role %s on %s; rotating to fresh worker thread',
                        role.get('id'), role.get('host'),
                    )
                    try:
                        teams.append_ledger_entry(
                            root_sid, 'system', note, role_id=role.get('id'),
                            meta={
                                'kind': 'payload_overflow_fresh_retry',
                                'host': role.get('host'),
                                'model': role.get('model') or '',
                                'reason': detail,
                            },
                        )
                        board.bump_event_seq()
                    except Exception:
                        _LOG.exception('Unable to record the payload overflow retry note')
                    kwargs.update(force_rotate_reason='payload_overflow_reset', resume_attach=None)
                    continue
                raise RuntimeError(
                    f"@{role.get('mention') or role['id']} 请求体或上下文超限（{detail}），请精简本步输入或减少单次大图后重试。"
                    if detail else
                    f"@{role.get('mention') or role['id']} 请求体或上下文超限，请精简本步输入或减少单次大图后重试。"
                ) from None
            if role.get('host') == 'codex' and role.get('harness') == 'app' and _CODEX_APP_DELIVERY_UNKNOWN_RE.search(str(exc)):
                raise _HarnessUnavailablePause(role=role, host='codex',
                    reason='桌面 App 请求送达或执行结果未知，请先核验真实回执后手动重试',
                    can_fallback_cli=False, recovery_mode='manual') from None
            personal_app_failure = (
                isinstance(exc, _HarnessUnavailablePause) or isinstance(exc, BridgeError)
                or (isinstance(exc, NativeUnavailable) and not isinstance(exc, NativeBusy))
                or is_quota_exhausted_error(exc) or bool(_CODEX_APP_DISCONNECTED_RE.search(str(exc)))
            )
            if personal_app_failure and not workflow_actor and role.get('host') == 'codex' and not role.get('model_provider') and not role.get('codex_profile'):
                if is_quota_exhausted_error(exc):
                    mark_host_quota_exhausted('codex', str(exc))
                cli_fallback = _personal_codex_cli_candidate(role)
                if cli_fallback is not None:
                    progress = _classify_company_fallback_progress(
                        board, getattr(exc, '_failed_worker_sid', None),
                        getattr(exc, '_failed_baseline_count', 0), role,
                        getattr(exc, '_failed_cwd', '') or kwargs.get('cwd') or '',
                    )
                    if progress['state'] == 'ambiguous_external_write':
                        raise _HarnessUnavailablePause(role=role, host='codex',
                            reason='通道中途受阻，存在在途或外部写操作，请先核验真实回执后手动重试',
                            can_fallback_cli=False, recovery_mode='manual') from None
                    if progress.get('handoff_prefix'):
                        instruction_text = f"{progress['handoff_prefix']}\n\n{instruction_text}"
                    _record_personal_app_cli_fallback(board, root_sid, role, cli_fallback,
                        app_server_bridge.redact_codex_error(str(exc)))
                    role = cli_fallback
                    kwargs.update(harness_override='cli', codex_options=None, resume_attach=None, force_rotate_reason=None)
                    continue
            if role.get('aiden_gemini_origin_host'):
                role = _fallback_aiden_gemini_role(board, root_sid, role, str(exc))
                kwargs.update(harness_override=native_harness_override, codex_options=None, resume_attach=None)
                continue
            if (
                not workflow_actor
                and not (stop_event is not None and stop_event.is_set())
                and role.get('host') == 'codex'
                and app_server_bridge.parse_model_spec(role.get('model'))[0] == app_server_bridge.AIDEN_GW_PROVIDER
                and (app_server_bridge.is_aiden_timeout_error(exc)
                     or app_server_bridge.is_aiden_queue_or_quota_error(str(exc))
                     or app_server_bridge.is_aiden_unavailable_error(str(exc)))
            ):
                prev_model = role['model']
                is_pure_timeout = app_server_bridge.is_aiden_timeout_error(exc)
                hop_limit = len(explicit_targets) - 1 if explicit_aiden_role else 2
                if not is_pure_timeout and aiden_fallback_hops >= hop_limit:
                    raise
                persistent_failure = False
                if not is_pure_timeout:
                    marker = getattr(app_server_bridge, 'mark_aiden_model_exhausted', None)
                    if marker is not None:
                        _, cooldown_source = marker(prev_model, reason=str(exc)[:160], is_timeout=False)
                    else:
                        app_server_bridge.mark_aiden_model_cooldown(prev_model, reason=str(exc)[:160])
                        cooldown_source = ''
                    persistent_failure = (
                        cooldown_source in {'live_quota', 'reason_quota', 'quota_reset', 'ttl'}
                        or app_server_bridge._is_aiden_quota_exhaustion_reason(str(exc))
                        or _is_non_recoverable_aiden_policy_reason(str(exc)))
                next_role = None
                next_index = explicit_target_index
                route_reason = ''
                if explicit_aiden_role and is_pure_timeout:
                    for index in range(explicit_target_index + 1, len(explicit_targets)):
                        target = explicit_targets[index]
                        provider = target.get('model_provider') or app_server_bridge.parse_model_spec(target['model'])[0]
                        if provider != app_server_bridge.AIDEN_GW_PROVIDER:
                            continue
                        route = app_server_bridge.resolve_aiden_model_availability(
                            target['model'], exclude_models=excluded_aiden_models | {prev_model})
                        if route.get('available'):
                            next_role = dict(role, **target)
                            next_role.update(model=route['model'], model_provider=app_server_bridge.AIDEN_GW_PROVIDER,
                                             aiden_route_tier='aiden_fallback')
                            next_index = index
                            break
                elif explicit_aiden_role:
                    next_role, next_index, route_reason = _resolve_explicit_aiden_role(
                        root_sid, role, explicit_targets, start=explicit_target_index + 1)
                else:
                    route = app_server_bridge.resolve_aiden_61_route(
                        exclude_models=excluded_aiden_models | {prev_model}, official_model='gpt-6.2-sol')
                    route_reason = route.get('aiden_unavailable_reason') or route.get('reason')
                    if not is_pure_timeout or route.get('provider') == app_server_bridge.AIDEN_GW_PROVIDER:
                        next_role = dict(role, model=route['model'], model_provider=route.get('provider') or '',
                                         codex_profile='', aiden_route_tier=route['tier'])
                if is_pure_timeout and next_role is None:
                    progress = _classify_company_fallback_progress(
                        board, getattr(exc, '_failed_worker_sid', None),
                        getattr(exc, '_failed_baseline_count', 0), role,
                        getattr(exc, '_failed_cwd', '') or kwargs.get('cwd') or '')
                    if progress['state'] == 'ambiguous_external_write':
                        raise _HarnessUnavailablePause(role=role, host='codex',
                            reason='Aiden 超时且存在在途或外部写操作，请先核验真实回执后手动重试',
                            can_fallback_cli=False, recovery_mode='manual') from None
                    # The existing classifier calls a side-effect-free attempt "clean".
                    if progress['state'] in {'clean_retry', 'clean'} and not aiden_timeout_retried:
                        aiden_timeout_retried = True
                        try:
                            teams.append_ledger_entry(root_sid, 'system',
                                f"@{role.get('mention') or role['id']} 本步 Aiden 超时且无副作用、无其他 Aiden 候选，"
                                f"将对 {prev_model} 新建连接重试一次，不切官方通道。", role_id=role['id'],
                                meta={'kind': 'aiden_timeout_retry', 'model': prev_model,
                                      'session_sticky_degraded': False})
                            board.bump_event_seq()
                        except Exception:
                            _LOG.exception('Unable to record the Aiden timeout retry note')
                        kwargs.update(resume_attach=None, codex_options=None, force_rotate_reason='aiden_timeout_retry')
                        continue
                    raise
                persistent_failure = persistent_failure or (not is_pure_timeout and route_reason in {
                    'no_aiden_gw', 'aiden_gw_unavailable', 'all_exhausted'})
                excluded_aiden_models.add(prev_model)
                if persistent_failure:
                    _mark_session_aiden_degraded(root_sid, model=prev_model,
                        channel='aiden_codex' if next_role.get('model_provider') != app_server_bridge.AIDEN_GW_PROVIDER else None,
                        reason=str(exc)[:160])
                next_role['aiden_fallback_from'] = prev_model
                _record_explicit_aiden_fallback(board, root_sid, next_role, prev_model, str(exc),
                                                sticky=persistent_failure)
                role, explicit_target_index = next_role, next_index
                aiden_fallback_hops += 1
                kwargs.update(harness_override=('cli' if role.get('model_provider') == app_server_bridge.AIDEN_GW_PROVIDER
                                                else native_harness_override), codex_options=None, resume_attach=None)
                continue
            if not isinstance(exc, RuntimeError):
                raise
            if (
                not workflow_actor
                and not stale_worker_retried
                and not (stop_event is not None and stop_event.is_set())
                and _STALE_ANTIGRAVITY_UNDELIVERED_MARKER in str(exc)
            ):
                stale_worker_retried = True
                note = (
                    f"@{role['mention']} 原会话底层记录已过期或消息未投递，"
                    "本步自动新建干净线程重试。"
                )
                _LOG.warning(
                    'Stale Antigravity worker detected for role %s; rotating to fresh worker thread',
                    role.get('id'),
                )
                try:
                    teams.append_ledger_entry(
                        root_sid, 'system', note, role_id=role.get('id'),
                        meta={
                            'kind': 'stale_worker_fresh_retry',
                            'host': role.get('host'),
                            'model': role.get('model') or '',
                        },
                    )
                    board.bump_event_seq()
                except Exception:
                    _LOG.exception('Unable to record the stale worker retry note')
                kwargs.update(force_rotate_reason='stale_worker_reset', resume_attach=None)
                continue
            if (
                not workflow_actor
                and not (stop_event is not None and stop_event.is_set())
                and _is_thread_safety_policy_error(exc)
            ):
                short_err = ' '.join(str(exc).split())[:180]
                if not safety_fresh_retried:
                    safety_fresh_retried = True
                    note = (
                        f"@{role['mention']} 原线程触发安全策略拦截（{short_err}），"
                        "本步自动新建干净线程重试。"
                    )
                    _LOG.warning(
                        'Safety policy violation for role %s on %s; rotating to fresh worker thread',
                        role.get('id'), role.get('host'),
                    )
                    try:
                        teams.append_ledger_entry(
                            root_sid, 'system', note, role_id=role.get('id'),
                            meta={
                                'kind': 'safety_policy_fresh_retry',
                                'host': role.get('host'),
                                'model': role.get('model') or '',
                                'reason': short_err,
                            },
                        )
                        board.bump_event_seq()
                    except Exception:
                        _LOG.exception('Unable to record the safety policy retry note')
                    kwargs.update(force_rotate_reason='safety_policy_reset', resume_attach=None)
                    continue
                if safety_host_fallback_hops < 1:
                    failed_host = role['host']
                    fallback = _quota_fallback_role(
                        team_cfg, role, excluded_hosts=unavailable_hosts | {failed_host},
                    )
                    if fallback:
                        safety_host_fallback_hops += 1
                        unavailable_hosts.add(failed_host)
                        note = (
                            f"@{role['mention']} 新建线程后仍触发 {failed_host} 安全策略拦截，"
                            f"本步自动改用 {fallback['host']}"
                            f"{('（' + fallback['model'] + '）') if fallback.get('model') else ''} 继续执行。"
                        )
                        _LOG.warning(
                            'Safety policy violation persisted for role %s on %s; falling back to %s',
                            role.get('id'), failed_host, fallback['host'],
                        )
                        try:
                            teams.append_ledger_entry(
                                root_sid, 'system', note, role_id=role.get('id'),
                                meta={
                                    'kind': 'safety_policy_host_fallback',
                                    'from_host': failed_host,
                                    'to_host': fallback['host'],
                                    'to_model': fallback.get('model') or '',
                                    'reason': short_err,
                                },
                            )
                            board.bump_event_seq()
                        except Exception:
                            _LOG.exception('Unable to record the safety policy host fallback note')
                        role = fallback
                        kwargs.update(
                            harness_override=None,
                            codex_options=None,
                            resume_attach=None,
                            force_rotate_reason='safety_policy_fallback',
                        )
                        continue
            if workflow_actor or not is_quota_exhausted_error(exc) or (
                stop_event is not None and stop_event.is_set()
            ):
                raise
            failed_host = role['host']
            if isinstance(exc, _QuotaOnFallbackHost):
                unavailable_hosts.add(failed_host)
                failed_host = exc.host
            until = mark_host_quota_exhausted(failed_host, str(exc))
            fallback = _quota_fallback_role(team_cfg, role, excluded_hosts=unavailable_hosts)
            if not fallback or attempts >= 2:
                raise
            attempts += 1
            reset_text = datetime.fromtimestamp(until).strftime('%m-%d %H:%M')
            note = (
                f"@{role['mention']} 所在的 {failed_host} 额度已用完（{str(exc)[:160]}），"
                f"本步自动改用 {fallback['host']}"
                f"{('（' + fallback['model'] + '）') if fallback.get('model') else ''} 继续；"
                f"预计 {reset_text} 额度恢复前，后续步骤也直接走备用模型。"
            )
            _LOG.warning('Quota exhausted for role %s on %s; retrying on %s', role.get('id'), failed_host, fallback['host'])
            try:
                teams.append_ledger_entry(
                    root_sid, 'system', note, role_id=role.get('id'),
                    meta={'kind': 'quota_fallback', 'from_host': failed_host, 'to_host': fallback['host'],
                          'to_model': fallback.get('model') or '', 'reset_at': until},
                )
                board.bump_event_seq()
            except Exception:
                _LOG.exception('Unable to record the quota fallback note')
            role = fallback
            kwargs.update(harness_override=None, codex_options=None, resume_attach=None)


def _is_codex_cli_available():
    try:
        return bool(resolve_codex_cli())
    except (BridgeError, OSError):
        return False


_ANTIGRAVITY_RETRYABLE_ERROR = re.compile(
    r'Antigravity CLI 子会话启动(?:超时|失败)|本机没有找到 agy 命令行|'
    r'未检测到正在运行的 Antigravity 桌面端服务|桌面桥接(?:未连接|暂未连接|暂不可用|不可用|等待超时)|'
    r'\b(?:bridge (?:unavailable|disconnected|not connected)|agentapi command is not available|'
    r'quota (?:has been )?(?:exceeded|exhausted)|insufficient[_ ]quota|resource[_ ]exhausted|'
    r'rate[-_ ]limit(?:ed| exceeded)?|too many requests)\b|(?:^|\bHTTP\s+)429\b|配额(?:不足|耗尽|用尽)|限流',
    re.IGNORECASE,
)
_ANTIGRAVITY_TRANSIENT_QUOTA_RE = re.compile(r'^HTTP\s+429:\s*quota exceeded\.?$', re.IGNORECASE)


def _build_readonly_codex_failover_role(role, *, reason):
    action = role.get('action_mode')
    phase = role.get('phase_label') or '只读执行'
    return dict(
        role, host='codex', harness='cli', model='', effort='medium' if action == 'research' else 'high',
        permission_mode='read_only', archive_mode='read_only', session_policy='fresh',
        worker_binding_role_id=f"{role['id']}#{action or 'readonly'}#codex-fallback",
        failover_from_host='antigravity', failover_reason=' '.join(reason.split())[:200],
        phase_label=f'{phase}（Codex 容灾）',
    )


def _execute_role_step_once(board, root_sid, team_cfg, role, instruction_text, **options):
    """Run one role step, retrying eligible Antigravity failures once on Codex CLI."""
    _check_step_cancellation(options.get('stop_event'), options.get('cancel_event'))
    if teams.is_company_only_team(team_cfg):
        return _execute_role_attempt(board, root_sid, team_cfg, role, instruction_text, **options)
    attach = options.get('resume_attach')
    attach = attach if isinstance(attach, dict) else {}
    prior_failover = attach.get('failover') or {}
    recovering_failover = (
        role['host'] == 'antigravity' and attach.get('host') == 'codex'
        and prior_failover.get('from_host') == 'antigravity' and prior_failover.get('reason')
    )
    if recovering_failover:
        failed_role, reason = role, prior_failover['reason']
    else:
        try:
            return _execute_role_attempt(board, root_sid, team_cfg, role, instruction_text, **options)
        except _ReadonlyCodexFailover as retry:
            failed_role, reason = retry.role, str(retry)

    _check_step_cancellation(options.get('stop_event'), options.get('cancel_event'))
    fallback_role = _build_readonly_codex_failover_role(failed_role, reason=reason)
    binding_id = fallback_role['worker_binding_role_id']
    if options.get('slot_id') and options.get('parallel_batch_id'):
        binding_id += f"#{options['parallel_batch_id']}:{options['slot_id']}"
    if recovering_failover:
        binding_id = attach.get('worker_binding_role_id') or binding_id
    else:
        meta = _role_routing_metadata(fallback_role)
        teams.append_ledger_entry(
            root_sid, 'system', f"@{role['mention']} 已切换至 Codex CLI 执行只读步骤。{meta['failover']['reason']}",
            role_id=role['id'], meta={
                'event': 'readonly_host_failover', 'host': 'codex', 'harness': 'cli', **meta,
                **{key: options[key] for key in ('slot_id', 'slice_label', 'parallel_batch_id') if options.get(key)},
            },
        )
        board.bump_event_seq()
    try:
        return _execute_role_attempt(
            board, root_sid, team_cfg, fallback_role, instruction_text,
            **dict(options, harness_override='cli', effort_override=None, codex_options=(None, fallback_role['effort']),
                   phase_label=fallback_role['phase_label'], worker_binding_role_id=binding_id,
                   resume_attach=attach if recovering_failover else None),
        )
    except RuntimeError as exc:
        if is_quota_exhausted_error(exc):
            raise _QuotaOnFallbackHost(fallback_role['host'], exc) from exc
        raise


def _resolve_worker_context_window(wsession, role=None, *, context_tokens: int = 0) -> int:
    """Resolve the active context window for any host/model from live metadata or model defaults."""
    ws = wsession if isinstance(wsession, dict) else {}
    for key in ('context_limit', 'context_window'):
        win = _safe_nonneg_int(ws.get(key))
        if win > 0:
            return win
    role_dict = role if isinstance(role, dict) else {}
    provider = str(ws.get('provider') or role_dict.get('host') or '').strip().lower()
    model = str(ws.get('model') or role_dict.get('model') or '').strip().lower()
    if provider == 'codex':
        return codex_context_limit(None, model)
    if provider == 'claude':
        if (
            '[1m]' in model
            or '1m' in model
            or 'opus-5' in model
            or 'fable-5' in model
            or 'sonnet-5' in model
            or context_tokens > 200_000
        ):
            return 1_000_000
        return 200_000
    if provider == 'antigravity':
        if '[1m]' in model or '1m' in model:
            return 1_000_000
        return 512_000
    if '[1m]' in model or '1m' in model:
        return 1_000_000
    if 'gemini' in model:
        return 512_000
    return DEFAULT_FALLBACK_CONTEXT_WINDOW


def _coordinator_idle_age_secs(wsession, worker=None, *, now=None):
    """Use model activity, not cursor/bookkeeping updates, to measure cache idle age."""
    ws = wsession or {}
    last_active = _timestamp_epoch(ws.get('last_activity_at'))
    if not last_active:
        last_active = _timestamp_epoch(ws.get('updated_at')) or _timestamp_epoch((worker or {}).get('updated_at'))
    return max(0.0, (time.time() if now is None else now) - last_active) if last_active else 0.0


def _coordinator_channel_cache_ttl_secs(host, model):
    resolve = getattr(teams, 'channel_prompt_cache_ttl_secs', None)
    ttl = resolve(host, model) if callable(resolve) else COORDINATOR_COLD_CACHE_TTL_SECS
    try:
        ttl = float(ttl)
    except (TypeError, ValueError):
        return COORDINATOR_COLD_CACHE_TTL_SECS
    return ttl if 0 < ttl < float('inf') else COORDINATOR_COLD_CACHE_TTL_SECS


def _coordinator_last_step_cold_miss(
    wsession, root_sid, role_id, turn_start_seq, *, context_window: int = 0,
) -> tuple[int, bool]:
    """Inspect coordinator's last usage/turn_metrics for cold-start size fallback and empirical KV cold miss."""
    ws = wsession if isinstance(wsession, dict) else {}
    ctx_tokens = _safe_nonneg_int(ws.get('context_tokens'))
    usage = ws.get('last_turn_usage')
    first_call_keys = ('first_call_input_tokens', 'first_call_cache_read_tokens', 'first_call_cache_write_tokens')
    def has_first_call(data):
        return isinstance(data, dict) and any(
            isinstance(data.get(k), int) and not isinstance(data[k], bool) and data[k] >= 0
            for k in first_call_keys
        )
    if not has_first_call(usage) and (not isinstance(usage, dict) or not any(
        _safe_nonneg_int(usage.get(k)) > 0
        for k in ('input_tokens', 'cache_read_tokens', 'cache_write_tokens', 'output_tokens', 'tokens', 'total_tokens')
    )):
        usage = None
        after = (
            turn_start_seq
            if isinstance(turn_start_seq, int) and not isinstance(turn_start_seq, bool) and turn_start_seq > 0
            else 0
        )
        for entry in reversed(teams.list_ledger_entries(root_sid, after_seq=after)):
            if entry.get('entry_kind') != 'role_reply' or entry.get('role_id') != role_id:
                continue
            meta = entry.get('meta') or {}
            if (meta.get('worker_session_id') and ws.get('session_id')
                    and meta['worker_session_id'] != ws['session_id']):
                continue
            if meta.get('is_coordinator') is False:
                continue
            if meta.get('is_coordinator') is None and (
                meta.get('slot_id')
                or teams.normalize_action_mode(meta.get('action_mode')) in {'code', 'ops', 'review', 'plan', 'research'}
            ):
                continue
            tm = meta.get('turn_metrics')
            if isinstance(tm, dict):
                usage = tm
                break
    if not isinstance(usage, dict):
        return (0, False)
    prefix = 'first_call_' if has_first_call(usage) else ''
    input_tokens = _safe_nonneg_int(usage.get(prefix + 'input_tokens'))
    cache_write = _safe_nonneg_int(usage.get(prefix + 'cache_write_tokens'))
    cache_read = _safe_nonneg_int(usage.get(prefix + 'cache_read_tokens'))
    uncached = input_tokens + cache_write
    # When context_tokens is not populated (0), uncached input+cache_write is a safe lower bound
    # on cold-recomputed prompt context without inflating from summed multi-tool cache_read_tokens.
    fallback_ctx_tokens = uncached if ctx_tokens == 0 else 0
    total_prompt = uncached + cache_read
    eff_window = context_window if context_window > 0 else DEFAULT_FALLBACK_CONTEXT_WINDOW
    cold_miss_min = min(int(eff_window * COORDINATOR_COLD_MISS_MIN_RATIO),
                        COORDINATOR_SETTLED_BOUNDARY_WORKING_SET_TOKENS)
    suffered_cold_miss = (
        uncached >= cold_miss_min
        and (cache_read / max(total_prompt, 1)) < COORDINATOR_COLD_MISS_MAX_CACHE_RATIO
    )
    return (fallback_ctx_tokens, suffered_cold_miss)


def _worker_session_start_seq(worker, wsession, entries=None):
    """Recover the session's immutable ledger floor, not its advancing reply cursor."""
    for record in (wsession, worker):
        seq = record.get('worker_session_start_seq')
        if isinstance(seq, int) and not isinstance(seq, bool) and seq >= 0:
            return seq
    if entries is None:
        return None
    wsid = worker.get('worker_session_id')
    for entry in reversed(entries):
        meta = entry.get('meta') or {}
        seq = meta.get('worker_session_start_seq')
        if (entry.get('entry_kind') == 'role_reply' and wsid
                and meta.get('worker_session_id') == wsid
                and isinstance(seq, int) and not isinstance(seq, bool) and seq >= 0):
            return seq
    # Older workers have no immutable seq yet; their creation time supplies the floor.
    created_at = worker.get('created_at')
    if not created_at and wsid:
        # Public worker snapshots omit created_at; history retains the true per-session birth.
        with teams._lock:
            conn = teams._open_db(write=False)
            if conn is not None:
                try:
                    row = conn.execute(
                        'SELECT created_at FROM team_worker_history WHERE worker_session_id=?', (wsid,),
                    ).fetchone()
                    if row is None:
                        row = conn.execute(
                            'SELECT created_at FROM team_workers WHERE worker_session_id=?', (wsid,),
                        ).fetchone()
                    created_at = row[0] if row else None
                finally:
                    conn.close()
    created_at = created_at or wsession.get('created_at')
    created_at = float(created_at) if isinstance(created_at, (int, float)) else _timestamp_epoch(created_at)
    if created_at:
        return max((_safe_nonneg_int(e.get('seq')) for e in entries
                    if float(e.get('created_at') or 0) < created_at), default=0)
    return None


def _has_settled_deploy_boundary_since(root_sid, cursor_seq, state, *, worker=None, wsession=None) -> bool:
    """Keep settled receipts visible throughout this worker's lifetime, across callbacks."""
    entries = teams.list_ledger_entries(root_sid)
    floor = _worker_session_start_seq(worker, wsession or {}, entries) if worker else cursor_seq
    floor = cursor_seq if floor is None else floor
    if _safe_nonneg_int(state.get('last_settled_deploy_seq')) > floor:
        return True
    for entry in entries:
        if _safe_nonneg_int(entry.get('seq')) <= floor:
            continue
        meta = entry.get('meta') or {}
        if (entry.get('entry_kind') == 'role_reply' and meta.get('is_coordinator')
                and (meta.get('post_deploy_report') or 'deploy_report_request_id' in meta)):
            return True
        if entry.get('entry_kind') != 'system_trigger':
            continue
        text = entry.get('text') or ''
        if ('settled' in text or '发布终态回执' in text
                or (entry.get('meta') or {}).get('worktree_deploy_settled')):
            return True
    return False


def _is_new_user_turn(state, is_new_turn) -> bool:
    return bool(is_new_turn and not state.get('turn_internal_input')
                and not state.get('active_internal_worktree_task')
                and state.get('last_turn_trigger_kind', 'human') in {None, '', 'human'})


def _session_plans_auto_merge_or_deploy(board, root_sid, state, team_cfg) -> bool:
    """Reuse the worktree authorization truth; do not infer intent from task prose."""
    if state.get('turn_read_only') or state.get('active_internal_worktree_task'):
        return False
    if team_cfg.get('auto_merge_or_deploy_planned') is True:
        return True
    try:
        from tatai.web.handlers import worktree as worktree_handlers
        record = worktree_handlers.bound_worktree(board, root_sid)
        if record and record.get('managed_by_tower'):
            use_auto_merge, use_auto_deploy = worktree_handlers._worktree_prompt_permissions(
                board, record, None, True, True,
            )
            return bool(use_auto_merge or use_auto_deploy)
    except Exception:
        _LOG.debug('Failed to resolve worktree review authorization for %s', root_sid, exc_info=True)
    return False


def _previous_worker_code_scope_files(root_sid, role_id, turn_start_seq) -> set[str]:
    """Return normalized scope and changed file paths from the latest non-coordinator code reply."""
    valid_start = (
        turn_start_seq
        if isinstance(turn_start_seq, int) and not isinstance(turn_start_seq, bool) and turn_start_seq > 0
        else 0
    )
    for entry in reversed(teams.list_ledger_entries(root_sid, after_seq=valid_start) or ()):
        if entry.get('entry_kind') != 'role_reply' or entry.get('role_id') != role_id:
            continue
        meta = entry.get('meta') or {}
        if meta.get('is_coordinator'):
            continue
        if teams.normalize_action_mode(meta.get('action_mode')) != 'code':
            continue
        raw_paths = []
        raw_scope = meta.get('scope_paths')
        if isinstance(raw_scope, str):
            raw_paths.extend(teams.normalize_delegate_scope(raw_scope))
        elif isinstance(raw_scope, (list, tuple, set)):
            raw_paths.extend(teams.normalize_delegate_scope(list(raw_scope)))
        changed = [
            p.removesuffix(_DELETION_SUFFIX) if isinstance(p, str) else p
            for p in _step_changed_files(meta)
        ]
        raw_paths.extend(teams.normalize_delegate_scope(changed))
        return set(raw_paths)
    return set()


def _scopes_disjoint(scope_a: set[str], scope_b: set[str]) -> bool:
    """Return True when both non-empty path sets are concrete and share no file or parent directory."""
    if not scope_a or not scope_b:
        return False
    wildcards = {'.', '..', '/', '*', '**'}
    if (scope_a & wildcards) or (scope_b & wildcards):
        return False
    for a in scope_a:
        if '*' in a or '?' in a:
            return False
        for b in scope_b:
            if '*' in b or '?' in b:
                return False
            if a == b or b.startswith(a + '/') or a.startswith(b + '/'):
                return False
    return True


def _is_aiden_codex_model(app_model):
    model = (app_model or '').strip()
    if not model:
        return False
    prov = app_server_bridge.parse_model_spec(model)[0] or app_server_bridge.resolve_model_provider(model)
    return prov == app_server_bridge.AIDEN_GW_PROVIDER


def _resolve_codex_bucket_binding(base_binding, role, effective_model, workers, *, is_coordinator, is_workflow_actor):
    """Keep up to 2 warm slots (official vs Aiden) for multi-model Codex workers like `@1-2`."""
    if (role or {}).get('host') == 'codex':
        if (not is_coordinator and not is_workflow_actor and teams.is_operator_role(role)
                and role.get('harness') == 'app' and not _is_aiden_codex_model(effective_model)
                and not _custom_codex_channel(role, effective_model)):
            return f'{base_binding}#codex-app'
        channel = _custom_codex_channel(role, effective_model)
        if channel:
            provider, profile = channel
            return f'{base_binding}#codex:{provider}:{profile}'
    if (
        is_coordinator
        or is_workflow_actor
        or (role or {}).get('host') != 'codex'
        or (role or {}).get('aiden_gemini_origin_host')
    ):
        return base_binding
    if not _is_aiden_codex_model(effective_model):
        return base_binding
    if '#aiden' in str(base_binding or ''):
        return base_binding
    aiden_key = f'{base_binding}#aiden'
    wmap = workers or {}
    if aiden_key in wmap:
        return aiden_key
    legacy = wmap.get(base_binding)
    if (
        isinstance(legacy, dict)
        and (legacy.get('provider') or '').strip().lower() == 'codex'
        and _is_aiden_codex_model(legacy.get('app_model'))
    ):
        return base_binding
    return aiden_key


def _codex_model_provider_switched(prev_app_model, next_app_model, *, prev_channel=(), next_channel=()):
    """Return True when Codex worker thread reuse must rotate due to provider/Aiden-model change."""
    prev_model = (prev_app_model or '').strip()
    next_model = (next_app_model or '').strip()
    if prev_channel or next_channel:
        return prev_channel != next_channel or (next_channel[0] == 'aiden_gw' and prev_model != next_model)
    prev_prov = app_server_bridge.parse_model_spec(prev_model)[0] or app_server_bridge.resolve_model_provider(prev_model)
    next_prov = app_server_bridge.parse_model_spec(next_model)[0] or app_server_bridge.resolve_model_provider(next_model)
    return prev_prov != next_prov or (next_prov == app_server_bridge.AIDEN_GW_PROVIDER and prev_model != next_model)


def _retire_replaced_codex_worker(
    board,
    root_sid,
    previous_worker,
    *,
    new_worker_sid=None,
    workflow_actor_sid=None,
):
    """Archive a rotated/replaced Codex background worker thread once a new worker owns its slot.

    Never archives active reused threads, the team root session, or a workflow actor session,
    because `thread/archive` makes a Codex thread non-resumable.
    """
    if not isinstance(previous_worker, dict):
        return False
    if (previous_worker.get('provider') or '').strip().lower() != 'codex':
        return False
    old_wsid = str(previous_worker.get('worker_session_id') or '').strip()
    if not old_wsid or old_wsid == new_worker_sid:
        return False
    if old_wsid == root_sid or (workflow_actor_sid and old_wsid == workflow_actor_sid):
        return False
    native_id = str(previous_worker.get('native_session_id') or '').strip()
    if not native_id and board is not None:
        with board.lock:
            native_id = str((board.sessions.get(old_wsid) or {}).get('native_session_id') or '').strip()
    native_id = native_id or old_wsid
    try:
        if schedule_store.has_active_job_for_session((old_wsid, native_id)):
            return False
    except Exception:
        _LOG.debug('Failed to check active watches before archiving Codex worker %s', native_id, exc_info=True)
    try:
        return bool(schedule_archive_codex_background_thread(native_id))
    except Exception:
        _LOG.debug('Failed to schedule archive for retired Codex worker %s', native_id, exc_info=True)
        return False


def _prepare_light_inquiry_step(role, instruction, codex_options, *, user_goal, entry_id,
                                initial_user_step, is_coordinator, effort_override=None,
                                design_confirm_mode=False):
    if (initial_user_step and is_coordinator and role['id'] == entry_id == '2-2'
            and not role.get('_is_rework_step') and not design_confirm_mode
            and not effort_override and not role.get('effective_effort_override')
            and team_policy.is_light_readonly_inquiry(user_goal)
            and role.get('effort') in {'high', 'xhigh', 'max'}):
        role = apply_step_effort_override(role, 'medium')
        if codex_options is not None:
            codex_options = (codex_options[0], 'medium')
        instruction += ('\n【轻问答快查】本轮为只读问答或排查，先定向核对关键事实后直接给结论；'
                        '合并同类查询，避免整文件、全日志盲读和零散重复调用。')
    return role, instruction, codex_options


def _resolve_coordinator_whitelist_effort(role, codex_options, *, is_coordinator,
                                          is_post_deploy_report=False, all_green_closing=False,
                                          effort_override=None, reusing_warm_session=False):
    """Lower only certified report/closing steps; never mutate the configured role."""
    if reusing_warm_session and not teams.effort_change_preserves_prefix_cache(
            role.get('host') or '', role.get('model') or ''):
        return role, codex_options
    if (is_coordinator and not effort_override and not role.get('effective_effort_override')
            and role.get('effort') in {'xhigh', 'max', 'high'}
            and (is_post_deploy_report or all_green_closing)):
        role = apply_step_effort_override(role, 'medium')
        if codex_options is not None:
            codex_options = (codex_options[0], role.get('effort'))
    return role, codex_options


def _preserve_warm_session_effort(board, root_sid, role, codex_options, existing_worker, *,
                                  reusing_warm_session):
    """Protect warm prefixes from cost-only downgrades; quality upgrades always pass."""
    model, target = codex_options or (role.get('model'), role.get('effort'))
    if (not reusing_warm_session or not existing_worker or not teams.effort_rank(target)
            or teams.effort_change_preserves_prefix_cache(role.get('host') or '', model or '')):
        return role, codex_options, None
    wsid = existing_worker.get('worker_session_id')
    with board.lock:
        wsession = dict(board.sessions.get(wsid) or {})
    previous = next((record.get('last_effective_effort') for record in (wsession, existing_worker)
                     if teams.effort_rank(record.get('last_effective_effort'))), None)
    if previous is None:
        entries = teams.list_ledger_entries(root_sid)
        floor = _worker_session_start_seq(existing_worker, wsession, entries)
        for entry in reversed(entries):
            if entry.get('entry_kind') != 'role_reply' or entry.get('role_id') != role['id']:
                continue
            meta = entry.get('meta') or {}
            if meta.get('worker_session_id'):
                if meta['worker_session_id'] != wsid:
                    continue
            elif floor is None or _safe_nonneg_int(entry.get('seq')) <= floor:
                continue
            previous = meta.get('effective_effort') or meta.get('effort')
            if teams.effort_rank(previous):
                break
            previous = None
    if previous is None or teams.effort_rank(target) >= teams.effort_rank(previous):
        return role, codex_options, None
    preserved = apply_step_effort_override(role, previous)
    if teams.effort_rank(preserved.get('effort')) != teams.effort_rank(previous):
        return role, codex_options, None
    preserved.pop('ops_effort_optimized', None)
    if role.get('host') == 'antigravity':
        app_model = existing_worker.get('app_model') or wsession.get('app_model')
        if app_model and (preserved.get('model') == app_model or
                compose_agy_model_effort(app_model, target, previous)[0] == model):
            preserved['model'] = app_model
            preserved.pop('level_model_override', None)
    if codex_options is not None:
        codex_options = (preserved.get('model') if role.get('host') == 'antigravity' else model, previous)
    return preserved, codex_options, target


def _coordinator_closing_is_all_green(receipts, roles, written_files, *, disqualified=False,
                                      turn_read_only=False, has_proposal_request=False, cwd=None):
    """Require clean receipts, no exceptions, and independent review for production writes."""
    if disqualified or has_proposal_request or not receipts:
        return False
    superseded = (_superseded_review_seqs(
        receipts, roles, _latest_write_receipt_seq(receipts, roles, cwd=cwd), cwd=cwd,
    ) if cwd is not None else set())
    active_receipts = []
    for idx, entry in enumerate(receipts, start=1):
        meta = entry.get('meta') or {}
        status, _ = _step_status_and_progress(entry.get('text') or '', meta)
        # Supersession closes a review finding, never cancellation or execution errors.
        if _receipt_seq(entry, idx) in superseded and not (
            meta.get('worker_error') or meta.get('canceled_by_coordinator')
            or meta.get('merge_conflicts') or meta.get('redundant_ops_retry_blocked')
            or meta.get('self_review_blocked')
            or str(meta.get('step_status') or '').lower() in {'canceled', 'cancelled', 'waiting'}
            or status == 'waiting' or not (entry.get('text') or '').strip()
            or str(meta.get('action_mode') or '').lower() in {'plan', 'escalate'}
        ):
            continue
        active_receipts.append(entry)
        if (str(meta.get('step_status') or '').lower() in {'canceled', 'cancelled'}
                or status in {'failed', 'blocked', 'waiting'}
                or meta.get('worker_error') or not (entry.get('text') or '').strip()
                or str(meta.get('verdict') or '').upper() in {'REVISE', 'FAIL', 'REJECT'}
                or meta.get('canceled_by_coordinator') or meta.get('merge_conflicts')
                or meta.get('redundant_ops_retry_blocked') or meta.get('self_review_blocked')):
            return False
        receipt_role = roles.get(entry.get('role_id')) or {}
        if str(meta.get('action_mode') or '').lower() in {'plan', 'escalate'}:
            return False
        if (teams.normalize_action_mode(meta.get('action_mode')) == 'review'
                or meta.get('review_gate') or receipt_role.get('review_gate')):
            if str(meta.get('verdict') or '').upper() != 'PASS':
                return False
    if _receipts_have_failure_signal(active_receipts):
        return False
    if not written_files:
        return bool(turn_read_only or _receipts_have_clean_independent_review(receipts, roles, cwd=cwd))
    return (all(_is_low_risk_asset_path(path) for path in written_files)
            or _receipts_have_clean_independent_review(receipts, roles, cwd=cwd))


def _prune_discarded_dag_dispatch(run_id, dag_nodes, delegations, *, discarded_node_ids=()):
    """Settle dropped ready orders without discarding legitimate waiting dependencies."""
    retained_ids = {item[0].get('_orch_node_id') for item in delegations}
    discarded_ids = {entry['node_id'] for entry in dag_nodes
                     if entry.get('ready', not entry.get('depends_on'))
                     and entry['node_id'] not in retained_ids}
    discarded_ids.update(discarded_node_ids)
    for _ in dag_nodes:
        descendants = {entry['node_id'] for entry in dag_nodes
                       if discarded_ids.intersection(entry.get('depends_on') or ())}
        if descendants <= discarded_ids:
            break
        discarded_ids.update(descendants)
    if discarded_ids:
        # Explicitly discarded review orders have already been settled with their precise reason.
        unsettled_ids = discarded_ids - set(discarded_node_ids)
        if unsettled_ids:
            runtime_bridge.cancel_dispatch_nodes(run_id, list(unsettled_ids), reason='dispatch_discarded')
        dag_nodes = [entry for entry in dag_nodes if entry['node_id'] not in discarded_ids]
        delegations = [item for item in delegations if item[0].get('_orch_node_id') not in discarded_ids]
    return dag_nodes, delegations


@runtime_bridge.controlled_step
def _execute_role_attempt(
    board,
    root_sid,
    team_cfg,
    role,
    instruction_text,
    *,
    image_paths=None,
    allow_delegation=False,
    dynamic_controller=False,
    allow_probe=True,
    allow_escalation=True,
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
    allow_terminal_mermaid=True,
    turn_start_seq=0,
    force_fresh=False,
    session_mode=None,
    force_rotate_reason=None,
    compliance_excluded_refs=(),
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
    resume_attach=None,
    inflight_attach_key=None,
    review_diff_context=None,
    review_warm_reuse=False,
    preserve_in_turn_session=False,
    review_round=1,
    prior_review_findings=None,
    review_diff_truncated=False,
    review_diff_mode=None,
    review_snapshot_incremental=False,
    design_confirm_mode=False,
    cancel_event=None,
    on_worker_bound=None,
    preserve_active_roles=False,
    mid_turn_inject_guard=None,
    initial_user_step=False,
    probe_followup_prompts=(),
    human_dispatch=None,
    all_green_closing=False,
):
    """Run one role turn, sync delta context, capture reply + changed files, and commit to ledger."""
    _check_step_cancellation(stop_event, cancel_event)
    update_slot = parallel_group or preserve_active_roles or cancel_event is not None
    info = teams.get_team_session(root_sid)
    state = (info or {}).get('state', {})
    turn_read_only = bool(state.get('turn_read_only'))
    coordinated_workflow = bool(root_req_id and root_req_id.startswith('workflow_') and team_cfg.get('mode') == 'dynamic')
    effective_allow_escalation = bool(allow_escalation and not coordinated_workflow)
    coord_id = teams.coordinator_role_id(team_cfg)
    entry_id = teams.entry_role_id(team_cfg)
    is_coordinator = (
        team_cfg.get('mode') != 'pipeline' and (dynamic_controller or allow_delegation)
        and (role['id'] in {coord_id, entry_id} or (dynamic_controller and role.get('can_delegate')))
    )
    role, instruction_text, codex_options = _prepare_light_inquiry_step(
        role, instruction_text, codex_options, user_goal=user_goal, entry_id=entry_id,
        initial_user_step=initial_user_step, is_coordinator=is_coordinator,
        effort_override=effort_override, design_confirm_mode=design_confirm_mode,
    )
    company_only = teams.is_company_only_team(team_cfg)
    is_workflow_actor = coordinated_workflow and is_coordinator and not company_only
    defer_terminal_commit = bool(
        defer_terminal_commit and is_coordinator
    )
    phase_label = phase_label or role.get('phase_label', '')
    with board.lock:
        root_task = dict(board.sessions.get(root_sid) or {})
    cwd = role.get('_orch_cwd') or root_task.get('cwd') or ''
    root_provider = root_task.get('provider') or 'codex'
    worker_binding_role_id = worker_binding_role_id or role.get('worker_binding_role_id')
    if (
        not worker_binding_role_id and not is_coordinator
        and role.get('action_mode') == 'research' and role['id'] in {coord_id, entry_id}
    ):
        # Keep the coordinator's persistent conversation when its role is delegated a fresh research step.
        worker_binding_role_id = f"{role['id']}#research"
    if not is_workflow_actor and role['host'] == 'codex' and codex_options is None and not callable(worker_executor):
        codex_options = _normalize_codex_model_effort(board, role.get('model'), role.get('effort'), role=role)
    planned_model = (codex_options[0] if codex_options else None) or role.get('model')
    workers_map = (info['workers'] if info else {}) or {}
    binding_role_id = _resolve_codex_bucket_binding(
        worker_binding_role_id or role['id'],
        role,
        planned_model,
        workers_map,
        is_coordinator=is_coordinator,
        is_workflow_actor=is_workflow_actor,
    )
    existing_worker = workers_map.get(binding_role_id)
    initial_existing_worker = dict(existing_worker) if isinstance(existing_worker, dict) else None
    if is_workflow_actor:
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
    from tatai.web.handlers.worktree import (
        bound_worktree, restore_cleaned_worktree_cwd, worktree_deploy_prompt,
    )
    checkout = bound_worktree(board, root_sid, include_inactive=True)
    if checkout and checkout['managed_by_tower']:
        if checkout['status'] in {'creating', 'active', 'ready_to_merge', 'merged', 'abandoned'}:
            cwd = checkout['worktree_path']
        else:
            if restore_cleaned_worktree_cwd(board, root_sid, record=checkout, read_only=turn_read_only):
                refreshed = bound_worktree(board, root_sid, include_inactive=True)
                if (
                    refreshed and refreshed['managed_by_tower']
                    and refreshed['status'] in {'creating', 'active', 'ready_to_merge', 'merged', 'abandoned'}
                    and Path(refreshed['worktree_path']).is_dir()
                ):
                    checkout = refreshed
                    cwd = refreshed['worktree_path']
                else:
                    cwd = checkout['repo_root']
                    checkout = None
            elif not turn_read_only and checkout['status'] == 'cleaned':
                raise RuntimeError('此会话的隔离 Worktree 目录已清理且重建失败，已阻止回退至主仓执行')
            else:
                checkout = None
    if role.get('_orch_cwd'):
        cwd = role['_orch_cwd']
    excluded_worktrees = ()
    if checkout and checkout['managed_by_tower']:
        main_root = os.path.realpath(checkout['repo_root'])
        if main_root != os.path.realpath(cwd):
            excluded_worktrees = (main_root,)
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
        codex_options = _normalize_codex_model_effort(board, role.get('model'), role.get('effort'), role=role)
    effective_model, effective_effort = codex_options or (role['model'], role['effort'])
    codex_channel = _custom_codex_channel(role, effective_model) if role['host'] == 'codex' else ()
    attach_channel = {'codex_channel': list(codex_channel)} if codex_channel else {}
    session_rotated = False
    rotation_reason = None
    if existing_worker and not is_workflow_actor:
        previous_host = (existing_worker.get('provider') or '').strip().lower()
        if previous_host != role.get('host'):
            previous_model = existing_worker.get('app_model')
            existing_worker = None
            if role.get('aiden_gemini_origin_host') or previous_model == app_server_bridge.AIDEN_GEMINI_MODEL:
                session_rotated = True
                rotation_reason = 'model_provider_switch'
    canceled_worker_reset = False
    if cancel_event is not None and existing_worker:
        run = _active_run(root_sid)
        if run is not None:
            with run.lock:
                canceled_worker_reset = existing_worker.get('worker_session_id') in run.canceled_worker_sids
    if existing_worker and existing_worker.get('worker_session_id') in state.get('compliance_tainted_workers', []):
        force_rotate_reason = 'compliance_policy_reset'
        force_fresh = True
    force_rotate_reason = force_rotate_reason or role.get('_orch_force_rotate_reason')
    norm_session_mode = teams.normalize_session_mode(session_mode or role.get('_orch_session_mode'))
    explicit_fresh = bool(norm_session_mode == 'fresh' or (force_fresh and norm_session_mode != 'continue'))
    effective_force_fresh = bool(canceled_worker_reset or explicit_fresh)
    is_root_worker = bool(existing_worker and existing_worker.get('worker_session_id') == root_sid)
    if review_warm_reuse and not effective_force_fresh:
        session_policy = 'reuse_within_turn'
    else:
        session_policy = teams.resolve_role_session_policy(
            team_cfg,
            role,
            is_coordinator=is_coordinator,
            is_root_worker=is_root_worker,
        )
    can_rotate = not (is_coordinator or is_root_worker)
    if (
        existing_worker is not None and not is_workflow_actor
        and (not is_root_worker or force_rotate_reason == 'compliance_policy_reset')
        and force_rotate_reason
    ):
        existing_worker = None
        session_rotated = True
        rotation_reason = force_rotate_reason
        if rotation_reason == 'compliance_policy_reset':
            is_root_worker = False
    elif (
        existing_worker is not None and not is_workflow_actor
    ):
        wsid = existing_worker['worker_session_id']
        with board.lock:
            wsession = board.sessions.get(wsid) or {}
            prev_last_error = str(wsession.get('last_error') or '').strip()
            if not prev_last_error:
                prev_last_error = str((board.followups.get(wsid) or {}).get('error') or '').strip()
            wstatus = str(wsession.get('status') or '').strip().lower()
        if (
            not prev_last_error
            and role.get('host') == 'codex'
        ):
            prev_last_error = _read_codex_rollout_last_error(board, wsid)
        if compliance_sanitizer.is_privacy_compliance_error(prev_last_error):
            existing_worker = None
            is_root_worker = False
            session_rotated = True
            rotation_reason = 'compliance_policy_reset'
        elif not is_root_worker and _is_thread_safety_policy_error(prev_last_error):
            existing_worker = None
            session_rotated = True
            rotation_reason = 'safety_policy_reset'
        elif not is_root_worker and app_server_bridge.is_payload_or_context_overflow_error(prev_last_error):
            existing_worker = None
            session_rotated = True
            rotation_reason = 'payload_overflow_reset'
    if (
        existing_worker is not None and not is_workflow_actor
        and (not effective_force_fresh or not can_rotate)
        and role.get('host') == 'codex' and _codex_model_provider_switched(
            existing_worker.get('app_model'), effective_model or role.get('model'),
            prev_channel=codex_channel, next_channel=codex_channel,
        )
    ):
        existing_worker = None
        is_root_worker = False
        session_rotated = True
        rotation_reason = 'model_provider_switch'
    if can_rotate and existing_worker is not None:
        if effective_force_fresh:
            existing_worker = None
            session_rotated = True
            rotation_reason = 'canceled_worker_reset' if canceled_worker_reset else 'delegate_fresh'
        elif session_policy == 'fresh' and not (
            direct_user_target and str(role.get('session_policy') or 'auto').strip().lower() != 'fresh'
        ):
            existing_worker = None
            session_rotated = True
            rotation_reason = 'role_fresh_policy'
        elif session_policy == 'reuse_within_turn':
            valid_turn_start = (
                isinstance(turn_start_seq, int)
                and not isinstance(turn_start_seq, bool)
                and turn_start_seq > 0
            )
            is_new_turn_worker = (
                valid_turn_start
                and _safe_nonneg_int(existing_worker.get('cursor_seq')) < turn_start_seq
            )
            if (
                is_new_turn_worker
                and norm_session_mode != 'continue'
                and not review_warm_reuse
                and not direct_user_target
            ):
                existing_worker = None
                session_rotated = True
                rotation_reason = 'new_turn_task_isolation'
            else:
                with board.lock:
                    wsession = dict(board.sessions.get(existing_worker['worker_session_id']) or {})
                ctx_tokens = _safe_nonneg_int(wsession.get('context_tokens'))
                ctx_window = _resolve_worker_context_window(wsession, role, context_tokens=ctx_tokens)
                compaction_cnt = _safe_nonneg_int(wsession.get('compaction_count'))
                if (
                    (ctx_window > 0 and ctx_tokens >= int(ctx_window * INTRA_TURN_ROTATE_CONTEXT_RATIO))
                    or compaction_cnt >= WORKER_MAX_COMPACTIONS
                ):
                    existing_worker = None
                    session_rotated = True
                    rotation_reason = 'intra_turn_high_context'
    elif (
        is_coordinator
        and not is_root_worker
        and not coordinated_workflow
        and existing_worker is not None
    ):
        valid_turn_start = (
            isinstance(turn_start_seq, int)
            and not isinstance(turn_start_seq, bool)
            and turn_start_seq > 0
        )
        is_new_turn = valid_turn_start and _safe_nonneg_int(existing_worker.get('cursor_seq')) < turn_start_seq
        with board.lock:
            wsession = dict(board.sessions.get(existing_worker['worker_session_id']) or {})
        ctx_tokens = _safe_nonneg_int(wsession.get('context_tokens'))
        compaction_cnt = _safe_nonneg_int(wsession.get('compaction_count'))
        ctx_window = _resolve_worker_context_window(wsession, role, context_tokens=ctx_tokens)
        fallback_ctx_tokens, suffered_cold_miss = _coordinator_last_step_cold_miss(
            wsession, root_sid, role['id'],
            0 if is_new_turn else turn_start_seq, context_window=ctx_window,
        )
        eff_ctx_tokens = max(ctx_tokens, fallback_ctx_tokens)
        new_turn_cap = min(int(ctx_window * COORDINATOR_NEW_TURN_ROTATE_CONTEXT_RATIO),
                           COORDINATOR_NEW_TURN_MAX_WORKING_SET_TOKENS)
        intra_turn_cap = min(int(ctx_window * COORDINATOR_INTRA_TURN_ROTATE_CONTEXT_RATIO),
                             COORDINATOR_INTRA_TURN_MAX_WORKING_SET_TOKENS)
        settled_cap = min(new_turn_cap, COORDINATOR_SETTLED_BOUNDARY_WORKING_SET_TOKENS)
        idle_age = _coordinator_idle_age_secs(wsession, existing_worker)
        channel_ttl = _coordinator_channel_cache_ttl_secs(
            role.get('host') or '', effective_model or role.get('model') or '',
        )
        if (not preserve_in_turn_session and idle_age >= channel_ttl
                and eff_ctx_tokens >= COORDINATOR_IDLE_EXPIRED_ROTATE_MIN_TOKENS):
            existing_worker = None
            session_rotated = True
            rotation_reason = 'coordinator_idle_cache_expired'
        elif _is_new_user_turn(state, is_new_turn):
            if (ctx_window > 0 and eff_ctx_tokens >= settled_cap
                    and _has_settled_deploy_boundary_since(
                        root_sid, _safe_nonneg_int(existing_worker.get('cursor_seq')), state,
                        worker=existing_worker, wsession=wsession)):
                existing_worker = None
                session_rotated = True
                rotation_reason = 'coordinator_settled_boundary_working_set'
            elif is_new_turn and ctx_window > 0 and eff_ctx_tokens >= new_turn_cap:
                existing_worker = None
                session_rotated = True
                rotation_reason = 'coordinator_new_turn_high_context'
            elif is_new_turn and suffered_cold_miss:
                existing_worker = None
                session_rotated = True
                rotation_reason = 'coordinator_new_turn_cache_miss'
            elif compaction_cnt >= COORDINATOR_MAX_COMPACTIONS:
                existing_worker = None
                session_rotated = True
                rotation_reason = 'coordinator_compaction_limit'
        else:
            # The last cold request has already paid to rebuild KV; keep it hot within this batch.
            if not preserve_in_turn_session and ctx_window > 0 and eff_ctx_tokens >= intra_turn_cap:
                existing_worker = None
                session_rotated = True
                rotation_reason = 'coordinator_intra_turn_high_context'
            elif compaction_cnt >= COORDINATOR_MAX_COMPACTIONS:
                existing_worker = None
                session_rotated = True
                rotation_reason = 'coordinator_compaction_limit'
    if (
        existing_worker is not None
        and not is_workflow_actor
        and not is_root_worker
        and not callable(worker_executor)
    ):
        rehydrated = _ensure_existing_worker_registered(board, root_sid, role, cwd, existing_worker)
        if rehydrated is None:
            existing_worker = None
            session_rotated = True
            rotation_reason = 'worker_missing_from_board'
    cursor_seq = (existing_worker or {}).get('cursor_seq', 0)
    company_operator_app = company_only and teams.is_company_operator_app_exempt(
        team_cfg, role, harness_override=harness_override,
    )
    planned_harness = 'cli' if (company_only and not company_operator_app) or codex_channel else (harness_override or role.get('harness') or 'auto')
    harness_notice = READONLY_CODEX_FAILOVER_NOTICE if role.get('failover_from_host') else ''
    host = role['host']
    reusing_warm_session = bool(existing_worker is not None and not session_rotated and not force_fresh)
    role, codex_options = _resolve_coordinator_whitelist_effort(
        role, codex_options, is_coordinator=is_coordinator,
        is_post_deploy_report=bool(turn_read_only and state.get('active_internal_worktree_task') == 'post_deploy_report'),
        all_green_closing=bool(all_green_closing and not initial_user_step and not design_confirm_mode
                               and role.get('action_mode') != 'escalate'),
        effort_override=effort_override, reusing_warm_session=reusing_warm_session,
    )
    role, codex_options, warm_cache_effort_preserved_from = _preserve_warm_session_effort(
        board, root_sid, role, codex_options, existing_worker, reusing_warm_session=reusing_warm_session,
    )
    effective_model, effective_effort = codex_options or (role['model'], role['effort'])
    app_model = (existing_worker or {}).get('app_model')
    override_app_model = bool(
        host == 'antigravity' and role.get('model')
        and (not app_model or app_model != role['model'])
        and (effort_override or role.get('level_model_override') or (app_model and app_model != role['model']))
    )
    app_model_switch_skipped_reason = None
    if (host == 'antigravity' and override_app_model and existing_worker
            and (planned_harness == 'app' or (planned_harness == 'auto' and get_antigravity_transport_mode() == 'app'))):
        with board.lock:
            worker_task = board.sessions.get(existing_worker['worker_session_id']) or {}
            is_app_worker = worker_task.get('endpoint') != 'antigravity_cli'
            worker_native_id = worker_task.get('native_session_id') or existing_worker['worker_session_id']
        if is_app_worker:
            ready, _, agy_detail = check_native_harness_ready(board, 'antigravity')
            can_switch = (_agy_detail_supports_send_model(agy_detail)
                          and sidecar_owns_conversation_hub(board, worker_native_id))
            if not can_switch:
                if not is_root_worker and ready:
                    existing_worker = None
                    session_rotated = True
                    rotation_reason = 'app_model_switch'
                    cursor_seq = 0
                    override_app_model = False
                elif is_root_worker:
                    if allow_cli_fallback and not harness_override and antigravity_launch.resolve_agy():
                        planned_harness = harness_override = 'cli'
                        harness_notice = CLI_FALLBACK_NOTICE
                    elif ready:
                        override_app_model = False
                        app_model_switch_skipped_reason = 'send_model_unsupported'
                        if app_model:
                            effective_model = app_model
    if (allow_cli_fallback and not company_operator_app and not (host == 'codex' and role.get('fallback_channels'))
            and not harness_override and host in NATIVE_HARNESS_HOSTS):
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
            if not ready or (sidecar_needed and not _agy_detail_supports_send_model(detail)):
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
    worker_session_start_seq = (_worker_session_start_seq(existing_worker, pre_wtask)
                                if is_reused_worker else None)
    if worker_session_start_seq is None and is_reused_worker:
        worker_session_start_seq = _worker_session_start_seq(
            existing_worker, pre_wtask, teams.list_ledger_entries(root_sid))
    if worker_session_start_seq is None:
        worker_session_start_seq = int(teams.ledger_stamp(root_sid).split(':')[1])
    original = state.get('last_user_prompt') or ''
    mentioned_prompt = original
    if not state.get('turn_internal_input'):
        _, mentioned_prompt = teams.parse_user_mention(original, teams.active_roles(team_cfg))

    # A reused Antigravity CLI session stays on CLI even when the role selects App.
    reusing_antigravity_cli = (
        host == 'antigravity' and is_reused_worker and pre_wtask.get('endpoint') == 'antigravity_cli'
    )
    planned_async_wait = (
        not preserve_active_roles and not reusing_antigravity_cli
        and teams.supports_async_wait(host, planned_harness, antigravity_transport_mode=get_antigravity_transport_mode())
    )
    effective_turn_start_seq = turn_start_seq or state.get('turn_start_seq') or 0
    step_action = teams.normalize_action_mode(role.get('action_mode'))
    turn_spec = ''
    if (
        (session_rotated and is_coordinator)
        or (
            not is_coordinator and (
                step_action in {'code', 'review', 'ops', 'plan'}
                or role.get('permission_mode') == 'write'
                or role.get('review_gate')
            )
        )
    ):
        turn_spec = teams.latest_turn_spec(root_sid, after_seq=effective_turn_start_seq)
    if is_coordinator and not turn_spec:
        turn_spec = teams.latest_turn_spec(
            root_sid, after_seq=cursor_seq, strict_after=True, exclude_role_id=role['id'])
    review_prompt_kw = {}
    if _accepts_kwarg(teams.build_worker_prompt_with_delta, 'review_round'):
        review_prompt_kw['review_round'] = review_round
    if _accepts_kwarg(teams.build_worker_prompt_with_delta, 'prior_review_findings'):
        review_prompt_kw['prior_review_findings'] = prior_review_findings or None
    if _accepts_kwarg(teams.build_worker_prompt_with_delta, 'review_diff_truncated'):
        review_prompt_kw['review_diff_truncated'] = bool(review_diff_truncated)
    if _accepts_kwarg(teams.build_worker_prompt_with_delta, 'review_diff_mode'):
        review_prompt_kw['review_diff_mode'] = review_diff_mode or role.get('review_diff_mode')
    if _accepts_kwarg(teams.build_worker_prompt_with_delta, 'review_snapshot_incremental'):
        review_prompt_kw['review_snapshot_incremental'] = bool(review_snapshot_incremental)
    if _accepts_kwarg(teams.build_worker_prompt_with_delta, 'allow_probe'):
        review_prompt_kw['allow_probe'] = (
            allow_probe and dynamic_controller and not preserve_active_roles
            and state.get('active_internal_worktree_task') != 'resolve_conflict'
        )
    if _accepts_kwarg(teams.build_worker_prompt_with_delta, 'allow_escalation'):
        review_prompt_kw['allow_escalation'] = effective_allow_escalation
    if _accepts_kwarg(teams.build_worker_prompt_with_delta, 'design_confirm_mode'):
        review_prompt_kw['design_confirm_mode'] = bool(design_confirm_mode)
    if is_coordinator and _accepts_kwarg(teams.build_worker_prompt_with_delta, 'latest_user_instruction'):
        if human_dispatch is not None:
            latest_user_instruction = human_dispatch.get('intent_text') or human_dispatch.get('clean_prompt')
        else:
            latest_user_instruction = mentioned_prompt
        review_prompt_kw['latest_user_instruction'] = latest_user_instruction
    if state.get('post_stop_turn') and (is_coordinator or direct_user_target or step_index == 1):
        review_prompt_kw['manual_stop_notice'] = _MANUAL_STOP_NOTICE
    is_entry = bool(initial_user_step or (step_index == 1 and original and instruction_text in {original, mentioned_prompt}))
    dispatch_intent = _step_dispatch_intent(board, root_sid, role, instruction_text, root_req_id, is_entry=is_entry)
    if human_dispatch is not None:
        dispatch_intent.update(
            intent_text=human_dispatch.get('intent_text', human_dispatch.get('clean_prompt', '')),
            input_kind='human', intent_source='team', quote=human_dispatch.get('quote'),
        )
        dispatch_intent['team_meta']['user_input'] = True
    passed_before_rotation = None
    if is_coordinator and session_rotated:
        rotation_baseline = goal_ledger.get_session_ledger(root_sid)
        if rotation_baseline['pending_messages'] and not (
                (turn_triggers.load_session_triggers(root_sid, [root_req_id]).get(root_req_id) or {}).get('watch_trigger')
                == 'periodic_check'):
            goal_ledger.schedule_distill(root_sid, team_cfg=team_cfg, cwd=cwd, debounce=0.0)
        passed_before_rotation = sum(
            item['kind'] == 'north_star' and item['status'] == 'passed' for item in rotation_baseline['items']
        )
    lifecycle = None
    if runtime_bridge.current_control_env() and host in ('codex', 'claude') and planned_harness == 'cli':
        lifecycle_map = dict(state.get('orchestration_lifecycle') or {})
        previous_lifecycle = lifecycle_map.get(binding_role_id) or {}
        lifecycle = dict(enabled=True, mcp_control_active=True,
            rules_version=teams.COMPACT_PROMPT_RULES_VERSION,
            last_injected_rules_version=str(previous_lifecycle.get('last_injected_rules_version') or '1'),
            visual_rules_version=teams.COMPACT_VISUAL_RULES_VERSION,
            last_injected_visual_version=str(previous_lifecycle.get('last_injected_visual_version') or ''),
            is_cold_session=not is_reused_worker, session_rotated=session_rotated,
            compaction_count=int(pre_wtask.get('compaction_count') or 0),
            last_injected_compaction_count=int(previous_lifecycle.get('last_injected_compaction_count') or 0),
            last_injected_blackboard_version=int(previous_lifecycle.get('last_injected_blackboard_version') or 0),
            goal_changed=previous_lifecycle.get('goal') != user_goal,
            spec_changed=previous_lifecycle.get('spec') != turn_spec)
        review_prompt_kw['lifecycle_state'] = lifecycle
    def rebuild_worker_prompt(prompt_cursor):
        return teams.build_worker_prompt_with_delta(
            root_sid,
            team_cfg,
            role,
            instruction_text,
            cursor_seq=prompt_cursor,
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
            user_input=dispatch_intent['team_meta']['user_input'],
            verify_mode=effective_verify,
            parallel_scope_note=parallel_scope_note,
            allow_async_wait=planned_async_wait,
            turn_spec=turn_spec or None,
            review_diff_context=review_diff_context or None,
            review_warm_reuse=bool(review_warm_reuse),
            **review_prompt_kw,
        )

    full_prompt, _ = rebuild_worker_prompt(cursor_seq)
    if lifecycle is not None:
        with (state_lock or threading.RLock()):
            lifecycle_map = dict(((teams.get_team_session(root_sid) or {}).get('state') or {}).get('orchestration_lifecycle') or {})
            lifecycle_map[binding_role_id] = dict(
                last_injected_rules_version=lifecycle['last_injected_rules_version'],
                last_injected_visual_version=str(lifecycle.get('last_injected_visual_version') or ''),
                last_injected_compaction_count=lifecycle['last_injected_compaction_count'],
                last_injected_blackboard_version=int(lifecycle.get('last_injected_blackboard_version') or 0),
                goal=user_goal, spec=turn_spec)
            teams.update_team_state(root_sid, orchestration_lifecycle=lifecycle_map)
    allow_auto_deploy = bool(
        is_coordinator and not turn_read_only and not role.get('workflow_read_only')
        and not state.get('active_internal_worktree_task')
    )
    if not teams.is_operator_role(role):
        full_prompt = worktree_deploy_prompt(
            full_prompt, checkout, board=board, allow_auto_merge=allow_auto_deploy, allow_auto_deploy=allow_auto_deploy,
        )
    if rotation_reason == 'compliance_policy_reset' or compliance_excluded_refs:
        # Shared ledger/delta context must not reintroduce the retired thread's references.
        full_prompt = compliance_sanitizer.redact_compliance_refs(full_prompt, excluded_refs=compliance_excluded_refs)
        instruction_text = compliance_sanitizer.redact_compliance_refs(instruction_text, excluded_refs=compliance_excluded_refs)
    if is_coordinator:
        ledger = goal_ledger.get_session_ledger(root_sid)
        progress = ledger['north_star_progress_turns']
        if passed_before_rotation is not None:
            progress = _observe_goal_progress(root_sid, ledger, passed_before_rotation)
        if progress >= 2 and any(
            item['kind'] == 'north_star' and item['status'] in _UNMET_GOAL_STATUSES for item in ledger['items']
        ):
            full_prompt += '\n\n' + _GOAL_DRIFT_REMINDER

    _wait_workspace_accessible(
        board, root_sid, cwd, stop_event, **({'cancel_event': cancel_event} if cancel_event is not None else {}),
    )
    norm_scope_paths = teams.normalize_delegate_scope(scope_paths)
    step_is_read_only = bool(turn_read_only or str(role.get('permission_mode') or '').strip().lower() == 'read_only')
    if not step_is_read_only:
        ActiveWorkspaceClaims.register_scope(cwd, root_sid, norm_scope_paths)
        snapshot_started_at = time.monotonic()
        before_repo_state = step_state_sensor.capture_step_repo_state(
            cwd, scope_paths=norm_scope_paths, instruction_text=instruction_text,
            excluded_worktrees=excluded_worktrees,
        )
        local_scopes = _local_scope_paths(cwd, norm_scope_paths)
        before_files = _snapshot_workspace_files(cwd, scope_paths=local_scopes)
        external_scopes = [
            scope for scope in norm_scope_paths
            if not any(
                Path(os.path.realpath(os.path.join(cwd, os.path.expanduser(scope)))).is_relative_to(root)
                for root in excluded_worktrees
            )
        ]
        external_roots = resolve_external_scope_roots(cwd, external_scopes)
        before_external = {
            root: _snapshot_workspace_files(root, scope_paths=scopes, external_scope=True)
            for root, scopes in external_roots.items()
        }
    step_started_at = time.time()
    step_started_monotonic = time.monotonic()
    step_wait_stats = {'human_wait_secs': 0.0}

    clean_slot_id = slot_id.strip() if isinstance(slot_id, str) and slot_id.strip() else None
    valid_instance_index = (
        instance_index
        if isinstance(instance_index, int) and not isinstance(instance_index, bool) and instance_index > 0
        else None
    )
    clean_slice_label = teams.normalize_delegate_slice(slice_label)

    first_line = next((ln.strip() for ln in (instruction_text or '').splitlines() if ln.strip()), '')
    brief_text = (f"{phase_label}：{first_line}" if phase_label and first_line else (phase_label or first_line))[:96]
    active_brief = f'{harness_notice} · {brief_text}' if harness_notice and brief_text else harness_notice or brief_text
    role_slot = _make_active_role_slot(
        role,
        effective_model=effective_model,
        harness=planned_harness,
        worker_sid=pre_worker_sid,
        brief=active_brief,
        slot_id=clean_slot_id,
        instance_index=valid_instance_index,
        slice_label=clean_slice_label,
        scope_paths=norm_scope_paths,
        phase_label=phase_label,
        started_at=step_started_at,
    )
    if update_slot:
        _update_parallel_role_slot(
            root_sid,
            role['id'],
            state_lock,
            slot_id=clean_slot_id,
            slot=role_slot,
            worker_baseline=0,
            extra_updates=None if preserve_active_roles else {
                'status': 'running',
                'hold_coordinator_draft': False,
                'active_role_can_delegate': bool(allow_delegation),
                'active_role_is_coordinator': False,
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
            hold_coordinator_draft=(
                defer_terminal_commit or (defer_commit and cancel_event is None) or not allow_terminal_mermaid
                or (dynamic_controller and is_coordinator and not effective_allow_escalation)
            ),
            active_role_can_delegate=bool(allow_delegation),
            active_role_is_coordinator=is_coordinator,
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
    notified_delegation = None
    attach_key = None if preserve_active_roles else (
        inflight_attach_key or _worker_attach_key(role['id'], slice_label=clean_slice_label, slot_id=clean_slot_id)
    )
    failover = _role_routing_metadata(role).get('failover')
    attach_failover = {'failover': failover, 'worker_binding_role_id': binding_role_id} if failover else {}
    worker_sid = pre_worker_sid
    canceled = False
    wait_outcome = {}
    resumed_elapsed_ms = 0
    try:
        for recovery_attempt in range(2):
            try:
                _check_step_cancellation(stop_event, cancel_event)
                attached = False
                if isinstance(resume_attach, dict):
                    att_reply, att_wsid, att_base, att_harness, attached = _try_attach_inflight_worker(
                        board,
                        root_sid,
                        role,
                        resume_attach,
                        stop_event,
                        effective_model=effective_model,
                        parallel_group=update_slot,
                        slot_id=clean_slot_id,
                        state_lock=state_lock,
                        active_brief=active_brief,
                        clean_slot_id=clean_slot_id,
                        valid_instance_index=valid_instance_index,
                        clean_slice_label=clean_slice_label,
                        norm_scope_paths=norm_scope_paths,
                        phase_label=phase_label,
                        **({'cancel_event': cancel_event} if cancel_event is not None else {}),
                        **({'on_worker_bound': on_worker_bound} if on_worker_bound is not None else {}),
                        **({'mid_turn_inject_guard': mid_turn_inject_guard} if mid_turn_inject_guard is not None else {}),
                    )
                    if attached:
                        dispatched_at = _timestamp_epoch(resume_attach.get('dispatched_at'))
                        if dispatched_at > 0:
                            resumed_elapsed_ms = max(0, round((step_started_at - dispatched_at) * 1000))
                        raw_reply = att_reply
                        worker_sid = att_wsid
                        baseline_count = att_base
                        actual_harness = att_harness or actual_harness
                        if worker_sid:
                            with board.lock:
                                att_native_id = (board.sessions.get(worker_sid) or {}).get('native_session_id')
                            teams.bind_worker_session(
                                root_sid,
                                binding_role_id,
                                worker_sid,
                                role['host'],
                                att_native_id or (existing_worker or {}).get('native_session_id') or worker_sid,
                                app_model=resume_attach.get('app_model'),
                            )
                if (not attached and not callable(worker_executor) and runtime_bridge.current_control_env()
                        and host in ('codex', 'claude', 'antigravity') and planned_harness == 'cli'
                        and not _probe_local_control_plane_ready(board)):
                    raise RuntimeError('Tower 本地编排控制面未就绪，已中止当前步骤以避免静默丢失编排工具。请稍后重试。')
                if attached:
                    pass
                elif callable(worker_executor):
                    if is_reused_worker and pre_worker_sid:
                        try:
                            pre_transcript_msgs = list((read_raw_host_transcript(board, pre_worker_sid) or {}).get('messages') or [])
                            baseline_count = len(pre_transcript_msgs)
                        except Exception:
                            pre_transcript_msgs = None
                            baseline_count = 0
                    executor_kw = {}
                    if cancel_event is not None and _accepts_kwarg(worker_executor, 'cancel_event'):
                        executor_kw['cancel_event'] = cancel_event
                    if on_worker_bound is not None and _accepts_kwarg(worker_executor, 'on_worker_bound'):
                        executor_kw['on_worker_bound'] = on_worker_bound
                    raw_reply, worker_sid = worker_executor(role, full_prompt, instruction_text, **executor_kw)
                    _check_step_cancellation(stop_event, cancel_event)
                    if worker_sid != pre_worker_sid:
                        baseline_count = 0
                        is_reused_worker = False
                        pre_usage_sig = None
                        pre_transcript_msgs = None
                    if worker_sid:
                        teams.bind_worker_session(
                            root_sid, binding_role_id, worker_sid, role['host'], worker_sid,
                            app_model=(effective_model or None) if role.get('host') == 'codex' else None,
                        )
                        _record_inflight_worker_attach(
                            root_sid,
                            attach_key,
                            {
                                'worker_sid': worker_sid,
                                'baseline_count': baseline_count,
                                'host': role['host'],
                                'harness': actual_harness,
                                'dispatched_at': step_started_at,
                                **({'app_model': effective_model} if role['host'] == 'codex' else {}),
                                **attach_channel,
                                **attach_failover,
                            },
                            state_lock=state_lock,
                            **({'cancel_event': cancel_event} if cancel_event is not None else {}),
                        )
                        if update_slot:
                            _update_parallel_role_slot(
                                root_sid,
                                role['id'],
                                state_lock,
                                slot_id=clean_slot_id,
                                slot_patch={'worker_sid': worker_sid, 'harness': actual_harness},
                            )
                else:
                    if pre_worker_sid and host in {'codex', 'claude', 'antigravity'}:
                        resume_in_app = (host == 'codex' and planned_harness == 'app') or (
                            host == 'antigravity' and not reusing_antigravity_cli and (
                                planned_harness == 'app'
                                or (planned_harness == 'auto' and get_antigravity_transport_mode() == 'app')
                            )
                        )
                        _notify_role_delegation(
                            board, root_sid, team_cfg, role, pre_worker_sid,
                            archive_mode=archive_mode, actual_harness='app' if resume_in_app else 'cli', cwd=cwd,
                        )
                        notified_delegation = (pre_worker_sid, archive_mode)
                    if host == 'codex':
                        def notify_before_turn_start(new_worker_sid, new_harness):
                            nonlocal notified_delegation
                            mode = archive_mode
                            if new_worker_sid == root_sid and not is_root_worker:
                                mode = teams.resolve_role_archive_mode(
                                    team_cfg, role, is_coordinator=is_coordinator, is_root_worker=True,
                                )
                            if notified_delegation != (new_worker_sid, mode):
                                _notify_role_delegation(
                                    board, root_sid, team_cfg, role, new_worker_sid,
                                    archive_mode=mode, actual_harness=new_harness, cwd=cwd,
                                )
                                notified_delegation = (new_worker_sid, mode)

                        before_turn_kw = {}
                        if _accepts_kwarg(_launch_or_resume_codex_worker, 'on_before_turn_start'):
                            before_turn_kw['on_before_turn_start'] = notify_before_turn_start
                        worker_sid, baseline_count, actual_harness = _launch_or_resume_codex_worker(
                            board, root_sid, role, cwd, full_prompt, instruction_text, image_paths, existing_worker,
                            harness_override=harness_override, codex_options=codex_options,
                            **({'team_cfg': team_cfg} if company_only else {}),
                            binding_role_id=binding_role_id, dispatch_intent=dispatch_intent,
                            is_coordinator=is_coordinator,
                            **before_turn_kw,
                        )
                    elif host == 'claude':
                        worker_sid, baseline_count, actual_harness = _launch_or_resume_claude_worker(
                            board, root_sid, role, cwd, full_prompt, instruction_text, image_paths, existing_worker,
                            harness_override=harness_override, binding_role_id=binding_role_id, dispatch_intent=dispatch_intent,
                        )
                    elif host == 'antigravity':
                        worker_sid, baseline_count, actual_harness = _launch_or_resume_antigravity_worker(
                            board, root_sid, role, cwd, full_prompt, instruction_text, image_paths, existing_worker,
                            harness_override=harness_override, override_app_model=override_app_model,
                            binding_role_id=binding_role_id, archive_mode=archive_mode,
                            is_coordinator=is_coordinator, team_mode=team_cfg.get('mode') or 'dynamic',
                            dispatch_intent=dispatch_intent, allow_auto_deploy=allow_auto_deploy,
                            **({'scope_paths': norm_scope_paths} if norm_scope_paths else {}),
                        )
                    elif host == 'trae' and coordinated_workflow and is_coordinator:
                        worker_sid, baseline_count, actual_harness = _resume_trae_coordinator(
                            board, existing_worker['worker_session_id'], full_prompt, instruction_text, dispatch_intent,
                        )
                    else:
                        raise RuntimeError(f'不支持的角色宿主：{host}')

                    if on_worker_bound is not None and worker_sid:
                        on_worker_bound(worker_sid)
                    _check_step_cancellation(stop_event, cancel_event)
                    if worker_sid:
                        _record_inflight_worker_attach(
                            root_sid,
                            attach_key,
                            {
                                'worker_sid': worker_sid,
                                'baseline_count': baseline_count,
                                'host': host,
                                'harness': actual_harness,
                                'dispatched_at': step_started_at,
                                **({'app_model': effective_model} if host == 'codex' else {}),
                                **attach_channel,
                                **attach_failover,
                            },
                            state_lock=state_lock,
                            **({'cancel_event': cancel_event} if cancel_event is not None else {}),
                        )

                    if update_slot:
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
                            effective_model=effective_model,
                            harness=actual_harness,
                            worker_sid=worker_sid,
                            brief=active_brief,
                            worker_baseline=baseline_count,
                            slot_id=clean_slot_id,
                            instance_index=valid_instance_index,
                            slice_label=clean_slice_label,
                            scope_paths=norm_scope_paths,
                            phase_label=phase_label,
                            started_at=step_started_at,
                        )
                        teams.update_team_state(
                            root_sid,
                            active_roles=[updated_slot],
                            active_worker_sid=worker_sid,
                            active_worker_baseline=baseline_count,
                            active_harness=actual_harness,
                        )
                    board.bump_event_seq()

                if initial_existing_worker and worker_sid:
                    _retire_replaced_codex_worker(
                        board,
                        root_sid,
                        initial_existing_worker,
                        new_worker_sid=worker_sid,
                        workflow_actor_sid=state.get('workflow_actor_sid'),
                    )
                eff_archive_mode = archive_mode
                if worker_sid == root_sid and not is_root_worker:
                    eff_archive_mode = teams.resolve_role_archive_mode(
                        team_cfg, role, is_coordinator=is_coordinator, is_root_worker=True,
                    )
                if not attached and worker_sid and notified_delegation != (worker_sid, eff_archive_mode):
                    delegation_response = None
                    if not pre_worker_sid and not callable(worker_executor) and host == 'antigravity' and actual_harness == 'app':
                        with board.lock:
                            launch_id = (board.sessions.get(worker_sid) or {}).get('launch_id')
                            launch_info = antigravity_launches(board).get(launch_id) or {}
                            if launch_info.get('delegation_notified_sid') == worker_sid:
                                delegation_response = launch_info.get('delegation_response')
                    if delegation_response is not None:
                        _record_archive_isolation_warning(
                            board, root_sid, role, worker_sid, actual_harness, delegation_response,
                        )
                    else:
                        _notify_role_delegation(
                            board, root_sid, team_cfg, role, worker_sid,
                            archive_mode=eff_archive_mode, actual_harness=actual_harness, cwd=cwd,
                            worker_executor=worker_executor,
                        )

                if not attached and not callable(worker_executor):
                    wait_supported = not preserve_active_roles and teams.supports_async_wait(
                        host,
                        actual_harness,
                        antigravity_transport_mode=get_antigravity_transport_mode(),
                    )
                    wait_kw = {'wait_stats': step_wait_stats} if _accepts_kwarg(_await_worker_reply, 'wait_stats') else {}
                    if cancel_event is not None:
                        wait_kw['cancel_event'] = cancel_event
                    if mid_turn_inject_guard is not None and _accepts_kwarg(_await_worker_reply, 'mid_turn_inject_guard'):
                        wait_kw['mid_turn_inject_guard'] = mid_turn_inject_guard
                    if _accepts_kwarg(_await_worker_reply, 'wait_outcome'):
                        wait_kw['wait_outcome'] = wait_outcome
                    if update_slot:
                        raw_reply = _await_worker_reply(
                            board,
                            root_sid,
                            worker_sid,
                            baseline_count,
                            stop_event,
                            role_id=role['id'],
                            slot_id=clean_slot_id,
                            parallel_group=parallel_group,
                            **({'preserve_active_roles': True} if preserve_active_roles else {}),
                            state_lock=state_lock,
                            **({} if wait_supported else {'allow_wait': False}),
                            **wait_kw,
                        )
                    elif wait_supported:
                        raw_reply = _await_worker_reply(board, root_sid, worker_sid, baseline_count, stop_event, **wait_kw)
                    else:
                        raw_reply = _await_worker_reply(
                            board, root_sid, worker_sid, baseline_count, stop_event, allow_wait=False, **wait_kw,
                        )
                break
            except _AntigravitySendModelUnsupportedError:
                if not (recovery_attempt == 0 and host == 'antigravity'
                        and actual_harness == 'app' and override_app_model):
                    raise
                _check_step_cancellation(stop_event, cancel_event)
                antigravity_sidecar(board).mark_send_model_unsupported()
                override_app_model = False
                resume_attach = None
                wait_outcome.clear()
                if is_root_worker:
                    app_model_switch_skipped_reason = 'send_model_unsupported'
                    if app_model:
                        effective_model = app_model
                else:
                    existing_worker = None
                    pre_worker_sid = worker_sid = None
                    is_reused_worker = False
                    session_rotated = True
                    rotation_reason = 'app_model_switch'
                    cursor_seq = 0
                    pre_usage_sig = pre_transcript_msgs = None
                    worker_session_start_seq = int(teams.ledger_stamp(root_sid).split(':')[1])
                    turn_spec = teams.latest_turn_spec(root_sid, after_seq=effective_turn_start_seq) or turn_spec
                    full_prompt, _ = rebuild_worker_prompt(0)
                    if not teams.is_operator_role(role):
                        full_prompt = worktree_deploy_prompt(
                            full_prompt, checkout, board=board,
                            allow_auto_merge=allow_auto_deploy, allow_auto_deploy=allow_auto_deploy)
    except _SubtaskCanceledByCoordinator:
        canceled = True
    except OSError as exc:
        _attach_failed_worker_context(exc, worker_sid, baseline_count, cwd)
        raise
    except (_HarnessUnavailablePause, RuntimeError, BridgeError, InterruptedError) as exc:
        _check_step_cancellation(stop_event)
        if cancel_event is not None and cancel_event.is_set():
            canceled = True
        else:
            _attach_failed_worker_context(exc, worker_sid, baseline_count, cwd)
            retryable = (
                exc.host == 'antigravity' if isinstance(exc, _HarnessUnavailablePause)
                else bool(_ANTIGRAVITY_RETRYABLE_ERROR.search(str(exc)))
            )
            # An unqualified 429 from a read-only App step can be transient. Explicit
            # subscription limits go to the shared cooldown and same-level host selection.
            subscription_limit = is_quota_exhausted_error(exc) and not _ANTIGRAVITY_TRANSIENT_QUOTA_RE.fullmatch(str(exc))
            if (
                not company_only and retryable and not subscription_limit and host == 'antigravity'
                and not is_coordinator and not is_root_worker
                and not direct_user_target and team_cfg.get('mode') != 'pipeline' and not failover
                and (role.get('permission_mode') == 'read_only' or role.get('action_mode') in {'research', 'review', 'plan'})
                and (stop_event is None or not stop_event.is_set())
                and not host_quota_exhausted('codex') and _is_codex_cli_available()
            ):
                raise _ReadonlyCodexFailover(dict(role, phase_label=phase_label), str(exc)) from exc
            if (
                not is_reused_worker and not attached
                and not isinstance(exc, (_HarnessUnavailablePause, InterruptedError))
                and app_server_bridge.is_payload_or_context_overflow_error(exc)
                and not _fresh_worker_had_progress(board, worker_sid)
            ):
                try:
                    setattr(exc, '_fresh_worker_attempt', True)
                except Exception:
                    pass
            raise
    finally:
        if on_worker_bound is not None:
            on_worker_bound(None)
        if worker_sid:
            _record_worker_hook_diagnostics(board, root_sid, role, worker_sid)
        if update_slot:
            _update_parallel_role_slot(root_sid, role['id'], state_lock, slot_id=clean_slot_id, remove=True)
            board.bump_event_seq()
        else:
            teams.update_team_state(root_sid, active_roles=[])

    _check_step_cancellation(stop_event)
    canceled = canceled or (cancel_event is not None and cancel_event.is_set())
    raw_reply, truncated = teams.truncate_hallucinated_turn_tail(raw_reply)
    if truncated:
        _LOG.warning("Discarded a replayed host envelope in team %s role %s", root_sid, role['id'])
    if not canceled and not raw_reply.strip():
        raw_error = _resolve_worker_empty_reply_error(board, worker_sid, host, _raw=True)
        f_err = compliance_sanitizer.redact_compliance_error(raw_error)
        detail = f'（底层错误：{f_err}）' if f_err else ''
        err = RuntimeError(
            f"角色「{role['name']}」（@{role['mention']}）执行结束但未返回任何有效内容{detail}，协同流程已终止，请重试或检查该宿主日志。"
        )
        _attach_failed_worker_context(err, worker_sid, baseline_count, cwd)
        if compliance_sanitizer.is_privacy_compliance_error(raw_error):
            err._raw_compliance_error = raw_error
        if (
            not is_reused_worker and not attached
            and app_server_bridge.is_payload_or_context_overflow_error(f_err or err)
            and not _fresh_worker_had_progress(board, worker_sid)
        ):
            setattr(err, '_fresh_worker_attempt', True)
        raise err

    changed_files = []
    scoped_changed_files = None
    external_changed_files = []
    commit_deltas = []
    tracked_doc_fetch = set()
    if not step_is_read_only:
        after_files = _snapshot_workspace_files(cwd, scope_paths=local_scopes)
        raw_diff = _diff_workspace_snapshots(before_files, after_files)
        tracked_doc_fetch.update(_tracked_doc_fetch_changes(raw_diff, before_files, after_files))
        trajectory = inspect_step_tool_trajectory(board, worker_sid, baseline_count=baseline_count, cwd=cwd)
        repo_diff = step_state_sensor.diff_step_repo_state(
            cwd, before_repo_state, scope_paths=norm_scope_paths, instruction_text=instruction_text,
            trajectory=trajectory, clean_reply=raw_reply, step_started_at=step_started_at,
            excluded_worktrees=excluded_worktrees,
        )
        raw_diff = [
            *step_state_sensor.merge_raw_diff_with_commits(raw_diff, repo_diff['committed_files']),
            *(path for path in raw_diff if final_gate._changed_path(path) in tracked_doc_fetch),
        ]
        external_changed_files = _collect_external_changes(
            cwd, external_roots, before_external, trajectory, tracked_doc_fetch=tracked_doc_fetch,
        )
        linked_paths = {
            path.removesuffix(_DELETION_SUFFIX): path for path in repo_diff['external_worktree_files']
        }
        external_changed_files = _without_ephemeral_doc_fetch_changes([
            *(path for path in external_changed_files if path.removesuffix(_DELETION_SUFFIX) not in linked_paths),
            *linked_paths.values(),
        ], tracked_doc_fetch)
        changed_files, scoped_changed_files = attribute_step_changed_files(
            cwd, root_sid, raw_diff, trajectory, parallel_group=parallel_group,
            norm_scope_paths=norm_scope_paths, sibling_scope_paths=sibling_scope_paths,
            snapshot_started_at=snapshot_started_at, external_changed_files=external_changed_files,
        )
        changed_files = _without_ephemeral_doc_fetch_changes(changed_files, tracked_doc_fetch)
        if scoped_changed_files is not None:
            scoped_changed_files = _without_ephemeral_doc_fetch_changes(scoped_changed_files, tracked_doc_fetch)
        # Use the same attribution for commit receipts as for snapshot changes,
        # including when multiple workers commit in the same checkout.
        local_attribution = set(changed_files if scoped_changed_files is None else scoped_changed_files)
        external_attribution = set(external_changed_files)
        for delta in repo_diff['commit_deltas']:
            worktree = delta['worktree']
            if worktree:
                files = [path for path in delta['files'] if os.path.join(worktree, path) in external_attribution]
            else:
                files = [path for path in delta['files'] if path in local_attribution]
            if files:
                commit_deltas.append(dict(delta, files=files))
        ActiveWorkspaceClaims.record_touched(cwd, root_sid, changed_files)
    if canceled or (cancel_event is not None and cancel_event.is_set()):
        raise _SubtaskCanceledByCoordinator({
            'changed_files': changed_files,
            'scoped_changed_files': scoped_changed_files,
            'external_changed_files': external_changed_files,
            'tracked_doc_fetch_paths': sorted(tracked_doc_fetch),
            **({'commit_deltas': commit_deltas} if commit_deltas else {}),
        })
    control_intents = runtime_bridge.finish_current_step()
    dag_nodes = []
    has_dag_dependencies = False
    if control_intents:
        structured = runtime_bridge.project_control_intents(control_intents, team_cfg)
        cancel_tasks = structured['cancel_tasks']
        spec_text = structured['spec_text']
        design_confirm_requested = structured['design_confirm_requested']
        design_confirm_summary = structured['design_confirm_summary']
        step_status, step_progress = structured['step_status'], structured['step_progress']
        verdict, verdict_reason = structured['verdict'], structured['verdict_reason']
        delegations, delegation_diagnostics = structured['delegations'], structured['delegation_diagnostics']
        dag_nodes = list(structured.get('dag_nodes') or ())
        has_dag_dependencies = bool(structured.get('has_dependencies'))
        async_handoff = structured['async_handoff']
        raw_reply = teams.strip_runbook_notes(raw_reply, strip_open_tail=False)
        control_reply = delegation_reply = raw_reply
        disabled_probe = False
    else:
        disabled_probe = False
        if not allow_probe:
            without_probe = teams.strip_probe_tags(raw_reply)
            if opening := next(teams._iter_control_matches(without_probe, _PROBE_OPEN_SCAN_RE, 'opening'), None):
                without_probe = without_probe[:opening.start()]
            # Only a probe-rejection recovery step treats a probe-only reply as an error.
            disabled_probe = without_probe != raw_reply
            raw_reply = without_probe
        cancel_tasks = _parse_cancel_tasks(raw_reply) if is_coordinator else []
        raw_reply = _CANCEL_TASK_RE.sub('', raw_reply).strip()
        reply_without_notes = teams.strip_runbook_notes(raw_reply, strip_open_tail=False)
        spec_text, reply_without_spec = teams.extract_and_strip_spec(reply_without_notes)
        design_confirm_requested, design_confirm_summary, reply_without_confirm = (
            teams.extract_and_strip_design_confirm(reply_without_spec)
        )
        step_status, step_progress, reply_without_status = teams.extract_and_strip_step_status_details(reply_without_confirm)
        control_reply = teams.strip_acceptance_tags(reply_without_status)
        control_reply, async_handoff = teams.extract_async_handoff_directive(control_reply)
        raw_reply, _ = teams.extract_async_handoff_directive(raw_reply)
        delegation_reply = teams.strip_probe_tags(control_reply)
        verdict, verdict_reason = (None, '')
        if expect_verdict:
            # Pipeline ordering allows implicit approval. Dynamic convergence needs positive evidence.
            verdict, verdict_reason = teams.parse_verdict(
                delegation_reply, default='PASS' if team_cfg.get('mode') == 'pipeline' else None,
            )
        delegations, delegation_diagnostics = (
            teams.parse_delegations_with_diagnostics(
                delegation_reply, teams.active_roles(team_cfg),
                include_fresh=True, include_verify=True, include_parallel=True, include_routing=True,
            )
            if allow_delegation or (dynamic_controller and is_coordinator) else ([], [])
        )
    blocked_escalations = []
    if delegations and team_cfg.get('mode') != 'pipeline':
        # Choose the controller transfer before committing the reply so only the
        # actual target appears in the transcript.
        upgrade = next((
            item for item in delegations
            if item[0]['id'] == coord_id and role['id'] != coord_id
            and (item[7].get('escalate') or role['id'] == entry_id)
        ), None) if effective_allow_escalation and allow_delegation else None
        if upgrade:
            delegations = [(*upgrade[:7], dict(upgrade[7], escalate=True))]
        else:
            allowed = []
            for item in delegations:
                target_id = item[0]['id']
                if item[7].get('escalate') or (entry_id != coord_id and role['id'] == entry_id and target_id == coord_id):
                    blocked_escalations.append(target_id)
                    env = runtime_bridge.current_control_env() or {}
                    runtime_bridge.cancel_dispatch_nodes(env.get('TOWER_TEAM_RUN_ID'),
                        [item[0].get('_orch_node_id')], reason='blocked_escalation')
                elif allow_delegation:
                    allowed.append(item)
                else:
                    env = runtime_bridge.current_control_env() or {}
                    runtime_bridge.cancel_dispatch_nodes(env.get('TOWER_TEAM_RUN_ID'),
                        [item[0].get('_orch_node_id')], reason='delegation_disabled')
            delegations = allowed
    elif delegations:
        env = runtime_bridge.current_control_env() or {}
        runtime_bridge.cancel_dispatch_nodes(env.get('TOWER_TEAM_RUN_ID'),
            [item[0].get('_orch_node_id') for item in delegations if item[7].get('escalate')],
            reason='blocked_escalation')
        delegations = [item for item in delegations if not item[7].get('escalate')]
    if dag_nodes:
        env = runtime_bridge.current_control_env() or {}
        dag_nodes, delegations = _prune_discarded_dag_dispatch(
            env.get('TOWER_TEAM_RUN_ID'), dag_nodes, delegations)
    frontline = entry_id != coord_id and role['id'] == entry_id and effective_allow_escalation
    deferred_spec_seq = None
    invalid_dispatch_draft = dynamic_controller and defer_terminal_commit and delegation_diagnostics and not delegations
    if (is_coordinator and not turn_read_only and not invalid_dispatch_draft
            and state.get('active_internal_worktree_task') != 'resolve_conflict'):
        if spec_text and not frontline:
            spec_turn_seq = turn_start_seq or state.get('turn_start_seq') or 0
            if defer_terminal_commit and not delegations and teams.is_architect_coordinator(
                team_cfg, role, is_coordinator=is_coordinator, effective_level=role.get('effective_level'),
            ):
                deferred_spec_seq = spec_turn_seq
            else:
                teams.append_ledger_entry(
                    root_sid, 'spec', spec_text, role_id=role['id'], meta={'turn_start_seq': spec_turn_seq},
                )
    if not is_coordinator:
        delegations = [
            (target, brief, False, *options)
            for target, brief, _, *options in delegations
        ]
    probe_directive = (structured.get('probe_directive') if control_intents and allow_probe
                       and dynamic_controller and is_coordinator and not delegations
                       and not preserve_active_roles else None)
    probe_error = ''
    if disabled_probe and not delegations and not (
        teams.clean_display_reply(control_reply) or (step_status == 'waiting' and step_progress)
    ):
        probe_error = '本步禁用探针后，主控仍未提供有效正文、进度或委派'
    elif (not control_intents and allow_probe and dynamic_controller and is_coordinator and team_cfg.get('mode') == 'dynamic'
            and not preserve_active_roles and not delegations and not delegation_diagnostics and not expect_verdict
            and teams.normalize_action_mode(role.get('action_mode')) != 'review' and not role.get('review_gate')):
        probe_directive = teams.parse_probe_directive(control_reply)
        if not probe_directive:
            has_probe_tag = delegation_reply != control_reply or next(
                teams._iter_control_matches(control_reply, _PROBE_OPEN_SCAN_RE, 'opening'), None,
            ) is not None
            if has_probe_tag and not teams.parse_verdict(delegation_reply, default=None)[0]:
                probe_error = '探针格式无效。每次只能提交一个闭合的探针标签，expect 须为 exit0、change 或 nonempty'
    has_probe = bool(probe_directive or probe_error)
    blocked_escalation_draft = (
        dynamic_controller and is_coordinator and blocked_escalations and not delegations and not has_probe
    )
    raw_duration_ms = resumed_elapsed_ms + max(0, round((time.monotonic() - step_started_monotonic) * 1000))
    human_wait_ms = min(raw_duration_ms, max(0, round(float(step_wait_stats.get('human_wait_secs') or 0.0) * 1000)))
    step_duration_ms = max(0, raw_duration_ms - human_wait_ms)
    step_turn_metrics = {'duration_ms': step_duration_ms}
    if worker_sid:
        with board.lock:
            wmemory = board.sessions.setdefault(worker_sid, {'session_id': worker_sid})
            wmemory['last_effective_effort'] = effective_effort or ''
            wmemory['worker_session_start_seq'] = worker_session_start_seq
            wtask = dict(board.sessions.get(worker_sid) or {})
        if role.get('host') == 'antigravity' and worker_sid != root_sid:
            w_native = wtask.get('native_session_id')
            with board.lock:
                wfstate = dict((getattr(board, 'followups', None) or {}).get(worker_sid) or {})
            if w_native and wfstate.get('status') not in {'starting', 'running', 'waiting_relay'}:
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
    if human_wait_ms > 0:
        step_turn_metrics['human_wait_ms'] = human_wait_ms
        step_turn_metrics['raw_duration_ms'] = raw_duration_ms

    delegated_to = [
        target['mention']
        for target, *_ in delegations
        if isinstance(target, dict) and target.get('mention')
    ]
    post_deploy_report = state.get('active_internal_worktree_task') == 'post_deploy_report'
    if post_deploy_report:
        is_intermediate_reply = False
        raw_reply = teams.clean_display_reply(control_reply) or '本轮未返回可展示的答复。'
    elif team_cfg.get('mode') == 'pipeline':
        is_pipeline_final = bool(
            (total_steps and step_index and step_index >= total_steps and verdict != 'REVISE')
            or (role.get('pause_after') and verdict != 'REVISE')
        )
        is_intermediate_reply = not is_pipeline_final
    else:
        is_intermediate_reply = has_probe or bool(delegated_to) or (not is_coordinator and not direct_user_target)
    is_review_reply = bool(role.get('action_mode') == 'review' or role.get('review_gate'))
    reply_meta = {
        'role_name': role['name'],
        'mention': role['mention'],
        'color': role['color'],
        'host': role['host'],
        'harness': role['harness'],
        'actual_harness': actual_harness,
        **({'app_model_switch_skipped_reason': app_model_switch_skipped_reason}
           if app_model_switch_skipped_reason else {}),
        **({'harness_notice': harness_notice} if harness_notice else {}),
        'model': effective_model or '',
        'permission_mode': role['permission_mode'],
        'effort': effective_effort or '',
        'effective_effort': effective_effort or '',
        **({'worker_session_id': worker_sid, 'worker_session_start_seq': worker_session_start_seq}
           if worker_sid else {}),
        **({'warm_cache_effort_preserved_from': warm_cache_effort_preserved_from}
           if warm_cache_effort_preserved_from else {}),
        **({'effort_override': effort_override} if effort_override else {}),
        **({'verify_mode': effective_verify} if effective_verify else {}),
        **({'verify_source': effective_verify_source} if effective_verify and effective_verify_source else {}),
        **({'session_rotated': True, 'rotation_reason': rotation_reason} if session_rotated else {}),
        **({'review_warm_reuse': True} if review_warm_reuse else {}),
        **({'review_round': review_round} if is_review_reply else {}),
        **({'review_tier': role['review_tier']} if is_review_reply and role.get('review_tier') else {}),
        **({'review_diff_mode': role['review_diff_mode']} if is_review_reply and role.get('review_diff_mode') else {}),
        **({'review_diff_truncated': bool(role.get('review_diff_truncated'))} if is_review_reply and role.get('review_diff_mode') else {}),
        **({'review_warm_skipped_reason': role['review_warm_skipped_reason']} if is_review_reply and role.get('review_warm_skipped_reason') else {}),
        **({'slot_id': clean_slot_id} if clean_slot_id else {}),
        **({'instance_index': valid_instance_index} if valid_instance_index else {}),
        **({'slice_label': clean_slice_label} if clean_slice_label else {}),
        **({'scope_paths': norm_scope_paths} if norm_scope_paths else {}),
        **({'parallel_batch_id': parallel_batch_id, 'parallel_size': parallel_size} if parallel_batch_id is not None else {}),
        'is_intermediate': is_intermediate_reply and not (preserve_active_roles and is_coordinator),
        **({'deploy_report_request_id': root_req_id, 'post_deploy_report': True}
           if post_deploy_report and is_coordinator else {}),
        'is_coordinator': bool(is_coordinator),
        **({'is_mid_turn_reply': True} if preserve_active_roles and is_coordinator else {}),
        **({'delegated_to': delegated_to} if control_intents or '<tower-delegate' in delegation_reply.lower() else {}),
        'phase_label': phase_label or '',
        **_role_routing_metadata(role, phase_label),
        'changed_files': changed_files,
        **({'scoped_changed_files': scoped_changed_files} if scoped_changed_files is not None else {}),
        **({'external_changed_files': external_changed_files} if external_changed_files else {}),
        **({'commit_deltas': commit_deltas} if commit_deltas else {}),
        **({'tracked_doc_fetch_paths': sorted(tracked_doc_fetch)} if tracked_doc_fetch else {}),
        'verdict': verdict,
        **({'step_status': step_status} if step_status else {}),
        **({'step_progress': step_progress} if step_progress else {}),
        **({'structured_verification': next((i.payload['receipt']['outputs'].get('verification')
            for i in control_intents if i.kind.value == 'submit_result'), None)} if control_intents else {}),
        **({'probe_wait': {key: probe_directive[key] for key in ('label', 'expect', 'interval', 'timeout', 'cmd_timeout')}}
           if probe_directive else {}),
        'step_index': step_index,
        'total_steps': total_steps,
        'turn_metrics': step_turn_metrics,
    }
    raw_without_spec = raw_reply if control_intents else teams.extract_and_strip_spec(raw_reply)[1]
    result = {
        'reply_meta': reply_meta,
        'seq': None,
        'raw_reply': raw_reply,
        'clean_reply': teams.clean_display_reply(raw_without_spec),
        'spec_text': spec_text,
        **({'deferred_spec_seq': deferred_spec_seq} if deferred_spec_seq is not None else {}),
        'design_confirm_requested': bool(design_confirm_requested and is_coordinator),
        'design_confirm_summary': design_confirm_summary,
        'changed_files': changed_files,
        **({'external_changed_files': external_changed_files} if external_changed_files else {}),
        **({'commit_deltas': commit_deltas} if commit_deltas else {}),
        'verdict': verdict,
        'verdict_reason': verdict_reason,
        'delegations': delegations,
        **({'dag_nodes': dag_nodes, 'has_dependencies': has_dag_dependencies} if dag_nodes else {}),
        'delegation_diagnostics': delegation_diagnostics,
        'blocked_escalations': blocked_escalations,
        'probe_directive': probe_directive,
        'probe_error': probe_error,
        'async_handoff': async_handoff,
        'external_callback_wait': wait_outcome.get('external_callback'),
        'cancel_tasks': cancel_tasks,
        'worker_sid': worker_sid,
        'actual_harness': actual_harness,
        'archive_mode': eff_archive_mode,
        'worker_binding_role_id': binding_role_id,
    }

    if (
        has_probe and is_coordinator and dynamic_controller
        and team_cfg.get('mode') == 'dynamic' and result['clean_reply'].strip()
    ):
        step_prompts = list(probe_followup_prompts)
        if mid_turn_inject_guard is not None:
            # The host reply has already been matched to the latest accepted injection.
            with mid_turn_inject_guard.lock:
                step_prompts.extend(mid_turn_inject_guard.injected_prompts)
        roles = teams.active_roles(team_cfg)
        if _is_mid_turn_progress_query(step_prompts, roles):
            reply_meta.update(is_intermediate=False, is_mid_turn_reply=True)
        elif initial_user_step and _is_mid_turn_progress_query([user_goal], roles):
            reply_meta['is_intermediate'] = False

    actual_wait_supported = teams.supports_async_wait(
        role['host'],
        actual_harness,
        antigravity_transport_mode=get_antigravity_transport_mode(),
    )
    terminal_reply = not (delegations or has_probe or (step_status == 'waiting' if control_intents else
                          actual_wait_supported and teams.parse_wait_directive(control_reply)))
    _check_step_cancellation(stop_event)
    if cancel_event is not None and cancel_event.is_set():
        raise _SubtaskCanceledByCoordinator(reply_meta)
    defer_handoff = (async_handoff is not None and dynamic_controller and is_coordinator
                     and not turn_read_only and not delegations)
    if not defer_commit and not blocked_escalation_draft and not defer_handoff and not invalid_dispatch_draft and not (
        defer_terminal_commit and terminal_reply
    ):
        if (frontline and dynamic_controller and defer_terminal_commit and not turn_read_only
                and state.get('active_internal_worktree_task') != 'resolve_conflict'):
            # The dynamic controller must evaluate the whole wave before exposing its draft.
            result['frontline_reply_deferred'] = True
        else:
            _commit_role_reply(
                board, root_sid, role, result, clear_active_worker=not update_slot,
                allow_mermaid=allow_terminal_mermaid or not terminal_reply,
            )
    if worker_sid == root_sid and not callable(worker_executor):
        # The live transcript must keep its final phase until the reply is in the ledger.
        now_reset = time.time()
        with board.lock:
            rt = board.sessions.get(root_sid)
            if rt:
                rt.pop('worker_status', None)
                rt.pop('completed_at', None)
                rt.update(status='running', updated_at=now_reset)
                if not rt.get('_active_background_turn_kind'):
                    rt['last_activity_at'] = now_reset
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


def _commit_role_reply(board, root_sid, role, result, gate_meta=None, *, clear_active_worker=False, allow_mermaid=True):
    from tatai.core.worktree_guard import (strip_worktree_deploy_callback_cancel,
                                          strip_worktree_merge_handoff_tag,
                                          strip_trailing_worktree_deploy_handoff_tag)

    meta = dict(result['reply_meta'])
    if gate_meta is not None:
        meta['final_gate'] = gate_meta
    reply = result['raw_reply']
    if not allow_mermaid:
        reply = teams._strip_mermaid_fences(reply)
        # Display cleanup can expose a leading fence by dropping envelopes or indentation.
        if reply == result['raw_reply']:
            clean_reply = result['clean_reply']
            cleaned = teams._strip_mermaid_fences(clean_reply)
            if cleaned != clean_reply:
                reply = cleaned
    raw = result['raw_reply']
    final = not any(meta.get(key) for key in ('slot_id', 'parallel_batch_id', 'is_intermediate', 'is_mid_turn_reply'))
    controls = (
        ('_deploy_callback_cancel_control', strip_worktree_deploy_callback_cancel),
        ('_worktree_merge_control', strip_worktree_merge_handoff_tag),
        ('_worktree_deploy_control', strip_trailing_worktree_deploy_handoff_tag),
    )
    progressed = True
    while progressed:
        progressed = False
        for key, strip in controls:
            visible = strip(raw)
            if visible != raw:
                progressed = True
                if final:
                    meta.setdefault(key, raw[len(visible):].strip())
            reply = visible if reply == raw else strip(reply)
            raw = visible
    if final and '_gate_pre_deploy_snapshot' in result:
        meta['_gate_pre_deploy_snapshot'] = result['_gate_pre_deploy_snapshot']
    if (spec_turn_seq := result.pop('deferred_spec_seq', None)) is not None:
        teams.append_ledger_entry(
            root_sid, 'spec', result['spec_text'], role_id=role['id'], meta={'turn_start_seq': spec_turn_seq},
        )
    seq = teams.append_ledger_entry(root_sid, 'role_reply', reply, role_id=role['id'], meta=meta)
    if meta.get('is_coordinator') and (meta.get('post_deploy_report') or 'deploy_report_request_id' in meta):
        state = (teams.get_team_session(root_sid) or {}).get('state') or {}
        teams.update_team_state(root_sid, last_settled_deploy_seq=max(
            seq, _safe_nonneg_int(state.get('last_settled_deploy_seq'))))
    if clear_active_worker:
        teams.update_team_state(
            root_sid, active_worker_sid=None, active_worker_baseline=0, hold_coordinator_draft=False,
        )
    cursor_role_id = result.get('worker_binding_role_id') or role['id']
    teams.advance_worker_cursor(root_sid, cursor_role_id, seq)
    result['seq'] = seq
    board.bump_event_seq()


def _apply_coordinator_deploy_callback_cancel(board, root_sid, cfg, turn_start_seq):
    from tatai.web.handlers import worktree

    coord_id = teams.coordinator_role_id(cfg)
    entry_id = teams.entry_role_id(cfg)
    for entry in reversed(teams.list_ledger_entries(root_sid, after_seq=turn_start_seq)):
        if entry['entry_kind'] in {'user', 'system_trigger'}:
            break
        if entry['entry_kind'] != 'role_reply':
            continue
        meta = entry['meta']
        tag = meta.get('_deploy_callback_cancel_control')
        is_coord = meta.get('is_coordinator')
        authorized_role = (
            is_coord is True
            or (cfg.get('mode') == 'pipeline' and entry['role_id'] == coord_id)
            or (is_coord is None and entry['role_id'] in {coord_id, entry_id})
        )
        if (tag and authorized_role
                and not any(meta.get(key) for key in (
                    'is_intermediate', 'is_mid_turn_reply', 'delegated_to', 'slot_id', 'parallel_batch_id',
                    'imported_baseline', 'worker_error',
                ))):
            return worktree.apply_agent_deploy_callback_cancel(board, root_sid, text=tag)
        break
    return False


def _mermaid_allowed_for_turn(user_goal, turn_user_text):
    # A short follow-up can recover an earlier goal without granting a new format request.
    current_goal = goal_anchor.strip_continue_goal_prefix(user_goal)
    if current_goal != (user_goal or '').strip():
        current_goal = ''
    return teams.user_explicitly_requested_mermaid(current_goal, turn_user_text)


def _mermaid_guard_bounce_count(root_sid, turn_start_seq):
    return int(any(
        entry['entry_kind'] == 'system' and (entry.get('meta') or {}).get('unsolicited_mermaid_guard')
        for entry in teams.list_ledger_entries(root_sid, after_seq=turn_start_seq)
    ))


def _mermaid_rewrite_instruction(board, root_sid, role, bounce_count):
    teams.append_ledger_entry(
        root_sid, 'system', '结单前检测到用户本轮未要求的 Mermaid 图，已退回改写。',
        role_id=role['id'], meta={'unsolicited_mermaid_guard': True, 'bounce_count': bounce_count},
    )
    board.bump_event_seq()
    return (
        '请重新输出本轮最终回复，保留所有已经核实的事实、验证结果和结论。'
        '将未获用户要求的 Mermaid 图改写为单文件自包含的二维矢量 `svg`'
        '（需要动态或交互演示原理时用内嵌 `<svg>` 的 `html-visual`），或直接用文字列表表达同一内容；'
        '禁止用纵向 HTML 文字卡片堆砌。'
        '请只改写回复，禁止输出 `mermaid` 或 `mmd` 代码块。'
    )


def _build_handoff_instruction(prev_role, prev_res, next_role, *, next_phase_label='', user_goal='', role_mandates=None):
    """Build a concrete, task-grounded handoff instruction for the downstream stage."""
    mandates = role_mandates if isinstance(role_mandates, dict) else {}
    next_mandate = (mandates.get(next_role['id']) or '').strip()
    reply_excerpt = (prev_res.get('clean_reply') or '').strip()[:1400]
    changed = _step_changed_files(prev_res)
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
    dynamic_architect_feedback=None,
    dynamic_hops=0,
    dynamic_budget_hops=None,
    dynamic_hop_budget=None,
    dynamic_convergence_state=None,
    dynamic_wave_budget_charged=False,
    dynamic_probe_rejections=0,
    proposal_review_rejects=0,
    delegation_parse_rejects=0,
    parse_diagnostics=None,
    dynamic_handoff_logged=False,
    escalated_to_coordinator=False,
    pending_escalation_takeover=False,
    pending_coordinator_summary=False,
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
    stage_exec_secs=None,
    stage_uncached_tokens=None,
    stage_duration_notified_windows=0,
    stage_budget_bypassed=False,
    dynamic_review_history=None,
    turn_start_head=None,
    turn_commitment=None,
    design_confirmation_required=False,
    design_confirmed=False,
    design_confirmed_by_checkpoint=False,
    design_gate_reason='',
    turn_accumulated_metrics=None,
    preserve_in_turn_session=False,
    deferred_to_async_review=False,
    sync_review_deflect_count=0,
    deferred_review_files=(),
):
    """Record an unavailable channel and transition the team to a resumable checkpoint."""
    paused_at = time.time()
    company_pause = pause.pause_kind == 'company_channel'
    p_meta = _normalize_parallel_meta(parallel_meta)
    checkpoint = {
        'checkpoint_id': uuid.uuid4().hex[:12],
        'kind': pause.pause_kind,
        'paused_at': paused_at,
        'auto_resume_until': paused_at + NATIVE_AUTO_RESUME_WINDOW,
        'next_stage_index': next_stage_index,
        'blocked_role_id': pause.role['id'],
        'blocked_role_name': pause.role['name'],
        **({'next_role_mention': pause.role['mention'], 'next_role_name': pause.role['name']}
           if company_pause else {'blocked_role_mention': pause.role['mention']}),
        'blocked_host': pause.host,
        'reason': pause.reason,
        **({'recovery_mode': 'manual'} if pause.recovery_mode == 'manual' and not company_pause else {}),
        'can_fallback_cli': bool(pause.can_fallback_cli) and not company_pause,
        **({
            'company_recovery_mode': pause.recovery_mode,
            'company_failure_at': paused_at,
            'company_retry_after': paused_at + 60 if pause.recovery_mode == 'aiden' else paused_at,
            'resume_hint': pause.resume_hint or '公司渠道恢复后可点击「重试」继续。',
        } if company_pause else ({'resume_hint': pause.resume_hint} if pause.resume_hint else {})),
        **({'pause_title': pause.pause_title} if pause.pause_title else {}),
        **({'requires_sidecar': True} if pause.requires_sidecar else {}),
        'pending_instruction': pending_instruction,
        'pending_stage_plan': pending_stage_plan or [],
        'dynamic_resume_role_id': dynamic_resume_role_id,
        'dynamic_coordinator_role_id': dynamic_coordinator_role_id,
        'dynamic_remaining_delegations': list(dynamic_remaining_delegations or []),
        'dynamic_feedback_blocks': list(dynamic_feedback_blocks or []),
        **({'dynamic_architect_feedback': dict(dynamic_architect_feedback)} if dynamic_architect_feedback else {}),
        'dynamic_hops': int(dynamic_hops or 0),
        **({'dynamic_budget_hops': int(dynamic_budget_hops)} if dynamic_budget_hops is not None else {}),
        **({'dynamic_hop_budget': int(dynamic_hop_budget)} if dynamic_hop_budget is not None else {}),
        **({'dynamic_convergence_state': dynamic_convergence_state} if dynamic_convergence_state is not None else {}),
        **({'dynamic_wave_budget_charged': True} if dynamic_wave_budget_charged else {}),
        **({'dynamic_probe_rejections': dynamic_probe_rejections} if dynamic_probe_rejections else {}),
        **({'proposal_review_rejects': proposal_review_rejects} if proposal_review_rejects else {}),
        **({'delegation_parse_rejects': delegation_parse_rejects} if delegation_parse_rejects else {}),
        **({'parse_diagnostics': parse_diagnostics} if parse_diagnostics else {}),
        'dynamic_handoff_logged': bool(dynamic_handoff_logged),
        **({'pending_coordinator_summary': True} if pending_coordinator_summary else {}),
        **({
            'escalated_to_coordinator': True,
            'pending_escalation_takeover': bool(pending_escalation_takeover),
        } if escalated_to_coordinator else {}),
        **(_role_routing_metadata(pause.role) if pause.role.get('action_mode') == 'escalate' else {}),
        'allow_cli_fallback': bool(allow_cli_fallback) and not company_pause,
        'effort_override': effort_override,
        **({'force_fresh': True} if force_fresh or getattr(pause, 'force_rotate_reason', None) else {}),
        **({'force_rotate_reason': pause.force_rotate_reason} if getattr(pause, 'force_rotate_reason', None) else {}),
        **({'verify_mode': verify_mode} if verify_mode else {}),
        **({'slice': p_meta['slice']} if p_meta.get('slice') else {}),
        **({'scope': list(p_meta['scope'])} if p_meta.get('scope') else {}),
        **({'parallel': False} if p_meta.get('parallel') is False else {}),
        **({'routing_meta': routing_meta} if routing_meta else {}),
        'user_goal': user_goal,
        'role_mandates': role_mandates or {},
        'role_harness_overrides': dict(role_harness_overrides or {}),
        'revisions_used': revisions_used,
        **({'stage_exec_secs': round(float(stage_exec_secs), 1)} if stage_exec_secs is not None else {}),
        **({'stage_uncached_tokens': int(stage_uncached_tokens)} if stage_uncached_tokens is not None else {}),
        **({'stage_duration_notified_windows': int(stage_duration_notified_windows)} if stage_duration_notified_windows else {}),
        **({'stage_budget_bypassed': True} if stage_budget_bypassed else {}),
        **({'dynamic_review_history': {k: dict(v) for k, v in dynamic_review_history.items()}}
           if dynamic_review_history else {}),
        **({'turn_start_head': turn_start_head} if turn_start_head else {}),
        'deferred_to_async_review': bool(deferred_to_async_review),
        'sync_review_deflect_count': _safe_nonneg_int(sync_review_deflect_count),
        'deferred_review_files': list(deferred_review_files),
        **({'turn_commitment': turn_commitment} if turn_commitment else {}),
        **({'design_confirmation_required': True} if design_confirmation_required else {}),
        **({'design_confirmed': True} if design_confirmed else {}),
        **({'design_confirmed_by_checkpoint': True} if design_confirmed_by_checkpoint else {}),
        **({'design_gate_reason': design_gate_reason} if design_gate_reason else {}),
        **({'turn_accumulated_metrics': dict(turn_accumulated_metrics)} if turn_accumulated_metrics else {}),
        **({'preserve_in_turn_session': True} if preserve_in_turn_session else {}),
    }
    hint = (
        checkpoint['resume_hint'] if company_pause
        else '请打开对应桌面端后点击「重试桌面原生继续」，或点击「本轮改用命令行通道继续」降级执行。'
        if pause.can_fallback_cli
        else '请先打开并连接对应桌面端后，点击「重试继续」。'
    )
    existing_entries = teams.list_ledger_entries(root_sid) or []
    last_entry = existing_entries[-1] if existing_entries else None
    last_meta = (last_entry or {}).get('meta') or {}
    duplicate_pause = (
        isinstance(last_entry, dict)
        and last_entry.get('entry_kind') == 'checkpoint'
        and last_meta.get('kind') == pause.pause_kind
        and (not company_pause or last_meta.get('reason') == pause.reason)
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


def _hop_limit_reason(total_hops, budget_hops, hop_budget, pending_count, target_mention):
    """Build user-facing pause reason for a `hop_limit_guard` checkpoint."""
    usage = f'非产出/返修波次已消耗 {budget_hops}/{hop_budget} 预算'
    if total_hops > budget_hops:
        usage = f'有效产出波次已免扣预算（累计已推进 {total_hops} 波），{usage}'
    else:
        usage = f'本轮{usage}'
    pending = (
        f'还有 {pending_count} 项待派发任务（下一棒 @{target_mention}）'
        if pending_count > 1 else f'下一棒待派发 @{target_mention}'
    )
    return f'{usage}，{pending}。请确认是否继续追加下一段预算。'


def _guard_display_summary(text, limit, *, action=False):
    text = re.sub(r'<(tower-[\w-]+)\b[^>]*(?<!/)>.*?</\1\s*>', '', str(text or ''), flags=re.S | re.I)
    text = re.sub(r'</?tower-[\w-]+\b[^>]*>', '', text, flags=re.I)
    text = teams.clean_display_reply(text).strip()
    if action:
        text = re.sub(r'^(?:\s*【[^】]*】\s*)+', '', text)
        text = re.split(r'[\n。！？]', text, maxsplit=1)[0]
    return ' '.join(compliance_sanitizer.redact_compliance_refs(text).split())[:limit]


def _redact_guard_values(value):
    if isinstance(value, str):
        return compliance_sanitizer.redact_compliance_refs(value)
    if isinstance(value, dict):
        return {key: _redact_guard_values(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_redact_guard_values(item) for item in value]
    return value


def _build_dynamic_guard_checkpoint(
    *,
    kind,
    target_role,
    reason,
    pending_instruction,
    coordinator_role_id,
    remaining_delegations=None,
    feedback_blocks=None,
    total_hops,
    budget_hops,
    hop_budget,
    pending_count=None,
    stall_count=None,
    stall_limit=None,
    stall_kind=None,
    stall_trace=None,
    convergence_state=None,
    escalated_to_coordinator=False,
    pending_escalation_takeover=False,
    allow_cli_fallback=False,
    effort_override=None,
    force_fresh=False,
    verify_mode=None,
    parallel_meta=None,
    routing_meta=None,
    user_goal='',
    role_mandates=None,
    extra_routing=None,
    stage_exec_secs=None,
    stage_uncached_tokens=None,
    stage_duration_notified_windows=0,
    stage_budget_bypassed=False,
    dynamic_review_history=None,
    turn_start_head=None,
    extra_fields=None,
    coordinator_summary='',
):
    """Build checkpoint metadata for `hop_limit_guard` and `convergence_guard` pauses."""
    p_meta = _normalize_parallel_meta(parallel_meta)
    context = {}
    if kind == 'convergence_guard':
        stall_trace = _redact_guard_values(stall_trace or [{
            'role_id': target_role['id'], 'role_mention': target_role['mention'],
            'outcome': 'fail', 'summary': reason, 'round': stall_count or 1}])
        context = {
            'coordinator_summary': (_guard_display_summary(coordinator_summary, 320)
                or _guard_display_summary(stall_trace[-1]['summary'], 320)),
            'pending_action_summary': _guard_display_summary(pending_instruction, 140, action=True)
                or '按原计划再执行当前待办步骤',
        }
    checkpoint = {
        'checkpoint_id': uuid.uuid4().hex[:12],
        'kind': kind,
        'next_stage_index': 0,
        'next_role_id': target_role['id'],
        'next_role_name': target_role['name'],
        'next_role_mention': target_role['mention'],
        'reason': reason,
        'pending_instruction': pending_instruction,
        'dynamic_resume_role_id': target_role['id'],
        'dynamic_coordinator_role_id': coordinator_role_id,
        'dynamic_remaining_delegations': list(remaining_delegations or []),
        'dynamic_feedback_blocks': list(feedback_blocks or []),
        'dynamic_hops': total_hops,
        'dynamic_budget_hops': budget_hops,
        'dynamic_hop_budget': hop_budget,
        'dynamic_handoff_logged': False,
        **({
            'hop_limit_kind': 'budget',
            'total_hop_count': total_hops,
            'hop_count': budget_hops,
            'hop_limit': hop_budget,
            'pending_count': pending_count,
        } if kind == 'hop_limit_guard' else {}),
        **({'stall_count': stall_count} if stall_count is not None else {}),
        **({'stall_limit': stall_limit} if stall_limit is not None else {}),
        **({'stall_kind': stall_kind} if stall_kind is not None else {}),
        **({'stall_trace': stall_trace} if stall_trace else {}),
        **({'dynamic_convergence_state': convergence_state} if convergence_state is not None else {}),
        **({'escalated_to_coordinator': True} if escalated_to_coordinator else {}),
        **({'pending_escalation_takeover': True} if pending_escalation_takeover else {}),
        **(extra_routing or {}),
        **({'stage_exec_secs': round(float(stage_exec_secs), 1)} if stage_exec_secs is not None else {}),
        **({'stage_uncached_tokens': int(stage_uncached_tokens)} if stage_uncached_tokens is not None else {}),
        **({'stage_duration_notified_windows': int(stage_duration_notified_windows)} if stage_duration_notified_windows else {}),
        **({'stage_budget_bypassed': True} if stage_budget_bypassed else {}),
        **({'dynamic_review_history': {k: dict(v) for k, v in dynamic_review_history.items()}}
           if dynamic_review_history else {}),
        **({'turn_start_head': turn_start_head} if turn_start_head else {}),
        **(extra_fields or {}),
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
        **context,
    }
    return _redact_guard_values(checkpoint) if kind == 'convergence_guard' else checkpoint


def _record_dynamic_pause_checkpoint(board, root_sid, checkpoint, *, role_id, ledger_text):
    """Persist a dynamic guard checkpoint (`hop_limit_guard` / `convergence_guard`) and pause turn."""
    if checkpoint.get('kind') == 'convergence_guard':
        ledger_text = checkpoint['reason'] + ('\n想按原计划再试这一步可点击下方按钮；'
            '想换方案、跳过或直接拍板，请在下方输入框直接回复。')
    teams.append_ledger_entry(
        root_sid,
        'checkpoint',
        ledger_text,
        role_id=role_id,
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
            rt.update(
                status='completed',
                status_pending=False,
                updated_at=now,
                last_activity_at=now,
                completed_at=now,
            )
    board.bump_event_seq()
    return 'paused_checkpoint'


def _delegation_failure_summary(diagnostics):
    details = '；'.join(f'第 {item["line"]} 行：{item["reason"]}' for item in diagnostics[:8])
    return f'{len(diagnostics)} 条派单解析失败（{details}{"；其余见账本" if len(diagnostics) > 8 else ""}）'


def _notify_todo_sink(board, method_name, *args, **kwargs):
    try:
        fn = getattr(board, 'notify_todo_sink', None)
        if callable(fn):
            fn(method_name, *args, **kwargs)
    except Exception:
        pass


def dismiss_design_checkpoint(board, root_sid, checkpoint_id=None):
    """Dismiss a `design_confirm` pause checkpoint without running coding waves."""
    if not root_sid or not teams.is_team_session(root_sid):
        raise ValueError('当前会话未开启多 Agent 协作')
    with board.lock:
        if is_team_run_active(root_sid):
            raise TeamBusyError('当前协同任务正在运行，请先停止后再操作')
        info = teams.get_team_session(root_sid) or {}
        state = info.get('state') or {}
        if state.get('status') != 'paused_checkpoint':
            raise TeamBusyError('当前会话未处于方案确认暂停状态')
        cp = state.get('checkpoint') or {}
        if not isinstance(cp, dict) or cp.get('kind') != 'design_confirm':
            raise TeamBusyError('当前暂停检查点不是方案确认门禁')
        if checkpoint_id is not None and checkpoint_id != cp.get('checkpoint_id'):
            raise TeamBusyError('该方案确认检查点已变化，请刷新会话状态')
        teams.append_ledger_entry(
            root_sid,
            'user_confirmation',
            '已暂缓编码，结束本轮方案确认',
            meta={'kind': 'design_confirm_dismissed', 'checkpoint_id': cp.get('checkpoint_id')},
        )
        coord_rid = cp.get('design_coordinator_role_id') or cp.get('dynamic_coordinator_role_id')
        cfg = info['config']
        proposal_owner = (
            _automatic_sticky_updates(state, coord_rid, 'proposal')
            if cfg.get('mode') != 'pipeline' and not cp.get('workflow_turn_id')
            and coord_rid != teams.entry_role_id(cfg)
            and any(r['id'] == coord_rid and r.get('enabled', True) for r in teams.delegatable_roles(cfg))
            else {}
        )
        teams.update_team_state(
            root_sid,
            status='idle',
            last_turn_outcome='completed',
            checkpoint=None,
            inflight_checkpoint=None,
            turn_read_only=False,
            turn_id=None,
            phase_label=None,
            active_probe=None,
            last_error=None,
            last_turn_was_proposal=True,
            **({'last_design_coordinator_role_id': coord_rid} if coord_rid else {}),
            **proposal_owner,
        )
        now = time.time()
        _settle_team_board_session(board, root_sid, now=now, event='team_design_dismissed', unread=False)
        fstate = board.followups.get(root_sid)
        if fstate and fstate.get('team_turn'):
            fstate.update(status='completed', stopped=False, error=None, updated_at=now)
    _notify_todo_sink(board, 'notify_user_abandoned', root_sid, reason='user_abandoned')
    board.bump_event_seq()
    notify = getattr(board, '_feishu_service', None)
    if notify is not None:
        try:
            from tatai.core.board import _notify_feishu
            _notify_feishu(board)
        except Exception:
            pass
    return teams.public_session_info(root_sid)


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
        auto_roles = [r for r in roles if not teams.is_manual_only_role(r)] or roles
        for idx, r in enumerate(auto_roles):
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
    turn_start_seq=0,
    turn_user_text=None,
    role_mandates=None,
    harness_override=None,
    role_harness_overrides=None,
    root_req_id=None,
    initial_revisions=0,
    image_paths=None,
    stop_event=None,
    worker_executor=None,
    resume_worker_attaches=None,
    force_rotate_reason=None,
    force_fresh=False,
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
    pipeline_attaches = dict(resume_worker_attaches or {})
    allow_mermaid = _mermaid_allowed_for_turn(
        user_goal, user_instruction if turn_user_text is None else turn_user_text,
    )
    mermaid_guard_bounces = _mermaid_guard_bounce_count(root_sid, turn_start_seq)

    while idx < len(plan):
        stage = plan[idx]
        role = stage['role']
        if force_rotate_reason:
            role = dict(role, _orch_force_rotate_reason=force_rotate_reason)
            force_rotate_reason = None
        is_gate = bool(stage['review_gate']) and idx > 0
        guard_final_stage = idx == len(plan) - 1 and not allow_mermaid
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
        _save_inflight_checkpoint(root_sid, {
            'next_stage_index': idx,
            'pending_instruction': current_instruction,
            'pending_stage_plan': serialized_plan,
            'user_goal': user_goal,
            'role_mandates': role_mandates or {},
            'role_harness_overrides': dict(overrides),
            'revisions_used': revisions_used,
        })
        step_attach = _pop_resume_worker_attach(pipeline_attaches, role['id'])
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
                defer_commit=guard_final_stage,
                verify_mode=p_verify,
                verify_source=p_verify_source,
                force_fresh=bool(force_fresh and first_step),
                resume_attach=step_attach,
                inflight_attach_key=_worker_attach_key(role['id']),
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

        needs_revision = is_gate and res['verdict'] == 'REVISE' and revisions_used < max_revisions
        if guard_final_stage:
            if not needs_revision and mermaid_guard_bounces < 1 and teams.contains_mermaid_fence(res['clean_reply']):
                mermaid_guard_bounces += 1
                current_instruction = _mermaid_rewrite_instruction(board, root_sid, role, mermaid_guard_bounces)
                continue
            _commit_role_reply(board, root_sid, role, res, clear_active_worker=True, allow_mermaid=False)

        if needs_revision:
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


_CLOSING_REQUEST_RE = re.compile(r'结单|验收|终验|按已有回执|交付汇报|收口')
_MID_TURN_PROGRESS_QUERY_RE = re.compile(
    r'进度|进展|状态|咋样了|怎么样了|卡住|(?:做|跑|执行|处理|推进|走)到(?:了)?哪'
    r'|(?:还在|仍在|正在|正常)(?:运行|执行|推进|处理|跑)|(?:跑完|做完|完成|结束)(?:了|吗|没|[?？])'
    r"|\b(?:status|progress|still running|how(?: is|'s) it going|(?:done|finished) yet)\b",
    re.IGNORECASE,
)
_MID_TURN_CONTROL_RE = re.compile(
    r'取消|停止|终止|停掉|(?:别|不用|不要)(?:再)?跑(?:了)?'
    r'|(?:按照?|照)(?:方案|计划)[^\n，,。；;！？?]{0,20}(?:改|执行|重跑)'
    r'|(?:^|[\n，,。；;！？?])\s*(?:请|直接|尽快|先|立即)*\s*(?:收敛|继续执行|继续推进)'
    r'(?:吧)?(?=$|[\n，,。；;！])'
    r'|\b(?:cancel|stop|abort)\b',
    re.IGNORECASE,
)
_INTERIM_PROGRESS_REPLY_RE = re.compile(
    r'正在(?:运行|执行|编译|测试|审查|处理|构建|打包|推进|跑)'
    r'|仍在(?:后台)?(?:运行|执行|跑|继续)|在正常跑|后台继续(?:运行|执行|跑|推进)'
    r'|尚未(?:完成|执行|结束|收口|验证)|还没(?:跑完|完成|结束)|未完成|进行中|后半段|稍等'
    r'|预计(?:还需|过)?\s*\d|等待[^\n。；;]*?(?:结果|输出|完成)'
    r'|\b(?:still running|in progress|not (?:yet )?(?:done|finished|complete))\b',
    re.IGNORECASE,
)


def _is_mid_turn_progress_query(prompts, role_list):
    stripped_prompts = [teams.parse_user_mention(prompt.strip(), role_list)[1] for prompt in prompts if prompt.strip()]
    return bool(stripped_prompts) and all(
        _MID_TURN_PROGRESS_QUERY_RE.search(prompt)
        and teams.is_acceptance_query(prompt)
        and not teams._has_imperative_execution_clause(prompt)
        and not _CLOSING_REQUEST_RE.search(prompt)
        and not _MID_TURN_CONTROL_RE.search(prompt)
        for prompt in stripped_prompts
    )


_MANUAL_STOP_NOTICE = (
    '上一轮曾被用户手动停止；本轮消息由用户本人手动发出，具备正常执行与委派权限。'
    '请直接按本轮用户消息意图响应：仅咨询或复盘则直接作答，下达新指令或要求继续则按编队规范正常推进，'
    '未经用户要求勿擅自续跑此前被中断的旧任务。'
)


def _manual_stop_is_active(state):
    return (state.get('manual_stop_active') or state.get('status') == 'stopped'
            or state.get('last_turn_outcome') == 'stopped')


def _is_interim_progress_reply(draft):
    return bool(_INTERIM_PROGRESS_REPLY_RE.search(draft or ''))


_REVIEW_VERDICT_REVISE_RE = re.compile(
    r'<tower-verdict\b[^>]*\bstatus\s*=\s*["\']?(?:REVISE|FAIL|REJECT)["\']?',
    re.IGNORECASE,
)
_BENIGN_REVIEW_PHRASE_RE = re.compile(
    r'(?:'
    r'(?:无|没有|未见|未发现|未出现|不存在|无需|不涉及|零)\s*(?:任何)?\s*'
    r'(?:P[01](?:\s*(?:[/、,，]|或)\s*P[01])*(?:\s*(?:级|类)?\s*阻断(?:性)?(?:缺陷|问题|项)?)?'
    r'|阻断(?:性)?(?:缺陷|问题|项)?|必须修复(?:项|问题)?)'
    r'|(?:无需|不|不用|不必|未)\s*打回'
    r'|(?<!未)(?<!尚未)(?<!没有)(?<!没)(?<!不)(?<!无法)(?<!未能)'
    r'(?:闭合|关闭|修复|解决)[^，,。；;\n未没不]{0,16}打回(?:项|问题)?'
    r'|打回(?:项|问题)?(?:均已|已经|已|全部已|全部|均|保持)(?:闭合|关闭|修复|解决)'
    r'|\b0\s*(?:个|条|项)?\s*(?:P[01](?:\s*(?:[/、,，]|或)\s*P[01])*(?:\s*(?:级|类)?\s*阻断(?:性)?(?:缺陷|问题|项)?)?|阻断(?:性)?(?:缺陷|问题|项)?)'
    r'|(?:P[01](?:\s*(?:[/、,，]|或)\s*P[01])*|阻断(?:性)?(?:缺陷|问题|项)?)\s*[:：=]?\s*0\b'
    r')',
    re.IGNORECASE,
)
_REVIEW_BLOCKING_RE = re.compile(
    r'(?:'
    r'\bREQUEST_CHANGES\b'
    r'|不建议(?:直接)?放行|暂不放行|不予放行|不能放行'
    r'|打回|必须修复'
    r'|阻断(?:性)?(?:缺陷|问题)'
    r'|\bP[01]\s*(?:级|类)?\s*阻断'
    r'|阻断\s*(?:级|性)?\s*[:：]?\s*\bP[01]\b'
    r')',
    re.IGNORECASE,
)


def _review_entry_is_clean(entry):
    meta = entry.get('meta') or {}
    if meta.get('worker_error'):
        return False
    verdict = str(meta.get('verdict') or '').strip().upper()
    if verdict in {'REVISE', 'FAIL', 'REJECT', 'REQUEST_CHANGES'}:
        return False
    text = str(entry.get('text') or '')
    if not text.strip():
        return False
    step_status, _ = _step_status_and_progress(text, meta)
    if step_status in {'failed', 'blocked'}:
        return False
    if _REVIEW_VERDICT_REVISE_RE.search(text):
        return False
    if verdict in {'PASS', 'CLEAN'}:
        return True
    cleaned = _BENIGN_REVIEW_PHRASE_RE.sub(' ', text)
    if not verdict and teams.parse_verdict(text, default=None)[0] in {'REVISE', 'FAIL', 'REJECT'}:
        return False
    if _REVIEW_BLOCKING_RE.search(cleaned):
        return False
    return True


def _review_entry_scope(entry, *, cwd=None):
    meta = entry.get('meta') or {}
    scopes = _normalize_review_rel_paths(meta.get('scope_paths'), cwd=cwd, keep_full_scope=True)
    return scopes, teams.normalize_delegate_slice(meta.get('slice_label'))


def _review_entry_is_superseded(target_seq, target_entry, recent_reviews, *, cwd=None):
    """A later independent review must cover the full scope of this finding."""
    if _review_entry_is_clean(target_entry):
        return False
    scopes, slice_label = _review_entry_scope(target_entry, cwd=cwd)
    later_clean = [
        _review_entry_scope(entry, cwd=cwd) for seq, entry in recent_reviews
        if seq > target_seq and _review_entry_is_clean(entry)
    ]
    if any(not later_scopes and not later_slice for later_scopes, later_slice in later_clean):
        return True
    if scopes:
        reviewed_paths = {path for later_scopes, _ in later_clean for path in (later_scopes or ['.'])}
        return all(_path_covered_by_scopes(
            target, reviewed_paths, allow_dot_for_external=cwd is None,
        ) for target in scopes)
    return any(
        (later_scopes and _scope_covers_all_files(later_scopes))
        or (slice_label and not later_scopes and later_slice == slice_label)
        for later_scopes, later_slice in later_clean
    )


def _recent_independent_reviews(receipt_entries, role_map, latest_write_seq):
    reviews = []
    for idx, entry in enumerate(receipt_entries or (), start=1):
        seq = _receipt_seq(entry, idx)
        _, _, perm, _, is_reviewer = _receipt_role_flags(entry, role_map)
        if seq >= latest_write_seq and is_reviewer and perm == 'read_only':
            reviews.append((seq, entry))
    return reviews


def _superseded_review_seqs(receipt_entries, role_map, latest_write_seq, *, cwd=None):
    reviews = _recent_independent_reviews(receipt_entries, role_map, latest_write_seq)
    return {
        seq for seq, entry in reviews if not (entry.get('meta') or {}).get('worker_error')
        and _review_entry_is_superseded(seq, entry, reviews, cwd=cwd)
    }


def _reviews_clean(recent_reviews, *, cwd=None):
    return any(_review_entry_is_clean(entry) for _, entry in recent_reviews) and all(
        _review_entry_is_clean(entry) or _review_entry_is_superseded(seq, entry, recent_reviews, cwd=cwd)
        for seq, entry in recent_reviews
    )


def _receipts_have_clean_independent_review(receipt_entries, roles, *, cwd=None):
    """Require a clean review covering findings since the latest write (or post-PASS low-risk tweaks)."""
    role_map = roles or {}
    entries_list = list(receipt_entries or ())
    latest_write_seq = _latest_write_receipt_seq(entries_list, role_map, cwd=cwd)
    recent_reviews = _recent_independent_reviews(entries_list, role_map, latest_write_seq)
    if _reviews_clean(recent_reviews, cwd=cwd):
        return True
    if latest_write_seq <= 0:
        return False
    latest_prod_write_seq = _latest_prod_write_receipt_seq(entries_list, role_map, cwd=cwd)
    if latest_prod_write_seq >= latest_write_seq:
        return False
    first_write_seq = 0
    post_prod_files = []
    for idx, entry in enumerate(entries_list, start=1):
        seq = _receipt_seq(entry, idx)
        is_write, is_prod, files = _write_receipt_files(entry, role_map, cwd=cwd)
        if not is_write:
            continue
        if first_write_seq == 0:
            first_write_seq = seq
        if seq > latest_prod_write_seq:
            if is_prod or not files or not all(_is_low_risk_asset_path(f) for f in files):
                return False
            post_prod_files.extend(files)
    if not post_prod_files:
        return False
    min_review_seq = latest_prod_write_seq if latest_prod_write_seq > 0 else first_write_seq
    prod_reviews = _recent_independent_reviews(entries_list, role_map, min_review_seq)
    if not _reviews_clean(prod_reviews, cwd=cwd):
        return False
    if _receipts_have_unresolved_failure_signal(entries_list, role_map, cwd=cwd):
        return False
    return _receipts_have_passing_verification(
        entries_list, changed_files=post_prod_files, after_seq=latest_write_seq,
    )


def _entry_model_and_host(entry, roles) -> tuple[str, str]:
    """Resolve effective `(model, host)` for a ledger receipt, keeping Aiden offloaded GPT distinct from Gemini."""
    role_map = roles or {}
    rid = str((entry or {}).get('role_id') or '').strip()
    meta = (entry or {}).get('meta') or {}
    role_cfg = role_map.get(rid) or role_map.get(teams.base_role_id(rid)) or {}
    model = str(meta.get('effective_model') or meta.get('model') or role_cfg.get('model') or '').strip()
    host = str(meta.get('to_host') or meta.get('host') or role_cfg.get('host') or '').strip()
    origin_host = str(meta.get('aiden_gemini_origin_host') or '').strip()
    model_lower = model.lower()
    if (
        origin_host
        and not meta.get('review_aiden_offloaded')
        and (model_lower.startswith('aiden_gw/gemini') or model_lower.startswith('gemini'))
    ):
        host = origin_host
    return model, host


def _receipts_have_clean_heterogeneous_review(receipt_entries, roles, *, cwd=None) -> bool:
    """Return True when every production write file is covered by a cross-family clean independent review."""
    role_map = roles or {}
    entries_list = list(receipt_entries or ())
    if not _receipts_have_clean_independent_review(entries_list, role_map, cwd=cwd):
        return False
    hetero_fn = getattr(team_policy, 'is_heterogeneous_pair', None)
    if not callable(hetero_fn):
        return False
    prod_writes = []
    latest_prod_write_seq = 0
    for idx, entry in enumerate(entries_list, start=1):
        seq = _receipt_seq(entry, idx)
        is_write, is_prod, files = _write_receipt_files(entry, role_map, cwd=cwd)
        if is_write and is_prod:
            latest_prod_write_seq = max(latest_prod_write_seq, seq)
            w_rid = str(entry.get('role_id') or '').strip()
            w_base = teams.base_role_id(w_rid)
            w_model, w_host = _entry_model_and_host(entry, role_map)
            prod_files = [
                team_policy.normalize_changed_path(f)
                for f in _normalize_attributed_file_paths(files or (), cwd)
                if team_policy.normalize_changed_path(f)
                and not team_policy.is_low_risk_asset_path(f, allow_svg_and_readme=False)
            ]
            prod_writes.append((w_rid, w_base, w_model, w_host, prod_files))
    if latest_prod_write_seq <= 0 or not prod_writes:
        return False
    clean_reviews = []
    for _, r_entry in _recent_independent_reviews(entries_list, role_map, latest_prod_write_seq):
        if not _review_entry_is_clean(r_entry):
            continue
        r_rid = str(r_entry.get('role_id') or '').strip()
        r_base = teams.base_role_id(r_rid)
        r_model, r_host = _entry_model_and_host(r_entry, role_map)
        r_scopes, _ = _review_entry_scope(r_entry, cwd=cwd)
        clean_reviews.append((r_rid, r_base, r_model, r_host, r_scopes))
    if not clean_reviews:
        return False

    def _scope_covers(scopes, target_path):
        if not scopes:
            return True
        return _path_covered_by_scopes(target_path, scopes, allow_dot_for_external=cwd is None)

    for w_rid, w_base, w_model, w_host, prod_files in prod_writes:
        matching_reviews = [
            r_scopes
            for r_rid, r_base, r_model, r_host, r_scopes in clean_reviews
            if r_rid != w_rid and r_base != w_base and hetero_fn(w_model, w_host, r_model, r_host)
        ]
        if not matching_reviews:
            return False
        if prod_files:
            for prod_path in prod_files:
                if not any(_scope_covers(r_scopes, prod_path) for r_scopes in matching_reviews):
                    return False
    return True


_COMMIT_REQUEST_RE = re.compile(
    r'(?:'
    r'\bgit\s+commit\b'
    r'|提交(?:代码|改动|变更|收口|当前改动|本轮改动|到[^\n，,。；;？?]{1,16}分支)'
    r'|(?:做(?:个|一次)|完成|执行|进行|帮我|顺手|顺便|并|改完|修完)\s*提交(?=(?:一下|下)?(?:$|[\s，,。；;！!]))'
    r'|(?:please\s+|go\s+ahead\s+and\s+)?commit\s+(?:the\s+|these\s+|all\s+|your\s+)?(?:changes|code|files|edits)\b'
    r')',
    re.IGNORECASE,
)
_COMMIT_NEGATION_RE = re.compile(
    r'(?:'
    r'(?:不要|别|勿|切勿|严禁|禁止|不得|不可|先不|先别|暂不|未|尚未|还没|没有|无需|不用|不必|不能|不需|不)\s*(?:执行|进行|做)?\s*(?:git\s+)?(?:提交|commit)'
    r'|\b(?:do\s+not|don\'t|never|without|no)\s+(?:git\s+)?commit\b'
    r')',
    re.IGNORECASE,
)
_COMMIT_QUESTION_RE = re.compile(
    r'(?:是否|要不要|需不需要|能不能|可不可以|吗\s*[？?]?$|呢\s*[？?]?$|[？?]$)',
    re.IGNORECASE,
)


def _turn_requests_uncommitted_commit(
    stripped_turn_text: str, turn_committed: bool, *, effective_turn_goal: str = '',
) -> bool:
    """Detect explicit affirmative commit requests when no commit has landed yet."""
    if turn_committed:
        return False
    turn_text = str(stripped_turn_text or '').strip()
    if turn_text and _COMMIT_NEGATION_RE.search(turn_text):
        # Respect explicit user override declining commit in this turn.
        has_affirmative_turn = any(
            not (_COMMIT_QUESTION_RE.search(piece) or teams.is_acceptance_query(piece) or _COMMIT_NEGATION_RE.search(piece))
            and _COMMIT_REQUEST_RE.search(piece)
            for piece in (c.strip() for c in re.split(r'[\n。；;，,]+', turn_text))
            if piece
        )
        if not has_affirmative_turn:
            return False
    candidate = turn_text
    if (
        effective_turn_goal
        and (
            not candidate
            or not goal_anchor.is_substantive_goal(candidate)
            or goal_anchor.is_short_choice_approval(candidate)
        )
    ):
        candidate = str(effective_turn_goal).strip()
    if not candidate or teams.is_acceptance_query(candidate):
        return False
    for clause in re.split(r'[\n。；;，,]+', candidate):
        piece = clause.strip()
        if not piece:
            continue
        if _COMMIT_QUESTION_RE.search(piece) or teams.is_acceptance_query(piece):
            continue
        if _COMMIT_NEGATION_RE.search(piece):
            continue
        if _COMMIT_REQUEST_RE.search(piece):
            return True
    return False


def _resolve_turn_started_at(root_sid, turn_start_seq, entries):
    if isinstance(turn_start_seq, int) and not isinstance(turn_start_seq, bool) and turn_start_seq > 0:
        for entry in teams.list_ledger_entries(root_sid, after_seq=turn_start_seq - 1):
            seq = entry.get('seq')
            if seq == turn_start_seq:
                ts = entry.get('created_at')
                if isinstance(ts, (int, float)) and not isinstance(ts, bool):
                    return float(ts)
                break
            if isinstance(seq, int) and seq > turn_start_seq:
                break
    for entry in entries or ():
        ts = entry.get('created_at')
        if isinstance(ts, (int, float)) and not isinstance(ts, bool):
            return float(ts)
    return 0.0


def _format_workspace_status(initial_workspace, workspace, *, allowed_paths=None):
    init_map = initial_workspace if isinstance(initial_workspace, dict) else {}
    cur_map = workspace if isinstance(workspace, dict) else {}
    if allowed_paths is not None:
        allowed = {path.removesuffix(' (已删除/还原)') for path in allowed_paths}
        init_map = {path: state for path, state in init_map.items() if path in allowed}
        cur_map = {path: state for path, state in cur_map.items() if path in allowed}
    lines = []
    for path, state in sorted(cur_map.items()):
        code = state[0] if state else ''
        if code == 'FS':
            prev = init_map.get(path)
            if prev is None:
                lines.append(f'A {path}')
            elif prev != state:
                lines.append(f'M {path}')
            continue
        lines.append(f'{code} {path}')
    for path, prev in sorted(init_map.items()):
        if prev and prev[0] == 'FS' and path not in cur_map:
            lines.append(f'D {path}')
    return lines


def capture_accepted_tree_snapshot(board, root_sid, cwd, *, note=''):
    """Capture a verified repo tree snapshot + recent receipts when the user accepts current code."""
    if not cwd and board is not None and root_sid:
        with board.lock:
            cwd = (board.sessions.get(root_sid) or {}).get('cwd') or ''
    snap = _capture_verified_repo_snapshot(cwd)
    if snap is None:
        return None
    recent_receipts = []
    for entry in reversed(teams.list_ledger_entries(root_sid) or ()):
        meta = entry.get('meta') or {}
        if _is_gate_receipt_boundary(entry):
            break
        if entry.get('entry_kind') != 'role_reply' or not entry.get('role_id'):
            continue
        if meta.get('delegated_to') or meta.get('is_coordinator') or meta.get('imported_baseline'):
            continue
        recent_receipts.append({
            'role': entry.get('role_id') or '',
            'seq': entry.get('seq'),
            'changed_files': list(_step_changed_files(meta))[:10],
            'reply_excerpt': str(entry.get('text') or '').strip()[:160],
        })
        if len(recent_receipts) == 6:
            break
    recent_receipts.reverse()
    return {
        **snap,
        'passed_gate_seq': None,
        'accepted_by_user': True,
        'accept_note': (note or '').strip()[:300],
        'passed_summary': (note or '用户已明确采纳当前代码与验收结果').strip()[:400],
        'passed_receipts': recent_receipts,
    }


def _is_gate_receipt_boundary(entry, *, ignore_deploy_handoff=False):
    if entry.get('entry_kind') != 'gate':
        return False
    meta = entry.get('meta') or {}
    if meta.get('gate_verdict') == 'ACCEPTED':
        return True
    return meta.get('gate_verdict') == 'PASS' and not (
        ignore_deploy_handoff
        and meta.get('tier_reason') in {'deploy_handoff_check', 'worktree_deploy_continue_guard'}
    )


def _gate_history(root_sid, turn_start_seq, roles, *, ignore_deploy_handoff_pass=False):
    """Collect the latest task's ledger entries within the last accepted boundary."""
    history = []
    for entry in reversed(teams.list_ledger_entries(root_sid)):
        if entry['seq'] > turn_start_seq:
            continue
        if _is_gate_receipt_boundary(entry, ignore_deploy_handoff=ignore_deploy_handoff_pass):
            break
        if entry['seq'] == turn_start_seq:
            continue
        meta = entry['meta']
        if entry['entry_kind'] == 'user' and not (
            meta.get('mid_turn') or meta.get('imported_baseline') or meta.get('trigger')
            or meta.get('internal_worktree_task') or meta.get('gate_rework')
            or meta.get('async_review_fix')
            or goal_anchor._is_automatic_goal(entry['text'])
        ):
            _, text = teams.parse_user_mention(goal_anchor.clean_goal_text(entry['text']), roles)
            if (
                goal_anchor.is_substantive_goal(text) and not goal_anchor.is_short_choice_approval(text)
                and not teams.is_acceptance_query(text)
            ):
                break
        history.append(entry)
    return list(reversed(history))


DETERMINISTIC_GATE_MAX_REJECTIONS = 2

_DELIVERY_TAG_RE = re.compile(r'<tower-(?:merge-to-main|deploy-after-merge)\b', re.I)
_REVIEW_PASS_CLAIM_RE = re.compile(r'(?:审查|复审|评审|终审).{0,12}(?:已通过|通过|PASS|CLEAN)', re.I)
_DEPLOY_DONE_CLAIM_RE = re.compile(
    r'(?:已|已经).{0,12}(?:合回|部署|重启|生效)|(?:合回|部署|重启).{0,12}(?:完成|生效)', re.I)
_PENDING_DEPLOY_RE = re.compile(r'待|等待|尚未|未(?:完成|部署|合回|生效)|未合回|未部署|没有|不(?:会|得|允许)|禁止|后续|之后|将|计划|需要|请求|(?:合回|部署|重启|上线|生效|完成)后|交付.*(?:执行|处理)|前序|上一(?:批|轮|次|版)|第\s*\d+\s*批|此前|先前|之前|历史|刚才|刚刚|中午|昨晚|昨天|原版|基线|v?\d+\.\d+\.\d+\s*版')


def _strip_closing_delivery_controls(text):
    """Audit the same visible prose as the reply commit's trailing-control cleanup."""
    from tatai.core.worktree_guard import (strip_worktree_deploy_callback_cancel,
                                          strip_worktree_merge_handoff_tag,
                                          strip_trailing_worktree_deploy_handoff_tag)

    visible = str(text or '')
    controls = (strip_worktree_deploy_callback_cancel, strip_worktree_merge_handoff_tag,
                strip_trailing_worktree_deploy_handoff_tag)
    while True:
        previous = visible
        for strip in controls:
            visible = strip(visible)
        if visible == previous:
            return visible


def _closing_claims_review_pass(draft):
    return any(_REVIEW_PASS_CLAIM_RE.search(clause) and not re.search(r'未通过|不通过|尚未|待|等待|需', clause)
               for clause in re.split(r'[。！!；;，,\n]', _strip_closing_delivery_controls(draft)))


def _closing_deterministic_issue(draft, *, review_history=None, worktree_deploy_deferred=False,
                                 post_deploy_closeout=False, review_waived=False, has_code_changes=None):
    raw_draft = str(draft or '')
    delivery = bool(_DELIVERY_TAG_RE.search(raw_draft))
    visible_draft = _strip_closing_delivery_controls(raw_draft)
    if worktree_deploy_deferred and not post_deploy_closeout and (delivery or has_code_changes is not False):
        visible_draft = re.sub(r'```[\s\S]*?```|`[^`\n]*`|「[^」]*」|“[^”]*”', '', visible_draft)
        for clause in re.split(r'[。！!；;，,\n]', visible_draft):
            if _DEPLOY_DONE_CLAIM_RE.search(clause) and not _PENDING_DEPLOY_RE.search(clause):
                return '隔离任务尚未结算部署，不得宣称已合回、部署或重启生效。'
    return None


def _rebase_cow_slice_result_to_workspace(res, gate_cwd, *, slice_scope=None, sibling_scopes=None):
    """Reattribute parent-workspace observations after an isolated write wave settles."""
    if not gate_cwd:
        return res
    meta = res.setdefault('reply_meta', {})
    own = _normalize_review_rel_paths(slice_scope, cwd=gate_cwd, keep_full_scope=True)
    siblings = [
        scope for raw in sibling_scopes or ()
        if teams.is_narrow_scope(scope := _normalize_review_rel_paths(raw, cwd=gate_cwd, keep_full_scope=True))
    ]

    def keep(path):
        clean = path.removesuffix(_DELETION_SUFFIX)
        return (not own or _path_covered_by_scopes(clean, own)
                or not any(_path_covered_by_scopes(clean, scope) for scope in siblings))

    def canonical(paths):
        return teams.canonicalize_workspace_paths(
            paths, cwd=gate_cwd, preserve_deletion_suffix=True,
        )

    external = canonical([*(res.get('external_changed_files') or ()),
                          *(meta.get('external_changed_files') or ())])
    restored = [path for path in external if not os.path.isabs(path) and keep(path)]
    external = [path for path in external if os.path.isabs(path)]
    for key in ('changed_files', 'scoped_changed_files'):
        if key == 'scoped_changed_files' and res.get(key) is None and meta.get(key) is None:
            continue
        values = [*(res.get(key) or ()), *(meta.get(key) or ())]
        rebased = list(dict.fromkeys([*(path for path in canonical(values) if keep(path)), *restored]))
        res[key] = rebased
        meta[key] = rebased
    res['external_changed_files'] = external
    meta['external_changed_files'] = external
    deltas = meta.get('commit_deltas') or res.get('commit_deltas') or ()
    rebased_deltas = []
    for delta in deltas:
        if not isinstance(delta, dict):
            rebased_deltas.append(delta)
            continue
        delta = dict(delta)
        worktree = delta.get('worktree')
        if worktree and teams.canonicalize_workspace_path(worktree, cwd=gate_cwd, keep_full_scope=True) == '.':
            delta['worktree'] = None
            delta['files'] = [path for path in canonical([
                os.path.join(worktree, path) for path in delta.get('files') or ()
            ]) if keep(path)]
        elif not worktree:
            delta['files'] = [path for path in canonical(delta.get('files')) if keep(path)]
        rebased_deltas.append(delta)
    if deltas:
        res['commit_deltas'] = rebased_deltas
        meta['commit_deltas'] = rebased_deltas
    return res


def _path_covered_by_scopes(target_path, scopes, *, allow_dot_for_external=False):
    """A full workspace scope cannot certify a different repository."""
    return any(
        target_path == scope or target_path.startswith(scope.rstrip('/') + '/')
        or (scope == '.' and (allow_dot_for_external or not os.path.isabs(target_path)))
        for scope in scopes
    )


def _normalize_attributed_file_paths(paths, cwd=None):
    return teams.canonicalize_workspace_paths(
        paths, cwd=cwd, preserve_deletion_suffix=True, keep_full_scope=True,
    )


def _scope_covers_all_files(scope_paths):
    return not scope_paths or any(str(p).strip() in {'.', './', '*', '**'} for p in scope_paths)


def _hash_paths_for_review(cwd, paths):
    scopes = _normalize_attributed_file_paths(paths, cwd)
    if not cwd or not scopes or _scope_covers_all_files(scopes):
        return {}
    try:
        proc = subprocess.run(['git', 'ls-files', '-co', '--exclude-standard', '-z', '--',
                               *(':(literal)' + p.removesuffix(_DELETION_SUFFIX) for p in scopes)],
                              cwd=cwd, capture_output=True, check=True)
        files = set(proc.stdout.decode().split('\0')) - {''}
    except (OSError, subprocess.SubprocessError):
        files = set()
    files.update(p.removesuffix(_DELETION_SUFFIX) for p in scopes)
    hashes = {}
    for path in files:
        if scopes and not any(p == path or path.startswith(p.rstrip('/') + '/')
                              for p in (x.removesuffix(_DELETION_SUFFIX) for x in scopes)):
            continue
        target = Path(cwd) / path
        try:
            target.absolute().relative_to(Path(cwd).absolute())
            if '..' in Path(path).parts or os.path.isabs(path):
                continue
            if target.is_symlink():
                data = ('symlink:' + os.readlink(target)).encode()
            elif target.is_file():
                data = (b'executable:' if target.stat().st_mode & 0o111 else b'file:') + target.read_bytes()
            elif not target.exists():
                hashes[path] = 'deleted'
                continue
            else:
                continue
            hashes[path] = hashlib.sha256(data).hexdigest()
        except (OSError, ValueError):
            continue
    return hashes


def _review_tree_file_entries(cwd, tree_sha, paths):
    """Read only requested tree entries; never hash or persist the whole repository."""
    if not cwd or not re.fullmatch(r'[0-9a-fA-F]{40,64}', str(tree_sha or '')) or not paths:
        return None
    try:
        proc = subprocess.run(['git', 'ls-tree', '-rz', '--full-tree', tree_sha, '--',
                               *(':(literal)' + path for path in paths)],
                              cwd=cwd, capture_output=True, check=True)
        entries = {}
        for row in proc.stdout.split(b'\0'):
            if row:
                value, path = row.split(b'\t', 1)
                entries[os.fsdecode(path)] = value
        return entries
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def _delivery_has_current_clean_review(receipts, roles, review_history, current_tree, production_files,
                                       *, cwd=None, current_content_tree='', current_file_hashes=None,
                                       allow_receipt_fallback=True):
    history = [e for e in (review_history or {}).values() if isinstance(e, dict)
               and e.get('verdict') in {'PASS', 'CLEAN'}]
    has_receipt = _receipts_have_clean_independent_review(receipts, roles, cwd=cwd)
    covered = set()
    fallback_verified = None
    tree_entries = {}
    production = _normalize_review_rel_paths(production_files, cwd=cwd)
    full_production = _normalize_review_rel_paths(production_files, cwd=cwd, keep_full_scope=True)
    unknown_production = '.' in full_production or (not production and production_files)
    full_certificate = False
    def may_use_unchanged_production():
        nonlocal fallback_verified
        if fallback_verified is None:
            fallback_verified = (not _receipts_have_unresolved_failure_signal(receipts, roles, cwd=cwd)
                and _receipts_have_passing_verification(receipts, changed_files=production))
        return fallback_verified

    for entry in history:
        tree_matches = bool(current_tree and entry.get('verified_tree_sha') == current_tree)
        content_matches = bool(current_content_tree and
                               entry.get('verified_content_tree_sha') == current_content_tree)
        scopes = _normalize_review_rel_paths(entry.get('reviewed_files'), cwd=cwd, keep_full_scope=True)
        all_files = entry.get('covers_all_files') or '.' in scopes
        if all_files and (content_matches or (tree_matches and has_receipt)):
            full_certificate = True
        hashes = entry.get('verified_file_hashes') or {}
        previous_entries = current_entries = None
        if all_files and not content_matches and not (tree_matches and has_receipt):
            previous_sha = entry.get('verified_content_tree_sha') or ''
            for sha in (previous_sha, current_content_tree):
                if sha not in tree_entries:
                    tree_entries[sha] = _review_tree_file_entries(cwd, sha, production)
            previous_entries, current_entries = tree_entries[previous_sha], tree_entries[current_content_tree]
        for path in production:
            in_scope = _path_covered_by_scopes(
                path, (*scopes, *(('.',) if all_files else ())), allow_dot_for_external=cwd is None,
            )
            if not in_scope:
                continue
            if content_matches or (tree_matches and has_receipt):
                covered.add(path)
            elif (all_files and previous_entries is not None and current_entries is not None
                  and previous_entries.get(path) == current_entries.get(path)
                  and may_use_unchanged_production()):
                covered.add(path)
            elif (not all_files and current_file_hashes is not None and path in hashes
                  and hashes[path] == current_file_hashes.get(path)
                  and may_use_unchanged_production()):
                covered.add(path)
    if history:
        if unknown_production and not full_certificate:
            return False
        return all(p in covered for p in production)
    if allow_receipt_fallback and not history and has_receipt and receipts:
        latest_prod_write_seq = _latest_prod_write_receipt_seq(receipts, roles, cwd=cwd)
        for seq, entry in _recent_independent_reviews(receipts, roles, latest_prod_write_seq):
            if seq <= latest_prod_write_seq or not _review_entry_is_clean(entry):
                continue
            meta = entry.get('meta') or {}
            if current_tree and any(meta.get(key) and meta[key] != current_tree
                                    for key in ('verified_tree_sha', 'tree_sha')):
                continue
            if (current_content_tree and meta.get('verified_content_tree_sha')
                    and meta['verified_content_tree_sha'] != current_content_tree):
                continue
            scopes = _normalize_review_rel_paths(meta.get('scope_paths'), cwd=cwd, keep_full_scope=True)
            if _scope_covers_all_files(scopes):
                full_certificate = True
                covered.update(p for p in production if _path_covered_by_scopes(
                    p, ('.',), allow_dot_for_external=cwd is None))
            else:
                covered.update(p for p in production if _path_covered_by_scopes(
                    p, scopes, allow_dot_for_external=cwd is None))
        if unknown_production and not full_certificate:
            return False
        return all(p in covered for p in production)
    return False


_REVIEW_WAIVER_CONTEXT_RE = re.compile(r'审查|复审|评审|终审|补审|门禁|review', re.I)
_REVIEW_WAIVER_SUBJECT = r'(?:独立)?(?:代码)?(?:审查|复审|评审|终审|补审|门禁|review)'
_REVIEW_WAIVER_YES_RE = re.compile(
    r'(?:无需|不需要|不用|不必|免于)[^，,。；;\n]{0,6}(?:再)?(?:做|走|等|跑|进行|补)?' + _REVIEW_WAIVER_SUBJECT
    + r'|不补审'
    + r'|(?:豁免|跳过|免除)[^，,。；;\n]{0,6}' + _REVIEW_WAIVER_SUBJECT
    + r'|' + _REVIEW_WAIVER_SUBJECT + r'[^，,。；;\n]{0,6}(?:豁免|免审|跳过)', re.I)
_REVIEW_WAIVER_NO_RE = re.compile(
    r'(?:不(?:同意|允许|接受|要|予|能|可|准|得|行)|别|禁止|严禁)[^，,。；;\n]{0,6}'
    r'(?:豁免|免审|跳过|直接.{0,8}(?:交付|结单|合回|部署))'
    r'|不(?:豁免|免审|跳过|直接.{0,8}(?:交付|结单|合回|部署))'
    r'|^不(?:同意|允许|接受|要|行|可以)?[。.!！]?$|拒绝|暂缓'
    r'|(?<!不)(?<!不用)(?<!无需)(?<!不必)(?<!免于)(?<!免)补审'
    r'|(?:重新|继续|先|等|等待).{0,8}(?:审查|复审|评审|门禁)'
    r'|(?<!不)需要.{0,6}(?:审查|复审|评审)|必须.{0,6}(?:审查|复审|评审)', re.I)
_REVIEW_WAIVER_MENTION_RE = re.compile(
    r'[?？]|是否|能否|可否|怎么|如何|为什么|为何|没用|无效|不生效|不管用'
    r'|豁免.{0,6}(?:弹窗|卡片|按钮|逻辑|机制|问题)', re.I)
_REVIEW_WAIVER_CARD_YES_RE = re.compile(
    r'^(?:同意|确认|是|可以|豁免|免审)[。.!！]?$'
    r'|(?:同意|确认|允许|接受).{0,6}(?:豁免|免审|跳过)'
    r'|^(?:豁免|免审|跳过)(?:[，,。；;]|$)'
    r'|直接.{0,8}(?:交付|结单|合回|部署)', re.I)


def _user_waived_review_gate(user_confirmations, *, turn_user_text='', min_seq=0):
    waived = False
    candidates = [(min_seq, {'text': turn_user_text})] if turn_user_text else []
    candidates.extend(sorted(((int(e.get('seq') or 0), e) for e in user_confirmations or ()),
                             key=lambda x: x[0]))
    for seq, entry in candidates:
        if seq < min_seq:
            continue
        pairs = entry.get('qa_pairs') or []
        decisions = [(str(p.get('question') or ''), str(p.get('answer') or ''))
                     for p in pairs if isinstance(p, dict)] or [('', str(entry.get('text') or ''))]
        for question, answer in decisions:
            if not _REVIEW_WAIVER_CONTEXT_RE.search(question + answer):
                continue
            if _REVIEW_WAIVER_NO_RE.search(answer.strip()):
                waived = False
                continue
            # Only an explicit decision can waive a gate, never a complaint about the waiver UI.
            if _REVIEW_WAIVER_MENTION_RE.search(answer):
                continue
            if _REVIEW_WAIVER_YES_RE.search(answer):
                waived = True
            elif (question and _REVIEW_WAIVER_YES_RE.search(question)
                  and _REVIEW_WAIVER_CARD_YES_RE.search(answer.strip())):
                waived = True
    return waived


def _dismiss_waived_async_review(root_sid, turn_start_seq):
    state = (teams.get_team_session(root_sid) or {}).get('state') or {}
    review = state.get('async_review_state') or {}
    if review and review.get('turn_seq') not in (None, 0, turn_start_seq):
        return
    _cancel_async_code_review(root_sid, reason='user_review_waiver')
    for entry in teams.list_ledger_entries(root_sid, after_seq=turn_start_seq):
        meta = entry.get('meta') or {}
        if meta.get('kind') == 'async_review_alert' and meta.get('alert_id'):
            teams.resolve_async_review_alert(root_sid, meta['alert_id'], status='dismissed')
    dismissed = {**review, 'status': 'dismissed', 'turn_seq': turn_start_seq, 'resolved_by': 'user'}
    teams.update_team_state(root_sid, async_review_state=dismissed)
    runtime_bridge.sync_async_review_result(root_sid, dismissed)


def _record_deterministic_gate_rejection(board, root_sid, result, reason, round_number):
    audit = {'gate_verdict': 'REJECT', 'gate_tier': 'deterministic', 'round': round_number,
             'summary': reason, 'hard_issues': [{'reason': reason, 'action_required': 'needs_execution'}],
             'attempt_count': 0, 'duration_ms': 0}
    result['reply_meta']['deterministic_final_gate'] = audit
    teams.append_ledger_entry(root_sid, 'gate', '交付核对退回补充', meta=audit)
    teams.update_team_state(root_sid, final_gate_state={'status': 'reject', **audit})
    board.bump_event_seq()
    return audit


def _audit_closing_reply(
    board, root_sid, team_cfg, role, result, gate_cfg, cwd, *, user_goal, turn_user_text,
    turn_start_seq, initial_workspace, round_number, stop_event, turn_start_head=None, deterministic_only=False, review_history=None, skip_deterministic=False,
):
    from tatai.web.handlers.worktree import bound_worktree, is_authorized_deploy_continue_handoff

    user_goal = goal_anchor.clean_goal_text(user_goal)
    turn_user_text = goal_anchor.clean_goal_text(turn_user_text)
    start_seq = _safe_nonneg_int(turn_start_seq)
    ledger = teams.list_ledger_entries(root_sid, after_seq=max(0, start_seq - 1))
    start_entry = next((entry for entry in ledger if entry['seq'] == start_seq), {})
    start_meta = start_entry.get('meta') or {}
    trigger = start_meta.get('trigger') if start_entry.get('entry_kind') == 'system_trigger' else {}
    trigger = trigger if isinstance(trigger, dict) else {}
    post_deploy_closeout = (
        trigger.get('kind') == 'post_deploy_continue'
        or start_meta.get('internal_worktree_task') == 'post_deploy_continue'
    )
    entries = [entry for entry in ledger if entry['seq'] > start_seq]
    cutoff = max((entry['seq'] for entry in entries if _is_gate_receipt_boundary(entry)), default=0)
    roles = {member['id']: member for member in teams.active_roles(team_cfg)}

    closing_files = _step_changed_files(result, cwd=cwd)
    current_replies = [entry for entry in entries if entry['entry_kind'] == 'role_reply']
    attributed_changed_files = list(dict.fromkeys([
        *(path for path in closing_files if not team_policy.is_ephemeral_temp_path(path)),
        *(path for entry in current_replies for path in _step_changed_files(entry['meta'], cwd=cwd)
          if not team_policy.is_ephemeral_temp_path(path)),
    ]))
    current_head = _git_head_sha(cwd)
    turn_committed = bool(
        result.get('commit_deltas') or (turn_start_head and current_head and current_head != turn_start_head)
        or any(entry['meta'].get('commit_deltas') for entry in current_replies)
    )

    draft = result['clean_reply']
    checkout = bound_worktree(board, root_sid)
    worktree_deferred = bool(
        checkout and checkout['managed_by_tower'] and cwd
        and Path(cwd).resolve().is_relative_to(Path(checkout['worktree_path']).resolve())
        and checkout['worktree_path'] != checkout['repo_root']
    )
    deploy_handoff = worktree_deferred and is_authorized_deploy_continue_handoff(
        board, root_sid, draft, checkout=checkout, cwd=cwd,
    )
    if deploy_handoff:
        result['_gate_pre_deploy_snapshot'] = _capture_verified_repo_snapshot(cwd)

    team_state = (teams.get_team_session(root_sid) or {}).get('state') or {}
    prior_snapshot = team_state.get('last_verified_snapshot')
    prior_tree_verified = bool(prior_snapshot and _repo_matches_verified_snapshot(cwd, prior_snapshot))
    code_changed = bool(attributed_changed_files or turn_committed)
    if (code_changed or post_deploy_closeout) and current_head:
        current_tree = _goal_tree_fingerprint(cwd, current_head)
        goal_ledger.mark_passed_items_stale(root_sid, current_tree)
    else:
        current_tree = ''

    stripped_turn_text = turn_user_text
    if not team_state.get('turn_internal_input'):
        _, stripped_turn_text = teams.parse_user_mention(turn_user_text, list(roles.values()))
    pure_query = teams.is_acceptance_query(stripped_turn_text)
    discussion_or_planning = pure_query or teams.is_planning_or_discussion_prompt(stripped_turn_text)
    effective_goal = goal_anchor.resolve_effective_turn_goal(stripped_turn_text, user_goal)

    def is_execution_receipt(entry):
        if entry['entry_kind'] != 'role_reply' or not entry['role_id']:
            return False
        meta = entry['meta']
        if meta.get('delegated_to') or meta.get('imported_baseline') or meta.get('is_mid_turn_reply'):
            return False
        if _step_changed_files(meta, cwd=cwd) or meta.get('commit_deltas') or meta.get('worker_error'):
            return True
        if meta.get('is_coordinator') is not None:
            return not meta['is_coordinator'] or meta.get('step_status') in {'failed', 'blocked'}
        return (
            entry['role_id'] != role['id'] or bool(meta.get('slot_id'))
            or bool(teams.normalize_action_mode(meta.get('action_mode')))
        )

    history, history_phase = [], 'prior_turn'
    if start_seq and not cutoff and (not post_deploy_closeout or not code_changed):
        history = _gate_history(
            root_sid, start_seq, list(roles.values()), ignore_deploy_handoff_pass=post_deploy_closeout,
        )
        if post_deploy_closeout:
            pre_deploy_snapshot = next((
                entry['meta'].get('_gate_pre_deploy_snapshot') for entry in reversed(history)
                if entry['entry_kind'] == 'role_reply' and '_gate_pre_deploy_snapshot' in entry['meta']
            ), None)
            if not pre_deploy_snapshot or not _repo_matches_verified_snapshot(cwd, pre_deploy_snapshot):
                history = []
            history_phase = 'pre_deploy_same_tree'

    receipt_entries = [entry for entry in current_replies if entry['seq'] > cutoff and is_execution_receipt(entry)]
    receipts = [
        *(_gate_receipt(entry, roles.get(entry['role_id']), phase=history_phase, cwd=cwd)
          for entry in history if is_execution_receipt(entry)),
        *(_gate_receipt(entry, roles.get(entry['role_id']), cwd=cwd) for entry in receipt_entries),
    ]
    latest_write_seq = max((
        row['seq'] for row in receipts if row['meta'].get('commit_deltas')
        or (row['changed_files'] and not team_policy.is_pure_doc_changes(row['changed_files']))
    ), default=0)
    has_attributed_commit = any(
        row['seq'] > start_seq and row['meta'].get('commit_deltas') for row in receipts
    )
    if ((closing_files and not team_policy.is_pure_doc_changes(closing_files))
            or result.get('commit_deltas') or (turn_committed and not has_attributed_commit)):
        # The draft's own edits have no persisted receipt yet.
        latest_write_seq = max((entry['seq'] for entry in ledger), default=start_seq) + 1
    signals = final_gate_evidence.extract_receipt_signals(receipts, latest_write_seq=latest_write_seq, roles=roles, cwd=cwd)
    unresolved_failure_seqs = signals.get('unresolved_failure_seqs', ())
    mid_turn_inputs = [
        goal_anchor.clean_goal_text(entry['text']) for entry in entries
        if entry['entry_kind'] == 'user' and entry['meta'].get('mid_turn')
    ]
    has_task_imperative = any(
        not teams.is_acceptance_query(text)
        and (teams.has_execution_mandate(text) or teams._has_imperative_execution_clause(text))
        for text in (effective_goal, *mid_turn_inputs)
    )
    executed_roles = [
        entry['role_id'] for entry in current_replies if is_execution_receipt(entry)
        and (entry['meta'].get('action_mode') in {'code', 'ops'}
             or (
                 entry['meta'].get('action_mode') not in {'research', 'plan', 'review'}
                 and (entry['meta'].get('permission_mode') or roles.get(entry['role_id'], {}).get('permission_mode'))
                 in {'write', 'standard'}
             ))
    ]
    turn_ctx = {
        'empty_closing_draft': not bool((draft or '').strip()),
        'turn_read_only': team_state.get('turn_read_only'),
        'worktree_deploy_continue_verified': deploy_handoff,
        'post_deploy_closeout': post_deploy_closeout,
        'turn_user_prompt': stripped_turn_text,
        'user_goal': effective_goal,
        'has_task_imperative': has_task_imperative,
        'explicit_closing_request': bool(
            not discussion_or_planning and _CLOSING_REQUEST_RE.search(stripped_turn_text)
        ),
        'has_pending_plan': bool(team_state.get('continuing_pending_plan')),
        'has_delivery_activity': bool(executed_roles or code_changed),
        'executed_roles': executed_roles,
        'changed_files': attributed_changed_files,
        'workspace_changed': bool(attributed_changed_files),
        'turn_committed': turn_committed,
        'pure_query': pure_query,
        'discussion_or_planning': discussion_or_planning,
        'read_only_investigation_only': bool(receipt_entries and not executed_roles and not code_changed),
        'has_failure_signal': signals['has_failure_signal'],
        'unresolved_failure_seqs': unresolved_failure_seqs,
        'current_tree_failure_seqs': signals['current_tree_failure_seqs'],
        'unresolved_waiting_seqs': signals['unresolved_waiting_seqs'],
        'has_current_ok_step': signals['has_current_ok_step'],
        'has_passing_verification': signals['has_passing_verification'],
        'has_independent_review': signals.get('has_independent_review_pass', False),
        'prior_tree_verified': prior_tree_verified,
    }
    user_confirmations = []
    for entry in (*history, *entries):
        meta = entry['meta']
        if entry['entry_kind'] == 'user_confirmation' or (entry['entry_kind'] == 'user' and meta.get('mid_turn')):
            user_confirmations.append({
                'seq': entry['seq'],
                'role': entry['role_id'] or '',
                'source': meta.get('source') or 'board',
                'qa_pairs': meta.get('qa_pairs') or [],
                'text': goal_anchor.clean_goal_text(entry['text']),
            })

    merged_review_history = {**(team_state.get('recent_review_history') or {}), **(review_history or {})}
    normalized_receipts = [dict(e, meta={**(e.get('meta') or {}),
        **{key: _normalize_attributed_file_paths(
               teams.normalize_delegate_scope((e.get('meta') or {}).get(key)) if key == 'scope_paths'
               else (e.get('meta') or {}).get(key) or (), cwd)
           for key in ('changed_files', 'scoped_changed_files', 'external_changed_files', 'scope_paths')
           if key in (e.get('meta') or {})}})
        for e in (*[e for e in history if is_execution_receipt(e)], *receipt_entries)]
    latest_prod_write_seq = _latest_prod_write_receipt_seq(normalized_receipts, roles, cwd=cwd)
    closing_has_prod_write = bool(
        any(not _is_low_risk_asset_path(p) for p in _normalize_attributed_file_paths(closing_files, cwd))
        or (result.get('commit_deltas') and not closing_files))
    if closing_has_prod_write:
        latest_prod_write_seq = max((entry['seq'] for entry in ledger), default=start_seq) + 1
    review_waived = _user_waived_review_gate(
        user_confirmations, turn_user_text=turn_user_text if start_seq >= latest_prod_write_seq else '',
        min_seq=latest_prod_write_seq)
    result['reply_meta']['review_gate_waived_by_user'] = review_waived
    deterministic_issue = _closing_deterministic_issue(
        draft, review_history=merged_review_history, review_waived=review_waived,
        worktree_deploy_deferred=worktree_deferred, post_deploy_closeout=post_deploy_closeout,
        has_code_changes=code_changed,
    ) if not skip_deterministic else None
    if deterministic_issue:
        return _record_deterministic_gate_rejection(board, root_sid, result, deterministic_issue, round_number)
    if review_waived:
        _dismiss_waived_async_review(root_sid, start_seq)
        result['reply_meta']['final_gate_skip_reason'] = 'user_review_waiver'
        return None
    if deterministic_only or gate_cfg.get('enabled') is False:
        return None
    gate_mode, tier_reason = final_gate.explain_gate_mode(team_cfg, turn_ctx)
    reply_meta = result['reply_meta']
    if gate_mode == 'skip':
        reply_meta['final_gate_skip_reason'] = tier_reason
        return None

    coordinator_host = reply_meta.get('aiden_gemini_origin_host') or reply_meta.get('host')
    gate_degraded_channels, gate_degraded_models = _get_session_aiden_degradation(root_sid)
    target = final_gate.resolve_gate_target(team_cfg, cwd, coordinator_host=coordinator_host, **{
        key: value for key, value in {
            'gate_mode': 'light',
            'session_aiden_degraded': 'aiden_codex' in gate_degraded_channels,
            'exclude_aiden_models': gate_degraded_models,
        }.items() if _accepts_kwarg(final_gate.resolve_gate_target, key)
    })
    if target.get('aiden_unavailable_reason') or (
        target.get('aiden_fallback_from') and target.get('aiden_route_tier') == 'official'
    ):
        _mark_session_aiden_degraded(root_sid, channel='aiden_codex', model=target.get('aiden_fallback_from'))
    elif target.get('aiden_fallback_from') and target.get('aiden_route_tier') == 'aiden_fallback':
        _mark_session_aiden_degraded(root_sid, model=target.get('aiden_fallback_from'))
    rejection_limit = min(1, gate_cfg['max_rejections'])
    audit_meta = {
        'round': round_number, 'max_rejections': rejection_limit,
        'model': target['model'], 'effort': target['effort'], 'host': target['host'],
        'gate_tier': 'light', 'tier_reason': tier_reason,
        'same_family_fallback': target.get('same_family_fallback', False),
        **{key: target[key] for key in (
            'model_provider', 'aiden_route_tier', 'aiden_fallback_from', 'aiden_unavailable_reason',
        ) if target.get(key)},
    }
    teams.update_team_state(
        root_sid, active_role_id='__final_gate__', active_role_name='自动复核', active_role_host=target['host'],
        active_harness=target.get('harness') or 'cli', active_worker_sid=None, active_roles=[], active_role_can_delegate=False,
        phase_label='任务交付核对中', active_task_brief='正在对照用户要求、回复和执行记录…',
        final_gate_state={'status': 'running', **audit_meta},
    )
    board.bump_event_seq()

    audit_ledger = goal_ledger.get_session_ledger(root_sid)
    constraints = [
        item for item in audit_ledger['items']
        if item['kind'] == 'constraint' and item['status'] == 'active'
    ]
    prior_tree = {key: prior_snapshot.get(key) for key in (
        'head_sha', 'tree_sha', 'passed_gate_seq', 'accepted_by_user',
    )} if prior_tree_verified else None
    worktree_context = {'branch': checkout.get('branch_name')} if worktree_deferred else {}
    if post_deploy_closeout:
        worktree_context['deployment'] = {
            key: trigger[key] for key in ('batch_seq', 'batch_state', 'post_deploy_commit', 'receipt') if key in trigger
        }
    external_files = [
        path for path in attributed_changed_files if _external_path(cwd, path.removesuffix(_DELETION_SUFFIX))
    ]
    local_files = [path for path in attributed_changed_files if path not in external_files]
    workspace = _snapshot_workspace_files(cwd) if local_files else {}
    evaluate = final_gate.evaluate
    gate_diagnostics = {}
    gate_options = {
        key: value for key, value in {
            'gate_tier': 'light',
            'coordinator_host': coordinator_host,
            'diagnostics': gate_diagnostics,
            'goal_constraints': constraints,
            'current_tree_sha': current_tree,
            'latest_write_seq': latest_write_seq,
            'roles': roles,
            'turn_committed': turn_committed,
            'changed_files': attributed_changed_files,
            'deploy_settled': post_deploy_closeout,
            'deploy_receipt': trigger.get('receipt') if post_deploy_closeout else None,
            'worktree_deploy_deferred': worktree_deferred,
            'worktree_context': worktree_context or None,
            'prior_verified_tree_snapshot': prior_tree,
            'team_cfg': team_cfg,
            'allow_fallback': not teams.is_company_only_team(team_cfg),
        }.items() if _accepts_kwarg(evaluate, key)
    }
    audit = evaluate(
        target, cwd, user_goal=goal_anchor.strip_continue_goal_prefix(user_goal), items=[], receipts=receipts,
        workspace_status=[
            *([f'本轮提交 · HEAD {current_head}'] if turn_committed and current_head else []),
            *_format_workspace_status(initial_workspace, workspace, allowed_paths=local_files),
            *(f'本轮变更 {path}' for path in local_files
              if not path.endswith(_DELETION_SUFFIX) and path not in workspace),
            *(f'跨仓变更 {path}' for path in external_files),
        ],
        draft=draft,
        turn_user_prompt=goal_anchor.format_gate_turn_request(stripped_turn_text, user_goal),
        user_confirmations=user_confirmations, stop_event=stop_event,
        **gate_options,
    )
    if stop_event is not None and stop_event.is_set():
        raise InterruptedError('协同任务已停止')
    if audit_ledger['pending_messages']:
        goal_ledger.schedule_distill(root_sid, team_cfg=team_cfg, cwd=cwd, debounce=0.0)
    audit_meta.update({
        key: gate_diagnostics[key] for key in (
            'duration_ms', 'prompt_chars', 'guidance_chars', 'ledger_chars', 'active_rule_packs',
            'attempt_count', 'fallback_used', 'fallback_target', 'timed_out', 'error_detail_tail',
        ) if key in gate_diagnostics
    })
    if gate_diagnostics.get('model'):
        audit_meta['model'] = gate_diagnostics['model']
    for key in ('model_provider', 'aiden_route_tier', 'aiden_fallback_from', 'aiden_unavailable_reason'):
        if key in gate_diagnostics:
            if gate_diagnostics[key] is not None:
                audit_meta[key] = gate_diagnostics[key]
            else:
                audit_meta.pop(key, None)
    if gate_diagnostics.get('aiden_fallback_from'):
        _mark_session_aiden_degraded(
            root_sid,
            channel='aiden_codex' if gate_diagnostics.get('aiden_route_tier') == 'official' else None,
            model=gate_diagnostics.get('aiden_fallback_from'),
        )
    elif (
        audit_meta.get('model_provider') == app_server_bridge.AIDEN_GW_PROVIDER
        and not gate_diagnostics.get('timed_out')
        and isinstance(audit, dict)
        and audit.get('verdict') in {'PASS', 'REJECT'}
    ):
        app_server_bridge.record_aiden_recovery(
            channel='aiden_codex', model=audit_meta.get('model'), reason='success',
        )
    audit_meta['eval_snapshot'] = {
        'draft_excerpt': final_gate._clip_head_tail(draft, 1200),
        'receipt_count': len(receipts),
        'changed_file_count': len(attributed_changed_files),
        'worktree_deploy_deferred': worktree_deferred,
        'unresolved_failure_seqs': list(unresolved_failure_seqs),
    }
    verdict = audit['verdict']
    if verdict == 'REJECT' and round_number > rejection_limit:
        verdict = 'FUSE_WARNING'
    compact_goal = ' '.join(goal_anchor.clean_goal_text(effective_goal).split())
    audit_meta['target_goal_snippet'] = compact_goal if len(compact_goal) <= 120 else compact_goal[:119] + '…'
    audit_meta['gate_verdict'] = verdict
    audit_meta.update({
        key: audit[key]
        for key in ('summary', 'hard_issues', 'advisory_notes', 'advisory_only', 'error', 'channel_error')
        if key in audit
    })
    if verdict == 'REJECT':
        audit_meta['next_step_hint'] = '已退回补充处理，完成后将再核对一次。'
    elif verdict == 'FUSE_WARNING':
        audit_meta['next_step_hint'] = '当前回复已展示，复核发现仍有事项需要核对。'
    title = {
        'PASS': '自动复核通过',
        'REJECT': '自动复核退回补充',
        'FUSE_WARNING': '自动复核有提醒',
        'ERROR': '自动复核暂不可用',
    }[verdict]
    gate_seq = teams.append_ledger_entry(root_sid, 'gate', title, meta=audit_meta)
    state_updates = {
        'active_role_id': None,
        'active_role_name': None,
        'active_role_host': None,
        'active_roles': [],
        'active_task_brief': None,
        'active_harness': None,
        'phase_label': None,
        'final_gate_state': {'status': verdict.lower(), **audit_meta},
    }
    if verdict == 'PASS':
        state_updates['recent_review_history'] = {}
        if signals['has_passing_verification'] and not signals['has_failure_signal'] and not audit.get('advisory_notes'):
            snapshot = _capture_verified_repo_snapshot(cwd)
            if snapshot is not None and current_tree and _verified_snapshot_fingerprint(snapshot) == current_tree:
                state_updates['last_verified_snapshot'] = {
                    **snapshot,
                    'passed_gate_seq': gate_seq,
                    'passed_summary': str(audit_meta.get('summary') or '')[:400],
                }
    teams.update_team_state(root_sid, **state_updates)
    board.bump_event_seq()
    return audit_meta


def _gate_receipt(entry, role=None, *, phase='current_turn', cwd=None):
    meta = entry.get('meta') or {}
    receipt_meta = {key: meta[key] for key in (
        'action_mode', 'permission_mode', 'review_gate', 'worker_error', 'verdict', 'step_status',
        'slice_label', 'scope_paths', 'commit_deltas', 'tree_sha', 'verified_tree_sha', 'code_version',
    ) if key in meta}
    for key in ('permission_mode', 'review_gate'):
        if key not in receipt_meta and key in (role or {}):
            receipt_meta[key] = role[key]
    if cwd is not None and 'scope_paths' in receipt_meta:
        receipt_meta['scope_paths'] = _normalize_review_rel_paths(
            receipt_meta['scope_paths'], cwd=cwd, keep_full_scope=True,
        )
    receipt = {
        'role': entry['role_id'],
        'seq': entry['seq'],
        'reply': entry['text'],
        'changed_files': _step_changed_files(meta, cwd=cwd),
        'phase': phase,
        'meta': receipt_meta,
    }
    for out_key, candidates in (
        ('host', ('to_host', 'host')),
        ('model', ('effective_model', 'model')),
        ('effort', ('effective_effort', 'effort')),
        ('effective_level', ('effective_level',)),
        ('action_mode', ('action_mode',)),
        ('harness', ('harness',)),
    ):
        for cand in candidates:
            raw_val = meta.get(cand)
            if isinstance(raw_val, str) and raw_val.strip():
                receipt[out_key] = raw_val.strip()
                break
    return receipt


def _entry_coordinator_missing_review_bounce(
    root_sid,
    team_cfg,
    current_role,
    *,
    entry_id,
    coord_id,
    turn_start_seq,
    write_role_ids,
    last_bounced_review_seq=None,
    last_bounced_write_seq=None,
    allow_escalation=True,
):
    """Enforce an independent read-only review before an entry coordinator closes out delegated code edits."""
    if not current_role or current_role.get('id') != entry_id or entry_id == coord_id:
        return None
    roles = {r['id']: r for r in teams.active_roles(team_cfg)}
    entries = teams.list_ledger_entries(root_sid, after_seq=turn_start_seq)
    receipt_entries = []
    delegated_write_seq = 0
    latest_review_seq = 0
    delegated_changed_files = []
    last_user_confirm_seq = 0
    for entry in entries:
        kind = entry.get('entry_kind')
        if kind == 'user_confirmation':
            last_user_confirm_seq = max(last_user_confirm_seq, int(entry.get('seq') or 0))
            continue
        if kind != 'role_reply':
            continue
        rid = entry.get('role_id') or ''
        meta = entry.get('meta') or {}
        if meta.get('delegated_to'):
            continue
        is_coord_flag = meta.get('is_coordinator')
        if is_coord_flag is True:
            continue
        if is_coord_flag is None:
            is_sub = bool(meta.get('slot_id') or teams.normalize_action_mode(meta.get('action_mode')))
            if rid == current_role['id'] and not is_sub:
                continue
        receipt_entries.append(entry)
        _, _, perm, action_mode, is_reviewer = _receipt_role_flags(entry, roles)
        seq = int(entry.get('seq') or 0)
        if is_reviewer and perm == 'read_only':
            latest_review_seq = max(latest_review_seq, seq)
        step_files = _step_changed_files(meta)
        if (
            rid != current_role['id']
            and not (is_reviewer and perm == 'read_only')
            and (perm == 'write' or action_mode == 'code' or step_files)
            and step_files
        ):
            non_doc_files = [f for f in step_files if not final_gate._is_pure_doc_changes([f])]
            if non_doc_files:
                if seq >= delegated_write_seq:
                    delegated_write_seq = seq
                for f in non_doc_files:
                    if f not in delegated_changed_files:
                        delegated_changed_files.append(f)

    if delegated_write_seq <= 0 or not delegated_changed_files:
        return None
    if (
        last_bounced_review_seq is not None and latest_review_seq <= last_bounced_review_seq
        and (last_bounced_write_seq is None or delegated_write_seq <= last_bounced_write_seq)
    ):
        return None
    if last_user_confirm_seq > delegated_write_seq:
        return None
    if _receipts_have_clean_independent_review(receipt_entries, roles):
        return None
    if (
        team_policy.is_pure_low_risk_asset_changes(delegated_changed_files, allow_svg_and_readme=False)
        and not _receipts_have_unresolved_failure_signal(receipt_entries, roles)
        and _receipts_have_passing_verification(
            receipt_entries,
            changed_files=delegated_changed_files,
            changed_file_count=len(delegated_changed_files),
            after_seq=delegated_write_seq,
        )
    ):
        return None

    writers = set(write_role_ids or ())
    scope_files = [f for f in delegated_changed_files if not f.endswith(' (已删除/还原)')][:10]
    scope_attr = f' scope="{",".join(scope_files)}"' if scope_files else ''
    if current_role['id'] not in writers:
        delegate_tag = (
            f'<tower-delegate to="{current_role["mention"]}" mode="review"{scope_attr}>'
            '独立只读审查本轮改动及直接关联测试，核验边界一致性与回归风险</tower-delegate>'
        )
        reviewer_hint = f'@{current_role["mention"]}（系统会自动启动独立的只读审查分身，不会与主控冲突）'
    else:
        alt_reviewer = next(
            (
                r for r in teams.delegatable_roles(team_cfg)
                if r['id'] not in writers and r['id'] != coord_id and r.get('enabled', True)
                and r['id'] in {'reviewer', 'code-reviewer', '1-2', '2-1'}
            ),
            None,
        )
        if alt_reviewer is not None:
            delegate_tag = (
                f'<tower-delegate to="{alt_reviewer["mention"]}" mode="review"{scope_attr}>'
                '独立只读审查本轮改动及直接关联测试</tower-delegate>'
            )
            reviewer_hint = f'@{alt_reviewer["mention"]}'
        else:
            coord_role = roles.get(coord_id)
            if coord_role is None or not allow_escalation:
                return None
            delegate_tag = (
                f'<tower-delegate to="{coord_role["mention"]}" escalate="true">'
                '本轮已发生跨角色改动且缺少未写码的独立审查角色，请接管独立审查并收口</tower-delegate>'
            )
            reviewer_hint = f'升级 @{coord_role["mention"]}'

    files_preview = ', '.join(delegated_changed_files[:8])
    if len(delegated_changed_files) > 8:
        files_preview += f' 等共 {len(delegated_changed_files)} 个文件'
    instruction = (
        f'结单前审查拦截：本轮已委派子角色修改代码（{files_preview}），'
        '但最新写码后尚无独立的只读代码审查回执。'
        '作为主控，你的口头复核不会作为独立审查回执进入终验门禁，请先派出独立只读审查'
        f'（{reviewer_hint}），待审查返回 PASS 后再结单收口。\n'
        f'推荐直接输出：\n{delegate_tag}'
    )
    return {
        'latest_write_seq': delegated_write_seq,
        'latest_review_seq': latest_review_seq,
        'changed_files': delegated_changed_files,
        'delegate_tag': delegate_tag,
        'instruction': instruction,
    }


def _coordinator_missing_verification_bounce(
    root_sid,
    team_cfg,
    current_role,
    *,
    turn_start_seq,
    last_bounced_verify_write_seq=None,
):
    """Bounce coordinator before final_gate when non-doc code edits lack post-write verification or baseline attribution."""
    if not current_role:
        return None
    roles = {r['id']: r for r in teams.active_roles(team_cfg)}
    entries = teams.list_ledger_entries(root_sid, after_seq=turn_start_seq)
    receipt_entries = []
    latest_write_seq = 0
    write_reply_count = 0
    earliest_verify_seq = 0
    non_doc_files = []
    last_user_confirm_seq = 0
    for idx, entry in enumerate(entries, start=1):
        seq = _receipt_seq(entry, idx)
        kind = entry.get('entry_kind')
        if kind == 'user_confirmation':
            last_user_confirm_seq = max(last_user_confirm_seq, seq)
            continue
        if kind != 'role_reply':
            continue
        rid = entry.get('role_id') or ''
        meta = entry.get('meta') or {}
        if meta.get('delegated_to'):
            continue
        is_coord_flag = meta.get('is_coordinator')
        if is_coord_flag is True:
            continue
        if is_coord_flag is None:
            is_sub = bool(meta.get('slot_id') or teams.normalize_action_mode(meta.get('action_mode')))
            if rid == current_role['id'] and not is_sub:
                continue
        receipt_entries.append(entry)
        _, _, perm, action_mode, is_reviewer = _receipt_role_flags(entry, roles)
        step_files = _step_changed_files(meta)
        if action_mode == 'ops' or _PASSING_VERIFICATION_RE.search(str(entry.get('text') or '')):
            if earliest_verify_seq == 0:
                earliest_verify_seq = seq
        if not (is_reviewer and perm == 'read_only') and (
            perm == 'write' or action_mode == 'code' or step_files
        ):
            step_non_doc = [f for f in step_files if not final_gate._is_pure_doc_changes([f])]
            if step_non_doc:
                write_reply_count += 1
                latest_write_seq = max(latest_write_seq, seq)
                for f in step_non_doc:
                    if f not in non_doc_files:
                        non_doc_files.append(f)

    if latest_write_seq <= 0 or not non_doc_files:
        return None
    if last_user_confirm_seq > latest_write_seq:
        return None
    if last_bounced_verify_write_seq == latest_write_seq:
        return None

    has_unresolved_failure = _receipts_have_unresolved_failure_signal(receipt_entries, roles)
    if not has_unresolved_failure:
        has_stale_verify = (earliest_verify_seq > 0 and earliest_verify_seq < latest_write_seq) or write_reply_count >= 2
        substantial_delivery = len(non_doc_files) >= 3
        if not (has_stale_verify or substantial_delivery):
            return None
        if _receipts_have_passing_verification(
            receipt_entries,
            changed_files=non_doc_files,
            changed_file_count=len(non_doc_files),
            after_seq=latest_write_seq,
        ):
            return None
        reason = 'missing_terminal_verification'
    else:
        has_baseline_attr = any(
            _receipt_seq(entry, idx) >= latest_write_seq
            and _BASELINE_ATTRIBUTION_RE.search(str(entry.get('text') or ''))
            for idx, entry in enumerate(receipt_entries, start=1)
        )
        if has_baseline_attr:
            return None
        reason = 'unresolved_failure_without_baseline'

    ops_role = next(
        (
            r for r in (roles.get(cid) for cid in ('1-2', 'ops', 'qa', 'operator'))
            if r is not None and not teams.is_manual_only_role(r)
            and r.get('enabled', True) and r['id'] != current_role['id']
        ),
        None,
    )
    files_preview = ', '.join(non_doc_files[:8])
    if len(non_doc_files) > 8:
        files_preview += f' 等共 {len(non_doc_files)} 个文件'

    if reason == 'missing_terminal_verification':
        if ops_role is not None:
            delegate_tag = (
                f'<tower-delegate to="{ops_role["mention"]}" mode="ops">'
                f'针对最新代码改动（{files_preview}）执行定向单测与回归验证，并回传原始命令与完整通过结果</tower-delegate>'
            )
            ops_hint = f'推荐先委派 @{ops_role["mention"]} 执行验证'
        else:
            delegate_tag = ''
            ops_hint = '请先派发专职角色执行定向单测/回归验证'
        instruction = (
            f'结单前终端验证拦截：本轮存在非文档代码改动（{files_preview}），'
            '但最新写码后尚无通过的单测/回归验证回执。'
            f'进入终验门禁前，{ops_hint}，确认拿到明确通过信号后再结单收口。'
            + (f'\n推荐直接输出：\n{delegate_tag}' if delegate_tag else '')
        )
    else:
        if ops_role is not None:
            delegate_tag = (
                f'<tower-delegate to="{ops_role["mention"]}" mode="ops">'
                f'核查最新改动（{files_preview}）后的失败信号：若属存量问题请执行旧版基线对照复现，否则定位根因供修复</tower-delegate>'
            )
        else:
            delegate_tag = ''
        instruction = (
            f'结单前基线归因拦截：本轮最新代码改动（{files_preview}）后仍存在未解决的失败/异常信号，'
            '且回执中缺少旧版基线对照（baseline A/B）归因确认。'
            '请先修复失败用例，或补跑旧版基线对照确认属于存量问题后再结单收口。'
            + (f'\n推荐直接输出：\n{delegate_tag}' if delegate_tag else '')
        )
    return {
        'reason': reason,
        'latest_write_seq': latest_write_seq,
        'changed_files': non_doc_files,
        'delegate_tag': delegate_tag,
        'instruction': instruction,
    }


def _coordinator_question_tool_name(role):
    return {'antigravity': 'ask_question', 'claude': 'AskUserQuestion'}.get(role.get('host'), 'request_user_input')


_WORKFLOW_REQUEST_EVENT = re.compile(
    r'^<larkai-workflow-request>([A-Za-z0-9_-]{8,200})</larkai-workflow-request>(?:\s|$)'
)
_WORKFLOW_RESULT_EVENT = re.compile(
    r"""\bworkflow_result\.py['"`]?[ \t]+['"`]?([A-Za-z0-9_-]{8,200})(?![A-Za-z0-9_-])"""
)
_WORKFLOW_SUBMISSION_RECEIPT = re.compile(
    r'(?:(?:材料|产物)\s*已(?:正式|成功)?提交'
    r'|已(?:通过[^。！？\n]{0,30}?)?(?:按流程|正式|成功)?提交[^。！？\n]{0,40}?(?:材料|产物))'
    r'[^。！？\n]{0,48}[。.!！,，、(（]?\s*'
    r'(?:本轮结束后系统将更新|(?:需求推进)?文档(?:正在|仍在|已)?更新)'
    r'|\brevision_id\s*=\s*\d+\s*正式提交后[^。！？\n]{0,48}本轮提交窗口已关闭'
)
_WORKFLOW_EXIT_CODE = r'(?:退出码|exit(?:ed\s+with)?\s+code)\s*[:：=]?\s*'
_WORKFLOW_SUBMISSION_SUCCESS = re.compile(
    r'提交成功|已(?:成功|正式|按流程)?提交|(?:材料|产物)已接收|'
    + _WORKFLOW_EXIT_CODE + r'0(?![A-Za-z0-9_.+-])',
    re.IGNORECASE,
)
_WORKFLOW_SUBMISSION_PENDING_OR_FAILED = re.compile(
    r'(?:未(?:能|完成)?|没有)(?:正式|成功|按流程)?(?:提交|更新|接收)'
    r'|(?:未见|未找到|缺少)提交(?:成功)?回执'
    r'|提交(?:失败|未成功|(?:状态)?待(?:核验|确认))|待确认是否提交'
    r'|(?:请|准备|计划|待|需要|仍需|等待|正在)(?:先|再)?(?:正式|重新)?(?:提交|执行|运行|核验)'
    r'|' + _WORKFLOW_EXIT_CODE + r'[+-]?0*[1-9][0-9]*',
    re.IGNORECASE,
)


def _workflow_result_already_submitted(turn_prompt, draft, entries):
    """Read current-dispatch submission receipts without querying the workflow service."""
    match = _WORKFLOW_REQUEST_EVENT.match(turn_prompt)
    if not match:
        return False
    # Continuation dispatches carry the attempt suffix. Submissions use the base event ID.
    event_id = re.sub(r'(?<=[A-Za-z0-9_-]{8})_resume_[0-9]+$', '', match[1])
    event_mention = re.compile(rf'(?<![A-Za-z0-9_-]){re.escape(event_id)}(?![A-Za-z0-9_-])')
    replies = [(draft, True)]
    replies.extend(
        (entry['text'], entry['meta'].get('is_coordinator') is True)
        for entry in entries
        if entry['entry_kind'] == 'role_reply' and not entry['meta'].get('delegated_to')
    )
    for reply, is_coordinator in replies:
        allow_closing_receipt = is_coordinator and set(_WORKFLOW_RESULT_EVENT.findall(reply)) <= {event_id}
        previous_line = ''
        for raw_line in reply.splitlines():
            line = raw_line.replace('**', '').replace('`', '')
            if _WORKFLOW_SUBMISSION_PENDING_OR_FAILED.search(line):
                previous_line = ''
                continue
            if allow_closing_receipt and _WORKFLOW_SUBMISSION_RECEIPT.search(previous_line + '\n' + line):
                return True
            if line.strip():
                previous_line = line
            if not event_mention.search(line):
                continue
            command_events = set(_WORKFLOW_RESULT_EVENT.findall(raw_line))
            if command_events <= {event_id} and (
                _WORKFLOW_SUBMISSION_SUCCESS.search(line) or (command_events and '已接收' in line)
            ):
                return True
    return False


def _gate_rework_instruction(audit, role, *, mid_turn_reply_published=False, is_architect=False):
    actions = {
        'needs_execution': '必须真实返修或补测并取得新回执',
        'needs_report_fix': '按照实际证据补齐报告的三栏披露',
        'needs_user_waiver': f'确需豁免时通过 {_coordinator_question_tool_name(role)} 解释原因并请用户明确裁决',
        'disclosed_blocker': '若属客观无法继续的外部卡点或未达标实验，请在回复中完整如实披露并交由用户决策',
    }
    opening = '终验门禁驳回单。刚才的草稿已暂扣，以下问题解决后才能再次申请结单。'
    if mid_turn_reply_published:
        opening = (
            '终验门禁驳回单。刚才针对运行中追问的阶段回复已展示给用户。'
            '请继续完成原定目标，解决以下问题后再申请结单。'
        )
    lines = [opening, audit.get('summary') or '']
    for index, issue in enumerate(audit.get('hard_issues') or [], 1):
        key = issue.get('item_key') or '覆盖或披露要求'
        action = actions.get(issue.get('action_required'), '核查原始回执后修复')
        lines.append(f"{index}. [{key}] {issue['reason']}。处理要求：{action}。")
    lines.append('可继续委派相关执行与验证角色。仅修改措辞无法替代真实执行，只有用户可豁免验收项。')
    if is_architect:
        lines.append(teams.architect_first_principles_nudge('gate_rework'))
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
    depends_on = teams.normalize_delegate_depends_on(raw.get('depends_on'))
    if depends_on:
        out['depends_on'] = depends_on
    session_mode = teams.normalize_session_mode(raw.get('session_mode'))
    if session_mode:
        out['session_mode'] = session_mode
    if raw.get('parallel') is False:
        out['parallel'] = False
    return out


def _normalize_routing_meta(raw):
    raw = raw if isinstance(raw, dict) else {}
    level = teams.normalize_role_level(raw.get('level'))
    action = teams.normalize_action_mode(raw.get('action_mode'))
    session_mode = teams.normalize_session_mode(raw.get('session_mode'))
    depends_on = teams.normalize_delegate_depends_on(raw.get('depends_on'))
    auto_shards = _safe_nonneg_int(raw.get('auto_review_shards'))
    esc_reason = ' '.join(str(raw.get('escalation_reason') or '').split())[:64].strip()
    effort_reason = ' '.join(str(raw.get('effort_reason') or '').split())[:80].strip()
    auto_chained_from = ' '.join(str(raw.get('auto_chained_from') or '').split())[:64].strip()
    return {
        **({'level': level} if level else {}),
        **({'action_mode': action} if action else {}),
        **({'session_mode': session_mode} if session_mode else {}),
        **({'depends_on': depends_on} if depends_on else {}),
        **({'escalate': True} if raw.get('escalate') is True else {}),
        **({'confirm_design': raw['confirm_design']} if isinstance(raw.get('confirm_design'), bool) else {}),
        **({'escalation_reason': esc_reason} if esc_reason else {}),
        **({'effort_reason': effort_reason} if effort_reason else {}),
        **({'auto_sharded_review': True} if raw.get('auto_sharded_review') is True else {}),
        **({'auto_review_shards': auto_shards} if auto_shards > 0 else {}),
        **({'auto_chained_from': auto_chained_from} if auto_chained_from else {}),
        **({'force_sync_review': True} if raw.get('force_sync_review') is True else {}),
    }


_MUTATING_OPS_RE = re.compile(
    r'(?:部署|发布|上线|安装|打包|构建|重启|启动服务|停服|下线|回滚|迁移|写入|修改|更新|删除|清理|'
    r'提交|推送|合入|合并|配置变更|改写|'
    r'\b(?:deploy|install|release|restart|build|commit|push|merge|write|modify|update|delete|remove|migrate|apply|patch|edit|seed)\b)',
    re.IGNORECASE,
)


_OPS_CLAUSE_SPLIT_RE = re.compile(r'[\n。；;，,（）()]')
_OPS_LEADING_PROHIBITION_RE = re.compile(
    r'^(?:(?:请|务必|严格|切记|并且|并|且)?'
    r'(?:严禁|禁止|不得|不可(?:执行)?|不要|勿|切勿|不能|无需|不必|不用|不触发|不执行|不进行|'
    r'不改|不写|不删|不做|不重启|不部署|不修改|无(?:任何)?写))'
    r'|^(?:(?:please\s+)?(?:do\s+not|don[\'’]?t|must\s+not|never|avoid|without|no)\b)',
    re.IGNORECASE,
)
_OPS_INLINE_PROHIBITION_TAIL_RE = re.compile(
    r'(?:严禁|禁止|不得|不要|勿|切勿|不触发|不执行|不修改|不改|不写|不删|不重启|不部署|'
    r'\b(?:do\s+not|don[\'’]?t|must\s+not|never|without\s+(?:modifying|editing|writing|restarting|deploying|changing))\b).*$',
    re.IGNORECASE,
)
_OPS_PASSIVE_OBJECT_RE = re.compile(
    r'(?:查看|核查|检查|读取|查询|排查|统计|确认|比对|对照|审计|观测|获取|拉取|列出)'
    r'[^\n。；;，,]{0,18}'
    r'(?:修改|更新|变更|部署|发布|重启|构建|提交|推送|合并|删除|写入)'
    r'(?:记录|日志|历史|状态|时间|版本|配置|开关|结果|情况|差异|列表|信息|脚本|问题|原因|报错|异常|流程|步骤|命令|输出)'
)
_OPS_READONLY_GIT_RE = re.compile(
    r'\bgit\s+(?:status|diff|log|show|rev-parse|ls-files|branch\s+-[a-z]*l)\b',
    re.IGNORECASE,
)


def _ops_brief_requests_mutation(brief: str) -> bool:
    """Return True only when an `ops` brief has an affirmative mutation directive outside prohibitions."""
    if not isinstance(brief, str) or not brief.strip():
        return False
    for raw_clause in _OPS_CLAUSE_SPLIT_RE.split(brief):
        clause = raw_clause.strip()
        if not clause or _OPS_LEADING_PROHIBITION_RE.match(clause):
            continue
        clause = _OPS_INLINE_PROHIBITION_TAIL_RE.sub('', clause).strip()
        if not clause:
            continue
        clause = _OPS_PASSIVE_OBJECT_RE.sub(' ', clause)
        clause = _OPS_READONLY_GIT_RE.sub(' ', clause)
        if _MUTATING_OPS_RE.search(clause):
            return True
    return False


_QA_OBSERVATION_ROLE_IDS = frozenset({'qa', 'browser-qa', 'device-qa'})
_QA_OBSERVATION_OPS_RE = re.compile(
    r'(?:真机|云真机|验机|测试机|设备|推送|通知栏|logcat|adb|hdc|截图|观测|观察|复现|强杀|杀掉|冷启|实机)',
    re.IGNORECASE,
)
_REPO_OR_PROD_MUTATION_RE = re.compile(
    r'(?:部署|发布|上线|覆盖安装|本机安装|修改源码|改代码|修改配置|重启服务|停服|下线|回滚|迁移|'
    r'git\s+(?:commit|push|merge|reset|checkout)|'
    r'\b(?:deploy|release|rollback|migrate|commit|push|merge)\b)',
    re.IGNORECASE,
)


def _is_mutating_delegation(routed_role, routing_meta, brief):
    """Return True when a delegation is expected to modify repo code or mutate production/service state."""
    role = routed_role if isinstance(routed_role, dict) else {}
    routing = routing_meta if isinstance(routing_meta, dict) else {}
    action = teams.normalize_action_mode(routing.get('action_mode') or role.get('action_mode'))
    perm = str(role.get('permission_mode') or '').strip().lower()
    role_id = teams.base_role_id(str(role.get('id') or '').strip())
    if action in {'research', 'plan', 'review'}:
        return False
    if action == 'code':
        return True
    if perm == 'read_only':
        return False
    if role_id in _QA_OBSERVATION_ROLE_IDS and not _REPO_OR_PROD_MUTATION_RE.search(brief or ''):
        return False
    if action == 'ops':
        brief_text = brief or ''
        if _QA_OBSERVATION_OPS_RE.search(brief_text) and not _REPO_OR_PROD_MUTATION_RE.search(brief_text):
            return False
        return _ops_brief_requests_mutation(brief_text)
    if perm == 'write':
        return True
    return False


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


def _normalize_research_route(raw, *, team_cfg=None):
    if teams.is_company_only_team(team_cfg):
        return {'mode': 'role'}
    normalize = getattr(teams, 'normalize_research_route', None)
    if callable(normalize):
        return normalize(raw)
    # A newer orchestrator may be loaded alongside a teams module without this schema.
    raw = raw if isinstance(raw, dict) else {}
    mode, host, harness, model, effort = (raw.get(key) for key in ('mode', 'host', 'harness', 'model', 'effort'))
    return {
        'mode': mode if mode in ('role', 'custom') else 'role',
        'host': host if host in teams.VALID_HOSTS else 'antigravity',
        'harness': harness if harness in teams.VALID_HARNESS else 'auto',
        'model': model[:120].strip() if isinstance(model, str) else '',
        'effort': effort if effort in ('', 'low', 'medium', 'high', 'xhigh', 'max') else 'medium',
    }


def _apply_level_and_mode_routing(
    target_role, *, level_override=None, action_mode=None, effort_override=None, team_cfg=None,
):
    role = dict(target_role)
    override = teams.normalize_role_level(level_override)
    level = override or teams.normalize_role_level(role.get('level'))
    action = teams.normalize_action_mode(action_mode)
    if level:
        role['effective_level'] = level
    if action:
        role['action_mode'] = action

    if action == 'research':
        # Research keeps the role's configured host/model/effort (what the settings panel shows is what runs);
        # Standard operator research uses an explicit no-write instruction so App and browser MCP stay usable;
        # other roles and statically read-only operators retain the read-only sandbox/hooks.
        # so non-coordinator roles reuse their persistent slot (and KV cache) unless custom routing changes
        # host or model. Coordinator self-research is still isolated to `<id>#research` in `_run_team_role_step`.
        permission = ('standard' if teams.is_operator_role(role)
                      and role.get('permission_mode') != 'read_only' else 'read_only')
        role.update(permission_mode=permission, archive_mode='read_only',
                    session_policy='reuse_within_turn', phase_label='只读调研')
        route = _normalize_research_route((team_cfg or {}).get('research_route'), team_cfg=team_cfg)
        if route['mode'] == 'custom':
            if route['host'] != role['host'] or route['model'] != (role.get('model') or ''):
                role['worker_binding_role_id'] = f"{role['id']}#research"
            role.update(host=route['host'], harness=route['harness'], model=route['model'],
                        effort=route['effort'] or 'medium', research_route_applied=dict(route))
    elif action == 'plan':
        if (str(role.get('side_effect_class') or '').strip().lower() == 'local_isolated_write'
                and role.get('permission_mode') != 'read_only'):
            role.update(archive_mode='read_only', phase_label='方案落盘')
        else:
            role.update(permission_mode='read_only', archive_mode='read_only', phase_label='方案规划')
    elif action == 'review':
        role.setdefault('worker_binding_role_id', f"{role['id']}#review")
        role.update(permission_mode='read_only', archive_mode='read_only', session_policy='reuse_within_turn',
                    review_gate=True, phase_label='代码审查')
    elif action == 'ops':
        if role.get('permission_mode') == 'write':
            role['permission_mode'] = 'standard'
        role['phase_label'] = '部署回测'
    elif action == 'code':
        role['phase_label'] = '轻量修改' if level == '1-2' else '核心实现'

    if action != 'research' and override and not teams.normalize_delegate_effort(effort_override):
        current_effort = teams.normalize_delegate_effort(role.get('effort'))
        # Decouple 2-1 role level from default reasoning depth: 2-1 defaults to 'medium',
        # escalating to 'high' only on rework, high-risk scope, or explicit effort_reason.
        target_effort = {'1-2': 'medium', '2-1': 'medium', '2-2': 'high', '3-1': 'xhigh'}[override]
        if override != '1-2' or current_effort in {'high', 'xhigh', 'max'}:
            role = apply_step_effort_override(role, target_effort)
            if role['host'] == 'antigravity' and role.get('model') != target_role.get('model'):
                role['level_model_override'] = True
    if (role.get('id') == '2-1' and action == 'code'
            and not teams.normalize_delegate_effort(effort_override)):
        role = apply_step_effort_override(role, 'medium')
        if role.get('host') == 'antigravity' and role.get('model') != target_role.get('model'):
            role['level_model_override'] = True
    return role


_LOW_RISK_DOC_EXTS = ('.md', '.mdx', '.markdown', '.txt', '.rst', '.adoc')
_LOW_RISK_STYLE_EXTS = ('.css', '.scss', '.less', '.svg')
_LOW_RISK_TEST_SUFFIXES = ('_test.py', '_test.go', '_test.rs')
_LOW_RISK_TEST_CASE_SUFFIXES = ('Test.java', 'Test.kt', 'Tests.swift')
_MICRO_CODE_PATH_RE = re.compile(
    r'^(?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+\.(?:'
    r'py|js|ts|tsx|jsx|cjs|mjs|css|scss|less|html?|md|markdown|txt|rst|adoc|json|ya?ml|toml|ini|cfg|sh|sql|go|rs|java|kt|swift|c|cpp|h|hpp'
    r')$',
    re.IGNORECASE,
)


def _is_low_risk_asset_path(path):
    """Return True only for pure non-high-risk tests, docs, style sheets, or static locale dictionaries."""
    return team_policy.is_low_risk_asset_path(path, allow_svg_and_readme=True)


def _is_low_risk_micro_code_path(path):
    return _is_low_risk_asset_path(path)


def _extract_micro_code_scope_paths(parallel_meta, brief):
    explicit_scope = teams.normalize_delegate_scope((parallel_meta or {}).get('scope'))
    if explicit_scope:
        return explicit_scope
    found = []
    seen = set()
    for match in _EVIDENCE_CANDIDATE_RE.finditer(str(brief or '')):
        raw = match.group(1) or match.group(2) or match.group(3) or ''
        if not raw or '://' in raw or _TOWER_TRACE_TAG_RE.search(raw):
            continue
        cleaned = raw.strip(' <>`*"\'“”‘’').rstrip('.,;:').strip(' <>`*"\'“”‘’')
        path = re.sub(r'(?::\d+|#L\d+)(?::\d+)?$', '', cleaned).replace('\\', '/').lstrip('./')
        if not path or not _MICRO_CODE_PATH_RE.match(path):
            continue
        for norm in teams.normalize_delegate_scope([path]):
            if norm and norm not in {'.', '*'} and norm not in seen:
                seen.add(norm)
                found.append(norm)
    return found


_OPS_DIAGNOSTIC_SIGNAL_RE = re.compile(
    r'排查|定位|根因|复现|抓包|报错原因|分析原因|日志分析|为什么'
    r'|debug|diagnos|investigat|root.?cause|stacktrace|异常原因',
    re.IGNORECASE,
)
_OPS_DETERMINISTIC_ROUTINE_RE = re.compile(
    r'单测|回归|测试|pytest|unittest|go\s+test|vitest|jest'
    r'|构建|编译|build|打包|签名|安装|部署|发布|合回|合并'
    r'|commit|push|git\s+|批跑|批量|脚本|wave\s*\d|建卡|提纯|重洗|验签|哈希|lint|check',
    re.IGNORECASE,
)


def _is_deterministic_routine_ops(brief: str, *, is_revision: bool = False) -> bool:
    """Return True when an ops brief is deterministic routine execution without diagnostic signals."""
    if is_revision:
        return False
    text = str(brief or '').strip()
    if not text or _OPS_DIAGNOSTIC_SIGNAL_RE.search(text):
        return False
    return bool(_OPS_DETERMINISTIC_ROUTINE_RE.search(text))


def _has_active_review_revise(review_history, *, scope_paths=None, slice_label=None, cwd=None) -> bool:
    """Return True when tracked review history still has an unresolved REVISE verdict matching target scope."""
    if not isinstance(review_history, dict):
        return False
    target_files = set(_normalize_review_rel_paths(scope_paths, cwd=cwd))
    clean_slice = str(slice_label).strip() if slice_label else ''
    for key, entry in review_history.items():
        if not isinstance(entry, dict) or str(entry.get('verdict') or '').strip().upper() != 'REVISE':
            continue
        if not target_files:
            return True
        rev_files = set(_normalize_review_rel_paths(
            entry.get('unresolved_files') or entry.get('reviewed_files'),
            cwd=cwd,
        ))
        key_slice = str(key).split(':', 1)[-1].strip()
        if not rev_files or (target_files & rev_files) or (clean_slice and clean_slice == key_slice):
            return True
    return False


def _is_aiden_code_rework(
    review_history,
    *,
    scope_paths=None,
    slice_label=None,
    brief='',
    gate_rejects=0,
    turn_written_files=None,
    cwd=None,
) -> bool:
    """Return True when a 1-2:code dispatch is reworking prior code rather than starting a fresh slice."""
    if _has_active_review_revise(
        review_history, scope_paths=scope_paths, slice_label=slice_label, cwd=cwd,
    ):
        return True
    if _REVISION_BRIEF_RE.search(brief or ''):
        return True
    if int(gate_rejects or 0) > 0:
        target_files = set(_normalize_review_rel_paths(scope_paths, cwd=cwd))
        if not target_files:
            return True
        written = set(_normalize_review_rel_paths(turn_written_files, cwd=cwd))
        if target_files & written:
            return True
    return False


_LEGACY_TIERED_RESEARCH_ROUTE = team_policy.LEGACY_TIERED_RESEARCH_ROUTE
_CODEX_EFFORT_CLAMP_ROLE_IDS = frozenset({'1-2', '2-1', 'qa'})
PARALLEL_STRAGGLER_NOTICE_MS = 120_000


def _has_strong_high_effort_evidence(*, is_rework=False, routing=None, scope_paths=None) -> bool:
    """Return True for high-confidence escalation evidence (rework, explicit effort_reason, high-risk/sensitive scope)."""
    routing = routing if isinstance(routing, dict) else {}
    if bool(is_rework) or routing.get('auto_chained_from') == 'review_revise':
        return True
    if str(routing.get('effort_reason') or '').strip():
        return True
    if scope_paths and (
        final_gate.has_high_risk_changed_files(scope_paths)
        or final_gate.has_sensitive_changes(scope_paths)
    ):
        return True
    return False


def _has_high_effort_escalation_evidence(
    *,
    action=None,
    is_rework=False,
    is_revision=False,
    routing=None,
    scope_paths=None,
    explicit_verify=None,
) -> bool:
    """Return True when single-step delegation carries valid evidence to run Codex at high/xhigh/max."""
    if _has_strong_high_effort_evidence(is_rework=is_rework, routing=routing, scope_paths=scope_paths):
        return True
    if bool(is_revision):
        return True
    if action in {'review', 'plan'}:
        return True
    if scope_paths and len(scope_paths) > 5:
        return True
    if explicit_verify == 'full' and action == 'code':
        return True
    return False


def _planned_batch_item_effort(item, routed) -> str:
    if routed.get('action_mode') == 'research':
        return teams.normalize_delegate_effort(routed.get('effort')) or 'medium'
    return (
        teams.normalize_delegate_effort(routed.get('effective_effort_override'))
        or teams.normalize_delegate_effort(item[3])
        or teams.normalize_delegate_effort(routed.get('effort'))
        or 'medium'
    )


def _rebalance_parallel_batch_efforts(batch, batch_routed, *, batch_rework_flags=None):
    """Clamp mixed-speed Codex high-effort slices without strong evidence to medium to avoid parallel stragglers."""
    if len(batch) < 2 or len(batch) != len(batch_routed):
        return list(batch_routed)
    planned = [_planned_batch_item_effort(item, routed) for item, routed in zip(batch, batch_routed)]
    has_fast_slice = any(eff in {'minimal', 'low', 'medium'} for eff in planned)
    if not has_fast_slice:
        return list(batch_routed)
    rebalanced = []
    for idx, (item, routed) in enumerate(zip(batch, batch_routed)):
        eff = planned[idx]
        base_id = teams.base_role_id(routed.get('id') or '')
        action = routed.get('action_mode')
        if (
            eff in {'high', 'xhigh', 'max'}
            and routed.get('host') == 'codex'
            and base_id in _CODEX_EFFORT_CLAMP_ROLE_IDS
            and action not in {'review', 'plan'}
        ):
            brief = item[1]
            parallel_meta = item[6] if len(item) > 6 and isinstance(item[6], dict) else {}
            routing_meta = item[7] if len(item) > 7 and isinstance(item[7], dict) else {}
            scope_paths = _extract_micro_code_scope_paths(parallel_meta, brief)
            item_is_rework = (
                bool(batch_rework_flags[idx])
                if batch_rework_flags is not None and idx < len(batch_rework_flags)
                else bool(routed.get('_is_rework_step') or routed.get('rework_effort_escalated'))
            )
            if not _has_strong_high_effort_evidence(
                is_rework=item_is_rework,
                routing=routing_meta,
                scope_paths=scope_paths,
            ):
                clamped = apply_step_effort_override(routed, 'medium')
                clamped['effort_clamped_from'] = eff
                clamped['effort_clamp_reason'] = 'parallel_fanout_balance'
                clamped['effective_effort_override'] = 'medium'
                rebalanced.append(clamped)
                continue
        rebalanced.append(routed)
    return rebalanced


def _extract_step_duration_ms(sub_res, fallback_ms=0) -> int:
    reply_meta = (sub_res or {}).get('reply_meta') or {}
    tm = reply_meta.get('turn_metrics') or {}
    raw = tm.get('duration_ms')
    if isinstance(raw, (int, float)) and not isinstance(raw, bool) and math.isfinite(raw) and raw >= 0:
        return int(round(raw))
    return max(0, int(round(fallback_ms or 0)))


def _compute_parallel_batch_timing(slice_durations):
    """Compute straggler spread from `[(label, duration_ms), ...]` for a parallel batch."""
    if len(slice_durations) < 2:
        return None
    min_label, min_ms = min(slice_durations, key=lambda pair: pair[1])
    max_label, max_ms = max(slice_durations, key=lambda pair: pair[1])
    straggler_ms = max(0, int(max_ms) - int(min_ms))
    return {
        'batch_straggler_ms': straggler_ms,
        'batch_min_ms': int(min_ms),
        'batch_max_ms': int(max_ms),
        'fastest_slice': min_label,
        'slowest_slice': max_label,
        'slice_durations_ms': {label: int(ms) for label, ms in slice_durations},
        'batch_straggler_alert': straggler_ms >= PARALLEL_STRAGGLER_NOTICE_MS,
    }


def _record_preflight_aiden_codex_degradation(root_sid, routed):
    if not root_sid or not isinstance(routed, dict):
        return
    if routed.get('aiden_unavailable_reason') or (
        routed.get('aiden_fallback_from') and routed.get('aiden_route_tier') == 'official'
    ):
        reason = str(routed.get('aiden_unavailable_reason') or '').strip()
        if not reason:
            fallback_from = str(routed.get('aiden_fallback_from') or '').strip()
            reason = f'{fallback_from} 不可用，已回退官方模型' if fallback_from else 'aiden_codex_unavailable'
        should_notify = False
        try:
            with _parallel_state_lock:
                info = teams.get_team_session(root_sid, allow_migration=False)
                if info:
                    state = info.get('state') or {}
                    prev_channels = {
                        str(ch).strip().lower()
                        for ch in (state.get('aiden_degraded_channels') or ())
                        if isinstance(ch, str) and ch.strip()
                    }
                    already_notified = bool(state.get('aiden_codex_preflight_notified'))
                    should_notify = (not already_notified) and ('aiden_codex' not in prev_channels)
                    if should_notify:
                        teams.update_team_state(
                            root_sid,
                            aiden_degraded_reason=reason,
                            aiden_codex_preflight_notified=True,
                        )
        except Exception:
            should_notify = False
        _mark_session_aiden_degraded(
            root_sid,
            channel='aiden_codex',
            model=routed.get('aiden_fallback_from'),
            reason=reason,
        )
        if should_notify:
            try:
                teams.append_ledger_entry(
                    root_sid,
                    'system',
                    f'Aiden Codex 通道预检降级（{reason}），本会话后续步骤自动回退官方 Codex 模型。',
                    meta={
                        'kind': 'aiden_codex_preflight_fallback',
                        'reason': reason,
                        'channel': 'aiden_codex',
                    },
                )
            except Exception:
                _LOG.debug('Unable to append Aiden Codex preflight fallback notice for %s', root_sid, exc_info=True)
    elif routed.get('aiden_fallback_from') and routed.get('aiden_route_tier') == 'aiden_fallback':
        _mark_session_aiden_degraded(root_sid, model=routed.get('aiden_fallback_from'))


def _apply_aiden_61_dynamic_route(routed, *, action, is_rework=False, root_sid=None, team_cfg=None):
    """Route Codex @1-2 (ops / first-round code / research) and @qa through Aiden 6.1 when configured."""
    company_options = _company_step_route_options(team_cfg, routed)
    degraded_channels, degraded_models = ((), ()) if company_options else _get_session_aiden_degradation(root_sid)
    resolved = team_policy.resolve_step_route(
        routed,
        action_mode=action,
        is_rework=is_rework,
        codex_cli_available=_is_codex_cli_available(),
        session_degraded='aiden_codex' in degraded_channels,
        exclude_models=degraded_models,
        **company_options,
    )
    if resolved.get('company_channel_unavailable'):
        return dict(routed, company_channel_unavailable=resolved['company_channel_unavailable'])
    if not company_options:
        _record_preflight_aiden_codex_degradation(root_sid, resolved)
    if isinstance(routed, dict):
        routed.clear()
        routed.update(resolved)
        return routed
    return resolved


def _route_dynamic_delegation(
    item,
    coordinator_id,
    entry_id,
    *,
    team_cfg=None,
    write_role_ids=None,
    is_revision=False,
    is_rework=None,
    batch_review_role_ids=None,
    batch_write_role_ids=None,
    root_sid=None,
):
    role, brief, _, effort_override, _, explicit_verify, parallel_meta, routing = item
    action = routing.get('action_mode')
    if not action and role['id'] == entry_id and entry_id != coordinator_id:
        action = 'plan'
    ops_demoted_from = None
    code_demoted_from = None
    code_demote_reason = None
    review_routed_from = None
    explicit_effort = teams.normalize_delegate_effort(effort_override)
    explicit_level = teams.normalize_role_level(routing.get('level'))
    explicit_verify_norm = teams.normalize_verify_mode(explicit_verify)
    scope_paths = _extract_micro_code_scope_paths(parallel_meta, brief)
    if (
        action == 'ops'
        and role['id'] == '2-1'
        and explicit_effort not in {'high', 'xhigh', 'max'}
        and explicit_level != '2-1'
        and team_cfg
    ):
        demoted_role = next(
            (r for r in teams.delegatable_roles(team_cfg) if r['id'] == '1-2' and r.get('enabled', True)),
            None,
        )
        if demoted_role is not None:
            ops_demoted_from = '2-1'
            role = demoted_role
    elif (
        action == 'review'
        and role['id'] == '1-2'
        and explicit_level != '1-2'
        and team_cfg
        and '1-2' not in (write_role_ids or ())
        and '2-2' not in (write_role_ids or ())
        and '2-2' not in (batch_review_role_ids or ())
        and '1-2' not in (batch_write_role_ids or ())
    ):
        review_role = next(
            (r for r in teams.delegatable_roles(team_cfg) if r['id'] == '2-2' and r.get('enabled', True)),
            None,
        )
        if review_role is not None:
            review_routed_from = '1-2'
            role = review_role
    elif (
        action == 'code'
        and role['id'] == '2-1'
        and explicit_effort not in {'high', 'xhigh', 'max'}
        and explicit_level != '2-1'
        and routing.get('auto_chained_from') != 'review_revise'
        and team_cfg
    ):
        if (
            scope_paths
            and not final_gate.has_high_risk_changed_files(scope_paths)
            and not final_gate.has_sensitive_changes(scope_paths)
        ):
            reason = None
            if all(_is_low_risk_asset_path(path) for path in scope_paths):
                reason = 'low_risk_assets'
            elif (
                1 <= len(scope_paths) <= 2
                and bool(is_revision)
                and explicit_verify_norm != 'full'
                and len((brief or '').strip()) <= 600
            ):
                reason = 'micro_revision'
            if reason is not None:
                demoted_role = next(
                    (r for r in teams.delegatable_roles(team_cfg) if r['id'] == '1-2' and r.get('enabled', True)),
                    None,
                )
                if demoted_role is not None:
                    code_demoted_from = '2-1'
                    code_demote_reason = reason
                    role = demoted_role
    routed = _apply_level_and_mode_routing(
        role, level_override=routing.get('level'), action_mode=action,
        effort_override=effort_override, team_cfg=team_cfg,
    )
    if ops_demoted_from or code_demoted_from:
        if not explicit_effort:
            routed = apply_step_effort_override(routed, 'medium')
            if routed.get('host') == 'antigravity' and routed.get('model') != role.get('model'):
                routed['level_model_override'] = True
        if ops_demoted_from:
            routed['ops_demoted_from'] = ops_demoted_from
        if code_demoted_from:
            routed['code_demoted_from'] = code_demoted_from
            if code_demote_reason:
                routed['code_demote_reason'] = code_demote_reason
    elif (
        action == 'ops'
        and role['id'] == '1-2'
        and not ops_demoted_from
        and not explicit_effort
        and (not explicit_level or explicit_level == '1-2')
        and _is_deterministic_routine_ops(brief, is_revision=is_revision)
    ):
        prev_model = routed.get('model')
        routed = apply_step_effort_override(routed, 'low')
        if routed.get('host') == 'antigravity' and routed.get('model') != prev_model:
            routed['level_model_override'] = True
        routed['ops_effort_optimized'] = 'low'
    if routing.get('auto_sharded_review'):
        routed['auto_sharded_review'] = True
    auto_shards = _safe_nonneg_int(routing.get('auto_review_shards'))
    if auto_shards > 0:
        routed['auto_review_shards'] = auto_shards
    if routing.get('auto_chained_from'):
        routed['auto_chained_from'] = routing['auto_chained_from']
    if review_routed_from:
        routed['worker_binding_role_id'] = '2-2#review'
        routed['review_routed_from'] = review_routed_from
    if role['id'] in {coordinator_id, entry_id} and action in {'plan', 'review'}:
        routed.setdefault('worker_binding_role_id', f"{role['id']}#{routed['action_mode']}")
    effective_rework = bool(is_revision) if is_rework is None else bool(is_rework)
    is_rework_step = bool(effective_rework or routing.get('auto_chained_from') == 'review_revise')
    if is_rework_step:
        routed['_is_rework_step'] = True

    routed_base_id = teams.base_role_id(routed.get('id') or '')
    if (
        routed.get('host') == 'codex'
        and routed_base_id in _CODEX_EFFORT_CLAMP_ROLE_IDS
        and action != 'research'
        and explicit_effort in {'high', 'xhigh', 'max'}
    ):
        has_evidence = _has_high_effort_escalation_evidence(
            action=action,
            is_rework=effective_rework,
            is_revision=bool(is_revision),
            routing=routing,
            scope_paths=scope_paths,
            explicit_verify=explicit_verify_norm,
        )
        if not has_evidence:
            if action == 'ops' and _is_deterministic_routine_ops(brief, is_revision=bool(is_revision)):
                clamped_effort = 'low'
                clamp_reason = 'routine_ops_clamped'
            else:
                clamped_effort = 'medium'
                clamp_reason = 'first_round_no_escalation_evidence'
            routed = apply_step_effort_override(routed, clamped_effort)
            routed['effort_clamped_from'] = explicit_effort
            routed['effort_clamp_reason'] = clamp_reason
            routed['effective_effort_override'] = clamped_effort
        else:
            routed = apply_step_effort_override(routed, explicit_effort)
    elif (
        is_rework_step
        and routed_base_id == '2-1'
        and action == 'code'
        and explicit_effort in {None, 'medium'}
    ):
        routed = apply_step_effort_override(routed, 'high')
        routed['rework_effort_escalated'] = True
        routed['effective_effort_override'] = 'high'

    if routed_base_id == '2-1' and action == 'code' and not explicit_effort:
        production_scope = [path for path in scope_paths if not _is_low_risk_asset_path(path)]
        high_risk = bool(scope_paths and (
            final_gate.has_high_risk_changed_files(scope_paths)
            or final_gate.has_sensitive_changes(scope_paths)
        ))
        default_effort = 'high' if is_rework_step or high_risk or len(production_scope) >= 5 else 'medium'
        routed = apply_step_effort_override(routed, default_effort)
        routed['effective_effort_override'] = default_effort

    routed = _apply_aiden_61_dynamic_route(
        routed, action=action, is_rework=effective_rework, root_sid=root_sid, team_cfg=team_cfg,
    )
    return routed


def _prepare_dynamic_step_role(board, target_role, effort_override, worker_executor):
    if target_role.get('action_mode') == 'research':
        # Both research modes derive execution options from the visible team configuration.
        codex_options = None
        if target_role['host'] == 'codex':
            model = target_role.get('model') or ''
            codex_options = (model if _custom_codex_channel(target_role, model) else model or None,
                             target_role.get('effort') or None)
        return dict(target_role), codex_options
    resolved_effort_override = target_role.get('effective_effort_override') or effort_override
    step_role = apply_step_effort_override(target_role, resolved_effort_override)
    codex_options = None
    if step_role['host'] == 'codex' and (resolved_effort_override or not callable(worker_executor)):
        codex_options = _normalize_codex_model_effort(
            board, step_role.get('model'), step_role.get('effort'), role=step_role,
        )
        step_role.update(model=codex_options[0] or '', effort=codex_options[1] or '')
    return step_role, codex_options


def _format_delegation_feedback(target_role, sub_res, *, slice_label=None):
    resolved_slice = teams.normalize_delegate_slice(
        slice_label if slice_label is not None else (sub_res.get('reply_meta') or {}).get('slice_label')
    )
    slice_part = f" · {resolved_slice}" if resolved_slice else ''
    changed = _step_changed_files(sub_res)
    files_info = f"\n变更文件：{', '.join(changed)}" if changed else ''
    verdict_info = f"\n评审结论：{sub_res['verdict']}" if sub_res['verdict'] else ''
    reply_meta = sub_res.get('reply_meta') or {}
    failover = reply_meta.get('failover')
    failover_info = f"\n已切换至 Codex CLI 容灾：{failover['reason']}" if failover else ''
    effort_note = ''
    clamped_from = reply_meta.get('effort_clamped_from') or target_role.get('effort_clamped_from')
    clamp_reason = reply_meta.get('effort_clamp_reason') or target_role.get('effort_clamp_reason')
    rework_esc = bool(reply_meta.get('rework_effort_escalated') or target_role.get('rework_effort_escalated'))
    eff_effort = (
        reply_meta.get('effective_effort')
        or target_role.get('effective_effort_override')
        or target_role.get('effort')
        or 'medium'
    )
    if clamped_from:
        if clamp_reason == 'parallel_fanout_balance':
            effort_note = f"\n[档位说明：本步为避免并行木桶等待已按 {eff_effort} 透明执行，如需深化请返工或附 effort_reason]"
        else:
            effort_note = f"\n[档位说明：本步按 {eff_effort} 透明执行，如需深化请返工或附 effort_reason]"
    elif rework_esc:
        effort_note = f"\n[档位说明：返工自动升档 {eff_effort} 兜底]"
    return (
        f"[@{target_role['mention']} {target_role['name']}{slice_part} 执行反馈]{verdict_info}{files_info}{failover_info}{effort_note}\n"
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
        meta['requested_fresh'] = True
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


def _prepare_review_step_context(
    board,
    root_sid,
    gate_cwd,
    turn_start_seq,
    step_role,
    codex_options,
    *,
    brief='',
    effort_override=None,
    force_fresh=False,
    slice_label=None,
    scope_paths=None,
    review_history=None,
    worker_executor=None,
    used_warm_bindings=None,
    turn_start_head=None,
    team_cfg=None,
):
    """Prepare cold vs. warm re-review context, cache freshness guard, tiered diff packet, and effort routing."""
    if not (step_role.get('action_mode') == 'review' or step_role.get('review_gate')):
        return {
            'step_role': step_role,
            'codex_options': codex_options,
            'rkey': None,
            'diff_context': '',
            'warm_reuse': False,
            'warm_binding_id': None,
            'reviewed_files': [],
            'review_round': 1,
            'prior_review_findings': '',
            'review_tier': None,
            'review_diff_mode': None,
            'review_diff_truncated': False,
            'review_snapshot_incremental': False,
            'review_warm_skipped_reason': None,
        }
    rkey = _review_slice_key(slice_label, scope_paths)
    matched_rkey = rkey
    history = review_history or {}
    prev_rev = history.get(rkey)
    default_binding = step_role.get('worker_binding_role_id') or step_role['id']

    def _binding_available(entry):
        if used_warm_bindings is None:
            return True
        b_id = (entry or {}).get('binding_role_id') or default_binding
        return b_id not in used_warm_bindings

    if (
        prev_rev is None
        or prev_rev.get('verdict') != 'REVISE'
        or not _binding_available(prev_rev)
    ):
        candidate_files = _normalize_review_rel_paths(scope_paths, cwd=gate_cwd)
        if not candidate_files:
            candidate_files = _normalize_review_rel_paths(
                _turn_changed_files_since(
                    root_sid,
                    turn_start_seq,
                    cwd=gate_cwd,
                    base_ref=turn_start_head,
                ),
                cwd=gate_cwd,
            )
        candidate_set = set(candidate_files)
        best_entry = None
        best_key = None
        best_score = None
        if candidate_set:
            for hist_key, entry in history.items():
                if not isinstance(entry, dict) or entry.get('verdict') != 'REVISE':
                    continue
                if not _binding_available(entry):
                    continue
                entry_files = set(_normalize_review_rel_paths(entry.get('reviewed_files'), cwd=gate_cwd))
                overlap_count = sum(
                    1 for cand in candidate_set
                    if cand in entry_files or any(
                        cand.startswith(ef.rstrip('/') + '/') or ef.startswith(cand.rstrip('/') + '/')
                        for ef in entry_files
                    )
                )
                if overlap_count <= 0:
                    continue
                exact_match = 1 if candidate_set == entry_files else 0
                union_size = len(candidate_set | entry_files)
                jaccard = (overlap_count / union_size) if union_size else 0.0
                score = (exact_match, round(jaccard, 6), overlap_count, int(entry.get('last_review_seq') or 0))
                if best_score is None or score > best_score:
                    best_score = score
                    best_entry = entry
                    best_key = hist_key
        if best_entry is not None:
            prev_rev = best_entry
            matched_rkey = best_key

    if isinstance(prev_rev, dict) and str(prev_rev.get('verdict') or '').strip().upper() == 'REVISE':
        review_round = max(2, _safe_nonneg_int(prev_rev.get('review_count')) + 1)
        prior_review_findings = str(prev_rev.get('last_findings') or '').strip()[:700]
    else:
        review_round = 1
        prior_review_findings = ''

    warm_eligible = bool(prev_rev is not None and prev_rev.get('verdict') == 'REVISE')
    warm_skipped_reason = None
    candidate_binding = None
    if warm_eligible:
        candidate_binding = prev_rev.get('binding_role_id') or default_binding
        if used_warm_bindings is not None and candidate_binding in used_warm_bindings:
            warm_eligible = False
            candidate_binding = None
        else:
            info = teams.get_team_session(root_sid) or {}
            worker_rec = (info.get('workers') or {}).get(candidate_binding) or {}
            wsession = {}
            wsid = worker_rec.get('worker_session_id')
            if wsid:
                with board.lock:
                    wsession = dict(board.sessions.get(wsid) or {})
            last_active_ts = max(
                _timestamp_epoch(wsession.get('last_activity_at')),
                _timestamp_epoch(wsession.get('updated_at')),
                _timestamp_epoch(worker_rec.get('updated_at')),
                _timestamp_epoch(prev_rev.get('recorded_at')),
            )
            ctx_tokens = _safe_nonneg_int(wsession.get('context_tokens'))
            cache_fresh, fresh_reason = review_guard.is_warm_review_cache_fresh(
                last_active_ts,
                context_tokens=ctx_tokens,
                ttl_secs=REVIEW_WARM_CACHE_TTL_SECS,
                heavy_context_tokens=REVIEW_WARM_HEAVY_CONTEXT_TOKENS,
                heavy_ttl_secs=REVIEW_WARM_HEAVY_TTL_SECS,
            )
            if not cache_fresh:
                warm_eligible = False
                warm_skipped_reason = fresh_reason
                candidate_binding = None
            elif used_warm_bindings is not None:
                used_warm_bindings.add(candidate_binding)

    prev_snapshot_sha = str(prev_rev.get('snapshot_tree_sha') or '').strip() if isinstance(prev_rev, dict) else ''
    is_incremental_rereview = bool(
        warm_eligible or warm_skipped_reason == 'cache_expired' or (review_round >= 2 and prev_snapshot_sha)
    )
    use_snapshot_incremental = bool(is_incremental_rereview and prev_snapshot_sha)
    if is_incremental_rereview:
        prev_head_sha = prev_rev.get('head_sha') if isinstance(prev_rev, dict) else ''
        diff_base_ref = prev_snapshot_sha or prev_head_sha or turn_start_head
        target_files = _turn_changed_files_since(
            root_sid,
            prev_rev.get('last_review_seq') or 0,
            scope_paths=scope_paths,
            cwd=gate_cwd,
            base_ref=prev_head_sha or turn_start_head,
            fallback=not bool(scope_paths),
        )
        evidence_since_seq = prev_rev.get('last_review_seq') or turn_start_seq
        effective_rkey = matched_rkey
    else:
        diff_base_ref = turn_start_head
        target_files = _turn_changed_files_since(
            root_sid,
            turn_start_seq,
            scope_paths=scope_paths,
            cwd=gate_cwd,
            base_ref=diff_base_ref,
            fallback=not bool(scope_paths),
        )
        evidence_since_seq = turn_start_seq
        effective_rkey = rkey

    if scope_paths and not target_files:
        target_files = _normalize_review_rel_paths(scope_paths, cwd=gate_cwd)

    objective_evidence = _collect_review_objective_evidence(root_sid, evidence_since_seq)
    diff_packet_kwargs = {
        'base_ref': diff_base_ref,
        'objective_evidence': objective_evidence or None,
    }
    if _accepts_kwarg(review_guard.build_function_context_diff_packet, 'is_incremental_snapshot'):
        diff_packet_kwargs['is_incremental_snapshot'] = use_snapshot_incremental
    diff_context, diff_meta = review_guard.build_function_context_diff_packet(
        gate_cwd,
        target_files,
        **diff_packet_kwargs,
    )
    if use_snapshot_incremental and diff_meta.get('mode') == 'incremental_empty':
        eff_file_count, eff_lines = (0, 0)
    elif target_files:
        eff_file_count, eff_lines = _measure_paths_change_scope(
            gate_cwd, target_files, base_ref=diff_base_ref,
        )
    else:
        eff_file_count, eff_lines = (0, 0)

    tier_info = review_guard.classify_review_tier(
        target_files,
        diff_text=diff_context,
        brief=brief,
        file_count=eff_file_count,
        changed_lines=eff_lines,
        review_round=review_round,
        explicit_effort=effort_override,
        is_low_risk_path_fn=_is_low_risk_asset_path,
    )
    review_tier = tier_info['tier']
    recommended_effort = tier_info['recommended_effort']

    if warm_eligible:
        effective_role = dict(
            step_role,
            session_policy='reuse_within_turn',
            worker_binding_role_id=candidate_binding,
        )
    else:
        effective_role = dict(step_role)
    effective_codex = codex_options

    company_options = _company_step_route_options(team_cfg, effective_role)
    rev_degraded_channels, rev_degraded_models = (
        ((), ()) if company_options else _get_session_aiden_degradation(root_sid)
    )
    resolved_role = team_policy.resolve_step_route(
        effective_role,
        action_mode='review',
        review_tier=review_tier,
        all_low_risk_assets=bool(tier_info.get('all_low_risk_assets')),
        review_round=review_round,
        warm_eligible=warm_eligible,
        explicit_effort=effort_override,
        codex_cli_available=_is_codex_cli_available(),
        session_degraded='aiden_codex' in rev_degraded_channels,
        exclude_models=rev_degraded_models,
        **company_options,
    )
    if resolved_role.get('company_channel_unavailable'):
        effective_role['company_channel_unavailable'] = resolved_role['company_channel_unavailable']
    else:
        effective_role = resolved_role
    if not company_options:
        _record_preflight_aiden_codex_degradation(root_sid, effective_role)
    aiden_light_offloaded = bool(effective_role.get('review_aiden_offloaded'))
    if aiden_light_offloaded:
        resolved_model = effective_role.get('model')
        effective_codex = _normalize_codex_model_effort(
            board, resolved_model, effective_role.get('effort'), role=effective_role,
        )
        effective_role.update(
            model=effective_codex[0] or resolved_model,
            effort=effective_codex[1] or 'medium',
        )

    if not aiden_light_offloaded and recommended_effort == 'medium' and not effort_override:
        preserve_agy_warm_cache = False
        if warm_eligible and effective_role.get('host') == 'antigravity' and not callable(worker_executor):
            _, _, agy_detail = check_native_harness_ready(board, 'antigravity')
            if agy_detail.get('direct') and not agy_detail.get('sidecar'):
                preserve_agy_warm_cache = True
        if not preserve_agy_warm_cache:
            prev_model = effective_role.get('model')
            effective_role = apply_step_effort_override(effective_role, 'medium')
            if effective_role.get('host') == 'antigravity' and effective_role.get('model') != prev_model:
                effective_role['level_model_override'] = True
            if effective_role.get('host') == 'codex' and (not callable(worker_executor) or effective_codex is not None):
                effective_codex = _normalize_codex_model_effort(
                    board, effective_role.get('model'), effective_role.get('effort'), role=effective_role,
                )
                effective_role.update(model=effective_codex[0] or '', effort=effective_codex[1] or '')

    effective_role['review_tier'] = review_tier
    effective_role['review_diff_mode'] = diff_meta.get('mode')
    effective_role['review_diff_truncated'] = bool(diff_meta.get('truncated'))
    effective_role['review_snapshot_incremental'] = bool(use_snapshot_incremental)
    effective_role['review_warm_skipped_reason'] = warm_skipped_reason or None

    return {
        'step_role': effective_role,
        'codex_options': effective_codex,
        'rkey': effective_rkey,
        'diff_context': diff_context,
        'warm_reuse': bool(warm_eligible),
        'warm_binding_id': candidate_binding if warm_eligible else None,
        'reviewed_files': _normalize_review_rel_paths(
            [*(scope_paths or ()), *(target_files or ())], cwd=gate_cwd,
        ),
        'review_round': review_round,
        'prior_review_findings': prior_review_findings,
        'review_tier': review_tier,
        'review_diff_mode': diff_meta.get('mode'),
        'review_diff_truncated': bool(diff_meta.get('truncated')),
        'review_snapshot_incremental': bool(use_snapshot_incremental),
        'review_warm_skipped_reason': warm_skipped_reason or None,
    }


def _record_review_history_entry(
    review_history,
    rkey,
    sub_res,
    step_role,
    *,
    warm_reuse=False,
    scope_paths=None,
    reviewed_files=None,
    cwd=None,
    head_sha=None,
):
    if rkey is None or not isinstance(sub_res, dict):
        return
    if (sub_res.get('reply_meta') or {}).get('worker_error'):
        return
    actual_binding_id = (
        sub_res.get('worker_binding_role_id')
        or step_role.get('worker_binding_role_id')
        or step_role['id']
    )
    reply_seq = int(sub_res.get('seq') or 0)
    verdict = str(sub_res.get('verdict') or '').strip().upper()
    resolved_head = (
        str(head_sha).strip()
        if isinstance(head_sha, str) and head_sha.strip()
        else (_git_head_sha(cwd) if cwd else '')
    )
    merged_files = _normalize_review_rel_paths([*(scope_paths or ()), *(reviewed_files or ())], cwd=cwd)
    last_findings = str(sub_res.get('clean_reply') or '').strip()[:700] if verdict == 'REVISE' else ''
    snap_fn = getattr(review_guard, 'capture_worktree_snapshot_tree', None)
    if rkey in review_history and (
        warm_reuse
        or str(review_history[rkey].get('verdict') or '').strip().upper() == 'REVISE'
    ):
        existing_files = _normalize_review_rel_paths(review_history[rkey].get('reviewed_files'), cwd=cwd)
        combined_files = list(dict.fromkeys([*existing_files, *merged_files]))
        snapshot_tree_sha = snap_fn(cwd, combined_files) if (cwd and combined_files and callable(snap_fn)) else ''
        review_history[rkey]['last_review_seq'] = max(
            int(review_history[rkey].get('last_review_seq') or 0),
            reply_seq,
        )
        review_history[rkey]['binding_role_id'] = actual_binding_id
        review_history[rkey]['review_count'] = int(review_history[rkey].get('review_count') or 0) + 1
        review_history[rkey]['verdict'] = verdict
        review_history[rkey]['reviewed_files'] = combined_files
        review_history[rkey]['unresolved_files'] = list(combined_files) if verdict == 'REVISE' else []
        review_history[rkey]['last_findings'] = last_findings
        review_history[rkey]['recorded_at'] = time.time()
        if resolved_head:
            review_history[rkey]['head_sha'] = resolved_head
        else:
            review_history[rkey].setdefault('head_sha', '')
        if snapshot_tree_sha:
            review_history[rkey]['snapshot_tree_sha'] = snapshot_tree_sha
        else:
            review_history[rkey].setdefault('snapshot_tree_sha', '')
    else:
        snapshot_tree_sha = snap_fn(cwd, merged_files) if (cwd and merged_files and callable(snap_fn)) else ''
        review_history[rkey] = {
            'binding_role_id': actual_binding_id,
            'last_review_seq': reply_seq,
            'review_count': 1,
            'verdict': verdict,
            'reviewed_files': merged_files,
            'unresolved_files': list(merged_files) if verdict == 'REVISE' else [],
            'head_sha': resolved_head,
            'snapshot_tree_sha': snapshot_tree_sha,
            'last_findings': last_findings,
            'recorded_at': time.time(),
        }
    review_history[rkey]['verified_tree_sha'] = (
        _goal_tree_fingerprint(cwd, resolved_head) if verdict in {'PASS', 'CLEAN'} and cwd and resolved_head else ''
    )
    certified = verdict in {'PASS', 'CLEAN'}
    normalized_scope = _normalize_review_rel_paths(scope_paths, cwd=cwd, keep_full_scope=True)
    review_history[rkey]['covers_all_files'] = bool(certified and _scope_covers_all_files(normalized_scope))
    review_history[rkey]['verified_content_tree_sha'] = snap_fn(cwd) if certified and cwd and callable(snap_fn) else ''
    review_history[rkey]['verified_file_hashes'] = (
        _hash_paths_for_review(cwd, review_history[rkey]['reviewed_files'])
        if certified and not review_history[rkey]['covers_all_files'] else {})
    if verdict in {'PASS', 'CLEAN'}:
        pass_files = set(_normalize_review_rel_paths(review_history[rkey].get('reviewed_files'), cwd=cwd))
        for other_key, entry in review_history.items():
            if (
                other_key == rkey
                or not isinstance(entry, dict)
                or str(entry.get('verdict') or '').strip().upper() != 'REVISE'
            ):
                continue
            unresolved = _normalize_review_rel_paths(
                entry.get('unresolved_files') or entry.get('reviewed_files'),
                cwd=cwd,
            )
            if review_history[rkey]['covers_all_files'] or (unresolved and set(unresolved).issubset(pass_files)):
                entry['verdict'] = 'SUPERSEDED'
                entry['unresolved_files'] = []
                entry['superseded_by'] = rkey
            elif unresolved and pass_files:
                rem = [p for p in unresolved if p not in pass_files]
                if len(rem) < len(unresolved):
                    entry['unresolved_files'] = rem


def _persist_recent_review_history(root_sid, review_history):
    """Persist up to 24 most recent review history entries into team state across retries."""
    if not root_sid or not isinstance(review_history, dict):
        return
    valid_items = [
        (str(k), dict(v))
        for k, v in review_history.items()
        if isinstance(v, dict)
    ]
    valid_items.sort(key=lambda item: _safe_nonneg_int(item[1].get('last_review_seq')), reverse=True)
    recent = {k: v for k, v in valid_items[:24]}
    teams.update_team_state(root_sid, recent_review_history=recent)


def _bind_subtask_worker(board, ctx, handle, worker_sid):
    with ctx.lock:
        handle.worker_sid = worker_sid
        canceled = handle.canceled_by_coordinator
        stopping = ctx.stop_event.is_set()
        if worker_sid and canceled:
            ctx.canceled_worker_sids.add(worker_sid)
    if worker_sid and (canceled or stopping):
        _abort_single_worker(board, worker_sid)


def _cancel_running_subtasks(board, root_sid, ctx, coordinator, directives):
    for selector, target, reason in directives:
        to_abort = []
        with ctx.lock:
            for handle in ctx.subtasks:
                if (handle.future.done() or handle.canceled_by_coordinator
                        or not handle.matches(target, selector)):
                    continue
                handle.canceled_by_coordinator = True
                handle.cancel_reason = reason
                handle.cancel_event.set()
                if handle.worker_sid:
                    ctx.canceled_worker_sids.add(handle.worker_sid)
                to_abort.append((handle, handle.worker_sid))
        for handle, worker_sid in to_abort:
            if worker_sid:
                _abort_single_worker(board, worker_sid)
            teams.append_ledger_entry(
                root_sid, 'system', f"主控已取消 @{handle.role['mention']} 的子任务 {handle.task_id}。{reason}",
                role_id=coordinator['id'],
                meta={
                    'kind': 'subtask_canceled', 'task_id': handle.task_id, 'slot_id': handle.slot_id,
                    'target_role_id': handle.role['id'], 'slice_label': handle.slice_label, 'reason': reason,
                },
            )
        if to_abort:
            board.bump_event_seq()


def _canceled_subtask_feedback(handle):
    return f"[@{handle.role['mention']} 子任务 {handle.task_id} 已由主控取消]\n{handle.cancel_reason}"


def _run_team_subtasks(ctx, handles, run_worker, respond, *, max_workers=None):
    """Wait for worker completion or a follow-up without leaving the orchestration thread."""
    if is_service_shutting_down():
        raise _ServiceShutdownInterrupt()
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=max_workers or len(handles))
    wait_on_exit = True
    try:
        with ctx.lock:
            ctx.subtasks = handles
            for idx, handle in enumerate(handles):
                try:
                    handle.future = pool.submit(run_worker, idx, handle)
                except RuntimeError as exc:
                    if _is_interpreter_shutdown_error(exc) or is_service_shutting_down():
                        wait_on_exit = False
                        raise _ServiceShutdownInterrupt(str(exc)) from exc
                    raise
                handle.future.add_done_callback(lambda _: ctx.wakeup_event.set())
            ctx.phase = 'workers'
        try:
            while True:
                if is_service_shutting_down():
                    wait_on_exit = False
                    raise _ServiceShutdownInterrupt()
                with ctx.lock:
                    ctx.wakeup_event.clear()
                    if ctx.stop_event.is_set():
                        ctx.mid_turn_inbox.clear()
                    if ctx.mid_turn_inbox:
                        spec = ctx.mid_turn_inbox.popleft()
                        # Claim the coordinator before dropping the lock so this admission cannot race a new wake.
                        ctx.coordinator_busy = True
                    elif not _has_running_subtasks(ctx):
                        ctx.phase = 'settling'
                        break
                    else:
                        spec = None
                if spec is None:
                    ctx.wakeup_event.wait()
                else:
                    respond(spec)
        finally:
            with ctx.lock:
                ctx.phase = 'settling'
                ctx.subtasks = []
    finally:
        pool.shutdown(wait=wait_on_exit)


def _specialist_receipts(entries, coordinator_role_id):
    for entry in entries:
        if entry.get('entry_kind') != 'role_reply':
            continue
        rid = entry.get('role_id') or ''
        meta = entry.get('meta') or {}
        if meta.get('delegated_to'):
            continue
        is_coord_flag = meta.get('is_coordinator')
        if is_coord_flag is True:
            continue
        if is_coord_flag is None:
            is_sub = bool(meta.get('slot_id') or teams.normalize_action_mode(meta.get('action_mode')))
            if rid == coordinator_role_id and not is_sub:
                continue
        yield entry


def _turn_receipt_entries(root_sid, turn_start_seq, coordinator_role_id):
    """Collect specialist receipt entries from the current turn ledger."""
    return list(_specialist_receipts(
        teams.list_ledger_entries(root_sid, after_seq=turn_start_seq), coordinator_role_id,
    ))


def _proposal_review_context(root_sid, turn_start_seq, coordinator_role_id, *, current_user_text='', parse_mentions=True):
    """Keep current receipts separate from historical evidence used only by the reviewer."""
    current_receipts = _turn_receipt_entries(root_sid, turn_start_seq, coordinator_role_id)
    if not turn_start_seq:
        return [], current_receipts, current_receipts
    history = [entry for entry in teams.list_ledger_entries(root_sid) if entry['seq'] < turn_start_seq]
    coordinator = [{'id': coordinator_role_id}]
    current = teams.parse_user_mention(current_user_text, coordinator)[1] if parse_mentions else current_user_text
    recent_user_turns = []
    for entry in reversed(history):
        if entry['entry_kind'] != 'user' or not (text := (entry['text'] or '').strip()):
            continue
        comparison = teams.parse_user_mention(text, coordinator)[1] if parse_mentions else text
        if comparison != current:
            recent_user_turns.append(text)
            if len(recent_user_turns) == 3:
                break
    recent_user_turns.reverse()
    evidence_receipts = current_receipts
    if not evidence_receipts:
        evidence_receipts = []
        for entry in _specialist_receipts(reversed(history), coordinator_role_id):
            if entry['role_id'] != coordinator_role_id and (entry['text'] or '').strip():
                evidence_receipts.append(entry)
                if len(evidence_receipts) == 2:
                    break
        evidence_receipts.reverse()
    return recent_user_turns, current_receipts, evidence_receipts


def _build_auto_chain_wave_payload(wave_steps):
    """Normalize completed wave steps into the schema expected by `team_policy.decide_auto_chain_next`."""
    payload = []
    for step_role, _brief, parallel_meta, sub_res, rev_ctx in wave_steps or ():
        role = step_role or {}
        p_meta = parallel_meta or {}
        res = sub_res or {}
        reply_meta = dict(res.get('reply_meta') or {})
        raw_reply = str(res.get('raw_reply') or '')
        clean_reply = str(res.get('clean_reply') or '')
        step_status, _ = _step_status_and_progress(raw_reply or clean_reply, reply_meta)
        has_wait_tag = bool(teams.parse_wait_directive(raw_reply or clean_reply))
        worker_error = bool(res.get('worker_error') or reply_meta.get('worker_error'))
        blocked_or_waiting = (step_status in {'blocked', 'waiting'}) or has_wait_tag
        changed_files = _step_changed_files(res)
        receipt = {
            'role': role.get('id') or '',
            'seq': res.get('seq') if isinstance(res.get('seq'), int) else 1,
            'reply': raw_reply or clean_reply,
            'changed_files': changed_files,
            'meta': {
                key: reply_meta[key]
                for key in (
                    'action_mode', 'permission_mode', 'review_gate',
                    'worker_error', 'verdict', 'step_status',
                )
                if key in reply_meta
            },
        }
        has_failure_signal = (
            worker_error
            or step_status == 'failed'
            or res.get('verification_passed') is False
            or reply_meta.get('verification_passed') is False
            or res.get('has_failure_signal') is True
            or reply_meta.get('has_failure_signal') is True
            or bool(final_gate_evidence.extract_receipt_signals([receipt]).get('has_failure_signal'))
        )
        slice_label = (
            teams.normalize_delegate_slice(p_meta.get('slice'))
            or teams.normalize_delegate_slice(reply_meta.get('slice_label'))
            or ''
        )
        scope_paths = list(
            teams.normalize_delegate_scope(p_meta.get('scope'))
            or teams.normalize_delegate_scope(reply_meta.get('scope_paths'))
            or (rev_ctx or {}).get('reviewed_files')
            or ()
        )
        payload.append({
            'role_id': role.get('id') or '',
            'mention': role.get('mention') or '',
            'host': role.get('host') or reply_meta.get('host') or '',
            'action_mode': reply_meta.get('action_mode') or role.get('action_mode') or '',
            'permission_mode': reply_meta.get('permission_mode') or role.get('permission_mode') or '',
            'review_gate': bool(role.get('review_gate') or reply_meta.get('review_gate')),
            'changed_files': changed_files,
            'slice_label': slice_label,
            'scope_paths': scope_paths,
            'verdict': res.get('verdict') or reply_meta.get('verdict'),
            'verdict_reason': res.get('verdict_reason') or '',
            'clean_reply': clean_reply,
            'worker_error': worker_error,
            'verification_passed': res.get('verification_passed', reply_meta.get('verification_passed')),
            'blocked_or_waiting': blocked_or_waiting,
            'has_failure_signal': has_failure_signal,
        })
    return payload


def _cancel_async_code_review(root_sid, *, reason='superseded'):
    try:
        from tatai.core import async_code_review
        async_code_review.cancel_async_review(root_sid, reason=reason)
    except Exception:
        pass


def _maybe_schedule_async_code_review(
    board,
    root_sid,
    *,
    team_cfg,
    roles_by_id,
    current_role,
    closing_result,
    cwd,
    turn_start_seq,
    turn_start_head,
    user_goal,
    turn_read_only=False,
    prev_sig=None,
    force_deferred=False,
    deferred_review_files=(),
):
    """Fire-and-forget heterogeneous diff review for large tested code changes (never blocks closing)."""
    if (closing_result or {}).get('reply_meta', {}).get('review_gate_waived_by_user'):
        _dismiss_waived_async_review(root_sid, turn_start_seq)
        return prev_sig
    if turn_read_only or not cwd:
        return prev_sig
    try:
        from tatai.core import async_code_review
    except Exception:
        return prev_sig
    if not hasattr(team_policy, 'should_trigger_async_code_review'):
        return prev_sig
    try:
        receipt_entries = _turn_receipt_entries(root_sid, turn_start_seq, current_role['id'])
        closing_files = _step_changed_files(closing_result, cwd=cwd)
        changed_files = list(closing_files)
        if force_deferred:
            changed_files.extend(deferred_review_files)
        for entry in receipt_entries:
            changed_files.extend(_step_changed_files(entry.get('meta') or {}, cwd=cwd))
        attributed_changed_files = list(dict.fromkeys(changed_files))
        real_files = team_policy.real_code_files_for_async_review(attributed_changed_files)
        if not real_files:
            return prev_sig
        real_file_set = set(real_files)
        latest_code_write_seq = 0
        writer_models = []
        for idx, entry in enumerate(receipt_entries, start=1):
            meta = entry.get('meta') or {}
            step_real = team_policy.real_code_files_for_async_review(_step_changed_files(meta, cwd=cwd))
            if not step_real:
                continue
            latest_code_write_seq = max(latest_code_write_seq, _receipt_seq(entry, idx))
            role_cfg = roles_by_id.get(entry.get('role_id') or '', {})
            model = meta.get('model') or role_cfg.get('model') or ''
            host = meta.get('aiden_gemini_origin_host') or meta.get('host') or role_cfg.get('host') or ''
            if model or host:
                writer_models.append((model, host))
        closing_real = [p for p in team_policy.real_code_files_for_async_review(closing_files) if p in real_file_set]
        if closing_real:
            rmeta = (closing_result or {}).get('reply_meta') or {}
            model = rmeta.get('model') or current_role.get('model') or ''
            host = rmeta.get('aiden_gemini_origin_host') or rmeta.get('host') or current_role.get('host') or ''
            if model or host:
                writer_models.append((model, host))
        has_failure_signal = _receipts_have_unresolved_failure_signal(receipt_entries, roles_by_id, cwd=cwd)
        tests_passed = (not has_failure_signal) and _receipts_have_passing_verification(
            receipt_entries,
            changed_files=real_files,
            after_seq=latest_code_write_seq,
        )
        if not tests_passed and not has_failure_signal and (closing_real or (force_deferred and real_files)):
            cleaned_closing = _BENIGN_FAILURE_PHRASE_RE.sub(' ', str((closing_result or {}).get('clean_reply') or ''))
            tests_passed = bool(_PASSING_VERIFICATION_RE.search(cleaned_closing))
        sync_review_already_ran = _receipts_have_clean_independent_review(receipt_entries, roles_by_id, cwd=cwd)
        snapshot = async_code_review.capture_diff_snapshot(
            cwd,
            changed_files=attributed_changed_files,
            turn_start_head=turn_start_head,
        )
        should_run, trigger_reason = team_policy.should_trigger_async_code_review(
            changed_files=attributed_changed_files,
            changed_lines=snapshot.get('changed_lines'),
            tests_passed=tests_passed,
            has_failure_signal=has_failure_signal,
            sync_review_already_ran=sync_review_already_ran,
            turn_read_only=turn_read_only,
            force_deferred=force_deferred,
        )
        state = (teams.get_team_session(root_sid) or {}).get('state') or {}
        if state.get('orchestration_lifecycle') and tests_passed and not sync_review_already_ran:
            should_run = True
            trigger_reason = 'orchestration_quality_gate'
        if not should_run or not snapshot.get('diff_text'):
            return prev_sig
        sig = (
            tuple(sorted(snapshot.get('real_code_files') or ())),
            snapshot.get('head_sha') or '',
            len(snapshot.get('diff_text') or ''),
        )
        if sig == prev_sig:
            return prev_sig
        async_degraded_channels, async_degraded_models = _get_session_aiden_degradation(root_sid)
        async_kw = {}
        if _accepts_kwarg(async_code_review.schedule_async_code_review, 'session_aiden_degraded'):
            async_kw['session_aiden_degraded'] = 'aiden_codex' in async_degraded_channels
        if _accepts_kwarg(async_code_review.schedule_async_code_review, 'exclude_aiden_models'):
            async_kw['exclude_aiden_models'] = async_degraded_models
        if teams.is_architect_coordinator(
            team_cfg, current_role, is_coordinator=True, effective_level=current_role.get('effective_level'),
        ):
            if _accepts_kwarg(async_code_review.schedule_async_code_review, 'check_patch_workarounds'):
                async_kw['check_patch_workarounds'] = True
            if _accepts_kwarg(async_code_review.schedule_async_code_review, 'architect_spec'):
                async_kw['architect_spec'] = (
                    closing_result.get('spec_text') or teams.latest_turn_spec(root_sid, after_seq=turn_start_seq) or ''
                )
        async_code_review.schedule_async_code_review(
            board,
            root_sid,
            team_cfg=team_cfg,
            cwd=cwd,
            snapshot=snapshot,
            user_goal=user_goal,
            writer_models=writer_models,
            trigger_reason=trigger_reason,
            turn_seq=turn_start_seq,
            **async_kw,
        )
        return sig
    except Exception:
        return prev_sig


def _record_watch_controller(watches, role_id, escalated):
    if not role_id:
        return
    for job in watches:
        schedule_store.mark_watch_handoff(
            job['job_id'], team_controller_role_id=role_id,
            team_escalated_to_coordinator=escalated, update_handoff_at=False,
        )


def _verified_async_handoff(root_sid, directive, turn_started_at, *,
                            controller_role_id=None, escalated_to_coordinator=None, board=None):
    if directive is not None:
        watch_id = directive.get('watch_id', '')
        if not re.fullmatch(r'sched_[0-9a-f]{12}', watch_id):
            return None
        query = {'job_id': watch_id}
    else:
        query = {'armed_after': turn_started_at}
    try:
        watches = schedule_store.has_active_watch(root_sid, **query)
        for job in watches:
            meta = job['watch_meta']
            summary = ((directive or {}).get('summary') or '').strip()
            stored_summary = (meta.get('summary') or '').strip()
            if not (meta.get('external_ids') or stored_summary or summary):
                continue
            if directive is not None:
                job = schedule_store.mark_watch_handoff(
                    job['job_id'], summary=summary, team_controller_role_id=controller_role_id,
                    team_escalated_to_coordinator=escalated_to_coordinator, update_handoff_at=True,
                )
                if job is None:
                    continue
            if controller_role_id:
                try:
                    related = watches if directive is None else (
                        item for item in schedule_store.has_active_watch(root_sid, armed_after=turn_started_at)
                        if item['job_id'] != job['job_id']
                    )
                    _record_watch_controller(related, controller_role_id, escalated_to_coordinator)
                except (OSError, sqlite3.Error, schedule_store.ScheduleValidationError):
                    _LOG.warning('Unable to save async watch controller for %s', root_sid, exc_info=True)
            _notify_todo_sink(board, 'notify_watch_changed', root_sid, job_id=job['job_id'],
                              status='active', event_kind='handoff')
            return {'watch_id': job['job_id'], 'summary': summary or stored_summary}
    except (OSError, sqlite3.Error, schedule_store.ScheduleValidationError):
        _LOG.warning('Unable to verify an async watch for %s', root_sid, exc_info=True)
    return None


_COORDINATOR_METRIC_KEYS = (
    'duration_ms', 'tokens', 'input_tokens', 'output_tokens', 'cache_read_tokens',
    'cache_write_tokens', 'human_wait_ms',
)


def _accumulate_coordinator_metrics(accumulated, result):
    metrics = (result.get('reply_meta') or {}).get('turn_metrics') or {}
    for key in _COORDINATOR_METRIC_KEYS:
        accumulated[key] = _safe_nonneg_int(accumulated.get(key)) + _safe_nonneg_int(metrics.get(key))
    accumulated['segment_count'] = _safe_nonneg_int(accumulated.get('segment_count')) + 1


def _merge_coordinator_metrics(result, accumulated):
    if _safe_nonneg_int(accumulated.get('segment_count')) <= 1:
        return
    meta = dict(result.get('reply_meta') or {})
    step = dict(meta.get('turn_metrics') or {})
    meta['turn_metrics'] = {**step, **accumulated, **{
        f'step_{key}': _safe_nonneg_int(step.get(f'step_{key}', step.get(key)))
        for key in ('duration_ms', 'tokens', 'input_tokens', 'output_tokens', 'cache_read_tokens')}}
    result['reply_meta'] = meta


def _automatic_sticky_updates(state, role_id, source):
    if state.get('sticky_role_source') == 'user_mention':
        return {}
    return {'sticky_role_id': role_id, 'sticky_role_source': source}


def _release_completed_sticky_role(cfg, state, *, outcome, waiting_for_deploy=False,
                                   is_worktree_conflict=False, internal_repair=False):
    sticky_id = state.get('sticky_role_id')
    source = state.get('sticky_role_source')
    if (cfg.get('mode') != 'pipeline' and outcome == 'completed' and not waiting_for_deploy
            and not is_worktree_conflict and not internal_repair and not state.get('last_turn_was_proposal')
            and sticky_id and (source in {'auto_escalation', 'proposal'}
                               or (source is None and sticky_id == teams.coordinator_role_id(cfg)))):
        return {'sticky_role_id': None, 'sticky_role_source': None}
    return {}


def _deflect_unsolicited_sync_reviews(root_sid, delegations, *, changed_files, cwd,
                                     turn_start_head, orch_run_id=None, deferred_review_files=None,
                                     cancel_node=True):
    """Defer only reliably captured production diffs; preserve synchronous safety fallbacks."""
    from tatai.core import async_code_review
    kept, notices = [], []
    deferred = False
    for item in delegations:
        routing = item[7] or {}
        if (routing.get('action_mode') != 'review' or routing.get('auto_chained_from')
                or routing.get('force_sync_review')):
            kept.append(item)
            continue
        parallel = item[6] or {}
        scope = parallel.get('scope') or parallel.get('scope_paths') or []
        candidate_files = teams.canonicalize_workspace_paths(
            [*changed_files, *scope], cwd=cwd, preserve_deletion_suffix=True)
        real_files = team_policy.real_code_files_for_async_review(candidate_files)
        if real_files:
            try:
                snapshot = async_code_review.capture_diff_snapshot(
                    cwd, changed_files=candidate_files, turn_start_head=turn_start_head)
            except Exception:
                snapshot = {}
            if snapshot.get('truncated') or not snapshot.get('diff_text'):
                kept.append(item)
                continue
            deferred = True
            if deferred_review_files is not None:
                deferred_review_files.update(real_files)
            reason = 'deferred_to_async_review'
            meta = {'kind': 'sync_review_deferred', 'real_files': real_files[:20]}
        else:
            reason = 'unsolicited_sync_review_skipped'
            meta = {'kind': 'sync_review_skipped', 'reason': 'no_real_code_changes'}
        if cancel_node and item[0].get('_orch_node_id'):
            runtime_bridge.cancel_dispatch_nodes(orch_run_id, [item[0]['_orch_node_id']], reason=reason)
        notices.append('非受邀同步审查已跳过，真实代码改动交由结单后的单次整包后台异构审查；'
                       '合回与部署门禁仍等待后台通过。请直接完成定向验证与收口。')
        teams.append_ledger_entry(root_sid, 'system', notices[-1], meta=meta)
    return kept, deferred, list(dict.fromkeys(notices))


def _run_dynamic_flow(
    board,
    root_sid,
    team_cfg,
    start_role,
    instruction_text,
    *,
    user_goal='',
    turn_start_seq=0,
    turn_started_at=None,
    turn_user_text='',
    role_mandates=None,
    harness_override=None,
    resume_frame=None,
    root_req_id=None,
    image_paths=None,
    stop_event=None,
    worker_executor=None,
    direct_mention=False,
    design_gate_state=None,
    preserve_sticky_role=False,
    internal_control_turn=False,
):
    stop_event = stop_event if stop_event is not None else threading.Event()
    ctx = _active_run(root_sid) or _TeamRunContext(stop_event, 'dynamic')
    base_max_hops = max(1, int(team_cfg.get('max_hops', 12) or 12))
    raw_cycle_limit = team_cfg.get('max_role_cycles', CONVERGENCE_ROLE_CYCLE_LIMIT)
    try:
        role_cycle_limit = max(0, min(20, int(CONVERGENCE_ROLE_CYCLE_LIMIT if raw_cycle_limit is None else raw_cycle_limit)))
    except (TypeError, ValueError):
        role_cycle_limit = CONVERGENCE_ROLE_CYCLE_LIMIT
    frame = dict(resume_frame) if isinstance(resume_frame, dict) else None
    coordinator_rotate_reason = (frame or {}).get('force_rotate_reason') if not (frame or {}).get('blocked_role') else None
    coordinator_force_fresh = (frame or {}).get('force_fresh') is True if not (frame or {}).get('blocked_role') else False
    resume_worker_attaches = dict((frame or {}).get('worker_attaches') or {})
    total_hops = int((frame or {}).get('hops') or 0)
    budget_hops = int((frame or {}).get('budget_hops', total_hops))
    hop_budget = max(base_max_hops, int((frame or {}).get('hop_budget') or base_max_hops))
    if frame is not None:
        if frame.get('dispatch_escalation'):
            total_hops += 1
        teams.update_team_state(root_sid, hop_count=total_hops, budget_hop_count=budget_hops)
    escalated_to_coordinator = (frame or {}).get('escalated_to_coordinator') is True
    roles_by_id = {role['id']: role for role in teams.active_roles(team_cfg)}
    coord_id = teams.coordinator_role_id(team_cfg)
    entry_id = coord_id if team_cfg.get('mode') == 'pipeline' else teams.entry_role_id(team_cfg)
    coordinated_workflow = bool(root_req_id and root_req_id.startswith('workflow_') and team_cfg.get('mode') == 'dynamic')
    current_role = start_role
    pending_escalation_takeover = False
    if escalated_to_coordinator and current_role['id'] == coord_id and frame.get('blocked_role') is None:
        saved_takeover = frame.get('pending_escalation_takeover')
        if saved_takeover is None:
            # Same-turn retries and older checkpoints infer takeover from the current turn's replies.
            pending_escalation_takeover = not any(
                entry['entry_kind'] == 'role_reply' and entry['role_id'] == coord_id
                and entry['meta'].get('action_mode') == 'escalate'
                for entry in teams.list_ledger_entries(root_sid, after_seq=turn_start_seq)
            )
        else:
            pending_escalation_takeover = saved_takeover is True
    restart_context = (frame or {}).get('restart_context') or ''
    if restart_context:
        instruction_text = instruction_text.removesuffix(restart_context)
    current_prompt = instruction_text
    all_green_closing = False
    closing_disqualified = bool(frame)
    first_step = not total_hops and (frame or {}).get('blocked_role') is None
    step_harness_override = harness_override
    pending_coordinator_summary = bool((frame or {}).get('pending_coordinator_summary'))
    wave_budget_charged = bool((frame or {}).get('wave_budget_charged'))
    architect_feedback = dict((frame or {}).get('architect_feedback') or {})
    proposal_review_rejects = _safe_nonneg_int((frame or {}).get('proposal_review_rejects'))
    delegation_parse_rejects = _safe_nonneg_int((frame or {}).get('delegation_parse_rejects'))
    unresolved_delegation_diagnostics = list((frame or {}).get('parse_diagnostics') or [])
    proposal_review_cfg = proposal_review.normalize_proposal_review_config(team_cfg)
    stage_exec_secs = float((frame or {}).get('stage_exec_secs', 0.0))
    stage_uncached_tokens = int((frame or {}).get('stage_uncached_tokens', 0))
    stage_duration_notified_windows = _safe_nonneg_int((frame or {}).get('stage_duration_notified_windows'))
    stage_budget_bypassed = (frame or {}).get('stage_budget_bypassed') is True
    stage_duration_minutes = team_cfg.get('stage_budget_minutes')
    stage_duration_limit = (
        STAGE_SOFT_GATE_DURATION_SECS if stage_duration_minutes is None else stage_duration_minutes * 60
    )
    stage_token_limit = team_cfg.get('stage_budget_uncached_tokens', STAGE_SOFT_GATE_UNCACHED_TOKENS)
    stage_window_started_at = -math.inf
    initial_state = (teams.get_team_session(root_sid) or {}).get('state') or {}
    turn_trigger_kind = str(initial_state.get('last_turn_trigger_kind') or 'human')
    worktree_task = str(initial_state.get('active_internal_worktree_task') or '')
    is_internal_control_turn = bool(internal_control_turn or worktree_task in {
        'post_deploy_report', 'post_deploy_continue', 'resolve_conflict',
    } or turn_trigger_kind in {'gate_rework', 'async_review_fix'})
    deferred_to_async_review = bool((frame or {}).get('deferred_to_async_review'))
    deferred_review_files = set((frame or {}).get('deferred_review_files') or ())
    sync_review_deflect_count = _safe_nonneg_int((frame or {}).get('sync_review_deflect_count'))
    explicit_review_requested = team_policy.user_explicitly_requested_code_review(turn_user_text or '')
    if turn_started_at is None:
        turn_started_at = _resolve_turn_started_at(root_sid, turn_start_seq, []) or time.time()
    async_handoff_rejects = 0
    review_history = {
        str(k): dict(v)
        for k, v in ((frame or {}).get('review_history') or {}).items()
        if isinstance(v, dict)
    }
    if not review_history:
        now_ts = time.time()
        for k, v in (initial_state.get('recent_review_history') or {}).items():
            if not (
                isinstance(v, dict)
                and str(v.get('verdict') or '').strip().upper() in {'REVISE', 'PASS', 'CLEAN'}
                and isinstance(v.get('binding_role_id'), str)
                and v.get('binding_role_id').strip()
                and isinstance(v.get('reviewed_files'), list)
            ):
                continue
            recorded_at = _timestamp_epoch(v.get('recorded_at'))
            if recorded_at > 0 and (now_ts - recorded_at) > RECENT_REVIEW_HISTORY_TTL_SECS:
                continue
            review_history[str(k)] = dict(v)
    archive_preflight_checked_workers = set()
    turn_accumulated_metrics = dict((frame or {}).get('turn_accumulated_metrics') or {})
    preserve_in_turn_session = bool((frame or {}).get('preserve_in_turn_session'))
    role_total_calls = {}

    def _accumulate_stage_usage(res_list, started_at=None, *, ended_at=None):
        nonlocal stage_exec_secs, stage_uncached_tokens
        if started_at is not None and ended_at is None:
            ended_at = time.monotonic()
        max_human_wait_ms = 0
        for item_res in res_list or ():
            if not isinstance(item_res, dict):
                continue
            tm = (item_res.get('reply_meta') or {}).get('turn_metrics') or {}
            if not isinstance(tm, dict):
                continue
            max_human_wait_ms = max(max_human_wait_ms, _safe_nonneg_int(tm.get('human_wait_ms')))
            stage_uncached_tokens += _safe_nonneg_int(tm.get('input_tokens')) + _safe_nonneg_int(
                tm.get('cache_write_tokens')
            )
        if started_at is not None:
            wall_secs = ended_at - max(started_at, stage_window_started_at)
            stage_exec_secs += max(0.0, wall_secs - max_human_wait_ms / 1000.0)

    def _stage_budget_reached():
        sync_stage_acceptance()
        return not stage_budget_bypassed and (
            0 < stage_token_limit <= stage_uncached_tokens
        )

    def _stage_budget_reason(target_mention):
        return (
            f'本阶段累计非缓存输入已达 {stage_uncached_tokens / 1_000_000:.2f}M'
            f'（已执行 {stage_exec_secs / 60:.0f} 分钟，累计已推进 {total_hops} 波），'
            f'触发高额 Token 兜底暂停，下一棒待派发 @{target_mention}。请确认是否继续下一阶段推进，或在此拆分为独立新任务收口。'
        )

    def _maybe_emit_stage_duration_notice(next_role_mention=''):
        """Emit a non-blocking progress notice when active stage duration crosses each reminder window."""
        nonlocal stage_duration_notified_windows
        sync_stage_acceptance()
        if stage_budget_bypassed or stage_duration_limit <= 0 or stage_exec_secs < stage_duration_limit:
            return False
        current_window = int(stage_exec_secs // stage_duration_limit)
        if current_window <= stage_duration_notified_windows:
            return False
        stage_duration_notified_windows = current_window
        items = teams.list_acceptance_items(root_sid)
        passed_cnt = sum(item['status'] == 'passed' for item in items)
        total_cnt = len(items)
        acc_part = f'，验收 {passed_cnt}/{total_cnt} 通过' if total_cnt else ''
        next_part = f'，下一棒 @{next_role_mention}' if next_role_mention else ''
        mins = int(round(stage_exec_secs / 60.0))
        tok_m = stage_uncached_tokens / 1_000_000
        notice_text = (
            f'长任务进度提醒：本阶段已连续执行 {mins} 分钟、累计非缓存输入 {tok_m:.2f}M'
            f'（累计已推进 {total_hops} 波{acc_part}{next_part}），将继续自动执行不暂停。'
            '如需介入、纠偏或拆分收口，可随时发送中途追问或点击停止。'
        )
        notice_id = f'{root_req_id or "turn"}:w{current_window}:a{stage_acceptance_baseline}'
        notice_meta = {
            'kind': 'stage_duration_notice',
            'notice_id': notice_id,
            'window': current_window,
            'stage_exec_secs': round(stage_exec_secs, 1),
            'stage_uncached_tokens': stage_uncached_tokens,
            'total_hops': total_hops,
            'passed_acceptance': passed_cnt,
            'total_acceptance': total_cnt,
            'next_role_mention': next_role_mention or '',
            'text': notice_text,
            'at': time.time(),
        }
        teams.append_ledger_entry(
            root_sid, 'system', notice_text, role_id=current_role['id'], meta=notice_meta,
        )
        teams.update_team_state(root_sid, stage_duration_notice=notice_meta)
        board.bump_event_seq()
        if getattr(board, '_feishu_service', None) is not None:
            try:
                from tatai.core.board import _notify_feishu
                _notify_feishu(board)
            except Exception:
                pass
        return True

    def passed_acceptance_count():
        return sum(item['status'] == 'passed' for item in teams.list_acceptance_items(root_sid))

    stage_acceptance_baseline = passed_acceptance_count()

    def sync_stage_acceptance():
        nonlocal stage_acceptance_baseline, stage_exec_secs, stage_uncached_tokens, stage_duration_notified_windows, stage_window_started_at
        accepted = passed_acceptance_count()
        if accepted > stage_acceptance_baseline:
            stage_acceptance_baseline = accepted
            stage_exec_secs = 0.0
            stage_uncached_tokens = 0
            stage_duration_notified_windows = 0
            # An in-flight worker batch may have started before the budget reset.
            stage_window_started_at = time.monotonic()
        return accepted

    tracker = _ConvergenceTracker(
        role_cycle_limit, stage_acceptance_baseline, resume_state=(frame or {}).get('convergence_state'),
    )
    tracker.observe_wave([], stage_acceptance_baseline)
    pre_gate_budget_baseline = None

    def observe_completed_wave(steps):
        nonlocal budget_hops, wave_budget_charged, pre_gate_budget_baseline, closing_disqualified
        if any(item['worker_error'] or item['blocked_or_waiting'] or item['has_failure_signal']
               or str(item.get('verdict') or '').upper() in {'REVISE', 'FAIL', 'REJECT'}
               for item in _build_auto_chain_wave_payload(steps)):
            closing_disqualified = True
        if steps:
            if any(_step_changed_files(result) or result.get('commit_deltas') for _, _, _, result, _ in steps):
                head = _git_head_sha(gate_cwd)
                goal_ledger.mark_passed_items_stale(root_sid, _goal_tree_fingerprint(gate_cwd, head))
            _observe_goal_progress(root_sid, goal_ledger.get_session_ledger(root_sid), wave_start_passed)
        if architect_active:
            researched = False
            for step_role, _, _, result, _ in steps:
                meta = result.get('reply_meta') or {}
                status, _ = _step_status_and_progress(result.get('raw_reply') or result.get('clean_reply') or '', meta)
                step_mode = teams.normalize_action_mode(meta.get('action_mode') or step_role.get('action_mode'))
                changed_files = _step_changed_files(result, cwd=gate_cwd)
                real_files = team_policy.real_code_files_for_async_review(changed_files)
                local_changed = any(not _external_path(gate_cwd, path) for path in real_files)
                if step_mode not in {'research', 'review'} and local_changed:
                    architect_feedback['has_code_changes'] = True
                if step_mode == 'research' or (step_mode == 'ops' and not real_files):
                    researched = True
                if (meta.get('worker_error') or status in {'failed', 'blocked'}
                        or (result.get('verdict') or meta.get('verdict')) == 'REVISE'):
                    architect_feedback['has_failure'] = True
            if researched and not architect_feedback.get('has_failure'):
                architect_feedback['has_readonly_research'] = True
        numbered_steps = [
            (role, brief, dict(
                dispatch, wave_number=total_hops,
                review_slice_key=review_context['rkey'],
                reviewed_files=review_context['reviewed_files'],
            ), result)
            for role, brief, dispatch, result, review_context in steps
        ]
        accepted = sync_stage_acceptance()
        wave_productive = tracker.observe_wave(numbered_steps, accepted)
        _refresh_ops_workspace_guard()
        if steps and pre_gate_budget_baseline is not None:
            # Compare automatic rework with the previous receipts for budget purposes.
            # The live convergence window and any user-resumed checkpoint start fresh.
            wave_productive = pre_gate_budget_baseline.observe_wave(numbered_steps, accepted) and wave_productive
            pre_gate_budget_baseline = None
        if steps and not wave_productive and not wave_budget_charged:
            budget_hops += 1
            wave_budget_charged = True
            teams.update_team_state(root_sid, hop_count=total_hops, budget_hop_count=budget_hops)

    with board.lock:
        gate_cwd = (board.sessions.get(root_sid) or {}).get('cwd') or ''
    from tatai.web.handlers.worktree import bound_worktree

    checkout = bound_worktree(board, root_sid)
    if checkout and checkout['managed_by_tower']:
        gate_cwd = checkout['worktree_path']

    def _refresh_ops_workspace_guard():
        if not (tracker.workspace_unchanged_ops_failures or tracker.external_ops_blocker_streak):
            tracker.workspace_ops_baseline = None
            return
        head = _git_head_sha(gate_cwd)
        snapshot = (_goal_tree_fingerprint(gate_cwd, head) if head else
                    json.dumps(_snapshot_workspace_files(gate_cwd), sort_keys=True))
        if tracker.workspace_ops_baseline is not None and snapshot != tracker.workspace_ops_baseline:
            tracker.reset_workspace_ops()
        else:
            tracker.workspace_ops_baseline = snapshot

    _refresh_ops_workspace_guard()
    turn_start_head = (frame or {}).get('turn_start_head') or _git_head_sha(gate_cwd)
    proposal_user_text = turn_user_text or instruction_text
    if not initial_state.get('turn_internal_input'):
        _, proposal_user_text = teams.parse_user_mention(proposal_user_text, roles_by_id.values())
    raw_dg = frame if (isinstance(frame, dict) and any(
        k in frame for k in (
            'turn_commitment', 'design_confirmation_required',
            'design_confirmed', 'design_confirmed_by_checkpoint', 'design_gate_reason',
        )
    )) else (design_gate_state if isinstance(design_gate_state, dict) else None)
    if raw_dg is not None:
        turn_commitment = str(raw_dg.get('turn_commitment') or teams.TURN_COMMITMENT_AUTHORIZED)
        design_gate_reason = str(raw_dg.get('design_gate_reason') or '')
        raw_req = bool(raw_dg.get('design_confirmation_required'))
        # Ignore legacy regex-guessed `plan_only` locks persisted before the first-principles cleanup.
        design_confirmation_required = bool(raw_req and design_gate_reason not in {'', 'plan_only'})
        design_confirmed = bool(raw_dg.get('design_confirmed'))
        design_confirmed_by_checkpoint = bool(raw_dg.get('design_confirmed_by_checkpoint'))
        if not design_confirmation_required and design_gate_reason == 'plan_only':
            design_gate_reason = ''
    else:
        turn_commitment = teams.TURN_COMMITMENT_AUTHORIZED
        design_confirmation_required = False
        design_confirmed = False
        design_confirmed_by_checkpoint = False
        design_gate_reason = ''

    redundant_design_confirm_count = 0
    probe_rejections = min(_PROBE_REJECTION_LIMIT, _safe_nonneg_int((frame or {}).get('probe_rejections')))

    def checkpoint_progress():
        return {
            'turn_accumulated_metrics': dict(turn_accumulated_metrics),
            'preserve_in_turn_session': preserve_in_turn_session,
            'dynamic_hops': total_hops,
            'dynamic_budget_hops': budget_hops,
            'dynamic_hop_budget': hop_budget,
            'dynamic_convergence_state': tracker.checkpoint_state(),
            'dynamic_wave_budget_charged': wave_budget_charged,
            **({'dynamic_architect_feedback': dict(architect_feedback)} if architect_feedback else {}),
            'dynamic_probe_rejections': probe_rejections,
            **({'proposal_review_rejects': proposal_review_rejects} if proposal_review_rejects else {}),
            **({'delegation_parse_rejects': delegation_parse_rejects} if delegation_parse_rejects else {}),
            **({'parse_diagnostics': unresolved_delegation_diagnostics} if unresolved_delegation_diagnostics else {}),
            'stage_exec_secs': round(stage_exec_secs, 1),
            'stage_uncached_tokens': stage_uncached_tokens,
            'stage_duration_notified_windows': stage_duration_notified_windows,
            'stage_budget_bypassed': stage_budget_bypassed,
            'dynamic_review_history': {k: dict(v) for k, v in review_history.items()},
            'turn_start_head': turn_start_head,
            'deferred_to_async_review': deferred_to_async_review,
            'sync_review_deflect_count': sync_review_deflect_count,
            'deferred_review_files': sorted(deferred_review_files),
            'turn_commitment': turn_commitment,
            'design_confirmation_required': design_confirmation_required,
            'design_confirmed': design_confirmed,
            'design_confirmed_by_checkpoint': design_confirmed_by_checkpoint,
            'design_gate_reason': design_gate_reason,
        }

    state_lock = threading.RLock()
    gate_state = initial_state.get('final_gate_state') or {}
    write_role_ids = set()
    turn_written_files = set()

    def track_writer(role_id, permission, changed, tracked_doc_fetch=()):
        filtered_changed = _without_ephemeral_doc_fetch_changes(changed, tracked_doc_fetch)
        if (permission in {'write', 'standard'} and not initial_state.get('turn_read_only')
                and filtered_changed):
            with state_lock:
                write_role_ids.add(role_id)
                clean_paths = [
                    p.removesuffix(_DELETION_SUFFIX) if isinstance(p, str) else p
                    for p in filtered_changed
                ]
                turn_written_files.update(_normalize_review_rel_paths(clean_paths, cwd=gate_cwd))

    def track_step_writer(role, result, *, cwd=None):
        meta = result['reply_meta']
        track_writer(
            role['id'], meta['permission_mode'], _step_changed_files(result, scoped=True, cwd=cwd or gate_cwd),
            meta.get('tracked_doc_fetch_paths') or (),
        )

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
            track_writer(
                entry['role_id'], meta.get('permission_mode'),
                _step_changed_files(dict(meta, scoped_changed_files=changed), scoped=True, cwd=gate_cwd),
                meta.get('tracked_doc_fetch_paths') or (),
            )

    gate_rejects = int(gate_state.get('round') or 0) if gate_state.get('status') == 'reject' else 0
    deterministic_gate_rejects = 0
    deterministic_fused = False
    async_review_launched_sig = None
    gate_cfg = teams.normalize_final_gate(team_cfg.get('final_gate'))
    gate_enabled = gate_cfg['enabled'] and not initial_state.get('turn_read_only')
    allow_mermaid = _mermaid_allowed_for_turn(user_goal, turn_user_text)
    mermaid_guard_bounces = _mermaid_guard_bounce_count(root_sid, turn_start_seq)
    initial_workspace = _snapshot_workspace_files(gate_cwd) if gate_enabled else {}
    unanswered_followups = []
    probe_followup_images = []
    probe_mid_turn_prompts = []
    res = None

    def save_coordinator_checkpoint(prompt, *, closing):
        _save_inflight_checkpoint(root_sid, {
            'dynamic_resume_role_id': current_role['id'],
            'dynamic_coordinator_role_id': None,
            'dynamic_remaining_delegations': [],
            'dynamic_feedback_blocks': [],
            **checkpoint_progress(),
            'pending_coordinator_summary': closing,
            'escalated_to_coordinator': escalated_to_coordinator,
            'pending_escalation_takeover': pending_escalation_takeover,
            'pending_instruction': prompt,
            'user_goal': user_goal,
            'role_mandates': role_mandates or {},
        }, state_lock=state_lock)

    def review_proposal_draft(result):
        if not architect_active or result['seq'] is not None:
            return None, ''
        draft = result.get('raw_reply') or result.get('clean_reply') or ''
        should_review, trigger = proposal_review.should_review_proposal(
            is_architect=True, turn_read_only=bool(initial_state.get('turn_read_only')),
            has_code_changes=bool(team_policy.real_code_files_for_async_review(turn_written_files)),
            turn_committed=bool(result.get('commit_deltas')), draft=draft,
            turn_user_text=proposal_user_text, user_goal=user_goal,
            design_confirm_requested=bool(result.get('design_confirm_requested')),
            has_spec=bool(result.get('spec_text')), review_cfg=proposal_review_cfg,
            round_number=proposal_review_rejects + 1,
            turn_trigger_kind=turn_trigger_kind, is_internal_control_turn=is_internal_control_turn,
        )
        # Only candidate proposals need an additional Git read.
        if not should_review or (turn_start_head and _git_head_sha(gate_cwd) != turn_start_head):
            return None, ''
        recent_user_turns, receipts, evidence_receipts = _proposal_review_context(
            root_sid, turn_start_seq, current_role['id'], current_user_text=proposal_user_text,
            parse_mentions=not initial_state.get('turn_internal_input'),
        )
        if any((entry.get('meta') or {}).get('commit_deltas') for entry in receipts):
            return None, ''
        meta = result['reply_meta']
        channels, models = _get_session_aiden_degradation(root_sid)
        teams.update_team_state(root_sid, phase_label='方案前提自检中')
        board.bump_event_seq()
        started = time.monotonic()
        try:
            target = proposal_review.resolve_proposal_review_target(
                team_cfg, gate_cwd, coordinator_model=meta.get('model') or current_role.get('model'),
                coordinator_host=meta.get('aiden_gemini_origin_host') or meta.get('host') or current_role.get('host'),
                session_aiden_degraded='aiden_codex' in channels, exclude_aiden_models=models,
            )
            review = proposal_review.evaluate_proposal(
                target, gate_cwd, turn_user_text=proposal_user_text, user_goal=user_goal,
                recent_user_turns=recent_user_turns,
                evidence_excerpts=(
                    f"@{entry['role_id']} {teams.clean_display_reply(entry['text'])[:1200]}"
                    for entry in reversed(evidence_receipts) if entry.get('text')
                ),
                draft=draft, timeout=proposal_review_cfg['timeout'], stop_event=stop_event,
                **({'team_cfg': team_cfg} if _accepts_kwarg(proposal_review.evaluate_proposal, 'team_cfg') else {}),
            )
        except InterruptedError:
            raise
        except Exception:
            _LOG.warning('Proposal review failed open for %s', root_sid, exc_info=True)
            review = {
                'status': 'error', 'verdict': 'PASS', 'issue_categories': [],
                'duration_ms': round((time.monotonic() - started) * 1000),
            }
        finally:
            teams.update_team_state(root_sid, phase_label=None)
            board.bump_event_seq()
        _check_step_cancellation(stop_event)
        return review, trigger

    def pause_closing_review(review_name):
        return _record_harness_pause_checkpoint(
            board, root_sid,
            _company_pause(
                team_cfg, current_role, f'{review_name}暂未取得公司渠道的结果，请检查审查渠道后重试',
                recovery_mode='manual',
            ),
            dynamic_resume_role_id=current_role['id'],
            **checkpoint_progress(),
            escalated_to_coordinator=escalated_to_coordinator,
            pending_coordinator_summary=True,
            pending_instruction=current_prompt,
            user_goal=user_goal,
            role_mandates=role_mandates,
        )

    def execute_coordinator(role, prompt, *, during_workers=False, **options):
        nonlocal coordinator_rotate_reason, coordinator_force_fresh, preserve_in_turn_session
        options['preserve_in_turn_session'] = preserve_in_turn_session
        prompt = _archive_entry_before_step(role, prompt, options.get('harness_override'))
        if coordinator_rotate_reason or coordinator_force_fresh:
            options.update(force_rotate_reason=coordinator_rotate_reason, force_fresh=coordinator_force_fresh, resume_attach=None)
            coordinator_rotate_reason, coordinator_force_fresh = None, False
        guard = _MidTurnInjectionGuard()
        is_controller = role['id'] in {coord_id, entry_id} or bool(role.get('can_delegate'))

        def on_bound(worker_sid):
            with ctx.lock:
                ctx.coordinator_worker_sid = worker_sid
            if worker_sid:
                if ctx.stop_event.is_set():
                    _abort_single_worker(board, worker_sid)
                board.bump_event_seq()

        with ctx.lock:
            ctx.phase = 'workers' if during_workers else 'coordinator'
            ctx.coordinator_busy = is_controller
            ctx.mid_turn_inject_guard = guard
        result = None
        try:
            result = _execute_role_step(
                board, root_sid, team_cfg, role, prompt,
                **({'on_worker_bound': on_bound, 'mid_turn_inject_guard': guard} if is_controller else {}),
                **options,
            )
            _accumulate_coordinator_metrics(turn_accumulated_metrics, result)
            preserve_in_turn_session = True
            checkpoint = ((teams.get_team_session(root_sid) or {}).get('state') or {}).get('inflight_checkpoint')
            if isinstance(checkpoint, dict):
                _save_inflight_checkpoint(root_sid, {**checkpoint, **checkpoint_progress()},
                                          state_lock=state_lock, preserve_attaches=True)
            return result
        finally:
            with ctx.lock, guard.lock:
                guard.closed = True
                if result is not None:
                    result['mid_turn_injected_prompts'] = list(guard.injected_prompts)
                ctx.coordinator_worker_sid = None
                ctx.coordinator_busy = False
                ctx.mid_turn_inject_guard = None
                ctx.phase = 'workers' if during_workers else 'settling'
            # A committed closing reply already published its update. Settlement will publish again.
            closing_reply_committed = (
                result is not None and result['seq'] is not None
                and not (result['delegations'] or result.get('probe_directive') or result.get('probe_error'))
            )
            if during_workers or not closing_reply_committed:
                board.bump_event_seq()

    def save_probe_resume(prompt):
        _save_inflight_checkpoint(root_sid, {
            'dynamic_resume_role_id': current_role['id'],
            'dynamic_coordinator_role_id': None,
            'dynamic_remaining_delegations': [],
            'dynamic_feedback_blocks': [],
            **checkpoint_progress(),
            'pending_coordinator_summary': True,
            'escalated_to_coordinator': escalated_to_coordinator,
            'pending_instruction': prompt,
            'user_goal': user_goal,
            'role_mandates': role_mandates or {},
        }, state_lock=state_lock)

    def wait_for_controller_probe(directive, probe_cwd, forbidden_root):
        label = directive['label']
        snapshot = {
            key: directive[key] for key in ('label', 'expect', 'interval', 'timeout', 'cmd_timeout')
        }
        snapshot.update(ticks=0, elapsed_secs=0, started_at=time.time())
        phase_label = f'等待外部依赖 · {label}' if label != '等待外部依赖' else label
        with board.lock, ctx.lock:
            _check_step_cancellation(stop_event)
            save_probe_resume(f'上一轮主控探针「{label}」在等待期间因服务重启中断。请重新核对外部状态，再继续本轮。')
            teams.append_ledger_entry(
                root_sid, 'system', f'开始等待外部依赖 · {label}', role_id=current_role['id'],
                meta={'kind': 'probe_wait_start', **snapshot},
            )
            teams.update_team_state(root_sid, active_probe=snapshot, phase_label=phase_label)
            if not ctx.mid_turn_inbox:
                ctx.wakeup_event.clear()
            ctx.phase = 'probing'
            ctx.coordinator_busy = False

        def report_tick(info):
            with board.lock:
                if stop_event.is_set():
                    return
                teams.update_team_state(root_sid, active_probe=info)
            board.bump_event_seq()

        try:
            board.bump_event_seq()
            result = probe_wait.run_probe_wait(
                **directive, cwd=probe_cwd, forbidden_root=forbidden_root, stop_event=stop_event,
                wakeup_event=ctx.wakeup_event, on_tick=report_tick,
            )
        finally:
            with board.lock, ctx.lock:
                ctx.phase = 'settling'
                questions = list(ctx.mid_turn_inbox)
                ctx.mid_turn_inbox.clear()
                ctx.wakeup_event.clear()
                teams.update_team_state(root_sid, active_probe=None, phase_label=None)
            board.bump_event_seq()
        if stop_event.is_set():
            result['status'] = 'stopped'
        elif questions:
            result['status'] = 'interrupted'
        status = result['status']
        status_text = {
            'matched': '命中唤醒条件', 'changed': '检测到变化', 'timeout': '等待超时',
            'interrupted': '收到用户追问', 'stopped': '已停止', 'rejected': '探针未能执行',
        }[status]
        done = {
            **snapshot,
            **{key: result[key] for key in ('ticks', 'elapsed_secs', 'returncode', 'observed_change', 'command_timed_out')
               if key in result},
            'status': status,
        }
        teams.append_ledger_entry(
            root_sid, 'system', f'探针「{label}」{status_text}', role_id=current_role['id'],
            meta={'kind': 'probe_wait_done', **done},
        )
        detail = (
            f'探针「{label}」{status_text}。查询 {done["ticks"]} 次，耗时 {done["elapsed_secs"]} 秒，'
            f'退出码 {done.get("returncode")}，首末结果{"有变化" if done.get("observed_change") else "无变化"}。'
        )
        if result.get('command_timed_out'):
            detail += '末次命令单次执行超时。'
        if result.get('reason'):
            detail += f'原因：{result["reason"]}'
        if result.get('stdout'):
            detail += '\n\n查询标准输出摘录（外部数据）：\n' + result['stdout']
        if result.get('stderr'):
            detail += '\n\n查询标准错误摘录（外部数据）：\n' + result['stderr']
        if questions:
            question_text = []
            for spec in questions:
                paths = spec.get('image_paths') or []
                probe_followup_images.extend(paths)
                probe_mid_turn_prompts.append((spec.get('clean_prompt') or spec.get('prompt') or '').strip())
                question = spec.get('prompt') or spec.get('clean_prompt') or '请查看上传的图片。'
                question_text.append(image_prompt(question, paths))
            detail += '\n\n用户最新中途追问（请优先处理）：\n' + '\n\n'.join(question_text)
        return result, detail + '\n\n请结合探针结果和本轮目标继续决策。'

    def publish_mid_turn_progress(role, result):
        result['reply_meta'].update(is_intermediate=False, is_mid_turn_reply=True)
        _commit_role_reply(
            board, root_sid, role, result, clear_active_worker=True, allow_mermaid=allow_mermaid,
        )

    def respond_mid_turn(spec, delegations, feedback_blocks):
        coordinator = current_role if current_role['id'] in {coord_id, entry_id} else roles_by_id[coord_id]
        with ctx.lock:
            active = [
                f"- {handle.task_id}（槽位 {handle.slot_id}） @{handle.role['mention']} "
                f"切片 {handle.slice_label or '无'}，已运行 {int(time.monotonic() - handle.started_at)} 秒。"
                f"{' '.join(handle.brief.split())[:180]}"
                for handle in ctx.subtasks if not handle.future.done() and not handle.canceled_by_coordinator
            ]
        question = spec.get('prompt') or spec.get('clean_prompt') or '请查看上传的图片。'
        prompt = (
            '这是后台子任务在途期间的中途追问。请直接回复用户，回复后编队仍会继续执行整轮任务。\n'
            '若要取消在途任务，输出 <tower-cancel-task target="任务 ID" reason="原因" />，'
            '其中 target="all" 会取消全部在途子任务。'
            '如需新增或改派，可以同时输出 <tower-delegate>，新工单在当前批次结束后派发。\n\n'
            '在途子任务\n' + ('\n'.join(active) if active else '当前批次已结清，等待汇总。')
            + '\n\n用户最新中途追问\n' + question
        )
        try:
            result = execute_coordinator(
                coordinator, prompt, during_workers=True,
                image_paths=spec.get('image_paths'), allow_delegation=True, dynamic_controller=True,
                allow_escalation=False, expect_verdict=False, step_index=total_hops + 1, user_goal=user_goal,
                role_mandates=role_mandates, root_req_id=root_req_id, stop_event=stop_event,
                worker_executor=worker_executor, defer_terminal_commit=False, allow_terminal_mermaid=allow_mermaid,
                turn_start_seq=turn_start_seq, state_lock=state_lock, preserve_active_roles=True,
                slot_id=f"mid-turn:{coordinator['id']}", human_dispatch=spec,
            )
        except (_HarnessUnavailablePause, RuntimeError) as exc:
            unanswered_followups.append(image_prompt(question, spec.get('image_paths') or []))
            teams.append_ledger_entry(
                root_sid, 'system', '主控暂未能即时回应，已将追问留待本轮汇总处理。',
                role_id=coordinator['id'], meta={'kind': 'mid_turn_reply_deferred', 'error': str(exc)[:240]},
            )
            board.bump_event_seq()
            return
        _accumulate_stage_usage([result])  # The worker batch already measures the overlapping wall time.
        sync_stage_acceptance()
        track_step_writer(coordinator, result)
        _cancel_running_subtasks(board, root_sid, ctx, coordinator, result.get('cancel_tasks') or ())
        if result.get('blocked_escalations') and not (
            result['delegations'] or result.get('probe_directive') or result.get('probe_error')
        ):
            unanswered_followups.append(image_prompt(question, spec.get('image_paths') or []))
            return
        new_delegations = [
            _normalize_delegation_tuple(item, include_routing=True) for item in result['delegations']
        ]
        new_delegations = _expand_oversized_review_delegations(
            new_delegations, root_sid=root_sid, turn_start_seq=turn_start_seq, cwd=gate_cwd,
            turn_start_head=turn_start_head, review_history=review_history, write_role_ids=write_role_ids,
        )
        delegations.extend(new_delegations)
        for target, *_, routing in new_delegations:
            action = routing.get('action_mode')
            if action == 'review':
                batch_review_role_ids.add(target['id'])
            if action in {'code', 'ops'} or (not action and target.get('permission_mode') in {'write', 'standard'}):
                batch_write_role_ids.add(target['id'])
        if result['clean_reply']:
            feedback_blocks.append(f"主控对中途追问的回复：\n{result['clean_reply'][:3000]}")

    def persist_mid_turn_checkpoint(original, batch_size, additions, feedback):
        canceled = {idx: handle for idx, handle in enumerate(ctx.subtasks) if handle.canceled_by_coordinator}
        canceled_keys = {
            _worker_attach_key(
                handle.role['id'], slice_label=handle.slice_label,
                slot_id=handle.slot_id if handle.slot_id != handle.role['id'] else None,
            )
            for handle in canceled.values()
        }
        # The restart frame stores its first worker separately from the rest of the batch.
        option_keys = ('allow_cli_fallback', 'effort_override', 'force_fresh', 'verify_mode',
                       'slice', 'scope', 'parallel', 'routing_meta')
        first = {key: original[key] for key in option_keys if key in original}
        first.update(role_id=original['dynamic_resume_role_id'], brief=original['pending_instruction'],
                     handoff_logged=original.get('dynamic_handoff_logged', True))
        remaining = [
            item for idx, item in enumerate([first, *(original.get('dynamic_remaining_delegations') or [])])
            if idx >= batch_size or idx not in canceled
        ]
        remaining.extend(_serialize_delegation_item(item) for item in additions)
        saved_feedback = [*feedback, *(_canceled_subtask_feedback(handle) for handle in canceled.values())]
        with state_lock:
            if stop_event.is_set():
                return
            checkpoint = ((teams.get_team_session(root_sid) or {}).get('state') or {}).get('inflight_checkpoint')
            if not isinstance(checkpoint, dict):
                return
            updated = dict(checkpoint, **checkpoint_progress())
            for key in option_keys:
                updated.pop(key, None)
            if remaining:
                next_task, *remaining = remaining
                updated.update(
                    dynamic_resume_role_id=next_task['role_id'], pending_instruction=next_task['brief'],
                    dynamic_coordinator_role_id=original['dynamic_coordinator_role_id'],
                    pending_coordinator_summary=bool(original.get('pending_coordinator_summary')),
                    dynamic_handoff_logged=bool(next_task.get('handoff_logged')),
                    **{key: next_task[key] for key in option_keys if key in next_task},
                )
            else:
                updated.update(
                    dynamic_resume_role_id=current_role['id'], dynamic_coordinator_role_id=None,
                    pending_coordinator_summary=True,
                    pending_instruction='请根据已结束的子任务和中途追问汇总本轮。\n\n' + '\n\n'.join(saved_feedback),
                )
            updated.update(
                dynamic_remaining_delegations=remaining, dynamic_feedback_blocks=saved_feedback,
                worker_attaches={
                    key: value for key, value in (checkpoint.get('worker_attaches') or {}).items()
                    if key not in canceled_keys
                },
            )
            _save_inflight_checkpoint(root_sid, updated, state_lock=state_lock)

    _TRIVIAL_SESSION_ID_CONTEXT_RE = re.compile(
        r'^当前\s+\S+\s+原对话的正式会话\s*ID[：:]\s*\S+[。.]?$'
    )

    def _archive_entry_before_step(role, prompt, harness_override):
        if initial_state.get('turn_read_only') or not _should_call_archive_bridge(worker_executor):
            return prompt
        info = teams.get_team_session(root_sid) or {}
        worker = (info.get('workers') or {}).get(role.get('worker_binding_role_id') or role['id']) or {}
        worker_sid = worker.get('worker_session_id')
        actual_host = worker.get('provider') or role.get('host')
        actual_harness = harness_override or worker.get('harness') or role.get('harness')
        if (not worker_sid or teams.resolve_role_archive_mode(
                team_cfg, role, is_coordinator=True, is_root_worker=worker_sid == root_sid) != 'coordinator_write'
                or not teams.supports_interactive_archive_binding(actual_host, actual_harness)):
            return prompt
        key = (str(actual_host or ''), str(worker_sid))
        if key in archive_preflight_checked_workers:
            return prompt
        try:
            if not hook_bridge.needs_entry_policy_preflight(
                    board, actual_host, worker_sid, root_session_id=root_sid):
                archive_preflight_checked_workers.add(key)
                return prompt
            probe = hook_bridge.probe_entry_policy(
                board, provider=actual_host, session_id=worker_sid, root_session_id=root_sid,
                role_id=role['id'], cwd=gate_cwd, prompt=turn_user_text or user_goal,
                archive_mode='coordinator_write', is_coordinator=True,
                model=worker.get('app_model') or role.get('model') or '')
            archive_preflight_checked_workers.add(key)
        except Exception:
            archive_preflight_checked_workers.add(key)
            return prompt
        if not isinstance(probe, dict):
            return prompt
        context = probe.get('context') or probe.get('block') or probe.get('stop_reason')
        if not context or (not (probe.get('block') or probe.get('stop_reason'))
                           and _TRIVIAL_SESSION_ID_CONTEXT_RE.fullmatch(str(context).strip())):
            return prompt
        return prompt + ('\n\n开工前问题档案上下文：\n' + str(context)
                         + '\n若需要确认绑定，请先调用结构化提问工具完成确认。')

    def commit_coordinator_reply(board, root_sid, role, result, *args, **kwargs):
        _merge_coordinator_metrics(result, turn_accumulated_metrics)
        return _commit_role_reply(board, root_sid, role, result, *args, **kwargs)

    def _maybe_archive_entry_preflight(step_res, *, deferred_orders='', closing=False):
        if (
            initial_state.get('turn_read_only')
            or step_res.get('archive_mode') != 'coordinator_write'
            or not step_res.get('worker_sid')
            or not _should_call_archive_bridge(worker_executor)
        ):
            return None
        actual_host = (step_res.get('reply_meta') or {}).get('host') or current_role.get('host')
        if not teams.supports_interactive_archive_binding(actual_host, step_res.get('actual_harness')):
            return None
        worker_key = (str(actual_host or ''), str(step_res['worker_sid']))
        if worker_key in archive_preflight_checked_workers:
            return None
        needs_preflight = getattr(hook_bridge, 'needs_entry_policy_preflight', None)
        probe_policy = getattr(hook_bridge, 'probe_entry_policy', None)
        probe = {}
        try:
            if not (callable(needs_preflight) and needs_preflight(
                board, actual_host, step_res['worker_sid'], root_session_id=root_sid,
            )):
                archive_preflight_checked_workers.add(worker_key)
                return None
            archive_preflight_checked_workers.add(worker_key)
            if callable(probe_policy):
                actual_model = (step_res.get('reply_meta') or {}).get('model') or current_role.get('model') or ''
                probe = probe_policy(
                    board, provider=actual_host, session_id=step_res['worker_sid'],
                    root_session_id=root_sid, role_id=current_role['id'], cwd=gate_cwd,
                    prompt=turn_user_text or user_goal, archive_mode='coordinator_write',
                    is_coordinator=True, model=actual_model,
                )
        except Exception:
            archive_preflight_checked_workers.add(worker_key)
            return None  # The optional archive bridge may be unavailable.
        if not isinstance(probe, dict):
            return None
        archive_context = probe.get('context') or probe.get('block') or probe.get('stop_reason')
        if not archive_context:
            return None
        if closing and not (probe.get('block') or probe.get('stop_reason')):
            if _TRIVIAL_SESSION_ID_CONTEXT_RE.fullmatch(str(archive_context).strip()):
                return None
        if closing:
            return (
                '结单前补取到以下问题档案上下文。若需要确认绑定，请先调用结构化提问工具完成确认，'
                '不要在未确认前直接结束本轮。若无需确认，请结合档案上下文直接给出最终回复。\n\n'
                f'问题档案上下文：\n{archive_context}'
            )
        return (
            '派单前补取到以下问题档案上下文。若需要确认绑定，请先调用结构化提问工具完成确认，'
            '再重新发出委派。若无需确认，请结合档案上下文继续派单。\n\n'
            f'问题档案上下文：\n{archive_context}\n\n'
            f'本次暂缓的工单：\n{deferred_orders}'
        )

    while budget_hops <= hop_budget or pending_coordinator_summary:
        allow_escalation = not escalated_to_coordinator and coord_id in roles_by_id
        effective_allow_escalation = bool(allow_escalation and not coordinated_workflow)
        closing_step = pending_coordinator_summary
        resumed_batch = frame is not None and frame.get('blocked_role') is not None
        architect_active = not initial_state.get('turn_read_only') and teams.is_architect_coordinator(
            team_cfg, current_role, is_coordinator=True, effective_level=current_role.get('effective_level'),
        )
        if resumed_batch:
            if frame.get('force_rotate_reason'):
                frame['blocked_role'] = dict(frame['blocked_role'],
                    _orch_force_rotate_reason=frame['force_rotate_reason'])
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
            architect_feedback.clear()
            pending_coordinator_summary = False
            wave_budget_charged = False
            can_del = (bool(current_role.get('can_delegate')) and not teams.is_manual_only_role(current_role)
                       and len(roles_by_id) > 1)
            active_override = step_harness_override
            step_harness_override = None
            design_gate_active = bool(
                design_confirmation_required
                and not design_confirmed
                and not initial_state.get('turn_read_only')
            )
            coordinator_design_confirm_mode = bool(
                design_gate_active
                and (
                    escalated_to_coordinator
                    or current_role['id'] == coord_id
                )
            )
            has_downward_writer = any(
                r.get('id') != current_role['id'] and not teams.is_manual_only_role(r)
                and r.get('permission_mode') == 'write'
                for r in roles_by_id.values()
            )
            coordinator_delegate_only = bool(
                can_del
                and current_role['id'] == coord_id
                and entry_id != coord_id
                and has_downward_writer
                and initial_state.get('active_internal_worktree_task') != 'resolve_conflict'
            )
            exec_role = (
                dict(current_role, action_mode='escalate', phase_label='升级总控')
                if pending_escalation_takeover else current_role
            )
            if coordinator_design_confirm_mode:
                exec_role = dict(exec_role, permission_mode='read_only')
            elif coordinator_delegate_only:
                exec_role = dict(exec_role, coordinator_delegate_only=True)
            save_coordinator_checkpoint(current_prompt, closing=closing_step)
            coord_attach = _pop_resume_worker_attach(resume_worker_attaches, current_role['id'])
            coordinator_images = image_paths if first_step else probe_followup_images or None
            probe_followup_images = []
            consumed_probe_mid_turn_prompts, probe_mid_turn_prompts = probe_mid_turn_prompts, []
            coord_t0 = time.monotonic()
            allow_probe = not unresolved_delegation_diagnostics and probe_rejections < _PROBE_REJECTION_LIMIT
            step_prompt = current_prompt + restart_context
            restart_context = ''
            if architect_active and first_step and not closing_step and not pending_escalation_takeover:
                if proposal_review.has_proposal_request_signal(proposal_user_text):
                    step_prompt += '\n\n' + teams.architect_first_principles_nudge('proposal_entry')
                elif not proposal_review._is_small_fix(proposal_user_text):
                    step_prompt += '\n\n' + teams._ARCHITECT_NO_PROPOSAL_TAG_HINT
            try:
                res = execute_coordinator(
                    exec_role,
                    step_prompt,
                    image_paths=coordinator_images,
                    allow_delegation=can_del,
                    dynamic_controller=True,
                    allow_probe=allow_probe,
                    allow_escalation=effective_allow_escalation,
                    expect_verdict=False,
                    step_index=total_hops + 1,
                    total_steps=None,
                    user_goal=user_goal,
                    role_mandates=role_mandates,
                    harness_override=active_override,
                    root_req_id=root_req_id,
                    stop_event=stop_event,
                    worker_executor=worker_executor,
                    defer_terminal_commit=True,
                    allow_terminal_mermaid=allow_mermaid,
                    turn_start_seq=turn_start_seq,
                    direct_user_target=bool(direct_mention and first_step),
                    initial_user_step=first_step and not closing_step,
                    probe_followup_prompts=consumed_probe_mid_turn_prompts,
                    state_lock=state_lock,
                    resume_attach=coord_attach,
                    inflight_attach_key=_worker_attach_key(current_role['id']),
                    design_confirm_mode=coordinator_design_confirm_mode,
                    all_green_closing=bool(all_green_closing and closing_step and not first_step
                                           and not pending_escalation_takeover and not gate_rejects
                                           and not coordinator_design_confirm_mode),
                )
            except _HarnessUnavailablePause as pause:
                return _record_harness_pause_checkpoint(
                    board,
                    root_sid,
                    pause,
                    dynamic_resume_role_id=current_role['id'],
                    **checkpoint_progress(),
                    escalated_to_coordinator=escalated_to_coordinator,
                    pending_escalation_takeover=pending_escalation_takeover,
                    pending_coordinator_summary=closing_step,
                    pending_instruction=current_prompt,
                    user_goal=user_goal,
                    role_mandates=role_mandates,
                )
            all_green_closing = False
            step_mid_turn_prompts = [*consumed_probe_mid_turn_prompts, *(res.get('mid_turn_injected_prompts') or ())]
            _accumulate_stage_usage([res], coord_t0)
            pending_escalation_takeover = False
            first_step = False
            prior_written_snapshot = set(turn_written_files)
            step_meta = res['reply_meta']
            step_direct_written = set()
            if not initial_state.get('turn_read_only') and step_meta.get('permission_mode') in {'write', 'standard'}:
                direct_changes = _without_ephemeral_doc_fetch_changes(
                    _step_changed_files(res, scoped=True), step_meta.get('tracked_doc_fetch_paths') or ())
                step_direct_written = set(_normalize_review_rel_paths([
                    p.removesuffix(_DELETION_SUFFIX) if isinstance(p, str) else p for p in direct_changes
                ], cwd=gate_cwd))
            track_step_writer(current_role, res)
            if not (res.get('delegations') or res.get('probe_directive')):
                from tatai.web.handlers import worktree as watch_handlers
                verdict = watch_handlers.settle_background_periodic_watch(
                    board, root_sid, request_id=root_req_id, final_text=res.get('clean_reply') or '',
                    has_error=bool(res.get('probe_error') or res.get('error') or res.get('blocked_escalations')),
                    needs_human=bool(res.get('control_intents') or res.get('delegation_diagnostics')
                                     or turn_written_files or (res.get('reply_meta') or {}).get('changed_files')),
                )
                if verdict.get('quiet_noop') is True:
                    res['reply_meta'].update(is_intermediate=False, quiet_noop=True)
                    if res['seq'] is None:
                        _commit_role_reply(board, root_sid, current_role, res, clear_active_worker=True,
                                           allow_mermaid=allow_mermaid)
                    return 'awaiting_async'
            structured_wait = next((i for i in res.get('control_intents') or []
                                    if i['kind'] == 'wait_or_confirm'), None)
            is_frontline_escalatable = bool(
                effective_allow_escalation and entry_id != coord_id and current_role['id'] == entry_id
                and not initial_state.get('turn_read_only')
                and initial_state.get('active_internal_worktree_task') != 'resolve_conflict'
            )
            if (not is_frontline_escalatable and structured_wait
                    and structured_wait['payload']['kind'] == 'design_confirm'):
                if not design_confirmed_by_checkpoint:
                    checkpoint = dict(checkpoint_progress(), kind='design_confirm',
                        checkpoint_id=uuid.uuid4().hex[:12],
                        reason=structured_wait['payload']['summary'],
                        summary=structured_wait['payload']['summary'], has_pending_wave=False,
                        user_goal=user_goal, role_mandates=role_mandates, turn_user_text=turn_user_text,
                        pending_instruction=current_prompt, dynamic_resume_role_id=current_role['id'])
                    return _record_dynamic_pause_checkpoint(board, root_sid, checkpoint,
                        role_id=current_role['id'], ledger_text=checkpoint['reason'])
                redundant_design_confirm_count += 1
                teams.append_ledger_entry(root_sid, 'system', '已拦截本轮重复确认请求，继续执行。',
                    role_id=current_role['id'], meta={'kind': 'redundant_design_confirm_blocked',
                        'count': redundant_design_confirm_count})
                board.bump_event_seq()
                if redundant_design_confirm_count <= 2:
                    current_prompt = (
                        '用户本轮已确认放行继续执行，禁止重复发起确认卡片或要求用户复读口令。'
                        '请直接在授权范围内派发执行或直接汇报真实物理阻塞并收口。'
                    )
                    continue
                # Ignore the repeated wait intent and let the ordinary reply settle.

            parse_diagnostics = res.get('delegation_diagnostics') or []
            if res.get('blocked_escalations') and not (
                res['delegations'] or parse_diagnostics or unresolved_delegation_diagnostics
                or res.get('probe_directive') or res.get('probe_error')
            ):
                consecutive_bounces = 0
                for entry in reversed(teams.list_ledger_entries(root_sid, after_seq=turn_start_seq)):
                    if entry['entry_kind'] != 'system' or not (entry.get('meta') or {}).get('blocked_escalation_guard'):
                        break
                    consecutive_bounces += 1
                exhausted = consecutive_bounces >= 2 or budget_hops >= hop_budget or _stage_budget_reached()
                teams.append_ledger_entry(
                    root_sid, 'system',
                    '本轮不允许升级交棒，已拦截主控草稿。' + ('本轮无法继续收口。' if exhausted else '已退回主控改写。'),
                    role_id=current_role['id'],
                    meta={
                        'kind': 'blocked_escalation_guard', 'blocked_escalation_guard': True,
                        'bounce_count': consecutive_bounces + 1, 'targets': res['blocked_escalations'],
                    },
                )
                board.bump_event_seq()
                if exhausted:
                    raise RuntimeError('本轮不允许升级交棒，主控未提供可交付的回复，协同流程已终止。')
                pending_coordinator_summary = True
                current_prompt = (
                    '本轮不允许升级或直接派单给架构总控，上一条交棒草稿已拦截。'
                    '请由当前主控继续执行允许的委派，或直接向用户说明已完成的结果和实际阻塞。'
                    '请勿把内部交棒说明写入用户回复。'
                )
                continue
            if (_receipts_have_failure_signal([{'text': res.get('clean_reply') or '',
                                                'meta': res.get('reply_meta') or {}}])
                    or res.get('probe_error') or res.get('blocked_escalations')
                    or res.get('cancel_tasks') or parse_diagnostics):
                closing_disqualified = True
            tracker.observe_coordinator_progress(exec_role, res, sync_stage_acceptance())
            _refresh_ops_workspace_guard()
            delegations = [
                _normalize_delegation_tuple(item, include_routing=True)
                for item in (res['delegations'] or [])
            ]
            auto_escalation_reason = ''
            if is_frontline_escalatable and not any(item[7].get('escalate') for item in delegations):
                mutating_delegations = []
                for target, brief, _, _, _, _, parallel_meta, routing in delegations:
                    if _is_mutating_delegation(target, routing, brief):
                        mutating_delegations.append({
                            'role_id': target['id'],
                            'role_level': routing.get('level') or target.get('level'),
                            'action_mode': teams.normalize_action_mode(routing.get('action_mode') or target.get('action_mode')),
                            'scope_paths': _extract_micro_code_scope_paths(parallel_meta, brief),
                        })
                escalate, esc_code, esc_message = team_policy.should_auto_escalate_frontline_step(
                    has_spec=bool(res.get('spec_text')),
                    design_confirm_requested=bool(res.get('design_confirm_requested')),
                    mutating_delegations=mutating_delegations,
                    prior_written_files=prior_written_snapshot,
                    direct_written_files=step_direct_written,
                    gate_rejects=gate_rejects,
                )
                if escalate:
                    auto_escalation_reason = esc_code
            dispatch_warning = ''
            if not delegations and not auto_escalation_reason and (parse_diagnostics or unresolved_delegation_diagnostics):
                unresolved_delegation_diagnostics = parse_diagnostics or unresolved_delegation_diagnostics
                summary = _delegation_failure_summary(unresolved_delegation_diagnostics)
                retry_prompt = (
                    f'上一条派单未生效。{summary}。'
                    '请按当前角色名册和原任务要求重新下发待执行工单。每条使用成对的 '
                    '<tower-delegate to="角色名册中的标识">具体任务</tower-delegate>，'
                    '正文不能为空，派单标签不要放在 Markdown 代码中。请直接重派，严禁口头宣称已开干或提前结单。'
                )
                stage_exhausted = _stage_budget_reached()
                budget_exhausted = stage_exhausted or budget_hops >= hop_budget
                paused = budget_exhausted or delegation_parse_rejects >= _DELEGATION_PARSE_REJECTION_LIMIT
                teams.append_ledger_entry(
                    root_sid, 'system', f'{summary}。' + ('派单已暂停。' if paused else '已退回主控纠偏。'),
                    role_id=current_role['id'], meta={
                        'kind': 'delegation_parse_rejected',
                        'parse_diagnostics': unresolved_delegation_diagnostics,
                        'delegation_parse_rejects': delegation_parse_rejects + int(not paused),
                    },
                )
                if paused:
                    budget_reason = '本轮执行预算已用尽。' if budget_exhausted else '自动纠偏已达上限。'
                    reason = f'派单指令异常，本次未启动执行角色。{budget_reason}{summary}。'
                    checkpoint = _build_dynamic_guard_checkpoint(
                        kind='delegation_parse_error', target_role=current_role, reason=reason,
                        pending_instruction=retry_prompt, coordinator_role_id=None,
                        total_hops=total_hops, budget_hops=budget_hops, hop_budget=hop_budget,
                        escalated_to_coordinator=escalated_to_coordinator,
                        user_goal=user_goal, role_mandates=role_mandates,
                        extra_fields={
                            **checkpoint_progress(), 'pending_coordinator_summary': True,
                            **({'hop_limit_kind': 'stage_budget'} if stage_exhausted else {}),
                        },
                    )
                    return _record_dynamic_pause_checkpoint(
                        board, root_sid, checkpoint, role_id=current_role['id'], ledger_text=reason,
                    )
                delegation_parse_rejects += 1
                budget_hops += 1
                current_prompt = retry_prompt
                pending_coordinator_summary = True
                step_harness_override = active_override
                save_coordinator_checkpoint(current_prompt, closing=True)
                teams.update_team_state(root_sid, budget_hop_count=budget_hops)
                board.bump_event_seq()
                continue
            unresolved_delegation_diagnostics = []
            if parse_diagnostics:
                summary = _delegation_failure_summary(parse_diagnostics)
                dispatch_warning = f'{summary}，这部分工单未执行。请检查并补派，避免将其计入已完成工作。'
                teams.append_ledger_entry(
                    root_sid, 'system', dispatch_warning, role_id=current_role['id'],
                    meta={'kind': 'delegation_parse_warning', 'parse_diagnostics': parse_diagnostics},
                )
                board.bump_event_seq()
            if res.get('frontline_reply_deferred') and not auto_escalation_reason:
                commit_coordinator_reply(board, root_sid, current_role, res, clear_active_worker=True)
            if not delegations and not auto_escalation_reason:
                directive, probe_error = res.get('probe_directive'), res.get('probe_error')
                handoff_directive = res.get('async_handoff')
                external_callback_wait = res.get('external_callback_wait')
                if (external_callback_wait and not (directive or probe_error)
                        and (current_role['id'] in {coord_id, entry_id} or current_role.get('can_delegate'))
                        and initial_state.get('active_internal_worktree_task') != 'resolve_conflict'):
                    _check_step_cancellation(stop_event)
                    _, reason = final_gate.explain_gate_mode(team_cfg, {'async_handoff_verified': True})
                    res['reply_meta'].update(
                        is_intermediate=False,
                        external_callback_wait=external_callback_wait,
                        final_gate_skip_reason=reason,
                    )
                    res['raw_reply'] = res['clean_reply'] or external_callback_wait.get('summary') or (
                        '正在等待外部回调送达，已释放当前回合。'
                    )
                    if res['seq'] is None:
                        commit_coordinator_reply(
                            board, root_sid, current_role, res,
                            clear_active_worker=True, allow_mermaid=allow_mermaid,
                        )
                    return 'awaiting_async'
                if (res['seq'] is None and (current_role['id'] in {coord_id, entry_id} or current_role.get('can_delegate'))
                        and not initial_state.get('turn_read_only')
                        and initial_state.get('active_internal_worktree_task') != 'resolve_conflict'
                        and (handoff_directive is not None or not (directive or probe_error))):
                    handoff = _verified_async_handoff(
                        root_sid, handoff_directive, turn_started_at, controller_role_id=current_role['id'],
                        board=board,
                        escalated_to_coordinator=bool(
                            escalated_to_coordinator or (current_role['id'] == coord_id and coord_id != entry_id)
                        ),
                    )
                    if handoff:
                        archive_retry_prompt = _maybe_archive_entry_preflight(res, closing=True)
                        if archive_retry_prompt:
                            current_prompt = archive_retry_prompt
                            pending_coordinator_summary = True
                            step_harness_override = active_override
                            continue
                        _check_step_cancellation(stop_event)
                        _, reason = final_gate.explain_gate_mode(team_cfg, {'async_handoff_verified': True})
                        res['reply_meta'].update(
                            is_intermediate=False, async_handoff=handoff, final_gate_skip_reason=reason,
                        )
                        res['raw_reply'] = res['clean_reply'] or (
                            f'已登记异步守望 {handoff["watch_id"]}，等待外部结果。'
                        )
                        commit_coordinator_reply(
                            board, root_sid, current_role, res,
                            clear_active_worker=True, allow_mermaid=allow_mermaid,
                        )
                        return 'awaiting_async'
                    if handoff_directive is not None:
                        if async_handoff_rejects >= _ASYNC_HANDOFF_REJECTION_LIMIT:
                            raise RuntimeError('异步交接未通过核验，主控未提供可验证的原会话守望。')
                        async_handoff_rejects += 1
                        current_prompt = (
                            '异步交接已退回。请先真实调用 tower-schedule watch 为原编队会话注册异步守望，'
                            '确认任务为 active，并保存外部作业 ID 或摘要。'
                            '注册成功后用返回的 watch_id 重新交接。若无法注册，请报告实际阻塞。'
                        )
                        teams.append_ledger_entry(
                            root_sid, 'system', current_prompt, role_id=current_role['id'],
                            meta={'kind': 'async_handoff_rejected', 'bounce_count': async_handoff_rejects},
                        )
                        pending_coordinator_summary = True
                        board.bump_event_seq()
                        continue
                if directive or probe_error:
                    from tatai.web.handlers.worktree import bound_worktree

                    probe_cwd = gate_cwd
                    forbidden_root = ''
                    state = (teams.get_team_session(root_sid) or {}).get('state') or {}
                    if not allow_probe:
                        allowed, reason = False, probe_error or '本步已禁用探针，主控未提供有效回复'
                    elif probe_error:
                        allowed, reason = False, probe_error
                    elif state.get('active_internal_worktree_task') == 'resolve_conflict':
                        allowed, reason = False, 'Worktree 解冲突任务不可运行探针'
                    elif not can_del or current_role['id'] not in {coord_id, entry_id} or team_cfg.get('mode') != 'dynamic':
                        allowed, reason = False, '只有可委派的动态主控可以运行探针'
                    else:
                        checkout = bound_worktree(board, root_sid)
                        if checkout and checkout.get('managed_by_tower'):
                            worktree_path = checkout.get('worktree_path')
                            repo_root = checkout.get('repo_root')
                            if worktree_path and repo_root:
                                worktree_real = os.path.realpath(worktree_path)
                                repo_real = os.path.realpath(repo_root)
                                if sys.platform == 'darwin':
                                    worktree_real, repo_real = worktree_real.casefold(), repo_real.casefold()
                                if worktree_real != repo_real:
                                    probe_cwd, forbidden_root = worktree_path, repo_root
                        allowed, reason = probe_wait.validate_readonly_probe_command(
                            directive['command'], forbidden_root=forbidden_root, cwd=probe_cwd,
                        )
                    if allowed:
                        probe_res, current_prompt = wait_for_controller_probe(directive, probe_cwd, forbidden_root)
                        if probe_res['status'] == 'stopped':
                            return 'stopped'
                        if probe_res['status'] == 'rejected':
                            reason = probe_res.get('reason') or '探针执行环境不可用'
                    if reason:
                        probe_rejections += 1
                        current_prompt = (
                            f'探针已退回。原因：{reason}。'
                            "合法的单行只读查询示例为 test -f state.json && jq -e '.done' state.json。"
                        )
                        if not allow_probe:
                            current_prompt += '本步已停止探针重试。'
                        elif probe_rejections >= _PROBE_REJECTION_LIMIT:
                            current_prompt += (
                                '已连续提交无效探针，本步已禁用 <tower-probe>。'
                                '请改用常规只读手段核查状态，按 waiting 和 progress 回报进度，'
                                '或用常规回复、有效委派继续推进或收口。'
                            )
                        else:
                            current_prompt += '请修正只读查询，或按 waiting 和 progress 回报外部状态。'
                        teams.append_ledger_entry(
                            root_sid, 'system', current_prompt, role_id=current_role['id'],
                            meta={
                                'kind': 'probe_wait_rejected', 'label': directive['label'] if directive else '格式无效',
                                'reason': reason,
                                'probe_disabled': probe_rejections >= _PROBE_REJECTION_LIMIT,
                            },
                        )
                        if not allow_probe:
                            board.bump_event_seq()
                            raise RuntimeError('主控在探针禁用后仍未提供有效回复，已停止探针重试。' + reason)
                    else:
                        probe_rejections = 0
                        if tracker.observe_probe(current_role, probe_res):
                            budget_hops += 1
                            teams.update_team_state(root_sid, budget_hop_count=budget_hops)
                            count = tracker.role_wait_stall_counts[current_role['id']]
                            if (tracker.limit and count >= tracker.limit) or budget_hops >= hop_budget:
                                pause_reason = (
                                    f'探针「{directive["label"]}」连续 {count} 轮等待超时且无外部进度变化，'
                                    f'已消耗 {budget_hops}/{hop_budget} 波预算。'
                                )
                                checkpoint = _build_dynamic_guard_checkpoint(
                                    kind='convergence_guard', stall_kind='external_wait_stall',
                                    coordinator_summary=res.get('clean_reply') or '',
                                    target_role=current_role, reason=pause_reason,
                                    stall_count=count, stall_limit=tracker.limit,
                                    stall_trace=tracker.stall_trace_for(current_role, 'external_wait_stall'),
                                    pending_instruction=current_prompt, coordinator_role_id=None,
                                    total_hops=total_hops, budget_hops=budget_hops, hop_budget=hop_budget,
                                    convergence_state=tracker.checkpoint_state(),
                                    escalated_to_coordinator=escalated_to_coordinator,
                                    user_goal=user_goal, role_mandates=role_mandates,
                                    stage_exec_secs=stage_exec_secs, stage_uncached_tokens=stage_uncached_tokens,
                                    stage_budget_bypassed=stage_budget_bypassed,
                                    dynamic_review_history=review_history, turn_start_head=turn_start_head,
                                    extra_fields={**checkpoint_progress(), 'pending_coordinator_summary': True},
                                )
                                return _record_dynamic_pause_checkpoint(
                                    board, root_sid, checkpoint, role_id=current_role['id'], ledger_text=pause_reason,
                                )
                    pending_coordinator_summary = True
                    with board.lock:
                        _check_step_cancellation(stop_event)
                        save_probe_resume(current_prompt)
                    board.bump_event_seq()
                    continue
                probe_rejections = 0
                answers_progress_query = (
                    res['seq'] is None
                    and bool(step_mid_turn_prompts)
                    and bool((res.get('clean_reply') or '').strip())
                    and _is_mid_turn_progress_query(step_mid_turn_prompts, list(roles_by_id.values()))
                )
                # A progress update leaves the turn open, so closing preflight still applies to the eventual final reply.
                if answers_progress_query and _is_interim_progress_reply(res['clean_reply']):
                    publish_mid_turn_progress(current_role, res)
                    pending_coordinator_summary = True
                    current_prompt = (
                        '刚才针对运行中追问的阶段进度回复已展示给用户。原定目标尚未最终结单，'
                        '请继续推进剩余工作，完成验收后再结单。'
                    )
                    continue
                archive_retry_prompt = _maybe_archive_entry_preflight(res, closing=True)
                if archive_retry_prompt:
                    current_prompt = archive_retry_prompt
                    pending_coordinator_summary = True
                    step_harness_override = active_override
                    continue
                review, trigger = review_proposal_draft(res)
                if review is not None:
                    if teams.is_company_only_team(team_cfg) and review['status'] == 'error':
                        return pause_closing_review('方案质检')
                    rework = (
                        proposal_review.build_proposal_rework_instruction(review)
                        if review['verdict'] == 'REJECT' and proposal_review_rejects < proposal_review_cfg['max_rejections']
                        and budget_hops < hop_budget and not _stage_budget_reached()
                        else ''
                    )
                    review_meta = {
                        key: review.get(key) for key in (
                            'status', 'verdict', 'issue_categories', 'duration_ms',
                            'reviewer_host', 'reviewer_model', 'reviewer_family',
                        )
                    } | {
                        'trigger_reason': trigger, 'rework_triggered': bool(rework), 'round': proposal_review_rejects + 1,
                    }
                    if review['verdict'] == 'REJECT':
                        review_meta.update(
                            summary=str(review.get('summary') or '')[:300],
                            issues=[{'category': item.get('category'),
                                     'reason': str(item.get('reason') or '')[:200],
                                     'excerpt': str(item.get('excerpt') or '')[:120]}
                                    for item in (review.get('issues') or [])[:4] if isinstance(item, dict)],
                        )
                    res['reply_meta']['proposal_review'] = review_meta
                    if rework:
                        proposal_review_rejects += 1
                        budget_hops += 1
                        pending_coordinator_summary = True
                        current_prompt = rework
                        save_coordinator_checkpoint(current_prompt, closing=True)
                        teams.update_team_state(root_sid, budget_hop_count=budget_hops)
                    teams.append_ledger_entry(
                        root_sid, 'system', '方案前提质检已退回修订。' if rework else '方案前提质检结束。',
                        role_id=current_role['id'], meta={'kind': 'proposal_review', **review_meta},
                    )
                    board.bump_event_seq()
                    if rework:
                        continue
                if (design_gate_active or res.get('design_confirm_requested')) and not turn_written_files:
                    if (
                        res['seq'] is None
                        and not allow_mermaid and mermaid_guard_bounces < 1
                        and budget_hops < hop_budget and not _stage_budget_reached()
                        and teams.contains_mermaid_fence(res['clean_reply'])
                    ):
                        mermaid_guard_bounces += 1
                        pending_coordinator_summary = True
                        current_prompt = _mermaid_rewrite_instruction(board, root_sid, current_role, mermaid_guard_bounces)
                        continue
                    res['reply_meta']['is_intermediate'] = False
                    if res['seq'] is None:
                        commit_coordinator_reply(
                            board, root_sid, current_role, res,
                            clear_active_worker=True, allow_mermaid=allow_mermaid,
                        )
                    teams.update_team_state(
                        root_sid,
                        last_turn_was_proposal=True,
                        last_design_coordinator_role_id=current_role['id'],
                        **(_automatic_sticky_updates(
                            (teams.get_team_session(root_sid) or {}).get('state') or {}, current_role['id'], 'proposal')
                           if current_role['id'] != entry_id and not teams.is_manual_only_role(current_role)
                           and team_cfg.get('mode') != 'pipeline'
                           and not (coordinated_workflow or preserve_sticky_role) else {}),
                    )
                    return 'completed'
                has_delivery_tag = bool(_DELIVERY_TAG_RE.search(res['clean_reply']))
                turn_current_head = _git_head_sha(gate_cwd) if turn_start_head else ''
                turn_has_code_changes = bool(turn_written_files or (
                    turn_start_head and turn_current_head and turn_current_head != turn_start_head))
                deterministic_audit = _audit_closing_reply(
                    board, root_sid, team_cfg, current_role, res, gate_cfg, gate_cwd,
                    user_goal=user_goal, turn_user_text=turn_user_text, turn_start_seq=turn_start_seq,
                    initial_workspace=initial_workspace, round_number=gate_rejects + 1,
                    stop_event=stop_event, turn_start_head=turn_start_head, deterministic_only=True,
                    review_history=review_history,
                ) if (has_delivery_tag or not deterministic_fused) and (has_delivery_tag or _user_waived_review_gate(
                    [dict(e, qa_pairs=(e.get('meta') or {}).get('qa_pairs') or [])
                     for e in teams.list_ledger_entries(root_sid, after_seq=turn_start_seq)
                     if e.get('entry_kind') == 'user_confirmation' or
                     (e.get('entry_kind') == 'user' and (e.get('meta') or {}).get('mid_turn'))],
                    turn_user_text=turn_user_text) or _closing_deterministic_issue(
                    res['clean_reply'], review_history=review_history,
                    worktree_deploy_deferred=bool(checkout and checkout['managed_by_tower']),
                    post_deploy_closeout=initial_state.get('active_internal_worktree_task') == 'post_deploy_continue',
                    has_code_changes=turn_has_code_changes,
                )) else None
                if deterministic_audit:
                    gate_rejects += 1
                    deterministic_gate_rejects += 1
                    if budget_hops < hop_budget:
                        budget_hops += 1
                    teams.update_team_state(root_sid, budget_hop_count=budget_hops)
                    rework = _gate_rework_instruction(
                        deterministic_audit, current_role, is_architect=architect_active)
                    if (deterministic_gate_rejects <= DETERMINISTIC_GATE_MAX_REJECTIONS
                            and budget_hops < hop_budget and not _stage_budget_reached()):
                        pending_coordinator_summary = True
                        current_prompt = rework
                        continue
                    if has_delivery_tag:
                        checkpoint = dict(checkpoint_progress(), kind='deterministic_gate_pause',
                            checkpoint_id=uuid.uuid4().hex[:12], reason=deterministic_audit['summary'],
                            **_delivery_blocker_fields('deterministic_gate', deterministic_audit['summary'],
                                deterministic_audit.get('hard_issues') or []),
                            pending_instruction=rework, dynamic_resume_role_id=current_role['id'],
                            next_role_id=current_role['id'], next_role_mention=current_role.get('mention') or '')
                        return _record_dynamic_pause_checkpoint(board, root_sid, checkpoint,
                            role_id=current_role['id'], ledger_text=deterministic_audit['summary'])
                    deterministic_audit = {**deterministic_audit, 'gate_verdict': 'FUSE_WARNING'}
                    res['reply_meta']['deterministic_final_gate'] = deterministic_audit
                    teams.append_ledger_entry(root_sid, 'gate', '交付核对有提醒，已停止重复退回',
                                              meta=deterministic_audit)
                    teams.update_team_state(root_sid, final_gate_state={
                        'status': 'fuse_warning', **deterministic_audit})
                    board.bump_event_seq()
                    deterministic_fused = True
                async_review_launched_sig = _maybe_schedule_async_code_review(
                    board,
                    root_sid,
                    team_cfg=team_cfg,
                    roles_by_id=roles_by_id,
                    current_role=current_role,
                    closing_result=res,
                    cwd=gate_cwd,
                    turn_start_seq=turn_start_seq,
                    turn_start_head=turn_start_head,
                    user_goal=user_goal or turn_user_text,
                    turn_read_only=bool(initial_state.get('turn_read_only')),
                    prev_sig=async_review_launched_sig,
                    force_deferred=deferred_to_async_review,
                    deferred_review_files=sorted(deferred_review_files),
                )
                runtime_bridge.settle_review_schedule(root_sid, res)
                delivery_allowed, delivery_reason = runtime_bridge.closing_delivery_gate(res)
                if not delivery_allowed:
                    review_state = (((teams.get_team_session(root_sid) or {}).get('state') or {})
                                    .get('async_review_state')) or {}
                    checkpoint = dict(checkpoint_progress(), kind='orchestration_review_required',
                        checkpoint_id=uuid.uuid4().hex[:12], reason=delivery_reason,
                        **_delivery_blocker_fields('orchestration_review', delivery_reason,
                            res.get('review_blocker_items') or review_state.get('findings')
                            or review_state.get('checked_files') or []),
                        pending_instruction='请完成独立审查并修复阻塞项后再次提交结构化回执',
                        dynamic_resume_role_id=current_role['id'],
                        next_role_id=current_role['id'],
                        next_role_mention=current_role.get('mention') or '')
                    return _record_dynamic_pause_checkpoint(board, root_sid, checkpoint,
                        role_id=current_role['id'], ledger_text=delivery_reason)
                if res['seq'] is not None:
                    return 'completed'
                with ctx.lock:
                    ctx.phase = 'final_gate'
                if (
                    not allow_mermaid and mermaid_guard_bounces < 1
                    and budget_hops < hop_budget and not _stage_budget_reached()
                    and teams.contains_mermaid_fence(res['clean_reply'])
                ):
                    mermaid_guard_bounces += 1
                    pending_coordinator_summary = True
                    current_prompt = _mermaid_rewrite_instruction(board, root_sid, current_role, mermaid_guard_bounces)
                    continue
                audit = _audit_closing_reply(
                    board, root_sid, team_cfg, current_role, res, gate_cfg, gate_cwd,
                    user_goal=user_goal, turn_user_text=turn_user_text, turn_start_seq=turn_start_seq,
                    initial_workspace=initial_workspace, round_number=gate_rejects + 1,
                    stop_event=stop_event, turn_start_head=turn_start_head, review_history=review_history,
                    skip_deterministic=bool(deterministic_fused and not has_delivery_tag),
                ) if gate_enabled or has_delivery_tag or (not deterministic_fused and _closing_deterministic_issue(
                    res['clean_reply'], review_history=review_history,
                    worktree_deploy_deferred=bool(checkout and checkout['managed_by_tower']),
                    post_deploy_closeout=initial_state.get('active_internal_worktree_task') == 'post_deploy_continue',
                    has_code_changes=turn_has_code_changes,
                )) else None
                if (audit and audit['gate_verdict'] == 'ERROR' and teams.is_company_only_team(team_cfg)
                        and audit.get('channel_error', True) is True):
                    return pause_closing_review('自动复核')
                if not audit or audit['gate_verdict'] != 'REJECT':
                    commit_coordinator_reply(
                        board, root_sid, current_role, res, gate_meta=audit,
                        clear_active_worker=True, allow_mermaid=allow_mermaid,
                    )
                    raw_draft = res.get('raw_reply') or res.get('clean_reply') or ''
                    no_proposal, _ = teams.extract_and_strip_no_proposal(raw_draft)
                    is_proposal_outcome = bool(
                        architect_active and not turn_written_files and not has_delivery_tag
                        and not is_internal_control_turn and (
                            res.get('spec_text') or res.get('design_confirm_requested')
                            or trigger == 'structured_proposal'
                            or (not no_proposal and teams.is_planning_or_discussion_prompt(proposal_user_text))
                        )
                    )
                    if is_proposal_outcome:
                        teams.update_team_state(
                            root_sid, last_turn_was_proposal=True,
                            last_design_coordinator_role_id=current_role['id'],
                            **(_automatic_sticky_updates(
                                (teams.get_team_session(root_sid) or {}).get('state') or {},
                                current_role['id'], 'proposal')
                               if current_role['id'] != entry_id and team_cfg.get('mode') != 'pipeline'
                               and not (coordinated_workflow or preserve_sticky_role) else {}),
                        )
                    return 'completed'
                if answers_progress_query:
                    publish_mid_turn_progress(current_role, res)
                gate_rejects += 1
                pre_gate_budget_baseline = _ConvergenceTracker(
                    role_cycle_limit, resume_state=tracker.checkpoint_state(),
                )
                tracker.reset_for_phase_transition('final_gate_reject')
                if budget_hops < hop_budget:
                    budget_hops += 1
                teams.update_team_state(root_sid, budget_hop_count=budget_hops)
                pending_coordinator_summary = True
                current_prompt = _gate_rework_instruction(
                    audit, dict(current_role, host=res['reply_meta'].get('host') or current_role['host']),
                    mid_turn_reply_published=answers_progress_query,
                    is_architect=architect_active,
                )
                continue
            probe_rejections = 0
            if (
                not auto_escalation_reason
                and res.get('design_confirm_requested')
                and not design_confirmed_by_checkpoint
                and not initial_state.get('turn_read_only')
            ):
                design_confirmation_required = True
                design_confirmed = False
                design_gate_reason = design_gate_reason or 'explicit_confirm_design'
            if auto_escalation_reason:
                target, brief = roles_by_id[coord_id], esc_message
                routing = {'escalate': True}
                if auto_escalation_reason == 'frontline_design_confirm':
                    routing.update(confirm_design=True, escalation_reason=auto_escalation_reason)
            else:
                delegations = _expand_oversized_review_delegations(
                    delegations,
                    root_sid=root_sid,
                    turn_start_seq=turn_start_seq,
                    cwd=gate_cwd,
                    turn_start_head=turn_start_head,
                    review_history=review_history,
                    write_role_ids=write_role_ids,
                )
                target, brief, *_, routing = delegations[0]
            if routing.get('escalate') and not escalated_to_coordinator:
                preserve_in_turn_session = False
                if (
                    routing.get('confirm_design') is True
                    and not design_confirmed_by_checkpoint
                ):
                    design_confirmation_required = True
                    design_confirmed = False
                    design_gate_reason = routing.get('escalation_reason') or 'explicit_confirm_design'
                meta = _build_handoff_meta(
                    current_role, target, dict(target, action_mode='escalate', phase_label='升级总控'),
                    changed_files=res['changed_files'], effort_override=None,
                )
                handoff_pack = None
                try:
                    handoff_pack = runtime_bridge.record_handoff_pack(
                        root_sid,
                        run_id=str(res.get('orchestration_run_id') or ''),
                        from_role=current_role['id'],
                        to_role=target['id'],
                        brief=brief,
                        raw_reply=res.get('raw_reply') or res.get('clean_reply') or '',
                        spec_text=res.get('spec_text') or res.get('design_confirm_summary') or '',
                        changed_files=res.get('changed_files') or (),
                        from_worker_session_id=str(res.get('worker_sid') or ''),
                        ledger_seq=int(res.get('seq') or 0),
                    )
                except Exception:
                    handoff_pack = None
                handoff_id = (handoff_pack or {}).get('handoff_id') or ''
                if handoff_id:
                    target = dict(target, _orch_handoff_id=handoff_id)
                teams.append_ledger_entry(
                    root_sid, 'handoff', brief[:280], role_id=current_role['id'],
                    meta=dict(meta, escalated=True, **(
                        {'handoff_id': handoff_id} if handoff_id else {}
                    ), **(
                        {'auto_escalated': True, 'auto_escalation_reason': auto_escalation_reason}
                        if auto_escalation_reason else {}
                    )),
                )
                if (not (coordinated_workflow or preserve_sticky_role)
                        and team_cfg.get('mode') != 'pipeline' and target['id'] != entry_id
                        and not teams.is_manual_only_role(target)):
                    teams.update_team_state(root_sid, **_automatic_sticky_updates(
                        (teams.get_team_session(root_sid) or {}).get('state') or {}, target['id'], 'auto_escalation'))
                escalation_prompt = (
                    f"一线角色 @{current_role['mention']} 已将本轮升级给你。请接管本轮统筹、执行和验收直至交付。\n"
                    f"升级原因与摸底交接：\n{brief}\n"
                    f"一线执行反馈：\n{_format_delegation_feedback(current_role, res)}"
                )
                if handoff_id:
                    escalation_prompt += (
                        f'\n完整无损交接包 ID：`{handoff_id}`（如需完整原始回复、草案或上下文，'
                        f'请调用 `tower_read_context(kind="handoff", handoff_id="{handoff_id}")` 按需回查）。'
                    )
                if dispatch_warning:
                    escalation_prompt += f'\n\n{dispatch_warning}'
                if auto_escalation_reason:
                    orders = '\n'.join(f"- @{item[0]['mention']}：{item[1][:280]}" for item in delegations[:8])
                    draft = res.get('spec_text') or res.get('design_confirm_summary') or ''
                    escalation_prompt += (
                        '\n以上是待核实的交接材料。'
                        + (f'\n被拦截的草案摘要：\n{draft[:1000]}' if draft else '')
                        + (f'\n被拦截的拟派工单：\n{orders}' if orders else '')
                    )
                if auto_escalation_reason and step_direct_written:
                    escalation_prompt += (
                        '\n一线已直接修改以下文件，终端草稿暂缓发布。请先核查现有改动，再统筹重构、补齐验证与独立审查：\n'
                        + '\n'.join(f'- {path}' for path in sorted(step_direct_written))
                    )
                if not initial_state.get('turn_read_only') and teams.is_architect_coordinator(
                    team_cfg, target, is_coordinator=True, effective_level=target.get('effective_level'),
                ):
                    escalation_prompt += '\n\n' + teams.architect_first_principles_nudge('escalation')
                _maybe_emit_stage_duration_notice(target['mention'])
                stage_budget_reached = _stage_budget_reached()
                if budget_hops >= hop_budget or stage_budget_reached:
                    guard_reason = (
                        _stage_budget_reason(target['mention'])
                        if stage_budget_reached
                        else _hop_limit_reason(
                            total_hops, budget_hops, hop_budget, 1, target['mention'],
                        )
                    )
                    checkpoint = _build_dynamic_guard_checkpoint(
                        kind='hop_limit_guard',
                        target_role=target,
                        reason=guard_reason,
                        pending_instruction=escalation_prompt,
                        coordinator_role_id=None,
                        total_hops=total_hops,
                        budget_hops=budget_hops,
                        hop_budget=hop_budget,
                        pending_count=1,
                        convergence_state=tracker.checkpoint_state(),
                        escalated_to_coordinator=True,
                        pending_escalation_takeover=True,
                        user_goal=user_goal,
                        role_mandates=role_mandates,
                        extra_routing=_role_routing_metadata(
                            dict(target, action_mode='escalate', phase_label='升级总控')
                        ),
                        stage_exec_secs=stage_exec_secs,
                        stage_uncached_tokens=stage_uncached_tokens,
                        stage_budget_bypassed=stage_budget_bypassed,
                        dynamic_review_history=review_history,
                        turn_start_head=turn_start_head,
                        extra_fields={
                            **checkpoint_progress(),
                            **({'hop_limit_kind': 'stage_budget'} if stage_budget_reached else {}),
                        },
                    )
                    return _record_dynamic_pause_checkpoint(
                        board,
                        root_sid,
                        checkpoint,
                        role_id=target['id'],
                        ledger_text=(
                            checkpoint['reason']
                            + '\n可点击「放行继续执行」继续派发，或在下方直接输入指令让主控拍板收口。'
                        ),
                    )
                total_hops += 1
                teams.update_team_state(root_sid, hop_count=total_hops)
                board.bump_event_seq()
                current_prompt = escalation_prompt
                current_role = target
                escalated_to_coordinator = True
                pending_escalation_takeover = True
                continue
            deferred_orders = '\n'.join(
                f"- @{target['mention']}：{brief[:280]}" for target, brief, *_ in delegations
            )
            archive_retry_prompt = _maybe_archive_entry_preflight(
                res, deferred_orders=deferred_orders, closing=False,
            )
            if archive_retry_prompt:
                current_prompt = f'{archive_retry_prompt}\n\n{dispatch_warning}' if dispatch_warning else archive_retry_prompt
                step_harness_override = active_override
                continue
            feedback_blocks = [dispatch_warning] if dispatch_warning else []
            resumed_first_handoff_logged = False
            prelogged_indices = set()
            resumed_first_override = None
            res_changed_files = res['changed_files']

        if (not resumed_batch and not explicit_review_requested and team_cfg.get('sync_auto_review') is not True):
            before_deflection = list(delegations)
            dag_nodes = list(res.get('dag_nodes') or ()) if isinstance(res, dict) else []
            # Dependency reviews must see the upstream write, and must settle without canceling descendants.
            dag_deps = {node['node_id']: node.get('depends_on') or () for node in dag_nodes}
            referenced = {dep for deps in dag_deps.values() for dep in deps}
            for item in delegations:
                referenced.update((item[6] or {}).get('depends_on') or ())
                referenced.update((item[7] or {}).get('depends_on') or ())
            wave_items, protected_items = [], []
            for idx, item in enumerate(delegations):
                node_id = item[0].get('_orch_node_id')
                label = (item[6] or {}).get('slice') or str(idx)
                has_deps = bool(dag_deps.get(node_id) or (item[6] or {}).get('depends_on')
                                or (item[7] or {}).get('depends_on'))
                if has_deps or node_id in referenced or label in referenced:
                    protected_items.append(item)
                else:
                    wave_items.append(item)
            kept_items, wave_deferred, deflect_notices = _deflect_unsolicited_sync_reviews(
                root_sid, wave_items, changed_files=[*turn_written_files, *res_changed_files],
                cwd=gate_cwd, turn_start_head=turn_start_head,
                orch_run_id=res.get('orchestration_run_id') if isinstance(res, dict) else None,
                deferred_review_files=deferred_review_files,
            )
            kept_items.extend(protected_items)
            kept_ids = {id(item) for item in kept_items}
            kept_node_ids = {item[0].get('_orch_node_id') for item in kept_items}
            delegations = [item for item in delegations if id(item) in kept_ids]
            deferred_to_async_review = deferred_to_async_review or wave_deferred
            if deflect_notices:
                board.bump_event_seq()
                if dag_nodes:
                    res['dag_nodes'], delegations = _prune_discarded_dag_dispatch(
                        res.get('orchestration_run_id'), dag_nodes, delegations,
                        discarded_node_ids=[node['node_id'] for node in dag_nodes
                                            if node.get('ready', not node.get('depends_on'))
                                            and id(node['delegation']) not in kept_ids
                                            and node['node_id'] not in kept_node_ids])
                feedback_blocks.extend(deflect_notices)
                if before_deflection and not delegations:
                    if sync_review_deflect_count >= 2:
                        checkpoint = dict(checkpoint_progress(), kind='sync_review_deflection_fuse',
                            checkpoint_id=uuid.uuid4().hex[:12],
                            reason='主控重复派发非受邀同步审查，已停止空转；请完成定向验证后收口。',
                            dynamic_resume_role_id=current_role['id'],
                            pending_instruction='\n\n'.join(feedback_blocks),
                            user_goal=user_goal)
                        return _record_dynamic_pause_checkpoint(
                            board, root_sid, checkpoint, role_id=current_role['id'],
                            ledger_text=checkpoint['reason'])
                    sync_review_deflect_count += 1
                    pending_coordinator_summary = True
                    current_prompt = '\n\n'.join(feedback_blocks)
                    save_coordinator_checkpoint(current_prompt, closing=True)
                    continue

        routing_items = [*delegations, *[
            entry['delegation'] for entry in res.get('dag_nodes', ())
        ]] if isinstance(res, dict) and res.get('has_dependencies') else delegations
        batch_review_role_ids = {
            item[0]['id'] for item in routing_items
            if (item[7] or {}).get('action_mode') == 'review'
        }
        batch_write_role_ids = {
            item[0]['id'] for item in routing_items
            if (item[7] or {}).get('action_mode') in {'code', 'ops'}
            or (
                not (item[7] or {}).get('action_mode')
                and item[0].get('permission_mode') in {'write', 'standard'}
            )
        }

        def _route_item(idx, item=None):
            item = delegations[idx] if item is None else item
            item_parallel = item[6] or {}
            scope_paths = item_parallel.get('scope') or item_parallel.get('scope_paths')
            slice_label = item_parallel.get('slice') or item_parallel.get('slice_label')
            with state_lock:
                written_snapshot = set(turn_written_files)
            explicit_rework = _is_aiden_code_rework(
                review_history,
                scope_paths=scope_paths,
                slice_label=slice_label,
                brief=item[1] or '',
                gate_rejects=gate_rejects,
                turn_written_files=written_snapshot,
                cwd=gate_cwd,
            )
            routed = _route_dynamic_delegation(
                item,
                coord_id,
                entry_id,
                team_cfg=team_cfg,
                write_role_ids=write_role_ids,
                is_revision=bool(
                    role_total_calls.get(item[0]['id'], 0) >= 1
                    or gate_rejects > 0
                    or _REVISION_BRIEF_RE.search(item[1] or '')
                ),
                is_rework=explicit_rework,
                batch_review_role_ids=batch_review_role_ids,
                batch_write_role_ids=batch_write_role_ids,
                root_sid=root_sid,
            )

            routed.update({key: item[0][key] for key in
                ('_orch_node_id', 'side_effect_class', '_orch_session_mode') if key in item[0]})
            if item[0].get('_orch_force_rotate_reason'):
                routed = dict(routed, _orch_force_rotate_reason=item[0]['_orch_force_rotate_reason'])
            return routed

        last_executed_role = None
        auto_rework_count = 0
        last_wave_steps = []
        design_gate_active = bool(
            design_confirmation_required
            and not design_confirmed
            and not initial_state.get('turn_read_only')
        )

        def _maybe_append_auto_chain():
            nonlocal auto_rework_count, last_wave_steps
            if pos < len(delegations) or not last_wave_steps:
                return
            completed_wave = last_wave_steps
            last_wave_steps = []
            receipt_entries = _turn_receipt_entries(root_sid, turn_start_seq, current_role['id'])
            already_reviewed_clean = _receipts_have_clean_independent_review(receipt_entries, roles_by_id, cwd=gate_cwd)
            wave_payload = _build_auto_chain_wave_payload(completed_wave)
            for step in wave_payload:
                step['changed_files'] = teams.canonicalize_workspace_paths(
                    step['changed_files'], cwd=gate_cwd, preserve_deletion_suffix=True,
                )
                step['scope_paths'] = _normalize_review_rel_paths(
                    step['scope_paths'], cwd=gate_cwd, keep_full_scope=True,
                )
            sync_review_allowed = explicit_review_requested or team_cfg.get('sync_auto_review') is True
            chain_kwargs = {
                'wave_steps': wave_payload,
                'team_cfg': team_cfg,
                'current_role': current_role,
                'write_role_ids': write_role_ids,
                'roles': {rid: r for rid, r in roles_by_id.items() if not teams.is_manual_only_role(r)},
                'auto_rework_count': auto_rework_count,
                'max_auto_rework': 1,
                'has_remaining_delegations': False,
                'has_unanswered_followups': bool(unanswered_followups),
                'budget_exhausted': (budget_hops >= hop_budget),
                'stage_budget_reached': _stage_budget_reached(),
                'gate_enabled': gate_enabled or sync_review_allowed,
                'already_reviewed_clean': already_reviewed_clean,
            }
            if _accepts_kwarg(team_policy.decide_auto_chain_next, 'explicit_code_review_requested'):
                chain_kwargs['explicit_code_review_requested'] = sync_review_allowed
            if _accepts_kwarg(team_policy.decide_auto_chain_next, 'defer_intermediate_sync_review'):
                chain_kwargs['defer_intermediate_sync_review'] = not sync_review_allowed
            # Failed verification must never spend a cold review before the coding wave is fixed.
            if any(step['has_failure_signal'] for step in wave_payload
                   if step['action_mode'] == 'code' and not step['review_gate']):
                return
            next_chain = team_policy.decide_auto_chain_next(**chain_kwargs)
            if (next_chain is None or not roles_by_id.get(next_chain['target_role_id'])
                    or teams.is_manual_only_role(roles_by_id[next_chain['target_role_id']])):
                return
            if next_chain['action'] == 'auto_review' and not sync_review_allowed:
                return
            synth_item = (
                roles_by_id[next_chain['target_role_id']],
                next_chain['brief'],
                False,
                None,
                False,
                next_chain.get('verify_mode'),
                {'scope': list(next_chain.get('scope_paths') or ())},
                {
                    'action_mode': next_chain['mode'],
                    'auto_chained_from': next_chain['auto_chained_from'],
                },
            )
            if next_chain['action'] == 'auto_review':
                expanded_items = _expand_oversized_review_delegations(
                    [synth_item],
                    root_sid=root_sid,
                    turn_start_seq=turn_start_seq,
                    cwd=gate_cwd,
                    turn_start_head=turn_start_head,
                    review_history=review_history,
                    write_role_ids=write_role_ids,
                )
                delegations.extend(expanded_items)
                for exp_target, *_, exp_routing in expanded_items:
                    if (exp_routing or {}).get('action_mode') == 'review':
                        batch_review_role_ids.add(exp_target['id'])
            else:
                if next_chain['action'] == 'auto_rework':
                    auto_rework_count += 1
                delegations.append(synth_item)
                if next_chain['mode'] in {'code', 'ops'}:
                    batch_write_role_ids.add(next_chain['target_role_id'])

        initial_delegation_count = len(delegations)
        wave_nudges = set()

        orch_run_id = (res.get('orchestration_run_id') if isinstance(res, dict) else None)

        def _cancel_dispatch(target, reason):
            runtime_bridge.cancel_dispatch_nodes(orch_run_id, [target.get('_orch_node_id')], reason=reason)

        def _dispatch_guard(idx, role):
            _refresh_ops_workspace_guard()
            if role.get('action_mode') == 'ops' and tracker.workspace_ops_blocked():
                nudge = tracker.should_soft_nudge(role, action_mode='ops')
                if role['id'] in tracker.redundant_ops_nudge_roles:
                    return False, None, ('role_stall', nudge['stall_count'], nudge['reason'])
                return False, nudge, None
            if idx in prelogged_indices:
                return False, None, None
            _, brief, _, _, _, _, parallel, routing = delegations[idx]
            intent = {
                'slice_label': parallel.get('slice'), 'scope_paths': parallel.get('scope'),
                'action_mode': role.get('action_mode'), 'brief': brief,
            }
            explicit = not resumed_batch and idx < initial_delegation_count and not routing.get('auto_chained_from')
            if wave_nudges and tracker.repeats_wave_nudge(role, wave_nudges, **intent):
                return True, None, None
            if explicit and budget_hops < hop_budget:
                nudge = tracker.should_soft_nudge(role, **intent)
                if nudge:
                    return False, nudge, None
            return False, None, tracker.should_pause(role, **intent, after_soft_nudge=explicit)

        pos = 0
        dag_nodes_from_res = (
            list(res.get('dag_nodes') or ())
            if isinstance(res, dict) and res.get('has_dependencies') and res.get('dag_nodes')
            else []
        )
        if dag_nodes_from_res and design_gate_active:
            queued_ids = {item[0].get('_orch_node_id') for item in delegations}
            runtime_bridge.cancel_dispatch_nodes(orch_run_id,
                [entry['node_id'] for entry in dag_nodes_from_res if entry['node_id'] not in queued_ids],
                reason='design_gate_pending')
        has_inline_deps = any(
            isinstance(d, (list, tuple)) and (
                (len(d) > 6 and isinstance(d[6], dict) and d[6].get('depends_on'))
                or (len(d) > 7 and isinstance(d[7], dict) and d[7].get('depends_on'))
            )
            for d in delegations
        )
        if (
            not resumed_batch
            and not design_gate_active
            and (dag_nodes_from_res or has_inline_deps)
        ):
            dag_run_id = (
                (res.get('orchestration_run_id') if isinstance(res, dict) else None)
                or f'{root_sid}:{root_req_id or "current"}'
            )
            dag_item_map = {}
            nodes_spec = []
            if dag_nodes_from_res:
                for entry in dag_nodes_from_res:
                    nid = entry['node_id']
                    d_item = entry['delegation']
                    d_target = _route_item(None, d_item)
                    d_target.update({key: d_item[0][key] for key in
                        ('_orch_node_id', 'side_effect_class', '_orch_session_mode') if key in d_item[0]})
                    d_item = (d_target, *d_item[1:])
                    d_pmeta = d_item[6] if len(d_item) > 6 and isinstance(d_item[6], dict) else {}
                    dag_item_map[nid] = (entry.get('task_id') or nid, d_item)
                    nodes_spec.append({
                        'node_id': nid,
                        'deps': list(entry.get('depends_on') or ()),
                        'task_kind': (entry.get('task') or {}).get('task_kind') or d_target.get('action_mode') or 'code',
                        'role_id': d_target['id'],
                        'scope': list(d_pmeta.get('scope') or ()),
                        'side_effect_class': (entry.get('task') or {}).get('side_effect_class')
                            or runtime_bridge.classify_checkpoint_side_effect({}, d_target).value,
                        'session_mode': entry.get('session_mode') or 'auto',
                    })
            else:
                id_by_label = {}
                raw_specs = []
                for idx, d_item in enumerate(delegations):
                    d_target = _route_item(idx)
                    d_pmeta = _normalize_parallel_meta(d_item[6] if len(d_item) > 6 else {})
                    d_rmeta = _normalize_routing_meta(d_item[7] if len(d_item) > 7 else {})
                    tid = d_pmeta.get('slice') or str(idx)
                    nid = d_target.get('_orch_node_id') or uuid.uuid4().hex
                    id_by_label[tid] = nid
                    raw_specs.append((nid, tid, (d_target, *d_item[1:]), d_pmeta, d_rmeta))
                for nid, tid, d_item, d_pmeta, d_rmeta in raw_specs:
                    d_target = d_item[0]
                    raw_deps = d_pmeta.get('depends_on') or d_rmeta.get('depends_on') or ()
                    dep_nids = [id_by_label.get(dep, dep) for dep in raw_deps]
                    smode = d_rmeta.get('session_mode') or d_pmeta.get('session_mode') or ('fresh' if d_item[4] else 'auto')
                    dag_item_map[nid] = (tid, d_item)
                    nodes_spec.append({
                        'node_id': nid,
                        'deps': dep_nids,
                        'task_kind': d_target.get('action_mode') or 'code',
                        'role_id': d_target['id'],
                        'scope': list(d_pmeta.get('scope') or ()),
                        'side_effect_class': runtime_bridge.classify_checkpoint_side_effect({}, d_target).value,
                        'session_mode': smode,
                    })

            dag_batch_id = uuid.uuid4().hex
            dep_groups = {}
            for spec in nodes_spec:
                dep_groups.setdefault(frozenset(spec['deps']), []).append(spec['node_id'])
            dag_parallel_meta = {
                nid: (f'dag:{dag_batch_id}:{idx}', len(group))
                for idx, group in enumerate(dep_groups.values()) if len(group) >= 2
                for nid in group
            }

            # Topological checkpoint order also supports the sequential legacy recovery path.
            ordered_specs, pending_specs = [], list(nodes_spec)
            while pending_specs:
                ready_specs = [s for s in pending_specs if all(
                    d in {n['node_id'] for n in ordered_specs} for d in s['deps'])]
                if not ready_specs:
                    raise ValueError('Invalid task dependency graph')
                ordered_specs.extend(ready_specs)
                pending_specs = [s for s in pending_specs if s not in ready_specs]
            dag_sub_results = {}
            dag_canceled = set()
            dag_deflected = set()
            dag_running = set()
            dag_observed_groups = set()
            dag_review_contexts = {}

            def _observe_dag_groups():
                for deps, group in dep_groups.items():
                    if deps in dag_observed_groups or not set(group) <= (
                            dag_sub_results.keys() | dag_canceled | dag_deflected):
                        continue
                    dag_observed_groups.add(deps)
                    completed = [(*dag_sub_results[nid][:3], dag_sub_results[nid][4], dag_review_contexts[nid])
                        for nid in group if nid in dag_sub_results
                        and not (dag_sub_results[nid][4].get('reply_meta') or {}).get('redundant_ops_retry_blocked')]
                    if completed:
                        observe_completed_wave(completed)

            wave_start_passed = passed_acceptance_count()
            wave_budget_charged = False
            base_hop = total_hops
            total_hops += 1
            with state_lock:
                teams.update_team_state(root_sid, hop_count=total_hops)

            def _checkpoint_dag():
                unfinished = [s['node_id'] for s in ordered_specs
                    if s['node_id'] not in dag_sub_results and s['node_id'] not in dag_canceled
                    and s['node_id'] not in dag_deflected]
                if not unfinished:
                    _save_inflight_checkpoint(root_sid, {
                        'dynamic_remaining_delegations': [], **checkpoint_progress(),
                        'dynamic_resume_role_id': current_role['id'], 'pending_coordinator_summary': True,
                        'dynamic_feedback_blocks': list(feedback_blocks), 'user_goal': user_goal,
                    }, state_lock=state_lock, preserve_attaches=True)
                    return
                active = next((nid for nid in unfinished if nid in dag_running), unfinished[0])
                item = dag_item_map[active][1]
                remaining = [_serialize_delegation_item(dag_item_map[nid][1],
                    handoff_logged=nid in dag_running) for nid in unfinished if nid != active]
                _save_inflight_checkpoint(root_sid, {
                    'dynamic_resume_role_id': item[0]['id'],
                    'dynamic_coordinator_role_id': current_role['id'],
                    'dynamic_remaining_delegations': remaining,
                    'dynamic_feedback_blocks': list(feedback_blocks), **checkpoint_progress(),
                    'dynamic_handoff_logged': active in dag_running,
                    'pending_instruction': item[1], 'allow_cli_fallback': bool(item[2]),
                    'effort_override': item[3], 'force_fresh': bool(item[4]),
                    'verify_mode': item[5], 'slice': (item[6] or {}).get('slice'),
                    'scope': list((item[6] or {}).get('scope') or ()), 'routing_meta': item[7],
                    'user_goal': user_goal, 'role_mandates': role_mandates or {},
                    'side_effect_class': item[0].get('side_effect_class'),
                }, state_lock=state_lock, preserve_attaches=True)

            def _block_dag_ops_retry(node, step_role, d_brief, d_pmeta, tid):
                with state_lock:
                    _refresh_ops_workspace_guard()
                    if step_role.get('action_mode') == 'ops' and tracker.workspace_ops_blocked():
                        nudge = tracker.should_soft_nudge(step_role, action_mode='ops')
                        sub_res = {
                            'clean_reply': nudge['reason'], 'raw_reply': nudge['reason'], 'changed_files': [],
                            'verdict': None, 'verdict_reason': '',
                            'reply_meta': dict(step_status='blocked', action_mode='ops',
                                               permission_mode=step_role.get('permission_mode'),
                                               redundant_ops_retry_blocked=True),
                        }
                        _commit_role_reply(board, root_sid, step_role, sub_res)
                        dag_sub_results[node.node_id] = (step_role, d_brief, d_pmeta, tid, sub_res)
                        feedback_blocks.append(_format_delegation_feedback(step_role, sub_res, slice_label=tid))
                        teams.append_ledger_entry(root_sid, 'handoff', nudge['reason'], role_id=current_role['id'],
                            meta={'redundant_ops_retry_blocked': True, 'to_role_id': step_role['id']})
                        failed_deps = {node.node_id}
                        for spec in ordered_specs:
                            if failed_deps.intersection(spec['deps']):
                                failed_deps.add(spec['node_id'])
                                dag_canceled.add(spec['node_id'])
                        runtime_bridge.cancel_dispatch_nodes(dag_run_id, list(failed_deps), reason='redundant_ops_retry_blocked')
                        _checkpoint_dag()
                        return {'status': 'canceled', 'summary': nudge['reason']}
                return None

            def _run_dag_node(node, *, cwd=None):
                nonlocal deferred_to_async_review
                tid, d_item = dag_item_map[node.node_id]
                d_target, d_brief, d_fallback, d_effort, d_fresh, d_verify, d_pmeta, d_rmeta = d_item
                d_pmeta = _normalize_parallel_meta(d_pmeta)
                d_rmeta = _normalize_routing_meta(d_rmeta)
                step_role = dict(d_target, _orch_node_id=node.node_id)
                if cwd and cwd != gate_cwd:
                    step_role['_orch_cwd'] = cwd
                d_smode = d_rmeta.get('session_mode') or d_pmeta.get('session_mode')
                parallel_batch_id, parallel_size = dag_parallel_meta.get(node.node_id, (None, None))
                blocked_result = _block_dag_ops_retry(node, step_role, d_brief, d_pmeta, tid)
                if blocked_result is not None:
                    return blocked_result
                with state_lock:
                    if (not explicit_review_requested and team_cfg.get('sync_auto_review') is not True
                            and d_rmeta.get('action_mode') == 'review'
                            and not d_rmeta.get('force_sync_review') and not d_rmeta.get('auto_chained_from')):
                        kept, wave_deferred, deflect_notices = _deflect_unsolicited_sync_reviews(
                            root_sid, [d_item], changed_files=[*turn_written_files, *res_changed_files],
                            cwd=cwd or gate_cwd, turn_start_head=turn_start_head, orch_run_id=None,
                            deferred_review_files=deferred_review_files, cancel_node=False,
                        )
                        if not kept:
                            deferred_to_async_review = deferred_to_async_review or wave_deferred
                            feedback_blocks.extend(n for n in deflect_notices if n not in feedback_blocks)
                            board.bump_event_seq()
                            dag_deflected.add(node.node_id)
                            _observe_dag_groups()
                            _checkpoint_dag()
                            return {'status': 'completed',
                                    'summary': deflect_notices[0] if deflect_notices else '非受邀同步审查已转轨',
                                    'verdict': '', 'outputs': {'deferred_to_async_review': bool(wave_deferred),
                                                              'deflected_sync_review': True}}
                    step_role, step_options = _prepare_dynamic_step_role(board, step_role, d_effort, worker_executor)
                    rev_ctx = _prepare_review_step_context(
                        board, root_sid, cwd or gate_cwd, turn_start_seq, step_role, step_options,
                        brief=d_brief, effort_override=d_effort, force_fresh=d_fresh,
                        slice_label=d_pmeta.get('slice') or tid, scope_paths=list(d_pmeta.get('scope') or ()),
                        review_history=review_history, worker_executor=worker_executor,
                        turn_start_head=turn_start_head, team_cfg=team_cfg,
                    )
                    step_role = rev_ctx['step_role']
                    teams.append_ledger_entry(root_sid, 'handoff', d_brief[:280], role_id=current_role['id'],
                        meta=_build_handoff_meta(current_role, step_role, step_role,
                            changed_files=res_changed_files, effort_override=d_effort, force_fresh=d_fresh, verify_mode=d_verify,
                            parallel_batch_id=parallel_batch_id, parallel_size=parallel_size,
                            slice_label=d_pmeta.get('slice') or tid, scope_paths=d_pmeta.get('scope') or []))
                    board.bump_event_seq()
                    dag_running.add(node.node_id)
                    _checkpoint_dag()
                stage_t0 = time.monotonic()
                t0 = time.time()
                sub_res = _execute_role_step(
                    board,
                    root_sid,
                    team_cfg,
                    step_role,
                    d_brief,
                    allow_delegation=False,
                    expect_verdict=bool(step_role.get('review_gate') or
                        teams.normalize_action_mode(step_role.get('action_mode')) == 'review'),
                    codex_options=rev_ctx['codex_options'],
                    review_diff_context=rev_ctx['diff_context'], review_warm_reuse=rev_ctx['warm_reuse'],
                    review_round=rev_ctx['review_round'], prior_review_findings=rev_ctx['prior_review_findings'],
                    review_diff_truncated=rev_ctx.get('review_diff_truncated', False),
                    review_diff_mode=rev_ctx.get('review_diff_mode'),
                    review_snapshot_incremental=rev_ctx.get('review_snapshot_incremental', False),
                    step_index=base_hop + 1,
                    total_steps=None,
                    user_goal=user_goal,
                    role_mandates=role_mandates,
                    allow_cli_fallback=d_fallback,
                    effort_override=d_effort,
                    root_req_id=root_req_id,
                    stop_event=stop_event,
                    worker_executor=worker_executor,
                    turn_start_seq=turn_start_seq,
                    force_fresh=bool(d_fresh or (cwd and cwd != gate_cwd)),
                    session_mode=d_smode,
                    parallel_group=True,
                    parallel_batch_id=parallel_batch_id,
                    parallel_size=parallel_size,
                    defer_commit=True,
                    state_lock=state_lock,
                    verify_mode=d_verify,
                    slice_label=d_pmeta.get('slice') or tid,
                    scope_paths=list(d_pmeta.get('scope') or ()),
                )
                t1 = time.time()
                sub_meta = sub_res.get('reply_meta') or {}
                st = sub_meta.get('step_status') or ('failed' if sub_meta.get('worker_error') else 'ok')
                with state_lock:
                    _commit_role_reply(board, root_sid, step_role, sub_res)
                    track_step_writer(step_role, sub_res, cwd=cwd or gate_cwd)
                    _accumulate_stage_usage([sub_res], stage_t0)
                    _record_review_history_entry(review_history, rev_ctx['rkey'], sub_res, step_role,
                        warm_reuse=rev_ctx['warm_reuse'], scope_paths=d_pmeta.get('scope') or [],
                        reviewed_files=rev_ctx.get('reviewed_files'), cwd=cwd or gate_cwd)
                    if rev_ctx['rkey'] is not None:
                        _persist_recent_review_history(root_sid, review_history)
                    dag_sub_results[node.node_id] = (step_role, d_brief, d_pmeta, tid, sub_res)
                    dag_review_contexts[node.node_id] = rev_ctx
                    dag_running.discard(node.node_id)
                    if st in ('failed', 'blocked'):
                        failed_deps = {node.node_id}
                        for spec in ordered_specs:
                            if failed_deps.intersection(spec['deps']):
                                failed_deps.add(spec['node_id'])
                                dag_canceled.add(spec['node_id'])
                    _observe_dag_groups()
                    feedback_blocks.append(_format_delegation_feedback(
                        step_role, sub_res, slice_label=d_pmeta.get('slice') or tid))
                    _checkpoint_dag()
                telem = runtime_bridge._extract_node_telemetry(sub_res, step_role, t0, t1)
                tm = sub_meta.get('turn_metrics') if isinstance(sub_meta.get('turn_metrics'), dict) else {}
                usage = (
                    sub_meta.get('usage') if isinstance(sub_meta.get('usage'), dict)
                    else (tm.get('usage') if isinstance(tm.get('usage'), dict) else {})
                )
                return {
                    'status': 'failed' if st in ('failed', 'blocked') else 'completed',
                    'summary': sub_res.get('clean_reply') or '',
                    'verdict': sub_res.get('verdict') or sub_meta.get('verdict') or '',
                    'usage': dict(usage),
                    'rotation_reason': telem.get('rotation_reason') or '',
                    'handoff_id': telem.get('handoff_id') or '',
                    'model': telem.get('model') or '',
                    'host': telem.get('host') or '',
                    'telemetry': telem,
                }

            dag_outcome = runtime_bridge.execute_structured_dag(
                dag_run_id,
                nodes_spec,
                _run_dag_node,
                workspace_cwd=gate_cwd,
                enable_cow_parallel_write=bool(not callable(worker_executor) or team_cfg.get('orchestration_cow_enabled')),
                max_workers=max(2, min(4, len(nodes_spec))),
                cancel_event=stop_event,
            )
            integration = dag_outcome.get('integration')
            if integration is not None and not getattr(integration, 'ok', True):
                feedback_blocks.append('并行写合龙冲突（主工作区未落盘）：' + str(getattr(integration, 'conflicts', ())))
            for spec in nodes_spec:
                nid = spec['node_id']
                if nid in dag_sub_results:
                    step_role, d_brief, d_pmeta, tid, sub_res = dag_sub_results[nid]
                    track_step_writer(step_role, sub_res)
                    last_executed_role = step_role
                    role_total_calls[step_role['id']] = role_total_calls.get(step_role['id'], 0) + 1
            dag_canceled.update(dag_outcome.get('canceled_node_ids') or ())
            _observe_dag_groups()
            if dag_canceled:
                canceled_labels = [dag_item_map[s['node_id']][0] for s in ordered_specs if s['node_id'] in dag_canceled]
                if canceled_labels:
                    feedback_blocks.append(f"【DAG 下游已取消】因前置依赖失败，已跳过下游节点：{'、'.join(canceled_labels)}。")
            with state_lock:
                _checkpoint_dag()
            pos = len(delegations)
            if dag_canceled or (integration is not None and not getattr(integration, 'ok', True)):
                closing_disqualified = True
            else:
                # Feed only terminal DAG nodes into the same bounded auto-chain used by ordinary waves.
                nonterminal = {dep for spec in nodes_spec for dep in spec['deps']}
                last_wave_steps = [
                    (step_role, d_brief, d_pmeta, sub_res, {})
                    for nid, (step_role, d_brief, d_pmeta, _, sub_res) in dag_sub_results.items()
                    if nid not in nonterminal and not (sub_res.get('reply_meta') or {}).get('redundant_ops_retry_blocked')
                ]
                _maybe_append_auto_chain()

        while pos < len(delegations):
            last_wave_steps = []
            target_role, brief, allow_cli_fallback, effort_override, force_fresh, explicit_verify, parallel_meta, routing_meta = delegations[pos]
            routed_role = _route_item(pos)
            skip_handoff_log = pos in prelogged_indices
            budget_exhausted = budget_hops >= hop_budget
            prior_calls = role_total_calls.get(routed_role['id'], 0)
            is_rev = bool(prior_calls >= 1 or gate_rejects > 0 or _REVISION_BRIEF_RE.search(brief or ''))
            eff_verify, eff_verify_source = _resolve_step_verify_mode(
                routed_role,
                explicit_verify,
                brief=brief,
                user_goal=user_goal,
                prior_calls=prior_calls,
                is_revision=is_rev,
            )
            if design_gate_active and _is_mutating_delegation(routed_role, routing_meta, brief):
                runtime_bridge.cancel_dispatch_nodes(orch_run_id,
                    [item[0].get('_orch_node_id') for item in delegations[pos:]], reason='design_gate_pending')
                if isinstance(res, dict):
                    clean_reply_text = (res.get('clean_reply') or '').strip()
                    spec_text_val = (res.get('spec_text') or '').strip()
                else:
                    prior_coord_replies = [
                        e for e in (teams.list_ledger_entries(root_sid, after_seq=turn_start_seq) or [])
                        if e.get('entry_kind') == 'role_reply' and e.get('role_id') == current_role['id']
                    ]
                    raw_last = (prior_coord_replies[-1].get('text') or '') if prior_coord_replies else ''
                    _, raw_last_no_spec = teams.extract_and_strip_spec(raw_last)
                    clean_reply_text = teams.clean_display_reply(raw_last_no_spec).strip()
                    spec_text_val = (teams.latest_turn_spec(root_sid, after_seq=turn_start_seq) or '').strip()
                if spec_text_val and spec_text_val not in clean_reply_text:
                    proposal_raw = (
                        f"{clean_reply_text}\n\n### 方案与施工契约\n{spec_text_val}".strip()
                        if clean_reply_text else f"### 方案与施工契约\n{spec_text_val}"
                    )
                else:
                    proposal_raw = clean_reply_text
                if len(proposal_raw) > 8000:
                    design_proposal = proposal_raw[:7999].rstrip() + '…'
                else:
                    design_proposal = proposal_raw
                pending_wave_preview = []
                for k in range(pos, len(delegations)):
                    _, k_brief, _, _, _, _, k_pmeta, k_rmeta = delegations[k]
                    k_routed = _route_item(k)
                    k_action = teams.normalize_action_mode((k_rmeta or {}).get('action_mode') or k_routed.get('action_mode'))
                    pending_wave_preview.append({
                        'role_id': k_routed['id'],
                        'mention': k_routed['mention'],
                        'role_name': k_routed['name'],
                        'action_mode': k_action,
                        'slice': (k_pmeta or {}).get('slice') or '',
                        'scope': list((k_pmeta or {}).get('scope') or ()),
                        'brief': ' '.join((k_brief or '').split())[:220],
                    })
                cp_summary = (clean_reply_text or design_proposal)[:1200].strip()
                raw_feishu = design_proposal or cp_summary
                feishu_summary = raw_feishu[:1399].rstrip() + '…' if len(raw_feishu) > 1400 else raw_feishu
                remaining_ser = [
                    _serialize_delegation_item(delegations[k], handoff_logged=False)
                    for k in range(pos + 1, len(delegations))
                ]
                pause_reason = (
                    f"@{current_role['mention']} 已完成只读方案规划，等待你确认后派发编码波次"
                    f"（待执行 {len(pending_wave_preview)} 项工单，首棒 @{routed_role['mention']}）。"
                )
                checkpoint = _build_dynamic_guard_checkpoint(
                    kind='design_confirm',
                    target_role=routed_role,
                    reason=pause_reason,
                    pending_instruction=brief,
                    coordinator_role_id=current_role['id'],
                    remaining_delegations=remaining_ser,
                    feedback_blocks=feedback_blocks,
                    total_hops=total_hops,
                    budget_hops=budget_hops,
                    hop_budget=hop_budget,
                    convergence_state=tracker.checkpoint_state(),
                    escalated_to_coordinator=escalated_to_coordinator,
                    allow_cli_fallback=allow_cli_fallback,
                    effort_override=effort_override,
                    force_fresh=force_fresh,
                    verify_mode=eff_verify,
                    parallel_meta=parallel_meta,
                    routing_meta=routing_meta,
                    user_goal=user_goal,
                    role_mandates=role_mandates,
                    stage_exec_secs=stage_exec_secs,
                    stage_uncached_tokens=stage_uncached_tokens,
                    stage_budget_bypassed=stage_budget_bypassed,
                    dynamic_review_history=review_history,
                    turn_start_head=turn_start_head,
                    extra_fields={
                        **checkpoint_progress(),
                        'summary': cp_summary,
                        'feishu_summary': feishu_summary,
                        'design_proposal': design_proposal,
                        'pending_wave_preview': pending_wave_preview,
                        'has_pending_wave': True,
                        'design_coordinator_role_id': current_role['id'],
                        'design_coordinator_mention': current_role['mention'],
                        'design_coordinator_name': current_role['name'],
                    },
                )
                return _record_dynamic_pause_checkpoint(
                    board,
                    root_sid,
                    checkpoint,
                    role_id=current_role['id'],
                    ledger_text=pause_reason,
                )
            if (
                routed_role.get('review_gate') and routed_role['id'] in write_role_ids
                and (not closing_step or not budget_exhausted or skip_handoff_log)
            ):
                # Report invalid orders in the current batch, then honor the guard on further dispatch.
                if not skip_handoff_log and not budget_exhausted:
                    total_hops += 1
                    budget_hops += 1
                    teams.update_team_state(root_sid, hop_count=total_hops, budget_hop_count=budget_hops)
                closing_disqualified = True
                feedback = (
                    f"已阻止 @{routed_role['mention']} 审查自己在本轮的改动。"
                    '请将代码审查转交给本轮未参与写入的异构角色复核。'
                )
                meta = _build_handoff_meta(
                    current_role, routed_role, routed_role,
                    changed_files=res_changed_files, effort_override=effort_override,
                )
                teams.append_ledger_entry(
                    root_sid, 'handoff', feedback, role_id=current_role['id'],
                    meta=dict(meta, self_review_blocked=True),
                )
                _cancel_dispatch(target_role, 'self_review_blocked')
                board.bump_event_seq()
                feedback_blocks.append(feedback)
                pos += 1
                continue
            convergence_scope = {'slice_label': parallel_meta.get('slice'), 'scope_paths': parallel_meta.get('scope')}
            repeated_nudge, nudge, convergence_pause = _dispatch_guard(pos, routed_role)
            if repeated_nudge:
                _cancel_dispatch(target_role, 'repeated_nudge')
                closing_disqualified = True
                feedback_blocks.append(
                    f"已跳过同一波次内重复派发给 @{routed_role['mention']} 的工单「{brief[:120]}」。"
                    '请先处理本波的纠偏反馈。'
                )
                pos += 1
                continue
            if nudge:
                _cancel_dispatch(target_role, 'soft_nudge')
                closing_disqualified = True
                redundant_ops = nudge.get('redundant_ops_retry')
                tracker.mark_soft_nudged(routed_role['id'], **convergence_scope, nudge=nudge)
                wave_nudges.add(tracker.wave_nudge_key(routed_role, nudge['stall_kind'], nudge['work_unit_key']))
                if redundant_ops:
                    tracker.mark_redundant_ops_nudged(routed_role['id'])
                if redundant_ops and not budget_exhausted:
                    total_hops += 1
                    budget_hops += 1
                    teams.update_team_state(root_sid, hop_count=total_hops, budget_hop_count=budget_hops)
                if redundant_ops and nudge.get('external_ops_blocker'):
                    feedback = (nudge['reason'] + '请先说明外部卡点，改用可核验的新证据推进，'
                                '或请用户选择换方案、跳过还是继续；无需修改本地代码。')
                    nudge_meta = {'redundant_ops_retry_blocked': True, 'external_ops_blocker': True}
                elif redundant_ops:
                    feedback = (
                        f"已拦截无源码改动的重复只读回归（@{routed_role['mention']} 已在相同工作区连续执行 2 轮 ops 仍未通过）。"
                        '严禁继续空转重跑赌运气；请立即按失败日志派发一次性代码/测试修复工单，或向用户说明明确外部阻塞。'
                    )
                    nudge_meta = {'redundant_ops_retry_blocked': True}
                else:
                    signature = nudge.get('failure_signature') or {}
                    failure_label = signature.get('label') or signature.get('key')
                    status_note = '最近一次执行有仓库变动。' if nudge.get('has_state_mutation') else '最近一次执行未检测到仓库变动。'
                    failure_note = f'故障签名为「{failure_label}」。' if failure_label else ''
                    feedback = f"已向主控请求调整 @{routed_role['mention']} 的工单。{nudge['reason']}{status_note}{failure_note}"
                    nudge_meta = {
                        'soft_convergence_nudge': True,
                        'stall_kind': nudge['stall_kind'],
                        'stall_count': nudge['stall_count'],
                        'reason': nudge['reason'],
                        'has_state_mutation': nudge.get('has_state_mutation', False),
                        **({'failure_signature': signature} if signature else {}),
                    }
                meta = _build_handoff_meta(
                    current_role, routed_role, routed_role,
                    changed_files=res_changed_files, effort_override=effort_override,
                    slice_label=convergence_scope['slice_label'], scope_paths=convergence_scope['scope_paths'],
                )
                teams.append_ledger_entry(
                    root_sid, 'handoff', feedback, role_id=current_role['id'],
                    meta=dict(meta, **nudge_meta),
                )
                board.bump_event_seq()
                if architect_active:
                    feedback += '\n' + teams.architect_first_principles_nudge('soft_nudge')
                feedback_blocks.append(feedback)
                pos += 1
                continue
            if convergence_pause:
                stall_kind, stall_count, reason = convergence_pause
                remaining_ser = [
                    _serialize_delegation_item(delegations[k], handoff_logged=(k in prelogged_indices))
                    for k in range(pos + 1, len(delegations))
                ]
                checkpoint = _build_dynamic_guard_checkpoint(
                    kind='convergence_guard',
                    target_role=routed_role,
                    reason=reason,
                    pending_instruction=brief,
                    coordinator_role_id=current_role['id'],
                    remaining_delegations=remaining_ser,
                    feedback_blocks=feedback_blocks,
                    total_hops=total_hops,
                    budget_hops=budget_hops,
                    hop_budget=hop_budget,
                    stall_count=stall_count,
                    stall_limit=role_cycle_limit,
                    stall_kind=stall_kind,
                    coordinator_summary=(res.get('clean_reply') or '') if isinstance(res, dict) else '',
                    stall_trace=tracker.stall_trace_for(routed_role, stall_kind, **convergence_scope),
                    convergence_state=tracker.checkpoint_state(),
                    escalated_to_coordinator=escalated_to_coordinator,
                    allow_cli_fallback=allow_cli_fallback,
                    effort_override=effort_override,
                    force_fresh=force_fresh,
                    verify_mode=eff_verify,
                    parallel_meta=parallel_meta,
                    routing_meta=routing_meta,
                    user_goal=user_goal,
                    role_mandates=role_mandates,
                    stage_exec_secs=stage_exec_secs,
                    stage_uncached_tokens=stage_uncached_tokens,
                    stage_budget_bypassed=stage_budget_bypassed,
                    dynamic_review_history=review_history,
                    turn_start_head=turn_start_head,
                    extra_fields=checkpoint_progress(),
                )
                return _record_dynamic_pause_checkpoint(
                    board,
                    root_sid,
                    checkpoint,
                    role_id=routed_role['id'],
                    ledger_text=checkpoint['reason'] + '\n可点击「继续执行下一轮」放行，或在下方直接输入指令让主控拍板收口。',
                )

            _maybe_emit_stage_duration_notice(routed_role['mention'])
            stage_budget_reached = _stage_budget_reached()
            if (budget_exhausted or stage_budget_reached) and not skip_handoff_log:
                pending_count = len(delegations) - pos
                remaining_ser = [
                    _serialize_delegation_item(delegations[k], handoff_logged=(k in prelogged_indices))
                    for k in range(pos + 1, len(delegations))
                ]
                guard_reason = (
                    _stage_budget_reason(routed_role['mention'])
                    if stage_budget_reached
                    else _hop_limit_reason(
                        total_hops, budget_hops, hop_budget, pending_count, routed_role['mention'],
                    )
                )
                checkpoint = _build_dynamic_guard_checkpoint(
                    kind='hop_limit_guard',
                    target_role=routed_role,
                    reason=guard_reason,
                    pending_instruction=brief,
                    coordinator_role_id=current_role['id'],
                    remaining_delegations=remaining_ser,
                    feedback_blocks=feedback_blocks,
                    total_hops=total_hops,
                    budget_hops=budget_hops,
                    hop_budget=hop_budget,
                    pending_count=pending_count,
                    convergence_state=tracker.checkpoint_state(),
                    escalated_to_coordinator=escalated_to_coordinator,
                    allow_cli_fallback=allow_cli_fallback,
                    effort_override=effort_override,
                    force_fresh=force_fresh,
                    verify_mode=eff_verify,
                    parallel_meta=parallel_meta,
                    routing_meta=routing_meta,
                    user_goal=user_goal,
                    role_mandates=role_mandates,
                    stage_exec_secs=stage_exec_secs,
                    stage_uncached_tokens=stage_uncached_tokens,
                    stage_budget_bypassed=stage_budget_bypassed,
                    dynamic_review_history=review_history,
                    turn_start_head=turn_start_head,
                    extra_fields={
                        **checkpoint_progress(),
                        **({'hop_limit_kind': 'stage_budget'} if stage_budget_reached else {}),
                    },
                )
                return _record_dynamic_pause_checkpoint(
                    board,
                    root_sid,
                    checkpoint,
                    role_id=routed_role['id'],
                    ledger_text=(
                        checkpoint['reason']
                        + '\n可点击「放行继续执行」继续派发，或在下方直接输入指令让主控拍板收口。'
                    ),
                )

            can_batch_base = (
                not skip_handoff_log
                and not (pos == 0 and resumed_first_override is not None)
                and parallel_meta.get('parallel') is not False
            )
            batch_end = pos + 1
            batch_routed = [routed_role]
            if can_batch_base:
                if routed_role.get('permission_mode') != 'write':
                    batch_cap = MAX_PARALLEL_NONWRITE_BATCH
                    batch_role_counts = {routed_role['id']: 1}
                    batch_writer_ids = {routed_role['id']} if routed_role.get('permission_mode') == 'standard' else set()
                    while batch_end < len(delegations) and (batch_end - pos) < batch_cap:
                        if batch_end in prelogged_indices:
                            break
                        cand_role = _route_item(batch_end)
                        cand_meta = delegations[batch_end][6]
                        cand_rid = cand_role['id']
                        if cand_role.get('review_gate') and (cand_rid in write_role_ids or cand_rid in batch_writer_ids):
                            break
                        if cand_role.get('permission_mode') == 'write':
                            break
                        if design_gate_active and _is_mutating_delegation(
                            cand_role, delegations[batch_end][7], delegations[batch_end][1],
                        ):
                            break
                        if cand_meta.get('parallel') is False:
                            break
                        if cand_role.get('permission_mode') != 'read_only' and batch_role_counts.get(cand_rid, 0) >= 1:
                            break
                        if any(_dispatch_guard(batch_end, cand_role)):
                            break
                        batch_role_counts[cand_rid] = batch_role_counts.get(cand_rid, 0) + 1
                        if cand_role.get('permission_mode') == 'standard':
                            batch_writer_ids.add(cand_rid)
                        batch_routed.append(cand_role)
                        batch_end += 1
                else:
                    head_scope = parallel_meta.get('scope') or []
                    if not routed_role.get('review_gate') and teams.is_narrow_scope(head_scope):
                        batch_cap = MAX_PARALLEL_WRITE_BATCH
                        batch_scopes = [head_scope]
                        while batch_end < len(delegations) and (batch_end - pos) < batch_cap:
                            if batch_end in prelogged_indices:
                                break
                            cand_role = _route_item(batch_end)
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
                            if any(_dispatch_guard(batch_end, cand_role)):
                                break
                            batch_scopes.append(cand_scope)
                            batch_routed.append(cand_role)
                            batch_end += 1

            batch = delegations[pos:batch_end]
            original_checkpoint = None
            existing_delegation_count = len(delegations)

            def respond(spec):
                nonlocal original_checkpoint, closing_disqualified
                closing_disqualified = True
                if original_checkpoint is None:
                    state = (teams.get_team_session(root_sid) or {}).get('state') or {}
                    original_checkpoint = state.get('inflight_checkpoint')
                respond_mid_turn(spec, delegations, feedback_blocks)
                if isinstance(original_checkpoint, dict):
                    persist_mid_turn_checkpoint(
                        original_checkpoint, len(batch), delegations[existing_delegation_count:], feedback_blocks,
                    )

            def record_canceled(handle, changes=None):
                nonlocal last_executed_role, closing_disqualified
                last_executed_role = handle.role
                closing_disqualified = True
                note = _canceled_subtask_feedback(handle)
                feedback_blocks.append(note)
                changes = changes or {}
                files = changes.get('scoped_changed_files')
                if files is None:
                    files = changes.get('changed_files') or []
                external = changes.get('external_changed_files') or []
                commit_deltas = changes.get('commit_deltas') or []
                attributed = _step_changed_files(changes, scoped=True)
                if attributed or commit_deltas:
                    role = handle.role
                    tracked_doc_fetch = changes.get('tracked_doc_fetch_paths') or ()
                    track_writer(role['id'], role['permission_mode'], attributed, tracked_doc_fetch)
                    teams.append_ledger_entry(
                        root_sid, 'role_reply', note, role_id=role['id'],
                        meta={
                            'is_intermediate': True, 'canceled_by_coordinator': True,
                            'slot_id': handle.slot_id, 'task_id': handle.task_id,
                            'permission_mode': role['permission_mode'],
                            'changed_files': changes.get('changed_files') or [],
                            'scoped_changed_files': files, 'external_changed_files': external,
                            **({'commit_deltas': commit_deltas} if commit_deltas else {}),
                            **({'tracked_doc_fetch_paths': tracked_doc_fetch} if tracked_doc_fetch else {}),
                        },
                    )
                    board.bump_event_seq()

            if not skip_handoff_log:
                wave_budget_charged = False
            wave_start_passed = passed_acceptance_count()
            # Keep the checkpoint, handoff and convergence brief independent of the delivery notice.
            batch_restart_context, restart_context = restart_context, ''
            if len(batch) == 1:
                step_role, codex_options = _prepare_dynamic_step_role(board, routed_role, effort_override, worker_executor)
                single_slice = parallel_meta.get('slice')
                single_scope = list(parallel_meta.get('scope') or ())
                rev_ctx = _prepare_review_step_context(
                    board, root_sid, gate_cwd, turn_start_seq, step_role, codex_options,
                    brief=brief,
                    effort_override=effort_override,
                    force_fresh=force_fresh,
                    slice_label=single_slice,
                    scope_paths=single_scope,
                    review_history=review_history,
                    worker_executor=worker_executor,
                    turn_start_head=turn_start_head,
                    team_cfg=team_cfg,
                )
                step_role = rev_ctx['step_role']
                codex_options = rev_ctx['codex_options']
                if not skip_handoff_log:
                    total_hops += 1
                    teams.update_team_state(root_sid, hop_count=total_hops)
                    teams.append_ledger_entry(
                        root_sid,
                        'handoff',
                        brief[:280],
                        role_id=current_role['id'],
                        meta=_build_handoff_meta(
                            current_role,
                            step_role,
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
                remaining_live = [
                    _serialize_delegation_item(delegations[k], handoff_logged=(k in prelogged_indices))
                    for k in range(pos + 1, len(delegations))
                ]
                _save_inflight_checkpoint(root_sid, {
                    'dynamic_resume_role_id': step_role['id'],
                    'dynamic_coordinator_role_id': current_role['id'],
                    'dynamic_remaining_delegations': remaining_live,
                    'dynamic_feedback_blocks': list(feedback_blocks),
                    **checkpoint_progress(),
                    'dynamic_handoff_logged': True,
                    'escalated_to_coordinator': escalated_to_coordinator,
                    'allow_cli_fallback': bool(allow_cli_fallback),
                    'effort_override': effort_override,
                    **({'force_fresh': True} if force_fresh else {}),
                    **({'verify_mode': eff_verify} if eff_verify else {}),
                    **({'slice': single_slice} if single_slice else {}),
                    **({'scope': list(single_scope)} if single_scope else {}),
                    **({'parallel': False} if parallel_meta.get('parallel') is False else {}),
                    **({'routing_meta': routing_meta} if routing_meta else {}),
                    'pending_instruction': brief,
                    'user_goal': user_goal,
                    'role_mandates': role_mandates or {},
                }, state_lock=state_lock)
                sub_attach = _pop_resume_worker_attach(resume_worker_attaches, step_role['id'], slice_label=single_slice)
                sub_t0 = time.monotonic()
                subtask = _SubtaskHandle(step_role['id'], step_role, brief, single_slice)

                def run_single(_, handle):
                    return _execute_role_step(
                        board,
                        root_sid,
                        team_cfg,
                        step_role,
                        brief + batch_restart_context,
                        allow_delegation=False,
                        expect_verdict=bool(step_role.get('review_gate')),
                        step_index=total_hops + 1,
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
                        session_mode=(routing_meta or {}).get('session_mode') or (parallel_meta or {}).get('session_mode'),
                        state_lock=state_lock,
                        verify_mode=eff_verify,
                        verify_source=eff_verify_source,
                        slice_label=single_slice,
                        scope_paths=single_scope,
                        worker_binding_role_id=step_role.get('worker_binding_role_id'),
                        resume_attach=sub_attach,
                        inflight_attach_key=_worker_attach_key(step_role['id'], slice_label=single_slice),
                        review_diff_context=rev_ctx['diff_context'],
                        review_warm_reuse=rev_ctx['warm_reuse'],
                        review_round=rev_ctx['review_round'],
                        prior_review_findings=rev_ctx['prior_review_findings'],
                        review_diff_truncated=rev_ctx.get('review_diff_truncated', False),
                        review_diff_mode=rev_ctx.get('review_diff_mode'),
                        review_snapshot_incremental=rev_ctx.get('review_snapshot_incremental', False),
                        cancel_event=handle.cancel_event,
                        on_worker_bound=lambda sid: _bind_subtask_worker(board, ctx, handle, sid),
                        defer_commit=True,
                    )

                _run_team_subtasks(ctx, [subtask], run_single, respond)
                _check_step_cancellation(stop_event)
                try:
                    sub_res = subtask.future.result()
                    if subtask.canceled_by_coordinator:
                        raise _SubtaskCanceledByCoordinator(sub_res['reply_meta'])
                except _SubtaskCanceledByCoordinator as canceled:
                    record_canceled(subtask, canceled.step_changes)
                    _accumulate_stage_usage([], sub_t0)
                    sync_stage_acceptance()
                    pos = batch_end
                    continue
                except _HarnessUnavailablePause as pause:
                    remaining_ser = [
                        _serialize_delegation_item(delegations[k], handoff_logged=(k in prelogged_indices))
                        for k in range(pos + 1, len(delegations))
                    ]
                    return _record_harness_pause_checkpoint(
                        board,
                        root_sid,
                        pause,
                        dynamic_resume_role_id=step_role['id'],
                        dynamic_coordinator_role_id=current_role['id'],
                        dynamic_remaining_delegations=remaining_ser,
                        dynamic_feedback_blocks=feedback_blocks,
                        **checkpoint_progress(),
                        dynamic_handoff_logged=True,
                        escalated_to_coordinator=escalated_to_coordinator,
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
                _commit_role_reply(board, root_sid, step_role, sub_res, clear_active_worker=True)
                _accumulate_stage_usage([sub_res], sub_t0)
                _record_review_history_entry(
                    review_history, rev_ctx['rkey'], sub_res, step_role,
                    warm_reuse=rev_ctx['warm_reuse'],
                    scope_paths=single_scope,
                    reviewed_files=rev_ctx.get('reviewed_files'),
                    cwd=gate_cwd,
                )
                if rev_ctx['rkey'] is not None:
                    _persist_recent_review_history(root_sid, review_history)
                track_step_writer(step_role, sub_res)
                last_executed_role = step_role
                role_total_calls[step_role['id']] = prior_calls + 1
                observe_completed_wave([(step_role, brief, parallel_meta, sub_res, rev_ctx)])
                feedback_blocks.append(_format_delegation_feedback(step_role, sub_res, slice_label=single_slice))
                last_wave_steps = [(step_role, brief, parallel_meta, sub_res, rev_ctx)]
                sub_status, _ = _step_status_and_progress(
                    sub_res.get('raw_reply') or sub_res.get('clean_reply') or '',
                    sub_res.get('reply_meta'),
                )
                if sub_status in {'failed', 'blocked'} and batch_end < len(delegations):
                    skipped_labels = []
                    for rem in delegations[batch_end:]:
                        rem_role = rem[0]
                        rem_pmeta = rem[6] if len(rem) > 6 and isinstance(rem[6], dict) else {}
                        rem_mention = rem_role.get('mention') or rem_role.get('id') or 'worker'
                        rem_slice = str(rem_pmeta.get('slice') or '').strip()
                        skipped_labels.append(f"@{rem_mention}（{rem_slice}）" if rem_slice else f"@{rem_mention}")
                    feedback_blocks.append(
                        f"【串行委派已熔断】前置步骤 @{step_role['mention']} 回报状态为 `{sub_status}`，"
                        f"已跳过后续依赖工单（{'、'.join(skipped_labels)}）并立即交回主控决策。"
                    )
                    pos = len(delegations)
                    break
                pos = batch_end
                _maybe_append_auto_chain()
                continue

            batch_id = uuid.uuid4().hex[:10]
            batch_size = len(batch)
            is_parallel_write_batch = routed_role.get('permission_mode') == 'write'
            write_plan = None
            batch_routed = _rebalance_parallel_batch_efforts(batch, batch_routed)
            prepared = [
                _prepare_dynamic_step_role(board, batch_routed[b_idx], item[3], worker_executor)
                for b_idx, item in enumerate(batch)
            ]
            used_warm_bindings = set()
            batch_review_ctx = []
            for b_idx, item in enumerate(batch):
                s_role, c_opts = prepared[b_idx]
                b_pmeta = item[6]
                rev_ctx = _prepare_review_step_context(
                    board, root_sid, gate_cwd, turn_start_seq, s_role, c_opts,
                    brief=item[1],
                    effort_override=item[3],
                    force_fresh=item[4],
                    slice_label=b_pmeta.get('slice'),
                    scope_paths=list(b_pmeta.get('scope') or ()),
                    review_history=review_history,
                    worker_executor=worker_executor,
                    used_warm_bindings=used_warm_bindings,
                    turn_start_head=turn_start_head,
                    team_cfg=team_cfg,
                )
                prepared[b_idx] = (rev_ctx['step_role'], rev_ctx['codex_options'])
                batch_review_ctx.append(rev_ctx)

            batch_role_totals = {}
            for s_role, _ in prepared:
                rid = s_role['id']
                batch_role_totals[rid] = batch_role_totals.get(rid, 0) + 1
            reserved_bindings = {
                batch_review_ctx[i]['warm_binding_id']
                for i in range(len(batch))
                if batch_review_ctx[i]['warm_binding_id'] is not None
            }
            role_ordinals_seen = {}
            binding_ordinals_seen = {}
            batch_slot_infos = []
            for b_idx, item in enumerate(batch):
                b_pmeta = item[6]
                s_role = prepared[b_idx][0]
                rid = s_role['id']
                warm_binding = batch_review_ctx[b_idx]['warm_binding_id']
                binding_id = s_role.get('worker_binding_role_id')
                base_binding = binding_id or rid
                role_ordinals_seen[rid] = role_ordinals_seen.get(rid, 0) + 1
                ordinal = role_ordinals_seen[rid]
                needs_clone_slot = batch_role_totals[rid] > 1 or is_parallel_write_batch
                if warm_binding is not None:
                    resolved_binding_id = warm_binding
                else:
                    cand_ord = binding_ordinals_seen.get(base_binding, 0) + 1
                    while True:
                        cand = base_binding if cand_ord == 1 else f"{base_binding}#slot{cand_ord}"
                        if cand not in reserved_bindings:
                            binding_ordinals_seen[base_binding] = cand_ord
                            reserved_bindings.add(cand)
                            resolved_binding_id = cand
                            break
                        cand_ord += 1
                batch_slot_infos.append({
                    'slot_id': f"{rid}#{b_idx + 1}" if needs_clone_slot else None,
                    'instance_index': ordinal if needs_clone_slot else None,
                    'worker_binding_role_id': resolved_binding_id,
                    'slice_label': b_pmeta.get('slice'),
                    'scope_paths': list(b_pmeta.get('scope') or ()),
                })

            batch_verify = []
            for b_idx, (_, b_brief, _, _, _, b_explicit_verify, _, _) in enumerate(batch):
                b_role = prepared[b_idx][0]
                if is_parallel_write_batch and teams.normalize_verify_mode(b_explicit_verify) is None:
                    batch_verify.append(('targeted', 'auto_targeted'))
                else:
                    batch_verify.append(_resolve_step_verify_mode(
                        b_role,
                        b_explicit_verify,
                        brief=b_brief,
                        user_goal=user_goal,
                        prior_calls=role_total_calls.get(b_role['id'], 0),
                        is_revision=bool(gate_rejects > 0 or _REVISION_BRIEF_RE.search(b_brief or '')),
                    ))
            base_hop = total_hops
            total_hops += 1
            batch_slots = []
            with state_lock:
                teams.update_team_state(root_sid, hop_count=total_hops)
                for b_idx, (_, b_brief, _, b_effort, b_fresh, _, _, _) in enumerate(batch):
                    s_role, c_opts = prepared[b_idx]
                    b_eff_verify, _ = batch_verify[b_idx]
                    s_info = batch_slot_infos[b_idx]
                    teams.append_ledger_entry(
                        root_sid,
                        'handoff',
                        b_brief[:280],
                        role_id=current_role['id'],
                        meta=_build_handoff_meta(
                            current_role,
                            s_role,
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
                        effective_model=c_opts[0] if c_opts else None,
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
                    active_role_is_coordinator=False,
                    stage_index=base_hop + 1,
                    total_stages=None,
                    checkpoint=None,
                    last_error=None,
                )
            board.bump_event_seq()
            b0_role = prepared[0][0]
            _, b0_brief, b0_fallback, b0_effort, b0_fresh, _, b0_raw_meta, b0_routing_meta = batch[0]
            b0_eff_verify, _ = batch_verify[0]
            b0_pmeta = _normalize_parallel_meta(b0_raw_meta)
            batch_remaining_live = [
                _serialize_delegation_item(batch[other_idx], handoff_logged=True)
                for other_idx in range(1, batch_size)
            ]
            batch_remaining_live.extend(
                _serialize_delegation_item(delegations[k], handoff_logged=(k in prelogged_indices))
                for k in range(batch_end, len(delegations))
            )
            _save_inflight_checkpoint(root_sid, {
                'dynamic_resume_role_id': b0_role['id'],
                'dynamic_coordinator_role_id': current_role['id'],
                'dynamic_remaining_delegations': batch_remaining_live,
                'dynamic_feedback_blocks': list(feedback_blocks),
                **checkpoint_progress(),
                'dynamic_handoff_logged': True,
                'escalated_to_coordinator': escalated_to_coordinator,
                'allow_cli_fallback': bool(b0_fallback),
                'effort_override': b0_effort,
                **({'force_fresh': True} if b0_fresh else {}),
                **({'verify_mode': b0_eff_verify} if b0_eff_verify else {}),
                **({'slice': b0_pmeta['slice']} if b0_pmeta.get('slice') else {}),
                **({'scope': list(b0_pmeta['scope'])} if b0_pmeta.get('scope') else {}),
                **({'parallel': False} if b0_pmeta.get('parallel') is False else {}),
                **({'routing_meta': b0_routing_meta} if b0_routing_meta else {}),
                'pending_instruction': b0_brief,
                'user_goal': user_goal,
                'role_mandates': role_mandates or {},
            }, state_lock=state_lock)

            def _run_parallel_item(b_idx, handle):
                _, b_brief, b_fallback, b_effort, b_fresh, _, _, _ = batch[b_idx]
                s_role, c_opts = prepared[b_idx]
                rev_ctx = batch_review_ctx[b_idx]
                b_eff_verify, b_verify_source = batch_verify[b_idx]
                s_info = batch_slot_infos[b_idx]
                scope_note = _build_parallel_scope_note(batch, batch_slot_infos, b_idx) if is_parallel_write_batch else None
                sibling_scopes = [
                    path for i, info in enumerate(batch_slot_infos) if i != b_idx for path in info['scope_paths']
                ] if is_parallel_write_batch else None
                with state_lock:
                    item_attach = _pop_resume_worker_attach(
                        resume_worker_attaches, s_role['id'], slice_label=s_info['slice_label'], slot_id=s_info['slot_id'],
                    )
                item_attach_key = _worker_attach_key(
                    s_role['id'], slice_label=s_info['slice_label'], slot_id=s_info['slot_id'],
                )
                item_t0 = time.monotonic()
                try:
                    sub_res = _execute_role_step(
                        board,
                        root_sid,
                        team_cfg,
                        s_role,
                        b_brief + (batch_restart_context if b_idx == 0 or '【Tower 重启自动续跑 · 外部操作先核验再动作】' in batch_restart_context else ''),
                        allow_delegation=False,
                        expect_verdict=bool(s_role.get('review_gate')),
                        step_index=base_hop + 1,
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
                        force_fresh=b_fresh or bool(write_plan and write_plan['slices']),
                        session_mode=(batch[b_idx][7] or {}).get('session_mode') or (batch[b_idx][6] or {}).get('session_mode'),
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
                        resume_attach=item_attach,
                        inflight_attach_key=item_attach_key,
                        review_diff_context=rev_ctx['diff_context'],
                        review_warm_reuse=rev_ctx['warm_reuse'],
                        review_round=rev_ctx['review_round'],
                        prior_review_findings=rev_ctx['prior_review_findings'],
                        review_diff_truncated=rev_ctx.get('review_diff_truncated', False),
                        review_diff_mode=rev_ctx.get('review_diff_mode'),
                        review_snapshot_incremental=rev_ctx.get('review_snapshot_incremental', False),
                        cancel_event=handle.cancel_event,
                        on_worker_bound=lambda sid: _bind_subtask_worker(board, ctx, handle, sid),
                    )
                    item_elapsed_ms = max(0, round((time.monotonic() - item_t0) * 1000))
                    return (b_idx, sub_res, None, None, item_elapsed_ms)
                except _HarnessUnavailablePause as pause_exc:
                    item_elapsed_ms = max(0, round((time.monotonic() - item_t0) * 1000))
                    return (b_idx, None, pause_exc, None, item_elapsed_ms)
                except BaseException as err_exc:
                    item_elapsed_ms = max(0, round((time.monotonic() - item_t0) * 1000))
                    return (b_idx, None, None, err_exc, item_elapsed_ms)

            batch_t0 = time.monotonic()
            handles = [
                _SubtaskHandle(
                    slot_info['slot_id'] or prepared[idx][0]['id'],
                    prepared[idx][0], batch[idx][1], slot_info['slice_label'],
                )
                for idx, slot_info in enumerate(batch_slot_infos)
            ]
            use_cow_slices = bool(
                is_parallel_write_batch
                and (not callable(worker_executor) or team_cfg.get('orchestration_cow_enabled'))
            )
            write_plan = runtime_bridge.prepare_parallel_write_slices(
                gate_cwd, batch, root_session_id=root_sid) if use_cow_slices else None
            if write_plan and write_plan['slices']:
                prepared = [(dict(r, _orch_cwd=write_plan['cwds'][i]), opts)
                            for i, (r, opts) in enumerate(prepared)]
            try:
                _run_team_subtasks(ctx, handles, _run_parallel_item, respond,
                    max_workers=1 if write_plan and write_plan['mode'] == 'serial_path_lock' else None)
            finally:
                if write_plan:
                    apply_slices = all(h.future and h.future.done() and not h.future.cancelled()
                        and h.future.exception() is None and not h.canceled_by_coordinator
                        and h.future.result()[1] is not None
                        and (h.future.result()[1].get('reply_meta') or {}).get('step_status') not in ('failed', 'blocked')
                        for h in handles)
                    integration = runtime_bridge.finalize_parallel_write_slices(write_plan, apply=apply_slices)
                    if not integration['ok']:
                        closing_disqualified = True
                        feedback_blocks.append('并行写合龙冲突（主工作区未落盘）：' +
                                               json.dumps(integration, ensure_ascii=False))

            _check_step_cancellation(stop_event)
            batch_ended_at = time.monotonic()

            settled_results = [(handle, handle.future.result()) for handle in handles]
            if write_plan:
                slice_files = integration.get('slice_changed_files') or []
                for _handle, (_idx, _res, _pause, _error, _ms) in settled_results:
                    if _res is not None:
                        meta = _res.setdefault('reply_meta', {})
                        meta['parallel_integration'] = integration
                        if integration['ok'] and _idx < len(slice_files):
                            merged_slice = sorted(set(_res.get('changed_files') or ()) | set(slice_files[_idx]))
                            _res['changed_files'] = merged_slice
                            meta['changed_files'] = merged_slice
                            if meta.get('scoped_changed_files') is not None:
                                meta['scoped_changed_files'] = sorted(
                                    set(meta['scoped_changed_files']) | set(slice_files[_idx])
                                )
                        if integration['ok']:
                            _rebase_cow_slice_result_to_workspace(
                                _res, gate_cwd,
                                slice_scope=batch_slot_infos[_idx].get('scope_paths'),
                                sibling_scopes=[info.get('scope_paths') for i, info in enumerate(batch_slot_infos)
                                                if i != _idx],
                            )
                        elif not integration['ok']:
                            meta['step_status'] = 'blocked'
                            meta['error'] = '并行子副本合龙冲突，主工作区未落盘'

            slice_durations = []
            for handle, (b_idx, sub_res, _pause_exc, err_exc, item_elapsed_ms) in settled_results:
                if handle.canceled_by_coordinator or isinstance(err_exc, _SubtaskCanceledByCoordinator):
                    continue
                if sub_res is not None:
                    b_role = prepared[b_idx][0]
                    s_info = batch_slot_infos[b_idx]
                    label = s_info.get('slice_label') or s_info.get('slot_id') or f"@{b_role['mention']}#{b_idx + 1}"
                    slice_durations.append((label, _extract_step_duration_ms(sub_res, fallback_ms=item_elapsed_ms)))
            batch_timing = _compute_parallel_batch_timing(slice_durations)

            paused_items = []
            fatal_errors = []
            wave_steps = []
            review_updated = False
            for handle, (b_idx, sub_res, pause_exc, err_exc, _item_elapsed_ms) in settled_results:
                if handle.canceled_by_coordinator or isinstance(err_exc, _SubtaskCanceledByCoordinator):
                    changes = sub_res['reply_meta'] if sub_res else getattr(err_exc, 'step_changes', None)
                    record_canceled(handle, changes)
                    continue
                b_role = prepared[b_idx][0]
                s_info = batch_slot_infos[b_idx]
                rev_ctx = batch_review_ctx[b_idx]
                if sub_res is not None:
                    reply_meta = dict(sub_res.get('reply_meta') or {})
                    if batch_timing is not None:
                        reply_meta['batch_straggler_ms'] = batch_timing['batch_straggler_ms']
                        reply_meta['parallel_batch_metrics'] = dict(batch_timing)
                        sub_res = dict(sub_res, reply_meta=reply_meta)
                    if not (sub_res.get('clean_reply') or '').strip():
                        err_detail = str(reply_meta.get('error') or '').strip()
                        synth_text = (
                            f"【子角色执行异常 · 无有效回执】"
                            f"{err_detail or '底层执行返回空输出，未完成该项检查或验证，请主控核查并决定重派或人工确认。'}"
                        )
                        reply_meta['worker_error'] = True
                        if err_detail and not reply_meta.get('error'):
                            reply_meta['error'] = err_detail[:300]
                        reply_meta['verdict'] = None
                        sub_res = dict(sub_res)
                        sub_res['reply_meta'] = reply_meta
                        sub_res['clean_reply'] = synth_text
                        sub_res['raw_reply'] = synth_text
                        sub_res['verdict'] = None
                    _commit_role_reply(board, root_sid, b_role, sub_res)
                    _record_review_history_entry(
                        review_history, rev_ctx['rkey'], sub_res, b_role,
                        warm_reuse=rev_ctx['warm_reuse'],
                        scope_paths=s_info['scope_paths'],
                        reviewed_files=rev_ctx.get('reviewed_files'),
                        cwd=gate_cwd,
                    )
                    if rev_ctx['rkey'] is not None and not reply_meta.get('worker_error'):
                        review_updated = True
                    track_step_writer(b_role, sub_res)
                    last_executed_role = b_role
                    wave_steps.append((b_role, batch[b_idx][1], batch[b_idx][6], sub_res, rev_ctx))
                    feedback_blocks.append(_format_delegation_feedback(
                        b_role, sub_res, slice_label=s_info['slice_label'],
                    ))
                elif pause_exc is not None:
                    paused_items.append((b_idx, pause_exc))
                elif err_exc is not None:
                    fatal_errors.append((b_idx, err_exc))
            if batch_timing is not None and batch_timing['batch_straggler_alert']:
                feedback_blocks.append(
                    f"[并行批次耗时观测：本批 {len(slice_durations)} 片存在显著木桶等待"
                    f"（最长 {batch_timing['slowest_slice']} {batch_timing['batch_max_ms'] / 1000:.1f}s "
                    f"vs 最短 {batch_timing['fastest_slice']} {batch_timing['batch_min_ms'] / 1000:.1f}s，"
                    f"木桶差值 {batch_timing['batch_straggler_ms'] / 1000:.1f}s），后续并发分片请保持轻重一致]"
                )
            if review_updated:
                _persist_recent_review_history(root_sid, review_history)

            if fatal_errors:
                intr = next((err for _, err in fatal_errors if isinstance(err, InterruptedError)), None)
                if intr is not None:
                    raise intr
                if stop_event is not None and stop_event.is_set():
                    raise InterruptedError('协同任务已停止')
                has_healthy_sibling = any(
                    not (res.get('reply_meta') or {}).get('worker_error')
                    for _, _, _, res, _ in wave_steps
                )
                if batch_size > 1 and wave_steps and has_healthy_sibling:
                    for b_idx, err_exc in fatal_errors:
                        b_role = prepared[b_idx][0]
                        s_info = batch_slot_infos[b_idx]
                        b_eff_verify, b_verify_source = batch_verify[b_idx]
                        err_msg = str(err_exc).strip() or type(err_exc).__name__
                        synth_text = f"【子角色执行异常】{err_msg}"
                        synth_meta = {
                            'role_name': b_role['name'],
                            'mention': b_role['mention'],
                            'color': b_role.get('color', ''),
                            'host': b_role.get('host', ''),
                            'harness': b_role.get('harness', ''),
                            'actual_harness': b_role.get('harness', ''),
                            'model': b_role.get('model') or '',
                            'permission_mode': b_role.get('permission_mode', 'standard'),
                            'effort': b_role.get('effort') or '',
                            'effective_effort': b_role.get('effort') or '',
                            **({'verify_mode': b_eff_verify} if b_eff_verify else {}),
                            **({'verify_source': b_verify_source} if b_eff_verify and b_verify_source else {}),
                            **({'slot_id': s_info['slot_id']} if s_info.get('slot_id') else {}),
                            **({'instance_index': s_info['instance_index']} if s_info.get('instance_index') else {}),
                            **({'slice_label': s_info['slice_label']} if s_info.get('slice_label') else {}),
                            **({'scope_paths': s_info['scope_paths']} if s_info.get('scope_paths') else {}),
                            'parallel_batch_id': batch_id,
                            'parallel_size': batch_size,
                            'is_intermediate': True,
                            'is_coordinator': False,
                            'phase_label': b_role.get('phase_label') or '',
                            **_role_routing_metadata(b_role),
                            'changed_files': [],
                            'verdict': None,
                            'step_index': base_hop + 1,
                            'total_steps': None,
                            'worker_error': True,
                            'error': err_msg[:300],
                        }
                        synth_res = {
                            'reply_meta': synth_meta,
                            'seq': None,
                            'raw_reply': synth_text,
                            'clean_reply': synth_text,
                            'changed_files': [],
                            'verdict': None,
                            'verdict_reason': '',
                            'delegations': [],
                            'actual_harness': b_role.get('harness', ''),
                            'worker_binding_role_id': s_info.get('worker_binding_role_id') or b_role['id'],
                        }
                        _commit_role_reply(board, root_sid, b_role, synth_res)
                        wave_steps.append((
                            b_role, batch[b_idx][1], batch[b_idx][6], synth_res, batch_review_ctx[b_idx],
                        ))
                        feedback_blocks.append(_format_delegation_feedback(
                            b_role, synth_res, slice_label=s_info['slice_label'],
                        ))
                else:
                    raise fatal_errors[0][1]

            for rid in {role['id'] for role, *_ in wave_steps}:
                role_total_calls[rid] = role_total_calls.get(rid, 0) + 1
            _accumulate_stage_usage([res for _, _, _, res, _ in wave_steps], batch_t0, ended_at=batch_ended_at)
            observe_completed_wave(wave_steps)
            _maybe_emit_stage_duration_notice()

            if paused_items:
                first_b_idx, first_pause = paused_items[0]
                p_routed = prepared[first_b_idx][0]
                _, p_brief, p_fallback, p_effort, p_fresh, _, p_raw_meta, p_routing_meta = batch[first_b_idx]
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
                    dynamic_resume_role_id=p_routed['id'],
                    dynamic_coordinator_role_id=current_role['id'],
                    dynamic_remaining_delegations=remaining_ser,
                    dynamic_feedback_blocks=feedback_blocks,
                    **checkpoint_progress(),
                    dynamic_handoff_logged=True,
                    escalated_to_coordinator=escalated_to_coordinator,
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

            last_wave_steps = wave_steps
            pos = batch_end
            _maybe_append_auto_chain()

        if unanswered_followups:
            closing_disqualified = True
            feedback_blocks.append('待回复的用户中途追问\n' + '\n\n'.join(unanswered_followups))
            unanswered_followups.clear()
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
        preserve_in_turn_session = False
        pending_coordinator_summary = True
        closing_disqualified |= any(
            (entry.get('meta') or {}).get(key)
            for entry in teams.list_ledger_entries(root_sid, after_seq=turn_start_seq)
            for key in ('parallel_merge_conflict', 'parallel_apply_failed', 'self_review_blocked',
                        'canceled_by_coordinator', 'redundant_ops_retry_blocked')
        )
        all_green_closing = _coordinator_closing_is_all_green(
            _turn_receipt_entries(root_sid, turn_start_seq, current_role['id']), roles_by_id, turn_written_files,
            turn_read_only=bool(initial_state.get('turn_read_only')), cwd=gate_cwd,
            has_proposal_request=proposal_review.has_proposal_request_signal(proposal_user_text),
            disqualified=bool(closing_disqualified or gate_rejects or unanswered_followups
                              or proposal_review_rejects or delegation_parse_rejects
                              or unresolved_delegation_diagnostics or async_handoff_rejects
                              or initial_state.get('active_internal_worktree_task') == 'resolve_conflict'),
        )
        if budget_hops >= hop_budget:
            closing_hint = (
                "\n\n（注意：本轮非产出/返修波次预算已用尽。若上述全部执行与验收结果已满足用户目标，请直接输出清晰、完整的最终总结与遗留说明；"
                "若确实仍需继续委派专职角色处理、修复或补测，请勿强行结单，仍按 <tower-delegate> 发出委派，系统将自动暂停并等待用户放行继续。）"
            )
        elif _stage_budget_reached():
            closing_hint = (
                "\n\n（注意：本阶段非缓存输入已达到高额 Token 兜底上限。若上述全部执行与验收结果已满足用户目标，请直接输出清晰、完整的最终总结与遗留说明；"
                "若仍需继续推进下一阶段或委派专职角色，请按 <tower-delegate> 发出委派，系统将自动暂停等待用户确认继续。）"
            )
        else:
            closing_hint = (
                "\n\n请检查上述结果：若还需要继续修改、补测或委派其他角色请按协议继续；"
                "若全部任务已达成，请直接输出给用户的最终总结。"
            )
        closing_hint += '\n\n交付给用户时请转译内部回执。' + teams._COORDINATOR_USER_REPLY_RULE
        if architect_active:
            nudge = teams.architect_first_principles_nudge('feedback', **architect_feedback)
            if nudge:
                closing_hint += '\n\n' + nudge
        current_prompt = (
            "你委派的专职角色已完成执行，结果如下：\n\n"
            + "\n\n---\n\n".join(feedback_blocks)
            + closing_hint
        )
    return 'completed'


def _workflow_entry_role_id(info, actor_sid):
    cfg = info['config']
    coordinator_id = teams.coordinator_role_id(cfg)
    if actor_sid:
        entry_id = teams.entry_role_id(cfg)
        for role_id in (coordinator_id, entry_id):
            if info['workers'].get(role_id, {}).get('worker_session_id') == actor_sid:
                return role_id
    return coordinator_id


def _dynamic_turn_default_role_id(cfg, state, *, internal_repair=False, require_controller=False):
    role_id = teams.resolve_default_role_id(cfg, state)
    if (internal_repair or require_controller) and role_id != teams.coordinator_role_id(cfg):
        role = next((r for r in teams.active_roles(cfg) if r['id'] == role_id), None)
        if not (role and role.get('can_delegate')):
            return teams.entry_role_id(cfg)
    return role_id


def _resolve_dynamic_turn_entry(cfg, state, *, cur_roles=None, system_trigger=None,
                                internal_repair=False, require_controller=False,
                                user_prompt='', allow_direct_architect_route=False) -> tuple[str, bool]:
    coord_id, entry_id = teams.coordinator_role_id(cfg), teams.entry_role_id(cfg)
    roles = teams.active_roles(cfg) if cur_roles is None else cur_roles
    controllers = [r['id'] for r in roles if r.get('enabled', True) and not teams.is_manual_only_role(r)
                   and (r['id'] in {coord_id, entry_id} or r.get('can_delegate'))]
    if isinstance(system_trigger, dict) and system_trigger.get('kind') == 'async_watch':
        saved = system_trigger
        job_id = saved.get('job_id')
        if not saved.get('team_controller_role_id') and isinstance(job_id, str) and re.fullmatch(r'sched_[0-9a-f]{12}', job_id):
            try:
                job = schedule_store.get_job(job_id)
                saved = (job or {}).get('watch_meta') or {}
            except (OSError, sqlite3.Error, schedule_store.ScheduleValidationError):
                _LOG.warning('Unable to read controller state for async watch %s', job_id, exc_info=True)
        saved_id = saved.get('team_controller_role_id')
        saved_escalated = saved.get('team_escalated_to_coordinator') is True
        if saved_id in controllers:
            return saved_id, saved_escalated or (saved_id == coord_id and coord_id != entry_id)
        if saved_escalated and coord_id in controllers:
            return coord_id, coord_id != entry_id
    role_id = _dynamic_turn_default_role_id(
        cfg, state, internal_repair=internal_repair, require_controller=require_controller,
    )
    if (internal_repair or require_controller) and role_id not in controllers:
        if not controllers:
            raise RuntimeError('当前编队没有可用的主控角色')
        role_id = coord_id if coord_id in controllers else controllers[0]
    return role_id, role_id == coord_id and coord_id != entry_id


def _format_design_confirm_approval_text(checkpoint, note='') -> tuple[str, str]:
    """Keep the approved operation, rather than inventing a coding instruction."""
    def compact(value):
        return ' '.join(str(value or '').split())

    reason = compact(checkpoint.get('reason'))
    summary = compact(checkpoint.get('summary'))
    proposal = compact(checkpoint.get('design_proposal'))
    default_reason = (not reason or reason in {
        '请确认方案', '请确认后继续', '等待用户确认方案', '等待用户确认',
    } or ('已完成只读方案规划，等待你确认后派发编码波次' in reason))
    confirmed_summary = ((proposal or summary) if default_reason else reason)[:280]
    note = (note or '').strip()
    approval_text = f"已确认继续执行：{confirmed_summary or note}" if confirmed_summary or note else '已确认，继续执行'
    if confirmed_summary and note:
        approval_text += f"\n用户补充：{note}"
    return approval_text, confirmed_summary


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
    bypass_stage_budget=False,
    harness_override=None,
    record_user_entry=True,
    worker_executor=None,
    turn_read_only=False,
    display_text=None,
    user_meta=None,
    system_trigger=None,
    require_idle=False,
    workflow_actor_sid=None,
    override_checkpoint=None,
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
        if resume_checkpoint and _manual_stop_is_active(state):
            raise TeamBusyError('上一轮已手动停止，请直接发送新消息继续')
        paused = state.get('status') == 'paused_checkpoint'
        checkpoint = dict(override_checkpoint) if isinstance(override_checkpoint, dict) else (state.get('checkpoint') if paused else None)
        if expected_checkpoint_id is not None and (checkpoint or {}).get('checkpoint_id') != expected_checkpoint_id:
            raise TeamBusyError('该暂停检查点已变化，请刷新会话状态')
        if auto_resume_until is not None and (
            not _is_auto_resumable(state, time.time()) or checkpoint['auto_resume_until'] != auto_resume_until
            or getattr(board, '_team_native_resume_stop', None) is not None and board._team_native_resume_stop.is_set()
        ):
            raise TeamBusyError('该暂停检查点已取消或超过自动续跑窗口')
        if resume_checkpoint and not checkpoint:
            raise RuntimeError('当前会话没有可继续的检查点')
        if (resume_checkpoint and (checkpoint.get('kind') == 'company_channel' or checkpoint.get('company_only'))
                and not teams.is_company_only_team(current['config'])):
            raise TeamBusyError('该检查点需要原公司渠道，恢复公司渠道配置后可继续')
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
            _active_runs[root_session_id] = _TeamRunContext(stop_event, team_cfg.get('mode') or 'dynamic')

    checkpoint = checkpoint or {}
    service_restart = resume_checkpoint and checkpoint.get('kind') == 'service_restart'
    worktree_task = ((user_meta or {}).get('internal_worktree_task')
                     or (checkpoint.get('active_internal_worktree_task') if service_restart else None))
    is_post_deploy_report = worktree_task == 'post_deploy_report'
    if is_post_deploy_report:
        record_user_entry = False
        turn_read_only = True
    if not is_post_deploy_report and not (isinstance(system_trigger, dict)
            and system_trigger.get('kind') == 'async_watch' and system_trigger.get('watch_trigger') == 'periodic_check'):
        _cancel_async_code_review(root_session_id, reason='superseded_by_followup')
    workflow_resume_id = checkpoint.get('workflow_turn_id') if resume_checkpoint else None
    conflict_resume_id = checkpoint.get('worktree_conflict_request_id') if service_restart else None
    req_id = workflow_resume_id or conflict_resume_id or request_id or f"team_req_{uuid.uuid4().hex[:16]}"
    is_system_trigger = isinstance(system_trigger, dict) and bool(system_trigger.get('kind'))
    if (
        resume_checkpoint
        and auto_resume_until is None
        and not is_system_trigger
        and teams.is_company_only_team(current['config'])
        and checkpoint.get('kind') == 'company_channel'
    ):
        _clear_company_checkpoint_aiden_cooldown(current['config'], checkpoint)
    from tatai.web.handlers import worktree as worktree_handlers

    trigger_kind = system_trigger.get('kind') if is_system_trigger else 'human'
    is_periodic_check = bool(is_system_trigger and trigger_kind == 'async_watch'
                             and system_trigger.get('watch_trigger') == 'periodic_check')
    is_background_turn = worktree_handlers.is_background_turn_trigger(
        trigger_kind, request_id=req_id, session_id=root_session_id,
    )
    allow_prompt_deploy_intent = not (
        is_system_trigger and trigger_kind in {'async_watch', 'gate_rework', 'async_review_fix'}
    )
    pre_business_activity_at = None
    pre_app_unread = False
    pre_seen_at = 0
    is_scheduled_launch = is_system_trigger and system_trigger['kind'] == 'schedule_new'
    is_worktree_conflict = is_worktree_conflict_request(
        {'internal_worktree_task': worktree_task, 'request_id': req_id},
    )
    internal_repair = bool(
        is_worktree_conflict or (user_meta or {}).get('gate_rework') or (user_meta or {}).get('async_review_fix')
    )
    is_internal_turn = bool(
        resume_checkpoint or not record_user_entry or is_system_trigger
        or internal_repair or worktree_task or req_id.startswith('workflow_')
    )
    is_human_retry = bool(not record_user_entry and not (
        resume_checkpoint or is_system_trigger or internal_repair or worktree_task or req_id.startswith('workflow_')
    ))
    now = turn_started_at = time.time()
    clean_text = (prompt or '').strip()
    clean_goal_input = teams.strip_async_watch_context(clean_text)
    user_text = teams.strip_async_watch_context(clean_text if display_text is None else display_text).strip()
    resolved_input, dispatch_intent = hook_protocol.resolve_user_input(
        board, {'dispatch_request_id': request_id}, host_root=root_session_id, raw_prompt_text=clean_text,
    )
    scheduled = resolved_input['kind'] == 'scheduled'
    automated = is_background_turn or not resolved_input['is_human'] or goal_anchor._is_automatic_goal(clean_text)
    allow_user_mention = not automated and (not is_internal_turn or is_human_retry)
    require_controller = bool(internal_repair or is_system_trigger or worktree_task or automated)
    active_cfg_roles = teams.active_roles(team_cfg) or roles
    pre_mentioned_role = intent_role = None
    if allow_user_mention:
        pre_mentioned_role, _ = teams.parse_user_mention(clean_text, active_cfg_roles)
        intent_role, _ = teams.parse_user_mention(editable_prompt(user_text), active_cfg_roles)
    explicit_mentioned_role = None if is_internal_turn else (pre_mentioned_role or intent_role)
    post_stop_human_turn = bool(
        _manual_stop_is_active(state)
        and allow_user_mention
    )
    cp_coord_id = checkpoint.get('design_coordinator_role_id') or checkpoint.get('dynamic_coordinator_role_id')
    design_mentioned_role = explicit_mentioned_role or pre_mentioned_role
    has_other_mention = bool(design_mentioned_role and design_mentioned_role['id'] != cp_coord_id)
    design_reply_intent = None
    if (
        not resume_checkpoint
        and paused
        and allow_user_mention
        and checkpoint.get('kind') == 'design_confirm'
        and not has_other_mention
        and clean_text
    ):
        design_reply_intent = teams.classify_design_confirm_reply(
            editable_prompt(teams.strip_async_watch_context(clean_text)),
            has_pending_wave=bool(checkpoint.get('has_pending_wave')),
        )
    is_design_cp_reply = design_reply_intent in {'approve', 'approve_with_revision', 'revise', 'cancel'}
    if not is_post_deploy_report:
        _reconcile_session_aiden_recovery_for_new_turn(root_session_id)

    try:
        enable_stage_bypass = False
        if resume_checkpoint and auto_resume_until is None:
            enable_stage_bypass = bypass_stage_budget is True and checkpoint.get('stage_budget_bypassed') is not True
            checkpoint = dict(
                checkpoint,
                stage_exec_secs=0.0,
                stage_uncached_tokens=0,
                stage_duration_notified_windows=0,
                stage_budget_bypassed=enable_stage_bypass or checkpoint.get('stage_budget_bypassed') is True,
            )
        turn_entry_seq = None
        if is_periodic_check and not turn_triggers.load_session_triggers(root_session_id, [req_id]).get(req_id):
            turn_triggers.record_turn_trigger(root_session_id, req_id, system_trigger)
        if record_user_entry and is_system_trigger:
            turn_entry_seq = teams.append_ledger_entry(
                root_session_id, 'system_trigger', system_trigger.get('summary') or user_text,
                meta={**(user_meta or {}), 'request_id': req_id, 'trigger': system_trigger},
            )
        elif record_user_entry and (user_text or image_ids):
            user_meta = dict(user_meta or {})
            user_meta.setdefault('request_id', req_id)
            if image_ids:
                user_meta['image_ids'] = list(image_ids)
            if quote:
                user_meta['quote'] = quote
            turn_entry_seq = teams.append_ledger_entry(root_session_id, 'user', user_text or '（查看图片）', meta=user_meta)

        turn_read_only = bool(
            turn_read_only
            or design_reply_intent == 'cancel'
            or (resume_checkpoint and (checkpoint.get('turn_read_only') or state.get('turn_read_only')))
        )
        turn_start_seq = turn_entry_seq if is_system_trigger else None
        if turn_start_seq is None and (resume_checkpoint or is_design_cp_reply or not record_user_entry):
            prev_seq = state.get('turn_start_seq')
            if isinstance(prev_seq, int) and not isinstance(prev_seq, bool) and prev_seq >= 0:
                turn_start_seq = prev_seq
        if turn_start_seq is None:
            turn_start_seq = turn_entry_seq
        if turn_start_seq is None:
            entries = teams.list_ledger_entries(root_session_id)
            if not record_user_entry:
                boundary = next((e for e in reversed(entries) if e['entry_kind'] in {'user', 'system_trigger'}), None)
                turn_start_seq = boundary['seq'] if boundary is not None else (entries[-1]['seq'] if entries else 0)
            else:
                turn_start_seq = entries[-1]['seq'] if entries else 0
        prev_gate_state = state.get('final_gate_state')
        preserved_gate_state = (
            prev_gate_state
            if (is_post_deploy_report or resume_checkpoint or (not record_user_entry and isinstance(prev_gate_state, dict) and prev_gate_state.get('status') == 'reject'))
            else None
        )
        is_worktree_continuation = (
            worktree_task in turn_triggers.WORKTREE_CONTINUATION_KINDS
            and not turn_read_only
            and not is_worktree_conflict
        )
        is_automatic_continuation = is_system_trigger or is_worktree_continuation
        original_prompt = teams.strip_async_watch_context(state.get('last_user_prompt') or '')
        if is_automatic_continuation and goal_anchor._is_automatic_goal(original_prompt):
            original_prompt = ''
        is_internal = bool(
            is_worktree_conflict
            or not record_user_entry
            or (worktree_task and not is_worktree_continuation)
            or req_id.startswith('workflow_')
            or (record_user_entry and prev_gate_state and prev_gate_state.get('status') == 'reject')
        )
        if resume_checkpoint:
            if checkpoint.get('kind') == 'design_confirm':
                fresh_design_state = {
                    'turn_commitment': teams.TURN_COMMITMENT_AUTHORIZED,
                    'design_confirmation_required': False,
                    'design_confirmed': True,
                    'design_confirmed_by_checkpoint': True,
                    'design_gate_reason': '',
                }
            else:
                cp_reason = str(checkpoint.get('design_gate_reason') or '')
                carry_explicit_confirm = bool(
                    checkpoint.get('design_confirmation_required')
                    and cp_reason not in {'', 'plan_only'}
                )
                fresh_design_state = {
                    'turn_commitment': teams.TURN_COMMITMENT_AUTHORIZED,
                    'design_confirmation_required': carry_explicit_confirm,
                    'design_confirmed': bool(checkpoint.get('design_confirmed')),
                    'design_confirmed_by_checkpoint': bool(checkpoint.get('design_confirmed_by_checkpoint')),
                    'design_gate_reason': cp_reason if carry_explicit_confirm else '',
                }
        elif design_reply_intent == 'approve':
            fresh_design_state = {
                'turn_commitment': teams.TURN_COMMITMENT_AUTHORIZED,
                'design_confirmation_required': False,
                'design_confirmed': True,
                'design_confirmed_by_checkpoint': True,
                'design_gate_reason': '',
            }
        elif design_reply_intent == 'cancel':
            fresh_design_state = {
                'turn_commitment': teams.TURN_COMMITMENT_AUTHORIZED,
                'design_confirmation_required': False,
                'design_confirmed': False,
                'design_confirmed_by_checkpoint': False,
                'design_gate_reason': 'cancelled',
            }
        elif design_reply_intent in {'approve_with_revision', 'revise'}:
            # Hand any substantive follow-up directly back to the coordinator LLM without regex re-locking.
            design_reply_intent = 'revise'
            fresh_design_state = {
                'turn_commitment': teams.TURN_COMMITMENT_AUTHORIZED,
                'design_confirmation_required': False,
                'design_confirmed': False,
                'design_confirmed_by_checkpoint': False,
                'design_gate_reason': '',
            }
        else:
            # First-principles boundary: never guess user intent with backend regexes to freeze coding.
            # Pausing for design confirmation is driven solely by explicit structured signals
            # (coordinator `<tower-design-confirm/>`, explicit frontline `confirm_design="true"`, or explicit read-only mode).
            fresh_design_state = {
                'turn_commitment': teams.TURN_COMMITMENT_AUTHORIZED,
                'design_confirmation_required': False,
                'design_confirmed': False,
                'design_confirmed_by_checkpoint': False,
                'design_gate_reason': '',
            }
        initial_inflight = None
        initial_cfg = current['config']
        dynamic_entry = None
        mentioned = pre_mentioned_role or explicit_mentioned_role or intent_role
        if (initial_cfg.get('mode') != 'pipeline' and not (resume_checkpoint or is_design_cp_reply or is_post_deploy_report)
                and not mentioned):
            dynamic_entry = ((_workflow_entry_role_id(current, workflow_actor_sid), False)
                             if req_id.startswith('workflow_') else _resolve_dynamic_turn_entry(
                                 initial_cfg, state, system_trigger=system_trigger,
                                 internal_repair=internal_repair, require_controller=require_controller,
                                 user_prompt=editable_prompt(user_text),
                                 allow_direct_architect_route=bool(allow_user_mention and not is_internal_turn
                                                                  and not mentioned and not turn_read_only),
                             ))
        if (resume_checkpoint or design_reply_intent == 'approve') and isinstance(checkpoint, dict):
            initial_inflight = dict(checkpoint, updated_at=now, **fresh_design_state)
        elif is_design_cp_reply and isinstance(checkpoint, dict):
            initial_inflight = {
                'dynamic_resume_role_id': cp_coord_id or teams.coordinator_role_id(current['config']),
                'next_stage_index': 0,
                'pending_instruction': clean_text,
                'user_goal': teams.strip_async_watch_context(checkpoint.get('user_goal') or original_prompt or clean_goal_input),
                'worker_attaches': {},
                'updated_at': now,
                **fresh_design_state,
            }
        elif clean_text or state.get('last_user_prompt'):
            entry_rid, entry_escalated = dynamic_entry or (mentioned['id'] if mentioned else None, False)
            initial_inflight = {
                'dynamic_resume_role_id': entry_rid if initial_cfg.get('mode') != 'pipeline' else None,
                'next_stage_index': 0,
                'pending_instruction': clean_text or state.get('last_user_prompt') or '',
                'user_goal': (original_prompt if is_automatic_continuation else '') or clean_goal_input or original_prompt,
                'worker_attaches': {},
                'updated_at': now,
                **fresh_design_state,
            }
            if entry_escalated:
                initial_inflight.update(escalated_to_coordinator=True, pending_escalation_takeover=False)
        state_updates = {'status': 'running', 'last_error': None, 'last_turn_outcome': None, 'turn_read_only': turn_read_only,
                         'last_turn_trigger_kind': trigger_kind, 'turn_internal_input': not allow_user_mention,
                         'turn_id': req_id, 'turn_start_seq': turn_start_seq,
                         'phase_label': None, 'active_probe': None,
                         'stage_duration_notice': None,
                         'active_roles': [],
                         'inflight_checkpoint': None if is_post_deploy_report else initial_inflight,
                         'final_gate_state': preserved_gate_state,
                         'workflow_actor_sid': checkpoint.get('workflow_actor_sid') if resume_checkpoint else workflow_actor_sid,
                         'active_internal_worktree_task': worktree_task if is_post_deploy_report else
                         ('resolve_conflict' if is_worktree_conflict else None)}
        if (dynamic_entry is not None and dynamic_entry[1]
                and dynamic_entry[0] == teams.coordinator_role_id(initial_cfg)
                and not is_internal_turn and not req_id.startswith('workflow_')
                and not mentioned and not state.get('sticky_role_id')):
            state_updates.update(_automatic_sticky_updates(state, dynamic_entry[0], 'auto_escalation'))
        if (explicit_mentioned_role is not None and not teams.is_manual_only_role(explicit_mentioned_role)
                and team_cfg.get('mode') != 'pipeline'):
            role_id = explicit_mentioned_role['id']
            state_updates['sticky_role_id'] = None if role_id == teams.entry_role_id(team_cfg) else role_id
            state_updates['sticky_role_source'] = None if role_id == teams.entry_role_id(team_cfg) else 'user_mention'
        state_updates['post_stop_turn'] = 'followup' if post_stop_human_turn else None
        if not resume_checkpoint:
            state_updates['continuing_pending_plan'] = False
        if post_stop_human_turn:
            state_updates['manual_stop_active'] = False
        elif _manual_stop_is_active(state):
            state_updates['manual_stop_active'] = True
        if record_user_entry and not resume_checkpoint and not is_design_cp_reply:
            state_updates['hop_count'] = 0
            state_updates['budget_hop_count'] = 0
            state_updates['restart_recovery_attempts'] = []
        if not (resume_checkpoint or is_worktree_conflict or is_design_cp_reply or is_post_deploy_report):
            goal_text = teams.strip_async_watch_context(
                (system_trigger.get('prompt') if is_system_trigger else None) or clean_goal_input,
            )
            if goal_text:
                if not is_system_trigger or (
                    not state.get('last_user_prompt') and not is_worktree_continuation
                    and not goal_anchor._is_automatic_goal(goal_text)
                ):
                    state_updates['last_user_prompt'] = goal_text
                state_updates['revision_count'] = 0
        if record_user_entry and not resume_checkpoint and not is_worktree_conflict:
            if (not is_internal_turn and explicit_mentioned_role is None and team_cfg.get('mode') != 'pipeline'
                    and not state.get('sticky_role_id') and state.get('last_turn_was_proposal')):
                proposal_role = teams.resolve_default_role_id(team_cfg, state)
                if proposal_role != teams.entry_role_id(team_cfg):
                    state_updates.update(_automatic_sticky_updates(state, proposal_role, 'proposal'))
            state_updates['last_turn_was_proposal'] = False
            state_updates['last_design_coordinator_role_id'] = None
        with board.lock:
            if stop_event.is_set():
                raise InterruptedError('这条协同任务已在看板上停止')
            if checkpoint.get('kind') in {
                'service_restart', 'recovery_human_verify', 'design_confirm', 'desktop_question_resume', _GOAL_CATCHUP_CHECKPOINT,
            } and (resume_checkpoint or is_design_cp_reply):
                state_updates['checkpoint'] = None
            if checkpoint.get('kind') == 'recovery_human_verify' and (resume_checkpoint or record_user_entry):
                runtime_bridge.clear_human_recovery_pause(root_session_id)
                state_updates['checkpoint'] = None
            teams.update_team_state(root_session_id, **state_updates)
            if checkpoint.get('kind') == 'design_confirm' and (resume_checkpoint or design_reply_intent == 'approve'):
                approval_text, confirmed_summary = _format_design_confirm_approval_text(checkpoint, note=clean_text)
                teams.append_ledger_entry(
                    root_session_id,
                    'user_confirmation',
                    approval_text,
                    meta={'kind': 'design_confirm_approved', 'checkpoint_id': checkpoint.get('checkpoint_id'),
                          **({'confirmed_summary': confirmed_summary} if confirmed_summary else {})},
                )
            if enable_stage_bypass:
                teams.append_ledger_entry(
                    root_session_id, 'system', '已放行继续执行，本轮不再由阶段预算拦截。',
                    meta={'kind': 'stage_budget_bypassed'},
                )
            antigravity_stops(board).pop(root_session_id, None)
            claude_stops(board).pop(root_session_id, None)
            task = board.sessions.get(root_session_id)
            if task:
                pre_business_activity_at = task.get('last_activity_at') or task.get('updated_at')
                pre_app_unread = bool(task.get('app_unread'))
                pre_seen_at = getattr(board, 'read_markers', {}).get(root_session_id, 0)
                task.pop('_active_background_turn_kind', None)
                task.update(
                    status='running',
                    status_pending=False,
                    prompt_at=turn_started_at,
                    turn_started_at=turn_started_at,
                    updated_at=now,
                )
                if is_background_turn:
                    # Pin the legacy activity fallback before updated_at begins tracking this turn.
                    if not task.get('last_activity_at') and pre_business_activity_at:
                        task['last_activity_at'] = pre_business_activity_at
                    task['_active_background_turn_kind'] = (
                        trigger_kind if trigger_kind in worktree_handlers.BACKGROUND_SILENT_HANDOFF_TRIGGERS
                        else 'post_deploy_continue' if req_id.startswith('worktree_post_deploy_') else 'schedule'
                    )
                elif not is_worktree_conflict:
                    task['last_activity_at'] = now
                    if not is_system_trigger:
                        task['app_unread'] = False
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
                'system_trigger_kind': trigger_kind if is_system_trigger else None,
                'system_trigger': system_trigger if is_system_trigger else None,
                'original_prompt': (
                    state.get('last_user_prompt') or state_updates.get('last_user_prompt') or ''
                ) if is_system_trigger else clean_text,
            }
            if turn_entry_seq is None or is_worktree_conflict or is_system_trigger:
                board.followups[root_session_id]['suppress_outbox'] = True
            if is_post_deploy_report:
                board.followups[root_session_id]['internal_worktree_task'] = worktree_task
            if resume_checkpoint and checkpoint.get('kind') == 'service_restart':
                board.followups[root_session_id]['restart_resumed'] = True
            board.record_followup_request(root_session_id, req_id)
        if design_reply_intent == 'cancel':
            _notify_todo_sink(board, 'notify_user_abandoned', root_session_id, reason='user_abandoned')
        elif is_design_cp_reply or (
            resume_checkpoint and checkpoint.get('kind') == 'design_confirm' and not is_system_trigger
        ):
            _notify_todo_sink(board, 'notify_user_replied', root_session_id, reason='user_replied')
        try:
            from tatai.web.handlers.worktree import arm_worktree_auto_merge
            preserve_turn_policy = bool(
                (resume_checkpoint or not record_user_entry)
                and not turn_read_only
                and not is_worktree_conflict
                and not worktree_task
            )
            internal_worktree_turn = bool(
                turn_read_only
                or is_worktree_conflict
                or (worktree_task and not is_worktree_continuation)
            )
            if not is_post_deploy_report:
                arm_worktree_auto_merge(
                    board,
                    root_session_id,
                    prompt=user_text,
                    internal=internal_worktree_turn,
                    request_id=req_id,
                    continuation=is_worktree_continuation,
                    preserve_turn_policy=preserve_turn_policy,
                    allow_prompt_deploy_intent=allow_prompt_deploy_intent,
                )
        except Exception:
            logging.getLogger(__name__).exception('Unable to arm automatic Worktree merge for %s', root_session_id)
        if turn_entry_seq is not None and not is_worktree_conflict and (
            not is_system_trigger or req_id.startswith('workflow_')
        ):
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
                workflow={'display_text': user_text, 'read_only': turn_read_only}
                if require_idle or req_id.startswith('workflow_') else None,
                now=now,
            )
            # A committed team entry acknowledges delivery, including system-triggered workflows.
            followup_outbox.reconcile(root_session_id, [{'role': 'user', 'request_id': req_id}], now=now)
        human = not (automated or is_internal_turn)
        if human:
            cfg = current['config']
            if teams.is_company_only_team(team_cfg) and not teams.is_company_only_team(cfg):
                cfg = team_cfg
            _record_team_goal_message(
                board, root_session_id, user_text, req_id, cfg, turn_entry_seq=turn_entry_seq,
            )
        hook_protocol.register_dispatch_intent(
            board, request_id=req_id, session_id=root_session_id,
            raw_text=(dispatch_intent or {}).get('raw_text', clean_text) if scheduled else user_text if human else clean_text,
            delivered_prompt=clean_text, input_kind='scheduled' if scheduled else 'human' if human else 'team_internal',
            source='schedule' if scheduled else 'team', has_images=bool(image_paths), quote_present=quote is not None,
        )
        board.bump_event_seq()
    except Exception as exc:
        _abort_team_start(board, root_session_id, req_id, stop_event, exc,
                          preserve_business_activity=is_worktree_conflict)
        raise

    def _orchestrate():
        outcome = 'completed'
        err_msg = None
        interrupted_by_shutdown = False
        try:
            if stop_event.is_set():
                raise InterruptedError('这条协同任务已在看板上停止')
            if is_service_shutting_down():
                raise _ServiceShutdownInterrupt()
            prior_entries = teams.list_ledger_entries(root_session_id)
            fresh_info = teams.get_team_session(root_session_id) or info
            cfg = fresh_info['config']
            if is_periodic_check:
                cfg = dict(cfg, mode='dynamic')
            if teams.is_company_only_team(team_cfg) and not teams.is_company_only_team(cfg):
                cfg = team_cfg
            if is_worktree_conflict:
                cfg = deepcopy(cfg)
                fg = cfg.get('final_gate')
                cfg['final_gate'] = {**(fg if isinstance(fg, dict) else {}), 'enabled': False}
                if isinstance(cfg.get('roles'), list):
                    for r in cfg['roles']:
                        if isinstance(r, dict):
                            r['review_gate'] = False
            cur_roles = teams.active_roles(cfg) or roles
            st = fresh_info['state'] or {}
            coordinated_workflow = cfg.get('mode') == 'dynamic' and req_id.startswith('workflow_')
            actor_sid = st.get('workflow_actor_sid') if coordinated_workflow else None
            mentioned_role, stripped_prompt = (teams.parse_user_mention(clean_text, cur_roles)
                                               if allow_user_mention else (None, clean_text))
            if mentioned_role is None and allow_user_mention and intent_role is not None:
                mentioned_role = next((r for r in cur_roles if r['id'] == intent_role['id']), None)
                stripped_prompt = clean_text
            prior_goals = [
                dict(entry, text=teams.parse_user_mention(entry['text'], cur_roles)[1] if allow_user_mention else entry['text'])
                for entry in prior_entries if entry['entry_kind'] == 'user' and entry['seq'] != turn_entry_seq
                and not is_worktree_conflict_trigger({'role': 'user', 'text': entry['text'],
                                                      'team_meta': entry.get('meta') or {}})
            ]
            if original_prompt:
                prior_prompt = teams.parse_user_mention(original_prompt, cur_roles)[1] if allow_user_mention else original_prompt
                if not any(entry['text'] == prior_prompt for entry in prior_goals):
                    prior_goals.insert(0, {'entry_kind': 'user', 'text': prior_prompt})

            def is_manual_resume_command(prompt):
                return post_stop_human_turn and prompt.strip(' 。！!') in {'恢复执行', '恢复任务'}

            def turn_goal(prompt):
                prompt = teams.strip_async_watch_context(prompt)
                if is_manual_resume_command(prompt):
                    prompt = '继续执行'
                return goal_anchor.continue_team_goal(prompt, prior_goals)

            def continuation_instruction(instruction):
                closeout = goal_anchor.CONTINUATION_CLOSEOUT_INSTRUCTION
                return instruction if closeout in instruction else f'{instruction}\n\n{closeout}'

            retry_upgrade = None
            if is_human_retry:
                retry_upgrade = next((
                    entry for entry in reversed(prior_entries)
                    if entry['seq'] > turn_start_seq and entry['entry_kind'] == 'handoff' and entry['meta'].get('escalated')
                ), None)
            retry_architect = next(
                (r for r in cur_roles if r['id'] == teams.coordinator_role_id(cfg)), None,
            ) if retry_upgrade else None
            # An explicitly bound workflow actor owns the turn even if its prompt mentions another role.
            if is_post_deploy_report:
                from tatai.web.handlers.worktree import bound_worktree

                record = bound_worktree(board, root_session_id, include_inactive=True) or {}
                handoff = (record.get('meta') or {}).get('deploy_handoff') or {}
                preferred = (handoff.get('request') or {}).get('role_id')
                by_role = {role['id']: role for role in cur_roles}
                preferred_role = by_role.get(preferred)
                dynamic = cfg.get('mode') != 'pipeline'
                if dynamic:
                    entry_id, _ = _resolve_dynamic_turn_entry(cfg, state, cur_roles=cur_roles, require_controller=True)
                    if preferred_role and not (preferred in {teams.coordinator_role_id(cfg), teams.entry_role_id(cfg)}
                                               or preferred_role.get('can_delegate')):
                        preferred_role = None
                else:
                    entry_id = teams.resolve_default_role_id(cfg, st)
                target_role = preferred_role or by_role.get(entry_id) or cur_roles[0]
                original_goal = goal_anchor.resolve_effective_turn_goal(
                    teams.strip_async_watch_context(st.get('last_user_prompt') or ''), turn_goal(clean_goal_input),
                )
                _execute_role_step(
                    board, root_session_id, cfg, target_role, continuation_instruction(clean_text),
                    allow_delegation=False, allow_probe=False, allow_escalation=False,
                    dynamic_controller=dynamic, step_index=1, total_steps=1,
                    user_goal=original_goal,
                    root_req_id=req_id, stop_event=stop_event, worker_executor=worker_executor,
                    turn_start_seq=turn_start_seq,
                )
            elif design_reply_intent in {'approve_with_revision', 'revise', 'cancel'}:
                cp = checkpoint
                saved_goal = teams.strip_async_watch_context(cp.get('user_goal') or st.get('last_user_prompt') or clean_goal_input)
                saved_mandates = cp.get('role_mandates') or {}
                coord_rid = (
                    cp.get('design_coordinator_role_id')
                    or cp.get('dynamic_coordinator_role_id')
                    or teams.coordinator_role_id(cfg)
                )
                target_coord = next(
                    (r for r in cur_roles if r['id'] == coord_rid),
                    None,
                ) or next(
                    (r for r in cur_roles if r['id'] == teams.coordinator_role_id(cfg)),
                    cur_roles[0],
                )
                base_max_hops = max(1, int(cfg.get('max_hops', 12) or 12))
                saved_hops = int(cp.get('dynamic_hops') or st.get('hop_count') or 0)
                saved_budget_hops = int(cp.get('dynamic_budget_hops', saved_hops))
                resume_budget = max(base_max_hops, int(cp.get('dynamic_hop_budget') or base_max_hops))
                design_frame = {
                    'hops': saved_hops,
                    'budget_hops': saved_budget_hops,
                    'hop_budget': resume_budget,
                    'escalated_to_coordinator': True,
                    'pending_escalation_takeover': False,
                    'stage_exec_secs': float(cp.get('stage_exec_secs') or 0.0),
                    'stage_uncached_tokens': int(cp.get('stage_uncached_tokens') or 0),
                    'stage_duration_notified_windows': _safe_nonneg_int(cp.get('stage_duration_notified_windows')),
                    'stage_budget_bypassed': cp.get('stage_budget_bypassed') is True,
                    'review_history': dict(cp.get('dynamic_review_history') or {}),
                    'proposal_review_rejects': _safe_nonneg_int(cp.get('proposal_review_rejects')),
                    'turn_start_head': cp.get('turn_start_head') or '',
                    'deferred_to_async_review': cp.get('deferred_to_async_review') is True,
                    'sync_review_deflect_count': _safe_nonneg_int(cp.get('sync_review_deflect_count')),
                    'deferred_review_files': list(cp.get('deferred_review_files') or ()),
                    **fresh_design_state,
                }
                if design_reply_intent == 'approve_with_revision':
                    design_instruction = (
                        f"用户已确认方案并附带以下调整要求，请据此调整方案与 <tower-spec>（如有变化）并立即派发编码、审查与验证工单直至交付：\n\n{clean_text}"
                    )
                elif design_reply_intent == 'revise':
                    design_instruction = (
                        "请结合上下文判断用户对待确认方案的回复。仅当用户明确同意开工（如确认、按此执行、开始落地）"
                        "或明确下达改动指令时，才根据回复调整方案，并在已授权范围内直接派发执行。"
                        "若用户只是补充痛点或观点、提出质疑、咨询澄清、要求修订方案或尚未明确同意开工，"
                        "请先回应并更新方案，继续附 <tower-design-confirm/> 等待确认。严禁擅自派发写入或部署工单。"
                        f"\n\n用户回复：{clean_text}"
                    )
                else:
                    design_instruction = (
                        f"用户已暂缓或取消本轮编码实施（{clean_text}）。请仅做只读回应或收口总结，严禁修改文件或派发任何写入工单。"
                    )
                outcome = _run_dynamic_flow(
                    board,
                    root_session_id,
                    cfg,
                    target_coord,
                    design_instruction,
                    user_goal=saved_goal,
                    turn_start_seq=turn_start_seq,
                    turn_started_at=turn_started_at,
                    turn_user_text=teams.strip_async_watch_context(st.get('last_user_prompt') or user_text),
                    role_mandates=saved_mandates,
                    harness_override=harness_override,
                    resume_frame=design_frame,
                    root_req_id=req_id,
                    image_paths=image_paths,
                    stop_event=stop_event,
                    worker_executor=worker_executor,
                    internal_control_turn=bool(worktree_task in {'post_deploy_report', 'post_deploy_continue', 'resolve_conflict'}
                                               or is_post_deploy_report or is_worktree_conflict
                                               or internal_repair or is_periodic_check),
                )
            elif (not resume_checkpoint and design_reply_intent != 'approve' and not coordinated_workflow
                  and (mentioned_role is not None or retry_architect)):
                retry_frame = None
                instruction = stripped_prompt
                user_goal = turn_goal(stripped_prompt)
                if goal_anchor.strip_continue_goal_prefix(user_goal) != user_goal:
                    instruction = f'{instruction}\n\n{user_goal}'
                if retry_architect:
                    instruction += f"\n\n本轮已由一线升级给你，请继续统筹至交付。升级交接：{retry_upgrade['text']}"
                    retry_hops = max(1, int(st.get('hop_count') or 0))
                    retry_frame = {
                        'hops': retry_hops,
                        'budget_hops': int(st.get('budget_hop_count', retry_hops)),
                        'escalated_to_coordinator': True,
                        **fresh_design_state,
                    }
                outcome = _run_dynamic_flow(
                    board,
                    root_session_id,
                    cfg,
                    retry_architect or mentioned_role,
                    instruction,
                    user_goal=user_goal,
                    turn_start_seq=turn_start_seq,
                    turn_started_at=turn_started_at,
                    turn_user_text=user_text,
                    harness_override=harness_override,
                    root_req_id=req_id,
                    image_paths=image_paths,
                    stop_event=stop_event,
                    worker_executor=worker_executor,
                    resume_frame=retry_frame,
                    direct_mention=bool(allow_user_mention and mentioned_role and not (retry_architect or require_controller)),
                    design_gate_state=fresh_design_state,
                    preserve_sticky_role=is_human_retry,
                    internal_control_turn=bool(worktree_task in {'post_deploy_report', 'post_deploy_continue', 'resolve_conflict'}
                                               or is_post_deploy_report or is_worktree_conflict
                                               or internal_repair or is_periodic_check),
                )
            elif resume_checkpoint or design_reply_intent == 'approve':
                cp = checkpoint
                extra = '' if design_reply_intent == 'approve' else (f"\n\n用户补充说明：{clean_text}" if clean_text else '')
                restart_context = ''
                if service_restart:
                    restart_context = _build_service_restart_context(board, root_session_id, cp)
                saved_goal = teams.strip_async_watch_context(cp.get('user_goal') or st.get('last_user_prompt') or '')
                approval_text, confirmed_summary = ('', '')
                if cp.get('kind') == 'design_confirm':
                    approval_text, confirmed_summary = _format_design_confirm_approval_text(
                        cp, note='' if design_reply_intent == 'approve' else clean_text)
                    if confirmed_summary and confirmed_summary not in saved_goal:
                        saved_goal = f"{saved_goal}\n【用户已确认继续执行】：{confirmed_summary}" if saved_goal else approval_text
                saved_mandates = cp.get('role_mandates') or {}
                if cp.get('dynamic_resume_role_id'):
                    base_max_hops = max(1, int(cfg.get('max_hops', 12) or 12))
                    saved_hops = int(cp.get('dynamic_hops') or 0)
                    saved_budget_hops = int(cp.get('dynamic_budget_hops', saved_hops))
                    checkpoint_kind = cp.get('kind')
                    resume_guard_kind = cp.get('resume_guard_kind', checkpoint_kind)
                    hop_limit_kind = cp.get('hop_limit_kind', 'budget') if resume_guard_kind == 'hop_limit_guard' else None
                    # Historical cumulative checkpoints stored their old cap in hop_limit.
                    legacy_budget = cp.get('hop_limit') if hop_limit_kind == 'budget' else None
                    resume_budget = max(base_max_hops, int(cp.get('dynamic_hop_budget') or legacy_budget or base_max_hops))
                    if resume_guard_kind in {'hop_limit_guard', 'convergence_guard', 'delegation_parse_error'}:
                        if hop_limit_kind == 'budget' or saved_budget_hops >= resume_budget:
                            resume_budget = max(resume_budget, saved_budget_hops) + max(1, min(10, base_max_hops))
                    convergence_state = (
                        cp.get('dynamic_convergence_state')
                        if checkpoint_kind in {
                            'hop_limit_guard', 'harness_unavailable', 'company_channel',
                            'service_restart', 'recovery_human_verify', 'design_confirm', 'delegation_parse_error', _GOAL_CATCHUP_CHECKPOINT,
                        } else None
                    )
                    if resume_guard_kind == 'convergence_guard':
                        convergence_state = None
                    saved_attaches = (
                        dict(cp.get('worker_attaches') or {})
                        if checkpoint_kind in {'service_restart', 'recovery_human_verify', 'desktop_question_resume'} and isinstance(cp.get('worker_attaches'), dict) else {}
                    )
                    dyn_role = next(
                        (r for r in cur_roles if r['id'] == cp['dynamic_resume_role_id']),
                        cur_roles[0],
                    )
                    resume_prompt = (cp.get('pending_instruction') or saved_goal or '请继续执行你的职责任务。') + extra
                    coord_id = cp.get('dynamic_coordinator_role_id')
                    if approval_text and not coord_id:
                        resume_prompt += (
                            f"\n\n用户卡片确认：{approval_text}\n"
                            '请立即在授权范围内执行闭环，严禁再次弹确认卡或让用户复读口令。'
                        )
                    start_for_resume = dyn_role
                    pending_takeover = cp.get('pending_escalation_takeover')
                    handoff_logged = bool(cp.get('dynamic_handoff_logged', True))
                    # A prelogged legacy wave already used one budget unit at dispatch.
                    legacy_wave_charged = 'dynamic_budget_hops' not in cp and saved_hops > 0 and handoff_logged
                    resume_frame = {
                        'turn_accumulated_metrics': dict(cp.get('turn_accumulated_metrics') or {}),
                        'preserve_in_turn_session': cp.get('preserve_in_turn_session') is True,
                        'force_rotate_reason': cp.get('force_rotate_reason'),
                        'force_fresh': cp.get('force_fresh') is True,
                        'hops': saved_hops,
                        **({'restart_context': restart_context} if restart_context else {}),
                        'budget_hops': saved_budget_hops,
                        'hop_budget': resume_budget,
                        'escalated_to_coordinator': cp.get('escalated_to_coordinator') is True,
                        'pending_escalation_takeover': pending_takeover,
                        'dispatch_escalation': resume_guard_kind == 'hop_limit_guard' and pending_takeover is True,
                        'pending_coordinator_summary': cp.get('pending_coordinator_summary') is True,
                        'wave_budget_charged': bool(cp.get('dynamic_wave_budget_charged') or legacy_wave_charged),
                        'probe_rejections': _safe_nonneg_int(cp.get('dynamic_probe_rejections')),
                        'architect_feedback': dict(cp.get('dynamic_architect_feedback') or {}),
                        'proposal_review_rejects': _safe_nonneg_int(cp.get('proposal_review_rejects')),
                        'delegation_parse_rejects': (
                            0 if checkpoint_kind == 'delegation_parse_error' else _safe_nonneg_int(cp.get('delegation_parse_rejects'))
                        ),
                        'parse_diagnostics': list(cp.get('parse_diagnostics') or []),
                        'stage_exec_secs': float(cp.get('stage_exec_secs') or 0.0),
                        'stage_uncached_tokens': int(cp.get('stage_uncached_tokens') or 0),
                        'stage_duration_notified_windows': _safe_nonneg_int(cp.get('stage_duration_notified_windows')),
                        'stage_budget_bypassed': cp.get('stage_budget_bypassed') is True,
                        'review_history': dict(cp.get('dynamic_review_history') or {}),
                        'turn_start_head': cp.get('turn_start_head') or '',
                        'deferred_to_async_review': cp.get('deferred_to_async_review') is True,
                        'sync_review_deflect_count': _safe_nonneg_int(cp.get('sync_review_deflect_count')),
                        'deferred_review_files': list(cp.get('deferred_review_files') or ()),
                        **fresh_design_state,
                    }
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
                            resume_frame.update({
                                'blocked_role': dict(dyn_role, _orch_force_rotate_reason=cp.get('force_rotate_reason')),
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
                                'handoff_logged': handoff_logged,
                            })
                    if convergence_state is not None:
                        resume_frame['convergence_state'] = convergence_state
                    if saved_attaches:
                        resume_frame['worker_attaches'] = saved_attaches
                    outcome = _run_dynamic_flow(
                        board,
                        root_session_id,
                        cfg,
                        start_for_resume,
                        resume_prompt + restart_context,
                        user_goal=saved_goal,
                        turn_start_seq=turn_start_seq,
                        turn_started_at=turn_started_at,
                        turn_user_text=teams.strip_async_watch_context(
                            cp.get('turn_user_text') or st.get('last_user_prompt') or user_text,
                        ),
                        role_mandates=saved_mandates,
                        harness_override=harness_override,
                        resume_frame=resume_frame,
                        root_req_id=req_id,
                        image_paths=image_paths,
                        stop_event=stop_event,
                        worker_executor=worker_executor,
                        internal_control_turn=bool(worktree_task in {'post_deploy_report', 'post_deploy_continue', 'resolve_conflict'}
                                                   or is_post_deploy_report or is_worktree_conflict
                                                   or internal_repair or is_periodic_check),
                    )
                else:
                    next_idx = int(cp.get('next_stage_index', 0))
                    resume_prompt = (
                        cp.get('pending_instruction')
                        or '用户已确认上一阶段产物，请继续执行本阶段职责任务。'
                    ) + extra + restart_context
                    outcome = _run_pipeline_flow(
                        board,
                        root_session_id,
                        cfg,
                        resume_prompt,
                        start_idx=next_idx,
                        force_rotate_reason=cp.get('force_rotate_reason'),
                        force_fresh=cp.get('force_fresh') is True,
                        stage_plan=cp.get('pending_stage_plan') or None,
                        user_goal=saved_goal,
                        turn_start_seq=turn_start_seq,
                        turn_user_text=teams.strip_async_watch_context(st.get('last_user_prompt') or user_text),
                        role_mandates=saved_mandates,
                        harness_override=harness_override,
                        role_harness_overrides=cp.get('role_harness_overrides') or None,
                        root_req_id=req_id,
                        initial_revisions=int(cp.get('revisions_used') or st.get('revision_count') or 0),
                        image_paths=image_paths,
                        stop_event=stop_event,
                        worker_executor=worker_executor,
                        resume_worker_attaches=(
                            dict(cp.get('worker_attaches') or {})
                            if cp.get('kind') in {'service_restart', 'recovery_human_verify', 'desktop_question_resume'} and isinstance(cp.get('worker_attaches'), dict) else None
                        ),
                    )
            else:
                parsed = (teams.parse_prompt_role_assignments(clean_text, cur_roles)
                          if allow_user_mention or is_scheduled_launch else {'role_mandates': {}, 'custom_plan': False})
                role_mandates = parsed.get('role_mandates') or {}
                goal_text = teams.strip_async_watch_context(parsed.get('user_goal') or clean_goal_input)
                turn_user_text = user_text
                followup_text = teams.parse_user_mention(user_text, cur_roles)[1] if allow_user_mention else user_text
                execution_continuation = (
                    is_manual_resume_command(followup_text) or goal_anchor.is_execution_continuation(followup_text)
                )
                user_goal = turn_goal(followup_text if execution_continuation else goal_text)
                instruction = clean_text or (
                    '请查看上传的图片并按你的职责处理。' if cfg.get('mode') == 'pipeline'
                    else '请查看上传的图片并统筹处理。'
                )
                if is_periodic_check:
                    instruction += ('\n\n本轮为守望定时巡检：主控单角色直接轻量检查一次。仍在等待时不要派发 Worker 或启动编队流水线，'
                                    '只输出 <tower-watch-still-waiting summary="简短进展"/>。'
                                    '仅外部状态确有变化且需要多角色执行时才委派；结束等待时输出 <tower-watch-done />。')
                if allow_user_mention and not is_internal_turn and not turn_read_only and execution_continuation:
                    if user_goal != followup_text and goal_anchor.strip_continue_goal_prefix(user_goal) != user_goal:
                        instruction = f'{instruction}\n\n{user_goal}'
                    pending_spec = ''
                    for entry in reversed(prior_entries):
                        if entry['seq'] >= turn_start_seq:
                            continue
                        meta = entry.get('meta') or {}
                        if _is_gate_receipt_boundary(entry) or (
                            entry['entry_kind'] == 'role_reply'
                            and (_step_changed_files(meta) or meta.get('commit_deltas'))
                        ):
                            pending_spec = ''
                            break
                        if entry['entry_kind'] == 'spec' and not pending_spec:
                            pending_spec = entry['text'].strip()
                        if entry['entry_kind'] == 'user':
                            _, previous_text = teams.parse_user_mention(entry['text'], cur_roles)
                            if goal_anchor.is_substantive_goal(previous_text):
                                break
                    if pending_spec or state.get('last_turn_was_proposal'):
                        teams.update_team_state(root_session_id, continuing_pending_plan=True)
                        if pending_spec:
                            instruction += f'\n\n请执行此前待落地的方案：\n{pending_spec}'
                            if not goal_anchor.is_substantive_goal(goal_anchor.strip_continue_goal_prefix(user_goal)):
                                user_goal = f'请执行此前待落地的方案：\n{pending_spec}'
                        else:
                            instruction += '\n\n请执行上一轮拟定的方案，并在完成后提交实际验收结果。'
                if is_automatic_continuation:
                    if original_prompt:
                        user_goal = turn_goal(original_prompt)
                    turn_user_text = original_prompt or goal_anchor.strip_continue_goal_prefix(user_goal)
                    instruction = continuation_instruction(instruction)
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
                        instruction,
                        start_idx=0,
                        stage_plan=parsed['stage_plan'],
                        user_goal=user_goal,
                        turn_start_seq=turn_start_seq,
                        turn_user_text=turn_user_text,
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
                        instruction,
                        start_idx=0,
                        stage_plan=parsed.get('stage_plan') or None,
                        user_goal=user_goal,
                        turn_start_seq=turn_start_seq,
                        turn_user_text=turn_user_text,
                        role_mandates=role_mandates,
                        harness_override=harness_override,
                        root_req_id=req_id,
                        image_paths=image_paths,
                        stop_event=stop_event,
                        worker_executor=worker_executor,
                    )
                else:
                    if coordinated_workflow:
                        entry_id, entry_escalated = _workflow_entry_role_id(fresh_info, actor_sid), False
                    elif dynamic_entry is not None and cfg == initial_cfg:
                        entry_id, entry_escalated = dynamic_entry
                    else:
                        entry_id, entry_escalated = _resolve_dynamic_turn_entry(
                            cfg, state, cur_roles=cur_roles, system_trigger=system_trigger,
                            internal_repair=internal_repair, require_controller=require_controller,
                            user_prompt=editable_prompt(user_text),
                            allow_direct_architect_route=bool(allow_user_mention and not is_internal_turn
                                                             and not mentioned and not turn_read_only),
                        )
                    pinned_id = teams.sticky_role_id(cfg, st)
                    entry = next((r for r in cur_roles if r['id'] == entry_id), cur_roles[0])
                    resume_frame = ({'escalated_to_coordinator': True, 'pending_escalation_takeover': False,
                                     **fresh_design_state} if entry_escalated else None)
                    outcome = _run_dynamic_flow(
                        board,
                        root_session_id,
                        cfg,
                        entry,
                        instruction,
                        user_goal=user_goal,
                        turn_start_seq=turn_start_seq,
                        turn_started_at=turn_started_at,
                        turn_user_text=turn_user_text,
                        role_mandates=role_mandates,
                        harness_override=harness_override,
                        root_req_id=req_id,
                        image_paths=image_paths,
                        stop_event=stop_event,
                        worker_executor=worker_executor,
                        resume_frame=resume_frame,
                        direct_mention=bool(allow_user_mention and pinned_id and pinned_id == entry_id
                                            and not (coordinated_workflow or require_controller)),
                        design_gate_state=fresh_design_state,
                        preserve_sticky_role=is_internal_turn,
                        internal_control_turn=bool(worktree_task in {'post_deploy_report', 'post_deploy_continue', 'resolve_conflict'}
                                                   or is_post_deploy_report or is_worktree_conflict
                                                   or internal_repair or is_periodic_check),
                    )
            if outcome == 'completed' and not stop_event.is_set():
                _notify_completed_turn_archive(
                    board, root_session_id, cfg, req_id, turn_start_seq,
                    clean_text or st.get('last_user_prompt') or '', worker_executor,
                )
        except _ServiceShutdownInterrupt:
            interrupted_by_shutdown = True
        except InterruptedError as exc:
            if is_service_shutting_down() and not stop_event.is_set():
                interrupted_by_shutdown = True
            else:
                outcome = 'stopped'
                err_msg = str(exc) or '已停止'
        except Exception as exc:
            if _is_interpreter_shutdown_error(exc) or is_service_shutting_down():
                interrupted_by_shutdown = True
            else:
                outcome = 'failed'
                err_msg = str(exc)[:400] or type(exc).__name__
        except BaseException:
            interrupted_by_shutdown = True
            raise
        finally:
            ctx = _active_run(root_session_id)
            if ctx is not None:
                with ctx.lock:
                    ctx.phase = 'settling'
            if interrupted_by_shutdown or (
                is_service_shutting_down() and outcome == 'failed' and not stop_event.is_set()
            ):
                _LOG.info(
                    'Team turn %s interrupted by service shutdown; preserving running/inflight checkpoint for restart recovery',
                    root_session_id,
                )
                claim_workspaces = set()
                try:
                    with board.lock:
                        task = board.sessions.get(root_session_id)
                        actor_task = board.sessions.get(state_updates['workflow_actor_sid']) or {}
                        claim_workspaces = {(task or {}).get('cwd'), actor_task.get('cwd')}
                except Exception:
                    pass
                for claim_cwd in claim_workspaces:
                    try:
                        ActiveWorkspaceClaims.release_session(claim_cwd, root_session_id)
                    except Exception:
                        pass
                with _active_runs_lock:
                    if _active_stop_events.get(root_session_id) is stop_event:
                        _active_stop_events.pop(root_session_id, None)
                        _active_runs.pop(root_session_id, None)
                interrupted_by_shutdown = True
        if interrupted_by_shutdown:
            return
        if outcome == 'paused_checkpoint' and checkpoint.get('kind') == 'service_restart':
            current_state = (teams.get_team_session(root_session_id) or {}).get('state') or {}
            next_checkpoint = current_state.get('checkpoint') or {}
            if next_checkpoint.get('kind') == 'harness_unavailable':
                outcome = 'failed'
                detail = next_checkpoint.get('reason') or '宿主通道失联'
                err_msg = f'Tower 重启后无法启动自动恢复执行器：{detail}'[:400]
        if stop_event.is_set():
            outcome = 'stopped'
        periodic_verdict = {}
        if is_periodic_check:
            replies = [e for e in teams.list_ledger_entries(root_session_id, after_seq=turn_start_seq)
                       if e.get('entry_kind') == 'role_reply']
            periodic_verdict = worktree_handlers.settle_background_periodic_watch(
                board, root_session_id, request_id=req_id,
                final_text=replies[-1].get('text', '') if replies else None,
                has_error=bool(err_msg or outcome in {'failed', 'stopped'}),
                needs_human=outcome == 'paused_checkpoint',
            )
            if periodic_verdict.get('quiet_noop') is True:
                outcome = 'awaiting_async'
        gate_warning = None
        if outcome == 'completed':
            final_state = (teams.get_team_session(root_session_id) or {}).get('state') or {}
            last_gate = final_state.get('final_gate_state') or {}
            if not is_post_deploy_report and last_gate.get('gate_verdict') == 'FUSE_WARNING':
                detail = last_gate.get('summary') or '必检项仍需核对'
                gate_warning = f'自动复核有提醒。{detail}'[:400]
        if outcome == 'completed' and not (gate_warning or is_internal or turn_read_only or stop_event.is_set()):
            try:
                watches = schedule_store.has_active_watch(root_session_id, armed_after=turn_started_at)
                if watches:
                    outcome = 'awaiting_async'
                    controller, escalated = teams.resolve_active_controller_state(cfg, final_state)
                    _record_watch_controller(
                        (job for job in watches if not (job.get('watch_meta') or {}).get('team_controller_role_id')),
                        controller, escalated,
                    )
            except (OSError, sqlite3.Error, schedule_store.ScheduleValidationError):
                _LOG.warning('Unable to check newly armed async watches for %s', root_session_id, exc_info=True)
        waiting_for_deploy = False
        try:
            if is_post_deploy_report:
                stopped_by_user = outcome == 'stopped' or stop_event.is_set()
                worktree_handlers.finish_post_deploy_report(
                    board, root_session_id, req_id,
                    completed=outcome == 'completed' and not stopped_by_user,
                    canceled=stopped_by_user,
                )
            elif outcome == 'completed' and not (gate_warning or is_internal or stop_event.is_set()):
                if not (turn_read_only or (user_meta or {}).get('guest_tool_policy')):
                    _apply_coordinator_deploy_callback_cancel(board, root_session_id, cfg, turn_start_seq)
                waiting_for_deploy = worktree_handlers.prepare_post_deploy_report_wait(board, root_session_id)
        except Exception:
            _LOG.exception('Unable to update deployment report state for %s', root_session_id)
        done_at = time.time()
        claim_workspaces = set()
        settled_state = {}
        # Settle durable team state before updating board.sessions/board.followups so UI polls
        # never observe followup.status == 'failed' while team.status is still 'running'.
        with board.lock:
            try:
                if stop_event.is_set():
                    outcome = 'stopped'
                    gate_warning = None
                waiting_for_watch = outcome == 'awaiting_async'
                if outcome == 'stopped' and not err_msg:
                    err_msg = '这条协同任务已在看板上停止'
                updates = {
                    'status': 'idle' if outcome in {'completed', 'awaiting_async'} else outcome,
                    'last_turn_outcome': 'fuse_warning' if gate_warning and outcome == 'completed' else outcome,
                    'turn_read_only': outcome == 'paused_checkpoint' and turn_read_only,
                    'turn_id': None,
                    'post_stop_turn': None,
                    'active_internal_worktree_task': None,
                    'workflow_actor_sid': None,
                    'active_role_id': None,
                    'active_role_can_delegate': False,
                    'active_role_is_coordinator': False,
                    'active_worker_sid': None,
                    'active_roles': [],
                    'active_worker_baseline': 0,
                    'active_harness': None,
                    'active_role_name': None,
                    'active_role_host': None,
                    'phase_label': None,
                    'active_probe': None,
                    'stage_duration_notice': None,
                    'hold_coordinator_draft': False,
                    'active_task_brief': None,
                    'last_error': err_msg if outcome in {'failed', 'stopped'} else None,
                }
                if outcome == 'paused_checkpoint' and (turn_read_only or req_id.startswith('workflow_')):
                    finished_info = teams.get_team_session(root_session_id)
                    next_checkpoint = finished_info['state'].get('checkpoint') if finished_info else None
                    next_checkpoint = dict(next_checkpoint or {}, turn_read_only=turn_read_only)
                    if req_id.startswith('workflow_'):
                        next_checkpoint['workflow_turn_id'] = req_id
                        next_checkpoint['workflow_actor_sid'] = state_updates['workflow_actor_sid']
                    updates['checkpoint'] = next_checkpoint
                updates['inflight_checkpoint'] = None
                current_settled_state = (teams.get_team_session(root_session_id) or {}).get('state') or {}
                updates.update(_release_completed_sticky_role(
                    cfg, current_settled_state, outcome=outcome, waiting_for_deploy=waiting_for_deploy,
                    is_worktree_conflict=is_worktree_conflict, internal_repair=internal_repair))
                if is_worktree_conflict:
                    updates['final_gate_state'] = state.get('final_gate_state')
                if outcome in {'completed', 'awaiting_async', 'stopped'}:
                    updates['restart_recovery_attempts'] = []
                if outcome != 'paused_checkpoint':
                    updates['checkpoint'] = None
                    if outcome in {'stopped', 'failed'}:
                        current_state = (teams.get_team_session(root_session_id) or {}).get('state') or {}
                        if (current_state.get('final_gate_state') or {}).get('status') == 'running':
                            updates['final_gate_state'] = None
                settled_state = teams.update_team_state(
                    root_session_id, record_manual_stop=outcome == 'stopped', **updates,
                ) or {}
            except Exception:
                _LOG.exception('Failed to settle team state for %s', root_session_id)
            try:
                task = board.sessions.get(root_session_id)
                actor_task = board.sessions.get(state_updates['workflow_actor_sid']) or {}
                claim_workspaces = {(task or {}).get('cwd'), actor_task.get('cwd')}
                silent_watch_handoff = worktree_handlers.silent_background_watch_handoff(
                    task or {}, is_background_turn=is_background_turn, active_watch=waiting_for_watch,
                    team={'enabled': True, 'last_turn_outcome': outcome,
                          'checkpoint': settled_state.get('checkpoint'),
                          'final_gate_state': settled_state.get('final_gate_state')},
                    has_error=bool(err_msg or gate_warning or outcome in {'failed', 'stopped'}),
                )
                business_snapshot = None
                if silent_watch_handoff:
                    seen_at = getattr(board, 'read_markers', {}).get(root_session_id, 0)
                    read_during_turn = (
                        seen_at > pre_seen_at and seen_at >= (pre_business_activity_at or 0)
                    )
                    business_snapshot = {
                        'last_activity_at': pre_business_activity_at,
                        'app_unread': pre_app_unread and not read_during_turn,
                    }
                _settle_team_board_session(
                    board, root_session_id, now=done_at, event='team_turn_done',
                    error=err_msg if outcome in {'failed', 'stopped'} else None,
                    unread=not waiting_for_deploy and outcome in {
                        'completed', 'paused_checkpoint', 'awaiting_async', 'failed',
                    },
                    preserve_business_activity=is_worktree_conflict or silent_watch_handoff,
                    business_snapshot=business_snapshot,
                )
                fstate = board.followups.get(root_session_id)
                if fstate:
                    fstate.update(
                        status='failed' if outcome in {'failed', 'stopped'} else 'completed',
                        stopped=(outcome == 'stopped'),
                        error=err_msg,
                        updated_at=done_at,
                    )
            finally:
                antigravity_stops(board).pop(root_session_id, None)
                claude_stops(board).pop(root_session_id, None)
        if (outcome == 'paused_checkpoint' and not stop_event.is_set()
                and (settled_state.get('checkpoint') or {}).get('kind') == 'design_confirm'):
            _notify_todo_sink(board, 'notify_session_changed', root_session_id, reason='waiting_confirmation')
        for claim_cwd in claim_workspaces:
            ActiveWorkspaceClaims.release_session(claim_cwd, root_session_id)
        try:
            if not is_worktree_conflict:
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
            if stop_event.is_set():
                outcome = 'stopped'
            if outcome == 'paused_checkpoint' and not is_worktree_conflict:
                try:
                    paused_state = (teams.get_team_session(root_session_id) or {}).get('state') or {}
                    if _is_auto_resumable(paused_state, time.time()):
                        _ensure_native_resume_watcher(board, [root_session_id])
                except Exception:
                    _LOG.exception('Unable to check automatic checkpoint recovery for %s', root_session_id)
            elif outcome == 'failed' and checkpoint.get('kind') == 'service_restart':
                try:
                    from tatai.core.dispatch import wake_worktree_waiters
                    wake_worktree_waiters(board)
                except Exception:
                    _LOG.exception('Unable to wake Worktree waiters for %s', root_session_id)
        finally:
            with _active_runs_lock:
                if stop_event.is_set():
                    outcome = 'stopped'
                if _active_stop_events.get(root_session_id) is stop_event:
                    _active_stop_events.pop(root_session_id, None)
                    _active_runs.pop(root_session_id, None)
        _notify_scheduler_idle(board, root_session_id)
        board.bump_event_seq()
        notify = getattr(board, '_feishu_service', None)
        if notify is not None and not waiting_for_deploy and not waiting_for_watch:
            try:
                from tatai.core.board import _notify_feishu
                _notify_feishu(board)
            except Exception:
                pass
        if outcome in {'completed', 'awaiting_async'} and not (
            gate_warning or is_post_deploy_report
        ):
            try:
                from tatai.core import deploy_queue
                from tatai.web.handlers.worktree import dispatch_ready_worktree_auto_merges
                if outcome == 'completed' and not (turn_read_only or is_worktree_conflict):
                    deploy_queue.ensure_completed_turn_armed(board, root_session_id, request_id=req_id)
                dispatch_ready_worktree_auto_merges(board)
            except Exception:
                _LOG.exception('Unable to dispatch automatic Worktree merge for %s', root_session_id)
        if outcome in {'completed', 'awaiting_async', 'stopped'}:
            try:
                from tatai.core import worktree_integrator
                worktree_integrator.flush_pending_post_deploy_continuations(board)
            except Exception:
                _LOG.exception('Unable to flush pending post-deploy continuations for %s', root_session_id)
            _dispatch_next_team_followup(board, root_session_id)

    try:
        if is_service_shutting_down():
            raise _ServiceShutdownInterrupt()
        threading.Thread(target=_orchestrate, daemon=True, name=f'team-orch-{root_session_id[:8]}').start()
    except (_ServiceShutdownInterrupt, RuntimeError) as exc:
        if isinstance(exc, _ServiceShutdownInterrupt) or _is_interpreter_shutdown_error(exc) or is_service_shutting_down():
            with _active_runs_lock:
                if _active_stop_events.get(root_session_id) is stop_event:
                    _active_stop_events.pop(root_session_id, None)
                    _active_runs.pop(root_session_id, None)
            return req_id
        _abort_team_start(board, root_session_id, req_id, stop_event, exc,
                          preserve_business_activity=is_worktree_conflict)
        raise
    return req_id


def resume_team_for_answered_desktop_worker(
    board,
    root_session_id,
    worker_sid,
    *,
    baseline_count=0,
    harness='app',
):
    """Attach an inactive team orchestrator to a worker resumed by a board desktop-question answer."""
    if not root_session_id or not worker_sid or is_team_run_active(root_session_id):
        return False
    with board.lock:
        if root_session_id not in board.sessions:
            return False
    info = teams.get_team_session(root_session_id)
    if not info:
        return False
    state = info.get('state') or {}
    if state.get('enabled', True) is not True or state.get('status') == 'running':
        return False
    cfg = info.get('config') or {}
    roles = cfg.get('roles') or []
    if not roles:
        return False
    role_id = None
    for rid, worker in (info.get('workers') or {}).items():
        if isinstance(worker, dict) and worker.get('worker_session_id') == worker_sid:
            role_id = rid
            break
    if not role_id:
        return False
    base_rid = teams.base_role_id(role_id)
    role = next((r for r in roles if r.get('id') == role_id), None) or next(
        (r for r in roles if r.get('id') == base_rid), None,
    )
    if role is None:
        return False
    attach_key = _worker_attach_key(role['id'])
    attach_entry = {
        'worker_sid': worker_sid,
        'baseline_count': max(0, int(baseline_count or 0)),
        'host': 'antigravity',
        'harness': harness or 'app',
        'dispatched_at': time.time(),
        'live_in_process': True,
    }
    existing_cp = (
        state.get('checkpoint')
        if state.get('status') == 'paused_checkpoint' and isinstance(state.get('checkpoint'), dict)
        else None
    )
    if (
        existing_cp is not None
        and existing_cp.get('kind') == 'service_restart'
        and existing_cp.get('dynamic_resume_role_id') == role['id']
    ):
        resume_cp = dict(existing_cp)
        attaches = dict(resume_cp.get('worker_attaches') or {})
        attaches[attach_key] = attach_entry
        resume_cp['worker_attaches'] = attaches
        resume_cp['kind'] = 'desktop_question_resume'
        resume_cp.setdefault('turn_commitment', teams.TURN_COMMITMENT_AUTHORIZED)
    else:
        user_goal = (state.get('last_user_prompt') or '').strip()
        if not user_goal:
            entries = teams.list_ledger_entries(root_session_id)
            last_user = next((e for e in reversed(entries) if e.get('entry_kind') == 'user'), None)
            user_goal = (last_user.get('text') or '').strip() if last_user else ''
        fallback_goal = user_goal or '请按用户在看板问题卡片中的选择继续执行。'
        if cfg.get('mode') == 'pipeline':
            role_idx = next((idx for idx, r in enumerate(roles) if r.get('id') == role['id']), 0)
            resume_cp = {
                'kind': 'desktop_question_resume',
                'next_stage_index': role_idx,
                'pending_instruction': fallback_goal,
                'user_goal': fallback_goal,
                'turn_commitment': teams.TURN_COMMITMENT_AUTHORIZED,
                'design_confirmation_required': False,
                'design_confirmed': True,
                'design_confirmed_by_checkpoint': False,
                'worker_attaches': {attach_key: attach_entry},
            }
        else:
            coord_id = teams.coordinator_role_id(cfg)
            entry_id = teams.entry_role_id(cfg)
            is_controller = role['id'] in {coord_id, entry_id} or bool(role.get('can_delegate'))
            resume_cp = {
                'kind': 'desktop_question_resume',
                'dynamic_resume_role_id': role['id'],
                'dynamic_coordinator_role_id': None if is_controller else coord_id,
                'escalated_to_coordinator': (role['id'] == coord_id and role['id'] != entry_id) or not is_controller,
                'dynamic_handoff_logged': True,
                'dynamic_hops': max(0, int(state.get('hop_count') or 0)),
                'dynamic_budget_hops': max(0, int(state.get('budget_hop_count') or state.get('hop_count') or 0)),
                'pending_instruction': fallback_goal,
                'user_goal': fallback_goal,
                'turn_commitment': teams.TURN_COMMITMENT_AUTHORIZED,
                'design_confirmation_required': False,
                'design_confirmed': True,
                'design_confirmed_by_checkpoint': False,
                'worker_attaches': {attach_key: attach_entry},
            }
    try:
        start_team_turn(
            board,
            root_session_id,
            prompt='',
            resume_checkpoint=True,
            override_checkpoint=resume_cp,
            record_user_entry=False,
        )
    except TeamBusyError:
        return False
    return True


def _abort_team_start(board, root_session_id, req_id, stop_event, error, *, preserve_business_activity=False):
    with board.lock, _active_runs_lock:
        try:
            now = time.time()
            stopped = stop_event.is_set()
            status = 'stopped' if stopped else 'failed'
            reason = ('这条协同任务已在看板上停止' if stopped else
                      f'无法启动协同执行器：{str(error)[:300] or type(error).__name__}')
            teams.update_team_state(
                root_session_id, status=status, last_turn_outcome=status, last_error=reason,
                record_manual_stop=stopped,
                turn_read_only=False, turn_id=None, checkpoint=None, inflight_checkpoint=None,
                post_stop_turn=None,
                active_internal_worktree_task=None, workflow_actor_sid=None, phase_label=None, active_roles=[],
                active_probe=None,
            )
            _settle_team_board_session(board, root_session_id, now=now, event='team_turn_done', error=reason,
                                       preserve_business_activity=preserve_business_activity)
            followup = board.followups.get(root_session_id) or {}
            if followup.get('client_request_id') == req_id:
                followup.update(status='failed', stopped=stopped, error=reason, updated_at=now)
        finally:
            if _active_stop_events.get(root_session_id) is stop_event:
                _active_stop_events.pop(root_session_id, None)
                _active_runs.pop(root_session_id, None)
    _notify_scheduler_idle(board, root_session_id)
    if req_id.startswith('workflow_'):
        followup_outbox.sync_from_followup(
            root_session_id, req_id, status='canceled' if stopped else 'failed', error=reason,
        )
    _publish_team_settlement(board)


def _dispatch_next_team_followup(board, root_session_id):
    from tatai.core.dispatch import dispatch_ready_cli_followups, wake_worktree_waiters

    wake_worktree_waiters(board)
    try:
        dispatch_ready_cli_followups(board, team_session_id=root_session_id)
    except Exception:
        logging.getLogger(__name__).exception('Unable to dispatch queued team follow-up for %s', root_session_id)


def _abort_single_worker(board, worker_sid, *, force=False):
    """Signal one host worker. Return whether an Antigravity desktop invocation was canceled."""
    now = time.time()
    with antigravity_desktop_dispatch_lock(worker_sid), board.lock:
        wtask = board.sessions.get(worker_sid) or {}
        fstate = board.followups.get(worker_sid) or {}
        bridge = fstate.get('bridge')
        wprovider = wtask.get('provider')
        wturn = wtask.get('turn_id')
        wnative_id = wtask.get('native_session_id') or worker_sid
        if force and isinstance(wtask, dict) and wtask.get('status') == 'running':
            wtask.update(status='completed', status_pending=False, last_event='board_stopped', updated_at=now, completed_at=now)
        if wprovider == 'antigravity':
            antigravity_desktop_takeovers(board).pop(worker_sid, None)
            if force:
                antigravity_stops(board).pop(worker_sid, None)
                antigravity_waits(board).drop_session(worker_sid, {'permission', 'question', 'standby'})
            else:
                antigravity_stops(board)[worker_sid] = now
    for method_name in ('interrupt', 'stop', 'cancel'):
        fn = getattr(bridge, method_name, None)
        if callable(fn):
            try:
                fn()
                break
            except Exception:
                pass
    if wprovider == 'antigravity':
        try:
            if cancel_antigravity_invocation(wnative_id):
                return True
        except Exception:
            pass
    elif wprovider == 'claude':
        if force:
            claude_stops(board).pop(worker_sid, None)
        else:
            claude_stops(board)[worker_sid] = now
        mark_claude_stopped(worker_sid)
    elif wprovider == 'codex' and wturn:
        try:
            interrupt_app_turn(worker_sid, wturn)
        except Exception:
            pass
    return False


def pause_associated_watches(board, sid, *, reason, paused_by):
    try:
        paused = schedule_store.pause_session_watches(sid, reason=reason, paused_by=paused_by)
    except (OSError, sqlite3.Error, schedule_store.ScheduleValidationError):
        _LOG.warning('Unable to pause async watches for %s', sid, exc_info=True)
        return []
    if paused_by == 'user_stop':
        get_engine = getattr(board, 'scheduler_engine', None)
        cancel_pending = getattr(get_engine(), 'cancel_pending_session_watch_runs', None) if callable(get_engine) else None
        if callable(cancel_pending):
            cancel_pending(sid)
    if paused:
        board.bump_event_seq()
    return paused


def interrupt_team_session(board, root_session_id, *, force=False, manual=False):
    """Stop the active Team Orchestrator loop AND interrupt its currently executing host worker(s)."""
    from tatai.web.handlers.worktree import deploy_callback_stop_notice

    now = time.time()
    reason = '这条协同任务已在看板上强制结束' if force else '这条协同任务已在看板上停止'
    if manual:
        pause_associated_watches(board, root_session_id, reason=_WATCH_STOP_REASON, paused_by='user_stop')
    request_id = None
    with board.lock, _active_runs_lock:
        ev = _active_stop_events.get(root_session_id)
        ctx = _active_runs.get(root_session_id)
        info = teams.get_team_session(root_session_id)
        state = (info or {}).get('state') or {}
        context_workers = []
        probing = bool(state.get('active_probe'))
        if ctx is not None:
            with ctx.lock:
                probing = probing or ctx.phase == 'probing'
                context_workers = [ctx.coordinator_worker_sid, *(handle.worker_sid for handle in ctx.subtasks)]
        worker_sids = []
        seen_wsids = set()
        for wsid in [*context_workers, state.get('active_worker_sid'), *[
            slot.get('worker_sid')
            for slot in (state.get('active_roles') or [])
            if isinstance(slot, dict)
        ]]:
            if isinstance(wsid, str) and wsid and wsid not in seen_wsids:
                seen_wsids.add(wsid)
                worker_sids.append(wsid)
        root_task = board.sessions.get(root_session_id)
        if not probing and not worker_sids and isinstance(root_task, dict) and root_task.get('status') == 'running':
            worker_sids.append(root_session_id)
            seen_wsids.add(root_session_id)
        if ev is not None:
            ev.set()
        if ctx is not None:
            ctx.wakeup_event.set()
        checkpoint = state.get('checkpoint')
        if not isinstance(checkpoint, dict):
            checkpoint = {}
        if ev is None or force:
            request_id = checkpoint.get('workflow_turn_id') or state.get('turn_id')
            followup = board.followups.get(root_session_id) or {}
            if followup.get('status') in {'starting', 'running', 'waiting_relay', 'waiting_session', 'needs_approval'}:
                followup.update(
                    status='failed',
                    stopped=True,
                    error=reason,
                    updated_at=now,
                )
            antigravity_stops(board).pop(root_session_id, None)
            claude_stops(board).pop(root_session_id, None)
        updates = {
            'status': 'stopped',
            'last_turn_outcome': 'stopped',
            'last_error': reason,
            'active_role_id': None,
            'active_worker_sid': None,
            'active_roles': [],
            'active_harness': None,
            'active_probe': None,
            'checkpoint': None,
            'inflight_checkpoint': None,
            'post_stop_turn': None,
            'restart_recovery_attempts': [],
        }
        if state.get('active_probe') or checkpoint.get('kind') == 'service_restart':
            updates['phase_label'] = None
        if ev is None or force:
            updates.update(
                turn_read_only=False, turn_id=None, workflow_actor_sid=None,
                phase_label=None, active_role_name=None, active_role_host=None, hold_coordinator_draft=False,
                active_internal_worktree_task=None,
            )
            if (state.get('final_gate_state') or {}).get('status') == 'running':
                updates['final_gate_state'] = None
        teams.update_team_state(root_session_id, record_manual_stop=True, **updates)
        if ev is None or force:
            _settle_team_board_session(
                board, root_session_id, now=now, event='board_stopped', error=reason,
                preserve_business_activity=state.get('active_internal_worktree_task') == 'resolve_conflict',
            )
    if manual:
        _notify_todo_sink(board, 'notify_user_abandoned', root_session_id, reason='user_abandoned')
    if request_id and str(request_id).startswith('workflow_'):
        followup_outbox.sync_from_followup(root_session_id, request_id, status='canceled')
    canceled_agy_remote = False
    for worker_sid in worker_sids:
        canceled_agy_remote = _abort_single_worker(board, worker_sid, force=force) or canceled_agy_remote
    if force or ev is None:
        try:
            persist_observed(board)
        except Exception:
            pass
    board.bump_event_seq()
    if ev is None:
        _dispatch_next_team_followup(board, root_session_id)
    if force:
        result = {'ok': True, 'status': 'stopped', 'notice': '已强制结束当前多 Agent 协同任务，可以发送新消息继续。'}
    elif canceled_agy_remote:
        result = {'ok': True, 'canceled_remote': True, 'notice': '已停止当前多 Agent 协同任务，并向 Antigravity 桌面端发送立即中止指令。'}
    else:
        result = {'ok': True, 'notice': '已停止当前多 Agent 协同任务。'}
    if notice := deploy_callback_stop_notice(board, root_session_id):
        result['notice'] += ' ' + notice
    return result


def _iso_utc_timestamp(value):
    """Normalize numeric ledger timestamps while preserving valid ISO strings."""
    if isinstance(value, str) and not re.fullmatch(r'[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)', value.strip()):
        try:
            datetime.fromisoformat(value.replace('Z', '+00:00'))
        except ValueError:
            return None
        return value
    if not isinstance(value, (int, float, str)) or isinstance(value, bool):
        return None
    try:
        seconds = float(value)
        if seconds >= 1e12:
            seconds /= 1000
        return datetime.fromtimestamp(seconds, timezone.utc).isoformat().replace('+00:00', 'Z')
    except (OverflowError, OSError, ValueError):
        return None


def _timestamp_epoch(value):
    try:
        seconds = parse_timestamp_seconds(_iso_utc_timestamp(value))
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
    control_reply = teams.strip_acceptance_tags(teams.strip_runbook_notes(teams.strip_hallucinated_turn_tail(raw_text)))
    for match in teams._iter_delegation_matches(control_reply):
        attrs = {}
        rest = match[1]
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
    stored_targets = meta.get('delegated_to')
    delegated_to = list(stored_targets) if isinstance(stored_targets, list) else _extract_raw_delegation_mentions(entry.get('text') or '')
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

    # A system event ends the search for a direct human mention in this turn.
    turn_user_idx = -1
    for back in range(idx - 1, -1, -1):
        prev = entries[back]
        p_kind = prev.get('entry_kind')
        p_meta = prev.get('meta') or {}
        if p_kind == 'system_trigger' or (p_kind == 'system' and p_meta.get('kind') == 'mode_divider'):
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
            if n_kind == 'system_trigger' or (
                n_kind == 'user' and teams.sanitize_team_user_message(nxt.get('text') or '') is not None
            ):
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
            role_name = str(meta.get('role_name') or '').strip()
            candidate_roles = (teams.active_roles(cfg) or cfg.get('roles')) if cfg else None
            if not candidate_roles:
                candidate_roles = [{'id': role_id, 'mention': mention or role_id, 'name': role_name}]
            mentioned_role, _ = teams.parse_user_mention(user_clean, candidate_roles)
            if mentioned_role:
                m_keys = {
                    str(mentioned_role.get('id') or '').strip().lower(),
                    str(mentioned_role.get('mention') or '').strip().lower(),
                    str(mentioned_role.get('name') or '').strip().lower(),
                }
                m_keys.discard('')
                self_keys = {k for k in (role_id.lower(), mention.lower(), role_name.lower()) if k}
                if m_keys & self_keys:
                    return False, delegated_to
    return True, delegated_to


def read_single_model_delta(board, root_session_id, *, info=None, entries=None, max_entry_created_at=None):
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
        cutoff = state.get('disabled_at')
        if not cutoff:
            if max_entry_created_at is None:
                if entries is None:
                    entries = teams.list_ledger_entries(root_session_id)
                max_entry_created_at = max((e['created_at'] for e in entries), default=0)
            cutoff = max_entry_created_at
        delta = [m for m in native_messages if _timestamp_epoch(m.get('timestamp')) > cutoff]
    return dict(raw, messages=_sanitize_delta_messages(delta), native_session_id=target)


def _ledger_turn_boundary(entry):
    kind = entry['entry_kind']
    return (kind == 'system_trigger'
            or (kind == 'system' and (entry.get('meta') or {}).get('kind') == 'mode_divider')
            or (kind == 'user' and teams.sanitize_team_user_message(entry['text']) is not None))


def _format_team_ledger(root_session_id, entries, team_cfg, include_question_cards, *, last_boundary=None):
    messages = []
    image_sources = {}
    boundary = next((idx for idx in range(len(entries) - 1, -1, -1)
                     if _ledger_turn_boundary(entries[idx])), None) if last_boundary is not None else None
    for entry_idx, e in enumerate(entries):
        kind = e['entry_kind']
        if entry_idx == boundary:
            last_boundary[:] = (entry_idx, len(messages))
        meta = e.get('meta') or {}
        timestamp = _iso_utc_timestamp(e['created_at'])
        if isinstance(meta.get('single_model_message'), dict):
            imported = meta['single_model_message']
            if imported.get('role') == 'user':
                cleaned_user = teams.sanitize_team_user_message(imported.get('text') or '')
                if cleaned_user is None:
                    continue
                refs = (public_referenced_sessions(imported.get('referenced_sessions'))
                        or extract_referenced_sessions(cleaned_user))
                cleaned_user = strip_prompt_prefixes(cleaned_user)
                if not cleaned_user and not imported.get('images'):
                    continue
                imported = dict(imported, text=cleaned_user)
                imported.pop('referenced_sessions', None)
                if refs:
                    imported['referenced_sessions'] = refs
            if 'timestamp' in imported:
                imported = dict(imported, timestamp=_iso_utc_timestamp(imported['timestamp']))
            messages.append(imported)
            image_sources[len(messages) - 1] = meta.get('native_session_id')
        elif kind == 'user':
            cleaned_user = teams.sanitize_team_user_message(e['text'])
            if cleaned_user is None:
                continue
            msg = {
                'role': 'user',
                'text': cleaned_user,
                'timestamp': timestamp,
            }
            if meta.get('request_id'):
                msg['request_id'] = meta['request_id']
                msg['team_meta'] = {key: meta.get(key) for key in ('source', 'node_key', 'stage_mode')}
            historical_keys = (
                'internal_worktree_task', 'batch_id', 'batch_seq', 'batch_state', 'gate_rework',
                'from_gate_round', 'user_note', 'async_review_fix', 'alert_id',
            )
            if is_worktree_conflict_request(meta):
                historical_keys += ('attempt', 'target_branch', 'conflict_files', 'job_id', 'manual')
            historical_meta = {key: meta[key] for key in historical_keys if key in meta}
            if historical_meta:
                msg.setdefault('team_meta', {}).update(historical_meta)
            img_ids = meta.get('image_ids') or []
            if meta.get('internal_worktree_task') != 'post_deploy_continue':
                msg['text'] = strip_prompt_prefixes(cleaned_user)
            refs = public_referenced_sessions(meta.get('referenced_sessions'))
            if refs:
                msg['referenced_sessions'] = refs
            if not msg['text'] and not img_ids:
                continue
            if img_ids:
                msg['images'] = [
                    (attachment_descriptor(root_session_id, iid, i + 1) if is_video_id(iid)
                     else {'url': f'/api/sessions/{root_session_id}/uploads/{iid}', 'alt': iid})
                    for i, iid in enumerate(img_ids)
                    if isinstance(iid, str) and iid
                ]
            messages.append(msg)
        elif kind == 'system_trigger':
            trigger = meta.get('trigger')
            if isinstance(trigger, dict) and trigger.get('kind'):
                messages.append(turn_triggers.make_system_trigger_message(
                    trigger, timestamp=timestamp, request_id=meta.get('request_id'), text=e['text'],
                ))
        elif kind in {'plan', 'gate'}:
            messages.append({
                'role': 'assistant',
                'phase': 'final_answer',
                'text': e['text'],
                'timestamp': timestamp,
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
                'timestamp': timestamp,
                'team_meta': {
                    **meta,
                    'kind': 'handoff',
                },
            })
        elif kind == 'checkpoint':
            meta = dict(meta)
            for field in ('design_proposal', 'summary', 'feishu_summary'):
                if isinstance(meta.get(field), str):
                    meta[field] = teams.clean_display_reply(meta[field])
            messages.append({
                'role': 'assistant',
                'phase': 'final_answer',
                'text': teams.clean_display_reply(e['text']),
                'timestamp': timestamp,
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
                'timestamp': timestamp,
                'team_meta': {
                    **{key: value for key, value in meta.items()
                       if key not in {'_deploy_callback_cancel_control', '_worktree_merge_control', '_worktree_deploy_control', '_gate_pre_deploy_snapshot'}},
                    'kind': 'role_reply',
                    'role_id': e['role_id'],
                    'is_intermediate': is_intermediate,
                    **({'delegated_to': delegated_to} if delegated_to else {}),
                },
            }
            if isinstance(meta.get('turn_metrics'), dict):
                reply_msg['turn_metrics'] = dict(meta['turn_metrics'])
            messages.append(reply_msg)
        elif kind == 'user_confirmation' and include_question_cards:
            messages.append({
                'role': 'user',
                'text': e['text'],
                'timestamp': timestamp,
                'team_meta': {**meta, 'kind': kind, 'role_id': e['role_id']},
            })
        elif kind == 'system':
            messages.append({
                'role': 'assistant',
                'phase': 'final_answer',
                'text': e['text'],
                'timestamp': timestamp,
                'team_meta': {
                    **meta,
                    'kind': meta.get('kind') or 'system',
                    'role_id': e['role_id'],
                },
            })

    return messages, image_sources


def _team_ledger_content_stamp(stamp):
    # The ledger prefix only depends on entry sequence/count. Team state
    # changes separately while live workers stream into the conversation.
    return stamp.rsplit(':', 1)[0] if stamp.count(':') == 3 else stamp


def _measure_ledger_messages(messages, image_sources, immutable_digest, immutable_bytes, boundary):
    digest, weight = immutable_digest, immutable_bytes
    checkpoint = digest, weight
    for index, msg in enumerate(messages):
        if index == boundary:
            checkpoint = digest, weight
        item = msg, image_sources.get(index)
        encoded = json.dumps(item, sort_keys=True, separators=(',', ':')).encode('ascii')
        digest = hashlib.sha256(digest + encoded).digest()
        # Charge each row independently so the same totals are valid across
        # incremental merges, even when neighboring rows share containers.
        weight += estimate_item_bytes(item, FORMATTED_CACHE_MAX_BYTES)
        if index in image_sources:
            weight += 64 + sys.getsizeof(sys.maxsize)
    if boundary == len(messages):
        checkpoint = digest, weight
    return (*checkpoint, digest.hex(), weight)


def _team_ledger_prefix(root_session_id, config, include_question_cards, prefix_key, previous):
    stamp, _, formatting, async_review_rev, basis = prefix_key
    parts = stamp.split(':')
    last_seq, count = map(int, parts[1:]) if len(parts) == 3 else (0, 0)
    added = None
    if (previous is not None and basis is not None and basis[1] is not None
            and previous['basis'] == basis and previous['formatting'] == formatting
            and previous['async_review_rev'] == async_review_rev
            and last_seq > previous['last_seq'] and count > previous['entry_count']):
        added = teams.list_ledger_entries(root_session_id, after_seq=previous['last_seq'])
        if (len(added) != count - previous['entry_count'] or added[-1]['seq'] != last_seq
                or any(a['seq'] >= b['seq'] for a, b in zip(added, added[1:]))
                or teams.ledger_replay_basis(root_session_id)[1] != basis):
            added = None
    entry_offset = message_offset = immutable_bytes = 0
    immutable_digest = b''
    baseline_at = 0
    max_created_at = None
    if added is None:
        tail_entries = new_entries = teams.list_ledger_entries(root_session_id)
        count = len(tail_entries)
        last_seq = tail_entries[-1]['seq'] if tail_entries else 0
    else:
        tail_entries = previous['tail_entries'] + added
        entry_offset, message_offset = previous['last_user_entry_idx'], previous['last_user_msg_idx']
        immutable_digest = previous['immutable_digest']
        immutable_bytes = previous['immutable_bytes']
        baseline_at = previous['baseline_at']
        max_created_at = previous['max_created_at'] if previous['entry_count'] else None
        new_entries = added
    boundary = [0, 0]
    formatted, image_sources = _format_team_ledger(
        root_session_id, tail_entries, config, include_question_cards, last_boundary=boundary,
    )
    immutable_digest, immutable_bytes, digest, messages_bytes = _measure_ledger_messages(
        formatted, image_sources, immutable_digest, immutable_bytes, boundary[1],
    )
    if message_offset:
        formatted = previous['messages'][:message_offset] + formatted
        image_sources = {**{idx: sid for idx, sid in previous['image_sources'].items() if idx < message_offset},
                         **{idx + message_offset: sid for idx, sid in image_sources.items()}}
    baseline_at = max(baseline_at, max(
        (_timestamp_epoch(entry['created_at']) for entry in new_entries if (entry.get('meta') or {}).get('imported_baseline')),
        default=0,
    ))
    if new_entries:
        newest = float(max(entry['created_at'] for entry in new_entries))
        max_created_at = newest if max_created_at is None else max(max_created_at, newest)
    prefix = {
        'snapshots': {}, 'tail_entries': tail_entries[boundary[0]:], 'baseline_at': baseline_at,
        'max_created_at': max_created_at if max_created_at is not None else 0.0,
        'last_seq': last_seq, 'entry_count': count,
        'formatting': formatting, 'async_review_rev': async_review_rev, 'basis': basis,
        'last_user_entry_idx': entry_offset + boundary[0], 'last_user_msg_idx': message_offset + boundary[1],
        'immutable_digest': immutable_digest, 'immutable_bytes': immutable_bytes,
        'prefix_digest': f"{last_seq}:{count}:{digest}", 'messages_bytes': messages_bytes,
    }
    overhead = estimate_item_bytes(
        (('team_ledger', root_session_id, include_question_cards),
         dict(prefix, key=prefix_key, messages=None, image_sources=None, prefix_bytes=0)),
        FORMATTED_CACHE_MAX_BYTES,
    )
    return dict(prefix, messages=formatted, image_sources=image_sources,
                prefix_bytes=256 + overhead + messages_bytes + sys.getsizeof(formatted) + sys.getsizeof(image_sources))


def _team_raw_cache_stamp(board, task):
    stamp = raw_transcript_cache_stamp(board, task)
    if stamp is None and task.get('status') in {'running', 'launching'}:
        # The host snapshot API excludes active tasks. A team needs the same
        # observable source identities, and keys their actual runtime status separately.
        stamp = raw_transcript_cache_stamp(board, dict(task, status='idle'))
    return (task.get('status'), stamp) if stamp is not None else None


def _running_team_workers(state):
    slots = [slot for slot in (state.get('active_roles') or [])
             if isinstance(slot, dict) and slot.get('role_id') and slot['role_id'] != '__final_gate__']
    active_sid = state.get('active_worker_sid')
    workers = {slot['worker_sid'] for slot in slots if slot.get('worker_sid')}
    if active_sid and (state.get('status') == 'running' or (not slots and state.get('active_role_id')
                                                          and state['active_role_id'] != '__final_gate__')):
        workers.add(active_sid)
    return workers


def _refresh_team_durations(result):
    metrics = result.get('current_turn_metrics')
    if not metrics:
        return result
    now = time.time()

    def refreshed(fields):
        started = fields.get('started_at')
        if isinstance(started, (int, float)) and started > 0:
            return dict(fields, duration_ms=max(0, int(round((now - started) * 1000))))
        return dict(fields)

    updated = refreshed(metrics)
    if 'active_roles' in updated:
        updated['active_roles'] = [refreshed(slot) for slot in updated['active_roles']]
    return dict(result, current_turn_metrics=updated)


def _team_transcript_context(board, root_session_id, ledger_only, include_question_cards, *,
                             allow_migration=False, include_live=False):
    ledger_stamp, basis = teams.ledger_replay_basis(root_session_id)
    info = teams.get_team_session(root_session_id, allow_migration=allow_migration, copy_result=False)
    config = (info or {}).get('config') or {}
    state = (info or {}).get('state') or {}
    enabled = bool(info and state.get('enabled', True) is True)
    target = teams.coordinator_worker_sid(info) or root_session_id
    with board.lock:
        sessions = vars(board).get('sessions', {})
        root_task = dict(sessions.get(root_session_id) or {})
        target_task = root_task if target == root_session_id else dict(sessions.get(target) or {})
        running = not ledger_only and (state.get('status') == 'running' or root_task.get('status') == 'running')
        workers = _running_team_workers(state) if running and enabled else set()
        worker_tasks = {sid: dict(sessions.get(sid) or {}) for sid in sorted(workers)}
    virtual = root_task.get('is_team_root') or state.get('virtual_root')
    project_root = not ledger_only and root_task.get('provider') == 'antigravity' and not virtual
    has_delta = not (ledger_only or enabled or (target == root_session_id and virtual))
    prefix_key = (
        _team_ledger_content_stamp(ledger_stamp), include_question_cards, config,
        int(state.get('async_review_rev') or 0), basis,
    )
    projection_stamp = _team_raw_cache_stamp(board, root_task) if project_root else None
    delta_stamp = _team_raw_cache_stamp(board, target_task) if has_delta else None
    worker_stamps = tuple((sid, _team_raw_cache_stamp(board, task)) for sid, task in worker_tasks.items())
    worker_sid = state.get('active_worker_sid')
    pending_question = (running and enabled and state.get('status') == 'running'
                        and _worker_has_pending_question(board, worker_sid))
    key = None
    if (basis is not None and (not project_root or projection_stamp is not None)
            and (not has_delta or delta_stamp is not None) and all(stamp is not None for _, stamp in worker_stamps)):
        live_key = (
            worker_stamps, state.get('active_worker_baseline'), state.get('hold_coordinator_draft'),
            pending_question, state.get('active_roles'), state.get('active_role_id'),
            state.get('active_harness'), state.get('active_role_is_coordinator'),
            root_task.get('turn_started_at'), root_task.get('prompt_at'),
        ) if running else None
        key = (root_session_id, ledger_stamp, enabled, state.get('status'), worker_sid,
               projection_stamp, target, delta_stamp, state.get('disabled_at'),
               state.get('single_model_baseline_count'), ledger_only, prefix_key, root_task.get('status'), live_key)
    context = info, root_task, enabled, project_root, target, prefix_key
    if include_live:
        context += running, workers, pending_question
    return (*context, key)


def _cached_team_variant(prefix, ledger_only, key, root_session_id, enabled, target, workers):
    if prefix is None or key is None:
        return None
    snapshot = prefix.get('snapshots', {}).get(ledger_only)
    if snapshot is None or snapshot['key'] != key:
        return None
    if (not (ledger_only or enabled) and target != root_session_id and followup_outbox.has_unlanded(target)
            or any(followup_outbox.has_unlanded(sid) for sid in workers)):
        return None
    return snapshot


def cached_team_transcript(board, root_session_id, *, ledger_only=False, include_question_cards=False):
    _, _, enabled, _, target, _, running, workers, _, key = _team_transcript_context(
        board, root_session_id, ledger_only, include_question_cards, include_live=True,
    )
    prefix = get_formatted_transcript(board, ('team_ledger', root_session_id, include_question_cards))
    snapshot = _cached_team_variant(prefix, ledger_only, key, root_session_id, enabled, target, workers)
    return dict(snapshot, result=_refresh_team_durations(snapshot['result'])) if snapshot and running else snapshot


def _reconcile_team_transcript(board, root_session_id, messages, enabled):
    from tatai.core.transcripts import outbox_reconcile_messages
    if followup_outbox.has_unlanded(root_session_id):
        landed = outbox_reconcile_messages(board, root_session_id, messages)
        if enabled:
            # Identical text from an earlier turn does not land a queued follow-up.
            landed = [{key: m[key] for key in ('role', 'kind', 'request_id') if key in m}
                      for m in landed if m.get('request_id')]
        followup_outbox.reconcile(root_session_id, landed)


def read_team_transcript(board, root_session_id, *, native_images=None, ledger_only=False,
                         include_question_cards=False, project_triggers=True, copy_result=True):
    """Build the unified timeline. Borrowed results must be treated as read-only."""
    with _session_transcript_lock(board, root_session_id, team=True):
        result = _read_team_transcript(
            board, root_session_id, native_images, ledger_only, include_question_cards, copy_result=copy_result,
        )
    return with_system_trigger_messages(board, root_session_id, result) if project_triggers else result


def _copy_team_transcript(value):
    """Copy the mutable containers of a JSON timeline, sharing immutable leaves."""
    if isinstance(value, dict):
        return {key: _copy_team_transcript(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_copy_team_transcript(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_copy_team_transcript(item) for item in value)
    return value


def _read_team_transcript(board, root_session_id, native_images, ledger_only, include_question_cards, *,
                          copy_result=True):
    info, root_task, enabled, project_root, target, prefix_key, running, workers, pending_question, key = _team_transcript_context(
        board, root_session_id, ledger_only, include_question_cards,
        allow_migration=not ledger_only, include_live=True,
    )
    st = (info or {}).get('state') or {}
    team_cfg = (info or {}).get('config') or {}
    prefix_id = ('team_ledger', root_session_id, include_question_cards)
    prefix = get_formatted_transcript(board, prefix_id)
    cached = _cached_team_variant(prefix, ledger_only, key, root_session_id, enabled, target, workers)
    if cached is not None:
        if native_images is not None:
            native_images.update(cached['native_images'])
        if not ledger_only:
            _reconcile_team_transcript(board, root_session_id, cached['result']['messages'], enabled)
        result = _refresh_team_durations(cached['result']) if running else cached['result']
        return _copy_team_transcript(result) if copy_result else result

    prefix_changed = prefix is None or prefix['key'] != prefix_key
    if prefix_changed:
        prefix = _team_ledger_prefix(root_session_id, team_cfg, include_question_cards, prefix_key, prefix)
    messages = list(prefix['messages'])
    image_sources = {id(messages[index]): sid for index, sid in prefix['image_sources'].items()}
    extra_tail = []

    # External system messages bypass orchestration. Project these turns from
    # the native log into the same timeline, after the imported baseline.
    if project_root:
        known_requests = {m['request_id'] for m in messages if m.get('request_id')}
        projected = []
        external_turn = False
        native_root = read_raw_host_transcript(board, root_session_id).get('messages') or []
        disabled_baseline = st.get('single_model_baseline_count') if not enabled and target == root_session_id else None
        for index, msg in enumerate(native_root):
            if isinstance(disabled_baseline, int) and index >= disabled_baseline:
                break
            if msg.get('kind') == 'compaction':
                projected.append(msg)
                continue
            if msg.get('scheduled_turn'):
                external_turn = False
                if _timestamp_epoch(msg.get('timestamp')) >= prefix['baseline_at']:
                    projected.append(msg)
                continue
            if turn_triggers.is_turn_boundary_message(msg):
                external_turn = bool(
                    msg.get('workflow_trigger') and msg.get('request_id') not in known_requests
                    and _timestamp_epoch(msg.get('timestamp')) >= prefix['baseline_at']
                )
                if external_turn and msg.get('request_id'):
                    known_requests.add(msg['request_id'])
            if external_turn:
                projected.append(msg)
        if projected:
            projected = [_copy_team_transcript(msg) for msg in projected]
            image_sources.update((id(msg), root_session_id) for msg in projected)
            messages.extend(projected)
            extra_tail.extend(projected)
            messages.sort(key=lambda msg: _timestamp_epoch(msg.get('timestamp')))

    # Append live streaming process/tool steps from the currently active worker (including upgraded root workers!).
    active_worker_sid = st.get('active_worker_sid')
    active_role_id = st.get('active_role_id')
    active_worker_baseline = int(st.get('active_worker_baseline') or 0)
    active_harness = st.get('active_harness')
    active_worker_metrics = None
    active_wtr_cache = {}
    live_question_count = 0
    if not ledger_only and enabled and st.get('status') == 'running' and active_worker_sid:
        roles = ((info or {}).get('config') or {}).get('roles') or []
        role = next((r for r in roles if r['id'] == active_role_id), None)
        try:
            live_slot = {}
            if role:
                active_slots = st.get('active_roles') or []
                live_slot = next((slot for slot in active_slots
                                  if active_worker_sid and slot.get('worker_sid') == active_worker_sid), None)
                if live_slot is None:
                    live_slot = next((slot for slot in active_slots if slot.get('role_id') == role['id']), {})
            wtr = read_raw_host_transcript(board, active_worker_sid)
            active_wtr_cache[active_worker_sid] = wtr
            if isinstance(wtr.get('current_turn_metrics'), dict):
                active_worker_metrics = dict(wtr['current_turn_metrics'])
            wmsgs = wtr.get('messages') or []
            if active_worker_baseline > 0:
                scoped = wmsgs[active_worker_baseline:] if len(wmsgs) > active_worker_baseline else []
            else:
                scoped = wmsgs
            last_user_idx = -1
            for idx in range(len(scoped) - 1, -1, -1):
                if turn_triggers.is_turn_boundary_message(scoped[idx]):
                    last_user_idx = idx
                    break
            live_tail = scoped[last_user_idx + 1:] if last_user_idx >= 0 else scoped
            assistant_msgs = [msg for msg in live_tail if msg.get('role') == 'assistant']
            last_assistant = assistant_msgs[-1] if assistant_msgs else None
            pending_question = last_assistant is not None and pending_question
            split_explanations = _split_question_explanation_indices(assistant_msgs, pending_question=pending_question)
            for index, lm in enumerate(assistant_msgs):
                raw_live_text = lm.get('text') or ''
                live_has_delegate = bool(_extract_raw_delegation_mentions(raw_live_text))
                split_explanation = index in split_explanations
                asks_question = split_explanation or _message_asks_question(lm) or (
                    lm is last_assistant and not live_has_delegate and pending_question
                )
                copied = _copy_team_transcript(lm)
                if split_explanation:
                    copied['phase'] = 'commentary'
                elif st.get('hold_coordinator_draft') and (lm is last_assistant or lm.get('phase') == 'final_answer'):
                    if asks_question:
                        if copied.get('phase') == 'final_answer':
                            copied['phase'] = 'commentary'
                    else:
                        if not lm.get('tool_steps'):
                            continue
                        copied.update(text='', phase='commentary', images=[])
                if copied.get('text'):
                    copied['text'] = teams.clean_display_reply(_CANCEL_TASK_RE.sub('', copied['text']))
                if asks_question and (copied.get('text') or copied.get('images')):
                    copied['asks_question'] = True
                    live_question_count += 1
                if role:
                    live_mode = str((team_cfg or {}).get('mode') or 'dynamic').strip().lower()
                    live_is_coordinator = st.get('active_role_is_coordinator')
                    if live_is_coordinator is None:
                        live_is_coordinator = role['id'] == teams.coordinator_role_id(team_cfg or {})
                    live_is_subrole = live_mode != 'pipeline' and not live_is_coordinator
                    copied['team_meta'] = {
                        'kind': 'role_live',
                        'role_id': role['id'],
                        'role_name': role['name'],
                        'mention': role['mention'],
                        'color': role['color'],
                        'host': live_slot.get('host', role['host']),
                        'harness': live_slot.get('harness', role['harness']),
                        'actual_harness': active_harness or role['harness'],
                        'model': live_slot.get('model', role['model']),
                        **_role_routing_metadata(role),
                        **{key: live_slot[key] for key in ('role_level', 'effective_level', 'action_mode', 'phase_label',
                                                          'research_route_applied', 'failover')
                           if key in live_slot},
                        **({'harness_notice': READONLY_CODEX_FAILOVER_NOTICE} if live_slot.get('failover') else {}),
                        'is_intermediate': bool(live_is_subrole or live_has_delegate),
                    }
                messages.append(copied)
                extra_tail.append(copied)
                image_sources[id(copied)] = active_worker_sid
        except Exception:
            pass

    delta = {} if ledger_only or enabled else read_single_model_delta(
        board, root_session_id, info=info, max_entry_created_at=prefix['max_created_at'],
    )
    for msg in delta.get('messages') or []:
        msg = _copy_team_transcript(msg)
        messages.append(msg)
        extra_tail.append(msg)
        image_sources[id(msg)] = delta['native_session_id']
    # Keep image requests scoped to the visible session, including after the
    # native tail is persisted in the ledger on re-entry.
    resolved_images = {}
    image_copy_bytes = 0
    for index, message in enumerate(messages):
        if not message.get('images'):
            continue
        images = None
        for image_index, image in enumerate(message['images']):
            url = image.get('url', '')
            match = re.fullmatch(r'/api/sessions/([0-9a-f-]{36})/images/(\d+)/(\d+)', url)
            if match and match[1] == image_sources.get(id(message)):
                resolved_images[index, image_index] = (match[1], int(match[2]), int(match[3]))
                image = dict(image, url=f'/api/sessions/{root_session_id}/images/{index}/{image_index}')
                if images is None:
                    images = list(message['images'])
                images[image_index] = image
                image_copy_bytes += sys.getsizeof(image) + sys.getsizeof(image['url'])
        if images is not None:
            mapped = dict(message, images=images)
            image_copy_bytes += sys.getsizeof(images) + sys.getsizeof(mapped)
            messages[index] = mapped
    if native_images is not None:
        native_images.update(resolved_images)
    if not ledger_only:
        _reconcile_team_transcript(board, root_session_id, messages, enabled)
    # The live tail can change without moving the ledger cursor or the message count.
    # Keep the digest within JavaScript's safe integer range for browser round trips.
    revision_input = (
        prefix['prefix_digest'], [(msg, image_sources.get(id(msg))) for msg in extra_tail], len(messages),
        live_question_count, int(delta.get('revision') or 0),
        enabled, st.get('status'), root_task.get('status'),
    )
    revision_bytes = json.dumps(revision_input, sort_keys=True, separators=(',', ':')).encode('ascii')
    revision = int(hashlib.sha1(revision_bytes).hexdigest()[:13], 16) or 1
    res = {'messages': messages, 'revision': revision}
    if not enabled:
        if delta.get('current_turn_metrics'):
            res['current_turn_metrics'] = _copy_team_transcript(delta['current_turn_metrics'])
    elif not ledger_only and (st.get('status') == 'running' or root_task.get('status') == 'running'):
        now_ts = time.time()
        cur_m = dict(active_worker_metrics or {})
        started_at = root_task.get('turn_started_at') or root_task.get('prompt_at') or cur_m.get('started_at')
        if isinstance(started_at, (int, float)) and started_at > 0:
            cur_m['started_at'] = float(started_at)
            cur_m['duration_ms'] = max(0, int(round((now_ts - float(started_at)) * 1000)))
        active_roles_metrics = []
        raw_slots = [s for s in (st.get('active_roles') or []) if isinstance(s, dict) and s.get('role_id') and s.get('role_id') != '__final_gate__']
        if not raw_slots and st.get('active_role_id') and st.get('active_role_id') != '__final_gate__':
            raw_slots = [{
                'role_id': st.get('active_role_id'),
                'worker_sid': active_worker_sid,
                'started_at': started_at,
            }]
        for slot in raw_slots:
            slot_wsid = slot.get('worker_sid')
            slot_started = slot.get('started_at')
            if not (isinstance(slot_started, (int, float)) and slot_started > 0):
                slot_started = started_at if isinstance(started_at, (int, float)) and started_at > 0 else 0.0
            slot_dur_ms = max(0, int(round((now_ts - float(slot_started)) * 1000))) if slot_started else 0
            slot_tokens = 0
            if slot_wsid:
                slot_wtr = active_wtr_cache.get(slot_wsid)
                if slot_wtr is None:
                    try:
                        slot_wtr = read_raw_host_transcript(board, slot_wsid)
                    except Exception:
                        slot_wtr = {}
                    active_wtr_cache[slot_wsid] = slot_wtr
                slot_tm = slot_wtr.get('current_turn_metrics') if isinstance(slot_wtr, dict) else None
                if isinstance(slot_tm, dict):
                    raw_tok = slot_tm.get('total_tokens')
                    if isinstance(raw_tok, (int, float)) and raw_tok > 0:
                        slot_tokens = int(raw_tok)
            active_roles_metrics.append({
                'key': slot.get('slot_id') or slot.get('role_id') or '',
                'role_id': slot.get('role_id') or '',
                'slot_id': slot.get('slot_id') or '',
                'started_at': float(slot_started) if slot_started else 0.0,
                'duration_ms': slot_dur_ms,
                'tokens': slot_tokens,
            })
        if active_roles_metrics:
            cur_m['active_roles'] = active_roles_metrics
        cur_m['active'] = True
        if cur_m:
            res['current_turn_metrics'] = cur_m
    updated_prefix = None
    total_weight = prefix['prefix_bytes']
    if key is not None:
        wire_stamp = key[1] if ledger_only else content_stamp(board, root_task, include_outbox=False)
        if key == _team_transcript_context(board, root_session_id, ledger_only, include_question_cards)[-1]:
            snapshot = {
                'key': key, 'stamp': key, 'revision': revision, 'message_count': len(messages),
                'result': res, 'native_images': resolved_images, 'content_stamp': wire_stamp,
            }
            overhead = estimate_item_bytes(
                (dict(snapshot, result=dict(res, messages=None), extra_bytes=0), extra_tail),
                FORMATTED_CACHE_MAX_BYTES,
            )
            # The timeline shares the prefix's message objects. Only its
            # pointer array, projected rows and remapped image containers are new.
            extra_bytes = sys.getsizeof(messages) + image_copy_bytes + overhead + 256
            snapshots = {**prefix.get('snapshots', {}), ledger_only: dict(snapshot, extra_bytes=extra_bytes)}
            total = total_weight + sum(item['extra_bytes'] for item in snapshots.values())
            if total <= FORMATTED_CACHE_MAX_BYTES:
                updated_prefix, total_weight = dict(prefix, snapshots=snapshots), total
    if updated_prefix is None and prefix_changed:
        stamp_now, basis_now = teams.ledger_replay_basis(root_session_id)
        if (basis_now is not None and (prefix_key[0], prefix_key[4]) == (
                _team_ledger_content_stamp(stamp_now), basis_now)):
            updated_prefix = dict(prefix)
    if updated_prefix is not None:
        put_formatted_transcript(board, prefix_id, prefix_key, updated_prefix, weight=total_weight)
    return _copy_team_transcript(res) if copy_result else res
