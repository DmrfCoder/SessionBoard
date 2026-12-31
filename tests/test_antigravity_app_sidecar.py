"""Tests for Antigravity Official Sidecar + agentapi App Bridge (dual-channel app/cli)."""
import http.client
import json
import os
from pathlib import Path
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / 'scripts'))

import antigravity_app_sidecar as sidecar_worker
import antigravity_followups as agy_queue
import antigravity_hook_dispatch as agy_dispatch
import antigravity_integration as agy_int
import antigravity_sessions as agy_sessions
import confirmation_gate
import followup_outbox
import project_install
import server
from tatai.core import board as core_board
from tatai.web import handler as web_handler
from tatai.web.handlers import antigravity as antigravity_handlers
import claude_statusline
import antigravity_statusline
import folder_picker
from tatai.core import uploads
from tatai.core import watchers as core_watchers
from tatai.hosts.antigravity import app as antigravity_app
from tatai.hosts.antigravity import state as antigravity_state
from tatai.core import prompts
from tatai import paths
import session_hosts

PLUGIN_SOURCE = REPO_ROOT / 'plugins' / 'session-board-antigravity'
BRIDGE_CLIENT = PLUGIN_SOURCE / 'sidecars' / 'app_bridge' / 'bridge_client.py'
PNG_BYTES = (
    b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01'
    b'\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0'
    b'\x00\x00\x03\x01\x01\x00\xc9\xfe\x92\xef\x00\x00\x00\x00IEND\xaeB`\x82'
)


class DirectBridgeAvailabilityTests(unittest.TestCase):
    def test_explicit_homes_share_a_probe_until_ttl_expires(self):
        with tempfile.TemporaryDirectory() as root:
            home = Path(root)
            gemini_home = home / '.gemini'
            with patch.dict(os.environ, {'TATAI_TEST_GUARD_LOG': ''}), \
                 patch.object(antigravity_app, '_direct_bridge_cache', {}), \
                 patch.object(antigravity_app, '_running_direct_bridge_cache', {}), \
                 patch.object(antigravity_app, 'resolve_direct_agentapi', return_value=['agentapi']), \
                 patch.object(antigravity_app, 'discover_local_hubs', return_value=[{}]) as hubs, \
                 patch.object(antigravity_app.time, 'monotonic', return_value=1.0) as clock:
                self.assertTrue(antigravity_app.direct_bridge_available(gemini_home=gemini_home, home=home))
                self.assertTrue(antigravity_app.direct_bridge_available(gemini_home=str(gemini_home), home=str(home)))
                self.assertEqual(hubs.call_count, 1)
                self.assertTrue(antigravity_app.direct_bridge_available(gemini_home=gemini_home, home=home, require_running=True))
                self.assertTrue(antigravity_app.direct_bridge_available(gemini_home=gemini_home, home=home, require_running=True))
                self.assertEqual(hubs.call_count, 2)
                clock.return_value += antigravity_app._DIRECT_BRIDGE_CACHE_TTL
                self.assertTrue(antigravity_app.direct_bridge_available(gemini_home=gemini_home, home=home))
                self.assertEqual(hubs.call_count, 3)


class AntigravitySidecarPackagingTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def test_package_validates_sidecar_and_ownership_supports_v1_and_v1_1_only(self):
        manifest = project_install.backend_manifest(REPO_ROOT)
        self.assertIn('scripts/antigravity_app_sidecar.py', manifest)

        info = agy_int.package(PLUGIN_SOURCE)
        self.assertEqual(info['version'], '1.2.0')
        self.assertIn('sidecars/app_bridge/sidecar.json', info['files'])
        self.assertIn('sidecars/app_bridge/bridge_client.py', info['files'])
        self.assertTrue(os.access(BRIDGE_CLIENT, os.X_OK))
        self.assertTrue(agy_int._is_our_installed_dir(PLUGIN_SOURCE))

        # Legacy 1.0.0 installed dir (hooks only, no sidecars/) must still pass ownership for smooth upgrade
        legacy = self.root / 'legacy-1.0.0'
        shutil.copytree(PLUGIN_SOURCE, legacy)
        shutil.rmtree(legacy / 'sidecars')
        self.assertTrue(agy_int._is_our_installed_dir(legacy))
        with self.assertRaises(agy_int.AntigravityIntegrationError):
            agy_int.package(legacy)

        # Foreign sidecar entry alongside or replacing app_bridge must be rejected
        foreign_sidecar = self.root / 'foreign-sidecar'
        shutil.copytree(PLUGIN_SOURCE, foreign_sidecar)
        (foreign_sidecar / 'sidecars' / 'evil').mkdir(parents=True)
        (foreign_sidecar / 'sidecars' / 'evil' / 'sidecar.json').write_text(
            json.dumps({'command': '/bin/sh', 'args': ['-c', 'echo evil']}), encoding='utf-8',
        )
        self.assertFalse(agy_int._is_our_installed_dir(foreign_sidecar))
        with self.assertRaises(agy_int.AntigravityIntegrationError):
            agy_int.package(foreign_sidecar)

        # Tampered app_bridge command must be rejected
        tampered = self.root / 'tampered-sidecar'
        shutil.copytree(PLUGIN_SOURCE, tampered)
        (tampered / 'sidecars' / 'app_bridge' / 'sidecar.json').write_text(
            json.dumps({'command': '/usr/bin/python3', 'args': ['-c', 'import os']}), encoding='utf-8',
        )
        self.assertFalse(agy_int._is_our_installed_dir(tampered))
        with self.assertRaises(agy_int.AntigravityIntegrationError):
            agy_int.package(tampered)

    @unittest.skipUnless(os.environ.get('TATAI_REAL_HOST_TESTS') == '1' and shutil.which('agy'),
                         'runs the real agy CLI: opt in with TATAI_REAL_HOST_TESTS=1 outside `make test`')
    def test_official_agy_cli_validates_the_packaged_plugin(self):
        # A real-host contract check (decisions D10): never part of the isolated suite.
        res = subprocess.run(
            ['agy', 'plugin', 'validate', str(PLUGIN_SOURCE), '--json'],
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        parsed = json.loads(res.stdout)
        self.assertEqual(parsed['components']['sidecars'], 1)
        self.assertEqual(parsed['findings'], [])

    def test_bridge_client_hot_reloads_on_release_switch_and_exits_cleanly_on_sigterm(self):
        data = self.root / 'data'
        rel1 = data / 'runtime' / 'releases' / 'rel1'
        rel2 = data / 'runtime' / 'releases' / 'rel2'
        (rel1 / 'scripts').mkdir(parents=True)
        (rel2 / 'scripts').mkdir(parents=True)
        marker = self.root / 'events.log'

        worker_code = (
            'import os, signal, sys, time\n'
            'from pathlib import Path\n'
            f'log = Path({str(marker)!r})\n'
            'tag = sys.argv[0]\n'
            'with log.open("a") as f: f.write("start:" + tag + "\\n")\n'
            'def bye(_s, _f):\n'
            '    with log.open("a") as f: f.write("stop:" + tag + "\\n")\n'
            '    sys.exit(0)\n'
            'signal.signal(signal.SIGTERM, bye)\n'
            'while True: time.sleep(0.05)\n'
        )
        (rel1 / 'scripts' / 'antigravity_app_sidecar.py').write_text(worker_code, encoding='utf-8')
        (rel2 / 'scripts' / 'antigravity_app_sidecar.py').write_text(worker_code, encoding='utf-8')
        (data / 'runtime-location.json').write_text(json.dumps({'root': str(rel1)}), encoding='utf-8')

        env = {**os.environ, 'BOARD_DATA_DIR': str(data), 'PYTHONDONTWRITEBYTECODE': '1'}
        proc = subprocess.Popen([sys.executable, '-B', str(BRIDGE_CLIENT)], env=env)
        try:
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                if marker.is_file() and 'rel1' in marker.read_text(encoding='utf-8'):
                    break
                time.sleep(0.05)
            self.assertIn('rel1', marker.read_text(encoding='utf-8'))

            # Switch runtime-location.json -> bridge_client terminates rel1 and launches rel2
            (data / 'runtime-location.json').write_text(json.dumps({'root': str(rel2)}), encoding='utf-8')
            deadline = time.monotonic() + 6.0
            while time.monotonic() < deadline:
                text = marker.read_text(encoding='utf-8')
                if 'rel2' in text and 'stop:' in text:
                    break
                time.sleep(0.05)
            text = marker.read_text(encoding='utf-8')
            self.assertIn('rel2', text)
            self.assertIn('stop:' + str((rel1 / 'scripts' / 'antigravity_app_sidecar.py').resolve()), text)

            proc.send_signal(signal.SIGTERM)
            rc = proc.wait(timeout=5.0)
            self.assertEqual(rc, 0)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=2.0)


class AntigravityTranscriptResilienceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.transcript = self.root / 'transcript_full.jsonl'

    def write_rows(self, rows):
        self.transcript.write_text(
            ''.join(json.dumps(row, ensure_ascii=False) + '\n' for row in rows),
            encoding='utf-8',
        )

    def test_parses_agentapi_system_message_with_header_and_user_input_envelopes(self):
        env1 = agy_queue.delivery_text('请在工作目录 /Users/demo/repo 下处理以下任务：\n\n分析 App Bridge 协议', 'launch_abcdef1234567890')
        env2 = agy_queue.delivery_text('补充边缘用例测试', 'req_sidecar_002')
        env3 = agy_queue.delivery_text('直接发送的 USER_INPUT 追问', 'req_sidecar_003')

        sys_with_msg_header = (
            'The following is a <SYSTEM_MESSAGE> not actually sent by the user.\n\n'
            '<SYSTEM_MESSAGE>\n'
            f'[Message] timestamp=2026-11-22T03:00:00Z sender=agentapi priority=MESSAGE_PRIORITY_HIGH content={env1}\n'
            '</SYSTEM_MESSAGE>'
        )
        self.write_rows([
            {'step_index': 0, 'source': 'SYSTEM', 'type': 'SYSTEM_MESSAGE',
             'created_at': '2026-11-22T03:00:00Z', 'content': sys_with_msg_header},
            {'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE',
             'created_at': '2026-11-22T03:00:05Z', 'input_tokens': 100, 'output_tokens': 20,
             'content': '已分析完成。'},
            {'step_index': 2, 'source': 'SYSTEM', 'type': 'USER_INPUT',
             'created_at': '2026-11-22T03:01:00Z', 'content': f'<USER_REQUEST>\n{env2}\n</USER_REQUEST>'},
            {'step_index': 3, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE',
             'created_at': '2026-11-22T03:01:05Z', 'input_tokens': 200, 'output_tokens': 40,
             'content': '已补充边缘用例。'},
            {'step_index': 4, 'source': 'AGENT', 'type': 'USER_INPUT',
             'created_at': '2026-11-22T03:02:00Z',
             'content': f'[Message] timestamp=2026-11-22T03:02:00Z sender=sidecar content={env3}'},
            {'step_index': 5, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE',
             'created_at': '2026-11-22T03:02:05Z', 'input_tokens': 300, 'cache_read_tokens': 50, 'output_tokens': 60,
             'content': '已处理第三轮。'},
        ])

        # Board-created agentapi new-conversation session must NEVER be classified as a subagent
        self.assertFalse(agy_sessions.is_subagent_transcript(self.transcript))
        # Clean title strips workspace wrapper & board envelope
        self.assertEqual(agy_sessions.first_title(self.transcript), '分析 App Bridge 协议')
        self.assertEqual(agy_sessions.first_board_request_id(self.transcript), 'launch_abcdef1234567890')

        # receipt_matches works across both SYSTEM_MESSAGE (with [Message] header) and USER_INPUT
        self.assertTrue(agy_sessions.receipt_matches(self.transcript, 'launch_abcdef1234567890'))
        self.assertTrue(agy_sessions.receipt_matches(self.transcript, 'req_sidecar_002'))
        self.assertTrue(agy_sessions.receipt_matches(self.transcript, 'req_sidecar_003'))
        self.assertFalse(agy_sessions.receipt_matches(self.transcript, 'req_missing_999'))

        msgs, _ = agy_sessions.read_messages(self.transcript)
        self.assertEqual([m['role'] for m in msgs], ['user', 'assistant', 'user', 'assistant', 'user', 'assistant'])
        self.assertTrue(msgs[0]['board'])
        self.assertEqual(msgs[0]['request_id'], 'launch_abcdef1234567890')
        self.assertTrue(msgs[2]['board'])
        self.assertEqual(msgs[2]['text'], '补充边缘用例测试')
        self.assertEqual(msgs[2]['request_id'], 'req_sidecar_002')
        self.assertTrue(msgs[4]['board'])
        self.assertEqual(msgs[4]['text'], '直接发送的 USER_INPUT 追问')
        self.assertEqual(msgs[4]['request_id'], 'req_sidecar_003')

        # turn_stats resets on board USER_INPUT step and counts only the latest turn
        self.assertEqual(agy_sessions.turn_stats(self.transcript), {'last_turn_tokens': 410})

        # Real subagent step_index=0 (non-board SYSTEM prompt) is still detected as subagent
        sub = self.root / 'subagent.jsonl'
        sub.write_text(json.dumps({
            'step_index': 0, 'source': 'SYSTEM', 'type': 'SYSTEM_MESSAGE',
            'content': '<SYSTEM_MESSAGE>\n[Message] content=You are a subagent.\n</SYSTEM_MESSAGE>',
        }) + '\n', encoding='utf-8')
        self.assertTrue(agy_sessions.is_subagent_transcript(sub))


class AntigravityAppSidecarHttpTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.data = self.root / 'data'
        self.data.mkdir()
        self.gemini = self.root / 'gemini'
        self.gemini.mkdir()
        self.workspace = self.root / 'proj'
        self.workspace.mkdir()
        self.native = 'a1b2c3d4-e5f6-4789-89ab-cdef01234567'

        patches = [
            patch.object(paths, 'DATA_DIR', self.data),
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
            patch.object(agy_sessions, 'GEMINI_HOME', self.gemini),
            patch.object(folder_picker, 'HOME', self.root),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        with agy_sessions._lock:
            agy_sessions._paths.clear()
        self.addCleanup(lambda: agy_sessions._paths.clear())

        self.board = core_board.Board(('127.0.0.1', 0), web_handler.Handler)
        self.port = self.board.server_address[1]
        self.origin = f'http://127.0.0.1:{self.port}'
        (self.data / 'token').write_text(self.board.token, encoding='utf-8')
        p_port = patch.object(paths, 'PORT', self.port)
        p_port.start()
        self.addCleanup(p_port.stop)
        self.thread = threading.Thread(target=self.board.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True)
        self.thread.start()
        self.addCleanup(self.board.server_close)
        self.addCleanup(self.board.shutdown)

    def hook(self, event_name, **extra):
        payload = {
            'hookEventName': event_name,
            'conversationId': self.native,
            'workspacePaths': [str(self.workspace)],
            'cwd': str(self.workspace),
            'modelName': 'gemini-4-pro',
            'lastUserInput': '<USER_REQUEST>\n实现 Sidecar 桥接\n</USER_REQUEST>',
            **extra,
        }
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
        try:
            conn.request('POST', '/internal/antigravity-hooks', json.dumps(payload).encode(),
                         {'Content-Type': 'application/json', 'X-Board-Token': self.board.token})
            resp = conn.getresponse()
            body = json.loads(resp.read())
            self.assertEqual(resp.status, 200, body)
            return body
        finally:
            conn.close()

    def poll_wait(self, ticket_id):
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
        try:
            conn.request('POST', '/internal/antigravity-hooks/wait', json.dumps({'ticket': ticket_id}).encode(),
                         {'Content-Type': 'application/json', 'X-Board-Token': self.board.token})
            resp = conn.getresponse()
            return json.loads(resp.read())
        finally:
            conn.close()

    def sidecar_post(self, path, payload):
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
        try:
            conn.request('POST', path, json.dumps(payload).encode(),
                         {'Content-Type': 'application/json', 'X-Board-Token': self.board.token})
            resp = conn.getresponse()
            raw = resp.read()
            return resp.status, (json.loads(raw) if raw.startswith(b'{') else raw)
        finally:
            conn.close()

    def browser(self, method, path, body=None, *, content_type='application/json'):
        headers = {'Host': f'127.0.0.1:{self.port}', 'User-Agent': 'Mozilla/5.0 TestBrowser'}
        if method in {'POST', 'PUT'}:
            headers['Origin'] = self.origin
            headers['Content-Type'] = content_type
        raw = (body if isinstance(body, (bytes, bytearray))
               else json.dumps(body).encode() if body is not None else None)
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=10)
        try:
            conn.request(method, path, body=raw, headers=headers)
            resp = conn.getresponse()
            data = resp.read()
            return resp.status, (json.loads(data) if data.startswith(b'{') else data)
        finally:
            conn.close()

    def _make_fake_agentapi(self, name, body):
        script = self.root / name
        script.write_text('#!/usr/bin/env python3\n' + body, encoding='utf-8')
        os.chmod(script, 0o755)
        return script

    def _write_transcript(self, native_id, rows):
        logs = self.gemini / 'antigravity' / 'brain' / native_id / '.system_generated' / 'logs'
        logs.mkdir(parents=True, exist_ok=True)
        path = logs / 'transcript_full.jsonl'
        path.write_text(''.join(json.dumps(r, ensure_ascii=False) + '\n' for r in rows), encoding='utf-8')
        return path

    def test_transport_mode_defaults_to_app_persists_switches_and_reads_config_readonly(self):
        transport_file = self.data / 'antigravity-transport.json'
        self.assertFalse(transport_file.exists())

        status, body = self.browser('GET', '/api/antigravity-transport')
        self.assertEqual(status, 200)
        self.assertEqual(body['mode'], 'app')
        self.assertEqual(body['antigravity']['transport_mode'], 'app')
        self.assertEqual(body['antigravity']['transport'], 'app+hooks')
        self.assertFalse(body['antigravity']['sidecar_connected'])
        self.assertFalse(transport_file.exists(), 'read must never write antigravity-transport.json')

        # Read-only sidecar_configured reflects ~/.gemini/config/config.json without writing it
        cfg_dir = self.gemini / 'config'
        cfg_dir.mkdir(parents=True)
        cfg_path = cfg_dir / 'config.json'
        cfg_path.write_text(json.dumps({'sidecars': {'session-board-antigravity/app_bridge': {'schemaVersion': 1}}}), encoding='utf-8')
        self.assertTrue(antigravity_state._antigravity_sidecar_configured(gemini_home=self.gemini))
        cfg_path.write_text(json.dumps({'sidecars': {}}), encoding='utf-8')
        self.assertFalse(antigravity_state._antigravity_sidecar_configured(gemini_home=self.gemini))

        # Invalid mode rejected with 400
        bad_status, _ = self.browser('POST', '/api/antigravity-transport', {'mode': 'bogus'})
        self.assertEqual(bad_status, 400)

        # Switch to cli and back to app, verifying event_seq bumps for SSE
        seq_before = self.board.event_seq
        st, sw = self.browser('POST', '/api/antigravity-transport', {'mode': 'cli'})
        self.assertEqual(st, 200)
        self.assertEqual(sw['mode'], 'cli')
        self.assertEqual(sw['antigravity']['transport'], 'cli+hooks')
        self.assertGreater(self.board.event_seq, seq_before)
        self.assertEqual(antigravity_state.get_antigravity_transport_mode(self.data), 'cli')

        st2, sw2 = self.browser('POST', '/api/antigravity-transport', {'mode': 'app'})
        self.assertEqual(st2, 200)
        self.assertEqual(sw2['mode'], 'app')
        self.assertEqual(sw2['antigravity']['transport'], 'app+hooks')

    def test_poll_capability_validation_and_runtime_complete_latch(self):
        queue = antigravity_state.antigravity_sidecar(self.board)
        for raw_support, raw_port, expected_support, expected_port in (
            (None, None, False, None), ('true', '123', False, None),
            (1, True, False, None), (True, 123, True, 123), (True, 65536, True, None),
        ):
            payload = {'worker_id': 'probe', 'wait_seconds': 0}
            if raw_support is not None:
                payload['supports_send_model'] = raw_support
            if raw_port is not None:
                payload['hub_port'] = raw_port
            status, _ = self.sidecar_post('/internal/antigravity-sidecar/poll', payload)
            self.assertEqual(status, 200)
            self.assertEqual(queue.supports_send_model(), expected_support)
            self.assertEqual(queue.sidecar_hub_port(), expected_port)
        job = queue.enqueue('send_message', model='gemini')
        self.sidecar_post('/internal/antigravity-sidecar/poll', {
            'worker_id': 'probe', 'supports_send_model': True, 'wait_seconds': 0})
        status, _ = self.sidecar_post('/internal/antigravity-sidecar/complete', {
            'job_id': job['job_id'], 'ok': False, 'unsupported_send_model': True})
        self.assertEqual(status, 200)
        self.assertTrue(queue.results[job['job_id']]['unsupported_send_model'])
        self.sidecar_post('/internal/antigravity-sidecar/poll', {
            'worker_id': 'probe', 'supports_send_model': True, 'wait_seconds': 0})
        self.assertFalse(queue.supports_send_model())
        self.assertFalse(antigravity_state.antigravity_status(self.board)['sidecar_send_model'])
        from tatai.hosts.antigravity.adapter import AntigravityAdapter
        self.assertFalse(AntigravityAdapter().hook_status(
            board=self.board, home=self.root, data_dir=self.data)['sidecar_send_model'])

    def test_agentapi_model_override_reports_unsupported_flags_in_chinese(self):
        job = {'job_id': 'j_model', 'kind': 'send_message', 'native_session_id': self.native,
               'prompt': '核验工作区', 'model': 'gemini-4-neon-medium'}
        for stdout, stderr in (
            ('', 'Error: unknown flag: --as-user'),
            ('error: unrecognized arguments: --model=gemini-4-neon-medium', ''),
            ('', 'flag provided but not defined: -as-user'),
            ('', '--as-user can only be used by a sidecar'),
        ):
            with self.subTest(stdout=stdout, stderr=stderr):
                result = sidecar_worker.execute_job(job, ['agentapi'], True, run=(
                    lambda cmd, **_: subprocess.CompletedProcess(cmd, 2, stdout, stderr)
                ))
                self.assertFalse(result['ok'])
                self.assertTrue(result['unsupported_send_model'])
                self.assertEqual(result['returncode'], 2)
                self.assertIn('请升级 Antigravity 桌面端', result['stderr'])
                self.assertIn('省略派单中的 effort', result['stderr'])
                self.assertIn('改用命令行通道', result['stderr'])
        unrelated = 'error: model not found'
        result = sidecar_worker.execute_job(job, ['agentapi'], True, run=(
            lambda cmd, **_: subprocess.CompletedProcess(cmd, 2, '', unrelated)
        ))
        self.assertEqual(result['stderr'], unrelated)

    def test_sidecar_worker_with_exe_and_path_forms_hyphen_prompt_and_error_log(self):
        # 1) ANTIGRAVITY_AGENTAPI_EXE form + hyphen-prefixed prompt in execute_job
        calls_file = self.root / 'calls.jsonl'
        fake_exe = self._make_fake_agentapi('fake-agy-exe', f'''
import json, sys
from pathlib import Path
with Path({str(calls_file)!r}).open('a') as f:
    f.write(json.dumps(sys.argv[1:]) + '\\n')
if len(sys.argv) >= 3 and sys.argv[1] == 'agentapi' and sys.argv[2] == 'new-conversation':
    print(json.dumps({{"conversationId": "11111111-2222-4333-8444-555555555555"}}))
    sys.exit(0)
if len(sys.argv) >= 3 and sys.argv[1] == 'agentapi' and sys.argv[2] == 'send-message':
    if 'FAIL_NOW' in sys.argv[-1]:
        sys.stderr.write('simulated agentapi failure\\n')
        sys.exit(2)
    print('sent ok')
    sys.exit(0)
sys.exit(1)
''')
        cmd, has = sidecar_worker.resolve_agentapi({'ANTIGRAVITY_AGENTAPI_EXE': str(fake_exe)})
        self.assertTrue(has)
        self.assertEqual(cmd, [str(fake_exe), 'agentapi'])

        res_dash = sidecar_worker.execute_job(
            {'job_id': 'j1', 'kind': 'send_message', 'native_session_id': self.native, 'prompt': '--flag-like prompt'},
            cmd, has,
        )
        self.assertTrue(res_dash['ok'])
        recorded = [json.loads(line) for line in calls_file.read_text(encoding='utf-8').splitlines()]
        self.assertEqual(recorded[-1], ['agentapi', 'send-message', self.native, ' --flag-like prompt'])

        # 2) PATH form (`agentapi` executable on PATH) running live against loopback Board
        bin_dir = self.root / 'bin'
        bin_dir.mkdir()
        path_agentapi = self._make_fake_agentapi('bin/agentapi', f'''
import json, sys
from pathlib import Path
with Path({str(calls_file)!r}).open('a') as f:
    f.write(json.dumps(['PATH_AGENTAPI'] + sys.argv[1:]) + '\\n')
if sys.argv[1] == 'new-conversation':
    print('Created conversation 22222222-3333-4444-8555-666666666666 successfully')
    sys.exit(0)
if sys.argv[1] == 'send-message':
    if 'FAIL_NOW' in sys.argv[-1]:
        sys.stderr.write('path agentapi boom\\n')
        sys.exit(3)
    print('ok')
    sys.exit(0)
sys.exit(1)
''')
        self.assertTrue(os.access(path_agentapi, os.X_OK))
        env_path = {'PATH': str(bin_dir) + os.pathsep + os.environ.get('PATH', '')}
        p_cmd, p_has = sidecar_worker.resolve_agentapi(env_path)
        self.assertTrue(p_has)
        self.assertEqual(p_cmd, [str(path_agentapi)])

        stop = threading.Event()
        worker_thread = threading.Thread(
            target=sidecar_worker.run_worker,
            kwargs={
                'data_dir': self.data, 'port': self.port, 'env': env_path,
                'stop_event': stop, 'ensure_fn': lambda **kw: False,
                'poll_wait_seconds': 0.3, 'retry_sleep': 0.05,
            },
            daemon=True,
        )
        worker_thread.start()
        try:
            # Wait for Sidecar connection to appear in status
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and not antigravity_state.antigravity_sidecar(self.board).is_connected():
                time.sleep(0.02)
            self.assertTrue(antigravity_state.antigravity_sidecar(self.board).is_connected())

            # Create new session via POST /api/threads in app mode -> binds UUID from stdout
            st, created = self.browser('POST', '/api/threads', {
                'host': 'antigravity', 'projectId': str(self.workspace), 'prompt': '用 Sidecar 新建会话',
            })
            self.assertEqual(st, 201, created)
            self.assertFalse(created['pending'])
            self.assertEqual(created['hostId'], 'antigravity')
            new_sid = created['threadId']
            self.assertEqual(self.board.sessions[new_sid]['native_session_id'], '22222222-3333-4444-8555-666666666666')
            self.assertEqual(self.board.sessions[new_sid]['cwd'], str(self.workspace.resolve()))

            # Settle new session via Stop hook, then send a failing follow-up -> logs to antigravity-sidecar.log
            self.hook('Stop', conversationId='22222222-3333-4444-8555-666666666666', fullyIdle=True)
            st_f, _ = self.browser('POST', f'/api/sessions/{new_sid}/followup', {
                'prompt': '触发失败 FAIL_NOW', 'client_request_id': 'req_fail_log_1',
            })
            self.assertEqual(st_f, 202)
            deadline = time.monotonic() + 3.0
            fstate = None
            while time.monotonic() < deadline:
                _, body = self.browser('GET', f'/api/sessions/{new_sid}/followup')
                if (body.get('followup') or {}).get('status') == 'failed':
                    fstate = body['followup']
                    break
                time.sleep(0.03)
            self.assertIsNotNone(fstate)
            self.assertIn('path agentapi boom', fstate['error'])
            log_file = self.data / 'antigravity-sidecar.log'
            self.assertTrue(log_file.is_file())
            self.assertIn('path agentapi boom', log_file.read_text(encoding='utf-8'))
        finally:
            stop.set()
            worker_thread.join(timeout=3.0)

    def test_app_mode_followup_idle_busy_cancel_timeout_retry_and_outbox_reconcile(self):
        tpath = self._write_transcript(self.native, [
            {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT',
             'created_at': '2026-11-22T01:00:00Z', 'content': '<USER_REQUEST>\n初始任务\n</USER_REQUEST>'},
            {'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE',
             'created_at': '2026-11-22T01:00:05Z', 'content': '初始回复'},
        ])
        sid = self.hook('PreInvocation', invocationNum=1, transcriptPath=str(tpath))['session_id']
        self.hook('Stop', executionNum=1, fullyIdle=True, transcriptPath=str(tpath))

        # 1) Unclaimed timeout while Sidecar is offline -> status failed (no delivery_uncertain), retryable!
        st, res = self.browser('POST', f'/api/sessions/{sid}/followup', {
            'prompt': '离线时发的追问',
            'model': 'gemini-4-neon-xhigh',  # ignored gracefully in app mode
            'effort': 'xhigh',
            'client_request_id': 'req_offline_01',
        })
        self.assertEqual((st, res['queued']), (202, False))
        _, f_wait = self.browser('GET', f'/api/sessions/{sid}/followup')
        self.assertEqual(f_wait['followup']['status'], 'waiting_relay')
        self.assertEqual(f_wait['outbox'][0]['state'], 'queued')

        # Deterministically expire after SIDE_CAR_CLAIM_TIMEOUT
        expired = antigravity_app.expire_stale_sidecar_jobs(self.board, now=time.time() + antigravity_app.SIDE_CAR_CLAIM_TIMEOUT + 1.0)
        self.assertEqual(expired, 1)
        _, f_fail = self.browser('GET', f'/api/sessions/{sid}/followup')
        self.assertEqual(f_fail['followup']['status'], 'failed')
        self.assertNotIn('delivery_uncertain', f_fail['followup'])
        self.assertIn('SessionBoard App Bridge', f_fail['followup']['error'])
        self.assertEqual(f_fail['outbox'][0]['state'], 'failed')

        # 2) Sidecar connects; retry with fresh request_id & retry_of -> immediate delivery -> Stop -> outbox auto-lands
        polled = []

        def poll_once():
            polled.append(self.sidecar_post('/internal/antigravity-sidecar/poll', {
                'worker_id': 'w1', 'pid': 1001, 'has_agentapi': True, 'wait_seconds': 2.0,
            }))

        t_poll = threading.Thread(target=poll_once, daemon=True)
        t_poll.start()
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and not antigravity_state.antigravity_sidecar(self.board).is_connected():
            time.sleep(0.02)

        st_r, res_r = self.browser('POST', f'/api/sessions/{sid}/followup', {
            'prompt': '离线时发的追问',
            'client_request_id': 'req_online_02',
            'retry_of': 'req_offline_01',
        })
        self.assertEqual((st_r, res_r['queued']), (202, False))
        t_poll.join(timeout=3.0)
        self.assertEqual(polled[0][0], 200)
        job = polled[0][1]['job']
        self.assertEqual(job['kind'], 'send_message')
        self.assertEqual(job['native_session_id'], self.native)
        self.assertIn('req_online_02', job['prompt'])

        # Sidecar reports completion of send-message -> session & followup become running
        c_st, _ = self.sidecar_post('/internal/antigravity-sidecar/complete', {
            'job_id': job['job_id'], 'ok': True, 'returncode': 0, 'stdout': 'ok', 'stderr': '',
        })
        self.assertEqual(c_st, 200)
        self.assertEqual(self.board.sessions[sid]['status'], 'running')
        _, f_run = self.browser('GET', f'/api/sessions/{sid}/followup')
        self.assertEqual(f_run['followup']['status'], 'running')
        self.assertEqual(f_run['outbox'][0]['requestId'], 'req_online_02')
        self.assertEqual(f_run['outbox'][0]['state'], 'delivered')

        # 3) While an App-sidecar turn is running, a follow-up queues cleanly and can be deleted by request_id without touching the running turn
        st_q1, res_q1 = self.browser('POST', f'/api/sessions/{sid}/followup', {
            'prompt': '要取消的排队追问', 'client_request_id': 'req_busy_cancel_1',
        })
        self.assertEqual((st_q1, res_q1.get('queued')), (202, True))
        self.assertEqual([q['request_id'] for q in res_q1.get('queued_messages', [])], ['req_busy_cancel_1'])
        st_q1_del, res_q1_del = self.browser('POST', f'/api/sessions/{sid}/followup', {
            'cancel': True, 'request_id': 'req_busy_cancel_1',
        })
        self.assertEqual(st_q1_del, 200)
        self.assertEqual(res_q1_del.get('queued_messages'), [])
        self.assertEqual(res_q1_del['followup']['status'], 'running')

        # Write transcript lines for req_online_02 and fire Stop -> completes & reconciles outbox!
        self._write_transcript(self.native, [
            {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT',
             'created_at': '2026-11-22T01:00:00Z', 'content': '<USER_REQUEST>\n初始任务\n</USER_REQUEST>'},
            {'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE',
             'created_at': '2026-11-22T01:00:05Z', 'content': '初始回复'},
            {'step_index': 2, 'source': 'SYSTEM', 'type': 'SYSTEM_MESSAGE',
             'created_at': '2026-11-22T01:01:00Z',
             'content': '<SYSTEM_MESSAGE>\n[Message] timestamp=2026-11-22T01:01:00Z content=' + job['prompt'] + '\n</SYSTEM_MESSAGE>'},
            {'step_index': 3, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE',
             'created_at': '2026-11-22T01:01:05Z', 'content': '已按原会话完成追问。'},
        ])
        self.hook('Stop', executionNum=2, fullyIdle=True, transcriptPath=str(tpath))
        _, f_done = self.browser('GET', f'/api/sessions/{sid}/followup')
        self.assertEqual(f_done['followup']['status'], 'completed')
        _, msgs = self.browser('GET', f'/api/sessions/{sid}/messages')
        self.assertEqual(msgs['messages'][2]['text'], '离线时发的追问')
        self.assertEqual(msgs['messages'][2]['request_id'], 'req_online_02')
        _, f_after_land = self.browser('GET', f'/api/sessions/{sid}/followup')
        self.assertEqual(f_after_land['outbox'], [])

        # Now start a native Desktop turn (busy), queue a follow-up, cancel it, then queue another & auto-dispatch on Stop
        self.hook('PreInvocation', invocationNum=3, transcriptPath=str(tpath))
        st_b1, res_b1 = self.browser('POST', f'/api/sessions/{sid}/followup', {
            'prompt': '排队后取消', 'client_request_id': 'req_queue_cancel_01',
        })
        self.assertEqual((st_b1, res_b1['queued']), (202, True))
        _, fb1 = self.browser('GET', f'/api/sessions/{sid}/followup')
        self.assertEqual(fb1['followup']['status'], 'waiting_session')
        self.assertIn('原会话继续', fb1['followup']['notice'])

        st_c, res_c = self.browser('POST', f'/api/sessions/{sid}/followup', {'cancel': True})
        self.assertEqual((st_c, res_c['canceled']), (200, 'req_queue_cancel_01'))

        st_b2, res_b2 = self.browser('POST', f'/api/sessions/{sid}/followup', {
            'prompt': '本轮结束自动投递', 'client_request_id': 'req_queue_auto_02',
        })
        self.assertEqual((st_b2, res_b2['queued']), (202, True))

        polled2 = []
        t_poll2 = threading.Thread(
            target=lambda: polled2.append(self.sidecar_post('/internal/antigravity-sidecar/poll', {
                'worker_id': 'w1', 'pid': 1001, 'has_agentapi': True, 'wait_seconds': 2.0,
            })),
            daemon=True,
        )
        t_poll2.start()
        self.hook('Stop', executionNum=3, fullyIdle=True, transcriptPath=str(tpath))
        t_poll2.join(timeout=3.0)
        self.assertEqual(polled2[0][0], 200)
        job2 = polled2[0][1]['job']
        self.assertIsNotNone(job2)
        self.assertIn('req_queue_auto_02', job2['prompt'])
        self.sidecar_post('/internal/antigravity-sidecar/complete', {
            'job_id': job2['job_id'], 'ok': True, 'returncode': 0, 'stdout': 'ok', 'stderr': '',
        })
        self.hook('Stop', executionNum=4, fullyIdle=True, transcriptPath=str(tpath))
        _, f_done2 = self.browser('GET', f'/api/sessions/{sid}/followup')
        self.assertEqual(f_done2['followup']['status'], 'completed')

    def test_app_mode_confirmation_gate_and_ask_question_and_hook_launch_correlation(self):
        tpath = self._write_transcript(self.native, [
            {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT',
             'created_at': '2026-11-22T01:00:00Z', 'content': '<USER_REQUEST>\n原会话任务\n</USER_REQUEST>'},
        ])
        sid = self.hook('PreInvocation', invocationNum=1, transcriptPath=str(tpath))['session_id']
        self.hook('Stop', executionNum=1, fullyIdle=True, transcriptPath=str(tpath))

        # Enable confirmation gate
        self.browser('PUT', f'/api/sessions/{sid}/confirmation', {'enabled': True})

        # Send follow-up in app mode -> restating stage
        st, _ = self.browser('POST', f'/api/sessions/{sid}/followup', {
            'prompt': '重构鉴权逻辑', 'client_request_id': 'req_app_confirm_1',
        })
        self.assertEqual(st, 202)
        _, polled = self.sidecar_post('/internal/antigravity-sidecar/poll', {
            'worker_id': 'w1', 'pid': 1001, 'has_agentapi': True, 'wait_seconds': 0.5,
        })
        job_restate = polled['job']
        self.assertIn('<待确认的用户需求>', job_restate['prompt'])
        self.sidecar_post('/internal/antigravity-sidecar/complete', {
            'job_id': job_restate['job_id'], 'ok': True, 'returncode': 0, 'stdout': 'ok', 'stderr': '',
        })

        # PreToolUse during restating in app_sidecar mode must deny tool calls!
        blocked = self.hook('PreToolUse', toolCall={'name': 'edit_file', 'args': {'Path': 'auth.py'}})
        self.assertEqual(blocked['output']['decision'], 'deny')

        # Restatement finishes -> Stop hook reads assistant restatement and marks awaiting confirmation
        self._write_transcript(self.native, [
            {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT',
             'created_at': '2026-11-22T01:00:00Z', 'content': '<USER_REQUEST>\n原会话任务\n</USER_REQUEST>'},
            {'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE',
             'created_at': '2026-11-22T01:00:08Z', 'content': '我将按 3 个步骤重构鉴权逻辑，请确认。'},
        ])
        self.hook('Stop', executionNum=2, fullyIdle=True, transcriptPath=str(tpath))
        _, f_await = self.browser('GET', f'/api/sessions/{sid}/followup')
        self.assertEqual(f_await['followup']['status'], 'completed')
        self.assertTrue(f_await['followup']['confirmation_pending'])
        pending = confirmation_gate.pending_board_request(sid)
        self.assertEqual(pending['phase'], 'awaiting')
        self.assertIn('重构鉴权逻辑', pending['summary'])

        # Confirm -> dispatches Sidecar send_message (NOT agy CLI!) in executing stage
        st_conf, _ = self.browser('POST', f'/api/sessions/{sid}/confirmation/resolve', {'decision': 'confirm'})
        self.assertEqual(st_conf, 202)
        _, polled_exec = self.sidecar_post('/internal/antigravity-sidecar/poll', {
            'worker_id': 'w1', 'pid': 1001, 'has_agentapi': True, 'wait_seconds': 0.5,
        })
        job_exec = polled_exec['job']
        self.assertNotIn('<待确认的用户需求>', job_exec['prompt'])
        self.assertIn('重构鉴权逻辑', job_exec['prompt'])
        self.sidecar_post('/internal/antigravity-sidecar/complete', {
            'job_id': job_exec['job_id'], 'ok': True, 'returncode': 0, 'stdout': 'ok', 'stderr': '',
        })

        # During executing stage in app_sidecar mode: normal tools allowed, ask_question opens board question card!
        allowed = self.hook('PreToolUse', toolCall={'name': 'edit_file', 'args': {'Path': 'auth.py'}})
        self.assertEqual(allowed['output'], {'decision': 'allow'})

        q_hook = self.hook('PreToolUse', toolCall={
            'name': 'ask_question',
            'args': {'questions': [{'question': '选择认证方式？', 'options': ['JWT', 'Session']}]},
        })
        self.assertIsNone(q_hook['output'])
        q_ticket = q_hook['wait']['ticket']
        _, q_list = self.browser('GET', f'/api/sessions/{sid}/questions')
        self.assertEqual(len(q_list['pending']), 1)

        st_ans, _ = self.browser('POST', f'/api/sessions/{sid}/questions', {
            'question_id': q_ticket, 'turn_id': q_ticket, 'answers': {'q0': 'JWT'},
        })
        self.assertEqual(st_ans, 200)
        q_done = self.poll_wait(q_ticket)
        self.assertTrue(q_done['done'])
        self.assertEqual(q_done['output']['decision'], 'deny')
        self.assertIn('JWT', q_done['output']['reason'])

        # Execution Stop completes & clears confirmation gate
        self.hook('Stop', executionNum=3, fullyIdle=True, transcriptPath=str(tpath))
        self.assertIsNone(confirmation_gate.pending_board_request(sid))
        _, f_exec_done = self.browser('GET', f'/api/sessions/{sid}/followup')
        self.assertEqual(f_exec_done['followup']['status'], 'completed')

        # New session without UUID in agentapi stdout -> correlates via SessionStart/PreInvocation hook!
        draft_id = '99999999-8888-4777-8666-555555555555'
        up_st, up = self.browser('POST', f'/api/drafts/{draft_id}/uploads', PNG_BYTES, content_type='image/png')
        self.assertEqual(up_st, 201)

        def sidecar_new_without_uuid():
            _, p = self.sidecar_post('/internal/antigravity-sidecar/poll', {
                'worker_id': 'w1', 'pid': 1001, 'has_agentapi': True, 'wait_seconds': 3.0,
            })
            j = p['job']
            self.sidecar_post('/internal/antigravity-sidecar/complete', {
                'job_id': j['job_id'], 'ok': True, 'returncode': 0, 'stdout': 'started', 'stderr': '', 'conversation_id': None,
            })
            # Simulate Antigravity Desktop App firing SessionStart with the board prompt containing launch_req_id
            self.hook(
                'SessionStart',
                conversationId='33333333-4444-4555-8666-777777777777',
                cwd='',
                workspacePaths=[],
                lastUserInput=j['prompt'],
            )

        t_new = threading.Thread(target=sidecar_new_without_uuid, daemon=True)
        t_new.start()
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and not antigravity_state.antigravity_sidecar(self.board).is_connected():
            time.sleep(0.02)

        st_new, created = self.browser('POST', '/api/threads', {
            'host': 'antigravity', 'projectId': str(self.workspace), 'prompt': '带图的新会话',
            'draftId': draft_id, 'image_ids': [up['image_id']],
        })
        t_new.join(timeout=3.0)
        self.assertEqual(st_new, 201, created)
        launch_id = created['launchId']
        _, info = self.browser('GET', f'/api/antigravity-launch/{launch_id}')
        bound_sid = info['threadId']
        self.assertIsNotNone(bound_sid)
        self.assertEqual(self.board.sessions[bound_sid]['cwd'], str(self.workspace.resolve()))
        self.assertEqual(self.board.sessions[bound_sid]['title'], '带图的新会话')

        # Uploaded image read_file auto-approves on the newly created App session
        upload_path = str(self.data / 'uploads' / launch_id / up['image_id'])
        auto_read = self.hook(
            'PreToolUse',
            conversationId='33333333-4444-4555-8666-777777777777',
            toolCall={'name': 'read_file', 'args': {'Path': upload_path}},
        )
        self.assertEqual(auto_read['output'], {'decision': 'auto_approve'})

    def test_new_session_returns_503_when_sidecar_unconnected(self):
        with patch.object(antigravity_handlers, 'SIDECAR_NEW_TIMEOUT', 0.15):
            st, err = self.browser('POST', '/api/threads', {
                'host': 'antigravity', 'chat': True, 'prompt': '桥接未连接时新建',
            })
        self.assertEqual(st, 503)
        self.assertIn('SessionBoard App Bridge', err['error'])

    def test_app_mode_stop_and_missed_stop_sync_fallback(self):
        tpath = self._write_transcript(self.native, [
            {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT',
             'created_at': '2026-11-22T01:00:00Z', 'content': '<USER_REQUEST>\n测试停止与兜底\n</USER_REQUEST>'},
            {'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
             'created_at': '2026-11-22T01:00:05Z', 'content': '已完成。'},
        ])
        sid = self.hook('PreInvocation', invocationNum=1, transcriptPath=str(tpath))['session_id']
        self.hook('Stop', executionNum=1, fullyIdle=True, transcriptPath=str(tpath))

        # 1) Stop an active app_sidecar turn via /interrupt -> Stop hook marks stopped=True
        st, _ = self.browser('POST', f'/api/sessions/{sid}/followup', {
            'prompt': '执行长任务', 'client_request_id': 'req_app_stop_1',
        })
        self.assertEqual(st, 202)
        _, p1 = self.sidecar_post('/internal/antigravity-sidecar/poll', {
            'worker_id': 'w1', 'pid': 1001, 'has_agentapi': True, 'wait_seconds': 0.5,
        })
        self.sidecar_post('/internal/antigravity-sidecar/complete', {
            'job_id': p1['job']['job_id'], 'ok': True, 'returncode': 0, 'stdout': 'ok', 'stderr': '',
        })
        ist, _ = self.browser('POST', f'/api/sessions/{sid}/interrupt', {'turn_id': 'inv-1'})
        self.assertEqual(ist, 202)
        term = self.hook('PostInvocation', invocationNum=2)
        self.assertEqual(term['output']['terminationBehavior'], 'terminate')
        self.hook('Stop', executionNum=2, terminationReason='TERMINAL_CUSTOM_HOOK', fullyIdle=True, transcriptPath=str(tpath))
        _, f_stop = self.browser('GET', f'/api/sessions/{sid}/followup')
        self.assertEqual(f_stop['followup']['status'], 'failed')
        self.assertTrue(f_stop['followup']['stopped'])

        # 2) Missed Stop hook fallback via sync_antigravity_sessions when summaries DB reports IDLE
        st2, _ = self.browser('POST', f'/api/sessions/{sid}/followup', {
            'prompt': '漏掉 Stop 钩子的任务', 'client_request_id': 'req_app_sync_2',
        })
        self.assertEqual(st2, 202)
        _, p2 = self.sidecar_post('/internal/antigravity-sidecar/poll', {
            'worker_id': 'w1', 'pid': 1001, 'has_agentapi': True, 'wait_seconds': 0.5,
        })
        self.sidecar_post('/internal/antigravity-sidecar/complete', {
            'job_id': p2['job']['job_id'], 'ok': True, 'returncode': 0, 'stdout': 'ok', 'stderr': '',
        })
        with self.board.lock:
            self.board.sessions[sid]['updated_at'] = time.time() - 20
            self.board.followups[sid]['updated_at'] = time.time() - 20
        db_path = self.gemini / 'antigravity' / 'conversation_summaries.db'
        con = sqlite3.connect(db_path)
        con.execute('''CREATE TABLE conversation_summaries (
            conversation_id TEXT, title TEXT, preview TEXT, step_count INT,
            last_modified_time TEXT, workspace_uris TEXT, status TEXT,
            agent_name TEXT, parent_conversation_id TEXT, nesting_depth INT,
            not_fully_idle INT, killed INT, last_user_input_time TEXT,
            last_user_input_step_index INT)''')
        con.execute('INSERT INTO conversation_summaries VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)', (
            self.native, '测试停止与兜底', '', 4, '2026-11-22 02:00:00+00:00',
            json.dumps([self.workspace.as_uri()]), 'CASCADE_RUN_STATUS_IDLE', '', '', 0, 0, 0,
            '2026-11-22 01:59:00+00:00', 2,
        ))
        con.commit()
        con.close()
        core_watchers.sync_antigravity_sessions(self.board, gemini_home=self.gemini)
        self.assertEqual(self.board.sessions[sid]['status'], 'completed')
        _, f_sync = self.browser('GET', f'/api/sessions/{sid}/followup')
        self.assertEqual(f_sync['followup']['status'], 'completed')

        # 3) Live PreToolUse in the same turn self-heals a premature host_idle_verified back to running
        with self.board.lock:
            self.board.sessions[sid].update(
                status='completed',
                last_event='host_idle_verified',
                turn_id='inv-2',
                completed_at=time.time() - 1.0,
            )
        self.hook('PreToolUse', invocationNum=2, toolName='run_command', transcriptPath=str(tpath))
        self.assertEqual(self.board.sessions[sid]['status'], 'running')
        self.assertIsNone(self.board.sessions[sid].get('completed_at'))

    def test_blocking_agentapi_keeps_polling_preinvocation_promotes_running_stop_not_overwritten_and_clean_bubble_and_restart_uploads(self):
        self.assertEqual(sidecar_worker.AGENTAPI_TIMEOUT, 3600)

        # 1) presented_prompt strips workspace prefix & launch upload stays accessible after restart
        raw_new = f'请在工作目录 {self.workspace} 下处理以下任务：\n\n分析核心模块'
        self.assertEqual(prompts.presented_prompt(raw_new)[0], '分析核心模块')

        draft_id = '88888888-7777-4666-8555-444444444444'
        up_st, up = self.browser('POST', f'/api/drafts/{draft_id}/uploads', PNG_BYTES, content_type='image/png')
        self.assertEqual(up_st, 201)
        launch_id = '77777777-6666-4555-8444-333333333333'
        uploads.adopt_draft_images(uploads.draft_images(draft_id, [up['image_id']]), launch_id)

        native1 = self.native
        native2 = 'b2b2b2b2-c3c3-4d4d-8e8e-f5f5f5f5f5f5'
        tpath1 = self._write_transcript(native1, [
            {'step_index': 0, 'source': 'SYSTEM', 'type': 'SYSTEM_MESSAGE',
             'created_at': '2026-11-22T01:00:00Z',
             'content': '<SYSTEM_MESSAGE>\n' + agy_queue.delivery_text(raw_new, 'launch_7777777766664555') + '\n</SYSTEM_MESSAGE>'},
            {'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE',
             'created_at': '2026-11-22T01:00:05Z', 'content': '好的，已分析完成。'},
        ])
        tpath2 = self._write_transcript(native2, [
            {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT',
             'created_at': '2026-11-22T01:00:00Z', 'content': '<USER_REQUEST>\n第二个并发会话\n</USER_REQUEST>'},
        ])
        sid1 = self.hook('PreInvocation', conversationId=native1, invocationNum=1, transcriptPath=str(tpath1))['session_id']
        self.hook('Stop', conversationId=native1, executionNum=1, fullyIdle=True, transcriptPath=str(tpath1))
        sid2 = self.hook('PreInvocation', conversationId=native2, invocationNum=1, transcriptPath=str(tpath2))['session_id']
        self.hook('Stop', conversationId=native2, executionNum=1, fullyIdle=True, transcriptPath=str(tpath2))

        # Verify workspace prefix stripped in /messages bubble
        _, msgs1 = self.browser('GET', f'/api/sessions/{sid1}/messages')
        self.assertEqual(msgs1['messages'][0]['text'], '分析核心模块')

        # Simulate board restart: antigravity_launches empty, only session['launch_id'] persisted
        with self.board.lock:
            self.board.sessions[sid1]['launch_id'] = launch_id
            antigravity_state.antigravity_launches(self.board).clear()
        img_st, img_body = self.browser('GET', f'/api/sessions/{launch_id}/uploads/{up["image_id"]}')
        self.assertEqual(img_st, 200)
        self.assertEqual(img_body, PNG_BYTES)

        # 2) Blocking agentapi on sid1: main worker loop keeps polling & executes sid2 concurrently!
        job1_started = threading.Event()
        job1_release = threading.Event()
        job2_done = threading.Event()
        job1_finished = threading.Event()

        def fake_run(cmd, **kwargs):
            if cmd[-2:] == ['send-message', '--help']:
                self.assertEqual(kwargs.get('timeout'), 5.0)
                return subprocess.CompletedProcess(cmd, 0, stdout='-title string', stderr='')
            self.assertEqual(kwargs.get('timeout'), 3600)
            target = cmd[-2]
            if target == native1:
                job1_started.set()
                job1_release.wait(timeout=5.0)
                job1_finished.set()
                return subprocess.CompletedProcess(cmd, 1, stdout='', stderr='terminated after board stop')
            job2_done.set()
            return subprocess.CompletedProcess(cmd, 0, stdout='ok', stderr='')

        bin_dir = self.root / 'bin-async'
        bin_dir.mkdir()
        fake_bin = bin_dir / 'agentapi'
        fake_bin.write_text('#!/bin/sh\nexit 0\n', encoding='utf-8')
        os.chmod(fake_bin, 0o755)
        env_async = {'PATH': str(bin_dir) + os.pathsep + os.environ.get('PATH', '')}

        stop = threading.Event()
        worker_thread = threading.Thread(
            target=sidecar_worker.run_worker,
            kwargs={
                'data_dir': self.data, 'port': self.port, 'env': env_async,
                'stop_event': stop, 'run': fake_run, 'ensure_fn': lambda **kw: False,
                'poll_wait_seconds': 0.2, 'retry_sleep': 0.05,
            },
            daemon=True,
        )
        worker_thread.start()
        try:
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and not antigravity_state.antigravity_sidecar(self.board).is_connected():
                time.sleep(0.02)

            # Send follow-up to sid1 -> blocks inside fake_run(native1)
            st1, _ = self.browser('POST', f'/api/sessions/{sid1}/followup', {
                'prompt': '长耗时任务', 'client_request_id': 'req_block_1',
            })
            self.assertEqual(st1, 202)
            self.assertTrue(job1_started.wait(timeout=3.0))

            # While sid1 is blocked, sidecar remains connected AND handles sid2 immediately!
            self.assertTrue(antigravity_state.antigravity_sidecar(self.board).is_connected())
            st2, _ = self.browser('POST', f'/api/sessions/{sid2}/followup', {
                'prompt': '并发第二条任务', 'client_request_id': 'req_concurrent_2',
            })
            self.assertEqual(st2, 202)
            self.assertTrue(job2_done.wait(timeout=3.0), 'second session must not be blocked by first long-running agentapi')

            # PreInvocation on sid1 immediately promotes followup to running BEFORE complete arrives!
            self.hook('PreInvocation', conversationId=native1, invocationNum=2, transcriptPath=str(tpath1))
            _, f_mid = self.browser('GET', f'/api/sessions/{sid1}/followup')
            self.assertEqual(f_mid['followup']['status'], 'running')
            self.assertIsNone(f_mid['followup'].get('notice'))
            self.assertEqual(f_mid['outbox'][0]['state'], 'delivered')

            # Manual stop on sid1 via /interrupt + PostInvocation + Stop -> sets stopped=True
            ist, _ = self.browser('POST', f'/api/sessions/{sid1}/interrupt', {'turn_id': 'inv-2'})
            self.assertEqual(ist, 202)
            self.hook('PostInvocation', conversationId=native1, invocationNum=2, transcriptPath=str(tpath1))
            self.hook('Stop', conversationId=native1, executionNum=2, terminationReason='TERMINAL_CUSTOM_HOOK',
                      fullyIdle=True, transcriptPath=str(tpath1))
            _, f_stopped = self.browser('GET', f'/api/sessions/{sid1}/followup')
            self.assertEqual(f_stopped['followup']['status'], 'failed')
            self.assertTrue(f_stopped['followup']['stopped'])

            # Now release blocked agentapi to exit non-zero (rc=1) -> /complete MUST NOT overwrite stopped=True!
            job1_release.set()
            self.assertTrue(job1_finished.wait(timeout=3.0))
            time.sleep(0.25)
            _, f_after_rc1 = self.browser('GET', f'/api/sessions/{sid1}/followup')
            self.assertEqual(f_after_rc1['followup']['status'], 'failed')
            self.assertTrue(f_after_rc1['followup']['stopped'])
            self.assertNotIn('Antigravity 投递失败', f_after_rc1['followup'].get('error') or '')
        finally:
            job1_release.set()
            stop.set()
            worker_thread.join(timeout=3.0)

    def test_normal_stop_ignores_late_or_stale_stop_flag_and_new_turn_or_answer_clears_settled_followup(self):
        tpath = self._write_transcript(self.native, [
            {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT',
             'created_at': '2026-11-22T01:00:00Z', 'content': '<USER_REQUEST>\n测试误报停止修复\n</USER_REQUEST>'},
        ])
        sid = self.hook('PreInvocation', invocationNum=1, transcriptPath=str(tpath))['session_id']
        self.hook('Stop', executionNum=1, fullyIdle=True, transcriptPath=str(tpath))

        # (a) Real interrupt intercepted by PostInvocation -> still marks failed + stopped=True
        st, _ = self.browser('POST', f'/api/sessions/{sid}/followup', {
            'prompt': '将被中途停止的任务', 'client_request_id': 'req_real_stop_1',
        })
        self.assertEqual(st, 202)
        _, p1 = self.sidecar_post('/internal/antigravity-sidecar/poll', {
            'worker_id': 'w1', 'pid': 1001, 'has_agentapi': True, 'wait_seconds': 0.5,
        })
        self.sidecar_post('/internal/antigravity-sidecar/complete', {
            'job_id': p1['job']['job_id'], 'ok': True, 'returncode': 0, 'stdout': 'ok', 'stderr': '',
        })
        ist, _ = self.browser('POST', f'/api/sessions/{sid}/interrupt', {'turn_id': 'inv-1'})
        self.assertEqual(ist, 202)
        term = self.hook('PostInvocation', invocationNum=2, transcriptPath=str(tpath))
        self.assertEqual(term['output']['terminationBehavior'], 'terminate')
        self.hook('Stop', executionNum=2, terminationReason='TERMINAL_CUSTOM_HOOK', fullyIdle=True, transcriptPath=str(tpath))
        _, f_stopped = self.browser('GET', f'/api/sessions/{sid}/followup')
        self.assertEqual(f_stopped['followup']['status'], 'failed')
        self.assertTrue(f_stopped['followup']['stopped'])
        self.assertEqual(f_stopped['followup']['error'], '这条追问已在看板上停止，没有执行完')

        # (b) Subsequent native App turn (PreInvocation) clears the settled failed/stopped followup!
        self.hook('PreInvocation', invocationNum=3, transcriptPath=str(tpath))
        _, f_cleared = self.browser('GET', f'/api/sessions/{sid}/followup')
        self.assertIsNone(f_cleared['followup'])
        self.hook('Stop', executionNum=3, terminationReason='STOP', fullyIdle=True, transcriptPath=str(tpath))

        # (c) Late interrupt in the final instant after invocations finished (Stop has terminationReason='STOP')
        #     MUST clean up stops and settle as completed with error=None (NO false board_stopped!)
        st2, _ = self.browser('POST', f'/api/sessions/{sid}/followup', {
            'prompt': '最后瞬间才点停止的任务', 'client_request_id': 'req_late_stop_2',
        })
        self.assertEqual(st2, 202)
        _, p2 = self.sidecar_post('/internal/antigravity-sidecar/poll', {
            'worker_id': 'w1', 'pid': 1001, 'has_agentapi': True, 'wait_seconds': 0.5,
        })
        self.sidecar_post('/internal/antigravity-sidecar/complete', {
            'job_id': p2['job']['job_id'], 'ok': True, 'returncode': 0, 'stdout': 'ok', 'stderr': '',
        })
        ist2, _ = self.browser('POST', f'/api/sessions/{sid}/interrupt', {'turn_id': 'inv-3'})
        self.assertEqual(ist2, 202)
        self.assertIn(sid, antigravity_state.antigravity_stops(self.board))
        # Model already finished all invocations; Stop fires with normal STOP (custom_terminated=False)
        self.hook('Stop', executionNum=4, terminationReason='STOP', fullyIdle=True, transcriptPath=str(tpath))
        self.assertNotIn(sid, antigravity_state.antigravity_stops(self.board))
        _, f_late = self.browser('GET', f'/api/sessions/{sid}/followup')
        self.assertEqual(f_late['followup']['status'], 'completed')
        self.assertIsNone(f_late['followup'].get('error'))
        self.assertFalse(f_late['followup'].get('stopped'))

        # (d) Stale antigravity_stops entry before launching a new followup is cleared on launch
        with self.board.lock:
            antigravity_state.antigravity_stops(self.board)[sid] = time.time() - 300
        st3, _ = self.browser('POST', f'/api/sessions/{sid}/followup', {
            'prompt': '带残留停止标记的新追问', 'client_request_id': 'req_stale_stop_3',
        })
        self.assertEqual(st3, 202)
        self.assertNotIn(sid, antigravity_state.antigravity_stops(self.board))
        _, p3 = self.sidecar_post('/internal/antigravity-sidecar/poll', {
            'worker_id': 'w1', 'pid': 1001, 'has_agentapi': True, 'wait_seconds': 0.5,
        })
        self.sidecar_post('/internal/antigravity-sidecar/complete', {
            'job_id': p3['job']['job_id'], 'ok': True, 'returncode': 0, 'stdout': 'ok', 'stderr': '',
        })
        self.hook('Stop', executionNum=5, terminationReason='STOP', fullyIdle=True, transcriptPath=str(tpath))
        _, f_clean = self.browser('GET', f'/api/sessions/{sid}/followup')
        self.assertEqual(f_clean['followup']['status'], 'completed')
        self.assertIsNone(f_clean['followup'].get('error'))

        # (e) Stale antigravity_stops is also cleared when sync_antigravity_sessions marks idle completed
        self.hook('PreInvocation', invocationNum=6, transcriptPath=str(tpath))
        with self.board.lock:
            antigravity_state.antigravity_stops(self.board)[sid] = time.time() - 60
            self.board.sessions[sid]['updated_at'] = time.time() - 20
        db_path = self.gemini / 'antigravity' / 'conversation_summaries.db'
        con = sqlite3.connect(db_path)
        con.execute('''CREATE TABLE IF NOT EXISTS conversation_summaries (
            conversation_id TEXT, title TEXT, preview TEXT, step_count INT,
            last_modified_time TEXT, workspace_uris TEXT, status TEXT,
            agent_name TEXT, parent_conversation_id TEXT, nesting_depth INT,
            not_fully_idle INT, killed INT, last_user_input_time TEXT,
            last_user_input_step_index INT)''')
        con.execute('DELETE FROM conversation_summaries')
        con.execute('INSERT INTO conversation_summaries VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)', (
            self.native, '测试误报停止修复', '', 6,
            time.strftime('%Y-%m-%d %H:%M:%S+00:00', time.gmtime(time.time() + 10)),
            json.dumps([self.workspace.as_uri()]), 'CASCADE_RUN_STATUS_IDLE', '', '', 0, 0, 0,
            time.strftime('%Y-%m-%d %H:%M:%S+00:00', time.gmtime(time.time() - 50)), 4,
        ))
        con.commit()
        con.close()
        core_watchers.sync_antigravity_sessions(self.board, gemini_home=self.gemini)
        self.assertEqual(self.board.sessions[sid]['status'], 'completed')
        self.assertNotIn(sid, antigravity_state.antigravity_stops(self.board))

        # (f) Answering an Antigravity question card clears a previously settled failed/stopped followup
        with self.board.lock:
            self.board.followups[sid] = {
                'provider': 'antigravity',
                'status': 'failed',
                'stopped': True,
                'error': '这条追问已在看板上停止，没有执行完',
                'updated_at': time.time() - 120,
            }
        ticket = antigravity_state.antigravity_waits(self.board).open(
            sid, 'question', 60, {'questions': [{'question': '继续？', 'options': ['是', '否']}]}
        )
        ans_st, _ = self.browser('POST', f'/api/sessions/{sid}/questions', {
            'question_id': ticket['id'], 'turn_id': ticket['id'], 'answers': {'q0': '是'},
        })
        self.assertEqual(ans_st, 200)
        _, f_after_ans = self.browser('GET', f'/api/sessions/{sid}/followup')
        self.assertIsNone(f_after_ans['followup'])

    def test_direct_hub_discovery_presence_lock_routing_and_zero_sidecar_e2e(self):
        daemon_dir = self.gemini / 'antigravity' / 'daemon'
        bin_dir = self.gemini / 'antigravity' / 'bin'
        presence_dir = self.gemini / 'antigravity' / 'presence'
        daemon_dir.mkdir(parents=True)
        bin_dir.mkdir(parents=True)
        presence_dir.mkdir(parents=True)

        # Spawn two harmless sleeper processes so we have two distinct live PIDs inside the sandbox
        proc_gemini = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])
        self.addCleanup(lambda: (proc_gemini.kill(), proc_gemini.wait()))
        proc_ide = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])
        self.addCleanup(lambda: (proc_ide.kill(), proc_ide.wait()))

        # Dead hub entry must be ignored; Gemini hub (priority 0) sorts ahead of IDE hub (priority 1)
        (daemon_dir / 'hub_59999.json').write_text(
            json.dumps({'pid': 99999999, 'httpPort': 59999, 'csrfToken': 'dead-tok'}), encoding='utf-8',
        )
        (daemon_dir / 'hub_61905.json').write_text(
            json.dumps({'pid': proc_ide.pid, 'httpPort': 61905, 'csrfToken': 'ide-csrf', 'appKind': 'ide'}),
            encoding='utf-8',
        )
        (daemon_dir / 'hub_53812.json').write_text(
            json.dumps({'pid': proc_gemini.pid, 'httpPort': 53812, 'csrfToken': 'gemini-csrf', 'appKind': 'gemini'}),
            encoding='utf-8',
        )

        hubs = antigravity_app.discover_local_hubs(gemini_home=self.gemini)
        self.assertEqual([h['http_port'] for h in hubs], [53812, 61905])

        # Presence lock held by proc_ide promotes 61905 ahead of 53812 for that specific conversation
        ide_conv = 'bbbbbbbb-1111-4222-8333-cccccccccccc'
        (presence_dir / f'{ide_conv}.lock').write_text('', encoding='utf-8')
        ordered_for_ide = antigravity_app.order_hubs_for_conversation(
            ide_conv,
            hubs,
            gemini_home=self.gemini,
            lsof_runner=lambda _cmd: type('R', (), {'stdout': f'{proc_ide.pid}\n'})(),
        )
        self.assertEqual([h['http_port'] for h in ordered_for_ide], [61905, 53812])

        # Presence lock held by proc_gemini keeps 53812 first for self.native
        (presence_dir / f'{self.native}.lock').write_text('', encoding='utf-8')
        ordered_for_gemini = antigravity_app.order_hubs_for_conversation(
            self.native,
            hubs,
            gemini_home=self.gemini,
            lsof_runner=lambda _cmd: type('R', (), {'stdout': f'{proc_gemini.pid}\n'})(),
        )
        self.assertEqual([h['http_port'] for h in ordered_for_gemini], [53812, 61905])

        # Install fake executable `~/.gemini/antigravity/bin/agentapi` recording LS_ADDRESS & CSRF_TOKEN
        calls_file = self.root / 'direct_agentapi_calls.jsonl'
        new_uuid = 'dddddddd-eeee-4fff-8000-111111111111'
        agentapi_shim = bin_dir / 'agentapi'
        agentapi_shim.write_text(
            '#!/bin/sh\n'
            f'exec "{sys.executable}" - "$@" <<\'PY\'\n'
            'import json, os, sys\n'
            f'out = {str(calls_file)!r}\n'
            'entry = {\n'
            '    "argv": sys.argv[1:],\n'
            '    "ls": os.environ.get("ANTIGRAVITY_LS_ADDRESS"),\n'
            '    "csrf": os.environ.get("ANTIGRAVITY_CSRF_TOKEN"),\n'
            '}\n'
            'with open(out, "a", encoding="utf-8") as f:\n'
            '    f.write(json.dumps(entry, ensure_ascii=False) + "\\n")\n'
            'if sys.argv[1:2] == ["new-conversation"]:\n'
            f'    print(json.dumps({{"conversationId": {new_uuid!r}}}))\n'
            'else:\n'
            '    print("delivered")\n'
            'PY\n',
            encoding='utf-8',
        )
        agentapi_shim.chmod(0o755)

        self.assertTrue(antigravity_app.direct_bridge_available(gemini_home=self.gemini))

        # Summary immediately reports sidecar_connected=True & sidecar_configured=True with ZERO Sidecar polling!
        st_sum, summary = self.browser('GET', '/api/summary')
        self.assertEqual(st_sum, 200)
        self.assertTrue(summary['hosts']['antigravity']['sidecar_connected'])
        self.assertTrue(summary['hosts']['antigravity']['sidecar_configured'])

        # Register session self.native and start a competing wrong-daemon Sidecar long-poll in background
        tpath = self._write_transcript(self.native, [
            {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT',
             'created_at': '2026-11-23T01:00:00Z', 'content': '<USER_REQUEST>\n原会话任务\n</USER_REQUEST>'},
            {'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE',
             'created_at': '2026-11-23T01:00:03Z', 'content': '原会话已就绪'},
        ])
        sid = self.hook('PreInvocation', invocationNum=1, transcriptPath=str(tpath))['session_id']
        self.hook('Stop', executionNum=1, fullyIdle=True, transcriptPath=str(tpath))

        stolen = []
        t_wrong_sidecar = threading.Thread(
            target=lambda: stolen.append(self.sidecar_post('/internal/antigravity-sidecar/poll', {
                'worker_id': 'wrong-ide-sidecar', 'pid': proc_ide.pid, 'has_agentapi': True, 'wait_seconds': 0.6,
            })),
            daemon=True,
        )
        t_wrong_sidecar.start()

        # Send follow-up on board -> MUST run directly against localhost:53812 (Gemini hub), NOT stolen by wrong sidecar!
        st_f, res_f = self.browser('POST', f'/api/sessions/{sid}/followup', {
            'prompt': '直接唤醒 Gemini 桌面端原会话',
            'client_request_id': 'req_direct_hub_01',
        })
        self.assertEqual((st_f, res_f['queued']), (202, False))

        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            _, f_cur = self.browser('GET', f'/api/sessions/{sid}/followup')
            if (f_cur.get('followup') or {}).get('status') == 'running':
                break
            time.sleep(0.03)
        self.assertEqual(self.board.sessions[sid]['status'], 'running')

        t_wrong_sidecar.join(timeout=2.0)
        self.assertEqual(stolen[0][0], 200)
        self.assertIsNone(stolen[0][1]['job'])

        recorded = [json.loads(line) for line in calls_file.read_text(encoding='utf-8').splitlines() if line.strip()]
        self.assertEqual(len(recorded), 1)
        self.assertEqual(recorded[0]['ls'], 'localhost:53812')
        self.assertEqual(recorded[0]['csrf'], 'gemini-csrf')
        self.assertEqual(recorded[0]['argv'][0], 'send-message')
        self.assertEqual(recorded[0]['argv'][1], self.native)
        self.assertIn('req_direct_hub_01', recorded[0]['argv'][2])

        # Stop hook reconciles transcript & completes turn cleanly
        self._write_transcript(self.native, [
            {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT',
             'created_at': '2026-11-23T01:00:00Z', 'content': '<USER_REQUEST>\n原会话任务\n</USER_REQUEST>'},
            {'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE',
             'created_at': '2026-11-23T01:00:03Z', 'content': '原会话已就绪'},
            {'step_index': 2, 'source': 'SYSTEM', 'type': 'SYSTEM_MESSAGE',
             'created_at': '2026-11-23T01:01:00Z',
             'content': '<SYSTEM_MESSAGE>\n[Message] timestamp=2026-11-23T01:01:00Z content=' + recorded[0]['argv'][2] + '\n</SYSTEM_MESSAGE>'},
            {'step_index': 3, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE',
             'created_at': '2026-11-23T01:01:02Z', 'content': '直连回复成功！'},
        ])
        self.hook('Stop', executionNum=2, fullyIdle=True, transcriptPath=str(tpath))
        _, f_done = self.browser('GET', f'/api/sessions/{sid}/followup')
        self.assertEqual(f_done['followup']['status'], 'completed')

        # Creating a brand-new Antigravity session also runs directly with zero Sidecar polling
        st_new, created = self.browser('POST', '/api/threads', {
            'host': 'antigravity',
            'projectId': str(self.workspace),
            'prompt': '零配置直连新建会话',
            'model': 'gemini-4-carbon-high',
        })
        self.assertEqual(st_new, 201, created)
        self.assertFalse(created['pending'])
        self.assertIsNotNone(created['threadId'])
        recorded2 = [json.loads(line) for line in calls_file.read_text(encoding='utf-8').splitlines() if line.strip()]
        self.assertEqual(len(recorded2), 2)
        self.assertEqual(recorded2[1]['ls'], 'localhost:53812')
        self.assertEqual(recorded2[1]['argv'][0], 'new-conversation')
        self.assertIn('--model=gemini-4-carbon-high', recorded2[1]['argv'])

        # Project ID resolution, inherited ANTIGRAVITY_* env hygiene, and target project_id mismatch auto-retry
        projects_dir = self.gemini / 'config' / 'projects'
        projects_dir.mkdir(parents=True)
        (projects_dir / 'proj1.json').write_text(json.dumps({
            'id': 'proj-uuid-1234',
            'projectResources': {'resources': [{'folderUri': self.workspace.resolve().as_uri()}]},
        }), encoding='utf-8')
        self.assertEqual(
            antigravity_app.resolve_project_id_for_cwd(str(self.workspace), gemini_home=self.gemini),
            'proj-uuid-1234',
        )

        seen_envs = []

        def fake_run(cmd, env=None, **_kw):
            seen_envs.append(dict(env or {}))
            if len(seen_envs) == 1:
                err_json = json.dumps({
                    'response': {},
                    'error': 'rpc error: code = PermissionDenied desc = permission_denied: '
                             'source project_id "proj-uuid-1234" does not match target project_id "other-proj-999"',
                })
                return subprocess.CompletedProcess(cmd, 1, stdout=err_json, stderr='')
            return subprocess.CompletedProcess(cmd, 0, stdout='{"response":{}}', stderr='')

        with patch.dict(os.environ, {'ANTIGRAVITY_PROJECT_ID': 'polluted-env-id', 'ANTIGRAVITY_CONVERSATION_ID': 'polluted-conv'}):
            retry_res = antigravity_app.run_direct_agentapi_job(
                {'job_id': 'j_retry', 'kind': 'send_message', 'native_session_id': self.native, 'prompt': 'hi', 'cwd': str(self.workspace)},
                gemini_home=self.gemini,
                run=fake_run,
            )
        self.assertTrue(retry_res['ok'])
        self.assertEqual(len(seen_envs), 2)
        self.assertNotIn('ANTIGRAVITY_CONVERSATION_ID', seen_envs[0])
        self.assertEqual(seen_envs[0].get('ANTIGRAVITY_PROJECT_ID'), 'proj-uuid-1234')
        self.assertEqual(seen_envs[1].get('ANTIGRAVITY_PROJECT_ID'), 'other-proj-999')

