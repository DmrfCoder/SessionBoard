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

    def test_last_team_preset_normalization(self):
        for raw, expected in ((None, ''), ('', ''), ('  team-1  ', 'team-1'), ('x' * 128, 'x' * 128)):
            self.assertEqual(sessions.normalize_last_team_preset_id(raw), expected)
        for raw in (1, True, [], {}, 'x' * 129, 'team\n', '\x00team', 'team\x7f', 'team\x85'):
            with self.subTest(raw=raw), self.assertRaisesRegex(ValueError, '^last_team_preset_id$'):
                sessions.normalize_last_team_preset_id(raw)

    def test_last_team_preset_persists_clears_and_preserves_other_preferences(self):
        self.assertTrue(sessions.save_ui_preferences(self.board, ['desktop'], 1, last_team_preset_id='  team-1  '))
        before = sessions.load_ui_preferences(self.board)
        self.assertEqual(before['last_team_preset_id'], 'team-1')
        self.assertGreater(before['last_team_preset_updated_at'], 0)
        self.assertFalse(sessions.save_ui_preferences(self.board, last_team_preset_id='team-1'))
        fresh = SimpleNamespace(lock=Lock())
        self.assertEqual(sessions.load_ui_preferences(fresh), before)
        self.assertTrue(sessions.save_ui_preferences(fresh, last_team_preset_id=None))
        after = sessions.load_ui_preferences(fresh)
        self.assertEqual(after['last_team_preset_id'], '')
        self.assertGreater(after['last_team_preset_updated_at'], before['last_team_preset_updated_at'])
        self.assertEqual(after['computer_order'], ['desktop'])
        public = sessions.load_ui_preferences(fresh, include_known_computers=False)
        self.assertNotIn('last_team_preset_id', public)
        self.assertNotIn('last_team_preset_updated_at', public)

    def test_corrupt_last_team_preset_does_not_discard_other_preferences(self):
        import json
        for value in ([], 'bad\n', 'x' * 129):
            (self.data / sessions.UI_PREFERENCES_FILENAME).write_text(json.dumps({
                'computer_order': ['desktop'], 'last_team_preset_id': value,
                'last_team_preset_updated_at': 42}))
            prefs = sessions.load_ui_preferences(SimpleNamespace(lock=Lock()))
            self.assertEqual(prefs['computer_order'], ['desktop'])
            self.assertEqual(prefs['last_team_preset_id'], '')
            self.assertEqual(prefs['last_team_preset_updated_at'], 0)

    def test_last_team_preset_timestamp_validation_and_omitted_field(self):
        import json
        for stamp in (42, -1, True, 1.5, '42', 10**15 + 1):
            (self.data / sessions.UI_PREFERENCES_FILENAME).write_text(json.dumps({
                'last_team_preset_id': 'team-1', 'last_team_preset_updated_at': stamp}))
            board = SimpleNamespace(lock=Lock())
            prefs = sessions.load_ui_preferences(board)
            self.assertEqual(prefs['last_team_preset_updated_at'], 42 if stamp == 42 else 0)
            sessions.save_ui_preferences(board, computer_order=['desktop'], computer_order_updated_at=1)
            self.assertEqual(sessions.load_ui_preferences(board)['last_team_preset_id'], 'team-1')

    def test_failed_last_team_preset_persistence_does_not_publish(self):
        sessions.save_ui_preferences(self.board, last_team_preset_id='team-1')
        before = sessions.load_ui_preferences(self.board)
        with patch.object(sessions.os, 'replace', side_effect=OSError('rename failed')), \
             self.assertRaises(OSError):
            sessions.save_ui_preferences(self.board, last_team_preset_id='team-2')
        self.assertEqual(sessions.load_ui_preferences(self.board), before)
        self.assertEqual(sessions.load_ui_preferences(SimpleNamespace(lock=Lock())), before)

    def test_last_team_preset_route_permissions_and_validation(self):
        from tatai.web import routes
        from unittest.mock import Mock
        for allowed in (True, False):
            for value in ('team-1', '', None, [], 'bad\n'):
                with self.subTest(allowed=allowed, value=value):
                    handler = SimpleNamespace(server=self.board, read_browser_json=Mock(
                        return_value={'last_team_preset_id': value}), send_json=Mock())
                    with patch.object(routes, 'can_sync_private_ui_preferences', return_value=allowed):
                        routes.post_ui_preferences(handler, '', None)
                    status, body = handler.send_json.call_args.args
                    self.assertEqual(status, 403 if not allowed else 400 if isinstance(value, list) or value == 'bad\n' else 200)
                    if status == 400:
                        self.assertEqual(body['error'], 'last_team_preset_id')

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
