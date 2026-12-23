"""Focused checks for the real isolated Board and the standard-library CDP client."""

import base64
from contextlib import closing
import hashlib
import http.client
import json
import os
from pathlib import Path
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

from harness import ui_audit


class BoardAuditTest(unittest.TestCase):
    def setUp(self):
        self.board = self.enterContext(ui_audit.IsolatedBoardAuditServer())
        self.cookie = self.board.fetch_auth_cookie()

    def get_json(self, path):
        status, _, raw = ui_audit._http(self.board.base_url + path, headers={'Cookie': self.cookie})
        self.assertEqual(status, 200, raw)
        return json.loads(raw)

    def sessions(self):
        return {row['session_id']: row for row in self.get_json('/api/sessions')['sessions']}

    def messages(self, sid):
        return self.get_json(f'/api/sessions/{sid}/messages?include_meta=1')

    def post_json(self, path, payload, *, expected_status):
        status, _, raw = ui_audit._http(
            self.board.base_url + path, 'POST',
            headers={'Cookie': self.cookie, 'Origin': self.board.base_url}, payload=payload,
        )
        self.assertEqual(status, expected_status, raw)
        return json.loads(raw)

    def test_schedules_scenario_real_api_lifecycle_and_script_execution(self):
        fixture = self.board.seed_scenario('schedules')
        self.assertEqual(self.board.seed_scenario('schedules'), fixture)
        jobs = self.get_json('/api/schedules')['jobs']
        self.assertEqual({job['job_id'] for job in jobs}, {fixture['job'],fixture['script_job']})
        detail = self.get_json('/api/schedules/'+fixture['job'])
        self.assertEqual(detail['runs'][0]['target_session_id'],fixture['session'])
        self.assertEqual(detail['runs'][0]['status'],'succeeded')
        preview=self.post_json('/api/schedules/preview',{'schedule_kind':'interval','interval_seconds':60},expected_status=200)
        self.assertTrue(preview['next_runs'])
        created=self.post_json('/api/schedules',{'name':'UI 创建测试','schedule_kind':'once','delay_seconds':3600,
            'target_kind':'session_followup','target_config':{'session_id':fixture['session'],'prompt':'汇总'},
            'notify_policy':'never'},expected_status=201)['job']
        base='/api/schedules/'+created['job_id']
        paused=self.post_json(base+'/pause',{},expected_status=200)['job']
        self.assertEqual(paused['status'],'paused')
        self.assertEqual(self.post_json(base+'/resume',{},expected_status=200)['job']['status'],'active')
        launched=self.post_json('/api/schedules/'+fixture['script_job']+'/run-now',{},expected_status=202)
        run_id=launched['run']['run_id']
        end=time.monotonic()+8
        while time.monotonic()<end:
            runs=self.get_json('/api/schedules/'+fixture['script_job']+'/runs')['runs']
            run=next(r for r in runs if r['run_id']==run_id)
            if run['status']!='running':break
            time.sleep(0.05)
        self.assertEqual(run['status'],'succeeded',run)
        self.assertIn('isolated schedule check',run['stdout_tail'])
        self.assertEqual(self.post_json(base+'/delete',{},expected_status=200)['deleted'],True)
        self.assertNotIn(created['job_id'],{j['job_id'] for j in self.get_json('/api/schedules')['jobs']})

    def test_codex_followup_records_referenced_context_and_presents_clean_message(self):
        history = '被引用会话独有的历史答复'
        ref = self.board.seed_single_session(title='引用来源', messages=[
            {'role': 'user', 'text': '请记录来源历史。'},
            {'role': 'assistant', 'text': history, 'phase': 'final_answer'},
        ])
        sid = self.board.seed_single_session(title='接收引用')
        prompt = '请使用引用会话的历史。'
        self.post_json(f'/api/sessions/{sid}/followup', {
            'prompt': prompt, 'referenced_sessions': [{'session_id': ref}],
        }, expected_status=202)

        captured, = self.board.captured_prompts()
        self.assertEqual(captured['session_id'], sid)
        self.assertTrue(captured['prompt'].startswith(prompt))
        self.assertIn('<tower-referenced-sessions>', captured['prompt'])
        self.assertIn(history, captured['prompt'])
        captured['prompt'] = '本地修改'
        self.assertIn(history, self.board.captured_prompts()[0]['prompt'])
        payload = self.messages(sid)
        user, assistant = payload['messages'][-2:]
        self.assertEqual((user['role'], user['text']), ('user', prompt))
        self.assertEqual(user['referenced_sessions'], [{
            'session_id': ref, 'title': '引用来源', 'project_name': self.board.workspace.name, 'provider': 'codex',
        }])
        self.assertEqual((assistant['phase'], assistant['text']), ('final_answer', '隔离桩已收到消息。'))
        self.assertEqual(payload['followup']['status'], 'completed')
        self.assertEqual(self.sessions()[sid]['status'], 'completed')

    def test_project_list_and_first_codex_turn_use_the_isolated_workspace(self):
        project, = self.get_json('/api/projects')['projects']
        self.assertEqual((project['name'], project['rootPath']),
                         (self.board.workspace.name, str(self.board.workspace)))
        prompt = '隔离项目新会话首条提示。'
        result = self.post_json('/api/threads', {
            'host': 'codex_cli', 'worktree_mode': 'direct',
            'projectId': project['projectId'], 'prompt': prompt,
        }, expected_status=201)
        sid = result['threadId']
        captured, = self.board.captured_prompts()
        self.assertEqual(captured['session_id'], sid)
        self.assertTrue(captured['prompt'].startswith(prompt + '\n\n<tower-visual-guidance>'))
        self.assertIn('</tower-visual-guidance>\n\n<tower-reply-style>', captured['prompt'])
        self.assertEqual([row['text'] for row in self.messages(sid)['messages']],
                         [prompt, '隔离桩已收到消息。'])
        self.assertEqual(self.sessions()[sid]['status'], 'completed')

    def test_real_bootstrap_is_single_use_and_permissions_are_preconfigured(self):
        base = self.board.base_url
        self.assertEqual(ui_audit._http(base + '/api/sessions')[0], 401)
        self.assertEqual(ui_audit._http(base + '/internal/auth/bootstrap-ticket', 'POST')[0], 403)
        url = self.board.bootstrap_auth_url('/?task=fixture')
        status, headers, _ = ui_audit._http(url)
        self.assertEqual(status, 302)
        self.assertEqual(headers['Location'], '/?task=fixture')
        self.assertIn('HttpOnly', headers['Set-Cookie'])
        self.assertEqual(ui_audit._http(url)[0], 403)
        status, _, page = ui_audit._http(base + '/', headers={'Cookie': self.cookie})
        self.assertEqual(status, 200)
        self.assertIn(b'id="messages"', page)
        self.assertTrue(self.get_json('/api/admin/app-prefs')['prefs']['onboarding_completed'])
        self.assertTrue(self.get_json('/api/permissions')['configured'])
        self.assertEqual(self.get_json('/health?scope=runtime')['runtime']['data_dir'], str(self.board.data_dir))
        for path in ('/api/models', '/api/hosts?probe=0', '/api/usage-limits', '/api/aiden-usage-limits',
                     '/api/claude-usage-limits', '/api/antigravity-usage-limits', '/api/host-icons/codex.png'):
            with self.subTest(path=path):
                self.assertEqual(ui_audit._http(base + path, headers={'Cookie': self.cookie})[0], 200)

    def test_three_providers_read_their_native_files(self):
        self.assertTrue(self.board.home.is_relative_to(self.board.root))
        self.assertNotEqual(Path.home(), self.board.home)
        examples = {'codex': '.codex', 'claude': '.claude', 'antigravity': '.gemini'}
        for provider, folder in examples.items():
            with self.subTest(provider=provider):
                sid = self.board.seed_single_session(provider=provider, status='running', messages=[
                    {'role': 'user', 'text': '自定义用户问题'},
                    {'role': 'assistant', 'text': '处理中'},
                ])
                task = self.sessions()[sid]
                self.assertEqual(task['provider'], provider)
                self.assertEqual(task['status'], 'running')
                self.assertEqual(task['cwd'], str(self.board.workspace))
                files = list((self.board.home / folder).rglob('*.jsonl'))
                self.assertEqual(len(files), 1)
                self.assertIn(task['native_session_id'], str(files[0]))
                first = self.messages(sid)['messages']
                self.assertEqual([message['text'] for message in first], ['自定义用户问题', '处理中'])
                self.board.mark_session_completed(sid, final_text='原生日志终答')
                self.assertIn('原生日志终答', files[0].read_text(encoding='utf-8'))
                latest = self.messages(sid)['messages'][-1]
                self.assertEqual((latest['text'], latest['phase']), ('原生日志终答', 'final_answer'))
                self.assertEqual(self.sessions()[sid]['status'], 'completed')

    def test_basic_ledger_and_acceptance_use_real_frontend_contract(self):
        fixture = self.board.seed_scenario('basic')
        self.assertEqual(fixture, self.board.seed_scenario('basic'))
        tasks = self.sessions()
        self.assertEqual(set(tasks), set(fixture.values()))
        self.assertTrue(all(task['status'] == 'completed' for task in tasks.values()))
        team = tasks[fixture['team']]['team']
        self.assertEqual(team['final_gate_state']['status'], 'pass')
        self.assertEqual(team['final_gate_state']['round'], 1)
        detail = self.get_json(f"/api/sessions/{fixture['team']}/team")['team']
        self.assertEqual(detail['final_gate_state']['gate_verdict'], 'PASS')
        self.assertEqual(detail['acceptance_items'][0]['status'], 'passed')
        reply = [message for message in self.messages(fixture['team'])['messages']
                 if (message.get('team_meta') or {}).get('kind') == 'role_reply']
        planning, worker, final = [message['team_meta'] for message in reply]
        self.assertEqual(planning['delegated_to'], ['worker'])
        self.assertTrue(planning['is_intermediate'])
        self.assertTrue(worker['is_intermediate'])
        self.assertFalse(worker['is_coordinator'])
        self.assertEqual(final['role_id'], team['coordinator_role'])
        self.assertTrue(final['is_coordinator'])
        self.assertFalse(final['is_intermediate'])

    def test_custom_team_uses_coordinator_id_even_when_mention_is_different(self):
        sid = self.board.seed_team_session(config={
            'id': 'audit-custom',
            'coordinator_role': 'architect',
            'roles': [{'id': 'chief', 'mention': 'architect'}, {'id': 'verifier', 'mention': 'qa'}],
        })
        self.board.add_worker_reply(sid, '实测通过', role_id='verifier')
        self.board.add_coordinator_reply(sid, '交付完成')
        entries = self.messages(sid)['messages']
        self.assertEqual(entries[-2]['team_meta']['role_id'], 'verifier')
        self.assertEqual(entries[-1]['team_meta']['role_id'], 'chief')
        self.assertTrue(entries[-1]['team_meta']['is_coordinator'])
        self.assertFalse(entries[-1]['team_meta']['is_intermediate'])

    def test_convergence_pause_carries_trace_in_checkpoint_and_ledger(self):
        sid = self.board.seed_scenario('convergence-pause')['pause']
        task = self.sessions()[sid]
        cp = task['team']['checkpoint']
        self.assertEqual((task['status'], task['team']['status']), ('completed', 'paused_checkpoint'))
        self.assertEqual(cp['kind'], 'convergence_guard')
        self.assertEqual([row['outcome'] for row in cp['stall_trace']], ['fail', 'pass', 'fail'])
        self.assertEqual([row['round'] for row in cp['stall_trace']], [1, 2, 3])
        meta = self.messages(sid)['messages'][-1]['team_meta']
        self.assertEqual(meta['checkpoint_kind'], 'convergence_guard')
        self.assertEqual(meta['stall_trace'], cp['stall_trace'])

    def test_question_card_is_a_real_wait_and_accepts_an_answer(self):
        sid = self.board.seed_scenario('question-card')['question']
        task = self.sessions()[sid]
        self.assertEqual(task['awaiting'], 'question')
        card, = task['pending_questions']
        question, = card['questions']
        self.assertEqual([opt['label'] for opt in question['options']], ['桌面与移动端', '仅桌面'])
        path = f'/api/sessions/{sid}/questions'
        self.assertEqual(self.get_json(path)['pending'], [card])
        status, _, raw = ui_audit._http(
            self.board.base_url + path, 'POST',
            headers={'Cookie': self.cookie, 'Origin': self.board.base_url},
            payload={'question_id': card['id'], 'turn_id': card['turn_id'],
                     'answers': {question['id']: '桌面与移动端'}},
        )
        self.assertEqual(status, 200, raw)
        self.assertEqual(self.get_json(path)['pending'], [])

    def test_completion_publishes_sse_after_latest_final_is_readable(self):
        sid = self.board.seed_scenario('completion-race')['race']
        self.assertEqual(self.sessions()[sid]['team']['status'], 'running')
        before = self.messages(sid)
        with closing(http.client.HTTPConnection('127.0.0.1', urlsplit(self.board.base_url).port, timeout=3)) as conn:
            conn.request('GET', '/api/events', headers={'Cookie': self.cookie})
            response = conn.getresponse()
            self.assertEqual(response.status, 200)
            self.assertTrue(response.headers['Content-Type'].startswith('text/event-stream'))
            self.assertTrue(response.readline().startswith(b'retry:'))
            initial = response.readline().strip()
            self.assertEqual(response.readline(), b'\n')
            seq = self.board.mark_session_completed(sid, final_text='最新主控终答', role_id='lead')
            changed = response.readline().strip()
            self.assertNotEqual(changed, initial)
            self.assertTrue(changed.endswith(f'.{seq}'.encode()), changed)
        updated = self.sessions()[sid]
        self.assertEqual(updated['status'], 'completed')
        self.assertEqual(updated['team']['status'], 'completed')
        self.assertGreaterEqual(updated['completed_at'], updated['created_at'])
        final = self.messages(sid)
        self.assertNotEqual(before['stamp'], final['stamp'])
        latest = final['messages'][-1]
        self.assertEqual(latest['text'], '最新主控终答')
        self.assertTrue(latest['team_meta']['is_coordinator'])
        with self.assertRaisesRegex(ValueError, '未处于运行态'):
            self.board.mark_session_completed(sid)

    def test_nested_servers_do_not_share_data_and_close_on_exception(self):
        home = Path.home()
        with self.assertRaisesRegex(ValueError, '模拟失败'):
            with ui_audit.IsolatedBoardAuditServer() as other:
                root, process, url = other.root, other.process, other.base_url
                self.assertNotEqual(url, self.board.base_url)
                key = other.seed_scenario('basic')
                cookie = other.fetch_auth_cookie()
                self.assertEqual(ui_audit._http(self.board.base_url + '/api/sessions',
                                               headers={'Cookie': cookie})[0], 401)
                self.assertNotIn(key['team'], self.sessions())
                raise ValueError('模拟失败')
        self.assertEqual(Path.home(), home)
        self.assertFalse(root.exists())
        self.assertEqual(process.poll(), 0)
        with self.assertRaises(OSError):
            ui_audit._http(url)


