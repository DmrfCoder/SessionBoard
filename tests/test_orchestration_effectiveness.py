"""Tests for effectiveness comparison kernel, HTTP API, and CLI check script."""
from __future__ import annotations

import http.client
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

import session_hosts
from tatai import identity, paths
from tatai.core import board as core_board
from tatai.core import schedule_store
from tatai.core.orchestration import context_store, effectiveness
from tatai.core.orchestration.contracts import (
    DeliveryState, NodeStatus, RunRecord, RunStatus, SideEffectClass, StepReceipt, TaskKind, TaskNode,
)
from tatai.core.orchestration.store import OrchestrationStore
from tatai.web import auth as web_auth
from tatai.web import handler as web_handler
from tatai.web import routes as web_routes
from tatai.web.handlers import antigravity as antigravity_handlers
from tatai.web.handlers import claude as claude_handlers
from tatai.web.handlers import followups as followup_handlers


SID_A = '01a13323-1f19-7ec2-af68-1fe2ce0cd901'
SID_B = '01a13323-1f19-7ec2-af68-1fe2ce0cd902'
SID_C = '01a13323-1f19-7ec2-af68-1fe2ce0cd903'


def _seed_healthy_run(
    store: OrchestrationStore,
    run_id: str,
    sid: str,
    created_at: float,
    *,
    dur_ms: int = 2000,
    in_tok: int = 2000,
    cached_tok: int = 1400,
    out_tok: int = 300,
    channel: str = 'desktop_mcp',
    with_dep: bool = True,
    attempt: int = 1,
    verdict: str = 'PASS',
    rotation_reason: str = 'new_task_boundary',
    handoff_id: str = 'ho_test_1',
    parallel: bool = True,
) -> None:
    store.create_run(RunRecord(
        run_id=run_id,
        root_session_id=sid,
        status=RunStatus.COMPLETED,
        delivery_state=DeliveryState.VERIFIED_DELIVERABLE,
        coordinator_role='lead',
        created_at=created_at,
        updated_at=created_at + (dur_ms / 1000.0),
    ))
    second_start = created_at + (0.2 if parallel else (dur_ms / 1000.0))
    second_dur = int(dur_ms * 0.8)
    store.add_nodes(run_id, [
        TaskNode(
            node_id=f'{run_id}-n1',
            role_id='dev-a',
            task_kind=TaskKind.CODE,
            side_effect_class=SideEffectClass.LOCAL_ISOLATED_WRITE,
            status=NodeStatus.COMPLETED,
            session_mode='fresh' if rotation_reason else 'auto',
            started_at=created_at,
            finished_at=created_at + (dur_ms / 1000.0),
            duration_ms=dur_ms,
            input_tokens=in_tok,
            cached_input_tokens=cached_tok,
            output_tokens=out_tok,
            attempt=attempt,
            rotation_reason=rotation_reason,
            handoff_id=handoff_id,
            control_channel=channel,
            receipt=StepReceipt(node_id=f'{run_id}-n1', summary='实现完成'),
        ),
        TaskNode(
            node_id=f'{run_id}-n2',
            role_id='reviewer',
            deps=[f'{run_id}-n1'] if with_dep else [],
            task_kind=TaskKind.REVIEW,
            side_effect_class=SideEffectClass.READ_ONLY_IDEMPOTENT,
            status=NodeStatus.COMPLETED,
            session_mode='continue',
            started_at=second_start,
            finished_at=second_start + (second_dur / 1000.0),
            duration_ms=second_dur,
            input_tokens=in_tok,
            cached_input_tokens=cached_tok,
            output_tokens=out_tok,
            attempt=1,
            control_channel=channel,
            receipt=StepReceipt(node_id=f'{run_id}-n2', verdict=verdict, summary='审查结论'),
        ),
    ])


def _seed_legacy_teams_db(db_path: Path, rows: list[tuple[str, str, dict, float]]) -> None:
    conn = sqlite3.connect(str(db_path))
    try:
        conn.executescript('''
            CREATE TABLE IF NOT EXISTS team_ledger (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                root_session_id TEXT NOT NULL,
                entry_kind TEXT NOT NULL,
                role_id TEXT,
                text TEXT NOT NULL DEFAULT '',
                meta_json TEXT NOT NULL DEFAULT '{}',
                created_at REAL NOT NULL
            );
        ''')
        for sid, role_id, meta, ts in rows:
            conn.execute(
                "INSERT INTO team_ledger(root_session_id, entry_kind, role_id, text, meta_json, created_at) "
                "VALUES (?, 'role_reply', ?, 'ok', ?, ?)",
                (sid, role_id, json.dumps(meta), ts),
            )
        conn.commit()
    finally:
        conn.close()


class EffectivenessKernelTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.now = 1750000000.0

    def test_superseded_runs_clean_verdict_and_historical_split_tokens(self):
        from tatai.core.orchestration import trace
        from contextlib import closing
        with closing(OrchestrationStore(self.root / 'orchestration.sqlite3')) as store:
            _seed_healthy_run(store, 'healthy', SID_A, self.now - 100, in_tok=100, cached_tok=900, verdict='CLEAN')
            for idx, (status, meta) in enumerate((
                (RunStatus.CANCELED, {}), (RunStatus.PLANNING, {'superseded_by': 'healthy'}),
                (RunStatus.RUNNING, {'superseded_reason': 'restart'}))):
                store.create_run(RunRecord(f'orphan-{idx}', SID_A, status=status, meta=meta, created_at=self.now - 50))
            legacy_cancelled = dict(run_id='legacy-cancelled', root_session_id=SID_A, status='cancelled', meta_json='{}')
            self.assertTrue(effectiveness._is_superseded_run(legacy_cancelled))
            rendered = trace.build_session_trace(store, SID_A)
            healthy = next(run for run in rendered['runs'] if run['run_id'] == 'healthy')
            self.assertEqual(healthy['summary']['total_input_tokens'], 2000)
            self.assertEqual(healthy['summary']['cache_hit_ratio'], 0.9)
            self.assertEqual(healthy['spans'][0]['input_tokens'], 1000)
        current = effectiveness.build_effectiveness_report(self.root, now=self.now)['current']
        self.assertEqual(current['run_count'], 1)
        self.assertEqual(current['first_pass_ratio'], 1.0)
        self.assertEqual(current['review_pass_ratio'], 1.0)
        self.assertEqual(current['input_tokens'], 2000)
        self.assertEqual(current['cached_input_tokens'], 1800)
        self.assertEqual(current['fresh_input_tokens'], 200)
        self.assertEqual(current['cache_hit_ratio'], 0.9)

    def test_legacy_user_boundaries_and_turn_metrics(self):
        base_t = self.now - 10 * 86400
        tm = {'duration_ms': 1200, 'input_tokens': 1000, 'cache_read_tokens': 200, 'output_tokens': 10}
        _seed_legacy_teams_db(self.root / 'teams.sqlite3', [
            (SID_A, 'dev', {'request_id': 'same', 'turn_metrics': tm, 'verdict': 'CLEAN'}, base_t + 1),
            (SID_A, 'dev', {'request_id': 'same', 'turn_metrics': dict(tm, input_tokens=100, cache_read_tokens=900)}, base_t + 11),
        ])
        with sqlite3.connect(self.root / 'teams.sqlite3') as conn:
            for ts in (base_t, base_t + 10):
                conn.execute("INSERT INTO team_ledger(root_session_id, entry_kind, created_at) VALUES (?, 'user', ?)", (SID_A, ts))
        baseline = effectiveness.build_effectiveness_report(self.root, now=self.now)['baseline']
        self.assertEqual(baseline['run_count'], 2)
        self.assertEqual(baseline['node_count'], 2)
        self.assertEqual(baseline['duration_p50_ms'], 1200)
        self.assertEqual(baseline['review_pass_ratio'], 1.0)
        self.assertEqual(baseline['input_tokens'], 2200)
        self.assertEqual(baseline['cached_input_tokens'], 1100)
        self.assertEqual(baseline['fresh_input_tokens'], 1100)
        self.assertEqual(baseline['cache_hit_ratio'], 0.5)
        self.assertEqual(effectiveness._extract_ledger_tokens({'input_tokens': 100, 'cached_input_tokens': 900}), (1000, 900, 0))
        self.assertEqual(effectiveness._extract_ledger_tokens({'input_tokens': 1000, 'cached_input_tokens': 900}), (1000, 900, 0))
        self.assertEqual(effectiveness._extract_ledger_tokens({'turn_metrics': {'duration_ms': 1200}, 'usage': {'input_tokens': 1000, 'cached_input_tokens': 900}}), (1000, 900, 0))

    def test_empty_dir_and_small_sample_mark_insufficient(self):
        report = effectiveness.build_effectiveness_report(self.root, window_days=7, now=self.now)
        self.assertTrue(report['ok'])
        self.assertEqual(report['overall_grade'], 'insufficient_sample')
        self.assertFalse(report['sample_ready'])
        self.assertEqual(report['min_sample_runs'], 3)
        self.assertEqual(report['baseline']['source'], 'empty')
        self.assertEqual(report['current']['source'], 'empty')
        self.assertEqual(report['alerts'], [])
        self.assertEqual(report['golden_baseline'], {'available': False})

        # 2 runs is still below min_sample_runs=3
        store = OrchestrationStore(self.root / 'orchestration.sqlite3')
        try:
            _seed_healthy_run(store, 'r1', SID_A, self.now - 3600)
            _seed_healthy_run(store, 'r2', SID_B, self.now - 1800)
        finally:
            store.close()
        report2 = effectiveness.build_effectiveness_report(self.root, window_days=7, now=self.now)
        self.assertEqual(report2['current']['run_count'], 2)
        self.assertFalse(report2['sample_ready'])
        self.assertEqual(report2['overall_grade'], 'insufficient_sample')
        self.assertEqual(report2['alerts'], [])

    def test_legacy_teams_ledger_baseline_fallback_and_healthy_current(self):
        # Baseline window: [now - 14d, now - 7d) populated only in teams.sqlite3
        base_t = self.now - 10 * 86400
        _seed_legacy_teams_db(self.root / 'teams.sqlite3', [
            (SID_A, 'dev', {'request_id': 'req-1', 'duration_ms': 4000, 'input_tokens': 4000, 'cached_input_tokens': 800, 'output_tokens': 400}, base_t),
            (SID_A, 'rev', {'request_id': 'req-1', 'duration_ms': 2000, 'input_tokens': 2000, 'cached_input_tokens': 400, 'output_tokens': 200, 'verdict': 'REVISE'}, base_t + 5),
            (SID_B, 'dev', {'request_id': 'req-2', 'duration_ms': 5000, 'input_tokens': 3000, 'cached_input_tokens': 600, 'output_tokens': 300}, base_t + 100),
            (SID_C, 'dev', {'request_id': 'req-3', 'duration_ms': 4500, 'input_tokens': 3000, 'cached_input_tokens': 600, 'output_tokens': 300}, base_t + 200),
        ])

        store = OrchestrationStore(self.root / 'orchestration.sqlite3')
        try:
            for idx, sid in enumerate((SID_A, SID_B, SID_C), start=1):
                _seed_healthy_run(store, f'cur-{idx}', sid, self.now - idx * 3600, dur_ms=2000, in_tok=2000, cached_tok=1500)
                context_store.update_blackboard(store, sid, {'goals': ['交付闭环']}, updated_by='lead')
        finally:
            store.close()

        report = effectiveness.build_effectiveness_report(self.root, window_days=7, now=self.now)
        self.assertEqual(report['overall_grade'], 'green')
        self.assertTrue(report['sample_ready'])
        self.assertEqual(report['baseline']['source'], 'legacy_ledger')
        self.assertEqual(report['baseline']['run_count'], 3)
        self.assertEqual(report['current']['source'], 'orchestration')
        self.assertEqual(report['current']['run_count'], 3)
        self.assertLess(report['deltas']['duration_p50_ms_pct'], 0.0)
        self.assertGreater(report['deltas']['cache_hit_ratio_pp'], 0.4)
        self.assertEqual(report['feature_adoption']['native_control_ratio'], 1.0)
        self.assertEqual(report['feature_adoption']['blackboard_session_ratio'], 1.0)
        self.assertEqual(report['feature_adoption']['dag_dependency_run_ratio'], 1.0)
        self.assertEqual(report['feature_adoption']['task_isolation_rotation_count'], 3)
        self.assertEqual(report['feature_adoption']['intra_turn_reuse_count'], 3)
        self.assertEqual(report['alerts'], [])

    def test_silent_fallback_and_regression_alerts(self):
        split_at = self.now - 7 * 86400
        store = OrchestrationStore(self.root / 'orchestration.sqlite3')
        try:
            # Strong baseline in orchestration.sqlite3
            for idx, sid in enumerate((SID_A, SID_B, SID_C), start=1):
                _seed_healthy_run(
                    store, f'base-{idx}', sid, split_at - idx * 3600,
                    dur_ms=1500, in_tok=2000, cached_tok=1600, channel='cli_mcp',
                )
            # Regressed current window: legacy_tags 100%, no blackboard, no DAG deps, low cache, high rework, high fresh tokens
            for idx, sid in enumerate((SID_A, SID_B, SID_C), start=1):
                _seed_healthy_run(
                    store, f'cur-{idx}', sid, split_at + idx * 3600,
                    dur_ms=3000, in_tok=4000, cached_tok=400,
                    channel='legacy_tags', with_dep=False, attempt=3, verdict='REVISE',
                    rotation_reason='', handoff_id='', parallel=False,
                )
        finally:
            store.close()

        report = effectiveness.build_effectiveness_report(self.root, window_days=7, split_at=split_at, now=self.now)
        self.assertEqual(report['overall_grade'], 'red')
        codes = {item['code']: item['severity'] for item in report['alerts']}
        self.assertEqual(codes.get('legacy_tag_fallback_high'), 'red')
        self.assertEqual(codes.get('blackboard_unused'), 'yellow')
        self.assertEqual(codes.get('dag_unused'), 'yellow')
        self.assertEqual(codes.get('cache_hit_drop'), 'yellow')
        self.assertEqual(codes.get('rework_spike'), 'red')
        self.assertEqual(codes.get('fresh_token_spike'), 'yellow')

    def test_missing_control_channel_column_is_tolerated(self):
        db_path = self.root / 'orchestration.sqlite3'
        conn = sqlite3.connect(str(db_path))
        try:
            conn.executescript('''
                CREATE TABLE orch_runs (
                    run_id TEXT PRIMARY KEY, root_session_id TEXT NOT NULL, status TEXT NOT NULL,
                    delivery_state TEXT NOT NULL, coordinator_role TEXT NOT NULL,
                    spec_json TEXT NOT NULL, meta_json TEXT NOT NULL,
                    created_at REAL NOT NULL, updated_at REAL NOT NULL
                );
                CREATE TABLE orch_nodes (
                    node_id TEXT PRIMARY KEY, run_id TEXT NOT NULL,
                    deps_json TEXT NOT NULL, task_kind TEXT NOT NULL,
                    status TEXT NOT NULL, receipt_json TEXT NOT NULL,
                    created_at REAL NOT NULL, updated_at REAL NOT NULL
                );
            ''')
            for idx in range(1, 4):
                ts = self.now - idx * 600
                conn.execute(
                    "INSERT INTO orch_runs VALUES (?, ?, 'completed', 'verified_deliverable', 'lead', '{}', '{}', ?, ?)",
                    (f'old-{idx}', SID_A, ts, ts + 2.0),
                )
                conn.execute(
                    "INSERT INTO orch_nodes VALUES (?, ?, '[]', 'code', 'completed', '{}', ?, ?)",
                    (f'old-n-{idx}', f'old-{idx}', ts, ts + 2.0),
                )
            conn.commit()
        finally:
            conn.close()

        report = effectiveness.build_effectiveness_report(self.root, window_days=7, now=self.now)
        self.assertEqual(report['current']['run_count'], 3)
        self.assertEqual(report['feature_adoption']['control_channel_counts']['none'], 3)

    def test_golden_baseline_snapshot_and_recommended_schedule_compiles(self):
        base_dir = self.root / 'orchestration_baselines'
        base_dir.mkdir(parents=True, exist_ok=True)
        (base_dir / 'golden_latest.json').write_text(json.dumps({
            'mode': 'mock', 'sample': 'core', 'pass_rate': 1.0, 'passed_tasks': 5, 'total_tasks': 5,
            'gate_passed': True,
        }), encoding='utf-8')

        report = effectiveness.build_effectiveness_report(self.root, window_days=7, now=self.now)
        self.assertTrue(report['golden_baseline']['available'])
        self.assertEqual(report['golden_baseline']['passed_tasks'], 5)

        snap_path = Path(effectiveness.save_snapshot(report, data_dir=self.root))
        self.assertTrue(snap_path.is_file())
        saved = json.loads(snap_path.read_text(encoding='utf-8'))
        self.assertEqual(saved['overall_grade'], 'insufficient_sample')

        self.assertEqual(effectiveness.render_chinese_summary(report, only_alert=True), '')
        self.assertIn('样本不足', effectiveness.render_chinese_summary(report, only_alert=False))

        spec = effectiveness.build_recommended_schedule_spec(Path(__file__).resolve().parents[1])
        self.assertEqual(spec['name'], effectiveness.WEEKLY_SCHEDULE_NAME)
        self.assertEqual(spec['cron_expr'], '0 20 * * 0')
        self.assertEqual(spec['target_kind'], 'script_check')
        self.assertEqual(spec['target_config']['script_type'], 'python')
        self.assertEqual(spec['target_config']['condition'], 'exit_nonzero')
        compile(spec['script_content'], 'weekly_effectiveness_check.py', 'exec')

    def test_legacy_tag_fallback_requires_minimum_control_samples(self):
        # 3 runs so sample_ready=True, but only 1 control call (legacy_tags=1, others='none'):
        # must NOT false-alarm legacy_tag_fallback_high despite ratio=1.0.
        db_path = self.root / 'orchestration.sqlite3'
        store = OrchestrationStore(db_path)
        try:
            for idx, sid in enumerate((SID_A, SID_B, SID_C), start=1):
                _seed_healthy_run(store, f'low-{idx}', sid, self.now - idx * 3600, channel='none')
                context_store.update_blackboard(store, sid, {'goals': ['ok']}, updated_by='lead')
        finally:
            store.close()
        with sqlite3.connect(str(db_path)) as conn:
            conn.execute("UPDATE orch_nodes SET control_channel = 'legacy_tags' WHERE node_id = 'low-1-n1'")
            conn.commit()

        report = effectiveness.build_effectiveness_report(self.root, window_days=7, now=self.now)
        self.assertTrue(report['sample_ready'])
        self.assertEqual(report['feature_adoption']['legacy_tag_fallback_ratio'], 1.0)
        self.assertEqual(report['feature_adoption']['control_channel_counts']['legacy_tags'], 1)
        self.assertNotIn('legacy_tag_fallback_high', [a['code'] for a in report['alerts']])
        self.assertEqual(report['overall_grade'], 'green')

        # 3 control calls: 2 legacy_tags + 1 desktop_mcp (ratio=0.6667 -> yellow)
        with sqlite3.connect(str(db_path)) as conn:
            conn.execute("UPDATE orch_nodes SET control_channel = 'legacy_tags' WHERE node_id = 'low-2-n1'")
            conn.execute("UPDATE orch_nodes SET control_channel = 'desktop_mcp' WHERE node_id = 'low-3-n1'")
            conn.commit()
        report_yellow = effectiveness.build_effectiveness_report(self.root, window_days=7, now=self.now)
        alerts_yellow = {a['code']: a['severity'] for a in report_yellow['alerts']}
        self.assertEqual(alerts_yellow.get('legacy_tag_fallback_high'), 'yellow')
        self.assertEqual(report_yellow['overall_grade'], 'yellow')

        # 3 control calls: all 3 legacy_tags (ratio=1.0 -> red)
        with sqlite3.connect(str(db_path)) as conn:
            conn.execute("UPDATE orch_nodes SET control_channel = 'legacy_tags' WHERE node_id = 'low-3-n1'")
            conn.commit()
        report_red = effectiveness.build_effectiveness_report(self.root, window_days=7, now=self.now)
        alerts_red = {a['code']: a['severity'] for a in report_red['alerts']}
        self.assertEqual(alerts_red.get('legacy_tag_fallback_high'), 'red')
        self.assertEqual(report_red['overall_grade'], 'red')

    def test_recommended_schedule_script_reads_injected_data_dir_without_env(self):
        repo_root = Path(__file__).resolve().parents[1]
        now = time.time()
        clean_env = {k: v for k, v in os.environ.items() if k != 'BOARD_DATA_DIR'}

        # Healthy custom data_dir -> exit 0 and reports real runs=3 (not empty fallback dir)
        healthy_dir = self.root / 'custom_healthy_data'
        healthy_dir.mkdir()
        store = OrchestrationStore(healthy_dir / 'orchestration.sqlite3')
        try:
            for idx, sid in enumerate((SID_A, SID_B, SID_C), start=1):
                _seed_healthy_run(store, f'ok-{idx}', sid, now - idx * 600, channel='desktop_mcp')
                context_store.update_blackboard(store, sid, {'goals': ['ok']}, updated_by='lead')
        finally:
            store.close()

        spec_ok = effectiveness.build_recommended_schedule_spec(repo_root, data_dir=healthy_dir)
        res_ok = subprocess.run(
            [sys.executable, '-B', '-c', spec_ok['script_content']],
            capture_output=True, text=True, check=False, env=clean_env,
        )
        self.assertEqual(res_ok.returncode, 0, res_ok.stderr)
        self.assertIn('grade=green', res_ok.stdout)
        self.assertIn('runs=3', res_ok.stdout)

        # Regressed custom data_dir -> exit 2 with alert summary
        alert_dir = self.root / 'custom_alert_data'
        alert_dir.mkdir()
        store2 = OrchestrationStore(alert_dir / 'orchestration.sqlite3')
        try:
            for idx, sid in enumerate((SID_A, SID_B, SID_C), start=1):
                _seed_healthy_run(
                    store2, f'bad-{idx}', sid, now - idx * 600,
                    channel='legacy_tags', with_dep=False, attempt=3, verdict='REVISE',
                )
        finally:
            store2.close()

        spec_bad = effectiveness.build_recommended_schedule_spec(repo_root, data_dir=alert_dir)
        res_bad = subprocess.run(
            [sys.executable, '-B', '-c', spec_bad['script_content']],
            capture_output=True, text=True, check=False, env=clean_env,
        )
        self.assertEqual(res_bad.returncode, 2, res_bad.stderr)
        self.assertIn('红灯', res_bad.stdout)
        self.assertIn('本期 3 次运行', res_bad.stdout)


class EffectivenessHttpAndCliTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)
        values = {
            'DATA_DIR': self.folder,
            'READ_MARKERS_FILE': self.folder / 'read-markers.json',
            'FOLLOWUP_REQUESTS_FILE': self.folder / 'followup-requests.json',
            'CREATED_THREADS_FILE': self.folder / 'created-threads.json',
            'UPLOADS_DIR': self.folder / 'uploads',
            'DRAFTS_DIR': self.folder / 'uploads' / '.drafts',
        }
        for name, value in values.items():
            p = patch.object(paths, name, value)
            p.start()
            self.addCleanup(p.stop)
        for p in [
            patch.object(session_hosts, 'DATA_DIR', self.folder),
            patch.object(session_hosts, 'DB', self.folder / 'hosts.sqlite3'),
            patch.object(session_hosts, 'observed_sessions', return_value=[]),
            patch.object(session_hosts, 'owner', return_value={'provider': 'codex'}),
            patch.object(session_hosts, 'status', return_value={}),
            patch.object(core_board, 'observation_boundary', return_value=1),
            patch.object(web_routes, 'relay_health', return_value={'connected': False}),
            patch.object(web_routes, 'relay_connected', return_value=False),
            patch.object(web_routes, 'read_enabled', return_value=False),
            patch.object(followup_handlers, 'read_enabled', return_value=False),
            patch.object(claude_handlers, 'read_enabled', return_value=False),
            patch.object(antigravity_handlers, 'read_enabled', return_value=False),
        ]:
            p.start()
            self.addCleanup(p.stop)

        self.board = core_board.Board(('127.0.0.1', 0), web_handler.Handler)
        self.port = self.board.server_address[1]
        p_port = patch.object(paths, 'PORT', self.port)
        p_port.start()
        self.addCleanup(p_port.stop)

        web_auth.set_auth_enforce(True, data_dir=self.folder)
        self.cookie = f'{identity.COOKIE_SESSION}={self.board.auth.issue_session_cookie_value()}'
        self.board.sessions[SID_A] = {
            'session_id': SID_A, 'title': '编队会话', 'status': 'completed',
            'updated_at': 1, 'last_activity_at': 1, 'created_by_board': True,
        }
        self.board.available_models = Mock(return_value=[])
        self.board.available_usage_limits = Mock(return_value={'windows': []})
        self.thread = threading.Thread(target=self.board.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self._stop_server)

    def _stop_server(self):
        self.board.shutdown()
        self.board.server_close()
        self.thread.join(timeout=3)

    def _get(self, path, headers=None):
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
        try:
            conn.request('GET', path, headers=headers or {})
            resp = conn.getresponse()
            raw = resp.read()
            return resp.status, json.loads(raw.decode('utf-8')) if raw else {}
        finally:
            conn.close()

    def test_http_endpoint_auth_validation_and_schedule_status(self):
        # Unauthenticated -> 401
        status, _ = self._get('/api/teams/effectiveness')
        self.assertEqual(status, 401)

        # Share guest -> 403
        share = self.board.share_store().create(SID_A, mode='view')
        guest_headers = {
            web_auth.HEADER_CONNECTOR_TOKEN: self.board.connector_token,
            web_auth.HEADER_REMOTE_PRINCIPAL: web_auth.SHARE_GUEST_PRINCIPAL_VALUE,
            web_auth.HEADER_SHARE_ID: share.share_id_str,
        }
        status, body = self._get('/api/teams/effectiveness', headers=guest_headers)
        self.assertEqual(status, 403)
        self.assertNotEqual(body.get('ok'), True)

        # Invalid query parameters -> 400
        for bad_qs in ('?window_days=0', '?window_days=91', '?window_days=abc', '?split_at=-5', '?split_at=nan'):
            status, body = self._get('/api/teams/effectiveness' + bad_qs, headers={'Cookie': self.cookie})
            self.assertEqual(status, 400, bad_qs)
            self.assertFalse(body.get('ok', True))

        # Create recommended weekly schedule and verify schedule_status detects it
        spec = effectiveness.build_recommended_schedule_spec(Path(__file__).resolve().parents[1])
        job = schedule_store.create_job(spec)

        status, body = self._get('/api/teams/effectiveness?window_days=14', headers={'Cookie': self.cookie})
        self.assertEqual(status, 200)
        for key in (
            'ok', 'generated_at', 'window_days', 'split_at', 'overall_grade', 'sample_ready',
            'min_sample_runs', 'baseline', 'current', 'deltas', 'feature_adoption',
            'alerts', 'golden_baseline', 'schedule_status',
        ):
            self.assertIn(key, body)
        self.assertTrue(body['ok'])
        self.assertEqual(body['window_days'], 14)
        sched = body['schedule_status']
        self.assertTrue(sched['enabled'])
        self.assertEqual(sched['job_id'], job['job_id'])
        self.assertEqual(sched['cron'], '0 20 * * 0')
        self.assertEqual(sched['recommended_schedule']['name'], effectiveness.WEEKLY_SCHEDULE_NAME)
        self.assertIn(str(self.folder.resolve()), sched['recommended_schedule']['script_content'])

    def test_cli_exit_codes_for_green_and_alert(self):
        script = Path(__file__).resolve().parents[1] / 'scripts' / 'check_team_effectiveness.py'
        now = time.time()

        # Healthy green data -> exit 0 even with --exit-nonzero-on-alert
        green_dir = self.folder / 'green_data'
        green_dir.mkdir()
        store = OrchestrationStore(green_dir / 'orchestration.sqlite3')
        try:
            for idx, sid in enumerate((SID_A, SID_B, SID_C), start=1):
                _seed_healthy_run(store, f'g-{idx}', sid, now - idx * 600, channel='desktop_mcp')
                context_store.update_blackboard(store, sid, {'goals': ['ok']}, updated_by='lead')
        finally:
            store.close()

        res_green = subprocess.run(
            [sys.executable, '-B', str(script), '--data-dir', str(green_dir),
             '--only-alert', '--exit-nonzero-on-alert', '--save-snapshot'],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(res_green.returncode, 0, res_green.stderr)
        self.assertEqual(res_green.stdout.strip(), '')
        self.assertTrue((green_dir / 'orchestration_baselines' / 'effectiveness_latest.json').is_file())

        # Regressed red data -> exit 2 with --exit-nonzero-on-alert
        alert_dir = self.folder / 'alert_data'
        alert_dir.mkdir()
        store2 = OrchestrationStore(alert_dir / 'orchestration.sqlite3')
        try:
            for idx, sid in enumerate((SID_A, SID_B, SID_C), start=1):
                _seed_healthy_run(
                    store2, f'a-{idx}', sid, now - idx * 600,
                    channel='legacy_tags', with_dep=False, attempt=3, verdict='REVISE',
                )
        finally:
            store2.close()

        res_alert = subprocess.run(
            [sys.executable, '-B', str(script), '--data-dir', str(alert_dir),
             '--json', '--exit-nonzero-on-alert'],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(res_alert.returncode, 2, res_alert.stderr)
        payload = json.loads(res_alert.stdout)
        self.assertEqual(payload['overall_grade'], 'red')
        self.assertTrue(len(payload['alerts']) >= 1)


if __name__ == '__main__':
    unittest.main()
