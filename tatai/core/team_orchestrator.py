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
from app_controls import interrupt_app_turn
from app_native_bridge import AppNativeBridge, relay_health
from app_server_bridge import AppServerBridge, query_app_server
import claude_launch
import cli_turn_runner
import followup_outbox
import session_hosts

from tatai import identity, paths
from tatai.core import teams
from tatai.core.approvals.policy import TURBO as TIER_TURBO
from tatai.core.ids import SESSION_ID_RE, UUID_TEXT
from tatai.core.observed import persist_observed
from tatai.core.permissions import board_approvals, board_permissions
from tatai.core.prompts import image_prompt, with_reply_language
from tatai.core.transcripts import read_transcript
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

WORKER_STEP_TIMEOUT = 1800.0  # 30 min max active compute per step (paused during user approval/question waits)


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


def _extract_latest_assistant_reply(board, worker_sid, baseline_msg_count):
    """Extract the latest assistant reply text from `worker_sid` added at or after `baseline_msg_count`."""
    try:
        tr = read_transcript(board, worker_sid)
        msgs = tr.get('messages') or []
    except Exception:
        msgs = []
    new_msgs = msgs[baseline_msg_count:] if baseline_msg_count < len(msgs) else msgs[-4:]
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
    return ''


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


def _launch_or_resume_codex_worker(board, root_sid, role, cwd, full_prompt, clean_prompt, image_paths, existing_worker):
    read_only = role.get('permission_mode') == 'read_only'
    model, effort = _normalize_codex_model_effort(board, role.get('model') or None, role.get('effort') or None)
    want_app = role.get('harness') == 'app'
    app_ready = False
    if want_app and not read_only:
        try:
            h = relay_health()
            app_ready = h.get('status') == 'ready' and h.get('app_connected') is True
        except Exception:
            app_ready = False

    req_id = f"team_{uuid.uuid4().hex[:16]}"
    prompt_with_imgs = with_reply_language(image_prompt(full_prompt, image_paths or []))
    worker_sid = (existing_worker or {}).get('worker_session_id')

    if not worker_sid:
        project_id = codex_project_for(cwd)
        start_params = {'projectId': project_id, 'cwd': cwd}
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
            return worker_sid, baseline_count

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
        return worker_sid, 0

    baseline_count = len(read_transcript(board, worker_sid).get('messages') or [])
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
                wtask.update(status='running', status_pending=False, updated_at=now, last_activity_at=now)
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
        return worker_sid, baseline_count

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
    return worker_sid, baseline_count


def _launch_or_resume_claude_worker(board, root_sid, role, cwd, full_prompt, clean_prompt, image_paths, existing_worker):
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
        return worker_sid, 0

    baseline_count = len(read_transcript(board, worker_sid).get('messages') or [])
    with board.lock:
        wtask = dict(board.sessions.get(worker_sid) or {})
    native = wtask.get('native_session_id') or (existing_worker or {}).get('native_session_id') or worker_sid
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
        task=wtask,
    )
    return worker_sid, baseline_count


