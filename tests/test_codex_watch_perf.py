"""Codex watcher regressions for workloads with a large session history."""
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / 'scripts'))

from tatai import paths
from tatai.core.board import _TrackedSessionsMap
from tatai.hosts.codex import watch


class NoHistoryScan(_TrackedSessionsMap):
    allow_scan = True

    def __iter__(self):
        if not self.allow_scan:
            raise AssertionError('incremental poll iterated the session history')
        return super().__iter__()

    def items(self):
        if not self.allow_scan:
            raise AssertionError('incremental poll read the entire session map')
        return super().items()


class CodexWatchPerfTests(unittest.TestCase):
    def test_app_unread_watch_suppression_keeps_human_intervention(self):
        from tatai.core import schedule_store
        from tatai.web.handlers import worktree
        sid = 'watch-session'
        self.board.sessions[sid] = self.row(self.now, app_unread=False)
        state = {'electron-thread-read-state-v1': {'unreadByIdentity': {'user': {'local': [sid]}}}}
        def active():
            self.assertFalse(self.board.lock._is_owned())
            return {sid: self.now}
        with patch.object(schedule_store, 'active_watch_armed_times', side_effect=active), \
                patch.object(worktree, 'deployment_records', return_value={}):
            watch.sync_codex_app_unread(self.board, state)
            self.assertFalse(self.board.sessions[sid]['app_unread'])
            for field, value in [('last_error', '真实错误'), ('needs_input', True), ('needs_approval', True), ('pending_approvals', 1)]:
                self.board.sessions[sid][field] = value
                watch.sync_codex_app_unread(self.board, state)
                self.assertTrue(self.board.sessions[sid]['app_unread'])
                self.board.sessions[sid].pop(field)
        with patch.object(schedule_store, 'active_watch_armed_times', return_value={}), \
                patch.object(worktree, 'deployment_records', return_value={}), \
                patch('tatai.core.teams.all_team_summaries') as team_lookup:
            watch.sync_codex_app_unread(self.board, state)
        team_lookup.assert_not_called()
        self.assertTrue(self.board.sessions[sid]['app_unread'])

    def test_app_unread_keeps_watch_followups_and_respects_team_outcomes_and_read_markers(self):
        from tatai.core import schedule_store, teams
        from tatai.web.handlers import worktree

        for sid, event, prompt_at in (
            ('browser', 'browser_followup', self.now - 1),
            ('rollout', 'task_complete', self.now - 1),
            ('team-done', 'team_turn_done', self.now - 3),
            ('team-handoff', 'team_turn_done', self.now - 1),
            ('single-handoff', 'browser_followup', self.now - 3),
        ):
            self.board.sessions[sid] = self.row(self.now, last_event=event, prompt_at=prompt_at, app_unread=True)

        def team_summaries():
            self.assertFalse(self.board.lock._is_owned())
            return {
                'team-done': {'public': {'last_turn_outcome': 'completed', 'final_gate_state': None}},
                'team-handoff': {'public': {'last_turn_outcome': 'awaiting_async'}},
            }

        state = {'electron-thread-read-state-v1': {'unreadByIdentity': {'user': {
            'local': ['team-handoff', 'single-handoff'],
        }}}}
        watch_times = {sid: self.now - 2 for sid in self.board.sessions}
        self.board.sessions.allow_scan = False
        with patch.object(schedule_store, 'active_watch_armed_times', return_value=watch_times), \
                patch.object(teams, 'all_team_summaries', side_effect=team_summaries) as team_lookup, \
                patch.object(worktree, 'deployment_records', return_value={}):
            watch.sync_codex_app_unread(self.board, state)
            team_lookup.assert_called_once_with()
            for sid in ('browser', 'rollout', 'team-done'):
                self.assertTrue(self.board.sessions[sid]['app_unread'], sid)
            for sid in ('team-handoff', 'single-handoff'):
                self.assertFalse(self.board.sessions[sid]['app_unread'], sid)

            self.board.read_markers = {'browser': self.now}
            state['electron-thread-read-state-v1']['unreadByIdentity']['user']['local'].append('browser')
            watch.sync_codex_app_unread(self.board, state)
            self.assertFalse(self.board.sessions['browser']['app_unread'])
            self.board.sessions['browser']['last_activity_at'] = self.now + 1
            watch.sync_codex_app_unread(self.board, state)
            self.assertTrue(self.board.sessions['browser']['app_unread'])

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.state_file = self.root / 'global-state.json'
        self.state_file.write_text('{}', encoding='utf-8')
        self.rollouts = self.root / 'sessions'
        self.rollouts.mkdir()
        self.now = time.time()
        lock = threading.RLock()
        self.board = SimpleNamespace(
            sessions=NoHistoryScan(lock=lock), lock=lock, rollout_paths={},
            followups={}, excluded_sessions=set(), observed_since=self.now - 60,
        )
        mocks = ExitStack()
        self.addCleanup(mocks.close)
        for name, value in (('GLOBAL_STATE', self.state_file), ('SESSIONS_DIR', self.rollouts)):
            mocks.enter_context(patch.object(paths, name, value))
        mocks.enter_context(patch.object(watch, 'persist_observed'))

    def row(self, activity, **extra):
        row = {'provider': 'codex', 'status': 'completed', 'title': 'Saved title',
               'cwd': str(self.root), 'observed_by_board': True, 'last_activity_at': activity}
        row.update(extra)
        return row

    def test_cold_history_skips_rpc_and_unchanged_state_is_read_once(self):
        self.board.sessions.update({str(i): self.row(self.now - 86400) for i in range(525)})
        self.board.sessions.clear_aliases()
        read_text = Path.read_text
        with patch.object(Path, 'read_text', autospec=True, side_effect=read_text) as read, \
                patch.object(watch, 'query_app_server') as query:
            self.assertFalse(watch.refresh_display_metadata_once(self.board, now=self.now))
            self.board.sessions.allow_scan = False
            self.assertFalse(watch.refresh_display_metadata_once(self.board, now=self.now + 60))
        query.assert_not_called()
        read.assert_called_once_with(self.state_file, encoding='utf-8')

    def test_metadata_refreshes_active_new_recent_and_advanced_rows(self):
        old = self.now - 86400
        self.board.sessions.update({
            'unchanged': self.row(old),
            'advanced': self.row(old, updated_at=old + 60),
            'running': self.row(old, status='running'),
            'recent': self.row(self.now - 20),
            'pending': self.row(old),
            'launching': self.row(old, status='launching'),
            'claude': self.row(self.now, provider='claude'),
        })

        def query(requests):
            return [{'thread': {'name': req['threadId'], 'cwd': str(self.root / 'new')}}
                    for _, req in requests]

        with patch.object(watch, 'query_app_server', side_effect=query) as rpc:
            watch.refresh_display_metadata_once(self.board, now=self.now)
            self.assertEqual(
                {req['threadId'] for _, req in rpc.call_args.args[0]},
                {'running', 'recent', 'launching'},
            )
            rpc.reset_mock()
            self.board.sessions['advanced']['last_activity_at'] = old + 1
            self.board.sessions['new'] = self.row(old, title='', cwd='')
            self.board.sessions['pending']['status_pending'] = True
            self.board.sessions.allow_scan = False
            watch.refresh_display_metadata_once(self.board, now=self.now)
            self.assertEqual(
                {req['threadId'] for _, req in rpc.call_args.args[0]},
                {'advanced', 'new', 'pending'},
            )
        for sid in ('running', 'launching', 'recent', 'advanced', 'new', 'pending'):
            self.assertEqual(self.board.sessions[sid]['title'], sid)
            self.assertEqual(self.board.sessions[sid]['cwd'], str(self.root / 'new'))
        self.assertEqual(self.board.sessions['unchanged']['title'], 'Saved title')

    def test_global_project_change_updates_cold_row_without_rpc(self):
        self.board.sessions['cold'] = self.row(self.now - 86400)
        with patch.object(watch, 'query_app_server') as query:
            watch.refresh_display_metadata_once(self.board, now=self.now)
            self.board.sessions.allow_scan = False
            self.state_file.write_text(json.dumps({
                'local-projects': {'p': {'name': 'Renamed project'}},
                'thread-project-assignments': {'cold': {'projectId': 'p'}},
            }), encoding='utf-8')
            watch.refresh_display_metadata_once(self.board, now=self.now + 60)
        self.assertEqual(self.board.sessions['cold']['project_name'], 'Renamed project')
        query.assert_not_called()

    def test_caps_batch_and_retries_failed_rows_with_backoff(self):
        for i in range(65):
            self.board.sessions[str(i)] = self.row(self.now - i, title='')
        with patch.object(watch.time, 'monotonic', return_value=100) as clock, \
                patch.object(watch, 'query_app_server') as rpc:
            rpc.return_value = [{'error': 'temporary failure'}] * 64
            watch.refresh_display_metadata_once(self.board, now=self.now)
            self.assertEqual([req['threadId'] for _, req in rpc.call_args.args[0]],
                             [str(i) for i in range(64)])
            clock.return_value = 110
            rpc.return_value = [{'thread': {'name': 'Remaining task'}}]
            watch.refresh_display_metadata_once(self.board, now=self.now + 10)
            rpc.assert_called_with([('thread/read', {'threadId': '64', 'includeTurns': False})])
            clock.return_value = 120
            rpc.return_value = [{'error': 'temporary failure'}] * 64
            watch.refresh_display_metadata_once(self.board, now=self.now + 20)
            self.assertEqual(len(rpc.call_args.args[0]), 64)
            rpc.reset_mock()
            clock.return_value = 140
            self.assertFalse(watch.refresh_display_metadata_once(self.board, now=self.now + 40))
            rpc.assert_not_called()

    def test_due_rows_skipped_by_the_batch_get_a_turn_while_other_rows_stay_active(self):
        for i in range(65):
            self.board.sessions[str(i)] = self.row(self.now - i, status='running')
        with patch.object(watch.time, 'monotonic', return_value=100) as clock, \
                patch.object(watch, 'query_app_server', return_value=[{'thread': {}}] * 64) as rpc:
            watch.refresh_display_metadata_once(self.board, now=self.now)
            self.assertNotIn('64', [req['threadId'] for _, req in rpc.call_args.args[0]])
            clock.return_value = 120
            watch.refresh_display_metadata_once(self.board, now=self.now + 20)
            ids = [int(req['threadId']) for _, req in rpc.call_args.args[0]]
            self.assertEqual(len(ids), 64)
            self.assertEqual(ids, sorted(ids))
            self.assertIn(64, ids)

    def test_incremental_rollout_probe_skips_cold_files_even_when_directory_changes(self):
        def make_rollout(i):
            sid = f'019d0000-0000-7000-8000-{i:012d}'
            path = self.rollouts / f'rollout-{sid}.jsonl'
            path.write_text('{}\n', encoding='utf-8')
            return sid, path

        cold = dict(make_rollout(i) for i in range(525))
        active_sid, active = make_rollout(525)
        recent_sid, recent = make_rollout(526)
        undated_sid, undated = make_rollout(527)
        self.board.sessions.update({sid: self.row(self.now - 86400) for sid in cold})
        self.board.sessions[active_sid] = self.row(self.now - 86400, status='running')
        self.board.sessions[recent_sid] = self.row(self.now - 20)
        self.board.sessions[undated_sid] = self.row(0)
        self.board.sessions.clear_aliases()
        self.board.rollout_paths.update({**cold, active_sid: active, recent_sid: recent, undated_sid: undated})
        offsets = {path: 3 for path in self.board.rollout_paths.values()}
        state = {}
        probed = set()
        real_stat, real_scandir = os.stat, os.scandir

        def stat(path, *args, **kwargs):
            probed.add(Path(path))
            return real_stat(path, *args, **kwargs)

        @contextmanager
        def scandir(path):
            with real_scandir(path) as entries:
                yield (
                    SimpleNamespace(
                        name=entry.name, path=entry.path, is_dir=entry.is_dir,
                        stat=lambda entry=entry, **kw: stat(entry.path, **kw),
                    )
                    for entry in entries
                )

        with patch.object(watch.time, 'monotonic', return_value=100) as clock:
            watch._collect_rollout_candidates(self.board, offsets, {}, state)
            self.board.sessions.allow_scan = False
            for path in (active, recent, undated, next(iter(cold.values()))):
                with path.open('a', encoding='utf-8') as stream:
                    stream.write('{}\n')
            _, new = make_rollout(528)

            with patch.object(watch.os, 'stat', side_effect=stat), patch.object(watch.os, 'scandir', side_effect=scandir):
                clock.return_value = 219
                candidates = watch._collect_rollout_candidates(self.board, offsets, {}, state)
            self.assertFalse(probed.intersection(cold.values()))
            self.assertEqual({candidate[2] for candidate in candidates}, {active, recent, undated, new})
            self.board.sessions.allow_scan = True
            clock.return_value = 220
            candidates = watch._collect_rollout_candidates(self.board, offsets, {}, state)
            self.assertIn(next(iter(cold.values())), {candidate[2] for candidate in candidates})

    def test_running_cli_continuation_keeps_probing_its_rollout_without_a_board_row(self):
        sid = '019d0000-0000-7000-8000-000000000001'
        path = self.rollouts / f'rollout-{sid}.jsonl'
        self.board.sessions['root'] = self.row(self.now - 86400, status='running')

        def write_event(event, when):
            with path.open('a', encoding='utf-8') as stream:
                stream.write(json.dumps({
                    'timestamp': datetime.fromtimestamp(when, timezone.utc).isoformat(),
                    'type': 'event_msg', 'payload': {'type': event, 'turn_id': 'running-turn'},
                }) + '\n')
            os.utime(path, (when, when))

        with patch.object(watch.cli_continuations, 'root_for_child', return_value='root'), \
                patch.object(watch.time, 'monotonic', return_value=100) as tick, \
                patch.object(watch.time, 'time', return_value=self.now) as wall:
            write_event('task_started', self.now)
            self.assertTrue(watch.poll_rollouts_once(self.board))
            self.assertNotIn(sid, self.board.sessions)
            self.assertEqual(self.board._codex_watch_state['active_turns'][sid], 'running-turn')

            # The file grew after aging out of the recent set, with no new directory entry.
            later = self.now + watch._RECENT_SESSION_SECONDS + 1
            tick.return_value = 101
            wall.return_value = later
            write_event('task_complete', later)
            self.assertTrue(watch.poll_rollouts_once(self.board))
            self.assertAlmostEqual(self.board.sessions['root']['last_activity_at'], later, places=5)
            self.assertNotIn(sid, self.board._codex_watch_state['active_turns'])

    def test_idle_watchers_back_off(self):
        for loop, run_once, expected in (
            (watch.refresh_display_metadata, 'refresh_display_metadata_once', (60, 20)),
            (watch.watch_rollouts, 'poll_rollouts_once', (6, 2)),
            (watch.watch_observed_status, 'reconcile_observed_status', (20, 10)),
        ):
            with self.subTest(loop=loop.__name__), patch.object(watch, run_once, side_effect=[False, True]), \
                    patch.object(watch.time, 'sleep', side_effect=[None, StopIteration]) as sleep:
                with self.assertRaises(StopIteration):
                    loop(self.board)
                self.assertEqual(tuple(call.args[0] for call in sleep.call_args_list), expected)
