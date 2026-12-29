"""Offline regression coverage for explicit and fallback memory-removal logs."""
import ast
from contextlib import ExitStack
import json
from pathlib import Path
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
from tatai.core import board
from tatai.hosts.codex import watch
from tatai.web.handlers import codex

SID = '01000000-0000-4000-8000-000000000001'


class SessionRemovalLoggingTests(unittest.TestCase):
    def server(self, tracked=True, **row):
        lock = threading.RLock()
        sessions = {SID: dict(session_id=SID, provider='codex', status='completed',
                              created_at=1, **row)}
        if tracked:
            sessions = board._TrackedSessionsMap(sessions, lock=lock)
        return SimpleNamespace(lock=lock, sessions=sessions, excluded_sessions=set(),
                               followups={SID: {'status': 'pending'}}, rollout_paths={}, read_markers={},
                               observed_since=float('inf'),
                               _codex_watch_state={'offsets': {}, 'active_turns': {},
                                                   'stats_by_session': {}, 'active': False})

    def assert_removal(self, logs, reason, source, excluded=None):
        self.assertEqual(len(logs.output), 1)
        for field in ('session_removed_from_memory', f'session_id={SID}', 'provider=codex',
                      f'reason={reason}', f'source={source}'):
            self.assertIn(field, logs.output[0])
        if excluded is not None:
            self.assertIn(f'excluded={excluded}', logs.output[0])

    def test_metadata_pruning_paths(self):
        for tracked in (True, False):
            for reason, result, row in (
                ('codex_ephemeral_thread', {'thread': {'ephemeral': True}}, {}),
                ('codex_stale_missing_rollout', {'error': 'thread not loaded'}, {'observed_by_board': True}),
                ('codex_transient_expired', {'thread': {'name': 'task', 'cwd': '/tmp'}}, {}),
            ):
                with self.subTest(tracked=tracked, reason=reason):
                    server = self.server(tracked, **row)
                    with patch.object(watch, '_load_metadata_projects', return_value=(False, ())), \
                            patch.object(watch, '_find_codex_rollout', return_value=None), \
                            patch.object(watch, 'query_app_server', return_value=[result]) as rpc, \
                            patch.object(watch, 'persist_observed') as persist, \
                            self.assertLogs(board._LOG, level='INFO') as logs:
                        watch.refresh_display_metadata_once(server, now=1000)
                    self.assert_removal(logs, reason, 'codex.watch.refresh_display_metadata_once',
                                        reason != 'codex_transient_expired')
                    self.assertNotIn(SID, server.sessions)
                    self.assertNotIn(SID, server.followups)
                    self.assertEqual(SID in server.excluded_sessions, reason != 'codex_transient_expired')
                    rpc.assert_called_once()
                    persist.assert_called_once_with(server)

    def test_rollout_child_and_subagent_paths(self):
        for reason in ('merged_cli_child', 'codex_subagent_meta'):
            with self.subTest(reason=reason), tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
                server = self.server()
                path = Path(tmp) / 'rollout.jsonl'
                path.write_text(json.dumps(dict(timestamp='2026-12-29T00:00:00Z',
                                                type='session_meta', payload={})) + '\n')
                stack.enter_context(patch.object(watch, '_collect_rollout_candidates',
                                                 return_value=[(1, 1, path, path.stat(), SID)]))
                stack.enter_context(patch.object(watch.cli_continuations, 'root_for_child',
                                                 return_value='root' if reason == 'merged_cli_child' else None))
                stack.enter_context(patch.object(watch.teams, 'root_for_worker_session', return_value=None))
                stack.enter_context(patch.object(watch.teams, 'has_team_history', return_value=True))
                stack.enter_context(patch.object(watch, 'is_subagent_meta',
                                                 return_value=reason == 'codex_subagent_meta'))
                stack.enter_context(patch.object(watch, 'sync_codex_app_unread'))
                persist = stack.enter_context(patch.object(watch, 'persist_observed'))
                with self.assertLogs(board._LOG, level='INFO') as logs:
                    watch.poll_rollouts_once(server)
                self.assert_removal(logs, reason, 'codex.watch.watch_rollouts',
                                    True if reason == 'codex_subagent_meta' else None)
                self.assertNotIn(SID, server.sessions)
                self.assertEqual(SID in server.excluded_sessions, reason == 'codex_subagent_meta')
                self.assertEqual(SID in server.followups, reason == 'merged_cli_child')
                persist.assert_called_once_with(server)

    def test_codex_hook_exclusions_and_missing_are_quiet(self):
        for reason, payload in (
            ('codex_ephemeral_or_no_transcript_hook', {'ephemeral': True}),
            ('codex_ephemeral_or_no_transcript_hook', {'transcript_path': ''}),
            ('ignored_background_session', {'prompt': 'tower-probe'}),
        ):
            with self.subTest(reason=reason, payload=payload):
                server = self.server()
                handler = SimpleNamespace(server=server)
                event = dict(session_id=SID, provider='codex', hook_event_name='UserPromptSubmit', **payload)
                with patch.object(codex, 'persist_observed') as persist:
                    with self.assertLogs(board._LOG, level='INFO') as logs:
                        codex.CodexHandlers.record_plugin_activity(handler, event)
                    self.assert_removal(logs, reason, 'web.handlers.codex.record_plugin_activity', True)
                    persist.assert_called_once_with(server)
                    self.assertNotIn(SID, server.sessions)
                    self.assertNotIn(SID, server.followups)
                    self.assertIn(SID, server.excluded_sessions)
                    persist.reset_mock()
                    with self.assertNoLogs(board._LOG, level='INFO'):
                        codex.CodexHandlers.record_plugin_activity(handler, event)
                    persist.assert_not_called()

    def test_plain_dict_returns_original_row_and_missing_is_quiet(self):
        server = self.server(False)
        row = server.sessions[SID]
        with self.assertLogs(board._LOG, level='INFO') as logs:
            removed = board.remove_session_row(server.sessions, SID, reason='rollback', source='test.stub')
        self.assertIs(removed, row)
        self.assert_removal(logs, 'rollback', 'test.stub')
        with self.assertNoLogs(board._LOG, level='INFO'):
            self.assertIsNone(board.remove_session_row(server.sessions, SID, reason='rollback'))

    def test_direct_removal_fallbacks_warn_with_caller_and_no_missing_noise(self):
        def delete(sessions):
            del sessions[SID]
        for reason, operation in (
            ('direct_pop', lambda sessions: sessions.pop(SID)),
            ('direct_del', delete),
            ('direct_clear', lambda sessions: sessions.clear()),
            ('direct_popitem', lambda sessions: sessions.popitem()),
        ):
            with self.subTest(reason=reason):
                sessions = self.server().sessions
                with self.assertLogs(board._LOG, level='WARNING') as logs:
                    operation(sessions)
                self.assert_removal(logs, reason, 'tests/test_session_removal_logging.py:')
                self.assertFalse(sessions)
                with self.assertNoLogs(board._LOG, level='INFO'):
                    self.assertIsNone(sessions.pop(SID, None))
                    self.assertIsNone(board.remove_session_row(sessions, SID, reason='missing'))
                    sessions.clear()

    def test_scoped_modules_have_only_explicit_session_removals(self):
        # Guard all 22 migrated call sites, including the less frequent host rollback paths.
        files = ['core/dispatch.py', 'core/hook_spool.py', 'hosts/codex/watch.py',
                 'hosts/antigravity/watch.py', 'hosts/antigravity/app.py',
                 *[f'web/handlers/{name}.py' for name in ('codex', 'claude', 'antigravity', 'teams', 'worktree')]]
        calls = []
        for filename in files:
            tree = ast.parse((ROOT / 'tatai' / filename).read_text())
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                if isinstance(node.func, ast.Attribute) and ast.unparse(node.func.value).endswith('sessions'):
                    self.assertNotIn(node.func.attr, ('pop', 'clear', 'popitem'), filename)
                if isinstance(node.func, ast.Name) and node.func.id == 'remove_session_row':
                    kwargs = {kw.arg: kw.value for kw in node.keywords}
                    self.assertIn('reason', kwargs, filename)
                    self.assertIsInstance(kwargs['source'], ast.Constant, filename)
                    self.assertTrue(kwargs['source'].value, filename)
                    calls.append(node)
        self.assertEqual(len(calls), 22)


if __name__ == '__main__':
    unittest.main()
