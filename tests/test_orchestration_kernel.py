"""Focused kernel invariants; all persistence is isolated in temporary directories."""
import ast
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest

from tatai.core.orchestration.contracts import *
from tatai.core.orchestration.store import OrchestrationStore
from tatai.core.orchestration.state_machine import (
    advance_run, apply_control_intent, can_auto_merge_or_deploy,
    on_async_review_result, plan_recovery, select_ready_nodes, sync_async_review_state)


class KernelTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, 'state.db')
        self.store = OrchestrationStore(self.path)
        self.store.create_run(RunRecord('run', 'root', coordinator_role='lead'))

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def intent(self, kind, payload=None, **kwargs):
        return apply_control_intent(self.store, 'run', ControlIntent(kind, payload or {}, **kwargs))

    def dispatch(self, *nodes):
        return self.intent(ControlIntentKind.DISPATCH, {'nodes': [n.to_dict() for n in nodes]})

    def finish(self, node_id, **receipt):
        return self.intent(ControlIntentKind.SUBMIT_RESULT,
                           {'receipt': StepReceipt(node_id=node_id, **receipt).to_dict()})

    def test_blocked_is_terminal_and_cancels_only_dependents(self):
        self.dispatch(TaskNode('blocked', scope=['a']), TaskNode('child', deps=['blocked']),
                      TaskNode('grandchild', deps=['child']), TaskNode('sibling', scope=['b']))
        self.finish('blocked', status=NodeStatus.BLOCKED, summary='missing prerequisite')
        outcome = advance_run(self.store, 'run')
        node = self.store.get_node('blocked')
        self.assertEqual(node.status, NodeStatus.BLOCKED)
        self.assertEqual(node.receipt.status, NodeStatus.BLOCKED)
        self.assertEqual(node.error, '')
        self.assertNotEqual(outcome.delivery_state, DeliveryState.PAUSED_NEEDS_HUMAN)
        self.assertEqual(self.store.get_node('child').error, 'upstream_blocked:blocked')
        self.assertEqual(self.store.get_node('grandchild').status, NodeStatus.CANCELED)
        self.assertEqual([n.node_id for n in outcome.ready_nodes], ['sibling'])
        with self.assertRaises(ValueError):
            self.finish('blocked')
        self.finish('sibling')
        self.assertNotEqual(advance_run(self.store, 'run').delivery_state,
                            DeliveryState.VERIFIED_DELIVERABLE)
        self.dispatch(TaskNode('replacement', scope=['a']))
        self.finish('replacement')
        self.assertEqual(advance_run(self.store, 'run').delivery_state,
                         DeliveryState.VERIFIED_DELIVERABLE)

    def test_later_same_parent_completion_covers_blocked_attempt(self):
        self.dispatch(TaskNode('parent', status=NodeStatus.PENDING),
                      TaskNode('attempt', parent_node_id='parent'))
        self.finish('attempt', status=NodeStatus.BLOCKED)
        self.dispatch(TaskNode('retry', parent_node_id='parent'))
        self.finish('retry')
        from tatai.core.orchestration.state_machine import _unresolved_failures
        self.assertEqual(_unresolved_failures(self.store.list_nodes('run')), [])
        self.finish('parent')
        self.assertEqual(advance_run(self.store, 'run').delivery_state,
                         DeliveryState.VERIFIED_DELIVERABLE)

    def settled_run(self, rid, outcome='completed', *, delivery=DeliveryState.IN_PROGRESS,
                    tier='fast_path_exempt', nodes=True, **meta):
        status = {'completed': RunStatus.COMPLETED, 'failed': RunStatus.FAILED,
                  'stopped': RunStatus.CANCELED, 'awaiting_async': RunStatus.AWAITING_ASYNC,
                  'paused_checkpoint': RunStatus.PAUSED}[outcome]
        self.store.create_run(RunRecord(rid, 'root', status=status, delivery_state=delivery,
            meta=dict(turn_lifecycle_managed=True, turn_settled=True, turn_outcome=outcome,
                      review_tier=tier, **meta)))
        if nodes:
            self.store.add_nodes(rid, [TaskNode(rid + '-old', role_id='prior', scope=['old.py'],
                status=NodeStatus.FAILED), TaskNode(rid + '-final', role_id='steward',
                scope=['new.py'], status=NodeStatus.COMPLETED)])
        return status

    def test_settled_authority_ignores_cross_role_scope_historical_failures(self):
        for outcome in ('completed', 'failed', 'stopped', 'awaiting_async', 'paused_checkpoint'):
            rid = 'settled-' + outcome
            expected = self.settled_run(rid, outcome)
            for _ in range(3):
                result = advance_run(self.store, rid)
                self.assertEqual(result.status, expected)
                self.assertEqual(result.delivery_state, DeliveryState.VERIFIED_DELIVERABLE
                                 if outcome == 'completed' else DeliveryState.IN_PROGRESS)
                self.assertEqual(self.store.get_node(rid + '-old').status, NodeStatus.FAILED)
            self.assertEqual(self.store.get_run(rid).meta['turn_outcome'], outcome)
        self.store.create_run(RunRecord('unknown', 'root', status=RunStatus.CANCELED,
            meta=dict(turn_settled=True, turn_outcome='unrecognized')))
        self.assertEqual(advance_run(self.store, 'unknown').status, RunStatus.CANCELED)

    def test_settled_review_event_matrix_preserves_execution_authority(self):
        events = ('cancelled', 'canceled', 'skipped', 'skipped_unavailable', 'error', 'failed',
                  'clean', 'resolved', 'dismissed', 'running', 'pending', 'queued')
        for outcome in ('completed', 'failed', 'stopped', 'awaiting_async', 'paused_checkpoint'):
            for nodes in (False, True):
                for event in events:
                    rid = f'matrix-{outcome}-{nodes}-{event}'
                    expected = self.settled_run(rid, outcome, nodes=nodes,
                        delivery=DeliveryState.VERIFIED_DELIVERABLE if outcome == 'completed'
                                 else DeliveryState.IN_PROGRESS)
                    with self.subTest(outcome=outcome, nodes=nodes, event=event):
                        run = sync_async_review_state(self.store, rid, status=event, verdict='CLEAN')
                        self.assertEqual(run.status, expected)
                        delivery = (DeliveryState.PREVIEW_PENDING_REVIEW if event in ('running', 'pending', 'queued')
                                    else DeliveryState.VERIFIED_DELIVERABLE) if outcome == 'completed' else DeliveryState.IN_PROGRESS
                        self.assertEqual(run.delivery_state, delivery)
                        self.assertEqual(run.meta['async_review_status'], event)
                        if nodes:
                            self.assertEqual(self.store.get_node(rid + '-old').status, NodeStatus.FAILED)

    def test_alert_bypass_and_explicit_release_are_asymmetric(self):
        for outcome in ('completed', 'failed', 'stopped', 'awaiting_async', 'paused_checkpoint'):
            for release in ('clean', 'resolved', 'dismissed'):
                rid = f'alert-{outcome}-{release}'
                expected = self.settled_run(rid, outcome)
                run = sync_async_review_state(self.store, rid, status='alert', findings=[{'severity': 'P1'}])
                alert_status = expected if outcome in ('failed', 'stopped') else RunStatus.PAUSED
                self.assertEqual((run.status, run.delivery_state), (alert_status, DeliveryState.BLOCKED_BY_REVIEW))
                for event in ('cancelled', 'canceled', 'skipped', 'skipped_missing', 'error', 'failed',
                              'running', 'pending', 'queued'):
                    run = sync_async_review_state(self.store, rid, status=event)
                    self.assertEqual((run.status, run.delivery_state), (alert_status, DeliveryState.BLOCKED_BY_REVIEW))
                    self.assertEqual(run.meta['async_review_verdict'], 'ALERT')
                    self.assertFalse(run.meta.get('async_review_bypassed'))
                run = sync_async_review_state(self.store, rid, status='clean', verdict='CLEAN',
                                              findings=[{'severity': 'P0'}])
                self.assertEqual(run.delivery_state, DeliveryState.BLOCKED_BY_REVIEW)
                run = sync_async_review_state(self.store, rid, status=release, verdict='CLEAN')
                self.assertEqual(run.status, expected)
                self.assertEqual(run.delivery_state, DeliveryState.VERIFIED_DELIVERABLE
                                 if outcome == 'completed' else DeliveryState.IN_PROGRESS)
                self.assertEqual(self.store.get_node(rid + '-old').status, NodeStatus.FAILED)

    def test_zero_node_human_pause_survives_every_review_event(self):
        for settled in (False, True):
            for event in ('alert', 'cancelled', 'skipped', 'error', 'failed', 'clean', 'resolved',
                          'dismissed', 'running', 'pending', 'queued'):
                rid = f'human-review-{settled}-{event}'
                self.store.create_run(RunRecord(rid, 'root', status=RunStatus.AWAITING_HUMAN,
                    delivery_state=DeliveryState.PAUSED_NEEDS_HUMAN,
                    meta=dict(turn_settled=settled, turn_outcome='completed')))
                run = sync_async_review_state(self.store, rid, status=event, verdict='CLEAN')
                self.assertEqual((run.status, run.delivery_state),
                                 (RunStatus.AWAITING_HUMAN, DeliveryState.PAUSED_NEEDS_HUMAN))
                self.assertFalse(can_auto_merge_or_deploy(run)[0])

    def test_review_bypass_is_limited_to_explicit_review_wait(self):
        for status in (RunStatus.RUNNING, RunStatus.AWAITING_ASYNC, RunStatus.COMPLETED):
            for delivery in (DeliveryState.IN_PROGRESS, DeliveryState.VERIFIED_DELIVERABLE):
                rid = f'not-review-wait-{status}-{delivery}'
                self.store.create_run(RunRecord(rid, 'root', status=status, delivery_state=delivery,
                    meta=dict(review_tier='async_gated_merge')))
                for event in ('cancelled', 'skipped', 'error', 'failed'):
                    run = sync_async_review_state(self.store, rid, status=event)
                    self.assertEqual((run.status, run.delivery_state), (status, delivery))
                    self.assertNotIn('async_review_bypassed', run.meta)
        self.store.create_run(RunRecord('latent-alert', 'root', status=RunStatus.COMPLETED,
            delivery_state=DeliveryState.PREVIEW_PENDING_REVIEW, meta=dict(async_review_verdict='ALERT')))
        run = sync_async_review_state(self.store, 'latent-alert', status='cancelled')
        self.assertEqual(run.delivery_state, DeliveryState.PREVIEW_PENDING_REVIEW)
        self.assertEqual(run.meta['async_review_verdict'], 'ALERT')

    def test_watch_wait_cannot_be_claimed_by_review_start_or_completion(self):
        for settled in (False, True):
            for pending in (False, True):
                # A settled watch outcome alone also identifies a machine wait.
                if not settled and not pending:
                    continue
                rid = f'watch-review-{settled}-{pending}'
                meta = dict(review_tier='sync_blocking', turn_settled=settled, turn_outcome='awaiting_async')
                if pending:
                    meta['pending_async_wait'] = dict(kind='async_watch', watch_id='watch')
                self.store.create_run(RunRecord(rid, 'root', status=RunStatus.AWAITING_ASYNC, meta=meta))
                for event in ('clean', 'resolved', 'dismissed', 'cancelled', 'running', 'queued', 'pending'):
                    run = sync_async_review_state(self.store, rid, status=event, verdict='CLEAN')
                    self.assertEqual((run.status, run.delivery_state),
                                     (RunStatus.AWAITING_ASYNC, DeliveryState.IN_PROGRESS))
                    self.assertNotIn('async_review_bypassed', run.meta)
                    if pending:
                        self.assertEqual(run.meta['pending_async_wait']['watch_id'], 'watch')

    def test_high_tier_bypass_does_not_rebound_and_new_activity_resets_it(self):
        for tier in ('async_gated_merge', 'sync_blocking'):
            rid = 'tier-bypass-' + tier
            self.store.create_run(RunRecord(rid, 'root',
                status=RunStatus.AWAITING_ASYNC if tier == 'sync_blocking' else RunStatus.COMPLETED,
                delivery_state=DeliveryState.IN_PROGRESS if tier == 'sync_blocking'
                               else DeliveryState.PREVIEW_PENDING_REVIEW,
                meta=dict(review_tier=tier)))
            self.store.add_nodes(rid, [TaskNode(rid + '-code', status=NodeStatus.COMPLETED, review_tier=tier)])
            run = sync_async_review_state(self.store, rid, status='cancelled')
            self.assertTrue(run.meta['async_review_bypassed'])
            for _ in range(3):
                self.assertEqual(advance_run(self.store, rid).delivery_state, DeliveryState.VERIFIED_DELIVERABLE)
            run = sync_async_review_state(self.store, rid, status='running')
            self.assertNotIn('async_review_bypassed', run.meta)
            self.assertEqual(run.delivery_state, DeliveryState.PREVIEW_PENDING_REVIEW)
            sync_async_review_state(self.store, rid, status='skipped')
            run = on_async_review_result(self.store, rid, verdict='CLEAN', findings=[])
            self.assertNotIn('async_review_bypassed', run.meta)
            sync_async_review_state(self.store, rid, status='running')
            sync_async_review_state(self.store, rid, status='skipped')
            apply_control_intent(self.store, rid, ControlIntent('dispatch',
                {'nodes': [TaskNode(rid + '-new').to_dict()]}))
            self.assertNotIn('async_review_bypassed', self.store.get_run(rid).meta)
            self.assertNotIn('async_review_verdict', self.store.get_run(rid).meta)
        self.store.create_run(RunRecord('explicit-tier', 'root', status=RunStatus.COMPLETED,
            meta=dict(review_tier='fast_path_exempt', async_review_bypassed=True)))
        self.store.add_nodes('explicit-tier', [TaskNode('explicit-code', status=NodeStatus.COMPLETED)])
        self.assertEqual(advance_run(self.store, 'explicit-tier', review_tier='sync_blocking').status,
                         RunStatus.AWAITING_ASYNC)

    def test_settled_preview_release_and_node_free_legacy_review_wait(self):
        for outcome in ('completed', 'failed', 'stopped', 'awaiting_async', 'paused_checkpoint'):
            for release in ('cancelled', 'clean', 'resolved', 'dismissed'):
                rid = f'preview-release-{outcome}-{release}'
                expected = self.settled_run(rid, outcome, nodes=False,
                    delivery=DeliveryState.PREVIEW_PENDING_REVIEW, tier='async_gated_merge')
                run = sync_async_review_state(self.store, rid, status=release, verdict='CLEAN')
                self.assertEqual(run.status, expected)
                self.assertEqual(run.delivery_state, DeliveryState.VERIFIED_DELIVERABLE
                                 if outcome == 'completed' else DeliveryState.IN_PROGRESS)
        for managed in (False, True):
            rid = f'legacy-review-{managed}'
            self.store.create_run(RunRecord(rid, 'root', status=RunStatus.AWAITING_ASYNC,
                meta=dict(review_tier='sync_blocking', turn_lifecycle_managed=managed)))
            run = sync_async_review_state(self.store, rid, status='clean', verdict='CLEAN')
            self.assertEqual(run.status, RunStatus.RUNNING if managed else RunStatus.COMPLETED)
        self.settled_run('keep-preview', delivery=DeliveryState.PREVIEW_PENDING_REVIEW, tier='async_gated_merge')
        self.assertEqual(advance_run(self.store, 'keep-preview').delivery_state, DeliveryState.PREVIEW_PENDING_REVIEW)
        self.settled_run('watch-preview', 'awaiting_async', delivery=DeliveryState.PREVIEW_PENDING_REVIEW)
        self.assertEqual(advance_run(self.store, 'watch-preview').delivery_state, DeliveryState.PREVIEW_PENDING_REVIEW)

    def test_terminal_authority_modules_respect_locked_size(self):
        from tatai.core.orchestration import runtime_bridge, state_machine
        for module, limit in ((state_machine, 550), (runtime_bridge, 600)):
            source = Path(module.__file__).read_text()
            self.assertLessEqual(len(source.splitlines()), limit)
            for node in ast.walk(ast.parse(source)):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    self.assertLessEqual(node.end_lineno - node.lineno + 1, 120, node.name)

    def test_machine_wait_dispatch_exchange_and_idempotence(self):
        for kind in ('async_watch', 'probe'):
            results = []
            for wait_first in (False, True):
                rid = kind + str(wait_first)
                self.store.create_run(RunRecord(rid, 'root'))
                wait = ControlIntent('wait_or_confirm', dict(kind=kind, summary='wait', watch_id='job'), run_id=rid)
                dispatch = ControlIntent('dispatch', {'nodes': [TaskNode('task-' + rid).to_dict()]}, run_id=rid)
                for intent in ((wait, dispatch) if wait_first else (dispatch, wait)):
                    apply_control_intent(self.store, rid, intent)
                self.assertFalse(apply_control_intent(self.store, rid, wait).applied)
                run = self.store.get_run(rid)
                results.append((run.status, run.delivery_state, run.meta['pending_async_wait']))
                self.assertEqual(len(select_ready_nodes(self.store, rid)), 1)
            self.assertEqual(results[0], results[1])
            self.assertEqual(results[0][:2], (RunStatus.RUNNING, DeliveryState.IN_PROGRESS))
            self.assertTrue(results[0][2]['deferred'])

    def test_independent_machine_wait_preserves_progress_and_preview(self):
        for kind in ('async_watch', 'probe'):
            for managed in (False, True):
                for preview in (False, True):
                    rid = f'{kind}-{managed}-{preview}'
                    delivery = DeliveryState.PREVIEW_PENDING_REVIEW if preview else DeliveryState.IN_PROGRESS
                    self.store.create_run(RunRecord(rid, 'root', delivery_state=delivery,
                        meta=dict(turn_lifecycle_managed=managed, turn_settled=False)))
                    self.store.add_nodes(rid, [TaskNode('step-' + rid, status=NodeStatus.RUNNING)])
                    apply_control_intent(self.store, rid, ControlIntent('wait_or_confirm', dict(kind=kind),
                        run_id=rid, node_id='step-' + rid))
                    self.store.update_node('step-' + rid, status=NodeStatus.COMPLETED)
                    result = advance_run(self.store, rid)
                    self.assertEqual((result.status, result.delivery_state), (RunStatus.AWAITING_ASYNC, delivery))
                    self.assertFalse(can_auto_merge_or_deploy(self.store.get_run(rid))[0])

    def test_machine_wait_cannot_relax_human_or_review_gate(self):
        for kind in ('design_confirm', '', 'unknown'):
            rid = 'human-' + kind
            self.store.create_run(RunRecord(rid, 'root'))
            apply_control_intent(self.store, rid, ControlIntent('wait_or_confirm', dict(kind=kind)))
            self.assertEqual(self.store.get_run(rid).status, RunStatus.AWAITING_HUMAN)
            self.assertEqual(select_ready_nodes(self.store, rid), [])
            with self.assertRaises(ValueError):
                apply_control_intent(self.store, rid, ControlIntent('dispatch', {'nodes': [TaskNode('unsafe').to_dict()]}))
            with self.assertRaisesRegex(ValueError, 'unresolved safety gate'):
                apply_control_intent(self.store, rid, ControlIntent('wait_or_confirm', dict(kind='async_watch')))
            self.assertEqual(self.store.get_run(rid).delivery_state, DeliveryState.PAUSED_NEEDS_HUMAN)
        self.store.update_run('run', delivery_state=DeliveryState.BLOCKED_BY_REVIEW)
        with self.assertRaises(ValueError):
            self.intent('wait_or_confirm', dict(kind='probe'))
        self.assertEqual(self.store.get_run('run').delivery_state, DeliveryState.BLOCKED_BY_REVIEW)

    def test_wait_projection_confirmation_dominates_in_any_order(self):
        from tatai.core.orchestration.state_machine import resolve_wait_projection
        machine = dict(kind='async_watch', watch_id='job', summary='machine')
        for kind in ('design_confirm', '', 'unknown'):
            human = dict(kind=kind, summary='human')
            for waits in ([machine, human], [human, machine]):
                for ready in (False, True):
                    result = resolve_wait_projection(waits, has_ready_delegations=ready)
                    self.assertTrue(result['design_confirm_requested'])
                    self.assertEqual(result['design_confirm_summary'], 'human')
                    self.assertIsNone(result['async_handoff'])
        self.assertEqual(resolve_wait_projection([machine], has_ready_delegations=True), {'deferred_wait': machine})
        self.assertEqual(resolve_wait_projection([machine])['async_handoff']['watch_id'], 'job')

    def test_round_trip_contracts(self):
        records = [RunRecord('a', 'b'), TaskNode('n', receipt=StepReceipt()),
                   StepReceipt(), OrchestrationEvent('a', 'e'),
                   ControlIntent(ControlIntentKind.DISPATCH),
                   RecoveryDecision('n', RecoveryAction.REPLAY_CLEAN),
                   AdvanceOutcome('a', ready_nodes=[TaskNode('n')])]
        for record in records:
            with self.subTest(cls=type(record).__name__):
                self.assertEqual(type(record).from_dict(json.loads(json.dumps(record.to_dict()))), record)
        with self.assertRaises(ValueError):
            TaskNode.from_dict({'node_id': 'n', 'status': 'invalid'})

    def test_dag_ready_order_and_reopen(self):
        self.dispatch(TaskNode('first'), TaskNode('second', deps=['first']))
        self.assertEqual([n.node_id for n in select_ready_nodes(self.store, 'run')], ['first'])
        self.finish('first')
        self.assertEqual([n.node_id for n in advance_run(self.store, 'run').ready_nodes], ['second'])
        self.finish('second')
        advance_run(self.store, 'run')
        self.assertEqual(can_auto_merge_or_deploy(self.store.get_run('run')), (True, 'ok'))
        self.store.close()
        self.store = OrchestrationStore(self.path)
        self.assertEqual(len(self.store.list_nodes('run')), 2)
        self.assertEqual(os.stat(self.path).st_mode & 0o777, 0o600)
        self.assertEqual(self.store._db.execute('PRAGMA journal_mode').fetchone()[0], 'wal')
        events = self.store.list_events('run')
        self.assertEqual(self.store.list_events('run', events[-1].seq), [])

    def test_invalid_dags_atomic(self):
        invalid = [[TaskNode('a', deps=['missing'])], [TaskNode('a', deps=['a'])],
                   [TaskNode('a', deps=['b']), TaskNode('b', deps=['a'])],
                   [TaskNode('a'), TaskNode('a')]]
        for nodes in invalid:
            with self.subTest(nodes=nodes), self.assertRaises(ValueError):
                self.dispatch(*nodes)
            self.assertEqual(self.store.list_nodes('run'), [])
            self.assertEqual(self.store.list_events('run'), [])
        with self.assertRaises(ValueError):
            self.dispatch(TaskNode('x', side_effect_class=SideEffectClass.EXTERNAL_SIDE_EFFECT))

    def test_all_intents_and_exactly_once(self):
        self.intent(ControlIntentKind.PUBLISH_SPEC, {'spec': {'invariants': ['safe']}})
        self.assertEqual(self.store.get_run('run').spec, {'invariants': ['safe']})
        intent = ControlIntent(ControlIntentKind.DISPATCH, {'nodes': [TaskNode('a').to_dict()]})
        self.store.record_control_intent('run', intent)
        self.assertEqual(len(self.store.list_pending_intents('run')), 1)
        apply_control_intent(self.store, 'run', intent)
        self.assertFalse(apply_control_intent(self.store, 'run', intent).applied)
        self.assertEqual(self.store.list_pending_intents('run'), [])
        self.intent(ControlIntentKind.CANCEL_OR_REPLAN, {'node_ids': ['a'],
                    'nodes': [TaskNode('replacement').to_dict()]})
        self.assertEqual(self.store.get_node('a').status, NodeStatus.CANCELED)
        self.finish('replacement', summary='done')
        self.intent(ControlIntentKind.WAIT_OR_CONFIRM, {'reason': 'check'})
        self.assertEqual(self.store.get_run('run').status, RunStatus.AWAITING_HUMAN)
        self.assertFalse(can_auto_merge_or_deploy(self.store.get_run('run'))[0])
        self.assertEqual(select_ready_nodes(self.store, 'run'), [])
        with self.assertRaises(ValueError):
            self.dispatch(TaskNode('unsafe-resume'))

    def test_cross_run_results_and_atomic_cancel(self):
        self.dispatch(TaskNode('a'))
        self.store.create_run(RunRecord('other', 'root'))
        self.store.add_nodes('other', [TaskNode('foreign')])
        with self.assertRaises(ValueError):
            self.finish('foreign')
        with self.assertRaises(ValueError):
            self.intent(ControlIntentKind.CANCEL_OR_REPLAN, {'node_ids': ['a', 'foreign']})
        self.assertEqual(self.store.get_node('a').status, NodeStatus.PENDING)
        self.finish('a')
        with self.assertRaises(ValueError):
            self.finish('a', status=NodeStatus.FAILED)

    def test_tokens_expiry_revocation_scope(self):
        self.dispatch(TaskNode('a', role_id='worker'))
        token = self.store.issue_step_token('run', role_id='lead', is_coordinator=True)
        self.assertTrue(self.store.validate_step_token(token, run_id='run')['is_coordinator'])
        self.assertIsNone(self.store.validate_step_token(token, run_id='wrong'))
        self.store.revoke_step_token(token)
        self.assertIsNone(self.store.validate_step_token(token))
        token = self.store.issue_step_token('run', node_id='a', role_id='worker', ttl_seconds=-1)
        self.assertIsNone(self.store.validate_step_token(token))
        token = self.store.issue_step_token('run', node_id='a', role_id='worker')
        self.assertIsNotNone(self.store.validate_step_token(token, node_id='a', role_id='worker'))
        for kwargs in [{'role_id': 'wrong', 'is_coordinator': True},
                       {'node_id': 'a', 'role_id': 'wrong'}, {'role_id': 'worker'},
                       {'role_id': 'lead', 'is_coordinator': True, 'root_session_id': 'wrong'}]:
            with self.assertRaises(ValueError):
                self.store.issue_step_token('run', **kwargs)

    def test_safe_recovery_levels(self):
        for index, side in enumerate([SideEffectClass.READ_ONLY_IDEMPOTENT,
                                      SideEffectClass.LOCAL_ISOLATED_WRITE]):
            for evidence, action in [('completed', RecoveryAction.CLAIM_EXISTING),
                                     ('unknown', RecoveryAction.REPLAY_CLEAN)]:
                node_id = str(index) + evidence
                self.dispatch(TaskNode(node_id, side_effect_class=side))
                self.store.update_node(node_id, status=NodeStatus.RUNNING)
                decision = plan_recovery(self.store, 'run', probe_fn=lambda _: evidence)[0]
                self.assertEqual(decision.action, action)
                self.assertEqual(decision.rebuild_worktree,
                                 evidence != 'completed' and side == SideEffectClass.LOCAL_ISOLATED_WRITE)
                if action == RecoveryAction.REPLAY_CLEAN:
                    self.finish(node_id)

    def test_external_recovery_never_blindly_replays(self):
        cases = [('completed', RecoveryAction.CLAIM_EXISTING),
                 ('not_started', RecoveryAction.DISPATCH_FRESH),
                 ('unknown', RecoveryAction.PAUSE_FOR_HUMAN),
                 ('in_progress', RecoveryAction.PAUSE_FOR_HUMAN),
                 ('exception', RecoveryAction.PAUSE_FOR_HUMAN)]
        for index, (evidence, action) in enumerate(cases):
            run_id, node_id = 'external' + str(index), 'operation' + str(index)
            self.store.create_run(RunRecord(run_id, 'root'))
            self.store.add_nodes(run_id, [TaskNode(node_id, side_effect_class=SideEffectClass.EXTERNAL_SIDE_EFFECT,
                                 idempotency_key='key', external_handle='remote-task')])
            self.store.update_node(node_id, status=NodeStatus.INTEGRATING)
            def probe(node):
                self.assertEqual(node.external_handle, 'remote-task')
                if evidence == 'exception':
                    raise RuntimeError('unavailable')
                return evidence
            decision = plan_recovery(self.store, run_id, probe_fn=probe)[0]
            self.assertEqual(decision.action, action)
            self.assertNotEqual(decision.action, RecoveryAction.REPLAY_CLEAN)
            if action == RecoveryAction.PAUSE_FOR_HUMAN:
                self.assertEqual(self.store.get_node(node_id).status, NodeStatus.PAUSED_NEEDS_HUMAN)
                self.assertEqual(self.store.get_run(run_id).delivery_state, DeliveryState.PAUSED_NEEDS_HUMAN)
                self.assertFalse(can_auto_merge_or_deploy(self.store.get_run(run_id))[0])

    def test_review_gates(self):
        self.dispatch(TaskNode('a'))
        self.finish('a')
        advance_run(self.store, 'run', review_tier=ReviewPolicyTier.ASYNC_GATED_MERGE)
        run = self.store.get_run('run')
        self.assertEqual(run.delivery_state, DeliveryState.PREVIEW_PENDING_REVIEW)
        self.assertFalse(can_auto_merge_or_deploy(run)[0])
        advance_run(self.store, 'run')
        self.assertFalse(can_auto_merge_or_deploy(self.store.get_run('run'))[0])
        run = on_async_review_result(self.store, 'run', verdict='CLEAN', findings=[])
        self.assertTrue(can_auto_merge_or_deploy(run)[0])
        run = on_async_review_result(self.store, 'run', verdict='ALERT', findings=[{'severity': 'P0'}])
        self.assertEqual(run.delivery_state, DeliveryState.BLOCKED_BY_REVIEW)
        advance_run(self.store, 'run')
        self.assertFalse(can_auto_merge_or_deploy(self.store.get_run('run'))[0])

    def test_sync_requires_clean_review(self):
        self.dispatch(TaskNode('a'))
        advance_run(self.store, 'run', review_tier=ReviewPolicyTier.SYNC_BLOCKING)
        self.finish('a')
        advance_run(self.store, 'run', review_tier=ReviewPolicyTier.SYNC_BLOCKING)
        self.assertEqual(self.store.get_run('run').delivery_state, DeliveryState.IN_PROGRESS)
        self.assertFalse(can_auto_merge_or_deploy(self.store.get_run('run'))[0])
        self.dispatch(TaskNode('review', task_kind=TaskKind.REVIEW))
        self.finish('review', verdict='CLEAN')
        advance_run(self.store, 'run')
        self.assertTrue(can_auto_merge_or_deploy(self.store.get_run('run'))[0])

    def test_transaction_rollback_and_concurrent_events(self):
        with self.assertRaises(RuntimeError):
            with self.store.transaction():
                self.store.update_run('run', spec={'bad': True})
                self.store.append_event('run', 'bad')
                raise RuntimeError()
        self.assertEqual(self.store.get_run('run').spec, {})
        threads = [threading.Thread(target=self.store.append_event, args=('run', 'tick')) for _ in range(12)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(len(self.store.list_events('run')), 12)
        self.assertEqual(len({e.seq for e in self.store.list_events('run')}), 12)

    def test_recovery_does_not_overwrite_concurrent_completion(self):
        self.dispatch(TaskNode('a'))
        self.store.update_node('a', status=NodeStatus.RUNNING)
        def probe(node):
            self.finish(node.node_id)
            return 'unknown'
        decisions = plan_recovery(self.store, 'run', probe_fn=probe)
        self.assertEqual(decisions[0].action, RecoveryAction.NOOP)
        self.assertEqual(self.store.get_node('a').status, NodeStatus.COMPLETED)

    def test_new_work_invalidates_async_review(self):
        self.dispatch(TaskNode('a'))
        self.finish('a')
        advance_run(self.store, 'run', review_tier=ReviewPolicyTier.ASYNC_GATED_MERGE)
        on_async_review_result(self.store, 'run', verdict='CLEAN', findings=[])
        self.dispatch(TaskNode('b'))
        self.finish('b')
        advance_run(self.store, 'run')
        self.assertEqual(self.store.get_run('run').delivery_state, DeliveryState.PREVIEW_PENDING_REVIEW)
        self.assertFalse(can_auto_merge_or_deploy(self.store.get_run('run'))[0])

    def test_revise_repair_clean_and_review_order(self):
        self.dispatch(TaskNode('code-old', task_kind=TaskKind.CODE))
        self.finish('code-old')
        self.dispatch(TaskNode('review-old', task_kind=TaskKind.REVIEW))
        self.finish('review-old', verdict='REVISE')
        advance_run(self.store, 'run', review_tier=ReviewPolicyTier.SYNC_BLOCKING)
        self.assertFalse(can_auto_merge_or_deploy(self.store.get_run('run'))[0])
        self.dispatch(TaskNode('repair', task_kind=TaskKind.CODE))
        self.finish('repair')
        advance_run(self.store, 'run')
        self.assertFalse(can_auto_merge_or_deploy(self.store.get_run('run'))[0])
        self.dispatch(TaskNode('review-new', task_kind=TaskKind.REVIEW))
        self.finish('review-new', verdict='CLEAN')
        advance_run(self.store, 'run')
        self.assertTrue(can_auto_merge_or_deploy(self.store.get_run('run'))[0])
        self.dispatch(TaskNode('review-alert', task_kind=TaskKind.REVIEW))
        self.finish('review-alert', verdict='ALERT')
        advance_run(self.store, 'run')
        self.assertFalse(can_auto_merge_or_deploy(self.store.get_run('run'))[0])
        self.dispatch(TaskNode('review-final', task_kind=TaskKind.REVIEW))
        self.finish('review-final', verdict='CLEAN')
        advance_run(self.store, 'run')
        self.assertTrue(can_auto_merge_or_deploy(self.store.get_run('run'))[0])

    def test_failed_retry_and_canceled_history_do_not_deadlock(self):
        self.dispatch(TaskNode('failed', task_kind=TaskKind.CODE))
        self.finish('failed', status=NodeStatus.FAILED)
        advance_run(self.store, 'run')
        self.assertEqual(self.store.get_run('run').status, RunStatus.FAILED)
        self.dispatch(TaskNode('retry', task_kind=TaskKind.CODE))
        self.finish('retry')
        self.dispatch(TaskNode('obsolete'))
        self.intent(ControlIntentKind.CANCEL_OR_REPLAN, {'node_ids': ['obsolete'],
                    'nodes': [TaskNode('replacement').to_dict()]})
        self.finish('replacement')
        advance_run(self.store, 'run')
        self.assertTrue(can_auto_merge_or_deploy(self.store.get_run('run'))[0])

    def test_unrelated_success_cannot_erase_failure(self):
        self.dispatch(TaskNode('failed', task_kind=TaskKind.CODE, scope=['critical']))
        self.finish('failed', status=NodeStatus.FAILED)
        self.dispatch(TaskNode('other', task_kind=TaskKind.CODE, scope=['unrelated']))
        self.finish('other')
        advance_run(self.store, 'run')
        self.assertFalse(can_auto_merge_or_deploy(self.store.get_run('run'))[0])

    def test_clean_unlocks_review_block_but_not_unfinished_or_human_work(self):
        self.dispatch(TaskNode('a'))
        self.finish('a')
        on_async_review_result(self.store, 'run', verdict='ALERT', findings=[{'severity': 'P1'}])
        run = on_async_review_result(self.store, 'run', verdict='CLEAN', findings=[])
        self.assertTrue(can_auto_merge_or_deploy(run)[0])
        self.dispatch(TaskNode('unfinished'))
        on_async_review_result(self.store, 'run', verdict='ALERT', findings=[])
        run = on_async_review_result(self.store, 'run', verdict='CLEAN', findings=[])
        self.assertEqual(run.status, RunStatus.RUNNING)
        self.assertFalse(can_auto_merge_or_deploy(run)[0])
        self.store.update_node('unfinished', status=NodeStatus.PAUSED_NEEDS_HUMAN)
        advance_run(self.store, 'run')
        run = on_async_review_result(self.store, 'run', verdict='CLEAN', findings=[])
        self.assertEqual(run.delivery_state, DeliveryState.PAUSED_NEEDS_HUMAN)

    def test_core_architecture_limits(self):
        base = Path(__file__).resolve().parents[1] / 'tatai/core/orchestration'
        for name in ['contracts.py', 'store.py', 'state_machine.py']:
            source = (base / name).read_text()
            self.assertLessEqual(len(source.splitlines()), 550)
            tree = ast.parse(source)
            for item in ast.walk(tree):
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    self.assertLessEqual(item.end_lineno - item.lineno + 1, 100)
                if isinstance(item, ast.Import):
                    self.assertNotIn('re', [alias.name for alias in item.names])
                if isinstance(item, ast.ImportFrom):
                    self.assertNotEqual(item.module, 're')


if __name__ == '__main__':
    unittest.main()
