"""Environment inheritance, Hook admission, and process ancestry regressions."""
from contextlib import ExitStack
import http.client
import json
import os
from pathlib import Path
import sys
import tempfile
from threading import RLock
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

import antigravity_sessions
import app_server_bridge
import board_hook_dispatch
import cli_continuations
import cli_turn_runner
import session_hosts
from tatai import identity, paths
from tatai.core import final_gate, hook_bridge, runner_identity
from tatai.hosts import adapter
from tatai.hosts.antigravity.acp import AcpTurnRunner
from tatai.install import rename_switch
from tatai.web.handlers import antigravity as agy_handler
from tests import test_antigravity_http as agy_http


ROOT = '11111111-2222-4333-8444-555555555555'
NATIVE = '22222222-3333-4444-8555-666666666666'
LAUNCH = '33333333-4444-4555-8666-777777777777'


class RunnerIdentityIsolationTests(unittest.TestCase):
    def setUp(self):
        scratch = self.enterContext(tempfile.TemporaryDirectory())
        self.data = Path(scratch)
        self.enterContext(patch.object(paths, 'DATA_DIR', self.data))
        self.enterContext(patch.object(session_hosts, 'DB', self.data / 'session-hosts.sqlite3'))
        self.board = SimpleNamespace(lock=RLock(), sessions={}, followups={}, antigravity_launches={},
                                     excluded_sessions=set())

    def _runner(self, provider, *, root=ROOT, sid=NATIVE):
        if provider == 'codex':
            return app_server_bridge.AppServerBridge(sid, '任务', lambda *_a, **_kw: None,
                                                      self.data / 'codex.log', root_session_id=root)
        return cli_turn_runner.CliTurnRunner(provider, root_session_id=root, cwd=str(self.data), command=['cli'])

    def _claim(self, provider, *, root=ROOT, native=NATIVE, from_env=True, **extra):
        return {'session_id': session_hosts.canonical(provider, native), 'native_session_id': native,
                'root_session_id': root, 'cli_runner': True, 'cli_runner_env': from_env, **extra}

    def test_producers_scrub_all_brands_and_set_current_provider(self):
        inherited = dict.fromkeys(identity.RUNNER_IDENTITY_ENV_KEYS, 'stale')
        inherited.update(CODEX_THREAD_ID='old-codex', UNRELATED='keep')
        with patch.dict(os.environ, inherited):
            env = cli_turn_runner.clean_cli_env(provider='claude', root_session_id=ROOT)
            self.assertEqual({k: v for k, v in env.items() if k in inherited}, {
                identity.ENV_CLI_RUNNER: '1', identity.ENV_CLI_PROVIDER: 'claude',
                identity.ENV_ROOT_SESSION: ROOT, 'UNRELATED': 'keep',
                identity.ENV_SOURCE_SESSION: ROOT,
                identity.ENV_DISPATCH_SCRIPT: str(Path(cli_turn_runner.__file__).resolve().with_name('tower_dispatch.py')),
            })
            for isolated in (adapter._clean_probe_env(), final_gate.isolated_environment()):
                self.assertTrue(identity.RUNNER_IDENTITY_ENV_KEYS.isdisjoint(isolated))
                self.assertNotIn('CODEX_THREAD_ID', isolated)
            runner = self._runner('codex')
            with patch.object(app_server_bridge, 'resolve_codex_cli', return_value='codex'), \
                    patch.object(runner, '_start_process', side_effect=app_server_bridge.BridgeError('fixture')) as start:
                runner.run()
            env = start.call_args.kwargs['env']
            self.assertEqual({k: v for k, v in env.items() if k in inherited}, {
                identity.ENV_CLI_RUNNER: '1', identity.ENV_CLI_PROVIDER: 'codex',
                identity.ENV_ROOT_SESSION: ROOT, 'CODEX_THREAD_ID': 'old-codex', 'UNRELATED': 'keep',
                identity.ENV_SOURCE_SESSION: ROOT,
                identity.ENV_DISPATCH_SCRIPT: str(Path(app_server_bridge.__file__).resolve().with_name('tower_dispatch.py')),
            })
            acp = AcpTurnRunner(root_session_id=ROOT, cwd=str(self.data), prompt='任务', command=['agy'], ephemeral=True)
            self.assertTrue(identity.RUNNER_IDENTITY_ENV_KEYS.isdisjoint(acp.env))
        for profile, prefix in ((rename_switch.LEGACY_IDENTITY, 'SESSION_BOARD'),
                                (rename_switch.TATAI_TARGET_IDENTITY, 'TATAI'),
                                (rename_switch.TOWER_TARGET_IDENTITY, 'TOWER')):
            self.assertEqual(profile['ENV_CLI_PROVIDER'], prefix + '_CLI_PROVIDER')

    def test_cross_provider_is_stripped_even_while_codex_runs(self):
        self.board.sessions[ROOT] = {'status': 'running'}  # Legacy Codex record.
        self.board.followups[ROOT] = {'status': 'running', 'bridge': self._runner('codex')}
        for host in ('claude', 'antigravity'):
            for from_env in (False, True):
                with self.subTest(host=host, from_env=from_env):
                    event = self._claim(host, from_env=from_env)
                    self.assertEqual(runner_identity.validate_hook_runner_claims(self.board, host, event),
                                     {'reason': 'root_provider_mismatch'})
                    self.assertFalse(event['cli_runner'])
                    self.assertIsNone(event['root_session_id'])

    def test_explicit_provider_and_persisted_ownership_are_independent(self):
        root = session_hosts.register('claude', ROOT)
        event = self._claim('antigravity', root=root, from_env=False)
        self.assertEqual(runner_identity.validate_hook_runner_claims(self.board, 'antigravity', event),
                         {'reason': 'root_provider_mismatch'})
        event = {'session_id': NATIVE, 'cliRunner': True, 'cliProvider': ' CLAUDE ',
                 'cliRunnerEnv': True, 'hookPpid': 12}
        self.assertEqual(runner_identity.validate_hook_runner_claims(self.board, 'codex', event),
                         {'reason': 'provider_mismatch'})
        self.assertFalse(event['cli_runner'])

    def test_same_host_expired_runner_is_stripped_for_every_host(self):
        for host in ('codex', 'claude', 'antigravity'):
            with self.subTest(host=host):
                root_sid = session_hosts.canonical(host, ROOT)
                runner = self._runner(host, root=root_sid)
                runner.completed = True
                self.board.sessions[root_sid] = {'provider': host}
                self.board.followups[root_sid] = {'status': 'running', 'bridge': runner}
                self.board.antigravity_launches[LAUNCH] = {'runner': runner}
                for native in (NATIVE, ROOT):
                    ev = self._claim(host, root=root_sid, native=native,
                                     launch_id=LAUNCH if host == 'antigravity' else None)
                    self.assertIsNotNone(runner_identity.validate_hook_runner_claims(self.board, host, ev))
                    self.assertFalse(ev['cli_runner'])
                    self.assertIsNone(ev['root_session_id'])
                    self.assertIsNone(ev['launch_id'])

    def test_live_runner_requires_process_ancestry_and_codex_thread_match(self):
        for host in ('codex', 'claude', 'antigravity'):
            with self.subTest(host=host):
                runner = self._runner(host)
                runner.process = SimpleNamespace(pid=os.getppid())
                self.board.sessions[ROOT] = {'provider': host}
                self.board.followups[ROOT] = {'status': 'starting', 'bridge': runner}
                event = self._claim(host, hook_ppid=os.getpid())
                self.assertIsNone(runner_identity.validate_hook_runner_claims(self.board, host, event))
                self.assertTrue(event['cli_runner'])
                self.assertEqual(event['root_session_id'], ROOT)
                wrong_process = self._claim(host, hook_ppid=1)
                self.assertEqual(runner_identity.validate_hook_runner_claims(self.board, host, wrong_process),
                                 {'reason': 'runner_process_mismatch'})
                if host == 'codex':
                    runner.task_id = LAUNCH
                    event = self._claim(host, hook_ppid=os.getpid())
                    self.assertEqual(runner_identity.validate_hook_runner_claims(self.board, host, event),
                                     {'reason': 'inactive_root'})

    def test_registered_legacy_claude_continuation_is_accepted(self):
        root = session_hosts.register('claude', ROOT)
        cli_continuations.bind_child(root, 'claude', NATIVE, mode='fork', cwd=str(self.data))
        event = self._claim('claude', root=root, from_env=False)
        self.assertIsNone(runner_identity.validate_hook_runner_claims(self.board, 'claude', event))
        self.assertEqual(event['root_session_id'], root)

    def test_antigravity_accepts_a_live_acp_or_cli_launch_for_its_own_session(self):
        acp = AcpTurnRunner(root_session_id=ROOT, cwd=str(self.data), prompt='任务', command=['agy'])
        for runner in (acp, self._runner('antigravity')):
            with self.subTest(runner=type(runner).__name__):
                runner.process = SimpleNamespace(pid=os.getppid())
                self.board.antigravity_launches[LAUNCH] = info = {'runner': runner, 'session_id': None}
                event = self._claim('antigravity', root=None, launch_id=LAUNCH, hook_ppid=os.getpid())
                self.assertIsNone(runner_identity.validate_hook_runner_claims(self.board, 'antigravity', event))
                self.assertEqual(event['launch_id'], LAUNCH)
                self.assertTrue(event['cli_runner'])
                sid = event['session_id']
                info['session_id'] = sid
                event = self._claim('antigravity', root=sid, launch_id=LAUNCH, hook_ppid=os.getpid())
                self.assertIsNone(runner_identity.validate_hook_runner_claims(self.board, 'antigravity', event))
                self.assertEqual((event['root_session_id'], event['launch_id']), (sid, LAUNCH))
                event = self._claim('antigravity', root=None, launch_id=LAUNCH, hook_ppid=1)
                self.assertEqual(runner_identity.validate_hook_runner_claims(self.board, 'antigravity', event),
                                 {'reason': 'runner_process_mismatch'})
                info['session_id'] = ROOT
                event = self._claim('antigravity', root=None, launch_id=LAUNCH, hook_ppid=os.getpid())
                self.assertIsNotNone(runner_identity.validate_hook_runner_claims(self.board, 'antigravity', event))
                self.assertIsNone(event['launch_id'])

    def test_process_ancestry_lookup_is_bounded_and_handles_missing_processes(self):
        self.assertEqual(runner_identity._parent_pid(os.getpid()), os.getppid())
        self.assertIsNone(runner_identity._parent_pid(2**31 - 1))
        self.assertTrue(runner_identity.is_pid_descendant(os.getpid(), os.getppid()))
        with patch.object(runner_identity, '_parent_pid', side_effect={90: 91, 91: 90}.get):
            self.assertFalse(runner_identity.is_pid_descendant(90, 20))
            self.assertIsNone(runner_identity.is_pid_descendant(90, 20, max_depth=1))
            self.assertIsNone(runner_identity.is_pid_descendant(88, 20))


