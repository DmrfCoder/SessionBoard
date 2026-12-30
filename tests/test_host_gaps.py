"""Comprehensive regression tests for host-matrix backend gaps G4, G5, G10, G12, G13, G14, G16
and the controlled host contract checker `tools/host_matrix_real_check.py`."""
import http.client
import io
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock, patch

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT / 'scripts') not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / 'scripts'))
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(1, str(REPO_ROOT))

import antigravity_app_sidecar as sidecar_worker
import antigravity_hook
import antigravity_hook_dispatch
import antigravity_launch
import antigravity_sessions
import app_server_bridge
from app_questions import QuestionError, QuestionService
import claude_hook
import claude_hook_dispatch
import claude_sessions
import claude_statusline
import antigravity_statusline
import confirmation_gate
import folder_picker
import hook as codex_hook
import observed_sessions
import service_control
import session_hosts
import trae_hook

from tatai import paths
from tatai.core import board as core_board
from tatai.core import events as core_events
from tatai.core import hook_spool
from tatai.hosts.antigravity import app as antigravity_app
from tatai.hosts.antigravity import state as antigravity_state
from tatai.hosts.claude import legacy as claude_legacy
from tatai.hosts.claude import metadata as claude_metadata
from tatai.web import handler as web_handler
from tatai.web.handlers import codex as codex_handlers
from tatai.web.handlers import followups as followup_handlers
from tools import host_matrix_real_check


def _write_fake_codex(path, body):
    path.write_text('#!/usr/bin/env python3\n' + body, encoding='utf-8')
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


class G4CodexStopTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_app_server_bridge_interrupt_sends_turn_interrupt_converges_and_cleans_process(self):
        log_out = self.root / 'rpc.jsonl'
        fake_codex = _write_fake_codex(
            self.root / 'fake_codex_interrupt.py',
            f'''
import json, sys
log = open({str(log_out)!r}, "w", encoding="utf-8")
for raw in sys.stdin:
    msg = json.loads(raw)
    log.write(json.dumps(msg, ensure_ascii=False) + "\\n"); log.flush()
    method = msg.get("method")
    req_id = msg.get("id")
    if method == "initialize":
        print(json.dumps({{"id": req_id, "result": {{"serverInfo": {{"name": "fake"}}}}}}), flush=True)
    elif method == "thread/resume":
        print(json.dumps({{"id": req_id, "result": {{"thread": {{"id": "11111111-2222-4333-8444-555555555555"}}}}}}), flush=True)
    elif method == "turn/start":
        print(json.dumps({{"id": req_id, "result": {{"turn": {{"id": "turn-int-1"}}}}}}), flush=True)
    elif method == "turn/interrupt":
        print(json.dumps({{"id": req_id, "result": {{"ok": True}}}}), flush=True)
        print(json.dumps({{"method": "turn/completed", "params": {{"threadId": "11111111-2222-4333-8444-555555555555", "turn": {{"id": "turn-int-1", "status": "interrupted"}}}}}}), flush=True)
        break
''',
        )

        running_evt = threading.Event()
        done_evt = threading.Event()
        states = []

        def on_change(sid, **vals):
            states.append((sid, vals))
            if vals.get('turn_id') == 'turn-int-1':
                running_evt.set()
            if vals.get('status') in {'completed', 'failed'}:
                done_evt.set()

        with patch.object(app_server_bridge, 'resolve_codex_cli', return_value=str(fake_codex)):
            bridge = app_server_bridge.AppServerBridge(
                '11111111-2222-4333-8444-555555555555',
                '执行长任务',
                on_change,
                self.root / 'companion.log',
                cwd=str(self.root),
            )
            bridge.start()
            self.assertTrue(running_evt.wait(timeout=5.0))
            self.assertTrue(bridge.interrupt())
            self.assertTrue(done_evt.wait(timeout=5.0))
            # Give finally block a brief moment to reap subprocess
            deadline = time.monotonic() + 3.0
            while bridge.process is not None and bridge.process.poll() is None and time.monotonic() < deadline:
                time.sleep(0.05)

        self.assertTrue(bridge.completed)
        self.assertIsNotNone(bridge.process.poll())
        self.assertFalse(bridge.interrupt())
        self.assertEqual(states[-1][1]['status'], 'failed')
        self.assertTrue(states[-1][1].get('stopped'))
        self.assertEqual(states[-1][1]['error'], app_server_bridge.STOPPED_ERROR)

        rpcs = [json.loads(line) for line in log_out.read_text(encoding='utf-8').splitlines()]
        interrupt_rpc = next((m for m in rpcs if m.get('method') == 'turn/interrupt'), None)
        self.assertIsNotNone(interrupt_rpc)
        self.assertEqual(
            interrupt_rpc['params'],
            {'threadId': '11111111-2222-4333-8444-555555555555', 'turnId': 'turn-int-1'},
        )

    def test_app_server_bridge_interrupt_converges_when_server_never_emits_turn_completed(self):
        fake_codex = _write_fake_codex(
            self.root / 'fake_codex_hang.py',
            '''
import json, sys, time
for raw in sys.stdin:
    msg = json.loads(raw)
    method = msg.get("method")
    req_id = msg.get("id")
    if method == "initialize":
        print(json.dumps({"id": req_id, "result": {}}), flush=True)
    elif method == "thread/resume":
        print(json.dumps({"id": req_id, "result": {"thread": {"id": "11111111-2222-4333-8444-555555555556"}}}), flush=True)
    elif method == "turn/start":
        print(json.dumps({"id": req_id, "result": {"turn": {"id": "turn-hang-1"}}}), flush=True)
    elif method == "turn/interrupt":
        print(json.dumps({"id": req_id, "result": {}}), flush=True)
        time.sleep(30)
''',
        )

        running_evt = threading.Event()
        done_evt = threading.Event()
        states = []

        def on_change(sid, **vals):
            states.append(vals)
            if vals.get('turn_id') == 'turn-hang-1':
                running_evt.set()
            if vals.get('status') in {'completed', 'failed'}:
                done_evt.set()

        with patch.object(app_server_bridge, 'resolve_codex_cli', return_value=str(fake_codex)), \
                patch.object(app_server_bridge.AppServerBridge, 'INTERRUPT_COMPLETE_GRACE', 0.2):
            bridge = app_server_bridge.AppServerBridge(
                '11111111-2222-4333-8444-555555555556',
                'hang',
                on_change,
                self.root / 'companion.log',
                cwd=str(self.root),
            )
            bridge.start()
            self.assertTrue(running_evt.wait(timeout=5.0))
            self.assertTrue(bridge.interrupt())
            self.assertTrue(done_evt.wait(timeout=5.0))
            deadline = time.monotonic() + 3.0
            while bridge.process is not None and bridge.process.poll() is None and time.monotonic() < deadline:
                time.sleep(0.05)

        self.assertTrue(bridge.completed)
        self.assertIsNotNone(bridge.process.poll())
        self.assertEqual(states[-1]['status'], 'failed')
        self.assertTrue(states[-1]['stopped'])

    def _make_handler(self, session_dict, payload=None):
        h = web_handler.Handler.__new__(web_handler.Handler)
        h.read_browser_json = Mock(return_value=payload if payload is not None else {'turn_id': 'turn-cli-1'})
        h.send_json = Mock()
        h.server = SimpleNamespace(
            lock=threading.Lock(),
            sessions={'codex-cli-sess': session_dict},
            followups={},
        )
        return h

    def test_codex_cli_native_turn_stop_returns_friendly_chinese_hint(self):
        h = self._make_handler({'turn_id': 'turn-cli-1', 'status': 'running', 'origin': 'cli', 'endpoint': 'codex_cli'})
        with patch.object(followup_handlers, 'interrupt_app_turn') as stop_ipc:
            h.handle_interrupt('codex-cli-sess')
        stop_ipc.assert_not_called()
        code, body = h.send_json.call_args.args
        self.assertEqual(code, 409)
        self.assertIn('终端命令行', body['error'])
        self.assertIn('Ctrl+C', body['error'])

    def test_codex_ipc_missing_owner_returns_friendly_chinese_hint_while_other_errors_stay_503(self):
        for exc in (
            QuestionError('Codex App 未接受此请求：no-client-found'),
            KeyError('handledByClientId'),
        ):
            with self.subTest(exc=repr(exc)):
                h = self._make_handler({'turn_id': 'turn-cli-1', 'status': 'running', 'origin': 'app'})
                with patch.object(followup_handlers, 'interrupt_app_turn', side_effect=exc):
                    h.handle_interrupt('codex-cli-sess')
                code, body = h.send_json.call_args.args
                self.assertEqual(code, 409)
                self.assertIn('Ctrl+C', body['error'])

        # Generic connection failure still yields 503
        h_conn = self._make_handler({'turn_id': 'turn-cli-1', 'status': 'running', 'origin': 'app'})
        with patch.object(followup_handlers, 'interrupt_app_turn', side_effect=QuestionError('连接断开')):
            h_conn.handle_interrupt('codex-cli-sess')
        self.assertEqual(h_conn.send_json.call_args.args[0], 503)


