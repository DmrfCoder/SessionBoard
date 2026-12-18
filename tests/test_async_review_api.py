"""Unit tests for final-gate defaults, hold-off prompt detection, and async review alert APIs."""
from contextlib import ExitStack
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
from tatai.web.handlers.teams import TeamHandlers


SID = '01a13323-1f19-7ec2-af68-1fe2ce0cd700'
ALERT_ID = 'ar-20261210-001'


class FinalGateDefaultsAndPromptDetectionTests(unittest.TestCase):
    def test_default_final_gate_and_normalize_low_effort(self):
        self.assertEqual(teams.DEFAULT_FINAL_GATE['effort'], 'low')
        self.assertEqual(teams.DEFAULT_FINAL_GATE['max_rejections'], 1)
        self.assertEqual(teams.normalize_final_gate(None), teams.DEFAULT_FINAL_GATE)
        for effort in ('low', 'medium', 'high', 'xhigh'):
            with self.subTest(effort=effort):
                self.assertEqual(teams.normalize_final_gate({'effort': effort})['effort'], effort)
        self.assertEqual(teams.normalize_final_gate({'effort': 'invalid'})['effort'], 'low')

        shipped = teams.load_default_team_catalog()
        self.assertEqual(shipped['presets'][0]['final_gate'], teams.DEFAULT_FINAL_GATE)

    def test_planning_or_discussion_recognizes_hold_off_and_review_before_doing(self):
        hold_off_prompts = (
            '你先别着急做',
            '你先给我讲一下你的预期方案给我review',
            '先别做，后面再把接口改掉并部署',
            '先不急着做，先把整体方案对齐清楚',
            '先别改，之后需要修复登录超时并补测',
            '先不要做，先把方案写出来给我 review',
            '先不改，等确认了再实施',
            '我想在保存后加个提醒并部署，你先给我讲一下改造方案',
            '方案发出来给我 review，确认完再把代码改好',
        )
        for prompt in hold_off_prompts:
            with self.subTest(prompt=prompt):
                self.assertTrue(teams.is_planning_or_discussion_prompt(prompt), prompt)
                self.assertTrue(teams.is_acceptance_query(prompt), prompt)
                self.assertEqual(teams.extract_user_acceptance_items(prompt), [], prompt)

        imperative_prompts = (
            '请修复并部署',
            '把1到4大都落地并部署',
            '不用给我讲方案，直接修改并运行测试',
        )
        for prompt in imperative_prompts:
            with self.subTest(prompt=prompt):
                self.assertFalse(teams.is_planning_or_discussion_prompt(prompt), prompt)

    def test_coordinator_prompt_uses_option_b_and_async_review_guidance(self):
        with TemporaryDirectory() as tmp:
            cfg = teams.tiered_dev_preset()
            teams.enable_team_session(SID, cfg, data_dir=tmp)
            role = next(r for r in cfg['roles'] if r['id'] == '3-1')
            full_prompt, _ = teams.build_worker_prompt_with_delta(
                SID, cfg, role, '修复保存逻辑',
                allow_delegation=True, is_coordinator=True, data_dir=tmp,
            )
        self.assertNotIn('结单前必须显式派出独立只读审查', full_prompt)
        self.assertNotIn('非纯低风险改动结单前须派合并 1 张独立只读审查', teams._FIRST_LINE_LIVE_SMALL_TASK_SCOPE)
        self.assertIn('除非用户明确要求代码审查，否则结单前无需派发同步审查', full_prompt)
        self.assertIn('非阻塞后台异构 diff 审查', full_prompt)


class AsyncReviewAlertPersistenceAndApiTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        tmp = stack.enter_context(TemporaryDirectory())
        self.tmp = tmp
        stack.enter_context(patch.object(paths, 'DATA_DIR', Path(tmp)))
        stack.enter_context(patch.object(team_orchestrator, '_active_stop_events', {}))
        cfg = teams.tiered_dev_preset()
        teams.enable_team_session(SID, cfg)
        self.task = {'status': 'completed', 'updated_at': 1, 'cwd': tmp}
        self.handler = TeamHandlers()
        self.handler.server = SimpleNamespace(
            lock=RLock(), sessions={SID: self.task}, followups={},
            bump_event_seq=Mock(), record_followup_request=Mock(),
        )
        self.handler.send_json = Mock()

    def _seed_alert(self, *, alert_id=ALERT_ID, status='pending'):
        meta = {
            'kind': 'async_review_alert',
            'alert_id': alert_id,
            'status': status,
            'summary': '发现并发状态未加锁的 P1 风险',
            'findings': [
                {
                    'severity': 'P0',
                    'file': 'tatai/core/teams.py:120',
                    'title': '竞态写入未加锁',
                    'reason': '并发更新 state_json 可能丢失字段。',
                    'impact': '状态不一致',
                    'fix_hint': '在 _lock 与事务内原子更新。',
                },
                {
                    'severity': 'P1',
                    'file': 'tatai/web/handlers/teams.py:42',
                    'title': '缺少空值校验',
                    'reason': '未检查空字符串',
                    'impact': '400 错误信息不准确',
                    'fix_hint': '补充 strip() 校验',
                },
            ],
        }
        seq = teams.append_ledger_entry(SID, 'system', '后台代码审查发现 P0/P1 缺陷', meta=meta)
        teams.update_team_state(
            SID,
            status='idle',
            async_review_state={
                'alert_id': alert_id,
                'status': status,
                'summary': meta['summary'],
                'p0_count': 1,
                'p1_count': 1,
            },
        )
        return seq, meta

    def post(self, action, **fields):
        self.handler.send_json.reset_mock()
        self.handler.read_browser_json = Mock(return_value={'action': action, **fields})
        self.handler.handle_session_team_action(SID)
        self.handler.send_json.assert_called_once()
        return self.handler.send_json.call_args.args

    def test_get_and_resolve_async_review_alert_persistence(self):
        self._seed_alert()
        found = teams.get_async_review_alert(SID, ALERT_ID)
        self.assertIsNotNone(found)
        self.assertEqual(found['meta']['alert_id'], ALERT_ID)
        self.assertIsNone(teams.get_async_review_alert(SID, 'nonexistent'))
        self.assertIsNone(teams.get_async_review_alert(SID, ''))

        with self.assertRaises(ValueError):
            teams.resolve_async_review_alert(SID, ALERT_ID, status='invalid')

        info_missing, changed_missing = teams.resolve_async_review_alert(SID, 'missing', status='dismissed')
        self.assertFalse(changed_missing)
        self.assertEqual(info_missing['async_review_state']['status'], 'pending')

        info, changed = teams.resolve_async_review_alert(SID, ALERT_ID, status='dismissed', resolved_by='user')
        self.assertTrue(changed)
        self.assertEqual(info['async_review_state']['status'], 'dismissed')
        self.assertIsInstance(info['async_review_state']['resolved_at'], float)

        session_state = teams.get_team_session(SID)['state']
        self.assertEqual(session_state['async_review_rev'], 1)
        self.assertEqual(session_state['async_review_state']['status'], 'dismissed')

        stored_alert = teams.get_async_review_alert(SID, ALERT_ID)
        self.assertEqual(stored_alert['meta']['status'], 'dismissed')
        self.assertEqual(stored_alert['meta']['resolved_by'], 'user')
        self.assertIsInstance(stored_alert['meta']['resolved_at'], float)

        # Idempotent replay does not bump async_review_rev again.
        info2, changed2 = teams.resolve_async_review_alert(SID, ALERT_ID, status='dismissed')
        self.assertFalse(changed2)
        self.assertEqual(teams.get_team_session(SID)['state']['async_review_rev'], 1)
        self.assertEqual(info2['async_review_state'], info['async_review_state'])

    def test_dismiss_endpoint_validation_and_idempotency(self):
        self._seed_alert()
        for bad_id in (None, '', '   ', 123, 'a' * 129):
            with self.subTest(alert_id=bad_id):
                status, body = self.post('async_review_dismiss', alert_id=bad_id)
                self.assertEqual(status, 400)
                self.assertIn('缺少审查提醒标识', body['error'])

        status, body = self.post('async_review_dismiss', alert_id=ALERT_ID)
        self.assertEqual(status, 200)
        self.assertTrue(body['ok'])
        self.assertTrue(body['dismissed'])
        self.assertEqual(body['team']['async_review_state']['status'], 'dismissed')
        self.assertGreaterEqual(self.handler.server.bump_event_seq.call_count, 1)

        status2, body2 = self.post('async_review_dismiss', alert_id=ALERT_ID)
        self.assertEqual(status2, 200)
        self.assertTrue(body2['ok'])
        self.assertFalse(body2['dismissed'])

        teams.disable_team_session(SID)
        status_404, _ = self.post('async_review_dismiss', alert_id=ALERT_ID)
        self.assertEqual(status_404, 404)

    def test_fix_endpoint_dispatches_turn_and_enforces_guards(self):
        self._seed_alert()
        for bad_id in (None, '', '   ', 'x' * 129):
            with self.subTest(alert_id=bad_id):
                self.assertEqual(self.post('async_review_fix', alert_id=bad_id)[0], 400)

        status_missing, _ = self.post('async_review_fix', alert_id='missing-alert')
        self.assertEqual(status_missing, 404)

        with patch.object(team_orchestrator, 'is_team_run_active', return_value=True):
            status_busy, body_busy = self.post('async_review_fix', alert_id=ALERT_ID)
        self.assertEqual(status_busy, 409)
        self.assertIn('正在运行', body_busy['error'])

        with (
            patch.object(team_orchestrator.threading, 'Thread') as thread,
            patch.object(team_orchestrator.followup_outbox, 'upsert') as outbox,
        ):
            status, body = self.post('async_review_fix', alert_id=ALERT_ID)

        self.assertEqual(status, 202)
        self.assertTrue(body['ok'])
        self.assertTrue(body['client_request_id'])
        self.assertEqual(body['team']['status'], 'running')
        self.assertEqual(body['team']['async_review_state']['status'], 'fix_dispatched')
        self.assertGreaterEqual(self.handler.server.bump_event_seq.call_count, 1)
        thread.return_value.start.assert_called_once()
        outbox.assert_not_called()

        entries = teams.list_ledger_entries(SID)
        user_entry = next(e for e in entries if e['entry_kind'] == 'system_trigger')
        self.assertEqual(user_entry['meta']['async_review_fix'], True)
        self.assertEqual(user_entry['meta']['alert_id'], ALERT_ID)
        self.assertEqual(user_entry['meta']['trigger']['kind'], 'async_review_fix')
        self.assertIn('[P0] tatai/core/teams.py:120 - 竞态写入未加锁', user_entry['meta']['trigger']['prompt'])
        self.assertIn('[P1] tatai/web/handlers/teams.py:42 - 缺少空值校验', user_entry['meta']['trigger']['prompt'])

        # Reset session status to idle; re-dispatching the same alert is rejected with 409.
        team_orchestrator._active_stop_events.pop(SID, None)
        teams.update_team_state(SID, status='idle')
        status_dup, body_dup = self.post('async_review_fix', alert_id=ALERT_ID)
        self.assertEqual(status_dup, 409)
        self.assertIn('已派发修复', body_dup['error'])

    def test_fix_endpoint_prefers_async_code_review_builder_and_has_fallback(self):
        from tatai.core import async_code_review
        self._seed_alert(alert_id='ar-custom-builder')
        with (
            patch.object(async_code_review, 'build_async_review_fix_prompt', return_value='CUSTOM FIX PROMPT') as mock_builder,
            patch.object(team_orchestrator.threading, 'Thread'),
            patch.object(team_orchestrator.followup_outbox, 'upsert') as outbox,
        ):
            status, _ = self.post('async_review_fix', alert_id='ar-custom-builder')
        self.assertEqual(status, 202)
        outbox.assert_not_called()
        mock_builder.assert_called_once()
        self.assertEqual(mock_builder.call_args.args[0]['alert_id'], 'ar-custom-builder')
        entries = teams.list_ledger_entries(SID)
        user_entry = next(e for e in entries if e['entry_kind'] == 'system_trigger')
        self.assertEqual(user_entry['meta']['trigger']['kind'], 'async_review_fix')
        self.assertEqual(user_entry['meta']['trigger']['prompt'], 'CUSTOM FIX PROMPT')

        # Inline fallback still works if async_code_review is unavailable.
        team_orchestrator._active_stop_events.pop(SID, None)
        self._seed_alert(alert_id='ar-fallback')
        with (
            patch.object(async_code_review, 'build_async_review_fix_prompt', None),
            patch.object(team_orchestrator.threading, 'Thread'),
            patch.object(team_orchestrator.followup_outbox, 'upsert') as fallback_outbox,
        ):
            status_fb, _ = self.post('async_review_fix', alert_id='ar-fallback')
        self.assertEqual(status_fb, 202)
        fallback_outbox.assert_not_called()
        fb_entry = teams.list_ledger_entries(SID)[-1]
        self.assertEqual(fb_entry['entry_kind'], 'system_trigger')
        self.assertEqual(fb_entry['meta']['trigger']['kind'], 'async_review_fix')
        self.assertIn('[P0] tatai/core/teams.py:120 竞态写入未加锁', fb_entry['meta']['trigger']['prompt'])


if __name__ == '__main__':
    unittest.main()
