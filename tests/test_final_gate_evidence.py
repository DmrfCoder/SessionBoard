from pathlib import Path
import sys
import os
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from tatai.core import final_gate_evidence as evidence


def receipt(seq, *, role='qa', action='ops', scope=(), step_status='', verdict='', **fields):
    return {
        'seq': seq, 'role': role, 'action_mode': action, 'scope_paths': list(scope),
        'meta': {'step_status': step_status, 'verdict': verdict},
        **fields,
    }


class ReceiptSignalsTests(unittest.TestCase):
    def test_waiting_requires_matching_completion(self):
        build = receipt(1, action='code', step_status='waiting', slice_label='build')
        cleanup = receipt(2, step_status='ok', slice_label='cleanup')
        self.assertEqual(evidence.extract_receipt_signals([build, cleanup])['unresolved_waiting_seqs'], [1])
        self.assertEqual(evidence.extract_receipt_signals([
            build, cleanup, receipt(3, step_status='ok', slice_label='build'),
        ])['unresolved_waiting_seqs'], [])
        unscoped = receipt(1, step_status='waiting', tree_sha='old')
        for later, expected in (
            (receipt(2, step_status='ok', tree_sha='old'), []),
            (receipt(2, step_status='ok', tree_sha='new'), [1]),
            (receipt(2, step_status='ok', scope=['src'], tree_sha='old'), [1]),
            (receipt(2, step_status='ok', scope=['.'], tree_sha='old'), []),
            (receipt(2, step_status='ok', scope=['.'], role='other', tree_sha='old'), [1]),
        ):
            self.assertEqual(evidence.extract_receipt_signals([unscoped, later])['unresolved_waiting_seqs'], expected)

    def test_failure_and_ok_signals_follow_code_boundary_but_ignore_doc_writes(self):
        failed = receipt(1, step_status='failed')
        fixed = receipt(2, action='code', step_status='ok', changed_files=['src/engine.py'])
        signals = evidence.extract_receipt_signals([failed, fixed])
        self.assertEqual(signals['unresolved_failure_seqs'], [1])
        self.assertEqual(signals['current_tree_failure_seqs'], [])
        self.assertTrue(signals['has_current_ok_step'])
        self.assertEqual(evidence.extract_receipt_signals([
            failed, fixed, receipt(3, step_status='failed'),
        ])['current_tree_failure_seqs'], [3])
        self.assertEqual(evidence.extract_receipt_signals([
            failed, {**fixed, 'changed_files': ['docs/guide.md']},
        ])['current_tree_failure_seqs'], [1])
        self.assertEqual(evidence.extract_receipt_signals([
            failed, fixed, receipt(3, role='other', step_status='ok'),
        ])['unresolved_failure_seqs'], [])
        self.assertEqual(evidence.extract_receipt_signals([
            failed, receipt(2, step_status='ok', slice_label='narrow'),
        ])['unresolved_failure_seqs'], [1])

    def test_structured_metadata_and_tags_capture_failures(self):
        receipts = [
            receipt(1, step_status='blocked', reply='等待配置'),
            receipt(2, reply='<tower-step-status progress="等待">failed</tower-step-status>'),
            receipt(3, action='review', reply='<tower-verdict status="REVISE"/>'),
            receipt(4, meta={'worker_error': 'timeout', 'step_status': 'ok'}),
            receipt(5, action='review', verdict='REJECT', step_status='ok'),
        ]
        facts, unresolved = evidence.summarize_objective_steps(receipts)
        self.assertEqual(unresolved, [1, 2, 3, 4, 5])
        self.assertEqual(facts[1]['step_status'], 'failed')
        self.assertNotIn('tower-step-status', facts[1]['reply'])
        self.assertEqual(facts[2]['verdict'], 'REVISE')
        signals = evidence.extract_receipt_signals(receipts)
        self.assertTrue(signals['has_failure_signal'])
        self.assertFalse(signals['has_passing_verification'])
        self.assertEqual([row['seq'] for row in signals['negative_excerpts']], unresolved)

    def test_plain_prose_and_waiting_progress_do_not_determine_outcome(self):
        for text in ('请求失败', '还没跑回归', '39 项全部通过', '已部署上线'):
            with self.subTest(text=text):
                result = evidence.extract_receipt_signals([{'role': 'qa', 'reply': text}])
                self.assertFalse(result['has_failure_signal'])
                self.assertFalse(result['has_passing_verification'])
        waiting = evidence.extract_receipt_signals([
            receipt(1, reply='<tower-step-status progress="退出码 9">waiting</tower-step-status>'),
        ])
        self.assertFalse(waiting['has_failure_signal'])
        self.assertFalse(waiting['has_passing_verification'])

    def test_machine_error_fallback_uses_only_strict_markers_and_missing_status(self):
        for marker in (
            'Traceback (most recent call last)', 'FAILED test_a.py', 'FAIL: case', 'ERROR: command',
            'exit code 2', 'returncode=-9', '退出码 **1**',
        ):
            with self.subTest(marker=marker):
                self.assertTrue(evidence.extract_receipt_signals([receipt(1, reply=marker)])['has_failure_signal'])
                for status in ('ok', 'waiting'):
                    self.assertFalse(
                        evidence.extract_receipt_signals([receipt(1, step_status=status, reply=marker)])['has_failure_signal'],
                    )
        for text in ('构建失败时应跳过', 'Failure examples', 'Failed to send in old version', '退出码 0'):
            self.assertFalse(evidence.extract_receipt_signals([receipt(1, reply=text)])['has_failure_signal'])

    def test_same_role_ok_only_recovers_with_same_scope_and_version(self):
        blocked = receipt(1, scope=('src/sync',), step_status='blocked', tree_sha='old')
        for recovery, expected in (
            (receipt(2, scope=('src/sync/device.py',), step_status='ok', tree_sha='old'), []),
            (receipt(2, scope=('src/sync',), step_status='ok', tree_sha='new'), [1]),
            (receipt(2, scope=('src/sync_extra',), step_status='ok', tree_sha='old'), [1]),
            (receipt(2, scope=('src/sync',), role='other', step_status='ok'), [1]),
            (receipt(2, scope=('src/sync',), step_status='waiting'), [1]),
            (receipt(2, scope=('src/sync',), step_status='failed'), [1, 2]),
            (receipt(2, step_status='ok'), [1]),
        ):
            with self.subTest(recovery=recovery):
                self.assertEqual(evidence.summarize_objective_steps([recovery, blocked])[1], expected)
        old = receipt(1, step_status='failed', slice_label='device')
        latest = receipt(2, step_status='ok', slice_label='device')
        steps, unresolved = evidence.summarize_objective_steps([old, latest])
        self.assertEqual(unresolved, [])
        self.assertEqual([step['seq'] for step in steps], [1, 2])
        self.assertEqual(evidence.summarize_objective_steps([old, latest], latest_write_seq=3)[1], [1])

    def test_review_pass_requires_independence_and_matching_scope(self):
        failed = receipt(1, role='reviewer', action='review', verdict='REVISE', scope=('src/sync',))
        for recovery, expected in (
            (receipt(2, role='peer', action='review', verdict='PASS', scope=('src/sync/engine.py',)), []),
            (receipt(2, role='peer', action='review', verdict='PASS', scope=('.',)), []),
            (receipt(2, role='peer', action='review', verdict='PASS', scope=('src/ui',)), [1]),
            (receipt(2, role='peer', action='review', verdict='PASS'), [1]),
            (receipt(2, role='peer', action='review', verdict='PASS', scope=('src/sync',), permission_mode='write'), [1]),
            (receipt(2, action='ops', step_status='ok', scope=('src/sync',)), [1]),
        ):
            with self.subTest(recovery=recovery):
                self.assertEqual(evidence.summarize_objective_steps([failed, recovery])[1], expected)
        self.assertTrue(evidence.extract_receipt_signals([
            receipt(3, role='peer', action='', verdict='PASS'),
        ], roles={'peer': {'review_gate': True, 'permission_mode': 'read_only'}})['has_independent_review_pass'])

    def test_repair_requires_overlapping_write_and_current_verification(self):
        failed = receipt(1, step_status='failed', scope=('src/engine',), tree_sha='old')
        write = receipt(2, role='coder', action='code', step_status='ok',
                        changed_files=['src/engine/sync.py'], tree_sha='new')
        check = receipt(3, role='other', action='verify', step_status='ok', scope=('src/engine',), tree_sha='new')
        self.assertEqual(evidence.summarize_objective_steps([failed, write, check])[1], [])
        self.assertEqual(evidence.summarize_objective_steps([failed, write])[1], [1])
        for update in (
            {'scope_paths': ['src/ui']}, {'tree_sha': 'old'}, {'action_mode': 'research'}, {'seq': 2},
        ):
            with self.subTest(update=update):
                self.assertEqual(evidence.summarize_objective_steps([failed, write, {**check, **update}])[1], [1])
        unrelated = {**write, 'changed_files': ['src/ui/widget.py']}
        self.assertEqual(evidence.summarize_objective_steps([failed, unrelated, check])[1], [1])
        both = {**write, 'changed_files': ['src/engine/sync.py', 'src/ui/widget.py']}
        self.assertEqual(evidence.summarize_objective_steps([
            failed, both, {**check, 'scope_paths': ['src/ui']},
        ])[1], [1])
        self.assertFalse(evidence.extract_receipt_signals([write, {**check, 'tree_sha': 'old'}])['has_passing_verification'])

    def test_verification_requires_execution_on_current_version(self):
        steps = [
            receipt(1, action='ops', reply='回执：命令已执行', phase='pre_deploy_same_tree'),
            receipt(2, action='code', step_status='ok', changed_files=['engine.py']),
            receipt(3, action='review', verdict='PASS'),
            receipt(4, action='research', step_status='ok'),
        ]
        self.assertFalse(evidence.extract_receipt_signals(steps)['has_passing_verification'])
        self.assertTrue(evidence.extract_receipt_signals([
            *steps, receipt(5, action='ops', step_status='ok'),
        ])['has_passing_verification'])
        self.assertEqual(evidence.summarize_objective_steps(steps)[0][0]['phase'], 'pre_deploy_same_tree')

    def test_queued_local_install_compatibility(self):
        for text in (
            'install-app.sh --wait-idle --detach', '本机安装已排队，等待活跃会话收尾',
            '等待会话收尾后覆盖安装', '等待本地安装收尾',
        ):
            self.assertTrue(evidence.extract_receipt_signals([{'role': 'ops', 'reply': text}])['queued_local_install_signal'])
        self.assertFalse(evidence.extract_receipt_signals([
            {'role': 'ops', 'reply': '云端部署排队中'},
        ])['queued_local_install_signal'])
        self.assertEqual(evidence.detect_heavy_ops('已部署'), [])
        self.assertFalse(evidence.is_actionable_waiver_reason('等待人工确认'))


