"""Dispatching board follow-ups across hosts: the CLI or App Server turn for a queued or typed
follow-up, the queue that waits for a session to go idle, mapping child continuations back to their
root session, terminal resume commands and the confirmation hand-off."""
from pathlib import Path
import time
import uuid

import antigravity_followups as antigravity_queue
import cli_continuations
import cli_turn_runner
from confirmation_gate import approve_board_request, cancel_board_request, finish_board_restatement
import followup_outbox
import session_hosts

from tatai import paths
from tatai.core.followup_state import _is_cli_runner, pending_cli_followups, persist_queued_cli_followups, pop_next_cli_followup
from tatai.core.prompts import editable_prompt
from tatai.hosts.antigravity.app import dispatch_antigravity_sidecar_followup, expire_stale_sidecar_jobs
from tatai.hosts.antigravity.state import effective_antigravity_transport
from tatai.hosts.antigravity.turns import launch_antigravity_followup
from tatai.hosts.claude.turns import launch_claude_followup
from tatai.hosts.codex.turns import launch_codex_followup
from tatai.hosts.codex.watch import retry_waiting_followups
from tatai.hosts.origins import resolve_session_origin
from tatai.hosts import registry as host_registry


def mark_awaiting_confirmation(session_id, restatement=''):
    """Transition a pending board confirmation request from restating to awaiting."""
    return finish_board_restatement(session_id, summary=restatement if isinstance(restatement, str) else '')


def _bump_board_events(board):
    bump = getattr(board, 'bump_event_seq', None)
    if callable(bump):
        bump()


def resolve_session_confirmation(
    board,
    session_id,
    decision,
    *,
    launch_cli_followup=None,
    dispatch_sidecar=None,
):
    """Resolve a pending requirement-restatement confirmation gate (`confirm` or `cancel`).

    Returns ``(status_code, payload_dict)`` for reuse by both HTTP handlers and Feishu callbacks.
    """
    cli_launcher = launch_cli_followup or launch_cli_followup_spec
    sidecar_dispatcher = dispatch_sidecar or dispatch_antigravity_sidecar_followup
    if decision not in {'confirm', 'cancel'}:
        return 400, {'error': '无效的确认操作'}
    with board.lock:
        task = board.sessions.get(session_id)
        state = board.followups.get(session_id)
        ready = bool(
            task
            and task.get('status') == 'completed'
            and state
            and state.get('status') == 'completed'
            and state.get('confirmation_pending')
        )
    if not ready:
        return 409, {'error': '当前没有等待确认的需求'}
    if decision == 'cancel':
        cancel_board_request(session_id)
        canceled_req_id = None
        with board.lock:
            state = board.followups.get(session_id)
            if state:
                state['confirmation_pending'] = False
                state['status'] = 'canceled'
                canceled_req_id = state.get('client_request_id')
        if canceled_req_id:
            followup_outbox.sync_from_followup(session_id, canceled_req_id, status='canceled')
        _bump_board_events(board)
        return 200, {'ok': True, 'decision': 'cancel'}

    original = approve_board_request(session_id)
    if not original:
        return 409, {'error': '需求确认状态已变化'}
    request_prompt = original
    execution_request_id = 'confirm_' + uuid.uuid4().hex
    owner_provider = session_hosts.owner(session_id)['provider']
    if owner_provider == 'trae':
        with board.lock:
            task = board.sessions.get(session_id)
            state = board.followups.get(session_id)
            if not task or task.get('status') != 'completed' or not state or not state.get('confirmation_pending'):
                cancel_board_request(session_id)
                return 409, {'error': '任务状态已变化，请稍后重试'}
            from trae_native_bridge import TraeNativeBridge
            bridge = TraeNativeBridge(
                session_id,
                request_prompt,
                board.update_followup,
                board.rollout_paths.get(session_id),
                paths.DATA_DIR / 'companion.log',
                request_id=execution_request_id,
            )
            state.update(
                client_request_id=execution_request_id,
                not_sent=False,
                status='starting',
                error=None,
                approval=None,
                confirmation_pending=False,
                confirmation_stage='executing',
                bridge=bridge,
                submitted_at=time.time(),
                updated_at=time.time(),
            )
            board.record_followup_request(session_id, execution_request_id)
        bridge.start()
        _bump_board_events(board)
        return 202, {'ok': True, 'decision': 'confirm'}

    with board.lock:
        task = board.sessions.get(session_id)
        state = board.followups.get(session_id)
        if not task or task.get('status') != 'completed' or not state or not state.get('confirmation_pending'):
            cancel_board_request(session_id)
            return 409, {'error': '任务状态已变化，请稍后重试'}
        task_snap = dict(task)
        agy_hint = getattr(board, 'antigravity_transcripts', {}).get(session_id) if owner_provider == 'antigravity' else None
        saved_model = state.get('model')
        saved_effort = state.get('effort')
        saved_transport = state.get('transport')
        saved_images = [Path(p) for p in (state.get('image_paths') or []) if isinstance(p, str)]
        state.update(
            client_request_id=execution_request_id,
            not_sent=False,
            status='starting',
            error=None,
            approval=None,
            confirmation_pending=False,
            confirmation_stage='executing',
            submitted_at=time.time(),
            updated_at=time.time(),
        )
        board.record_followup_request(session_id, execution_request_id)
    try:
        if owner_provider == 'antigravity':
            agy_eff = effective_antigravity_transport(task_snap, transcript_hint=agy_hint)
            agy_origin = resolve_session_origin(task_snap, transcript_path=agy_hint)
            can_sidecar = agy_origin['endpoint'] == 'antigravity_app' and agy_origin.get('sub_origin') != 'ide'
            confirm_use_sidecar = can_sidecar and (saved_transport == 'app_sidecar' or agy_eff == 'app')
        else:
            confirm_use_sidecar = False
        if confirm_use_sidecar:
            envelope = antigravity_queue.delivery_text(request_prompt, execution_request_id)
            sidecar_dispatcher(board, session_id, {
                'provider': 'antigravity',
                'transport': 'app_sidecar',
                'request_id': execution_request_id,
                'prompt': envelope,
                'raw_prompt': request_prompt,
                'clean_prompt': editable_prompt(request_prompt),
                'model': None,
                'effort': None,
                'stage': 'executing',
                'image_paths': saved_images,
            })
        else:
            cli_launcher(board, session_id, {
                'provider': owner_provider,
                'request_id': execution_request_id,
                'prompt': request_prompt,
                'clean_prompt': editable_prompt(request_prompt),
                'model': saved_model,
                'effort': saved_effort,
                'stage': 'executing',
                'image_paths': saved_images,
            })
    except Exception as exc:
        cancel_board_request(session_id)
        board.update_followup(session_id, status='failed', error=str(exc)[:300])
        return 503, {'error': f'启动执行轮次失败：{str(exc)[:300]}'}
    _bump_board_events(board)
    return 202, {'ok': True, 'decision': 'confirm'}