class CLILifecycleTest(unittest.TestCase):
    def test_serve_sigterm_closes_board_and_removes_temporary_root(self):
        with tempfile.TemporaryDirectory(dir='/tmp') as temp:
            info_path = Path(temp) / 'info.json'
            process = subprocess.Popen(
                [sys.executable, '-B', str(ui_audit.SCRIPT), 'serve', '--scenario', 'basic',
                 '--out-info', str(info_path)], stdout=subprocess.DEVNULL,
            )
            try:
                deadline = time.monotonic() + 10
                while not info_path.exists() and time.monotonic() < deadline and process.poll() is None:
                    time.sleep(0.03)
                self.assertTrue(info_path.exists())
                info = json.loads(info_path.read_text(encoding='utf-8'))
                status, headers, _ = ui_audit._http(info['auth_url'])
                self.assertEqual(status, 302)
                cookie = headers['Set-Cookie'].split(';', 1)[0]
                status, _, data = ui_audit._http(info['base_url'] + '/api/sessions', headers={'Cookie': cookie})
                self.assertEqual(status, 200)
                root = Path(json.loads(data)['sessions'][0]['cwd']).parent
                process.send_signal(signal.SIGTERM)
                self.assertEqual(process.wait(timeout=5), 143)
                self.assertFalse(root.exists())
                with self.assertRaises(OSError):
                    ui_audit._http(info['base_url'])
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=5)