def _launch_or_resume_antigravity_worker(board, root_sid, role, cwd, full_prompt, clean_prompt, image_paths, existing_worker):
    read_only = role.get('permission_mode') == 'read_only'
    model = role.get('model') or None
    effort = role.get('effort') or None
    try:
        cli_turn_runner.validate_model_effort('antigravity', model, effort)
    except ValueError:
        model, effort = None, None
    harness = role.get('harness') or 'auto'
    use_app = (harness == 'app') or (harness == 'auto' and get_antigravity_transport_mode() == 'app')
    sidecar = antigravity_sidecar(board)
    direct = direct_bridge_available()
    if use_app and not direct and not sidecar.is_connected() and harness == 'auto':
        use_app = False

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
                raise RuntimeError(
                    'Antigravity 桌面桥接未连接，请启用「' + identity.ANTIGRAVITY_SIDECAR_TITLE + '」或将该角色通道切为 CLI'
                )
            if not result.get('ok'):
                err = (result.get('stderr') or result.get('stdout') or 'agentapi error').strip()[:240]
                raise RuntimeError('Antigravity 创建子会话失败：' + err)
            with board.lock:
                bound_sid = (antigravity_launches(board).get(launch_id) or {}).get('session_id')
            conv_id = result.get('conversation_id')
            if not bound_sid and isinstance(conv_id, str) and UUID_TEXT.fullmatch(conv_id.lower()):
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
                native_id = (board.sessions.get(bound_sid) or {}).get('native_session_id') or conv_id
            teams.bind_worker_session(root_sid, role['id'], bound_sid, 'antigravity', native_id)
            return bound_sid, 0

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
        return bound_holder['sid'], 0

    baseline_count = len(read_transcript(board, worker_sid).get('messages') or [])
    with board.lock:
        wtask = dict(board.sessions.get(worker_sid) or {})
    native = wtask.get('native_session_id') or (existing_worker or {}).get('native_session_id') or worker_sid
    if use_app and wtask.get('endpoint') != 'antigravity_cli':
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
        now = time.time()
        with board.lock:
            board.followups[worker_sid] = {
                'provider': 'antigravity',
                'transport': 'app_sidecar',
                'status': 'starting',
                'error': None,
                'updated_at': now,
                'submitted_at': now,
                'client_request_id': req_id,
                'original_prompt': clean_prompt,
            }
        dispatch_antigravity_sidecar_followup(board, worker_sid, spec)
        return worker_sid, baseline_count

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
        task=wtask,
    )
    return worker_sid, baseline_count


