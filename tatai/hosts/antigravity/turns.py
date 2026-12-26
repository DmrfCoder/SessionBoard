"""Board follow-up turns on Antigravity sessions over CLI/ACP: runs `agy acp` via
`AcpTurnRunner` (decisions.md D7 / approvals.md 11.3) with automatic handoff fallback
when resuming a legacy CLI conversation fails, and falls back to `CliTurnRunner` only
when legacy tests explicitly patch `cli_turn_runner`."""
import time
from functools import partial

import antigravity_sessions
import cli_continuations
import cli_turn_runner
from confirmation_gate import bind_board_turn
import followup_outbox
import session_hosts

from tatai import paths
from tatai.core import cli_restart_resume, concurrency
from tatai.core.approvals.policy import ASK as TIER_ASK
from tatai.core.followup_state import _set_followup_state
from tatai.core.permissions import board_approvals, board_permissions, effective_tier
from tatai.core.transcript_cache import _transcript_lock
from tatai.hosts.antigravity import acp as agy_acp
from tatai.hosts.antigravity.state import antigravity_stops
from tatai.hosts.antigravity.transcript import _read_antigravity_file_items
from tatai.hosts.origins import resolve_session_origin


def _use_legacy_agy_cli():
    """Preserve legacy `agy -p` path only when unit tests explicitly monkey-patch `cli_turn_runner`."""
    return (
        cli_turn_runner.CliTurnRunner is not cli_turn_runner._ORIG_CLI_TURN_RUNNER
        or cli_turn_runner.build_antigravity_command is not cli_turn_runner._ORIG_BUILD_ANTIGRAVITY_COMMAND
    )


def _render_cli_handoff_messages(items):
    return antigravity_sessions.with_phases([
        {
            'role': item['role'],
            'text': item['text'],
            'tool_only': bool(item.get('tool_only')),
            'asks_question': bool(item.get('asks_question')),
            'turn_end': bool(item.get('turn_end')),
            'stream_continued': bool(item.get('stream_continued')),
        }
        for item in items
    ])


