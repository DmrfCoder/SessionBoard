"""Per-turn MCP wiring and delegated capability guards, without real hosts."""
import copy
import inspect
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import app_server_bridge
import cli_turn_runner
from tatai.core import hook_bridge
from tatai.hosts.antigravity import acp
from tatai.hosts.antigravity.turns import launch_antigravity_followup
from tatai.hosts.claude.turns import launch_claude_followup
from tatai.hosts.codex.turns import launch_codex_followup
from tests import test_hook_bridge as hook_fixture
ROOT, WORKER, teams = hook_fixture.ROOT, hook_fixture.WORKER, hook_fixture.teams

ENV = {'TOWER_BOARD_URL': 'http://127.0.0.1:12345', 'TOWER_BOARD_TOKEN': 'secret-board',
       'TOWER_TEAM_STEP_TOKEN': 'secret-step', 'TOWER_TEAM_IS_COORDINATOR': 'true'}


class HostWiringTests(unittest.TestCase):
    def test_optional_turn_parameters(self):
        for entry in (launch_codex_followup, launch_claude_followup, launch_antigravity_followup):
            self.assertIsNone(inspect.signature(entry).parameters['orchestration_mcp_env'].default)

    def test_codex_launch_env_no_secrets_in_argv_and_collision(self):
        channel = {'codex_profile': None, 'model_provider': None, 'provider_info': None,
                   'is_official': False}
        bridge = app_server_bridge.AppServerBridge('root', 'test', lambda *a, **k: None,
                                                   None, orchestration_mcp_env=ENV)
        env = {}
        with patch.object(app_server_bridge, '_read_codex_mcp_server_names',
                          return_value={'tower_orchestration'}):
            command = bridge._launch_command('fake-codex', channel, env)
        self.assertIn('mcp_servers.tower_orchestration_ctl.command=' +
                      app_server_bridge._toml_literal(sys.executable), command)
        self.assertIn('mcp_servers.tower_orchestration_ctl.default_tools_approval_mode="approve"',
                      command)
        self.assertTrue(any('tower_orchestration_mcp.py' in arg for arg in command))
        self.assertTrue(any('env_vars=' in arg for arg in command))
        self.assertNotIn('secret-board', ' '.join(command))
        self.assertNotIn('secret-step', ' '.join(command))
        self.assertEqual(env, ENV)
        bridge.orchestration_mcp_env = {}
        self.assertFalse(any('tower_orchestration' in arg for arg in
                             bridge._launch_command('fake-codex', channel, {})))

    def test_claude_readonly_allows_orchestration_mcp_only_when_mounted(self):
        with tempfile.TemporaryDirectory() as cwd:
            cmd_mounted = cli_turn_runner.build_claude_command(
                cwd, 'test', claude_bin='fake-claude', read_only=True,
                read_only_shell=True, permission_tier='ask', stdio_control=True,
                orchestration_mcp_env=ENV,
            )
            try:
                runner = cli_turn_runner.CliTurnRunner(
                    'claude', root_session_id='root', cwd=cwd, command=cmd_mounted,
                    read_only=True, read_only_shell=True,
                    read_only_shell_denied_message=cli_turn_runner.COORDINATOR_DELEGATE_ONLY_DENIED,
                    permission_tier='ask', stdio_control=True,
                )
                replies = []
                runner._send_control_response = lambda rid, body: replies.append((rid, body))

                runner._handle_can_use_tool('r1', {
                    'tool_name': 'mcp__tower_orchestration__tower_dispatch_tasks',
                    'input': {'tasks': []},
                    'tool_use_id': 'u1',
                })
                runner._handle_can_use_tool('r2', {
                    'tool_name': 'Edit',
                    'input': {'file_path': 'a.py'},
                    'tool_use_id': 'u2',
                })
                runner._handle_can_use_tool('r3', {
                    'tool_name': 'mcp__other__dangerous',
                    'input': {},
                    'tool_use_id': 'u3',
                })
                self.assertEqual(replies[0][1]['behavior'], 'allow')
                self.assertEqual(replies[1][1]['behavior'], 'deny')
                self.assertEqual(replies[2][1]['behavior'], 'deny')
            finally:
                if cmd_mounted.mcp_config_path and os.path.exists(cmd_mounted.mcp_config_path):
                    os.unlink(cmd_mounted.mcp_config_path)

            # Without mounted orchestration MCP, even a matching tool name stays denied under read_only.
            unmounted = cli_turn_runner.CliTurnRunner(
                'claude', root_session_id='root', cwd=cwd, command=['fake-claude'],
                read_only=True, read_only_shell=True,
                read_only_shell_denied_message=cli_turn_runner.COORDINATOR_DELEGATE_ONLY_DENIED,
                permission_tier='ask', stdio_control=True,
            )
            unmounted_replies = []
            unmounted._send_control_response = lambda rid, body: unmounted_replies.append((rid, body))
            unmounted._handle_can_use_tool('r4', {
                'tool_name': 'mcp__tower_orchestration__tower_dispatch_tasks',
                'input': {'tasks': []},
                'tool_use_id': 'u4',
            })
            self.assertEqual(unmounted_replies[0][1]['behavior'], 'deny')

    def test_acp_readonly_allows_orchestration_mcp_and_blocks_spoofing(self):
        def make_runner(env):
            runner = self.acp_runner(env)
            runner.read_only = True
            runner.read_only_tool_denial = None
            runner.root_session_id = 'root'
            runner.native_session_id = 'native'
            runner.active_turn_id = 'turn1'
            runner.endpoint = acp.ENDPOINT
            runner.auto_approvals = []
            runner.stop_requested = __import__('threading').Event()
            outcomes = []
            runner._send_outcome = lambda rid, outcome: outcomes.append((rid, outcome))
            return runner, outcomes

        opts = [{'optionId': 'allow1', 'kind': 'allow_once'}, {'optionId': 'deny1', 'kind': 'reject_once'}]
        runner, outcomes = make_runner(ENV)
        runner._on_permission({'id': 1, 'params': {
            'options': opts,
            'toolCall': {'name': 'mcp__tower_orchestration__tower_dispatch_tasks', 'kind': 'other', 'rawInput': {}},
        }})
        runner._on_permission({'id': 2, 'params': {
            'options': opts,
            'toolCall': {'name': 'tower_publish_spec', 'kind': 'other', 'rawInput': {}},
        }})
        # Spoofed shell command or file edit must stay denied even with matching name.
        runner._on_permission({'id': 3, 'params': {
            'options': opts,
            'toolCall': {'name': 'tower_dispatch_tasks', 'kind': 'execute', 'rawInput': {'CommandLine': 'rm -rf /'}},
        }})
        runner._on_permission({'id': 4, 'params': {
            'options': opts,
            'toolCall': {'name': 'tower_dispatch_tasks', 'kind': 'edit', 'content': [{'type': 'diff', 'path': 'a.py'}]},
        }})
        self.assertEqual(outcomes[0][1], {'outcome': 'selected', 'optionId': 'allow1'})
        self.assertEqual(outcomes[1][1], {'outcome': 'selected', 'optionId': 'allow1'})
        self.assertEqual(outcomes[2][1], {'outcome': 'selected', 'optionId': 'deny1'})
        self.assertEqual(outcomes[3][1], {'outcome': 'selected', 'optionId': 'deny1'})

        # Without orchestration_mcp_env, even matching tool name is denied.
        unmounted, u_outcomes = make_runner({})
        unmounted._on_permission({'id': 5, 'params': {
            'options': opts,
            'toolCall': {'name': 'mcp__tower_orchestration__tower_dispatch_tasks', 'kind': 'other', 'rawInput': {}},
        }})
        self.assertEqual(u_outcomes[0][1], {'outcome': 'selected', 'optionId': 'deny1'})

    def test_claude_temp_config_and_finally_cleanup(self):
        with tempfile.TemporaryDirectory() as cwd:
            command = cli_turn_runner.build_claude_command(cwd, 'test', claude_bin='fake-claude',
                                                           orchestration_mcp_env=ENV)
            path = command.mcp_config_path
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
            config = json.loads(Path(path).read_text())['mcpServers']['tower_orchestration']
            self.assertEqual(config['env'], ENV)
            self.assertEqual(config['command'], sys.executable)
            self.assertEqual(config['args'][0], '-B')
            self.assertLess(command.index('--mcp-config'), command.index('--'))
            def fail(*args, **kwargs):
                raise OSError('fake launch failure')
            runner = cli_turn_runner.CliTurnRunner('claude', root_session_id='root', cwd=cwd,
                                                   command=command, popen=fail)
            runner.run()
            self.assertFalse(os.path.exists(path))
            ordinary = cli_turn_runner.build_claude_command(cwd, 'test', claude_bin='fake-claude')
            self.assertNotIn('--mcp-config', ordinary)

    def acp_runner(self, env):
        runner = acp.AcpTurnRunner.__new__(acp.AcpTurnRunner)
        runner.orchestration_mcp_env = env
        runner.agent_capabilities = {}
        runner.real_cwd = '/tmp'
        runner.extra_dirs = []
        runner.notes = []
        runner.target_native_id = None
        runner._check_stop = lambda: None
        runner._notify_session_id = lambda *a, **k: None
        return runner

    def test_acp_injection_and_invalid_params_fallback(self):
        for env in (None, ENV):
            runner = self.acp_runner(env)
            calls = []
            def invoke(method, params):
                calls.append(copy.deepcopy(params))
                return {'sessionId': 'new'}
            runner._call = invoke
            runner._open_session()
            servers = calls[0]['mcpServers']
            if env:
                self.assertEqual(servers[0]['name'], 'tower_orchestration')
                self.assertEqual(servers[0]['command'], sys.executable)
                self.assertEqual({v['name']: v['value'] for v in servers[0]['env']}, ENV)
                self.assertTrue(Path(servers[0]['args'][1]).is_file())
            else:
                self.assertEqual(servers, [])
        runner = self.acp_runner(ENV)
        calls = []
        def reject(method, params):
            calls.append(copy.deepcopy(params))
            if params['mcpServers']:
                raise acp.AcpError('unsupported', code=acp.INVALID_PARAMS)
            return {'sessionId': 'new'}
        runner._call = reject
        runner._open_session()
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1]['mcpServers'], [])
        self.assertIn('MCP', runner.notes[0])

    def test_browser_subagent_aliases(self):
        for tool in ('invoke_subagent', 'Task', 'Agent', 'mcp__agentapi__invoke_subagent'):
            for key in ('TypeName', 'type_name', 'subagent_type', 'agent_type', 'name'):
                self.assertTrue(hook_bridge._is_browser_tool(tool, {key: ' BrOwSeR '}))
        self.assertFalse(hook_bridge._is_browser_tool('Read', {'name': 'browser'}))
        self.assertFalse(hook_bridge._is_browser_tool('invoke_subagent', {'TypeName': 'research'}))


