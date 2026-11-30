"""Cross-host Multi-Agent Orchestrator Engine & Live Timeline Splicer.

Coordinates multiple desktop/CLI host workers (`codex`, `claude`, `antigravity`)
under one unified Team Session (`root_session_id`), maintaining persistent per-role
worker sessions, cursor-based delta context sync, sequential pipelines with
`PASS`/`REVISE` review bounce-backs and human confirmation checkpoints, dynamic
`<tower-delegate>` fan-out/handoffs, and direct `@role` user routing.
"""
import os
from pathlib import Path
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
from tatai.core import archive_bridge, teams
from tatai.core.approvals.policy import TURBO as TIER_TURBO
from tatai.core.ids import SESSION_ID_RE, UUID_TEXT
from tatai.core.observed import persist_observed
from tatai.core.permissions import board_approvals, board_permissions
from tatai.core.prompts import image_prompt, with_reply_language
from tatai.core.transcripts import read_raw_host_transcript
from tatai.hosts.antigravity import acp as agy_acp
from tatai.hosts.antigravity.app import (
    _bind_antigravity_app_launch,
    direct_bridge_available,
    dispatch_antigravity_sidecar_followup,
    run_direct_agentapi_job,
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

WORKER_STEP_TIMEOUT = 7200.0  # 2h hard ceiling for actively progressing coding/testing steps
WORKER_IDLE_TIMEOUT = 1800.0  # 30m inactivity/stall timeout when zero activity heartbeats arrive
CONVERGENCE_ROLE_CYCLE_LIMIT = 4  # Pause and ask user if the same sub-role is re-dispatched > 4 times in one turn


class _HarnessUnavailablePause(Exception):
    """Raised when a role explicitly requires desktop native harness (`app`) that is currently offline (Plan A)."""

    def __init__(self, *, role, host, reason, can_fallback_cli=True):
        super().__init__(reason)
        self.role = role
        self.host = host
        self.reason = reason
        self.can_fallback_cli = bool(can_fallback_cli)


def is_team_run_active(session_id):
    """True while `session_id` has an active multi-agent orchestration thread running."""
    if not session_id:
        return False
    with _active_runs_lock:
        return session_id in _active_stop_events


def reconcile_interrupted_team_sessions(board):
    """On service startup, mark any previously `running` team sessions with no active thread as failed."""
    reconciled = 0
    err_msg = 'Tower 服务重启导致上一轮多模型协同中断，请点击「重试」继续。'
    for root_sid in teams.list_team_session_ids():
        if is_team_run_active(root_sid):
            continue
        info = teams.get_team_session(root_sid)
        st = (info or {}).get('state') or {}
        if st.get('status') != 'running':
            continue
        teams.update_team_state(
            root_sid,
            status='failed',
            active_role_id=None,
            active_worker_sid=None,
            active_harness=None,
            last_error=err_msg,
        )
        with board.lock:
            task = board.sessions.get(root_sid)
            if task and task.get('status') == 'running':
                task.update(
                    status='completed',
                    status_pending=False,
                    last_error=err_msg,
                    updated_at=time.time(),
                )
        reconciled += 1
    if reconciled:
        try:
            persist_observed(board)
        except Exception:
            pass
    return reconciled


def _snapshot_workspace_files(cwd):
    """Capture a fast `{relpath: (status_code, mtime_ns, size)}` map of modified/untracked files."""
    if not cwd or not os.path.isdir(cwd):
        return {}
    if not os.path.exists(os.path.join(cwd, '.git')):
        return {}
    try:
        proc = subprocess.run(
            ['git', '-C', cwd, 'status', '--porcelain', '-uall'],
            capture_output=True,
            text=True,
            timeout=2.5,
            check=False,
        )
        if proc.returncode != 0:
            return {}
    except (OSError, subprocess.SubprocessError):
        return {}
    snap = {}
    for line in (proc.stdout or '').splitlines():
        if len(line) < 4:
            continue
        code = line[:2]
        rel = line[3:].strip().strip('"')
        if ' -> ' in rel:
            rel = rel.split(' -> ', 1)[1].strip().strip('"')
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


def _extract_latest_assistant_reply(board, worker_sid, baseline_msg_count, *, flush_wait=1.8):
    """Extract the latest assistant reply text from `worker_sid` added at or after `baseline_msg_count`.

    Reads the raw host transcript (avoiding recursion when `worker_sid == root_sid`), waits briefly
    for host disk flush if needed, and never recycles pre-turn baseline messages as the new reply.
    """
    deadline = time.monotonic() + max(0.0, float(flush_wait))
    while True:
        try:
            tr = read_raw_host_transcript(board, worker_sid)
            msgs = tr.get('messages') or []
        except Exception:
            msgs = []
        if baseline_msg_count < len(msgs):
            new_msgs = msgs[baseline_msg_count:]
            finals = [
                (m.get('text') or '').strip()
                for m in new_msgs
                if m.get('role') == 'assistant' and m.get('phase', 'final_answer') == 'final_answer' and (m.get('text') or '').strip()
            ]
            if finals:
                return finals[-1]
            any_asst = [
                (m.get('text') or '').strip()
                for m in new_msgs
                if m.get('role') == 'assistant' and (m.get('text') or '').strip()
            ]
            if any_asst:
                return any_asst[-1]
        with board.lock:
            fstate = board.followups.get(worker_sid) or {}
            bridge = fstate.get('bridge')
        for attr in ('latest_agent_text', 'latest_text'):
            val = getattr(bridge, attr, None)
            if isinstance(val, str) and val.strip():
                return val.strip()
        if time.monotonic() >= deadline:
            return ''
        time.sleep(0.25)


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
):
    read_only = role.get('permission_mode') == 'read_only'
    model, effort = _normalize_codex_model_effort(board, role.get('model') or None, role.get('effort') or None)
    effective_harness = harness_override or role.get('harness') or 'auto'
    want_app = effective_harness == 'app'
    app_ready = False
    if want_app and not read_only:
        try:
            h = relay_health()
            app_ready = h.get('status') == 'ready' and h.get('app_connected') is True
        except Exception:
            app_ready = False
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
            teams.bind_worker_session(root_sid, role['id'], worker_sid, 'codex', worker_sid)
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
                'status': 'running',
                'error': None,
                'updated_at': now,
                'submitted_at': now,
                'client_request_id': req_id,
                'original_prompt': clean_prompt,
                'bridge': bridge,
            }
        teams.bind_worker_session(root_sid, role['id'], worker_sid, 'codex', worker_sid)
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
                wtask.update(status='running', worker_status='running', status_pending=False, updated_at=now, last_activity_at=now)
            board.followups[worker_sid] = {
                'provider': 'codex',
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
):
    if cwd and not claude_launch.is_trusted(cwd):
        raise RuntimeError(f'Claude 尚未信任目录 {cwd}，请在新建任务或 Claude 中先信任该目录')
    read_only = role.get('permission_mode') == 'read_only'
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
        teams.bind_worker_session(root_sid, role['id'], worker_sid, 'claude', native)
        perms = board_permissions(board)
        approvals = board_approvals(board)
        tier = perms.effective_tier_for('claude_cli')
        use_stdio = (tier != TIER_TURBO) or perms.configured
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
):
    read_only = role.get('permission_mode') == 'read_only'
    model = role.get('model') or None
    effort = role.get('effort') or None
    try:
        cli_turn_runner.validate_model_effort('antigravity', model, effort)
    except ValueError:
        model, effort = None, None
    effective_harness = harness_override or role.get('harness') or 'auto'
    use_app = (effective_harness == 'app') or (effective_harness == 'auto' and get_antigravity_transport_mode() == 'app')
    sidecar = antigravity_sidecar(board)
    direct = direct_bridge_available()
    app_ready = direct or sidecar.is_connected()
    if use_app and not app_ready:
        # Absorb brief sidecar reconnect blips before pausing.
        for _ in range(10):
            time.sleep(0.4)
            direct = direct_bridge_available()
            if direct or sidecar.is_connected():
                app_ready = True
                break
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
            teams.bind_worker_session(root_sid, role['id'], bound_sid, 'antigravity', native_id)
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
                    'status': 'running',
                    'error': None,
                    'updated_at': now,
                    'submitted_at': now,
                    'original_prompt': clean_prompt,
                    'bridge': active_runner,
                }
            teams.bind_worker_session(root_sid, role['id'], sid, 'antigravity', native_id)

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
            runner = agy_acp.AcpTurnRunner(
                root_session_id=None, cwd=cwd, prompt=prompt_with_imgs, tier=acp_tier,
                model=model, effort=effort, read_only=read_only, extra_dirs=extra_dirs,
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
        if wtask:
            wtask['worker_status'] = 'running'
        wtask_copy = dict(wtask or {})
    native = wtask_copy.get('native_session_id') or (existing_worker or {}).get('native_session_id') or worker_sid
    if use_app and wtask_copy.get('endpoint') != 'antigravity_cli':
        envelope = antigravity_queue.delivery_text(prompt_with_imgs, request_id=req_id)
        spec = {
            'provider': 'antigravity',
            'transport': 'app_sidecar',
            'request_id': req_id,
            'prompt': envelope,
            'raw_prompt': prompt_with_imgs,
            'clean_prompt': clean_prompt,
            'model': model,
            'effort': effort,
            'stage': None,
            'image_paths': image_paths or [],
        }
        dispatch_antigravity_sidecar_followup(board, worker_sid, spec)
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
    )
    return worker_sid, baseline_count, 'cli'


