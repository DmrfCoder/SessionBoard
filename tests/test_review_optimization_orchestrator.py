"""Unit tests for Slice 3 orchestrator review optimization."""
import subprocess
import os
import sys
import tempfile
from pathlib import Path
from threading import Event
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

import app_server_bridge
import confirmation_gate
import followup_outbox
import session_hosts
from tatai import paths
from tatai.core import board as core_board
from tatai.core import archive_bridge, final_gate, team_orchestrator, teams
from tatai.web import handler as web_handler


def _git_env():
    return {
        'GIT_AUTHOR_NAME': 'Test',
        'GIT_AUTHOR_EMAIL': 'test@example.com',
        'GIT_COMMITTER_NAME': 'Test',
        'GIT_COMMITTER_EMAIL': 'test@example.com',
        'PATH': '/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin',
    }


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ['git', '-C', str(cwd), *args],
        check=True,
        capture_output=True,
        text=True,
        env=_git_env(),
    )
    return (proc.stdout or '').strip()


class _ReviewOptTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.data = self.root / 'data'
        self.workspace = self.root / 'workspace'
        self.data.mkdir(parents=True)
        self.workspace.mkdir(parents=True)
        self.patches = [
            patch.dict(os.environ, TOWER_PROPOSAL_REVIEW_ENABLED='0'),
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
            patch.object(core_board.Board, 'available_models', return_value=[
                {'id': 'gpt-6.2-sol', 'default_effort': 'medium', 'efforts': ['low', 'medium', 'high', 'xhigh']}]),
            patch.object(final_gate, 'resolve_gate_target', return_value={
                'host': 'codex', 'harness': 'cli', 'model': 'aiden_gw/aiu-gpt-6.1-sol', 'effort': 'medium'}),
            patch.object(final_gate, 'evaluate', return_value={
                'verdict': 'PASS', 'summary': '测试隔离复核通过', 'hard_issues': [], 'item_updates': []}),
            patch.object(team_orchestrator, '_should_call_archive_bridge', return_value=False),
            patch.object(team_orchestrator, 'schedule_hide_background_conversation'),
        ]
        for p in self.patches:
            p.start()
        followup_outbox._bump_cache()
        teams._invalidate_cache()
        self.board = core_board.Board(('127.0.0.1', 0), web_handler.Handler)
        self.available_models_patch = patch.object(
            self.board,
            'available_models',
            return_value=[{'id': 'gpt-5.4', 'default_effort': 'high', 'efforts': ['low', 'medium', 'high']}],
        )
        self.available_models_patch.start()

    def tearDown(self):
        self.available_models_patch.stop()
        self.board.server_close()
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def _init_git_repo(self) -> str:
        _git(self.workspace, 'init', '-q')
        (self.workspace / 'src').mkdir(parents=True, exist_ok=True)
        (self.workspace / 'src' / 'backfetch.py').write_text(
            'def fetch_items(limit):\n'
            '    # line 1\n'
            '    # line 2\n'
            '    # line 3\n'
            '    # line 4\n'
            '    return list(range(limit))\n',
            encoding='utf-8',
        )
        (self.workspace / 'src' / 'bf_helper.py').write_text('HELPER_VER = 1\n', encoding='utf-8')
        (self.workspace / 'src' / 'maintainer.py').write_text('def maintain():\n    return True\n', encoding='utf-8')
        _git(self.workspace, 'add', '-A')
        _git(self.workspace, 'commit', '-q', '-m', 'init')
        return team_orchestrator._git_head_sha(str(self.workspace))

    def _init_tiered_session(self, root_sid: str, *, gate_enabled: bool = False):
        cfg = teams.validate_team_config(teams.tiered_dev_preset())
        cfg['final_gate'] = {
            'enabled': gate_enabled,
            'host': 'codex',
            'harness': 'cli',
            'model': '',
            'effort': 'high',
            'max_rejections': 2,
        }
        teams.enable_team_session(root_sid, cfg, virtual_root=True)
        self.board.sessions[root_sid] = {
            'session_id': root_sid,
            'provider': 'antigravity',
            'cwd': str(self.workspace),
            'status': 'running',
        }
        roles = {r['id']: r for r in teams.active_roles(cfg)}
        return cfg, roles


class ParallelSliceIsolationAndExactMatchTests(_ReviewOptTestCase):
    def test_parallel_slice_no_cross_pollution_and_exact_jaccard_matching(self):
        turn_start_head = self._init_git_repo()
        root_sid = 'slice-iso-root'
        cfg, roles = self._init_tiered_session(root_sid)
        reviewer = dict(roles['2-2'], action_mode='review')
        cwd = str(self.workspace)
        turn_start_seq = teams.append_ledger_entry(root_sid, 'user', '并行修复 backfetch 和 maintainer 并审查')

        # Maintainer modified its own file; backfetch slice has no attributed changes yet.
        (self.workspace / 'src' / 'maintainer.py').write_text('def maintain():\n    return False\n', encoding='utf-8')
        teams.append_ledger_entry(
            root_sid,
            'role_reply',
            '已完成 maintainer 修复',
            role_id='2-1',
            meta={'permission_mode': 'write', 'action_mode': 'code', 'changed_files': ['src/maintainer.py']},
        )

        # Backfetch review slice must NOT pull src/maintainer.py from sibling slice.
        bf_ctx = team_orchestrator._prepare_review_step_context(
            self.board,
            root_sid,
            cwd,
            turn_start_seq,
            reviewer,
            None,
            brief='审查 backfetch 切片',
            slice_label='backfetch',
            scope_paths=['src/backfetch.py', 'src/bf_helper.py'],
            review_history={},
            turn_start_head=turn_start_head,
        )
        self.assertEqual(bf_ctx['reviewed_files'], ['src/backfetch.py', 'src/bf_helper.py'])
        self.assertNotIn('src/maintainer.py', bf_ctx['reviewed_files'])
        self.assertNotIn('maintainer.py', bf_ctx['diff_context'])

        # Simulate prior REVISE history where maintainer entry is wider (polluted) and has HIGHER seq,
        # while backfetch entry is an exact 2/2 file match with LOWER seq.
        now = time.time()
        review_history = {
            'backfetch': {
                'binding_role_id': '2-2#review#b1:1',
                'last_review_seq': 10,
                'review_count': 1,
                'verdict': 'REVISE',
                'reviewed_files': ['src/backfetch.py', 'src/bf_helper.py'],
                'head_sha': turn_start_head,
                'last_findings': 'P1: backfetch 缺边界检查',
                'recorded_at': now - 30.0,
            },
            'maintainer': {
                'binding_role_id': '2-2#review#b1:2',
                'last_review_seq': 25,
                'review_count': 1,
                'verdict': 'REVISE',
                'reviewed_files': ['src/backfetch.py', 'src/bf_helper.py', 'src/maintainer.py'],
                'head_sha': turn_start_head,
                'last_findings': 'P1: maintainer 返回值异常',
                'recorded_at': now - 20.0,
            },
        }
        used_warm_bindings = set()

        # Renamed recheck slices in parallel batch must match their EXACT respective workers.
        recheck_bf = team_orchestrator._prepare_review_step_context(
            self.board,
            root_sid,
            cwd,
            turn_start_seq,
            reviewer,
            None,
            brief='复审 backfetch',
            slice_label='recheck-backfetch',
            scope_paths=['src/backfetch.py', 'src/bf_helper.py'],
            review_history=review_history,
            used_warm_bindings=used_warm_bindings,
            turn_start_head=turn_start_head,
        )
        self.assertTrue(recheck_bf['warm_reuse'])
        self.assertEqual(recheck_bf['rkey'], 'backfetch')
        self.assertEqual(recheck_bf['warm_binding_id'], '2-2#review#b1:1')
        self.assertEqual(recheck_bf['review_round'], 2)

        recheck_mt = team_orchestrator._prepare_review_step_context(
            self.board,
            root_sid,
            cwd,
            turn_start_seq,
            reviewer,
            None,
            brief='复审 maintainer',
            slice_label='recheck-maintainer',
            scope_paths=['src/maintainer.py'],
            review_history=review_history,
            used_warm_bindings=used_warm_bindings,
            turn_start_head=turn_start_head,
        )
        self.assertTrue(recheck_mt['warm_reuse'])
        self.assertEqual(recheck_mt['rkey'], 'maintainer')
        self.assertEqual(recheck_mt['warm_binding_id'], '2-2#review#b1:2')
        self.assertEqual(recheck_mt['review_round'], 2)

    def test_parallel_batch_dynamic_flow_exact_warm_rereview_no_stealing(self):
        self._init_git_repo()
        root_sid = 'parallel-batch-recheck-root'
        cfg, roles = self._init_tiered_session(root_sid, gate_enabled=True)
        cfg['auto_chain'] = False
        cfg['sync_auto_review'] = True
        turn_start_seq = teams.append_ledger_entry(root_sid, 'user', '并行审查 backfetch 和 maintainer 并在修复后复审')
        (self.workspace / 'src' / 'backfetch.py').write_text('def fetch_items(limit):\n    return list(range(limit + 1))\n', encoding='utf-8')
        (self.workspace / 'src' / 'maintainer.py').write_text('def maintain():\n    return "ok"\n', encoding='utf-8')

        coord_calls = {'n': 0}

        def fake_exec(role, full_prompt, instr):
            if role['id'] == '3-1':
                coord_calls['n'] += 1
                if coord_calls['n'] == 1:
                    return (
                        '<tower-delegate to="2-2" mode="review" slice="backfetch" scope="src/backfetch.py">审查 backfetch</tower-delegate>'
                        '<tower-delegate to="2-2" mode="review" slice="maintainer" scope="src/maintainer.py">审查 maintainer</tower-delegate>'
                    ), 'coord-1'
                if coord_calls['n'] == 2:
                    return (
                        '<tower-delegate to="2-1" mode="code" scope="src/backfetch.py,src/maintainer.py">修复两处缺陷</tower-delegate>'
                    ), 'coord-1'
                if coord_calls['n'] == 3:
                    return (
                        '<tower-delegate to="2-2" mode="review" slice="recheck-backfetch" scope="src/backfetch.py">复审 backfetch</tower-delegate>'
                        '<tower-delegate to="2-2" mode="review" slice="recheck-maintainer" scope="src/maintainer.py">复审 maintainer</tower-delegate>'
                    ), 'coord-1'
                return '两路并行复审全部通过。', 'coord-1'
            if role['id'] == '2-1':
                (self.workspace / 'src' / 'backfetch.py').write_text('def fetch_items(limit):\n    return list(range(max(0, limit)))\n', encoding='utf-8')
                (self.workspace / 'src' / 'maintainer.py').write_text('def maintain():\n    return True\n', encoding='utf-8')
                return '两处缺陷均已修复。\nRan 6 tests OK', 'coder-1'
            worker_sid = 'review-backfetch' if 'backfetch' in instr else 'review-maintainer'
            if 'recheck-' in instr or '第 2 轮复审' in full_prompt:
                return '<tower-verdict status="PASS">复审通过</tower-verdict>', worker_sid
            return f'<tower-verdict status="REVISE">请修复 {instr}</tower-verdict>', worker_sid

        with patch.object(team_orchestrator, '_record_review_history_entry',
                          wraps=team_orchestrator._record_review_history_entry) as record_review, \
             patch.object(final_gate, 'classify_gate_mode', return_value='light'), \
             patch.object(final_gate, 'should_run_final_gate', return_value=True), \
             patch.object(final_gate, 'evaluate', return_value={
                 'verdict': 'PASS', 'summary': 'ok', 'hard_issues': [], 'item_updates': [],
             }):
            status = team_orchestrator._run_dynamic_flow(
                self.board, root_sid, cfg, roles['3-1'], '并行审查并复审',
                user_goal='并行审查并复审', turn_start_seq=turn_start_seq,
                turn_user_text='并行审查并复审', worker_executor=fake_exec, stop_event=Event(),
            )
        self.assertEqual(status, 'completed')
        review_calls = [call for call in record_review.call_args_list if call.args[1] is not None]
        self.assertEqual(len(review_calls), 4)
        # Wave 2 reviews must match the exact distinct batch slot bindings from Wave 1.
        workers = (teams.get_team_session(root_sid) or {}).get('workers') or {}
        wave1_by_scope = {
            call.kwargs['scope_paths'][0]: call.args[2]['worker_binding_role_id'] for call in review_calls[:2]
        }
        wave2_by_scope = {
            call.kwargs['scope_paths'][0]: call.args[2]['worker_binding_role_id'] for call in review_calls[2:]
        }
        self.assertEqual(set(wave2_by_scope), {'src/backfetch.py', 'src/maintainer.py'})
        self.assertEqual(len(set(wave2_by_scope.values())), 2)
        self.assertTrue(set(wave2_by_scope.values()).issubset(workers))
        self.assertEqual(wave2_by_scope, wave1_by_scope)
        rev_entries = [
            e for e in teams.list_ledger_entries(root_sid)
            if e['entry_kind'] == 'role_reply' and e['role_id'] == '2-2'
        ]
        self.assertEqual(len(rev_entries), 4)
        for entry in rev_entries[2:]:
            self.assertTrue(entry['meta'].get('review_warm_reuse'))
            self.assertEqual(entry['meta'].get('review_round'), 2)


