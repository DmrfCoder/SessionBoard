"""SQLite end-to-end fixtures for reconstruction cost, quality and rollout gates."""
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import eval_team_health as health
from tests.test_eval_team_health import _create_schema, _LedgerBuilder
import sqlite3


class ReconstructionHealthTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Path(self.tmp.name) / 'teams.sqlite3'
        self.conn = sqlite3.connect(self.db)
        self.addCleanup(self.conn.close)
        _create_schema(self.conn)
        self.b = _LedgerBuilder(self.conn)
        self.b.add_session('s')

    def entry(self, kind, ts, text='', **meta):
        self.b.add_entry('s', kind, created_at=ts, text=text, meta=meta, role_id='coder')

    def reply(self, ts, **extra):
        self.entry('role_reply', ts, changed_files=['src/basic.py'], action_mode='code',
                   model='gemini-4', turn_metrics={'duration_ms': 1000, 'input_tokens': 10}, **extra)

    def evaluate(self, start=0, end=100):
        self.conn.commit()
        before = hashlib.sha256(self.db.read_bytes()).digest()
        conn = health.open_readonly_db(str(self.db))
        try:
            count, turns = health.load_session_turns(conn)
            summary = health.evaluate_window(turns, start, end, total_preset_sessions=count)
        finally:
            conn.close()
        self.assertEqual(hashlib.sha256(self.db.read_bytes()).digest(), before)
        return summary

    def test_idle_cache_expiry_is_a_distinct_coordinator_rotation(self):
        self.entry('user', 1, '实现功能')
        self.reply(2, session_rotated=True, rotation_reason='coordinator_idle_cache_expired')
        self.reply(3, session_rotated=True, rotation_reason='coordinator_intra_turn_context')
        self.reply(4, session_rotated=False, rotation_reason='coordinator_idle_cache_expired')
        result = self.evaluate()['layer2_efficiency']
        self.assertEqual(result['coordinator_rotations_count'], 2)
        self.assertEqual(result['coordinator_idle_cache_expired_count'], 1)
        self.assertEqual(result['coordinator_intra_turn_rotations_count'], 1)
        report = health.run_evaluation(db_path=str(self.db), current_start_str='0', current_end_str='100',
                                      baseline_hours=0)
        self.assertIn('空闲缓存过期 (`coordinator_idle_cache_expired`) 1 次', health.render_markdown(report))

    def test_contiguous_fix_chain_and_next_user_defect(self):
        self.entry('user', 1, '实现功能')
        self.reply(2, is_cold_session=True, static_rules='cold')
        self.entry('user', 3, '后台返修', trigger='async_review_fix')
        self.reply(5, is_hot_session=True, step_index=1, static_rules='重复规则')
        self.entry('user', 6, '继续返修', trigger='gate_rework')
        self.reply(9, is_hot_session=True, step_index=2, static_rules_chars=7)
        self.entry('user', 10, '还是不行，没修好')
        self.reply(11)
        result = self.evaluate()['reconstruction_health']
        self.assertEqual(result['business_turn_count'], 2)
        self.assertEqual(result['end_to_end_with_rework_ms'], 7000)
        self.assertEqual(result['end_to_end_with_rework_ms_median'], 3500)
        self.assertEqual(result['end_to_end_with_rework_ms_p90'], 5500)
        self.assertEqual(result['async_review_rework_count'], 1)
        self.assertEqual(result['async_review_rework_rate'], .5)
        self.assertEqual(result['defect_escape_rate'], .5)
        self.assertEqual(result['hot_step_rule_overhead_chars'], 11)
        self.assertEqual(result['turns'][0]['end_to_end_with_rework_ms'], 6000)
        self.assertEqual(result['turns'][0]['rework_turn_count'], 2)

    def test_pure_question_not_escape_and_hot_exclusions(self):
        self.entry('user', 1, '实现功能')
        self.reply(2, is_hot_session=True, is_first_step=True, static_rules='first')
        self.reply(3, is_hot_session=True, context_compacted=True, static_rules='compacted')
        self.reply(4, is_hot_session=True, session_rotated=True, static_rules='rotated')
        self.reply(5, static_rules='unknown')
        self.reply(6, is_cold_session=False, static_rules_chars=9)
        self.entry('user', 7, '是否还有 bug？')
        result = self.evaluate()['reconstruction_health']
        self.assertEqual(result['defect_escape_rate'], 0)
        self.assertEqual(result['hot_step_rule_overhead_chars'], 9)

    def test_window_root_includes_following_fix_without_double_count(self):
        self.entry('user', 1, '实现')
        self.reply(2)
        self.entry('user', 5, '自动修复', trigger='async_review_fix')
        self.reply(7)
        result = self.evaluate(end=3)['reconstruction_health']
        self.assertEqual(result['end_to_end_with_rework_ms'], 3000)
        self.assertEqual(result['business_turn_count'], 1)
        self.assertEqual(self.evaluate(start=5)['reconstruction_health']['business_turn_count'], 0)

    def test_no_rework_from_prose_or_cross_session(self):
        self.entry('user', 1, 'async_review_fix 只是文字')
        self.reply(2)
        self.entry('user', 3, '新的任务')
        self.reply(4)
        self.b.add_session('other')
        self.b.add_entry('other', 'user', created_at=2, text='独立返修', meta={'trigger': 'gate_rework'})
        self.b.add_entry('other', 'role_reply', created_at=4, meta={'changed_files': ['x.py']})
        result = self.evaluate()['reconstruction_health']
        self.assertEqual(result['business_turn_count'], 3)
        self.assertEqual(result['end_to_end_with_rework_ms'], 4000)

    def test_human_wait_excluded_and_failed_delivery_not_escape(self):
        self.entry('user', 1, '实现')
        self.entry('role_reply', 5, action_mode='code', changed_files=['x.py'],
                   status='failed', turn_metrics={'duration_ms': 2000, 'human_wait_ms': 2000})
        self.entry('user', 6, '没修好')
        result = self.evaluate()['reconstruction_health']
        self.assertEqual(result['end_to_end_with_rework_ms'], 2000)
        self.assertIsNone(result['defect_escape_rate'])
        self.assertFalse(result['turns'][0]['closed_delivery'])

    def test_empty_and_legacy_structure_and_markdown(self):
        summary = self.evaluate()
        self.assertIsNone(summary['reconstruction_health']['defect_escape_rate'])
        self.assertIsNone(summary['reconstruction_health']['end_to_end_with_rework_ms_median'])
        for key in ('counts', 'layer1_pyramid', 'layer2_efficiency', 'layer3_guardrails',
                    'three_pool_quota', 'speed_health'):
            self.assertIn(key, summary)
        self.conn.commit()
        report = health.run_evaluation(db_path=str(self.db), current_start_str='0', current_end_str='100',
                                      baseline_hours=0)
        self.assertIn('重构对照指标', health.render_markdown(report))
        self.assertIn('reconstruction_health', json.dumps(report))

    def add_code(self, end, duration, role='1-2', **meta):
        self.b.add_entry('s', 'role_reply', created_at=end, role_id=role, meta={
            'action_mode': 'code', 'changed_files': ['src/basic.py'],
            'turn_metrics': {'duration_ms': duration}, **meta})

    def test_cache_write_accounting_uses_token_conservation_not_model(self):
        for model in ('aiden_gw/gpt-6.1-sol', 'claude', 'unknown'):
            for total_key in ('tokens', 'total_tokens'):
                for total, expected in ((160, 110), (180, 130), (170, 130),
                                        (161, 110), (179, 130), (0, 130), (None, 130)):
                    with self.subTest(model=model, key=total_key, total=total):
                        tm = {'input_tokens': 100, 'cache_read_tokens': 50,
                              'cache_write_tokens': 20, 'output_tokens': 10}
                        if total is not None:
                            tm[total_key] = total
                        metrics = health.extract_reply_metrics({'model': model, 'turn_metrics': tm})
                        self.assertEqual(metrics['uncached_tokens'], expected)
                        self.assertEqual(metrics['cache_write_tokens'], 20)

    def test_cache_write_accounting_preserves_total_only_and_no_write(self):
        for tm, expected in (({'tokens': 100, 'cache_read_tokens': 60}, 40),
                             ({'input_tokens': 100, 'output_tokens': 10, 'tokens': 160}, 110)):
            self.assertEqual(health.extract_reply_metrics({'turn_metrics': tm})['uncached_tokens'], expected)

    def test_corrected_cache_write_accounting_reaches_report_totals(self):
        self.entry('user', 1, '运维')
        self.entry('role_reply', 2, action_mode='ops', model='aiden_gw/gpt-6.1-sol',
                   turn_metrics={'input_tokens': 100, 'cache_read_tokens': 50,
                                 'cache_write_tokens': 20, 'output_tokens': 10, 'tokens': 160})
        self.assertEqual(self.evaluate()['layer1_pyramid']['high_tier_uncached_tokens'], 110)

    def test_successful_ops_and_blocked_safety_gates_are_not_retries(self):
        self.entry('user', 1, '逐层验收')
        for ts, status in enumerate(('ok', 'ok', 'ok', 'blocked', 'blocked', 'blocked'), 2):
            self.entry('role_reply', ts, text='ERROR: 历史失败证据', action_mode='ops',
                       step_status=status, has_failure_signal=True)
        self.assertEqual(self.evaluate()['speed_health']['consecutive_unchanged_ops_retries'], 0)

    def test_failed_unchanged_ops_count_adjacent_retries(self):
        self.entry('user', 1, '重试')
        for ts in range(2, 6):
            self.entry('role_reply', ts, action_mode='ops', step_status='failed')
        self.assertEqual(self.evaluate()['speed_health']['consecutive_unchanged_ops_retries'], 3)

    def test_ops_retry_candidate_requires_failure_evidence(self):
        candidates = [({'step_status': 'error'}, ''), ({'worker_error': True}, ''),
                      ({'redundant_ops_retry_blocked': True}, ''),
                      ({'has_failure_signal': True}, ''), ({}, 'ERROR: verification failed'),
                      ({}, 'Process exit code: 1'), ({}, '退出码：2')]
        self.entry('user', 1, '重试')
        for idx, (meta, text) in enumerate(candidates):
            self.entry('role_reply', 2 + idx * 2, text=text, action_mode='ops', **meta)
            self.entry('role_reply', 3 + idx * 2, action_mode='ops', step_status='ok')
        self.assertEqual(self.evaluate()['speed_health']['consecutive_unchanged_ops_retries'], len(candidates))

    def test_legacy_success_prose_without_failure_evidence_is_not_retry(self):
        self.entry('user', 1, '验收')
        for ts in range(2, 5):
            self.entry('role_reply', ts, text='0 failed, exit code: 0；历史失败已修复', action_mode='ops')
        self.assertEqual(self.evaluate()['speed_health']['consecutive_unchanged_ops_retries'], 0)

    def test_code_changes_reset_ops_retry_chain(self):
        self.entry('user', 1, '修复并重试')
        self.entry('role_reply', 2, action_mode='ops', step_status='failed')
        self.entry('role_reply', 3, action_mode='code', changed_files=['src/basic.py'])
        self.entry('role_reply', 4, action_mode='ops', step_status='failed')
        self.entry('role_reply', 5, action_mode='ops', step_status='failed', changed_files=['src/basic.py'])
        self.entry('role_reply', 6, action_mode='ops', step_status='failed')
        self.entry('role_reply', 7, action_mode='ops', step_status='failed')
        self.assertEqual(self.evaluate()['speed_health']['consecutive_unchanged_ops_retries'], 1)

    def test_cross_role_overlapping_execution_with_distant_finishes(self):
        self.entry('user', 1, '并发编码')
        self.add_code(42, 32_000)
        self.entry('handoff', 43, parallel_batch_id='handoff-only')
        self.add_code(588, 578_000, role='2-1')
        speed = self.evaluate(end=600)['speed_health']
        self.assertEqual(speed['parallel_coding_waves'], 1)
        self.assertAlmostEqual(speed['straggler_ratio_median'], 578 / 32)

    def test_sequential_code_and_rework_do_not_form_parallel_wave(self):
        self.entry('user', 1, '编码返工')
        self.add_code(42, 32_000)
        self.add_code(620, 578_000)
        self.assertEqual(self.evaluate(end=700)['speed_health']['parallel_coding_waves'], 0)

    def test_parallel_batch_conflict_cannot_be_bridged_by_unlabelled_step(self):
        self.entry('user', 1, '并发编码')
        self.add_code(42, 32_000, parallel_batch_id='a')
        self.add_code(45, 35_000)
        self.add_code(588, 578_000, role='2-1', parallel_batch_id='b')
        speed = self.evaluate(end=600)['speed_health']
        self.assertEqual(speed['parallel_coding_waves'], 1)
        self.assertAlmostEqual(speed['straggler_ratio_median'], 35 / 32)

    def test_explicit_started_at_prevents_false_duration_overlap(self):
        self.entry('user', 1, '编码返工')
        self.add_code(42, 32_000)
        self.add_code(588, 578_000, role='2-1',
                      turn_metrics={'duration_ms': 578_000, 'started_at': 42})
        self.assertEqual(self.evaluate(end=600)['speed_health']['parallel_coding_waves'], 0)

    def test_review_breaks_overlapping_code_wave(self):
        self.entry('user', 1, '编码审查')
        self.add_code(42, 32_000)
        self.entry('role_reply', 43, action_mode='review')
        self.add_code(588, 578_000, role='2-1')
        self.assertEqual(self.evaluate(end=600)['speed_health']['parallel_coding_waves'], 0)

    def test_same_batch_and_unlabelled_close_finish_remain_compatible(self):
        self.entry('user', 1, '同批编码')
        self.add_code(10, 1000, parallel_batch_id='a')
        self.add_code(20, 1000, role='2-1', parallel_batch_id='a')
        self.entry('role_reply', 21, action_mode='ops')
        self.add_code(30, 1000)
        self.add_code(32, 1000, role='2-1')
        self.assertEqual(self.evaluate()['speed_health']['parallel_coding_waves'], 2)

    def test_first_call_cold_miss_not_hidden_by_aggregate_cache_hit(self):
        self.entry('user', 1, '编码')
        self.entry('role_reply', 2, action_mode='code', turn_metrics={
            'duration_ms': 1000, 'input_tokens': 400_000, 'cache_read_tokens': 400_000,
            'first_call_input_tokens': 400_000, 'first_call_cache_read_tokens': 0})
        summary = self.evaluate()
        self.assertEqual(summary['layer2_efficiency']['first_call_cold_miss_steps'], 1)
        report = health.run_evaluation(db_path=str(self.db), current_start_str='0', current_end_str='100',
                                      baseline_hours=0)
        self.assertIn('首请求冷失效观测: 1 步', health.render_markdown(report))

    def test_first_call_observation_requires_both_fields_and_strict_thresholds(self):
        self.entry('user', 1, '编码')
        cases = [
            {}, {'first_call_input_tokens': 400_000}, {'first_call_cache_read_tokens': 0},
            {'first_call_input_tokens': 99_999, 'first_call_cache_read_tokens': 0},
            {'first_call_input_tokens': 300_000, 'first_call_cache_read_tokens': 100_000},
            {'first_call_input_tokens': None, 'first_call_cache_read_tokens': None},
            {'first_call_input_tokens': 100_000, 'first_call_cache_read_tokens': 0},
        ]
        for ts, tm in enumerate(cases, 2):
            self.entry('role_reply', ts, action_mode='code', turn_metrics=tm)
        self.assertEqual(self.evaluate()['layer2_efficiency']['first_call_cold_miss_steps'], 1)
        self.assertNotIn('first_call_input_tokens', health.extract_reply_metrics({}))

    def test_review_detection_respects_explicit_action_and_legacy_metadata(self):
        for mode in ('code', 'ops', 'research', 'plan', 'integrate', ' CODE '):
            for meta in ({'verdict': 'REVISE'}, {'verdict': 'PASS', 'review_tier': 'deep'},
                         {'review_tier': 'light'}):
                with self.subTest(mode=mode, meta=meta):
                    self.assertFalse(health._is_review_reply(dict(meta, action_mode=mode)))
        for meta in ({'action_mode': 'review'}, {'action_mode': ' REVIEW '},
                     {'verdict': 'PASS'}, {'verdict': 'REVISE'}, {'review_tier': 'deep'},
                     {'action_mode': '', 'review_tier': 'light'}):
            self.assertTrue(health._is_review_reply(meta), meta)
        self.assertFalse(health._is_review_reply({}))
        self.assertFalse(health._is_review_reply({'action_mode': ' ', 'verdict': ' ', 'review_tier': ''}))

    def test_nonreview_verdicts_do_not_pollute_review_cost_or_rework(self):
        self.entry('user', 1, '实现并验收')
        self.b.add_entry('s', 'role_reply', created_at=2, role_id='1-2', meta={
            'action_mode': 'code', 'verdict': 'REVISE', 'changed_files': ['src/basic.py'],
            'model': 'gpt-6.1-sol', 'turn_metrics': {'duration_ms': 1000, 'input_tokens': 100}})
        self.entry('role_reply', 3, action_mode='ops', verdict='REVISE',
                   turn_metrics={'duration_ms': 9000, 'input_tokens': 900})
        self.entry('role_reply', 4, action_mode='research', verdict='REVISE', review_tier='deep',
                   turn_metrics={'duration_ms': 8000, 'input_tokens': 800})
        self.entry('role_reply', 5, action_mode='plan', verdict='REVISE', review_tier='light',
                   turn_metrics={'duration_ms': 7000, 'input_tokens': 700})
        self.entry('role_reply', 6, action_mode='review', verdict='PASS', review_tier='standard',
                   turn_metrics={'duration_ms': 2000, 'input_tokens': 20})
        summary = self.evaluate()
        self.assertEqual(summary['counts']['reviews'], 1)
        self.assertEqual(summary['counts']['review_pass'], 1)
        self.assertEqual(summary['counts']['review_revise'], 0)
        efficiency = summary['layer2_efficiency']
        self.assertEqual(efficiency['review_revise_rate'], 0)
        self.assertEqual(efficiency['review_avg_uncached_tokens'], 20)
        self.assertEqual(efficiency['rework_token_share'], 0)
        self.assertEqual(efficiency['rework_duration_share'], 0)
        choreography = summary['choreography_health']
        self.assertEqual(choreography['review_uncached_tokens'], 20)
        self.assertEqual(choreography['review_to_code_uncached_ratio'], .2)
        tiers = choreography['review_tier_distribution']
        self.assertEqual(tiers['standard']['steps'], 1)
        self.assertEqual(tiers['standard']['avg_duration_sec'], 2)
        for tier in ('unknown', 'deep', 'light'):
            self.assertEqual(tiers[tier]['steps'], 0)
        bucket = summary['model_comparison']['buckets']['gpt-6.1-sol']
        self.assertEqual(bucket['code_1_2_steps'], 1)
        self.assertEqual(bucket['code_1_2_revise_steps'], 0)

    def test_false_pass_not_counted_and_no_review_ratio_when_only_nonreview(self):
        self.entry('user', 1, '实现')
        self.reply(2, verdict='PASS')
        self.entry('role_reply', 3, action_mode='ops', verdict='REVISE',
                   turn_metrics={'duration_ms': 5000, 'input_tokens': 500})
        self.entry('gate', 4, gate_verdict='REJECT')
        summary = self.evaluate()
        self.assertEqual(summary['counts']['reviews'], 0)
        self.assertEqual(summary['counts']['review_pass'], 0)
        self.assertEqual(summary['counts']['review_revise'], 0)
        self.assertIsNone(summary['layer2_efficiency']['review_revise_rate'])
        self.assertIsNone(summary['layer2_efficiency']['review_avg_uncached_tokens'])
        self.assertEqual(summary['choreography_health']['review_to_code_uncached_ratio'], 0)
        self.assertEqual(summary['layer3_guardrails']['review_pass_turns'], 0)
        self.assertEqual(summary['layer3_guardrails']['post_review_gate_reject_turns'], 0)

    def test_legacy_reviews_remain_counted_with_verdict_or_tier(self):
        self.entry('user', 1, '实现')
        self.reply(2)
        self.entry('role_reply', 3, verdict='REVISE',
                   turn_metrics={'duration_ms': 1000, 'input_tokens': 10})
        self.entry('role_reply', 4, verdict='PASS', review_tier='light',
                   turn_metrics={'duration_ms': 2000, 'input_tokens': 20})
        self.entry('role_reply', 5, review_tier='deep',
                   turn_metrics={'duration_ms': 3000, 'input_tokens': 30})
        self.entry('role_reply', 6, action_mode='review',
                   turn_metrics={'duration_ms': 4000, 'input_tokens': 40})
        summary = self.evaluate()
        self.assertEqual(summary['counts']['reviews'], 4)
        self.assertEqual(summary['counts']['review_pass'], 1)
        self.assertEqual(summary['counts']['review_revise'], 1)
        self.assertEqual(summary['layer2_efficiency']['review_revise_rate'], .5)
        self.assertEqual(summary['layer2_efficiency']['review_avg_uncached_tokens'], 25)
        tiers = summary['choreography_health']['review_tier_distribution']
        self.assertEqual(tiers['unknown']['steps'], 2)
        self.assertEqual(tiers['light']['steps'], 1)
        self.assertEqual(tiers['deep']['steps'], 1)

    def test_rollout_boundaries_missing_and_nested_summaries(self):
        base = {'end_to_end_with_rework_ms': 100, 'gemini_scarce': 100, 'defect_escape_rate': .1}
        boundary = {'end_to_end_with_rework_ms': 105, 'gemini_scarce': 105, 'defect_escape_rate': .11}
        self.assertTrue(health.evaluate_rollout_gate(base, boundary)['ok'])
        self.assertTrue(health.evaluate_rollout_gate(base, dict(base, gemini_scarce=50))['ok'])
        self.assertEqual(len(health.evaluate_rollout_gate(base,
            {'end_to_end_with_rework_ms': 106, 'gemini_scarce': 106, 'defect_escape_rate': .12})['regressions']), 3)
        self.assertFalse(health.evaluate_rollout_gate(base, {})['ok'])
        self.assertFalse(health.evaluate_rollout_gate(dict(base, gemini_scarce=0), base)['ok'])
        self.assertFalse(health.evaluate_rollout_gate(base, dict(base, gemini_scarce=float('nan')))['ok'])
        nested = {'reconstruction_health': base,
                  'three_pool_quota': {'pools': {'gemini_scarce': {'uncached_tokens': 100}}}}
        self.assertTrue(health.evaluate_rollout_gate({'current': nested}, nested)['ok'])
