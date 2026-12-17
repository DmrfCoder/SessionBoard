"""Owner-only metrics and safe append-FD log rotation."""
import os
from pathlib import Path
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import antigravity_sessions as agy
from tatai.core.log_maintenance import rotate_logs_in_dir, LogMaintenance
from tatai.web import routes


class RuntimeMetricsAndLogsTests(unittest.TestCase):
    def test_copytruncate_keeps_append_fd_and_backup_limit(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'server.log'
            with path.open('ab', buffering=0) as writer:
                inode = os.fstat(writer.fileno()).st_ino
                for text in (b'first log', b'second log', b'third log'):
                    writer.write(text)
                    self.assertEqual(rotate_logs_in_dir(temp, max_bytes=3), ['server.log'])
                    self.assertEqual(path.stat().st_ino, inode)
                    self.assertEqual(path.read_bytes(), b'')
                writer.write(b'after')
                self.assertEqual(path.read_bytes(), b'after')
            self.assertEqual((Path(temp) / 'server.log.1').read_bytes(), b'third log')
            self.assertEqual((Path(temp) / 'server.log.2').read_bytes(), b'second log')
            self.assertFalse((Path(temp) / 'server.log.3').exists())

    def test_skip_symlink_nonregular_and_unsafe_backup(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            target = root / 'target'; target.write_text('keep all')
            (root / 'server.log').symlink_to(target)
            os.mkfifo(root / 'companion.log')
            self.assertEqual(rotate_logs_in_dir(root, max_bytes=1), [])
            self.assertEqual(target.read_text(), 'keep all')
            (root / 'server.log').unlink(); (root / 'server.log').write_text('source')
            (root / 'server.log.1').symlink_to(target)
            self.assertEqual(rotate_logs_in_dir(root, max_bytes=1), [])
            self.assertEqual((root / 'server.log').read_text(), 'source')

    def test_maintenance_stops_immediately(self):
        with tempfile.TemporaryDirectory() as temp:
            maintenance = LogMaintenance(temp)
            maintenance.start(); maintenance.stop()
            self.assertFalse(maintenance.thread.is_alive())

    def test_dict_lru_read_write_and_bounds(self):
        cache = {'a': 1, 'b': 2}
        self.assertEqual(agy._lru_get(cache, 'a'), (True, 1))
        agy._lru_set(cache, 'c', 3, 2)
        self.assertEqual(cache, {'a': 1, 'c': 3})
        with patch.object(agy, '_paths', {}):
            for i in range(2050):
                agy._lru_set(agy._paths, i, i, 2048)
            self.assertEqual(len(agy._paths), 2048)
            self.assertNotIn(0, agy._paths)

    def handler(self, kind, authenticated):
        return SimpleNamespace(current_principal=lambda: SimpleNamespace(kind=kind, authenticated=authenticated),
                               server=SimpleNamespace(sessions={}, lock=threading.RLock()), send_json=Mock())

    def test_metrics_rejects_unauthenticated_and_guest(self):
        for kind, authenticated, status in (('unauthenticated', False, 401), ('share_guest', True, 403)):
            handler = self.handler(kind, authenticated)
            routes.get_runtime_metrics(handler, '/api/runtime-metrics', None)
            self.assertEqual(handler.send_json.call_args.args[0], status)

    def test_metrics_owner_fields_no_subprocess_or_disk_scan(self):
        import subprocess
        from tatai.core import teams
        from tatai.storage import conn_pool
        handler = self.handler('local_tool', True)
        with patch.object(subprocess, 'Popen', side_effect=AssertionError('no subprocess')), \
             patch.object(os, 'walk', side_effect=AssertionError('no disk scan')), \
             patch.object(teams, 'cache_stats', return_value={}), \
             patch.object(conn_pool, 'pool_stats', return_value={}):
            routes.get_runtime_metrics(handler, '/api/runtime-metrics', None)
        status, result = handler.send_json.call_args.args
        self.assertEqual(status, 200)
        self.assertTrue({'pid', 'uptime_seconds', 'cpu_time_seconds', 'maxrss_bytes', 'thread_count',
                         'sessions_count', 'caches', 'sqlite_pool', 'codex_bridges'} <= result.keys())
        self.assertEqual(set(result['caches']), {'transcripts', 'teams', 'quota', 'antigravity'})
        self.assertTrue(any(test('/api/runtime-metrics') and fn is routes.get_runtime_metrics
                            for test, fn in routes.GET_ROUTES))

    def test_metrics_real_http_owner_and_unauthenticated(self):
        import http.client
        import json
        from test_board_http import BoardHTTPTest
        fixture = BoardHTTPTest('runTest')
        try:
            fixture.setUp()
            for token, expected in ((None, 401), (fixture.board.token, 200)):
                conn = http.client.HTTPConnection('127.0.0.1', fixture.port, timeout=3)
                try:
                    headers = {'X-Board-Token': token} if token else {}
                    conn.request('GET', '/api/runtime-metrics', headers=headers)
                    response = conn.getresponse()
                    payload = json.loads(response.read())
                    self.assertEqual(response.status, expected)
                    if expected == 200:
                        self.assertEqual(payload['sessions_count'], 1)
                finally:
                    conn.close()
        finally:
            fixture.doCleanups()
