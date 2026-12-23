import os
from pathlib import Path
from threading import Lock
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tatai import paths
from tatai.core.board import Board
from tatai.web.handlers import sessions


class UiPreferencesPersistenceTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data = Path(tmp.name)
        override = patch.object(paths, 'DATA_DIR', self.data)
        override.start()
        self.addCleanup(override.stop)
        self.board = SimpleNamespace(lock=Lock(), sessions={'sid': {'title': 'Old title'}})

    def test_board_accept_backlog(self):
        self.assertEqual(Board.request_queue_size, 64)

    def test_peers_are_loaded_once_per_file_version(self):
        store = sessions.PeerStore(self.data)
        record = {'agent_id': 'desktop', 'slug': 'desktop', 'alias': 'First',
                  'agent_public': 'fixture-public', 'device_private_pkcs8': 'fixture-private'}
        store.save([record])
        with patch.object(sessions.PeerStore, 'load', autospec=True, side_effect=sessions.PeerStore.load) as load:
            for _ in range(2):
                peers = sessions.load_ui_preferences(self.board)['known_computers']
                self.assertEqual(peers, [{'agent_id': 'desktop', 'slug': 'desktop', 'alias': 'First'}])
            self.assertEqual(load.call_count, 1)
            store.save([{**record, 'alias': 'Later'}])
            self.assertEqual(sessions.load_ui_preferences(self.board)['known_computers'][0]['alias'], 'Later')
            store._path().unlink()
            self.assertEqual(sessions.load_ui_preferences(self.board)['known_computers'], [])
            self.assertEqual(load.call_count, 3)

    def test_prefs_title_and_pin_release_board_lock_during_persistence(self):
        fsync = os.fsync
        replace = os.replace

        def unlocked_fsync(fd):
            self.assertFalse(self.board.lock.locked())
            return fsync(fd)

        def unlocked_replace(src, dst):
            self.assertFalse(self.board.lock.locked())
            return replace(src, dst)

        with patch.object(sessions.os, 'fsync', side_effect=unlocked_fsync) as sync, \
             patch.object(sessions.os, 'replace', side_effect=unlocked_replace) as rename, \
             patch.object(sessions, '_schedule_codex_title_sync'):
            self.assertTrue(sessions.save_ui_preferences(self.board, ['desktop'], 1))
            self.assertTrue(sessions.set_custom_session_title(self.board, 'sid', 'New title')[0])
            self.assertTrue(sessions.set_pinned_session(self.board, 'sid', True)[0])
        self.assertEqual(sync.call_count, 3)
        self.assertEqual(rename.call_count, 3)

    def test_failed_rename_does_not_publish_a_title_or_leave_a_temp_file(self):
        with patch.object(sessions.os, 'replace', side_effect=OSError('rename failed')), \
             self.assertRaisesRegex(OSError, 'rename failed'):
            sessions.set_custom_session_title(self.board, 'sid', 'New title')
        self.assertEqual(sessions.load_custom_titles(self.board), {})
        self.assertEqual(list(self.data.iterdir()), [])