class WarmCacheExpirationTests(_ReviewOptTestCase):
    def test_ttl_and_heavy_context_expiration_skips_warm_reuse_and_records_telemetry(self):
        turn_start_head = self._init_git_repo()
        root_sid = 'cache-exp-root'
        cfg, roles = self._init_tiered_session(root_sid, gate_enabled=True)
        reviewer = dict(roles['2-2'], action_mode='review')
        cwd = str(self.workspace)
        turn_start_seq = teams.append_ledger_entry(root_sid, 'user', '修复 backfetch 并复审')
        now = time.time()

        # 1) Normal context idle > 600s -> expired
        wsid_stale = 'worker-stale-ttl'
        self.board.sessions[wsid_stale] = {
            'session_id': wsid_stale,
            'provider': reviewer['host'],
            'context_tokens': 25_000,
            'last_activity_at': now - 650.0,
            'updated_at': now - 650.0,
        }
        teams.bind_worker_session(root_sid, '2-2#review', wsid_stale, reviewer['host'], wsid_stale)
        with teams._open_db(write=True) as conn:
            conn.execute('UPDATE team_workers SET updated_at=? WHERE root_session_id=?', (now - 650.0, root_sid))
        teams.update_team_state(root_sid)

        # Modify src/backfetch.py after initial review seq
        rev1_seq = teams.append_ledger_entry(
            root_sid,
            'role_reply',
            '<tower-verdict>REVISE</tower-verdict> P1: limit <= 0 未处理',
            role_id='2-2',
            meta={'review_gate': True, 'verdict': 'REVISE'},
        )
        (self.workspace / 'src' / 'backfetch.py').write_text(
            'def fetch_items(limit):\n'
            '    if limit <= 0:\n'
            '        return []\n'
            '    return list(range(limit))\n',
            encoding='utf-8',
        )
        _git(self.workspace, 'add', 'src/backfetch.py')
        _git(self.workspace, 'commit', '-q', '-m', 'fix backfetch')
        teams.append_ledger_entry(
            root_sid,
            'role_reply',
            '已修复 limit <= 0 边界。\nRan 4 tests in 0.1s OK',
            role_id='2-1',
            meta={'permission_mode': 'write', 'action_mode': 'code', 'changed_files': ['src/backfetch.py']},
        )

        review_history = {
            'backfetch': {
                'binding_role_id': '2-2#review',
                'last_review_seq': rev1_seq,
                'review_count': 1,
                'verdict': 'REVISE',
                'reviewed_files': ['src/backfetch.py'],
                'head_sha': turn_start_head,
                'last_findings': 'P1: limit <= 0 未处理',
                'recorded_at': now - 650.0,
            },
        }
        used_bindings = set()
        ctx = team_orchestrator._prepare_review_step_context(
            self.board,
            root_sid,
            cwd,
            turn_start_seq,
            reviewer,
            None,
            brief='复审 backfetch 修复',
            slice_label='recheck-backfetch',
            scope_paths=['src/backfetch.py'],
            review_history=review_history,
            used_warm_bindings=used_bindings,
            turn_start_head=turn_start_head,
        )
        self.assertFalse(ctx['warm_reuse'])
        self.assertIsNone(ctx['warm_binding_id'])
        self.assertEqual(ctx['review_warm_skipped_reason'], 'cache_expired')
        self.assertEqual(ctx['review_round'], 2)
        self.assertEqual(ctx['rkey'], 'backfetch')
        self.assertIn('P1: limit <= 0 未处理', ctx['prior_review_findings'])
        self.assertIn('if limit <= 0:', ctx['diff_context'])
        self.assertNotIn('2-2#review', used_bindings)
        self.assertEqual(ctx['review_diff_mode'], 'function_context')
        self.assertEqual(ctx['review_tier'], 'light')
        self.assertEqual(ctx['step_role']['effort'], 'medium')

        # Recording a cache-expired round-2 REVISE must increment review_count to 2 monotonically
        hist_copy = {k: dict(v) for k, v in review_history.items()}
        team_orchestrator._record_review_history_entry(
            hist_copy,
            ctx['rkey'],
            {'seq': rev1_seq + 10, 'verdict': 'REVISE', 'clean_reply': '仍有边界遗漏', 'worker_binding_role_id': '2-2#review-fresh'},
            ctx['step_role'],
            warm_reuse=ctx['warm_reuse'],
            scope_paths=['src/backfetch.py'],
            reviewed_files=ctx['reviewed_files'],
            cwd=cwd,
        )
        self.assertEqual(hist_copy['backfetch']['review_count'], 2)
        self.assertEqual(hist_copy['backfetch']['binding_role_id'], '2-2#review-fresh')

        # 2) Heavy context (>= 100_000 tokens) idle > 420s -> also expired
        wsid_heavy = 'worker-heavy-ttl'
        self.board.sessions[wsid_heavy] = {
            'session_id': wsid_heavy,
            'provider': reviewer['host'],
            'context_tokens': 120_000,
            'last_activity_at': now - 450.0,
            'updated_at': now - 450.0,
        }
        teams.bind_worker_session(root_sid, '2-2#heavy', wsid_heavy, reviewer['host'], wsid_heavy)
        with teams._open_db(write=True) as conn:
            conn.execute('UPDATE team_workers SET updated_at=? WHERE root_session_id=?', (now - 450.0, root_sid))
        heavy_history = {
            'heavy-slice': {
                'binding_role_id': '2-2#heavy',
                'last_review_seq': rev1_seq,
                'review_count': 1,
                'verdict': 'REVISE',
                'reviewed_files': ['src/backfetch.py'],
                'head_sha': turn_start_head,
                'last_findings': 'P1: heavy context finding',
                'recorded_at': now - 450.0,
            },
        }
        heavy_ctx = team_orchestrator._prepare_review_step_context(
            self.board,
            root_sid,
            cwd,
            turn_start_seq,
            reviewer,
            None,
            brief='复审 heavy',
            slice_label='heavy-slice',
            scope_paths=['src/backfetch.py'],
            review_history=heavy_history,
            turn_start_head=turn_start_head,
        )
        self.assertFalse(heavy_ctx['warm_reuse'])
        self.assertEqual(heavy_ctx['review_warm_skipped_reason'], 'cache_expired')
        self.assertEqual(heavy_ctx['review_round'], 2)

        # Restore the stale backfetch binding: the heavy-context scenario refreshed its worker timestamp.
        with teams._open_db(write=True) as conn:
            conn.execute('UPDATE team_workers SET updated_at=? WHERE root_session_id=?', (now - 650.0, root_sid))
        # 3) End-to-end _run_dynamic_flow persists review_warm_skipped_reason, review_diff_mode, review_tier in ledger
        team_orchestrator._persist_recent_review_history(root_sid, review_history)
        coord_calls = {'n': 0}

        def fake_exec(role, full_prompt, _instr):
            if role['id'] == '3-1':
                coord_calls['n'] += 1
                if coord_calls['n'] == 1:
                    return (
                        '<tower-delegate to="2-2" mode="review" slice="recheck-backfetch" scope="src/backfetch.py">'
                        '复审 backfetch 修复</tower-delegate>'
                    ), 'coord-1'
                return '复审通过，全部完成。', 'coord-1'
            self.assertIn('当前为第 2 轮复审', full_prompt)
            self.assertIn('P1: limit <= 0 未处理', full_prompt)
            self.assertIn('前置客观验证回执', full_prompt)
            self.assertIn('Ran 4 tests in 0.1s OK', full_prompt)
            return '<tower-verdict status="PASS">已验证通过</tower-verdict>', 'rev-fresh-2'

        with patch.object(final_gate, 'classify_gate_mode', return_value='light'), \
             patch.object(final_gate, 'should_run_final_gate', return_value=True), \
             patch.object(final_gate, 'evaluate', return_value={
                 'verdict': 'PASS', 'summary': 'ok', 'hard_issues': [], 'item_updates': [],
             }):
            status = team_orchestrator._run_dynamic_flow(
                self.board,
                root_sid,
                cfg,
                roles['3-1'],
                '继续复审',
                user_goal='修复 backfetch',
                turn_start_seq=turn_start_seq,
                turn_user_text='继续复审',
                worker_executor=fake_exec,
                stop_event=Event(),
            )
        self.assertEqual(status, 'completed')
        rev_replies = [
            e for e in teams.list_ledger_entries(root_sid)
            if e['entry_kind'] == 'role_reply' and e['role_id'] == '2-2'
        ]
        self.assertTrue(rev_replies)
        meta = rev_replies[-1]['meta']
        self.assertFalse(bool(meta.get('review_warm_reuse')))
        self.assertEqual(meta.get('review_warm_skipped_reason'), 'cache_expired')
        self.assertEqual(meta.get('review_round'), 2)
        self.assertEqual(meta.get('review_diff_mode'), 'function_context')
        self.assertEqual(meta.get('review_tier'), 'light')
        self.assertFalse(meta.get('review_diff_truncated'))


