"""Unit tests for Slice 2 orchestrator efficiency and liveness guards."""
import subprocess
import sys
import tempfile
from pathlib import Path
from threading import Event, Lock
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

import confirmation_gate
import followup_outbox
import session_hosts
from tatai import paths
from tatai.core import board as core_board
from tatai.core import final_gate, final_gate_evidence, team_orchestrator, teams
from tatai.web import handler as web_handler


class _IsolatedTeamTestCase(unittest.TestCase):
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


class CoordinatorColdCacheRotationTests(_IsolatedTeamTestCase):
    def _setup_coordinator_session(self, *, worker_sid, cursor_seq, ctx_tokens, idle_age, compaction_count=0):
        root_sid = 'coord-rot-root'
        cfg = teams.validate_team_config(teams.tiered_dev_preset())
        teams.enable_team_session(root_sid, cfg, virtual_root=True)
        coord_role = next(r for r in teams.active_roles(cfg) if r['id'] == '3-1')
        now = time.time()
        self.board.sessions[root_sid] = {
            'session_id': root_sid,
            'provider': 'antigravity',
            'cwd': str(self.workspace),
            'status': 'running',
        }
        self.board.sessions[worker_sid] = {
            'session_id': worker_sid,
            'provider': coord_role['host'],
            'cwd': str(self.workspace),
            'status': 'completed',
            'context_tokens': ctx_tokens,
            'compaction_count': compaction_count,
            'last_activity_at': now - idle_age,
            'updated_at': now - idle_age,
        }
        teams.bind_worker_session(root_sid, '3-1', worker_sid, coord_role['host'], worker_sid)
        if cursor_seq > 0:
            teams.advance_worker_cursor(root_sid, '3-1', cursor_seq)
        return root_sid, cfg, coord_role

    def test_rotates_hidden_coordinator_at_new_turn_when_cold_cache_expired(self):
        # P3: Idle time alone (even 40m at 220k < 300k hard ceiling) MUST NOT force coordinator rotation.
        root_sid, cfg, coord_role = self._setup_coordinator_session(
            worker_sid='coord-worker-old',
            cursor_seq=5,
            ctx_tokens=220_000,
            idle_age=2400.0,
        )
        res = team_orchestrator._execute_role_attempt(
            self.board, root_sid, cfg, coord_role, '新一轮需求',
            allow_delegation=True,
            dynamic_controller=True,
            turn_start_seq=10,
            worker_executor=lambda _r, _p, _i: ('继续复用原主控会话。', 'coord-worker-old'),
            stop_event=Event(),
        )
        self.assertEqual(res['worker_sid'], 'coord-worker-old')
        self.assertFalse(res['reply_meta'].get('session_rotated'))
        self.assertIsNone(res['reply_meta'].get('rotation_reason'))

        # 310k on Antigravity's 512k window (60.5% < 78%) MUST still reuse rather than hitting a hardcoded 300k ceiling.
        self.board.sessions['coord-worker-old']['context_tokens'] = 310_000
        self.board.sessions['coord-worker-old']['context_limit'] = 512_000
        res_mid_ratio = team_orchestrator._execute_role_attempt(
            self.board, root_sid, cfg, coord_role, '60%窗口继续复用',
            allow_delegation=True,
            dynamic_controller=True,
            turn_start_seq=50,
            worker_executor=lambda _r, _p, _i: ('60%水位继续复用原主控会话。', 'coord-worker-old'),
            stop_event=Event(),
        )
        self.assertEqual(res_mid_ratio['worker_sid'], 'coord-worker-old')
        self.assertFalse(res_mid_ratio['reply_meta'].get('session_rotated'))
        self.assertIsNone(res_mid_ratio['reply_meta'].get('rotation_reason'))

        # Crossing the proportional new-turn context ceiling (>= 78% of 512k = 399,360) MUST rotate cleanly.
        self.board.sessions['coord-worker-old']['context_tokens'] = 400_000
        res_hard = team_orchestrator._execute_role_attempt(
            self.board, root_sid, cfg, coord_role, '超比例上限新回合',
            allow_delegation=True,
            dynamic_controller=True,
            turn_start_seq=99,
            worker_executor=lambda _r, _p, _i: ('收到，重新开始统筹。', 'coord-worker-fresh'),
            stop_event=Event(),
        )
        self.assertEqual(res_hard['worker_sid'], 'coord-worker-fresh')
        self.assertTrue(res_hard['reply_meta'].get('session_rotated'))
        self.assertEqual(res_hard['reply_meta'].get('rotation_reason'), 'coordinator_new_turn_high_context')

    def test_proportional_context_rotation_scales_across_all_models_and_live_limits(self):
        cases = [
            # (provider, model, explicit_limit, below_tokens, above_tokens)
            ('antigravity', 'gemini-4-neon-xhigh', 512_000, 310_000, 400_000),
            ('codex', 'gpt-6.2-sol', None, 310_000, 371_000),
            ('codex', 'gpt-5', None, 200_000, 213_000),
            ('claude', 'claude-opus-4-6', None, 150_000, 156_000),
            ('claude', 'claude-opus-4-6[1m]', None, 500_000, 780_000),
            ('codex', 'custom-future-model', 1_000_000, 700_000, 780_000),
        ]
        for idx, (provider, model, explicit_limit, below_toks, above_toks) in enumerate(cases):
            root_sid = f'prop-rot-root-{idx}'
            worker_sid = f'prop-rot-worker-{idx}'
            cfg = teams.validate_team_config(teams.tiered_dev_preset())
            for r in cfg['roles']:
                if r['id'] == '3-1':
                    r['host'] = provider
                    r['model'] = model
            teams.enable_team_session(root_sid, cfg, virtual_root=True)
            coord_role = next(r for r in teams.active_roles(cfg) if r['id'] == '3-1')
            now = time.time()
            self.board.sessions[root_sid] = {
                'session_id': root_sid, 'provider': provider, 'cwd': str(self.workspace), 'status': 'running',
            }
            wrec = {
                'session_id': worker_sid, 'provider': provider, 'model': model,
                'cwd': str(self.workspace), 'status': 'completed',
                'context_tokens': below_toks, 'compaction_count': 0,
                'last_activity_at': now - 30.0, 'updated_at': now - 30.0,
            }
            if explicit_limit is not None:
                wrec['context_limit'] = explicit_limit
            self.board.sessions[worker_sid] = wrec
            teams.bind_worker_session(root_sid, '3-1', worker_sid, provider, worker_sid)
            teams.advance_worker_cursor(root_sid, '3-1', 5)

            res_below = team_orchestrator._execute_role_attempt(
                self.board, root_sid, cfg, coord_role, '低于比例阈值',
                allow_delegation=True, dynamic_controller=True, turn_start_seq=10,
                worker_executor=lambda _r, _p, _i, ws=worker_sid: ('复用', ws),
                stop_event=Event(),
            )
            self.assertFalse(res_below['reply_meta'].get('session_rotated'), f'case={cases[idx]}')

            self.board.sessions[worker_sid]['context_tokens'] = above_toks
            res_above = team_orchestrator._execute_role_attempt(
                self.board, root_sid, cfg, coord_role, '达到比例阈值',
                allow_delegation=True, dynamic_controller=True, turn_start_seq=99,
                worker_executor=lambda _r, _p, _i, j=idx: ('轮换', f'prop-rot-fresh-{j}'),
                stop_event=Event(),
            )
            self.assertTrue(res_above['reply_meta'].get('session_rotated'), f'case={cases[idx]}')
            self.assertEqual(res_above['reply_meta'].get('rotation_reason'), 'coordinator_new_turn_high_context')

    def test_does_not_rotate_warm_mid_turn_or_root_worker_or_low_context(self):
        # 1. A warm continuation below the hard context limit stays in the existing worker.
        root_sid, cfg, coord_role = self._setup_coordinator_session(
            worker_sid='coord-worker-mid',
            cursor_seq=10,
            ctx_tokens=200_000,
            idle_age=60.0,
        )
        res_mid = team_orchestrator._execute_role_attempt(
            self.board, root_sid, cfg, coord_role, '同回合继续',
            allow_delegation=True,
            dynamic_controller=True,
            turn_start_seq=10,
            worker_executor=lambda _r, _p, _i: ('同回合延续', 'coord-worker-mid'),
            stop_event=Event(),
        )
        self.assertFalse(res_mid['reply_meta'].get('session_rotated'))
        self.assertIsNone(res_mid['reply_meta'].get('rotation_reason'))

        # 2. Root worker must NEVER rotate even at new turn boundary.
        root_sid2 = 'coord-root-worker'
        teams.enable_team_session(root_sid2, cfg, virtual_root=False)
        now = time.time()
        self.board.sessions[root_sid2] = {
            'session_id': root_sid2,
            'provider': coord_role['host'],
            'cwd': str(self.workspace),
            'status': 'completed',
            'context_tokens': 350_000,
            'compaction_count': 3,
            'last_activity_at': now - 3600.0,
            'updated_at': now - 3600.0,
        }
        teams.bind_worker_session(root_sid2, '3-1', root_sid2, coord_role['host'], root_sid2)
        teams.advance_worker_cursor(root_sid2, '3-1', 2)
        res_root = team_orchestrator._execute_role_attempt(
            self.board, root_sid2, cfg, coord_role, '主会话继续',
            allow_delegation=True,
            dynamic_controller=True,
            turn_start_seq=8,
            worker_executor=lambda _r, _p, _i: ('主会话不轮换', root_sid2),
            stop_event=Event(),
        )
        self.assertFalse(res_root['reply_meta'].get('session_rotated'))

        # 3. Warm low-context coordinator must NOT rotate even if idle_age is long.
        root_sid3, cfg3, coord_role3 = self._setup_coordinator_session(
            worker_sid='coord-worker-low',
            cursor_seq=3,
            ctx_tokens=80_000,
            idle_age=2400.0,
        )
        # Rebind under a distinct root_sid3
        self.assertNotEqual(root_sid3, 'unused')
        res_low = team_orchestrator._execute_role_attempt(
            self.board, root_sid3, cfg3, coord_role3, '低上下文续接',
            allow_delegation=True,
            dynamic_controller=True,
            turn_start_seq=9,
            worker_executor=lambda _r, _p, _i: ('低上下文复用', 'coord-worker-low'),
            stop_event=Event(),
        )
        self.assertFalse(res_low['reply_meta'].get('session_rotated'))


