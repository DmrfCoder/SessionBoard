"""Board follow-up turns on Claude sessions: one `claude -p` process per turn that resumes or forks
the session, records the fork as a CLI continuation and hands its summary back to the App session."""
import time
import uuid
from functools import partial

import claude_sessions
import cli_continuations
import cli_turn_runner
from confirmation_gate import bind_board_turn
import followup_outbox

from tatai.core.uploads import readable_upload_paths
from tatai import paths
from tatai.core import cli_restart_resume
from tatai.core.approvals.policy import ASK as TIER_ASK, TURBO as TIER_TURBO
from tatai.core.followup_state import _set_followup_state
from tatai.core.permissions import board_approvals, board_permissions, effective_endpoint, effective_tier, is_team_worker_session
from tatai.core.transcript_cache import _transcript_lock
from tatai.hosts.claude.state import claude_stops, claude_waits
from tatai.hosts.claude.transcript import _sync_claude_file_entry


def launch_claude_followup(board, session_id, *, clean_prompt, cwd, effort, image_paths, model, native, prompt,
                           read_only, request_id, stage, task, guest_tool_policy=None, workflow_read_only=False,
                           read_only_shell=False, read_only_tool_denial=None,
                           read_only_shell_denied_message=None, internal_worktree_task=None,
                           restart_recovery_attempts=None, restart_parent_request_id=None, orchestration_mcp_env=None):
    """Start a board follow-up turn on a Claude session with `claude -p` (Turbo)."""
    turn_id = f'claude-cli-{request_id[:16]}'
    checkpoint = cli_restart_resume.prepare_inflight_cli_turn(
        board, session_id, provider='claude', request_id=request_id, turn_id=turn_id,
        raw_prompt=prompt, clean_prompt=clean_prompt, cwd=cwd, model=model, effort=effort,
        image_paths=image_paths, read_only=read_only, workflow_read_only=workflow_read_only,
        stage=stage, guest_tool_policy=guest_tool_policy, internal_worktree_task=internal_worktree_task,
        _restart_recovery_attempts=restart_recovery_attempts, _restart_parent_request_id=restart_parent_request_id,
    )
    with board.lock:
        hints = dict(getattr(board, 'claude_transcripts', {}))
    root_path = claude_sessions.find_transcript(native, hints.get(session_id)) if native else None
    with _transcript_lock(board):
        root_entry = _sync_claude_file_entry(board, f'claude:{session_id}:root', root_path) if root_path else None
        current_app_count = len(root_entry['items']) if root_entry else 0
    cont = cli_continuations.get(session_id)
    effective_prompt = prompt
    if task.get('created_by_board') and not task.get('desktop_local_id') and not (cont and cont.get('active_cli_id')):
        mode = 'resume' if (root_path and root_path.is_file()) else 'new'
        source_native_id = None
        target_native_id = native
        is_app_continuation = False
    elif cont and cont.get('active_cli_id') and current_app_count <= cont.get('synced_app_count', 0):
        mode = 'resume'
        source_native_id = None
        target_native_id = cont['active_cli_id']
        is_app_continuation = True
    else:
        new_cli_id = str(uuid.uuid4())
        if cont:
            unsynced = cli_continuations.consume_unsynced_for_app(session_id)
            if unsynced:
                effective_prompt = cli_continuations.wrap_with_handoff(unsynced['system_message'], effective_prompt)
        if root_path is not None and root_path.is_file():
            mode = 'fork'
            source_native_id = native
            target_native_id = new_cli_id
            cli_continuations.bind_child(
                session_id,
                'claude',
                new_cli_id,
                fork_msg_count=current_app_count,
                app_anchor_count=current_app_count,
                mode='fork',
                cwd=cwd,
            )
        else:
            mode = 'new'
            source_native_id = None
            target_native_id = new_cli_id
            cli_continuations.bind_child(
                session_id,
                'claude',
                new_cli_id,
                fork_msg_count=0,
                app_anchor_count=current_app_count,
                mode='new',
                cwd=cwd,
            )
        is_app_continuation = True

    perms = board_permissions(board)
    approvals = board_approvals(board)
    endpoint = effective_endpoint(board, session_id, task=task)
    tier = effective_tier(board, session_id, task=task, endpoint=endpoint)
    effective_read_only = bool(read_only) or guest_tool_policy == 'readonly'
    # Team read-only roles: vetted read-only Bash via stdio permission control (see cli_turn_runner).
    read_only_shell = bool(read_only_shell) and effective_read_only and not workflow_read_only
    if workflow_read_only or read_only_shell or guest_tool_policy in ('readonly', 'owner_approval'):
        tier = TIER_ASK
        use_stdio = True
        allowed_rules = ()
    else:
        # Board sessions keep the control channel so AskUserQuestion stays available and shows as a
        # question card (Turbo still auto-allows tools). Team workers run unattended as before.
        use_stdio = (tier != TIER_TURBO) or perms.configured or not is_team_worker_session(session_id)
        allowed_rules = cli_turn_runner.claude_settings_allow_rules(
            approvals.rules,
            session_id,
            endpoint=endpoint,
            cwd=cwd,
        )
    cmd = cli_turn_runner.build_claude_command(
        cwd,
        effective_prompt,
        mode=mode,
        target_native_id=target_native_id,
        source_native_id=source_native_id,
        model=model,
        effort=effort,
        read_only=effective_read_only,
        readable=readable_upload_paths(image_paths),
        upload_dirs=[paths.UPLOADS_DIR / session_id],
        usage_path=paths.CLAUDE_USAGE_PATH,
        permission_tier=tier,
        stdio_control=use_stdio,
        allowed_rules=allowed_rules,
        workflow_read_only=workflow_read_only,
        read_only_shell=read_only_shell,
        deny_subagents=is_team_worker_session(session_id),
        orchestration_mcp_env=orchestration_mcp_env,
    )
    if stage == 'restating':
        bind_board_turn(session_id, turn_id)

    def _on_claude_complete(active_runner):
        if not is_app_continuation or stage == 'restating':
            return
        summary = active_runner.latest_text
        if not summary and active_runner.native_session_id:
            cp = claude_sessions.find_transcript(active_runner.native_session_id)
            if cp:
                citems, _ = claude_sessions.read_messages(cp, 0)
                for m in reversed(citems):
                    if m.get('role') == 'assistant' and m.get('text'):
                        summary = m['text']
                        break
        cli_continuations.record_completed_cli_turn(
            session_id,
            'claude',
            prompt=clean_prompt,
            summary=summary,
            cli_id=active_runner.native_session_id,
        )

    def workflow_tool_denial(sid, native_id, tool_name, tool_input):
        from tatai.core.hook_bridge import runner_read_only_denial
        return runner_read_only_denial(board, sid, 'claude', native_id or native, tool_name, tool_input)

    runner = cli_turn_runner.CliTurnRunner(
        'claude',
        root_session_id=session_id,
        cwd=cwd,
        command=cmd,
        env=cli_turn_runner.clean_cli_env(provider='claude', root_session_id=session_id,
                                         data_dir=paths.DATA_DIR, port=paths.PORT),
        target_native_id=target_native_id,
        clean_prompt=clean_prompt,
        read_only=effective_read_only,
        read_only_tool_denial=read_only_tool_denial or (workflow_tool_denial if workflow_read_only else None),
        read_only_shell=read_only_shell,
        read_only_shell_denied_message=read_only_shell_denied_message,
        turn_id=turn_id,
        data_dir=paths.DATA_DIR,
        on_change=partial(board.update_followup, _cli_request_id=request_id),
        on_complete=_on_claude_complete,
        on_spawn=partial(cli_restart_resume.record_inflight_cli_process, board, session_id, request_id),
        prompt=effective_prompt if use_stdio else None,
        permission_tier=tier,
        stdio_control=use_stdio,
        approval_store=approvals,
        endpoint=endpoint,
        question_waits=claude_waits(board),
        workspace_roots=[cwd] if cwd else (),
        ticket_ttl=perms.ttl_for(endpoint),
    )
    now = time.time()
    with board.lock:
        cli_restart_resume.record_inflight_cli_turn(board, session_id, dict(checkpoint, started_at=now))
        claude_stops(board).pop(session_id, None)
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
            'provider': 'claude',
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


