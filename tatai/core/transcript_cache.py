"""The board's per-process transcript cache: its lock and revision numbers, shared by every host reader."""
from collections import OrderedDict
from collections.abc import MutableMapping
from contextlib import contextmanager
import os
import sys
import threading
import time
from weakref import WeakValueDictionary, ref

RAW_FILE_CACHE_MAX_ENTRIES = 48
RAW_FILE_CACHE_MAX_BYTES = 64 * 1024 * 1024
RAW_FILE_CACHE_IDLE_TTL = 600.0
FORMATTED_CACHE_MAX = 160
FORMATTED_CACHE_MAX_BYTES = 128 * 1024 * 1024
IMAGE_CACHE_MAX_ENTRIES = 48
IMAGE_CACHE_MAX_BYTES = 32 * 1024 * 1024
TRANSCRIPT_READ_BLOCK_BYTES = 1024 * 1024

_lock_setup = threading.Lock()
_image_reads = threading.local()
_MISSING = object()


_CONTAINER_TYPES = frozenset((dict, list, tuple, set, frozenset))
_ROW_LIST_NAMES = ('messages', 'entries', 'result', 'items')


def _estimated_bytes(key, value, limit):
    return 256 + estimate_item_bytes(value, limit - 256, key=key)


def estimate_item_bytes(value, limit, *, key=_MISSING):
    """Weigh transcript rows shallowly and retain accounting for nested payloads."""
    size = sys.getsizeof
    total = 0
    seen = set()
    pending = [value] if key is _MISSING else [key, value]
    # The common caches wrap record lists in a small envelope. Visit each
    # record in that list directly, without a stack entry per message.
    rows = []
    if type(value) is dict:
        rows = [value[name] for name in _ROW_LIST_NAMES if type(value.get(name)) is list]
        result = value.get('result')
        if type(result) is dict and type(result.get('messages')) is list:
            rows.append(result['messages'])
    for records in rows:
        if id(records) in seen:
            continue
        seen.add(id(records))
        total += size(records)
        if total > limit:
            return total
        for record in records:
            if type(record) is not dict:
                pending.append(record)
                continue
            identity = id(record)
            if identity in seen:
                continue
            seen.add(identity)
            total += size(record) + len(record) * 64
            for name, child in record.items():
                if type(name) is not str:
                    pending.append(name)
                elif len(name) > 14 or not name.isascii():
                    total += max(0, size(name) - 64)
                child_type = type(child)
                if child_type in (str, int, float, bool, bytes, bytearray, type(None)):
                    total += size(child)
                else:
                    pending.append(child)
            if total > limit:
                return total

    while pending:
        item = pending.pop()
        kind = type(item)
        if kind not in _CONTAINER_TYPES and not isinstance(item, (dict, list, tuple, set, frozenset)):
            total += size(item)
            if total > limit:
                return total
            continue
        identity = id(item)
        if identity in seen:
            continue
        seen.add(identity)
        total += size(item)
        if isinstance(item, dict):
            total += len(item) * 64
            for name in item:
                if type(name) is str:
                    if len(name) > 14 or not name.isascii():
                        total += max(0, size(name) - 64)
                else:
                    pending.append(name)
            values = item.values()
        else:
            values = item
        for child in values:
            child_type = type(child)
            if child_type in _CONTAINER_TYPES or (child_type not in (str, int, float, bool, bytes, bytearray, type(None))
                                                  and isinstance(child, (dict, list, tuple, set, frozenset))):
                pending.append(child)
            else:
                total += size(child)
            if total > limit:
                return total
    return total


class _TranscriptBudget:
    def __init__(self, max_bytes, idle_ttl):
        self.max_bytes = max_bytes
        self.idle_ttl = idle_ttl
        self.lock = threading.RLock()
        self.entries = OrderedDict()
        self.bytes = 0

    def drop(self, address):
        value, weight, _ = self.entries.pop(address)
        self.bytes -= weight
        return value

    def expire(self, now):
        while self.entries:
            oldest = next(iter(self.entries))
            if now - self.entries[oldest][2] < self.idle_ttl:
                break
            self.drop(oldest)


