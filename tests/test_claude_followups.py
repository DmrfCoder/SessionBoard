"""Claude observation, Turbo CLI continuation, question routing, and return-to-App sync tests."""
import hashlib
import importlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import types
import time
import unittest
from unittest.mock import Mock, patch
from urllib import error, request

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import claude_followups as cf
import claude_hook_dispatch
import claude_sessions
import cli_continuations
import confirmation_gate
import server
from tatai.core import board as core_board
from tatai.web import handler as web_handler
import claude_statusline
import cli_turn_runner
from tatai.hosts.claude import state as claude_state
from tatai import paths
import session_hosts as hosts

NATIVE = '2b3c4d5e-0000-4000-8000-0000000000bb'
LOCAL = f'http://127.0.0.1:{paths.PORT}'


class ClaudeFollowupTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        projects = self.root / 'projects'
        projects.mkdir()
        for target, name, value in [
                (hosts, 'DATA_DIR', self.root), (hosts, 'DB', self.root / 'hosts.sqlite3'),
                (claude_hook_dispatch, 'PROJECTS_DIR', projects), (claude_sessions, 'PROJECTS_DIR', projects),
                (paths, 'DATA_DIR', self.root), (paths, 'FOLLOWUP_REQUESTS_FILE', self.root / 'followup-requests.json'),
                (paths, 'CLAUDE_USAGE_PATH', self.root / 'claude-plan-usage.json'),
                (claude_statusline, 'trigger_background_sample', lambda *a, **k: False),
                (confirmation_gate, 'DATA_DIR', self.root),
                (confirmation_gate, 'SETTINGS_FILE', self.root / 'confirmation-settings.json'),
                (confirmation_gate, 'PENDING_FILE', self.root / 'confirmation-pending.json'),
                (confirmation_gate, 'LOCK_FILE', self.root / '.confirmation.lock')]:
            p = patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)
        board = ThreadingHTTPServer(('127.0.0.1', 0), web_handler.Handler)
        board.token = 'test-token'
        board.lock = threading.RLock()
        board.transcript_lock = threading.RLock()
        board.sessions, board.excluded_sessions, board.transcripts = {}, set(), {}
        board.claude_transcripts, board.followups, board.rollout_paths, board.followup_requests = {}, {}, {}, {}
        board.update_followup = types.MethodType(core_board.Board.update_followup, board)
        board.record_followup_request = types.MethodType(core_board.Board.record_followup_request, board)
        self.board = board
        self.thread = threading.Thread(target=board.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.shutdown_board)
        self.sid = hosts.canonical('claude', NATIVE)

    def shutdown_board(self):
        self.board.shutdown()
        self.board.server_close()
        self.thread.join()

    def call(self, method, path, payload=None, *, local=True, plugin=False):
        headers = {'Host': '127.0.0.1'}
        if payload is not None:
            headers['Content-Type'] = 'application/json'
        if plugin:
            headers['X-Board-Token'] = 'test-token'
        else:
            headers['Origin'] = LOCAL
            headers['User-Agent'] = 'Mozilla/5.0 (Macintosh)' if local else ''
        req = request.Request(f'http://127.0.0.1:{self.board.server_port}{path}',
                              None if payload is None else json.dumps(payload).encode(), headers, method=method)
        try:
            with request.urlopen(req, timeout=5) as response:
                return response.status, json.loads(response.read())
        except error.HTTPError as exc:
            body = exc.read()
            exc.close()
            return exc.code, json.loads(body) if body else None

    def hook(self, name, **fields):
        raw = {'hook_event_name': name, 'session_id': NATIVE, 'cwd': '/work/demo', **fields}
        return self.call('POST', '/internal/claude-hooks', raw, plugin=True)[1]

    def poll(self, ticket):
        return self.call('POST', '/internal/claude-hooks/wait', {'ticket': ticket}, plugin=True)[1]

    def followup(self, prompt='继续做下一步', request_id='req-00000001', **kw):
        body = {'prompt': prompt, 'client_request_id': request_id}
        for key in ('model', 'effort'):
            if key in kw:
                body[key] = kw.pop(key)
        return self.call('POST', f'/api/sessions/{self.sid}/followup', body, **kw)

    def state(self):
        return self.call('GET', f'/api/sessions/{self.sid}/followup')[1]['followup']

    def settings(self, local=True, **values):
        return self.call('PUT', f'/api/sessions/{self.sid}/confirmation', values, local=local)

    def start_session(self):
        self.hook('UserPromptSubmit', prompt='修复登录', prompt_id='p1')

    def stop(self, **payload):
        return self.call('POST', f'/api/sessions/{self.sid}/interrupt', payload or {'turn_id': 'p1'})

    def test_pre_tool_use_allows_only_regular_uploads_from_the_owning_session(self):
        self.start_session()
        uploads = self.root / 'uploads'
        attached = uploads / self.sid / ('A' * 24 + '.png')
        attached.parent.mkdir(parents=True)
        attached.write_bytes(b'\x89PNG\r\n\x1a\n')
        foreign = uploads / '6375b737-8b97-4e31-aa7a-1be424770e7a' / attached.name
        foreign.parent.mkdir()
        foreign.write_bytes(attached.read_bytes())
        symlink = attached.with_name('B' * 24 + '.png')
        symlink.symlink_to(foreign)
        hardlink = attached.with_name('C' * 24 + '.png')
        os.link(foreign, hardlink)
        missing = attached.with_name('D' * 24 + '.png')
        with patch.object(paths, 'UPLOADS_DIR', uploads):
            for tool, path, decision in [
                ('Read', attached, {'hookEventName': 'PreToolUse', 'permissionDecision': 'allow'}),
                ('Write', attached, None),
                ('Read', foreign, None),
                ('Read', symlink, None),
                ('Read', hardlink, None),
                ('Read', missing, None),
            ]:
                with self.subTest(tool=tool, path=path):
                    result = self.hook('PreToolUse', tool_name=tool, tool_input={'file_path': str(path)})
                    output = result['output'] or {}
                    self.assertEqual(output.get('hookSpecificOutput'), decision)

    def test_stop_ends_desktop_turn_at_next_tool_hook_and_kills_cli_runner_immediately(self):
        self.start_session()
        status, value = self.stop()
        self.assertEqual((status, value['status']), (202, 'stopping'))
        output = self.hook('PreToolUse', tool_name='Bash', tool_input={'command': 'make'})['output']
        self.assertIs(output['continue'], False)
        self.assertEqual(output['hookSpecificOutput']['permissionDecision'], 'deny')
        task = self.board.sessions[self.sid]
        self.assertEqual((task['status'], task['last_event']), ('completed', 'board_stopped'))

        # Active CLI runner is interrupted immediately via process-group signal
        fake_runner = cli_turn_runner.CliTurnRunner.__new__(cli_turn_runner.CliTurnRunner)
        fake_runner.interrupt = Mock(return_value=True)
        self.board.followups[self.sid] = {'provider': 'claude', 'status': 'running', 'bridge': fake_runner}
        status2, _ = self.stop(turn_id='')
        self.assertEqual(status2, 202)
        fake_runner.interrupt.assert_called_once()

    def test_stop_is_refused_when_nothing_runs_or_turn_changed(self):
        self.start_session()
        self.assertEqual(self.stop(turn_id='other-turn')[0], 409)
        self.hook('Stop', stop_hook_active=False, prompt_id='p1')
        self.assertEqual(self.stop()[0], 409)

    def test_zero_standby_on_stop_and_proactive_cli_fork_and_return_to_app_sync(self):
        app_transcript = self.root / 'projects' / 'demo' / f'{NATIVE}.jsonl'
        app_transcript.parent.mkdir(parents=True, exist_ok=True)
        app_transcript.write_text(
            json.dumps({'type': 'user', 'message': {'role': 'user', 'content': '修复登录'}}) + '\n'
            + json.dumps({'type': 'assistant', 'message': {'role': 'assistant', 'content': [{'type': 'text', 'text': '已定位问题'}]}}) + '\n',
            encoding='utf-8',
        )
        self.hook('UserPromptSubmit', prompt='修复登录', prompt_id='p1', transcript_path=str(app_transcript))
        stop_res = self.hook('Stop', prompt_id='p1', transcript_path=str(app_transcript))
        self.assertIsNone(stop_res['output'])
        self.assertIsNone(stop_res['wait'])
        self.assertNotIn('standby_until', self.board.sessions[self.sid])

        captured = {}

        def fake_build(cwd, prompt, **kw):
            captured.update(cwd=cwd, prompt=prompt, **kw)
            return ['/bin/claude', '-p', '--', prompt]

        class FakeRunner:
            def __init__(self, provider, **kw):
                self.provider = provider
                self.root_session_id = kw['root_session_id']
                self.native_session_id = kw['target_native_id']
                self.read_only = kw.get('read_only', False)
                self.latest_text = '已在 CLI 中完成登录修复与测试。'
                self._on_change = kw['on_change']
                self._on_complete = kw['on_complete']
                self.turn_id = kw['turn_id']

            def start(self):
                self._on_change(self.root_session_id, status='running', turn_id=self.turn_id)
                self._on_complete(self)
                self._on_change(self.root_session_id, status='completed', turn_id=self.turn_id)

        with patch.object(cli_turn_runner, 'build_claude_command', side_effect=fake_build), \
                patch.object(cli_turn_runner, 'CliTurnRunner', FakeRunner):
            status, res = self.followup(prompt='加上单元测试', model='opus', effort='xhigh')
        self.assertEqual((status, res['queued']), (202, False))
        self.assertEqual(captured['mode'], 'fork')
        self.assertEqual(captured['source_native_id'], NATIVE)
        self.assertEqual((captured['model'], captured['effort']), ('opus', 'xhigh'))
        # An ordinary board session keeps Claude's own sub-agents, and keeps the stdio control channel in
        # Turbo so AskUserQuestion stays available as a board question card.
        self.assertIs(captured['deny_subagents'], False)
        self.assertIs(captured['stdio_control'], True)

        # Returning to Claude Desktop App injects one-time additionalContext on UserPromptSubmit
        back = self.hook('UserPromptSubmit', prompt='我在 App 里继续调 UI', prompt_id='p2', transcript_path=str(app_transcript))
        injected = back['output']['hookSpecificOutput']['additionalContext']
        self.assertIn('加上单元测试', injected)
        self.assertIn('已在 CLI 中完成登录修复与测试', injected)

        # Next prompt does not re-inject already-synced context
        back2 = self.hook('UserPromptSubmit', prompt='再看下样式', prompt_id='p3', transcript_path=str(app_transcript))
        self.assertIsNone(back2['output'])

    def test_team_worker_followup_cannot_use_claude_native_subagents(self):
        self.start_session()
        self.hook('Stop', prompt_id='p0')
        captured = {}

        def fake_build(cwd, prompt, **kw):
            captured.update(kw)
            raise RuntimeError('stop after build')

        from tatai.hosts.claude import turns as claude_turns
        with patch.object(claude_turns, 'is_team_worker_session', return_value=True), \
                patch.object(cli_turn_runner, 'build_claude_command', side_effect=fake_build):
            self.followup(prompt='继续派单')
        self.assertIs(captured.get('deny_subagents'), True)
        # Team workers stay unattended: no control channel in Turbo.
        self.assertIs(captured.get('stdio_control'), False)

    def test_busy_followup_queues_cancels_and_auto_relays_on_stop(self):
        self.start_session()
        status, res = self.followup()
        self.assertEqual((status, res['queued']), (202, True))
        self.assertEqual(self.state()['status'], 'waiting_session')

        # Duplicate request ID returns duplicate=True; a second distinct message appends to the queue; invalid model returns 400
        dup_status, dup_val = self.followup()
        self.assertEqual((dup_status, dup_val['duplicate']), (202, True))
        st2, res2 = self.followup(request_id='req-00000002')
        self.assertEqual((st2, res2['queued']), (202, True))
        self.assertEqual(len(res2['queued_messages']), 2)
        self.assertEqual(self.call('POST', f'/api/sessions/{self.sid}/followup',
                                   {'prompt': 'x', 'client_request_id': 'req-00000003', 'model': 'gpt-5'})[0], 400)

        # Cancel second queued item by ID, then cancel remaining queued follow-up before Desktop App finishes
        self.assertEqual(self.call('POST', f'/api/sessions/{self.sid}/followup', {'cancel': True, 'request_id': 'req-00000002'})[0], 200)
        self.assertEqual(self.state()['status'], 'waiting_session')
        self.assertEqual(self.call('POST', f'/api/sessions/{self.sid}/followup', {'cancel': True})[0], 200)
        self.assertEqual(self.state()['status'], 'canceled')

        # Queue another follow-up and verify Stop auto-launches CliTurnRunner
        started = threading.Event()
        with patch.object(cli_turn_runner, 'build_claude_command', return_value=['/bin/claude', '-p', '--', 'x']), \
                patch.object(cli_turn_runner, 'CliTurnRunner') as runner_cls:
            runner_cls.return_value.start.side_effect = started.set
            self.followup(request_id='req-00000009')
            self.hook('Stop', prompt_id='p1')
            self.assertTrue(started.wait(timeout=2.0))

    def test_desktop_ignores_approvals_and_questions_while_cli_runner_routes_questions_to_root(self):
        self.start_session()
        self.assertIsNone(self.hook('PermissionRequest', tool_name='Bash', tool_input={'command': 'ls'})['wait'])
        self.assertIsNone(self.hook('PreToolUse', tool_name='AskUserQuestion',
                                    tool_input={'questions': [{'question': 'Q?', 'options': []}]})['wait'])

        # Child CLI continuation routes AskUserQuestion to root session `self.sid`
        child_native = '77777777-8888-4999-8aaa-bbbbbbbbbbbb'
        cli_continuations.bind_child(self.sid, 'claude', child_native, mode='fork', cwd='/work/demo')
        tool_input = {'questions': [
            None,
            {'question': '你喜欢哪些颜色？', 'multiSelect': True, 'options': [{'label': '红色'}, {'label': '蓝色'}]},
            {'question': '你最喜欢的动物？', 'options': [{'label': '猫', 'description': '喵'}]},
        ]}
        q_res = self.call('POST', '/internal/claude-hooks', {
            'hook_event_name': 'PreToolUse',
            'session_id': child_native,
            'cwd': '/work/demo',
            'cliRunner': True,
            'rootSessionId': self.sid,
            'tool_name': 'AskUserQuestion',
            'tool_input': tool_input,
        }, plugin=True)[1]
        self.assertEqual(q_res['session_id'], self.sid)
        wait = q_res['wait']
        groups = self.call('GET', f'/api/sessions/{self.sid}/questions', local=False)[1]['pending']
        self.assertEqual(len(groups), 1)
        group = groups[0]
        self.assertEqual([q['id'] for q in group['questions']], ['q1', 'q2'])
        self.assertIn('可多选', group['questions'][0]['question'])

        status, value = self.call('POST', f'/api/sessions/{self.sid}/questions', {
            'question_id': group['id'],
            'turn_id': group['turn_id'],
            'answers': {'q1': '红色, 蓝色', 'q2': '熊猫'},
            'client_request_id': 'ans-00000001',
        }, local=False)
        self.assertEqual((status, value['ok']), (200, True))
        output = self.poll(wait['ticket'])['output']['hookSpecificOutput']
        self.assertEqual(output['permissionDecision'], 'allow')
        self.assertEqual(output['updatedInput']['answers'], {'你喜欢哪些颜色？': '红色, 蓝色', '你最喜欢的动物？': '熊猫'})

    def test_question_replay_and_timeout_in_cli_runner(self):
        self.start_session()
        wait = self.hook('PreToolUse', cliRunner=True, tool_name='AskUserQuestion',
                         tool_input={'questions': [{'question': '要上传吗？', 'options': [{'label': '确认'}]}]})['wait']
        waits = claude_state.claude_waits(self.board)
        waits.tickets[wait['ticket']]['deadline'] = time.time() - 1
        value = self.poll(wait['ticket'])
        self.assertTrue(value['done'])
        self.assertEqual(value['output']['hookSpecificOutput']['permissionDecision'], 'deny')

        # Board restart replay support
        wait2 = self.hook('PreToolUse', cliRunner=True, tool_name='AskUserQuestion',
                          tool_input={'questions': [{'question': 'Q?', 'options': [{'label': 'A'}]}]})['wait']
        self.board.claude_waits = cf.Waits()
        replay = self.call('POST', '/internal/claude-hooks/wait', {'ticket': wait2['ticket'], 'replay': True}, plugin=True)[1]
        self.assertEqual(replay, {'done': True, 'output': None, 'lost': True})

    def test_confirm_before_execution_flow_via_cli_runner(self):
        self.start_session()
        self.hook('Stop', prompt_id='p1')
        self.settings(enabled=True)
        prompts = []
        read_only_flags = []

        def fake_build(cwd, prompt, **kw):
            prompts.append(prompt)
            read_only_flags.append(kw.get('read_only'))
            return ['/bin/claude', '-p', '--', prompt]

        with patch.object(cli_turn_runner, 'build_claude_command', side_effect=fake_build), \
                patch.object(cli_turn_runner, 'CliTurnRunner'):
            self.followup(prompt='重构登录模块')
            self.assertIn('请先理解并复述', prompts[-1])
            self.assertTrue(read_only_flags[-1])

            denied = self.hook('PreToolUse', cliRunner=True, tool_name='Bash', tool_input={'command': 'ls'})['output']
            self.assertEqual(denied['hookSpecificOutput']['permissionDecision'], 'deny')

            self.board.update_followup(self.sid, status='completed')
            state = self.state()
            self.assertEqual((state['status'], state['confirmation_pending']), ('completed', True))

            status, _ = self.call('POST', f'/api/sessions/{self.sid}/confirmation/resolve', {'decision': 'confirm'})
            self.assertEqual(status, 202)
            self.assertNotIn('请先理解并复述', prompts[-1])
            self.assertFalse(read_only_flags[-1])
            self.assertIsNone(self.hook('PreToolUse', cliRunner=True, tool_name='Bash', tool_input={'command': 'ls'})['output'])