class ObjectiveEvidenceAndDiffPacketTests(_ReviewOptTestCase):
    def test_collect_objective_evidence_filters_failed_and_review_and_prepends_in_packet(self):
        turn_start_head = self._init_git_repo()
        root_sid = 'evidence-root'
        cfg, roles = self._init_tiered_session(root_sid)
        reviewer = dict(roles['2-2'], action_mode='review')
        cwd = str(self.workspace)
        turn_start_seq = teams.append_ledger_entry(root_sid, 'user', '修改 fetch_items 并审查')

        # Modify middle of function so function_context includes signature & return
        (self.workspace / 'src' / 'backfetch.py').write_text(
            'def fetch_items(limit):\n'
            '    # line 1\n'
            '    # line 2\n'
            '    # line 3\n'
            '    # line 4\n'
            '    return list(range(max(0, limit)))\n',
            encoding='utf-8',
        )
        # Failed step (must be skipped)
        teams.append_ledger_entry(
            root_sid,
            'role_reply',
            'pytest failed: 1 failed\nRan 3 tests FAILED',
            role_id='2-1',
            meta={'action_mode': 'code', 'step_status': 'failed'},
        )
        # Review step (must be skipped)
        teams.append_ledger_entry(
            root_sid,
            'role_reply',
            'PASS test check ok',
            role_id='2-2',
            meta={'action_mode': 'review', 'review_gate': True},
        )
        # Passing coder + ops steps (must be included)
        teams.append_ledger_entry(
            root_sid,
            'role_reply',
            '已完成修改\nRan 8 tests in 0.2s OK\n0 failed',
            role_id='2-1',
            meta={'action_mode': 'code', 'permission_mode': 'write', 'changed_files': ['src/backfetch.py']},
        )
        teams.append_ledger_entry(
            root_sid,
            'role_reply',
            'make check-team-catalog 通过',
            role_id='1-2',
            meta={'action_mode': 'ops', 'permission_mode': 'write', 'changed_files': []},
        )

        ev = team_orchestrator._collect_review_objective_evidence(root_sid, turn_start_seq)
        self.assertIn('[@2-1 code]', ev)
        self.assertIn('Ran 8 tests in 0.2s OK', ev)
        self.assertIn('[@1-2 ops]', ev)
        self.assertIn('make check-team-catalog 通过', ev)
        self.assertNotIn('FAILED', ev)
        self.assertNotIn('[@2-2 review]', ev)

        ctx = team_orchestrator._prepare_review_step_context(
            self.board,
            root_sid,
            cwd,
            turn_start_seq,
            reviewer,
            None,
            brief='审查 fetch_items 变更',
            scope_paths=['src/backfetch.py'],
            review_history={},
            turn_start_head=turn_start_head,
        )
        self.assertEqual(ctx['review_diff_mode'], 'function_context')
        self.assertIn('前置客观验证回执', ctx['diff_context'])
        self.assertIn('def fetch_items(limit):', ctx['diff_context'])
        self.assertIn('Ran 8 tests in 0.2s OK', ctx['diff_context'])


