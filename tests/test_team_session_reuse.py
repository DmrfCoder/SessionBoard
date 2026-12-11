"""Tests for persistent team worker session reuse, fixed concurrency slot pools,
anti-bias review isolation, cold-cache + hard-ceiling rotation, retired Codex thread archiving,
and prompt guidance removal of `fresh="true"`.
"""
from pathlib import Path
import sys
import tempfile
from threading import Lock
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

from tatai import paths
from tatai.core import final_gate, team_orchestrator, teams


class TeamSessionReuseTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.data_dir = Path(self._tmp.name)
        self.repo_dir = self.data_dir / 'repo'
        self.repo_dir.mkdir(parents=True, exist_ok=True)
        self._orig_data_dir = paths.DATA_DIR
        paths.DATA_DIR = self.data_dir
        self.addCleanup(self._restore_paths)
        fg_patch = patch.object(
            final_gate,
            'evaluate',
            return_value={'verdict': 'PASS', 'summary': 'mock pass', 'hard_issues': [], 'item_updates': []},
        )
        fg_patch.start()
        self.addCleanup(fg_patch.stop)
        self.board = SimpleNamespace(
            lock=Lock(),
            sessions={},
            followups={},
            rollout_paths={},
            hook_policy_diagnostics={},
            bump_event_seq=lambda: None,
        )
        self.root_sid = 'root-reuse-1'
        self.board.sessions[self.root_sid] = {
            'session_id': self.root_sid,
            'provider': 'codex',
            'cwd': str(self.repo_dir),
            'title': 'Reuse Policy Root',
            'status': 'completed',
        }

    def _restore_paths(self):
        paths.DATA_DIR = self._orig_data_dir

    def _make_tiered_team(self):
        cfg = teams.validate_team_config(teams.tiered_dev_preset())
        teams.enable_team_session(self.root_sid, cfg)
        return cfg

    def _make_daily_team(self):
        cfg = teams.validate_team_config(teams.daily_dev_preset())
        teams.enable_team_session(self.root_sid, cfg)
        return cfg

    def _role_by_id(self, cfg, role_id):
        return next(r for r in cfg['roles'] if r['id'] == role_id)

    def test_resolve_role_session_policy_defaults_to_reuse_within_turn(self):
        cfg = self._make_daily_team()
        by_id = {r['id']: r for r in cfg['roles']}
        self.assertEqual(teams.resolve_role_session_policy(cfg, by_id['lead'], is_coordinator=True), 'reuse')
        self.assertEqual(
            teams.resolve_role_session_policy(cfg, dict(by_id['reviewer'], session_policy='fresh'), is_root_worker=True),
            'reuse',
        )
        # Read-only / review_gate / reviewer / researcher default to reuse_within_turn unless explicitly fresh.
        self.assertEqual(teams.resolve_role_session_policy(cfg, by_id['reviewer']), 'reuse_within_turn')
        self.assertEqual(teams.resolve_role_session_policy(cfg, by_id['researcher']), 'reuse_within_turn')
        self.assertEqual(
            teams.resolve_role_session_policy(cfg, {'id': 'r1', 'mention': 'r1', 'permission_mode': 'read_only', 'review_gate': True}),
            'reuse_within_turn',
        )
        self.assertEqual(teams.resolve_role_session_policy(cfg, by_id['coder']), 'reuse_within_turn')
        self.assertEqual(teams.resolve_role_session_policy(cfg, dict(by_id['reviewer'], session_policy='fresh')), 'fresh')
        self.assertEqual(teams.resolve_role_session_policy(cfg, dict(by_id['coder'], session_policy='reuse')), 'reuse')

    def test_prompts_remove_fresh_true_guidance_and_document_reuse(self):
        cfg = self._make_daily_team()
        lead = self._role_by_id(cfg, 'lead')
        self.assertNotIn('fresh="true"', lead['prompt'])
        self.assertIn('默认持续复用原会话', lead['prompt'])

        prompt, _ = teams.build_worker_prompt_with_delta(
            self.root_sid,
            cfg,
            lead,
            '测试委派协议',
            is_coordinator=True,
            allow_delegation=True,
        )
        proto = prompt.split('委派协议')[1]
        self.assertNotIn('fresh="true"', proto)
        self.assertIn('同角色默认持续复用原会话', proto)

    def test_research_reuses_role_slot_and_review_isolates_with_reuse(self):
        cfg = self._make_tiered_team()
        light = self._role_by_id(cfg, '1-2')
        senior = self._role_by_id(cfg, '2-2')

        # Default research on non-coordinator reuses the role's primary slot (no #research split).
        res_default = team_orchestrator._apply_level_and_mode_routing(light, action_mode='research', team_cfg=cfg)
        self.assertEqual(res_default['permission_mode'], 'read_only')
        self.assertEqual(res_default['session_policy'], 'reuse_within_turn')
        self.assertNotIn('worker_binding_role_id', res_default)

        # Custom research route with different host/model isolates into reusable <role>#research slot.
        custom_cfg = dict(cfg, research_route={'mode': 'custom', 'host': 'claude', 'harness': 'cli', 'model': 'sonnet', 'effort': 'medium'})
        res_custom = team_orchestrator._apply_level_and_mode_routing(light, action_mode='research', team_cfg=custom_cfg)
        self.assertEqual(res_custom['worker_binding_role_id'], '1-2#research')
        self.assertEqual(res_custom['session_policy'], 'reuse_within_turn')

        # Review ALWAYS isolates into <role>#review (anti-self-review bias) and defaults to reuse_within_turn.
        rev_role = team_orchestrator._apply_level_and_mode_routing(senior, action_mode='review', team_cfg=cfg)
        self.assertEqual(rev_role['worker_binding_role_id'], '2-2#review')
        self.assertEqual(rev_role['session_policy'], 'reuse_within_turn')
        self.assertEqual(rev_role['permission_mode'], 'read_only')
        self.assertTrue(rev_role['review_gate'])

    def test_binding_role_id_persists_and_reuses_across_steps(self):
        cfg = self._make_tiered_team()
        senior = self._role_by_id(cfg, '2-2')
        rev_role = team_orchestrator._apply_level_and_mode_routing(senior, action_mode='review', team_cfg=cfg)

        calls = []

        def fake_executor(role, full_prompt, instruction):
            calls.append((role.get('worker_binding_role_id'), role.get('action_mode'), instruction))
            return '<tower-verdict status="REVISE">请修复边界</tower-verdict>', 'worker-rev-1'

        res1 = team_orchestrator._execute_role_attempt(
            self.board,
            self.root_sid,
            cfg,
            rev_role,
            '第一轮代码审查',
            expect_verdict=True,
            worker_executor=fake_executor,
        )
        self.assertEqual(res1['worker_binding_role_id'], '2-2#review')
        self.assertEqual(res1['worker_sid'], 'worker-rev-1')
        self.assertFalse(res1['reply_meta'].get('session_rotated'))

        # Register the worker session as warm in board.sessions.
        now = time.time()
        self.board.sessions['worker-rev-1'] = {
            'session_id': 'worker-rev-1',
            'provider': rev_role['host'],
            'context_tokens': 65_000,
            'context_window': 272_000,
            'compaction_count': 0,
            'last_activity_at': now - 30,
            'updated_at': now - 30,
        }

        # Second review call on the same 2-2#review slot MUST reuse worker-rev-1 (no forced reset).
        def fake_executor_r2(role, full_prompt, instruction):
            calls.append((role.get('worker_binding_role_id'), role.get('action_mode'), instruction))
            return '<tower-verdict status="PASS">复审通过</tower-verdict>', 'worker-rev-1'

        res2 = team_orchestrator._execute_role_attempt(
            self.board,
            self.root_sid,
            cfg,
            rev_role,
            '第二轮复审',
            expect_verdict=True,
            worker_executor=fake_executor_r2,
        )
        self.assertEqual(res2['worker_binding_role_id'], '2-2#review')
        self.assertEqual(res2['worker_sid'], 'worker-rev-1')
        self.assertFalse(res2['reply_meta'].get('session_rotated'))
        workers = teams.get_team_session(self.root_sid)['workers']
        self.assertIn('2-2#review', workers)
        self.assertEqual(workers['2-2#review']['worker_session_id'], 'worker-rev-1')

    def test_hot_cache_no_premature_rotation_and_cold_or_hard_ceiling_rotates(self):
        cfg = self._make_daily_team()
        ops_role = dict(self._role_by_id(cfg, 'ops'), action_mode='ops')
        coder_role = dict(self._role_by_id(cfg, 'coder'), action_mode='code')
        now = time.time()

        # Bind warm QA/Ops worker with 150k tokens (< 78% of 272k) and 1 compaction -> MUST NOT rotate while hot.
        teams.bind_worker_session(self.root_sid, 'ops', 'ops-sid-1', ops_role['host'], 'ops-sid-1')
        self.board.sessions['ops-sid-1'] = {
            'session_id': 'ops-sid-1',
            'provider': ops_role['host'],
            'context_tokens': 150_000,
            'context_window': 272_000,
            'compaction_count': 1,
            'total_tokens': 4_000_000,
            'last_activity_at': now - 120,
            'updated_at': now - 120,
        }
        res_ops_hot = team_orchestrator._execute_role_attempt(
            self.board,
            self.root_sid,
            cfg,
            ops_role,
            '继续部署验证',
            turn_start_seq=99,
            worker_executor=lambda r, fp, ins: ('ok\n<tower-step-status>ok</tower-step-status>', 'ops-sid-1'),
        )
        self.assertFalse(res_ops_hot['reply_meta'].get('session_rotated'))

        # Same Ops worker after 11 minutes idle (>= 600s) with 180k tokens (< 78% of 272k) -> MUST NOT rotate on TTL (P3).
        self.board.sessions['ops-sid-1'].update(
            context_tokens=180_000,
            last_activity_at=now - 660,
            updated_at=now - 660,
        )
        res_ops_cold = team_orchestrator._execute_role_attempt(
            self.board,
            self.root_sid,
            cfg,
            ops_role,
            '冷缓存后再次部署',
            worker_executor=lambda r, fp, ins: ('ok\n<tower-step-status>ok</tower-step-status>', 'ops-sid-1'),
        )
        self.assertFalse(res_ops_cold['reply_meta'].get('session_rotated'))
        self.assertIsNone(res_ops_cold['reply_meta'].get('rotation_reason'))

        # Coder: hot cache across new turn with 150k tokens & disjoint scope -> MUST NOT rotate.
        teams.bind_worker_session(self.root_sid, 'coder', 'coder-sid-1', coder_role['host'], 'coder-sid-1')
        self.board.sessions['coder-sid-1'] = {
            'session_id': 'coder-sid-1',
            'provider': coder_role['host'],
            'context_tokens': 150_000,
            'context_window': 272_000,
            'compaction_count': 1,
            'total_tokens': 3_500_000,
            'last_activity_at': now - 60,
            'updated_at': now - 60,
        }
        res_coder_hot = team_orchestrator._execute_role_attempt(
            self.board,
            self.root_sid,
            cfg,
            coder_role,
            '修改另一个模块',
            turn_start_seq=99,
            scope_paths=['web/new_module.js'],
            worker_executor=lambda r, fp, ins: ('ok\n<tower-step-status>ok</tower-step-status>', 'coder-sid-1'),
        )
        self.assertFalse(res_coder_hot['reply_meta'].get('session_rotated'))

        # Coder: cold cache (>= 600s) with 80k or 180k (< 78% of 272k) -> MUST NOT rotate on idle time (P3).
        self.board.sessions['coder-sid-1'].update(
            context_tokens=180_000,
            compaction_count=0,
            last_activity_at=now - 700,
            updated_at=now - 700,
        )
        res_coder_cold_idle = team_orchestrator._execute_role_attempt(
            self.board,
            self.root_sid,
            cfg,
            coder_role,
            '长等待后继续复用',
            worker_executor=lambda r, fp, ins: ('ok\n<tower-step-status>ok</tower-step-status>', 'coder-sid-1'),
        )
        self.assertFalse(res_coder_cold_idle['reply_meta'].get('session_rotated'))
        self.assertIsNone(res_coder_cold_idle['reply_meta'].get('rotation_reason'))

        # Coder: hitting hard window ceiling (>= 78% of 200k = 156k) -> MUST rotate with intra_turn_high_context.
        self.board.sessions['coder-sid-1'].update(
            context_tokens=156_000,
            context_window=200_000,
            compaction_count=0,
            last_activity_at=now - 10,
            updated_at=now - 10,
        )
        res_coder_ceiling = team_orchestrator._execute_role_attempt(
            self.board,
            self.root_sid,
            cfg,
            coder_role,
            '逼近窗口上限轮转',
            worker_executor=lambda r, fp, ins: ('ok\n<tower-step-status>ok</tower-step-status>', 'coder-sid-3'),
        )
        self.assertTrue(res_coder_ceiling['reply_meta'].get('session_rotated'))
        self.assertEqual(res_coder_ceiling['reply_meta'].get('rotation_reason'), 'intra_turn_high_context')

        # Coordinator cold cache threshold constants aligned to 10m / 200k.
        self.assertEqual(team_orchestrator.COORDINATOR_COLD_CACHE_TTL_SECS, 600.0)
        self.assertEqual(team_orchestrator.COORDINATOR_COLD_ROTATE_MIN_TOKENS, 200_000)
        self.assertEqual(team_orchestrator.COORDINATOR_INTRA_TURN_COLD_MIN_TOKENS, 200_000)

    def test_retired_codex_worker_archived_only_on_rotation(self):
        cfg = self._make_daily_team()
        coder_role = dict(self._role_by_id(cfg, 'coder'), host='codex', action_mode='code')
        old_uuid = '11111111-1111-4111-8111-111111111111'
        new_uuid = '22222222-2222-4222-8222-222222222222'
        teams.bind_worker_session(self.root_sid, 'coder', old_uuid, 'codex', old_uuid)
        now = time.time()
        self.board.sessions[old_uuid] = {
            'session_id': old_uuid,
            'native_session_id': old_uuid,
            'provider': 'codex',
            'context_tokens': 50_000,
            'context_window': 272_000,
            'compaction_count': 0,
            'last_activity_at': now - 15,
            'updated_at': now - 15,
        }

        with patch.object(team_orchestrator, 'schedule_archive_codex_background_thread', return_value=True) as mock_arch:
            # Reused active worker: MUST NOT archive.
            team_orchestrator._execute_role_attempt(
                self.board,
                self.root_sid,
                cfg,
                coder_role,
                '活跃复用不归档',
                worker_executor=lambda r, fp, ins: ('ok\n<tower-step-status>ok</tower-step-status>', old_uuid),
            )
            mock_arch.assert_not_called()

            # Rotated worker (hitting context ceiling): old Codex thread MUST be archived once new worker binds.
            self.board.sessions[old_uuid]['context_tokens'] = 220_000
            team_orchestrator._execute_role_attempt(
                self.board,
                self.root_sid,
                cfg,
                coder_role,
                '轮转退役归档旧线程',
                worker_executor=lambda r, fp, ins: ('ok\n<tower-step-status>ok</tower-step-status>', new_uuid),
            )
            mock_arch.assert_called_once_with(old_uuid)

            # Safety guard: root session is never archived.
            mock_arch.reset_mock()
            self.assertFalse(
                team_orchestrator._retire_replaced_codex_worker(
                    self.board,
                    self.root_sid,
                    {'provider': 'codex', 'worker_session_id': self.root_sid, 'native_session_id': self.root_sid},
                    new_worker_sid=new_uuid,
                )
            )
            mock_arch.assert_not_called()

    def test_parallel_batch_uses_fixed_concurrency_slot_pool_across_waves(self):
        cfg = self._make_tiered_team()
        lead = self._role_by_id(cfg, '3-1')
        seen_bindings = []
        created_workers = {}
        wave_counter = {'lead': 0}

        def fake_executor(role, full_prompt, instruction):
            if role['id'] == '3-1':
                wave_counter['lead'] += 1
                if wave_counter['lead'] == 1:
                    return (
                        '<tower-delegate to="1-2" mode="code" slice="s1" scope="a.py">改 a</tower-delegate>\n'
                        '<tower-delegate to="1-2" mode="code" slice="s2" scope="b.py">改 b</tower-delegate>\n'
                        '<tower-delegate to="1-2" mode="code" slice="s3" scope="c.py">改 c</tower-delegate>',
                        'coord-sid',
                    )
                if wave_counter['lead'] == 2:
                    return (
                        '<tower-delegate to="1-2" mode="code" slice="s4" scope="d.py">改 d</tower-delegate>\n'
                        '<tower-delegate to="1-2" mode="code" slice="s5" scope="e.py">改 e</tower-delegate>\n'
                        '<tower-delegate to="1-2" mode="code" slice="s6" scope="f.py">改 f</tower-delegate>',
                        'coord-sid',
                    )
                return '全部完成', 'coord-sid'
            # Non-coordinator worker: reuse existing worker_session_id if bound to this slot.
            info = teams.get_team_session(self.root_sid) or {}
            # Inspect which binding slot was passed by checking workers table after or via patched _execute_role_attempt.
            wsid = f"w-{role['id']}-{len(created_workers) + 1}"
            return 'done\n<tower-step-status>ok</tower-step-status>', wsid

        orig_exec = team_orchestrator._execute_role_attempt

        def spy_exec(*args, **kwargs):
            role = args[3]
            if role['id'] == '1-2':
                binding = kwargs.get('worker_binding_role_id') or role.get('worker_binding_role_id') or role['id']
                seen_bindings.append(binding)
                info = teams.get_team_session(self.root_sid) or {}
                existing = (info.get('workers') or {}).get(binding)
                # Ensure worker_executor returns the existing session id when reused, or a new one per slot.
                sid = existing['worker_session_id'] if existing else created_workers.setdefault(binding, f'slot-sid-{len(created_workers) + 1}')
                kwargs = dict(kwargs)
                kwargs['worker_executor'] = lambda r, fp, ins, _sid=sid: ('done\n<tower-step-status>ok</tower-step-status>', _sid)
            return orig_exec(*args, **kwargs)

        with patch.object(team_orchestrator, '_execute_role_attempt', side_effect=spy_exec):
            team_orchestrator._run_dynamic_flow(
                self.board,
                self.root_sid,
                cfg,
                lead,
                '两波三并发测试',
                worker_executor=fake_executor,
                turn_start_seq=1,
            )

        # Wave 1 + Wave 2 = 6 steps, but strictly 3 deterministic slot keys reused!
        self.assertEqual(len(seen_bindings), 6)
        self.assertEqual(set(seen_bindings[:3]), {'1-2', '1-2#slot2', '1-2#slot3'})
        self.assertEqual(set(seen_bindings[3:]), {'1-2', '1-2#slot2', '1-2#slot3'})
        self.assertEqual(len(created_workers), 3)
        workers = teams.get_team_session(self.root_sid)['workers']
        for key in ('1-2', '1-2#slot2', '1-2#slot3'):
            self.assertIn(key, workers)

    def test_p4_routine_force_fresh_ignored_on_healthy_worker_but_resets_unhealthy_or_canceled(self):
        cfg = self._make_daily_team()
        coder_role = dict(self._role_by_id(cfg, 'coder'), action_mode='code')
        now = time.time()
        teams.bind_worker_session(self.root_sid, 'coder', 'coder-healthy-1', coder_role['host'], 'coder-healthy-1')
        self.board.sessions['coder-healthy-1'] = {
            'session_id': 'coder-healthy-1',
            'provider': coder_role['host'],
            'status': 'completed',
            'context_tokens': 60_000,
            'context_window': 272_000,
            'compaction_count': 0,
            'last_activity_at': now - 30,
            'updated_at': now - 30,
        }
        # Routine model-emitted force_fresh on a healthy worker MUST reuse existing worker.
        res_healthy = team_orchestrator._execute_role_attempt(
            self.board,
            self.root_sid,
            cfg,
            coder_role,
            '常规委派误带 fresh',
            force_fresh=True,
            worker_executor=lambda r, fp, ins: ('ok', 'coder-healthy-1'),
        )
        self.assertFalse(res_healthy['reply_meta'].get('session_rotated'))
        self.assertIsNone(res_healthy['reply_meta'].get('rotation_reason'))

        # Unhealthy ('failed') worker with force_fresh=True MUST reset cleanly.
        self.board.sessions['coder-healthy-1']['status'] = 'failed'
        res_failed = team_orchestrator._execute_role_attempt(
            self.board,
            self.root_sid,
            cfg,
            coder_role,
            '异常会话允许重置',
            force_fresh=True,
            worker_executor=lambda r, fp, ins: ('ok', 'coder-recovered-2'),
        )
        self.assertTrue(res_failed['reply_meta'].get('session_rotated'))
        self.assertEqual(res_failed['reply_meta'].get('rotation_reason'), 'delegate_fresh')

        # Explicitly canceled worker MUST reset even without force_fresh.
        from threading import Event
        fake_run = SimpleNamespace(lock=Lock(), canceled_worker_sids={'coder-recovered-2'})
        with patch.object(team_orchestrator, '_active_run', return_value=fake_run):
            res_canceled = team_orchestrator._execute_role_attempt(
                self.board,
                self.root_sid,
                cfg,
                coder_role,
                '取消后重建',
                cancel_event=Event(),
                worker_executor=lambda r, fp, ins: ('ok', 'coder-after-cancel-3'),
            )
        self.assertTrue(res_canceled['reply_meta'].get('session_rotated'))
        self.assertEqual(res_canceled['reply_meta'].get('rotation_reason'), 'canceled_worker_reset')

    def test_p7_codex_multi_model_bucket_slots_reuse_both_official_and_aiden(self):
        cfg = self._make_tiered_team()
        base_role = self._role_by_id(cfg, '1-2')
        ops_aiden = dict(base_role, host='codex', model='aiden_gw/gpt-6.1-sol', action_mode='ops')
        code_official = dict(base_role, host='codex', model='gpt-6.2-sol', action_mode='code')
        ops_fallback = dict(base_role, host='codex', model='aiden_gw/team-gpt-6.1', action_mode='ops')

        with patch.object(team_orchestrator.app_server_bridge, '_read_aiden_gw_config', return_value='http://aiden.local'), \
             patch.object(team_orchestrator, 'schedule_archive_codex_background_thread', return_value=True) as mock_arch:
            # 1. Ops on Aiden -> binds 1-2#aiden
            r1 = team_orchestrator._execute_role_attempt(
                self.board, self.root_sid, cfg, ops_aiden, 'ops step 1',
                worker_executor=lambda r, fp, ins: ('ok', 'w-aiden-1'),
            )
            self.assertEqual(r1['worker_binding_role_id'], '1-2#aiden')
            self.assertFalse(r1['reply_meta'].get('session_rotated'))

            # 2. Code rework on Official -> binds 1-2 without evicting or retiring 1-2#aiden
            r2 = team_orchestrator._execute_role_attempt(
                self.board, self.root_sid, cfg, code_official, 'code step 1',
                worker_executor=lambda r, fp, ins: ('ok', 'w-official-1'),
            )
            self.assertEqual(r2['worker_binding_role_id'], '1-2')
            self.assertFalse(r2['reply_meta'].get('session_rotated'))
            mock_arch.assert_not_called()

            # 3. Back to Ops on Aiden -> warm hit on 1-2#aiden (w-aiden-1)
            r3 = team_orchestrator._execute_role_attempt(
                self.board, self.root_sid, cfg, ops_aiden, 'ops step 2',
                worker_executor=lambda r, fp, ins: ('ok', 'w-aiden-1'),
            )
            self.assertEqual(r3['worker_binding_role_id'], '1-2#aiden')
            self.assertEqual(r3['worker_sid'], 'w-aiden-1')
            self.assertFalse(r3['reply_meta'].get('session_rotated'))

            # 4. Back to Code on Official -> warm hit on 1-2 (w-official-1)
            r4 = team_orchestrator._execute_role_attempt(
                self.board, self.root_sid, cfg, code_official, 'code step 2',
                worker_executor=lambda r, fp, ins: ('ok', 'w-official-1'),
            )
            self.assertEqual(r4['worker_binding_role_id'], '1-2')
            self.assertEqual(r4['worker_sid'], 'w-official-1')
            self.assertFalse(r4['reply_meta'].get('session_rotated'))
            mock_arch.assert_not_called()

            # 5. Aiden fallback model within Aiden bucket -> rotates 1-2#aiden & retires w-aiden-1, keeps 1-2 intact
            r5 = team_orchestrator._execute_role_attempt(
                self.board, self.root_sid, cfg, ops_fallback, 'ops fallback',
                worker_executor=lambda r, fp, ins: ('ok', 'w-aiden-fb'),
            )
            self.assertEqual(r5['worker_binding_role_id'], '1-2#aiden')
            self.assertTrue(r5['reply_meta'].get('session_rotated'))
            self.assertEqual(r5['reply_meta'].get('rotation_reason'), 'model_provider_switch')
            mock_arch.assert_called_once_with('w-aiden-1')

        workers = teams.get_team_session(self.root_sid)['workers']
        self.assertEqual(workers['1-2']['worker_session_id'], 'w-official-1')
        self.assertEqual(workers['1-2#aiden']['worker_session_id'], 'w-aiden-fb')

    def test_worker_app_title_aligns_with_board_session_title_for_gemini_and_codex(self):
        cfg = self._make_tiered_team()
        self.board.custom_titles = {self.root_sid: '支付回调超时排查与修复'}
        role_31 = self._role_by_id(cfg, '3-1')
        role_12 = self._role_by_id(cfg, '1-2')

        # Formatting prefers custom title, appends @mention / #slot2, strips internal #aiden.
        t_coord = team_orchestrator._format_worker_app_title(
            self.board, self.root_sid, role_31, binding_role_id='3-1', sanitize_for_antigravity=True,
        )
        self.assertEqual(t_coord, '支付回调超时排查与修复 · @3-1')
        t_slot = team_orchestrator._format_worker_app_title(
            self.board, self.root_sid, role_12, binding_role_id='1-2#slot2#aiden', max_len=120,
        )
        self.assertEqual(t_slot, '支付回调超时排查与修复 · @1-2#slot2')

        # Gemini App direct launch passes aligned board title in new_conversation job.
        captured_direct = []
        fake_sidecar = SimpleNamespace(
            is_connected=lambda: False,
            register_launch_request=lambda *_a, **_kw: None,
        )
        conv_uuid = 'aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee'

        def fake_direct(job, timeout=15.0):
            captured_direct.append(dict(job))
            return {'ok': True, 'returncode': 0, 'conversation_id': conv_uuid, 'stdout': '', 'stderr': ''}

        with patch.object(team_orchestrator, 'check_native_harness_ready', return_value=(True, 'ready', {'direct': True, 'sidecar': False})), \
             patch.object(team_orchestrator, 'antigravity_sidecar', return_value=fake_sidecar), \
             patch.object(team_orchestrator, 'run_direct_agentapi_job', side_effect=fake_direct), \
             patch.object(team_orchestrator, 'schedule_hide_background_conversation', return_value=True), \
             patch.object(team_orchestrator, 'persist_observed', return_value=None):
            team_orchestrator._launch_or_resume_antigravity_worker(
                self.board, self.root_sid, role_31, str(self.repo_dir),
                '完整提示词', '执行架构梳理', [], None, harness_override='app', binding_role_id='3-1',
            )
        self.assertEqual(len(captured_direct), 1)
        self.assertEqual(captured_direct[0].get('title'), '支付回调超时排查与修复 · @3-1')

        # Codex CLI (AppServerBridge) launch passes aligned board title as thread_name.
        captured_bridge_kw = []

        class FakeBridge:
            def __init__(self, *args, **kwargs):
                captured_bridge_kw.append(dict(kwargs))
                self.task_id = '33333333-3333-4333-8333-333333333333'
                self.start_error = None
                from threading import Event
                self.thread_ready = Event()
                self.proceed = Event()

            def start(self):
                self.thread_ready.set()

        with patch.object(team_orchestrator, 'AppServerBridge', FakeBridge), \
             patch.object(team_orchestrator, 'codex_project_for', return_value=None), \
             patch.object(team_orchestrator, 'board_permissions', return_value=SimpleNamespace(ttl_for=lambda _e: 0)), \
             patch.object(team_orchestrator, 'board_approvals', return_value=None):
            self.board.update_followup = lambda *_a, **_kw: None
            team_orchestrator._launch_or_resume_codex_worker(
                self.board, self.root_sid, role_12, str(self.repo_dir),
                '完整提示词', '修复回调', [], None, harness_override='cli', binding_role_id='1-2#aiden',
            )
        self.assertEqual(len(captured_bridge_kw), 1)
        self.assertEqual(captured_bridge_kw[0].get('thread_name'), '支付回调超时排查与修复 · @1-2')

        # Codex App launch (start_named_thread) also receives aligned board title.
        captured_named = []
        with patch.object(team_orchestrator, 'codex_app_runs_unattended', return_value=True), \
             patch.object(team_orchestrator, 'check_native_harness_ready', return_value=(True, 'ready', {'app_connected': True})), \
             patch.object(team_orchestrator, 'codex_project_for', return_value='proj-1'), \
             patch.object(team_orchestrator, 'start_named_thread', side_effect=lambda params, name: (captured_named.append(name), {'id': '44444444-4444-4444-8444-444444444444'})[1]), \
             patch.object(team_orchestrator, 'AppNativeBridge', return_value=SimpleNamespace(start=lambda: None)):
            team_orchestrator._launch_or_resume_codex_worker(
                self.board, self.root_sid, role_12, str(self.repo_dir),
                '完整提示词', '桌面验证', [], None, harness_override='app', binding_role_id='1-2#slot2',
            )
        self.assertEqual(captured_named, ['支付回调超时排查与修复 · @1-2#slot2'])

        # AppServerBridge itself calls thread/name/set right after thread/start when thread_name is supplied.
        import app_server_bridge as asb
        rpc_calls = []

        class FakeProc:
            def __init__(self):
                self.stdin = SimpleNamespace(close=lambda: None)
                self.stdout = SimpleNamespace(close=lambda: None)

            def poll(self):
                return 0

            def terminate(self):
                return None

            def wait(self, timeout=None):
                return 0

        bridge = asb.AppServerBridge(
            None, '', lambda *_a, **_kw: None, self.data_dir / 'bridge.log',
            start_params={'cwd': str(self.repo_dir)}, thread_name='支付回调超时排查与修复 · @1-2',
        )
        bridge.proceed.set()

        def fake_request(method, params, timeout=15):
            rpc_calls.append((method, params))
            if method == 'thread/start':
                return {'thread': {'id': '55555555-5555-4555-8555-555555555555'}}
            return {}

        with patch.object(asb, 'resolve_codex_cli', return_value='/fake/codex'), \
             patch.object(asb.subprocess, 'Popen', return_value=FakeProc()), \
             patch.object(bridge, 'request', side_effect=fake_request), \
             patch.object(bridge, 'send', return_value=None):
            bridge.run()
        self.assertIn(
            ('thread/name/set', {'threadId': '55555555-5555-4555-8555-555555555555', 'name': '支付回调超时排查与修复 · @1-2'}),
            rpc_calls,
        )


if __name__ == '__main__':
    unittest.main()
