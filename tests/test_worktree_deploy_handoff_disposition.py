"""Regression coverage for completed Worktree deployment handoffs."""
from pathlib import Path
import sys
from types import SimpleNamespace
import threading
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from tatai.core import dispatch, team_orchestrator, teams
from tatai.core import worktree_integrator as integrator
from tatai.web.handlers import worktree as handlers
from tests.test_worktree_core import GitWorktreeFixture


SID = '964d4244-848a-4ca8-8b95-81851ef8c738'
REPLY = '检查完成。\n<tower-deploy-after-merge continue="true">发布预发</tower-deploy-after-merge>'


class WorktreeDeployHandoffDispositionTests(GitWorktreeFixture):
    def setUp(self):
        super().setUp()
        _, checkout = self.create(SID)
        self.board = SimpleNamespace(
            worktree_store=self.store, data_dir=self.data, lock=threading.RLock(),
            sessions={SID: {'session_id': SID, 'status': 'completed', 'provider': 'codex', 'cwd': str(checkout)}},
            followups={}, read_markers={}, bump_event_seq=Mock(),
        )
        self.launch_deploy = self.enterContext(patch.object(integrator, 'dispatch_deployments'))
        self.real_deliver = dispatch.dispatch_worktree_internal_followup
        self.deliver = self.enterContext(patch.object(dispatch, 'dispatch_worktree_internal_followup'))
        self.enterContext(patch.object(handlers, '_latest_worktree_reply', return_value=(REPLY, None)))
        self.commit_at_target = self.git(self.repo, 'rev-parse', 'HEAD').stdout.strip()

    def record(self):
        return self.store.get_worktree(SID)

    def arm(self, request_id='user-1', *, prompt='检查预发', enabled=True, internal=False):
        self.store.update_worktree_meta(SID, {'auto_deploy_after_merge': enabled})
        handlers.arm_worktree_auto_merge(
            self.board, SID, prompt=prompt, request_id=request_id, internal=internal,
            continuation=request_id.startswith('worktree_handoff_rejected_'),
        )

    def deployed(self, commit):
        integrator.ensure_repo_integrator(self.store, self.repo)
        self.store.update_repo_integrator(str(self.repo), last_deployed_commit=commit)

    def settle(self, board=None):
        handlers.dispatch_ready_worktree_auto_merges(board or self.board)
        return self.store.get_latest_integration_job(SID)

    def assert_rejected(self, job, reason):
        meta = self.record()['meta']
        warning = meta['deploy_handoff_warning']
        self.assertEqual((job['state'], job['deploy_requested']), ('skipped', False))
        self.assertEqual(job['message'], warning['message'])
        self.assertTrue(job['message'])
        self.assertEqual(job['meta']['deploy_handoff_warning']['reason'], reason)
        self.assertTrue(warning['continue_requested'])
        return warning

    def test_t1_queues_undeployed_target_with_or_without_prior_deploy(self):
        for previous in (None, self.commit_at_target):
            with self.subTest(previous=previous):
                self.deployed(previous)
                self.git(self.repo, 'commit', '--allow-empty', '-m', 'advance target')
                self.arm(request_id=f'user-{previous}')
                job = self.settle()
                meta = self.record()['meta']
                self.assertTrue(job['deploy_requested'])
                self.assertEqual(meta['deploy_handoff']['integration_job_id'], job['job_id'])
                self.assertEqual(meta['deploy_handoff']['state'], 'queued')
                self.assertFalse(meta.get('deploy_handoff_warning'))
                self.assertFalse(meta.get('pending_handoff_rejection'))
                self.deliver.assert_not_called()
                self.store.update_worktree_meta(SID, {'deploy_handoff': None, 'deferred_deploy': None})

    def test_t2_rejects_deployed_target_marks_unread_and_wakes_only_once(self):
        self.deployed(self.commit_at_target)
        self.arm()
        self.deliver.side_effect = self.real_deliver
        with patch.object(dispatch, 'launch_codex_followup') as launch:
            warning = self.assert_rejected(self.settle(), 'already_deployed')
        launch.assert_called_once()
        self.deliver.side_effect = None
        task = dict(self.board.sessions[SID])
        handlers.project_deploy_activity(self.board, task, self.record())
        self.assertTrue(handlers.business_session_unread(task, 0))
        self.assertEqual(task['last_activity_at'], warning['at'])
        self.board.read_markers[SID] = warning['at']
        task = dict(self.board.sessions[SID])
        handlers.project_deploy_activity(self.board, task, self.record())
        self.assertFalse(handlers.business_session_unread(task, warning['at']))
        public = handlers.public_worktree(self.record(), board=self.board, store=self.store)
        self.assertEqual(public['deploy_handoff_warning'], warning)
        self.assertNotIn('pending_handoff_rejection', public['meta'])
        next_prompt = handlers.worktree_deploy_prompt('继续检查', self.record(), board=self.board, store=self.store)
        self.assertIn(warning['message'], next_prompt)
        self.deliver.assert_called_once()
        _, _, prompt, request_id = self.deliver.call_args.args
        self.assertEqual(request_id, f"worktree_handoff_rejected_{SID}_{int(warning['turn_at'] * 1000)}")
        self.assertEqual(self.deliver.call_args.kwargs['task_kind'], 'deploy_handoff_rejected')
        self.assertIn(warning['message'], prompt)
        self.assertIn('<tower-worktree-status>', prompt)
        self.assertIn('不要等待部署回执', prompt)
        meta = self.record()['meta']
        self.assertEqual(meta['auto_merge_request_id'], request_id)
        self.assertFalse(meta['auto_merge_internal'])
        self.assertIsNone(meta.get('deferred_deploy'))
        self.board.followups[SID].update(status='completed')
        self.assert_rejected(self.settle(), 'already_deployed')
        self.deliver.assert_called_once()

    def test_t3_disabled_auto_deploy_rejects_and_wakes(self):
        self.arm(enabled=False)
        self.assert_rejected(self.settle(), 'auto_deploy_disabled')
        self.deliver.assert_called_once()

    def test_t4_explicit_requests_keep_same_commit_redeploy_with_either_setting(self):
        self.deployed(self.commit_at_target)
        for source in ('user_prompt', 'manual_merge_deploy'):
            for enabled in (False, True):
                with self.subTest(source=source, enabled=enabled):
                    self.arm(f'{source}-{enabled}', enabled=enabled,
                             prompt='部署到生产' if source == 'user_prompt' else '检查预发')
                    record = self.record()
                    if source == 'manual_merge_deploy':
                        self.store.update_worktree_meta(SID, {'deferred_deploy': handlers._deploy_intent(
                            record, source, turn_at=record['meta']['auto_merge_armed_at'],
                        )})
                    job = self.settle()
                    self.assertTrue(job['deploy_requested'])
                    meta = self.record()['meta']
                    self.assertEqual(meta['deploy_handoff']['request']['source'], source)
                    self.assertFalse(meta.get('deploy_handoff_warning'))
                    self.store.update_worktree_meta(SID, {'deploy_handoff': None, 'deferred_deploy': None})
        self.deliver.assert_not_called()

    def test_t5_internal_turn_never_wakes_and_declined_turn_wakes_once(self):
        self.arm(internal=True)
        self.assert_rejected(self.settle(), 'internal_turn')
        self.deliver.assert_not_called()
        self.arm('user-2', prompt='检查预发，本轮不要部署')
        self.deliver.side_effect = self.real_deliver
        with patch.object(dispatch, 'launch_codex_followup') as launch:
            self.assert_rejected(self.settle(), 'deploy_declined')
        launch.assert_called_once()
        self.deliver.side_effect = None
        self.deliver.assert_called_once()
        # The rejection wakeup must preserve deploy_declined so the agent cannot
        # bypass the user's refusal in the continuation turn.
        self.assertTrue(self.record()['meta'].get('deploy_declined'))
        self.board.followups[SID].update(status='completed')
        self.assert_rejected(self.settle(), 'deploy_declined')
        self.deliver.assert_called_once()

    def test_t6_unclaimed_rejection_is_delivered_once_after_restart(self):
        self.arm(enabled=False)
        with patch.object(integrator, 'flush_pending_handoff_rejections'):
            self.assert_rejected(self.settle(), 'auto_deploy_disabled')
        pending = self.record()['meta']['pending_handoff_rejection']
        self.assertFalse(pending.get('claimed'))
        self.deliver.assert_not_called()
        restarted = SimpleNamespace(**self.board.__dict__)
        integrator.reconcile_deployments(restarted, restarting=True)
        self.settle(restarted)
        self.deliver.assert_called_once()
        self.assertEqual(self.deliver.call_args.args[3], pending['request_id'])
        self.assertFalse(self.record()['meta'].get('pending_handoff_rejection'))

    def test_t6_claimed_rejection_interrupted_by_restart_is_not_redelivered(self):
        self.arm(enabled=False)
        with patch.object(integrator, 'flush_pending_handoff_rejections'):
            warning = self.assert_rejected(self.settle(), 'auto_deploy_disabled')
        pending = self.record()['meta']['pending_handoff_rejection']
        self.store.update_worktree_meta(SID, {'pending_handoff_rejection': {**pending, 'claimed': True}})
        restarted = SimpleNamespace(**self.board.__dict__)
        integrator.reconcile_deployments(restarted, restarting=True)
        self.settle(restarted)
        self.deliver.assert_not_called()
        self.assertEqual(self.record()['meta']['deploy_handoff_warning'], warning)
        self.assertIsNone(self.record()['meta']['pending_handoff_rejection'])

    def test_busy_team_admission_releases_claim_for_next_flush(self):
        self.arm(enabled=False)
        with patch.object(teams, 'is_team_session', return_value=True), \
                patch.object(teams, 'get_team_session', return_value={'state': {'status': 'completed'}}), \
                patch.object(team_orchestrator, 'start_team_turn') as start:
            start.side_effect = [team_orchestrator.TeamBusyError('busy'), None]
            self.assert_rejected(self.settle(), 'auto_deploy_disabled')
            pending = self.record()['meta']['pending_handoff_rejection']
            self.assertFalse(pending.get('claimed'))
            integrator.flush_pending_post_deploy_continuations(self.board)
            integrator.flush_pending_post_deploy_continuations(self.board)
        self.assertEqual(start.call_count, 2)
        self.assertEqual(start.call_args_list[0], start.call_args_list[1])
        self.assertEqual(start.call_args.kwargs['request_id'], pending['request_id'])
        self.assertTrue(start.call_args.kwargs['require_idle'])
        self.assertEqual(start.call_args.kwargs['system_trigger']['kind'], 'deploy_handoff_rejected')
        self.assertIsNone(self.record()['meta']['pending_handoff_rejection'])
        self.deliver.assert_not_called()

    def test_failed_delivery_clears_pending_and_preserves_warning(self):
        self.arm(enabled=False)
        self.deliver.side_effect = RuntimeError('host unavailable')
        with self.assertLogs(integrator.__name__, 'ERROR'):
            warning = self.assert_rejected(self.settle(), 'auto_deploy_disabled')
        self.settle()
        self.deliver.assert_called_once()
        self.assertEqual(self.record()['meta']['deploy_handoff_warning'], warning)
        self.assertIsNone(self.record()['meta']['pending_handoff_rejection'])

    def test_restart_recovers_accepted_no_changes_receipt_with_or_without_turn_sync(self):
        for synced in (False, True):
            with self.subTest(synced=synced):
                self.arm(f'accepted-{synced}')
                with patch.object(handlers, '_queue_deploy_handoff'):
                    job = self.settle()
                self.assertTrue(job['deploy_requested'])
                if synced:
                    handlers.reconcile_worktree_dispatch(self.board, {})
                else:
                    self.store.update_worktree_meta(SID, {'auto_merge_armed': True})
                    self.settle()
                self.assertEqual(self.record()['meta']['deploy_handoff']['integration_job_id'], job['job_id'])
                self.store.update_worktree_meta(SID, {'deploy_handoff': None, 'deferred_deploy': None})
        self.deliver.assert_not_called()

    def test_t7_gate_accepts_only_undeployed_target_for_setting_authority(self):
        self.arm()
        self.assertTrue(handlers.is_authorized_deploy_continue_handoff(self.board, SID, REPLY))
        self.deployed(self.commit_at_target)
        self.assertFalse(handlers.is_authorized_deploy_continue_handoff(self.board, SID, REPLY))

    def test_t8_both_clean_turns_produce_a_reasoned_receipt(self):
        self.deployed(self.commit_at_target)
        job_ids = []
        for request_id in ('user-1', 'user-2'):
            self.arm(request_id)
            job = self.settle()
            self.assert_rejected(job, 'already_deployed')
            job_ids.append(job['job_id'])
        self.assertEqual(len(set(job_ids)), 2)
        self.assertEqual(self.deliver.call_count, 2)