class BoundedTranscriptCache(MutableMapping):
    """An LRU view with an entry cap and an optionally shared byte budget."""

    def __init__(self, max_entries, max_bytes, idle_ttl=RAW_FILE_CACHE_IDLE_TTL, *, budget=None):
        self.max_entries = max_entries
        self._namespace = object()
        self._budget = budget if budget is not None else _TranscriptBudget(max_bytes, idle_ttl)

    def __getitem__(self, key):
        budget = self._budget
        address = (self._namespace, key)
        with budget.lock:
            now = time.monotonic()
            budget.expire(now)
            value, weight, _ = budget.entries[address]
            budget.entries[address] = value, weight, now
            budget.entries.move_to_end(address)
            return value

    def __setitem__(self, key, value):
        self.touch(key, value)

    def touch(self, key, value=_MISSING, *, max_entries=None, weight=None):
        """Reweigh a mutated value. A parser can also return an entry it took out of the cache."""
        if value is _MISSING:
            try:
                value = self[key]
            except KeyError:
                return
            replace = False
        else:
            replace = True
        budget = self._budget
        if type(weight) is not int or weight <= 0:
            weight = _estimated_bytes(key, value, budget.max_bytes)
        address = (self._namespace, key)
        with budget.lock:
            now = time.monotonic()
            budget.expire(now)
            existing = budget.entries.get(address)
            if not replace and (existing is None or existing[0] is not value):
                return
            if existing is not None:
                budget.drop(address)
            limit = self.max_entries if max_entries is None else min(self.max_entries, max_entries)
            if weight > budget.max_bytes or limit <= 0:
                return
            host_entries = [a for a in budget.entries if a[0] is self._namespace]
            for old in host_entries[:max(0, len(host_entries) - limit + 1)]:
                budget.drop(old)
            while budget.bytes + weight > budget.max_bytes:
                budget.drop(next(iter(budget.entries)))
            budget.entries[address] = value, weight, now
            budget.bytes += weight

    def __delitem__(self, key):
        self.pop(key)

    def pop(self, key, default=_MISSING):
        budget = self._budget
        address = (self._namespace, key)
        with budget.lock:
            budget.expire(time.monotonic())
            if default is not _MISSING and address not in budget.entries:
                return default
            return budget.drop(address)

    def clear(self):
        budget = self._budget
        with budget.lock:
            for address in list(budget.entries):
                if address[0] is self._namespace:
                    budget.drop(address)

    def items(self):
        budget = self._budget
        with budget.lock:
            budget.expire(time.monotonic())
            return tuple((key, entry[0]) for (namespace, key), entry in budget.entries.items()
                         if namespace is self._namespace)

    def __iter__(self):
        return iter(tuple(key for key, _ in self.items()))

    def __len__(self):
        return self.stats()['entries']

    def stats(self):
        budget = self._budget
        with budget.lock:
            budget.expire(time.monotonic())
            weights = [entry[1] for (namespace, _), entry in budget.entries.items()
                       if namespace is self._namespace]
            return {'entries': len(weights), 'bytes': sum(weights)}


class _ImageEntry(dict):
    """Weak-referenceable file locations for the published image URLs."""


class _ImageCache(BoundedTranscriptCache):
    def __init__(self, board):
        super().__init__(IMAGE_CACHE_MAX_ENTRIES, IMAGE_CACHE_MAX_BYTES,
                         RAW_FILE_CACHE_IDLE_TTL)
        self._board_id = id(board)

    def __getitem__(self, key):
        active = getattr(_image_reads, 'entries', {})
        address = (self._board_id, key)
        try:
            entry = super().__getitem__(key)
        except KeyError:
            entry = active.get(address)
            if entry is None:
                raise
        if address in active:
            active[address] = entry
        return entry


def _transcript_lock(board):
    lock = vars(board).get('transcript_lock')
    if lock is None:
        with _lock_setup:
            lock = vars(board).get('transcript_lock')
            if lock is None:
                lock = board.transcript_lock = threading.RLock()
    return lock


@contextmanager
def _session_transcript_lock(board, session_id, *, team=False):
    # Teams can read a worker's raw transcript (including their own root).
    # Only raw or team reads of the same session serialize with one another.
    with _transcript_lock(board):
        locks = vars(board).get('_session_transcript_locks')
        if locks is None:
            locks = board._session_transcript_locks = WeakValueDictionary()
        key = (session_id, team)
        lock = locks.get(key)
        if lock is None:
            lock = locks[key] = threading.RLock()
    with lock:
        active = getattr(_image_reads, 'entries', None)
        if active is None:
            active = _image_reads.entries = {}
        address = (id(board), session_id)
        if team or address in active:
            yield
            return
        # An image handler holds this lock across the transcript read and image
        # lookup. Keep the just-published index available during that read only.
        active[address] = None
        try:
            yield
        finally:
            active.pop(address)


def iter_transcript_lines(path, offset, end, *, block_bytes=None):
    """Yield complete JSONL lines and their byte offsets, including very long lines."""
    block_bytes = TRANSCRIPT_READ_BLOCK_BYTES if block_bytes is None else block_bytes
    with path.open('rb') as stream:
        stream.seek(offset)
        remaining = end - offset
        pending = bytearray()
        while remaining > 0:
            block = stream.read(min(block_bytes, remaining))
            if not block:
                break
            remaining -= len(block)
            start = 0
            while (newline := block.find(b'\n', start)) >= 0:
                part = block[start:newline + 1]
                if pending:
                    pending.extend(part)
                    line, pending = pending, bytearray()
                else:
                    line = part
                # Preserve bytes.splitlines semantics for legacy bare CR records.
                if line.find(b'\r', 0, len(line) - 2) >= 0:
                    lines = line.splitlines(keepends=True)
                else:
                    lines = (line,)
                for raw in lines:
                    yield offset, raw
                    offset += len(raw)
                start = newline + 1
            if start < len(block):
                pending.extend(block[start:])


