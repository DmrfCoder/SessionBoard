import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Event
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

from tatai import paths
from tatai.core import final_gate, team_policy, team_orchestrator, teams, write_attribution as attribution
from tatai.core.board import Board
from tatai.web.handler import Handler
import session_hosts


def _persistent_fixture(test, root):
    """Model business workspaces in temp fixtures without bypassing artifact filtering."""
    original = team_policy.is_ephemeral_temp_path
    prefix = str(root.resolve()) + '/'
    def classify(path):
        norm = team_policy.normalize_changed_path(path)
        if norm.startswith(prefix):
            return original(norm[len(prefix):])
        return original(path)
    guard = patch.object(team_policy, 'is_ephemeral_temp_path', side_effect=classify)
    guard.start()
    test.addCleanup(guard.stop)


class WriteTrajectoryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        _persistent_fixture(self, self.base)
        self.cwd = self.base / 'workspace'
        self.cwd.mkdir()
        attribution.ActiveWorkspaceClaims.clear_all()
        self.addCleanup(attribution.ActiveWorkspaceClaims.clear_all)

    def test_ephemeral_external_edits_and_legacy_changes_are_ignored(self):
        artifacts = ['/tmp/qa/capture.png', '/var/folders/zz/T/layout.xml',
                     '/private/var/folders/zz/T/app.apk', '/dev/shm/qa/probe.py']
        trajectory = self._inspect([self._assistant(*[
            {'name': 'Write', 'kind': 'edit', 'args': {'file_path': path}} for path in artifacts
        ])])
        self.assertEqual(trajectory['external_edited_paths'], [])
        self.assertEqual(trajectory['edited_paths'], [])
        for path in artifacts:
            self.assertIsNone(attribution._external_path(self.cwd, path))
        self.assertEqual(team_orchestrator._collect_external_changes(
            self.cwd, {}, {}, {'external_edited_paths': artifacts}), [])
        self.assertEqual(team_orchestrator._step_changed_files({
            'changed_files': ['src/engine.py'], 'external_changed_files': artifacts,
        }), ['src/engine.py'])

    def test_doc_fetch_cache_is_skipped_in_non_git_and_git_snapshots(self):
        cache = ('doc-fetch-resources/tok/html5_1.html', 'sub/Doc-Fetch-Resources/tok/a.html')
        real = ('web/index.html', 'templates/login.html', 'my-doc-fetch-resources/a.html',
                'doc-fetch-resources.html')
        tracked = 'doc-fetch-resources/tracked.html'
        snapshot = team_orchestrator._snapshot_workspace_files
        for path in (*cache, *real, tracked):
            file = self.cwd / path
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text('before')
        self.assertEqual(set(snapshot(self.cwd)), set(real))
        self.assertEqual(snapshot(self.cwd, scope_paths=[cache[0], 'sub/Doc-Fetch-Resources/tok']), {})
        for path in cache:
            self.assertTrue(final_gate.is_ephemeral_doc_fetch_artifact(path.replace('/', '\\') + ' (已删除/还原)'))
        for path in (*real, 'sub/doc-fetch-resources'):
            self.assertFalse(final_gate.is_ephemeral_doc_fetch_artifact(path))
            self.assertFalse(final_gate._is_pure_doc_changes([path]))

        def git(*args):
            subprocess.run(['git', '-C', str(self.cwd), *args], check=True, capture_output=True)

        git('init', '-q')
        git('add', tracked)
        git('-c', 'user.name=Test', '-c', 'user.email=test@example.org', 'commit', '-qm', 'base')
        self.assertEqual(set(snapshot(self.cwd)), set(real))
        (self.cwd / tracked).write_text('after')
        after = snapshot(self.cwd)
        self.assertEqual(set(after), {*real, tracked})
        self.assertNotEqual(after[tracked][0], '??')

    def test_non_git_snapshot_excludes_tower_state_inside_data_dir(self):
        snapshot = team_orchestrator._snapshot_non_git_workspace
        diff = team_orchestrator._diff_workspace_snapshots
        data_alias = self.base / 'data-alias'
        data_alias.symlink_to(self.cwd, target_is_directory=True)
        internal_files = ('teams.sqlite3', 'teams.sqlite3-wal', 'menubar.lock', 'session-state.json')
        for name in internal_files:
            (self.cwd / name).write_bytes(b'initial')
        (self.cwd / 'app.py').write_text('value = 1\n')
        (self.base / 'teams.sqlite3').write_bytes(b'workspace database')

        with patch.object(paths, 'DATA_DIR', data_alias):
            before = snapshot(self.cwd)
            self.assertEqual(set(before), {'app.py'})
            for name in internal_files:
                (self.cwd / name).write_bytes(b'changed Tower state')
            self.assertEqual(diff(before, snapshot(self.cwd)), [])
            self.assertEqual(snapshot(self.cwd, scope_paths=list(internal_files)), {})
            self.assertEqual(snapshot(self.base, scope_paths=['workspace']), {})
            self.assertEqual(set(snapshot(self.base)), {'teams.sqlite3'})
            (self.cwd / 'app.py').write_text('value = 100\n')
            self.assertEqual(diff(before, snapshot(self.cwd)), ['app.py'])

    def _inspect(self, messages, *, board=None, baseline=0):
        with patch.object(attribution, 'read_raw_host_transcript', return_value={'messages': messages}):
            return attribution.inspect_step_tool_trajectory(
                board or SimpleNamespace(), 'worker', baseline_count=baseline, cwd=self.cwd,
            )

    @staticmethod
    def _assistant(*steps, when=None):
        return {'role': 'assistant', 'timestamp': when, 'tool_steps': list(steps)}

    def test_shell_read_only_is_conservative_for_pipeline_and_options(self):
        allowed = (
            "rg -n 'hello|world' src | head -40",
            "rg -n foo src && git --no-pager -C '/tmp/a b' -c core.quotepath=false status --short",
            "ls -la; cat a.py || true",
            "find . -name '*.py' -print",
            "sed -n '10,20p' file",
            "sed 's/foo/bar/g' file",
            "awk '{print $1}' file",
            "git branch -a",
            "git branch -av",
            "git branch --show-current",
            "git symbolic-ref --short HEAD",
        )
        possible_writers = (
            '', 'rg -n …', "cat a > b", "cat a 2>>log", "cat < a", "ls <> log",
            'echo $(touch file)', 'echo `touch file`', 'ls & ls', '(ls; touch file)', 'ls\ntouch file',
            "rg -n foo | tee output", "ls && python3 -c 'print(1)'", "cat a; touch b", 'ls |',
            "find . -delete", "find . -execdir rm '{}' \\;", "find . -fprint log",
            "sed -ni '1,3p' file", "sed '--in-place=.bak' 's/a/b/' f", "sed '1w target' file",
            "sed 's/a/b/w target' file", "sed '1e touch target' file", "sed -f script file",
            """awk 'BEGIN { system ("touch target") }'""", """awk '{ print $1 > "target" }'""",
            """awk '{ print $1 | "tee target" }'""", 'awk -W exec=script', 'sort --output=target file',
            'rg --pre=tool query', 'git diff --output=target', 'git diff --outpu=target', 'git branch existing',
            'file -C -m magic', 'uniq -c input output', 'less -o output input',
            'git branch -D existing', 'git reflog delete HEAD', 'git symbolic-ref HEAD ref',
            'git -c diff.external=tool diff', 'git clean -f',
        )
        for command in allowed:
            with self.subTest(command=command):
                self.assertTrue(attribution.is_readonly_shell_command(command))
        for command in possible_writers:
            with self.subTest(command=command):
                self.assertFalse(attribution.is_readonly_shell_command(command))

    def test_awk_external_program_options_are_not_read_only(self):
        for option in ('-E', '-Escript', '--file', '--fi', '--include', '--inc',
                       '--load', '--lo', '--exec', '--ex=script'):
            with self.subTest(option=option):
                self.assertFalse(attribution.is_readonly_shell_command(f'awk {option} script'))
        self.assertTrue(attribution.is_readonly_shell_command("awk -F: '{print $1}' file"))

    def test_reads_and_meta_tools_ignore_workspace_changes(self):
        trajectory = self._inspect([
            self._assistant({'name': 'Write', 'kind': 'edit', 'summary': 'old.py'}),
            self._assistant(
                {'name': 'read_file', 'kind': 'read'},
                {'name': 'run_command', 'kind': 'command', 'summary': 'rg -n value src'},
                {'name': 'Manage_Task', 'args': {'Action': '"list"'}},
                {'name': 'manage_subagents', 'summary': 'list'},
                {'name': 'swarm', 'args': {'action': 'models'}},
                {'name': 'invoke_subagent', 'args': {'TypeName': '"research"'}},
                {'name': 'Update_Focus'}, {'name': 'ListMcpResourcesTool'}, {'name': 'TodoWrite'},
            ),
        ], baseline=1)
        self.assertTrue(trajectory['available'])
        self.assertEqual(trajectory['mode'], 'none')
        self.assertEqual(attribution.attribute_step_changed_files(
            self.cwd, 'root', ['unrelated.py'], trajectory, parallel_group=True, norm_scope_paths=['src'],
        ), ([], []))
        unknown = self._inspect([self._assistant({'name': 'invoke_subagent', 'args': {'TypeName': 'code'}})])
        self.assertTrue(unknown['has_unknown_writer'])

    def test_missing_assistant_uses_snapshot_fallback(self):
        trajectory = self._inspect([self._assistant(), {'role': 'user'}], baseline=1)
        self.assertEqual(trajectory, {
            'available': False, 'mode': 'unavailable', 'edited_paths': [], 'edited_basenames': set(),
            'external_edited_paths': [],
            'has_mutating_command': False, 'has_unknown_writer': False,
        })
        self.assertEqual(
            attribution.attribute_step_changed_files(self.cwd, 'root', ['a.py'], trajectory), (['a.py'], None),
        )

    def test_edits_match_full_paths_and_deletions(self):
        steps = [
            {'name': 'edit_file', 'kind': 'edit', 'args': {'AbsolutePath': str(self.cwd / 'src/main.py')}},
            {'name': 'Write', 'kind': 'edit', 'input': {'file_path': 'src/other.py'}},
            {'name': 'apply_patch', 'kind': 'edit', 'input': (
                '*** Begin Patch\n*** Update File: src/old.py\n*** Move to: src/new.py\n'
                '*** Delete File: src/deleted.py\n*** Add File: src/added.py\n*** End Patch'
            )},
        ]
        trajectory = self._inspect([self._assistant(*steps)])
        self.assertEqual(trajectory['mode'], 'explicit_edits')
        self.assertEqual(trajectory['edited_paths'], [
            'src/added.py', 'src/deleted.py', 'src/main.py', 'src/new.py', 'src/old.py', 'src/other.py',
        ])
        own = ['src/main.py', 'src/deleted.py (已删除/还原)', 'src/new.py']
        self.assertEqual(attribution.attribute_step_changed_files(
            self.cwd, 'root', ['unrelated/main.py', *own, 'concurrent.py'], trajectory,
        ), (own, None))

    def test_fallback_basename_cannot_claim_edit_outside_workspace(self):
        summary = self._inspect([self._assistant({'name': 'Write', 'kind': 'edit', 'summary': 'same.py'})])
        outside = self._inspect([self._assistant(
            {'name': 'Write', 'kind': 'edit', 'summary': 'same.py', 'args': {'file_path': '../same.py'}},
        )])
        self.assertEqual(outside['external_edited_paths'], [str(self.base.resolve() / 'same.py')])
        self.assertEqual(outside['edited_basenames'], set())
        for trajectory, expected in [(summary, ['src/same.py']), (outside, [])]:
            self.assertEqual(attribution.attribute_step_changed_files(
                self.cwd, 'root', ['src/same.py', 'concurrent.py'], trajectory,
            ), (expected, None))

    def test_external_trajectory_keeps_full_paths_without_requiring_files_to_exist(self):
        other = self.base.resolve() / 'other'
        with patch.dict(os.environ, {'HOME': str(other)}):
            trajectory = self._inspect([self._assistant(
                {'name': 'apply_patch', 'input': (
                    f'*** Update File: {other}/old.py\n*** Move to: ../other/new.py\n'
                    '*** Delete File: ~/deleted.py'
                )},
                {'name': 'Write', 'summary': '../other/final.py'},
                {'name': 'Write', 'args': {'file_path': '../other/new.py'}},
                {'name': 'Write', 'args': {'file_path': 'local.py'}},
            )])
        self.assertEqual(trajectory['external_edited_paths'], [
            str(other / name) for name in ('old.py', 'new.py', 'deleted.py', 'final.py')
        ])
        self.assertEqual(trajectory['edited_paths'], ['local.py'])
        self.assertEqual(trajectory['edited_basenames'], {'local.py'})
        self.assertIsNone(attribution._external_path(self.cwd, 'local.py'))
        self.assertIsNone(attribution._external_path(self.cwd, '../workspace/local.py'))

    def test_external_scope_roots_group_git_worktree_and_bound_protected_paths(self):
        other = self.base.resolve() / 'other'
        (other / 'src').mkdir(parents=True)
        (other / '.git').write_text('gitdir: /unused\n', encoding='utf-8')
        home = self.base.resolve() / 'home'
        home.mkdir()
        with patch.dict(os.environ, {'HOME': str(home)}):
            roots = attribution.resolve_external_scope_roots(self.cwd, [
                '../other/src/new.py', str(other / 'src'), './inside.py',
                '/', '~', str(home / 'single.py'), '../ignored/file.py',
            ], max_roots=2)
            self.assertEqual(roots, {str(other): ['src/new.py', 'src'], str(home): ['single.py']})
            (home / 'single.py').mkdir()
            (home / 'single.py' / 'ignored.py').write_text('out of scope\n', encoding='utf-8')
            self.assertEqual(team_orchestrator._snapshot_workspace_files(
                home, scope_paths=['single.py'], external_scope=True,
            ), {})

    def test_external_scope_roots_allow_a_repo_directly_under_home(self):
        home = self.base.resolve() / 'home'
        repo = home / 'LarkAI'
        (repo / '.git').mkdir(parents=True)
        with patch.dict(os.environ, {'HOME': str(home)}):
            roots = attribution.resolve_external_scope_roots(self.cwd, ['~', '/', '~/LarkAI'])
        self.assertEqual(roots, {str(repo): ['.']})

    def test_truncated_patch_summary_uses_snapshot_without_other_session_claims(self):
        attribution.ActiveWorkspaceClaims.register_scope(self.cwd, 'other', ['concurrent.py'])
        for summary in ('a.py, b.py, c.py, d.py 等 6 个文件', 'a.py, b.py 等 6', 'a.py, b.py, …'):
            with self.subTest(summary=summary):
                trajectory = self._inspect([self._assistant(
                    {'name': 'apply_patch', 'kind': 'edit', 'summary': summary},
                )])
                self.assertTrue(trajectory['has_unknown_writer'])
                self.assertEqual(trajectory['mode'], 'shell_or_unknown')
                self.assertEqual(attribution.attribute_step_changed_files(
                    self.cwd, 'root', ['src/a.py', 'src/unlisted.py', 'concurrent.py'], trajectory,
                ), (['src/a.py', 'src/unlisted.py'], None))

    def test_mutating_shell_excludes_other_claims_but_keeps_own_evidence(self):
        claims = attribution.ActiveWorkspaceClaims
        claims.register_scope(self.cwd, 'other', ['parallel', 'own.py', 'direct.py'])
        claims.record_touched(self.cwd, 'other', ['old.py (已删除/还原)'])
        changes = ['own.py', 'direct.py', 'parallel/other.py', 'old.py (已删除/还原)', 'unclaimed.py']
        for command in ('python3 script.py', "sed -i '' 's/a/b/' own.py", 'echo hello > own.py'):
            with self.subTest(command=command):
                trajectory = self._inspect([self._assistant(
                    {'name': 'run_command', 'kind': 'command', 'summary': command},
                    {'name': 'Write', 'kind': 'edit', 'args': {'file_path': 'direct.py'}},
                )])
                self.assertTrue(trajectory['has_mutating_command'])
                self.assertEqual(attribution.attribute_step_changed_files(
                    self.cwd, 'root', changes, trajectory, norm_scope_paths=['own.py'],
                ), (['own.py', 'direct.py', 'unclaimed.py'], None))
                self.assertEqual(attribution.attribute_step_changed_files(
                    self.cwd, 'root', changes, trajectory, read_only=True,
                    parallel_group=True, norm_scope_paths=['own.py'],
                ), ([], None))

    def test_claims_use_real_workspace_and_expire_after_grace(self):
        claims = attribution.ActiveWorkspaceClaims
        alias = self.base / 'alias'
        alias.symlink_to(self.cwd, target_is_directory=True)
        with patch.object(attribution.time, 'monotonic', return_value=100.0) as clock:
            claims.register_scope(alias, 'active', ['src'])
            claims.record_touched(self.cwd, 'active', ['x.py (已删除/还原)'])
            claims.register_scope(self.cwd, 'self', ['own.py'])
            self.assertEqual(claims.other_sessions_claimed_paths(alias, 'self'), {'src', 'x.py'})
            self.assertEqual(claims.other_sessions_claimed_paths(self.base, 'self'), set())
            claims.release_session(self.cwd, 'active')
            clock.return_value = 114.99
            self.assertEqual(claims.other_sessions_claimed_paths(alias, 'self'), {'src', 'x.py'})
            self.assertEqual(
                claims.other_sessions_claimed_paths(alias, 'self', snapshot_started_at=99.0), {'src', 'x.py'},
            )
            self.assertEqual(
                claims.other_sessions_claimed_paths(alias, 'self', snapshot_started_at=101.0), set(),
            )
            clock.return_value = 115.0
            self.assertEqual(claims.other_sessions_claimed_paths(alias, 'self'), set())
            claims.register_scope(alias, 'active', ['new.py'])
            self.assertEqual(claims.other_sessions_claimed_paths(self.cwd, 'self'), {'new.py'})

    def test_unscoped_active_session_keeps_only_positive_attribution(self):
        claims = attribution.ActiveWorkspaceClaims
        changes = ['own.py', 'direct.py', 'concurrent.py']
        trajectory = self._inspect([self._assistant(
            {'name': 'run_command', 'summary': 'python3 script.py'},
            {'name': 'Write', 'args': {'file_path': 'direct.py'}},
        )])
        with patch.object(attribution.time, 'monotonic', return_value=100.0) as clock:
            claims.register_scope(self.cwd, 'other', [])
            self.assertTrue(claims.has_other_unscoped_active_session(self.cwd, 'root'))
            self.assertFalse(claims.has_other_unscoped_active_session(self.cwd, 'other'))
            claims.release_session(self.cwd, 'other')
            clock.return_value = 105.0
            self.assertFalse(claims.has_other_unscoped_active_session(self.cwd, 'root'))
            for scopes, expected in [(['own.py'], ['own.py', 'direct.py']), ([], ['direct.py'])]:
                self.assertEqual(attribution.attribute_step_changed_files(
                    self.cwd, 'root', changes, trajectory, norm_scope_paths=scopes, snapshot_started_at=99.0,
                ), (expected, None))
            self.assertFalse(claims.has_other_unscoped_active_session(
                self.cwd, 'root', snapshot_started_at=101.0,
            ))
            clock.return_value = 115.0
            self.assertFalse(claims.has_other_unscoped_active_session(
                self.cwd, 'root', snapshot_started_at=99.0,
            ))

    def test_external_only_scope_does_not_register_an_unscoped_local_writer(self):
        claims = attribution.ActiveWorkspaceClaims
        external = str(self.base.resolve() / 'external' / 'copy.py')
        claims.register_scope(self.cwd, 'external', [external, '../external/update.py'])
        self.assertFalse(claims.has_other_unscoped_active_session(self.cwd, 'root'))
        claims.record_touched(self.cwd, 'external', [])
        self.assertFalse(claims.has_other_unscoped_active_session(self.cwd, 'root'))

        claims.register_scope(self.cwd, 'mixed', [external, 'local.py'])
        self.assertEqual(claims.other_sessions_claimed_paths(self.cwd, 'root'), {'local.py'})
        self.assertFalse(claims.has_other_unscoped_active_session(self.cwd, 'root'))
        claims.register_scope(self.cwd, 'unscoped', [])
        self.assertTrue(claims.has_other_unscoped_active_session(self.cwd, 'root'))

    def test_edit_then_targeted_tests_does_not_claim_unrelated_changes(self):
        for command in ('python3 -B -m unittest tests.test_example', 'rg -n pattern file && make test-py T=test_example'):
            with self.subTest(command=command):
                trajectory = self._inspect([self._assistant(
                    {'name': 'Write', 'args': {'path': 'src/main.py'}},
                    {'name': 'exec_command', 'args': {'cmd': command}},
                )])
                self.assertEqual(attribution.attribute_step_changed_files(
                    self.cwd, 'root', ['src/main.py', 'src/within.py', 'outside.py'], trajectory,
                    norm_scope_paths=['src'],
                ), (['src/main.py', 'src/within.py'], None))

    def test_raw_host_records_recover_full_inputs_and_hidden_calls(self):
        patch_text = '*** Begin Patch\n*** Update File: new/target.py\n*** End Patch'
        long_command = "rg -n '" + "a" * 180 + "' file"
        fixtures = {
            'antigravity': ('agy', '_agy_file_caches', [
                {'type': 'PLANNER_RESPONSE', 'created_at': 10, 'tool_calls': [
                    {'name': 'run_command', 'args': {'CommandLine': json.dumps('touch unrelated.py')}},
                ]},
                {'type': 'PLANNER_RESPONSE', 'created_at': 30, 'tool_calls': [
                    {'name': 'run_command', 'args': {'CommandLine': json.dumps(long_command)}},
                ]},
                {'type': 'PLANNER_RESPONSE', 'created_at': 31, 'tool_calls': [
                    {'name': 'edit_file', 'args': {'TargetFile': json.dumps(str(self.cwd / 'new/target.py'))}},
                ]},
            ], 'run_command', 'command', 'rg -n …'),
            'codex': ('codex', '_codex_file_caches', [
                {'type': 'response_item', 'timestamp': 10, 'payload': {
                    'type': 'function_call', 'name': 'exec_command', 'arguments': json.dumps({'cmd': 'touch unrelated.py'}),
                }},
                {'type': 'response_item', 'timestamp': 30, 'payload': {
                    'type': 'function_call', 'name': 'exec_command', 'arguments': json.dumps({'cmd': long_command}),
                }},
                # This record is grouped under a previous visible assistant message.
                {'type': 'response_item', 'timestamp': 31, 'payload': {
                    'type': 'custom_tool_call', 'name': 'apply_patch', 'input': patch_text,
                }},
            ], 'exec_command', 'command', 'rg -n …'),
            'claude': ('claude', '_claude_file_caches', [
                {'type': 'assistant', 'timestamp': 30, 'message': {'content': [
                    {'type': 'tool_use', 'name': 'Write', 'input': {'file_path': str(self.cwd / 'new/target.py')}},
                ]}},
            ], 'Write', 'edit', 'target.py'),
        }
        for host, (prefix, cache_name, records, name, kind, summary) in fixtures.items():
            with self.subTest(host=host):
                file = self.base / f'{host}.jsonl'
                file.write_text(''.join(json.dumps(row) + '\n' for row in records), encoding='utf-8')
                board = SimpleNamespace(
                    sessions={'worker': {'provider': host}},
                    **{cache_name: {f'{prefix}:worker:root': {'path': file}}},
                )
                trajectory = self._inspect([
                    self._assistant(when=10),
                    {'role': 'user', 'timestamp': 20},
                    self._assistant({'name': name, 'kind': kind, 'summary': summary}, when=30),
                    self._assistant(when=40),
                ], board=board, baseline=1)
                self.assertEqual(trajectory['mode'], 'explicit_edits')
                self.assertEqual(trajectory['edited_paths'], ['new/target.py'])


class OrchestratorWriteAttributionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        _persistent_fixture(self, root)
        self.data = root / 'data'
        self.data.mkdir()
        self.repo = root / 'repo'
        self.repo.mkdir()
        for module, key, value in (
            (paths, 'DATA_DIR', self.data),
            (paths, 'FOLLOWUP_REQUESTS_FILE', self.data / 'followups.json'),
            (session_hosts, 'DATA_DIR', self.data),
            (session_hosts, 'DB', self.data / 'session-hosts.sqlite3'),
        ):
            replacement = patch.object(module, key, value)
            replacement.start()
            self.addCleanup(replacement.stop)
        teams._invalidate_cache()
        self.addCleanup(teams._invalidate_cache)
        attribution.ActiveWorkspaceClaims.clear_all()
        self.addCleanup(attribution.ActiveWorkspaceClaims.clear_all)
        self.board = Board(('127.0.0.1', 0), Handler)
        self.addCleanup(self.board.server_close)
        self.board.available_models = Mock(return_value=[])
        self.sid = '8b57e694-e022-42a8-99a2-d11f5f6cf809'
        self.cfg = teams.daily_dev_preset()
        self.lead = next(role for role in self.cfg['roles'] if role['id'] == 'lead')
        self.board.sessions[self.sid] = {
            'session_id': self.sid, 'provider': 'antigravity', 'title': '工作区归因回归',
            'cwd': str(self.repo), 'created_at': time.time(), 'status': 'completed',
        }
        teams.enable_team_session(self.sid, self.cfg, data_dir=self.data)

    def _audit(self, result, *, initial=None, round_number=1, prompt='为什么还会出现多条记录？'):
        return team_orchestrator._audit_closing_reply(
            self.board, self.sid, self.cfg, self.lead, result, self.cfg['final_gate'], str(self.repo),
            user_goal=prompt, turn_user_text=prompt, turn_start_seq=0,
            initial_workspace=initial or {}, round_number=round_number, stop_event=None,
        )

    @staticmethod
    def _git(cwd, *args):
        return subprocess.run(['git', '-C', str(cwd), *args], check=True, capture_output=True).stdout

    def _run_convergence_flow(self, worker, *, limit=3):
        self.cfg['max_role_cycles'] = limit
        self.cfg['final_gate']['enabled'] = False
        teams.enable_team_session(self.sid, self.cfg, data_dir=self.data)
        prompt = '实现并验证 Git 状态归因'
        start = teams.append_ledger_entry(self.sid, 'user', prompt)
        status = team_orchestrator._run_dynamic_flow(
            self.board, self.sid, self.cfg, self.lead, prompt,
            turn_start_seq=start, worker_executor=worker, resume_frame={},
        )
        return status, teams.list_ledger_entries(self.sid, after_seq=start)

    def _commit_fixture(self, checkout, name, value):
        (checkout / name).write_text(value, encoding='utf-8')
        self._git(checkout, 'add', '--', name)
        self._git(checkout, '-c', 'user.name=Test', '-c', 'user.email=test@example.test', 'commit', '-qm', name)
        self.assertEqual(self._git(checkout, 'status', '--porcelain'), b'')
        return self._git(checkout, 'rev-parse', 'HEAD').decode().strip()

    def test_dynamic_convergence_records_clean_commits_in_current_and_linked_worktrees(self):
        checkout = self.repo.resolve()
        self._git(checkout, 'init', '-q')
        self._commit_fixture(checkout, 'core.py', 'value = 0\n')
        linked = checkout.parent / 'external worktree'
        self._git(checkout, 'worktree', 'add', '--detach', str(linked), 'HEAD')
        rounds = [checkout] * 3 + [linked] * 3
        committed = []

        def worker(role, _prompt, _instruction):
            if role['id'] == 'lead':
                if len(committed) == len(rounds):
                    return '六轮提交均已核对。', self.sid
                return '<tower-delegate to="coder" mode="code" slice="core">更新核心代码</tower-delegate>', self.sid
            target = rounds[len(committed)]
            committed.append(self._commit_fixture(target, 'core.py', f'value = {len(committed) + 1}\n'))
            return '提交完成。<tower-step-status>ok</tower-step-status>', 'coder'

        status, entries = self._run_convergence_flow(worker)
        self.assertEqual(status, 'completed')
        self.assertEqual(len(committed), 6)
        self.assertFalse(any(e['meta'].get('soft_convergence_nudge') for e in entries))
        replies = [e['meta'] for e in entries if e['entry_kind'] == 'role_reply' and e['role_id'] == 'coder']
        self.assertEqual([meta['changed_files'] for meta in replies], [['core.py']] * 3 + [[]] * 3)
        self.assertEqual([meta.get('external_changed_files', []) for meta in replies],
                         [[]] * 3 + [[str(linked / 'core.py')]] * 3)
        self.assertEqual([meta['commit_deltas'] for meta in replies], [
            [{'sha': sha, 'files': ['core.py'], 'worktree': str(target) if target == linked else None}]
            for sha, target in zip(committed, rounds)
        ])
        self.assertTrue(all(team_orchestrator._write_receipt_files({'meta': meta}, {})[0] for meta in replies))

    def test_dynamic_convergence_allows_targeted_code_repair_by_same_worker(self):
        self._git(self.repo, 'init', '-q')
        self._commit_fixture(self.repo, 'precision.py', 'precision = 2\n')
        runs = []

        def worker(role, _prompt, instruction):
            if role['id'] == 'lead':
                if len(runs) < 2:
                    return '<tower-delegate to="coder" mode="ops" scope="precision.py">执行精度回归</tower-delegate>', self.sid
                if len(runs) == 2:
                    self.assertIn('test_rounding', instruction)
                    return '<tower-delegate to="coder" mode="code" scope="precision.py">修复精度断言</tower-delegate>', self.sid
                return '定向修复和回归完成。', self.sid
            mode = role.get('action_mode')
            runs.append(mode)
            if mode == 'ops':
                return 'FAILED tests/test_precision.py::test_rounding', 'coder'
            self._commit_fixture(self.repo, 'precision.py', 'precision = 4\n')
            return '1 passed <tower-step-status>ok</tower-step-status>', 'coder'

        status, entries = self._run_convergence_flow(worker, limit=2)
        self.assertEqual(status, 'completed')
        self.assertEqual(runs, ['ops', 'ops', 'code'])
        self.assertTrue(any(e['meta'].get('commit_deltas') for e in entries))

    def test_canceled_step_retains_committed_files_and_receipt(self):
        self._git(self.repo, 'init', '-q')
        (self.repo / 'core.py').write_text('value = 0\n', encoding='utf-8')
        canceled = Event()
        commits = []
        coder = next(role for role in self.cfg['roles'] if role['id'] == 'coder')

        def worker(*_):
            commits.append(self._commit_fixture(self.repo, 'core.py', 'value = 1\n'))
            canceled.set()
            return '', 'coder'

        with self.assertRaises(team_orchestrator._SubtaskCanceledByCoordinator) as caught:
            team_orchestrator._execute_role_step(
                self.board, self.sid, self.cfg, coder, '实现核心代码',
                worker_executor=worker, cancel_event=canceled, scope_paths=['core.py'],
            )
        changes = caught.exception.step_changes
        self.assertEqual(changes['changed_files'], ['core.py'])
        self.assertEqual(changes['commit_deltas'], [{'sha': commits[0], 'files': ['core.py'], 'worktree': None}])

    def test_dynamic_convergence_nudges_once_then_pauses_unchanged_dispatch(self):
        runs = []
        nudge_feedback = []

        def worker(role, _prompt, instruction):
            if role['id'] == 'lead':
                if '已向主控请求调整' in instruction:
                    nudge_feedback.append(instruction)
                return '<tower-delegate to="coder" mode="code" slice="core">更新核心代码</tower-delegate>', self.sid
            runs.append(instruction)
            return 'FAILED tests/test_precision.py::test_rounding', 'coder'

        status, entries = self._run_convergence_flow(worker)
        self.assertEqual(status, 'paused_checkpoint')
        self.assertEqual(len(runs), 2)
        self.assertEqual(len(nudge_feedback), 1)
        nudges = [e['meta'] for e in entries if e['meta'].get('soft_convergence_nudge')]
        self.assertEqual(len(nudges), 1)
        self.assertEqual(nudges[0]['stall_count'], 2)
        self.assertFalse(nudges[0]['has_state_mutation'])
        self.assertEqual(nudges[0]['failure_signature']['key'], 'tests/test_precision.py::test_rounding')
        checkpoint = teams.public_session_info(self.sid, data_dir=self.data)['checkpoint']
        self.assertEqual(checkpoint['kind'], 'convergence_guard')
        self.assertEqual(checkpoint['stall_kind'], 'role_stall')
        self.assertIn('再次派发同一工作', checkpoint['reason'])

    def _assert_later_dispatches_respect_convergence(self, *, writer):
        stalled_role = 'coder' if writer else 'ops'
        healthy_role = 'coder' if writer else 'researcher'
        mode = 'code' if writer else 'ops'
        stalled = (
            f'<tower-delegate to="{stalled_role}" mode="{mode}" slice="precision" scope="precision.py">'
            '复查精度</tower-delegate>'
        )
        healthy = f'<tower-delegate to="{healthy_role}" slice="other" scope="other.py">检查旁路</tower-delegate>'
        independent = (
            f'<tower-delegate to="{stalled_role}" mode="{mode}" slice="independent" scope="independent.py">'
            '检查独立范围</tower-delegate>'
        )
        waves = iter((stalled, stalled, healthy + stalled * 2 + independent, healthy + stalled))
        calls, feedback = [], []

        def worker(role, _prompt, instruction):
            if role['id'] == 'lead':
                feedback.append(instruction)
                return next(waves), self.sid
            calls.append(instruction)
            if instruction == '复查精度':
                return 'FAILED tests/test_precision.py::test_rounding', stalled_role
            return '定向测试 1 passed <tower-step-status>ok</tower-step-status>', role['id']

        status, entries = self._run_convergence_flow(worker)
        self.assertEqual(status, 'paused_checkpoint')
        self.assertEqual(calls, ['复查精度', '复查精度', '检查旁路', '检查独立范围', '检查旁路'])
        flag = 'soft_convergence_nudge' if writer else 'redundant_ops_retry_blocked'
        nudges = [e for e in entries if e['meta'].get(flag)]
        self.assertEqual(len(nudges), 1)
        self.assertEqual(len(feedback), 4)
        self.assertIn(nudges[0]['text'], feedback[-1])
        self.assertIn('已跳过同一波次内重复派发', feedback[-1])
        checkpoint = teams.public_session_info(self.sid, data_dir=self.data)['checkpoint']
        self.assertEqual((checkpoint['kind'], checkpoint['stall_kind'], checkpoint['stall_count']),
                         ('convergence_guard', 'role_stall', 2))
        self.assertEqual(checkpoint['pending_instruction'], '复查精度')

    def test_write_batch_lookahead_honors_later_nudge_and_hard_pause(self):
        self._assert_later_dispatches_respect_convergence(writer=True)

    def test_nonwrite_batch_lookahead_honors_redundant_ops_nudge_and_hard_pause(self):
        self._assert_later_dispatches_respect_convergence(writer=False)

    def test_three_waves_of_cross_repo_work_and_concurrent_edits_do_not_pause(self):
        core = self.repo.parent.resolve() / 'core'
        lark = self.repo.parent.resolve() / 'lark'
        for repo in (self.repo, core, lark):
            repo.mkdir(exist_ok=True)
            self._git(repo, 'init', '-q')
        rounds = [
            ('core-contract', '../core/core.py', core / 'core.py', '定向测试 18 项通过。'),
            ('tower-runbook-bridge', 'bridge.py', self.repo / 'bridge.py',
             '通过默认 0.8 秒超时的 loopback 桥接发送。定向测试 15 项通过。'),
            ('larkai-doc-ref-index', '../lark/index.py', lark / 'index.py', '定向测试 13 项通过。'),
            ('larkai-wiring', '', lark / 'wiring.py', '合龙接线完成。'),
        ]
        self.cfg['max_role_cycles'] = 3
        self.cfg['final_gate']['enabled'] = False
        teams.enable_team_session(self.sid, self.cfg, data_dir=self.data)
        pending = iter(rounds)
        worker_calls, observed_stalls = [], []
        transcripts = {}
        claims = attribution.ActiveWorkspaceClaims
        observe = team_orchestrator._ConvergenceTracker.observe_wave

        def worker(role, _full_prompt, instruction):
            if role['id'] == 'lead':
                plan = next(pending, None)
                if plan is None:
                    return '已汇总全部回执。', self.sid
                label, scope, _, _ = plan
                scope_attr = f' scope="{scope}"' if scope else ''
                return f'<tower-delegate to="coder" slice="{label}"{scope_attr}>{label}</tower-delegate>', self.sid
            idx = len(worker_calls)
            label, _, target, reply = rounds[idx]
            self.assertEqual(instruction, label)
            worker_calls.append(label)
            target.write_text(f'work for {label}\n', encoding='utf-8')
            if idx in (1, 2):
                claims.register_scope(self.repo, 'other-session', [])
                (self.repo / 'concurrent.py').write_text(f'parallel change {label}\n', encoding='utf-8')
            sid = f'coder-wave-{idx}'
            tools = [{'name': 'exec_command', 'args': {'cmd': 'python3 -m unittest tests.test_changes'}}]
            if idx in (1, 3):
                tools.insert(0, {'name': 'apply_patch', 'input': f'*** Add File: {target}\n'})
            transcripts[sid] = {'messages': [{'role': 'assistant', 'tool_steps': tools}]}
            return reply, sid

        def observe_wave(tracker, steps, passed):
            productive = observe(tracker, steps, passed)
            if steps:
                observed_stalls.append(tracker.role_stall_counts.get('coder'))
            return productive

        with (
            patch.object(attribution, 'read_raw_host_transcript', side_effect=lambda _, sid: transcripts.get(sid)),
            patch.object(team_orchestrator._ConvergenceTracker, 'observe_wave', new=observe_wave),
        ):
            team_orchestrator.start_team_turn(self.board, self.sid, prompt='实现跨仓桥接并验证改动', worker_executor=worker)
            deadline = time.monotonic() + 6.0
            while team_orchestrator.is_team_run_active(self.sid) and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertFalse(team_orchestrator.is_team_run_active(self.sid))

        pub = teams.public_session_info(self.sid, data_dir=self.data)
        self.assertEqual(pub['status'], 'idle', pub['last_error'])
        self.assertEqual(worker_calls, [plan[0] for plan in rounds])
        self.assertEqual(observed_stalls, [0, 0, 0, 0])
        entries = teams.list_ledger_entries(self.sid)
        self.assertFalse(any(entry['entry_kind'] == 'checkpoint' for entry in entries))
        replies = [entry['meta'] for entry in entries if entry['entry_kind'] == 'role_reply' and entry['role_id'] == 'coder']
        self.assertEqual([meta['changed_files'] for meta in replies], [[], ['bridge.py'], [], []])
        self.assertEqual([meta.get('external_changed_files', []) for meta in replies],
                         [[str(core / 'core.py')], [], [str(lark / 'index.py')], [str(lark / 'wiring.py')]])

    def test_external_revert_keeps_snapshot_suffix_and_deduplicates_tool_path(self):
        other = self.repo.parent.resolve() / 'external'
        other.mkdir()
        target = other / 'delete.py'
        target.write_text('to delete\n', encoding='utf-8')
        self._git(other, 'init', '-q')
        (other / 'outside.py').write_text('outside scope\n', encoding='utf-8')

        def worker(*_):
            target.unlink()
            (other / 'outside.py').write_text('other concurrent changes\n', encoding='utf-8')
            return '已删除目标文件。', self.sid

        tools = [{'name': 'apply_patch', 'input': f'*** Delete File: {target}\n'}]
        transcript = {'messages': [{'role': 'assistant', 'tool_steps': tools}]}
        with patch.object(attribution, 'read_raw_host_transcript', return_value=transcript):
            result = team_orchestrator._execute_role_step(
                self.board, self.sid, self.cfg, self.lead, '删除外部文件',
                worker_executor=worker, scope_paths=['../external/delete.py'],
            )
        self.assertEqual(result['external_changed_files'], [f'{target} (已删除/还原)'])
        self.assertEqual(result['reply_meta']['external_changed_files'], result['external_changed_files'])
        self.assertIn(str(target), team_orchestrator._format_delegation_feedback(self.lead, result))

    def test_gate_counts_external_changes_without_passing_paths_to_local_git_diff(self):
        self._git(self.repo, 'init', '-q')
        local = self.repo / 'tracked.py'
        local.write_text('original\n', encoding='utf-8')
        self._git(self.repo, 'add', 'tracked.py')
        self._git(self.repo, '-c', 'user.email=test@example.com', '-c', 'user.name=Test', 'commit', '-qm', 'base')
        local.write_text('updated\n', encoding='utf-8')
        ext = str(self.repo.parent.resolve() / 'external' / 'tracked.py')
        workspace = team_orchestrator._snapshot_workspace_files(self.repo)
        with patch.object(team_orchestrator.subprocess, 'run', wraps=subprocess.run) as run:
            self.assertEqual(team_orchestrator._measure_turn_change_scope(
                self.repo, {}, workspace, ['tracked.py'],
            ), (1, 2))
            self.assertEqual(run.call_args.args[0][-2:], ['--', 'tracked.py'])
            run.reset_mock()
            self.assertEqual(team_orchestrator._measure_turn_change_scope(
                self.repo, {}, workspace, ['tracked.py', ext],
            ), (2, None))
            self.assertEqual(team_orchestrator._measure_turn_change_scope(
                self.repo, {}, {}, [ext],
            ), (1, None))
            run.assert_not_called()

        teams.append_ledger_entry(self.sid, 'role_reply', '已更新外部仓库。', role_id='coder', meta={
            'permission_mode': 'write', 'changed_files': [], 'external_changed_files': [ext],
        })
        result = {'clean_reply': '已完成跨仓修改。', 'changed_files': [], 'reply_meta': {'host': 'antigravity'}}
        with patch.object(final_gate, 'evaluate', return_value={'verdict': 'PASS', 'summary': '已核对'}) as evaluate:
            audit = self._audit(result, prompt='完成跨仓修改并验收。')
        self.assertEqual(audit['gate_tier'], 'light')
        self.assertEqual(evaluate.call_args.kwargs['workspace_status'], [f'跨仓变更 {ext}'])
        self.assertEqual(evaluate.call_args.kwargs['receipts'][0]['changed_files'], [ext])

    def test_read_only_step_does_not_snapshot_workspace(self):
        def worker(*_):
            (self.repo / 'external.py').write_text('from another session\n', encoding='utf-8')
            return '查到归因逻辑了。', None

        with patch.object(team_orchestrator, '_snapshot_workspace_files') as snapshot:
            result = team_orchestrator._execute_role_step(
                self.board, self.sid, self.cfg, dict(self.lead, permission_mode='read_only'), '只读查证',
                worker_executor=worker, dynamic_controller=True,
            )
        snapshot.assert_not_called()
        self.assertEqual(result['changed_files'], [])
        self.assertEqual(result['reply_meta']['changed_files'], [])

    def test_workspace_status_only_includes_attributed_deletions(self):
        initial = {'own.py': ('FS', 10, 20), 'concurrent.py': ('FS', 10, 30)}
        format_status = team_orchestrator._format_workspace_status
        self.assertEqual(
            format_status(initial, {}, allowed_paths=['own.py (已删除/还原)']),
            ['D own.py'],
        )
        self.assertEqual(format_status(initial, {}, allowed_paths=[]), [])

    def test_writable_lead_read_and_rg_skip_gate_during_concurrent_write(self):
        initial = team_orchestrator._snapshot_workspace_files(str(self.repo))

        def worker(*_):
            (self.repo / 'concurrent.py').write_text('other session\n', encoding='utf-8')
            return '档案沿用全局进度，后台记录需要归并到原会话。', self.sid

        transcript = {'messages': [{'role': 'assistant', 'tool_steps': [
            {'name': 'read_file', 'kind': 'read', 'summary': 'team_orchestrator.py'},
            {'name': 'run_command', 'kind': 'command', 'summary': 'rg -n def tatai/core/team_orchestrator.py'},
        ]}]}
        with patch.object(attribution, 'read_raw_host_transcript', return_value=transcript):
            result = team_orchestrator._execute_role_step(
                self.board, self.sid, self.cfg, dict(self.lead, permission_mode='write'),
                '为什么还会出现多条记录？', worker_executor=worker, dynamic_controller=True,
            )
        self.assertEqual(result['changed_files'], [])
        self.assertTrue((self.repo / 'concurrent.py').exists())
        with patch.object(final_gate, 'evaluate') as evaluate:
            self.assertIsNone(self._audit(result, initial=initial))
        evaluate.assert_not_called()

    def test_heavy_delivery_forces_full_with_no_attributed_changes(self):
        (self.repo / 'concurrent.py').write_text('other session\n', encoding='utf-8')
        result = {
            'clean_reply': '部署已完成，客户端已重启。', 'changed_files': [],
            'reply_meta': {'host': 'antigravity'},
        }

        # Existing integrations and mocks may still implement the older signature.
        def evaluate(target, cwd, *, user_goal, items, receipts, workspace_status, draft,
                     turn_user_prompt, user_confirmations, stop_event):
            self.assertEqual(target['gate_tier'], 'light')
            self.assertEqual(workspace_status, [])
            return {'verdict': 'PASS', 'summary': '已核对部署回执'}

        with patch.object(final_gate, 'evaluate', new=evaluate):
            audit = self._audit(result, prompt='请直接部署安装。')
        self.assertEqual(audit['gate_tier'], 'light')

    def test_gate_filters_workspace_and_preserves_prior_passed_items(self):
        self._git(self.repo, 'init', '-q')
        self._git(self.repo, '-c', 'user.name=Test', '-c', 'user.email=test@example.com',
                  'commit', '--allow-empty', '-qm', 'baseline')
        initial = team_orchestrator._snapshot_workspace_files(str(self.repo))
        (self.repo / 'own.py').write_text('own session\n', encoding='utf-8')
        (self.repo / 'concurrent.py').write_text('other session\n', encoding='utf-8')
        teams.upsert_acceptance_items(self.sid, ['必须完成本机验签', '必须完成线上校验'])
        items = {item['text']: item['item_key'] for item in teams.list_acceptance_items(self.sid)}
        first_seq = teams.append_ledger_entry(
            self.sid, 'role_reply', '严格验签退出码 0', role_id='ops',
            meta={'permission_mode': 'standard', 'changed_files': ['own.py']},
        )
        passed = {'item_key': items['必须完成本机验签'], 'evidence': f'回执 #{first_seq} 严格验签退出码 0'}
        issue = {
            'category': 'unmet_criterion', 'item_key': items['必须完成线上校验'],
            'reason': '缺线上截图', 'action_required': 'needs_execution',
        }
        audits = iter([
            {'verdict': 'REJECT', 'summary': '本机验签已确认，线上证据待补', 'hard_issues': [issue],
             'item_updates': [dict(passed, status='passed')]},
            {'verdict': 'PASS', 'summary': '全部证据已核对', 'hard_issues': [], 'item_updates': []},
        ])
        observed = []

        def evaluate(target, cwd, *, prior_gate_anchors, **kwargs):
            observed.append(prior_gate_anchors)
            self.assertEqual(kwargs['workspace_status'], ['?? own.py'])
            return next(audits)

        result = {'clean_reply': '安装完成。', 'changed_files': [], 'reply_meta': {'host': 'antigravity'}}
        with patch.object(final_gate, 'evaluate', new=evaluate):
            first = self._audit(result, initial=initial, prompt='请部署并验收。')
            teams.append_ledger_entry(
                self.sid, 'role_reply', '已补充线上截图，页面和资源返回 HTTP 200。',
                role_id='ops', meta={'permission_mode': 'standard', 'changed_files': []},
            )
            second = self._audit(result, initial=initial, round_number=2, prompt='请部署并验收。')
        persisted = dict(passed, item_text='必须完成本机验签')
        self.assertEqual(first['passed_items'], [persisted])
        self.assertEqual(second['gate_verdict'], 'PASS')
        self.assertEqual(observed, [[], [{
            'round': 1, 'verdict': 'REJECT', 'summary': first['summary'],
            'passed_items': [persisted],
            'hard_issues': [{key: issue[key] for key in ('category', 'item_key', 'reason')}],
        }]])
        ledger = teams.list_ledger_entries(self.sid)
        self.assertEqual(next(row['meta']['passed_items'] for row in ledger if row['entry_kind'] == 'gate'), [persisted])



