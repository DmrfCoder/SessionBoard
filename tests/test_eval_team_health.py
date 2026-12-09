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

import eval_team_health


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


class _LedgerBuilder:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    def add_session(self, rsid: str, preset_id: str = 'tiered-dev', updated_at: float = 1000.0) -> None:
        self.conn.execute(
            'INSERT OR REPLACE INTO team_sessions(root_session_id, config_json, state_json, updated_at) '
            'VALUES(?, ?, ?, ?)',
            (rsid, json.dumps({'id': preset_id}), json.dumps({'status': 'idle'}), updated_at),
        )

    def add_entry(
        self,
        rsid: str,
        entry_kind: str,
        *,
        role_id: str | None = None,
        text: str = '',
        meta: dict | None = None,
        created_at: float = 1000.0,
    ) -> None:
        self.conn.execute(
            'INSERT INTO team_ledger(root_session_id, entry_kind, role_id, text, meta_json, created_at) '
            'VALUES(?, ?, ?, ?, ?, ?)',
            (rsid, entry_kind, role_id, text, json.dumps(meta) if meta is not None else None, created_at),
        )


def _tm(
    *,
    duration_ms: int = 60000,
    input_tokens: int = 1000,
    cache_read_tokens: int = 0,
    cache_write_tokens: int = 0,
    output_tokens: int = 500,
) -> dict:
    return {
        'duration_ms': duration_ms,
        'input_tokens': input_tokens,
        'cache_read_tokens': cache_read_tokens,
        'cache_write_tokens': cache_write_tokens,
        'output_tokens': output_tokens,
        'tokens': input_tokens + cache_read_tokens + cache_write_tokens + output_tokens,
    }


