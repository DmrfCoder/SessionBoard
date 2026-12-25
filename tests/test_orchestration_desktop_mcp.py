"""End-to-end tests for P1-2 Antigravity desktop native MCP control protocol and PreToolUse ticket auth."""
from contextlib import closing
import http.client
import runpy
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))

import antigravity_integration as agy_int
import antigravity_statusline
import claude_statusline
import cli_continuations
import confirmation_gate
import session_hosts
from tatai import paths
from tatai.install import rename_switch
from tower_orchestration_mcp import DesktopBoardTransport
from tatai.core import board as core_board
from tatai.core.orchestration import context_store, desktop_auth, runtime_bridge
from tatai.core.orchestration.store import OrchestrationStore
from tatai.hosts.antigravity import app as antigravity_app
from tatai.hosts.antigravity import state as antigravity_state
from tatai.web import handler as web_handler

PLUGIN_SOURCE = ROOT / 'plugins' / 'session-board-antigravity'
MCP_SCRIPT = ROOT / 'scripts' / 'tower_orchestration_mcp.py'
SHIM_SCRIPT = PLUGIN_SOURCE / 'scripts' / 'tower_mcp_shim.py'


def _mcp_exchange(proc, req):
    proc.stdin.write((json.dumps(req, ensure_ascii=False) + '\n').encode('utf-8'))
    proc.stdin.flush()
    line = proc.stdout.readline()
    if not line:
        raise AssertionError(f'MCP process closed stdout unexpectedly: {proc.stderr.read().decode("utf-8", "replace")}')
    return json.loads(line.decode('utf-8'))


