"""Slice 1B: deferred prewarm, bounded accounting and transport regression tests."""
import gzip
import hashlib
import json
from pathlib import Path
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from tatai.core import events, transcripts, transcript_cache as cache
from tatai.web.handler import BaseHandler


def run_watch(count, rounds, enqueue):
    board = SimpleNamespace(enable_transcript_prewarm=True,
                            events=threading.Condition(), event_seq=0)
    snapshot = {str(i): ('completed', 'stamp', i + 1, False) for i in range(count)}
    def signature(_board, *, transcript_snapshot):
        transcript_snapshot.update(snapshot)
        return 'signature'
    with patch.object(events, 'replay_pending_spool'), \
         patch.object(events, 'board_signature', side_effect=signature), \
         patch.object(transcripts, 'queue_transcript_prewarm', side_effect=enqueue):
        events.watch_board_events(board, interval=0, rounds=rounds)


def test_deferred_candidates_are_queued_next_tick():
    calls = []
    run_watch(5, 2, lambda board, sid: calls.append(sid))
    assert calls == ['4', '3', '2', '1', '0']


def test_full_queue_retries_next_tick():
    calls = []
    def enqueue(board, sid):
        calls.append(sid)
        return len(calls) != 1
    run_watch(1, 2, enqueue)
    assert calls == ['0', '0']


def test_initial_cold_cohort_stays_bounded():
    calls = []
    run_watch(20, 4, lambda board, sid: calls.append(sid))
    assert calls == ['19', '18', '17', '16', '15', '14']


def test_large_timeline_accounting_and_budget_eviction():
    value = {'result': {'messages': [{'text': ('消息' * 1300) + str(i),
                                     'team_meta': {'kind': 'role_reply'}} for i in range(850)]}}
    elapsed = []
    for _ in range(7):
        start = time.perf_counter()
        weight = cache._estimated_bytes('sid', value, 48 * 1024 * 1024)
        elapsed.append((time.perf_counter() - start) * 1000)
    # A payload of a few MB must fit, and must not be counted as tiny.
    assert 4_000_000 < weight < 12_000_000
    assert min(elapsed) < 10  # generous CI bound; report measured median separately
    bounded = cache.BoundedTranscriptCache(10, weight + 1024)
    bounded['first'] = value
    bounded['second'] = value
    assert 'first' not in bounded and 'second' in bounded
    oversized = {'messages': [{'text': 'x' * (49 * 1024 * 1024)}]}
    bounded['huge'] = oversized
    assert 'huge' not in bounded


def test_arbitrary_deep_structure_is_counted_without_false_rejection():
    value = {}
    cursor = value
    for _ in range(5000):
        cursor['next'] = {}
        cursor = cursor['next']
    assert cache._estimated_bytes('key', value, 48 * 1024 * 1024) < 48 * 1024 * 1024


def test_json_gzip_levels_etag_and_vary():
    for size, level in [(4096, 5), (65536, 1)]:
        value = {'text': 'x' * size}
        plain = json.dumps(value, ensure_ascii=False).encode()
        tag = '"' + hashlib.sha256(plain).hexdigest()[:24] + '"'
        handler = SimpleNamespace(headers={'Accept-Encoding': 'gzip'}, command='GET',
                                  send_bytes=Mock(), _send_not_modified=Mock())
        with patch('tatai.web.handler.gzip.compress', wraps=gzip.compress) as compress:
            BaseHandler.send_json(handler, 200, value)
            assert compress.call_args.kwargs['compresslevel'] == level
        args = handler.send_bytes.call_args
        assert gzip.decompress(args.args[1]) == plain
        assert args.kwargs['extra_headers']['ETag'] == tag
        assert args.kwargs['extra_headers']['Vary'] == 'Accept-Encoding'
        handler.headers['If-None-Match'] = tag
        with patch('tatai.web.handler.gzip.compress') as compress:
            BaseHandler.send_json(handler, 200, value)
            compress.assert_not_called()
        handler._send_not_modified.assert_called_once_with(tag, 'no-store', {'Vary': 'Accept-Encoding'})


def test_large_nested_metadata_is_cached_and_true_budget_still_applies():
    metadata = {str(i): {'status': 'completed', 'details': [i, True, 'ordinary metadata']} for i in range(2100)}
    value = {'result': {'messages': [{'text': 'short', 'team_meta': metadata}]}}
    limit = 48 * 1024 * 1024
    weight = cache._estimated_bytes('key', value, limit)
    assert 100_000 < weight < 4 * 1024 * 1024
    bounded = cache.BoundedTranscriptCache(10, weight + 1024)
    bounded['first'] = value
    assert bounded['first'] is value
    bounded['second'] = value
    assert 'first' not in bounded and bounded['second'] is value
    bounded['huge'] = {'messages': [{'text': 'x' * limit}]}
    assert 'huge' not in bounded


def test_container_cycles_and_sharing_are_counted_once():
    shared = {'text': 'x' * 1000}
    value = {'messages': [shared, shared]}
    value['self'] = value
    assert cache._estimated_bytes('key', value, 1_000_000) < 10_000