def launch_antigravity_followup(board, session_id, *, clean_prompt, cwd, effort, image_paths, model, native, prompt,
                                read_only, request_id, stage, task, guest_tool_policy=None, workflow_read_only=False,
                                read_only_tool_denial=None, lane=concurrency.LANE_PRIORITY, internal_worktree_task=None,
                                restart_recovery_attempts=None, restart_parent_request_id=None, orchestration_mcp_env=None):
    """Start a board follow-up turn on an Antigravity session with `AcpTurnRunner` (or patched legacy `CliTurnRunner`)."""
    checkpoint = cli_restart_resume.prepare_inflight_cli_turn(
        board, session_id, provider='antigravity', request_id=request_id,
        raw_prompt=prompt, clean_prompt=clean_prompt, cwd=cwd, model=model, effort=effort,
        image_paths=image_paths, read_only=read_only, workflow_read_only=workflow_read_only,
        stage=stage, guest_tool_policy=guest_tool_policy, internal_worktree_task=internal_worktree_task,
        _restart_recovery_attempts=restart_recovery_attempts, _restart_parent_request_id=restart_parent_request_id,
    )
    on_change = partial(board.update_followup, _cli_request_id=request_id)
    with board.lock:
        hints = dict(getattr(board, 'antigravity_transcripts', {}))
    root_path = antigravity_sessions.find_transcript(native, hints.get(session_id)) if native else None
    resolved_origin = resolve_session_origin(task, transcript_path=root_path)
    is_cli_root = resolved_origin['endpoint'] == 'antigravity_cli'
    cont = cli_continuations.get(session_id)
    extra_dirs = [paths.UPLOADS_DIR / session_id] if image_paths or (paths.UPLOADS_DIR / session_id).is_dir() else []
    use_legacy = _use_legacy_agy_cli()
    resume_fallback_prompt = None

    if is_cli_root and not (cont and cont.get('active_cli_id')):
        mode = 'resume'
        target_native_id = native
        effective_prompt = prompt
        is_app_continuation = False
        app_anchor = 0
        if not use_legacy:
            with _transcript_lock(board):
                root_items = _read_antigravity_file_items(board, f'agy:{session_id}:root', root_path) if root_path else []
            app_anchor = len(root_items)
            root_rendered = _render_cli_handoff_messages(root_items)
            handoff_text, handoff_file = cli_continuations.build_antigravity_handoff(
                session_id,
                cwd=cwd,
                root_transcript_path=root_path,
                root_messages=root_rendered,
                data_dir=paths.DATA_DIR,
            )
            resume_fallback_prompt = cli_continuations.wrap_with_handoff(handoff_text, prompt)
            extra_dirs.append(handoff_file.parent)
    else:
        is_app_continuation = True
        with _transcript_lock(board):
            root_items = _read_antigravity_file_items(board, f'agy:{session_id}:root', root_path) if root_path else []
        current_app_count = len(root_items)
        app_anchor = current_app_count
        root_rendered = _render_cli_handoff_messages(root_items)
        if cont and cont.get('active_cli_id'):
            mode = 'resume'
            target_native_id = cont['active_cli_id']
            if current_app_count > cont.get('synced_app_count', 0):
                delta_text = cli_continuations.build_app_delta_handoff(root_rendered[cont.get('synced_app_count', 0):])
                effective_prompt = cli_continuations.wrap_with_handoff(delta_text, prompt)
                child_sid = session_hosts.canonical('antigravity', target_native_id)
                child_path = antigravity_sessions.find_transcript(target_native_id, hints.get(child_sid))
                with _transcript_lock(board):
                    child_count = len(_read_antigravity_file_items(board, f'agy:{target_native_id}', child_path)) if child_path else 0
                cli_continuations.record_delta_segment(
                    session_id,
                    'antigravity',
                    target_native_id,
                    current_child_msg_count=child_count,
                    new_app_count=current_app_count,
                )
            else:
                effective_prompt = prompt
            if not use_legacy:
                handoff_text, handoff_file = cli_continuations.build_antigravity_handoff(
                    session_id,
                    cwd=cwd,
                    root_transcript_path=root_path,
                    root_messages=root_rendered,
                    data_dir=paths.DATA_DIR,
                )
                resume_fallback_prompt = cli_continuations.wrap_with_handoff(handoff_text, prompt)
                extra_dirs.append(handoff_file.parent)
        else:
            mode = 'handoff'
            target_native_id = None
            handoff_text, handoff_file = cli_continuations.build_antigravity_handoff(
                session_id,
                cwd=cwd,
                root_transcript_path=root_path,
                root_messages=root_rendered,
                data_dir=paths.DATA_DIR,
            )
            effective_prompt = cli_continuations.wrap_with_handoff(handoff_text, prompt)
            extra_dirs.append(handoff_file.parent)

    turn_id = f'agy-cli-{request_id[:16]}'
    effective_read_only = bool(read_only) or guest_tool_policy == 'readonly'
    if stage == 'restating':
        bind_board_turn(session_id, turn_id)

    def _on_agy_session(child_native_id, active_runner):
        if not child_native_id:
            return
        is_fallback = bool(getattr(active_runner, 'resume_failed', False))
        if (is_app_continuation or is_fallback) and child_native_id != native:
            cli_continuations.bind_child(
                session_id,
                'antigravity',
                child_native_id,
                fork_msg_count=0,
                app_anchor_count=app_anchor,
                mode='handoff',
                cwd=cwd,
            )

    def _on_agy_complete(active_runner):
        if not is_app_continuation or stage == 'restating':
            return
        summary = active_runner.latest_text
        if not summary and active_runner.native_session_id:
            cp = antigravity_sessions.find_transcript(active_runner.native_session_id)
            if cp:
                citems, _ = antigravity_sessions.read_messages(cp, 0)
                for m in reversed(citems):
                    if m.get('role') == 'assistant' and not m.get('tool_only') and m.get('text'):
                        summary = m['text']
                        break
        cli_continuations.record_completed_cli_turn(
            session_id,
            'antigravity',
            prompt=clean_prompt,
            summary=summary,
            cli_id=active_runner.native_session_id,
        )

    env = cli_turn_runner.clean_cli_env(provider='antigravity', root_session_id=session_id,
                                       data_dir=paths.DATA_DIR, port=paths.PORT)
    if use_legacy:
        cmd = cli_turn_runner.build_antigravity_command(
            cwd,
            effective_prompt,
            mode=mode,
            target_native_id=target_native_id,
            model=model,
            effort=effort,
            extra_dirs=extra_dirs,
            data_dir=paths.DATA_DIR,
        )
        runner = cli_turn_runner.CliTurnRunner(
            'antigravity',
            root_session_id=session_id,
            cwd=cwd,
            command=cmd,
            env=env,
            target_native_id=target_native_id,
            clean_prompt=clean_prompt,
            read_only=effective_read_only,
            turn_id=turn_id,
            data_dir=paths.DATA_DIR,
            on_change=on_change,
            on_session_id=_on_agy_session,
            on_complete=_on_agy_complete,
            on_spawn=partial(cli_restart_resume.record_inflight_cli_process, board, session_id, request_id),
        )
    else:
        perms = board_permissions(board)
        approvals = board_approvals(board)
        acp_tier = TIER_ASK if guest_tool_policy == 'owner_approval' else effective_tier(board, session_id, endpoint='antigravity_cli')
        def workflow_tool_denial(sid, native_id, tool_name, tool_input):
            from tatai.core.hook_bridge import runner_read_only_denial
            return runner_read_only_denial(board, sid, 'antigravity', native_id or native, tool_name, tool_input)

        runner = agy_acp.AcpTurnRunner(
            orchestration_mcp_env=orchestration_mcp_env,
            root_session_id=session_id,
            cwd=cwd,
            prompt=effective_prompt,
            tier=acp_tier,
            target_native_id=target_native_id if mode == 'resume' else None,
            resume_fallback_prompt=resume_fallback_prompt,
            model=model,
            effort=effort,
            extra_dirs=extra_dirs,
            env=env,
            turn_id=turn_id,
            data_dir=paths.DATA_DIR,
            store=approvals,
            endpoint='antigravity_cli',
            ticket_ttl=perms.ttl_for('antigravity_cli'),
            on_change=on_change,
            on_session_id=_on_agy_session,
            on_complete=_on_agy_complete,
            clean_prompt=clean_prompt,
            read_only=effective_read_only,
            read_only_tool_denial=read_only_tool_denial or (workflow_tool_denial if workflow_read_only else None),
            lane=concurrency.normalize_lane(lane, default=concurrency.LANE_PRIORITY),
        )

    now = time.time()
    with board.lock:
        cli_restart_resume.record_inflight_cli_turn(board, session_id, dict(checkpoint, started_at=now, turn_id=turn_id))
        antigravity_stops(board).pop(session_id, None)
        cur_task = board.sessions.get(session_id)
        if cur_task:
            cli_restart_resume.clear_previous_cli_turn_result(cur_task)
            cur_task.update(status='running', status_pending=False, needs_input=False, turn_id=turn_id,
                            prompt_at=now, turn_started_at=now, updated_at=now, last_activity_at=now)
            if model:
                cur_task['model'] = model
            if effort:
                cur_task['effort'] = effort
        _set_followup_state(board, session_id, {
            'provider': 'antigravity',
            'status': 'running',
            'error': None,
            'approval': None,
            'updated_at': now,
            'submitted_at': now,
            'client_request_id': request_id,
            'confirmation_stage': stage,
            'confirmation_pending': False,
            'original_prompt': clean_prompt,
            'model': model,
            'effort': effort,
            'image_paths': [str(p) for p in image_paths],
            'bridge': runner,
            **({'restart_resumed': True, 'suppress_outbox': True}
               if internal_worktree_task == 'deploy_restart_resume' else {}),
        })
    followup_outbox.sync_from_followup(session_id, request_id, status='running')
    runner.start()
    return runner
