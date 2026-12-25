"""Tests for Workstream 1B:
1. `turn_start_seq` & `final_gate_state` preservation across service restart + retry.
2. Parallel fan-out for non-conflicting multi-delegations, `active_roles`, partial pauses,
   convergence guard ordering, and multi-worker `interrupt_team_session`.
3. Layered `session_policy` (`auto` / `reuse` / `fresh`), `fresh="true"` delegate attribute,
   and `reuse_within_turn` cross-turn high-context rotation.
4. Human-precondition acceptance metadata, SQLite migration, and non-destructive
   `lead` prompt v4 migration.
"""
from functools import partial
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
from threading import Barrier, Event, Lock
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

import confirmation_gate
import followup_outbox
import session_hosts
from tatai import paths
from tatai.core import board as core_board
from tatai.core import final_gate, goal_ledger, team_orchestrator, teams
from tatai.web import handler as web_handler


def _wait_until(predicate, timeout=6.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.025)
    return bool(predicate())


class ConvergenceTrackerTests(unittest.TestCase):
    @staticmethod
    def _external_poll(wave, *, steps=100, progress=None, status='waiting', files=(), slice_name='poll'):
        role = dict(id='coder', name='开发', mention='coder', permission_mode='write', action_mode='code')
        timestamp = f'2026-12-{wave:02d}T20:0{wave}:15+08:00'
        snapshot = f'/tmp/cloud-check/202612{wave:02d}-200{wave}15/summary.json'
        meta = {'step_status': status, 'evidence_paths': [snapshot]}
        if progress is not None:
            meta['step_progress'] = progress
        return role, '巡检外部作业并在释放并发槽位后补交', {'wave_number': wave, 'slice': slice_name}, {
            'changed_files': list(files), 'reply_meta': meta,
            'clean_reply': (
                f'Q1 running，steps={steps}\n第 {wave} 轮，round #{wave}，{timestamp}，'
                f'已等待 {wave} 分钟 3 秒，elapsed_ms={wave * 60000}\n证据：`{snapshot}`'
            ),
        }

    def test_external_wait_progress_is_productive_for_a_writer_without_changes(self):
        for explicit in (True, False):
            with self.subTest(explicit=explicit):
                tracker = team_orchestrator._ConvergenceTracker(3)
                for wave, steps in enumerate((100, 134, 145, 148), 1):
                    step = self._external_poll(wave, steps=steps, progress=f'Q1 steps={steps}' if explicit else None)
                    self.assertTrue(tracker.observe_wave([step], 0))
                    self.assertIsNone(tracker.should_pause(step[0]))
                    self.assertEqual(tracker.role_stall_counts['coder'], 0)
                    self.assertEqual(tracker.role_wait_stall_counts['coder'], 0)
                trace = tracker.stall_trace_for(step[0], 'external_wait_stall')
                self.assertEqual([entry['outcome'] for entry in trace], ['waiting'] * 4)
                self.assertTrue(all(entry['summary'].startswith('等待外部依赖推进') for entry in trace))

    def test_external_wait_stalls_with_unchanged_progress_and_resumes_from_checkpoint(self):
        for explicit in (True, False):
            with self.subTest(explicit=explicit):
                legacy = {'role_stall_counts': {'coder': 2}, 'role_last_step': {'coder': {'changed_files': []}}}
                tracker = team_orchestrator._ConvergenceTracker(3, resume_state=legacy)
                self.assertEqual(tracker.role_wait_stall_counts, {})
                for wave in range(1, 5):
                    # Unicode width, case and whitespace changes are immaterial for explicit progress.
                    progress = ('Ｑ１  RUNNING' if wave % 2 else 'q1 running') if explicit else None
                    step = self._external_poll(wave, progress=progress)
                    self.assertEqual(tracker.observe_wave([step], 0), wave == 1)
                    self.assertEqual(tracker.role_stall_counts['coder'], wave - 1)
                    self.assertEqual(tracker.role_wait_stall_counts['coder'], wave - 1)
                    if wave == 3:
                        state = json.loads(json.dumps(tracker.checkpoint_state()))
                        tracker = team_orchestrator._ConvergenceTracker(3, resume_state=state)
                        self.assertEqual(tracker.checkpoint_state(), state)
                kind, count, reason = tracker.should_pause(step[0])
                self.assertEqual((kind, count), ('external_wait_stall', 3))
                self.assertIn('外部依赖连续 3 轮无进度变化', reason)
                trace = tracker.stall_trace_for(step[0], kind)
                self.assertEqual([entry['outcome'] for entry in trace], ['waiting', 'wait_stall', 'wait_stall', 'wait_stall'])
                self.assertTrue(trace[-1]['summary'].startswith('外部依赖无进度变化'))

    def test_external_wait_stops_on_mixed_hard_failures_at_role_limit(self):
        tracker = team_orchestrator._ConvergenceTracker(3)
        for wave, status in enumerate(('waiting', 'waiting', 'failed', 'waiting'), 1):
            step = self._external_poll(wave, progress='steps=100', status=status)
            self.assertEqual(tracker.observe_wave([step], 0), wave == 1)
            self.assertEqual(tracker.role_stall_counts['coder'], wave - 1)
            self.assertEqual(tracker.role_wait_stall_counts['coder'], 1 if wave in (2, 4) else 0)
        self.assertEqual(tracker.should_pause(step[0])[:2], ('role_stall', 3))
        self.assertEqual([entry['outcome'] for entry in tracker.stall_trace_for(step[0], 'role_stall')],
                         ['waiting', 'wait_stall', 'fail', 'wait_stall'])
        self.assertTrue(tracker.observe_wave([self._external_poll(5, slice_name='next-external-job')], 0))
        self.assertIsNone(tracker.should_pause(step[0]))

    def test_parallel_write_and_review_preserve_the_waiting_roles_baseline(self):
        tracker = team_orchestrator._ConvergenceTracker(3)
        writer = dict(id='writer', permission_mode='write')
        reviewer = dict(id='reviewer', review_gate=True)
        for wave in range(1, 5):
            poll = self._external_poll(wave)
            steps = [
                poll,
                (writer, f'变更 {wave}', {}, {'clean_reply': '完成', 'changed_files': [f'{wave}.py']}),
                (reviewer, '审查', {}, {'clean_reply': '通过', 'verdict': 'PASS'}),
            ]
            self.assertTrue(tracker.observe_wave(steps, 0))
            self.assertEqual(tracker.role_wait_stall_counts['coder'], wave - 1)
        self.assertEqual(tracker.should_pause(poll[0])[:2], ('external_wait_stall', 3))
        tracker.observe_coordinator_progress(writer, {'changed_files': ['main.py']}, 0)
        self.assertEqual(tracker.role_wait_stall_counts, {})

    def test_same_role_waiting_and_ok_steps_preserve_partial_progress(self):
        tracker = team_orchestrator._ConvergenceTracker(3)
        for wave, files in enumerate((['a.py'], [], ['a.py'], []), 1):
            poll = self._external_poll(wave, progress='steps=100')
            work = poll[0], '完成独立修改', {'slice': 'code'}, {
                'clean_reply': '完成', 'changed_files': files, 'reply_meta': {'step_status': 'ok'},
            }
            self.assertEqual(tracker.observe_wave([work, poll], 0), bool(files))
            self.assertEqual(tracker.role_stall_counts['coder'], wave - 1)
            self.assertEqual(tracker.role_wait_stall_counts['coder'], wave - 1)
        self.assertIsNone(tracker.should_pause(poll[0], slice_label='code'))
        self.assertEqual(tracker.should_pause(poll[0], slice_label='poll')[:2], ('external_wait_stall', 3))
        self.assertEqual([entry['outcome'] for entry in tracker.stall_trace_for(
            poll[0], 'external_wait_stall', slice_label='poll',
        )], ['waiting', 'wait_stall', 'wait_stall', 'wait_stall'])

    def test_external_wait_fallback_is_empty_when_receipt_contains_only_noise(self):
        for text in ('2026/12/08 21:06 UTC+0800 第 7 次 已等待约 5 分钟',
                     'round #7\n21:06:15 CST\nwaited 1m30s',
                     '等待时长=10\nelapsed_ms=10000\nwaiting for 00:10'):
            with self.subTest(text=text):
                self.assertEqual(team_orchestrator._external_progress_fingerprint({'clean_reply': text}), '')

    def test_external_wait_fallback_preserves_counts_but_ignores_durations(self):
        for before, after, progressed in (
            ('等待 3 个任务完成', '等待 2 个任务完成', True),
            ('waiting for 3 jobs', 'waiting for 2 jobs', True),
            ('waiting for 3/5 checks', 'waiting for 2/5 checks', True),
            ('等待 10 分钟', '等待 15 分钟', False),
            ('waiting for 10s', 'waiting for 20s', False),
        ):
            with self.subTest(before=before, after=after):
                tracker = team_orchestrator._ConvergenceTracker(3)
                first = self._external_poll(1)
                first[3]['clean_reply'] = before
                self.assertTrue(tracker.observe_wave([first], 0))
                second = self._external_poll(2)
                second[3]['clean_reply'] = after
                self.assertEqual(tracker.observe_wave([second], 0), progressed)
                self.assertEqual(tracker.role_wait_stall_counts['coder'], 0 if progressed else 1)
                trace = tracker.stall_trace_for(second[0], 'external_wait_stall')
                self.assertEqual(trace[-1]['outcome'], 'waiting' if progressed else 'wait_stall')

    def test_external_wait_empty_poll_keeps_last_known_progress_until_pause(self):
        tracker = team_orchestrator._ConvergenceTracker(3)
        for wave, progress in enumerate(('steps=100', None, 'steps=100', None), 1):
            step = self._external_poll(wave, progress=progress)
            if progress is None:
                step[3]['clean_reply'] = f'第 {wave} 轮\n2026/12/08 21:06 CST\n已等待 {wave} 分钟'
            self.assertEqual(tracker.observe_wave([step], 0), wave == 1)
            self.assertEqual(tracker.role_last_step['coder']['progress_fingerprint'], 'explicit:steps=100')
            self.assertEqual(tracker.role_stall_counts['coder'], wave - 1)
            self.assertEqual(tracker.role_wait_stall_counts['coder'], wave - 1)
        self.assertEqual(tracker.should_pause(step[0])[:2], ('external_wait_stall', 3))
        trace = tracker.stall_trace_for(step[0], 'external_wait_stall')
        self.assertEqual([entry['outcome'] for entry in trace], ['waiting'] + ['wait_stall'] * 3)

    def test_empty_wave_updates_acceptance_baseline_without_counting_as_progress(self):
        tracker = team_orchestrator._ConvergenceTracker(0, resume_state={
            'role_stall_counts': {'ops': 2}, 'rework_loop_streak': 1, 'last_revise_mention': 'reviewer',
        })
        self.assertFalse(tracker.observe_wave([], 1))
        state = tracker.checkpoint_state()
        self.assertEqual(state['passed_acceptance_count'], 1)
        self.assertEqual(state['role_stall_counts'], {})
        self.assertEqual(state['rework_loop_streak'], 0)
        coder = dict(id='coder', permission_mode='write')
        empty_write = [(coder, '修复逻辑', {}, {'changed_files': [], 'clean_reply': '已处理'})]
        self.assertFalse(tracker.observe_wave(empty_write, 1))
        self.assertTrue(tracker.observe_wave(empty_write, 2))

    def test_coordinator_only_records_acceptance_or_actual_writes(self):
        tracker = team_orchestrator._ConvergenceTracker(3, resume_state={
            'role_stall_counts': {'lead': 1, 'ops': 2, 'qa': 2},
            'role_last_step': {'lead': {'changed_files': []}, 'ops': {'changed_files': []}},
            'rework_loop_streak': 2, 'last_revise_mention': 'reviewer',
        })
        lead = dict(id='lead', permission_mode='write')
        tracker.observe_coordinator_progress(lead, {'changed_files': []}, 0)
        tracker.observe_coordinator_progress(lead, {
            'changed_files': ['other.py'], 'reply_meta': {'permission_mode': 'read_only'},
        }, 0)
        self.assertEqual(tracker.role_stall_counts, {'lead': 1, 'ops': 2, 'qa': 2})
        self.assertEqual(tracker.role_last_step, {'lead': {'changed_files': []}, 'ops': {'changed_files': []}})
        tracker.observe_coordinator_progress(lead, {'changed_files': ['main.py']}, 0)
        self.assertEqual(tracker.role_stall_counts, {'lead': 1})
        self.assertEqual(tracker.role_last_step, {'lead': {'changed_files': []}})
        self.assertEqual(tracker.rework_loop_streak, 2)

    def test_external_writes_progress_only_when_paths_advance(self):
        tracker = team_orchestrator._ConvergenceTracker(2)
        coder = dict(id='coder', name='开发', mention='coder', permission_mode='write')

        def observe(*paths):
            return tracker.observe_wave([(coder, '修改外部仓库', {}, {
                'clean_reply': '已处理。', 'changed_files': [],
                'reply_meta': {'scoped_changed_files': [], 'external_changed_files': list(paths)},
            })], 0)

        self.assertTrue(observe('/other/a.py'))
        self.assertTrue(observe('/other/b.py'))
        self.assertFalse(observe('/other/b.py (已删除/还原)'))
        self.assertEqual(tracker.role_stall_counts['coder'], 1)
        self.assertFalse(observe())
        self.assertEqual(tracker.should_pause(coder)[:2], ('role_stall', 2))
        lead = dict(id='lead', permission_mode='write')
        tracker.observe_coordinator_progress(lead, {'changed_files': [], 'external_changed_files': ['/other/c.py']}, 0)
        self.assertEqual(tracker.role_stall_counts, {})
        tracker.observe_coordinator_progress(lead, {'changed_files': []}, 1)
        self.assertEqual(tracker.role_stall_counts, {})
        self.assertEqual(tracker.role_last_step, {})
        self.assertEqual((tracker.rework_loop_streak, tracker.last_revise_mention), (0, ''))

    def test_writer_progress_on_disjoint_files_clears_stale_stalls(self):
        tracker = team_orchestrator._ConvergenceTracker(3)
        coder = dict(id='coder', permission_mode='write')
        tracker.observe_wave([(coder, '阶段一', {}, {'changed_files': ['a.py'], 'clean_reply': '执行退出码 3'})], 0)
        self.assertEqual(tracker.role_stall_counts, {'coder': 1})
        tracker.role_stall_counts['ops'] = 2  # Old state can have a count without a matching prior step.
        tracker.observe_wave([(coder, '阶段二', {}, {'changed_files': ['b.py'], 'clean_reply': '已实现并通过'})], 0)
        self.assertEqual(tracker.role_stall_counts, {'coder': 0})

    def test_acceptance_progress_does_not_clear_a_concurrent_failure(self):
        tracker = team_orchestrator._ConvergenceTracker(3, resume_state={
            'role_stall_counts': {'ops': 1}, 'rework_loop_streak': 1, 'last_revise_mention': 'reviewer',
        })
        coder = dict(id='coder', permission_mode='write')
        ops = dict(id='ops', permission_mode='standard')
        steps = [
            (coder, '实现另一项检查', {}, {'changed_files': ['checks.py'], 'clean_reply': '已实现'}),
            (ops, '执行回测', {}, {'clean_reply': '回归失败'}),
        ]

        self.assertTrue(tracker.observe_wave(steps, 1))
        self.assertEqual(tracker.passed_acceptance_count, 1)
        self.assertEqual(tracker.role_stall_counts, {'coder': 0, 'ops': 2})
        self.assertEqual((tracker.rework_loop_streak, tracker.last_revise_mention), (0, ''))

    def test_writer_same_file_distinct_phase_or_post_failure_fix_is_not_stalled(self):
        tracker = team_orchestrator._ConvergenceTracker(3)
        coder = dict(id='coder', name='开发', mention='coder', permission_mode='write', action_mode='code')
        # 1) Distinct phase (different slice) touching the same core file -> productive, not stalled
        self.assertTrue(tracker.observe_wave([
            (coder, '阶段一实现基础状态机', {'slice': 'phase-1', 'scope': ['core.py']},
             {'changed_files': ['core.py'], 'clean_reply': '完成阶段一'}),
        ], 0))
        self.assertTrue(tracker.observe_wave([
            (coder, '阶段二补充收敛统计', {'slice': 'phase-2', 'scope': ['core.py']},
             {'changed_files': ['core.py'], 'clean_reply': '完成阶段二'}),
        ], 0))
        self.assertEqual(tracker.role_stall_counts['coder'], 0)

        # 2) Same task without prior failure repeating the same file -> stalled
        self.assertFalse(tracker.observe_wave([
            (coder, '阶段二补充收敛统计', {'slice': 'phase-2', 'scope': ['core.py']},
             {'changed_files': ['core.py'], 'clean_reply': '再次修改同一文件'}),
        ], 0))
        self.assertEqual(tracker.role_stall_counts['coder'], 1)

        # 3) Previous step failed -> clean fix modifying the same file resets stall
        self.assertFalse(tracker.observe_wave([
            (coder, '阶段二补充收敛统计', {'slice': 'phase-2', 'scope': ['core.py']},
             {'changed_files': ['core.py'], 'clean_reply': '1 failed, 3 passed'}),
        ], 0))
        self.assertEqual(tracker.role_stall_counts['coder'], 2)
        self.assertTrue(tracker.observe_wave([
            (coder, '阶段二补充收敛统计', {'slice': 'phase-2', 'scope': ['core.py']},
             {'changed_files': ['core.py'], 'clean_reply': '已修复，Ran 4 tests in 0.1s OK'}),
        ], 0))
        self.assertEqual(tracker.role_stall_counts['coder'], 0)

    def test_parallel_partial_progress_exempts_wave_while_tracking_stalled_role(self):
        # 1) Same role with two parallel slices: slice A succeeds, slice B fails -> wave productive, role stall increments
        tracker = team_orchestrator._ConvergenceTracker(3)
        coder = dict(id='coder', name='开发', mention='coder', permission_mode='write', action_mode='code')
        self.assertTrue(tracker.observe_wave([
            (coder, '实现切片 A', {'slice': 'A', 'scope': ['a.py']},
             {'changed_files': ['a.py'], 'clean_reply': '切片 A 完成'}),
            (coder, '实现切片 B', {'slice': 'B', 'scope': ['b.py']},
             {'changed_files': ['b.py'], 'clean_reply': 'FAILED (failures=1)'}),
        ], 0))
        self.assertEqual(tracker.role_stall_counts['coder'], 1)

        # 2) The empty write stalls its own slice while the other slice advances.
        self.assertTrue(tracker.observe_wave([
            (coder, '实现切片 C', {'slice': 'C', 'scope': ['c.py']},
             {'changed_files': ['c.py'], 'clean_reply': '切片 C 完成'}),
            (coder, '实现切片 D', {'slice': 'D', 'scope': ['d.py']},
             {'changed_files': [], 'clean_reply': '切片 D 未改动'}),
        ], 0))
        self.assertEqual(tracker.role_stall_counts['coder'], 1)

        # 3) All slices fail/empty -> wave NOT productive
        self.assertFalse(tracker.observe_wave([
            (coder, '实现切片 E', {'slice': 'E', 'scope': ['e.py']},
             {'changed_files': [], 'clean_reply': '未改动'}),
            (coder, '实现切片 F', {'slice': 'F', 'scope': ['f.py']},
             {'changed_files': ['f.py'], 'clean_reply': '1 failed'}),
        ], 0))
        self.assertEqual(tracker.role_stall_counts['coder'], 1)
        self.assertIsNone(tracker.should_pause(coder, slice_label='F', scope_paths=['f.py']))

        # 4) review_gate REVISE forces wave non-productive even when another role progresses
        reviewer = dict(id='reviewer', name='审查', mention='reviewer', permission_mode='read_only', review_gate=True)
        self.assertFalse(tracker.observe_wave([
            (coder, '实现切片 G', {'slice': 'G', 'scope': ['g.py']},
             {'changed_files': ['g.py'], 'clean_reply': '切片 G 完成'}),
            (reviewer, '审查', {}, {'clean_reply': '需要返修', 'verdict': 'REVISE'}),
        ], 0))
        self.assertEqual(tracker.role_stall_counts['coder'], 0)
        self.assertEqual(tracker.role_stall_counts['reviewer'], 0)

    def test_clean_retries_need_a_distinct_phase_to_reset_stall(self):
        tracker = team_orchestrator._ConvergenceTracker(2)
        role = dict(id='ops', mention='ops', name='排障回测', permission_mode='standard', action_mode='ops')
        brief = '请先检查生产机反向代理重载权限'
        dispatch = {'slice': '代理', 'scope': ['service/proxy']}
        result = {'clean_reply': '检查完成，无错误'}
        tracker.observe_wave([(role, brief, dispatch, result)], 0)
        previous = tracker.role_last_step['ops']
        for text, mode, label, scope, distinct in (
            ('再跑一次', 'ops', '代理', ['service/proxy'], False),
            ('检查生产机反向代理重载权限。', 'ops', '代理', ['service/proxy/reload.conf'], False),
            ('采集固件下载测速期间的吞吐变化', 'ops', '代理', ['service/proxy'], True),
            ('重测', 'research', '代理', ['service/proxy'], True),
            ('重测', 'ops', '构建', ['service/proxy'], True),
            ('重测', 'ops', '代理', ['service/build'], True),
        ):
            with self.subTest(text=text, mode=mode, label=label, scope=scope):
                self.assertEqual(team_orchestrator._is_distinct_phase_brief(
                    previous, text, action_mode=mode, slice_label=label, scope_paths=scope,
                ), distinct)

        for retry in ('重测', '再跑一次'):
            self.assertIsNone(tracker.should_pause(role))
            tracker.observe_wave([(role, retry, dispatch, result)], 0)
        self.assertEqual(tracker.should_pause(role)[:2], ('role_stall', 2))

    def test_clean_revision_after_failure_resets_consecutive_stalls(self):
        tracker = team_orchestrator._ConvergenceTracker(3)
        role = dict(id='operator', mention='operator', name='电脑操作员', permission_mode='read_only')
        brief = '按照终验打回的范围返修并复核桌面交互'
        for reply, productive, count, outcome in (
            ('检查失败：夹具缺少初始化字段', False, 1, 'fail'),
            ('已完成补测，全部通过', True, 0, 'pass'),
            ('等待渲染超时，补测未完成', False, 1, 'fail'),
        ):
            self.assertEqual(tracker.observe_wave([(role, brief, {}, {'clean_reply': reply})], 0), productive)
            self.assertEqual(tracker.role_stall_counts['operator'], count)
            self.assertEqual(tracker.role_last_step['operator']['had_failure'], outcome == 'fail')
            self.assertEqual(tracker.stall_trace_for(role, 'role_stall')[-1]['outcome'], outcome)
            self.assertIsNone(tracker.should_pause(role))

    def test_new_evidence_resets_stalls_and_reused_paths_still_repeat(self):
        tracker = team_orchestrator._ConvergenceTracker(2)
        role = dict(id='qa', mention='qa', name='App 测试员', permission_mode='standard')

        def observe(reply='验收通过。截图：`./.ui-audit/desktop.png`', **result):
            return tracker.observe_wave([(role, '原样重测同一项验收', {}, {'clean_reply': reply, **result})], 0)

        self.assertTrue(observe())
        self.assertFalse(observe('验收通过。[桌面截图](.ui-audit/desktop.png)'))
        evidence = '.ui-audit/移动端 截图.png'
        self.assertTrue(observe(f'验收通过。[移动端截图](<{evidence}>)',
                                reply_meta={'screenshot_paths': [evidence]},
                                changed_files=['.ui-audit/desktop.png']))
        self.assertEqual(tracker.role_stall_counts['qa'], 0)
        self.assertEqual(set(tracker.role_last_step['qa']['evidence_keys']), {evidence, '.ui-audit/desktop.png'})
        for _ in range(2):
            self.assertFalse(observe(reply_meta={'artifact_paths': [evidence]}))
        self.assertEqual(tracker.should_pause(role)[:2], ('role_stall', 2))
        self.assertTrue(observe(changed_files=['.ui-audit/report.pdf']))
        self.assertIsNone(tracker.should_pause(role))

    def test_trace_is_bounded_and_round_trips_from_legacy_checkpoint(self):
        legacy = {'role_stall_counts': {'reviewer': 1}, 'rework_loop_streak': 1, 'last_revise_mention': 'reviewer',
                  'passed_acceptance_count': 1}
        tracker = team_orchestrator._ConvergenceTracker(3, resume_state=legacy)
        role = dict(id='reviewer', mention='reviewer', name='审查', permission_mode='read_only', review_gate=True)
        coder = dict(id='coder', mention='coder', permission_mode='write')
        self.assertEqual(tracker.stall_trace_for(role, 'role_stall'), [])
        self.assertEqual(tracker.stall_trace_for(role, 'rework_loop'), [])
        bucket = tracker.checkpoint_state()['rework_buckets']['default']
        self.assertTrue(bucket['pending_rework'])
        self.assertTrue(bucket['reworked_since_revise'])
        result = {
            'clean_reply': '<tower-test>无关标签正文</tower-test>\n  校验失败：  ' + '缺少证据' * 30,
            'verdict': 'REVISE',
            'reply_meta': {'step_status': 'failed'},
            'changed_files': [f'.ui-audit/check-{index:02}.png' for index in range(20)],
        }
        for wave in range(1, 8):
            if wave > 1:
                tracker.observe_wave([(coder, '返修', {'wave_number': 2 * wave - 1}, {
                    'clean_reply': '已修改', 'changed_files': ['src/review.py'],
                })], 1)
            tracker.observe_wave([(role, '复审', {'wave_number': 2 * wave}, result)], 1)
            self.assertEqual(tracker.rework_loop_streak, 1 + wave)
        state = json.loads(json.dumps(tracker.checkpoint_state(), ensure_ascii=False))
        restored = team_orchestrator._ConvergenceTracker(3, resume_state=state)
        self.assertEqual(restored.checkpoint_state(), state)
        self.assertEqual(len(restored.role_last_step['reviewer']['evidence_keys']), 16)
        for stall_kind in ('role_stall', 'rework_loop'):
            trace = restored.stall_trace_for(role, stall_kind)
            self.assertEqual([entry['round'] for entry in trace], [6, 8, 10, 12, 14])
            for entry in trace:
                self.assertEqual((entry['role_id'], entry['role_mention'], entry['outcome']), ('reviewer', 'reviewer', 'fail'))
                self.assertTrue(entry['summary'].startswith('校验失败： 缺少证据'))
                self.assertEqual(len(entry['summary']), 88)
        restored.reset_for_phase_transition('final_gate_reject')
        self.assertEqual(restored.checkpoint_state(), {
            'role_stall_counts': {}, 'role_wait_stall_counts': {}, 'role_last_step': {},
            'rework_loop_streak': 0, 'last_revise_mention': '',
            'passed_acceptance_count': 1, 'role_traces': {}, 'rework_trace': [], 'rework_buckets': {},
        })

    def test_implicit_review_files_isolate_buckets_and_only_overlapping_edits_enable_rework(self):
        tracker = team_orchestrator._ConvergenceTracker(2)
        reviewer = dict(id='reviewer', mention='reviewer', name='审查', permission_mode='read_only', review_gate=True)
        lead = dict(id='lead', mention='lead', permission_mode='write')
        coder = dict(id='coder', mention='coder', name='研发', permission_mode='write')

        def review(*files, verdict='REVISE', reply='核对完成', **dispatch):
            return reviewer, '核对文件改动', dict(reviewed_files=list(files), **dispatch), {
                'clean_reply': reply, 'verdict': verdict,
            }

        def buckets():
            return {tuple(b['files']): b for b in tracker.checkpoint_state()['rework_buckets'].values()}

        for files in (['./src/anchors.py'], ['src\\backfetch.py'], ['src/benchmark.py']):
            self.assertFalse(tracker.observe_wave([review(*files, review_slice_key='default')], 0))
            self.assertEqual(tracker.role_stall_counts['reviewer'], 0)
        self.assertEqual(set(buckets()), {('src/anchors.py',), ('src/backfetch.py',), ('src/benchmark.py',)})
        self.assertTrue(all(bucket['streak'] == 0 and not bucket['reworked_since_revise'] for bucket in buckets().values()))

        benchmark = ('src/benchmark.py',)
        for path in ['src/other.py', '/tmp/outside.py']:
            tracker.observe_coordinator_progress(lead, {'changed_files': [path]}, 0)
            self.assertFalse(buckets()[benchmark]['reworked_since_revise'])
            self.assertFalse(tracker.observe_wave([review(*benchmark)], 0))
        self.assertEqual(tracker.should_pause(reviewer, scope_paths=benchmark)[:2], ('role_stall', 2))
        self.assertIsNone(tracker.should_pause(reviewer, scope_paths=['src/anchors.py']))
        self.assertEqual(tracker.rework_loop_streak, 0)
        self.assertEqual([entry['outcome'] for entry in tracker.stall_trace_for(reviewer, 'role_stall')][-2:],
                         ['repeat', 'repeat'])

        tracker.observe_wave([review(*benchmark, reply='新证据 `audit/benchmark.log`')], 0)
        self.assertEqual(tracker.role_stall_counts['reviewer'], 0)
        tracker.observe_wave([review('src/anchors.py')], 0)
        tracker.observe_wave([review(*benchmark)], 0)
        self.assertIsNone(tracker.should_pause(reviewer, scope_paths=benchmark))
        tracker.observe_wave([review(*benchmark)], 0)
        self.assertEqual(tracker.should_pause(reviewer, scope_paths=benchmark)[:2], ('role_stall', 2))
        tracker.observe_wave([review('src/anchors.py')], 0)

        tracker.observe_wave([(coder, '返修评测', {}, {
            'changed_files': ['src/benchmark.py'], 'clean_reply': '已修改',
        })], 0)
        self.assertTrue(buckets()[benchmark]['reworked_since_revise'])
        state = json.loads(json.dumps(tracker.checkpoint_state()))
        tracker = team_orchestrator._ConvergenceTracker(2, resume_state=state)
        self.assertEqual(tracker.checkpoint_state(), state)
        self.assertIsNone(tracker.should_pause(reviewer, scope_paths=benchmark))
        self.assertEqual(tracker.should_pause(reviewer, scope_paths=['src/anchors.py'])[:2], ('role_stall', 2))
        tracker.observe_wave([review(*benchmark, slice='renamed')], 0)
        self.assertEqual(buckets()[benchmark]['streak'], 1)
        self.assertFalse(buckets()[benchmark]['reworked_since_revise'])
        self.assertEqual(tracker.role_stall_counts['reviewer'], 0)

        tracker.observe_coordinator_progress(lead, {'changed_files': ['src/backfetch.py']}, 0)
        self.assertTrue(buckets()[('src/backfetch.py',)]['reworked_since_revise'])
        self.assertFalse(tracker.observe_wave([
            review('src/backfetch.py', verdict='PASS'), review(*benchmark, slice='renamed'),
        ], 0))
        self.assertEqual(set(buckets()), {('src/anchors.py',), benchmark})
        self.assertEqual(buckets()[benchmark]['streak'], 1)
        self.assertTrue(tracker.observe_wave([review(verdict='PASS')], 0))
        self.assertEqual(buckets(), {})

    def test_same_slice_label_with_disjoint_review_files_starts_separate_rework(self):
        tracker = team_orchestrator._ConvergenceTracker(2)
        reviewer = dict(id='reviewer', mention='reviewer', name='审查', permission_mode='read_only', review_gate=True)
        lead = dict(id='lead', mention='lead', permission_mode='write')
        result = {'clean_reply': '需修改', 'verdict': 'REVISE'}

        tracker.observe_wave([(reviewer, '审查', {'slice': 'core', 'scope': ['src/a.py']}, result)], 0)
        tracker.observe_coordinator_progress(lead, {'changed_files': ['src/a.py']}, 0)
        tracker.observe_wave([(reviewer, '审查', {'slice': 'core', 'scope': ['src/b.py']}, result)], 0)
        tracker.observe_wave([(reviewer, '复审', {'slice': 'core', 'scope': ['src/a.py']}, result)], 0)
        self.assertEqual(
            {tuple(b['files']): b['streak'] for b in tracker.rework_buckets.values()},
            {('src/a.py',): 1, ('src/b.py',): 0},
        )
        tracker.observe_coordinator_progress(lead, {'changed_files': ['src/a.py']}, 0)
        tracker.observe_wave([(reviewer, '复审', {'slice': 'renamed', 'scope': ['src/a.py']}, result)], 0)
        for scope in ('src/a.py', 'src', '**', None):
            self.assertEqual(tracker.should_pause(lead, scope_paths=scope)[:2], ('rework_loop', 2))
            self.assertEqual(len(tracker.stall_trace_for(lead, 'rework_loop', scope_paths=scope)), 3)
        self.assertIsNone(tracker.should_pause(lead, slice_label='core', scope_paths=['src/b.py']))
        self.assertEqual(tracker.stall_trace_for(lead, 'rework_loop', scope_paths=['other.py']), [])
        tracker.observe_wave([(reviewer, '复审', {'slice': 'core', 'scope': ['src/a.py']}, result)], 1)
        self.assertEqual(tracker.checkpoint_state()['rework_buckets'], {})

    def test_evidence_window_closes_bypasses_diffs_unsliced_and_handles_none_legacy_state(self):
        role = dict(id='qa', mention='qa', name='App 测试员', permission_mode='standard')
        brief = '原样重测同一项验收'

        def step(paths=(), step_brief=brief):
            return [(role, step_brief, {}, {'clean_reply': '验收通过', 'reply_meta': {'artifact_paths': list(paths)}})]

        # 1) Alternating subset bypass: a.png,b.png -> a.png -> b.png still triggers stall
        tracker = team_orchestrator._ConvergenceTracker(2)
        self.assertTrue(tracker.observe_wave(step(['.ui-audit/a.png', '.ui-audit/b.png']), 0))
        self.assertFalse(tracker.observe_wave(step(['.ui-audit/a.png']), 0))
        self.assertFalse(tracker.observe_wave(step(['.ui-audit/b.png']), 0))
        self.assertEqual(tracker.should_pause(role)[:2], ('role_stall', 2))

        # 2) Empty-spin bypass: a.png -> [] -> a.png still triggers stall
        tracker_empty = team_orchestrator._ConvergenceTracker(2)
        self.assertTrue(tracker_empty.observe_wave(step(['.ui-audit/a.png']), 0))
        self.assertFalse(tracker_empty.observe_wave(step([]), 0))
        self.assertFalse(tracker_empty.observe_wave(step(['.ui-audit/a.png']), 0))
        self.assertEqual(tracker_empty.should_pause(role)[:2], ('role_stall', 2))

        # 3) Alternating single-path bypass: a.png -> b.png -> a.png -> b.png still triggers stall
        tracker_alt = team_orchestrator._ConvergenceTracker(2)
        self.assertTrue(tracker_alt.observe_wave(step(['.ui-audit/a.png']), 0))
        self.assertTrue(tracker_alt.observe_wave(step(['.ui-audit/b.png']), 0))
        self.assertFalse(tracker_alt.observe_wave(step(['.ui-audit/a.png']), 0))
        self.assertFalse(tracker_alt.observe_wave(step(['.ui-audit/b.png']), 0))
        self.assertEqual(tracker_alt.should_pause(role)[:2], ('role_stall', 2))

        # 4) >16 old keys + 1 new key (z-new.png) is recognized before slicing to _EVIDENCE_KEY_LIMIT
        tracker_large = team_orchestrator._ConvergenceTracker(2)
        old_16 = [f'.ui-audit/a-{idx:02}.png' for idx in range(16)]
        self.assertTrue(tracker_large.observe_wave(step(old_16), 0))
        self.assertFalse(tracker_large.observe_wave(step(old_16), 0))
        self.assertEqual(tracker_large.role_stall_counts['qa'], 1)
        old_17_plus_new = old_16 + ['.ui-audit/a-16.png', '.ui-audit/z-new.png']
        self.assertTrue(tracker_large.observe_wave(step(old_17_plus_new), 0))
        self.assertEqual(tracker_large.role_stall_counts['qa'], 0)
        stored = tracker_large.role_last_step['qa']['evidence_keys']
        self.assertEqual(len(stored), 16)
        self.assertIn('.ui-audit/z-new.png', stored)

        # 5) Legacy resume_state with 'evidence_keys': None is handled safely without TypeError
        tracker_none = team_orchestrator._ConvergenceTracker(2, resume_state={
            'role_last_step': {
                'qa': {
                    'brief_tokens': [], 'brief_length': 4, 'action_mode': '',
                    'slice_label': None, 'scope_paths': [], 'changed_files': [],
                    'had_failure': False, 'evidence_keys': None,
                },
            },
        })
        self.assertFalse(tracker_none.observe_wave(step([]), 0))
        self.assertEqual(tracker_none.role_stall_counts['qa'], 1)
        self.assertTrue(tracker_none.observe_wave(step(['.ui-audit/fresh.png']), 0))
        self.assertEqual(tracker_none.role_last_step['qa']['evidence_keys'], ['.ui-audit/fresh.png'])

    def test_evidence_extraction_rejects_bare_and_glued_prose_and_accepts_quoted_paths(self):
        self.assertEqual(
            team_orchestrator._step_evidence_keys({
                'clean_reply': '只支持 .png 和 .webp 格式，检查了所有.png 以及核对了全部.webp，忽略 dir/.png 与 ..png',
            }),
            set(),
        )
        self.assertEqual(
            team_orchestrator._step_evidence_keys({
                'clean_reply': '已生成 "reports/audit.png" 和 \'reports/check.webp\'，以及"reports/tight.png"。',
            }),
            {'reports/audit.png', 'reports/check.webp', 'reports/tight.png'},
        )
        self.assertEqual(
            team_orchestrator._step_evidence_keys({
                'clean_reply': (
                    '检查了所有.png，实际产物为 audit-01.png、`移动端 截图.png` 与 '
                    '[桌面截图](<.ui-audit/桌面 截图.png>)'
                ),
                'reply_meta': {'screenshot_paths': ['"reports/meta.png"', '.png']},
            }),
            {'audit-01.png', '移动端 截图.png', '.ui-audit/桌面 截图.png', 'reports/meta.png'},
        )

    def test_stall_trace_prefers_verdict_reason_strips_markdown_and_guards_zero_wave_and_tag_fallbacks(self):
        reviewer = dict(id='reviewer', mention='reviewer', name='审查', permission_mode='read_only', review_gate=True)
        ops = dict(id='ops', mention='ops', name='运维', permission_mode='standard')

        # 1) Reviewer REVISE prefers verdict_reason, strips markdown '**', and wave_number=0 produces round >= 1
        tracker = team_orchestrator._ConvergenceTracker(3)
        tracker.observe_wave([(
            reviewer, '复审改动', {'wave_number': 0},
            {
                'clean_reply': '**审查结论**：未通过\n请根据意见修复',
                'verdict': 'REVISE',
                'verdict_reason': '**缺少鉴权检查**：未校验 session 归属',
            },
        )], 0)
        rework_entry = tracker.stall_trace_for(reviewer, 'rework_loop')[-1]
        self.assertEqual(rework_entry['round'], 1)
        self.assertEqual(rework_entry['outcome'], 'fail')
        self.assertEqual(rework_entry['summary'], '缺少鉴权检查：未校验 session 归属')
        self.assertNotIn('**', rework_entry['summary'])

        # 2) Fallback round_number includes rework_trace when role_traces is empty & ignores bool/zero wave_number
        tracker_rework_only = team_orchestrator._ConvergenceTracker(3, resume_state={
            'rework_trace': [{'round': 5, 'role_id': 'reviewer', 'role_mention': 'reviewer', 'outcome': 'fail', 'summary': '旧打回'}],
        })
        tracker_rework_only.observe_wave([(
            reviewer, '再次复审', {'wave_number': 0},
            {
                'clean_reply': '> **评审结论（REVISE）**：缺少回归单测',
                'verdict': 'REVISE',
                'verdict_reason': '   ',
            },
        )], 0)
        next_entry = tracker_rework_only.stall_trace_for(reviewer, 'rework_loop')[-1]
        self.assertEqual(next_entry['round'], 6)
        self.assertEqual(next_entry['summary'], '评审结论（REVISE）：缺少回归单测')
        self.assertNotIn('**', next_entry['summary'])

        # 3) Tag-only error/reply never produces empty summary (post-normalization fallback)
        fail_entry = team_orchestrator._stall_trace_entry(
            1, ops, 'fail',
            {
                'clean_reply': '<tower-note>仅内部标签</tower-note>   ',
                'verdict_reason': '<tower-meta>tag-only</tower-meta>',
                'reply_meta': {'error': '<tower-meta>tag-only-error</tower-meta>   '},
            },
        )
        self.assertEqual(fail_entry['summary'], '执行未通过或未返回有效回执')

        pass_entry = team_orchestrator._stall_trace_entry(
            2, ops, 'pass',
            {'clean_reply': '<tower-note>仅内部标签</tower-note>   '},
        )
        self.assertEqual(pass_entry['summary'], '本轮执行通过')

        repeat_entry = team_orchestrator._stall_trace_entry(3, ops, 'repeat', {'clean_reply': ''})
        self.assertTrue(bool(repeat_entry['summary'].strip()))


class TeamParallelAndLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.data = self.root / 'data'
        self.workspace = self.root / 'workspace'
        self.data.mkdir(parents=True)
        self.workspace.mkdir(parents=True)
        self.patches = [
            # Exercise the real catch-up and gate using a local response with no new goals.
            patch.object(goal_ledger, 'catch_up_sync', wraps=partial(
                goal_ledger.catch_up_sync,
                distiller=lambda _: {'north_stars': [], 'constraints': [], 'subtasks': []},
            )),
            patch.object(final_gate, 'evaluate', return_value={
                'verdict': 'PASS', 'summary': '默认门禁通过', 'hard_issues': [], 'advisory_notes': [],
            }),
            patch.object(paths, 'DATA_DIR', self.data),
            patch.object(paths, 'READ_MARKERS_FILE', self.data / 'read-markers.json'),
            patch.object(paths, 'ARCHIVED_FILE', self.data / 'archived.json'),
            patch.object(paths, 'FOLLOWUP_REQUESTS_FILE', self.data / 'followup-requests.json'),
            patch.object(paths, 'CREATED_THREADS_FILE', self.data / 'created-threads.json'),
            patch.object(paths, 'UPLOADS_DIR', self.data / 'uploads'),
            patch.object(session_hosts, 'DATA_DIR', self.data),
            patch.object(session_hosts, 'DB', self.data / 'session-hosts.sqlite3'),
            patch.object(confirmation_gate, 'DATA_DIR', self.data),
            patch.object(confirmation_gate, 'SETTINGS_FILE', self.data / 'confirmation-settings.json'),
            patch.object(confirmation_gate, 'PENDING_FILE', self.data / 'confirmation-pending.json'),
            patch.object(confirmation_gate, 'LOCK_FILE', self.data / '.confirmation.lock'),
        ]
        for p in self.patches:
            p.start()
        followup_outbox._bump_cache()
        teams._invalidate_cache()
        self.board = core_board.Board(('127.0.0.1', 0), web_handler.Handler)
        self.board.available_models = Mock(return_value=[])

    def tearDown(self):
        self.board.server_close()
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def _init_session(self, sid, cfg=None):
        now = time.time()
        self.board.sessions[sid] = {
            'session_id': sid,
            'provider': 'antigravity',
            'is_team_root': True,
            'title': '1B 测试会话',
            'cwd': str(self.workspace),
            'project_name': 'workspace',
            'created_at': now,
            'updated_at': now,
            'last_activity_at': now,
            'status': 'completed',
            'observed_by_board': True,
        }
        cfg = cfg or teams.daily_dev_preset()
        teams.enable_team_session(sid, cfg, data_dir=self.data)
        return cfg

    # ----- 1. Service restart + retry `turn_start_seq` & `final_gate_state` preservation -----

    def test_restart_and_retry_preserves_turn_start_seq_and_gate_reject_round(self):
        sid = '1b000001-0000-4000-8000-000000000001'
        cfg = teams.daily_dev_preset()
        cfg['final_gate']['max_rejections'] = 2
        self._init_session(sid, cfg)

        # Simulate Turn 1 already completed earlier so ledger has prior entries.
        teams.append_ledger_entry(sid, 'user', '旧需求')
        teams.append_ledger_entry(sid, 'role_reply', '旧回执', role_id='coder')
        teams.append_ledger_entry(sid, 'gate', '旧需求已采纳', meta={'gate_verdict': 'ACCEPTED'})

        # Turn 2 begins at user_seq, produces pre-restart coder/ops receipts AND a gate rejection (round 1),
        # then Tower crashes mid-turn while running.
        user_seq = teams.append_ledger_entry(sid, 'user', '请完成新接口开发并跑通全链路')
        teams.append_ledger_entry(
            sid, 'role_reply', '已修改接口源码', role_id='coder',
            meta={'permission_mode': 'write', 'changed_files': ['api.py']},
        )
        teams.append_ledger_entry(
            sid, 'role_reply', '全链路回测耗时 18 秒，3/3 通过', role_id='ops',
            meta={'permission_mode': 'standard', 'changed_files': []},
        )
        teams.append_ledger_entry(
            sid, 'gate', '终验门禁拦截打回',
            meta={'gate_verdict': 'REJECT', 'round': 1},
        )
        teams.update_team_state(
            sid,
            status='running',
            turn_id='team_req_crashed',
            turn_start_seq=user_seq,
            last_user_prompt='请完成新接口开发并跑通全链路',
            active_role_id='lead',
            active_roles=[{'role_id': 'lead', 'worker_sid': None}],
            final_gate_state={'status': 'reject', 'round': 1, 'gate_verdict': 'REJECT', 'summary': '待补齐'},
        )
        self.board.sessions[sid]['status'] = 'running'

        self.assertEqual(team_orchestrator.reconcile_interrupted_team_sessions(self.board), 1)
        st_failed = teams.get_team_session(sid)['state']
        self.assertEqual(st_failed['status'], 'failed')
        self.assertEqual(st_failed['active_roles'], [])
        self.assertEqual(st_failed['turn_start_seq'], user_seq)
        self.assertEqual(st_failed['final_gate_state']['status'], 'reject')

        seen_gate_calls = []

        def fake_gate(target, cwd, **kwargs):
            seen_gate_calls.append(kwargs)
            return {'verdict': 'PASS', 'summary': '核对到重启前回执', 'hard_issues': [], 'advisory_notes': []}

        def fake_exec(role, full_prompt, instruction):
            if role['id'] == 'lead':
                return ('已核实接口与全链路回测结果，交付完成。', sid)
            return ('ok', None)

        handler = SimpleNamespace(
            server=self.board,
            read_browser_json=Mock(return_value={'action': 'retry'}),
            send_json=Mock(),
        )
        orig_start = team_orchestrator.start_team_turn
        with patch.object(final_gate, 'evaluate', side_effect=fake_gate), \
             patch.object(
                 team_orchestrator,
                 'start_team_turn',
                 side_effect=lambda *a, **kw: orig_start(*a, worker_executor=fake_exec, **kw),
             ):
            web_handler.Handler.handle_session_team_action(handler, sid)
            status_code, resp = handler.send_json.call_args.args
            self.assertEqual(status_code, 202, resp)
            self.assertTrue(_wait_until(
                lambda: (teams.public_session_info(sid, data_dir=self.data) or {}).get('status') == 'idle'
                and not team_orchestrator.is_team_run_active(sid)
            ))

        self.assertEqual(len(seen_gate_calls), 1)
        receipts = seen_gate_calls[0]['receipts']
        self.assertEqual([(r['role'], r['phase']) for r in receipts],
                         [('coder', 'current_turn'), ('ops', 'current_turn')])
        self.assertIn('全链路回测耗时 18 秒', receipts[1]['reply'])
        # Gate round continued from previous reject round (1 -> 2), not reset to 1!
        gate_entries = [e for e in teams.list_ledger_entries(sid) if e['entry_kind'] == 'gate']
        self.assertEqual(gate_entries[-1]['meta']['round'], 2)
        self.assertEqual(teams.get_team_session(sid)['state']['turn_start_seq'], user_seq)

    def test_retry_without_saved_turn_start_seq_scans_latest_user_entry(self):
        sid = '1b000002-0000-4000-8000-000000000002'
        self._init_session(sid)
        teams.append_ledger_entry(sid, 'role_reply', '前一轮的执行记录', role_id='coder')
        user_seq = teams.append_ledger_entry(sid, 'user', '执行并验收')
        teams.append_ledger_entry(
            sid, 'role_reply', '重启前的真实测试回执', role_id='ops',
            meta={'permission_mode': 'standard', 'changed_files': []},
        )
        # Simulate missing turn_start_seq in persisted state (legacy/corrupted)
        teams.update_team_state(sid, status='failed', turn_start_seq=None, last_user_prompt='执行并验收')

        seen_receipts = []

        def fake_gate(target, cwd, **kwargs):
            seen_receipts.extend(kwargs['receipts'])
            return {'verdict': 'PASS', 'summary': 'ok', 'hard_issues': [], 'advisory_notes': []}

        with patch.object(final_gate, 'evaluate', side_effect=fake_gate):
            team_orchestrator.start_team_turn(
                self.board,
                sid,
                prompt='执行并验收',
                record_user_entry=False,
                worker_executor=lambda role, *_: ('已汇总交付完成', sid),
            )
            self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))

        self.assertEqual([(r['role'], r['phase']) for r in seen_receipts],
                         [('coder', 'prior_turn'), ('ops', 'current_turn')])
        self.assertEqual(seen_receipts[1]['reply'], '重启前的真实测试回执')
        self.assertEqual(teams.get_team_session(sid)['state']['turn_start_seq'], user_seq)

    # ----- 2. Parallel fan-out, active_roles, partial pause, serial write & interrupt -----

    def test_parallel_non_write_delegations_overlap_order_and_active_roles(self):
        sid = '1b000003-0000-4000-8000-000000000003'
        cfg = teams.daily_dev_preset()
        cfg['final_gate']['enabled'] = False
        self._init_session(sid, cfg)

        barrier = Barrier(3, timeout=3.0)
        lead_calls = {'n': 0}
        observed_active = {}
        active_lock = Lock()
        lead_second_prompt = {}

        def fake_exec(role, full_prompt, instruction):
            rid = role['id']
            if rid == 'lead':
                lead_calls['n'] += 1
                if lead_calls['n'] == 1:
                    return (
                        '并发调研与核查：\n'
                        '<tower-delegate to="researcher">摸底代码结构</tower-delegate>\n'
                        '<tower-delegate to="reviewer">审阅模块边界</tower-delegate>\n'
                        '<tower-delegate to="ops">检查服务状态</tower-delegate>',
                        sid,
                    )
                lead_second_prompt['text'] = instruction
                return ('已汇总三路并发结果', sid)

            # Force true concurrent overlap across researcher, reviewer, ops
            barrier.wait()
            pub = teams.public_session_info(sid, data_dir=self.data)
            with active_lock:
                observed_active[rid] = (
                    [slot['role_id'] for slot in pub['active_roles']],
                    pub['active_role_id'],
                )
            # Make researcher finish slowest so deterministic ordering is actively tested
            delays = {'ops': 0.01, 'reviewer': 0.04, 'researcher': 0.08}
            time.sleep(delays[rid])
            return (f'{rid} 完成输出', f'worker-{rid}-1')

        team_orchestrator.start_team_turn(self.board, sid, prompt='请并行排查', worker_executor=fake_exec)
        self.assertTrue(_wait_until(
            lambda: (teams.public_session_info(sid, data_dir=self.data) or {}).get('status') == 'idle'
            and not team_orchestrator.is_team_run_active(sid)
        ))

        # All 3 sibling roles appeared concurrently in active_roles, with head kept as active_role_id
        for rid in ('researcher', 'reviewer', 'ops'):
            roles_seen, head_id = observed_active[rid]
            self.assertEqual(roles_seen, ['researcher', 'reviewer', 'ops'])
            self.assertEqual(head_id, 'researcher')

        # Feedback assembled strictly in original delegation order despite staggered finish times
        fb = lead_second_prompt['text']
        self.assertLess(fb.index('@researcher'), fb.index('@reviewer'))
        self.assertLess(fb.index('@reviewer'), fb.index('@ops'))

        # Handoffs logged before execution with parallel metadata; replies committed in original order
        entries = teams.list_ledger_entries(sid)
        handoffs = [e['meta'] for e in entries if e['entry_kind'] == 'handoff' and e['meta'].get('to_mention') != 'lead']
        self.assertEqual([h['to_mention'] for h in handoffs], ['researcher', 'reviewer', 'ops'])
        batch_ids = {h.get('parallel_batch_id') for h in handoffs}
        self.assertEqual(len(batch_ids), 1)
        self.assertTrue(all(h.get('parallel_size') == 3 for h in handoffs))
        replies = [e['role_id'] for e in entries if e['entry_kind'] == 'role_reply' and e['role_id'] != 'lead']
        self.assertEqual(replies, ['researcher', 'reviewer', 'ops'])
        pub_done = teams.public_session_info(sid, data_dir=self.data)
        self.assertEqual(pub_done['hop_count'], 1)
        self.assertEqual(pub_done['active_roles'], [])

    def test_parallel_batching_respects_write_roles_duplicates_caps_and_cycle_guard(self):
        sid = '1b000004-0000-4000-8000-000000000004'
        cfg = teams.daily_dev_preset()
        cfg['final_gate']['enabled'] = False
        cfg['max_role_cycles'] = 2
        cfg['max_hops'] = 20
        self._init_session(sid, cfg)

        lead_calls = {'n': 0}
        inflight = set()
        inflight_lock = Lock()
        max_seen_concurrent = {'n': 0}
        coder_overlap = {'hit': False}

        def fake_exec(role, full_prompt, instruction):
            rid = role['id']
            if rid == 'lead':
                lead_calls['n'] += 1
                if lead_calls['n'] == 1:
                    # Batching check:
                    # 0:researcher + 1:ops -> parallel(2)
                    # 2:ops (duplicate with 1) -> stops batch 1; starts batch 2 with 3:qa -> parallel(2)
                    # 4:coder (write) -> serial!
                    # 5:reviewer -> serial!
                    return (
                        '<tower-delegate to="researcher">r1</tower-delegate>\n'
                        '<tower-delegate to="ops">o1</tower-delegate>\n'
                        '<tower-delegate to="ops">o2</tower-delegate>\n'
                        '<tower-delegate to="qa">q1</tower-delegate>\n'
                        '<tower-delegate to="coder">c1</tower-delegate>\n'
                        '<tower-delegate to="reviewer" mode="review">rev1</tower-delegate>',
                        sid,
                    )
                if lead_calls['n'] == 2:
                    # ops stalled twice; the researcher still runs before the guard pauses ops.
                    return (
                        '<tower-delegate to="researcher">r2</tower-delegate>\n'
                        '<tower-delegate to="ops">o3</tower-delegate>\n'
                        '<tower-delegate to="qa">q2</tower-delegate>',
                        sid,
                    )
                return ('最终收口完成', sid)

            with inflight_lock:
                if rid == 'coder' and inflight:
                    coder_overlap['hit'] = True
                if rid in inflight:
                    raise AssertionError(f'duplicate concurrent execution of {rid}')
                inflight.add(rid)
                max_seen_concurrent['n'] = max(max_seen_concurrent['n'], len(inflight))
            try:
                time.sleep(0.03)
                if rid == 'ops' and instruction in {'o1', 'o2'}:
                    return ('检查失败：无法读取服务状态', 'w-ops')
                if rid == 'reviewer':
                    return ('<tower-verdict status="REVISE">缺少边界证据</tower-verdict>', 'w-reviewer')
                return (f'{rid} done', f'w-{rid}')
            finally:
                with inflight_lock:
                    inflight.discard(rid)

        team_orchestrator.start_team_turn(self.board, sid, prompt='混合批处理测试', worker_executor=fake_exec)
        self.assertTrue(_wait_until(
            lambda: (teams.public_session_info(sid, data_dir=self.data) or {}).get('status') == 'paused_checkpoint'
            and not team_orchestrator.is_team_run_active(sid)
        ))
        self.assertFalse(coder_overlap['hit'])
        self.assertEqual(max_seen_concurrent['n'], 2)
        pub_paused = teams.public_session_info(sid, data_dir=self.data)
        self.assertEqual(pub_paused['checkpoint']['kind'], 'convergence_guard')
        self.assertEqual(pub_paused['checkpoint']['next_role_id'], 'ops')
        self.assertEqual(pub_paused['checkpoint']['stall_kind'], 'role_stall')
        self.assertEqual(pub_paused['checkpoint']['stall_count'], 2)
        self.assertEqual(pub_paused['checkpoint']['stall_limit'], 2)
        # researcher (r2) completed before convergence_guard halted on ops, and qa (q2) stayed remaining!
        self.assertEqual(len(pub_paused['checkpoint']['dynamic_feedback_blocks']), 1)
        self.assertIn('@researcher', pub_paused['checkpoint']['dynamic_feedback_blocks'][0])
        self.assertEqual([d['role_id'] for d in pub_paused['checkpoint']['dynamic_remaining_delegations']], ['qa'])

        # Resume from convergence_guard -> finishes ops (o3) + qa (q2) -> lead summarizes
        team_orchestrator.start_team_turn(self.board, sid, prompt='', resume_checkpoint=True, worker_executor=fake_exec)
        self.assertTrue(_wait_until(
            lambda: (teams.public_session_info(sid, data_dir=self.data) or {}).get('status') == 'idle'
            and not team_orchestrator.is_team_run_active(sid)
        ))

    def test_parallel_partial_harness_pause_preserves_completed_siblings(self):
        sid = '1b000005-0000-4000-8000-000000000005'
        cfg = teams.daily_dev_preset()
        cfg['max_hops'] = 2
        cfg['final_gate']['enabled'] = False
        self._init_session(sid, cfg)

        app_connected = {'ok': False}
        calls = []
        calls_lock = Lock()
        lead_final_prompt = {}

        def fake_exec(role, full_prompt, instruction):
            with calls_lock:
                calls.append(role['id'])
            if role['id'] == 'lead':
                if '执行反馈' not in instruction:
                    return (
                        '<tower-delegate to="researcher">摸底</tower-delegate>\n'
                        '<tower-delegate to="operator">实机点击</tower-delegate>\n'
                        '<tower-delegate to="qa">手机核验</tower-delegate>\n'
                        '<tower-delegate to="coder">后续编码</tower-delegate>',
                        sid,
                    )
                lead_final_prompt['text'] = instruction
                return ('已收齐四路结果并结单', sid)
            if role['id'] == 'operator' and not app_connected['ok']:
                time.sleep(0.03)
                raise team_orchestrator._HarnessUnavailablePause(
                    role=role, host='codex', reason='Codex App 离线', can_fallback_cli=True,
                )
            time.sleep(0.02)
            if role['id'] in {'qa', 'operator'}:
                return (f"{role['id']} 完整回执：检查失败", f"ws-{role['id']}")
            return (f"{role['id']} 完整回执", f"ws-{role['id']}")

        team_orchestrator.start_team_turn(self.board, sid, prompt='并发部分暂停', worker_executor=fake_exec)
        self.assertTrue(_wait_until(
            lambda: (teams.public_session_info(sid, data_dir=self.data) or {}).get('status') == 'paused_checkpoint'
            and not team_orchestrator.is_team_run_active(sid)
        ))

        pub = teams.public_session_info(sid, data_dir=self.data)
        cp = pub['checkpoint']
        self.assertEqual(cp['kind'], 'harness_unavailable')
        self.assertEqual(cp['blocked_role_id'], 'operator')
        self.assertEqual(pub['active_roles'], [])
        # Completed siblings (researcher & qa) preserved in order; unlaunched coder stays remaining!
        self.assertEqual(len(cp['dynamic_feedback_blocks']), 2)
        self.assertIn('researcher 完整回执', cp['dynamic_feedback_blocks'][0])
        self.assertIn('qa 完整回执', cp['dynamic_feedback_blocks'][1])
        self.assertEqual([d['role_id'] for d in cp['dynamic_remaining_delegations']], ['coder'])
        self.assertEqual(pub['hop_count'], 1)  # 1 parallel wave logged before launch
        self.assertEqual(cp['dynamic_budget_hops'], 0)  # researcher cleanly progressed in wave 1

        # Connect and resume -> runs operator (no duplicate run of researcher/qa!), then coder, then lead
        app_connected['ok'] = True
        team_orchestrator.start_team_turn(self.board, sid, prompt='', resume_checkpoint=True, worker_executor=fake_exec)
        self.assertTrue(_wait_until(
            lambda: (teams.public_session_info(sid, data_dir=self.data) or {}).get('status') == 'idle'
            and not team_orchestrator.is_team_run_active(sid)
        ))
        self.assertEqual(calls.count('researcher'), 1)
        self.assertEqual(calls.count('qa'), 1)
        self.assertEqual(calls.count('coder'), 1)
        final = teams.public_session_info(sid, data_dir=self.data)
        self.assertEqual((final['hop_count'], final['budget_hop_count']), (2, 2))
        for token in ('researcher 完整回执', 'qa 完整回执', 'operator 完整回执', 'coder 完整回执'):
            self.assertIn(token, lead_final_prompt['text'])

    def test_interrupt_team_session_interrupts_all_active_parallel_workers(self):
        sid = '1b000006-0000-4000-8000-000000000006'
        self._init_session(sid)
        b1, b2, b3 = Mock(), Mock(), Mock()
        with self.board.lock:
            self.board.sessions['w-agy'] = {'session_id': 'w-agy', 'provider': 'antigravity'}
            self.board.sessions['w-claude'] = {'session_id': 'w-claude', 'provider': 'claude'}
            self.board.sessions['w-codex'] = {'session_id': 'w-codex', 'provider': 'codex', 'turn_id': 'turn-c1'}
            self.board.followups['w-agy'] = {'bridge': b1}
            self.board.followups['w-claude'] = {'bridge': b2}
            self.board.followups['w-codex'] = {'bridge': b3}
        teams.update_team_state(
            sid,
            status='running',
            active_role_id='researcher',
            active_worker_sid='w-agy',
            active_roles=[
                {'role_id': 'researcher', 'worker_sid': 'w-agy'},
                {'role_id': 'ops', 'worker_sid': 'w-claude'},
                {'role_id': 'qa', 'worker_sid': 'w-codex'},
            ],
        )
        with patch.object(team_orchestrator, 'mark_claude_stopped') as claude_stop, \
             patch.object(team_orchestrator, 'interrupt_app_turn') as codex_stop, \
             patch('tatai.core.dispatch.wake_worktree_waiters') as wake_waiters:
            res = team_orchestrator.interrupt_team_session(self.board, sid)
        self.assertTrue(res['ok'])
        wake_waiters.assert_called_once_with(self.board)
        b1.interrupt.assert_called_once_with()
        b2.interrupt.assert_called_once_with()
        b3.interrupt.assert_called_once_with()
        claude_stop.assert_called_once_with('w-claude')
        codex_stop.assert_called_once_with('w-codex', 'turn-c1')
        self.assertIn('w-agy', team_orchestrator.antigravity_stops(self.board))
        st = teams.get_team_session(sid)['state']
        self.assertEqual(st['status'], 'stopped')
        self.assertEqual(st['active_roles'], [])
        self.assertIsNone(st['active_worker_sid'])

    def test_parallel_role_slot_preserves_per_worker_baseline_when_head_finishes_first(self):
        import concurrent.futures

        sid = '1b000010-0000-4000-8000-000000000010'
        cfg = teams.daily_dev_preset()
        cfg['final_gate']['enabled'] = False
        self._init_session(sid, cfg)

        by_id = {r['id']: r for r in cfg['roles']}
        role_a = by_id['researcher']
        role_b = by_id['ops']
        state_lock = Lock()
        both_launched = Barrier(2, timeout=3.0)
        a_finished = Event()

        def fake_agy_launcher(board, root_sid, role, cwd, full_prompt, clean_prompt, image_paths, existing_worker, **kw):
            return 'w-role-a', 0, 'cli'

        def fake_codex_launcher(board, root_sid, role, cwd, full_prompt, clean_prompt, image_paths, existing_worker, **kw):
            return 'w-role-b', 42, 'cli'

        def fake_await(board, root_sid, worker_sid, baseline, stop_event, **kw):
            both_launched.wait()
            if worker_sid == 'w-role-a':
                return 'roleA 完成'
            self.assertTrue(a_finished.wait(timeout=3.0))
            st_mid = teams.get_team_session(root_sid, data_dir=self.data)['state']
            self.assertEqual(st_mid['active_role_id'], 'ops')
            self.assertEqual(st_mid['active_worker_sid'], 'w-role-b')
            self.assertEqual(st_mid['active_worker_baseline'], 42)
            self.assertEqual([s['role_id'] for s in st_mid['active_roles']], ['ops'])
            self.assertEqual(st_mid['active_roles'][0]['worker_baseline'], 42)
            return 'roleB 完成'

        batch_slots = [
            team_orchestrator._make_active_role_slot(role_a, harness='cli', worker_sid=None, brief='调研'),
            team_orchestrator._make_active_role_slot(role_b, harness='cli', worker_sid=None, brief='运维'),
        ]
        teams.update_team_state(
            sid,
            status='running',
            active_roles=batch_slots,
            **team_orchestrator._head_fields_from_slots(batch_slots),
        )

        def run_a():
            try:
                return team_orchestrator._execute_role_step(
                    self.board, sid, cfg, role_a, '调研',
                    parallel_group=True, defer_commit=True, state_lock=state_lock,
                )
            finally:
                a_finished.set()

        def run_b():
            return team_orchestrator._execute_role_step(
                self.board, sid, cfg, role_b, '运维',
                parallel_group=True, defer_commit=True, state_lock=state_lock,
            )

        with patch.object(team_orchestrator, '_should_call_archive_bridge', return_value=False), \
             patch.object(team_orchestrator, '_launch_or_resume_antigravity_worker', side_effect=fake_agy_launcher), \
             patch.object(team_orchestrator, '_launch_or_resume_codex_worker', side_effect=fake_codex_launcher), \
             patch.object(team_orchestrator, '_await_worker_reply', side_effect=fake_await):
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                fa = pool.submit(run_a)
                fb = pool.submit(run_b)
                fa.result(timeout=5.0)
                fb.result(timeout=5.0)

        st_end = teams.get_team_session(sid, data_dir=self.data)['state']
        self.assertEqual(st_end['active_roles'], [])
        self.assertIsNone(st_end['active_worker_sid'])
        self.assertEqual(st_end['active_worker_baseline'], 0)

    # ----- 3. Layered session_policy & delegate fresh="true" -----

    def test_session_policy_resolution_and_delegate_fresh_backward_compatibility(self):
        cfg = teams.validate_team_config(teams.daily_dev_preset())
        by_id = {r['id']: r for r in cfg['roles']}
        for role in cfg['roles']:
            self.assertEqual(role['session_policy'], 'auto')
        bad = teams.validate_role_spec({'id': 'x', 'mention': 'x', 'name': 'X', 'host': 'codex', 'session_policy': 'bogus'})
        self.assertEqual(bad['session_policy'], 'auto')

        self.assertEqual(teams.resolve_role_session_policy(cfg, by_id['lead'], is_coordinator=True), 'reuse')
        self.assertEqual(
            teams.resolve_role_session_policy(cfg, dict(by_id['reviewer'], session_policy='fresh'), is_root_worker=True),
            'reuse',
        )
        self.assertEqual(teams.resolve_role_session_policy(cfg, by_id['reviewer']), 'reuse_within_turn')
        self.assertEqual(teams.resolve_role_session_policy(cfg, by_id['researcher']), 'reuse_within_turn')
        self.assertEqual(teams.resolve_role_session_policy(cfg, {'id': 'r1', 'mention': 'r1', 'review_gate': True}), 'reuse_within_turn')
        self.assertEqual(teams.resolve_role_session_policy(cfg, by_id['coder']), 'reuse_within_turn')
        self.assertEqual(teams.resolve_role_session_policy(cfg, by_id['ops']), 'reuse_within_turn')
        self.assertEqual(teams.resolve_role_session_policy(cfg, dict(by_id['coder'], session_policy='fresh')), 'fresh')
        self.assertEqual(teams.resolve_role_session_policy(cfg, dict(by_id['reviewer'], session_policy='reuse')), 'reuse')

        # parse_delegations default returns 4-tuples; include_fresh / extended returns 5-tuples
        text = '<tower-delegate to="coder" fresh="true" effort="high">新开实现</tower-delegate>'
        self.assertEqual(teams.parse_delegations(text, cfg['roles']), [(by_id['coder'], '新开实现', False, 'high')])
        self.assertEqual(
            teams.parse_delegations(text, cfg['roles'], include_fresh=True),
            [(by_id['coder'], '新开实现', False, 'high', True)],
        )
        self.assertEqual(
            teams.parse_delegations_extended(text, cfg['roles']),
            [(by_id['coder'], '新开实现', False, 'high', True)],
        )

    def test_orchestrator_layered_worker_session_rotation(self):
        sid = '1b000007-0000-4000-8000-000000000007'
        cfg = teams.daily_dev_preset()
        cfg['final_gate']['enabled'] = False
        # Explicitly configure reviewer as `fresh` to test `role_fresh_policy`.
        next(r for r in cfg['roles'] if r['id'] == 'reviewer')['session_policy'] = 'fresh'
        self._init_session(sid, cfg)

        # Bind lead to root_sid (must NEVER rotate even under high context)
        teams.bind_worker_session(sid, 'lead', sid, 'antigravity', sid, data_dir=self.data)
        self.board.sessions[sid].update(context_tokens=500_000, compaction_count=3)

        counter = {'n': 0}
        seen_prompts = {}
        seen_cursors = {}
        worker_sessions_used = {}
        orig_build_prompt = teams.build_worker_prompt_with_delta

        def spy_build_prompt(*args, **kwargs):
            role_spec = args[2]
            seen_cursors.setdefault(role_spec['id'], []).append(kwargs.get('cursor_seq', 0))
            return orig_build_prompt(*args, **kwargs)

        def fake_exec(role, full_prompt, instruction):
            rid = role['id']
            seen_prompts.setdefault(rid, []).append(full_prompt)
            if rid == 'lead':
                return (lead_script.pop(0), sid)
            worker_sessions_used.setdefault(rid, [])
            cur_cursor = seen_cursors[rid][-1]
            existing = (teams.get_team_session(sid, data_dir=self.data)['workers'] or {}).get(rid)
            if existing and cur_cursor > 0:
                wsid = existing['worker_session_id']
            else:
                counter['n'] += 1
                wsid = f'worker-{rid}-{counter["n"]}'
                self.board.sessions[wsid] = {'session_id': wsid, 'provider': role['host']}
            worker_sessions_used[rid].append(wsid)
            return (f'{rid} 回复 #{len(worker_sessions_used[rid])}', wsid)

        with patch.object(teams, 'build_worker_prompt_with_delta', side_effect=spy_build_prompt):
            # Turn 1:
            # - coder runs twice in same turn (even with high context after 1st call -> REUSE within turn!)
            # - reviewer runs twice in same turn (fresh policy -> ROTATE on 2nd call!)
            lead_script = [
                '<tower-delegate to="coder">首轮开发</tower-delegate>',
                '<tower-delegate to="coder">同轮返修</tower-delegate>',
                '<tower-delegate to="reviewer">首次审查</tower-delegate>',
                '<tower-delegate to="reviewer">再次审查</tower-delegate>',
                'Turn 1 结束',
            ]
            team_orchestrator.start_team_turn(self.board, sid, prompt='第一轮任务', worker_executor=fake_exec)
            self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))

            self.assertEqual(len(worker_sessions_used['coder']), 2)
            self.assertEqual(worker_sessions_used['coder'][0], worker_sessions_used['coder'][1])
            self.assertGreater(seen_cursors['coder'][1], 0)
            self.assertEqual(len(worker_sessions_used['reviewer']), 2)
            self.assertEqual(seen_cursors['reviewer'], [0, 0])
            self.assertNotEqual(worker_sessions_used['reviewer'][0], worker_sessions_used['reviewer'][1])
            # Second reviewer call rotated -> cursor_seq=0 so it gets full delta including coder's work!
            self.assertIn('第一轮任务', seen_prompts['reviewer'][1])
            self.assertIn('coder 回复 #1', seen_prompts['reviewer'][1])

            # Turn 2 (P0-1):
            # 1) Cross-turn delegation without session_mode="continue" rotates cleanly by task boundary.
            # 2) Explicit fresh="true" on a healthy worker must rotate rather than be silently swallowed.
            coder_wsid_1 = worker_sessions_used['coder'][0]

            lead_script = [
                '<tower-delegate to="coder">跨轮任务边界干净启动</tower-delegate>',
                '<tower-delegate to="coder" fresh="true">同轮显式重置健康会话</tower-delegate>',
                'Turn 2 结束',
            ]
            team_orchestrator.start_team_turn(self.board, sid, prompt='第二轮任务', worker_executor=fake_exec)
            self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))

            # Turn 3 (P0-1):
            # Explicit session_mode="continue" bypasses new_turn_task_isolation,
            # but exceeding the hard context ceiling still triggers intra_turn_high_context rotation.
            coder_wsid_3 = worker_sessions_used['coder'][3]
            stale_ts = time.time() - 660.0
            self.board.sessions[coder_wsid_3].update(
                context_tokens=270_000,
                context_limit=300_000,
                last_activity_at=stale_ts,
                updated_at=stale_ts,
            )

            lead_script = [
                '<tower-delegate to="coder" session_mode="continue">跨轮续接但超硬上下文上限</tower-delegate>',
                'Turn 3 结束',
            ]
            team_orchestrator.start_team_turn(self.board, sid, prompt='第三轮任务', worker_executor=fake_exec)
            self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))

        self.assertEqual(len(worker_sessions_used['coder']), 5)
        coder_wsid_2 = worker_sessions_used['coder'][2]
        coder_wsid_3 = worker_sessions_used['coder'][3]
        coder_wsid_4 = worker_sessions_used['coder'][4]
        self.assertEqual(seen_cursors['coder'][2], 0)
        self.assertEqual(seen_cursors['coder'][3], 0)
        self.assertEqual(seen_cursors['coder'][4], 0)
        self.assertNotEqual(coder_wsid_2, coder_wsid_1)
        self.assertNotEqual(coder_wsid_3, coder_wsid_2)
        self.assertNotEqual(coder_wsid_4, coder_wsid_3)

        entries = teams.list_ledger_entries(sid)
        coder_replies = [e['meta'] for e in entries if e['entry_kind'] == 'role_reply' and e['role_id'] == 'coder']
        reviewer_replies = [e['meta'] for e in entries if e['entry_kind'] == 'role_reply' and e['role_id'] == 'reviewer']
        self.assertFalse(coder_replies[1].get('session_rotated'))
        self.assertTrue(coder_replies[2].get('session_rotated'))
        self.assertEqual(coder_replies[2].get('rotation_reason'), 'new_turn_task_isolation')
        self.assertTrue(coder_replies[3].get('session_rotated'))
        self.assertEqual(coder_replies[3].get('rotation_reason'), 'delegate_fresh')
        self.assertTrue(coder_replies[4].get('session_rotated'))
        self.assertEqual(coder_replies[4].get('rotation_reason'), 'intra_turn_high_context')
        self.assertTrue(reviewer_replies[1].get('session_rotated'))
        self.assertEqual(reviewer_replies[1].get('rotation_reason'), 'role_fresh_policy')
        fresh_handoffs = [e['meta'] for e in entries if e['entry_kind'] == 'handoff' and e['meta'].get('requested_fresh')]
        self.assertEqual(len(fresh_handoffs), 1)
        self.assertTrue(fresh_handoffs[0].get('requested_fresh'))
        # Lead stayed on root_sid without rotation
        lead_replies = [e['meta'] for e in entries if e['entry_kind'] == 'role_reply' and e['role_id'] == 'lead']
        self.assertTrue(all(not m.get('session_rotated') for m in lead_replies))

        # Also verify real-launcher path passes existing_worker!=None on healthy reuse and existing_worker=None on failed+fresh!
        seen_existing_arg = []

        def fake_codex_launcher(board, root_sid, role, cwd, full_prompt, clean_prompt, image_paths, existing_worker, **kw):
            seen_existing_arg.append(existing_worker)
            new_wsid = f'real-codex-{len(seen_existing_arg)}'
            teams.bind_worker_session(root_sid, role['id'], new_wsid, 'codex', new_wsid, data_dir=self.data)
            return new_wsid, 0, 'codex_cli'

        coder_role = next(r for r in cfg['roles'] if r['id'] == 'coder')
        with patch.object(team_orchestrator, '_launch_or_resume_codex_worker', side_effect=fake_codex_launcher), \
             patch.object(team_orchestrator, '_await_worker_reply', return_value='codex 执行完成'):
            team_orchestrator._execute_role_step(self.board, sid, cfg, coder_role, '同轮续写', turn_start_seq=0)
            self.board.sessions['real-codex-1'] = {'session_id': 'real-codex-1', 'provider': 'codex', 'status': 'failed'}
            team_orchestrator._execute_role_step(
                self.board, sid, cfg, coder_role, '异常会话重置', turn_start_seq=0, force_fresh=True,
            )
        self.assertIsNotNone(seen_existing_arg[0])
        self.assertIsNone(seen_existing_arg[1])
        # After rotation to fresh worker, cursor_seq reset cleanly to 0 + new commit seq!
        self.assertEqual(teams.get_team_session(sid, data_dir=self.data)['workers']['coder']['worker_session_id'], 'real-codex-2')

    # ----- 4. Human-precondition acceptance tiering & Lead prompt v4 migration -----

    def test_requires_human_migrates_and_survives_goal_api(self):
        sid = '1b000008-0000-4000-8000-000000000008'
        # Legacy goals without human prerequisite metadata migrate with a false default.
        with closing(sqlite3.connect(self.data / 'teams.sqlite3')) as conn, conn:
            conn.execute('''CREATE TABLE team_acceptance_items(
                id INTEGER PRIMARY KEY, root_session_id TEXT, item_key TEXT, text TEXT,
                source TEXT, required INTEGER, status TEXT, evidence TEXT, updated_by TEXT,
                created_at REAL, updated_at REAL)''')
            conn.execute(
                'INSERT INTO team_acceptance_items '
                '(root_session_id, item_key, text, source, required, status, evidence, updated_by, created_at, updated_at) '
                'VALUES (?,?,?,?,?,?,?,?,?,?)',
                (sid, 'legacy-item', '必须通过自动化单测', 'user', 1, 'pending', '', 'user', 1.0, 1.0),
            )
        legacy_items = teams.list_acceptance_items(sid, data_dir=self.data)
        self.assertEqual(len(legacy_items), 1)
        self.assertFalse(legacy_items[0]['requires_human'])

        from tatai.web.handlers import goals

        self._init_session(sid)
        handler = SimpleNamespace(
            server=self.board, current_principal=lambda: SimpleNamespace(kind='owner'),
            read_browser_json=Mock(return_value={
                'action': 'add', 'kind': 'north_star', 'text': '自定义人工前置步骤', 'requires_human': True,
            }), send_json=Mock(),
        )
        goals.post_session_goals(handler, '', Mock(group=Mock(return_value=sid)))
        code, resp = handler.send_json.call_args.args
        self.assertEqual(code, 200, resp)
        items_by_text = {it['text']: it for it in resp['goal_ledger']['items']}
        self.assertFalse(items_by_text['必须通过自动化单测']['requires_human'])
        self.assertTrue(items_by_text['自定义人工前置步骤']['requires_human'])

        # The shared goal context includes the human prerequisite.
        block = teams.format_acceptance_block(sid, data_dir=self.data)
        self.assertIn('[pending · 需人工验收] 自定义人工前置步骤', block)

        # The review receives the user request and disclosed prerequisite through the reply.
        prompt = final_gate._build_prompt(
            '测试目标', [], [], [], '自动化通过，自定义人工前置步骤仍需用户验收。',
            turn_user_prompt='本轮测试请求',
        )
        guidance, raw_payload = prompt.split('\n\n', 1)
        self.assertIn('已如实解释未达成项', guidance)
        payload = json.loads(raw_payload)
        self.assertEqual(set(payload), {'user_request', 'final_reply', 'objective_facts'})
        self.assertEqual(payload['user_request']['turn_message'], '本轮测试请求')
        self.assertEqual(payload['user_request']['original_goal'], '测试目标')
        self.assertIn('自定义人工前置步骤仍需用户验收', payload['final_reply'])

    def test_daily_dev_v4_upgrades_only_factory_v3_prompt_and_docs_fresh(self):
        # The legacy factory preset contains the v4 lead prompt and documents fresh="true"
        teams.ensure_seeded(self.data)
        daily = teams.validate_team_config(teams.daily_dev_preset())
        lead = next(r for r in daily['roles'] if r['id'] == 'lead')
        self.assertIn('compaction', lead['prompt'])
        self.assertNotIn('fresh="true"', lead['prompt'])
        self.assertIn('默认持续复用原会话', lead['prompt'])
        self.assertIn('[需人工前置]', lead['prompt'])

        # Simulate existing v3 DB with unmodified v3 factory lead prompt -> v4 upgrades it
        daily_v3_preset = json.loads(json.dumps(daily))
        daily_v3_preset['roles'][0]['prompt'] = teams._DAILY_DEV_V3_FACTORY_LEAD_PROMPT
        with closing(sqlite3.connect(self.data / 'teams.sqlite3')) as db, db:
            db.execute("DELETE FROM team_meta WHERE key='seed_daily_dev_v4'")
            db.execute("INSERT INTO team_presets VALUES('daily-dev', ?, -1, 1)", (json.dumps(daily_v3_preset),))
        upgraded = next(p for p in teams.load_catalog(self.data)['presets'] if p['id'] == 'daily-dev')
        self.assertEqual(upgraded['roles'][0]['prompt'], lead['prompt'])

        # User-customized lead prompt must NEVER be overwritten by v4 migration
        custom_preset = json.loads(json.dumps(daily))
        custom_prompt = teams._DAILY_DEV_V3_FACTORY_LEAD_PROMPT + '\n用户定制的额外纪律'
        custom_preset['roles'][0]['prompt'] = custom_prompt
        with closing(sqlite3.connect(self.data / 'teams.sqlite3')) as db, db:
            db.execute("DELETE FROM team_meta WHERE key='seed_daily_dev_v4'")
            db.execute("UPDATE team_presets SET spec_json=? WHERE preset_id='daily-dev'", (json.dumps(custom_preset),))
        kept = next(p for p in teams.load_catalog(self.data)['presets'] if p['id'] == 'daily-dev')
        self.assertEqual(kept['roles'][0]['prompt'], custom_prompt)

        # Delegation protocol snippet documents fresh="true" and preserves reviewer toggle isolation
        sid = '1b000009-0000-4000-8000-000000000009'
        daily_rev_off = json.loads(json.dumps(daily))
        next(r for r in daily_rev_off['roles'] if r['id'] == 'reviewer')['enabled'] = False
        teams.enable_team_session(sid, daily_rev_off, data_dir=self.data)
        prompt, _ = teams.build_worker_prompt_with_delta(
            sid, daily_rev_off, lead, '开始任务', allow_delegation=True, is_coordinator=True, data_dir=self.data,
        )
        proto = prompt.split('委派协议')[1]
        self.assertNotIn('fresh="true"', proto)
        self.assertIn('同角色默认持续复用原会话', proto)
        self.assertNotIn('@reviewer', proto)

    def test_final_gate_reject_does_not_charge_exhausted_budget(self):
        sid = '1b000040-0000-4000-8000-000000000040'
        cfg = teams.daily_dev_preset()
        cfg['max_hops'] = 1
        cfg['max_role_cycles'] = 2
        self._init_session(sid, cfg)
        budget_at_audit = []

        teams.upsert_acceptance_items(sid, ['耗时必须在30秒以内。'])

        def worker(role, full_prompt, instruction):
            if role['id'] == 'ops':
                if instruction == '补充实测耗时':
                    return ('等待渲染超时，补测未完成', 'w-ops')
                return ('回归失败：缺少耗时证据', 'w-ops')
            if '终验门禁驳回单' in instruction:
                return (
                    '<tower-delegate to="ops" parallel="false">补充实测耗时</tower-delegate>'
                    '<tower-delegate to="ops" parallel="false">重新采集实测耗时</tower-delegate>', sid,
                )
            if '执行反馈' in instruction:
                return ('已完成优化并验收', sid)
            return ('<tower-delegate to="ops">回测耗时</tower-delegate>', sid)

        def audit(target, cwd, **kwargs):
            self.assertEqual(kwargs['items'], [])
            budget_at_audit.append(teams.public_session_info(sid, data_dir=self.data)['budget_hop_count'])
            return {
                'verdict': 'REJECT', 'summary': '缺少耗时证据',
                'hard_issues': [{
                    'category': 'unmet_criterion', 'item_key': '',
                    'reason': '缺少实测耗时', 'action_required': 'needs_execution',
                }],
                'advisory_notes': [],
            }

        with patch.object(final_gate, 'evaluate', side_effect=audit):
            team_orchestrator.start_team_turn(
                self.board, sid, prompt='请优化并验收。\n1. 耗时必须在30秒以内。', worker_executor=worker,
            )
            self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))

        self.assertEqual(budget_at_audit, [1])
        pub = teams.public_session_info(sid, data_dir=self.data)
        self.assertEqual(pub['status'], 'paused_checkpoint', pub['last_error'])
        self.assertEqual(pub['final_gate_state']['gate_verdict'], 'REJECT')
        self.assertEqual((pub['hop_count'], pub['budget_hop_count']), (1, 1))
        cp = pub['checkpoint']
        self.assertEqual((cp['kind'], cp['hop_count'], cp['hop_limit']), ('hop_limit_guard', 1, 1))
        self.assertEqual(cp['pending_instruction'], '补充实测耗时')
        self.assertEqual(cp['dynamic_convergence_state']['role_stall_counts'], {})
        self.assertEqual(cp['dynamic_convergence_state']['role_last_step'], {})
        self.assertEqual(cp['dynamic_convergence_state']['role_traces'], {})

        with patch.object(final_gate, 'evaluate', side_effect=audit):
            team_orchestrator.start_team_turn(
                self.board, sid, resume_checkpoint=True, expected_checkpoint_id=cp['checkpoint_id'],
                worker_executor=worker,
            )
            self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))

        cp = teams.public_session_info(sid, data_dir=self.data)['checkpoint']
        self.assertEqual((cp['kind'], cp['pending_instruction']), ('hop_limit_guard', '重新采集实测耗时'))
        convergence = cp['dynamic_convergence_state']
        self.assertEqual(convergence['role_stall_counts'], {'ops': 1})
        self.assertEqual(convergence['role_traces']['ops'], [{
            'round': 2, 'role_id': 'ops', 'role_mention': 'ops', 'outcome': 'fail', 'summary': '等待渲染超时，补测未完成',
        }])

    def test_post_reject_delegation_never_enters_final_gate_and_pauses_hop_limit_guard(self):
        # 1) Exact 89d58c1d invariant: max_hops=1, Wave 1 ops -> REJECT -> lead emits ops + coder
        sid = '1b000010-0000-4000-8000-000000000010'
        cfg = teams.daily_dev_preset()
        cfg['max_hops'] = 1
        cfg['final_gate']['max_rejections'] = 2
        self._init_session(sid, cfg)
        teams.upsert_acceptance_items(sid, ['耗时必须在30秒以内。'])

        calls = []
        gate_calls = []
        lead_feedbacks = []

        def worker(role, full_prompt, instruction):
            rid = role['id']
            calls.append(rid)
            if rid == 'ops':
                return ('已运行部分检查，耗时数据待补齐', f'w-ops-{len(calls)}')
            if rid == 'coder':
                return ('已补全性能埋点与修复逻辑，修复后实测24秒', f'w-coder-{len(calls)}')
            # lead
            if '执行反馈' in instruction:
                lead_feedbacks.append(instruction)
            if len(calls) == 1:
                return ('<tower-delegate to="ops">执行首轮回测</tower-delegate>', sid)
            if '终验门禁驳回单' in instruction:
                return (
                    '按要求安排补测与修复：\n'
                    '<tower-delegate to="ops">补充30秒内实测耗时</tower-delegate>\n'
                    '<tower-delegate to="coder">修复潜在耗时瓶颈</tower-delegate>',
                    sid,
                )
            return ('最终总结：已完成修复与30秒内回测，全部达标。', sid)

        def fake_eval(target, cwd, **kwargs):
            gate_calls.append(kwargs)
            self.assertEqual(kwargs['items'], [])
            if len(gate_calls) == 1:
                return {
                    'verdict': 'REJECT',
                    'summary': '缺少30秒内实测证据',
                    'hard_issues': [{
                        'category': 'unmet_criterion', 'item_key': '',
                        'reason': '缺少实测耗时', 'action_required': 'needs_execution',
                    }],
                    'advisory_notes': [],
                }
            return {
                'verdict': 'PASS',
                'summary': '复核通过',
                'hard_issues': [],
                'advisory_notes': [],
            }

        with patch.object(final_gate, 'evaluate', side_effect=fake_eval):
            team_orchestrator.start_team_turn(
                self.board, sid, prompt='请优化并验收。\n1. 耗时必须在30秒以内。', worker_executor=worker,
            )
            self.assertTrue(_wait_until(
                lambda: (teams.public_session_info(sid, data_dir=self.data) or {}).get('status') == 'paused_checkpoint'
                and not team_orchestrator.is_team_run_active(sid)
            ))
            # final_gate must NEVER be invoked on the <tower-delegate> reply!
            self.assertEqual(len(gate_calls), 1)
            pub = teams.public_session_info(sid, data_dir=self.data)
            self.assertNotIn('emergency_hop', pub.get('final_gate_state') or {})
            cp = pub['checkpoint']
            self.assertEqual(cp['kind'], 'hop_limit_guard')
            self.assertEqual(cp['next_role_id'], 'ops')
            self.assertEqual(cp['pending_count'], 2)
            self.assertEqual(cp['hop_count'], 1)
            self.assertEqual(cp['hop_limit'], 1)
            self.assertEqual((cp['total_hop_count'], cp['dynamic_budget_hops']), (1, 1))
            self.assertEqual([d['role_id'] for d in cp['dynamic_remaining_delegations']], ['coder'])

            # The first clean verification in the new phase is productive. The remaining
            # budget covers the serial coding wave.
            team_orchestrator.start_team_turn(
                self.board, sid, resume_checkpoint=True, expected_checkpoint_id=cp['checkpoint_id'],
                worker_executor=worker,
            )
            self.assertTrue(_wait_until(
                lambda: (teams.public_session_info(sid, data_dir=self.data) or {}).get('status') == 'idle'
                and not team_orchestrator.is_team_run_active(sid)
            ))

        self.assertEqual(len(gate_calls), 2)
        self.assertEqual(calls.count('ops'), 2)
        self.assertEqual(calls.count('coder'), 1)
        self.assertIn('@ops', lead_feedbacks[-1])
        self.assertIn('@coder', lead_feedbacks[-1])
        self.assertEqual([r['role'] for r in gate_calls[1]['receipts']], ['ops', 'ops', 'coder'])
        self.assertEqual(gate_calls[1]['gate_tier'], 'light')
        pub_done = teams.public_session_info(sid, data_dir=self.data)
        self.assertEqual(pub_done['status'], 'idle')
        self.assertEqual((pub_done['hop_count'], pub_done['budget_hop_count']), (3, 2))
        self.assertEqual(pub_done['final_gate_state']['gate_verdict'], 'PASS')
        self.assertNotIn('emergency_hop', pub_done['final_gate_state'])

        # 2) Parallelizable post-REJECT delegations (ops + qa) execute BOTH in a single resume wave
        sid2 = '1b000011-0000-4000-8000-000000000011'
        self._init_session(sid2, cfg)
        teams.upsert_acceptance_items(sid2, ['耗时必须在30秒以内。'])
        gate_calls2 = []
        calls2 = []

        def worker2(role, full_prompt, instruction):
            rid = role['id']
            calls2.append(rid)
            if rid in ('ops', 'qa'):
                return (f'{rid} 实测完成：22秒达标', f'w-{rid}-{len(calls2)}')
            if len(calls2) == 1:
                return ('<tower-delegate to="ops">首轮回测</tower-delegate>', sid2)
            if '终验门禁驳回单' in instruction:
                return (
                    '<tower-delegate to="ops">并发补测服务端</tower-delegate>\n'
                    '<tower-delegate to="qa">并发核验移动端</tower-delegate>',
                    sid2,
                )
            return ('总结完成：全部达标。', sid2)

        def fake_eval2(target, cwd, **kwargs):
            gate_calls2.append(kwargs)
            self.assertEqual(kwargs['items'], [])
            if len(gate_calls2) == 1:
                return {
                    'verdict': 'REJECT', 'summary': '需要补测',
                    'hard_issues': [{'category': 'unmet_criterion', 'item_key': '', 'reason': '未复核', 'action_required': 'needs_execution'}],
                    'advisory_notes': [],
                }
            return {
                'verdict': 'PASS', 'summary': '全部通过', 'hard_issues': [],
                'advisory_notes': [],
            }

        with patch.object(final_gate, 'evaluate', side_effect=fake_eval2):
            team_orchestrator.start_team_turn(
                self.board, sid2, prompt='请验收。\n1. 耗时必须在30秒以内。', worker_executor=worker2,
            )
            self.assertTrue(_wait_until(
                lambda: (teams.public_session_info(sid2, data_dir=self.data) or {}).get('status') == 'paused_checkpoint'
                and not team_orchestrator.is_team_run_active(sid2)
            ))
            cp_par = teams.public_session_info(sid2, data_dir=self.data)['checkpoint']
            self.assertEqual(cp_par['kind'], 'hop_limit_guard')
            self.assertEqual(len(gate_calls2), 1)
            team_orchestrator.start_team_turn(
                self.board, sid2, resume_checkpoint=True, expected_checkpoint_id=cp_par['checkpoint_id'],
                worker_executor=worker2,
            )
            self.assertTrue(_wait_until(
                lambda: (teams.public_session_info(sid2, data_dir=self.data) or {}).get('status') == 'idle'
                and not team_orchestrator.is_team_run_active(sid2)
            ))

        self.assertEqual(len(gate_calls2), 2)
        self.assertEqual(calls2.count('ops'), 2)
        self.assertEqual(calls2.count('qa'), 1)
        self.assertEqual(teams.public_session_info(sid2, data_dir=self.data)['hop_count'], 2)

    def test_mid_delegation_hop_limit_guard_preserves_feedback_and_avoids_rerun(self):
        sid = '1b000012-0000-4000-8000-000000000012'
        cfg = teams.daily_dev_preset()
        cfg['max_hops'] = 1
        cfg['final_gate']['enabled'] = False
        self._init_session(sid, cfg)

        calls = []
        lead_second_prompt = {}

        def worker(role, full_prompt, instruction):
            rid = role['id']
            calls.append(rid)
            if rid == 'lead':
                if '执行反馈' not in instruction:
                    return (
                        '<tower-delegate to="ops">检查服务状态</tower-delegate>\n'
                        '<tower-delegate to="coder">修改核心逻辑</tower-delegate>',
                        sid,
                    )
                lead_second_prompt['text'] = instruction
                return ('已收齐 ops 与 coder 反馈并结单', sid)
            if rid == 'ops':
                return ('ops 执行完成回执：检查失败', f'w-{rid}-{len(calls)}')
            return (f'{rid} 执行完成回执', f'w-{rid}-{len(calls)}')

        team_orchestrator.start_team_turn(self.board, sid, prompt='顺序派单测试', worker_executor=worker)
        self.assertTrue(_wait_until(
            lambda: (teams.public_session_info(sid, data_dir=self.data) or {}).get('status') == 'paused_checkpoint'
            and not team_orchestrator.is_team_run_active(sid)
        ))
        pub = teams.public_session_info(sid, data_dir=self.data)
        cp = pub['checkpoint']
        self.assertEqual(pub['hop_count'], 1)
        self.assertEqual(cp['kind'], 'hop_limit_guard')
        self.assertEqual(cp['next_role_id'], 'coder')
        self.assertEqual(cp['pending_count'], 1)
        self.assertEqual(
            cp['reason'],
            '本轮非产出/返修波次已消耗 1/1 预算，下一棒待派发 @coder。请确认是否继续追加下一段预算。',
        )
        self.assertNotIn('stall_kind', cp)
        self.assertEqual(cp['dynamic_remaining_delegations'], [])
        self.assertEqual(len(cp['dynamic_feedback_blocks']), 1)
        self.assertIn('ops 执行完成回执', cp['dynamic_feedback_blocks'][0])

        team_orchestrator.start_team_turn(
            self.board, sid, resume_checkpoint=True, expected_checkpoint_id=cp['checkpoint_id'],
            worker_executor=worker,
        )
        self.assertTrue(_wait_until(
            lambda: (teams.public_session_info(sid, data_dir=self.data) or {}).get('status') == 'idle'
            and not team_orchestrator.is_team_run_active(sid)
        ))
        self.assertEqual(calls.count('ops'), 1)
        self.assertEqual(calls.count('coder'), 1)
        self.assertIn('ops 执行完成回执', lead_second_prompt['text'])
        self.assertIn('coder 执行完成回执', lead_second_prompt['text'])
        self.assertEqual(teams.public_session_info(sid, data_dir=self.data)['hop_count'], 2)

    def test_extended_hop_budget_preserved_across_harness_unavailable_checkpoint(self):
        sid = '1b000013-0000-4000-8000-000000000013'
        cfg = teams.daily_dev_preset()
        cfg['max_hops'] = 1
        cfg['final_gate']['enabled'] = False
        self._init_session(sid, cfg)

        app_connected = {'ok': False}
        calls = []

        def worker(role, full_prompt, instruction):
            rid = role['id']
            calls.append(rid)
            if rid == 'lead':
                if calls.count('lead') == 1:
                    return ('<tower-delegate to="ops">第一波探查</tower-delegate>', sid)
                if calls.count('lead') == 2:
                    return ('<tower-delegate to="operator">第二波桌面端核验</tower-delegate>', sid)
                return ('两波全部完成并交付', sid)
            if rid == 'operator' and not app_connected['ok']:
                raise team_orchestrator._HarnessUnavailablePause(
                    role=role, host='codex', reason='Codex App 离线', can_fallback_cli=True,
                )
            if rid == 'ops':
                return ('检查失败：第一波探针无响应', 'w-ops')
            return (f'{rid} 完成回执', f'w-{rid}-{len(calls)}')

        team_orchestrator.start_team_turn(self.board, sid, prompt='预算延续跨暂停测试', worker_executor=worker)
        self.assertTrue(_wait_until(
            lambda: (teams.public_session_info(sid, data_dir=self.data) or {}).get('status') == 'paused_checkpoint'
            and not team_orchestrator.is_team_run_active(sid)
        ))
        cp1 = teams.public_session_info(sid, data_dir=self.data)['checkpoint']
        self.assertEqual(cp1['kind'], 'hop_limit_guard')
        self.assertEqual(cp1['hop_limit'], 1)

        # Resume 1 extends budget from 1 -> 2; operator hits harness_unavailable during hop 2
        team_orchestrator.start_team_turn(
            self.board, sid, resume_checkpoint=True, expected_checkpoint_id=cp1['checkpoint_id'],
            worker_executor=worker,
        )
        self.assertTrue(_wait_until(
            lambda: (teams.public_session_info(sid, data_dir=self.data) or {}).get('status') == 'paused_checkpoint'
            and not team_orchestrator.is_team_run_active(sid)
        ))
        cp2 = teams.public_session_info(sid, data_dir=self.data)['checkpoint']
        self.assertEqual(cp2['kind'], 'harness_unavailable')
        self.assertEqual(cp2['blocked_role_id'], 'operator')
        self.assertEqual(cp2['dynamic_hops'], 2)
        self.assertEqual(cp2['dynamic_budget_hops'], 1)
        self.assertEqual(cp2['dynamic_hop_budget'], 2)
        self.assertNotIn('dynamic_safety_cap', cp2)

        # Resume 2 preserves extended budget (2) and finishes cleanly without re-triggering hop_limit_guard
        app_connected['ok'] = True
        team_orchestrator.start_team_turn(
            self.board, sid, resume_checkpoint=True, expected_checkpoint_id=cp2['checkpoint_id'],
            worker_executor=worker,
        )
        self.assertTrue(_wait_until(
            lambda: (teams.public_session_info(sid, data_dir=self.data) or {}).get('status') == 'idle'
            and not team_orchestrator.is_team_run_active(sid)
        ))
        self.assertEqual(calls, ['lead', 'ops', 'lead', 'operator', 'operator', 'lead'])
        final = teams.public_session_info(sid, data_dir=self.data)
        self.assertEqual((final['hop_count'], final['budget_hop_count']), (2, 1))
        cp_entries = [e for e in teams.list_ledger_entries(sid) if e['entry_kind'] == 'checkpoint']
        self.assertEqual([e['meta']['kind'] for e in cp_entries], ['hop_limit_guard', 'harness_unavailable'])

    def test_productive_waves_continue_past_the_former_cumulative_limit(self):
        sid = '1b000032-0000-4000-8000-000000000032'
        cfg = teams.daily_dev_preset()
        cfg.update(max_hops=20, max_role_cycles=3)
        cfg['final_gate']['enabled'] = False
        self._init_session(sid, cfg)
        phases = [f'调研阶段{i}' for i in range(1, 86)]
        completed = []
        summaries = []

        def worker(role, full_prompt, instruction):
            if role['id'] == 'lead':
                if '执行反馈' in instruction:
                    summaries.append(instruction)
                    return ('全部调研已汇总', sid)
                return (''.join(
                    f'<tower-delegate to="researcher" parallel="false" slice="{phase}">{phase}</tower-delegate>'
                    for phase in phases
                ), sid)
            completed.append(instruction)
            return (f'{instruction}的证据已核对', 'w-researcher')

        team_orchestrator.start_team_turn(self.board, sid, prompt='逐阶段核验全部模块', worker_executor=worker)
        self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid), timeout=30.0))

        final = teams.public_session_info(sid, data_dir=self.data)
        self.assertEqual(final['status'], 'idle', final['last_error'])
        self.assertEqual((final['hop_count'], final['budget_hop_count']), (85, 0))
        self.assertEqual(completed, phases)
        summary, = summaries
        self.assertNotIn('累计执行波次已触达安全上限', summary)
        self.assertNotIn('非产出/返修波次预算已用尽', summary)
        self.assertFalse(any(e['entry_kind'] == 'checkpoint' for e in teams.list_ledger_entries(sid)))

    def test_legacy_cumulative_limit_checkpoint_resumes_with_the_saved_budget(self):
        sid = '1b000041-0000-4000-8000-000000000041'
        cfg = teams.daily_dev_preset()
        cfg['max_hops'] = 2
        cfg['final_gate']['enabled'] = False
        self._init_session(sid, cfg)
        cp = {
            'checkpoint_id': 'legacy-cap',
            'kind': 'hop_limit_guard',
            'hop_limit_kind': 'safety_cap',
            'hop_count': 80,
            'hop_limit': 80,
            'total_hop_count': 80,
            'dynamic_hops': 80,
            'dynamic_budget_hops': 1,
            'dynamic_hop_budget': 3,
            'dynamic_safety_cap': 80,
            'dynamic_resume_role_id': 'researcher',
            'dynamic_coordinator_role_id': 'lead',
            'dynamic_handoff_logged': False,
            'pending_instruction': '核对路由边界',
            'parallel': False,
            'dynamic_remaining_delegations': [{'role_id': 'ops', 'brief': '验证健康探针'}],
            'dynamic_feedback_blocks': ['前 80 波执行回执'],
        }
        teams.update_team_state(sid, status='paused_checkpoint', checkpoint=cp, hop_count=80, budget_hop_count=1)
        calls = []
        resume_frames = []

        def worker(role, full_prompt, instruction):
            calls.append((role['id'], instruction))
            resume_frames.append(teams.get_team_session(sid)['state']['inflight_checkpoint'])
            return (f'{role["name"]}已核对证据', f'w-{role["id"]}')

        team_orchestrator.start_team_turn(
            self.board, sid, resume_checkpoint=True, expected_checkpoint_id=cp['checkpoint_id'],
            worker_executor=worker,
        )
        self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))

        final = teams.public_session_info(sid, data_dir=self.data)
        self.assertEqual(final['status'], 'idle', final['last_error'])
        self.assertEqual((final['hop_count'], final['budget_hop_count']), (82, 1))
        self.assertEqual(calls[:2], [('researcher', '核对路由边界'), ('ops', '验证健康探针')])
        self.assertEqual([rid for rid, _ in calls], ['researcher', 'ops', 'lead'])
        self.assertIn('前 80 波执行回执', calls[-1][1])
        self.assertEqual([frame['dynamic_hop_budget'] for frame in resume_frames], [3, 3, 3])
        self.assertTrue(all('dynamic_safety_cap' not in frame for frame in resume_frames))
        self.assertFalse(any(e['entry_kind'] == 'checkpoint' for e in teams.list_ledger_entries(sid)))

    def test_service_restart_preserves_expanded_hop_budget_and_zero_budget_usage(self):
        sid = '1b000033-0000-4000-8000-000000000033'
        cfg = teams.daily_dev_preset()
        cfg.update(max_hops=2, max_role_cycles=0)
        cfg['final_gate']['enabled'] = False
        self._init_session(sid, cfg)
        progress = {
            'dynamic_hops': 7,
            'dynamic_budget_hops': 0,
            'dynamic_hop_budget': 4,
        }
        tracker = team_orchestrator._ConvergenceTracker(0)
        step_role = next(role for role in cfg['roles'] if role['id'] == 'ops')
        brief = '核验同一个预发布服务健康探针'
        self.assertTrue(tracker.observe_wave([(step_role, brief, {}, {'clean_reply': '返回 HTTP 200'})], 0))
        teams.update_team_state(
            sid, status='running', turn_id='restart-test', hop_count=7, budget_hop_count=0,
            inflight_checkpoint={
                **progress,
                'dynamic_resume_role_id': 'ops',
                'dynamic_coordinator_role_id': 'lead',
                'dynamic_handoff_logged': True,
                'dynamic_convergence_state': tracker.checkpoint_state(),
                'pending_instruction': brief,
                'updated_at': time.time(),
            },
        )
        with patch.object(team_orchestrator, '_ensure_native_resume_watcher'):
            self.assertEqual(team_orchestrator.reconcile_interrupted_team_sessions(self.board), 1)
        cp = teams.public_session_info(sid, data_dir=self.data)['checkpoint']
        self.assertEqual(cp['kind'], 'service_restart')
        self.assertEqual({key: cp[key] for key in progress}, progress)
        executed = []

        def worker(role, full_prompt, instruction):
            executed.append((role['id'], teams.get_team_session(sid)['state']['inflight_checkpoint']))
            if role['id'] == 'ops':
                return ('返回 HTTP 200', 'w-ops')
            return ('已汇总探针结果', sid)

        team_orchestrator.start_team_turn(
            self.board, sid, resume_checkpoint=True, expected_checkpoint_id=cp['checkpoint_id'],
            worker_executor=worker,
        )
        self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))
        self.assertEqual([rid for rid, _ in executed], ['ops', 'lead'])
        self.assertEqual({key: executed[0][1][key] for key in progress}, progress)
        summary_frame = executed[1][1]
        self.assertEqual({key: summary_frame[key] for key in progress}, dict(progress, dynamic_budget_hops=1))
        pub = teams.public_session_info(sid, data_dir=self.data)
        self.assertEqual((pub['status'], pub['hop_count'], pub['budget_hop_count']), ('idle', 7, 1))

    def test_wave_counting_no_batch_truncation_and_wave_based_cycle_limit(self):
        # 1) max_hops=1 must NOT truncate a 3-way parallel read-only batch to 1 worker
        sid1 = '1b000014-0000-4000-8000-000000000014'
        cfg1 = teams.daily_dev_preset()
        cfg1['max_hops'] = 1
        cfg1['final_gate']['enabled'] = False
        self._init_session(sid1, cfg1)

        barrier = Barrier(3, timeout=3.0)
        worker_calls1 = []
        worker_lock1 = Lock()

        def worker_wave1(role, full_prompt, instruction):
            rid = role['id']
            if rid == 'lead':
                if '执行反馈' not in instruction:
                    return (
                        '<tower-delegate to="researcher">摸底前端</tower-delegate>\n'
                        '<tower-delegate to="researcher">摸底后端</tower-delegate>\n'
                        '<tower-delegate to="reviewer">审阅边界</tower-delegate>',
                        sid1,
                    )
                return ('三路并发一跳完成', sid1)
            barrier.wait()
            with worker_lock1:
                worker_calls1.append(rid)
            return (f'{rid} done', f'w-{rid}')

        team_orchestrator.start_team_turn(self.board, sid1, prompt='一跳三路并发', worker_executor=worker_wave1)
        self.assertTrue(_wait_until(
            lambda: (teams.public_session_info(sid1, data_dir=self.data) or {}).get('status') == 'idle'
            and not team_orchestrator.is_team_run_active(sid1)
        ))
        self.assertEqual(sorted(worker_calls1), ['researcher', 'researcher', 'reviewer'])
        self.assertEqual(teams.public_session_info(sid1, data_dir=self.data)['hop_count'], 1)
        self.assertEqual(teams.public_session_info(sid1, data_dir=self.data)['budget_hop_count'], 0)

        # 2) Multiple failures in the same wave count as one stalled wave.
        sid2 = '1b000015-0000-4000-8000-000000000015'
        cfg2 = teams.daily_dev_preset()
        cfg2['max_role_cycles'] = 2
        cfg2['max_hops'] = 20
        cfg2['final_gate']['enabled'] = False
        self._init_session(sid2, cfg2)

        lead_wave = {'n': 0}
        res_calls = {'n': 0}
        res_lock = Lock()

        def worker_waves(role, full_prompt, instruction):
            rid = role['id']
            if rid == 'lead':
                lead_wave['n'] += 1
                if lead_wave['n'] in (1, 2):
                    return (
                        f'<tower-delegate to="researcher">波{lead_wave["n"]}-A</tower-delegate>\n'
                        f'<tower-delegate to="researcher">波{lead_wave["n"]}-B</tower-delegate>',
                        sid2,
                    )
                return ('<tower-delegate to="researcher">波3应被拦截</tower-delegate>', sid2)
            with res_lock:
                res_calls['n'] += 1
                idx = res_calls['n']
            return ('检查失败：依赖未就绪', f'w-res-{idx}')

        team_orchestrator.start_team_turn(self.board, sid2, prompt='多波并发收敛测试', worker_executor=worker_waves)
        self.assertTrue(_wait_until(
            lambda: (teams.public_session_info(sid2, data_dir=self.data) or {}).get('status') == 'paused_checkpoint'
            and not team_orchestrator.is_team_run_active(sid2)
        ))
        pub2 = teams.public_session_info(sid2, data_dir=self.data)
        self.assertEqual(res_calls['n'], 4)
        self.assertEqual(pub2['hop_count'], 2)
        self.assertEqual(pub2['budget_hop_count'], 2)
        self.assertEqual(pub2['checkpoint']['kind'], 'convergence_guard')
        self.assertEqual(pub2['checkpoint']['next_role_id'], 'researcher')
        self.assertEqual(pub2['checkpoint']['stall_kind'], 'role_stall')
        self.assertEqual(pub2['checkpoint']['stall_count'], 2)

    def test_convergence_takes_priority_over_exhausted_budget_and_resumes_with_both_extended(self):
        sid = '1b000017-0000-4000-8000-000000000017'
        cfg = teams.daily_dev_preset()
        cfg['max_hops'] = 3
        cfg['max_role_cycles'] = 3
        cfg['final_gate']['enabled'] = False
        self._init_session(sid, cfg)
        briefs = (
            '检查远端镜像仓库的健康状态和配额',
            '采集进程退出状态与部署回滚事件',
            '核验反向代理重载权限和端口绑定',
            '读取会话汇总和健康探针执行结果',
        )
        replies = iter(('构建失败：镜像层不可用', '执行退出码 3', '请求未能完成', '检查通过'))
        calls = []

        def worker(role, full_prompt, instruction):
            if role['id'] == 'lead':
                if '已向主控请求调整' in instruction:
                    # The pending third check changes phase, so let the
                    # coordinator reissue it after reading the feedback.
                    return (''.join(
                        f'<tower-delegate to="ops" parallel="false">{brief}</tower-delegate>' for brief in briefs[2:]
                    ), sid)
                if '执行反馈' in instruction:
                    return ('结单', sid)
                return (''.join(
                    f'<tower-delegate to="ops" parallel="false">{brief}</tower-delegate>' for brief in briefs
                ), sid)
            calls.append(instruction)
            return (next(replies), 'w-ops')

        team_orchestrator.start_team_turn(self.board, sid, prompt='验证运维回执熔断', worker_executor=worker)
        self.assertTrue(_wait_until(
            lambda: not team_orchestrator.is_team_run_active(sid)
            and teams.public_session_info(sid, data_dir=self.data)['status'] == 'paused_checkpoint'
        ))
        cp = teams.public_session_info(sid, data_dir=self.data)['checkpoint']
        self.assertEqual((cp['kind'], cp['stall_kind'], cp['stall_count'], cp['stall_limit']),
                         ('convergence_guard', 'role_stall', 3, 3))
        self.assertEqual((cp['dynamic_hops'], cp['dynamic_hop_budget']), (3, 3))
        self.assertEqual(cp['dynamic_budget_hops'], 3)
        self.assertIn('连续 3 轮未产生实质新进展', cp['reason'])
        self.assertEqual(cp['pending_instruction'], briefs[3])
        self.assertEqual(calls, list(briefs[:3]))

        team_orchestrator.start_team_turn(
            self.board, sid, resume_checkpoint=True, expected_checkpoint_id=cp['checkpoint_id'],
            worker_executor=worker,
        )
        self.assertTrue(_wait_until(
            lambda: not team_orchestrator.is_team_run_active(sid)
            and teams.public_session_info(sid, data_dir=self.data)['status'] == 'idle'
        ))
        self.assertEqual(calls, list(briefs))
        checkpoints = [e for e in teams.list_ledger_entries(sid) if e['entry_kind'] == 'checkpoint']
        self.assertEqual(len(checkpoints), 1)
        self.assertEqual(teams.public_session_info(sid, data_dir=self.data)['hop_count'], 4)

    def test_harness_resume_preserves_stalls_across_single_parallel_and_coordinator_pauses(self):
        for idx, paused_step in enumerate(('single', 'parallel', 'coordinator'), start=20):
            with self.subTest(paused_step=paused_step):
                sid = f'1b0000{idx}-0000-4000-8000-0000000000{idx}'
                cfg = teams.daily_dev_preset()
                cfg['final_gate']['enabled'] = False
                self._init_session(sid, cfg)
                connected = False
                ops_calls = []
                probe = '<tower-delegate to="ops" parallel="false">重测</tower-delegate>'

                def worker(role, _full_prompt, instruction):
                    rid = role['id']
                    if rid == 'lead':
                        if '执行反馈' in instruction:
                            if paused_step == 'coordinator':
                                if not connected:
                                    raise team_orchestrator._HarnessUnavailablePause(
                                        role=role, host=role['host'], reason='主控宿主断开',
                                    )
                                return probe * 2, sid
                            return '已收齐回执', sid
                        if paused_step == 'coordinator':
                            return probe * 2, sid
                        operator = '<tower-delegate to="operator">核对桌面</tower-delegate>'
                        sibling = '<tower-delegate to="qa">核对手机</tower-delegate>'
                        return probe * 2 + operator + (sibling if paused_step == 'parallel' else '') + probe * 2, sid
                    if rid == 'operator' and not connected:
                        raise team_orchestrator._HarnessUnavailablePause(
                            role=role, host=role['host'], reason='执行宿主断开',
                        )
                    if rid == 'ops':
                        ops_calls.append(instruction)
                        return '检查失败：服务无法连接', 'w-ops'
                    return '核对通过', f'w-{rid}'

                team_orchestrator.start_team_turn(self.board, sid, prompt='验证宿主恢复保留状态', worker_executor=worker)
                self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))
                cp = teams.public_session_info(sid, data_dir=self.data)['checkpoint']
                self.assertEqual(cp['kind'], 'harness_unavailable')
                self.assertEqual(cp['dynamic_hops'], 2 if paused_step == 'coordinator' else 3)
                self.assertEqual(cp['dynamic_convergence_state']['role_stall_counts']['ops'], 2)
                saved_trace = cp['dynamic_convergence_state']['role_traces']['ops']
                self.assertEqual([entry['round'] for entry in saved_trace], [1, 2])
                self.assertEqual(len(ops_calls), 2)

                connected = True
                team_orchestrator.start_team_turn(
                    self.board, sid, resume_checkpoint=True, expected_checkpoint_id=cp['checkpoint_id'],
                    worker_executor=worker,
                )
                self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))
                cp = teams.public_session_info(sid, data_dir=self.data)['checkpoint']
                # A recovered coordinator emits a fresh wave. Its duplicate is
                # skipped until the coordinator sees the nudge and reissues it.
                expected_runs = 2 if paused_step == 'coordinator' else 3
                self.assertEqual((cp['kind'], cp['stall_kind'], cp['stall_count']),
                                 ('convergence_guard', 'role_stall', expected_runs))
                self.assertEqual(cp['stall_trace'][:2], saved_trace)
                if expected_runs == 2:
                    self.assertEqual(cp['stall_trace'], saved_trace)
                    self.assertIn('再次派发同一工作', cp['reason'])
                else:
                    self.assertEqual(cp['stall_trace'][-1], {
                        'round': cp['dynamic_hops'], 'role_id': 'ops', 'role_mention': 'ops',
                        'outcome': 'fail', 'summary': '检查失败：服务无法连接',
                    })
                ledger_checkpoint = teams.list_ledger_entries(sid)[-1]
                self.assertEqual(ledger_checkpoint['entry_kind'], 'checkpoint')
                self.assertEqual(ledger_checkpoint['meta']['stall_trace'], cp['stall_trace'])
                self.assertEqual(len(ops_calls), expected_runs)

    def test_initial_coordinator_harness_resume_receives_zero_hop_state(self):
        sid = '1b000023-0000-4000-8000-000000000023'
        self._init_session(sid)
        blocked = True

        def worker(role, _full_prompt, _instruction):
            if blocked:
                raise team_orchestrator._HarnessUnavailablePause(role=role, host=role['host'], reason='主控宿主断开')
            return '主控已恢复', sid

        team_orchestrator.start_team_turn(self.board, sid, prompt='验证首棒恢复', worker_executor=worker)
        self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))
        cp = teams.public_session_info(sid, data_dir=self.data)['checkpoint']
        self.assertEqual((cp['kind'], cp['dynamic_hops'], cp['dynamic_coordinator_role_id']),
                         ('harness_unavailable', 0, None))
        convergence_state = cp['dynamic_convergence_state']

        blocked = False
        with patch.object(team_orchestrator, '_run_dynamic_flow', wraps=team_orchestrator._run_dynamic_flow) as flow:
            team_orchestrator.start_team_turn(
                self.board, sid, resume_checkpoint=True, expected_checkpoint_id=cp['checkpoint_id'],
                worker_executor=worker,
            )
            self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))
        self.assertEqual(flow.call_args.kwargs['resume_frame']['convergence_state'], convergence_state)
        self.assertEqual(teams.public_session_info(sid, data_dir=self.data)['status'], 'idle')

    def test_new_acceptance_pass_resets_stall_before_next_dispatch(self):
        sid = '1b000018-0000-4000-8000-000000000018'
        cfg = teams.daily_dev_preset()
        cfg['max_role_cycles'] = 2
        cfg['final_gate']['enabled'] = False
        self._init_session(sid, cfg)
        teams.upsert_acceptance_items(sid, ['健康检查返回 HTTP 200'])
        item_key = teams.list_acceptance_items(sid)[0]['item_key']
        calls = []

        def worker(role, full_prompt, instruction):
            rid = role['id']
            if rid == 'lead':
                if '执行反馈' in instruction:
                    return ('已收齐验收回执', sid)
                probe = '<tower-delegate to="ops" parallel="false">重测</tower-delegate>'
                return (probe * 2 + '<tower-delegate to="qa">核对健康检查</tower-delegate>' + probe, sid)
            calls.append(rid)
            if rid == 'qa':
                teams.apply_gate_acceptance_updates(sid, [
                    {'item_key': item_key, 'status': 'passed', 'evidence': '健康探针 HTTP 200'},
                ])
                return ('验收项已通过', 'w-qa')
            return ('检查失败：预发布探针不可用', 'w-ops')

        team_orchestrator.start_team_turn(self.board, sid, prompt='验收项推进后继续派单', worker_executor=worker)
        self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))
        pub = teams.public_session_info(sid, data_dir=self.data)
        self.assertEqual(pub['status'], 'idle', pub['last_error'])
        self.assertEqual(calls, ['ops', 'ops', 'qa', 'ops'])
        self.assertEqual(pub['acceptance_items'][0]['status'], 'passed')

    def test_adding_wave_budget_preserves_consecutive_stalls(self):
        sid = '1b000019-0000-4000-8000-000000000019'
        cfg = teams.daily_dev_preset()
        cfg['max_hops'] = 2
        cfg['max_role_cycles'] = 3
        cfg['final_gate']['enabled'] = False
        self._init_session(sid, cfg)
        calls = []

        def worker(role, full_prompt, instruction):
            if role['id'] == 'lead':
                return ('<tower-delegate to="ops" parallel="false">重测</tower-delegate>' * 4, sid)
            calls.append(instruction)
            return ('检查失败：服务无法连接', 'w-ops')

        team_orchestrator.start_team_turn(self.board, sid, prompt='分别核验波次预算与连续停滞', worker_executor=worker)
        self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))
        budget_pause = teams.public_session_info(sid, data_dir=self.data)['checkpoint']
        self.assertEqual(budget_pause['kind'], 'hop_limit_guard')
        self.assertEqual(len(calls), 2)
        self.assertEqual(
            budget_pause['reason'],
            '本轮非产出/返修波次已消耗 2/2 预算，还有 2 项待派发任务（下一棒 @ops）。请确认是否继续追加下一段预算。',
        )

        team_orchestrator.start_team_turn(
            self.board, sid, resume_checkpoint=True, expected_checkpoint_id=budget_pause['checkpoint_id'],
            worker_executor=worker,
        )
        self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))
        stall_pause = teams.public_session_info(sid, data_dir=self.data)['checkpoint']
        self.assertEqual((stall_pause['kind'], stall_pause['stall_kind'], stall_pause['stall_count']),
                         ('convergence_guard', 'role_stall', 3))
        self.assertEqual(stall_pause['dynamic_hop_budget'], 4)
        self.assertEqual(len(calls), 3)

    def test_repeated_self_review_cannot_keep_dispatching_after_budget_is_spent(self):
        sid = '1b000034-0000-4000-8000-000000000034'
        cfg = teams.daily_dev_preset()
        cfg['max_hops'] = 1
        cfg['final_gate']['enabled'] = False
        self._init_session(sid, cfg)
        calls = []
        self_review = '<tower-delegate to="coder" mode="review">审查自己的改动</tower-delegate>'

        def worker(role, full_prompt, instruction):
            calls.append((role['id'], role.get('action_mode')))
            if role['id'] == 'coder':
                (self.workspace / 'implementation.py').write_text('value = 1\n', encoding='utf-8')
                return ('改动已实现', 'w-coder')
            if '执行反馈' not in instruction:
                return ('<tower-delegate to="coder">实现改动</tower-delegate>' + self_review, sid)
            self.assertIn('已阻止 @coder 审查自己在本轮的改动', instruction)
            return (self_review, sid)

        team_orchestrator.start_team_turn(self.board, sid, prompt='实现改动并发起审查', worker_executor=worker)
        self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))
        pub = teams.public_session_info(sid, data_dir=self.data)
        self.assertEqual((pub['status'], pub['hop_count'], pub['budget_hop_count']), ('paused_checkpoint', 2, 1))
        self.assertEqual(pub['checkpoint']['hop_limit_kind'], 'budget')
        self.assertEqual(calls, [('lead', None), ('coder', None), ('lead', None)])
        blocked = [e for e in teams.list_ledger_entries(sid) if e['meta'].get('self_review_blocked')]
        self.assertEqual(len(blocked), 1)

    def test_escalation_at_hop_limit_pauses_cleanly_and_resumes_takeover(self):
        sid = '1b000016-0000-4000-8000-000000000016'
        cfg = teams.daily_dev_preset()
        cfg['max_hops'] = 1
        cfg['entry_role'] = 'researcher'
        cfg['final_gate']['enabled'] = False
        next(r for r in cfg['roles'] if r['id'] == 'researcher')['can_delegate'] = True
        self._init_session(sid, cfg)

        calls = []

        def worker(role, full_prompt, instruction):
            rid = role['id']
            calls.append((rid, role.get('action_mode'), role.get('phase_label'), instruction))
            if rid == 'researcher':
                if '执行反馈' not in instruction:
                    return ('<tower-delegate to="ops">先查运行态</tower-delegate>', sid)
                return ('<tower-delegate to="lead" escalate="true">需要主控升级接管</tower-delegate>', sid)
            if rid == 'ops':
                return ('检查失败：运行态探针无法连接', 'w-ops-esc')
            return ('主控已接管并完成交付', sid)

        team_orchestrator.start_team_turn(self.board, sid, prompt='一线摸底后升级测试', worker_executor=worker)
        self.assertTrue(_wait_until(
            lambda: (teams.public_session_info(sid, data_dir=self.data) or {}).get('status') == 'paused_checkpoint'
            and not team_orchestrator.is_team_run_active(sid)
        ))
        pub = teams.public_session_info(sid, data_dir=self.data)
        cp = pub['checkpoint']
        self.assertEqual(cp['kind'], 'hop_limit_guard')
        self.assertEqual(cp['next_role_id'], 'lead')
        self.assertEqual(cp['dynamic_resume_role_id'], 'lead')
        self.assertIsNone(cp['dynamic_coordinator_role_id'])
        self.assertTrue(cp['escalated_to_coordinator'])
        self.assertTrue(cp['pending_escalation_takeover'])
        self.assertEqual(cp['action_mode'], 'escalate')
        self.assertEqual(cp['phase_label'], '升级总控')
        self.assertEqual(cp['hop_count'], 1)
        self.assertEqual(cp['hop_limit'], 1)
        self.assertEqual(cp['pending_count'], 1)

        team_orchestrator.start_team_turn(
            self.board, sid, resume_checkpoint=True, expected_checkpoint_id=cp['checkpoint_id'],
            worker_executor=worker,
        )
        self.assertTrue(_wait_until(
            lambda: (teams.public_session_info(sid, data_dir=self.data) or {}).get('status') == 'idle'
            and not team_orchestrator.is_team_run_active(sid)
        ))
        self.assertEqual([c[0] for c in calls], ['researcher', 'ops', 'researcher', 'lead'])
        finished = teams.public_session_info(sid, data_dir=self.data)
        self.assertEqual((finished['hop_count'], finished['budget_hop_count']), (2, 1))
        self.assertEqual((calls[-1][1], calls[-1][2]), ('escalate', '升级总控'))
        self.assertIn('需要主控升级接管', calls[-1][3])
        entries = teams.list_ledger_entries(sid)
        self.assertEqual(sum(bool(e['meta'].get('escalated')) for e in entries), 1)

    def test_receipts_have_clean_independent_review_and_gate_forwarding(self):
        roles = {
            'coder': {'id': 'coder', 'permission_mode': 'write', 'review_gate': False},
            'reviewer': {'id': 'reviewer', 'permission_mode': 'read_only', 'review_gate': True},
            'qa': {'id': 'qa', 'permission_mode': 'read_only', 'review_gate': False},
        }
        write_entry = {
            'seq': 10,
            'role_id': 'coder',
            'text': '已完成实现并通过定向单测',
            'meta': {'permission_mode': 'write', 'action_mode': 'code', 'changed_files': ['api.py']},
        }
        clean_review = {
            'seq': 11,
            'role_id': 'reviewer',
            'text': '审查通过，未发现 P0/P1 阻断缺陷，无 P0/P1，0 个 P0，建议放行。',
            'meta': {'permission_mode': 'read_only', 'action_mode': 'review', 'verdict': 'PASS'},
        }
        self.assertTrue(team_orchestrator._receipts_have_clean_independent_review([write_entry, clean_review], roles))

        # Action mode review from read-only non-reviewer role also counts
        qa_clean = {
            'seq': 12,
            'role_id': 'qa',
            'text': '独立核查通过，无阻断缺陷。',
            'meta': {'permission_mode': 'read_only', 'action_mode': 'review'},
        }
        self.assertTrue(team_orchestrator._receipts_have_clean_independent_review([write_entry, qa_clean], roles))

        # Blocking phrases must return False
        for bad_text in (
            'REQUEST_CHANGES: 缺少鉴权检查',
            '存在 P0 阻断：空指针风险',
            '发现 P1 阻断缺陷，请处理',
            '不建议直接放行，边界未覆盖',
            '打回返修',
            '必须修复后再提交',
            '<tower-verdict status="REVISE">未通过</tower-verdict>',
        ):
            bad_review = {
                'seq': 12,
                'role_id': 'reviewer',
                'text': bad_text,
                'meta': {'permission_mode': 'read_only', 'action_mode': 'review'},
            }
            with self.subTest(bad_text=bad_text):
                self.assertFalse(
                    team_orchestrator._receipts_have_clean_independent_review([write_entry, bad_review], roles)
                )

        # Later write after review invalidates prior review
        later_write = {
            'seq': 13,
            'role_id': 'coder',
            'text': '补充修改',
            'meta': {'permission_mode': 'write', 'changed_files': ['api.py']},
        }
        self.assertFalse(
            team_orchestrator._receipts_have_clean_independent_review([write_entry, clean_review, later_write], roles)
        )

        # Non-read-only reviewer is NOT independent
        write_reviewer = {
            'seq': 14,
            'role_id': 'reviewer',
            'text': '审查通过',
            'meta': {'permission_mode': 'write', 'action_mode': 'review'},
        }
        self.assertFalse(
            team_orchestrator._receipts_have_clean_independent_review([write_entry, write_reviewer], {
                'coder': roles['coder'],
                'reviewer': {'id': 'reviewer', 'permission_mode': 'write', 'review_gate': True},
            })
        )

        # End-to-end check: _audit_closing_reply forwards has_independent_review in turn_ctx
        sid = '1b000020-0000-4000-8000-000000000020'
        cfg = teams.daily_dev_preset()
        self._init_session(sid, cfg)
        turn_start_seq = teams.append_ledger_entry(sid, 'user', '开发并审查')
        teams.append_ledger_entry(
            sid, 'role_reply', write_entry['text'], role_id='coder', meta=write_entry['meta'],
        )
        teams.append_ledger_entry(
            sid, 'role_reply', clean_review['text'], role_id='reviewer', meta=clean_review['meta'],
        )
        lead = next(r for r in teams.active_roles(cfg) if r['id'] == 'lead')
        with patch.object(final_gate, 'explain_gate_mode', wraps=final_gate.explain_gate_mode) as explain, \
             patch.object(final_gate, 'evaluate', return_value={
                 'verdict': 'PASS', 'summary': '审查已核对', 'hard_issues': [], 'advisory_notes': [],
             }) as evaluate:
            res = team_orchestrator._audit_closing_reply(
                self.board, sid, cfg, lead,
                {'clean_reply': '已完成', 'changed_files': [], 'reply_meta': {'host': 'codex'}},
                teams.normalize_final_gate(cfg.get('final_gate')), str(self.workspace),
                user_goal='开发并审查', turn_user_text='开发并审查',
                turn_start_seq=turn_start_seq, initial_workspace={}, round_number=1,
                stop_event=Event(),
            )
        self.assertEqual(res['gate_verdict'], 'PASS')
        self.assertEqual(res['tier_reason'], 'delivery_review')
        self.assertTrue(explain.call_args.args[1]['has_independent_review'])
        receipts = evaluate.call_args.kwargs['receipts']
        self.assertEqual([receipt['role'] for receipt in receipts], ['coder', 'reviewer'])
        self.assertEqual(receipts[-1]['meta']['verdict'], 'PASS')

    def test_parallel_batch_partial_failure_commits_error_and_preserves_siblings(self):
        sid = '1b000021-0000-4000-8000-000000000021'
        cfg = teams.daily_dev_preset()
        cfg['final_gate']['enabled'] = False
        self._init_session(sid, cfg)

        lead_calls = []

        def worker(role, _full_prompt, instruction):
            rid = role['id']
            if rid == 'lead':
                lead_calls.append(instruction)
                if '执行反馈' in instruction:
                    return ('主控已收到成功回执与异常报告', sid)
                return (
                    '<tower-delegate to="reviewer" slice="逻辑审查">请审查逻辑</tower-delegate>'
                    '<tower-delegate to="reviewer" slice="安全审查">请审查安全</tower-delegate>'
                    '<tower-delegate to="ops">请核查运行态</tower-delegate>',
                    sid,
                )
            if rid == 'reviewer':
                return (f'审查完成：{instruction[:20]}<tower-verdict status="PASS"/>', f'w-{rid}')
            raise RuntimeError('上游通道连接超时')

        team_orchestrator.start_team_turn(self.board, sid, prompt='并行核验并容忍局部异常', worker_executor=worker)
        self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))
        pub = teams.public_session_info(sid, data_dir=self.data)
        self.assertEqual(pub['status'], 'idle', pub['last_error'])
        self.assertEqual(len(lead_calls), 2)
        self.assertIn('审查完成', lead_calls[1])
        self.assertIn('【子角色执行异常】上游通道连接超时', lead_calls[1])

        entries = teams.list_ledger_entries(sid)
        role_replies = [e for e in entries if e['entry_kind'] == 'role_reply' and e['role_id'] != 'lead']
        self.assertEqual(len(role_replies), 3)
        ops_reply = next(e for e in role_replies if e['role_id'] == 'ops')
        self.assertTrue(ops_reply['meta'].get('worker_error'))
        self.assertIn('上游通道连接超时', ops_reply['meta'].get('error') or '')
        self.assertIn('【子角色执行异常】上游通道连接超时', ops_reply['text'])

        # If ALL workers in the batch fail, preserve raise behavior
        sid_all_fail = '1b000022-0000-4000-8000-000000000022'
        self._init_session(sid_all_fail, cfg)

        def all_fail_worker(role, _full_prompt, _instruction):
            if role['id'] == 'lead':
                return (
                    '<tower-delegate to="reviewer">审查</tower-delegate>'
                    '<tower-delegate to="ops">运维</tower-delegate>',
                    sid_all_fail,
                )
            raise RuntimeError(f"{role['id']} 全部失败")

        team_orchestrator.start_team_turn(self.board, sid_all_fail, prompt='全员失败测试', worker_executor=all_fail_worker)
        self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid_all_fail)))
        pub_fail = teams.public_session_info(sid_all_fail, data_dir=self.data)
        self.assertEqual(pub_fail['status'], 'failed')
        self.assertIn('全部失败', pub_fail['last_error'])

    def test_parallel_batch_empty_reply_worker_synthesizes_explicit_failure_receipt(self):
        sid = '1b000023-0000-4000-8000-000000000023'
        cfg = teams.daily_dev_preset()
        cfg['final_gate']['enabled'] = False
        self._init_session(sid, cfg)

        lead_calls = []
        orig_execute = team_orchestrator._execute_role_step

        def patched_execute(*args, **kwargs):
            step_role = args[3]
            if step_role['id'] == 'ops':
                return {
                    'reply_meta': {
                        'role_name': step_role['name'],
                        'mention': step_role['mention'],
                        'color': step_role['color'],
                        'host': step_role['host'],
                        'harness': step_role['harness'],
                        'actual_harness': 'cli',
                        'permission_mode': step_role['permission_mode'],
                        'is_intermediate': True,
                        'is_coordinator': False,
                        'changed_files': [],
                        'error': 'Codex task_complete error with null last_agent_message',
                    },
                    'seq': None,
                    'raw_reply': '',
                    'clean_reply': '   ',
                    'changed_files': [],
                    'verdict': None,
                    'verdict_reason': '',
                    'delegations': [],
                    'actual_harness': 'cli',
                    'worker_binding_role_id': kwargs.get('worker_binding_role_id') or step_role['id'],
                }
            return orig_execute(*args, **kwargs)

        def worker(role, _full_prompt, instruction):
            if role['id'] == 'lead':
                lead_calls.append(instruction)
                if '执行反馈' in instruction:
                    return ('主控已收到回执', sid)
                return (
                    '<tower-delegate to="reviewer">请审查代码</tower-delegate>'
                    '<tower-delegate to="ops">请检查环境</tower-delegate>',
                    sid,
                )
            return ('代码审查通过<tower-verdict status="PASS"/>', 'w-rev')

        with patch.object(team_orchestrator, '_execute_role_step', side_effect=patched_execute):
            team_orchestrator.start_team_turn(self.board, sid, prompt='空回执兜底测试', worker_executor=worker)
            self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))

        pub = teams.public_session_info(sid, data_dir=self.data)
        self.assertEqual(pub['status'], 'idle', pub['last_error'])
        self.assertEqual(len(lead_calls), 2)
        self.assertIn('代码审查通过', lead_calls[1])
        self.assertIn('【子角色执行异常 · 无有效回执】Codex task_complete error with null last_agent_message', lead_calls[1])

        ops_entries = [
            e for e in teams.list_ledger_entries(sid)
            if e['entry_kind'] == 'role_reply' and e['role_id'] == 'ops'
        ]
        self.assertEqual(len(ops_entries), 1)
        self.assertTrue(ops_entries[0]['meta'].get('worker_error'))
        self.assertIn('【子角色执行异常 · 无有效回执】', ops_entries[0]['text'])

    def test_non_git_workspace_snapshot_and_audit_only_sends_changed_files(self):
        # Non-git workspace with ignored noisy dirs and regular files
        (self.workspace / 'unchanged.py').write_text('keep = 1\n', encoding='utf-8')
        (self.workspace / 'to_modify.py').write_text('val = 1\n', encoding='utf-8')
        (self.workspace / 'to_delete.py').write_text('gone = 1\n', encoding='utf-8')
        (self.workspace / 'node_modules' / 'pkg').mkdir(parents=True)
        (self.workspace / 'node_modules' / 'pkg' / 'index.js').write_text('x', encoding='utf-8')
        (self.workspace / '__pycache__').mkdir()
        (self.workspace / '__pycache__' / 'mod.pyc').write_bytes(b'\x00\x01')

        init_ws = team_orchestrator._snapshot_workspace_files(str(self.workspace))
        self.assertEqual(set(init_ws), {'unchanged.py', 'to_modify.py', 'to_delete.py'})
        self.assertTrue(all(v[0] == 'FS' for v in init_ws.values()))

        # Mutate workspace: modify, add nested file, delete
        (self.workspace / 'to_modify.py').write_text('val = 2\nextra = 3\n', encoding='utf-8')
        (self.workspace / 'sub').mkdir()
        (self.workspace / 'sub' / 'added.py').write_text('new = True\n', encoding='utf-8')
        (self.workspace / 'to_delete.py').unlink()

        after_ws = team_orchestrator._snapshot_workspace_files(str(self.workspace))
        diff = team_orchestrator._diff_workspace_snapshots(init_ws, after_ws)
        self.assertEqual(diff, ['sub/added.py', 'to_delete.py (已删除/还原)', 'to_modify.py'])
        self.assertEqual(
            team_orchestrator._measure_turn_change_scope(str(self.workspace), init_ws, after_ws, []),
            (3, None),
        )

        # Bounds enforcement returns {} cleanly
        self.assertEqual(team_orchestrator._snapshot_non_git_workspace(str(self.workspace), max_files=2), {})
        self.assertEqual(team_orchestrator._snapshot_non_git_workspace(str(self.workspace), time_budget=0.0), {})
        deep = self.workspace / 'd1' / 'd2' / 'd3'
        deep.mkdir(parents=True)
        (deep / 'deep.py').write_text('x = 1\n', encoding='utf-8')
        # Depth cap prunes deep subtrees without discarding shallow source files; explicit scope_paths still tracks scoped files.
        shallow = team_orchestrator._snapshot_non_git_workspace(str(self.workspace), max_depth=2)
        self.assertIn('to_modify.py', shallow)
        self.assertNotIn('d1/d2/d3/deep.py', shallow)
        scoped = team_orchestrator._snapshot_workspace_files(str(self.workspace), scope_paths=['d1/d2/d3/deep.py'])
        self.assertEqual(set(scoped.keys()), {'d1/d2/d3/deep.py'})

        # Clean up deep dir and verify _audit_closing_reply never dumps unchanged 'FS' entries
        (deep / 'deep.py').unlink()
        deep.rmdir()
        (self.workspace / 'd1' / 'd2').rmdir()
        (self.workspace / 'd1').rmdir()

        sid = '1b000024-0000-4000-8000-000000000024'
        cfg = teams.daily_dev_preset()
        self._init_session(sid, cfg)
        turn_start_seq = teams.append_ledger_entry(sid, 'user', '修改非 Git 目录文件')
        teams.append_ledger_entry(
            sid, 'role_reply', '已修改并验证通过', role_id='coder',
            meta={'permission_mode': 'write',
                  'changed_files': ['to_modify.py', 'sub/added.py', 'to_delete.py (已删除/还原)']},
        )
        lead = next(r for r in teams.active_roles(cfg) if r['id'] == 'lead')
        eval_kwargs = {}

        def fake_eval(*args, **kwargs):
            eval_kwargs.update(kwargs)
            return {'verdict': 'PASS', 'summary': 'ok', 'hard_issues': [], 'advisory_notes': []}

        with patch.object(final_gate, 'evaluate', side_effect=fake_eval):
            team_orchestrator._audit_closing_reply(
                self.board, sid, cfg, lead,
                {'clean_reply': '已完成交付', 'changed_files': [], 'reply_meta': {'host': 'codex'}},
                teams.normalize_final_gate(cfg.get('final_gate')), str(self.workspace),
                user_goal='修改非 Git 目录文件', turn_user_text='修改非 Git 目录文件',
                turn_start_seq=turn_start_seq, initial_workspace=init_ws, round_number=1,
                stop_event=Event(),
            )
        ws_status = eval_kwargs.get('workspace_status')
        self.assertEqual(ws_status, ['A sub/added.py', 'M to_modify.py', 'D to_delete.py'])
        self.assertFalse(any('unchanged.py' in line for line in ws_status))


if __name__ == '__main__':
    unittest.main()
