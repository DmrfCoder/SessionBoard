"""Cross-device chat history synchronization tests (outbox + prefix_sig)."""
import http.client
import json
from pathlib import Path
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
from tatai.core import transcripts
from tatai import paths
import session_hosts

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


if __name__ == '__main__':
    unittest.main()