def _await_worker_completion(board, worker_sid, stop_event):
    """Wait for `worker_sid` to settle into `completed` or `failed`, respecting stop_event."""
    active_elapsed = 0.0
    last_tick = time.monotonic()
    # Give fresh launches up to 1.5s to flip status to running
    time.sleep(0.35)
    while True:
        if stop_event.is_set():
            raise InterruptedError('协同任务已停止')
        now_m = time.monotonic()
        dt = now_m - last_tick
        last_tick = now_m
        if not _worker_waiting_on_human(board, worker_sid):
            active_elapsed += dt
        if active_elapsed > WORKER_STEP_TIMEOUT:
            raise RuntimeError('当前角色执行超时')
        with board.lock:
            wtask = board.sessions.get(worker_sid) or {}
            fstate = board.followups.get(worker_sid) or {}
            t_status = wtask.get('status')
            f_status = fstate.get('status')
            f_err = fstate.get('error')
            f_stopped = fstate.get('stopped')
        if f_status == 'failed':
            if f_stopped or stop_event.is_set():
                raise InterruptedError('协同任务已停止')
            raise RuntimeError(f_err or '子角色执行失败')
        if f_status == 'canceled':
            raise InterruptedError('协同任务已取消')
        still_busy = (
            t_status == 'running'
            or f_status in {'starting', 'running', 'needs_approval', 'waiting_relay', 'waiting_session'}
        )
        if not still_busy:
            return
        time.sleep(0.35)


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
    stop_event=None,
    worker_executor=None,
):
    """Run one role turn, sync delta context, capture reply + changed files, and commit to ledger."""
    if stop_event is not None and stop_event.is_set():
        raise InterruptedError('协同任务已停止')
    info = teams.get_team_session(root_sid)
    existing_worker = (info['workers'] if info else {}).get(role['id'])
    cursor_seq = (existing_worker or {}).get('cursor_seq', 0)

    full_prompt, _ = teams.build_worker_prompt_with_delta(
        root_sid,
        team_cfg,
        role,
        instruction_text,
        cursor_seq=cursor_seq,
        allow_delegation=allow_delegation,
        expect_verdict=expect_verdict,
    )

    with board.lock:
        root_task = board.sessions.get(root_sid) or {}
        cwd = root_task.get('cwd') or ''

    before_files = _snapshot_workspace_files(cwd)
    step_started_at = time.time()

    teams.update_team_state(
        root_sid,
        status='running',
        active_role_id=role['id'],
        stage_index=step_index,
        total_stages=total_steps,
        checkpoint=None,
        last_error=None,
    )
    board.bump_event_seq()

    if callable(worker_executor):
        raw_reply, worker_sid = worker_executor(role, full_prompt, instruction_text)
        if worker_sid:
            teams.bind_worker_session(root_sid, role['id'], worker_sid, role['host'], worker_sid)
    else:
        host = role['host']
        if host == 'codex':
            worker_sid, baseline_count = _launch_or_resume_codex_worker(
                board, root_sid, role, cwd, full_prompt, instruction_text, image_paths, existing_worker
            )
        elif host == 'claude':
            worker_sid, baseline_count = _launch_or_resume_claude_worker(
                board, root_sid, role, cwd, full_prompt, instruction_text, image_paths, existing_worker
            )
        elif host == 'antigravity':
            worker_sid, baseline_count = _launch_or_resume_antigravity_worker(
                board, root_sid, role, cwd, full_prompt, instruction_text, image_paths, existing_worker
            )
        else:
            raise RuntimeError(f'不支持的角色宿主：{host}')

        teams.update_team_state(root_sid, active_worker_sid=worker_sid)
        board.bump_event_seq()
        _await_worker_completion(board, worker_sid, stop_event)
        raw_reply = _extract_latest_assistant_reply(board, worker_sid, baseline_count)

    after_files = _snapshot_workspace_files(cwd)
    changed_files = _diff_workspace_snapshots(before_files, after_files)
    verdict, verdict_reason = teams.parse_verdict(raw_reply) if expect_verdict else (None, '')
    delegations = teams.parse_delegations(raw_reply, team_cfg.get('roles') or []) if allow_delegation else []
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
        'model': role['model'],
        'effort': role['effort'],
        'changed_files': changed_files,
        'verdict': verdict,
        'step_index': step_index,
        'total_steps': total_steps,
        'turn_metrics': step_turn_metrics,
    }
    seq = teams.append_ledger_entry(
        root_sid,
        'role_reply',
        raw_reply or '（已完成执行，详见工作区变更）',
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
    }


