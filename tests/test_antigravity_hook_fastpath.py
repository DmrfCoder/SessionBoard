"""Unit tests for Workstream 1A: Antigravity hook fast-path, throttled persistence, and service_control fast-check."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import io
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(REPO_ROOT / 'scripts') not in sys.path:
    sys.path.insert(1, str(REPO_ROOT / 'scripts'))

import antigravity_hook  # noqa: E402
import antigravity_hook_dispatch  # noqa: E402
import service_control  # noqa: E402
from tatai import paths  # noqa: E402
from tatai.core import goal_ledger, hook_spool  # noqa: E402
from tatai.web.handlers.antigravity import AntigravityHandlers  # noqa: E402

CLIENT_PATH = REPO_ROOT / 'plugins' / 'session-board-antigravity' / 'scripts' / 'antigravity_hook_client.py'
_client_spec = importlib.util.spec_from_file_location('test_antigravity_hook_client_mod', CLIENT_PATH)
hook_client = importlib.util.module_from_spec(_client_spec)
_client_spec.loader.exec_module(hook_client)


class HookClientEnvironmentTests(unittest.TestCase):
    def enrich(self, env, payload=None):
        with patch.dict(os.environ, env, clear=True), patch.object(hook_client.os, 'getppid', return_value=5432):
            return hook_client._enrich_payload(json.dumps(payload or {}).encode(), 'PreInvocation')

    def test_plugin_rejects_foreign_provider_and_legacy_codex_leak(self):
        base = {'SESSION_BOARD_CLI_RUNNER': '1', 'SESSION_BOARD_ROOT_SESSION': 'old-codex',
                'SESSION_BOARD_AGY_LAUNCH_ID': 'old-launch'}
        for extra in ({'SESSION_BOARD_CLI_PROVIDER': 'codex'}, {'CODEX_THREAD_ID': 'old-codex'}):
            with self.subTest(extra=extra):
                self.assertEqual(self.enrich({**base, **extra}), {'hookEventName': 'PreInvocation'})

    def test_plugin_legacy_and_tower_identity_provenance(self):
        for prefix, provider in (('SESSION_BOARD_', ''), ('TOWER_', 'antigravity')):
            with self.subTest(prefix=prefix):
                value = self.enrich({prefix + 'CLI_RUNNER': '1', prefix + 'ROOT_SESSION': 'root',
                                     prefix + 'AGY_LAUNCH_ID': 'launch', prefix + 'CLI_PROVIDER': provider})
                self.assertTrue(value['cliRunner'])
                self.assertTrue(value['cliRunnerEnv'])
                self.assertEqual(value['hookPpid'], 5432)
                self.assertEqual(value['rootSessionId'], 'root')
                self.assertEqual(value['launchId'], 'launch')
                if provider:
                    self.assertEqual(value['cliProvider'], provider)

    def test_plugin_explicit_fields_are_not_overridden_or_marked(self):
        explicit = {'cliRunner': False, 'rootSessionId': 'explicit', 'launchId': 'explicit'}
        value = self.enrich({'TOWER_CLI_RUNNER': '1', 'TOWER_ROOT_SESSION': 'environment',
                             'TOWER_AGY_LAUNCH_ID': 'environment', 'TOWER_CLI_PROVIDER': 'antigravity'}, explicit)
        self.assertEqual(value, {**explicit, 'hookEventName': 'PreInvocation'})


class _ByteStream:
    def __init__(self, content=b''):
        self.buffer = io.BytesIO(content)

    def write(self, text):
        return self.buffer.write(text.encode())

    def flush(self):
        pass


def _closed_ephemeral_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(('127.0.0.1', 0))
        return probe.getsockname()[1]


class _FakeClock:
    now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def _start_fake_board(handler_fn):
    class _Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get('Content-Length') or 0)
            body = json.loads(self.rfile.read(length)) if length else {}
            status, resp_obj = handler_fn(self.path, self.headers.get('X-Board-Token'), body)
            self.send_response(status)
            if isinstance(resp_obj, dict):
                raw = json.dumps(resp_obj, ensure_ascii=False).encode('utf-8')
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
            else:
                raw = str(resp_obj).encode('utf-8')
                self.send_header('Content-Type', 'text/plain')
                self.send_header('Content-Length', str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(('127.0.0.1', 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.02}, daemon=True)
    thread.start()
    return server, thread


class AntigravityHookFastPathTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data = Path(tmp.name).resolve()
        self.token = 'fast-token-123'
        (self.data / 'token').write_text(self.token, encoding='utf-8')

    def _run_hook(self, raw_bytes, argv=None, extra_env=None):
        stdin = _ByteStream(raw_bytes)
        stdout = io.StringIO()
        stderr = io.StringIO()
        env = dict(extra_env or {})
        with patch.object(antigravity_hook, 'DATA_DIR', self.data), \
                patch.dict(os.environ, env), \
                patch.object(sys, 'argv', argv or ['antigravity_hook.py']), \
                patch.object(sys, 'stdin', stdin), \
                patch.object(sys, 'stdout', stdout), \
                patch.object(sys, 'stderr', stderr):
            rc = antigravity_hook.main()
        return rc, stdout.getvalue(), stderr.getvalue()

    def test_fast_post_succeeds_without_ensure_server(self):
        seen = []

        def handle(path, tok, body):
            seen.append((path, tok, body))
            return 200, {'output': {'decision': 'allow', 'reason': 'fast-ok'}, 'wait': None}

        server, thread = _start_fake_board(handle)
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)
        port = server.server_address[1]

        payload = {
            'conversationId': '11111111-1111-4111-8111-111111111111',
            'toolCall': {'name': 'read_file', 'args': {'Path': 'a.py'}},
        }
        with patch.object(service_control, 'ensure_server', side_effect=AssertionError('must not run ensure_server')):
            rc, out, err = self._run_hook(
                json.dumps(payload).encode(),
                argv=['antigravity_hook.py', '--event', 'PreToolUse'],
                extra_env={
                    'BOARD_PORT': str(port),
                    'SESSION_BOARD_AGY_LAUNCH_ID': '22222222-2222-4222-8222-222222222222',
                    'SESSION_BOARD_CLI_RUNNER': '1',
                    'SESSION_BOARD_ROOT_SESSION': '33333333-3333-4333-8333-333333333333',
                    'ANTIGRAVITY_LS_ADDRESS': '127.0.0.1:41234',
                },
            )
        self.assertEqual(rc, 0)
        self.assertEqual(err, '')
        self.assertEqual(json.loads(out), {'decision': 'allow', 'reason': 'fast-ok'})
        self.assertEqual(len(seen), 1)
        path, tok, body = seen[0]
        self.assertEqual(path, '/internal/antigravity-hooks')
        self.assertEqual(tok, self.token)
        self.assertEqual(body['hookEventName'], 'PreToolUse')
        self.assertEqual(body['launchId'], '22222222-2222-4222-8222-222222222222')
        self.assertTrue(body['cliRunner'])
        self.assertTrue(body['cliRunnerEnv'])
        self.assertEqual(body['hookPpid'], os.getppid())
        self.assertEqual(body['hookParentPid'], os.getppid())
        self.assertEqual(body['rootSessionId'], '33333333-3333-4333-8333-333333333333')
        self.assertEqual(body['lsHttpPort'], 41234)
        thread.join(timeout=1)

    def test_fast_post_handles_wait_ticket_without_ensure_server(self):
        calls = []

        def handle(path, tok, body):
            calls.append((path, body))
            if path == '/internal/antigravity-hooks':
                return 200, {'output': None, 'wait': {'ticket': 'wt-1'}}
            if path == '/internal/antigravity-hooks/wait':
                self.assertEqual(body['ticket'], 'wt-1')
                self.assertTrue(body.get('replay'))
                return 200, {'done': True, 'output': {'decision': 'deny', 'reason': 'answered'}}
            raise AssertionError(path)

        server, thread = _start_fake_board(handle)
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)
        port = server.server_address[1]

        payload = {'conversationId': '11111111-1111-4111-8111-111111111111', 'toolCall': {'name': 'ask_question'}}
        with patch.object(service_control, 'ensure_server', side_effect=AssertionError('must not run ensure_server')):
            rc, out, err = self._run_hook(
                json.dumps(payload).encode(),
                argv=['antigravity_hook.py', '--event', 'PreToolUse'],
                extra_env={'BOARD_PORT': str(port)},
            )
        self.assertEqual(rc, 0)
        self.assertEqual(err, '')
        self.assertEqual(json.loads(out), {'decision': 'deny', 'reason': 'answered'})
        self.assertEqual([c[0] for c in calls], ['/internal/antigravity-hooks', '/internal/antigravity-hooks/wait'])
        thread.join(timeout=1)

    def test_service_disabled_marker_skips_post_ensure_server_and_spool(self):
        (self.data / 'service-disabled.json').write_text('{"uninstalled_at": 1}', encoding='utf-8')
        with patch.object(antigravity_hook, 'post', side_effect=AssertionError('must not post')), \
                patch.object(service_control, 'ensure_server', side_effect=AssertionError('must not ensure_server')):
            rc1, out1, _ = self._run_hook(
                b'{"conversationId":"11111111-1111-4111-8111-111111111111"}',
                argv=['antigravity_hook.py', '--event', 'PreToolUse'],
            )
            rc2, out2, _ = self._run_hook(
                b'{"hookEventName":"Stop","conversationId":"11111111-1111-4111-8111-111111111111"}',
                argv=['antigravity_hook.py'],
            )
        self.assertEqual((rc1, json.loads(out1)), (0, {'decision': 'allow'}))
        self.assertEqual((rc2, json.loads(out2)), (0, {'decision': 'allow'}))
        self.assertEqual(hook_spool.pending_count(self.data), 0)

    def test_fast_post_falls_back_to_ensure_server_on_connection_error_and_missing_token(self):
        # 1) ConnectionRefusedError -> falls back to ensure_server -> spools non-blocking PreInvocation when offline
        closed_port = _closed_ephemeral_port()
        with patch.object(service_control, 'ensure_server', return_value=False) as ensure_mock:
            rc, out, _ = self._run_hook(
                json.dumps({'conversationId': '11111111-1111-4111-8111-111111111111'}).encode(),
                argv=['antigravity_hook.py', '--event', 'PreInvocation'],
                extra_env={'BOARD_PORT': str(closed_port)},
            )
        ensure_mock.assert_called_once()
        self.assertEqual((rc, json.loads(out)), (0, {}))
        self.assertEqual(hook_spool.pending_count(self.data), 1)

        # 2) Missing token -> falls back to ensure_server; when ensure_server succeeds & creates token, posts successfully
        (self.data / 'token').unlink()
        seen = []

        def handle(path, tok, body):
            seen.append((path, tok, body['hookEventName']))
            return 200, {'output': {'decision': 'allow'}, 'wait': None}

        server, thread = _start_fake_board(handle)
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)

        def create_token_and_succeed(**_kw):
            (self.data / 'token').write_text('cold-start-tok', encoding='utf-8')
            return True

        with patch.object(service_control, 'ensure_server', side_effect=create_token_and_succeed) as ensure_mock:
            rc, out, _ = self._run_hook(
                json.dumps({'conversationId': '11111111-1111-4111-8111-111111111111'}).encode(),
                argv=['antigravity_hook.py', '--event', 'PreToolUse'],
                extra_env={'BOARD_PORT': str(server.server_address[1])},
            )
        ensure_mock.assert_called_once()
        self.assertEqual((rc, json.loads(out)), (0, {'decision': 'allow'}))
        self.assertEqual(seen, [('/internal/antigravity-hooks', 'cold-start-tok', 'PreToolUse')])
        thread.join(timeout=1)

    def test_fast_post_and_fallback_use_event_timeouts(self):
        cases = (
            ('PreInvocation', {}, 8.0, 8.0),
            ('UserPromptSubmit', {}, 8.0, 8.0),
            ('PostInvocation', {}, 4.0, 4.0),
            ('PreToolUse', {'toolCall': {'name': 'ask_question'}}, 5.0, 5.0),
            ('PreToolUse', {'toolCall': {'name': 'read_file'}}, 5.0, 5.0),
            ('Stop', {}, 5.0, 5.0),
        )
        output = {'decision': 'deny', 'reason': 'ok'}
        for event, fields, fast_timeout, fallback_timeout in cases:
            with self.subTest(event=event), \
                    patch.object(antigravity_hook, 'post', side_effect=[
                        ConnectionRefusedError('cold start'), {'output': output},
                    ]) as post, \
                    patch.object(service_control, 'ensure_server', return_value=True) as ensure:
                rc, out, _ = self._run_hook(
                    json.dumps(fields).encode(),
                    argv=['antigravity_hook.py', '--event', event],
                )
                self.assertEqual((rc, json.loads(out)), (0, output))
                self.assertEqual(
                    [call.kwargs['timeout'] for call in post.call_args_list],
                    [fast_timeout, fallback_timeout],
                )
                ensure.assert_called_once()

    def test_fast_post_timeouts_do_not_replay_or_spool(self):
        for event in ('PreInvocation', 'PostInvocation', 'PreToolUse', 'Stop'):
            payload = {'hookEventName': event, 'toolCall': {'name': 'read_file'}}
            for error in (TimeoutError('slow response'), socket.timeout('slow response')):
                with self.subTest(event=event, error=type(error).__name__), \
                        patch.object(antigravity_hook, 'post', side_effect=error) as post, \
                        patch.object(service_control, 'ensure_server') as ensure, \
                        patch.object(antigravity_hook, '_spool_observation') as spool:
                    with self.assertRaises(type(error)):
                        antigravity_hook._try_fast_post(payload, self.data)
                    post.assert_called_once()
                    post.reset_mock()
                    rc, out, err = self._run_hook(json.dumps(payload).encode())
                    self.assertEqual((rc, json.loads(out)), (0, antigravity_hook.default_output(event)))
                    self.assertIn('unavailable: ' + type(error).__name__, err)
                    post.assert_called_once()
                    ensure.assert_not_called()
                    spool.assert_not_called()

    def test_fallback_post_timeout_is_not_spooled(self):
        with patch.object(antigravity_hook, 'post', side_effect=[
                ConnectionRefusedError('cold start'), TimeoutError('accepted but slow'),
        ]) as post, patch.object(service_control, 'ensure_server', return_value=True) as ensure, \
                patch.object(antigravity_hook, '_spool_observation') as spool:
            rc, out, err = self._run_hook(b'{"hookEventName":"PreInvocation"}')
        self.assertEqual((rc, json.loads(out)), (0, {}))
        self.assertEqual(post.call_count, 2)
        ensure.assert_called_once()
        spool.assert_not_called()
        self.assertIn('unavailable: TimeoutError', err)

    def test_question_timeout_preserves_fallback_retry(self):
        payload = {'hookEventName': 'PreToolUse', 'toolCall': {'name': 'ask_question'}}
        with patch.object(antigravity_hook, 'post', side_effect=[
                TimeoutError('slow question'), {'output': {'decision': 'deny', 'reason': 'answered'}},
        ]) as post, patch.object(service_control, 'ensure_server', return_value=True) as ensure:
            rc, out, _ = self._run_hook(json.dumps(payload).encode())
        self.assertEqual((rc, json.loads(out)), (0, {'decision': 'deny', 'reason': 'answered'}))
        self.assertEqual(post.call_count, 2)
        ensure.assert_called_once()

    def test_initial_question_retry_uses_session_grace_and_throttles_board_startup(self):
        output = {'decision': 'deny', 'reason': 'answered'}
        for board_owned in (True, False):
            with self.subTest(board_owned=board_owned):
                clock = _FakeClock()
                ensure_times = []
                payload = {'hookEventName': 'PreToolUse', 'toolCall': {'name': 'ask_question'}}
                if board_owned:
                    payload['launchId'] = 'board-launch'

                def ensure(**_kwargs):
                    ensure_times.append(clock.now)
                    return clock.now >= 24

                def post(path, request, token, **_kwargs):
                    if clock.now < 24:
                        raise ConnectionRefusedError
                    self.assertEqual(token, 'rotated-token')
                    if path.endswith('/wait'):
                        self.assertEqual(request['ticket'], 'recovered')
                        return {'done': True, 'output': output}
                    return {'wait': {'ticket': 'recovered'}}

                def sleep(seconds):
                    clock.sleep(seconds)
                    if clock.now >= 24:
                        (self.data / 'token').write_text('rotated-token')

                clock_api = SimpleNamespace(monotonic=clock.monotonic, sleep=sleep)
                with patch.object(antigravity_hook, 'time', clock_api), \
                        patch.object(antigravity_hook, 'post', side_effect=post), \
                        patch.object(service_control, 'ensure_server', side_effect=ensure):
                    rc, out, err = self._run_hook(json.dumps(payload).encode())
                self.assertEqual((rc, err), (0, ''))
                self.assertEqual(json.loads(out), output if board_owned else {'decision': 'allow'})
                self.assertEqual(clock.now, 24 if board_owned else 20)
                if board_owned:
                    self.assertEqual(ensure_times, [0, 5, 10, 15, 20])

    def test_initial_question_retry_stops_when_service_is_disabled(self):
        clock = _FakeClock()
        disabled = self.data / 'service-disabled.json'

        def disable(seconds):
            clock.sleep(seconds)
            disabled.touch()

        with patch.object(antigravity_hook, 'time', SimpleNamespace(monotonic=clock.monotonic, sleep=disable)), \
                patch.object(antigravity_hook, 'post', side_effect=ConnectionRefusedError) as post, \
                patch.object(service_control, 'ensure_server', return_value=False) as ensure:
            rc, out, _ = self._run_hook(
                b'{"hookEventName":"PreToolUse","cliRunner":true,"toolCall":{"name":"ask_question"}}',
            )
        self.assertEqual((rc, json.loads(out), clock.now), (0, {'decision': 'allow'}, 0.5))
        self.assertEqual(post.call_count, 2)
        ensure.assert_called_once()

    def test_fast_post_http_400_and_403_skip_ensure_server_and_spool(self):
        for status in (400, 403):
            def handle(path, tok, body, code=status):
                return code, 'rejected'

            server, thread = _start_fake_board(handle)
            self.addCleanup(server.shutdown)
            self.addCleanup(server.server_close)
            with patch.object(service_control, 'ensure_server', side_effect=AssertionError('must not run ensure_server')):
                rc, out, err = self._run_hook(
                    json.dumps({'conversationId': '11111111-1111-4111-8111-111111111111'}).encode(),
                    argv=['antigravity_hook.py', '--event', 'PreInvocation'],
                    extra_env={'BOARD_PORT': str(server.server_address[1])},
                )
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(out), {})
            self.assertIn('unavailable: RuntimeError', err)
            self.assertEqual(hook_spool.pending_count(self.data), 0)
            thread.join(timeout=1)


class AntigravityQuestionReconnectTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data = Path(tmp.name)
        self.token_file = self.data / 'token'
        self.token_file.write_text('old-token')
        self.question = {'hookEventName': 'PreToolUse', 'toolCall': {'name': 'ask_question'}}

    def _wait(self, module, clock, post, payload):
        parent = os.getppid()
        if module is hook_client:
            with patch.object(module, 'time', clock), patch.object(module, '_post', side_effect=post):
                return module._wait_for('old-ticket', 'old-token', parent, self.data, payload=payload)
        with patch.object(module, 'time', clock), patch.object(module, 'post', side_effect=post), \
                patch.object(module, 'DATA_DIR', self.data):
            return module.wait_for('old-ticket', 'old-token', parent, payload=payload)

    def test_board_markers_are_recognized_only_in_bounded_transcript_windows(self):
        transcript = self.data / 'transcript.jsonl'
        for module in (antigravity_hook, hook_client):
            for marker in module.BOARD_TRANSCRIPT_MARKERS:
                with self.subTest(module=module.__name__, marker=marker):
                    payload = {'transcriptPath': str(transcript)}
                    padding = b'x' * (300 * 1024)
                    for contents, expected in ((marker + padding, True), (padding + marker, True),
                                               (padding + marker + padding, False)):
                        transcript.write_bytes(contents)
                        self.assertIs(module._is_board_session_payload(payload), expected)

    def test_question_reconnects_after_long_restart_and_reregistration_failures(self):
        answer = {'decision': 'deny', 'reason': 'answered'}
        for module in (antigravity_hook, hook_client):
            for status in (401, 403):
                with self.subTest(module=module.__name__, status=status):
                    self.token_file.write_text('old-token')
                    clock = _FakeClock()
                    auth_rejections = []
                    registrations = []

                    def post(path, request, token, **_kwargs):
                        if clock.now < 65:
                            raise ConnectionRefusedError
                        if token == 'old-token':
                            self.token_file.write_text('new-token')
                            auth_rejections.append(path)
                            raise RuntimeError(f'board answered HTTP {status}')
                        self.assertEqual(token, 'new-token')
                        if not path.endswith('/wait'):
                            registrations.append(clock.now)
                            if len(registrations) == 1:
                                raise ConnectionResetError
                            if len(registrations) == 2:
                                return {}
                            return {'wait': {'ticket': 'new-ticket'}}
                        if request['ticket'] == 'old-ticket':
                            self.assertTrue(request['replay'])
                            return {'done': True, 'lost': True}
                        self.assertEqual(request['ticket'], 'new-ticket')
                        return {'done': True, 'output': answer}

                    payload = dict(self.question, rootSessionId='board-root')
                    self.assertEqual(self._wait(module, clock, post, payload), answer)
                    self.assertEqual(auth_rejections, ['/internal/antigravity-hooks/wait'])
                    self.assertEqual(len(registrations), 3)

    def test_desktop_question_wait_expires_after_sixty_seconds(self):
        for module in (antigravity_hook, hook_client):
            with self.subTest(module=module.__name__):
                clock = _FakeClock()
                post = Mock(side_effect=ConnectionRefusedError)
                self.assertIsNone(self._wait(module, clock, post, self.question))
                self.assertAlmostEqual(clock.now, 60)
                self.assertEqual(post.call_count, 60)

    def test_lost_ticket_without_replacement_expires_at_board_grace(self):
        for module in (antigravity_hook, hook_client):
            with self.subTest(module=module.__name__):
                clock = _FakeClock()

                def post(path, *_args, **_kwargs):
                    return {'lost': True} if path.endswith('/wait') else {}

                self.assertIsNone(self._wait(module, clock, post, dict(self.question, cliRunner=True)))
                self.assertAlmostEqual(clock.now, 900)

    def test_wait_stops_when_service_is_disabled_between_polls(self):
        disabled = self.data / 'service-disabled.json'
        for module in (antigravity_hook, hook_client):
            with self.subTest(module=module.__name__):
                clock = _FakeClock()

                def disable(*_args, **_kwargs):
                    disabled.touch()
                    raise ConnectionRefusedError

                post = Mock(side_effect=disable)
                self.assertIsNone(self._wait(module, clock, post, dict(self.question, cliRunner=True)))
                post.assert_called_once()
                self.assertLessEqual(clock.now, 1.0)
                disabled.unlink()

    def test_wait_exits_on_unchanged_rejected_token(self):
        for module in (antigravity_hook, hook_client):
            with self.subTest(module=module.__name__):
                post = Mock(side_effect=RuntimeError('board answered HTTP 403'))
                self.assertIsNone(self._wait(module, _FakeClock(), post, dict(self.question, cliRunner=True)))
                post.assert_called_once()


class AntigravityHookClientFastPathTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.data = self.root / 'data'
        self.data.mkdir()
        self.release = self.data / 'runtime' / 'releases' / 'rel-1'
        (self.release / 'scripts').mkdir(parents=True)
        (self.release / 'scripts' / 'antigravity_hook.py').write_text('# stub\n', encoding='utf-8')
        (self.data / 'runtime-location.json').write_text(json.dumps({'root': str(self.release)}), encoding='utf-8')
        (self.data / 'token').write_text('client-token', encoding='utf-8')

    def _run_client(self, raw_bytes, argv=None, extra_env=None, patch_data=True):
        stdin = _ByteStream(raw_bytes)
        stdout = _ByteStream()
        stderr = _ByteStream()
        env = dict(extra_env or {})
        ctx = [
            patch.dict(os.environ, env),
            patch.object(hook_client.sys, 'argv', argv or ['antigravity_hook_client.py']),
            patch.object(hook_client.sys, 'stdin', stdin),
            patch.object(hook_client.sys, 'stdout', stdout),
            patch.object(hook_client.sys, 'stderr', stderr),
        ]
        if patch_data:
            ctx.append(patch.object(hook_client, 'DATA', self.data))
        for item in ctx:
            item.start()
            self.addCleanup(item.stop)
        rc = hook_client.main()
        return rc, stdout.buffer.getvalue(), stderr.buffer.getvalue()

    def test_in_process_fast_path_uses_event_timeouts(self):
        cases = (
            ('PreInvocation', {}, 8.0),
            ('UserPromptSubmit', {}, 8.0),
            ('PostInvocation', {}, 4.0),
            ('PreToolUse', {'toolCall': {'name': 'ask_question'}}, 5.0),
            ('PreToolUse', {'toolCall': {'name': 'read_file'}}, 5.0),
            ('Stop', {}, 5.0),
        )
        for event, fields, timeout in cases:
            payload = {'hookEventName': event, **fields}
            with self.subTest(event=event), patch.dict(os.environ, {}, clear=True), \
                    patch.object(hook_client, '_post', return_value={}) as post:
                handled, _, _ = hook_client._try_fast_path(
                    json.dumps(payload).encode(), None, event, os.getppid(), self.data,
                )
                self.assertTrue(handled)
                post.assert_called_once_with(
                    '/internal/antigravity-hooks', {**payload, 'hookParentPid': os.getppid()},
                    'client-token', timeout=timeout,
                )

    def test_in_process_timeout_is_handled_without_subprocess_or_spool(self):
        for event in ('PreInvocation', 'PostInvocation', 'PreToolUse', 'Stop'):
            raw = json.dumps({'hookEventName': event}).encode()
            for error in (TimeoutError('accepted but slow'), socket.timeout('accepted but slow')):
                with self.subTest(event=event, error=type(error).__name__), \
                        patch.object(hook_client, '_post', side_effect=error) as post, \
                        patch.object(hook_client.subprocess, 'Popen') as popen, \
                        patch.object(hook_spool, 'try_spool_event') as spool:
                    self.assertEqual(hook_client._try_fast_path(
                        raw, None, event, os.getppid(), self.data,
                    ), (True, None, type(error).__name__))
                    post.assert_called_once()
                    post.reset_mock()
                    rc, out, err = self._run_client(raw)
                    self.assertEqual((rc, json.loads(out)), (0, json.loads(hook_client.default_bytes(event))))
                    self.assertIn(('unavailable: ' + type(error).__name__).encode(), err)
                    post.assert_called_once()
                    popen.assert_not_called()
                    spool.assert_not_called()

    def test_in_process_blocking_question_timeout_falls_back_to_runtime_retry(self):
        cases = (
            ('PreToolUse', {'toolCall': {'name': 'ask_question'}}, False),
            ('PreInvocation', {}, True),
            ('PreToolUse', {'toolCall': {'name': 'read_file'}}, True),
        )
        for event, fields, handled in cases:
            raw = json.dumps({'hookEventName': event, **fields}).encode()
            for error in (TimeoutError('slow response'), socket.timeout('slow response')):
                with self.subTest(event=event, fields=fields, error=type(error).__name__), \
                        patch.object(hook_client, '_post', side_effect=error) as post:
                    self.assertEqual(hook_client._try_fast_path(
                        raw, None, event, os.getppid(), self.data,
                    ), (handled, None, type(error).__name__ if handled else None))
                    post.assert_called_once()

    def test_in_process_fast_path_emits_200_output_without_subprocess(self):
        seen = []

        def handle(path, tok, body):
            seen.append((path, tok, body))
            return 200, {'output': {'injectSteps': [{'systemMessage': {'systemMessage': 'hi'}}]}, 'wait': None}

        server, thread = _start_fake_board(handle)
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)
        # Verify runtime-location.json is not even required on fast-path
        (self.data / 'runtime-location.json').unlink()

        with patch.object(hook_client.subprocess, 'Popen', side_effect=AssertionError('must not spawn')):
            rc, out, err = self._run_client(
                json.dumps({'conversationId': '11111111-1111-4111-8111-111111111111'}).encode(),
                argv=['antigravity_hook_client.py', '--event', 'PreInvocation'],
                extra_env={'BOARD_PORT': str(server.server_address[1])},
            )
        self.assertEqual(rc, 0)
        self.assertEqual(err, b'')
        self.assertEqual(json.loads(out), {'injectSteps': [{'systemMessage': {'systemMessage': 'hi'}}]})
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0][1], 'client-token')
        self.assertEqual(seen[0][2]['hookEventName'], 'PreInvocation')
        thread.join(timeout=1)

    def test_in_process_board_data_dir_env_override_works(self):
        seen = []

        def handle(path, tok, body):
            seen.append(tok)
            return 200, {'output': {'decision': 'allow'}, 'wait': None}

        server, thread = _start_fake_board(handle)
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)

        with patch.object(hook_client.subprocess, 'Popen', side_effect=AssertionError('must not spawn')):
            rc, out, _ = self._run_client(
                json.dumps({'conversationId': '11111111-1111-4111-8111-111111111111'}).encode(),
                argv=['antigravity_hook_client.py', '--event', 'PreToolUse'],
                extra_env={'BOARD_DATA_DIR': str(self.data), 'BOARD_PORT': str(server.server_address[1])},
                patch_data=False,
            )
        self.assertEqual((rc, json.loads(out)), (0, {'decision': 'allow'}))
        self.assertEqual(seen, ['client-token'])
        thread.join(timeout=1)

    def test_in_process_wait_ticket_polls_and_aborts_on_parent_change(self):
        polls = {'n': 0}

        def handle(path, tok, body):
            if path == '/internal/antigravity-hooks':
                return 200, {'output': None, 'wait': {'ticket': 't-fast'}}
            polls['n'] += 1
            if polls['n'] >= 2:
                return 200, {'done': True, 'output': {'decision': 'allow'}}
            return 200, {'done': False}

        server, thread = _start_fake_board(handle)
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)

        with patch.object(hook_client, 'POLL_INTERVAL', 0.02), \
                patch.object(hook_client.subprocess, 'Popen', side_effect=AssertionError('must not spawn')):
            rc, out, _ = self._run_client(
                json.dumps({
                    'conversationId': '11111111-1111-4111-8111-111111111111',
                    'toolCall': {'name': 'run_command'},
                }).encode(),
                argv=['antigravity_hook_client.py', '--event', 'PreToolUse'],
                extra_env={'BOARD_PORT': str(server.server_address[1])},
            )
        self.assertEqual((rc, json.loads(out)), (0, {'decision': 'allow'}))
        self.assertEqual(polls['n'], 2)
        thread.join(timeout=1)

        # Parent exit during wait -> aborts cleanly and emits default_bytes
        def handle_never_done(path, tok, body):
            if path == '/internal/antigravity-hooks':
                return 200, {'output': None, 'wait': {'ticket': 't-parent-dead'}}
            return 200, {'done': False}

        server2, thread2 = _start_fake_board(handle_never_done)
        self.addCleanup(server2.shutdown)
        self.addCleanup(server2.server_close)
        # Initial parent = 100, then switches to 1 after _try_fast_path checks parent
        ppids = iter([100, 100, 100, 1, 1, 1])
        with patch.object(hook_client, 'POLL_INTERVAL', 0.05), \
                patch.object(hook_client, 'PARENT_CHECK_INTERVAL', 0.02), \
                patch.object(hook_client.os, 'getppid', side_effect=lambda: next(ppids, 1)), \
                patch.object(hook_client.subprocess, 'Popen', side_effect=AssertionError('must not spawn')):
            rc, out, _ = self._run_client(
                json.dumps({
                    'conversationId': '11111111-1111-4111-8111-111111111111',
                    'toolCall': {'name': 'ask_question'},
                }).encode(),
                argv=['antigravity_hook_client.py', '--event', 'PreToolUse'],
                extra_env={'BOARD_PORT': str(server2.server_address[1])},
            )
        self.assertEqual((rc, json.loads(out)), (0, {'decision': 'allow'}))
        thread2.join(timeout=1)

    def test_ignore_env_and_disabled_marker_skip_http_and_subprocess(self):
        for env_key in ('TOWER_IGNORE_SESSION', 'SESSION_BOARD_IGNORE'):
            with patch.object(hook_client, '_post', side_effect=AssertionError('must not post')), \
                    patch.object(hook_client.subprocess, 'Popen', side_effect=AssertionError('must not spawn')):
                rc, out, _ = self._run_client(
                    b'{"hookEventName":"PreToolUse"}',
                    extra_env={env_key: '1'},
                )
            self.assertEqual((rc, json.loads(out)), (0, {'decision': 'allow'}))

        (self.data / 'service-disabled.json').write_text('{"uninstalled_at": 1}', encoding='utf-8')
        with patch.object(hook_client, '_post', side_effect=AssertionError('must not post')), \
                patch.object(hook_client.subprocess, 'Popen', side_effect=AssertionError('must not spawn')):
            rc, out, _ = self._run_client(
                b'{"hookEventName":"Stop"}',
            )
        self.assertEqual((rc, json.loads(out)), (0, {'decision': 'allow'}))

    def test_falls_back_to_subprocess_on_connection_error_or_missing_token_and_validates_locator(self):
        fake_child = SimpleNamespace(
            poll=lambda: 0,
            returncode=0,
            communicate=lambda *a, **kw: (b'{"decision":"deny","reason":"from-child"}', b''),
            kill=lambda: None,
        )
        closed_port = _closed_ephemeral_port()
        with patch.object(hook_client.subprocess, 'Popen', return_value=fake_child) as popen:
            rc, out, _ = self._run_client(
                b'{"conversationId":"11111111-1111-4111-8111-111111111111"}',
                argv=['antigravity_hook_client.py', '--event', 'PreToolUse'],
                extra_env={'BOARD_PORT': str(closed_port)},
            )
        popen.assert_called_once()
        self.assertEqual((rc, json.loads(out)), (0, {'decision': 'deny', 'reason': 'from-child'}))

        # Missing token also falls back to subprocess, and tampered runtime-location.json is rejected
        (self.data / 'token').unlink()
        (self.data / 'runtime-location.json').write_text(json.dumps({'root': '/another/project'}), encoding='utf-8')
        with patch.object(hook_client.subprocess, 'Popen', side_effect=AssertionError('must reject tampered root')):
            rc, out, err = self._run_client(
                b'{"conversationId":"11111111-1111-4111-8111-111111111111"}',
                argv=['antigravity_hook_client.py', '--event', 'PreToolUse'],
            )
        self.assertEqual((rc, json.loads(out)), (0, {'decision': 'allow'}))
        self.assertIn(b'ValueError', err)


class ServiceControlFastCheckTests(unittest.TestCase):
    def test_process_identity_uses_single_ps_call_and_parses_spaced_paths(self):
        uid = os.getuid()
        sample_out = (
            f'  {uid} Thu Dec  3 16:11:00 2026 '
            '/Users/test/Library/Application Support/Tower/runtime/python/bin/python3 '
            '/Users/test/Library/Application Support/Tower/scripts/server.py\n'
        )
        with patch.object(
            service_control,
            '_run',
            return_value=SimpleNamespace(returncode=0, stdout=sample_out, stderr=''),
        ) as run_mock:
            identity = service_control._process_identity(4242, time.monotonic() + 5)

        run_mock.assert_called_once()
        cmd = run_mock.call_args.args[0]
        self.assertEqual(cmd, ['ps', '-p', '4242', '-o', 'uid=,lstart=,command='])
        self.assertEqual(identity['pid'], 4242)
        self.assertEqual(identity['uid'], uid)
        self.assertEqual(identity['started_at'], 'Thu Dec  3 16:11:00 2026')
        self.assertEqual(
            identity['command'],
            '/Users/test/Library/Application Support/Tower/runtime/python/bin/python3 '
            '/Users/test/Library/Application Support/Tower/scripts/server.py',
        )

        # Non-integer UID raises ServiceControlError
        with patch.object(
            service_control,
            '_run',
            return_value=SimpleNamespace(returncode=0, stdout='bad Thu Dec  3 16:11:00 2026 cmd\n', stderr=''),
        ):
            with self.assertRaises(service_control.ServiceControlError):
                service_control._process_identity(4242, time.monotonic() + 5)

        # Non-zero returncode returns None
        with patch.object(
            service_control,
            '_run',
            return_value=SimpleNamespace(returncode=1, stdout='', stderr=''),
        ):
            self.assertIsNone(service_control._process_identity(4242, time.monotonic() + 5))

    def test_ensure_server_deadline_is_not_starved_by_expected_version(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'rel'
            (root / 'scripts').mkdir(parents=True)
            (root / 'scripts' / 'server.py').write_text('# stub\n', encoding='utf-8')
            data = Path(tmp) / 'data'
            data.mkdir()
            service_control.write_service_owner(data, owner='app', paused=False)

            recorded = {}

            def slow_expected_version(_root):
                time.sleep(0.25)
                return 'v-slow'

            def fake_ready(_root, _version, deadline, _managed, _data):
                recorded['remaining'] = deadline - time.monotonic()
                return {'ok': True, 'pid': 999}

            with patch.object(service_control, '_expected_version', side_effect=slow_expected_version), \
                    patch.object(service_control, '_ready', side_effect=fake_ready):
                ok = service_control.ensure_server(root=root, data_dir=data, timeout=0.2)
            self.assertTrue(ok)
            self.assertGreater(recorded['remaining'], 0.1)


class AntigravityActivityThrottleAndMetadataTests(unittest.TestCase):
    def _make_handler(self, data_dir):
        board = SimpleNamespace(
            lock=threading.RLock(),
            sessions={},
            followups={},
            excluded_sessions=set(),
            antigravity_transcripts={},
            save_observed_sessions=Mock(),
        )
        handler = AntigravityHandlers.__new__(AntigravityHandlers)
        handler.server = board
        return handler, board

    def test_record_antigravity_activity_throttles_heartbeats_and_flushes_transitions(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp).resolve()
            with patch.object(paths, 'DATA_DIR', data_dir), \
                    patch('session_hosts.DATA_DIR', data_dir), \
                    patch('session_hosts.DB', data_dir / 'session-hosts.sqlite3'):
                handler, board = self._make_handler(data_dir)
                native = 'aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee'
                clock = {'t': 1000.0}

                def norm(event_name, **extra):
                    return antigravity_hook_dispatch.normalize({
                        'hookEventName': event_name,
                        'conversationId': native,
                        'cwd': tmp,
                        'modelName': 'gemini-4-pro',
                        'lastUserInput': '<USER_REQUEST>\n实现任务\n</USER_REQUEST>',
                        **extra,
                    })

                with patch('tatai.web.handlers.antigravity.time.time', side_effect=lambda: clock['t']):
                    # 1) PreInvocation creates session & persists immediately
                    ev_pre = norm('PreInvocation', invocationNum=1)
                    sid = ev_pre['session_id']
                    handler.record_antigravity_activity(ev_pre)
                    self.assertEqual(board.save_observed_sessions.call_count, 1)

                    # 2) Rapid PreToolUse/PostToolUse heartbeats (< 5s) are throttled
                    for i in range(6):
                        clock['t'] += 0.3
                        handler.record_antigravity_activity(norm('PreToolUse', toolCall={'name': 'read_file'}))
                        clock['t'] += 0.3
                        handler.record_antigravity_activity(norm('PostToolUse', toolCall={'name': 'read_file'}))
                    self.assertEqual(board.save_observed_sessions.call_count, 1)
                    self.assertEqual(board.sessions[sid]['last_activity_at'], clock['t'])
                    self.assertEqual(board.sessions[sid]['last_event'], 'PostToolUse')

                    # 3) After >= 5.0s since last flush, next heartbeat flushes once
                    clock['t'] += 5.1
                    handler.record_antigravity_activity(norm('PreToolUse', toolCall={'name': 'read_file'}))
                    self.assertEqual(board.save_observed_sessions.call_count, 2)

                    # 4) Within 5s, model change flushes immediately
                    clock['t'] += 0.2
                    handler.record_antigravity_activity(norm('PreToolUse', modelName='gemini-4-ultra', toolCall={'name': 'read_file'}))
                    self.assertEqual(board.save_observed_sessions.call_count, 3)

                    # 5) Within 5s, desktop ask_question sets desktop_awaiting_question -> flushes immediately
                    clock['t'] += 0.2
                    handler.record_antigravity_activity(norm('PreToolUse', toolCall={'name': 'ask_question'}))
                    self.assertEqual(board.save_observed_sessions.call_count, 4)

                    # 6) Within 5s, Stop flushes immediately
                    clock['t'] += 0.2
                    handler.record_antigravity_activity(norm('Stop', modelName='gemini-4-ultra', fullyIdle=True))
                    self.assertEqual(board.save_observed_sessions.call_count, 5)

                    # 7) Child CLI continuation rapid heartbeats are throttled, ask_question needs_input flushes immediately
                    board.sessions[sid]['status'] = 'running'
                    child_native = 'bbbbbbbb-cccc-4ddd-8eee-ffffffffffff'
                    clock['t'] += 0.2
                    child_pre = antigravity_hook_dispatch.normalize({
                        'hookEventName': 'PreToolUse',
                        'conversationId': child_native,
                        'cwd': tmp,
                        'cliRunner': True,
                        'rootSessionId': sid,
                        'modelName': 'gemini-4-ultra',
                        'toolCall': {'name': 'read_file'},
                    })
                    child_pre['root_board_sid'] = sid
                    child_pre['is_child_continuation'] = True
                    handler.record_antigravity_activity(child_pre)
                    # Previous Stop updated _observed_persist_at[sid] to clock['t'] - 0.2 (<5s), so child heartbeat is throttled
                    self.assertEqual(board.save_observed_sessions.call_count, 5)

                    clock['t'] += 0.2
                    child_q = dict(child_pre, tool_name='ask_question')
                    handler.record_antigravity_activity(child_q)
                    self.assertEqual(board.save_observed_sessions.call_count, 6)

    def test_preinvocation_keeps_team_delta_without_single_agent_ledger(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(paths, 'DATA_DIR', Path(tmp)):
            handler, _ = self._make_handler(Path(tmp))
            sid = '11111111-1111-4111-8111-111111111111'
            event = {
                'hook_event_name': 'PreInvocation', 'session_id': sid,
                'root_board_sid': sid, 'native_session_id': sid,
                'protocol_prompt': '团队工作内容',
            }
            delta = {'system_message': '编队增量'}
            with (patch('tatai.core.teams.is_team_session', return_value=True),
                  patch('cli_continuations.consume_unsynced_for_app', return_value=None),
                  patch('tatai.core.teams.consume_worker_delta_for_desktop_hook', return_value=delta) as consume,
                  patch.object(goal_ledger, 'record_user_message') as record,
                  patch.object(goal_ledger, 'consume_single_agent_injection') as inject):
                output, wait, _, _ = handler.antigravity_decide(event)
            record.assert_not_called()
            inject.assert_not_called()
            consume.assert_called_once_with(sid)
            self.assertIsNone(wait)
            self.assertEqual(output, {'injectSteps': [{'systemMessage': {'systemMessage': '编队增量'}}]})

    def test_preinvocation_ignores_cli_children_and_system_inputs(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(paths, 'DATA_DIR', Path(tmp)):
            handler, _ = self._make_handler(Path(tmp))
            sid = '11111111-1111-4111-8111-111111111111'
            event = {
                'hook_event_name': 'PreInvocation', 'session_id': sid, 'native_session_id': sid,
                'protocol_prompt': '不会写入单 Agent 账本',
            }
            for flags in ({'cli_runner': True}, {'is_child_continuation': True}, {'subagent': True},
                          {'team_root_session_id': 'team'}, {'input_kind': 'system'},
                          {'input_kind': 'scheduled'}, {'input_kind': 'workflow_internal'}):
                with self.subTest(flags=flags), patch.object(goal_ledger, 'record_user_message') as record:
                    self.assertIsNone(handler._antigravity_goal_context(dict(event, **flags), sid, sid))
                    record.assert_not_called()


if __name__ == '__main__':
    unittest.main()
