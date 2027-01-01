"""Private disposable tail cache and cold HTTP first-screen regressions."""
import gzip
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urlencode

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from tatai.core import events, transcripts, transcript_tail_store as store
from tatai.web import routes
from tests import test_transcript_instant_cache as instant
ROOT = instant.ROOT
log_message = instant.log_message


class TailStoreTests(unittest.TestCase):
    def setUp(self):
        instant.TranscriptInstantCacheTests.setUp(self)
        self.addCleanup(lambda: store.flush(self.board))

    add_task = instant.TranscriptInstantCacheTests.add_task
    add_codex_log = instant.TranscriptInstantCacheTests.add_codex_log

    def request(self, *, sid=ROOT, guest=False, **query):
        url = '/api/sessions/' + sid + '/messages'
        handler = SimpleNamespace(server=self.board, path=url + '?' + urlencode(query),
                                  current_principal=lambda: SimpleNamespace(kind='share_guest' if guest else 'owner'),
                                  send_json=Mock(), _session_followup_payload=lambda *a, **k: (None, [], False),
                                  _public_queued_messages=lambda *a: [])
        routes.get_messages(handler, url, routes.MESSAGE_PATH_RE.fullmatch(url))
        status, result = handler.send_json.call_args.args
        self.assertEqual(status, 200)
        return result

    def cold_board(self):
        old = self.board
        self.board = SimpleNamespace(lock=threading.RLock(), sessions=old.sessions, rollout_paths=old.rollout_paths,
                                     antigravity_transcripts={}, transcripts={}, data_dir=self.data)

    def seed(self, include_question_cards=True):
        path = self.add_codex_log(ROOT, ''.join(log_message('user' if i % 10 == 0 else 'assistant', str(i))
                                              for i in range(245)))
        result = transcripts.read_transcript(self.board, ROOT, include_question_cards=include_question_cards)
        store.flush(self.board)
        return path, result

    def test_cold_restart_tail_preserves_total_and_skips_native_logs(self):
        _, full = self.seed()
        self.cold_board()
        with patch.object(routes, 'read_transcript', side_effect=AssertionError('cold native read')):
            tail = self.request(tail=40, pv=3)
        self.assertEqual((tail['total'], tail['window_start'], tail['start']), (245, 200, 200))
        self.assertEqual(tail['messages'], full['messages'][200:])
        self.assertTrue(tail['window_reset'])
        self.assertTrue(tail['has_more'])
        self.assertEqual(tail['revision'], full['revision'])
        with patch.object(routes, 'read_transcript', side_effect=AssertionError('small cold native read')):
            smaller = self.request(tail=20, pv=3)
        self.assertEqual(smaller['total'], 245)
        self.assertEqual(smaller['window_start'], 200)

    def test_integrator_cold_restart_uses_l2_and_real_parent_stamp(self):
        from tatai.storage.stores import WorktreeStore
        from tatai.core import worktree_integrator
        self.board.worktree_store = WorktreeStore(self.data)
        sid = worktree_integrator.integrator_session_id(self.data)
        events = [{'kind': 'merge', 'at': i + 1, 'message': str(i)} for i in range(100)]
        self.board.worktree_store.upsert_repo_integrator(
            str(self.data), sid, title='集成与发布', host='codex', status='idle',
            meta={'batches': [], 'events': events})
        transcripts.read_transcript(self.board, sid, include_question_cards=True)
        store.flush(self.board)
        self.cold_board()
        with patch.object(routes, 'read_transcript', side_effect=AssertionError('cold integrator read')):
            tail = self.request(sid=sid, tail=40, pv=3)
        self.assertEqual((tail['total'], tail['window_start']), (100, 60))

    def test_process_local_trigger_counter_does_not_break_cold_restart(self):
        self.seed()
        self.cold_board()
        with (patch.object(transcripts.turn_triggers, 'trigger_write_rev', return_value=999),
              patch.object(routes, 'read_transcript', side_effect=AssertionError('counter invalidated L2'))):
            self.assertEqual(self.request(tail=40, pv=3)['total'], 245)

    def test_scoped_trigger_change_invalidates_persisted_window(self):
        self.seed()
        self.cold_board()
        with (patch.object(transcripts.turn_triggers, 'load_session_triggers', return_value={'new': {'kind': 'workflow'}}),
              patch.object(routes, 'read_transcript', wraps=transcripts.read_transcript) as read):
            self.request(tail=40, pv=3)
        self.assertEqual(read.call_count, 1)

    def test_legacy_unversioned_tail_is_rebuilt_once_after_upgrade(self):
        def legacy_stamp(board, context):
            triggers = {sid: transcripts.turn_triggers.load_session_triggers(
                sid, data_dir=vars(board).get('data_dir')) for sid in sorted(context[1]) if sid}
            signature = repr(context[0][:-1]) + json.dumps(triggers, sort_keys=True, ensure_ascii=False)
            return hashlib.sha256(signature.encode()).hexdigest()

        with patch.object(transcripts, '_tail_context_stamp', side_effect=legacy_stamp):
            _, full = self.seed()
        self.cold_board()
        self.assertIsNone(transcripts.persisted_tail_snapshot(
            self.board, ROOT, include_question_cards=True))
        with patch.object(routes, 'read_transcript', wraps=transcripts.read_transcript) as read:
            tail = self.request(tail=40, pv=3)
        self.assertEqual(read.call_count, 1)
        self.assertEqual(tail['messages'], full['messages'][200:])
        store.flush(self.board)
        self.cold_board()
        with patch.object(routes, 'read_transcript', side_effect=AssertionError('rebuilt L2 miss')):
            self.assertEqual(self.request(tail=40, pv=3)['messages'], tail['messages'])

    def test_tail_contract_version_change_invalidates_persisted_window(self):
        with patch.object(transcripts, '_TAIL_CONTRACT_VERSION', 1):
            self.seed()
        self.cold_board()
        with patch.object(routes, 'read_transcript', wraps=transcripts.read_transcript) as read:
            self.assertEqual(self.request(tail=40, pv=3)['total'], 245)
        self.assertEqual(read.call_count, 1)

    def test_transcript_contract_changes_host_and_team_stamps_not_activity(self):
        self.add_codex_log(ROOT, log_message('assistant', 'unchanged'))
        task = self.board.sessions[ROOT]
        task.update(last_activity_at=123, updated_at=100)
        before = dict(task)

        def stamps():
            common = dict(include_outbox=False, continuations={}, outbox_stamps={},
                          team_stamp_meta={ROOT: (True, None, None, None, None, 'lead')},
                          team_ledger_stamps={ROOT: 'ledger'})
            return (
                events._raw_host_stamp(self.board, task, continuations={}),
                events._raw_host_stamp(self.board, dict(task, session_id='missing'), continuations={}),
                events.raw_transcript_cache_stamp(self.board, task),
                events._session_content_stamp(self.board, task, team_flags=({ROOT}, set(), {}),
                                             _probe=lambda _: 'unchanged-host', **common),
                events._session_content_stamp(self.board, task, team_flags=(set(), {ROOT}, {}),
                                             _probe=lambda _: 'unchanged-host', **common),
            )

        with patch.object(events, '_TRANSCRIPT_CONTRACT_VERSION', 1):
            old = stamps()
        current = stamps()
        for index, (legacy, updated) in enumerate(zip(old, current)):
            with self.subTest(stamp=index):
                self.assertIsNotNone(updated)
                self.assertNotEqual(legacy, updated)
        self.assertEqual(task, before)

    def test_contract_versions_integrator_and_deployment_without_child_changes(self):
        from tatai.web.handlers import worktree

        task = {'session_id': ROOT, 'status': 'completed'}
        integrator = dict(task, is_repo_integrator=True,
                          integrator={'batches': [], 'events': [], 'repo_lease': None})
        record = {'meta': {}}

        def stamps():
            return (
                events.content_stamp(self.board, integrator, include_outbox=False),
                events.content_stamp(self.board, task, include_outbox=False,
                                     deploy_records={ROOT: record}, conflict_records={}),
            )

        with (patch.object(events, '_session_content_stamp', return_value='unchanged-host'),
              patch.object(worktree, '_record_children', return_value=[]),
              patch.object(worktree, '_active_deploy_child', return_value=None),
              patch.object(worktree, '_deploy_status', return_value='completed'),
              patch('tatai.core.worktree_integrator.resolve_deploy_callback', return_value=None)):
            with patch.object(events, '_TRANSCRIPT_CONTRACT_VERSION', 1):
                old = stamps()
            current = stamps()
        self.assertNotEqual(old[0], current[0])
        self.assertNotEqual(old[1], current[1])

    def test_stamp_change_invalidates_persisted_window(self):
        path, _ = self.seed()
        self.cold_board()
        with path.open('a') as log:
            log.write(log_message('assistant', 'new final'))
        with patch.object(routes, 'read_transcript', wraps=transcripts.read_transcript) as read:
            tail = self.request(tail=40, pv=3)
        self.assertEqual(read.call_count, 1)
        self.assertEqual(tail['messages'][-1]['text'], 'new final')
        self.assertEqual(tail['total'], 246)

    def test_owner_guest_and_ledger_cache_keys_are_separate(self):
        self.seed()
        self.cold_board()
        with patch.object(routes, 'read_transcript', wraps=transcripts.read_transcript) as read:
            self.request(guest=True, tail=40, pv=3)
        self.assertEqual(read.call_count, 1)
        store.flush(self.board)
        self.cold_board()
        with patch.object(routes, 'read_transcript', side_effect=AssertionError('guest L2 miss')):
            self.request(guest=True, tail=40, pv=3)
        self.assertIsNone(transcripts.persisted_tail_snapshot(self.board, ROOT, ledger_only=True,
                                                            include_question_cards=True))

    def test_pending_outbox_and_history_page_never_use_l2(self):
        self.seed()
        self.cold_board()
        with (patch.object(routes.followup_outbox, 'has_unlanded', return_value=True),
              patch.object(routes, 'read_transcript', wraps=transcripts.read_transcript) as read):
            self.request(tail=40, pv=3)
        self.assertEqual(read.call_count, 1)
        self.cold_board()
        with patch.object(routes, 'read_transcript', wraps=transcripts.read_transcript) as read:
            page = self.request(before=200, pv=3)
        self.assertEqual(read.call_count, 1)
        self.assertEqual((page['start'], page['end'], page['total']), (160, 200, 245))

    def test_l1_without_query_stamp_skips_read(self):
        self.seed()
        with patch.object(routes, 'read_transcript', side_effect=AssertionError('L1 miss')):
            self.assertEqual(self.request(tail=40, pv=3)['total'], 245)

    def test_permissions_compression_lru_and_async_flush(self):
        cache = store.tail_store(self.board)
        payload = {'messages': [{'text': 'private' * 200}], 'revision': 3,
                   'window_start': 90, 'total': 91, 'has_more': True}
        with patch.object(store, 'MAX_ENTRIES', 2):
            for key in ('a', 'b'):
                cache.put_tail_snapshot(key, ROOT, 's', payload, sync=True)
            self.assertIsNotNone(cache.get_tail_snapshot('a', 's'))
            cache.put_tail_snapshot('c', ROOT, 's', payload)
            cache.flush()
            self.assertIsNone(cache.get_tail_snapshot('b', 's'))
            self.assertIsNotNone(cache.get_tail_snapshot('a', 's'))
        self.assertEqual(os.stat(cache.path).st_mode & 0o777, 0o600)
        with sqlite3.connect(cache.path) as conn:
            blob, = conn.execute('SELECT payload_blob FROM transcript_tail_snapshots LIMIT 1').fetchone()
            self.assertEqual(json.loads(gzip.decompress(blob)), payload)
        with patch.object(store, 'MAX_BYTES', 1):
            cache.put_tail_snapshot('d', ROOT, 's', payload, sync=True)
            self.assertIsNone(cache.get_tail_snapshot('d', 's'))
        with patch.object(store, 'MAX_OBJECT_BYTES', 1):
            cache.put_tail_snapshot('oversized', ROOT, 's', payload, sync=True)
            self.assertIsNone(cache.get_tail_snapshot('oversized', 's'))

    def test_corrupt_database_self_heals_and_io_failures_are_silent(self):
        cache = store.tail_store(self.board)
        cache.path.write_bytes(b'not sqlite')
        self.assertIsNone(cache.get_tail_snapshot('key', 'stamp'))
        payload = {'messages': [], 'total': 0, 'revision': 1}
        cache.put_tail_snapshot('key', ROOT, 'stamp', payload, sync=True)
        self.assertEqual(cache.get_tail_snapshot('key', 'stamp'), payload)
        with patch.object(cache, '_connect', side_effect=OSError('disk unavailable')):
            self.assertIsNone(cache.get_tail_snapshot('key', 'stamp'))
            cache.put_tail_snapshot('key', ROOT, 'stamp', payload, sync=True)

    def test_symlink_cache_is_refused(self):
        cache = store.tail_store(self.board)
        victim = self.data / 'private-original'
        victim.write_bytes(b'unchanged')
        cache.path.symlink_to(victim)
        self.assertIsNone(cache.get_tail_snapshot('key', 'stamp'))
        cache.put_tail_snapshot('key', ROOT, 'stamp', {'messages': []}, sync=True)
        self.assertEqual(victim.read_bytes(), b'unchanged')
        self.assertTrue(cache.path.is_symlink())


if __name__ == '__main__':
    unittest.main()
