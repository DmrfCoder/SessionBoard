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

        # Same Ops worker after 11 minutes idle (>= 600s) with 180k tokens -> MUST rotate with ops_qa_cold_cache_rotate.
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
            worker_executor=lambda r, fp, ins: ('ok\n<tower-step-status>ok</tower-step-status>', 'ops-sid-2'),
        )
        self.assertTrue(res_ops_cold['reply_meta'].get('session_rotated'))
        self.assertEqual(res_ops_cold['reply_meta'].get('rotation_reason'), 'ops_qa_cold_cache_rotate')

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

        # Coder: cold cache (>= 600s) but SMALL context (80k, 0 compactions) -> MUST NOT rotate.
        self.board.sessions['coder-sid-1'].update(
            context_tokens=80_000,
            compaction_count=0,
            last_activity_at=now - 700,
            updated_at=now - 700,
        )
        res_coder_cold_small = team_orchestrator._execute_role_attempt(
            self.board,
            self.root_sid,
            cfg,
            coder_role,
            '小上下文冷缓存续跑',
            worker_executor=lambda r, fp, ins: ('ok\n<tower-step-status>ok</tower-step-status>', 'coder-sid-1'),
        )
        self.assertFalse(res_coder_cold_small['reply_meta'].get('session_rotated'))

        # Coder: cold cache (>= 600s) and large context (180k) -> MUST rotate with worker_cold_cache_expired.
        self.board.sessions['coder-sid-1'].update(
            context_tokens=180_000,
            compaction_count=0,
            last_activity_at=now - 700,
            updated_at=now - 700,
        )
        res_coder_cold_large = team_orchestrator._execute_role_attempt(
            self.board,
            self.root_sid,
            cfg,
            coder_role,
            '大上下文冷缓存轮转',
            worker_executor=lambda r, fp, ins: ('ok\n<tower-step-status>ok</tower-step-status>', 'coder-sid-2'),
        )
        self.assertTrue(res_coder_cold_large['reply_meta'].get('session_rotated'))
        self.assertEqual(res_coder_cold_large['reply_meta'].get('rotation_reason'), 'worker_cold_cache_expired')

        # Coder: hot cache but hitting hard window ceiling (>= 78% of 200k = 156k) -> MUST rotate.
        self.board.sessions['coder-sid-2'] = {
            'session_id': 'coder-sid-2',
            'provider': coder_role['host'],
            'context_tokens': 156_000,
            'context_window': 200_000,
            'compaction_count': 0,
            'last_activity_at': now - 10,
            'updated_at': now - 10,
        }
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

            # Rotated worker (force_fresh=True): old Codex thread MUST be archived once new worker binds.
            team_orchestrator._execute_role_attempt(
                self.board,
                self.root_sid,
                cfg,
                coder_role,
                '轮转退役归档旧线程',
                force_fresh=True,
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


if __name__ == '__main__':
    unittest.main()
