import json
import unittest

from tatai.core import final_gate_evidence as evidence


class ReceiptSignalsTests(unittest.TestCase):
    def test_error_handling_descriptions_preserve_verification(self):
        for description in (
            '保留重复键冲突等原有报错', '超限明确报错', '异常报告明确标为失败',
            '编译失败或草案驳回时会清理', '公司渠道执行失败时，暂停提示会保留原因',
            '评论仅分页未完成且已有覆盖时标记部分成功',
            '验证未通过时会回滚',
        ):
            with self.subTest(description=description):
                signals = evidence.extract_receipt_signals([{
                    'role': 'qa', 'reply': f'{description}。39 项定向回归全过',
                }])
                self.assertFalse(signals['has_failure_signal'])
                self.assertTrue(signals['has_passing_verification'])

    def test_status_tag_body_and_progress_have_separate_meaning(self):
        for status in ('waiting', 'ok', 'unknown'):
            with self.subTest(status=status):
                signals = evidence.extract_receipt_signals([{
                    'role': 'qa', 'reply': f'<tower-step-status progress="阶段 > 2 项失败。退出码 1">'
                    f'{status}</tower-step-status>',
                }])
                self.assertFalse(signals['has_failure_signal'])
                self.assertFalse(signals['has_passing_verification'])
        for status in ('failed', 'blocked'):
            with self.subTest(status=status):
                signals = evidence.extract_receipt_signals([{
                    'role': 'qa', 'reply': f'<tower-step-status progress="阶段进展">{status}</tower-step-status>'
                    '\n全量复跑，39 项定向回归全过',
                }])
                self.assertTrue(signals['has_failure_signal'])

    def test_real_failure_statements_preserve_blocking_signal(self):
        for reply in (
            '失败', '报错', '1 项失败，准备重试', '运行单测时请求失败', '单测失败：读取异常',
            '回归超时，终态未返回', 'Shell 语法检查被宿主护栏拦截，尚未完成',
            '双引擎完整复验尚未完成', '在合成自检中未通过根因判断',
            '退出码 2。编译失败时会清理', '编译失败时，退出码 3',
        ):
            with self.subTest(reply=reply):
                self.assertTrue(evidence.extract_receipt_signals([{'role': 'qa', 'reply': reply}])['has_failure_signal'])

    def test_complete_retry_clears_failures_but_retains_warning(self):
        for retry in ('完整复跑', '全量用例重跑', '定向回归复跑'):
            with self.subTest(retry=retry):
                signals = evidence.extract_receipt_signals([{
                    'role': 'qa', 'reply': f'首轮运行单测时请求失败。**{retry}**，**0** 项失败，2 项跳过。',
                }])
                self.assertFalse(signals['has_failure_signal'])
                self.assertTrue(signals['has_passing_verification'])
                self.assertTrue(signals['has_skip_or_warning_signal'])
                self.assertEqual({row['kind'] for row in signals['negative_excerpts']}, {'failure', 'skip_or_warning'})

        for tail in (
            '完整复跑时仅跑了单测，**0** 项失败。',
            '完整复跑，38 项单测全过，退出码 **1**。',
            '完整复跑，38 项单测全过，退出码 `1`。',
            '完整复跑，预计 **0** 项失败。',
            '完整复跑，38 项单测全过。<tower-verdict status="REVISE"/>',
        ):
            with self.subTest(tail=tail):
                reply = f'首轮运行单测时请求失败。{tail}'
                self.assertTrue(evidence.extract_receipt_signals([{'role': 'qa', 'reply': reply}])['has_failure_signal'])
        for meta in ({'worker_error': '命令中断'}, {'step_status': 'failed'}, {'action_mode': 'review'}):
            with self.subTest(meta=meta):
                signals = evidence.extract_receipt_signals([{
                    'role': 'qa', 'reply': '首轮单测失败。完整复跑，39 项定向回归全过。', 'meta': meta,
                }])
                self.assertTrue(signals['has_failure_signal'])

    def test_negative_skip_warning_and_scope_signals(self):
        for reply in (
            '42 passed, skipped=3', '2 warnings', 'warnings: 2', '告警 2 条，需跟进',
            '跳过移动端测试', '仅跑了单测', '浏览器场景局部未覆盖', '还有未解决的遗留问题',
            'WARNING: fixtures were excluded', 'mobile cases were skipped',
            'DeprecationWarning: deprecated target API',
        ):
            with self.subTest(reply=reply):
                signals = evidence.extract_receipt_signals([{'seq': 3, 'role': 'qa', 'reply': reply}])
                self.assertTrue(signals['has_skip_or_warning_signal'])
                self.assertEqual(signals['negative_excerpts'][-1], {
                    'seq': 3, 'role': 'qa', 'kind': 'skip_or_warning', 'text': reply,
                })

    def test_failed_and_skipped_lists_and_nonzero_structured_counts(self):
        for reply, points in (
            ('失败用例：test_auth.py', (True, False)), ('失败用例 2 个', (True, False)),
            ('跳过用例：test_mobile', (False, True)), ('跳过场景：移动端', (False, True)),
            ('跳过用例 3 个', (False, True)), ('5 跳过', (False, True)),
            ('回归中跳过了支付步骤', (False, True)), ('跳过了 Android WebView 登录测试', (False, True)),
            ('1 项跳过', (False, True)), ('跳过 3 个', (False, True)),
            ('覆盖报告中的失败用例：test_auth.py', (True, False)),
            ('检查跳过用例 2 个', (False, True)),
            ('{"passed": 10, "failed": 2, "errors": 1, "warnings": 3}', (True, True)),
            ('`warnings`: 2', (False, True)), ("'errors'：1", (True, False)),
            ('只验证了登录', (False, True)), ('只覆盖登录逻辑单测', (False, True)),
            ('仅跑了单测（本工单要求全链路）', (False, True)),
            ('仅跑了定向单测（本工单要求全链路）', (False, True)),
            ('覆盖用例：测试失败回滚；退出码 2', (True, False)),
        ):
            with self.subTest(reply=reply):
                signals = evidence.extract_receipt_signals([{'role': 'qa', 'reply': reply}])
                self.assertEqual((signals['has_failure_signal'], signals['has_skip_or_warning_signal']), points)
                self.assertTrue(signals['negative_excerpts'])

    def test_history_code_description_and_clean_slice_review_keep_light_eligibility(self):
        for reply in (
            '新会话首句会跳过档案绑定弹窗', '跳过折叠', '跳过 is_l_push=1', '访客会话跳过查询',
            '跳过围栏/行内代码块', '功能会跳过围栏/行内代码块以适配测试报告',
            '跳过 Android 推送口径澄清', '读取 18 条未解决评论线程',
            '仅跑定向单测，测试全部通过', '只覆盖受影响模块单测，全部通过', '只做了摘要',
            'quitTimeout = 8s，timeout=180', '覆盖网络请求失败回滚', '覆盖工作区异常处理',
            '测试失败回滚', '新增失败用例和跳过场景验证', '编写超时场景',
            '状态机包含 `awaiting_review` / `blocked` / `failed` / `completed`',
            '“{"failed": 0, "errors": 0, "warnings": 0}”', 'ℹ skipped 0',
        ):
            with self.subTest(reply=reply):
                signals = evidence.extract_receipt_signals([{'role': 'coder', 'reply': reply}])
                self.assertEqual(signals['negative_excerpts'], [])
        for reply in (
            '本轮仅覆盖本切片 2 个文件，**阻断项**：无。PASS', '本轮只做了只读审查，PASS',
            '阻断项**：无。PASS', '__阻断项__：无。PASS', '无阻塞问题。PASS',
            '两处阻塞项均已彻底闭合。PASS', '无 P0/P1/P2 阻塞缺陷。PASS',
        ):
            with self.subTest(reply=reply):
                signals = evidence.extract_receipt_signals([{'role': 'reviewer', 'reply': reply}])
                self.assertTrue(signals['has_independent_review_pass'])
                self.assertEqual(signals['negative_excerpts'], [])
        for reply in ('**阻断项**：缺少授权校验。PASS', '未解决的审查意见：缺少回执。PASS'):
            with self.subTest(reply=reply):
                signals = evidence.extract_receipt_signals([{'role': 'reviewer', 'reply': reply}])
                self.assertFalse(signals['has_independent_review_pass'])
                self.assertTrue(signals['negative_excerpts'])

    def test_benign_skip_warning_and_timeout_descriptions(self):
        for reply in (
            '0 skipped, skipped=0, 0 warnings, warnings=0', '{"skipped": 0, "warnings": 0}',
            '无跳过、零告警、无遗留问题', "gate_mode='skip' 审查放行",
            '调整 skip 档位和超时重试逻辑', 'skip tier routes pure queries',
            '新增超时场景与跳过机制测试，测试通过', '覆盖了失败路径与告警文案',
            '0 failed, errors=0, timeout=180s', '无 P0/P1 阻断问题',
            '跳过 0 项、未覆盖项：0', 'No blocking issues',
        ):
            with self.subTest(reply=reply):
                signals = evidence.extract_receipt_signals([{'reply': reply, 'role': 'reviewer'}])
                self.assertFalse(signals['has_skip_or_warning_signal'])
                self.assertFalse(signals['has_failure_signal'])
                self.assertEqual(signals['negative_excerpts'], [])

    def test_failure_and_blocking_reviews_override_success_language(self):
        for reply in (
            '单测失败：读取异常', '回归超时，终态未返回', '退出码 -9', 'FAILED tests/test_scope.py',
            'PASS，但 P0 阻断问题仍未解决', '暂不放行，必须修复权限检查',
            'ERROR: cannot connect', '<tower-verdict status="REVISE"/>',
            'REVISE', 'Review: PASS, but blocking defect found',
        ):
            with self.subTest(reply=reply):
                signals = evidence.extract_receipt_signals([{
                    'entry_kind': 'role_reply', 'role_id': 'reviewer', 'text': reply,
                    'meta': {'permission_mode': 'read_only', 'action_mode': 'review', 'step_status': 'ok'},
                }])
                self.assertTrue(signals['has_failure_signal'])
                self.assertFalse(signals['has_independent_review_pass'])

    def test_verification_and_explicit_independent_review_are_current(self):
        receipts = [
            {'seq': 8, 'role': 'coder', 'reply': 'Ran 1537 tests in 21.4s\n\nOK'},
            {'seq': 9, 'role_id': 'review', 'text': '逐项核对完成', 'meta': {'verdict': 'PASS'}},
        ]
        roles = {'review': {'review_gate': True, 'permission_mode': 'read_only'}}
        signals = evidence.extract_receipt_signals(receipts, latest_write_seq=8, roles=roles)
        self.assertTrue(signals['has_passing_verification'])
        self.assertTrue(signals['has_independent_review_pass'])
        stale = evidence.extract_receipt_signals(receipts, latest_write_seq=10, roles=roles)
        self.assertFalse(stale['has_passing_verification'])
        self.assertFalse(stale['has_independent_review_pass'])
        self.assertFalse(evidence.extract_receipt_signals(receipts)['has_independent_review_pass'])
        unsubstantiated = evidence.extract_receipt_signals([
            {'role': 'reviewer', 'text': '已经读完了代码'},
            {'role': 'coder', 'text': '退出码 0'},
            {'role': 'ops', 'text': 'install-app.sh --local\nexit code 0'},
        ])
        self.assertFalse(unsubstantiated['has_independent_review_pass'])
        self.assertFalse(unsubstantiated['has_passing_verification'])

    def test_same_scope_retry_resolves_failure_but_keeps_original_excerpt(self):
        failed = {'seq': 4, 'role': 'qa', 'reply': '`pytest tests/full`\n2 failed'}
        narrow = {'seq': 5, 'role': 'qa', 'reply': '`pytest tests/full/test_one.py`\n1 passed'}
        recovered = {'seq': 6, 'role': 'qa', 'reply': '`pytest tests/full`\n18 passed'}
        self.assertTrue(evidence.extract_receipt_signals([failed, narrow])['has_failure_signal'])
        signals = evidence.extract_receipt_signals([failed, narrow, recovered])
        self.assertFalse(signals['has_failure_signal'])
        self.assertTrue(signals['has_passing_verification'])
        self.assertEqual(signals['negative_excerpts'][0]['text'], '2 failed')

        same_receipt = evidence.extract_receipt_signals([
            {'role': 'qa', 'reply': '首次运行失败：连接异常。\n修复后重跑原命令，18 passed'},
        ])
        self.assertFalse(same_receipt['has_failure_signal'])
        self.assertTrue(same_receipt['negative_excerpts'])

    def test_later_zero_failure_retry_stays_current_and_same_role(self):
        failed = {'seq': 3, 'role': 'qa', 'reply': '运行单测时请求失败。'}
        write = {'seq': 4, 'role': 'coder', 'reply': '已修复', 'changed_files': ['fix.py']}
        retry = {'seq': 5, 'role': 'qa', 'reply': '重新运行原验证，0 项失败。'}
        recovered = evidence.extract_receipt_signals([failed, write, retry], latest_write_seq=4)
        self.assertFalse(recovered['has_failure_signal'])
        self.assertTrue(recovered['has_passing_verification'])
        self.assertEqual(recovered['negative_excerpts'][0]['seq'], 3)
        for entries, seq in (([failed, write, dict(retry, role='other')], 4), ([failed, write, retry], 6)):
            self.assertTrue(evidence.extract_receipt_signals(entries, latest_write_seq=seq)['has_failure_signal'])

    def test_environment_and_queued_install_are_receipt_facts(self):
        signals = evidence.extract_receipt_signals([
            {'role': 'ops', 'reply': '检测到活跃多 Agent，按 --wait-idle --detach 后台排队等待收尾'},
            {'role': 'qa', 'reply': '非 debuggable 灰包且无 root 云真机，埋点通道未响应'},
        ])
        self.assertTrue(signals['queued_local_install_signal'])
        self.assertTrue(signals['uncontrollable_env_signal'])
        self.assertEqual(signals['heavy_ops_evidenced'], [])

    def test_benign_conditional_skips_in_large_passing_suite_do_not_fail_up(self):
        for reply in (
            '五个关联 Go 包以相同参数重跑竞态回归，2,452 项通过、8 项跳过、无失败。',
            '286 passed, 2 skipped, 0 failed',
            '286 passed, 2 skipped',
            'Ran 286 tests ... OK (skipped=2)',
            'Ran 286 tests in 1.23s\n\nOK (skipped=2)',
            '20 passed, 2 skipped',
        ):
            with self.subTest(reply=reply):
                signals = evidence.extract_receipt_signals([{'seq': 3, 'role': 'qa', 'reply': reply}])
                self.assertFalse(signals['has_skip_or_warning_signal'])
                self.assertFalse(signals['has_failure_signal'])
                self.assertTrue(signals['has_passing_verification'])
                self.assertEqual(signals['negative_excerpts'], [])

    def test_small_suite_or_explicit_skips_and_warnings_keep_fail_up(self):
        for reply in (
            '5 passed, 2 skipped',
            '20 passed, 3 skipped',
            '2 skipped',
            '286 passed, 2 skipped，移动端场景未覆盖',
            '286 passed, 2 skipped，存在告警',
            '286 passed, 2 skipped，存在风险',
            '286 passed, 2 skipped, WARNING: fixtures excluded',
        ):
            with self.subTest(reply=reply):
                signals = evidence.extract_receipt_signals([{'seq': 3, 'role': 'qa', 'reply': reply}])
                self.assertTrue(signals['has_skip_or_warning_signal'])
                self.assertTrue(signals['negative_excerpts'])

    def test_isolated_deprecation_warning_in_passing_verification_is_benign(self):
        for reply in (
            'Ran 50 tests in 0.8s\n\nOK\nDeprecationWarning: deprecated target API',
            '30 passed\nDeprecationWarning: old API',
        ):
            with self.subTest(reply=reply):
                signals = evidence.extract_receipt_signals([{'seq': 3, 'role': 'qa', 'reply': reply}])
                self.assertFalse(signals['has_skip_or_warning_signal'])
                self.assertFalse(signals['has_failure_signal'])
                self.assertTrue(signals['has_passing_verification'])
        mixed = evidence.extract_receipt_signals([{
            'seq': 3, 'role': 'qa', 'reply': '30 passed\nDeprecationWarning: old API\nWARNING: missing env',
        }])
        self.assertTrue(mixed['has_skip_or_warning_signal'])
        failing = evidence.extract_receipt_signals([{
            'seq': 3, 'role': 'qa', 'reply': '2 failed, 30 passed\nDeprecationWarning: old API',
        }])
        self.assertTrue(failing['has_skip_or_warning_signal'])
        self.assertTrue(failing['has_failure_signal'])

    def test_benign_runtime_and_runner_warnings_and_safety_boundaries(self):
        for reply in (
            '30 passed\nPendingDeprecationWarning: old hook',
            '30 passed\nResourceWarning: unclosed file',
            '30 passed\nSyntaxWarning: invalid escape sequence',
            'npm WARN deprecated inflight@1.0.6: This module is not supported\n25 passed',
            'yarn warning "pkg > dep@1.0.0" has unmet peer dependency\n25 passed',
            '10 passed, 1 warning in 0.42s',
            '== 42 passed, 3 warnings in 2.1s ==',
            'pytest tests/test_a.py\n退出码 0\n3 warnings in 2.1s',
            '286 passed, 2 skipped, 1 warning in 0.42s',
        ):
            with self.subTest(benign_reply=reply):
                signals = evidence.extract_receipt_signals([{'seq': 3, 'role': 'qa', 'reply': reply}])
                self.assertFalse(signals['has_skip_or_warning_signal'], reply)
                self.assertFalse(signals['has_failure_signal'], reply)
                self.assertTrue(signals['has_passing_verification'], reply)
                self.assertEqual(signals['negative_excerpts'], [], reply)

        for reply in (
            'ResourceWarning: unclosed file',
            'npm WARN deprecated inflight@1.0.6',
            '1 warning in 0.42s',
            '10 passed, 1 warning in 0.42s，移动端场景未覆盖',
            '10 passed, 1 warning in 0.42s\n警告: 缺少环境变量',
            '10 passed\nnpm WARN deprecated foo\n未验证回调路径',
            '10 passed\nResourceWarning: unclosed socket，存在风险',
            '5 passed, 2 skipped, 1 warning in 0.42s',
        ):
            with self.subTest(blocking_reply=reply):
                signals = evidence.extract_receipt_signals([{'seq': 3, 'role': 'qa', 'reply': reply}])
                self.assertTrue(signals['has_skip_or_warning_signal'], reply)
                self.assertTrue(signals['negative_excerpts'], reply)

        for reply in (
            '2 failed, 10 passed, 1 warning in 0.42s',
            '1 failed, 10 passed\nResourceWarning: unclosed socket',
        ):
            with self.subTest(failing_reply=reply):
                signals = evidence.extract_receipt_signals([{'seq': 3, 'role': 'qa', 'reply': reply}])
                self.assertTrue(signals['has_failure_signal'], reply)
                self.assertTrue(signals['has_skip_or_warning_signal'], reply)

    def test_pre_write_narrow_verify_superseded_by_clean_post_write_verification(self):
        wave1 = {'seq': 1, 'role': 'coder', 'changed_files': ['app.py'], 'reply': '仅跑了单测'}
        wave2 = {'seq': 3, 'role': 'coder', 'changed_files': ['app.py'], 'reply': '已修复边界问题'}
        wave3 = {'seq': 5, 'role': 'ops', 'reply': '全量回归 200 passed，无失败'}
        superseded = evidence.extract_receipt_signals([wave1, wave2, wave3])
        self.assertFalse(superseded['has_skip_or_warning_signal'])
        self.assertTrue(superseded['has_passing_verification'])
        self.assertEqual(superseded['negative_excerpts'], [{
            'seq': 1, 'role': 'coder', 'kind': 'skip_or_warning', 'text': '仅跑了单测',
        }])
        without_post_verify = evidence.extract_receipt_signals([wave1, wave2])
        self.assertTrue(without_post_verify['has_skip_or_warning_signal'])
        self.assertFalse(without_post_verify['has_passing_verification'])
        explicit_skip = {'seq': 1, 'role': 'qa', 'reply': '2 skipped'}
        not_superseded = evidence.extract_receipt_signals([explicit_skip, wave2, wave3])
        self.assertTrue(not_superseded['has_skip_or_warning_signal'])

    def test_pre_fix_non_narrow_warnings_superseded_by_post_fix_full_pass(self):
        # Pre-fix test failure with warning on full command, then test fix, then clean full pass
        pre_warn = {
            'seq': 1, 'role': '1-2',
            'reply': '`pytest tests/test_suite.py`\n2 failed, 1 warning in 0.42s',
        }
        fix_write = {
            'seq': 2, 'role': '1-2', 'changed_files': ['tests/test_suite.py'],
            'reply': '修复测试用例',
        }
        post_pass = {
            'seq': 3, 'role': '1-2',
            'reply': '`pytest tests/test_suite.py`\n120 passed',
        }
        clean = evidence.extract_receipt_signals([pre_warn, fix_write, post_pass])
        self.assertFalse(clean['has_failure_signal'])
        self.assertFalse(clean['has_skip_or_warning_signal'])
        self.assertTrue(clean['has_passing_verification'])
        self.assertTrue(clean['negative_excerpts'])

        # Different role with matching command also recovers pre-fix non-narrow warning
        pre_warn_only = {
            'seq': 1, 'role': 'qa',
            'reply': '`pytest tests/test_suite.py`\n1 warning in 0.42s',
        }
        post_ops_pass = {'seq': 3, 'role': 'ops', 'reply': '`pytest tests/test_suite.py`\n120 passed'}
        self.assertFalse(
            evidence.extract_receipt_signals([pre_warn_only, fix_write, post_ops_pass])['has_skip_or_warning_signal'],
        )

        # Unrecovered narrower check or check that still warns MUST keep has_skip_or_warning_signal=True
        narrower_pass = {'seq': 3, 'role': '1-2', 'reply': '`pytest tests/test_suite.py::test_one`\n1 passed'}
        still_warns = {'seq': 3, 'role': '1-2', 'reply': '`pytest tests/test_suite.py`\n5 passed, 2 skipped'}
        self.assertTrue(
            evidence.extract_receipt_signals([pre_warn, fix_write, narrower_pass])['has_skip_or_warning_signal'],
        )
        self.assertTrue(
            evidence.extract_receipt_signals([pre_warn, fix_write, still_warns])['has_skip_or_warning_signal'],
        )

        # Post-write same-role clean retry also recovers an earlier post-write warning receipt
        post_write_warn = {'seq': 3, 'role': '1-2', 'reply': '`pytest tests/test_suite.py`\n2 failed, 1 warning in 0.42s'}
        post_write_retry = {'seq': 4, 'role': '1-2', 'reply': '`pytest tests/test_suite.py`\n120 passed'}
        recovered_recent = evidence.extract_receipt_signals([fix_write, post_write_warn, post_write_retry])
        self.assertFalse(recovered_recent['has_failure_signal'])
        self.assertFalse(recovered_recent['has_skip_or_warning_signal'])
        # Different role without intervening write does NOT silence post-write warning
        diff_role_retry = {'seq': 4, 'role': 'ops', 'reply': '`pytest tests/test_suite.py`\n120 passed'}
        self.assertTrue(
            evidence.extract_receipt_signals([fix_write, post_write_warn, diff_role_retry])['has_skip_or_warning_signal'],
        )


