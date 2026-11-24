"""The board's per-process transcript cache: its lock and revision numbers, shared by every host reader."""
import threading


def _transcript_lock(board):
    lock = getattr(board, 'transcript_lock', None)
    if lock is None:
        lock = board.transcript_lock = threading.RLock()
    return lock


def transcript_revision(messages, open_turn):
    """Grows with new messages, phase promotions, and when the latest turn ends."""
    finals = sum(1 for m in messages if m.get('phase') == 'final_answer')
    return len(messages) * 4 + finals * 2 + (0 if open_turn else 1)
