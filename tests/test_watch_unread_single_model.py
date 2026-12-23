"""A scheduled watch handoff does not create new business activity."""
from pathlib import Path
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import session_hosts
from tatai import paths, storage
from tatai.core import dispatch, schedule_store, turn_triggers
from tatai.core.board import Board, reconcile_active_watch_unread
from tatai.core.schedule_engine import ScheduleEngine
from tatai.web.handler import Handler
from tatai.web.handlers import worktree

SID = 'fa55bad5-57d0-45f9-8975-7cc288c7f369'


class SingleModelWatchUnreadTests(unittest.TestCase):
    def setUp(self):
        self.data = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.multiple(
            paths, DATA_DIR=self.data, CREATED_THREADS_FILE=self.data / 'created.json',
            ARCHIVED_FILE=self.data / 'archived.json', READ_MARKERS_FILE=self.data / 'read.json',
            FOLLOWUP_REQUESTS_FILE=self.data / 'requests.json',
        ))
        self.enterContext(patch.multiple(session_hosts, DATA_DIR=self.data, DB=self.data / 'hosts.sqlite3'))
        self.board = self.enterContext(Board(('127.0.0.1', 0), Handler))
        self.at = time.time() - 50
        self.board.sessions[SID] = self.make_task(SID)
        self.task = self.board.sessions[SID]
        self.enterContext(patch('tatai.core.board.wake_worktree_waiters'))
        self.notify = self.enterContext(patch('tatai.core.board._notify_feishu'))

    def make_task(self, sid, **fields):
        return dict({
            'session_id': sid, 'provider': 'codex', 'status': 'completed',
            'title': '查询进度', 'observed_by_board': True, 'last_activity_at': self.at,
            'created_at': self.at - 10, 'updated_at': self.at, 'app_unread': False,
        }, **fields)

    def run_turn(self, source, *, background, watch, unread=False, viewed=False, error=False):
        self.task.update(last_activity_at=self.at, updated_at=self.at, status='completed',
                         app_unread=unread, turn_id='previous', last_event='task_complete')
        self.task.pop('last_error', None)
        self.board.read_markers[SID] = 0 if unread else self.at
        self.board.viewed_markers[SID] = self.at if viewed else 0
        started_at = time.time()
        self.board.followups[SID] = {
            'status': 'starting', 'submitted_at': started_at, 'client_request_id': 'request-current',
            **({'system_trigger_kind': 'async_watch', 'input_kind': 'scheduled'} if background else {}),
        }
        if source == 'rollout':
            self.board.record_rollout_event(SID, 'task_started', started_at, turn_id='current')
        else:
            self.board.update_followup(SID, status='running', turn_id='current')
        if background:
            self.assertEqual(self.task['last_activity_at'], self.at)
            self.assertIs(self.task['app_unread'], unread)
            self.assertEqual(self.task['_active_background_turn_kind'], 'async_watch')

        def armed_at(_sid):
            self.assertFalse(self.board.lock._is_owned())
            return time.time() if watch else None

        with patch.object(schedule_store, 'session_watch_armed_at', side_effect=armed_at):
            if source == 'rollout':
                self.board.record_rollout_event(SID, 'task_complete', time.time(), turn_id='current')
            elif error:
                self.board.update_followup(SID, status='failed', error='查询接口报错')
            else:
                self.board.update_followup(SID, status='completed')
        self.assertEqual(self.task['status'], 'completed')
        self.assertEqual(self.task['last_turn_trigger_kind'], 'async_watch' if background else 'human')
        for name in ('_active_background_turn_kind', '_bg_prev_activity_at', '_bg_prev_app_unread'):
            self.assertNotIn(name, self.task)

    def assert_unread_view(self, unread, viewed):
        actual = worktree.business_session_unread(self.task, self.board.read_markers[SID])
        self.assertIs(actual, unread)
        self.assertIs(worktree.business_session_unread_viewed(
            self.task, self.board.viewed_markers[SID], unread=actual,
        ), viewed)

    def test_background_handoff_preserves_read_unread_and_viewed_activity(self):
        for source in ('followup', 'rollout'):
            for unread, viewed in ((False, False), (True, False), (True, True)):
                with self.subTest(source=source, unread=unread, viewed=viewed):
                    self.run_turn(source, background=True, watch=True, unread=unread, viewed=viewed)
                    self.assertEqual(self.task['last_activity_at'], self.at)
                    self.assertIs(self.task['app_unread'], unread)
                    self.assert_unread_view(unread, viewed)
        self.notify.assert_not_called()

    def test_final_and_human_watch_handoff_still_create_unread(self):
        for source in ('followup', 'rollout'):
            for background, watch in ((True, False), (False, True)):
                with self.subTest(source=source, background=background):
                    self.run_turn(source, background=background, watch=watch, unread=True, viewed=True)
                    self.assertGreater(self.task['last_activity_at'], self.at)
                    self.assert_unread_view(True, False)

    def test_failed_background_followup_raises_unread(self):
        self.run_turn('followup', background=True, watch=True, error=True)
        self.assertGreater(self.task['last_activity_at'], self.at)
        self.assert_unread_view(True, False)
        self.notify.assert_called_once_with(self.board)

    def test_rollout_followup_duplicate_does_not_revive_a_silent_handoff(self):
        self.run_turn('rollout', background=True, watch=True)
        with patch.object(schedule_store, 'session_watch_armed_at', return_value=None):
            self.board.update_followup(SID, status='completed')
            self.board.record_rollout_event(SID, 'task_complete', time.time(), turn_id='current')
        self.assertEqual(self.task['last_activity_at'], self.at)
        self.assert_unread_view(False, False)

    def test_exact_durable_trigger_identifies_followup_without_live_metadata(self):
        job = {'job_id': 'sched_0123456789ab', 'watch_meta': {}}
        trigger = turn_triggers.build_async_watch_trigger(job, {}, prompt='巡检', context={})
        turn_triggers.record_turn_trigger(SID, 'opaque-request', trigger)
        self.board.followups[SID] = {'status': 'starting', 'client_request_id': 'opaque-request',
                                    'submitted_at': time.time()}
        self.board.update_followup(SID, status='running')
        self.assertEqual(self.task['_active_background_turn_kind'], 'async_watch')
        self.assertEqual(self.task['last_activity_at'], self.at)

    def test_restart_preserves_background_source_and_repairs_only_legacy_human_unread(self):
        self.run_turn('followup', background=True, watch=True)
        self.board.read_markers.clear()  # An old read marker is not what suppresses the repair.
        legacy = '0454128d-e29a-466c-86d5-4c6a4a13b8bc'
        team = '70702794-d59e-4e69-82bc-1b3565a8476a'
        self.board.sessions[legacy] = self.make_task(legacy)
        self.board.sessions[team] = self.make_task(team)
        self.board.save_observed_sessions()
        self.assertEqual(storage.get_all_session_prefs(self.data, 'observed_turn_source')[SID]
                         ['turn_source']['kind'], 'async_watch')
        armed_at = time.time()
        team_summary = {team: {'public': {'enabled': True, 'last_turn_outcome': 'awaiting_async',
                                         'last_turn_trigger_kind': 'async_watch'}}}
        with patch.object(schedule_store, 'active_watch_armed_times',
                          return_value={sid: armed_at for sid in (SID, legacy, team)}), \
                patch('tatai.core.teams.all_team_summaries', return_value=team_summary):
            with Board(('127.0.0.1', 0), Handler) as restored:
                self.assertEqual(restored.sessions[SID]['last_turn_trigger_kind'], 'async_watch')
                self.assertFalse(restored.sessions[SID]['app_unread'])
                self.assertTrue(restored.sessions[legacy]['app_unread'])
                self.assertFalse(restored.sessions[team]['app_unread'])
                reconcile_active_watch_unread(restored)
                self.assertFalse(restored.sessions[SID]['app_unread'])

    def test_running_watch_restores_its_snapshot_after_restart(self):
        self.task['app_unread'] = True
        self.board.followups[SID] = {'status': 'starting', 'system_trigger_kind': 'async_watch',
                                    'submitted_at': time.time()}
        self.board.record_rollout_event(SID, 'task_started', time.time(), turn_id='running')
        self.board.save_observed_sessions()
        with Board(('127.0.0.1', 0), Handler) as restored:
            task = restored.sessions[SID]
            self.assertEqual(task['_active_background_turn_kind'], 'async_watch')
            self.assertEqual(task['_bg_prev_activity_at'], self.at)
            self.assertTrue(restored.mark_read(SID))
            with patch.object(schedule_store, 'session_watch_armed_at', return_value=time.time()):
                restored.record_rollout_event(SID, 'task_complete', time.time(), turn_id='running')
            self.assertEqual(task['last_activity_at'], self.at)
            self.assertFalse(task['app_unread'])
            self.assertNotIn('_active_background_turn_kind', task)

    def test_scheduled_cli_reservation_and_live_state_keep_trigger_kind(self):
        request_id = 'schedule_test'
        trigger = turn_triggers.build_async_watch_trigger(
            {'job_id': 'sched_0123456789ab', 'watch_meta': {}}, {}, prompt='巡检', context={},
        )
        engine = object.__new__(ScheduleEngine)
        engine.board = self.board
        engine.clock = time.time
        engine._reserve_followup = Mock()
        engine._check = Mock()
        engine.followup_dispatcher = None
        record = {'managed_by_tower': True, 'status': 'active', 'worktree_path': str(self.data / 'checkout')}

        def launch(board, sid, **values):
            state = board.followups[sid]
            self.assertEqual(state['system_trigger_kind'], 'async_watch')
            self.assertEqual(state['input_kind'], 'scheduled')
            board.sessions[sid].update(status='running', last_activity_at=time.time())
            board.followups[sid] = {'status': 'starting', 'client_request_id': values['request_id']}
            return object()

        with patch.object(dispatch, 'launch_codex_followup', side_effect=launch), \
             patch.object(worktree, 'bound_worktree', return_value=record), \
             patch.object(worktree, 'worktree_deploy_prompt', side_effect=lambda text, *_args, **_opts: text), \
             patch.object(worktree, 'arm_worktree_auto_merge') as arm:
            self.assertTrue(engine._start_host(
                SimpleNamespace(), SID, 'codex', {'prompt': '合并部署'}, '合并部署', request_id, trigger,
            ))
        self.assertEqual(self.board.followups[SID]['system_trigger_kind'], 'async_watch')
        self.assertEqual(self.board.followups[SID]['intent_source'], 'schedule')
        self.assertEqual(self.task['last_activity_at'], self.at)
        self.assertIs(arm.call_args.kwargs['allow_prompt_deploy_intent'], False)
