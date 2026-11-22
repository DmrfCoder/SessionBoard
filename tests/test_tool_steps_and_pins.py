"""Tests for G11 unified tool_steps extraction (Codex/Claude/Antigravity) and session pinning API."""
import http.client
import json
from pathlib import Path
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))

import antigravity_sessions
import claude_sessions
import session_hosts
from tatai import paths
from tatai.core import board as core_board
from tatai.core import transcripts as core_transcripts
from tatai.web import handler as web_handler
from tatai.web import routes as web_routes
from tatai.web.handlers import antigravity as antigravity_handlers
from tatai.web.handlers import claude as claude_handlers
from tatai.web.handlers import followups as followup_handlers

VALID_TOOL_KINDS = {'command', 'read', 'edit', 'search', 'web', 'agent', 'question', 'tool'}


def write_jsonl(path, records, *, append=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = 'a' if append else 'w'
    with path.open(mode, encoding='utf-8') as out:
        for record in records:
            out.write(json.dumps(record, ensure_ascii=False) + '\n')


class UnifiedToolStepsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.data = self.root / 'data'
        self.data.mkdir(parents=True)
        self.gemini = self.root / '.gemini'
        self.claude_projects = self.root / '.claude' / 'projects'
        self.codex_sessions = self.root / '.codex' / 'sessions'
        for target, attr, val in [
            (session_hosts, 'DATA_DIR', self.data),
            (session_hosts, 'DB', self.data / 'session-hosts.sqlite3'),
            (paths, 'DATA_DIR', self.data),
            (paths, 'SESSIONS_DIR', self.codex_sessions),
            (claude_sessions, 'PROJECTS_DIR', self.claude_projects),
            (antigravity_sessions, 'GEMINI_HOME', self.gemini),
        ]:
            p = patch.object(target, attr, val)
            p.start()
            self.addCleanup(p.stop)
        claude_sessions._paths.clear()
        antigravity_sessions._paths.clear()
        self.addCleanup(claude_sessions._paths.clear)
        self.addCleanup(antigravity_sessions._paths.clear)

    def make_board(self):
        return SimpleNamespace(
            lock=threading.RLock(),
            transcript_lock=threading.RLock(),
            sessions={},
            transcripts={},
            rollout_paths={},
            claude_transcripts={},
            antigravity_transcripts={},
        )

    def assert_valid_tool_steps(self, steps):
        self.assertIsInstance(steps, list)
        self.assertTrue(len(steps) > 0)
        for step in steps:
            self.assertEqual(set(step.keys()), {'name', 'kind', 'summary', 'count'})
            self.assertIsInstance(step['name'], str)
            self.assertTrue(1 <= len(step['name']) <= 64)
            self.assertIn(step['kind'], VALID_TOOL_KINDS)
            self.assertIsInstance(step['summary'], str)
            self.assertLessEqual(len(step['summary']), 160)
            self.assertNotIn('\n', step['summary'])
            self.assertIsInstance(step['count'], int)
            self.assertGreaterEqual(step['count'], 1)

    def test_codex_extracts_function_calls_custom_patch_and_streams_revisions(self):
        board = self.make_board()
        sid = '01a13323-1f19-7ec2-af68-1fe2ce0cd701'
        rollout = self.codex_sessions / '2026' / '11' / '22' / f'rollout-2026-11-22-{sid}.jsonl'
        long_cmd = 'pytest ' + ' '.join(f'tests/test_{i}.py' for i in range(40))
        patch_body = (
            '*** Begin Patch\n'
            '*** Update File: tatai/web/routes.py\n'
            '@@\n-old\n+new\n'
            '*** Add File: tests/test_new.py\n'
            '+pass\n'
            '*** End Patch'
        )
        write_jsonl(rollout, [
            {'type': 'session_meta', 'timestamp': '2026-11-22T10:00:00Z',
             'payload': {'id': sid, 'originator': 'Codex Desktop', 'source': 'vscode', 'cwd': '/work/demo'}},
            {'type': 'response_item', 'timestamp': '2026-11-22T10:00:01Z',
             'payload': {'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': '修一下路由并跑测试'}]}},
            {'type': 'response_item', 'timestamp': '2026-11-22T10:00:02Z',
             'payload': {'type': 'function_call', 'name': 'exec_command',
                         'arguments': json.dumps({'cmd': long_cmd + '\necho ignored second line'})}},
            {'type': 'response_item', 'timestamp': '2026-11-22T10:00:03Z',
             'payload': {'type': 'function_call_output', 'output': 'HUGE_STDOUT_' * 500}},
        ])
        board.sessions[sid] = {'session_id': sid, 'provider': 'codex', 'status': 'running'}
        board.rollout_paths[sid] = rollout

        # First incremental read while turn is still running: tool-only commentary appears immediately
        first = core_transcripts.read_transcript(board, sid)
        self.assertEqual(len(first['messages']), 2)
        self.assertEqual(first['messages'][1]['phase'], 'commentary')
        self.assertEqual(first['messages'][1]['reply_source'], 'app')
        self.assert_valid_tool_steps(first['messages'][1]['tool_steps'])
        self.assertEqual(first['messages'][1]['tool_steps'][0]['name'], 'exec_command')
        self.assertEqual(first['messages'][1]['tool_steps'][0]['kind'], 'command')
        self.assertNotIn('HUGE_STDOUT_', json.dumps(first['messages']))

        # Append duplicate exec_command + apply_patch custom_tool_call + web_search_call + commentary + final_answer
        write_jsonl(rollout, [
            {'type': 'response_item', 'timestamp': '2026-11-22T10:00:04Z',
             'payload': {'type': 'function_call', 'name': 'exec_command',
                         'arguments': json.dumps({'cmd': long_cmd + '\necho ignored second line'})}},
            {'type': 'response_item', 'timestamp': '2026-11-22T10:00:05Z',
             'payload': {'type': 'custom_tool_call', 'name': 'apply_patch', 'input': patch_body}},
            {'type': 'response_item', 'timestamp': '2026-11-22T10:00:06Z',
             'payload': {'type': 'web_search_call', 'action': {'query': 'python 3.9 http.server'}}},
        ], append=True)
        second = core_transcripts.read_transcript(board, sid)
        self.assertGreater(second['revision'], first['revision'], 'merged tool calls must advance revision')
        self.assertEqual(len(second['messages']), 2, 'consecutive tool calls merge into one commentary item')
        steps = second['messages'][1]['tool_steps']
        self.assert_valid_tool_steps(steps)
        self.assertEqual([(s['name'], s['kind'], s['count']) for s in steps], [
            ('exec_command', 'command', 2),
            ('apply_patch', 'edit', 1),
            ('web_search', 'web', 1),
        ])
        self.assertEqual(steps[1]['summary'], 'routes.py, test_new.py')
        self.assertNotIn('*** Begin Patch', steps[1]['summary'])
        self.assertEqual(steps[2]['summary'], 'python 3.9 http.server')

        # Append commentary + tool_call + final_answer
        write_jsonl(rollout, [
            {'type': 'response_item', 'timestamp': '2026-11-22T10:00:07Z',
             'payload': {'type': 'message', 'role': 'assistant', 'phase': 'commentary',
                         'content': [{'type': 'output_text', 'text': '再跑一遍回归'}]}},
            {'type': 'response_item', 'timestamp': '2026-11-22T10:00:08Z',
             'payload': {'type': 'function_call', 'name': 'shell',
                         'arguments': json.dumps({'command': ['make', 'test-py']})}},
            {'type': 'response_item', 'timestamp': '2026-11-22T10:00:10Z',
             'payload': {'type': 'message', 'role': 'assistant', 'phase': 'final_answer',
                         'content': [{'type': 'output_text', 'text': '全部修复并验证通过。'}]}},
        ], append=True)
        board.sessions[sid]['status'] = 'completed'
        third = core_transcripts.read_transcript(board, sid)
        self.assertEqual(third['messages'][-1]['phase'], 'final_answer')
        self.assertEqual(third['messages'][-1]['text'], '全部修复并验证通过。')
        self.assertEqual(third['messages'][2]['text'], '再跑一遍回归')
        self.assertEqual(third['messages'][2]['tool_steps'][0]['summary'], 'make test-py')

    def test_claude_extracts_tool_use_both_inline_and_standalone_without_breaking_wrap_up(self):
        board = self.make_board()
        native = '11111111-2222-4333-8444-555555555551'
        sid = session_hosts.register('claude', native, '/work/demo')
        tpath = self.claude_projects / '-work-demo' / f'{native}.jsonl'

        # First incremental read: user prompt + standalone tool_use while running
        write_jsonl(tpath, [
            {'type': 'user', 'entrypoint': 'claude-desktop', 'origin': {'kind': 'human'},
             'timestamp': '2026-11-22T11:00:00Z', 'message': {'role': 'user', 'content': '帮我查一下配置'}},
            {'type': 'assistant', 'timestamp': '2026-11-22T11:00:01Z',
             'message': {'role': 'assistant', 'id': 'm1', 'content': [
                 {'type': 'tool_use', 'id': 'tu1', 'name': 'Read', 'input': {'file_path': '/work/demo/tatai/paths.py'}},
             ]}},
            # Sidechain tool_use must be ignored
            {'type': 'assistant', 'isSidechain': True, 'timestamp': '2026-11-22T11:00:02Z',
             'message': {'role': 'assistant', 'id': 'm_sub', 'content': [
                 {'type': 'tool_use', 'id': 'tu_sub', 'name': 'Bash', 'input': {'command': 'whoami'}},
             ]}},
        ])
        board.sessions[sid] = {
            'session_id': sid, 'provider': 'claude', 'native_session_id': native, 'status': 'running',
        }
        first = core_transcripts.read_transcript(board, sid)
        self.assertEqual(len(first['messages']), 2)
        self.assertEqual(first['messages'][1]['phase'], 'commentary')
        self.assertEqual(first['messages'][1]['reply_source'], 'app')
        self.assert_valid_tool_steps(first['messages'][1]['tool_steps'])
        self.assertEqual(first['messages'][1]['tool_steps'], [
            {'name': 'Read', 'kind': 'read', 'summary': 'paths.py', 'count': 1},
        ])

        # Append another standalone tool_use (merges) + mixed text+tool_use while still running
        write_jsonl(tpath, [
            {'type': 'assistant', 'timestamp': '2026-11-22T11:00:03Z',
             'message': {'role': 'assistant', 'id': 'm2', 'content': [
                 {'type': 'tool_use', 'id': 'tu2', 'name': 'Read', 'input': {'file_path': '/work/demo/tatai/paths.py'}},
                 {'type': 'tool_use', 'id': 'tu3', 'name': 'Grep', 'input': {'pattern': 'DATA_DIR', 'path': '/work/demo/tatai'}},
             ]}},
            {'type': 'assistant', 'timestamp': '2026-11-22T11:00:05Z',
             'message': {'role': 'assistant', 'id': 'm3', 'content': [
                 {'type': 'text', 'text': '正在执行测试'},
                 {'type': 'tool_use', 'id': 'tu4', 'name': 'Bash', 'input': {'command': 'make test-py\necho done'}},
             ]}},
        ], append=True)
        running_rev = core_transcripts.read_transcript(board, sid)['revision']
        self.assertGreater(running_rev, first['revision'])

        # Append final_answer + wrap_up and mark turn completed
        write_jsonl(tpath, [
            {'type': 'assistant', 'timestamp': '2026-11-22T11:00:08Z',
             'message': {'role': 'assistant', 'id': 'm4', 'content': [
                 {'type': 'text', 'text': '检查完成，配置正确。'},
                 {'type': 'tool_use', 'id': 'tu_wrap', 'name': claude_sessions.WRAP_UP_TOOL,
                  'input': {'recap': '已完成', 'ask': '需要提交吗？', 'actions': [{'label': '提交'}]}},
             ]}},
        ], append=True)
        board.sessions[sid]['status'] = 'completed'
        settled = core_transcripts.read_transcript(board, sid)
        self.assertGreater(settled['revision'], running_rev)
        msgs = settled['messages']
        self.assertEqual([m['phase'] for m in msgs], [None, 'commentary', 'commentary', 'final_answer'])
        self.assertEqual(msgs[1]['tool_steps'], [
            {'name': 'Read', 'kind': 'read', 'summary': 'paths.py', 'count': 2},
            {'name': 'Grep', 'kind': 'search', 'summary': 'DATA_DIR (tatai)', 'count': 1},
        ])
        self.assertEqual(msgs[2]['text'], '正在执行测试')
        self.assertEqual(msgs[2]['tool_steps'], [
            {'name': 'Bash', 'kind': 'command', 'summary': 'make test-py', 'count': 1},
        ])
        self.assertEqual(msgs[3]['text'], '检查完成，配置正确。')
        self.assertNotIn('tool_steps', msgs[3], 'wrap_up must not appear in tool_steps')
        self.assertTrue(msgs[3]['next_step']['active'])

    def test_antigravity_attaches_unified_tool_steps_for_tool_only_and_mixed_steps(self):
        board = self.make_board()
        native = '22222222-3333-4444-8555-666666666662'
        sid = session_hosts.register('antigravity', native, '/work/demo')
        tpath = self.gemini / 'antigravity' / 'brain' / native / '.system_generated' / 'logs' / 'transcript_full.jsonl'
        write_jsonl(tpath, [
            {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT',
             'created_at': '2026-11-22T12:00:00Z', 'content': '<USER_REQUEST>\n重构前端\n</USER_REQUEST>'},
            {'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE',
             'created_at': '2026-11-22T12:00:02Z',
             'tool_calls': [
                 {'name': 'edit_file', 'args': {'Path': '"/work/demo/app.js"'}},
                 {'name': 'edit_file', 'args': {'Path': '"/work/demo/app.js"'}},
                 {'name': 'run_command', 'args': {'toolSummary': '"Run frontend suite"'}},
             ]},
            {'step_index': 2, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE',
             'created_at': '2026-11-22T12:00:05Z',
             'content': '已提交修改。',
             'tool_calls': [
                 {'name': 'search_web', 'args': {'query': '"CSS sticky search bar"'}},
             ]},
        ])
        board.sessions[sid] = {
            'session_id': sid, 'provider': 'antigravity', 'native_session_id': native, 'status': 'completed',
        }
        board.antigravity_transcripts[sid] = str(tpath)
        msgs = core_transcripts.read_transcript(board, sid)['messages']
        self.assertEqual([m['phase'] for m in msgs], [None, 'commentary', 'final_answer'])
        # Existing text summary preserved for backwards compatibility
        self.assertIn('edit_file', msgs[1]['text'])
        # Unified structured tool_steps attached to both tool-only and mixed steps
        self.assert_valid_tool_steps(msgs[1]['tool_steps'])
        self.assertEqual(msgs[1]['tool_steps'], [
            {'name': 'edit_file', 'kind': 'edit', 'summary': 'app.js', 'count': 2},
            {'name': 'run_command', 'kind': 'command', 'summary': 'Run frontend suite', 'count': 1},
        ])
        self.assert_valid_tool_steps(msgs[2]['tool_steps'])
        self.assertEqual(msgs[2]['tool_steps'], [
            {'name': 'search_web', 'kind': 'web', 'summary': 'CSS sticky search bar', 'count': 1},
        ])


