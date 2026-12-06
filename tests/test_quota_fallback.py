"""A host's subscription quota running out moves the team step to another host instead of ending the run."""
from datetime import datetime
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

from tatai.core import team_orchestrator as orch, teams

CLAUDE_LIMIT = "You've hit your 5-hour limit · resets 7pm (America/Los_Angeles)"

TEAM = {
    'coordinator_role': '3-1',
    'entry_role': '2-2',
    'roles': [
        {'id': '3-1', 'mention': '3-1', 'name': '高级架构师', 'host': 'claude', 'harness': 'cli',
         'model': 'fable', 'effort': 'high', 'level': '3-1', 'enabled': True},
        {'id': '2-2', 'mention': '2-2', 'name': '方向技术骨干', 'host': 'claude', 'harness': 'cli',
         'model': 'fable', 'effort': 'medium', 'level': '2-2', 'enabled': True},
        {'id': '2-1', 'mention': '2-1', 'name': '独立研发', 'host': 'codex', 'harness': 'cli',
         'model': 'gpt-6.2-sol', 'effort': 'high', 'level': '2-1', 'enabled': True},
        {'id': '3-1-gemini', 'mention': '3-1-gemini', 'name': '高级架构师（Gemini 备援）',
         'host': 'antigravity', 'harness': 'auto', 'model': 'gemini-4-neon-xhigh', 'effort': 'xhigh',
         'level': '3-1', 'enabled': False},
    ],
}


def role(role_id):
    return dict(next(r for r in TEAM['roles'] if r['id'] == role_id))


