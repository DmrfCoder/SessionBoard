"""Tests for worker empty-reply error propagation and safety-policy thread rotation / host fallback."""
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT / 'scripts') not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / 'scripts'))

from tatai.core import team_orchestrator as orch


class _DummyBoard:
    def __init__(self, sessions=None, followups=None, rollout_paths=None):
        self.lock = threading.RLock()
        self.sessions = dict(sessions or {})
        self.followups = dict(followups or {})
        self.rollout_paths = dict(rollout_paths or {})
        self.seq = 0

    def bump_event_seq(self):
        self.seq += 1


class SafetyPolicyRecoveryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def test_resolve_empty_reply_error_falls_back_to_session_last_error_and_codex_rollout(self):
        sid = '01a29320-9bca-7902-9008-15ffa9dd1b58'
        rollout = self.root / f'rollout-2026-12-20T19-05-19-{sid}.jsonl'
        rollout.write_text(
            json.dumps({
                'timestamp': '2026-12-20T18:01:22.214Z',
                'type': 'event_msg',
                'payload': {
                    'type': 'task_complete',
                    'turn_id': 't4',
                    'last_agent_message': None,
                    'error': {
                        'message': 'This request was blocked by our safety systems. Reason: Potentially unintended activity.',
                        'codex_error_info': 'misalignment_policy_violation',
                    },
                },
            }) + '\n',
            encoding='utf-8',
        )

        # 1. Prefers followup error when present
        board1 = _DummyBoard(
            sessions={sid: {'last_error': 'session error'}},
            followups={sid: {'error': 'followup error'}},
        )
        self.assertEqual(orch._resolve_worker_empty_reply_error(board1, sid, 'codex'), 'followup error')

        # 2. Falls back to session last_error when followup error is empty
        board2 = _DummyBoard(
            sessions={sid: {'last_error': 'session last error'}},
            followups={sid: {'status': 'completed'}},
        )
        self.assertEqual(orch._resolve_worker_empty_reply_error(board2, sid, 'codex'), 'session last error')

        # 3. Falls back to Codex rollout task_complete.error and caches it on board.sessions[sid]
        board3 = _DummyBoard(
            sessions={sid: {'status': 'completed'}},
            followups={sid: {'status': 'completed'}},
        )
        with patch('tatai.hosts.codex.transcript._find_codex_rollout', return_value=str(rollout)):
            err = orch._resolve_worker_empty_reply_error(board3, sid, 'codex')
        self.assertIn('This request was blocked by our safety systems', err)
        self.assertIn('misalignment_policy_violation', err)
        self.assertEqual(board3.sessions[sid].get('last_error'), err)

    def test_safety_policy_violation_rotates_to_fresh_thread_and_succeeds(self):
        board = _DummyBoard()
        role = {'id': 'operator', 'name': '电脑操作员', 'mention': 'operator', 'host': 'codex', 'model': 'gpt-6.1-terra', 'effort': 'medium'}
        team_cfg = {'mode': 'dynamic', 'roles': [role]}
        calls = []
        ledger = []

        def fake_once(_board, _root, _cfg, cur_role, _inst, **kw):
            calls.append((cur_role['host'], kw.get('force_rotate_reason')))
            if len(calls) == 1:
                raise RuntimeError(
                    '角色「电脑操作员」（@operator）执行结束但未返回任何有效内容'
                    '（底层错误：This request was blocked by our safety systems. Reason: Potentially unintended activity. (misalignment_policy_violation)），'
                    '协同流程已终止，请重试或检查该宿主日志。'
                )
            return {'reply': 'ok on fresh thread'}

        with (
            patch.object(orch, '_execute_role_step_once', side_effect=fake_once),
            patch.object(orch, '_apply_aiden_gemini_override', side_effect=lambda r, **_kw: r),
            patch.object(orch, 'host_quota_exhausted', return_value=False),
            patch.object(orch, '_get_session_aiden_degradation', return_value=(set(), set())),
            patch.object(orch.teams, 'append_ledger_entry', side_effect=lambda *a, **kw: ledger.append((a, kw))),
        ):
            res = orch._execute_role_step(board, 'root-1', team_cfg, role, '验收页面')

        self.assertEqual(res['reply'], 'ok on fresh thread')
        self.assertEqual(calls, [('codex', None), ('codex', 'safety_policy_reset')])
        self.assertEqual(len(ledger), 1)
        self.assertEqual(ledger[0][1]['meta']['kind'], 'safety_policy_fresh_retry')

    def test_safety_policy_persisting_after_fresh_thread_falls_back_to_other_host_without_marking_quota(self):
        board = _DummyBoard()
        role = {'id': 'operator', 'name': '电脑操作员', 'mention': 'operator', 'host': 'codex', 'model': 'gpt-6.1-terra', 'effort': 'medium'}
        team_cfg = {'mode': 'dynamic', 'roles': [role]}
        calls = []
        ledger = []

        def fake_once(_board, _root, _cfg, cur_role, _inst, **kw):
            calls.append((cur_role['host'], kw.get('force_rotate_reason')))
            if cur_role['host'] == 'codex':
                raise RuntimeError(
                    'Codex 执行失败：This request was blocked by our safety systems. Reason: Potentially unintended activity.'
                )
            return {'reply': f"ok on {cur_role['host']}"}

        with (
            patch.object(orch, '_execute_role_step_once', side_effect=fake_once),
            patch.object(orch, '_apply_aiden_gemini_override', side_effect=lambda r, **_kw: r),
            patch.object(orch, 'host_quota_exhausted', return_value=False),
            patch.object(orch, 'mark_host_quota_exhausted') as mark_quota,
            patch.object(orch, '_get_session_aiden_degradation', return_value=(set(), set())),
            patch.object(orch.teams, 'append_ledger_entry', side_effect=lambda *a, **kw: ledger.append((a, kw))),
        ):
            res = orch._execute_role_step(board, 'root-1', team_cfg, role, '验收页面')

        self.assertEqual(res['reply'], 'ok on antigravity')
        self.assertEqual(calls, [
            ('codex', None),
            ('codex', 'safety_policy_reset'),
            ('antigravity', 'safety_policy_fallback'),
        ])
        mark_quota.assert_not_called()
        kinds = [kw['meta']['kind'] for _, kw in ledger]
        self.assertEqual(kinds, ['safety_policy_fresh_retry', 'safety_policy_host_fallback'])

    def test_antigravity_undelivered_stub_brain_dir_triggers_rotation(self):
        native_id = '15818c2e-a6f5-481d-acf5-a41862600d52'
        worker_sid = 'aecb7d84-84ce-5341-88d1-c66631043c1c'
        undelivered = self.root / '.gemini' / 'antigravity' / 'brain' / native_id / '.system_generated' / 'messages' / 'undelivered'
        undelivered.mkdir(parents=True, exist_ok=True)
        (undelivered / 'msg-1').write_text('', encoding='utf-8')

        board = _DummyBoard(
            sessions={
                worker_sid: {
                    'session_id': worker_sid,
                    'provider': 'antigravity',
                    'native_session_id': native_id,
                    'status': 'completed',
                    'last_event': 'host_idle_verified',
                    'observed_by_board': True,
                },
            },
        )
        role = {'id': '2-2', 'name': '方向技术骨干', 'mention': '2-2', 'host': 'antigravity'}
        existing = {
            'worker_session_id': worker_sid,
            'provider': 'antigravity',
            'native_session_id': native_id,
            'cursor_seq': 12,
        }

        with patch.object(orch.Path, 'home', return_value=self.root):
            exists, tpath = orch._find_native_worker_artifact('antigravity', native_id)
            self.assertFalse(exists)
            self.assertIsNone(tpath)

            # Even though worker_sid is still in board.sessions, missing native transcript forces rotation.
            rehydrated = orch._ensure_existing_worker_registered(board, 'root-1', role, '/tmp/work', existing)
            self.assertIsNone(rehydrated)

            # Reactive empty-reply diagnostic surfaces clear error when host_idle_verified + missing transcript.
            err = orch._resolve_worker_empty_reply_error(board, worker_sid, 'antigravity')
            self.assertIn(orch._STALE_ANTIGRAVITY_UNDELIVERED_MARKER, err)
            self.assertEqual(board.sessions[worker_sid].get('last_error'), err)

            # Once a real transcript exists, _find_native_worker_artifact and _ensure_existing_worker_registered accept it.
            logs_dir = self.root / '.gemini' / 'antigravity' / 'brain' / native_id / '.system_generated' / 'logs'
            logs_dir.mkdir(parents=True, exist_ok=True)
            real_transcript = logs_dir / 'transcript.jsonl'
            real_transcript.write_text('{}\n', encoding='utf-8')
            exists2, tpath2 = orch._find_native_worker_artifact('antigravity', native_id)
            self.assertTrue(exists2)
            self.assertEqual(tpath2, str(real_transcript))
            self.assertIs(orch._ensure_existing_worker_registered(board, 'root-1', role, '/tmp/work', existing), existing)

    def test_stale_antigravity_worker_auto_rotates_and_retries_once(self):
        board = _DummyBoard()
        role = {'id': '2-2', 'name': '方向技术骨干', 'mention': '2-2', 'host': 'antigravity', 'model': 'gemini-4-neon-high', 'effort': 'high'}
        team_cfg = {'mode': 'dynamic', 'roles': [role]}
        calls = []
        ledger = []

        def fake_once(_board, _root, _cfg, cur_role, _inst, **kw):
            calls.append((cur_role['host'], kw.get('force_rotate_reason')))
            if len(calls) == 1:
                raise RuntimeError(
                    f'角色「方向技术骨干」（@2-2）执行结束但未返回任何有效内容'
                    f'（底层错误：{orch._STALE_ANTIGRAVITY_UNDELIVERED_MARKER}（host_idle_verified）），'
                    '协同流程已终止，请重试或检查该宿主日志。'
                )
            return {'reply': 'ok on fresh antigravity thread'}

        with (
            patch.object(orch, '_execute_role_step_once', side_effect=fake_once),
            patch.object(orch, '_apply_aiden_gemini_override', side_effect=lambda r, **_kw: r),
            patch.object(orch, 'host_quota_exhausted', return_value=False),
            patch.object(orch, '_get_session_aiden_degradation', return_value=(set(), set())),
            patch.object(orch.teams, 'append_ledger_entry', side_effect=lambda *a, **kw: ledger.append((a, kw))),
        ):
            res = orch._execute_role_step(board, 'root-1', team_cfg, role, '升级 PushSDK')

        self.assertEqual(res['reply'], 'ok on fresh antigravity thread')
        self.assertEqual(calls, [('antigravity', None), ('antigravity', 'stale_worker_reset')])
        self.assertEqual(len(ledger), 1)
        self.assertEqual(ledger[0][1]['meta']['kind'], 'stale_worker_fresh_retry')


if __name__ == '__main__':
    unittest.main()
