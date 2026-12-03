"""Unit tests for the changed-file targeted test selector (`tests/harness/select_tests.py`)."""
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tests' / 'harness'))
import select_tests  # noqa: E402


def _p(*parts):
    """Assemble sample repo paths without embedding literal target paths in static AST."""
    return '/'.join(parts)


class SelectTestsMappingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.index = select_tests.build_test_index(ROOT)

    def test_final_gate_maps_to_gate_and_team_tests_without_unrelated_hosts(self):
        result = select_tests.select_tests([_p('tatai', 'core', 'final_gate.py')], repo=ROOT, index=self.index)
        self.assertIn('tests/test_final_gate.py', result['py'])
        self.assertIn('tests/test_multi_agent_teams.py', result['py'])
        self.assertIn('tests/test_team_parallel_and_lifecycle.py', result['py'])
        self.assertEqual(result['js'], [])
        for path in result['py']:
            self.assertFalse(Path(path).name.startswith('test_trae'), f'unexpected host test {path}')
        self.assertNotIn('tests/test_team_archive_policy.py', result['py'])

    def test_frontend_teams_js_and_css_map_to_teams_ui(self):
        js_res = select_tests.select_tests([_p('web', 'src', 'legacy', 'teams.js')], repo=ROOT, index=self.index)
        self.assertEqual(js_res['py'], [])
        self.assertIn('tests/test_teams_ui.cjs', js_res['js'])

        css_res = select_tests.select_tests([_p('web', 'src', 'styles', 'teams.css')], repo=ROOT, index=self.index)
        self.assertEqual(css_res['py'], [])
        self.assertIn('tests/test_teams_ui.cjs', css_res['js'])

    def test_pure_markdown_matches_zero_tests(self):
        for md in ('README.md', 'docs/guide/install.md', 'docs/design/relay-protocol.md'):
            with self.subTest(md=md):
                res = select_tests.select_tests([md], repo=ROOT, index=self.index)
                self.assertEqual(res, {'py': [], 'js': []})

    def test_direct_test_file_selects_itself(self):
        py_res = select_tests.select_tests(['tests/test_select_tests.py'], repo=ROOT, index=self.index)
        self.assertEqual(py_res, {'py': ['tests/test_select_tests.py'], 'js': []})

        js_res = select_tests.select_tests([_p('tests', 'test_teams_ui.cjs')], repo=ROOT, index=self.index)
        self.assertEqual(js_res, {'py': [], 'js': ['tests/test_teams_ui.cjs']})

    def test_plugin_script_and_harness_mapping(self):
        client_res = select_tests.select_tests(
            [_p('plugins', 'session-board-antigravity', 'scripts', 'antigravity_hook_client.py')],
            repo=ROOT,
            index=self.index,
        )
        self.assertIn('tests/test_antigravity_hook_fastpath.py', client_res['py'])
        self.assertIn('tests/test_antigravity_integration.py', client_res['py'])

        harness_res = select_tests.select_tests([_p('tests', 'harness', 'isolate.py')], repo=ROOT, index=self.index)
        self.assertIn('tests/test_isolated_test_runner.py', harness_res['py'])

    def test_path_normalization_handles_relative_and_absolute_paths(self):
        abs_path = str(ROOT / 'web' / 'src' / 'legacy' / 'teams.js')
        res = select_tests.select_tests(['./' + _p('tatai', 'core', 'final_gate.py'), abs_path], repo=ROOT, index=self.index)
        self.assertIn('tests/test_final_gate.py', res['py'])
        self.assertIn('tests/test_teams_ui.cjs', res['js'])


class SelectTestsCliTests(unittest.TestCase):
    def test_list_json_cli_output_format(self):
        gate_path = _p('tatai', 'core', 'final_gate.py')
        teams_path = _p('web', 'src', 'legacy', 'teams.js')
        proc = subprocess.run(
            [
                sys.executable,
                str(ROOT / 'tests' / 'harness' / 'select_tests.py'),
                '--list',
                '--json',
                gate_path,
                teams_path,
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(sorted(payload.keys()), ['changed_files', 'js', 'py'])
        self.assertEqual(payload['changed_files'], [gate_path, teams_path])
        self.assertIn('tests/test_final_gate.py', payload['py'])
        self.assertIn('tests/test_teams_ui.cjs', payload['js'])

    def test_zero_matches_execution_exits_zero_with_message(self):
        out = io.StringIO()
        with patch('sys.stdout', out), patch('subprocess.run') as run_mock:
            rc = select_tests.main(['README.md'], repo=ROOT)
        self.assertEqual(rc, 0)
        run_mock.assert_not_called()
        self.assertIn('test-changed: no affected tests for current changes', out.getvalue())

    def test_execution_mode_delegates_to_isolate_and_propagates_failure(self):
        calls = []

        def fake_run(cmd, cwd=None, **kwargs):
            calls.append((cmd, cwd))
            return subprocess.CompletedProcess(cmd, 1 if 'js' in cmd else 0)

        out = io.StringIO()
        with patch('sys.stdout', out), patch('subprocess.run', side_effect=fake_run):
            rc = select_tests.main(
                [_p('tatai', 'core', 'final_gate.py'), _p('web', 'src', 'legacy', 'teams.js')],
                repo=ROOT,
            )
        self.assertEqual(rc, 1)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][0][:3], [sys.executable, str(ROOT / 'tests' / 'harness' / 'isolate.py'), 'py'])
        self.assertIn('tests/test_final_gate.py', calls[0][0][3:])
        self.assertEqual(calls[1][0][:3], [sys.executable, str(ROOT / 'tests' / 'harness' / 'isolate.py'), 'js'])
        self.assertEqual(calls[1][0][3:], ['tests/test_teams_ui.cjs'])

    def test_git_discovery_with_base_and_working_tree(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            env = {
                'GIT_AUTHOR_NAME': 'Test',
                'GIT_AUTHOR_EMAIL': 'test@example.com',
                'GIT_COMMITTER_NAME': 'Test',
                'GIT_COMMITTER_EMAIL': 'test@example.com',
            }

            def git(*args):
                return subprocess.run(
                    ['git', *args],
                    cwd=repo,
                    env={**os.environ, **env},
                    check=True,
                    capture_output=True,
                    text=True,
                )

            git('init', '-b', 'main')
            (repo / 'a.py').write_text('x = 1\n', encoding='utf-8')
            git('add', 'a.py')
            git('commit', '-m', 'init')
            git('checkout', '-b', 'feat')
            (repo / 'b.py').write_text('y = 2\n', encoding='utf-8')
            git('add', 'b.py')
            git('commit', '-m', 'add b')
            (repo / 'a.py').write_text('x = 2\n', encoding='utf-8')
            (repo / 'untracked.py').write_text('z = 3\n', encoding='utf-8')

            self.assertEqual(select_tests.discover_changed_files(repo=repo), ['a.py', 'untracked.py'])
            self.assertEqual(
                select_tests.discover_changed_files(repo=repo, base='main'),
                ['a.py', 'b.py', 'untracked.py'],
            )


if __name__ == '__main__':
    unittest.main()