class WorkspaceEvidenceTests(unittest.TestCase):
    def test_deleted_and_live_spellings_count_as_one_changed_file(self):
        with tempfile.TemporaryDirectory() as cwd:
            row = receipt(1, action='code', changed_files=['src/a.py (已删除/还原)'],
                          external_changed_files=[cwd + '/src/a.py'])
            steps, _ = evidence.summarize_objective_steps([row], cwd=cwd)
            self.assertEqual(steps[0]['changed_files'], ['src/a.py'])

    def test_absolute_review_scope_closes_relative_finding_and_preserves_full_scope(self):
        with tempfile.TemporaryDirectory() as cwd:
            failed = receipt(1, role='reviewer', action='review', scope=['src/a.py'], verdict='REVISE')
            for scope in [[cwd + '/src/a.py'], [cwd], ['.'], ['**']]:
                clean = receipt(2, role='reviewer', action='review', scope=scope, verdict='PASS', step_status='ok')
                signals = evidence.extract_receipt_signals([failed, clean], cwd=cwd)
                self.assertFalse(signals['has_failure_signal'])
                self.assertTrue(signals['has_independent_review_pass'])
            failed['scope_paths'] = [cwd + '/src/a.py (已删除/还原)']
            clean['scope_paths'] = ['./src/a.py']
            self.assertFalse(evidence.extract_receipt_signals([failed, clean], cwd=cwd)['has_failure_signal'])
            self.assertTrue(evidence.extract_receipt_signals([failed, clean])['has_failure_signal'])

    def test_commit_worktree_paths_normalize_and_deduplicate(self):
        with tempfile.TemporaryDirectory() as tmp:
            cwd = str(Path(tmp) / 'repo')
            r = receipt(1, action='code', changed_files=['./src/a.py'], external_changed_files=[cwd + '/src/a.py'],
                        commit_deltas=[{'sha': 'x', 'worktree': cwd, 'files': ['src/a.py', 'src/b.py (已删除/还原)']},
                                       {'sha': 'y', 'worktree': str(Path(tmp) / 'other'), 'files': ['ext.py']}])
            steps, _ = evidence.summarize_objective_steps([r], cwd=cwd)
            self.assertEqual(steps[0]['changed_files'], ['src/a.py', 'src/b.py', os.path.realpath(str(Path(tmp) / 'other/ext.py'))])
            self.assertEqual(evidence.summarize_objective_steps([r])[0][0]['changed_files'],
                             ['src/a.py', cwd + '/src/a.py', 'src/b.py', 'ext.py'])

    def test_absolute_write_and_verification_close_prior_relative_failure(self):
        with tempfile.TemporaryDirectory() as cwd:
            failed = receipt(1, step_status='failed', scope=['src/engine'], tree_sha='old')
            write = receipt(2, role='coder', action='code', step_status='ok', tree_sha='new',
                            commit_deltas=[{'sha': 'x', 'worktree': cwd, 'files': ['src/engine/sync.py']}])
            check = receipt(3, role='other', action='verify', step_status='ok',
                            scope=[cwd + '/src/engine'], tree_sha='new')
            result = evidence.extract_receipt_signals([failed, write, check], cwd=cwd)
            self.assertFalse(result['has_failure_signal'])
            self.assertTrue(result['has_passing_verification'])
            self.assertTrue(evidence.extract_receipt_signals([failed, write, check])['has_failure_signal'])
            check['tree_sha'] = 'old'
            self.assertTrue(evidence.extract_receipt_signals([failed, write, check], cwd=cwd)['has_failure_signal'])

    def test_build_prompt_forwards_workspace_coordinates(self):
        from tatai.core import final_gate
        with tempfile.TemporaryDirectory() as cwd:
            rows = [receipt(1, role='reviewer', action='review', scope=[cwd + '/src/a.py'], verdict='REVISE'),
                    receipt(2, role='reviewer', action='review', scope=['src/a.py'], verdict='PASS', step_status='ok')]
            prompt = final_gate._build_prompt('修复', [], rows, [], '完成', cwd=cwd)
            self.assertIn('"unresolved_structural_failures":[]', prompt)
            self.assertNotIn(cwd, prompt)