class NewConversationTitleTests(unittest.TestCase):
    def test_new_conversation_passes_safe_title_only(self):
        seen = []

        def run(cmd, **kwargs):
            seen.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, 'Created conversation 11111111-2222-4333-8444-555555555555', '')

        job = {'job_id': 'j', 'kind': 'new_conversation', 'prompt': '核对', 'model': 'gemini-4-neon-medium',
               'title': 'tower-final-gate-probe'}
        sidecar_worker.execute_job(job, ['agentapi'], True, run=run)
        self.assertEqual(seen[-1], ['agentapi', 'new-conversation', '--model=gemini-4-neon-medium',
                                    '--title=tower-final-gate-probe', '--', '核对'])
        sidecar_worker.execute_job(dict(job, title='bad; rm -rf /'), ['agentapi'], True, run=run)
        self.assertNotIn('--title=bad; rm -rf /', seen[-1])
        self.assertFalse(any(arg.startswith('--title=') for arg in seen[-1]))

        # Chinese / board-aligned titles with @mention and #slot are accepted cleanly.
        aligned = '修复移动端断连重连问题 · @3-1#slot2'
        sidecar_worker.execute_job(dict(job, title=aligned), ['agentapi'], True, run=run)
        self.assertIn(f'--title={aligned}', seen[-1])
        self.assertEqual(
            sidecar_worker.sanitize_title('<tag>修复 a/b; 问题\n第二行'),
            '修复 a b 问题 第二行',
        )



