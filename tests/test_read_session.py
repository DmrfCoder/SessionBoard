"""Exercise the standalone reader and an external SQLite WAL writer."""
from contextlib import closing
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))

import read_session
from tatai.core import teams

SID = 'aaaabbbb-1111-4444-8111-ccccdddd0000'
WORKER_SID = 'aaaabbbb-1111-4444-8111-ccccdddd0001'


class SystemTriggerReaderTests(unittest.TestCase):
    def test_concise_preserves_event_and_separates_process_groups(self):
        event = {'role': 'event', 'kind': 'system_trigger', 'phase': 'event',
                 'text': '定时任务触发', 'request_id': 'schedule_run_xxx',
                 'trigger': {'kind': 'schedule', 'raw_context': {'noise': '内部上下文'}}}
        before = {'role': 'assistant', 'phase': 'commentary', 'text': '旧过程'}
        after = {'role': 'assistant', 'phase': 'commentary', 'text': '新过程'}
        self.assertEqual(read_session.concise_messages([before, event, after]), [event])
        self.assertEqual(read_session.concise_messages([before, event, after], running=True), [event, after])

    def test_offline_ledger_preserves_structured_event(self):
        trigger = {'kind': 'schedule', 'label': '定时任务', 'raw_context': {'noise': '内部上下文'}}
        row = {'entry_kind': 'system_trigger', 'text': '定时任务触发', 'created_at': 100, 'role_id': None}
        message = read_session.ledger_message(row, {'request_id': 'schedule_run_xxx', 'trigger': trigger})
        self.assertEqual(message['role'], 'event')
        self.assertEqual(message['phase'], 'event')
        self.assertEqual(message['request_id'], 'schedule_run_xxx')
        self.assertEqual(message['trigger'], trigger)
        self.assertEqual(read_session.concise_messages([message]), [message])

    def test_event_ends_legacy_conflict_child_filter(self):
        conflict = {'role': 'user', 'text': 'internal', 'request_id': 'worktree_conflict_old'}
        event = {'role': 'event', 'kind': 'system_trigger', 'phase': 'event', 'text': '定时任务触发'}
        final = {'role': 'assistant', 'phase': 'final_answer', 'text': '结果'}
        self.assertEqual(read_session.concise_messages([conflict, event, final]), [event, final])


