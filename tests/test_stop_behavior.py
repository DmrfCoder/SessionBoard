"""Tests for stop_requested recovery, desktop-blocked refusal, stop_stalled, cancel-stop, and idle reconciliation."""
import http.client
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / 'scripts'))

import antigravity_sessions as agy_sessions
import claude_hook_dispatch
import claude_sessions
import cli_continuations
import confirmation_gate
import followup_outbox
import observed_sessions
import server
import session_hosts

AGY_NATIVE = 'df493b54-60d2-4da2-a225-a7add5dfcb54'
AGY_CHILD_NATIVE = 'c0ffee11-60d2-4da2-a225-a7add5dfcb99'
CLAUDE_NATIVE = '1a2b3c4d-0000-4000-8000-0000000000cc'


class StopBehaviorTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.data = self.root / 'data'
        self.data.mkdir()
        self.gemini = self.root / 'gemini'
        self.gemini.mkdir()
        self.claude_projects = self.root / 'claude_projects'
        (self.claude_projects / '-work-demo').mkdir(parents=True)
        self.workspace = self.root / 'proj'
        self.workspace.mkdir()

        patches = [
            patch.object(server, 'DATA_DIR', self.data),
            patch.object(server, 'ANTIGRAVITY_WAKE_ENABLED', False),
            patch.object(server, 'CLAUDE_USAGE_PATH', self.data / 'claude-plan-usage.json'),
            patch.object(server, 'ANTIGRAVITY_USAGE_PATH', self.data / 'antigravity-plan-usage.json'),
            patch.object(server.claude_statusline, 'trigger_background_sample', return_value=False),
            patch.object(server.antigravity_statusline, 'trigger_background_sample', return_value=False),
            patch.object(server, 'READ_MARKERS_FILE', self.data / 'read-markers.json'),
            patch.object(server, 'ARCHIVED_FILE', self.data / 'archived.json'),
            patch.object(server, 'FOLLOWUP_REQUESTS_FILE', self.data / 'followup-requests.json'),
            patch.object(server, 'CREATED_THREADS_FILE', self.data / 'created-threads.json'),
            patch.object(server, 'UPLOADS_DIR', self.data / 'uploads'),
            patch.object(server, 'DRAFTS_DIR', self.data / 'uploads/.drafts'),
            patch.object(session_hosts, 'DATA_DIR', self.data),
            patch.object(session_hosts, 'DB', self.data / 'session-hosts.sqlite3'),
            patch.object(confirmation_gate, 'DATA_DIR', self.data),
            patch.object(confirmation_gate, 'SETTINGS_FILE', self.data / 'confirmation-settings.json'),
            patch.object(confirmation_gate, 'PENDING_FILE', self.data / 'confirmation-pending.json'),
            patch.object(confirmation_gate, 'LOCK_FILE', self.data / '.confirmation.lock'),
            patch.object(agy_sessions, 'GEMINI_HOME', self.gemini),
            patch.object(claude_hook_dispatch, 'PROJECTS_DIR', self.claude_projects),
            patch.object(claude_sessions, 'PROJECTS_DIR', self.claude_projects),
            patch.object(server.folder_picker, 'HOME', self.root),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        with agy_sessions._lock:
            agy_sessions._paths.clear()
            agy_sessions._desktop_question_cache.clear()
        claude_sessions._paths.clear()
        self.addCleanup(lambda: (
            agy_sessions._paths.clear(),
            agy_sessions._desktop_question_cache.clear(),
            claude_sessions._paths.clear(),
        ))
        server.set_antigravity_transport_mode('app', self.data)
        self.board = server.Board(('127.0.0.1', 0), server.Handler)
        self.port = self.board.server_address[1]
        self.origin = f'http://127.0.0.1:{self.port}'
        (self.data / 'token').write_text(self.board.token, encoding='utf-8')
        port_patcher = patch.object(server, 'PORT', self.port)
        port_patcher.start()
        self.addCleanup(port_patcher.stop)
        self.thread = threading.Thread(target=self.board.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True)
        self.thread.start()
        self.addCleanup(self._stop_board)

        self.agy_sid = session_hosts.register('antigravity', AGY_NATIVE, str(self.workspace))
        self.claude_sid = session_hosts.register('claude', CLAUDE_NATIVE, str(self.workspace))

    def _stop_board(self):
        try:
            self.board.shutdown()
        finally:
            self.board.server_close()

    def browser(self, method, path, payload=None):
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
        try:
            headers = {'Host': f'127.0.0.1:{self.port}'}
            body = None
            if payload is not None:
                headers['Content-Type'] = 'application/json'
                headers['Origin'] = self.origin
                body = json.dumps(payload).encode('utf-8')
            conn.request(method, path, body, headers)
            resp = conn.getresponse()
            raw = resp.read()
            return resp.status, json.loads(raw) if raw else None
        finally:
            conn.close()

    def sessions_by_id(self):
        status, data = self.browser('GET', '/api/sessions')
        self.assertEqual(status, 200)
        return {item['session_id']: item for item in data['sessions']}

    def sidecar_post(self, path, payload):
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
        try:
            conn.request('POST', path, json.dumps(payload).encode('utf-8'),
                         {'Content-Type': 'application/json', 'X-Board-Token': self.board.token})
            resp = conn.getresponse()
            raw = resp.read()
            return resp.status, json.loads(raw) if raw else None
        finally:
            conn.close()

    def agy_hook(self, event_name, **extra):
        payload = {
            'hookEventName': event_name,
            'conversationId': AGY_NATIVE,
            'workspacePaths': [str(self.workspace)],
            'cwd': str(self.workspace),
            'modelName': 'gemini-4-pro',
            'lastUserInput': '<USER_REQUEST>\n推进任务\n</USER_REQUEST>',
            **extra,
        }
        status, body = self.sidecar_post('/internal/antigravity-hooks', payload)
        self.assertEqual(status, 200, body)
        return body

    def _connect_sidecar(self):
        st, _ = self.sidecar_post('/internal/antigravity-sidecar/poll', {
            'worker_id': 'w-stop-test', 'pid': 1234, 'has_agentapi': True, 'wait_seconds': 0.0,
        })
        self.assertEqual(st, 200)

    def _write_agy_desktop_question_transcript(self):
        logs = self.gemini / 'antigravity' / 'brain' / AGY_NATIVE / '.system_generated' / 'logs'
        logs.mkdir(parents=True, exist_ok=True)
        tpath = logs / 'transcript.jsonl'
        qs = [{'question': '选哪个方案？', 'options': ['方案 A', '方案 B']}]
        rows = [
            {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'content': '<USER_REQUEST>\n推进任务\n</USER_REQUEST>'},
            {'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
             'tool_calls': [{'name': 'ask_question', 'args': {'questions': qs}}]},
        ]
        tpath.write_text(''.join(json.dumps(r, ensure_ascii=False) + '\n' for r in rows), encoding='utf-8')
        return tpath

    def _seed_agy(self, **overrides):
        now = time.time()
        row = {
            'session_id': self.agy_sid,
            'provider': 'antigravity',
            'native_session_id': AGY_NATIVE,
            'title': 'Antigravity 测试会话',
            'cwd': str(self.workspace),
            'project_name': 'proj',
            'created_at': now,
            'updated_at': now,
            'last_activity_at': now,
            'status': 'running',
            'status_pending': False,
            'observed_by_board': True,
            **overrides,
        }
        with self.board.lock:
            self.board.sessions[self.agy_sid] = row
        return row

    def _seed_claude(self, **overrides):
        now = time.time()
        row = {
            'session_id': self.claude_sid,
            'provider': 'claude',
            'native_session_id': CLAUDE_NATIVE,
            'title': 'Claude 测试会话',
            'cwd': str(self.workspace),
            'project_name': 'proj',
            'created_at': now,
            'updated_at': now,
            'last_activity_at': now,
            'status': 'running',
            'status_pending': False,
            'observed_by_board': True,
            **overrides,
        }
        with self.board.lock:
            self.board.sessions[self.claude_sid] = row
        return row

    # 1. Antigravity desktop_awaiting_question immediately force-stops on /interrupt and survives sync
    def test_antigravity_desktop_awaiting_question_force_stops_immediately_and_survives_sync(self):
        tpath = self._write_agy_desktop_question_transcript()
        self._seed_agy()
        with self.board.lock:
            self.board.antigravity_transcripts[self.agy_sid] = tpath
            server.antigravity_stops(self.board)[self.agy_sid] = time.time()

        # Before user clicks stop, /api/sessions clears stale stop_requested when desktop_awaiting_question is active
        task = self.sessions_by_id()[self.agy_sid]
        self.assertTrue(task['desktop_awaiting_question'])
        self.assertFalse(task['stop_requested'])
        self.assertNotIn(self.agy_sid, server.antigravity_stops(self.board))

        # POST /interrupt on desktop_awaiting_question immediately force-stops the session on the board!
        seq_before = self.board.event_seq
        status, body = self.browser('POST', f'/api/sessions/{self.agy_sid}/interrupt', {})
        self.assertEqual(status, 200)
        self.assertEqual(body['ok'], True)
        self.assertEqual(body['status'], 'stopped')
        self.assertIn('已在看板结束当前轮次', body['notice'])
        self.assertGreater(self.board.event_seq, seq_before)

        # Internal state: completed, board_force_stopped_at persisted, stops still armed for waking Desktop step
        raw_task = self.board.sessions[self.agy_sid]
        self.assertEqual(raw_task['status'], 'completed')
        self.assertIsInstance(raw_task.get('board_force_stopped_at'), float)
        self.assertNotIn('desktop_awaiting_question', raw_task)
        self.assertIn(self.agy_sid, server.antigravity_stops(self.board))

        # Public /api/sessions strips internal keys and reports stop_requested=False once completed
        pub = self.sessions_by_id()[self.agy_sid]
        self.assertEqual(pub['status'], 'completed')
        self.assertFalse(pub['stop_requested'])
        self.assertFalse(pub.get('desktop_awaiting_question'))
        self.assertNotIn('board_force_stopped_at', pub)
        self.assertNotIn('active_app_native_id', pub)

        # Old pending_desktop_question is suppressed in /questions
        q_st, q_body = self.browser('GET', f'/api/sessions/{self.agy_sid}/questions')
        self.assertEqual(q_st, 200)
        self.assertEqual(q_body['pending'], [])

        # Persisted observed-sessions.json preserves board_force_stopped_at & completed status across restart
        restored = observed_sessions.read(self.board.observed_sessions_path, restoring=True)
        self.assertEqual(restored[self.agy_sid]['status'], 'completed')
        self.assertEqual(restored[self.agy_sid]['board_force_stopped_at'], raw_task['board_force_stopped_at'])

        # sync_antigravity_sessions reporting frozen Desktop tab as running MUST NOT flip back to running!
        stop_mark = raw_task['board_force_stopped_at']
        frozen_discovery = [{
            'native_session_id': AGY_NATIVE,
            'title': 'Antigravity 测试会话',
            'cwd': str(self.workspace),
            'created_at': stop_mark - 300,
            'updated_at': stop_mark - 10,
            'prompt_at': stop_mark - 20,
            'idle': False,
            'running': True,
        }]
        with patch.object(agy_sessions, 'discover_sessions', return_value=(frozen_discovery, [])):
            server.sync_antigravity_sessions(self.board)
        self.assertEqual(self.board.sessions[self.agy_sid]['status'], 'completed')
        self.assertIn('board_force_stopped_at', self.board.sessions[self.agy_sid])

        # Once user interacts in Desktop App (newer updated_at > stop_mark + 1.5), normal tracking resumes
        fresh_discovery = [{
            **frozen_discovery[0],
            'updated_at': stop_mark + 5.0,
            'prompt_at': stop_mark + 4.0,
        }]
        with patch.object(agy_sessions, 'discover_sessions', return_value=(fresh_discovery, [])):
            server.sync_antigravity_sessions(self.board)
        self.assertNotIn('board_force_stopped_at', self.board.sessions[self.agy_sid])
        self.assertEqual(self.board.sessions[self.agy_sid]['status'], 'running')

    def test_antigravity_interrupt_succeeds_when_board_question_wait_is_active(self):
        self._seed_agy(desktop_awaiting_question=True)
        server.antigravity_waits(self.board).open(self.agy_sid, 'question', 60, {'questions': [{'question': '选？'}]})
        seq_before = self.board.event_seq
        status, body = self.browser('POST', f'/api/sessions/{self.agy_sid}/interrupt', {})
        self.assertEqual(status, 202)
        self.assertEqual(body['status'], 'stopping')
        self.assertIn(self.agy_sid, server.antigravity_stops(self.board))
        self.assertGreater(self.board.event_seq, seq_before)
        task = self.sessions_by_id()[self.agy_sid]
        self.assertTrue(task['stop_requested'])
        self.assertFalse(task.get('stop_stalled'))

    # 2. Claude local needs_input without claude_waits immediately force-stops on /interrupt
    def test_claude_desktop_needs_input_without_waits_force_stops_immediately(self):
        self._seed_claude(needs_input=True)
        with self.board.lock:
            server.claude_stops(self.board)[self.claude_sid] = time.time()

        task = self.sessions_by_id()[self.claude_sid]
        self.assertTrue(task['needs_input'])
        self.assertFalse(task['stop_requested'])
        self.assertNotIn(self.claude_sid, server.claude_stops(self.board))

        status, body = self.browser('POST', f'/api/sessions/{self.claude_sid}/interrupt', {})
        self.assertEqual(status, 200)
        self.assertEqual(body['status'], 'stopped')
        self.assertIn('已在看板结束当前轮次', body['notice'])
        self.assertEqual(self.board.sessions[self.claude_sid]['status'], 'completed')
        self.assertIsInstance(self.board.sessions[self.claude_sid].get('board_force_stopped_at'), float)
        self.assertIn(self.claude_sid, server.claude_stops(self.board))
        pub = self.sessions_by_id()[self.claude_sid]
        self.assertEqual(pub['status'], 'completed')
        self.assertFalse(pub['stop_requested'])
        self.assertNotIn('board_force_stopped_at', pub)

    def test_force_flag_immediately_stops_running_sessions_and_settles_active_followup_and_outbox(self):
        now = time.time()
        self._seed_agy(status='running', turn_id='inv-9')
        self._seed_claude(status='running', turn_id='turn-9')
        for sid, provider, req_id in (
            (self.agy_sid, 'antigravity', 'req_force_agy_1'),
            (self.claude_sid, 'claude', 'req_force_cld_1'),
        ):
            with self.subTest(provider=provider):
                followup_outbox.upsert(req_id, sid, provider, '长耗时追问', state='delivered', now=now)
                with self.board.lock:
                    self.board.followups[sid] = {
                        'provider': provider,
                        'transport': 'app_sidecar' if provider == 'antigravity' else None,
                        'status': 'running',
                        'client_request_id': req_id,
                        'updated_at': now,
                    }
                st, body = self.browser('POST', f'/api/sessions/{sid}/interrupt', {'force': True})
                self.assertEqual(st, 200)
                self.assertEqual(body['status'], 'stopped')
                self.assertEqual(self.board.sessions[sid]['status'], 'completed')
                self.assertEqual(self.board.followups[sid]['status'], 'failed')
                self.assertTrue(self.board.followups[sid]['stopped'])
                self.assertEqual(self.board.followups[sid]['error'], '这条追问已在看板上停止，没有执行完')
                _, f_body = self.browser('GET', f'/api/sessions/{sid}/followup')
                self.assertTrue(any(r['requestId'] == req_id and r['stopped'] for r in f_body['outbox']))

    def test_force_stopped_antigravity_followup_forks_sidecar_new_conversation_merges_and_reuses_child(self):
        tpath = self._write_agy_desktop_question_transcript()
        self._seed_agy()
        with self.board.lock:
            self.board.antigravity_transcripts[self.agy_sid] = tpath

        # 1) Force-stop frozen Desktop session
        st_stop, _ = self.browser('POST', f'/api/sessions/{self.agy_sid}/interrupt', {})
        self.assertEqual(st_stop, 200)
        self.assertEqual(self.board.sessions[self.agy_sid]['status'], 'completed')

        # 2) Connect Sidecar and send follow-up -> must dispatch `new_conversation` with context handoff
        self._connect_sidecar()
        polled = []
        t_poll = threading.Thread(
            target=lambda: polled.append(self.sidecar_post('/internal/antigravity-sidecar/poll', {
                'worker_id': 'w1', 'pid': 2001, 'has_agentapi': True, 'wait_seconds': 2.0,
            })),
            daemon=True,
        )
        t_poll.start()
        st_f, res_f = self.browser('POST', f'/api/sessions/{self.agy_sid}/followup', {
            'prompt': '直接采用方案 A 继续实现',
            'client_request_id': 'req_fork_handoff_1',
        })
        self.assertEqual((st_f, res_f['queued']), (202, False))
        t_poll.join(timeout=3.0)
        self.assertEqual(polled[0][0], 200)
        job = polled[0][1]['job']
        self.assertEqual(job['kind'], 'new_conversation')
        self.assertIn('<session-board-context-handoff>', job['prompt'])
        self.assertIn(f'请在工作目录 {self.workspace} 下处理以下任务：', job['prompt'])
        self.assertIn('直接采用方案 A 继续实现', job['prompt'])
        self.assertIn('req_fork_handoff_1', job['prompt'])

        # While forking (before child UUID binds), old desktop question must stay suppressed
        _, q_mid = self.browser('GET', f'/api/sessions/{self.agy_sid}/questions')
        self.assertEqual(q_mid['pending'], [])

        # 3) Sidecar completes `new_conversation` with child conv_id -> binds to root_sid without duplicate sidebar row
        st_c, _ = self.sidecar_post('/internal/antigravity-sidecar/complete', {
            'job_id': job['job_id'], 'ok': True, 'returncode': 0,
            'stdout': AGY_CHILD_NATIVE, 'stderr': '', 'conversation_id': AGY_CHILD_NATIVE,
        })
        self.assertEqual(st_c, 200)
        self.assertEqual(cli_continuations.root_for_child(AGY_CHILD_NATIVE, 'antigravity'), self.agy_sid)
        self.assertEqual(self.board.sessions[self.agy_sid].get('active_app_native_id'), AGY_CHILD_NATIVE)
        child_sid = session_hosts.canonical('antigravity', AGY_CHILD_NATIVE)
        self.assertNotIn(child_sid, self.board.sessions)
        all_sessions = self.sessions_by_id()
        self.assertEqual([sid for sid, s in all_sessions.items() if s['provider'] == 'antigravity'], [self.agy_sid])
        self.assertNotIn('active_app_native_id', all_sessions[self.agy_sid])
        self.assertNotIn('board_force_stopped_at', all_sessions[self.agy_sid])

        # 4) Write child transcript & verify root + child splice seamlessly without exposing handoff/workspace prefix
        child_logs = self.gemini / 'antigravity' / 'brain' / AGY_CHILD_NATIVE / '.system_generated' / 'logs'
        child_logs.mkdir(parents=True, exist_ok=True)
        child_tpath = child_logs / 'transcript_full.jsonl'
        child_rows = [
            {'step_index': 0, 'source': 'SYSTEM', 'type': 'SYSTEM_MESSAGE',
             'created_at': '2026-11-23T02:00:00Z',
             'content': '<SYSTEM_MESSAGE>\n[Message] content=' + job['prompt'] + '\n</SYSTEM_MESSAGE>'},
            {'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE',
             'created_at': '2026-11-23T02:00:05Z', 'content': '已按方案 A 完成实现。'},
        ]
        child_tpath.write_text(''.join(json.dumps(r, ensure_ascii=False) + '\n' for r in child_rows), encoding='utf-8')

        # Child hooks update root_sid lifecycle (running -> completed) and honor stops
        self.agy_hook('PreInvocation', conversationId=AGY_CHILD_NATIVE, invocationNum=1, transcriptPath=str(child_tpath))
        self.assertEqual(self.board.sessions[self.agy_sid]['status'], 'running')
        self.assertNotIn(child_sid, self.board.sessions)
        self.agy_hook('Stop', conversationId=AGY_CHILD_NATIVE, executionNum=1, fullyIdle=True, transcriptPath=str(child_tpath))
        self.assertEqual(self.board.sessions[self.agy_sid]['status'], 'completed')
        _, f_done = self.browser('GET', f'/api/sessions/{self.agy_sid}/followup')
        self.assertEqual(f_done['followup']['status'], 'completed')

        st_m, msgs = self.browser('GET', f'/api/sessions/{self.agy_sid}/messages')
        self.assertEqual(st_m, 200)
        texts = [(m['role'], m['text']) for m in msgs['messages']]
        self.assertIn(('user', '推进任务'), texts)
        self.assertIn(('user', '直接采用方案 A 继续实现'), texts)
        self.assertIn(('assistant', '已按方案 A 完成实现。'), texts)
        for _, text in texts:
            self.assertNotIn('<session-board-context-handoff>', text)
            self.assertNotIn('请在工作目录', text)

        # 5) Subsequent follow-up reuses `active_app_native_id` via `send_message` (no second fork!)
        polled2 = []
        t_poll2 = threading.Thread(
            target=lambda: polled2.append(self.sidecar_post('/internal/antigravity-sidecar/poll', {
                'worker_id': 'w1', 'pid': 2001, 'has_agentapi': True, 'wait_seconds': 2.0,
            })),
            daemon=True,
        )
        t_poll2.start()
        st_f2, _ = self.browser('POST', f'/api/sessions/{self.agy_sid}/followup', {
            'prompt': '再补一个单元测试',
            'client_request_id': 'req_reuse_child_2',
        })
        self.assertEqual(st_f2, 202)
        t_poll2.join(timeout=3.0)
        job2 = polled2[0][1]['job']
        self.assertEqual(job2['kind'], 'send_message')
        self.assertEqual(job2['native_session_id'], AGY_CHILD_NATIVE)

        # Test sync_antigravity_sessions with BOTH frozen root tab AND active child:
        # 1) While child is still running (>8s old), suppressed frozen root MUST NOT prematurely complete child!
        self.sidecar_post('/internal/antigravity-sidecar/complete', {
            'job_id': job2['job_id'], 'ok': True, 'returncode': 0, 'stdout': 'ok', 'stderr': '',
        })
        now = time.time()
        stop_mark = self.board.sessions[self.agy_sid]['board_force_stopped_at']
        with self.board.lock:
            self.board.sessions[self.agy_sid]['updated_at'] = now - 20
            self.board.followups[self.agy_sid]['updated_at'] = now - 20
        frozen_root_item = {
            'native_session_id': AGY_NATIVE,
            'title': 'Antigravity 测试会话',
            'cwd': str(self.workspace),
            'created_at': stop_mark - 300,
            'updated_at': stop_mark - 10,
            'prompt_at': stop_mark - 20,
            'idle': False,
            'running': True,
        }
        child_running_item = {
            'native_session_id': AGY_CHILD_NATIVE,
            'title': 'Antigravity 测试会话',
            'cwd': str(self.workspace),
            'created_at': now - 60,
            'updated_at': now - 20,
            'idle': False,
            'running': True,
            'transcript_path': str(child_tpath),
        }
        with patch.object(agy_sessions, 'discover_sessions', return_value=([frozen_root_item, child_running_item], [])):
            server.sync_antigravity_sessions(self.board)
        self.assertEqual(self.board.sessions[self.agy_sid]['status'], 'running')

        # 2) Once child becomes idle, sync_antigravity_sessions settles root_task + sidecar followup to completed!
        child_idle_item = {**child_running_item, 'idle': True, 'running': False}
        with patch.object(agy_sessions, 'discover_sessions', return_value=([frozen_root_item, child_idle_item], [])):
            server.sync_antigravity_sessions(self.board)
        self.assertEqual(self.board.sessions[self.agy_sid]['status'], 'completed')
        _, f_sync_done = self.browser('GET', f'/api/sessions/{self.agy_sid}/followup')
        self.assertEqual(f_sync_done['followup']['status'], 'completed')

    def test_sidecar_new_conversation_continuation_failure_surfaces_on_root_followup(self):
        tpath = self._write_agy_desktop_question_transcript()
        self._seed_agy()
        with self.board.lock:
            self.board.antigravity_transcripts[self.agy_sid] = tpath
        self.browser('POST', f'/api/sessions/{self.agy_sid}/interrupt', {})
        self._connect_sidecar()

        polled = []
        t_poll = threading.Thread(
            target=lambda: polled.append(self.sidecar_post('/internal/antigravity-sidecar/poll', {
                'worker_id': 'w1', 'pid': 2002, 'has_agentapi': True, 'wait_seconds': 2.0,
            })),
            daemon=True,
        )
        t_poll.start()
        self.browser('POST', f'/api/sessions/{self.agy_sid}/followup', {
            'prompt': '触发 new_conversation 失败',
            'client_request_id': 'req_fork_fail_1',
        })
        t_poll.join(timeout=3.0)
        job = polled[0][1]['job']
        self.assertEqual(job['kind'], 'new_conversation')

        self.sidecar_post('/internal/antigravity-sidecar/complete', {
            'job_id': job['job_id'], 'ok': False, 'returncode': 1, 'stdout': '', 'stderr': 'projectId missing',
        })
        _, f_err = self.browser('GET', f'/api/sessions/{self.agy_sid}/followup')
        self.assertEqual(f_err['followup']['status'], 'failed')
        self.assertIn('projectId missing', f_err['followup']['error'])
        self.assertEqual(self.board.sessions[self.agy_sid]['status'], 'completed')

    def test_desktop_question_can_be_answered_interactively_from_mobile_via_sidecar_and_cli(self):
        tpath = self._write_agy_desktop_question_transcript()
        self._seed_agy()
        with self.board.lock:
            self.board.antigravity_transcripts[self.agy_sid] = tpath

        # Sidecar disconnected in app mode -> desktop_only without can_continue_from_board
        st_q0, q0 = self.browser('GET', f'/api/sessions/{self.agy_sid}/questions')
        self.assertEqual(st_q0, 200)
        self.assertEqual(q0['pending'][0]['id'], 'desktop-1')
        self.assertTrue(q0['pending'][0]['desktop_only'])
        self.assertFalse(q0['pending'][0].get('can_continue_from_board'))

        # Sidecar connected -> can_continue_from_board is True
        self._connect_sidecar()
        st_q1, q1 = self.browser('GET', f'/api/sessions/{self.agy_sid}/questions')
        self.assertEqual(st_q1, 200)
        self.assertTrue(q1['pending'][0]['desktop_only'])
        self.assertTrue(q1['pending'][0]['can_continue_from_board'])

        # Wrong step ID -> 409; missing required answer key -> 400
        st_bad_id, _ = self.browser('POST', f'/api/sessions/{self.agy_sid}/questions', {
            'question_id': 'desktop-999', 'turn_id': 'desktop-999', 'answers': {'q0': '方案 A'},
        })
        self.assertEqual(st_bad_id, 409)
        st_bad_ans, _ = self.browser('POST', f'/api/sessions/{self.agy_sid}/questions', {
            'question_id': 'desktop-1', 'turn_id': 'desktop-1', 'answers': {'q9': '方案 A'},
        })
        self.assertEqual(st_bad_ans, 400)

        # Submit valid answer on desktop-1 -> force-stops root, forks via Sidecar new_conversation with handoff!
        polled = []
        t_poll = threading.Thread(
            target=lambda: polled.append(self.sidecar_post('/internal/antigravity-sidecar/poll', {
                'worker_id': 'w1', 'pid': 2003, 'has_agentapi': True, 'wait_seconds': 2.0,
            })),
            daemon=True,
        )
        t_poll.start()
        st_ans, ans_body = self.browser('POST', f'/api/sessions/{self.agy_sid}/questions', {
            'question_id': 'desktop-1',
            'turn_id': 'desktop-1',
            'answers': {'q0': '方案 A'},
            'client_request_id': 'req_desktop_ans_1',
        })
        self.assertEqual(st_ans, 200, ans_body)
        self.assertEqual(ans_body, {
            'ok': True, 'resolved': True, 'notice': '答案已提交，已自动继承上下文继续执行',
        })
        t_poll.join(timeout=3.0)
        job = polled[0][1]['job']
        self.assertEqual(job['kind'], 'new_conversation')
        self.assertIn('<session-board-context-handoff>', job['prompt'])
        self.assertIn('用户在会话看板已回答刚才的提问', job['prompt'])
        self.assertIn('- 选哪个方案？：方案 A', job['prompt'])
        self.assertIn('req_desktop_ans_1', job['prompt'])

        # Old desktop-1 card is immediately gone from /questions
        _, q_after = self.browser('GET', f'/api/sessions/{self.agy_sid}/questions')
        self.assertEqual(q_after['pending'], [])
        # Outbox recorded the request
        _, f_after_ans = self.browser('GET', f'/api/sessions/{self.agy_sid}/followup')
        self.assertTrue(any(r['requestId'] == 'req_desktop_ans_1' for r in f_after_ans['outbox']))

        # Also verify CLI transport mode exposes can_continue_from_board=True and launches via launch_cli_followup_spec
        self._seed_agy(status='running')
        with self.board.lock:
            self.board.sessions[self.agy_sid].pop('board_force_stopped_at', None)
            self.board.sessions[self.agy_sid].pop('active_app_native_id', None)
        server.set_antigravity_transport_mode('cli', self.data)
        _, q_cli = self.browser('GET', f'/api/sessions/{self.agy_sid}/questions')
        self.assertTrue(q_cli['pending'][0]['can_continue_from_board'])

        launched = []
        with patch.object(server, 'launch_cli_followup_spec', side_effect=lambda _b, _s, spec: launched.append(spec)):
            st_cli_ans, _ = self.browser('POST', f'/api/sessions/{self.agy_sid}/questions', {
                'question_id': 'desktop-1',
                'turn_id': 'desktop-1',
                'answers': {'q0': '方案 B'},
                'client_request_id': 'req_desktop_ans_cli_2',
            })
        self.assertEqual(st_cli_ans, 200)
        self.assertEqual(len(launched), 1)
        self.assertEqual(launched[0]['provider'], 'antigravity')
        self.assertIn('- 选哪个方案？：方案 B', launched[0]['prompt'])

    def test_claude_interrupt_succeeds_when_board_question_wait_is_active(self):
        self._seed_claude(needs_input=True)
        server.claude_waits(self.board).open(self.claude_sid, 'question', 60, {'questions': [{'question': '选？'}]})
        seq_before = self.board.event_seq
        status, body = self.browser('POST', f'/api/sessions/{self.claude_sid}/interrupt', {})
        self.assertEqual(status, 202)
        self.assertIn(self.claude_sid, server.claude_stops(self.board))
        self.assertGreater(self.board.event_seq, seq_before)
        task = self.sessions_by_id()[self.claude_sid]
        self.assertTrue(task['stop_requested'])

    # 3. Cancel stop request ({cancel: True}) and immediate SSE notifications
    def test_cancel_stop_request_clears_stop_and_notifies_events_for_both_providers(self):
        self._seed_agy()
        self._seed_claude()

        for sid, stops_fn in ((self.agy_sid, server.antigravity_stops), (self.claude_sid, server.claude_stops)):
            with self.subTest(sid=sid):
                sig_idle = server.board_signature(self.board)
                seq0 = self.board.event_seq
                st, _ = self.browser('POST', f'/api/sessions/{sid}/interrupt', {})
                self.assertEqual(st, 202)
                self.assertIn(sid, stops_fn(self.board))
                self.assertGreater(self.board.event_seq, seq0)
                sig_stopping = server.board_signature(self.board)
                self.assertNotEqual(sig_stopping, sig_idle)

                seq1 = self.board.event_seq
                st_c, body_c = self.browser('POST', f'/api/sessions/{sid}/interrupt', {'cancel': True})
                self.assertEqual(st_c, 200)
                self.assertEqual(body_c, {'ok': True, 'canceled': True, 'notice': '已取消停止请求。'})
                self.assertNotIn(sid, stops_fn(self.board))
                self.assertGreater(self.board.event_seq, seq1)
                self.assertEqual(server.board_signature(self.board), sig_idle)
                task = self.sessions_by_id()[sid]
                self.assertFalse(task['stop_requested'])
                self.assertFalse(task.get('stop_stalled'))

    # 4. stop_stalled transitions after 15s and bumps board_signature
    def test_stop_stalled_after_15s_and_board_signature_changes(self):
        self._seed_agy()
        self._seed_claude()

        for sid, stops_fn in ((self.agy_sid, server.antigravity_stops), (self.claude_sid, server.claude_stops)):
            with self.subTest(sid=sid):
                with self.board.lock:
                    stops_fn(self.board)[sid] = time.time() - 5
                fresh = self.sessions_by_id()[sid]
                self.assertTrue(fresh['stop_requested'])
                self.assertFalse(fresh.get('stop_stalled'))
                sig_fresh = server.board_signature(self.board)

                with self.board.lock:
                    stops_fn(self.board)[sid] = time.time() - 16
                stalled = self.sessions_by_id()[sid]
                self.assertTrue(stalled['stop_requested'])
                self.assertTrue(stalled['stop_stalled'])
                sig_stalled = server.board_signature(self.board)
                self.assertNotEqual(sig_stalled, sig_fresh)

                stops_fn(self.board).pop(sid, None)

    # 5. Fast idle reconciliation for Antigravity when stop_requested & idle
    def test_sync_antigravity_sessions_reconciles_immediately_when_stop_requested_and_idle(self):
        now = time.time()
        self._seed_agy(status='running', updated_at=now, last_activity_at=now)
        discovered = [{
            'native_session_id': AGY_NATIVE,
            'title': 'Antigravity 测试会话',
            'cwd': str(self.workspace),
            'created_at': now - 60,
            'updated_at': now,
            'idle': True,
            'running': False,
        }]

        # Without stop_requested, a fresh running session (0s old) waits for the normal 5s grace
        with patch.object(agy_sessions, 'discover_sessions', return_value=(discovered, [])):
            server.sync_antigravity_sessions(self.board)
        self.assertEqual(self.board.sessions[self.agy_sid]['status'], 'running')

        # With stop_requested, idle discovery reconciles immediately (0s wait) and pops stop
        with self.board.lock:
            server.antigravity_stops(self.board)[self.agy_sid] = now
        with patch.object(agy_sessions, 'discover_sessions', return_value=(discovered, [])):
            server.sync_antigravity_sessions(self.board)
        self.assertEqual(self.board.sessions[self.agy_sid]['status'], 'completed')
        self.assertFalse(self.board.sessions[self.agy_sid]['status_pending'])
        self.assertNotIn(self.agy_sid, server.antigravity_stops(self.board))

    # 6. Stale Claude reconciliation in reconcile_observed_status
    def test_reconcile_observed_status_reconciles_stale_claude_stop_and_status_pending(self):
        now = time.time()
        # Case A: stale (>20s) running Claude session with stop_requested -> reconciled & stop popped
        self._seed_claude(status='running', status_pending=False, updated_at=now - 25, last_activity_at=now - 25)
        with self.board.lock:
            server.claude_stops(self.board)[self.claude_sid] = now - 22
        with patch.object(server, 'native_session_idle', side_effect=AssertionError('Codex App queried')):
            server.reconcile_observed_status(self.board)
        self.assertEqual(self.board.sessions[self.claude_sid]['status'], 'completed')
        self.assertFalse(self.board.sessions[self.claude_sid]['status_pending'])
        self.assertNotIn(self.claude_sid, server.claude_stops(self.board))

        # Case B: stale (>20s) running Claude session with status_pending=True -> reconciled
        self._seed_claude(status='running', status_pending=True, updated_at=now - 30, last_activity_at=now - 30)
        with patch.object(server, 'native_session_idle', side_effect=AssertionError('Codex App queried')):
            server.reconcile_observed_status(self.board)
        self.assertEqual(self.board.sessions[self.claude_sid]['status'], 'completed')
        self.assertFalse(self.board.sessions[self.claude_sid]['status_pending'])

    def test_reconcile_observed_status_respects_claude_guards(self):
        now = time.time()
        tpath = self.claude_projects / '-work-demo' / f'{CLAUDE_NATIVE}.jsonl'
        tpath.write_text('{"type":"assistant"}\n', encoding='utf-8')
        os.utime(tpath, (now - 5, now - 5))

        # Guard 1: recent transcript mtime (<=20s) keeps session running
        self._seed_claude(status='running', status_pending=True, updated_at=now - 40, last_activity_at=now - 40)
        with self.board.lock:
            self.board.claude_transcripts[self.claude_sid] = str(tpath)
            server.claude_stops(self.board)[self.claude_sid] = now - 25
        server.reconcile_observed_status(self.board)
        self.assertEqual(self.board.sessions[self.claude_sid]['status'], 'running')
        self.assertIn(self.claude_sid, server.claude_stops(self.board))

        # Make transcript stale too (>20s) for remaining guard checks
        os.utime(tpath, (now - 30, now - 30))

        # Guard 2: active CliTurnRunner keeps session running
        fake_runner = server.cli_turn_runner.CliTurnRunner.__new__(server.cli_turn_runner.CliTurnRunner)
        with self.board.lock:
            self.board.followups[self.claude_sid] = {'provider': 'claude', 'status': 'running', 'bridge': fake_runner}
        server.reconcile_observed_status(self.board)
        self.assertEqual(self.board.sessions[self.claude_sid]['status'], 'running')
        with self.board.lock:
            self.board.followups.pop(self.claude_sid, None)

        # Guard 3: pending claude_waits ticket keeps session running
        ticket = server.claude_waits(self.board).open(self.claude_sid, 'question', 60, {'questions': []})
        server.reconcile_observed_status(self.board)
        self.assertEqual(self.board.sessions[self.claude_sid]['status'], 'running')
        server.claude_waits(self.board).close(ticket['id'])

        # Guard 4: normal running session (neither status_pending nor in claude_stops) is NOT reconciled
        with self.board.lock:
            server.claude_stops(self.board).pop(self.claude_sid, None)
            self.board.sessions[self.claude_sid]['status_pending'] = False
        server.reconcile_observed_status(self.board)
        self.assertEqual(self.board.sessions[self.claude_sid]['status'], 'running')


if __name__ == '__main__':
    unittest.main()
