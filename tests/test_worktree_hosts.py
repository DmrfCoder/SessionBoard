import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import claude_launch

from tatai import paths
from tatai.core import dispatch
from tatai.core.worktree_guard import MAIN_READONLY_REASON
from tatai.hosts.codex import watch
from tatai.hosts.trae.adapter import TraeAdapter
from tatai.web.handlers import worktree as handlers


class ClaudeWorktreeTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.data = self.root / 'tower-data'
        self.worktree = self.data / 'worktrees' / 'project' / 'task'
        self.worktree.mkdir(parents=True)
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        self.config = self.root / 'claude.json'

    def test_project_picker_hides_managed_worktrees_but_keeps_explicit_trust(self):
        adjacent = self.data / 'worktrees-manual' / 'task'
        adjacent.mkdir(parents=True)
        alias = self.root / 'worktree-link'
        alias.symlink_to(self.worktree, target_is_directory=True)
        self.assertFalse(claude_launch.is_trusted(self.worktree, self.config))
        for path in (self.worktree, self.repo, adjacent):
            claude_launch.ensure_trusted_folder(path, self.config)
        with patch.object(claude_launch, 'TEMPORARY_ROOTS', ()), patch.object(paths, 'DATA_DIR', self.data):
            projects = claude_launch.trusted_projects(self.config, self.data)
            self.assertEqual(claude_launch.needs_trust(self.config), [])
        self.assertEqual({p['rootPath'] for p in projects}, {str(self.repo), str(adjacent)})
        self.assertTrue(claude_launch.is_trusted(self.worktree, self.config))
        self.assertTrue(claude_launch.is_managed_worktree_path(alias, self.data))
        self.assertFalse(claude_launch.is_managed_worktree_path(adjacent, self.data))
        self.assertFalse(claude_launch.is_managed_worktree_path(self.data / 'worktrees', self.data))

    def test_revoke_preserves_settings_and_runs_after_directory_cleanup(self):
        config = {'theme': 'dark', 'projects': {
            str(self.worktree): {'hasTrustDialogAccepted': True, 'enabledMcpjsonServers': ['tools']},
            str(self.repo): {'hasTrustDialogAccepted': True},
        }}
        self.config.write_text(json.dumps(config), encoding='utf-8')
        self.worktree.rmdir()
        with patch.object(claude_launch.os, 'replace', wraps=claude_launch.os.replace) as replace:
            self.assertTrue(claude_launch.revoke_trusted_folder(self.worktree, self.config))
            self.assertFalse(claude_launch.revoke_trusted_folder(self.worktree, self.config))
        replace.assert_called_once()
        self.assertEqual(replace.call_args.args[1], self.config)
        self.assertFalse(replace.call_args.args[0].exists())
        del config['projects'][str(self.worktree)]['hasTrustDialogAccepted']
        self.assertEqual(json.loads(self.config.read_text(encoding='utf-8')), config)

    def test_revoke_removes_trust_only_entry_and_preserves_file_on_failure(self):
        claude_launch.ensure_trusted_folder(self.worktree, self.config)
        original = self.config.read_bytes()
        with patch.object(claude_launch.os, 'replace', side_effect=OSError('simulated replacement failure')):
            self.assertFalse(claude_launch.revoke_trusted_folder(self.worktree, self.config))
        self.assertEqual(self.config.read_bytes(), original)
        self.assertEqual(list(self.root.glob('.claude.json.*')), [])
        self.assertTrue(claude_launch.revoke_trusted_folder(self.worktree, self.config))
        self.assertEqual(json.loads(self.config.read_bytes()), {'projects': {}})

    def test_revoke_ignores_missing_or_malformed_config(self):
        self.assertFalse(claude_launch.revoke_trusted_folder(self.worktree, self.config))
        self.config.write_text('invalid json', encoding='utf-8')
        self.assertFalse(claude_launch.revoke_trusted_folder(self.worktree, self.config))
        self.assertEqual(self.config.read_text(encoding='utf-8'), 'invalid json')


