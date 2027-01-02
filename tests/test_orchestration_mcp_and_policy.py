"""Local contracts for the independent MCP and policy slice."""
import ast
from contextlib import closing
import importlib.util
import io
import json
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.error import HTTPError, URLError

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
from tatai.core.orchestration.control_mcp import (
    ORCHESTRATION_TOOLS, OrchestrationMCPServer, tools_for_context, validate_tool_call)
from tatai.core.orchestration import runtime_bridge as bridge
from tatai.core.orchestration.contracts import NodeStatus, RunRecord, TaskNode
from tatai.core.orchestration.store import OrchestrationStore
from tatai.core.orchestration.policy import (
    COLD_RULES_CHAR_BUDGET, build_lifecycle_context, classify_entry_route,
    classify_review_tier, delivery_gate, should_promote_mid_run)

spec = importlib.util.spec_from_file_location('tower_mcp_entry', ROOT / 'scripts/tower_orchestration_mcp.py')
entry = importlib.util.module_from_spec(spec)
spec.loader.exec_module(entry)


def task(**extra):
    return dict(task_kind='research', side_effect_class='read_only_idempotent', brief='inspect', **extra)


def request(method, params=None, request_id=1):
    return {'jsonrpc': '2.0', 'id': request_id, 'method': method, 'params': params or {}}


VALID = {
    'tower_dispatch_tasks': {'tasks': [task()]},
    'tower_submit_result': {'status': 'ok', 'summary': 'done', 'verification': {
        'command': 'python3 -B -m unittest', 'exit_code': 0, 'passed_count': 1, 'failed_count': 0},
        'verdict': 'PASS', 'evidence_refs': ['evidence'], 'progress': 'complete'},
    'tower_wait_or_confirm': {'kind': 'async_watch', 'summary': 'watch', 'watch_id': 'job'},
    'tower_cancel_or_replan': {'node_ids': ['node'], 'reason': 'replan'},
    'tower_publish_spec': {'essence': 'goal', 'invariants': ['safe'],
        'root_cause_or_exception': 'root', 'file_boundaries': ['src/a.py'],
        'verify_commands': ['test']},
    'tower_read_context': {'kind': 'blackboard'},
    'tower_update_blackboard': {'goals': ['deliver milestone']},
}