class HeavyOperationsTests(unittest.TestCase):
    def test_build_variants_and_deploy_handoffs_are_not_completion_claims(self):
        for text in (
            'Debug 与 Release 各 96 项单测通过',
            'Debug / `Release` 各 96 项单测通过',
            'iOS **Release 单元测试**全部通过',
            '部署完成自动唤醒后继续真机验收',
            '部署完成后将自动真机验收',
            '部署生效后完成浏览器实测',
            '部署生效后，自动完成真机验收和浏览器实测',
            '交接主干合回并完成线上部署',
            '现在交接给主干完成线上部署',
            '待主干部署完成后再做真机实测',
            '隔离验证已完成。\n<tower-deploy-after-merge continue="true">完成线上部署并发布，服务重启成功</tower-deploy-after-merge>',
            '隔离验证已完成。\n<tower-merge-to-main>合回并完成部署</tower-merge-to-main>',
        ):
            with self.subTest(text=text):
                self.assertEqual(evidence.detect_heavy_ops(text), [])
        self.assertEqual(evidence.detect_heavy_ops('部署生效后再实测。已发布新版。'), ['release'])
        self.assertEqual(evidence.detect_heavy_ops('部署成功后再复验，当前已发布测试版。'), ['release'])
        self.assertEqual(evidence.detect_heavy_ops('已部署生产，浏览器实测通过。'), ['deploy', 'browser_e2e'])

    def test_each_category_and_shared_results(self):
        text = (
            '已完成本机覆盖安装、覆盖升级和服务重启。云端部署成功，并发布新版。'
            '原子打包构建通过。真机端到端验证、浏览器实测均通过。'
        )
        self.assertEqual(evidence.detect_heavy_ops(text), [
            'install', 'upgrade', 'restart', 'deploy', 'release', 'build_package', 'device_e2e', 'browser_e2e',
        ])
        self.assertEqual(evidence.detect_heavy_ops(
            'Successfully deployed to staging; browser e2e tests passed; device e2e checks passed.'
        ), ['deploy', 'device_e2e', 'browser_e2e'])
        for text in ('真机/浏览器端到端验证均通过', '已完成浏览器与真机实测', 'Device and browser e2e tests passed.'):
            with self.subTest(text=text):
                self.assertEqual(evidence.detect_heavy_ops(text), ['device_e2e', 'browser_e2e'])

    def test_no_error_or_waived_operation_does_not_mask_completed_claim(self):
        for draft, operation in (
            ('已完成本机覆盖安装（没有报错）', 'install'),
            ('已部署上线且无失败', 'deploy'),
            ('已通过无头浏览器实测（0 报错、0 失败）', 'browser_e2e'),
            ('已完成本机覆盖安装（无需重启）', 'install'),
            ('We deployed to production and did not see any errors', 'deploy'),
        ):
            with self.subTest(draft=draft):
                self.assertEqual(evidence.detect_heavy_ops(draft), [operation])
                ledger = evidence.build_evidence_ledger(receipts=[], draft=draft)
                self.assertEqual(ledger['deterministic_checks']['unbacked_heavy_claims'], [operation])

    def test_successful_enqueue_cannot_back_an_installation_claim(self):
        receipts = [{
            'role': 'ops', 'reply': '打包验签通过。升级守卫发现其他会话，'
            'install-app.sh --wait-idle --detach 执行成功，已排队等待，尚未安装。',
        }]
        signals = evidence.extract_receipt_signals(receipts)
        self.assertTrue(signals['queued_local_install_signal'])
        self.assertNotIn('install', signals['heavy_ops_evidenced'])
        ledger = evidence.build_evidence_ledger(receipts=receipts, draft='已完成本机覆盖安装')
        self.assertEqual(ledger['deterministic_checks']['unbacked_heavy_claims'], ['install'])

    def test_plan_negation_source_edits_and_health_probe_do_not_prove_execution(self):
        for text in (
            '尚未安装；计划发布；等待合回后部署；不要重启',
            '已完成安装脚本、发布流程和部署配置修改',
            '事后复检云端部署 HTTP 200',
            '此前已部署上线，线上版本仍健康',
            '浏览器测试用例已完成',
            'will deploy tomorrow; tests were not run; deployed script documentation',
            '部署完成后会运行测试',
            '正在执行部署，结果稍后',
            '上线后能直接在客户端监控里看到热启单独的请求量与成功率',
            '发布后即可看到测试通过，完成率 100%，通过率 99%',
            '已收到你的确认（直接发布上线并开展同题对照评测）',
            '已经了解你要部署上线',
        ):
            with self.subTest(text=text):
                self.assertEqual(evidence.detect_heavy_ops(text), [])
        self.assertEqual(evidence.detect_heavy_ops('已覆盖安装且未完成重启，浏览器实测尚未通过。'), ['install'])
        self.assertEqual(evidence.detect_heavy_ops('部署成功，发布失败，未完成重启。'), ['deploy'])
        self.assertEqual(evidence.detect_heavy_ops('已确认完成本机覆盖安装，服务重启成功。'), ['install', 'restart'])