class PersistentReviewHistoryTests(_IsolatedTeamTestCase):
    def test_revise_persists_last_findings_and_hydrates_on_retry_then_clears_on_pass(self):
        root_sid = 'review-persist-root'
        cfg = teams.validate_team_config(teams.tiered_dev_preset())
        cfg['final_gate'] = {'enabled': True, 'host': 'codex', 'harness': 'cli', 'model': '', 'effort': 'high', 'max_rejections': 2}
        teams.enable_team_session(root_sid, cfg, virtual_root=True)
        self.board.sessions[root_sid] = {
            'session_id': root_sid,
            'provider': 'antigravity',
            'cwd': str(self.workspace),
            'status': 'running',
        }
        roles = {r['id']: r for r in teams.active_roles(cfg)}

        # Wave 1: Reviewer returns REVISE with concrete findings; simulate error before turn finishes.
        review_history = {}
        rev_res = {
            'seq': 12,
            'verdict': 'REVISE',
            'clean_reply': 'P1: foo.py:42 缺少空指针保护',
            'reply_meta': {'review_round': 1},
            'worker_binding_role_id': '2-2#review',
        }
        team_orchestrator._record_review_history_entry(
            review_history, 'slice-a', rev_res, roles['2-2'],
            scope_paths=['src/foo.py'], reviewed_files=['src/foo.py'], cwd=str(self.workspace),
        )
        self.assertEqual(review_history['slice-a']['last_findings'], 'P1: foo.py:42 缺少空指针保护')
        team_orchestrator._persist_recent_review_history(root_sid, review_history)

        saved = (teams.get_team_session(root_sid) or {})['state'].get('recent_review_history') or {}
        self.assertIn('slice-a', saved)
        self.assertEqual(saved['slice-a']['verdict'], 'REVISE')
        self.assertEqual(saved['slice-a']['last_findings'], 'P1: foo.py:42 缺少空指针保护')

        # Retry in a fresh _run_dynamic_flow without resume_frame: hydrates recent_review_history.
        captured_calls = []
        step_counter = {'n': 0}

        def fake_worker_exec(role, full_prompt, instr):
            step_counter['n'] += 1
            captured_calls.append((role['id'], role.get('action_mode'), full_prompt))
            if role['id'] == '3-1' and step_counter['n'] == 1:
                return '<tower-delegate to="2-2" mode="review" slice="slice-a" scope="src/foo.py">复审</tower-delegate>', 'coord-1'
            if role['id'] == '2-2':
                return '<tower-verdict status="PASS">已修复确认</tower-verdict>', 'rev-worker-1'
            return '全部完成。', 'coord-1'

        orig_build = teams.build_worker_prompt_with_delta
        recorded_prompt_kwargs = []

        def spy_build(*args, **kwargs):
            recorded_prompt_kwargs.append({
                'role_id': args[2]['id'],
                'review_round': kwargs.get('review_round'),
                'prior_review_findings': kwargs.get('prior_review_findings'),
                'review_warm_reuse': kwargs.get('review_warm_reuse'),
            })
            return orig_build(*args, **kwargs)

        with patch.object(teams, 'build_worker_prompt_with_delta', side_effect=spy_build), \
             patch.object(final_gate, 'evaluate', return_value={
                 'verdict': 'PASS', 'summary': '门禁通过', 'hard_issues': [], 'advisory_notes': [],
             }):
            status = team_orchestrator._run_dynamic_flow(
                self.board, root_sid, cfg, roles['3-1'], '继续修复并复审',
                user_goal='修复 foo.py', turn_start_seq=0, turn_user_text='继续修复并复审',
                worker_executor=fake_worker_exec, stop_event=Event(),
            )

        self.assertEqual(status, 'completed')
        rev_prompt = next(item for item in recorded_prompt_kwargs if item['role_id'] == '2-2')
        self.assertTrue(rev_prompt['review_warm_reuse'])
        if team_orchestrator._accepts_kwarg(orig_build, 'review_round'):
            self.assertEqual(rev_prompt['review_round'], 2)
            self.assertEqual(rev_prompt['prior_review_findings'], 'P1: foo.py:42 缺少空指针保护')

        # Check reply_meta recorded review_round == 2
        entries = teams.list_ledger_entries(root_sid)
        rev_entries = [e for e in entries if e['entry_kind'] == 'role_reply' and e['role_id'] == '2-2']
        self.assertTrue(rev_entries)
        self.assertEqual(rev_entries[-1]['meta'].get('review_round'), 2)

        # Check PASS gate cleared recent_review_history
        final_state = (teams.get_team_session(root_sid) or {})['state'] or {}
        self.assertEqual(final_state.get('recent_review_history'), {})

    def test_persist_caps_at_8_most_recent_and_clears_last_findings_on_pass(self):
        root_sid = 'review-cap-root'
        cfg = teams.validate_team_config(teams.tiered_dev_preset())
        teams.enable_team_session(root_sid, cfg, virtual_root=True)
        roles = {r['id']: r for r in teams.active_roles(cfg)}

        history = {}
        for idx in range(10):
            team_orchestrator._record_review_history_entry(
                history, f'slice-{idx}',
                {'seq': idx + 1, 'verdict': 'REVISE', 'clean_reply': f'finding {idx}'},
                roles['2-2'], scope_paths=[f'src/f{idx}.py'],
            )
        team_orchestrator._persist_recent_review_history(root_sid, history)
        saved = (teams.get_team_session(root_sid) or {})['state'].get('recent_review_history') or {}
        self.assertEqual(len(saved), 8)
        self.assertNotIn('slice-0', saved)
        self.assertNotIn('slice-1', saved)
        self.assertIn('slice-9', saved)

        # PASS clears last_findings
        team_orchestrator._record_review_history_entry(
            history, 'slice-9',
            {'seq': 99, 'verdict': 'PASS', 'clean_reply': 'LGTM'},
            roles['2-2'], warm_reuse=True, scope_paths=['src/f9.py'],
        )
        self.assertEqual(history['slice-9']['last_findings'], '')


