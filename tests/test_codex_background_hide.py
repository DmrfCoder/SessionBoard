"""Offline unit tests for Codex background thread archiving (retired/rotated-out threads)."""
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT / 'scripts') not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / 'scripts'))
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(1, str(REPO_ROOT))

from tatai import paths
from tatai.hosts.codex import app as codex_app


TID_1 = '019d0000-0000-7000-8000-000000000001'
TID_2 = '019d0000-0000-7000-8000-000000000002'
TID_3 = '019d0000-0000-7000-8000-000000000003'


class CodexBackgroundArchiveTests(unittest.TestCase):
    def setUp(self):
        codex_app._ARCHIVED_CODEX_THREADS.clear()
        codex_app._ARCHIVING_CODEX_INFLIGHT.clear()

    def tearDown(self):
        codex_app._ARCHIVED_CODEX_THREADS.clear()
        codex_app._ARCHIVING_CODEX_INFLIGHT.clear()

    def test_archive_single_thread_and_cache_dedup(self):
        calls = []

        def fake_query(reqs):
            calls.append(list(reqs))
            return [{} for _ in reqs]

        ok1 = codex_app.archive_codex_background_thread(TID_1, query_fn=fake_query)
        self.assertTrue(ok1)
        self.assertEqual(calls, [[('thread/archive', {'threadId': TID_1})]])

        # Second call without force hits cache and skips RPC.
        ok2 = codex_app.archive_codex_background_thread(TID_1, query_fn=fake_query)
        self.assertTrue(ok2)
        self.assertEqual(len(calls), 1)

        # force=True bypasses cache and re-issues RPC.
        ok3 = codex_app.archive_codex_background_thread(TID_1, force=True, query_fn=fake_query)
        self.assertTrue(ok3)
        self.assertEqual(len(calls), 2)

    def test_rejects_invalid_thread_ids(self):
        calls = []

        def fake_query(reqs):
            calls.append(list(reqs))
            return [{}]

        for bad in (None, '', 'not-a-uuid', '12345', 999):
            self.assertFalse(codex_app.archive_codex_background_thread(bad, query_fn=fake_query))
            self.assertFalse(codex_app.schedule_archive_codex_background_thread(bad, query_fn=fake_query))
        self.assertEqual(calls, [])

    def test_batch_archive_deduplicates_and_uses_single_rpc(self):
        calls = []

        def fake_query(reqs):
            calls.append(list(reqs))
            return [{} for _ in reqs]

        outcomes = codex_app.archive_codex_background_threads(
            [TID_1, 'invalid', TID_2, TID_1.upper(), None],
            query_fn=fake_query,
        )
        self.assertEqual(outcomes, {TID_1: True, TID_2: True})
        self.assertEqual(
            calls,
            [[
                ('thread/archive', {'threadId': TID_1}),
                ('thread/archive', {'threadId': TID_2}),
            ]],
        )

    def test_schedule_non_blocking_background_thread(self):
        done = threading.Event()
        seen = []

        def fake_query(reqs):
            seen.append(list(reqs))
            done.set()
            return [{} for _ in reqs]

        scheduled = codex_app.schedule_archive_codex_background_thread(TID_1, query_fn=fake_query)
        self.assertTrue(scheduled)
        self.assertTrue(done.wait(timeout=3.0))
        self.assertEqual(seen, [[('thread/archive', {'threadId': TID_1})]])

    def test_schedule_batch_returns_scheduled_count(self):
        done = threading.Event()
        seen = []

        def fake_query(reqs):
            seen.append(list(reqs))
            done.set()
            return [{} for _ in reqs]

        count = codex_app.schedule_archive_codex_background_threads(
            [TID_1, TID_2, TID_1, 'bad'],
            query_fn=fake_query,
        )
        self.assertEqual(count, 2)
        self.assertTrue(done.wait(timeout=3.0))
        self.assertEqual(
            seen,
            [[
                ('thread/archive', {'threadId': TID_1}),
                ('thread/archive', {'threadId': TID_2}),
            ]],
        )

    def test_rpc_error_returns_false_and_does_not_cache(self):
        calls = []

        def fake_query(reqs):
            calls.append(list(reqs))
            return [{'error': 'internal server error'}]

        with self.assertLogs(codex_app._log, level='WARNING'):
            ok = codex_app.archive_codex_background_thread(TID_1, query_fn=fake_query)
        self.assertFalse(ok)
        self.assertNotIn(TID_1, codex_app._ARCHIVED_CODEX_THREADS)
        self.assertEqual(len(calls), 1)

    def test_rpc_exception_returns_false_without_raising(self):
        def boom(_reqs):
            raise OSError('codex binary not found')

        with self.assertLogs(codex_app._log, level='WARNING'):
            ok = codex_app.archive_codex_background_thread(TID_1, query_fn=boom)
        self.assertFalse(ok)
        self.assertNotIn(TID_1, codex_app._ARCHIVED_CODEX_THREADS)

    def test_idempotent_already_archived_via_error_or_archived_rollout(self):
        # 1) Explicit "already archived" message -> True + cached
        ok_msg = codex_app.archive_codex_background_thread(
            TID_1,
            query_fn=lambda reqs: [{'error': f'session {TID_1} is already archived'}],
        )
        self.assertTrue(ok_msg)
        self.assertIn(TID_1, codex_app._ARCHIVED_CODEX_THREADS)

        # 2) "no rollout found" when rollout is already in archived_sessions -> True + cached
        with tempfile.TemporaryDirectory() as tmp:
            sessions_dir = Path(tmp) / 'sessions'
            archived_dir = Path(tmp) / 'archived_sessions'
            sessions_dir.mkdir()
            archived_dir.mkdir()
            (archived_dir / f'rollout-2026-12-10T20-00-00-{TID_2}.jsonl').write_text('{}\n', encoding='utf-8')
            with patch.object(paths, 'SESSIONS_DIR', sessions_dir):
                ok_archived = codex_app.archive_codex_background_thread(
                    TID_2,
                    query_fn=lambda reqs: [{'error': f'no rollout found for thread id {TID_2}'}],
                )
                self.assertTrue(ok_archived)
                self.assertIn(TID_2, codex_app._ARCHIVED_CODEX_THREADS)

                # 3) "no rollout found" when NOT in archived_sessions -> False
                with self.assertLogs(codex_app._log, level='WARNING'):
                    ok_missing = codex_app.archive_codex_background_thread(
                        TID_3,
                        query_fn=lambda reqs: [{'error': f'no rollout found for thread id {TID_3}'}],
                    )
                self.assertFalse(ok_missing)
                self.assertNotIn(TID_3, codex_app._ARCHIVED_CODEX_THREADS)

    def test_inflight_skips_duplicate_concurrent_call_even_after_300ms(self):
        started = threading.Event()
        release = threading.Event()
        calls = []

        def slow_query(reqs):
            calls.append(list(reqs))
            started.set()
            release.wait(timeout=3.0)
            return [{} for _ in reqs]

        results = []
        t = threading.Thread(
            target=lambda: results.append(codex_app.archive_codex_background_thread(TID_1, query_fn=slow_query)),
            daemon=True,
        )
        t.start()
        self.assertTrue(started.wait(timeout=3.0))
        # Concurrent call immediately while in-flight is skipped.
        self.assertFalse(codex_app.archive_codex_background_thread(TID_1, query_fn=slow_query))
        self.assertFalse(codex_app.schedule_archive_codex_background_thread(TID_1, query_fn=slow_query))
        # Even after > 0.3s while still running (e.g. 0.8-2s app-server cold start), still must NOT re-enter.
        time.sleep(0.35)
        self.assertFalse(codex_app.archive_codex_background_thread(TID_1, query_fn=slow_query))
        self.assertFalse(codex_app.schedule_archive_codex_background_thread(TID_1, query_fn=slow_query))
        release.set()
        t.join(timeout=3.0)
        self.assertEqual(results, [True])
        self.assertEqual(len(calls), 1)
        self.assertNotIn(TID_1, codex_app._ARCHIVING_CODEX_INFLIGHT)

    def test_guard_log_blocks_real_app_server_when_no_query_fn(self):
        with patch.dict(os.environ, {'TATAI_TEST_GUARD_LOG': '/tmp/guard.log'}), \
                patch.object(codex_app, 'query_app_server', side_effect=AssertionError('must not spawn real codex')):
            self.assertFalse(codex_app.archive_codex_background_thread(TID_1))
            self.assertFalse(codex_app.schedule_archive_codex_background_thread(TID_1))
            self.assertEqual(codex_app.schedule_archive_codex_background_threads([TID_1, TID_2]), 0)

    def test_timeout_forwarded_to_default_query_app_server(self):
        captured = {}

        def fake_default_query(reqs, **kwargs):
            captured['reqs'] = list(reqs)
            captured['kwargs'] = dict(kwargs)
            return [{} for _ in reqs]

        with patch.dict(os.environ, {'TATAI_TEST_GUARD_LOG': ''}, clear=False), \
                patch.object(codex_app, 'query_app_server', side_effect=fake_default_query):
            ok = codex_app.archive_codex_background_thread(TID_1, timeout=7.5)
        self.assertTrue(ok)
        self.assertEqual(captured['reqs'], [('thread/archive', {'threadId': TID_1})])
        self.assertEqual(captured['kwargs'], {'timeout': 7.5})


if __name__ == '__main__':
    unittest.main()