class G5CodexModelEffortTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.data = self.root / 'data'
        self.data.mkdir()
        self.proj = self.root / 'proj'
        self.proj.mkdir()

    def test_app_server_bridge_passes_model_and_effort_for_start_and_turn_start(self):
        log_out = self.root / 'start_rpc.jsonl'
        fake_codex = _write_fake_codex(
            self.root / 'fake_codex_start.py',
            f'''
import json, sys
log = open({str(log_out)!r}, "w", encoding="utf-8")
for raw in sys.stdin:
    msg = json.loads(raw)
    log.write(json.dumps(msg, ensure_ascii=False) + "\\n"); log.flush()
    method = msg.get("method")
    req_id = msg.get("id")
    if method == "initialize":
        print(json.dumps({{"id": req_id, "result": {{}}}}), flush=True)
    elif method == "thread/start":
        print(json.dumps({{"id": req_id, "result": {{"thread": {{"id": "aaaa1111-2222-4333-8444-555555555555"}}}}}}), flush=True)
    elif method == "turn/start":
        print(json.dumps({{"id": req_id, "result": {{"turn": {{"id": "turn-start-1"}}}}}}), flush=True)
        print(json.dumps({{"method": "turn/completed", "params": {{"threadId": "aaaa1111-2222-4333-8444-555555555555"}}}}), flush=True)
        break
''',
        )

        done_evt = threading.Event()
        with patch.object(app_server_bridge, 'resolve_codex_cli', return_value=str(fake_codex)):
            bridge = app_server_bridge.AppServerBridge(
                None,
                '',
                lambda _sid, **vals: done_evt.set() if vals.get('status') in {'completed', 'failed'} else None,
                self.root / 'companion.log',
                model='gpt-5.4',
                effort='xhigh',
                start_params={'projectId': '01a0cc22-5b77-79c0-a3e5-82ec137d2007', 'cwd': str(self.proj), 'model': 'gpt-5.4'},
                cwd=str(self.proj),
            )
            bridge.start()
            self.assertTrue(bridge.thread_ready.wait(timeout=5.0))
            bridge.prompt = '用高深度分析'
            bridge.proceed.set()
            self.assertTrue(done_evt.wait(timeout=5.0))

        rpcs = [json.loads(line) for line in log_out.read_text(encoding='utf-8').splitlines()]
        by_method = {m['method']: m['params'] for m in rpcs if 'method' in m and 'params' in m}
        self.assertEqual(by_method['thread/start']['model'], 'gpt-5.4')
        self.assertEqual(by_method['turn/start']['model'], 'gpt-5.4')
        self.assertEqual(by_method['turn/start']['effort'], 'xhigh')

    def test_app_server_bridge_passes_model_and_effort_for_resume_fork_and_turn_start(self):
        log_out = self.root / 'resume_fork_rpc.jsonl'
        fake_codex = _write_fake_codex(
            self.root / 'fake_codex_fork.py',
            f'''
import json, sys
log = open({str(log_out)!r}, "w", encoding="utf-8")
for raw in sys.stdin:
    msg = json.loads(raw)
    log.write(json.dumps(msg, ensure_ascii=False) + "\\n"); log.flush()
    method = msg.get("method")
    req_id = msg.get("id")
    if method == "initialize":
        print(json.dumps({{"id": req_id, "result": {{}}}}), flush=True)
    elif method == "thread/resume":
        print(json.dumps({{"id": req_id, "error": {{"code": -32000, "message": "already has an active writer"}}}}), flush=True)
    elif method == "thread/fork":
        print(json.dumps({{"id": req_id, "result": {{"thread": {{"id": "bbbb1111-2222-4333-8444-555555555555"}}}}}}), flush=True)
    elif method == "turn/start":
        print(json.dumps({{"id": req_id, "result": {{"turn": {{"id": "turn-fork-1"}}}}}}), flush=True)
        print(json.dumps({{"method": "turn/completed", "params": {{"threadId": "bbbb1111-2222-4333-8444-555555555555"}}}}), flush=True)
        break
''',
        )

        done_evt = threading.Event()
        with patch.object(app_server_bridge, 'resolve_codex_cli', return_value=str(fake_codex)):
            bridge = app_server_bridge.AppServerBridge(
                'cccc1111-2222-4333-8444-555555555555',
                '继续优化',
                lambda _sid, **vals: done_evt.set() if vals.get('status') in {'completed', 'failed'} else None,
                self.root / 'companion.log',
                model='gpt-5-codex',
                effort='high',
                cwd=str(self.proj),
            )
            bridge.start()
            self.assertTrue(done_evt.wait(timeout=5.0))

        rpcs = [json.loads(line) for line in log_out.read_text(encoding='utf-8').splitlines()]
        by_method = {m['method']: m['params'] for m in rpcs if 'method' in m and 'params' in m}
        self.assertEqual(by_method['thread/resume']['model'], 'gpt-5-codex')
        self.assertEqual(by_method['thread/fork']['model'], 'gpt-5-codex')
        self.assertEqual(by_method['turn/start']['model'], 'gpt-5-codex')
        self.assertEqual(by_method['turn/start']['effort'], 'high')

    def test_handle_create_thread_accepts_and_validates_model_and_effort(self):
        project_id = '01a0cc22-5b77-79c0-a3e5-82ec137d2007'
        new_sid = '01a13323-1f19-7ec2-af68-1fe2ce0cd6af'
        catalog = [
            {'id': 'gpt-5.4', 'name': 'GPT-5.4', 'efforts': ['low', 'medium', 'high', 'xhigh'], 'default_effort': 'medium'},
        ]
        patches = [
            patch.object(paths, 'DATA_DIR', self.data),
            patch.object(paths, 'CREATED_THREADS_FILE', self.data / 'created-threads.json'),
            patch.object(paths, 'UPLOADS_DIR', self.data / 'uploads'),
            patch.object(paths, 'DRAFTS_DIR', self.data / 'uploads/.drafts'),
            patch.object(session_hosts, 'DATA_DIR', self.data),
            patch.object(session_hosts, 'DB', self.data / 'session-hosts.sqlite3'),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

        board = core_board.Board(('127.0.0.1', 0), web_handler.Handler)
        port = board.server_address[1]
        thread = threading.Thread(target=board.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True)
        thread.start()
        self.addCleanup(board.server_close)
        self.addCleanup(board.shutdown)

        def post_threads(body):
            conn = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
            try:
                conn.request(
                    'POST',
                    '/api/threads',
                    json.dumps(body).encode('utf-8'),
                    {
                        'Host': f'127.0.0.1:{port}',
                        'Origin': f'http://127.0.0.1:{port}',
                        'Content-Type': 'application/json',
                    },
                )
                resp = conn.getresponse()
                return resp.status, json.loads(resp.read().decode('utf-8'))
            finally:
                conn.close()

        proj_res = {'project': {'name': 'Demo', 'roots': [{'path': str(self.proj)}]}}
        with patch.object(board, 'available_models', return_value=catalog) as avail, \
                patch.object(codex_handlers, 'query_app_server', return_value=[proj_res]), \
                patch.object(codex_handlers, 'AppServerBridge') as bridge_cls:
            bridge_cls.return_value.start_error = None
            bridge_cls.return_value.task_id = new_sid

            # 1) Invalid model -> 400
            st_bad_m, _ = post_threads({'projectId': project_id, 'prompt': 'hi', 'model': 'nonexistent-model'})
            self.assertEqual(st_bad_m, 400)
            bridge_cls.assert_not_called()

            # 2) Invalid effort -> 400
            st_bad_e, _ = post_threads({'projectId': project_id, 'prompt': 'hi', 'model': 'gpt-5.4', 'effort': 'ultra'})
            self.assertEqual(st_bad_e, 400)
            bridge_cls.assert_not_called()

            # 3) Valid model + effort -> forwarded to start_params, AppServerBridge, and stored on task
            st_ok, body_ok = post_threads({'projectId': project_id, 'prompt': '构建测试', 'model': 'gpt-5.4', 'effort': 'high'})
            self.assertEqual(st_ok, 201, body_ok)
            self.assertEqual(bridge_cls.call_args.kwargs['model'], 'gpt-5.4')
            self.assertEqual(bridge_cls.call_args.kwargs['effort'], 'high')
            self.assertEqual(
                bridge_cls.call_args.kwargs['start_params'],
                {'projectId': project_id, 'cwd': str(self.proj), 'model': 'gpt-5.4'},
            )
            self.assertEqual(board.sessions[new_sid]['model'], 'gpt-5.4')
            self.assertEqual(board.sessions[new_sid]['effort'], 'high')

            # 4) Model without effort -> inherits default_effort ('medium')
            st_def, _ = post_threads({'projectId': project_id, 'prompt': '默认深度', 'model': 'gpt-5.4'})
            self.assertEqual(st_def, 201)
            self.assertEqual(bridge_cls.call_args.kwargs['effort'], 'medium')
            self.assertEqual(board.sessions[new_sid]['effort'], 'medium')

            # 5) Omitting model & effort does not call available_models (backward compatible)
            avail.reset_mock()
            st_plain, _ = post_threads({'projectId': project_id, 'prompt': '不选模型'})
            self.assertEqual(st_plain, 201)
            avail.assert_not_called()
            self.assertEqual(
                bridge_cls.call_args.kwargs['start_params'],
                {'projectId': project_id, 'cwd': str(self.proj)},
            )
            self.assertNotIn('model', board.sessions[new_sid])
            self.assertNotIn('effort', board.sessions[new_sid])

        # 6) Empty prompt with valid model passes model to query_app_server thread/start
        empty_sid = '01a13323-1f19-7ec2-af68-1fe2ce0cd6b0'
        with patch.object(board, 'available_models', return_value=catalog), \
                patch.object(codex_handlers, 'query_app_server', side_effect=[[proj_res]]), \
                patch.object(codex_handlers, 'start_named_thread', return_value={'id': empty_sid}) as start:
            st_empty, body_empty = post_threads({'projectId': project_id, 'prompt': '', 'model': 'gpt-5.4', 'effort': 'high'})
            self.assertEqual(st_empty, 201, body_empty)
            # Empty threads are named on creation so Codex persists them for later follow-ups.
            self.assertEqual(
                start.call_args.args,
                ({'projectId': project_id, 'cwd': str(self.proj), 'model': 'gpt-5.4'}, '未命名任务'),
            )
            self.assertEqual(board.sessions[empty_sid]['model'], 'gpt-5.4')
            self.assertEqual(board.sessions[empty_sid]['effort'], 'high')


class G10ClaudeSyntheticModelTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def _write_jsonl(self, name, rows):
        path = self.root / name
        path.write_text(''.join(json.dumps(r, ensure_ascii=False) + '\n' for r in rows), encoding='utf-8')
        return path

    def test_turn_stats_ignores_synthetic_and_blank_placeholders_preserving_last_real_model(self):
        path = self._write_jsonl('mixed.jsonl', [
            {'type': 'user', 'message': {'content': 'hi'}},
            {'type': 'assistant', 'message': {'id': 'm1', 'model': 'claude-sonnet-4-6', 'content': [{'type': 'text', 'text': 'ok'}], 'usage': {'input_tokens': 10, 'output_tokens': 5}}},
            {'type': 'user', 'message': {'content': 'next'}},
            {'type': 'assistant', 'message': {'id': 'm2', 'model': '<synthetic>', 'content': [{'type': 'text', 'text': 'rate limit'}]}},
            {'type': 'assistant', 'message': {'id': 'm3', 'model': '   ', 'content': [{'type': 'text', 'text': 'empty'}]}},
            {'type': 'assistant', 'message': {'id': 'm4', 'model': '<unknown>', 'content': [{'type': 'text', 'text': 'unknown'}]}},
        ])
        stats = claude_sessions.turn_stats(path)
        self.assertEqual(stats.get('model'), 'claude-sonnet-4-6')

    def test_turn_stats_omits_model_when_only_synthetic_present(self):
        path = self._write_jsonl('only_synth.jsonl', [
            {'type': 'user', 'message': {'content': 'hi'}},
            {'type': 'assistant', 'message': {'id': 'm1', 'model': '<synthetic>', 'content': [{'type': 'text', 'text': 'limit'}]}},
            {'type': 'assistant', 'message': {'id': 'm2', 'model': 'synthetic', 'content': [{'type': 'text', 'text': 'limit'}]}},
        ])
        stats = claude_sessions.turn_stats(path)
        self.assertNotIn('model', stats)

    def test_apply_claude_metadata_strips_stale_synthetic_model(self):
        data = self.root / 'data'
        data.mkdir()
        with patch.object(paths, 'DATA_DIR', data):
            board = SimpleNamespace(
                lock=threading.Lock(),
                excluded_sessions=set(),
                sessions={
                    '11111111-2222-4333-8444-555555555555': {
                        'session_id': '11111111-2222-4333-8444-555555555555',
                        'provider': 'claude',
                        'native_session_id': '11111111-2222-4333-8444-555555555555',
                        'model': '<synthetic>',
                        'status': 'completed',
                    },
                    '22222222-2222-4333-8444-555555555555': {
                        'session_id': '22222222-2222-4333-8444-555555555555',
                        'provider': 'claude',
                        'native_session_id': '22222222-2222-4333-8444-555555555555',
                        'model': 'claude-opus-4-6',
                        'status': 'completed',
                    },
                },
            )
            changed = claude_metadata.apply_claude_metadata(board, {})
            self.assertTrue(changed)
            self.assertNotIn('model', board.sessions['11111111-2222-4333-8444-555555555555'])
            self.assertEqual(board.sessions['22222222-2222-4333-8444-555555555555']['model'], 'claude-opus-4-6')

    def test_record_claude_activity_stop_with_synthetic_transcript_keeps_previous_real_model(self):
        data = self.root / 'data_stop'
        data.mkdir()
        native = '33333333-2222-4333-8444-555555555555'
        sid = session_hosts.canonical('claude', native)
        tpath = self._write_jsonl('stop_synth.jsonl', [
            {'type': 'user', 'entrypoint': 'cli', 'message': {'content': 'hi'}},
            {'type': 'assistant', 'message': {'id': 'm1', 'model': '<synthetic>', 'content': [{'type': 'text', 'text': 'limit hit'}]}},
        ])
        with patch.object(paths, 'DATA_DIR', data):
            board = SimpleNamespace(
                lock=threading.Lock(),
                excluded_sessions=set(),
                followups={},
                claude_transcripts={sid: str(tpath)},
                sessions={
                    sid: {
                        'session_id': sid,
                        'provider': 'claude',
                        'native_session_id': native,
                        'status': 'running',
                        'model': 'claude-opus-4-6',
                        'updated_at': time.time() - 10,
                    },
                },
            )
            shim = SimpleNamespace(server=board)
            from tatai.web.handlers.claude import ClaudeHandlers
            ClaudeHandlers.record_claude_activity(shim, {
                'hook_event_name': 'Stop',
                'provider': 'claude',
                'session_id': sid,
                'root_board_sid': sid,
                'is_child_continuation': False,
                'native_session_id': native,
                'cwd': str(self.root),
                'subagent': False,
                'cli_runner': False,
                'injected_prompt': False,
                'transcript_path': str(tpath),
            })
            self.assertEqual(board.sessions[sid]['model'], 'claude-opus-4-6')
            self.assertEqual(board.sessions[sid]['status'], 'completed')


class G12AntigravityAppNewSessionModelTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.data = self.root / 'data'
        self.data.mkdir()
        self.proj = self.root / 'proj'
        self.proj.mkdir()

    def test_execute_job_passes_model_flag_and_keeps_default_compatible(self):
        recorded = []

        def fake_run(cmd, **_kwargs):
            recorded.append(cmd)
            return SimpleNamespace(returncode=0, stdout='{"conversationId": "11111111-2222-4333-8444-555555555555"}', stderr='')

        # Without model -> exact legacy command shape
        res_plain = sidecar_worker.execute_job(
            {'job_id': 'j1', 'kind': 'new_conversation', 'prompt': '你好'},
            ['/bin/agy', 'agentapi'],
            True,
            run=fake_run,
        )
        self.assertTrue(res_plain['ok'])
        self.assertEqual(recorded[-1], ['/bin/agy', 'agentapi', 'new-conversation', '--', '你好'])

        # With model -> passes --model=<model> before --
        res_model = sidecar_worker.execute_job(
            {'job_id': 'j2', 'kind': 'new_conversation', 'prompt': '深度审查', 'model': 'gemini-3.8-flash-high'},
            ['/bin/agy', 'agentapi'],
            True,
            run=fake_run,
        )
        self.assertTrue(res_model['ok'])
        self.assertEqual(
            recorded[-1],
            ['/bin/agy', 'agentapi', 'new-conversation', '--model=gemini-3.8-flash-high', '--', '深度审查'],
        )

        # Invalid/unsafe model string is ignored by defense-in-depth regex
        res_bad = sidecar_worker.execute_job(
            {'job_id': 'j3', 'kind': 'new_conversation', 'prompt': 'safe', 'model': '--bad flag'},
            ['/bin/agy', 'agentapi'],
            True,
            run=fake_run,
        )
        self.assertTrue(res_bad['ok'])
        self.assertEqual(recorded[-1], ['/bin/agy', 'agentapi', 'new-conversation', '--', 'safe'])

    def test_create_antigravity_app_session_forwards_model_via_sidecar_and_binds_session_model(self):
        patches = [
            patch.object(paths, 'DATA_DIR', self.data),
            patch.object(paths, 'UPLOADS_DIR', self.data / 'uploads'),
            patch.object(paths, 'DRAFTS_DIR', self.data / 'uploads/.drafts'),
            patch.object(session_hosts, 'DATA_DIR', self.data),
            patch.object(session_hosts, 'DB', self.data / 'session-hosts.sqlite3'),
            patch.object(folder_picker, 'HOME', self.root),
            patch.object(antigravity_app, 'ANTIGRAVITY_WAKE_ENABLED', False),
            patch.object(claude_statusline, 'trigger_background_sample', return_value=False),
            patch.object(antigravity_statusline, 'trigger_background_sample', return_value=False),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

        board = core_board.Board(('127.0.0.1', 0), web_handler.Handler)
        port = board.server_address[1]
        thread = threading.Thread(target=board.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True)
        thread.start()
        self.addCleanup(board.server_close)
        self.addCleanup(board.shutdown)

        def browser_post(path, body):
            conn = http.client.HTTPConnection('127.0.0.1', port, timeout=10)
            try:
                conn.request(
                    'POST',
                    path,
                    json.dumps(body).encode('utf-8'),
                    {
                        'Host': f'127.0.0.1:{port}',
                        'Origin': f'http://127.0.0.1:{port}',
                        'Content-Type': 'application/json',
                    },
                )
                resp = conn.getresponse()
                return resp.status, json.loads(resp.read().decode('utf-8'))
            finally:
                conn.close()

        # Invalid model in app mode -> 400
        st_bad, _ = browser_post('/api/threads', {
            'host': 'antigravity',
            'projectId': str(self.proj),
            'prompt': 'hi',
            'model': 'invalid model!',
        })
        self.assertEqual(st_bad, 400)

        # Simulate connected Sidecar worker claiming the new_conversation job
        claimed_jobs = []
        worker_stop = threading.Event()
        conv_uuid = '33333333-4444-4555-8666-777777777777'

        def fake_sidecar():
            sidecar = antigravity_state.antigravity_sidecar(board)
            while not worker_stop.is_set():
                job = sidecar.poll(worker_id='w1', pid=1234, has_agentapi=True, wait_seconds=0.2)
                if job:
                    claimed_jobs.append(job)
                    conn = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
                    try:
                        conn.request(
                            'POST',
                            '/internal/antigravity-sidecar/complete',
                            json.dumps({
                                'job_id': job['job_id'],
                                'ok': True,
                                'returncode': 0,
                                'stdout': conv_uuid,
                                'stderr': '',
                                'conversation_id': conv_uuid,
                            }).encode('utf-8'),
                            {'Content-Type': 'application/json', 'X-Board-Token': board.token},
                        )
                        conn.getresponse().read()
                    finally:
                        conn.close()
                    return

        wt = threading.Thread(target=fake_sidecar, daemon=True)
        wt.start()
        self.addCleanup(worker_stop.set)
        deadline = time.monotonic() + 2.0
        while not antigravity_state.antigravity_sidecar(board).is_connected() and time.monotonic() < deadline:
            time.sleep(0.02)

        st_ok, created = browser_post('/api/threads', {
            'host': 'antigravity',
            'projectId': str(self.proj),
            'prompt': '请用指定模型新建会话',
            'model': 'gemini-4-neon-high',
        })
        wt.join(timeout=3.0)

        self.assertEqual(st_ok, 201, created)
        self.assertEqual(len(claimed_jobs), 1)
        self.assertEqual(claimed_jobs[0]['kind'], 'new_conversation')
        self.assertEqual(claimed_jobs[0]['model'], 'gemini-4-neon-high')
        sid = created['threadId']
        self.assertEqual(board.sessions[sid]['model'], 'gemini-4-neon-high')


class G13HookSpoolTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.data = self.root / 'data'
        self.data.mkdir(mode=0o700)
        self.proj = self.root / 'proj'
        self.proj.mkdir()

    def test_is_spoolable_allows_only_pure_observation_events(self):
        self.assertTrue(hook_spool.is_spoolable('/internal/board-hooks', {'hook_event_name': 'UserPromptSubmit'}))
        self.assertTrue(hook_spool.is_spoolable('/internal/board-hooks', {'hook_event_name': 'Interrupt'}))
        self.assertFalse(hook_spool.is_spoolable('/internal/board-hooks', {'hook_event_name': 'PreToolUse'}))

        self.assertTrue(hook_spool.is_spoolable('/internal/claude-hooks', {'hook_event_name': 'Stop'}))
        self.assertTrue(hook_spool.is_spoolable('/internal/claude-hooks', {'hook_event_name': 'SessionEnd'}))
        self.assertFalse(hook_spool.is_spoolable('/internal/claude-hooks', {'hook_event_name': 'PreToolUse'}))
        self.assertFalse(hook_spool.is_spoolable('/internal/claude-hooks', {'hook_event_name': 'PermissionRequest'}))
        self.assertFalse(hook_spool.is_spoolable('/internal/claude-hooks', {'hook_event_name': 'Stop', 'board_async_rewake': True}))

        self.assertTrue(hook_spool.is_spoolable('/internal/antigravity-hooks', {'hookEventName': 'PreInvocation'}))
        self.assertTrue(hook_spool.is_spoolable('/internal/antigravity-hooks', {'hookEventName': 'Stop'}))
        self.assertFalse(hook_spool.is_spoolable('/internal/antigravity-hooks', {'hookEventName': 'PreToolUse'}))

        self.assertTrue(hook_spool.is_spoolable('/internal/trae-hooks', {'hook_event_name': 'UserPromptSubmit'}))
        self.assertFalse(hook_spool.is_spoolable('/internal/trae-hooks', {'hook_event_name': 'PreToolUse'}))
        self.assertFalse(hook_spool.is_spoolable('/internal/unknown', {'hook_event_name': 'Stop'}))

    def test_permissions_size_cap_count_cap_expiry_and_symlink_defense(self):
        now = 1_700_000_000.0
        p1 = hook_spool.spool_event(
            self.data,
            '/internal/board-hooks',
            {'hook_event_name': 'UserPromptSubmit', 'session_id': '11111111-1111-4111-8111-111111111111', 'prompt': 'hello'},
            now=now,
        )
        self.assertIsNotNone(p1)
        self.assertTrue(p1.name.endswith('.json'))
        spool_dir = self.data / 'hook-spool'
        self.assertEqual(stat.S_IMODE(os.lstat(spool_dir).st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.lstat(p1).st_mode), 0o600)
        self.assertEqual(hook_spool.pending_count(self.data), 1)

        # Oversized event rejected (> 256 KiB)
        huge = hook_spool.spool_event(
            self.data,
            '/internal/board-hooks',
            {'hook_event_name': 'UserPromptSubmit', 'session_id': '11111111-1111-4111-8111-111111111111', 'prompt': 'x' * (300 * 1024)},
            now=now,
        )
        self.assertIsNone(huge)
        self.assertEqual(hook_spool.pending_count(self.data), 1)

        # Count cap enforced, and expired files pruned when cap reached
        cap_dir = self.root / 'cap-data'
        cap_dir.mkdir(mode=0o700)
        for i in range(3):
            res = hook_spool.spool_event(
                cap_dir,
                '/internal/board-hooks',
                {'hook_event_name': 'Stop', 'session_id': '11111111-1111-4111-8111-111111111111', 'idx': i},
                now=now + i,
                max_files=3,
            )
            self.assertIsNotNone(res)
        # 4th fresh file rejected
        self.assertIsNone(hook_spool.spool_event(
            cap_dir,
            '/internal/board-hooks',
            {'hook_event_name': 'Stop', 'session_id': '11111111-1111-4111-8111-111111111111', 'idx': 4},
            now=now + 10,
            max_files=3,
        ))
        self.assertEqual(hook_spool.pending_count(cap_dir), 3)
        # 25 hours later, expired files are pruned and new write succeeds
        fresh_after_expiry = hook_spool.spool_event(
            cap_dir,
            '/internal/board-hooks',
            {'hook_event_name': 'Stop', 'session_id': '11111111-1111-4111-8111-111111111111', 'idx': 5},
            now=now + 25 * 3600,
            max_files=3,
        )
        self.assertIsNotNone(fresh_after_expiry)
        self.assertEqual(hook_spool.pending_count(cap_dir), 1)

        # Symlink inside hook-spool/ is never followed; target file remains untouched
        secret = self.root / 'secret.json'
        secret.write_text(json.dumps({
            'endpoint_path': '/internal/board-hooks',
            'payload': {'hook_event_name': 'UserPromptSubmit', 'session_id': '22222222-2222-4222-8222-222222222222', 'prompt': 'secret'},
            'created_at': now,
        }), encoding='utf-8')
        symlink_entry = spool_dir / '0000000000000001-evil.json'
        os.symlink(secret, symlink_entry)

        fake_board = SimpleNamespace(lock=threading.Lock(), sessions={}, excluded_sessions=set(), followups={})
        # Replay at now + 25h -> p1 expires and symlink is dropped without reading secret
        stats = hook_spool.replay_pending_spool(fake_board, data_dir=self.data, now=now + 25 * 3600)
        self.assertEqual(stats['replayed'], 0)
        self.assertEqual(stats['dropped'], 2)
        self.assertTrue(secret.is_file())
        self.assertFalse(os.path.lexists(symlink_entry))
        self.assertEqual(fake_board.sessions, {})

        # Symlinked hook-spool directory itself is rejected
        sym_data = self.root / 'sym-data'
        sym_data.mkdir(mode=0o700)
        real_target = self.root / 'outside'
        real_target.mkdir()
        os.symlink(real_target, sym_data / 'hook-spool')
        self.assertIsNone(hook_spool.spool_event(
            sym_data,
            '/internal/board-hooks',
            {'hook_event_name': 'Stop', 'session_id': '11111111-1111-4111-8111-111111111111'},
            now=now,
        ))
        self.assertEqual(list(real_target.iterdir()), [])

    def test_all_four_hook_scripts_spool_when_offline_and_never_spool_blocking_hooks(self):
        # 1) Codex hook.py (ensure_server returns False)
        codex_ev = {'hook_event_name': 'UserPromptSubmit', 'session_id': '11111111-1111-4111-8111-111111111111', 'prompt': '离线Codex'}
        with patch.object(codex_hook, 'DATA_DIR', self.data), \
                patch.object(service_control, 'ensure_server', return_value=False), \
                patch.object(sys, 'stdin', io.StringIO(json.dumps(codex_ev))):
            codex_hook.main()
        # Blocking PreToolUse is NOT spooled
        with patch.object(codex_hook, 'DATA_DIR', self.data), \
                patch.object(service_control, 'ensure_server', return_value=False), \
                patch.object(sys, 'stdin', io.StringIO(json.dumps({
                    'hook_event_name': 'PreToolUse', 'session_id': '11111111-1111-4111-8111-111111111111',
                }))):
            codex_hook.main()
        self.assertEqual(hook_spool.pending_count(self.data), 1)

        # 2) Claude claude_hook.py (HTTP POST fails with ConnectionRefusedError)
        (self.data / 'token').write_text('tok', encoding='utf-8')
        claude_ev = {'hook_event_name': 'UserPromptSubmit', 'session_id': '22222222-2222-4222-8222-222222222222', 'cwd': str(self.proj), 'prompt': '离线Claude'}
        with patch.object(claude_hook, 'DATA_DIR', self.data), \
                patch.object(service_control, 'ensure_server', return_value=True), \
                patch.object(claude_hook, 'post', side_effect=ConnectionRefusedError('offline')), \
                patch.object(sys, 'argv', ['claude_hook.py']), \
                patch.object(sys, 'stdin', io.TextIOWrapper(io.BytesIO(json.dumps(claude_ev).encode()))), \
                patch.object(sys, 'stdout', io.StringIO()), \
                patch.object(sys, 'stderr', io.StringIO()):
            self.assertEqual(claude_hook.main(), 0)
        self.assertEqual(hook_spool.pending_count(self.data), 2)

        # 3) Antigravity antigravity_hook.py (HTTP POST fails offline & ensure_server returns False -> still emits valid ProtoJSON)
        agy_ev = {'conversationId': '33333333-3333-4333-8333-333333333333', 'cwd': str(self.proj), 'lastUserInput': '<USER_REQUEST>离线Agy</USER_REQUEST>'}
        agy_stdout = io.StringIO()
        with patch.object(antigravity_hook, 'DATA_DIR', self.data), \
                patch.object(antigravity_hook, 'post', side_effect=ConnectionRefusedError('offline')), \
                patch.object(service_control, 'ensure_server', return_value=False), \
                patch.object(sys, 'argv', ['antigravity_hook.py', '--event', 'PreInvocation']), \
                patch.object(sys, 'stdin', io.TextIOWrapper(io.BytesIO(json.dumps(agy_ev).encode()))), \
                patch.object(sys, 'stdout', agy_stdout), \
                patch.object(sys, 'stderr', io.StringIO()):
            self.assertEqual(antigravity_hook.main(), 0)
        self.assertEqual(json.loads(agy_stdout.getvalue()), {})
        self.assertEqual(hook_spool.pending_count(self.data), 3)

        # 4) TRAE trae_hook.py (missing token / offline -> spools and exits silently)
        (self.data / 'token').unlink()
        trae_ev = {'hook_event_name': 'UserPromptSubmit', 'session_id': 'a1b2c3d4e5f6a1b2c3d4e5f6', 'cwd': str(self.proj), 'prompt': '离线TRAE'}
        with patch.object(trae_hook, 'DATA_DIR', self.data), \
                patch.object(sys, 'argv', ['trae_hook.py']), \
                patch.object(sys, 'stdin', io.TextIOWrapper(io.BytesIO(json.dumps(trae_ev).encode()))), \
                patch.object(sys, 'stdout', io.StringIO()):
            trae_hook.main()
        self.assertEqual(hook_spool.pending_count(self.data), 4)

    def test_watch_board_events_replays_spooled_events_in_order_and_skips_stale_overwrites(self):
        patches = [
            patch.object(paths, 'DATA_DIR', self.data),
            patch.object(paths, 'READ_MARKERS_FILE', self.data / 'read-markers.json'),
            patch.object(paths, 'ARCHIVED_FILE', self.data / 'archived.json'),
            patch.object(paths, 'FOLLOWUP_REQUESTS_FILE', self.data / 'followup-requests.json'),
            patch.object(paths, 'CREATED_THREADS_FILE', self.data / 'created-threads.json'),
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

        board = core_board.Board(('127.0.0.1', 0), web_handler.Handler)
        self.addCleanup(board.server_close)

        now = time.time()
        # Pre-existing live completed Codex session with newer updated_at
        live_codex_sid = '99999999-9999-4999-8999-999999999999'
        with board.lock:
            board.sessions[live_codex_sid] = {
                'session_id': live_codex_sid,
                'provider': 'codex',
                'title': 'Live finished',
                'status': 'completed',
                'updated_at': now - 5,
                'last_activity_at': now - 5,
            }

        # Stale Codex UserPromptSubmit (older than live_codex_sid updated_at) -> must be skipped!
        hook_spool.spool_event(
            self.data,
            '/internal/board-hooks',
            {'hook_event_name': 'UserPromptSubmit', 'session_id': live_codex_sid, 'turn_id': 'old-turn', 'prompt': 'stale'},
            now=now - 30,
        )

        # Fresh chronological pairs across all 4 hosts
        codex_sid = '11111111-1111-4111-8111-111111111111'
        claude_native = '22222222-2222-4222-8222-222222222222'
        agy_native = '33333333-3333-4333-8333-333333333333'
        trae_native = 'a1b2c3d4e5f6a1b2c3d4e5f6'

        hook_spool.spool_event(
            self.data, '/internal/board-hooks',
            {'hook_event_name': 'UserPromptSubmit', 'session_id': codex_sid, 'turn_id': 't1', 'prompt': '离线Codex任务'},
            now=now - 20,
        )
        hook_spool.spool_event(
            self.data, '/internal/board-hooks',
            {'hook_event_name': 'Interrupt', 'session_id': codex_sid, 'turn_id': 't1'},
            now=now - 19,
        )
        hook_spool.spool_event(
            self.data, '/internal/claude-hooks',
            {'hook_event_name': 'UserPromptSubmit', 'session_id': claude_native, 'cwd': str(self.proj), 'prompt': '离线Claude任务'},
            now=now - 18,
        )
        hook_spool.spool_event(
            self.data, '/internal/claude-hooks',
            {'hook_event_name': 'Stop', 'session_id': claude_native, 'cwd': str(self.proj)},
            now=now - 17,
        )
        hook_spool.spool_event(
            self.data, '/internal/antigravity-hooks',
            {'hookEventName': 'PreInvocation', 'conversationId': agy_native, 'cwd': str(self.proj), 'lastUserInput': '<USER_REQUEST>离线Agy任务</USER_REQUEST>'},
            now=now - 16,
        )
        hook_spool.spool_event(
            self.data, '/internal/antigravity-hooks',
            {'hookEventName': 'Stop', 'conversationId': agy_native, 'cwd': str(self.proj), 'fullyIdle': True},
            now=now - 15,
        )
        hook_spool.spool_event(
            self.data, '/internal/trae-hooks',
            {'hook_event_name': 'UserPromptSubmit', 'session_id': trae_native, 'cwd': str(self.proj), 'prompt': '离线TRAE任务'},
            now=now - 14,
        )
        hook_spool.spool_event(
            self.data, '/internal/trae-hooks',
            {'hook_event_name': 'Stop', 'session_id': trae_native, 'cwd': str(self.proj), 'last_assistant_message': 'TRAE完成'},
            now=now - 13,
        )
        self.assertEqual(hook_spool.pending_count(self.data), 9)

        seq_before = board.event_seq
        core_events.watch_board_events(board, interval=0.01, rounds=1)

        self.assertEqual(hook_spool.pending_count(self.data), 0)
        self.assertGreater(board.event_seq, seq_before)
        # Live finished Codex session stayed completed (not overwritten by stale spool!)
        self.assertEqual(board.sessions[live_codex_sid]['status'], 'completed')
        # All 4 hosts replayed cleanly in chronological order to completed state
        self.assertEqual(board.sessions[codex_sid]['status'], 'completed')
        claude_sid = session_hosts.canonical('claude', claude_native)
        self.assertEqual(board.sessions[claude_sid]['status'], 'completed')
        self.assertEqual(board.sessions[claude_sid]['title'], '离线Claude任务')
        agy_sid = session_hosts.canonical('antigravity', agy_native)
        self.assertEqual(board.sessions[agy_sid]['status'], 'completed')
        self.assertEqual(board.sessions[agy_sid]['title'], '离线Agy任务')
        trae_sid = session_hosts.canonical('trae', trae_native)
        self.assertEqual(board.sessions[trae_sid]['status'], 'completed')
        self.assertEqual(board.sessions[trae_sid]['provider'], 'trae')


class G14LegacyCleanupTests(unittest.TestCase):
    def test_retired_root_hooks_and_unreferenced_dead_functions_removed(self):
        self.assertFalse((REPO_ROOT / 'hooks' / 'hooks.json').exists())
        self.assertFalse(hasattr(claude_legacy, 'CLAUDE_UNSUPPORTED'))
        self.assertFalse(hasattr(antigravity_launch, 'launch'))
        self.assertFalse(hasattr(antigravity_launch, 'clean_environment'))
        self.assertFalse(hasattr(claude_hook_dispatch, 'dispatch'))
        # Live helper still present
        self.assertTrue(callable(antigravity_launch.resolve_agy))


class G16CodexQuestionCardTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_question_service_missing_group_marks_stale(self):
        client = MagicMock()
        client.__enter__.return_value = client
        client.snapshot.return_value = {}
        service = QuestionService(client_factory=Mock(return_value=client))
        with self.assertRaises(QuestionError) as caught:
            service.answer('sid', {'question_id': 'closed', 'turn_id': 'old',
                                   'answers': {'q0': '继续'}, 'client_request_id': 'request-0001'})
        self.assertIs(caught.exception.stale, True)
        client.request.assert_not_called()
        self.assertFalse(service.submissions)

    def test_stale_virtual_answer_keeps_browser_validation(self):
        for error, expected in ((PermissionError('origin'), 403), (ValueError('content type'), 400)):
            with self.subTest(expected=expected):
                sid = 'virtual-validation-answer'
                h = object.__new__(web_handler.Handler)
                h.read_browser_json = Mock(side_effect=error)
                h.send_json = Mock()
                h.send_error = Mock()
                h.server = SimpleNamespace(lock=threading.Lock(),
                                           sessions={sid: {'provider': 'team', 'is_team_root': True}},
                                           followups={}, questions=Mock())
                h.handle_question_answer(sid)
                if expected == 403:
                    h.send_error.assert_called_once_with(403)
                else:
                    self.assertEqual(h.send_json.call_args.args[0], 400)
                h.server.questions.answer.assert_not_called()

    def test_cli_and_team_worker_empty_bridge_never_use_app_ipc(self):
        for task in ({'provider': 'codex', 'endpoint': 'codex_cli'},
                     {'provider': 'codex', 'is_team_worker': True}):
            for expired in (False, True):
                for has_bridge in (False, True):
                    with self.subTest(task=task, expired=expired, has_bridge=has_bridge):
                        sid = 'stale-codex-cli-answer'
                        bridge = Mock(spec=app_server_bridge.AppServerBridge)
                        bridge.pending_questions.return_value = []
                        bridge.was_question_expired.return_value = expired
                        h = object.__new__(web_handler.Handler)
                        h.read_browser_json = Mock(return_value={'question_id': 'closed', 'answers': {'q0': '继续'}})
                        h.send_json = Mock()
                        h.server = SimpleNamespace(
                            lock=threading.Lock(), sessions={sid: task},
                            followups={sid: {'bridge': bridge}} if has_bridge else {}, questions=Mock(),
                        )
                        h.handle_question_answer(sid)
                        self.assertEqual(h.send_json.call_args.args[0], 409)
                        self.assertIs(h.send_json.call_args.args[1].get('stale'), True)
                        h.server.questions.answer.assert_not_called()
                        h.server.questions.get.assert_not_called()

    def test_question_error_stale_flag_preserves_real_connection_errors(self):
        for exc, expected in ((QuestionError('此问题已回答或已过期', stale=True), True),
                              (QuestionError('Codex App 问题连接暂不可用'), False)):
            with self.subTest(expected=expected):
                sid = 'real-codex-desktop-answer'
                h = object.__new__(web_handler.Handler)
                h.read_browser_json = Mock(return_value={'question_id': 'closed', 'answers': {'q0': '继续'}})
                h.send_json = Mock()
                h.server = SimpleNamespace(lock=threading.Lock(), sessions={sid: {'provider': 'codex'}},
                                           followups={}, questions=Mock())
                h.server.questions.answer.side_effect = exc
                with patch.object(followup_handlers, '_native_question_groups', return_value=[]):
                    h.handle_question_answer(sid)
                self.assertEqual(h.send_json.call_args.args[0], 409)
                body = h.send_json.call_args.args[1]
                self.assertEqual(body['error'], str(exc))
                if expected:
                    self.assertIs(body.get('stale'), True)
                else:
                    self.assertNotIn('stale', body)

    def test_auto_resolution_ms_expires_pending_question_and_rejects_late_answer(self):
        log_out = self.root / 'auto_res_rpc.jsonl'
        fake_codex = _write_fake_codex(
            self.root / 'fake_codex_auto_res.py',
            f'''
import json, sys
log = open({str(log_out)!r}, "w", encoding="utf-8")
for raw in sys.stdin:
    msg = json.loads(raw)
    log.write(json.dumps(msg, ensure_ascii=False) + "\\n"); log.flush()
    method = msg.get("method")
    req_id = msg.get("id")
    if method == "initialize":
        print(json.dumps({{"id": req_id, "result": {{}}}}), flush=True)
    elif method == "thread/resume":
        print(json.dumps({{"id": req_id, "result": {{"thread": {{"id": "44441111-2222-4333-8444-555555555555"}}}}}}), flush=True)
    elif method == "turn/start":
        print(json.dumps({{"id": req_id, "result": {{"turn": {{"id": "turn-ar-1"}}}}}}), flush=True)
        print(json.dumps({{"id": 901, "method": "item/tool/requestUserInput", "params": {{
            "turnId": "turn-ar-1",
            "autoResolutionMs": 220,
            "questions": [{{"id": "q_mode", "question": "自动超时的选择", "isOther": True, "options": [{{"label": "A", "description": "opt A"}}]}}]
        }}}}), flush=True)
        q_reply = json.loads(sys.stdin.readline())
        log.write(json.dumps(q_reply, ensure_ascii=False) + "\\n"); log.flush()
        print(json.dumps({{"method": "turn/completed", "params": {{"threadId": "44441111-2222-4333-8444-555555555555"}}}}), flush=True)
        break
''',
        )

        q_ready = threading.Event()
        q_cleared = threading.Event()
        turn_done = threading.Event()
        observed_group = {}

        def on_change(_sid, **vals):
            if vals.get('awaiting_question') is True:
                q_ready.set()
            elif vals.get('awaiting_question') is False and q_ready.is_set():
                q_cleared.set()
            if vals.get('status') in {'completed', 'failed'}:
                turn_done.set()

        with patch.object(app_server_bridge, 'resolve_codex_cli', return_value=str(fake_codex)):
            bridge = app_server_bridge.AppServerBridge(
                '44441111-2222-4333-8444-555555555555',
                '测试超时自动清理',
                on_change,
                self.root / 'companion.log',
                cwd=str(self.root),
            )
            bridge.start()
            self.assertTrue(q_ready.wait(timeout=5.0))
            pending = bridge.pending_questions()
            if pending:
                observed_group.update(pending[0])
            self.assertTrue(q_cleared.wait(timeout=5.0))
            self.assertEqual(bridge.pending_questions(), [])
            self.assertTrue(bridge.was_question_expired('901'))
            self.assertTrue(turn_done.wait(timeout=5.0))

        self.assertEqual(observed_group.get('auto_resolution_ms'), 220)
        self.assertIsInstance(observed_group.get('expires_at'), float)
        self.assertTrue(observed_group['questions'][0]['isOther'])

        # Late answer via HTTP handler must return 409 without touching Desktop App IPC
        h = web_handler.Handler.__new__(web_handler.Handler)
        h.read_browser_json = Mock(return_value={'question_id': '901', 'answers': {'q_mode': 'A'}})
        h.send_json = Mock()
        app_questions_mock = MagicMock()
        h.server = SimpleNamespace(
            lock=threading.Lock(),
            sessions={'44441111-2222-4333-8444-555555555555': {'status': 'running'}},
            followups={'44441111-2222-4333-8444-555555555555': {'bridge': bridge}},
            questions=app_questions_mock,
        )
        h.handle_question_answer('44441111-2222-4333-8444-555555555555')
        app_questions_mock.answer.assert_not_called()
        self.assertEqual(h.send_json.call_args.args[0], 409)
        self.assertIs(h.send_json.call_args.args[1].get('stale'), True)

    def test_is_other_propagated_and_free_text_answers_accepted(self):
        log_out = self.root / 'is_other_rpc.jsonl'
        fake_codex = _write_fake_codex(
            self.root / 'fake_codex_is_other.py',
            f'''
import json, sys
log = open({str(log_out)!r}, "w", encoding="utf-8")
for raw in sys.stdin:
    msg = json.loads(raw)
    log.write(json.dumps(msg, ensure_ascii=False) + "\\n"); log.flush()
    method = msg.get("method")
    req_id = msg.get("id")
    if method == "initialize":
        print(json.dumps({{"id": req_id, "result": {{}}}}), flush=True)
    elif method == "thread/resume":
        print(json.dumps({{"id": req_id, "result": {{"thread": {{"id": "55551111-2222-4333-8444-555555555555"}}}}}}), flush=True)
    elif method == "turn/start":
        print(json.dumps({{"id": req_id, "result": {{"turn": {{"id": "turn-other-1"}}}}}}), flush=True)
        print(json.dumps({{"id": 902, "method": "item/tool/requestUserInput", "params": {{
            "turnId": "turn-other-1",
            "questions": [
                {{"id": "q_env", "question": "选择环境", "isOther": True, "options": [{{"label": "Staging", "description": ""}}, {{"label": "其他", "description": "", "isOther": True}}]}},
                {{"id": "q_note", "question": "补充说明", "isOther": True, "options": [{{"label": "默认", "description": ""}}]}}
            ]
        }}}}), flush=True)
        q_reply = json.loads(sys.stdin.readline())
        log.write(json.dumps(q_reply, ensure_ascii=False) + "\\n"); log.flush()
        print(json.dumps({{"method": "turn/completed", "params": {{"threadId": "55551111-2222-4333-8444-555555555555"}}}}), flush=True)
        break
''',
        )

        q_ready = threading.Event()
        turn_done = threading.Event()

        def on_change(_sid, **vals):
            if vals.get('awaiting_question') is True:
                q_ready.set()
            if vals.get('status') in {'completed', 'failed'}:
                turn_done.set()

        with patch.object(app_server_bridge, 'resolve_codex_cli', return_value=str(fake_codex)):
            bridge = app_server_bridge.AppServerBridge(
                '55551111-2222-4333-8444-555555555555',
                '测试自定义答案',
                on_change,
                self.root / 'companion.log',
                cwd=str(self.root),
            )
            bridge.start()
            self.assertTrue(q_ready.wait(timeout=5.0))
            pending = bridge.pending_questions()
            self.assertEqual(len(pending), 1)
            q0 = pending[0]['questions'][0]
            self.assertTrue(q0['isOther'])
            self.assertTrue(q0['options'][1].get('isOther'))

            # Submit custom free-text answers via HTTP Handler (both string & structured {"other": ...})
            h = web_handler.Handler.__new__(web_handler.Handler)
            h.read_browser_json = Mock(return_value={
                'question_id': '902',
                'answers': {
                    'q_env': '自定义灰度集群 canary-2',
                    'q_note': {'other': '仅在晚间窗口发布'},
                },
            })
            h.send_json = Mock()
            h.server = SimpleNamespace(
                lock=threading.Lock(),
                sessions={'55551111-2222-4333-8444-555555555555': {'status': 'running'}},
                followups={'55551111-2222-4333-8444-555555555555': {'bridge': bridge}},
                questions=MagicMock(),
            )
            h.handle_question_answer('55551111-2222-4333-8444-555555555555')
            self.assertEqual(h.send_json.call_args.args[0], 200)
            self.assertTrue(turn_done.wait(timeout=5.0))

        rpcs = [json.loads(line) for line in log_out.read_text(encoding='utf-8').splitlines()]
        reply = next(m for m in rpcs if m.get('id') == 902)
        self.assertEqual(
            reply['result']['answers'],
            {
                'q_env': {'answers': ['自定义灰度集群 canary-2']},
                'q_note': {'answers': ['仅在晚间窗口发布']},
            },
        )


class HostMatrixRealCheckScriptTests(unittest.TestCase):
    def test_refuses_without_opt_in_and_refuses_leaked_board_env(self):
        runner = Mock()
        stdout = io.StringIO()
        with patch.object(sys, 'stdout', stdout):
            rc_no_env = host_matrix_real_check.main(['--offline-contracts'], env={}, runner=runner)
        self.assertEqual(rc_no_env, 2)
        runner.assert_not_called()

        with patch.object(sys, 'stdout', io.StringIO()):
            rc_leaked = host_matrix_real_check.main(
                ['--offline-contracts'],
                env={'TATAI_REAL_HOST_TESTS': '1', 'BOARD_PORT': '50544'},
                runner=runner,
            )
        self.assertEqual(rc_leaked, 2)
        runner.assert_not_called()

    def test_offline_contracts_with_mocked_cli_outputs(self):
        def fake_runner(cmd, **_kwargs):
            joined = ' '.join(cmd)
            if '--version' in cmd:
                if 'codex' in cmd[0]:
                    return SimpleNamespace(returncode=0, stdout='codex-cli 0.167.0-alpha.3.2\n', stderr='')
                if 'claude' in cmd[0]:
                    return SimpleNamespace(returncode=0, stdout='2.1.330 (Claude Code)\n', stderr='')
                return SimpleNamespace(returncode=0, stdout='1.5.14\n', stderr='')
            if 'generate-json-schema' in cmd:
                out_dir = Path(cmd[cmd.index('--out') + 1])
                (out_dir / 'schema.json').write_text(
                    json.dumps({
                        'methods': list(host_matrix_real_check.CODEX_REQUIRED_METHODS),
                        'fields': list(host_matrix_real_check.CODEX_USER_INPUT_FIELDS),
                    }),
                    encoding='utf-8',
                )
                return SimpleNamespace(returncode=0, stdout='', stderr='')
            if 'codex' in cmd[0]:
                return SimpleNamespace(returncode=0, stdout='--listen --json\n', stderr='')
            if 'claude' in cmd[0]:
                return SimpleNamespace(
                    returncode=0,
                    stdout=' '.join(host_matrix_real_check.CLAUDE_REQUIRED_FLAGS + host_matrix_real_check.CLAUDE_PLUGIN_SUBCOMMANDS),
                    stderr='',
                )
            if 'new-conversation' in joined:
                return SimpleNamespace(returncode=0, stdout='Usage: agentapi new-conversation [--model=<id>] <prompt>\n', stderr='')
            if 'agentapi' in joined:
                return SimpleNamespace(returncode=0, stdout='send-message new-conversation\n', stderr='')
            return SimpleNamespace(
                returncode=0,
                stdout=' '.join(host_matrix_real_check.AGY_REQUIRED_FLAGS + host_matrix_real_check.AGY_PLUGIN_SUBCOMMANDS),
                stderr='',
            )

        report = host_matrix_real_check.check_offline_contracts(
            binaries={'codex': '/mock/codex', 'claude': '/mock/claude', 'antigravity': '/mock/agy', 'trae': None},
            env={'PATH': '/usr/bin'},
            runner=fake_runner,
        )
        self.assertTrue(report['all_ok'], report)
        self.assertEqual(report['session_ids'], [])
        self.assertEqual(report['hosts']['codex']['version_status'], 'supported')
        self.assertTrue(report['hosts']['antigravity']['agentapi_new_conversation_supports_model'])
        self.assertFalse(report['hosts']['trae']['installed'])


if __name__ == '__main__':
    unittest.main()
