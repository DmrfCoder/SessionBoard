"""Verify background watch handoffs at the host hook and watcher boundaries."""

from pathlib import Path
import sys
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

import antigravity_sessions
import session_hosts
from tatai import paths
from tatai.core import schedule_store
from tatai.hosts.antigravity import watch as antigravity_watch
from tatai.hosts.codex import watch as codex_watch
from tatai.web.handler import Handler
from tatai.web.handlers import worktree


SID = 'aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee'
SNAPSHOTS = {'_active_background_turn_kind', '_bg_prev_activity_at', '_bg_prev_app_unread'}


class WatchUnreadHostsTests(unittest.TestCase):
    def make_board(self, host, sid=SID, *, unread=True, status='completed'):
        now = time.time()
        task = {'session_id': sid, 'provider': host, 'status': status, 'title': '巡检',
                'last_activity_at': now - 120, 'updated_at': now - 30, 'app_unread': unread}
        board = SimpleNamespace(
            sessions={sid: task}, followups={}, excluded_sessions=set(), lock=threading.Lock(),
            read_markers={}, viewed_markers={sid: task['last_activity_at']}, antigravity_transcripts={},
        )
        return board, task

    def outside_lock(self, board, value):
        def query(*args):
            self.assertTrue(board.lock.acquire(blocking=False), 'watch lookup must run outside board.lock')
            board.lock.release()
            return value
        return query

    def assert_silent(self, task, board, sid, unread):
        self.assertIs(task['app_unread'], unread)
        self.assertEqual(task['last_activity_at'], board.viewed_markers[sid])

    def exercise_hook(self, host):
        for kind, handoff, outcome, original_unread in (
            ('async_watch', 'new', 'ok', True),
            ('schedule', 'new', 'ok', False),
            ('async_watch', 'none', 'ok', False),
            ('async_watch', 'old', 'ok', False),
            ('async_watch', 'new', 'error', False),
            ('async_watch', 'new', 'attention', False),
            ('async_watch', 'new', 'read', True),
            ('human', 'new', 'ok', False),
        ):
            with self.subTest(host=host, kind=kind, handoff=handoff, outcome=outcome):
                board, task = self.make_board(host, unread=original_unread)
                if kind != 'human':
                    board.followups[SID] = {'system_trigger_kind': kind, 'status': 'running'}
                handler = object.__new__(Handler)
                handler.server = board
                record = getattr(handler, f'record_{host}_activity')
                start = 'PreInvocation' if host == 'antigravity' else 'UserPromptSubmit'
                event = {'session_id': SID, 'native_session_id': SID, 'subagent': False,
                         'injected_prompt': False, 'execution_num': 1}
                armed = [None]

                def query(sid):
                    self.assertEqual(sid, SID)
                    return self.outside_lock(board, armed[0])()

                with patch.object(handler, f'_finish_{host}_activity_io'), \
                        patch.object(schedule_store, 'session_watch_armed_at', side_effect=query) as lookup, \
                        patch.object(worktree, 'handoff_completion_suppressed', return_value=False):
                    record(dict(event, hook_event_name=start))
                    record(dict(event, hook_event_name='PreToolUse', tool_name='Read'))
                    lookup.assert_not_called()
                    self.assertEqual(task['last_turn_trigger_kind'], kind)
                    if kind != 'human':
                        self.assert_silent(task, board, SID, original_unread)
                        self.assertEqual(task['_active_background_turn_kind'], kind)
                    if handoff != 'none':
                        armed[0] = task['prompt_at'] + (1 if handoff == 'new' else -1)
                    if outcome == 'attention':
                        task['needs_approval'] = True
                    if outcome == 'read':
                        board.read_markers[SID] = task['last_activity_at']
                        task['app_unread'] = False
                    error = {'error': '巡检失败'} if outcome == 'error' else {}
                    record(dict(event, hook_event_name='StopFailure' if error else 'Stop', **error))
                    lookup.assert_called_once_with(SID)

                self.assertEqual(task['status'], 'completed')
                self.assertFalse(SNAPSHOTS.intersection(task))
                if kind != 'human' and handoff == 'new' and outcome in {'ok', 'read'}:
                    self.assert_silent(task, board, SID, original_unread and outcome != 'read')
                else:
                    self.assertTrue(task['app_unread'])
                    self.assertGreater(task['last_activity_at'], board.viewed_markers[SID])

    def test_antigravity_hooks(self):
        self.exercise_hook('antigravity')

    def test_claude_hooks(self):
        self.exercise_hook('claude')

    def test_antigravity_idle_verification_and_later_poll(self):
        native = 'a1b2c3d4-e5f6-4789-89ab-cdef01234567'
        sid = session_hosts.register('antigravity', native, str(paths.DATA_DIR))
        for kind, handoff, error, pending in (
            ('async_watch', True, False, False),
            ('async_watch', True, False, True),
            ('async_watch', False, False, False),
            ('async_watch', True, True, False),
            ('human', True, False, False),
        ):
            with self.subTest(kind=kind, handoff=handoff, error=error, pending=pending):
                board, task = self.make_board('antigravity', sid, status='running')
                task.update(native_session_id=native, cwd=str(paths.DATA_DIR), last_event='background_wait',
                            last_turn_trigger_kind=kind, prompt_at=time.time() - 60, status_pending=pending)
                if kind != 'human':
                    task.update(_active_background_turn_kind=kind, _bg_prev_app_unread=task['app_unread'],
                                _bg_prev_activity_at=task['last_activity_at'])
                    board.followups[sid] = {'system_trigger_kind': kind}
                if error:
                    task['last_error'] = '巡检失败'
                scan = {'native_session_id': native, 'title': task['title'], 'cwd': task['cwd'],
                        'idle': True, 'running': False, 'updated_at': task['updated_at']}
                armed = {sid: time.time() - 15} if handoff else {}
                with patch.object(antigravity_sessions, 'discover_sessions', return_value=([scan], [])), \
                        patch.object(schedule_store, 'active_watch_armed_times', side_effect=self.outside_lock(board, armed)), \
                        patch.object(antigravity_watch, 'persist_observed'), \
                        patch.object(worktree, 'deployment_records', return_value={}):
                    antigravity_watch.sync_antigravity_sessions(board)
                    self.assertEqual(task['last_event'], 'host_idle_verified')
                    self.assertFalse(SNAPSHOTS.intersection(task))
                    antigravity_watch.sync_antigravity_sessions(board)
                if kind != 'human' and handoff and not error:
                    self.assert_silent(task, board, sid, True)
                else:
                    self.assertTrue(task['app_unread'])
                    self.assertGreater(task['last_activity_at'], board.viewed_markers[sid])

    def test_codex_desktop_unread_import(self):
        for kind, handoff, needs_human, original_unread in (
            ('async_watch', True, False, False),
            ('async_watch', True, False, True),
            ('async_watch', False, False, False),
            ('async_watch', True, True, False),
            ('human', True, False, False),
        ):
            with self.subTest(kind=kind, handoff=handoff, needs_human=needs_human, unread=original_unread):
                board, task = self.make_board('codex', unread=original_unread)
                task.update(last_turn_trigger_kind=kind, prompt_at=time.time() - 60, needs_input=needs_human)
                state = {'electron-thread-read-state-v1': {'unreadByIdentity': {'user': {'local': [SID]}}}}
                armed = {SID: time.time() - 30} if handoff else {}
                with patch.object(schedule_store, 'active_watch_armed_times',
                                  side_effect=self.outside_lock(board, armed)), \
                        patch.object(codex_watch, 'persist_observed'), \
                        patch.object(worktree, 'deployment_records', return_value={}):
                    codex_watch.sync_codex_app_unread(board, state)
                if kind != 'human' and handoff and not needs_human:
                    self.assert_silent(task, board, SID, original_unread)
                else:
                    self.assertTrue(task['app_unread'])
