"""Unit tests for Slice B orchestrator routing, auto-sharded reviews, gate receipts & goal boundaries."""
import subprocess
import sys
import tempfile
from pathlib import Path
from threading import Event
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

import confirmation_gate
import followup_outbox
import session_hosts
from tatai import paths
from tatai.core import board as core_board
from tatai.core import final_gate, team_orchestrator, teams
from tatai.web import handler as web_handler


class _IsolatedRoutingTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.data = self.root / 'data'
        self.workspace = self.root / 'workspace'
        self.data.mkdir(parents=True)
        self.workspace.mkdir(parents=True)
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
            patch.object(team_orchestrator, '_should_call_archive_bridge', return_value=False),
            patch.object(team_orchestrator, 'schedule_hide_background_conversation'),
        ]
        for p in self.patches:
            p.start()
        followup_outbox._bump_cache()
        teams._invalidate_cache()
        self.board = core_board.Board(('127.0.0.1', 0), web_handler.Handler)

    def tearDown(self):
        self.board.server_close()
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def _git_env(self):
        return {
            'GIT_AUTHOR_NAME': 'Test',
            'GIT_AUTHOR_EMAIL': 't@example.com',
            'GIT_COMMITTER_NAME': 'Test',
            'GIT_COMMITTER_EMAIL': 't@example.com',
            'PATH': '/usr/bin:/bin:/usr/local/bin',
        }

    def _init_git_repo(self):
        env = self._git_env()
        subprocess.run(['git', '-C', str(self.workspace), 'init'], check=True, capture_output=True, env=env)
        (self.workspace / 'README.md').write_text('init\n', encoding='utf-8')
        subprocess.run(['git', '-C', str(self.workspace), 'add', 'README.md'], check=True, capture_output=True, env=env)
        subprocess.run(['git', '-C', str(self.workspace), 'commit', '-m', 'init'], check=True, capture_output=True, env=env)
        return subprocess.run(
            ['git', '-C', str(self.workspace), 'rev-parse', 'HEAD'],
            check=True, capture_output=True, text=True, env=env,
        ).stdout.strip()