class RiskTieredEffortAndCachePreservationTests(_ReviewOptTestCase):
    def test_risk_tiered_effort_and_antigravity_direct_warm_cache_preservation(self):
        turn_start_head = self._init_git_repo()
        root_sid = 'tier-routing-root'
        cfg, roles = self._init_tiered_session(root_sid)
        cwd = str(self.workspace)
        turn_start_seq = teams.append_ledger_entry(root_sid, 'user', '测试分级审查路由')

        # 1) Round-1 pure low-risk assets (tests/docs) -> light, effort downgraded to medium
        (self.workspace / 'tests').mkdir(parents=True, exist_ok=True)
        (self.workspace / 'tests' / 'test_backfetch.py').write_text('def test_ok():\n    assert True\n', encoding='utf-8')
        codex_reviewer = dict(roles['2-2'], host='codex', model='gpt-5.4', effort='high', action_mode='review')
        light_ctx = team_orchestrator._prepare_review_step_context(
            self.board,
            root_sid,
            cwd,
            turn_start_seq,
            codex_reviewer,
            ('gpt-5.4', 'high'),
            brief='审查纯单测改动',
            scope_paths=['tests/test_backfetch.py'],
            review_history={},
            turn_start_head=turn_start_head,
        )
        self.assertEqual(light_ctx['review_tier'], 'light')
        self.assertEqual(light_ctx['step_role']['effort'], 'medium')
        self.assertEqual(light_ctx['codex_options'][1], 'medium')

        # Round-1 production business code edit stays standard and routes to medium effort
        (self.workspace / 'src' / 'backfetch.py').write_text('def fetch_items(limit):\n    return [limit]\n', encoding='utf-8')
        (self.workspace / 'src' / 'bf_helper.py').write_text('HELPER_VER = 2\n', encoding='utf-8')
        std_ctx = team_orchestrator._prepare_review_step_context(
            self.board,
            root_sid,
            cwd,
            turn_start_seq,
            codex_reviewer,
            ('gpt-5.4', 'high'),
            brief='审查业务功能改动',
            scope_paths=['src/backfetch.py', 'src/bf_helper.py'],
            review_history={},
            turn_start_head=turn_start_head,
        )
        self.assertEqual(std_ctx['review_tier'], 'standard')
        self.assertEqual(std_ctx['step_role']['effort'], 'medium')
        self.assertEqual(std_ctx['codex_options'][1], 'medium')

        # Antigravity Gemini reviewer on standard tier -> heterogeneous gemini-4-neon-medium
        agy_std_reviewer = {
            'id': '2-2',
            'name': '高阶架构评审',
            'mention': '2-2',
            'host': 'antigravity',
            'harness': 'app',
            'model': 'gemini-4-neon-high',
            'effort': 'high',
            'permission_mode': 'read_only',
            'action_mode': 'review',
            'review_gate': True,
        }
        agy_std_ctx = team_orchestrator._prepare_review_step_context(
            self.board,
            root_sid,
            cwd,
            turn_start_seq,
            agy_std_reviewer,
            None,
            brief='审查业务功能改动',
            scope_paths=['src/backfetch.py', 'src/bf_helper.py'],
            review_history={},
            turn_start_head=turn_start_head,
        )
        self.assertEqual(agy_std_ctx['review_tier'], 'standard')
        self.assertEqual(agy_std_ctx['step_role']['host'], 'antigravity')
        self.assertEqual(agy_std_ctx['step_role']['model'], 'gemini-4-neon-medium')
        self.assertEqual(agy_std_ctx['step_role']['effort'], 'medium')

        # 2) Explicit effort='high' is never overridden even for light tier
        explicit_ctx = team_orchestrator._prepare_review_step_context(
            self.board,
            root_sid,
            cwd,
            turn_start_seq,
            codex_reviewer,
            ('gpt-5.4', 'high'),
            brief='审查纯单测改动',
            effort_override='high',
            scope_paths=['tests/test_backfetch.py'],
            review_history={},
            turn_start_head=turn_start_head,
        )
        self.assertEqual(explicit_ctx['review_tier'], 'light')
        self.assertEqual(explicit_ctx['step_role']['effort'], 'high')

        # 3) Security/desensitization edit -> deep, stays high
        (self.workspace / 'tatai' / 'core').mkdir(parents=True, exist_ok=True)
        (self.workspace / 'tatai' / 'core' / 'auth.py').write_text('def check_token(tok):\n    return bool(tok)\n', encoding='utf-8')
        deep_ctx = team_orchestrator._prepare_review_step_context(
            self.board,
            root_sid,
            cwd,
            turn_start_seq,
            codex_reviewer,
            ('gpt-5.4', 'high'),
            brief='审查 auth 与脱敏逻辑',
            scope_paths=['tatai/core/auth.py'],
            review_history={},
            turn_start_head=turn_start_head,
        )
        self.assertEqual(deep_ctx['review_tier'], 'deep')
        self.assertEqual(deep_ctx['step_role']['effort'], 'high')

        # 4) Antigravity direct warm reuse without sidecar preserves hot model instead of forcing rotation
        agy_reviewer = {
            'id': '2-2',
            'name': '高阶架构评审',
            'mention': '2-2',
            'host': 'antigravity',
            'harness': 'app',
            'model': 'gemini-4-neon-high',
            'effort': 'high',
            'permission_mode': 'read_only',
            'action_mode': 'review',
            'review_gate': True,
        }
        now = time.time()
        agy_history = {
            'bf-agy': {
                'binding_role_id': '2-2#review',
                'last_review_seq': turn_start_seq + 1,
                'review_count': 1,
                'verdict': 'REVISE',
                'reviewed_files': ['src/backfetch.py'],
                'head_sha': turn_start_head,
                'last_findings': 'P1: 需补充空值保护',
                'recorded_at': now - 20.0,
            },
        }
        with patch.object(
            team_orchestrator,
            'check_native_harness_ready',
            return_value=(True, '', {'direct': True, 'sidecar': False}),
        ):
            agy_warm_ctx = team_orchestrator._prepare_review_step_context(
                self.board,
                root_sid,
                cwd,
                turn_start_seq,
                agy_reviewer,
                None,
                brief='复审 backfetch',
                slice_label='bf-agy',
                scope_paths=['src/backfetch.py'],
                review_history=agy_history,
                worker_executor=None,
                turn_start_head=turn_start_head,
            )
        self.assertTrue(agy_warm_ctx['warm_reuse'])
        self.assertEqual(agy_warm_ctx['review_tier'], 'light')
        self.assertEqual(agy_warm_ctx['step_role']['model'], 'gemini-4-neon-high')
        self.assertFalse(agy_warm_ctx['step_role'].get('level_model_override'))

        # With sidecar enabled, Antigravity warm reuse can switch model cleanly
        with patch.object(
            team_orchestrator,
            'check_native_harness_ready',
            return_value=(True, '', {'direct': True, 'sidecar': True}),
        ):
            agy_sidecar_ctx = team_orchestrator._prepare_review_step_context(
                self.board,
                root_sid,
                cwd,
                turn_start_seq,
                agy_reviewer,
                None,
                brief='复审 backfetch',
                slice_label='bf-agy',
                scope_paths=['src/backfetch.py'],
                review_history=agy_history,
                worker_executor=None,
                turn_start_head=turn_start_head,
            )
        self.assertTrue(agy_sidecar_ctx['warm_reuse'])
        self.assertEqual(agy_sidecar_ctx['step_role']['model'], 'gemini-4-neon-medium')
        self.assertTrue(agy_sidecar_ctx['step_role'].get('level_model_override'))

    def test_antigravity_launch_records_and_updates_team_review_scope(self):
        root_sid = 'agy-scope-root'
        cfg, roles = self._init_tiered_session(root_sid)
        agy_reviewer = dict(roles['2-2'], host='antigravity', harness='cli', action_mode='review')
        self.board.sessions['w-agy-1'] = {
            'session_id': 'w-agy-1',
            'provider': 'antigravity',
            'endpoint': 'antigravity_cli',
            'native_session_id': 'native-agy-1',
        }
        team_orchestrator.antigravity_launches(self.board)['launch-1'] = {
            'session_id': 'w-agy-1',
            'cwd': str(self.workspace),
        }
        with patch.object(team_orchestrator.antigravity_launch, 'resolve_agy', return_value='/usr/bin/agy'), \
             patch.object(team_orchestrator, 'launch_antigravity_followup'):
            team_orchestrator._launch_or_resume_antigravity_worker(
                self.board,
                root_sid,
                agy_reviewer,
                str(self.workspace),
                '审查代码',
                '审查代码',
                [],
                {'worker_session_id': 'w-agy-1', 'native_session_id': 'native-agy-1'},
                harness_override='cli',
                scope_paths=['src/backfetch.py', 'src/bf_helper.py'],
            )
        launch_info = team_orchestrator.antigravity_launches(self.board)['launch-1']
        self.assertEqual(launch_info.get('team_review_scope'), ['src/backfetch.py', 'src/bf_helper.py'])

        # Non-review reuse clears stale team_review_scope
        non_rev = dict(roles['2-2'], host='antigravity', harness='cli', action_mode='research')
        with patch.object(team_orchestrator.antigravity_launch, 'resolve_agy', return_value='/usr/bin/agy'), \
             patch.object(team_orchestrator, 'launch_antigravity_followup'):
            team_orchestrator._launch_or_resume_antigravity_worker(
                self.board,
                root_sid,
                non_rev,
                str(self.workspace),
                '调研代码',
                '调研代码',
                [],
                {'worker_session_id': 'w-agy-1', 'native_session_id': 'native-agy-1'},
                harness_override='cli',
                scope_paths=['src/other.py'],
            )
        self.assertNotIn('team_review_scope', team_orchestrator.antigravity_launches(self.board)['launch-1'])


class ReviewPromptDisciplineTests(_ReviewOptTestCase):
    def test_review_prompt_includes_no_skill_read_function_context_and_monotone_convergence(self):
        root_sid = 'prompt-disc-root'
        cfg, roles = self._init_tiered_session(root_sid)
        reviewer = dict(roles['2-2'], action_mode='review', permission_mode='read_only', review_gate=True)
        prompt, _ = teams.build_worker_prompt_with_delta(
            root_sid,
            cfg,
            reviewer,
            '复审修复切片',
            action_mode='review',
            review_diff_context='代码差异（git diff --function-context）：\n+return []',
            review_warm_reuse=False,
            review_round=2,
            prior_review_findings='P1: foo.py:12 缺判空',
        )
        self.assertIn('SKILL.md', prompt)
        self.assertIn('严禁读取任何外部技能手册', prompt)
        self.assertIn('当差异包已内置完整函数级上下文且未截断时', prompt)
        self.assertIn('当前为第 2 轮复审，严格遵循单调收敛原则', prompt)
        self.assertIn('P1: foo.py:12 缺判空', prompt)
        self.assertNotIn('同轮热复审纪律', prompt)

    def test_review_prompt_guardrails_for_truncated_complete_and_snapshot_incremental(self):
        root_sid = 'prompt-guardrails-root'
        cfg, roles = self._init_tiered_session(root_sid)
        reviewer = dict(roles['2-2'], action_mode='review', permission_mode='read_only', review_gate=True)

        p_trunc, _ = teams.build_worker_prompt_with_delta(
            root_sid,
            cfg,
            reviewer,
            '审查大变更',
            action_mode='review',
            review_diff_context='变更统计（git diff --stat）：\n src/a.py | 900 +++\n...',
            review_diff_truncated=True,
            review_round=1,
        )
        self.assertIn('差异包截断边界：严禁通读整文件源码', p_trunc)
        self.assertNotIn('工具读取收敛：差异包已完整包含本片改动', p_trunc)

        p_full, _ = teams.build_worker_prompt_with_delta(
            root_sid,
            cfg,
            reviewer,
            '复审小改点',
            action_mode='review',
            review_diff_context='代码差异（git diff --function-context）：\n+return []',
            review_diff_truncated=False,
            review_snapshot_incremental=True,
            review_round=2,
            prior_review_findings='P1: missing guard',
        )
        self.assertIn('工具读取收敛：差异包已完整包含本片改动', p_full)
        self.assertNotIn('差异包截断边界：严禁通读整文件源码', p_full)
        self.assertIn('当前差异包已基于上一轮审查快照自动提取为纯增量 diff', p_full)

        p_round2_no_snap, _ = teams.build_worker_prompt_with_delta(
            root_sid,
            cfg,
            reviewer,
            '复审非快照',
            action_mode='review',
            review_diff_context='代码差异（git diff --function-context）：\n+return []',
            review_diff_truncated=False,
            review_snapshot_incremental=False,
            review_round=2,
        )
        self.assertNotIn('当前差异包已基于上一轮审查快照自动提取为纯增量 diff', p_round2_no_snap)


