"""Cross-device chat history synchronization tests (outbox + prefix_sig)."""
import gzip
import http.client
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import cli_continuations
import confirmation_gate
import followup_outbox
import server
from tatai.core import board as core_board
from tatai.web import handler as web_handler
import claude_statusline
import antigravity_statusline
import antigravity_sessions
import claude_sessions
from tatai.hosts.antigravity import state as antigravity_state
from tatai.core import events as core_events
import cli_turn_runner
from tatai.core import transcripts as core_transcripts
from tatai.hosts.codex import turns as codex_turns
from tatai.hosts.antigravity import app as antigravity_app
from tatai.core import events
from tatai.core import outbox as core_outbox
from tatai.core import transcripts
from tatai import paths
import session_hosts
from tatai.storage.conn_pool import close_pooled_connections

PNG_BYTES = (
    b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01'
    b'\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0'
    b'\x00\x00\x03\x01\x01\x00\xc9\xfe\x92\xef\x00\x00\x00\x00IEND\xaeB`\x82'
)


class _BoardHarness:
    """Starts an isolated Board HTTP server against a shared temp data dir."""

    def __init__(self, data_dir):
        self.data_dir = data_dir
        self.board = core_board.Board(('127.0.0.1', 0), web_handler.Handler)
        self.port = self.board.server_address[1]
        self.origin = f'http://127.0.0.1:{self.port}'
        self.port_patch = patch.object(paths, 'PORT', self.port)
        self.port_patch.start()
        self.thread = threading.Thread(
            target=self.board.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True
        )
        self.thread.start()

    def close(self):
        self.board.shutdown()
        self.board.server_close()
        self.thread.join(timeout=2)
        self.port_patch.stop()

    def request(self, method, path, body=None, content_type='application/json', headers=None):
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
        try:
            hdrs = {'Origin': self.origin, 'User-Agent': 'Mozilla/5.0'}
            if headers:
                hdrs.update(headers)
            raw = None
            if body is not None:
                if content_type == 'application/json' and not isinstance(body, (bytes, bytearray)):
                    raw = json.dumps(body).encode('utf-8')
                else:
                    raw = body
                hdrs['Content-Type'] = content_type
            conn.request(method, path, body=raw, headers=hdrs)
            resp = conn.getresponse()
            data = resp.read()
            try:
                parsed = json.loads(data) if data else {}
            except ValueError:
                parsed = data.decode('utf-8', 'replace')
            return resp.status, parsed
        finally:
            conn.close()

    def request_raw(self, method, path, body=None, content_type='application/json', headers=None):
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
        try:
            hdrs = {'Origin': self.origin, 'User-Agent': 'Mozilla/5.0'}
            if headers:
                hdrs.update(headers)
            raw = None
            if body is not None:
                if content_type == 'application/json' and not isinstance(body, (bytes, bytearray)):
                    raw = json.dumps(body).encode('utf-8')
                else:
                    raw = body
                hdrs['Content-Type'] = content_type
            conn.request(method, path, body=raw, headers=hdrs)
            resp = conn.getresponse()
            data = resp.read()
            return resp.status, dict(resp.getheaders()), data
        finally:
            conn.close()


class CrossDeviceSyncTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.data = self.root / 'data'
        self.data.mkdir()
        self.workspace = self.root / 'proj'
        self.workspace.mkdir()
        self.gemini_home = self.root / 'gemini'
        self.agy_brain = self.gemini_home / 'antigravity' / 'brain'
        self.agy_brain.mkdir(parents=True)
        self.claude_projects = self.root / 'claude_projects'
        self.claude_projects.mkdir()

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
            patch.object(paths, 'SESSIONS_DIR', self.root / 'codex_sessions'),
            patch.object(session_hosts, 'DATA_DIR', self.data),
            patch.object(session_hosts, 'DB', self.data / 'session-hosts.sqlite3'),
            patch.object(confirmation_gate, 'DATA_DIR', self.data),
            patch.object(confirmation_gate, 'SETTINGS_FILE', self.data / 'confirmation-settings.json'),
            patch.object(confirmation_gate, 'PENDING_FILE', self.data / 'confirmation-pending.json'),
            patch.object(confirmation_gate, 'LOCK_FILE', self.data / '.confirmation.lock'),
            patch.object(antigravity_sessions, 'GEMINI_HOME', self.gemini_home),
            patch.object(claude_sessions, 'PROJECTS_DIR', self.claude_projects),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

        self.harness = _BoardHarness(self.data)
        self.addCleanup(self.harness.close)

    def _write_agy_transcript(self, native_id, steps):
        log_dir = self.agy_brain / native_id / '.system_generated' / 'logs'
        log_dir.mkdir(parents=True, exist_ok=True)
        path = log_dir / 'transcript_full.jsonl'
        with path.open('w', encoding='utf-8') as out:
            for idx, step in enumerate(steps):
                row = {'step_index': idx, 'status': 'DONE', 'created_at': '2026-11-21T00:00:00Z', **step}
                out.write(json.dumps(row, ensure_ascii=False) + '\n')
        return path

    def _seed_agy_session(self, native_id='a1b2c3d4-0000-4000-8000-000000000001'):
        sid = session_hosts.register('antigravity', native_id, str(self.workspace))
        path = self._write_agy_transcript(native_id, [
            {'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'content': '帮我写一份 APP 推广方案'},
            {'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'content': '推广方案初稿如下'},
        ])
        now = time.time()
        with self.harness.board.lock:
            self.harness.board.sessions[sid] = {
                'session_id': sid,
                'provider': 'antigravity',
                'native_session_id': native_id,
                'title': '推广方案',
                'cwd': str(self.workspace),
                'status': 'completed',
                'created_at': now,
                'updated_at': now,
                'last_activity_at': now,
                'observed_by_board': True,
            }
            self.harness.board.antigravity_transcripts[sid] = path
        return sid, native_id, path

    def test_readonly_queries_never_create_session_hosts_db(self):
        self.assertFalse(session_hosts.DB.exists())
        sid = '01a13323-1f19-7ec2-af68-1fe2ce0cd6ae'
        with self.harness.board.lock:
            self.harness.board.sessions[sid] = {
                'session_id': sid, 'provider': 'codex', 'status': 'completed',
                'updated_at': 1.0, 'last_activity_at': 1.0,
            }
        self.assertEqual(followup_outbox.session_stamp(sid), '')
        self.assertEqual(followup_outbox.global_stamp(), '')
        self.assertEqual(followup_outbox.list_unlanded(sid), [])
        self.assertEqual(followup_outbox.reconcile(sid, [{'role': 'user', 'text': 'hi'}]), 0)
        self.assertIsNone(followup_outbox.update_state('req-missing', sid, state='failed', error='x'))
        self.assertEqual(followup_outbox.dismiss(sid, 'req-missing'), 'missing')
        status, body = self.harness.request('GET', f'/api/sessions/{sid}/followup')
        self.assertEqual(status, 200)
        self.assertEqual(body['outbox'], [])
        self.assertFalse(session_hosts.DB.exists(), 'read-only outbox calls must never create DB')

    def test_mobile_failed_followup_syncs_to_desktop_and_retry_replaces_and_auto_lands(self):
        antigravity_state.set_antigravity_transport_mode('cli', self.data)
        sid, native_id, _ = self._seed_agy_session()
        prompt_text = '但是现在的推广没有突出视频转菜谱的功能，会不会无法突出 APP 的所有特色功能'
        quote = {'role': 'assistant', 'text': '推广方案初稿如下'}

        # 1. Mobile uploads an image attachment
        up_status, up_body = self.harness.request(
            'POST', f'/api/sessions/{sid}/uploads', PNG_BYTES, content_type='image/png'
        )
        self.assertEqual(up_status, 201, up_body)
        image_id = up_body['image_id']

        stamp_before = core_events.content_stamp(self.harness.board, self.harness.board.sessions[sid])
        sig_before = events.board_signature(self.harness.board)

        # 2. Mobile sends follow-up; agy CLI fails immediately with Eligibility check failed
        started_runners = []

        class FakeCliRunner:
            def __init__(self, provider, **kwargs):
                self.provider = provider
                self.kwargs = kwargs
                self.native_session_id = None
                self.stop_requested = threading.Event()
                started_runners.append(self)

            def start(self):
                pass

            def interrupt(self):
                self.stop_requested.set()
                return True

        with patch.object(cli_turn_runner, 'build_antigravity_command', return_value=['agy', '-p', 'x']), \
                patch.object(cli_turn_runner, 'CliTurnRunner', FakeCliRunner):
            st, res = self.harness.request('POST', f'/api/sessions/{sid}/followup', {
                'prompt': prompt_text,
                'image_ids': [image_id],
                'quote': quote,
                'model': 'gemini-4-neon-high',
                'effort': 'high',
                'client_request_id': 'req-mobile-fail-001',
            })
        self.assertEqual(st, 202, res)
        stamp_delivered = core_events.content_stamp(self.harness.board, self.harness.board.sessions[sid])
        sig_delivered = events.board_signature(self.harness.board)
        self.assertNotEqual(stamp_delivered, stamp_before)
        self.assertNotEqual(sig_delivered, sig_before)

        # Simulate agy CLI failing immediately before writing USER_INPUT to transcript
        self.harness.board.update_followup(sid, status='failed', error='Eligibility check failed')
        stamp_failed = core_events.content_stamp(self.harness.board, self.harness.board.sessions[sid])
        sig_failed = events.board_signature(self.harness.board)
        self.assertNotEqual(stamp_failed, stamp_delivered)
        self.assertNotEqual(sig_failed, sig_delivered)

        # 3. Desktop fetches GET /followup and receives the exact failed outbox bubble
        st, desk_f = self.harness.request('GET', f'/api/sessions/{sid}/followup')
        self.assertEqual(st, 200)
        self.assertEqual(len(desk_f['outbox']), 1)
        item = desk_f['outbox'][0]
        self.assertEqual(item['requestId'], 'req-mobile-fail-001')
        self.assertEqual(item['text'], prompt_text)
        self.assertEqual(item['imageIds'], [image_id])
        self.assertEqual(item['images'], [{'url': f'/api/sessions/{sid}/uploads/{image_id}', 'alt': '图片 1'}])
        self.assertEqual(item['quote'], quote)
        self.assertEqual(item['model'], 'gemini-4-neon-high')
        self.assertEqual(item['effort'], 'high')
        self.assertEqual(item['state'], 'failed')
        self.assertEqual(item['stopped'], False)
        self.assertEqual(item['error'], 'Eligibility check failed')
        self.assertEqual(item['baselineCount'], 2)
        self.assertEqual(item['baselineMatches'], 0)

        # Reading messages must NOT auto-land a failed row (even if similar text appears without matching request_id)
        st, _ = self.harness.request('GET', f'/api/sessions/{sid}/messages')
        self.assertEqual(st, 200)
        st, desk_still = self.harness.request('GET', f'/api/sessions/{sid}/followup')
        self.assertEqual(len(desk_still['outbox']), 1)
        self.assertEqual(desk_still['outbox'][0]['state'], 'failed')

        # 4. Desktop clicks Retry -> posts with retry_of='req-mobile-fail-001', reusing image_ids & quote
        with patch.object(cli_turn_runner, 'build_antigravity_command', return_value=['agy', '-p', 'x']), \
                patch.object(cli_turn_runner, 'CliTurnRunner', FakeCliRunner):
            st, retry_res = self.harness.request('POST', f'/api/sessions/{sid}/followup', {
                'prompt': prompt_text,
                'image_ids': [image_id],
                'quote': quote,
                'model': 'gemini-4-neon-high',
                'effort': 'high',
                'client_request_id': 'req-desktop-retry-002',
                'retry_of': 'req-mobile-fail-001',
            })
        self.assertEqual(st, 202, retry_res)

        # 5. Mobile fetches GET /followup -> old failed bubble is GONE, retried bubble is delivered
        st, mob_f = self.harness.request('GET', f'/api/sessions/{sid}/followup')
        self.assertEqual(st, 200)
        self.assertEqual([x['requestId'] for x in mob_f['outbox']], ['req-desktop-retry-002'])
        self.assertEqual(mob_f['outbox'][0]['state'], 'delivered')
        self.assertEqual(mob_f['outbox'][0]['error'], '')

        # 6. CLI writes user message + assistant reply to bound child transcript -> auto-lands!
        child_native = 'c1c2c3c4-0000-4000-8000-000000000099'
        cli_continuations.bind_child(sid, 'antigravity', child_native, fork_msg_count=0, app_anchor_count=2, mode='handoff', cwd=str(self.workspace))
        self._write_agy_transcript(child_native, [
            {'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'content': prompt_text},
            {'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'content': '好，我来突出视频转菜谱功能。'},
        ])
        self.harness.board.update_followup(sid, status='completed', error=None)

        st, msg_data = self.harness.request('GET', f'/api/sessions/{sid}/messages')
        self.assertEqual(st, 200)
        self.assertTrue(any(m['role'] == 'user' and m['text'] == prompt_text for m in msg_data['messages']))

        # Outbox must now be empty (landed=1) on both devices
        st, mob_after = self.harness.request('GET', f'/api/sessions/{sid}/followup')
        self.assertEqual(st, 200)
        self.assertEqual(mob_after['outbox'], [])

    def test_queued_canceled_stopped_dismiss_and_board_restart_persistence(self):
        native_id = 'b1b2b3b4-0000-4000-8000-000000000002'
        sid = session_hosts.register('claude', native_id, str(self.workspace))
        now = time.time()
        with self.harness.board.lock:
            self.harness.board.sessions[sid] = {
                'session_id': sid,
                'provider': 'claude',
                'native_session_id': native_id,
                'title': 'Claude 任务',
                'cwd': str(self.workspace),
                'status': 'running',
                'turn_id': 'turn-live-1',
                'created_at': now,
                'updated_at': now,
                'last_activity_at': now,
                'observed_by_board': True,
            }

        # 1. Queue while Desktop App is running -> second device sees state='queued'
        st, res = self.harness.request('POST', f'/api/sessions/{sid}/followup', {
            'prompt': '等当前这轮结束帮我补单测',
            'client_request_id': 'req-claude-queue-1',
        })
        self.assertEqual(st, 202, res)
        self.assertTrue(res['queued'])

        st, f1 = self.harness.request('GET', f'/api/sessions/{sid}/followup')
        self.assertEqual(st, 200)
        self.assertEqual(len(f1['outbox']), 1)
        self.assertEqual(f1['outbox'][0]['state'], 'queued')

        # Active (queued) item cannot be dismissed
        st, bad = self.harness.request('POST', f'/api/sessions/{sid}/followup', {'dismiss': 'req-claude-queue-1'})
        self.assertEqual(st, 409, bad)

        # 2. Cancel queued follow-up -> both devices see state='canceled', stopped=False
        st, cancel_res = self.harness.request('POST', f'/api/sessions/{sid}/followup', {'cancel': True})
        self.assertEqual(st, 200, cancel_res)
        st, f2 = self.harness.request('GET', f'/api/sessions/{sid}/followup')
        self.assertEqual(f2['outbox'][0]['state'], 'canceled')
        self.assertFalse(f2['outbox'][0]['stopped'])

        # 3. Dismiss canceled item -> disappears across all devices
        st, dis = self.harness.request('POST', f'/api/sessions/{sid}/followup', {'dismiss': 'req-claude-queue-1'})
        self.assertEqual(st, 200, dis)
        self.assertEqual(dis['dismissed'], 'req-claude-queue-1')
        st, f3 = self.harness.request('GET', f'/api/sessions/{sid}/followup')
        self.assertEqual(f3['outbox'], [])

        # 4. Stop an active CLI follow-up -> state='canceled', stopped=True
        with self.harness.board.lock:
            self.harness.board.sessions[sid]['status'] = 'completed'

        class StoppableRunner:
            def __init__(self, *args, **kwargs):
                self.stop_requested = threading.Event()
                self.native_session_id = None

            def start(self):
                pass

            def interrupt(self):
                self.stop_requested.set()
                return True

        with patch.object(cli_turn_runner, 'build_claude_command', return_value=['claude', '-p', 'x']), \
                patch.object(cli_turn_runner, 'CliTurnRunner', StoppableRunner):
            st, res = self.harness.request('POST', f'/api/sessions/{sid}/followup', {
                'prompt': '跑一轮长任务',
                'client_request_id': 'req-claude-stop-2',
            })
            self.assertEqual(st, 202, res)
            st, stop_res = self.harness.request('POST', f'/api/sessions/{sid}/interrupt', {})
            self.assertEqual(st, 202, stop_res)
            self.assertIn('Claude CLI', stop_res['notice'])
            # Even if a late running heartbeat arrives while draining, outbox stays stopped
            self.harness.board.update_followup(sid, status='running')
            st, f4 = self.harness.request('GET', f'/api/sessions/{sid}/followup')
            self.assertEqual(f4['outbox'][0]['requestId'], 'req-claude-stop-2')
            self.assertEqual(f4['outbox'][0]['state'], 'canceled')
            self.assertTrue(f4['outbox'][0]['stopped'])
            self.assertEqual(f4['outbox'][0]['error'], '')
            # Runner final exit callback confirms failed+stopped -> still canceled+stopped
            self.harness.board.update_followup(sid, status='failed', stopped=True, error='已停止')
            st, f4b = self.harness.request('GET', f'/api/sessions/{sid}/followup')
            self.assertEqual(f4b['outbox'][0]['state'], 'canceled')
            self.assertTrue(f4b['outbox'][0]['stopped'])
            self.assertEqual(f4b['outbox'][0]['error'], '')

        # Dismiss stopped item so next send succeeds cleanly
        st, _ = self.harness.request('POST', f'/api/sessions/{sid}/followup', {'dismiss': 'req-claude-stop-2'})
        self.assertEqual(st, 200)

        # 5. Send a failed follow-up, then RESTART Board completely -> persists from SQLite!
        with self.harness.board.lock:
            self.harness.board.sessions[sid]['status'] = 'completed'
        with patch.object(cli_turn_runner, 'build_claude_command', return_value=['claude', '-p', 'x']), \
                patch.object(cli_turn_runner, 'CliTurnRunner', StoppableRunner):
            st, _ = self.harness.request('POST', f'/api/sessions/{sid}/followup', {
                'prompt': '重启后也要保留的失败追问',
                'client_request_id': 'req-persist-fail-3',
            })
        self.assertEqual(st, 202)
        self.harness.board.update_followup(sid, status='failed', error='CLI quota exceeded')

        # Spin up a fresh Board server instance (empty in-memory followups!)
        restarted = _BoardHarness(self.data)
        self.addCleanup(restarted.close)
        with restarted.board.lock:
            restarted.board.sessions[sid] = {
                'session_id': sid,
                'provider': 'claude',
                'native_session_id': native_id,
                'title': 'Claude 任务',
                'cwd': str(self.workspace),
                'status': 'completed',
                'created_at': now,
                'updated_at': now,
                'last_activity_at': now,
                'observed_by_board': True,
            }
        self.assertEqual(restarted.board.followups, {})
        st, after_restart = restarted.request('GET', f'/api/sessions/{sid}/followup')
        self.assertEqual(st, 200)
        self.assertEqual(len(after_restart['outbox']), 1)
        self.assertEqual(after_restart['outbox'][0]['requestId'], 'req-persist-fail-3')
        self.assertEqual(after_restart['outbox'][0]['text'], '重启后也要保留的失败追问')
        self.assertEqual(after_restart['outbox'][0]['state'], 'failed')
        self.assertEqual(after_restart['outbox'][0]['error'], 'CLI quota exceeded')

        # Dismiss via dismiss_request_id alias works too
        st, dis2 = restarted.request(
            'POST', f'/api/sessions/{sid}/followup', {'dismiss_request_id': 'req-persist-fail-3'}
        )
        self.assertEqual(st, 200, dis2)
        st, after_dis = restarted.request('GET', f'/api/sessions/{sid}/followup')
        self.assertEqual(after_dis['outbox'], [])

    def test_backward_compat_synthesis_from_in_memory_followup(self):
        sid = '01a13323-1f19-7ec2-af68-1fe2ce0cd6bf'
        now = time.time()
        with self.harness.board.lock:
            self.harness.board.sessions[sid] = {
                'session_id': sid, 'provider': 'codex', 'status': 'completed',
                'created_at': now, 'updated_at': now, 'last_activity_at': now,
            }
            self.harness.board.followups[sid] = {
                'provider': 'codex',
                'status': 'failed',
                'client_request_id': 'req-legacy-mem-1',
                'original_prompt': '内存中的历史失败追问',
                'error': 'app-server exited',
                'submitted_at': now - 5,
                'updated_at': now,
            }
        st, body = self.harness.request('GET', f'/api/sessions/{sid}/followup')
        self.assertEqual(st, 200)
        self.assertEqual(len(body['outbox']), 1)
        self.assertEqual(body['outbox'][0]['requestId'], 'req-legacy-mem-1')
        self.assertEqual(body['outbox'][0]['text'], '内存中的历史失败追问')
        self.assertEqual(body['outbox'][0]['state'], 'failed')
        self.assertEqual(body['outbox'][0]['error'], 'app-server exited')

        # Dismiss clears in-memory fallback cleanly without resurrecting
        st, _ = self.harness.request('POST', f'/api/sessions/{sid}/followup', {'dismiss': 'req-legacy-mem-1'})
        self.assertEqual(st, 200)
        st, body2 = self.harness.request('GET', f'/api/sessions/{sid}/followup')
        self.assertEqual(body2['outbox'], [])

    def test_codex_image_only_followup_and_auto_landing(self):
        sid = '01a13323-1f19-7ec2-af68-1fe2ce0cd6c0'
        now = time.time()
        with self.harness.board.lock:
            self.harness.board.sessions[sid] = {
                'session_id': sid, 'provider': 'codex', 'status': 'completed',
                'created_at': now, 'updated_at': now, 'last_activity_at': now,
            }
        up_st, up = self.harness.request('POST', f'/api/sessions/{sid}/uploads', PNG_BYTES, content_type='image/png')
        self.assertEqual(up_st, 201)
        image_id = up['image_id']

        with patch.object(codex_turns, 'AppServerBridge') as bridge_cls:
            st, res = self.harness.request('POST', f'/api/sessions/{sid}/followup', {
                'prompt': '',
                'image_ids': [image_id],
                'client_request_id': 'req-codex-img-only-1',
            })
        self.assertEqual(st, 202, res)
        bridge_cls.return_value.start.assert_called_once()

        st, f_before = self.harness.request('GET', f'/api/sessions/{sid}/followup')
        self.assertEqual(len(f_before['outbox']), 1)
        self.assertEqual(f_before['outbox'][0]['text'], '')
        self.assertEqual(f_before['outbox'][0]['imageIds'], [image_id])

        # Reconcile once an image-bearing user message lands in transcript
        landed = followup_outbox.reconcile(sid, [
            {'role': 'user', 'text': '', 'images': [{'url': f'/api/sessions/{sid}/uploads/{image_id}', 'alt': '图片 1'}]}
        ])
        self.assertEqual(landed, 1)
        st, f_after = self.harness.request('GET', f'/api/sessions/{sid}/followup')
        self.assertEqual(f_after['outbox'], [])

    def test_trae_followup_outbox_sync_and_dismiss(self):
        native_id = 'a1b2c3d4e5f6a1b2c3d4e5f6'
        sid = session_hosts.register('trae', native_id, str(self.workspace))
        now = time.time()
        with self.harness.board.lock:
            self.harness.board.sessions[sid] = {
                'session_id': sid,
                'provider': 'trae',
                'native_session_id': native_id,
                'title': 'TRAE 会话',
                'cwd': str(self.workspace),
                'status': 'completed',
                'created_at': now,
                'updated_at': now,
                'last_activity_at': now,
            }
        import trae_native_bridge
        with patch.object(trae_native_bridge, 'TraeNativeBridge') as bridge_cls:
            st, res = self.harness.request('POST', f'/api/sessions/{sid}/followup', {
                'prompt': 'TRAE 跨端追问',
                'client_request_id': 'req-trae-sync-1',
            })
        self.assertEqual(st, 202, res)
        bridge_cls.return_value.start.assert_called_once()
        st, f1 = self.harness.request('GET', f'/api/sessions/{sid}/followup')
        self.assertEqual(len(f1['outbox']), 1)
        self.assertEqual(f1['outbox'][0]['state'], 'delivered')

        self.harness.board.update_followup(sid, status='waiting_relay', not_sent=True)
        st, f2 = self.harness.request('GET', f'/api/sessions/{sid}/followup')
        self.assertEqual(f2['outbox'][0]['state'], 'queued')

        self.harness.board.update_followup(sid, status='failed', error='TRAE relay offline')
        st, f3 = self.harness.request('GET', f'/api/sessions/{sid}/followup')
        self.assertEqual(f3['outbox'][0]['state'], 'failed')
        self.assertEqual(f3['outbox'][0]['error'], 'TRAE relay offline')

        st, dis = self.harness.request('POST', f'/api/sessions/{sid}/followup', {'dismiss': 'req-trae-sync-1'})
        self.assertEqual(st, 200, dis)
        st, f4 = self.harness.request('GET', f'/api/sessions/{sid}/followup')
        self.assertEqual(f4['outbox'], [])

    def test_transcript_since_prefix_sig_detects_earlier_cli_splice_and_utf16_emojis(self):
        # Original 6-message Desktop App timeline cached by a second device
        cached_messages = [
            {'role': 'user', 'text': '你好🚀'},
            {'role': 'assistant', 'reply_source': 'app', 'phase': 'final_answer', 'text': '收到'},
            {'role': 'user', 'text': '第二步'},
            {'role': 'assistant', 'reply_source': 'app', 'phase': 'final_answer', 'text': '完成第二步'},
            {'role': 'user', 'text': '第三步'},
            {'role': 'assistant', 'reply_source': 'app', 'phase': 'final_answer', 'text': '完成第三步'},
        ]
        # Verify UTF-16 code unit length for emoji 🚀 (2 UTF-16 units, so '你好🚀' -> 4)
        self.assertEqual(
            transcripts.transcript_prefix_sig(cached_messages[:2]),
            '2:6:u,aaf',
        )

        # Normal append at tail: prefix_sig matches cached_messages[:start]
        appended = cached_messages + [
            {'role': 'user', 'text': '第四步'},
            {'role': 'assistant', 'reply_source': 'cli', 'phase': 'final_answer', 'text': '完成第四步'},
        ]
        normal_slice = core_transcripts.transcript_since({'messages': appended, 'revision': 8}, '6')
        self.assertEqual(normal_slice['start'], 4)
        self.assertEqual(normal_slice['prefix_sig'], transcripts.transcript_prefix_sig(cached_messages[:4]))

        # CLI continuation spliced at anchor=2 (BEFORE start=4!): prefix_sig MUST mismatch!
        spliced = cached_messages[:2] + [
            {'role': 'user', 'text': 'CLI 续写', 'via_cli': True},
            {'role': 'assistant', 'reply_source': 'cli', 'phase': 'final_answer', 'text': 'CLI 回复', 'via_cli': True},
        ] + cached_messages[2:]
        spliced_slice = core_transcripts.transcript_since({'messages': spliced, 'revision': 8}, '6')
        self.assertEqual(spliced_slice['start'], 4)
        self.assertNotEqual(
            spliced_slice['prefix_sig'],
            transcripts.transcript_prefix_sig(cached_messages[:4]),
            'splicing earlier than `start` must change prefix_sig to force full reload',
        )

        # Full response (no `since` or `since > len`) must omit `start` and `prefix_sig`
        full = core_transcripts.transcript_since({'messages': spliced, 'revision': 8}, '')
        self.assertNotIn('start', full)
        self.assertNotIn('prefix_sig', full)

    def test_formatted_transcript_cache_hits_and_invalidates_across_all_hosts(self):
        from tatai.hosts.antigravity import transcript as agy_transcript
        from tatai.hosts.claude import transcript as claude_transcript
        from tatai.hosts.codex import transcript as codex_transcript

        board = self.harness.board
        now = time.time()

        # 1) Claude transcript cache hit + open_turn flip + append invalidation + continuation invalidation
        c_native = '11111111-2222-4333-8444-555555555555'
        c_sid = session_hosts.register('claude', c_native, str(self.workspace))
        c_path = self.claude_projects / f'{c_native}.jsonl'
        c_rows = [
            {'type': 'user', 'entrypoint': 'claude-desktop', 'timestamp': '2026-11-26T00:00:01Z',
             'message': {'role': 'user', 'content': '第一轮 Claude 提问'}},
            {'type': 'assistant', 'entrypoint': 'claude-desktop', 'timestamp': '2026-11-26T00:00:02Z',
             'message': {'role': 'assistant', 'id': 'cm1', 'content': [{'type': 'text', 'text': '第一轮 Claude 回复'}]}},
        ]
        c_path.write_text(''.join(json.dumps(r) + '\n' for r in c_rows), encoding='utf-8')
        with board.lock:
            board.sessions[c_sid] = {
                'session_id': c_sid, 'provider': 'claude', 'native_session_id': c_native,
                'cwd': str(self.workspace), 'status': 'completed', 'created_at': now, 'updated_at': now,
                'last_activity_at': now, 'observed_by_board': True,
            }
            board.claude_transcripts[c_sid] = c_path

        with patch.object(claude_transcript, 'capture_images', wraps=claude_transcript.capture_images) as cap_spy, \
                patch.object(claude_sessions, 'with_phases', wraps=claude_sessions.with_phases) as ph_spy:
            first = claude_transcript.read_claude_transcript(board, c_sid)
            self.assertEqual(len(first['messages']), 2)
            self.assertEqual(cap_spy.call_count, 2)
            self.assertEqual(ph_spy.call_count, 1)

            second = claude_transcript.read_claude_transcript(board, c_sid)
            self.assertEqual(second, first)
            self.assertEqual(cap_spy.call_count, 2, 'warm Claude transcript read must hit formatted cache')
            self.assertEqual(ph_spy.call_count, 1, 'warm Claude transcript read must reuse phased cache')

            with board.lock:
                board.sessions[c_sid]['status'] = 'running'
            running_res = claude_transcript.read_claude_transcript(board, c_sid)
            self.assertEqual(cap_spy.call_count, 2, 'open_turn flip must NOT re-format messages')
            self.assertEqual(ph_spy.call_count, 2)
            self.assertEqual(running_res['messages'][-1]['phase'], 'commentary')
            claude_transcript.read_claude_transcript(board, c_sid)
            self.assertEqual(ph_spy.call_count, 2)

            with c_path.open('a', encoding='utf-8') as out:
                out.write(json.dumps({
                    'type': 'user', 'entrypoint': 'claude-desktop', 'timestamp': '2026-11-26T00:00:05Z',
                    'message': {'role': 'user', 'content': '第二轮追加'},
                }) + '\n')
            after_append = claude_transcript.read_claude_transcript(board, c_sid)
            self.assertEqual(len(after_append['messages']), 3)
            self.assertEqual(after_append['messages'][-1]['text'], '第二轮追加')

            child_cli = '66666666-2222-4333-8444-555555555555'
            child_dir = self.claude_projects / 'proj'
            child_dir.mkdir(parents=True, exist_ok=True)
            child_path = child_dir / f'{child_cli}.jsonl'
            child_path.write_text(json.dumps({
                'type': 'user', 'entrypoint': 'cli', 'timestamp': '2026-11-26T00:00:06Z',
                'message': {'role': 'user', 'content': 'CLI 续写内容'},
            }) + '\n', encoding='utf-8')
            cli_continuations.bind_child(c_sid, 'claude', child_cli, fork_msg_count=0, app_anchor_count=2, cwd=str(self.workspace))
            with_cont = claude_transcript.read_claude_transcript(board, c_sid)
            self.assertEqual(len(with_cont['messages']), 4)
            self.assertTrue(any(m['text'] == 'CLI 续写内容' for m in with_cont['messages']))

        # 2) Antigravity transcript cache hit + append invalidation
        agy_sid, agy_native, agy_path = self._seed_agy_session('a1b2c3d4-0000-4000-8000-000000000099')
        with patch.object(agy_transcript, 'capture_images', wraps=agy_transcript.capture_images) as cap_spy, \
                patch.object(antigravity_sessions, 'with_phases', wraps=antigravity_sessions.with_phases) as ph_spy:
            a1 = agy_transcript.read_antigravity_transcript(board, agy_sid)
            self.assertEqual(len(a1['messages']), 2)
            self.assertEqual(cap_spy.call_count, 2)
            self.assertEqual(ph_spy.call_count, 1)
            a2 = agy_transcript.read_antigravity_transcript(board, agy_sid)
            self.assertEqual(a2, a1)
            self.assertEqual(cap_spy.call_count, 2, 'warm Antigravity transcript read must hit formatted cache')
            self.assertEqual(ph_spy.call_count, 1)
            with agy_path.open('a', encoding='utf-8') as out:
                out.write(json.dumps({
                    'step_index': 2, 'status': 'DONE', 'created_at': '2026-11-26T00:00:10Z',
                    'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'content': 'AGY 新消息',
                }) + '\n')
            a3 = agy_transcript.read_antigravity_transcript(board, agy_sid)
            self.assertEqual(len(a3['messages']), 3)
            self.assertEqual(a3['messages'][-1]['text'], 'AGY 新消息')

        # 3) Codex transcript cache hit + inline image registration + append invalidation
        codex_sid = '01a13466-d540-77d1-aa45-31a91ffb6799'
        shot = self.workspace / 'shot.png'
        shot.write_bytes(PNG_BYTES)
        codex_path = self.root / 'codex_rollout.jsonl'
        codex_path.write_text(''.join(json.dumps(r) + '\n' for r in [
            {'type': 'response_item', 'timestamp': '2026-11-26T00:00:01Z',
             'payload': {'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': '看图'}]}},
            {'type': 'response_item', 'timestamp': '2026-11-26T00:00:02Z',
             'payload': {'type': 'message', 'role': 'assistant', 'phase': 'final_answer',
                         'content': [{'type': 'output_text', 'text': '图在这里 ![s](shot.png)'}]}},
        ]), encoding='utf-8')
        with board.lock:
            board.sessions[codex_sid] = {
                'session_id': codex_sid, 'provider': 'codex', 'cwd': str(self.workspace),
                'status': 'completed', 'created_at': now, 'updated_at': now, 'last_activity_at': now,
                'observed_by_board': True,
            }
            board.rollout_paths[codex_sid] = codex_path
        with patch.object(codex_transcript, 'capture_images', wraps=codex_transcript.capture_images) as cap_spy:
            x1 = codex_transcript._read_codex_transcript(board, codex_sid)
            self.assertEqual(len(x1['messages']), 2)
            self.assertEqual(cap_spy.call_count, 2)
            x2 = codex_transcript._read_codex_transcript(board, codex_sid)
            self.assertEqual(x2, x1)
            self.assertEqual(cap_spy.call_count, 2, 'warm Codex transcript read must hit formatted cache')
            board.transcripts.pop(codex_sid, None)
            self.assertEqual(codex_transcript._read_codex_transcript(board, codex_sid), x1)
            self.assertEqual(cap_spy.call_count, 4, 'evicted image index must be rebuilt')
            self.assertEqual(core_transcripts.read_transcript_image(board, codex_sid, 1, 0), ('image/png', PNG_BYTES))
            with codex_path.open('a', encoding='utf-8') as out:
                out.write(json.dumps({
                    'type': 'response_item', 'timestamp': '2026-11-26T00:00:03Z',
                    'payload': {'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': '继续 Codex'}]},
                }) + '\n')
            x3 = codex_transcript._read_codex_transcript(board, codex_sid)
            self.assertEqual(len(x3['messages']), 3)
            self.assertEqual(x3['messages'][-1]['text'], '继续 Codex')

    def test_outbox_unlanded_cache_and_read_transcript_skip(self):
        sid, _, _ = self._seed_agy_session('a1b2c3d4-0000-4000-8000-000000000088')
        with patch.object(followup_outbox, 'reconcile', wraps=followup_outbox.reconcile) as rec_spy:
            core_transcripts.read_transcript(self.harness.board, sid)
            self.assertEqual(rec_spy.call_count, 0, 'read_transcript must skip reconcile when session has no unlanded outbox')

        followup_outbox.upsert('req-cache-1', sid, 'antigravity', '缓存测试消息', state='delivered', now=1000.0)
        self.assertTrue(followup_outbox.has_unlanded(sid))

        first_map = followup_outbox.list_unlanded_by_session()
        self.assertIn(sid, first_map)
        self.assertEqual(first_map[sid][0]['requestId'], 'req-cache-1')
        with patch.object(followup_outbox, '_readonly_rows', wraps=followup_outbox._readonly_rows) as sql_spy:
            second_map = followup_outbox.list_unlanded_by_session()
            listed = followup_outbox.list_unlanded(sid)
            self.assertEqual(sql_spy.call_count, 0, 'warm unlanded outbox lookups must avoid SQLite queries')
            self.assertEqual(second_map[sid][0]['text'], '缓存测试消息')
            self.assertEqual(listed[0]['requestId'], 'req-cache-1')

        with sqlite3.connect(str(session_hosts.DB)) as db:
            db.execute("UPDATE board_outbox SET state='failed', error='ext err', updated_at=1005.0 WHERE request_id='req-cache-1'")
            db.commit()
        refreshed = followup_outbox.list_unlanded_by_session()
        self.assertEqual(refreshed[sid][0]['state'], 'failed')
        self.assertEqual(refreshed[sid][0]['error'], 'ext err')

        self.assertEqual(followup_outbox.dismiss(sid, 'req-cache-1'), 'dismissed')
        self.assertFalse(followup_outbox.has_unlanded(sid))
        self.assertNotIn(sid, followup_outbox.list_unlanded_by_session())

    def test_instant_send_and_sync_payloads_and_sse_ping(self):
        antigravity_state.set_antigravity_transport_mode('cli', self.data)
        sid, _, path = self._seed_agy_session('a1b2c3d4-0000-4000-8000-000000000077')

        class FakeCliRunner:
            def __init__(self, provider, **kwargs):
                self.provider = provider
                self.native_session_id = None
                self.stop_requested = threading.Event()
            def start(self):
                pass
            def interrupt(self):
                self.stop_requested.set()
                return True

        with patch.object(cli_turn_runner, 'build_antigravity_command', return_value=['agy', '-p', 'x']), \
                patch.object(cli_turn_runner, 'CliTurnRunner', FakeCliRunner):
            st, res = self.harness.request('POST', f'/api/sessions/{sid}/followup', {
                'prompt': '桌面端刚发的即时消息',
                'client_request_id': 'req-instant-sync-001',
            })
        self.assertEqual(st, 202, res)
        self.assertIn('followup', res)
        self.assertIn('outbox', res)
        self.assertEqual(res['followup']['client_request_id'], 'req-instant-sync-001')
        self.assertEqual(len(res['outbox']), 1)
        self.assertEqual(res['outbox'][0]['text'], '桌面端刚发的即时消息')

        st_s, s_body = self.harness.request('GET', '/api/sessions')
        self.assertEqual(st_s, 200)
        row = next(x for x in s_body['sessions'] if x['session_id'] == sid)
        self.assertIn('pending_outbox', row)
        self.assertEqual(len(row['pending_outbox']), 1)
        self.assertEqual(row['pending_outbox'][0]['requestId'], 'req-instant-sync-001')

        st_m, m_body = self.harness.request('GET', f'/api/sessions/{sid}/messages')
        self.assertEqual(st_m, 200)
        self.assertIn('followup', m_body)
        self.assertIn('outbox', m_body)
        self.assertEqual(m_body['followup']['client_request_id'], 'req-instant-sync-001')
        self.assertEqual(len(m_body['outbox']), 1)

        with path.open('a', encoding='utf-8') as out:
            out.write(json.dumps({
                'step_index': 2, 'status': 'DONE', 'created_at': '2026-11-26T00:00:20Z',
                'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'content': '桌面端刚发的即时消息',
            }) + '\n')
        st_m2, m_body2 = self.harness.request('GET', f'/api/sessions/{sid}/messages')
        self.assertEqual(st_m2, 200)
        self.assertEqual(m_body2['outbox'], [])
        st_s2, s_body2 = self.harness.request('GET', '/api/sessions')
        self.assertEqual(st_s2, 200)
        row2 = next(x for x in s_body2['sessions'] if x['session_id'] == sid)
        self.assertNotIn('pending_outbox', row2)

        with patch.object(web_handler, 'EVENT_STREAM_SECONDS', 0.6), patch.object(web_handler, 'EVENT_PING', 0.15):
            st_ev, _, ev_raw = self.harness.request_raw('GET', '/api/events')
        self.assertEqual(st_ev, 200)
        ev_text = ev_raw.decode('utf-8')
        self.assertIn(': ping\n\n', ev_text)
        self.assertIn('event: ping\ndata: {}\n\n', ev_text)

    def test_dispatch_antigravity_sidecar_wakes_app_asynchronously(self):
        sid, _, _ = self._seed_agy_session('a1b2c3d4-0000-4000-8000-000000000066')
        wake_started = threading.Event()
        wake_finished = threading.Event()

        def slow_wake(*args, **kwargs):
            wake_started.set()
            time.sleep(0.35)
            wake_finished.set()
            return True

        spec = {
            'provider': 'antigravity',
            'transport': 'app_sidecar',
            'request_id': 'req-async-wake-1',
            'prompt': 'hi',
            'clean_prompt': 'hi',
            'image_paths': [],
        }
        with patch.object(antigravity_app, 'ANTIGRAVITY_WAKE_ENABLED', True), \
                patch.object(antigravity_app, 'direct_bridge_available', return_value=False), \
                patch.object(antigravity_app, 'wake_antigravity_app', side_effect=slow_wake):
            t0 = time.monotonic()
            antigravity_app.dispatch_antigravity_sidecar_followup(self.harness.board, sid, spec)
            elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 0.2, f'dispatch must not block on wake_antigravity_app (took {elapsed:.3f}s)')
        self.assertTrue(wake_started.wait(1.0), 'wake_antigravity_app must be launched on background thread')
        self.assertTrue(wake_finished.wait(1.5))

    def test_conditional_http_gzip_on_send_json(self):
        sid, _, path = self._seed_agy_session('a1b2c3d4-0000-4000-8000-000000000055')
        with path.open('a', encoding='utf-8') as out:
            out.write(json.dumps({
                'step_index': 2, 'status': 'DONE', 'created_at': '2026-11-26T00:00:30Z',
                'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'content': '测试压缩内容 ' * 400,
            }, ensure_ascii=False) + '\n')

        st, hdrs, raw = self.harness.request_raw('GET', f'/api/sessions/{sid}/messages', headers={'Accept-Encoding': 'gzip, deflate'})
        self.assertEqual(st, 200)
        self.assertEqual(hdrs.get('Content-Encoding'), 'gzip')
        self.assertIn('Accept-Encoding', hdrs.get('Vary', ''))
        decompressed = json.loads(gzip.decompress(raw))
        self.assertEqual(len(decompressed['messages']), 3)
        self.assertLess(len(raw), len(json.dumps(decompressed, ensure_ascii=False).encode('utf-8')))

        st_q, hdrs_q, raw_q = self.harness.request_raw('GET', f'/api/sessions/{sid}/messages', headers={'Accept-Encoding': 'br, gzip;q=0.5'})
        self.assertEqual(st_q, 200)
        self.assertEqual(hdrs_q.get('Content-Encoding'), 'gzip')
        self.assertEqual(len(json.loads(gzip.decompress(raw_q))['messages']), 3)

        for ae in ('identity', 'gzip;q=0', 'deflate, br'):
            st_u, hdrs_u, raw_u = self.harness.request_raw('GET', f'/api/sessions/{sid}/messages', headers={'Accept-Encoding': ae})
            self.assertEqual(st_u, 200)
            self.assertIsNone(hdrs_u.get('Content-Encoding'), f'must not gzip for Accept-Encoding={ae!r}')
            self.assertIn('Accept-Encoding', hdrs_u.get('Vary', ''))
            self.assertEqual(len(json.loads(raw_u)['messages']), 3)

        st_sm, hdrs_sm, raw_sm = self.harness.request_raw('GET', f'/api/sessions/{sid}/followup', headers={'Accept-Encoding': 'gzip'})
        self.assertEqual(st_sm, 200)
        self.assertIsNone(hdrs_sm.get('Content-Encoding'))
        self.assertIn('Accept-Encoding', hdrs_sm.get('Vary', ''))
        self.assertIn('outbox', json.loads(raw_sm))

    def test_synthetic_outbox_baseline_count_uses_submitted_at_timestamp(self):
        sid = '01a13323-1f19-7ec2-af68-1fe2ce0cd6c9'
        ts = 1775037720.0  # 2026-04-01T10:02:00Z
        state_snap = {
            'provider': 'codex',
            'status': 'failed',
            'client_request_id': 'req-synth-ts-1',
            'original_prompt': '早前的失败追问',
            'error': 'app-server exited',
            'submitted_at': ts,
            'updated_at': ts + 2.0,
        }
        messages_with_newer = [
            {'role': 'user', 'text': 'turn 1', 'timestamp': '2026-04-01T10:00:00.123456789Z'},
            {'role': 'assistant', 'phase': 'final_answer', 'text': 'reply 1', 'timestamp': '2026-04-01T10:02:00.300Z'},
            {'role': 'user', 'text': 'turn 2', 'timestamp': '2026-04-01T10:02:00.800Z'},
            {'role': 'assistant', 'phase': 'final_answer', 'text': 'reply 2', 'timestamp': '2026-04-01T10:06:00Z'},
        ]
        items = core_outbox.build_session_outbox(
            self.harness.board, sid, state_snap, messages=messages_with_newer
        )
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]['baselineCount'], 2)

        # All messages before submitted_at -> full length
        items_all_before = core_outbox.build_session_outbox(
            self.harness.board, sid, state_snap, messages=messages_with_newer[:2]
        )
        self.assertEqual(items_all_before[0]['baselineCount'], 2)

        # Messages without timestamps -> fallback to len(messages)
        no_ts_messages = [
            {'role': 'user', 'text': 'turn 1'},
            {'role': 'assistant', 'phase': 'final_answer', 'text': 'reply 1'},
            {'role': 'user', 'text': 'turn 2'},
        ]
        items_no_ts = core_outbox.build_session_outbox(
            self.harness.board, sid, state_snap, messages=no_ts_messages
        )
        self.assertEqual(items_no_ts[0]['baselineCount'], 3)

    def test_readonly_rows_disk_io_error_falls_back_to_immutable_and_empty(self):
        sid = '01a13323-1f19-7ec2-af68-1fe2ce0cd6d0'
        child_native = '22222222-2222-4222-8222-222222222222'
        followup_outbox.upsert(
            'req-disk-ro-1',
            sid,
            'claude',
            '检查磁盘异常只读回退',
            state='delivered',
            now=1700000100.0,
        )
        cli_continuations.bind_child(
            sid,
            'claude',
            child_native,
            fork_msg_count=2,
            app_anchor_count=2,
            cwd=str(self.workspace),
        )
        # Checkpoint WAL into the main SQLite file so immutable mode sees committed rows.
        with sqlite3.connect(str(session_hosts.DB)) as db:
            db.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        close_pooled_connections(session_hosts.DB)

        real_connect = sqlite3.connect
        uri_calls = []

        def fail_normal_allow_immutable(target, *args, **kwargs):
            if kwargs.get('uri') and 'mode=ro&immutable=1' in str(target):
                uri_calls.append(str(target))
                return real_connect(target, *args, **kwargs)
            raise sqlite3.OperationalError('disk I/O error')

        with patch.object(followup_outbox.sqlite3, 'connect', side_effect=fail_normal_allow_immutable):
            outbox_rows = followup_outbox._readonly_rows(
                'SELECT request_id, state FROM board_outbox WHERE request_id=?',
                ('req-disk-ro-1',),
            )
        self.assertEqual(len(outbox_rows), 1)
        self.assertEqual(outbox_rows[0]['request_id'], 'req-disk-ro-1')

        with patch.object(cli_continuations.sqlite3, 'connect', side_effect=fail_normal_allow_immutable):
            cont_rows = cli_continuations._readonly_rows(
                'SELECT root_session_id, active_cli_id FROM cli_continuations WHERE root_session_id=?',
                (sid,),
            )
        self.assertEqual(len(cont_rows), 1)
        self.assertEqual(cont_rows[0]['active_cli_id'], child_native)
        self.assertEqual(len(uri_calls), 2)
        self.assertTrue(all('mode=ro&immutable=1' in u for u in uri_calls))

        # When both normal connect and immutable retry fail, return [] gracefully without raising.
        for err in (
            sqlite3.OperationalError('disk I/O error'),
            sqlite3.OperationalError('database or disk is full'),
            sqlite3.OperationalError('unable to open database file'),
        ):
            with patch.object(followup_outbox.sqlite3, 'connect', side_effect=err):
                self.assertEqual(
                    followup_outbox._readonly_rows('SELECT * FROM board_outbox'),
                    [],
                )
            with patch.object(cli_continuations.sqlite3, 'connect', side_effect=err):
                self.assertEqual(
                    cli_continuations._readonly_rows('SELECT * FROM cli_continuations'),
                    [],
                )

        # Immutable fallback raising OSError also degrades to [].
        def fail_normal_oserror_immutable(target, *args, **kwargs):
            if 'mode=ro&immutable=1' in str(target):
                raise OSError(28, 'No space left on device')
            raise sqlite3.OperationalError('disk I/O error')

        with patch.object(followup_outbox.sqlite3, 'connect', side_effect=fail_normal_oserror_immutable):
            self.assertEqual(followup_outbox._readonly_rows('SELECT * FROM board_outbox'), [])
        with patch.object(cli_continuations.sqlite3, 'connect', side_effect=fail_normal_oserror_immutable):
            self.assertEqual(cli_continuations._readonly_rows('SELECT * FROM cli_continuations'), [])

        with patch.object(followup_outbox.sqlite3, 'connect', side_effect=OSError(28, 'No space left on device')):
            self.assertEqual(followup_outbox._readonly_rows('SELECT * FROM board_outbox'), [])

        # Non-I/O OperationalError (e.g. bad SQL) still raises rather than being swallowed.
        with self.assertRaises(sqlite3.OperationalError):
            followup_outbox._readonly_rows('SELECT nonexistent_col FROM board_outbox')
        with self.assertRaises(sqlite3.OperationalError):
            cli_continuations._readonly_rows('SELECT nonexistent_col FROM cli_continuations')

        # Best-effort outbox sync returns False instead of crashing when disk writes fail.
        for write_err in (
            sqlite3.OperationalError('disk I/O error'),
            sqlite3.OperationalError('database or disk is full'),
            OSError(28, 'No space left on device'),
        ):
            with patch.object(followup_outbox, '_writable_db', side_effect=write_err):
                res = followup_outbox.sync_from_followup(
                    sid, 'req-disk-ro-1', status='failed', error='disk I/O error'
                )
                self.assertIs(res, False)

    def test_update_followup_survives_sqlite_disk_io_error_and_formats_friendly_error(self):
        sid = '01a13323-1f19-7ec2-af68-1fe2ce0cd6d1'
        native_id = '33333333-3333-4333-8333-333333333333'
        board = self.harness.board
        with board.lock:
            board.sessions[sid] = {
                'session_id': sid,
                'provider': 'claude',
                'native_session_id': native_id,
                'title': '低磁盘恢复测试',
                'cwd': str(self.workspace),
                'status': 'running',
                'updated_at': time.time(),
            }
            board.followups[sid] = {
                'session_id': sid,
                'provider': 'claude',
                'status': 'running',
                'client_request_id': 'req-disk-fail-1',
                'original_prompt': '跑完测试',
                'submitted_at': time.time(),
                'updated_at': time.time(),
            }

        with (
            patch.object(
                followup_outbox,
                'sync_from_followup',
                side_effect=sqlite3.OperationalError('disk I/O error'),
            ),
            patch.object(
                cli_continuations,
                'active_native_id',
                side_effect=sqlite3.OperationalError('disk I/O error'),
            ),
        ):
            board.update_followup(sid, status='failed', error='disk I/O error')

        expected = '磁盘空间不足或读写异常（disk I/O error），请清理本机磁盘空间后重试'
        self.assertEqual(board.followups[sid]['status'], 'failed')
        self.assertEqual(board.followups[sid]['error'], expected)
        self.assertIn('磁盘空间不足', board.followups[sid]['error'])
        self.assertEqual(board.sessions[sid]['last_error'], expected)
        self.assertIn('磁盘空间不足', board.sessions[sid]['last_error'])

        # Friendly formatting covers database/disk full and ENOSPC, and is idempotent.
        self.assertEqual(
            cli_turn_runner._friendly_turn_error('database or disk is full'),
            '磁盘空间不足或读写异常（database or disk is full），请清理本机磁盘空间后重试',
        )
        self.assertEqual(
            cli_turn_runner._friendly_turn_error('[Errno 28] No space left on device'),
            '磁盘空间不足或读写异常（[Errno 28] No space left on device），请清理本机磁盘空间后重试',
        )
        self.assertEqual(cli_turn_runner._friendly_turn_error(expected), expected)
        self.assertEqual(cli_turn_runner._friendly_turn_error('plain error'), 'plain error')

        # Reproducing the CliTurnRunner production crash: Popen/on_change failure with disk I/O error
        # must never leave an uncaught exception in CliTurnRunner.run().
        runner = cli_turn_runner.CliTurnRunner(
            'claude',
            root_session_id=sid,
            cwd=str(self.workspace),
            command=['claude', '-p', '--', 'hi'],
            on_change=board.update_followup,
            popen=lambda *a, **k: (_ for _ in ()).throw(sqlite3.OperationalError('disk I/O error')),
        )
        with (
            patch.object(
                followup_outbox,
                'sync_from_followup',
                side_effect=sqlite3.OperationalError('disk I/O error'),
            ),
            patch.object(
                cli_continuations,
                'active_native_id',
                side_effect=sqlite3.OperationalError('disk I/O error'),
            ),
        ):
            runner.run()
        self.assertTrue(runner.completed)
        self.assertEqual(board.followups[sid]['error'], expected)

        # Even if on_change itself raises inside the except handler, CliTurnRunner never crashes.
        always_fail_runner = cli_turn_runner.CliTurnRunner(
            'claude',
            root_session_id=sid,
            cwd=str(self.workspace),
            command=['claude', '-p', '--', 'hi'],
            on_change=lambda *a, **k: (_ for _ in ()).throw(sqlite3.OperationalError('disk I/O error')),
            popen=lambda *a, **k: (_ for _ in ()).throw(sqlite3.OperationalError('disk I/O error')),
        )
        always_fail_runner.run()
        self.assertTrue(always_fail_runner.completed)

        # persist_observed in Tatai also survives SQLite disk I/O errors during update_followup.
        with patch.object(
            board,
            'save_observed_sessions',
            side_effect=sqlite3.OperationalError('disk I/O error'),
        ):
            board.update_followup(sid, status='failed', error='database or disk is full')
        self.assertEqual(
            board.followups[sid]['error'],
            '磁盘空间不足或读写异常（database or disk is full），请清理本机磁盘空间后重试',
        )

    def test_messages_incremental_unchanged_fast_path(self):
        from urllib.parse import quote
        sid, _, path = self._seed_agy_session('a1b2c3d4-0000-4000-8000-000000000077')
        st0, full = self.harness.request('GET', f'/api/sessions/{sid}/messages')
        self.assertEqual(st0, 200)
        count = len(full['messages'])
        self.assertGreaterEqual(count, 2)
        rev = full['revision']
        stamp = full['stamp']
        self.assertTrue(stamp)

        # Matching since + rev + stamp returns 0-message unchanged payload while keeping metadata
        st1, unchanged = self.harness.request(
            'GET',
            f'/api/sessions/{sid}/messages?since={count}&rev={rev}&stamp={quote(str(stamp))}',
        )
        self.assertEqual(st1, 200)
        self.assertTrue(unchanged.get('unchanged'))
        self.assertEqual(unchanged['messages'], [])
        self.assertEqual(unchanged['start'], count)
        self.assertEqual(unchanged['total'], count)
        self.assertEqual(unchanged['revision'], rev)
        self.assertEqual(unchanged['stamp'], stamp)
        self.assertIn('outbox', unchanged)

        # Missing stamp must NOT claim unchanged (safety against in-place text edits)
        st_no_stamp, no_stamp = self.harness.request(
            'GET',
            f'/api/sessions/{sid}/messages?since={count}&rev={rev}',
        )
        self.assertEqual(st_no_stamp, 200)
        self.assertFalse(no_stamp.get('unchanged'))
        self.assertGreater(len(no_stamp['messages']), 0)

        # Appending a new turn returns ONLY the incremental delta, not the full history
        with path.open('a', encoding='utf-8') as out:
            out.write(json.dumps({
                'step_index': 2, 'status': 'DONE', 'created_at': '2026-11-26T00:01:00Z',
                'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'content': '第二轮追问',
            }, ensure_ascii=False) + '\n')
            out.write(json.dumps({
                'step_index': 3, 'status': 'DONE', 'created_at': '2026-11-26T00:01:05Z',
                'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'content': '第二轮回复',
            }, ensure_ascii=False) + '\n')
        st2, delta = self.harness.request(
            'GET',
            f'/api/sessions/{sid}/messages?since={count}&rev={rev}&stamp={quote(str(stamp))}',
        )
        self.assertEqual(st2, 200)
        self.assertFalse(delta.get('unchanged'))
        self.assertEqual(delta['total'], count + 2)
        self.assertIn('第二轮回复', [m.get('text') for m in delta['messages']])

    def test_ui_preferences_computer_order_persistence_and_lww(self):
        st0, body0 = self.harness.request('GET', '/api/ui-preferences')
        self.assertEqual(st0, 200)
        self.assertEqual(body0['computer_order'], [])
        self.assertEqual(body0['computer_order_updated_at'], 0)

        seq_before = getattr(self.harness.board, 'event_seq', 0)
        st1, body1 = self.harness.request('POST', '/api/ui-preferences', {
            'computer_order': ['agent-mini-2', 'agent-work-1', 'agent-mini-2'],
            'computer_order_updated_at': 2000,
        })
        self.assertEqual(st1, 200)
        self.assertTrue(body1['ok'])
        self.assertTrue(body1['updated'])
        self.assertEqual(body1['computer_order'], ['agent-mini-2', 'agent-work-1'])
        self.assertEqual(body1['computer_order_updated_at'], 2000)
        self.assertGreater(getattr(self.harness.board, 'event_seq', 0), seq_before)

        # Older timestamp must NOT overwrite newer persisted order (last-write-wins)
        st_old, body_old = self.harness.request('POST', '/api/ui-preferences', {
            'computer_order': ['agent-work-1', 'agent-mini-2'],
            'computer_order_updated_at': 1500,
        })
        self.assertEqual(st_old, 200)
        self.assertFalse(body_old['updated'])
        self.assertEqual(body_old['computer_order'], ['agent-mini-2', 'agent-work-1'])

        # Reloading from disk & /api/sessions both expose persisted ui_preferences
        self.harness.board.ui_preferences = None
        st_s, s_body = self.harness.request('GET', '/api/sessions')
        self.assertEqual(st_s, 200)
        self.assertEqual(s_body['ui_preferences']['computer_order'], ['agent-mini-2', 'agent-work-1'])
        self.assertEqual(s_body['ui_preferences']['computer_order_updated_at'], 2000)


if __name__ == '__main__':
    unittest.main()