class AutoShardedReviewTests(_IsolatedRoutingTestCase):
    def _setup_team(self, root_sid):
        cfg = teams.validate_team_config(teams.tiered_dev_preset())
        teams.enable_team_session(root_sid, cfg, virtual_root=True)
        self.board.sessions[root_sid] = {
            'session_id': root_sid,
            'provider': 'antigravity',
            'cwd': str(self.workspace),
            'status': 'running',
        }
        roles = {r['id']: r for r in teams.active_roles(cfg)}
        return cfg, roles

    def _write_go_pairs(self, rel_dir, pair_count, *, lines_per_file=5):
        base = self.workspace / rel_dir
        base.mkdir(parents=True, exist_ok=True)
        files = []
        body = '\n'.join(f'// line {i}' for i in range(lines_per_file))
        for idx in range(1, pair_count + 1):
            src = f'{rel_dir}/mod_{idx}.go'
            tst = f'{rel_dir}/mod_{idx}_test.go'
            (self.workspace / src).write_text(f'package agenttask\n{body}\n', encoding='utf-8')
            (self.workspace / tst).write_text(f'package agenttask\n{body}\n', encoding='utf-8')
            files.extend([src, tst])
        return files

    def test_directory_scope_expands_18_files_into_3_paired_shards(self):
        turn_head = self._init_git_repo()
        root_sid = 'auto-shard-18'
        _, roles = self._setup_team(root_sid)
        turn_start_seq = teams.append_ledger_entry(root_sid, 'user', '请审查 agenttask 改动')
        go_files = self._write_go_pairs('internal/agenttask', 9)
        (self.workspace / 'other').mkdir(parents=True, exist_ok=True)
        (self.workspace / 'other' / 'unrelated.go').write_text('package other\n', encoding='utf-8')
        teams.append_ledger_entry(
            root_sid, 'role_reply', '已完成实现。', role_id='2-1',
            meta={
                'permission_mode': 'write',
                'action_mode': 'code',
                'changed_files': [*go_files, 'other/unrelated.go'],
            },
        )

        review_item = (
            roles['2-2'],
            '请严格审查 internal/agenttask 下全部改动',
            False, None, False, None,
            {'slice': 'agenttask', 'scope': ['internal/agenttask']},
            {'action_mode': 'review'},
        )
        expanded = team_orchestrator._expand_oversized_review_delegations(
            [review_item],
            root_sid=root_sid,
            turn_start_seq=turn_start_seq,
            cwd=str(self.workspace),
            turn_start_head=turn_head,
            review_history={},
        )

        self.assertEqual(len(expanded), 2)
        all_sharded_files = []
        shard_sets = []
        for idx, item in enumerate(expanded):
            role, brief, _, _, _, _, p_meta, r_meta = item
            self.assertEqual(role['id'], '2-2')
            self.assertEqual(p_meta['slice'], f'agenttask-p{idx + 1}')
            self.assertEqual(len(p_meta['scope']), 9)
            self.assertTrue(r_meta['auto_sharded_review'])
            self.assertEqual(r_meta['auto_review_shards'], 2)
            self.assertIn(f'第 {idx + 1}/2 片', brief)
            shard_set = set(p_meta['scope'])
            self.assertNotIn('other/unrelated.go', shard_set)
            shard_sets.append(shard_set)
            all_sharded_files.extend(p_meta['scope'])

        # Separate prod .go files from low-risk _test.go files across the 2 shards.
        prod_expected = {p for p in go_files if not p.endswith('_test.go')}
        test_expected = {p for p in go_files if p.endswith('_test.go')}
        self.assertIn(prod_expected, shard_sets)
        self.assertIn(test_expected, shard_sets)
        self.assertEqual(len(all_sharded_files), 18)
        self.assertEqual(set(all_sharded_files), set(go_files))

    def test_partition_review_files_pairs_python_and_tsx_with_tests(self):
        files = [
            'pkg/alpha.py', 'tests/test_alpha.py',
            'ui/Widget.tsx', 'ui/__tests__/Widget.test.tsx',
            'pkg/beta.py', 'pkg/test_beta.py',
            'pkg/gamma.py', 'pkg/gamma_test.py',
        ]
        buckets = team_orchestrator._partition_review_files(files, 2)
        self.assertEqual(len(buckets), 2)
        flattened = [p for b in buckets for p in b]
        self.assertEqual(len(flattened), len(files))
        self.assertEqual(set(flattened), set(files))
        for src, tst in (
            ('pkg/alpha.py', 'tests/test_alpha.py'),
            ('ui/Widget.tsx', 'ui/__tests__/Widget.test.tsx'),
            ('pkg/beta.py', 'pkg/test_beta.py'),
            ('pkg/gamma.py', 'pkg/gamma_test.py'),
        ):
            self.assertTrue(any(src in b and tst in b for b in buckets), (src, tst, buckets))

    def test_small_scope_parallel_false_and_revise_history_are_not_sharded(self):
        turn_head = self._init_git_repo()
        root_sid = 'auto-shard-skip'
        _, roles = self._setup_team(root_sid)
        turn_start_seq = teams.append_ledger_entry(root_sid, 'user', '审查')

        # 1. Small scope: 3 pairs = 6 files <= 8 and <= 500 lines
        small_files = self._write_go_pairs('internal/small', 3, lines_per_file=4)
        # 2. Large scope: 6 pairs = 12 files > 8
        large_files = self._write_go_pairs('internal/large', 6, lines_per_file=4)
        teams.append_ledger_entry(
            root_sid, 'role_reply', '实现完毕', role_id='2-1',
            meta={'permission_mode': 'write', 'action_mode': 'code', 'changed_files': [*small_files, *large_files]},
        )

        small_item = (
            roles['2-2'], '审查小改动', False, None, False, None,
            {'slice': 'small', 'scope': ['internal/small']}, {'action_mode': 'review'},
        )
        serial_item = (
            roles['2-2'], '禁止并行拆分', False, None, False, None,
            {'slice': 'large', 'scope': ['internal/large'], 'parallel': False}, {'action_mode': 'review'},
        )
        code_item = (
            roles['2-1'], '继续改码', False, None, False, None,
            {'scope': ['internal/large']}, {'action_mode': 'code'},
        )
        res_small = team_orchestrator._expand_oversized_review_delegations(
            [small_item, serial_item, code_item],
            root_sid=root_sid, turn_start_seq=turn_start_seq,
            cwd=str(self.workspace), turn_start_head=turn_head, review_history={},
        )
        self.assertEqual(res_small, [small_item, serial_item, code_item])

        # 3. Existing REVISE in review_history skips sharding to preserve warm re-review
        large_item = (
            roles['2-2'], '复审 large', False, None, False, None,
            {'slice': 'large', 'scope': ['internal/large']}, {'action_mode': 'review'},
        )
        revise_history = {
            'large': {
                'binding_role_id': '2-2#review',
                'last_review_seq': turn_start_seq + 2,
                'review_count': 1,
                'verdict': 'REVISE',
                'reviewed_files': large_files,
            },
        }
        res_warm = team_orchestrator._expand_oversized_review_delegations(
            [large_item],
            root_sid=root_sid, turn_start_seq=turn_start_seq,
            cwd=str(self.workspace), turn_start_head=turn_head, review_history=revise_history,
        )
        self.assertEqual(res_warm, [large_item])

    def test_large_line_count_over_500_with_4_to_8_files_triggers_sharding(self):
        turn_head = self._init_git_repo()
        root_sid = 'auto-shard-lines'
        _, roles = self._setup_team(root_sid)
        turn_start_seq = teams.append_ledger_entry(root_sid, 'user', '审查大 diff')
        files = self._write_go_pairs('internal/heavy', 3, lines_per_file=160)  # 6 files, > 960 lines (> 800 cap)
        teams.append_ledger_entry(
            root_sid, 'role_reply', '实现完毕', role_id='2-1',
            meta={'permission_mode': 'write', 'action_mode': 'code', 'changed_files': files},
        )
        item = (
            roles['2-2'], '审查 heavy', False, None, False, None,
            {'slice': 'heavy', 'scope': ['internal/heavy']}, {'action_mode': 'review'},
        )
        expanded = team_orchestrator._expand_oversized_review_delegations(
            [item],
            root_sid=root_sid, turn_start_seq=turn_start_seq,
            cwd=str(self.workspace), turn_start_head=turn_head, review_history={},
        )
        self.assertEqual(len(expanded), 2)
        self.assertTrue(all(x[7].get('auto_sharded_review') is True for x in expanded))
        self.assertTrue(all(x[7].get('auto_review_shards') == 2 for x in expanded))

    def test_run_dynamic_flow_surfaces_auto_sharded_metadata_in_handoff_and_reply(self):
        self._init_git_repo()
        root_sid = 'auto-shard-e2e'
        cfg, roles = self._setup_team(root_sid)
        cfg['auto_chain'] = False
        turn_seq = teams.append_ledger_entry(root_sid, 'user', '实现并审查 bulk 模块')
        state = {'step': 0, 'bulk_files': []}

        def worker(role, full_prompt, instruction):
            if role['id'] == '3-1':
                state['step'] += 1
                if state['step'] == 1:
                    return '<tower-delegate to="2-1" mode="code">编写 bulk 模块</tower-delegate>', 'coord-1'
                if state['step'] == 2:
                    return '<tower-delegate to="2-2" mode="review" slice="bulk" scope="internal/bulk">审查 bulk</tower-delegate>', 'coord-1'
                return '全部实现和并行分片审查已完成。', 'coord-1'
            if role['id'] == '2-1':
                state['bulk_files'] = self._write_go_pairs('internal/bulk', 7)  # 14 files > 12
                return '已完成 bulk 模块 14 个文件。', 'coder-1'
            return '本片审查通过 <tower-verdict status="PASS">PASS</tower-verdict>', f"rev-{role.get('worker_binding_role_id', 'x')}"

        with patch.object(final_gate, 'evaluate', return_value={
            'verdict': 'PASS', 'summary': '通过', 'hard_issues': [], 'item_updates': [],
        }):
            outcome = team_orchestrator._run_dynamic_flow(
                self.board, root_sid, cfg, roles['3-1'], '实现并审查 bulk 模块',
                user_goal='实现并审查 bulk 模块', turn_start_seq=turn_seq, worker_executor=worker,
            )
        self.assertEqual(outcome, 'completed')

        entries = teams.list_ledger_entries(root_sid, after_seq=turn_seq)
        review_handoffs = [
            e for e in entries
            if e['entry_kind'] == 'handoff' and (e.get('meta') or {}).get('action_mode') == 'review'
        ]
        review_replies = [
            e for e in entries
            if e['entry_kind'] == 'role_reply' and (e.get('meta') or {}).get('action_mode') == 'review'
        ]
        self.assertEqual(len(review_handoffs), 2)
        self.assertEqual(len(review_replies), 2)
        for entry in (*review_handoffs, *review_replies):
            meta = entry['meta']
            self.assertTrue(meta.get('auto_sharded_review'))
            self.assertEqual(meta.get('auto_review_shards'), 2)
        self.assertEqual(
            {e['meta'].get('slice_label') for e in review_replies},
            {'bulk-p1', 'bulk-p2'},
        )
        covered = [p for e in review_replies for p in (e['meta'].get('scope_paths') or ())]
        self.assertEqual(set(covered), set(state['bulk_files']))

    def test_build_review_diff_context_truncation_instructs_targeted_hunk_reads(self):
        self._init_git_repo()
        env = self._git_env()
        big_lines = '\n'.join(f'line_{i} = {i}' for i in range(120))
        (self.workspace / 'big.py').write_text(big_lines + '\n', encoding='utf-8')
        subprocess.run(['git', '-C', str(self.workspace), 'add', 'big.py'], check=True, capture_output=True, env=env)
        subprocess.run(['git', '-C', str(self.workspace), 'commit', '-m', 'add big'], check=True, capture_output=True, env=env)
        base_head = subprocess.run(
            ['git', '-C', str(self.workspace), 'rev-parse', 'HEAD'],
            check=True, capture_output=True, text=True, env=env,
        ).stdout.strip()
        (self.workspace / 'big.py').write_text(
            big_lines.replace('line_10 = 10', 'line_10 = 999').replace('line_110 = 110', 'line_110 = 888') + '\n',
            encoding='utf-8',
        )
        diff_ctx = team_orchestrator._build_review_diff_context(
            str(self.workspace), ['big.py'], max_chars=260, base_ref=base_head,
        )
        self.assertIn('git diff --stat', diff_ctx)
        self.assertIn('diff 内容已截断', diff_ctx)
        self.assertIn('hunk', diff_ctx)
        self.assertIn('未变更', diff_ctx)