class TestEvalTeamHealth(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, 'teams.sqlite3')

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_empty_db_resilience_and_readonly_enforcement(self) -> None:
        conn = sqlite3.connect(self.db_path)
        _create_schema(conn)
        conn.commit()
        conn.close()

        with open(self.db_path, 'rb') as fh:
            before_sha = hashlib.sha256(fh.read()).hexdigest()
        os.chmod(self.db_path, 0o444)
        try:
            ro_conn = eval_team_health.open_readonly_db(self.db_path)
            with self.assertRaises(sqlite3.OperationalError):
                ro_conn.execute('DELETE FROM team_sessions')
            ro_conn.close()

            report = eval_team_health.run_evaluation(
                db_path=self.db_path,
                preset='tiered-dev',
                window_hours=24.0,
                baseline_hours=0.0,
                now_str='2026-12-06 12:00:00',
            )
            self.assertEqual(report['current']['counts']['turns'], 0)
            self.assertFalse(report['current']['layer3_guardrails']['sample_sufficient'])
            self.assertEqual(report['current']['layer1_pyramid']['low_risk_asset_demoted_count'], 0)
            self.assertEqual(report['current']['layer2_efficiency']['auto_review_sharded_count'], 0)
            self.assertEqual(report['current']['layer2_efficiency']['missing_review_guard_count'], 0)
            self.assertEqual(report['current']['layer2_efficiency']['coordinator_intra_turn_rotations_count'], 0)
            self.assertEqual(report['current']['layer2_efficiency']['missing_verification_guard_count'], 0)
            self.assertIsNone(report['current']['layer2_efficiency']['receipt_model_metadata_rate'])
            self.assertIsNone(report['current']['layer2_efficiency']['review_function_context_rate'])
            self.assertIsNone(report['current']['layer2_efficiency']['review_light_tier_share'])
            self.assertEqual(report['current']['layer2_efficiency']['review_warm_cache_expired_count'], 0)
            self.assertIsNone(report['current']['layer2_efficiency']['review_rereview_warm_or_light_rate'])
            self.assertEqual(report['verdict']['code'], 'insufficient_sample')
            self.assertIn('样本不足', report['verdict']['label'])
            self.assertIsNone(report['baseline'])
            md = eval_team_health.render_markdown(report)
            self.assertIn('样本不足', md)
            self.assertIn('低风险资产降阶 (`low_risk_assets`) 0 次', md)
            self.assertIn('自动分片审查 (`auto_sharded_review`) 0 次', md)
            self.assertIn('缺独立审查拦截 (`missing_independent_review_guard`) 0 次', md)
            self.assertIn('缺终端验证拦截 (`missing_terminal_verification_guard`) 0 次', md)
            self.assertIn('协调者轮换 (`coordinator_*`) 0 次 (回合内 0 次)', md)
            self.assertIn('非主控回执模型覆盖率 (`effective_model`/`model`) -', md)
            self.assertIn('| Review 函数上下文占比 (function_context) | - | - | - | 参考观测 | ⚪ |', md)
            self.assertIn('| 轻量 Review 分层占比 (light tier) | - | - | - | 参考观测 | ⚪ |', md)
            self.assertIn('| Review 热复用缓存过期次数 (cache_expired) | 0 | - | - | 参考观测 | ⚪ |', md)
            self.assertIn('| 二轮+重审热复用/轻量占比 (round>=2) | - | - | - | 参考观测 | ⚪ |', md)
        finally:
            os.chmod(self.db_path, 0o644)

        with open(self.db_path, 'rb') as fh:
            after_sha = hashlib.sha256(fh.read()).hexdigest()
        self.assertEqual(before_sha, after_sha)

    def test_pyramid_efficiency_warm_reuse_and_unit_normalization(self) -> None:
        base_ts = eval_team_health.parse_timestamp('2026-12-06 10:00:00')
        assert base_ts is not None

        conn = sqlite3.connect(self.db_path)
        _create_schema(conn)
        b = _LedgerBuilder(conn)
        b.add_session('s_tiered', 'tiered-dev', base_ts)
        b.add_session('s_other', 'daily-dev', base_ts)

        # Turn 1 (escalated): 2-2 -> 3-1 -> 1-2(code) -> 2-2(review REVISE, first_review) ->
        #   rework: 2-1(code) -> 2-2(review PASS, warm_rereview) -> 1-2(ops) -> gate(light PASS)
        t1 = base_ts
        b.add_entry('s_tiered', 'user', text='实现功能A', created_at=t1)
        b.add_entry(
            's_tiered', 'handoff', role_id='2-2',
            meta={'escalated': True, 'to_mention': '3-1'}, created_at=t1 + 30,
        )
        b.add_entry(
            's_tiered', 'role_reply', role_id='3-1',
            meta={
                'host': 'antigravity', 'action_mode': 'escalate', 'effective_effort': 'xhigh',
                'turn_metrics': _tm(duration_ms=120_000, input_tokens=40_000, cache_read_tokens=960_000, output_tokens=10_000),
            },
            created_at=t1 + 120,
        )
        b.add_entry('s_tiered', 'handoff', role_id='3-1', meta={'to_mention': '1-2'}, created_at=t1 + 125)
        b.add_entry(
            's_tiered', 'role_reply', role_id='1-2',
            meta={
                'host': 'codex', 'action_mode': 'code', 'effective_effort': 'medium',
                'changed_files': ['a.py', 'b.py'],
                'turn_metrics': _tm(duration_ms=300_000, input_tokens=25_000, cache_read_tokens=100_000, output_tokens=5_000),
            },
            created_at=t1 + 420,
        )
        b.add_entry('s_tiered', 'handoff', role_id='3-1', meta={'to_mention': '2-2'}, created_at=t1 + 425)
        # First review: REVISE, review_warm_reuse=False, uncached = 60,000
        b.add_entry(
            's_tiered', 'role_reply', role_id='2-2',
            meta={
                'host': 'antigravity', 'action_mode': 'review', 'verdict': 'REVISE',
                'review_warm_reuse': False,
                'turn_metrics': _tm(duration_ms=60_000, input_tokens=55_000, cache_read_tokens=945_000, output_tokens=5_000),
            },
            created_at=t1 + 480,
        )
        # Rework reply 1: 2-1 code (uncached = 20,000, dur = 180s), repeats 'b.py' and adds 'c.py' -> 3 unique files
        b.add_entry('s_tiered', 'handoff', role_id='3-1', meta={'to_mention': '2-1'}, created_at=t1 + 485)
        b.add_entry(
            's_tiered', 'role_reply', role_id='2-1',
            meta={
                'host': 'codex', 'action_mode': 'code', 'effective_effort': 'high',
                'changed_files': ['b.py', 'c.py'],
                'turn_metrics': _tm(duration_ms=180_000, input_tokens=15_000, cache_read_tokens=50_000, output_tokens=5_000),
            },
            created_at=t1 + 660,
        )
        # Rework reply 2: Warm re-review PASS, review_warm_reuse=True, uncached = 20,000, dur = 60s
        b.add_entry('s_tiered', 'handoff', role_id='3-1', meta={'to_mention': '2-2'}, created_at=t1 + 665)
        b.add_entry(
            's_tiered', 'role_reply', role_id='2-2',
            meta={
                'host': 'antigravity', 'action_mode': 'review', 'verdict': 'PASS',
                'review_warm_reuse': True,
                'turn_metrics': _tm(duration_ms=60_000, input_tokens=18_000, cache_read_tokens=982_000, output_tokens=2_000),
            },
            created_at=t1 + 720,
        )
        # Rework reply 3: 1-2 ops (ops_demoted_from='2-1'), uncached = 10,000, dur = 240s
        b.add_entry('s_tiered', 'handoff', role_id='3-1', meta={'to_mention': '1-2'}, created_at=t1 + 725)
        b.add_entry(
            's_tiered', 'role_reply', role_id='1-2',
            meta={
                'host': 'codex', 'action_mode': 'ops', 'ops_demoted_from': '2-1',
                'turn_metrics': _tm(duration_ms=240_000, input_tokens=8_000, cache_read_tokens=20_000, output_tokens=2_000),
            },
            created_at=t1 + 960,
        )
        b.add_entry(
            's_tiered', 'gate',
            meta={'gate_tier': 'light', 'gate_verdict': 'PASS'},
            created_at=t1 + 1200,  # wall time = 20.0m
        )

        # Turn 2 (direct 2-2 pure query that misfired gate)
        t2 = base_ts + 2000
        b.add_entry('s_tiered', 'user', text='这个问题原因是什么？', created_at=t2)
        b.add_entry(
            's_tiered', 'role_reply', role_id='2-2',
            meta={
                'host': 'antigravity', 'changed_files': [],
                'turn_metrics': _tm(duration_ms=60_000, input_tokens=9_000, cache_read_tokens=191_000, output_tokens=1_000),
            },
            created_at=t2 + 60,
        )
        b.add_entry('s_tiered', 'gate', meta={'gate_tier': 'full', 'gate_verdict': 'PASS'}, created_at=t2 + 90)

        # Turn 3 in excluded daily-dev preset (must be ignored when preset=tiered-dev)
        b.add_entry('s_other', 'user', text='other preset', created_at=t2 + 100)
        b.add_entry(
            's_other', 'role_reply', role_id='2-1',
            meta={'action_mode': 'ops', 'turn_metrics': _tm(duration_ms=999_000, input_tokens=999_000)},
            created_at=t2 + 200,
        )
        conn.commit()
        conn.close()

        report = eval_team_health.run_evaluation(
            db_path=self.db_path,
            preset='tiered-dev',
            current_start_str='2026-12-06 09:50:00',
            current_end_str='2026-12-06 11:00:00',
            baseline_hours=0.0,
        )
        c = report['current']
        l1 = c['layer1_pyramid']
        l2 = c['layer2_efficiency']
        un = c['unit_normalized']

        # High dur = 3-1(120s) + 2-2(60s) + 2-1(180s) + 2-2(60s) + 2-2(60s) = 480s
        # Low dur = 1-2(300s) + 1-2(240s) = 540s -> high_tier_duration_share = 480 / 1020
        self.assertAlmostEqual(l1['high_tier_duration_share'], 480.0 / 1020.0, places=6)
        # High uncached = 50k + 60k + 20k + 20k + 10k = 160k; Low = 30k + 10k = 40k -> 160 / 200 = 0.8
        self.assertAlmostEqual(l1['high_tier_uncached_share'], 0.8, places=6)
        self.assertAlmostEqual(l1['low_tier_code_share'], 0.5, places=6)
        self.assertAlmostEqual(l1['high_tier_ops_share'], 0.0, places=6)
        self.assertEqual(l1['ops_demoted_count'], 1)

        # Reviews: 1 REVISE (60k), 1 PASS (20k) -> revise_rate = 0.5, avg = 40k
        self.assertAlmostEqual(l2['review_revise_rate'], 0.5, places=6)
        self.assertAlmostEqual(l2['review_avg_uncached_tokens'], 40000.0, places=2)
        self.assertAlmostEqual(l2['first_review_avg_uncached_tokens'], 60000.0, places=2)
        self.assertAlmostEqual(l2['warm_rereview_avg_uncached_tokens'], 20000.0, places=2)

        # Rework (replies after REVISE in Turn 1): 2-1(20k, 180s) + 2-2(20k, 60s) + 1-2(10k, 240s) = 50k, 480s
        # Total across turns: 200k uncached, 1020s dur (Turn1=960s + Turn2=60s)
        self.assertAlmostEqual(l2['rework_token_share'], 50000.0 / 200000.0, places=6)
        self.assertAlmostEqual(l2['rework_duration_share'], 480.0 / 1020.0, places=6)

        # AG cache hit: cr = 960k+945k+982k+191k = 3,078,000; in = 40k+55k+18k+9k = 122,000; denom = 3,200,000
        self.assertAlmostEqual(l2['antigravity_cache_hit_rate'], 3078000.0 / 3200000.0, places=6)

        # Escalated turn 1: wall = 20.0m, uncached = 50k+30k+60k+20k+20k+10k = 190k, handoffs = 6
        self.assertAlmostEqual(l2['escalated_median_wall_min'], 20.0, places=4)
        self.assertAlmostEqual(l2['escalated_p90_wall_min'], 20.0, places=4)
        self.assertAlmostEqual(l2['escalated_mean_uncached_tokens'], 190000.0, places=2)
        self.assertAlmostEqual(l2['escalated_p90_handoffs'], 6.0, places=4)

        # Gate metrics: 1 light out of 2 gates; 1 pure_query_gate_misfire (Turn 2)
        self.assertAlmostEqual(l2['light_gate_hit_rate'], 0.5, places=6)
        self.assertEqual(l2['pure_query_gate_misfires'], 1)

        # Unit normalized: Turn 1 has 3 unique files (a.py, b.py, c.py), wall 20m, uncached 190k
        self.assertEqual(un['turns_with_changed_files'], 1)
        self.assertEqual(un['total_unique_changed_files'], 3)
        self.assertAlmostEqual(un['wall_min_per_changed_file_median'], 20.0 / 3.0, places=4)
        self.assertAlmostEqual(un['uncached_tokens_per_changed_file_mean'], 190000.0 / 3.0, places=2)

        # With preset='all', Turn 3 is included
        all_report = eval_team_health.run_evaluation(
            db_path=self.db_path,
            preset='all',
            current_start_str='2026-12-06 09:50:00',
            current_end_str='2026-12-06 11:00:00',
            baseline_hours=0.0,
        )
        self.assertEqual(all_report['current']['counts']['turns'], 3)
        self.assertAlmostEqual(all_report['current']['layer1_pyramid']['high_tier_ops_share'], 0.5, places=6)

    def test_quality_guardrails_baseline_regression_and_cli_formats(self) -> None:
        base_ts = eval_team_health.parse_timestamp('2026-12-05 10:00:00')
        cur_ts = eval_team_health.parse_timestamp('2026-12-06 10:00:00')
        assert base_ts is not None and cur_ts is not None

        conn = sqlite3.connect(self.db_path)
        _create_schema(conn)
        b = _LedgerBuilder(conn)
        b.add_session('s1', 'tiered-dev', cur_ts)

        # Baseline window: 2 closed delivery turns, 0 defects (next turn is a pure '是否' question!),
        # and 1 review PASS -> gate PASS (0% post_review_gate_reject_rate)
        b.add_entry('s1', 'user', text='基线任务1', created_at=base_ts)
        b.add_entry('s1', 'handoff', role_id='2-2', meta={'to_mention': '1-2'}, created_at=base_ts + 10)
        b.add_entry(
            's1', 'role_reply', role_id='1-2',
            meta={'action_mode': 'code', 'changed_files': ['x.py'], 'turn_metrics': _tm()},
            created_at=base_ts + 60,
        )
        b.add_entry(
            's1', 'role_reply', role_id='2-2',
            meta={'action_mode': 'review', 'verdict': 'PASS', 'turn_metrics': _tm()},
            created_at=base_ts + 120,
        )
        b.add_entry('s1', 'gate', meta={'gate_tier': 'full', 'gate_verdict': 'PASS'}, created_at=base_ts + 150)

        # Pure question in baseline follow-up (must NOT trigger defect signal)
        b.add_entry(
            's1', 'user',
            text='<tower-team-context>回退测试</tower-team-context>看下这个能力是否还有bug，有没有短板？',
            created_at=base_ts + 600,
        )
        b.add_entry('s1', 'handoff', role_id='2-2', meta={'to_mention': '1-2'}, created_at=base_ts + 610)
        b.add_entry(
            's1', 'role_reply', role_id='1-2',
            meta={'action_mode': 'ops', 'turn_metrics': _tm()},
            created_at=base_ts + 660,
        )
        b.add_entry('s1', 'user', text='好的，继续下一个', created_at=base_ts + 900)
        b.add_entry('s1', 'role_reply', role_id='2-2', meta={'turn_metrics': _tm()}, created_at=base_ts + 930)

        # Current window: 15 escalated turns (sample_sufficient=True), with post-review gate reject
        # and user followup defect regression!
        for idx in range(15):
            ut = cur_ts + idx * 1800
            b.add_entry('s1', 'user', text=f'当前任务{idx}', created_at=ut)
            b.add_entry('s1', 'handoff', role_id='2-2', meta={'escalated': True, 'to_mention': '3-1'}, created_at=ut + 10)
            b.add_entry(
                's1', 'role_reply', role_id='3-1',
                meta={'action_mode': 'escalate', 'turn_metrics': _tm(duration_ms=60_000, input_tokens=10_000)},
                created_at=ut + 60,
            )
            b.add_entry(
                's1', 'role_reply', role_id='1-2',
                meta={'action_mode': 'code', 'changed_files': [f'f{idx}.py'], 'turn_metrics': _tm(duration_ms=60_000, input_tokens=10_000)},
                created_at=ut + 120,
            )
            b.add_entry(
                's1', 'role_reply', role_id='2-2',
                meta={'action_mode': 'review', 'verdict': 'PASS', 'turn_metrics': _tm(duration_ms=30_000, input_tokens=10_000)},
                created_at=ut + 180,
            )
            # First 4 turns get GATE REJECT / FUSE_WARNING despite @2-2 PASS -> 4/15 = 26.7% > 15%
            g_verdict = 'FUSE_WARNING' if idx == 0 else ('REJECT' if idx < 4 else 'PASS')
            b.add_entry('s1', 'gate', meta={'gate_tier': 'full', 'gate_verdict': g_verdict}, created_at=ut + 240)
            # Followup user message has defect signal for first 3 turns (3/15 = 20% vs 0% baseline)
            if idx < 3:
                b.add_entry('s1', 'user', text='刚才这个改动不生效，还是不行，报错了', created_at=ut + 400)
                b.add_entry('s1', 'role_reply', role_id='2-2', meta={'turn_metrics': _tm()}, created_at=ut + 460)

        conn.commit()
        conn.close()

        # Verify CLI --format json and --format markdown
        out_json = io.StringIO()
        with contextlib.redirect_stdout(out_json):
            rc = eval_team_health.main([
                '--db', self.db_path,
                '--preset', 'tiered-dev',
                '--current-start', '2026-12-06 09:50:00',
                '--current-end', '2026-12-06 20:00:00',
                '--baseline-start', '2026-12-05 09:50:00',
                '--baseline-end', '2026-12-05 20:00:00',
                '--format', 'json',
            ])
        self.assertEqual(rc, 0)
        parsed = json.loads(out_json.getvalue())
        self.assertTrue(parsed['current']['layer3_guardrails']['sample_sufficient'])
        self.assertAlmostEqual(parsed['baseline']['layer3_guardrails']['user_followup_defect_rate'], 0.0)
        self.assertAlmostEqual(parsed['current']['layer3_guardrails']['post_review_gate_reject_rate'], 4.0 / 15.0, places=6)
        self.assertAlmostEqual(parsed['current']['layer3_guardrails']['user_followup_defect_rate'], 3.0 / 15.0, places=6)
        self.assertEqual(parsed['grades']['post_review_gate_reject_rate'], '🔴')
        self.assertEqual(parsed['grades']['user_followup_defect_rate'], '🔴')
        self.assertEqual(parsed['verdict']['code'], 'guardrail_alert')
        self.assertIn('质量红线告警', parsed['verdict']['label'])

        out_md = io.StringIO()
        with contextlib.redirect_stdout(out_md):
            rc_md = eval_team_health.main([
                '--db', self.db_path,
                '--preset', 'tiered-dev',
                '--current-start', '2026-12-06 09:50:00',
                '--current-end', '2026-12-06 20:00:00',
                '--baseline-start', '2026-12-05 09:50:00',
                '--baseline-end', '2026-12-05 20:00:00',
                '--format', 'markdown',
            ])
        self.assertEqual(rc_md, 0)
        md = out_md.getvalue()
        self.assertIn('质量红线告警', md)
        self.assertIn('Layer 1 — 正金字塔结构健康度', md)
        self.assertIn('Layer 2 — 效率与四支柱指标', md)
        self.assertIn('Layer 3 — 质量防放水红线', md)
        self.assertIn('单位产出归一化', md)

    def test_passed_and_convergence_verdicts_and_effort_fallback(self) -> None:
        cur_ts = eval_team_health.parse_timestamp('2026-12-06 10:00:00')
        assert cur_ts is not None

        conn = sqlite3.connect(self.db_path)
        _create_schema(conn)
        b = _LedgerBuilder(conn)
        b.add_session('s_ok', 'tiered-dev', cur_ts)

        # Build 15 healthy escalated turns meeting all targets:
        # Custom role 'custom-lead' with effective_effort='high' -> high tier
        # '1-2' with code (60% duration share, low uncached) -> meets all Layer 1/2/3 targets!
        for idx in range(15):
            ut = cur_ts + idx * 1200
            b.add_entry('s_ok', 'user', text=f'正常任务{idx}', created_at=ut)
            b.add_entry('s_ok', 'handoff', role_id='2-2', meta={'escalated': True, 'to_mention': '3-1'}, created_at=ut + 5)
            b.add_entry(
                's_ok', 'role_reply', role_id='custom-lead',
                meta={
                    'host': 'antigravity', 'effective_effort': 'high',
                    'turn_metrics': _tm(duration_ms=100_000, input_tokens=20_000, cache_read_tokens=980_000, output_tokens=5_000),
                },
                created_at=ut + 100,
            )
            b.add_entry('s_ok', 'handoff', role_id='3-1', meta={'to_mention': '1-2'}, created_at=ut + 105)
            b.add_entry(
                's_ok', 'role_reply', role_id='1-2',
                meta={
                    'host': 'antigravity', 'action_mode': 'code', 'changed_files': [f'ok_{idx}.py'],
                    'turn_metrics': _tm(duration_ms=200_000, input_tokens=30_000, cache_read_tokens=970_000, output_tokens=5_000),
                },
                created_at=ut + 300,
            )
            b.add_entry(
                's_ok', 'role_reply', role_id='1-2',
                meta={
                    'host': 'antigravity', 'action_mode': 'ops',
                    'turn_metrics': _tm(duration_ms=100_000, input_tokens=10_000, cache_read_tokens=490_000, output_tokens=2_000),
                },
                created_at=ut + 400,
            )
            b.add_entry(
                's_ok', 'role_reply', role_id='2-2',
                meta={
                    'host': 'antigravity', 'action_mode': 'review', 'verdict': 'PASS', 'review_warm_reuse': False,
                    'turn_metrics': _tm(duration_ms=30_000, input_tokens=15_000, cache_read_tokens=985_000, output_tokens=5_000),
                },
                created_at=ut + 430,
            )
            b.add_entry('s_ok', 'gate', meta={'gate_tier': 'full', 'gate_verdict': 'PASS'}, created_at=ut + 480)

        conn.commit()
        conn.close()

        report = eval_team_health.run_evaluation(
            db_path=self.db_path,
            preset='tiered-dev',
            current_start_str='2026-12-06 09:50:00',
            current_end_str='2026-12-06 18:00:00',
            baseline_hours=0.0,
        )
        self.assertEqual(report['verdict']['code'], 'passed')
        self.assertEqual(report['verdict']['label'], '🟢 达标通过')

    def test_gate_reject_rework_and_convergence_verdict(self) -> None:
        cur_ts = eval_team_health.parse_timestamp('2026-12-06 10:00:00')
        assert cur_ts is not None

        conn = sqlite3.connect(self.db_path)
        _create_schema(conn)
        b = _LedgerBuilder(conn)
        b.add_session('s_conv', 'tiered-dev', cur_ts)

        for idx in range(15):
            ut = cur_ts + idx * 1200
            b.add_entry('s_conv', 'user', text=f'收敛任务{idx}', created_at=ut)
            b.add_entry('s_conv', 'handoff', role_id='2-2', meta={'escalated': True, 'to_mention': '3-1'}, created_at=ut + 5)
            # High-tier 3-1 + 2-1 dominate duration/tokens -> Layer 1 triggers red, Layer 3 stays green
            b.add_entry(
                's_conv', 'role_reply', role_id='3-1',
                meta={
                    'host': 'antigravity', 'action_mode': 'escalate',
                    'turn_metrics': _tm(duration_ms=100_000, input_tokens=40_000, cache_read_tokens=960_000, output_tokens=10_000),
                },
                created_at=ut + 100,
            )
            b.add_entry(
                's_conv', 'role_reply', role_id='2-1',
                meta={
                    'host': 'codex', 'action_mode': 'code', 'changed_files': [f'c_{idx}.py'],
                    'turn_metrics': _tm(duration_ms=100_000, input_tokens=40_000, output_tokens=10_000),
                },
                created_at=ut + 200,
            )
            if idx == 0:
                # Gate REJECT triggers rework on subsequent reply
                b.add_entry('s_conv', 'gate', meta={'gate_tier': 'full', 'gate_verdict': 'REJECT'}, created_at=ut + 250)
                b.add_entry(
                    's_conv', 'role_reply', role_id='2-1',
                    meta={
                        'host': 'codex', 'action_mode': 'code',
                        'turn_metrics': _tm(duration_ms=200_000, input_tokens=80_000, output_tokens=20_000),
                    },
                    created_at=ut + 450,
                )
            b.add_entry('s_conv', 'gate', meta={'gate_tier': 'full', 'gate_verdict': 'PASS'}, created_at=ut + 500)

        conn.commit()
        conn.close()

        report = eval_team_health.run_evaluation(
            db_path=self.db_path,
            preset='tiered-dev',
            current_start_str='2026-12-06 09:50:00',
            current_end_str='2026-12-06 18:00:00',
            baseline_hours=0.0,
        )
        self.assertGreater(report['current']['layer2_efficiency']['rework_token_share'], 0.0)
        self.assertGreater(report['current']['layer2_efficiency']['rework_duration_share'], 0.0)
        self.assertEqual(report['verdict']['code'], 'needs_convergence')
        self.assertIn('结构/效率待收敛', report['verdict']['label'])

    def test_human_wait_ms_explicit_stripping_new_ledger(self) -> None:
        base_ts = eval_team_health.parse_timestamp('2026-12-06 10:00:00')
        assert base_ts is not None

        metrics = eval_team_health.extract_reply_metrics({
            'turn_metrics': {'duration_ms': 60_000, 'human_wait_ms': 600_000, 'raw_duration_ms': 660_000, 'tokens': 1500}
        })
        self.assertEqual(metrics['duration_ms'], 60_000.0)
        self.assertEqual(metrics['human_wait_ms'], 600_000.0)
        self.assertEqual(metrics['raw_duration_ms'], 660_000.0)

        conn = sqlite3.connect(self.db_path)
        _create_schema(conn)
        b = _LedgerBuilder(conn)
        b.add_session('s_hw_new', 'tiered-dev', base_ts)
        b.add_entry('s_hw_new', 'user', text='需要人工确认的新版账本任务', created_at=base_ts)
        b.add_entry('s_hw_new', 'handoff', role_id='2-2', meta={'escalated': True, 'to_mention': '3-1'}, created_at=base_ts + 10)
        b.add_entry('s_hw_new', 'user_confirmation', role_id='3-1', text='同意方案', created_at=base_ts + 610)
        tm_3_1 = _tm(duration_ms=60_000, input_tokens=10_000, output_tokens=2_000)
        tm_3_1['human_wait_ms'] = 600_000
        tm_3_1['raw_duration_ms'] = 660_000
        b.add_entry(
            's_hw_new', 'role_reply', role_id='3-1',
            meta={'action_mode': 'escalate', 'turn_metrics': tm_3_1},
            created_at=base_ts + 660,
        )
        b.add_entry(
            's_hw_new', 'role_reply', role_id='1-2',
            meta={
                'action_mode': 'code',
                'changed_files': ['a.py'],
                'turn_metrics': _tm(duration_ms=240_000, input_tokens=10_000, output_tokens=2_000),
            },
            created_at=base_ts + 900,
        )
        b.add_entry('s_hw_new', 'gate', meta={'gate_tier': 'light', 'gate_verdict': 'PASS'}, created_at=base_ts + 900)
        conn.commit()
        conn.close()

        report = eval_team_health.run_evaluation(
            db_path=self.db_path,
            preset='tiered-dev',
            current_start_str='2026-12-06 09:50:00',
            current_end_str='2026-12-06 11:00:00',
            baseline_hours=0.0,
        )
        cur = report['current']
        # Raw wall = 900s (15.0m), explicit human_wait_ms = 600s (10.0m) -> net wall = 5.0m
        self.assertAlmostEqual(cur['meta']['human_wait_min'], 10.0, places=4)
        self.assertEqual(cur['meta']['human_wait_turns'], 1)
        self.assertAlmostEqual(cur['layer2_efficiency']['escalated_median_wall_min'], 5.0, places=4)
        self.assertAlmostEqual(cur['unit_normalized']['wall_min_per_changed_file_median'], 5.0, places=4)
        # duration_ms in new ledger is already net: 60s / (60s + 240s) = 0.2
        self.assertAlmostEqual(cur['layer1_pyramid']['high_tier_duration_share'], 0.2, places=6)
        md = eval_team_health.render_markdown(report)
        self.assertIn('人工等待 10.0m', md)

    def test_legacy_user_confirmation_gap_backfill_deduction(self) -> None:
        base_ts = eval_team_health.parse_timestamp('2026-12-06 10:00:00')
        assert base_ts is not None

        conn = sqlite3.connect(self.db_path)
        _create_schema(conn)
        b = _LedgerBuilder(conn)
        b.add_session('s_hw_legacy', 'tiered-dev', base_ts)

        # Turn 1: role_reply duration_ms (660s) >= gap_ms (600s) * 0.7 -> deduct 600s -> net 60s
        b.add_entry('s_hw_legacy', 'user', text='旧版账本人工确认任务1', created_at=base_ts)
        b.add_entry('s_hw_legacy', 'handoff', role_id='2-2', meta={'escalated': True, 'to_mention': '3-1'}, created_at=base_ts + 10)
        b.add_entry('s_hw_legacy', 'user_confirmation', role_id='3-1', text='确认继续', created_at=base_ts + 610)
        b.add_entry(
            's_hw_legacy', 'role_reply', role_id='3-1',
            meta={'action_mode': 'escalate', 'turn_metrics': _tm(duration_ms=660_000)},
            created_at=base_ts + 670,
        )
        b.add_entry(
            's_hw_legacy', 'role_reply', role_id='1-2',
            meta={'action_mode': 'code', 'changed_files': ['legacy.py'], 'turn_metrics': _tm(duration_ms=240_000)},
            created_at=base_ts + 910,
        )
        b.add_entry('s_hw_legacy', 'gate', meta={'gate_tier': 'full', 'gate_verdict': 'PASS'}, created_at=base_ts + 910)

        # Turn 2: role_reply duration_ms (120s) < gap_ms (600s) * 0.7 -> keep 120s net dur, still deduct 10.0m from wall_min
        t2 = base_ts + 2000
        b.add_entry('s_hw_legacy', 'user', text='旧版账本人工确认任务2', created_at=t2)
        b.add_entry('s_hw_legacy', 'handoff', role_id='2-2', meta={'escalated': True, 'to_mention': '3-1'}, created_at=t2 + 10)
        b.add_entry('s_hw_legacy', 'user_confirmation', role_id='3-1', text='确认豁免', created_at=t2 + 610)
        b.add_entry(
            's_hw_legacy', 'role_reply', role_id='3-1',
            meta={'action_mode': 'escalate', 'turn_metrics': _tm(duration_ms=120_000)},
            created_at=t2 + 730,
        )
        b.add_entry(
            's_hw_legacy', 'role_reply', role_id='1-2',
            meta={'action_mode': 'ops', 'turn_metrics': _tm(duration_ms=180_000)},
            created_at=t2 + 910,
        )
        conn.commit()
        conn.close()

        report = eval_team_health.run_evaluation(
            db_path=self.db_path,
            preset='tiered-dev',
            current_start_str='2026-12-06 09:50:00',
            current_end_str='2026-12-06 11:30:00',
            baseline_hours=0.0,
        )
        cur = report['current']
        # Both turns waited 10.0m (600s) -> total 20.0m across 2 turns
        self.assertAlmostEqual(cur['meta']['human_wait_min'], 20.0, places=4)
        self.assertEqual(cur['meta']['human_wait_turns'], 2)
        # Turn 1 raw wall = 910s (15.1667m) -> net 310s (5.1667m)
        # Turn 2 raw wall = 910s (15.1667m) -> net 310s (5.1667m)
        self.assertAlmostEqual(cur['layer2_efficiency']['escalated_median_wall_min'], 310.0 / 60.0, places=4)
        # Net high_dur = 60s + 120s = 180s; low_dur = 240s + 180s = 420s -> 180 / 600 = 0.30 (vs raw 780 / 1200 = 0.65)
        self.assertAlmostEqual(cur['layer1_pyramid']['high_tier_duration_share'], 180.0 / 600.0, places=6)
        md = eval_team_health.render_markdown(report)
        self.assertIn('人工等待 20.0m', md)

    def test_review_cold_warm_split_and_governance_counters(self) -> None:
        base_ts = eval_team_health.parse_timestamp('2026-12-06 10:00:00')
        assert base_ts is not None

        conn = sqlite3.connect(self.db_path)
        _create_schema(conn)
        b = _LedgerBuilder(conn)
        b.add_session('s_gov', 'tiered-dev', base_ts)

        # Turn 1: coordinator rotation (coordinator_cold_cache_expired) + code demotion +
        # cold review (review_warm_reuse omitted) + non-coordinator rotation (must NOT count) +
        # warm re-review round 2 REVISE + cold review (review_warm_reuse=None) round 3 PASS
        t1 = base_ts
        b.add_entry('s_gov', 'user', text='治理指标与冷热审测试1', created_at=t1)
        b.add_entry(
            's_gov', 'role_reply', role_id='3-1',
            meta={
                'action_mode': 'escalate',
                'session_rotated': True,
                'rotation_reason': 'coordinator_cold_cache_expired',
                'turn_metrics': _tm(duration_ms=30_000, input_tokens=10_000, output_tokens=2_000),
            },
            created_at=t1 + 30,
        )
        # False-positive guard: coordinator_ reason with session_rotated=False must NOT count
        b.add_entry(
            's_gov', 'role_reply', role_id='3-1',
            meta={
                'action_mode': 'escalate',
                'session_rotated': False,
                'rotation_reason': 'coordinator_cold_cache_expired',
                'turn_metrics': _tm(duration_ms=10_000, input_tokens=2_000, output_tokens=500),
            },
            created_at=t1 + 40,
        )
        # Non-coordinator rotation must NOT increment coordinator_rotations_count
        b.add_entry(
            's_gov', 'role_reply', role_id='1-2',
            meta={
                'action_mode': 'code',
                'code_demoted_from': '2-1',
                'session_rotated': True,
                'rotation_reason': 'intra_turn_high_context',
                'changed_files': ['gov.py'],
                'turn_metrics': _tm(duration_ms=60_000, input_tokens=15_000, output_tokens=5_000),
            },
            created_at=t1 + 100,
        )
        # Cold review #1: review_warm_reuse omitted, review_round=1, REVISE (uncached = 80,000; round 1 must NOT count as round>=2)
        b.add_entry(
            's_gov', 'role_reply', role_id='2-2',
            meta={
                'action_mode': 'review',
                'verdict': 'REVISE',
                'review_round': 1,
                'turn_metrics': _tm(duration_ms=40_000, input_tokens=75_000, output_tokens=5_000),
            },
            created_at=t1 + 140,
        )
        # Warm re-review: review_warm_reuse=True, review_round=2, REVISE (uncached = 30,000; MUST count as round>=2 REVISE)
        b.add_entry(
            's_gov', 'role_reply', role_id='1-2',
            meta={
                'action_mode': 'review',
                'verdict': 'REVISE',
                'review_warm_reuse': True,
                'review_routed_from': '2-2',
                'review_round': 2,
                'turn_metrics': _tm(duration_ms=30_000, input_tokens=27_000, output_tokens=3_000),
            },
            created_at=t1 + 170,
        )
        # Cold review #2: review_warm_reuse=None, review_round=3, PASS (uncached = 60,000; PASS must NOT count as round>=2 REVISE)
        b.add_entry(
            's_gov', 'role_reply', role_id='2-2',
            meta={
                'action_mode': 'review',
                'verdict': 'PASS',
                'review_warm_reuse': None,
                'review_round': 3,
                'turn_metrics': _tm(duration_ms=35_000, input_tokens=55_000, output_tokens=5_000),
            },
            created_at=t1 + 205,
        )
        # Cold review #3: review_warm_reuse=False, review_round=2, REVISE (uncached = 100,000; MUST count as round>=2 REVISE)
        b.add_entry(
            's_gov', 'role_reply', role_id='1-2',
            meta={
                'action_mode': 'review',
                'verdict': 'REVISE',
                'review_warm_reuse': False,
                'review_routed_from': '2-2',
                'review_round': 2,
                'turn_metrics': _tm(duration_ms=45_000, input_tokens=95_000, output_tokens=5_000),
            },
            created_at=t1 + 250,
        )
        b.add_entry('s_gov', 'gate', meta={'gate_tier': 'full', 'gate_verdict': 'PASS'}, created_at=t1 + 280)
        conn.commit()
        conn.close()

        report = eval_team_health.run_evaluation(
            db_path=self.db_path,
            preset='tiered-dev',
            current_start_str='2026-12-06 09:50:00',
            current_end_str='2026-12-06 11:00:00',
            baseline_hours=0.0,
        )
        cur = report['current']
        cnt = cur['counts']
        l1 = cur['layer1_pyramid']
        l2 = cur['layer2_efficiency']

        # Cold reviews: omitted (80k) + None (60k) + False (100k) = 3 reviews, mean = 80,000
        # Warm re-reviews: True (30k) = 1 review, mean = 30,000
        self.assertEqual(cnt['reviews'], 4)
        self.assertEqual(cnt['first_reviews'], 3)
        self.assertEqual(cnt['warm_rereviews'], 1)
        self.assertAlmostEqual(l2['first_review_avg_uncached_tokens'], 80_000.0, places=2)
        self.assertAlmostEqual(l2['warm_rereview_avg_uncached_tokens'], 30_000.0, places=2)

        # Governance counters in JSON
        self.assertEqual(l1['ops_demoted_count'], 0)
        self.assertEqual(l1['code_demoted_from_count'], 1)
        self.assertEqual(l1['review_routed_from_count'], 2)
        self.assertEqual(l2['coordinator_rotations_count'], 1)
        self.assertEqual(l2['review_round_ge2_revise_count'], 2)

        # Markdown output surfaces cold/warm split and all new governance counters
        md = eval_team_health.render_markdown(report)
        self.assertIn('首次冷审均值 `80,000` (3 次) vs 热复用重审均值 `30,000` (1 次)', md)
        self.assertIn('编码降阶 (`code_demoted_from`) 1 次', md)
        self.assertIn('Review 分流 (`review_routed_from`) 2 次', md)
        self.assertIn('协调者轮换 (`coordinator_*`) 1 次', md)
        self.assertIn('第 2+ 轮 Review 仍 REVISE (`review_round>=2`) 2 次', md)

    def test_first_principles_telemetry_counters_and_edges(self) -> None:
        base_ts = eval_team_health.parse_timestamp('2026-12-06 10:00:00')
        assert base_ts is not None

        conn = sqlite3.connect(self.db_path)
        _create_schema(conn)
        b = _LedgerBuilder(conn)
        b.add_session('s_fp', 'tiered-dev', base_ts)

        # Out-of-window turn (must be excluded from all counters)
        t_old = base_ts - 7200
        b.add_entry('s_fp', 'user', text='窗口外旧任务', created_at=t_old)
        b.add_entry(
            's_fp', 'system', role_id='3-1', text='old guard',
            meta={'missing_independent_review_guard': True}, created_at=t_old + 10,
        )
        b.add_entry(
            's_fp', 'handoff', role_id='3-1',
            meta={'code_demoted_from': '2-1', 'code_demote_reason': 'low_risk_assets'}, created_at=t_old + 20,
        )

        # Turn 1: coordinator-only edge case check via separate window later; here full mix
        t1 = base_ts
        b.add_entry('s_fp', 'user', text='第一性原理遥测测试', created_at=t1)
        # Coordinator replies (must be excluded from receipt_model_metadata_rate)
        b.add_entry(
            's_fp', 'role_reply', role_id='2-2',
            meta={'is_coordinator': True, 'model': '', 'turn_metrics': _tm(duration_ms=10_000)},
            created_at=t1 + 10,
        )
        b.add_entry(
            's_fp', 'role_reply', role_id='3-1',
            meta={'action_mode': 'escalate', 'effective_model': 'gemini-4-neon-xhigh', 'turn_metrics': _tm(duration_ms=20_000)},
            created_at=t1 + 20,
        )

        # Paired handoff for Non-coord #1 must NOT double-count low_risk_asset_demoted_count
        b.add_entry(
            's_fp', 'handoff', role_id='3-1',
            meta={'to_mention': '1-2', 'code_demoted_from': '2-1', 'code_demote_reason': 'low_risk_assets'},
            created_at=t1 + 25,
        )
        # Handoff false-positive guard: empty code_demoted_from must NOT count
        b.add_entry(
            's_fp', 'handoff', role_id='3-1',
            meta={'to_mention': '1-2', 'code_demoted_from': '', 'code_demote_reason': 'low_risk_assets'},
            created_at=t1 + 26,
        )

        # Non-coord #1: code with low_risk_assets demotion + effective_model (auto_sharded_review on code must NOT count)
        b.add_entry(
            's_fp', 'role_reply', role_id='1-2',
            meta={
                'is_coordinator': False,
                'action_mode': 'code',
                'code_demoted_from': '2-1',
                'code_demote_reason': 'low_risk_assets',
                'auto_sharded_review': True,
                'effective_model': 'gpt-5',
                'changed_files': ['README.md'],
                'turn_metrics': _tm(duration_ms=30_000),
            },
            created_at=t1 + 50,
        )
        # Non-coord #2: code with different demote reason + no model metadata
        b.add_entry(
            's_fp', 'role_reply', role_id='1-2',
            meta={
                'is_coordinator': False,
                'action_mode': 'code',
                'code_demoted_from': '2-1',
                'code_demote_reason': 'simple_fix',
                'effective_model': '   ',
                'model': '',
                'turn_metrics': _tm(duration_ms=25_000),
            },
            created_at=t1 + 80,
        )

        # System entries for missing_independent_review_guard
        b.add_entry(
            's_fp', 'system', role_id='3-1', text='guard fired #1',
            meta={'missing_independent_review_guard': True}, created_at=t1 + 90,
        )
        b.add_entry(
            's_fp', 'system', role_id='3-1', text='guard false',
            meta={'missing_independent_review_guard': False}, created_at=t1 + 92,
        )
        b.add_entry(
            's_fp', 'system', role_id='3-1', text='guard fired #2',
            meta={'missing_independent_review_guard': 1}, created_at=t1 + 95,
        )
        # False-positive guard: non-system entry with missing_independent_review_guard must NOT count
        b.add_entry(
            's_fp', 'handoff', role_id='3-1',
            meta={'to_mention': '2-2', 'missing_independent_review_guard': True}, created_at=t1 + 96,
        )

        # Non-coord #3: review reply (action_mode='review') with auto_sharded_review=True and model='gemini-2.5-pro'
        b.add_entry(
            's_fp', 'role_reply', role_id='2-2',
            meta={
                'is_coordinator': False,
                'action_mode': 'review',
                'verdict': 'PASS',
                'auto_sharded_review': True,
                'model': 'gemini-2.5-pro',
                'turn_metrics': _tm(duration_ms=20_000),
            },
            created_at=t1 + 120,
        )
        # Non-coord #4: review reply (verdict='REVISE', no action_mode) with auto_sharded_review=True and no model
        b.add_entry(
            's_fp', 'role_reply', role_id='1-2',
            meta={
                'verdict': 'REVISE',
                'auto_sharded_review': True,
                'turn_metrics': _tm(duration_ms=15_000),
            },
            created_at=t1 + 135,
        )
        # Non-coord #5: review reply with auto_sharded_review=False and effective_model='claude-sonnet-4'
        b.add_entry(
            's_fp', 'role_reply', role_id='2-2',
            meta={
                'action_mode': 'review',
                'verdict': 'PASS',
                'auto_sharded_review': False,
                'effective_model': 'claude-sonnet-4',
                'turn_metrics': _tm(duration_ms=15_000),
            },
            created_at=t1 + 150,
        )

        # Turn 2 in separate later sub-window containing ONLY coordinator replies (rate must be None)
        t2 = base_ts + 3600
        b.add_entry('s_fp', 'user', text='仅主控对话', created_at=t2)
        b.add_entry(
            's_fp', 'role_reply', role_id='2-2',
            meta={'is_coordinator': True, 'model': 'gemini-4-neon-high', 'turn_metrics': _tm(duration_ms=10_000)},
            created_at=t2 + 10,
        )

        conn.commit()
        conn.close()

        # Evaluate Turn 1 window via CLI --format json and --format markdown
        out_json = io.StringIO()
        with contextlib.redirect_stdout(out_json):
            rc = eval_team_health.main([
                '--db', self.db_path,
                '--preset', 'tiered-dev',
                '--current-start', '2026-12-06 09:55:00',
                '--current-end', '2026-12-06 10:30:00',
                '--baseline-hours', '0',
                '--format', 'json',
            ])
        self.assertEqual(rc, 0)
        parsed = json.loads(out_json.getvalue())
        l1 = parsed['current']['layer1_pyramid']
        l2 = parsed['current']['layer2_efficiency']

        # code_demoted_from_count counts role_reply entries (2); low_risk_asset_demoted_count counts
        # only role_reply (1) without double-counting the paired handoff entry
        self.assertEqual(l1['code_demoted_from_count'], 2)
        self.assertEqual(l1['low_risk_asset_demoted_count'], 1)

        # auto_review_sharded_count: 2 review replies (action_mode='review' + verdict='REVISE'); code reply ignored
        self.assertEqual(l2['auto_review_sharded_count'], 2)
        # missing_review_guard_count: 2 system entries (True and 1); False, handoff, and out-of-window ignored
        self.assertEqual(l2['missing_review_guard_count'], 2)
        # receipt_model_metadata_rate: 5 non-coord replies (#1,#3,#5 have model; #2,#4 missing) -> 3/5 = 0.6
        self.assertAlmostEqual(l2['receipt_model_metadata_rate'], 0.6, places=6)

        out_md = io.StringIO()
        with contextlib.redirect_stdout(out_md):
            rc_md = eval_team_health.main([
                '--db', self.db_path,
                '--preset', 'tiered-dev',
                '--current-start', '2026-12-06 09:55:00',
                '--current-end', '2026-12-06 10:30:00',
                '--baseline-hours', '0',
                '--format', 'markdown',
            ])
        self.assertEqual(rc_md, 0)
        md = out_md.getvalue()
        self.assertIn('编码降阶 (`code_demoted_from`) 2 次 | 低风险资产降阶 (`low_risk_assets`) 1 次', md)
        self.assertIn('自动分片审查 (`auto_sharded_review`) 2 次', md)
        self.assertIn('缺独立审查拦截 (`missing_independent_review_guard`) 2 次', md)
        self.assertIn('非主控回执模型覆盖率 (`effective_model`/`model`) 60.0%', md)

        # Coordinator-only window -> receipt_model_metadata_rate must be None (not 0.0)
        coord_only = eval_team_health.run_evaluation(
            db_path=self.db_path,
            preset='tiered-dev',
            current_start_str='2026-12-06 10:50:00',
            current_end_str='2026-12-06 11:10:00',
            baseline_hours=0.0,
        )
        self.assertIsNone(coord_only['current']['layer2_efficiency']['receipt_model_metadata_rate'])
        coord_md = eval_team_health.render_markdown(coord_only)
        self.assertIn('非主控回执模型覆盖率 (`effective_model`/`model`) -', coord_md)

    def test_review_optimization_telemetry_metrics_and_edges(self) -> None:
        base_ts = eval_team_health.parse_timestamp('2026-12-05 10:00:00')
        cur_ts = eval_team_health.parse_timestamp('2026-12-06 10:00:00')
        assert base_ts is not None and cur_ts is not None

        conn = sqlite3.connect(self.db_path)
        _create_schema(conn)
        b = _LedgerBuilder(conn)
        b.add_session('s_rev', 'tiered-dev', cur_ts)

        # Baseline window: 1 round-1 review only -> review_rereview_warm_or_light_rate must be None
        b.add_entry('s_rev', 'user', text='基线仅一轮审查', created_at=base_ts)
        b.add_entry(
            's_rev', 'role_reply', role_id='2-2',
            meta={
                'action_mode': 'review', 'verdict': 'PASS', 'review_round': 1,
                'review_diff_mode': 'full_diff', 'review_tier': 'light',
                'turn_metrics': _tm(duration_ms=20_000),
            },
            created_at=base_ts + 30,
        )

        # Current window: paired handoff/code/system distractors must NOT be counted or double-counted
        b.add_entry('s_rev', 'user', text='审查优化遥测测试', created_at=cur_ts)
        b.add_entry(
            's_rev', 'handoff', role_id='3-1',
            meta={
                'to_mention': '2-2',
                'review_diff_mode': 'function_context',
                'review_tier': 'light',
                'review_warm_skipped_reason': 'cache_expired',
                'review_warm_reuse': True,
                'review_round': 2,
            },
            created_at=cur_ts + 5,
        )
        b.add_entry(
            's_rev', 'role_reply', role_id='1-2',
            meta={
                'action_mode': 'code',
                'review_diff_mode': 'function_context',
                'review_tier': 'light',
                'review_warm_skipped_reason': 'cache_expired',
                'review_warm_reuse': True,
                'review_round': 2,
                'changed_files': ['r.py'],
                'turn_metrics': _tm(duration_ms=30_000),
            },
            created_at=cur_ts + 20,
        )
        b.add_entry(
            's_rev', 'system', role_id='3-1', text='ignored system entry',
            meta={
                'review_diff_mode': 'function_context',
                'review_tier': 'light',
                'review_warm_skipped_reason': 'cache_expired',
                'review_round': 2,
            },
            created_at=cur_ts + 25,
        )

        # Review #1 (round 1): function_context, full tier (NOT round>=2)
        b.add_entry(
            's_rev', 'role_reply', role_id='2-2',
            meta={
                'action_mode': 'review', 'verdict': 'REVISE', 'review_round': 1,
                'review_diff_mode': 'function_context', 'review_tier': 'full',
                'review_warm_reuse': False,
                'turn_metrics': _tm(duration_ms=25_000),
            },
            created_at=cur_ts + 50,
        )
        # Paired handoff for Review #2 must NOT double-count
        b.add_entry(
            's_rev', 'handoff', role_id='3-1',
            meta={
                'to_mention': '2-2', 'review_round': 2,
                'review_diff_mode': 'function_context', 'review_warm_reuse': True,
            },
            created_at=cur_ts + 60,
        )
        # Review #2 (round 2): function_context, full tier, warm_reuse=True -> counts in round>=2 numerator
        b.add_entry(
            's_rev', 'role_reply', role_id='2-2',
            meta={
                'action_mode': 'review', 'verdict': 'REVISE', 'review_round': 2,
                'review_diff_mode': 'function_context', 'review_tier': 'full',
                'review_warm_reuse': True,
                'turn_metrics': _tm(duration_ms=15_000),
            },
            created_at=cur_ts + 80,
        )
        # Review #3 (round 2): full_diff, full tier, warm_reuse=False, cache_expired -> counts in expired & round>=2 numerator
        b.add_entry(
            's_rev', 'role_reply', role_id='2-2',
            meta={
                'action_mode': 'review', 'verdict': 'REVISE', 'review_round': 2,
                'review_diff_mode': 'full_diff', 'review_tier': 'full',
                'review_warm_reuse': False, 'review_warm_skipped_reason': 'cache_expired',
                'turn_metrics': _tm(duration_ms=20_000),
            },
            created_at=cur_ts + 100,
        )
        # Review #4 (round 3): function_context, light tier, warm_reuse=False -> counts in light_tier & round>=2 numerator
        b.add_entry(
            's_rev', 'role_reply', role_id='1-2',
            meta={
                'action_mode': 'review', 'verdict': 'REVISE', 'review_round': 3,
                'review_diff_mode': 'function_context', 'review_tier': 'light',
                'review_warm_reuse': False,
                'turn_metrics': _tm(duration_ms=10_000),
            },
            created_at=cur_ts + 120,
        )
        # Review #5 (round 2, verdict-only PASS): full_diff, full tier, cold -> counts in round>=2 denominator only
        b.add_entry(
            's_rev', 'role_reply', role_id='2-2',
            meta={
                'verdict': 'PASS', 'review_round': '2',
                'review_diff_mode': 'full_diff', 'review_tier': 'full',
                'review_warm_reuse': False,
                'turn_metrics': _tm(duration_ms=15_000),
            },
            created_at=cur_ts + 140,
        )
        conn.commit()
        conn.close()

        out_json = io.StringIO()
        with contextlib.redirect_stdout(out_json):
            rc = eval_team_health.main([
                '--db', self.db_path,
                '--preset', 'tiered-dev',
                '--current-start', '2026-12-06 09:50:00',
                '--current-end', '2026-12-06 11:00:00',
                '--baseline-start', '2026-12-05 09:50:00',
                '--baseline-end', '2026-12-05 11:00:00',
                '--format', 'json',
            ])
        self.assertEqual(rc, 0)
        parsed = json.loads(out_json.getvalue())
        cur_l2 = parsed['current']['layer2_efficiency']
        base_l2 = parsed['baseline']['layer2_efficiency']
        comp = parsed['comparison']
        grades = parsed['grades']

        # Baseline: 1 review (full_diff, light, round=1)
        self.assertAlmostEqual(base_l2['review_function_context_rate'], 0.0, places=6)
        self.assertAlmostEqual(base_l2['review_light_tier_share'], 1.0, places=6)
        self.assertEqual(base_l2['review_warm_cache_expired_count'], 0)
        self.assertIsNone(base_l2['review_rereview_warm_or_light_rate'])

        # Current: 5 reviews (#1..#5), 4 with round>=2 (#2..#5)
        self.assertEqual(parsed['current']['counts']['reviews'], 5)
        self.assertAlmostEqual(cur_l2['review_function_context_rate'], 3.0 / 5.0, places=6)
        self.assertAlmostEqual(cur_l2['review_light_tier_share'], 1.0 / 5.0, places=6)
        self.assertEqual(cur_l2['review_warm_cache_expired_count'], 1)
        self.assertAlmostEqual(cur_l2['review_rereview_warm_or_light_rate'], 3.0 / 4.0, places=6)

        for key, fmt in (
            ('review_function_context_rate', 'pct'),
            ('review_light_tier_share', 'pct'),
            ('review_warm_cache_expired_count', 'int'),
            ('review_rereview_warm_or_light_rate', 'pct'),
        ):
            self.assertEqual(grades[key], '⚪')
            self.assertEqual(comp[key]['section'], 'layer2_efficiency')
            self.assertEqual(comp[key]['format'], fmt)
            self.assertEqual(comp[key]['target'], '参考观测')
            self.assertEqual(comp[key]['grade'], '⚪')

        out_md = io.StringIO()
        with contextlib.redirect_stdout(out_md):
            rc_md = eval_team_health.main([
                '--db', self.db_path,
                '--preset', 'tiered-dev',
                '--current-start', '2026-12-06 09:50:00',
                '--current-end', '2026-12-06 11:00:00',
                '--baseline-start', '2026-12-05 09:50:00',
                '--baseline-end', '2026-12-05 11:00:00',
                '--format', 'markdown',
            ])
        self.assertEqual(rc_md, 0)
        md = out_md.getvalue()
        self.assertIn('| Review 函数上下文占比 (function_context) | 60.0% | 0.0% | +60.0pp | 参考观测 | ⚪ |', md)
        self.assertIn('| 轻量 Review 分层占比 (light tier) | 20.0% | 100.0% | -80.0pp | 参考观测 | ⚪ |', md)
        self.assertIn('| Review 热复用缓存过期次数 (cache_expired) | 1 | 0 | +1 | 参考观测 | ⚪ |', md)
        self.assertIn('| 二轮+重审热复用/轻量占比 (round>=2) | 75.0% | - | - | 参考观测 | ⚪ |', md)

    def test_intra_turn_coordinator_rotations_and_missing_verification_guard_telemetry(self) -> None:
        cur_ts = eval_team_health.parse_timestamp('2026-12-06 10:00:00')
        assert cur_ts is not None

        conn = sqlite3.connect(self.db_path)
        _create_schema(conn)
        b = _LedgerBuilder(conn)
        b.add_session('s_tel', 'tiered-dev', cur_ts)

        # Out-of-window entries must be excluded
        b.add_entry('s_tel', 'user', text='旧回合', created_at=cur_ts - 3600)
        b.add_entry(
            's_tel', 'role_reply', role_id='3-1',
            meta={'session_rotated': True, 'rotation_reason': 'coordinator_intra_turn_cold_cache', 'turn_metrics': _tm()},
            created_at=cur_ts - 3590,
        )
        b.add_entry(
            's_tel', 'system', role_id='3-1', text='old verify guard',
            meta={'missing_terminal_verification_guard': True},
            created_at=cur_ts - 3580,
        )

        # In-window turn
        b.add_entry('s_tel', 'user', text='回合内轮换与终端验证拦截遥测', created_at=cur_ts)
        # 1. Cross-turn coordinator rotation -> counts in coordinator_rotations_count only
        b.add_entry(
            's_tel', 'role_reply', role_id='3-1',
            meta={'session_rotated': True, 'rotation_reason': 'coordinator_cold_cache_expired', 'turn_metrics': _tm()},
            created_at=cur_ts + 10,
        )
        # 2. Intra-turn coordinator rotations (2x) -> count in both total and intra_turn
        b.add_entry(
            's_tel', 'role_reply', role_id='3-1',
            meta={'session_rotated': True, 'rotation_reason': 'coordinator_intra_turn_cold_cache', 'turn_metrics': _tm()},
            created_at=cur_ts + 20,
        )
        b.add_entry(
            's_tel', 'role_reply', role_id='2-2',
            meta={'is_coordinator': True, 'session_rotated': True, 'rotation_reason': 'coordinator_intra_turn_cache_miss', 'turn_metrics': _tm()},
            created_at=cur_ts + 30,
        )
        # 3. False-positive guards: session_rotated=False and non-coordinator intra-turn rotation
        b.add_entry(
            's_tel', 'role_reply', role_id='3-1',
            meta={'session_rotated': False, 'rotation_reason': 'coordinator_intra_turn_high_context', 'turn_metrics': _tm()},
            created_at=cur_ts + 40,
        )
        b.add_entry(
            's_tel', 'role_reply', role_id='2-1',
            meta={'action_mode': 'code', 'session_rotated': True, 'rotation_reason': 'intra_turn_high_context', 'turn_metrics': _tm()},
            created_at=cur_ts + 50,
        )
        # 4. System entries for missing_terminal_verification_guard (2 truthy, 1 falsy, 1 non-system ignored)
        b.add_entry(
            's_tel', 'system', role_id='3-1', text='verify guard #1',
            meta={'missing_terminal_verification_guard': True, 'reason': 'missing_terminal_verification'},
            created_at=cur_ts + 60,
        )
        b.add_entry(
            's_tel', 'system', role_id='3-1', text='verify guard #2',
            meta={'missing_terminal_verification_guard': 1, 'reason': 'unresolved_failure_without_baseline'},
            created_at=cur_ts + 70,
        )
        b.add_entry(
            's_tel', 'system', role_id='3-1', text='verify guard false',
            meta={'missing_terminal_verification_guard': False},
            created_at=cur_ts + 80,
        )
        b.add_entry(
            's_tel', 'handoff', role_id='3-1',
            meta={'to_mention': '1-2', 'missing_terminal_verification_guard': True},
            created_at=cur_ts + 90,
        )
        conn.commit()
        conn.close()

        report = eval_team_health.run_evaluation(
            db_path=self.db_path,
            preset='tiered-dev',
            current_start_str='2026-12-06 09:50:00',
            current_end_str='2026-12-06 11:00:00',
            baseline_hours=0.0,
        )
        l2 = report['current']['layer2_efficiency']
        self.assertEqual(l2['coordinator_rotations_count'], 3)
        self.assertEqual(l2['coordinator_intra_turn_rotations_count'], 2)
        self.assertEqual(l2['missing_verification_guard_count'], 2)

        md = eval_team_health.render_markdown(report)
        self.assertIn('协调者轮换 (`coordinator_*`) 3 次 (回合内 2 次)', md)
        self.assertIn('缺终端验证拦截 (`missing_terminal_verification_guard`) 2 次', md)


if __name__ == '__main__':
    unittest.main()