class MCPTests(unittest.TestCase):
    def validate(self, name, arguments, **extra):
        return validate_tool_call(name, arguments, is_team_session=True,
                                  is_coordinator=name != 'tower_submit_result', **extra)

    def test_nonreview_tasks_cannot_submit_verdict(self):
        for kind in ('code', 'ops', 'research', 'plan', 'integrate'):
            for status in ('ok', 'failed', 'blocked', 'waiting'):
                for verdict in ('PASS', 'REVISE'):
                    with self.subTest(kind=kind, status=status, verdict=verdict):
                        valid, payload = self.validate('tower_submit_result',
                            dict(status=status, summary='done', verdict=verdict), task_kind=kind)
                        self.assertFalse(valid)
                        self.assertEqual(payload['error'], 'validation_failed')
                        self.assertEqual(payload['validation_errors'], [{
                            'path': 'arguments.verdict',
                            'message': 'Only review tasks may submit a verdict'}])
            self.assertTrue(self.validate('tower_submit_result',
                dict(status='ok', summary='done'), task_kind=kind)[0])

    def test_successful_review_requires_verdict(self):
        valid, payload = self.validate('tower_submit_result',
            dict(status='ok', summary='done'), task_kind='review')
        self.assertFalse(valid)
        self.assertEqual(payload['validation_errors'], [{
            'path': 'arguments.verdict',
            'message': 'Review completion requires verdict (PASS or REVISE)'}])
        for verdict in ('PASS', 'REVISE'):
            self.assertTrue(self.validate('tower_submit_result',
                dict(status='ok', summary='done', verdict=verdict), task_kind='review')[0])
        for status in ('failed', 'blocked', 'waiting'):
            self.assertTrue(self.validate('tower_submit_result',
                dict(status=status, summary='incomplete'), task_kind='review')[0])
        for verdict in ('', None, 'CLEAN', 'unknown'):
            self.assertFalse(self.validate('tower_submit_result',
                dict(status='ok', summary='done', verdict=verdict), task_kind='review')[0])

    def test_empty_task_kind_keeps_legacy_validation(self):
        for extra in ({}, {'task_kind': ''}):
            self.assertTrue(self.validate('tower_submit_result',
                dict(status='ok', summary='done'), **extra)[0])
            self.assertTrue(self.validate('tower_submit_result',
                dict(status='ok', summary='done', verdict='PASS'), **extra)[0])
        schema = next(t for t in ORCHESTRATION_TOOLS if t['name'] == 'tower_submit_result')
        self.assertIn('review tasks only',
                      schema['inputSchema']['properties']['verdict']['description'].lower())

    def test_dispatch_extended_fields_and_strict_booleans(self):
        fields = dict(effort='high', effort_reason='complex', level='3',
                      fallback_cli=True, confirm_design=False, escalation_reason='decision')
        self.assertTrue(self.validate('tower_dispatch_tasks', {'tasks': [task(**fields)]})[0])
        for key, bad in [('fallback_cli', 1), ('confirm_design', 'false'), ('effort', 'xhigh')]:
            with self.subTest(key=key):
                self.assertFalse(self.validate('tower_dispatch_tasks',
                    {'tasks': [task(**dict(fields, **{key: bad}))]})[0])

    def test_probe_and_watch_fail_closed(self):
        for kind in ('probe', 'async_watch'):
            self.assertFalse(self.validate('tower_wait_or_confirm', dict(kind=kind, summary='wait'))[0])
        probe = dict(kind='probe', summary='wait', probe_command='test -f ready',
                     interval=5, timeout=10, cmd_timeout=5, expect='change', baseline='', label='ready')
        self.assertTrue(self.validate('tower_wait_or_confirm', probe)[0])
        for key, bad in [('interval', True), ('interval', 4), ('timeout', 9),
                         ('cmd_timeout', 4), ('expect', 'unknown'), ('probe_command', ' ')]:
            self.assertFalse(self.validate('tower_wait_or_confirm', dict(probe, **{key: bad}))[0])

    def test_visibility_and_deep_copy(self):
        self.assertEqual([], tools_for_context(is_team_session=False, is_coordinator=True))
        self.assertEqual(6, len(tools_for_context(is_team_session=True, is_coordinator=True)))
        worker = tools_for_context(is_team_session=True, is_coordinator=False)
        self.assertEqual(['tower_submit_result', 'tower_read_context'], [t['name'] for t in worker])
        worker[0]['inputSchema'].clear()
        self.assertIn('properties', ORCHESTRATION_TOOLS[1]['inputSchema'])

    def test_all_schemas_valid_and_invalid(self):
        for name, args in VALID.items():
            with self.subTest(name=name):
                self.assertTrue(self.validate(name, args)[0])
                self.assertFalse(self.validate(name, {})[0])
                bad = dict(args, unexpected=True)
                self.assertFalse(self.validate(name, bad)[0])
                self.assertFalse(self.validate(name, [args])[0])
                required = next(t for t in ORCHESTRATION_TOOLS if t['name'] == name)['inputSchema']['required']
                for field in required:
                    bad = dict(args, **{field: None})
                    self.assertFalse(self.validate(name, bad)[0])

    def test_enum_and_nested_validation(self):
        cases = [
            ('tower_dispatch_tasks', {'tasks': []}),
            ('tower_dispatch_tasks', {'tasks': [dict(task(), task_kind='unknown')]}),
            ('tower_dispatch_tasks', {'tasks': [dict(task(), side_effect_class='unknown')]}),
            ('tower_submit_result', {'status': 'unknown', 'summary': 'x'}),
            ('tower_submit_result', {'status': 'ok', 'summary': ' '}),
            ('tower_submit_result', {'status': 'ok', 'summary': 'x', 'verdict': 'CLEAN'}),
            ('tower_submit_result', {'status': 'ok', 'summary': 'x', 'verification': {'exit_code': True}}),
            ('tower_submit_result', {'status': 'ok', 'summary': 'x', 'verification': {'passed_count': -1}}),
            ('tower_wait_or_confirm', {'kind': 'unknown', 'summary': 'x'}),
            ('tower_cancel_or_replan', {'node_ids': [''], 'reason': 'x'}),
            ('tower_publish_spec', dict(VALID['tower_publish_spec'], invariants=[1])),
            ('tower_dispatch_tasks', {'tasks': [dict(task(), session_mode='invalid')]}),
            ('tower_read_context', {'kind': 'unknown'}),
            ('tower_read_context', {'kind': 'handoff'}),
            ('tower_read_context', {'kind': 'node_receipt'}),
            ('tower_read_context', {'kind': 'handoff_list', 'limit': 0}),
            ('tower_update_blackboard', {}),
            ('tower_update_blackboard', {'goals': [1]}),
        ]
        for name, args in cases:
            with self.subTest(name=name, args=args):
                valid, payload = self.validate(name, args)
                self.assertFalse(valid)
                self.assertTrue(payload['validation_errors'])
        for valid_read in (
            {'kind': 'handoff', 'handoff_id': 'hf-1'},
            {'kind': 'node_receipt', 'node_id': 'n-1'},
            {'kind': 'handoff_list', 'limit': 5},
        ):
            self.assertTrue(validate_tool_call(
                'tower_read_context', valid_read, is_team_session=True, is_coordinator=False)[0])
        self.assertFalse(validate_tool_call(
            'tower_update_blackboard', VALID['tower_update_blackboard'],
            is_team_session=True, is_coordinator=False)[0])

    def test_unknown_name_and_missing_token_file(self):
        self.assertFalse(self.validate([], {})[0])
        transport = entry.BoardTransport({'TOWER_BOARD_TOKEN_FILE': '/tmp/tower-missing-token-test',
                                          'TOWER_TEAM_STEP_TOKEN': 'step'})
        with self.assertRaises(PermissionError):
            transport.tools()

    def test_effect_and_parallel_scopes(self):
        external = dict(task(), task_kind='ops', side_effect_class='external_side_effect')
        self.assertFalse(self.validate('tower_dispatch_tasks', {'tasks': [external]})[0])
        self.assertTrue(self.validate('tower_dispatch_tasks', {'tasks': [dict(external, idempotency_key='key')]})[0])
        code = dict(task(), task_kind='code', side_effect_class='local_isolated_write')
        self.assertFalse(self.validate('tower_dispatch_tasks', {'tasks': [code, code]})[0])
        for first, second in [('src/a', 'src/a'), ('src', 'src/a'), ('src/a', './src/a'),
                              ('src/a', 'src/z/../a'), ('src/a', '../escape'), ('src/a', 'src/*')]:
            args = {'tasks': [dict(code, scope_paths=[first]), dict(code, scope_paths=[second])]}
            self.assertFalse(self.validate('tower_dispatch_tasks', args)[0])
        self.assertTrue(self.validate('tower_dispatch_tasks', {'tasks': [
            dict(code, scope_paths=['src/a']), dict(code, scope_paths=['src/ab'])]})[0])
        self.assertTrue(self.validate('tower_dispatch_tasks', {'tasks': [code]})[0])

    def test_rpc_role_flow_and_token_fail_closed(self):
        for coordinator in (True, False):
            calls = []
            server = OrchestrationMCPServer(lambda n, a: calls.append((n, a)) or {'ok': True, 'handle': 'h'},
                                             step_token='token', is_coordinator=coordinator)
            self.assertIn('serverInfo', server.handle(request('initialize'))['result'])
            self.assertIsNone(server.handle({'jsonrpc': '2.0', 'method': 'notifications/initialized'}))
            self.assertEqual({}, server.handle(request('ping'))['result'])
            self.assertEqual(6 if coordinator else 2, len(server.handle(request('tools/list'))['result']['tools']))
            for name, args in VALID.items():
                result = server.handle(request('tools/call', {'name': name, 'arguments': args}))['result']
                if name == 'tower_read_context':
                    allowed = True
                elif name == 'tower_submit_result':
                    allowed = not coordinator
                else:
                    allowed = coordinator
                self.assertEqual(not allowed, result['isError'])
            self.assertEqual(6 if coordinator else 2, len(calls))
        for token, team in [('', True), ('token', False)]:
            server = OrchestrationMCPServer(lambda *a: self.fail('unauthorized call'), step_token=token,
                                             is_team_session=team, is_coordinator=True)
            self.assertEqual([], server.handle(request('tools/list'))['result']['tools'])
            self.assertTrue(server.handle(request('tools/call', {'name': 'tower_dispatch_tasks',
                'arguments': VALID['tower_dispatch_tasks']}))['result']['isError'])

    def test_remote_authority_narrows_and_transport_failure(self):
        server = OrchestrationMCPServer(lambda *a: self.fail('no authority'), step_token='token',
                                       is_coordinator=True, tools_provider=lambda: {'tools': []})
        self.assertEqual([], server.handle(request('tools/list'))['result']['tools'])
        self.assertTrue(server.handle(request('tools/call', {'name': 'tower_dispatch_tasks',
            'arguments': VALID['tower_dispatch_tasks']}))['result']['isError'])
        def broken(*args):
            raise RuntimeError('secret-token')
        server.tools_provider = broken
        result = server.handle(request('tools/list'))
        self.assertEqual({'jsonrpc': '2.0', 'id': 1, 'error': {
            'code': -32001, 'message': 'transport_unavailable'}}, result)
        self.assertNotIn('result', result)
        self.assertNotIn('secret-token', json.dumps(result))
        result = server.handle(request('tools/call', {'name': 'tower_dispatch_tasks'}))
        self.assertNotIn('secret-token', json.dumps(result))
        self.assertTrue(result['result']['isError'])

    def test_tools_transient_retries_recover_with_bounded_backoff(self):
        errors = (URLError('starting'), OSError('starting'), TimeoutError('starting'),
                  *(HTTPError('http://127.0.0.1', code, 'starting', {}, None)
                    for code in (502, 503, 504)))
        for error in errors:
            with self.subTest(error=type(error).__name__, code=getattr(error, 'code', None)):
                sleep = Mock()
                transport = entry.BoardTransport({}, sleep_fn=sleep)
                with patch.object(transport, 'request', side_effect=[error, error, error, {'tools': []}]) as call:
                    self.assertEqual({'tools': []}, transport.tools())
                self.assertEqual(4, call.call_count)
                self.assertEqual([0.25, 0.5, 1.0], [c.args[0] for c in sleep.call_args_list])
                self.assertTrue(all(c.args == ('tools',) and c.kwargs == {'timeout': 2.5}
                                    for c in call.call_args_list))

    def test_tools_authentication_failures_never_retry(self):
        errors = [PermissionError('secret-token')]
        errors.extend(HTTPError('http://127.0.0.1', code, 'secret-token', {}, None)
                      for code in (400, 401, 403, 404))
        for error in errors:
            with self.subTest(error=type(error).__name__, code=getattr(error, 'code', None)):
                sleep = Mock()
                transport = entry.BoardTransport({}, sleep_fn=sleep)
                with patch.object(transport, 'request', side_effect=error) as call:
                    with self.assertRaises(type(error)) as raised:
                        transport.tools()
                self.assertIs(error, raised.exception)
                self.assertEqual(1, call.call_count)
                sleep.assert_not_called()

    def test_tools_unreachable_local_port_exhausts_and_fails_closed(self):
        # A bound, non-listening socket reserves an ephemeral port without a startup race.
        with closing(socket.socket()) as reserved:
            reserved.bind(('127.0.0.1', 0))
            sleep = Mock()
            transport = entry.BoardTransport({
                'TOWER_BOARD_URL': 'http://127.0.0.1:%s' % reserved.getsockname()[1],
                'TOWER_BOARD_TOKEN': 'secret-token', 'TOWER_TEAM_STEP_TOKEN': 'secret-step'},
                sleep_fn=sleep)
            with patch.object(transport.opener, 'open', wraps=transport.opener.open) as call:
                with self.assertRaises(URLError):
                    transport.tools()
                self.assertEqual(4, call.call_count)
                self.assertTrue(all(c.kwargs == {'timeout': 2.5} for c in call.call_args_list))
            self.assertEqual([0.25, 0.5, 1.0], [c.args[0] for c in sleep.call_args_list])
            sleep.reset_mock()
            server = OrchestrationMCPServer(transport.invoke, step_token=transport.step_token,
                is_coordinator=True, tools_provider=transport.tools)
            result = server.handle(request('tools/list', request_id=7))
            self.assertEqual({'jsonrpc': '2.0', 'id': 7, 'error': {
                'code': -32001, 'message': 'transport_unavailable'}}, result)
            self.assertNotIn('secret', json.dumps(result))
            self.assertEqual(3, sleep.call_count)

    def test_tools_retry_options_and_invoke_timeout_without_retry(self):
        sleep = Mock()
        transport = entry.BoardTransport({'TOWER_BOARD_TOKEN': 'board',
            'TOWER_TEAM_STEP_TOKEN': 'step'}, tools_max_attempts=2,
            tools_retry_delays=(0.1,), tools_timeout=0.2, sleep_fn=sleep)
        error = OSError('unavailable')
        with patch.object(transport.opener, 'open', side_effect=error) as call:
            with self.assertRaises(OSError) as raised:
                transport.tools()
            self.assertIs(error, raised.exception)
            self.assertEqual(2, call.call_count)
            self.assertTrue(all(c.kwargs == {'timeout': 0.2} for c in call.call_args_list))
            sleep.assert_called_once_with(0.1)
            call.reset_mock()
            sleep.reset_mock()
            with self.assertRaises(OSError):
                transport.invoke('tower_read_context', {'kind': 'blackboard'})
            self.assertEqual(1, call.call_count)
            self.assertEqual({'timeout': 10}, call.call_args.kwargs)
            sleep.assert_not_called()

    def test_wire_formats_and_errors(self):
        server = OrchestrationMCPServer(lambda *a: {'ok': True}, step_token='x', is_coordinator=True)
        for framed in (True, False):
            messages = [request('initialize'), {'jsonrpc': '2.0', 'method': 'notifications/initialized'},
                        request('tools/list'), request('tools/call', {'name': 'tower_dispatch_tasks',
                            'arguments': VALID['tower_dispatch_tasks']})]
            bodies = [json.dumps(m).encode() for m in messages]
            wire = b''.join((b'Content-Length: %d\r\n\r\n' % len(b) + b) if framed else b + b'\n' for b in bodies)
            sink = io.BytesIO()
            server.serve(io.BytesIO(wire), sink)
            if framed:
                source = io.BytesIO(sink.getvalue())
                replies = []
                while True:
                    header = source.readline()
                    if not header:
                        break
                    length = int(header.split(b':')[1])
                    source.readline()
                    replies.append(json.loads(source.read(length)))
            else:
                replies = [json.loads(line) for line in sink.getvalue().splitlines()]
            self.assertEqual(3, len(replies))
            self.assertFalse(replies[-1]['result']['isError'])
        sink = io.BytesIO()
        server.serve(io.BytesIO(b'invalid\n'), sink)
        self.assertEqual(-32700, json.loads(sink.getvalue())['error']['code'])
        self.assertEqual(-32600, server.handle([])['error']['code'])
        self.assertEqual(-32601, server.handle(request('unknown'))['error']['code'])
        self.assertEqual(-32602, server.handle(dict(request('tools/list'), params=[]))['error']['code'])

    def test_cli_absent_credentials(self):
        import os
        env = dict(os.environ)
        for key in ('TOWER_TEAM_STEP_TOKEN', 'TOWER_BOARD_TOKEN', 'TOWER_BOARD_TOKEN_FILE', 'TOWER_BOARD_URL'):
            env.pop(key, None)
        result = subprocess.run([sys.executable, '-B', str(ROOT / 'scripts/tower_orchestration_mcp.py')],
            input=json.dumps(request('tools/list')) + '\n', text=True, capture_output=True, env=env, timeout=10)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual([], json.loads(result.stdout)['result']['tools'])

    def test_http_transport(self):
        received = []
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass
            def do_GET(self):
                received.append((self.path, self.headers, None))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps({'tools': ORCHESTRATION_TOOLS}).encode())
            def do_POST(self):
                received.append((self.path, self.headers, json.loads(self.rfile.read(int(self.headers['Content-Length'])))))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"ok":true,"handle":"queued"}')
        http = HTTPServer(('127.0.0.1', 0), Handler)
        thread = threading.Thread(target=http.serve_forever, daemon=True)
        thread.start()
        try:
            transport = entry.BoardTransport({'TOWER_BOARD_URL': 'http://127.0.0.1:%s' % http.server_port,
                'TOWER_BOARD_TOKEN': 'board', 'TOWER_TEAM_STEP_TOKEN': 'step'})
            server = OrchestrationMCPServer(transport.invoke, step_token=transport.step_token,
                is_coordinator=True, tools_provider=transport.tools)
            self.assertEqual(6, len(server.handle(request('tools/list'))['result']['tools']))
            result = server.handle(request('tools/call', {'name': 'tower_dispatch_tasks',
                'arguments': VALID['tower_dispatch_tasks']}))['result']
            self.assertEqual('queued', json.loads(result['content'][0]['text'])['handle'])
            self.assertEqual('/internal/team/control/invoke', received[-1][0])
            self.assertEqual('board', received[-1][1]['X-Board-Token'])
            self.assertEqual('step', received[-1][1]['X-Tower-Step-Token'])
            self.assertEqual('tower_dispatch_tasks', received[-1][2]['name'])
        finally:
            http.shutdown()
            thread.join()
            http.server_close()
        for url in ('https://example.com', 'http://example.com', 'http://user@localhost', 'http://localhost/path'):
            with self.assertRaises(ValueError):
                entry.BoardTransport({'TOWER_BOARD_URL': url})


