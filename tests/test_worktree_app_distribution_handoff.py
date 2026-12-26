from pathlib import Path
import subprocess
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

from tatai.core import prompts, worktree_guard, worktree_integrator


def _init_git_repo(path: Path) -> str:
    subprocess.run(['git', 'init', '-b', 'main'], cwd=path, check=True, capture_output=True)
    subprocess.run(['git', 'config', 'user.email', 'test@example.com'], cwd=path, check=True, capture_output=True)
    subprocess.run(['git', 'config', 'user.name', 'Test'], cwd=path, check=True, capture_output=True)
    (path / 'README.md').write_text('hello\n', encoding='utf-8')
    subprocess.run(['git', 'add', '-A'], cwd=path, check=True, capture_output=True)
    subprocess.run(['git', 'commit', '-m', 'init'], cwd=path, check=True, capture_output=True)
    return subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=path, text=True).strip()


def _batch(head, summary, *, implicit=False):
    request = ({'source': worktree_integrator._IMPLICIT_SOURCE, 'deploy_summary': summary} if implicit
               else {'source': 'agent_handoff', 'deploy_summary': summary})
    return {
        'batch_id': 'b-app-1', 'batch_seq': 3, 'target_branch': 'main', 'target_commit': head,
        'sources': [{
            'session_id': 's-1', 'title': 'eat', 'branch_name': 'tower/s-1', 'merged_commit': head,
            'host': 'codex', 'request': request, 'implicit': implicit,
        }],
    }


class AppDistributionDetectionTests(unittest.TestCase):
    def test_testflight_requests_require_model_deploy(self):
        for summary in (
            '部署服务端 0.4.38 并构建上传 TestFlight 1.0.2（193）内测',
            '打包 ipa 并发内测',
            'Upload build to App Store Connect',
        ):
            with self.subTest(summary=summary):
                self.assertTrue(worktree_integrator._requires_model_deploy(_batch('c', summary)))

    def test_negated_or_service_only_requests_keep_script_path(self):
        for summary in (
            '只部署服务端，不发 TestFlight',
            '部署服务端并核验 health，无需打 TestFlight 包',
            '部署网页并核验首页',
        ):
            with self.subTest(summary=summary):
                self.assertFalse(worktree_integrator._requires_model_deploy(_batch('c', summary)))

    def test_implicit_sources_do_not_trigger_model_deploy(self):
        self.assertFalse(worktree_integrator._requires_model_deploy(
            _batch('c', '上传 TestFlight', implicit=True)))

    def test_user_prompt_asking_for_testflight_is_explicit_deploy_intent(self):
        for prompt in ('发 TestFlight', '改完打成内测包上传', 'please upload this build to TestFlight'):
            with self.subTest(prompt=prompt):
                self.assertTrue(worktree_guard.detect_worktree_deploy_intent(prompt)['requested'])
        for prompt in ('先不发 TestFlight，留在隔离分支', 'TestFlight 192 现在是什么状态', '打开 TestFlight 看看'):
            with self.subTest(prompt=prompt):
                self.assertFalse(worktree_guard.detect_worktree_deploy_intent(prompt)['requested'])


class AppDistributionAlreadyDeployedTests(unittest.TestCase):
    def _integrator(self, commit, *summaries):
        batches = [{**_batch(commit, summary), 'deployed_commit': commit, 'kind': 'deploy'} for summary in summaries]
        return {'last_deployed_commit': commit, 'meta': {'batches': batches}}

    def test_service_only_deploy_leaves_testflight_pending_for_same_commit(self):
        integrator = self._integrator('c1', '部署吃饭有谱 0.4.38 服务端并核验健康')
        self.assertTrue(worktree_integrator.app_distribution_pending(integrator, 'c1', '构建并上传 TestFlight 内测'))

    def test_testflight_already_shipped_for_commit_is_not_pending(self):
        integrator = self._integrator('c1', '部署服务端', '构建并上传 TestFlight 内测')
        self.assertFalse(worktree_integrator.app_distribution_pending(integrator, 'c1', '再发一次 TestFlight'))

    def test_non_app_or_negated_summary_is_not_pending(self):
        integrator = self._integrator('c1', '部署服务端')
        for summary in ('部署服务端并核验首页', '只部署服务端，不发 TestFlight', '', None):
            with self.subTest(summary=summary):
                self.assertFalse(worktree_integrator.app_distribution_pending(integrator, 'c1', summary))

    def test_decide_deploy_handoff_admits_testflight_for_already_deployed_commit(self):
        from tatai.web.handlers import worktree as handlers

        integrator = self._integrator('c1', '部署服务端 0.4.38')
        store = SimpleNamespace(get_repo_integrator=lambda _root: integrator)
        record = {'repo_root': '/r', 'meta': {}}
        common = dict(store=store, no_changes=True, target_commit='c1', enabled=True, explicit=False)
        reason, _ = handlers._decide_deploy_handoff(record, {}, summary='构建并上传 TestFlight 内测', **common)
        self.assertIsNone(reason)
        reason, _ = handlers._decide_deploy_handoff(record, {}, summary='部署服务端并核验首页', **common)
        self.assertEqual(reason, 'already_deployed')
        shipped = self._integrator('c1', '部署服务端', '构建并上传 TestFlight 内测')
        reason, _ = handlers._decide_deploy_handoff(
            record, {}, summary='构建并上传 TestFlight 内测', **{**common, 'store': SimpleNamespace(
                get_repo_integrator=lambda _root: shipped)})
        self.assertEqual(reason, 'already_deployed')


