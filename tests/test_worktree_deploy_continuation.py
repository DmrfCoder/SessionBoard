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
        )
        self.dispatch_internal = dispatch.dispatch_worktree_internal_followup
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

        def admitted(board, sid, *, prompt, request_id, require_idle, display_text, user_meta):
            self.assertFalse(board.lock._is_owned())
            self.assertTrue(require_idle)
            self.assertEqual(user_meta, {
                'internal_worktree_task': 'post_deploy_continue', 'batch_id': batch['batch_id'],
                'batch_seq': 1, 'batch_state': 'blocked',
            })
            self.assertIn('第 1 批 · blocked', prompt)
            self.assertEqual(display_text, 'Tower 发布终态回执 · 第 1 批 · blocked')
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

    def test_busy_persistence_flushes_after_idle_and_user_turn_supersedes_it(self):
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
        self.board.sessions[SID]['status'] = 'completed'
        integration.reconcile_deployments(self.board)
        self.dispatch.assert_called_once()
        self.assertIsNone(self.pending())
        self.assertEqual(self.continuation_state(), 'superseded')
        self.assertEqual(self.meta()['post_deploy_continue_count'], 0)

    def test_user_turn_before_settlement_stops_the_old_batch_from_recreating_a_wakeup(self):
        self.arm()
        batch = self.started_batch()
        self.arm('用户已接管')
        self.finish(batch)
        self.dispatch.assert_not_called()
        self.assertIsNone(self.pending())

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

    def test_chain_is_capped_at_three_until_a_new_user_turn(self):
        self.arm()

        def admitted(_board, _sid, prompt, request_id, **_kwargs):
            self.arm(prompt, continuation=True, request_id=request_id)
            parsed = worktree_guard.parse_worktree_deploy_handoff(
                '<tower-deploy-after-merge continue="true">继续部署预发</tower-deploy-after-merge>',
            )
            handlers._record_agent_deploy_handoff(self.board, SID, self.store, self.record(), {}, parsed=parsed)
        self.dispatch.side_effect = admitted
        for index in range(4):
            batch = self.started_batch()
            self.assertTrue(batch['sources'][0]['continue_after_deploy'])
            self.finish(batch)
            self.assertEqual(self.dispatch.call_count, min(index + 1, 3))
        self.assertEqual(self.continuation_state(), 'limit_reached')
        self.assertEqual(self.meta()['post_deploy_continue_count'], 3)
        self.assertIsNone(self.pending())
        self.arm()
        self.assertEqual(self.meta()['post_deploy_continue_count'], 0)
