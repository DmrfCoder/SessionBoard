"""Unit tests for Slice 1: gate tiering, acceptance snapshot continuity, and monotone re-review contract."""
from contextlib import ExitStack
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

from tatai import paths
from tatai.core import final_gate, team_orchestrator, teams
from tatai.web.handlers.teams import TeamHandlers


SID = '01b24434-2f29-7ec2-af68-1fe2ce0cd6bf'


class _LockProbe:
    """Thread lock wrapper that tracks whether the lock is currently held."""

    def __init__(self):
        self._lock = threading.RLock()
        self.held = False

    def __enter__(self):
        self._lock.acquire()
        self.held = True
        return self

    def __exit__(self, exc_type, exc, tb):
        self.held = False
        self._lock.release()


class GateTieringAndAcceptanceContinuityTests(unittest.TestCase):
    def test_deploy_continue_authorization_requires_valid_handoff_and_current_intent(self):
        from tatai.web.handlers import worktree as handler

        draft = '<tower-deploy-after-merge continue="true">部署并续跑验收</tower-deploy-after-merge>'
        checkout = {
            'managed_by_tower': True, 'host': 'codex', 'session_id': 'sid',
            'worktree_path': '/isolated/topic', 'repo_root': '/project',
            'base_ref': 'main', 'meta': {'auto_merge_armed': True, 'auto_merge_armed_at': 123},
        }
        store = Mock()
        store.get_integration_job_by_turn.return_value = None
        store.get_repo_integrator.return_value = {'last_deployed_commit': 'deployed-commit'}
        with (
            patch.object(handler, 'worktree_store', return_value=store),
            patch.object(handler, '_auto_merge_enabled', return_value=True) as auto_merge,
            patch.object(handler, '_auto_deploy_enabled', return_value=True) as auto_deploy,
            patch.object(handler.worktree, 'inspect_no_changes', return_value={'no_changes': False}) as inspect,
        ):
            def authorized(text=draft, cwd='/isolated/topic/sub'):
                return handler.is_authorized_deploy_continue_handoff(
                    None, 'sid', text, checkout=checkout, cwd=cwd,
                )

            self.assertTrue(authorized())
            inspect.assert_called_once_with(checkout, target_branch='main', store=store)
            self.assertFalse(authorized(text=draft.replace('true', 'invalid')))
            self.assertFalse(authorized(cwd='/project'))
            auto_merge.return_value = False
            self.assertFalse(authorized())
            auto_merge.return_value = True
            checkout['meta']['deploy_declined'] = True
            self.assertFalse(authorized())
            del checkout['meta']['deploy_declined']
            inspect.return_value = {'no_changes': True, 'merged_commit': 'new-main-commit'}
            self.assertTrue(authorized())
            inspect.return_value = {'no_changes': True, 'merged_commit': 'deployed-commit'}
            self.assertFalse(authorized())
            auto_deploy.return_value = False
            checkout['meta']['deferred_deploy'] = {'requested': True, 'turn_at': 122, 'source': 'user_prompt'}
            self.assertFalse(authorized())
            checkout['meta']['deferred_deploy']['turn_at'] = 123
            self.assertTrue(authorized())

    def setUp(self):
        self.cfg = teams.daily_dev_preset()

    def test_pure_query_read_only_investigation_skips_even_with_heavy_words_and_role(self):
        heavy_flag = final_gate.has_heavy_delivery_signal(
            turn_user_prompt='请排查并解决这个问题原因',
            pure_query=True,
        )
        self.assertFalse(heavy_flag)
        mode = final_gate.classify_gate_mode(self.cfg, {
            'pure_query': True,
            'read_only_investigation_only': True,
            'executed_roles': ['1-2'],
            'changed_files': [],
            'workspace_changed': False,
            'turn_committed': False,
            'previous_rejection': False,
            'heavy_delivery': True,
            'acceptance_items': [{'item_key': 'prev', 'required': True, 'status': 'passed'}],
        })
        self.assertEqual(mode, 'skip')

        # Without read_only_investigation_only and pure_query=False, executed_roles + heavy_delivery triggers light gate.
        self.assertEqual(final_gate.classify_gate_mode(self.cfg, {
            'pure_query': False,
            'read_only_investigation_only': False,
            'executed_roles': ['1-2'],
            'changed_files': [],
            'heavy_delivery': True,
            'acceptance_items': [],
        }), 'light')

    def test_heavy_delivery_triggers_light_input_output_gate(self):
        base = {
            'executed_roles': ['2-1', '2-2', '1-2'],
            'changed_files': [f'tatai/core/mod_{i}.py' for i in range(6)],
            'changed_file_count': 6,
            'changed_lines': 240,
            'heavy_delivery': True,
            'has_independent_review': True,
            'has_passing_verification': True,
            'has_failure_signal': False,
            'previous_rejection': False,
            'explicit_full_verification': False,
            'acceptance_items': [],
        }
        self.assertEqual(final_gate.classify_gate_mode(self.cfg, base), 'light')

        for blocker in (
            {'has_independent_review': False},
            {'previous_rejection': True},
            {'has_failure_signal': True},
            {'explicit_full_verification': True},
        ):
            with self.subTest(blocker=blocker):
                self.assertEqual(final_gate.classify_gate_mode(self.cfg, dict(base, **blocker)), 'light')

    def test_prior_tree_verified_continuity_tiering(self):
        base = {
            'prior_tree_verified': True,
            'executed_roles': ['1-2'],
            'changed_files': [],
            'workspace_changed': False,
            'has_failure_signal': False,
            'previous_rejection': False,
            'explicit_full_verification': False,
            'acceptance_items': [],
        }
        self.assertEqual(final_gate.classify_gate_mode(self.cfg, base), 'light')
        self.assertEqual(
            final_gate.classify_gate_mode(self.cfg, dict(base, turn_committed=True, heavy_delivery=True)),
            'light',
        )
        self.assertEqual(
            final_gate.classify_gate_mode(self.cfg, dict(base, heavy_delivery=True)),
            'light',
        )
        for fallback_trigger in (
            {'has_failure_signal': True},
            {'previous_rejection': True},
            {'heavy_delivery': True, 'changed_files': ['a.py'], 'changed_file_count': 1, 'changed_lines': 80},
        ):
            with self.subTest(fallback_trigger=fallback_trigger):
                self.assertEqual(
                    final_gate.classify_gate_mode(self.cfg, dict(base, **fallback_trigger)),
                    'light',
                )

    def test_build_prompt_keeps_simplified_input_vs_output_payload(self):
        snapshot = {
            'head_sha': '1' * 40,
            'tree_sha': '2' * 40,
            'passed_gate_seq': 22,
            'passed_summary': '先前版本已由人工确认采纳',
            'passed_receipts': ['2-1 定向单测通过'],
            'commit_only_closeout': True,
            'accepted_by_user': True,
            'accept_note': '手工核对无误，继续合并收口 ' + ('X' * 400),
        }
        prompt = final_gate._build_prompt(
            '合并到主分支并提交收口',
            [{'item_key': 'merge', 'required': True, 'status': 'pending', 'text': '合回主分支'}],
            [{'role': 'ops', 'seq': 23, 'changed_files': [], 'reply': 'git merge 完成'}],
            [],
            '已在相同代码快照上完成合并与收口。',
            turn_user_prompt='把刚采纳的结果合回主分支',
            prior_verified_tree_snapshot=snapshot,
        )
        evidence = json.loads(prompt.split('\n\n')[-1])
        self.assertEqual(set(evidence), {'user_request', 'final_reply', 'objective_facts'})
        self.assertEqual(evidence['user_request']['turn_message'], '把刚采纳的结果合回主分支')
        self.assertEqual(evidence['user_request']['original_goal'], '合并到主分支并提交收口')
        self.assertEqual(evidence['final_reply'], '已在相同代码快照上完成合并与收口。')
        self.assertTrue(evidence['objective_facts']['prior_verified_tree_snapshot']['accepted_by_user'])

    def test_accept_final_gate_fuse_persists_snapshot_and_clears_review_history(self):
        with TemporaryDirectory() as tmp, patch.object(paths, 'DATA_DIR', Path(tmp)):
            cfg = teams.tiered_dev_preset()
            teams.enable_team_session(SID, cfg)
            fused_gate = {
                'status': 'fuse_warning',
                'gate_verdict': 'FUSE_WARNING',
                'round': 2,
                'max_rejections': 2,
                'summary': '缺少次要说明',
                'hard_issues': [],
            }
            teams.update_team_state(
                SID,
                status='idle',
                final_gate_state=fused_gate,
                recent_review_history=[{'round': 1, 'verdict': 'REVISE'}],
            )
            snapshot = {
                'head_sha': 'a' * 40,
                'tree_sha': 'b' * 40,
                'accepted_by_user': True,
                'accept_note': '可以收口',
            }
            info, changed = teams.accept_final_gate_fuse(
                SID,
                note='可以收口',
                expected_round=2,
                verified_snapshot=snapshot,
            )
            self.assertTrue(changed)
            self.assertEqual(info['final_gate_state']['status'], 'accepted')
            saved_state = teams.get_team_session(SID)['state']
            self.assertEqual(saved_state['last_verified_snapshot'], snapshot)
            self.assertNotIn('recent_review_history', saved_state)

    def test_handler_gate_accept_captures_snapshot_outside_server_lock_and_survives_errors(self):
        with ExitStack() as stack:
            tmp = stack.enter_context(TemporaryDirectory())
            stack.enter_context(patch.object(paths, 'DATA_DIR', Path(tmp)))
            stack.enter_context(patch.object(team_orchestrator, '_active_stop_events', {}))
            cfg = teams.tiered_dev_preset()
            teams.enable_team_session(SID, cfg)
            fused = {'status': 'fuse_warning', 'gate_verdict': 'FUSE_WARNING', 'round': 1, 'max_rejections': 1, 'hard_issues': []}
            teams.update_team_state(SID, status='idle', final_gate_state=fused)

            lock_probe = _LockProbe()
            handler = TeamHandlers()
            handler.server = SimpleNamespace(
                lock=lock_probe,
                sessions={SID: {'status': 'completed', 'updated_at': 1, 'cwd': tmp}},
                followups={},
                bump_event_seq=Mock(),
                record_followup_request=Mock(),
            )
            handler.send_json = Mock()

            seen_calls = []

            def fake_capture(board, root_sid, cwd, *, note=''):
                seen_calls.append((board is handler.server, root_sid, cwd, note, lock_probe.held))
                return {'head_sha': 'c' * 40, 'tree_sha': 'd' * 40, 'accepted_by_user': True, 'accept_note': note}

            with patch('tatai.web.handlers.worktree.bound_worktree', return_value={
                'managed_by_tower': True, 'worktree_path': '/tmp/wt-branch',
            }), patch.object(team_orchestrator, 'capture_accepted_tree_snapshot', side_effect=fake_capture, create=True):
                handler.handle_team_gate_ruling(SID, 'gate_accept', {'note': '允许采纳', 'gate_round': 1})

            self.assertEqual(seen_calls, [(True, SID, '/tmp/wt-branch', '允许采纳', False)])
            handler.send_json.assert_called_once()
            status, payload = handler.send_json.call_args.args
            self.assertEqual(status, 200)
            self.assertTrue(payload['accepted'])
            saved = teams.get_team_session(SID)['state']['last_verified_snapshot']
            self.assertEqual(saved['tree_sha'], 'd' * 40)

            # Real integration check: exercise the actual team_orchestrator.capture_accepted_tree_snapshot signature.
            sid_real = '01b24434-2f29-7ec2-af68-1fe2ce0cd6c1'
            teams.enable_team_session(sid_real, cfg)
            teams.update_team_state(sid_real, status='idle', final_gate_state=fused)
            teams.append_ledger_entry(sid_real, 'role_reply', '全部测试通过', role_id='1-2', meta={'action_mode': 'ops'})
            handler.server.sessions[sid_real] = {'status': 'completed', 'updated_at': 1, 'cwd': tmp}
            handler.send_json.reset_mock()
            with patch('tatai.web.handlers.worktree.bound_worktree', return_value=None), \
                 patch.object(team_orchestrator, '_capture_verified_repo_snapshot', return_value={
                     'head_sha': 'e' * 40, 'tree_sha': 'f' * 40, 'dirty_files': {},
                 }):
                handler.handle_team_gate_ruling(sid_real, 'gate_accept', {'note': '真实签名联调', 'gate_round': 1})
            status_r, payload_r = handler.send_json.call_args.args
            self.assertEqual(status_r, 200)
            self.assertTrue(payload_r['accepted'])
            saved_real = teams.get_team_session(sid_real)['state']['last_verified_snapshot']
            self.assertTrue(saved_real['accepted_by_user'])
            self.assertEqual(saved_real['accept_note'], '真实签名联调')
            self.assertEqual(saved_real['tree_sha'], 'f' * 40)
            self.assertEqual(len(saved_real['passed_receipts']), 1)

            # Second session: exception in capture_accepted_tree_snapshot must not break gate_accept.
            sid2 = '01b24434-2f29-7ec2-af68-1fe2ce0cd6c0'
            teams.enable_team_session(sid2, cfg)
            teams.update_team_state(sid2, status='idle', final_gate_state=fused)
            handler.server.sessions[sid2] = {'status': 'completed', 'updated_at': 1, 'cwd': tmp}
            handler.send_json.reset_mock()
            with patch('tatai.web.handlers.worktree.bound_worktree', return_value=None), \
                 patch.object(team_orchestrator, 'capture_accepted_tree_snapshot', side_effect=RuntimeError('git boom'), create=True):
                handler.handle_team_gate_ruling(sid2, 'gate_accept', {'note': '兜底放行', 'gate_round': 1})
            status2, payload2 = handler.send_json.call_args.args
            self.assertEqual(status2, 200)
            self.assertTrue(payload2['accepted'])
            self.assertNotIn('last_verified_snapshot', teams.get_team_session(sid2)['state'])

    def test_monotone_re_review_prompt_contract_and_delegation_discipline(self):
        with TemporaryDirectory() as tmp, patch.object(paths, 'DATA_DIR', Path(tmp)):
            cfg = teams.tiered_dev_preset()
            teams.enable_team_session(SID, cfg)
            reviewer = next(r for r in cfg['roles'] if r['id'] == '2-2')
            coord = next(r for r in cfg['roles'] if r['id'] == '3-1')

            prompt_r2, _ = teams.build_worker_prompt_with_delta(
                SID, cfg, reviewer, '请复审本次返修 diff',
                action_mode='review',
                review_round=2,
                prior_review_findings='P1: handlers/teams.py 未释放锁即调用 git',
            )
            self.assertIn('当前为第 2 轮复审，严格遵循单调收敛原则', prompt_r2)
            self.assertIn('若上一轮阻塞缺陷均已闭合且增量无新回归，必须直接给出 PASS 放行', prompt_r2)
            self.assertIn('上一轮待闭合阻塞缺陷摘要：', prompt_r2)
            self.assertIn('P1: handlers/teams.py 未释放锁即调用 git', prompt_r2)

            prompt_r1, _ = teams.build_worker_prompt_with_delta(
                SID, cfg, reviewer, '请首轮审查 diff',
                action_mode='review',
                review_round=1,
                prior_review_findings='P1: should not appear on round 1',
            )
            self.assertNotIn('严格遵循单调收敛原则', prompt_r1)
            self.assertNotIn('上一轮待闭合阻塞缺陷摘要', prompt_r1)

            prompt_code_r2, _ = teams.build_worker_prompt_with_delta(
                SID, cfg, reviewer, '仅规划方案',
                action_mode='plan',
                review_round=2,
                prior_review_findings='P1: ignored',
            )
            self.assertNotIn('严格遵循单调收敛原则', prompt_code_r2)

            coord_prompt, _ = teams.build_worker_prompt_with_delta(
                SID, cfg, coord, '修复并审查该模块',
                is_coordinator=True,
                allow_delegation=True,
            )
            self.assertIn('@1-2（mode="code"）', coord_prompt)
            self.assertIn('显式审查派 @2-2 mode="review"', coord_prompt)


if __name__ == '__main__':
    unittest.main()