class TeamCacheWALTests(unittest.TestCase):
    def test_external_writer_refreshes_history_and_workers_without_checkpoint(self):
        with tempfile.TemporaryDirectory() as folder:
            db = Path(folder) / 'teams.sqlite3'
            with closing(teams._open_db(folder, write=True)) as keep_wal:
                keep_wal.execute('PRAGMA wal_checkpoint(TRUNCATE)')
                self.assertFalse(teams.has_team_history(SID, folder))
                self.assertNotIn(WORKER_SID, teams.all_hidden_worker_session_ids(folder))
                main = db.stat()
                writer = """
from contextlib import closing
import sqlite3
import sys
with closing(sqlite3.connect(sys.argv[1])) as conn, conn:
    conn.execute('PRAGMA wal_autocheckpoint=0')
    conn.execute('INSERT INTO team_sessions VALUES(?, ?, ?, ?)', (sys.argv[2], '{}', '{}', 100))
    conn.execute(
        'INSERT INTO team_workers (root_session_id, role_id, worker_session_id, provider, created_at, updated_at)'
        ' VALUES (?, ?, ?, ?, ?, ?)', (sys.argv[2], 'coder', sys.argv[3], 'codex', 100, 100),
    )
"""
                subprocess.run([sys.executable, '-B', '-c', writer, str(db), SID, WORKER_SID],
                               check=True, timeout=10)
                self.assertEqual((main.st_mtime_ns, main.st_size), (db.stat().st_mtime_ns, db.stat().st_size))
                self.assertGreater(db.with_name('teams.sqlite3-wal').stat().st_size, 0)
                self.assertTrue(teams.has_team_history(SID, folder))
                self.assertTrue(teams.is_team_session(SID, folder))
                self.assertEqual(teams.root_for_worker_session(WORKER_SID, folder), SID)

    def test_cache_read_error_keeps_previous_results_and_retries_same_fingerprint(self):
        with tempfile.TemporaryDirectory() as folder, closing(teams._open_db(folder, write=True)) as writer:
            with writer:
                writer.execute('INSERT INTO team_sessions VALUES (?, ?, ?, ?)', (SID, '{}', '{}', 100))
            self.assertTrue(teams.has_team_history(SID, folder))
            previous = teams._runtime_cache.copy()
            with writer:
                writer.execute(
                    'INSERT INTO team_worker_history VALUES (?, ?, ?, ?, ?, ?, ?)',
                    (WORKER_SID, SID, 'coder', 'codex', None, 101, 101),
                )

            conn = teams._open_db(folder, write=False)
            faulty = Mock(wraps=conn)

            def execute(statement, *args):
                if 'FROM team_worker_history' in statement:
                    raise sqlite3.OperationalError('database is locked')
                return conn.execute(statement, *args)

            faulty.execute.side_effect = execute
            with patch.object(teams, '_open_db', return_value=faulty):
                self.assertTrue(teams.has_team_history(SID, folder))
                self.assertEqual(teams._runtime_cache, previous)
            faulty.close.assert_called_once_with()
            self.assertEqual(teams.root_for_worker_session(WORKER_SID, folder), SID)

    def test_cache_initial_open_error_closes_connection_and_remains_retryable(self):
        with tempfile.TemporaryDirectory() as folder:
            self.assertFalse(teams.has_team_history(SID, folder))
            with closing(teams._open_db(folder, write=True)) as writer, writer:
                writer.execute('INSERT INTO team_sessions VALUES (?, ?, ?, ?)', (SID, '{}', '{}', 100))
            faulty = Mock()
            faulty.execute.side_effect = sqlite3.OperationalError('database is locked')
            with patch.object(teams.sqlite3, 'connect', return_value=faulty):
                self.assertFalse(teams.has_team_history(SID, folder))
                self.assertIsNone(teams._runtime_cache['fingerprint'])
            faulty.close.assert_called_once_with()
            self.assertTrue(teams.has_team_history(SID, folder))

    def test_cache_error_does_not_expose_another_data_directory(self):
        with tempfile.TemporaryDirectory() as first, tempfile.TemporaryDirectory() as second:
            with closing(teams._open_db(first, write=True)) as writer, writer:
                writer.execute('INSERT INTO team_sessions VALUES (?, ?, ?, ?)', (SID, '{}', '{}', 100))
            self.assertTrue(teams.has_team_history(SID, first))
            previous = teams._runtime_cache.copy()
            with closing(teams._open_db(second, write=True)):
                pass
            with patch.object(teams, '_open_db', side_effect=sqlite3.OperationalError('database is locked')):
                self.assertFalse(teams.has_team_history(SID, second))
                self.assertEqual(teams._runtime_cache, previous)


