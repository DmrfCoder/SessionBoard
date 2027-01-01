"""Dispatching board follow-ups across hosts: the CLI or App Server turn for a queued or typed
follow-up, the queue that waits for a session to go idle, mapping child continuations back to their
root session, terminal resume commands and the confirmation hand-off."""
from contextlib import contextmanager
import logging
from pathlib import Path
import secrets
import threading
import time
import uuid

import antigravity_followups as antigravity_queue
import cli_continuations
import cli_turn_runner
from confirmation_gate import approve_board_request, cancel_board_request, finish_board_restatement
import followup_outbox
import session_hosts

from tatai import paths
from tatai.core import cli_restart_resume, hook_protocol, teams, turn_triggers
from tatai.core.followup_state import (
    _is_cli_runner, _set_followup_state, pending_cli_followups, persist_queued_cli_followups,
    pop_next_cli_followup, queued_followups_list, session_busy,
)
from tatai.core.prompts import editable_prompt, quoted_followup
from tatai.core.worktree_guard import evaluate_main_readonly_guard
from tatai.hosts.antigravity.app import (
    direct_bridge_available, dispatch_antigravity_sidecar_followup as dispatch_app_followup,
    expire_stale_sidecar_jobs, start_direct_antigravity_send,
)
from tatai.hosts.antigravity.state import antigravity_stops, effective_antigravity_transport
from tatai.hosts.antigravity.turns import launch_antigravity_followup
from tatai.hosts.claude.turns import launch_claude_followup
from tatai.hosts.codex.turns import launch_codex_followup
from tatai.hosts.codex.watch import retry_waiting_followups
from tatai.hosts.origins import resolve_session_origin
from tatai.hosts import registry as host_registry


_AUTOMATIC_INPUT_KINDS = frozenset({'scheduled', 'system', 'workflow_internal', 'team_internal'})


def _automatic_followup(spec):
    return bool(spec.get('system_trigger') or spec.get('system_trigger_kind') or spec.get('internal_worktree_task')
                or spec.get('input_kind') in _AUTOMATIC_INPUT_KINDS
                or (isinstance(spec.get('input_origin'), str) and bool(spec['input_origin'])
                    and not (spec.get('provenance_verified') is True
                             and spec['input_origin'] in {'board', 'board_desktop'})))


def _followup_trigger_fields(spec):
    kind = spec.get('system_trigger_kind') or (spec.get('system_trigger') or {}).get('kind')
    if not kind and spec.get('internal_worktree_task') in turn_triggers.WORKTREE_CONTINUATION_KINDS:
        kind = spec['internal_worktree_task']
    fields = {'system_trigger_kind': kind} if kind else {}
    fields.update({key: spec[key] for key in ('input_kind', 'intent_source', 'provenance_verified', 'input_origin') if key in spec})
    return fields


def _prompt_deploy_options(spec):
    if _followup_trigger_fields(spec).get('system_trigger_kind') in {'async_watch', 'gate_rework', 'async_review_fix'}:
        return {'allow_prompt_deploy_intent': False}
    return {}


def suppress_followup_outbox(board, session_id, request_id):
    if not request_id:
        return
    with board.lock:
        state = board.followups.get(session_id)
        if state and state.get('client_request_id') == request_id:
            state['suppress_outbox'] = True


@contextmanager
def _preserve_outbox_suppression(board, session_id, spec):
    from tatai.core.board import _clear_background_activity, _single_model_turn_kind, _start_single_model_activity

    hide_outbox = _automatic_followup(spec)
    request_id = spec.get('request_id')
    trigger_fields = _followup_trigger_fields(spec)
    kind = _single_model_turn_kind(board, session_id, {**trigger_fields, 'client_request_id': request_id}) if hide_outbox else 'human'
    reserved_task = None
    if kind != 'human':
        with board.lock:
            task = board.sessions.get(session_id)
            if task is not None and not task.get('_active_background_turn_kind'):
                reserved_task = task
                previous_kind = task.get('last_turn_trigger_kind')
                _start_single_model_activity(task, kind)
    if hide_outbox:
        suppress_followup_outbox(board, session_id, request_id)
    try:
        yield
    except BaseException:
        if reserved_task is not None:
            with board.lock:
                if board.sessions.get(session_id) is reserved_task and reserved_task.get('_active_background_turn_kind') == kind:
                    _clear_background_activity(reserved_task)
                    if previous_kind is None:
                        reserved_task.pop('last_turn_trigger_kind', None)
                    else:
                        reserved_task['last_turn_trigger_kind'] = previous_kind
        raise
    finally:
        if request_id and (hide_outbox or trigger_fields):
            with board.lock:
                state = board.followups.get(session_id)
                if state and state.get('client_request_id') == request_id:
                    # Host launchers replace the reservation with their live transport state.
                    state.update(trigger_fields)
                    if hide_outbox:
                        state['suppress_outbox'] = True
                    task = board.sessions.get(session_id)
                    if kind != 'human' and task and task.get('_active_background_turn_kind') == kind:
                        _start_single_model_activity(task, kind)


