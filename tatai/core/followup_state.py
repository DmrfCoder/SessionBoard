"""The board's per-session follow-up state: replacing it in place, the CLI follow-ups queued until
a session is idle, and whether a follow-up runs through a CLI or ACP runner."""
import cli_turn_runner

from tatai.hosts.antigravity import acp as agy_acp


MAX_QUEUED_FOLLOWUPS = 20


def pending_cli_followups(board):
    pending = getattr(board, 'pending_cli_followups', None)
    if pending is None:
        pending = board.pending_cli_followups = {}
    return pending


def _normalize_queue_entry(entry):
    if isinstance(entry, list):
        return [item for item in entry if isinstance(item, dict)]
    if isinstance(entry, dict):
        return [entry]
    return []


def queued_followups_list(board, session_id):
    """Return the FIFO list of queued follow-up specs for `session_id` (caller holds `board.lock`)."""
    return list(_normalize_queue_entry(pending_cli_followups(board).get(session_id)))


def has_queued_followups(board, session_id):
    return bool(_normalize_queue_entry(pending_cli_followups(board).get(session_id)))


def enqueue_cli_followup(board, session_id, spec):
    """Append `spec` to the per-session FIFO queue (caller holds `board.lock`)."""
    pending = pending_cli_followups(board)
    items = _normalize_queue_entry(pending.get(session_id))
    items.append(spec)
    pending[session_id] = items
    return list(items)


def pop_next_cli_followup(board, session_id, request_id=None):
    """Pop the head (or `request_id`-matching) queued spec; removes empty key (caller holds `board.lock`)."""
    pending = pending_cli_followups(board)
    items = _normalize_queue_entry(pending.get(session_id))
    if not items:
        pending.pop(session_id, None)
        return None, []
    idx = 0
    if request_id is not None:
        idx = next((i for i, item in enumerate(items) if item.get('request_id') == request_id), -1)
        if idx < 0:
            return None, list(items)
    popped = items.pop(idx)
    if items:
        pending[session_id] = items
    else:
        pending.pop(session_id, None)
    return popped, list(items)


def remove_queued_cli_followup(board, session_id, request_id=None):
    """Remove a queued spec by `request_id` (or head if None) (caller holds `board.lock`)."""
    return pop_next_cli_followup(board, session_id, request_id=request_id)


def update_queued_cli_followup(board, session_id, request_id, updater):
    """Mutate a queued spec matching `request_id` in place via `updater(spec)` (caller holds `board.lock`)."""
    pending = pending_cli_followups(board)
    items = _normalize_queue_entry(pending.get(session_id))
    for item in items:
        if item.get('request_id') == request_id:
            updater(item)
            pending[session_id] = items
            return item
    return None


def promote_queued_cli_followup(board, session_id, request_id):
    """Move the queued spec matching `request_id` to index 0 (caller holds `board.lock`)."""
    pending = pending_cli_followups(board)
    items = _normalize_queue_entry(pending.get(session_id))
    idx = next((i for i, item in enumerate(items) if item.get('request_id') == request_id), -1)
    if idx < 0:
        return None
    target = items.pop(idx)
    items.insert(0, target)
    pending[session_id] = items
    return target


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
