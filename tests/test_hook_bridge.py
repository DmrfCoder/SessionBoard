"""Policy merging, team isolation and transport failure cases for Tower's Hook gateway."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import socket
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

from tatai import paths
from tatai.core import hook_bridge, teams

ROOT = 'root-session'
WORKER = 'reviewer-session'


class HookBridgeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data = Path(tmp.name)
        patcher = patch.object(paths, 'DATA_DIR', self.data)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.board = SimpleNamespace(lock=threading.RLock(), sessions={}, followups={})

    def event(self, name, **fields):
        return {'hook_event_name': name, 'provider': 'codex', 'session_id': ROOT, **fields}

    def apply(self, event, local=None):
        return hook_bridge.merge_output(event, local, hook_bridge.request_policy(self.board, event))

    def enable_team(self):
        cfg = next(p for p in teams.default_seed_presets() if p['id'] == 'smart-hub')
        team = teams.enable_team_session(ROOT, cfg)
        coord = team['coordinator_role']
        teams.bind_worker_session(ROOT, coord, ROOT, 'codex')
        teams.bind_worker_session(ROOT, 'verifier', WORKER, 'codex')
        teams.update_team_state(ROOT, status='running', turn_read_only=True, turn_id='workflow-run')

    def test_context_merge_all_native_shapes_and_normalized_payload(self):
        self.board.sessions[ROOT] = {'cwd': '/workspace', 'model': 'model-name'}
        event = self.event('UserPromptSubmit', prompt='检查拓扑', native_session_id='native', turn_id='host-turn')
        local = {'hookSpecificOutput': {'hookEventName': 'UserPromptSubmit', 'additionalContext': 'Tower context'}}
        with patch.object(hook_bridge.archive_bridge, '_post_json', return_value={'additionalContext': 'LarkAI context'}) as post:
            self.assertEqual(self.apply(event, local)['hookSpecificOutput']['additionalContext'], 'Tower context\n\nLarkAI context')
            route, payload = post.call_args.args
            self.assertEqual(route, '/api/hooks/policy')
            self.assertEqual(payload['root_session_id'], ROOT)
            self.assertEqual(payload['native_session_id'], 'native')
            self.assertEqual(payload['turn_id'], 'host-turn')
            self.assertEqual(payload['cwd'], '/workspace')
            self.assertEqual(payload['model'], 'model-name')
            self.assertFalse(payload['is_team_session'])
            self.assertFalse(payload['subagent'])
            self.assertFalse(payload['is_child_continuation'])
            self.assertEqual(post.call_args.kwargs['timeout'], 1.2)
            existing = {'systemMessage': {'systemMessage': 'Tower context'}}
            agy = self.event('PreInvocation', provider='antigravity')
            merged = self.apply(agy, {'injectSteps': [existing]})
            self.assertEqual(merged['injectSteps'], [existing, {'systemMessage': {'systemMessage': 'LarkAI context'}}])
            for unsupported in ('PreToolUse', 'Stop'):
                ev = self.event(unsupported, provider='antigravity', tool_name='read_file')
                out = self.apply(ev, {'decision': 'allow'})
                self.assertNotIn('injectSteps', out)
                self.assertEqual(out, {'decision': 'allow'})

    def test_pre_tool_union_and_offline_read_only(self):
        edit = self.event('PreToolUse', tool_name='functions.apply_patch')
        tower_deny = {'hookSpecificOutput': {'permissionDecision': 'deny', 'permissionDecisionReason': 'Tower'}}
        with patch.object(hook_bridge.archive_bridge, '_post_json', return_value={'decision': 'allow'}):
            self.assertEqual(self.apply(edit, tower_deny), tower_deny)
        with patch.object(hook_bridge.archive_bridge, '_post_json', return_value={'decision': 'deny', 'reason': 'LarkAI'}) as post:
            self.assertEqual(self.apply(edit)['hookSpecificOutput']['permissionDecisionReason'], 'LarkAI')
            self.assertEqual(post.call_args.kwargs['timeout'], 1.5)
        self.enable_team()
        with patch.object(hook_bridge.archive_bridge, '_post_json', return_value=None):
            for session, provider, tool in [(ROOT, 'codex', 'apply_patch'), (WORKER, 'antigravity', 'write_to_file'),
                                             (WORKER, 'claude', 'Bash'), (WORKER, 'trae', 'exec_command')]:
                read_only_event = self.event('PreToolUse', session_id=session, provider=provider, tool_name=tool)
                out = self.apply(read_only_event)
                self.assertEqual(out.get('decision') or out['hookSpecificOutput']['permissionDecision'], 'deny')
            self.assertIsNone(self.apply(self.event('PreToolUse', tool_name='read_file')))
            teams.update_team_state(ROOT, status='idle', turn_read_only=False)
            self.assertIsNone(self.apply(edit))

    def test_antigravity_tool_hooks_filter_invocation_only_fields(self):
        illegal = {'injectSteps': [{'systemMessage': {'systemMessage': 'internal'}}],
                   'terminationBehavior': 'terminate'}
        cases = (
            ({}, {'decision': 'allow'}),
            ({'context': 'next invocation only'}, {'decision': 'allow'}),
            ({'context': 'internal', 'block': 'blocked'}, {'decision': 'deny', 'reason': 'blocked'}),
            ({'context': 'internal', 'stop_reason': 'stop'}, {'decision': 'deny', 'reason': 'stop'}),
        )
        for policy, expected in cases:
            with self.subTest(policy=policy):
                pre = self.event('PreToolUse', provider='antigravity')
                self.assertEqual(hook_bridge.merge_output(pre, {'decision': 'allow', **illegal}, policy), expected)
                post = self.event('PostToolUse', provider='antigravity')
                self.assertEqual(hook_bridge.merge_output(post, illegal, policy), {})
        with patch.object(hook_bridge.archive_bridge, '_post_json',
                          return_value={'continue': False, 'stopReason': 'restore failed'}):
            self.assertEqual(self.apply(pre, {'decision': 'allow', **illegal}),
                             {'decision': 'deny', 'reason': 'restore failed'})

        for name in ('PreInvocation', 'Stop'):
            ev = self.event(name, provider='antigravity')
            self.assertEqual(hook_bridge.merge_output(ev, illegal, {}), illegal)

    def test_online_shell_policy_and_local_file_gate(self):
        self.enable_team()
        shell = self.event('PreToolUse', session_id=WORKER, tool_name='Bash',
                           tool_input={'command': 'git status --short'})
        edit = self.event('PreToolUse', session_id=WORKER, tool_name='Edit')
        with patch.object(hook_bridge.archive_bridge, '_post_json', return_value={'ok': True, 'output': {}}):
            self.assertIsNone(self.apply(shell))
            self.assertEqual(self.apply(edit)['hookSpecificOutput']['permissionDecision'], 'deny')
        with patch.object(hook_bridge.archive_bridge, '_post_json', return_value={
            'ok': True, 'output': {'decision': 'deny', 'reason': '写入命令'},
        }):
            self.assertEqual(self.apply(shell)['hookSpecificOutput']['permissionDecisionReason'], '写入命令')
        for invalid in (None, {}, {'ok': True, 'output': None}, {'ok': False},
                        {'ok': True, 'output': {'hookSpecificOutput': {}}}):
            with self.subTest(invalid=invalid), patch.object(hook_bridge.archive_bridge, '_post_json', return_value=invalid):
                self.assertEqual(self.apply(shell)['hookSpecificOutput']['permissionDecision'], 'deny')
                self.assertEqual(self.apply(edit)['hookSpecificOutput']['permissionDecision'], 'deny')

    def test_native_runner_reuses_readonly_policy_and_fails_closed(self):
        self.board.sessions[ROOT] = {'provider': 'claude', 'native_session_id': ROOT}
        args = (self.board, ROOT, 'claude', ROOT, 'Bash', {'command': 'git status'})
        with patch.object(hook_bridge.archive_bridge, '_post_json', return_value={'ok': True, 'output': {}}) as post:
            self.assertIsNone(hook_bridge.runner_read_only_denial(*args))
            self.assertTrue(post.call_args.args[1]['workflow_read_only'])
        with patch.object(hook_bridge.archive_bridge, '_post_json', return_value=None):
            self.assertIsNotNone(hook_bridge.runner_read_only_denial(*args))
        with patch.object(hook_bridge.cli_continuations, 'root_for_child',
                          side_effect=lambda sid, provider: ROOT if sid == 'cli-native' else None), \
                patch.object(hook_bridge.archive_bridge, '_post_json', return_value={'ok': True, 'output': {}}) as post:
            self.assertIsNone(hook_bridge.runner_read_only_denial(
                self.board, ROOT, 'antigravity', 'cli-native', 'run_command', {'command': 'git status'}))
            self.assertTrue(post.call_args.args[1]['is_child_continuation'])

    def test_stop_skips_background_and_reports_board_interrupt(self):
        with patch.object(hook_bridge.archive_bridge, '_post_json', return_value={'ok': True, 'output': {}}) as post:
            self.assertEqual(hook_bridge.request_policy(self.board, self.event('Stop', fully_idle=False)), {})
            post.assert_not_called()
            for key in ('board_stopped', 'user_canceled'):
                with self.subTest(key=key):
                    event = self.event('Stop', **{key: True})
                    self.assertEqual(hook_bridge.request_policy(self.board, event), {})
                    self.assertEqual(post.call_args.args[1]['hook_event_name'], 'Interrupt')
                    self.assertEqual(event['hook_event_name'], 'Stop')

    def test_stop_is_only_enforced_on_coordinator(self):
        self.enable_team()
        with patch.object(hook_bridge.archive_bridge, '_post_json', return_value={'decision': 'block', 'reason': '未提交'}) as post:
            self.assertEqual(self.apply(self.event('Stop')), {'decision': 'block', 'reason': '未提交'})
            self.assertTrue(post.call_args.args[1]['is_coordinator'])
            self.assertIsNone(self.apply(self.event('Stop', session_id=WORKER)))
            worker_payload = post.call_args.args[1]
            self.assertFalse(worker_payload['is_coordinator'])
            self.assertEqual(worker_payload['team_role_id'], 'verifier')
            self.assertEqual(worker_payload['root_session_id'], ROOT)
            self.assertTrue(worker_payload['team_turn_read_only'])
            self.assertIsNone(self.apply(self.event('Stop', subagent=True)))

    def test_authenticated_transport_and_fail_open(self):
        records = []

        class Service(BaseHTTPRequestHandler):
            def do_POST(self):
                records.append((self.path, self.headers['X-Board-Token'],
                                json.loads(self.rfile.read(int(self.headers['Content-Length'])))))
                if len(records) > 1:
                    self.send_response(302)
                    self.send_header('Location', f'http://127.0.0.1:{self.server.server_port}/redirect')
                    self.end_headers()
                    return
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"additionalContext":"connected"}')

            def log_message(self, *args):
                pass

        (self.data / 'token').write_text('local-test-token')
        with ThreadingHTTPServer(('127.0.0.1', 0), Service) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            env = {'LARKAI_BACKEND_URL': f'http://127.0.0.1:{server.server_port}',
                   'LARKAI_DATA_DIR': str(self.data), 'LARKAI_HOOK_BRIDGE_DISABLED': '0'}
            event = self.event('SessionStart')
            try:
                with patch.dict('os.environ', env):
                    self.assertEqual(self.apply(event)['hookSpecificOutput']['additionalContext'], 'connected')
                    self.assertEqual(records[0][:2], ('/api/hooks/policy', 'local-test-token'))
                    self.assertIsNone(self.apply(event))  # 302 must not transmit another request
                with patch.dict('os.environ', dict(env, LARKAI_HOOK_BRIDGE_DISABLED='1')):
                    self.assertIsNone(self.apply(event))
                self.assertEqual(len(records), 2)
            finally:
                server.shutdown()
                thread.join(2)
        with socket.socket() as closed_port:
            closed_port.bind(('127.0.0.1', 0))
            with patch.dict('os.environ', dict(env, LARKAI_BACKEND_URL=f'http://127.0.0.1:{closed_port.getsockname()[1]}')):
                original = {'decision': 'allow'}
                self.assertIs(self.apply(self.event('Stop'), original), original)