class SidecarCapabilityTests(unittest.TestCase):
    def test_real_help_probe_old_new_and_invalid(self):
        for output, rc, expected in (
            ('Usage: send-message -title string', 0, False),
            ('Usage: send-message --as-user --model string', 0, True),
            ('-as-user -model string', 0, True),
            ('--as-user --model string', 1, False),
            ('--not-as-user --model-extra', 0, False),
            ('--as-user only', 0, False),
        ):
            with self.subTest(output=output, rc=rc):
                calls = []
                def run(cmd, **kw):
                    calls.append((cmd, kw))
                    return subprocess.CompletedProcess(cmd, rc, output, '')
                self.assertEqual(sidecar_worker.probe_send_model_support(['agy', 'agentapi'], True, run=run), expected)
                self.assertEqual(calls[0][0], ['agy', 'agentapi', 'send-message', '--help'])
        self.assertFalse(sidecar_worker.probe_send_model_support([], False))
        def timeout(*args, **kw):
            raise subprocess.TimeoutExpired('help', 5)
        self.assertFalse(sidecar_worker.probe_send_model_support(['agentapi'], True, run=timeout))

    def test_worker_probes_once_and_latches_before_reporting_completion(self):
        stop = threading.Event()
        completed = threading.Event()
        polls = []
        calls = []
        def run(cmd, **kw):
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, '--as-user --model', '')
        def post(port, path, payload, token, **kw):
            if path.endswith('/complete'):
                completed.set()
                return 200, {}
            polls.append(dict(payload))
            if len(polls) == 1:
                return 200, {'job': {'job_id': 'j', 'kind': 'send_message'}}
            self.assertTrue(completed.wait(2))
            if len(polls) > 2:
                stop.set()
            return 200, {}
        with tempfile.TemporaryDirectory() as root, \
             patch.object(sidecar_worker, 'resolve_agentapi', return_value=(['agentapi'], True)), \
             patch.object(sidecar_worker, 'read_token', return_value='test-token'), \
             patch.object(sidecar_worker, 'post_board', side_effect=post), \
             patch.object(sidecar_worker, 'execute_job', return_value={'ok': False, 'unsupported_send_model': True}), \
             patch.object(sidecar_worker, 'log_error'):
            sidecar_worker.run_worker(data_dir=root, stop_event=stop, run=run,
                                     env={'ANTIGRAVITY_LS_ADDRESS': 'localhost:123'})
        self.assertEqual(len(calls), 1)
        self.assertTrue(polls[0]['supports_send_model'])
        self.assertFalse(polls[-1]['supports_send_model'])
        self.assertEqual(polls[-1]['hub_port'], 123)

    def test_hub_port_is_validated_without_token(self):
        for address, expected in (('localhost:53812', 53812), ('127.0.0.1:123', 123),
                                  ('http://127.0.0.1:52498', 52498), ('https://localhost:52497', 52497),
                                  ('localhost:52498', 52498), ('[::1]:52498', 52498),
                                  ('https://[::1]:52498', 52498), ('http://localhost:0', None),
                                  ('https://localhost:65536', None), ('ftp://localhost:123', None),
                                  ('http://localhost:123/path', None), ('https://user@localhost:123', None),
                                  ('[::1]:65535', 65535), ('localhost:0', None),
                                  ('localhost:65536', None), ('garbage', None)):
            self.assertEqual(sidecar_worker.extract_sidecar_hub_port(
                {'ANTIGRAVITY_LS_ADDRESS': address}), expected)
        self.assertIsNone(sidecar_worker.extract_sidecar_hub_port({}))

    def test_discover_local_hubs_validates_https_port(self):
        with tempfile.TemporaryDirectory() as root:
            daemon = Path(root) / 'antigravity' / 'daemon'
            daemon.mkdir(parents=True)
            for value, expected in ((52497, 52497), (1, 1), (65535, 65535),
                                    (None, None), (0, None), (65536, None),
                                    (True, None), ('52497', None)):
                with self.subTest(https_port=value):
                    payload = {'pid': 123, 'httpPort': 52498, 'csrfToken': 'test-token'}
                    if value is not None:
                        payload['httpsPort'] = value
                    (daemon / 'hub_test.json').write_text(json.dumps(payload), encoding='utf-8')
                    with patch.object(antigravity_app, '_pid_is_alive', return_value=True), \
                         patch.object(antigravity_app, '_pid_executable_path', return_value=''):
                        hubs = antigravity_app.discover_local_hubs(gemini_home=Path(root))
                    self.assertEqual(len(hubs), 1)
                    self.assertEqual(hubs[0]['http_port'], 52498)
                    self.assertEqual(hubs[0]['https_port'], expected)

    def test_runtime_negative_latch_is_worker_scoped_and_bounded(self):
        queue = antigravity_state.AntigravitySidecarQueue()
        queue.poll(worker_id='old', wait_seconds=0)
        self.assertFalse(queue.supports_send_model())
        queue.poll(worker_id='new', supports_send_model=True, hub_port=123, wait_seconds=0)
        self.assertTrue(queue.supports_send_model())
        self.assertEqual(queue.sidecar_hub_port(), 123)
        job = queue.enqueue('send_message', model='gemini', session_id='s')
        queue.poll(worker_id='new', supports_send_model=True, wait_seconds=0)
        result = {'ok': False, 'stderr': 'flag provided but not defined: -as-user'}
        queue.complete(job['job_id'], result)
        self.assertTrue(result['unsupported_send_model'])
        queue.poll(worker_id='new', supports_send_model=True, wait_seconds=0)
        self.assertFalse(queue.supports_send_model())
        queue.poll(worker_id='replacement', supports_send_model=True, wait_seconds=0)
        self.assertTrue(queue.supports_send_model())
        for i in range(100):
            queue.mark_send_model_unsupported(str(i))
        self.assertEqual(len(queue._unsupported_send_model_workers), 64)
        self.assertFalse(queue.supports_send_model(now=queue.last_poll_at + 31))
        self.assertIsNone(queue.sidecar_hub_port(now=queue.last_poll_at + 31))

    def test_multi_hub_ownership_rejects_only_confirmed_foreign_owner(self):
        from types import SimpleNamespace
        board = SimpleNamespace()
        queue = antigravity_state.antigravity_sidecar(board)
        queue.poll(worker_id='w', supports_send_model=True, hub_port=123, wait_seconds=0)
        hubs = [{'pid': 11, 'http_port': 123, 'https_port': 124},
                {'pid': 22, 'http_port': 456, 'https_port': 457}]
        conv = 'aaaaaaaa-1111-4222-8333-bbbbbbbbbbbb'
        with tempfile.TemporaryDirectory() as root:
            presence = Path(root) / 'antigravity' / 'presence'
            presence.mkdir(parents=True)
            (presence / (conv + '.lock')).touch()
            with patch.object(antigravity_app, 'discover_local_hubs', return_value=hubs):
                for owner, expected in (('22', False), ('11', True), ('', True)):
                    self.assertEqual(antigravity_app.sidecar_owns_conversation_hub(
                        board, conv, gemini_home=Path(root),
                        lsof_runner=lambda _cmd: SimpleNamespace(stdout=owner)), expected)
                self.assertTrue(antigravity_app.sidecar_owns_conversation_hub(board, 'invalid', gemini_home=Path(root)))
                for port, owner, expected in ((124, '11', True), (124, '22', False),
                                               (457, '22', True), (457, '11', False)):
                    queue.poll(worker_id='w', supports_send_model=True, hub_port=port, wait_seconds=0)
                    self.assertEqual(antigravity_app.sidecar_owns_conversation_hub(
                        board, conv, gemini_home=Path(root),
                        lsof_runner=lambda _cmd: SimpleNamespace(stdout=owner)), expected)

    def test_apply_result_writes_structured_error_and_clears_on_running(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        board = SimpleNamespace(lock=threading.RLock(), sessions={'s': {}},
                                followups={'s': {'sidecar_job_id': 'j', 'status': 'starting'}},
                                update_followup=Mock(), events=threading.Condition(), event_seq=0)
        job = {'kind': 'send_message', 'job_id': 'j', 'session_id': 's', 'model': 'gemini', 'created_at': 1}
        with patch.object(antigravity_app, '_restore_desktop_question_locked', return_value=False):
            antigravity_app.apply_antigravity_job_result(board, job, {'ok': False, 'unsupported_send_model': True})
        self.assertEqual(board.update_followup.call_args.kwargs['error_code'], 'antigravity_send_model_unsupported')
        board.followups['s']['error_code'] = 'antigravity_send_model_unsupported'
        job.pop('model')
        board.update_followup.reset_mock()
        antigravity_app.apply_antigravity_job_result(board, job, {'ok': True})
        board.update_followup.assert_not_called()
        self.assertIsNone(board.followups['s']['error_code'])
        self.assertEqual(board.event_seq, 1)


if __name__ == '__main__':
    unittest.main()
