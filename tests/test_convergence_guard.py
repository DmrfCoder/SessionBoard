"""State transitions and compatibility of the stand-alone convergence guard."""

import json
import os
import tempfile
from unittest.mock import patch
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

from tatai.core import convergence_guard as guard


CODER = {'id': '1-2', 'name': '开发', 'mention': '1-2', 'permission_mode': 'write', 'action_mode': 'code'}
OPS = dict(CODER, permission_mode='standard', action_mode='ops')
QA = {'id': 'qa', 'name': '测试', 'mention': 'qa', 'permission_mode': 'standard', 'action_mode': 'ops'}
REVIEW = {'id': 'reviewer', 'name': '审查', 'mention': 'reviewer', 'permission_mode': 'read_only',
          'action_mode': 'review', 'review_gate': True}


def step(role, reply, *, slice_label=None, scope=None, brief='复查当前任务', meta=None, **result):
    return role, brief, {'slice': slice_label, 'scope': scope}, {
        'clean_reply': reply, 'reply_meta': meta or {}, **result,
    }


def round_trip(tracker):
    state = json.loads(json.dumps(tracker.checkpoint_state()))
    restored = guard.ConvergenceTracker(tracker.limit, resume_state=state)
    assert restored.checkpoint_state() == state
    return restored


class FailureSignatureTests(unittest.TestCase):
    def signature(self, reply, **fields):
        return guard.extract_failure_signature({'clean_reply': reply, **fields})

    def test_strips_runtime_noise_without_erasing_exception_details(self):
        first = self.signature('\x1b[31m2026-12-15T12:30:12.123+08:00 PID=319 ValueError: invalid token (elapsed 1.2s)\x1b[0m')
        second = self.signature('2026-12-16 01:48:33 PID 120 ValueError: invalid token (elapsed 2.49s)')
        self.assertEqual(first['category'], 'runtime_error')
        self.assertTrue(guard.failure_signatures_match(first, second))
        self.assertFalse(guard.failure_signatures_match(first, self.signature('TypeError: invalid token')))
        self.assertFalse(guard.failure_signatures_match(first, self.signature('ValueError: invalid field')))

    def test_identifies_tests_and_preserves_passing_metrics(self):
        first = self.signature('E AssertionError: 0.1 != 0.2\nFAILED tests/test_gap.py::test_rounding - expected\n11 passed')
        second = self.signature('E AssertionError: 0.11 != 0.2\nFAILED tests/test_gap.py::test_rounding - actual\n12 passed')
        other = self.signature('FAIL: test_precision (test_gap.Case)\nAssertionError: 2 != 1')
        self.assertEqual(first['category'], 'test_assertion')
        self.assertTrue(guard.failure_signatures_match(first, second))
        self.assertFalse(guard.failure_signatures_match(first, other))
        self.assertIn('tests-passed:12', second['passed_metrics'])
        self.assertIn('tests/test_ok.py::test_ok', self.signature('PASSED tests/test_ok.py::test_ok [ 50%]')['passed_metrics'])

    def test_distinguishes_environment_resources_and_other_categories(self):
        cloud = self.signature('无可用云真机')
        self.assertEqual(cloud['category'], 'env_blocked')
        self.assertTrue(guard.failure_signatures_match(cloud, self.signature('no available cloud devices')))
        device_a = self.signature('No available devices; device=sample-01')
        device_b = self.signature('No available devices; device=sample-02')
        self.assertFalse(guard.failure_signatures_match(device_a, device_b))
        self.assertTrue(guard.failure_signatures_match(
            self.signature('zsh: command not found: hdc'), self.signature('缺少系统工具 hdc'),
        ))
        self.assertTrue(guard.failure_signatures_match(
            self.signature('sh: 1: hdc: not found'), self.signature('缺少系统工具 hdc'),
        ))
        self.assertFalse(guard.failure_signatures_match(self.signature('缺少系统工具 hdc'), self.signature('缺少系统工具 adb')))
        self.assertEqual(self.signature('连接超时，耗时 3.2s')['category'], 'timeout')
        self.assertEqual(self.signature('缺少测试', verdict='REVISE')['category'], 'review_revise')
        first = self.signature('1 failed')
        self.assertEqual(first['category'], 'generic_fail')
        self.assertTrue(guard.failure_signatures_match(first, self.signature('2 failed')))
        self.assertFalse(guard.failure_signatures_match(first, cloud))

    def test_receipt_helpers_keep_explicit_status_and_benign_output(self):
        self.assertEqual(guard.step_status_and_progress(
            '<tower-step-status progress="3/5">waiting</tower-step-status>', {},
        ), ('waiting', '3/5'))
        self.assertFalse(guard.receipts_have_failure_signal([{'text': '10 passed, 0 failed；无超时'}]))
        self.assertTrue(guard.receipts_have_failure_signal([{'text': '成功', 'meta': {'worker_error': True}}]))
        self.assertTrue(guard.step_has_stall_signal({'clean_reply': '', 'reply_meta': {'step_status': 'ok'}}))