def _run_pipeline_flow(board, root_sid, team_cfg, user_instruction, *, start_idx=0, image_paths=None, stop_event=None, worker_executor=None):
    roles = team_cfg.get('roles') or []
    max_revisions = team_cfg.get('max_revisions', 2)
    revisions_used = 0
    idx = max(0, min(start_idx, len(roles) - 1))
    current_instruction = user_instruction
    first_step = True

    while idx < len(roles):
        role = roles[idx]
        is_gate = bool(role.get('review_gate')) and idx > 0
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
            total_steps=len(roles),
            stop_event=stop_event,
            worker_executor=worker_executor,
        )
        first_step = False

        if is_gate and res['verdict'] == 'REVISE' and revisions_used < max_revisions:
            revisions_used += 1
            prev_role = roles[idx - 1]
            reason_summary = (res['verdict_reason'] or res['clean_reply'])[:1500]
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
                    'changed_files': res['changed_files'],
                },
            )
            board.bump_event_seq()
            current_instruction = (
                f"@{role['mention']}（{role['name']}）审查后要求返修（第 {revisions_used}/{max_revisions} 次），"
                f"请针对以下问题逐项修复并重新自检：\n\n{reason_summary}"
            )
            idx = idx - 1
            continue

        if idx + 1 < len(roles):
            next_role = roles[idx + 1]
            if role.get('pause_after'):
                checkpoint = {
                    'completed_stage_index': idx,
                    'next_stage_index': idx + 1,
                    'completed_role_name': role['name'],
                    'next_role_name': next_role['name'],
                    'next_role_mention': next_role['mention'],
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
                    checkpoint=checkpoint,
                )
                return 'paused_checkpoint'

            teams.append_ledger_entry(
                root_sid,
                'handoff',
                f"已完成本阶段，交接给 @{next_role['mention']}（{next_role['name']}）继续执行",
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
            current_instruction = (
                f"前序阶段 @{role['mention']}（{role['name']}）已完成，请基于共享上下文与当前工作区状态执行你的职责任务。"
            )
        idx += 1
    return 'completed'


def _run_dynamic_flow(board, root_sid, team_cfg, start_role, instruction_text, *, image_paths=None, stop_event=None, worker_executor=None):
    max_hops = team_cfg.get('max_hops', 6)
    hops = 0
    current_role = start_role
    current_prompt = instruction_text
    first_step = True

    while hops <= max_hops:
        can_del = bool(current_role.get('can_delegate')) and hops < max_hops and len(team_cfg.get('roles') or []) > 1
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
            stop_event=stop_event,
            worker_executor=worker_executor,
        )
        first_step = False
        delegations = res['delegations']
        if not delegations or not can_del:
            return 'completed'

        feedback_blocks = []
        for target_role, brief in delegations:
            if hops >= max_hops:
                break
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
                    'changed_files': res['changed_files'],
                },
            )
            board.bump_event_seq()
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
                stop_event=stop_event,
                worker_executor=worker_executor,
            )
            files_info = f"\n变更文件：{', '.join(sub_res['changed_files'])}" if sub_res['changed_files'] else ''
            verdict_info = f"\n评审结论：{sub_res['verdict']}" if sub_res['verdict'] else ''
            feedback_blocks.append(
                f"[@{target_role['mention']} {target_role['name']} 执行反馈]{verdict_info}{files_info}\n{sub_res['clean_reply'][:3000]}"
            )

        hops += 1
        teams.update_team_state(root_sid, hop_count=hops)
        teams.append_ledger_entry(
            root_sid,
            'handoff',
            f"子任务执行完毕，回传结果至主控 @{current_role['mention']} 汇总推进",
            role_id=delegations[-1][0]['id'],
            meta={
                'from_role': delegations[-1][0]['name'],
                'from_mention': delegations[-1][0]['mention'],
                'from_host': delegations[-1][0]['host'],
                'to_role': current_role['name'],
                'to_mention': current_role['mention'],
                'to_host': current_role['host'],
            },
        )
        current_prompt = (
            "你委派的专职角色已完成执行，结果如下：\n\n"
            + "\n\n---\n\n".join(feedback_blocks)
            + "\n\n请检查上述结果：若还需要继续修改或委派其他角色请按协议继续；若全部任务已达成，请直接输出给用户的最终总结。"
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

    if clean_text or image_ids:
        user_meta = {}
        if image_ids:
            user_meta['image_ids'] = list(image_ids)
        if quote:
            user_meta['quote'] = quote
        teams.append_ledger_entry(root_session_id, 'user', clean_text or '（查看图片）', meta=user_meta)

    teams.update_team_state(root_session_id, status='running', last_error=None)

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
    if clean_text or image_ids:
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
            fresh_info = teams.get_team_session(root_session_id) or info
            cfg = fresh_info['config']
            cur_roles = cfg.get('roles') or roles
            st = fresh_info['state'] or {}
            mentioned_role, stripped_prompt = teams.parse_user_mention(clean_text, cur_roles)

            if mentioned_role is not None:
                outcome = _run_dynamic_flow(
                    board,
                    root_session_id,
                    cfg,
                    mentioned_role,
                    stripped_prompt,
                    image_paths=image_paths,
                    stop_event=stop_event,
                    worker_executor=worker_executor,
                )
            elif resume_checkpoint and isinstance(st.get('checkpoint'), dict):
                next_idx = int(st['checkpoint'].get('next_stage_index', 0))
                extra = f"\n\n用户补充确认说明：{clean_text}" if clean_text else ''
                outcome = _run_pipeline_flow(
                    board,
                    root_session_id,
                    cfg,
                    '用户已确认上一阶段产物，请继续执行本阶段职责任务。' + extra,
                    start_idx=next_idx,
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
                    image_paths=image_paths,
                    stop_event=stop_event,
                    worker_executor=worker_executor,
                )
        except InterruptedError as exc:
            outcome = 'stopped'
            err_msg = str(exc) or '已停止'
        except Exception as exc:
            outcome = 'failed'
            err_msg = str(exc)[:400]
        finally:
            with _active_runs_lock:
                _active_stop_events.pop(root_session_id, None)
            done_at = time.time()
            if outcome != 'paused_checkpoint':
                teams.update_team_state(
                    root_session_id,
                    status='idle' if outcome == 'completed' else outcome,
                    active_role_id=None,
                    active_worker_sid=None,
                    last_error=err_msg if outcome == 'failed' else None,
                )
            with board.lock:
                task = board.sessions.get(root_session_id)
                if task:
                    started = task.pop('turn_started_at', None)
                    task.pop('current_turn_tokens', None)
                    task.pop('current_turn_usage', None)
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
            followup_outbox.sync_from_followup(
                root_session_id,
                req_id,
                status='failed' if outcome == 'failed' else ('canceled' if outcome == 'stopped' else 'completed'),
                error=err_msg,
            )
            persist_observed(board)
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
    teams.update_team_state(root_session_id, status='stopped', active_role_id=None, active_worker_sid=None)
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
                msg['images'] = [f'/api/sessions/{root_session_id}/uploads/{iid}' for iid in img_ids]
            messages.append(msg)
        elif kind == 'handoff':
            messages.append({
                'role': 'assistant',
                'phase': 'final_answer',
                'text': e['text'],
                'timestamp': e['created_at'],
                'team_meta': {
                    'kind': 'handoff',
                    **meta,
                },
            })
        elif kind == 'checkpoint':
            messages.append({
                'role': 'assistant',
                'phase': 'final_answer',
                'text': e['text'],
                'timestamp': e['created_at'],
                'team_meta': {
                    'kind': 'checkpoint',
                    **meta,
                },
            })
        elif kind == 'role_reply':
            reply_msg = {
                'role': 'assistant',
                'phase': 'final_answer',
                'text': teams.clean_display_reply(e['text']),
                'timestamp': e['created_at'],
                'team_meta': {
                    'kind': 'role_reply',
                    'role_id': e['role_id'],
                    **meta,
                },
            }
            if isinstance(meta.get('turn_metrics'), dict):
                reply_msg['turn_metrics'] = dict(meta['turn_metrics'])
            messages.append(reply_msg)

    # Append live streaming process/tool steps from the currently active worker!
    st = (info or {}).get('state') or {}
    active_worker_sid = st.get('active_worker_sid')
    active_role_id = st.get('active_role_id')
    active_worker_metrics = None
    if st.get('status') == 'running' and active_worker_sid and active_worker_sid != root_session_id:
        roles = ((info or {}).get('config') or {}).get('roles') or []
        role = next((r for r in roles if r['id'] == active_role_id), None)
        try:
            wtr = read_transcript(board, active_worker_sid)
            if isinstance(wtr.get('current_turn_metrics'), dict):
                active_worker_metrics = dict(wtr['current_turn_metrics'])
            wmsgs = wtr.get('messages') or []
            last_user_idx = -1
            for idx in range(len(wmsgs) - 1, -1, -1):
                if wmsgs[idx].get('role') == 'user':
                    last_user_idx = idx
                    break
            live_tail = wmsgs[last_user_idx + 1:] if last_user_idx >= 0 else wmsgs[-3:]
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
