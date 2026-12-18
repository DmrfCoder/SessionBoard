"""Capacity, eviction, and incremental reads for transcript caches."""
import base64
from contextlib import contextmanager
import json
from pathlib import Path
import sys
import tempfile
from threading import Lock, RLock
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from weakref import ref

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

from tatai.core import transcript_cache as cache
from tatai.core import transcripts
from tatai.hosts.antigravity import transcript as agy
from tatai.hosts.claude import transcript as claude
from tatai.hosts.codex import transcript as codex


RAW_CACHES = ('_codex_file_caches', '_claude_file_caches', '_agy_file_caches')


def json_line(record):
    return (json.dumps(record, ensure_ascii=False) + '\n').encode()


def codex_line(text, *, image=None):
    parts = [{'type': 'input_text', 'text': text}]
    if image is not None:
        parts.append({'type': 'input_image', 'image_url': 'data:image/png;base64,' + base64.b64encode(image).decode()})
    return json_line({'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'content': parts}})


def claude_line(role, parts, ident='turn', *, entrypoint=None, usage=None):
    message = {'id': ident, 'content': parts}
    if usage is not None:
        message['usage'] = usage
    record = {'type': role, 'message': message}
    if entrypoint is not None:
        record['entrypoint'] = entrypoint
    return json_line(record)


class TrackedText(str):
    pass


class TranscriptMemoryBoundsTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.board = SimpleNamespace(
            lock=RLock(), transcript_lock=Lock(), transcripts={}, rollout_paths={}, sessions={},
        )

    def assert_budgets(self):
        stats = cache.transcript_cache_stats(self.board)
        self.assertLessEqual(stats['raw']['bytes'], cache.RAW_FILE_CACHE_MAX_BYTES)
        for host in stats['raw']['hosts'].values():
            self.assertLessEqual(host['entries'], cache.RAW_FILE_CACHE_MAX_ENTRIES)
        self.assertLessEqual(stats['formatted']['bytes'], cache.FORMATTED_CACHE_MAX_BYTES)
        self.assertLessEqual(stats['formatted']['entries'], cache.FORMATTED_CACHE_MAX)
        self.assertLessEqual(stats['images']['bytes'], cache.IMAGE_CACHE_MAX_BYTES)
        self.assertLessEqual(stats['images']['entries'], cache.IMAGE_CACHE_MAX_ENTRIES)
        return stats

    def test_150_large_dialogues_share_raw_budget_and_release_evicted_payloads(self):
        raw = [cache.transcript_file_cache(self.board, name) for name in RAW_CACHES]
        for i in range(150):
            sid = f'session-{i}'
            text = TrackedText(str(i) + 'x' * (900 * 1024))
            messages = [{'text': text}]
            raw[i % len(raw)][sid] = {'items': messages}
            cache.publish_transcript_images(self.board, sid, None, messages, {(0, 0): ('codex', None, i, 10, 0)})
            if i == 0:
                old_text = ref(text)
                old_images = ref(self.board.transcripts[sid])
            cache.put_transcript_snapshot(self.board, 'host', sid, 1,
                                          {'messages': messages, 'revision': 1},
                                          image_entry=self.board.transcripts[sid])
            stats = self.assert_budgets()

        self.assertLess(stats['raw']['entries'], 3 * cache.RAW_FILE_CACHE_MAX_ENTRIES)
        self.assertGreater(stats['raw']['bytes'], cache.RAW_FILE_CACHE_MAX_BYTES - 1024 * 1024)
        self.assertLess(stats['formatted']['entries'], cache.FORMATTED_CACHE_MAX)
        self.assertGreater(stats['formatted']['bytes'], cache.FORMATTED_CACHE_MAX_BYTES - 1024 * 1024)
        self.assertEqual(stats['images']['entries'], cache.IMAGE_CACHE_MAX_ENTRIES)
        self.assertNotIn('session-0', raw[0])
        self.assertNotIn('session-0', self.board.transcripts)
        self.assertIsNone(old_text())
        self.assertIsNone(old_images())

    def test_raw_count_and_touch_are_bounded_and_lru_is_shared(self):
        raw = cache.transcript_file_cache(self.board, RAW_CACHES[0])
        for i in range(cache.RAW_FILE_CACHE_MAX_ENTRIES):
            raw[i] = {'items': []}
        self.assertEqual(len(raw), 48)
        raw.get(0)
        raw[48] = {'items': ['new']}
        self.assertNotIn(1, raw)
        self.assertIn(0, raw)
        raw[0]['items'].append('x' * cache.RAW_FILE_CACHE_MAX_BYTES)
        raw.touch(0)
        self.assertNotIn(0, raw)
        self.assertEqual(raw.pop(48), {'items': ['new']})
        self.assertEqual(len(raw.items()), 46)
        raw.clear()
        self.assertEqual(len(raw), 0)

        with patch.object(cache, 'RAW_FILE_CACHE_MAX_BYTES', 6400):
            board = SimpleNamespace()
            one = cache.transcript_file_cache(board, RAW_CACHES[0])
            two = cache.transcript_file_cache(board, RAW_CACHES[1])
            one['older'] = 'a' * 2200
            two['oldest'] = 'b' * 2200
            self.assertEqual(one['older'][0], 'a')
            one['new'] = 'c' * 2200
        self.assertNotIn('oldest', two)
        self.assertEqual(set(one), {'older', 'new'})

    def test_idle_ttl_expires_all_layers_and_read_refreshes_lru(self):
        clock = SimpleNamespace(now=0)
        with patch.object(cache, 'time', SimpleNamespace(monotonic=lambda: clock.now)):
            raw = cache.transcript_file_cache(self.board, RAW_CACHES[0])
            raw['hot'] = {'items': []}
            raw['cold'] = {'items': []}
            cache.put_formatted_transcript(self.board, 'formatted', 1, {'messages': []})
            cache.publish_transcript_images(self.board, 'image', None, [], {(0, 0): 'location'})
            self.assertEqual(self.assert_budgets()['images']['entries'], 1)
            clock.now = 599
            self.assertIn('hot', raw)
            clock.now = 600
            stats = self.assert_budgets()
            self.assertEqual(stats['raw']['entries'], 1)
            self.assertNotIn('cold', raw)
            self.assertEqual(stats['formatted']['entries'], 0)
            self.assertEqual(stats['images']['entries'], 0)
            clock.now = 1200
            self.assertEqual(len(raw), 0)

    def test_image_budget_releases_index_and_allows_lookup_after_eviction(self):
        sid = '11111111-1111-4111-8111-111111111111'
        log = self.folder / 'rollout.jsonl'
        image = b'raw image bytes'
        log.write_bytes(codex_line('with image', image=image))
        self.board.rollout_paths[sid] = log
        self.board.sessions[sid] = {'provider': 'codex', 'session_id': sid, 'status': 'completed'}

        def read_host(board, current, provider):
            return codex._read_codex_transcript(board, current)

        with (
            patch.object(cache, 'IMAGE_CACHE_MAX_BYTES', 3000),
            patch.object(transcripts, '_read_host_transcript', side_effect=read_host) as read,
            patch.object(transcripts.session_hosts, 'owner', return_value={'provider': 'codex'}),
            patch.object(transcripts, '_host_snapshot_stamp', return_value='native'),
            patch.object(transcripts, 'content_stamp', return_value='wire'),
            patch.object(transcripts.followup_outbox, 'has_unlanded', return_value=False),
            patch('tatai.core.teams.has_team_history', return_value=False),
            patch('tatai.core.worktree_integrator.integrator_row', return_value=None),
            patch('tatai.web.handlers.worktree.deployment_records', return_value={}),
            patch.object(codex.cli_continuations, 'get', return_value=None),
        ):
            self.assertEqual(transcripts.read_transcript_image(self.board, sid, 0, 0), ('image/png', image))
            entry = ref(self.board.transcripts[sid])
            for i in range(10):
                cache.publish_transcript_images(self.board, str(i), log, [], {
                    (0, 0): {'kind': 'file', 'path': str(i) + 'a' * 700},
                })
                self.assert_budgets()
            self.assertIsNone(entry())
            self.assertIsNone(cache.get_transcript_snapshot(self.board, 'host', sid, 'native'))
            self.assertEqual(transcripts.read_transcript_image(self.board, sid, 0, 0), ('image/png', image))
            self.assertEqual(read.call_count, 2)

        with patch.object(cache, 'IMAGE_CACHE_MAX_BYTES', 1):
            uncached = SimpleNamespace(transcripts={})
            with cache._session_transcript_lock(uncached, sid):
                cache.publish_transcript_images(uncached, sid, log, [], {(0, 0): 'location'})
                self.assertEqual(uncached.transcripts[sid]['images'][(0, 0)], 'location')
                self.assertEqual(len(uncached.transcripts), 0)
            self.assertIsNone(uncached.transcripts.get(sid))

    def test_all_hosts_rebuild_raw_items_from_beginning_after_lru_eviction(self):
        fixtures = (
            (RAW_CACHES[0], codex._sync_codex_file_entry, codex_line('Codex history')),
            (RAW_CACHES[1], claude._sync_claude_file_entry, claude_line(
                'assistant', [{'type': 'text', 'text': 'Claude history'}])),
            (RAW_CACHES[2], agy._sync_antigravity_file_entry, json_line({
                'type': 'PLANNER_RESPONSE', 'source': 'MODEL', 'content': 'Antigravity history',
                'timestamp': '2026-01-01T00:00:00Z',
            })),
        )
        for name, read, data in fixtures:
            with self.subTest(host=name):
                path = self.folder / (name + '.jsonl')
                path.write_bytes(data)
                first = read(self.board, 'original', path)
                self.assertEqual(first['offset'], len(data))
                self.assertTrue(first['items'])
                raw = cache.transcript_file_cache(self.board, name)
                for i in range(cache.RAW_FILE_CACHE_MAX_ENTRIES):
                    raw[i] = {'items': []}
                self.assertNotIn('original', raw)
                with patch.object(Path, 'open', autospec=True, side_effect=Path.open) as opened:
                    rebuilt = read(self.board, 'original', path)
                    self.assertGreaterEqual(opened.call_count, 1)
                self.assertIsNot(first, rebuilt)
                self.assertEqual(rebuilt['items'], first['items'])
                self.assertEqual(rebuilt['offset'], first['offset'])

    def test_claude_parses_each_complete_line_once_and_keeps_question_usage_and_tool_state(self):
        path = self.folder / 'claude.jsonl'
        text = claude_line('assistant', [{'type': 'text', 'text': 'One question'}],
                           entrypoint='claude-desktop', usage={'input_tokens': 3})
        ask = claude_line('assistant', [{'type': 'tool_use', 'name': 'AskUserQuestion', 'input': {}}],
                          ident='ask', usage={'output_tokens': 4})
        tool = claude_line('assistant', [{'type': 'tool_use', 'name': 'Read', 'input': {'file_path': '/work/README'}}],
                           ident='read', usage={'output_tokens': 7})
        path.write_bytes(text)
        first = claude._sync_claude_file_entry(self.board, 'root', path)
        self.assertTrue(first['can_attach_ask'])
        with path.open('ab') as out:
            out.write(ask + tool[:-1])
        with (
            patch.object(claude.json, 'loads', wraps=json.loads) as loads,
            patch.object(Path, 'open', autospec=True, side_effect=Path.open) as opened,
        ):
            pending = claude._sync_claude_file_entry(self.board, 'root', path)
            self.assertEqual(pending['offset'], len(text + ask))
            self.assertEqual(loads.call_count, 1)
            opened.assert_called_once()
            claude._sync_claude_file_entry(self.board, 'root', path)
            self.assertEqual(loads.call_count, 1)
            opened.assert_called_once()
        with path.open('ab') as out:
            out.write(b'\n')
        with patch.object(claude.json, 'loads', wraps=json.loads) as loads:
            complete = claude._sync_claude_file_entry(self.board, 'root', path)
            self.assertEqual(loads.call_count, 1)
        self.assertEqual(complete['offset'], len(text + ask + tool))
        self.assertEqual(complete['last_entrypoint'], 'claude-desktop')
        self.assertFalse(complete['can_attach_ask'])
        message, = complete['items']
        self.assertTrue(message['asks_question'])
        self.assertEqual(message['line'], (0, len(text)))
        self.assertEqual(message['_usage']['input_tokens'], 3)
        self.assertEqual(message['_turn_usages']['read']['output_tokens'], 7)
        self.assertEqual([step['name'] for step in message['tool_steps']], ['AskUserQuestion', 'Read'])

    def test_codex_chunk_boundaries_preserve_byte_offsets_and_partial_tail(self):
        log = self.folder / 'codex.jsonl'
        head = codex_line('你好' * 250, image=b'payload')
        tail = codex_line('next message')
        log.write_bytes(head + tail[:-1])
        read_sizes = []
        open_path = Path.open

        @contextmanager
        def track_reads(path, *args, **kwargs):
            with open_path(path, *args, **kwargs) as stream:
                def read(size):
                    read_sizes.append(size)
                    return stream.read(size)
                yield SimpleNamespace(read=read, seek=stream.seek)

        with (
            patch.object(cache, 'TRANSCRIPT_READ_BLOCK_BYTES', 79),
            patch.object(Path, 'open', autospec=True, side_effect=track_reads),
        ):
            first = codex._sync_codex_file_entry(self.board, 'root', log)
        self.assertGreater(len(read_sizes), 2)
        self.assertTrue(all(0 < size <= 79 for size in read_sizes))
        self.assertEqual(first['offset'], len(head))
        self.assertEqual(first['items'][0]['raw_images'], [(log, 0, len(head), 1)])
        with log.open('ab') as out:
            out.write(b'\n')
        with patch.object(cache, 'TRANSCRIPT_READ_BLOCK_BYTES', 79):
            updated = codex._sync_codex_file_entry(self.board, 'root', log)
        with patch.object(cache, 'TRANSCRIPT_READ_BLOCK_BYTES', len(head + tail)):
            whole = codex._sync_codex_file_entry(SimpleNamespace(), 'root', log)
        self.assertEqual(updated['offset'], whole['offset'])
        self.assertEqual(updated['items'], whole['items'])