class SubmissionTaskScopeTests(unittest.TestCase):
    def invoke_submission(self, task_kind, **arguments):
        with tempfile.TemporaryDirectory(prefix='tower-verdict-scope-') as tmp:
            db = Path(tmp) / 'orchestration.sqlite3'
            with closing(OrchestrationStore(db)) as store:
                store.create_run(RunRecord('run', 'root', coordinator_role='lead'))
                store.add_nodes('run', [TaskNode('worker', role_id='worker', task_kind=task_kind,
                                                status=NodeStatus.RUNNING)])
                token = store.issue_step_token('run', node_id='worker', role_id='worker')
                before_node = store.get_node('worker').to_dict()
                before_run = store.get_run('run').to_dict()
                before_events = [e.to_dict() for e in store.list_events('run')]
            result = bridge.invoke_control(token, 'tower_submit_result',
                dict(summary='result', **arguments), data_dir=tmp)
            with closing(OrchestrationStore(db)) as store:
                node = store.get_node('worker')
                if not result['ok']:
                    self.assertEqual(node.to_dict(), before_node)
                    self.assertEqual(store.get_run('run').to_dict(), before_run)
                    self.assertEqual([e.to_dict() for e in store.list_events('run')], before_events)
            return result, node

    def test_invoke_control_rejects_nonreview_verdict_without_mutation(self):
        for kind in ('code', 'ops', 'research', 'plan', 'integrate'):
            for verdict in ('PASS', 'REVISE'):
                for status in ('ok', 'failed', 'waiting'):
                    with self.subTest(kind=kind, verdict=verdict, status=status):
                        result, _ = self.invoke_submission(kind, status=status, verdict=verdict)
                        self.assertFalse(result['ok'])
                        self.assertEqual(result['error'], 'validation_failed')
                        self.assertEqual(result['validation_errors'], [{
                            'path': 'arguments.verdict',
                            'message': 'Only review tasks may submit a verdict'}])

    def test_invoke_control_requires_successful_review_verdict(self):
        result, _ = self.invoke_submission('review', status='ok')
        self.assertFalse(result['ok'])
        self.assertEqual(result['validation_errors'], [{
            'path': 'arguments.verdict',
            'message': 'Review completion requires verdict (PASS or REVISE)'}])
        for verdict, stored in (('PASS', 'CLEAN'), ('REVISE', 'ALERT')):
            with self.subTest(verdict=verdict):
                result, node = self.invoke_submission('review', status='ok', verdict=verdict)
                self.assertTrue(result['ok'], result)
                self.assertEqual(node.status, NodeStatus.COMPLETED)
                self.assertEqual(node.receipt.verdict, stored)

    def test_invoke_control_allows_failed_or_pending_review_without_verdict(self):
        for status, stored in (('failed', NodeStatus.FAILED), ('blocked', NodeStatus.BLOCKED),
                               ('waiting', NodeStatus.RUNNING)):
            with self.subTest(status=status):
                result, node = self.invoke_submission('review', status=status)
                self.assertTrue(result['ok'], result)
                self.assertEqual(node.status, stored)
                self.assertEqual(node.receipt.verdict, '')

    def test_invoke_control_allows_nonreview_completion_without_verdict(self):
        for kind in ('code', 'ops', 'research', 'plan', 'integrate'):
            with self.subTest(kind=kind):
                result, node = self.invoke_submission(kind, status='ok')
                self.assertTrue(result['ok'], result)
                self.assertEqual(node.status, NodeStatus.COMPLETED)
                self.assertEqual(node.receipt.verdict, '')


