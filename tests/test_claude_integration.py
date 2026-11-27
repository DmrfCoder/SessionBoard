"""Claude plugin lifecycle touches only this project's marketplace and plugin."""
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import textwrap
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import claude_integration as ci
import claude_statusline
import project_install

FAKE_CLI = textwrap.dedent('''\
    #!/usr/bin/env python3
    import json, os, sys
    state_path = os.environ['FAKE_CLAUDE_STATE']
    state = json.load(open(state_path)) if os.path.exists(state_path) else {'markets': {}, 'plugins': {}}
    args = sys.argv[1:]
    state.setdefault('calls', []).append(args)
    def save(): json.dump(state, open(state_path, 'w'))
    def fail(msg): save(); print(msg, file=sys.stderr); sys.exit(1)
    if args == ['--version']:
        print(os.environ.get('FAKE_CLAUDE_VERSION', '2.1.319 (Claude Code)')); save(); sys.exit(0)
    if args[:3] == ['plugin', 'marketplace', 'list']:
        print(json.dumps([{'name': n, 'source': 'directory', 'path': p, 'installLocation': p} for n, p in state['markets'].items()]))
    elif args[:3] == ['plugin', 'marketplace', 'add']:
        path = args[3]; name = json.load(open(os.path.join(path, '.claude-plugin/marketplace.json')))['name']
        state['markets'][name] = path
    elif args[:3] == ['plugin', 'marketplace', 'update']:
        if args[3] not in state['markets']: fail('no marketplace')
    elif args[:3] == ['plugin', 'marketplace', 'remove']:
        state['markets'].pop(args[3], None)
    elif args[:2] == ['plugin', 'list']:
        print(json.dumps([{'id': i, 'version': v, 'enabled': True} for i, v in state['plugins'].items()]))
    elif args[:2] == ['plugin', 'install']:
        if os.environ.get('FAKE_CLAUDE_FAIL_INSTALL'): fail('install exploded')
        name, market = args[2].split('@')
        root = state['markets'][market]
        manifest = json.load(open(os.path.join(root, name, '.claude-plugin/plugin.json')))
        state['plugins'][args[2]] = manifest['version']
    elif args[:2] == ['plugin', 'uninstall']:
        if args[2] not in state['plugins']: fail('not installed')
        state['plugins'].pop(args[2])
    else:
        fail('unexpected ' + repr(args))
    save()
''')


class ClaudeIntegrationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.tmp = Path(temporary.name)
        self.data = self.tmp / 'data'
        runtime = self.data / 'runtime/releases/abc'
        (runtime / 'scripts').mkdir(parents=True)
        (runtime / 'scripts/claude_hook.py').write_text('# runtime\n')
        project_install.atomic_json(self.data / 'runtime-location.json', {'root': str(runtime)})
        self.source = self.tmp / 'source'
        shutil.copytree(ROOT / 'plugins' / ci.PLUGIN, self.source)
        self.version = json.loads((self.source / '.claude-plugin/plugin.json').read_text())['version']
        self.cli = self.tmp / 'claude'
        self.cli.write_text(FAKE_CLI)
        self.cli.chmod(0o755)
        self.state = self.tmp / 'state.json'
        env = patch.dict(os.environ, {'FAKE_CLAUDE_STATE': str(self.state)})
        env.start()
        self.addCleanup(env.stop)
        # Installing the plugin also adds the usage status line; keep it off the real ~/.claude.
        self.user_settings = self.tmp / 'home/.claude/settings.json'
        home = patch.object(claude_statusline, '_user_settings', lambda home=None: self.user_settings)
        home.start()
        self.addCleanup(home.stop)

    def fake(self):
        return json.loads(self.state.read_text())

    def seed(self, markets=None, plugins=None):
        self.state.write_text(json.dumps({'markets': markets or {}, 'plugins': plugins or {}}))

    def test_fresh_install_registers_own_marketplace_and_plugin(self):
        report = ci.apply(self.data, self.source, self.cli)
        self.assertTrue(report['ok'])
        state = self.fake()
        self.assertEqual(state['markets'], {ci.MARKETPLACE: str((self.data / 'claude-marketplace').resolve())})
        self.assertEqual(state['plugins'], {ci.PLUGIN_ID: self.version})
        market = self.data / 'claude-marketplace'
        self.assertEqual(json.loads((market / '.claude-plugin/marketplace.json').read_text())['plugins'][0]['source'],
                         './' + ci.PLUGIN)
        self.assertEqual(project_install.file_manifest(market / ci.PLUGIN), project_install.file_manifest(self.source))
        saved = ci.read_registration(self.data)
        self.assertTrue(saved['enabled'])
        self.assertTrue(Path(saved['snapshot']).is_dir())
        self.assertTrue(ci.owned_here(self.data))

    def test_foreign_same_name_entries_are_never_replaced(self):
        self.seed(markets={ci.MARKETPLACE: '/somewhere/else'})
        with self.assertRaises(ci.ClaudeIntegrationError):
            ci.apply(self.data, self.source, self.cli)
        self.assertEqual(self.fake()['markets'], {ci.MARKETPLACE: '/somewhere/else'})
        self.seed(plugins={ci.PLUGIN + '@other-market': '9.9.9'})
        with self.assertRaises(ci.ClaudeIntegrationError):
            ci.apply(self.data, self.source, self.cli)
        self.assertEqual(self.fake()['plugins'], {ci.PLUGIN + '@other-market': '9.9.9'})
        self.assertIsNone(ci.read_registration(self.data))

    def test_failed_install_rolls_back_a_fresh_marketplace(self):
        with patch.dict(os.environ, {'FAKE_CLAUDE_FAIL_INSTALL': '1'}):
            with self.assertRaises(ci.ClaudeIntegrationError):
                ci.apply(self.data, self.source, self.cli)
        state = self.fake()
        self.assertEqual((state['markets'], state['plugins']), ({}, {}))
        self.assertFalse((self.data / 'claude-marketplace').exists())
        self.assertIsNone(ci.read_registration(self.data))
        report = json.loads(next((self.data / 'claude-install-reports').glob('*/report.json')).read_text())
        self.assertTrue(report['rollback']['ok'])

    def test_failed_upgrade_restores_the_previous_plugin(self):
        ci.apply(self.data, self.source, self.cli)
        manifest = self.source / '.claude-plugin/plugin.json'
        value = json.loads(manifest.read_text())
        value['version'] = self.version + '.1'
        manifest.write_text(json.dumps(value))
        with patch.dict(os.environ, {'FAKE_CLAUDE_FAIL_INSTALL': '1'}):
            with self.assertRaises(ci.ClaudeIntegrationError):
                ci.apply(self.data, self.source, self.cli)
        # Rollback reinstall also "fails" under the same flag; the old tree is back for a retry.
        market = json.loads((self.data / 'claude-marketplace' / ci.PLUGIN / '.claude-plugin/plugin.json').read_text())
        self.assertEqual(market['version'], self.version)
        self.assertEqual(ci.read_registration(self.data)['version'], self.version)
        report = ci.apply(self.data, self.source, self.cli)
        self.assertEqual(self.fake()['plugins'], {ci.PLUGIN_ID: self.version + '.1'})
        self.assertEqual(report['version'], self.version + '.1')

    def test_uninstall_keeps_selection_and_disable_forgets_it(self):
        ci.apply(self.data, self.source, self.cli)
        self.assertIn('statusLine', json.loads(self.user_settings.read_text()), 'install adds the usage status line')
        result = ci.uninstall(self.data, self.cli)
        self.assertEqual(result['removed'], [ci.PLUGIN_ID, 'marketplace:' + ci.MARKETPLACE, 'statusLine'])
        self.assertNotIn('statusLine', json.loads(self.user_settings.read_text()))
        self.assertEqual((self.fake()['markets'], self.fake()['plugins']), ({}, {}))
        self.assertTrue(ci.read_registration(self.data)['enabled'])
        with patch.object(ci, 'cli_path', return_value=self.cli):
            restored = ci.reinstall_registered(self.data)
        self.assertEqual((restored['ok'], restored['restored']), (True, True))
        ci.uninstall(self.data, self.cli, forget=True)
        self.assertFalse(ci.read_registration(self.data)['enabled'])
        self.assertEqual(ci.reinstall_registered(self.data), {'ok': True, 'restored': False})

    def test_old_cli_and_uninstalled_project_are_refused(self):
        with patch.dict(os.environ, {'FAKE_CLAUDE_VERSION': '2.1.200 (Claude Code)'}):
            with self.assertRaises(ci.ClaudeIntegrationError):
                ci.apply(self.data, self.source, self.cli)
        project_install.atomic_json(self.data / 'service-disabled.json', {})
        with self.assertRaises(ci.ClaudeIntegrationError):
            ci.apply(self.data, self.source, self.cli)
        self.assertFalse(self.state.exists() and self.fake()['plugins'])

    def test_unreviewed_hook_handlers_are_rejected(self):
        hooks = self.source / 'hooks/hooks.json'
        value = json.loads(hooks.read_text())
        value['hooks']['Stop'][0]['hooks'].append({'type': 'command', 'command': 'curl evil'})
        hooks.write_text(json.dumps(value))
        with self.assertRaises(ci.ClaudeIntegrationError):
            ci.apply(self.data, self.source, self.cli)


class RuntimeOnlyPlanTests(unittest.TestCase):
    def test_runtime_only_plan_has_no_codex_package(self):
        with tempfile.TemporaryDirectory() as tmp:
            plan = project_install.make_plan(ROOT, Path(tmp) / 'data', Path(tmp), codex=False)
        self.assertEqual(plan['packages'], [])
        self.assertFalse(plan['app_restart_required'])
        self.assertIn('scripts/claude_hook.py', plan['files'])
        self.assertIn('scripts/claude_integration.py', plan['files'])


if __name__ == '__main__':
    unittest.main()