def _record_system_trigger(board, session_id, spec):
    trigger = spec.get('system_trigger')
    kind = trigger.get('kind') if isinstance(trigger, dict) else None
    if isinstance(kind, str) and kind in turn_triggers.TRIGGER_KINDS:
        turn_triggers.record_turn_trigger(
            session_id, spec['request_id'], trigger, data_dir=getattr(board, 'data_dir', None),
        )


def register_followup_intent(board, session_id, spec, delivered_prompt):
    """Register a prepared dispatch after its final queue and workspace wrapping."""
    internal = _automatic_followup(spec) or spec.get('internal_team_step')
    raw_text = spec.get('intent_text', spec.get('clean_prompt'))
    if raw_text is None:
        raw_text = editable_prompt(delivered_prompt)
    input_kind = spec.get('input_kind') or ('external_api' if spec.get('provenance_verified') is False else 'system' if internal else 'human')
    source = spec.get('intent_source') or ('external_api' if spec.get('provenance_verified') is False else 'board')
    if internal:
        if input_kind in ('human', 'question_answer'):
            input_kind = 'system'
        if source in ('board', 'board_desktop'):
            source = spec.get('input_origin') or ('team' if spec.get('internal_team_step') else input_kind)
    return hook_protocol.register_dispatch_intent(
        board, request_id=spec.get('request_id'), session_id=session_id,
        raw_text=raw_text,
        delivered_prompt=delivered_prompt,
        input_kind=input_kind, source=source, provenance_verified=spec.get('provenance_verified'), provider=spec['provider'],
        has_images=bool(spec.get('image_paths')), quote_present=spec.get('quote') is not None,
        team_meta=spec.get('team_meta'), question_reply=spec.get('question_reply'),
    )


def cli_dispatch_prompt(board, provider, session_id, prompt, request_id, *, force_request_tag=False):
    # Host launchers may prepend a handoff after registration. Keep an exact
    # correlation ID inside that handoff; plain CLI prompts use the fingerprint.
    leading_id = hook_protocol.extract_leading_request_id(prompt)
    if leading_id == request_id:
        return prompt
    if force_request_tag:
        return f'<session-board-request>{request_id}</session-board-request>\n{prompt}' if request_id else prompt
    _, previous = hook_protocol.resolve_user_input(
        board, {'provider': provider, 'cli_runner': True}, host_root=session_id, raw_prompt_text=prompt,
    )
    if provider == 'antigravity' or leading_id or cli_continuations.get(session_id) or previous:
        return f'<session-board-request>{request_id}</session-board-request>\n{prompt}'
    return prompt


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
            clean_prompt = state.get('intent_text', state.get('original_prompt', editable_prompt(original)))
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
        register_followup_intent(board, session_id, {
            'provider': owner_provider, 'request_id': execution_request_id, 'clean_prompt': clean_prompt,
        }, request_prompt)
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
        clean_prompt = state.get('intent_text', state.get('original_prompt', editable_prompt(original)))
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
                'clean_prompt': clean_prompt,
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
                'clean_prompt': clean_prompt,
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


def terminal_resume_command(task, *, active_id=None, continuations=None):
    """Build a shell-safe terminal resume command for the session's active CLI ID."""
    if not isinstance(task, dict) or task.get('main_readonly'):
        return None
    provider = task.get('provider') or 'codex'
    try:
        adapter = host_registry.get_adapter(provider)
    except KeyError:
        return None
    if active_id is None:
        if continuations is None:
            return adapter.terminal_resume_command(task)
        sid = task.get('session_id')
        active_id = (continuations.get(sid) or {}).get('active_cli_id')
        if not isinstance(active_id, str) or not active_id:
            active_id = task.get('native_session_id') or sid
    return adapter.terminal_resume_command(task, active_id=active_id)


def resolve_board_session(board, provider, sid, native_id=None, root_hint=None, cwd=None):
    """Map a child CLI continuation ID to `(root_session_id, True)` or `(sid, False)`."""
    from tatai.core.board import remove_session_row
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
                remove_session_row(board.sessions, sid, reason='unmapped_subagent', source='core.dispatch.resolve_board_session', excluded=True)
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


def dispatch_antigravity_sidecar_followup(board, session_id, spec):
    """Deliver a desktop follow-up with the isolated prompt and original App project."""
    from tatai.web.handlers.worktree import restore_cleaned_worktree_cwd, worktree_gc_admission

    with worktree_gc_admission(board, session_id), _preserve_outbox_suppression(board, session_id, spec):
        restore_cleaned_worktree_cwd(
            board, session_id,
            read_only=bool(spec.get('read_only') or spec.get('internal_worktree_task') == 'post_deploy_report'),
        )
        return _dispatch_antigravity_sidecar_followup(board, session_id, spec)