# Board CLI turns live only as runner objects inside this server process: a turn that started before
# this process booted has no runner and no `claude -p` any more (the board or the Mac restarted).
SERVER_BOOTED_AT = time.time()
ORPHANED_TURN_ERROR = '这一轮的后台进程已不在（看板或电脑重启过），没有完成；需要的话请重新发送。'


def end_orphaned_cli_turns(board, *, session_id=None, now=None):
    """End board CLI turns whose runner was lost in a restart, so stops and queued messages can proceed."""
    from tatai.core.followup_state import _is_cli_runner
    from tatai.core.observed import persist_observed

    now = time.time() if now is None else now
    ended = []
    with board.lock:
        for sid, task in list(board.sessions.items()):
            if session_id is not None and sid != session_id:
                continue
            if cli_restart_resume.has_pending_cli_restart_resume(board, sid):
                continue
            turn = str(task.get('turn_id') or '')
            if task.get('provider') != 'claude' or task.get('status') != 'running' or not turn.startswith('claude-cli-'):
                continue
            followup = board.followups.get(sid)
            if isinstance(followup, dict) and _is_cli_runner(followup.get('bridge')):
                continue
            started = task.get('turn_started_at') or task.get('prompt_at') or task.get('last_activity_at') or 0
            if not isinstance(started, (int, float)) or started >= SERVER_BOOTED_AT:
                continue  # started by this process: its runner is tracked elsewhere, leave it alone
            task.pop('turn_started_at', None)
            task.update(status='completed', status_pending=False, needs_input=False, updated_at=now,
                        last_event='orphaned_cli_turn', last_error=ORPHANED_TURN_ERROR)
            claude_stops(board).pop(sid, None)
            ended.append((sid, turn[len('claude-cli-'):]))
    for sid, request_prefix in ended:
        for item in followup_outbox.list_unlanded(sid):
            request_id = item.get('requestId') or ''
            if request_prefix and request_id[:16] == request_prefix:
                followup_outbox.sync_from_followup(sid, request_id, status='failed', error=ORPHANED_TURN_ERROR)
    if ended:
        persist_observed(board)
    return [sid for sid, _ in ended]
