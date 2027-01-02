"""Targeted production boundary tests with real SQLite, HTTP and Git."""
import concurrent.futures
import ast
from contextlib import closing
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch, Mock
from urllib.error import HTTPError
from urllib.request import Request, urlopen

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from tatai import paths
from tatai.core import prompts, teams, team_orchestrator
from tatai.core.board import Board
from tatai.core.orchestration import runtime_bridge as bridge
from tatai.core.orchestration.contracts import (DeliveryState, NodeStatus, RunRecord,
                                               RunStatus, TaskNode, SideEffectClass)
from tatai.core.orchestration.store import OrchestrationStore
from tatai.web.handler import Handler
from tatai.web.handlers import worktree as worktree_handlers


class OrchestrationIntegrationTests(unittest.TestCase):
    def setUp(self):
        proposal_isolation = patch.dict(os.environ, TOWER_PROPOSAL_REVIEW_ENABLED='0')
        proposal_isolation.start()
        self.addCleanup(proposal_isolation.stop)
        model_catalog = patch.object(Board, 'available_models', return_value=[
            {'id': 'gpt-6.2-sol', 'default_effort': 'medium', 'efforts': ['low', 'medium', 'high', 'xhigh']}])
        model_catalog.start()
        self.addCleanup(model_catalog.stop)
        self.temp = tempfile.TemporaryDirectory(prefix='tower-orch-integration-')
        self.addCleanup(self.temp.cleanup)
        self.data = Path(self.temp.name) / 'data'
        self.data.mkdir()
        self.workspace = Path(self.temp.name) / 'repo'
        self.workspace.mkdir()
        self.patch = patch.object(paths, 'DATA_DIR', self.data)
        self.patch.start()
        self.addCleanup(self.patch.stop)
        teams._invalidate_cache()
        self.cfg = teams.daily_dev_preset()
        self.cfg['final_gate']['enabled'] = False
        self.sid = 'aabb0000-0000-4000-8000-000000000001'
        teams.enable_team_session(self.sid, self.cfg)
        self.board = Board(('127.0.0.1', 0), Handler)
        self.addCleanup(self.board.server_close)
        self.board.sessions[self.sid] = dict(session_id=self.sid, provider='codex', status='completed',
            cwd=str(self.workspace), title='Integration', observed_by_board=True, updated_at=time.time())
        self.env = bridge.begin_step_control_session(self.sid, 'lead', is_coordinator=True)
        self.run_id = self.env['TOWER_TEAM_RUN_ID']
        self.token = self.env['TOWER_TEAM_STEP_TOKEN']

    def test_physical_commit_identity_large_history_and_fail_closed(self):
        root = str(self.workspace)
        historical = ['old%02d.py' % n for n in range(25)]
        current = ['current1.py', 'current2.py']
        for path in historical:
            (self.workspace / path).write_text('previous')
        before = {p: ('M', 1, 8) for p in historical}
        digests = {p: team_orchestrator._path_content_digest(root, p) for p in historical}
        raw = [p + team_orchestrator._DELETION_SUFFIX for p in historical]
        committed = historical + current
        with patch.object(team_orchestrator, '_snapshot_non_git_workspace', return_value={}):
            observed = team_orchestrator._physical_step_diff(root, raw, before, {}, digests, committed)
            self.assertEqual(set(observed), set(current))
            evidence = team_orchestrator._chunk_boundary_evidence(
                dict(committed_files=committed, commit_deltas=[dict(files=committed[:20])],
                     reply_meta=dict(disk_diff_files=observed)), repair_cwd=root, gate_cwd=root,
                isolated_slice=True, sibling_scopes=[], uncommitted=[], prior_written_files=historical,
                contract_boundaries=committed)
            self.assertEqual(set(evidence), set(current))
            (self.workspace / historical[-1]).write_text('Previous')
            observed = team_orchestrator._physical_step_diff(root, raw, before, {}, digests, committed)
            self.assertIn(historical[-1], observed)
            evidence = team_orchestrator._chunk_boundary_evidence(
                dict(committed_files=committed, reply_meta=dict(disk_diff_files=observed)),
                repair_cwd=root, gate_cwd=root, isolated_slice=True, sibling_scopes=[], uncommitted=[],
                prior_written_files=historical, contract_boundaries=committed)
            self.assertIn(historical[-1], evidence)
            (self.workspace / historical[-2]).unlink()
            self.assertIn(historical[-2], team_orchestrator._physical_step_diff(
                root, [], before, {}, digests, []))
            self.assertIn(raw[0], team_orchestrator._physical_step_diff(root, raw, before, {}, {}, committed))
        link = self.workspace / 'link'; link.symlink_to('old00.py')
        self.assertEqual(team_orchestrator._path_content_digest(root, 'link'), ('LINK', 'old00.py'))
        self.assertEqual(team_orchestrator._path_content_digest(root, 'missing'), ('MISSING',))
        self.assertIsNone(team_orchestrator._path_content_digest(root, '.'))
        large = self.workspace / 'large'; large.write_bytes(b'x' * (4 * 1024 * 1024 + 1))
        self.assertIsNone(team_orchestrator._path_content_digest(root, 'large'))

    def test_historical_committed_external_paths_use_explicit_namespace(self):
        outside = str((Path(self.temp.name) / 'external' / 'prior.py').resolve())
        kwargs = dict(repair_cwd=str(self.workspace), gate_cwd=str(self.workspace), isolated_slice=True,
                      sibling_scopes=[], uncommitted=[], prior_written_files=[outside], contract_boundaries=[outside])
        result = dict(committed_files=[outside], changed_files=[outside])
        with patch.object(team_orchestrator.team_policy, 'is_ephemeral_temp_path', return_value=False):
            self.assertEqual(team_orchestrator._chunk_boundary_evidence(result, **kwargs), [])
            self.assertEqual(team_orchestrator._chunk_boundary_evidence(result,
                **dict(kwargs, contract_boundaries=['prior.py'])), [outside])
            self.assertEqual(team_orchestrator._chunk_boundary_evidence(
                dict(result, reply_meta=dict(disk_diff_files=[outside])), **kwargs), [outside])

    def store(self):
        return OrchestrationStore(self.data / 'orchestration.sqlite3')

    def task(self, **changes):
        return dict(task_kind='code', side_effect_class='local_isolated_write', brief='implement',
                    target_role='coder', **changes)

    def invoke(self, name, arguments, token=None):
        return bridge.invoke_control(token or self.token, name, arguments)

    def test_dispatch_and_machine_wait_exchange_projection_and_receipts(self):
        for kind in ('async_watch', 'probe'):
            for wait_first in (False, True):
                rid = self.sid + ':' + kind + str(wait_first)
                env = bridge.begin_step_control_session(self.sid, 'lead', is_coordinator=True, run_id=rid)
                token = env['TOWER_TEAM_STEP_TOKEN']
                wait = dict(kind=kind, summary='wait', **({'watch_id': 'job'} if kind == 'async_watch'
                            else {'probe_command': 'test -f ready'}))
                calls = [('tower_dispatch_tasks', {'tasks': [self.task()]}), ('tower_wait_or_confirm', wait)]
                if wait_first: calls.reverse()
                responses = {name: self.invoke(name, args, token) for name, args in calls}
                self.assertTrue(all(r['ok'] for r in responses.values()), responses)
                dispatched = responses['tower_dispatch_tasks']
                self.assertEqual(dispatched['dispatch_state'], 'queued_not_started')
                self.assertEqual(dispatched['ready_node_ids'], dispatched['accepted_node_ids'])
                if not wait_first:
                    self.assertEqual(responses['tower_wait_or_confirm']['wait_state'], 'deferred_for_dispatch')
                with closing(self.store()) as store:
                    run = store.get_run(rid)
                self.assertEqual((run.status, run.delivery_state), (RunStatus.RUNNING, DeliveryState.IN_PROGRESS))
                self.assertTrue(run.meta['pending_async_wait']['deferred'])
                out = bridge.project_control_intents(bridge.finish_step_control_session(token, rid), self.cfg)
                self.assertEqual(len(out['delegations']), 1)
                self.assertEqual(out['deferred_wait'], wait)
                self.assertIsNone(out['step_status'])
                self.assertIsNone(out['async_handoff'])
                self.assertIsNone(out['probe_directive'])

    def test_independent_wait_completes_coordinator_but_not_waiting_worker(self):
        for coordinator in (True, False):
            for kind in ('async_watch', 'probe'):
                rid = f'{kind}-{coordinator}'
                cfg = dict(self.cfg, orchestration_control_enabled=True)
                role = next(r for r in self.cfg['roles'] if r['id'] == ('lead' if coordinator else 'coder'))
                @bridge.controlled_step
                def fake(board, root_sid, team_cfg, role, root_req_id=None, dynamic_controller=False):
                    env = bridge.current_control_env()
                    if coordinator:
                        response = bridge.invoke_control(env['TOWER_TEAM_STEP_TOKEN'], 'tower_wait_or_confirm',
                            dict(kind=kind, summary='wait', **({'watch_id': 'job'} if kind == 'async_watch'
                                 else {'probe_command': 'test -f ready'})))
                        self.assertEqual(response['wait_state'], 'awaiting_async')
                        self.assertEqual(response['run_status'], 'awaiting_async')
                    return dict(clean_reply='wait', reply_meta={'step_status': 'waiting'})
                result = fake(self.board, self.sid, cfg, role, root_req_id=rid, dynamic_controller=coordinator)
                with closing(self.store()) as store:
                    nodes = store.list_nodes(self.sid + ':' + rid)
                    self.assertEqual(nodes[-1].status, NodeStatus.COMPLETED if coordinator else NodeStatus.RUNNING)
                    if coordinator:
                        run = store.get_run(self.sid + ':' + rid)
                        self.assertEqual(run.status, RunStatus.AWAITING_ASYNC)
                        self.assertTrue(bridge.closing_delivery_gate(result)[0])
                        self.assertFalse(bridge.state_machine.can_auto_merge_or_deploy(run)[0])

    def test_all_waits_project_human_confirmation_without_safety_downgrade(self):
        wait = self.invoke('tower_wait_or_confirm', dict(kind='async_watch', watch_id='job', summary='machine'))
        self.assertEqual(wait['wait_state'], 'awaiting_async')
        human = self.invoke('tower_wait_or_confirm', dict(kind='design_confirm', summary='human'))
        self.assertEqual(human['wait_state'], 'awaiting_human')
        self.assertFalse(self.invoke('tower_wait_or_confirm', dict(kind='async_watch', watch_id='job', summary='again'))['ok'])
        out = bridge.project_control_intents(bridge.finish_step_control_session(self.token, self.run_id), self.cfg)
        self.assertTrue(out['design_confirm_requested'])
        self.assertEqual(out['design_confirm_summary'], 'human')
        self.assertEqual(out['delegations'], [])

    def test_live_completed_turn_keeps_old_failures_after_review_and_cancellation(self):
        from tatai.core.orchestration import state_machine
        rid = self.sid + ':turn73827'
        with closing(self.store()) as store:
            store.create_run(RunRecord(rid, self.sid, meta=dict(turn_lifecycle_managed=True, turn_seq=73827)))
            store.add_nodes(rid, [TaskNode('old-attempt', status=NodeStatus.FAILED,
                role_id='coder', scope=['prior.py']), TaskNode('840-green', status=NodeStatus.COMPLETED,
                role_id='steward', scope=['final.py']), TaskNode('unstarted')])
        run = bridge.finalize_turn_run(self.sid, 'turn73827', outcome='completed')
        self.assertEqual(run.status, RunStatus.COMPLETED)
        for event in ('cancelled', 'skipped', 'error', 'failed', 'clean', 'resolved', 'dismissed'):
            bridge.sync_async_review_result(self.sid, dict(status=event, verdict='CLEAN', turn_seq=73827), run_id=rid)
            bridge.cancel_dispatch_nodes(rid, ['unstarted'], reason='superseded')
            with closing(self.store()) as store:
                run = store.get_run(rid)
                self.assertEqual((run.status, run.delivery_state),
                                 (RunStatus.COMPLETED, DeliveryState.VERIFIED_DELIVERABLE))
                self.assertEqual(run.meta['turn_outcome'], 'completed')
                self.assertEqual(store.get_node('old-attempt').status, NodeStatus.FAILED)
                self.assertEqual(state_machine.advance_run(store, rid).status, RunStatus.COMPLETED)
        bridge.settle_parent_chunk_node(rid, '840-green', status='completed', summary='already settled')
        with closing(self.store()) as store:
            self.assertEqual(store.get_run(rid).status, RunStatus.COMPLETED)

    def test_settled_noncompleted_turn_survives_review_and_run_scoped_cancel(self):
        for outcome, expected in [('failed', RunStatus.FAILED), ('stopped', RunStatus.CANCELED),
                                  ('awaiting_async', RunStatus.AWAITING_ASYNC), ('paused_checkpoint', RunStatus.PAUSED)]:
            rid = self.sid + ':settled-' + outcome
            with closing(self.store()) as store:
                store.create_run(RunRecord(rid, self.sid, meta=dict(turn_lifecycle_managed=True)))
                store.add_nodes(rid, [TaskNode(outcome + '-pending')])
            bridge.finalize_turn_run(self.sid, 'settled-' + outcome, outcome=outcome)
            bridge.cancel_dispatch_nodes(rid, [outcome + '-pending'], reason='unstarted')
            for event in ('cancelled', 'skipped', 'clean', 'resolved', 'dismissed', 'running'):
                bridge.sync_async_review_result(self.sid, dict(status=event, verdict='CLEAN'), run_id=rid)
                with closing(self.store()) as store:
                    run = store.get_run(rid)
                    self.assertEqual((run.status, run.delivery_state), (expected, DeliveryState.IN_PROGRESS))
                    self.assertEqual(run.meta['turn_outcome'], outcome)
            if outcome in ('awaiting_async', 'paused_checkpoint'):
                with closing(self.store()) as store:
                    self.assertEqual(store.get_node(outcome + '-pending').status, NodeStatus.CANCELED)
                    self.assertIn('node_canceled', [e.event_kind for e in store.list_events(rid)])

    def test_review_adapter_turn_sequence_and_latent_alert_safety(self):
        with closing(self.store()) as store:
            store.update_run(self.run_id, status=RunStatus.COMPLETED,
                delivery_state=DeliveryState.PREVIEW_PENDING_REVIEW,
                meta=dict(turn_seq=200, turn_settled=True, turn_outcome='completed',
                          review_tier='async_gated_merge', async_review_verdict='ALERT'))
        for event in ('cancelled', 'running', 'clean', 'resolved'):
            bridge.sync_async_review_result(self.sid, dict(status=event, verdict='CLEAN', turn_seq=100))
            with closing(self.store()) as store:
                self.assertNotIn('async_review_status', store.get_run(self.run_id).meta)
        bridge.sync_async_review_result(self.sid, dict(status='cancelled', turn_seq=200))
        with closing(self.store()) as store:
            run = store.get_run(self.run_id)
            self.assertEqual(run.meta['async_review_verdict'], 'ALERT')
            self.assertEqual(run.delivery_state, DeliveryState.PREVIEW_PENDING_REVIEW)
            self.assertNotIn('async_review_bypassed', run.meta)
        bridge.sync_async_review_result(self.sid, dict(status='alert', turn_seq=200, findings=[{'severity': 'P1'}]))
        bridge.sync_async_review_result(self.sid, dict(status='error', turn_seq=200))
        with closing(self.store()) as store:
            self.assertEqual(store.get_run(self.run_id).delivery_state, DeliveryState.BLOCKED_BY_REVIEW)
        bridge.sync_async_review_result(self.sid, dict(status='clean', verdict='CLEAN', turn_seq=200))
        with closing(self.store()) as store:
            self.assertEqual(store.get_run(self.run_id).delivery_state, DeliveryState.VERIFIED_DELIVERABLE)

    def test_final_authority_clears_pending_wait(self):
        for outcome in ('completed', 'failed', 'stopped'):
            rid = self.sid + ':' + outcome
            with closing(self.store()) as store:
                store.create_run(RunRecord(rid, self.sid, status=RunStatus.AWAITING_ASYNC,
                    meta={'pending_async_wait': {'kind': 'async_watch', 'deferred': False}}))
            run = bridge.finalize_turn_run(self.sid, outcome, outcome=outcome)
            self.assertNotIn('pending_async_wait', run.meta)

    def test_canceled_dependency_does_not_hide_machine_wait(self):
        manual = next(p for p in teams.default_seed_presets() if p['id'] == 'tiered-dev-company')['roles'][-1]
        cfg = dict(self.cfg, roles=[*self.cfg['roles'], manual])
        response = self.invoke('tower_dispatch_tasks', {'tasks': [
            self.task(id='manual') | dict(target_role='deepseek', task_kind='research', side_effect_class='read_only_idempotent'),
            self.task(id='child', depends_on=['manual']) | dict(task_kind='research', side_effect_class='read_only_idempotent')]})
        self.assertTrue(response['ok'], response)
        self.assertTrue(self.invoke('tower_wait_or_confirm', dict(kind='async_watch', watch_id='job', summary='wait'))['ok'])
        out = bridge.project_control_intents(bridge.finish_step_control_session(self.token, self.run_id), cfg)
        self.assertEqual(out['delegations'], [])
        self.assertEqual(out['async_handoff'], {'watch_id': 'job', 'summary': 'wait'})

    def test_finalize_preview_and_paused_authority_preserve_gate(self):
        for gate in (DeliveryState.PREVIEW_PENDING_REVIEW, DeliveryState.PAUSED_NEEDS_HUMAN,
                     DeliveryState.BLOCKED_BY_REVIEW):
            with closing(self.store()) as store:
                store.create_run(RunRecord(self.sid + ':current', self.sid, status=RunStatus.RUNNING,
                                           delivery_state=gate))
            run = bridge.finalize_turn_run(self.sid, None, outcome='completed')
            self.assertEqual(run.delivery_state, gate)
            if gate == DeliveryState.PREVIEW_PENDING_REVIEW:
                self.assertEqual(run.status, RunStatus.COMPLETED)
            run = bridge.finalize_turn_run(self.sid, '', outcome='failed')
            self.assertEqual(run.status, RunStatus.FAILED)
            if gate != DeliveryState.PREVIEW_PENDING_REVIEW:
                self.assertEqual(run.delivery_state, gate)
            with closing(self.store()) as store:
                store._db.execute('DELETE FROM orch_runs WHERE run_id=?', (run.run_id,))
                store._db.commit()

    def test_cow_prompt_rebind_preserves_main_repository_prohibition(self):
        text = 'work /parent/repo; forbidden /main/repo'
        rebound = team_orchestrator._cow_slice_prompt(text, '/parent/repo', '/isolated/repo', main_root='/main/repo')
        self.assertIn('work /isolated/repo', rebound)
        self.assertIn('forbidden /main/repo', rebound)
        self.assertIn('严禁读写共享父工作区：/parent/repo', rebound)
        unchanged = team_orchestrator._cow_slice_prompt(text, '/main/repo', '/isolated/repo', main_root='/main/repo')
        self.assertIn('forbidden /main/repo', unchanged)

    def test_managed_wave_waits_for_authoritative_turn_finalization(self):
        from tatai.core.orchestration.state_machine import advance_run
        run_id = self.sid + ':managed'
        with closing(self.store()) as store:
            store.create_run(RunRecord(run_id, self.sid, meta={'turn_lifecycle_managed': True}))
            store.add_nodes(run_id, [TaskNode('wave-done', status=NodeStatus.COMPLETED)])
            self.assertEqual(advance_run(store, run_id).status, RunStatus.RUNNING)
            store.add_nodes(run_id, [TaskNode('wave-failed', status=NodeStatus.FAILED),
                                     TaskNode('dependent', deps=['wave-failed']),
                                     TaskNode('residual', status=NodeStatus.RUNNING)])
            self.assertEqual(advance_run(store, run_id).status, RunStatus.RUNNING)
            self.assertEqual(store.get_node('dependent').status, NodeStatus.CANCELED)
        run = bridge.finalize_turn_run(self.sid, 'managed', outcome='completed')
        self.assertEqual(run.status, RunStatus.COMPLETED)
        self.assertEqual(run.delivery_state, DeliveryState.VERIFIED_DELIVERABLE)
        self.assertTrue(run.meta['turn_settled'])
        with closing(self.store()) as store:
            self.assertEqual(store.get_node('residual').status, NodeStatus.CANCELED)
        self.assertIsNone(bridge.finalize_turn_run(self.sid, 'missing', outcome='completed'))

    def test_turn_finalization_outcomes_and_gates(self):
        for outcome, expected in [('failed', RunStatus.FAILED), ('stopped', RunStatus.CANCELED),
                                  ('awaiting_async', RunStatus.AWAITING_ASYNC),
                                  ('paused_checkpoint', RunStatus.PAUSED)]:
            with closing(self.store()) as store:
                run_id = self.sid + ':' + outcome
                store.create_run(RunRecord(run_id, self.sid))
                store.add_nodes(run_id, [TaskNode('node-' + outcome, status=NodeStatus.RUNNING)])
            run = bridge.finalize_turn_run(self.sid, outcome, outcome=outcome, error='e' * 600)
            self.assertEqual(run.status, expected)
            self.assertEqual(len(run.meta['turn_error']), 500)
            with closing(self.store()) as store:
                expected_node = NodeStatus.FAILED if outcome == 'failed' else NodeStatus.CANCELED if outcome == 'stopped' else NodeStatus.RUNNING
                self.assertEqual(store.get_node('node-' + outcome).status, expected_node)
        for gate in (DeliveryState.BLOCKED_BY_REVIEW, DeliveryState.PREVIEW_PENDING_REVIEW,
                     DeliveryState.PAUSED_NEEDS_HUMAN):
            with closing(self.store()) as store:
                store.create_run(RunRecord(self.sid + ':' + gate.value, self.sid, delivery_state=gate))
            run = bridge.finalize_turn_run(self.sid, gate.value, outcome='completed')
            self.assertEqual(run.delivery_state, gate)

    def test_unmanaged_wave_retains_terminal_transitions(self):
        from tatai.core.orchestration.state_machine import advance_run
        with closing(self.store()) as store:
            store.add_nodes(self.run_id, [TaskNode('plain-completed', status=NodeStatus.COMPLETED)])
            self.assertEqual(advance_run(store, self.run_id).status, RunStatus.COMPLETED)
            store.add_nodes(self.run_id, [TaskNode('plain-failed', status=NodeStatus.FAILED)])
            self.assertEqual(advance_run(store, self.run_id).status, RunStatus.FAILED)

    def test_cancel_pending_dispatch_and_transitive_dependents_is_run_scoped(self):
        with closing(self.store()) as store:
            store.add_nodes(self.run_id, [TaskNode('blocked'), TaskNode('child', deps=['blocked']),
                TaskNode('grandchild', deps=['child']), TaskNode('running', deps=['blocked'], status=NodeStatus.RUNNING),
                TaskNode('done', status=NodeStatus.COMPLETED), TaskNode('independent')])
            store.create_run(RunRecord('other', 'other'))
            store.add_nodes('other', [TaskNode('foreign')])
        canceled = bridge.cancel_dispatch_nodes(self.run_id, ['blocked', 'foreign', 'running', 'done'], reason='soft_nudge')
        self.assertEqual(canceled, ['blocked', 'child', 'grandchild'])
        self.assertEqual(bridge.cancel_dispatch_nodes(self.run_id, ['blocked']), [])
        with closing(self.store()) as store:
            for nid in canceled:
                self.assertEqual(store.get_node(nid).status, NodeStatus.CANCELED)
            self.assertEqual(store.get_node('foreign').status, NodeStatus.PENDING)
            self.assertEqual(store.get_node('running').status, NodeStatus.RUNNING)
            self.assertEqual(store.get_node('done').status, NodeStatus.COMPLETED)
            self.assertEqual(store.get_node('independent').status, NodeStatus.PENDING)

    def test_mcp_soft_nudge_cancels_dispatch_and_next_coordinator_final_is_not_replayed(self):
        cfg = dict(self.cfg, auto_chain=False, orchestration_control_enabled=True)
        teams.enable_team_session(self.sid, cfg)
        tracker = team_orchestrator._ConvergenceTracker(3)
        for _ in range(2):
            tracker.observe_wave([(dict(id='ops', action_mode='ops'), '验证', {},
                                   {'clean_reply': '1 failed'})], 0)
        turn = teams.append_ledger_entry(self.sid, 'user', '给出当前结论')
        calls = []
        final = '当前卡在验证失败。请选择修复或跳过。'
        def worker(role, full_prompt, instruction):
            calls.append(role['id'])
            self.assertEqual(role['id'], 'lead')
            if len(calls) == 1:
                env = bridge.current_control_env()
                self.assertTrue(bridge.invoke_control(env['TOWER_TEAM_STEP_TOKEN'], 'tower_dispatch_tasks',
                    {'tasks': [dict(task_kind='ops', side_effect_class='read_only_idempotent',
                                    target_role='ops', brief='再次验证')]})['ok'])
                return '安排验证', 'coordinator'
            return final, 'coordinator'
        with patch.object(team_orchestrator, 'persist_observed', lambda *a, **k: None):
            status = team_orchestrator._run_dynamic_flow(self.board, self.sid, cfg,
                next(r for r in cfg['roles'] if r['id'] == 'lead'), '给出当前结论',
                turn_start_seq=turn, worker_executor=worker, resume_frame={'convergence_state': tracker.checkpoint_state()})
        self.assertEqual(status, 'completed')
        self.assertEqual(calls, ['lead', 'lead'])
        entries = teams.list_ledger_entries(self.sid)
        reply = next(e for e in reversed(entries) if e['entry_kind'] == 'role_reply')
        self.assertEqual(reply['text'], final)
        self.assertIs(reply['meta']['is_intermediate'], False)
        self.assertFalse(any(e['entry_kind'] == 'checkpoint' for e in entries))
        with closing(self.store()) as store:
            nodes = store._db.execute("SELECT status FROM orch_nodes WHERE role_id='ops'").fetchall()
            self.assertTrue(nodes)
            self.assertTrue(all(row[0] == NodeStatus.CANCELED.value for row in nodes))

    def test_dag_parallel_ops_failures_are_observed_as_one_wave(self):
        cfg = dict(self.cfg, auto_chain=False, orchestration_control_enabled=True)
        teams.enable_team_session(self.sid, cfg)
        turn = teams.append_ledger_entry(self.sid, 'user', '并行核查')
        calls, observations = [], []
        original = team_orchestrator._ConvergenceTracker.observe_wave
        def observe(tracker, steps, accepted):
            result = original(tracker, steps, accepted)
            if steps:
                observations.append((len(steps), tracker.workspace_unchanged_ops_failures))
            return result
        def worker(role, full_prompt, instruction):
            calls.append(role['id'])
            env = bridge.current_control_env()
            if role['id'] == 'lead':
                if calls.count('lead') == 1:
                    self.assertTrue(bridge.invoke_control(env['TOWER_TEAM_STEP_TOKEN'], 'tower_dispatch_tasks',
                        {'tasks': [dict(id=tid, task_kind='ops', side_effect_class='read_only_idempotent',
                                        target_role='ops', brief='定向验证') for tid in ('first', 'second')] +
                                  [dict(id='after', task_kind='research', side_effect_class='read_only_idempotent',
                                        target_role='researcher', brief='整理结论', depends_on=['first', 'second'])]})['ok'])
                return '已经停手，等待选择修复或跳过。', 'coordinator'
            self.assertTrue(bridge.invoke_control(env['TOWER_TEAM_STEP_TOKEN'], 'tower_submit_result',
                                                 dict(status='failed', summary='1 failed'))['ok'])
            return '1 failed', 'worker-' + env['TOWER_TEAM_NODE_ID']
        with patch.object(team_orchestrator, 'persist_observed', lambda *a, **k: None), \
                patch.object(team_orchestrator._ConvergenceTracker, 'observe_wave', observe):
            status = team_orchestrator._run_dynamic_flow(self.board, self.sid, cfg,
                next(r for r in cfg['roles'] if r['id'] == 'lead'), '并行核查',
                turn_start_seq=turn, worker_executor=worker, resume_frame={})
        self.assertEqual(status, 'completed')
        self.assertEqual(calls.count('ops'), 2)
        self.assertNotIn('researcher', calls)
        self.assertIn((2, 1), observations)
        self.assertFalse(any(count > 1 for _, count in observations))

    def test_external_ops_pause_has_real_context_and_keeps_pending_resume_node(self):
        cfg = dict(self.cfg, auto_chain=False, orchestration_control_enabled=True)
        teams.enable_team_session(self.sid, cfg)
        turn = teams.append_ledger_entry(self.sid, 'user', '核查远端迁移')
        calls, coordinator_calls = [], []
        sensitive = 'https://' + 'example.feishu.cn/wiki/' + 'SyntheticPrivateDocument123'
        def worker(role, full_prompt, instruction):
            calls.append(role['id'])
            env = bridge.current_control_env()
            if role['id'] == 'lead':
                coordinator_calls.append(instruction)
                self.assertTrue(bridge.invoke_control(env['TOWER_TEAM_STEP_TOKEN'], 'tower_dispatch_tasks',
                    {'tasks': [dict(task_kind='ops', side_effect_class='read_only_idempotent',
                                    target_role='ops', brief='【只查不改】确认新机增量包是否就绪。再核查权限')]})['ok'])
                return '当前等待新机增量包，需要决定继续核查还是跳过。 ' + sensitive, 'coordinator'
            self.assertTrue(bridge.invoke_control(env['TOWER_TEAM_STEP_TOKEN'], 'tower_submit_result',
                dict(status='blocked', summary='新机增量包尚未就绪 ' + sensitive))['ok'])
            return '新机增量包尚未就绪 ' + sensitive, 'external-worker'
        with patch.object(team_orchestrator, 'persist_observed', lambda *a, **k: None):
            status = team_orchestrator._run_dynamic_flow(self.board, self.sid, cfg,
                next(r for r in cfg['roles'] if r['id'] == 'lead'), '核查远端迁移',
                turn_start_seq=turn, worker_executor=worker, resume_frame={})
        self.assertEqual(status, 'paused_checkpoint')
        self.assertEqual(calls.count('ops'), 2)
        cp = teams.public_session_info(self.sid, data_dir=self.data)['checkpoint']
        self.assertEqual(cp['kind'], 'convergence_guard')
        self.assertIn('外部阻塞', cp['reason'])
        self.assertNotIn('ops', cp['reason'])
        self.assertNotIn('先改码再测', cp['reason'])
        self.assertIn('需要决定', cp['coordinator_summary'])
        self.assertEqual(cp['pending_action_summary'], '确认新机增量包是否就绪')
        self.assertEqual(len(cp['stall_trace']), 2)
        self.assertNotIn(sensitive, json.dumps(cp))
        self.assertTrue(any('无需修改本地代码' in prompt for prompt in coordinator_calls))
        with closing(self.store()) as store:
            rows = store._db.execute("SELECT status FROM orch_nodes WHERE role_id='ops'").fetchall()
            self.assertEqual(sum(row[0] == NodeStatus.PENDING.value for row in rows), 1)
            self.assertEqual(sum(row[0] == NodeStatus.CANCELED.value for row in rows), 1)

    def test_convergence_checkpoint_context_is_plain_bounded_and_redacted(self):
        sensitive = 'https://' + 'example.feishu.cn/wiki/' + 'SyntheticPrivateDocument123'
        cp = team_orchestrator._build_dynamic_guard_checkpoint(
            kind='convergence_guard', target_role=dict(id='ops', name='核查', mention='ops'),
            reason='外部核查无法继续：' + sensitive,
            pending_instruction='【执行纪律】\n【先只查不改】核查新机的增量包 ' + sensitive + '。然后确认切流',
            coordinator_role_id='lead', total_hops=3, budget_hops=2, hop_budget=8,
            coordinator_summary='<tower-delegate to="ops">内部派单</tower-delegate>当前等待核查。\n\n' + sensitive + '很长说明' * 150,
            stall_trace=[dict(round=2, role_id='ops', role_mention='ops', outcome='fail', summary='未获授权：' + sensitive)])
        self.assertLessEqual(len(cp['coordinator_summary']), 320)
        self.assertLessEqual(len(cp['pending_action_summary']), 140)
        self.assertIn('核查新机的增量包', cp['pending_action_summary'])
        self.assertNotIn('执行纪律', cp['pending_action_summary'])
        self.assertNotIn('内部派单', cp['coordinator_summary'])
        self.assertNotIn(sensitive, json.dumps(cp))
        self.assertTrue(cp['stall_trace'])
        with patch.object(teams, 'append_ledger_entry') as append, patch.object(teams, 'update_team_state'), \
                patch.object(team_orchestrator, 'persist_observed'):
            team_orchestrator._record_dynamic_pause_checkpoint(self.board, self.sid, cp, role_id='ops', ledger_text='旧说明')
        self.assertIn('想换方案、跳过或直接拍板', append.call_args.args[2])
        fallback = team_orchestrator._build_dynamic_guard_checkpoint(
            kind='convergence_guard', target_role=dict(id='ops', name='核查', mention='ops'),
            reason='等待远端授权', pending_instruction='确认远端权限', coordinator_role_id='lead',
            total_hops=2, budget_hops=1, hop_budget=8)
        self.assertEqual(fallback['coordinator_summary'], '等待远端授权')
        self.assertTrue(fallback['stall_trace'])

    def test_structured_dispatch_cannot_invoke_manual_only_role(self):
        manual = next(p for p in teams.default_seed_presets() if p['id'] == 'tiered-dev-company')['roles'][-1]
        cfg = dict(self.cfg, roles=[*self.cfg['roles'], manual])
        result = self.invoke('tower_dispatch_tasks', {'tasks': [self.task() | dict(target_role='deepseek')]})
        self.assertTrue(result['ok'], result)
        intents = bridge.finish_step_control_session(self.token, self.run_id)
        output = bridge.project_control_intents(intents, cfg)
        self.assertEqual(output['delegations'], [])
        self.assertEqual(output['dag_nodes'], [])
        self.assertEqual(output['delegation_diagnostics'], [
            {'reason': '角色 @deepseek 仅限用户手动 @ 触发，禁止自动派单'}])
        with closing(self.store()) as store:
            self.assertTrue(all(n.status == NodeStatus.CANCELED for n in store.list_nodes(self.run_id)))

    def test_extended_dispatch_projection_and_probe_defaults(self):
        self.assertTrue(self.invoke('tower_dispatch_tasks', {'tasks': [self.task(
            effort='high', effort_reason='complex', level='L3-1', fallback_cli=True,
            confirm_design=False, escalation_reason='decision', session_mode='fresh')]})['ok'])
        intents = bridge.finish_step_control_session(self.token, self.run_id)
        item = bridge.project_control_intents(intents, self.cfg)['delegations'][0]
        self.assertEqual(len(item), 8)
        self.assertEqual(item[2:5], (True, 'high', True))
        self.assertEqual(item[7], dict(action_mode='code', session_mode='fresh', level='3-1', effort_reason='complex',
                                     confirm_design=False, escalation_reason='decision'))
        env = bridge.begin_step_control_session(self.sid, 'lead', is_coordinator=True)
        token = env['TOWER_TEAM_STEP_TOKEN']
        self.assertFalse(self.invoke('tower_wait_or_confirm', dict(kind='probe', summary='wait'), token)['ok'])
        for fields, expected in [({}, dict(expect='exit0', interval=30, timeout=180, cmd_timeout=20,
                                           label='wait', baseline='')),
                                (dict(expect='change', interval=5, timeout=10, cmd_timeout=5,
                                      label='ready', baseline='old'),
                                 dict(expect='change', interval=5, timeout=10, cmd_timeout=5,
                                      label='ready', baseline='old'))]:
            self.assertTrue(self.invoke('tower_wait_or_confirm', dict(kind='probe', summary='wait',
                probe_command='test -f ready', **fields), token)['ok'])
            intents = bridge.finish_step_control_session(token, env['TOWER_TEAM_RUN_ID'])
            projected = bridge.project_control_intents(intents, self.cfg)
            self.assertEqual(projected['probe_directive'], dict(command='test -f ready', **expected))
            env = bridge.begin_step_control_session(self.sid, 'lead', is_coordinator=True)
            token = env['TOWER_TEAM_STEP_TOKEN']

    def test_structured_step_strips_notes_and_keeps_probe(self):
        cfg = dict(self.cfg, orchestration_control_enabled=True)
        def worker(role, full_prompt, instruction):
            env = bridge.current_control_env()
            self.assertTrue(bridge.invoke_control(env['TOWER_TEAM_STEP_TOKEN'], 'tower_wait_or_confirm',
                dict(kind='probe', summary='ready', probe_command='test -f ready'))['ok'])
            return '正在等待\n<tower-runbook-note>private note</tower-runbook-note>', self.sid
        with patch.object(team_orchestrator, 'persist_observed', lambda *a, **k: None):
            result = team_orchestrator._execute_role_attempt(self.board, self.sid, cfg,
                next(r for r in self.cfg['roles'] if r['id'] == 'lead'), 'wait',
                worker_executor=worker, dynamic_controller=True, allow_delegation=True,
                stop_event=threading.Event(), root_req_id='probe-test')
        self.assertNotIn('private note', result['clean_reply'])
        self.assertNotIn('tower-runbook-note', result['raw_reply'])
        self.assertEqual(result['probe_directive']['command'], 'test -f ready')
        self.assertEqual(result['reply_meta']['probe_wait']['label'], 'ready')

    def test_dag_review_pipeline_and_live_downstream_checkpoint(self):
        cfg = dict(self.cfg, auto_chain=False, sync_auto_review=True, orchestration_control_enabled=True)
        teams.enable_team_session(self.sid, cfg)
        lead_calls, checkpoints, review_calls = [], [], []
        original_execute = team_orchestrator._execute_role_step
        original_prepare = team_orchestrator._prepare_review_step_context
        def prepare(*args, **kwargs):
            context = original_prepare(*args, **kwargs)
            if args[4].get('action_mode') == 'review':
                context['diff_context'] = 'precise review diff'
            return context
        def execute(*args, **kwargs):
            if args[3].get('action_mode') == 'review':
                review_calls.append(kwargs)
            result = original_execute(*args, **kwargs)
            if args[3]['id'] != 'lead':
                result['reply_meta']['turn_metrics'] = {'input_tokens': 7}
            return result
        def worker(role, full_prompt, instruction):
            if role['id'] == 'lead':
                lead_calls.append(True)
                if len(lead_calls) == 1:
                    env = bridge.current_control_env()
                    self.assertTrue(bridge.invoke_control(env['TOWER_TEAM_STEP_TOKEN'], 'tower_dispatch_tasks',
                        {'tasks': [self.task(id='code', scope_paths=['a']),
                            dict(task_kind='review', side_effect_class='read_only_idempotent',
                                 brief='review', target_role='reviewer', id='review', depends_on=['code'])]})['ok'])
                return 'done', self.sid
            state = teams.get_team_session(self.sid)['state']
            checkpoints.append((role['id'], state['inflight_checkpoint']))
            if role['id'] == 'reviewer':
                env = bridge.current_control_env()
                self.assertTrue(bridge.invoke_control(env['TOWER_TEAM_STEP_TOKEN'], 'tower_submit_result',
                    dict(status='ok', summary='clean', verdict='PASS'))['ok'])
            return 'done', 'worker-' + role['id']
        with patch.object(team_orchestrator, 'persist_observed', lambda *a, **k: None), \
             patch.object(team_orchestrator, '_execute_role_step', execute), \
             patch.object(team_orchestrator, '_prepare_review_step_context', prepare):
            team_orchestrator.start_team_turn(self.board, self.sid, prompt='implement then review', worker_executor=worker)
            deadline = time.monotonic() + 8
            while team_orchestrator.is_team_run_active(self.sid) and time.monotonic() < deadline:
                time.sleep(0.02)
        self.assertFalse(team_orchestrator.is_team_run_active(self.sid))
        code_cp = next(cp for rid, cp in checkpoints if rid == 'coder')
        self.assertEqual(code_cp['dynamic_resume_role_id'], 'coder')
        self.assertEqual([d['role_id'] for d in code_cp['dynamic_remaining_delegations']], ['reviewer'])
        self.assertEqual(code_cp['dynamic_remaining_delegations'][0]['routing_meta']['action_mode'], 'review')
        self.assertTrue(code_cp['dynamic_remaining_delegations'][0]['routing_meta']['depends_on'])
        review_cp = next(cp for rid, cp in checkpoints if rid == 'reviewer')
        self.assertEqual(review_cp['dynamic_remaining_delegations'], [])
        self.assertGreaterEqual(review_cp['stage_uncached_tokens'], 7)
        self.assertIn('dynamic_convergence_state', review_cp)
        self.assertTrue(review_calls[0]['expect_verdict'])
        self.assertEqual(review_calls[0]['review_diff_context'], 'precise review diff')
        handoffs = [e for e in teams.list_ledger_entries(self.sid) if e['entry_kind'] == 'handoff']
        self.assertGreaterEqual(len(handoffs), 2)
        self.assertTrue(teams.get_team_session(self.sid)['state'].get('recent_review_history'))

    def test_dag_revise_auto_reworks_then_incrementally_reviews_without_coordinator(self):
        self.init_git()
        cfg = dict(self.cfg, entry_role='researcher', auto_chain=True, sync_auto_review=True,
                   orchestration_control_enabled=True)
        teams.enable_team_session(self.sid, cfg)
        events, review_contexts = [], []
        lead_count, review_count = 0, 0
        execute = team_orchestrator._execute_role_step
        def spy(*args, **kwargs):
            if args[3].get('action_mode') == 'review':
                review_contexts.append(kwargs)
            return execute(*args, **kwargs)
        def worker(role, full_prompt, instruction):
            nonlocal lead_count, review_count
            mode = role.get('action_mode') or role['id']
            events.append((role['id'], mode))
            env = bridge.current_control_env()
            if role['id'] == 'lead':
                lead_count += 1
                if lead_count == 1:
                    tasks = [self.task(id='code', scope_paths=['tatai/service.py']),
                        dict(id='review', task_kind='review', side_effect_class='read_only_idempotent',
                             brief='review', target_role='reviewer', depends_on=['code'],
                             scope_paths=['tatai/service.py'])]
                    self.assertTrue(bridge.invoke_control(env['TOWER_TEAM_STEP_TOKEN'], 'tower_dispatch_tasks',
                                                        {'tasks': tasks})['ok'])
                return '完成', self.sid
            if mode == 'review':
                review_count += 1
                verdict = 'REVISE' if review_count == 1 else 'PASS'
                summary = '修复 service 边界检查' if verdict == 'REVISE' else '增量审查通过'
                self.assertTrue(bridge.invoke_control(env['TOWER_TEAM_STEP_TOKEN'], 'tower_submit_result',
                    dict(status='ok', summary=summary, verdict=verdict))['ok'])
                return summary, 'worker-review'
            target = self.workspace / 'tatai/service.py'
            target.parent.mkdir(exist_ok=True)
            target.write_text('fixed = ' + str(review_count > 0) + '\n')
            self.assertTrue(bridge.invoke_control(env['TOWER_TEAM_STEP_TOKEN'], 'tower_submit_result',
                dict(status='ok', summary='完成定向修改', verification={
                    'command': 'unit', 'exit_code': 0, 'passed_count': 1}))['ok'])
            return '完成定向修改', 'worker-code'
        with patch.object(team_orchestrator, 'persist_observed', lambda *a, **k: None), \
             patch.object(team_orchestrator, '_execute_role_step', side_effect=spy):
            team_orchestrator.start_team_turn(self.board, self.sid, prompt='@lead 实现并独立代码审查', worker_executor=worker)
            deadline = time.monotonic() + 15
            while team_orchestrator.is_team_run_active(self.sid) and time.monotonic() < deadline:
                time.sleep(0.02)
        self.assertFalse(team_orchestrator.is_team_run_active(self.sid))
        self.assertEqual([rid for rid, _ in events], ['lead', 'coder', 'reviewer', 'coder', 'reviewer', 'lead'],
                         teams.get_team_session(self.sid)['state'])
        self.assertEqual(review_count, 2)
        self.assertEqual(review_contexts[1]['review_round'], 2)
        self.assertTrue(review_contexts[1]['review_warm_reuse'])
        self.assertIn('修复 service 边界检查', review_contexts[1]['prior_review_findings'])
        handoffs = [e['meta'] for e in teams.list_ledger_entries(self.sid) if e['entry_kind'] == 'handoff']
        self.assertTrue(any(m.get('auto_chained_from') == 'review_revise' for m in handoffs))
        self.assertTrue(any(m.get('auto_chained_from') == 'code_wave' for m in handoffs))

    def test_dynamic_all_green_summary_downgrades_but_any_revise_keeps_high(self):
        self.init_git()
        for bad_status in (None, 'blocked', 'REVISE'):
            with self.subTest(bad_status=bad_status):
                sid = self.sid + '-' + str(bad_status)
                cfg = dict(self.cfg, auto_chain=False, sync_auto_review=True, orchestration_control_enabled=True)
                cfg['roles'] = [dict(r, host='codex', model='gpt-6.1-sol', effort='high') if r['id'] == 'lead' else dict(r)
                                for r in self.cfg['roles']]
                teams.enable_team_session(sid, cfg)
                self.board.sessions[sid] = dict(self.board.sessions[self.sid], session_id=sid)
                efforts = []
                def worker(role, full_prompt, instruction):
                    env = bridge.current_control_env()
                    if role['id'] == 'lead':
                        efforts.append(role['effort'])
                        if len(efforts) == 1:
                            self.assertTrue(bridge.invoke_control(env['TOWER_TEAM_STEP_TOKEN'], 'tower_dispatch_tasks',
                                {'tasks': [self.task(id='code', scope_paths=['tatai/service.py']),
                                    dict(id='review', task_kind='review', side_effect_class='read_only_idempotent',
                                         target_role='reviewer', brief='独立审查', depends_on=['code'])]})['ok'])
                        return '已完成', sid
                    if role['id'] == 'coder':
                        target = self.workspace / 'tatai/service.py'
                        target.parent.mkdir(exist_ok=True)
                        target.write_text('value = ' + str(bad_status) + '\n')
                        arguments = dict(status='blocked' if bad_status == 'blocked' else 'ok', summary='写码完成')
                    else:
                        arguments = dict(status='ok', summary='独立审查完成',
                                         verdict='REVISE' if bad_status == 'REVISE' else 'PASS')
                    self.assertTrue(bridge.invoke_control(env['TOWER_TEAM_STEP_TOKEN'], 'tower_submit_result', arguments)['ok'])
                    return arguments['summary'], 'worker-' + role['id']
                with patch.object(team_orchestrator, 'persist_observed', lambda *a, **k: None):
                    team_orchestrator.start_team_turn(self.board, sid, prompt='完成局部实现并独立审查', worker_executor=worker)
                    deadline = time.monotonic() + 8
                    while team_orchestrator.is_team_run_active(sid) and time.monotonic() < deadline:
                        time.sleep(0.02)
                self.assertFalse(team_orchestrator.is_team_run_active(sid))
                self.assertEqual(efforts, ['high', 'medium' if bad_status is None else 'high'],
                                 teams.get_team_session(sid)['state'])

    def test_hot_gemini_all_green_closing_keeps_effort_while_codex_can_lower(self):
        for model, expected in (('aiden_gw/gemini-4-neon', 'xhigh'), ('gpt-6.1-sol', 'medium')):
            with self.subTest(model=model):
                sid = self.sid + model.replace('/', '-')
                cfg = dict(self.cfg, auto_chain=False, orchestration_control_enabled=True)
                cfg['roles'] = [dict(r, host='codex', model=model, effort='xhigh') if r['id'] == 'lead' else dict(r)
                                for r in self.cfg['roles']]
                teams.enable_team_session(sid, cfg, virtual_root=True)
                self.board.sessions[sid] = dict(self.board.sessions[self.sid], session_id=sid)
                efforts = []
                def worker(role, *_):
                    env = bridge.current_control_env()
                    if role['id'] == 'lead':
                        efforts.append(role['effort'])
                        if len(efforts) == 1:
                            self.assertTrue(bridge.invoke_control(env['TOWER_TEAM_STEP_TOKEN'], 'tower_dispatch_tasks',
                                {'tasks': [dict(task_kind='research', side_effect_class='read_only_idempotent',
                                    target_role='researcher', brief='只读查询')]})['ok'])
                        return '已完成', 'hot-lead'
                    self.assertTrue(bridge.invoke_control(env['TOWER_TEAM_STEP_TOKEN'], 'tower_submit_result',
                        dict(status='ok', summary='核查完成'))['ok'])
                    return '核查完成', 'research-worker'
                lead = next(r for r in cfg['roles'] if r['id'] == 'lead')
                turn = teams.append_ledger_entry(sid, 'user', '只读核查当前状态')
                teams.update_team_state(sid, turn_read_only=True)
                with patch.object(team_orchestrator, 'persist_observed', lambda *a, **k: None):
                    status = team_orchestrator._run_dynamic_flow(self.board, sid, cfg, lead, '只读核查当前状态',
                        turn_start_seq=turn, worker_executor=worker, resume_frame={})
                self.assertEqual(status, 'completed')
                self.assertEqual(efforts, ['xhigh', expected])

    def test_warm_role_effort_roundtrip_memory_restart_upgrade_and_fresh(self):
        for rid, action, model, previous, target in (
            ('2-2', 'review', 'aiden_gw/gemini-4-neon', 'high', 'medium'),
            ('1-2', 'ops', 'aiden_gw/gpt-6.1-sol', 'medium', 'low'),
            ('2-1', 'code', 'aiden_gw/gpt-6.1-sol', 'high', 'medium'),
            ('coder', 'code', 'gpt-6.1-terra', 'high', 'medium'),
        ):
            with self.subTest(role=rid, model=model):
                sid = self.sid + '-warm-' + rid
                template = next(r for r in self.cfg['roles'] if r['id'] == 'coder')
                configured = dict(template, id=rid, mention=rid, host='codex', model=model,
                    effort=previous, action_mode=action, session_policy='persistent')
                cfg = dict(self.cfg, roles=[configured, *[r for r in self.cfg['roles'] if r['id'] != 'coder']])
                teams.enable_team_session(sid, cfg, virtual_root=True)
                self.board.sessions[sid] = dict(self.board.sessions[self.sid], session_id=sid)
                wsid = sid + '-worker'
                observed = []
                def worker(role, *_):
                    observed.append(role['effort'])
                    return '已完成', wsid
                def execute(role, **kw):
                    return team_orchestrator._execute_role_attempt(self.board, sid, cfg, role, '本步',
                        worker_executor=worker, worker_binding_role_id=rid, session_mode=kw.pop('session_mode', 'continue'),
                        stop_event=threading.Event(), **kw)
                with patch.object(team_orchestrator, 'persist_observed', lambda *a, **k: None):
                    execute(configured)
                    self.assertEqual(self.board.sessions[wsid]['last_effective_effort'], previous)
                    step = dict(configured, effort=target, ops_effort_optimized=target)
                    result = execute(step, codex_options=(model, target))
                    expected = target if model == 'gpt-6.1-terra' else previous
                    self.assertEqual(result['reply_meta']['effective_effort'], expected)
                    self.assertEqual(observed[-1], expected)
                    if expected != target:
                        self.assertEqual(result['reply_meta']['warm_cache_effort_preserved_from'], target)
                        self.assertNotIn('ops_effort_optimized', result['reply_meta'])
                    self.board.sessions[wsid].pop('last_effective_effort')
                    result = execute(step, codex_options=(model, target))
                    self.assertEqual(result['reply_meta']['effective_effort'], expected)
                    # Explicit quality upgrade stays reachable even on proxy channels.
                    result = execute(dict(configured, effort='xhigh'), codex_options=(model, 'xhigh'))
                    self.assertEqual(result['reply_meta']['effective_effort'], 'xhigh')
                    self.assertNotIn('warm_cache_effort_preserved_from', result['reply_meta'])
                    result = execute(step, codex_options=(model, target), session_mode='fresh')
                    self.assertEqual(result['reply_meta']['effective_effort'], target)
                    self.assertTrue(result['reply_meta'].get('session_rotated'))
                saved = next(r for r in teams.get_team_session(sid)['config']['roles'] if r['id'] == rid)
                self.assertEqual(saved['effort'], previous)

    def test_regular_deploy_report_no_user_entry_roundtrip_closes_boundary_once(self):
        cfg = dict(self.cfg, auto_chain=False)
        cfg['roles'] = [dict(r, host='codex', model='aiden_gw/gpt-6.1-sol', effort='high')
                        if r['id'] == 'lead' else dict(r) for r in cfg['roles']]
        teams.enable_team_session(self.sid, cfg, virtual_root=True)
        warm, fresh = 'regular-report-warm', 'regular-report-fresh'
        model = 'aiden_gw/gpt-6.1-sol'
        teams.bind_worker_session(self.sid, 'lead', warm, 'codex', warm, app_model=model)
        self.board.sessions[warm] = dict(session_id=warm, provider='codex', cwd=str(self.workspace),
            context_tokens=250_000, context_window=1_000_000, last_effective_effort='high')
        old = teams.append_ledger_entry(self.sid, 'user', '完成本批次部署')
        teams.advance_worker_cursor(self.sid, 'lead', old)
        teams.update_team_state(self.sid, last_user_prompt='完成本批次部署')
        replies = []
        execute = team_orchestrator._execute_role_attempt
        def observe(*args, **kwargs):
            result = execute(*args, **kwargs)
            replies.append(result)
            return result
        returned_sid = [warm]
        def worker(*_):
            return '交付完成', returned_sid[0]
        def run(prompt, **kwargs):
            team_orchestrator.start_team_turn(self.board, self.sid, prompt=prompt,
                worker_executor=worker, **kwargs)
            deadline = time.monotonic() + 8
            while team_orchestrator.is_team_run_active(self.sid) and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertFalse(team_orchestrator.is_team_run_active(self.sid))
            self.assertEqual(teams.get_team_session(self.sid)['state'].get('last_error'), None)
        with patch.object(team_orchestrator, 'persist_observed'), \
             patch.object(team_orchestrator, '_execute_role_attempt', side_effect=observe), \
             patch.object(worktree_handlers, 'finish_post_deploy_report'), \
             patch.object(worktree_handlers, 'prepare_post_deploy_report_wait', return_value=False):
            run('发布完成，仅汇报', record_user_entry=False, request_id='regular-report-callback',
                user_meta={'internal_worktree_task': 'post_deploy_report'})
            entries = teams.list_ledger_entries(self.sid)
            self.assertEqual([e['entry_kind'] for e in entries], ['user', 'role_reply'])
            report = entries[-1]
            self.assertEqual(report['meta']['deploy_report_request_id'], 'regular-report-callback')
            self.assertTrue(report['meta']['post_deploy_report'])
            self.assertFalse(report['meta'].get('session_rotated'))
            self.assertEqual(teams.get_team_session(self.sid)['state']['last_settled_deploy_seq'], report['seq'])
            self.assertEqual(replies[-1]['worker_sid'], warm)
            returned_sid[0] = fresh
            run('@lead 开始下一批任务')
            self.assertEqual(replies[-1]['reply_meta'].get('rotation_reason'),
                'coordinator_settled_boundary_working_set')
            self.board.sessions[fresh].update(context_tokens=210_000, context_window=1_000_000)
            run('@lead 继续新批次任务')
            self.assertFalse(replies[-1]['reply_meta'].get('session_rotated'))

    def test_auto_merge_review_authorization_reuses_worktree_permissions(self):
        resolve = team_orchestrator._session_plans_auto_merge_or_deploy
        for state in ({'turn_read_only': True}, {'active_internal_worktree_task': 'post_deploy_report'}):
            with patch.object(worktree_handlers, 'bound_worktree') as lookup:
                self.assertFalse(resolve(self.board, self.sid, state, {'auto_merge_or_deploy_planned': True}))
                lookup.assert_not_called()
        for record, permissions, expected in (
            (None, (True, True), False),
            ({'managed_by_tower': False}, (True, True), False),
            ({'managed_by_tower': True}, (False, False), False),
            ({'managed_by_tower': True}, (True, False), True),
            ({'managed_by_tower': True}, (False, True), True),
        ):
            with self.subTest(record=record, permissions=permissions), \
                 patch.object(worktree_handlers, 'bound_worktree', return_value=record), \
                 patch.object(worktree_handlers, '_worktree_prompt_permissions', return_value=permissions) as perm:
                self.assertEqual(resolve(self.board, self.sid, {}, self.cfg), expected)
                if record and record['managed_by_tower']:
                    perm.assert_called_once_with(self.board, record, None, True, True)
                else:
                    perm.assert_not_called()
        with patch.object(worktree_handlers, 'bound_worktree', side_effect=RuntimeError('unavailable')):
            self.assertFalse(resolve(self.board, self.sid, {}, self.cfg))
            self.assertTrue(resolve(self.board, self.sid, {}, {'auto_merge_or_deploy_planned': True}))

    def test_auto_merge_small_production_write_defers_review_until_delivery(self):
        self.init_git()
        cfg = dict(self.cfg, entry_role='researcher', auto_chain=True,
                   orchestration_control_enabled=True, auto_merge_or_deploy_planned=True)
        teams.enable_team_session(self.sid, cfg)
        events = []
        def worker(role, *_):
            events.append(role['id'])
            env = bridge.current_control_env()
            if role['id'] == 'lead':
                if events == ['lead']:
                    self.assertTrue(bridge.invoke_control(env['TOWER_TEAM_STEP_TOKEN'], 'tower_dispatch_tasks',
                        {'tasks': [self.task(scope_paths=['tatai/service.py'])]})['ok'])
                return '完成', self.sid
            if role.get('action_mode') == 'review':
                self.assertTrue(bridge.invoke_control(env['TOWER_TEAM_STEP_TOKEN'], 'tower_submit_result',
                    dict(status='ok', summary='独立审查通过', verdict='PASS'))['ok'])
                return '独立审查通过', 'worker-review'
            target = self.workspace / 'tatai/service.py'
            target.parent.mkdir(exist_ok=True)
            target.write_text('fixed = True\n')
            self.assertTrue(bridge.invoke_control(env['TOWER_TEAM_STEP_TOKEN'], 'tower_submit_result',
                dict(status='ok', summary='改动完成', verification={
                    'command': 'unit', 'exit_code': 0, 'passed_count': 1}))['ok'])
            return '改动完成', 'worker-code'
        lead = next(r for r in cfg['roles'] if r['id'] == 'lead')
        turn = teams.append_ledger_entry(self.sid, 'user', '实现小功能')
        with patch.object(team_orchestrator, 'persist_observed', lambda *a, **k: None):
            status = team_orchestrator._run_dynamic_flow(self.board, self.sid, cfg, lead, '实现小功能',
                turn_start_seq=turn, worker_executor=worker, resume_frame={})
        self.assertEqual(status, 'completed')
        self.assertEqual(events, ['lead', 'coder', 'lead'])
        self.assertFalse(any((e.get('meta') or {}).get('auto_chained_from') == 'code_wave'
                            for e in teams.list_ledger_entries(self.sid)))

    def test_dag_cross_role_coders_share_parallel_batch_in_handoffs_and_replies(self):
        cfg = teams.validate_team_config(teams.tiered_dev_preset())
        cfg.update(auto_chain=False, orchestration_control_enabled=True)
        cfg['final_gate']['enabled'] = False
        teams.enable_team_session(self.sid, cfg, virtual_root=True)
        calls = []
        def worker(role, *_):
            env = bridge.current_control_env()
            if role['id'] == '3-1':
                calls.append('coord')
                if len(calls) == 1:
                    tasks = [dict(id='a', task_kind='code', side_effect_class='local_isolated_write',
                                  target_role='2-1', brief='分片 A', scope_paths=['tatai/a.py']),
                             dict(id='b', task_kind='code', side_effect_class='local_isolated_write',
                                  target_role='1-2', brief='分片 B', scope_paths=['tatai/b.py']),
                             dict(id='after', task_kind='research', side_effect_class='read_only_idempotent',
                                  target_role='1-2', brief='只读核查', depends_on=['a'])]
                    self.assertTrue(bridge.invoke_control(env['TOWER_TEAM_STEP_TOKEN'], 'tower_dispatch_tasks',
                                                         {'tasks': tasks})['ok'])
                return '完成', 'coord-cross-role'
            self.assertTrue(bridge.invoke_control(env['TOWER_TEAM_STEP_TOKEN'], 'tower_submit_result',
                dict(status='ok', summary='分片完成'))['ok'])
            return '分片完成', 'worker-' + role['id']
        lead = next(r for r in cfg['roles'] if r['id'] == '3-1')
        turn = teams.append_ledger_entry(self.sid, 'user', '执行依赖链')
        with patch.object(team_orchestrator, 'persist_observed', lambda *a, **k: None):
            status = team_orchestrator._run_dynamic_flow(self.board, self.sid, cfg, lead, '执行依赖链',
                turn_start_seq=turn, worker_executor=worker, resume_frame={})
        self.assertEqual(status, 'completed')
        entries = teams.list_ledger_entries(self.sid)
        coding = [e for e in entries if e['entry_kind'] == 'role_reply'
                  and (e.get('meta') or {}).get('action_mode') == 'code']
        self.assertEqual({e['role_id'] for e in coding}, {'2-1', '1-2'})
        batches = {e['meta'].get('parallel_batch_id') for e in coding}
        self.assertEqual(len(batches), 1)
        batch = next(iter(batches))
        self.assertTrue(batch.startswith('dag:'))
        self.assertTrue(all(e['meta']['parallel_size'] == 2 for e in coding))
        handoffs = [e for e in entries if e['entry_kind'] == 'handoff'
                    and (e.get('meta') or {}).get('parallel_batch_id') == batch]
        self.assertEqual(len(handoffs), 2)
        self.assertTrue(all(e['meta']['parallel_size'] == 2 for e in handoffs))
        research = [e for e in entries if e['entry_kind'] == 'role_reply'
                    and (e.get('meta') or {}).get('action_mode') == 'research']
        self.assertEqual(len(research), 1)
        self.assertNotIn('parallel_batch_id', research[0]['meta'])

    def test_dynamic_research_or_ops_preflight_cannot_downgrade_writable_or_proposal_turn(self):
        for action, read_only, prompt, expected in (
            ('research', False, '先摸底再实现需求', 'high'),
            ('ops', False, '先诊断再修复', 'high'),
            ('research', False, '制定跨模块重构方案', 'high'),
            ('research', True, '制定跨模块重构方案', 'high'),
            ('research', True, '只读核查当前状态', 'medium'),
        ):
            with self.subTest(action=action, read_only=read_only, prompt=prompt):
                sid = self.sid + '-' + action + '-' + str(read_only) + '-' + expected
                cfg = dict(self.cfg, auto_chain=False, orchestration_control_enabled=True)
                cfg['roles'] = [dict(r, host='codex', model='gpt-6.1-sol', effort='high') if r['id'] == 'lead' else dict(r)
                                for r in self.cfg['roles']]
                teams.enable_team_session(sid, cfg)
                self.board.sessions[sid] = dict(self.board.sessions[self.sid], session_id=sid)
                efforts = []
                def worker(role, full_prompt, instruction):
                    env = bridge.current_control_env()
                    if role['id'] == 'lead':
                        efforts.append(role['effort'])
                        if len(efforts) == 1:
                            self.assertTrue(bridge.invoke_control(env['TOWER_TEAM_STEP_TOKEN'], 'tower_dispatch_tasks',
                                {'tasks': [dict(task_kind=action, side_effect_class='read_only_idempotent',
                                                target_role='researcher' if action == 'research' else 'ops',
                                                brief='只读摸底')]})['ok'])
                        return '已完成', sid
                    self.assertTrue(bridge.invoke_control(env['TOWER_TEAM_STEP_TOKEN'], 'tower_submit_result',
                                                         dict(status='ok', summary='摸底完成'))['ok'])
                    return '摸底完成', 'preflight-worker'
                with patch.object(team_orchestrator, 'persist_observed', lambda *a, **k: None):
                    team_orchestrator.start_team_turn(self.board, sid, prompt=prompt, turn_read_only=read_only,
                                                       worker_executor=worker)
                    deadline = time.monotonic() + 8
                    while team_orchestrator.is_team_run_active(sid) and time.monotonic() < deadline:
                        time.sleep(0.02)
                self.assertFalse(team_orchestrator.is_team_run_active(sid))
                self.assertEqual(efforts, ['high', expected], teams.get_team_session(sid)['state'])

    def test_dag_ops_stop_uses_workspace_failures_across_new_slices_and_roles(self):
        self.init_git()
        cfg = dict(self.cfg, auto_chain=False, orchestration_control_enabled=True)
        teams.enable_team_session(self.sid, cfg)
        tracker = team_orchestrator._ConvergenceTracker(3)
        for rid, label in [('qa', 'old-a'), ('ops', 'old-b')]:
            tracker.observe_wave([(dict(id=rid, action_mode='ops', permission_mode='standard'), '检查',
                                   {'slice': label}, {'clean_reply': '环境阻塞',
                                    'reply_meta': {'step_status': 'blocked'}, 'changed_files': []})], 0)
        lead = next(r for r in cfg['roles'] if r['id'] == 'lead')
        turn = teams.append_ledger_entry(self.sid, 'user', '继续验证')
        calls = []
        def worker(role, full_prompt, instruction):
            calls.append(role['id'])
            if role['id'] == 'lead' and len(calls) == 1:
                env = bridge.current_control_env()
                self.assertTrue(bridge.invoke_control(env['TOWER_TEAM_STEP_TOKEN'], 'tower_dispatch_tasks',
                    {'tasks': [dict(id='research', task_kind='research', side_effect_class='read_only_idempotent',
                                    target_role='researcher', brief='摸底'),
                               dict(id='renamed-ops', task_kind='ops', side_effect_class='read_only_idempotent',
                                    target_role='operator', brief='重新回归', depends_on=['research'])]})['ok'])
            return '完成', 'worker-' + role['id']
        with patch.object(team_orchestrator, 'persist_observed', lambda *a, **k: None):
            status = team_orchestrator._run_dynamic_flow(self.board, self.sid, cfg, lead, '继续验证',
                turn_start_seq=turn, worker_executor=worker, resume_frame={
                    'convergence_state': tracker.checkpoint_state()})
        self.assertEqual(status, 'completed')
        self.assertEqual(calls, ['lead', 'researcher', 'lead'])
        self.assertTrue(any((e.get('meta') or {}).get('redundant_ops_retry_blocked')
                            for e in teams.list_ledger_entries(self.sid)))
        with closing(self.store()) as store:
            rows = store._db.execute("SELECT status FROM orch_nodes WHERE role_id='operator'").fetchall()
            self.assertTrue(rows)
            self.assertTrue(all(row[0] == NodeStatus.CANCELED.value for row in rows), [tuple(row) for row in rows])

    def test_workspace_ops_stop_reset_by_real_change_after_checkpoint(self):
        self.init_git()
        cfg = dict(self.cfg, auto_chain=False, orchestration_control_enabled=True)
        teams.enable_team_session(self.sid, cfg)
        tracker = team_orchestrator._ConvergenceTracker(3)
        tracker.workspace_unchanged_ops_failures = 2
        tracker.workspace_ops_baseline = team_orchestrator._goal_tree_fingerprint(
            str(self.workspace), self.git('rev-parse', 'HEAD').decode().strip())
        checkpoint = json.loads(json.dumps(tracker.checkpoint_state()))
        (self.workspace / 'same').write_text('changed after checkpoint\n')
        turn = teams.append_ledger_entry(self.sid, 'user', '改动后再验证')
        calls = []
        def worker(role, full_prompt, instruction):
            calls.append(role['id'])
            if role['id'] == 'lead' and len(calls) == 1:
                env = bridge.current_control_env()
                self.assertTrue(bridge.invoke_control(env['TOWER_TEAM_STEP_TOKEN'], 'tower_dispatch_tasks',
                    {'tasks': [dict(task_kind='ops', side_effect_class='read_only_idempotent',
                                    target_role='ops', brief='定向验证')]})['ok'])
            return '验证通过', 'worker-' + role['id']
        with patch.object(team_orchestrator, 'persist_observed', lambda *a, **k: None):
            status = team_orchestrator._run_dynamic_flow(self.board, self.sid, cfg,
                next(r for r in cfg['roles'] if r['id'] == 'lead'), '改动后再验证',
                turn_start_seq=turn, worker_executor=worker, resume_frame={'convergence_state': checkpoint})
        self.assertEqual(status, 'completed')
        self.assertEqual(calls, ['lead', 'ops', 'lead'])

    def test_new_controlled_run_cancels_orphans_and_normalizes_tokens(self):
        self.assertIs(RunStatus.CANCELLED, RunStatus.CANCELED)
        self.assertEqual(RunStatus.CANCELED.value, NodeStatus.CANCELED.value)
        with closing(self.store()) as store:
            store.update_run(self.run_id, meta={'original': True})
            store.add_nodes(self.run_id, [TaskNode('pending'), TaskNode('running', status=NodeStatus.RUNNING),
                                          TaskNode('done', status=NodeStatus.COMPLETED)])
            store.create_run(RunRecord('other', 'another-session'))
            store.create_run(RunRecord('running-old', self.sid, status=RunStatus.RUNNING))
            store.create_run(RunRecord('completed-old', self.sid, status=RunStatus.COMPLETED))

        @bridge.controlled_step
        def fake(board, root_sid, team_cfg, role, root_req_id=None):
            return {'clean_reply': 'ok', 'reply_meta': {'turn_metrics': {
                'input_tokens': 1000, 'cache_read_tokens': 200, 'output_tokens': 10, 'duration_ms': 123}}}

        result = fake(self.board, self.sid, self.cfg, dict(id='coder', action_mode='code'), root_req_id='new')
        new_id = result['orchestration_run_id']
        with closing(self.store()) as store:
            old = store.get_run(self.run_id)
            self.assertEqual(old.status, RunStatus.CANCELED)
            self.assertEqual(old.meta, {'original': True, 'superseded_by': new_id})
            self.assertEqual(store.get_run('running-old').status, RunStatus.CANCELED)
            self.assertEqual(store.get_run('other').status, RunStatus.PLANNING)
            self.assertEqual(store.get_run('completed-old').status, RunStatus.COMPLETED)
            self.assertEqual([store.get_node(n).status for n in ('pending', 'running', 'done')],
                             [NodeStatus.CANCELED, NodeStatus.CANCELED, NodeStatus.COMPLETED])
            node = store.list_nodes(new_id)[0]
            self.assertEqual((node.input_tokens, node.cached_input_tokens, node.duration_ms), (1200, 200, 123))
        with closing(self.store()) as store:
            self.assertEqual(store.get_run(new_id).status, RunStatus.RUNNING)
        bridge.finalize_turn_run(self.sid, 'new', outcome='completed')
        self.assertEqual(bridge.cancel_stale_runs(self.sid, keep_run_id=new_id), [])
        for raw, cache, expected in ((1000, 900, 1000), (100, 900, 1000)):
            tele = bridge._extract_node_telemetry({'usage': {'input_tokens': raw, 'cached_input_tokens': cache}}, {}, 1, 2)
            self.assertEqual(tele['input_tokens'], expected)
        with closing(self.store()) as store:
            store.create_run(RunRecord('restart-orphan', self.sid))
        self.assertEqual(bridge.cancel_stale_runs(self.sid, reason='restart'), ['restart-orphan'])
        with closing(self.store()) as store:
            self.assertEqual(store.get_run('restart-orphan').meta['superseded_reason'], 'restart')

    def test_http_routes_local_board_and_scoped_credentials(self):
        thread = threading.Thread(target=self.board.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(self.board.shutdown)
        base = 'http://127.0.0.1:' + str(self.board.server_address[1])

        def request(path, token='', payload=None, board_token=None):
            headers = {'X-Board-Token': board_token or self.board.token,
                       'X-Tower-Step-Token': token, 'Content-Type': 'application/json'}
            req = Request(base + '/internal/team/control/' + path,
                          data=json.dumps(payload).encode() if payload is not None else None,
                          headers=headers)
            try:
                with urlopen(req, timeout=2) as response:
                    return response.status, json.load(response)
            except HTTPError as exc:
                return exc.code, json.load(exc)

        self.assertEqual(request('tools')[0], 403)
        self.assertEqual(request('tools', self.token, board_token='invalid')[0], 403)
        status, tools = request('tools', self.token)
        self.assertEqual(status, 200)
        self.assertEqual(len(tools['tools']), 6)
        status, invalid = request('invoke', self.token, {'name': 'tower_dispatch_tasks', 'arguments': {}})
        self.assertEqual(status, 200)
        self.assertFalse(invalid['ok'])
        self.assertTrue(invalid['validation_errors'])
        with patch.object(team_orchestrator, '_execute_role_step', side_effect=AssertionError('must not execute')):
            status, accepted = request('invoke', self.token,
                {'name': 'tower_dispatch_tasks', 'arguments': {'tasks': [self.task()]}})
        self.assertEqual(status, 200)
        self.assertTrue(accepted['ok'])
        self.assertEqual(len(accepted['accepted_node_ids']), 1)
        bridge.finish_step_control_session(self.token, self.run_id)
        self.assertEqual(request('tools', self.token)[0], 403)

    def test_worker_authority_result_and_token_revocation(self):
        dispatch = self.invoke('tower_dispatch_tasks', {'tasks': [self.task()]})
        node_id = dispatch['accepted_node_ids'][0]
        env = bridge.begin_step_control_session(self.sid, 'coder', is_coordinator=False, node_id=node_id)
        token = env['TOWER_TEAM_STEP_TOKEN']
        self.assertEqual([t['name'] for t in bridge.control_tools(token)['tools']],
                         ['tower_submit_result', 'tower_read_context'])
        self.assertFalse(self.invoke('tower_publish_spec', {}, token)['ok'])
        result = self.invoke('tower_submit_result', {'status': 'ok', 'summary': '完成',
            'verification': {'command': 'test', 'exit_code': 0, 'passed_count': 2}}, token)
        self.assertTrue(result['ok'])
        intents = bridge.finish_step_control_session(token, self.run_id)
        self.assertEqual([i.kind.value for i in intents], ['submit_result'])
        with closing(self.store()) as store:
            self.assertEqual(store.get_node(node_id).status, NodeStatus.COMPLETED)
        with self.assertRaises(PermissionError):
            bridge.control_tools(token)

    def test_expired_token_and_failed_dispatch_are_atomic(self):
        with closing(self.store()) as store:
            token = store.issue_step_token(self.run_id, role_id='lead', is_coordinator=True, expires_at=0)
        with self.assertRaises(PermissionError):
            bridge.control_tools(token)
        result = self.invoke('tower_dispatch_tasks', {'tasks': [self.task(depends_on=['missing'])]})
        self.assertFalse(result['ok'])
        with closing(self.store()) as store:
            self.assertEqual(store.list_nodes(self.run_id), [])
            self.assertEqual(store.list_events(self.run_id), [])

    def test_all_control_intents_persist_and_project(self):
        self.assertTrue(self.invoke('tower_publish_spec', dict(essence='essence', invariants=['safe'],
            root_cause_or_exception='cause', file_boundaries=['a'], verify_commands=['test']))['ok'])
        dispatched = self.invoke('tower_dispatch_tasks', {'tasks': [self.task(id='a')]})
        self.assertTrue(dispatched['ok'])
        self.assertTrue(self.invoke('tower_cancel_or_replan', dict(
            node_ids=dispatched['accepted_node_ids'], reason='change'))['ok'])
        self.assertTrue(self.invoke('tower_wait_or_confirm', dict(
            kind='design_confirm', summary='review options', options=['one', 'two']))['ok'])
        intents = bridge.finish_step_control_session(self.token, self.run_id)
        projected = bridge.project_control_intents(intents, self.cfg)
        self.assertTrue(projected['design_confirm_requested'])
        self.assertEqual(projected['step_status'], 'waiting')
        self.assertEqual(projected['cancel_tasks'], ['coder'])
        self.assertIn('essence', projected['spec_text'])
        with closing(self.store()) as store:
            self.assertEqual(len([e for e in store.list_events(self.run_id)
                                  if e.event_kind == 'intent_applied']), 4)

    def test_dag_only_projects_ready_tasks(self):
        result = self.invoke('tower_dispatch_tasks', {'tasks': [
            self.task(id='first', scope_paths=['a']), self.task(id='second', scope_paths=['b'],
                                                            depends_on=['first'])]})
        self.assertTrue(result['ok'], result)
        intents = bridge.finish_step_control_session(self.token, self.run_id)
        delegations = bridge.project_control_intents(intents, self.cfg)['delegations']
        self.assertEqual(len(delegations), 1)
        self.assertEqual(delegations[0][6]['slice'], 'first')
        with closing(self.store()) as store:
            store.update_node(delegations[0][0]['_orch_node_id'], status=NodeStatus.COMPLETED)
        delegated = bridge.project_control_intents(intents, self.cfg)['delegations']
        self.assertEqual([d[6]['slice'] for d in delegated], ['second'])

    def test_structured_dag_routes_tiered_roles_and_preserves_node_metadata(self):
        cfg = teams.tiered_dev_preset()
        cfg.update(entry_role='lead', coordinator_role='lead', auto_chain=False, sync_auto_review=True,
                   orchestration_control_enabled=True, final_gate={'enabled': False})
        cfg['roles'].append(next(r for r in self.cfg['roles'] if r['id'] == 'lead'))
        for role in cfg['roles']:
            role.update(host='codex', harness='cli')
        self.assertEqual(next(r for r in cfg['roles'] if r['id'] == '2-2')['permission_mode'], 'write')
        teams.enable_team_session(self.sid, cfg)
        lead_calls, executed, outcomes = [], {}, []
        original_dag = bridge.execute_structured_dag

        def execute_dag(run_id, specs, executor, **kwargs):
            outcomes.append(specs)
            return original_dag(run_id, specs, executor, **kwargs)

        def worker(role, full_prompt, instruction):
            env = bridge.current_control_env()
            if role['id'] == 'lead':
                lead_calls.append(True)
                if len(lead_calls) == 1:
                    tasks = [dict(id='code', target_role='2-1', task_kind='code', brief='code',
                                  side_effect_class='local_isolated_write', level='2-1')]
                    for tid, kind, target in [('review', 'review', '2-2'), ('research', 'research', '2-2'),
                                              ('plan', 'plan', '2-2'), ('ops', 'ops', '2-1'),
                                              ('light_review', 'review', '1-2')]:
                        tasks.append(dict(id=tid, target_role=target, task_kind=kind, brief=tid,
                                          side_effect_class='read_only_idempotent', depends_on=['code'],
                                          level='1-2' if tid == 'review' else None))
                    tasks = [{k: v for k, v in task.items() if v is not None} for task in tasks]
                    result = bridge.invoke_control(env['TOWER_TEAM_STEP_TOKEN'], 'tower_dispatch_tasks', {'tasks': tasks})
                    self.assertTrue(result['ok'], result)
                return 'done', self.sid
            executed[instruction] = dict(role)
            if role.get('action_mode') == 'review':
                self.assertTrue(bridge.invoke_control(env['TOWER_TEAM_STEP_TOKEN'], 'tower_submit_result',
                                                     dict(status='ok', summary='clean', verdict='PASS'))['ok'])
            return 'done', 'worker-' + instruction

        with patch.object(team_orchestrator, 'persist_observed', lambda *a, **k: None), \
             patch.object(bridge, 'execute_structured_dag', side_effect=execute_dag):
            team_orchestrator.start_team_turn(self.board, self.sid, prompt='route DAG', worker_executor=worker)
            deadline = time.monotonic() + 8
            while team_orchestrator.is_team_run_active(self.sid) and time.monotonic() < deadline:
                time.sleep(0.02)
        self.assertFalse(team_orchestrator.is_team_run_active(self.sid))
        self.assertEqual(set(executed), {'code', 'review', 'research', 'plan', 'ops', 'light_review'},
                         teams.get_team_session(self.sid)['state'])
        for tid in ('review', 'research', 'plan', 'light_review'):
            self.assertEqual(executed[tid]['permission_mode'], 'read_only', tid)
            self.assertEqual(executed[tid]['archive_mode'], 'read_only', tid)
        self.assertEqual(executed['review']['worker_binding_role_id'], '2-2#review')
        self.assertEqual(executed['review']['effective_level'], '1-2')
        self.assertEqual(executed['light_review']['id'], '1-2')
        self.assertEqual(executed['ops']['id'], '1-2')
        specs = {spec['node_id']: spec for spec in outcomes[0]}
        for tid, role in executed.items():
            self.assertEqual(specs[role['_orch_node_id']]['role_id'], role['id'], tid)
            self.assertEqual(role['_orch_session_mode'], 'auto')
            self.assertEqual(role['side_effect_class'], specs[role['_orch_node_id']]['side_effect_class'])

    def test_failed_dag_excludes_transitive_cancellations_from_live_checkpoint(self):
        self.init_git()
        cfg = dict(self.cfg, auto_chain=False, orchestration_control_enabled=True)
        original_save = team_orchestrator._save_inflight_checkpoint
        original_dag = bridge.execute_structured_dag

        for status in ('failed', 'blocked'):
            with self.subTest(status=status):
                # Each terminal state owns its session, run and checkpoint history.
                sid = self.sid[:-1] + ('2' if status == 'failed' else '3')
                self.board.sessions[sid] = dict(self.board.sessions[self.sid], session_id=sid)
                teams.enable_team_session(sid, cfg)
                lead_calls, executed, saved, results = [], [], [], []

                def save(root_sid, checkpoint, **kwargs):
                    if root_sid == sid:
                        saved.append(json.loads(json.dumps(checkpoint)))
                    return original_save(root_sid, checkpoint, **kwargs)

                def execute_dag(*args, **kwargs):
                    outcome = original_dag(*args, **kwargs)
                    results.append(outcome)
                    return outcome

                def worker(role, full_prompt, instruction):
                    env = bridge.current_control_env()
                    if role['id'] == 'lead':
                        lead_calls.append(True)
                        if len(lead_calls) == 1:
                            result = bridge.invoke_control(env['TOWER_TEAM_STEP_TOKEN'],
                                'tower_dispatch_tasks', {'tasks': [
                                    dict(self.task(id='bad', scope_paths=['bad.py']), brief='bad'),
                                    dict(self.task(id='child', scope_paths=['child.py'],
                                                   depends_on=['bad']), brief='child'),
                                    dict(self.task(id='grandchild', scope_paths=['grandchild.py'],
                                                   depends_on=['child']), brief='grandchild')]})
                            self.assertTrue(result['ok'], result)
                        return '前置失败，已取消下游', sid
                    executed.append(instruction)
                    self.assertTrue(bridge.invoke_control(env['TOWER_TEAM_STEP_TOKEN'],
                        'tower_submit_result', dict(status=status, summary='upstream ' + status))['ok'])
                    return status, 'worker-bad-' + status

                with patch.object(team_orchestrator, 'persist_observed', lambda *a, **k: None), \
                     patch.object(team_orchestrator, '_save_inflight_checkpoint', side_effect=save), \
                     patch.object(bridge, 'execute_structured_dag', side_effect=execute_dag):
                    team_orchestrator.start_team_turn(self.board, sid, prompt='failure DAG',
                                                      worker_executor=worker)
                    deadline = time.monotonic() + 8
                    while team_orchestrator.is_team_run_active(sid) and time.monotonic() < deadline:
                        time.sleep(0.02)
                self.assertFalse(team_orchestrator.is_team_run_active(sid))
                diagnostics = dict(state=teams.get_team_session(sid)['state'],
                                   results=results, lead_calls=lead_calls)
                if status == 'failed':
                    self.assertEqual(len(executed), 3, diagnostics)
                    self.assertEqual(executed[0], 'bad', diagnostics)
                    for instruction in executed[1:]:
                        self.assertIn('块内有界自修', instruction)
                else:
                    self.assertEqual(executed, ['bad'], diagnostics)
                self.assertNotIn('child', executed)
                self.assertNotIn('grandchild', executed)
                self.assertEqual(len(results), 1, diagnostics)
                if status == 'failed':
                    self.assertEqual(len(results[0]['failed_node_ids']), 1)
                    self.assertEqual(results[0]['blocked_node_ids'], [])
                else:
                    self.assertEqual(results[0]['failed_node_ids'], [])
                    self.assertEqual(len(results[0]['blocked_node_ids']), 1)
                active = next(i for i, cp in enumerate(saved) if cp.get('pending_instruction') == 'bad')
                after = saved[active + 1:]
                self.assertTrue(after)
                self.assertTrue(any(cp.get('pending_coordinator_summary') for cp in after))
                for cp in after:
                    self.assertNotIn(cp.get('pending_instruction'), ('child', 'grandchild'))
                    self.assertEqual(cp.get('dynamic_remaining_delegations', []), [])
                with closing(self.store()) as store:
                    if status == 'failed':
                        failed = store.get_node(results[0]['failed_node_ids'][0])
                        self.assertEqual(failed.status, NodeStatus.FAILED)
                    else:
                        blocked = store.get_node(results[0]['blocked_node_ids'][0])
                        self.assertEqual(blocked.status, NodeStatus.BLOCKED)
                    canceled = [node for node in store.list_nodes(results[0]['run_id'])
                                if node.status == NodeStatus.CANCELED]
                    self.assertEqual(len(canceled), 2)

    def test_real_step_prefers_mcp_without_text_parsers(self):
        cfg = dict(self.cfg, orchestration_control_enabled=True)

        def worker(role, full_prompt, instruction):
            env = bridge.current_control_env()
            self.assertEqual(env['TOWER_BOARD_TOKEN'], self.board.token)
            out = bridge.invoke_control(env['TOWER_TEAM_STEP_TOKEN'], 'tower_dispatch_tasks',
                                        {'tasks': [self.task()]})
            self.assertTrue(out['ok'], out)
            return '正文包含失败、报错等说明，不应猜测控制协议', self.sid

        with patch.object(team_orchestrator, 'persist_observed', lambda *a, **k: None), \
             patch.object(teams, 'parse_delegations_with_diagnostics', side_effect=AssertionError('text parser')), \
             patch.object(teams, 'parse_verdict', side_effect=AssertionError('text verdict')):
            result = team_orchestrator._execute_role_attempt(self.board, self.sid, cfg,
                next(r for r in self.cfg['roles'] if r['id'] == 'lead'), 'implement',
                worker_executor=worker, dynamic_controller=True, allow_delegation=True,
                stop_event=threading.Event(), root_req_id='structured-test')
        self.assertEqual(len(result['delegations']), 1)
        self.assertEqual(result['delegation_diagnostics'], [])
        self.assertEqual(result['control_intents'][0]['kind'], 'dispatch')

    def _controlled_scope_step(self, role, request='scope'):
        @bridge.controlled_step
        def fake(board, root_sid, team_cfg, role, root_req_id=None):
            return {'clean_reply': 'ok', 'reply_meta': {}, 'env': bridge.current_control_env()}
        return fake(self.board, self.sid, dict(self.cfg, orchestration_control_enabled=True),
                    dict(id='coder', action_mode='code', **role), root_req_id=request)

    def test_controlled_step_explicit_run_same_session_and_same_node(self):
        with closing(self.store()) as store:
            store.add_nodes(self.run_id, [TaskNode('scope-node', role_id='coder')])
        result = self._controlled_scope_step({'_orch_run_id': self.run_id, '_orch_node_id': 'scope-node'})
        self.assertEqual(result['env']['TOWER_TEAM_RUN_ID'], self.run_id)
        self.assertEqual(result['env']['TOWER_TEAM_NODE_ID'], 'scope-node')
        with closing(self.store()) as store:
            self.assertEqual(store.get_node('scope-node').status, NodeStatus.COMPLETED)

    def test_controlled_step_rejects_forged_foreign_run_and_preserves_history(self):
        with closing(self.store()) as store:
            store.create_run(RunRecord('foreign-scope', 'foreign-session'))
            store.add_nodes('foreign-scope', [TaskNode('foreign-node', role_id='old',
                status=NodeStatus.COMPLETED)])
            before_run = store.get_run('foreign-scope').to_dict()
            before_node = store.get_node('foreign-node').to_dict()
        result = self._controlled_scope_step({'_orch_run_id': 'foreign-scope', '_orch_node_id': 'foreign-node'})
        self.assertEqual(result['env']['TOWER_TEAM_RUN_ID'], self.sid + ':scope')
        self.assertNotEqual(result['env']['TOWER_TEAM_NODE_ID'], 'foreign-node')
        with closing(self.store()) as store:
            self.assertEqual(store.get_run('foreign-scope').to_dict(), before_run)
            self.assertEqual(store.get_node('foreign-node').to_dict(), before_node)

    def test_controlled_step_reallocates_historical_node_with_audit_and_strict_token(self):
        for active in (False, True):
            with self.subTest(active=active):
                old_run = 'old-scope-' + str(active)
                new_run = 'new-scope-' + str(active)
                requested = 'historical-' + str(active)
                pending = 'pending-' + str(active)
                with closing(self.store()) as store:
                    store.create_run(RunRecord(old_run, self.sid,
                        status=RunStatus.RUNNING if active else RunStatus.COMPLETED))
                    store.add_nodes(old_run, [TaskNode(requested, role_id='coder',
                        status=NodeStatus.RUNNING if active else NodeStatus.COMPLETED,
                        error='preserved', started_at=123.5), TaskNode(pending)])
                    before = store.get_node(requested).to_dict()
                    before_bytes = tuple(store._db.execute(
                        'SELECT * FROM orch_nodes WHERE node_id=?', (requested,)).fetchone())
                result = self._controlled_scope_step({
                    '_orch_run_id': '  ' + new_run + '  ', '_orch_node_id': requested})
                allocated = result['env']['TOWER_TEAM_NODE_ID']
                self.assertEqual(result['env']['TOWER_TEAM_RUN_ID'], new_run)
                self.assertNotEqual(allocated, requested)
                with closing(self.store()) as store:
                    old = store.get_node(requested)
                    if active:
                        self.assertEqual(store.get_run(old_run).status, RunStatus.CANCELED)
                        self.assertEqual(old.status, NodeStatus.CANCELED)
                        self.assertEqual(store.get_node(pending).status, NodeStatus.CANCELED)
                        self.assertEqual(
                            {k: v for k, v in old.to_dict().items() if k not in ('status', 'updated_at')},
                            {k: v for k, v in before.items() if k not in ('status', 'updated_at')})
                    else:
                        self.assertEqual(old.to_dict(), before)
                        self.assertEqual(tuple(store._db.execute(
                            'SELECT * FROM orch_nodes WHERE node_id=?', (requested,)).fetchone()), before_bytes)
                        self.assertEqual(store.get_run(old_run).status, RunStatus.COMPLETED)
                    node = store.get_node(allocated)
                    self.assertEqual(node.run_id, new_run)
                    self.assertFalse(node.parent_node_id)
                    self.assertEqual(node.idempotency_key, requested)
                    events = [e for e in store.list_events(new_run) if e.event_kind == 'node_scope_reallocated']
                    self.assertEqual(len(events), 1)
                    self.assertEqual(events[0].payload, {'requested_node_id': requested,
                        'previous_run_id': old_run, 'allocated_node_id': allocated})
                    with self.assertRaisesRegex(ValueError, 'invalid node scope'):
                        store.issue_step_token(new_run, node_id=requested, role_id='coder')
                    with self.assertRaisesRegex(ValueError, 'invalid node scope'):
                        store.issue_step_token(new_run, node_id=allocated, role_id='other')

    def test_controlled_step_revokes_on_error_and_transport_passes_env(self):
        captured = {}

        @bridge.controlled_step
        def fake(board, root_sid, team_cfg, role, worker_executor=None, root_req_id=None):
            captured.update(bridge.current_control_env())
            def launcher(*, orchestration_mcp_env=None):
                return orchestration_mcp_env
            self.assertEqual(bridge.call_with_control(launcher), captured)
            raise RuntimeError('injected')

        with self.assertRaisesRegex(RuntimeError, 'injected'):
            fake(self.board, self.sid, self.cfg, dict(id='coder', action_mode='code'))
        with self.assertRaises(PermissionError):
            bridge.control_tools(captured['TOWER_TEAM_STEP_TOKEN'])
        self.assertEqual(bridge.current_control_env(), {})

    def test_lifecycle_cold_hot_rotated_and_compacted(self):
        role = next(r for r in self.cfg['roles'] if r['id'] == 'coder')
        legacy, _ = teams.build_worker_prompt_with_delta(self.sid, self.cfg, role, 'task')
        state = dict(enabled=True, is_cold_session=True, compaction_count=0,
                     last_injected_compaction_count=0)
        cold, _ = teams.build_worker_prompt_with_delta(self.sid, self.cfg, role, 'task',
            user_goal='goal', lifecycle_state=state)
        self.assertTrue(state['static_rules'])
        self.assertLessEqual(len(state['static_rules']), 1200)
        self.assertLess(len(cold), len(legacy))
        state['is_cold_session'] = False
        hot, _ = teams.build_worker_prompt_with_delta(self.sid, self.cfg, role, 'task', lifecycle_state=state)
        self.assertEqual(state['static_rules'], '')
        self.assertLess(len(hot), len(cold))
        state['compaction_count'] = 1
        teams.build_worker_prompt_with_delta(self.sid, self.cfg, role, 'task', lifecycle_state=state)
        self.assertTrue(state['static_rules'])
        self.assertEqual(state['last_injected_compaction_count'], 1)
        state['session_rotated'] = True
        teams.build_worker_prompt_with_delta(self.sid, self.cfg, role, 'task', lifecycle_state=state)
        self.assertTrue(state['static_rules'])
        again, _ = teams.build_worker_prompt_with_delta(self.sid, self.cfg, role, 'task')
        self.assertEqual(legacy, again)

    def test_runtime_old_hot_coordinator_backfills_and_persists_both_watermarks(self):
        cfg = dict(self.cfg, orchestration_control_enabled=True)
        role = dict(next(r for r in cfg['roles'] if r['id'] == 'lead'),
                    host='codex', harness='cli')
        worker_sid = 'existing-visual-worker'
        self.board.sessions[worker_sid] = dict(session_id=worker_sid, provider='codex',
            status='completed', cwd=str(self.workspace), updated_at=time.time())
        teams.bind_worker_session(self.sid, role['id'], worker_sid, 'codex')
        # Upgrade from an already-hot conversation with no version watermarks.
        teams.update_team_state(self.sid, orchestration_lifecycle={role['id']: {
            'last_injected_compaction_count': 0, 'last_injected_blackboard_version': 0}})
        captured = []

        def worker(_role, full_prompt, instruction):
            captured.append(full_prompt)
            return 'done', worker_sid

        real_build = teams.build_worker_prompt_with_delta
        states = []

        def build(*args, **kwargs):
            lifecycle = kwargs['lifecycle_state']
            self.assertFalse(lifecycle['is_cold_session'])
            self.assertEqual(lifecycle['rules_version'], teams.COMPACT_PROMPT_RULES_VERSION)
            self.assertEqual(lifecycle['visual_rules_version'], teams.COMPACT_VISUAL_RULES_VERSION)
            result = real_build(*args, **kwargs)
            states.append(dict(lifecycle))
            return result

        with patch.object(team_orchestrator, 'persist_observed', lambda *a, **k: None), \
             patch.object(teams, 'build_worker_prompt_with_delta', side_effect=build):
            for _ in range(2):
                team_orchestrator._execute_role_attempt(self.board, self.sid, cfg, role, 'task',
                    worker_executor=worker, dynamic_controller=True, allow_delegation=True,
                    harness_override='cli', session_mode='continue', stop_event=threading.Event())
                saved = teams.get_team_session(self.sid)['state']['orchestration_lifecycle'][role['id']]
                self.assertEqual(saved['last_injected_rules_version'], teams.COMPACT_PROMPT_RULES_VERSION)
                self.assertEqual(saved['last_injected_visual_version'], teams.COMPACT_VISUAL_RULES_VERSION)
        self.assertTrue(states[0]['rules_injected'])
        self.assertTrue(states[0]['visual_guidance_injected'])
        self.assertEqual(captured[0].count(prompts.compact_visual_guidance_text()), 1)
        self.assertEqual(captured[0].count(teams._COMPACT_SCHEDULE_WATCH_RULE), 1)
        self.assertEqual(states[1]['static_rules'], '')
        self.assertFalse(states[1]['visual_guidance_injected'])
        self.assertNotIn(prompts.compact_visual_guidance_text(), captured[1])
        self.assertNotIn(teams._COMPACT_SCHEDULE_WATCH_RULE, captured[1])

    def git(self, *args):
        return subprocess.check_output(['git', *args], cwd=self.workspace,
                                       env=dict(os.environ, GIT_OPTIONAL_LOCKS='0'))

    def init_git(self):
        self.git('init', '-q')
        self.git('config', 'user.email', 'test@localhost')
        self.git('config', 'user.name', 'test')
        (self.workspace / 'same').write_text('base\n')
        self.git('add', '-A')
        self.git('commit', '-qm', 'initial')

    def test_dag_cow_merge_reattributes_only_successful_physical_writes(self):
        self.init_git()
        for conflict in (False, True):
            with self.subTest(conflict=conflict):
                self.git('reset', '--hard', 'HEAD'); self.git('clean', '-fd')
                cfg = dict(self.cfg, auto_chain=False, auto_steward_handoff=False,
                           orchestration_control_enabled=True, orchestration_cow_enabled=True)
                next(r for r in cfg['roles'] if r['id'] == 'coder')['permission_mode'] = 'write'
                teams.enable_team_session(self.sid, cfg)
                teams.update_team_state(self.sid, sticky_role_id=None, sticky_role_source=None, final_gate_state=None)
                lead_calls, captured, sub_results = [], [], []
                original = bridge.execute_structured_dag
                original_step = team_orchestrator._execute_role_step
                def step(*args, **kw):
                    result = original_step(*args, **kw)
                    if args[3].get('_orch_cwd'): sub_results.append(result)
                    return result
                def dag(*args, **kw):
                    result = original(*args, **kw); captured.append(result); return result
                def worker(role, prompt, instruction):
                    if role['id'] == 'lead':
                        lead_calls.append(True)
                        if len(lead_calls) == 1:
                            token = bridge.current_control_env()['TOWER_TEAM_STEP_TOKEN']
                            tasks = [dict(id=key, target_role='coder', task_kind='code',
                                          side_effect_class='local_isolated_write', scope_paths=[key + '.txt'],
                                          brief=key) for key in ('left', 'right')]
                            tasks.append(dict(id='check', target_role='coder', task_kind='ops',
                                              side_effect_class='read_only_idempotent', depends_on=['left', 'right'], brief='check'))
                            self.assertTrue(bridge.invoke_control(token, 'tower_dispatch_tasks', {'tasks': tasks})['ok'])
                            return '执行依赖链', self.sid
                        return '已核对执行回执', self.sid
                    if role.get('action_mode') == 'code':
                        cwd = role.get('_orch_cwd')
                        env = bridge.current_control_env()
                        with closing(self.store()) as store:
                            self.assertEqual(store.get_run(env['TOWER_TEAM_RUN_ID']).status, RunStatus.RUNNING)
                        self.assertTrue(cwd)
                        self.assertIn('独立 CoW 切片工作区：' + cwd, prompt)
                        self.assertIn('严禁读写共享父工作区：' + str(self.workspace), prompt)
                        key = instruction.splitlines()[0]
                        (Path(cwd) / (key + '.txt')).write_text(key)
                        if conflict:
                            (Path(cwd) / 'tests').mkdir(exist_ok=True)
                            (Path(cwd) / 'tests/test_shared.py').write_text(key)
                    return '测试通过', 'worker-' + role['id']
                with patch.object(team_orchestrator, 'persist_observed', lambda *a, **k: None), \
                        patch.object(bridge, 'execute_structured_dag', side_effect=dag), \
                        patch.object(team_orchestrator, '_execute_role_step', side_effect=step):
                    team_orchestrator.start_team_turn(self.board, self.sid, prompt='DAG CoW', worker_executor=worker)
                    deadline = time.monotonic() + 10
                    while team_orchestrator.is_team_run_active(self.sid) and time.monotonic() < deadline:
                        time.sleep(.02)
                self.assertFalse(team_orchestrator.is_team_run_active(self.sid))
                self.assertTrue(captured, teams.get_team_session(self.sid)['state'])
                outcome = captured[0]
                self.assertIsNotNone(outcome['integration'])
                self.assertEqual(outcome['integration'].ok, not conflict)
                self.assertEqual(len(outcome['slice_changed_files']), 2)
                if conflict:
                    self.assertEqual((self.workspace / 'same').read_text(), 'base\n')
                    self.assertFalse((self.workspace / 'left.txt').exists())
                    self.assertFalse((self.workspace / 'tests/test_shared.py').exists())
                else:
                    self.assertEqual((self.workspace / 'left.txt').read_text(), 'left')
                    self.assertEqual((self.workspace / 'right.txt').read_text(), 'right')
                self.assertEqual(len(sub_results), 2)
                for result in sub_results:
                    meta = result['reply_meta']
                    json.dumps(meta['parallel_integration'])
                    self.assertEqual(meta['parallel_integration']['ok'], not conflict)
                    if conflict:
                        self.assertEqual(meta['step_status'], 'blocked')
                    else:
                        self.assertIn(meta['slice_label'] + '.txt', result['scoped_changed_files'])
                with closing(self.store()) as store:
                    run = bridge._latest_run(store, self.sid)
                    self.assertTrue(run.meta['turn_settled'])
                    self.assertFalse(any(n.status == NodeStatus.RUNNING for n in store.list_nodes(run.run_id)))

    def test_shell_write_then_commit_remains_physical_boundary_evidence(self):
        self.init_git()
        (self.workspace / 'src').mkdir()
        (self.workspace / 'src/a.py').write_text('a=0')
        (self.workspace / 'src/b.py').write_text('b=0')
        self.git('add', '.'); self.git('commit', '-qm', 'files')
        coder = dict(next(r for r in self.cfg['roles'] if r['id'] == 'coder'), permission_mode='write')
        def worker(role, prompt, instruction):
            (self.workspace / 'src/b.py').write_text('b=1')
            self.git('add', '.'); self.git('commit', '-qm', 'shell write')
            return '测试通过', 'shell-worker'
        result = team_orchestrator._execute_role_step(self.board, self.sid, self.cfg, coder,
            '实现 a', worker_executor=worker, scope_paths=['src/a.py'], root_req_id='shell-test')
        self.assertIn('src/b.py', result['reply_meta']['disk_diff_files'])
        evidence = team_orchestrator._chunk_boundary_evidence(result, repair_cwd=str(self.workspace),
            gate_cwd=str(self.workspace), isolated_slice=False, sibling_scopes=[], uncommitted=[],
            prior_written_files=['src/b.py'], contract_boundaries=['src/a.py', 'src/b.py'])
        self.assertIn('src/b.py', evidence)
        self.assertEqual(team_orchestrator.delegation_runtime.detect_steward_boundary_violation(
            evidence, ['src/a.py'], cwd=str(self.workspace)), ['src/b.py'])

    def test_managed_checkout_prompt_uses_slice_directory(self):
        from tatai.web.handlers import worktree
        slice_dir = Path(self.temp.name) / 'slice'; slice_dir.mkdir()
        main_dir = Path(self.temp.name) / 'main'; main_dir.mkdir()
        checkout = dict(managed_by_tower=True, status='active', worktree_path=str(self.workspace),
                        repo_root=str(main_dir), meta={})
        coder = dict(next(r for r in self.cfg['roles'] if r['id'] == 'coder'),
                     permission_mode='write', _orch_cwd=str(slice_dir))
        prompts = []
        def deploy(prompt, record, **kw):
            self.assertEqual(record['worktree_path'], str(slice_dir))
            self.assertEqual(record['repo_root'], str(main_dir))
            return prompt
        def worker(role, prompt, instruction):
            prompts.append(prompt)
            self.assertIn(str(slice_dir), instruction)
            self.assertNotIn(str(self.workspace), instruction)
            self.assertIn('独立 CoW 切片工作区：' + str(slice_dir), prompt)
            return '完成', 'slice-worker'
        with patch.object(worktree, 'bound_worktree', return_value=checkout), \
                patch.object(worktree, 'worktree_deploy_prompt', side_effect=deploy):
            team_orchestrator._execute_role_step(self.board, self.sid, self.cfg, coder,
                '处理 ' + str(self.workspace), worker_executor=worker, scope_paths=['src/a.py'], root_req_id='slice-test')
        self.assertEqual(len(prompts), 1)

    def test_app_direct_worktree_envelope_is_rebound_to_slice(self):
        from tatai.web.handlers import worktree
        checkout = dict(worktree_path=str(self.workspace), repo_root='/forbidden/main')
        coder = dict(next(r for r in self.cfg['roles'] if r['id'] == 'coder'),
                     host='antigravity', harness='app', _orch_cwd='/isolated/slice')
        class Captured(Exception): pass
        def prompt(text, record, **kw):
            self.assertEqual(record['worktree_path'], '/isolated/slice')
            self.assertEqual(record['repo_root'], '/forbidden/main')
            raise Captured()
        with patch.object(worktree, 'bound_worktree', return_value=checkout), \
                patch.object(worktree, 'antigravity_worktree_prompt', side_effect=prompt), \
                patch.object(team_orchestrator, 'check_native_harness_ready', return_value=(True, '', {'direct': True})), \
                patch.object(team_orchestrator, '_format_worker_app_title', return_value=''), \
                patch.object(team_orchestrator, 'resolve_project_id_for_cwd', return_value='project'), \
                patch.object(team_orchestrator.antigravity_launch, 'resolve_agy', return_value=None):
            with self.assertRaises(Captured):
                team_orchestrator._launch_or_resume_antigravity_worker(self.board, self.sid, coder,
                    '/isolated/slice', 'task', 'task', [], None)

    def test_blackboard_prefers_current_run_spec_and_marks_fallback(self):
        current_spec = dict(essence='current', invariants=['safe'], root_cause_or_exception='cause',
                            file_boundaries=['current.py'], verify_commands=['test'])
        self.assertTrue(self.invoke('tower_publish_spec', current_spec)['ok'])
        with closing(self.store()) as store:
            store.create_run(RunRecord('other-run', self.sid, coordinator_role='lead',
                                      spec={'essence': 'newer other run'}))
        current = bridge.get_blackboard_context(self.sid, data_dir=self.data, run_id=self.run_id,
                                                 min_spec_updated_at=time.time() + 100)
        self.assertEqual(current['published_spec'], current_spec)
        self.assertEqual(current['published_spec_run_id'], self.run_id)
        self.assertTrue(current['published_spec_from_current_run'])
        with closing(self.store()) as store:
            store.create_run(RunRecord('empty-run', self.sid, coordinator_role='lead'))
        for run_id in ('', 'missing-run', 'empty-run'):
            fallback = bridge.get_blackboard_context(self.sid, data_dir=self.data, run_id=run_id)
            self.assertEqual(fallback['published_spec'], {'essence': 'newer other run'})
            self.assertEqual(fallback['published_spec_run_id'], 'other-run')
            self.assertFalse(fallback['published_spec_from_current_run'])
        empty = bridge.get_blackboard_context(self.sid, data_dir=self.data / 'missing', run_id=self.run_id)
        self.assertIsNone(empty['published_spec'])
        self.assertEqual(empty['published_spec_run_id'], '')
        self.assertFalse(empty['published_spec_from_current_run'])

    def test_parallel_bridge_selects_only_completed_slice(self):
        self.init_git()
        plan = bridge.prepare_parallel_write_slices(str(self.workspace), [1, 2])
        for i, cwd in enumerate(plan['cwds']):
            (Path(cwd) / 'same').write_text(f'slice-{i}\n')
            (Path(cwd) / f'new-{i}').write_text('new\n')
        result = bridge.finalize_parallel_write_slices(plan, apply=True, apply_indices=[-1, 0, 2])
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['applied_indices'], [0])
        self.assertEqual(result['slice_changed_files'], [['new-0', 'same'], []])
        self.assertEqual((self.workspace / 'same').read_text(), 'slice-0\n')
        self.assertTrue((self.workspace / 'new-0').exists())
        self.assertFalse((self.workspace / 'new-1').exists())
        self.assertFalse(Path(plan['slices_root']).exists())

    def test_parallel_bridge_empty_selection_discards_all(self):
        self.init_git()
        plan = bridge.prepare_parallel_write_slices(str(self.workspace), [1, 2])
        for cwd in plan['cwds']:
            (Path(cwd) / 'same').write_text('discarded\n')
        result = bridge.finalize_parallel_write_slices(plan, apply_indices=[])
        self.assertTrue(result['ok'])
        self.assertEqual(result['applied_indices'], [])
        self.assertEqual(result['slice_changed_files'], [[], []])
        self.assertEqual((self.workspace / 'same').read_text(), 'base\n')
        self.assertEqual(bridge.finalize_parallel_write_slices({'baseline': None})['applied_indices'], [])

    def test_parallel_bridge_real_git_isolation_and_cleanup(self):
        self.init_git()
        before = (self.git('rev-parse', 'HEAD'), (self.workspace / '.git/index').read_bytes())
        plan = bridge.prepare_parallel_write_slices(str(self.workspace), [1, 2, 3])
        self.assertEqual(plan['mode'], 'cow_isolated_slices')
        def write(pair):
            n, cwd = pair
            (Path(cwd) / ('new-' + str(n))).write_text('new\n')
        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
            list(pool.map(write, enumerate(plan['cwds'])))
        result = bridge.finalize_parallel_write_slices(plan)
        self.assertTrue(result['ok'])
        self.assertEqual(result['merged_files'], ['new-0', 'new-1', 'new-2'])
        self.assertFalse(Path(plan['slices_root']).exists())
        self.assertEqual(before, (self.git('rev-parse', 'HEAD'), (self.workspace / '.git/index').read_bytes()))

    def test_parallel_bridge_conflict_and_abort_keep_original(self):
        self.init_git()
        plan = bridge.prepare_parallel_write_slices(str(self.workspace), [1, 2])
        for i, cwd in enumerate(plan['cwds']):
            (Path(cwd) / 'same').write_text(str(i) + '\n')
        result = bridge.finalize_parallel_write_slices(plan)
        self.assertFalse(result['ok'])
        self.assertEqual(result['applied_indices'], [])
        self.assertEqual(result['conflicts'], ['same'])
        self.assertEqual((self.workspace / 'same').read_text(), 'base\n')
        plan = bridge.prepare_parallel_write_slices(str(self.workspace), [1, 2])
        (Path(plan['cwds'][0]) / 'same').write_text('aborted\n')
        bridge.finalize_parallel_write_slices(plan, apply=False)
        self.assertEqual((self.workspace / 'same').read_text(), 'base\n')
        self.assertFalse(Path(plan['slices_root']).exists())

    def test_production_parallel_wave_uses_slice_cwds(self):
        self.init_git()
        cfg = self.cfg
        coder = next(r for r in cfg['roles'] if r['id'] == 'coder')
        coder['permission_mode'] = 'write'
        cfg['auto_chain'] = False
        cfg['orchestration_cow_enabled'] = True
        teams.enable_team_session(self.sid, cfg)
        worker_dirs = []
        calls = []
        def worker(role, full_prompt, instruction):
            calls.append(role['id'])
            if role['id'] == 'lead':
                if calls.count('lead') == 1:
                    return ('<tower-delegate to="coder" slice="one" scope="a.txt">one</tower-delegate>'
                            '<tower-delegate to="coder" slice="two" scope="b.txt">two</tower-delegate>', self.sid)
                return '两路完成，测试通过', self.sid
            cwd = role.get('_orch_cwd')
            self.assertTrue(cwd, role)
            self.assertNotEqual(cwd, str(self.workspace))
            worker_dirs.append(cwd)
            name = 'a.txt' if instruction.startswith('one') else 'b.txt'
            (Path(cwd) / name).write_text(name)
            return '完成，定向测试通过', 'worker-' + name
        with patch.object(team_orchestrator, 'persist_observed', lambda *a, **k: None):
            team_orchestrator.start_team_turn(self.board, self.sid, prompt='完成两路代码',
                                              worker_executor=worker)
            deadline = time.monotonic() + 5
            while team_orchestrator.is_team_run_active(self.sid) and time.monotonic() < deadline:
                time.sleep(0.02)
        self.assertFalse(team_orchestrator.is_team_run_active(self.sid))
        self.assertEqual(len(worker_dirs), 2, teams.get_team_session(self.sid)['state'])
        self.assertTrue((self.workspace / 'a.txt').exists())
        self.assertTrue((self.workspace / 'b.txt').exists())
        self.assertTrue(all(not Path(cwd).exists() for cwd in worker_dirs))
        coder_replies = [e for e in teams.list_ledger_entries(self.sid)
                         if e['entry_kind'] == 'role_reply' and e['role_id'] == 'coder']
        self.assertEqual(sorted(tuple((e.get('meta') or {}).get('changed_files') or ()) for e in coder_replies),
                         [('a.txt',), ('b.txt',)])

    def test_non_git_production_wave_is_serial(self):
        cfg = self.cfg
        next(r for r in cfg['roles'] if r['id'] == 'coder')['permission_mode'] = 'write'
        cfg['auto_chain'] = False
        cfg['orchestration_cow_enabled'] = True
        teams.enable_team_session(self.sid, cfg)
        calls, active, maximum = [], 0, 0
        lock = threading.Lock()
        def worker(role, full_prompt, instruction):
            nonlocal active, maximum
            if role['id'] == 'lead':
                calls.append('lead')
                if len(calls) == 1:
                    return ('<tower-delegate to="coder" slice="one" scope="a.txt">one</tower-delegate>'
                            '<tower-delegate to="coder" slice="two" scope="b.txt">two</tower-delegate>', self.sid)
                return '完成', self.sid
            with lock:
                active += 1
                maximum = max(maximum, active)
            time.sleep(0.03)
            with lock:
                active -= 1
                calls.append('coder')
            self.assertFalse(role.get('_orch_cwd'))
            return '完成', 'worker-' + str(len(calls))
        with patch.object(team_orchestrator, 'persist_observed', lambda *a, **k: None):
            team_orchestrator.start_team_turn(self.board, self.sid, prompt='完成两路', worker_executor=worker)
            deadline = time.monotonic() + 5
            while team_orchestrator.is_team_run_active(self.sid) and time.monotonic() < deadline:
                time.sleep(0.02)
        self.assertEqual(calls.count('coder'), 2, teams.get_team_session(self.sid)['state'])
        self.assertEqual(maximum, 1)

    def test_structured_verification_is_not_guessed_from_text(self):
        entry = {'seq': 1, 'text': '正文在描述失败情况，不能据此误判测试结果',
                 'meta': {'step_status': 'ok', 'structured_verification': {
                     'command': 'test', 'exit_code': 0, 'passed_count': 3, 'failed_count': 0}}}
        self.assertTrue(team_orchestrator._receipts_have_passing_verification([entry]))
        entry['meta']['structured_verification']['exit_code'] = 1
        self.assertFalse(team_orchestrator._receipts_have_passing_verification([entry]))

    def test_high_risk_and_cross_module_delivery_auto_passes_without_human_pause(self):
        result = {'orchestration_run_id': self.run_id}
        with closing(self.store()) as store:
            store.add_nodes(self.run_id, [TaskNode('code-1', task_kind='code', status=NodeStatus.COMPLETED)])
            store.update_run(self.run_id, status=RunStatus.AWAITING_ASYNC,
                delivery_state=DeliveryState.IN_PROGRESS, meta={'review_tier': 'sync_blocking'})
        # High-sensitivity / cross-module changes no longer pause for human confirmation.
        self.assertTrue(bridge.closing_delivery_gate(result)[0])
        # Settling without a running async review unlocks auto-merge without deadlock.
        bridge.settle_review_schedule(self.sid, result)
        self.assertTrue(bridge.check_auto_merge_delivery_gate(self.sid)[0])
        with closing(self.store()) as store:
            run = store.get_run(self.run_id)
            self.assertEqual(run.status, RunStatus.COMPLETED)
            self.assertEqual(run.delivery_state, DeliveryState.VERIFIED_DELIVERABLE)
        # Settling while an async review is running still gates auto-merge until CLEAN.
        with closing(self.store()) as store:
            store.update_run(self.run_id, status=RunStatus.AWAITING_ASYNC,
                delivery_state=DeliveryState.IN_PROGRESS, meta={'review_tier': 'sync_blocking'})
        teams.update_team_state(self.sid, async_review_state={'status': 'running'})
        bridge.settle_review_schedule(self.sid, result)
        self.assertTrue(bridge.closing_delivery_gate(result)[0])
        self.assertFalse(bridge.check_auto_merge_delivery_gate(self.sid)[0])
        teams.update_team_state(self.sid, async_review_state={'status': 'clean', 'verdict': 'CLEAN'})
        self.assertTrue(bridge.check_auto_merge_delivery_gate(self.sid)[0])
        # Real P0/P1 review alerts or human-recovery pauses still block closing delivery.
        for blocked in (DeliveryState.BLOCKED_BY_REVIEW, DeliveryState.PAUSED_NEEDS_HUMAN):
            with closing(self.store()) as store:
                store.update_run(self.run_id, status=RunStatus.PAUSED, delivery_state=blocked)
            self.assertFalse(bridge.closing_delivery_gate(result)[0])

    def test_high_risk_and_cross_module_dynamic_turn_completes_without_checkpoint(self):
        self.cfg['orchestration_control_enabled'] = True
        self.cfg['auto_chain'] = False
        teams.enable_team_session(self.sid, self.cfg)
        for label, files in [
            ('high_risk', ['src/auth.py']),
            ('cross_module', ['src/m%d.py' % i for i in range(6)]),
        ]:
            with self.subTest(case=label):
                def worker(role, full_prompt, instruction):
                    for rel in files:
                        target = self.workspace / rel
                        target.parent.mkdir(parents=True, exist_ok=True)
                        target.write_text('# ' + label + '\n')
                    return '已完成改动并通过单测。', self.sid
                with patch.object(team_orchestrator, 'persist_observed', lambda *a, **k: None):
                    team_orchestrator.start_team_turn(
                        self.board, self.sid, prompt='完成高敏改动 ' + label, worker_executor=worker,
                    )
                    deadline = time.monotonic() + 5
                    while team_orchestrator.is_team_run_active(self.sid) and time.monotonic() < deadline:
                        time.sleep(0.02)
                state = teams.get_team_session(self.sid)['state']
                self.assertNotEqual(state.get('status'), 'paused_checkpoint', state)
                self.assertIsNone(state.get('checkpoint'))
                self.assertEqual(state.get('last_turn_outcome'), 'completed', state)
                gate = bridge.check_auto_merge_delivery_gate(self.sid)
                self.assertTrue(gate[0], (gate, state.get('async_review_state')))

    def test_deploy_handoff_never_blocked_by_async_review_gate(self):
        record = dict(session_id='record', repo_root=str(self.workspace), host='codex',
                      meta={'bound_session_id': self.sid})
        class Store:
            meta = {}
            def update_worktree_meta(inner, sid, meta):
                inner.meta = meta
            def get_worktree(inner, sid):
                return None
        store = Store()
        with patch.object(bridge, 'check_auto_merge_delivery_gate', side_effect=AssertionError('must not gate deploy')):
            self.assertIsNone(worktree_handlers._queue_deploy_handoff(self.board, store, record))
            self.assertEqual(store.meta, {})
            self.assertIsNone(worktree_handlers._queue_deploy_handoff(self.board, store, record, manual=True))
            self.assertEqual(store.meta, {})

    def test_non_git_downgrades_serial_and_single_write_reuses(self):
        plan = bridge.prepare_parallel_write_slices(str(self.workspace), [1, 2])
        self.assertEqual(plan['mode'], 'serial_path_lock')
        self.assertEqual(plan['cwds'], [str(self.workspace)] * 2)
        self.assertEqual(bridge.prepare_parallel_write_slices(str(self.workspace), [1])['mode'], 'shared_main')

    def test_external_recovery_pause_confirmed_receipts_and_safe_replay(self):
        cp = {'side_effect_class': 'external_side_effect', 'external_handle': 'job-1'}
        result = bridge.evaluate_restart_recovery(self.sid, cp, {'id': 'ops'}, probe_fn=lambda n: 'unknown')
        self.assertFalse(result['safe_to_resume'])
        self.assertEqual(result['decisions'][-1]['action'], 'pause_for_human')
        for evidence, action in [('completed', 'claim_existing'), ('not_started', 'dispatch_fresh')]:
            result = bridge.evaluate_restart_recovery(self.sid, cp, {'id': 'ops'}, probe_fn=lambda n: evidence)
            self.assertTrue(result['safe_to_resume'])
            self.assertEqual(result['decisions'][-1]['action'], action)
        result = bridge.evaluate_restart_recovery(self.sid, {}, dict(id='coder', permission_mode='write'))
        self.assertTrue(result['safe_to_resume'])
        self.assertTrue(result['decisions'][-1]['rebuild_worktree'])

    def test_ops_classification_requires_explicit_external_evidence(self):
        for key in ('action_mode', 'task_kind'):
            for permission, expected in [('write', SideEffectClass.LOCAL_ISOLATED_WRITE),
                                         ('read_only', SideEffectClass.READ_ONLY_IDEMPOTENT)]:
                role = {key: 'ops', 'permission_mode': permission}
                self.assertEqual(bridge.classify_checkpoint_side_effect({}, role), expected)
                self.assertEqual(bridge.classify_checkpoint_side_effect({'active_roles': [role]}, {}),
                                 SideEffectClass.READ_ONLY_IDEMPOTENT)
        for cp in [{'kind': kind} for kind in ('deploy', 'install', 'external_write', 'remote_change')] + [
                {'external_handle': 'job'}, {'side_effect_class': 'external_side_effect'},
                {'active_roles': [{'side_effect_class': 'external_side_effect'}]}]:
            self.assertEqual(bridge.classify_checkpoint_side_effect(cp, {'side_effect_class': 'read_only_idempotent'}),
                             SideEffectClass.EXTERNAL_SIDE_EFFECT)
        self.assertEqual(bridge.classify_checkpoint_side_effect({}, {'external_handle': 'job'}),
                         SideEffectClass.EXTERNAL_SIDE_EFFECT)

    def test_clear_human_recovery_pause_is_latest_run_scoped_and_idempotent(self):
        missing = self.data / 'missing'
        bridge.clear_human_recovery_pause(self.sid, data_dir=missing)
        self.assertFalse(missing.exists())
        with closing(self.store()) as store:
            store.add_nodes(self.run_id, [TaskNode('old-paused', status=NodeStatus.PAUSED_NEEDS_HUMAN)])
            store.update_run(self.run_id, delivery_state=DeliveryState.PAUSED_NEEDS_HUMAN)
            store.create_run(RunRecord('latest', self.sid, status=RunStatus.PAUSED,
                                       delivery_state=DeliveryState.PAUSED_NEEDS_HUMAN))
            store.add_nodes('latest', [TaskNode('paused', status=NodeStatus.PAUSED_NEEDS_HUMAN, error='unknown'),
                                       TaskNode('done', status=NodeStatus.COMPLETED)])
        for _ in range(2):
            bridge.clear_human_recovery_pause(self.sid, data_dir=self.data)
        with closing(self.store()) as store:
            self.assertEqual(store.get_node('paused').status, NodeStatus.PENDING)
            self.assertEqual(store.get_node('paused').error, '')
            self.assertEqual(store.get_node('done').status, NodeStatus.COMPLETED)
            self.assertEqual(store.get_run('latest').status, RunStatus.RUNNING)
            self.assertEqual(store.get_run('latest').delivery_state, DeliveryState.IN_PROGRESS)
            self.assertEqual(store.get_node('old-paused').status, NodeStatus.PAUSED_NEEDS_HUMAN)
            self.assertEqual(store.get_run(self.run_id).delivery_state, DeliveryState.PAUSED_NEEDS_HUMAN)

    def test_restart_external_resumable_run_cancels_old_human_pause(self):
        role = teams.active_roles(self.cfg)[0]
        self.cfg['auto_resume_on_restart'] = True
        teams.enable_team_session(self.sid, self.cfg)
        with closing(self.store()) as store:
            store.update_run(self.run_id, status=RunStatus.RUNNING)
            store.add_nodes(self.run_id, [TaskNode('restart-external', status=NodeStatus.RUNNING,
                side_effect_class=SideEffectClass.EXTERNAL_SIDE_EFFECT)])
        teams.update_team_state(self.sid, status='running', active_role_id=role['id'],
            inflight_checkpoint={'dynamic_resume_role_id': role['id'], 'updated_at': time.time(),
                'worker_attaches': {role['id']: {'worker_sid': 'interrupted', 'baseline_count': 0}}})
        with patch.object(team_orchestrator, 'persist_observed', lambda *a, **k: None), \
             patch.object(team_orchestrator, '_extract_latest_assistant_reply', return_value=''), \
             patch.object(team_orchestrator, 'read_raw_host_transcript', return_value={}), \
             patch.object(team_orchestrator, '_ensure_native_resume_watcher') as watcher:
            team_orchestrator.reconcile_interrupted_team_sessions(self.board)
        state = teams.get_team_session(self.sid)['state']
        self.assertEqual(state['status'], 'paused_checkpoint')
        self.assertEqual(state['checkpoint']['kind'], 'service_restart')
        self.assertEqual(state['checkpoint']['external_recovery_verify']['status'], 'ambiguous')
        watcher.assert_called_once_with(self.board, [self.sid])
        with closing(self.store()) as store:
            run = store.get_run(self.run_id)
            self.assertEqual(run.status, RunStatus.CANCELED)
            self.assertNotEqual(run.delivery_state, DeliveryState.PAUSED_NEEDS_HUMAN)
            self.assertNotEqual(store.get_node('restart-external').status, NodeStatus.PAUSED_NEEDS_HUMAN)

    def test_restart_production_stays_paused_for_external_side_effect(self):
        role = teams.active_roles(self.cfg)[0]
        teams.update_team_state(self.sid, status='running', active_role_id=role['id'],
            active_role_name=role['name'], active_role_host=role['host'], active_worker_sid='worker',
            active_harness='cli', active_roles=[{'role_id': role['id']}],
            inflight_checkpoint={'side_effect_class': 'external_side_effect', 'updated_at': time.time()})
        with patch.object(team_orchestrator, 'start_team_turn', side_effect=AssertionError('must not replay')), \
             patch.object(team_orchestrator, 'persist_observed', lambda *a, **k: None):
            team_orchestrator.reconcile_interrupted_team_sessions(self.board)
        state = teams.get_team_session(self.sid)['state']
        self.assertEqual(state['status'], 'paused_checkpoint')
        self.assertEqual(state['checkpoint']['kind'], 'recovery_human_verify')
        self.assertNotIn('auto_resume_at', state['checkpoint'])
        cp = state['checkpoint']
        self.assertRegex(cp['checkpoint_id'], r'^[0-9a-f]{12}$')
        self.assertGreater(cp['paused_at'], 0)
        for key in ('id', 'name', 'mention'):
            self.assertEqual(cp['next_role_' + key], role[key])
        for key in ('active_role_id', 'active_role_name', 'active_role_host', 'active_worker_sid', 'active_harness'):
            self.assertIsNone(state[key])
        self.assertEqual(state['active_roles'], [])
        self.assertEqual(teams.list_ledger_entries(self.sid)[-1]['role_id'], role['id'])

    def test_async_review_gates_merge_and_syncs_kernel(self):
        with closing(self.store()) as store:
            store.update_run(self.run_id, status=RunStatus.COMPLETED,
                             delivery_state=DeliveryState.VERIFIED_DELIVERABLE)
            store.add_nodes(self.run_id, [TaskNode('finished', status=NodeStatus.COMPLETED)])
        teams.update_team_state(self.sid, status='idle', last_turn_outcome='completed')
        self.assertTrue(bridge.check_auto_merge_delivery_gate(self.sid)[0])
        for status in ('running', 'queued', 'pending', 'alert'):
            teams.update_team_state(self.sid, async_review_state={'status': status})
            self.assertFalse(bridge.check_auto_merge_delivery_gate(self.sid)[0])
            # Async review is post-hoc alerting only and never prevents a completed turn from entering the deploy queue.
            self.assertEqual(worktree_handlers._classify_auto_merge_turn(self.board, self.sid)[0], 'completed')
        # ALERT is sticky until a fresh run/verified rework; CLEAN cannot clear a severe alert blindly.
        with closing(self.store()) as store:
            self.assertEqual(store.get_run(self.run_id).delivery_state, DeliveryState.BLOCKED_BY_REVIEW)
            store.update_run(self.run_id, delivery_state=DeliveryState.PREVIEW_PENDING_REVIEW,
                             status=RunStatus.COMPLETED)
        teams.update_team_state(self.sid, async_review_state={'status': 'clean', 'verdict': 'CLEAN'})
        self.assertTrue(bridge.check_auto_merge_delivery_gate(self.sid)[0])
        teams.update_team_state(self.sid, async_review_state={'status': 'clean', 'verdict': 'CLEAN',
            'findings': [{'severity': 'P1', 'resolved': False}]})
        self.assertFalse(bridge.check_auto_merge_delivery_gate(self.sid)[0])

    def test_legacy_async_unresolved_alert_blocks(self):
        teams.append_ledger_entry(self.sid, 'system', 'severe', meta={
            'kind': 'async_review_alert', 'severity': 'P0', 'status': 'open'})
        self.assertFalse(bridge.check_auto_merge_delivery_gate(self.sid)[0])

    def test_boundary_violation_corrects_completed_node_and_preserves_outputs(self):
        from tatai.core.orchestration.contracts import StepReceipt
        with closing(self.store()) as store:
            store.add_nodes(self.run_id, [
                TaskNode('completed', status=NodeStatus.COMPLETED,
                         receipt=StepReceipt('completed', outputs={'status': 'ok', 'proof': ['saved']})),
                TaskNode('dependent', deps=['completed'])])
        node = bridge.mark_node_boundary_violation(self.run_id, 'completed', ['outside.py'])
        self.assertEqual((node.status, node.receipt.status), (NodeStatus.FAILED, NodeStatus.FAILED))
        self.assertEqual(node.receipt.outputs, {'status': 'ok', 'proof': ['saved']})
        self.assertEqual(node.error, 'chunk_boundary_violation: outside.py')
        with closing(self.store()) as store:
            self.assertEqual(store.get_node('dependent').status, NodeStatus.CANCELED)
            self.assertNotEqual(store.get_run(self.run_id).delivery_state, DeliveryState.VERIFIED_DELIVERABLE)
            self.assertTrue(any(e.event_kind == 'node_boundary_violation'
                                for e in store.list_events(self.run_id)))
        self.assertIsNone(bridge.mark_node_boundary_violation('foreign', 'completed', ['bad']))
        self.assertIsNone(bridge.mark_node_boundary_violation(self.run_id, 'missing', ['bad']))
        with closing(self.store()) as store:
            store.add_nodes(self.run_id, [TaskNode('no-receipt', status=NodeStatus.COMPLETED)])
        node = bridge.mark_node_boundary_violation(self.run_id, 'no-receipt', ['x' * 400])
        self.assertEqual(node.receipt.node_id, 'no-receipt')
        self.assertEqual(node.receipt.status, NodeStatus.FAILED)
        self.assertEqual(len(node.error), len('chunk_boundary_violation: ') + 300)

    def test_worker_waiting_and_blocked_never_pause_global_run(self):
        for status, expected in [('waiting', NodeStatus.RUNNING), ('blocked', NodeStatus.BLOCKED)]:
            dispatched = self.invoke('tower_dispatch_tasks', {'tasks': [self.task()]})
            nid = dispatched['accepted_node_ids'][0]
            env = bridge.begin_step_control_session(self.sid, 'coder', is_coordinator=False, node_id=nid)
            result = self.invoke('tower_submit_result', {'status': status, 'summary': 'progress'},
                                 env['TOWER_TEAM_STEP_TOKEN'])
            self.assertTrue(result['ok'], result)
            with closing(self.store()) as store:
                self.assertEqual(store.get_node(nid).status, expected)
                self.assertNotEqual(store.get_run(self.run_id).delivery_state, DeliveryState.PAUSED_NEEDS_HUMAN)
            if status == 'waiting':
                self.assertTrue(self.invoke('tower_submit_result', {'status': 'ok', 'summary': 'done'},
                                            env['TOWER_TEAM_STEP_TOKEN'])['ok'])

    def test_external_checkpoint_with_existing_readonly_node_and_runtime_override(self):
        with closing(self.store()) as store:
            store.add_nodes(self.run_id, [TaskNode('readonly', status=NodeStatus.RUNNING)])
        result = bridge.evaluate_restart_recovery(self.sid, {'side_effect_class': 'external_side_effect'},
                                                 {'id': 'ops'})
        self.assertFalse(result['safe_to_resume'])
        self.assertIn('pause_for_human', [d['action'] for d in result['decisions']])
        # Runtime override must win over a static read-only role template.
        teams.update_team_state(self.sid, status='running', inflight_checkpoint={}, checkpoint=None,
            active_roles=[{'role_id': 'researcher', 'action_mode': 'ops',
                           'side_effect_class': 'external_side_effect'}])
        with patch.object(team_orchestrator, 'persist_observed', lambda *a, **k: None):
            team_orchestrator.reconcile_interrupted_team_sessions(self.board)
        self.assertEqual(teams.get_team_session(self.sid)['state']['checkpoint']['kind'], 'recovery_human_verify')

    def test_external_sqlite_node_without_any_checkpoint_is_paused(self):
        with closing(self.store()) as store:
            store.add_nodes(self.run_id, [TaskNode('external', status=NodeStatus.RUNNING,
                side_effect_class=SideEffectClass.EXTERNAL_SIDE_EFFECT)])
        teams.update_team_state(self.sid, status='running', inflight_checkpoint=None, checkpoint=None)
        with patch.object(team_orchestrator, 'persist_observed', lambda *a, **k: None):
            team_orchestrator.reconcile_interrupted_team_sessions(self.board)
        state = teams.get_team_session(self.sid)['state']
        self.assertEqual(state['status'], 'paused_checkpoint')
        self.assertEqual(state['checkpoint']['kind'], 'recovery_human_verify')

    def test_turn_classifier_never_blocks_completed_turn_on_async_review_gate(self):
        teams.update_team_state(self.sid, status='running')
        with patch.object(bridge, 'check_auto_merge_delivery_gate', side_effect=AssertionError('must not gate')):
            self.assertEqual(worktree_handlers._classify_auto_merge_turn(self.board, self.sid)[0], 'running')
        teams.update_team_state(self.sid, status='idle', last_turn_outcome='completed')
        with patch.object(bridge, 'check_auto_merge_delivery_gate', side_effect=AssertionError('must not gate')):
            self.assertEqual(worktree_handlers._classify_auto_merge_turn(self.board, self.sid)[0], 'completed')
            self.assertEqual(worktree_handlers._classify_auto_merge_turn(
                self.board, self.sid, check_delivery=False)[0], 'completed')

    def test_async_cancel_skip_and_human_resolution_unlock(self):
        statuses = ('cancelled', 'canceled', 'skipped', 'skipped_no_heterogeneous_host',
                    'skipped_no_company_channel', 'resolved', 'dismissed')
        for status in statuses:
            with self.subTest(status=status), closing(self.store()) as store:
                store.update_run(self.run_id, status=RunStatus.COMPLETED,
                    delivery_state=DeliveryState.PREVIEW_PENDING_REVIEW, meta={'review_tier': 'async_gated_merge'})
                if not store.get_node('finished'):
                    store.add_nodes(self.run_id, [TaskNode('finished', status=NodeStatus.COMPLETED)])
            review = {'status': status}
            if status in ('resolved', 'dismissed'):
                review['findings'] = [{'severity': 'P1'}]
            teams.update_team_state(self.sid, async_review_state=review)
            self.assertTrue(bridge.check_auto_merge_delivery_gate(self.sid)[0], status)
            with closing(self.store()) as store:
                self.assertEqual(store.get_run(self.run_id).delivery_state, DeliveryState.VERIFIED_DELIVERABLE)

    def test_resolve_alert_marks_findings_and_syncs_outside_lock(self):
        alert = {'kind': 'async_review_alert', 'alert_id': 'alert-1', 'status': 'open',
                 'severity': 'P1', 'findings': [{'severity': 'P1', 'title': 'issue'}]}
        with closing(self.store()) as store:
            store.add_nodes(self.run_id, [TaskNode('done', status=NodeStatus.COMPLETED)])
        teams.append_ledger_entry(self.sid, 'system', 'issue', meta=alert)
        teams.update_team_state(self.sid, async_review_state=dict(alert, status='alert'))
        self.assertFalse(bridge.check_auto_merge_delivery_gate(self.sid)[0])
        _, changed = teams.resolve_async_review_alert(self.sid, 'alert-1', status='dismissed')
        self.assertTrue(changed)
        findings = teams.get_team_session(self.sid)['state']['async_review_state']['findings']
        self.assertTrue(all(f['resolved'] for f in findings))
        self.assertTrue(bridge.check_auto_merge_delivery_gate(self.sid)[0])

    def test_no_scheduled_async_review_cannot_leave_preview_deadlock(self):
        with closing(self.store()) as store:
            store.add_nodes(self.run_id, [TaskNode('done', status=NodeStatus.COMPLETED)])
            store.update_run(self.run_id, status=RunStatus.COMPLETED,
                delivery_state=DeliveryState.PREVIEW_PENDING_REVIEW, meta={'review_tier': 'async_gated_merge'})
        bridge.settle_review_schedule(self.sid, {'orchestration_run_id': self.run_id})
        self.assertTrue(bridge.check_auto_merge_delivery_gate(self.sid)[0])
        teams.update_team_state(self.sid, async_review_state={'status': 'running'})
        self.assertFalse(bridge.check_auto_merge_delivery_gate(self.sid)[0])

    def test_unauthenticated_invoke_never_touches_sqlite(self):
        from tatai.web.handlers.teams import invoke_control_tool
        handler = Mock()
        handler.valid_local_tool.return_value = False
        with patch.object(bridge, '_store', side_effect=AssertionError('must not access database')):
            invoke_control_tool(handler)
        self.assertEqual(handler.send_json.call_args.args[0], 403)
        handler.read_plugin_json.assert_not_called()

    def test_worker_shell_env_no_board_secret_and_token_file_correct(self):
        self.assertEqual(self.env['TOWER_BOARD_TOKEN_FILE'], str(self.data / 'token'))
        source = Path(team_orchestrator.__file__).read_text()
        tree = ast.parse(source)
        for name in ('_launch_or_resume_claude_worker', '_launch_or_resume_antigravity_worker'):
            function = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == name)
            for call in (n for n in ast.walk(function) if isinstance(n, ast.Call)):
                for kw in call.keywords:
                    if kw.arg == 'env':
                        segment = ast.get_source_segment(source, kw.value)
                        self.assertNotIn('current_control_env', segment)
                if isinstance(call.func, ast.Attribute) and call.func.attr == 'update' and isinstance(call.func.value, ast.Name):
                    if call.func.value.id == 'env':
                        self.assertNotIn('current_control_env', ast.get_source_segment(source, call))
        with patch.object(bridge._local, 'env', {'TOWER_BOARD_TOKEN': 'secret'}, create=True):
            def mcp_launcher(*, orchestration_mcp_env):
                return orchestration_mcp_env
            self.assertEqual(bridge.call_with_control(mcp_launcher)['TOWER_BOARD_TOKEN'], 'secret')

    def test_compact_prompt_preserves_security_incremental_context_and_harness(self):
        role = dict(next(r for r in self.cfg['roles'] if r['id'] == 'lead'), permission_mode='read_only')
        state = {'enabled': True, 'is_cold_session': False}
        with patch.object(teams, 'archive_policy_harness', return_value='normalized') as normalize:
            text, _ = teams.build_worker_prompt_with_delta(self.sid, self.cfg, role, 'task',
                is_coordinator=True, harness='cli', lifecycle_state=state,
                role_mandates={'lead': '我的分工', 'coder': '编码职责'},
                manual_stop_notice='已人工停止，请遵从新指令', latest_user_instruction='最新纠偏指令',
                turn_read_only=True, design_confirm_mode=True)
        self.assertEqual(state['static_rules'], '')
        self.assertIn('最新纠偏指令', text)
        self.assertIn('已人工停止', text)
        self.assertIn('我的分工', text)
        self.assertNotIn("{'lead':", text)
        self.assertIn('主控及所有受委派角色禁止写入', text)
        self.assertIn('方案确认前禁止写入', text)
        self.assertIn('当前角色只读', text)
        self.assertIn('"harness": "normalized"', text)
        normalize.assert_called_once()
        # Antigravity must retain its full edge protocol until ACP stability is proven.
        step = ast.get_source_segment(Path(team_orchestrator.__file__).read_text(),
            next(n for n in ast.parse(Path(team_orchestrator.__file__).read_text()).body
                 if isinstance(n, ast.FunctionDef) and n.name == '_execute_role_attempt'))
        self.assertIn("host in ('codex', 'claude') and planned_harness == 'cli'", step)

    def test_compact_latest_instruction_survives_without_ledger_and_is_not_duplicated(self):
        role = next(r for r in self.cfg['roles'] if r['id'] == 'lead')
        for ledger in (None, {'items': [], 'pending_messages': []},
                       {'items': ['item'], 'pending_messages': []}):
            for latest in ('纠偏指令', '当前步骤'):
                with self.subTest(ledger=ledger, latest=latest), \
                     patch.object(teams.goal_ledger, 'get_session_ledger', return_value=ledger), \
                     patch.object(teams.goal_ledger, 'format_prompt_block', return_value=''):
                    state = {'enabled': True, 'is_cold_session': False,
                             'rules_version': teams.COMPACT_PROMPT_RULES_VERSION,
                             'visual_rules_version': teams.COMPACT_VISUAL_RULES_VERSION,
                             'last_injected_rules_version': teams.COMPACT_PROMPT_RULES_VERSION,
                             'last_injected_visual_version': teams.COMPACT_VISUAL_RULES_VERSION}
                    text, _ = teams.build_worker_prompt_with_delta(self.sid, self.cfg, role, '当前步骤',
                        is_coordinator=True, lifecycle_state=state, latest_user_instruction=latest)
                self.assertEqual(text.count(latest), 1)
                self.assertIn('当前步骤', text)
                self.assertEqual('【当轮最新用户指令（当轮子任务）】' in text, bool(ledger and ledger['items']))
                self.assertEqual(state['static_rules'], '')
                self.assertEqual(state['outer_rules_chars'], 0)

    def test_cancelled_parallel_wave_always_cleans_real_slices(self):
        self.init_git()
        cfg = self.cfg
        next(r for r in cfg['roles'] if r['id'] == 'coder')['permission_mode'] = 'write'
        cfg['orchestration_cow_enabled'] = True
        teams.enable_team_session(self.sid, cfg)
        captured = []
        original_prepare = bridge.prepare_parallel_write_slices
        def prepare(*args, **kwargs):
            plan = original_prepare(*args, **kwargs)
            captured.append(plan)
            return plan
        def worker(role, full_prompt, instruction):
            return ('<tower-delegate to="coder" slice="one" scope="a.txt">one</tower-delegate>'
                    '<tower-delegate to="coder" slice="two" scope="b.txt">two</tower-delegate>', self.sid)
        def cancel_wave(ctx, handles, run_worker, respond, **kwargs):
            for handle in handles:
                handle.future = concurrent.futures.Future()
                handle.future.cancel()
            raise InterruptedError('cancel wave')
        with patch.object(bridge, 'prepare_parallel_write_slices', side_effect=prepare), \
             patch.object(team_orchestrator, '_run_team_subtasks', side_effect=cancel_wave), \
             patch.object(team_orchestrator, 'persist_observed', lambda *a, **k: None):
            team_orchestrator.start_team_turn(self.board, self.sid, prompt='取消测试', worker_executor=worker)
            deadline = time.monotonic() + 5
            while team_orchestrator.is_team_run_active(self.sid) and time.monotonic() < deadline:
                time.sleep(0.02)
        self.assertTrue(captured)
        self.assertTrue(all(not Path(s.slice_dir).exists() for p in captured for s in p['slices']))
        self.assertTrue(all(not Path(p['slices_root']).exists() for p in captured))
        self.assertEqual(self.git('worktree', 'list', '--porcelain').count(b'worktree '), 1)

    def test_step_mapping_and_new_write_preserves_previous_review_receipt(self):
        @bridge.controlled_step
        def step(board, root_sid, team_cfg, role, root_req_id=None, scope_paths=None):
            return {'reply_meta': {'step_status': role['status']}, 'clean_reply': 'progress',
                    'changed_files': ['bounded.py'] if role.get('changed') else [], 'verdict': None}
        for status, expected in [('waiting', NodeStatus.RUNNING), ('blocked', NodeStatus.BLOCKED)]:
            rid = 'mapped-' + status
            result = step(self.board, self.sid, self.cfg,
                          {'id': 'coder', 'action_mode': 'code', 'status': status}, root_req_id=rid)
            with closing(self.store()) as store:
                run = store.get_run(result['orchestration_run_id'])
                self.assertEqual(store.list_nodes(run.run_id)[0].status, expected)
                self.assertEqual(result['orchestration_node_id'], store.list_nodes(run.run_id)[0].node_id)
                self.assertNotEqual(run.delivery_state, DeliveryState.PAUSED_NEEDS_HUMAN)
        from tatai.core.orchestration.contracts import StepReceipt
        run_id = self.sid + ':write-after-review'
        with closing(self.store()) as store:
            store.create_run(RunRecord(run_id, self.sid, meta={'async_review_bypassed': True,
                'async_review_verdict': 'CLEAN'}))
            store.add_nodes(run_id, [TaskNode('old-review', task_kind='review', status=NodeStatus.COMPLETED,
                receipt=StepReceipt(verdict='CLEAN'))])
        result = step(self.board, self.sid, self.cfg,
            {'id': 'coder', 'action_mode': 'code', 'status': 'ok', 'changed': True},
            root_req_id='write-after-review')
        with closing(self.store()) as store:
            self.assertEqual(store.get_node('old-review').receipt.verdict, 'CLEAN')
            self.assertNotIn('async_review_bypassed', store.get_run(run_id).meta)
            self.assertNotIn('async_review_verdict', store.get_run(run_id).meta)
            self.assertNotEqual(store.get_run(run_id).delivery_state, DeliveryState.PREVIEW_PENDING_REVIEW)

    def test_running_integration_observation_arms_before_delivery_gate(self):
        record = {'session_id': 'record', 'status': 'active', 'managed_by_tower': True,
                  'meta': {'bound_session_id': self.sid}, 'host': 'codex'}
        class Store:
            def get_worktree(inner, sid):
                return record
            def get_integration_job_by_turn(inner, *args):
                return None
        teams.update_team_state(self.sid, status='running')
        self.board.sessions[self.sid]['status'] = 'running'
        self.board.followups[self.sid] = {'status': 'running', 'submitted_at': time.time()}
        with patch.object(worktree_handlers, '_flush_deferred_auto_merge_arms'), \
             patch.object(worktree_handlers, '_auto_merge_enabled', return_value=True), \
             patch.object(worktree_handlers, '_session_conflict_guard', return_value=None), \
             patch.object(worktree_handlers, '_integration_turn_key', return_value='turn'), \
             patch.object(worktree_handlers, 'arm_worktree_auto_merge', return_value=None) as arm, \
             patch.object(bridge, 'check_auto_merge_delivery_gate', side_effect=AssertionError('too early')):
            self.assertFalse(worktree_handlers._observe_integration_turn(
                self.board, Store(), record, True, {}))
        arm.assert_called_once()
        self.assertNotIn('orchestration_delivery_blocker', record['meta'])

    def test_delivery_observation_clears_stale_blocker_when_gate_releases(self):
        record = {'session_id': 'record', 'status': 'active', 'managed_by_tower': True,
                  'meta': {'bound_session_id': self.sid, 'orchestration_delivery_blocker': 'old',
                           'auto_merge_armed': False}, 'host': 'codex'}
        updates = []
        class Store:
            def get_worktree(inner, sid):
                return record
            def get_integration_job_by_turn(inner, *args):
                return None
            def update_worktree_meta(inner, sid, data):
                updates.append(data)
                record['meta'].update(data)
                return record
        teams.update_team_state(self.sid, status='idle', last_turn_outcome='completed')
        with patch.object(worktree_handlers, '_flush_deferred_auto_merge_arms'), \
             patch.object(worktree_handlers, '_auto_merge_enabled', return_value=True), \
             patch.object(worktree_handlers, '_session_conflict_guard', return_value=None), \
             patch.object(worktree_handlers, '_integration_turn_key', return_value='turn'), \
             patch.object(bridge, 'check_auto_merge_delivery_gate', return_value=(True, 'ok')):
            self.assertFalse(worktree_handlers._observe_integration_turn(
                self.board, Store(), record, True, {}))
        self.assertIn({'orchestration_delivery_blocker': None}, updates)

    def test_stale_turn_and_error_async_review_never_block_delivery_gate(self):
        from tatai.core import async_code_review
        with closing(self.store()) as store:
            store.add_nodes(self.run_id, [TaskNode('done', status=NodeStatus.COMPLETED)])
            store.update_run(self.run_id, status=RunStatus.COMPLETED,
                delivery_state=DeliveryState.VERIFIED_DELIVERABLE, meta={'turn_seq': 200})
        # Stale error or running async review from an earlier turn must not block the new turn.
        for stale_status in ('error', 'running', 'queued', 'pending'):
            teams.update_team_state(self.sid, turn_start_seq=200,
                async_review_state={'job_id': 'old', 'status': stale_status, 'turn_seq': 100})
            self.assertTrue(bridge.check_auto_merge_delivery_gate(self.sid)[0], stale_status)
        # Current-turn reviewer infra error (without P0/P1 findings) unlocks preview instead of deadlocking.
        for err_status in ('error', 'failed'):
            with closing(self.store()) as store:
                store.update_run(self.run_id, status=RunStatus.COMPLETED,
                    delivery_state=DeliveryState.PREVIEW_PENDING_REVIEW,
                    meta={'turn_seq': 200, 'review_tier': 'async_gated_merge'})
            teams.update_team_state(self.sid, turn_start_seq=200,
                async_review_state={'job_id': 'cur', 'status': err_status, 'turn_seq': 200, 'error': 'exit 1'})
            self.assertTrue(bridge.check_auto_merge_delivery_gate(self.sid)[0], err_status)
            with closing(self.store()) as store:
                self.assertEqual(store.get_run(self.run_id).delivery_state, DeliveryState.VERIFIED_DELIVERABLE)
        # cancel_async_review cleans stale persisted error/running states even without an in-memory thread.
        teams.update_team_state(self.sid, async_review_state={'job_id': 'orphan', 'status': 'error', 'turn_seq': 200})
        self.assertFalse(async_code_review.cancel_async_review(self.sid, reason='superseded_by_followup'))
        self.assertEqual(teams.get_team_session(self.sid)['state']['async_review_state']['status'], 'cancelled')
        # Restart reconciliation clears orphaned running async reviews.
        teams.update_team_state(self.sid, status='idle',
            async_review_state={'job_id': 'orphan-run', 'status': 'running', 'turn_seq': 200})
        with patch.object(team_orchestrator, 'persist_observed', lambda *a, **k: None):
            team_orchestrator.reconcile_interrupted_team_sessions(self.board)
        self.assertEqual(teams.get_team_session(self.sid)['state']['async_review_state']['status'], 'cancelled')
        # Public worktree payload exposes orchestration_delivery_blocker for UI visibility.
        rec = {'session_id': self.sid, 'repo_root': str(self.workspace), 'worktree_path': str(self.workspace),
               'branch_name': 'tower/test', 'base_ref': 'tatai-v1', 'base_commit': 'abc', 'host': 'team',
               'managed_by_tower': True, 'status': 'active', 'size_bytes': 1, 'file_count': 1,
               'meta': {'orchestration_delivery_blocker': '异步审查未通过，禁止自动合回或部署'}}
        pub = worktree_handlers.public_worktree(rec, board=self.board)
        self.assertEqual(pub['orchestration_delivery_blocker'], '异步审查未通过，禁止自动合回或部署')

    def test_cleanup_nonempty_parent_is_safe_and_cancelled_future_guarded(self):
        self.init_git()
        plan = bridge.prepare_parallel_write_slices(str(self.workspace), [1, 2])
        sentinel = Path(plan['slices_root']) / 'unrelated'
        sentinel.write_text('keep')
        bridge.finalize_parallel_write_slices(plan, apply=False)
        self.assertEqual(sentinel.read_text(), 'keep')
        self.assertTrue(all(not Path(s.slice_dir).exists() for s in plan['slices']))
        sentinel.unlink()
        Path(plan['slices_root']).rmdir()
        source = Path(team_orchestrator.__file__).read_text()
        self.assertIn('h.future.done() and not h.future.cancelled()', source)
        self.assertIn('h.future.exception() is None', source)

    def test_p0_1_task_boundary_isolation_continue_and_explicit_fresh(self):
        coder = next(r for r in self.cfg['roles'] if r['id'] == 'coder')
        worker_seq = [0]

        def worker(role, full_prompt, instruction):
            worker_seq[0] += 1
            return 'done ' + instruction, 'coder-ws-' + str(worker_seq[0])

        with patch.object(team_orchestrator, 'persist_observed', lambda *a, **k: None):
            # Turn 1 initial step: creates worker-1 at cursor_seq >= 1
            r1 = team_orchestrator._execute_role_attempt(
                self.board, self.sid, self.cfg, coder, 'task-1',
                worker_executor=worker, turn_start_seq=1, stop_event=threading.Event(),
            )
            w1 = r1['worker_sid']
            self.board.sessions[w1] = dict(session_id=w1, provider=coder['host'], status='completed',
                                           cwd=str(self.workspace), updated_at=time.time())
            teams.bind_worker_session(self.sid, coder['id'], w1, coder['host'], cursor_seq=5)

            # Same turn (turn_start_seq=5 <= cursor_seq=5): warm reuse
            r_same = team_orchestrator._execute_role_attempt(
                self.board, self.sid, self.cfg, coder, 'task-1-rework',
                worker_executor=worker, turn_start_seq=5, stop_event=threading.Event(),
            )
            self.assertFalse(r_same['reply_meta'].get('session_rotated'))

            # Cross turn (turn_start_seq=10 > cursor_seq=5): auto task isolation rotates worker
            teams.bind_worker_session(self.sid, coder['id'], w1, coder['host'], cursor_seq=5)
            r_cross = team_orchestrator._execute_role_attempt(
                self.board, self.sid, self.cfg, coder, 'task-2',
                worker_executor=worker, turn_start_seq=10, stop_event=threading.Event(),
            )
            self.assertTrue(r_cross['reply_meta'].get('session_rotated'))
            self.assertEqual(r_cross['reply_meta'].get('rotation_reason'), 'new_turn_task_isolation')

            # Cross turn with explicit session_mode='continue': reuses existing worker
            teams.bind_worker_session(self.sid, coder['id'], w1, coder['host'], cursor_seq=5)
            r_cont = team_orchestrator._execute_role_attempt(
                self.board, self.sid, self.cfg, coder, 'task-2-continue',
                worker_executor=worker, turn_start_seq=10, session_mode='continue',
                stop_event=threading.Event(),
            )
            self.assertFalse(r_cont['reply_meta'].get('session_rotated'))

            # Healthy worker with explicit session_mode='fresh': rotates unconditionally
            teams.bind_worker_session(self.sid, coder['id'], w1, coder['host'], cursor_seq=10)
            r_fresh = team_orchestrator._execute_role_attempt(
                self.board, self.sid, self.cfg, coder, 'task-2-fresh',
                worker_executor=worker, turn_start_seq=10, session_mode='fresh',
                stop_event=threading.Event(),
            )
            self.assertTrue(r_fresh['reply_meta'].get('session_rotated'))
            self.assertEqual(r_fresh['reply_meta'].get('rotation_reason'), 'delegate_fresh')

    def test_p0_1_escalation_lossless_handoff_and_cross_session_denied(self):
        cfg = teams.tiered_dev_preset()
        cfg['single_agent_default_entry'] = False
        cfg['final_gate']['enabled'] = False
        cfg['auto_chain'] = False
        teams.enable_team_session(self.sid, cfg)
        long_draft = 'FULL_UNTRUNCATED_SPEC_' + ('X' * 2500) + '_TAIL_MARKER'
        captured_prompts = []

        def worker(role, full_prompt, instruction):
            if role['id'] == '2-2':
                return (
                    f'<tower-spec>{long_draft}</tower-spec>'
                    '<tower-delegate to="3-1" escalate="true">需要架构师接管</tower-delegate>',
                    'ws-2-2',
                )
            captured_prompts.append(instruction)
            return '架构师已接管完成', self.sid

        with patch.object(team_orchestrator, 'persist_observed', lambda *a, **k: None):
            team_orchestrator.start_team_turn(self.board, self.sid, prompt='升级验证', worker_executor=worker)
            deadline = time.monotonic() + 5
            while team_orchestrator.is_team_run_active(self.sid) and time.monotonic() < deadline:
                time.sleep(0.02)
        self.assertTrue(captured_prompts)
        self.assertIn('tower_read_context', captured_prompts[0])
        handoffs = [e for e in teams.list_ledger_entries(self.sid)
                    if e['entry_kind'] == 'handoff' and (e.get('meta') or {}).get('handoff_id')]
        self.assertTrue(handoffs)
        handoff_id = handoffs[-1]['meta']['handoff_id']

        # Read back full untruncated pack via MCP tower_read_context
        read_res = self.invoke('tower_read_context', {'kind': 'handoff', 'handoff_id': handoff_id})
        self.assertTrue(read_res['ok'], read_res)
        self.assertIn('TAIL_MARKER', read_res['handoff']['raw_reply'])
        self.assertEqual(read_res['handoff']['spec_text'], long_draft)

        # Cross-session access must be rejected with PermissionError
        other_sid = 'aabb0000-0000-4000-8000-000000000099'
        other_env = bridge.begin_step_control_session(other_sid, 'lead', is_coordinator=True)
        with self.assertRaises(PermissionError):
            bridge.invoke_control(other_env['TOWER_TEAM_STEP_TOKEN'], 'tower_read_context',
                                  {'kind': 'handoff', 'handoff_id': handoff_id})

    def test_p0_1_blackboard_update_and_lifecycle_zero_duplicate_injection(self):
        # Worker cannot update blackboard
        w_env = bridge.begin_step_control_session(self.sid, 'coder', is_coordinator=False)
        denied = bridge.invoke_control(w_env['TOWER_TEAM_STEP_TOKEN'], 'tower_update_blackboard',
                                       {'goals': ['unauthorized']})
        self.assertFalse(denied['ok'])
        self.assertEqual(denied['error'], 'permission_denied')

        # Coordinator updates blackboard v1
        up1 = self.invoke('tower_update_blackboard', {'goals': ['实现 P0-1 白板'], 'constraints': ['零回归']})
        self.assertTrue(up1['ok'], up1)
        self.assertEqual(up1['version'], 1)

        coder = next(r for r in self.cfg['roles'] if r['id'] == 'coder')
        state = dict(enabled=True, is_cold_session=True, compaction_count=0,
                     last_injected_compaction_count=0, last_injected_blackboard_version=0)
        p1, _ = teams.build_worker_prompt_with_delta(self.sid, self.cfg, coder, 'step1', lifecycle_state=state)
        self.assertIn('实现 P0-1 白板', p1)
        self.assertTrue(state['blackboard_injected'])
        self.assertEqual(state['last_injected_blackboard_version'], 1)

        # Hot step with unchanged blackboard version -> zero duplicate injection
        state['is_cold_session'] = False
        p2, _ = teams.build_worker_prompt_with_delta(self.sid, self.cfg, coder, 'step2', lifecycle_state=state)
        self.assertNotIn('实现 P0-1 白板', p2)
        self.assertFalse(state['blackboard_injected'])

        # Blackboard updated to v2 -> injected on next hot step
        up2 = self.invoke('tower_update_blackboard', {'decisions': ['采用覆盖白板']})
        self.assertEqual(up2['version'], 2)
        p3, _ = teams.build_worker_prompt_with_delta(self.sid, self.cfg, coder, 'step3', lifecycle_state=state)
        self.assertIn('采用覆盖白板', p3)
        self.assertTrue(state['blackboard_injected'])
        self.assertEqual(state['last_injected_blackboard_version'], 2)

    def test_p0_2_streaming_dag_dependency_and_node_telemetry(self):
        cfg = dict(self.cfg, auto_chain=False, orchestration_control_enabled=True)
        teams.enable_team_session(self.sid, cfg)
        events = []
        ev_lock = threading.Lock()
        lead_calls = [0]

        def worker(role, full_prompt, instruction):
            if role['id'] == 'lead':
                lead_calls[0] += 1
                if lead_calls[0] == 1:
                    return (
                        '<tower-delegate to="coder" slice="fast_a">fast_a</tower-delegate>'
                        '<tower-delegate to="coder" slice="slow_b">slow_b</tower-delegate>'
                        '<tower-delegate to="coder" slice="after_fast" depends_on="fast_a">after_fast</tower-delegate>',
                        self.sid,
                    )
                return 'DAG 全部完成', self.sid
            if 'slow_b' in instruction:
                time.sleep(0.25)
                with ev_lock:
                    events.append('slow_b_done')
                return 'slow_b ok', 'ws-slow'
            if 'fast_a' in instruction:
                time.sleep(0.02)
                with ev_lock:
                    events.append('fast_a_done')
                return 'fast_a ok', 'ws-fast'
            with ev_lock:
                events.append('after_fast_done')
            return 'after_fast ok', 'ws-after'

        with patch.object(team_orchestrator, 'persist_observed', lambda *a, **k: None):
            team_orchestrator.start_team_turn(self.board, self.sid, prompt='DAG流式执行', worker_executor=worker)
            deadline = time.monotonic() + 5
            while team_orchestrator.is_team_run_active(self.sid) and time.monotonic() < deadline:
                time.sleep(0.02)
        self.assertFalse(team_orchestrator.is_team_run_active(self.sid))
        # Streaming proof: after_fast finishes BEFORE slow_b finishes
        self.assertEqual(events, ['fast_a_done', 'after_fast_done', 'slow_b_done'])

        # Verify orch_nodes telemetry persistence
        with closing(self.store()) as store:
            runs = store._db.execute('SELECT run_id FROM orch_runs WHERE root_session_id=?', (self.sid,)).fetchall()
            all_nodes = [n for r in runs for n in store.list_nodes(r['run_id'])]
            completed_nodes = [n for n in all_nodes if n.status == NodeStatus.COMPLETED and n.started_at > 0]
            self.assertGreaterEqual(len(completed_nodes), 3)
            self.assertTrue(all(n.finished_at >= n.started_at and n.duration_ms >= 0 for n in completed_nodes))
            self.assertTrue(any(n.host for n in completed_nodes))

    def test_p0_2_dag_code_to_review_preserves_clean_verdict_and_nonblocking_fast_path(self):
        cfg = dict(self.cfg, auto_chain=False)
        teams.enable_team_session(self.sid, cfg)
        events = []
        ev_lock = threading.Lock()
        lead_calls = [0]

        def worker(role, full_prompt, instruction):
            if role['id'] == 'lead':
                lead_calls[0] += 1
                if lead_calls[0] == 1:
                    return (
                        '<tower-delegate to="coder" slice="code_fast">code_fast</tower-delegate>'
                        '<tower-delegate to="coder" slice="slow_other">slow_other</tower-delegate>'
                        '<tower-delegate to="reviewer" slice="rev_fast" depends_on="code_fast">rev_fast</tower-delegate>',
                        self.sid,
                    )
                return '审查与开发均已完成', self.sid
            if 'slow_other' in instruction:
                time.sleep(0.25)
                with ev_lock:
                    events.append('slow_other_done')
                return 'slow_other ok', 'ws-slow-other'
            if 'code_fast' in instruction:
                time.sleep(0.02)
                with ev_lock:
                    events.append('code_fast_done')
                return 'code_fast ok', 'ws-code-fast'
            with ev_lock:
                events.append('rev_fast_done')
            return '审查通过。\n<tower-verdict>PASS</tower-verdict>', 'ws-rev-fast'

        with patch.object(team_orchestrator, 'persist_observed', lambda *a, **k: None):
            team_orchestrator.start_team_turn(self.board, self.sid, prompt='代码到审查DAG', worker_executor=worker)
            deadline = time.monotonic() + 5
            while team_orchestrator.is_team_run_active(self.sid) and time.monotonic() < deadline:
                time.sleep(0.02)
        self.assertFalse(team_orchestrator.is_team_run_active(self.sid))
        self.assertEqual(events, ['code_fast_done', 'rev_fast_done', 'slow_other_done'])
        with closing(self.store()) as store:
            runs = store._db.execute('SELECT run_id FROM orch_runs WHERE root_session_id=?', (self.sid,)).fetchall()
            review_nodes = [
                n for r in runs for n in store.list_nodes(r['run_id'])
                if n.role_id == 'reviewer' and n.status == NodeStatus.COMPLETED
            ]
            self.assertTrue(review_nodes)
            self.assertIsNotNone(review_nodes[-1].receipt)
            self.assertEqual(review_nodes[-1].receipt.verdict, 'CLEAN')
            self.assertGreater(review_nodes[-1].started_at, 0)
            self.assertGreaterEqual(review_nodes[-1].finished_at, review_nodes[-1].started_at)


