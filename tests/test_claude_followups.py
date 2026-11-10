"""Claude follow-ups (P2) and away mode (P3) through the real loopback handlers."""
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
import unittest
from unittest.mock import patch
from urllib import error, request

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import claude_followups as cf
import claude_hook_dispatch
import claude_sessions
import confirmation_gate
import server
import session_hosts as hosts

NATIVE = '2b3c4d5e-0000-4000-8000-0000000000bb'
LOCAL = f'http://127.0.0.1:{server.PORT}'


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
                (server, 'DATA_DIR', self.root), (server, 'FOLLOWUP_REQUESTS_FILE', self.root / 'followup-requests.json'),
                (confirmation_gate, 'DATA_DIR', self.root),
                (confirmation_gate, 'SETTINGS_FILE', self.root / 'confirmation-settings.json'),
                (confirmation_gate, 'PENDING_FILE', self.root / 'confirmation-pending.json'),
                (confirmation_gate, 'LOCK_FILE', self.root / '.confirmation.lock')]:
            p = patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)
        board = ThreadingHTTPServer(('127.0.0.1', 0), server.Handler)
        board.token = 'test-token'
        board.lock = threading.RLock()
        board.transcript_lock = threading.Lock()
        board.sessions, board.excluded_sessions, board.transcripts = {}, set(), {}
        board.claude_transcripts, board.followups, board.rollout_paths, board.followup_requests = {}, {}, {}, {}
        board.update_followup = types.MethodType(server.Board.update_followup, board)
        board.record_followup_request = types.MethodType(server.Board.record_followup_request, board)
        self.board = board
        self.thread = threading.Thread(target=board.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.stop)
        self.sid = hosts.canonical('claude', NATIVE)

    def stop(self):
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
            headers['Origin'] = LOCAL  # the gateway rewrites remote Origins to this too
            # urllib adds its own User-Agent unless one is given; the gateway sends none.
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
        return self.call('POST', f'/api/sessions/{self.sid}/followup',
                         {'prompt': prompt, 'client_request_id': request_id}, **kw)

    def state(self):
        return self.call('GET', f'/api/sessions/{self.sid}/followup')[1]['followup']

    def settings(self, local=True, **values):
        return self.call('PUT', f'/api/sessions/{self.sid}/confirmation', values, local=local)

    def start_session(self):
        self.hook('UserPromptSubmit', prompt='修复登录', prompt_id='p1')

    # ------------------------------------------------------------- P2 delivery

    def test_followup_queued_while_running_is_delivered_at_turn_end_and_completed(self):
        self.start_session()
        status, value = self.followup()
        self.assertEqual(status, 202)
        self.assertEqual(self.state()['status'], 'waiting_session')
        self.assertIn('当前这一轮结束时送达', self.state()['notice'])
        result = self.hook('Stop', stop_hook_active=False, last_assistant_message='第一轮完成')
        self.assertEqual(result['output'], {'decision': 'block', 'reason': '【看板追问】\n继续做下一步'})
        self.assertEqual(self.board.sessions[self.sid]['status'], 'running')
        self.assertEqual(self.state()['status'], 'running')
        self.assertIsNone(self.hook('Stop', stop_hook_active=True, last_assistant_message='追问完成')['output'])
        self.assertEqual(self.state()['status'], 'completed')
        task = self.board.sessions[self.sid]
        self.assertEqual((task['status'], task['app_unread']), ('completed', True))

    def test_idle_session_waits_for_its_next_turn_and_is_never_injected_into_prompts(self):
        self.start_session()
        self.hook('Stop', last_assistant_message='完成')
        self.followup()
        self.assertIn('会话已空闲', self.state()['notice'])
        self.assertIsNone(self.hook('UserPromptSubmit', prompt='我在 App 里继续')['output'])
        self.assertEqual(self.state()['status'], 'waiting_session')
        self.assertEqual(self.hook('Stop', last_assistant_message='好')['output']['decision'], 'block')

    def test_unproven_delivery_becomes_uncertain_and_is_never_resent(self):
        self.start_session()
        self.followup()
        self.hook('Stop')
        self.assertIsNone(self.hook('Stop', stop_hook_active=False)['output'])
        state = self.state()
        self.assertEqual(state['status'], 'failed')
        self.assertIn('不确定', state['error'])
        self.assertIsNone(cf.open_request(self.sid))
        self.assertIsNone(self.hook('Stop')['output'])

    def test_duplicate_and_concurrent_followups(self):
        self.start_session()
        self.assertEqual(self.followup()[0], 202)
        status, value = self.followup()
        self.assertEqual((status, value['duplicate']), (202, True))
        self.assertEqual(self.followup(request_id='req-00000002')[0], 409)
        self.assertEqual(self.call('POST', f'/api/sessions/{self.sid}/followup',
                                   {'prompt': 'x', 'client_request_id': 'req-00000003', 'model': 'gpt'})[0], 400)

    def test_cancel_only_before_delivery(self):
        self.start_session()
        self.followup()
        status, _ = self.call('POST', f'/api/sessions/{self.sid}/followup', {'cancel': True})
        self.assertEqual(status, 200)
        self.assertEqual(self.state()['status'], 'canceled')
        self.assertIsNone(self.hook('Stop')['output'])
        self.followup(request_id='req-00000009')
        self.hook('Stop')  # delivered now
        self.assertEqual(self.call('POST', f'/api/sessions/{self.sid}/followup', {'cancel': True})[0], 409)

    # ------------------------------------------------------------- P2 standby

    def test_standby_holds_the_turn_and_delivers_a_followup_immediately(self):
        self.start_session()
        status, value = self.settings(standby_minutes=15)
        self.assertEqual((status, value['standby_minutes']), (200, 15))
        result = self.hook('Stop', last_assistant_message='完成')
        self.assertIsNone(result['output'])
        ticket = result['wait']['ticket']
        self.assertEqual(result['wait']['kind'], 'standby')
        self.assertIn('standby_until', self.board.sessions[self.sid])
        self.assertEqual(self.poll(ticket), {'done': False, 'output': None})
        self.followup()
        self.assertIn('待命中', self.state()['notice'])
        value = self.poll(ticket)
        self.assertTrue(value['done'])
        self.assertEqual(value['output']['decision'], 'block')
        self.assertEqual(self.board.sessions[self.sid]['status'], 'running')
        self.assertNotIn('standby_until', self.board.sessions[self.sid])

    def test_standby_dropped_by_new_prompt_or_dead_hook_keeps_the_followup_queued(self):
        self.start_session()
        self.settings(standby_minutes=5)
        ticket = self.hook('Stop')['wait']['ticket']
        self.hook('UserPromptSubmit', prompt='我直接在 App 输入了')
        self.assertEqual(self.poll(ticket), {'done': True, 'output': None})
        ticket = self.hook('Stop')['wait']['ticket']
        with patch.object(cf, 'WAIT_POLL_GRACE', -1):
            self.assertEqual(self.poll(ticket), {'done': True, 'output': None})
        self.followup()
        self.assertEqual(cf.open_request(self.sid)['state'], 'queued')

    def test_standby_choices_are_bounded(self):
        self.start_session()
        self.assertEqual(self.settings(standby_minutes=61)[0], 400)
        self.assertEqual(self.settings(standby_minutes=0)[1]['standby_minutes'], 0)
        self.assertIsNone(self.hook('Stop')['wait'])

    # ------------------------------------------------------------- P3 away mode

    def test_without_away_mode_the_app_handles_approvals_and_questions(self):
        self.start_session()
        self.assertIsNone(self.hook('PermissionRequest', tool_name='Bash', tool_input={'command': 'ls'})['wait'])
        self.assertIsNone(self.hook('PreToolUse', tool_name='AskUserQuestion',
                                    tool_input={'questions': [{'question': 'Q?', 'options': []}]})['wait'])

    def test_remote_can_only_decline_unless_remote_allow_was_enabled_locally(self):
        self.start_session()
        self.settings(away=True)
        wait = self.hook('PermissionRequest', tool_name='Bash', tool_input={'command': 'rm -rf build', 'description': '清理'})['wait']
        state = self.call('GET', f'/api/sessions/{self.sid}/followup', local=False)[1]['followup']
        self.assertEqual(state['status'], 'needs_approval')
        self.assertIn('rm -rf build', state['approval']['detail'])
        self.assertFalse(state['approval']['can_accept'])
        status, value = self.call('POST', f'/api/sessions/{self.sid}/approval', {'decision': 'accept'}, local=False)
        self.assertEqual(status, 403)
        self.assertEqual(self.poll(wait['ticket'])['done'], False)
        self.assertEqual(self.settings(local=False, remote_allow=True)[0], 403)
        self.assertEqual(self.call('POST', f'/api/sessions/{self.sid}/approval', {'decision': 'decline'}, local=False)[0], 200)
        value = self.poll(wait['ticket'])
        self.assertEqual(value['output']['hookSpecificOutput']['decision']['behavior'], 'deny')
        self.assertTrue((self.root / 'claude-remote-decisions.log').read_text().count('"via": "remote"'), 1)
        # Enabled on this Mac, a relayed approval may now allow.
        self.assertTrue(self.settings(remote_allow=True)[1]['remote_allow'])
        wait = self.hook('PermissionRequest', tool_name='ExitPlanMode', tool_input={'plan': '# 计划\n1. 做事'})['wait']
        detail = self.call('GET', f'/api/sessions/{self.sid}/followup', local=False)[1]['followup']['approval']
        self.assertIn('批准计划', detail['detail'])
        self.assertTrue(detail['can_accept'])
        self.assertEqual(self.call('POST', f'/api/sessions/{self.sid}/approval', {'decision': 'accept'}, local=False)[0], 200)
        self.assertEqual(self.poll(wait['ticket'])['output']['hookSpecificOutput']['decision'], {'behavior': 'allow'})
        # Leaving away mode turns remote allow off as well.
        self.assertFalse(self.settings(away=False)[1]['remote_allow'])

    def test_remote_answers_fill_ask_user_question(self):
        self.start_session()
        self.settings(away=True, local=False)
        tool_input = {'questions': [
            {'question': '你喜欢哪些颜色？', 'multiSelect': True, 'options': [{'label': '红色'}, {'label': '蓝色'}]},
            {'question': '你最喜欢的动物？', 'options': [{'label': '猫', 'description': '喵'}]}]}
        wait = self.hook('PreToolUse', tool_name='AskUserQuestion', tool_input=tool_input)['wait']
        groups = self.call('GET', f'/api/sessions/{self.sid}/questions', local=False)[1]['pending']
        self.assertEqual(len(groups), 1)
        group = groups[0]
        self.assertEqual([q['id'] for q in group['questions']], ['q0', 'q1'])
        self.assertIn('可多选', group['questions'][0]['question'])
        self.assertEqual(self.call('POST', f'/api/sessions/{self.sid}/questions',
                                   {'question_id': group['id'], 'turn_id': group['turn_id'], 'answers': {'q0': '红色'}},
                                   local=False)[0], 400)
        status, value = self.call('POST', f'/api/sessions/{self.sid}/questions',
                                  {'question_id': group['id'], 'turn_id': group['turn_id'],
                                   'answers': {'q0': '红色, 蓝色', 'q1': '熊猫'}, 'client_request_id': 'ans-00000001'},
                                  local=False)
        self.assertEqual((status, value['ok']), (200, True))
        output = self.poll(wait['ticket'])['output']['hookSpecificOutput']
        self.assertEqual(output['permissionDecision'], 'allow')
        self.assertEqual(output['updatedInput']['answers'], {'你喜欢哪些颜色？': '红色, 蓝色', '你最喜欢的动物？': '熊猫'})
        self.assertEqual(output['updatedInput']['questions'], tool_input['questions'])

    def test_unanswered_wait_times_out_to_the_app(self):
        self.start_session()
        self.settings(away=True)
        with patch.object(cf, 'DECISION_TIMEOUT', -1):
            wait = self.hook('PermissionRequest', tool_name='Bash', tool_input={'command': 'ls'})['wait']
        self.assertEqual(self.poll(wait['ticket']), {'done': True, 'output': None})

    # ------------------------------------------------------------- confirmation

    def test_confirm_before_execution_flow(self):
        self.start_session()
        self.settings(enabled=True)
        self.followup(prompt='重构登录模块')
        output = self.hook('Stop')['output']
        self.assertIn('请先理解并复述', output['reason'])
        denied = self.hook('PreToolUse', tool_name='Bash', tool_input={'command': 'ls'})['output']
        self.assertEqual(denied['hookSpecificOutput']['permissionDecision'], 'deny')
        self.hook('Stop', stop_hook_active=True, last_assistant_message='我理解的需求是……确认吗？')
        state = self.state()
        self.assertEqual((state['status'], state['confirmation_pending']), ('completed', True))
        status, _ = self.call('POST', f'/api/sessions/{self.sid}/confirmation/resolve', {'decision': 'confirm'})
        self.assertEqual(status, 202)
        output = self.hook('UserPromptSubmit', prompt='x') and self.hook('Stop')['output']
        self.assertEqual(output['reason'], '【看板追问】\n重构登录模块')
        self.assertIsNone(self.hook('PreToolUse', tool_name='Bash', tool_input={'command': 'ls'})['output'])


