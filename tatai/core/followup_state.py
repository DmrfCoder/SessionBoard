"""The board's per-session follow-up state: replacing it in place, the CLI follow-ups queued until
a session is idle, and whether a follow-up runs through a Turbo CLI runner."""
import cli_turn_runner


def pending_cli_followups(board):
    pending = getattr(board, 'pending_cli_followups', None)
    if pending is None:
        pending = board.pending_cli_followups = {}
    return pending


def _is_cli_runner(obj):
    if obj is None:
        return False
    cls = cli_turn_runner.CliTurnRunner
    return isinstance(obj, cls) if isinstance(cls, type) else callable(getattr(obj, 'interrupt', None))


def _set_followup_state(board, session_id, new_state):
    existing = board.followups.get(session_id)
    if isinstance(existing, dict):
        existing.clear()
        existing.update(new_state)
    else:
        board.followups[session_id] = new_state
