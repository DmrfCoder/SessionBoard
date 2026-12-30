from datetime import datetime, timezone
import json
from pathlib import Path
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

import session_hosts

from tatai import paths
from tatai.hosts.codex import watch as codex_watch
from tatai.core import board as core_board, dispatch, final_gate, schedule_store, team_orchestrator, teams, transcripts
from tatai.core import worktree_integrator as integration
from tatai.integrations.channel import Delivery
from tatai.integrations.feishu.channel import render
from tatai.integrations.feishu.service import FeishuService
from tatai.web.handlers import worktree as handlers
from tests.test_worktree_core import GitWorktreeFixture


SID = '55555555-1111-4111-8111-111111111111'
WORKER = '55555555-2222-4222-8222-222222222222'
REQ = 'worktree_post_deploy_batch_record'
HANDOFF = '修改已完成。\n\n<tower-deploy-after-merge>发布网页并核验首页</tower-deploy-after-merge>'
REPORT = '已发布，首页健康核验通过。验收入口 https://tower.example/。'
CANCEL = '<tower-cancel-deploy-callback batch_seq="1" />'


class WorktreeDeployReportFlowTests(GitWorktreeFixture):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(paths, 'DATA_DIR', self.data))
        self.enterContext(patch.object(session_hosts, 'DB', self.data / 'session-hosts.sqlite3'))
        self.addCleanup(teams._invalidate_cache)
        _, cwd = self.create(SID)
        self.now = time.time()
        self.task = {'session_id': SID, 'cwd': str(cwd), 'provider': 'codex', 'title': '发布网页',
                     'status': 'running', 'created_by_board': True,
                     'created_at': self.now - 20, 'last_activity_at': self.now}
        self.board = SimpleNamespace(
            lock=threading.RLock(), worktree_store=self.store, sessions={SID: self.task},
            followups={}, pending_cli_followups={}, rollout_paths={}, read_markers={},
            bump_event_seq=Mock(), record_followup_request=Mock(), _feishu_service=Mock(),
            notify_scheduler_session_idle=Mock(),
        )
        self.notify = self.enterContext(patch.object(core_board, '_notify_feishu'))
        self.enterContext(patch.object(core_board, 'persist_observed'))
        self.enterContext(patch.object(team_orchestrator, 'persist_observed'))
        self.merge = self.enterContext(patch.object(handlers, 'dispatch_ready_worktree_auto_merges'))
        self.feishu = FeishuService(self.board)
        self.settings = {'enabled': True, 'categories': {'completion': True, 'error': True}}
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

    def start_batch(self):
        record = handlers.arm_worktree_auto_merge(self.board, SID, prompt='部署到生产', request_id='deploy')
        request = record['meta']['deferred_deploy']
        row = integration.ensure_repo_integrator(self.store, self.repo)
        commit = self.git(self.repo, 'rev-parse', 'HEAD').stdout.strip()
        lease = self.store.acquire_repo_lease(str(self.repo), holder_kind='deploy', holder_id='batch', lease_ttl=120)
        source = integration._source(self.board, record, handoff={
            'request': request, 'request_at': request['at'], 'target_branch': 'main', 'merged_commit': commit,
        })
        batch = {
            'batch_id': 'batch', 'batch_seq': 1, 'batch_size': 1, 'state': 'started',
            'target_branch': 'main', 'target_commit': commit, 'post_deploy_commit': None,
            'run_session_id': None, 'lease_acquired_at': lease['acquired_at'], 'sources': [source],
        }
        with self.store._write() as conn:
            integration._save_batch(self.store, conn, row, batch, new=True)

    def finish_batch(self, **kwargs):
        self.assertTrue(integration._finish(self.board, str(self.repo), 'batch', **kwargs))

    def scan_event_driven(self, service):
        service._running = True
        service._settings = self.settings
        service._unsubscribe_sessions = Mock()
        service._cold_reconciled = True
        with patch.object(service, '_ready_channel', return_value=self.channel):
            service.scan_once()

    def assert_waiting(self):
        self.assertTrue(handlers.awaiting_post_deploy_report(self.board, SID))
        self.assertFalse(self.task['app_unread'])
        projected = dict(self.task)
        record = self.store.get_worktree(SID)
        handlers.project_deploy_activity(self.board, projected, record)
        self.assertEqual(projected['status'], 'completed')
        self.assertFalse(projected.get('worktree_deploy_running'))
        self.assertTrue(projected['handoff_report_pending'])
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

    def test_terminal_failures_release_wait_and_manual_intervention_preserves_callback(self):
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
                    'deploy_handoff': {'request_at': self.now, 'batch_id': 'batch', 'batch_seq': 1,
                                       'state': 'settled', 'integrator_session_id': 'integrator'},
                    'post_deploy_continue_reset_at': None,
                    'last_human_turn_at': self.now,
                    'pending_post_deploy_continuation': {'mode': 'report', 'batch_id': 'batch'},
                })
                self.assertTrue(handlers.awaiting_post_deploy_report(self.board, SID))
                team_orchestrator.pause_associated_watches(self.board, SID, reason='manual', paused_by=action)
                self.assertTrue(handlers.awaiting_post_deploy_report(self.board, SID))
                handlers.arm_worktree_auto_merge(self.board, SID, prompt='帮我看看部署进度')
                self.assertFalse(handlers.awaiting_post_deploy_report(self.board, SID))
                self.assertTrue(handlers.has_active_deploy_callback(self.board, SID))
                self.assertEqual(self.store.get_worktree(SID)['meta']['pending_post_deploy_continuation']['batch_id'],
                                 'batch')
        self.assertTrue(handlers.cancel_post_deploy_report_wait(self.board, SID))
        self.assertFalse(handlers.has_active_deploy_callback(self.board, SID))

    def test_followup_completion_can_notify_while_deploy_callback_is_armed(self):
        self.start_batch()
        handlers.arm_worktree_auto_merge(self.board, SID, prompt='部署进度如何', request_id='progress')
        self.board.followups[SID] = {'client_request_id': 'progress', 'status': 'running'}
        with patch.object(transcripts, 'read_raw_host_transcript', return_value={'messages': [
            {'role': 'assistant', 'text': '主干部署仍在进行。', 'phase': 'final_answer', 'timestamp': time.time() + 1},
        ]}), patch.object(core_board, 'wake_worktree_waiters'):
            core_board.Board.update_followup(self.board, SID, status='completed')
        self.assertTrue(self.task['app_unread'])
        self.assertTrue(handlers.has_active_deploy_callback(self.board, SID))
        self.notify.assert_called_once_with(self.board)
        self.scan('主干部署仍在进行。')
        self.channel.deliver.assert_called_once()
        self.assertEqual(self.channel.deliver.call_args.args[0].kind, 'completion')
        with patch.object(dispatch, 'dispatch_worktree_internal_followup') as wake:
            self.finish_batch(final_answer=REPORT)
        wake.assert_called_once()
        self.assertEqual(wake.call_args.kwargs['task_kind'], 'post_deploy_report')
        self.assertIn(REPORT, wake.call_args.args[2])
        self.assertEqual(handlers.public_worktree(self.store.get_worktree(SID))['deploy_callback']['state'], 'dispatched')

    def test_only_coordinator_final_reply_cancels_and_the_team_ledger_shows_prose(self):
        cfg = teams.daily_dev_preset()
        cfg['final_gate']['enabled'] = False
        teams.enable_team_session(SID, cfg, virtual_root=True)
        self.start_batch()
        coord = teams.coordinator_role_id(teams.get_team_session(SID)['config'])
        roles = teams.get_team_session(SID)['config']['roles']
        child = next(role for role in roles if role['id'] != coord and role['mention'] == 'coder')
        lead = next(role for role in roles if role['id'] == coord)
        for role, expected in ((child, 'armed'), (lead, 'canceled')):
            with self.subTest(role=role['id']):
                executor = Mock(return_value=(f'收到，我会说明处理结果。\n\n{CANCEL}', WORKER))
                team_orchestrator.start_team_turn(
                    self.board, SID, prompt=f'@{role["mention"]} 取消这批部署的自动回调', worker_executor=executor,
                )
                self.wait_for_team()
                replies = [entry for entry in teams.list_ledger_entries(SID) if entry['entry_kind'] == 'role_reply']
                self.assertEqual(replies[-1]['role_id'], role['id'])
                self.assertEqual(replies[-1]['text'], '收到，我会说明处理结果。')
                public = transcripts.read_transcript(self.board, SID, ledger_only=True)
                self.assertNotIn(CANCEL, repr(public['messages']))
                callback = integration.resolve_deploy_callback(self.store.get_worktree(SID))
                self.assertEqual(callback['state'], expected)
        self.assertEqual(callback['reason'], 'model_canceled')

    def test_team_stop_mentions_active_callback_once(self):
        cfg = teams.daily_dev_preset()
        teams.enable_team_session(SID, cfg, virtual_root=True)
        self.start_batch()
        with patch.object(team_orchestrator, '_abort_single_worker', return_value=False):
            body = team_orchestrator.interrupt_team_session(self.board, SID, manual=True)
        self.assertEqual(body['notice'].count('第 1 批主干部署的自动回调仍有效'), 1)
        self.assertIn('取消自动回调', body['notice'])
        self.assertTrue(handlers.has_active_deploy_callback(self.board, SID))

    def test_team_followup_drains_the_pending_callback_as_soon_as_the_turn_settles(self):
        cfg = teams.daily_dev_preset()
        cfg['final_gate']['enabled'] = False
        teams.enable_team_session(SID, cfg, virtual_root=True)
        self.start_batch()
        admitted = []

        def answer_progress(*_args):
            self.finish_batch(final_answer=REPORT)
            callback = integration.resolve_deploy_callback(self.store.get_worktree(SID))
            self.assertEqual(callback['state'], 'pending')
            return '这批部署已经完成。', WORKER

        start_team_turn = team_orchestrator.start_team_turn

        def start_or_capture(board, sid, **kwargs):
            if (kwargs.get('user_meta') or {}).get('internal_worktree_task') == 'post_deploy_report':
                admitted.append((team_orchestrator.is_team_run_active(sid), kwargs['prompt']))
                return kwargs['request_id']
            return start_team_turn(board, sid, **kwargs)

        with (
            patch.object(team_orchestrator, 'start_team_turn', side_effect=start_or_capture),
            patch.object(handlers, 'dispatch_ready_worktree_auto_merges', side_effect=integration.flush_pending_post_deploy_continuations),
        ):
            team_orchestrator.start_team_turn(self.board, SID, prompt='查看部署进度', worker_executor=answer_progress)
            self.wait_for_team()
        self.assertEqual(len(admitted), 1)
        self.assertFalse(admitted[0][0])
        self.assertIn(REPORT, admitted[0][1])
        self.assertTrue(self.task['app_unread'])

    def test_canceled_settled_notice_delivers_even_when_the_session_is_idle_and_dedupes_after_restart(self):
        self.start_batch()
        self.task['status'] = 'completed'
        integration.cancel_deploy_callback(self.board, SID, batch_seq=1)
        with patch.object(dispatch, 'dispatch_worktree_internal_followup') as wake:
            self.finish_batch(final_answer=REPORT)
        wake.assert_not_called()
        with patch.object(self.feishu, '_read_final_message') as read:
            self.scan_event_driven(self.feishu)
            self.scan_event_driven(self.feishu)
            read.assert_not_called()
        self.channel.deliver.assert_called_once()
        notice = self.channel.deliver.call_args.args[0]
        self.assertEqual(notice.kind, 'deploy_result')
        self.assertEqual(notice.data['summary'], REPORT)
        card = render(notice)
        self.assertEqual(card['schema'], '2.0')
        self.assertEqual(card['header']['title']['content'], '第 1 批主干部署成功')
        self.assertIn('用户已取消自动回调', card['body']['elements'][0]['text']['content'])
        self.assertIn(f'?task={SID}', repr(card['body']['elements'][-1]))
        restarted = FeishuService(self.board)
        self.assertEqual(len(restarted._state['deploy_notice_keys']), 1)
        self.scan_event_driven(restarted)
        self.channel.deliver.assert_called_once()

    def test_failed_callback_blocked_notice_uses_error_preference_and_stable_retry_key(self):
        self.start_batch()
        self.task['status'] = 'completed'
        with patch.object(dispatch, 'dispatch_worktree_internal_followup', side_effect=RuntimeError('宿主不可用')):
            self.finish_batch(error='生产健康核验失败')
        self.settings['categories']['error'] = False
        self.scan_event_driven(self.feishu)
        self.channel.deliver.assert_not_called()
        self.settings['categories'].update(error=True, completion=False)
        self.channel.deliver.side_effect = [OSError('连接中断'), Delivery('feishu', 'deployment-result')]
        self.scan_event_driven(self.feishu)
        self.assertFalse(self.feishu._state['deploy_notice_keys'])
        self.scan_event_driven(self.feishu)
        self.scan_event_driven(self.feishu)
        self.assertEqual(self.channel.deliver.call_count, 2)
        initial, retried = self.channel.deliver.call_args_list
        self.assertEqual(initial.kwargs['idempotency_key'], retried.kwargs['idempotency_key'])
        notice = retried.args[0]
        self.assertEqual(notice.data['summary'], '生产健康核验失败')
        self.assertIn('派发失败', notice.data['callback_explanation'])
        self.assertEqual(render(notice)['header']['title']['content'], '第 1 批主干部署受阻')

    def test_deployment_notice_older_than_feishu_scanner_start_is_recorded_without_delivery(self):
        self.start_batch()
        self.task['status'] = 'completed'
        integration.cancel_deploy_callback(self.board, SID, batch_seq=1)
        self.finish_batch(final_answer=REPORT)
        self.feishu._state['started_at'] = time.time() + 1
        self.scan_event_driven(self.feishu)
        self.channel.deliver.assert_not_called()
        self.assertEqual(len(FeishuService(self.board)._state['deploy_notice_keys']), 1)

    def test_older_superseded_blocked_notice_still_delivers_while_newer_callback_is_armed(self):
        self.start_batch()
        self.task['status'] = 'completed'
        self.store.update_worktree_meta(SID, {'deploy_terminal_notice': {
            'batch_id': 'older', 'batch_seq': 0, 'batch_state': 'blocked', 'callback_state': 'superseded',
            'reason': 'newer_deploy_batch', 'summary': '旧批正在阻塞队列。', 'at': time.time(),
        }})
        self.scan_event_driven(self.feishu)
        self.assertTrue(handlers.has_active_deploy_callback(self.board, SID))
        self.channel.deliver.assert_called_once()
        notice = self.channel.deliver.call_args.args[0]
        self.assertEqual(notice.data['batch_state'], 'blocked')
        self.assertIn('更新的部署批次接替', notice.data['callback_explanation'])


    def recover_handoff(self, *, answer=HANDOFF, anchor=None):
        anchor = anchor or self.now
        self.task['turn_started_at'] = anchor
        self.store.update_worktree_meta(SID, {
            'auto_merge_armed': False, 'auto_merge_request_id': 'old',
            'auto_merge_on_complete': True, 'auto_deploy_after_merge': True,
        })
        with patch.object(transcripts, 'read_raw_host_transcript', return_value={'messages': [
            {'role': 'user', 'timestamp': anchor, 'text': '修改'},
            {'role': 'assistant', 'timestamp': anchor, 'phase': 'final_answer', 'text': answer},
        ]}):
            return handlers.prepare_post_deploy_report_wait(self.board, SID, request_id='current')

    def test_unarmed_handoff_is_prepared_before_completion(self):
        self.assertTrue(self.recover_handoff())
        meta = self.store.get_worktree(SID)['meta']
        self.assertTrue(meta['auto_merge_armed'])
        self.assertEqual(meta['auto_merge_request_id'], 'current')
        self.assertLess(meta['auto_merge_armed_at'], self.now)
        self.assertTrue(meta['deferred_deploy']['requested'])
        self.assertEqual(meta['deferred_deploy']['handoff_turn_at'], meta['auto_merge_armed_at'])
        self.assertGreaterEqual(meta['deferred_deploy']['handoff_recorded_at'], self.now)

    def test_same_turn_late_and_replayed_user_event_does_not_release_handoff(self):
        self.assertTrue(self.recover_handoff())
        meta = self.store.get_worktree(SID)['meta']
        watermark = meta['deferred_deploy']['handoff_recorded_at']
        for stamp in (self.now, self.now + 0.0001, watermark):
            handlers.observe_deploy_user_prompt(self.board, SID, '修改', stamp)
            self.assertTrue(handlers.handoff_completion_suppressed(self.board, SID))
        handlers.observe_deploy_user_prompt(self.board, SID, '部署进度如何', watermark + 1)
        self.assertFalse(handlers.handoff_completion_suppressed(self.board, SID))
        self.assertTrue(handlers.has_active_deploy_callback(self.board, SID))

    def test_callback_and_direct_child_preserve_causal_watermark(self):
        for integrator in (False, True):
            with self.subTest(integrator=integrator):
                request = {'turn_at': 10, 'handoff_turn_at': 10, 'handoff_recorded_at': 20}
                handoff = {'state': 'queued', 'request_at': 10, 'batch_id': 'batch', 'request': request}
                if integrator:
                    handoff['integrator_session_id'] = 'integrator'
                record = self.store.update_worktree_meta(SID, {
                    'deploy_handoff': handoff, 'last_human_turn_at': 15, 'deferred_deploy': {},
                })
                self.assertTrue(handlers.handoff_completion_suppressed(self.board, SID, record=record))
                record = self.store.update_worktree_meta(SID, {'last_human_turn_at': 21})
                self.assertFalse(handlers.handoff_completion_suppressed(self.board, SID, record=record))

    def test_pending_states_and_conflict_guards_are_in_completion_index(self):
        cases = (
            ({'pending_handoff_rejection': {'request_id': 'reject', 'staged_at': 20}}, 'running'),
            ({'pending_post_deploy_continuation': {'batch_id': 'batch', 'turn_at': 20}}, 'running'),
            ({'conflict_activity_guard': {'active': True, 'started_at': self.now}}, 'running'),
            ({'conflict_activity_guard': {'active': False, 'started_at': self.now}}, 'silent_conflict'),
            ({'conflict_activity_guard': {'active': False, 'alert_unread': True,
                                         'started_at': self.now}}, None),
            ({'auto_merge': {'state': 'resolving_conflict'}}, 'running'),
            ({'auto_merge_armed': True}, None),
        )
        for extra, expected in cases:
            with self.subTest(extra=extra):
                record = self.store.get_worktree(SID)
                record = {**record, 'meta': {'bound_session_id': SID, **extra}}
                index = handlers.completion_notification_records(self.board, records=[record])
                self.assertIn(SID, index)
                self.assertEqual(handlers.session_completion_suppression_state(
                    self.board, SID, self.task, records=index), expected)
                self.assertIsNone(handlers.session_completion_suppression_state(
                    self.board, SID, {**self.task, 'last_error': 'failed'}, record=record))
        record = {**record, 'meta': {'bound_session_id': SID,
                  'pending_handoff_rejection': {'request_id': 'reject', 'staged_at': 20},
                  'last_human_turn_at': 21}}
        self.assertFalse(handlers.handoff_completion_suppressed(self.board, SID, record=record))

    def test_pending_continuation_respects_terminal_callback_and_new_human(self):
        for terminal in ('canceled', 'failed', 'dismissed', 'superseded', 'reported'):
            record = self.store.get_worktree(SID)
            record = {**record, 'meta': {'bound_session_id': SID,
                'pending_post_deploy_continuation': {'batch_id': 'batch', 'turn_at': 20},
                'deploy_callbacks': {'batch': {
                    'batch_id': 'batch', 'batch_seq': 1, 'batch_state': 'settled', 'mode': 'report',
                    'state': terminal, 'reason': None, 'handoff_turn_at': 10,
                }}}}
            self.assertFalse(handlers.handoff_completion_suppressed(self.board, SID, record=record))
        record['meta']['deploy_callbacks'] = {}
        record['meta']['last_human_turn_at'] = 21
        self.assertFalse(handlers.handoff_completion_suppressed(self.board, SID, record=record))

    def test_allow_prepare_recovers_race_but_merge_only_is_not_suppressed(self):
        self.task['turn_started_at'] = self.now
        with patch.object(handlers, 'prepare_post_deploy_report_wait', return_value=True) as prepare:
            self.assertEqual(handlers.session_completion_suppression_state(
                self.board, SID, self.task, allow_prepare=True), 'running')
            prepare.assert_called_once_with(self.board, SID)
        self.assertFalse(self.recover_handoff(answer='完成。<tower-merge-to-main />'))
        self.assertFalse(handlers.handoff_completion_suppressed(self.board, SID))

    def test_reply_timestamp_equal_and_rounded_requires_user_boundary(self):
        anchor = 100.5
        for stamp, boundary, expected in ((100.5, False, HANDOFF), (100, True, HANDOFF),
                                           (100, False, None), (99, True, None)):
            messages = ([{'role': 'user', 'text': '修改'}] if boundary else []) + [
                {'role': 'assistant', 'timestamp': stamp, 'phase': 'final_answer', 'text': HANDOFF}]
            with patch.object(transcripts, 'read_raw_host_transcript', return_value={'messages': messages}):
                self.assertEqual(handlers._latest_worktree_reply(self.board, SID, anchor)[0], expected)
        messages = [{'role': 'assistant', 'timestamp': 101, 'text': HANDOFF}, {'role': 'user', 'text': '新问题'}]
        with patch.object(transcripts, 'read_raw_host_transcript', return_value={'messages': messages}):
            self.assertIsNone(handlers._latest_worktree_reply(self.board, SID, anchor)[0])

    def test_existing_intent_preserves_turn_identity_and_advances_recorded_watermark(self):
        record = self.store.update_worktree_meta(SID, {
            'auto_merge_armed': True, 'auto_merge_armed_at': 10,
            'auto_merge_on_complete': True, 'auto_deploy_after_merge': True,
            'last_human_turn_at': 20,
            'deferred_deploy': {'requested': True, 'source': 'agent_handoff', 'at': 10,
                                'turn_at': 10, 'handoff_turn_at': 10, 'handoff_recorded_at': 25},
        })
        with patch.object(handlers.time, 'time', return_value=30):
            handlers._record_agent_deploy_handoff(self.board, SID, self.store, record, {},
                parsed={'summary': '发布网页', 'continue_after_deploy': True})
        intent = self.store.get_worktree(SID)['meta']['deferred_deploy']
        self.assertEqual(intent['turn_at'], 10)
        self.assertEqual(intent['handoff_turn_at'], 10)
        self.assertEqual(intent['handoff_recorded_at'], 30)
        self.assertTrue(intent['continue_after_deploy'])
        self.assertTrue(handlers.handoff_completion_suppressed(self.board, SID))

    def test_notification_authority_rejects_wrong_owner_unmanaged_and_trae(self):
        original = self.store.get_worktree(SID)
        for changes in ({'managed_by_tower': False}, {'host': 'trae'},
                        {'meta': {'bound_session_id': 'other'}}):
            record = {**original, **changes}
            self.assertIsNone(handlers.session_completion_suppression_state(
                self.board, SID, self.task, record=record, allow_prepare=True))

    def test_notification_snapshot_includes_active_managed_worktrees_without_lookup(self):
        record = self.store.get_worktree(SID)
        active = {**record, 'status': 'active', 'meta': {'bound_session_id': SID}}
        with patch.object(self.store, 'list_worktrees', return_value=[active]) as listing:
            index = handlers.completion_notification_records(self.board)
        listing.assert_called_once_with()
        self.assertEqual(index, {SID: active})
        self.assertEqual(handlers.completion_notification_records(
            self.board, records=[{**active, 'managed_by_tower': False}]), {})
        for records in ({}, []):
            with self.subTest(records=records), patch.object(handlers, 'bound_worktree') as lookup:
                self.assertIsNone(handlers.session_completion_suppression_state(
                    self.board, SID, self.task, records=records, allow_prepare=True))
                lookup.assert_not_called()

    def test_codex_watch_preserves_raw_system_prompts_and_observes_real_followup(self):
        self.store.update_worktree_meta(SID, {
            'last_human_turn_at': 10, 'auto_merge_armed': True, 'auto_merge_on_complete': True,
            'deferred_deploy': {'requested': True, 'source': 'agent_handoff', 'at': 10,
                                'turn_at': 10, 'handoff_turn_at': 10, 'handoff_recorded_at': 10},
        })
        self.assertTrue(handlers.handoff_completion_suppressed(self.board, SID))
        self.board.observed_since = 0
        self.board.excluded_sessions = set()
        self.board._codex_watch_state = {'offsets': {}, 'active_turns': {}, 'stats_by_session': {}, 'active': {}}
        self.board.record_rollout_event = lambda *args, **kwargs: core_board.Board.record_rollout_event(
            self.board, *args, **kwargs)
        self.task.update(updated_at=0, title='未命名任务')
        prompts = [
            '<session-board-request>request</session-board-request>\n继续验收',
            '<tower-post-deploy-report batch="1">回执</tower-post-deploy-report>\n继续验收',
            'Tower 发布终态回执已送达。继续验收',
        ]
        rollout = self.data / 'raw-prompt-rollout.jsonl'
        def write_prompt(text, stamp):
            payload = {'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': text}]}
            rollout.write_text(json.dumps({'timestamp': datetime.fromtimestamp(stamp, timezone.utc).isoformat(),
                                          'type': 'response_item', 'payload': payload}) + '\n')
            self.board._codex_watch_state['offsets'].clear()
            return [(stamp, str(rollout), rollout, rollout.stat(), SID)]
        with patch.object(codex_watch, 'sync_codex_app_unread'), patch.object(codex_watch, 'persist_observed'):
            for stamp, prompt in enumerate(prompts, 20):
                with self.subTest(prompt=prompt), patch.object(codex_watch, '_collect_rollout_candidates',
                        return_value=write_prompt(prompt, stamp)):
                    codex_watch.poll_rollouts_once(self.board, active_turns={SID: 'native-turn'})
                    self.assertEqual(self.store.get_worktree(SID)['meta']['last_human_turn_at'], 10)
                    self.assertTrue(handlers.handoff_completion_suppressed(self.board, SID))
            with patch.object(codex_watch, '_collect_rollout_candidates',
                    return_value=write_prompt('部署进度如何', 30)):
                codex_watch.poll_rollouts_once(self.board, active_turns={SID: 'native-turn'})
        self.assertEqual(self.store.get_worktree(SID)['meta']['last_human_turn_at'], 30)
        self.assertFalse(handlers.handoff_completion_suppressed(self.board, SID))
        self.assertEqual(self.task['title'], '继续验收')

    def test_team_continuation_and_checkpoint_rearm_before_settle_and_notify(self):
        cfg = {'id': 'handoff-boundary', 'mode': 'dynamic',
               'roles': [{'id': 'lead', 'mention': 'lead', 'host': 'codex'}]}
        teams.enable_team_session(SID, cfg, virtual_root=True)
        original_settle = team_orchestrator._settle_team_board_session
        original_prepare = handlers.prepare_post_deploy_report_wait
        for kind in ('post_deploy_continue', 'deploy_handoff_rejected', 'resume_checkpoint'):
            with self.subTest(kind=kind):
                self.notify.reset_mock()
                self.task['app_unread'] = False
                self.store.update_worktree_meta(SID, {
                    'auto_merge_armed': False, 'auto_merge_internal': False, 'deploy_declined': False,
                    'auto_merge_on_complete': True, 'auto_deploy_after_merge': True,
                    'deferred_deploy': {}, 'deploy_handoff': {}, 'pending_post_deploy_continuation': None,
                })
                checkpoint = {'kind': 'service_restart', 'checkpoint_id': 'cp-' + kind,
                              'dynamic_resume_role_id': 'lead', 'user_goal': '持续修复'}
                teams.update_team_state(SID, status='paused_checkpoint' if kind == 'resume_checkpoint' else 'completed',
                                        checkpoint=checkpoint, last_user_prompt='持续修复', final_gate_state=None)
                events = []
                def finish(*_args, **_kwargs):
                    # Simulate a restored/unarmed turn: completion must repair the arm first.
                    self.store.update_worktree_meta(SID, {'auto_merge_armed': False})
                    teams.append_ledger_entry(SID, 'role_reply',
                        '修复完成。\n<tower-deploy-after-merge continue="true">部署预发并继续验收</tower-deploy-after-merge>',
                        role_id='lead')
                    return 'completed'
                def prepare(*args, **kwargs):
                    waiting = original_prepare(*args, **kwargs)
                    events.append(('prepare', waiting, kwargs.get('request_id')))
                    return waiting
                def settle(*args, **kwargs):
                    events.append(('settle', kwargs['unread']))
                    return original_settle(*args, **kwargs)
                with patch.object(team_orchestrator, '_run_dynamic_flow', side_effect=finish), \
                        patch.object(team_orchestrator, '_settle_team_board_session', side_effect=settle), \
                        patch.object(handlers, 'prepare_post_deploy_report_wait', side_effect=prepare), \
                        patch.object(team_orchestrator, '_dispatch_next_team_followup'):
                    kwargs = {'resume_checkpoint': True, 'expected_checkpoint_id': checkpoint['checkpoint_id']} \
                        if kind == 'resume_checkpoint' else {'user_meta': {'internal_worktree_task': kind}}
                    team_orchestrator.start_team_turn(self.board, SID, request_id='request-' + kind,
                                                     record_user_entry=False, **kwargs)
                    self.wait_for_team()
                self.assertEqual(events[0], ('prepare', True, 'request-' + kind),
                                 self.store.get_worktree(SID)['meta'])
                self.assertEqual(events[-1], ('settle', False))
                self.assertTrue(handlers.awaiting_post_deploy_report(self.board, SID))
                self.assertFalse(self.task['app_unread'])
                self.assertTrue(self.store.get_worktree(SID)['meta']['deferred_deploy']['continue_after_deploy'])
                self.notify.assert_not_called()