def _await_worker_completion(board, worker_sid, stop_event, *, is_root_worker=False):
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
        if active_elapsed > WORKER_STEP_TIMEOUT:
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
            return
        time.sleep(0.35)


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
    root_req_id=None,
    stop_event=None,
    worker_executor=None,
):
    """Run one role turn, sync delta context, capture reply + changed files, and commit to ledger."""
    if stop_event is not None and stop_event.is_set():
        raise InterruptedError('协同任务已停止')
    info = teams.get_team_session(root_sid)
    existing_worker = (info['workers'] if info else {}).get(role['id'])
    if existing_worker and (existing_worker.get('provider') or '').strip().lower() != (role.get('host') or '').strip().lower():
        # Role host was switched (e.g. antigravity -> codex); start a fresh worker on the new host
        # with full ledger delta instead of trying to resume an incompatible foreign session ID.
        existing_worker = None
    cursor_seq = (existing_worker or {}).get('cursor_seq', 0)

    coord_key = team_cfg.get('coordinator_role')
    is_coordinator = (team_cfg.get('mode') != 'pipeline') and bool(
        coord_key and (role.get('id') == coord_key or role.get('mention') == coord_key)
    )
    existing_worker_sid = (existing_worker or {}).get('worker_session_id')
    is_root_worker = bool(existing_worker_sid and existing_worker_sid == root_sid)
    planned_harness = harness_override or role.get('harness') or 'auto'
    archive_mode = teams.resolve_role_archive_mode(
        team_cfg,
        role,
        is_coordinator=is_coordinator,
        is_root_worker=is_root_worker,
    )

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
        harness=planned_harness,
        is_coordinator=is_coordinator,
        is_root_worker=is_root_worker,
    )

    with board.lock:
        root_task = board.sessions.get(root_sid) or {}
        cwd = root_task.get('cwd') or ''
        root_provider = root_task.get('provider') or 'team'

    before_files = _snapshot_workspace_files(cwd)
    step_started_at = time.time()

    first_line = next((ln.strip() for ln in (instruction_text or '').splitlines() if ln.strip()), '')
    brief_text = (f"{phase_label}：{first_line}" if phase_label and first_line else (phase_label or first_line))[:96]
    teams.update_team_state(
        root_sid,
        status='running',
        active_role_id=role['id'],
        active_harness=planned_harness,
        active_task_brief=brief_text,
        stage_index=step_index,
        total_stages=total_steps,
        checkpoint=None,
        last_error=None,
    )
    board.bump_event_seq()

    actual_harness = planned_harness
    if callable(worker_executor):
        raw_reply, worker_sid = worker_executor(role, full_prompt, instruction_text)
        if worker_sid:
            teams.bind_worker_session(root_sid, role['id'], worker_sid, role['host'], worker_sid)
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
                harness_override=harness_override,
            )
        elif host == 'claude':
            worker_sid, baseline_count, actual_harness = _launch_or_resume_claude_worker(
                board, root_sid, role, cwd, full_prompt, instruction_text, image_paths, existing_worker,
                harness_override=harness_override,
            )
        elif host == 'antigravity':
            worker_sid, baseline_count, actual_harness = _launch_or_resume_antigravity_worker(
                board, root_sid, role, cwd, full_prompt, instruction_text, image_paths, existing_worker,
                harness_override=harness_override,
            )
        else:
            raise RuntimeError(f'不支持的角色宿主：{host}')

        teams.update_team_state(
            root_sid,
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
        _await_worker_completion(board, worker_sid, stop_event, is_root_worker=(worker_sid == root_sid))
        raw_reply = _extract_latest_assistant_reply(board, worker_sid, baseline_count)
        if worker_sid == root_sid:
            now_reset = time.time()
            with board.lock:
                rt = board.sessions.get(root_sid)
                if rt:
                    rt.pop('worker_status', None)
                    rt.update(status='running', updated_at=now_reset, last_activity_at=now_reset)
                board.followups[root_sid] = {
                    'provider': root_provider,
                    'status': 'running',
                    'error': None,
                    'approval': None,
                    'updated_at': now_reset,
                    'submitted_at': step_started_at,
                    'client_request_id': root_req_id,
                    'original_prompt': instruction_text,
                }

    if not (raw_reply or '').strip():
        raise RuntimeError(
            f"角色「{role['name']}」（@{role['mention']}）执行结束但未返回任何有效内容，协同流程已终止，请重试或检查该宿主日志。"
        )

    after_files = _snapshot_workspace_files(cwd)
    changed_files = _diff_workspace_snapshots(before_files, after_files)
    verdict, verdict_reason = teams.parse_verdict(raw_reply) if expect_verdict else (None, '')
    delegations = teams.parse_delegations(raw_reply, teams.active_roles(team_cfg)) if allow_delegation else []
    step_duration_ms = max(0, int(round((time.time() - step_started_at) * 1000)))
    step_turn_metrics = {'duration_ms': step_duration_ms}
    if worker_sid:
        with board.lock:
            wtask = dict(board.sessions.get(worker_sid) or {})
        w_usage = wtask.get('last_turn_usage')
        w_tok = wtask.get('last_turn_tokens')
        if isinstance(w_usage, dict) and isinstance(w_usage.get('total_tokens'), int):
            step_turn_metrics['tokens'] = w_usage['total_tokens']
            step_turn_metrics['input_tokens'] = int(w_usage.get('input_tokens') or 0)
            step_turn_metrics['cache_read_tokens'] = int(w_usage.get('cache_read_tokens') or 0)
            step_turn_metrics['cache_write_tokens'] = int(w_usage.get('cache_write_tokens') or 0)
            step_turn_metrics['output_tokens'] = int(w_usage.get('output_tokens') or 0)
            if int(w_usage.get('reasoning_tokens') or 0) > 0:
                step_turn_metrics['reasoning_tokens'] = int(w_usage['reasoning_tokens'])
        elif isinstance(w_tok, int) and w_tok >= 0:
            step_turn_metrics['tokens'] = w_tok

    reply_meta = {
        'role_name': role['name'],
        'mention': role['mention'],
        'color': role['color'],
        'host': role['host'],
        'harness': role['harness'],
        'actual_harness': actual_harness,
        'model': role['model'],
        'effort': role['effort'],
        'phase_label': phase_label or '',
        'changed_files': changed_files,
        'verdict': verdict,
        'step_index': step_index,
        'total_steps': total_steps,
        'turn_metrics': step_turn_metrics,
    }
    seq = teams.append_ledger_entry(
        root_sid,
        'role_reply',
        raw_reply,
        role_id=role['id'],
        meta=reply_meta,
    )
    teams.advance_worker_cursor(root_sid, role['id'], seq)
    board.bump_event_seq()
    return {
        'raw_reply': raw_reply,
        'clean_reply': teams.clean_display_reply(raw_reply),
        'changed_files': changed_files,
        'verdict': verdict,
        'verdict_reason': verdict_reason,
        'delegations': delegations,
        'seq': seq,
        'actual_harness': actual_harness,
    }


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
    user_goal='',
    role_mandates=None,
    role_harness_overrides=None,
    revisions_used=0,
):
    """Record a Plan A `harness_unavailable` checkpoint and transition team state to `paused_checkpoint`."""
    checkpoint = {
        'checkpoint_id': uuid.uuid4().hex[:12],
        'kind': 'harness_unavailable',
        'next_stage_index': next_stage_index,
        'blocked_role_id': pause.role['id'],
        'blocked_role_name': pause.role['name'],
        'blocked_role_mention': pause.role['mention'],
        'blocked_host': pause.host,
        'reason': pause.reason,
        'can_fallback_cli': bool(pause.can_fallback_cli),
        'pending_instruction': pending_instruction,
        'pending_stage_plan': pending_stage_plan or [],
        'dynamic_resume_role_id': dynamic_resume_role_id,
        'dynamic_coordinator_role_id': dynamic_coordinator_role_id,
        'dynamic_remaining_delegations': list(dynamic_remaining_delegations or []),
        'dynamic_feedback_blocks': list(dynamic_feedback_blocks or []),
        'dynamic_hops': int(dynamic_hops or 0),
        'dynamic_handoff_logged': bool(dynamic_handoff_logged),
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
        status='paused_checkpoint',
        active_role_id=None,
        active_worker_sid=None,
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
                    'to_role': prev_role['name'],
                    'to_mention': prev_role['mention'],
                    'to_host': prev_role['host'],
                    'verdict': 'REVISE',
                    'revision_round': revisions_used,
                    'changed_files': res['changed_files'],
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
                    status='paused_checkpoint',
                    active_role_id=None,
                    active_worker_sid=None,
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
                    'to_role': next_role['name'],
                    'to_mention': next_role['mention'],
                    'to_host': next_role['host'],
                    'verdict': res['verdict'],
                    'changed_files': res['changed_files'],
                },
            )
            board.bump_event_seq()
            current_instruction = next_instruction
        idx += 1
    return 'completed'