def _recv_exact(sock, count):
    buf = bytearray()
    while len(buf) < count:
        chunk = sock.recv(count - len(buf))
        if not chunk:
            raise EOFError('peer closed early')
        buf.extend(chunk)
    return bytes(buf)


def _ws_handshake_server(sock, *, extra=b''):
    raw = bytearray()
    while b'\r\n\r\n' not in raw:
        chunk = sock.recv(4096)
        if not chunk:
            raise EOFError('handshake truncated')
        raw.extend(chunk)
    key = bytes(raw).split(b'Sec-WebSocket-Key: ', 1)[1].split(b'\r\n', 1)[0]
    accept = base64.b64encode(hashlib.sha1(key + b'258EAFA5-E914-47DA-95CA-C5AB0DC85B11').digest())
    sock.sendall(
        b'HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n'
        b'Sec-WebSocket-Accept: ' + accept + b'\r\n\r\n' + extra
    )


def _ws_server_frame(payload, *, opcode=1, fin=True):
    head = bytearray([(0x80 if fin else 0) | opcode])
    length = len(payload)
    if length < 126:
        head.append(length)
    elif length <= 0xffff:
        head.extend(struct.pack('!BH', 126, length))
    else:
        head.extend(struct.pack('!BQ', 127, length))
    return bytes(head) + payload


