"""Loopback routing, state and privacy for Claude Hook observation (P1)."""
import base64
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib import error, request

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import claude_hook_dispatch
import claude_sessions
import observed_sessions
import server
import session_hosts as hosts

NATIVE = '1a2b3c4d-0000-4000-8000-0000000000aa'
PNG = b'\x89PNG\r\n\x1a\n' + b'\x01' * 8


class ClaudeHTTPTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.projects = self.root / 'projects'
        (self.projects / '-work-demo').mkdir(parents=True)
        self.transcript = self.projects / '-work-demo' / (NATIVE + '.jsonl')
        for target, name, value in [(hosts, 'DATA_DIR', self.root), (hosts, 'DB', self.root / 'hosts.sqlite3'),
                                    (claude_hook_dispatch, 'PROJECTS_DIR', self.projects),
                                    (claude_sessions, 'PROJECTS_DIR', self.projects),
                                    (server, 'DATA_DIR', self.root)]:
            p = patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)
        claude_sessions._paths.clear()
        board = ThreadingHTTPServer(('127.0.0.1', 0), server.Handler)
        board.token = 'test-token'
        board.lock = threading.RLock()
        board.transcript_lock = threading.Lock()
        board.sessions, board.excluded_sessions, board.transcripts = {}, set(), {}
        board.claude_transcripts, board.followups, board.rollout_paths = {}, {}, {}
        self.board = board
        self.thread = threading.Thread(target=board.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.stop)
        self.sid = hosts.canonical('claude', NATIVE)

    def stop(self):
        self.board.shutdown()
        self.board.server_close()
        self.thread.join()

    def call(self, method, path, payload=None, token='test-token', origin=None):
        headers = {'Host': '127.0.0.1'}
        if payload is not None:
            headers['Content-Type'] = 'application/json'
        if token:
            headers['X-Board-Token'] = token
        if origin:
            headers['Origin'] = origin
        req = request.Request(f'http://127.0.0.1:{self.board.server_port}{path}',
                              None if payload is None else json.dumps(payload).encode(), headers, method=method)
        try:
            with request.urlopen(req, timeout=3) as response:
                body = response.read()
                kind = response.headers.get('Content-Type', '')
                return response.status, json.loads(body) if 'json' in kind else body
        except error.HTTPError as exc:
            body = exc.read()
            exc.close()
            try:
                return exc.code, json.loads(body)
            except ValueError:
                return exc.code, None

    def hook(self, name, **fields):
        raw = {'hook_event_name': name, 'session_id': NATIVE, 'cwd': '/work/demo',
               'transcript_path': str(self.transcript), **fields}
        return self.call('POST', '/internal/claude-hooks', raw)

    def write(self, *records):
        with self.transcript.open('a', encoding='utf-8') as out:
            for record in records:
                out.write(json.dumps(record, ensure_ascii=False) + '\n')

    def test_authentication_precedes_registration(self):
        raw = {'hook_event_name': 'UserPromptSubmit', 'session_id': NATIVE, 'prompt': 'x'}
        self.assertEqual(self.call('POST', '/internal/claude-hooks', raw, token='wrong')[0], 403)
        self.assertEqual(self.call('POST', '/internal/claude-hooks', raw, origin='https://example.com')[0], 403)
        self.assertFalse(hosts.DB.exists())
        self.assertEqual(self.call('POST', '/internal/claude-hooks', {**raw, 'session_id': 'not-a-uuid'})[0], 400)

    def test_lifecycle_from_prompt_to_completion(self):
        status, value = self.hook('SessionStart', source='startup')
        self.assertEqual((status, value['output']), (200, None))
        self.assertNotIn(self.sid, self.board.sessions, 'a session joins with its first real prompt')
        self.hook('UserPromptSubmit', prompt='<task-notification>\n<task-id>x</task-id>')
        self.assertNotIn(self.sid, self.board.sessions)

        self.hook('UserPromptSubmit', prompt='修复登录\n细节', prompt_id='p1')
        task = self.board.sessions[self.sid]
        self.assertEqual((task['provider'], task['native_session_id'], task['status']), ('claude', NATIVE, 'running'))
        self.assertEqual((task['title'], task['project_name'], task['turn_id']), ('修复登录', 'demo', 'p1'))
        self.assertEqual(hosts.owner(self.sid)['provider'], 'claude')

        self.hook('UserPromptSubmit', prompt='继续', session_title='登录修复')
        self.assertEqual(task['title'], '登录修复')

        self.hook('PermissionRequest', tool_name='Bash')
        self.assertTrue(task['needs_input'])
        self.hook('PostToolUse', tool_name='Bash')
        self.assertFalse(task['needs_input'])
        self.hook('Notification', notification_type='permission_prompt')
        self.assertTrue(task['needs_input'])

        # Child agents never finish or start the owning conversation.
        self.hook('Stop', agent_id='a1', agent_type='general-purpose')
        self.hook('SubagentStop', agent_id='a1')
        self.assertEqual(task['status'], 'running')

        usage = {'input_tokens': 3, 'output_tokens': 7}
        self.write({'type': 'assistant', 'message': {'id': 'm', 'model': 'claude-opus-5-5', 'usage': usage,
                                                       'content': [{'type': 'text', 'text': '好了'}]}})
        self.hook('Stop', stop_hook_active=False, last_assistant_message='好了')
        self.assertEqual((task['status'], task['needs_input'], task['app_unread']), ('completed', False, True))
        self.assertEqual((task['model'], task['last_turn_tokens']), ('claude-opus-5-5', 10))
        self.assertIsInstance(task['last_turn_duration_ms'], int)

        saved = observed_sessions.metadata(task)
        self.assertEqual(saved['provider'], 'claude')
        self.assertNotIn('turn_started_at', saved)

    def test_session_end_closes_a_running_turn_without_unread(self):
        self.hook('UserPromptSubmit', prompt='做事')
        self.hook('SessionEnd', reason='other')
        task = self.board.sessions[self.sid]
        self.assertEqual((task['status'], task['app_unread']), ('completed', False))

    def test_foreign_transcript_path_is_ignored(self):
        outside = self.root / (NATIVE + '.jsonl')
        outside.write_text('')
        self.call('POST', '/internal/claude-hooks', {'hook_event_name': 'UserPromptSubmit', 'session_id': NATIVE,
                                                      'prompt': 'x', 'transcript_path': str(outside)})
        self.assertNotIn(self.sid, self.board.claude_transcripts)

    def test_messages_and_images_come_from_the_hosts_transcript(self):
        data = base64.b64encode(PNG).decode()
        self.write({'type': 'user', 'origin': {'kind': 'human'}, 'timestamp': 't1',
                    'message': {'role': 'user', 'content': [{'type': 'text', 'text': '看图'},
                                {'type': 'image', 'source': {'type': 'base64', 'media_type': 'image/png', 'data': data}}]}},
                   {'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': '处理中'}]}},
                   {'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': '完成'}]}})
        self.hook('UserPromptSubmit', prompt='看图')
        status, value = self.call('GET', f'/api/sessions/{self.sid}/messages')
        self.assertEqual(status, 200)
        self.assertEqual([(m['role'], m['text'], m['phase']) for m in value['messages']],
                         [('user', '看图', None), ('assistant', '处理中', 'commentary'), ('assistant', '完成', 'final_answer')])
        self.assertEqual(value['messages'][0]['images'][0]['url'], f'/api/sessions/{self.sid}/images/0/0')
        status, body = self.call('GET', f'/api/sessions/{self.sid}/images/0/0')
        self.assertEqual((status, body), (200, PNG))

    def test_board_actions_are_refused_for_claude_sessions(self):
        self.hook('UserPromptSubmit', prompt='x')
        for suffix in ('followup', 'interrupt', 'approval', 'questions', 'uploads'):
            status, value = self.call('POST', f'/api/sessions/{self.sid}/{suffix}', {'prompt': 'hi'},
                                      origin=f'http://127.0.0.1:{server.PORT}')
            self.assertEqual(status, 409, suffix)
            self.assertIn('Claude', value['error'])

    def test_codex_only_maintenance_skips_claude_sessions(self):
        self.board.sessions[self.sid] = {'session_id': self.sid, 'provider': 'claude', 'status': 'running',
                                         'status_pending': True, 'updated_at': 1}
        with patch.object(server, 'native_session_idle', side_effect=AssertionError('Codex App queried')):
            server.reconcile_observed_status(self.board)
        self.assertTrue(self.board.sessions[self.sid]['status_pending'])

    def test_desktop_metadata_supplies_title_and_local_id(self):
        self.board.sessions[self.sid] = {'session_id': self.sid, 'provider': 'claude', 'native_session_id': NATIVE,
                                         'title': '旧'}
        self.assertTrue(server.apply_claude_metadata(self.board, {NATIVE: {'title': '新', 'desktop_local_id': 'local_x1'}}))
        self.assertEqual(self.board.sessions[self.sid]['title'], '新')
        self.assertEqual(observed_sessions.metadata(self.board.sessions[self.sid])['desktop_local_id'], 'local_x1')
        self.assertFalse(server.apply_claude_metadata(self.board, {NATIVE: {'title': '新'}}))


if __name__ == '__main__':
    unittest.main()