class ChunkAccountingTests(unittest.TestCase):
    def test_steward_receipt_roundtrip_and_default_coordinator_denial(self):
        from tatai.core.orchestration import desktop_auth
        with tempfile.TemporaryDirectory() as tmp, patch.object(paths, 'DATA_DIR', Path(tmp)):
            with closing(OrchestrationStore(Path(tmp) / 'orchestration.sqlite3')) as store:
                store.create_run(RunRecord('r', 'root', coordinator_role='lead'))
                store.add_nodes('r', [TaskNode('lead-node', role_id='lead', status=NodeStatus.RUNNING)])
            for allowed in (False, True):
                env = bridge.begin_step_control_session('root', 'lead', is_coordinator=True,
                    node_id='lead-node', run_id='r', allow_submit_result=allowed)
                self.assertEqual(env['TOWER_TEAM_ALLOW_SUBMIT_RESULT'], '1' if allowed else '0')
                args = dict(status='ok', summary='done', verification=dict(command='legacy', exit_code=0),
                            verifications=[dict(command='test a', exit_code=0), dict(command='test b', exit_code=0)])
                result = bridge.invoke_control(env['TOWER_TEAM_STEP_TOKEN'], 'tower_submit_result', args)
                self.assertEqual(result['ok'], allowed)
                intents = bridge.finish_step_control_session(env['TOWER_TEAM_STEP_TOKEN'], 'r')
                if allowed:
                    out = bridge.project_control_intents(intents, dict(roles=[]))
                    self.assertEqual(out['structured_step_status'], 'ok')
                    self.assertEqual(out['structured_verifications'],
                                     [args['verifications'][0], args['verifications'][1], args['verification']])
                self.assertFalse(desktop_auth.mint_call_ticket('root', action='submit_result')[0])

    def test_controlled_step_grants_only_active_dynamic_steward(self):
        from types import SimpleNamespace
        from tatai.core.orchestration import desktop_auth
        with tempfile.TemporaryDirectory() as tmp, patch.object(paths, 'DATA_DIR', Path(tmp)):
            board = SimpleNamespace(sessions={})
            role = dict(id='lead', can_delegate=True, action_mode='code', _orch_node_id='child',
                        _orch_parent_node_id='parent', _orch_run_id='r')
            with closing(OrchestrationStore(Path(tmp) / 'orchestration.sqlite3')) as store:
                store.create_run(RunRecord('r', 'root', coordinator_role='lead'))
                store.add_nodes('r', [TaskNode('parent', role_id='lead', status=NodeStatus.RUNNING)])
            observed = []
            @bridge.controlled_step
            def run(board, root_sid, team_cfg, role, dynamic_controller=False):
                env = bridge.current_control_env()
                observed.append(env['TOWER_TEAM_ALLOW_SUBMIT_RESULT'])
                allowed = env['TOWER_TEAM_ALLOW_SUBMIT_RESULT'] == '1' or env['TOWER_TEAM_IS_COORDINATOR'] == '0'
                result = bridge.invoke_control(env['TOWER_TEAM_STEP_TOKEN'], 'tower_submit_result',
                    dict(status='ok', summary='done', verifications=[dict(command='test', exit_code=0)]))
                self.assertEqual(result['ok'], allowed)
                return dict(clean_reply='done', reply_meta={})
            with patch.object(teams, 'get_team_session', return_value=dict(state={})), \
                    patch.object(teams, 'is_execution_steward_role', return_value=True), \
                    patch.object(teams, 'coordinator_role_id', return_value='lead'), \
                    patch.object(teams, 'entry_role_id', return_value='lead'):
                for index, (mode, dynamic, expected) in enumerate(
                        [('dynamic', True, '1'), ('dynamic', False, '0'), ('pipeline', True, '0')]):
                    step_role = dict(role, _orch_node_id='child' + str(index))
                    run(board, 'root', dict(mode=mode), step_role, dynamic_controller=dynamic)
                    self.assertEqual(observed[-1], expected)
                    with closing(OrchestrationStore(Path(tmp) / 'orchestration.sqlite3')) as store:
                        self.assertEqual(store.get_node(step_role['_orch_node_id']).parent_node_id, 'parent')
                self.assertFalse(desktop_auth.mint_call_ticket('root', action='submit_result')[0])

    def test_parent_link_is_same_run_and_immutable(self):
        with closing(OrchestrationStore(':memory:')) as store:
            store.create_run(RunRecord('r', 'root'))
            store.create_run(RunRecord('other', 'root'))
            store.add_nodes('r', [TaskNode('parent')])
            store.add_nodes('other', [TaskNode('foreign')])
            for parent, expected in [('parent', 'parent'), ('foreign', None), ('missing', None)]:
                _, node = store.prepare_step_node('root', 'r', role_id='worker', parent_node_id=parent)
                self.assertEqual(store.get_node(node).parent_node_id, expected)
            store.prepare_step_node('root', 'r', requested_node_id=node, parent_node_id='parent')
            self.assertIsNone(store.get_node(node).parent_node_id)

    def test_dag_parent_has_no_duplicate_leaf_telemetry(self):
        from tatai.core.orchestration import dag_executor, state_machine
        with closing(OrchestrationStore(':memory:')) as store:
            store.create_run(RunRecord('r', 'root'))
            store.add_nodes('r', [TaskNode('parent', status=NodeStatus.RUNNING),
                                 TaskNode('leaf', parent_node_id='parent', status=NodeStatus.COMPLETED,
                                          duration_ms=100, input_tokens=20, cached_input_tokens=10, output_tokens=5)])
            for _ in range(2):
                dag_executor._settle_node(store, 'parent', dict(clean_reply='done',
                    reply_meta=dict(usage=dict(input_tokens=20, cached_input_tokens=10, output_tokens=5))), 1, 2)
            parent = store.get_node('parent')
            self.assertEqual(parent.status, NodeStatus.COMPLETED)
            self.assertEqual((parent.duration_ms, parent.input_tokens,
                              parent.cached_input_tokens, parent.output_tokens), (0, 0, 0, 0))
            self.assertEqual(sum(n.input_tokens for n in store.list_nodes('r')), 20)
            # A non-container execution still owns its telemetry.
            dag_executor._settle_node(store, 'leaf', dict(clean_reply='done'), 1, 2)
            self.assertEqual(store.get_node('leaf').input_tokens, 20)

    def test_non_dag_parent_settles_without_telemetry(self):
        with tempfile.TemporaryDirectory() as tmp, closing(OrchestrationStore(
                Path(tmp) / 'orchestration.sqlite3')) as store:
            store.create_run(RunRecord('r', 'root'))
            store.create_run(RunRecord('other', 'root'))
            store.add_nodes('r', [TaskNode('parent', status=NodeStatus.RUNNING),
                                 TaskNode('leaf', parent_node_id='parent', status=NodeStatus.COMPLETED,
                                          duration_ms=100, input_tokens=20, output_tokens=5)])
            self.assertIsNone(bridge.settle_parent_chunk_node('other', 'parent', status='completed', data_dir=tmp))
            result = bridge.settle_parent_chunk_node('r', 'parent', status='completed',
                                                     summary='done', data_dir=tmp)
            self.assertEqual(result.receipt.summary, 'done')
            self.assertGreater(result.finished_at, 0)
            self.assertEqual(result.duration_ms, 0)
            self.assertEqual(result.input_tokens, 0)
            self.assertEqual(store.get_run('r').status, RunStatus.COMPLETED)

    def test_failed_attempt_only_resolves_through_its_parent_or_later_sibling(self):
        from tatai.core.orchestration.state_machine import _unresolved_failures as failures
        parent = TaskNode('parent', status=NodeStatus.RUNNING)
        failed = TaskNode('bad', parent_node_id='parent', status=NodeStatus.FAILED)
        good = TaskNode('good', parent_node_id='parent', status=NodeStatus.COMPLETED)
        unrelated = TaskNode('unrelated', parent_node_id='other', status=NodeStatus.COMPLETED)
        self.assertEqual(failures([parent, failed, good]), [])
        self.assertEqual(failures([parent, failed, unrelated]), [failed])
        self.assertEqual(failures([parent, good, failed]), [failed])
        parent.status = NodeStatus.COMPLETED
        self.assertEqual(failures([parent, failed]), [])


if __name__ == '__main__':
    unittest.main()