class DesktopMCPProtocolTests(unittest.TestCase):
    def setUp(self):
        desktop_auth.reset_for_tests()
        self.addCleanup(desktop_auth.reset_for_tests)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.data = self.root / 'data'
        self.data.mkdir()
        self.workspace = self.root / 'proj'
        self.workspace.mkdir()
        self.home = self.root / 'home'
        self.home.mkdir()
        self.native_coord = '11111111-2222-4333-8444-555555555555'
        self.native_worker = 'aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee'
        self.native_single = '99999999-8888-4777-8666-555555555555'

        patches = [
            patch.object(paths, 'DATA_DIR', self.data),
            patch.object(antigravity_app, '_overwrite_hub_cache', None),
            patch.object(antigravity_app, 'ANTIGRAVITY_WAKE_ENABLED', False),
            patch.object(paths, 'CLAUDE_USAGE_PATH', self.data / 'claude-plan-usage.json'),
            patch.object(paths, 'ANTIGRAVITY_USAGE_PATH', self.data / 'antigravity-plan-usage.json'),
            patch.object(claude_statusline, 'trigger_background_sample', return_value=False),
            patch.object(antigravity_statusline, 'trigger_background_sample', return_value=False),
            patch.object(paths, 'READ_MARKERS_FILE', self.data / 'read-markers.json'),
            patch.object(paths, 'ARCHIVED_FILE', self.data / 'archived.json'),
            patch.object(paths, 'FOLLOWUP_REQUESTS_FILE', self.data / 'followup-requests.json'),
            patch.object(paths, 'CREATED_THREADS_FILE', self.data / 'created-threads.json'),
            patch.object(paths, 'UPLOADS_DIR', self.data / 'uploads'),
            patch.object(paths, 'DRAFTS_DIR', self.data / 'uploads/.drafts'),
            patch.object(session_hosts, 'DATA_DIR', self.data),
            patch.object(session_hosts, 'DB', self.data / 'session-hosts.sqlite3'),
            patch.object(confirmation_gate, 'DATA_DIR', self.data),
            patch.object(confirmation_gate, 'SETTINGS_FILE', self.data / 'confirmation-settings.json'),
            patch.object(confirmation_gate, 'PENDING_FILE', self.data / 'confirmation-pending.json'),
            patch.object(confirmation_gate, 'LOCK_FILE', self.data / '.confirmation.lock'),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        antigravity_state.set_antigravity_transport_mode('app', self.data)

        self.board = core_board.Board(('127.0.0.1', 0), web_handler.Handler)
        while self.board.server_address[1] in {50542, 50543, 50544}:
            self.board.server_close()
            self.board = core_board.Board(('127.0.0.1', 0), web_handler.Handler)
        self.port = self.board.server_address[1]
        self.origin = f'http://127.0.0.1:{self.port}'
        (self.data / 'token').write_text(self.board.token, encoding='utf-8')
        (self.data / 'port').write_text(str(self.port), encoding='utf-8')
        port_patch = patch.object(paths, 'PORT', self.port)
        port_patch.start()
        self.addCleanup(port_patch.stop)
        self.thread = threading.Thread(target=self.board.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True)
        self.thread.start()
        self.addCleanup(self.board.server_close)
        self.addCleanup(self.board.shutdown)

    def _post_hook(self, conversation_id, tool_name, tool_input):
        payload = {
            'hookEventName': 'PreToolUse',
            'conversationId': conversation_id,
            'workspacePaths': [str(self.workspace)],
            'cwd': str(self.workspace),
            'toolCall': {'name': tool_name, 'args': tool_input},
        }
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
        try:
            conn.request('POST', '/internal/antigravity-hooks', json.dumps(payload).encode('utf-8'),
                         {'Content-Type': 'application/json', 'X-Board-Token': self.board.token})
            resp = conn.getresponse()
            body = json.loads(resp.read().decode('utf-8'))
            self.assertEqual(resp.status, 200, body)
            return body['output']
        finally:
            conn.close()

    def _spawn_desktop_mcp(self):
        env = {
            **os.environ,
            'PYTHONDONTWRITEBYTECODE': '1',
            'BOARD_DATA_DIR': str(self.data),
            'TOWER_BOARD_URL': self.origin,
        }
        proc = subprocess.Popen(
            [sys.executable, '-B', str(MCP_SCRIPT), '--desktop-plugin'],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )
        self.addCleanup(self._close_proc, proc)
        return proc

    @staticmethod
    def _close_proc(proc):
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass
        if proc.poll() is None:
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=2)

    def test_single_session_pretooluse_denied_fail_closed(self):
        for tool_name in ('tower_team_control', 'mcp_tower_orchestration__tower_team_control'):
            out = self._post_hook(self.native_single, tool_name, {
                'action': 'dispatch_tasks',
                'payload': {'tasks': []},
            })
            self.assertEqual(out.get('decision'), 'deny', out)
            self.assertIn('仅限多 Agent 编排活跃会话使用', out.get('reason', ''))
            self.assertNotIn('overwrite', out)

    def test_coordinator_e2e_desktop_mcp_and_replay_protection(self):
        root_sid = 'ag:' + self.native_coord
        step_env = runtime_bridge.begin_step_control_session(
            root_sid, 'lead', is_coordinator=True, run_id='run-desktop-1',
            board_url=self.origin, token_file=self.data / 'token',
            conversation_ids=[self.native_coord],
        )
        self.addCleanup(runtime_bridge.finish_step_control_session,
                        step_env['TOWER_TEAM_STEP_TOKEN'], step_env['TOWER_TEAM_RUN_ID'])

        proc = self._spawn_desktop_mcp()
        init_res = _mcp_exchange(proc, {'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {}})
        self.assertEqual(init_res['result']['serverInfo']['name'], 'tower-orchestration-desktop')
        tools_res = _mcp_exchange(proc, {'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list', 'params': {}})
        tools = tools_res['result']['tools']
        self.assertEqual([t['name'] for t in tools], ['tower_team_control'])
        self.assertEqual(len(tools[0]['inputSchema']['properties']['action']['enum']), 7)

        # Direct call without `_tower_call_id` is immediately denied fail-closed.
        no_ticket = _mcp_exchange(proc, {
            'jsonrpc': '2.0', 'id': 3, 'method': 'tools/call',
            'params': {'name': 'tower_team_control', 'arguments': {
                'action': 'update_blackboard', 'payload': {'goals': ['should fail']},
            }},
        })
        self.assertTrue(no_ticket['result']['isError'])
        self.assertEqual(json.loads(no_ticket['result']['content'][0]['text'])['error'], 'permission_denied')

        # 1) dispatch_tasks via PreToolUse ticket -> real MCP subprocess -> HTTP backend -> SQLite
        dispatch_payload = {
            'tasks': [{
                'id': 't1', 'task_kind': 'research', 'side_effect_class': 'read_only_idempotent',
                'brief': 'Inspect desktop auth flow',
            }],
        }
        out_dispatch = self._post_hook(self.native_coord, 'mcp_tower_orchestration__tower_team_control', {
            'action': 'dispatch_tasks', 'payload': dispatch_payload,
        })
        self.assertEqual(out_dispatch.get('decision'), 'allow', out_dispatch)
        ticket_dispatch = (out_dispatch.get('overwrite') or {}).get('_tower_call_id')
        self.assertTrue(ticket_dispatch)

        call_dispatch = _mcp_exchange(proc, {
            'jsonrpc': '2.0', 'id': 4, 'method': 'tools/call',
            'params': {'name': 'tower_team_control', 'arguments': {
                'action': 'dispatch_tasks', 'payload': dispatch_payload, '_tower_call_id': ticket_dispatch,
            }},
        })
        self.assertFalse(call_dispatch['result']['isError'], call_dispatch)
        dispatch_body = json.loads(call_dispatch['result']['content'][0]['text'])
        self.assertTrue(dispatch_body['ok'])
        self.assertEqual(len(dispatch_body['accepted_node_ids']), 1)

        # Replay of the exact same ticket must be rejected with HTTP 403 / permission_denied.
        replay_call = _mcp_exchange(proc, {
            'jsonrpc': '2.0', 'id': 5, 'method': 'tools/call',
            'params': {'name': 'tower_team_control', 'arguments': {
                'action': 'dispatch_tasks', 'payload': dispatch_payload, '_tower_call_id': ticket_dispatch,
            }},
        })
        self.assertTrue(replay_call['result']['isError'])
        self.assertEqual(json.loads(replay_call['result']['content'][0]['text'])['error'], 'permission_denied')

        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
        try:
            conn.request('POST', '/internal/team/control/invoke', json.dumps({
                'name': 'tower_dispatch_tasks', 'arguments': dispatch_payload, 'call_id': ticket_dispatch,
            }).encode('utf-8'), {'Content-Type': 'application/json', 'X-Board-Token': self.board.token})
            self.assertEqual(conn.getresponse().status, 403)
        finally:
            conn.close()

        # 2) update_blackboard
        bb_payload = {'goals': ['Ship desktop native MCP'], 'decisions': ['Fail-closed one-time tickets']}
        out_bb = self._post_hook(self.native_coord, 'tower_team_control', {
            'action': 'update_blackboard', 'payload': bb_payload,
        })
        self.assertEqual(out_bb.get('decision'), 'allow', out_bb)
        ticket_bb = out_bb['overwrite']['_tower_call_id']
        call_bb = _mcp_exchange(proc, {
            'jsonrpc': '2.0', 'id': 6, 'method': 'tools/call',
            'params': {'name': 'tower_team_control', 'arguments': {
                'action': 'update_blackboard', 'payload': bb_payload, '_tower_call_id': ticket_bb,
            }},
        })
        self.assertFalse(call_bb['result']['isError'], call_bb)
        bb_body = json.loads(call_bb['result']['content'][0]['text'])
        self.assertTrue(bb_body['ok'])
        self.assertEqual(bb_body['version'], 1)

        # 3) read_context
        read_payload = {'kind': 'blackboard'}
        out_read = self._post_hook(self.native_coord, 'tower_team_control', {
            'action': 'read_context', 'payload': read_payload,
        })
        self.assertEqual(out_read.get('decision'), 'allow', out_read)
        ticket_read = out_read['overwrite']['_tower_call_id']
        call_read = _mcp_exchange(proc, {
            'jsonrpc': '2.0', 'id': 7, 'method': 'tools/call',
            'params': {'name': 'tower_team_control', 'arguments': {
                'action': 'read_context', 'payload': read_payload, '_tower_call_id': ticket_read,
            }},
        })
        self.assertFalse(call_read['result']['isError'], call_read)
        read_body = json.loads(call_read['result']['content'][0]['text'])
        self.assertTrue(read_body['ok'])
        self.assertEqual(read_body['blackboard']['goals'], ['Ship desktop native MCP'])

        # Verify SQLite persistence
        with closing(OrchestrationStore(self.data / 'orchestration.sqlite3')) as store:
            nodes = store.list_nodes('run-desktop-1')
            self.assertEqual(len(nodes), 1)
            bb = context_store.get_blackboard(store, root_sid)
            self.assertEqual(bb['version'], 1)
            self.assertEqual(bb['decisions'], ['Fail-closed one-time tickets'])

    def test_worker_role_permissions_and_step_unregister(self):
        root_sid = 'ag:' + self.native_coord
        step_env = runtime_bridge.begin_step_control_session(
            root_sid, 'worker-dev', is_coordinator=False, run_id='run-desktop-worker',
            board_url=self.origin, token_file=self.data / 'token',
            conversation_ids=[self.native_worker],
        )
        # Worker cannot dispatch_tasks -> denied right at PreToolUse
        denied = self._post_hook(self.native_worker, 'tower_team_control', {
            'action': 'dispatch_tasks', 'payload': {'tasks': []},
        })
        self.assertEqual(denied.get('decision'), 'deny', denied)
        self.assertNotIn('overwrite', denied)

        # Worker is allowed read_context and submit_result
        allow_read = self._post_hook(self.native_worker, 'tower_team_control', {
            'action': 'read_context', 'payload': {'kind': 'blackboard'},
        })
        self.assertEqual(allow_read.get('decision'), 'allow', allow_read)
        self.assertTrue((allow_read.get('overwrite') or {}).get('_tower_call_id'))

        allow_submit = self._post_hook(self.native_worker, 'tower_team_control', {
            'action': 'submit_result', 'payload': {'status': 'ok', 'summary': 'All tests pass'},
        })
        self.assertEqual(allow_submit.get('decision'), 'allow', allow_submit)
        ticket_submit = allow_submit['overwrite']['_tower_call_id']

        proc = self._spawn_desktop_mcp()
        res = _mcp_exchange(proc, {
            'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
            'params': {'name': 'tower_team_control', 'arguments': {
                'action': 'submit_result',
                'payload': {'status': 'ok', 'summary': 'All tests pass'},
                '_tower_call_id': ticket_submit,
            }},
        })
        self.assertFalse(res['result']['isError'], res)
        self.assertTrue(json.loads(res['result']['content'][0]['text'])['ok'])

        # Unregistering the step revokes both active conversation binding and unconsumed tickets
        unconsumed_out = self._post_hook(self.native_worker, 'tower_team_control', {
            'action': 'read_context', 'payload': {'kind': 'blackboard'},
        })
        unconsumed_ticket = unconsumed_out['overwrite']['_tower_call_id']
        runtime_bridge.finish_step_control_session(step_env['TOWER_TEAM_STEP_TOKEN'], step_env['TOWER_TEAM_RUN_ID'])

        after_finish = self._post_hook(self.native_worker, 'tower_team_control', {
            'action': 'read_context', 'payload': {'kind': 'blackboard'},
        })
        self.assertEqual(after_finish.get('decision'), 'deny', after_finish)
        self.assertIsNone(desktop_auth.consume_call_ticket(unconsumed_ticket, expected_action='read_context'))

    def test_shim_data_directory_priority_and_isolation(self):
        with patch.dict(os.environ, {'HOME': str(self.home)}, clear=True):
            shim = runpy.run_path(str(SHIM_SCRIPT))
            select = shim['data_dir']
            tower = self.home / 'Library/Application Support/Tower'
            tower.mkdir(parents=True)
            (tower / 'runtime-location.json').write_text('{}', encoding='utf-8')
            self.assertEqual(select(), tower)
            for name in ('BOARD_DATA_DIR', 'TOWER_DATA_DIR', 'TATAI_DATA_DIR'):
                with self.subTest(name=name), patch.dict(os.environ, {name: str(self.data)}):
                    self.assertEqual(select(), self.data)
            with patch.dict(os.environ, {'BOARD_DATA_DIR': str(self.data),
                                         'TOWER_DATA_DIR': str(tower)}):
                self.assertEqual(select(), self.data)
            select.__globals__['DATA'] = self.root / 'patched-data'
            self.assertEqual(select(), self.root / 'patched-data')
            with patch.dict(os.environ, {'BOARD_DATA_DIR': str(tower)}):
                self.assertEqual(select(), self.root / 'patched-data')

    def test_transport_data_directory_aliases_preserve_local_origin(self):
        for name in ('BOARD_DATA_DIR', 'TOWER_DATA_DIR', 'TATAI_DATA_DIR'):
            with self.subTest(name=name):
                transport = DesktopBoardTransport({name: str(self.data)})
                self.assertEqual(transport.data_dir, self.data)
                self.assertEqual(transport.url, self.origin)
                self.assertEqual(transport._read_board_token(), self.board.token)
        transport = DesktopBoardTransport({'BOARD_DATA_DIR': str(self.data),
                                           'TOWER_DATA_DIR': str(self.root / 'wrong'),
                                           'TATAI_DATA_DIR': str(self.root / 'wrong2')})
        self.assertEqual(transport.data_dir, self.data)
        transport = DesktopBoardTransport({'TOWER_DATA_DIR': str(self.data),
                                           'TATAI_DATA_DIR': str(self.root / 'wrong')})
        self.assertEqual(transport.data_dir, self.data)
        with self.assertRaises(ValueError):
            DesktopBoardTransport({'TOWER_DATA_DIR': str(self.data),
                                   'TOWER_BOARD_URL': 'https://example.com'})

    def test_branded_shim_execs_installed_runtime_and_exports_data_env(self):
        source = rename_switch._rewrite_runtime_helper(
            'scripts/tower_mcp_shim.py', SHIM_SCRIPT.read_text(encoding='utf-8'),
            'tower', rename_switch.LEGACY_IDENTITY)
        branded = self.root / 'tower_mcp_shim.py'
        branded.write_text(source, encoding='utf-8')
        release = self.data / 'runtime/releases/test-release'
        (release / 'scripts').mkdir(parents=True)
        shutil.copy2(MCP_SCRIPT, release / 'scripts/tower_orchestration_mcp.py')
        (self.data / 'runtime-location.json').write_text(
            json.dumps({'root': str(release)}), encoding='utf-8')
        with patch.dict(os.environ, {'HOME': str(self.home), 'TOWER_DATA_DIR': str(self.data)}, clear=True):
            shim = runpy.run_path(str(branded))
            self.assertEqual(shim['DATA'], self.home / 'Library/Application Support/Tower')
            self.assertEqual(shim['DATA_DIR_ENV'], 'TOWER_DATA_DIR')
            self.assertEqual(shim['data_dir'](), self.data)
            self.assertEqual(shim['resolve_runtime_mcp'](self.data),
                             (release.resolve(), release.resolve() / 'scripts/tower_orchestration_mcp.py'))
            with patch.object(os, 'execve') as execute:
                shim['main']()
            executable, args, env = execute.call_args.args
            self.assertEqual(executable, sys.executable)
            self.assertEqual(args[-1], '--desktop-plugin')
            self.assertEqual(env['TOWER_DATA_DIR'], str(self.data))
            self.assertEqual(env['BOARD_DATA_DIR'], str(self.data))
        # Only the isolated release/data tree is used; imports come from this worktree.
        proc = subprocess.Popen(
            [sys.executable, '-B', str(branded)], stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env={**os.environ, 'HOME': str(self.home), 'BOARD_DATA_DIR': '',
                 'TOWER_DATA_DIR': str(self.data), 'PYTHONPATH': str(ROOT),
                 'PYTHONDONTWRITEBYTECODE': '1'})
        self.addCleanup(self._close_proc, proc)
        tools = _mcp_exchange(proc, {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'})
        self.assertEqual([tool['name'] for tool in tools['result']['tools']], ['tower_team_control'])
        (self.data / 'service-disabled.json').write_text('{}', encoding='utf-8')
        self.assertIsNone(shim['resolve_runtime_mcp'](self.data))

    def test_plugin_manifest_mcp_config_shim_and_state_probe(self):
        manifest = json.loads((PLUGIN_SOURCE / 'plugin.json').read_text(encoding='utf-8'))
        self.assertEqual(manifest['version'], '1.2.0')
        mcp_cfg = json.loads((PLUGIN_SOURCE / 'mcp_config.json').read_text(encoding='utf-8'))
        server_entry = mcp_cfg['mcpServers']['tower_orchestration']
        self.assertEqual(server_entry['command'], '/bin/sh')
        self.assertEqual(server_entry['args'], ['scripts/run-python.sh', '-B', 'scripts/tower_mcp_shim.py'])

        info = agy_int.package(PLUGIN_SOURCE)
        self.assertEqual(info['version'], '1.2.0')

        # Tampered mcp_config.json must be rejected by antigravity_integration.package
        bad = self.root / 'bad-mcp-plugin'
        shutil.copytree(PLUGIN_SOURCE, bad)
        (bad / 'mcp_config.json').write_text(json.dumps({
            'mcpServers': {'tower_orchestration': {'command': '/bin/sh', 'args': ['-c', 'echo evil']}},
        }), encoding='utf-8')
        with self.assertRaises(agy_int.AntigravityIntegrationError):
            agy_int.package(bad)

        # desktop_orchestration_mcp_ready read-only probe
        gemini_home = self.home / '.gemini'
        self.assertFalse(antigravity_state.desktop_orchestration_mcp_ready(gemini_home=gemini_home))
        installed_dir = gemini_home / 'config' / 'plugins' / agy_int.PLUGIN
        shutil.copytree(PLUGIN_SOURCE, installed_dir)
        self.assertTrue(antigravity_state.desktop_orchestration_mcp_ready(gemini_home=gemini_home))

        # Shim resolves valid release or fails closed when uninstalled
        shim_env = {**os.environ, 'PYTHONDONTWRITEBYTECODE': '1', 'BOARD_DATA_DIR': str(self.root / 'empty-data')}
        shim_proc = subprocess.Popen(
            [sys.executable, '-B', str(SHIM_SCRIPT)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=shim_env,
        )
        self.addCleanup(self._close_proc, shim_proc)
        shim_tools = _mcp_exchange(shim_proc, {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list', 'params': {}})
        self.assertEqual(shim_tools['result']['tools'], [])

    def test_concurrent_worker_does_not_overwrite_coordinator_binding(self):
        root_sid = 'ag:' + self.native_coord
        self.board.sessions[root_sid] = {'session_id': root_sid, 'native_session_id': self.native_coord}
        self.board.sessions['ag:' + self.native_worker] = {
            'session_id': 'ag:' + self.native_worker, 'native_session_id': self.native_worker,
        }
        coord_cids = runtime_bridge._step_conversation_ids(
            self.board, root_sid, {'id': 'lead'}, {}, {}, is_coordinator=True,
        )
        coord_env = runtime_bridge.begin_step_control_session(
            root_sid, 'lead', is_coordinator=True, run_id='run-concurrent-1',
            board_url=self.origin, token_file=self.data / 'token', conversation_ids=coord_cids,
        )
        self.addCleanup(runtime_bridge.finish_step_control_session,
                        coord_env['TOWER_TEAM_STEP_TOKEN'], coord_env['TOWER_TEAM_RUN_ID'])

        # Worker with its own session ID registers only its own IDs and never touches root_sid / native_coord.
        worker_cids = runtime_bridge._step_conversation_ids(
            self.board, root_sid, {'id': 'dev', 'native_session_id': self.native_coord},
            {'worker_session_id': 'ag:' + self.native_worker},
            {'workers': {'dev': {'worker_session_id': root_sid, 'native_session_id': self.native_coord}}},
            is_coordinator=False,
        )
        self.assertNotIn(root_sid, worker_cids)
        self.assertNotIn(self.native_coord, worker_cids)
        self.assertIn(self.native_worker, worker_cids)

        worker_env = runtime_bridge.begin_step_control_session(
            root_sid, 'dev', is_coordinator=False, run_id='run-concurrent-1',
            board_url=self.origin, token_file=self.data / 'token',
            conversation_ids=[root_sid] + worker_cids,
        )
        self.addCleanup(runtime_bridge.finish_step_control_session,
                        worker_env['TOWER_TEAM_STEP_TOKEN'], worker_env['TOWER_TEAM_RUN_ID'])

        # Worker without independent IDs registers nothing and leaves coordinator intact.
        empty_cids = runtime_bridge._step_conversation_ids(
            self.board, root_sid, {'id': 'dev-2'}, {}, {}, is_coordinator=False,
        )
        self.assertEqual(empty_cids, [])
        worker2_env = runtime_bridge.begin_step_control_session(
            root_sid, 'dev-2', is_coordinator=False, run_id='run-concurrent-1',
            board_url=self.origin, token_file=self.data / 'token', conversation_ids=empty_cids,
        )
        self.addCleanup(runtime_bridge.finish_step_control_session,
                        worker2_env['TOWER_TEAM_STEP_TOKEN'], worker2_env['TOWER_TEAM_RUN_ID'])

        # Coordinator keeps dispatch_tasks authority on both native_coord and root_sid.
        coord_out = self._post_hook(self.native_coord, 'tower_team_control', {
            'action': 'dispatch_tasks', 'payload': {'tasks': []},
        })
        self.assertEqual(coord_out.get('decision'), 'allow', coord_out)
        self.assertTrue((coord_out.get('overwrite') or {}).get('_tower_call_id'))

        # Worker can only mint worker actions on its own native_worker ID.
        w_deny = self._post_hook(self.native_worker, 'tower_team_control', {
            'action': 'dispatch_tasks', 'payload': {'tasks': []},
        })
        self.assertEqual(w_deny.get('decision'), 'deny', w_deny)
        w_allow = self._post_hook(self.native_worker, 'tower_team_control', {
            'action': 'read_context', 'payload': {'kind': 'blackboard'},
        })
        self.assertEqual(w_allow.get('decision'), 'allow', w_allow)

    def test_child_continuation_cannot_borrow_root_sid_ticket(self):
        root_sid = 'ag:' + self.native_coord
        child_native = 'bbbbbbbb-cccc-4ddd-8eee-ffffffffffff'
        coord_env = runtime_bridge.begin_step_control_session(
            root_sid, 'lead', is_coordinator=True, run_id='run-child-guard',
            board_url=self.origin, token_file=self.data / 'token',
            conversation_ids=[self.native_coord],
        )
        self.addCleanup(runtime_bridge.finish_step_control_session,
                        coord_env['TOWER_TEAM_STEP_TOKEN'], coord_env['TOWER_TEAM_RUN_ID'])
        cli_continuations.bind_child(root_sid, 'antigravity', child_native)

        child_out = self._post_hook(child_native, 'tower_team_control', {
            'action': 'dispatch_tasks', 'payload': {'tasks': []},
        })
        self.assertEqual(child_out.get('decision'), 'deny', child_out)
        self.assertNotIn('overwrite', child_out)

    def test_invoke_control_tool_rejects_non_dict_and_missing_prefix_without_consuming_ticket(self):
        root_sid = 'ag:' + self.native_coord
        coord_env = runtime_bridge.begin_step_control_session(
            root_sid, 'lead', is_coordinator=True, run_id='run-http-guard',
            board_url=self.origin, token_file=self.data / 'token',
            conversation_ids=[self.native_coord],
        )
        self.addCleanup(runtime_bridge.finish_step_control_session,
                        coord_env['TOWER_TEAM_STEP_TOKEN'], coord_env['TOWER_TEAM_RUN_ID'])

        # 1) Non-dict JSON body -> HTTP 400 (both ticket path and step-token path)
        for headers in (
            {'Content-Type': 'application/json', 'X-Board-Token': self.board.token},
            {
                'Content-Type': 'application/json',
                'X-Board-Token': self.board.token,
                'X-Tower-Step-Token': coord_env['TOWER_TEAM_STEP_TOKEN'],
            },
        ):
            conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
            try:
                conn.request('POST', '/internal/team/control/invoke', b'["not-an-object"]', headers)
                resp = conn.getresponse()
                resp.read()
                self.assertEqual(resp.status, 400)
            finally:
                conn.close()

        # 2) Missing `tower_` prefix in ticket mode -> HTTP 403 and valid ticket remains unconsumed
        out = self._post_hook(self.native_coord, 'tower_team_control', {
            'action': 'read_context', 'payload': {'kind': 'blackboard'},
        })
        ticket = out['overwrite']['_tower_call_id']
        for bad_name in ('read_context', 'tower_', '', None):
            conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
            try:
                conn.request('POST', '/internal/team/control/invoke', json.dumps({
                    'name': bad_name, 'arguments': {'kind': 'blackboard'}, 'call_id': ticket,
                }).encode('utf-8'), {'Content-Type': 'application/json', 'X-Board-Token': self.board.token})
                resp = conn.getresponse()
                resp.read()
                self.assertEqual(resp.status, 403)
            finally:
                conn.close()

        # Ticket is still valid for the exact bound action after rejected bad-prefix attempts.
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
        try:
            conn.request('POST', '/internal/team/control/invoke', json.dumps({
                'name': 'tower_read_context', 'arguments': {'kind': 'blackboard'}, 'call_id': ticket,
            }).encode('utf-8'), {'Content-Type': 'application/json', 'X-Board-Token': self.board.token})
            resp = conn.getresponse()
            body = json.loads(resp.read().decode('utf-8'))
            self.assertEqual(resp.status, 200, body)
            self.assertTrue(body['ok'])
        finally:
            conn.close()


if __name__ == '__main__':
    unittest.main()