def _dispatch_antigravity_sidecar_followup(board, session_id, spec):
    from tatai.web.handlers.worktree import (
        antigravity_worktree_prompt, arm_worktree_auto_merge, bound_worktree, is_operator_worktree_exempt,
        main_readonly_prompt, main_readonly_root,
    )

    operator_exempt = is_operator_worktree_exempt(board, session_id, role_id=spec.get('team_role_id'))
    continuation = spec.get('internal_worktree_task') in turn_triggers.WORKTREE_CONTINUATION_KINDS
    reporting = spec.get('internal_worktree_task') == 'post_deploy_report'
    deploy_restart = spec.get('internal_worktree_task') == 'deploy_restart_resume'
    record = bound_worktree(board, session_id, include_inactive=True) if reporting else bound_worktree(board, session_id)
    if continuation and (not record or not record['managed_by_tower']
                         or record['worktree_path'] == record['repo_root']):
        raise RuntimeError('原会话已无可用的隔离 Worktree')
    _record_system_trigger(board, session_id, spec)
    if not record:
        if not operator_exempt and main_readonly_root(board, session_id):
            spec = dict(spec, prompt=main_readonly_prompt(spec['prompt']))
        if _automatic_followup(spec) and hook_protocol.extract_leading_request_id(spec['prompt']) != spec['request_id']:
            spec = dict(spec, prompt=antigravity_queue.delivery_text(spec['prompt'], spec['request_id']))
        register_followup_intent(board, session_id, spec, spec['prompt'])
        return dispatch_app_followup(board, session_id, spec)
    request_id = spec['request_id']
    raw = spec.get('raw_prompt') or editable_prompt(spec['prompt'], keep_worktree_context=True) or ''
    clean_prompt = spec.get('clean_prompt') or editable_prompt(raw) or ''
    team_step = bool(spec.get('internal_team_step'))
    internal = bool((spec.get('internal_worktree_task') and not continuation)
                    or request_id.startswith('worktree_conflict_') or spec.get('stage') == 'restating'
                    or spec.get('guest_tool_policy') in {'readonly', 'owner_approval'} or spec.get('workflow_read_only'))
    allow_auto_deploy = not internal and (
        spec.get('coordinator_auto_deploy') is True if team_step else not teams.root_for_worker_session(session_id)
    )
    if not reporting and not deploy_restart:
        raw = antigravity_worktree_prompt(raw, record, board=board, allow_auto_deploy=allow_auto_deploy,
                                          session_id=session_id, role_id=spec.get('team_role_id'))
    prompt = antigravity_queue.delivery_text(raw, request_id)
    register_followup_intent(board, session_id, spec, prompt)
    if spec.get('team_step_model') is not None or not direct_bridge_available():
        result = dispatch_app_followup(board, session_id, dict(spec, prompt=prompt))
        if not reporting and not deploy_restart:
            arm_worktree_auto_merge(board, session_id, record=record, prompt=clean_prompt, internal=internal or team_step,
                                    request_id=request_id, **_prompt_deploy_options(spec),
                                    **({'continuation': True} if continuation else {}))
        return result

    # The App sender resolves the project ID from cwd. Keep the real session
    # cwd isolated, and use the main checkout only for addressing agentapi.
    job_id, now = 'sc_' + secrets.token_hex(8), time.time()
    with board.lock:
        task = board.sessions.get(session_id)
        if not task:
            raise RuntimeError('任务未被看板收录')
        antigravity_stops(board).pop(session_id, None)
        if task.get('last_event') == 'board_stopped':
            task.pop('last_event', None)
        native = task.get('native_session_id') or session_id
        _set_followup_state(board, session_id, {
            'provider': 'antigravity', 'transport': 'app_sidecar', 'sidecar_job_id': job_id,
            'status': 'starting', 'notice': None, 'error': None, 'approval': None,
            'updated_at': now, 'submitted_at': now, 'client_request_id': request_id,
            'confirmation_stage': spec.get('stage'), 'confirmation_pending': False,
            'original_prompt': clean_prompt,
            **_followup_trigger_fields(spec),
            **({'suppress_outbox': True} if _automatic_followup(spec) else {}),
            **({'restart_resumed': True} if deploy_restart else {}),
            'image_paths': [str(p) for p in spec.get('image_paths') or ()],
            **{key: spec[key] for key in (
                'guest_tool_policy', 'workflow_read_only', 'guest_name', 'internal_team_step',
            ) if spec.get(key)},
        })
        if not reporting and not deploy_restart:
            arm_worktree_auto_merge(board, session_id, record=record, prompt=clean_prompt, internal=internal or team_step,
                                    request_id=request_id, **_prompt_deploy_options(spec),
                                    **({'continuation': True} if continuation else {}))
    followup_outbox.sync_from_followup(session_id, request_id, status='starting')
    return start_direct_antigravity_send(
        board, job_id=job_id, session_id=session_id, native_session_id=native,
        prompt=prompt, cwd=record['repo_root'], request_id=request_id, now=now,
    )


