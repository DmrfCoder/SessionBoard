"""Board follow-up turns on Antigravity sessions over the Turbo CLI: one `agy -p` process per turn that
resumes a CLI conversation or hands an App conversation over to a new one, with the App's new messages
passed along as a handoff."""
import time

import antigravity_sessions
import cli_continuations
import cli_turn_runner
from confirmation_gate import bind_board_turn
import followup_outbox
import session_hosts

from tatai import paths
from tatai.core.followup_state import _set_followup_state
from tatai.core.transcript_cache import _transcript_lock
from tatai.hosts.antigravity.state import antigravity_stops
from tatai.hosts.antigravity.transcript import _read_antigravity_file_items
from tatai.hosts.origins import resolve_session_origin


def launch_antigravity_followup(board, session_id, *, clean_prompt, cwd, effort, image_paths, model, native, prompt, read_only, request_id, stage, task):
    """Start a board follow-up turn on an Antigravity session with `agy -p` (Turbo CLI)."""
    with board.lock:
        hints = dict(getattr(board, 'antigravity_transcripts', {}))
    root_path = antigravity_sessions.find_transcript(native, hints.get(session_id)) if native else None
    resolved_origin = resolve_session_origin(task, transcript_path=root_path)
    is_cli_root = resolved_origin['endpoint'] == 'antigravity_cli'
    cont = cli_continuations.get(session_id)
    extra_dirs = [paths.UPLOADS_DIR / session_id] if image_paths or (paths.UPLOADS_DIR / session_id).is_dir() else []
    if is_cli_root and not (cont and cont.get('active_cli_id')):
        mode = 'resume'
        target_native_id = native
        effective_prompt = prompt
        is_app_continuation = False
        app_anchor = 0
    else:
        is_app_continuation = True
        with _transcript_lock(board):
            root_items = _read_antigravity_file_items(board, f'agy:{session_id}:root', root_path) if root_path else []
        current_app_count = len(root_items)
        app_anchor = current_app_count
        root_rendered = antigravity_sessions.with_phases(
            [{'role': x['role'], 'text': x['text'], 'tool_only': x.get('tool_only', False)} for x in root_items],
            False,
        )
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
    turn_id = f'agy-cli-{request_id[:16]}'
    if read_only:
        bind_board_turn(session_id, turn_id)

    def _on_agy_session(child_native_id, _runner):
        if is_app_continuation and child_native_id and child_native_id != native:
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
        if not is_app_continuation or active_runner.read_only:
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

    runner = cli_turn_runner.CliTurnRunner(
        'antigravity',
        root_session_id=session_id,
        cwd=cwd,
        command=cmd,
        env=cli_turn_runner.clean_cli_env(root_session_id=session_id, data_dir=paths.DATA_DIR, port=paths.PORT),
        target_native_id=target_native_id,
        clean_prompt=clean_prompt,
        read_only=read_only,
        turn_id=turn_id,
        data_dir=paths.DATA_DIR,
        on_change=board.update_followup,
        on_session_id=_on_agy_session,
        on_complete=_on_agy_complete,
    )
    now = time.time()
    with board.lock:
        antigravity_stops(board).pop(session_id, None)
        cur_task = board.sessions.get(session_id)
        if cur_task:
            if cur_task.get('last_event') == 'board_stopped':
                cur_task.pop('last_event', None)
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
        })
    followup_outbox.sync_from_followup(session_id, request_id, status='running')
    runner.start()
    return runner