class GatewayContractTests(unittest.TestCase):
    def test_gateway_never_forwards_user_agent(self):
        """server.Handler.from_local_browser relies on this to keep remote allow local-only."""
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
                                  b'{"remote_allow": true}', {
                                      'Host': 'gw.test', 'Origin': 'https://gw.test', 'Content-Type': 'application/json',
                                      'Cookie': 'board_access=' + token, 'User-Agent': 'Mozilla/5.0 (iPhone)'}, method='PUT')
            with request.urlopen(req, timeout=5) as response:
                self.assertEqual(response.status, 200)
        self.assertTrue(seen)
        self.assertNotIn('User-Agent', seen)
        self.assertEqual(seen.get('Origin'), 'http://127.0.0.1:50544')


class HookClientBudgetTests(unittest.TestCase):
    def test_only_holding_events_get_a_long_budget(self):
        sys.path.insert(0, str(ROOT / 'plugins/session-board-claude/scripts'))
        import claude_hook_client as client
        long_events = [{'hook_event_name': 'Stop'}, {'hook_event_name': 'PermissionRequest'},
                       {'hook_event_name': 'PreToolUse', 'tool_name': 'AskUserQuestion'}]
        for event in long_events:
            self.assertEqual(client.budget(json.dumps(event).encode()), client.LONG_TIMEOUT, event)
        for event in [{'hook_event_name': 'PreToolUse', 'tool_name': 'Bash'}, {'hook_event_name': 'PostToolUse'},
                      {'hook_event_name': 'UserPromptSubmit'}]:
            self.assertEqual(client.budget(json.dumps(event).encode()), client.SHORT_TIMEOUT, event)
        self.assertEqual(client.budget(b'not json'), client.SHORT_TIMEOUT)
        hooks = json.loads((ROOT / 'plugins/session-board-claude/hooks/hooks.json').read_text())['hooks']
        self.assertGreater(hooks['Stop'][0]['hooks'][0]['timeout'], client.LONG_TIMEOUT)


if __name__ == '__main__':
    unittest.main()