def launch_codex_main_readonly(launch):
    """Create the original Codex thread and apply the read-only sandbox before its first turn."""
    import re
    from tatai.core.dispatch_provenance import set_session_dispatch_source, enrich_dispatch_source

    import folder_picker
    from tatai.core.ids import UUID_TEXT
    from tatai.core.permissions import board_approvals, board_permissions
    from tatai.core.prompts import image_prompt
    from tatai.core.uploads import adopt_draft_images, is_video_id
    from tatai.hosts.codex.projects import codex_project_for
    from tatai.web.handlers import codex
    from tatai.web.handlers.worktree import WorktreeRequestError, main_readonly_prompt
    from tatai.web.limits import MAX_PROMPT_CHARS
    from tatai.web.routes import _notify_board_changed

    board, payload = launch.board, launch.payload
    prompt = payload.get('prompt', '')
    model, effort = payload.get('model'), payload.get('effort')
    if (not isinstance(prompt, str) or len(prompt) > MAX_PROMPT_CHARS
            or any(value is not None and not isinstance(value, str) for value in (model, effort))):
        raise WorktreeRequestError('无效的项目或任务内容')
    model, effort = ((value or '').strip() or None for value in (model, effort))
    channel_options = {}
    for key in ('model_provider', 'codex_profile'):
        value = payload.get(key)
        if value not in (None, ''):
            if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9_.-]{1,64}', value):
                raise WorktreeRequestError('无效的 ' + key)
            channel_options[key] = value
    profile = codex.resolve_codex_profile(channel_options['codex_profile']) if channel_options.get('codex_profile') else None
    if (model or effort) and not channel_options and not (model and '/' in model):
        catalog = {item['id']: item for item in board.available_models()}
        if model and model not in catalog:
            raise WorktreeRequestError('所选模型当前不可用')
        entries = [catalog[model]] if model else catalog.values()
        effort = effort or (catalog[model].get('default_effort') if model else None)
        if effort and not any(effort in (entry.get('efforts') or ()) for entry in entries):
            raise WorktreeRequestError('不支持所选思考深度')

    project_id = payload.get('projectId')
    if payload.get('folderPath') is not None:
        # This mode opens an existing checkout, including when the picker points at a subfolder.
        root = folder_picker.target_folder(payload['folderPath'], None)
        project_name = None
    else:
        if not isinstance(project_id, str) or not re.fullmatch(UUID_TEXT, project_id):
            raise WorktreeRequestError('无效的项目')
        result = codex.query_app_server([('project/read', {'projectId': project_id})], experimental=True)[0]
        if 'error' in result:
            raise WorktreeRequestError('项目不存在', 404)
        project = result.get('project') or result
        root = next((entry['path'] for entry in project.get('roots') or ()
                     if isinstance(entry, dict) and isinstance(entry.get('path'), str)), None)
        project_name = project.get('name')
    if not root or payload.get('newFolder'):
        raise WorktreeRequestError('请选择已有的 Git 主仓目录')
    images = launch.images(payload)
    prompt = prompt.strip()
    title = prompt[:120] or (('查看视频' if all(is_video_id(Path(p).name) for p in images) else '查看图片') if images else '未命名任务')
    root = launch.prepare(root, 'codex', title)
    if payload.get('folderPath') is not None:
        project_id = codex_project_for(root)
    start_params = {'projectId': project_id, 'cwd': root, 'sandbox': 'read-only', 'approvalPolicy': 'never'}
    if model:
        start_params['model'] = model

    bridge = None
    try:
        if prompt or images or channel_options:
            perms = board_permissions(board)
            bridge = codex.AppServerBridge(
                None, '', board.update_followup, paths.DATA_DIR / 'companion.log',
                model=model, effort=effort, read_only=True, start_params=start_params, cwd=root,
                approval_store=board_approvals(board), endpoint='codex_cli', ticket_ttl=perms.ttl_for('codex_cli'),
                thread_name=title, **channel_options,
            )
            bridge.start()
            if not codex.wait_for_bridge_thread_ready(bridge, startup_timeout=40) or bridge.start_error:
                raise RuntimeError(bridge.start_error or 'Codex 创建任务超时')
            sid = bridge.task_id
        else:
            sid = codex.start_named_thread(start_params, title).get('id')
        if not isinstance(sid, str) or not UUID_TEXT.fullmatch(sid):
            raise RuntimeError('Codex 未返回有效任务 ID')
        launch.bind(sid)
        now = time.time()
        question = image_prompt(prompt, adopt_draft_images(images, sid))
        with board.lock:
            board.sessions[sid] = {
                'session_id': sid, 'provider': 'codex', 'cwd': root, 'title': title, 'project_name': project_name or Path(root).name,
                'status': 'running' if bridge else 'completed', 'main_readonly': True,
                'created_at': now, 'updated_at': now, 'last_activity_at': now, 'prompt_at': now,
                'last_event': 'board_created', 'created_by_board': True, 'observed_by_board': True,
                'status_pending': False, 'origin': 'board', 'endpoint': 'codex_cli',
                **({'model': model} if model else {}), **({'effort': effort} if effort else {}),
                **channel_options,
            }
            if profile:
                for key in ('model', 'effort'):
                    profile_key = 'reasoning_effort' if key == 'effort' else key
                    if not board.sessions[sid].get(key) and profile.get(profile_key):
                        board.sessions[sid][key] = profile[profile_key]
            board.save_created_threads()
            if bridge:
                bridge.prompt = main_readonly_prompt(question)
                board.followups[sid] = {'status': 'starting', 'bridge': bridge, 'updated_at': now, 'submitted_at': now}
        set_session_dispatch_source(board, sid, payload.get('_resolved_dispatch_source'))
        _notify_board_changed(board)
        if bridge:
            bridge.proceed.set()
        body = {'threadId': sid, 'hostId': 'local'}
        if payload.get('_resolved_dispatch_source'):
            body['dispatch_source'] = enrich_dispatch_source(board, payload['_resolved_dispatch_source'])
        launch.respond(201, body)
    except Exception:
        if bridge:
            bridge.interrupt()
        raise