class SessionPinHTTPTests(unittest.TestCase):
    SID_A = '01a13323-1f19-7ec2-af68-1fe2ce0cd801'
    SID_B = '01a13323-1f19-7ec2-af68-1fe2ce0cd802'
    SID_MISSING = '01a13323-1f19-7ec2-af68-1fe2ce0cd999'

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)
        values = {
            'DATA_DIR': self.folder,
            'READ_MARKERS_FILE': self.folder / 'read-markers.json',
            'ARCHIVED_FILE': self.folder / 'archived-sessions.json',
            'FOLLOWUP_REQUESTS_FILE': self.folder / 'followup-requests.json',
            'CREATED_THREADS_FILE': self.folder / 'created-threads.json',
            'UPLOADS_DIR': self.folder / 'uploads',
        }
        for name, value in values.items():
            p = patch.object(paths, name, value)
            p.start()
            self.addCleanup(p.stop)
        for p in [
            patch.object(session_hosts, 'DATA_DIR', self.folder),
            patch.object(session_hosts, 'DB', self.folder / 'hosts.sqlite3'),
            patch.object(session_hosts, 'observed_sessions', return_value=[]),
            patch.object(session_hosts, 'owner', return_value={'provider': 'codex'}),
            patch.object(session_hosts, 'status', return_value={}),
            patch.object(core_board, 'observation_boundary', return_value=1),
            patch.object(web_routes, 'relay_health', return_value={'connected': False}),
            patch.object(web_routes, 'relay_connected', return_value=False),
            patch.object(web_routes, 'read_enabled', return_value=False),
            patch.object(followup_handlers, 'read_enabled', return_value=False),
            patch.object(claude_handlers, 'read_enabled', return_value=False),
            patch.object(antigravity_handlers, 'read_enabled', return_value=False),
        ]:
            p.start()
            self.addCleanup(p.stop)
        self.board = self._start_board()

    def _start_board(self):
        board = core_board.Board(('127.0.0.1', 0), web_handler.Handler)
        port = board.server_address[1]
        p = patch.object(paths, 'PORT', port)
        p.start()
        self.addCleanup(p.stop)
        board.sessions[self.SID_A] = {
            'session_id': self.SID_A, 'title': '置顶测试 A', 'status': 'completed',
            'updated_at': 10, 'last_activity_at': 10, 'observed_by_board': True,
        }
        board.sessions[self.SID_B] = {
            'session_id': self.SID_B, 'title': '普通会话 B', 'status': 'completed',
            'updated_at': 20, 'last_activity_at': 20, 'observed_by_board': True,
        }
        board.available_models = Mock(return_value=[])
        board.questions = Mock()
        thread = threading.Thread(target=board.serve_forever, daemon=True)
        thread.start()

        def stop():
            board.shutdown()
            board.server_close()
            thread.join(timeout=2)

        self.addCleanup(stop)
        self.port = port
        return board

    def call(self, path, method='GET', payload=None, origin=True):
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=3)
        body = json.dumps(payload).encode('utf-8') if payload is not None else None
        headers = {}
        if origin is True:
            headers['Origin'] = f'http://127.0.0.1:{self.port}'
        elif isinstance(origin, str):
            headers['Origin'] = origin
        if body is not None:
            headers['Content-Type'] = 'application/json'
        conn.request(method, path, body=body, headers=headers)
        resp = conn.getresponse()
        raw = resp.read()
        conn.close()
        return resp.status, json.loads(raw.decode('utf-8')) if raw else None

    def test_pin_lifecycle_persistence_event_seq_and_validation(self):
        # Initially unpinned
        status, data = self.call('/api/sessions')
        self.assertEqual(status, 200)
        by_id = {s['session_id']: s for s in data['sessions']}
        self.assertFalse(by_id[self.SID_A]['pinned'])
        self.assertNotIn('pinned_at', by_id[self.SID_A])

        # Pin SID_A -> persists to pinned-sessions.json and advances event_seq
        seq_before = self.board.event_seq
        status, res = self.call(f'/api/sessions/{self.SID_A}/pin', 'POST', {'pinned': True})
        self.assertEqual(status, 200)
        self.assertTrue(res['ok'])
        self.assertTrue(res['pinned'])
        self.assertIsInstance(res['pinned_at'], (int, float))
        self.assertGreater(self.board.event_seq, seq_before)

        pinned_file = self.folder / 'pinned-sessions.json'
        self.assertTrue(pinned_file.is_file())
        saved = json.loads(pinned_file.read_text(encoding='utf-8'))
        self.assertIn(self.SID_A, saved)

        # GET /api/sessions reflects pinned state
        status, data = self.call('/api/sessions')
        by_id = {s['session_id']: s for s in data['sessions']}
        self.assertTrue(by_id[self.SID_A]['pinned'])
        self.assertEqual(by_id[self.SID_A]['pinned_at'], res['pinned_at'])
        self.assertFalse(by_id[self.SID_B]['pinned'])

        # Validation: bad origin -> 403, non-bool -> 400, unknown id -> 404
        self.assertEqual(self.call(f'/api/sessions/{self.SID_A}/pin', 'POST', {'pinned': True}, origin='http://evil.example')[0], 403)
        self.assertEqual(self.call(f'/api/sessions/{self.SID_A}/pin', 'POST', {'pinned': 'yes'})[0], 400)
        self.assertEqual(self.call(f'/api/sessions/{self.SID_MISSING}/pin', 'POST', {'pinned': True})[0], 404)

        # Restart: a fresh Board instance restores pinned state from pinned-sessions.json
        fresh_board = self._start_board()
        status, data = self.call('/api/sessions')
        by_id = {s['session_id']: s for s in data['sessions']}
        self.assertTrue(by_id[self.SID_A]['pinned'])
        self.assertEqual(by_id[self.SID_A]['pinned_at'], res['pinned_at'])

        # Unpin -> updates disk and advances event_seq on the fresh board
        seq_fresh = fresh_board.event_seq
        status, res2 = self.call(f'/api/sessions/{self.SID_A}/pin', 'POST', {'pinned': False})
        self.assertEqual(status, 200)
        self.assertEqual(res2, {'ok': True, 'pinned': False})
        self.assertGreater(fresh_board.event_seq, seq_fresh)
        self.assertNotIn(self.SID_A, json.loads(pinned_file.read_text(encoding='utf-8')))

        status, data = self.call('/api/sessions')
        by_id = {s['session_id']: s for s in data['sessions']}
        self.assertFalse(by_id[self.SID_A]['pinned'])
        self.assertNotIn('pinned_at', by_id[self.SID_A])


if __name__ == '__main__':
    unittest.main()