class SnapshotIncrementalAndLowRiskShardingTests(_ReviewOptTestCase):
    def test_uncommitted_round1_to_round2_snapshot_incremental_rereview_after_cache_expired(self):
        turn_start_head = self._init_git_repo()
        # Commit baseline src/engine.py so Round-1 edit is a large uncommitted delta
        (self.workspace / 'src' / 'engine.py').write_text(
            'def run_engine(items):\n    return len(items)\n',
            encoding='utf-8',
        )
        _git(self.workspace, 'add', 'src/engine.py')
        _git(self.workspace, 'commit', '-q', '-m', 'add engine baseline')
        turn_start_head = team_orchestrator._git_head_sha(str(self.workspace))

        root_sid = 'snap-inc-root'
        cfg, roles = self._init_tiered_session(root_sid)
        cwd = str(self.workspace)
        turn_start_seq = teams.append_ledger_entry(root_sid, 'user', '实现 engine 大改并审查')

        # Round 1: uncommitted 160-line edit in src/engine.py + uncommitted untracked file
        r1_lines = ['def round1_helper():', '    total = 0']
        r1_lines.extend(f'    total += {i}  # round1_body_{i}' for i in range(160))
        r1_lines.extend(['    return total', '', 'def run_engine(items):', '    return round1_helper() + len(items)'])
        (self.workspace / 'src' / 'engine.py').write_text('\n'.join(r1_lines) + '\n', encoding='utf-8')
        (self.workspace / 'src' / 'untracked_note.py').write_text(
            '\n'.join(f'NOTE_{i} = {i}' for i in range(95)) + '\n',
            encoding='utf-8',
        )
        teams.append_ledger_entry(
            root_sid,
            'role_reply',
            '已完成 Round 1 编码',
            role_id='2-1',
            meta={
                'permission_mode': 'write',
                'action_mode': 'code',
                'changed_files': ['src/engine.py', 'src/untracked_note.py'],
            },
        )

        codex_reviewer = dict(roles['2-2'], host='codex', model='gpt-5.4', effort='high', action_mode='review')
        r1_ctx = team_orchestrator._prepare_review_step_context(
            self.board,
            root_sid,
            cwd,
            turn_start_seq,
            codex_reviewer,
            ('gpt-5.4', 'high'),
            brief='一审 engine',
            slice_label='engine',
            scope_paths=['src/engine.py', 'src/untracked_note.py'],
            review_history={},
            turn_start_head=turn_start_head,
        )
        self.assertEqual(r1_ctx['review_round'], 1)
        self.assertFalse(r1_ctx['review_snapshot_incremental'])

        rev1_seq = teams.append_ledger_entry(
            root_sid,
            'role_reply',
            '<tower-verdict>REVISE</tower-verdict> P1: items 为空时需校验',
            role_id='2-2',
            meta={'review_gate': True, 'verdict': 'REVISE'},
        )
        review_history = {}
        team_orchestrator._record_review_history_entry(
            review_history,
            r1_ctx['rkey'],
            {
                'seq': rev1_seq,
                'verdict': 'REVISE',
                'clean_reply': 'P1: items 为空时需校验',
                'worker_binding_role_id': '2-2#review',
            },
            r1_ctx['step_role'],
            scope_paths=['src/engine.py', 'src/untracked_note.py'],
            reviewed_files=r1_ctx['reviewed_files'],
            cwd=cwd,
        )
        snap_sha = review_history['engine'].get('snapshot_tree_sha', '')
        self.assertRegex(snap_sha, r'^[0-9a-f]{40}$')

        # Without git commit: make a small 5-line Round-2 fix in src/engine.py; leave untracked_note.py unchanged
        r2_lines = ['def round1_helper():', '    total = 0']
        r2_lines.extend(f'    total += {i}  # round1_body_{i}' for i in range(160))
        r2_lines.extend([
            '    return total',
            '',
            'def run_engine(items):',
            '    if not items:  # round2_fix_guard',
            '        return 0  # round2_fix_zero',
            '    # round2_fix_tail',
            '    return round1_helper() + len(items)',
        ])
        (self.workspace / 'src' / 'engine.py').write_text('\n'.join(r2_lines) + '\n', encoding='utf-8')
        teams.append_ledger_entry(
            root_sid,
            'role_reply',
            '已修复 items 空值校验',
            role_id='2-1',
            meta={
                'permission_mode': 'write',
                'action_mode': 'code',
                'changed_files': ['src/engine.py'],
            },
        )

        # Simulate cache_expired (> 600s idle)
        now = time.time()
        review_history['engine']['recorded_at'] = now - 650.0
        self.board.sessions['w-snap-stale'] = {
            'session_id': 'w-snap-stale',
            'provider': 'codex',
            'context_tokens': 10_000,
            'last_activity_at': now - 650.0,
            'updated_at': now - 650.0,
        }
        teams.bind_worker_session(root_sid, '2-2#review', 'w-snap-stale', 'codex', 'w-snap-stale')
        with teams._open_db(write=True) as conn:
            conn.execute('UPDATE team_workers SET updated_at=? WHERE root_session_id=?', (now - 650.0, root_sid))

        r2_codex = team_orchestrator._prepare_review_step_context(
            self.board,
            root_sid,
            cwd,
            turn_start_seq,
            codex_reviewer,
            ('gpt-5.4', 'high'),
            brief='二审 engine 修复',
            slice_label='recheck-engine',
            scope_paths=['src/engine.py', 'src/untracked_note.py'],
            review_history=review_history,
            turn_start_head=turn_start_head,
        )
        self.assertFalse(r2_codex['warm_reuse'])
        self.assertEqual(r2_codex['review_warm_skipped_reason'], 'cache_expired')
        self.assertEqual(r2_codex['review_round'], 2)
        self.assertTrue(r2_codex['review_snapshot_incremental'])
        self.assertTrue(r2_codex['step_role'].get('review_snapshot_incremental'))
        self.assertIn('round2_fix_guard', r2_codex['diff_context'])
        self.assertIn('round2_fix_tail', r2_codex['diff_context'])
        self.assertNotIn('round1_body_100', r2_codex['diff_context'])
        self.assertNotIn('NOTE_50', r2_codex['diff_context'])
        self.assertEqual(r2_codex['review_tier'], 'light')
        self.assertEqual(r2_codex['step_role']['effort'], 'medium')
        self.assertEqual(r2_codex['codex_options'][1], 'medium')
        self.assertTrue(team_orchestrator._role_routing_metadata(r2_codex['step_role']).get('review_snapshot_incremental'))

        # Verify Antigravity also downgrades cleanly to gemini-4-neon-medium on cache_expired Round 2
        agy_reviewer = {
            'id': '2-2',
            'name': '高阶架构评审',
            'mention': '2-2',
            'host': 'antigravity',
            'harness': 'app',
            'model': 'gemini-4-neon-high',
            'effort': 'high',
            'permission_mode': 'read_only',
            'action_mode': 'review',
            'review_gate': True,
        }
        self.board.sessions['w-agy-stale'] = {
            'session_id': 'w-agy-stale',
            'provider': 'antigravity',
            'context_tokens': 10_000,
            'last_activity_at': now - 650.0,
            'updated_at': now - 650.0,
        }
        teams.bind_worker_session(root_sid, '2-2#agy-rev', 'w-agy-stale', 'antigravity', 'w-agy-stale')
        with teams._open_db(write=True) as conn:
            conn.execute('UPDATE team_workers SET updated_at=? WHERE root_session_id=?', (now - 650.0, root_sid))
        agy_hist = {
            'engine': dict(review_history['engine'], binding_role_id='2-2#agy-rev'),
        }
        r2_agy = team_orchestrator._prepare_review_step_context(
            self.board,
            root_sid,
            cwd,
            turn_start_seq,
            agy_reviewer,
            None,
            brief='二审 engine 修复',
            slice_label='recheck-engine',
            scope_paths=['src/engine.py', 'src/untracked_note.py'],
            review_history=agy_hist,
            turn_start_head=turn_start_head,
        )
        self.assertFalse(r2_agy['warm_reuse'])
        self.assertEqual(r2_agy['review_warm_skipped_reason'], 'cache_expired')
        self.assertTrue(r2_agy['review_snapshot_incremental'])
        self.assertEqual(r2_agy['review_tier'], 'light')
        self.assertEqual(r2_agy['step_role']['effort'], 'medium')
        self.assertEqual(r2_agy['step_role']['model'], 'gemini-4-neon-medium')

    def test_low_risk_shard_separation_in_expand_auto_review_shards(self):
        turn_start_head = self._init_git_repo()
        root_sid = 'low-risk-shard-root'
        cfg, roles = self._init_tiered_session(root_sid)
        cwd = str(self.workspace)
        turn_start_seq = teams.append_ledger_entry(root_sid, 'user', '批量修改业务与测试文档并审查')

        (self.workspace / 'tests').mkdir(parents=True, exist_ok=True)
        (self.workspace / 'docs').mkdir(parents=True, exist_ok=True)
        prod_files = ['src/backfetch.py', 'src/bf_helper.py', 'src/maintainer.py']
        for idx, rel in enumerate(prod_files):
            body = '\n'.join(f'VAR_{idx}_{j} = {j}  # production logic line {j}' for j in range(180))
            (self.workspace / rel).write_text(body + '\n', encoding='utf-8')
        low_files = ['tests/test_a.py', 'tests/test_b.py', 'docs/guide.md']
        for idx, rel in enumerate(low_files):
            body = '\n'.join(f'# low risk line {idx}_{j} for test or documentation' for j in range(120))
            (self.workspace / rel).write_text(body + '\n', encoding='utf-8')

        all_files = [*prod_files, *low_files]
        teams.append_ledger_entry(
            root_sid,
            'role_reply',
            '已完成业务与单测文档修改',
            role_id='2-1',
            meta={'permission_mode': 'write', 'action_mode': 'code', 'changed_files': all_files},
        )

        reviewer = dict(roles['2-2'], host='codex', model='gpt-5.4', effort='high', action_mode='review')
        delegations = [(
            reviewer,
            '审查全部分片修改',
            False,
            None,
            False,
            None,
            {'scope': all_files, 'slice': 'all-changes'},
            {'action_mode': 'review'},
        )]
        expanded = team_orchestrator._expand_oversized_review_delegations(
            delegations,
            root_sid=root_sid,
            turn_start_seq=turn_start_seq,
            cwd=cwd,
            turn_start_head=turn_start_head,
            review_history={},
        )
        self.assertGreaterEqual(len(expanded), 2)
        shard_scopes = [item[6]['scope'] for item in expanded]
        # Verify production files and low-risk files are never mixed in the same shard
        has_prod_shard = False
        has_low_shard = False
        for scope in shard_scopes:
            is_low_only = all(team_orchestrator._is_low_risk_asset_path(p) for p in scope)
            has_any_low = any(team_orchestrator._is_low_risk_asset_path(p) for p in scope)
            if is_low_only:
                has_low_shard = True
            else:
                self.assertFalse(has_any_low, f'Mixed low-risk and production paths in shard: {scope}')
                has_prod_shard = True
            ctx = team_orchestrator._prepare_review_step_context(
                self.board,
                root_sid,
                cwd,
                turn_start_seq,
                reviewer,
                ('gpt-5.4', 'high'),
                brief='审查分片',
                scope_paths=scope,
                review_history={},
                turn_start_head=turn_start_head,
            )
            if is_low_only:
                self.assertEqual(ctx['review_tier'], 'light')
                self.assertEqual(ctx['step_role']['effort'], 'medium')
            else:
                self.assertIn(ctx['review_tier'], ('standard', 'deep'))
                self.assertEqual(ctx['step_role']['effort'], 'high')
        self.assertTrue(has_prod_shard)
        self.assertTrue(has_low_shard)

    def test_pure_low_risk_light_review_offloads_to_aiden_while_prod_stays_heterogeneous_gemini(self):
        turn_start_head = self._init_git_repo()
        root_sid = 'aiden-light-review-offload'
        cfg, roles = self._init_tiered_session(root_sid)
        cwd = str(self.workspace)
        turn_start_seq = teams.append_ledger_entry(root_sid, 'user', '审查文档与业务代码')

        # Verify expanded _is_low_risk_asset_path boundaries
        for low_p in ('docs/guide.mdx', 'assets/logo.svg', 'README', 'CHANGELOG', 'README.md', 'CHANGELOG.md', 'tests/test_a.py'):
            self.assertTrue(team_orchestrator._is_low_risk_asset_path(low_p), f'Expected low-risk: {low_p}')
        for high_or_prod in ('README.py', 'CHANGELOG.sh', 'scripts/deploy.sh', '.github/workflows/ci.yml', 'package-lock.json', 'tatai/core/auth.py', 'src/backfetch.py'):
            self.assertFalse(team_orchestrator._is_low_risk_asset_path(high_or_prod), f'Expected non-low-risk: {high_or_prod}')

        (self.workspace / 'docs').mkdir(parents=True, exist_ok=True)
        (self.workspace / 'assets').mkdir(parents=True, exist_ok=True)
        (self.workspace / 'docs' / 'guide.mdx').write_text('# Guide\nHello\n', encoding='utf-8')
        (self.workspace / 'assets' / 'logo.svg').write_text('<svg/>', encoding='utf-8')
        (self.workspace / 'README').write_text('Tower README\n', encoding='utf-8')
        (self.workspace / 'src' / 'backfetch.py').write_text('def fetch_items(limit):\n    return [limit]\n', encoding='utf-8')
        (self.workspace / 'tatai' / 'core').mkdir(parents=True, exist_ok=True)
        (self.workspace / 'tatai' / 'core' / 'auth.py').write_text('def auth():\n    return True\n', encoding='utf-8')

        agy_reviewer = dict(
            roles['2-2'],
            host='antigravity',
            harness='app',
            model='gemini-4-neon-high',
            effort='high',
            action_mode='review',
            review_gate=True,
        )
        healthy_route = {
            'model': 'aiden_gw/gpt-6.1-sol',
            'wire_model': 'gpt-6.1-sol',
            'provider': app_server_bridge.AIDEN_GW_PROVIDER,
            'tier': 'aiden_primary',
            'fallback_from': None,
            'reason': 'aiden_primary_available',
        }

        with patch.object(team_orchestrator, '_is_codex_cli_available', return_value=True), \
             patch.object(app_server_bridge, 'resolve_aiden_61_route', return_value=healthy_route):
            # 1. Pure low-risk Round 1 light review -> offloads to Aiden 6.1
            light_ctx = team_orchestrator._prepare_review_step_context(
                self.board, root_sid, cwd, turn_start_seq, agy_reviewer, None,
                brief='审查文档与矢量图',
                scope_paths=['docs/guide.mdx', 'assets/logo.svg', 'README'],
                review_history={}, turn_start_head=turn_start_head,
            )
            self.assertEqual(light_ctx['review_tier'], 'light')
            self.assertEqual(light_ctx['step_role']['host'], 'codex')
            self.assertEqual(light_ctx['step_role']['harness'], 'cli')
            self.assertEqual(light_ctx['step_role']['model'], 'aiden_gw/gpt-6.1-sol')
            self.assertEqual(light_ctx['step_role']['effort'], 'medium')
            self.assertEqual(light_ctx['step_role']['worker_binding_role_id'], '2-2#review#aiden-light')
            self.assertTrue(light_ctx['step_role'].get('review_aiden_offloaded'))
            self.assertEqual(light_ctx['step_role'].get('aiden_route_tier'), 'aiden_primary')
            self.assertEqual(light_ctx['codex_options'], ('aiden_gw/gpt-6.1-sol', 'medium'))
            routing_meta = team_orchestrator._role_routing_metadata(light_ctx['step_role'])
            self.assertTrue(routing_meta.get('review_aiden_offloaded'))

            # 2. Mixed prod + low-risk (or pure prod) standard review -> NEVER offloads, stays heterogeneous Gemini neon-medium!
            std_ctx = team_orchestrator._prepare_review_step_context(
                self.board, root_sid, cwd, turn_start_seq, agy_reviewer, None,
                brief='审查业务功能与文档',
                scope_paths=['src/backfetch.py', 'docs/guide.mdx'],
                review_history={}, turn_start_head=turn_start_head,
            )
            self.assertEqual(std_ctx['review_tier'], 'standard')
            self.assertEqual(std_ctx['step_role']['host'], 'antigravity')
            self.assertEqual(std_ctx['step_role']['model'], 'gemini-4-neon-medium')
            self.assertEqual(std_ctx['step_role']['effort'], 'medium')
            self.assertFalse(std_ctx['step_role'].get('review_aiden_offloaded'))

            # 3. Deep review -> NEVER offloads, stays heterogeneous Gemini neon-high!
            deep_ctx = team_orchestrator._prepare_review_step_context(
                self.board, root_sid, cwd, turn_start_seq, agy_reviewer, None,
                brief='审查鉴权模块',
                scope_paths=['tatai/core/auth.py'],
                review_history={}, turn_start_head=turn_start_head,
            )
            self.assertEqual(deep_ctx['review_tier'], 'deep')
            self.assertEqual(deep_ctx['step_role']['host'], 'antigravity')
            self.assertEqual(deep_ctx['step_role']['model'], 'gemini-4-neon-high')
            self.assertEqual(deep_ctx['step_role']['effort'], 'high')
            self.assertFalse(deep_ctx['step_role'].get('review_aiden_offloaded'))

            # 4. Round >= 2 rereview_micro of prod code -> stays on Gemini neon-medium, NEVER offloads!
            r2_hist = {
                'bf-slice': {
                    'binding_role_id': '2-2#review',
                    'last_review_seq': turn_start_seq + 1,
                    'review_count': 1,
                    'verdict': 'REVISE',
                    'reviewed_files': ['src/backfetch.py'],
                    'head_sha': turn_start_head,
                    'last_findings': 'P1: check limit',
                    'recorded_at': time.time() - 700.0,
                },
            }
            r2_ctx = team_orchestrator._prepare_review_step_context(
                self.board, root_sid, cwd, turn_start_seq, agy_reviewer, None,
                brief='复审 backfetch', slice_label='bf-slice',
                scope_paths=['src/backfetch.py'],
                review_history=r2_hist, turn_start_head=turn_start_head,
            )
            self.assertEqual(r2_ctx['review_tier'], 'light')
            self.assertEqual(r2_ctx['review_round'], 2)
            self.assertEqual(r2_ctx['step_role']['host'], 'antigravity')
            self.assertEqual(r2_ctx['step_role']['model'], 'gemini-4-neon-medium')
            self.assertFalse(r2_ctx['step_role'].get('review_aiden_offloaded'))

        # 5. When Aiden GW is unavailable, light review stays on Gemini neon-medium & records aiden_unavailable_reason
        unavailable_route = {
            'model': 'gpt-6.2-sol',
            'wire_model': 'gpt-6.2-sol',
            'provider': None,
            'tier': 'official',
            'fallback_from': None,
            'reason': 'aiden_gw_unavailable',
            'aiden_unavailable_reason': 'aiden_gw_unavailable',
        }
        with patch.object(team_orchestrator, '_is_codex_cli_available', return_value=True), \
             patch.object(app_server_bridge, 'resolve_aiden_61_route', return_value=unavailable_route):
            unavail_ctx = team_orchestrator._prepare_review_step_context(
                self.board, root_sid, cwd, turn_start_seq, agy_reviewer, None,
                brief='审查文档',
                scope_paths=['docs/guide.mdx'],
                review_history={}, turn_start_head=turn_start_head,
            )
            self.assertEqual(unavail_ctx['step_role']['host'], 'antigravity')
            self.assertEqual(unavail_ctx['step_role']['model'], 'gemini-4-neon-medium')
            self.assertEqual(unavail_ctx['step_role'].get('aiden_unavailable_reason'), 'aiden_gw_unavailable')
            self.assertFalse(unavail_ctx['step_role'].get('review_aiden_offloaded'))

        # 6. Pure low-risk Round 1 light review STILL offloads to Aiden 6.1 on a fresh session even when aiden_gemini switch is ON,
        # while prod standard/deep reviews stay on Antigravity Gemini!
        teams.update_team_state(root_sid, aiden_degraded_channels=[], aiden_degraded_models=[])
        with patch.object(team_orchestrator, '_is_codex_cli_available', return_value=True), \
             patch.object(app_server_bridge, 'resolve_aiden_61_route', return_value=healthy_route):
            light_on_ctx = team_orchestrator._prepare_review_step_context(
                self.board, root_sid, cwd, turn_start_seq, agy_reviewer, None,
                brief='审查文档与矢量图',
                scope_paths=['docs/guide.mdx', 'assets/logo.svg', 'README'],
                review_history={}, turn_start_head=turn_start_head,
            )
            self.assertEqual(light_on_ctx['review_tier'], 'light')
            self.assertEqual(light_on_ctx['step_role']['host'], 'codex')
            self.assertEqual(light_on_ctx['step_role']['model'], 'aiden_gw/gpt-6.1-sol')
            self.assertTrue(light_on_ctx['step_role'].get('review_aiden_offloaded'))

            std_on_ctx = team_orchestrator._prepare_review_step_context(
                self.board, root_sid, cwd, turn_start_seq, agy_reviewer, None,
                brief='审查业务功能',
                scope_paths=['src/backfetch.py'],
                review_history={}, turn_start_head=turn_start_head,
            )
            self.assertEqual(std_on_ctx['review_tier'], 'standard')
            self.assertEqual(std_on_ctx['step_role']['host'], 'antigravity')
            self.assertEqual(std_on_ctx['step_role']['model'], 'gemini-4-neon-medium')
            self.assertFalse(std_on_ctx['step_role'].get('review_aiden_offloaded'))