def transcript_file_stamp(path):
    """File identity as well as size, so same-size edits invalidate the cache."""
    stat = os.stat(path)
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
        cache = vars(board).get(name)
        if not isinstance(cache, BoundedTranscriptCache):
            budget = vars(board).get('_raw_transcript_budget')
            if budget is None:
                budget = board._raw_transcript_budget = _TranscriptBudget(
                    RAW_FILE_CACHE_MAX_BYTES, RAW_FILE_CACHE_IDLE_TTL
                )
            replacement = BoundedTranscriptCache(
                RAW_FILE_CACHE_MAX_ENTRIES, RAW_FILE_CACHE_MAX_BYTES, budget=budget
            )
            if cache is not None:
                replacement.update(cache)
            cache = replacement
            setattr(board, name, cache)
        return cache


def _formatted_cache(board):
    cache = vars(board).get('_formatted_transcript_cache')
    if not isinstance(cache, BoundedTranscriptCache):
        cache = board._formatted_transcript_cache = BoundedTranscriptCache(
            FORMATTED_CACHE_MAX, FORMATTED_CACHE_MAX_BYTES,
            RAW_FILE_CACHE_IDLE_TTL
        )
    return cache


def _image_cache(board):
    cache = vars(board).get('transcripts')
    if not isinstance(cache, _ImageCache):
        replacement = _ImageCache(board)
        if isinstance(cache, MutableMapping):
            for sid, entry in cache.items():
                replacement[sid] = _ImageEntry(path=entry['path'], offset=entry.get('offset', 0),
                                               images=entry['images'])
        cache = board.transcripts = replacement
    return cache


def get_formatted_transcript(board, session_id, cache_key=_MISSING):
    with _transcript_lock(board):
        cache = _formatted_cache(board)
        entry = cache.get(session_id)
        if entry is None or (cache_key is not _MISSING and entry.get('key') != cache_key):
            return None
        dependency = entry.get('_image_dependency')
        if dependency is not None:
            image_sid, image_ref = dependency
            images = _image_cache(board).get(image_sid)
            if images is None or images is not image_ref():
                cache.pop(session_id, None)
                return None
        return entry


def put_formatted_transcript(board, session_id, cache_key, entry, max_entries=FORMATTED_CACHE_MAX, *, weight=None):
    stored = dict(entry, key=cache_key)
    with _transcript_lock(board):
        if stored.pop('images_map', None):
            locations = _image_cache(board).get(session_id)
            if locations is None:
                return stored
            stored['_image_dependency'] = session_id, ref(locations)
        cache = _formatted_cache(board)
    cache.touch(session_id, stored, max_entries=max_entries, weight=weight)
    return stored


def get_transcript_snapshot(board, namespace, session_id, stamp):
    if stamp is None:
        return None
    return get_formatted_transcript(board, (namespace, session_id), stamp)


def put_transcript_snapshot(board, namespace, session_id, stamp, result, *, weight=None, **extra):
    if namespace == 'host':
        image_entry = extra.get('image_entry')
        # The index lives in the image cache. Core readers still expect this key.
        extra['image_entry'] = None
        if isinstance(image_entry, _ImageEntry) and image_entry['images']:
            extra['_image_dependency'] = session_id, ref(image_entry)
    return put_formatted_transcript(board, (namespace, session_id), stamp, {
        'stamp': stamp,
        'revision': result['revision'],
        'message_count': len(result['messages']),
        'result': result,
        **extra,
    }, weight=weight)


def publish_transcript_images(board, session_id, path, messages, images):
    # Image endpoints only need locations, never the formatted message tree.
    entry = _ImageEntry(path=path, offset=0, images=images) if images else None
    with _transcript_lock(board):
        cache = _image_cache(board)
    if entry is None:
        cache.pop(session_id, None)
    else:
        cache[session_id] = entry
    active = getattr(_image_reads, 'entries', {})
    address = (id(board), session_id)
    if address in active:
        active[address] = entry


def transcript_cache_stats(board):
    """Read current occupancy and estimated bytes without retaining or warming entries."""
    with _transcript_lock(board):
        fields = vars(board)
        budget = fields.get('_raw_transcript_budget')
        raw = {'entries': 0, 'bytes': 0, 'hosts': {}}
        if budget is not None:
            with budget.lock:
                raw['hosts'] = {name: fields[name].stats() for name in
                                ('_codex_file_caches', '_claude_file_caches', '_agy_file_caches')
                                if isinstance(fields.get(name), BoundedTranscriptCache)}
                raw.update(entries=len(budget.entries), bytes=budget.bytes)
        formatted = fields.get('_formatted_transcript_cache')
        images = fields.get('transcripts')
        return {
            'raw': raw,
            'formatted': formatted.stats() if isinstance(formatted, BoundedTranscriptCache) else {'entries': 0, 'bytes': 0},
            'images': images.stats() if isinstance(images, BoundedTranscriptCache) else {'entries': 0, 'bytes': 0},
        }


def transcript_revision(messages, open_turn):
    """Grows with new messages, phase promotions, and when the latest turn ends."""
    finals = sum(1 for m in messages if m.get('phase') == 'final_answer')
    return len(messages) * 4 + finals * 2 + (0 if open_turn else 1)
