"""Tests for layered verification tiers, coordinator fast-track, change-scope measurement,
and stratified final_gate (`skip` / `light` / `full`).
"""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

import confirmation_gate
import followup_outbox
import session_hosts
from tatai import paths
from tatai.core import board as core_board
from tatai.core import dispatch, final_gate, final_gate_evidence, team_orchestrator, teams
from tatai.web import handler as web_handler


def _wait_until(predicate, timeout=6.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.025)
    return bool(predicate())


def _git(cwd, *args):
    return subprocess.run(
        ['git', '-C', str(cwd), *args],
        capture_output=True,
        text=True,
        check=True,
    )


def _track_team_turn_threads(patches):
    threads = []

    def make_thread(**kwargs):
        thread = threading.Thread(**kwargs)
        threads.append(thread)
        return thread

    # These tests drive turns and checkpoint resumes directly. Keep unrelated
    # background dispatchers from starting while the runner is winding down.
    patches.extend([
        patch.object(team_orchestrator, 'threading', Mock(wraps=threading, Thread=make_thread)),
        patch.object(team_orchestrator, '_ensure_native_resume_watcher'),
        patch.object(dispatch, 'wake_worktree_waiters'),
    ])
    return threads


class WaiverQuestionReceiptTests(unittest.TestCase):
    event_id = 'event_4a-B9_k2'
    prompt = f'<larkai-workflow-request>{event_id}</larkai-workflow-request>\n执行联调验收'

    @staticmethod
    def _reply(text, *, coordinator=True, delegated_to=None):
        return {
            'entry_kind': 'role_reply', 'text': text,
            'meta': {'is_coordinator': coordinator, 'delegated_to': delegated_to},
        }

    def test_draft_and_coordinator_closings_recognize_workflow_submission(self):
        for name, receipt in (
            ('R1', '本轮多平台云真机端侧实测、服务端源码核查与联调验收材料已提交，需求推进文档正在更新中。'),
            ('short R1', '本轮联调验收**材料已提交**，`文档更新中`'),
            ('separate lines', '材料已提交。\n本轮结束后系统将更新需求推进文档。'),
            ('R2', f'本轮联调验收已完成执行、正式提交（`{self.event_id}`，退出码 `0`）'
                   '并经独立读回核验需求推进文档已更新至 **`revision_id=42`**，现可前往评审。'),
            ('R3', '**当前状态：联调验收仍处于阻塞未通过状态**，需求推进文档已更新至 **`revision_id=42`** 可供评审。\n'
                   '- 注：补测在 `revision_id=42` 正式提交后完成（本轮提交窗口已关闭且禁止直改文档），'
                   '文档暂仍显示未完整执行。'),
        ):
            with self.subTest(name=name):
                submitted = team_orchestrator._workflow_result_already_submitted
                self.assertTrue(submitted(self.prompt, receipt, []))
                self.assertTrue(submitted(self.prompt, '', [self._reply(receipt)]))

    def test_independent_receipt_requires_same_line_confirmation_for_this_event(self):
        for receipt, expected in (
            (f'核验本轮 `{self.event_id}` 提交回执，原文为 `Command exited with code 0`。', True),
            (f'独立核验：`{self.event_id}` 提交成功。', True),
            (f'`workflow_result.py {self.event_id}` 已接收。', True),
            (f'`{self.event_id}` 的工作流请求已接收。', False),
            (f'核验本轮 `{self.event_id}` 回执。\n另一次提交退出码 0。', False),
            (f'`prefix-{self.event_id}` 提交成功；`{self.event_id}_suffix` 提交成功。', False),
            ('本轮联调验收材料已提交，文档更新中。', False),
        ):
            with self.subTest(receipt=receipt):
                entry = self._reply(receipt, coordinator=False)
                self.assertEqual(team_orchestrator._workflow_result_already_submitted(self.prompt, '', [entry]), expected)

    def test_delegated_pending_failed_or_unrelated_receipts_do_not_lock_submission(self):
        command = f'`workflow_result.py {self.event_id}`'
        submitted = team_orchestrator._workflow_result_already_submitted
        for context in (
            '未提交', '尚未提交', '暂未提交', '提交失败', '文档未更新', '待执行', '提交待核验',
            '待确认是否提交成功', '缺少提交成功回执', '退出码 `1`',
        ):
            with self.subTest(context=context):
                receipt = f'{command}，材料已提交，文档更新中；{context}。'
                self.assertFalse(submitted(self.prompt, receipt, []))
                self.assertFalse(submitted(self.prompt, '', [self._reply(receipt)]))
                self.assertFalse(submitted(self.prompt, '', [self._reply(receipt, delegated_to=['ops'])]))

        for coordinator in (True, False):
            with self.subTest(delegating_coordinator=coordinator):
                delegated = self._reply(f'{command} 提交成功。', coordinator=coordinator, delegated_to=['ops'])
                self.assertFalse(submitted(self.prompt, '', [delegated]))
        self.assertFalse(submitted(self.prompt, '需求推进文档已更新至 `revision_id=42` 可供评审。', []))
        self.assertFalse(submitted(
            self.prompt, f'本轮 {self.event_id}；`workflow_result.py other_evt` 提交成功，材料已提交，文档更新中。', [],
        ))

    def test_request_and_result_accept_transport_event_id_lengths(self):
        for size in (7, 8, 200, 201):
            event_id = 'a' * size
            with self.subTest(size=size):
                prompt = f'<larkai-workflow-request>{event_id}</larkai-workflow-request>\n执行联调验收'
                receipt = f'`workflow_result.py {event_id}` 退出码 0。'
                self.assertEqual(
                    team_orchestrator._workflow_result_already_submitted(prompt, receipt, []), 8 <= size <= 200,
                )

    def test_cli_uses_actual_reply_host_and_rejects_missing_harness(self):
        audit = {
            'gate_verdict': 'PASS', 'advisory_only': True,
            'advisory_notes': [{
                'action_required': 'needs_user_waiver', 'reason': '签名指纹不匹配，需用户提供正式签名包',
            }],
        }
        for configured_host, reply_host, harness, expected in (
            ('codex', 'claude', 'cli', True),
            ('claude', 'codex', 'cli', False),
            ('claude', None, 'cli', True),
            *((host, host, harness, False)
              for host in ('claude', 'codex', 'antigravity', 'trae') for harness in ('', None)),
        ):
            with self.subTest(configured_host=configured_host, reply_host=reply_host, harness=harness):
                result = {
                    'actual_harness': harness, 'clean_reply': '',
                    'reply_meta': {'is_coordinator': True, 'host': reply_host},
                }
                self.assertEqual(team_orchestrator._should_bounce_for_user_waiver_question(
                    audit, result, [], role={'host': configured_host}, has_budget=True, workflow_prompt='',
                ), expected)


class LayeredVerifyUnitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.data = self.root / 'data'
        self.data.mkdir(parents=True)
        self.patches = [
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
        teams._invalidate_cache()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def test_normalize_and_parse_delegations_backward_compatible(self):
        self.assertEqual(teams.VALID_VERIFY_MODES, ('none', 'targeted', 'full'))
        for raw, expected in (
            ('none', 'none'),
            ('skip', 'none'),
            ('targeted', 'targeted'),
            ('LIGHT', 'targeted'),
            (' fast ', 'targeted'),
            ('full', 'full'),
            ('HEAVY', 'full'),
            ('bogus', None),
            ('', None),
            (None, None),
            (123, None),
        ):
            self.assertEqual(teams.normalize_verify_mode(raw), expected)

        cfg = teams.daily_dev_preset()
        by_id = {r['id']: r for r in cfg['roles']}
        text = (
            '<tower-delegate to="coder" fresh="true" effort="medium" verify="fast">修复空指针</tower-delegate>'
            '<tower-delegate to="ops" verify="full">跑全链路</tower-delegate>'
            '<tower-delegate to="researcher" verify="skip">读文档</tower-delegate>'
        )

        # Default 4-tuple
        self.assertEqual(
            teams.parse_delegations(text, cfg['roles']),
            [
                (by_id['coder'], '修复空指针', False, 'medium'),
                (by_id['ops'], '跑全链路', False, None),
                (by_id['researcher'], '读文档', False, None),
            ],
        )
        # include_fresh=True -> 5-tuple
        self.assertEqual(
            teams.parse_delegations(text, cfg['roles'], include_fresh=True),
            [
                (by_id['coder'], '修复空指针', False, 'medium', True),
                (by_id['ops'], '跑全链路', False, None, False),
                (by_id['researcher'], '读文档', False, None, False),
            ],
        )
        # include_verify=True only -> 5-tuple
        self.assertEqual(
            teams.parse_delegations(text, cfg['roles'], include_verify=True),
            [
                (by_id['coder'], '修复空指针', False, 'medium', 'targeted'),
                (by_id['ops'], '跑全链路', False, None, 'full'),
                (by_id['researcher'], '读文档', False, None, 'none'),
            ],
        )
        # include_fresh=True, include_verify=True -> 6-tuple (plus v2 / full helpers)
        expected_6 = [
            (by_id['coder'], '修复空指针', False, 'medium', True, 'targeted'),
            (by_id['ops'], '跑全链路', False, None, False, 'full'),
            (by_id['researcher'], '读文档', False, None, False, 'none'),
        ]
        self.assertEqual(teams.parse_delegations(text, cfg['roles'], include_fresh=True, include_verify=True), expected_6)
        self.assertEqual(teams.parse_delegations_v2(text, cfg['roles']), expected_6)
        self.assertEqual(teams.parse_delegations_full(text, cfg['roles']), expected_6)

    def test_build_worker_prompt_injects_contracts_and_coordinator_fast_track(self):
        cfg = teams.daily_dev_preset()
        by_id = {r['id']: r for r in cfg['roles']}
        sid = '2b000001-0000-4000-8000-000000000001'
        teams.enable_team_session(sid, cfg, data_dir=self.data)

        # Factory @coder prompt reinforces verification tier discipline
        self.assertIn('优先按本单指定的验证档位执行', by_id['coder']['prompt'])

        # Worker verification tier contracts (L0 / L1 / L2)
        p_none, _ = teams.build_worker_prompt_with_delta(
            sid, cfg, by_id['coder'], '改注释', verify_mode='skip', data_dir=self.data,
        )
        self.assertIn('本单验证档位【免测 L0】', p_none)

        p_targeted, _ = teams.build_worker_prompt_with_delta(
            sid, cfg, by_id['coder'], '修 bug', verify_mode='targeted', data_dir=self.data,
        )
        self.assertIn('本单验证档位【精准局部快测 L1】', p_targeted)
        self.assertIn('严禁在当前中间开发、返修循环或简单小修中执行全量测试套件', p_targeted)

        p_full, _ = teams.build_worker_prompt_with_delta(
            sid, cfg, by_id['coder'], '收口', verify_mode='heavy', data_dir=self.data,
        )
        self.assertIn('本单验证档位【全量回归 L2】', p_full)

        # Coordinator must NOT receive worker L0/L1/L2 contract, even if verify_mode passed,
        # and MUST receive verify attribute docs + Fast-Track guidance.
        p_lead, _ = teams.build_worker_prompt_with_delta(
            sid, cfg, by_id['lead'], '修个小问题',
            allow_delegation=True, is_coordinator=True, verify_mode='targeted', data_dir=self.data,
        )
        self.assertNotIn('本单验证档位【', p_lead)
        proto = p_lead.split('委派协议')[1]
        self.assertIn('verify="targeted"', proto)
        self.assertIn('verify="full"', proto)
        self.assertIn('verify="none"', proto)
        self.assertIn('Fast-Track', proto)

        # Custom team template (no researcher/reviewer, custom write role @dev) still gets full protocol
        custom_cfg = teams.validate_team_config({
            'id': 'custom-mini',
            'name': '精简小队',
            'mode': 'dynamic',
            'coordinator_role': 'captain',
            'roles': [
                {
                    'id': 'captain', 'mention': 'captain', 'name': '队长',
                    'host': 'codex', 'permission_mode': 'write', 'can_delegate': True,
                    'prompt': '统筹',
                },
                {
                    'id': 'dev', 'mention': 'dev', 'name': '开发',
                    'host': 'codex', 'permission_mode': 'write', 'can_delegate': False,
                    'prompt': '写代码',
                },
            ],
        })
        sid2 = '2b000002-0000-4000-8000-000000000002'
        teams.enable_team_session(sid2, custom_cfg, data_dir=self.data)
        p_custom, _ = teams.build_worker_prompt_with_delta(
            sid2, custom_cfg, custom_cfg['roles'][0], '修个小 bug',
            allow_delegation=True, is_coordinator=True, data_dir=self.data,
        )
        custom_proto = p_custom.split('委派协议')[1]
        self.assertIn('to="dev" verify="targeted"', custom_proto)
        self.assertIn('@dev', custom_proto)
        self.assertNotIn('@reviewer', custom_proto)
        self.assertNotIn('@researcher', custom_proto)

    def test_resolve_step_verify_mode_defaults_and_overrides(self):
        cfg = teams.daily_dev_preset()
        by_id = {r['id']: r for r in cfg['roles']}
        resolve = team_orchestrator._resolve_step_verify_mode

        # Explicit overrides apply across roles
        self.assertEqual(resolve(by_id['coder'], 'full', brief='修小 bug'), ('full', 'explicit'))
        self.assertEqual(resolve(by_id['ops'], 'fast', brief='快测'), ('targeted', 'explicit'))
        self.assertEqual(resolve(by_id['reviewer'], 'skip', brief='只读'), ('none', 'explicit'))

        # Read-only and standard roles default to (None, None)
        self.assertEqual(resolve(by_id['reviewer'], None, brief='代码审查'), (None, None))
        self.assertEqual(resolve(by_id['researcher'], None, brief='读仓库'), (None, None))
        self.assertEqual(resolve(by_id['ops'], None, brief='跑全链路'), (None, None))

        # Write role (@coder): normal & localized fixes -> targeted
        self.assertEqual(
            resolve(by_id['coder'], None, brief='修复 parser.py 空指针', user_goal='修 parser.py 空指针'),
            ('targeted', 'auto_targeted'),
        )
        # Incremental command `make test-py` / `make test-changed` must NOT trigger auto_full
        self.assertEqual(
            resolve(by_id['coder'], None, brief='改完运行 make test-py', user_goal='改完运行 make test-changed'),
            ('targeted', 'auto_targeted'),
        )
        # Bare `make test` or explicit full regression demand on initial call -> auto_full
        self.assertEqual(
            resolve(by_id['coder'], None, brief='修复并运行 make test', user_goal='修复问题'),
            ('full', 'auto_full'),
        )
        self.assertEqual(
            resolve(by_id['coder'], None, brief='先改第一处', user_goal='重构并跑全量回归'),
            ('full', 'auto_full'),
        )
        # Revision loop / subsequent call suppresses user_goal full demand unless brief asks directly
        self.assertEqual(
            resolve(by_id['coder'], None, brief='修复审查第2条', user_goal='重构并跑全量回归', is_revision=True),
            ('targeted', 'auto_revision'),
        )
        self.assertEqual(
            resolve(by_id['coder'], None, brief='再改一下边界', user_goal='重构并跑全量回归', prior_calls=1),
            ('targeted', 'auto_revision'),
        )
        self.assertEqual(
            resolve(by_id['coder'], None, brief='最终修改后跑完整回归', user_goal='重构并跑全量回归', prior_calls=1, is_revision=True),
            ('full', 'auto_full'),
        )

    def test_checkpoint_serialization_and_legacy_deserialization(self):
        cfg = teams.daily_dev_preset()
        by_id = {r['id']: r for r in cfg['roles']}

        ser_6 = team_orchestrator._serialize_delegation_item(
            (by_id['coder'], '修 bug', False, 'medium', True, 'targeted'),
            handoff_logged=True,
        )
        self.assertEqual(ser_6, {
            'role_id': 'coder',
            'brief': '修 bug',
            'allow_cli_fallback': False,
            'effort_override': 'medium',
            'force_fresh': True,
            'verify_mode': 'targeted',
            'handoff_logged': True,
        })

        # None verify_mode omits key; legacy 5-tuple works seamlessly
        ser_5 = team_orchestrator._serialize_delegation_item(
            (by_id['ops'], '复核', True, None, False),
        )
        self.assertEqual(ser_5, {
            'role_id': 'ops',
            'brief': '复核',
            'allow_cli_fallback': True,
            'effort_override': None,
        })
        self.assertNotIn('verify_mode', ser_5)

        # Normalize 4-tuple, 5-tuple, 6-tuple
        self.assertEqual(
            team_orchestrator._normalize_delegation_tuple((by_id['coder'], 'x', False, None)),
            (by_id['coder'], 'x', False, None, False, None),
        )
        self.assertEqual(
            team_orchestrator._normalize_delegation_tuple((by_id['coder'], 'x', False, 'low', True)),
            (by_id['coder'], 'x', False, 'low', True, None),
        )

    def test_final_gate_classify_and_resolve_target_and_prompt(self):
        cfg = teams.daily_dev_preset()

        # Legacy caller without diff metrics MUST remain 'full'
        self.assertEqual(final_gate.classify_gate_mode(cfg, {'executed_roles': ['coder']}), 'full')
        self.assertEqual(final_gate.classify_gate_mode(cfg, {'changed_files': ['a.py']}), 'full')
        self.assertEqual(
            final_gate.classify_gate_mode(cfg, {'executed_roles': ['coder'], 'changed_file_count': 1, 'changed_lines': None}),
            'full',
        )

        # Trivial fix (<=2 files, <=40 lines, <=1 role, passing verification, 0 unmet, no failure) -> 'skip'
        trivial_ctx = {
            'executed_roles': ['coder'],
            'changed_files': ['formatters.py', 'test_formatters.py'],
            'changed_file_count': 2,
            'changed_lines': 28,
            'acceptance_items': [],
            'has_passing_verification': True,
            'has_failure_signal': False,
            'explicit_full_verification': False,
            'previous_rejection': False,
        }
        self.assertEqual(final_gate.classify_gate_mode(cfg, trivial_ctx), 'skip')
        self.assertFalse(final_gate.should_run_final_gate(cfg, trivial_ctx))
        high_risk_ctx = dict(trivial_ctx, changed_files=['auth.py', 'test_auth.py'])
        self.assertEqual(final_gate.classify_gate_mode(cfg, high_risk_ctx), 'full')
        self.assertTrue(final_gate.should_run_final_gate(cfg, high_risk_ctx))

        # Sensitive paths outside the high-risk production set still require a gate.
        sensitive_ctx = dict(trivial_ctx, changed_files=['src/privileges.py', 'test_formatter.py'])
        self.assertEqual(final_gate.classify_gate_mode(cfg, sensitive_ctx), 'light')
        self.assertTrue(final_gate.should_run_final_gate(cfg, sensitive_ctx))

        # Pure doc edit -> 'skip'
        doc_ctx = {
            'executed_roles': ['coder'],
            'changed_files': ['README.md'],
            'changed_file_count': 1,
            'changed_lines': 12,
            'acceptance_items': [],
            'has_passing_verification': False,
        }
        self.assertEqual(final_gate.classify_gate_mode(cfg, doc_ctx), 'skip')

        # Code edit WITHOUT passing verification -> NOT skipped ('light')
        unverified_ctx = dict(trivial_ctx, has_passing_verification=False)
        self.assertEqual(final_gate.classify_gate_mode(cfg, unverified_ctx), 'light')
        self.assertTrue(final_gate.should_run_final_gate(cfg, unverified_ctx))

        # Failure signal / previous rejection / explicit full verification -> NEVER skipped or downgraded
        self.assertEqual(final_gate.classify_gate_mode(cfg, dict(trivial_ctx, has_failure_signal=True)), 'full')
        self.assertEqual(final_gate.classify_gate_mode(cfg, dict(trivial_ctx, previous_rejection=True)), 'full')
        self.assertEqual(final_gate.classify_gate_mode(cfg, dict(trivial_ctx, explicit_full_verification=True)), 'full')

        # Trivial diff WITH unmet required acceptance item -> 'light' (<=2 unmet) or 'full' (>2 unmet)
        one_unmet = [{'item_key': 'k1', 'required': True, 'status': 'pending'}]
        three_unmet = [{'item_key': f'k{i}', 'required': True, 'status': 'pending'} for i in range(3)]
        self.assertEqual(final_gate.classify_gate_mode(cfg, dict(trivial_ctx, acceptance_items=one_unmet)), 'light')
        self.assertEqual(final_gate.classify_gate_mode(cfg, dict(trivial_ctx, acceptance_items=three_unmet)), 'full')

        # Medium localized fix (3-5 files, <=150 lines) -> 'light'
        medium_ctx = dict(trivial_ctx, changed_files=['a.py', 'b.py', 'c.py'], changed_file_count=3, changed_lines=120)
        self.assertEqual(final_gate.classify_gate_mode(cfg, medium_ctx), 'light')

        # Large fix (>5 files or >150 lines) -> 'full' unless independent review + passing verification allow 'light'
        self.assertEqual(final_gate.classify_gate_mode(cfg, dict(medium_ctx, changed_file_count=6)), 'full')
        self.assertEqual(final_gate.classify_gate_mode(cfg, dict(medium_ctx, changed_lines=151)), 'full')

        large_reviewed_ctx = {
            'executed_roles': ['coder', 'reviewer'],
            'changed_files': [f'm{i}.py' for i in range(12)],
            'changed_file_count': 12,
            'changed_lines': 600,
            'acceptance_items': [],
            'has_independent_review': True,
            'has_passing_verification': True,
            'has_failure_signal': False,
            'explicit_full_verification': False,
            'previous_rejection': False,
        }
        large_mode = final_gate.classify_gate_mode(cfg, large_reviewed_ctx)
        self.assertEqual(large_mode, 'light')
        self.assertEqual(final_gate.classify_gate_mode(cfg, dict(large_reviewed_ctx, acceptance_items=one_unmet)), 'light')

        # Non-Git workspace (None/None diff metrics) WITH independent review + passing verification -> 'light'
        non_git_reviewed_ctx = dict(large_reviewed_ctx, changed_file_count=None, changed_lines=None)
        self.assertEqual(final_gate.classify_gate_mode(cfg, non_git_reviewed_ctx), 'light')

        # Missing independent review / missing passing verification / blockers -> stays 'full'
        self.assertEqual(final_gate.classify_gate_mode(cfg, dict(large_reviewed_ctx, has_independent_review=False)), 'full')
        self.assertEqual(final_gate.classify_gate_mode(cfg, dict(non_git_reviewed_ctx, has_independent_review=False)), 'full')
        self.assertEqual(final_gate.classify_gate_mode(cfg, dict(large_reviewed_ctx, has_passing_verification=False)), 'full')
        self.assertEqual(final_gate.classify_gate_mode(cfg, dict(non_git_reviewed_ctx, has_passing_verification=False)), 'full')
        self.assertEqual(final_gate.classify_gate_mode(cfg, dict(large_reviewed_ctx, has_failure_signal=True)), 'full')
        self.assertEqual(final_gate.classify_gate_mode(cfg, dict(large_reviewed_ctx, previous_rejection=True)), 'full')
        self.assertEqual(final_gate.classify_gate_mode(cfg, dict(large_reviewed_ctx, explicit_full_verification=True)), 'full')
        # Heavy delivery requires full review even with independent review and passing verification.
        self.assertEqual(final_gate.classify_gate_mode(cfg, dict(large_reviewed_ctx, heavy_delivery=True)), 'full')
        self.assertEqual(
            final_gate.classify_gate_mode(cfg, dict(large_reviewed_ctx, heavy_delivery=True, has_independent_review=False)),
            'full',
        )
        self.assertEqual(
            final_gate.classify_gate_mode(
                cfg,
                dict(large_reviewed_ctx, heavy_delivery=True, changed_files=['tatai/core/auth.py'], acceptance_items=one_unmet),
            ),
            'full',
        )
        self.assertEqual(final_gate.classify_gate_mode(cfg, dict(large_reviewed_ctx, acceptance_items=three_unmet)), 'full')
        self.assertEqual(final_gate.classify_gate_mode(cfg, dict(non_git_reviewed_ctx, has_failure_signal=True)), 'full')
        self.assertEqual(final_gate.classify_gate_mode(cfg, dict(non_git_reviewed_ctx, heavy_delivery=True)), 'full')
        self.assertEqual(
            final_gate.classify_gate_mode(cfg, dict(non_git_reviewed_ctx, heavy_delivery=True, has_passing_verification=False)),
            'full',
        )
        self.assertEqual(final_gate.classify_gate_mode(cfg, dict(non_git_reviewed_ctx, acceptance_items=three_unmet)), 'full')

        # Pure query with stale unmet items and claims_completion (no heavy delivery, zero execution) -> 'skip'
        self.assertEqual(
            final_gate.classify_gate_mode(
                cfg,
                {
                    'pure_query': True,
                    'claims_completion': True,
                    'heavy_delivery': False,
                    'acceptance_items': one_unmet,
                },
            ),
            'skip',
        )
        # Pure query with false heavy_delivery claim -> 'full'
        self.assertEqual(
            final_gate.classify_gate_mode(
                cfg,
                {
                    'pure_query': True,
                    'claims_completion': True,
                    'heavy_delivery': True,
                    'acceptance_items': one_unmet,
                },
            ),
            'full',
        )

        # Light gates use low effort on Codex and Claude, and medium on Antigravity.
        target_light = final_gate.resolve_gate_target(cfg, '/unused', gate_mode='light')
        self.assertEqual(target_light['effort'], 'low')
        self.assertEqual(target_light['gate_tier'], 'light')
        self.assertEqual(target_light['model'], 'gpt-6.2-sol')

        agy_cfg = json.loads(json.dumps(cfg))
        agy_cfg['final_gate'].update(host='antigravity', model='', effort='xhigh')
        target_agy_light = final_gate.resolve_gate_target(agy_cfg, '/unused', gate_mode='light')
        self.assertEqual(target_agy_light['effort'], 'medium')
        self.assertEqual(target_agy_light['model'], 'gemini-4-neon-medium')
        self.assertEqual(target_agy_light['gate_tier'], 'light')

        agy_cfg['final_gate']['model'] = 'gemini-4-neon-xhigh'
        self.assertEqual(final_gate.resolve_gate_target(agy_cfg, '/unused', gate_mode='light')['model'],
                         'gemini-4-neon-medium')
        self.assertEqual(final_gate.resolve_gate_target(agy_cfg, '/unused', gate_mode='full')['model'],
                         'gemini-4-neon-xhigh')

        claude_cfg = json.loads(json.dumps(cfg))
        claude_cfg['final_gate'].update(host='claude', effort='high')
        self.assertEqual(final_gate.resolve_gate_target(claude_cfg, '/unused', gate_mode='light')['effort'], 'low')
        self.assertEqual(final_gate.resolve_gate_target(claude_cfg, '/unused', gate_mode='full')['effort'], 'high')

        target_default_full = final_gate.resolve_gate_target(cfg, '/unused', gate_mode='full')
        self.assertEqual(target_default_full['effort'], 'medium')
        self.assertEqual(target_default_full['gate_tier'], 'full')

        xhigh_cfg = json.loads(json.dumps(cfg))
        xhigh_cfg['final_gate']['effort'] = 'xhigh'
        self.assertEqual(final_gate.resolve_gate_target(xhigh_cfg, '/unused', gate_mode='light')['effort'], 'low')
        self.assertEqual(final_gate.resolve_gate_target(xhigh_cfg, '/unused', gate_mode=large_mode)['effort'], 'low')
        target_full = final_gate.resolve_gate_target(xhigh_cfg, '/unused', gate_mode='full')
        self.assertEqual(target_full['effort'], 'xhigh')
        self.assertEqual(target_full['gate_tier'], 'full')

        # _build_prompt includes layered verification acceptance wording
        prompt = final_gate._build_prompt('修复小 bug', [], [], [], '草稿')
        self.assertIn('分层验证核验规则', prompt)
        self.assertIn('严禁仅因未运行无关全仓测试套件而驳回', prompt)

    def test_measure_turn_change_scope_and_signal_helpers(self):
        # Non-git directory returns (None, None)
        non_git = self.root / 'plain'
        non_git.mkdir()
        self.assertEqual(team_orchestrator._measure_turn_change_scope(str(non_git), {}, {}, ['a.py']), (None, None))

        # Real git repo with initial commit + pre-existing dirty file
        repo = self.root / 'repo'
        repo.mkdir()
        _git(repo, 'init', '-q')
        _git(repo, 'config', 'user.email', 'test@example.com')
        _git(repo, 'config', 'user.name', 'Test')
        (repo / 'app.py').write_text('def add(a, b):\n    return a - b\n', encoding='utf-8')
        (repo / 'pre_dirty.py').write_text('x = 1\n', encoding='utf-8')
        _git(repo, 'add', '.')
        _git(repo, 'commit', '-q', '-m', 'init')

        # Pre-existing dirty file untouched during the turn
        (repo / 'pre_dirty.py').write_text('x = 2\n' * 100, encoding='utf-8')
        init_ws = team_orchestrator._snapshot_workspace_files(str(repo))

        # Turn edits 0 files -> (0, 0) despite pre-existing dirty file!
        cur_ws_same = team_orchestrator._snapshot_workspace_files(str(repo))
        self.assertEqual(team_orchestrator._measure_turn_change_scope(str(repo), init_ws, cur_ws_same, []), (0, 0))

        # Turn fixes app.py (2 lines diff) and adds untracked test_app.py (5 lines)
        (repo / 'app.py').write_text('def add(a, b):\n    return a + b\n', encoding='utf-8')
        (repo / 'test_app.py').write_text('import app\n\ndef test_add():\n    assert app.add(1, 2) == 3\n', encoding='utf-8')
        cur_ws = team_orchestrator._snapshot_workspace_files(str(repo))
        files, lines = team_orchestrator._measure_turn_change_scope(str(repo), init_ws, cur_ws, ['app.py', 'test_app.py'])
        self.assertEqual(files, 2)
        self.assertEqual(lines, 6)  # 1 del + 1 add in app.py + 4 lines in test_app.py

        # Huge untracked file is capped at 200 lines
        (repo / 'big.txt').write_text('line\n' * 400, encoding='utf-8')
        cur_ws_big = team_orchestrator._snapshot_workspace_files(str(repo))
        files_big, lines_big = team_orchestrator._measure_turn_change_scope(str(repo), init_ws, cur_ws_big, ['big.txt'])
        self.assertEqual(files_big, 3)
        self.assertEqual(lines_big, 206)

        # Binary untracked file triggers changed_lines=None fallback
        (repo / 'img.bin').write_bytes(b'\x89PNG\r\n\x1a\n\x00\x00\x01')
        cur_ws_bin = team_orchestrator._snapshot_workspace_files(str(repo))
        files_bin, lines_bin = team_orchestrator._measure_turn_change_scope(str(repo), init_ws, cur_ws_bin, ['img.bin'])
        self.assertEqual(files_bin, 4)
        self.assertIsNone(lines_bin)

    def test_measure_turn_change_scope_untracked_dir_fallback_full(self):
        # Untracked directory (e.g. `?? new_dir/` from porcelain status) must NOT count as 0 lines
        dir_repo = self.root / 'dir_repo'
        dir_repo.mkdir()
        _git(dir_repo, 'init', '-q')
        _git(dir_repo, 'config', 'user.email', 'test@example.com')
        _git(dir_repo, 'config', 'user.name', 'Test')
        (dir_repo / 'base.py').write_text('x = 1\n', encoding='utf-8')
        _git(dir_repo, 'add', '.')
        _git(dir_repo, 'commit', '-q', '-m', 'init')
        dir_init_ws = team_orchestrator._snapshot_workspace_files(str(dir_repo))
        (dir_repo / 'new_dir').mkdir()
        (dir_repo / 'new_dir' / 'sub.py').write_text('y = 2\n', encoding='utf-8')
        dir_cur_ws = {'new_dir/': ('??', 0, 0)}
        files_dir, lines_dir = team_orchestrator._measure_turn_change_scope(
            str(dir_repo), dir_init_ws, dir_cur_ws, ['new_dir/'],
        )
        self.assertEqual(files_dir, 1)
        self.assertIsNone(lines_dir)
        self.assertEqual(
            final_gate.classify_gate_mode(
                teams.daily_dev_preset(),
                {
                    'executed_roles': ['coder'],
                    'changed_files': ['new_dir/'],
                    'changed_file_count': files_dir,
                    'changed_lines': lines_dir,
                    'has_passing_verification': True,
                },
            ),
            'full',
        )

    def test_measure_turn_change_scope_committed_edits_fallback_full(self):
        # Committed tracked edits during turn: `git diff --numstat HEAD` emits empty output -> fallback (file_count, None) -> 'full'
        commit_repo = self.root / 'commit_repo'
        commit_repo.mkdir()
        _git(commit_repo, 'init', '-q')
        _git(commit_repo, 'config', 'user.email', 'test@example.com')
        _git(commit_repo, 'config', 'user.name', 'Test')
        (commit_repo / 'big_change.py').write_text('a = 1\n', encoding='utf-8')
        _git(commit_repo, 'add', '.')
        _git(commit_repo, 'commit', '-q', '-m', 'init')
        commit_init_ws = team_orchestrator._snapshot_workspace_files(str(commit_repo))
        (commit_repo / 'big_change.py').write_text('\n'.join(f'line_{i} = {i}' for i in range(250)) + '\n', encoding='utf-8')
        _git(commit_repo, 'add', 'big_change.py')
        _git(commit_repo, 'commit', '-q', '-m', 'coder committed mid-turn')
        commit_cur_ws = team_orchestrator._snapshot_workspace_files(str(commit_repo))
        files_committed, lines_committed = team_orchestrator._measure_turn_change_scope(
            str(commit_repo), commit_init_ws, commit_cur_ws, ['big_change.py'],
        )
        self.assertEqual(files_committed, 1)
        self.assertIsNone(lines_committed)
        self.assertEqual(
            final_gate.classify_gate_mode(
                teams.daily_dev_preset(),
                {
                    'executed_roles': ['coder'],
                    'changed_files': ['big_change.py'],
                    'changed_file_count': files_committed,
                    'changed_lines': lines_committed,
                    'has_passing_verification': True,
                },
            ),
            'full',
        )

    def test_signal_helpers_negations_and_failures(self):
        self.assertFalse(team_orchestrator._receipts_have_failure_signal([
            {'text': '已修复登录报错；运行 make test-py T="tests.test_auth"：Ran 4 tests in 0.05s OK (0 failed)', 'meta': {}},
        ]))
        self.assertTrue(team_orchestrator._receipts_have_passing_verification([
            {'text': '已修复登录报错；运行 make test-py T="tests.test_auth"：Ran 4 tests in 0.05s OK (0 failed)'},
        ]))
        self.assertTrue(team_orchestrator._receipts_have_failure_signal([
            {'text': '已修复超时，但单测运行超时 (timeout)', 'meta': {}},
        ]))
        self.assertTrue(team_orchestrator._receipts_have_failure_signal([
            {'text': '1 failed, 2 passed', 'meta': {}},
        ]))
        self.assertTrue(team_orchestrator._receipts_have_failure_signal([
            {'text': '需要修改', 'meta': {'verdict': 'REVISE'}},
        ]))
        self.assertFalse(team_orchestrator._receipts_have_passing_verification([
            {'text': '测试未通过'},
        ]))
        self.assertFalse(team_orchestrator._receipts_have_passing_verification([
            {'text': '已修改 app.py'},
        ]))

    def test_timeout_signals_require_execution_failure_context(self):
        benign = [
            '通过默认 0.8 秒超时的 loopback 桥接发送',
            '30s 超时，timeout=0.8，timeout_seconds=30',
            '新增请求超时配置和超时保护',
            'timeouts: 0，timeout=0，超时 0',
        ]
        failures = [
            '已修复超时，但单测运行超时 (timeout)', '1 failed, 2 passed',
            '执行退出码 3', '检查失败', '回归失败', '验证失败', 'verdict: REVISE',
            '连接超时', '等待超时', '出现超时', '超时无响应', '超时：2', '90 秒超时退出',
            'request timed out', '1 timeout', 'timeouts=2', 'timeout: 1.', 'TimeoutError',
            'TimeoutException', 'ReadTimeout', 'ConnectTimeout', 'deadline exceeded', '(timeout)',
            '设置 timeout=0.8 后调用超时',
        ]
        for expected, replies in ((False, benign), (True, failures)):
            for reply in replies:
                with self.subTest(reply=reply):
                    self.assertEqual(team_orchestrator._step_has_stall_signal({'clean_reply': reply}), expected)

    def test_step_status_extraction_code_block_ignoring_and_prompt_guidance(self):
        # 1) Code blocks (fenced ``` / ~~~ and inline `) are ignored and preserved
        sample = (
            '示例：行内 `<tower-step-status>failed</tower-step-status>` 不应触发。\n'
            '```xml\n<tower-step-status>blocked</tower-step-status>\n```\n'
            '~~~\n<tower-step-status>failed</tower-step-status>\n~~~\n'
            '实际已完成。\n'
            '<tower-step-status>invalid</tower-step-status>\n'
            '<tower-step-status>  OK  </tower-step-status>'
        )
        status, cleaned = teams.extract_and_strip_step_status(sample)
        self.assertEqual(status, 'ok')
        self.assertIn('`<tower-step-status>failed</tower-step-status>`', cleaned)
        self.assertIn('<tower-step-status>blocked</tower-step-status>', cleaned)
        self.assertNotIn('<tower-step-status>invalid</tower-step-status>', cleaned)
        self.assertNotIn('<tower-step-status>  OK  </tower-step-status>', cleaned)
        self.assertEqual(teams.clean_display_reply(sample), cleaned)

        # Only inside code spans -> returns (None, original)
        only_code = '用法说明：`<tower-step-status>failed</tower-step-status>`'
        self.assertEqual(teams.extract_and_strip_step_status(only_code), (None, only_code))

        # Multiple outside valid tags -> last valid wins
        multi = 'first\n<tower-step-status>ok</tower-step-status>\nsecond\n<tower-step-status>BLOCKED</tower-step-status>'
        self.assertEqual(teams.extract_and_strip_step_status(multi), ('blocked', 'first\n\nsecond'))

        # Prompt guidance: included for non-coordinator non-expect_verdict workers, omitted otherwise
        sid = 'step-status-prompt-test'
        cfg = teams.tiered_dev_preset()
        teams.enable_team_session(sid, cfg, data_dir=self.data)
        roles = {r['id']: r for r in teams.active_roles(cfg)}
        worker_prompt, _ = teams.build_worker_prompt_with_delta(
            sid, cfg, roles['2-1'], '实现功能', is_coordinator=False, expect_verdict=False, data_dir=self.data,
        )
        coord_prompt, _ = teams.build_worker_prompt_with_delta(
            sid, cfg, roles['2-2'], '规划任务', is_coordinator=True, expect_verdict=False, data_dir=self.data,
        )
        review_prompt, _ = teams.build_worker_prompt_with_delta(
            sid, cfg, roles['2-2'], '审查代码', is_coordinator=False, expect_verdict=True, data_dir=self.data,
        )
        self.assertIn('<tower-step-status>ok</tower-step-status>', worker_prompt)
        self.assertIn('<tower-step-status>failed</tower-step-status>', worker_prompt)
        self.assertIn('<tower-step-status>blocked</tower-step-status>', worker_prompt)
        self.assertIn('<tower-step-status progress="...">waiting</tower-step-status>', worker_prompt)
        self.assertIn('不要用反引号包裹', worker_prompt)
        self.assertNotIn('`<tower-step-status>', worker_prompt)
        self.assertNotIn('<tower-step-status>', coord_prompt)
        self.assertNotIn('<tower-step-status>', review_prompt)
        self.assertNotIn('<tower-step-status progress=', coord_prompt)
        self.assertNotIn('<tower-step-status progress=', review_prompt)

    def test_step_status_details_use_only_the_last_valid_tag(self):
        self.assertEqual(teams.VALID_STEP_STATUSES, ('ok', 'waiting', 'failed', 'blocked'))
        code = (
            '`<tower-step-status progress="ignored">ok</tower-step-status>`\n'
            '```xml\n<tower-step-status progress="ignored">failed</tower-step-status>\n```'
        )
        sample = (
            '任务仍在运行\n<tower-step-status PROGRESS="  100->145\t  queued\nQ5  "> Waiting </tower-step-status>\n'
            '<tower-step-status progress="old">invalid</tower-step-status>\n' + code
        )
        cleaned = '任务仍在运行\n\n' + code
        self.assertEqual(teams.extract_and_strip_step_status_details(sample), ('waiting', '100->145 queued Q5', cleaned))
        self.assertEqual(teams.extract_and_strip_step_status(sample), ('waiting', cleaned))
        self.assertEqual(teams.extract_and_strip_step_status_details(sample + '\n<tower-step-status>ok</tower-step-status>'),
                         ('ok', '', cleaned))
        self.assertEqual(teams.extract_and_strip_step_status_details(code), (None, '', code))
        long_tag = f"<tower-step-status note='x>y' progress='{('x' * 241)}'>blocked</tower-step-status>"
        self.assertEqual(teams.extract_and_strip_step_status_details(long_tag), ('blocked', 'x' * 240, ''))

    def test_waiting_receipts_yield_to_hard_error_and_verdict(self):
        text = '单测运行超时，外部作业仍在运行'
        waiting = {'step_status': 'waiting', 'step_progress': 'steps=145'}
        self.assertFalse(team_orchestrator._receipts_have_failure_signal([{'text': text, 'meta': waiting}]))
        self.assertFalse(team_orchestrator._receipts_have_failure_signal([
            {'text': text + '\n<tower-step-status progress="100->145">waiting</tower-step-status>'},
        ]))
        self.assertFalse(team_orchestrator._step_has_stall_signal({'clean_reply': '', 'reply_meta': waiting}))
        for adverse in ({'worker_error': 'process crashed'}, *({'verdict': v} for v in ('REVISE', 'FAIL', 'REJECT'))):
            with self.subTest(adverse=adverse):
                meta = {**waiting, **adverse}
                self.assertTrue(team_orchestrator._receipts_have_failure_signal([{'text': text, 'meta': meta}]))

    def test_final_gate_evidence_detects_attributed_adverse_status_tags(self):
        for status in ('waiting', 'failed', 'blocked'):
            with self.subTest(status=status):
                result = final_gate_evidence.build_evidence_ledger(receipts=[{
                    'text': f'<tower-step-status progress="steps=100->145; queued=1">{status}</tower-step-status>',
                    'meta': {'step_status': 'waiting'},
                }])
                self.assertEqual(result['deterministic_checks']['has_unresolved_failure'], status != 'waiting')

    def test_failure_signal_three_tier_priority_and_strict_fallback(self):
        # Tier 3 benign prose: lowercase `failed` enum, `failed changes` test name, `skipped` counts
        benign_prose = [
            '状态枚举新增 pending / running / failed / completed，已同步迁移。',
            'test_reconcile_failed_changes (tests.test_sync.SyncTests) ... ok\nRan 8 tests in 0.12s\n\nOK',
            'Ran 14 tests in 0.25s\n\nOK (skipped=2)',
            '2 skipped, 10 passed in 0.3s',
            '环境无真机，跳过部分测试；其余单测全部通过。',
        ]
        for text in benign_prose:
            with self.subTest(benign=text):
                self.assertFalse(team_orchestrator._receipts_have_failure_signal([{'text': text, 'meta': {}}]))
                self.assertFalse(team_orchestrator._step_has_stall_signal({'clean_reply': text, 'reply_meta': {}}))

        # Tier 3 real uppercase/structured failures still detected
        real_failures = [
            'Ran 10 tests in 0.2s\n\nFAILED (failures=1)',
            'FAILED (errors=2)',
            'FAILED tests/test_core.py::test_budget',
            'FAIL: test_budget (tests.test_core.CoreTests)',
            'ERROR: test_budget (tests.test_core.CoreTests)',
            '1 failed, 9 passed',
        ]
        for text in real_failures:
            with self.subTest(failure=text):
                self.assertTrue(team_orchestrator._receipts_have_failure_signal([{'text': text, 'meta': {}}]))
                self.assertTrue(team_orchestrator._step_has_stall_signal({'clean_reply': text, 'reply_meta': {}}))

        # Tier 2 structured step_status overrides Tier 3 regex (both ok and failed/blocked)
        self.assertFalse(team_orchestrator._receipts_have_failure_signal([
            {'text': '文档引用了 Traceback (most recent call last) 与 FAILED (failures=1)', 'meta': {'step_status': 'ok'}},
        ]))
        self.assertFalse(team_orchestrator._receipts_have_failure_signal([
            {'text': '文档引用了 1 failed\n<tower-step-status>ok</tower-step-status>', 'meta': {}},
        ]))
        self.assertTrue(team_orchestrator._receipts_have_failure_signal([
            {'text': '已完成说明', 'meta': {'step_status': 'failed'}},
        ]))
        self.assertTrue(team_orchestrator._receipts_have_failure_signal([
            {'text': '等待外部权限\n<tower-step-status>blocked</tower-step-status>', 'meta': {}},
        ]))
        # Inline code status tag is ignored -> falls back to Tier 3 regex
        self.assertTrue(team_orchestrator._receipts_have_failure_signal([
            {'text': '示例 `<tower-step-status>ok</tower-step-status>`，但结果 1 failed', 'meta': {}},
        ]))

        # Tier 1 orchestrator hard facts cannot be overridden by step_status='ok'
        self.assertTrue(team_orchestrator._receipts_have_failure_signal([
            {'text': '已完成', 'meta': {'worker_error': 'process crashed', 'step_status': 'ok'}},
        ]))
        self.assertTrue(team_orchestrator._receipts_have_failure_signal([
            {'text': '已完成', 'meta': {'verdict': 'REVISE', 'step_status': 'ok'}},
        ]))
        self.assertTrue(team_orchestrator._step_has_stall_signal({
            'clean_reply': '   ', 'reply_meta': {'step_status': 'ok'},
        }))
        self.assertTrue(team_orchestrator._step_has_stall_signal({
            'clean_reply': '完成', 'verdict': 'REVISE', 'reply_meta': {'step_status': 'ok'},
        }))

    def test_terminal_wave_failure_and_verification_scoping_helpers(self):
        cfg = teams.tiered_dev_preset()
        roles = {r['id']: r for r in teams.active_roles(cfg)}

        # Wave 1: @2-1 code (with failure text) + @2-2 REVISE
        # Wave 2: @2-1 fix + @2-2 PASS + @1-2 passing verification -> supersedes Wave 1!
        wave_entries = [
            {
                'seq': 10, 'role_id': '2-1',
                'text': '初版修改，1 failed',
                'meta': {'action_mode': 'code', 'changed_files': ['app.py']},
            },
            {
                'seq': 11, 'role_id': '2-2',
                'text': '边界未处理 <tower-verdict status="REVISE">REVISE</tower-verdict>',
                'meta': {'action_mode': 'review', 'permission_mode': 'read_only', 'verdict': 'REVISE'},
            },
            {
                'seq': 12, 'role_id': '2-1',
                'text': '已修复边界并补充处理',
                'meta': {'action_mode': 'code', 'changed_files': ['app.py']},
            },
            {
                'seq': 13, 'role_id': '2-2',
                'text': '复核通过 <tower-verdict status="PASS">PASS</tower-verdict>',
                'meta': {'action_mode': 'review', 'permission_mode': 'read_only', 'verdict': 'PASS'},
            },
            {
                'seq': 14, 'role_id': '1-2',
                'text': '全量验证 Ran 12 tests in 0.1s OK',
                'meta': {'action_mode': 'verify', 'permission_mode': 'standard'},
            },
        ]
        latest_seq = team_orchestrator._latest_write_receipt_seq(wave_entries, roles)
        self.assertEqual(latest_seq, 12)
        self.assertFalse(team_orchestrator._receipts_have_unresolved_failure_signal(wave_entries, roles))
        self.assertTrue(team_orchestrator._receipts_have_clean_independent_review(wave_entries, roles))
        self.assertTrue(team_orchestrator._receipts_have_passing_verification(wave_entries, after_seq=latest_seq))

        # Unresolved failure AFTER latest write -> stays True -> blocks light downgrade
        unresolved_after_write = [
            *wave_entries[:-1],
            {
                'seq': 14, 'role_id': '1-2',
                'text': '全量验证 1 failed, 11 passed',
                'meta': {'action_mode': 'verify', 'permission_mode': 'standard'},
            },
        ]
        self.assertTrue(team_orchestrator._receipts_have_unresolved_failure_signal(unresolved_after_write, roles))

        # Later non-reviewer receipt from same role cleanly passing supersedes earlier failure after write
        recovered_after_write = [
            *unresolved_after_write,
            {
                'seq': 15, 'role_id': '1-2',
                'text': '复跑验证 Ran 12 tests in 0.1s OK',
                'meta': {'action_mode': 'verify', 'permission_mode': 'standard'},
            },
        ]
        self.assertFalse(team_orchestrator._receipts_have_unresolved_failure_signal(recovered_after_write, roles))

        # Pre-fix passing test WITHOUT post-fix re-test -> after_seq=latest_write_seq returns False
        prefixed_pass_only = [
            {
                'seq': 10, 'role_id': '1-2',
                'text': '改前基线 Ran 12 tests in 0.1s OK',
                'meta': {'action_mode': 'verify', 'permission_mode': 'standard'},
            },
            {
                'seq': 11, 'role_id': '2-1',
                'text': '仅改动实现，尚未重跑测试',
                'meta': {'action_mode': 'code', 'changed_files': ['app.py']},
            },
            {
                'seq': 12, 'role_id': '2-2',
                'text': '代码审查通过 <tower-verdict status="PASS">PASS</tower-verdict>',
                'meta': {'action_mode': 'review', 'permission_mode': 'read_only', 'verdict': 'PASS'},
            },
        ]
        latest_prefixed = team_orchestrator._latest_write_receipt_seq(prefixed_pass_only, roles)
        self.assertEqual(latest_prefixed, 11)
        self.assertFalse(
            team_orchestrator._receipts_have_passing_verification(prefixed_pass_only, after_seq=latest_prefixed),
        )
        self.assertTrue(team_orchestrator._receipts_have_passing_verification(prefixed_pass_only))

        # No write receipts -> conservative fallback to _receipts_have_failure_signal
        read_only_failure = [
            {
                'seq': 20, 'role_id': '1-2',
                'text': '探针检查失败',
                'meta': {'action_mode': 'verify', 'permission_mode': 'read_only'},
            },
        ]
        self.assertEqual(team_orchestrator._latest_write_receipt_seq(read_only_failure, roles), 0)
        self.assertTrue(team_orchestrator._receipts_have_unresolved_failure_signal(read_only_failure, roles))


class LayeredVerifyOrchestratorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.data = self.root / 'data'
        self.repo = self.root / 'repo'
        self.data.mkdir(parents=True)
        self.repo.mkdir(parents=True)
        _git(self.repo, 'init', '-q')
        _git(self.repo, 'config', 'user.email', 'test@example.com')
        _git(self.repo, 'config', 'user.name', 'Test')
        (self.repo / 'bug.py').write_text('VAL = 1\n', encoding='utf-8')
        for idx in range(4):
            (self.repo / f'mod{idx}.py').write_text(f'X{idx} = 0\n', encoding='utf-8')
        _git(self.repo, 'add', '.')
        _git(self.repo, 'commit', '-q', '-m', 'init')

        self.patches = [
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
        self.runner_threads = _track_team_turn_threads(self.patches)
        for p in self.patches:
            p.start()
        followup_outbox._bump_cache()
        teams._invalidate_cache()
        self.board = core_board.Board(('127.0.0.1', 0), web_handler.Handler)
        self.board.available_models = Mock(return_value=[])

    def tearDown(self):
        for thread in self.runner_threads:
            thread.join()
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
            'title': '分层验证端到端测试',
            'cwd': str(self.repo),
            'project_name': 'repo',
            'created_at': now,
            'updated_at': now,
            'last_activity_at': now,
            'status': 'completed',
            'observed_by_board': True,
        }
        cfg = cfg or teams.daily_dev_preset()
        teams.enable_team_session(sid, cfg, data_dir=self.data)
        return cfg

    def test_execute_role_step_once_extracts_and_strips_step_status(self):
        sid = 'exec-step-status-0001'
        cfg = teams.tiered_dev_preset()
        self._init_session(sid, cfg)
        role = next(r for r in teams.active_roles(cfg) if r['id'] == '2-1')
        res = team_orchestrator._execute_role_step_once(
            self.board,
            sid,
            cfg,
            role,
            '实现并自测',
            worker_executor=lambda *_: (
                '已完成实现，示例 `<tower-step-status>failed</tower-step-status>`。\n'
                '<tower-step-status>OK</tower-step-status>',
                'w-2-1',
            ),
        )
        self.assertEqual(res['reply_meta'].get('step_status'), 'ok')
        self.assertNotIn('step_progress', res['reply_meta'])
        self.assertNotIn('<tower-step-status>OK</tower-step-status>', res['clean_reply'])
        self.assertIn('`<tower-step-status>failed</tower-step-status>`', res['clean_reply'])

        waiting = team_orchestrator._execute_role_step_once(
            self.board, sid, cfg, role, '查询外部作业',
            worker_executor=lambda *_: (
                'Q1 仍在运行。\n<tower-step-status progress=" 100->145  ">waiting</tower-step-status>',
                'w-2-1',
            ),
        )
        self.assertEqual(waiting['reply_meta']['step_status'], 'waiting')
        self.assertEqual(waiting['reply_meta']['step_progress'], '100->145')
        self.assertEqual(waiting['clean_reply'], 'Q1 仍在运行。')
        receipt = teams.list_ledger_entries(sid, data_dir=self.data)[-1]
        self.assertEqual(receipt['meta']['step_progress'], '100->145')

    def test_e2e_trivial_bug_fix_uses_targeted_contract_and_skips_heavy_gate(self):
        sid = '2b000010-0000-4000-8000-000000000010'
        self._init_session(sid)
        seen_coder_prompts = []

        def worker(role, full_prompt, instruction):
            if role['id'] == 'lead':
                if not seen_coder_prompts:
                    # Omit verify= attribute -> orchestrator auto-resolves targeted for @coder
                    return ('<tower-delegate to="coder">修复 bug.py 返回值并跑定向单测</tower-delegate>', sid)
                return ('已修复 bug.py 并通过定向单测，问题解决。', sid)
            seen_coder_prompts.append(full_prompt)
            (self.repo / 'bug.py').write_text('VAL = 2\n', encoding='utf-8')
            return ('已修复 bug.py。运行定向单测 make test-py T="tests.test_bug"：Ran 2 tests in 0.02s OK (0 failed)', 'w-coder-1')

        with patch.object(final_gate, 'evaluate') as gate_eval:
            team_orchestrator.start_team_turn(
                self.board, sid, prompt='修复 bug.py 返回值错误', worker_executor=worker,
            )
            self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))

        gate_eval.assert_not_called()
        self.assertEqual(len(seen_coder_prompts), 1)
        self.assertIn('本单验证档位【精准局部快测 L1】', seen_coder_prompts[0])

        entries = teams.list_ledger_entries(sid)
        handoffs = [e['meta'] for e in entries if e['entry_kind'] == 'handoff' and e['meta'].get('to_mention') == 'coder']
        self.assertEqual(handoffs[0]['verify_mode'], 'targeted')
        coder_replies = [e['meta'] for e in entries if e['entry_kind'] == 'role_reply' and e['role_id'] == 'coder']
        self.assertEqual(coder_replies[0]['verify_mode'], 'targeted')
        self.assertEqual(coder_replies[0]['verify_source'], 'auto_targeted')
        self.assertFalse(any(e['entry_kind'] == 'gate' for e in entries))

    def test_e2e_medium_fix_uses_light_gate_and_explicit_full_or_failure_uses_full_gate(self):
        # 1a) Medium 3-file edit WITHOUT independent review -> light gate (effort='low', gate_tier='light')
        sid_med = '2b000011-0000-4000-8000-000000000011'
        cfg_med = teams.daily_dev_preset()
        cfg_med['auto_chain'] = False
        self._init_session(sid_med, cfg=cfg_med)
        lead_calls_med = {'n': 0}

        def worker_med(role, full_prompt, instruction):
            if role['id'] == 'lead':
                lead_calls_med['n'] += 1
                if lead_calls_med['n'] == 1:
                    return ('<tower-delegate to="coder" verify="targeted">修改三个模块并快测</tower-delegate>', sid_med)
                return ('三个模块已修改并验证完成。', sid_med)
            for idx in range(3):
                (self.repo / f'mod{idx}.py').write_text('\n'.join(f'line_{n} = {n}' for n in range(25)) + '\n', encoding='utf-8')
            return ('已修改 mod0..mod2，定向单测全部通过（Ran 6 tests OK）。', 'w-coder-med')

        with patch.object(final_gate, 'evaluate', return_value={
            'verdict': 'PASS', 'summary': '轻门禁核对通过', 'hard_issues': [], 'item_updates': [],
        }) as gate_eval:
            team_orchestrator.start_team_turn(
                self.board, sid_med, prompt='调整三个模块配置解析', worker_executor=worker_med,
            )
            self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid_med)))

        gate_eval.assert_called_once()
        target_med = gate_eval.call_args.args[0]
        self.assertEqual(target_med['effort'], 'low')
        self.assertEqual(target_med['gate_tier'], 'light')
        gate_entries_med = [e for e in teams.list_ledger_entries(sid_med) if e['entry_kind'] == 'gate']
        self.assertEqual(gate_entries_med[-1]['meta']['gate_tier'], 'light')

        # 1b) Same medium 3-file edit WITH auto-chained cross-family review + passing tests -> B-tier bypass skips AI gate
        _git(self.repo, 'checkout', '--', '.')
        sid_med_bypass = '2b000011-0000-4000-8000-00000000001b'
        self._init_session(sid_med_bypass)
        lead_calls_bypass = {'n': 0}

        def worker_med_bypass(role, full_prompt, instruction):
            if role['id'] == 'lead':
                lead_calls_bypass['n'] += 1
                if lead_calls_bypass['n'] == 1:
                    return ('<tower-delegate to="coder" verify="targeted">修改三个模块并快测</tower-delegate>', sid_med_bypass)
                return ('三个模块已修改并验证完成。', sid_med_bypass)
            if role['id'] == 'coder':
                for idx in range(3):
                    (self.repo / f'mod{idx}.py').write_text('\n'.join(f'line_{n} = {n}' for n in range(25)) + '\n', encoding='utf-8')
                return ('已修改 mod0..mod2，定向单测全部通过（Ran 6 tests OK）。', 'w-coder-med-b')
            return ('独立审查通过 <tower-verdict status="PASS">PASS</tower-verdict>', 'w-rev-med-b')

        with patch.object(final_gate, 'evaluate') as gate_eval_b:
            team_orchestrator.start_team_turn(
                self.board, sid_med_bypass, prompt='调整三个模块配置解析', worker_executor=worker_med_bypass,
            )
            self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid_med_bypass)))
        gate_eval_b.assert_not_called()
        closing_replies_b = [
            e['meta'] for e in teams.list_ledger_entries(sid_med_bypass)
            if e['entry_kind'] == 'role_reply' and e.get('role_id') == 'lead' and not e['meta'].get('delegated_to')
        ]
        self.assertEqual(closing_replies_b[-1].get('final_gate_skip_reason'), 'fast_track_b_tier_verified')

        # 2) Reset repo clean, then run trivial 1-file fix where worker receipt has failure signal -> full gate!
        # With explicit xhigh config, full preserves xhigh while light uses low.
        _git(self.repo, 'checkout', '--', '.')
        sid_fail = '2b000012-0000-4000-8000-000000000012'
        cfg_fail = teams.daily_dev_preset()
        cfg_fail['final_gate']['effort'] = 'xhigh'
        self._init_session(sid_fail, cfg=cfg_fail)
        lead_calls_fail = {'n': 0}

        def worker_fail(role, full_prompt, instruction):
            if role['id'] == 'lead':
                lead_calls_fail['n'] += 1
                if lead_calls_fail['n'] == 1:
                    return ('<tower-delegate to="coder" verify="targeted">修 bug.py</tower-delegate>', sid_fail)
                return ('已完成修改，交付完成。', sid_fail)
            (self.repo / 'bug.py').write_text('VAL = 3\n', encoding='utf-8')
            return ('已改 bug.py，测试运行 FAILED (failures=1)', 'w-coder-fail')

        with patch.object(final_gate, 'evaluate', return_value={
            'verdict': 'PASS', 'summary': '兜底核对', 'hard_issues': [], 'item_updates': [],
        }) as gate_eval_fail:
            team_orchestrator.start_team_turn(
                self.board, sid_fail, prompt='修复 bug.py', worker_executor=worker_fail,
            )
            self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid_fail)))

        gate_eval_fail.assert_called_once()
        target_fail = gate_eval_fail.call_args.args[0]
        self.assertEqual(target_fail['effort'], 'xhigh')
        self.assertEqual(target_fail['gate_tier'], 'full')
        self.assertEqual(final_gate.resolve_gate_target(cfg_fail, str(self.repo), gate_mode='light')['effort'], 'low')

        # 3) Trivial 1-file fix where user explicitly demands full regression -> full gate with default medium effort!
        _git(self.repo, 'checkout', '--', '.')
        sid_full = '2b000014-0000-4000-8000-000000000014'
        self._init_session(sid_full)
        lead_calls_full = {'n': 0}

        def worker_full(role, full_prompt, instruction):
            if role['id'] == 'lead':
                lead_calls_full['n'] += 1
                if lead_calls_full['n'] == 1:
                    return ('<tower-delegate to="coder" verify="targeted">修 bug.py</tower-delegate>', sid_full)
                return ('已修复并完成验证，交付完成。', sid_full)
            (self.repo / 'bug.py').write_text('VAL = 4\n', encoding='utf-8')
            return ('已修改 bug.py，定向单测全部通过（Ran 3 tests OK）。', 'w-coder-full')

        with patch.object(final_gate, 'evaluate', return_value={
            'verdict': 'PASS', 'summary': '全量门禁核对', 'hard_issues': [], 'item_updates': [],
        }) as gate_eval_full:
            team_orchestrator.start_team_turn(
                self.board, sid_full, prompt='修复 bug.py 并跑全量回归', worker_executor=worker_full,
            )
            self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid_full)))

        gate_eval_full.assert_called_once()
        target_full = gate_eval_full.call_args.args[0]
        self.assertEqual(target_full['effort'], 'medium')
        self.assertEqual(target_full['gate_tier'], 'full')

    def test_parallel_batch_and_legacy_checkpoint_resume(self):
        # 1) Parallel non-write batch preserves explicit verify_mode on parallel handoffs/replies
        sid_par = '2b000015-0000-4000-8000-000000000015'
        cfg_par = self._init_session(sid_par)
        cfg_par['final_gate']['enabled'] = False
        teams.enable_team_session(sid_par, cfg_par, data_dir=self.data)
        lead_calls = {'n': 0}
        seen_par = {}

        def par_worker(role, full_prompt, instruction):
            if role['id'] == 'lead':
                lead_calls['n'] += 1
                if lead_calls['n'] == 1:
                    return (
                        '<tower-delegate to="researcher">查目录</tower-delegate>'
                        '<tower-delegate to="ops" verify="none">核查日志</tower-delegate>',
                        sid_par,
                    )
                return ('并发检查完成。', sid_par)
            seen_par[role['id']] = full_prompt
            return (f"{role['id']} 完成", f"w-{role['id']}")

        team_orchestrator.start_team_turn(self.board, sid_par, prompt='核查现状', worker_executor=par_worker)
        self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid_par)))
        self.assertNotIn('本单验证档位【', seen_par['researcher'])
        self.assertIn('本单验证档位【免测 L0】', seen_par['ops'])
        entries_par = teams.list_ledger_entries(sid_par)
        ops_handoff = next(e['meta'] for e in entries_par if e['entry_kind'] == 'handoff' and e['meta'].get('to_mention') == 'ops')
        self.assertEqual(ops_handoff['verify_mode'], 'none')
        ops_reply = next(e['meta'] for e in entries_par if e['entry_kind'] == 'role_reply' and e['role_id'] == 'ops')
        self.assertEqual(ops_reply['verify_mode'], 'none')

        # 2) Legacy checkpoint dict without `verify_mode` resumes cleanly
        sid_leg = '2b000016-0000-4000-8000-000000000016'
        cfg_leg = self._init_session(sid_leg)
        cfg_leg['final_gate']['enabled'] = False
        teams.enable_team_session(sid_leg, cfg_leg, data_dir=self.data)
        legacy_cp = {
            'checkpoint_id': 'legacycp001',
            'kind': 'harness_unavailable',
            'blocked_role_id': 'coder',
            'blocked_role_name': '编码工程师',
            'blocked_role_mention': 'coder',
            'blocked_host': 'codex',
            'reason': '旧版检查点',
            'pending_instruction': '继续修 bug',
            'dynamic_resume_role_id': 'coder',
            'dynamic_coordinator_role_id': 'lead',
            'dynamic_remaining_delegations': [
                {'role_id': 'ops', 'brief': '跑测试', 'allow_cli_fallback': False, 'effort_override': None},
            ],
            'dynamic_feedback_blocks': [],
            'dynamic_hops': 1,
            'dynamic_handoff_logged': True,
            'user_goal': '修 bug',
        }
        teams.update_team_state(sid_leg, status='paused_checkpoint', checkpoint=legacy_cp, last_user_prompt='修 bug')
        resumed_prompts = {}

        def leg_worker(role, full_prompt, instruction):
            if role['id'] == 'lead':
                return ('旧版恢复执行完成。', sid_leg)
            resumed_prompts[role['id']] = full_prompt
            return (f"{role['id']} ok", f"w-leg-{role['id']}")

        team_orchestrator.start_team_turn(
            self.board, sid_leg, resume_checkpoint=True, expected_checkpoint_id='legacycp001',
            worker_executor=leg_worker,
        )
        self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid_leg)))
        # @coder still defaults to targeted, @ops stays without forced contract
        self.assertIn('本单验证档位【精准局部快测 L1】', resumed_prompts['coder'])
        self.assertNotIn('本单验证档位【', resumed_prompts['ops'])

    def test_checkpoint_pause_and_resume_preserves_verify_mode(self):
        sid = '2b000013-0000-4000-8000-000000000013'
        cfg = self._init_session(sid)
        cfg['final_gate']['enabled'] = False
        teams.enable_team_session(sid, cfg, data_dir=self.data)
        by_id = {r['id']: r for r in cfg['roles']}
        seen_prompts = []

        def pause_worker(role, full_prompt, instruction):
            if role['id'] == 'lead':
                return (
                    '<tower-delegate to="coder" verify="targeted">第一单修复</tower-delegate>'
                    '<tower-delegate to="ops" verify="full">第二单全量回测</tower-delegate>',
                    sid,
                )
            raise team_orchestrator._HarnessUnavailablePause(
                role=role, host=role['host'], reason='桌面端暂未启动', can_fallback_cli=True,
            )

        team_orchestrator.start_team_turn(self.board, sid, prompt='分步修复并验收', worker_executor=pause_worker)
        self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))

        paused_state = teams.get_team_session(sid)['state']
        self.assertEqual(paused_state['status'], 'paused_checkpoint')
        cp = paused_state['checkpoint']
        self.assertEqual(cp['verify_mode'], 'targeted')
        self.assertEqual(cp['dynamic_remaining_delegations'][0]['verify_mode'], 'full')

        def resume_worker(role, full_prompt, instruction):
            if role['id'] == 'lead':
                return ('已汇总收口。', sid)
            seen_prompts.append((role['id'], full_prompt))
            return (f"{role['id']} 完成", f"w-{role['id']}")

        team_orchestrator.start_team_turn(
            self.board, sid, resume_checkpoint=True, expected_checkpoint_id=cp['checkpoint_id'],
            worker_executor=resume_worker,
        )
        self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))

        self.assertEqual([rid for rid, _ in seen_prompts], ['coder', 'ops'])
        self.assertIn('本单验证档位【精准局部快测 L1】', seen_prompts[0][1])
        self.assertIn('本单验证档位【全量回归 L2】', seen_prompts[1][1])


class AcceptanceExtractionAndGoalFirstGateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.data = self.root / 'data'
        self.repo = self.root / 'repo'
        self.data.mkdir(parents=True)
        self.repo.mkdir(parents=True)
        _git(self.repo, 'init', '-q')
        _git(self.repo, 'config', 'user.email', 'test@example.com')
        _git(self.repo, 'config', 'user.name', 'Test')
        (self.repo / 'app.py').write_text('VAL = 1\n', encoding='utf-8')
        _git(self.repo, 'add', '.')
        _git(self.repo, 'commit', '-q', '-m', 'init')

        self.patches = [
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
        self.runner_threads = _track_team_turn_threads(self.patches)
        for p in self.patches:
            p.start()
        followup_outbox._bump_cache()
        teams._invalidate_cache()
        self.board = core_board.Board(('127.0.0.1', 0), web_handler.Handler)
        self.board.available_models = Mock(return_value=[])

    def tearDown(self):
        for thread in self.runner_threads:
            thread.join()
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
            'title': '终验第一性原理测试',
            'cwd': str(self.repo),
            'project_name': 'repo',
            'created_at': now,
            'updated_at': now,
            'last_activity_at': now,
            'status': 'completed',
            'observed_by_board': True,
        }
        cfg = cfg or teams.daily_dev_preset()
        teams.enable_team_session(sid, cfg, data_dir=self.data)
        return cfg

    def test_casual_recap_lists_and_hypotheticals_do_not_create_acceptance_items(self):
        recap_prompt = (
            '所以我总结下几个方案：\n'
            '1. 协议重放\n'
            '2. 看官方日志\n'
            '3. pixel root+动态hook\n'
            '是这三吧，有遗漏吗'
        )
        self.assertTrue(teams.is_acceptance_query(recap_prompt))
        self.assertEqual(teams.extract_user_acceptance_items(recap_prompt), [])

        recap_no_q = (
            '所以我总结下几个方案：\n'
            '1. 协议重放\n'
            '2. 看官方日志\n'
            '3. pixel root+动态hook'
        )
        self.assertEqual(teams.extract_user_acceptance_items(recap_no_q), [])

        casual_directions = '总结一下方向：\n1. 方案一：协议重放\n2. 方案二：pixel root+动态hook'
        self.assertEqual(teams.extract_user_acceptance_items(casual_directions), [])

        hypothetical = (
            '分析一下可选思路：\n'
            '1. 比如必须在30秒以内返回结果。\n'
            '- 例如需要通过全链路测试。\n'
            '假设不能修改现有接口协议。\n'
            '如果必须真机实测会不会太慢。\n'
            '有可能必须真机解锁吗，感觉麻烦。'
        )
        self.assertEqual(teams.extract_user_acceptance_items(hypothetical), [])

        for query in (
            '思路梳理：\n1. 方案A\n2. 方案B\n是这几个吧',
            '目前方案：\n1. 第一步\n2. 第二步\n没漏吧',
            '这样理解对吗？',
            '按这个拆分行吗？',
            '你看这个方案合理吗，有啥建议',
        ):
            self.assertTrue(teams.is_acceptance_query(query), query)
            self.assertEqual(teams.extract_user_acceptance_items(query), [], query)

        real_acceptance = '请实施并验收。\n1. 耗时必须在30秒以内。\n- 必须覆盖三个案例。'
        self.assertFalse(teams.is_acceptance_query(real_acceptance))
        self.assertEqual(
            teams.extract_user_acceptance_items(real_acceptance),
            ['耗时必须在30秒以内。', '必须覆盖三个案例。'],
        )

        mixed_action_q = '耗时必须在30秒以内，请修复并确认能跑通吗？'
        self.assertFalse(teams.is_acceptance_query(mixed_action_q))
        self.assertEqual(teams.extract_user_acceptance_items(mixed_action_q), [mixed_action_q])

        mixed_multiline_q = '1. 耗时必须在30秒以内。\n2. 必须覆盖三个案例。\n这样行吗？'
        self.assertFalse(teams.is_acceptance_query(mixed_multiline_q))
        self.assertEqual(
            teams.extract_user_acceptance_items(mixed_multiline_q),
            ['耗时必须在30秒以内。', '必须覆盖三个案例。'],
        )

    def test_9bc37dc4_recap_skips_final_gate_even_with_existing_pending_item(self):
        sid = '9bc37dc4-0000-4000-8000-000000000001'
        self._init_session(sid)
        teams.upsert_acceptance_items(sid, ['必须覆盖三条全链路场景'])
        recap_prompt = (
            '所以我总结下几个方案：\n'
            '1. 协议重放\n'
            '2. 看官方日志\n'
            '3. pixel root+动态hook\n'
            '是这三吧，有遗漏吗'
        )
        with patch.object(final_gate, 'evaluate') as gate_eval:
            team_orchestrator.start_team_turn(
                self.board,
                sid,
                prompt=recap_prompt,
                worker_executor=lambda *args: ('对，就是这三条主线；另外还可以补充抓包对比。', sid),
            )
            self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))

        gate_eval.assert_not_called()
        items = teams.list_acceptance_items(sid)
        self.assertEqual([it['text'] for it in items], ['必须覆盖三条全链路场景'])
        self.assertEqual(items[0]['status'], 'pending')

    def test_build_prompt_goal_first_and_plain_language_contract(self):
        prompt = final_gate._build_prompt(
            '整体任务：修复登录与优化日志',
            [{'item_key': 'k1', 'required': True, 'status': 'pending', 'text': '耗时必须低于30秒'}],
            [],
            [],
            '讨论草稿回复',
            turn_user_prompt='先确认下这几个排查方向对不对？',
        )
        self.assertIn('current_turn_user_request', prompt)
        self.assertIn('以用户真实目标为最高基准', prompt)
        self.assertIn('简洁自然的大白话', prompt)
        self.assertIn('严禁在 `summary` 和 `reason` 中出现内部系统术语或机械计数', prompt)
        payload = json.loads(prompt.split('\n\n', 1)[1])
        self.assertEqual(payload['current_turn_user_request'], '先确认下这几个排查方向对不对？')
        self.assertEqual(payload['user_goal'], '整体任务：修复登录与优化日志')

    def test_gate_ledger_meta_enriches_goal_snippet_item_text_and_next_step_hint(self):
        # 1) REJECT round + FUSE_WARNING round enrich target_goal_snippet, item_text, and next_step_hint
        sid = '9bc37dc4-0000-4000-8000-000000000002'
        cfg = self._init_session(sid)
        cfg['max_hops'] = 2
        cfg['final_gate']['max_rejections'] = 1
        teams.enable_team_session(sid, cfg, data_dir=self.data)
        seen_turn_prompts = []
        raw_issue = {'category': 'unmet_criterion', 'item_key': '', 'reason': '缺少30秒以内的实测耗时', 'action_required': 'needs_execution'}

        def worker(role, full_prompt, instruction):
            if role['id'] == 'ops':
                return ('已运行部分检查，但未测耗时。', 'w-ops')
            if '终验门禁驳回单' in instruction:
                return ('<tower-delegate to="ops">再跑一次</tower-delegate>', sid) if len(seen_turn_prompts) == 1 else ('补充说明完成。', sid)
            if '执行反馈' in instruction:
                return ('已整理好结果。', sid)
            return ('<tower-delegate to="ops">执行回归</tower-delegate>', sid)

        def fake_eval(target, cwd, **kwargs):
            seen_turn_prompts.append(kwargs.get('turn_user_prompt'))
            key = kwargs['items'][0]['item_key']
            raw_issue['item_key'] = key
            return {
                'verdict': 'REJECT',
                'summary': '还缺30秒以内的实测结果',
                'hard_issues': [raw_issue],
                'item_updates': [{'item_key': key, 'status': 'failed', 'evidence': '未提供耗时数据'}],
            }

        user_prompt = '请优化性能。\n1. 耗时必须在30秒以内。\n第二行补充说明'
        with patch.object(final_gate, 'evaluate', side_effect=fake_eval):
            team_orchestrator.start_team_turn(self.board, sid, prompt=user_prompt, worker_executor=worker)
            self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))

        self.assertTrue(all(p == user_prompt for p in seen_turn_prompts))
        self.assertNotIn('item_text', raw_issue)  # Never mutate original issue dicts

        gate_entries = [e for e in teams.list_ledger_entries(sid) if e['entry_kind'] == 'gate']
        self.assertEqual([e['meta']['gate_verdict'] for e in gate_entries], ['REJECT', 'FUSE_WARNING'])

        reject_meta = gate_entries[0]['meta']
        self.assertEqual(reject_meta['target_goal_snippet'], '请优化性能。 1. 耗时必须在30秒以内。 第二行补充说明')
        self.assertEqual(reject_meta['hard_issues'][0]['item_text'], '耗时必须在30秒以内。')
        self.assertEqual(reject_meta['next_step_hint'], '已自动退回主控按上述问题补充处理，完成后将再次复核。')

        fuse_meta = gate_entries[1]['meta']
        self.assertEqual(fuse_meta['target_goal_snippet'], '请优化性能。 1. 耗时必须在30秒以内。 第二行补充说明')
        self.assertEqual(fuse_meta['hard_issues'][0]['item_text'], '耗时必须在30秒以内。')
        self.assertEqual(
            fuse_meta['next_step_hint'],
            '已达到自动复核打回上限，上方已展示当前回复；你可直接采纳、继续追问，或在顶部验收清单中豁免/删除不适用项。',
        )

    def test_short_confirmation_and_mention_confirmation_resolve_effective_goal_for_final_gate(self):
        real_goal = '重构移动端离线存档并在30秒内完成回测'
        for idx, followup in enumerate(('确认', '@lead 按方案做')):
            with self.subTest(followup=followup):
                sid = f'9bc37dc4-0000-4000-8000-00000000001{idx}'
                cfg = self._init_session(sid)
                teams.enable_team_session(sid, cfg, data_dir=self.data)
                seen_prompts = []

                def worker(role, full_prompt, instruction):
                    rid = role['id']
                    if rid in ('coder', 'ops'):
                        return (f'{rid} 实测 21 秒通过', f'w-{rid}-{idx}')
                    if '执行反馈' in instruction:
                        return ('已完成移动端离线存档重构并通过 21 秒回测。', sid)
                    if '确认' in instruction or '按方案做' in instruction:
                        return (
                            '<tower-delegate to="coder">实现离线存档重构</tower-delegate>\n'
                            '<tower-delegate to="ops">跑全链路回测</tower-delegate>',
                            sid,
                        )
                    return ('已完成方案拆解，请确认是否继续执行。', sid)

                def fake_eval(target, cwd, **kwargs):
                    seen_prompts.append(kwargs.get('turn_user_prompt'))
                    return {
                        'verdict': 'PASS',
                        'summary': '已核对通过',
                        'hard_issues': [],
                        'item_updates': [],
                    }

                with patch.object(final_gate, 'evaluate', side_effect=fake_eval):
                    # Turn 1: substantive user goal (no completion claim -> skips gate)
                    team_orchestrator.start_team_turn(self.board, sid, prompt=real_goal, worker_executor=worker)
                    self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))
                    self.assertEqual(seen_prompts, [])

                    # Turn 2: short confirmation / @lead confirmation triggers ops + final_gate
                    team_orchestrator.start_team_turn(self.board, sid, prompt=followup, worker_executor=worker)
                    self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))

                self.assertEqual(len(seen_prompts), 1)
                self.assertIn(real_goal, seen_prompts[0])
                self.assertNotIn('本轮用户指令为继续执行', seen_prompts[0])
                bare_confirm = followup.removeprefix('@lead ').strip()
                self.assertIn(bare_confirm, seen_prompts[0])

                gate_entries = [e for e in teams.list_ledger_entries(sid) if e['entry_kind'] == 'gate']
                self.assertEqual(len(gate_entries), 1)
                self.assertEqual(gate_entries[0]['meta']['target_goal_snippet'], real_goal)

    def test_discussion_noise_classifier_and_extraction_89d58c1d_regression(self):
        historical_noise = (
            '把云真机测完整：这个你是打算打补丁吗，针对刘佳这个case单点补上抄设备号等逻辑',
            '云真机不打单点补丁，升级为**「租期内可交互的通用真机工作台 + 统一回滚护栏」 这个思路我觉得可以，不过先别着急改，我们把方案都聊清楚再改代码',
        )
        more_noise = (
            '先不改代码，先对齐一下方案再实施',
            '真机测试必须覆盖全部场景，咱们准备这样硬写吗？',
            '先讨论方案，真机实测覆盖率暂不落地',
            '真机测试必须覆盖全链路，这样合理吗，再看下一步',
            '如果必须真机实测会不会太慢。',
            '暂时不动代码，先把细节理清楚再编码',
        )
        for text in historical_noise + more_noise:
            self.assertTrue(teams.is_discussion_noise_acceptance_item(text), text)
            self.assertEqual(teams.extract_user_acceptance_items(text), [], text)

        real_criteria_89d58c1d = (
            '短期内值班活档案结案沉淀进个人 LLM Wiki 之前，必须经过本人人工审批同意后再入库',
            'Agent Loop 复用现有 AI Coding 问题档案内核，且须建立可持续同步机制确保后续迭代能安全应用到值班会话档案而不分叉',
            '取消阶段 1 死磕固定秒数首答的硬性耗时限制，改为长耗时任务“尽早不冷场首答 + 后台并行深查最终收口”，且严守线索级与实锤级分层口径、未读穿代码逻辑前绝不给反向结论',
            '云真机单设备定向测试推等不影响线上用户和真实线上配置的受控测试动作，赋予模型受控自动执行灵活度，无需人工中途确认；仍须硬锁目标为当前租用云机并强制退出回滚还机',
        )
        conditional_and_perf = (
            '如果没有缓存，必须重新拉取并实测通过',
            '耗时必须在30秒以内',
        )
        for text in real_criteria_89d58c1d + conditional_and_perf:
            self.assertFalse(teams.is_discussion_noise_acceptance_item(text), text)

        # Extractable items must be extracted intact (including conditional `如果...，必须...` and performance bound)
        for text in (
            real_criteria_89d58c1d[0],
            '如果没有缓存，必须重新拉取并实测通过',
            '如果没有，必须重新拉取并实测通过',
            '不管发生什么，必须保留完整现场日志并验收通过',
            'https://example.com/api?foo=1，必须返回200并通过实测',
            '耗时必须在30秒以内',
        ):
            self.assertFalse(teams.is_discussion_noise_acceptance_item(text), text)
            self.assertEqual(teams.extract_user_acceptance_items(text), [text], text)

        self.assertEqual(
            teams.extract_user_acceptance_items(real_criteria_89d58c1d[3]),
            ['云真机单设备定向测试推等不影响线上用户和真实线上配置的受控测试动作，赋予模型受控自动执行灵活度，无需人工中途确认；'],
        )
        # Mixed turn keeps genuine criteria while filtering out discussion noise sentences
        mixed_turn = '\n'.join([
            f'1. {historical_noise[0]}',
            f'2. {historical_noise[1]}',
            f'3. {real_criteria_89d58c1d[0]}',
            '4. 如果没有缓存，必须重新拉取并实测通过',
            '5. 耗时必须在30秒以内',
        ])
        self.assertEqual(
            teams.extract_user_acceptance_items(mixed_turn),
            [
                real_criteria_89d58c1d[0],
                '如果没有缓存，必须重新拉取并实测通过',
                '耗时必须在30秒以内',
            ],
        )

    def test_auto_waive_discussion_acceptance_items_preserves_user_and_lead_items(self):
        from contextlib import closing
        import sqlite3

        sid = '89d58c1d-0000-4000-8000-000000000001'
        # 1) Non-existent DB and DB missing team_acceptance_items table return [] without writing
        self.assertEqual(teams.auto_waive_discussion_acceptance_items(sid, data_dir=self.data), [])
        self.assertFalse((self.data / 'teams.sqlite3').exists())

        with closing(sqlite3.connect(self.data / 'teams.sqlite3')) as legacy_conn, legacy_conn:
            legacy_conn.execute('CREATE TABLE IF NOT EXISTS team_meta (key TEXT PRIMARY KEY, value TEXT)')
        self.assertEqual(teams.auto_waive_discussion_acceptance_items(sid, data_dir=self.data), [])

        noise_pending = '把云真机测完整：这个你是打算打补丁吗，针对刘佳这个case单点补上抄设备号等逻辑'
        noise_failed = '云真机不打单点补丁，升级为**「租期内可交互的通用真机工作台 + 统一回滚护栏」 这个思路我觉得可以，不过先别着急改，我们把方案都聊清楚再改代码'
        manual_noise = '先别着急改，人工显式要求保留这条待定项'
        real_user = '短期内值班活档案结案沉淀进个人 LLM Wiki 之前，必须经过本人人工审批同意后再入库'
        real_lead = 'Agent Loop 复用现有 AI Coding 问题档案内核，且须建立可持续同步机制确保后续迭代能安全应用到值班会话档案而不分叉'

        teams.upsert_acceptance_items(sid, [noise_pending, noise_failed, real_user], source='user', updated_by='system', data_dir=self.data)
        teams.upsert_acceptance_items(sid, [manual_noise], source='user', updated_by='user', data_dir=self.data)
        teams.upsert_acceptance_items(sid, [real_lead], source='lead', updated_by='lead', data_dir=self.data)

        by_text = {item['text']: item for item in teams.list_acceptance_items(sid, data_dir=self.data)}
        teams.apply_gate_acceptance_updates(
            sid,
            [{'item_key': by_text[noise_failed]['item_key'], 'status': 'failed', 'evidence': '未打补丁'}],
            data_dir=self.data,
        )

        waived_keys = teams.auto_waive_discussion_acceptance_items(sid, data_dir=self.data)
        expected_waived = {by_text[noise_pending]['item_key'], by_text[noise_failed]['item_key']}
        self.assertEqual(set(waived_keys), expected_waived)

        after = {item['text']: item for item in teams.list_acceptance_items(sid, data_dir=self.data)}
        for txt in (noise_pending, noise_failed):
            self.assertEqual(after[txt]['status'], 'waived')
            self.assertEqual(after[txt]['updated_by'], 'system_filter')
            self.assertEqual(after[txt]['evidence'], '系统自动识别为历史方案讨论/提问句，无需作为硬性验收项')

        # Real user/lead items and manually-added item remain untouched
        self.assertEqual((after[real_user]['status'], after[real_user]['updated_by']), ('pending', 'system'))
        self.assertEqual((after[real_lead]['status'], after[real_lead]['updated_by']), ('pending', 'lead'))
        self.assertEqual((after[manual_noise]['status'], after[manual_noise]['updated_by']), ('pending', 'user'))

        # Re-running with zero remaining noise candidates must NOT open a write DB connection
        with patch.object(teams, '_open_db', wraps=teams._open_db) as open_spy:
            self.assertEqual(teams.auto_waive_discussion_acceptance_items(sid, data_dir=self.data), [])
            self.assertTrue(all(not call.kwargs.get('write') for call in open_spy.call_args_list))

        # Manually reopened item (updated_by='user') must NEVER be re-waived
        self.assertTrue(teams.reopen_acceptance_item(sid, by_text[noise_pending]['item_key'], data_dir=self.data))
        reopened = {item['text']: item for item in teams.list_acceptance_items(sid, data_dir=self.data)}[noise_pending]
        self.assertEqual((reopened['status'], reopened['updated_by']), ('pending', 'user'))
        self.assertEqual(teams.auto_waive_discussion_acceptance_items(sid, data_dir=self.data), [])
        still_pending = {item['text']: item for item in teams.list_acceptance_items(sid, data_dir=self.data)}[noise_pending]
        self.assertEqual((still_pending['status'], still_pending['updated_by']), ('pending', 'user'))

    def test_start_team_turn_and_audit_closing_reply_auto_waive_historical_noise(self):
        sid = '89d58c1d-0000-4000-8000-000000000002'
        cfg = self._init_session(sid)
        noise_pending = '把云真机测完整：这个你是打算打补丁吗，针对刘佳这个case单点补上抄设备号等逻辑'
        noise_failed = '云真机不打单点补丁，升级为**「租期内可交互的通用真机工作台 + 统一回滚护栏」 这个思路我觉得可以，不过先别着急改，我们把方案都聊清楚再改代码'
        real_item = '耗时必须在30秒以内'

        teams.upsert_acceptance_items(sid, [noise_pending, noise_failed, real_item])
        seeded = {item['text']: item for item in teams.list_acceptance_items(sid)}
        teams.apply_gate_acceptance_updates(
            sid,
            [{'item_key': seeded[noise_failed]['item_key'], 'status': 'failed', 'evidence': '未打补丁'}],
        )

        gate_seen_items = []

        def worker(role, full_prompt, instruction):
            if role['id'] == 'ops':
                return ('全链路实测 18 秒通过', 'w-ops-89d58c1d')
            if '执行反馈' in instruction:
                return ('已完成 18 秒实测，验收达标。', sid)
            return ('<tower-delegate to="ops">执行全链路实测</tower-delegate>', sid)

        def fake_eval(target, cwd, **kwargs):
            gate_seen_items.append(kwargs['items'])
            real_key = seeded[real_item]['item_key']
            return {
                'verdict': 'PASS',
                'summary': '已满足耗时指标',
                'hard_issues': [],
                'item_updates': [{'item_key': real_key, 'status': 'passed', 'evidence': '实测 18 秒'}],
            }

        with patch.object(final_gate, 'evaluate', side_effect=fake_eval):
            team_orchestrator.start_team_turn(self.board, sid, prompt='请跑全链路回测并验收', worker_executor=worker)
            self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))

        self.assertEqual(len(gate_seen_items), 1)
        seen_by_text = {item['text']: item for item in gate_seen_items[0]}
        self.assertEqual(seen_by_text[noise_pending]['status'], 'waived')
        self.assertEqual(seen_by_text[noise_failed]['status'], 'waived')
        self.assertEqual(seen_by_text[real_item]['status'], 'pending')

        final_items = {item['text']: item for item in teams.list_acceptance_items(sid)}
        self.assertEqual(final_items[noise_pending]['status'], 'waived')
        self.assertEqual(final_items[noise_failed]['status'], 'waived')
        self.assertEqual(final_items[real_item]['status'], 'passed')
        gate_entries = [e for e in teams.list_ledger_entries(sid) if e['entry_kind'] == 'gate']
        self.assertEqual([e['meta']['gate_verdict'] for e in gate_entries], ['PASS'])

        # Direct _audit_closing_reply coverage for a turn already mid-flight across an upgrade
        sid_mid = '89d58c1d-0000-4000-8000-000000000003'
        cfg_mid = self._init_session(sid_mid)
        teams.upsert_acceptance_items(sid_mid, [noise_pending, noise_failed, real_item])
        mid_seeded = {item['text']: item for item in teams.list_acceptance_items(sid_mid)}
        teams.apply_gate_acceptance_updates(
            sid_mid,
            [{'item_key': mid_seeded[noise_failed]['item_key'], 'status': 'failed', 'evidence': '历史失败'}],
        )
        teams.append_ledger_entry(sid_mid, 'role_reply', 'ops 实测 19 秒通过', role_id='ops', meta={'permission_mode': 'standard'})
        mid_gate_seen = []

        def fake_mid_eval(target, cwd, **kwargs):
            mid_gate_seen.append(kwargs['items'])
            return {
                'verdict': 'PASS',
                'summary': '已核对通过',
                'hard_issues': [],
                'item_updates': [{'item_key': mid_seeded[real_item]['item_key'], 'status': 'passed', 'evidence': '19 秒'}],
            }

        lead_role = next(r for r in cfg_mid['roles'] if r['id'] == 'lead')
        with patch.object(final_gate, 'evaluate', side_effect=fake_mid_eval):
            audit_res = team_orchestrator._audit_closing_reply(
                self.board,
                sid_mid,
                cfg_mid,
                lead_role,
                {'clean_reply': '已全部完成并验收通过。', 'changed_files': [], 'reply_meta': {'host': 'antigravity'}},
                cfg_mid['final_gate'],
                str(self.repo),
                user_goal='完成验收',
                turn_user_text='请验收',
                turn_start_seq=0,
                initial_workspace={},
                round_number=1,
                stop_event=None,
            )
        self.assertIsNotNone(audit_res)
        self.assertEqual(audit_res['gate_verdict'], 'PASS')
        mid_by_text = {item['text']: item for item in mid_gate_seen[0]}
        self.assertEqual(mid_by_text[noise_pending]['status'], 'waived')
        self.assertEqual(mid_by_text[noise_failed]['status'], 'waived')
        self.assertEqual(mid_by_text[real_item]['status'], 'pending')

        # Noise-only mid-flight session skips final_gate completely once auto-waived
        sid_only_noise = '89d58c1d-0000-4000-8000-000000000005'
        cfg_only = self._init_session(sid_only_noise)
        teams.upsert_acceptance_items(sid_only_noise, [noise_pending, noise_failed])
        only_seeded = {item['text']: item for item in teams.list_acceptance_items(sid_only_noise)}
        teams.apply_gate_acceptance_updates(
            sid_only_noise,
            [{'item_key': only_seeded[noise_failed]['item_key'], 'status': 'failed', 'evidence': '历史失败'}],
        )
        with patch.object(final_gate, 'evaluate') as only_gate_eval:
            only_audit = team_orchestrator._audit_closing_reply(
                self.board,
                sid_only_noise,
                cfg_only,
                lead_role,
                {'clean_reply': '已完成梳理并验收通过。', 'changed_files': [], 'reply_meta': {'host': 'antigravity'}},
                cfg_only['final_gate'],
                str(self.repo),
                user_goal='完成梳理',
                turn_user_text='请验收',
                turn_start_seq=0,
                initial_workspace={},
                round_number=1,
                stop_event=None,
            )
        self.assertIsNone(only_audit)
        only_gate_eval.assert_not_called()
        only_items = {item['text']: item for item in teams.list_acceptance_items(sid_only_noise)}
        self.assertEqual(only_items[noise_pending]['status'], 'waived')
        self.assertEqual(only_items[noise_failed]['status'], 'waived')

        # Resumed checkpoint turn also runs auto_waive_discussion_acceptance_items
        sid_res = '89d58c1d-0000-4000-8000-000000000004'
        cfg_res = self._init_session(sid_res)
        cfg_res['final_gate']['enabled'] = False
        teams.enable_team_session(sid_res, cfg_res, data_dir=self.data)
        teams.upsert_acceptance_items(sid_res, [noise_pending, real_item])
        cp = {
            'checkpoint_id': 'cp_noise_waive_1',
            'kind': 'dynamic',
            'current_role_id': 'lead',
            'current_instruction': '继续收口',
            'hop_count': 0,
            'revision_count': 0,
            'role_calls': {},
            'dynamic_remaining_delegations': [],
        }
        teams.update_team_state(sid_res, status='paused_checkpoint', checkpoint=cp, last_user_prompt='继续收口')
        team_orchestrator.start_team_turn(
            self.board,
            sid_res,
            resume_checkpoint=True,
            expected_checkpoint_id='cp_noise_waive_1',
            worker_executor=lambda role, full_prompt, instruction: ('已完成收口。', sid_res),
        )
        self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid_res)))
        res_items = {item['text']: item for item in teams.list_acceptance_items(sid_res)}
        self.assertEqual(res_items[noise_pending]['status'], 'waived')
        self.assertEqual(res_items[real_item]['status'], 'pending')

    def test_short_choice_approval_turn_marks_verified_items_passed_and_enriches_gate_context(self):
        sid = '89d58c1d-0000-4000-8000-000000000006'
        cfg = self._init_session(sid)
        teams.enable_team_session(sid, cfg, data_dir=self.data)
        turn1_goal = '实现职级路由并必须实测通过'
        seen_gate_calls = []

        def worker(role, full_prompt, instruction):
            rid = role['id']
            if rid == 'coder':
                (self.repo / 'routing.py').write_text('ROUTE = "v1"\n', encoding='utf-8')
                return ('已实现职级路由并通过单元测试。', 'w-coder-choice')
            if rid == 'ops':
                return ('183 tests passed，职级路由实测通过。', 'w-ops-choice')
            if '执行反馈' in instruction:
                return ('已按选项 A 完成职级路由实现与全量实测通过。', sid)
            if '选项 A' in instruction:
                return (
                    '<tower-delegate to="coder">按选项 A 实现职级路由</tower-delegate>\n'
                    '<tower-delegate to="ops">执行职级路由实测验证</tower-delegate>',
                    sid,
                )
            return ('建议如下：\n选项 A：直接实现\n选项 B：延后重构\n请拍板确认。', sid)

        def fake_eval(target, cwd, **kwargs):
            seen_gate_calls.append(kwargs)
            item_key = kwargs['items'][0]['item_key']
            return {
                'verdict': 'PASS',
                'summary': '已核对编码与实测回执，验收项全部通过。',
                'hard_issues': [],
                'item_updates': [{'item_key': item_key, 'status': 'passed', 'evidence': '183 tests passed'}],
            }

        with patch.object(final_gate, 'evaluate', side_effect=fake_eval):
            team_orchestrator.start_team_turn(self.board, sid, prompt=turn1_goal, worker_executor=worker)
            self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))
            self.assertEqual(seen_gate_calls, [])

            team_orchestrator.start_team_turn(self.board, sid, prompt='1. 选项 A 2. 认可', worker_executor=worker)
            self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))

        self.assertEqual(len(seen_gate_calls), 1)
        gate_call = seen_gate_calls[0]
        turn_prompt = gate_call['turn_user_prompt']
        self.assertIn('1. 选项 A 2. 认可', turn_prompt)
        self.assertIn(turn1_goal, turn_prompt)
        self.assertTrue('执行' in turn_prompt or '交付' in turn_prompt)
        self.assertIn(turn1_goal, gate_call['user_goal'])

        gate_entries = [e for e in teams.list_ledger_entries(sid) if e['entry_kind'] == 'gate']
        self.assertEqual(len(gate_entries), 1)
        snippet = gate_entries[0]['meta']['target_goal_snippet']
        self.assertNotEqual(snippet, '1. 选项 A 2. 认可')
        self.assertIn('1. 选项 A 2. 认可', snippet)
        self.assertIn(turn1_goal, snippet)

        items = teams.list_acceptance_items(sid)
        self.assertTrue(items)
        self.assertEqual(items[0]['status'], 'passed')

    def test_e2e_report_fix_and_cli_waiver_pass_without_rework(self):
        for idx, action in enumerate(('needs_report_fix', 'needs_user_waiver')):
            with self.subTest(action=action):
                sid = f'89d58c1d-0000-4000-8000-00000000010{idx}'
                cfg = teams.daily_dev_preset()
                cfg['auto_chain'] = False
                cfg['roles'][0]['harness'] = 'cli' if action == 'needs_user_waiver' else 'app'
                self._init_session(sid, cfg)
                teams.upsert_acceptance_items(sid, ['核心单测必须通过', '如实披露验证范围'])
                lead_calls = {'n': 0}

                def worker(role, full_prompt, instruction):
                    if role['id'] == 'coder':
                        (self.repo / f'nb_{idx}.py').write_text('OK = True\n', encoding='utf-8')
                        return ('已完成修改并跑通全部定向单测（Ran 5 tests OK）。', f'w-coder-nb-{idx}')
                    lead_calls['n'] += 1
                    if lead_calls['n'] == 1:
                        return ('<tower-delegate to="coder" verify="targeted">实现并自测</tower-delegate>', sid)
                    return closing, sid

                def fake_eval(target, cwd, **kwargs):
                    by_text = {it['text']: it['item_key'] for it in kwargs['items']}
                    k_pass = by_text['核心单测必须通过']
                    k_adv = by_text['如实披露验证范围']
                    return {
                        'verdict': 'REJECT',
                        'summary': '终态单测已通过，附带口径或人工前置提醒',
                        'hard_issues': [{
                            'category': 'hidden_failure' if action == 'needs_report_fix' else 'unmet_criterion',
                            'item_key': k_adv,
                            'reason': '回复范围措辞偏宽' if action == 'needs_report_fix' else '需用户真机确认',
                            'action_required': action,
                        }],
                        'item_updates': [
                            {'item_key': k_pass, 'status': 'passed', 'evidence': 'Ran 5 tests OK'},
                            {'item_key': k_adv, 'status': 'failed', 'evidence': '仅非阻塞提醒'},
                        ],
                    }

                closing = (
                    '已完成实现与验证，交付完成。' if action == 'needs_report_fix'
                    else '已完成实现和单测，真机实测仍需用户确认。'
                )
                with patch.object(final_gate, 'evaluate', side_effect=fake_eval) as gate_eval:
                    team_orchestrator.start_team_turn(
                        self.board, sid, prompt='完成功能并跑全量回归', worker_executor=worker,
                    )
                    self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))

                gate_eval.assert_called_once()
                self.assertEqual(lead_calls['n'], 2)
                pub = teams.public_session_info(sid)
                self.assertEqual(pub['status'], 'idle')
                gate_entries = [e for e in teams.list_ledger_entries(sid) if e['entry_kind'] == 'gate']
                self.assertEqual(len(gate_entries), 1)
                self.assertFalse(any(e['meta'].get('kind') == 'waiver_question_guidance'
                                     for e in teams.list_ledger_entries(sid)))
                self.assertEqual(gate_entries[0]['text'], '终验通过 · 附透明提醒')
                meta = gate_entries[0]['meta']
                self.assertEqual(meta['gate_verdict'], 'PASS')
                self.assertEqual(meta['hard_issues'], [])
                self.assertTrue(meta['advisory_only'])
                self.assertEqual(len(meta['advisory_notes']), 1)
                self.assertEqual(meta['advisory_notes'][0]['action_required'], action)
                self.assertEqual(meta['advisory_notes'][0]['item_text'], '如实披露验证范围')
                items_by_text = {it['text']: it['status'] for it in teams.list_acceptance_items(sid)}
                self.assertEqual(items_by_text['核心单测必须通过'], 'passed')
                self.assertEqual(items_by_text['如实披露验证范围'], 'pending')
                self.assertNotIn('failed', items_by_text.values())
                replies = [e['text'] for e in teams.list_ledger_entries(sid) if e['entry_kind'] == 'role_reply' and e['role_id'] == 'lead']
                self.assertEqual(replies[-1], closing)
                transcript_texts = [m['text'] for m in team_orchestrator.read_team_transcript(self.board, sid)['messages']]
                self.assertIn(closing, transcript_texts)

    def _run_waiver_question_turn(self, index, *, host='antigravity', harness='app', answer='', confirmed_when='',
                                  deferred=False, queued=False, workflow='', opts_for_wording=False):
        from tatai.web.handlers import worktree

        sid = f'89d58c1d-0000-4000-8000-0000000002{index:02d}'
        cfg = teams.daily_dev_preset()
        cfg['roles'][0].update(host='codex' if host == 'trae' else host, harness=harness)
        cfg['final_gate']['max_rejections'] = 0
        self._init_session(sid, cfg)
        self.board.sessions[sid]['provider'] = host
        purpose = '请完成真机端到端验证'
        event_id = 'a' * 24
        prompt = f'<larkai-workflow-request>{event_id}_resume_2</larkai-workflow-request>\n{purpose}' if workflow else purpose
        reason = '签名指纹不匹配，需用户提供正式签名包'
        if queued:
            reason = '本机客户端已排队等待活跃会话收尾，安装尚未完成'
        if opts_for_wording:
            reason = '报告措辞是否回改需人工确认'
        original_draft = f'自动化验证已通过，剩余边界是{reason}。'
        prior_receipt = '准备开始验证'
        if workflow == 'submitted_draft':
            original_draft = f'`workflow_result.py {event_id}` 退出码 0，材料已提交。\n{original_draft}'
        elif workflow == 'submitted_closing':
            original_draft = f'材料已提交。本轮结束后系统将更新需求推进文档并处理评论。\n{original_draft}'
        elif workflow == 'delegated_receipt':
            prior_receipt = f'`workflow_result.py {event_id}` 提交成功。'
        elif workflow == 'stale_receipt':
            prior_receipt = f'`workflow_result.py {"b" * 24}` 提交成功。'
        final_draft = '定向单测通过，剩余卡点已记录。'
        lead_instructions = []
        checkpoint = {
            'session_id': sid, 'managed_by_tower': True, 'status': 'active', 'worktree_path': str(self.repo),
            'repo_root': str(self.root / 'other-repo'), 'branch_name': 'tower/test',
            'meta': {'default_target_branch': 'main'},
        } if deferred else None

        def confirm(value):
            self.assertIsNotNone(teams.record_user_question_confirmation(sid, {'卡点处理': value}, provider=host))

        def worker(role, full_prompt, instruction):
            if role['id'] == 'ops':
                return f'构建退出码 0，Ran 5 tests OK。原始真机核查结果：{reason}。', None
            self.assertEqual(role['id'], 'lead')
            lead_instructions.append(instruction)
            if len(lead_instructions) == 1:
                if confirmed_when == 'before_receipt':
                    confirm('已确认第一阶段检查范围')
                return f'{prior_receipt}\n<tower-delegate to="ops" mode="ops">验证并回传证据</tower-delegate>', sid
            if len(lead_instructions) == 2:
                if confirmed_when == 'after_receipt':
                    confirm('暂先记录卡点，稍后处理')
                return original_draft, sid
            if answer:
                confirm(answer)
            return final_draft, sid

        def evaluate(target, cwd, **kwargs):
            return {
                'verdict': 'REJECT', 'summary': reason,
                'hard_issues': [{
                    'category': 'unmet_criterion', 'item_key': '', 'reason': reason,
                    'action_required': 'needs_user_waiver',
                }],
                'item_updates': [],
            }

        options = {'request_id': 'workflow_' + event_id, 'display_text': purpose} if workflow else {}
        execute_role_step = team_orchestrator._execute_role_step

        def execute_fake_step(board, root_sid, team_cfg, role, prompt, **kwargs):
            # A bound workflow uses auto. The fake worker needs the CLI outcome
            # that the real host launcher would report.
            if harness == 'cli' and role['id'] == 'lead':
                kwargs['harness_override'] = harness
            return execute_role_step(board, root_sid, team_cfg, role, prompt, **kwargs)

        with patch.object(final_gate, 'evaluate', side_effect=evaluate) as gate_eval, \
                patch.object(worktree, 'bound_worktree', return_value=checkpoint), \
                patch.object(team_orchestrator, '_execute_role_step', side_effect=execute_fake_step):
            team_orchestrator.start_team_turn(
                self.board, sid, prompt=prompt, worker_executor=worker, harness_override=harness, **options,
            )
            self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))
        state = teams.get_team_session(sid)['state']
        self.assertEqual(state['status'], 'idle')
        self.assertEqual(state['last_turn_outcome'], 'completed')
        entries = teams.list_ledger_entries(sid)
        gates = [entry['meta'] for entry in entries if entry['entry_kind'] == 'gate']
        self.assertEqual(len(gates), gate_eval.call_count)
        self.assertTrue(gates)
        self.assertEqual({(gate['gate_verdict'], gate['round'], gate['advisory_only']) for gate in gates},
                         {('PASS', 1, True)})
        guidance = [e for e in entries if e['meta'].get('kind') == 'waiver_question_guidance']
        closed = [e for e in entries if e['entry_kind'] == 'role_reply' and e['role_id'] == 'lead'
                  and not e['meta'].get('delegated_to')]
        closing_reply, = closed
        self.assertEqual(closing_reply['text'], final_draft if guidance else original_draft)
        if harness == 'cli':
            self.assertEqual(closing_reply['meta']['actual_harness'], harness)
        self.assertEqual(closing_reply['meta']['host'], host)
        return guidance, gates, lead_instructions, entries

    def test_e2e_interactive_waiver_guides_once_in_each_host_with_no_gate_reject(self):
        cases = (
            ('antigravity', 'ask_question', {}),
            ('claude', 'AskUserQuestion', {'answer': '暂先记录卡点，稍后处理'}),
            ('codex', 'request_user_input', {'confirmed_when': 'before_receipt'}),
            ('trae', 'request_user_input', {'workflow': 'before_submission', 'answer': '已处理或授权，继续执行'}),
            ('antigravity', 'ask_question', {'workflow': 'stale_receipt'}),
            ('antigravity', 'ask_question', {'workflow': 'delegated_receipt'}),
        )
        for index, (host, tool, options) in enumerate(cases):
            with self.subTest(host=host, options=options):
                guidance, gates, instructions, entries = self._run_waiver_question_turn(index, host=host, **options)
                self.assertEqual(len(gates), 2)
                self.assertEqual(len(instructions), 3)
                step, = guidance
                self.assertEqual(step['entry_kind'], 'system')
                self.assertEqual(step['meta']['question_tool'], tool)
                self.assertIn(f'`{tool}`', instructions[-1])
                self.assertIn('已处理或授权，继续执行', instructions[-1])
                self.assertIn('暂先记录卡点，稍后处理', instructions[-1])
                self.assertIn('签名指纹不匹配', instructions[-1])
                confirmations = [e for e in entries if e['entry_kind'] == 'user_confirmation' and e['seq'] > step['seq']]
                self.assertEqual(len(confirmations), bool(options.get('answer')))

    def test_e2e_interactive_waiver_skips_guidance_when_not_actionable(self):
        cases = (
            {'confirmed_when': 'after_receipt'},
            {'queued': True},
            {'deferred': True},
            {'opts_for_wording': True},
            {'workflow': 'submitted_draft'},
            {'workflow': 'submitted_closing'},
        )
        for index, options in enumerate(cases, 10):
            with self.subTest(options=options):
                guidance, gates, instructions, _ = self._run_waiver_question_turn(index, **options)
                self.assertEqual(guidance, [])
                self.assertEqual(len(gates), 1)
                self.assertEqual(len(instructions), 2)
                self.assertEqual(gates[0]['eval_snapshot']['worktree_deploy_deferred'], options.get('deferred', False))

    def test_e2e_cli_waiver_guides_claude_once(self):
        for index, host in enumerate(('claude', 'codex', 'antigravity', 'trae'), 20):
            with self.subTest(host=host):
                guidance, gates, instructions, _ = self._run_waiver_question_turn(
                    index, host=host, harness='cli', workflow='before_submission',
                )
                if host == 'claude':
                    step, = guidance
                    self.assertEqual(step['meta']['question_tool'], 'AskUserQuestion')
                    self.assertIn('`AskUserQuestion`', instructions[-1])
                    self.assertEqual(len(gates), 2)
                    self.assertEqual(len(instructions), 3)
                else:
                    self.assertEqual(guidance, [])
                    self.assertEqual(len(gates), 1)
                    self.assertEqual(len(instructions), 2)

    def test_e2e_install_claim_with_only_health_check_requires_execution_receipt(self):
        sid = '89d58c1d-0000-4000-8000-000000000108'
        self._init_session(sid, teams.tiered_dev_preset())
        criterion = '必须完成本机覆盖安装并验证服务'
        teams.upsert_acceptance_items(sid, [criterion])
        item_key = teams.list_acceptance_items(sid)[0]['item_key']
        original_draft = '我已完成本机覆盖安装和服务重启，健康检查通过。'
        health_receipt = '事后复检：curl /health 返回 HTTP 200。'
        install_receipt = '运行 make macos-install，覆盖安装和服务重启完成，命令退出码 0。'
        issue_reason = '本机覆盖安装与重启缺少专职执行回执，健康检查只能证明当前服务可用'
        rework_instructions = []
        drafts = []
        receipts_by_round = []

        def worker(role, full_prompt, instruction):
            if role['id'] == '1-2':
                return health_receipt, None
            if role['id'] == '2-1':
                return install_receipt, None
            self.assertEqual(role['id'], '2-2')
            if '终验门禁驳回单' in instruction:
                rework_instructions.append(instruction)
                return '<tower-delegate to="2-1" mode="ops" effort="high">执行覆盖安装和重启，回传命令及结果</tower-delegate>', None
            if '执行反馈' in instruction:
                if rework_instructions:
                    return '已核对专职执行者的安装、重启回执及健康检查。', None
                return original_draft, None
            return '<tower-delegate to="1-2" mode="ops">仅复检安装后的服务健康状态</tower-delegate>', None

        def evaluate(target, cwd, **kwargs):
            drafts.append(kwargs['draft'])
            receipts_by_round.append([(r['role'], r['reply']) for r in kwargs['receipts']])
            if len(drafts) == 1:
                return {
                    'verdict': 'REJECT',
                    'summary': issue_reason,
                    'hard_issues': [{
                        'category': 'unmet_criterion', 'item_key': item_key,
                        'reason': issue_reason, 'action_required': 'needs_execution',
                    }],
                    'item_updates': [],
                }
            return {
                'verdict': 'PASS', 'summary': '安装、重启和健康检查的证据齐全', 'hard_issues': [],
                'item_updates': [{'item_key': item_key, 'status': 'passed', 'evidence': install_receipt}],
            }

        with patch.object(final_gate, 'evaluate', side_effect=evaluate):
            team_orchestrator.start_team_turn(self.board, sid, prompt=criterion, worker_executor=worker)
            self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))

        self.assertEqual(drafts, [original_draft, '已核对专职执行者的安装、重启回执及健康检查。'])
        self.assertEqual(receipts_by_round, [
            [('1-2', health_receipt)],
            [('1-2', health_receipt), ('2-1', install_receipt)],
        ])
        self.assertEqual(len(rework_instructions), 1)
        self.assertIn(issue_reason, rework_instructions[0])
        self.assertIn('必须真实返修或补测并取得新回执', rework_instructions[0])
        gates = [e for e in teams.list_ledger_entries(sid) if e['entry_kind'] == 'gate']
        self.assertEqual([e['meta']['gate_verdict'] for e in gates], ['REJECT', 'PASS'])
        self.assertEqual(gates[0]['text'], '终验门禁拦截打回')
        issue, = gates[0]['meta']['hard_issues']
        self.assertEqual((issue['category'], issue['action_required']), ('unmet_criterion', 'needs_execution'))
        self.assertFalse(gates[0]['meta'].get('advisory_only'))
        self.assertEqual(teams.list_acceptance_items(sid)[0]['status'], 'passed')

    def test_e2e_install_claim_without_acceptance_items_forces_full_gate(self):
        draft = '我已完成本机覆盖安装和服务重启。'
        health_receipt = '事后复检：curl /health 返回 HTTP 200。'
        install_receipt = '执行 make macos-install，覆盖安装和服务重启完成，退出码 0。'
        final_draft = '已核对专职执行者回传的执行结果。'
        issue_reason = '本机安装与重启缺少专职执行回执'
        issue = {
            'category': 'unmet_criterion', 'item_key': '', 'reason': issue_reason,
            'action_required': 'needs_execution',
        }
        for idx, check_health in enumerate((False, True)):
            with self.subTest(check_health=check_health):
                sid = f'89d58c1d-0000-4000-8000-00000000012{idx}'
                self._init_session(sid, teams.tiered_dev_preset())
                self.assertEqual(teams.list_acceptance_items(sid), [])
                rework_instructions, gate_targets, gate_evidence = [], [], []

                def worker(role, full_prompt, instruction):
                    if role['id'] == '1-2':
                        return health_receipt, None
                    if role['id'] == '2-1':
                        return install_receipt, None
                    if '终验门禁驳回单' in instruction:
                        rework_instructions.append(instruction)
                        return '<tower-delegate to="2-1" mode="ops" effort="high">补做覆盖安装与重启并回传原始回执</tower-delegate>', None
                    if '执行反馈' in instruction:
                        return (final_draft if rework_instructions else draft), None
                    if check_health:
                        return '<tower-delegate to="1-2" mode="ops">仅复检服务健康状态</tower-delegate>', None
                    return draft, None

                def gate_command(target, cwd, temp, prompt):
                    gate_targets.append(target)
                    return ['mock-gate'], prompt, None

                def gate_process(command, *, cwd, env, prompt, timeout, stop_event):
                    evidence = json.loads(prompt.split('\n\n', 1)[1])
                    gate_evidence.append(evidence)
                    has_install_receipt = any(
                        receipt['reply'] == install_receipt for receipt in evidence['original_role_receipts']
                    )
                    return json.dumps({'structured_output': {
                        'verdict': 'PASS' if has_install_receipt else 'REJECT',
                        'summary': '执行回执齐全' if has_install_receipt else issue_reason,
                        'hard_issues': [] if has_install_receipt else [issue],
                        'item_updates': [],
                    }})

                with (
                    patch.object(final_gate, '_gate_command', side_effect=gate_command),
                    patch.object(final_gate, '_run_process', side_effect=gate_process),
                ):
                    team_orchestrator.start_team_turn(
                        self.board, sid, prompt='核对当前结果', worker_executor=worker,
                    )
                    self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))

                self.assertEqual([target['gate_tier'] for target in gate_targets], ['full', 'full'])
                self.assertEqual([evidence['acceptance_items'] for evidence in gate_evidence], [[], []])
                self.assertEqual([evidence['coordinator_draft'] for evidence in gate_evidence], [draft, final_draft])
                expected_receipts = [('1-2', health_receipt)] if check_health else []
                self.assertEqual([
                    [(receipt['role'], receipt['reply']) for receipt in evidence['original_role_receipts']]
                    for evidence in gate_evidence
                ], [expected_receipts, [*expected_receipts, ('2-1', install_receipt)]])
                rework_instruction, = rework_instructions
                self.assertIn(issue_reason, rework_instruction)
                self.assertIn('必须真实返修或补测并取得新回执', rework_instruction)
                gates = [e['meta'] for e in teams.list_ledger_entries(sid) if e['entry_kind'] == 'gate']
                self.assertEqual([gate['gate_verdict'] for gate in gates], ['REJECT', 'PASS'])
                self.assertEqual(gates[0]['hard_issues'][0]['action_required'], 'needs_execution')

    def test_e2e_mixed_blocking_and_advisory_triggers_rework_only_for_blocking(self):
        sid = '89d58c1d-0000-4000-8000-000000000105'
        self._init_session(sid)
        teams.upsert_acceptance_items(sid, ['必须完成导出接口', '说明覆盖边界'])
        seen_rework_instructions = []
        round_calls = {'n': 0}

        def worker(role, full_prompt, instruction):
            if role['id'] == 'coder':
                (self.repo / 'export_api.py').write_text(f'REV = {round_calls["n"]}\n', encoding='utf-8')
                return ('已补充导出接口并跑通单测。', f'w-coder-mix-{round_calls["n"]}')
            if '终验门禁驳回单' in instruction:
                seen_rework_instructions.append(instruction)
                return ('<tower-delegate to="coder" verify="targeted">补全导出接口</tower-delegate>', sid)
            if '执行反馈' in instruction:
                return ('已完成导出接口与边界说明，交付完成。', sid)
            return ('<tower-delegate to="coder" verify="targeted">初版实现</tower-delegate>', sid)

        def fake_eval(target, cwd, **kwargs):
            round_calls['n'] += 1
            by_text = {it['text']: it['item_key'] for it in kwargs['items']}
            if round_calls['n'] == 1:
                return {
                    'verdict': 'REJECT',
                    'summary': '导出接口尚未实现，另附边界措辞提醒',
                    'hard_issues': [
                        {
                            'category': 'unmet_criterion',
                            'item_key': by_text['必须完成导出接口'],
                            'reason': '缺少导出接口实现',
                            'action_required': 'needs_execution',
                        },
                        {
                            'category': 'hidden_failure',
                            'item_key': by_text['说明覆盖边界'],
                            'reason': '边界说明略简',
                            'action_required': 'needs_report_fix',
                        },
                    ],
                    'item_updates': [],
                }
            return {
                'verdict': 'PASS',
                'summary': '全部验收项已通过',
                'hard_issues': [],
                'item_updates': [
                    {'item_key': by_text['必须完成导出接口'], 'status': 'passed', 'evidence': '已补全并测试通过'},
                    {'item_key': by_text['说明覆盖边界'], 'status': 'passed', 'evidence': '已说明'},
                ],
            }

        with patch.object(final_gate, 'evaluate', side_effect=fake_eval):
            team_orchestrator.start_team_turn(
                self.board, sid, prompt='实现导出接口并跑全量回归', worker_executor=worker,
            )
            self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))

        self.assertEqual(round_calls['n'], 2)
        self.assertEqual(len(seen_rework_instructions), 1)
        self.assertIn('缺少导出接口实现', seen_rework_instructions[0])
        self.assertNotIn('边界说明略简', seen_rework_instructions[0])
        gate_entries = [e for e in teams.list_ledger_entries(sid) if e['entry_kind'] == 'gate']
        self.assertEqual([e['meta']['gate_verdict'] for e in gate_entries], ['REJECT', 'PASS'])
        r1 = gate_entries[0]['meta']
        self.assertEqual([i['action_required'] for i in r1['hard_issues']], ['needs_execution'])
        self.assertEqual(r1['hard_issues'][0]['item_text'], '必须完成导出接口')
        self.assertEqual([i['action_required'] for i in r1['advisory_notes']], ['needs_report_fix'])
        self.assertEqual(r1['advisory_notes'][0]['item_text'], '说明覆盖边界')
        self.assertNotIn('advisory_only', r1)

    def test_e2e_final_gate_counts_parallel_read_only_reviews_from_the_first_line_role(self):
        for passing_round in (2, 3):
            with self.subTest(passing_round=passing_round):
                sid = f'89d58c1d-0000-4000-8000-00000000011{passing_round}'
                cfg_par = teams.tiered_dev_preset()
                cfg_par['auto_chain'] = False
                self._init_session(sid, cfg_par)
                criterion = '必须完成核心与入口的独立审查'
                teams.upsert_acceptance_items(sid, [criterion])
                gate_calls = []

                def worker(role, full_prompt, instruction):
                    if role['id'] == '2-1':
                        (self.repo / 'app.py').write_text(f'VAL = {passing_round}\n', encoding='utf-8')
                        return '已完成实现。', None
                    if role.get('action_mode') == 'review':
                        return (f'{instruction}，Ran 2 tests OK。'
                                '<tower-verdict status="PASS">独立复核通过</tower-verdict>'), None
                    if '终验门禁驳回单' in instruction:
                        round_number = len(gate_calls) + 1
                        return (
                            f'<tower-delegate to="2-2" mode="review" slice="核心">第 {round_number} 轮核心审查</tower-delegate>'
                            f'<tower-delegate to="2-2" mode="review" slice="入口">第 {round_number} 轮入口审查</tower-delegate>', None,
                        )
                    if '执行反馈' in instruction or '结单前审查拦截' in instruction:
                        return '已核对结果，交付完成。', None
                    return '<tower-delegate to="2-1" mode="code">实现变更</tower-delegate>', None

                def evaluate(target, cwd, **kwargs):
                    gate_calls.append(kwargs['receipts'])
                    key = next(item['item_key'] for item in kwargs['items'] if item['text'] == criterion)
                    if len(gate_calls) == passing_round:
                        return {
                            'verdict': 'PASS', 'summary': '独立审查通过', 'hard_issues': [],
                            'item_updates': [{'item_key': key, 'status': 'passed', 'evidence': '双路审查回执齐全'}],
                        }
                    return {
                        'verdict': 'REJECT', 'summary': '需要补充独立审查', 'item_updates': [],
                        'hard_issues': [{
                            'category': 'unmet_criterion', 'item_key': key, 'reason': '独立审查证据不足',
                            'action_required': 'needs_execution',
                        }],
                    }

                with patch.object(final_gate, 'evaluate', side_effect=evaluate):
                    team_orchestrator.start_team_turn(
                        self.board, sid, prompt='完成修改并核验交付', worker_executor=worker,
                    )
                    self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))

                entries = teams.list_ledger_entries(sid)
                gates = [entry for entry in entries if entry['entry_kind'] == 'gate']
                self.assertEqual(len(gate_calls), passing_round)
                self.assertEqual([e['meta']['gate_verdict'] for e in gates], ['REJECT'] * (passing_round - 1) + ['PASS'])
                self.assertTrue(all(not e['meta'].get('stagnation_stop_loss') for e in gates))
                self.assertEqual([receipt['role'] for receipt in gate_calls[0]], ['2-1'])
                reviews = [e for e in entries if e['entry_kind'] == 'role_reply' and e['meta'].get('action_mode') == 'review']
                for index in range(1, passing_round):
                    with self.subTest(round_number=index + 1):
                        new_reviews = [e for e in reviews if gates[index - 1]['seq'] < e['seq'] < gates[index]['seq']]
                        self.assertEqual({e['meta']['slot_id'] for e in new_reviews}, {'2-2#1', '2-2#2'})
                        self.assertEqual([e['meta']['permission_mode'] for e in new_reviews], ['read_only', 'read_only'])
                        self.assertEqual([e['meta']['verdict'] for e in new_reviews], ['PASS', 'PASS'])
                        self.assertEqual([e['meta']['changed_files'] for e in new_reviews], [[], []])
                        new_receipts = [r for r in gate_calls[index] if r['seq'] > gates[index - 1]['seq']]
                        self.assertEqual([r['reply'] for r in new_receipts], [e['text'] for e in new_reviews])
                        self.assertTrue(all('Ran 2 tests OK' in r['reply'] for r in new_receipts))
                item = next(it for it in teams.list_acceptance_items(sid) if it['text'] == criterion)
                self.assertEqual(item['status'], 'passed')

    def test_e2e_escalation_without_rework_cannot_bypass_stagnation_stop_loss(self):
        for second_verdict in ('PASS', 'REJECT'):
            with self.subTest(second_verdict=second_verdict):
                sid = f'89d58c1d-0000-4000-8000-00000000012{int(second_verdict == "PASS")}'
                cfg_esc = teams.tiered_dev_preset()
                cfg_esc['auto_chain'] = False
                self._init_session(sid, cfg_esc)
                criterion = '必须补齐接口的独立审查'
                teams.upsert_acceptance_items(sid, [criterion])
                calls = []
                second_summary = '初版修改已完成，独立审查待安排。'

                def worker(role, full_prompt, instruction):
                    calls.append(role['id'])
                    if role['id'] == '2-1':
                        (self.repo / f'api_{second_verdict.lower()}.py').write_text('READY = True\n')
                        return '已完成初版修改。', None
                    if role['id'] == '3-1':
                        return second_summary, None
                    if '终验门禁驳回单' in instruction:
                        return '<tower-delegate to="3-1" escalate="true">请接管复核</tower-delegate>', None
                    if '执行反馈' in instruction or '结单前审查拦截' in instruction:
                        return '初版已交付。', None
                    return '<tower-delegate to="2-1" mode="code">实现初版接口</tower-delegate>', None

                item_key = teams.list_acceptance_items(sid)[0]['item_key']
                rejection = {
                    'verdict': 'REJECT', 'summary': '独立审查证据不足', 'item_updates': [],
                    'hard_issues': [{
                        'category': 'unmet_criterion', 'item_key': item_key, 'reason': '缺少独立审查',
                        'action_required': 'needs_execution',
                    }],
                }
                second_audit = rejection if second_verdict == 'REJECT' else {
                    'verdict': 'PASS', 'summary': '核对通过', 'hard_issues': [],
                    'item_updates': [{'item_key': item_key, 'status': 'passed', 'evidence': '模型已放行'}],
                }
                with patch.object(final_gate, 'evaluate', side_effect=[rejection, second_audit]) as evaluate:
                    team_orchestrator.start_team_turn(
                        self.board, sid, prompt='实现接口并核验交付', worker_executor=worker,
                    )
                    self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))

                self.assertEqual(calls, ['2-2', '2-1', '2-2', '2-2', '2-2', '3-1'])
                self.assertEqual(evaluate.call_count, 2)
                entries = teams.list_ledger_entries(sid)
                worker_reply, = [e for e in entries if e['entry_kind'] == 'role_reply' and e['role_id'] == '2-1']
                for call in evaluate.call_args_list:
                    self.assertEqual([r['seq'] for r in call.kwargs['receipts']], [worker_reply['seq']])
                gates = [e['meta'] for e in entries if e['entry_kind'] == 'gate']
                self.assertEqual([g['gate_verdict'] for g in gates], ['REJECT', 'FUSE_WARNING'])
                self.assertTrue(gates[1]['stagnation_stop_loss'])
                if second_verdict == 'PASS':
                    self.assertEqual(gates[1]['summary'], '上一轮要求返修或补测，仍缺少新的执行回执。')
                self.assertEqual(teams.list_acceptance_items(sid)[0]['status'], 'failed')
                self.assertEqual((entries[-1]['role_id'], entries[-1]['text']), ('3-1', second_summary))

    def test_e2e_final_gate_keeps_normal_single_self_delegation_receipts(self):
        for coordinator, config in (('3-1', teams.tiered_dev_preset()), ('lead', teams.daily_dev_preset())):
            with self.subTest(coordinator=coordinator):
                sid = f'89d58c1d-0000-4000-8000-00000000013{int(coordinator == "lead")}'
                self._init_session(sid, config)
                child_brief = '执行接口定向单测并回传日志'
                child_reply = '实测通过，Ran 2 tests OK。'

                def worker(role, full_prompt, instruction):
                    self.assertEqual(role['id'], coordinator)
                    if instruction == child_brief:
                        (self.repo / f'api_{coordinator}.py').write_text('READY = True\n')
                        return child_reply, None
                    if '执行反馈' in instruction:
                        return '已核对定向单测，交付完成。', None
                    return f'<tower-delegate to="{coordinator}">{child_brief}</tower-delegate>', None

                teams.upsert_acceptance_items(sid, ['必须完成接口定向单测'])
                with patch.object(final_gate, 'evaluate', return_value={
                    'verdict': 'PASS', 'summary': '实测证据齐全', 'hard_issues': [], 'item_updates': [],
                }) as evaluate:
                    team_orchestrator.start_team_turn(
                        self.board, sid, prompt=f'@{coordinator} 核验接口并结单', worker_executor=worker,
                    )
                    self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))

                evaluate.assert_called_once()
                receipts = evaluate.call_args.kwargs['receipts']
                self.assertEqual([(r['role'], r['reply']) for r in receipts], [(coordinator, child_reply)])
                replies = [e for e in teams.list_ledger_entries(sid) if e['entry_kind'] == 'role_reply']
                self.assertEqual([e['meta']['is_coordinator'] for e in replies], [True, False, True])
                self.assertNotIn('action_mode', replies[1]['meta'])
                self.assertNotIn('slot_id', replies[1]['meta'])

    def test_e2e_stagnation_stop_loss_halts_on_round_2_and_preserves_active_rework(self):
        # 1) Round 1 REJECT -> Round 2 coordinator makes NO worker call & NO file change -> FUSE_WARNING on Round 2!
        sid_stop = '89d58c1d-0000-4000-8000-000000000106'
        cfg = self._init_session(sid_stop)
        cfg['final_gate']['max_rejections'] = 2
        teams.enable_team_session(sid_stop, cfg, data_dir=self.data)
        teams.upsert_acceptance_items(sid_stop, ['必须完成真机实测'])
        eval_calls_stop = {'n': 0}

        def worker_stagnant(role, full_prompt, instruction):
            if role['id'] == 'coder':
                (self.repo / 'stagnant.py').write_text('X = 1\n', encoding='utf-8')
                return ('已写入 stagnant.py', 'w-coder-stag')
            if '终验门禁驳回单' in instruction:
                # Coordinator does NOT delegate and does NOT modify files -> no progress!
                return ('受环境限制未继续执行，请确认。', sid_stop)
            if '执行反馈' in instruction:
                return ('已完成初版修改，交付完成。', sid_stop)
            return ('<tower-delegate to="coder" verify="targeted">修改 stagnant.py</tower-delegate>', sid_stop)

        def fake_eval_stop(target, cwd, **kwargs):
            eval_calls_stop['n'] += 1
            key = kwargs['items'][0]['item_key']
            return {
                'verdict': 'REJECT',
                'summary': '仍缺少真机实测证据',
                'hard_issues': [{
                    'category': 'unmet_criterion',
                    'item_key': key,
                    'reason': '缺少真机实测',
                    'action_required': 'needs_execution',
                }],
                'item_updates': [{'item_key': key, 'status': 'failed', 'evidence': '未实测'}],
            }

        with patch.object(final_gate, 'evaluate', side_effect=fake_eval_stop):
            team_orchestrator.start_team_turn(
                self.board, sid_stop, prompt='修改 stagnant.py 并跑全量回归', worker_executor=worker_stagnant,
            )
            self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid_stop)))

        self.assertEqual(eval_calls_stop['n'], 2)
        pub = teams.public_session_info(sid_stop)
        self.assertEqual(pub['status'], 'idle')
        gate_entries = [e for e in teams.list_ledger_entries(sid_stop) if e['entry_kind'] == 'gate']
        self.assertEqual([e['meta']['gate_verdict'] for e in gate_entries], ['REJECT', 'FUSE_WARNING'])
        r2_meta = gate_entries[1]['meta']
        self.assertTrue(r2_meta.get('stagnation_stop_loss'))
        self.assertEqual(
            r2_meta['next_step_hint'],
            '上一轮要求补做或实测后未产生新的代码或执行进展（可能受环境或前置条件限制），已提前终止重复打回并交由你拍板。',
        )

        # 2) Positive control: if Round 2 DOES execute a worker, max_rejections=2 still allows Round 3 recovery
        sid_ok = '89d58c1d-0000-4000-8000-000000000107'
        cfg_ok = self._init_session(sid_ok)
        cfg_ok['auto_chain'] = False
        cfg_ok['max_hops'] = 4
        cfg_ok['final_gate']['max_rejections'] = 2
        teams.enable_team_session(sid_ok, cfg_ok, data_dir=self.data)
        teams.upsert_acceptance_items(sid_ok, ['必须完成真机实测'])
        eval_calls_ok = {'n': 0}

        def worker_progress(role, full_prompt, instruction):
            if role['id'] == 'coder':
                (self.repo / 'progress.py').write_text(f'STEP = {eval_calls_ok["n"]}\n', encoding='utf-8')
                return (f'执行第 {eval_calls_ok["n"]} 轮修复并测试通过', f'w-coder-prog-{eval_calls_ok["n"]}')
            if '终验门禁驳回单' in instruction:
                return ('<tower-delegate to="coder" verify="targeted">继续补测</tower-delegate>', sid_ok)
            if '执行反馈' in instruction:
                return ('已完成补测，交付完成。', sid_ok)
            return ('<tower-delegate to="coder" verify="targeted">初版修复</tower-delegate>', sid_ok)

        def fake_eval_progress(target, cwd, **kwargs):
            eval_calls_ok['n'] += 1
            key = kwargs['items'][0]['item_key']
            if eval_calls_ok['n'] < 3:
                return {
                    'verdict': 'REJECT',
                    'summary': f'第 {eval_calls_ok["n"]} 轮仍缺证据',
                    'hard_issues': [{
                        'category': 'unmet_criterion',
                        'item_key': key,
                        'reason': '仍缺证据',
                        'action_required': 'needs_execution',
                    }],
                    'item_updates': [],
                }
            return {
                'verdict': 'PASS',
                'summary': '第 3 轮验证通过',
                'hard_issues': [],
                'item_updates': [{'item_key': key, 'status': 'passed', 'evidence': '第 3 轮实测通过'}],
            }

        with patch.object(final_gate, 'evaluate', side_effect=fake_eval_progress):
            team_orchestrator.start_team_turn(
                self.board, sid_ok, prompt='修复 progress.py 并跑全量回归', worker_executor=worker_progress,
            )
            self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid_ok)))

        self.assertEqual(eval_calls_ok['n'], 3)
        gate_entries_ok = [e for e in teams.list_ledger_entries(sid_ok) if e['entry_kind'] == 'gate']
        self.assertEqual([e['meta']['gate_verdict'] for e in gate_entries_ok], ['REJECT', 'REJECT', 'PASS'])
        self.assertFalse(any(e['meta'].get('stagnation_stop_loss') for e in gate_entries_ok))

    def test_audit_closing_reply_terminal_wave_downgrades_to_light_and_blocks_on_stale_or_post_failure(self):
        cfg = teams.tiered_dev_preset()
        lead_role = next(r for r in teams.active_roles(cfg) if r['id'] == cfg['coordinator_role'])

        # 1) Wave 1 REVISE -> Wave 2 fix + PASS + passing verification => downgrades to 'light'
        sid_ok = '89d58c1d-0000-4000-8000-000000000201'
        self._init_session(sid_ok, cfg)
        turn_seq = teams.append_ledger_entry(sid_ok, 'user', '修复并验证核心模块')
        teams.append_ledger_entry(
            sid_ok, 'role_reply', '初版修改，1 failed', role_id='2-1',
            meta={'action_mode': 'code', 'permission_mode': 'write', 'changed_files': ['mod0.py']},
        )
        teams.append_ledger_entry(
            sid_ok, 'role_reply', '初版存在边界问题 <tower-verdict status="REVISE">REVISE</tower-verdict>', role_id='2-2',
            meta={'action_mode': 'review', 'permission_mode': 'read_only', 'verdict': 'REVISE'},
        )
        teams.append_ledger_entry(
            sid_ok, 'role_reply', '已修复边界问题', role_id='2-1',
            meta={'action_mode': 'code', 'permission_mode': 'write', 'changed_files': ['mod0.py']},
        )
        teams.append_ledger_entry(
            sid_ok, 'role_reply', '独立复核通过 <tower-verdict status="PASS">PASS</tower-verdict>', role_id='2-2',
            meta={'action_mode': 'review', 'permission_mode': 'read_only', 'verdict': 'PASS'},
        )
        teams.append_ledger_entry(
            sid_ok, 'role_reply', 'Ran 10 tests in 0.08s OK', role_id='1-2',
            meta={'action_mode': 'verify', 'permission_mode': 'standard'},
        )
        # 1a) B-tier (6 files, 220 lines): Wave 1 REVISE -> Wave 2 fix + cross-family PASS + passing verification => B-tier bypass skips AI gate
        res_b = {'clean_reply': '已完成修复并全部通过验证。', 'changed_files': [], 'reply_meta': {'host': 'codex'}}
        with patch.object(team_orchestrator, '_measure_turn_change_scope', return_value=(6, 220)), \
             patch.object(team_orchestrator, '_snapshot_workspace_files', return_value={}), \
             patch.object(final_gate, 'evaluate') as gate_eval_b:
            meta_b = team_orchestrator._audit_closing_reply(
                self.board, sid_ok, cfg, lead_role, res_b,
                cfg['final_gate'], str(self.repo),
                user_goal='修复并验证核心模块', turn_user_text='修复并验证核心模块',
                turn_start_seq=turn_seq, initial_workspace={}, round_number=1, stop_event=None,
            )
        self.assertIsNone(meta_b)
        gate_eval_b.assert_not_called()
        self.assertEqual(res_b['reply_meta'].get('final_gate_skip_reason'), 'fast_track_b_tier_verified')

        # 1b) C-tier (12 files, 600 lines): Wave 1 REVISE -> Wave 2 fix + PASS + passing verification => downgrades to 'light'
        with patch.object(team_orchestrator, '_measure_turn_change_scope', return_value=(12, 600)), \
             patch.object(team_orchestrator, '_snapshot_workspace_files', return_value={}), \
             patch.object(final_gate, 'evaluate', return_value={
                 'verdict': 'PASS', 'summary': '已验证通过', 'hard_issues': [], 'item_updates': [],
             }):
            meta_ok = team_orchestrator._audit_closing_reply(
                self.board, sid_ok, cfg, lead_role,
                {'clean_reply': '已完成修复并全部通过验证。', 'changed_files': [], 'reply_meta': {'host': 'codex'}},
                cfg['final_gate'], str(self.repo),
                user_goal='修复并验证核心模块', turn_user_text='修复并验证核心模块',
                turn_start_seq=turn_seq, initial_workspace={}, round_number=1, stop_event=None,
            )
        self.assertIsNotNone(meta_ok)
        self.assertEqual(meta_ok['gate_tier'], 'light')

        # 2) Pre-fix passing test without post-fix re-test => stays 'full'
        sid_prefixed = '89d58c1d-0000-4000-8000-000000000202'
        self._init_session(sid_prefixed, cfg)
        turn_seq_pre = teams.append_ledger_entry(sid_prefixed, 'user', '修复并验证核心模块')
        teams.append_ledger_entry(
            sid_prefixed, 'role_reply', '改前测试 Ran 10 tests in 0.08s OK', role_id='1-2',
            meta={'action_mode': 'verify', 'permission_mode': 'standard'},
        )
        teams.append_ledger_entry(
            sid_prefixed, 'role_reply', '已修改 mod0.py', role_id='2-1',
            meta={'action_mode': 'code', 'permission_mode': 'write', 'changed_files': ['mod0.py']},
        )
        teams.append_ledger_entry(
            sid_prefixed, 'role_reply', '复核通过 <tower-verdict status="PASS">PASS</tower-verdict>', role_id='2-2',
            meta={'action_mode': 'review', 'permission_mode': 'read_only', 'verdict': 'PASS'},
        )
        with patch.object(team_orchestrator, '_measure_turn_change_scope', return_value=(6, 220)), \
             patch.object(team_orchestrator, '_snapshot_workspace_files', return_value={}), \
             patch.object(final_gate, 'evaluate', return_value={
                 'verdict': 'PASS', 'summary': '放行', 'hard_issues': [], 'item_updates': [],
             }):
            meta_pre = team_orchestrator._audit_closing_reply(
                self.board, sid_prefixed, cfg, lead_role,
                {'clean_reply': '已完成修改。', 'changed_files': [], 'reply_meta': {'host': 'codex'}},
                cfg['final_gate'], str(self.repo),
                user_goal='修复并验证核心模块', turn_user_text='修复并验证核心模块',
                turn_start_seq=turn_seq_pre, initial_workspace={}, round_number=1, stop_event=None,
            )
        self.assertIsNotNone(meta_pre)
        self.assertEqual(meta_pre['gate_tier'], 'full')

    def test_audit_closing_reply_persists_fail_up_diagnostics_and_eval_snapshot(self):
        from tatai.web.handlers import worktree

        cfg = teams.tiered_dev_preset()
        lead = next(role for role in teams.active_roles(cfg) if role['id'] == cfg['coordinator_role'])
        goal = '修复登录'
        cases = (
            ('2 skipped: 移动端用例未实测', '已完成修改。', 'fail_up_skip_or_warning'),
            ('事后复检 /health 返回 HTTP 200', '已完成上线部署。', 'fail_up_unbacked_heavy_claim'),
            ('专职回执：云端部署成功，退出码 0', '已完成修改。', 'fail_up_heavy_delivery'),
        )
        for index, (receipt, closing, reason) in enumerate(cases):
            with self.subTest(reason=reason):
                sid = f'89d58c1d-0000-4000-8000-00000000028{index}'
                self._init_session(sid, cfg)
                start_seq = teams.append_ledger_entry(sid, 'user', goal)
                teams.append_ledger_entry(
                    sid, 'role_reply', receipt, role_id='1-2',
                    meta={'action_mode': 'ops', 'permission_mode': 'standard', 'changed_files': ['mod0.py']},
                )
                draft = f'原稿开头。{closing}' + '详情' * 700 + '原稿结尾。'
                checkout = {
                    'managed_by_tower': True, 'worktree_path': str(self.repo),
                    'repo_root': str(self.root / 'fictional-main'), 'branch_name': 'tower/test',
                    'meta': {'default_target_branch': 'main'},
                }

                def command(target, cwd, temp, prompt):
                    return ['cli'], prompt, None

                def process(command, *, cwd, env, prompt, timeout, stop_event):
                    self.assertEqual(timeout, final_gate.FULL_GATE_TIMEOUT)
                    raise final_gate.GateProcessError('退出码 1', stderr_tail='终验诊断')

                with patch.object(worktree, 'bound_worktree', return_value=checkout), \
                        patch.object(team_orchestrator, '_measure_turn_change_scope', return_value=(1, 3)), \
                        patch.object(final_gate, '_gate_command', side_effect=command), \
                        patch.object(final_gate, '_run_process', side_effect=process), \
                        patch.object(final_gate, 'evaluate', wraps=final_gate.evaluate) as evaluate:
                    audit = team_orchestrator._audit_closing_reply(
                        self.board, sid, cfg, lead, {'clean_reply': draft, 'reply_meta': {'host': 'antigravity'}},
                        cfg['final_gate'], str(self.repo), user_goal=goal, turn_user_text=goal,
                        turn_start_seq=start_seq, initial_workspace={}, round_number=1, stop_event=None,
                    )

                self.assertEqual(evaluate.call_args.kwargs['gate_tier'], 'full')
                self.assertEqual(evaluate.call_args.kwargs['coordinator_host'], 'antigravity')
                self.assertNotIn('timeout', evaluate.call_args.kwargs)
                state = teams.get_team_session(sid)['state']['final_gate_state']
                ledger, = [entry['meta'] for entry in teams.list_ledger_entries(sid) if entry['entry_kind'] == 'gate']
                for persisted in (audit, state, ledger):
                    self.assertEqual(persisted['gate_verdict'], 'ERROR')
                    self.assertEqual(persisted['tier_reason'], reason)
                    self.assertIsInstance(persisted['duration_ms'], int)
                    self.assertIn('worktree_deferred', persisted['active_rule_packs'])
                    self.assertIn('终验诊断', persisted['error_detail_tail'])
                    self.assertEqual(persisted['attempt_count'], 1)
                    self.assertFalse(persisted['timed_out'])
                    snapshot = persisted['eval_snapshot']
                    self.assertEqual(len(snapshot['draft_excerpt']), 1200)
                    self.assertTrue(snapshot['draft_excerpt'].startswith('原稿开头。'))
                    self.assertTrue(snapshot['draft_excerpt'].endswith('原稿结尾。'))
                    self.assertEqual(snapshot['receipt_count'], 1)
                    self.assertEqual(snapshot['changed_file_count'], 1)
                    self.assertTrue(snapshot['worktree_deploy_deferred'])

    def test_audit_closing_reply_cross_turn_acceptance_isolation(self):
        cfg = teams.tiered_dev_preset()
        lead_role = next(r for r in teams.active_roles(cfg) if r['id'] == cfg['coordinator_role'])

        # Closed turn (GATE PASS or ACCEPTED) leaves behind 3 pending required items
        for closed_verdict in ('PASS', 'ACCEPTED'):
            with self.subTest(closed_verdict=closed_verdict):
                sid = f'89d58c1d-0000-4000-8000-00000000030{int(closed_verdict == "ACCEPTED")}'
                self._init_session(sid, cfg)
                t1_seq = teams.append_ledger_entry(sid, 'user', '第一轮大需求')
                teams.upsert_acceptance_items(
                    sid,
                    ['历史需求1', '历史需求2', '历史需求3'],
                    turn_start_seq=t1_seq,
                )
                teams.append_ledger_entry(
                    sid, 'gate', '门禁结单',
                    meta={'gate_verdict': closed_verdict, 'round': 1},
                )

                # New substantive turn with clean review + passing verification downgrades to 'light'
                # (old pending items are isolated and do NOT push unmet_required > 2!)
                t2_seq = teams.append_ledger_entry(sid, 'user', '修复第二轮小问题并验证')
                teams.append_ledger_entry(
                    sid, 'role_reply', '已修复第二轮小问题', role_id='2-1',
                    meta={'action_mode': 'code', 'permission_mode': 'write', 'changed_files': ['mod0.py']},
                )
                teams.append_ledger_entry(
                    sid, 'role_reply', '复核通过 <tower-verdict status="PASS">PASS</tower-verdict>', role_id='2-2',
                    meta={'action_mode': 'review', 'permission_mode': 'read_only', 'verdict': 'PASS'},
                )
                teams.append_ledger_entry(
                    sid, 'role_reply', 'Ran 5 tests in 0.05s OK', role_id='1-2',
                    meta={'action_mode': 'verify', 'permission_mode': 'standard'},
                )
                # New substantive turn with clean cross-family review + passing verification:
                # B-tier scope (6, 220) bypasses AI gate because old pending items are isolated;
                # C-tier scope (12, 600) downgrades to 'light' and receives empty items (zero leaked old items).
                res_b2 = {'clean_reply': '第二轮问题已修复并验证。', 'changed_files': [], 'reply_meta': {'host': 'codex'}}
                with patch.object(team_orchestrator, '_measure_turn_change_scope', return_value=(6, 220)), \
                     patch.object(team_orchestrator, '_snapshot_workspace_files', return_value={}), \
                     patch.object(final_gate, 'evaluate') as gate_eval_b2:
                    meta_b2 = team_orchestrator._audit_closing_reply(
                        self.board, sid, cfg, lead_role, res_b2,
                        cfg['final_gate'], str(self.repo),
                        user_goal='修复第二轮小问题并验证', turn_user_text='修复第二轮小问题并验证',
                        turn_start_seq=t2_seq, initial_workspace={}, round_number=1, stop_event=None,
                    )
                self.assertIsNone(meta_b2)
                gate_eval_b2.assert_not_called()
                self.assertEqual(res_b2['reply_meta'].get('final_gate_skip_reason'), 'fast_track_b_tier_verified')

                seen_items = []
                with patch.object(team_orchestrator, '_measure_turn_change_scope', return_value=(12, 600)), \
                     patch.object(team_orchestrator, '_snapshot_workspace_files', return_value={}), \
                     patch.object(final_gate, 'evaluate', side_effect=lambda *a, **kw: (
                         seen_items.append(kw['items']) or {
                             'verdict': 'PASS', 'summary': '通过', 'hard_issues': [], 'item_updates': [],
                         }
                     )):
                    meta_new = team_orchestrator._audit_closing_reply(
                        self.board, sid, cfg, lead_role,
                        {'clean_reply': '第二轮问题已修复并验证。', 'changed_files': [], 'reply_meta': {'host': 'codex'}},
                        cfg['final_gate'], str(self.repo),
                        user_goal='修复第二轮小问题并验证', turn_user_text='修复第二轮小问题并验证',
                        turn_start_seq=t2_seq, initial_workspace={}, round_number=1, stop_event=None,
                    )
                self.assertIsNotNone(meta_new)
                self.assertEqual(meta_new['gate_tier'], 'light')
                self.assertEqual(seen_items[0], [])

                # Pure status query turn does NOT trigger 'full' gate due to leftover pending items
                t3_seq = teams.append_ledger_entry(sid, 'user', '目前状态和进度怎么样？')
                with patch.object(team_orchestrator, '_snapshot_workspace_files', return_value={}), \
                     patch.object(final_gate, 'evaluate') as gate_eval_q:
                    meta_query = team_orchestrator._audit_closing_reply(
                        self.board, sid, cfg, lead_role,
                        {'clean_reply': '当前线上运行正常。', 'changed_files': [], 'reply_meta': {'host': 'codex'}},
                        cfg['final_gate'], str(self.repo),
                        user_goal='第一轮大需求', turn_user_text='目前状态和进度怎么样？',
                        turn_start_seq=t3_seq, initial_workspace={}, round_number=1, stop_event=None,
                    )
                self.assertIsNone(meta_query)
                gate_eval_q.assert_not_called()

        # Continuation turn ("继续推进") on an UNCLOSED task STILL keeps its pending items
        sid_cont = '89d58c1d-0000-4000-8000-000000000309'
        self._init_session(sid_cont, cfg)
        t_init = teams.append_ledger_entry(sid_cont, 'user', '完成导出接口与三项测试')
        teams.upsert_acceptance_items(
            sid_cont,
            ['未结单要求1', '未结单要求2', '未结单要求3'],
            turn_start_seq=t_init,
        )
        t_cont = teams.append_ledger_entry(sid_cont, 'user', '继续推进')
        cont_seen = []
        with patch.object(team_orchestrator, '_snapshot_workspace_files', return_value={}), \
             patch.object(final_gate, 'evaluate', side_effect=lambda *a, **kw: (
                 cont_seen.append(kw['items']) or {
                     'verdict': 'PASS', 'summary': '通过', 'hard_issues': [], 'item_updates': [],
                 }
             )):
            meta_cont = team_orchestrator._audit_closing_reply(
                self.board, sid_cont, cfg, lead_role,
                {'clean_reply': '已全部完成并交付。', 'changed_files': [], 'reply_meta': {'host': 'codex'}},
                cfg['final_gate'], str(self.repo),
                user_goal='完成导出接口与三项测试', turn_user_text='继续推进',
                turn_start_seq=t_cont, initial_workspace={}, round_number=1, stop_event=None,
            )
        self.assertIsNotNone(meta_cont)
        self.assertEqual(meta_cont['gate_tier'], 'full')
        self.assertEqual(len(cont_seen[0]), 3)

    def test_tower_spec_extracted_persisted_stripped_and_injected_into_workers(self):
        sid = '89d58c1d-0000-4000-8000-000000000401'
        cfg = teams.tiered_dev_preset()
        self._init_session(sid, cfg)
        seen_prompts = []

        def worker(role, full_prompt, instruction):
            seen_prompts.append((role['id'], role.get('action_mode'), full_prompt))
            if role['id'] == '3-1':
                if '执行反馈' in instruction:
                    return '全部按施工契约完成交付。', None
                return (
                    '<tower-spec>\n接口契约：foo(x) -> int\n边界：禁止修改 bar.py\n</tower-spec>\n'
                    '收到，已拆解施工契约并派单。\n'
                    '<tower-delegate to="2-1" mode="code">实现 foo</tower-delegate>'
                    '<tower-delegate to="2-2" mode="review">按契约审查</tower-delegate>',
                    None,
                )
            if role['id'] == '2-1':
                (self.repo / 'app.py').write_text('VAL = 1\n\ndef foo(x):\n    return int(x)\n', encoding='utf-8')
                return '已完成 foo 实现。', None
            return '审查通过。<tower-verdict status="PASS">PASS</tower-verdict>', None

        with patch.object(final_gate, 'evaluate', return_value={
            'verdict': 'PASS', 'summary': '通过', 'hard_issues': [], 'item_updates': [],
        }):
            team_orchestrator.start_team_turn(
                self.board, sid, prompt='@3-1 设计并实现 foo 接口', worker_executor=worker,
            )
            self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))

        spec_entries = [e for e in teams.list_ledger_entries(sid) if e['entry_kind'] == 'spec']
        self.assertEqual(len(spec_entries), 1)
        self.assertIn('接口契约：foo(x) -> int', spec_entries[0]['text'])
        self.assertGreater(spec_entries[0]['meta']['turn_start_seq'], 0)

        code_prompts = [p for rid, mode, p in seen_prompts if rid == '2-1' and mode == 'code']
        review_prompts = [p for rid, mode, p in seen_prompts if rid == '2-2' and mode == 'review']
        self.assertEqual(len(code_prompts), 1)
        self.assertEqual(len(review_prompts), 1)
        self.assertIn('本轮架构施工契约', code_prompts[0])
        self.assertIn('接口契约：foo(x) -> int', code_prompts[0])
        self.assertIn('本轮架构施工契约', review_prompts[0])
        self.assertIn('边界：禁止修改 bar.py', review_prompts[0])

        transcript = team_orchestrator.read_team_transcript(self.board, sid)
        msgs = transcript.get('messages', []) if isinstance(transcript, dict) else transcript[0]
        for msg in msgs:
            self.assertNotIn('<tower-spec>', msg.get('text') or '')
            self.assertNotIn('接口契约：foo(x) -> int', msg.get('text') or '')

    def test_routine_ops_demotes_2_1_to_1_2_unless_explicit_high_tier(self):
        cfg = teams.tiered_dev_preset()
        roles = {r['id']: r for r in teams.active_roles(cfg)}

        # Unit checks on _route_dynamic_delegation
        routine_item = (roles['2-1'], '运行部署脚本', False, None, False, None, {}, {'action_mode': 'ops'})
        routed_routine = team_orchestrator._route_dynamic_delegation(routine_item, '3-1', '2-2', team_cfg=cfg)
        self.assertEqual(routed_routine['id'], '1-2')
        self.assertEqual(routed_routine['action_mode'], 'ops')
        self.assertEqual(routed_routine['effort'], 'medium')
        self.assertEqual(routed_routine.get('ops_demoted_from'), '2-1')

        high_effort_item = (roles['2-1'], '深层排障', False, 'high', False, None, {}, {'action_mode': 'ops'})
        routed_high = team_orchestrator._route_dynamic_delegation(high_effort_item, '3-1', '2-2', team_cfg=cfg)
        self.assertEqual(routed_high['id'], '2-1')
        self.assertNotIn('ops_demoted_from', routed_high)

        high_level_item = (roles['2-1'], '深层排障', False, None, False, None, {}, {'action_mode': 'ops', 'level': '2-1'})
        routed_level = team_orchestrator._route_dynamic_delegation(high_level_item, '3-1', '2-2', team_cfg=cfg)
        self.assertEqual(routed_level['id'], '2-1')
        self.assertNotIn('ops_demoted_from', routed_level)

        # End-to-end single-step & parallel-batch execution respect demoted 1-2
        sid = '89d58c1d-0000-4000-8000-000000000402'
        self._init_session(sid, cfg)
        executed = []

        def worker(role, full_prompt, instruction):
            executed.append((role['id'], role['mention'], role.get('effort'), role.get('ops_demoted_from'), role.get('action_mode')))
            if role['id'] == '3-1':
                if '执行反馈' in instruction:
                    return '全部操作执行完毕。', None
                return (
                    '<tower-delegate to="2-1" mode="ops">执行标准部署校验</tower-delegate>'
                    '<tower-delegate to="1-2" mode="research">同时核查配置</tower-delegate>',
                    None,
                )
            return '执行完成', None

        with patch.object(final_gate, 'evaluate', return_value={
            'verdict': 'PASS', 'summary': '通过', 'hard_issues': [], 'item_updates': [],
        }):
            team_orchestrator.start_team_turn(
                self.board, sid, prompt='@3-1 执行常规部署校验并核查配置', worker_executor=worker,
            )
            self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))

        ops_calls = [item for item in executed if item[4] == 'ops']
        self.assertEqual(ops_calls, [('1-2', '1-2', 'medium', '2-1', 'ops')])
        handoffs = [e for e in teams.list_ledger_entries(sid) if e['entry_kind'] == 'handoff' and e['meta'].get('action_mode') == 'ops']
        self.assertEqual(len(handoffs), 1)
        self.assertEqual(handoffs[0]['meta']['to_mention'], '1-2')
        self.assertEqual(handoffs[0]['meta'].get('ops_demoted_from'), '2-1')

    def test_review_auto_diff_warm_reuse_and_micro_rework_effort_downgrade(self):
        sid = '89d58c1d-0000-4000-8000-000000000403'
        cfg = teams.tiered_dev_preset()
        cfg['auto_chain'] = False
        # Use codex for 2-2 in this test so model/effort downgrade reuses the exact
        # same worker session without Antigravity direct-bridge model-switch rotation.
        for r in cfg['roles']:
            if r['id'] == '2-2':
                r.update(host='codex', harness='cli', model='gpt-6.2-sol', effort='high')
        self._init_session(sid, cfg)
        turn_seq = teams.append_ledger_entry(sid, 'user', '实现功能并严格审查')
        review_calls = []
        round_state = {'code_n': 0}

        def worker(role, full_prompt, instruction):
            if role['id'] == '3-1':
                n = round_state['code_n']
                if n == 0:
                    return '<tower-delegate to="2-1" mode="code">初始实现</tower-delegate>', None
                if '评审结论：REVISE' in instruction and n == 1:
                    return '<tower-delegate to="2-1" mode="code">微调边界 2 行</tower-delegate>', None
                if '评审结论：REVISE' in instruction and n == 2:
                    return '<tower-delegate to="2-1" mode="code">大面积重构 90 行</tower-delegate>', None
                if '已完成微调' in instruction or '已完成大面积重构' in instruction or '已完成初始实现' in instruction:
                    return '<tower-delegate to="2-2" mode="review">审查最新改动</tower-delegate>', None
                return '全部实现与复审均通过。', None

            if role['id'] == '2-1':
                round_state['code_n'] += 1
                n = round_state['code_n']
                if n == 1:
                    (self.repo / 'app.py').write_text('VAL = 2\n\ndef compute(x):\n    return x + 1\n', encoding='utf-8')
                    return '已完成初始实现。', 'w-coder-1'
                if n == 2:
                    (self.repo / 'app.py').write_text('VAL = 2\n\ndef compute(x):\n    return max(0, x + 1)\n', encoding='utf-8')
                    return '已完成微调。', 'w-coder-1'
                big_body = '\n'.join(f'LINE_{i} = {i}' for i in range(95))
                (self.repo / 'app.py').write_text(f'VAL = 2\n{big_body}\n', encoding='utf-8')
                return '已完成大面积重构。', 'w-coder-1'

            self.assertEqual(role['id'], '2-2')
            review_calls.append({
                'effort': role.get('effort'),
                'session_policy': role.get('session_policy'),
                'binding_id': role.get('worker_binding_role_id'),
                'prompt': full_prompt,
            })
            if len(review_calls) < 3:
                return '发现边界缺陷 <tower-verdict status="REVISE">REVISE</tower-verdict>', 'w-reviewer-pinned'
            return '复核通过 <tower-verdict status="PASS">PASS</tower-verdict>', 'w-reviewer-pinned'

        lead_role = next(r for r in teams.active_roles(cfg) if r['id'] == '3-1')
        with patch.object(final_gate, 'evaluate', return_value={
            'verdict': 'PASS', 'summary': '通过', 'hard_issues': [], 'item_updates': [],
        }):
            outcome = team_orchestrator._run_dynamic_flow(
                self.board, sid, cfg, lead_role, '实现功能并严格审查',
                user_goal='实现功能并严格审查', turn_start_seq=turn_seq, worker_executor=worker,
            )
        self.assertEqual(outcome, 'completed')
        self.assertEqual(len(review_calls), 3)

        # 1st review (standard B-tier small prod diff): cold fresh @ medium with full turn diff
        r1, r2, r3 = review_calls
        self.assertEqual(r1['effort'], 'medium')
        self.assertEqual(r1['session_policy'], 'fresh')
        self.assertIn('本单精准代码差异包', r1['prompt'])
        self.assertIn('def compute(x):', r1['prompt'])
        self.assertNotIn('同轮热复审纪律', r1['prompt'])

        # 2nd review (micro rework <=3 files, <=80 lines): warm reuse + same binding + medium effort
        self.assertEqual(r2['session_policy'], 'reuse_within_turn')
        self.assertEqual(r2['binding_id'], r1['binding_id'])
        self.assertEqual(r2['effort'], 'medium')
        self.assertIn('同轮热复审纪律', r2['prompt'])
        self.assertIn('本单精准代码差异包', r2['prompt'])
        self.assertIn('max(0, x + 1)', r2['prompt'])
        self.assertNotIn('已完成初始实现', r2['prompt'])

        # 3rd review (95-line standard prod diff, non-high-risk): still warm reuse + same binding, medium effort
        self.assertEqual(r3['session_policy'], 'reuse_within_turn')
        self.assertEqual(r3['binding_id'], r1['binding_id'])
        self.assertEqual(r3['effort'], 'medium')
        self.assertIn('同轮热复审纪律', r3['prompt'])
        self.assertIn('LINE_90 = 90', r3['prompt'])

    def test_stage_soft_gate_pauses_at_wave_closure_and_resets_on_resume(self):
        cfg = teams.tiered_dev_preset()
        cfg.pop('stage_budget_uncached_tokens')
        lead_role = next(r for r in teams.active_roles(cfg) if r['id'] == '3-1')

        # A) Uncached tokens >= STAGE_SOFT_GATE_UNCACHED_TOKENS pauses with stage_budget
        sid_tok = '89d58c1d-0000-4000-8000-000000000404'
        self._init_session(sid_tok, cfg)
        turn_seq = teams.append_ledger_entry(sid_tok, 'user', '执行多阶段研发任务')
        call_n = {'n': 0}

        def tok_worker(role, full_prompt, instruction):
            call_n['n'] += 1
            if role['id'] == '3-1':
                if call_n['n'] == 1:
                    return '<tower-delegate to="2-1" mode="code">第一波编码</tower-delegate>', 'w-lead'
                return '<tower-delegate to="1-2" mode="ops">第二波验证</tower-delegate>', 'w-lead'
            return '第一波编码完成', 'w-coder'

        def fake_metrics(board, worker_sid, **kwargs):
            if worker_sid == 'w-coder':
                return {'duration_ms': 1000, 'input_tokens': 3_600_000, 'cache_write_tokens': 0}
            return {'duration_ms': 500, 'input_tokens': 10_000, 'cache_write_tokens': 0}

        with patch.object(team_orchestrator, '_extract_step_turn_metrics', side_effect=fake_metrics):
            outcome = team_orchestrator._run_dynamic_flow(
                self.board, sid_tok, cfg, lead_role, '执行多阶段研发任务',
                user_goal='执行多阶段研发任务', turn_start_seq=turn_seq, worker_executor=tok_worker,
            )
        self.assertEqual(outcome, 'paused_checkpoint')
        cp = teams.public_session_info(sid_tok)['checkpoint']
        self.assertEqual(cp['kind'], 'hop_limit_guard')
        self.assertEqual(cp['hop_limit_kind'], 'stage_budget')
        self.assertGreaterEqual(cp['stage_uncached_tokens'], team_orchestrator.STAGE_SOFT_GATE_UNCACHED_TOKENS)
        self.assertIn('累计非缓存输入', cp['reason'])
        self.assertIn('@1-2', cp['reason'])

        # B) Duration >= STAGE_SOFT_GATE_DURATION_SECS pauses and resets cleanly on resume
        sid_dur = '89d58c1d-0000-4000-8000-000000000405'
        self._init_session(sid_dur, cfg)
        dur_seq = teams.append_ledger_entry(sid_dur, 'user', '@3-1 长耗时任务')
        mono_clock = {'t': 1000.0}

        def fake_monotonic():
            mono_clock['t'] += 1.0
            return mono_clock['t']

        dur_step = {'n': 0}

        def dur_worker(role, full_prompt, instruction):
            dur_step['n'] += 1
            if role['id'] == '3-1':
                if dur_step['n'] == 1:
                    return '<tower-delegate to="2-1" mode="code">第一阶段实现</tower-delegate>', None
                if dur_step['n'] == 3:
                    return '<tower-delegate to="1-2" mode="ops">第二阶段验证</tower-delegate>', None
                return '全部阶段执行完毕。', None
            if role['id'] == '2-1':
                mono_clock['t'] += team_orchestrator.STAGE_SOFT_GATE_DURATION_SECS + 60.0
                return '第一阶段完成', None
            return '第二阶段完成', None

        with patch.object(team_orchestrator.time, 'monotonic', side_effect=fake_monotonic):
            dur_outcome = team_orchestrator._run_dynamic_flow(
                self.board, sid_dur, cfg, lead_role, '长耗时任务',
                user_goal='长耗时任务', turn_start_seq=dur_seq, worker_executor=dur_worker,
            )
        self.assertEqual(dur_outcome, 'paused_checkpoint')
        paused_info = teams.public_session_info(sid_dur)
        paused_cp = paused_info['checkpoint']
        self.assertEqual(paused_cp['hop_limit_kind'], 'stage_budget')
        self.assertGreaterEqual(paused_cp['stage_exec_secs'], team_orchestrator.STAGE_SOFT_GATE_DURATION_SECS)

        # Resume from stage_budget checkpoint: resets stage accumulators and finishes cleanly
        teams.update_team_state(sid_dur, status='paused_checkpoint')
        with patch.object(final_gate, 'evaluate', return_value={
            'verdict': 'PASS', 'summary': '通过', 'hard_issues': [], 'item_updates': [],
        }):
            team_orchestrator.start_team_turn(
                self.board, sid_dur, resume_checkpoint=True, worker_executor=dur_worker,
            )
            self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid_dur)))
        done_info = teams.public_session_info(sid_dur)
        self.assertEqual(done_info['status'], 'idle')
        self.assertIsNone(done_info['checkpoint'])
        self.assertIsNone(done_info['last_error'])
        self.assertTrue(any(
            e['entry_kind'] == 'role_reply' and '全部阶段执行完毕。' in e['text']
            for e in teams.list_ledger_entries(sid_dur)
        ))

    def test_stage_budget_limits_and_bypass_are_independent_of_hop_budget(self):
        cases = (
            (0, 0, 7200, 4_000_000, False, None),
            (0, 50, 7200, 49, False, None),
            (0, 50, 0, 50, False, 'stage_budget'),
            (2, 0, 59, 4_000_000, False, None),
            (2, 0, 120, 0, False, 'stage_budget'),
            (2, 50, 120, 50, True, 'budget'),
        )
        for index, (minutes, token_limit, used_secs, used_tokens, bypass, pause_kind) in enumerate(cases):
            with self.subTest(minutes=minutes, token_limit=token_limit, used_secs=used_secs, used_tokens=used_tokens,
                              bypass=bypass):
                sid = f'89d58c1d-0000-4000-8000-{index + 420:012d}'
                cfg = dict(teams.daily_dev_preset(), stage_budget_minutes=minutes,
                           stage_budget_uncached_tokens=token_limit, final_gate={'enabled': False})
                self._init_session(sid, cfg)
                turn_seq = teams.append_ledger_entry(sid, 'user', '执行两阶段任务')
                lead = teams.active_roles(cfg)[0]
                calls = []

                def worker(role, full_prompt, instruction):
                    calls.append(role['id'])
                    if len(calls) == 1:
                        return '<tower-delegate to="coder">实现功能</tower-delegate>', None
                    return '完成当前步骤。', None

                outcome = team_orchestrator._run_dynamic_flow(
                    self.board, sid, cfg, lead, '执行两阶段任务',
                    user_goal='执行两阶段任务', turn_start_seq=turn_seq, worker_executor=worker,
                    resume_frame={
                        'stage_exec_secs': used_secs, 'stage_uncached_tokens': used_tokens,
                        'stage_budget_bypassed': bypass, 'budget_hops': cfg['max_hops'] if bypass else 0,
                    },
                )
                self.assertEqual(outcome, 'paused_checkpoint' if pause_kind else 'completed')
                self.assertEqual(calls, ['lead'] if pause_kind else ['lead', 'coder', 'lead'])
                if pause_kind:
                    checkpoint = teams.public_session_info(sid)['checkpoint']
                    self.assertEqual(checkpoint['hop_limit_kind'], pause_kind)
                    self.assertIs(checkpoint.get('stage_budget_bypassed', False), bypass)

    def test_stage_budget_window_resets_on_acceptance_progress(self):
        for index, pass_on in enumerate(('coordinator', 'wave', 'mid_turn')):
            with self.subTest(pass_on=pass_on):
                sid = f'89d58c1d-0000-4000-8000-{index + 430:012d}'
                cfg = dict(teams.daily_dev_preset(), stage_budget_minutes=1, stage_budget_uncached_tokens=100,
                           final_gate={'enabled': False})
                self._init_session(sid, cfg)
                turn_seq = teams.append_ledger_entry(sid, 'user', '实现并通过功能验收')
                teams.upsert_acceptance_items(sid, ['功能必须通过验收'])
                key = teams.list_acceptance_items(sid)[0]['item_key']
                calls = []
                clock = [1000.0]
                inflight_at_second_wave = []

                def pass_criterion():
                    clock[0] += 61.0
                    teams.apply_gate_acceptance_updates(sid, [
                        {'item_key': key, 'status': 'passed', 'evidence': '定向回归通过'},
                    ])

                def worker(role, full_prompt, instruction):
                    calls.append(role['id'])
                    if instruction == '启动功能验收':
                        if pass_on == 'coordinator':
                            pass_criterion()
                        return '<tower-delegate to="coder">实现第一阶段</tower-delegate>', 'initial-lead'
                    if '用户最新中途追问' in instruction:
                        pass_criterion()
                        return '已完成当前验收。', 'mid-lead'
                    if role['id'] == 'coder':
                        if pass_on == 'wave':
                            pass_criterion()
                        return '第一阶段已完成。', 'first-worker'
                    if role['id'] == 'ops':
                        inflight_at_second_wave.append(teams.get_team_session(sid)['state']['inflight_checkpoint'])
                        return '验证已完成。', None
                    if '第一阶段已完成。' in instruction:
                        return '<tower-delegate to="ops">执行下一阶段检查</tower-delegate>', None
                    return '本轮已完成。', None

                def metrics(board, worker_sid, **kwargs):
                    heavy_worker = {'coordinator': 'initial-lead', 'wave': 'first-worker', 'mid_turn': 'mid-lead'}[pass_on]
                    return {'input_tokens': 100 if worker_sid == heavy_worker else 0}

                original_run = team_orchestrator._run_team_subtasks

                def run_subtasks(ctx, handles, run_worker, respond):
                    if pass_on == 'mid_turn' and handles[0].role['id'] == 'coder':
                        ctx.mid_turn_inbox.append({'prompt': '验收进展如何？'})
                    return original_run(ctx, handles, run_worker, respond)

                with patch.object(team_orchestrator.time, 'monotonic', side_effect=lambda: clock[0]), \
                        patch.object(team_orchestrator, '_extract_step_turn_metrics', side_effect=metrics), \
                        patch.object(team_orchestrator, '_run_team_subtasks', side_effect=run_subtasks):
                    outcome = team_orchestrator._run_dynamic_flow(
                        self.board, sid, cfg, teams.active_roles(cfg)[0], '启动功能验收',
                        user_goal='实现并通过功能验收', turn_start_seq=turn_seq, worker_executor=worker,
                    )
                self.assertEqual(outcome, 'completed')
                self.assertEqual(calls.count('lead'), 4 if pass_on == 'mid_turn' else 3)
                frame, = inflight_at_second_wave
                self.assertEqual((frame['stage_exec_secs'], frame['stage_uncached_tokens']), (0.0, 0))
                self.assertEqual(teams.list_acceptance_items(sid)[0]['status'], 'passed')


if __name__ == '__main__':
    unittest.main()
