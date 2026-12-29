"""Native Claude questions share the v2 receipt without creating board tickets."""
import json
from pathlib import Path
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import claude_hook_dispatch
from tatai.core import hook_bridge, hook_protocol
from tatai.web.handlers import claude

NATIVE = '2b3c4d5e-0000-4000-8000-0000000000bb'
QUESTIONS = [{'question': '选择会话档案', 'options': [{'label': '建设'}]}]
RESPONSE = {'answers': {'选择会话档案': '建设'}}


class ClaudeDesktopReceiptTests(unittest.TestCase):
    def setUp(self):
        self.board = SimpleNamespace(lock=threading.RLock(), sessions={}, excluded_sessions=set(),
                                     _feishu_service=Mock())
        self.handler = claude.ClaudeHandlers()
        self.handler.server = self.board
        self.handler.read_plugin_json = Mock()
        self.handler.send_json = Mock()
        self.handler.send_error = Mock()
        self.handler.claude_decide = Mock(return_value=(None, None, False, None))
        self.handler._claude_completion_context = Mock(return_value=(False, None))
        self.handler._record_claude_activity_locked = Mock(return_value=None)
        self.handler._finish_claude_activity_io = Mock()
        self.policy = Mock(return_value={})
        self.receipt = Mock(return_value={'context': '已绑定建设档案'})
        for target, name, value in (
                (claude_hook_dispatch.session_hosts, 'register', Mock(return_value='root')),
                (claude, 'resolve_board_session', Mock(return_value=('root', False))),
                (claude, 'validate_hook_runner_claims', Mock()),
                (claude, 'check_worktree_deploy_guard', Mock(return_value=None)),
                (claude, 'observe_main_deploy_hook', Mock()),
                (claude, 'wake_worktree_waiters', Mock()),
                (hook_bridge, 'mark_board_stop', Mock()),
                (hook_bridge, 'request_policy', self.policy),
                (hook_bridge, 'notify_question_answered', self.receipt)):
            p = patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)

    def hook(self, name, **fields):
        raw = {'hook_event_name': name, 'session_id': NATIVE, 'cwd': '/work/demo',
               'tool_name': 'AskUserQuestion', 'tool_use_id': 'tool-1', **fields}
        self.handler.read_plugin_json.return_value = raw
        self.handler.handle_claude_hook()
        self.assertEqual(self.handler.send_json.call_args.args[0], 200,
                         self.handler.send_json.call_args)
        return self.handler.send_json.call_args.args[1]

    def test_posttool_reports_and_injects_context_with_live_identity(self):
        output = self.hook('PostToolUse', tool_input={'questions': QUESTIONS}, tool_response=RESPONSE)
        self.assertEqual(output['output']['hookSpecificOutput'], {
            'hookEventName': 'PostToolUse', 'additionalContext': '已绑定建设档案'})
        args, kwargs = self.receipt.call_args
        self.assertEqual(args[1], 'root')
        self.assertEqual(args[3], {'q0': '建设'})
        self.assertEqual(kwargs['native_session_id'], NATIVE)
        self.assertEqual(kwargs['delivery_channel'], 'desktop_native')
        self.assertEqual(kwargs['source'], 'desktop_native')
        self.board._feishu_service.notify_question_answered.assert_called_once_with('root')

    def test_missing_posttool_id_dedupes_later_transcript_tool_id(self):
        self.hook('PostToolUse', tool_use_id=None, prompt_id='p1',
                  tool_input={'questions': QUESTIONS}, tool_response=RESPONSE)
        self.policy.return_value = {'block': '先选档案'}
        with tempfile.TemporaryDirectory() as root:
            projects = Path(root)
            path = self.transcript(projects)
            with patch.object(claude_hook_dispatch, 'PROJECTS_DIR', projects), \
                    patch.object(claude, '_claude_desktop_answer_from_transcript',
                                 wraps=claude._claude_desktop_answer_from_transcript) as scan:
                self.hook('PreToolUse', tool_name='Read', prompt_id='p1',
                          transcript_path=str(path))
            scan.assert_called_once()
            self.assertEqual(scan.call_args.args[0]['prompt_id'], 'p1')
        self.receipt.assert_called_once()

    def test_feishu_failure_preserves_successful_posttool_context(self):
        self.board._feishu_service.notify_question_answered.side_effect = RuntimeError('offline')
        with self.assertLogs(claude.__name__, level='ERROR') as logs:
            output = self.hook('PostToolUse', tool_input={'questions': QUESTIONS},
                               tool_response=RESPONSE)
        self.assertIn('Failed to notify Feishu', logs.output[0])
        self.assertEqual(output['output']['hookSpecificOutput']['additionalContext'], '已绑定建设档案')
        self.receipt.assert_called_once()
        self.handler.send_error.assert_not_called()

    def test_pending_supplies_missing_input_and_duplicate_tool_id_is_ignored(self):
        self.hook('PreToolUse', tool_input={'questions': QUESTIONS}, prompt_id='p1')
        self.hook('PostToolUse', tool_response=RESPONSE)
        self.hook('PostToolUse', tool_input={'questions': QUESTIONS}, tool_response=RESPONSE)
        self.receipt.assert_called_once()
        self.assertIsNone(hook_protocol.desktop_question_tracker(self.board).get_pending(('claude', 'root')))

    def test_cli_subagent_and_child_do_not_report(self):
        for flags in ({'cliRunner': True}, {'agent_id': 'worker'}, {'ephemeral': True},
                      {'isolated_background': True}):
            self.hook('PostToolUse', tool_input={'questions': QUESTIONS}, tool_response=RESPONSE, **flags)
        with patch.object(claude, 'resolve_board_session', return_value=('root', True)):
            self.hook('PostToolUse', tool_input={'questions': QUESTIONS}, tool_response=RESPONSE)
        self.receipt.assert_not_called()

    def transcript(self, directory, *, new_prompt=False):
        path = directory / (NATIVE + '.jsonl')
        rows = [
            {'type': 'user', 'message': {'role': 'user', 'content': '开始'}},
            {'type': 'assistant', 'message': {'content': [{'type': 'tool_use', 'id': 'tool-1',
             'name': 'AskUserQuestion', 'input': {'questions': QUESTIONS}}]}},
            {'type': 'user', 'toolUseResult': RESPONSE, 'message': {'content': [
                {'type': 'tool_result', 'tool_use_id': 'tool-1', 'content': '已回答'}]}},
        ]
        if new_prompt:
            rows.append({'type': 'user', 'message': {'content': '新问题'}})
        path.write_text('\n'.join(json.dumps(row, ensure_ascii=False) for row in rows))
        return path

    def test_blocked_tool_recovers_missing_posttool_and_reevaluates_once(self):
        with tempfile.TemporaryDirectory() as root:
            projects = Path(root)
            path = self.transcript(projects)
            self.policy.side_effect = [{'block': '先选档案'}, {}]
            with patch.object(claude_hook_dispatch, 'PROJECTS_DIR', projects):
                output = self.hook('PreToolUse', tool_name='Read', transcript_path=str(path))
            self.assertEqual(self.policy.call_count, 2)
            self.receipt.assert_called_once()
            self.assertEqual(output['output']['hookSpecificOutput']['additionalContext'], '已绑定建设档案')

    def test_pending_triggers_recovery_even_when_tool_policy_allows(self):
        self.hook('PreToolUse', tool_input={'questions': QUESTIONS})
        with tempfile.TemporaryDirectory() as root:
            projects = Path(root)
            path = self.transcript(projects)
            with patch.object(claude_hook_dispatch, 'PROJECTS_DIR', projects):
                self.hook('PreToolUse', tool_name='Read', transcript_path=str(path))
        self.receipt.assert_called_once()

    def test_normal_tool_does_not_read_transcript(self):
        with patch.object(claude, '_claude_desktop_answer_from_transcript') as scan:
            self.hook('PreToolUse', tool_name='Read')
        scan.assert_not_called()

    def test_recovery_never_crosses_new_user_prompt(self):
        with tempfile.TemporaryDirectory() as root:
            projects = Path(root)
            path = self.transcript(projects, new_prompt=True)
            self.policy.return_value = {'block': '先选档案'}
            with patch.object(claude_hook_dispatch, 'PROJECTS_DIR', projects):
                self.hook('PreToolUse', tool_name='Read', transcript_path=str(path))
        self.receipt.assert_not_called()
        self.assertEqual(self.policy.call_count, 1)

    def test_pending_cleared_on_turn_boundaries(self):
        tracker = hook_protocol.desktop_question_tracker(self.board)
        for name in ('Stop', 'StopFailure', 'SessionEnd', 'UserPromptSubmit'):
            tracker.remember_pending(('claude', 'root'), QUESTIONS)
            self.hook(name, prompt='下一轮')
            self.assertIsNone(tracker.get_pending(('claude', 'root')))

    def test_failed_delivery_keeps_pending_for_retry(self):
        self.hook('PreToolUse', tool_input={'questions': QUESTIONS})
        self.receipt.return_value = {'_question_answered_delivery_failed': True}
        self.hook('PostToolUse', tool_response=RESPONSE)
        self.assertIsNotNone(hook_protocol.desktop_question_tracker(self.board).get_pending(('claude', 'root')))
        self.receipt.return_value = {}
        self.hook('PostToolUse', tool_response=RESPONSE)
        self.assertEqual(self.receipt.call_count, 2)

    def test_normalize_bounds_tool_use_id(self):
        self.hook('PreToolUse', tool_use_id='x' * 250)
        self.assertEqual(len(self.policy.call_args.args[1]['tool_use_id']), 200)

    def test_concurrent_receipt_is_reserved_before_notification(self):
        entered, release = threading.Event(), threading.Event()
        def notify(*args, **kwargs):
            entered.set()
            release.wait(2)
            return {}
        self.receipt.side_effect = notify
        event = {'native_session_id': NATIVE}
        parsed = hook_protocol.parse_claude_question_response(RESPONSE, QUESTIONS)
        thread = threading.Thread(target=self.handler._claude_report_desktop_answer,
                                  args=(event, 'root', parsed, 'tool-1'))
        thread.start()
        try:
            self.assertTrue(entered.wait(2))
            self.assertIsNone(self.handler._claude_report_desktop_answer(event, 'root', parsed, 'tool-1'))
        finally:
            release.set()
            thread.join(2)
        self.receipt.assert_called_once()

    def test_error_result_does_not_unlock(self):
        self.hook('PreToolUse', tool_input={'questions': QUESTIONS})
        self.hook('PostToolUse', tool_response={**RESPONSE, 'isError': True})
        self.receipt.assert_not_called()


if __name__ == '__main__':
    unittest.main()
