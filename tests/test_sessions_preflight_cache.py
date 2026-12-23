import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

from tatai import paths
from tatai.hosts.antigravity import app as antigravity_app, state as antigravity
from tatai.storage import stores
from tatai.storage.conn_pool import close_pooled_connections
from tatai.web import routes
from tatai.web.handler import BaseHandler


class SessionsPreflightCacheTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(paths, 'DATA_DIR', self.root))
        self.addCleanup(close_pooled_connections, self.root)

    def write_pref(self, base, minutes):
        stores.update_session_prefs(
            base, 'worktree', 'session', lambda current: {
                'standby_minutes': minutes, 'nested': {'label': 'original'},
            },
        )

    def test_preferences_skip_sql_and_refresh_after_write(self):
        other = self.root / 'other'
        self.addCleanup(close_pooled_connections, other)
        self.write_pref(self.root, 3)
        self.write_pref(other, 9)
        original = stores.get_all_session_prefs(self.root, 'worktree')
        original['session']['nested']['label'] = 'mutated'
        with patch.object(stores, 'open_db', wraps=stores.open_db) as open_db:
            repeated = stores.get_all_session_prefs(self.root, 'worktree')
            open_db.assert_not_called()
        self.assertEqual(repeated['session']['nested']['label'], 'original')
        self.assertEqual(stores.get_all_session_prefs(other, 'worktree')['session']['standby_minutes'], 9)
        self.write_pref(self.root, 17)
        self.assertEqual(stores.get_all_session_prefs(self.root, 'worktree')['session']['standby_minutes'], 17)

    def test_antigravity_config_only_opens_on_change(self):
        config = self.root / 'antigravity-integration.json'
        config.write_text('{"enabled":true}')
        with patch.object(Path, 'read_text', autospec=True, side_effect=Path.read_text) as read:
            self.assertTrue(antigravity._antigravity_plugin_enabled())
            self.assertTrue(antigravity._antigravity_plugin_enabled())
            read.assert_called_once()
            config.write_text('{"enabled":false}')
            self.assertFalse(antigravity._antigravity_plugin_enabled())
            self.assertEqual(read.call_count, 2)
        with patch.object(paths, 'DATA_DIR', self.root / 'other'):
            self.assertFalse(antigravity._antigravity_plugin_enabled())

    def test_sessions_skip_sync_backfill_and_reuse_pref_and_config_reads(self):
        self.write_pref(self.root, 3)
        (self.root / 'antigravity-integration.json').write_text('{"enabled":true}')
        board = SimpleNamespace(lock=threading.RLock(), sessions={}, booted_at=1)
        handler = SimpleNamespace(
            server=board, current_principal=lambda: SimpleNamespace(kind='browser', authenticated=True),
            from_local_browser=lambda: True, send_json=Mock(),
        )
        for name, result in (
            ('board_signature', 'stable'), ('_session_list_generation', (None, None, None)),
            ('_session_list_memory_snapshot', ('memory', {}, {}, {})),
            ('_session_question_cache_state', (('questions',), False)),
            ('_session_summary_rows', []), ('_installed_hosts_map', {}),
            ('load_ui_preferences', {}), ('claude_status', {}),
            ('relay_connected', False), ('codex_project_roots', {}),
            ('antigravity_mid_turn_bridge_ready', False), ('can_sync_private_ui_preferences', False),
        ):
            self.enterContext(patch.object(routes, name, return_value=result))
        self.enterContext(patch.object(routes.session_hosts, 'status', return_value={}))
        self.enterContext(patch.object(routes.cli_continuations, 'all_child_ids', return_value=()))
        self.enterContext(patch.object(routes.cli_continuations, 'all_continuations', return_value={}))
        self.enterContext(patch.object(routes.worktree, 'worktree_store', return_value=SimpleNamespace(data_dir=self.root)))
        self.enterContext(patch.object(antigravity_app, 'direct_bridge_available', return_value=True))
        self.enterContext(patch.object(antigravity, 'get_antigravity_transport_mode', return_value='app'))
        backfill = self.enterContext(patch.object(routes, 'backfill_claude_effort'))
        routes.get_sessions(handler, '/api/sessions', None)
        with patch.object(stores, 'open_db', wraps=stores.open_db) as open_db, \
             patch.object(Path, 'read_text', autospec=True, side_effect=Path.read_text) as read:
            routes.get_sessions(handler, '/api/sessions', None)
            open_db.assert_not_called()
            read.assert_not_called()
        backfill.assert_not_called()
        self.assertEqual(handler.send_json.call_args.args[0], 200)

    def test_ui_preferences_see_external_replacement(self):
        board = SimpleNamespace(lock=threading.RLock())
        config = self.root / routes.UI_PREFERENCES_FILENAME
        config.write_text('{"computer_order_updated_at":1}')
        self.assertEqual(routes.load_ui_preferences(board, include_known_computers=False)['computer_order_updated_at'], 1)
        with patch('os.open', side_effect=AssertionError('unchanged preferences reopened')):
            self.assertEqual(routes.load_ui_preferences(board, include_known_computers=False)['computer_order_updated_at'], 1)
        replacement = self.root / 'replacement.json'
        replacement.write_text('{"computer_order_updated_at":2}')
        replacement.replace(config)
        self.assertEqual(routes.load_ui_preferences(board, include_known_computers=False)['computer_order_updated_at'], 2)

    def test_relay_forward_metrics(self):
        handler = SimpleNamespace(
            current_principal=lambda: SimpleNamespace(kind='local_tool', authenticated=True),
            server=SimpleNamespace(sessions={}, lock=threading.RLock()), send_json=Mock(),
        )
        for relay, expected in ((None, {}), (object(), {}), (
            SimpleNamespace(forward_metrics=lambda: {'in_process': 2}), {'in_process': 2},
        )):
            handler.server.relay_service = lambda: relay
            routes.get_runtime_metrics(handler, '/api/runtime-metrics', None)
            self.assertEqual(handler.send_json.call_args.args[1]['relay_forward'], expected)

    def test_claude_question_304_observes_new_and_resolved_tickets(self):
        handler = object.__new__(BaseHandler)
        handler.server = SimpleNamespace(claude_waits=SimpleNamespace(pending=Mock(return_value=[])))
        handler.headers = {}
        handler.send_bytes = Mock()
        handler._send_not_modified = Mock()
        source = ({'provider': 'claude'}, None, None)
        match = Mock()
        match.group.return_value = 'session'
        with patch.object(routes, '_session_question_sources', return_value=(['session'], {'session': source})):
            routes.get_questions(handler, '', match)
            tag = handler.send_bytes.call_args.kwargs['extra_headers']['ETag']
            handler.headers['If-None-Match'] = tag
            routes.get_questions(handler, '', match)
            handler._send_not_modified.assert_called_once()
            handler.server.claude_waits.pending.return_value = [
                {'id': 'new', 'detail': {}, 'deadline': time.time() + 30},
            ]
            routes.get_questions(handler, '', match)
            self.assertIn(b'"id": "new"', handler.send_bytes.call_args.args[1])
            next_tag = handler.send_bytes.call_args.kwargs['extra_headers']['ETag']
            handler.headers['If-None-Match'] = next_tag
            handler.server.claude_waits.pending.return_value = []
            routes.get_questions(handler, '', match)
            self.assertEqual(handler.send_bytes.call_args.kwargs['extra_headers']['ETag'], tag)