class PolicyTests(unittest.TestCase):
    def test_entry_routing(self):
        self.assertEqual('fast_track', classify_entry_route('fix typo')['route'])
        for args in ({'has_active_spec': True}, {'requires_heavy_ops': True},
                     {'explicit_review': True}, {'changed_files': ['src/auth.py']},
                     {'changed_files': ['src/a%s.py' % i for i in range(5)]}):
            result = classify_entry_route(**args)
            self.assertEqual('architect_orchestration', result['route'])
            self.assertTrue(result['skip_escalation_hop'])
        result = classify_entry_route('重构', explicit_role_id='custom-role')
        self.assertEqual('explicit_role_selected', result['reason'])

    def test_keywords_do_not_route_without_structured_evidence(self):
        for prompt in ('彻底重构', '架构', '多模块并行开发', 'refactor architecture cross-module'):
            self.assertEqual(classify_entry_route(prompt)['reason'], 'bounded_task')
            self.assertEqual(classify_entry_route(prompt)['route'], 'fast_track')

    def test_independent_entry_escalation_boundaries(self):
        from tatai.core.team_policy import should_auto_escalate_frontline_step as decide
        bounded = ['alpha/a.py', 'alpha/b.py', 'beta/c.py', 'beta/d.py']
        self.assertFalse(decide(is_independent_entry=True, direct_written_files=bounded,
                                gate_rejects=1, consecutive_verify_failures=1)[0])
        self.assertTrue(decide(direct_written_files=bounded)[0])
        self.assertTrue(decide(direct_written_files=['alpha/a.py'], gate_rejects=1)[0])
        for args in (
                {'has_spec': True}, {'design_confirm_requested': True},
                {'consecutive_verify_failures': 2},
                {'direct_written_files': bounded + ['beta/e.py']},
                {'direct_written_files': ['alpha/a.py', 'beta/b.py', 'gamma/c.py']},
                {'direct_written_files': ['src/auth.py']},
                {'prior_written_files': ['src/security.py']},
                {'mutating_delegations': [{'scope_paths': ['src/auth.py']}]},
                {'mutating_delegations': [{'scope_paths': ['alpha/a.py']},
                                          {'scope_paths': ['beta/b.py']}]},
        ):
            with self.subTest(args=args):
                self.assertTrue(decide(is_independent_entry=True, **args)[0])
        self.assertFalse(decide(is_independent_entry=True, direct_written_files=
                                bounded + ['tests/test_a.py', 'README.md'])[0])
        self.assertFalse(decide(is_independent_entry=True, consecutive_verify_failures=1)[0])
        self.assertFalse(decide(is_independent_entry=True, mutating_delegations=[
            {'action_mode': 'ops', 'scope_paths': ['src/auth.py']}])[0])

    def test_mid_run_promotion(self):
        self.assertFalse(should_promote_mid_run(['src/feature.py'])[0])
        self.assertTrue(should_promote_mid_run([], touched_high_risk=True)[0])
        self.assertTrue(should_promote_mid_run([], failure_count=2)[0])
        self.assertTrue(should_promote_mid_run(['src/auth.py'])[0])
        self.assertTrue(should_promote_mid_run(['src/a%s.py' % i for i in range(5)])[0])

    def test_review_classification(self):
        for files in ([], ['README.md'], ['tests/test_auth.py'], ['web/style.css']):
            self.assertEqual('fast_path_exempt', classify_review_tier(files))
        for files in (['src/auth.py'], ['src/policy.py'], ['src/state_machine.py'], ['deploy/config'],
                      ['src/a%s.py' % i for i in range(5)]):
            self.assertEqual('async_gated_merge', classify_review_tier(files))
        self.assertEqual('sync_blocking', classify_review_tier([], explicit_review=True))
        self.assertEqual('fast_path_exempt', classify_review_tier([], auto_merge_or_deploy_planned=True))
        self.assertEqual('async_gated_merge', classify_review_tier(['src/feature.py', 'tests/test_feature.py']))
        self.assertEqual('async_gated_merge', classify_review_tier(['config.json']))
        self.assertEqual('fast_path_exempt', classify_review_tier([], risk_classifier=lambda _: True))

        self.assertEqual('sync_blocking', classify_review_tier([], force_sync_blocking=True))
        with patch('tatai.core.orchestration.policy._risk', side_effect=AssertionError('must not classify risk')):
            self.assertEqual('async_gated_merge', classify_review_tier(['src/auth.py']))

    def test_pending_review_blocks_merge_and_deploy(self):
        gate = delivery_gate('async_gated_merge', verification_passed=True)
        self.assertEqual('preview_pending_review', gate['status'])
        self.assertTrue(gate['can_deliver_preview'])
        self.assertFalse(gate['can_auto_merge'])
        self.assertFalse(gate['can_deploy'])
        self.assertTrue(delivery_gate('async_gated_merge', verification_passed=True,
                                     review_verdict='CLEAN')['can_auto_merge'])
        for tier in ('sync_blocking', 'async_gated_merge'):
            for verdict in ('PASS', 'REVISE', None):
                self.assertFalse(delivery_gate(tier, verification_passed=True,
                                              review_verdict=verdict)['can_auto_merge'])
        self.assertFalse(delivery_gate('sync_blocking', verification_passed=True)['can_deliver_preview'])
        self.assertFalse(delivery_gate('fast_path_exempt', verification_passed=False)['can_deploy'])
        self.assertTrue(delivery_gate('fast_path_exempt', verification_passed=True)['can_deploy'])
        for tier in ('sync_blocking', 'async_gated_merge', 'fast_path_exempt'):
            for verdict in ('ALERT', 'REVISE', 'FAILED', 'unknown'):
                gate = delivery_gate(tier, verification_passed=True, review_verdict=verdict)
                self.assertFalse(gate['can_auto_merge'])
                self.assertFalse(gate['can_deploy'])
                self.assertFalse(gate['can_deliver_preview'])

    def test_lifecycle_budget_and_watermarks(self):
        cold = build_lifecycle_context(is_cold_session=True, rules_version='2', compaction_count=3)
        self.assertGreater(len(cold['static_rules']), 0)
        self.assertLessEqual(len(cold['static_rules']), COLD_RULES_CHAR_BUDGET)
        hot = build_lifecycle_context(rules_version='2', last_injected_rules_version='2',
            compaction_count=3, last_injected_compaction_count=3,
            incremental_ledger='delta', goal_delta='goal', spec_delta='spec')
        self.assertEqual('', hot['static_rules'])
        self.assertEqual('delta\ngoal\nspec', hot['incremental_context'])
        self.assertEqual(3, hot['last_injected_compaction_count'])
        for args in ({'session_rotated': True}, {'compaction_count': 1},
                     {'rules_version': '2'}, {'is_cold_session': True}):
            self.assertTrue(build_lifecycle_context(**args)['rules_injected'])
        for invalid in (-1, True, '1'):
            with self.assertRaises(ValueError):
                build_lifecycle_context(compaction_count=invalid)
        self.assertNotIn('<tower-', cold['static_rules'])

    def test_dispatch_task_kind_and_side_effect_alignment(self):
        # Research and review tasks must stay read_only_idempotent.
        for kind in ('research', 'review'):
            for bad_eff in ('local_isolated_write', 'external_side_effect'):
                task = {'task_kind': kind, 'side_effect_class': bad_eff, 'brief': 'check'}
                if bad_eff == 'external_side_effect':
                    task['idempotency_key'] = 'k1'
                ok, payload = validate_tool_call(
                    'tower_dispatch_tasks', {'tasks': [task]},
                    is_team_session=True, is_coordinator=True)
                self.assertFalse(ok, (kind, bad_eff))
                self.assertEqual('validation_failed', payload['error'])
        # Plan tasks may declare local_isolated_write (e.g. authoring a design spec),
        # but never external_side_effect.
        ok, _ = validate_tool_call(
            'tower_dispatch_tasks',
            {'tasks': [{'task_kind': 'plan', 'side_effect_class': 'local_isolated_write',
                        'brief': 'write design spec'}]},
            is_team_session=True, is_coordinator=True)
        self.assertTrue(ok)
        ok, payload = validate_tool_call(
            'tower_dispatch_tasks',
            {'tasks': [{'task_kind': 'plan', 'side_effect_class': 'external_side_effect',
                        'idempotency_key': 'k2', 'brief': 'bad plan'}]},
            is_team_session=True, is_coordinator=True)
        self.assertFalse(ok)
        self.assertEqual('validation_failed', payload['error'])

    def test_plan_local_isolated_write_preserves_write_permission(self):
        from tatai.core import team_orchestrator
        designer = {'id': 'designer', 'name': '设计师', 'permission_mode': 'write',
                    'host': 'claude', 'harness': 'cli', 'side_effect_class': 'local_isolated_write'}
        routed = team_orchestrator._apply_level_and_mode_routing(designer, action_mode='plan')
        self.assertEqual('write', routed['permission_mode'])
        self.assertEqual('方案落盘', routed['phase_label'])

        readonly_plan = dict(designer, side_effect_class='read_only_idempotent')
        routed_ro = team_orchestrator._apply_level_and_mode_routing(readonly_plan, action_mode='plan')
        self.assertEqual('read_only', routed_ro['permission_mode'])

        static_ro = dict(designer, permission_mode='read_only')
        routed_static_ro = team_orchestrator._apply_level_and_mode_routing(static_ro, action_mode='plan')
        self.assertEqual('read_only', routed_static_ro['permission_mode'])

    def test_architecture_size_and_import_boundaries(self):
        files = ['tatai/core/orchestration/control_mcp.py', 'scripts/tower_orchestration_mcp.py',
                 'tatai/core/orchestration/policy.py']
        stdlib = {'copy', 'json', 'os', 'posixpath', 'sys', 'pathlib', 'urllib'}
        for file in files:
            source = (ROOT / file).read_text()
            tree = ast.parse(source)
            self.assertLessEqual(len(source.splitlines()), 550)
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    self.assertLessEqual(node.end_lineno - node.lineno + 1, 100)
                if isinstance(node, ast.ImportFrom):
                    module = node.module or ''
                    self.assertFalse(module.startswith('tatai.hosts'))
                    self.assertNotIn('team_orchestrator', module)
                    if file.endswith('control_mcp.py'):
                        self.assertIn(module.split('.')[0], stdlib)
                if isinstance(node, ast.Import) and file.endswith('control_mcp.py'):
                    for alias in node.names:
                        self.assertIn(alias.name.split('.')[0], stdlib)
            if file.endswith('policy.py'):
                for role in ('3-1', '2-2', '2-1', '1-2'):
                    self.assertNotIn(role, source)