def _run_dynamic_flow(
    board,
    root_sid,
    team_cfg,
    start_role,
    instruction_text,
    *,
    user_goal='',
    role_mandates=None,
    harness_override=None,
    resume_frame=None,
    root_req_id=None,
    image_paths=None,
    stop_event=None,
    worker_executor=None,
):
    max_hops = team_cfg.get('max_hops', 12)
    frame = dict(resume_frame) if isinstance(resume_frame, dict) else None
    hops = int((frame or {}).get('hops') or 0)
    current_role = start_role
    current_prompt = instruction_text
    first_step = frame is None
    step_harness_override = harness_override
    pending_coordinator_summary = False
    role_call_counts = {}

    while hops <= max_hops or pending_coordinator_summary:
        if frame is not None and frame.get('blocked_role') is not None:
            # Resuming mid-delegation batch: run the previously blocked sub-worker and any
            # remaining sibling delegations, then hand all collected feedback back to current_role.
            delegations = [(frame['blocked_role'], frame.get('blocked_brief') or current_prompt)]
            for rem_role, rem_brief in (frame.get('remaining_delegations') or []):
                delegations.append((rem_role, rem_brief))
            feedback_blocks = list(frame.get('feedback_blocks') or [])
            resumed_first_handoff_logged = bool(frame.get('handoff_logged'))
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
            delegations = res['delegations']
            if not delegations or not can_del:
                return 'completed'
            feedback_blocks = []
            resumed_first_handoff_logged = False
            resumed_first_override = None
            res_changed_files = res['changed_files']

        last_executed_role = None
        for idx_d, (target_role, brief) in enumerate(delegations):
            if hops >= max_hops:
                break
            skip_handoff_log = (idx_d == 0 and resumed_first_handoff_logged)
            prior_calls = role_call_counts.get(target_role['id'], 0)
            if not skip_handoff_log and prior_calls >= CONVERGENCE_ROLE_CYCLE_LIMIT:
                remaining_ser = [
                    {'role_id': r['id'], 'brief': b}
                    for r, b in delegations[idx_d + 1:]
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
                    status='paused_checkpoint',
                    active_role_id=None,
                    active_worker_sid=None,
                    active_harness=None,
                    active_task_brief=None,
                    checkpoint=checkpoint,
                )
                with board.lock:
                    rt = board.sessions.get(root_sid)
                    if rt:
                        rt.update(status='completed', status_pending=False, updated_at=time.time(), last_activity_at=time.time())
                board.bump_event_seq()
                return 'paused'
            if not skip_handoff_log:
                hops += 1
                teams.update_team_state(root_sid, hop_count=hops)
                teams.append_ledger_entry(
                    root_sid,
                    'handoff',
                    brief[:280],
                    role_id=current_role['id'],
                    meta={
                        'from_role': current_role['name'],
                        'from_mention': current_role['mention'],
                        'from_host': current_role['host'],
                        'to_role': target_role['name'],
                        'to_mention': target_role['mention'],
                        'to_host': target_role['host'],
                        'changed_files': res_changed_files,
                    },
                )
                board.bump_event_seq()
            sub_override = resumed_first_override if idx_d == 0 else None
            try:
                sub_res = _execute_role_step(
                    board,
                    root_sid,
                    team_cfg,
                    target_role,
                    brief,
                    allow_delegation=False,
                    expect_verdict=bool(target_role.get('review_gate')),
                    step_index=hops + 1,
                    total_steps=None,
                    user_goal=user_goal,
                    role_mandates=role_mandates,
                    harness_override=sub_override,
                    root_req_id=root_req_id,
                    stop_event=stop_event,
                    worker_executor=worker_executor,
                )
            except _HarnessUnavailablePause as pause:
                remaining_ser = [
                    {'role_id': r['id'], 'brief': b}
                    for r, b in delegations[idx_d + 1:]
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
                    pending_instruction=brief,
                    user_goal=user_goal,
                    role_mandates=role_mandates,
                )
            last_executed_role = target_role
            role_call_counts[target_role['id']] = prior_calls + 1
            files_info = f"\n变更文件：{', '.join(sub_res['changed_files'])}" if sub_res['changed_files'] else ''
            verdict_info = f"\n评审结论：{sub_res['verdict']}" if sub_res['verdict'] else ''
            feedback_blocks.append(
                f"[@{target_role['mention']} {target_role['name']} 执行反馈]{verdict_info}{files_info}\n{sub_res['clean_reply'][:3000]}"
            )

        if not feedback_blocks:
            return 'completed'
        return_from = last_executed_role or delegations[-1][0]
        # Returning results to the coordinator does not consume a delegation hop.
        teams.append_ledger_entry(
            root_sid,
            'handoff',
            f"子任务执行完毕，回传结果至主控 @{current_role['mention']} 汇总推进",
            role_id=return_from['id'],
            meta={
                'from_role': return_from['name'],
                'from_mention': return_from['mention'],
                'from_host': return_from['host'],
                'to_role': current_role['name'],
                'to_mention': current_role['mention'],
                'to_host': current_role['host'],
            },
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
    harness_override=None,
    record_user_entry=True,
    worker_executor=None,
):
    """Start an asynchronous Multi-Agent orchestration turn on `root_session_id`."""
    info = teams.get_team_session(root_session_id)
    if not info:
        raise RuntimeError('该会话未启用多 Agent 协同编队')
    team_cfg = info['config']
    roles = team_cfg.get('roles') or []
    if not roles:
        raise RuntimeError('当前编队没有可用角色')

    with _active_runs_lock:
        existing_ev = _active_stop_events.get(root_session_id)
        if existing_ev is not None:
            raise RuntimeError('当前协同编队正在执行中，请等待本轮完成或先点击停止')
        stop_event = threading.Event()
        _active_stop_events[root_session_id] = stop_event

    req_id = request_id or f"team_req_{uuid.uuid4().hex[:16]}"
    now = time.time()
    clean_text = (prompt or '').strip()

    if record_user_entry and (clean_text or image_ids):
        user_meta = {}
        if image_ids:
            user_meta['image_ids'] = list(image_ids)
        if quote:
            user_meta['quote'] = quote
        teams.append_ledger_entry(root_session_id, 'user', clean_text or '（查看图片）', meta=user_meta)

    state_updates = {'status': 'running', 'last_error': None}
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
        board.followups[root_session_id] = {
            'provider': task.get('provider', 'team') if task else 'team',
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
            clean_text,
            image_ids=image_ids or [],
            quote=quote,
            state='delivered',
            baseline_count=0,
            baseline_matches=0,
            now=now,
        )
    board.bump_event_seq()

    def _orchestrate():
        outcome = 'completed'
        err_msg = None
        try:
            prior_entries = teams.list_ledger_entries(root_session_id)
            turn_start_seq = prior_entries[-1]['seq'] if prior_entries else 0
            fresh_info = teams.get_team_session(root_session_id) or info
            cfg = fresh_info['config']
            cur_roles = teams.active_roles(cfg) or roles
            st = fresh_info['state'] or {}
            mentioned_role, stripped_prompt = teams.parse_user_mention(clean_text, cur_roles)

            if mentioned_role is not None and not resume_checkpoint:
                outcome = _run_dynamic_flow(
                    board,
                    root_session_id,
                    cfg,
                    mentioned_role,
                    stripped_prompt,
                    user_goal=stripped_prompt,
                    harness_override=harness_override,
                    root_req_id=req_id,
                    image_paths=image_paths,
                    stop_event=stop_event,
                    worker_executor=worker_executor,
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
                            for item in (cp.get('dynamic_remaining_delegations') or []):
                                if isinstance(item, dict) and item.get('role_id') in role_by_id:
                                    rem_dels.append((role_by_id[item['role_id']], str(item.get('brief') or '')))
                            resume_frame = {
                                'blocked_role': dyn_role,
                                'blocked_brief': resume_prompt,
                                'remaining_delegations': rem_dels,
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
                user_goal = parsed.get('user_goal') or clean_text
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
            with _active_runs_lock:
                if _active_stop_events.get(root_session_id) is stop_event:
                    _active_stop_events.pop(root_session_id, None)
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
                        last_activity_at=done_at,
                        last_event='team_turn_done',
                        app_unread=(outcome in {'completed', 'paused_checkpoint'}),
                        last_error=err_msg if outcome == 'failed' else None,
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
            if outcome != 'paused_checkpoint':
                teams.update_team_state(
                    root_session_id,
                    status='idle' if outcome == 'completed' else outcome,
                    active_role_id=None,
                    active_worker_sid=None,
                    active_worker_baseline=0,
                    active_harness=None,
                    active_task_brief=None,
                    last_error=err_msg if outcome == 'failed' else None,
                )
            board.bump_event_seq()
            notify = getattr(board, '_feishu_service', None)
            if notify is not None:
                try:
                    from tatai.core.board import _notify_feishu
                    _notify_feishu(board)
                except Exception:
                    pass

    threading.Thread(target=_orchestrate, daemon=True, name=f'team-orch-{root_session_id[:8]}').start()
    return req_id


def interrupt_team_session(board, root_session_id):
    """Stop the active Team Orchestrator loop AND interrupt its currently executing host worker."""
    with _active_runs_lock:
        ev = _active_stop_events.get(root_session_id)
        if ev is not None:
            ev.set()
    info = teams.get_team_session(root_session_id)
    worker_sid = (info['state'] if info else {}).get('active_worker_sid')
    if worker_sid:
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
    teams.update_team_state(root_session_id, status='stopped', active_role_id=None, active_worker_sid=None, active_harness=None)
    board.bump_event_seq()
    return {'ok': True, 'notice': '已停止当前多 Agent 协同任务'}


def read_team_transcript(board, root_session_id):
    """Build the unified timeline from `team_ledger` + live streaming steps of any active worker."""
    info = teams.get_team_session(root_session_id)
    entries = teams.list_ledger_entries(root_session_id)
    messages = []
    for e in entries:
        kind = e['entry_kind']
        meta = e.get('meta') or {}
        if kind == 'user':
            msg = {
                'role': 'user',
                'text': e['text'],
                'timestamp': e['created_at'],
            }
            img_ids = meta.get('image_ids') or []
            if img_ids:
                msg['images'] = [
                    {'url': f'/api/sessions/{root_session_id}/uploads/{iid}', 'alt': iid}
                    for iid in img_ids
                    if isinstance(iid, str) and iid
                ]
            messages.append(msg)
        elif kind == 'plan':
            messages.append({
                'role': 'assistant',
                'phase': 'final_answer',
                'text': e['text'],
                'timestamp': e['created_at'],
                'team_meta': {
                    **meta,
                    'kind': 'plan',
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
            reply_msg = {
                'role': 'assistant',
                'phase': 'final_answer',
                'text': teams.clean_display_reply(e['text']),
                'timestamp': e['created_at'],
                'team_meta': {
                    **meta,
                    'kind': 'role_reply',
                    'role_id': e['role_id'],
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
                    'kind': 'system',
                    'role_id': e['role_id'],
                },
            })

    # Append live streaming process/tool steps from the currently active worker (including upgraded root workers!).
    st = (info or {}).get('state') or {}
    active_worker_sid = st.get('active_worker_sid')
    active_role_id = st.get('active_role_id')
    active_worker_baseline = int(st.get('active_worker_baseline') or 0)
    active_harness = st.get('active_harness')
    active_worker_metrics = None
    if st.get('status') == 'running' and active_worker_sid:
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
            for lm in live_tail:
                if lm.get('role') != 'assistant':
                    continue
                copied = dict(lm)
                if copied.get('text'):
                    copied['text'] = teams.clean_display_reply(copied['text'])
                if role:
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
                    }
                messages.append(copied)
        except Exception:
            pass

    followup_outbox.reconcile(root_session_id, messages)
    revision = len(entries) * 100 + len(messages)
    res = {'messages': messages, 'revision': revision}
    with board.lock:
        root_task = dict(board.sessions.get(root_session_id) or {})
    if st.get('status') == 'running' or root_task.get('status') == 'running':
        started_at = root_task.get('turn_started_at') or root_task.get('prompt_at')
        cur_m = dict(active_worker_metrics or {})
        if isinstance(started_at, (int, float)) and started_at > 0:
            cur_m['started_at'] = float(started_at)
            cur_m['duration_ms'] = max(0, int(round((time.time() - float(started_at)) * 1000)))
        cur_m['active'] = True
        if cur_m:
            res['current_turn_metrics'] = cur_m
    return res