class EvidenceLedgerTests(unittest.TestCase):
    def test_coordinator_draft_cannot_create_or_launder_receipt_evidence(self):
        draft = '已完成安装、服务重启及云端部署。全部测试与独立审查通过。'
        ledger = evidence.build_evidence_ledger(receipts=[], draft=draft)
        self.assertEqual(ledger['receipt_facts'], [])
        self.assertFalse(ledger['deterministic_checks']['has_passing_verification'])
        self.assertFalse(ledger['deterministic_checks']['has_independent_review_pass'])
        self.assertEqual(ledger['deterministic_checks']['unbacked_heavy_claims'], ['install', 'restart', 'deploy'])

        ledger = evidence.build_evidence_ledger(
            receipts=[
                {'kind': 'coordinator_draft', 'role': 'ops', 'reply': draft},
                {'entry_kind': 'role_reply', 'role_id': 'lead', 'text': draft, 'meta': {'is_coordinator': True}},
                {'role': 'ops', 'seq': 5, 'reply': '安装失败：服务尚未启动。云端部署成功 HTTP 200'},
                {'role': 'reviewer', 'seq': 6, 'reply': '已完成安装，但是权限审查未通过。'},
            ],
            draft=draft,
        )
        checks = ledger['deterministic_checks']
        self.assertEqual([row['seq'] for row in ledger['receipt_facts']], [5, 6])
        self.assertFalse(checks['has_passing_verification'])
        self.assertFalse(checks['has_independent_review_pass'])
        self.assertTrue(checks['has_unresolved_failure'])
        self.assertEqual(checks['heavy_ops_evidenced'], ['deploy'])
        self.assertEqual(checks['unbacked_heavy_claims'], ['install', 'restart'])

    def test_change_summary_commands_ranges_and_authoritative_waiver(self):
        ledger = evidence.build_evidence_ledger(
            receipts=[{
                'seq': 8, 'role': 'qa', 'changed_files': ['src/export.py', 'tests/test_export.py'],
                'reply': (
                    '$ python3 -B -m unittest tests.test_export -v\nRan 1537 tests in 6.2s\nOK\n'
                    '`pytest tests/test_export.py -q`\n18 passed\n'
                    '`go test ./internal/export/...`\nok  example/internal/export  0.31s\n'
                    '`codesign --verify --deep --strict /Applications/Tower.app`\n退出码 0'
                ),
            }],
            workspace_status=[' M src/export.py', '?? tests/test_export.py', 'M docs/usage.md', '跨仓变更 core/AuthService.py'],
            user_confirmations=[{'qa_pairs': [{'question': '移动端实测本轮豁免？', 'answer': '同意仅豁免移动端'}]}],
            worktree_deploy_deferred=True,
            prior_verified_tree_snapshot={'tree_sha': 'abc'},
        )
        self.assertEqual(ledger['change_summary'], {
            'total_files': 4, 'code_files': 2, 'test_files': 1, 'doc_files': 1, 'high_risk_files': 1,
        })
        self.assertEqual(ledger['user_waivers'], ['移动端实测本轮豁免？ → 同意仅豁免移动端'])
        self.assertTrue(ledger['deterministic_checks']['worktree_deferred'])
        self.assertTrue(ledger['deterministic_checks']['prior_tree_verified'])
        fact = ledger['receipt_facts'][0]
        for text in ('Ran 1537 tests', 'pytest tests/test_export.py -q', 'go test ./internal/export/...',
                     'codesign --verify --deep --strict', '18 passed'):
            self.assertIn(text, '\n'.join(fact['commands_and_scope']))

    def test_budget_preserves_middle_adverse_evidence_heavy_receipt_and_latest(self):
        noise = 'uninformative log path \\ ' * 1000
        receipts = [
            {'seq': seq, 'role': 'qa', 'reply': noise + '\n' + noise, 'changed_files': [f'src/feature{seq}.py']}
            for seq in range(1, 21)
        ]
        # Bury the evidence between 50 KB of routine logging, including one long line.
        receipts[7]['reply'] = noise + '\n' + noise + ' pytest tests/mobile skipped=3\n' + noise
        receipts[7]['reply'] += '\n只跑了桌面测试，未覆盖移动端回跳\n' + noise
        receipts[11]['reply'] = '云端部署成功 HTTP 200\n' + noise
        receipts[-1]['reply'] = '`pytest tests/test_release.py`\n30 passed\n' + noise
        for budget in (1200, 3200):
            with self.subTest(budget=budget):
                ledger = evidence.build_evidence_ledger(receipts=receipts, max_chars=budget)
                self.assertLessEqual(len(json.dumps(ledger, ensure_ascii=False)), budget)
                facts = {fact['seq']: fact for fact in ledger['receipt_facts']}
                self.assertIn('skipped=3', ' '.join(facts[8]['negative_signals']))
                self.assertIn('只跑了桌面测试，未覆盖移动端回跳', facts[8]['negative_signals'])
                self.assertIn('deploy', facts[12]['heavy_ops'])
                self.assertIn(20, facts)
                self.assertTrue(ledger['deterministic_checks']['has_skip_or_warning_signal'])

    def test_full_compact_ledger_avoids_routine_receipt_duplication(self):
        receipts = [
            {'seq': 1, 'role': 'qa', 'reply': 'pytest tests/mobile.py\n3 skipped'},
            {'seq': 2, 'role': 'ops', 'reply': '云端部署成功 HTTP 200'},
            {'seq': 3, 'role': 'qa', 'reply': 'Ran 10 tests OK', 'changed_files': ['test.py']},
        ]
        args = dict(receipts=receipts, user_confirmations=[{'text': '同意豁免移动端实测'}])
        compact = evidence.build_evidence_ledger(**args, compact_for_full=True, max_chars=1400)
        standard = evidence.build_evidence_ledger(**args, max_chars=2400)
        self.assertEqual(compact['change_summary'], standard['change_summary'])
        self.assertEqual(compact['deterministic_checks'], standard['deterministic_checks'])
        self.assertEqual(compact['user_waivers'], standard['user_waivers'])
        self.assertLessEqual(len(json.dumps(compact, ensure_ascii=False)), 1400)
        self.assertEqual([row['seq'] for row in compact['receipt_facts']], [1, 2])
        self.assertEqual([row['seq'] for row in standard['receipt_facts']], [1, 2, 3])
        self.assertIn('3 skipped', compact['receipt_facts'][0]['negative_signals'])
        self.assertIn('deploy', compact['receipt_facts'][1]['heavy_ops'])
        self.assertNotIn('Ran 10 tests OK', json.dumps(compact, ensure_ascii=False))

    def test_over_budget_discloses_omitted_adverse_evidence(self):
        receipts = [{'seq': seq, 'role': 'qa', 'reply': f'跳过移动端场景 {seq}'} for seq in range(1, 50)]
        ledger = evidence.build_evidence_ledger(receipts=receipts, max_chars=1000)
        self.assertLessEqual(len(json.dumps(ledger, ensure_ascii=False)), 1000)
        self.assertTrue(ledger['deterministic_checks']['has_skip_or_warning_signal'])
        self.assertGreater(ledger['omitted_negative_signals'], 0)