def launch_cli_followup_spec(board, session_id, spec):
    """Launch one Turbo CLI / AppServer continuation turn for Codex, Claude, or Antigravity."""
    from tatai.web.handlers.worktree import restore_cleaned_worktree_cwd, worktree_gc_admission

    with worktree_gc_admission(board, session_id), _preserve_outbox_suppression(board, session_id, spec):
        if spec.get('internal_worktree_task') != 'post_deploy_report':
            restore_cleaned_worktree_cwd(board, session_id, read_only=bool(spec.get('read_only')))
        return _launch_cli_followup_spec(board, session_id, spec)


def _launch_cli_followup_spec(board, session_id, spec):
    provider = spec['provider']
    request_id = spec['request_id']
    prompt = spec['prompt']
    clean_prompt = spec.get('clean_prompt') or editable_prompt(prompt) or ''
    model = spec.get('model')
    effort = spec.get('effort')
    stage = spec.get('stage')
    guest_tool_policy = spec.get('guest_tool_policy')
    task_kind = spec.get('internal_worktree_task')
    reporting = task_kind == 'post_deploy_report'
    deploy_restart = task_kind == 'deploy_restart_resume'
    restart_parent = spec.get('_restart_parent_request_id')
    replay = bool(restart_parent and spec.get('_restart_replay'))
    workflow_read_only = reporting or bool(spec.get('workflow_read_only'))
    read_only = bool(spec.get('read_only') or stage == 'restating' or guest_tool_policy == 'readonly' or workflow_read_only)
    continuation = task_kind in turn_triggers.WORKTREE_CONTINUATION_KINDS
    internal = bool(read_only or guest_tool_policy == 'owner_approval'
                    or (spec.get('internal_worktree_task') and not continuation) or spec.get('internal_team_step')
                    or request_id.startswith('worktree_conflict_'))
    image_paths = spec.get('image_paths') or []

    with board.lock:
        task = dict(board.sessions.get(session_id) or {})
    if not task:
        raise RuntimeError('任务未被看板收录')
    from tatai.web.handlers.worktree import (
        arm_worktree_auto_merge, bound_worktree, is_operator_worktree_exempt,
        main_readonly_prompt, main_readonly_root, worktree_deploy_prompt,
    )
    operator_exempt = is_operator_worktree_exempt(
        board, session_id, native_id=task.get('native_session_id'),
        role_id=spec.get('team_role_id') or task.get('team_role_id'),
    )
    readonly_root = None if operator_exempt else main_readonly_root(board, session_id, task.get('native_session_id'))
    vet_main_tools = bool(readonly_root and stage != 'restating')
    if readonly_root:
        read_only = True
        internal = True
        if not replay:
            prompt = main_readonly_prompt(prompt)

    def readonly_denial(_sid, _native, tool, tool_input):
        return evaluate_main_readonly_guard(tool, tool_input, repo_root=readonly_root)['reason']

    record = bound_worktree(board, session_id, include_inactive=True) if reporting else bound_worktree(board, session_id)
    if continuation and (not record or not record['managed_by_tower'] or readonly_root
                         or record['worktree_path'] == record['repo_root']):
        raise RuntimeError('原会话已无可用的隔离 Worktree')
    cwd = readonly_root or (record['worktree_path'] if record else spec.get('cwd') or task.get('cwd'))
    if reporting:
        if record and not Path(record['worktree_path']).is_dir():
            cwd = record['repo_root']
    elif not replay and not deploy_restart:
        allow_auto_deploy = not (internal or task.get('is_team_worker') or teams.root_for_worker_session(session_id))
        prompt = worktree_deploy_prompt(prompt, record, board=board, allow_auto_deploy=allow_auto_deploy,
                                        session_id=session_id, role_id=spec.get('team_role_id') or task.get('team_role_id'))
    native = task.get('native_session_id') or session_id
    if provider in ('claude', 'antigravity'):
        model, effort = sticky_model_effort(provider, task, model, effort)
    armed_at_admission = False
    if record and not reporting and not deploy_restart:
        with board.lock:
            followup = board.followups.get(session_id) or {}
            if internal or (followup.get('client_request_id') == request_id and followup.get('status') == 'starting'):
                arm_worktree_auto_merge(board, session_id, record=record, prompt=clean_prompt, internal=internal,
                                        request_id=request_id, **_prompt_deploy_options(spec),
                                        **({'continuation': True} if continuation else {}))
                armed_at_admission = True

    if provider in {'codex', 'claude', 'antigravity'}:
        if replay and (old_tag := hook_protocol.extract_leading_request_id(prompt)):
            prompt = prompt.replace(f'<session-board-request>{old_tag}</session-board-request>\n', '', 1)
        prompt = cli_dispatch_prompt(
            board, provider, session_id, prompt, request_id,
            force_request_tag=bool(restart_parent or _automatic_followup(spec)),
        )
        _record_system_trigger(board, session_id, spec)
        register_followup_intent(board, session_id, spec, prompt)

    checkpoint_options = {
        'internal_worktree_task': task_kind,
        'restart_recovery_attempts': spec.get('_restart_recovery_attempts'),
        'restart_parent_request_id': restart_parent,
    }
    if provider == 'codex':
        runner = launch_codex_followup(
            board, session_id, clean_prompt=clean_prompt, cwd=cwd, effort=effort, image_paths=image_paths, model=model,
            prompt=prompt, read_only=read_only, request_id=request_id, stage=stage,
            guest_tool_policy=guest_tool_policy, workflow_read_only=workflow_read_only, **checkpoint_options)

    elif provider == 'claude':
        runner = launch_claude_followup(
            board, session_id, clean_prompt=clean_prompt, cwd=cwd, effort=effort, image_paths=image_paths, model=model,
            native=native, prompt=prompt, read_only=read_only, request_id=request_id, stage=stage, task=task,
            guest_tool_policy=guest_tool_policy, workflow_read_only=workflow_read_only,
            read_only_shell=vet_main_tools, read_only_tool_denial=readonly_denial if vet_main_tools else None,
            **checkpoint_options)

    elif provider == 'antigravity':
        runner = launch_antigravity_followup(
            board, session_id, clean_prompt=clean_prompt, cwd=cwd, effort=effort, image_paths=image_paths, model=model,
            native=native, prompt=prompt, read_only=read_only, request_id=request_id, stage=stage, task=task,
            guest_tool_policy=guest_tool_policy, workflow_read_only=workflow_read_only,
            read_only_tool_denial=readonly_denial if vet_main_tools else None, **checkpoint_options)

    else:
        raise ValueError(f'unsupported CLI continuation provider: {provider}')
    if record and not reporting and not deploy_restart and not armed_at_admission:
        arm_worktree_auto_merge(board, session_id, record=record, prompt=clean_prompt, internal=internal,
                                request_id=request_id, **_prompt_deploy_options(spec),
                                **({'continuation': True} if continuation else {}))
    return runner


