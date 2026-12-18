"""Exercise human rulings through the existing team endpoint and relay policy."""
from contextlib import ExitStack
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import RLock
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

from tatai import paths
from tatai.core import team_orchestrator, teams
from tatai.remote import routes
from tatai.web.handlers.teams import TeamHandlers


SID = '01a13323-1f19-7ec2-af68-1fe2ce0cd6ae'
FUSED_GATE = {
    'status': 'fuse_warning', 'gate_verdict': 'FUSE_WARNING', 'round': 3, 'max_rejections': 2,
    'model': 'gpt-6.2-sol', 'effort': 'medium', 'host': 'codex', 'gate_tier': 'full',
    'target_goal_snippet': '核对移动端', 'summary': '仍缺少移动端验证。',
    'hard_issues': [{'item_text': '移动端实测', 'reason': '原始回执共 2 条，省略 1 条。仍为 failed，缺少截图。',
                     'category': 'unmet_criterion', 'action_required': 'needs_execution'}],
}


class TeamGateRulingTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        tmp = stack.enter_context(TemporaryDirectory())
        stack.enter_context(patch.object(paths, 'DATA_DIR', Path(tmp)))
        stack.enter_context(patch.object(team_orchestrator, '_active_stop_events', {}))
        cfg = teams.daily_dev_preset()
        teams.enable_team_session(SID, cfg)
        teams.update_team_state(SID, status='idle', final_gate_state=FUSED_GATE)
        self.task = {'status': 'completed', 'updated_at': 1, 'cwd': tmp,
                     'last_error': '终验门禁熔断，待人工裁决。仍缺少移动端验证。'}
        self.handler = TeamHandlers()
        self.handler.server = SimpleNamespace(
            lock=RLock(), sessions={SID: self.task}, followups={},
            bump_event_seq=Mock(), record_followup_request=Mock(),
        )
        self.handler.send_json = Mock()

    def post(self, action, **fields):
        self.handler.send_json.reset_mock()
        self.handler.read_browser_json = Mock(return_value={'action': action, **fields})
        self.handler.handle_session_team_action(SID)
        self.handler.send_json.assert_called_once()
        return self.handler.send_json.call_args.args

    def test_accept_persists_state_and_idempotent_ledger(self):
        status, result = self.post('gate_accept', gate_round=3, note='  当前证据可以采纳  ')
        self.assertEqual(status, 200)
        self.assertTrue(result['accepted'])
        accepted = teams.get_team_session(SID)['state']['final_gate_state']
        self.assertEqual(result['team']['final_gate_state'], accepted)
        self.assertEqual(accepted['status'], 'accepted')
        self.assertEqual(accepted['gate_verdict'], 'ACCEPTED')
        self.assertEqual(accepted['accepted_by'], 'user')
        self.assertEqual(accepted['accept_note'], '当前证据可以采纳')
        for key in FUSED_GATE.keys() - {'status', 'gate_verdict'}:
            self.assertEqual(accepted[key], FUSED_GATE[key])
        self.assertGreater(self.task['updated_at'], 1)
        self.assertNotIn('last_error', self.task)
        self.handler.server.bump_event_seq.assert_called_once()
        status, replay = self.post('gate_accept', gate_round=3, note='重试不覆盖原备注')
        self.assertEqual(status, 200)
        self.assertFalse(replay['accepted'])
        self.assertEqual(replay['team']['final_gate_state'], accepted)
        entry, = teams.list_ledger_entries(SID)
        self.assertEqual((entry['entry_kind'], entry['text']), ('gate', '人工已采纳当前结果'))
        self.assertEqual(entry['meta'], {
            'gate_verdict': 'ACCEPTED', 'round': 3, 'max_rejections': 2, 'summary': '当前证据可以采纳',
            'accepted_at': accepted['accepted_at'], 'previous_verdict': 'FUSE_WARNING',
            'previous_summary': FUSED_GATE['summary'], 'previous_hard_issues': FUSED_GATE['hard_issues'],
        })

    def test_accept_rolls_back_if_ledger_write_fails(self):
        with patch.object(teams, '_insert_ledger_entry', side_effect=OSError('磁盘写入失败')):
            status, _ = self.post('gate_accept')
        self.assertEqual(status, 503)
        self.assertEqual(teams.public_session_info(SID)['final_gate_state'], FUSED_GATE)
        self.assertEqual(teams.list_ledger_entries(SID), [])
        self.assertEqual(self.task['updated_at'], 1)

    def test_both_actions_reject_stale_round_running_and_non_fused_states(self):
        for action in ('gate_accept', 'gate_rework'):
            with self.subTest(action=action):
                self.assertEqual(self.post(action, gate_round=2), (409, {'error': '终验状态已变化，请刷新后重试'}))
                with patch.object(team_orchestrator, 'is_team_run_active', return_value=True):
                    self.assertEqual(self.post(action)[0], 409)
                teams.update_team_state(SID, status='running')
                self.assertEqual(self.post(action), (409, {'error': '当前协同任务正在运行，请等待结束后再裁决'}))
                teams.update_team_state(SID, status='idle', final_gate_state={'status': 'pass'})
                self.assertEqual(self.post(action), (409, {'error': '当前会话不处于终验门禁待裁决状态'}))
                teams.update_team_state(SID, final_gate_state=FUSED_GATE)
        self.assertEqual(teams.list_ledger_entries(SID), [])

    def test_ruling_payload_validation_and_missing_team(self):
        for action, limit in (('gate_accept', 500), ('gate_rework', 2000)):
            for fields in ({'gate_round': True}, {'gate_round': 0}, {'gate_round': '3'},
                           {'note': None}, {'note': '字' * (limit + 1)}):
                with self.subTest(action=action, fields=list(fields)):
                    self.assertEqual(self.post(action, **fields)[0], 400)
        teams.disable_team_session(SID)
        for action in ('gate_accept', 'gate_rework'):
            self.assertEqual(self.post(action)[0], 404)
        with self.assertRaises(ValueError):
            teams.accept_final_gate_fuse(SID)
        with self.assertRaises(KeyError):
            teams.accept_final_gate_fuse('missing')

    def test_rework_starts_real_turn_and_records_prompt(self):
        # Only the async worker launch is stubbed. Startup and ledger writes are real.
        with (
            patch.object(team_orchestrator.threading, 'Thread') as thread,
            patch.object(team_orchestrator.followup_outbox, 'upsert') as outbox,
        ):
            status, result = self.post('gate_rework', gate_round=3, note='请覆盖窄屏。')
        self.assertEqual(status, 202)
        self.assertTrue(result['ok'])
        self.assertEqual(result['team']['status'], 'running')
        self.assertIsNone(result['team']['final_gate_state'])
        self.assertEqual(teams.public_session_info(SID), result['team'])
        self.assertEqual(self.task['status'], 'running')
        thread.return_value.start.assert_called_once()
        outbox.assert_not_called()
        entry, = teams.list_ledger_entries(SID)
        self.assertEqual(entry['entry_kind'], 'system_trigger')
        self.assertIs(entry['meta']['gate_rework'], True)
        self.assertEqual(entry['meta']['from_gate_round'], 3)
        self.assertEqual(entry['meta']['request_id'], result['client_request_id'])
        trigger = entry['meta']['trigger']
        self.assertEqual(trigger['kind'], 'gate_rework')
        self.assertEqual(trigger['user_note'], '请覆盖窄屏。')
        self.assertIn('移动端实测：仍未通过，缺少截图', trigger['prompt'])
        self.assertNotIn('原始回执共', trigger['prompt'])
        self.assertNotIn('failed', trigger['prompt'])
        self.assertTrue(trigger['prompt'].endswith('我的补充要求：请覆盖窄屏。'))
        self.assertEqual(self.handler.server.followups[SID]['client_request_id'], result['client_request_id'])
        self.assertEqual(self.post('gate_accept', gate_round=3)[0], 409)

    def test_rework_falls_back_to_summary_and_rejects_accepted_gate(self):
        prompt = teams.build_gate_rework_prompt({'summary': '需核对实际产物。', 'hard_issues': [{}]})
        self.assertIn('需核对实际产物', prompt)
        self.assertEqual(self.post('gate_accept')[0], 200)
        self.assertEqual(self.post('gate_rework', gate_round=3)[0], 409)


class RemoteGateRulingPolicyTests(unittest.TestCase):
    def test_paired_devices_allowed_and_both_share_modes_denied(self):
        target = f'/api/sessions/{SID}/team'
        headers = [('content-type', 'application/json')]
        for action in ('gate_accept', 'gate_rework'):
            length = len(json.dumps({'action': action, 'gate_round': 3}).encode())
            self.assertTrue(routes.check_request('POST', target, headers, length, {}).allowed)
            for mode in ('view', 'chat'):
                with self.subTest(action=action, mode=mode):
                    decision = routes.check_share_request('POST', target, headers, length,
                                                          SimpleNamespace(session_id=SID, mode=mode))
                    self.assertFalse(decision.allowed)
                    self.assertEqual(decision.status, 403)


if __name__ == '__main__':
    unittest.main()