class RulePackTests(unittest.TestCase):
    def test_plain_code_core_preserves_existing_rules_without_scene_details(self):
        active = evidence.select_active_rule_packs(
            user_goal='修复导出逻辑并跑单测', draft='导出修复完成，单测通过',
            receipts=[{'role': 'qa', 'reply': 'Ran 30 tests\nOK'}],
        )
        self.assertEqual(active, ['core'])
        guidance = evidence.build_guidance(active)
        for phrase in (
            '核心需求不漏做', '终态结果不造假', '证据标准严格对齐用户要求',
            '自动化单测、集成测试或隔离回放通过即视为充分证据',
            '终态导向（不追究已修好的过程波折）', '绝不判定为 hidden_failure',
            '动作分流（硬隔离阻塞返工与非阻塞提醒）', '关键单测/回归/盲审/源码引用核对未通过',
            '严禁定性为 needs_execution 或要求重跑已通过的长耗时流程',
            '先前部署或版本当前是否已上线/生效', '基于只读探针/接口/日志事实如实汇报',
            '不得苛求本轮新的部署执行回执', '分层验证核验规则', '严禁仅因未运行无关全仓测试套件而驳回',
        ):
            self.assertIn(phrase, guidance)
        for phrase in (
            '同代码快照跨轮零改码收口规则', '托管 Worktree', '非 debuggable 灰包',
            '本机客户端排队安装例外', '采信用户中途交互确认与豁免', '重型操作取证', '长轮次证据继承',
        ):
            self.assertNotIn(phrase, guidance)
        self.assertNotIn('\n\n', guidance)
        light = evidence.build_guidance(active, gate_tier='light')
        self.assertLessEqual(len(light), 1300)
        self.assertLess(len(light), len(guidance) * 0.4)
        self.assertNotIn('\n\n', light)

    def test_activated_rules_keep_special_case_safeguards_in_both_tiers(self):
        active = evidence.select_active_rule_packs(
            turn_user_prompt='修复后覆盖安装并部署上线',
            receipts=[{'role': 'ops', 'reply': '已按 --wait-idle --detach 排队'}, {'role': 'qa', 'reply': '非 debuggable 灰包'}],
            user_confirmations=[{'text': '同意豁免端侧抓包'}],
            omitted_role_receipts=2, worktree_deploy_deferred=True, prior_verified_tree_snapshot={'tree_sha': 'abc'},
        )
        self.assertEqual(active, [
            'core', 'user_confirmations', 'heavy_delivery', 'queued_local_install', 'long_turn_inheritance',
            'human_or_env_waiver', 'worktree_deferred', 'prior_verified_tree',
        ])
        for tier in ('light', 'full'):
            with self.subTest(tier=tier):
                rules = evidence.build_guidance(active, gate_tier=tier)
                self.assertNotIn('\n\n', rules)
                for phrase in (
                    '非 debuggable 灰包', '采信用户中途交互确认与豁免', '长轮次证据继承',
                    '对应专职执行角色完成该操作本身的原始执行回执', '命令及结果或可核验产物',
                    '可自动化执行的操作尚未落地，必须返回 REJECT', '即使条目标记 requires_human=true',
                    '本机客户端排队安装例外', 'codesign --verify --deep --strict', '--wait-idle --detach',
                    '严禁仅因本轮未在隔离区完成部署', '关键测试、构建和独立审查证据',
                    '使用当前隔离副本中的源码、配置或构建产物',
                    '经用户本轮明确授权可在隔离会话直接执行',
                    '按常规规则核验这类操作的真实执行回执',
                    '不得以等待主仓接力为由豁免，也不得因其在隔离会话直接执行而判违规',
                    '严禁仅因本轮未重复跑同一套测试/浏览器实测而驳回上一轮已验证通过的结论',
                ):
                    self.assertIn(phrase, rules)
                payload = rules + '\n\n{}'
                self.assertEqual(len(payload.split('\n\n')), 2)

    def test_heavy_intent_in_repair_requests_and_polite_compound_questions(self):
        for prompt in (
            '请帮我修复报错并发布新版', '修复构建失败并重新部署上线',
            '把未完成的覆盖安装和云端部署都做完', 'Fix the build failure and deploy to production',
            '随后打包并覆盖安装到本机', '帮我看看白屏原因，修好后重新打包安装到本机并重启',
            '请部署到线上并跑完浏览器端到端验证，可以吗？',
        ):
            with self.subTest(prompt=prompt):
                self.assertIn('heavy_delivery', evidence.select_active_rule_packs(turn_user_prompt=prompt))
                self.assertIn('heavy_delivery', evidence.select_active_rule_packs(items=[{'text': prompt}]))
        goal = '请部署上线，并豁免灰包人工扫码'
        worker = {'role': 'coder', 'reply': '已修复白屏'}
        for prompt, receipts in (('1. 选项 A 2. 认可', []), ('好的，开始吧', []), ('修好白屏', [worker])):
            with self.subTest(prompt=prompt):
                active = evidence.select_active_rule_packs(turn_user_prompt=prompt, user_goal=goal, receipts=receipts)
                self.assertEqual(active, ['core', 'user_confirmations', 'heavy_delivery', 'human_or_env_waiver'])
        for prompt in ('请查询新版部署状态', '帮我看看，线上服务部署了吗？', '请勿部署，只跑单测', 'Do not deploy'):
            with self.subTest(prompt=prompt):
                active = evidence.select_active_rule_packs(turn_user_prompt=prompt, user_goal=goal, receipts=[worker])
                self.assertEqual(active, ['core'])

    def test_selects_each_rule_from_its_own_trigger(self):
        cases = [
            ({'user_confirmations': ['已确认']}, ['user_confirmations']),
            ({'prior_gate_anchors': [{'verdict': 'PASS'}]}, ['long_turn_inheritance']),
            ({'worktree_deploy_deferred': True}, ['worktree_deferred']),
            ({'prior_verified_tree_snapshot': {'tree_sha': 'abc'}}, ['prior_verified_tree']),
            ({'items': [{'text': '人工扫码', 'requires_human': True}]}, ['human_or_env_waiver']),
            ({'items': [{'text': '浏览器端到端验证', 'requires_human': True}]}, ['heavy_delivery', 'human_or_env_waiver']),
            ({'turn_user_prompt': '请完成真机端到端验证'}, ['heavy_delivery']),
            ({'turn_user_prompt': '帮我将新版部署到线上'}, ['heavy_delivery']),
            ({'turn_user_prompt': '请勿部署，本轮只改代码'}, []),
            ({'turn_user_prompt': 'Please restart the service.'}, ['heavy_delivery']),
            ({'draft': '服务已重启'}, ['heavy_delivery']),
            ({'draft': '已按用户确认豁免抓包'}, ['user_confirmations']),
            ({'turn_user_prompt': '线上新版现在是否已经生效？', 'user_goal': '此前部署上线'}, []),
        ]
        for kwargs, expected in cases:
            with self.subTest(kwargs=kwargs):
                self.assertEqual(evidence.select_active_rule_packs(**kwargs), ['core', *expected])

    def test_external_prerequisites_activate_the_waiver_rules(self):
        blockers = (
            '缺少正式签名测试包', '证书指纹校验失败', '签名指纹不匹配',
            '平台要求本人二次确认，返回确认链接', '申请卡在人工权限审批，等待审批码',
            '实发推送需用户授权', '用户确认外部操作后才能继续',
            '外部服务端测试环境尚未开放', '缺少服务端测试入口',
        )
        for text in blockers:
            with self.subTest(text=text):
                receipt = {'role': 'qa', 'reply': text}
                self.assertTrue(evidence.extract_receipt_signals([receipt])['uncontrollable_env_signal'])
                self.assertIn('human_or_env_waiver', evidence.select_active_rule_packs(receipts=[receipt]))
                self.assertTrue(evidence.is_actionable_waiver_reason(text))
        for text in ('需人工确认报告措辞', '是否回改原文由用户决定', '本机客户端已排队安装，等人工确认'):
            with self.subTest(text=text):
                self.assertFalse(evidence.is_actionable_waiver_reason(text))