class CowSliceResultRebaseTests(unittest.TestCase):
    def test_missing_or_none_scoped_paths_preserve_full_changed_files_fallback(self):
        with tempfile.TemporaryDirectory() as cwd:
            for explicit_none in (False, True):
                with self.subTest(explicit_none=explicit_none):
                    res = {'changed_files': ['src/a.py']}
                    if explicit_none:
                        res['reply_meta'] = {'scoped_changed_files': None,
                                             'external_changed_files': [cwd + '/src/b.py']}
                    else:
                        res['external_changed_files'] = [cwd + '/src/b.py']
                    team_orchestrator._rebase_cow_slice_result_to_workspace(res, cwd)
                    self.assertIsNone(res.get('scoped_changed_files'))
                    self.assertIsNone(res['reply_meta'].get('scoped_changed_files'))
                    self.assertEqual(team_orchestrator._step_changed_files(res, scoped=True, cwd=cwd),
                                     ['src/a.py', 'src/b.py'])

    def test_parent_workspace_paths_rebase_and_sibling_edits_do_not_leak(self):
        with tempfile.TemporaryDirectory() as tmp:
            _persistent_fixture(self, Path(tmp))
            cwd = str(Path(tmp) / 'repo')
            Path(cwd).mkdir()
            alias = Path(tmp) / 'alias'
            alias.symlink_to(cwd, target_is_directory=True)
            outside = str(Path(tmp) / 'external/service.py')
            res = {'changed_files': ['src/own.py', 'src/sibling.py', 'shared.py'], 'reply_meta': {
                'external_changed_files': [str(alias / 'src/own.py'), cwd + '/src/sibling.py',
                                           cwd + '/src/deleted.py (已删除/还原)', outside],
                'scoped_changed_files': ['src/own.py', 'src/sibling.py'],
                'commit_deltas': [{'sha': 'x', 'worktree': str(alias), 'files': ['src/own.py', 'src/sibling.py']},
                                  {'sha': 'y', 'worktree': str(Path(tmp) / 'external'), 'files': ['service.py']}],
            }}
            result = team_orchestrator._rebase_cow_slice_result_to_workspace(
                res, cwd, slice_scope=['src/own.py', 'src/deleted.py'], sibling_scopes=[['src/sibling.py']])
            self.assertIs(result, res)
            self.assertEqual(res['changed_files'], ['src/own.py', 'shared.py', 'src/deleted.py (已删除/还原)'])
            self.assertEqual(res['scoped_changed_files'], ['src/own.py', 'src/deleted.py (已删除/还原)'])
            self.assertEqual(res['external_changed_files'], [os.path.realpath(outside)])
            self.assertEqual(res['reply_meta']['changed_files'], res['changed_files'])
            self.assertEqual(res['reply_meta']['external_changed_files'], res['external_changed_files'])
            self.assertEqual(res['commit_deltas'][0], {'sha': 'x', 'worktree': None, 'files': ['src/own.py']})
            self.assertEqual(res['commit_deltas'][1]['worktree'], str(Path(tmp) / 'external'))
            self.assertEqual(res['commit_deltas'][1]['files'], ['service.py'])
            self.assertEqual(team_orchestrator._step_changed_files(res, cwd=cwd),
                             [*res['changed_files'], os.path.realpath(outside)])

    def test_own_scope_wins_overlap_and_broad_sibling_does_not_remove_paths(self):
        with tempfile.TemporaryDirectory() as cwd:
            res = {'changed_files': ['src/shared.py', 'src/other.py'], 'external_changed_files': [cwd + '/src/direct.py']}
            team_orchestrator._rebase_cow_slice_result_to_workspace(
                res, cwd, slice_scope=['src'], sibling_scopes=[['src/shared.py'], ['.']])
            self.assertEqual(res['changed_files'], ['src/shared.py', 'src/other.py', 'src/direct.py'])
            res = {'changed_files': ['src/a.py']}
            team_orchestrator._rebase_cow_slice_result_to_workspace(res, cwd, sibling_scopes=[['src']])
            self.assertEqual(res['changed_files'], ['src/a.py'])

    def test_metadata_and_top_level_paths_merge_and_rebase_is_idempotent(self):
        with tempfile.TemporaryDirectory() as cwd:
            res = {'changed_files': ['src/a.py'], 'external_changed_files': [cwd + '/src/b.py'],
                   'reply_meta': {'changed_files': ['src/c.py'], 'external_changed_files': [cwd + '/src/d.py']}}
            rebase = team_orchestrator._rebase_cow_slice_result_to_workspace
            rebase(res, cwd, slice_scope=['src'])
            self.assertEqual(res['changed_files'], ['src/a.py', 'src/c.py', 'src/b.py', 'src/d.py'])
            self.assertEqual(res['external_changed_files'], [])
            before = json.loads(json.dumps(res))
            self.assertEqual(rebase(res, cwd, slice_scope=['src']), before)


if __name__ == '__main__':
    unittest.main()
