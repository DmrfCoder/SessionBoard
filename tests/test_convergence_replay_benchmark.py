"""Replay anonymized step sequences reconstructed from the historical case summaries."""

import unittest

from tests.test_convergence_guard import CODER, OPS, QA, REVIEW, round_trip, step
from tatai.core.convergence_guard import ConvergenceTracker


def dispatch(tracker, entry):
    role, brief, details, _ = entry
    intent = {'slice_label': details.get('slice'), 'scope_paths': details.get('scope'), 'brief': brief}
    nudge = tracker.should_soft_nudge(role, **intent)
    if nudge:
        tracker.mark_soft_nudged(role['id'], slice_label=intent['slice_label'], scope_paths=intent['scope_paths'])
    return tracker.should_pause(role, **intent)


def replay(steps, next_step):
    tracker = ConvergenceTracker(3)
    for index, entry in enumerate(steps):
        pause = dispatch(tracker, entry)
        if pause:
            return index, pause
        tracker.observe_wave([entry], 0)
        tracker = round_trip(tracker)
    return len(steps), dispatch(tracker, next_step)


def fixed_case(steps):
    return replay(steps, steps[-1])


class HistoricalReplayBenchmark(unittest.TestCase):
    def test_no_false_pauses_and_all_known_stalls_block_at_the_expected_dispatch(self):
        regression = 'FAILED tests/test_precision.py::test_rounding - AssertionError\n244 passed, 1 failed'
        worktree_path = '/redacted/checkouts/isolated'
        first_commit = step(CODER, '定向测试 12 passed，已提交', slice_label='降级交接', meta={
            'commit_deltas': [{'sha': 'bd9120f', 'worktree': worktree_path, 'files': ['handoff.py']}],
        })
        second_commit = step(CODER, '定向测试 8 passed，已提交', slice_label='合流边界', meta={
            'commit_deltas': [{'sha': 'bd91210', 'worktree': worktree_path, 'files': ['merge.py']}],
        })
        dispatch_fix = step(CODER, '定向单测 245 passed', slice_label='全量验证', scope=['tests/test_precision.py'],
                            brief='按失败日志修复精度断言', changed_files=['tests/test_precision.py'])
        final_regression = step(OPS, '245 passed', slice_label='全量验证', brief='复跑全量回归')
        cloud_runs = [
            step(QA, f'{device} 真机已通过\n测试失败：另一机型待补测', slice_label=wave,
                 meta={'passed_metrics': [device], 'step_status': 'failed'})
            for wave, device in [('Wave A', 'device-alpha'), ('Wave B-1', 'device-beta'), ('Wave B-2', 'device-gamma')]
        ]
        experiments = [
            step(OPS, f'{engine} 实验测试失败，产物 reports/{engine}.json', slice_label=engine,
                 meta={'step_status': 'failed'})
            for engine in ('engine-a', 'engine-b', 'engine-c')
        ]
        first_revisions = [
            step(REVIEW, '首次审查打回，发现边界用例缺失', slice_label=f'Milestone {index}',
                 scope=[f'src/part_{index}.py'], verdict='REVISE')
            for index in range(1, 4)
        ]

        false_cases = {
            '29fa2677': replay(
                [first_commit, second_commit, step(OPS, regression, slice_label='全量验证'), dispatch_fix],
                final_regression,
            ),
            'b7996874': replay(cloud_runs, step(QA, '执行下一真机波次', slice_label='Wave C')),
            'd56a02f8': replay(experiments, step(OPS, '执行下一引擎实验', slice_label='engine-d')),
            'cross-slice-first-revise': replay(first_revisions, step(CODER, '收口新的分片', slice_label='Milestone 4')),
            'd0f0ec3e': self.probe_replay(),
        }
        retry = step(OPS, 'FAILED tests/test_flow.py::test_response\n1 failed', slice_label='只读回归')
        cloud_blockers = [
            step(QA, reply, slice_label=wave)
            for wave, reply in (
                ('Wave A', '暂无可用云真机'), ('Wave B-1', '没有空闲设备'), ('Wave B-2', 'no available cloud devices'),
            )
        ]
        device_blocker = step(QA, '测试前置阻塞：无可用设备', slice_label='本地真机')
        tool_blocker = step(OPS, '缺少系统工具 hdc，无法执行校验', slice_label='工具验证')
        true_cases = {
            '3d1038ea': fixed_case([retry] * 3),
            '7eee26bf': replay(cloud_blockers, step(QA, '再申请一波云真机', slice_label='Wave B-3')),
            '6f88555b': fixed_case([device_blocker] * 3),
            '20c0794f': fixed_case([tool_blocker] * 3),
            'eb8d3301': self.rework_replay(),
        }

        for label, (waves, pause) in false_cases.items():
            with self.subTest(case=label):
                self.assertGreaterEqual(waves, 3)
                self.assertIsNone(pause)
        for label, (waves, pause) in true_cases.items():
            with self.subTest(case=label):
                self.assertEqual(waves, 7 if label == 'eb8d3301' else 3)
                self.assertIsNotNone(pause)
                self.assertEqual(pause[:2], ('rework_loop' if label == 'eb8d3301' else 'role_stall', 3))
        false_pause_rate = sum(pause is not None for _, pause in false_cases.values()) / len(false_cases)
        true_pause_rate = sum(pause is not None for _, pause in true_cases.values()) / len(true_cases)
        self.assertEqual(false_pause_rate, 0)
        self.assertEqual(true_pause_rate, 1)

    def probe_replay(self):
        tracker = ConvergenceTracker(3)
        for index, (phase, stdout) in enumerate((
            ('扫描', 'queued=18'), ('扫描', 'queued=12'), ('扫描', 'queued=6'),
            ('校验', 'queued=6'), ('校验', 'queued=1'),
        ), 1):
            stalled = tracker.observe_probe(CODER, {
                'status': 'timeout', 'label': phase, 'stdout': stdout, 'observed_change': False,
            })
            self.assertEqual(stalled, index == 1)
            tracker = round_trip(tracker)
            pause = tracker.should_pause(CODER)
            if pause:
                return index, pause
        return index, None

    def rework_replay(self):
        scope = ['src/guard.py']
        revise = step(REVIEW, '断言仍未满足', slice_label='core', scope=scope, verdict='REVISE')
        repair = step(CODER, '按审查意见修改校验规则', slice_label='core', scope=scope, changed_files=scope)
        return replay([revise, repair, revise, repair, revise, repair, revise], repair)
