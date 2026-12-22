"""Isolated unit tests for Slice 2 turn engineering facts & metrics contracts:
1) PM-001: committed code diff & line-count fallback via `turn_start_head` / `base_ref`;
2) PM-010 + PM-003: strictly read-only verified repo snapshot & byte-level commit-only closeout matching;
3) PM-011: same-turn warm re-review ownership by changed-file intersection across slice label changes;
4) PM-006: separation of net execution duration and human-wait duration in step metrics & stage usage.
"""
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
from tatai.core import final_gate, team_orchestrator, teams
from tatai.web import handler as web_handler


def _git(cwd, *args):
    return subprocess.run(
        ['git', '-C', str(cwd), *args],
        capture_output=True,
        text=True,
        check=True,
    )


class TeamTurnFactsAndMetricsTests(unittest.TestCase):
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

    def _init_git_repo(self):
        _git(self.workspace, 'init', '-q')
        _git(self.workspace, 'config', 'user.email', 'test@example.com')
        _git(self.workspace, 'config', 'user.name', 'Test User')
        (self.workspace / 'tatai' / 'core').mkdir(parents=True, exist_ok=True)
        (self.workspace / 'web' / 'src').mkdir(parents=True, exist_ok=True)
        (self.workspace / 'tatai' / 'core' / 'a.py').write_text('val = 1\n', encoding='utf-8')
        (self.workspace / 'tatai' / 'core' / 'obsolete.py').write_text('old = True\n', encoding='utf-8')
        (self.workspace / 'web' / 'src' / 'app.js').write_text('export const app = 1;\n', encoding='utf-8')
        (self.workspace / 'web' / 'src' / 'util.js').write_text('export const util = 1;\n', encoding='utf-8')
        _git(self.workspace, 'add', '.')
        _git(self.workspace, 'commit', '-q', '-m', 'init')

    def _init_team_session(self, sid, *, git_repo=True, gate_enabled=False):
        if git_repo:
            self._init_git_repo()
        now = time.time()
        self.board.sessions[sid] = {
            'session_id': sid,
            'provider': 'codex',
            'is_team_root': True,
            'title': '工程事实与指标测试',
            'cwd': str(self.workspace),
            'project_name': 'workspace',
            'created_at': now,
            'updated_at': now,
            'last_activity_at': now,
            'status': 'completed',
            'observed_by_board': True,
        }
        cfg = teams.daily_dev_preset()
        cfg['final_gate']['enabled'] = gate_enabled
        teams.enable_team_session(sid, cfg, data_dir=self.data)
        return cfg

    # ----- 1. PM-001: Committed code diff & line-count fallback -----

    def test_committed_code_diff_and_scope_measurement_with_base_ref(self):
        sid = '2b000001-0000-4000-8000-000000000001'
        self._init_team_session(sid, git_repo=True)
        cwd = str(self.workspace)

        non_git = self.root / 'plain_dir'
        non_git.mkdir()
        self.assertEqual(team_orchestrator._git_head_sha(str(non_git)), '')
        self.assertEqual(team_orchestrator._git_tree_sha(str(non_git)), '')
        self.assertEqual(team_orchestrator._git_changed_files_between(str(non_git), 'abc'), [])

        turn_start_head = team_orchestrator._git_head_sha(cwd)
        self.assertEqual(len(turn_start_head), 40)
        self.assertEqual(team_orchestrator._git_changed_files_between(cwd, turn_start_head), [])

        turn_start_seq = teams.append_ledger_entry(sid, 'user', '开发并提交修改')

        # Step modifies a tracked file and adds a new file, then commits both cleanly.
        (self.workspace / 'tatai' / 'core' / 'a.py').write_text('val = 1\nextra = 2\nmore = 3\n', encoding='utf-8')
        (self.workspace / 'tatai' / 'core' / 'new_mod.py').write_text('def hello():\n    return 42\n', encoding='utf-8')
        _git(self.workspace, 'add', 'tatai/core/a.py', 'tatai/core/new_mod.py')
        _git(self.workspace, 'commit', '-q', '-m', 'step commit')

        # Even if ledger reply has empty changed_files, base_ref recovers committed paths!
        teams.append_ledger_entry(
            sid, 'role_reply', '已完成提交', role_id='coder',
            meta={'permission_mode': 'write', 'changed_files': []},
        )

        # Also add a subsequent uncommitted change to web/src/app.js recorded in ledger.
        (self.workspace / 'web' / 'src' / 'app.js').write_text('export const app = 2;\n', encoding='utf-8')
        teams.append_ledger_entry(
            sid, 'role_reply', '前端微调', role_id='coder',
            meta={'permission_mode': 'write', 'changed_files': ['web/src/app.js']},
        )

        all_changed = team_orchestrator._turn_changed_files_since(
            sid, turn_start_seq, cwd=cwd, base_ref=turn_start_head,
        )
        self.assertEqual(
            set(all_changed),
            {'web/src/app.js', 'tatai/core/a.py', 'tatai/core/new_mod.py'},
        )
        core_only = team_orchestrator._turn_changed_files_since(
            sid, turn_start_seq, scope_paths=['tatai/core'], cwd=cwd, base_ref=turn_start_head,
        )
        self.assertEqual(set(core_only), {'tatai/core/a.py', 'tatai/core/new_mod.py'})

        # Without base_ref, committed files produce empty diff; with base_ref, diff and numstat capture them.
        diff_ctx = team_orchestrator._build_review_diff_context(
            cwd, core_only, base_ref=turn_start_head,
        )
        self.assertIn('git diff --stat', diff_ctx)
        self.assertIn('git diff --function-context', diff_ctx)
        self.assertIn('+extra = 2', diff_ctx)
        self.assertIn('+def hello():', diff_ctx)

        file_cnt, line_cnt = team_orchestrator._measure_paths_change_scope(
            cwd, core_only, base_ref=turn_start_head,
        )
        self.assertEqual(file_cnt, 2)
        self.assertEqual(line_cnt, 4)

    # ----- 2. PM-010 + PM-003: Verified repo snapshot & cross-turn closeout -----

    def test_verified_repo_snapshot_and_byte_level_commit_matching(self):
        self._init_git_repo()
        cwd = str(self.workspace)

        non_git = self.root / 'no_git'
        non_git.mkdir()
        self.assertIsNone(team_orchestrator._capture_verified_repo_snapshot(str(non_git)))
        self.assertFalse(team_orchestrator._repo_matches_verified_snapshot(str(non_git), {'head_sha': 'a'}))

        # Clean snapshot -> matches self, fails on 1-byte edit or untracked file
        clean_snap = team_orchestrator._capture_verified_repo_snapshot(cwd)
        self.assertIsNotNone(clean_snap)
        self.assertEqual(clean_snap['dirty_hashes'], {})
        self.assertTrue(team_orchestrator._repo_matches_verified_snapshot(cwd, clean_snap))

        (self.workspace / 'tatai' / 'core' / 'a.py').write_text('val = 2\n', encoding='utf-8')
        self.assertFalse(team_orchestrator._repo_matches_verified_snapshot(cwd, clean_snap))
        (self.workspace / 'tatai' / 'core' / 'a.py').write_text('val = 1\n', encoding='utf-8')
        self.assertTrue(team_orchestrator._repo_matches_verified_snapshot(cwd, clean_snap))

        # Dirty snapshot: modified + untracked + deleted
        (self.workspace / 'tatai' / 'core' / 'a.py').write_text('val = 99\n', encoding='utf-8')
        (self.workspace / 'tatai' / 'core' / 'added.py').write_text('added = 1\n', encoding='utf-8')
        (self.workspace / 'tatai' / 'core' / 'obsolete.py').unlink()

        index_path = self.workspace / '.git' / 'index'
        index_mtime_before = index_path.stat().st_mtime_ns
        dirty_snap = team_orchestrator._capture_verified_repo_snapshot(cwd)
        self.assertIsNotNone(dirty_snap)
        self.assertEqual(index_path.stat().st_mtime_ns, index_mtime_before)
        self.assertEqual(
            set(dirty_snap['dirty_hashes']),
            {'tatai/core/a.py', 'tatai/core/added.py', 'tatai/core/obsolete.py'},
        )
        self.assertEqual(dirty_snap['dirty_hashes']['tatai/core/obsolete.py'], '__DELETED__')
        self.assertTrue(team_orchestrator._repo_matches_verified_snapshot(cwd, dirty_snap))

        # 1-byte edit in dirty file breaks match immediately
        (self.workspace / 'tatai' / 'core' / 'a.py').write_text('val = 98\n', encoding='utf-8')
        self.assertFalse(team_orchestrator._repo_matches_verified_snapshot(cwd, dirty_snap))
        (self.workspace / 'tatai' / 'core' / 'a.py').write_text('val = 99\n', encoding='utf-8')
        self.assertTrue(team_orchestrator._repo_matches_verified_snapshot(cwd, dirty_snap))

        # Extra untracked file breaks match immediately
        (self.workspace / 'extra.txt').write_text('noise\n', encoding='utf-8')
        self.assertFalse(team_orchestrator._repo_matches_verified_snapshot(cwd, dirty_snap))
        (self.workspace / 'extra.txt').unlink()

        # Partial commit (still dirty or omitted file) breaks match
        _git(self.workspace, 'add', 'tatai/core/a.py')
        _git(self.workspace, 'commit', '-q', '-m', 'partial commit')
        self.assertFalse(team_orchestrator._repo_matches_verified_snapshot(cwd, dirty_snap))

        # Cleanly commit remaining dirty files with zero code edits -> Case B matches!
        _git(self.workspace, 'add', '-A')
        _git(self.workspace, 'commit', '-q', '-m', 'finish commit')
        self.assertTrue(team_orchestrator._repo_matches_verified_snapshot(cwd, dirty_snap))

        # Any subsequent 1-byte commit breaks Case B match immediately
        (self.workspace / 'tatai' / 'core' / 'a.py').write_text('val = 97\n', encoding='utf-8')
        _git(self.workspace, 'add', 'tatai/core/a.py')
        _git(self.workspace, 'commit', '-q', '-m', 'tweak 1 byte')
        self.assertFalse(team_orchestrator._repo_matches_verified_snapshot(cwd, dirty_snap))

    def test_snapshot_safety_limits_oversized_and_too_many_dirty_files(self):
        self._init_git_repo()
        cwd = str(self.workspace)

        # > 2MB file returns None
        big_file = self.workspace / 'big.bin'
        big_file.write_bytes(b'x' * (2 * 1024 * 1024 + 1))
        self.assertIsNone(team_orchestrator._capture_verified_repo_snapshot(cwd))
        big_file.unlink()

        # > 100 dirty files returns None
        bulk_dir = self.workspace / 'bulk'
        bulk_dir.mkdir()
        for idx in range(101):
            (bulk_dir / f'f_{idx:03d}.txt').write_text('ok\n', encoding='utf-8')
        self.assertIsNone(team_orchestrator._capture_verified_repo_snapshot(cwd))

    def test_audit_closing_reply_persists_and_reuses_verified_snapshot_on_commit_closeout(self):
        sid = '2b000002-0000-4000-8000-000000000002'
        cfg = self._init_team_session(sid, git_repo=True, gate_enabled=True)
        cwd = str(self.workspace)

        # Turn 1: dirty code change + execution & verification receipts -> Gate PASS saves snapshot
        turn1_head = team_orchestrator._git_head_sha(cwd)
        t1_seq = teams.append_ledger_entry(sid, 'user', '修复 a.py 并跑单测')
        (self.workspace / 'tatai' / 'core' / 'a.py').write_text('val = 42\n', encoding='utf-8')
        receipt_seq = teams.append_ledger_entry(
            sid, 'role_reply', '已完成修复并实测通过：10 passed', role_id='coder',
            meta={'permission_mode': 'write', 'changed_files': ['tatai/core/a.py']},
        )
        teams.upsert_acceptance_items(
            sid, [{'item_key': 'unit_test', 'text': '单测通过', 'required': True}],
            turn_start_seq=t1_seq,
        )
        item, = teams.list_acceptance_items(sid)
        lead_res1 = {
            'clean_reply': '已修复并验证通过。',
            'changed_files': [],
            'reply_meta': {'host': 'codex'},
        }
        pass_payload = {
            'verdict': 'PASS',
            'summary': '已核对 coder 修复与单测通过回执',
            'hard_issues': [],
            'item_updates': [{'item_key': item['item_key'], 'status': 'passed', 'evidence': f'回执 #{receipt_seq} 10 passed'}],
        }
        with patch.object(final_gate, 'evaluate', return_value=pass_payload) as eval1:
            meta1 = team_orchestrator._audit_closing_reply(
                self.board, sid, cfg, cfg['roles'][0], lead_res1,
                teams.normalize_final_gate(cfg['final_gate']), cwd,
                user_goal='修复 a.py 并跑单测', turn_user_text='修复 a.py 并跑单测',
                turn_start_seq=t1_seq, initial_workspace={}, round_number=1,
                stop_event=threading.Event(), turn_start_head=turn1_head,
            )
        self.assertEqual(meta1['gate_verdict'], 'PASS')
        self.assertNotIn('prior_verified_tree_snapshot', eval1.call_args.kwargs)

        saved_state = (teams.get_team_session(sid, data_dir=self.data) or {})['state']
        snap = saved_state.get('last_verified_snapshot')
        self.assertIsInstance(snap, dict)
        self.assertEqual(snap['head_sha'], turn1_head)
        self.assertIn('tatai/core/a.py', snap['dirty_hashes'])
        self.assertTrue(snap['passed_receipts'])

        # Turn 2: zero code edits, only commit the dirty file from Turn 1
        t2_seq = teams.append_ledger_entry(sid, 'user', '把刚才验证好的改动提交收口')
        _git(self.workspace, 'add', 'tatai/core/a.py')
        _git(self.workspace, 'commit', '-q', '-m', 'commit verified change')
        teams.append_ledger_entry(
            sid, 'role_reply', '已完成 git commit 提交', role_id='ops',
            meta={'permission_mode': 'write', 'changed_files': []},
        )
        lead_res2 = {
            'clean_reply': '已提交并清理工作区。',
            'changed_files': [],
            'reply_meta': {'host': 'codex'},
        }
        with patch.object(final_gate, 'evaluate', return_value={
            'verdict': 'PASS', 'summary': '零改码提交收口通过', 'hard_issues': [], 'item_updates': [],
        }) as eval2:
            meta2 = team_orchestrator._audit_closing_reply(
                self.board, sid, cfg, cfg['roles'][0], lead_res2,
                teams.normalize_final_gate(cfg['final_gate']), cwd,
                user_goal='把刚才验证好的改动提交收口', turn_user_text='把刚才验证好的改动提交收口',
                turn_start_seq=t2_seq, initial_workspace={}, round_number=1,
                stop_event=threading.Event(), turn_start_head=turn1_head,
            )
        self.assertEqual(meta2['gate_verdict'], 'PASS')
        prior_snap = eval2.call_args.kwargs.get('prior_verified_tree_snapshot')
        self.assertIsInstance(prior_snap, dict)
        self.assertTrue(prior_snap['commit_only_closeout'])
        verified, = teams.list_acceptance_items(sid)
        self.assertEqual((verified['status'], verified['verified_seq']), ('passed', receipt_seq))
        self.assertEqual(verified['verified_tree_sha'], team_orchestrator._git_tree_sha(cwd))
        self.assertEqual(prior_snap['head_sha'], turn1_head)
        self.assertEqual(prior_snap['passed_gate_seq'], snap['passed_gate_seq'])

        # Turn 3: 1-byte source edit invalidates snapshot reuse
        t3_head = team_orchestrator._git_head_sha(cwd)
        t3_seq = teams.append_ledger_entry(sid, 'user', '再改一行收口')
        (self.workspace / 'tatai' / 'core' / 'a.py').write_text('val = 43\n', encoding='utf-8')
        teams.append_ledger_entry(
            sid, 'role_reply', '改了 1 行', role_id='coder',
            meta={'permission_mode': 'write', 'changed_files': ['tatai/core/a.py']},
        )
        with patch.object(final_gate, 'evaluate', return_value={
            'verdict': 'PASS', 'summary': '新改动通过', 'hard_issues': [], 'item_updates': [],
        }) as eval3:
            team_orchestrator._audit_closing_reply(
                self.board, sid, cfg, cfg['roles'][0], lead_res2,
                teams.normalize_final_gate(cfg['final_gate']), cwd,
                user_goal='再改一行收口', turn_user_text='再改一行收口',
                turn_start_seq=t3_seq, initial_workspace={}, round_number=1,
                stop_event=threading.Event(), turn_start_head=t3_head,
            )
        self.assertNotIn('prior_verified_tree_snapshot', eval3.call_args.kwargs)

    # ----- 3. PM-011: Warm re-review by changed-file intersection -----

    def test_warm_rereview_matches_changed_file_intersection_and_blocks_pass_or_fresh(self):
        sid = '2b000003-0000-4000-8000-000000000003'
        cfg = self._init_team_session(sid, git_repo=True)
        cwd = str(self.workspace)
        reviewer = next(r for r in cfg['roles'] if r['id'] == 'reviewer')
        turn_start_head = team_orchestrator._git_head_sha(cwd)
        turn_start_seq = teams.append_ledger_entry(sid, 'user', '修复前端并复审')

        # Initial REVISE review on slice="review-worktree-frontend" covering web/src/app.js & util.js
        review_history = {}
        rev1_seq = teams.append_ledger_entry(
            sid, 'role_reply', '<tower-verdict>REVISE</tower-verdict> 请修正 app.js',
            role_id='reviewer', meta={'review_gate': True, 'verdict': 'REVISE'},
        )
        team_orchestrator._record_review_history_entry(
            review_history,
            'review-worktree-frontend',
            {'seq': rev1_seq, 'verdict': 'REVISE', 'worker_binding_role_id': 'reviewer'},
            reviewer,
            scope_paths=['web/src/app.js', 'web/src/util.js'],
            cwd=cwd,
        )
        # Also record a PASS review on backend slice (must NEVER be reused)
        rev_pass_seq = teams.append_ledger_entry(
            sid, 'role_reply', '<tower-verdict>PASS</tower-verdict> 后端无误',
            role_id='reviewer', meta={'review_gate': True, 'verdict': 'PASS'},
        )
        team_orchestrator._record_review_history_entry(
            review_history,
            'review-worktree-backend',
            {'seq': rev_pass_seq, 'verdict': 'PASS', 'worker_binding_role_id': 'reviewer-backend'},
            reviewer,
            scope_paths=['tatai/core/a.py'],
            cwd=cwd,
        )

        # Coder fixes web/src/app.js in a small committed rework (2 lines -> micro-rework downgrade!)
        (self.workspace / 'web' / 'src' / 'app.js').write_text(
            'export const app = 1;\nexport const fixed = true;\n', encoding='utf-8',
        )
        _git(self.workspace, 'add', 'web/src/app.js')
        _git(self.workspace, 'commit', '-q', '-m', 'fix app.js')
        teams.append_ledger_entry(
            sid, 'role_reply', '已修复 app.js', role_id='coder',
            meta={'permission_mode': 'write', 'changed_files': []},
        )

        # Re-review uses a renamed slice_label="review-worktree-repair" -> hits warm reuse via file intersection!
        rev_ctx = team_orchestrator._prepare_review_step_context(
            self.board, sid, cwd, turn_start_seq, reviewer, None,
            slice_label='review-worktree-repair',
            scope_paths=['./web/src/app.js'],
            review_history=review_history,
            turn_start_head=turn_start_head,
        )
        self.assertTrue(rev_ctx['warm_reuse'])
        self.assertEqual(rev_ctx['rkey'], 'review-worktree-frontend')
        self.assertEqual(rev_ctx['warm_binding_id'], 'reviewer')
        self.assertEqual(rev_ctx['step_role']['session_policy'], 'reuse_within_turn')
        self.assertEqual(rev_ctx['step_role']['effort'], 'medium')
        self.assertIn('+export const fixed = true;', rev_ctx['diff_context'])

        # P4: routine model-emitted force_fresh=True is ignored so warm re-review reuse is preserved
        fresh_ctx = team_orchestrator._prepare_review_step_context(
            self.board, sid, cwd, turn_start_seq, reviewer, None,
            force_fresh=True,
            slice_label='review-worktree-repair',
            scope_paths=['web/src/app.js'],
            review_history=review_history,
            turn_start_head=turn_start_head,
        )
        self.assertTrue(fresh_ctx['warm_reuse'])

        # PASS entry must NEVER trigger warm reuse even with exact slice or file intersection
        pass_ctx = team_orchestrator._prepare_review_step_context(
            self.board, sid, cwd, turn_start_seq, reviewer, None,
            slice_label='review-backend-recheck',
            scope_paths=['tatai/core/a.py'],
            review_history=review_history,
            turn_start_head=turn_start_head,
        )
        self.assertFalse(pass_ctx['warm_reuse'])

        # used_warm_bindings prevents two parallel items from claiming the same warm binding
        used_bindings = {'reviewer'}
        blocked_ctx = team_orchestrator._prepare_review_step_context(
            self.board, sid, cwd, turn_start_seq, reviewer, None,
            slice_label='review-worktree-repair',
            scope_paths=['web/src/app.js'],
            review_history=review_history,
            used_warm_bindings=used_bindings,
            turn_start_head=turn_start_head,
        )
        self.assertFalse(blocked_ctx['warm_reuse'])

    # ----- 4. PM-006: Net execution duration vs human wait duration -----

    def test_await_worker_completion_tracks_human_wait_secs(self):
        wsid = 'worker-human-wait-1'
        self.board.sessions[wsid] = {'session_id': wsid, 'provider': 'codex', 'status': 'running'}
        self.board.followups[wsid] = {'status': 'running'}

        polls = {'n': 0}
        clock = {'t': 100.0}

        def fake_waiting(_board, _sid):
            polls['n'] += 1
            if polls['n'] == 1:
                clock['t'] += 10.0
                return True
            if polls['n'] == 2:
                clock['t'] += 15.0
                return True
            if polls['n'] == 3:
                clock['t'] += 1.0
                return True
            self.board.sessions[wsid]['status'] = 'completed'
            self.board.followups[wsid]['status'] = 'completed'
            return False

        stop_event = threading.Event()
        wait_stats = {'human_wait_secs': 0.0}

        with patch.object(team_orchestrator, '_worker_waiting_on_human', side_effect=fake_waiting), \
             patch.object(team_orchestrator.time, 'sleep'), \
             patch.object(team_orchestrator.time, 'monotonic', side_effect=lambda: clock['t']), \
             patch.object(stop_event, 'wait', return_value=False):
            team_orchestrator._await_worker_completion(
                self.board, wsid, stop_event, wait_stats=wait_stats,
            )

        self.assertAlmostEqual(wait_stats['human_wait_secs'], 25.0, places=3)

    def test_execute_role_step_separates_human_wait_ms_and_stage_usage_deducts_it(self):
        sid = '2b000004-0000-4000-8000-000000000004'
        cfg = self._init_team_session(sid, git_repo=False)
        coder = next(r for r in cfg['roles'] if r['id'] == 'coder')
        wsid = 'worker-wait-step-1'
        self.board.sessions[wsid] = {'session_id': wsid, 'provider': 'codex', 'status': 'completed'}

        clock = {'t': 100.0}

        def fake_await_reply(_board, _root_sid, _worker_sid, _baseline, _stop, **kw):
            clock['t'] += 50.0
            ws = kw.get('wait_stats')
            if isinstance(ws, dict):
                ws['human_wait_secs'] = 45.0
            return '已完成编码'

        with patch.object(team_orchestrator, '_should_call_archive_bridge', return_value=False), \
             patch.object(team_orchestrator, '_launch_or_resume_codex_worker', return_value=(wsid, 0, 'cli')), \
             patch.object(team_orchestrator, '_notify_role_delegation'), \
             patch.object(team_orchestrator, '_await_worker_reply', side_effect=fake_await_reply), \
             patch.object(team_orchestrator.time, 'monotonic', side_effect=lambda: clock['t']):
            res = team_orchestrator._execute_role_step_once(
                self.board, sid, cfg, coder, '执行任务',
            )

        tm = res['reply_meta']['turn_metrics']
        self.assertEqual(tm['raw_duration_ms'], 50000)
        self.assertEqual(tm['human_wait_ms'], 45000)
        self.assertEqual(tm['duration_ms'], 5000)

        # End-to-end _run_dynamic_flow check: a 91-minute wall step with 90m50s human wait must NOT trip stage_budget!
        sid_flow = '2b000005-0000-4000-8000-000000000005'
        cfg_flow = self._init_team_session(sid_flow, git_repo=False)
        lead = cfg_flow['roles'][0]
        step_calls = {'n': 0}
        flow_clock = {'t': 1000.0}

        def fake_step(*_args, **_kwargs):
            step_calls['n'] += 1
            if step_calls['n'] == 1:
                flow_clock['t'] += 5460.0
                return {
                    'reply_meta': {
                        'permission_mode': 'write',
                        'turn_metrics': {
                            'duration_ms': 10000,
                            'human_wait_ms': 5_450_000,
                            'raw_duration_ms': 5_460_000,
                            'input_tokens': 1000,
                        },
                    },
                    'seq': 1,
                    'raw_reply': '<tower-delegate to="coder">继续</tower-delegate>',
                    'clean_reply': '派发 coder',
                    'changed_files': [],
                    'verdict': None,
                    'verdict_reason': '',
                    'delegations': [(coder, '继续', False, None, False, None, {}, {})],
                }
            if step_calls['n'] == 2:
                flow_clock['t'] += 2.0
                return {
                    'reply_meta': {'permission_mode': 'write', 'turn_metrics': {'duration_ms': 2000}},
                    'seq': 2,
                    'raw_reply': 'coder 完成',
                    'clean_reply': 'coder 完成',
                    'changed_files': [],
                    'verdict': None,
                    'verdict_reason': '',
                    'delegations': [],
                }
            flow_clock['t'] += 1.0
            return {
                'reply_meta': {'permission_mode': 'write', 'turn_metrics': {'duration_ms': 1000}},
                'seq': 3,
                'raw_reply': '全部完成',
                'clean_reply': '全部完成',
                'changed_files': [],
                'verdict': None,
                'verdict_reason': '',
                'delegations': [],
            }

        with patch.object(team_orchestrator, '_execute_role_step', side_effect=fake_step), \
             patch.object(team_orchestrator.time, 'monotonic', side_effect=lambda: flow_clock['t']):
            outcome = team_orchestrator._run_dynamic_flow(
                self.board, sid_flow, cfg_flow, lead, '开始任务',
                stop_event=threading.Event(),
            )

        self.assertEqual(outcome, 'completed')
        self.assertEqual(step_calls['n'], 3)
        duration_notices = [
            e for e in teams.list_ledger_entries(sid_flow)
            if (e.get('meta') or {}).get('kind') == 'stage_duration_notice'
        ]
        self.assertEqual(duration_notices, [])


if __name__ == '__main__':
    unittest.main()
