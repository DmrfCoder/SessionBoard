"""Board follow-up turns on Codex sessions: run through the official app-server, continuing the App
task itself or its board fork, and recording the fork as a CLI continuation of the App task."""
import time
from functools import partial

from app_server_bridge import AppServerBridge
from tatai.core import concurrency
import cli_continuations
import followup_outbox

from tatai import paths
from tatai.core import cli_restart_resume
from tatai.core.approvals.policy import ASK as TIER_ASK
from tatai.core.followup_state import _set_followup_state
from tatai.core.permissions import board_approvals, board_permissions, effective_endpoint, effective_tier
from tatai.core.prompts import editable_prompt
from tatai.core.transcript_cache import _transcript_lock
from tatai.hosts.codex.transcript import _find_codex_rollout, _sync_codex_file_entry


def launch_codex_followup(board, session_id, *, clean_prompt, cwd, effort, image_paths, model, prompt,
                          read_only, request_id, stage, guest_tool_policy=None, workflow_read_only=False,
                          internal_worktree_task=None, restart_recovery_attempts=None, restart_parent_request_id=None,
                          model_provider=None, codex_profile=None, enable_browser_mcp=False, orchestration_mcp_env=None, lane=concurrency.LANE_WORKER):
    """Start a board follow-up turn through Codex App Server."""
    channel_options = {key: value for key, value in (
        ('model_provider', model_provider), ('codex_profile', codex_profile),
    ) if value}
    checkpoint = cli_restart_resume.prepare_inflight_cli_turn(
        board, session_id, provider='codex', request_id=request_id,
        raw_prompt=prompt, clean_prompt=clean_prompt, cwd=cwd, model=model, effort=effort,
        image_paths=image_paths, read_only=read_only, workflow_read_only=workflow_read_only,
        stage=stage, guest_tool_policy=guest_tool_policy, internal_worktree_task=internal_worktree_task,
        _restart_recovery_attempts=restart_recovery_attempts, _restart_parent_request_id=restart_parent_request_id,
        **channel_options,
    )
    root_path = _find_codex_rollout(board, session_id)
    with _transcript_lock(board):
        root_entry = _sync_codex_file_entry(board, f'codex:{session_id}:root', root_path) if root_path else None
        current_app_count = len(root_entry['items']) if root_entry else 0
    cont = cli_continuations.get(session_id)
    effective_prompt = prompt
    if cont and cont.get('active_cli_id'):
        if current_app_count > cont.get('synced_app_count', 0):
            target_thread_id = session_id
            fork_base_count = current_app_count
            unsynced = cli_continuations.consume_unsynced_for_app(session_id)
            if unsynced:
                effective_prompt = cli_continuations.wrap_with_handoff(unsynced['system_message'], effective_prompt)
        else:
            target_thread_id = cont['active_cli_id']
            child_path = _find_codex_rollout(board, target_thread_id)
            with _transcript_lock(board):
                child_entry = _sync_codex_file_entry(board, f'codex:{target_thread_id}', child_path) if child_path else None
                fork_base_count = len(child_entry['items']) if child_entry else 0
    else:
        target_thread_id = session_id
        fork_base_count = current_app_count

    def _on_codex_fork(forked_id):
        cli_continuations.bind_child(
            session_id,
            'codex',
            forked_id,
            fork_msg_count=fork_base_count,
            app_anchor_count=current_app_count,
            mode='fork',
            cwd=cwd,
        )

    def _on_codex_complete(active_bridge):
        with board.lock:
            fstate = board.followups.get(session_id) or {}
            if fstate.get('bridge') is active_bridge:
                steered_ids = tuple(fstate.get('steered_request_ids') or ())
                steered_prompts = tuple(fstate.get('steered_prompts') or ())
            else:
                steered_ids = steered_prompts = ()
        for steered_id in steered_ids:
            followup_outbox.sync_from_followup(session_id, steered_id, status='completed')
        if stage == 'restating':
            return
        if active_bridge.task_id != session_id:
            # The bridge records the text before waking the HTTP thread, so this also
            # covers a completion arriving before that thread updates the follow-up state.
            if active_bridge.steered_prompts:
                steered_prompts = tuple(editable_prompt(text) or '（查看图片）' for text in active_bridge.steered_prompts)
            handoff_prompt = '\n\n'.join((clean_prompt, *steered_prompts)) if steered_prompts else clean_prompt
            cli_continuations.record_completed_cli_turn(
                session_id,
                'codex',
                prompt=handoff_prompt,
                summary=active_bridge.latest_agent_text,
                cli_id=active_bridge.task_id,
            )
        else:
            latest_path = _find_codex_rollout(board, session_id)
            with _transcript_lock(board):
                latest_entry = _sync_codex_file_entry(board, f'codex:{session_id}:root', latest_path) if latest_path else None
                new_count = len(latest_entry['items']) if latest_entry else current_app_count
            cli_continuations.advance_synced_app_count(session_id, 'codex', new_count)

    perms = board_permissions(board)
    approvals = board_approvals(board)
    endpoint = effective_endpoint(board, session_id)
    tier = effective_tier(board, session_id, endpoint=endpoint)
    effective_read_only = bool(read_only) or guest_tool_policy == 'readonly'
    if guest_tool_policy == 'owner_approval':
        tier = TIER_ASK

    bridge = AppServerBridge(
        target_thread_id,
        effective_prompt,
        partial(board.update_followup, _cli_request_id=request_id),
        paths.DATA_DIR / 'companion.log',
        model=model,
        effort=effort,
        lane=lane,
        root_session_id=session_id,
        read_only=effective_read_only,
        cwd=cwd,
        on_fork=_on_codex_fork,
        on_complete=_on_codex_complete,
        clean_prompt=clean_prompt,
        permission_tier=tier,
        approval_store=approvals,
        endpoint=endpoint,
        ticket_ttl=perms.ttl_for(endpoint),
        workspace_roots=[cwd] if cwd else (),
        enable_browser_mcp=bool(enable_browser_mcp),
        orchestration_mcp_env=orchestration_mcp_env,
        **channel_options,
    )
    now = time.time()
    with board.lock:
        cli_restart_resume.record_inflight_cli_turn(board, session_id, dict(checkpoint, started_at=now))
        cur_task = board.sessions.get(session_id)
        if cur_task:
            cli_restart_resume.clear_previous_cli_turn_result(cur_task)
            cur_task.update(status='running', status_pending=False, prompt_at=now, turn_started_at=now, updated_at=now, last_activity_at=now)
            if model:
                cur_task['model'] = model
            if effort:
                cur_task['effort'] = effort
        _set_followup_state(board, session_id, {
            'provider': 'codex',
            'status': 'starting',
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
            'bridge': bridge,
            **channel_options,
            **({'restart_resumed': True, 'suppress_outbox': True}
               if internal_worktree_task == 'deploy_restart_resume' else {}),
        })
    followup_outbox.sync_from_followup(session_id, request_id, status='starting')
    bridge.start()
    return bridge
