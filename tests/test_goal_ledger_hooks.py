from pathlib import Path
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

import board_hook_dispatch
import session_hosts
import trae_hook_dispatch
from tatai import paths
from tatai.core import goal_ledger, hook_bridge, teams
from tatai.web.handlers.claude import ClaudeHandlers
from tatai.web.handlers.codex import CodexHandlers
from tatai.web.handlers.trae import TraeHandlers


SID = 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa'
WORKER = 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb'
TRAE_IDS = {SID: '0123456789abcdef01234567', WORKER: 'abcdef0123456789abcdef01'}
REQUEST = 'board-request-1'
GOAL = '交付统一会话目标卡，保留每条尚未入账的澄清'


class HookHandler(ClaudeHandlers, CodexHandlers, TraeHandlers):
    def __init__(self, board, event):
        self.server = board
        self.read_plugin_json = Mock(return_value=event)
        self.send_json = Mock()
        self.record_plugin_activity = Mock()


class GoalLedgerHookTests(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(paths, 'DATA_DIR', directory))
        self.enterContext(patch.object(session_hosts, 'DATA_DIR', directory))
        self.enterContext(patch.object(session_hosts, 'DB', directory / 'session-hosts.sqlite3'))
        self.schedule = self.enterContext(patch.object(goal_ledger, 'schedule_distill'))
        self.delta = self.enterContext(patch.object(board_hook_dispatch.cli_continuations,
                                                   'consume_unsynced_for_app', return_value=None))
        self.child = self.enterContext(patch.object(board_hook_dispatch.cli_continuations,
                                                   'root_for_child', return_value=None))
        self.team = self.enterContext(patch.object(teams, 'is_team_session', return_value=False))
        self.worker = self.enterContext(patch.object(teams, 'root_for_worker_session', return_value=None))
        self.enterContext(patch.object(teams, 'consume_worker_delta_for_desktop_hook', return_value=None))
        self.enterContext(patch.object(board_hook_dispatch.confirmation_gate, 'pending_board_request',
                                       return_value=None))
        self.enterContext(patch.object(hook_bridge, 'request_policy', return_value={}))
        self.board = SimpleNamespace(lock=threading.RLock(), excluded_sessions=set(), sessions={})

    def submit(self, provider, prompt, *, sid=SID, **fields):
        event = dict(hook_event_name='UserPromptSubmit', provider=provider,
                     session_id=TRAE_IDS[sid] if provider == 'trae' else sid,
                     prompt=prompt, cwd='/isolated/worktree', **fields)
        handler = HookHandler(self.board, event)
        if provider == 'claude':
            event.update(subagent=event.get('subagent', False), injected_prompt=event.get('injected_prompt', False))
            return handler.claude_decide(event)[0]
        if provider == 'codex':
            with patch('tatai.web.handlers.codex.validate_hook_runner_claims'):
                handler.handle_board_hook()
        else:
            handler.handle_trae_hook()
        status, body = handler.send_json.call_args.args
        self.assertEqual(status, 200, body)
        return body['output']

    def sid(self, provider, sid=SID):
        return session_hosts.canonical(provider, TRAE_IDS[sid]) if provider == 'trae' else sid

    def context(self, result):
        output = result['hookSpecificOutput']
        self.assertEqual(output['hookEventName'], 'UserPromptSubmit')
        return output['additionalContext']

    def test_substantive_prompts_record_without_echo_for_each_host(self):
        for provider in ('claude', 'codex', 'trae'):
            with self.subTest(provider=provider):
                sid = self.sid(provider)
                goal_ledger.archive_epoch(sid)
                goal_ledger.consume_single_agent_injection(sid)
                prompt = f'{GOAL}（{provider}）'
                self.assertIsNone(self.submit(provider, prompt))
                pending = goal_ledger.get_session_ledger(sid)['pending_messages']
                self.assertEqual([(row['text'], row['source']) for row in pending], [(prompt, 'hook')])
                self.schedule.assert_not_called()

    def test_single_agent_schedules_with_debounce_at_either_threshold(self):
        for threshold, prompts in (
            ('message count', [f'{GOAL}（补充要求 {index}）' for index in range(6)]),
            ('character count', ['甲' * 1200, '乙' * 1200]),
        ):
            with self.subTest(threshold=threshold):
                goal_ledger.archive_epoch(SID)
                goal_ledger.consume_single_agent_injection(SID)
                self.schedule.reset_mock()
                for prompt in prompts[:-1]:
                    self.assertIsNone(self.submit('codex', prompt))
                self.schedule.assert_not_called()
                self.assertIsNone(self.submit('codex', prompts[-1]))
                self.schedule.assert_called_once()
                self.assertEqual(self.schedule.call_args.args, (SID,))
                self.assertEqual(self.schedule.call_args.kwargs['cwd'], '/isolated/worktree')
                self.assertGreater(self.schedule.call_args.kwargs['debounce'], 0)

    def test_board_request_and_hook_retries_share_one_record(self):
        for provider in ('claude', 'codex', 'trae'):
            with self.subTest(provider=provider):
                sid = self.sid(provider)
                request_id = f'{REQUEST}-{provider}'
                goal_ledger.archive_epoch(sid)
                goal_ledger.consume_single_agent_injection(sid)
                original = goal_ledger.record_user_message(sid, GOAL, request_id=request_id)
                wrapped = f'<session-board-request>{request_id}</session-board-request>\n{GOAL}'
                for _ in range(2):
                    self.assertIsNone(self.submit(provider, wrapped))
                pending = goal_ledger.get_session_ledger(sid)['pending_messages']
                self.assertEqual([(row['seq'], row['text']) for row in pending], [(original['seq'], GOAL)])

    def test_claude_http_preserves_request_id_and_full_prompt(self):
        sid = session_hosts.canonical('claude', SID)
        prompt = GOAL + '。保留完整措辞' * 2500
        event = dict(hook_event_name='UserPromptSubmit', session_id=SID,
                     request_id=REQUEST, prompt=prompt)
        handler = HookHandler(self.board, event)
        handler._record_claude_activity_locked = Mock(return_value=None)
        handler._finish_claude_activity_io = Mock()
        with patch('tatai.web.handlers.claude.observe_main_deploy_hook'):
            handler.handle_claude_hook()
        status, body = handler.send_json.call_args.args
        self.assertEqual(status, 200, body)
        self.assertIsNone(body['output'])
        pending = goal_ledger.get_session_ledger(sid)['pending_messages']
        self.assertEqual([(row['request_id'], row['text']) for row in pending], [(REQUEST, prompt)])

    def test_unchanged_view_and_compaction_for_each_host(self):
        for provider in ('claude', 'codex', 'trae'):
            with self.subTest(provider=provider):
                self.schedule.reset_mock()
                sid = self.sid(provider)
                goal_ledger.archive_epoch(sid)
                self.board.sessions[sid] = {'compaction_count': 1}
                goal_ledger.add_item(sid, 'north_star', GOAL)
                self.assertIn(GOAL, self.context(self.submit(provider, '继续')))
                self.assertIsNone(self.submit(provider, '继续'))
                self.board.sessions[sid]['compaction_count'] = 2
                self.submit(provider, '继续')
                self.schedule.assert_not_called()
                original = '等待入账的中途补充'
                goal_ledger.record_user_message(sid, original)
                self.assertIsNone(self.submit(provider, '继续'))
                self.schedule.assert_not_called()
                self.board.sessions[sid]['compaction_count'] = 3
                output = self.submit(provider, '继续')
                if provider == 'trae':
                    self.assertIsNone(output)
                    self.schedule.assert_not_called()
                else:
                    self.assertIn(GOAL, self.context(output))
                    self.assertIn(original, self.context(output))
                    self.assertIsNone(self.submit(provider, '继续'))
                    self.schedule.assert_called_once_with(
                        sid, data_dir=paths.DATA_DIR.resolve(), cwd='/isolated/worktree', debounce=0.0,
                    )

    def test_existing_cli_delta_precedes_goal_tail(self):
        self.delta.return_value = {'system_message': '已有 CLI 增量'}
        for provider in ('claude', 'codex'):
            with self.subTest(provider=provider):
                goal_ledger.add_item(self.sid(provider), 'north_star', '本次人工更新', item_key=provider)
                output = self.submit(provider, GOAL)
                delta, tail = self.context(output).split('\n\n', 1)
                self.assertEqual(delta, '已有 CLI 增量')
                self.assertIn('本次人工更新', tail)

    def test_trae_relay_context_keeps_the_triggering_user_prompt(self):
        sid = self.sid('trae')
        goal_ledger.record_user_message(sid, '已从看板收到的追问', request_id=REQUEST)
        queued = {'request_id': REQUEST, 'prompt': '已从看板收到的追问'}
        with patch.object(session_hosts, 'claim', return_value=queued):
            output = self.submit('trae', GOAL)
        self.assertEqual(self.context(output), trae_hook_dispatch._relay_text(queued['prompt']))
        pending = goal_ledger.get_session_ledger(sid)['pending_messages']
        self.assertEqual([row['text'] for row in pending], [queued['prompt'], GOAL])

    def test_trae_native_relay_resolves_real_prompt_and_request(self):
        active = {'request_id': REQUEST, 'prompt': GOAL, 'native_nonce': 'nonce'}
        with patch.object(session_hosts, 'active', return_value=active):
            output = self.submit('trae', session_hosts.native_prompt(active))
        self.assertIsNone(output)
        pending = goal_ledger.get_session_ledger(self.sid('trae'))['pending_messages']
        self.assertEqual([(row['request_id'], row['text']) for row in pending], [(REQUEST, GOAL)])

    def test_team_roots_and_workers_do_not_inject_or_record(self):
        roots = {SID, self.sid('trae')}
        workers = {WORKER, self.sid('trae', WORKER)}
        self.team.side_effect = roots.__contains__
        self.worker.side_effect = lambda sid: SID if sid in workers else None
        for provider in ('claude', 'codex', 'trae'):
            for sid in (SID, WORKER):
                with self.subTest(provider=provider, sid=sid):
                    self.assertIsNone(self.submit(provider, GOAL, sid=sid))
        self.schedule.assert_not_called()

    def test_nonhuman_and_temporary_prompts_do_not_record(self):
        for provider in ('claude', 'codex', 'trae'):
            for flag in ('cli_runner', 'injected_prompt', 'async_rewake', 'subagent', 'ephemeral'):
                with self.subTest(provider=provider, flag=flag):
                    self.assertIsNone(self.submit(provider, GOAL, **{flag: True}))
            self.assertIsNone(self.submit(provider, GOAL, input_kind='scheduled', source='desktop'))
            self.assertIsNone(self.submit(provider, f'<tower-async-watch>{GOAL}</tower-async-watch>'))
        self.assertIsNone(self.submit('codex', GOAL, transcript_path=''))
        self.child.return_value = SID
        self.assertIsNone(self.submit('codex', GOAL, sid=WORKER))
        self.schedule.assert_not_called()
