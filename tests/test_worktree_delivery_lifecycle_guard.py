"""Delivery ownership, carried authorization, and release notifications."""
from pathlib import Path
from types import SimpleNamespace
import sys
import threading
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from tatai.core import schedule_store, teams, worktree_integrator as integrator
from tatai.web.handlers import worktree as handlers


class DeliveryGuardTests(unittest.TestCase):
    def setUp(self):
        self.sid = 'delivery-session'
        self.record = {'session_id': self.sid, 'managed_by_tower': True, 'host': 'codex',
                       'status': 'active', 'base_ref': 'main', 'repo_root': '/test',
                       'meta': {'auto_merge_armed': True, 'auto_merge_armed_at': 10}}
        self.store = Mock()
        self.store.get_latest_integration_job.return_value = None
        self.store.get_integration_job.return_value = None
        self.store.get_integration_job_by_turn.return_value = None
        self.store.get_worktree.side_effect = lambda _: self.record
        self.store.get_settings.return_value = {'auto_merge_on_complete': True, 'auto_deploy_after_merge': True}
        def update(_, updates, **kwargs):
            self.record = {**self.record, 'meta': {**self.record['meta'], **updates}}
            return self.record
        self.store.update_worktree_meta.side_effect = update
        self.board = SimpleNamespace(lock=threading.RLock(), sessions={}, followups={}, pending_cli_followups={},
                                     notify_scheduler_session_idle=Mock(), bump_event_seq=Mock())
        self.enterContext(patch.object(handlers, 'worktree_store', return_value=self.store))
        self.enterContext(patch.object(handlers, 'bound_worktree', side_effect=lambda *a, **k: self.record))
        self.real_classifier = handlers._classify_auto_merge_turn
        self.phase = self.enterContext(patch.object(handlers, '_classify_auto_merge_turn', return_value=('completed', None)))
        self.decision = self.enterContext(patch.object(handlers, '_read_agent_delivery_decision', return_value={
            'action': 'hold', 'warning': None, 'deploy_parsed': {}, 'rejected_reason': None}))
        self.callback = self.enterContext(patch.object(handlers, '_projected_deploy_callback', return_value=None))
        self.resolve = self.enterContext(patch.object(integrator, 'resolve_deploy_callback', return_value=None))
        self.watch = self.enterContext(patch.object(schedule_store, 'has_pending_watch_callback', create=True, return_value=False))

    def busy(self):
        return handlers.worktree_delivery_busy(self.board, self.sid, record=self.record)

    def test_record_admission(self):
        for changes in ({'managed_by_tower': False}, {'host': 'trae'}, {'session_id': 'other'}):
            with self.subTest(changes=changes):
                self.assertIsNone(handlers.worktree_delivery_busy(self.board, self.sid, record={**self.record, **changes}))
        self.assertIsNone(self.busy())

    def test_merge_active_matrix(self):
        for state in ('queued', 'merging', 'resolving_conflict', 'conflict_returning', 'pending'):
            with self.subTest(state=state):
                self.store.get_latest_integration_job.return_value = {'state': state}
                self.assertEqual(self.busy(), 'merge_active')
        self.phase.return_value = ('waiting_input', None)
        self.assertIsNone(self.busy())
        self.store.get_latest_integration_job.return_value = None
        for state in ('queued', 'merging', 'resolving_conflict', 'conflict_returning'):
            self.record['meta']['auto_merge'] = {'state': state}
            self.assertEqual(self.busy(), 'merge_active')
        self.record['meta'].pop('auto_merge')
        self.record['meta']['integration_conflict_job'] = 'conflict'
        self.store.get_integration_job.return_value = {'state': 'conflict_returning'}
        self.assertEqual(self.busy(), 'merge_active')
        self.record['meta'].pop('integration_conflict_job')
        handlers._auto_merge_turns(self.board)[0].add(self.sid)
        self.assertEqual(self.busy(), 'merge_active')

    def test_callback_matrix(self):
        self.record['meta']['pending_handoff_rejection'] = {'request_id': 'r', 'staged_at': 12}
        self.assertEqual(self.busy(), 'callback_pending')
        self.record['meta']['last_human_turn_at'] = 13
        self.assertIsNone(self.busy())
        self.record['meta'].pop('pending_handoff_rejection')
        self.record['meta']['pending_post_deploy_continuation'] = {'batch_id': 'b', 'mode': 'report'}
        for state in ('pending', 'dispatching', 'dispatched'):
            self.resolve.return_value = {'state': state}
            self.assertEqual(self.busy(), 'callback_pending')
        for state in ('canceled', 'failed', 'dismissed', 'superseded', 'reported'):
            self.resolve.return_value = {'state': state}
            self.assertIsNone(self.busy())
        self.resolve.return_value = {'state': 'dispatched'}
        self.record['meta']['pending_post_deploy_continuation']['mode'] = 'continue'
        self.assertIsNone(self.busy())

    def test_deploy_matrix_and_deferred_waiting(self):
        for state in handlers._ACTIVE_DEPLOY_CALLBACK_STATES:
            self.callback.return_value = {'batch_id': 'b', 'state': state, 'batch_state': 'started'}
            self.assertEqual(self.busy(), 'deploy_active')
        self.callback.return_value['batch_state'] = 'deferred_waiting'
        self.assertIsNone(self.busy())
        self.callback.return_value = {'batch_id': None, 'state': 'armed'}
        self.assertIsNone(self.busy())
        for state in ('queued', 'started'):
            self.record['meta']['deploy_handoff'] = {'state': state}
            self.assertEqual(self.busy(), 'deploy_active')
        for changes in ({'implicit': True}, {'integrator_session_id': 'i'},
                        {'continuation_state': 'canceled'}, {'deferred_install': {'status': 'waiting'}}):
            self.record['meta']['deploy_handoff'] = {'state': 'started', **changes}
            self.assertIsNone(self.busy())

    def test_handoff_and_watch_causality(self):
        deferred = {'requested': True, 'turn_at': 10, 'source': 'agent_handoff'}
        self.record['meta']['deferred_deploy'] = deferred
        self.assertEqual(self.busy(), 'handoff_pending')
        self.decision.assert_not_called()
        self.phase.return_value = ('waiting_input', None)  # including team awaiting_async
        self.assertIsNone(self.busy())
        self.phase.return_value = ('completed', None)
        deferred['source'] = 'user_prompt'
        self.assertEqual(self.busy(), 'handoff_pending')
        for at, expected in ((9, 'handoff_pending'), (10, None), (11, None)):
            self.assertEqual(handlers.worktree_delivery_busy(self.board, self.sid, record=self.record,
                             candidate_watch_job={'created_at': at}), expected)
        self.watch.return_value = True
        self.assertIsNone(self.busy())
        self.decision.return_value['action'] = 'merge'
        self.assertEqual(self.busy(), 'handoff_pending')
        self.record['meta'].pop('deferred_deploy')
        self.assertEqual(self.busy(), 'handoff_pending')
        self.store.get_integration_job_by_turn.return_value = {'state': 'merged'}
        self.assertIsNone(self.busy())

    def test_queue_and_release_notifications(self):
        for reason in ('merge_active', 'callback_pending', 'handoff_pending', 'deploy_active', None):
            with patch.object(handlers, 'worktree_delivery_busy', return_value=reason):
                self.assertEqual(handlers.worktree_followup_queue_busy(self.board, self.sid),
                                 reason in {'merge_active', 'callback_pending', 'handoff_pending'})
                self.assertEqual(handlers.notify_scheduler_if_delivery_idle(self.board, self.sid), reason is None)
        self.board.notify_scheduler_session_idle.assert_called_once_with(self.sid)
        with patch.object(handlers, 'queued_followups_list', return_value=[{}]), patch.object(handlers.threading, 'Thread') as thread:
            handlers.notify_scheduler_if_delivery_idle(self.board, self.sid)
            thread.return_value.start.assert_called_once()

    def test_internal_turn_does_not_destroy_ownership(self):
        for state in ('queued', 'pending', 'merging', 'resolving_conflict', 'conflict_returning', None):
            with self.subTest(state=state):
                self.store.get_latest_integration_job.return_value = {'state': state} if state else None
                self.record['meta']['deferred_deploy'] = {'requested': True, 'turn_at': 5} if not state else {}
                before = dict(self.record['meta'])
                handlers._arm_worktree_auto_merge(self.store, self.record, {}, None, True, 'internal')
                self.assertEqual(self.record['meta'], before)
        self.store.update_worktree_meta.assert_not_called()

    def test_conflict_shifted_deploy_request_carried_and_decline_revokes(self):
        request = {'requested': True, 'source': 'agent_handoff', 'turn_at': 5,
                   'handoff_turn_at': 5, 'handoff_request_id': 'original'}
        self.store.get_latest_integration_job.return_value = {'state': 'conflict_returning', 'deploy_requested': True,
                                                             'meta': {'deploy_request': request}}
        with patch.object(handlers, '_transition_integration_job'), patch.object(handlers.time, 'time', return_value=20):
            handlers._arm_worktree_auto_merge(self.store, self.record, {}, '继续修复', False, 'new')
        carried = self.record['meta']['deferred_deploy']
        self.assertEqual((carried['turn_at'], carried['handoff_turn_at'], carried['handoff_request_id']), (20, 5, 'original'))
        with patch.object(handlers, '_transition_integration_job'), patch.object(handlers.time, 'time', return_value=30):
            handlers._arm_worktree_auto_merge(self.store, self.record, {}, '不要部署', False, 'decline')
        self.assertFalse(self.record['meta']['deferred_deploy']['requested'])
        self.assertTrue(self.record['meta']['deploy_declined'])

    def test_observe_carried_agent_hold_merge_and_revocation(self):
        self.board.sessions[self.sid] = {'status': 'completed', 'provider': 'codex'}
        for action, setting, declined, expected in (('hold', True, False, True), ('merge', True, False, False),
                                                   ('hold', False, False, False), ('hold', True, True, False)):
            with self.subTest(action=action, setting=setting, declined=declined):
                self.record['meta'] = {'auto_merge_armed': True, 'auto_merge_armed_at': 10,
                    'auto_deploy_after_merge': setting, 'deploy_declined': declined,
                    'deferred_deploy': {'requested': True, 'source': 'agent_handoff', 'turn_at': 10, 'handoff_turn_at': 5}}
                self.decision.return_value['action'] = action
                with patch.object(handlers, '_native_codex_questions_pending', return_value=False), \
                     patch.object(handlers.worktree, 'inspect_no_changes', return_value=None), \
                     patch.object(handlers, '_create_turn_integration', return_value={}) as create, \
                     patch.object(handlers, '_settle_held_turn', return_value=True) as held:
                    handlers._observe_integration_turn(self.board, self.store, self.record, True, {})
                self.assertEqual(self.record['meta']['deferred_deploy']['requested'], expected)
                self.assertEqual(create.called, expected or action == 'merge')

    def test_single_model_pending_callback_not_prematurely_completed(self):
        # Exercise the real classifier, not the ownership predicate's stub.
        self.phase.side_effect = self.real_classifier
        self.board.sessions[self.sid] = {'status': 'completed', 'provider': 'codex'}
        with patch.object(handlers, '_has_pending_cli_restart_resume', return_value=False), \
             patch.object(teams, 'is_team_session', return_value=False), \
             patch.object(teams, 'root_for_worker_session', return_value=None), \
             patch.object(schedule_store, 'has_active_watch', return_value=False):
            self.watch.return_value = True
            self.assertEqual(handlers._classify_auto_merge_turn(self.board, self.sid), ('waiting_input', None))
            self.watch.assert_called_with(self.sid, armed_after=10)

    def test_real_team_awaiting_async_does_not_block_delivery(self):
        self.phase.side_effect = self.real_classifier
        self.record['meta']['deferred_deploy'] = {'requested': True, 'turn_at': 10, 'source': 'agent_handoff'}
        self.board.sessions[self.sid] = {'status': 'completed'}
        with patch.object(handlers, '_has_pending_cli_restart_resume', return_value=False), \
             patch.object(teams, 'is_team_session', return_value=True), \
             patch.object(teams, 'root_for_worker_session', return_value=None), \
             patch.object(teams, 'get_team_session', return_value={'state': {'status': 'idle', 'last_turn_outcome': 'awaiting_async'}}):
            self.assertIsNone(self.busy())

    def test_delivery_busy_ignores_passive_queue_and_queue_gate_ignores_self_dispatching(self):
        self.phase.side_effect = self.real_classifier
        self.board.sessions[self.sid] = {'status': 'completed', 'provider': 'codex'}
        self.board.pending_cli_followups[self.sid] = [{'request_id': 'queued-1', 'provider': 'codex'}]
        with patch.object(handlers, '_has_pending_cli_restart_resume', return_value=False), \
             patch.object(teams, 'is_team_session', return_value=False), \
             patch.object(teams, 'root_for_worker_session', return_value=None), \
             patch.object(schedule_store, 'has_active_watch', return_value=False):
            # Case 1: latest integration job is pending while a passive followup is queued.
            self.store.get_latest_integration_job.return_value = {'state': 'pending'}
            self.assertEqual(self.busy(), 'merge_active')
            self.assertTrue(handlers.worktree_followup_queue_busy(self.board, self.sid, record=self.record))
            self.board._dispatching_cli_followups = {self.sid}
            self.assertIsNone(self.busy())
            self.assertTrue(handlers.worktree_followup_queue_busy(self.board, self.sid, record=self.record))

            # Case 2: un-observed handoff_pending while a passive followup is queued.
            self.board._dispatching_cli_followups.clear()
            self.store.get_latest_integration_job.return_value = None
            self.record['meta']['deferred_deploy'] = {'requested': True, 'turn_at': 10, 'source': 'agent_handoff'}
            self.assertEqual(self.busy(), 'handoff_pending')
            self.assertTrue(handlers.worktree_followup_queue_busy(self.board, self.sid, record=self.record))
            self.board._dispatching_cli_followups = {self.sid}
            self.assertIsNone(self.busy())
            self.assertTrue(handlers.worktree_followup_queue_busy(self.board, self.sid, record=self.record))

    def test_non_integrator_report_release(self):
        self.record['meta'].update(auto_merge_armed=False,
            pending_post_deploy_continuation={'batch_id': 'b', 'mode': 'report', 'request_id': 'r'},
            deploy_handoff={'batch_id': 'b', 'state': 'settled'})
        with patch.object(handlers, '_update_worktree_meta_if_current', side_effect=lambda store, row, updates, **kw:
                          self.store.update_worktree_meta(self.sid, updates)):
            handlers.finish_post_deploy_report(self.board, self.sid, 'r', completed=True)
        self.board.notify_scheduler_session_idle.assert_called_once_with(self.sid)

    def test_batch_release_deduplicates_sources(self):
        integrator._notify_delivery_sources_idle(self.board, {'sources': [{'session_id': self.sid}, {'session_id': self.sid}]})
        self.board.notify_scheduler_session_idle.assert_called_once_with(self.sid)


