"""Offline subprocess/loopback coverage for cross-workspace dispatch identity."""
from contextlib import redirect_stdout, redirect_stderr
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import app_server_bridge
import cli_turn_runner
import tower_dispatch
from tatai import identity

ROOT = '11111111-1111-4111-8111-111111111111'
WORKER = '22222222-2222-4222-8222-222222222222'
SCRIPT = Path(tower_dispatch.__file__).resolve()


class RunnerDispatchEnvTests(unittest.TestCase):
    def setUp(self):
        self.temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, dict.fromkeys(identity.RUNNER_IDENTITY_ENV_KEYS, 'stale')))

    def assert_identity(self, env, *, team=False):
        self.assertEqual(env[identity.ENV_ROOT_SESSION], WORKER)
        self.assertEqual(env[identity.ENV_SOURCE_SESSION], ROOT if team else WORKER)
        self.assertEqual(Path(env[identity.ENV_DISPATCH_SCRIPT]), SCRIPT)
        self.assertTrue(Path(env[identity.ENV_DISPATCH_SCRIPT]).is_file())
        for key in identity.RUNNER_IDENTITY_ENV_KEYS:
            self.assertNotEqual(env.get(key), 'stale', key)
        if team:
            self.assertEqual(env[identity.ENV_TEAM_ROOT_SESSION], ROOT)
            self.assertEqual(env[identity.ENV_TEAM_ROLE_ID], '2-1')
            self.assertEqual(env[identity.ENV_TEAM_ROLE_MENTION], 'coder')
        else:
            for key in (identity.ENV_TEAM_ROOT_SESSION, identity.ENV_TEAM_ROLE_ID, identity.ENV_TEAM_ROLE_MENTION):
                self.assertNotIn(key, env)

    def bridge_env(self, **kwargs):
        runner = app_server_bridge.AppServerBridge(WORKER, 'task', lambda *a, **kw: None,
                                                  self.temp / 'log', **kwargs)
        with patch.object(app_server_bridge, 'resolve_codex_cli', return_value='codex'), \
             patch.object(app_server_bridge, '_acquire_bridge_slot'), \
             patch.object(app_server_bridge, 'resolve_codex_launch_channel', return_value={
                 'wire_model': 'gpt-test', 'model_provider': None}), \
             patch.object(runner, '_launch_command', return_value=['codex']), \
             patch.object(runner, '_start_process', side_effect=app_server_bridge.BridgeError('fixture')) as start:
            runner.run()
        return start.call_args.kwargs['env']

    def test_clean_env_and_bridge_single_and_team(self):
        self.assert_identity(cli_turn_runner.clean_cli_env(provider='claude', root_session_id=WORKER))
        self.assert_identity(self.bridge_env())
        kwargs = dict(team_root_session_id=ROOT, team_role_id='2-1', team_role_mention='coder')
        self.assert_identity(cli_turn_runner.clean_cli_env(provider='antigravity', root_session_id=WORKER, **kwargs), team=True)
        self.assert_identity(self.bridge_env(**kwargs), team=True)
        env = cli_turn_runner.clean_cli_env(root_session_id=WORKER, source_session_id=ROOT)
        self.assertEqual(env[identity.ENV_SOURCE_SESSION], ROOT)
        self.assertEqual(env[identity.ENV_ROOT_SESSION], WORKER)

    def test_context_normal_exception_and_nested_exit_reset(self):
        kwargs = dict(team_root_session_id=ROOT, team_role_id='2-1', team_role_mention='coder')
        self.assertEqual(identity.runner_dispatch_identity(), {})
        with identity.team_runner_identity(**kwargs):
            self.assert_identity(cli_turn_runner.clean_cli_env(root_session_id=WORKER), team=True)
            self.assert_identity(self.bridge_env(), team=True)
            with self.assertRaises(RuntimeError):
                with identity.team_runner_identity(team_root_session_id=WORKER, team_role_id='qa', team_role_mention='qa'):
                    raise RuntimeError('fixture')
            self.assertEqual(identity.runner_dispatch_identity(), kwargs)
        self.assertEqual(identity.runner_dispatch_identity(), {})
        self.assert_identity(cli_turn_runner.clean_cli_env(root_session_id=WORKER))