def _ws_read_client_frame(sock):
    first, second = _recv_exact(sock, 2)
    masked = bool(second & 0x80)
    length_code = second & 0x7f
    if length_code == 126:
        length = struct.unpack('!H', _recv_exact(sock, 2))[0]
    elif length_code == 127:
        length = struct.unpack('!Q', _recv_exact(sock, 8))[0]
    else:
        length = length_code
    mask = _recv_exact(sock, 4) if masked else b''
    data = _recv_exact(sock, length)
    if masked:
        data = bytes(value ^ mask[index & 3] for index, value in enumerate(data))
    return first, masked, length_code, data


class BrowserAuditTest(unittest.TestCase):
    def test_browser_discovery_prefers_latest_cached_headless_shell(self):
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, {'PLAYWRIGHT_BROWSERS_PATH': '0'}):
            home = Path(temp)
            cache = home / '.cache' / 'ms-playwright'
            for directory, executable in [('chromium-999', 'Chromium'), ('chromium_headless_shell-2', 'chrome-headless-shell'),
                                          ('chromium_headless_shell-10', 'chrome-headless-shell')]:
                path = cache / directory / 'layout' / executable
                path.parent.mkdir(parents=True)
                path.touch(mode=0o700)
            expected = cache / 'chromium_headless_shell-10' / 'layout' / 'chrome-headless-shell'
            self.assertEqual(ui_audit.find_headless_browser(home=home), expected)
            with patch.object(Path, 'is_file', return_value=False), patch.object(ui_audit.shutil, 'which', return_value=None):
                with self.assertRaisesRegex(FileNotFoundError, '未找到独立无头浏览器'):
                    ui_audit.find_headless_browser(home=home)

    def test_websocket_handshake_masks_client_and_supports_fragmentation_and_ping(self):
        client, server = socket.socketpair()
        frames = []
        errors = []

        def peer():
            try:
                server.settimeout(5)
                fragments = b'\x01\x05{"id"' + b'\x89\x01?' + b'\x80\x03:1}'
                _ws_handshake_server(server, extra=fragments)
                frames.append(_ws_read_client_frame(server))
                frames.append(_ws_read_client_frame(server))
            except BaseException as exc:
                errors.append(exc)
            finally:
                server.close()

        thread = threading.Thread(target=peer, daemon=True)
        thread.start()
        try:
            with patch.object(socket, 'create_connection', return_value=client):
                with closing(ui_audit._WebSocket('ws://127.0.0.1:12345/devtools/page/test', timeout=3.0)) as transport:
                    transport.send({'method': 'Runtime.enable'})
                    self.assertEqual(transport.receive(time.monotonic() + 2), {'id': 1})
                    self.assertEqual(transport.socket.gettimeout(), 3.0)
        finally:
            thread.join(timeout=5)
        self.assertEqual(errors, [])
        request, pong = frames
        self.assertEqual((request[0], request[1], request[3]), (0x81, True, b'{"method": "Runtime.enable"}'))
        self.assertEqual((pong[0], pong[1], pong[3]), (0x8a, True, b'?'))

    def test_websocket_extended_126_and_127_payload_frames(self):
        client, server = socket.socketpair()
        medium = {'id': 1, 'blob': 'a' * 300}
        large = {'id': 2, 'blob': 'b' * 70000}
        received = []
        errors = []

        def peer():
            try:
                server.settimeout(5)
                _ws_handshake_server(server)
                for _ in range(2):
                    frame = _ws_read_client_frame(server)
                    received.append(frame)
                    server.sendall(_ws_server_frame(frame[3]))
            except BaseException as exc:
                errors.append(exc)
            finally:
                server.close()

        thread = threading.Thread(target=peer, daemon=True)
        thread.start()
        try:
            with patch.object(socket, 'create_connection', return_value=client):
                with closing(ui_audit._WebSocket('ws://127.0.0.1:12345/devtools/page/large', timeout=5.0)) as transport:
                    transport.send(medium)
                    self.assertEqual(transport.receive(time.monotonic() + 3), medium)
                    transport.send(large)
                    self.assertEqual(transport.receive(time.monotonic() + 3), large)
                    self.assertEqual(transport.socket.gettimeout(), 5.0)
        finally:
            thread.join(timeout=5)
        self.assertEqual(errors, [])
        self.assertEqual((received[0][0], received[0][1], received[0][2]), (0x81, True, 126))
        self.assertEqual(json.loads(received[0][3]), medium)
        self.assertEqual((received[1][0], received[1][1], received[1][2]), (0x81, True, 127))
        self.assertEqual(json.loads(received[1][3]), large)

    def test_websocket_timeout_preserves_partial_frame_and_wait_for_wraps_timeout(self):
        client, server = socket.socketpair()
        part1_sent = threading.Event()
        send_part2 = threading.Event()
        frag1_sent = threading.Event()
        send_frag2 = threading.Event()
        finish_eval_reply = threading.Event()
        errors = []

        def peer():
            try:
                server.settimeout(5)
                _ws_handshake_server(server)
                full = _ws_server_frame(json.dumps({'id': 10, 'ok': True}).encode())
                server.sendall(full[:6])
                part1_sent.set()
                self.assertTrue(send_part2.wait(timeout=5))
                server.sendall(full[6:])

                server.sendall(_ws_server_frame(b'{"id": 11,', opcode=1, fin=False))
                frag1_sent.set()
                self.assertTrue(send_frag2.wait(timeout=5))
                server.sendall(_ws_server_frame(b' "frag": true}', opcode=0, fin=True))

                _, _, _, eval_req_raw = _ws_read_client_frame(server)
                eval_req = json.loads(eval_req_raw)
                eval_reply = _ws_server_frame(json.dumps({'id': eval_req['id'], 'result': {'result': {'value': False}}}).encode())
                server.sendall(eval_reply[:5])
                self.assertTrue(finish_eval_reply.wait(timeout=5))
                server.sendall(eval_reply[5:])

                _, _, _, capture_req_raw = _ws_read_client_frame(server)
                capture_req = json.loads(capture_req_raw)
                server.sendall(_ws_server_frame(json.dumps({'id': capture_req['id'], 'result': {'data': 'ok'}}).encode()))
            except BaseException as exc:
                errors.append(exc)
            finally:
                server.close()

        thread = threading.Thread(target=peer, daemon=True)
        thread.start()
        try:
            with patch.object(socket, 'create_connection', return_value=client):
                with closing(ui_audit._WebSocket('ws://127.0.0.1:12345/devtools/page/partial', timeout=2.5)) as transport:
                    self.assertTrue(part1_sent.wait(timeout=5))
                    with self.assertRaises(TimeoutError):
                        transport.receive(time.monotonic() + 0.05)
                    self.assertEqual(transport.socket.gettimeout(), 2.5)
                    send_part2.set()
                    self.assertEqual(transport.receive(time.monotonic() + 2), {'id': 10, 'ok': True})

                    self.assertTrue(frag1_sent.wait(timeout=5))
                    with self.assertRaises(TimeoutError):
                        transport.receive(time.monotonic() + 0.05)
                    self.assertEqual(transport.socket.gettimeout(), 2.5)
                    send_frag2.set()
                    self.assertEqual(transport.receive(time.monotonic() + 2), {'id': 11, 'frag': True})

                    audit = ui_audit.BrowserAuditor(timeout=0.08)
                    audit.transport = transport
                    audit.cdp = ui_audit._CDP(transport, audit._event)
                    with self.assertRaisesRegex(TimeoutError, '等待目标节点超时'):
                        audit.wait_for('false', '目标节点')
                    self.assertEqual(transport.socket.gettimeout(), 2.5)

                    finish_eval_reply.set()
                    audit.timeout = 2.0
                    self.assertEqual(audit.command('Page.captureScreenshot'), {'data': 'ok'})
        finally:
            thread.join(timeout=5)
        self.assertEqual(errors, [])

    def test_cdp_dispatches_events_before_returning_matching_reply(self):
        class TransportStub:
            response = iter([{'method': 'Runtime.consoleAPICalled', 'params': {'type': 'error'}},
                             {'id': 9, 'result': {'ignored': True}}, {'id': 1, 'result': {'ok': True}}])

            def send(self, value):
                self.sent = value

            def receive(self, _deadline):
                return next(self.response)

        events = []
        stub = TransportStub()
        cdp = ui_audit._CDP(stub, lambda method, params: events.append((method, params)))
        self.assertEqual(cdp.call('Page.navigate', url='http://127.0.0.1:49321/'), {'ok': True})
        self.assertEqual(stub.sent['id'], 1)
        self.assertEqual(events, [('Runtime.consoleAPICalled', {'type': 'error'})])

    def test_error_domains_and_exact_http_allowlist(self):
        audit = ui_audit.BrowserAuditor(allow_http=['/allowed.png'])
        emit = audit._event
        base = 'http://127.0.0.1:49321'
        emit('Network.requestWillBeSent', {'requestId': 'one', 'request': {'url': base + '/allowed.png'}})
        emit('Network.responseReceived', {'requestId': 'one', 'response': {'url': base + '/allowed.png', 'status': 404}})
        emit('Log.entryAdded', {'entry': {'level': 'error', 'source': 'network', 'networkRequestId': 'one',
                                        'text': 'allowed HTTP duplicate'}})
        self.assertTrue(audit.report()['passed'])
        emit('Network.requestWillBeSent', {'requestId': 'two', 'request': {'url': base + '/allowed.png.extra'}})
        emit('Network.loadingFailed', {'requestId': 'two', 'errorText': 'net::ERR_FAILED'})
        emit('Network.responseReceived', {'requestId': 'three', 'response': {'url': base + '/bad', 'status': 401}})
        emit('Runtime.consoleAPICalled', {'type': 'error', 'args': [{'value': 'visible console failure'}]})
        emit('Runtime.exceptionThrown', {'exceptionDetails': {'text': 'uncaught exception'}})
        report = audit.report()
        self.assertFalse(report['passed'])
        self.assertEqual(report['console_errors'], ['visible console failure'])
        self.assertEqual(report['page_errors'], ['uncaught exception'])
        self.assertEqual(report['http_failures'], [
            {'url': base + '/allowed.png.extra', 'error': 'net::ERR_FAILED'}, {'url': base + '/bad', 'status': 401},
        ])

    def test_canceled_loading_failed_and_post_completion_log_correlation(self):
        base = 'http://127.0.0.1:49321'
        audit = ui_audit.BrowserAuditor(allow_http=['/allowed-404.png', '/allowed-fail.js'])
        emit = audit._event

        emit('Network.requestWillBeSent', {'requestId': 'aborted', 'request': {'url': base + '/api/sessions/1/messages'}})
        self.assertIn('aborted', audit.pending_headers)
        emit('Network.loadingFailed', {'requestId': 'aborted', 'errorText': 'net::ERR_ABORTED', 'canceled': True})
        self.assertNotIn('aborted', audit.pending_headers)
        self.assertTrue(audit.report()['passed'])
        self.assertEqual(audit.report()['http_failures'], [])

        emit('Network.requestWillBeSent', {'requestId': 'fin', 'request': {'url': base + '/allowed-404.png'}})
        emit('Network.responseReceived', {'requestId': 'fin', 'response': {'url': base + '/allowed-404.png', 'status': 404}})
        emit('Network.loadingFinished', {'requestId': 'fin'})
        self.assertNotIn('fin', audit.pending_headers)
        emit('Log.entryAdded', {'entry': {'level': 'error', 'source': 'network', 'networkRequestId': 'fin',
                                          'text': 'Failed to load resource: 404'}})

        emit('Network.requestWillBeSent', {'requestId': 'failed', 'request': {'url': base + '/allowed-fail.js'}})
        emit('Network.loadingFailed', {'requestId': 'failed', 'errorText': 'net::ERR_FAILED', 'canceled': False})
        self.assertNotIn('failed', audit.pending_headers)
        emit('Log.entryAdded', {'entry': {'level': 'error', 'source': 'network', 'networkRequestId': 'failed',
                                          'text': 'Failed to load resource: net::ERR_FAILED'}})

        self.assertTrue(audit.report()['passed'])
        self.assertEqual(audit.report()['console_errors'], [])
        self.assertEqual(audit.report()['http_failures'], [])

        emit('Network.requestWillBeSent', {'requestId': 'bad', 'request': {'url': base + '/unexpected-500'}})
        emit('Network.responseReceived', {'requestId': 'bad', 'response': {'url': base + '/unexpected-500', 'status': 500}})
        emit('Network.loadingFinished', {'requestId': 'bad'})
        emit('Log.entryAdded', {'entry': {'level': 'error', 'source': 'network', 'networkRequestId': 'bad',
                                          'text': 'Failed to load resource: 500'}})
        report = audit.report()
        self.assertFalse(report['passed'])
        self.assertEqual(report['console_errors'], ['Failed to load resource: 500'])
        self.assertEqual(report['http_failures'], [{'url': base + '/unexpected-500', 'status': 500}])

    def test_close_sends_pgid_sigterm_after_normal_exit_and_guards_missing_cdp(self):
        class ProcessStub:
            def __init__(self, pid):
                self.pid = pid
                self.waits = 0

            def wait(self, timeout=None):
                self.waits += 1
                return 0

            def poll(self):
                return 0

        class TransportStub:
            def __init__(self):
                self.sent = []
                self.closed = False

            def send(self, payload):
                self.sent.append(payload)

            def close(self):
                self.closed = True

        class CDPStub:
            request_id = 7

        with self.subTest('normal_exit_still_signals_pgid'):
            audit = ui_audit.BrowserAuditor()
            self.assertIsNone(audit.cdp)
            self.assertEqual(audit.viewport, 'default')
            audit.transport = TransportStub()
            audit.cdp = CDPStub()
            audit.process = ProcessStub(42424)
            signals = []

            def fake_killpg(pgid, sig):
                signals.append((pgid, sig))
                if sig == 0:
                    raise ProcessLookupError

            with patch.object(ui_audit.os, 'killpg', side_effect=fake_killpg):
                audit.close()
            self.assertEqual(audit.process, None)
            self.assertEqual(audit.cdp, None)
            self.assertEqual(signals, [(42424, signal.SIGTERM), (42424, 0)])

        with self.subTest('stubborn_helper_escalates_to_sigkill'):
            audit = ui_audit.BrowserAuditor()
            audit.transport = TransportStub()
            audit.cdp = CDPStub()
            audit.process = ProcessStub(42425)
            killed = False
            signals = []

            def fake_killpg(pgid, sig):
                nonlocal killed
                signals.append((pgid, sig))
                if sig == signal.SIGKILL:
                    killed = True
                elif sig == 0 and killed:
                    raise ProcessLookupError

            with patch.object(ui_audit.os, 'killpg', side_effect=fake_killpg):
                audit.close()
            self.assertIn((42425, signal.SIGTERM), signals)
            self.assertIn((42425, signal.SIGKILL), signals)

        with self.subTest('missing_cdp_still_closes_transport_and_pgid'):
            audit = ui_audit.BrowserAuditor()
            transport = TransportStub()
            audit.transport = transport
            audit.process = ProcessStub(42426)
            signals = []

            def fake_killpg(pgid, sig):
                signals.append((pgid, sig))
                raise ProcessLookupError

            with patch.object(ui_audit.os, 'killpg', side_effect=fake_killpg):
                audit.close()
            self.assertTrue(transport.closed)
            self.assertEqual(transport.sent, [])
            self.assertEqual(signals, [(42426, signal.SIGTERM)])

    def test_audit_settles_before_probe_and_passes_viewport_name_on_early_failure(self):
        class BoardStub:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                pass

            def seed_scenario(self, _name):
                return {'team': '00000000-0000-0000-0000-000000000001'}

        calls = []

        class AuditorStub:
            fail_viewport = False

            def __init__(self, *, allow_http=()):
                self.errors = []
                self.screenshots = {}

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                pass

            def set_viewport(self, name):
                calls.append(('set_viewport', name))
                if self.fail_viewport:
                    raise RuntimeError('viewport init failed')

            def navigate(self, _board):
                calls.append(('navigate',))

            def select_session(self, sid):
                calls.append(('select_session', sid))

            def settle(self):
                calls.append(('settle',))

            def evaluate(self, expr):
                calls.append(('evaluate', expr))
                return True

            def capture(self, dest, *, name=None):
                calls.append(('capture', name))
                self.screenshots[name] = str(dest)

            def report(self):
                return {
                    'console_errors': [], 'page_errors': [], 'http_failures': [],
                    'timings': {}, 'screenshots': dict(self.screenshots),
                    'errors': list(self.errors), 'passed': not self.errors,
                }

        with tempfile.TemporaryDirectory() as temp:
            args = ui_audit.argparse.Namespace(
                scenario='basic', out_dir=temp, viewports='desktop', select='team',
                report=None, probe='true', allow_http=[],
            )
            with patch.object(ui_audit, 'IsolatedBoardAuditServer', BoardStub), \
                    patch.object(ui_audit, 'BrowserAuditor', AuditorStub), \
                    patch.object(ui_audit, '_write_json'):
                self.assertEqual(ui_audit._audit(args), 0)
            self.assertEqual(calls, [
                ('set_viewport', 'desktop'), ('navigate',),
                ('select_session', '00000000-0000-0000-0000-000000000001'),
                ('settle',), ('evaluate', 'true'), ('settle',), ('capture', 'desktop'),
            ])

            calls.clear()
            AuditorStub.fail_viewport = True
            captured_report = {}
            with patch.object(ui_audit, 'IsolatedBoardAuditServer', BoardStub), \
                    patch.object(ui_audit, 'BrowserAuditor', AuditorStub), \
                    patch.object(ui_audit, '_write_json', side_effect=lambda _p, v: captured_report.update(v)):
                self.assertEqual(ui_audit._audit(args), 1)
            self.assertEqual(calls, [('set_viewport', 'desktop'), ('capture', 'desktop')])
            self.assertIn('desktop', captured_report['screenshots'])
            self.assertEqual(captured_report['errors'], [{'viewport': 'desktop', 'detail': 'viewport init failed'}])

    def test_png_capture_and_mobile_emulation(self):
        audit = ui_audit.BrowserAuditor()
        png = b'\x89PNG\r\n\x1a\n' + struct.pack('!II', 390, 844)
        with tempfile.TemporaryDirectory() as temp, patch.object(
            audit, 'command', return_value={'data': base64.b64encode(png).decode()},
        ) as command:
            audit.set_viewport('mobile')
            command.assert_any_call('Emulation.setDeviceMetricsOverride', width=390, height=844,
                                    mobile=True, deviceScaleFactor=1, screenWidth=390, screenHeight=844)
            command.assert_any_call('Emulation.setTouchEmulationEnabled', enabled=True)
            output = Path(temp) / 'mobile.png'
            audit.capture(output)
            self.assertEqual(output.read_bytes(), png)
            self.assertEqual(audit.report()['screenshots']['mobile'], str(output.resolve()))


if __name__ == '__main__':
    unittest.main()