class WorktreeFollowupBusy(RuntimeError):
    """The session became busy before the internal turn was admitted."""


def dispatch_worktree_internal_followup(board, sid, prompt, request_id, *, task_kind='resolve_conflict'):
    """Run an internal Worktree turn through the session's existing host transport."""
    from tatai.core import team_orchestrator

    reporting = task_kind == 'post_deploy_report'
    deploy_restart = task_kind == 'deploy_restart_resume'
    reservation = None
    with board.lock:
        task = dict(board.sessions.get(sid) or {})
        hint = getattr(board, 'antigravity_transcripts', {}).get(sid)
        if not task:
            raise RuntimeError('任务未被看板收录')
        provider = task.get('provider') or 'codex'
        if reporting or deploy_restart or task_kind in turn_triggers.WORKTREE_CONTINUATION_KINDS:
            previous = board.followups.get(sid)
            if deploy_restart:
                state = previous or {}
                # The persisted task can still say running because its runner belonged to the old service.
                busy = (
                    task.get('last_event') == 'board_stopped' or task.get('manual_stop_active')
                    or task.get('needs_input') or task.get('desktop_awaiting_question')
                    or state.get('confirmation_pending') or state.get('stopped')
                    or state.get('status') in {'starting', 'running', 'needs_approval', 'waiting_relay', 'waiting_session'}
                    or team_orchestrator.is_team_run_active(sid)
                )
            else:
                busy = session_busy(board, sid)
            if busy:
                raise WorktreeFollowupBusy('当前会话正在执行或等待继续')
            now = time.time()
            reservation = {
                'provider': provider, 'status': 'starting', 'client_request_id': request_id,
                'submitted_at': now, 'updated_at': now, 'original_prompt': prompt,
                'suppress_outbox': True,
                '_worktree_continuation_reservation': True,
                **({'restart_resumed': True} if deploy_restart else {}),
            }
            board.followups[sid] = reservation
    spec = {'provider': provider, 'request_id': request_id, 'prompt': prompt, 'clean_prompt': prompt,
            'internal_worktree_task': task_kind}
    if reporting:
        spec['workflow_read_only'] = True
    try:
        if provider == 'antigravity' and effective_antigravity_transport(task, transcript_hint=hint) == 'app':
            result = dispatch_antigravity_sidecar_followup(board, sid, spec)
        else:
            result = launch_cli_followup_spec(board, sid, spec)
        if deploy_restart:
            with board.lock:
                state = board.followups.get(sid) or {}
                if state.get('client_request_id') == request_id:
                    state.update(restart_resumed=True, suppress_outbox=True)
        return result
    except Exception:
        if reservation is not None:
            with board.lock:
                if board.followups.get(sid) is reservation and reservation.get('_worktree_continuation_reservation'):
                    if previous is None:
                        board.followups.pop(sid, None)
                    else:
                        board.followups[sid] = previous
        raise