class ConvergenceTrackerTests(unittest.TestCase):
    def observe(self, entry, acceptance=0):
        return self.tracker.observe_wave([entry], acceptance)

    def unit(self, role=CODER, name='default'):
        return self.tracker.unit_states[role['id']][name]

    def setUp(self):
        self.tracker = guard.ConvergenceTracker(3)

    def test_fresh_verified_steps_and_actual_mutations_pass(self):
        self.assertTrue(self.observe(step(CODER, '已处理', meta={'step_status': 'ok'})))
        self.assertFalse(self.observe(step(CODER, '已处理', meta={'step_status': 'ok'})))
        self.assertEqual(self.unit()['outcome'], 'repeat')
        self.assertTrue(self.observe(step(CODER, 'Ran 5 tests in 0.2s\n\nOK', slice_label='定向测试')))
        self.assertTrue(self.observe(step(CODER, '接收回执', slice_label='证据', meta={'evidence_keys': ['case-01']})))
        self.assertTrue(self.observe(step(dict(CODER, action_mode='ops'), '环境检查完成', slice_label='环境')))
        self.assertFalse(self.observe(step(CODER, '已处理', slice_label='空泛步骤')))
        self.assertEqual(self.unit(name='slice:空泛步骤')['trace'][-1]['summary'], '本轮未检测到文件改动')
        self.assertTrue(self.observe(step(CODER, '已修改', changed_files=['core.py'])))
        self.assertFalse(self.observe(step(CODER, '已修改', changed_files=['core.py'])))
        self.tracker = round_trip(self.tracker)
        for index in range(10):
            self.assertTrue(self.observe(step(CODER, '已提交', changed_files=['core.py'], meta={
                'commit_deltas': [{'sha': f'c0ffee{index}', 'files': ['core.py'], 'worktree': None}],
            })))
        self.assertEqual(self.unit()['commit_shas'], [f'c0ffee{index}' for index in range(9, 1, -1)])
        self.tracker = round_trip(self.tracker)
        self.assertFalse(self.observe(step(CODER, '同一提交回执', changed_files=['core.py'], meta={
            'commit_deltas': [{'sha': 'c0ffee9', 'files': ['core.py'], 'worktree': None}],
        })))
        external = step(CODER, '已修改', external_changed_files=['/outside/other.py'])
        self.assertTrue(self.observe(external))
        commit = step(CODER, '', meta={'commit_deltas': [{'sha': '5a930bf', 'files': [], 'worktree': None}]})
        self.assertTrue(self.observe(commit))
        self.assertTrue(self.unit()['has_state_mutation'])

    def test_new_verification_receipt_counts_once_within_a_unit(self):
        self.assertTrue(self.observe(step(CODER, '完成', meta={'step_status': 'ok'})))
        verification = step(CODER, '定向测试已通过', meta={'step_status': 'ok'})
        self.assertTrue(self.observe(verification))
        self.assertFalse(self.observe(verification))

    def test_files_export_retains_scope_and_commit_provenance(self):
        actual = guard.step_changed_files({
            'changed_files': ['local.py'],
            'reply_meta': {'scoped_changed_files': [], 'external_changed_files': ['/other/change.py'],
                           'commit_deltas': [{'sha': '5a930bf', 'files': ['main.py'], 'worktree': None},
                                             {'sha': '66cbcc7', 'files': ['ext.py'], 'worktree': '/other'}]},
        }, scoped=True)
        self.assertEqual(actual, ['/other/change.py', 'main.py', '/other/ext.py'])

    def test_role_slice_and_scope_isolation(self):
        for _ in range(3):
            self.assertFalse(self.observe(step(CODER, '测试失败', slice_label=' Ｗave   A ', scope=['src/a.py'])))
        self.assertEqual(self.tracker.should_pause(CODER, slice_label='wave a', scope_paths=['src'])[:2],
                         ('role_stall', 3))
        self.assertIsNone(self.tracker.should_pause(CODER, slice_label='Wave B', scope_paths=['src/a.py']))
        self.assertIsNone(self.tracker.should_pause(CODER, slice_label='Wave A', scope_paths=['src/b.py']))
        self.assertIsNone(self.tracker.should_pause(QA, slice_label='Wave A', scope_paths=['src/a.py']))
        self.assertTrue(self.observe(step(CODER, '通过', slice_label='Wave B', scope=['src/a.py'], meta={'step_status': 'ok'})))
        self.assertEqual(self.tracker.should_pause(CODER, slice_label='Wave A')[:2], ('role_stall', 3))

        for scope in (['pkg'], ['pkg/module.py'], ['pkg/other.py']):
            self.assertFalse(self.observe(step(QA, '回归失败', scope=scope)))
        self.assertEqual(self.tracker.should_pause(QA, scope_paths=['pkg/third.py'])[:2], ('role_stall', 3))
        self.assertIsNone(self.tracker.should_pause(QA, scope_paths=['other.py']))

    def test_wider_dispatch_still_sees_an_overlapping_stale_unit(self):
        failure = step(QA, '1 failed', scope=['src/a.py'])
        for _ in range(3):
            self.assertFalse(self.observe(failure))
        self.assertTrue(self.observe(step(QA, '验收通过', scope=['src/b.py'])))
        self.assertEqual(self.tracker.should_pause(QA, scope_paths=['src'])[:2], ('role_stall', 3))
        self.assertIsNone(self.tracker.should_pause(QA, scope_paths=['src/b.py']))

    def test_parallel_steps_progress_independently_and_count_once_per_unit(self):
        failure = step(CODER, '1 failed', slice_label='校验')
        success = step(CODER, '已提交', slice_label='实现', meta={'commit_deltas': [{'sha': '79ab071'}]})
        self.assertTrue(self.tracker.observe_wave([failure, success, failure], 0))
        self.assertEqual(self.unit(name='slice:校验')['stall_count'], 1)
        self.assertEqual(self.unit(name='slice:实现')['stall_count'], 0)
        self.assertEqual(self.tracker.role_stall_counts[CODER['id']], 1)

    def test_failure_progress_and_safety_cap(self):
        for index in range(1, 6):
            reply = f'FAILED tests/check.py::test_{index}\n{index} passed'
            self.assertEqual(self.observe(step(OPS, reply)), index in (2, 3, 4))
            unit = self.unit()
            self.assertEqual(unit['total_fail_count'], index)
            self.assertEqual(unit['same_failure_streak'], 1)
            if index in (2, 3, 4):
                self.assertEqual(unit['outcome'], 'partial')
                self.assertIn('部分推进', unit['trace'][-1]['summary'])
                self.assertIsNone(self.tracker.should_pause(OPS))
        self.assertEqual(self.tracker.should_pause(OPS)[:2], ('role_stall', 5))
        self.assertIsNotNone(self.tracker.should_pause(CODER, brief='修复单测'))

    def test_same_failure_does_not_reset_with_changes_or_more_passed(self):
        for index in range(1, 4):
            self.assertFalse(self.observe(step(
                OPS, f'FAILED tests/check.py::test_same\n{index} passed', changed_files=['check.py'],
            )))
        self.assertEqual(self.unit()['same_failure_streak'], 3)
        self.assertEqual(self.tracker.should_pause(OPS)[:2], ('role_stall', 3))
        self.assertFalse(self.tracker.should_block_redundant_ops_retry(OPS, action_mode='ops'))
        self.assertTrue(self.observe(step(CODER, '修复', changed_files=['check.py'])))
        self.assertEqual(self.unit()['total_fail_count'], 0)
        self.assertIsNone(self.tracker.should_pause(OPS))

    def test_failed_signature_change_requires_new_progress(self):
        cases = [
            ('FAILED tests/check.py::test_a', False),
            ('FAILED tests/check.py::test_b', False),
            ('FAILED tests/check.py::test_c', True),
            ('FAILED tests/check.py::test_d', True),
        ]
        for index, (reply, expected) in enumerate(cases):
            meta = {'evidence_keys': ['report']} if index == 2 else {}
            self.assertEqual(self.observe(step(
                OPS, reply, meta=meta, changed_files=['fix.py'] if index == 3 else [],
            )), expected)
        self.assertEqual(self.unit()['stall_count'], 0)

    def test_stale_metric_counts_and_active_slice_evidence_do_not_fake_progress(self):
        for index, count, expected in ((1, 5, False), (2, 3, False), (3, 5, False), (4, 6, True)):
            self.assertEqual(self.observe(step(
                OPS, f'FAILED tests/check.py::test_{index}\n{count} passed',
            )), expected)

    def test_cross_wave_environment_hard_stop_is_scoped_to_a_continuous_blocker(self):
        messages = ['Wave A 无可用云真机', 'Wave B-1 暂无可用设备', 'Wave B-2 no available devices']
        for index, message in enumerate(messages, 1):
            self.assertFalse(self.observe(step(QA, message, slice_label=message.split()[1])))
            self.assertEqual(self.tracker.env_blocker_states['qa']['streak'], index)
            if index == 2:
                self.assertEqual(self.tracker.should_soft_nudge(QA, slice_label='改名')['stall_count'], 2)
                self.tracker.mark_soft_nudged('qa', slice_label='改名')
                self.tracker = round_trip(self.tracker)
                self.assertIsNone(self.tracker.should_soft_nudge(QA, slice_label='又改名'))
        self.assertEqual(self.tracker.should_pause(QA, slice_label='Wave C')[:2], ('role_stall', 3))
        self.assertEqual(len(self.tracker.stall_trace_for(QA, 'role_stall', slice_label='Wave C')), 3)
        self.assertTrue(self.observe(step(QA, '校验通过', slice_label='Wave C', meta={'step_status': 'ok'})))
        self.assertNotIn('qa', self.tracker.env_blocker_states)

    def test_generic_environment_report_cannot_bridge_two_different_devices(self):
        for label, reply in (
            ('A', 'No available devices; device=sample-01'),
            ('B', '无可用设备'),
            ('C', 'No available devices; device=sample-02'),
        ):
            self.assertFalse(self.observe(step(QA, reply, slice_label=label)))
        self.assertEqual(self.tracker.env_blocker_states['qa']['streak'], 1)
        self.assertIsNone(self.tracker.should_pause(QA, slice_label='D'))

    def test_optional_device_skips_in_passing_receipt_do_not_start_a_blocker(self):
        reply = '环境无真机，跳过部分测试；其余单测全部通过。'
        self.assertTrue(self.observe(step(QA, reply)))
        self.assertNotIn('qa', self.tracker.env_blocker_states)
        self.assertFalse(self.observe(step(QA, reply, meta={'step_status': 'blocked'})))
        self.assertEqual(self.tracker.env_blocker_states['qa']['streak'], 1)

    def test_two_levels_allow_targeted_code_repair_from_a_failed_ops_step(self):
        for count in range(1, 4):
            self.assertFalse(self.observe(step(OPS, 'FAILED tests/precision.py::test_rounding', scope=['tests'])))
            if count == 2:
                self.assertEqual(self.tracker.should_soft_nudge(OPS, scope_paths=['tests'])['stall_count'], 2)
                self.assertIsNone(self.tracker.should_pause(OPS, scope_paths=['tests']))
                self.assertIsNone(self.tracker.should_soft_nudge(CODER, scope_paths=['tests/precision.py'], brief='定向修复'))
                self.tracker.mark_soft_nudged(OPS['id'], scope_paths=['tests'])
                self.tracker = round_trip(self.tracker)
                self.assertIsNone(self.tracker.should_soft_nudge(OPS, scope_paths=['tests']))
        self.assertEqual(self.tracker.should_pause(OPS, scope_paths=['tests'])[:2], ('role_stall', 3))
        self.assertIsNone(self.tracker.should_pause(CODER, scope_paths=['tests/precision.py'], brief='定向修复断言精度'))
        self.assertTrue(self.observe(step(CODER, '已修复', scope=['tests/precision.py'], changed_files=['tests/precision.py'])))
        self.assertIsNone(self.tracker.should_pause(OPS, scope_paths=['tests']))

    def test_generic_soft_nudge_and_small_limit_ops_compatibility(self):
        for _ in range(2):
            self.assertFalse(self.observe(step(CODER, '已处理', slice_label='开发')))
        self.assertEqual(self.tracker.should_soft_nudge(CODER, slice_label='开发')['stall_count'], 2)
        self.tracker.mark_soft_nudged(CODER['id'], slice_label='开发')
        self.assertIsNone(self.tracker.should_soft_nudge(CODER, slice_label='开发'))
        self.assertFalse(self.observe(step(CODER, '已处理', slice_label='开发')))
        self.assertEqual(self.tracker.should_pause(CODER, slice_label='开发')[:2], ('role_stall', 3))

        self.tracker = guard.ConvergenceTracker(2)
        for _ in range(2):
            self.assertFalse(self.observe(step(OPS, '1 failed')))
        self.assertTrue(self.tracker.should_block_redundant_ops_retry(OPS, action_mode='ops'))
        self.assertIsNotNone(self.tracker.should_soft_nudge(OPS))
        self.tracker.mark_redundant_ops_nudged(OPS['id'])
        self.tracker = round_trip(self.tracker)
        self.assertIsNone(self.tracker.should_soft_nudge(OPS))
        self.assertFalse(self.tracker.should_block_redundant_ops_retry(OPS, action_mode='ops'))
        self.assertEqual(self.tracker.should_pause(OPS)[:2], ('role_stall', 2))

    def test_wait_and_probe_progress_handle_empty_output_and_phase_changes(self):
        for progress, advancing in (('steps=42', True), ('', False), ('steps=42', False), ('steps=51', True)):
            self.assertEqual(self.observe(step(
                CODER, '已等待 2 分钟', meta={'step_status': 'waiting', 'step_progress': progress},
            )), advancing)
        self.assertEqual(self.unit()['wait_stall_count'], 0)
        probe = {'status': 'timeout', 'label': '扫描', 'stdout': 'queued=42 PID=123 2026-12-15T12:30:00'}
        self.assertTrue(self.tracker.observe_probe(QA, probe))
        self.tracker = round_trip(self.tracker)
        self.assertTrue(self.tracker.observe_probe(QA, dict(probe, stdout='queued=42 PID=321 2026-12-15T12:31:00')))
        self.assertFalse(self.tracker.observe_probe(QA, dict(probe, stdout='queued=20')))
        self.assertFalse(self.tracker.observe_probe(QA, dict(probe, label='复核', stdout='queued=20')))
        self.assertFalse(self.tracker.observe_probe(QA, dict(probe, observed_change=True)))
        self.assertFalse(self.tracker.observe_probe(QA, {'status': 'interrupted'}))
        self.assertEqual(self.tracker.role_wait_stall_counts['qa'], 0)

    def test_probe_continuation_prefixes_preserve_the_wait_streak(self):
        for labels in (
            ('等待队列完成', '继续等待队列完成', '仍然持续等待队列完成'),
            ('waiting for queue', 'still waiting for queue', 'keep on waiting for queue'),
        ):
            with self.subTest(labels=labels):
                tracker = guard.ConvergenceTracker(3)
                for label in labels:
                    self.assertTrue(tracker.observe_probe(QA, {
                        'status': 'timeout', 'label': label, 'stdout': 'queued=8',
                    }))
                self.assertEqual(tracker.should_pause(QA)[:2], ('external_wait_stall', 3))

    def test_soft_nudged_probe_pause_uses_the_probe_trace(self):
        for label in ('等待队列完成', '继续等待队列完成'):
            self.assertTrue(self.tracker.observe_probe(QA, {'status': 'timeout', 'label': label}))
        self.assertEqual(self.tracker.should_soft_nudge(QA)['stall_kind'], 'external_wait_stall')
        self.tracker.mark_soft_nudged(QA['id'])
        self.assertEqual(self.tracker.should_pause(QA, after_soft_nudge=True)[:2], ('external_wait_stall', 2))
        # Other role receipts can replace the generic fallback.
        self.tracker.role_traces[QA['id']] = []
        trace = self.tracker.stall_trace_for(QA, 'external_wait_stall')
        self.assertEqual(trace, self.tracker.probe_states[QA['id']]['trace'])
        self.assertEqual(len(trace), 2)

    def test_renaming_an_unscoped_failure_without_evidence_does_not_make_progress(self):
        for index, brief in enumerate((
            'first attempt validates the precision regression inputs',
            'second plan checks hardware samples and scheduler output',
            'third task inspects presentation assets and localization coverage',
        ), 1):
            self.assertFalse(self.observe(step(
                CODER, f'FAILED tests/test_core.py::test_case_{index}', brief=brief,
            )))
        self.assertEqual(self.unit()['stall_count'], 3)
        self.assertEqual(self.unit()['outcome'], 'fail')

    def test_trace_prefers_verification_then_commit_evidence_and_failure_signature(self):
        receipt = step(CODER, '已提交', changed_files=['a.py', 'b.py'], meta={
            'commit_deltas': [{'sha': 'abcdef0123', 'worktree': None, 'files': ['a.py', 'b.py']}],
        })[-1]
        self.assertEqual(guard.stall_trace_entry(1, CODER, 'pass', receipt)['summary'],
                         '已提交 1 笔 (abcdef0) · 改动 2 个文件')
        self.assertEqual(guard.stall_trace_entry(
            1, CODER, 'pass', dict(receipt, clean_reply='Ran 2 tests in 0.1s\n\nOK'),
        )['summary'], 'Ran 2 tests in 0.1s OK')
        blocked = {'clean_reply': '准备继续', 'reply_meta': {'stderr': 'ValueError: invalid input'}}
        self.assertEqual(guard.stall_trace_entry(1, CODER, 'fail', blocked)['summary'],
                         'ValueError: invalid input')

    def test_rework_advances_only_with_a_relevant_change_and_clears_on_acceptance(self):
        revise = step(REVIEW, '缺少边界校验', slice_label='A', scope=['src/a.py'], verdict='REVISE')
        for count in range(4):
            self.assertFalse(self.observe(revise))
            self.assertEqual(self.tracker.rework_loop_streak, count)
            self.tracker.observe_coordinator_progress(CODER, {'changed_files': ['src/b.py']}, 0)
            self.assertFalse(next(iter(self.tracker.rework_buckets.values()))['reworked_since_revise'])
            self.tracker.observe_coordinator_progress(CODER, {'reply_meta': {
                'commit_deltas': [{'sha': f'abcde0{count}', 'files': ['src/a.py'], 'worktree': '/isolated'}],
            }}, 0)
        self.assertEqual(self.tracker.should_pause(CODER, scope_paths=['src/a.py'])[:2], ('rework_loop', 3))
        self.assertIsNone(self.tracker.should_pause(CODER, scope_paths=['src/b.py']))
        self.tracker.observe_coordinator_progress(CODER, {}, 1)
        self.assertEqual(self.tracker.rework_loop_streak, 0)
        self.assertIsNone(self.tracker.should_pause(CODER, scope_paths=['src/a.py']))

    def test_bound_and_round_trip_with_legacy_checkpoints(self):
        legacy = {'role_stall_counts': {'qa': 2}, 'role_last_step': {'qa': {
            'action_mode': 'ops', 'brief_tokens': [], 'brief_length': 5, 'evidence_keys': None,
            'changed_files': [], 'had_failure': True,
        }}, 'rework_loop_streak': 2, 'last_revise_mention': 'reviewer'}
        self.tracker = guard.ConvergenceTracker(3, resume_state=legacy)
        self.assertTrue(self.tracker.should_block_redundant_ops_retry(QA, action_mode='ops'))
        self.assertEqual(self.tracker.rework_loop_streak, 2)
        self.assertFalse(self.observe(step(QA, '1 failed')))
        self.assertEqual(self.tracker.should_pause(QA)[:2], ('role_stall', 3))
        for index in range(40):
            self.observe(step(CODER, '已处理', slice_label=f'slice {index}',
                              meta={'evidence_keys': [f'metric-{n}' for n in range(40)]}))
        self.tracker = round_trip(self.tracker)
        state = self.tracker.checkpoint_state()
        self.assertLess(len(state['unit_states'][CODER['id']]), 40)
        self.assertEqual(len(state['role_traces'][CODER['id']]), 5)
        self.assertEqual(len(state['role_last_step'][CODER['id']]['evidence_keys']), 16)
        self.tracker.reset_for_phase_transition()
        self.assertEqual(self.tracker.unit_states, {})
        self.assertEqual(self.tracker.rework_buckets, {})
        self.assertEqual(self.tracker.role_last_step, {})

    def test_legacy_soft_nudge_can_be_marked_and_resumed(self):
        self.tracker = guard.ConvergenceTracker(3, resume_state={
            'role_stall_counts': {CODER['id']: 2},
            'role_last_step': {CODER['id']: {'action_mode': 'code', 'slice_label': 'core', 'evidence_keys': None}},
        })
        self.assertIsNotNone(self.tracker.should_soft_nudge(CODER, slice_label='core'))
        self.tracker.mark_soft_nudged(CODER['id'], slice_label='core')
        self.tracker = round_trip(self.tracker)
        self.assertIsNone(self.tracker.should_soft_nudge(CODER, slice_label='core'))
        self.assertFalse(self.observe(step(CODER, '已处理', slice_label='core')))
        self.assertEqual(self.tracker.should_pause(CODER, slice_label='core')[:2], ('role_stall', 3))


