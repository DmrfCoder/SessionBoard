"""Integration coverage for release handoff receipts and automatic Worktree continuation."""
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
import sys
import threading
import time
from unittest.mock import Mock, patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

from tatai import paths
from tatai.core import dispatch, team_orchestrator, teams, transcripts, worktree_guard
from tatai.core.board import _settle_worktree_deploy_report
from tatai.core import worktree_integrator as integration
from tatai.core.prompts import editable_prompt
from tatai.web.handlers import worktree as handlers
from tests.test_worktree_core import GitWorktreeFixture


SID = '3689ded3-aad7-4c8f-bcdf-e84e49127691'


class WorktreeDeployContinuationTests(GitWorktreeFixture):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(paths, 'DATA_DIR', self.data))
        self.store.set_settings({'auto_commit_main_after_deploy': False, 'sync_remote_before_deploy': False})
        _, self.checkout = self.create(SID)
        self.board = SimpleNamespace(
            lock=threading.RLock(), worktree_store=self.store,
            sessions={SID: {'session_id': SID, 'status': 'completed', 'provider': 'codex', 'title': '开发会话',
                            'cwd': str(self.checkout), 'created_by_board': True, 'updated_at': time.time()}},
            followups={}, pending_cli_followups={}, rollout_paths={}, archived_sessions={},
            antigravity_transcripts={}, claude_transcripts={}, bump_event_seq=Mock(),
            record_followup_request=Mock(),
        )
        self.addCleanup(teams._invalidate_cache)
        self.addCleanup(team_orchestrator._active_stop_events.pop, SID, None)
        self.addCleanup(team_orchestrator._active_runs.pop, SID, None)
        self.dispatch_internal = dispatch.dispatch_worktree_internal_followup
        self.real_start_team = team_orchestrator.start_team_turn
        self.dispatch = self.enterContext(patch.object(dispatch, 'dispatch_worktree_internal_followup'))
        self.start_team = self.enterContext(patch.object(team_orchestrator, 'start_team_turn'))

    def record(self):
        return self.store.get_worktree(SID)

    def meta(self):
        return self.record()['meta']

    def row(self):
        return self.store.get_repo_integrator(str(self.repo))

    def arm(self, prompt='发布完成后继续验收', **kwargs):
        return handlers.arm_worktree_auto_merge(self.board, SID, record=self.record(), prompt=prompt, **kwargs)

    def pending(self):
        return self.meta().get('pending_post_deploy_continuation')

    def continuation_state(self):
        return self.meta()['deploy_handoff']['continuation_state']

    def started_batch(self, *, implicit=False, kind=None, source_host=None):
        row = integration.ensure_repo_integrator(self.store, self.repo)
        batch_id = uuid.uuid4().hex
        lease = self.store.acquire_repo_lease(str(self.repo), holder_kind='deploy', holder_id=batch_id, lease_ttl=120)
        commit = self.git(self.repo, 'rev-parse', 'HEAD').stdout.strip()
        request = self.meta().get('deferred_deploy') or {}
        source = integration._source(
            self.board, self.record(), implicit=implicit,
            handoff={'target_branch': 'main', 'merged_commit': commit, 'request': request,
                     'request_at': time.time()},
        )
        if source_host:
            source['host'] = source_host
        batch = {
            'batch_id': batch_id, 'batch_seq': row['meta'].get('next_batch_seq', 1), 'batch_size': 1,
            'state': 'started', 'target_branch': 'main', 'target_commit': commit,
            'run_session_id': None, 'lease_acquired_at': lease['acquired_at'],
            'sources': [source], 'post_deploy_commit': None,
        }
        if kind:
            batch['kind'] = kind
        with self.store._write() as conn:
            integration._save_batch(self.store, conn, row, batch, new=True)
        return batch

    def finish(self, batch, **kwargs):
        return integration._finish(self.board, str(self.repo), batch['batch_id'], **kwargs)

    def run_auto_merge(self, answer):
        def read(_board, sid):
            if sid != SID:
                return {'messages': []}
            return {'messages': [{
                'role': 'assistant', 'phase': 'final_answer', 'text': answer,
                'timestamp': datetime.now(timezone.utc).isoformat(),
            }]}

        launches = []

        def launch(worktree_launch, _handler):
            sid = str(uuid.uuid4())
            self.board.sessions[sid] = {'session_id': sid, 'status': 'running', 'provider': 'codex',
                                        'cwd': str(self.repo)}
            launches.append(worktree_launch.payload)
            return 201, {'threadId': sid}

        with patch.object(transcripts, 'read_raw_host_transcript', side_effect=read), \
                patch.object(handlers.WorktreeLaunch, 'run', autospec=True, side_effect=launch):
            handlers.dispatch_ready_worktree_auto_merges(self.board)
            for _ in range(6):
                workers = [worker for worker in threading.enumerate() if worker.name.startswith('worktree-auto-merge-')]
                if not workers:
                    break
                for worker in workers:
                    worker.join(10)
                    self.assertFalse(worker.is_alive())
            else:
                self.fail('Worktree workers did not settle')
        return launches

    def test_operator_handoff_merges_and_queues_a_release_with_continuation(self):
        self.arm('修复预发问题')
        (self.checkout / 'release.txt').write_text('new fix')
        launches = self.run_auto_merge(
            '已完成。\n<tower-deploy-after-merge continue="true">部署预发，L2>=80%</tower-deploy-after-merge>'
        )
        self.assertEqual(len(launches), 1)
        prompt = launches[0]['prompt']
        self.assertIn('L2>=80%', prompt)
        self.assertIn('唤醒原隔离会话', prompt)
        source = self.row()['meta']['batches'][-1]['sources'][0]
        self.assertTrue(source['continue_after_deploy'])
        self.assertEqual(source['request']['deploy_summary'], '部署预发，L2>=80%')

    def test_malformed_handoff_warning_is_visible_and_the_next_user_turn_clears_it(self):
        self.store.update_worktree_meta(SID, {'auto_deploy_after_merge': False})
        self.arm('修复预发问题')
        (self.checkout / 'release.txt').write_text('new fix')
        with self.assertLogs(handlers.__name__, 'WARNING') as logs:
            self.assertEqual(self.run_auto_merge('已提交\n<tower-deploy-after-merge>部署预发'), [])
        self.assertTrue(any('invalid_tag' in line for line in logs.output))
        public = handlers.public_worktree(self.record())
        warning = public['deploy_handoff_warning']
        self.assertEqual(warning['reason'], 'invalid_tag')
        self.assertIn(warning['message'], public['auto_merge']['message'])
        self.assertIn(warning['message'], self.store.get_latest_integration_job(SID)['message'])
        prompt = handlers.worktree_deploy_prompt('继续修复', self.record())
        self.assertIn(warning['message'], prompt)
        self.assertEqual(editable_prompt(prompt), '继续修复')
        self.arm('仅检查代码')
        self.assertIsNone(self.meta()['deploy_handoff_warning'])

    def test_prompt_status_injection_and_single_agent_terminal_dispatch_are_idempotent(self):
        self.assertNotIn(worktree_guard.WORKTREE_STATUS_MARKER, handlers.worktree_deploy_prompt('验收', self.record()))
        self.arm()
        batch = self.started_batch()

        def receive(board, sid, prompt, request_id, *, task_kind):
            self.assertFalse(board.lock._is_owned())
            self.assertIsNone(self.store.get_repo_lease(str(self.repo)))
            self.assertEqual((sid, task_kind), (SID, 'post_deploy_continue'))
            self.assertIn('第 1 批 · settled', prompt)
            self.assertIn(batch['target_commit'], prompt)
            self.assertNotIn('private-key', prompt)
            with patch.object(dispatch, 'launch_codex_followup') as launch:
                self.dispatch_internal(board, sid, prompt, request_id, task_kind=task_kind)
            self.assertEqual(launch.call_args.kwargs['cwd'], str(self.checkout))
            self.assertEqual(launch.call_args.kwargs['request_id'], request_id)
        self.dispatch.side_effect = receive
        self.assertTrue(self.finish(batch, final_answer='核验通过 token=private-key ' + '好' * 380))
        self.assertFalse(self.finish(batch))
        integration.reconcile_deployments(self.board)
        self.dispatch.assert_called_once()
        meta = self.meta()
        self.assertFalse(meta['auto_merge_internal'])
        self.assertTrue(meta['auto_merge_armed'])
        self.assertEqual(meta['post_deploy_continue_count'], 1)
        self.assertEqual(meta['continued_batch_ids'], [batch['batch_id']])
        self.assertIsNone(self.pending())
        handoff = meta['deploy_handoff']
        self.assertEqual(handoff['continuation_state'], 'dispatched')
        self.assertEqual(handoff['deployed_commit'], batch['target_commit'])
        self.assertGreater(handoff['completed_at'], 0)
        self.assertLessEqual(len(handoff['final_answer_excerpt']), 320)
        prompt = handlers.worktree_deploy_prompt('继续', self.record())
        self.assertEqual(prompt.count(worktree_guard.WORKTREE_STATUS_MARKER), 1)
        self.assertEqual(editable_prompt(prompt), '继续')
        self.assertEqual(handlers.worktree_deploy_prompt(prompt, self.record()), prompt)

    def test_blocked_team_retries_on_admission_race_and_arms_without_reset(self):
        self.arm()
        batch = self.started_batch()
        self.enterContext(patch.object(teams, 'is_team_session', side_effect=lambda sid: sid == SID))
        self.start_team.side_effect = team_orchestrator.TeamBusyError('已被其他回合占用')
        self.assertTrue(self.finish(batch, error='安装失败', error_detail='password=secret ' + '错' * 300))
        self.assertEqual(self.continuation_state(), 'pending')
        self.assertEqual(self.meta().get('post_deploy_continue_count'), 0)
        self.assertEqual(self.meta()['continued_batch_ids'], [])

        def admitted(board, sid, *, prompt, request_id, require_idle, display_text, user_meta, system_trigger):
            self.assertFalse(board.lock._is_owned())
            self.assertTrue(require_idle)
            self.assertEqual(user_meta, {
                'internal_worktree_task': 'post_deploy_continue', 'batch_id': batch['batch_id'],
                'batch_seq': 1, 'batch_state': 'blocked',
            })
            self.assertIn('第 1 批 · blocked', prompt)
            self.assertEqual(display_text, 'Tower 发布终态回执 · 第 1 批 · blocked')
            self.assertEqual(system_trigger['kind'], 'post_deploy_continue')
            self.assertIn('第 1 批 · blocked', system_trigger['summary'])
            self.assertEqual(system_trigger['prompt'], prompt)
            self.assertNotIn('password=secret', prompt)
            self.arm(prompt, internal=True, request_id=request_id)
        self.start_team.side_effect = admitted
        integration.reconcile_deployments(self.board)
        integration.reconcile_deployments(self.board)
        self.assertEqual(self.start_team.call_count, 2)
        self.dispatch.assert_not_called()
        self.assertEqual(self.continuation_state(), 'dispatched')
        self.assertEqual(self.meta()['post_deploy_continue_count'], 1)
        self.assertFalse(self.meta()['auto_merge_internal'])
        self.assertLessEqual(len(self.meta()['deploy_handoff']['error_detail_excerpt']), 240)
        next_handoff = worktree_guard.parse_worktree_deploy_handoff(
            '<tower-deploy-after-merge continue="true">再次部署预发</tower-deploy-after-merge>',
        )
        handlers._record_agent_deploy_handoff(self.board, SID, self.store, self.record(), {}, parsed=next_handoff)
        self.assertTrue(self.meta()['deferred_deploy']['continue_after_deploy'])
        self.assertTrue(self.meta()['deferred_deploy']['requested'])

    def test_busy_persistence_flushes_after_idle_and_user_turn_keeps_it_armed(self):
        self.arm()
        self.board.sessions[SID]['status'] = 'running'
        batch = self.started_batch()
        self.finish(batch)
        self.dispatch.assert_not_called()
        self.assertEqual(self.pending()['batch_id'], batch['batch_id'])
        restarted = SimpleNamespace(**{**vars(self.board), 'lock': threading.RLock()})
        restarted.sessions[SID]['status'] = 'completed'
        integration.reconcile_deployments(restarted)
        self.dispatch.assert_called_once()

        self.arm()
        self.board.sessions[SID]['status'] = 'running'
        second = self.started_batch()
        self.finish(second)
        self.arm('新的用户任务')
        self.assertEqual(self.pending()['batch_id'], second['batch_id'])
        self.assertTrue(handlers.has_active_deploy_callback(self.board, SID))
        self.assertFalse(handlers.handoff_completion_suppressed(self.board, SID))
        self.board.sessions[SID]['status'] = 'completed'
        integration.reconcile_deployments(self.board)
        self.assertEqual(self.dispatch.call_count, 2)
        self.assertIsNone(self.pending())
        self.assertEqual(self.continuation_state(), 'dispatched')
        self.assertEqual(self.meta()['post_deploy_continue_count'], 1)

    def test_followup_before_settlement_releases_completion_wait_but_keeps_callback(self):
        self.arm()
        batch = self.started_batch()
        self.assertTrue(handlers.handoff_completion_suppressed(self.board, SID))
        self.arm('目前进度怎么样')
        self.assertTrue(handlers.has_active_deploy_callback(self.board, SID))
        self.assertFalse(handlers.handoff_completion_suppressed(self.board, SID))
        prompt = handlers.worktree_deploy_prompt('目前进度怎么样', self.record())
        self.assertIn('普通追问不会取消回调', prompt)
        self.assertIn('<tower-cancel-deploy-callback batch_seq="1" />', prompt)
        self.finish(batch)
        self.dispatch.assert_called_once()
        self.assertIsNone(self.pending())

    def test_premerge_deployment_request_survives_followup_and_keeps_original_turn(self):
        self.arm(request_id='original-deploy')
        original = self.meta()['deferred_deploy']
        self.assertTrue(handlers.handoff_completion_suppressed(self.board, SID))
        self.arm('解释一下原部署的进度', request_id='progress-question')
        carried = self.meta()['deferred_deploy']
        self.assertTrue(carried['requested'])
        self.assertEqual(carried['handoff_request_id'], 'original-deploy')
        self.assertEqual(carried['handoff_turn_at'], original['turn_at'])
        self.assertEqual(carried['turn_at'], self.meta()['auto_merge_armed_at'])
        self.assertFalse(handlers.handoff_completion_suppressed(self.board, SID))
        (self.checkout / 'deferred.txt').write_text('已授权合回的改动\n')
        self.assertEqual(len(self.run_auto_merge('这里是进度说明。')), 1)
        batch = self.row()['meta']['batches'][-1]
        self.assertEqual(batch['sources'][0]['request']['handoff_request_id'], 'original-deploy')
        self.assertTrue(handlers.has_active_deploy_callback(self.board, SID))

    def test_native_prompt_releases_wait_without_resetting_the_arm(self):
        self.arm()
        self.started_batch()
        arm_at = self.meta()['auto_merge_armed_at']
        handlers.observe_deploy_user_prompt(self.board, SID, '查一下部署进度', arm_at + 1)
        self.assertEqual(self.meta()['last_human_turn_at'], arm_at + 1)
        self.assertEqual(self.meta()['auto_merge_armed_at'], arm_at)
        self.assertFalse(handlers.handoff_completion_suppressed(self.board, SID))
        self.assertTrue(handlers.has_active_deploy_callback(self.board, SID))

    def test_stopping_before_merge_keeps_the_deployment_request_for_a_later_clean_turn(self):
        self.arm(request_id='original-deploy')
        self.board.followups[SID] = {'client_request_id': 'original-deploy', 'status': 'failed', 'stopped': True}
        self.assertTrue(handlers._observe_integration_turn(self.board, self.store, self.record(), True, {}))
        self.assertTrue(self.meta()['deferred_deploy']['requested'])
        self.assertTrue(handlers.has_active_deploy_callback(self.board, SID))
        self.assertFalse(handlers.handoff_completion_suppressed(self.board, SID))
        self.board.followups.pop(SID)
        self.arm('继续核对改动', request_id='resume-development')
        self.assertEqual(self.meta()['deferred_deploy']['handoff_request_id'], 'original-deploy')
        (self.checkout / 'resumed.txt').write_text('已恢复并验收\n')
        self.assertEqual(len(self.run_auto_merge('核对完成。')), 1)

    def test_model_cancel_is_applied_only_for_current_owner_final_reply(self):
        self.arm()
        batch = self.started_batch()
        self.arm('取消这一批的自动回调')
        tag = '<tower-cancel-deploy-callback batch_seq="1">我会自己验收</tower-cancel-deploy-callback>'
        final = {'role': 'assistant', 'phase': 'final_answer', 'text': f'已收到。\n{tag}',
                 'timestamp': self.meta()['auto_merge_armed_at'] + 1}
        with patch.object(transcripts, 'read_raw_host_transcript', return_value={'messages': [final], 'revision': 1}):
            self.assertEqual(_settle_worktree_deploy_report(self.board, SID, {'guest_name': '访客'}, completed=True),
                             (False, False))
            self.assertTrue(handlers.has_active_deploy_callback(self.board, SID))
            self.assertEqual(_settle_worktree_deploy_report(self.board, SID, {}, completed=True), (False, False))
            self.assertEqual(transcripts.read_transcript(self.board, SID)['messages'][0]['text'], '已收到。')
        self.assertFalse(handlers.apply_agent_deploy_callback_cancel(self.board, SID, f'> {tag}'))
        self.assertEqual(self.continuation_state(), 'canceled')
        self.assertEqual(handlers.public_worktree(self.record())['deploy_callback']['reason'], 'model_canceled')
        self.finish(batch)
        self.dispatch.assert_not_called()
        self.assertIsNone(self.pending())
        self.assertEqual(self.meta()['deploy_terminal_notice']['callback_state'], 'canceled')

    def test_newer_explicit_batch_replaces_pending_callback_and_retains_blocked_notice(self):
        self.arm()
        first = self.started_batch()
        self.finish(first, error='待空闲安装', deferred_install={'status': 'waiting'})
        self.arm('请重新部署到预发', request_id='new-release')
        second = self.started_batch()
        self.assertEqual(self.meta()['deploy_callbacks'][first['batch_id']]['superseded_by_batch'], second['batch_id'])
        integration._apply_deferred_install_outcome(
            self.board, self.store, str(self.repo), first['batch_id'], {'status': 'failed', 'error': '安装失败'},
        )
        self.dispatch.assert_not_called()
        notice = self.meta()['deploy_terminal_notice']
        self.assertEqual((notice['batch_id'], notice['batch_state'], notice['callback_state']),
                         (first['batch_id'], 'blocked', 'superseded'))

    def test_dismissed_blocked_batch_clears_a_pending_wakeup(self):
        self.arm()
        self.board.sessions[SID]['status'] = 'running'
        batch = self.started_batch()
        self.finish(batch, error='发布受阻')
        self.assertEqual(self.continuation_state(), 'pending')
        row = self.row()
        with self.store._write() as conn:
            integration._update_sources(
                self.store, conn, row, {**row['meta']['batches'][-1], 'state': 'dismissed'},
            )
        self.board.sessions[SID]['status'] = 'completed'
        integration.reconcile_deployments(self.board)
        self.assertIsNone(self.pending())
        self.dispatch.assert_not_called()

    def test_implicit_troubleshooting_and_trae_never_dispatch(self):
        self.arm()
        for fields in ({'implicit': True}, {'kind': 'troubleshoot'}, {'source_host': 'trae'}):
            with self.subTest(fields=fields):
                batch = self.started_batch(**fields)
                self.finish(batch)
                self.assertIsNone(self.pending())
                if fields.get('implicit'):
                    self.assertFalse(batch['sources'][0]['continue_after_deploy'])
        self.dispatch.assert_not_called()

    def test_waiting_local_install_only_dispatches_after_success_or_terminal_failure(self):
        for status in ('ok', 'failed'):
            with self.subTest(status=status):
                self.dispatch.reset_mock()
                self.arm()
                batch = self.started_batch()
                self.finish(batch, error='待空闲安装', deferred_install={'status': 'waiting'})
                self.dispatch.assert_not_called()
                self.assertIsNone(self.pending())
                integration._apply_deferred_install_outcome(
                    self.board, self.store, str(self.repo), batch['batch_id'], {'status': status, 'error': '安装失败'},
                )
                self.dispatch.assert_called_once()
                detail = self.dispatch.call_args.args[2]
                self.assertIn('settled' if status == 'ok' else 'blocked', detail)
                if status == 'failed':
                    self.assertIn('安装失败', detail)

    def test_chain_continues_past_three_rounds_and_resets_count_on_new_user_turn(self):
        self.arm()

        def admitted(_board, _sid, prompt, request_id, **_kwargs):
            self.arm(prompt, continuation=True, request_id=request_id)
            parsed = worktree_guard.parse_worktree_deploy_handoff(
                '<tower-deploy-after-merge continue="true">继续部署预发</tower-deploy-after-merge>',
            )
            handlers._record_agent_deploy_handoff(self.board, SID, self.store, self.record(), {}, parsed=parsed)
        self.dispatch.side_effect = admitted
        for index in range(5):
            batch = self.started_batch()
            self.assertTrue(batch['sources'][0]['continue_after_deploy'])
            self.finish(batch)
            self.assertEqual(self.dispatch.call_count, index + 1)
            self.assertEqual(self.continuation_state(), 'dispatched')
        self.assertEqual(self.meta()['post_deploy_continue_count'], 5)
        self.assertIsNone(self.pending())
        self.arm()
        self.assertEqual(self.meta()['post_deploy_continue_count'], 0)

    def _enable_real_team(self):
        teams.enable_team_session(SID, {
            'id': 'continuation-e2e',
            'mode': 'dynamic',
            'roles': [{'id': 'lead', 'mention': 'lead', 'host': 'codex'}],
        })
        teams.update_team_state(SID, status='completed', last_user_prompt='持续修复并部署预发')

    def _wait_team_worker(self):
        for worker in threading.enumerate():
            if worker.name == f'team-orch-{SID[:8]}':
                worker.join(10)
                self.assertFalse(worker.is_alive())

    def test_real_team_start_continuation_merges_and_queues_next_batch(self):
        self._enable_real_team()
        self.arm('发布完成后继续完成 Batch 49/50 验收')
        batch = self.started_batch()

        def finish_team_continuation(*_args, **_kwargs):
            (self.checkout / 'batch50.txt').write_text('batch 50 fix\n')
            self.commit(self.checkout, 'Batch 50 fix')
            teams.append_ledger_entry(
                SID, 'role_reply',
                'Batch 50 修复已提交。\n<tower-deploy-after-merge continue="true">部署第 2 批预发，L2>=80%</tower-deploy-after-merge>',
                role_id='lead',
            )
            return 'completed'

        self.start_team.side_effect = self.real_start_team
        with patch.object(team_orchestrator, '_run_dynamic_flow', side_effect=finish_team_continuation), \
                patch.object(team_orchestrator, 'persist_observed'), \
                patch.object(team_orchestrator, '_dispatch_next_team_followup'), \
                patch.object(handlers, 'dispatch_ready_worktree_auto_merges'):
            self.assertTrue(self.finish(batch, final_answer='预发核验通过（不要部署到无关环境）'))
            self._wait_team_worker()

        meta = self.meta()
        self.assertFalse(meta['auto_merge_internal'])
        self.assertFalse(meta['deploy_declined'])
        self.assertTrue(meta['auto_merge_armed'])
        self.assertEqual(meta['post_deploy_continue_count'], 1)
        self.assertEqual(self.continuation_state(), 'dispatched')

        launches = self.run_auto_merge('')
        self.assertEqual(len(launches), 1)
        self.assertIn('L2>=80%', launches[0]['prompt'])
        next_batch = self.row()['meta']['batches'][-1]
        self.assertEqual(next_batch['batch_seq'], 2)
        self.assertEqual(next_batch['sources'][0]['request']['deploy_summary'], '部署第 2 批预发，L2>=80%')
        self.assertTrue(next_batch['sources'][0]['continue_after_deploy'])

    def test_real_team_checkpoint_resume_preserves_continuation_and_internal_boundaries(self):
        self._enable_real_team()
        self.arm('发布完成后继续修复')
        batch = self.started_batch()

        def pause_continuation(*_args, **_kwargs):
            return 'paused_checkpoint'

        self.start_team.side_effect = self.real_start_team
        with patch.object(team_orchestrator, '_run_dynamic_flow', side_effect=pause_continuation), \
                patch.object(team_orchestrator, 'persist_observed'), \
                patch.object(team_orchestrator, '_dispatch_next_team_followup'), \
                patch.object(handlers, 'dispatch_ready_worktree_auto_merges'):
            self.assertTrue(self.finish(batch, final_answer='第 1 批已完成'))
            self._wait_team_worker()

        checkpoint = {
            'kind': 'stage_budget', 'checkpoint_id': 'cp-continue-1',
            'dynamic_resume_role_id': 'lead', 'user_goal': '继续修复并部署',
        }
        teams.update_team_state(SID, status='paused_checkpoint', checkpoint=checkpoint)

        def finish_after_resume(*_args, **_kwargs):
            (self.checkout / 'after_resume.txt').write_text('resumed fix\n')
            self.commit(self.checkout, 'Fix after checkpoint resume')
            teams.append_ledger_entry(
                SID, 'role_reply',
                '检查点恢复后已完成。\n<tower-deploy-after-merge continue="true">检查点恢复后部署预发</tower-deploy-after-merge>',
                role_id='lead',
            )
            return 'completed'

        with patch.object(team_orchestrator, '_run_dynamic_flow', side_effect=finish_after_resume), \
                patch.object(team_orchestrator, 'persist_observed'), \
                patch.object(team_orchestrator, '_dispatch_next_team_followup'), \
                patch.object(handlers, 'dispatch_ready_worktree_auto_merges'):
            self.real_start_team(
                self.board, SID, resume_checkpoint=True, record_user_entry=False,
                expected_checkpoint_id=checkpoint['checkpoint_id'],
            )
            self._wait_team_worker()

        self.assertFalse(self.meta()['auto_merge_internal'])
        self.assertEqual(self.meta()['post_deploy_continue_count'], 1)
        launches = self.run_auto_merge('')
        self.assertEqual(len(launches), 1)
        self.assertIn('检查点恢复后部署预发', launches[0]['prompt'])

        # Resuming a checkpoint that belonged to an internal or declined turn must never escalate deploy rights.
        self.arm('只读排查', internal=True, request_id='internal-paused-turn')
        self.assertTrue(self.meta()['auto_merge_internal'])
        self.arm('', internal=False, request_id='resume-internal-turn', preserve_turn_policy=True)
        self.assertTrue(self.meta()['auto_merge_internal'])

        self.arm('仅改代码，本轮不要部署', request_id='declined-paused-turn')
        self.assertTrue(self.meta()['deploy_declined'])
        self.arm('', internal=False, request_id='resume-declined-turn', preserve_turn_policy=True)
        self.assertTrue(self.meta()['deploy_declined'])

    def test_skipped_valid_handoff_logs_and_surfaces_warning(self):
        cases = [
            ('internal_turn', {'prompt': '内部回合', 'internal': True, 'request_id': 'req-internal'}),
            ('deploy_declined', {'prompt': '只改代码，本轮不要部署', 'internal': False, 'request_id': 'req-declined'}),
        ]
        for expected_reason, arm_kwargs in cases:
            with self.subTest(reason=expected_reason):
                self.arm(**arm_kwargs)
                (self.checkout / f'{expected_reason}.txt').write_text(f'{expected_reason}\n')
                with self.assertLogs(handlers.__name__, 'WARNING') as logs:
                    launches = self.run_auto_merge(
                        '已完成。\n<tower-deploy-after-merge continue="true">部署预发</tower-deploy-after-merge>'
                    )
                self.assertEqual(launches, [])
                self.assertFalse((self.meta().get('deferred_deploy') or {}).get('requested'))
                self.assertTrue(any(expected_reason in line for line in logs.output))
                public = handlers.public_worktree(self.record())
                warning = public['deploy_handoff_warning']
                self.assertEqual(warning['reason'], expected_reason)
                self.assertIn(warning['message'], public['auto_merge']['message'])
                self.assertIn(warning['message'], self.store.get_latest_integration_job(SID)['message'])
                next_prompt = handlers.worktree_deploy_prompt('继续检查', self.record())
                self.assertIn(warning['message'], next_prompt)


    def test_new_deferred_batch_is_not_hidden_by_finished_direct_launch(self):
        for state in ('completed', 'failed', 'settled', 'blocked'):
            record = self.store.update_worktree_meta(SID, {
                'deploy_handoff': {'launch_id': 'old-launch', 'state': state, 'request_at': 10},
                'deferred_deploy': {'requested': True, 'source': 'agent_handoff', 'at': 20,
                                    'turn_at': 15, 'handoff_recorded_at': 21},
            })
            callback = integration.resolve_deploy_callback(record)
            self.assertEqual(callback['state'], 'armed')
            self.assertIsNone(callback['batch_id'])
            self.assertEqual(callback['handoff_turn_at'], 15)
            self.assertEqual(callback['handoff_recorded_at'], 21)
        record = self.store.update_worktree_meta(SID, {
            'deploy_handoff': {'launch_id': 'live-launch', 'state': 'started', 'request_at': 10},
        })
        self.assertIsNone(integration.resolve_deploy_callback(record))

    def test_internal_prompts_never_advance_deploy_human_watermark(self):
        record = self.store.update_worktree_meta(SID, {'last_human_turn_at': 10})
        for text in (
            '<session-board-request>request</session-board-request>\n继续',
            '<tower-post-deploy-report batch="1">回执</tower-post-deploy-report>',
            'Tower 发布终态回执已送达。继续验收',
            '上线未执行。\n不要等待部署回执。',
            '【Tower 内部任务】继续解冲突',
        ):
            with self.subTest(text=text):
                self.assertTrue(handlers.is_tower_dispatched_or_system_prompt(text))
                handlers.observe_deploy_user_prompt(self.board, SID, text, 20)
                self.assertEqual(self.meta()['last_human_turn_at'], 10)
        text = '部署进度如何\n<tower-worktree-status>合回中</tower-worktree-status>'
        self.assertFalse(handlers.is_tower_dispatched_or_system_prompt(text))
        handlers.observe_deploy_user_prompt(self.board, SID, text, 20)
        self.assertEqual(self.meta()['last_human_turn_at'], 20)

    def test_handoff_turn_context_only_exempts_continuation_tasks(self):
        record = self.record()
        for source in ('followup', 'team_state'):
            for kind, expected in (('post_deploy_continue', False), ('deploy_handoff_rejected', False),
                                   ('resolve_conflict', True), ('post_deploy_report', True)):
                with self.subTest(source=source, kind=kind):
                    self.board.followups[SID] = {'submitted_at': 20, 'client_request_id': 'request'}
                    state = {}
                    if source == 'followup':
                        self.board.followups[SID]['internal_worktree_task'] = kind
                    else:
                        state['active_internal_worktree_task'] = kind
                    with patch.object(teams, 'is_team_session', return_value=True), \
                            patch.object(teams, 'get_team_session', return_value={'state': state}), \
                            patch.object(handlers, 'main_readonly_root', return_value=False):
                        self.assertEqual(handlers._handoff_turn_context(self.board, SID, record),
                                         (20, 'request', expected))

    def test_single_agent_settlement_forwards_request_identity(self):
        with patch.object(team_orchestrator, 'is_team_run_active', return_value=False), \
                patch.object(handlers, 'apply_agent_deploy_callback_cancel'), \
                patch.object(handlers, 'prepare_post_deploy_report_wait', return_value=True) as prepare:
            self.assertEqual(_settle_worktree_deploy_report(
                self.board, SID, {'client_request_id': 'native-request'}, completed=True), (False, True))
        prepare.assert_called_once_with(self.board, SID, request_id='native-request')