class DispatchCliTests(unittest.TestCase):
    def setUp(self):
        self.temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.data = self.temp / 'data'
        self.data.mkdir()
        (self.data / 'token').write_text('fixture-token')
        (self.data / 'token').chmod(0o600)
        self.requests = []
        self.status = 201
        self.response = dict(threadId=WORKER, hostId='team', dispatch_source=dict(channel_resolution='inherited_team'))
        outer = self
        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                payload = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                outer.requests.append((self.path, dict(self.headers), payload))
                raw = json.dumps(outer.response).encode()
                self.send_response(outer.status)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
            def log_message(self, *args):
                pass
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
        self.thread.start()
        self.addCleanup(self.stop)

    def stop(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(2)

    def run_cli(self, *args, env=None, stdin=None):
        child_env = dict(os.environ)
        for key in (*identity.RUNNER_IDENTITY_ENV_KEYS, *tower_dispatch.DATA_DIR_ENV, *tower_dispatch.PORT_ENV):
            child_env.pop(key, None)
        child_env.update(TOWER_DATA_DIR=str(self.data), TOWER_PORT=str(self.server.server_port))
        child_env.update(env or {})
        return subprocess.run([sys.executable, '-B', str(SCRIPT), *args], cwd=self.temp,
                              env=child_env, input=stdin, text=True, capture_output=True, timeout=10)

    def test_cross_workspace_stdin_env_headers_json_and_no_origin(self):
        proc = self.run_cli('--folder', str(self.temp), '--prompt', '-', '--json', '--caller', '中文调用方',
            env=dict(TOWER_TEAM_ROOT_SESSION=ROOT, TOWER_SESSION_ID=WORKER, TOWER_TEAM_ROLE_ID='2-1'), stdin='跨仓任务')
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout), self.response)
        path, headers, payload = self.requests[0]
        self.assertEqual(path, '/api/threads')
        self.assertEqual(headers['X-Board-Token'], 'fixture-token')
        self.assertEqual(headers['X-Tower-Source-Session'], ROOT)
        self.assertEqual(headers['X-Tower-Source-Role'], '2-1')
        self.assertNotIn('X-Tower-Caller', headers)
        self.assertNotIn('Origin', headers)
        self.assertEqual(payload, dict(prompt='跨仓任务', worktree_mode='auto', folderPath=str(self.temp.resolve()),
                                      source_session_id=ROOT, source_role_id='2-1', caller='中文调用方'))

    def test_project_prompt_file_explicit_overrides_and_text_output(self):
        prompt = self.temp / 'prompt.txt'
        prompt.write_text('file task')
        proc = self.run_cli('--project-id', 'project', '--prompt-file', str(prompt), '--source-session', ROOT,
            '--source-role', 'operator', '--caller', 'test', '--host', 'codex', '--model', 'gpt-test',
            '--effort', 'high', '--preset-id', 'custom', '--worktree-mode', 'direct', '--data-dir', str(self.data),
            '--port', str(self.server.server_port), env=dict(TOWER_TEAM_ROOT_SESSION=WORKER, TOWER_TEAM_ROLE_ID='qa'))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn('threadId='+WORKER, proc.stdout)
        self.assertIn('inherited_team', proc.stdout)
        payload = self.requests[0][2]
        self.assertEqual(payload['source_session_id'], ROOT)
        self.assertEqual(payload['source_role_id'], 'operator')
        self.assertEqual(payload['projectId'], 'project')
        self.assertEqual(payload['prompt'], 'file task')
        self.assertEqual(payload['presetId'], 'custom')
        self.assertEqual(payload['model'], 'gpt-test')
        self.assertEqual(payload['effort'], 'high')
        self.assertEqual(payload['host'], 'codex')
        self.assertEqual(self.requests[0][1]['X-Tower-Caller'], 'test')

    def test_chat_source_env_fallback(self):
        for key in ('TOWER_SESSION_ID', 'SESSION_BOARD_ROOT_SESSION', 'TOWER_ROOT_SESSION'):
            proc = self.run_cli('--chat', '--prompt', 'task', env={key: ROOT, 'TOWER_TEAM_ROLE_MENTION': 'coder'})
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertTrue(self.requests[-1][2]['chat'])
            self.assertEqual(self.requests[-1][2]['source_session_id'], ROOT)
            self.assertEqual(self.requests[-1][2]['source_role_id'], 'coder')

    def test_invalid_uuid_port_newline_and_empty_prompt_do_not_send(self):
        for extra in (['--source-session', 'invalid'], ['--port', '0'], ['--port', '65536'],
                      ['--caller', 'bad\ncaller'], ['--source-role', 'bad\rrole']):
            proc = self.run_cli('--chat', '--prompt', 'task', *extra)
            self.assertNotEqual(proc.returncode, 0)
            self.assertTrue(proc.stderr)
        proc = self.run_cli('--chat', '--prompt', '')
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual(self.requests, [])

    def test_unsafe_tokens_rejected_and_errors_not_retried(self):
        token = self.data / 'token'
        token.chmod(0o644)
        proc = self.run_cli('--chat', '--prompt', 'task')
        self.assertNotEqual(proc.returncode, 0)
        token.chmod(0o600)
        target = self.data / 'real-token'
        token.rename(target)
        token.symlink_to(target)
        proc = self.run_cli('--chat', '--prompt', 'task')
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual(self.requests, [])
        token.unlink()
        target.rename(token)
        self.status, self.response = 503, {'error': 'fixture unavailable'}
        proc = self.run_cli('--chat', '--prompt', 'task')
        self.assertEqual(proc.returncode, 1)
        self.assertIn('503', proc.stderr)
        self.assertIn('fixture unavailable', proc.stderr)
        self.assertEqual(len(self.requests), 1)