class WorkspaceOpsEpisodeTests(unittest.TestCase):
    def test_progressive_external_exempts_only_generic_unit_stalls_and_keeps_sparse_state(self):
        tracker = guard.ConvergenceTracker(3)
        for reason in ('新机缺少增量包', '老机连接超时'):
            tracker.observe_wave([step(OPS, reason, meta={'step_status': 'blocked'})], 0)
        unit = tracker.unit_states[OPS['id']]['default']
        unit['stall_count'] = 3
        self.assertIsNone(tracker.should_soft_nudge(OPS, action_mode='ops'))
        self.assertIsNone(tracker.should_pause(OPS, action_mode='ops'))
        for kind in ('environment', 'wait', 'rework'):
            with self.subTest(kind=kind):
                current = round_trip(tracker)
                if kind == 'environment':
                    current.env_blocker_states[OPS['id']] = {
                        'streak': 2, 'signature': {'label': '同一远端权限不足'}, 'trace': []}
                    expected = 'role_stall'
                elif kind == 'wait':
                    current.unit_states[OPS['id']]['default']['wait_stall_count'] = 2
                    expected = 'external_wait_stall'
                else:
                    current.rework_buckets['default'] = {
                        'key': 'default', 'slice': None, 'files': [], 'streak': 2,
                        'last_revise_mention': REVIEW['mention'], 'trace': []}
                    expected = 'rework_loop'
                role = dict(OPS, permission_mode='write')
                nudge = current.should_soft_nudge(role, action_mode='ops')
                self.assertEqual(nudge['stall_kind'], expected)
                current.mark_soft_nudged(role['id'], nudge=nudge)
                self.assertEqual(current.should_pause(role, action_mode='ops', after_soft_nudge=True)[0], expected)
                if kind == 'environment':
                    current.env_blocker_states[OPS['id']]['streak'] = 3
                elif kind == 'wait':
                    current.unit_states[OPS['id']]['default']['wait_stall_count'] = 3
                else:
                    current.rework_buckets['default']['streak'] = 3
                self.assertIsNone(current.should_soft_nudge(role, action_mode='ops'))
                self.assertEqual(current.should_pause(role, action_mode='ops')[0], expected)
        tracker.probe_states[OPS['id']] = {'stall_count': 3, 'trace': []}
        self.assertEqual(tracker.should_pause(OPS, action_mode='ops')[0], 'external_wait_stall')
        self.assertEqual(tracker.stall_trace_for(QA, 'external_wait_stall'), [])
        self.assertEqual(tracker.stall_trace_for(OPS, 'external_wait_stall'), [])
        self.assertEqual(tracker.stall_trace_for(OPS, 'rework_loop'), [])
        self.assertTrue(tracker.stall_trace_for(QA, 'role_stall'))
        clean = round_trip(guard.ConvergenceTracker(3)).checkpoint_state()
        for key in ('workspace_ops_trace', 'workspace_ops_last_signature',
                    'workspace_ops_external_only', 'external_ops_blocker_streak'):
            self.assertNotIn(key, clean)
        tracker.reset_workspace_ops()
        restored = round_trip(tracker)
        self.assertEqual(restored.workspace_unchanged_ops_failures, 0)
        self.assertEqual(restored.workspace_ops_trace, [])

    def test_parallel_failures_count_once_and_repeated_failures_stop(self):
        tracker = guard.ConvergenceTracker(3)
        wave = [step(OPS, '1 failed'), step(QA, '2 failed')]
        tracker.observe_wave(wave, 0)
        self.assertEqual(tracker.workspace_unchanged_ops_failures, 1)
        self.assertFalse(tracker.should_block_redundant_ops_retry(QA, action_mode='ops'))
        tracker.observe_wave(wave, 0)
        self.assertEqual(tracker.workspace_unchanged_ops_failures, 2)
        tracker = round_trip(tracker)
        self.assertTrue(tracker.should_block_redundant_ops_retry(QA, action_mode='ops'))
        self.assertIn('验证均未通过', tracker.should_soft_nudge(QA, action_mode='ops')['reason'])
        self.assertEqual(len(tracker.stall_trace_for(dict(QA, id='another'), 'role_stall')), 4)

    def test_distinct_external_blockers_progress_until_safety_limit(self):
        tracker = guard.ConvergenceTracker(2)
        for index, reason in enumerate(('新机缺少增量包', '老机连接超时', 'DNS记录尚未同步', '存储桶权限未开通'), 1):
            tracker.observe_wave([step(OPS, reason, meta={'step_status': 'blocked'})], 0)
            tracker = round_trip(tracker)
            self.assertEqual(tracker.workspace_unchanged_ops_failures, 1)
            self.assertEqual(tracker.external_ops_blocker_streak, index)
            if index < 4:
                self.assertFalse(tracker.should_block_redundant_ops_retry(OPS, action_mode='ops'))
                self.assertIsNone(tracker.should_soft_nudge(OPS, action_mode='ops'))
                self.assertIsNone(tracker.should_pause(OPS, action_mode='ops'))
        nudge = tracker.should_soft_nudge(QA, action_mode='ops')
        self.assertTrue(nudge['external_ops_blocker'])
        self.assertIn('连续 4 轮', nudge['reason'])
        self.assertNotIn('ops', nudge['reason'])
        self.assertNotIn('先改码再测', nudge['reason'])
        self.assertIn('存储桶', nudge['reason'])
        self.assertEqual(len(tracker.stall_trace_for(QA, 'role_stall')), 4)
        unlimited = guard.ConvergenceTracker(0, resume_state=tracker.checkpoint_state())
        self.assertFalse(unlimited.should_block_redundant_ops_retry(QA, action_mode='ops'))

    def test_same_external_blocker_or_local_failure_still_stops_in_two_waves(self):
        for reason in ('环境故障', '环境阻塞', '新机缺少增量包', '1 failed', '编译失败', 'build failed', 'compilation error'):
            with self.subTest(reason=reason):
                tracker = guard.ConvergenceTracker(3)
                for role in (OPS, QA):
                    tracker.observe_wave([step(role, reason, meta={'step_status': 'blocked'})], 0)
                self.assertEqual(tracker.workspace_unchanged_ops_failures, 2)
                self.assertTrue(tracker.should_block_redundant_ops_retry(QA, action_mode='ops'))
        tracker = guard.ConvergenceTracker(2)
        for reason in ('编译失败：类型不符', '编译失败：缺少依赖'):
            tracker.observe_wave([step(OPS, reason, meta={'step_status': 'blocked'})], 0)
        self.assertFalse(tracker.workspace_ops_external_only)
        self.assertEqual(tracker.workspace_unchanged_ops_failures, 2)
        for reason in ('build failed: missing package', 'build failed: syntax error'):
            tracker.observe_wave([step(OPS, reason, meta={'step_status': 'blocked'})], 0)
        self.assertFalse(tracker.workspace_ops_external_only)
        self.assertEqual(tracker.workspace_unchanged_ops_failures, 4)

    def test_mixed_parallel_wave_cannot_hide_a_repeated_external_blocker(self):
        tracker = guard.ConvergenceTracker(3)
        tracker.observe_wave([step(OPS, '新机缺少增量包', meta={'step_status': 'blocked'})], 0)
        tracker.observe_wave([step(OPS, 'DNS记录尚未同步', meta={'step_status': 'blocked'}),
                              step(QA, '新机缺少增量包', meta={'step_status': 'blocked'})], 0)
        self.assertEqual(tracker.workspace_unchanged_ops_failures, 2)

    def test_trace_is_redacted_bounded_and_episode_clears_on_success_or_change(self):
        sensitive = 'https://' + 'example.feishu.cn/wiki/' + 'SyntheticPrivateDocument123'
        tracker = guard.ConvergenceTracker(0)
        for index in range(7):
            tracker.observe_wave([step(OPS, f'外部卡点{index}：{sensitive}', meta={'step_status': 'blocked'})], 0)
        self.assertEqual(len(tracker.workspace_ops_trace), 5)
        self.assertNotIn(sensitive, json.dumps(tracker.workspace_ops_trace))
        self.assertNotIn(sensitive, json.dumps(tracker.workspace_ops_last_signature))
        for result in ({'clean_reply': '完成', 'reply_meta': {'step_status': 'ok'}},
                       {'changed_files': ['test.py']}, {'commit_deltas': [{'sha': 'synthetic'}]}):
            resumed = guard.ConvergenceTracker(3, resume_state=tracker.checkpoint_state())
            resumed.observe_wave([(QA, '执行', {}, result)], 0)
            self.assertEqual(resumed.workspace_unchanged_ops_failures, 0)
            self.assertEqual(resumed.external_ops_blocker_streak, 0)
            self.assertEqual(resumed.workspace_ops_trace, [])
            self.assertEqual(resumed.workspace_ops_last_signature, {})
            self.assertFalse(resumed.workspace_ops_external_only)