class DelegationRoutingTests(unittest.TestCase):
    def setUp(self):
        self.cfg = teams.validate_team_config(teams.tiered_dev_preset())
        self.roles = {r['id']: r for r in teams.active_roles(self.cfg)}

    def _item(self, role_id, brief, *, effort=None, verify=None, scope=None, level=None, mode=None):
        pmeta = {'scope': list(scope)} if scope else {}
        routing = {}
        if level:
            routing['level'] = level
        if mode:
            routing['action_mode'] = mode
        return (self.roles[role_id], brief, False, effort, False, verify, pmeta, routing)

    def test_review_role_correction_avoids_1_2_and_prevents_2_2_self_review(self):
        # 1. to="1-2" mode="review" -> routes to 2-2 when 2-2 did not write
        routed = team_orchestrator._route_dynamic_delegation(
            self._item('1-2', '请审查改动', mode='review'),
            '3-1', '3-1', team_cfg=self.cfg, write_role_ids={'2-1'},
        )
        self.assertEqual(routed['id'], '2-2')
        self.assertEqual(routed['review_routed_from'], '1-2')
        self.assertEqual(routed['worker_binding_role_id'], '2-2#review')
        meta = team_orchestrator._role_routing_metadata(routed)
        self.assertEqual(meta.get('review_routed_from'), '1-2')

        # 2. If 2-2 IS in write_role_ids, must NOT self-review -> stays on 1-2
        routed_no_self = team_orchestrator._route_dynamic_delegation(
            self._item('1-2', '请审查改动', mode='review'),
            '3-1', '3-1', team_cfg=self.cfg, write_role_ids={'2-2'},
        )
        self.assertEqual(routed_no_self['id'], '1-2')
        self.assertIsNone(routed_no_self.get('review_routed_from'))

        # 3. Explicit level="1-2" stays on 1-2
        routed_forced = team_orchestrator._route_dynamic_delegation(
            self._item('1-2', '请审查改动', level='1-2', mode='review'),
            '3-1', '3-1', team_cfg=self.cfg, write_role_ids={'2-1'},
        )
        self.assertEqual(routed_forced['id'], '1-2')

        # 4. If 1-2 itself wrote code this turn, must NOT reroute away (preserves self-review guard)
        routed_self_writer = team_orchestrator._route_dynamic_delegation(
            self._item('1-2', '请审查改动', mode='review'),
            '3-1', '3-1', team_cfg=self.cfg, write_role_ids={'1-2'},
        )
        self.assertEqual(routed_self_writer['id'], '1-2')
        self.assertIsNone(routed_self_writer.get('review_routed_from'))

        # 5. If 2-2 is already reviewing in the same batch, must NOT duplicate 2-2
        routed_batch_dup = team_orchestrator._route_dynamic_delegation(
            self._item('1-2', '请审查改动', mode='review'),
            '3-1', '3-1', team_cfg=self.cfg, write_role_ids={'2-1'}, batch_review_role_ids={'2-2', '1-2'},
        )
        self.assertEqual(routed_batch_dup['id'], '1-2')
        self.assertIsNone(routed_batch_dup.get('review_routed_from'))

    def test_conservative_micro_code_down_routing(self):
        # 1. 1-2 test files -> demotes 2-1 to 1-2
        routed_test = team_orchestrator._route_dynamic_delegation(
            self._item('2-1', '补充单测断言', scope=['tests/test_sample.py', 'styles/panel.css'], mode='code'),
            '3-1', '3-1', team_cfg=self.cfg,
        )
        self.assertEqual(routed_test['id'], '1-2')
        self.assertEqual(routed_test['code_demoted_from'], '2-1')
        self.assertEqual(team_orchestrator._role_routing_metadata(routed_test).get('code_demoted_from'), '2-1')

        # 2. Small revision rework on 1 non-high-risk file extracted from brief -> demotes to 1-2
        routed_rev = team_orchestrator._route_dynamic_delegation(
            self._item('2-1', '按审查意见修复 src/ui/helper.py 空值处理', mode='code'),
            '3-1', '3-1', team_cfg=self.cfg, is_revision=True,
        )
        self.assertEqual(routed_rev['id'], '1-2')
        self.assertEqual(routed_rev['code_demoted_from'], '2-1')

        # 3. High-risk file stays on 2-1 even on revision
        routed_high_risk = team_orchestrator._route_dynamic_delegation(
            self._item('2-1', '修复 tatai/core/auth.py 鉴权逻辑', scope=['tatai/core/auth.py'], mode='code'),
            '3-1', '3-1', team_cfg=self.cfg, is_revision=True,
        )
        self.assertEqual(routed_high_risk['id'], '2-1')
        self.assertIsNone(routed_high_risk.get('code_demoted_from'))

        # 4. Explicit effort="high" stays on 2-1 (clamped to medium without escalation evidence, kept high with effort_reason)
        routed_high_effort = team_orchestrator._route_dynamic_delegation(
            self._item('2-1', '修改单测', scope=['tests/test_sample.py'], effort='high', mode='code'),
            '3-1', '3-1', team_cfg=self.cfg,
        )
        self.assertEqual(routed_high_effort['id'], '2-1')
        self.assertEqual(routed_high_effort['effort'], 'medium')
        self.assertEqual(routed_high_effort.get('effort_clamped_from'), 'high')

        item_with_reason = (
            self.roles['2-1'], '修改单测', False, 'high', False, None,
            {'scope': ['tests/test_sample.py']},
            {'action_mode': 'code', 'effort_reason': '复杂状态机边界核验'},
        )
        routed_reason = team_orchestrator._route_dynamic_delegation(
            item_with_reason, '3-1', '3-1', team_cfg=self.cfg,
        )
        self.assertEqual(routed_reason['id'], '2-1')
        self.assertEqual(routed_reason['effort'], 'high')
        self.assertNotIn('effort_clamped_from', routed_reason)


