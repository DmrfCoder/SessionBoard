"""The board's per-process transcript cache: its lock and revision numbers, shared by every host reader."""
from collections import OrderedDict
import threading

FORMATTED_CACHE_MAX = 256


def _transcript_lock(board):
    lock = getattr(board, 'transcript_lock', None)
    if lock is None:
        lock = board.transcript_lock = threading.RLock()
    return lock


def _formatted_cache(board):
    cache = getattr(board, '_formatted_transcript_cache', None)
    if cache is None:
        cache = board._formatted_transcript_cache = OrderedDict()
    return cache


def get_formatted_transcript(board, session_id, cache_key):
    cache = _formatted_cache(board)
    entry = cache.get(session_id)
    if entry is None or entry.get('key') != cache_key:
        return None
    cache.move_to_end(session_id)
    return entry


def put_formatted_transcript(board, session_id, cache_key, entry, max_entries=FORMATTED_CACHE_MAX):
    cache = _formatted_cache(board)
    stored = dict(entry, key=cache_key)
    cache[session_id] = stored
    cache.move_to_end(session_id)
    while len(cache) > max_entries:
        cache.popitem(last=False)
    return stored


def transcript_revision(messages, open_turn):
    """Grows with new messages, phase promotions, and when the latest turn ends."""
    finals = sum(1 for m in messages if m.get('phase') == 'final_answer')
    return len(messages) * 4 + finals * 2 + (0 if open_turn else 1)