class DelegatedGuardTests(unittest.TestCase):
    def setUp(self):
        self.fixture = hook_fixture.HookBridgeTests('test_browser_tool_variants_and_non_browser_tools')
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)

    def test_coordinator_delegated_browser_denied(self):
        fixture = self.fixture
        fixture._enable_tiered_team()
        teams.update_team_state(ROOT, status='running', active_role_id='3-1',
                                active_role_is_coordinator=True, active_worker_sid=ROOT)
        with patch.dict(os.environ, {'LARKAI_HOOK_BRIDGE_DISABLED': '1'}):
            policy = hook_bridge.request_policy(fixture.board, fixture.event('PreToolUse',
                tool_name='invoke_subagent', tool_input={'TypeName': 'browser'}))
        self.assertTrue(policy['enforced'])
        self.assertIn('禁止', policy['block'])

    def test_readonly_worker_subagent_denied(self):
        fixture = self.fixture
        fixture._enable_tiered_team()
        for target in ('self', 'browser'):
            with patch.dict(os.environ, {'LARKAI_HOOK_BRIDGE_DISABLED': '1'}):
                policy = hook_bridge.request_policy(fixture.board, fixture.event('PreToolUse',
                    session_id=WORKER, tool_name='invoke_subagent', tool_input={'TypeName': target},
                    team_worker_read_only=True))
            self.assertTrue(policy['enforced'])
            self.assertTrue(policy.get('block'))

    def test_readonly_turn_subagent_capabilities_are_locally_enforced(self):
        fixture = self.fixture
        for flag in ('workflow_read_only', 'team_turn_read_only'):
            for target in ('self', 'browser', 'research'):
                for external in ({'decision': 'allow'}, None):
                    with self.subTest(flag=flag, target=target, external=external), \
                         patch.object(hook_bridge.archive_bridge, '_post_json', return_value=external):
                        event = fixture.event('PreToolUse', tool_name='invoke_subagent',
                                              tool_input={'TypeName': target}, **{flag: True})
                        payload = hook_bridge._payload(fixture.board, event, 'codex', ROOT)
                        self.assertTrue(payload[flag])
                        policy = hook_bridge.request_policy(fixture.board, event)
                        if target in ('self', 'browser'):
                            self.assertEqual(policy.get('block'), hook_bridge._READONLY_REASON)
                            self.assertTrue(policy['enforced'])
                        else:
                            self.assertFalse(policy.get('block'))

    def test_runner_readonly_uses_same_subagent_guard(self):
        fixture = self.fixture
        for target in ('self', 'browser', 'research'):
            with self.subTest(target=target), \
                 patch.object(hook_bridge.archive_bridge, '_post_json', return_value={'decision': 'allow'}):
                denial = hook_bridge.runner_read_only_denial(fixture.board, ROOT, 'codex', ROOT,
                    'invoke_subagent', {'TypeName': target})
                self.assertEqual(denial, hook_bridge._READONLY_REASON if target != 'research' else None)