class AppDistributionRoutingTests(unittest.TestCase):
    def test_testflight_batch_skips_project_script_and_prompt_explains_split(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / 'repo'
            repo.mkdir()
            head = _init_git_repo(repo)
            script = repo / '.tower' / 'deploy.sh'
            script.parent.mkdir(parents=True)
            script.write_text('#!/bin/sh\necho ok\n', encoding='utf-8')
            row = {'repo_root': str(repo), 'host': 'codex', 'session_id': 'int-1', 'meta': {}}
            batch = _batch(head, '构建并上传 TestFlight 内测')
            prompt = worktree_integrator._batch_request(row, batch, manual=None)['prompt']
            self.assertIn('【App 内测分发】', prompt)
            self.assertIn('.tower/deploy.sh', prompt)
            self.assertNotIn('【自动沉淀部署脚本】', prompt)

            service_prompt = worktree_integrator._batch_request(
                row, _batch(head, '部署服务端并核验首页'), manual=None)['prompt']
            self.assertNotIn('【App 内测分发】', service_prompt)

            board = SimpleNamespace(lock=threading.RLock())
            launched = []

            class FakeLaunch:
                def __init__(self, *args, **kwargs):
                    launched.append(args)

                def run(self, _launcher):
                    return 200, {'threadId': 'deploy-thread'}

            with patch.object(worktree_integrator, '_runtime', return_value={'b-app-1': {'launching': True}}), \
                 patch.object(worktree_integrator, 'check_launch'), \
                 patch.object(worktree_integrator, 'bind_launch'), \
                 patch.object(worktree_integrator, '_finish') as finish, \
                 patch.object(worktree_integrator, '_run_project_deploy_script') as run_script, \
                 patch('tatai.web.handlers.worktree.WorktreeLaunch', FakeLaunch), \
                 patch('tatai.web.handlers.worktree._session_launcher', return_value=None):
                worktree_integrator._run_batch(board, str(repo), {**batch, 'launch_id': 'l-1'}, {'prompt': prompt})
                run_script.assert_not_called()
                finish.assert_not_called()
                self.assertEqual(len(launched), 1)

                run_script.return_value = {'handled': True}
                launched.clear()
                service = {**_batch(head, '部署服务端并核验首页'), 'launch_id': 'l-2'}
                worktree_integrator._run_batch(board, str(repo), service, {'prompt': service_prompt})
                run_script.assert_called_once()
                self.assertEqual(launched, [])


class AppDistributionGuidanceTests(unittest.TestCase):
    def test_current_guidance_tells_agent_to_hand_off_testflight(self):
        for guidance in (worktree_guard.MERGE_ONLY_HANDOFF_GUIDANCE, worktree_guard.AUTO_DEPLOY_HANDOFF_GUIDANCE):
            self.assertIn('TestFlight', guidance)
            self.assertIn('长期发布授权', guidance)
        context = worktree_guard.build_worktree_prompt_context('/w', '/r', 'tower/x')
        self.assertIn('不要让用户回主仓手动下令', context)
        self.assertNotIn('TestFlight', worktree_guard.HOLD_ONLY_HANDOFF_GUIDANCE)

    def test_previous_guidance_is_still_recognised_for_display_cleanup(self):
        previous = worktree_guard._PREVIOUS_MERGE_ONLY_HANDOFF_GUIDANCE
        self.assertIn(previous, worktree_guard.DEPLOY_HANDOFF_GUIDANCES)
        self.assertIn(worktree_guard._PREVIOUS_AUTO_DISPOSITION_HANDOFF_GUIDANCE,
                      worktree_guard.DEPLOY_HANDOFF_GUIDANCES)
        guides = worktree_guard.DEPLOY_HANDOFF_GUIDANCES
        # The longer current text must be tried before its prefix so cleanup removes it entirely.
        self.assertLess(guides.index(worktree_guard.MERGE_ONLY_HANDOFF_GUIDANCE), guides.index(previous))
        self.assertTrue(prompts._WORKTREE_GUIDANCE_PATTERN)


if __name__ == '__main__':
    unittest.main()
