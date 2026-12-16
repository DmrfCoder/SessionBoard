from pathlib import Path
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

import session_hosts

from tatai import paths
from tatai.core import board as core_board, final_gate, schedule_store, team_orchestrator, teams, transcripts
from tatai.integrations.channel import Delivery
from tatai.integrations.feishu.service import FeishuService
from tatai.web.handlers import worktree as handlers
from tests.test_worktree_core import GitWorktreeFixture


SID = '55555555-1111-4111-8111-111111111111'
WORKER = '55555555-2222-4222-8222-222222222222'
REQ = 'worktree_post_deploy_batch_record'
HANDOFF = '修改已完成。\n\n<tower-deploy-after-merge>发布网页并核验首页</tower-deploy-after-merge>'
REPORT = '已发布，首页健康核验通过。验收入口 https://tower.example/。'


class WorktreeDeployReportFlowTests(GitWorktreeFixture):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(paths, 'DATA_DIR', self.data))
        self.enterContext(patch.object(session_hosts, 'DB', self.data / 'session-hosts.sqlite3'))
        self.addCleanup(teams._invalidate_cache)
        _, cwd = self.create(SID)
        self.now = time.time()
        self.task = {'session_id': SID, 'cwd': str(cwd), 'provider': 'codex', 'title': '发布网页',
                     'status': 'running', 'created_at': self.now - 20, 'last_activity_at': self.now}
        self.board = SimpleNamespace(
            lock=threading.RLock(), worktree_store=self.store, sessions={SID: self.task},
            followups={}, pending_cli_followups={}, rollout_paths={}, read_markers={},
            bump_event_seq=Mock(), record_followup_request=Mock(), _feishu_service=Mock(),
        )
        self.notify = self.enterContext(patch.object(core_board, '_notify_feishu'))
        self.enterContext(patch.object(core_board, 'persist_observed'))
        self.enterContext(patch.object(team_orchestrator, 'persist_observed'))
        self.merge = self.enterContext(patch.object(handlers, 'dispatch_ready_worktree_auto_merges'))
        self.feishu = FeishuService(self.board)
        self.settings = {'enabled': True, 'categories': {'completion': True}}
        self.channel = Mock()
        self.channel.deliver.return_value = Delivery('feishu', 'completion')
        self.feishu._state['started_at'] = self.now - 30

    def scan(self, answer):
        with patch.object(self.feishu, '_read_final_message', return_value={
            'text': answer, 'timestamp': self.task.get('completed_at', self.now), 'role': 'assistant',
        }):
            self.feishu._scan_task_completion(self.task, self.settings, self.channel)

    def wait_for_team(self):
        for worker in threading.enumerate():
            if worker.name == f'team-orch-{SID[:8]}':
                worker.join(5)
                self.assertFalse(worker.is_alive())
        self.assertFalse(team_orchestrator.is_team_run_active(SID))

    def stage_report(self, *, role_id='lead'):
        request = self.store.get_worktree(SID)['meta']['deferred_deploy']
        self.store.update_worktree_meta(SID, {
            'auto_merge_armed': False, 'deferred_deploy': {**request, 'requested': False},
            'deploy_handoff': {
                'batch_id': 'batch', 'state': 'settled', 'request_at': request['at'],
                'request': {**request, 'role_id': role_id}, 'continuation_state': 'dispatching',
            },
            'pending_post_deploy_continuation': {
                'mode': 'report', 'batch_id': 'batch', 'request_id': REQ, 'claimed': True,
            },
        })

    def assert_waiting(self):
        self.assertTrue(handlers.awaiting_post_deploy_report(self.board, SID))
        self.assertFalse(self.task['app_unread'])
        projected = dict(self.task)
        record = self.store.get_worktree(SID)
        handlers.project_deploy_activity(self.board, projected, record)
        self.assertEqual(projected['status'], 'running')
        self.assertTrue(projected['worktree_deploy_running'])
        self.scan(HANDOFF)
        self.channel.deliver.assert_not_called()
        self.notify.assert_not_called()

    def test_team_handoff_and_readonly_report_only_notifies_after_final_reply(self):
        cfg = teams.daily_dev_preset()
        cfg['final_gate']['enabled'] = False
        teams.enable_team_session(SID, cfg, virtual_root=True)
        team_orchestrator.start_team_turn(
            self.board, SID, prompt='修改网页', worker_executor=lambda *_: (HANDOFF, WORKER),
        )
        self.wait_for_team()
        self.assert_waiting()
        reply = next(e for e in reversed(teams.list_ledger_entries(SID)) if e['entry_kind'] == 'role_reply')
        self.assertEqual(self.store.get_worktree(SID)['meta']['deferred_deploy']['role_id'], reply['role_id'])
        self.merge.assert_called_once_with(self.board)
        self.stage_report(role_id=reply['role_id'])
        cfg['entry_role'] = 'coder'
        cfg['final_gate']['enabled'] = True
        teams.update_team_session_config(SID, cfg)
        self.assertEqual(teams.entry_role_id(teams.get_team_session(SID)['config']), 'coder')

        def report(role, full_prompt, instruction):
            state = teams.get_team_session(SID)['state']
            self.assertTrue(state['turn_read_only'])
            self.assertEqual(state['active_internal_worktree_task'], 'post_deploy_report')
            self.assertEqual(role['id'], reply['role_id'])
            self.assertIn('实际部署回执', instruction)
            return REPORT + '\n<tower-delegate to="coder">再次发布</tower-delegate>', WORKER

        executor = Mock(side_effect=report)
        with (
            patch.object(final_gate, 'evaluate') as gate,
            patch.object(handlers, 'arm_worktree_auto_merge') as arm,
        ):
            team_orchestrator.start_team_turn(
                self.board, SID, prompt='实际部署回执：健康核验通过', request_id=REQ,
                user_meta={'internal_worktree_task': 'post_deploy_report'}, worker_executor=executor,
                require_idle=True,
            )
            self.wait_for_team()
            gate.assert_not_called()
            arm.assert_not_called()
        executor.assert_called_once()
        self.merge.assert_called_once()
        self.assertFalse(handlers.awaiting_post_deploy_report(self.board, SID))
        self.assertTrue(self.task['app_unread'])
        self.assertEqual(teams.get_team_session(SID)['state']['last_user_prompt'], '修改网页')
        ledger = teams.list_ledger_entries(SID)
        self.assertEqual([entry['text'] for entry in ledger if entry['entry_kind'] == 'user'], ['修改网页'])
        self.assertFalse(ledger[-1]['meta']['is_intermediate'])
        self.assertIn(REPORT, ledger[-1]['text'])
        self.assertNotIn('<tower-delegate', ledger[-1]['text'])
        self.notify.assert_called_once_with(self.board)
        self.scan(REPORT)
        self.scan(REPORT)
        self.channel.deliver.assert_called_once()

    def test_single_model_handoff_and_report_use_the_same_notification_boundary(self):
        handlers.arm_worktree_auto_merge(self.board, SID, request_id='original')
        self.board.followups[SID] = {'client_request_id': 'original', 'status': 'running'}
        with (
            patch.object(transcripts, 'read_raw_host_transcript', return_value={'messages': [
                {'role': 'assistant', 'text': HANDOFF, 'phase': 'final_answer', 'timestamp': time.time() + 1},
            ]}),
            patch.object(core_board, 'wake_worktree_waiters'),
        ):
            core_board.Board.update_followup(self.board, SID, status='completed')
            self.assert_waiting()
            self.stage_report()
            self.board.followups[SID] = {
                'client_request_id': REQ, 'status': 'running',
                'original_prompt': '<tower-post-deploy-report>实际部署回执</tower-post-deploy-report>',
            }
            core_board.Board.update_followup(self.board, SID, status='completed')
        self.assertFalse(handlers.awaiting_post_deploy_report(self.board, SID))
        self.assertTrue(self.task['app_unread'])
        self.notify.assert_called_once_with(self.board)
        self.scan(REPORT)
        self.channel.deliver.assert_called_once()

    def test_native_rollout_completion_quiets_handoff_before_exposing_completed(self):
        handlers.arm_worktree_auto_merge(self.board, SID, request_id='native-original')
        self.board.excluded_sessions = set()
        self.task.update(turn_id='native-turn', app_unread=True)
        when = time.time()
        with (
            patch.object(transcripts, 'read_raw_host_transcript', return_value={'messages': [
                {'role': 'assistant', 'text': HANDOFF, 'phase': 'final_answer', 'timestamp': when},
            ]}),
            patch.object(core_board, 'wake_worktree_waiters'),
            patch.object(core_board.cli_continuations, 'root_for_child', return_value=None),
        ):
            core_board.Board.record_rollout_event(self.board, SID, 'task_complete', when, turn_id='native-turn')
        self.assert_waiting()

    def test_explicit_deploy_without_auto_merge_keeps_normal_completion(self):
        self.store.update_worktree_meta(SID, {'auto_merge_on_complete': False})
        handlers.arm_worktree_auto_merge(self.board, SID, prompt='发布到生产', request_id='original')
        self.board.followups[SID] = {'client_request_id': 'original', 'status': 'running'}
        self.assertTrue(self.store.get_worktree(SID)['meta']['deferred_deploy']['requested'])
        with patch.object(core_board, 'wake_worktree_waiters'):
            core_board.Board.update_followup(self.board, SID, status='completed')
        self.assertFalse(handlers.awaiting_post_deploy_report(self.board, SID))
        self.assertTrue(self.task['app_unread'])
        self.notify.assert_called_once_with(self.board)
        self.scan('修改已完成，请手动合回。')
        self.channel.deliver.assert_called_once()

    def test_wait_releases_on_terminal_failures_and_manual_intervention(self):
        request = {'requested': True, 'source': 'user_prompt', 'at': self.now, 'turn_at': self.now}
        for state in ('queued', 'merging', 'resolving_conflict', 'conflict_returning', 'blocked', 'failed', 'skipped'):
            with self.subTest(state=state):
                self.store.update_worktree_meta(SID, {
                    'deferred_deploy': request, 'auto_merge_armed': True, 'auto_merge': {'state': state},
                })
                self.assertEqual(handlers.awaiting_post_deploy_report(self.board, SID),
                                 state not in {'blocked', 'failed', 'skipped'})
        for handoff in (
            {'state': 'dismissed'}, {'state': 'settled', 'continuation_state': 'failed'},
            {'state': 'started', 'deferred_install': {'status': 'waiting'}},
            {'state': 'started', 'request': {'source': 'merged_since_deploy'}},
        ):
            with self.subTest(handoff=handoff):
                self.store.update_worktree_meta(SID, {
                    'deploy_handoff': {'request_at': self.now, 'batch_id': 'batch', **handoff},
                    'pending_post_deploy_continuation': {'mode': 'report', 'batch_id': 'batch'},
                })
                self.assertFalse(handlers.awaiting_post_deploy_report(self.board, SID))
        for action in ('user_stop', 'user_followup'):
            with self.subTest(action=action), patch.object(schedule_store, 'pause_session_watches', return_value=[]):
                self.store.update_worktree_meta(SID, {
                    'deploy_handoff': {'request_at': self.now, 'batch_id': 'batch', 'state': 'settled'},
                    'post_deploy_continue_reset_at': None,
                    'pending_post_deploy_continuation': {'mode': 'report', 'batch_id': 'batch'},
                })
                self.assertTrue(handlers.awaiting_post_deploy_report(self.board, SID))
                team_orchestrator.pause_associated_watches(self.board, SID, reason='manual', paused_by=action)
                self.assertFalse(handlers.awaiting_post_deploy_report(self.board, SID))
                self.assertIsNone(self.store.get_worktree(SID)['meta']['pending_post_deploy_continuation'])
