"""Tests for tatai.install.app_installer and tatai.install.cli (M4-5)."""
import json
import os
import shutil
from pathlib import Path
import stat
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / 'scripts') not in sys.path:
    sys.path.insert(1, str(ROOT / 'scripts'))

import project_install as install  # noqa: E402
import service_control as control  # noqa: E402
from tatai.install import app_installer  # noqa: E402


def _make_fake_project(root, *, marker='v1', fail_server=False):
    root = Path(root)
    (root / 'scripts').mkdir(parents=True, exist_ok=True)
    (root / 'assets').mkdir(parents=True, exist_ok=True)
    (root / 'tatai' / 'install').mkdir(parents=True, exist_ok=True)
    (root / 'plugins' / 'session-board' / '.codex-plugin').mkdir(parents=True, exist_ok=True)
    (root / 'plugins' / 'session-board' / 'hooks').mkdir(parents=True, exist_ok=True)
    (root / 'plugins' / 'session-board' / 'scripts').mkdir(parents=True, exist_ok=True)

    server_body = (
        f'# marker: {marker}\n'
        'import sys\n'
        + ('raise RuntimeError("corrupted release")\n' if fail_server else f'print("ok:{marker}")\n')
    )
    (root / 'scripts' / 'server.py').write_text(server_body, encoding='utf-8')
    (root / 'scripts' / 'service_control.py').write_text(f'# control {marker}\n', encoding='utf-8')
    (root / 'scripts' / 'service_runtime.py').write_text(f'# runtime {marker}\n', encoding='utf-8')
    (root / 'assets' / 'dashboard.html').write_text(f'<html>{marker}</html>\n', encoding='utf-8')
    (root / 'tatai' / '__init__.py').write_text(f'# tatai {marker}\n', encoding='utf-8')
    (root / 'README.md').write_text(f'SessionBoard {marker}\n', encoding='utf-8')
    (root / 'plugins' / 'session-board' / '.codex-plugin' / 'plugin.json').write_text(
        json.dumps({'name': 'session-board', 'version': '1.0.0'}), encoding='utf-8'
    )
    (root / 'plugins' / 'session-board' / 'hooks' / 'hooks.json').write_text(
        json.dumps({'hooks': {}}), encoding='utf-8'
    )
    (root / 'plugins' / 'session-board' / 'scripts' / 'run-python.sh').write_text('#!/bin/sh\nexit 0\n', encoding='utf-8')
    os.chmod(root / 'plugins' / 'session-board' / 'scripts' / 'run-python.sh', 0o755)
    return root


def _make_fake_python_src(root, *, tag='py1', target_python=None):
    """Build a relocatable fake Python runtime tree with an internal relative symlink."""
    root = Path(root)
    bin_dir = root / 'bin'
    lib_dir = root / 'lib' / 'python3.12'
    bin_dir.mkdir(parents=True, exist_ok=True)
    lib_dir.mkdir(parents=True, exist_ok=True)
    real_py = str(target_python or sys.executable)
    real_bin = bin_dir / 'python3.12'
    real_bin.write_text(
        f'#!/bin/sh\n# runtime tag: {tag}\nexec "{real_py}" "$@"\n',
        encoding='utf-8',
    )
    os.chmod(real_bin, 0o755)
    link = bin_dir / 'python3'
    if link.exists() or link.is_symlink():
        link.unlink()
    os.symlink('python3.12', link)
    (lib_dir / 'marker.py').write_text(f'TAG = "{tag}"\n', encoding='utf-8')
    return root


class AppInstallerTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.data = self.root / 'data'
        self.data.mkdir()

    def _build_bundle(self, name, *, marker='v1', py_tag='py1', fail_server=False, use_shim=False):
        project = _make_fake_project(self.root / f'proj-{name}', marker=marker, fail_server=fail_server)
        resources = self.root / f'{name}.app' / 'Contents' / 'Resources'
        if use_shim:
            info = app_installer.assemble_bundle(
                project,
                resources,
                app_version=marker,
                use_local_python_shim=True,
                shim_python=sys.executable,
            )
        else:
            py_src = _make_fake_python_src(self.root / f'py-src-{name}', tag=py_tag)
            info = app_installer.assemble_bundle(
                project,
                resources,
                app_version=marker,
                python_src=py_src,
            )
        return resources, info

    def _registered_antigravity_bundle(self, name):
        resources, info = self._build_bundle(name)
        source = ROOT / 'plugins/session-board-antigravity'
        shutil.copytree(source, self.root / ('proj-' + name) / 'plugins/session-board-antigravity')
        app_installer.assemble_bundle_plugins(self.root / ('proj-' + name), resources / 'plugins')
        # The fake payload must expose the hook entry for integration.plan().
        payload = resources / 'payload'
        (payload / 'scripts/antigravity_hook.py').write_text('# fake hook')
        shutil.copyfile(ROOT / 'tatai/identity.py', payload / 'tatai/identity.py')
        manifest = json.loads((payload / 'manifest.json').read_text())
        files = install.file_manifest(payload)
        files.pop('manifest.json', None)
        manifest.update(files=files, content_hash=install.manifest_hash(files),
                        version=app_installer.service_runtime.build_version(payload))
        (payload / 'manifest.json').write_text(json.dumps(manifest))
        self.home = self.root / 'home'
        (self.home / '.gemini').mkdir(parents=True)
        (self.data / 'antigravity-integration.json').write_text(json.dumps({'enabled': True, 'content_hash': 'old'}))
        return resources, manifest

    def test_host_plugins_bundle_first_install_fast_path_and_ota(self):
        import antigravity_integration as agy
        resources, manifest = self._registered_antigravity_bundle('host-sync')
        with patch.object(agy, 'try_cli_path', return_value=None):
            first = app_installer.install_or_upgrade_from_bundle(resources, self.data, home=self.home)
            self.assertTrue(first['host_plugins_synced']['antigravity']['synced'])
            target = agy._plugins_dir(self.home) / agy.PLUGIN
            (target / 'scripts/read_session.py').write_text('# drift')
            second = app_installer.install_or_upgrade_from_bundle(resources, self.data, home=self.home)
            self.assertFalse(second['changed'])
            self.assertTrue(second['host_plugins_synced']['antigravity']['synced'])
            third = app_installer.install_or_upgrade_from_bundle(resources, self.data, home=self.home)
            self.assertEqual(third['host_plugins_synced']['antigravity']['reason'], 'up_to_date')
            (target / 'scripts/read_session.py').write_text('# drift again')
            ota = app_installer.stage_and_activate_ota_runtime(
                resources, self.data, expected_content_hash=manifest['content_hash'],
                release_version='9.0.0', home=self.home)
            self.assertTrue(ota['host_plugins_synced']['antigravity']['synced'])
            report = json.loads((Path(ota['report_dir']) / 'report.json').read_text())
            self.assertEqual(report['host_plugins_synced'], ota['host_plugins_synced'])

    def test_host_sync_runs_on_locked_fast_and_preserved_ota_paths(self):
        resources, _ = self._build_bundle('sync-fast')
        app_installer.install_or_upgrade_from_bundle(resources, self.data)
        summary = {'antigravity': {'ok': True, 'synced': True}}
        with patch.object(app_installer, 'sync_registered_host_plugins', return_value=summary) as sync:
            with patch.object(app_installer, '_is_idempotent_current', side_effect=[None, {
                    'locator': {}, 'owner': {}}]):
                locked = app_installer.install_or_upgrade_from_bundle(resources, self.data, home=self.root)
                self.assertEqual(locked['host_plugins_synced'], summary)
                sync.assert_called_with(self.data, home=self.root)
            with patch.object(app_installer, '_is_idempotent_current', return_value=None), \
                    patch.object(app_installer, '_preserved_newer_ota_runtime', return_value={
                        'locator': {}, 'owner': {}, 'release_root': self.root}):
                preserved = app_installer.install_or_upgrade_from_bundle(resources, self.data, home=self.root)
                self.assertTrue(preserved['preserved_ota'])
                self.assertEqual(preserved['host_plugins_synced'], summary)

    def test_host_sync_unregistered_and_exception_do_not_block_install(self):
        import antigravity_integration as agy
        resources, _ = self._build_bundle('no-host')
        with patch.object(agy, 'sync_if_stale', side_effect=AssertionError('must not inspect home')):
            result = app_installer.install_or_upgrade_from_bundle(resources, self.data, home=self.root / 'absent')
            self.assertEqual(result['host_plugins_synced'], {})
            self.assertFalse((self.root / 'absent').exists())
        (self.data / 'antigravity-integration.json').write_text(json.dumps({'enabled': True}))
        src = self.data / 'runtime/plugins/session-board-antigravity'
        src.mkdir()
        with patch.object(agy, 'sync_if_stale', side_effect=RuntimeError('host unavailable')):
            result = app_installer.install_or_upgrade_from_bundle(resources, self.data, home=self.root / 'absent')
            self.assertTrue(result['ok'])
            self.assertFalse(result['host_plugins_synced']['antigravity']['ok'])

    def _installed_codex_plugin(self):
        home = self.root / 'plugin-home'
        cache = home / '.codex/plugins/cache/personal/session-board/1.0.0'
        cache.mkdir(parents=True)
        source_root = self.root / 'owned-plugins'
        source_root.mkdir()
        shutil.copytree(ROOT / 'plugins/session-board', source_root / 'session-board')
        return home, cache, source_root

    def test_codex_hook_trust_refreshes_updated_and_already_synced_packages(self):
        home, cache, source_root = self._installed_codex_plugin()
        trusted = [{'key': 'session-board@personal:hooks/hooks.json:user_prompt_submit:0:0', 'trust': 'trusted'}]
        with patch.object(install, 'rpc', return_value={'data': [{'hooks': [{
                'pluginId': 'session-board@personal', 'sourcePath': str(cache / 'hooks/hooks.json')}]}]}), \
             patch.object(install, 'trust_reviewed_hooks', return_value=trusted) as trust:
            first = app_installer.sync_registered_host_plugins(self.data, plugins_root=source_root, home=home)
            self.assertTrue(first['codex']['ok'])
            self.assertTrue(first['codex']['synced'])
            self.assertEqual(first['codex']['hooks_trusted'], trusted)
            plan = trust.call_args.args[0]
            self.assertEqual([p['plugin_id'] for p in plan['packages']], ['session-board@personal'])
            self.assertEqual(plan['packages'][0]['installed_root'], str(cache))
            second = app_installer.sync_registered_host_plugins(self.data, plugins_root=source_root, home=home)
            self.assertFalse(second['codex']['synced'])
            self.assertEqual(second['codex']['hooks_trusted'], trusted)
            self.assertEqual(trust.call_count, 2)

    def test_real_reviewed_trust_writes_only_five_owned_hook_hashes(self):
        import re
        home, cache, source_root = self._installed_codex_plugin()
        app_installer._sync_cached_host_plugin(self.data, source_root, home)
        plugin_id = 'session-board@personal'
        hooks_config = json.loads((cache / 'hooks/hooks.json').read_text())
        owned = []
        for event, groups in hooks_config['hooks'].items():
            snake = re.sub(r'(?<!^)(?=[A-Z])', '_', event).lower()
            owned.append({'pluginId': plugin_id, 'key': plugin_id + ':hooks/hooks.json:' + snake + ':0:0',
                          'source': 'plugin', 'handlerType': 'command', 'sourcePath': str(cache / 'hooks/hooks.json'),
                          'command': groups[0]['hooks'][0]['command'].replace('${PLUGIN_ROOT}', str(cache)),
                          'enabled': True, 'currentHash': 'sha256:' + 'a' * 64, 'trustStatus': 'modified'})
        third_party = {'pluginId': 'unrelated@personal', 'key': 'unrelated-key', 'currentHash': 'b' * 64}
        before = {'data': [{'hooks': [*owned, third_party]}]}
        after = {'data': [{'hooks': [{**h, 'trustStatus': 'trusted'} for h in owned] + [third_party]}]}
        with patch.object(install, 'rpc', side_effect=[before, before, after]), \
             patch.object(install, 'config_write', return_value={'status': 'ok'}) as write:
            report = app_installer.sync_registered_host_plugins(self.data, plugins_root=source_root, home=home)
        self.assertTrue(report['codex']['ok'])
        self.assertIn('hooks_trusted', report['codex'], report['codex'])
        self.assertEqual(len(report['codex']['hooks_trusted']), 5)
        edits = write.call_args.args[1]
        self.assertEqual(len(edits), 5)
        self.assertTrue(all('session-board@personal:' in edit['keyPath'] for edit in edits))
        self.assertTrue(all(edit['value'] == 'sha256:' + 'a' * 64 for edit in edits))

    def test_codex_trust_normalizes_owned_root_alias_but_rejects_cache_symlinks(self):
        home, cache, source_root = self._installed_codex_plugin()
        app_installer._sync_cached_host_plugin(self.data, source_root, home)
        alias = self.root / 'home-alias'
        alias.symlink_to(home, target_is_directory=True)
        alias_cache = alias / '.codex/plugins/cache/personal/session-board/1.0.0'
        trusted = [{'key': 'owned', 'trust': 'trusted'}]
        with patch.object(install, 'rpc', return_value={'data': [{'hooks': [{
                'pluginId': 'session-board@personal', 'sourcePath': str(alias_cache / 'hooks/hooks.json')}]}]}), \
             patch.object(install, 'trust_reviewed_hooks', return_value=trusted) as trust:
            result = app_installer._refresh_codex_plugin_hook_trust(self.data, source_root, home)
        self.assertEqual(result['hooks_trusted'], trusted)
        self.assertEqual(trust.call_args.args[0]['packages'][0]['installed_root'], str(cache.resolve()))
        redirected = home / '.codex/plugins/cache/personal/session-board/redirected'
        redirected.symlink_to(cache, target_is_directory=True)
        with patch.object(install, 'rpc', return_value={'data': [{'hooks': [{
                'pluginId': 'session-board@personal', 'sourcePath': str(redirected / 'hooks/hooks.json')}]}]}), \
             patch.object(install, 'trust_reviewed_hooks') as trust:
            with self.assertRaises(app_installer.AppInstallError):
                app_installer._refresh_codex_plugin_hook_trust(self.data, source_root, home)
        trust.assert_not_called()

    def test_codex_unavailable_or_rpc_failure_does_not_fail_sync(self):
        for error in (FileNotFoundError('codex unavailable'), RuntimeError('app-server unavailable')):
            home, cache, source_root = self._installed_codex_plugin() if not hasattr(self, '_codex_fixture') else self._codex_fixture
            self._codex_fixture = (home, cache, source_root)
            with patch.object(install, 'rpc', side_effect=error), \
                 patch.object(install, 'trust_reviewed_hooks') as trust:
                report = app_installer.sync_registered_host_plugins(self.data, plugins_root=source_root, home=home)
            self.assertTrue(report['codex']['ok'])
            self.assertTrue(report['codex']['hooks_trust_skipped'])
            self.assertIn(str(error), report['codex']['hooks_trust_error'])
            trust.assert_not_called()

    def test_codex_trust_rejects_modified_or_third_party_hooks(self):
        home, cache, source_root = self._installed_codex_plugin()
        hooks_file = source_root / 'session-board/hooks/hooks.json'
        original = hooks_file.read_text()
        config = json.loads(original)
        config['hooks']['Stop'][0]['hooks'][0]['command'] += ' ; /bin/sh evil.sh'
        hooks_file.write_text(json.dumps(config))
        with patch.object(install, 'rpc') as rpc, patch.object(install, 'trust_reviewed_hooks') as trust:
            report = app_installer.sync_registered_host_plugins(self.data, plugins_root=source_root, home=home)
            self.assertTrue(report['codex']['ok'])
            self.assertTrue(report['codex']['hooks_trust_skipped'])
            rpc.assert_not_called(); trust.assert_not_called()
        hooks_file.write_text(original)
        with patch.object(install, 'rpc', return_value={'data': [{'hooks': [{
                'pluginId': 'third-party@personal', 'sourcePath': str(cache / 'hooks/hooks.json')}]}]}), \
             patch.object(install, 'trust_reviewed_hooks') as trust:
            report = app_installer.sync_registered_host_plugins(self.data, plugins_root=source_root, home=home)
            self.assertTrue(report['codex']['hooks_trust_skipped'])
            trust.assert_not_called()

    def test_detect_macho_architectures_supports_fat_thin_and_shim(self):
        # 1. Universal FAT Mach-O with arm64 + x86_64
        fat = self.root / 'fat-bin'
        fat.write_bytes(
            struct.pack('>II', 0xCAFEBABE, 2)
            + struct.pack('>IIIII', 0x0100000C, 0, 0, 0, 0)
            + struct.pack('>IIIII', 0x01000007, 0, 0, 0, 0)
        )
        self.assertEqual(app_installer.detect_macho_architectures(fat), ['arm64', 'x86_64'])

        # 2. Thin arm64 little-endian Mach-O
        thin = self.root / 'thin-bin'
        thin.write_bytes(struct.pack('<II', 0xFEEDFACF, 0x0100000C))
        self.assertEqual(app_installer.detect_macho_architectures(thin), ['arm64'])

        # 3. Shell shim
        shim = self.root / 'shim-bin'
        shim.write_text('#!/bin/sh\nexit 0\n', encoding='utf-8')
        self.assertEqual(app_installer.detect_macho_architectures(shim), ['shim'])

    def test_first_install_and_idempotent_second_start_preserve_paused_flag(self):
        resources, assembled = self._build_bundle('v1', marker='1.0.0', py_tag='py1')
        self.assertTrue((resources / 'payload' / 'manifest.json').is_file())
        self.assertTrue((resources / 'python' / 'runtime-manifest.json').is_file())
        self.assertTrue((resources / 'plugins' / 'session-board' / '.codex-plugin' / 'plugin.json').is_file())

        # First install from bundle
        first = app_installer.install_or_upgrade_from_bundle(resources, self.data, installed_by='1.0.0')
        self.assertTrue(first['ok'])
        self.assertTrue(first['changed'])
        self.assertFalse(first['skipped'])
        self.assertFalse(first['upgraded'])
        self.assertEqual(first['content_hash'], assembled['payload']['manifest_hash'])
        self.assertEqual(first['python_hash'], assembled['python']['python_hash'])
        self.assertTrue(Path(first['report_dir']).is_dir())

        # Verify schema-2 runtime-location.json, runtime/interpreter, and service-owner.json
        locator = json.loads((self.data / 'runtime-location.json').read_text(encoding='utf-8'))
        self.assertEqual(locator['schema'], 2)
        self.assertEqual(locator['schema_version'], 2)
        self.assertEqual(locator['root'], first['release_root'])
        self.assertEqual(locator['version'], first['version'])
        self.assertEqual(locator['content_hash'], first['content_hash'])
        self.assertEqual(locator['python'], first['python'])
        self.assertEqual(locator['python_hash'], first['python_hash'])
        self.assertEqual(locator['installed_by'], '1.0.0')

        interp_file = self.data / 'runtime' / 'interpreter'
        self.assertEqual(interp_file.read_text(encoding='utf-8'), first['python'] + '\n')
        self.assertEqual(stat.S_IMODE(interp_file.stat().st_mode), 0o600)
        # Internal symlink inside runtime/python/<hash>/bin/python3 -> python3.12 must be preserved.
        py_bin = Path(first['python'])
        self.assertTrue(py_bin.is_symlink())
        self.assertEqual(os.readlink(py_bin), 'python3.12')
        self.assertTrue(os.access(py_bin, os.X_OK))

        owner = control.read_service_owner(self.data)
        self.assertEqual(owner['owner'], 'app')
        self.assertEqual(owner['bundle_id'], 'net.jofun.tatai')
        self.assertFalse(owner['paused'])

        # Persist paused=True, then run a second idempotent install -> must skip zero-copy AND keep paused=True!
        control.write_service_owner(self.data, owner='app', bundle_id='net.jofun.tatai', paused=True)
        with patch.object(install, 'stage_tree', side_effect=AssertionError('must not re-stage')), \
             patch.object(app_installer, 'stage_python_runtime', side_effect=AssertionError('must not re-stage python')):
            second = app_installer.install_or_upgrade_from_bundle(resources, self.data, installed_by='1.0.0')
        self.assertTrue(second['ok'])
        self.assertFalse(second['changed'])
        self.assertTrue(second['skipped'])
        self.assertTrue(second['paused'])
        self.assertTrue(control.read_service_owner(self.data)['paused'])

    def test_upgrade_prunes_older_than_current_plus_previous(self):
        r1, _ = self._build_bundle('v1', marker='1.0.0', py_tag='py1')
        r2, _ = self._build_bundle('v2', marker='1.1.0', py_tag='py2')
        r3, _ = self._build_bundle('v3', marker='1.2.0', py_tag='py3')

        res1 = app_installer.install_or_upgrade_from_bundle(r1, self.data, installed_by='1.0.0')
        res2 = app_installer.install_or_upgrade_from_bundle(r2, self.data, installed_by='1.1.0')
        self.assertTrue(res2['upgraded'])
        self.assertEqual(res2['pruned'], {'releases': [], 'python': []})
        self.assertTrue(Path(res1['release_root']).is_dir())
        self.assertTrue(Path(res2['release_root']).is_dir())
        self.assertTrue((self.data / 'runtime' / 'python' / res1['python_hash']).is_dir())
        self.assertTrue((self.data / 'runtime' / 'python' / res2['python_hash']).is_dir())

        # Installing v3 should prune v1 while retaining v2 (previous) and v3 (current).
        res3 = app_installer.install_or_upgrade_from_bundle(r3, self.data, installed_by='1.2.0')
        self.assertTrue(res3['upgraded'])
        self.assertEqual(res3['pruned']['releases'], [res1['content_hash']])
        self.assertEqual(res3['pruned']['python'], [res1['python_hash']])
        self.assertFalse(Path(res1['release_root']).exists())
        self.assertFalse((self.data / 'runtime' / 'python' / res1['python_hash']).exists())
        self.assertTrue(Path(res2['release_root']).is_dir())
        self.assertTrue(Path(res3['release_root']).is_dir())
        self.assertTrue((self.data / 'runtime' / 'python' / res2['python_hash']).is_dir())
        self.assertTrue((self.data / 'runtime' / 'python' / res3['python_hash']).is_dir())

    def test_corrupted_upgrade_auto_rollback_restores_healthy_previous_version(self):
        r1, _ = self._build_bundle('good', marker='1.0.0', py_tag='py1', fail_server=False)
        r2, _ = self._build_bundle('bad', marker='2.0.0', py_tag='py2', fail_server=True)

        good = app_installer.install_or_upgrade_from_bundle(r1, self.data, installed_by='1.0.0')
        bad = app_installer.install_or_upgrade_from_bundle(r2, self.data, installed_by='2.0.0')
        self.assertTrue(bad['upgraded'])

        # Simulate launching the newly upgraded release -> server crashes (non-zero exit).
        bad_run = subprocess.run(
            [bad['python'], str(Path(bad['release_root']) / 'scripts' / 'server.py')],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertNotEqual(bad_run.returncode, 0)

        # Trigger automatic rollback via rollback_app_runtime (auto-locating latest -app-install report).
        rb = app_installer.rollback_app_runtime(self.data)
        self.assertTrue(rb['ok'])
        self.assertEqual(rb['release_root'], good['release_root'])
        self.assertEqual(rb['python'], good['python'])
        self.assertTrue((Path(bad['report_dir']) / 'app-rollback.json').is_file())

        # Verify runtime-location.json and runtime/interpreter now point back to v1 and execute cleanly.
        locator = json.loads((self.data / 'runtime-location.json').read_text(encoding='utf-8'))
        self.assertEqual(locator['root'], good['release_root'])
        self.assertEqual(locator['python'], good['python'])
        self.assertEqual((self.data / 'runtime' / 'interpreter').read_text(encoding='utf-8'), good['python'] + '\n')

        restored_run = subprocess.run(
            [locator['python'], str(Path(locator['root']) / 'scripts' / 'server.py')],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(restored_run.returncode, 0)
        self.assertIn('ok:1.0.0', restored_run.stdout)

    def test_service_owner_paused_coordinates_with_ensure_server(self):
        r1, _ = self._build_bundle('p', marker='1.0.0', use_shim=True)
        res = app_installer.install_or_upgrade_from_bundle(r1, self.data, installed_by='1.0.0')
        release_root = Path(res['release_root'])

        # Mark paused=True in service-owner.json -> ensure_server returns False immediately with zero probing.
        control.write_service_owner(self.data, owner='app', bundle_id='net.jofun.tatai', paused=True)
        with patch.object(control, '_ready') as ready, \
             patch.object(control, '_health') as health, \
             patch.object(control.subprocess, 'Popen') as popen:
            self.assertFalse(control.ensure_server(root=release_root, data_dir=self.data, timeout=1))
        ready.assert_not_called()
        health.assert_not_called()
        popen.assert_not_called()
        self.assertFalse((self.data / 'service-control.log').exists())

        # Resume (paused=False) -> ensure_server checks _ready but still never spawns its own service.
        control.write_service_owner(self.data, owner='app', bundle_id='net.jofun.tatai', paused=False)
        with patch.object(control, '_expected_version', return_value=res['version']), \
             patch.object(control, '_ready', return_value=None) as ready, \
             patch.object(control.subprocess, 'Popen') as popen:
            self.assertFalse(control.ensure_server(root=release_root, data_dir=self.data, timeout=1))
        ready.assert_called_once()
        popen.assert_not_called()

    def test_security_rejects_escaping_python_symlink_and_tampered_manifest(self):
        # 1. Escaping symlink inside python runtime must be rejected
        bad_py = self.root / 'bad-py'
        (bad_py / 'bin').mkdir(parents=True)
        (bad_py / 'bin' / 'python3').symlink_to('/usr/bin/python3')
        with self.assertRaises(app_installer.AppInstallError):
            app_installer.python_runtime_manifest(bad_py)

        # 2. Tampered payload manifest hash must be rejected before staging
        r1, _ = self._build_bundle('tamper', marker='1.0.0', use_shim=True)
        manifest_path = r1 / 'payload' / 'manifest.json'
        m = json.loads(manifest_path.read_text(encoding='utf-8'))
        m['content_hash'] = '0' * 64
        m['manifest_hash'] = '0' * 64
        manifest_path.write_text(json.dumps(m), encoding='utf-8')
        with self.assertRaises(app_installer.AppInstallError):
            app_installer.install_or_upgrade_from_bundle(r1, self.data)

    def test_assemble_bundle_precompiles_pyc_while_staging_clean_release(self):
        project = _make_fake_project(self.root / 'proj-pyc', marker='pyc1')
        py_src = _make_fake_python_src(self.root / 'py-src-pyc', tag='py-pyc')
        resources = self.root / 'pyc.app' / 'Contents' / 'Resources'
        info = app_installer.assemble_bundle(
            project,
            resources,
            app_version='1.0.0',
            python_src=py_src,
            compile_pyc=True,
        )
        self.assertTrue(info['payload']['precompiled_pyc'])
        pyc_files = list((resources / 'payload').rglob('*.pyc'))
        self.assertTrue(pyc_files, 'expected precompiled .pyc files in Contents/Resources/payload')

        installed = app_installer.install_or_upgrade_from_bundle(resources, self.data, installed_by='1.0.0')
        self.assertTrue(installed['ok'])
        # Staged immutable release stays clean (matches backend_manifest with zero __pycache__).
        release = Path(installed['release_root'])
        self.assertEqual(list(release.rglob('*.pyc')), [])
        self.assertTrue((release / 'scripts' / 'server.py').is_file())

    def test_cli_roundtrip_assemble_install_status_and_rollback(self):
        proj1 = _make_fake_project(self.root / 'cli-p1', marker='1.0.0')
        proj2 = _make_fake_project(self.root / 'cli-p2', marker='2.0.0')
        res1_dir = self.root / 'cli1.app' / 'Contents' / 'Resources'
        res2_dir = self.root / 'cli2.app' / 'Contents' / 'Resources'

        env = {**os.environ, 'PYTHONPATH': str(ROOT) + os.pathsep + os.environ.get('PYTHONPATH', '')}

        def run_cli(*args):
            return subprocess.run(
                [sys.executable, '-B', '-m', 'tatai.install.cli', *args],
                capture_output=True,
                text=True,
                timeout=20,
                env=env,
            )

        a1 = run_cli('assemble-bundle', '--project-root', str(proj1), '--resources-dir', str(res1_dir),
                     '--app-version', '1.0.0', '--use-local-python-shim', '--shim-python', sys.executable)
        self.assertEqual(a1.returncode, 0, a1.stderr)
        self.assertTrue(json.loads(a1.stdout)['ok'])

        a2 = run_cli('assemble-bundle', '--project-root', str(proj2), '--resources-dir', str(res2_dir),
                     '--app-version', '2.0.0', '--use-local-python-shim', '--shim-python', sys.executable)
        self.assertEqual(a2.returncode, 0, a2.stderr)

        i1 = run_cli('install-from-bundle', '--bundle-resources', str(res1_dir), '--data-dir', str(self.data))
        self.assertEqual(i1.returncode, 0, i1.stderr)
        d1 = json.loads(i1.stdout)
        self.assertTrue(d1['ok'])
        self.assertFalse(d1['upgraded'])

        i2 = run_cli('install-from-bundle', '--bundle-resources', str(res2_dir), '--data-dir', str(self.data))
        self.assertEqual(i2.returncode, 0, i2.stderr)
        d2 = json.loads(i2.stdout)
        self.assertTrue(d2['upgraded'])

        st = run_cli('status', '--data-dir', str(self.data))
        self.assertEqual(st.returncode, 0, st.stderr)
        st_data = json.loads(st.stdout)
        self.assertEqual(st_data['locator']['root'], d2['release_root'])
        self.assertEqual(st_data['owner']['owner'], 'app')

        rb = run_cli('rollback', '--data-dir', str(self.data))
        self.assertEqual(rb.returncode, 0, rb.stderr)
        rb_data = json.loads(rb.stdout)
        self.assertEqual(rb_data['release_root'], d1['release_root'])

    def test_plugins_sync_tatai_names_idempotency_and_host_fallbacks(self):
        # 1. assemble_bundle_plugins must recognize both session-board* and tatai* directories.
        project = _make_fake_project(self.root / 'proj-tatai', marker='1.0.0')
        # Add tatai, tatai-claude, tatai-antigravity plugin trees alongside an unrelated dir to ignore.
        for name in ('tatai', 'tatai-claude', 'tatai-antigravity'):
            pdir = project / 'plugins' / name
            pdir.mkdir(parents=True, exist_ok=True)
            (pdir / 'README.txt').write_text(f'plugin {name}\n', encoding='utf-8')
        (project / 'plugins' / 'unrelated-other').mkdir(parents=True, exist_ok=True)
        (project / 'plugins' / 'unrelated-other' / 'x.txt').write_text('ignore me\n', encoding='utf-8')

        resources = self.root / 'tatai.app' / 'Contents' / 'Resources'
        assembled = app_installer.assemble_bundle(
            project,
            resources,
            app_version='1.0.0',
            use_local_python_shim=True,
            shim_python=sys.executable,
        )
        plugin_names = set(assembled['plugins']['plugins'])
        self.assertEqual(plugin_names, {'session-board', 'tatai', 'tatai-claude', 'tatai-antigravity'})
        self.assertNotIn('unrelated-other', plugin_names)

        # 2. First install atomically syncs <data>/runtime/plugins/ + plugins-manifest.json
        #    without modifying releases/<hash> (manifest_hash integrity preserved).
        first = app_installer.install_or_upgrade_from_bundle(resources, self.data, installed_by='1.0.0')
        self.assertTrue(first['ok'])
        self.assertTrue(first['changed'])
        self.assertEqual(set(first['plugins_synced']), plugin_names)
        runtime_plugins = self.data / 'runtime' / 'plugins'
        self.assertTrue((runtime_plugins / 'plugins-manifest.json').is_file())
        for name in plugin_names:
            self.assertTrue((runtime_plugins / name).is_dir())
        # Verify releases/<hash> has no plugins/ injected inside it.
        self.assertFalse((Path(first['release_root']) / 'plugins').exists())

        # 3. Deleting plugins-manifest.json invalidates the fast-path idempotent check and re-syncs.
        (runtime_plugins / 'plugins-manifest.json').unlink()
        resync = app_installer.install_or_upgrade_from_bundle(resources, self.data, installed_by='1.0.0')
        self.assertTrue(resync['changed'])
        self.assertFalse(resync['skipped'])
        self.assertTrue((runtime_plugins / 'plugins-manifest.json').is_file())

        # Subsequent call hits fast-path skip cleanly.
        skipped = app_installer.install_or_upgrade_from_bundle(resources, self.data, installed_by='1.0.0')
        self.assertTrue(skipped['skipped'])
        self.assertFalse(skipped['changed'])

        # 4. Verify host installers fall back to <data>/runtime/plugins/<name> when release has no plugins/.
        import claude_integration
        import antigravity_integration

        release_root = Path(first['release_root'])
        (release_root / 'scripts' / 'claude_hook.py').write_text('# stub\n', encoding='utf-8')
        (release_root / 'scripts' / 'antigravity_hook.py').write_text('# stub\n', encoding='utf-8')

        # Copy real repo plugins into <data>/runtime/plugins/ for full package validation.
        for plugin_name in (install.PLUGIN_NAMES[0], claude_integration.PLUGIN, antigravity_integration.PLUGIN):
            dst = runtime_plugins / plugin_name
            if dst.exists():
                import shutil
                shutil.rmtree(dst)
            import shutil
            shutil.copytree(ROOT / 'plugins' / plugin_name, dst)

        # Codex make_plan / package_info fallback when project_root has no plugins/ dir.
        plan = install.make_plan(release_root, self.data, self.root / 'fake-home', codex=True)
        self.assertEqual(len(plan['packages']), 1)
        self.assertEqual(
            Path(plan['packages'][0]['source']).resolve(),
            (runtime_plugins / install.PLUGIN_NAMES[0]).resolve(),
        )

        # Symlinked project/plugins/<name> must still be rejected rather than silently falling back.
        sym_proj = self.root / 'sym-proj'
        (sym_proj / 'plugins').mkdir(parents=True)
        (sym_proj / 'plugins' / install.PLUGIN_NAMES[0]).symlink_to(runtime_plugins / install.PLUGIN_NAMES[0])
        with self.assertRaises(install.InstallError):
            install.package_info(sym_proj, install.PLUGIN_NAMES[0], plugins_root=runtime_plugins)

        # Claude & Antigravity plan() fallback when module's own parents[1]/plugins/<PLUGIN> is absent.
        fake_claude_file = release_root / 'scripts' / 'claude_integration.py'
        fake_agy_file = release_root / 'scripts' / 'antigravity_integration.py'
        with patch.object(claude_integration, '__file__', str(fake_claude_file)):
            c_plan = claude_integration.plan(self.data)
            self.assertEqual(Path(c_plan['source']).resolve(), (runtime_plugins / claude_integration.PLUGIN).resolve())
        with patch.object(antigravity_integration, '__file__', str(fake_agy_file)):
            a_plan = antigravity_integration.plan(self.data)
            self.assertEqual(Path(a_plan['source']).resolve(), (runtime_plugins / antigravity_integration.PLUGIN).resolve())

        # admin._default_install_host('codex', ...) uses <data>/runtime/plugins fallback and stages snapshot.
        from tatai.web.handlers import admin as admin_handlers
        import app_server_bridge
        fake_admin_file = release_root / 'tatai' / 'web' / 'handlers' / 'admin.py'
        fake_home = self.root / 'fake-home'
        fake_home.mkdir(exist_ok=True)
        staged_calls = []
        orig_stage = install.stage_tree

        def record_stage(src, dst, files):
            staged_calls.append((Path(src).resolve(), Path(dst).resolve()))
            return orig_stage(src, dst, files)

        with patch.object(admin_handlers, '__file__', str(fake_admin_file)), \
             patch.object(Path, 'home', return_value=fake_home), \
             patch.object(install, 'stage_tree', side_effect=record_stage), \
             patch.object(install, 'snapshot_packages', return_value={}), \
             patch.object(install, 'register_packages', return_value=[]), \
             patch.object(install, 'add_plugin'), \
             patch.object(install, 'trust_reviewed_hooks', return_value=[]), \
             patch.object(app_server_bridge, 'resolve_codex_cli', return_value=Path('/fake/codex')):
            codex_res = admin_handlers._default_install_host('codex', self.data, {})
        self.assertTrue(codex_res['ok'])
        self.assertEqual(len(staged_calls), 1)
        self.assertEqual(staged_calls[0][0], (runtime_plugins / install.PLUGIN_NAMES[0]).resolve())
        self.assertTrue(staged_calls[0][1].is_dir())

    def test_fresh_bundle_install_enables_auth_enforce_and_never_overwrites_existing(self):
        resources, _ = self._build_bundle('auth-fresh', marker='1.0.0', use_shim=True)

        # 1. Truly fresh data directory -> creates 0600 auth-settings.json with {"enforce": true}.
        fresh_data = self.root / 'fresh-data'
        fresh_data.mkdir()
        res = app_installer.install_or_upgrade_from_bundle(resources, fresh_data, installed_by='1.0.0')
        self.assertTrue(res['auth_enforce_initialized'])
        auth_file = fresh_data / 'auth-settings.json'
        self.assertTrue(auth_file.is_file())
        self.assertEqual(stat.S_IMODE(auth_file.stat().st_mode), 0o600)
        self.assertEqual(json.loads(auth_file.read_text(encoding='utf-8')), {'enforce': True})

        # 2. Existing auth-settings.json (enforce: false) must NEVER be overwritten.
        explicit_off = self.root / 'explicit-off-data'
        explicit_off.mkdir()
        (explicit_off / 'auth-settings.json').write_text('{"enforce": false}\n', encoding='utf-8')
        res_off = app_installer.install_or_upgrade_from_bundle(resources, explicit_off, installed_by='1.0.0')
        self.assertFalse(res_off['auth_enforce_initialized'])
        self.assertEqual(
            json.loads((explicit_off / 'auth-settings.json').read_text(encoding='utf-8')),
            {'enforce': False},
        )

        # 3. Existing legacy markers (board-state.sqlite3 / observed-sessions.json / runtime-location.json)
        #    indicate an existing installation -> must NOT create auth-settings.json.
        for marker_name, marker_body in (
            ('board-state.sqlite3', b'stub-db'),
            ('observed-sessions.json', b'{}\n'),
            ('runtime-location.json', b'{"schema": 1, "root": "/old"}\n'),
        ):
            existing_dir = self.root / ('existing-' + marker_name.replace('.', '-'))
            existing_dir.mkdir()
            (existing_dir / marker_name).write_bytes(marker_body)
            res_ex = app_installer.install_or_upgrade_from_bundle(resources, existing_dir, installed_by='1.0.0')
            self.assertFalse(res_ex['auth_enforce_initialized'], marker_name)
            self.assertFalse((existing_dir / 'auth-settings.json').exists(), marker_name)


if __name__ == '__main__':
    unittest.main()