class ReadSessionCLITests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name).resolve()

    def cli(self, port, *args, env=None, script=None):
        script = script or ROOT / 'scripts' / 'read_session.py'
        result = subprocess.run([sys.executable, '-B', str(script), SID, '--port', str(port), *args],
                                env=env, capture_output=True, text=True, timeout=12)
        self.assertNotIn('ResourceWarning', result.stderr)
        return result

    def server(self, reply):
        requests = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                requests.append((urlsplit(self.path), self.headers))
                status, output = reply(*requests[-1])
                self.send_response(status)
                self.end_headers()
                self.wfile.write(json.dumps(output).encode())

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server.server_port, requests

    def fixture_ledger(self, directory):
        preset = teams.daily_dev_preset()
        teams.enable_team_session(
            SID, preset, data_dir=directory,
            baseline_messages=[{'role': 'user', 'text': '单 Agent 问题'}, {'role': 'assistant', 'text': '单 Agent 回复'}],
        )
        for kind, text in [('role_reply', '子角色结论'), ('handoff', '交接记录'), ('gate', '最新终验结果')]:
            teams.append_ledger_entry(SID, kind, text, role_id='coder', data_dir=directory)

    def test_http_retries_tokens_and_outputs_json_with_exact_offset(self):
        preferred = self.folder / 'first'
        actual = self.folder / 'second'
        for directory, token in [(preferred, 'wrong-token'), (actual, 'right-token')]:
            directory.mkdir()
            (directory / 'token').write_text(token, encoding='utf-8')

        def reply(path, headers):
            if headers.get('X-Board-Token') == 'wrong-token':
                return 401, {'error': 'unauthorized'}
            msgs = [{'role': 'assistant', 'text': '第三条'}, {'role': 'assistant', 'text': '第四条'}]
            return 200, {'start': 2, 'total': 4, 'messages': msgs, 'session_meta': {'session_id': SID}}

        port, requests = self.server(reply)
        result = self.cli(port, '--data-dir', str(preferred), '--since', '3', '--tail', '2',
                          '--format', 'json', env={**os.environ, 'TOWER_DATA_DIR': str(actual)})
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        self.assertEqual((data['start'], data['total'], data['source']), (3, 4, 'http'))
        self.assertEqual([m['text'] for m in data['messages']], ['第四条'])
        self.assertEqual([headers.get('X-Board-Token') for _, headers in requests], ['wrong-token', 'right-token'])
        for url, headers in requests:
            self.assertEqual(url.path, f'/api/sessions/{SID}/messages')
            self.assertEqual(parse_qs(url.query), {
                'include_meta': ['1'], 'final_only': ['1'], 'tail': ['2'], 'resolve_alias': ['1'],
            })
            self.assertIsNone(headers.get('Origin'))

    def test_http_text_limits_full_records_and_question_card(self):
        (self.folder / 'token').write_text('valid', encoding='utf-8')
        meta = {'session_id': SID, 'title': '测试会话', 'cwd': '/example', 'status': 'running',
                'team_enabled': True, 'team_has_history': True, 'team_mode': 'single_to_multi'}
        payload = {'session_meta': meta, 'messages': [
            {'role': 'assistant', 'text': '这是完整正文', 'timestamp': 1700000000,
             'team_meta': {'mention': 'coder'}},
        ], 'pending_questions': [{'questions': [{'question': '继续吗', 'options': [{'label': '继续'}]}]}]}
        port, requests = self.server(lambda url, headers: (200, payload))
        flags = ['--data-dir', str(self.folder), '--no-alias', '--all', '--include-steps', '--max-chars', '3']
        result = self.cli(port, *flags)
        self.assertEqual(result.returncode, 0, result.stderr)
        for part in ('测试会话', '单转多 Agent', '工作目录 /example', '展示 1–1', '@coder',
                     '这是完…', '--full', '待回答 · 继续吗', '- 继续'):
            self.assertIn(part, result.stdout)
        self.assertEqual(parse_qs(requests[0][0].query), {'include_meta': ['1']})
        full = self.cli(port, *flags, '--full')
        self.assertEqual(full.returncode, 0, full.stderr)
        self.assertIn('这是完整正文', full.stdout)
        json_result = self.cli(port, *flags, '--format', 'json')
        [truncated] = json.loads(json_result.stdout)['messages']
        self.assertEqual(truncated['text'], '这是完…')
        self.assertTrue(truncated['text_truncated'])
        json_full = self.cli(port, *flags, '--format', 'json', '--full')
        self.assertEqual(json.loads(json_full.stdout)['messages'], payload['messages'])

    def test_legacy_server_infers_team_metadata_and_filters_before_tailing(self):
        self.fixture_ledger(self.folder)
        (self.folder / 'token').write_text('valid', encoding='utf-8')
        rollout = [
            {'role': 'user', 'text': '基线问题'},
            {'role': 'assistant', 'phase': None, 'text': '基线回复'},
            {'role': 'assistant', 'phase': 'commentary', 'text': '历史工具过程'},
            {'role': 'assistant', 'phase': 'final_answer', 'text': '编队终验', 'team_meta': {'kind': 'gate'}},
        ]
        payload = {'messages': rollout, 'followup': None, 'stamp': 'team:4:4:0000'}
        port, _ = self.server(lambda url, headers: (200, payload))
        args = ['--data-dir', str(self.folder), '--tail', '2']
        result = self.cli(port, *args, '--format', 'json')
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        self.assertTrue(data['legacy_server'])
        self.assertEqual((data['source'], data['start'], data['total']), ('http', 1, 3))
        meta = data['session_meta']
        self.assertEqual((meta['session_id'], meta['team_mode']), (SID, 'single_to_multi'))
        self.assertTrue(meta['team_enabled'])
        self.assertTrue(meta['team_has_history'])
        self.assertEqual(data['messages'], [rollout[1], rollout[3]])

        text = self.cli(port, *args)
        self.assertEqual(text.returncode, 0, text.stderr)
        self.assertIn('单转多 Agent', text.stdout)
        self.assertIn('展示 2–3', text.stdout)
        self.assertIn('编队终验', text.stdout)
        self.assertNotIn('历史工具过程', text.stdout)
        full = self.cli(port, *args, '--all', '--include-steps', '--format', 'json')
        self.assertEqual(json.loads(full.stdout)['messages'], rollout)

    def test_legacy_server_keeps_live_steps_without_local_team_database(self):
        (self.folder / 'token').write_text('valid', encoding='utf-8')
        first = {'role': 'assistant', 'phase': 'commentary', 'text': '早期步骤'}
        prompt = {'role': 'user', 'text': '最新问题'}
        current = {'role': 'assistant', 'phase': 'commentary', 'text': '进行中的步骤'}
        live_role = {**current, 'team_meta': {'kind': 'role_live'}}
        for followup, last, expected_mode in [
            ({'status': 'running'}, current, 'single'),
            (None, live_role, 'multi'),
        ]:
            with self.subTest(mode=expected_mode):
                payload = {'messages': [first, prompt, last], 'followup': followup}
                port, _ = self.server(lambda url, headers: (200, payload))
                result = self.cli(port, '--data-dir', str(self.folder), '--format', 'json')
                self.assertEqual(result.returncode, 0, result.stderr)
                data = json.loads(result.stdout)
                self.assertEqual(data['session_meta']['team_mode'], expected_mode)
                self.assertEqual(data['session_meta']['status'], 'running')
                self.assertEqual(data['messages'], [prompt, last])

    def test_online_since_without_explicit_tail_keeps_all_later_messages(self):
        (self.folder / 'token').write_text('valid', encoding='utf-8')
        rollout = [{'role': 'user', 'text': str(index)} for index in range(79)]
        port, requests = self.server(lambda url, headers: (200, {
            'messages': rollout, 'session_meta': {'session_id': SID},
        }))
        args = ['--data-dir', str(self.folder), '--format', 'json']
        result = self.cli(port, *args, '--since', '30')
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        self.assertNotIn('tail', parse_qs(requests[-1][0].query))
        self.assertEqual((data['start'], data['total']), (30, 79))
        self.assertEqual(data['messages'], rollout[30:])

        default = self.cli(port, *args)
        self.assertEqual(parse_qs(requests[-1][0].query)['tail'], ['30'])
        self.assertEqual(json.loads(default.stdout)['messages'], rollout[-30:])

    def test_offline_candidate_scan_reads_wal_without_writes(self):
        actual = self.folder / 'active-state'
        self.fixture_ledger(actual)
        with closing(sqlite3.connect(actual / 'teams.sqlite3')) as writer, closing(socket.socket()) as port_holder:
            writer.execute('PRAGMA wal_checkpoint(TRUNCATE)')
            writer.execute('INSERT INTO team_ledger(root_session_id, entry_kind, text, created_at) VALUES(?,?,?,?)',
                           (SID, 'checkpoint', '尚在 WAL 的检查点', 1700000000))
            writer.commit()
            wal = actual / 'teams.sqlite3-wal'
            before = wal.read_bytes()
            (actual / 'token').write_text('offline', encoding='utf-8')
            port_holder.bind(('127.0.0.1', 0))
            port = port_holder.getsockname()[1]
            env = {**os.environ, 'BOARD_DATA_DIR': str(actual)}
            args = ['--data-dir', str(self.folder)]
            result = self.cli(port, *args, '--all', '--format', 'json', env=env)
            self.assertEqual(result.returncode, 0, result.stderr)
            data = json.loads(result.stdout)
            self.assertEqual(data['source'], 'offline_ledger')
            self.assertEqual(data['session_meta']['team_mode'], 'single_to_multi')
            self.assertEqual([m['text'] for m in data['messages']],
                             ['单 Agent 问题', '单 Agent 回复', '子角色结论', '交接记录', '最新终验结果', '尚在 WAL 的检查点'])
            text = self.cli(port, *args, '--tail', '2', env=env)
            self.assertEqual(text.returncode, 0, text.stderr)
            self.assertIn('离线读取', text.stdout)
            self.assertIn('终验', text.stdout)
            self.assertIn('展示 5–6', text.stdout)
            self.assertNotIn('单 Agent 问题', text.stdout)
            self.assertEqual(wal.read_bytes(), before)

    def test_offline_since_without_explicit_tail_keeps_all_later_messages(self):
        entries = [(SID, 'user', str(index), 1700000000 + index) for index in range(79)]
        with closing(teams._open_db(self.folder, write=True)) as writer, writer:
            writer.executemany(
                'INSERT INTO team_ledger(root_session_id, entry_kind, text, created_at) VALUES(?,?,?,?)',
                entries,
            )
        with closing(socket.socket()) as port_holder:
            port_holder.bind(('127.0.0.1', 0))
            result = self.cli(port_holder.getsockname()[1], '--data-dir', str(self.folder),
                              '--since', '30', '--format', 'json')
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        self.assertEqual((data['source'], data['start'], data['total']), ('offline_ledger', 30, 79))
        self.assertEqual([m['text'] for m in data['messages']], [str(i) for i in range(30, 79)])

    def test_online_404_and_token_rejection_do_not_fall_back_to_database(self):
        self.fixture_ledger(self.folder)
        (self.folder / 'token').write_text('valid', encoding='utf-8')
        for status in (404, 403):
            with self.subTest(status=status):
                port, _ = self.server(lambda url, headers: (status, {}))
                result = self.cli(port, '--data-dir', str(self.folder))
                self.assertEqual(result.returncode, 1)
                self.assertIn(f'HTTP {status}', result.stderr)
                self.assertEqual(result.stdout, '')

    def test_environment_discovery_orders_overrides_and_profile_defaults(self):
        env = {'TOWER_DATA_DIR': str(self.folder / 'tower-env'), 'TATAI_DATA_DIR': str(self.folder / 'tatai-env'),
               'BOARD_DATA_DIR': str(self.folder / 'legacy-env')}
        with patch.dict(os.environ, env, clear=True), patch.object(Path, 'home', return_value=self.folder):
            directories = read_session.data_directories(self.folder / 'explicit')
        self.assertEqual(directories, [
            self.folder / 'explicit', *(Path(value) for value in env.values()),
            self.folder / '.codex/session-board-ui', self.folder / 'Library/Application Support/Tower',
            self.folder / 'Library/Application Support/Tatai',
        ])
