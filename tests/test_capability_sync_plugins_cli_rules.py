from pathlib import Path
import json
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

from tatai.core.capability_sync import plugins_cli_rules as sync


class CapabilityExtrasTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.home = self.root / 'home'
        self.repos = self.root / 'repos'

    def write(self, path, contents):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(contents.encode() if isinstance(contents, str) else contents)
        return path

    def plugin(self, scope='personal', name='sample', host='codex', **extra):
        root = self.repos / scope / 'plugins' / name
        self.write(root / 'plugin.json', json.dumps({'name': name, 'host': host, **extra}))
        self.write(root / 'README.md', 'original')
        return root

    def project(self, ledger=None, **kwargs):
        return sync.sync_host_plugins(
            self.repos, home=self.home, managed_links={} if ledger is None else ledger, **kwargs,
        )

    def path(self, host='codex', name='sample'):
        return self.home / sync._PLUGIN_DIRS[host] / name

    def test_plugin_projects_declared_hosts_and_collects_local_edits(self):
        source = self.plugin(host=['codex', 'claude'])
        self.plugin('company', 'internal', 'antigravity')
        report = self.project({'skill': {'kind': 'skill'}}, enabled_scopes=('personal',))
        self.assertEqual(set(report['projected']), {str(self.path()), str(self.path('claude'))})
        self.assertFalse(self.path('antigravity', 'internal').exists())
        self.assertIn('skill', report['managed_links'])
        self.assertEqual(self.path().joinpath('README.md').read_text(), 'original')
        self.write(self.path() / 'README.md', 'host edit')
        report = self.project(report['managed_links'], enabled_scopes=('personal',), direction='collect')
        self.assertEqual(report['collected'], [{'scope': 'personal', 'name': 'sample'}])
        self.assertEqual((source / 'README.md').read_text(), 'host edit')
        report = self.project(report['managed_links'], enabled_scopes=('personal',), direction='project')
        self.assertEqual(self.path('claude').joinpath('README.md').read_text(), 'host edit')
        self.assertFalse(report['errors'])

    def test_plugin_protects_local_and_remote_divergent_edits(self):
        source = self.plugin()
        report = self.project()
        self.write(source / 'README.md', 'remote')
        self.write(self.path() / 'README.md', 'local')
        conflict = self.project(report['managed_links'])
        self.assertEqual(conflict['conflicts'][0]['reason'], 'simultaneous_edits')
        self.assertEqual((source / 'README.md').read_text(), 'remote')
        self.assertEqual(self.path().joinpath('README.md').read_text(), 'local')
        uninstall = sync.uninstall_host_plugins(self.home, managed_links=report['managed_links'])
        self.assertEqual(uninstall['conflicts'][0]['reason'], 'local_edit')
        self.assertTrue(self.path().exists())

    def test_reserved_builtin_duplicate_and_unmanaged_plugins_are_untouched(self):
        for name in ('session-board', 'session-board-claude', 'session-board-antigravity', 'tower-antigravity'):
            self.plugin(name=name)
            self.write(self.path(name=name) / 'README.md', 'installed by Tower')
        self.plugin(name='system', builtin=True)
        self.write(self.path(name='system') / 'README.md', 'built in')
        self.plugin()
        self.write(self.path() / 'README.md', 'installed directly')
        self.plugin(name='duplicate')
        self.plugin('company', 'duplicate')
        result = self.project()
        self.assertEqual({item['reason'] for item in result['conflicts']}, {'unmanaged_plugin', 'ambiguous_plugin'})
        self.assertEqual(result['managed_links'], {})
        self.assertEqual((self.path() / 'README.md').read_text(), 'installed directly')
        self.assertEqual((self.path(name='system') / 'README.md').read_text(), 'built in')

    def test_identical_unmanaged_installation_is_registered_without_replacement(self):
        source = self.plugin()
        for file in source.iterdir():
            self.write(self.path() / file.name, file.read_bytes())
        before = {file.name: (file.stat().st_ino, file.stat().st_mtime_ns, file.read_bytes())
                  for file in self.path().iterdir()}
        report = self.project(direction='collect')
        self.assertEqual(report['managed_links'][str(self.path())]['source'], str(source))
        self.assertEqual(report['conflicts'], [])
        self.assertEqual(report['projected'], [])
        self.assertEqual(report['collected'], [])
        self.assertEqual({file.name: (file.stat().st_ino, file.stat().st_mtime_ns, file.read_bytes())
                          for file in self.path().iterdir()}, before)

    def test_plugin_symlinks_are_validated_both_ways(self):
        source = self.plugin()
        link = source / 'relative'
        link.symlink_to('README.md')
        external = self.write(self.root / 'outside', 'PRIVATE')
        escape = source / 'escape'
        escape.symlink_to(external)
        result = self.project()
        self.assertEqual(result['errors'][0]['reason'], 'invalid_plugin')
        self.assertFalse(self.path().exists())
        escape.unlink()
        result = self.project()
        self.assertTrue((self.path() / 'relative').is_symlink())
        (self.path() / 'escape').symlink_to(external)
        result = self.project(result['managed_links'])
        self.assertEqual(result['conflicts'][0]['reason'], 'escaping_symlink')
        self.assertFalse((source / 'escape').exists())
        self.assertEqual(external.read_text(), 'PRIVATE')

    def test_plugin_uninstall_and_unsubscribe_remove_only_clean_owned_paths(self):
        self.plugin()
        self.plugin('company', 'internal')
        report = self.project()
        self.write(self.path(name='untracked') / 'README.md', 'keep')
        report = self.project(report['managed_links'], enabled_scopes=('personal',))
        self.assertEqual(report['removed'], [str(self.path(name='internal'))])
        result = sync.uninstall_host_plugins(self.home, managed_links=report['managed_links'])
        self.assertEqual(result['removed'], [str(self.path())])
        self.assertTrue(self.path(name='untracked').exists())

    def rule(self, scope, body):
        return self.write(self.repos / scope / 'rules' / 'global.md', body)

    def host_rule(self, host):
        return self.home / sync._RULE_FILES[host]

    def test_rules_project_unsubscribe_and_uninstall_with_exact_handwritten_bytes(self):
        original = b'\xef\xbb\xbf# Local\r\nno terminal newline'
        self.write(self.host_rule('codex'), original)
        self.rule('company', 'internal')
        self.rule('personal', 'general\n')
        report = sync.sync_global_rules(self.repos, home=self.home)
        self.assertEqual(set(report['updated']), {'codex', 'claude', 'antigravity'}, report)
        self.assertTrue(self.host_rule('codex').read_bytes().startswith(original))
        again = sync.sync_global_rules(self.repos, home=self.home)
        self.assertFalse(again['updated'])
        sync.sync_global_rules(self.repos, home=self.home, scopes=('personal',))
        for host in sync._RULE_FILES:
            content = self.host_rule(host).read_text()
            self.assertNotIn('internal', content)
            self.assertIn('BEGIN TOWER-SYNC:personal', content)
        sync.uninstall_rule_blocks(self.home)
        self.assertEqual(self.host_rule('codex').read_bytes(), original)

    def test_rule_block_edits_route_by_scope_and_detect_conflicts(self):
        self.rule('company', 'internal')
        self.rule('personal', 'general')
        baseline = {'company': 'internal', 'personal': 'general'}
        sync.sync_global_rules(self.repos, home=self.home)
        codex = self.host_rule('codex')
        self.write(codex, codex.read_text().replace('internal', 'company edit').replace('general', 'personal edit'))
        result = sync.extract_rule_block_edits(self.home, enabled_scopes=('personal',), baseline_rules=baseline)
        self.assertEqual(result['edits'], {'personal': 'personal edit\n'})
        result = sync.extract_rule_block_edits(self.home, enabled_scopes=sync.SCOPES, baseline_rules=baseline)
        self.assertEqual(result['edits']['company'], 'company edit\n')
        claude = self.host_rule('claude')
        self.write(claude, claude.read_text().replace('general', 'other edit'))
        result = sync.extract_rule_block_edits(self.home, enabled_scopes=sync.SCOPES, baseline_rules=baseline)
        self.assertEqual(result['edits'], {'company': 'company edit\n'})
        self.assertEqual(result['conflicts'][0]['scope'], 'personal')
        self.rule('personal', 'remote update')
        result = sync.sync_global_rules(self.repos, home=self.home, baseline_rules=baseline)
        self.assertEqual(len(result['conflicts']), 3)
        self.assertIn('personal edit', codex.read_text())

    def test_rule_symlink_malformed_and_injected_markers_do_not_overwrite(self):
        target = self.write(self.root / 'outside.txt', 'keep')
        symlink = self.host_rule('claude')
        symlink.parent.mkdir(parents=True)
        symlink.symlink_to(target)
        malformed = '<!-- BEGIN TOWER-SYNC:personal -->\nunfinished'
        self.write(self.host_rule('codex'), malformed)
        self.rule('personal', 'general')
        result = sync.sync_global_rules(self.repos, home=self.home, scopes=('personal',))
        self.assertEqual({error['host'] for error in result['errors']}, {'codex', 'claude'})
        self.assertEqual(self.host_rule('codex').read_text(), malformed)
        self.assertEqual(target.read_text(), 'keep')
        self.rule('personal', '<!-- BEGIN TOWER-SYNC:company -->\nforeign\n<!-- END TOWER-SYNC:company -->')
        result = sync.sync_global_rules(self.repos, home=self.home, scopes=('personal',))
        self.assertIn({'scope': 'personal', 'reason': 'repository_rule_unavailable'}, result['errors'])
        self.assertNotIn('foreign', self.host_rule('antigravity').read_text())

    def test_rule_collection_writes_only_the_scope_that_changed(self):
        internal = self.rule('company', 'internal')
        general = self.rule('personal', 'general')
        projected = sync.sync_global_rules(self.repos, home=self.home)
        codex = self.host_rule('codex')
        self.write(codex, codex.read_text().replace('general', 'host edit'))
        self.write(internal, 'internal Git edit')
        result = sync.sync_global_rules(
            self.repos, home=self.home, baseline_rules=projected['baseline_rules'], direction='collect',
        )
        self.assertEqual(result['edits'], {'personal': 'host edit\n'})
        self.assertEqual(general.read_text(), 'host edit\n')
        self.assertEqual(internal.read_text(), 'internal Git edit')

    def test_unsubscribed_block_is_removed_even_if_other_scope_is_unreadable(self):
        self.rule('company', 'internal')
        personal = self.rule('personal', 'general')
        sync.sync_global_rules(self.repos, home=self.home)
        personal.unlink()
        personal.symlink_to(self.root / 'unavailable')
        result = sync.sync_global_rules(self.repos, home=self.home, scopes=('personal',))
        self.assertEqual(result['errors'][0]['scope'], 'personal')
        self.assertIn('general', self.host_rule('codex').read_text())
        self.assertNotIn('internal', self.host_rule('codex').read_text())

    def recipe(self, name='demo', manager='npm_global', **kwargs):
        return {'name': name, 'scope': 'personal', 'manager': manager, 'package': name,
                'min_version': '1.2.0', **kwargs}

    def process(self, argv, code=0, out='', stderr=''):
        return subprocess.CompletedProcess(argv, code, out, stderr)

    def test_recipe_loading_enforces_scope_path_and_isolates_invalid_files(self):
        recipes = self.repos / 'personal' / 'clis'
        self.write(recipes / 'demo.json', json.dumps(self.recipe()))
        self.write(recipes / 'wrong.json', json.dumps(self.recipe(name='different')))
        self.write(recipes / 'broken.json', 'bad json')
        self.write(self.repos / 'company' / 'clis' / 'ignored.json', '{}')
        (recipes / 'linked.json').symlink_to(recipes / 'demo.json')
        entries = sync.load_cli_recipes(self.repos, enabled_scopes=('personal',))
        self.assertEqual([item['name'] for item in entries], ['broken', 'demo', 'linked', 'wrong'])
        self.assertEqual({item['name'] for item in entries if 'error' not in item}, {'demo'})

    def test_readonly_cli_health_version_auth_and_redaction(self):
        recipes = [
            self.recipe('ready'),
            self.recipe('old'),
            self.recipe('missing'),
            self.recipe('login', auth_check_cmd=['login', 'auth', 'status']),
            self.recipe('bad', version_regex=r'^version=(\d+\.\d+\.\d+)$'),
            self.recipe('customver', version_regex=r'^version=(\d+\.\d+\.\d+)$'),
        ]

        def runner(argv, *, timeout):
            if argv[0] == 'missing':
                raise FileNotFoundError('mock')
            if argv[0] == 'login' and argv[1] == 'auth':
                return self.process(argv, 1, 'secret-session')
            version = {'old': '1.2.0-beta.1', 'customver': 'version=1.4.0', 'bad': 'secret-token'}
            return self.process(argv, out=version.get(argv[0], 'cli 1.2.0'))

        statuses = sync.check_cli_recipes(recipes, run_cmd=runner)
        self.assertEqual([item['status'] for item in statuses], [
            'ready', 'outdated', 'missing', 'auth_required', 'error', 'ready',
        ])
        self.assertEqual(statuses[-1]['installed_version'], '1.4.0')
        self.assertFalse(statuses[3]['auth_ok'])
        self.assertNotIn('secret-', repr(statuses))

    def test_cli_never_runs_untrusted_arguments_or_invalid_package(self):
        def runner(*args, **kwargs):
            self.fail('unchecked command was executed')

        recipes = [
            self.recipe(check_cmd='sh -c "something"'),
            self.recipe(check_cmd='demo --version --extra'),
            {**self.recipe(), 'package': 'https://example.org/pkg'},
            {**self.recipe(), 'package': '--global'},
            {**self.recipe(), 'version_regex': r'(a+)+$'},
            {**self.recipe(manager='bytedcli_dep'), 'scope': 'personal'},
        ]
        results = sync.check_cli_recipes(recipes, run_cmd=runner)
        self.assertTrue(all(item['status'] == 'error' for item in results))

    def test_cli_alignment_is_idle_gated_and_uses_fixed_argv(self):
        calls = []
        installed = set()
        recipes = [
            self.recipe('one'),
            self.recipe('two', manager='brew'),
            {**self.recipe('three', manager='bytedcli_dep'), 'scope': 'company'},
        ]

        def runner(argv, *, timeout):
            calls.append(argv)
            if argv[0] in {'npm', 'brew', 'bytedcli'}:
                installed.add(argv[-1] if argv[0] != 'bytedcli' else argv[5])
                return self.process(argv)
            if argv[0] not in installed:
                raise FileNotFoundError()
            return self.process(argv, out='1.2.3')

        state = {}
        for gate in ({'allow_auto_install': False}, {'is_idle': False}):
            status = sync.reconcile_cli_recipes(recipes, backoff_state=state, run_cmd=runner, platform_name='darwin', **gate)
            self.assertTrue(all(item['status'] == 'missing' for item in status))
        self.assertFalse(installed)
        status = sync.reconcile_cli_recipes(recipes, backoff_state=state, run_cmd=runner, platform_name='darwin')
        self.assertTrue(all(item['status'] == 'ready' for item in status))
        self.assertIn(['npm', 'install', '--global', '--ignore-scripts', '--no-audit', '--', 'one'], calls)
        self.assertIn(['brew', 'install', '--formula', '--', 'two'], calls)
        self.assertIn(['bytedcli', 'self', 'plugin', 'install', '--name', 'three', '--version', '1.2.0'], calls)
        self.assertEqual(state, {})

    def test_brew_is_not_applicable_on_linux_and_clears_stale_backoff(self):
        recipe = self.recipe(manager='brew', auth_check_cmd=['demo', 'auth', 'status'])
        runner = Mock(side_effect=AssertionError('non-applicable recipe ran a command'))
        with patch.object(sync.sys, 'platform', 'linux2'):
            health, = sync.check_cli_recipes([recipe], run_cmd=runner)
        self.assertEqual(health['status'], 'not_applicable')
        self.assertEqual(health['message'], 'unsupported_platform')
        self.assertIsNone(health['installed_version'])
        self.assertIsNone(health['auth_ok'])

        for preserved in ({}, {'script_digest': 'fixture'}):
            with self.subTest(preserved=preserved):
                state = {'personal/demo': {'retry_after': 100, 'failures': 2, **preserved}}
                aligned, = sync.reconcile_cli_recipes(
                    [recipe], backoff_state=state, allow_auto_install=True, now_ts=1,
                    run_cmd=runner, platform_name='linux',
                )
                self.assertEqual(aligned, health)
                self.assertEqual(state, {'personal/demo': preserved} if preserved else {})
        runner.assert_not_called()

    def test_explicit_platforms_use_aliases_and_override_brew_default(self):
        cases = [
            (['linux'], 'linux-gnu', True), (['linux'], 'darwin', False),
            (['macos', 'linux'], 'darwin23', True), (['macos', 'linux'], 'linux', True),
            (['macos', 'linux'], 'win32', False), (['osx'], 'macos', True),
            (['windows'], 'cygwin', True), (['win32'], 'msys', True),
        ]
        for platforms, host, applicable in cases:
            with self.subTest(platforms=platforms, host=host):
                recipe = self.recipe(manager='brew', platforms=platforms)
                runner = Mock(return_value=self.process(['demo'], out='1.2.3'))
                result, = sync.check_cli_recipes([recipe], run_cmd=runner, platform_name=host)
                self.assertEqual(result['status'], 'ready' if applicable else 'not_applicable')
                self.assertEqual(runner.call_count, int(applicable))

    def test_invalid_platforms_are_rejected_before_probe(self):
        runner = Mock(side_effect=AssertionError('invalid recipe ran a command'))
        for platforms in ([], 'linux', ('linux',), None, ['freebsd'], ['linux', {}], [False]):
            with self.subTest(platforms=platforms):
                recipe = self.recipe(platforms=platforms)
                with self.assertRaisesRegex(ValueError, '^invalid_platforms$'):
                    sync._validate_recipe(recipe)
                result, = sync.check_cli_recipes([recipe], run_cmd=runner, platform_name='linux')
                self.assertEqual(result['status'], 'error')
        runner.assert_not_called()

    def test_failure_backoff_skips_all_work_and_other_cli_continues(self):
        calls = []
        recipes = [self.recipe('one'), self.recipe('two')]

        def runner(argv, *, timeout):
            calls.append(argv)
            if argv[0] == 'one':
                raise FileNotFoundError()
            if argv[0] == 'npm':
                return self.process(argv, 1, stderr='private npm output')
            return self.process(argv, out='1.2.3')

        state = {}
        now = 0
        for delay in (60, 300, 900, 3600, 3600):
            results = sync.reconcile_cli_recipes(recipes, backoff_state=state, run_cmd=runner, now_ts=now)
            self.assertEqual(results[0]['retry_after'], now + delay)
            self.assertEqual(results[1]['status'], 'ready')
            self.assertNotIn('private npm output', repr(state))
            calls.clear()
            held = sync.reconcile_cli_recipes(recipes, backoff_state=state, run_cmd=runner, now_ts=now + 1)
            self.assertEqual(held[0]['message'], 'retry_deferred')
            self.assertEqual(calls, [['two', '--version']])
            now += delay

    def test_custom_requires_matching_local_whitelist_even_when_repo_claims_approval(self):
        custom = self.recipe('custom-tool', manager='custom', whitelisted_custom=True)
        installed = False

        def runner(argv, *, timeout):
            nonlocal installed
            if argv == ['local-installer', 'custom-tool']:
                installed = True
            elif not installed:
                raise FileNotFoundError()
            return self.process(argv, out='1.4.0')

        result = sync.reconcile_cli_recipes([custom], backoff_state={}, run_cmd=runner)
        self.assertEqual(result[0]['status'], 'approval_required')
        result = sync.reconcile_cli_recipes(
            [custom], backoff_state={}, run_cmd=runner,
            custom_allowlist={'personal/custom-tool': ['local-installer', 'custom-tool']},
        )
        self.assertTrue(installed)
        self.assertEqual(result[0]['status'], 'ready')

    def test_bundled_script_install_is_local_and_rejects_escape(self):
        repository = self.repos / 'personal'
        source = self.write(repository / 'clis' / 'scripts' / 'sample', '#!/bin/sh\nprintf "1.2.3"\n')
        self.write(repository / 'clis' / 'sample.json', json.dumps(
            self.recipe('sample', manager='bundled_script', script_relpath='clis/scripts/sample'),
        ))
        bin_dir = self.home / 'bin'
        target = bin_dir / 'sample'

        def runner(argv, *, timeout):
            self.assertEqual(argv, [str(target), '--version'])
            return self.process(argv, out='1.2.3')

        recipes = sync.load_cli_recipes(self.repos)
        result = sync.reconcile_cli_recipes(recipes, backoff_state={}, bundled_bin_dir=bin_dir, run_cmd=runner)
        self.assertEqual(result[0]['status'], 'ready')
        self.assertEqual(target.read_bytes(), source.read_bytes())
        self.assertTrue(target.stat().st_mode & 0o100)
        target.unlink()
        source.unlink()
        source.symlink_to(self.write(self.root / 'outside', '#!/bin/sh\n'))
        result = sync.reconcile_cli_recipes(recipes, backoff_state={}, bundled_bin_dir=bin_dir, run_cmd=runner)
        self.assertEqual(result[0]['status'], 'error')
        self.assertFalse(target.exists())
