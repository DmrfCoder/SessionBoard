"""The board's per-process transcript cache: its lock and revision numbers, shared by every host reader."""
from collections import OrderedDict
from pathlib import Path
import threading
from weakref import WeakValueDictionary

FORMATTED_CACHE_MAX = 256
_lock_setup = threading.Lock()


def _transcript_lock(board):
    lock = getattr(board, 'transcript_lock', None)
    if lock is None:
        with _lock_setup:
            lock = getattr(board, 'transcript_lock', None)
            if lock is None:
                lock = board.transcript_lock = threading.RLock()
    return lock


def _session_transcript_lock(board, session_id, *, team=False):
    # Teams can read a worker's raw transcript (including their own root).
    # Only raw or team reads of the same session serialize with one another.
    with _transcript_lock(board):
        locks = getattr(board, '_session_transcript_locks', None)
        if locks is None:
            locks = board._session_transcript_locks = WeakValueDictionary()
        key = (session_id, team)
        lock = locks.get(key)
        if lock is None:
            lock = locks[key] = threading.RLock()
        return lock


def transcript_file_stamp(path):
    """File identity as well as size, so same-size edits invalidate the cache."""
    stat = Path(path).stat()
    return (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)


def transcript_file_replaced(previous, current, offset):
    return current[2] < offset or (
        previous is not None and (
            previous[:2] != current[:2]
            or (previous[2] == current[2] and previous != current)
        )
    )


def transcript_metrics_version(task):
    usage = task.get('last_turn_usage')
    return (task.get('turn_started_at'), task.get('prompt_at'), task.get('last_turn_duration_ms'),
            task.get('last_turn_tokens'), tuple(sorted(usage.items())) if isinstance(usage, dict) else ())


def transcript_file_cache(board, name):
    with _transcript_lock(board):
        cache = getattr(board, name, None)
        if cache is None:
            cache = {}
            setattr(board, name, cache)
        return cache


def _formatted_cache(board):
    cache = getattr(board, '_formatted_transcript_cache', None)
    if cache is None:
        cache = board._formatted_transcript_cache = OrderedDict()
    return cache


def get_formatted_transcript(board, session_id, cache_key):
    with _transcript_lock(board):
        cache = _formatted_cache(board)
        entry = cache.get(session_id)
        if entry is None or entry.get('key') != cache_key:
            return None
        cache.move_to_end(session_id)
        return entry


def put_formatted_transcript(board, session_id, cache_key, entry, max_entries=FORMATTED_CACHE_MAX):
    stored = dict(entry, key=cache_key)
    with _transcript_lock(board):
        cache = _formatted_cache(board)
        cache[session_id] = stored
        cache.move_to_end(session_id)
        while len(cache) > max_entries:
            cache.popitem(last=False)
    return stored


def get_transcript_snapshot(board, namespace, session_id, stamp):
    if stamp is None:
        return None
    return get_formatted_transcript(board, (namespace, session_id), stamp)


def put_transcript_snapshot(board, namespace, session_id, stamp, result, **extra):
    return put_formatted_transcript(board, (namespace, session_id), stamp, {
        'stamp': stamp,
        'revision': result['revision'],
        'message_count': len(result['messages']),
        'result': result,
        **extra,
    })


def publish_transcript_images(board, session_id, path, messages, images):
    with _transcript_lock(board):
        board.transcripts[session_id] = {
            'path': path, 'offset': 0, 'messages': messages, 'images': images,
        }


def transcript_revision(messages, open_turn):
    """Grows with new messages, phase promotions, and when the latest turn ends."""
    finals = sum(1 for m in messages if m.get('phase') == 'final_answer')
    return len(messages) * 4 + finals * 2 + (0 if open_turn else 1)