class RiskBasedLowTierRoutingTests(unittest.TestCase):
    def setUp(self):
        self.cfg = teams.validate_team_config(teams.tiered_dev_preset())
        self.roles = {r['id']: r for r in teams.active_roles(self.cfg)}

    def _item(self, role_id, brief, *, effort=None, verify=None, scope=None, level=None, mode=None):
        pmeta = {'scope': scope} if scope else {}
        routing = {}
        if level:
            routing['level'] = level
        if mode:
            routing['action_mode'] = mode
        return (self.roles[role_id], brief, False, effort, False, verify, pmeta, routing)

    def test_12_go_test_files_demote_2_1_to_1_2_with_low_risk_assets_reason(self):
        go_tests = [f'internal/agenttask/mod_{i}_test.go' for i in range(1, 13)]
        routed = team_orchestrator._route_dynamic_delegation(
            self._item('2-1', '补全 12 个单元测试文件', scope=go_tests, mode='code'),
            '3-1', '3-1', team_cfg=self.cfg,
        )
        self.assertEqual(routed['id'], '1-2')
        self.assertEqual(routed.get('code_demoted_from'), '2-1')
        self.assertEqual(routed.get('code_demote_reason'), 'low_risk_assets')
        meta = team_orchestrator._role_routing_metadata(routed)
        self.assertEqual(meta.get('code_demoted_from'), '2-1')
        self.assertEqual(meta.get('code_demote_reason'), 'low_risk_assets')

    def test_all_low_risk_asset_categories_and_directory_exclusion(self):
        low_risk_paths = [
            'internal/pkg/foo_test.go',
            'pkg/test_helper.py',
            'pkg/helper_test.py',
            'web/src/Card.test.tsx',
            'web/src/Card.spec.ts',
            'tests/test_smoke.cjs',
            'web/__tests__/panel.js',
            'java/src/UserTest.java',
            'kt/src/UserTest.kt',
            'ios/UserTests.swift',
            'rust/src/lib_test.rs',
            'docs/guide.md',
            'docs/notes.rst',
            'docs/manual.adoc',
            'styles/app.scss',
            'styles/theme.less',
            'web/i18n/zh-CN.json',
            'locales/en.json',
        ]
        for path in low_risk_paths:
            self.assertTrue(team_orchestrator._is_low_risk_asset_path(path), path)

        for non_low_risk in (
            '',
            'internal/agenttask',
            'tests',
            'tests/',
            'internal/agenttask/manager.go',
            'src/helper.cjs',
            '.github/workflows/ci.yml',
            'tatai/core/auth.py',
            'tatai/core/auth_test_helper.py',
        ):
            self.assertFalse(team_orchestrator._is_low_risk_asset_path(non_low_risk), non_low_risk)

    def test_mixed_batch_or_explicit_high_or_high_risk_stays_on_2_1(self):
        go_tests = [f'internal/agenttask/mod_{i}_test.go' for i in range(1, 12)]

        # 1. Mixed batch: 11 *_test.go + 1 production manager.go -> stays on 2-1
        routed_mixed = team_orchestrator._route_dynamic_delegation(
            self._item('2-1', '修改业务与单测', scope=[*go_tests, 'internal/agenttask/manager.go'], mode='code'),
            '3-1', '3-1', team_cfg=self.cfg,
        )
        self.assertEqual(routed_mixed['id'], '2-1')
        self.assertIsNone(routed_mixed.get('code_demoted_from'))
        self.assertNotIn('code_demote_reason', team_orchestrator._role_routing_metadata(routed_mixed))

        # 2. Explicit effort="high" -> stays on 2-1
        routed_effort = team_orchestrator._route_dynamic_delegation(
            self._item('2-1', '重构 12 个单测', scope=go_tests, effort='high', mode='code'),
            '3-1', '3-1', team_cfg=self.cfg,
        )
        self.assertEqual(routed_effort['id'], '2-1')

        # 3. Explicit level="2-1" -> stays on 2-1
        routed_level = team_orchestrator._route_dynamic_delegation(
            self._item('2-1', '重构 12 个单测', scope=go_tests, level='2-1', mode='code'),
            '3-1', '3-1', team_cfg=self.cfg,
        )
        self.assertEqual(routed_level['id'], '2-1')

        # 4. High-risk paths stay on 2-1 even on revision
        for hr_path in ('.github/workflows/ci.yml', 'tatai/core/auth_test_helper.py', 'tatai/core/auth.py'):
            routed_hr = team_orchestrator._route_dynamic_delegation(
                self._item('2-1', f'修改 {hr_path}', scope=[hr_path], mode='code'),
                '3-1', '3-1', team_cfg=self.cfg, is_revision=True,
            )
            self.assertEqual(routed_hr['id'], '2-1', hr_path)
            self.assertIsNone(routed_hr.get('code_demoted_from'), hr_path)

        # 5. Micro-revision on 1 non-high-risk production file -> demotes with micro_revision
        routed_rev = team_orchestrator._route_dynamic_delegation(
            self._item('2-1', '按审查意见修复空值', scope=['src/ui/helper.py'], mode='code'),
            '3-1', '3-1', team_cfg=self.cfg, is_revision=True,
        )
        self.assertEqual(routed_rev['id'], '1-2')
        self.assertEqual(routed_rev.get('code_demoted_from'), '2-1')
        self.assertEqual(routed_rev.get('code_demote_reason'), 'micro_revision')