class AcceptedSnapshotAndGateCtxTests(_IsolatedTeamTestCase):
    def _init_git_repo(self):
        env = {'GIT_AUTHOR_NAME': 'Test', 'GIT_AUTHOR_EMAIL': 't@example.com',
               'GIT_COMMITTER_NAME': 'Test', 'GIT_COMMITTER_EMAIL': 't@example.com', 'PATH': '/usr/bin:/bin:/usr/local/bin'}
        subprocess.run(['git', '-C', str(self.workspace), 'init'], check=True, capture_output=True, env=env)
        (self.workspace / 'app.py').write_text('print("v1")\n', encoding='utf-8')
        subprocess.run(['git', '-C', str(self.workspace), 'add', 'app.py'], check=True, capture_output=True, env=env)
        subprocess.run(['git', '-C', str(self.workspace), 'commit', '-m', 'init'], check=True, capture_output=True, env=env)

    def test_capture_accepted_tree_snapshot_and_final_gate_context_enrichment(self):
        self._init_git_repo()
        root_sid = 'snap-gate-root'
        cfg = teams.validate_team_config(teams.tiered_dev_preset())
        teams.enable_team_session(root_sid, cfg, virtual_root=True)
        self.board.sessions[root_sid] = {
            'session_id': root_sid, 'provider': 'antigravity', 'cwd': str(self.workspace), 'status': 'running',
        }
        teams.append_ledger_entry(
            root_sid, 'role_reply', '已完成实现并通过单测。', role_id='2-1',
            meta={'is_coordinator': False, 'action_mode': 'code', 'permission_mode': 'write', 'changed_files': ['app.py']},
        )
        snap = team_orchestrator.capture_accepted_tree_snapshot(
            self.board, root_sid, str(self.workspace), note='用户确认代码可用',
        )
        self.assertIsNotNone(snap)
        self.assertTrue(snap['accepted_by_user'])
        self.assertEqual(snap['accept_note'], '用户确认代码可用')
        self.assertIsNone(snap['passed_gate_seq'])
        self.assertEqual(len(snap['passed_receipts']), 1)
        self.assertEqual(snap['passed_receipts'][0]['role'], '2-1')

        teams.update_team_state(root_sid, last_verified_snapshot=snap)

        roles = {r['id']: r for r in teams.active_roles(cfg)}

        def close_turn(text, start, reply):
            return team_orchestrator._audit_closing_reply(
                self.board, root_sid, cfg, roles['3-1'],
                {'clean_reply': reply, 'changed_files': [], 'reply_meta': {'host': 'antigravity'}},
                teams.normalize_final_gate(cfg['final_gate']), str(self.workspace),
                user_goal=text, turn_user_text=text,
                turn_start_seq=start, initial_workspace={}, round_number=1, stop_event=Event(),
            )

        query = '当前代码状态怎么样？'
        query_seq = teams.append_ledger_entry(root_sid, 'user', query)
        teams.append_ledger_entry(
            root_sid, 'role_reply', '只读核查确认无异常。', role_id='2-2',
            meta={'action_mode': 'research', 'permission_mode': 'read_only', 'step_status': 'ok'},
        )
        with patch.object(final_gate, 'evaluate', return_value={
            'verdict': 'PASS', 'summary': 'ok', 'hard_issues': [], 'advisory_notes': [],
        }) as evaluate:
            self.assertIsNone(close_turn(query, query_seq, '现在的代码无需改动。'))
            evaluate.assert_not_called()

            request = '必须补齐单测并运行'
            start = teams.append_ledger_entry(root_sid, 'user', request)
            audit = close_turn(request, start, '已核对用户采纳的版本，单测仍待补跑。')

        evaluate.assert_called_once()
        self.assertEqual((audit['gate_verdict'], audit['tier_reason']), ('PASS', 'delivery_review'))
        self.assertEqual(evaluate.call_args.kwargs['prior_verified_tree_snapshot'], {
            'head_sha': snap['head_sha'], 'tree_sha': snap['tree_sha'],
            'passed_gate_seq': None, 'accepted_by_user': True,
        })


class RestartAttachLivenessGuardTests(unittest.TestCase):
    def setUp(self):
        self.board = SimpleNamespace(
            lock=Lock(),
            sessions={},
            followups={},
            antigravity_transcripts={},
            bump_event_seq=lambda: None,
        )
        self.role = {'id': '3-1', 'name': '高级架构师', 'mention': '3-1', 'host': 'antigravity', 'harness': 'app'}

    def test_try_attach_harvests_finished_reply_when_probe_reports_idle(self):
        wsid = 'agy-stale-1'
        self.board.sessions[wsid] = {'status': 'running', 'native_session_id': 'native-1'}
        attach_info = {'worker_sid': wsid, 'baseline_count': 2, 'host': 'antigravity', 'harness': 'app', 'dispatched_at': time.time()}
        idle_probe = {'known': True, 'idle': True, 'running': False, 'tail_awaiting_reply': False}

        with patch.object(team_orchestrator, '_probe_antigravity_worker_status', return_value=idle_probe), \
             patch.object(team_orchestrator, '_extract_latest_assistant_reply', return_value='已完成的终稿回复'):
            reply, sid, base, harness, attached = team_orchestrator._try_attach_inflight_worker(
                self.board, 'root-1', self.role, attach_info, Event(),
            )

        self.assertTrue(attached)
        self.assertEqual(reply, '已完成的终稿回复')
        self.assertEqual(sid, wsid)
        self.assertEqual(base, 2)
        self.assertEqual(harness, 'app')

    def test_try_attach_clears_stale_running_when_idle_and_no_reply(self):
        wsid = 'agy-stale-2'
        self.board.sessions[wsid] = {
            'status': 'running', 'desktop_awaiting_question': True, 'native_session_id': 'native-2',
        }
        attach_info = {'worker_sid': wsid, 'baseline_count': 0, 'host': 'antigravity', 'harness': 'app', 'dispatched_at': time.time()}
        idle_probe = {'known': True, 'idle': True, 'running': False, 'tail_awaiting_reply': False}

        with patch.object(team_orchestrator, '_probe_antigravity_worker_status', return_value=idle_probe), \
             patch.object(team_orchestrator, '_extract_latest_assistant_reply', return_value=''):
            reply, sid, base, harness, attached = team_orchestrator._try_attach_inflight_worker(
                self.board, 'root-2', self.role, attach_info, Event(),
            )

        self.assertFalse(attached)
        self.assertIsNone(reply)
        self.assertIsNone(sid)
        self.assertEqual(self.board.sessions[wsid]['status'], 'completed')
        self.assertFalse(self.board.sessions[wsid]['desktop_awaiting_question'])
        self.assertEqual(self.board.sessions[wsid]['last_event'], 'restart_stale_cleared')

    def test_try_attach_passes_remaining_deadline_when_still_running(self):
        wsid = 'agy-live-1'
        self.board.sessions[wsid] = {'status': 'running', 'native_session_id': 'native-3'}
        dispatched_at = time.time() - 3600.0  # 1 hour elapsed
        attach_info = {'worker_sid': wsid, 'baseline_count': 0, 'host': 'antigravity', 'harness': 'app', 'dispatched_at': dispatched_at}
        running_probe = {'known': True, 'idle': False, 'running': True, 'tail_awaiting_reply': False}
        seen_deadlines = []

        def fake_await(*args, **kwargs):
            seen_deadlines.append(kwargs.get('deadline'))
            return '继续完成的结果'

        with patch.object(team_orchestrator, '_probe_antigravity_worker_status', return_value=running_probe), \
             patch.object(team_orchestrator.teams, 'update_team_state'), \
             patch.object(team_orchestrator, '_await_worker_reply', side_effect=fake_await):
            reply, _, _, _, attached = team_orchestrator._try_attach_inflight_worker(
                self.board, 'root-3', self.role, attach_info, Event(),
            )

        self.assertTrue(attached)
        self.assertEqual(reply, '继续完成的结果')
        self.assertEqual(len(seen_deadlines), 1)
        remaining = seen_deadlines[0] - time.monotonic()
        self.assertLess(remaining, team_orchestrator.WORKER_STEP_TIMEOUT - 3000.0)
        self.assertGreater(remaining, 30.0)

    def test_await_worker_completion_clears_stale_passive_desktop_question_on_probe_idle(self):
        wsid = 'agy-passive-q'
        self.board.sessions[wsid] = {
            'status': 'running',
            'provider': 'antigravity',
            'native_session_id': 'native-q',
            'desktop_awaiting_question': True,
        }
        self.board.followups[wsid] = {'status': 'completed'}
        idle_probe = {'known': True, 'idle': True, 'running': False, 'tail_awaiting_reply': False}

        with patch.object(team_orchestrator, 'PASSIVE_HUMAN_WAIT_PROBE_INTERVAL', 0.05), \
             patch.object(team_orchestrator, '_has_active_human_wait', return_value=False), \
             patch.object(team_orchestrator, '_probe_antigravity_worker_status', return_value=idle_probe) as mock_probe:
            team_orchestrator._await_worker_completion(self.board, wsid, Event())

        mock_probe.assert_called_once()
        self.assertEqual(self.board.sessions[wsid]['status'], 'completed')
        self.assertFalse(self.board.sessions[wsid]['desktop_awaiting_question'])
        self.assertEqual(self.board.sessions[wsid]['last_event'], 'passive_question_stale_cleared')


