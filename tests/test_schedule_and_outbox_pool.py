"""Schedule and continuation/outbox pooled-connection regressions."""
from contextlib import closing
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import cli_continuations
import followup_outbox
import session_hosts
from tatai import paths
from tatai.core import schedule_store as schedules
from tatai.storage import wal_keeper
from tatai.storage.conn_pool import close_pooled_connections


class ScheduleOutboxPoolTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(paths, 'DATA_DIR', self.root))
        self.enterContext(patch.object(session_hosts, 'DB', self.root / 'session-hosts.sqlite3'))
        self.addCleanup(wal_keeper.close_wal_keeper, self.root)

    def test_missing_schedule_read_never_creates_directory(self):
        missing = self.root / 'missing'
        with patch.object(paths, 'DATA_DIR', missing), patch.object(sqlite3, 'connect', wraps=sqlite3.connect) as connect:
            self.assertEqual(schedules.list_jobs(), [])
            self.assertEqual(schedules.summary_counts()['active'], 0)
            self.assertIsNone(schedules.get_job('sched_0123456789ab'))
            connect.assert_not_called()
        self.assertFalse(missing.exists())

    def test_schedule_one_physical_connection_for_100_leases(self):
        with schedules._connection(write=True):
            pass
        close_pooled_connections(self.root)
        with patch.object(sqlite3, 'connect', wraps=sqlite3.connect) as connect:
            for i in range(100):
                with schedules._connection(write=bool(i % 2)) as conn:
                    conn.execute('SELECT count(*) FROM schedule_jobs').fetchone()
                    raw = conn._current().conn
                self.assertFalse(raw.in_transaction)
            self.assertEqual(connect.call_count, 1)
        self.assertEqual(schedules.list_jobs(), [])

    def test_schedule_failed_transaction_rolls_back(self):
        with schedules._connection(write=True) as conn:
            conn.execute('CREATE TABLE fixture(value INTEGER)')
        with self.assertRaises(RuntimeError):
            with schedules._connection(write=True) as conn:
                conn.execute('INSERT INTO fixture VALUES (1)')
                raise RuntimeError('abort')
        with schedules._connection() as conn:
            self.assertFalse(conn.in_transaction)
            self.assertEqual(conn.execute('SELECT count(*) FROM fixture').fetchone()[0], 0)
            self.assertEqual(conn.execute('PRAGMA wal_checkpoint(PASSIVE)').fetchone()[0], 0)

    def test_continuation_and_outbox_share_one_read_connection(self):
        with closing(session_hosts.database()):
            pass
        close_pooled_connections(self.root)
        with patch.object(sqlite3, 'connect', wraps=sqlite3.connect) as connect:
            for _ in range(100):
                self.assertEqual(cli_continuations._readonly_rows('SELECT * FROM cli_continuations'), [])
                self.assertEqual(followup_outbox._readonly_rows('SELECT * FROM board_outbox'), [])
            self.assertEqual(connect.call_count, 1)
        with closing(session_hosts.database()) as conn:
            self.assertEqual(conn.execute('PRAGMA wal_checkpoint(PASSIVE)').fetchone()[0], 0)

    def test_snapshot_cache_misses_reuse_pool(self):
        with closing(session_hosts.database()):
            pass
        close_pooled_connections(self.root)
        with patch.object(sqlite3, 'connect', wraps=sqlite3.connect) as connect:
            for _ in range(20):
                with cli_continuations._cache_lock:
                    cli_continuations._cache['fp'] = None
                with followup_outbox._cache_lock:
                    followup_outbox._stamp_cache['fp'] = None
                cli_continuations._load_snapshot()
                followup_outbox._unlanded_snapshot()
            self.assertEqual(connect.call_count, 1)

    def test_readonly_io_error_keeps_immutable_fallback(self):
        with closing(session_hosts.database()):
            pass
        for module, table in ((cli_continuations, 'cli_continuations'), (followup_outbox, 'board_outbox')):
            with patch.object(module, '_pooled_readonly', side_effect=sqlite3.OperationalError('disk I/O error')), \
                 patch.object(sqlite3, 'connect', wraps=sqlite3.connect) as connect:
                self.assertEqual(module._readonly_rows('SELECT * FROM ' + table), [])
                self.assertIn('immutable=1', connect.call_args.args[0])