from tests.test_worktree_core import GitWorktreeFixture
from tests import test_worktree_deploy_continuation as continuation_fixture
from tatai import paths


class DeliveryReleaseIntegrationTests(GitWorktreeFixture):
    def setUp(self):
        super().setUp()
        self.sid = continuation_fixture.SID
        self.enterContext(patch.object(paths, 'DATA_DIR', self.data))
        self.store.set_settings({'auto_commit_main_after_deploy': False, 'sync_remote_before_deploy': False})
        _, self.checkout = self.create(self.sid)
        self.board = SimpleNamespace(lock=threading.RLock(), worktree_store=self.store,
            sessions={self.sid: {'status': 'completed', 'provider': 'codex'}}, followups={},
            pending_cli_followups={}, notify_scheduler_session_idle=Mock(), bump_event_seq=Mock())
        self.enterContext(patch.object(handlers, '_classify_auto_merge_turn', return_value=('completed', None)))
        self.enterContext(patch.object(handlers, '_read_agent_delivery_decision', return_value={'action': 'hold'}))
        self.enterContext(patch.object(integrator, '_archive_settled_antigravity_deploy'))
        self.enterContext(patch.object(integrator, 'schedule_post_deploy_continuations'))
        self.store.update_worktree_meta(self.sid, {'auto_merge_armed': False})

    def record(self):
        return self.store.get_worktree(self.sid)

    def meta(self):
        return self.record()['meta']

    def batch(self, **kwargs):
        return continuation_fixture.WorktreeDeployContinuationTests.started_batch(self, **kwargs)

    def assert_idle(self):
        self.board.notify_scheduler_session_idle.assert_called_with(self.sid)

    def test_merge_worker_early_exit_releases_idle(self):
        # The worker's inner finally releases in-flight ownership even on an early return.
        handlers._auto_merge_turns(self.board)[0].add(self.sid)
        job = {'repo_root': str(self.repo), 'conflict_attempts': 1, 'job_id': 'j'}
        with patch.object(handlers.worktree, '_operation_in_progress', return_value=True), \
             patch.object(handlers, '_renewing_merge_lease') as lease_context, \
             patch.object(handlers, '_transition_integration_job'):
            lease_context.return_value.__enter__.return_value = None
            handlers._run_auto_merge(self.board, self.sid, self.record(), self.store, job, {})
        self.assert_idle()
        self.assertNotIn(self.sid, handlers._auto_merge_turns(self.board)[0])

    def test_failed_batch_releases_idle(self):
        batch = self.batch(implicit=True)
        self.assertTrue(integrator._finish(self.board, str(self.repo), batch['batch_id'], error='failed'))
        self.assert_idle()

    def test_cancel_callback_releases_idle(self):
        self.store.update_worktree_meta(self.sid, {'deferred_deploy': {
            'requested': True, 'source': 'agent_handoff', 'turn_at': 10, 'handoff_turn_at': 10,
            'continue_after_deploy': True}})
        batch = self.batch()
        integrator.cancel_deploy_callback(self.board, self.sid, batch_id=batch['batch_id'])
        self.assert_idle()

    def test_dismiss_blocker_releases_sources(self):
        batch = self.batch()
        integrator._finish(self.board, str(self.repo), batch['batch_id'], error='failed')
        self.board.notify_scheduler_session_idle.reset_mock()
        row = self.store.get_repo_integrator(str(self.repo))
        status, _ = integrator.dismiss_blocker(self.board, row['session_id'], {'batch_id': batch['batch_id']})
        self.assertEqual(status, 200)
        self.assert_idle()

    def test_skip_integration_releases_idle(self):
        record = self.record()
        self.store.create_integration_job('skip-job', repo_root=str(self.repo), worktree_session_id=self.sid, bound_session_id=None,
            turn_key=handlers._integration_turn_key(record), branch_name=record['branch_name'],
            target_branch='main', state='queued', meta={})
        with patch('tatai.core.dispatch.wake_worktree_waiters'):
            status, _ = handlers._post_integration_action(self.board, self.store, record, 'skip-integration', {})
        self.assertEqual(status, 200)
        self.assert_idle()

    def test_integrator_report_completion_releases_idle(self):
        batch = self.batch()
        integrator._finish(self.board, str(self.repo), batch['batch_id'])
        pending = {'batch_id': batch['batch_id'], 'batch_seq': batch['batch_seq'], 'batch_state': 'settled',
                   'session_id': self.sid, 'mode': 'report', 'request_id': 'report', 'claimed': True}
        self.store.update_worktree_meta(self.sid, {'pending_post_deploy_continuation': pending})
        self.board.notify_scheduler_session_idle.reset_mock()
        integrator.finish_deploy_callback_report(self.board, self.sid, self.sid, 'report', completed=True)
        self.assert_idle()

    def test_failed_continuation_releases_idle(self):
        batch = self.batch()
        integrator._finish(self.board, str(self.repo), batch['batch_id'])
        pending = {'batch_id': batch['batch_id'], 'batch_seq': batch['batch_seq'], 'batch_state': 'settled',
                   'session_id': self.sid, 'mode': 'continue', 'request_id': 'continue', 'receipt': []}
        self.store.update_worktree_meta(self.sid, {'pending_post_deploy_continuation': pending})
        self.board.notify_scheduler_session_idle.reset_mock()
        with patch.object(integrator, '_continuation_session_ready', return_value=True), \
             patch.object(integrator, '_claim_post_deploy_continuation', side_effect=lambda store, rid, item:
                          bool(store.update_worktree_meta(rid, {'pending_post_deploy_continuation': {**item, 'claimed': True}}))), \
             patch('tatai.core.dispatch.dispatch_worktree_internal_followup', side_effect=RuntimeError('failed')):
            integrator.flush_pending_post_deploy_continuations(self.board)
        self.assert_idle()

    def test_deferred_install_success_and_failure_release(self):
        for pending in ({'status': 'ok'}, {'status': 'failed', 'error': 'failed'}):
            with self.subTest(pending=pending):
                batch = self.batch(implicit=True)
                integrator._finish(self.board, str(self.repo), batch['batch_id'], error='waiting',
                                   deferred_install={'status': 'waiting'})
                self.board.notify_scheduler_session_idle.reset_mock()
                integrator._apply_deferred_install_outcome(self.board, self.store, str(self.repo), batch['batch_id'], pending)
                self.assert_idle()

    def test_direct_deployment_settlement_release(self):
        self.store.update_worktree_meta(self.sid, {'deploy_handoff': {'state': 'started', 'at': 1}})
        self.assertTrue(handlers._settle_started_deployment(self.board, self.store, self.record(),
                        enabled=False, jobs=[], occupied=set()))
        self.assert_idle()

    def test_observed_merge_only_dispatch_release(self):
        with patch.object(integrator, 'reconcile_deployments'), \
             patch.object(handlers, '_reconcile_integration_jobs', return_value=False), \
             patch.object(handlers, '_observe_integration_turn', return_value=True), \
             patch.object(handlers, '_claim_integration_merges', return_value=False), \
             patch.object(integrator, 'dispatch_deployments'), \
             patch.object(integrator, 'flush_pending_handoff_rejections'), \
             patch.object(handlers, '_queue_deploy_handoff', return_value=None), \
             patch.object(handlers, '_main_sessions', return_value={}):
            handlers._dispatch_worktree_auto_merges(self.board)
        self.assert_idle()

    def test_failed_handoff_rejection_cleanup_releases_idle(self):
        pending = {'session_id': self.sid, 'request_id': 'rejected', 'message': 'failed', 'staged_at': 10}
        self.store.update_worktree_meta(self.sid, {'pending_handoff_rejection': pending})
        with patch.object(integrator, '_continuation_session_ready', return_value=True), \
             patch('tatai.core.dispatch.dispatch_worktree_internal_followup', side_effect=RuntimeError('failed')):
            integrator.flush_pending_handoff_rejections(self.board)
        self.assertIsNone(self.store.get_worktree(self.sid)['meta']['pending_handoff_rejection'])
        self.assert_idle()

    def test_post_deploy_commit_release(self):
        deploy_sid = 'deploy-session'
        receipt = {'state': 'skipped', 'at': 12}
        self.store.update_worktree_meta(self.sid, {'deploy_handoff': {'state': 'started', 'deploy_session_id': deploy_sid}})
        job = {'repo_root': str(self.repo), 'sid': deploy_sid, 'record_id': self.sid}
        handlers._main_deploy_state(self.board)[2][str(self.repo)] = job
        handlers._save_post_deploy_commit(self.board, self.store, job, receipt)
        self.assert_idle()