class GatewayContractTests(unittest.TestCase):
    def test_gateway_never_forwards_user_agent(self):
        seen = {}

        class Upstream(BaseHTTPRequestHandler):
            def log_message(self, *args):
                return

            def do_PUT(self):
                seen.update(self.headers.items())
                self.rfile.read(int(self.headers.get('Content-Length', 0)))
                body = b'{}'
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        upstream = ThreadingHTTPServer(('127.0.0.1', 0), Upstream)
        threading.Thread(target=upstream.serve_forever, daemon=True).start()
        self.addCleanup(upstream.server_close)
        self.addCleanup(upstream.shutdown)
        token = 'A' * 16
        with tempfile.TemporaryDirectory() as tmp:
            hash_file = Path(tmp) / 'access.sha256'
            hash_file.write_text(hashlib.sha256(token.encode()).hexdigest())
            env = {'BOARD_TOKEN_HASH_FILE': str(hash_file), 'BOARD_TUNNEL_PORT': str(upstream.server_port),
                   'BOARD_PUBLIC_ORIGINS': 'https://gw.test', 'BOARD_BASE_PATH': '/condex-mini'}
            with patch.dict(os.environ, env):
                sys.modules.pop('remote_gateway', None)
                gateway_module = importlib.import_module('remote_gateway')
            gateway = gateway_module.Gateway(('127.0.0.1', 0), gateway_module.Handler)
            threading.Thread(target=gateway.serve_forever, daemon=True).start()
            self.addCleanup(gateway.server_close)
            self.addCleanup(gateway.shutdown)
            req = request.Request(f'http://127.0.0.1:{gateway.server_port}/condex-mini/api/sessions/{"0" * 8}-0000-0000-0000-{"0" * 12}/confirmation',
                                  b'{"enabled": true}', {
                                      'Host': 'gw.test', 'Origin': 'https://gw.test', 'Content-Type': 'application/json',
                                      'Cookie': 'board_access=' + token, 'User-Agent': 'Mozilla/5.0 (iPhone)'}, method='PUT')
            with request.urlopen(req, timeout=5) as response:
                self.assertEqual(response.status, 200)
        self.assertTrue(seen)
        self.assertNotIn('User-Agent', seen)
        self.assertEqual(seen.get('Origin'), 'http://127.0.0.1:50544')


class HookClientBudgetTests(unittest.TestCase):
    def test_only_ask_user_question_gets_a_long_budget_and_stop_never_blocks(self):
        sys.path.insert(0, str(ROOT / 'plugins/session-board-claude/scripts'))
        import claude_hook_client as client
        self.assertEqual(
            client.budget(json.dumps({'hook_event_name': 'PreToolUse', 'tool_name': 'AskUserQuestion'}).encode()),
            client.LONG_TIMEOUT,
        )
        for event in [
            {'hook_event_name': 'Stop'},
            {'hook_event_name': 'PermissionRequest'},
            {'hook_event_name': 'PreToolUse', 'tool_name': 'Bash'},
            {'hook_event_name': 'PostToolUse'},
            {'hook_event_name': 'UserPromptSubmit'},
        ]:
            self.assertEqual(client.budget(json.dumps(event).encode()), client.SHORT_TIMEOUT, event)
        self.assertEqual(client.budget(b'not json'), client.SHORT_TIMEOUT)
        hooks = json.loads((ROOT / 'plugins/session-board-claude/hooks/hooks.json').read_text())['hooks']
        self.assertLessEqual(hooks['Stop'][0]['hooks'][0]['timeout'], 15)


if __name__ == '__main__':
    unittest.main()
