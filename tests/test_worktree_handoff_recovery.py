from pathlib import Path
import json
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import session_hosts
from tatai import paths
from tatai.core import team_orchestrator, teams, transcripts, worktree, worktree_integrator
from tatai.web.handlers import worktree as handlers
from tests.test_worktree_core import GitWorktreeFixture

SID = 'd163f6de-1111-4111-8111-111111111111'
DEPLOY = '<tower-deploy-after-merge continue="true">发布网页并核验首页</tower-deploy-after-merge>'


class WorktreeHandoffRecoveryTests(GitWorktreeFixture):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(paths, 'DATA_DIR', self.data))
        self.enterContext(patch.object(session_hosts, 'DB', self.data / 'hosts.sqlite3'))
        self.addCleanup(teams._invalidate_cache)
        handlers._RECOVERY_NEGATIVE.clear()
        row, self.checkout = self.create(SID)
        self.anchor = time.time() - 10
        self.board = SimpleNamespace(
            lock=threading.RLock(), worktree_store=self.store,
            sessions={SID: {'session_id': SID, 'cwd': str(self.checkout), 'provider': 'codex',
                            'status': 'completed', 'prompt_at': self.anchor, 'title': '测试'}},
            followups={SID: {'submitted_at': self.anchor, 'client_request_id': 'current-turn', 'status': 'completed'}},
            pending_cli_followups={}, rollout_paths={}, read_markers={}, bump_event_seq=Mock(),
        )
        self.answer = '改动完成。\n' + DEPLOY
        self.enterContext(patch.object(transcripts, 'read_raw_host_transcript', side_effect=lambda *_: {
            'messages': [{'role': 'assistant', 'phase': 'final_answer', 'text': self.answer,
                          'timestamp': time.time()}]}))

    def enable_team(self):
        cfg = teams.daily_dev_preset()
        teams.enable_team_session(SID, cfg, virtual_root=True)
        return teams.get_team_session(SID)['config']

    def commit_reply(self, text=None):
        cfg = self.enable_team() if not teams.is_team_session(SID) else teams.get_team_session(SID)['config']
        role = {'id': teams.coordinator_role_id(cfg)}
        result = {'raw_reply': text or self.answer, 'clean_reply': text or self.answer,
                  'reply_meta': {'is_coordinator': True}}
        with patch.object(teams, 'advance_worker_cursor'):
            team_orchestrator._commit_role_reply(self.board, SID, role, result)
        return teams.list_ledger_entries(SID)[-1]

    def test_team_deploy_protocol_hidden_and_restored(self):
        entry = self.commit_reply()
        self.assertEqual(entry['text'], '改动完成。')
        self.assertEqual(entry['meta']['_worktree_deploy_control'], DEPLOY)
        messages = team_orchestrator.read_team_transcript(
            self.board, SID, ledger_only=True, project_triggers=False)['messages']
        reply = next(m for m in messages if m.get('team_meta', {}).get('kind') == 'role_reply')
        self.assertEqual(reply['text'], '改动完成。')
        self.assertNotIn('_worktree_deploy_control', reply['team_meta'])
        text, _ = handlers._latest_worktree_reply(self.board, SID, self.anchor)
        self.assertIn(DEPLOY, text)

    def test_combined_controls_loop_and_conflict_preserved(self):
        self.commit_reply('完成。\n<tower-merge-to-main />\n' + DEPLOY + '\n<tower-cancel-deploy-callback />')
        text, _ = handlers._latest_worktree_reply(self.board, SID, self.anchor)
        self.assertIn('<tower-merge-to-main />', text)
        self.assertIn(DEPLOY, text)
        self.assertEqual(handlers.worktree_guard.parse_worktree_delivery_decision(text)['rejected_reason'], 'conflicting_tags')

    def test_runtime_recovery_rearms_and_creates_real_job_and_handoff(self):
        self.commit_reply()
        teams.update_team_state(SID, status='completed')
        (self.checkout / 'example.txt').write_text('changed\n')
        self.commit(self.checkout, 'change')
        self.store.delete_worktree(SID)
        # Shared cwd workers must not become the restored owner.
        for index in range(20):
            sid = 'worker-' + str(index)
            self.board.sessions[sid] = {'session_id': sid, 'cwd': str(self.checkout),
                                        'is_team_worker': True, 'status': 'completed'}
        restored = handlers.bound_worktree(self.board, SID)
        self.assertEqual(restored['session_id'], SID)
        self.assertFalse(restored['meta']['auto_merge_armed'])
        handlers.prepare_post_deploy_report_wait(self.board, SID)
        armed = self.store.get_worktree(SID)
        self.assertTrue(armed['meta']['auto_merge_armed'])
        self.assertLess(armed['meta']['auto_merge_armed_at'], self.anchor)
        self.assertEqual(armed['meta']['deferred_deploy']['deploy_summary'], '发布网页并核验首页')
        # Run real dispatcher/Git against temporary fixtures; stub only external deployment.
        with patch.object(worktree_integrator, 'dispatch_deployments'), \
                patch.object(worktree_integrator, 'flush_pending_handoff_rejections'):
            handlers.dispatch_ready_worktree_auto_merges(self.board)
            for thread in threading.enumerate():
                if thread.name == 'worktree-auto-merge-' + SID[:8]:
                    thread.join(15)
                    self.assertFalse(thread.is_alive())
        job = self.store.get_latest_integration_job(SID)
        self.assertIsNotNone(job)
        self.assertTrue(job['deploy_requested'], job)
        self.assertEqual(job['turn_key'], 'request:current-turn')
        self.assertIn(job['state'], {'merged', 'deployed'}, job)
        self.assertTrue(self.store.get_worktree(SID)['meta'].get('deploy_handoff'))

    def test_missing_and_inactive_handoff_fail_loud_idempotently(self):
        self.commit_reply()
        for status in ('cleaned', 'abandoned', 'broken', 'missing'):
            with self.subTest(status=status):
                if status == 'missing':
                    self.store.delete_worktree(SID)
                    self.board.sessions[SID]['cwd'] = str(self.repo)
                else:
                    self.store.update_worktree(SID, status=status)
                self.board.followups[SID]['client_request_id'] = status
                handlers.prepare_post_deploy_report_wait(self.board, SID)
                handlers.prepare_post_deploy_report_wait(self.board, SID)
                warnings = [e for e in teams.list_ledger_entries(SID) if e['meta'].get('kind') == 'worktree_handoff_rejected'
                            and e['meta'].get('request_id') == status]
                self.assertEqual(len(warnings), 1)
                self.assertIn('未创建合回或部署任务', warnings[0]['text'])
                if status != 'missing':
                    self.assertEqual(self.store.get_worktree(SID)['meta']['deploy_handoff_warning']['reason'], 'worktree_inactive')
        self.assertEqual(self.store.list_integration_jobs(), [])

    def test_merge_only_missing_and_uncertain_directory_rejected(self):
        self.commit_reply('完成。\n<tower-merge-to-main />')
        self.store.delete_worktree(SID)
        manifest = Path(worktree._output(self.checkout, 'rev-parse', '--absolute-git-dir')) / worktree.WORKTREE_MANIFEST_FILENAME
        manifest.unlink()
        self.git(self.checkout, 'branch', '-m', 'unattributable-branch')
        handlers.prepare_post_deploy_report_wait(self.board, SID)
        warning = teams.list_ledger_entries(SID)[-1]
        self.assertEqual(warning['meta']['reason'], 'worktree_record_missing')
        self.assertIsNone(self.store.get_worktree(SID))

    def test_internal_turn_not_rearmed_or_rejected(self):
        self.commit_reply()
        self.store.delete_worktree(SID)
        self.board.followups[SID]['guest_tool_policy'] = 'readonly'
        handlers.prepare_post_deploy_report_wait(self.board, SID)
        self.assertFalse(self.store.get_worktree(SID)['meta']['auto_merge_armed'])
        self.assertFalse(any(e['meta'].get('kind') == 'worktree_handoff_rejected' for e in teams.list_ledger_entries(SID)))

    def test_settled_request_not_rearmed(self):
        self.store.create_integration_job('old-job', repo_root=self.repo, worktree_session_id=SID,
                                         bound_session_id=SID, turn_key='request:current-turn',
                                         branch_name=self.store.get_worktree(SID)['branch_name'],
                                         target_branch='main', state='merged')
        self.store.delete_worktree(SID)
        handlers.prepare_post_deploy_report_wait(self.board, SID)
        self.assertFalse(self.store.get_worktree(SID)['meta']['auto_merge_armed'])

    def test_negative_cache_directory_change_and_no_git_for_main(self):
        self.store.delete_worktree(SID)
        with patch.object(worktree, 'recover_managed_worktree_path', return_value=None) as recover:
            handlers.bound_worktree(self.board, SID)
            handlers.bound_worktree(self.board, SID)
            self.assertEqual(recover.call_count, 1)
            (self.checkout / 'new-file').write_text('new')
            handlers.bound_worktree(self.board, SID)
            self.assertEqual(recover.call_count, 2)
            self.board.sessions[SID]['cwd'] = str(self.repo)
            with patch.object(self.store, 'list_worktrees', return_value=[]), \
                    patch.object(Path, 'stat', side_effect=AssertionError('unexpected syscall')):
                handlers.bound_worktree(self.board, SID)
            self.assertEqual(recover.call_count, 2)

    def test_recovery_runs_outside_board_lock(self):
        self.store.delete_worktree(SID)
        recover = worktree.recover_managed_worktree_path
        def checked(*args, **kwargs):
            self.assertFalse(self.board.lock._is_owned())
            return recover(*args, **kwargs)
        with patch.object(worktree, 'recover_managed_worktree_path', side_effect=checked):
            self.assertIsNotNone(handlers.bound_worktree(self.board, SID))

    def test_binding_syncs_manifest(self):
        row = self.store.get_worktree(SID)
        self.assertTrue(handlers.bind_worktree(self.board, row, 'new-root', arm=False))
        manifest = worktree.read_worktree_manifest(self.checkout)
        self.assertEqual(manifest['bound_session_id'], 'new-root')

    def test_settings_syncs_manifest(self):
        handler = SimpleNamespace(server=self.board, path='/settings',
                                  current_principal=lambda: SimpleNamespace(kind='owner'),
                                  read_browser_json=lambda *_: {'auto_merge_on_complete': False,
                                                               'auto_deploy_after_merge': False},
                                  send_json=Mock())
        handlers.post_session_worktree(handler, '/settings', SimpleNamespace(groups=lambda: (SID, 'settings')))
        self.assertEqual(handler.send_json.call_args.args[0], 200)
        manifest = worktree.read_worktree_manifest(self.checkout)
        self.assertFalse(manifest['auto_merge_on_complete'])
        self.assertFalse(manifest['auto_deploy_after_merge'])

    def test_old_recovery_does_not_rearm_later_turn(self):
        self.store.update_worktree_meta(SID, {'recovered_from': 'manifest', 'recovered_at': self.anchor - 10,
                                              'auto_merge_armed': False})
        handlers.prepare_post_deploy_report_wait(self.board, SID)
        self.assertFalse(self.store.get_worktree(SID)['meta']['auto_merge_armed'])

    def test_malformed_handoff_missing_record_is_not_silent(self):
        self.commit_reply('完成。\n<tower-deploy-after-merge>未闭合')
        self.store.delete_worktree(SID)
        self.board.sessions[SID]['cwd'] = str(self.repo)
        handlers.prepare_post_deploy_report_wait(self.board, SID)
        self.assertEqual(teams.list_ledger_entries(SID)[-1]['meta']['kind'], 'worktree_handoff_rejected')

    def test_concurrent_recovery_single_flight(self):
        self.store.delete_worktree(SID)
        recover = worktree.recover_managed_worktree_path
        results = []
        with patch.object(worktree, 'recover_managed_worktree_path', wraps=recover) as probe:
            threads = [threading.Thread(target=lambda: results.append(handlers.bound_worktree(self.board, SID)))
                       for _ in range(4)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(5)
            self.assertTrue(all(result and result['session_id'] == SID for result in results))
            # Successful recovery should also be shared by simultaneous misses.
            self.assertEqual(probe.call_count, 1)
