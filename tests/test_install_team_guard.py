"""Tests for Workstream 1C: Active multi-agent team run guard across guards, app_installer, and admin."""
from contextlib import closing
import http.client
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / 'scripts') not in sys.path:
    sys.path.insert(1, str(ROOT / 'scripts'))

from tatai import paths  # noqa: E402
from tatai.core import board as core_board  # noqa: E402
from tatai.core import teams  # noqa: E402
from tatai.hosts.adapter import HostAdapter, STATUS_SUPPORTED  # noqa: E402
from tatai.hosts.registry import HostRegistry  # noqa: E402
from tatai.install import app_installer, guards  # noqa: E402
from tatai.web import handler as web_handler  # noqa: E402


def _make_fake_project(root, *, marker='v1'):
    root = Path(root)
    (root / 'scripts').mkdir(parents=True, exist_ok=True)
    (root / 'assets').mkdir(parents=True, exist_ok=True)
    (root / 'tatai' / 'install').mkdir(parents=True, exist_ok=True)
    (root / 'plugins' / 'session-board' / '.codex-plugin').mkdir(parents=True, exist_ok=True)
    (root / 'plugins' / 'session-board' / 'hooks').mkdir(parents=True, exist_ok=True)
    (root / 'plugins' / 'session-board' / 'scripts').mkdir(parents=True, exist_ok=True)
    (root / 'scripts' / 'server.py').write_text(f'# {marker}\nprint("ok:{marker}")\n', encoding='utf-8')
    (root / 'scripts' / 'service_control.py').write_text(f'# control {marker}\n', encoding='utf-8')
    (root / 'scripts' / 'service_runtime.py').write_text(f'# runtime {marker}\n', encoding='utf-8')
    (root / 'assets' / 'dashboard.html').write_text(f'<html>{marker}</html>\n', encoding='utf-8')
    (root / 'tatai' / '__init__.py').write_text(f'# {marker}\n', encoding='utf-8')
    (root / 'README.md').write_text(f'SessionBoard {marker}\n', encoding='utf-8')
    (root / 'plugins' / 'session-board' / '.codex-plugin' / 'plugin.json').write_text(
        json.dumps({'name': 'session-board', 'version': '1.0.0'}), encoding='utf-8'
    )
    (root / 'plugins' / 'session-board' / 'hooks' / 'hooks.json').write_text('{"hooks":{}}\n', encoding='utf-8')
    (root / 'plugins' / 'session-board' / 'scripts' / 'run-python.sh').write_text('#!/bin/sh\nexit 0\n', encoding='utf-8')
    os.chmod(root / 'plugins' / 'session-board' / 'scripts' / 'run-python.sh', 0o755)
    return root


class _DummyHostAdapter(HostAdapter):
    def __init__(self, host_id='codex'):
        super().__init__()
        self.host_id = host_id
        self.display_name = host_id.title()
        self.endpoints = (f'{host_id}_app',)

    def detect(self, *, refresh=False, **kwargs):
        return {
            'host': self.host_id,
            'display_name': self.display_name,
            'installed': True,
            'supported_status': STATUS_SUPPORTED,
            'endpoints': {
                ep: {'endpoint': ep, 'installed': True, 'supported_status': STATUS_SUPPORTED}
                for ep in self.endpoints
            },
        }

    def cached_detection(self):
        return self.detect()

    def hook_status(self, *, data_dir=None, home=None, board=None):
        return {'host': self.host_id, 'configured': True, 'connected': True, 'install_status': 'installed'}

    def capabilities(self, *, board=None, data_dir=None):
        return {}

    def install_hooks(self, *, data_dir=None, **kwargs):
        return {'installed': True}


class GuardsUnitTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix='tatai-guards-')
        self.addCleanup(tmp.cleanup)
        self.data = Path(tmp.name).resolve()

    def test_missing_or_empty_db_returns_empty_without_creating_file(self):
        self.assertEqual(guards.list_active_team_runs(self.data), [])
        self.assertFalse((self.data / 'teams.sqlite3').exists())
        self.assertEqual(guards.list_active_team_runs(None), [])
        self.assertEqual(guards.format_active_team_warning([]), '')

        # Empty sqlite file lacking team_sessions table returns [] cleanly.
        (self.data / 'teams.sqlite3').write_bytes(b'')
        self.assertEqual(guards.list_active_team_runs(self.data), [])

    def open_wal_db(self):
        db = self.data / 'teams.sqlite3'
        writer = sqlite3.connect(db)
        self.addCleanup(writer.close)
        self.assertEqual(writer.execute('PRAGMA journal_mode=WAL').fetchone(), ('wal',))
        writer.execute('CREATE TABLE team_sessions (root_session_id, config_json, state_json, updated_at)')
        writer.execute('INSERT INTO team_sessions VALUES (?, ?, ?, ?)',
                       ('active-in-wal-db', '{}', '{"status":"running"}', 100))
        writer.commit()
        return db, writer

    def test_query_time_wal_failure_falls_back_with_missing_or_empty_wal(self):
        if os.getuid() == 0:
            self.skipTest('The ordinary SQLite reader must be unable to create WAL sidecars')
        db, writer = self.open_wal_db()
        writer.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchall()
        writer.close()
        wal = db.with_name(db.name + '-wal')
        shm = db.with_name(db.name + '-shm')
        wal.unlink(missing_ok=True)
        shm.unlink(missing_ok=True)
        self.assertEqual(db.read_bytes()[18:20], b'\x02\x02')
        for empty_wal in (False, True):
            with self.subTest(empty_wal=empty_wal):
                if empty_wal:
                    wal.touch()
                self.data.chmod(0o500)
                try:
                    with closing(sqlite3.connect(db.as_uri() + '?mode=ro', uri=True)) as conn:
                        conn.execute('PRAGMA query_only=ON')
                        with self.assertRaises(sqlite3.OperationalError):
                            conn.execute('SELECT * FROM team_sessions').fetchall()
                    result = guards.list_active_team_runs_multi([self.data], now=101)
                    self.assertEqual([run['session_id'] for run in result], ['active-in-wal-db'])
                    self.assertFalse(shm.exists())
                    if empty_wal:
                        self.assertEqual(wal.stat().st_size, 0)
                    else:
                        self.assertFalse(wal.exists())
                finally:
                    self.data.chmod(0o700)

    def test_nonempty_wal_is_read_normally_or_fails_closed(self):
        db, _ = self.open_wal_db()
        self.assertGreater(db.with_name(db.name + '-wal').stat().st_size, 0)
        failure = sqlite3.OperationalError('unable to open database file')
        with patch.object(sqlite3, 'connect', side_effect=failure) as connect, patch.object(guards.time, 'sleep'):
            with self.assertRaisesRegex(RuntimeError, 'unable to open database file') as raised:
                guards.list_active_team_runs_multi([self.data], now=101)
            self.assertIs(raised.exception.__cause__, failure)
        self.assertEqual([call.args[0] for call in connect.call_args_list], [db.as_uri() + '?mode=ro'] * 3)
        result = guards.list_active_team_runs_multi([self.data], now=101)
        self.assertEqual([run['session_id'] for run in result], ['active-in-wal-db'])

    def test_discards_immutable_snapshot_if_wal_grows_during_read(self):
        db, writer = self.open_wal_db()
        writer.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchall()
        self.assertEqual(db.with_name(db.name + '-wal').stat().st_size, 0)
        connect = sqlite3.connect

        class RacingReader(sqlite3.Connection):
            def close(self):
                super().close()
                writer.execute('INSERT INTO team_sessions VALUES (?, ?, ?, ?)',
                               ('new-in-wal', '{}', '{"status":"running"}', 102))
                writer.commit()

        def connect_after_failures(database, **kwargs):
            if calls.call_count <= 3:
                raise sqlite3.OperationalError('unable to open database file')
            if 'immutable=1' in database:
                return connect(database, factory=RacingReader, **kwargs)
            return connect(database, **kwargs)

        with patch.object(sqlite3, 'connect', side_effect=connect_after_failures) as calls, \
             patch.object(guards.time, 'sleep'):
            result = guards.list_active_team_runs_multi([self.data], now=103)
        self.assertEqual([run['session_id'] for run in result], ['new-in-wal', 'active-in-wal-db'])

    def test_multi_aggregates_and_keeps_the_latest_record_with_its_source(self):
        desktop, legacy = guards.default_tower_data_dirs(self.data)
        self.assertEqual(desktop, self.data / 'Library/Application Support/Tower')
        self.assertEqual(guards.default_tower_data_dirs(self.data, 'legacy'), [legacy])
        self.assertEqual(guards.default_tower_data_dirs(self.data, 'tatai')[0].name, 'Tatai')
        for directory, rows in (
            (desktop, [('shared', 90), ('only-desktop', 105)]),
            (legacy, [('shared', 110), ('only-legacy', 95), ('excluded', 120)]),
        ):
            directory.mkdir(parents=True)
            with closing(sqlite3.connect(directory / 'teams.sqlite3')) as conn:
                conn.execute('CREATE TABLE team_sessions (root_session_id, config_json, state_json, updated_at)')
                conn.executemany('INSERT INTO team_sessions VALUES (?, ?, ?, ?)', [
                    (session_id, '{}', '{"status":"running"}', updated_at) for session_id, updated_at in rows
                ])
                conn.commit()

        active = guards.list_active_team_runs_multi([desktop, legacy, desktop], now=121,
                                                    exclude_session_ids=['excluded'])
        self.assertEqual([(run['session_id'], run['updated_at'], run['data_dir']) for run in active], [
            ('shared', 110, str(legacy)), ('only-desktop', 105, str(desktop)), ('only-legacy', 95, str(legacy)),
        ])

    def test_filters_running_fresh_runs_and_ignores_stale_idle_paused(self):
        now = time.time()
        preset = teams.daily_dev_preset()

        sid_running = '11111111-0000-4000-8000-000000000001'
        sid_gate = '11111111-0000-4000-8000-000000000002'
        sid_idle = '11111111-0000-4000-8000-000000000003'
        sid_paused = '11111111-0000-4000-8000-000000000004'
        sid_stale = '11111111-0000-4000-8000-000000000005'

        for sid in (sid_running, sid_gate, sid_idle, sid_paused, sid_stale):
            teams.enable_team_session(sid, preset, data_dir=self.data)

        teams.update_team_state(
            sid_running, status='running', active_role_id='coder',
            active_task_brief='正在编写守护模块与单测', data_dir=self.data,
        )
        teams.update_team_state(
            sid_gate, status='running', active_role_id='__final_gate__',
            active_role_name='终验门禁', active_task_brief='核对验收清单', data_dir=self.data,
        )
        teams.update_team_state(sid_idle, status='idle', data_dir=self.data)
        teams.update_team_state(sid_paused, status='paused', active_role_id='coder', data_dir=self.data)
        teams.update_team_state(sid_stale, status='running', active_role_id='coder', data_dir=self.data)

        # Backdate sid_stale beyond max_age_seconds=7200
        conn = sqlite3.connect(str(self.data / 'teams.sqlite3'))
        with conn:
            conn.execute(
                'UPDATE team_sessions SET updated_at=? WHERE root_session_id=?',
                (now - 9000, sid_stale),
            )
        conn.close()

        runs = guards.list_active_team_runs(self.data, max_age_seconds=7200, now=now)
        by_sid = {r['session_id']: r for r in runs}
        self.assertEqual(set(by_sid.keys()), {sid_running, sid_gate})
        self.assertEqual(by_sid[sid_running]['active_role_id'], 'coder')
        self.assertEqual(by_sid[sid_running]['active_role_name'], '编码工程师')
        self.assertEqual(by_sid[sid_running]['active_task_brief'], '正在编写守护模块与单测')
        self.assertEqual(by_sid[sid_gate]['active_role_id'], '__final_gate__')
        self.assertEqual(by_sid[sid_gate]['active_role_name'], '终验门禁')

        warning = guards.format_active_team_warning(runs)
        self.assertIn('2 个多智能体团队任务', warning)
        self.assertIn('编码工程师', warning)
        self.assertIn('终验门禁', warning)
        self.assertIn('正在编写守护模块与单测', warning)

        # Read-only DB file permissions must work cleanly without creating WAL/SHM sidecars.
        db_file = self.data / 'teams.sqlite3'
        os.chmod(db_file, 0o444)
        self.addCleanup(lambda: os.chmod(db_file, 0o600) if db_file.exists() else None)
        ro_runs = guards.list_active_team_runs(self.data, max_age_seconds=7200, now=now)
        self.assertEqual(len(ro_runs), 2)

        # >5 runs summary truncates gracefully.
        many = [{'active_role_name': f'角色{i}', 'active_task_brief': f'任务{i}'} for i in range(7)]
        many_warn = guards.format_active_team_warning(many)
        self.assertIn('7 个多智能体团队任务', many_warn)
        self.assertIn('等 7 项', many_warn)

    def test_parallel_active_roles_collects_names_and_formats_warning(self):
        now = time.time()
        preset = teams.daily_dev_preset()
        sid_parallel = '11111111-0000-4000-8000-000000000011'
        sid_single = '11111111-0000-4000-8000-000000000012'
        for sid in (sid_parallel, sid_single):
            teams.enable_team_session(sid, preset, data_dir=self.data)

        teams.update_team_state(
            sid_parallel,
            status='running',
            active_role_id='researcher',
            active_roles=[
                {'role_id': 'researcher'},
                {'role_id': 'reviewer', 'role_name': '代码审查官'},
                {'role_id': 'ops'},
            ],
            active_task_brief='并发调研与审查',
            data_dir=self.data,
        )
        teams.update_team_state(
            sid_single,
            status='running',
            active_role_id='coder',
            active_roles=[{'role_id': 'coder'}],
            active_task_brief='单路编码',
            data_dir=self.data,
        )

        runs = guards.list_active_team_runs(self.data, max_age_seconds=7200, now=now)
        by_sid = {r['session_id']: r for r in runs}
        self.assertEqual(by_sid[sid_parallel]['active_roles'], ['仓库调研员', '代码审查官', '排障与回测员'])
        self.assertEqual(by_sid[sid_parallel]['active_role_name'], '并行：仓库调研员、代码审查官、排障与回测员')
        self.assertEqual(by_sid[sid_single]['active_roles'], ['编码工程师'])
        self.assertEqual(by_sid[sid_single]['active_role_name'], '编码工程师')

        warning = guards.format_active_team_warning(runs)
        self.assertIn('并行：仓库调研员、代码审查官、排障与回测员（并发调研与审查）', warning)
        self.assertIn('编码工程师（单路编码）', warning)


class AppInstallerTeamGuardTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix='tatai-inst-guard-')
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.data = self.root / 'data'
        self.data.mkdir()

    def _build_bundle(self, name, marker):
        proj = _make_fake_project(self.root / f'proj-{name}', marker=marker)
        res = self.root / f'{name}.app' / 'Contents' / 'Resources'
        app_installer.assemble_bundle(
            proj, res, app_version=marker, use_local_python_shim=True, shim_python=sys.executable,
        )
        return res

    def test_installer_reports_and_optionally_blocks_active_team_runs(self):
        r1 = self._build_bundle('v1', '1.0.0')
        r2 = self._build_bundle('v2', '2.0.0')

        # 1. Install v1 cleanly with no teams.sqlite3 -> active_team_runs == []
        res1 = app_installer.install_or_upgrade_from_bundle(r1, self.data, installed_by='1.0.0')
        self.assertEqual(res1['active_team_runs'], [])
        self.assertNotIn('active_team_warning', res1)

        # Seed an active running team session.
        preset = teams.daily_dev_preset()
        sid = 'aaaaaaaa-0000-4000-8000-000000000001'
        teams.enable_team_session(sid, preset, data_dir=self.data)
        teams.update_team_state(
            sid, status='running', active_role_id='reviewer',
            active_task_brief='正在审查改动', data_dir=self.data,
        )

        # 2. Idempotent skip (r1 again) with block_if_active_teams=True must NOT raise since changed=False!
        skip_res = app_installer.install_or_upgrade_from_bundle(
            r1, self.data, installed_by='1.0.0', block_if_active_teams=True,
        )
        self.assertTrue(skip_res['skipped'])
        self.assertFalse(skip_res['changed'])
        self.assertEqual(len(skip_res['active_team_runs']), 1)
        self.assertIn('代码审查官', skip_res['active_team_warning'])

        # 3. Upgrade to r2 with block_if_active_teams=True MUST raise ActiveTeamRunsError BEFORE mutating locator!
        locator_before = (self.data / 'runtime-location.json').read_text(encoding='utf-8')
        with self.assertRaises(app_installer.ActiveTeamRunsError) as ctx:
            app_installer.install_or_upgrade_from_bundle(
                r2, self.data, installed_by='2.0.0', block_if_active_teams=True,
            )
        self.assertIsInstance(ctx.exception, app_installer.AppInstallError)
        self.assertEqual(len(ctx.exception.runs), 1)
        self.assertIn('代码审查官', str(ctx.exception))
        # Ensure nothing was mutated or staged!
        self.assertEqual((self.data / 'runtime-location.json').read_text(encoding='utf-8'), locator_before)
        self.assertEqual(len(list((self.data / 'runtime' / 'releases').iterdir())), 1)

        # 4. Default block_if_active_teams=False proceeds with upgrade AND reports active_team_runs + warning.
        up_res = app_installer.install_or_upgrade_from_bundle(r2, self.data, installed_by='2.0.0')
        self.assertTrue(up_res['upgraded'])
        self.assertEqual(len(up_res['active_team_runs']), 1)
        self.assertIn('代码审查官', up_res['active_team_warning'])


class AdminActiveTeamGuardHTTPTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix='tatai-admin-guard-')
        self.addCleanup(tmp.cleanup)
        self.data_dir = Path(tmp.name) / 'data'
        self.data_dir.mkdir(mode=0o700, parents=True)
        self.patchers = [
            patch.object(paths, 'DATA_DIR', self.data_dir),
            patch.object(paths, 'READ_MARKERS_FILE', self.data_dir / 'read-markers.json'),
            patch.object(paths, 'ARCHIVED_FILE', self.data_dir / 'archived-sessions.json'),
            patch.object(paths, 'FOLLOWUP_REQUESTS_FILE', self.data_dir / 'followup-requests.json'),
            patch.object(paths, 'CREATED_THREADS_FILE', self.data_dir / 'created-threads.json'),
            patch.object(paths, 'UPLOADS_DIR', self.data_dir / 'uploads'),
            patch.object(paths, 'DRAFTS_DIR', self.data_dir / 'uploads' / '.drafts'),
            patch.object(core_board, 'observation_boundary', return_value=time.time() - 60),
        ]
        for p in self.patchers:
            p.start()
            self.addCleanup(p.stop)
        self.board = core_board.Board(('127.0.0.1', 0), web_handler.Handler)
        self.board.auth.enforce = True
        self.cookie_header = f'session_board_auth={self.board.auth.issue_session_cookie_value()}'
        self.board.host_registry = HostRegistry(adapters={h: _DummyHostAdapter(h) for h in ('codex', 'claude', 'antigravity', 'trae')})
        self.port = self.board.server_port
        self.thread = threading.Thread(target=self.board.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(lambda: (self.board.shutdown(), self.board.server_close(), self.thread.join(timeout=2)))

    def _call(self, method, path, body=None):
        hdrs = {
            'Host': f'127.0.0.1:{self.port}',
            'Cookie': self.cookie_header,
            'User-Agent': 'Mozilla/5.0',
        }
        if method in ('POST', 'PUT'):
            hdrs['Origin'] = f'http://127.0.0.1:{self.port}'
        raw = None
        if body is not None:
            raw = json.dumps(body).encode('utf-8')
            hdrs['Content-Type'] = 'application/json'
            hdrs['Content-Length'] = str(len(raw))
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=3)
        try:
            conn.request(method, path, body=raw, headers=hdrs)
            resp = conn.getresponse()
            return resp.status, json.loads(resp.read().decode('utf-8'))
        finally:
            conn.close()

    def test_admin_health_and_host_install_expose_active_team_runs(self):
        st0, h0 = self._call('GET', '/api/admin/health')
        self.assertEqual(st0, 200)
        self.assertEqual(h0['active_team_runs'], [])
        self.assertIsNone(h0['active_team_warning'])
        self.assertEqual(h0['overall_status'], 'ok')

        preset = teams.daily_dev_preset()
        sid = 'bbbbbbbb-0000-4000-8000-000000000001'
        teams.enable_team_session(sid, preset, data_dir=self.data_dir)
        teams.update_team_state(
            sid, status='running', active_role_id='coder',
            active_task_brief='正在执行联调', data_dir=self.data_dir,
        )

        st1, h1 = self._call('GET', '/api/admin/health')
        self.assertEqual(st1, 200)
        self.assertEqual(len(h1['active_team_runs']), 1)
        self.assertIn('编码工程师', h1['active_team_warning'])
        self.assertEqual(h1['overall_status'], 'ok')

        st2, act = self._call('POST', '/api/admin/hosts/codex/install', {})
        self.assertEqual(st2, 200)
        self.assertEqual(len(act['active_team_runs']), 1)
        self.assertIn('编码工程师', act['active_team_warning'])


if __name__ == '__main__':
    unittest.main()