class PlanBOrchestrationFixesTests(_ReviewOptTestCase):
    def test_collect_review_objective_evidence_strips_delegate_blocks(self):
        root_sid = 'strip-delegate-evidence-root'
        self._init_tiered_session(root_sid)
        turn_start_seq = teams.append_ledger_entry(root_sid, 'user', '修复并审查')
        teams.append_ledger_entry(
            root_sid,
            'role_reply',
            (
                '改动后脚本语法检查通过，等待取证与审查。\n'
                '<tower-delegate to="operator" mode="ops" parallel="false">\n'
                '请执行浏览器截图并回报控制台输出。\n'
                '</tower-delegate>\n'
                '<tower-delegate to="2-2" mode="review" parallel="false">\n'
                '结论格式：给出 PASS 或 REVISE。REVISE 只列阻塞问题。\n'
                '</tower-delegate>'
            ),
            role_id='2-2',
            meta={'permission_mode': 'write', 'is_coordinator': True, 'delegated_to': ['operator', '2-2']},
        )
        ev = team_orchestrator._collect_review_objective_evidence(root_sid, turn_start_seq)
        self.assertIn('改动后脚本语法检查通过', ev)
        self.assertNotIn('结论格式：给出 PASS 或 REVISE', ev)

    def test_review_prompt_handles_fallback_diff_mode_and_visual_reviewer_skills(self):
        root_sid = 'fallback-visual-review-root'
        cfg, roles = self._init_tiered_session(root_sid)
        ui_reviewer = {
            'id': 'ui-reviewer',
            'mention': 'ui-reviewer',
            'name': '视觉审查官',
            'host': 'claude',
            'harness': 'cli',
            'model': 'opus',
            'effort': 'high',
            'level': '1-2',
            'permission_mode': 'read_only',
            'review_gate': True,
            'can_delegate': False,
            'action_mode': 'review',
            'prompt': '可调用 jofun-app、ui-ux-pro-max 技能作为审查标准。',
        }
        fallback_prompt, _ = teams.build_worker_prompt_with_delta(
            root_sid,
            cfg,
            ui_reviewer,
            '审查动画截图',
            action_mode='review',
            review_diff_context='本单变更文件列表（未获取 git diff，按归因路径汇总）：\n- pelican-yu7.html',
            review_diff_truncated=False,
            review_diff_mode='fallback',
            review_round=1,
        )
        self.assertNotIn('严禁读取任何外部技能手册', fallback_prompt)
        self.assertNotIn('工具读取收敛：差异包已完整包含本片改动', fallback_prompt)
        self.assertIn('非 Git 差异兜底边界', fallback_prompt)

        # Standard code reviewer still retains skill prohibition and complete-diff convergence when not fallback
        code_reviewer = dict(roles['2-2'], action_mode='review', permission_mode='read_only', review_gate=True)
        code_prompt, _ = teams.build_worker_prompt_with_delta(
            root_sid,
            cfg,
            code_reviewer,
            '审查代码',
            action_mode='review',
            review_diff_context='代码差异（git diff --function-context）：\n+return 1',
            review_diff_truncated=False,
            review_diff_mode='function_context',
            review_round=1,
        )
        self.assertIn('严禁读取任何外部技能手册', code_prompt)
        self.assertIn('工具读取收敛：差异包已完整包含本片改动', code_prompt)

    def test_serial_delegation_short_circuits_downstream_on_failed_prerequisite(self):
        self._init_git_repo()
        root_sid = 'serial-short-circuit-root'
        cfg, roles = self._init_tiered_session(root_sid, gate_enabled=False)
        cfg['sync_auto_review'] = True
        turn_start_seq = teams.append_ledger_entry(root_sid, 'user', '串行取证并审查')

        calls = []
        coord_prompts = []

        def fake_exec(role, full_prompt, instr, **kwargs):
            calls.append(role['id'])
            if role['id'] == '3-1':
                coord_prompts.append(instr)
                if len(coord_prompts) == 1:
                    return (
                        '<tower-delegate to="operator" mode="ops" slice="浏览器截图" parallel="false">先截图</tower-delegate>'
                        '<tower-delegate to="2-2" mode="review" slice="视觉审查" parallel="false">再审查</tower-delegate>'
                    ), 'coord-1'
                if len(coord_prompts) == 2:
                    # After short-circuit, retry operator (now ok) + review
                    return (
                        '<tower-delegate to="operator" mode="ops" slice="复测截图" parallel="false">复测截图</tower-delegate>'
                        '<tower-delegate to="2-2" mode="review" slice="复审" parallel="false">复审</tower-delegate>'
                    ), 'coord-1'
                return '复测与复审全部通过。', 'coord-1'
            if role['id'] == 'operator':
                if '复测截图' in instr:
                    return '截图已完成。\n<tower-step-status>ok</tower-step-status>', 'op-1'
                return '页面打开失败，未产出截图。\n<tower-step-status>failed</tower-step-status>', 'op-1'
            if role['id'] == '2-2':
                return '<tower-verdict status="PASS">复审通过</tower-verdict>', 'rev-1'
            return 'ok', 'other-1'

        status = team_orchestrator._run_dynamic_flow(
            self.board, root_sid, cfg, roles['3-1'], '串行取证并审查',
            user_goal='串行取证并审查', turn_start_seq=turn_start_seq,
            turn_user_text='串行取证并审查', worker_executor=fake_exec, stop_event=Event(),
        )
        self.assertEqual(status, 'completed')
        # First wave: 3-1 -> operator (failed) -> short-circuits 2-2 -> back to 3-1;
        # Second wave: 3-1 -> operator (ok) -> 2-2 (PASS) -> 3-1 final
        self.assertEqual(calls, ['3-1', 'operator', '3-1', 'operator', '2-2', '3-1'])
        self.assertIn('串行委派已熔断', coord_prompts[1])
        self.assertIn('@2-2（视觉审查）', coord_prompts[1])


