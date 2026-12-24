"""Tests for startup health check and self-healing of corrupt board-state.sqlite3."""
import sqlite3
import tempfile
import unittest
from pathlib import Path

from tatai import storage
from tatai.storage.db import close_wal_keeper, db_path, ensure_healthy_db, open_db
from tatai.storage.errors import UnsupportedSchemaVersionError
from tatai.storage.schema import SCHEMA_VERSION


class TestDbStartupRecovery(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name)

    def tearDown(self):
        close_wal_keeper(self.data_dir)
        self._tmp.cleanup()

    def test_missing_db_returns_missing_without_creating_file(self):
        res = ensure_healthy_db(self.data_dir)
        self.assertEqual(res['status'], 'missing')
        self.assertFalse(db_path(self.data_dir).exists())

    def test_healthy_db_is_preserved(self):
        storage.set_kv(self.data_dir, 'test_key', {'ok': True})
        res = ensure_healthy_db(self.data_dir)
        self.assertEqual(res['status'], 'ok')
        self.assertEqual(storage.get_kv(self.data_dir, 'test_key'), {'ok': True})

    def test_corrupt_header_is_quarantined_with_sidecars_and_recreated(self):
        target = db_path(self.data_dir)
        target.write_bytes(b'\x00\x00\x1d\xc7' + b'not a sqlite database' * 200)
        wal = Path(str(target) + '-wal')
        shm = Path(str(target) + '-shm')
        wal.write_bytes(b'stale wal bytes')
        shm.write_bytes(b'stale shm bytes')

        res = ensure_healthy_db(self.data_dir)
        self.assertEqual(res['status'], 'recovered')
        backup = Path(res['backup'])
        self.assertTrue(backup.exists())
        self.assertTrue(Path(str(backup) + '-wal').exists())
        self.assertTrue(Path(str(backup) + '-shm').exists())

        with open_db(self.data_dir, readonly=True) as conn:
            self.assertEqual(conn.execute('PRAGMA quick_check(1)').fetchone()[0], 'ok')
        storage.set_kv(self.data_dir, 'after_recover', {'alive': 1})
        self.assertEqual(storage.get_kv(self.data_dir, 'after_recover'), {'alive': 1})

    def test_future_schema_version_is_not_quarantined(self):
        with open_db(self.data_dir) as conn:
            conn.execute(f'PRAGMA user_version = {SCHEMA_VERSION + 10}')
        close_wal_keeper(self.data_dir)

        with self.assertRaises(UnsupportedSchemaVersionError):
            ensure_healthy_db(self.data_dir)
        backups = list(self.data_dir.glob('board-state.sqlite3.corrupt-*.bak'))
        self.assertEqual(backups, [])


if __name__ == '__main__':
    unittest.main()