class QuotaFallbackTests(unittest.TestCase):
    def setUp(self):
        orch._quota_exhausted_until.clear()
        self.addCleanup(orch._quota_exhausted_until.clear)

    def test_recognises_each_hosts_quota_message_only(self):
        for text in (
            CLAUDE_LIMIT,
            "You've hit your weekly limit · resets Dec 8, 3pm (America/Los_Angeles)",
            "You've hit your usage limit. Upgrade to Pro or try again at 9:41 PM.",
            '429 RESOURCE_EXHAUSTED: Quota exceeded for quota metric generate_content',
            '角色「X」执行结束但未返回任何有效内容（底层错误：Claude AI usage limit reached）',
        ):
            self.assertTrue(orch.is_quota_exhausted_error(text), text)
        for text in ('当前角色长时间无响应（已超时）', 'connection reset by peer', 'rate limiting middleware ok', ''):
            self.assertFalse(orch.is_quota_exhausted_error(text), text)

    def test_reset_time_is_read_from_the_message(self):
        zone = ZoneInfo('America/Los_Angeles')
        now = datetime(2026, 12, 6, 8, 45, tzinfo=zone).timestamp()
        self.assertEqual(orch.quota_reset_at(CLAUDE_LIMIT, now), datetime(2026, 12, 6, 19, 0, tzinfo=zone).timestamp())
        late = datetime(2026, 12, 6, 20, 0, tzinfo=zone).timestamp()
        self.assertEqual(orch.quota_reset_at(CLAUDE_LIMIT, late), datetime(2026, 12, 7, 19, 0, tzinfo=zone).timestamp())
        dated = "You've hit your weekly limit · resets Dec 8, 3:30pm (America/Los_Angeles)"
        self.assertEqual(orch.quota_reset_at(dated, now), datetime(2026, 12, 8, 15, 30, tzinfo=zone).timestamp())
        self.assertEqual(orch.quota_reset_at('quota exceeded', now), now + orch.QUOTA_FALLBACK_DEFAULT_SECONDS)

    def test_fallback_prefers_the_same_level_twin_then_the_default_chain(self):
        moved = orch._quota_fallback_role(TEAM, role('3-1'))
        self.assertEqual((moved['id'], moved['name'], moved['host'], moved['model'], moved['effort'], moved['harness']),
                         ('3-1', '高级架构师', 'antigravity', 'gemini-4-neon-xhigh', 'xhigh', 'auto'))
        moved = orch._quota_fallback_role(TEAM, role('2-2'))
        self.assertEqual((moved['host'], moved['model'], moved['effort']), ('antigravity', 'gemini-4-neon-medium', 'medium'))
        orch.mark_host_quota_exhausted('antigravity', 'quota exceeded')
        self.assertEqual(orch._quota_fallback_role(TEAM, role('2-2'))['host'], 'codex')
        orch.mark_host_quota_exhausted('codex', 'quota exceeded')
        self.assertIsNone(orch._quota_fallback_role(TEAM, role('2-2')))

    def test_step_reruns_on_the_backup_host_and_later_steps_skip_the_exhausted_host(self):
        calls = []

        def once(board, root_sid, team_cfg, step_role, text, **kwargs):
            calls.append(step_role)
            if step_role['host'] == 'claude':
                raise RuntimeError(CLAUDE_LIMIT)
            return {'clean_reply': 'ok', 'host': step_role['host']}

        board = Mock()
        with patch.object(orch, '_execute_role_step_once', side_effect=once), \
                patch.object(teams, 'append_ledger_entry') as ledger:
            result = orch._execute_role_step(board, 'root', TEAM, role('2-2'), '修复焯水问题', root_req_id='team_x')
            self.assertEqual(result['host'], 'antigravity')
            self.assertEqual([c['host'] for c in calls], ['claude', 'antigravity'])
            self.assertEqual(calls[1]['id'], '2-2')
            note = ledger.call_args
            self.assertEqual(note.args[1], 'system')
            self.assertEqual(note.kwargs['meta']['kind'], 'quota_fallback')
            self.assertIn('额度已用完', note.args[2])

            calls.clear()
            ledger.reset_mock()
            orch._execute_role_step(board, 'root', TEAM, role('3-1'), '统筹', root_req_id='team_x')
            self.assertEqual([(c['host'], c['model']) for c in calls], [('antigravity', 'gemini-4-neon-xhigh')])
            ledger.assert_not_called()

    def test_other_errors_and_workflow_actors_still_fail(self):
        board = Mock()
        with patch.object(orch, '_execute_role_step_once', side_effect=RuntimeError('当前角色执行超时')) as once:
            with self.assertRaises(RuntimeError):
                orch._execute_role_step(board, 'root', TEAM, role('2-2'), 'x', root_req_id='team_x')
            self.assertEqual(once.call_count, 1)
        with patch.object(orch, '_execute_role_step_once', side_effect=RuntimeError(CLAUDE_LIMIT)) as once:
            with self.assertRaises(RuntimeError):
                orch._execute_role_step(board, 'root', TEAM, role('3-1'), 'x', root_req_id='workflow_x')
            self.assertEqual(once.call_count, 1)

    def test_retry_uses_the_backup_harness_and_keeps_read_only_constraints(self):
        board = Mock()
        research = dict(role('2-1'), harness='app', permission_mode='read_only',
                        archive_mode='read_only', worker_binding_role_id='2-1#research')
        with patch.object(orch, '_execute_role_attempt',
                          side_effect=[RuntimeError("You've hit your usage limit."), 'ok']) as attempt, \
                patch.object(teams, 'append_ledger_entry'):
            self.assertEqual(orch._execute_role_step(
                board, 'root', TEAM, research, '调研配置',
                harness_override='app', codex_options=('gpt-6.2-sol', 'high'),
            ), 'ok')
        moved = attempt.call_args.args[3]
        self.assertEqual((moved['host'], moved['harness'], moved['model']),
                         ('antigravity', 'cli', 'gemini-4-neon-high'))
        self.assertEqual((moved['permission_mode'], moved['archive_mode'], moved['worker_binding_role_id']),
                         ('read_only', 'read_only', '2-1#research'))
        self.assertIsNone(attempt.call_args.kwargs['harness_override'])
        self.assertIsNone(attempt.call_args.kwargs['codex_options'])

    def test_quota_reached_during_read_only_failover_marks_codex(self):
        board = Mock()
        research = dict(role('2-2'), host='antigravity', permission_mode='read_only',
                        archive_mode='read_only', action_mode='research')
        outage = orch._ReadonlyCodexFailover(research, 'bridge unavailable')
        codex_limit = RuntimeError("You've hit your usage limit.")
        with patch.object(orch, '_execute_role_attempt', side_effect=[outage, codex_limit, 'ok']) as attempt, \
                patch.object(teams, 'append_ledger_entry') as ledger:
            self.assertEqual(orch._execute_role_step(board, 'root', TEAM, research, '调研配置'), 'ok')
        self.assertEqual([call.args[3]['host'] for call in attempt.call_args_list],
                         ['antigravity', 'codex', 'claude'])
        self.assertTrue(orch.host_quota_exhausted('codex'))
        self.assertFalse(orch.host_quota_exhausted('antigravity'))
        self.assertEqual(ledger.call_args.kwargs['meta']['from_host'], 'codex')

    def test_gives_up_when_every_host_is_exhausted(self):
        board = Mock()
        limits = {
            'claude': CLAUDE_LIMIT,
            'antigravity': 'RESOURCE_EXHAUSTED: quota exceeded',
            'codex': "You've hit your usage limit.",
        }
        with patch.object(orch, '_execute_role_step_once',
                          side_effect=lambda b, r, c, step_role, t, **k: (_ for _ in ()).throw(RuntimeError(limits[step_role['host']]))) as once, \
                patch.object(teams, 'append_ledger_entry'):
            with self.assertRaises(RuntimeError):
                orch._execute_role_step(board, 'root', TEAM, role('2-2'), 'x', root_req_id='team_x')
        self.assertEqual([c.args[3]['host'] for c in once.call_args_list], ['claude', 'antigravity', 'codex'])
        self.assertTrue(all(orch.host_quota_exhausted(host) for host in limits))


if __name__ == '__main__':
    unittest.main()