class CrossSliceReleaseTests(unittest.TestCase):
    """Queue and scheduler ownership have different release boundaries."""
    setUp = DeliveryGuardTests.setUp
    def test_queue_dispatches_for_single_model_and_deploy_active(self):
        for busy in (None, 'deploy_active', 'merge_active', 'handoff_pending', 'callback_pending'):
            with self.subTest(busy=busy), \
                    patch.object(handlers, 'worktree_delivery_busy', return_value=busy) as gate, \
                    patch.object(handlers, 'queued_followups_list', return_value=[{'request_id': 'q'}]), \
                    patch.object(handlers.threading, 'Thread') as thread:
                self.board.notify_scheduler_session_idle.reset_mock()
                self.assertEqual(handlers.notify_scheduler_if_delivery_idle(self.board, self.sid), busy is None)
                gate.assert_called_once_with(self.board, self.sid)
                if busy in (None, 'deploy_active'):
                    thread.return_value.start.assert_called_once()
                    self.assertNotIn('kwargs', thread.call_args.kwargs)
                    self.assertEqual(thread.call_args.kwargs['args'], (self.board,))
                else:
                    thread.assert_not_called()
                self.assertEqual(self.board.notify_scheduler_session_idle.call_count, int(busy is None))

    def test_reconcile_exhausted_merge_releases_outside_lock(self):
        job = {'worktree_session_id': self.sid, 'repo_root': '/test',
               'meta': {'restart_recoveries': handlers._MAX_INTEGRATION_RECOVERIES}}
        self.store.list_integration_jobs.return_value = [job]
        self.store.get_repo_lease.return_value = None
        with patch.object(handlers, '_transition_integration_job') as transition, \
                patch.object(handlers, 'notify_scheduler_if_delivery_idle') as notify:
            notify.side_effect = lambda *args: self.assertFalse(self.board.lock._is_owned())
            self.assertTrue(handlers._reconcile_integration_jobs(self.board, self.store))
            self.assertEqual(transition.call_args.args[3], 'blocked')
            notify.assert_called_once_with(self.board, self.sid)

    def test_claim_ignores_only_passive_queue_not_running_or_dispatching(self):
        job = {'worktree_session_id': self.sid, 'repo_root': '/test', 'target_branch': 'main', 'blocker': None}
        self.store.list_integration_jobs.return_value = [job]
        self.store.get_repo_lease.return_value = None
        self.store.claim_next_integration_job.return_value = None
        with patch.object(handlers, '_auto_merge_turn_inputs', return_value=({'status': 'running'}, {}, True, True)), \
                patch.object(handlers, '_transition_integration_job') as transition:
            handlers._claim_integration_merges(self.board, self.store, {}, {}, set(), [])
            self.phase.assert_called_with(self.board, self.sid, inputs=({'status': 'running'}, {}, False, True))
            transition.assert_not_called()  # stub classifier returns completed
            self.phase.return_value = ('running', None)
            handlers._claim_integration_merges(self.board, self.store, {}, {}, set(), [])
            self.assertEqual(transition.call_args.args[3], 'pending')

    def test_unavailable_worktree_claim_notifies_after_transition(self):
        self.record['status'] = 'cleaned'
        self.store.list_integration_jobs.return_value = [{'worktree_session_id': self.sid, 'repo_root': '/test'}]
        self.store.get_repo_lease.return_value = None
        with patch.object(handlers, '_transition_integration_job') as transition, \
                patch.object(handlers, 'notify_scheduler_if_delivery_idle') as notify:
            notify.side_effect = lambda *args: self.assertFalse(self.board.lock._is_owned())
            handlers._claim_integration_merges(self.board, self.store, {}, {}, set(), [])
            self.assertEqual(transition.call_args.args[3], 'skipped')
            notify.assert_called_once_with(self.board, self.sid)

    def test_direct_launch_failure_releases_after_write(self):
        self.record['meta'].update(auto_merge_armed=False, deploy_handoff={'launch_id': 'launch', 'state': 'queued'})
        with patch.object(handlers, '_update_worktree_meta_if_current', side_effect=lambda store, row, updates, **kw:
                          self.store.update_worktree_meta(self.sid, updates)), \
                patch.object(handlers, 'notify_scheduler_if_delivery_idle') as notify:
            notify.side_effect = lambda *args: self.assertFalse(self.board.lock._is_owned())
            handlers._finish_deploy_handoff(self.board, self.store, self.sid, 'launch', error='failed')
            self.assertEqual(self.record['meta']['deploy_handoff']['state'], 'blocked')
            notify.assert_called_once_with(self.board, self.sid)