class ArchiveEntryPreflightRegressionTests(_ReviewOptTestCase):
    def _flow(self, sid, cfg, worker, **kwargs):
        cfg = teams.validate_team_config(cfg)
        teams.enable_team_session(sid, cfg, virtual_root=True)
        self.board.sessions[sid] = {'session_id': sid, 'provider': 'codex',
                                   'cwd': str(self.workspace), 'status': 'running'}
        return cfg, cfg['roles'][0]

    def test_existing_worker_preflight_precedes_first_model_call_and_fails_open(self):
        for scenario in ('context', 'block', 'trivial', 'error', 'settled'):
            with self.subTest(scenario=scenario):
                sid, wsid = 'preflight-' + scenario, 'existing-' + scenario
                cfg = teams.daily_dev_preset()
                cfg.update(max_hops=1, final_gate={'enabled': False})
                cfg['roles'] = [r for r in cfg['roles'] if r['id'] in {'lead', 'researcher'}]
                cfg['roles'][0].update(host='codex', harness='cli', model='aiden_gw/gpt-6.1-sol')
                cfg, role = self._flow(sid, cfg, None)
                self.board.sessions[wsid] = {'session_id': wsid, 'provider': 'codex',
                                             'cwd': str(self.workspace), 'status': 'completed'}
                teams.bind_worker_session(sid, role['id'], wsid, 'codex', wsid)
                events = []
                def needs(*args, **kwargs):
                    events.append('check')
                    return scenario != 'settled'
                def probe(*args, **kwargs):
                    events.append('probe')
                    if scenario == 'error':
                        raise TimeoutError('optional service unavailable')
                    return {'context': '当前 codex 原对话的正式会话 ID：abc-123。'} if scenario == 'trivial' else {
                        scenario: '请选择绑定问题档案' if scenario == 'block' else '已有定向调查证据'}
                def executor(r, full_prompt, instruction):
                    events.append('model')
                    if scenario in {'context', 'block'}:
                        self.assertIn('开工前问题档案上下文', instruction)
                        self.assertIn('结构化提问工具', instruction)
                    else:
                        self.assertNotIn('开工前问题档案上下文', instruction)
                    return '核对完成', wsid
                with patch.object(team_orchestrator, '_should_call_archive_bridge', return_value=True), \
                     patch.object(team_orchestrator.hook_bridge, 'needs_entry_policy_preflight', side_effect=needs), \
                     patch.object(team_orchestrator.hook_bridge, 'probe_entry_policy', side_effect=probe), \
                     patch.object(archive_bridge, 'notify_worker_delegation'):
                    status = team_orchestrator._run_dynamic_flow(
                        self.board, sid, cfg, role, '看下状态', user_goal='看下状态',
                        turn_user_text='看下状态', worker_executor=executor)
                self.assertEqual(status, 'completed')
                self.assertEqual(events, ['check', 'model'] if scenario == 'settled' else ['check', 'probe', 'model'])

    def test_fallback_context_retry_reuses_in_turn_session_and_counts_discarded_segment(self):
        sid, wsid = 'fallback-preflight', 'fallback-worker'
        cfg = teams.daily_dev_preset()
        cfg.update(max_hops=1, final_gate={'enabled': False})
        cfg['roles'] = [r for r in cfg['roles'] if r['id'] in {'lead', 'researcher'}]
        cfg['roles'][0].update(host='codex', harness='cli', model='aiden_gw/gpt-6.1-sol')
        cfg, role = self._flow(sid, cfg, None)
        events, preserve_flags = [], []
        original = team_orchestrator._execute_role_step
        def step(*args, **kwargs):
            preserve_flags.append(kwargs.get('preserve_in_turn_session'))
            result = original(*args, **kwargs)
            self.assertFalse(result['reply_meta'].get('session_rotated'))
            result['reply_meta']['turn_metrics'] = {'duration_ms': 10, 'tokens': 20}
            return result
        def executor(r, p, instruction):
            events.append(instruction)
            if len(events) == 1:
                self.board.sessions[wsid] = {'session_id': wsid, 'provider': 'codex',
                    'cwd': str(self.workspace), 'status': 'completed', 'context_tokens': 400_000,
                    'last_activity_at': time.time() - 1200}
                return '待补档案的原调查草稿', wsid
            self.assertIn('结单前补取到以下问题档案上下文', instruction)
            self.assertEqual(len(events), 2)
            return '结合原调查完成最终回复', wsid
        with patch.object(team_orchestrator, '_should_call_archive_bridge', return_value=True), \
             patch.object(team_orchestrator.hook_bridge, 'needs_entry_policy_preflight', return_value=True), \
             patch.object(team_orchestrator.hook_bridge, 'probe_entry_policy', return_value={'context': '请确认档案绑定'}), \
             patch.object(archive_bridge, 'notify_worker_delegation'), \
             patch.object(team_orchestrator, '_execute_role_step', side_effect=step):
            status = team_orchestrator._run_dynamic_flow(
                self.board, sid, cfg, role, '看状态', user_goal='看状态',
                turn_user_text='看状态', worker_executor=executor)
        self.assertEqual(status, 'completed')
        self.assertEqual(preserve_flags, [False, True])
        replies = [e for e in teams.list_ledger_entries(sid) if e['entry_kind'] == 'role_reply']
        self.assertEqual(len(replies), 1)
        self.assertEqual(replies[0]['meta']['turn_metrics']['segment_count'], 2)
        self.assertEqual(replies[0]['meta']['turn_metrics']['tokens'], 40)
        self.assertEqual(replies[0]['meta']['turn_metrics']['duration_ms'], 20)


