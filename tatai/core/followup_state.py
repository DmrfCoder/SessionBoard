"""The board's per-session follow-up state: replacing it in place, the CLI follow-ups queued until
a session is idle, and whether a follow-up runs through a CLI or ACP runner."""
import cli_turn_runner

from tatai.hosts.antigravity import acp as agy_acp


def pending_cli_followups(board):
    pending = getattr(board, 'pending_cli_followups', None)
    if pending is None:
        pending = board.pending_cli_followups = {}
    return pending


def _is_cli_runner(obj):
    if obj is None:
        return False
    acp_cls = agy_acp.AcpTurnRunner
    if isinstance(acp_cls, type) and isinstance(obj, acp_cls):
        return True
    cls = cli_turn_runner.CliTurnRunner
    return isinstance(obj, cls) if isinstance(cls, type) else callable(getattr(obj, 'interrupt', None))


def _set_followup_state(board, session_id, new_state):
    existing = board.followups.get(session_id)
    if isinstance(existing, dict):
        existing.clear()
        existing.update(new_state)
    else:
        board.followups[session_id] = new_state


def _clear_settled_followup(board, session_id):
    """Clear a previously settled followup record once a newer native turn or interaction supersedes it.

    Caller must hold `board.lock`.
    """
    followups = getattr(board, 'followups', None)
    if not isinstance(followups, dict):
        return False
    state = followups.get(session_id)
    if (isinstance(state, dict)
            and state.get('status') in {'completed', 'failed', 'canceled'}
            and not state.get('confirmation_pending')):
        followups.pop(session_id, None)
        return True
    return False
