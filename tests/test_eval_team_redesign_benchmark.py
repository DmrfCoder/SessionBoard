"""Unit tests for the read-only 3-pool team redesign counterfactual benchmark."""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

import eval_team_health  # noqa: E402
import eval_team_redesign_benchmark as bench  # noqa: E402


def _create_schema(conn: sqlite3.Connection) -> None:
    conn.execute(
        'CREATE TABLE IF NOT EXISTS team_sessions ('
        'root_session_id TEXT PRIMARY KEY, '
        'config_json TEXT NOT NULL, '
        'state_json TEXT NOT NULL, '
        'updated_at REAL NOT NULL)'
    )
    conn.execute(
        'CREATE TABLE IF NOT EXISTS team_ledger ('
        'seq INTEGER PRIMARY KEY AUTOINCREMENT, '
        'root_session_id TEXT NOT NULL, '
        'entry_kind TEXT NOT NULL, '
        'role_id TEXT, '
        'text TEXT NOT NULL, '
        'meta_json TEXT, '
        'created_at REAL NOT NULL)'
    )


class TestEvalTeamRedesignBenchmark(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, 'teams.sqlite3')

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_empty_db_and_readonly_enforcement(self) -> None:
        conn = sqlite3.connect(self.db_path)
        _create_schema(conn)
        conn.commit()
        conn.close()

        with open(self.db_path, 'rb') as fh:
            before_sha = hashlib.sha256(fh.read()).hexdigest()
        os.chmod(self.db_path, 0o444)
        try:
            report = bench.run_benchmark(
                db_path=self.db_path,
                preset='tiered-dev',
                hours=24.0,
                until_str='2026-12-10 12:00:00',
            )
            self.assertEqual(report['counts']['turns'], 0)
            self.assertEqual(report['baseline']['review_shards'], 0)
            self.assertEqual(report['projected']['review_shards'], 0)
            self.assertIsNone(report['delta']['gemini_scarce_reduction_rate'])
            self.assertEqual(len(report['live_ab_checklist']), 9)
            md = bench.render_markdown(report)
            self.assertIn('9-Task Live A/B Benchmark Checklist', md)
        finally:
            os.chmod(self.db_path, 0o644)

        with open(self.db_path, 'rb') as fh:
            after_sha = hashlib.sha256(fh.read()).hexdigest()
        self.assertEqual(before_sha, after_sha)

    def test_counterfactual_replay_and_cli_outputs(self) -> None:
        t0 = eval_team_health.parse_timestamp('2026-12-09 10:00:00')
        assert t0 is not None

        conn = sqlite3.connect(self.db_path)
        _create_schema(conn)
        conn.execute(
            'INSERT INTO team_sessions VALUES (?, ?, ?, ?)',
            ('s1', json.dumps({'id': 'tiered-dev'}), json.dumps({'status': 'idle'}), t0),
        )

        def add(
            kind: str,
            *,
            role_id: str | None = None,
            text: str = '',
            meta: dict | None = None,
            offset: float = 0.0,
        ) -> None:
            conn.execute(
                'INSERT INTO team_ledger(root_session_id, entry_kind, role_id, text, meta_json, created_at) '
                'VALUES (?, ?, ?, ?, ?, ?)',
                ('s1', kind, role_id, text, json.dumps(meta) if meta is not None else None, t0 + offset),
            )

        # Turn 1 (Tier A): low-risk docs + tests -> light review on Gemini historically -> offloads to Aiden + gate skipped
        add('user', text='更新 README 文档', offset=0)
        add('role_reply', role_id='1-2', meta={
            'host': 'codex', 'action_mode': 'code', 'model': 'aiden_gw/gpt-6.1-sol',
            'changed_files': ['README.md'], 'changed_lines': 12,
            'turn_metrics': {'duration_ms': 25_000, 'input_tokens': 14_000, 'output_tokens': 1_000},
        }, offset=25)
        add('role_reply', role_id='2-2', meta={
            'host': 'antigravity', 'action_mode': 'review', 'review_tier': 'light', 'verdict': 'PASS',
            'model': 'gemini-4-neon-medium', 'changed_files': ['README.md'],
            'turn_metrics': {'duration_ms': 40_000, 'input_tokens': 34_000, 'output_tokens': 1_000},
        }, offset=65)
        add('gate', meta={
            'gate_tier': 'light', 'gate_verdict': 'PASS', 'model': 'gpt-6.2-sol', 'host': 'codex',
            'turn_metrics': {'duration_ms': 25_000, 'input_tokens': 18_000, 'output_tokens': 1_000},
        }, offset=90)

        # Turn 2 (Tier B): Gemini research + 2-1 code + standalone 1-2:ops pytest hop + 4-shard standard review + clean full gate
        b0 = 200.0
        add('user', text='修复路由过滤 bug', offset=b0)
        add('role_reply', role_id='1-2', meta={
            'host': 'antigravity', 'action_mode': 'research', 'model': 'gemini-4-neon-high',
            'turn_metrics': {'duration_ms': 172_000, 'input_tokens': 106_000, 'output_tokens': 3_000},
        }, offset=b0 + 172)
        add('role_reply', role_id='2-1', meta={
            'host': 'codex', 'action_mode': 'code', 'model': 'gpt-6.2-sol',
            'changed_files': ['web/router.py', 'web/filter.py'], 'changed_lines': 85,
            'turn_metrics': {'duration_ms': 140_000, 'input_tokens': 110_000, 'output_tokens': 10_000},
        }, offset=b0 + 312)
        add('role_reply', role_id='1-2', text='运行 pytest 单测全部通过', meta={
            'host': 'codex', 'action_mode': 'ops', 'model': 'aiden_gw/gpt-6.1-sol',
            'turn_metrics': {'duration_ms': 30_000, 'input_tokens': 24_000, 'output_tokens': 1_000},
        }, offset=b0 + 342)
        for shard_idx in range(4):
            add('role_reply', role_id='2-2', meta={
                'host': 'antigravity', 'action_mode': 'review', 'review_tier': 'standard', 'verdict': 'PASS',
                'model': 'gemini-4-neon-high', 'auto_sharded_review': True, 'parallel_batch_id': 'pb-1',
                'changed_files': ['web/router.py', 'web/filter.py'],
                'turn_metrics': {'duration_ms': 200_000, 'input_tokens': 104_000, 'output_tokens': 3_000},
            }, offset=b0 + 542 + shard_idx)
        add('gate', meta={
            'gate_tier': 'full', 'gate_verdict': 'PASS', 'model': 'gpt-6.2-sol', 'host': 'codex',
            'turn_metrics': {'duration_ms': 60_000, 'input_tokens': 52_000, 'output_tokens': 3_000},
        }, offset=b0 + 610)

        # Turn 3 (Tier C): escalated 3-1 + high-risk file + 4-shard review -> capped <= 2 deep shards; REJECT gate stays codex
        c0 = 1000.0
        add('user', text='重构 final_gate 权限检查', offset=c0)
        add('handoff', role_id='3-1', meta={'escalated': True, 'action_mode': 'code'}, offset=c0 + 5)
        add('role_reply', role_id='2-1', meta={
            'host': 'codex', 'action_mode': 'code', 'model': 'gpt-6.2-sol',
            'changed_files': ['tatai/core/final_gate.py'], 'changed_lines': 120,
            'turn_metrics': {'duration_ms': 180_000, 'input_tokens': 140_000, 'output_tokens': 15_000},
        }, offset=c0 + 185)
        for shard_idx in range(4):
            add('role_reply', role_id='2-2', meta={
                'host': 'antigravity', 'action_mode': 'review', 'review_tier': 'deep', 'verdict': 'PASS',
                'model': 'gemini-4-neon-high', 'auto_sharded_review': True, 'parallel_batch_id': 'pb-2',
                'changed_files': [f'tatai/core/final_gate_{shard_idx}.py'] if shard_idx else ['tatai/core/final_gate.py'],
                'turn_metrics': {'duration_ms': 210_000, 'input_tokens': 104_000, 'output_tokens': 3_000},
            }, offset=c0 + 395 + shard_idx)
        add('gate', meta={
            'gate_tier': 'full', 'gate_verdict': 'REJECT', 'model': 'gpt-6.2-sol', 'host': 'codex',
            'turn_metrics': {'duration_ms': 55_000, 'input_tokens': 50_000, 'output_tokens': 2_000},
        }, offset=c0 + 455)

        conn.commit()
        conn.close()

        with open(self.db_path, 'rb') as fh:
            before_sha = hashlib.sha256(fh.read()).hexdigest()
        os.chmod(self.db_path, 0o444)
        try:
            json_out = os.path.join(self.tmp.name, 'out', 'bench.json')
            md_out = os.path.join(self.tmp.name, 'out', 'bench.md')
            stdout_buf = io.StringIO()
            with contextlib.redirect_stdout(stdout_buf):
                rc = bench.main([
                    '--db', self.db_path,
                    '--since', '2026-12-09 09:50:00',
                    '--until', '2026-12-09 10:40:00',
                    '--json-out', json_out,
                    '--md-out', md_out,
                    '--format', 'json',
                ])
            self.assertEqual(rc, 0)
            report = json.loads(stdout_buf.getvalue())
            self.assertEqual(report, json.loads(Path(json_out).read_text(encoding='utf-8')))
            md_text = Path(md_out).read_text(encoding='utf-8')
            self.assertIn('9-Task Live A/B Benchmark Checklist', md_text)
        finally:
            os.chmod(self.db_path, 0o644)

        with open(self.db_path, 'rb') as fh:
            after_sha = hashlib.sha256(fh.read()).hexdigest()
        self.assertEqual(before_sha, after_sha)

        base = report['baseline']
        proj = report['projected']
        delta = report['delta']

        # Baseline observed counts: 1 + 4 + 4 = 9 review shards
        self.assertEqual(base['review_shards'], 9)
        # Projected: Turn 1 (1 light) + Turn 2 (1 standard) + Turn 3 (<= 2 deep; 4 files < 8 so 1 shard) -> <= 4
        self.assertLessEqual(proj['review_shards'], 4)
        self.assertLess(proj['review_shards'], base['review_shards'])

        # Gemini scarce reduction > 70% (109k research + 8x107k reviews + 35k light -> 35k + 107k)
        self.assertGreater(delta['gemini_scarce_uncached_saved'], 700_000.0)
        self.assertGreater(delta['gemini_scarce_reduction_rate'], 0.70)

        # Aiden absorption & policy counters
        self.assertEqual(proj['offloaded_research_steps'], 1)
        self.assertEqual(proj['eliminated_ops_hops'], 1)
        self.assertEqual(proj['skipped_gates'], 1)
        self.assertEqual(proj['offloaded_gates'], 1)
        self.assertEqual(proj['merged_review_waves'], 2)
        self.assertGreater(
            proj['pools']['aiden_abundant']['uncached_tokens'],
            base['pools']['aiden_abundant']['uncached_tokens'],
        )

        # Production heterogeneous review preserved at 100%
        self.assertAlmostEqual(proj['prod_review_heterogeneous_rate'], 1.0)
        # review/code ratio drops well below 1.1
        self.assertGreater(base['review_to_code_uncached_ratio'], 2.0)
        self.assertLessEqual(proj['review_to_code_uncached_ratio'], 1.1)

        # Codex REJECT gate stayed on codex_official; Turn 1 skipped; Turn 2 offloaded to aiden_abundant (light)
        self.assertEqual(proj['gate_by_tier_pool'].get('full:codex_official'), 1)
        self.assertEqual(proj['gate_by_tier_pool'].get('skip:none'), 1)
        self.assertEqual(proj['gate_by_tier_pool'].get('light:aiden_abundant'), 1)

        # Wall time reduced across A, B (and non-negative on parallel-sharded Tier C)
        for tier in ('A', 'B'):
            tw = delta['tier_wall_reduction'][tier]
            self.assertIsNotNone(tw['reduction_rate'])
            self.assertGreater(tw['reduction_rate'], 0.0)
        self.assertIsNotNone(delta['tier_wall_reduction']['C']['reduction_rate'])
        self.assertGreaterEqual(delta['tier_wall_reduction']['C']['reduction_rate'], 0.0)

        # Checklist has 3xA, 3xB, 3xC
        tiers = [item['tier'] for item in report['live_ab_checklist']]
        self.assertEqual(tiers.count('A'), 3)
        self.assertEqual(tiers.count('B'), 3)
        self.assertEqual(tiers.count('C'), 3)

    def test_audit_team_session_and_cli_ab_pass_fail(self) -> None:
        t0 = eval_team_health.parse_timestamp('2026-12-10 09:00:00')
        assert t0 is not None

        conn = sqlite3.connect(self.db_path)
        _create_schema(conn)
        conn.execute(
            'INSERT INTO team_sessions VALUES (?, ?, ?, ?)',
            ('ab_sess_1', json.dumps({'id': 'tiered-dev'}), json.dumps({'status': 'idle'}), t0),
        )

        def add(
            kind: str,
            *,
            role_id: str | None = None,
            text: str = '',
            meta: dict | None = None,
            offset: float = 0.0,
        ) -> None:
            conn.execute(
                'INSERT INTO team_ledger(root_session_id, entry_kind, role_id, text, meta_json, created_at) '
                'VALUES (?, ?, ?, ?, ?, ?)',
                ('ab_sess_1', kind, role_id, text, json.dumps(meta) if meta is not None else None, t0 + offset),
            )

        # Wall time = 300s = 5.0m:
        # 2-2 triage (30s) -> escalate handoff -> 3-1 escalate (60s) -> parallel code batch (30s & 90s => straggler 3.0)
        # -> 2-2 heterogeneous neon-medium review (45s) -> 2 ops with 0 changed_files (15s + 15s, blocked handoff in between)
        # -> full gate (15s) on aiden_gw/gpt-6.1-sol
        add('user', text='实现并验证 Live A/B 审计', offset=0)
        add('role_reply', role_id='2-2', meta={
            'host': 'antigravity', 'is_coordinator': True, 'model': 'gemini-4-neon-medium',
            'turn_metrics': {'duration_ms': 30_000, 'input_tokens': 5_000, 'output_tokens': 500},
        }, offset=30)
        add('handoff', role_id='2-2', meta={'escalated': True, 'to_mention': '3-1'}, offset=31)
        add('role_reply', role_id='3-1', meta={
            'host': 'claude', 'action_mode': 'escalate', 'model': 'claude-opus-4',
            'turn_metrics': {'duration_ms': 60_000, 'input_tokens': 12_000, 'output_tokens': 1_000},
        }, offset=91)
        add('role_reply', role_id='1-2', meta={
            'host': 'codex', 'action_mode': 'code', 'parallel_batch_id': 'ab-pb1',
            'model': 'aiden_gw/gpt-6.1-sol', 'changed_files': ['ui.py'],
            'turn_metrics': {'duration_ms': 30_000, 'input_tokens': 18_000, 'output_tokens': 2_000},
        }, offset=121)
        add('role_reply', role_id='2-1', meta={
            'host': 'codex', 'action_mode': 'code', 'parallel_batch_id': 'ab-pb1',
            'model': 'gpt-6.2-sol', 'changed_files': ['api.py'],
            'turn_metrics': {'duration_ms': 90_000, 'input_tokens': 70_000, 'output_tokens': 10_000},
        }, offset=181)
        add('role_reply', role_id='2-2', meta={
            'host': 'antigravity', 'action_mode': 'review', 'review_tier': 'standard', 'verdict': 'PASS',
            'model': 'gemini-4-neon-medium', 'changed_files': ['ui.py', 'api.py'],
            'turn_metrics': {'duration_ms': 45_000, 'input_tokens': 40_000, 'output_tokens': 2_000},
        }, offset=226)
        add('role_reply', role_id='1-2', meta={
            'host': 'codex', 'action_mode': 'ops', 'model': 'aiden_gw/gpt-6.1-sol',
            'turn_metrics': {'duration_ms': 15_000, 'input_tokens': 8_000, 'output_tokens': 500},
        }, offset=241)
        add('handoff', role_id='3-1', meta={'redundant_ops_retry_blocked': True, 'to_mention': '1-2'}, offset=242)
        add('role_reply', role_id='1-2', meta={
            'host': 'codex', 'action_mode': 'ops', 'model': 'aiden_gw/gpt-6.1-sol',
            'turn_metrics': {'duration_ms': 15_000, 'input_tokens': 8_000, 'output_tokens': 500},
        }, offset=285)
        add('gate', meta={
            'gate_tier': 'full', 'tier_reason': 'prod_multi_file', 'gate_verdict': 'PASS',
            'model': 'aiden_gw/gpt-6.1-sol', 'host': 'codex',
            'turn_metrics': {'duration_ms': 15_000, 'input_tokens': 10_000, 'output_tokens': 500},
        }, offset=300)

        conn.commit()
        conn.close()

        with open(self.db_path, 'rb') as fh:
            before_sha = hashlib.sha256(fh.read()).hexdigest()
        os.chmod(self.db_path, 0o444)
        try:
            # 1. Direct helper check + CLI PASS (--single-wall-min 6.0 >= 5.0)
            ro_conn = eval_team_health.open_readonly_db(self.db_path)
            try:
                pass_audit = bench.audit_team_session(ro_conn, 'ab_sess_1', single_wall_min=6.0)
            finally:
                ro_conn.close()

            self.assertEqual(pass_audit['team_sid'], 'ab_sess_1')
            self.assertAlmostEqual(pass_audit['team_wall_min'], 5.0, places=5)
            self.assertAlmostEqual(pass_audit['single_wall_min'], 6.0, places=5)
            self.assertAlmostEqual(pass_audit['delta_min'], -1.0, places=5)
            self.assertEqual(pass_audit['ab_verdict'], 'PASS')

            pools = pass_audit['three_pool_quota']['pools']
            self.assertAlmostEqual(pools['gemini_scarce']['uncached_tokens'], 47_500.0, places=2)
            self.assertAlmostEqual(pools['codex_official']['uncached_tokens'], 80_000.0, places=2)
            self.assertAlmostEqual(pools['aiden_abundant']['uncached_tokens'], 47_500.0, places=2)
            self.assertAlmostEqual(pass_audit['review_to_code_uncached_ratio'], 42_000.0 / 100_000.0, places=6)
            self.assertAlmostEqual(pass_audit['prod_review_heterogeneous_rate'], 1.0, places=6)

            cp = pass_audit['critical_path']
            self.assertAlmostEqual(cp['triage_min'], 0.5, places=5)
            self.assertAlmostEqual(cp['escalation_overhead_min'], 1.5, places=5)
            self.assertAlmostEqual(cp['coding_straggler_ratio'], 3.0, places=5)
            # review (45s) + 2*ops (30s) + gate (15s) = 90s = 1.5m
            self.assertAlmostEqual(cp['review_test_min'], 1.5, places=5)
            self.assertEqual(cp['consecutive_unchanged_ops_retries'], 1)
            self.assertEqual(cp['redundant_ops_retry_blocked_count'], 1)
            self.assertEqual(cp['final_gate_tier'], 'full')
            self.assertEqual(cp['tier_reason'], 'prod_multi_file')
            self.assertEqual(cp['model'], 'aiden_gw/gpt-6.1-sol')

            # 2. CLI --audit-session --single-wall-min 6.0 --format json -> PASS
            out_pass = io.StringIO()
            with contextlib.redirect_stdout(out_pass):
                rc_pass = bench.main([
                    '--db', self.db_path,
                    '--audit-session', 'ab_sess_1',
                    '--single-wall-min', '6.0',
                    '--format', 'json',
                ])
            self.assertEqual(rc_pass, 0)
            cli_pass = json.loads(out_pass.getvalue())
            self.assertEqual(cli_pass['ab_verdict'], 'PASS')
            self.assertAlmostEqual(cli_pass['delta_min'], -1.0, places=5)

            # 3. CLI --audit-session --single-wall-min 4.0 --format markdown -> FAIL with exact delta +1.00m
            out_fail_md = io.StringIO()
            with contextlib.redirect_stdout(out_fail_md):
                rc_fail = bench.main([
                    '--db', self.db_path,
                    '--audit-session', 'ab_sess_1',
                    '--single-wall-min', '4.0',
                    '--format', 'markdown',
                ])
            self.assertEqual(rc_fail, 0)
            fail_md = out_fail_md.getvalue()
            self.assertIn('**FAIL**', fail_md)
            self.assertIn('+1.00m', fail_md)
            self.assertIn('`full` / `prod_multi_file` / `aiden_gw/gpt-6.1-sol`', fail_md)
            self.assertIn('`triage_min`', fail_md)
            self.assertIn('`escalation_overhead_min`', fail_md)
            self.assertIn('`coding_straggler_ratio`', fail_md)

            # 4. Missing session returns exit code 2 cleanly
            err_buf = io.StringIO()
            with contextlib.redirect_stderr(err_buf):
                rc_missing = bench.main([
                    '--db', self.db_path,
                    '--audit-session', 'nonexistent_sid',
                ])
            self.assertEqual(rc_missing, 2)
            self.assertIn('not found', err_buf.getvalue())
        finally:
            os.chmod(self.db_path, 0o644)

        with open(self.db_path, 'rb') as fh:
            after_sha = hashlib.sha256(fh.read()).hexdigest()
        self.assertEqual(before_sha, after_sha)


if __name__ == '__main__':
    unittest.main()