class EntryCoordinatorMandatoryReviewTests(_IsolatedTeamTestCase):
    def _init_tiered_session(self, root_sid):
        cfg = teams.validate_team_config(teams.tiered_dev_preset())
        cfg['final_gate'] = {
            'enabled': True, 'host': 'codex', 'harness': 'cli', 'model': '', 'effort': 'high', 'max_rejections': 2,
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

    def test_entry_2_2_closing_after_delegated_code_proceeds_directly_to_gate_without_bounce(self):
        root_sid = 'entry-review-guard-1'
        cfg, roles = self._init_tiered_session(root_sid)
        cfg['auto_chain'] = False
        turn_start_seq = teams.append_ledger_entry(root_sid, 'user', '修复消息缓存保护逻辑')

        calls = []
        coord_turn = {'n': 0}

        def fake_worker_exec(role, full_prompt, instr):
            rid = role['id']
            mode = role.get('action_mode')
            calls.append((rid, mode, role.get('worker_binding_role_id'), instr))
            if rid == '2-2' and mode is None:
                coord_turn['n'] += 1
                if coord_turn['n'] == 1:
                    self.assertIn('除非用户明确要求代码审查，否则结单前无需派发同步审查', full_prompt)
                    self.assertIn('派独立只读审查 mode="review"', full_prompt)
                    self.assertNotIn('<tower-delegate to="2-2" mode="review">', full_prompt)
                    self.assertNotIn('结单前必须显式派出独立只读审查', full_prompt)
                    return '<tower-delegate to="2-1" mode="code" scope="app.py">修改缓存保护</tower-delegate>', 'coord-2-2'
                if coord_turn['n'] == 2:
                    self.assertIn('[@2-1', instr)
                    self.assertNotIn('本轮委派改码尚未经过独立只读代码审查', instr)
                    return '已完成修改并自测通过，准备收口。', 'coord-2-2'
                raise AssertionError(f'unexpected coordinator bounce turn {coord_turn["n"]}: {instr}')
            if rid == '2-1' and mode == 'code':
                (self.workspace / 'app.py').write_text('CACHE_LIMIT = 60\n', encoding='utf-8')
                return '已完成缓存保护修改，Ran 3 tests OK。', 'worker-2-1'
            raise AssertionError(f'unexpected call: {rid} {mode}')

        with patch.object(final_gate, 'evaluate', return_value={
            'verdict': 'PASS', 'summary': '终验通过', 'hard_issues': [], 'advisory_notes': [],
        }) as mock_gate:
            outcome = team_orchestrator._run_dynamic_flow(
                self.board, root_sid, cfg, roles['2-2'], '修复消息缓存保护逻辑',
                user_goal='修复消息缓存保护逻辑', turn_start_seq=turn_start_seq,
                turn_user_text='修复消息缓存保护逻辑', worker_executor=fake_worker_exec, stop_event=Event(),
            )

        self.assertEqual(outcome, 'completed')
        mock_gate.assert_called_once()
        self.assertEqual([(c[0], c[1], c[2]) for c in calls], [
            ('2-2', None, None),
            ('2-1', 'code', None),
            ('2-2', None, None),
        ])
        entries = teams.list_ledger_entries(root_sid)
        guard_entries = [e for e in entries if (e.get('meta') or {}).get('missing_independent_review_guard')]
        self.assertEqual(guard_entries, [])
        gate_entries = [e for e in entries if e['entry_kind'] == 'gate']
        self.assertEqual(len(gate_entries), 1)
        self.assertEqual(gate_entries[0]['meta']['gate_verdict'], 'PASS')
        self.assertEqual(gate_entries[0]['meta'].get('gate_tier'), 'light')

    def test_entry_review_guard_skips_direct_small_fix_and_pure_docs_and_no_closeout_bounce(self):
        # 1. Pure docs edit by @1-2 -> no review bounce
        root_doc = 'entry-review-guard-doc'
        cfg, roles = self._init_tiered_session(root_doc)
        start_doc = teams.append_ledger_entry(root_doc, 'user', '更新 README 文档')
        doc_turn = {'n': 0}

        def doc_worker(role, _p, _i):
            if role['id'] == '2-2':
                doc_turn['n'] += 1
                if doc_turn['n'] == 1:
                    return '<tower-delegate to="1-2" mode="code" scope="README.md">补充说明</tower-delegate>', 'c-doc'
                return '文档已更新。', 'c-doc'
            (self.workspace / 'README.md').write_text('# Docs\n', encoding='utf-8')
            return '已更新 README.md。', 'w-doc'

        with patch.object(final_gate, 'evaluate', return_value={
            'verdict': 'PASS', 'summary': '通过', 'hard_issues': [], 'advisory_notes': [],
        }):
            self.assertEqual(team_orchestrator._run_dynamic_flow(
                self.board, root_doc, cfg, roles['2-2'], '更新 README 文档',
                user_goal='更新 README 文档', turn_start_seq=start_doc,
                turn_user_text='更新 README 文档', worker_executor=doc_worker, stop_event=Event(),
            ), 'completed')
        self.assertEqual(doc_turn['n'], 2)

        # 2. Ordinary code delivery by @2-1 proceeds directly to final_gate without pre-gate procedural bounce
        root_cap = 'entry-review-guard-cap'
        cfg2, roles2 = self._init_tiered_session(root_cap)
        start_cap = teams.append_ledger_entry(root_cap, 'user', '修复工具函数')
        cap_turn = {'n': 0}

        def stub_worker(role, _p, _i):
            if role['id'] == '2-2':
                cap_turn['n'] += 1
                if cap_turn['n'] == 1:
                    return '<tower-delegate to="2-1" mode="code" scope="util.py">修改</tower-delegate>', 'c-cap'
                return '已完成修改并验证，直接收口。', 'c-cap'
            (self.workspace / 'util.py').write_text('x = 1\n', encoding='utf-8')
            return '已修改 util.py。', 'w-cap'

        with patch.object(final_gate, 'evaluate', return_value={
            'verdict': 'PASS', 'summary': '门禁接管裁决', 'hard_issues': [], 'advisory_notes': [],
        }) as mock_gate:
            self.assertEqual(team_orchestrator._run_dynamic_flow(
                self.board, root_cap, cfg2, roles2['2-2'], '修复工具函数',
                user_goal='修复工具函数', turn_start_seq=start_cap,
                turn_user_text='修复工具函数', worker_executor=stub_worker, stop_event=Event(),
            ), 'completed')
        self.assertEqual(cap_turn['n'], 2)  # delegate -> proceeded directly to gate without bounce
        mock_gate.assert_called_once()
        self.assertEqual(
            [e for e in teams.list_ledger_entries(root_cap) if (e.get('meta') or {}).get('missing_independent_review_guard')],
            [],
        )

        # 3. If @2-2 itself also wrote code in this turn, bounce must NOT suggest self-reviewing @2-2
        root_self = 'entry-review-guard-self'
        cfg3, roles3 = self._init_tiered_session(root_self)
        start_self = teams.append_ledger_entry(root_self, 'user', '修改配置')
        teams.append_ledger_entry(root_self, 'role_reply', '完成', role_id='2-1', meta={
            'permission_mode': 'write', 'action_mode': 'code', 'changed_files': ['cfg.py'],
        })
        bounce = team_orchestrator._entry_coordinator_missing_review_bounce(
            root_self, cfg3, roles3['2-2'],
            entry_id='2-2', coord_id='3-1', turn_start_seq=start_self,
            write_role_ids={'2-2', '2-1'},
        )
        self.assertIsNotNone(bounce)
        self.assertNotIn('to="2-2"', bounce['instruction'])
        self.assertIn('to="1-2" mode="review"', bounce['instruction'])

    def test_legacy_doc_fetch_file_receipts_only_gate_real_code(self):
        sid = 'legacy-doc-cache'
        cfg, roles = self._init_tiered_session(sid)
        start = teams.append_ledger_entry(sid, 'user', '核对工作区文件')
        cache = ['doc-fetch-resources/token/html5_1.html', 'sub/doc-fetch-resources/tok/a.html (已删除/还原)']
        cache_seq = teams.append_ledger_entry(sid, 'role_reply', '缓存已清理', role_id='2-1', meta={
            'permission_mode': 'write', 'action_mode': 'code', 'changed_files': cache[:1],
            'scoped_changed_files': cache[1:], 'external_changed_files': [str(self.workspace / cache[0])],
        })
        teams.append_ledger_entry(sid, 'role_reply', '只读核对完成', role_id='1-2', meta={
            'permission_mode': 'standard', 'action_mode': 'ops', 'changed_files': [],
        })
        args = (sid, cfg, roles['2-2'])
        review_args = dict(entry_id='2-2', coord_id='3-1', turn_start_seq=start, write_role_ids=set())
        review = team_orchestrator._entry_coordinator_missing_review_bounce
        verify = team_orchestrator._coordinator_missing_verification_bounce
        self.assertIsNone(review(*args, **review_args))
        self.assertIsNone(verify(*args, turn_start_seq=start))
        entries = teams.list_ledger_entries(sid, after_seq=start)
        self.assertEqual(team_orchestrator._latest_write_receipt_seq(entries, roles), 0)

        for path in ('web/index.html', 'templates/login.html', 'my-doc-fetch-resources/a.html', 'app.py'):
            with self.subTest(path=path):
                start = teams.append_ledger_entry(sid, 'user', '修复并验证')
                seq = teams.append_ledger_entry(sid, 'role_reply', '运行测试失败', role_id='2-1', meta={
                    'permission_mode': 'write', 'action_mode': 'code', 'changed_files': [*cache, path],
                })
                bounce = review(*args, **dict(review_args, turn_start_seq=start))
                self.assertEqual((bounce['latest_write_seq'], bounce['changed_files']), (seq, [path]))
                self.assertEqual(verify(*args, turn_start_seq=start)['changed_files'], [path])
                entries = teams.list_ledger_entries(sid, after_seq=cache_seq)
                self.assertEqual(team_orchestrator._latest_write_receipt_seq(entries, roles), seq)

    def test_write_and_commit_in_one_step_invalidates_precommit_review_and_verification(self):
        sid = 'commit-only-write'
        cfg, roles = self._init_tiered_session(sid)
        start = teams.append_ledger_entry(sid, 'user', '修复并验收')
        app = self.workspace / 'app.py'

        def git(*args):
            return subprocess.run(['git', '-C', str(self.workspace), *args], check=True, capture_output=True,
                                  text=True).stdout.strip()

        def commit(message):
            git('add', 'app.py')
            git('-c', 'user.name=Test', '-c', 'user.email=test@example.org', 'commit', '-qm', message)

        git('init', '-q')
        app.write_text('value = 0\n')
        commit('base')
        base_head = git('rev-parse', 'HEAD')
        receipt = self._review_receipt(0, 'PASS', ['app.py'])
        teams.append_ledger_entry(sid, 'role_reply', receipt['text'], role_id=receipt['role_id'], meta=receipt['meta'])
        teams.append_ledger_entry(sid, 'role_reply', 'Ran 3 tests in 0.1s\nOK', role_id='1-2', meta={
            'action_mode': 'ops', 'permission_mode': 'standard', 'changed_files': [],
        })
        before = teams.list_ledger_entries(sid, after_seq=start)
        self.assertTrue(team_orchestrator._receipts_have_clean_independent_review(before, roles))
        self.assertTrue(team_orchestrator._receipts_have_passing_verification(before))

        def worker(*_):
            app.write_text('value = 1\n')
            commit('fix')
            return '已修改并提交。', 'writer'

        result = team_orchestrator._execute_role_step(
            self.board, sid, cfg, dict(roles['2-1'], action_mode='code'), '修改并提交',
            turn_start_seq=start, worker_executor=worker,
        )
        self.assertEqual(result['reply_meta']['changed_files'], ['app.py'])
        self.assertEqual(result['reply_meta']['commit_deltas'][0]['files'], ['app.py'])
        self.assertEqual(git('status', '--short'), '')
        self.assertNotEqual(git('rev-parse', 'HEAD'), base_head)
        after = teams.list_ledger_entries(sid, after_seq=start)
        latest_write_seq = team_orchestrator._latest_write_receipt_seq(after, roles)
        self.assertEqual(latest_write_seq, result['seq'])
        self.assertFalse(team_orchestrator._receipts_have_clean_independent_review(after, roles))
        self.assertFalse(team_orchestrator._receipts_have_passing_verification(after, after_seq=latest_write_seq))
        self.assertTrue(final_gate_evidence.extract_receipt_signals(before, roles=roles)['has_passing_verification'])
        self.assertTrue(final_gate_evidence.extract_receipt_signals(before, roles=roles)['has_independent_review_pass'])
        with patch.object(final_gate, 'explain_gate_mode', wraps=final_gate.explain_gate_mode) as explain, \
             patch.object(final_gate, 'evaluate', return_value={
                 'verdict': 'PASS', 'summary': '已披露需复验', 'hard_issues': [], 'advisory_notes': [],
             }) as evaluate:
            audit = team_orchestrator._audit_closing_reply(
                self.board, sid, cfg, roles['2-2'], {'clean_reply': '已完成修改，仍需复验。', 'reply_meta': {}},
                cfg['final_gate'], str(self.workspace), user_goal='修复并验收', turn_user_text='修复并验收',
                turn_start_seq=start, initial_workspace={}, round_number=1, stop_event=None, turn_start_head=base_head,
            )
        self.assertEqual((audit['gate_tier'], audit['tier_reason']), ('light', 'delivery_review'))
        turn_ctx = explain.call_args.args[1]
        self.assertTrue(turn_ctx['turn_committed'])
        self.assertFalse(turn_ctx['has_passing_verification'])
        self.assertFalse(turn_ctx['has_independent_review'])
        options = evaluate.call_args.kwargs
        self.assertEqual(options['latest_write_seq'], latest_write_seq)
        steps, unresolved = final_gate_evidence.summarize_objective_steps(
            options['receipts'], latest_write_seq=options['latest_write_seq'], roles=options['roles'],
        )
        self.assertEqual(unresolved, [])
        self.assertEqual(steps[-1]['seq'], latest_write_seq)
        self.assertTrue(steps[-1]['committed'])
        self.assertEqual(steps[-1]['changed_files'], ['app.py'])
        self.assertEqual([step['verdict'] for step in steps if step['independent_review']], ['PASS'])
        self.assertTrue(any(step['action_mode'] == 'ops' and step['seq'] < latest_write_seq for step in steps))

    def test_doc_fetch_cache_does_not_disqualify_coordinator_from_independent_review(self):
        sid = 'doc-cache-attribution'
        cfg, roles = self._init_tiered_session(sid)
        start = teams.append_ledger_entry(sid, 'user', '修复前端并独立审查')
        historical = teams.append_ledger_entry(sid, 'role_reply', '旧台账记录了缓存清理', role_id='2-2', meta={
            'permission_mode': 'standard', 'is_coordinator': True,
            'changed_files': ['doc-fetch-resources/tok/html5_1.html (已删除/还原)'],
        })
        tracked = 'doc-fetch-resources/tracked.html'
        (self.workspace / tracked).parent.mkdir()
        (self.workspace / tracked).write_text('<p>before</p>')
        for args in (
            ('init', '-q'), ('add', tracked),
            ('-c', 'user.name=Test', '-c', 'user.email=test@example.org', 'commit', '-qm', 'base'),
        ):
            subprocess.run(['git', '-C', str(self.workspace), *args], check=True, capture_output=True)
        calls = []

        def worker(role, _prompt, instruction):
            calls.append((role['id'], role.get('action_mode')))
            if len(calls) == 1:
                cache = self.workspace / 'sub/doc-fetch-resources/tok/a.html'
                cache.parent.mkdir(parents=True)
                cache.write_text('<p>downloaded</p>')
                return f'<tower-delegate to="2-1" mode="code" scope="{tracked}">更新已跟踪文件</tower-delegate>', 'lead'
            if role['id'] == '2-1':
                (self.workspace / tracked).write_text('<p>after</p>')
                return '已修改已跟踪文件。', 'writer'
            if role.get('action_mode') == 'review':
                return '<tower-verdict status="PASS">核验通过</tower-verdict>', 'reviewer'
            if len(calls) == 3:
                self.assertIn(tracked, instruction)
                return f'<tower-delegate to="2-2" mode="review" scope="{tracked}">独立审查</tower-delegate>', 'lead'
            return '已完成修改及独立审查。', 'lead'

        with patch.object(final_gate, 'evaluate', return_value={
            'verdict': 'PASS', 'summary': '通过', 'hard_issues': [], 'advisory_notes': [],
        }):
            status = team_orchestrator._run_dynamic_flow(
                self.board, sid, cfg, roles['2-2'], '修复前端并独立审查',
                turn_start_seq=start, worker_executor=worker, resume_frame={},
            )
        self.assertEqual(status, 'completed')
        self.assertIn(('2-2', 'review'), calls)
        replies = [entry for entry in teams.list_ledger_entries(sid, after_seq=historical)
                   if entry['entry_kind'] == 'role_reply']
        self.assertEqual(replies[0]['meta']['changed_files'], [])
        self.assertEqual(replies[1]['meta']['tracked_doc_fetch_paths'], [tracked])
        self.assertEqual(team_orchestrator._step_changed_files(replies[1]['meta']), [tracked])

    def test_new_write_rearms_review_guard_without_new_review(self):
        sid = 'repeat-write-review-guard'
        cfg, roles = self._init_tiered_session(sid)
        start = teams.append_ledger_entry(sid, 'user', '修复工具')
        args = (sid, cfg, roles['2-2'])
        kwargs = dict(entry_id='2-2', coord_id='3-1', turn_start_seq=start, write_role_ids={'2-1'})
        guard = team_orchestrator._entry_coordinator_missing_review_bounce
        meta = {'permission_mode': 'write', 'action_mode': 'code', 'changed_files': ['app.py']}
        teams.append_ledger_entry(sid, 'role_reply', '首轮修改', role_id='2-1', meta=meta)
        initial = guard(*args, **kwargs)
        kwargs.update(last_bounced_review_seq=initial['latest_review_seq'],
                      last_bounced_write_seq=initial['latest_write_seq'])
        self.assertIsNone(guard(*args, **kwargs))
        seq = teams.append_ledger_entry(sid, 'role_reply', '第二轮修改', role_id='2-1', meta=meta)
        self.assertEqual(guard(*args, **kwargs)['latest_write_seq'], seq)
        self.assertIsNone(guard(*args, **dict(kwargs, write_role_ids={'2-2', '2-1', '1-2'}, allow_escalation=False)))
        self.assertIn('escalate="true"', guard(*args, **dict(kwargs, write_role_ids={'2-2', '2-1', '1-2'}))['delegate_tag'])

    @staticmethod
    def _review_receipt(seq, verdict, scope=(), label='', role='2-2'):
        return {'seq': seq, 'role_id': role, 'text': f'审查结论：{verdict}',
                'meta': {'verdict': verdict, 'action_mode': 'review', 'permission_mode': 'read_only',
                         'scope_paths': scope, 'slice_label': label}}

    def test_clean_reviews_cover_only_prior_findings_within_their_scope(self):
        review = self._review_receipt
        revise_a = review(2, 'REVISE', ['a.py'], 'review-p1')
        revise_b = review(3, 'REVISE', ['b.py'], 'review-p2')
        cases = [
            (True, [revise_a, revise_b, review(4, 'PASS', ['a.py', 'b.py'])]),
            (True, [revise_a, revise_b, review(4, 'PASS')]),
            (True, [review(2, 'REVISE', [r'./tatai\core\a.py (已删除/还原)', 'b.py']),
                    review(4, 'PASS', ['tatai/core']), review(5, 'PASS', ['b.py'])]),
            (True, [review(2, 'REVISE', label='review-p1'), review(4, 'PASS', label=' review-p1 ')]),
            (False, [revise_a, revise_b, review(4, 'PASS', ['a.py'])]),
            (False, [review(2, 'REVISE', ['a.py', 'b.py']), review(4, 'PASS', ['a.py'])]),
            (False, [review(2, 'REVISE', ['tatai/core']), review(4, 'PASS', ['tatai/core/a.py'])]),
            (False, [review(2, 'REVISE'), review(4, 'PASS', ['a.py'])]),
            (False, [review(2, 'REVISE', label='review-p1'), review(4, 'PASS', ['a.py'], 'review-p1')]),
            (False, [review(2, 'PASS'), review(4, 'REVISE')]),
        ]
        for clean, entries in cases:
            with self.subTest(entries=entries):
                self.assertIs(team_orchestrator._receipts_have_clean_independent_review(entries, {}), clean)
                self.assertIs(team_orchestrator._receipts_have_unresolved_failure_signal(entries), not clean)

    def test_audit_ignores_covered_review_failure_but_keeps_specialist_failure(self):
        for covered, ops_failed in ((True, False), (False, False), (True, True)):
            with self.subTest(covered=covered, ops_failed=ops_failed):
                sid = f'audit-review-{covered}-{ops_failed}'
                cfg, roles = self._init_tiered_session(sid)
                start = teams.append_ledger_entry(sid, 'user', '修复并验收')
                teams.append_ledger_entry(sid, 'role_reply', '修改应用。', role_id='2-1', meta={
                    'action_mode': 'code', 'changed_files': ['app.py', 'api.py'],
                })
                review_seqs = []
                for verdict, scope, rid, label in (
                    ('REVISE', ['app.py'], '2-2', 'review-p1'),
                    ('REVISE', ['api.py'], '2-2', 'review-p2'),
                    ('PASS', ['app.py', 'api.py'] if covered else ['app.py'], '1-2', ''),
                ):
                    receipt = self._review_receipt(0, verdict, scope, label, role=rid)
                    review_seqs.append(teams.append_ledger_entry(
                        sid, 'role_reply', receipt['text'], role_id=rid, meta=receipt['meta'],
                    ))
                expected_unresolved = [] if covered else [review_seqs[1]]
                if ops_failed:
                    expected_unresolved.append(teams.append_ledger_entry(
                        sid, 'role_reply', '验证命令未通过', role_id='1-2',
                        meta={'action_mode': 'ops', 'permission_mode': 'standard', 'step_status': 'failed'},
                    ))
                with patch.object(final_gate, 'explain_gate_mode', wraps=final_gate.explain_gate_mode) as explain, \
                     patch.object(final_gate, 'evaluate', return_value={
                         'verdict': 'PASS', 'summary': '已如实披露验收状态',
                         'hard_issues': [], 'advisory_notes': [],
                     }) as evaluate:
                    audit = team_orchestrator._audit_closing_reply(
                        self.board, sid, cfg, roles['2-2'],
                        {'clean_reply': '已完成修改，审查与验收状态见回执。', 'reply_meta': {}},
                        cfg['final_gate'], str(self.workspace), user_goal='修复并验收', turn_user_text='修复并验收',
                        turn_start_seq=start, initial_workspace={}, round_number=1, stop_event=None,
                    )
                self.assertEqual(audit['tier_reason'], 'delivery_review')
                self.assertIs(explain.call_args.args[1]['has_failure_signal'], bool(expected_unresolved))
                options = evaluate.call_args.kwargs
                receipts = options['receipts']
                steps, unresolved = final_gate_evidence.summarize_objective_steps(
                    receipts, latest_write_seq=options['latest_write_seq'], roles=options['roles'],
                )
                self.assertEqual(unresolved, expected_unresolved)
                verdicts = {step['seq']: step['verdict'] for step in steps if step['independent_review']}
                self.assertEqual(verdicts, dict(zip(review_seqs, ('REVISE', 'REVISE', 'PASS'))))
                self.assertEqual(audit['eval_snapshot']['unresolved_failure_seqs'], expected_unresolved)
                self.assertEqual(audit['eval_snapshot']['receipt_count'], len(steps))

    def test_blocked_escalation_is_rewritten_without_committing_draft(self):
        sid = 'workflow-blocked-escalation'
        cfg, roles = self._init_tiered_session(sid)
        cfg['final_gate']['enabled'] = False
        start = teams.append_ledger_entry(sid, 'user', '核对修订')
        calls = []

        def worker(role, prompt, instruction):
            self.assertEqual(role['id'], '2-2')
            self.assertNotIn('escalate="true"', prompt)
            self.assertIn('禁止向架构总控 @3-1 升级交棒', prompt)
            calls.append(instruction)
            if len(calls) == 1:
                return '内部交棒草稿。<tower-delegate to="3-1" escalate="true">接管</tower-delegate>', sid
            self.assertIn('交棒草稿已拦截', instruction)
            return '修订已核对，待业务确认。', sid

        self.assertEqual(team_orchestrator._run_dynamic_flow(
            self.board, sid, cfg, roles['2-2'], '核对修订', turn_start_seq=start,
            root_req_id='workflow_test', worker_executor=worker,
        ), 'completed')
        entries = teams.list_ledger_entries(sid, after_seq=start)
        self.assertEqual(len(calls), 2)
        self.assertEqual([e['text'] for e in entries if e['entry_kind'] == 'role_reply'], ['修订已核对，待业务确认。'])
        self.assertEqual([e['meta']['targets'] for e in entries if e['meta'].get('blocked_escalation_guard')], [['3-1']])

    def test_disabled_escalation_is_withheld_without_terminal_commit_deferral(self):
        sid = 'escalation-withheld'
        cfg, roles = self._init_tiered_session(sid)
        result = team_orchestrator._execute_role_step(
            self.board, sid, cfg, roles['2-2'], '继续核对',
            dynamic_controller=True, allow_delegation=True, allow_escalation=False,
            defer_terminal_commit=False,
            worker_executor=lambda *_: ('<tower-delegate to="3-1" escalate="true">接管</tower-delegate>', sid),
        )
        self.assertIsNone(result['seq'])
        self.assertEqual(result['blocked_escalations'], ['3-1'])
        self.assertFalse(any(e['entry_kind'] == 'role_reply' for e in teams.list_ledger_entries(sid)))

    def test_forbidden_escalation_fails_closed_on_repeat_or_exhausted_budget(self):
        for exhausted in (False, True):
            with self.subTest(exhausted=exhausted):
                sid = f'workflow-escalation-failed-{exhausted}'
                cfg, roles = self._init_tiered_session(sid)
                start = teams.append_ledger_entry(sid, 'user', '核对修订')
                calls = []

                def worker(role, _prompt, instruction):
                    calls.append(role['id'])
                    # Without the attribute, a direct first-line delegation to the architect is also blocked.
                    return '<tower-delegate to="3-1">内部交棒，请接管</tower-delegate>', sid

                with self.assertRaisesRegex(RuntimeError, '本轮不允许升级交棒'):
                    team_orchestrator._run_dynamic_flow(
                        self.board, sid, cfg, roles['2-2'], '核对修订', turn_start_seq=start,
                        root_req_id='workflow_test', worker_executor=worker,
                        resume_frame={'budget_hops': cfg['max_hops']} if exhausted else None,
                    )
                entries = teams.list_ledger_entries(sid, after_seq=start)
                self.assertEqual(calls, ['2-2'] * (1 if exhausted else 3))
                bounces = [e['meta']['bounce_count'] for e in entries if e['meta'].get('blocked_escalation_guard')]
                self.assertEqual(bounces, [1] if exhausted else [1, 2, 3])
                self.assertFalse(any(e['entry_kind'] in {'role_reply', 'gate'} for e in entries))

    def test_valid_delegation_resets_consecutive_blocked_escalation_count(self):
        sid = 'workflow-escalation-reset'
        cfg, roles = self._init_tiered_session(sid)
        cfg['final_gate']['enabled'] = False
        start = teams.append_ledger_entry(sid, 'user', '核对修订')
        blocked = '<tower-delegate to="3-1" escalate="true">内部交棒草稿</tower-delegate>'
        replies = iter([
            blocked,
            '<tower-delegate to="1-2" mode="research">核对修订范围</tower-delegate>',
            blocked, blocked, '修订已核对。',
        ])
        calls = []

        def worker(role, _prompt, _instruction):
            calls.append(role['id'])
            if role['id'] == '1-2':
                return '已核对修订范围。', 'researcher'
            return next(replies), sid

        self.assertEqual(team_orchestrator._run_dynamic_flow(
            self.board, sid, cfg, roles['2-2'], '核对修订', turn_start_seq=start,
            root_req_id='workflow_test', worker_executor=worker,
        ), 'completed')
        self.assertEqual(calls, ['2-2', '2-2', '1-2', '2-2', '2-2', '2-2'])
        entries = teams.list_ledger_entries(sid, after_seq=start)
        bounces = [e['meta']['bounce_count'] for e in entries if e['meta'].get('blocked_escalation_guard')]
        self.assertEqual(bounces, [1, 1, 2])
        role_replies = [entry['text'] for entry in entries if entry['entry_kind'] == 'role_reply']
        self.assertEqual(role_replies[-1], '修订已核对。')
        self.assertFalse(any('内部交棒草稿' in text for text in role_replies))

    def test_normal_dynamic_flow_preserves_architect_escalation(self):
        sid = 'normal-escalation'
        cfg, roles = self._init_tiered_session(sid)
        cfg['final_gate']['enabled'] = False
        start = teams.append_ledger_entry(sid, 'user', '处理架构改动')
        calls = []

        def worker(role, prompt, instruction):
            calls.append((role['id'], role.get('action_mode')))
            if role['id'] == '2-2':
                self.assertIn('escalate="true"', prompt)
                return '<tower-delegate to="3-1" escalate="true">接管架构任务</tower-delegate>', 'lead'
            self.assertIn('接管架构任务', instruction)
            return '已由架构总控完成处理。', 'architect'

        self.assertEqual(team_orchestrator._run_dynamic_flow(
            self.board, sid, cfg, roles['2-2'], '处理架构改动', turn_start_seq=start, worker_executor=worker,
        ), 'completed')
        self.assertEqual(calls, [('2-2', None), ('3-1', 'escalate')])


if __name__ == '__main__':
    unittest.main()