def dispatch_worktree_conflict_followup(board, sid, prompt, request_id):
    return dispatch_worktree_internal_followup(board, sid, prompt, request_id)


def _dispatch_ready_team_followup(board, sid, task, head, *, send_now=False):
    """Admit outside board.lock; preserve the queue head if team launch races."""
    from tatai.core import team_orchestrator
    from tatai.web.handlers.followups import refresh_followup_watch_context

    from tatai.web.handlers import worktree as worktree_handlers

    queue_busy_fn = getattr(worktree_handlers, 'worktree_followup_queue_busy', None)
    if not send_now and callable(queue_busy_fn) and queue_busy_fn(board, sid):
        return
    with board.lock:
        pending = queued_followups_list(board, sid)
        if not pending or pending[0].get('request_id') != head.get('request_id'):
            return
        task = dict(board.sessions.get(sid) or {})
        if not task:
            return
    if team_orchestrator.is_team_run_active(sid):
        return
    state = (teams.get_team_session(sid) or {}).get('state') or {}
    status = state.get('status')
    if not state.get('enabled', True) or status in {'running', 'paused_checkpoint'} or task.get('status') == 'running':
        return
    if not (status == 'idle' and task.get('status') == 'completed'
            or send_now and status in {'idle', 'stopped', 'failed'}):
        return

    req_id = head['request_id']
    receipt = followup_outbox.request_status(sid, req_id)
    if receipt and (receipt['landed'] or receipt['status'] != 'queued'):
        with board.lock:
            pop_next_cli_followup(board, sid, request_id=req_id)
        _bump_board_events(board)
        return
    try:
        images = [Path(path) for path in (head.get('image_paths') or [])]
        prompt = head['prompt']
        if head.get('provider') == 'team' and not head.get('team_turn'):
            # A queued receipt recovered without its persisted spec uses the generic CLI wrapper.
            prompt = quoted_followup(head.get('clean_prompt') or '', head.get('quote'))
        spec = refresh_followup_watch_context(board, sid, dict(head, prompt=prompt), is_team=True)
        register_followup_intent(board, sid, dict(spec, provider='team'), spec['prompt'])
        team_orchestrator.start_team_turn(
            board, sid, prompt=spec['prompt'], display_text=head.get('intent_text', head.get('clean_prompt')),
            image_paths=images, image_ids=head.get('image_ids') or [Path(p).name for p in images],
            quote=head.get('quote'), request_id=req_id,
            user_meta={**_followup_trigger_fields(head),
                       **({'guest_tool_policy': head['guest_tool_policy']} if head.get('guest_tool_policy') else {})},
            output_carrier=head.get('output_carrier'),
        )
    except team_orchestrator.TeamBusyError:
        return
    except Exception as exc:
        followup_outbox.sync_from_followup(sid, req_id, status='failed', error=str(exc)[:500])
    else:
        followup_outbox.sync_from_followup(sid, req_id, status='running')
    with board.lock:
        pop_next_cli_followup(board, sid, request_id=req_id)
    _bump_board_events(board)
    return True


def dispatch_ready_cli_followups(board, *, team_session_id=None, send_now=None):
    """Start ready queue heads. A send_now pair identifies a manually selected session and request."""
    from tatai.web.handlers.followups import refresh_followup_watch_context

    from tatai.web.handlers import worktree as worktree_handlers

    ready = []
    team_ready = []
    # Snapshot candidates first; delivery admission may acquire SQLite/metadata locks.
    with board.lock:
        target_sid = send_now[0] if send_now else team_session_id
        session_ids = [target_sid] if target_sid else list(pending_cli_followups(board))
    queue_busy_fn = getattr(worktree_handlers, 'worktree_followup_queue_busy', None)
    if not send_now and callable(queue_busy_fn):
        session_ids = [sid for sid in session_ids if not queue_busy_fn(board, sid)]
    with board.lock:
        dispatching = getattr(board, '_dispatching_cli_followups', None)
        if dispatching is None:
            dispatching = board._dispatching_cli_followups = set()
        queued = pending_cli_followups(board)
        pruned = False
        mid_turn_requests = getattr(board, '_mid_turn_followups', {})
        for sid in session_ids:
            if sid not in queued or sid in dispatching or sid in mid_turn_requests:
                continue
            if not send_now and cli_restart_resume.has_pending_cli_restart_resume(board, sid):
                continue
            task = board.sessions.get(sid)
            if not task:
                queued.pop(sid, None)
                pruned = True
                continue
            pending = queued_followups_list(board, sid)
            if pending:
                head = pending[0]
                if send_now and head.get('request_id') != send_now[1]:
                    continue
                if head.get('team_turn') or head.get('provider') == 'team' or teams.is_team_session(sid):
                    dispatching.add(sid)
                    team_ready.append((sid, dict(task), dict(head)))
                    continue
            if team_session_id is not None:
                continue
            fstate = board.followups.get(sid)
            if isinstance(fstate, dict) and (
                fstate.get('status') in {'starting', 'running', 'waiting_relay', 'needs_approval'}
                or fstate.get('confirmation_pending')
            ):
                continue
            if task.get('status') == 'completed' or (
                send_now and task.get('status') in {'idle', 'stopped', 'failed'}
            ):
                spec, _rest = pop_next_cli_followup(board, sid)
                if spec is not None:
                    dispatching.add(sid)
                    ready.append((sid, spec))
        if pruned:
            persist_queued_cli_followups(board)
    for sid, task, head in team_ready:
        launched = False
        try:
            launched = _dispatch_ready_team_followup(board, sid, task, head, send_now=bool(send_now))
        finally:
            with board.lock:
                dispatching.discard(sid)
        # A fast team can settle before the reservation is released. Its own queue
        # drain then saw dispatching; retry once after release, never after busy admission.
        if launched:
            from tatai.core import team_orchestrator
            with board.lock:
                has_next = bool(queued_followups_list(board, sid))
            if has_next and not team_orchestrator.is_team_run_active(sid):
                dispatch_ready_cli_followups(board, team_session_id=sid)
    for sid, spec in ready:
        try:
            spec = refresh_followup_watch_context(board, sid, spec)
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
        finally:
            with board.lock:
                dispatching.discard(sid)


