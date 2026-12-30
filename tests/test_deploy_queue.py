"""First-principles serial deploy queue tests: direct enqueue, coalescing, failure isolation, and restart self-healing."""
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from tatai import paths
from tatai.core import deploy_queue, teams, worktree, worktree_integrator
from tatai.storage.stores import WorktreeStore
from tatai.web.handlers import worktree as worktree_handlers


class SerialDeployQueueTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='tower-deploy-queue-')
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name).resolve()
        self.data = root / 'data'
        self.data.mkdir()
        self.repo = root / 'repo'
        self.repo.mkdir()
        self._init_repo()
        self.patch = patch.object(paths, 'DATA_DIR', self.data)
        self.patch.start()
        self.addCleanup(self.patch.stop)
        teams._invalidate_cache()
        self.store = WorktreeStore(self.data)
        self.board = SimpleNamespace(
            lock=threading.RLock(), worktree_store=self.store, sessions={}, followups={},
            pending_cli_followups={}, excluded_sessions=set(), rollout_paths={},
            archived_sessions={}, read_markers={}, antigravity_transcripts={},
            claude_transcripts={}, bump_event_seq=Mock(),
        )
        self.store.set_settings({'sync_remote_before_deploy': False})

    def _git(self, cwd, *args):
        return subprocess.run(
            ['git', *args], cwd=str(cwd), check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        ).stdout.strip()

    def _init_repo(self):
        self._git(self.repo, 'init', '-b', 'main')
        self._git(self.repo, 'config', 'user.email', 'test@tower.local')
        self._git(self.repo, 'config', 'user.name', 'Tower Test')
        (self.repo / 'base.txt').write_text('base\n')
        self._git(self.repo, 'add', 'base.txt')
        self._git(self.repo, 'commit', '-m', 'init')

    def _make_worktree_session(self, sid, filename, content, *, armed=True, internal=False):
        branch = f'tower/{sid[:8]}'
        wt_path = Path(self.temp.name).resolve() / f'wt-{sid[:8]}'
        self._git(self.repo, 'worktree', 'add', '-b', branch, str(wt_path), 'main')
        (wt_path / filename).write_text(content)
        self._git(wt_path, 'add', filename)
        self._git(wt_path, 'commit', '-m', f'feat: {filename}')
        head = self._git(wt_path, 'rev-parse', 'HEAD')
        base = self._git(self.repo, 'rev-parse', 'main')
        rec = self.store.create_worktree(
            sid,
            repo_root=str(self.repo),
            worktree_path=str(wt_path),
            branch_name=branch,
            base_ref='main',
            base_commit=base,
            host='team',
            managed_by_tower=True,
            status='active',
            meta={
                'bound_session_id': sid,
                'default_target_branch': 'main',
                'auto_merge_on_complete': True,
                'auto_deploy_after_merge': True,
                'auto_merge_armed': armed,
                'auto_merge_armed_at': time.time() - 5 if armed else None,
                'auto_merge_internal': internal,
                'auto_deploy_armed': armed,
                'auto_merge_request_id': f'req-{sid[:8]}',
            },
        )
        self.board.sessions[sid] = {
            'session_id': sid, 'provider': 'codex', 'status': 'completed',
            'is_team_root': True,
            'cwd': str(wt_path), 'title': f'Session {sid[:8]}',
            'observed_by_board': True, 'updated_at': time.time(),
        }
        return rec, head

    def test_stale_handoff_launch_id_never_blocks_integration_in_progress(self):
        records = [
            {'session_id': 's1', 'meta': {'deploy_handoff': {'state': 'blocked', 'launch_id': 'stale-1'}}},
            {'session_id': 's2', 'meta': {'deploy_handoff': {'state': 'completed', 'launch_id': 'stale-2'}}},
        ]
        self.assertFalse(deploy_queue.has_active_handoff_launch(records))
        self.assertFalse(worktree_integrator._integration_in_progress(self.board, self.store, str(self.repo), records))
        records.append({'session_id': 's3', 'meta': {'deploy_handoff': {'state': 'started', 'launch_id': 'live-3'}}})
        self.assertTrue(deploy_queue.has_active_handoff_launch(records))

    def test_ensure_completed_turn_armed_recovers_unarmed_deploy_tags(self):
        sid = '11111111-1111-4111-8111-111111111111'
        rec, _ = self._make_worktree_session(sid, 'a.py', 'x = 1\n', armed=False, internal=False)
        cfg = teams.daily_dev_preset()
        teams.enable_team_session(sid, cfg)
        teams.update_team_state(sid, status='idle', last_turn_outcome='completed',
                                async_review_state={'status': 'running'})
        teams.append_ledger_entry(
            sid, 'role_reply', '已完成改动，交由主干部署。', role_id='lead',
            meta={'is_coordinator': True, '_worktree_deploy_control': '<tower-deploy-after-merge>部署</tower-deploy-after-merge>'},
        )
        self.assertTrue(deploy_queue.ensure_completed_turn_armed(self.board, sid, request_id='req-11111111',
                                                                 record=rec, store=self.store))
        updated = self.store.get_worktree(sid)['meta']
        self.assertTrue(updated['auto_merge_armed'])
        self.assertFalse(updated['auto_merge_internal'])
        self.assertTrue(updated['auto_deploy_armed'])
        # Async review running must never prevent _observe_integration_turn from enqueueing the merge+deploy job.
        self.assertTrue(worktree_handlers._observe_integration_turn(self.board, self.store, self.store.get_worktree(sid), True, {}))
        job = self.store.get_latest_integration_job(sid)
        self.assertIsNotNone(job)
        self.assertEqual(job['state'], 'queued')
        self.assertTrue(job['deploy_requested'])

    def test_current_turn_does_not_use_previous_settled_request_key(self):
        sid = '11111111-1111-4111-8111-111111111111'
        rec, head = self._make_worktree_session(sid, 'second.txt', 'second', armed=False)
        self.store.create_integration_job(
            'old-job', repo_root=str(self.repo), worktree_session_id=sid, bound_session_id=sid,
            turn_key='request:req-11111111', branch_name=rec['branch_name'], target_branch='main',
            head_commit=head, state='deployed',
        )
        anchor = time.time() + 1
        self.board.sessions[sid]['turn_started_at'] = anchor
        self.board.followups[sid] = {'submitted_at': anchor, 'client_request_id': 'second'}
        with patch.object(worktree_handlers, '_latest_worktree_reply', return_value=(
                '<tower-deploy-after-merge continue="true">部署</tower-deploy-after-merge>', None)):
            self.assertTrue(deploy_queue.ensure_completed_turn_armed(self.board, sid, record=rec))
        meta = self.store.get_worktree(sid)['meta']
        self.assertEqual(meta['auto_merge_request_id'], 'second')
        self.assertEqual(meta['auto_merge_armed_at'], anchor - 0.001)
        self.assertIsNone(meta['auto_merge_turn_key'])
        # A native new turn without a request ID must explicitly clear the stale ID.
        rec = self.store.update_worktree_meta(sid, {'auto_merge_armed': False})
        self.board.followups.clear()
        with patch.object(worktree_handlers, '_read_agent_delivery_decision', return_value={'action': 'merge'}):
            self.assertTrue(deploy_queue.ensure_completed_turn_armed(self.board, sid, record=rec))
        self.assertIsNone(self.store.get_worktree(sid)['meta']['auto_merge_request_id'])

    def test_internal_readonly_and_conflict_turns_never_arm(self):
        sid = '11111111-1111-4111-8111-111111111111'
        rec, _ = self._make_worktree_session(sid, 'internal.txt', 'internal', armed=False)
        for meta, task, followup in (
            ({'auto_merge_internal': True}, {}, {}),
            ({'integration_conflict_job': 'job'}, {}, {}),
            ({}, {'main_readonly': True}, {}),
            ({}, {}, {'workflow_read_only': True}),
            ({}, {}, {'internal_worktree_task': 'post_deploy_report'}),
            ({}, {}, {'internal_worktree_task': 'resolve_conflict'}),
            ({}, {}, {'internal_worktree_task': 'deploy_restart_resume'}),
        ):
            with self.subTest(meta=meta, task=task, followup=followup):
                record = {**rec, 'meta': {**rec['meta'], **meta}}
                self.board.sessions[sid] = {'session_id': sid, **task}
                self.board.followups[sid] = followup
                with patch.object(worktree_handlers, '_read_agent_delivery_decision') as read:
                    self.assertFalse(deploy_queue.ensure_completed_turn_armed(self.board, sid, record=record))
                read.assert_not_called()
        self.assertFalse(deploy_queue.ensure_completed_turn_armed(self.board, 'other', record=rec))

    def test_worktree_continuations_can_recover_explicit_delivery_arm(self):
        sid = '11111111-1111-4111-8111-111111111111'
        rec, _ = self._make_worktree_session(sid, 'continue.txt', 'continue', armed=False)
        for kind in ('post_deploy_continue', 'deploy_handoff_rejected'):
            for action in ('deploy', 'merge'):
                with self.subTest(kind=kind, action=action):
                    rec = self.store.update_worktree_meta(sid, {'auto_merge_armed': False})
                    self.board.followups[sid] = {'internal_worktree_task': kind,
                                                'client_request_id': kind, 'submitted_at': time.time()}
                    with patch.object(worktree_handlers, '_read_agent_delivery_decision',
                                      return_value={'action': action}):
                        self.assertTrue(deploy_queue.ensure_completed_turn_armed(self.board, sid, record=rec))
                    meta = self.store.get_worktree(sid)['meta']
                    self.assertTrue(meta['auto_merge_armed'])
                    self.assertFalse(meta['auto_merge_internal'])
                    self.assertEqual(meta['auto_merge_request_id'], kind)
                    self.assertEqual(meta['auto_deploy_armed'], action == 'deploy')

    def test_failed_batch_releases_lock_and_coalesces_subsequent_sessions_into_one_batch(self):
        sid_a = 'aaaa1111-1111-4111-8111-111111111111'
        sid_b = 'bbbb2222-2222-4222-8222-222222222222'
        sid_c = 'cccc3333-3333-4333-8333-333333333333'
        rec_a, head_a = self._make_worktree_session(sid_a, 'a.txt', 'a\n')
        rec_b, head_b = self._make_worktree_session(sid_b, 'b.txt', 'b\n')
        rec_c, head_c = self._make_worktree_session(sid_c, 'c.txt', 'c\n')

        # Merge A into main and simulate a failed deploy batch A.
        self._git(self.repo, 'merge', '--no-edit', rec_a['branch_name'])
        merged_a = self._git(self.repo, 'rev-parse', 'HEAD')
        self.store.create_integration_job(
            'job-a', repo_root=str(self.repo), worktree_session_id=sid_a, bound_session_id=sid_a,
            turn_key='req-a', branch_name=rec_a['branch_name'], target_branch='main',
            head_commit=head_a, merged_commit=merged_a, state='merged', deploy_requested=True,
            deploy_summary='deploy A', meta={'deploy_request': {'requested': True, 'source': 'agent_handoff'}},
        )
        claimed_a = worktree_integrator._claim_batch(self.board, self.store, str(self.repo), self.store.list_worktrees())
        self.assertIsNotNone(claimed_a)
        batch_a, _ = claimed_a
        # While batch A holds the exclusive lock, B & C merge to main and cannot start a concurrent batch.
        self._git(self.repo, 'merge', '--no-edit', rec_b['branch_name'])
        merged_b = self._git(self.repo, 'rev-parse', 'HEAD')
        self._git(self.repo, 'merge', '--no-edit', rec_c['branch_name'])
        merged_c = self._git(self.repo, 'rev-parse', 'HEAD')
        for jid, sid, rec, head, merged in (
            ('job-b', sid_b, rec_b, head_b, merged_b),
            ('job-c', sid_c, rec_c, head_c, merged_c),
        ):
            self.store.create_integration_job(
                jid, repo_root=str(self.repo), worktree_session_id=sid, bound_session_id=sid,
                turn_key='req-' + jid, branch_name=rec['branch_name'], target_branch='main',
                head_commit=head, merged_commit=merged, state='merged', deploy_requested=True,
                deploy_summary='deploy ' + jid, meta={'deploy_request': {'requested': True, 'source': 'agent_handoff'}},
            )
        self.assertIsNone(worktree_integrator._claim_batch(self.board, self.store, str(self.repo), self.store.list_worktrees()))
        # Batch A fails -> lock immediately releases, and B + C coalesce into ONE new deploy batch!
        worktree_integrator._finish(self.board, str(self.repo), batch_a['batch_id'], error='部署脚本退出码 1')
        self.assertIsNone(self.store.get_repo_lease(str(self.repo)))
        claimed_bc = worktree_integrator._claim_batch(self.board, self.store, str(self.repo), self.store.list_worktrees())
        self.assertIsNotNone(claimed_bc)
        batch_bc, _ = claimed_bc
        self.assertEqual({s['session_id'] for s in batch_bc['sources']}, {sid_b, sid_c})
        self.assertEqual(batch_bc['target_commit'], merged_c)
        view = deploy_queue.project_serial_queue_status(self.store, str(self.repo))
        self.assertTrue(view['lock_held'])
        self.assertEqual(view['running']['batch_id'], batch_bc['batch_id'])
        self.assertEqual(view['running']['source_count'], 2)

    def test_restart_requeues_pre_execution_queued_batch_instead_of_losing_it(self):
        sid = 'dddd4444-4444-4444-8444-444444444444'
        rec, head = self._make_worktree_session(sid, 'd.txt', 'd\n')
        self._git(self.repo, 'merge', '--no-edit', rec['branch_name'])
        merged = self._git(self.repo, 'rev-parse', 'HEAD')
        self.store.create_integration_job(
            'job-d', repo_root=str(self.repo), worktree_session_id=sid, bound_session_id=sid,
            turn_key='req-d', branch_name=rec['branch_name'], target_branch='main',
            head_commit=head, merged_commit=merged, state='merged', deploy_requested=True,
            deploy_summary='deploy D', meta={'deploy_request': {'requested': True, 'source': 'agent_handoff'}},
        )
        batch, _ = worktree_integrator._claim_batch(self.board, self.store, str(self.repo), self.store.list_worktrees())
        self.assertEqual(batch['state'], 'queued')
        # Simulate service restart before deploy script or deploy session started (runtime cleared).
        worktree_integrator._runtime(self.board).clear()
        worktree_integrator.reconcile_deployments(self.board, restarting=True)
        row = self.store.get_repo_integrator(str(self.repo))
        self.assertIsNone(row['active_batch_id'])
        self.assertEqual(row['status'], 'idle')
        self.assertIsNone(self.store.get_repo_lease(str(self.repo)))
        # Next dispatch cleanly picks up the source without needing manual retry!
        reclaimed = worktree_integrator._claim_batch(self.board, self.store, str(self.repo), self.store.list_worktrees())
        self.assertIsNotNone(reclaimed)
        self.assertEqual([s['session_id'] for s in reclaimed[0]['sources']], [sid])

    def test_restart_decision_policy_matrix(self):
        self.assertEqual(deploy_queue.reconcile_restarted_batch_decision({'state': 'started'}, can_reattach=True), 'reattach')
        self.assertEqual(deploy_queue.reconcile_restarted_batch_decision(
            {'state': 'started'}, receipt={'status': 'ok'}, script_alive=False, install_alive=False), 'settle_ok')
        self.assertEqual(deploy_queue.reconcile_restarted_batch_decision({'state': 'queued'}), 'requeue')
        self.assertEqual(deploy_queue.reconcile_restarted_batch_decision(
            {'state': 'started', 'started_at': 1.0, 'run_session_id': 'run-1'}), 'fail_release')


if __name__ == '__main__':
    unittest.main()
