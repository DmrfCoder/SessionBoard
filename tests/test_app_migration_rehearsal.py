"""M4-5c full rehearsal: legacy script install -> macOS app migration -> live server check -> full rollback.

Runs completely inside `$TMPDIR` with an isolated HOME, injected launchctl runner,
ephemeral port, and real `scripts/server.py` smoke verification.
"""
import http.client
import json
import os
from pathlib import Path
import plistlib
import shlex
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / 'scripts') not in sys.path:
    sys.path.insert(1, str(ROOT / 'scripts'))

import project_install as install  # noqa: E402
import service_control as control  # noqa: E402
import service_runtime  # noqa: E402
from tatai import identity, storage  # noqa: E402
from tatai.install import app_installer, migration  # noqa: E402


def _free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


def _http_get_json(port, path, headers=None, timeout=3.0):
    conn = http.client.HTTPConnection('127.0.0.1', port, timeout=timeout)
    try:
        req_headers = {'Host': f'127.0.0.1:{port}'}
        if headers:
            req_headers.update(headers)
        conn.request('GET', path, headers=req_headers)
        resp = conn.getresponse()
        raw = resp.read()
        return resp.status, (json.loads(raw.decode('utf-8')) if raw else None)
    finally:
        conn.close()


class AppMigrationRehearsalTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.home = self.root / 'home'
        self.launch_agents = self.home / 'Library' / 'LaunchAgents'
        self.data = self.home / identity.DATA_DIR_PARENT / identity.DATA_DIR_NAME
        self.workspace = self.home / 'my-project'
        for directory in (self.home, self.launch_agents, self.data, self.workspace):
            directory.mkdir(parents=True, exist_ok=True)

        # 1. Stage a realistic legacy release under runtime/releases/<legacy_hash>
        legacy_files = install.backend_manifest(ROOT)
        self.legacy_hash = install.manifest_hash(legacy_files)
        self.legacy_release = self.data / 'runtime' / 'releases' / ('legacy-' + self.legacy_hash[:16])
        install.stage_tree(ROOT, self.legacy_release, legacy_files)
        self.legacy_version = service_runtime.build_version(self.legacy_release)

        # 2. Write schema-1 legacy runtime-location.json (no `python`, no `runtime/interpreter`, no `service-owner.json`)
        self.legacy_locator = {
            'schema': 1,
            'root': str(self.legacy_release),
            'version': self.legacy_version,
            'content_hash': self.legacy_hash,
        }
        install.atomic_json(self.data / 'runtime-location.json', self.legacy_locator)
        self.legacy_locator_bytes = (self.data / 'runtime-location.json').read_bytes()

        # 3. Write legacy board LaunchAgent plist (0600)
        self.board_plist = self.launch_agents / (identity.LAUNCHD_LABEL + '.plist')
        board_plist_obj = {
            'Label': identity.LAUNCHD_LABEL,
            'ProgramArguments': [sys.executable, str(self.legacy_release / 'scripts' / 'server.py')],
            'WorkingDirectory': str(self.legacy_release),
            'RunAtLoad': True,
            'KeepAlive': True,
            'EnvironmentVariables': {
                'BOARD_DATA_DIR': str(self.data),
                'PLUGIN_DATA': str(self.data),
                'PYTHONDONTWRITEBYTECODE': '1',
            },
        }
        install.atomic_bytes(self.board_plist, plistlib.dumps(board_plist_obj), 0o600)
        self.board_plist_bytes = self.board_plist.read_bytes()

        # 4. Write personal reverse tunnel plist (must remain 100% untouched through migration & rollback!)
        self.tunnel_plist = self.launch_agents / (identity.TUNNEL_LAUNCHD_LABEL + '.plist')
        tunnel_obj = {
            'Label': identity.TUNNEL_LAUNCHD_LABEL,
            'ProgramArguments': ['/bin/sh', str(self.legacy_release / 'scripts' / 'board_tunnel.sh')],
            'RunAtLoad': True,
            'KeepAlive': True,
            'EnvironmentVariables': {'BOARD_DATA_DIR': str(self.data)},
        }
        install.atomic_bytes(self.tunnel_plist, plistlib.dumps(tunnel_obj), 0o600)
        self.tunnel_plist_bytes = self.tunnel_plist.read_bytes()

        # 5. Populate realistic legacy user session data (SQLite + JSON + token)
        self.sqlite_path = self.data / 'board-state.sqlite3'
        with sqlite3.connect(str(self.sqlite_path)) as conn:
            conn.execute('CREATE TABLE legacy_sessions (id TEXT PRIMARY KEY, title TEXT)')
            conn.execute('INSERT INTO legacy_sessions (id, title) VALUES (?, ?)', ('sess-001', 'Legacy Session'))
            conn.commit()
        self.read_markers_path = self.data / 'read-markers.json'
        self.read_markers_bytes = json.dumps({'sess-001': 1700000123.0}).encode('utf-8')
        install.atomic_bytes(self.read_markers_path, self.read_markers_bytes, 0o600)
        self.archived_path = self.data / 'archived-sessions.json'
        self.archived_bytes = json.dumps({'sess-old': 1700000000.0}).encode('utf-8')
        install.atomic_bytes(self.archived_path, self.archived_bytes, 0o600)
        self.token = 'a' * 64
        install.atomic_bytes(self.data / 'token', (self.token + '\n').encode('utf-8'), 0o600)

        # 6. Register legacy TRAE hook config using direct `python3 -B ...`
        (self.data / 'trae-hook-client.py').write_text('# legacy trae client\n', encoding='utf-8')
        os.chmod(self.data / 'trae-hook-client.py', 0o600)
        self.legacy_trae_cmd = shlex.join(['python3', '-B', str(self.data / 'trae-hook-client.py')])
        self.ws_hooks_path = self.workspace / '.trae' / 'hooks.json'
        self.legacy_ws_hooks = {
            'hooks': {
                'Stop': [{'hooks': [{'type': 'command', 'command': self.legacy_trae_cmd, 'timeout': 60}]}],
            }
        }
        install.atomic_json(self.ws_hooks_path, self.legacy_ws_hooks)
        self.legacy_ws_hooks_bytes = self.ws_hooks_path.read_bytes()
        install.atomic_json(self.data / 'trae-installations.json', {
            'workspaces': [{'workspace': str(self.workspace), 'scope': 'project', 'hooks_path': str(self.ws_hooks_path)}]
        })

        # 7. Assemble a real app bundle from the current repository (offline local python shim -> sys.executable)
        self.bundle_resources = self.root / 'SessionBoard.app' / 'Contents' / 'Resources'
        app_installer.assemble_bundle(
            ROOT,
            self.bundle_resources,
            app_version='1.0.0-rehearsal',
            use_local_python_shim=True,
            shim_python=sys.executable,
        )

    def test_preflight_blocks_when_busy_or_unowned_plist(self):
        calls = []

        def fake_launchctl(args):
            calls.append(args)
            return {'returncode': 0, 'stdout': '', 'stderr': ''}

        # 1) Active turns reported by activity_checker block migration before any mutation
        with self.assertRaises(migration.MigrationError):
            migration.migrate_legacy_to_app(
                self.data,
                self.bundle_resources,
                plist_path=self.board_plist,
                home=self.home,
                launchctl=fake_launchctl,
                activity_checker=lambda _: {'idle': False, 'active_count': 2},
            )
        self.assertEqual(calls, [])
        self.assertTrue(self.board_plist.is_file())
        self.assertIsNone(control.read_service_owner(self.data))

        # 2) In-flight native receipt blocks migration before any mutation
        receipts = self.data / 'native-receipts'
        receipts.mkdir()
        receipt = receipts / 'r1.json'
        receipt.write_text(json.dumps({'state': 'sending'}), encoding='utf-8')
        with self.assertRaises(migration.MigrationError):
            migration.migrate_legacy_to_app(
                self.data,
                self.bundle_resources,
                plist_path=self.board_plist,
                home=self.home,
                launchctl=fake_launchctl,
            )
        receipt.unlink()
        self.assertEqual(calls, [])
        self.assertTrue(self.board_plist.is_file())

        # 3) Foreign/tunnel plist passed as board plist is rejected
        with self.assertRaises(migration.MigrationError):
            migration.migrate_legacy_to_app(
                self.data,
                self.bundle_resources,
                plist_path=self.tunnel_plist,
                home=self.home,
                launchctl=fake_launchctl,
            )
        self.assertEqual(calls, [])
        self.assertEqual(self.tunnel_plist.read_bytes(), self.tunnel_plist_bytes)

    def test_full_migration_live_server_verification_and_full_rollback(self):
        # Also test that a lingering service-disabled.json is backed up and cleaned during migration
        disabled_bytes = json.dumps({'uninstalled_at': 1234.0, 'service': 'session-board'}).encode('utf-8')
        install.atomic_bytes(self.data / 'service-disabled.json', disabled_bytes, 0o600)

        launchctl_log = []
        listener_checks = [1, 0]  # simulate listener draining once after bootout

        def fake_launchctl(args):
            launchctl_log.append(args)
            return {'returncode': 0, 'stdout': 'pid = 99999\n', 'stderr': ''}

        def fake_listener_pids():
            if listener_checks:
                val = listener_checks.pop(0)
                return [99999] if val else []
            return []

        custom_plugin_events = []

        def custom_refresher(data, bundle_res, report_dir):
            custom_plugin_events.append(('refresh', str(bundle_res / 'plugins')))
            return {'ok': True, 'hosts': ['codex', 'claude', 'antigravity']}

        def custom_restorer(data, report_dir, mig_report):
            custom_plugin_events.append(('restore', str(report_dir)))
            return {'ok': True}

        # === PHASE 1: MIGRATE LEGACY -> APP ===
        mig = migration.migrate_legacy_to_app(
            self.data,
            self.bundle_resources,
            plist_path=self.board_plist,
            home=self.home,
            installed_by='1.0.0-rehearsal',
            launchctl=fake_launchctl,
            activity_checker=lambda _: {'idle': True, 'active_count': 0},
            listener_pids_fn=fake_listener_pids,
            plugin_refresher=custom_refresher,
        )
        self.assertTrue(mig['ok'])
        report_dir = Path(mig['report_dir'])
        self.assertTrue(report_dir.name.endswith('-app-migration'))
        self.assertTrue((report_dir / 'LaunchAgent-before.plist').is_file())
        self.assertTrue((report_dir / 'runtime-location-before.json').is_file())
        self.assertTrue((report_dir / 'service-disabled-before.json').is_file())
        self.assertTrue((report_dir / 'tunnel-before.plist').is_file())

        # Verify launchctl bootout ran on board label ONLY and board plist was removed
        expected_job = f'gui/{os.getuid()}/{identity.LAUNCHD_LABEL}'
        self.assertEqual(launchctl_log, [['print', expected_job], ['bootout', expected_job]])
        self.assertFalse(self.board_plist.exists())

        # Personal tunnel plist MUST be completely untouched
        self.assertTrue(self.tunnel_plist.is_file())
        self.assertEqual(self.tunnel_plist.read_bytes(), self.tunnel_plist_bytes)

        # Verify schema-2 locator, interpreter, service-owner.json, and cleaned service-disabled.json
        self.assertFalse((self.data / 'service-disabled.json').exists())
        locator = json.loads((self.data / 'runtime-location.json').read_text(encoding='utf-8'))
        self.assertEqual(locator['schema'], 2)
        self.assertEqual(locator['schema_version'], 2)
        self.assertEqual(locator['installed_by'], '1.0.0-rehearsal')
        interp_text = (self.data / 'runtime' / 'interpreter').read_text(encoding='utf-8').strip()
        self.assertEqual(interp_text, locator['python'])
        owner = control.read_service_owner(self.data)
        self.assertEqual(owner['owner'], 'app')
        self.assertFalse(owner['paused'])

        # Legacy release MUST still exist for zero-checkout rollback
        self.assertTrue(self.legacy_release.is_dir())

        # Verify TRAE hook config was upgraded to run-python.sh
        migrated_hooks = json.loads(self.ws_hooks_path.read_text(encoding='utf-8'))
        stop_cmd = migrated_hooks['hooks']['Stop'][0]['hooks'][0]['command']
        self.assertTrue(stop_cmd.startswith('/bin/sh '), stop_cmd)
        self.assertIn('trae/run-python.sh', stop_cmd)
        self.assertTrue((self.data / 'trae' / 'run-python.sh').is_file())
        self.assertEqual(custom_plugin_events, [('refresh', str(self.bundle_resources / 'plugins'))])

        # Verify legacy user data (SQLite + JSON) is 100% intact
        with sqlite3.connect(str(self.sqlite_path)) as conn:
            rows = conn.execute('SELECT id, title FROM legacy_sessions').fetchall()
        self.assertEqual(rows, [('sess-001', 'Legacy Session')])
        self.assertEqual(self.read_markers_path.read_bytes(), self.read_markers_bytes)
        self.assertEqual(self.archived_path.read_bytes(), self.archived_bytes)

        # === PHASE 2: LIVE SERVER SMOKE CHECK FROM MIGRATED RUNTIME ===
        port = _free_port()
        server_env = {
            **os.environ,
            'HOME': str(self.home),
            'BOARD_DATA_DIR': str(self.data),
            'PLUGIN_DATA': str(self.data),
            'BOARD_PORT': str(port),
            'PYTHONDONTWRITEBYTECODE': '1',
            'PYTHONUNBUFFERED': '1',
        }
        proc = subprocess.Popen(
            [interp_text, str(Path(locator['root']) / 'scripts' / 'server.py')],
            cwd=locator['root'],
            env=server_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            health_body = None
            deadline = time.monotonic() + 15.0
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    out, err = proc.communicate(timeout=2)
                    self.fail(f'Migrated server exited early ({proc.returncode}): {err.decode("utf-8", "replace")}')
                try:
                    status, body = _http_get_json(port, '/health?scope=runtime')
                    if status == 200 and isinstance(body, dict):
                        health_body = body
                        break
                except OSError:
                    time.sleep(0.1)
            self.assertIsNotNone(health_body, 'Migrated server did not become healthy within 15s')
            self.assertEqual(health_body['service'], identity.SERVICE)
            self.assertEqual(Path(health_body['runtime']['root']).resolve(), Path(locator['root']).resolve())
            self.assertEqual(Path(health_body['runtime']['data_dir']).resolve(), self.data.resolve())
            self.assertEqual(health_body['pid'], proc.pid)

            live_token = (self.data / 'token').read_text(encoding='utf-8').strip()
            self.assertTrue(live_token)

            st_sum, summary = _http_get_json(port, '/api/summary', headers={'X-Board-Token': live_token})
            self.assertEqual(st_sum, 200)
            self.assertIn('running_count', summary)
            self.assertIn('needs_action_count', summary)
            self.assertIn('unread_count', summary)
            self.assertIn('hosts', summary)
            self.assertIn('remote', summary)

            st_act, activity = _http_get_json(port, '/internal/service/activity', headers={'X-Board-Token': live_token})
            self.assertEqual(st_act, 200)
            self.assertTrue(activity['idle'])
            self.assertEqual(activity['active_count'], 0)

            # Verify bootstrap-ticket endpoint works with the migrated service token too
            conn = http.client.HTTPConnection('127.0.0.1', port, timeout=3.0)
            try:
                body = json.dumps({'next': '/'}).encode('utf-8')
                conn.request(
                    'POST',
                    '/internal/auth/bootstrap-ticket',
                    body=body,
                    headers={
                        'Host': f'127.0.0.1:{port}',
                        'X-Board-Token': live_token,
                        'Content-Type': 'application/json',
                        'Content-Length': str(len(body)),
                    },
                )
                resp = conn.getresponse()
                ticket_data = json.loads(resp.read().decode('utf-8'))
            finally:
                conn.close()
            self.assertEqual(resp.status, 200)
            self.assertTrue(ticket_data.get('ok'))
            self.assertIn(f'http://127.0.0.1:{port}/auth/bootstrap?ticket=', ticket_data.get('url', ''))
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)
            for stream in (proc.stdout, proc.stderr):
                if stream:
                    stream.close()

        # === PHASE 3: ROLLBACK APP -> LEGACY ===
        rb_launchctl_log = []

        def fake_rb_launchctl(args):
            rb_launchctl_log.append(args)
            return {'returncode': 0, 'stdout': '', 'stderr': ''}

        stopped_flag = []
        rb = migration.rollback_app_to_legacy(
            self.data,
            launchctl=fake_rb_launchctl,
            stop_app_service_fn=lambda: stopped_flag.append(True),
            plugin_restorer=custom_restorer,
        )
        self.assertTrue(rb['ok'])
        self.assertTrue(rb['stopped_app_service'])
        self.assertEqual(stopped_flag, [True])
        self.assertTrue(rb['plist_restored'])
        self.assertTrue((report_dir / 'rollback-report.json').is_file())

        # Verify exact restoration of legacy LaunchAgent plist + launchctl bootstrap
        expected_domain = f'gui/{os.getuid()}'
        self.assertEqual(rb_launchctl_log, [['bootstrap', expected_domain, str(self.board_plist)]])
        self.assertTrue(self.board_plist.is_file())
        self.assertEqual(self.board_plist.read_bytes(), self.board_plist_bytes)
        self.assertEqual(stat.S_IMODE(self.board_plist.stat().st_mode), 0o600)

        # Verify schema-1 runtime-location.json restored, service-owner.json & interpreter removed
        self.assertEqual((self.data / 'runtime-location.json').read_bytes(), self.legacy_locator_bytes)
        self.assertFalse((self.data / 'runtime' / 'interpreter').exists())
        self.assertFalse((self.data / control.SERVICE_OWNER_FILE).exists())
        self.assertEqual((self.data / 'service-disabled.json').read_bytes(), disabled_bytes)

        # Verify TRAE hooks & custom plugin restorer rolled back cleanly
        self.assertEqual(self.ws_hooks_path.read_bytes(), self.legacy_ws_hooks_bytes)
        self.assertFalse((self.data / 'trae' / 'run-python.sh').exists())
        self.assertEqual(custom_plugin_events[-1], ('restore', str(report_dir)))

        # Verify personal tunnel plist & user session data remain 100% intact (including SQLite-consolidated markers)
        self.assertEqual(self.tunnel_plist.read_bytes(), self.tunnel_plist_bytes)
        with sqlite3.connect(str(self.sqlite_path)) as conn:
            rows = conn.execute('SELECT id, title FROM legacy_sessions').fetchall()
        self.assertEqual(rows, [('sess-001', 'Legacy Session')])
        self.assertEqual(storage.load_read_markers(self.data).get('sess-001'), 1700000123.0)
        self.assertEqual(storage.load_archived_sessions(self.data).get('sess-old'), 1700000000.0)


if __name__ == '__main__':
    unittest.main()