class BranchAttributionAndBlockerTests(_ReviewOptTestCase):
    def test_merge_excludes_clean_upstream_and_keeps_conflict_even_ours(self):
        for resolution in ('manual', 'ours', 'theirs'):
            with self.subTest(resolution=resolution):
                repo = self.workspace / resolution
                repo.mkdir()
                _git(repo, 'init', '-q', '-b', 'main')
                (repo / 'conflict.py').write_text('base\n')
                _git(repo, 'add', '.')
                _git(repo, 'commit', '-qm', 'base')
                base = _git(repo, 'rev-parse', 'HEAD')
                _git(repo, 'checkout', '-qb', 'feature')
                for name in ('branch_a.py', 'branch_b.py'):
                    (repo / name).write_text('feature\n')
                (repo / 'conflict.py').write_text('ours\n')
                _git(repo, 'add', '.')
                _git(repo, 'commit', '-qm', 'feature')
                _git(repo, 'checkout', '-q', 'main')
                for i in range(5):
                    (repo / f'upstream_{i}.py').write_text('upstream\n')
                (repo / 'conflict.py').write_text('theirs\n')
                _git(repo, 'add', '.')
                _git(repo, 'commit', '-qm', 'upstream')
                _git(repo, 'checkout', '-q', 'feature')
                merge = subprocess.run(['git', '-C', str(repo), 'merge', '--no-ff', 'main'],
                                       capture_output=True, env=_git_env())
                self.assertNotEqual(merge.returncode, 0)
                (repo / 'conflict.py').write_text(resolution + '\n')
                _git(repo, 'add', '.')
                _git(repo, 'commit', '-qm', 'resolve')
                files = team_orchestrator._git_changed_files_between(str(repo), base)
                self.assertEqual(set(files), {'branch_a.py', 'branch_b.py', 'conflict.py'})
                self.assertEqual(len(files), 3)
                self.assertEqual(files, team_orchestrator._git_changed_files_between(str(repo), base))
                # No merge in this range: retain the legacy two-point diff behavior.
                self.assertEqual(team_orchestrator._git_changed_files_between(str(repo), 'HEAD', 'HEAD'), [])

    def test_historical_temp_paths_do_not_enter_turn_or_step_review(self):
        entries = [{'entry_kind': 'role_reply', 'seq': 2, 'meta': {
            'changed_files': ['src/own.py', '/tmp/qa/probe.py'],
            'external_changed_files': ['/var/folders/zz/T/layout.xml', '/projects/api.py'],
        }}]
        with patch.object(teams, 'list_ledger_entries', return_value=entries):
            self.assertEqual(team_orchestrator._turn_changed_files_since('root', 1),
                             ['src/own.py', '/projects/api.py'])
        self.assertEqual(team_orchestrator._step_changed_files(entries[0]['meta']),
                         ['src/own.py', '/projects/api.py'])

    def test_both_pause_checkpoints_carry_structured_blockers(self):
        for kind in ('deterministic_gate', 'orchestration_review'):
            root_sid = 'blocker-' + kind
            cfg, roles = self._init_tiered_session(root_sid)
            cfg['max_hops'] = 8
            if kind == 'orchestration_review':
                teams.update_team_state(root_sid, async_review_state={
                    'status': 'running', 'checked_files': ['src/own.py']})
            summary = 'src/own.py 未覆盖独立审查'
            items = [{'reason': summary, 'action_required': 'needs_execution'}]
            captured = []
            def record(board, sid, checkpoint, **kwargs):
                captured.append(checkpoint)
                return 'paused'
            def executor(role, prompt, instruction):
                return '完成修复。<tower-merge-to-main />', 'blocker-worker-' + kind
            with patch.object(team_orchestrator, '_record_dynamic_pause_checkpoint', side_effect=record), \
                 patch.object(team_orchestrator, '_maybe_schedule_async_code_review', return_value=None), \
                 patch.object(team_orchestrator.runtime_bridge, 'settle_review_schedule'), \
                 patch.object(team_orchestrator.runtime_bridge, 'closing_delivery_gate',
                              return_value=(kind != 'orchestration_review', summary)), \
                 patch.object(team_orchestrator, '_audit_closing_reply',
                              return_value={'summary': summary, 'hard_issues': items, 'gate_verdict': 'REJECT'}
                              if kind == 'deterministic_gate' else None), \
                 patch.object(team_orchestrator, '_gate_rework_instruction', return_value='补齐审查'):
                status = team_orchestrator._run_dynamic_flow(
                    self.board, root_sid, cfg, roles['3-1'], '实现修复', user_goal='实现修复',
                    turn_user_text='实现修复', worker_executor=executor, stop_event=Event())
            self.assertEqual(status, 'paused')
            self.assertEqual(len(captured), 1)
            checkpoint = captured[0]
            self.assertEqual(checkpoint['kind'], kind + ('_pause' if kind == 'deterministic_gate' else '_required'))
            self.assertEqual(checkpoint['blocker_kind'], kind)
            self.assertEqual(checkpoint['blocker_summary'], summary)
            self.assertEqual(checkpoint['blocker_items'], items if kind == 'deterministic_gate' else ['src/own.py'])
            for key in ('reason', 'pending_instruction', 'next_role_id', 'next_role_mention'):
                self.assertIn(key, checkpoint)


if __name__ == '__main__':
    unittest.main()
