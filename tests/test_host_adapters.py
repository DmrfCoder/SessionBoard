"""Tests for unified host adapters: path probing, version range checks, hook status,
seven-endpoint capabilities, `/api/hosts` endpoint, and strict layer-4 import isolation."""
import ast
import http.client
import json
import os
from pathlib import Path
import plistlib
import stat
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / 'scripts'))

import antigravity_statusline
import claude_statusline
import session_hosts
from tatai import identity, paths
from tatai.core import board as core_board
from tatai.core.approvals import model as approval_model
from tatai.core.approvals import policy as approval_policy
from tatai.hosts import adapter as host_adapter
from tatai.hosts import registry as host_registry
from tatai.hosts.antigravity.adapter import AntigravityAdapter
from tatai.hosts.antigravity import state as antigravity_state
from tatai.hosts.claude.adapter import ClaudeAdapter
from tatai.hosts.codex.adapter import CodexAdapter
from tatai.hosts.trae.adapter import TraeAdapter
from tatai.web import handler as web_handler


def _make_exec(path, body='#!/bin/sh\necho 0.0.0\n'):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding='utf-8')
    path.chmod(0o755)
    return path


def _make_app_bundle(apps_dir, app_name, version, *, bundle_id='com.example.app', binary_plist=False):
    plist_path = Path(apps_dir) / app_name / 'Contents' / 'Info.plist'
    plist_path.parent.mkdir(parents=True, exist_ok=True)
    data = {
        'CFBundleShortVersionString': version,
        'CFBundleIdentifier': bundle_id,
        'CFBundleDisplayName': app_name.removesuffix('.app'),
    }
    fmt = plistlib.FMT_BINARY if binary_plist else plistlib.FMT_XML
    with plist_path.open('wb') as out:
        plistlib.dump(data, out, fmt=fmt)
    return Path(apps_dir) / app_name


class SemVerAndRangeTests(unittest.TestCase):
    def test_parse_version_handles_cli_and_app_formats(self):
        self.assertEqual(host_adapter.parse_version('2.1.330 (Claude Code)').text, '2.1.330')
        self.assertEqual(host_adapter.parse_version('codex-cli 0.167.0-alpha.3.2').text, '0.167.0-alpha.3.2')
        self.assertEqual(host_adapter.parse_version('agy 1.5.14\n').text, '1.5.14')
        self.assertEqual(host_adapter.parse_version('26.1103.60933').text, '26.1103.60933')
        self.assertEqual(host_adapter.parse_version('6.28899.2').text, '6.28899.2')
        self.assertEqual(host_adapter.parse_version('v22.14.0').text, '22.14.0')
        self.assertEqual(host_adapter.parse_version('3.0').text, '3.0.0')
        self.assertIsNone(host_adapter.parse_version('no version here'))
        self.assertIsNone(host_adapter.parse_version(''))
        self.assertIsNone(host_adapter.parse_version(None))

    def test_semver_ordering_and_range_boundaries(self):
        # Prerelease < release; numeric prerelease < string prerelease
        self.assertLess(host_adapter.parse_version('0.167.0-alpha.3.2'), host_adapter.parse_version('0.167.0'))
        self.assertGreater(host_adapter.parse_version('0.167.0-alpha.3.2'), host_adapter.parse_version('0.160.0'))
        self.assertLess(host_adapter.parse_version('0.160.0-alpha.1'), host_adapter.parse_version('0.160.0'))

        codex_range = host_adapter.VersionRange(min_version='0.160.0', max_exclusive='1.0.0', verified_version='0.167.0-alpha.3.2')
        self.assertTrue(codex_range.contains('0.160.0'))
        self.assertTrue(codex_range.contains('0.167.0-alpha.3.2'))
        self.assertFalse(codex_range.contains('0.159.9'))
        self.assertFalse(codex_range.contains('1.0.0-alpha.1'))
        self.assertFalse(codex_range.contains('1.0.0'))

        claude_range = host_adapter.VersionRange(min_version='2.1.325', max_exclusive='3.0.0', verified_version='2.1.330')
        ev_ok = host_adapter.evaluate_version(True, '2.1.330 (Claude Code)', claude_range)
        self.assertEqual(ev_ok['supported_status'], host_adapter.STATUS_SUPPORTED)
        self.assertIsNone(ev_ok['status_message'])

        ev_old = host_adapter.evaluate_version(True, '2.1.320', claude_range)
        self.assertEqual(ev_old['supported_status'], host_adapter.STATUS_UNVERIFIED)
        self.assertIn('当前版本 2.1.320 未经验证，可能不稳定', ev_old['status_message'])

        ev_new = host_adapter.evaluate_version(True, '3.0.0', claude_range)
        self.assertEqual(ev_new['supported_status'], host_adapter.STATUS_UNVERIFIED)
        self.assertIn('当前版本 3.0.0 未经验证，可能不稳定', ev_new['status_message'])

        ev_absent = host_adapter.evaluate_version(False, None, claude_range)
        self.assertEqual(ev_absent['supported_status'], host_adapter.STATUS_NOT_INSTALLED)
        self.assertIsNone(ev_absent['status_message'])

        ev_unknown = host_adapter.evaluate_version(True, 'weird output', claude_range)
        self.assertEqual(ev_unknown['supported_status'], host_adapter.STATUS_UNVERIFIED)
        self.assertIn('未经验证', ev_unknown['status_message'])


class PathProbingAndDetectionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.home = self.root / 'home'
        self.home.mkdir()
        self.apps = self.root / 'Applications'
        self.apps.mkdir()
        self.hb_bin = self.root / 'opt-homebrew-bin'
        self.local_usr = self.root / 'usr-local-bin'
        self.path_bin = self.root / 'path-bin'

    def test_probe_cli_priority_and_nvm_semver_order(self):
        # Populate every tier; verify strict precedence from highest to lowest
        bundle_bin = _make_exec(self.apps / 'Antigravity.app' / 'Contents' / 'Resources' / 'app' / 'bin' / 'agy')
        nvm_old = _make_exec(self.home / '.nvm' / 'versions' / 'node' / 'v20.19.0' / 'bin' / 'agy')
        nvm_mid = _make_exec(self.home / '.nvm' / 'versions' / 'node' / 'v22.5.1' / 'bin' / 'agy')
        nvm_new = _make_exec(self.home / '.nvm' / 'versions' / 'node' / 'v22.14.0' / 'bin' / 'agy')
        asdf_bin = _make_exec(self.home / '.asdf' / 'shims' / 'agy')
        volta_bin = _make_exec(self.home / '.volta' / 'bin' / 'agy')
        user_local = _make_exec(self.home / '.local' / 'bin' / 'agy')
        sys_usr = _make_exec(self.local_usr / 'agy')
        sys_hb = _make_exec(self.hb_bin / 'agy')
        in_path = _make_exec(self.path_bin / 'agy')

        common = dict(
            home=self.home,
            system_bin_dirs=(self.hb_bin, self.local_usr),
            applications_dirs=(self.apps,),
            app_bundle_relpaths=('Antigravity.app/Contents/Resources/app/bin/agy',),
        )

        # 1. PATH wins over everything else
        found, src = host_adapter.probe_cli_binary('agy', path=str(self.path_bin), **common)
        self.assertEqual((found, src), (str(in_path), 'path'))

        # 2. Without PATH match -> system_bin_dirs in order (hb before usr/local)
        found, src = host_adapter.probe_cli_binary('agy', path='', **common)
        self.assertEqual(found, str(sys_hb))
        sys_hb.unlink()
        found, src = host_adapter.probe_cli_binary('agy', path='', **common)
        self.assertEqual(found, str(sys_usr))
        sys_usr.unlink()

        # 3. ~/.local/bin -> ~/.volta/bin -> ~/.asdf/shims -> newest ~/.nvm/versions/node/*/bin -> .app bundle
        found, src = host_adapter.probe_cli_binary('agy', path='', **common)
        self.assertEqual((found, src), (str(user_local), 'local_bin'))
        user_local.unlink()

        found, src = host_adapter.probe_cli_binary('agy', path='', **common)
        self.assertEqual((found, src), (str(volta_bin), 'volta'))
        volta_bin.unlink()

        found, src = host_adapter.probe_cli_binary('agy', path='', **common)
        self.assertEqual((found, src), (str(asdf_bin), 'asdf'))
        asdf_bin.unlink()

        # nvm MUST choose v22.14.0 over v22.5.1 (SemVer, not string sort!)
        found, src = host_adapter.probe_cli_binary('agy', path='', **common)
        self.assertEqual((found, src), (str(nvm_new), 'nvm'))
        nvm_new.unlink()
        found, src = host_adapter.probe_cli_binary('agy', path='', **common)
        self.assertEqual((found, src), (str(nvm_mid), 'nvm'))
        nvm_mid.unlink()
        nvm_old.unlink()

        # Finally app bundle fallback
        found, src = host_adapter.probe_cli_binary('agy', path='', **common)
        self.assertEqual((found, src), (str(bundle_bin), 'app_bundle'))

    def test_non_executable_files_are_skipped(self):
        non_exec = self.home / '.local' / 'bin' / 'claude'
        non_exec.parent.mkdir(parents=True)
        non_exec.write_text('#!/bin/sh\n', encoding='utf-8')
        non_exec.chmod(stat.S_IRUSR | stat.S_IWUSR)
        found, src = host_adapter.probe_cli_binary(
            'claude', path='', home=self.home, system_bin_dirs=(), applications_dirs=(self.apps,),
        )
        self.assertEqual((found, src), (None, None))

    def test_adapters_detect_versions_app_plists_caching_and_unverified_warnings(self):
        # Set up fake apps (both XML and binary plists) and fake CLIs in tmpdir
        _make_app_bundle(self.apps, 'ChatGPT.app', '26.1103.60933', bundle_id='com.openai.chat')
        _make_app_bundle(self.apps, 'Claude.app', '6.28899.2', bundle_id='com.anthropic.claudefordesktop', binary_plist=True)
        _make_app_bundle(self.apps, 'Antigravity.app', '2.34.0', bundle_id='com.google.antigravity')
        _make_exec(self.apps / 'ChatGPT.app' / 'Contents' / 'Resources' / 'codex-cli' / 'bin' / 'codex')
        _make_exec(self.home / 'Library' / 'Application Support' / 'Claude' / 'claude-code' / '2.1.328' / 'claude')
        _make_exec(self.home / '.local' / 'bin' / 'agy')

        calls = []

        def fake_runner(argv, timeout=5.0):
            calls.append(list(argv))
            exe = os.path.basename(argv[0])
            outputs = {
                'codex': (0, 'codex-cli 0.167.0-alpha.3.2\n', ''),
                'claude': (0, '2.1.328 (Claude Code)\n', ''),
                'agy': (0, 'agy 2.1.0\n', ''),  # outside verified < 2.0.0 -> unverified!
            }
            return outputs.get(exe, (1, '', 'not found'))

        reg = host_registry.HostRegistry(
            runner=fake_runner,
            home=self.home,
            path='',
            applications_dirs=(self.apps,),
            system_bin_dirs=(),
        )
        all_det = reg.detect_all()

        # Codex: both CLI (app bundle fallback) and App supported
        self.assertEqual(all_det['codex']['supported_status'], host_adapter.STATUS_SUPPORTED)
        self.assertEqual(all_det['codex']['cli']['source'], 'app_bundle')
        self.assertEqual(all_det['codex']['cli']['version'], '0.167.0-alpha.3.2')
        self.assertEqual(all_det['codex']['app']['version'], '26.1103.60933')

        # Claude: desktop bundled CLI fallback (2.1.328) + binary plist App (6.28899.2)
        self.assertEqual(all_det['claude']['supported_status'], host_adapter.STATUS_SUPPORTED)
        self.assertEqual(all_det['claude']['cli']['version'], '2.1.328')
        self.assertEqual(all_det['claude']['app']['version'], '6.28899.2')

        # Antigravity: App supported (2.34.0), CLI out-of-range (2.1.0) -> host unverified with Chinese warning!
        self.assertEqual(all_det['antigravity']['app']['supported_status'], host_adapter.STATUS_SUPPORTED)
        self.assertEqual(all_det['antigravity']['cli']['supported_status'], host_adapter.STATUS_UNVERIFIED)
        self.assertIn('当前版本 2.1.0 未经验证，可能不稳定', all_det['antigravity']['cli']['status_message'])
        self.assertEqual(all_det['antigravity']['supported_status'], host_adapter.STATUS_UNVERIFIED)

        # TRAE: absent -> not_installed
        self.assertEqual(all_det['trae']['supported_status'], host_adapter.STATUS_NOT_INSTALLED)
        self.assertFalse(all_det['trae']['installed'])

        # Cache prevents redundant runner calls until refresh=True
        first_call_count = len(calls)
        self.assertEqual(first_call_count, 3)
        reg.detect_all()
        self.assertEqual(len(calls), first_call_count)
        reg.detect_all(refresh=True)
        self.assertEqual(len(calls), first_call_count * 2)

        # Graceful degradation when runner fails
        def boom_runner(argv, timeout=5.0):
            raise OSError('spawn blocked')

        degraded = reg.get('claude').detect(runner=boom_runner)
        self.assertTrue(degraded['cli']['installed'])
        self.assertEqual(degraded['cli']['supported_status'], host_adapter.STATUS_UNVERIFIED)
        self.assertIn('OSError', degraded['cli']['error'])

        # Installed TRAE reports unverified (no real-machine baseline yet per host-matrix.md §6)
        _make_app_bundle(self.apps, 'Trae CN.app', '1.99.0', bundle_id='com.trae.cn')
        trae_det = reg.get('trae').detect(refresh=True)
        self.assertTrue(trae_det['installed'])
        self.assertEqual(trae_det['supported_status'], host_adapter.STATUS_UNVERIFIED)
        self.assertIn('当前版本 1.99.0 未经验证，可能不稳定', trae_det['status_message'])

    def test_resolve_cli_env_override_and_registry_endpoint_lookup_and_resume_commands(self):
        env_root = self.root / 'codex-env-res'
        env_codex = _make_exec(env_root / 'codex-cli' / 'bin' / 'codex')
        with patch.dict(os.environ, {'CODEX_ELECTRON_RESOURCES_PATH': str(env_root)}):
            codex = CodexAdapter(home=self.home, path='', applications_dirs=(self.apps,), system_bin_dirs=())
            self.assertEqual(codex.resolve_cli(), str(env_codex))

        reg = host_registry.HostRegistry(home=self.home, path='', applications_dirs=(self.apps,), system_bin_dirs=())
        for ep in approval_model.ENDPOINTS:
            self.assertIn(ep, reg.for_endpoint(ep).endpoints)
        with self.assertRaises(KeyError):
            reg.for_endpoint('unknown_ep')

        from tatai.core import dispatch as core_dispatch
        self.assertEqual(
            core_dispatch.terminal_resume_command({'provider': 'codex', 'session_id': 's1', 'cwd': '/tmp/a'}),
            'cd /tmp/a && codex resume s1',
        )
        self.assertEqual(
            core_dispatch.terminal_resume_command({'provider': 'claude', 'session_id': 's2', 'native_session_id': 'n2'}),
            'claude --resume n2',
        )
        self.assertEqual(
            core_dispatch.terminal_resume_command({'provider': 'antigravity', 'session_id': 's3', 'native_session_id': 'n3'}),
            'agy --conversation n3',
        )
        self.assertIsNone(core_dispatch.terminal_resume_command({'provider': 'trae', 'session_id': 's4'}))


class HookStatusCapabilitiesAndHttpTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.data = self.root / 'data'
        self.data.mkdir()
        self.home = self.root / 'home'
        self.home.mkdir()
        self.apps = self.root / 'Applications'
        self.apps.mkdir()

        patches = [
            patch.object(paths, 'DATA_DIR', self.data),
            patch.object(paths, 'READ_MARKERS_FILE', self.data / 'read-markers.json'),
            patch.object(paths, 'ARCHIVED_FILE', self.data / 'archived.json'),
            patch.object(paths, 'FOLLOWUP_REQUESTS_FILE', self.data / 'followup-requests.json'),
            patch.object(paths, 'CREATED_THREADS_FILE', self.data / 'created-threads.json'),
            patch.object(claude_statusline, 'trigger_background_sample', return_value=False),
            patch.object(antigravity_statusline, 'trigger_background_sample', return_value=False),
            patch.object(session_hosts, 'DATA_DIR', self.data),
            patch.object(session_hosts, 'DB', self.data / 'session-hosts.sqlite3'),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def test_capabilities_match_d7_permission_tiers_and_dynamic_cache_fallback(self):
        reg = host_registry.HostRegistry(home=self.home, path='', applications_dirs=(self.apps,), system_bin_dirs=())
        caps = reg.all_capabilities(data_dir=self.data)
        self.assertEqual(tuple(caps.keys()), approval_model.ENDPOINTS)

        for ep in ('claude_app', 'claude_cli', 'codex_app', 'codex_cli', 'antigravity_cli'):
            self.assertEqual(caps[ep]['permission_tiers'], ['ask', 'auto_edit', 'turbo'], ep)
            self.assertEqual(caps[ep]['default_permission_tier'], approval_policy.ASK, ep)
            self.assertTrue(caps[ep]['supports_approval'], ep)
        for ep in ('antigravity_app', 'trae'):
            self.assertEqual(caps[ep]['permission_tiers'], ['host'], ep)
            self.assertEqual(caps[ep]['default_permission_tier'], approval_policy.HOST, ep)
            self.assertFalse(caps[ep]['supports_approval'], ep)
            self.assertTrue(caps[ep]['supports_direct_app'], ep)

        # Feature matrix specifics
        self.assertFalse(caps['claude_app']['supports_new_session'])
        self.assertTrue(caps['claude_cli']['supports_new_session'])
        self.assertFalse(caps['antigravity_app']['supports_model_switch'])
        self.assertTrue(caps['antigravity_cli']['supports_model_switch'])
        self.assertFalse(caps['trae']['supports_new_session'])
        self.assertFalse(caps['trae']['supports_stop'])
        self.assertFalse(caps['trae']['supports_question_card'])

        # Builtin fallback vs dynamic cache priority
        self.assertEqual(caps['codex_cli']['models_source'], 'builtin')
        self.assertEqual(caps['antigravity_cli']['models_source'], 'builtin')
        (self.data / 'antigravity-models-cache.json').write_text(
            json.dumps({'models': [{'id': 'gemini-5-pro', 'name': 'Gemini 5 Pro', 'efforts': ['high', 'max']}]}),
            encoding='utf-8',
        )
        fake_board = type('B', (), {'models': [{'id': 'gpt-6-live', 'name': 'GPT-6 Live', 'efforts': ['low', 'high']}]})()
        caps_dyn = reg.all_capabilities(board=fake_board, data_dir=self.data)
        self.assertEqual(caps_dyn['codex_cli']['models_source'], 'dynamic')
        self.assertEqual(caps_dyn['codex_cli']['models'][0]['id'], 'gpt-6-live')
        self.assertEqual(caps_dyn['antigravity_cli']['models_source'], 'dynamic')
        self.assertEqual(caps_dyn['antigravity_cli']['models'][0]['id'], 'gemini-5-pro')

    def test_hook_status_reads_plugins_reports_and_sidecar_state(self):
        # Codex plugin manifest + install report
        codex_plugin = self.home / '.codex' / 'plugins' / 'cache' / identity.CODEX_MARKETPLACE / identity.CODEX_PLUGIN / '1.0.0' / '.codex-plugin'
        codex_plugin.mkdir(parents=True)
        (codex_plugin / 'plugin.json').write_text(json.dumps({'name': identity.CODEX_PLUGIN, 'version': '1.0.0'}), encoding='utf-8')
        codex_rep = self.data / 'install-reports' / '1700000001'
        codex_rep.mkdir(parents=True)
        (codex_rep / 'report.json').write_text(json.dumps({'ok': True, 'version': '1.0.0'}), encoding='utf-8')

        # Claude registration + marketplace
        (self.data / 'claude-integration.json').write_text(
            json.dumps({'enabled': True, 'plugin_id': 'session-board-claude@session-board-local', 'version': '1.3.0'}),
            encoding='utf-8',
        )
        (self.data / 'claude-marketplace').mkdir()

        # Antigravity registration + sidecar configured
        (self.data / 'antigravity-integration.json').write_text(
            json.dumps({'enabled': True, 'plugin_id': identity.ANTIGRAVITY_PLUGIN, 'version': '1.1.0'}),
            encoding='utf-8',
        )
        agy_cfg = self.home / '.gemini' / 'config'
        agy_cfg.mkdir(parents=True)
        (agy_cfg / 'config.json').write_text(
            json.dumps({'sidecars': {identity.ANTIGRAVITY_SIDECAR_ID: {'enabled': True}}}),
            encoding='utf-8',
        )

        # TRAE workspace registration
        (self.data / 'trae-installations.json').write_text(json.dumps({'workspaces': [{'workspace': '/tmp/w'}]}), encoding='utf-8')

        reg = host_registry.HostRegistry(home=self.home, path='', applications_dirs=(self.apps,), system_bin_dirs=())
        statuses = reg.hook_statuses(data_dir=self.data, home=self.home)
        self.assertTrue(statuses['codex']['configured'])
        self.assertEqual(statuses['codex']['plugin_version'], '1.0.0')
        self.assertTrue(statuses['codex']['last_install']['ok'])
        self.assertTrue(statuses['claude']['configured'])
        self.assertEqual(statuses['claude']['plugin_version'], '1.3.0')
        self.assertTrue(statuses['antigravity']['configured'])
        self.assertTrue(statuses['antigravity']['sidecar_configured'])
        self.assertEqual(statuses['antigravity']['transport_mode'], 'app')
        self.assertTrue(statuses['trae']['configured'])
        self.assertEqual(statuses['trae']['workspaces'], 1)

    def test_get_api_hosts_endpoint_returns_four_hosts_and_seven_endpoints(self):
        _make_exec(self.home / '.local' / 'bin' / 'claude')
        _make_app_bundle(self.apps, 'Antigravity.app', '2.34.0')
        probe_calls = []

        def fake_runner(argv, timeout=5.0):
            probe_calls.append(list(argv))
            return (0, '2.1.330 (Claude Code)', '')

        board = core_board.Board(('127.0.0.1', 0), web_handler.Handler)
        board.host_registry = host_registry.HostRegistry(
            runner=fake_runner, home=self.home, path='', applications_dirs=(self.apps,), system_bin_dirs=(),
        )
        port = board.server_address[1]
        p_port = patch.object(paths, 'PORT', port)
        p_port.start()
        self.addCleanup(p_port.stop)
        thread = threading.Thread(target=board.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True)
        thread.start()
        self.addCleanup(board.server_close)
        self.addCleanup(board.shutdown)

        def get(url):
            conn = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
            try:
                conn.request('GET', url, headers={'Host': f'127.0.0.1:{port}', 'User-Agent': 'TestBrowser'})
                resp = conn.getresponse()
                return resp.status, json.loads(resp.read())
            finally:
                conn.close()

        # probe=0 does not invoke runner
        st0, body0 = get('/api/hosts?probe=0')
        self.assertEqual(st0, 200)
        self.assertEqual(probe_calls, [])
        self.assertEqual(set(body0['hosts'].keys()), {'codex', 'claude', 'antigravity', 'trae'})
        self.assertEqual(tuple(body0['endpoints'].keys()), approval_model.ENDPOINTS)

        # Default GET /api/hosts runs probe once and caches
        st1, body1 = get('/api/hosts')
        self.assertEqual(st1, 200)
        self.assertEqual(len(probe_calls), 1)
        self.assertEqual(body1['hosts']['claude']['detection']['cli']['version'], '2.1.330')
        self.assertEqual(body1['hosts']['claude']['detection']['cli']['supported_status'], host_adapter.STATUS_SUPPORTED)
        self.assertEqual(body1['endpoints']['antigravity_app']['detection']['version'], '2.34.0')
        self.assertEqual(body1['endpoints']['antigravity_app']['capabilities']['permission_tiers'], ['host'])
        self.assertEqual(body1['endpoints']['antigravity_cli']['capabilities']['permission_tiers'], ['ask', 'auto_edit', 'turbo'])

        # Cached second call
        st2, _ = get('/api/hosts')
        self.assertEqual(st2, 200)
        self.assertEqual(len(probe_calls), 1)

        # refresh=1 re-probes
        st3, _ = get('/api/hosts?refresh=1')
        self.assertEqual(st3, 200)
        self.assertEqual(len(probe_calls), 2)

    def test_get_api_hosts_default_degrades_gracefully_under_test_guard(self):
        # Verify policy helper under simulated production vs guarded/disabled envs
        with patch.dict(os.environ, {}, clear=True):
            self.assertTrue(host_registry.default_probe_enabled(host_registry.DEFAULT_REGISTRY))
        with patch.dict(os.environ, {'TATAI_HOST_PROBE': '0'}, clear=True):
            self.assertFalse(host_registry.default_probe_enabled(host_registry.DEFAULT_REGISTRY))
        with patch.dict(os.environ, {'TATAI_TEST_GUARD_LOG': '/tmp/guard.log'}, clear=True):
            self.assertFalse(host_registry.default_probe_enabled(host_registry.DEFAULT_REGISTRY))
        custom = host_registry.HostRegistry(home=self.home, path='', applications_dirs=(self.apps,), system_bin_dirs=())
        self.assertTrue(host_registry.default_probe_enabled(custom))

        # Unpatched Board server calling default GET /api/hosts inside isolated harness
        # degrades cleanly without spawning any real CLI binaries (guard log stays empty).
        board = core_board.Board(('127.0.0.1', 0), web_handler.Handler)
        port = board.server_address[1]
        p_port = patch.object(paths, 'PORT', port)
        p_port.start()
        self.addCleanup(p_port.stop)
        thread = threading.Thread(target=board.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True)
        thread.start()
        self.addCleanup(board.server_close)
        self.addCleanup(board.shutdown)

        conn = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
        try:
            conn.request('GET', '/api/hosts', headers={'Host': f'127.0.0.1:{port}', 'User-Agent': 'TestBrowser'})
            resp = conn.getresponse()
            body = json.loads(resp.read())
        finally:
            conn.close()
        self.assertEqual(resp.status, 200)
        self.assertEqual(set(body['hosts'].keys()), {'codex', 'claude', 'antigravity', 'trae'})
        self.assertEqual(tuple(body['endpoints'].keys()), approval_model.ENDPOINTS)
        self.assertFalse(body['hosts']['codex']['detection'].get('probed', True))


class HostLayeringImportTests(unittest.TestCase):
    """Enforce backend-split-plan.md §3.1 and tatai/hosts/__init__.py layering rules."""

    FORBIDDEN_PREFIXES = (
        'tatai.core.transcripts',
        'tatai.core.events',
        'tatai.core.outbox',
        'tatai.core.dispatch',
        'tatai.core.board',
        'tatai.core.watchers',
        'tatai.web',
        'server',
    )
    HOST_SUBPACKAGES = ('codex', 'claude', 'antigravity', 'trae')

    def _imported_modules(self, path):
        tree = ast.parse(Path(path).read_text(encoding='utf-8'), filename=str(path))
        modules = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                modules.extend(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                modules.append(node.module)
        return modules

    def test_tatai_hosts_never_imports_forbidden_core_web_or_cross_host_modules(self):
        hosts_root = REPO_ROOT / 'tatai' / 'hosts'
        py_files = sorted(hosts_root.rglob('*.py'))
        self.assertTrue(py_files)
        for path in py_files:
            rel = path.relative_to(hosts_root)
            imports = self._imported_modules(path)
            for mod in imports:
                for forbidden in self.FORBIDDEN_PREFIXES:
                    self.assertFalse(
                        mod == forbidden or mod.startswith(forbidden + '.'),
                        f'{rel} violates §3.1 layering by importing {mod}',
                    )
            if len(rel.parts) >= 2 and rel.parts[0] in self.HOST_SUBPACKAGES:
                own_host = rel.parts[0]
                for mod in imports:
                    self.assertNotEqual(mod, 'tatai.hosts.registry', f'{rel} must not import registry')
                    for other in self.HOST_SUBPACKAGES:
                        if other != own_host:
                            self.assertFalse(
                                mod == f'tatai.hosts.{other}' or mod.startswith(f'tatai.hosts.{other}.'),
                                f'{rel} violates §3.1 cross-host rule by importing {mod}',
                            )


if __name__ == '__main__':
    unittest.main()
