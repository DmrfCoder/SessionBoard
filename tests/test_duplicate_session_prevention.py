"""Regression tests for duplicate/phantom session prevention across Antigravity, Team, and Claude flows."""
import http.client
import json
import os
from pathlib import Path
import sqlite3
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
import antigravity_sessions as agy_sessions
import cli_continuations
import cli_turn_runner
import folder_picker
import observed_sessions
import server
import session_hosts
from tatai import paths, storage
from tatai.core import board as core_board
from tatai.core import dispatch as core_dispatch
from tatai.core import team_orchestrator, teams
from tatai.hosts.antigravity import acp as agy_acp
from tatai.hosts.antigravity import app as antigravity_app
from tatai.hosts.antigravity import state as antigravity_state
from tatai.hosts.antigravity import watch as antigravity_watch
from tatai.web import handler as web_handler
from tatai.web.handlers import antigravity as antigravity_handlers

PNG_BYTES = (
    b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01'
    b'\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0'
    b'\x00\x00\x03\x01\x01\x00\xc9\xfe\x92\xef\x00\x00\x00\x00IEND\xaeB`\x82'
)


class ExtractConversationIdTests(unittest.TestCase):
    def test_extract_conversation_id_nested_response_and_json_no_regex_fallthrough(self):
        launch_id = '06c973af-4b29-4c31-8d11-7d67a0bce939'
        user_uuid = 'ffb5a397-5366-499e-953e-803148f9be60'
        project_uuid = 'c2f14682-c43b-4c92-ac4e-4a7db9638504'
        real_uuid = '5dce0adc-7626-481b-889d-a5d7ff72c99c'

        # 1) Nested `response.newConversation.conversationId` wins over earlier echoed prompt UUIDs
        payload_nested = json.dumps({
            'response': {
                'newConversation': {
                    'prompt': f'read /uploads/{launch_id}/img.png and check {user_uuid}',
                    'conversationId': real_uuid,
                },
            },
        })
        self.assertEqual(
            sidecar_worker.extract_conversation_id(payload_nested, exclude_ids={launch_id, user_uuid}),
            real_uuid,
        )

        # 2) Nested `response.cascadeId` / `response.newConversationId`
        self.assertEqual(
            sidecar_worker.extract_conversation_id(json.dumps({'response': {'cascadeId': real_uuid}})),
            real_uuid,
        )
        self.assertEqual(
            sidecar_worker.extract_conversation_id(json.dumps({'response': {'newConversationId': real_uuid}})),
            real_uuid,
        )

        # 3) Structured JSON without conversation ID field MUST NOT regex-scan prompt/projectId/error!
        payload_no_conv = json.dumps({
            'response': {
                'status': 'ok',
                'projectId': project_uuid,
                'prompt': f'read /uploads/{launch_id}/img.png check {user_uuid}',
            },
        })
        self.assertIsNone(sidecar_worker.extract_conversation_id(payload_no_conv))

        payload_err = json.dumps({
            'response': {},
            'error': f'source project_id "{project_uuid}" mismatch',
        })
        self.assertIsNone(sidecar_worker.extract_conversation_id(payload_err))

        # 4) Plain text skips excluded UUIDs and project_id prefixes, prefers explicit conversation label
        plain = f'project_id={project_uuid} prompt=/uploads/{launch_id}/a.png Created conversation {real_uuid}'
        self.assertEqual(
            sidecar_worker.extract_conversation_id(plain, exclude_ids={launch_id}),
            real_uuid,
        )
        self.assertIsNone(
            sidecar_worker.extract_conversation_id(
                f'project_id="{project_uuid}" echo /uploads/{launch_id}/a.png {user_uuid}',
                exclude_ids={launch_id, user_uuid},
            )
        )

    def test_execute_job_auto_excludes_prompt_launch_and_project_uuids(self):
        launch_id = '06c973af-4b29-4c31-8d11-7d67a0bce939'
        user_uuid = 'ffb5a397-5366-499e-953e-803148f9be60'
        real_uuid = '5dce0adc-7626-481b-889d-a5d7ff72c99c'
        prompt = f'请读取 /tmp/uploads/{launch_id}/abc.png 并查看会话 {user_uuid}'

        def fake_run_echo_only(cmd, **_kw):
            return subprocess.CompletedProcess(
                cmd, 0,
                stdout=f'Started with prompt: {prompt}\n',
                stderr='',
            )

        res1 = sidecar_worker.execute_job(
            {'job_id': 'j1', 'kind': 'new_conversation', 'prompt': prompt, 'launch_id': launch_id},
            ['agentapi'], True, run=fake_run_echo_only,
        )
        self.assertTrue(res1['ok'])
        self.assertIsNone(res1['conversation_id'])

        def fake_run_with_real(cmd, **_kw):
            return subprocess.CompletedProcess(
                cmd, 0,
                stdout=json.dumps({'response': {'prompt': prompt, 'conversationId': real_uuid}}),
                stderr='',
            )

        res2 = sidecar_worker.execute_job(
            {'job_id': 'j2', 'kind': 'new_conversation', 'prompt': prompt, 'launch_id': launch_id},
            ['agentapi'], True, run=fake_run_with_real,
        )
        self.assertTrue(res2['ok'])
        self.assertEqual(res2['conversation_id'], real_uuid)


class DuplicateSessionBoardTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.data = self.root / 'data'
        self.data.mkdir(parents=True)
        self.gemini = self.root / '.gemini'
        (self.gemini / 'antigravity' / 'brain').mkdir(parents=True)
        self.workspace = self.root / 'LarkAI'
        self.workspace.mkdir()

        patches = [
            patch.object(paths, 'DATA_DIR', self.data),
            patch.object(paths, 'UPLOADS_DIR', self.data / 'uploads'),
            patch.object(paths, 'DRAFTS_DIR', self.data / 'drafts'),
            patch.object(paths, 'CREATED_THREADS_FILE', self.data / 'created-threads.json'),
            patch.object(paths, 'READ_MARKERS_FILE', self.data / 'read-markers.json'),
            patch.object(paths, 'ARCHIVED_FILE', self.data / 'archived-sessions.json'),
            patch.object(paths, 'FOLLOWUP_REQUESTS_FILE', self.data / 'followup-requests.json'),
            patch.object(session_hosts, 'DATA_DIR', self.data),
            patch.object(session_hosts, 'DB', self.data / 'session-hosts.sqlite3'),
            patch.object(agy_sessions, 'GEMINI_HOME', self.gemini),
            patch.object(folder_picker, 'HOME', self.root.resolve()),
            patch.object(antigravity_app, 'wake_antigravity_app', return_value=False),
            patch.object(antigravity_handlers, 'wake_antigravity_app', return_value=False),
            patch.object(antigravity_app, 'direct_bridge_available', return_value=False),
            patch.object(antigravity_handlers, 'direct_bridge_available', return_value=False),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

        self.board = core_board.Board(('127.0.0.1', 0), web_handler.Handler)
        self.port = self.board.server_address[1]
        self.thread = threading.Thread(target=self.board.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self._stop_board)

    def _stop_board(self):
        self.board.shutdown()
        self.board.server_close()
        self.thread.join(timeout=3.0)

    def browser(self, method, path, body=None, *, content_type='application/json'):
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=15)
        try:
            headers = {'Origin': f'http://127.0.0.1:{self.port}'}
            raw = None
            if body is not None:
                headers['Content-Type'] = content_type
                raw = body if isinstance(body, bytes) else json.dumps(body).encode('utf-8')
            conn.request(method, path, body=raw, headers=headers)
            resp = conn.getresponse()
            data = resp.read()
            return resp.status, (json.loads(data) if data.strip() else {})
        finally:
            conn.close()

    def hook(self, event_name, **extra):
        payload = {
            'hookEventName': event_name,
            'conversationId': extra.pop('conversationId'),
            'cwd': extra.pop('cwd', str(self.workspace)),
            'workspacePaths': extra.pop('workspacePaths', [str(self.workspace)]),
            **extra,
        }
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=10)
        try:
            conn.request(
                'POST',
                '/internal/antigravity-hooks',
                body=json.dumps(payload).encode('utf-8'),
                headers={'Content-Type': 'application/json', 'X-Board-Token': self.board.token},
            )
            resp = conn.getresponse()
            return resp.status, json.loads(resp.read())
        finally:
            conn.close()

    def sidecar_post(self, path, payload):
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=10)
        try:
            conn.request(
                'POST',
                path,
                body=json.dumps(payload).encode('utf-8'),
                headers={'Content-Type': 'application/json', 'X-Board-Token': self.board.token},
            )
            resp = conn.getresponse()
            return resp.status, json.loads(resp.read())
        finally:
            conn.close()

    def test_ordinary_new_session_with_image_and_bogus_sidecar_ids_produces_single_session(self):
        # Seed an existing session whose native_session_id the user mentions in the new prompt
        existing_native = '11111111-2222-4333-8444-555555555555'
        existing_sid = session_hosts.register('antigravity', existing_native, str(self.workspace))
        self.board.sessions[existing_sid] = {
            'session_id': existing_sid,
            'provider': 'antigravity',
            'native_session_id': existing_native,
            'title': '已有老会话',
            'cwd': str(self.workspace),
            'created_at': time.time() - 3600,
            'updated_at': time.time() - 3600,
            'last_activity_at': time.time() - 3600,
            'status': 'completed',
            'observed_by_board': True,
        }

        draft_id = '99999999-8888-4777-8666-555555555555'
        up_st, up = self.browser('POST', f'/api/drafts/{draft_id}/uploads', PNG_BYTES, content_type='image/png')
        self.assertEqual(up_st, 201)

        real_native = '5dce0adc-7626-481b-889d-a5d7ff72c99c'
        claimed_holder = {}

        def fake_sidecar_worker():
            _, polled = self.sidecar_post('/internal/antigravity-sidecar/poll', {
                'worker_id': 'w1', 'pid': 2001, 'has_agentapi': True, 'wait_seconds': 3.0,
            })
            job = polled['job']
            claimed_holder['job'] = job
            # Simulate a buggy/stale sidecar posting launch_id as conversation_id!
            self.sidecar_post('/internal/antigravity-sidecar/complete', {
                'job_id': job['job_id'],
                'ok': True,
                'returncode': 0,
                'stdout': f'echo {job["launch_id"]} {existing_native}',
                'stderr': '',
                'conversation_id': job['launch_id'],
            })
            # 50ms later, Antigravity fires real PreInvocation hook
            time.sleep(0.05)
            self.hook(
                'PreInvocation',
                conversationId=real_native,
                invocationNum=1,
                lastUserInput=job['prompt'],
            )

        t = threading.Thread(target=fake_sidecar_worker, daemon=True)
        t.start()
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and not antigravity_state.antigravity_sidecar(self.board).is_connected():
            time.sleep(0.02)

        st, created = self.browser('POST', '/api/threads', {
            'host': 'antigravity',
            'projectId': str(self.workspace),
            'prompt': f'对比一下老会话 {existing_native} 和这张截图里的错误',
            'draftId': draft_id,
            'image_ids': [up['image_id']],
        })
        t.join(timeout=3.0)
        self.assertEqual(st, 201, created)
        launch_id = created['launchId']
        # Sidecar queue forwarded launch_id and exclude_ids
        self.assertEqual(claimed_holder['job'].get('launch_id'), launch_id)
        self.assertIn(launch_id, claimed_holder['job'].get('exclude_ids', []))
        self.assertIn(existing_native, claimed_holder['job'].get('exclude_ids', []))

        real_sid = session_hosts.canonical('antigravity', real_native)
        phantom_sid = session_hosts.canonical('antigravity', launch_id)
        self.assertEqual(created['threadId'], real_sid)
        self.assertFalse(created['pending'])
        self.assertNotIn(phantom_sid, self.board.sessions)
        # Existing session was untouched!
        self.assertEqual(self.board.sessions[existing_sid]['title'], '已有老会话')
        self.assertEqual(self.board.sessions[existing_sid]['status'], 'completed')

        # Only 2 total Antigravity sessions exist (the pre-existing one + the 1 new real one)
        _, listing = self.browser('GET', '/api/sessions')
        sids = [item['session_id'] for item in listing['sessions']]
        self.assertIn(real_sid, sids)
        self.assertIn(existing_sid, sids)
        self.assertNotIn(phantom_sid, sids)
        self.assertEqual(len(sids), 2)

    def test_authoritative_hook_replaces_and_deletes_mismatched_tentative_binding(self):
        launch_id = 'aaaaaaaa-1111-4222-8333-444444444444'
        tentative_native = 'bbbbbbbb-1111-4222-8333-444444444444'
        real_native = 'cccccccc-1111-4222-8333-444444444444'
        late_bogus_native = 'dddddddd-1111-4222-8333-444444444444'

        antigravity_state.antigravity_launches(self.board)[launch_id] = {
            'session_id': None,
            'cwd': str(self.workspace),
            'created_at': time.time(),
            'title': '测试替换占位绑定',
            'prompt': '测试替换占位绑定',
            'launch_req_id': 'launch_' + launch_id.replace('-', ''),
            'transport': 'app_sidecar',
            'excluded_conv_ids': {launch_id},
        }

        tentative_sid = antigravity_app._bind_antigravity_app_launch(
            self.board, launch_id, tentative_native, authoritative=False,
        )
        self.assertIsNotNone(tentative_sid)
        self.assertIn(tentative_sid, self.board.sessions)

        # Second non-authoritative bind must NOT create a second session
        dup_attempt = antigravity_app._bind_antigravity_app_launch(
            self.board, launch_id, late_bogus_native, authoritative=False,
        )
        self.assertEqual(dup_attempt, tentative_sid)
        self.assertNotIn(session_hosts.canonical('antigravity', late_bogus_native), self.board.sessions)

        # Authoritative hook arrives with the real native UUID -> cleans up tentative row from memory & SQLite!
        real_sid = antigravity_app._bind_antigravity_app_launch(
            self.board, launch_id, real_native, authoritative=True,
        )
        self.assertEqual(real_sid, session_hosts.canonical('antigravity', real_native))
        self.assertIn(real_sid, self.board.sessions)
        self.assertNotIn(tentative_sid, self.board.sessions)

        persisted = observed_sessions.read(self.board.observed_sessions_path)
        self.assertIn(real_sid, persisted)
        self.assertNotIn(tentative_sid, persisted)

        # Late non-authoritative call after authoritative binding returns real_sid and creates nothing
        late = antigravity_app._bind_antigravity_app_launch(
            self.board, launch_id, late_bogus_native, authoritative=False,
        )
        self.assertEqual(late, real_sid)
        self.assertNotIn(session_hosts.canonical('antigravity', late_bogus_native), self.board.sessions)

    def test_direct_hub_timeout_does_not_retry_second_hub_and_honors_hook_binding(self):
        # Set up two hubs and fake agentapi binary
        bin_dir = self.gemini / 'antigravity' / 'bin'
        bin_dir.mkdir(parents=True, exist_ok=True)
        agentapi = bin_dir / 'agentapi'
        agentapi.write_text('#!/bin/sh\nexit 0\n', encoding='utf-8')
        agentapi.chmod(0o755)

        hubs = [
            {'pid': 1001, 'http_port': 51001, 'csrf_token': 'csrf-1', 'app': 'antigravity'},
            {'pid': 1002, 'http_port': 51002, 'csrf_token': 'csrf-2', 'app': 'antigravity'},
        ]
        calls = []

        def fake_timeout_run(cmd, env=None, **_kw):
            calls.append((env or {}).get('ANTIGRAVITY_LS_ADDRESS'))
            raise subprocess.TimeoutExpired(cmd, timeout=0.1, output='', stderr='timed out')

        with patch.object(antigravity_app, 'discover_local_hubs', return_value=hubs):
            res = antigravity_app.run_direct_agentapi_job(
                {'job_id': 'j_to', 'kind': 'new_conversation', 'prompt': 'hello', 'cwd': str(self.workspace)},
                gemini_home=self.gemini,
                run=fake_timeout_run,
                timeout=0.1,
            )
        self.assertFalse(res['ok'])
        self.assertEqual(res['returncode'], 124)
        # MUST NOT retry new_conversation on hub #2 after timeout!
        self.assertEqual(calls, ['localhost:51001'])

        # In handle_create_antigravity_session, if hook already bound launch_id despite rc=124 timeout, return 201!
        real_native = 'eeeeeeee-1111-4222-8333-444444444444'

        def fake_direct_timeout_after_hook(job, timeout=12.0):
            # Simulate Antigravity starting the conversation & firing hook before CLI timed out
            self.hook(
                'PreInvocation',
                conversationId=real_native,
                invocationNum=1,
                lastUserInput=job['prompt'],
            )
            return {'job_id': job['job_id'], 'ok': False, 'returncode': 124, 'stdout': '', 'stderr': 'timed out', 'conversation_id': None}

        with (
            patch.object(antigravity_handlers, 'direct_bridge_available', return_value=True),
            patch.object(antigravity_handlers, 'run_direct_agentapi_job', side_effect=fake_direct_timeout_after_hook),
        ):
            st, created = self.browser('POST', '/api/threads', {
                'host': 'antigravity',
                'projectId': str(self.workspace),
                'prompt': '超时前已启动的会话',
            })
        self.assertEqual(st, 201, created)
        self.assertEqual(created['threadId'], session_hosts.canonical('antigravity', real_native))
        self.assertFalse(created['pending'])

    def test_disk_watch_correlates_unbound_app_launch(self):
        launch_id = '12121212-3434-4565-8787-909090909090'
        launch_req_id = 'launch_' + launch_id.replace('-', '')
        native_id = 'abababab-cdcd-4efe-8989-010101010101'

        antigravity_state.antigravity_launches(self.board)[launch_id] = {
            'session_id': None,
            'cwd': str(self.workspace),
            'created_at': time.time(),
            'title': '无钩子盘上关联测试',
            'prompt': '无钩子盘上关联测试',
            'launch_req_id': launch_req_id,
            'transport': 'app_sidecar',
            'excluded_conv_ids': {launch_id},
        }
        antigravity_state.antigravity_sidecar(self.board).register_launch_request(launch_req_id, launch_id)

        # Write a transcript on disk carrying `<session-board-request>launch_...`
        logs = self.gemini / 'antigravity' / 'brain' / native_id / '.system_generated' / 'logs'
        logs.mkdir(parents=True)
        tpath = logs / 'transcript.jsonl'
        envelope = agy_queue.delivery_text(f'请在工作目录 {self.workspace} 下处理以下任务：\n\n无钩子盘上关联测试', request_id=launch_req_id)
        tpath.write_text(
            json.dumps({
                'step_index': 0,
                'source': 'USER_EXPLICIT',
                'type': 'USER_INPUT',
                'created_at': '2026-12-04T01:35:00Z',
                'content': f'<USER_REQUEST>\n{envelope}\n</USER_REQUEST>',
            }, ensure_ascii=False) + '\n',
            encoding='utf-8',
        )
        # Seed conversation summary DB so discover_sessions picks it up
        conv_dir = self.gemini / 'antigravity' / 'conversations'
        conv_dir.mkdir(parents=True, exist_ok=True)
        (conv_dir / f'{native_id}.pb').write_bytes(b'dummy')

        with patch.object(agy_sessions, 'discover_sessions', return_value=([
            {
                'native_session_id': native_id,
                'title': '无钩子盘上关联测试',
                'cwd': str(self.workspace),
                'transcript_path': str(tpath),
                'created_at': time.time(),
                'updated_at': time.time(),
                'activity_at': time.time(),
                'running': True,
                'idle': False,
            },
        ], set())):
            changed, _ = antigravity_watch.sync_antigravity_sessions(self.board, gemini_home=self.gemini)

        self.assertTrue(changed)
        expected_sid = session_hosts.canonical('antigravity', native_id)
        info = antigravity_state.antigravity_launches(self.board)[launch_id]
        self.assertEqual(info['session_id'], expected_sid)
        self.assertTrue(info['bound_authoritative'])
        self.assertEqual(self.board.sessions[expected_sid]['launch_id'], launch_id)
        self.assertTrue(self.board.sessions[expected_sid]['created_by_board'])

    def test_board_startup_self_heals_live_phantom_duplicates(self):
        # Reproduce the exact two production phantom cases plus one legitimate session
        launch_a = '06c973af-4b29-4c31-8d11-7d67a0bce939'
        phantom_a_sid = session_hosts.canonical('antigravity', launch_a)
        real_a_native = '5dce0adc-7626-481b-889d-a5d7ff72c99c'
        real_a_sid = session_hosts.canonical('antigravity', real_a_native)

        team_root_sid = '637eb763-084f-4cb6-8ab7-394f107bb90d'
        launch_b = '77353264-39a2-4881-9b77-13a62989cf0c'
        phantom_b_sid = session_hosts.canonical('antigravity', team_root_sid)
        real_b_native = '451ec576-846b-4aba-a122-e4938ebf4a66'
        real_b_sid = session_hosts.canonical('antigravity', real_b_native)

        legit_launch = '77777777-8888-4999-8aaa-bbbbbbbbbbbb'
        legit_native = '11223344-5566-4777-8888-999999999999'
        legit_sid = session_hosts.canonical('antigravity', legit_native)

        now = time.time()
        rows = [
            {
                'session_id': phantom_a_sid, 'provider': 'antigravity', 'native_session_id': launch_a,
                'launch_id': launch_a, 'title': '假记录A', 'cwd': str(self.workspace),
                'status': 'running', 'created_by_board': True, 'observed_by_board': True,
                'created_at': now, 'updated_at': now,
            },
            {
                'session_id': real_a_sid, 'provider': 'antigravity', 'native_session_id': real_a_native,
                'launch_id': launch_a, 'title': '真记录A', 'cwd': str(self.workspace),
                'status': 'completed', 'last_event': 'Stop', 'created_by_board': True, 'observed_by_board': True,
                'created_at': now, 'updated_at': now,
            },
            {
                'session_id': team_root_sid, 'provider': 'antigravity', 'native_session_id': team_root_sid,
                'title': '多Agent根会话', 'cwd': str(self.workspace),
                'status': 'completed', 'last_event': 'team_created', 'is_team_root': True,
                'created_by_board': True, 'observed_by_board': True,
                'created_at': now, 'updated_at': now,
            },
            {
                'session_id': phantom_b_sid, 'provider': 'antigravity', 'native_session_id': team_root_sid,
                'launch_id': launch_b, 'title': '[主控] 假记录B', 'cwd': str(self.workspace),
                'status': 'running', 'is_team_worker': True, 'created_by_board': True, 'observed_by_board': True,
                'created_at': now, 'updated_at': now,
            },
            {
                'session_id': real_b_sid, 'provider': 'antigravity', 'native_session_id': real_b_native,
                'launch_id': launch_b, 'title': '真记录B', 'cwd': str(self.workspace),
                'status': 'completed', 'last_event': 'board_stopped', 'is_team_worker': True,
                'created_by_board': True, 'observed_by_board': True,
                'created_at': now, 'updated_at': now,
            },
            {
                'session_id': legit_sid, 'provider': 'antigravity', 'native_session_id': legit_native,
                'launch_id': legit_launch, 'title': '正常新建会话', 'cwd': str(self.workspace),
                'status': 'running', 'created_by_board': True, 'observed_by_board': True,
                'created_at': now, 'updated_at': now,
            },
        ]
        storage.upsert_observed_sessions(self.data, rows)
        storage.save_created_threads(self.data, {r['session_id']: r for r in rows})

        fresh = core_board.Board(('127.0.0.1', 0), web_handler.Handler)
        self.addCleanup(fresh.server_close)

        self.assertNotIn(phantom_a_sid, fresh.sessions)
        self.assertNotIn(phantom_b_sid, fresh.sessions)
        self.assertIn(real_a_sid, fresh.sessions)
        self.assertIn(real_b_sid, fresh.sessions)
        self.assertIn(team_root_sid, fresh.sessions)
        self.assertIn(legit_sid, fresh.sessions)

        reloaded_obs = observed_sessions.read(fresh.observed_sessions_path)
        reloaded_ct = storage.load_created_threads(self.data)
        self.assertNotIn(phantom_a_sid, reloaded_obs)
        self.assertNotIn(phantom_b_sid, reloaded_obs)
        self.assertNotIn(phantom_a_sid, reloaded_ct)
        self.assertNotIn(phantom_b_sid, reloaded_ct)
        self.assertIn(legit_sid, reloaded_obs)

    def test_acp_resume_fallback_clears_stale_native_id_before_session_new(self):
        old_native = '11111111-1111-4111-8111-111111111111'
        new_native = '22222222-2222-4222-8222-222222222222'
        root_sid = session_hosts.register('antigravity', old_native, str(self.workspace))
        bound = []

        def on_sid(nid, active_runner):
            bound.append((nid, active_runner.resume_failed))
            cli_continuations.bind_child(root_sid, 'antigravity', nid, fork_msg_count=0, app_anchor_count=0, mode='handoff', cwd=str(self.workspace))

        runner = agy_acp.AcpTurnRunner(
            root_session_id=root_sid,
            cwd=str(self.workspace),
            prompt='orig',
            tier='turbo',
            target_native_id=old_native,
            resume_fallback_prompt='handoff prompt',
            on_session_id=on_sid,
        )
        runner.real_cwd = str(self.workspace)
        runner.agent_capabilities = {'loadSession': True}
        self.board.followups[root_sid] = {'provider': 'antigravity', 'status': 'running', 'bridge': runner}

        observed_during_new = []

        def fake_call(method, params, timeout=None):
            if method == 'session/load':
                raise agy_acp.AcpError('session not found')
            if method == 'session/new':
                observed_during_new.append(runner.native_session_id)
                # Simulate early SessionStart hook firing synchronously during session/new!
                child_sid = session_hosts.register('antigravity', new_native, str(self.workspace))
                resolved_root, is_child = core_dispatch.resolve_board_session(
                    self.board, 'antigravity', child_sid, new_native, root_sid, str(self.workspace),
                )
                observed_during_new.append((resolved_root, is_child))
                return {'sessionId': new_native}
            raise AssertionError(f'unexpected method: {method}')

        with patch.object(runner, '_call', side_effect=fake_call):
            runner._open_session()

        self.assertIsNone(observed_during_new[0])
        self.assertEqual(observed_during_new[1], (root_sid, True))
        self.assertNotIn(session_hosts.canonical('antigravity', new_native), self.board.excluded_sessions)
        self.assertEqual(bound, [(new_native, True)])

    def test_antigravity_cli_team_worker_registers_launch_before_start(self):
        root_sid = '99999999-1111-4222-8333-444444444444'
        worker_native = '88888888-1111-4222-8333-444444444444'
        self.board.sessions[root_sid] = {
            'session_id': root_sid, 'provider': 'antigravity', 'is_team_root': True,
            'title': '协同根会话', 'cwd': str(self.workspace), 'status': 'running',
            'created_by_board': True, 'observed_by_board': True,
            'created_at': time.time(), 'updated_at': time.time(),
        }
        seen_early_hook = {}

        class FakeCliRunner:
            def __init__(self, *args, **kwargs):
                self.env = kwargs.get('env') or {}
                self.on_session_id = kwargs.get('on_session_id')
                self.session_ready = threading.Event()
                self.native_session_id = None
                self.completed = False

            def bind_external_native_id(self, nid):
                self.native_session_id = nid
                if self.on_session_id:
                    self.on_session_id(nid, self)
                self.session_ready.set()
                return True

            def start(self):
                lid = self.env.get('SESSION_BOARD_AGY_LAUNCH_ID')
                seen_early_hook['registered_before_start'] = lid in antigravity_state.antigravity_launches(self.board_ref)
                # Fire early SessionStart hook before ACP returns session/new
                self.test_ref.hook(
                    'SessionStart',
                    conversationId=worker_native,
                    launchId=lid,
                    cliRunner=True,
                )

        FakeCliRunner.board_ref = self.board
        FakeCliRunner.test_ref = self

        role = {'id': 'coder', 'name': '工程师', 'mention': 'coder', 'host': 'antigravity', 'harness': 'cli'}
        with (
            patch.object(team_orchestrator, '_use_legacy_agy_cli', return_value=False),
            patch.object(agy_acp, 'AcpTurnRunner', FakeCliRunner),
            patch.object(team_orchestrator, 'schedule_hide_background_conversation'),
        ):
            wsid, _, transport = team_orchestrator._launch_or_resume_antigravity_worker(
                self.board, root_sid, role, str(self.workspace),
                '执行编码任务', '执行编码任务', [], None, harness_override='cli',
            )

        self.assertTrue(seen_early_hook.get('registered_before_start'))
        self.assertEqual(transport, 'cli')
        self.assertEqual(wsid, session_hosts.canonical('antigravity', worker_native))
        self.assertTrue(self.board.sessions[wsid].get('is_team_worker'))
        _, listing = self.browser('GET', '/api/sessions')
        visible_sids = {item['session_id'] for item in listing['sessions']}
        self.assertIn(root_sid, visible_sids)
        self.assertNotIn(wsid, visible_sids)

    def test_failed_team_and_claude_create_rolls_back_phantom_session(self):
        # 1) Team creation failure rolls back board.sessions, observed_sessions, and created_threads
        with patch.object(team_orchestrator, 'start_team_turn', side_effect=RuntimeError('boom')):
            st, err = self.browser('POST', '/api/threads', {
                'host': 'team',
                'folderPath': str(self.workspace),
                'prompt': '失败的多Agent创建不应残留幽灵会话',
                'trustFolder': True,
            })
        self.assertEqual(st, 503, err)
        self.assertEqual(self.board.sessions, {})
        self.assertEqual(observed_sessions.read(self.board.observed_sessions_path), {})
        self.assertEqual(storage.load_created_threads(self.data), {})

        # 2) Claude creation failure during runner.start() rolls back board.sessions and observed_sessions
        with (
            patch('claude_launch.is_trusted', return_value=True),
            patch.object(cli_turn_runner.CliTurnRunner, 'start', side_effect=OSError('claude spawn failed')),
        ):
            st2, err2 = self.browser('POST', '/api/threads', {
                'host': 'claude',
                'folderPath': str(self.workspace),
                'prompt': '失败的Claude创建不应残留幽灵会话',
            })
        self.assertEqual(st2, 503, err2)
        self.assertEqual(self.board.sessions, {})
        self.assertEqual(observed_sessions.read(self.board.observed_sessions_path), {})

    def test_sidecar_complete_cannot_hijack_existing_session_or_team_root(self):
        # 1) Existing Antigravity session must not be hijacked by a non-authoritative stdout UUID
        existing_native = '44444444-5555-4666-8777-888888888888'
        existing_sid = session_hosts.register('antigravity', existing_native, str(self.workspace))
        self.board.sessions[existing_sid] = {
            'session_id': existing_sid, 'provider': 'antigravity', 'native_session_id': existing_native,
            'title': '原会话不能被劫持', 'cwd': str(self.workspace), 'status': 'completed',
            'last_event': 'Stop', 'observed_by_board': True,
            'created_at': time.time() - 100, 'updated_at': time.time() - 100,
        }
        # 2) Existing virtual Team Root session (session_id is UUID4, native == session_id)
        team_root_sid = '637eb763-084f-4cb6-8ab7-394f107bb90d'
        self.board.sessions[team_root_sid] = {
            'session_id': team_root_sid, 'provider': 'antigravity', 'native_session_id': team_root_sid,
            'title': '协同根会话', 'cwd': str(self.workspace), 'status': 'running',
            'is_team_root': True, 'created_by_board': True, 'observed_by_board': True,
            'created_at': time.time() - 50, 'updated_at': time.time() - 50,
        }

        launch_id = '77353264-39a2-4881-9b77-13a62989cf0c'
        antigravity_state.antigravity_launches(self.board)[launch_id] = {
            'session_id': None, 'cwd': str(self.workspace), 'created_at': time.time(),
            'title': '[主控架构师] 派单', 'prompt': '派单',
            'launch_req_id': 'launch_' + launch_id.replace('-', ''),
            'transport': 'app_sidecar', 'is_team_worker': True,
            'team_root_session_id': team_root_sid,
            'excluded_conv_ids': {launch_id, team_root_sid},
        }
        # Even if sidecar complete runs apply_antigravity_job_result with team_root_sid or existing_native:
        antigravity_app.apply_antigravity_job_result(
            self.board,
            {'job_id': 'sc_1', 'kind': 'new_conversation', 'launch_id': launch_id},
            {'ok': True, 'conversation_id': team_root_sid, 'stdout': '', 'stderr': ''},
        )
        antigravity_app.apply_antigravity_job_result(
            self.board,
            {'job_id': 'sc_2', 'kind': 'new_conversation', 'launch_id': launch_id},
            {'ok': True, 'conversation_id': existing_native, 'stdout': '', 'stderr': ''},
        )
        # Neither bogus ID got bound; no phantom created; existing sessions completely untouched
        self.assertIsNone(antigravity_state.antigravity_launches(self.board)[launch_id]['session_id'])
        self.assertNotIn(session_hosts.canonical('antigravity', team_root_sid), self.board.sessions)
        self.assertEqual(self.board.sessions[existing_sid]['status'], 'completed')
        self.assertNotIn('launch_id', self.board.sessions[existing_sid])


if __name__ == '__main__':
    unittest.main()
