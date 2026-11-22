"""The board's per-process transcript cache: its lock and revision numbers, shared by every host reader."""
import threading


def _transcript_lock(board):
    lock = getattr(board, 'transcript_lock', None)
    if lock is None:
        lock = board.transcript_lock = threading.RLock()
    return lock


def transcript_revision(messages, open_turn):
    """Grows with new messages and also when the latest turn ends, which settles its final answer."""
    return len(messages) * 2 + (0 if open_turn else 1)
