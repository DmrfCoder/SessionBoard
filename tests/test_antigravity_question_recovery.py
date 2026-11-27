"""Regression tests for Antigravity ask_question recovery, status_pending cleanup, and desktop question surfacing."""
import http.client
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / 'scripts'))

import antigravity_followups as agy_queue
import antigravity_hook as agy_hook
import antigravity_hook_dispatch as agy_dispatch
import antigravity_sessions as agy_sessions
import confirmation_gate
import server
import session_hosts


class AntigravityHookAndDispatchTests(unittest.TestCase):
    def test_wait_for_replays_pre_tool_use_with_replayed_flag_without_mutating_payload(self):
        calls = []
        replies = [
            {'done': True, 'output': None, 'lost': True},
            {'wait': {'ticket': 't2', 'kind': 'question'}},
            {'done': True, 'output': {'decision': 'deny', 'reason': '已选择方案 A'}},
        ]

        def fake_post(path, body, token, timeout=5):
            calls.append((path, json.loads(json.dumps(body)), token))
            return replies.pop(0)

        payload = {
            'hookEventName': 'PreToolUse',
            'conversationId': 'df493b54-60d2-4da2-a225-a7add5dfcb54',
            'toolCall': {'name': 'ask_question', 'args': {'questions': [{'question': '选哪个？', 'options': ['A', 'B']}]}},
        }
        with tempfile.TemporaryDirectory() as root, \
                patch.object(agy_hook, 'DATA_DIR', Path(root)), \
                patch.object(agy_hook, 'post', side_effect=fake_post), \
                patch.object(agy_hook.time, 'sleep'):
            output = agy_hook.wait_for('t1', 'tok', os.getppid(), payload=payload)

        self.assertEqual(output, {'decision': 'deny', 'reason': '已选择方案 A'})
        self.assertNotIn('replayed', payload)
        self.assertEqual([c[0] for c in calls], [
            '/internal/antigravity-hooks/wait',
            '/internal/antigravity-hooks',
            '/internal/antigravity-hooks/wait',
        ])
        self.assertTrue(calls[0][1].get('replay'))
        self.assertIs(calls[1][1].get('replayed'), True)
        self.assertEqual(calls[2][1].get('ticket'), 't2')

    def test_dispatch_normalize_preserves_replayed_and_parses_json_string_questions(self):
        with tempfile.TemporaryDirectory() as root:
            data = Path(root) / 'data'
            data.mkdir()
            with patch.object(session_hosts, 'DATA_DIR', data), \
                    patch.object(session_hosts, 'DB', data / 'session-hosts.sqlite3'):
                raw_questions = json.dumps([
                    {'question': '部署到哪个仓库？', 'options': ['私有仓库', '公开仓库'], 'is_multi_select': False},
                ], ensure_ascii=False)
                raw = {
                    'hookEventName': 'PreToolUse',
                    'conversationId': 'df493b54-60d2-4da2-a225-a7add5dfcb54',
                    'replayed': True,
                    'toolCall': {
                        'name': 'ask_question',
                        'args': {'questions': raw_questions, 'extra': 'keep'},
                    },
                }
                event = agy_dispatch.normalize(raw)
                self.assertIs(event['replayed'], True)
                self.assertIsInstance(event['tool_input']['questions'], list)
                self.assertEqual(event['tool_input']['questions'][0]['question'], '部署到哪个仓库？')
                self.assertEqual(event['tool_input']['extra'], 'keep')
                # Must not mutate original input dict
                self.assertIsInstance(raw['toolCall']['args']['questions'], str)

                # Non-bool replayed is False; malformed JSON string stays safe
                raw_bad = {
                    'hookEventName': 'PreToolUse',
                    'conversationId': 'df493b54-60d2-4da2-a225-a7add5dfcb54',
                    'replayed': 'yes',
                    'toolCall': {
                        'name': 'ask_question',
                        'args': {'questions': '{not valid json'},
                    },
                }
                event_bad = agy_dispatch.normalize(raw_bad)
                self.assertIs(event_bad['replayed'], False)
                self.assertEqual(event_bad['tool_input']['questions'], '{not valid json')


class AntigravityTranscriptQuestionHelpersTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.logs = self.root / 'antigravity' / 'brain' / 'df493b54-60d2-4da2-a225-a7add5dfcb54' / '.system_generated' / 'logs'
        self.logs.mkdir(parents=True)

    def write_jsonl(self, path, rows):
        path.write_text(''.join(json.dumps(r, ensure_ascii=False) + '\n' for r in rows), encoding='utf-8')

    def test_active_turn_is_board_driven_checks_latest_turn_trigger(self):
        tpath = self.logs / 'transcript.jsonl'
        board_sys = (
            'The following is a <SYSTEM_MESSAGE> not actually sent by the user.\n\n'
            '<SYSTEM_MESSAGE>\n'
            '[Message] timestamp=2026-11-23T01:44:10Z sender=agentapi content='
            + agy_queue.delivery_text('打包并上传 DMG', 'req_board_001')
            + '\n</SYSTEM_MESSAGE>'
        )
        noise_sys = (
            'The following is a <SYSTEM_MESSAGE> not actually sent by the user.\n\n'
            '<SYSTEM_MESSAGE>\n[Message] timestamp=2026-11-23T01:44:20Z content=background task finished\n</SYSTEM_MESSAGE>'
        )
        self.write_jsonl(tpath, [
            {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'content': '<USER_REQUEST>\n早期桌面提问\n</USER_REQUEST>'},
            {'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'content': '好的'},
            {'step_index': 2, 'source': 'SYSTEM', 'type': 'SYSTEM_MESSAGE', 'content': board_sys},
            {'step_index': 3, 'source': 'SYSTEM', 'type': 'SYSTEM_MESSAGE', 'content': noise_sys},
            {'step_index': 4, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'tool_calls': [{'name': 'ask_question', 'args': {'questions': '[]'}}]},
        ])
        self.assertTrue(agy_sessions.active_turn_is_board_driven(tpath))

        # A newer desktop USER_INPUT turns active_turn_is_board_driven back to False
        with tpath.open('a', encoding='utf-8') as f:
            f.write(json.dumps({
                'step_index': 5, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT',
                'content': '<USER_REQUEST>\n这次我在桌面端直接提问\n</USER_REQUEST>',
            }, ensure_ascii=False) + '\n')
            f.write(json.dumps({
                'step_index': 6, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE',
                'tool_calls': [{'name': 'ask_question', 'args': {'questions': '[]'}}],
            }, ensure_ascii=False) + '\n')
        self.assertFalse(agy_sessions.active_turn_is_board_driven(tpath))

        # A newer USER_INPUT carrying board marker returns True again
        with tpath.open('a', encoding='utf-8') as f:
            f.write(json.dumps({
                'step_index': 7, 'source': 'SYSTEM', 'type': 'USER_INPUT',
                'content': '<USER_REQUEST>\n' + agy_queue.delivery_text('再次从看板追问', 'req_board_002') + '\n</USER_REQUEST>',
            }, ensure_ascii=False) + '\n')
        self.assertTrue(agy_sessions.active_turn_is_board_driven(tpath))

        # Missing/None path returns False
        self.assertFalse(agy_sessions.active_turn_is_board_driven(None))
        self.assertFalse(agy_sessions.active_turn_is_board_driven(self.root / 'missing.jsonl'))

    def test_pending_desktop_question_parses_str_and_list_and_clears_when_answered(self):
        compact = self.logs / 'transcript.jsonl'
        qs = [
            {'question': '希望把 DMG 上传到哪里？', 'options': ['私有仓库 Pre-release', '公开仓库 Release']},
            {'question': '是否推送源码？', 'options': ['仅上传安装包', '同时推送源码'], 'is_multi_select': True},
        ]
        # 1. transcript.jsonl with JSON-string args.questions
        self.write_jsonl(compact, [
            {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'content': '<USER_REQUEST>\n发版\n</USER_REQUEST>'},
            {'step_index': 699, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
             'tool_calls': [{'name': 'ask_question', 'args': {'questions': json.dumps(qs, ensure_ascii=False)}}]},
        ])
        dq = agy_sessions.pending_desktop_question(compact)
        self.assertIsNotNone(dq)
        self.assertEqual(dq['step_index'], 699)
        self.assertEqual(len(dq['questions']), 2)
        self.assertEqual(dq['questions'][0]['question'], '希望把 DMG 上传到哪里？')

        # 2. transcript_full.jsonl alongside compact with native list args.questions takes priority
        full = self.logs / 'transcript_full.jsonl'
        self.write_jsonl(full, [
            {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'content': '<USER_REQUEST>\n发版\n</USER_REQUEST>'},
            {'step_index': 700, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
             'tool_calls': [{'name': 'ask_question', 'args': {'questions': qs}}]},
        ])
        dq_full = agy_sessions.pending_desktop_question(compact)
        self.assertIsNotNone(dq_full)
        self.assertEqual(dq_full['step_index'], 700)
        self.assertEqual(len(dq_full['questions']), 2)

        # 3. Once a subsequent tool result (GENERIC) arrives, pending_desktop_question returns None (cache invalidated)
        with full.open('a', encoding='utf-8') as f:
            f.write(json.dumps({
                'step_index': 701, 'source': 'MODEL', 'type': 'GENERIC', 'status': 'DONE',
                'content': 'User answered: 私有仓库 Pre-release',
            }, ensure_ascii=False) + '\n')
        self.assertIsNone(agy_sessions.pending_desktop_question(compact))

        # 4. Also returns None if followed by USER_INPUT, SYSTEM_MESSAGE, or ERROR_MESSAGE
        for step_type, source in (('USER_INPUT', 'USER_EXPLICIT'), ('SYSTEM_MESSAGE', 'SYSTEM'), ('ERROR_MESSAGE', 'SYSTEM')):
            alt = self.root / f'after_{step_type}.jsonl'
            self.write_jsonl(alt, [
                {'step_index': 10, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE',
                 'tool_calls': [{'name': 'ask_question', 'args': {'questions': qs}}]},
                {'step_index': 11, 'source': source, 'type': step_type, 'content': 'next step', 'error': 'boom'},
            ])
            self.assertIsNone(agy_sessions.pending_desktop_question(alt))

        # 5. Empty questions list returns None
        empty_q = self.root / 'empty_q.jsonl'
        self.write_jsonl(empty_q, [
            {'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE',
             'tool_calls': [{'name': 'ask_question', 'args': {'questions': []}}]},
        ])
        self.assertIsNone(agy_sessions.pending_desktop_question(empty_q))


class AntigravityQuestionRecoveryHttpTests(unittest.TestCase):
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
        self.native = 'df493b54-60d2-4da2-a225-a7add5dfcb54'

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
            patch.object(server.folder_picker, 'HOME', self.root),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        with agy_sessions._lock:
            agy_sessions._paths.clear()
            agy_sessions._desktop_question_cache.clear()
        self.addCleanup(lambda: (agy_sessions._paths.clear(), agy_sessions._desktop_question_cache.clear()))
        server.set_antigravity_transport_mode('app', self.data)
        self.board = None
        self.thread = None
        self.port = None
        self.origin = None
        self._port_patcher = None
        self._start_board()

    def _start_board(self):
        self._stop_board()
        self.board = server.Board(('127.0.0.1', 0), server.Handler)
        self.port = self.board.server_address[1]
        self.origin = f'http://127.0.0.1:{self.port}'
        (self.data / 'token').write_text(self.board.token, encoding='utf-8')
        self._port_patcher = patch.object(server, 'PORT', self.port)
        self._port_patcher.start()
        self.thread = threading.Thread(target=self.board.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True)
        self.thread.start()

    def _stop_board(self):
        if self._port_patcher is not None:
            self._port_patcher.stop()
            self._port_patcher = None
        if self.board is not None:
            try:
                self.board.shutdown()
            finally:
                self.board.server_close()
            self.board = None
            self.thread = None

    def tearDown(self):
        self._stop_board()

    def hook(self, event_name, **extra):
        payload = {
            'hookEventName': event_name,
            'conversationId': self.native,
            'workspacePaths': [str(self.workspace)],
            'cwd': str(self.workspace),
            'modelName': 'gemini-4-pro',
            'lastUserInput': '<USER_REQUEST>\n原会话任务\n</USER_REQUEST>',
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

    def poll_wait(self, ticket_id, replay=False):
        req = {'ticket': ticket_id}
        if replay:
            req['replay'] = True
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
        try:
            conn.request('POST', '/internal/antigravity-hooks/wait', json.dumps(req).encode(),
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

    def browser(self, method, path, body=None):
        headers = {'Host': f'127.0.0.1:{self.port}', 'User-Agent': 'Mozilla/5.0 TestBrowser'}
        if method in {'POST', 'PUT'}:
            headers['Origin'] = self.origin
            headers['Content-Type'] = 'application/json'
        raw = json.dumps(body).encode() if body is not None else None
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
        try:
            conn.request(method, path, body=raw, headers=headers)
            resp = conn.getresponse()
            data = resp.read()
            return resp.status, (json.loads(data) if data.startswith(b'{') else data)
        finally:
            conn.close()

    def _write_transcript(self, native_id, rows, filename='transcript_full.jsonl'):
        logs = self.gemini / 'antigravity' / 'brain' / native_id / '.system_generated' / 'logs'
        logs.mkdir(parents=True, exist_ok=True)
        path = logs / filename
        path.write_text(''.join(json.dumps(r, ensure_ascii=False) + '\n' for r in rows), encoding='utf-8')
        return path

    def _write_summary_db(self, native_id, status='CASCADE_RUN_STATUS_RUNNING', not_idle=1):
        app_dir = self.gemini / 'antigravity'
        app_dir.mkdir(parents=True, exist_ok=True)
        db = app_dir / 'conversation_summaries.db'
        con = sqlite3.connect(db)
        con.execute('''CREATE TABLE IF NOT EXISTS conversation_summaries (
            conversation_id TEXT, title TEXT, preview TEXT, step_count INT,
            last_modified_time TEXT, workspace_uris TEXT, status TEXT,
            agent_name TEXT, parent_conversation_id TEXT, nesting_depth INT,
            not_fully_idle INT, killed INT, last_user_input_time TEXT,
            last_user_input_step_index INT)''')
        con.execute('CREATE TABLE IF NOT EXISTS conversation_parents (conversation_id TEXT PRIMARY KEY, parent_id TEXT NOT NULL)')
        con.execute('DELETE FROM conversation_summaries WHERE conversation_id = ?', (native_id,))
        con.execute('INSERT INTO conversation_summaries VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)', (
            native_id, 'Tatai 发版任务', '预览', 700, '2026-11-23 01:45:05+00:00',
            json.dumps([self.workspace.as_uri()]), status, '', '', 0, not_idle, 0,
            '2026-11-23 01:44:10+00:00', 694,
        ))
        con.commit()
        con.close()

    def test_app_sidecar_followup_persists_across_restart_and_replayed_ask_question_reopens_ticket(self):
        tpath = self._write_transcript(self.native, [
            {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'content': '<USER_REQUEST>\n原任务\n</USER_REQUEST>'},
        ])
        sid = self.hook('PreInvocation', invocationNum=1, transcriptPath=str(tpath))['session_id']
        self.hook('Stop', executionNum=1, fullyIdle=True, transcriptPath=str(tpath))

        # Send follow-up via App Sidecar and let worker claim & deliver it
        st, _ = self.browser('POST', f'/api/sessions/{sid}/followup', {
            'prompt': '把安装包上传到 GitHub Release', 'client_request_id': 'req_restart_persist_1',
        })
        self.assertEqual(st, 202)
        _, polled = self.sidecar_post('/internal/antigravity-sidecar/poll', {
            'worker_id': 'w1', 'pid': 1001, 'has_agentapi': True, 'wait_seconds': 0.5,
        })
        job = polled['job']
        self.sidecar_post('/internal/antigravity-sidecar/complete', {
            'job_id': job['job_id'], 'ok': True, 'returncode': 0, 'stdout': 'ok', 'stderr': '',
        })

        # Model calls ask_question -> opens ticket t1
        questions = [{'question': '上传到哪个仓库？', 'options': ['现有仓库', '新建仓库']}]
        q1 = self.hook('PreToolUse', toolCall={'name': 'ask_question', 'args': {'questions': questions}})
        self.assertIsNone(q1['output'])
        t1 = q1['wait']['ticket']

        # Restart server.py (new Board on same DATA_DIR)
        self._start_board()

        # Restored board.followups must still have the active app_sidecar state
        self.assertIn(sid, self.board.followups)
        self.assertEqual(self.board.followups[sid].get('transport'), 'app_sidecar')
        self.assertEqual(self.board.followups[sid].get('status'), 'running')

        # Polling old ticket with replay=True reports lost=True
        wait_lost = self.poll_wait(t1, replay=True)
        self.assertTrue(wait_lost.get('lost'))

        # Re-posting PreToolUse (with replayed=True) re-opens a board question ticket instead of returning allow!
        q2 = self.hook('PreToolUse', replayed=True, toolCall={'name': 'ask_question', 'args': {'questions': questions}})
        self.assertIsNone(q2['output'])
        self.assertIsInstance(q2.get('wait'), dict)
        t2 = q2['wait']['ticket']
        _, q_list = self.browser('GET', f'/api/sessions/{sid}/questions')
        self.assertEqual(len(q_list['pending']), 1)
        self.assertFalse(q_list['pending'][0].get('desktop_only', False))

        # Completing the turn clears the persisted active sidecar followup so future restarts don't resurrect it
        self.hook('Stop', executionNum=2, fullyIdle=True, transcriptPath=str(tpath))
        self._start_board()
        self.assertNotIn(sid, self.board.followups)

    def test_pre_tool_use_fallback_layers_replayed_marker_and_transcript_tail(self):
        # Even when server.followups is empty, each fallback layer intercepts ask_question:
        sid = self.hook('PreInvocation', invocationNum=1)['session_id']
        self.board.followups.clear()

        # Layer A: replayed=True + JSON string questions
        q_str = json.dumps([{'question': '确认发布？', 'options': ['发布', '取消']}], ensure_ascii=False)
        res_replay = self.hook('PreToolUse', replayed=True, toolCall={'name': 'ask_question', 'args': {'questions': q_str}})
        self.assertIsNone(res_replay['output'])
        self.assertIsInstance(res_replay.get('wait'), dict)
        server.antigravity_waits(self.board).drop_session(sid)

        # Layer B: raw_last_user_input containing board envelope marker
        res_marker = self.hook(
            'PreToolUse',
            lastUserInput=agy_queue.delivery_text('继续发布', 'req_marker_001'),
            toolCall={'name': 'ask_question', 'args': {'questions': q_str}},
        )
        self.assertIsNone(res_marker['output'])
        self.assertIsInstance(res_marker.get('wait'), dict)
        server.antigravity_waits(self.board).drop_session(sid)

        # Layer C: transcript tail shows latest turn started from board SYSTEM_MESSAGE, even with old desktop lastUserInput
        tpath = self._write_transcript(self.native, [
            {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'content': '<USER_REQUEST>\n老桌面输入\n</USER_REQUEST>'},
            {'step_index': 1, 'source': 'SYSTEM', 'type': 'SYSTEM_MESSAGE',
             'content': '<SYSTEM_MESSAGE>\n[Message] content=' + agy_queue.delivery_text('看板追问', 'req_tail_001') + '\n</SYSTEM_MESSAGE>'},
        ])
        res_tail = self.hook(
            'PreToolUse',
            transcriptPath=str(tpath),
            lastUserInput='<USER_REQUEST>\n老桌面输入\n</USER_REQUEST>',
            toolCall={'name': 'ask_question', 'args': {'questions': q_str}},
        )
        self.assertIsNone(res_tail['output'])
        self.assertIsInstance(res_tail.get('wait'), dict)
        server.antigravity_waits(self.board).drop_session(sid)

        # Contrast: genuinely desktop-driven turn still passes through with allow
        tpath_desktop = self._write_transcript(self.native, [
            {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'content': '<USER_REQUEST>\n桌面直接问\n</USER_REQUEST>'},
        ])
        res_desktop = self.hook(
            'PreToolUse',
            transcriptPath=str(tpath_desktop),
            lastUserInput='<USER_REQUEST>\n桌面直接问\n</USER_REQUEST>',
            toolCall={'name': 'ask_question', 'args': {'questions': q_str}},
        )
        self.assertEqual(res_desktop['output'], {'decision': 'allow'})
        self.assertIsNone(res_desktop['wait'])

    def test_sync_antigravity_sessions_clears_stuck_status_pending_on_running_session(self):
        tpath = self._write_transcript(self.native, [
            {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'content': '<USER_REQUEST>\n长任务\n</USER_REQUEST>'},
        ])
        self._write_summary_db(self.native, status='CASCADE_RUN_STATUS_RUNNING', not_idle=1)
        sid = session_hosts.register('antigravity', self.native, str(self.workspace))
        with self.board.lock:
            self.board.sessions[sid] = {
                'session_id': sid,
                'provider': 'antigravity',
                'native_session_id': self.native,
                'title': 'Tatai 发版任务',
                'cwd': str(self.workspace),
                'project_name': self.workspace.name,
                'created_at': 100.0,
                'updated_at': 100.0,
                'last_activity_at': 100.0,
                'status': 'running',
                'status_pending': True,
                'observed_by_board': True,
            }
            self.board.antigravity_transcripts[sid] = tpath

        changed = server.sync_antigravity_sessions(self.board, gemini_home=self.gemini)
        self.assertTrue(changed)
        self.assertEqual(self.board.sessions[sid]['status'], 'running')
        self.assertFalse(self.board.sessions[sid]['status_pending'])

    def test_desktop_native_pending_question_surfaces_in_sessions_and_questions_api(self):
        qs = [
            {'question': '希望把 Tatai.dmg 上传到哪里？', 'options': ['私有仓库 Pre-release', '公开仓库 Release']},
            {'question': '是否同时推送源码？', 'options': ['仅安装包', '安装包+源码']},
        ]
        tpath = self._write_transcript(self.native, [
            {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'content': '<USER_REQUEST>\n打包发版\n</USER_REQUEST>'},
            {'step_index': 699, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
             'tool_calls': [{'name': 'ask_question', 'args': {'questions': json.dumps(qs, ensure_ascii=False)}}]},
        ], filename='transcript.jsonl')
        sid = self.hook('PreInvocation', invocationNum=1, transcriptPath=str(tpath))['session_id']

        # No wait ticket in antigravity_waits, yet transcript has unanswered ask_question and session is running
        self.assertEqual(server.antigravity_waits(self.board).pending(sid, 'question'), [])

        # /api/sessions must surface awaiting='question', needs_input=True, desktop_awaiting_question=True
        st_s, data_s = self.browser('GET', '/api/sessions')
        self.assertEqual(st_s, 200)
        task = next(t for t in data_s['sessions'] if t['session_id'] == sid)
        self.assertEqual(task.get('awaiting'), 'question')
        self.assertIs(task.get('needs_input'), True)
        self.assertIs(task.get('desktop_awaiting_question'), True)

        # GET /api/sessions/<sid>/questions must return a desktop_only question group
        st_q, data_q = self.browser('GET', f'/api/sessions/{sid}/questions')
        self.assertEqual(st_q, 200)
        self.assertTrue(data_q['connected'])
        self.assertEqual(len(data_q['pending']), 1)
        group = data_q['pending'][0]
        self.assertEqual(group['id'], 'desktop-699')
        self.assertEqual(group['kind'], 'antigravity')
        self.assertIs(group.get('desktop_only'), True)
        self.assertEqual(len(group['questions']), 2)
        self.assertEqual(group['questions'][0]['question'], '希望把 Tatai.dmg 上传到哪里？')
        self.assertEqual([o['label'] for o in group['questions'][0]['options']], ['私有仓库 Pre-release', '公开仓库 Release'])

        # Once user answers in Desktop App (GENERIC step appended), both endpoints clear the pending question
        with tpath.open('a', encoding='utf-8') as f:
            f.write(json.dumps({
                'step_index': 700, 'source': 'MODEL', 'type': 'GENERIC', 'status': 'DONE',
                'content': 'User selected 私有仓库 Pre-release',
            }, ensure_ascii=False) + '\n')

        _, data_s2 = self.browser('GET', '/api/sessions')
        task2 = next(t for t in data_s2['sessions'] if t['session_id'] == sid)
        self.assertNotIn('desktop_awaiting_question', task2)
        self.assertFalse(task2.get('needs_input'))
        self.assertIsNone(task2.get('awaiting'))

        _, data_q2 = self.browser('GET', f'/api/sessions/{sid}/questions')
        self.assertEqual(data_q2['pending'], [])

    def test_antigravity_stop_auto_nudges_once_preserves_board_driven_and_never_loops(self):
        step_2818_text = (
            '## 设计方案\n' + ('细节说明。' * 120) + '\n\n'
            '请在下方问题卡片确认 4 个关键设计细节点，确认后我就按你的选择开始实施：'
        )
        board_sys = (
            'The following is a <SYSTEM_MESSAGE> not actually sent by the user.\n\n'
            '<SYSTEM_MESSAGE>\n'
            '[Message] timestamp=2026-11-23T06:40:00Z sender=agentapi content='
            + agy_queue.delivery_text('请先出方案并确认细节', 'req_eat_2818')
            + '\n</SYSTEM_MESSAGE>'
        )
        tpath = self._write_transcript(self.native, [
            {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'content': '<USER_REQUEST>\n早期桌面问题\n</USER_REQUEST>'},
        ])
        sid = self.hook('PreInvocation', invocationNum=1, transcriptPath=str(tpath))['session_id']
        self.hook('Stop', executionNum=1, fullyIdle=True, transcriptPath=str(tpath))
        # Simulate active app_sidecar followup
        st, _ = self.browser('POST', f'/api/sessions/{sid}/followup', {
            'prompt': '请先出方案并确认细节', 'client_request_id': 'req_eat_2818',
        })
        self.assertEqual(st, 202)
        _, polled = self.sidecar_post('/internal/antigravity-sidecar/poll', {
            'worker_id': 'w1', 'pid': 2001, 'has_agentapi': True, 'wait_seconds': 0.5,
        })
        self.sidecar_post('/internal/antigravity-sidecar/complete', {
            'job_id': polled['job']['job_id'], 'ok': True, 'returncode': 0, 'stdout': 'ok', 'stderr': '',
        })
        tpath = self._write_transcript(self.native, [
            {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'content': '<USER_REQUEST>\n早期桌面问题\n</USER_REQUEST>'},
            {'step_index': 2816, 'source': 'SYSTEM', 'type': 'SYSTEM_MESSAGE', 'content': board_sys},
            {'step_index': 2818, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
             'content': step_2818_text, 'tool_calls': None},
        ])
        self.hook('PreInvocation', invocationNum=2, transcriptPath=str(tpath))

        # 1. First Stop on Step 2818 (NO_TOOL_CALL): returns continue with <session-board-auto-nudge> and keeps status='running'
        stop1 = self.hook(
            'Stop',
            executionNum=1,
            fullyIdle=True,
            terminationReason='NO_TOOL_CALL',
            transcriptPath=str(tpath),
            lastUserInput='<USER_REQUEST>\n早期桌面问题\n</USER_REQUEST>',
        )
        self.assertEqual(stop1['output'].get('decision'), 'continue')
        reason = stop1['output'].get('reason', '')
        self.assertIn('<session-board-auto-nudge>', reason)
        self.assertIn('ask_question', reason)
        with self.board.lock:
            self.assertEqual(self.board.sessions[sid]['status'], 'running')
            self.assertEqual(self.board.followups[sid]['status'], 'running')

        # 2. Host injects the auto-nudge SYSTEM_MESSAGE; verify read_messages hides it & active_turn_is_board_driven stays True
        with tpath.open('a', encoding='utf-8') as f:
            f.write(json.dumps({
                'step_index': 2819, 'source': 'SYSTEM', 'type': 'SYSTEM_MESSAGE',
                'content': f'<SYSTEM_MESSAGE>\n[Message] content={reason}\n</SYSTEM_MESSAGE>',
            }, ensure_ascii=False) + '\n')

        msgs, _ = agy_sessions.read_messages(tpath)
        self.assertFalse(any('<session-board-auto-nudge>' in m['text'] for m in msgs))
        self.assertTrue(agy_sessions.active_turn_is_board_driven(tpath))

        # 3. Even if board.followups were cleared, PreToolUse ask_question on the nudged step IS intercepted onto SessionBoard!
        saved_followups = dict(self.board.followups)
        self.board.followups.clear()
        q_res = self.hook(
            'PreToolUse',
            transcriptPath=str(tpath),
            lastUserInput='<USER_REQUEST>\n早期桌面问题\n</USER_REQUEST>',
            toolCall={'name': 'ask_question', 'args': {'questions': [{'question': '确认细节 1？', 'options': ['A', 'B']}]}},
        )
        self.assertIsNone(q_res['output'])
        self.assertIsInstance(q_res.get('wait'), dict)
        server.antigravity_waits(self.board).drop_session(sid)
        self.board.followups.update(saved_followups)

        # 4. If the model STILL ignores the nudge and emits another prose-only promise (Step 2820), Stop MUST NOT loop!
        with tpath.open('a', encoding='utf-8') as f:
            f.write(json.dumps({
                'step_index': 2820, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
                'content': '不好意思，请在下方问题卡片确认以上 4 个细节点：', 'tool_calls': None,
            }, ensure_ascii=False) + '\n')
        stop2 = self.hook(
            'Stop',
            executionNum=1,
            fullyIdle=True,
            terminationReason='NO_TOOL_CALL',
            transcriptPath=str(tpath),
            lastUserInput='<USER_REQUEST>\n早期桌面问题\n</USER_REQUEST>',
        )
        self.assertEqual(stop2['output'], {'decision': 'allow'})
        with self.board.lock:
            self.assertEqual(self.board.sessions[sid]['status'], 'completed')

    def test_antigravity_stop_does_not_nudge_same_anchor_desktop_restating_or_stopped(self):
        # A. Same step anchor fired twice without transcript change does NOT loop
        board_sys = '<SYSTEM_MESSAGE>\n[Message] content=' + agy_queue.delivery_text('继续', 'req_anchor_1') + '\n</SYSTEM_MESSAGE>'
        tpath = self._write_transcript(self.native, [
            {'step_index': 0, 'source': 'SYSTEM', 'type': 'SYSTEM_MESSAGE', 'content': board_sys},
            {'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
             'content': '请在下方问题卡片确认方案：', 'tool_calls': None},
        ])
        sid = self.hook('PreInvocation', invocationNum=1, transcriptPath=str(tpath))['session_id']
        first = self.hook('Stop', executionNum=1, fullyIdle=True, terminationReason='NO_TOOL_CALL', transcriptPath=str(tpath))
        self.assertEqual(first['output'].get('decision'), 'continue')
        second = self.hook('Stop', executionNum=1, fullyIdle=True, terminationReason='NO_TOOL_CALL', transcriptPath=str(tpath))
        self.assertEqual(second['output'], {'decision': 'allow'})

        # B. Pure desktop-driven turn is never auto-nudged
        native_desk = '11111111-2222-3333-4444-555555555555'
        tpath_desk = self._write_transcript(native_desk, [
            {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'content': '<USER_REQUEST>\n桌面提问\n</USER_REQUEST>'},
            {'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
             'content': '请在下方问题卡片确认方案：', 'tool_calls': None},
        ])
        self.hook('PreInvocation', conversationId=native_desk, invocationNum=1, transcriptPath=str(tpath_desk))
        res_desk = self.hook('Stop', conversationId=native_desk, executionNum=1, fullyIdle=True,
                             terminationReason='NO_TOOL_CALL', transcriptPath=str(tpath_desk))
        self.assertEqual(res_desk['output'], {'decision': 'allow'})

        # C. Restating confirmation_stage is never auto-nudged
        native_restate = '22222222-3333-4444-5555-666666666666'
        tpath_restate = self._write_transcript(native_restate, [
            {'step_index': 0, 'source': 'SYSTEM', 'type': 'SYSTEM_MESSAGE', 'content': board_sys},
            {'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
             'content': '请在下方问题卡片确认方案：', 'tool_calls': None},
        ])
        sid_restate = self.hook('PreInvocation', conversationId=native_restate, invocationNum=1, transcriptPath=str(tpath_restate))['session_id']
        with self.board.lock:
            self.board.followups[sid_restate] = {'transport': 'app_sidecar', 'status': 'running', 'confirmation_stage': 'restating'}
        res_restate = self.hook('Stop', conversationId=native_restate, executionNum=1, fullyIdle=True,
                                terminationReason='NO_TOOL_CALL', transcriptPath=str(tpath_restate))
        self.assertEqual(res_restate['output'], {'decision': 'allow'})

        # D. User-stopped session (root_sid in antigravity_stops) is never auto-nudged
        native_stop = '33333333-4444-5555-6666-777777777777'
        tpath_stop = self._write_transcript(native_stop, [
            {'step_index': 0, 'source': 'SYSTEM', 'type': 'SYSTEM_MESSAGE', 'content': board_sys},
            {'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
             'content': '请在下方问题卡片确认方案：', 'tool_calls': None},
        ])
        sid_stop = self.hook('PreInvocation', conversationId=native_stop, invocationNum=1, transcriptPath=str(tpath_stop))['session_id']
        with self.board.lock:
            server.antigravity_stops(self.board)[sid_stop] = time.time()
        res_stop = self.hook('Stop', conversationId=native_stop, executionNum=1, fullyIdle=True,
                             terminationReason='NO_TOOL_CALL', transcriptPath=str(tpath_stop))
        self.assertEqual(res_stop['output'], {'decision': 'allow'})

    def _claude_hook(self, event_name, native_id, **extra):
        payload = {
            'hook_event_name': event_name,
            'session_id': native_id,
            'cwd': str(self.workspace),
            **extra,
        }
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
        try:
            conn.request('POST', '/internal/claude-hooks', json.dumps(payload).encode(),
                         {'Content-Type': 'application/json', 'X-Board-Token': self.board.token})
            resp = conn.getresponse()
            body = json.loads(resp.read())
            self.assertEqual(resp.status, 200, body)
            return body
        finally:
            conn.close()

    def test_claude_stop_auto_nudges_once_for_cli_runner_and_respects_stop_hook_active(self):
        native_c = '44444444-5555-6666-7777-888888888888'
        sid = self._claude_hook('UserPromptSubmit', native_c, prompt='请设计方案')['session_id']
        promised_msg = '方案已整理完成。\n\n请在下方问题卡片确认 4 个关键设计细节点，确认后我就按你的选择开始实施：'

        # First CLI Stop nudges with decision='block' and keeps running
        r1 = self._claude_hook('Stop', native_c, cliRunner=True, prompt_id='turn-c1',
                               last_assistant_message=promised_msg, stop_hook_active=False)
        self.assertEqual(r1['output'].get('decision'), 'block')
        self.assertIn('<session-board-auto-nudge>', r1['output'].get('reason', ''))
        self.assertIn('AskUserQuestion', r1['output'].get('reason', ''))
        with self.board.lock:
            self.assertEqual(self.board.sessions[sid]['status'], 'running')

        # Second Stop with stop_hook_active=True does NOT nudge again
        r2 = self._claude_hook('Stop', native_c, cliRunner=True, prompt_id='turn-c1',
                               last_assistant_message=promised_msg, stop_hook_active=True)
        self.assertIsNone(r2['output'])

        # Same turn_id even with stop_hook_active=False does NOT nudge twice
        r3 = self._claude_hook('Stop', native_c, cliRunner=True, prompt_id='turn-c1',
                               last_assistant_message=promised_msg, stop_hook_active=False)
        self.assertIsNone(r3['output'])

        # Non-CLI Desktop Stop does NOT nudge
        r_desk = self._claude_hook('Stop', native_c, cliRunner=False, prompt_id='turn-c2',
                                   last_assistant_message=promised_msg, stop_hook_active=False)
        self.assertIsNone(r_desk['output'])


class PromisedQuestionCardAndStrippingTests(unittest.TestCase):
    def test_promised_uncalled_question_card_detector_precision(self):
        # Positive cases (including exact Step 2818 ending)
        positives = [
            '请在下方问题卡片确认 4 个关键设计细节点，确认后我就按你的选择开始实施：',
            ('很长的方案设计说明。\n' * 150) + '请在下方问题卡片确认 4 个关键设计细节点，确认后我就按你的选择开始实施：',
            '在下方问题卡片确认你的偏好后我再继续修改。',
            '先在提问卡片勾选要保留的模块',
            '待你在选项卡片拍板后再提交',
            '请确认以下 3 个关键设计细节点：',
            '请在下方选择最终方案:',
        ]
        for text in positives:
            with self.subTest(positive=text[-60:]):
                self.assertTrue(agy_sessions.promised_uncalled_question_card(text))

        # Negative cases (zero false positives on status summaries / distant mentions)
        negatives = [
            '',
            None,
            '已修复问题卡片不展示的问题。',
            '已修复问题卡片显示问题',
            '已完成所有修改，单测全部通过。',
            '问题卡片的样式与交互已经优化完成，欢迎验收。',
            '请在下方问题卡片确认。' + ('后续执行已经全部完成并通过了全部回归测试与验收。' * 25),
        ]
        for text in negatives:
            with self.subTest(negative=str(text)[-60:]):
                self.assertFalse(agy_sessions.promised_uncalled_question_card(text))

    def test_historical_and_updated_board_question_guidance_strip_cleanly(self):
        import claude_followups as claude_queue
        import claude_sessions

        # Updated guidance explicitly forbids mentioning 问题卡片 without invoking the tool
        self.assertIn('ask_question', agy_queue.BOARD_QUESTION_GUIDANCE)
        self.assertIn('问题卡片', agy_queue.BOARD_QUESTION_GUIDANCE)
        self.assertIn('AskUserQuestion', claude_queue.BOARD_QUESTION_GUIDANCE)
        self.assertIn('问题卡片', claude_queue.BOARD_QUESTION_GUIDANCE)

        old_agy_guidance = (
            '<session-board-interaction>\n'
            '这是一条看板转交的请求。如果执行某个操作需要用户本人确认或做选择，请调用 Antigravity 原生 ask_question 工具提问，'
            '在问题中写明具体操作与选项，等待用户在看板问题卡片上作答后再继续执行。\n'
            '</session-board-interaction>\n'
        )
        old_claude_guidance = (
            '<session-board-interaction>\n'
            '这是一条看板转交的请求。如果执行某个操作需要用户本人确认，请调用 Claude 原生 AskUserQuestion。'
            '在问题中写明具体操作和对象，提供“确认”和“取消”，等待用户在该问题卡片上作答。\n'
            '</session-board-interaction>\n'
        )

        # Antigravity strips BOTH old and new guidance
        old_agy_raw = (
            agy_queue.BOARD_MARKER + '\n<session-board-request>req_old_1234</session-board-request>\n'
            + old_agy_guidance + '历史追问正文'
        )
        new_agy_raw = agy_queue.delivery_text('新追问正文', 'req_new_1234')
        self.assertEqual(agy_sessions.extract_board_followup(old_agy_raw), ('历史追问正文', 'req_old_1234'))
        self.assertEqual(agy_sessions.extract_board_followup(new_agy_raw), ('新追问正文', 'req_new_1234'))

        # Claude strips BOTH old and new guidance
        old_claude_raw = (
            claude_queue.BOARD_MARKER + '\n<session-board-request>req_old_5678</session-board-request>\n'
            + old_claude_guidance + '历史 Claude 追问'
        )
        new_claude_raw = claude_queue.delivery_text('新 Claude 追问', 'req_new_5678')
        self.assertEqual(claude_sessions._board_followup(old_claude_raw), '历史 Claude 追问')
        self.assertEqual(claude_sessions._board_followup(new_claude_raw), '新 Claude 追问')

    def test_auto_nudge_hidden_in_antigravity_and_claude_transcript_readers(self):
        import claude_sessions

        with tempfile.TemporaryDirectory() as root:
            # Antigravity: SYSTEM_MESSAGE and USER_INPUT carrying <session-board-auto-nudge> are hidden
            agy_path = Path(root) / 'transcript.jsonl'
            nudge_body = '<session-board-auto-nudge>\n系统检测：请立即调用 ask_question\n</session-board-auto-nudge>'
            agy_rows = [
                {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'content': '<USER_REQUEST>\n需求A\n</USER_REQUEST>'},
                {'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'content': '请在下方问题卡片确认：', 'tool_calls': None},
                {'step_index': 2, 'source': 'SYSTEM', 'type': 'SYSTEM_MESSAGE', 'content': f'<SYSTEM_MESSAGE>\n[Message] content={nudge_body}\n</SYSTEM_MESSAGE>'},
                {'step_index': 3, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'content': f'<USER_REQUEST>\n{nudge_body}\n</USER_REQUEST>'},
                {'step_index': 4, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'content': '已补发问题卡片。', 'tool_calls': None},
            ]
            agy_path.write_text(''.join(json.dumps(r, ensure_ascii=False) + '\n' for r in agy_rows), encoding='utf-8')
            agy_msgs, _ = agy_sessions.read_messages(agy_path)
            self.assertEqual([m['text'] for m in agy_msgs], ['需求A', '请在下方问题卡片确认：', '已补发问题卡片。'])

            # Claude: user records with <session-board-auto-nudge> (with or without Stop hook feedback / isMeta) are hidden
            c_path = Path(root) / 'claude.jsonl'
            c_rows = [
                {'type': 'user', 'message': {'role': 'user', 'content': '帮我改下登录'}},
                {'type': 'assistant', 'message': {'role': 'assistant', 'content': [{'type': 'text', 'text': '请在下方问题卡片确认：'}]}},
                {'type': 'user', 'isMeta': True, 'message': {'role': 'user', 'content': 'Stop hook feedback:\n' + nudge_body}},
                {'type': 'user', 'message': {'role': 'user', 'content': [{'type': 'text', 'text': nudge_body}]}},
                {'type': 'assistant', 'message': {'role': 'assistant', 'content': [{'type': 'text', 'text': '好的，已提问。'}]}},
            ]
            c_path.write_text(''.join(json.dumps(r, ensure_ascii=False) + '\n' for r in c_rows), encoding='utf-8')
            c_msgs, _ = claude_sessions.read_messages(c_path)
            self.assertEqual([m['text'] for m in c_msgs], ['帮我改下登录', '请在下方问题卡片确认：', '好的，已提问。'])

    def test_uncalled_question_promise_step_checks_last_meaningful_record(self):
        with tempfile.TemporaryDirectory() as root:
            p1 = Path(root) / 'p1.jsonl'
            p1.write_text('\n'.join(json.dumps(r, ensure_ascii=False) for r in [
                {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'content': '<USER_REQUEST>\n做设计\n</USER_REQUEST>'},
                {'step_index': 2818, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
                 'content': '请在下方问题卡片确认 4 个关键设计细节点，确认后我就按你的选择开始实施：', 'tool_calls': None},
            ]) + '\n', encoding='utf-8')
            res = agy_sessions.uncalled_question_promise_step(p1)
            self.assertIsNotNone(res)
            self.assertEqual(res[0], 2818)
            self.assertIn('请在下方问题卡片确认', res[1])

            # Non-empty tool_calls -> None (model actually called ask_question!)
            p2 = Path(root) / 'p2.jsonl'
            p2.write_text(json.dumps({
                'step_index': 2818, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
                'content': '请在下方问题卡片确认：',
                'tool_calls': [{'name': 'ask_question', 'args': {'questions': []}}],
            }, ensure_ascii=False) + '\n', encoding='utf-8')
            self.assertIsNone(agy_sessions.uncalled_question_promise_step(p2))

            # Trailing GENERIC tool result -> None
            p3 = Path(root) / 'p3.jsonl'
            p3.write_text('\n'.join(json.dumps(r, ensure_ascii=False) for r in [
                {'step_index': 2818, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
                 'content': '请在下方问题卡片确认：', 'tool_calls': None},
                {'step_index': 2819, 'source': 'MODEL', 'type': 'GENERIC', 'content': 'ok'},
            ]) + '\n', encoding='utf-8')
            self.assertIsNone(agy_sessions.uncalled_question_promise_step(p3))


if __name__ == '__main__':
    unittest.main()