def dispatch_ready_worktree_waiters(board):
    """Wake one eligible FIFO reservation per checkout, isolated from follow-ups."""
    from tatai.core.worktree_queue import dispatch_ready_waiters
    from tatai.web.handlers.worktree import (
        dispatch_idle_worktree_gc, dispatch_ready_worktree_auto_merges, launch_waiter,
        reconcile_pending_antigravity_launches, settle_waiter, worktree_main_dispatch_peers, worktree_store,
    )

    try:
        reconcile_pending_antigravity_launches(board)
    except Exception:
        logging.getLogger(__name__).exception('Antigravity Worktree launch reconciliation failed')

    try:
        dispatch_ready_worktree_auto_merges(board)
    except Exception:
        logging.getLogger(__name__).exception('Worktree automatic merge dispatch failed')

    try:
        outcomes = dispatch_ready_waiters(
            worktree_store(board),
            active_main_sessions_fn=lambda repo_root: worktree_main_dispatch_peers(board, repo_root),
            launcher=lambda waiter: launch_waiter(board, waiter),
        )
        for outcome in outcomes:
            if outcome['status'] == 'failed':
                settle_waiter(board, outcome)
        if outcomes:
            board.bump_event_seq()
        return outcomes
    except Exception:
        logging.getLogger(__name__).exception('Worktree wait queue dispatch failed')
        return []
    finally:
        try:
            dispatch_idle_worktree_gc(board)
        except Exception:
            logging.getLogger(__name__).exception('Worktree idle cleanup failed')


def wake_worktree_waiters(board):
    guard = getattr(board, 'worktree_dispatch_lock', None)
    if guard is None or not guard.acquire(blocking=False):
        return

    def dispatch():
        try:
            dispatch_ready_worktree_waiters(board)
        finally:
            guard.release()

    worker = threading.Thread(target=dispatch, name='worktree-queue', daemon=True)
    try:
        worker.start()
    except RuntimeError:
        guard.release()


def _waiting_followups_active(board):
    with board.lock:
        if getattr(board, '_pending_cli_restart_resumes', None):
            return True
        if any(state.get('status') in ('waiting', 'queued', 'starting', 'running', 'launching')
               for state in board.followups.values()):
            return True
        active_ids = getattr(board, 'active_session_ids', None)
        if callable(active_ids):
            try:
                candidates = active_ids(include_pending=True)
            except TypeError:
                candidates = set(active_ids())
                pending_ids = getattr(board, 'pending_session_ids', None)
                if callable(pending_ids):
                    candidates.update(pending_ids())
            return any(
                (board.sessions.get(sid) or {}).get('status') in ('running', 'launching')
                or (board.sessions.get(sid) or {}).get('status_pending')
                for sid in candidates
            )
        return any(task.get('status') in ('running', 'launching') or task.get('status_pending')
                   for task in board.sessions.values())


def _worktree_queue_tick(board, now):
    # Explicit wake_worktree_waiters calls remain immediate and unthrottled.
    from tatai.web.handlers.worktree import worktree_store
    pending = bool(worktree_store(board).list_waiters(status='waiting'))
    due = now - getattr(board, '_worktree_queue_gc_at', float('-inf')) >= 30.0
    if pending or due:
        board._worktree_queue_gc_at = now
        wake_worktree_waiters(board)
    return pending


def watch_waiting_followups(board):
    while True:
        pending = False
        try:
            pending = _worktree_queue_tick(board, time.monotonic())
            retry_waiting_followups(board)
            cli_restart_resume.dispatch_due_cli_restart_resumes(board)
            from tatai.hosts.claude.turns import end_orphaned_cli_turns
            end_orphaned_cli_turns(board)
            dispatch_ready_cli_followups(board)
            expire_stale_sidecar_jobs(board)
        except Exception as exc:
            with (paths.DATA_DIR / 'companion.log').open('a') as output:
                output.write(f'{time.time():.0f} retry: {type(exc).__name__}: {exc}\n')
        time.sleep(1.5 if pending or _waiting_followups_active(board) else 5.0)