class StewardResultCapabilityTests(unittest.TestCase):
    def test_spec_publication_is_reserved_for_senior_coordinator(self):
        from tatai.core.orchestration import desktop_auth as auth
        auth.reset_for_tests()
        self.addCleanup(auth.reset_for_tests)
        for steward in (False, True):
            with self.subTest(steward=steward):
                context = dict(is_team_session=True, is_coordinator=True, allow_submit_result=steward)
                names = {t['name'] for t in tools_for_context(**context)}
                self.assertEqual('tower_publish_spec' in names, not steward)
                valid, payload = validate_tool_call('tower_publish_spec', VALID['tower_publish_spec'], **context)
                self.assertEqual(valid, not steward)
                if steward: self.assertEqual(payload['error'], 'permission_denied')
                invoker = Mock(return_value={'ok': True})
                server = OrchestrationMCPServer(invoker, step_token='token', **context)
                listed = server.handle(request('tools/list'))['result']['tools']
                self.assertEqual('tower_publish_spec' in {t['name'] for t in listed}, not steward)
                result = server.handle(request('tools/call', dict(
                    name='tower_publish_spec', arguments=VALID['tower_publish_spec'])))['result']
                self.assertEqual(result['isError'], steward)
                self.assertEqual(invoker.called, not steward)
                if steward: self.assertEqual(json.loads(result['content'][0]['text'])['error'], 'permission_denied')
                cid = 'steward' if steward else 'senior'
                auth.register_active_conversation(cid, cid + '-token', is_coordinator=True,
                                                   allow_submit_result=steward)
                ok, ticket, reason = auth.mint_call_ticket(cid, action='publish_spec')
                self.assertEqual(ok, not steward)
                if steward:
                    self.assertIsNone(ticket)
                    self.assertTrue(reason)
                else:
                    self.assertEqual(auth.consume_call_ticket(ticket, expected_action='publish_spec'), cid + '-token')

    def test_coordinator_capability_schema_and_server(self):
        payload = dict(status='ok', summary='done', verifications=[
            dict(command='test a', exit_code=0), dict(command='test b', exit_code=0)])
        for allowed in (False, True):
            with self.subTest(allowed=allowed):
                names = {t['name'] for t in tools_for_context(
                    is_team_session=True, is_coordinator=True, allow_submit_result=allowed)}
                self.assertEqual('tower_submit_result' in names, allowed)
                invoker = Mock(return_value={'ok': True})
                server = OrchestrationMCPServer(invoker, step_token='scoped', is_coordinator=True,
                                                allow_submit_result=allowed)
                result = server.handle(request('tools/call', dict(name='tower_submit_result',
                                                                  arguments=payload)))
                self.assertEqual(result['result']['isError'], not allowed)
                self.assertEqual(invoker.called, allowed)
        for extra in (dict(verification=dict(command='legacy', exit_code=0)),
                      dict(verifications=[]), dict(verifications=[dict(exit_code=True)])):
            item = dict(status='ok', summary='done', **extra)
            valid, _ = validate_tool_call('tower_submit_result', item, is_team_session=True,
                                         is_coordinator=True, allow_submit_result=True)
            self.assertEqual(valid, 'verification' in extra)
        self.assertEqual(tools_for_context(is_team_session=False, is_coordinator=True,
                                           allow_submit_result=True), [])

    def test_desktop_role_capability_and_ticket_revocation(self):
        from tatai.core.orchestration import desktop_auth as auth
        auth.reset_for_tests()
        self.addCleanup(auth.reset_for_tests)
        for cid, coordinator, allowed in [('ordinary', True, False), ('steward', True, True),
                                          ('worker', False, False)]:
            auth.register_active_conversation(cid, cid + '-token', is_coordinator=coordinator,
                                               allow_submit_result=allowed)
            ok, ticket, _ = auth.mint_call_ticket(cid, action='submit_result')
            self.assertEqual(ok, not coordinator or allowed)
            if ticket:
                self.assertEqual(auth.consume_call_ticket(ticket, expected_action='submit_result'), cid + '-token')
                self.assertIsNone(auth.consume_call_ticket(ticket))
            ok, _, _ = auth.mint_call_ticket(cid, action='dispatch_tasks')
            self.assertEqual(ok, coordinator)
        ok, ticket, _ = auth.mint_call_ticket('steward', action='submit_result')
        self.assertTrue(ok)
        auth.unregister_step_token('steward-token')
        self.assertIsNone(auth.consume_call_ticket(ticket))

    def test_legacy_token_table_migrates_and_capability_is_scoped(self):
        import sqlite3
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / 'orchestration.sqlite3'
            with sqlite3.connect(db_path) as db:
                db.execute('CREATE TABLE orch_step_tokens (token TEXT PRIMARY KEY, run_id TEXT, '
                           'root_session_id TEXT, node_id TEXT, role_id TEXT, is_coordinator INTEGER, '
                           'expires_at REAL, revoked INTEGER, created_at REAL)')
                db.execute("INSERT INTO orch_step_tokens VALUES ('legacy','r','root',NULL,'lead',1,9999999999,0,0)")
            for _ in range(2):
                with closing(OrchestrationStore(db_path)) as store:
                    self.assertFalse(store.validate_step_token('legacy')['allow_submit_result'])
            with closing(OrchestrationStore(db_path)) as store:
                store.create_run(RunRecord('r', 'root', coordinator_role='lead'))
                for allowed in (False, True):
                    token = store.issue_step_token('r', role_id='lead', is_coordinator=True,
                                                   allow_submit_result=allowed)
                    self.assertIs(store.validate_step_token(token)['allow_submit_result'], allowed)
                    self.assertEqual('tower_submit_result' in {
                        t['name'] for t in bridge.control_tools(token, data_dir=tmp)['tools']},
                        allowed)


if __name__ == '__main__':
    unittest.main()