def terminal_resume_command(task):
    """Build a shell-safe terminal resume command for the session's active CLI ID."""
    if not isinstance(task, dict):
        return None
    provider = task.get('provider') or 'codex'
    try:
        adapter = host_registry.get_adapter(provider)
    except KeyError:
        return None
    return adapter.terminal_resume_command(task)


def resolve_board_session(board, provider, sid, native_id=None, root_hint=None, cwd=None):
    """Map a child CLI continuation ID to `(root_session_id, True)` or `(sid, False)`."""
    mapped = cli_continuations.root_for_child(sid, provider)
    if not mapped and native_id:
        mapped = cli_continuations.root_for_child(native_id, provider)
    if mapped and mapped != sid:
        return mapped, True
    if root_hint and root_hint != sid and native_id:
        runner_to_bind = None
        unmapped_subagent = False
        with board.lock:
            fstate = board.followups.get(root_hint)
            runner = fstate.get('bridge') if isinstance(fstate, dict) and fstate.get('status') in {'starting', 'running'} else None
            if _is_cli_runner(runner):
                locked_native = getattr(runner, 'native_session_id', None)
                if locked_native is None:
                    runner_to_bind = runner
                elif locked_native != native_id.lower():
                    unmapped_subagent = True
        if runner_to_bind is not None:
            runner_to_bind.bind_external_native_id(native_id)
            mapped = cli_continuations.root_for_child(sid, provider) or cli_continuations.root_for_child(native_id, provider)
            if mapped and mapped != sid:
                return mapped, True
        elif unmapped_subagent:
            with board.lock:
                board.excluded_sessions.add(sid)
                board.sessions.pop(sid, None)
            return sid, False
    return sid, False


def sticky_model_effort(provider, task, model, effort):
    """Each `claude -p` / `agy -p` turn is a fresh process that forgets the previous
    turn's --model/--effort, so "沿用当前" re-sends the session's last known values."""
    if model is None and provider == 'claude':
        try:
            cli_turn_runner.validate_model_effort(provider, task.get('model'), None)
            model = task.get('model') or None
        except ValueError:
            pass
    if effort is None:
        try:
            cli_turn_runner.validate_model_effort(provider, None, task.get('effort'))
            effort = task.get('effort') or None
        except ValueError:
            pass
    return model, effort