class DesktopRunnerIdentityHttpTests(unittest.TestCase):
    def _fixture(self, resources):
        fixture = agy_http.AntigravityHttpTests()
        resources.callback(fixture.doCleanups)
        fixture.setUp()
        resources.enter_context(patch.object(antigravity_sessions, 'GEMINI_HOME', fixture.root / 'gemini'))
        return fixture

    def test_packaged_antigravity_client_and_server_validate_runner_identity(self):
        plugin_path = (Path(__file__).resolve().parents[1]
                       / 'plugins/session-board-antigravity/scripts/antigravity_hook_client.py')
        source = rename_switch._rewrite_plugin_client_text(plugin_path.read_text(encoding='utf-8'), 'tower')
        client = ModuleType('tower_antigravity_hook_client')
        exec(compile(source, str(plugin_path), 'exec'), client.__dict__)

        with ExitStack() as resources:
            fixture = self._fixture(resources)
            resources.enter_context(patch.object(client, '_board_port', return_value=fixture.port))
            policy = resources.enter_context(patch.object(hook_bridge, 'request_policy', return_value={}))
            sid = session_hosts.canonical('antigravity', fixture.native)
            fixture.board.sessions[ROOT] = {'status': 'completed', 'provider': 'codex'}
            runner = cli_turn_runner.CliTurnRunner(
                'antigravity', root_session_id=sid, cwd=str(fixture.workspace), command=['agy'],
                target_native_id=fixture.native,
            )
            runner.process = SimpleNamespace(pid=os.getppid())
            fixture.board.followups[sid] = {'status': 'running', 'bridge': runner}
            raw = json.dumps({
                'conversationId': fixture.native,
                'cwd': str(fixture.workspace),
                'workspacePaths': [str(fixture.workspace)],
                'lastUserInput': '联调验证',
            })
            legacy = {'SESSION_BOARD_CLI_RUNNER': '1', 'SESSION_BOARD_ROOT_SESSION': ROOT,
                      'CODEX_THREAD_ID': ROOT}
            # Keep the old identity present while the packaged Tower prefix takes precedence.
            tower = dict(legacy, TOWER_CLI_RUNNER='1', TOWER_ROOT_SESSION=sid,
                         TOWER_CLI_PROVIDER='antigravity')
            for label, env, inherited, active in (
                ('legacy-codex', legacy, False, False),
                ('foreign-provider', dict(tower, TOWER_CLI_PROVIDER='codex'), False, False),
                ('active', tower, True, True),
                ('completed', tower, True, False),
            ):
                with self.subTest(case=label):
                    runner.completed = label == 'completed'
                    runner_fields = {'cliRunner': True, 'rootSessionId': sid, 'cliProvider': 'antigravity',
                                     'cliRunnerEnv': True, 'hookPpid': os.getppid()} if inherited else {}
                    with patch.dict(os.environ, env):
                        payload = client._enrich_payload(raw, 'PreInvocation')
                    self.assertEqual(payload, dict(json.loads(raw), hookEventName='PreInvocation', **runner_fields))

                    policy.reset_mock()
                    response = client._post('/internal/antigravity-hooks', payload, fixture.board.token)
                    self.assertEqual(response['session_id'], sid)
                    policy.assert_called_once()
                    event = policy.call_args.args[1]
                    self.assertEqual(event['cli_runner'], active)
                    self.assertEqual(event['root_session_id'], sid if active else None)
                    self.assertEqual(hook_bridge._session_key(event), ('antigravity', sid))
                    self.assertNotIn(sid, fixture.board.excluded_sessions)

    def test_desktop_first_hook_after_codex_leak_recovers_launch_archive_and_worktree(self):
        for modern in (False, True):
            with self.subTest(modern=modern), ExitStack() as resources:
                fixture = self._fixture(resources)
                archive, context = fixture.start_archive_policy()
                launch_id, prompt = fixture.register_archive_test_launch()
                fixture.board.sessions[ROOT] = {'status': 'completed', 'provider': 'codex'}
                claims = {'cliRunner': True, 'rootSessionId': ROOT}
                if modern:
                    # The old launcher may have left no provider variable even with an updated client.
                    claims.update(cliRunnerEnv=True, hookPpid=os.getpid())
                response = fixture.hook('PreInvocation', transcriptPath='', lastUserInput=prompt, **claims)
                sid = session_hosts.canonical('antigravity', fixture.native)
                self.assertEqual(response['session_id'], sid)
                self.assertIn(context, response['output']['injectSteps'])
                self.assertEqual(fixture.board.sessions[sid]['launch_id'], launch_id)
                self.assertEqual(archive.requests[0]['body']['session_id'], sid)
                self.assertNotIn(sid, fixture.board.excluded_sessions)
                record = {'worktree_path': str(fixture.root / 'worktree'), 'repo_root': str(fixture.workspace),
                          'status': 'active'}
                with patch.object(agy_handler, 'bound_worktree', return_value=record) as binding:
                    guarded = fixture.hook('PreToolUse', toolCall={
                        'name': 'edit_file', 'args': {'Path': str(fixture.workspace / 'main.py')},
                    }, **claims)
                self.assertEqual(guarded['output']['decision'], 'deny')
                self.assertIn(sid, binding.call_args.args)
                self.assertNotIn(ROOT, binding.call_args.args)

    def test_same_host_desktop_hook_does_not_bind_or_exclude_unrelated_native_session(self):
        with ExitStack() as resources:
            fixture = self._fixture(resources)
            runner = cli_turn_runner.CliTurnRunner('antigravity', root_session_id=ROOT,
                                                  cwd=str(fixture.workspace), command=['agy'], target_native_id=NATIVE)
            runner.process = SimpleNamespace(pid=os.getpid())
            fixture.board.sessions[ROOT] = {'status': 'running', 'provider': 'antigravity'}
            fixture.board.followups[ROOT] = {'status': 'running', 'bridge': runner}
            with patch.object(hook_bridge, 'request_policy', return_value={}) as policy:
                response = fixture.hook('PreInvocation', cliRunner=True, rootSessionId=ROOT,
                                        cliProvider='antigravity', cliRunnerEnv=True, hookPpid=1)
            sid = response['session_id']
            event = policy.call_args.args[1]
            self.assertEqual(sid, session_hosts.canonical('antigravity', fixture.native))
            self.assertFalse(event['cli_runner'])
            self.assertIsNone(event['root_session_id'])
            self.assertNotIn(sid, fixture.board.excluded_sessions)
            self.assertEqual(runner.native_session_id, NATIVE)

    def test_codex_and_claude_ingress_strip_claims_before_dispatch_and_policy(self):
        with ExitStack() as resources:
            fixture = self._fixture(resources)
            claude_root = session_hosts.register('claude', ROOT)
            fixture.board.sessions[ROOT] = {'provider': 'codex', 'status': 'running'}
            for host, endpoint, fields in (
                ('codex', '/internal/board-hooks', {'cliRunner': True, 'rootSessionId': claude_root,
                                                   'cliRunnerEnv': True, 'hookPpid': os.getpid()}),
                ('claude', '/internal/claude-hooks', {'cliRunner': True, 'rootSessionId': ROOT}),
            ):
                with self.subTest(host=host), \
                        patch.object(board_hook_dispatch, 'dispatch', wraps=board_hook_dispatch.dispatch) as dispatch, \
                        patch.object(hook_bridge, 'request_policy', return_value={}) as policy:
                    conn = http.client.HTTPConnection('127.0.0.1', fixture.port, timeout=5)
                    try:
                        payload = {'hook_event_name': 'SessionStart', 'session_id': NATIVE, **fields}
                        conn.request('POST', endpoint, json.dumps(payload),
                                     {'Content-Type': 'application/json', 'X-Board-Token': fixture.board.token})
                        response = conn.getresponse()
                        self.assertEqual(response.status, 200, response.read())
                    finally:
                        conn.close()
                    seen = policy.call_args.args[1]
                    expected = session_hosts.canonical(host, NATIVE)
                    self.assertEqual(hook_bridge._session_key(seen), (host, expected))
                    self.assertFalse(seen['cli_runner'])
                    self.assertIsNone(seen['root_session_id'])
                    if host == 'codex':
                        dispatched = dispatch.call_args.args[0]
                        self.assertIsNone(dispatched['root_session_id'])