class WorkspacePathNormalizationTests(unittest.TestCase):
    def test_primitive_full_scope_aliases_and_external_paths(self):
        from tatai.core import teams
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'repo'
            root.mkdir()
            alias = Path(tmp) / 'link'
            alias.symlink_to(root, target_is_directory=True)
            cwd = str(root)
            for raw in [str(root / 'src/a.py'), str(alias / 'src/a.py'), './src/a.py', 'src\\a.py']:
                self.assertEqual(teams.canonicalize_workspace_path(raw, cwd=cwd), 'src/a.py')
            deleted = str(alias / 'src/a.py') + ' (已删除/还原)'
            self.assertEqual(teams.canonicalize_workspace_path(deleted, cwd=cwd), 'src/a.py')
            self.assertEqual(guard.canonicalize_workspace_paths([deleted], cwd=cwd), ['src/a.py (已删除/还原)'])
            for raw in ['.', '*', '**', str(root), str(alias), cwd + '/.']:
                self.assertEqual(guard.normalize_review_rel_paths([raw], cwd=cwd), [])
                self.assertEqual(guard.normalize_review_rel_paths([raw], cwd=cwd, keep_full_scope=True), ['.'])
            external = str(Path(tmp) / 'outside/a.py')
            self.assertEqual(teams.canonicalize_workspace_path(external, cwd=cwd), os.path.realpath(external))
            self.assertEqual(teams.canonicalize_workspace_path(str(alias / 'src/a.py')), str(alias / 'src/a.py'))
            with patch.dict(os.environ, HOME=cwd):
                self.assertEqual(teams.canonicalize_workspace_path('~/src/a.py', cwd=cwd), 'src/a.py')
            for error in (OSError('broken link'), ValueError('bad path')):
                with patch.object(teams.os.path, 'realpath', side_effect=error):
                    self.assertEqual(teams.canonicalize_workspace_path('/outside/a.py', cwd=cwd), '/outside/a.py')
            for raw in ['~tower-nonexistent-account/a.py', '/bad\0path']:
                with patch.object(teams.os.path, 'realpath') as resolve:
                    self.assertEqual(teams.canonicalize_workspace_path(raw, cwd=cwd), raw)
                    resolve.assert_not_called()
            self.assertEqual(guard.normalize_review_rel_paths('./src/a.py;src/a.py;**'), ['src/a.py'])

    def test_step_changes_canonicalize_commits_dedupe_and_filter_doc_fetch(self):
        with tempfile.TemporaryDirectory() as tmp:
            cwd = str(Path(tmp) / 'repo')
            tracked = 'doc-fetch-resources/kept.xml'
            result = {'changed_files': ['./src/a.py', tracked], 'external_changed_files': [
                cwd + '/src/a.py', cwd + '/doc-fetch-resources/untracked.xml',
            ], 'reply_meta': {
                'tracked_doc_fetch_paths': [cwd + '/' + tracked],
                'commit_deltas': [{'sha': 'x', 'worktree': cwd, 'files': ['src/a.py', 'src/deleted.py (已删除/还原)']},
                                  {'sha': 'y', 'worktree': str(Path(tmp) / 'other'), 'files': ['ext.py']}],
            }}
            self.assertEqual(guard.step_changed_files(result, cwd=cwd), [
                'src/a.py', tracked, 'src/deleted.py (已删除/还原)',
                os.path.realpath(str(Path(tmp) / 'other/ext.py')),
            ])
            self.assertEqual(guard._review_changed_files(result, cwd=cwd), [
                'src/a.py', tracked, 'src/deleted.py', os.path.realpath(str(Path(tmp) / 'other/ext.py')),
            ])
            self.assertIn(cwd + '/src/a.py', guard.step_changed_files(result))
