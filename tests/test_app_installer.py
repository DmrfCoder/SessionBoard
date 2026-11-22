"""Tests for tatai.install.app_installer and tatai.install.cli (M4-5)."""
import json
import os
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


if __name__ == '__main__':
    unittest.main()
