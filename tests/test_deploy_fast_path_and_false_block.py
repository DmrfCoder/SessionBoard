import os
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Lock
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

from tatai.core import worktree, worktree_integrator
from tatai.web.handlers import worktree as worktree_handlers


def _init_git_repo(path: Path) -> str:
    subprocess.run(['git', 'init', '-b', 'main'], cwd=path, check=True, capture_output=True)
    subprocess.run(['git', 'config', 'user.email', 'test@example.com'], cwd=path, check=True, capture_output=True)
    subprocess.run(['git', 'config', 'user.name', 'Test'], cwd=path, check=True, capture_output=True)
    (path / 'README.md').write_text('hello\n', encoding='utf-8')
    subprocess.run(['git', 'add', '-A'], cwd=path, check=True, capture_output=True)
    subprocess.run(['git', 'commit', '-m', 'init'], cwd=path, check=True, capture_output=True)
    return subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=path, text=True).strip()


class DeployFastPathAndFalseBlockTests(unittest.TestCase):
    def test_clean_main_repo_is_not_blocked_by_active_main_session(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / 'repo'
            repo.mkdir()
            _init_git_repo(repo)
            res = worktree.auto_commit_main_after_deploy(
                str(repo),
                active_main_fn=lambda _r: [{'session_id': 'peer-1', 'title': 'active peer'}],
                expected_branch='main',
                data_dir=Path(tmp) / 'data',
            )
            self.assertTrue(res['ok'])
            self.assertEqual(res['state'], 'skipped')
            self.assertEqual(res['reason'], 'clean')

    def test_dirty_main_repo_with_busy_session_still_skips_commit_without_blocking_settled_deploy(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / 'repo'
            repo.mkdir()
            head = _init_git_repo(repo)
            (repo / 'README.md').write_text('dirty\n', encoding='utf-8')

            res = worktree.auto_commit_main_after_deploy(
                str(repo),
                active_main_fn=lambda _r: [{'session_id': 'peer-1', 'title': 'active peer'}],
                expected_branch='main',
                data_dir=Path(tmp) / 'data',
            )
            self.assertFalse(res['ok'])
            self.assertEqual(res['blocker'], 'main_checkout_busy')

            # _finalize_verified_deploy should still settle the succeeded deploy instead of blocking batch.
            board = SimpleNamespace(lock=Lock(), sessions={}, followups={}, bump_event_seq=Mock())
            store = SimpleNamespace(
                get_settings=lambda: {'auto_commit_main_after_deploy': True, 'sync_remote_before_deploy': False},
                data_dir=Path(tmp) / 'data',
            )
            batch = {
                'batch_id': 'b-188',
                'batch_seq': 188,
                'target_branch': 'main',
                'target_commit': head,
                'sources': [{'merged_commit': head}],
                'sync_remote_before_deploy': False,
            }
            with patch.object(worktree_handlers, 'active_main_sessions', return_value=[{'session_id': 'peer-1'}]), \
                 patch.object(worktree_integrator, '_finish') as finish_mock:
                worktree_integrator._finalize_verified_deploy(
                    board, store, str(repo), batch, sid=None, final_answer='ok',
                )
            finish_mock.assert_called_once()
            _, kwargs = finish_mock.call_args
            self.assertNotIn('error', kwargs)
            self.assertEqual(kwargs['receipt']['state'], 'skipped')
            self.assertEqual(kwargs['receipt']['blocker'], 'main_checkout_busy')

    def test_cleaned_managed_worktree_session_is_excluded_from_main_sessions(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / 'repo'
            repo.mkdir()
            _init_git_repo(repo)
            real_repo = os.path.realpath(str(repo))
            managed_cleaned = {
                'session_id': 'wt-cleaned-1',
                'repo_root': real_repo,
                'worktree_path': str(Path(tmp) / 'wt'),
                'status': 'cleaned',
                'managed_by_tower': 1,
            }
            store = SimpleNamespace(data_dir=Path(tmp) / 'data')
            active = [{'session_id': 'wt-cleaned-1', 'cwd': real_repo}]
            peers = worktree_handlers._main_sessions(
                active, store, by_id={'wt-cleaned-1': managed_cleaned}, by_path={},
            )
            self.assertEqual(peers, {})

    def test_project_deploy_script_runs_directly_and_settles_with_zero_llm(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / 'repo'
            repo.mkdir()
            head = _init_git_repo(repo)
            script = repo / '.tower' / 'deploy.sh'
            script.parent.mkdir(parents=True)
            marker = Path(tmp) / 'ran.txt'
            script.write_text(
                f'#!/bin/sh\necho "DEPLOYED:$TOWER_DEPLOY_BRANCH:$TOWER_DEPLOY_COMMIT" > "{marker}"\necho "health ok"\n',
                encoding='utf-8',
            )
            script.chmod(0o755)

            resolved = worktree_integrator._resolve_project_deploy_script(str(repo))
            self.assertEqual(resolved, script.resolve())

            board = SimpleNamespace(lock=Lock(), sessions={}, followups={}, bump_event_seq=Mock())
            store = SimpleNamespace(
                get_settings=lambda: {'auto_commit_main_after_deploy': True, 'sync_remote_before_deploy': False},
                renew_repo_lease=Mock(return_value=True),
                data_dir=Path(tmp) / 'data',
            )
            board.worktree_store = store
            batch = {
                'batch_id': 'b-fast-1',
                'batch_seq': 1,
                'target_branch': 'main',
                'target_commit': head,
                'sources': [{'merged_commit': head}],
                'lease_acquired_at': 1.0,
                'sync_remote_before_deploy': False,
            }
            with patch.object(worktree_integrator, '_finish') as finish_mock:
                worktree_integrator._run_project_deploy_script(board, str(repo), batch, resolved)
            self.assertEqual(marker.read_text(encoding='utf-8').strip(), f'DEPLOYED:main:{head}')
            finish_mock.assert_called_once()
            _, kwargs = finish_mock.call_args
            self.assertNotIn('error', kwargs)
            self.assertIn('0 模型调用', kwargs['final_answer'])
            self.assertIn('health ok', kwargs['final_answer'])

    def test_project_deploy_script_nonzero_exit_preserves_tail_and_triggers_llm_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / 'repo'
            repo.mkdir()
            head = _init_git_repo(repo)
            script = repo / '.tower' / 'deploy.sh'
            script.parent.mkdir(parents=True)
            # Emit >2500 chars of Vite noise followed by the real error at the very bottom.
            script.write_text(
                '#!/bin/sh\n'
                'i=0\n'
                'while [ $i -lt 60 ]; do\n'
                '  echo "../internal/webui/dist/assets/chunk-$i.js   120.00 kB | gzip: 40.00 kB"\n'
                '  i=$((i + 1))\n'
                'done\n'
                'echo "REAL_DEPLOY_ERROR: port 8787 unreachable"\n'
                'exit 2\n',
                encoding='utf-8',
            )
            script.chmod(0o755)

            board = SimpleNamespace(lock=Lock(), sessions={}, followups={}, bump_event_seq=Mock())
            store = SimpleNamespace(
                renew_repo_lease=Mock(return_value=True),
                data_dir=Path(tmp) / 'data',
            )
            board.worktree_store = store
            batch = {
                'batch_id': 'b-fast-2',
                'batch_seq': 2,
                'target_branch': 'main',
                'target_commit': head,
                'sources': [{'merged_commit': head}],
                'lease_acquired_at': 1.0,
            }
            # 1) Direct non-fallback mode finishes with REAL trailing error preserved (not truncated away).
            with patch.object(worktree_integrator, '_finish') as finish_mock:
                res_direct = worktree_integrator._run_project_deploy_script(
                    board, str(repo), batch, script.resolve(), allow_fallback=False,
                )
            self.assertTrue(res_direct['handled'])
            finish_mock.assert_called_once()
            _, kwargs = finish_mock.call_args
            self.assertIn('退出码 2', kwargs['error'])
            self.assertIn('REAL_DEPLOY_ERROR: port 8787 unreachable', kwargs['error_detail'])

            # 2) Default fallback mode returns handled=False so _run_batch automatically falls back to LLM.
            with patch.object(worktree_integrator, '_finish') as finish_mock:
                res_fb = worktree_integrator._run_project_deploy_script(
                    board, str(repo), batch, script.resolve(), allow_fallback=True,
                )
            self.assertFalse(res_fb['handled'])
            finish_mock.assert_not_called()
            self.assertIn('REAL_DEPLOY_ERROR: port 8787 unreachable', res_fb['output_tail'])

            enriched = worktree_integrator._with_deploy_script_fallback_context({'prompt': '原部署指令'}, res_fb)
            self.assertIn('【部署脚本失败自动回退】', enriched['prompt'])
            self.assertIn('REAL_DEPLOY_ERROR: port 8787 unreachable', enriched['prompt'])

    def test_tower_driven_deploy_script_bootstrap_and_troubleshoot_prompts(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / 'repo'
            repo.mkdir()
            head = _init_git_repo(repo)
            row = {'repo_root': str(repo), 'host': 'codex', 'session_id': 'int-1', 'meta': {}}
            batch = {
                'batch_id': 'b-boot-1',
                'batch_seq': 1,
                'target_branch': 'main',
                'target_commit': head,
                'sources': [{
                    'session_id': 's-1',
                    'title': 'feature',
                    'branch_name': 'tower/s-1',
                    'merged_commit': head,
                    'host': 'codex',
                    'request': {'source': 'auto_deploy_setting', 'authorized_by_setting': True},
                }],
            }
            req_without = worktree_integrator._batch_request(row, batch, manual=None)
            self.assertIn('【自动沉淀部署脚本】', req_without['prompt'])
            self.assertIn('.tower/deploy.sh', req_without['prompt'])

            script = repo / '.tower' / 'deploy.sh'
            script.parent.mkdir(parents=True)
            script.write_text('#!/bin/sh\necho ok\n', encoding='utf-8')
            req_with = worktree_integrator._batch_request(row, batch, manual=None)
            self.assertNotIn('【自动沉淀部署脚本】', req_with['prompt'])

            tb_batch = {
                'batch_id': 'b-tb-1',
                'batch_seq': 2,
                'kind': 'troubleshoot',
                'target_branch': 'main',
                'target_commit': head,
                'target_batch_id': None,
                'target_batch_seq': None,
                'user_prompt': '排查部署脚本失败',
            }
            tb_prompt = worktree_integrator._troubleshoot_prompt(row, tb_batch, host='codex', max_chars=20000)
            self.assertIn('同步修正该脚本', tb_prompt)


if __name__ == '__main__':
    unittest.main()
