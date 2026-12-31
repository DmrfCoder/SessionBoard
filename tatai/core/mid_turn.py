"""Capability checks for delivering a follow-up to a running host turn."""
from app_server_bridge import AppServerBridge

from tatai.core.transcripts import is_worktree_conflict_request
from tatai.hosts.antigravity.state import effective_antigravity_transport
from tatai.hosts.origins import ENDPOINT_PROVIDER


def _effective_mid_turn_provider(task):
    provider = task.get('provider')
    if isinstance(provider, str):
        provider = provider.strip()
        if provider:
            return provider
    elif provider is not None:
        return provider
    endpoint = task.get('endpoint')
    if endpoint == 'codex_cli':
        return ENDPOINT_PROVIDER.get(endpoint)
    return None


def codex_supports_mid_turn_followup(board, session_id) -> bool:
    state = (getattr(board, 'followups', {}).get(session_id) or {})
    bridge = state.get('bridge')
    return (
        state.get('status') == 'running'
        and not state.get('confirmation_pending')
        and not state.get('waiting_on_approval')
        and isinstance(bridge, AppServerBridge)
        and bridge.can_steer()
    )


def session_followup_wait_reason(board, session_id, task, state):
    """Check existing host wait state without starting a bridge or reading a transcript."""
    bridge = state.get('bridge')
    bridge_approvals = getattr(bridge, '_open_approvals', None)
    bridge_question = getattr(bridge, '_pending_question', None)
    if (
        state.get('confirmation_pending')
        or state.get('waiting_on_approval')
        or state.get('status') == 'needs_approval'
        or task.get('needs_approval')
        or getattr(bridge, 'waiting_on_approval', False) is True
        or (isinstance(bridge_approvals, dict) and bridge_approvals)
    ):
        return 'approval'
    provider = task.get('provider')
    waits = getattr(board, provider + '_waits', None) if provider in {'antigravity', 'claude'} else None
    if waits is not None and waits.pending(session_id, 'permission'):
        return 'approval'
    if (
        task.get('needs_input')
        or task.get('desktop_awaiting_question')
        or (isinstance(bridge_question, dict) and bridge_question.get('kind') == 'blocking')
        or (waits is not None and waits.pending(session_id, 'question'))
    ):
        return 'question'
    return None


def antigravity_supports_mid_turn_followup(
    board, session_id, *, task=None, antigravity_mode=None, transcript_path=None, bridge_ready=None,
) -> bool:
    """Use preflight values when the caller already holds the board lock."""
    if task is None:
        task = getattr(board, 'sessions', {}).get(session_id) or {}
    if (
        task.get('provider') != 'antigravity'
        or task.get('status') != 'running'
        or task.get('worker_status') in {'completed', 'failed', 'stopped'}
        or task.get('last_event') == 'board_stopped'
        or task.get('stop_requested')
        or task.get('endpoint') == 'antigravity_cli'
        or task.get('sub_origin') == 'ide'
        or session_id in getattr(board, 'antigravity_stop_requests', {})
    ):
        return False

    state = getattr(board, 'followups', {}).get(session_id) or {}
    status = state.get('status')
    if session_followup_wait_reason(board, session_id, task, state) or status in {'starting', 'waiting_relay'}:
        return False
    if status == 'running' and state.get('transport') != 'app_sidecar':
        return False
    if bridge_ready is False:
        return False

    lock = getattr(board, 'lock', None)
    is_locked = getattr(lock, '_is_owned', None) or getattr(lock, 'locked', None)
    locked = bool(is_locked and is_locked())
    mode = antigravity_mode
    if locked and mode not in {'app', 'cli'}:
        mode = task.get('effective_transport')
        if mode not in {'app', 'cli'}:
            return False
    if effective_antigravity_transport(
        task,
        transcript_hint=transcript_path or getattr(board, 'antigravity_transcripts', {}).get(session_id),
        lookup_transcript=False,
        global_mode=mode,
    ) != 'app':
        return False
    if bridge_ready is not None:
        return bool(bridge_ready)

    from tatai.hosts.antigravity.app import antigravity_mid_turn_bridge_ready

    return antigravity_mid_turn_bridge_ready(board, probe_direct=not locked)


def claude_supports_mid_turn_followup(board, session_id, *, task=None) -> bool:
    return False


def single_session_supports_mid_turn_followup(
    board, session_id, *, task=None, antigravity_mode=None, transcript_path=None, antigravity_bridge_ready=None,
) -> bool:
    if task is None:
        task = getattr(board, 'sessions', {}).get(session_id) or {}
    if task.get('needs_approval') or task.get('needs_input') or task.get('desktop_awaiting_question'):
        return False
    provider = _effective_mid_turn_provider(task)
    if provider == 'codex':
        return not task.get('stop_requested') and codex_supports_mid_turn_followup(board, session_id)
    if provider == 'antigravity':
        return antigravity_supports_mid_turn_followup(
            board, session_id, task=task, antigravity_mode=antigravity_mode,
            transcript_path=transcript_path, bridge_ready=antigravity_bridge_ready,
        )
    if provider == 'claude':
        return claude_supports_mid_turn_followup(board, session_id, task=task)
    return False


def session_supports_mid_turn_followup(
    board, session_id, *, task=None, team_info=None, antigravity_mode=None,
    transcript_path=None, antigravity_bridge_ready=None, single_targets=None, active_team_runs=None,
) -> bool:
    from tatai.core import team_orchestrator, teams

    task_missing = task is None
    sessions = getattr(board, 'sessions', {})
    if task_missing:
        task = sessions.get(session_id) or {}
    if task.get('worktree_conflict_running') is True:
        return False
    is_team = (
        (isinstance(team_info, dict) and (team_info.get('state') or {}).get('enabled', True))
        or isinstance(task.get('team'), dict)
        or (session_id in active_team_runs if active_team_runs is not None
            else team_orchestrator.is_team_run_active(session_id))
    )
    target_sid = session_id if is_team else (
        (single_targets.get(session_id) or session_id) if single_targets is not None
        else (teams.resolve_single_model_target(session_id) or session_id)
    )
    if task_missing and target_sid != session_id:
        task = sessions.get(target_sid) or {}
        if task.get('worktree_conflict_running') is True:
            return False
    state = getattr(board, 'followups', {}).get(target_sid) or {}
    if not is_team and task.get('status') != 'running' and state.get('status') != 'running':
        return False
    if session_followup_wait_reason(board, target_sid, task, state):
        return False
    if is_team:
        capability = getattr(team_orchestrator, 'team_mid_turn_capability', None)
        return bool(callable(capability) and capability(
            board, session_id, team_info=team_info, antigravity_mode=antigravity_mode,
            antigravity_bridge_ready=antigravity_bridge_ready,
        ))
    if (state.get('status') in {'starting', 'waiting_relay', 'running', 'needs_approval'}
            and is_worktree_conflict_request({'request_id': state.get('client_request_id')})):
        return False
    return single_session_supports_mid_turn_followup(
        board, target_sid,
        task=task, antigravity_mode=antigravity_mode,
        transcript_path=transcript_path, antigravity_bridge_ready=antigravity_bridge_ready,
    )