class CodexWorktreeTests(unittest.TestCase):
    def test_refresh_uses_worktree_main_project_and_keeps_cwd(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            repo, worktree = root / 'main', root / 'random-worktree-name'
            repo.mkdir()
            git = ['git', '-C', str(repo), '-c', 'core.hooksPath=/dev/null', '-c', 'init.templateDir=']
            for args in (
                ['init'],
                ['-c', 'user.name=Tower', '-c', 'user.email=tower@example.invalid',
                 '-c', 'commit.gpgsign=false', 'commit', '--allow-empty', '-m', 'Initial'],
                ['worktree', 'add', '--detach', str(worktree)],
            ):
                subprocess.run(git + args, check=True, capture_output=True, text=True)
            nested = worktree / 'src'
            nested.mkdir()
            state = root / 'state.json'
            state.write_text(json.dumps({
                'local-projects': {
                    'main': {'name': '主仓项目', 'rootPaths': [str(repo)]},
                    'explicit': {'name': '明确分配', 'rootPaths': []},
                },
                'thread-project-assignments': {'assigned': {'projectId': 'explicit'}},
            }), encoding='utf-8')
            tasks = {sid: {'provider': 'codex', 'observed_by_board': True}
                     for sid in ('isolated', 'direct', 'assigned')}
            board = SimpleNamespace(lock=threading.Lock(), sessions=tasks, rollout_paths={})
            results = [{'thread': {'cwd': str(cwd)}} for cwd in (nested, repo, worktree)]
            with patch.object(paths, 'GLOBAL_STATE', state), patch.object(paths, 'DATA_DIR', root), \
                 patch.object(watch, 'query_app_server', return_value=results), \
                 patch.object(watch, 'sync_codex_app_unread'), patch.object(watch, 'persist_observed'), \
                 patch.object(watch.time, 'sleep', side_effect=StopIteration):
                with self.assertRaises(StopIteration):
                    watch.refresh_display_metadata(board)
            self.assertEqual(tasks['isolated']['cwd'], str(nested))
            self.assertEqual(tasks['isolated']['project_name'], '主仓项目')
            self.assertEqual(tasks['direct']['project_name'], '主仓项目')
            self.assertEqual(tasks['assigned']['project_name'], '明确分配')
            self.assertEqual(watch._display_project_name(str(nested), None, {}), repo.name)


class TraeWorktreeTests(unittest.TestCase):
    def test_trae_declares_worktree_capability_for_frontend(self):
        adapter = TraeAdapter()
        self.assertIs(adapter.supports_worktree, False)
        capabilities = adapter.capabilities()['trae']
        self.assertIs(capabilities['supports_worktree'], False)
        self.assertIs(capabilities['supports_new_session'], False)
        self.assertIs(capabilities['supports_followup'], True)
        self.assertIn('只读观测与项目归并', capabilities['worktree_reason'])


class MainReadonlyHostTests(unittest.TestCase):
    def test_followups_recover_readonly_from_storage_for_every_cli_host(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(paths, 'DATA_DIR', Path(directory)):
            root = str(Path(directory) / 'repo')
            sid = 'readonly-session'
            board = SimpleNamespace(lock=threading.RLock(), sessions={sid: {'cwd': '/stale', 'native_session_id': sid}})
            handlers._bind_main_readonly(board, sid, root)
            self.assertNotIn('main_readonly', board.sessions[sid])
            for provider in ('codex', 'claude', 'antigravity'):
                with self.subTest(provider=provider), patch.object(dispatch, f'launch_{provider}_followup') as launch:
                    dispatch._launch_cli_followup_spec(board, sid, {
                        'provider': provider, 'request_id': 'request-1', 'prompt': '读取代码',
                    })
                    options = launch.call_args.kwargs
                    self.assertTrue(options['read_only'])
                    self.assertEqual(options['cwd'], root)
                    self.assertIn(MAIN_READONLY_REASON, options['prompt'])
                    if provider == 'claude':
                        self.assertTrue(options['read_only_shell'])


if __name__ == '__main__':
    unittest.main()
