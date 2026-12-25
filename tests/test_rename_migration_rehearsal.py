"""M4-7 isolated rehearsal tests: identity switch (Python+Swift+plugins), data migration, and lossless rollback.

Runs 100% inside `$TMPDIR` with temporary repo copies, temporary HOME, WAL-enabled SQLite databases,
sensitive relay/remote/Feishu/permission files, and injected launchctl/plugin hooks.
Never touches the active repository's `tatai/identity.py` / `Identity.swift` or real user directories.
"""
from contextlib import closing
import json
import os
from pathlib import Path
import plistlib
import runpy
import shutil
import sqlite3
import stat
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

from tatai.install import app_installer, rename_switch  # noqa: E402


def _mode(path):
    return stat.S_IMODE(os.lstat(path).st_mode)


class IdentitySwitchRehearsalTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix='tatai-id-rehearsal-')
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        self.repo_copy = self.tmp / 'repo-copy'

        # Copy identity files, top-level helper scripts, and all plugin trees into a temporary repo clone.
        self.originals = {}
        for rel in (
            'tatai/identity.py',
            'macos/Sources/TataiKit/Identity.swift',
            *rename_switch._TOP_LEVEL_SCRIPT_PATHS,
        ):
            src = ROOT / rel
            if src.is_file():
                dst = self.repo_copy / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
                self.originals[rel] = src.read_bytes()

        plugins_src = ROOT / 'plugins'
        shutil.copytree(plugins_src, self.repo_copy / 'plugins')
        for p in sorted((self.repo_copy / 'plugins').rglob('*')):
            if p.is_file() and not p.is_symlink():
                rel = p.relative_to(self.repo_copy).as_posix()
                self.originals[rel] = p.read_bytes()

    def test_current_checkout_remains_on_legacy_profile_per_d2(self):
        report = rename_switch.verify_identity_alignment(ROOT, expected_profile='legacy')
        self.assertTrue(report['ok'])
        self.assertEqual(report['profile'], 'legacy')

    def test_tower_mcp_shim_brand_switch_respects_default_and_env_and_reverts(self):
        legacy = 'plugins/session-board-antigravity/scripts/tower_mcp_shim.py'
        self.assertIn(legacy, rename_switch._PLUGIN_HOOK_CLIENT_PATHS)
        result = rename_switch.apply_identity_profile(self.repo_copy, profile='tower')
        self.assertEqual(result['alignment']['profile'], 'tower')
        shim_path = self.repo_copy / 'plugins/tower-antigravity/scripts/tower_mcp_shim.py'
        source = shim_path.read_text(encoding='utf-8')
        self.assertIn("DATA = Path.home() / 'Library/Application Support/Tower'", source)
        self.assertIn("DATA_DIR_ENV = 'TOWER_DATA_DIR'", source)
        home = self.tmp / 'isolated-home'
        legacy_data = home / '.codex/session-board-ui'
        legacy_data.mkdir(parents=True)
        (legacy_data / 'runtime-location.json').write_text('{}', encoding='utf-8')
        with patch.dict(os.environ, {'HOME': str(home)}, clear=True):
            shim = runpy.run_path(str(shim_path))
            self.assertEqual(shim['data_dir'](), home / 'Library/Application Support/Tower')
            explicit = self.tmp / 'explicit-data'
            with patch.dict(os.environ, {'TOWER_DATA_DIR': str(explicit)}):
                self.assertEqual(shim['data_dir'](), explicit)
        rename_switch.apply_identity_profile(self.repo_copy, profile='legacy')
        self.assertEqual((self.repo_copy / legacy).read_bytes(), self.originals[legacy])

    def test_read_session_skill_is_identical_across_plugins_and_staged_for_tower(self):
        relative = 'scripts/read_session.py'
        skill = 'skills/read-tower-session/SKILL.md'
        source = (self.repo_copy / relative).read_bytes()
        names = ('session-board', 'session-board-antigravity', 'session-board-claude')
        for name in names:
            plugin = self.repo_copy / 'plugins' / name
            self.assertEqual((plugin / relative).read_bytes(), source)
            self.assertTrue((plugin / skill).is_file())

        result = rename_switch.apply_identity_profile(self.repo_copy, profile='tower')
        self.assertEqual(result['alignment']['profile'], 'tower')
        expected = source.replace(b"DEFAULT_DATA_DIR = '.codex/session-board-ui'",
                                  b"DEFAULT_DATA_DIR = 'Library/Application Support/Tower'")
        self.assertEqual((self.repo_copy / relative).read_bytes(), expected)
        bundle = self.tmp / 'bundle-plugins'
        installed = self.tmp / 'runtime' / 'plugins'
        app_installer.assemble_bundle_plugins(self.repo_copy, bundle)
        manifest = json.loads((bundle / 'plugins-manifest.json').read_text(encoding='utf-8'))
        app_installer.stage_bundle_plugins(bundle, installed, manifest)
        codex = json.loads((installed / 'tower/.codex-plugin/plugin.json').read_text(encoding='utf-8'))
        self.assertEqual(codex['skills'], './skills/')
        for name in ('tower', 'tower-antigravity', 'tower-claude'):
            plugin = installed / name
            self.assertEqual((plugin / relative).read_bytes(), expected)
            self.assertTrue((plugin / skill).is_file())
            self.assertTrue(os.access(plugin / 'scripts/run-python.sh', os.X_OK))

    def test_schedule_skill_is_identical_across_plugins_and_staged_for_tower(self):
        relative = 'scripts/tower_schedule.py'
        skill = 'skills/tower-schedule/SKILL.md'
        source = (self.repo_copy / relative).read_bytes()
        names = ('session-board', 'session-board-antigravity', 'session-board-claude')
        for name in names:
            plugin = self.repo_copy / 'plugins' / name
            self.assertEqual((plugin / relative).read_bytes(), source)
            self.assertEqual((plugin / skill).read_bytes(), (self.repo_copy / 'plugins/session-board' / skill).read_bytes())

        result = rename_switch.apply_identity_profile(self.repo_copy, profile='tower')
        self.assertEqual(result['alignment']['profile'], 'tower')
        expected = source.replace(b"DEFAULT_DATA_DIR = '.codex/session-board-ui'",
                                  b"DEFAULT_DATA_DIR = 'Library/Application Support/Tower'")
        self.assertEqual((self.repo_copy / relative).read_bytes(), expected)
        bundle = self.tmp / 'bundle-plugins'
        installed = self.tmp / 'runtime' / 'plugins'
        app_installer.assemble_bundle_plugins(self.repo_copy, bundle)
        manifest = json.loads((bundle / 'plugins-manifest.json').read_text(encoding='utf-8'))
        app_installer.stage_bundle_plugins(bundle, installed, manifest)
        codex = json.loads((installed / 'tower/.codex-plugin/plugin.json').read_text(encoding='utf-8'))
        self.assertEqual(codex['skills'], './skills/')
        for name in ('tower', 'tower-antigravity', 'tower-claude'):
            plugin = installed / name
            self.assertEqual((plugin / relative).read_bytes(), expected)
            self.assertTrue((plugin / skill).is_file())
            self.assertTrue(os.access(plugin / 'scripts/run-python.sh', os.X_OK))

    def test_switch_to_tatai_aligns_python_swift_plugins_and_reverts_byte_for_byte(self):
        # 1. Start aligned on legacy profile.
        before = rename_switch.verify_identity_alignment(self.repo_copy, expected_profile='legacy')
        self.assertEqual(before['profile'], 'legacy')

        # 1b. Dry-run must not rename directories or mutate any file.
        dry = rename_switch.apply_identity_profile(self.repo_copy, profile='tatai', dry_run=True)
        self.assertTrue(dry['ok'])
        self.assertTrue(dry['dry_run'])
        self.assertEqual(len(dry['renamed_dirs']), 3)
        self.assertTrue((self.repo_copy / 'plugins' / 'session-board').is_dir())
        self.assertFalse((self.repo_copy / 'plugins' / 'tatai').exists())

        # 2. Switch temporary copy to 'tatai' profile.
        res_tatai = rename_switch.apply_identity_profile(self.repo_copy, profile='tatai')
        self.assertTrue(res_tatai['ok'])
        self.assertEqual(res_tatai['profile'], 'tatai')
        self.assertEqual(res_tatai['alignment']['profile'], 'tatai')
        self.assertEqual(len(res_tatai['renamed_dirs']), 3)

        py_vals = res_tatai['alignment']['python']
        swift_vals = res_tatai['alignment']['swift']
        self.assertEqual(py_vals['BUNDLE_NAME'], 'Tatai')
        self.assertEqual(py_vals['PRODUCT_NAME'], '塔台')
        self.assertEqual(py_vals['SERVICE'], 'tatai')
        self.assertEqual(py_vals['DATA_DIR_PARENT'], 'Library/Application Support')
        self.assertEqual(py_vals['DATA_DIR_NAME'], 'Tatai')
        self.assertEqual(py_vals['LAUNCHD_LABEL'], 'net.jofun.tatai')
        self.assertEqual(py_vals['ENV_DATA_DIR'], 'TATAI_DATA_DIR')
        self.assertEqual(py_vals['ENV_PORT'], 'TATAI_PORT')
        self.assertEqual(py_vals['CODEX_PLUGIN'], 'tatai')
        self.assertEqual(py_vals['CLAUDE_PLUGIN'], 'tatai-claude')
        self.assertEqual(py_vals['CLAUDE_MARKETPLACE'], 'tatai-local')
        self.assertEqual(py_vals['ANTIGRAVITY_PLUGIN'], 'tatai-antigravity')
        self.assertEqual(py_vals['ANTIGRAVITY_SIDECAR_ID'], 'tatai-antigravity/app_bridge')
        self.assertEqual(py_vals['COOKIE_SESSION'], 'tatai_auth')

        # ASCII bundle name separated from Chinese displayName.
        self.assertEqual(swift_vals['appName'], 'Tatai')
        self.assertEqual(swift_vals['displayName'], '塔台')
        self.assertEqual(swift_vals['serviceName'], 'tatai')
        self.assertEqual(swift_vals['dataDirectoryRelativePath'], 'Library/Application Support/Tatai')
        self.assertEqual(swift_vals['legacyLaunchdLabel'], 'net.jofun.tatai')
        self.assertEqual(swift_vals['dataDirectoryEnvironmentVariable'], 'TATAI_DATA_DIR')
        self.assertEqual(swift_vals['portEnvironmentVariable'], 'TATAI_PORT')

        # Top-level run-python.sh & trae_hook_client.py switched cleanly and kept exec bit.
        run_py = self.repo_copy / 'scripts' / 'run-python.sh'
        run_py_text = run_py.read_text(encoding='utf-8')
        self.assertIn('TATAI_DATA_DIR', run_py_text)
        self.assertIn('Library/Application Support/Tatai', run_py_text)
        self.assertNotIn('BOARD_DATA_DIR', run_py_text)
        self.assertNotIn('.codex/session-board-ui', run_py_text)
        self.assertTrue(os.access(run_py, os.X_OK))

        # All three plugin directories renamed to plugins/tatai* and manifests rewritten cleanly.
        for legacy_dir, tatai_dir in (
            ('session-board', 'tatai'),
            ('session-board-claude', 'tatai-claude'),
            ('session-board-antigravity', 'tatai-antigravity'),
        ):
            self.assertFalse((self.repo_copy / 'plugins' / legacy_dir).exists(), legacy_dir)
            self.assertTrue((self.repo_copy / 'plugins' / tatai_dir).is_dir(), tatai_dir)

        codex_manifest = json.loads(
            (self.repo_copy / 'plugins/tatai/.codex-plugin/plugin.json').read_text(encoding='utf-8')
        )
        self.assertEqual(codex_manifest['name'], 'tatai')
        self.assertEqual(codex_manifest['interface']['displayName'], '塔台')
        mcp_json = json.loads((self.repo_copy / 'plugins/tatai/.mcp.json').read_text(encoding='utf-8'))
        env_vars = mcp_json['mcpServers']['session_board_ui_relay']['env_vars']
        self.assertIn('TATAI_DATA_DIR', env_vars)
        self.assertNotIn('BOARD_DATA_DIR', env_vars)

        claude_manifest = json.loads(
            (self.repo_copy / 'plugins/tatai-claude/.claude-plugin/plugin.json').read_text(encoding='utf-8')
        )
        self.assertEqual(claude_manifest['name'], 'tatai-claude')

        agy_manifest = json.loads(
            (self.repo_copy / 'plugins/tatai-antigravity/plugin.json').read_text(encoding='utf-8')
        )
        self.assertEqual(agy_manifest['name'], 'tatai-antigravity')
        self.assertEqual(agy_manifest['displayName'], '塔台 Antigravity')
        agy_hooks = json.loads((self.repo_copy / 'plugins/tatai-antigravity/hooks.json').read_text(encoding='utf-8'))
        self.assertIn('tatai', agy_hooks)
        self.assertNotIn('session-board', agy_hooks)
        agy_sidecar = json.loads(
            (self.repo_copy / 'plugins/tatai-antigravity/sidecars/app_bridge/sidecar.json').read_text(encoding='utf-8')
        )
        self.assertEqual(agy_sidecar['display_name'], '塔台 App Bridge')

        # Plugin hook clients inside plugins/tatai* switched cleanly to Tatai default data directory and env var.
        for pspec in rename_switch._PLUGIN_DIR_SPECS:
            tatai_dir = self.repo_copy / 'plugins' / pspec['tatai_dir']
            for rel in pspec['client_files']:
                p = tatai_dir / rel
                self.assertTrue(p.is_file(), str(p))
                text = p.read_text(encoding='utf-8')
                if rel in ('scripts/read_session.py', 'scripts/tower_schedule.py'):
                    self.assertIn("DEFAULT_DATA_DIR = 'Library/Application Support/Tatai'", text)
                    self.assertIn('.codex/session-board-ui', text)
                    self.assertIn('BOARD_DATA_DIR', text)
                    continue
                if rel == 'scripts/tower_mcp_shim.py':
                    self.assertIn("DATA = Path.home() / 'Library/Application Support/Tatai'", text)
                    self.assertIn("DATA_DIR_ENV = 'TATAI_DATA_DIR'", text)
                    self.assertIn("env['BOARD_DATA_DIR'] = str(data)", text)
                    continue
                self.assertNotIn('.codex/session-board-ui', text, str(p))
                self.assertNotIn('BOARD_DATA_DIR', text, str(p))
                if rel.endswith('.mcp.json'):
                    self.assertIn('TATAI_DATA_DIR', text, str(p))
                else:
                    self.assertIn('Library/Application Support/Tatai', text, str(p))

        # Verify misalignment detection catches drift if only one side is edited.
        swift_path = self.repo_copy / 'macos/Sources/TataiKit/Identity.swift'
        drifted = swift_path.read_text(encoding='utf-8').replace('serviceName: "tatai"', 'serviceName: "wrong"')
        swift_path.write_text(drifted, encoding='utf-8')
        with self.assertRaises(rename_switch.RenameSwitchError):
            rename_switch.verify_identity_alignment(self.repo_copy)

        # 3. Revert back to 'legacy' and assert exact directory & byte-for-byte restoration across every file.
        res_legacy = rename_switch.apply_identity_profile(self.repo_copy, profile='legacy')
        self.assertTrue(res_legacy['ok'])
        self.assertEqual(res_legacy['alignment']['profile'], 'legacy')
        self.assertEqual(len(res_legacy['renamed_dirs']), 3)

        for legacy_dir, tatai_dir in (
            ('session-board', 'tatai'),
            ('session-board-claude', 'tatai-claude'),
            ('session-board-antigravity', 'tatai-antigravity'),
        ):
            self.assertTrue((self.repo_copy / 'plugins' / legacy_dir).is_dir(), legacy_dir)
            self.assertFalse((self.repo_copy / 'plugins' / tatai_dir).exists(), tatai_dir)

        for rel, expected_bytes in self.originals.items():
            actual_path = self.repo_copy / rel
            self.assertTrue(actual_path.is_file(), f'Missing restored file: {rel}')
            self.assertEqual(actual_path.read_bytes(), expected_bytes, f'File did not restore byte-for-byte: {rel}')

    def test_cli_blocks_mutating_active_checkout_without_explicit_opt_in(self):
        proc = subprocess.run(
            [
                sys.executable,
                str(ROOT / 'scripts' / 'rename_switch.py'),
                'switch-identity',
                '--repo',
                str(ROOT),
                '--profile',
                'tatai',
            ],
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn('--allow-current-repo', proc.stderr)
        # Confirm active checkout remained untouched.
        rename_switch.verify_identity_alignment(ROOT, expected_profile='legacy')


class DataMigrationAndRollbackRehearsalTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix='tatai-data-rehearsal-')
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.home = self.root / 'home'
        self.launch_agents = self.home / 'Library' / 'LaunchAgents'
        self.old_data = self.home / '.codex' / 'session-board-ui'
        self.new_data = self.home / 'Library' / 'Application Support' / 'Tatai'
        for d in (self.home, self.launch_agents, self.old_data):
            d.mkdir(parents=True, exist_ok=True)
        os.chmod(self.old_data, 0o700)

        # 1. Populate WAL-enabled SQLite databases with active WAL data not yet checkpointed.
        self.board_db = self.old_data / 'board-state.sqlite3'
        conn = sqlite3.connect(str(self.board_db))
        try:
            conn.execute('PRAGMA journal_mode=WAL')
            conn.execute('PRAGMA wal_autocheckpoint=0')
            conn.execute('CREATE TABLE observed_sessions (session_id TEXT PRIMARY KEY, title TEXT, provider TEXT)')
            conn.execute('CREATE TABLE read_markers (session_id TEXT PRIMARY KEY, seen_at REAL)')
            conn.execute(
                'INSERT INTO observed_sessions VALUES (?, ?, ?)',
                ('sess-codex-1', '重构发布脚本', 'codex'),
            )
            conn.execute(
                'INSERT INTO observed_sessions VALUES (?, ?, ?)',
                ('sess-claude-2', '实现飞书审批卡', 'claude'),
            )
            conn.execute('INSERT INTO read_markers VALUES (?, ?)', ('sess-codex-1', 1763800123.5))
            conn.commit()
        finally:
            conn.close()
        os.chmod(self.board_db, 0o600)

        self.hosts_db = self.old_data / 'session-hosts.sqlite3'
        conn2 = sqlite3.connect(str(self.hosts_db))
        try:
            conn2.execute('PRAGMA journal_mode=WAL')
            conn2.execute('PRAGMA wal_autocheckpoint=0')
            conn2.execute('CREATE TABLE cli_continuations (root_id TEXT PRIMARY KEY, child_id TEXT)')
            conn2.execute('INSERT INTO cli_continuations VALUES (?, ?)', ('sess-claude-2', 'cli-fork-99'))
            conn2.commit()
        finally:
            conn2.close()
        os.chmod(self.hosts_db, 0o600)

        # 2. Populate relay/ (production path) AND remote/ (compat path) identity keys & paired devices.
        relay_dir = self.old_data / 'relay'
        relay_dir.mkdir(mode=0o700)
        self.relay_pem = b'-----BEGIN PRIVATE KEY-----\nMIGHAgEAMBMGByqGSM49AgEGCCqGSM49AwEH\n-----END PRIVATE KEY-----\n'
        self.relay_devices = json.dumps({
            'format': 1,
            'devices': [{'device_id': 'dev_abc123', 'name': 'iPhone 16 Pro', 'public_key': 'pub_xyz'}],
        }, ensure_ascii=False).encode('utf-8')
        (relay_dir / 'agent-identity.pem').write_bytes(self.relay_pem)
        (relay_dir / 'devices.json').write_bytes(self.relay_devices)
        os.chmod(relay_dir / 'agent-identity.pem', 0o600)
        os.chmod(relay_dir / 'devices.json', 0o600)

        remote_dir = self.old_data / 'remote'
        remote_dir.mkdir(mode=0o700)
        self.remote_identity = json.dumps({'agent_id': 'ag_test_001', 'key_b64': 'secret'}).encode('utf-8')
        self.remote_devices = json.dumps({'devices': [{'id': 'phone-1', 'name': '微信内置浏览器'}]}, ensure_ascii=False).encode('utf-8')
        (remote_dir / 'identity.json').write_bytes(self.remote_identity)
        (remote_dir / 'devices.json').write_bytes(self.remote_devices)
        os.chmod(remote_dir / 'identity.json', 0o600)
        os.chmod(remote_dir / 'devices.json', 0o600)

        # 3. Populate permissions, approvals, Feishu config/secret, and auth tokens.
        self.permissions_bytes = json.dumps({
            'version': 1,
            'configured': True,
            'tiers': {'claude_cli': 'auto_edit', 'codex_app': 'ask', 'trae': 'host'},
            'remote_cap': 'ask',
        }).encode('utf-8')
        self.approvals_bytes = json.dumps({'version': 1, 'records': [{'id': 'apr_' + 'a' * 32, 'state': 'decided'}]}).encode('utf-8')
        self.feishu_settings_bytes = json.dumps({'enabled': True, 'domain': 'feishu', 'app_id': 'cli_demo123'}).encode('utf-8')
        self.feishu_secret_bytes = json.dumps({'cli_demo123': 'super-secret-value'}).encode('utf-8')

        for fname, payload in (
            ('permissions.json', self.permissions_bytes),
            ('approvals.json', self.approvals_bytes),
            ('feishu-settings.json', self.feishu_settings_bytes),
            ('feishu-secret.json', self.feishu_secret_bytes),
            ('token', b'b' * 64 + b'\n'),
            ('connector-token', b'c' * 64 + b'\n'),
            ('remote-settings.json', b'{"enabled": true}\n'),
        ):
            p = self.old_data / fname
            p.write_bytes(payload)
            os.chmod(p, 0o600)

        # 4. Uploads, handoffs, and runtime release + interpreter with old_data absolute paths.
        upload_file = self.old_data / 'uploads' / 'sess-codex-1' / 'shot.png'
        upload_file.parent.mkdir(mode=0o700, parents=True)
        self.upload_bytes = b'\x89PNG\r\n\x1a\nfake-image-payload'
        upload_file.write_bytes(self.upload_bytes)
        os.chmod(upload_file, 0o600)

        handoff_file = self.old_data / 'handoffs' / 'sess-claude-2.md'
        handoff_file.parent.mkdir(mode=0o700, parents=True)
        self.handoff_bytes = '# 交接摘要\n已完成核心改造。\n'.encode('utf-8')
        handoff_file.write_bytes(self.handoff_bytes)
        os.chmod(handoff_file, 0o600)

        old_release = self.old_data / 'runtime' / 'releases' / 'rel-deadbeef'
        (old_release / 'scripts').mkdir(mode=0o700, parents=True)
        (old_release / 'scripts' / 'server.py').write_text('# stub\n', encoding='utf-8')

        old_py = self.old_data / 'runtime' / 'python' / 'py-1234' / 'bin' / 'python3'
        old_py.parent.mkdir(mode=0o700, parents=True)
        old_py.write_text('#!/bin/sh\nexit 0\n', encoding='utf-8')
        os.chmod(old_py, 0o700)

        (self.old_data / 'runtime' / 'interpreter').write_text(str(old_py) + '\n', encoding='utf-8')
        os.chmod(self.old_data / 'runtime' / 'interpreter', 0o600)
        (self.old_data / 'runtime-location.json').write_text(
            json.dumps({
                'schema': 2,
                'root': str(old_release),
                'python': str(old_py),
                'version': '1.0.0',
                'content_hash': 'deadbeef',
            }, indent=2) + '\n',
            encoding='utf-8',
        )
        os.chmod(self.old_data / 'runtime-location.json', 0o600)

        # 5. Legacy LaunchAgents (both board service and personal tunnel).
        self.board_plist = self.launch_agents / 'com.codex.session-board-ui.plist'
        self.board_plist_bytes = plistlib.dumps({
            'Label': 'com.codex.session-board-ui',
            'ProgramArguments': [sys.executable, str(old_release / 'scripts' / 'server.py')],
        })
        self.board_plist.write_bytes(self.board_plist_bytes)
        os.chmod(self.board_plist, 0o600)

        self.tunnel_plist = self.launch_agents / 'com.codex.session-board-tunnel.plist'
        self.tunnel_plist_bytes = plistlib.dumps({
            'Label': 'com.codex.session-board-tunnel',
            'ProgramArguments': ['/bin/sh', str(old_release / 'scripts' / 'board_tunnel.sh')],
        })
        self.tunnel_plist.write_bytes(self.tunnel_plist_bytes)
        os.chmod(self.tunnel_plist, 0o600)

    def test_preflight_blocks_when_active_turns_or_inflight_receipts(self):
        # 1. Busy activity_checker blocks before touching new_data.
        with self.assertRaises(rename_switch.RenameSwitchError):
            rename_switch.migrate_user_data_to_tatai(
                self.old_data,
                self.new_data,
                home=self.home,
                activity_checker=lambda _: {'idle': False, 'active_count': 3},
            )
        self.assertFalse(self.new_data.exists())

        # 2. In-flight native receipt blocks before touching new_data.
        receipts = self.old_data / 'native-receipts'
        receipts.mkdir(mode=0o700)
        r = receipts / 'r1.json'
        r.write_text(json.dumps({'state': 'sending'}), encoding='utf-8')
        try:
            with self.assertRaises(rename_switch.RenameSwitchError):
                rename_switch.migrate_user_data_to_tatai(
                    self.old_data,
                    self.new_data,
                    home=self.home,
                )
            self.assertFalse(self.new_data.exists())
        finally:
            r.unlink()

    def test_full_data_migration_preserves_wal_permissions_paths_and_rolls_back_cleanly(self):
        launchctl_calls = []

        def fake_launchctl(args):
            launchctl_calls.append(args)
            return {'returncode': 0, 'stdout': 'pid = 4242\n', 'stderr': ''}

        plugin_events = []

        def fake_plugin_switcher(ctx):
            plugin_events.append(('switch', ctx['legacy_identity']['CODEX_PLUGIN'], ctx['target_identity']['CODEX_PLUGIN']))
            return {
                'removed': ['session-board@personal', 'session-board-claude@session-board-local', 'session-board-antigravity'],
                'installed': ['tatai@personal', 'tatai-claude@tatai-local', 'tatai-antigravity'],
            }

        def fake_plugin_restorer(manifest, report_dir):
            plugin_events.append(('restore', manifest['action']))
            return {'restored': ['session-board@personal', 'session-board-claude@session-board-local', 'session-board-antigravity']}

        stopped = []

        # === PHASE 1: MIGRATE TO TATAI ===
        manifest = rename_switch.migrate_user_data_to_tatai(
            self.old_data,
            self.new_data,
            home=self.home,
            activity_checker=lambda _: {'idle': True, 'active_count': 0},
            stop_legacy_service_fn=lambda: stopped.append('legacy'),
            launchctl=fake_launchctl,
            remove_legacy_launchagents=True,
            plugin_switcher=fake_plugin_switcher,
        )
        self.assertTrue(manifest['ok'])
        self.assertEqual(stopped, ['legacy'])

        report_dir = Path(manifest['report_dir'])
        self.assertTrue(report_dir.name.endswith('-rename-migration'))
        self.assertTrue((report_dir / 'manifest.json').is_file())
        self.assertEqual(_mode(report_dir), 0o700)

        # Verify SQLite databases migrated cleanly as single files (no stale -wal/-shm) with all rows intact.
        new_board_db = self.new_data / 'board-state.sqlite3'
        new_hosts_db = self.new_data / 'session-hosts.sqlite3'
        self.assertTrue(new_board_db.is_file())
        self.assertTrue(new_hosts_db.is_file())
        self.assertFalse((self.new_data / 'board-state.sqlite3-wal').exists())
        self.assertFalse((self.new_data / 'session-hosts.sqlite3-wal').exists())
        self.assertEqual(_mode(new_board_db), 0o600)
        self.assertEqual(_mode(new_hosts_db), 0o600)

        with closing(sqlite3.connect(str(new_board_db))) as conn:
            sessions = conn.execute('SELECT session_id, title, provider FROM observed_sessions ORDER BY session_id').fetchall()
            markers = conn.execute('SELECT session_id, seen_at FROM read_markers').fetchall()
        self.assertEqual(
            sessions,
            [('sess-claude-2', '实现飞书审批卡', 'claude'), ('sess-codex-1', '重构发布脚本', 'codex')],
        )
        self.assertEqual(markers, [('sess-codex-1', 1763800123.5)])

        with closing(sqlite3.connect(str(new_hosts_db))) as conn:
            conts = conn.execute('SELECT root_id, child_id FROM cli_continuations').fetchall()
        self.assertEqual(conts, [('sess-claude-2', 'cli-fork-99')])

        # Verify relay/ and remote/ identity keys & paired devices migrated with 0700/0600 permissions.
        self.assertEqual(_mode(self.new_data), 0o700)
        self.assertEqual(_mode(self.new_data / 'relay'), 0o700)
        self.assertEqual(_mode(self.new_data / 'remote'), 0o700)
        self.assertEqual(_mode(self.new_data / 'relay' / 'agent-identity.pem'), 0o600)
        self.assertEqual(_mode(self.new_data / 'relay' / 'devices.json'), 0o600)
        self.assertEqual(_mode(self.new_data / 'remote' / 'identity.json'), 0o600)
        self.assertEqual(_mode(self.new_data / 'remote' / 'devices.json'), 0o600)
        self.assertEqual((self.new_data / 'relay' / 'agent-identity.pem').read_bytes(), self.relay_pem)
        self.assertEqual((self.new_data / 'relay' / 'devices.json').read_bytes(), self.relay_devices)
        self.assertEqual((self.new_data / 'remote' / 'identity.json').read_bytes(), self.remote_identity)
        self.assertEqual((self.new_data / 'remote' / 'devices.json').read_bytes(), self.remote_devices)

        # Verify permissions, approvals, Feishu settings/secret, uploads, handoffs + 0600 modes.
        for fname, expected in (
            ('permissions.json', self.permissions_bytes),
            ('approvals.json', self.approvals_bytes),
            ('feishu-settings.json', self.feishu_settings_bytes),
            ('feishu-secret.json', self.feishu_secret_bytes),
        ):
            target = self.new_data / fname
            self.assertEqual(target.read_bytes(), expected)
            self.assertEqual(_mode(target), 0o600)
        self.assertEqual((self.new_data / 'uploads' / 'sess-codex-1' / 'shot.png').read_bytes(), self.upload_bytes)
        self.assertEqual((self.new_data / 'handoffs' / 'sess-claude-2.md').read_bytes(), self.handoff_bytes)

        # Verify path prefix rewriting inside runtime-location.json & runtime/interpreter.
        new_loc = json.loads((self.new_data / 'runtime-location.json').read_text(encoding='utf-8'))
        self.assertTrue(new_loc['root'].startswith(str(self.new_data) + os.sep))
        self.assertTrue(new_loc['python'].startswith(str(self.new_data) + os.sep))
        self.assertNotIn(str(self.old_data), new_loc['root'])
        new_interp = (self.new_data / 'runtime' / 'interpreter').read_text(encoding='utf-8').strip()
        self.assertEqual(new_interp, new_loc['python'])
        self.assertTrue(Path(new_interp).is_file())
        self.assertTrue(os.access(new_interp, os.X_OK))

        # Verify legacy LaunchAgents were backed up, unloaded via launchctl, and removed.
        self.assertFalse(self.board_plist.exists())
        self.assertFalse(self.tunnel_plist.exists())
        bootout_jobs = [c[1] for c in launchctl_calls if c and c[0] == 'bootout']
        self.assertEqual(len(bootout_jobs), 2)
        self.assertTrue(any('com.codex.session-board-ui' in j for j in bootout_jobs))
        self.assertTrue(any('com.codex.session-board-tunnel' in j for j in bootout_jobs))
        self.assertEqual(plugin_events, [('switch', 'session-board', 'tatai')])

        # Verify old_data_dir was NEVER deleted and carries a read-only completion marker (0400).
        self.assertTrue(self.old_data.is_dir())
        self.assertTrue(self.board_db.is_file())
        marker = self.old_data / '.migrated-to-tatai.json'
        self.assertTrue(marker.is_file())
        self.assertEqual(_mode(marker), 0o400)

        # === PHASE 2: LOSSLESS ROLLBACK TO LEGACY ===
        rb_launchctl = []

        def fake_rb_launchctl(args):
            rb_launchctl.append(args)
            return {'returncode': 0, 'stdout': '', 'stderr': ''}

        rb = rename_switch.rollback_user_data_to_legacy(
            self.new_data,
            home=self.home,
            launchctl=fake_rb_launchctl,
            stop_new_service_fn=lambda: stopped.append('tatai'),
            plugin_restorer=fake_plugin_restorer,
        )
        self.assertTrue(rb['ok'])
        self.assertEqual(stopped, ['legacy', 'tatai'])
        self.assertTrue(rb['marker_removed'])
        self.assertFalse(marker.exists())
        self.assertTrue((report_dir / 'rollback-report.json').is_file())

        # Both legacy LaunchAgents restored byte-for-byte with 0600 and bootstrapped.
        self.assertEqual(self.board_plist.read_bytes(), self.board_plist_bytes)
        self.assertEqual(self.tunnel_plist.read_bytes(), self.tunnel_plist_bytes)
        self.assertEqual(_mode(self.board_plist), 0o600)
        self.assertEqual(_mode(self.tunnel_plist), 0o600)
        bootstrapped_plists = [c[2] for c in rb_launchctl if c and c[0] == 'bootstrap']
        self.assertEqual(set(bootstrapped_plists), {str(self.board_plist), str(self.tunnel_plist)})
        self.assertEqual(plugin_events[-1], ('restore', 'rename-migration'))

        # Old SQLite & configs remain 100% readable and intact.
        with closing(sqlite3.connect(str(self.board_db))) as conn:
            old_sessions = conn.execute('SELECT session_id FROM observed_sessions ORDER BY session_id').fetchall()
        self.assertEqual(old_sessions, [('sess-claude-2',), ('sess-codex-1',)])
        self.assertEqual((self.old_data / 'relay' / 'devices.json').read_bytes(), self.relay_devices)

    def test_cli_migrate_dry_run_and_rollback_roundtrip(self):
        # Run scripts/rename_switch.py end-to-end as a CLI subprocess in temp directories.
        dry = subprocess.run(
            [
                sys.executable,
                str(ROOT / 'scripts' / 'rename_switch.py'),
                'migrate-data',
                '--old-data-dir',
                str(self.old_data),
                '--new-data-dir',
                str(self.new_data),
                '--dry-run',
            ],
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(dry.returncode, 0, dry.stderr)
        dry_obj = json.loads(dry.stdout)
        self.assertTrue(dry_obj['ok'])
        self.assertTrue(dry_obj['dry_run'])
        self.assertIn('board-state.sqlite3', dry_obj['files'])
        self.assertFalse(self.new_data.exists())

        mig = subprocess.run(
            [
                sys.executable,
                str(ROOT / 'scripts' / 'rename_switch.py'),
                'migrate-data',
                '--old-data-dir',
                str(self.old_data),
                '--new-data-dir',
                str(self.new_data),
                '--home',
                str(self.home),
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(mig.returncode, 0, mig.stderr)
        mig_obj = json.loads(mig.stdout)
        self.assertTrue(mig_obj['ok'])

        rb = subprocess.run(
            [
                sys.executable,
                str(ROOT / 'scripts' / 'rename_switch.py'),
                'rollback-data',
                '--new-data-dir',
                str(self.new_data),
                '--home',
                str(self.home),
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(rb.returncode, 0, rb.stderr)
        rb_obj = json.loads(rb.stdout)
        self.assertTrue(rb_obj['ok'])
        self.assertTrue(rb_obj['marker_removed'])


if __name__ == '__main__':
    unittest.main()