class GateReceiptAndGoalBoundaryTests(_IsolatedRoutingTestCase):
    def test_gate_receipt_includes_structured_execution_metadata_and_omits_absent(self):
        full_entry = {
            'role_id': '2-1',
            'seq': 12,
            'text': '已修复',
            'meta': {
                'changed_files': ['app.py'],
                'to_host': 'codex',
                'host': 'claude',
                'effective_model': 'gpt-6.2-sol',
                'model': 'fallback-model',
                'effective_effort': 'high',
                'effort': 'medium',
                'effective_level': '2-1',
                'action_mode': 'code',
                'harness': 'cli',
            },
        }
        receipt = team_orchestrator._gate_receipt(full_entry)
        self.assertEqual(receipt, {
            'role': '2-1',
            'seq': 12,
            'reply': '已修复',
            'changed_files': ['app.py'],
            'meta': {'action_mode': 'code'},
            'host': 'codex',
            'model': 'gpt-6.2-sol',
            'effort': 'high',
            'effective_level': '2-1',
            'action_mode': 'code',
            'harness': 'cli',
        })

        minimal_entry = {
            'role_id': '1-2',
            'seq': 15,
            'text': '完成',
            'meta': {'host': '  ', 'model': '', 'effort': None, 'changed_files': []},
        }
        minimal_receipt = team_orchestrator._gate_receipt(minimal_entry)
        self.assertEqual(minimal_receipt, {
            'role': '1-2',
            'seq': 15,
            'reply': '完成',
            'changed_files': [],
        })

    def test_audit_closing_reply_passes_goal_origin_prior_closed_seq_and_gate_flags(self):
        self._init_git_repo()
        root_sid = 'superseded-boundary-root'
        cfg = teams.validate_team_config(teams.tiered_dev_preset())
        teams.enable_team_session(root_sid, cfg, virtual_root=True)
        self.board.sessions[root_sid] = {
            'session_id': root_sid, 'provider': 'antigravity', 'cwd': str(self.workspace), 'status': 'running',
        }
        roles = {r['id']: r for r in teams.active_roles(cfg)}

        # Goal 1 closed with PASS gate
        teams.append_ledger_entry(root_sid, 'user', '实现旧目标 A')
        closed_gate_seq = teams.append_ledger_entry(
            root_sid, 'gate', '终验门禁通过', meta={'gate_verdict': 'PASS', 'summary': 'A 完成'},
        )
        # Goal 2 (substantive) followed by short-approval turn ("没问题")
        goal2_seq = teams.append_ledger_entry(root_sid, 'user', '请在本机部署新目标 B')
        teams.append_ledger_entry(
            root_sid, 'role_reply', '等待确认。', role_id='3-1', meta={'is_coordinator': True},
        )
        approval_turn_seq = teams.append_ledger_entry(root_sid, 'user', '没问题')
        teams.append_ledger_entry(
            root_sid, 'role_reply', '已执行部署。', role_id='1-2',
            meta={'is_coordinator': False, 'action_mode': 'ops', 'permission_mode': 'standard', 'changed_files': []},
        )

        filter_calls = []
        seen_turn_ctx = {}

        def spy_filter(
            items,
            *,
            turn_start_seq=0,
            turn_started_at=0.0,
            pure_query=False,
            substantive_new_goal=False,
            last_closed_seq=0,
            last_closed_at=0.0,
            goal_origin_seq=0,
            prior_goal_closed_seq=0,
        ):
            filter_calls.append({
                'turn_start_seq': turn_start_seq,
                'substantive_new_goal': substantive_new_goal,
                'last_closed_seq': last_closed_seq,
                'goal_origin_seq': goal_origin_seq,
                'prior_goal_closed_seq': prior_goal_closed_seq,
            })
            return list(items)

        def spy_classify(team_cfg, turn_ctx):
            seen_turn_ctx.update(turn_ctx)
            return 'full'

        with patch.object(teams, 'filter_active_turn_acceptance_items', side_effect=spy_filter), \
             patch.object(teams, 'is_planning_or_discussion_prompt', return_value=False, create=True) as mock_plan, \
             patch.object(final_gate, 'has_heavy_delivery_request', return_value=True, create=True) as mock_heavy, \
             patch.object(final_gate, 'classify_gate_mode', side_effect=spy_classify), \
             patch.object(final_gate, 'should_run_final_gate', return_value=True), \
             patch.object(final_gate, 'evaluate', return_value={
                 'verdict': 'PASS', 'summary': 'ok', 'hard_issues': [], 'item_updates': [],
             }):
            audit = team_orchestrator._audit_closing_reply(
                self.board, root_sid, cfg, roles['3-1'],
                {'clean_reply': '新目标 B 已部署完成。', 'changed_files': [], 'reply_meta': {'host': 'antigravity'}},
                teams.normalize_final_gate(cfg['final_gate']), str(self.workspace),
                user_goal='请在本机部署新目标 B', turn_user_text='没问题',
                turn_start_seq=approval_turn_seq, initial_workspace={}, round_number=1, stop_event=Event(),
            )

        self.assertEqual(audit['gate_verdict'], 'PASS')
        # Called twice: initial filter + post-PASS refresh filter
        self.assertEqual(len(filter_calls), 2)
        for call_info in filter_calls:
            self.assertFalse(call_info['substantive_new_goal'])
            self.assertEqual(call_info['goal_origin_seq'], goal2_seq)
            self.assertEqual(call_info['prior_goal_closed_seq'], closed_gate_seq)
        mock_plan.assert_any_call('没问题')
        mock_heavy.assert_any_call(
            turn_user_prompt='没问题',
            user_goal='请在本机部署新目标 B',
            pure_query=False,
        )
        self.assertTrue(seen_turn_ctx.get('heavy_delivery_request'))
        self.assertFalse(seen_turn_ctx.get('discussion_or_planning'))

    def test_audit_closing_reply_forwards_discussion_or_planning_flag(self):
        self._init_git_repo()
        root_sid = 'discussion-flag-root'
        cfg = teams.validate_team_config(teams.tiered_dev_preset())
        teams.enable_team_session(root_sid, cfg, virtual_root=True)
        self.board.sessions[root_sid] = {
            'session_id': root_sid, 'provider': 'antigravity', 'cwd': str(self.workspace), 'status': 'running',
        }
        roles = {r['id']: r for r in teams.active_roles(cfg)}
        turn_seq = teams.append_ledger_entry(root_sid, 'user', '我们讨论一下如何重构')
        seen_turn_ctx = {}

        def spy_classify(team_cfg, turn_ctx):
            seen_turn_ctx.update(turn_ctx)
            return 'skip'

        with patch.object(teams, 'is_planning_or_discussion_prompt', return_value=True, create=True), \
             patch.object(final_gate, 'has_heavy_delivery_request', return_value=False, create=True) as mock_heavy, \
             patch.object(final_gate, 'classify_gate_mode', side_effect=spy_classify):
            res = team_orchestrator._audit_closing_reply(
                self.board, root_sid, cfg, roles['3-1'],
                {'clean_reply': '建议先拆模块再渐进迁移。', 'changed_files': [], 'reply_meta': {'host': 'antigravity'}},
                teams.normalize_final_gate(cfg['final_gate']), str(self.workspace),
                user_goal='讨论架构方案', turn_user_text='我们讨论一下如何重构',
                turn_start_seq=turn_seq, initial_workspace={}, round_number=1, stop_event=Event(),
            )

        self.assertIsNone(res)
        self.assertTrue(seen_turn_ctx.get('discussion_or_planning'))
        self.assertFalse(seen_turn_ctx.get('heavy_delivery_request'))
        mock_heavy.assert_any_call(
            turn_user_prompt='我们讨论一下如何重构',
            user_goal='我们讨论一下如何重构',
            pure_query=True,
        )

    def test_short_approval_after_planning_turn_isolates_old_closed_deployment_items_end_to_end(self):
        """Real cross-slice e2e check (61a08913 pattern): old deploy item -> PASS -> planning turn -> '没问题'."""
        self._init_git_repo()
        root_sid = 'e2e-61a08913-pattern'
        cfg = teams.validate_team_config(teams.tiered_dev_preset())
        teams.enable_team_session(root_sid, cfg, virtual_root=True)
        self.board.sessions[root_sid] = {
            'session_id': root_sid, 'provider': 'antigravity', 'cwd': str(self.workspace), 'status': 'running',
        }
        roles = {r['id']: r for r in teams.active_roles(cfg)}

        # Turn 1 (yesterday): old deploy goal + pending item + PASS gate closure
        t1_seq = teams.append_ledger_entry(root_sid, 'user', '拉取线上分支合并并部署上线')
        teams.upsert_acceptance_items(root_sid, ['拉取线上分支合并并部署'], source='user', turn_start_seq=t1_seq)
        teams.append_ledger_entry(root_sid, 'gate', '终验通过', meta={'gate_verdict': 'PASS', 'round': 1})

        # Turn 2: new planning discussion (is_acceptance_query == True!)
        t2_seq = teams.append_ledger_entry(root_sid, 'user', '自动合回机制卡点太多，帮我复盘原因并制定简化方案')
        teams.append_ledger_entry(root_sid, 'role_reply', '建议改为单写者集成队列方案。', role_id='2-2', meta={'is_coordinator': True})

        # Turn 3: short approval '没问题' -> must isolate Turn 1's old deploy item!
        t3_seq = teams.append_ledger_entry(root_sid, 'user', '没问题')
        teams.upsert_acceptance_items(root_sid, ['实现单写者集成队列并通过回归'], source='lead', turn_start_seq=t3_seq)
        teams.append_ledger_entry(
            root_sid, 'role_reply', '已完成实现，Ran 5 tests OK。', role_id='2-1',
            meta={'action_mode': 'code', 'permission_mode': 'write', 'changed_files': ['queue.py'],
                  'host': 'codex', 'effective_model': 'gpt-6.2-sol', 'effective_effort': 'high'},
        )
        teams.append_ledger_entry(
            root_sid, 'role_reply', '审查通过 <tower-verdict status="PASS">OK</tower-verdict>', role_id='2-2',
            meta={'action_mode': 'review', 'permission_mode': 'read_only', 'verdict': 'PASS',
                  'host': 'antigravity', 'effective_model': 'gemini-4-neon-high', 'effective_effort': 'high'},
        )
        seen_items = []
        seen_receipts = []

        def fake_eval(target, cwd, **kwargs):
            seen_items.extend(kwargs.get('items') or [])
            seen_receipts.extend(kwargs.get('receipts') or [])
            return {'verdict': 'PASS', 'summary': 'ok', 'hard_issues': [], 'item_updates': []}

        with patch.object(final_gate, 'evaluate', side_effect=fake_eval):
            audit = team_orchestrator._audit_closing_reply(
                self.board, root_sid, cfg, roles['3-1'],
                {'clean_reply': '单写者集成队列已完成并通过审查与测试。', 'changed_files': [], 'reply_meta': {'host': 'antigravity'}},
                teams.normalize_final_gate(cfg['final_gate']), str(self.workspace),
                user_goal='自动合回机制卡点太多，帮我复盘原因并制定简化方案', turn_user_text='没问题',
                turn_start_seq=t3_seq, initial_workspace={}, round_number=1, stop_event=Event(),
            )

        self.assertEqual(audit['gate_verdict'], 'PASS')
        item_texts = [it['text'] for it in seen_items]
        self.assertIn('实现单写者集成队列并通过回归', item_texts)
        self.assertNotIn('拉取线上分支合并并部署', item_texts)
        # Also verify end-to-end receipt metadata reached final_gate.evaluate!
        self.assertEqual(seen_receipts[0].get('model'), 'gpt-6.2-sol')
        self.assertEqual(seen_receipts[0].get('effort'), 'high')
        self.assertEqual(seen_receipts[1].get('model'), 'gemini-4-neon-high')

    def test_auto_sharding_skips_illegal_self_review_writer(self):
        self._init_git_repo()
        root_sid = 'no-shard-self-review'
        cfg = teams.validate_team_config(teams.tiered_dev_preset())
        teams.enable_team_session(root_sid, cfg, virtual_root=True)
        roles = {r['id']: r for r in teams.active_roles(cfg)}
        tseq = teams.append_ledger_entry(root_sid, 'user', '改文件')
        many_files = [f'pkg/f{i}.py' for i in range(12)]
        teams.append_ledger_entry(
            root_sid, 'role_reply', '完成', role_id='2-1',
            meta={'action_mode': 'code', 'permission_mode': 'write', 'changed_files': many_files},
        )
        item = (roles['2-1'], '自审', False, None, False, None, {'scope': ['pkg']}, {'action_mode': 'review'})
        out = team_orchestrator._expand_oversized_review_delegations(
            [item], root_sid=root_sid, turn_start_seq=tseq, cwd=str(self.workspace),
            turn_start_head=None, review_history={}, write_role_ids={'2-1'},
        )
        self.assertEqual(len(out), 1)
        self.assertNotIn('auto_sharded_review', out[0][7])


if __name__ == '__main__':
    unittest.main()