def launch_cli_followup_spec(board, session_id, spec):
    """Launch one Turbo CLI / AppServer continuation turn for Codex, Claude, or Antigravity."""
    provider = spec['provider']
    request_id = spec['request_id']
    prompt = spec['prompt']
    clean_prompt = spec.get('clean_prompt') or editable_prompt(prompt) or ''
    model = spec.get('model')
    effort = spec.get('effort')
    stage = spec.get('stage')
    guest_tool_policy = spec.get('guest_tool_policy')
    read_only = (stage == 'restating') or (guest_tool_policy == 'readonly') or bool(spec.get('workflow_read_only'))
    image_paths = spec.get('image_paths') or []

    with board.lock:
        task = dict(board.sessions.get(session_id) or {})
    if not task:
        raise RuntimeError('任务未被看板收录')
    cwd = task.get('cwd')
    native = task.get('native_session_id') or session_id
    if provider in ('claude', 'antigravity'):
        model, effort = sticky_model_effort(provider, task, model, effort)

    if provider == 'codex':
        return launch_codex_followup(
            board, session_id, clean_prompt=clean_prompt, cwd=cwd, effort=effort, image_paths=image_paths, model=model,
            prompt=prompt, read_only=read_only, request_id=request_id, stage=stage,
            guest_tool_policy=guest_tool_policy)

    if provider == 'claude':
        return launch_claude_followup(
            board, session_id, clean_prompt=clean_prompt, cwd=cwd, effort=effort, image_paths=image_paths, model=model,
            native=native, prompt=prompt, read_only=read_only, request_id=request_id, stage=stage, task=task,
            guest_tool_policy=guest_tool_policy, workflow_read_only=bool(spec.get('workflow_read_only')))

    if provider == 'antigravity':
        return launch_antigravity_followup(
            board, session_id, clean_prompt=clean_prompt, cwd=cwd, effort=effort, image_paths=image_paths, model=model,
            native=native, prompt=prompt, read_only=read_only, request_id=request_id, stage=stage, task=task,
            guest_tool_policy=guest_tool_policy, workflow_read_only=bool(spec.get('workflow_read_only')))

    raise ValueError(f'unsupported CLI continuation provider: {provider}')


def dispatch_ready_cli_followups(board):
    """Auto-start the next queued follow-up for any session whose active turn has finished."""
    ready = []
    with board.lock:
        queued = pending_cli_followups(board)
        pruned = False
        for sid in list(queued.keys()):
            task = board.sessions.get(sid)
            if not task:
                queued.pop(sid, None)
                pruned = True
                continue
            fstate = board.followups.get(sid)
            if isinstance(fstate, dict) and (
                fstate.get('status') in {'starting', 'running', 'waiting_relay', 'needs_approval'}
                or fstate.get('confirmation_pending')
            ):
                continue
            if task.get('status') == 'completed':
                spec, _rest = pop_next_cli_followup(board, sid)
                if spec is not None:
                    ready.append((sid, spec))
        if pruned:
            persist_queued_cli_followups(board)
    for sid, spec in ready:
        try:
            use_sidecar = spec.get('transport') == 'app_sidecar'
            if use_sidecar:
                with board.lock:
                    task_snap = dict(board.sessions.get(sid) or {})
                    agy_hint = getattr(board, 'antigravity_transcripts', {}).get(sid)
                if task_snap and effective_antigravity_transport(task_snap, transcript_hint=agy_hint) != 'app':
                    use_sidecar = False
                    spec = dict(spec, prompt=spec.get('raw_prompt') or spec['prompt'])
                    spec.pop('transport', None)
            if use_sidecar:
                dispatch_antigravity_sidecar_followup(board, sid, spec)
            else:
                launch_cli_followup_spec(board, sid, spec)
        except Exception as exc:
            try:
                board.update_followup(sid, status='failed', error=str(exc)[:500])
            except Exception:
                pass


def watch_waiting_followups(board):
    while True:
        try:
            retry_waiting_followups(board)
            from tatai.hosts.claude.turns import end_orphaned_cli_turns
            end_orphaned_cli_turns(board)
            dispatch_ready_cli_followups(board)
            expire_stale_sidecar_jobs(board)
        except Exception as exc:
            with (paths.DATA_DIR / 'companion.log').open('a') as output:
                output.write(f'{time.time():.0f} retry: {type(exc).__name__}: {exc}\n')
        time.sleep(1.5)
