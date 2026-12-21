"""Loopback routing, state and privacy for Claude Hook observation (P1)."""
import base64
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib import error, request

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import claude_hook_dispatch
import claude_sessions
import observed_sessions
import server
from tatai.web import handler as web_handler
from tatai.web.handlers import claude as claude_handler
import claude_statusline
from tatai.core import events as core_events
from tatai.hosts.claude import state as claude_state
from tatai.hosts.claude import metadata as claude_metadata
from tatai.hosts.codex import watch as codex_watch
from tatai.core import events
from tatai import paths
import session_hosts as hosts

NATIVE = '1a2b3c4d-0000-4000-8000-0000000000aa'
PNG = b'\x89PNG\r\n\x1a\n' + b'\x01' * 8


class ClaudeHTTPTests(unittest.TestCase):
    def test_stop_silences_watch_handoff_and_delivers_followup_or_failure(self):
        from tatai.core import schedule_store
        sid = self.hook('UserPromptSubmit', prompt='检查任务')[1]['session_id']
        watch = schedule_store.create_job({
            'name': '查询守望', 'job_kind': 'async_watch', 'target_kind': 'session_followup',
            'delay_seconds': 120, 'target_config': {'session_id': sid, 'prompt': '读取结果'},
        })
        lookup = schedule_store.session_watch_armed_at

        def active(session_id):
            self.assertFalse(self.board.lock._is_owned())
            return lookup(session_id)

        with patch.object(schedule_store, 'session_watch_armed_at', side_effect=active) as query:
            self.hook('Stop')
            self.assertFalse(self.board.sessions[sid]['app_unread'])
            self.hook('UserPromptSubmit', prompt='再次检查')
            self.assertGreater(self.board.sessions[sid]['prompt_at'], watch['watch_meta']['handoff_at'])
            self.hook('Stop')
            self.assertTrue(self.board.sessions[sid]['app_unread'])
            self.hook('UserPromptSubmit', prompt='查看错误')
            self.hook('StopFailure', error='真实错误')
            self.assertTrue(self.board.sessions[sid]['app_unread'])
            self.assertEqual(query.call_count, 2)
        self.assertEqual(lookup(sid), watch['watch_meta']['handoff_at'])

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
                                    (paths, 'DATA_DIR', self.root),
                                    (paths, 'CLAUDE_USAGE_PATH', self.root / 'claude-plan-usage.json'),
                                    (claude_statusline, 'trigger_background_sample', lambda *a, **k: False)]:
            p = patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)
        claude_sessions._paths.clear()
        board = ThreadingHTTPServer(('127.0.0.1', 0), web_handler.Handler)
        board.token = 'test-token'
        board.lock = threading.RLock()
        board.transcript_lock = threading.Lock()
        board.sessions, board.excluded_sessions, board.transcripts = {}, set(), {}
        board.claude_transcripts, board.followups, board.rollout_paths = {}, {}, {}
        board.followup_requests = {}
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

    def test_manual_stop_is_forwarded_as_interrupt(self):
        self.hook('UserPromptSubmit', prompt='检查接口', prompt_id='p-stop')
        claude_state.claude_stops(self.board)[self.sid] = time.time()
        from tatai.core import hook_bridge
        with patch.object(hook_bridge.archive_bridge, '_post_json', return_value={'ok': True, 'output': {}}) as post:
            code, _ = self.hook('Stop', last_assistant_message='人工停止')
            self.assertEqual(code, 200)
            post.assert_called_once()
            self.assertEqual(post.call_args.args[1]['hook_event_name'], 'Interrupt')
        self.assertNotIn(self.sid, claude_state.claude_stops(self.board))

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

    def test_list_order_time_is_when_the_message_was_sent(self):
        with patch.object(time, 'time', return_value=1000.0):
            self.hook('UserPromptSubmit', prompt='做事')
        with patch.object(time, 'time', return_value=1300.0):
            self.hook('PostToolUse', tool_name='Bash')
        task = self.board.sessions[self.sid]
        self.assertEqual((task['prompt_at'], task['last_activity_at']), (1000.0, 1300.0),
                         'work during the turn moves activity, not the time the message was sent')
        with patch.object(time, 'time', return_value=2000.0):
            self.hook('UserPromptSubmit', prompt='再做一件事')
        self.assertEqual(self.board.sessions[self.sid]['prompt_at'], 2000.0)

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

    def test_board_followup_message_carries_its_request_id(self):
        wrapper = ('<task-notification>\n<summary>Stop hook feedback</summary>\n</task-notification>\n<system-reminder>\n'
                   'Stop hook blocking error from command "Stop": 【看板追问】\n'
                   '<session-board-request>req_abcdef12</session-board-request>\n现在留的余额的作用是什么\n\n</system-reminder>')
        self.write({'type': 'user', 'origin': {'kind': 'task-notification', 'producer': 'session-task'}, 'timestamp': 't1',
                    'message': {'role': 'user', 'content': wrapper}})
        self.hook('UserPromptSubmit', prompt='x')
        user = [m for m in self.call('GET', f'/api/sessions/{self.sid}/messages')[1]['messages'] if m['role'] == 'user']
        self.assertEqual((user[0]['text'], user[0].get('request_id')), ('现在留的余额的作用是什么', 'req_abcdef12'))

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
                         [('user', '看图', None), ('assistant', '处理中', 'commentary'), ('assistant', '完成', 'commentary')],
                         'a running turn has no final answer yet')
        running = value['revision']
        self.hook('Stop')
        status, value = self.call('GET', f'/api/sessions/{self.sid}/messages?since=3')
        self.assertEqual([(m['text'], m['phase']) for m in value['messages']],
                         [('看图', None), ('处理中', 'commentary'), ('完成', 'final_answer')])
        self.assertGreater(value['revision'], running, 'the ended turn reaches a browser holding the same messages')
        self.assertEqual(value['messages'][0]['images'][0]['url'], f'/api/sessions/{self.sid}/images/0/0')
        status, body = self.call('GET', f'/api/sessions/{self.sid}/images/0/0')
        self.assertEqual((status, body), (200, PNG))

    def test_content_stamp_tells_a_browser_its_copy_is_behind(self):
        self.write({'type': 'user', 'origin': {'kind': 'human'}, 'message': {'role': 'user', 'content': '做事'}})
        self.hook('UserPromptSubmit', prompt='做事')
        stamp = lambda: core_events.content_stamp(self.board, self.board.sessions[self.sid])
        first = stamp()
        self.assertEqual(self.call('GET', f'/api/sessions/{self.sid}/messages')[1]['stamp'], first)
        self.write({'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': '好了'}]}})
        grown = stamp()
        self.assertNotEqual(grown, first, 'a longer transcript is a new stamp')
        self.hook('Stop')
        self.assertNotEqual(stamp(), grown, 'the turn ending settles the final answer: also a new stamp')
        self.assertEqual(self.call('GET', f'/api/sessions/{self.sid}/messages?since=1')[1]['stamp'], stamp())

    def test_change_stream_wakes_browsers_on_any_board_change(self):
        self.board.events, self.board.event_seq, self.board.booted_at = threading.Condition(), 0, 1.0
        core_events.watch_board_events(self.board, interval=0, rounds=1)
        self.assertEqual(self.board.event_seq, 1)
        core_events.watch_board_events(self.board, interval=0, rounds=1)
        self.assertEqual(self.board.event_seq, 2, 'a fresh watcher always announces once')
        before = events.board_signature(self.board)
        self.hook('UserPromptSubmit', prompt='做事')
        self.assertNotEqual(events.board_signature(self.board), before)
        before = events.board_signature(self.board)
        claude_state.claude_waits(self.board).open(self.sid, 'permission', 60, {'text': 'x'})
        self.assertNotEqual(events.board_signature(self.board), before, 'a new approval wakes the board at once')

        with patch.object(web_handler, 'EVENT_STREAM_SECONDS', 1.0), patch.object(web_handler, 'EVENT_PING', 0.3):
            def bump():
                with self.board.events:
                    self.board.event_seq += 1
                    self.board.events.notify_all()
            timer = threading.Timer(0.1, bump)
            timer.start()
            status, body = self.call('GET', '/api/events')
            timer.join()
        self.assertEqual(status, 200)
        text = body.decode()
        self.assertTrue(text.startswith('retry: 3000\ndata: 1.0.2\n\n'), text)
        self.assertIn('data: 1.0.3\n\n', text)
        self.assertIn(': ping\n\n', text)

    def test_interrupt_requests_a_hook_stop_for_claude_sessions(self):
        self.hook('UserPromptSubmit', prompt='x')
        status, value = self.call('POST', f'/api/sessions/{self.sid}/interrupt', {'turn_id': 'p'},
                                  origin=f'http://127.0.0.1:{paths.PORT}')
        self.assertEqual((status, value['status']), (202, 'stopping'))
        self.assertIn(self.sid, claude_state.claude_stops(self.board))

    def test_stop_ends_a_board_cli_turn_lost_in_a_restart_at_once(self):
        from tatai.hosts.claude import turns as claude_turns
        self.hook('UserPromptSubmit', prompt='x')
        started = claude_turns.SERVER_BOOTED_AT - 3600
        self.board.sessions[self.sid].update(status='running', turn_id='claude-cli-req_mx1vdmq7_af3',
                                             turn_started_at=started, prompt_at=started)
        status, value = self.call('POST', f'/api/sessions/{self.sid}/interrupt', {},
                                  origin=f'http://127.0.0.1:{paths.PORT}')
        self.assertEqual((status, value['status']), (202, 'stopped'))
        task = self.board.sessions[self.sid]
        self.assertEqual((task['status'], task['last_event']), ('completed', 'orphaned_cli_turn'))
        self.assertNotIn(self.sid, claude_state.claude_stops(self.board))

    def test_interrupt_cancels_pending_restart_on_disk(self):
        from tatai import storage
        from tatai.core import cli_restart_resume

        self.hook('UserPromptSubmit', prompt='x')
        self.board.sessions[self.sid].update(status='running', turn_id='claude-cli-interrupted')
        cli_restart_resume.record_inflight_cli_turn(self.board, self.sid, {
            'provider': 'claude', 'request_id': 'interrupted_request', 'raw_prompt': 'x', 'clean_prompt': 'x',
        })
        self.board._boot_token = 'after-restart'
        self.assertEqual(cli_restart_resume.reconcile_interrupted_cli_turns(self.board), 1)
        url = f'/api/sessions/{self.sid}/interrupt'
        origin = f'http://127.0.0.1:{paths.PORT}'
        self.assertEqual(self.call('POST', url, {'turn_id': 'older-turn'}, origin=origin)[0], 409)
        self.assertTrue(cli_restart_resume.has_pending_cli_restart_resume(self.board, self.sid))
        status, body = self.call('POST', url, {'turn_id': 'claude-cli-interrupted'}, origin=origin)
        self.assertEqual((status, body['status']), (200, 'stopped'))
        self.assertEqual(self.board.sessions[self.sid]['last_event'], 'board_stopped')
        self.assertFalse(cli_restart_resume.has_pending_cli_restart_resume(self.board, self.sid))
        self.assertIsNone(storage.get_kv(self.root, cli_restart_resume.INFLIGHT_CLI_TURNS_KV_KEY))

    def test_restart_orphans_are_ended_but_live_or_new_turns_are_not(self):
        from tatai.hosts.claude import turns as claude_turns
        self.hook('UserPromptSubmit', prompt='x')
        task = self.board.sessions[self.sid]
        # Started after this server booted (its runner is this process's own): left alone.
        task.update(status='running', turn_id='claude-cli-req_new_000000', turn_started_at=claude_turns.SERVER_BOOTED_AT + 1)
        self.assertEqual(claude_turns.end_orphaned_cli_turns(self.board), [])
        # A desktop App turn (not run by the board) is never touched.
        task.update(turn_id='p1', turn_started_at=claude_turns.SERVER_BOOTED_AT - 3600)
        self.assertEqual(claude_turns.end_orphaned_cli_turns(self.board), [])
        task.update(turn_id='claude-cli-req_old_000000')
        self.assertEqual(claude_turns.end_orphaned_cli_turns(self.board), [self.sid])
        self.assertEqual((task['status'], task['last_error']), ('completed', claude_turns.ORPHANED_TURN_ERROR))

    def test_codex_only_maintenance_skips_claude_sessions(self):
        self.board.sessions[self.sid] = {'session_id': self.sid, 'provider': 'claude', 'status': 'running',
                                         'status_pending': True, 'updated_at': 1}
        with patch.object(codex_watch, 'native_session_idle', side_effect=AssertionError('Codex App queried')):
            codex_watch.reconcile_observed_status(self.board)
        self.assertTrue(self.board.sessions[self.sid]['status_pending'])

    def test_desktop_metadata_supplies_title_and_local_id(self):
        self.board.sessions[self.sid] = {'session_id': self.sid, 'provider': 'claude', 'native_session_id': NATIVE,
                                         'title': '旧'}
        self.assertTrue(claude_metadata.apply_claude_metadata(self.board, {NATIVE: {'title': '新', 'desktop_local_id': 'local_x1'}}))
        self.assertEqual(self.board.sessions[self.sid]['title'], '新')
        self.assertEqual(observed_sessions.metadata(self.board.sessions[self.sid])['desktop_local_id'], 'local_x1')
        self.assertFalse(claude_metadata.apply_claude_metadata(self.board, {NATIVE: {'title': '新'}}))

    def test_question_survives_soft_external_policy_only_after_local_checks(self):
        self.hook('UserPromptSubmit', prompt='检查项目')
        question = {'tool_name': 'AskUserQuestion', 'cliRunner': True, 'tool_input': {
            'questions': [{'question': '选哪种方案？', 'options': [{'label': 'A'}, {'label': 'B'}]}],
        }}
        soft = {'block': '扩展正在等待登记', 'enforced': False}
        with patch.object(claude_handler.hook_bridge, 'request_policy', return_value=soft) as policy:
            status, invalid = self.hook('PreToolUse', **{**question, 'tool_input': {'questions': [{}]}})
            self.assertEqual(status, 200)
            self.assertIsNone(invalid['wait'])
            self.assertEqual(invalid['output']['hookSpecificOutput']['permissionDecision'], 'deny')
            with patch.object(claude_handler, 'check_worktree_deploy_guard',
                              return_value={'reason': 'Worktree 本地拒绝'}):
                _, rejected = self.hook('PreToolUse', **question)
            self.assertIsNone(rejected['wait'])
            self.assertEqual(rejected['output']['hookSpecificOutput']['permissionDecisionReason'], 'Worktree 本地拒绝')
            for guest_policy in ('readonly', 'owner_approval'):
                with self.subTest(guest_policy=guest_policy), self.board.lock:
                    self.board.followups[self.sid] = {'status': 'running', 'guest_tool_policy': guest_policy}
                _, guest = self.hook('PreToolUse', **question)
                self.assertIsNone(guest['wait'])
                self.assertEqual(guest['output']['hookSpecificOutput']['permissionDecision'], 'deny')
            with self.board.lock:
                self.board.followups.pop(self.sid)
            policy.return_value = {**soft, 'enforced': True}
            _, forced = self.hook('PreToolUse', **question)
            self.assertIsNone(forced['wait'])
            self.assertEqual(forced['output']['hookSpecificOutput']['permissionDecisionReason'], soft['block'])
            policy.return_value = soft
            _, allowed = self.hook('PreToolUse', **question)
            self.assertEqual(allowed['wait']['kind'], 'question')
            self.assertIsNone(allowed['output'])

    def test_native_turn_and_question_answer_clear_settled_followup(self):
        self.hook('UserPromptSubmit', prompt='第一轮')
        self.hook('Stop')
        with self.board.lock:
            self.board.followups[self.sid] = {
                'provider': 'claude',
                'status': 'failed',
                'stopped': True,
                'error': '这条追问已在看板上停止，没有执行完',
                'updated_at': 100.0,
            }
        # Starting a new native Claude App turn clears the settled failed followup
        self.hook('UserPromptSubmit', prompt='第二轮原生提问')
        self.assertNotIn(self.sid, self.board.followups)

        # Active confirmation_pending followup must NOT be cleared by a native prompt
        with self.board.lock:
            self.board.followups[self.sid] = {
                'provider': 'claude',
                'status': 'completed',
                'confirmation_pending': True,
                'updated_at': 200.0,
            }
        self.hook('UserPromptSubmit', prompt='第三轮')
        self.assertIn(self.sid, self.board.followups)

        # Answering a pending Claude question card clears a settled failed/stopped followup
        with self.board.lock:
            self.board.followups[self.sid] = {
                'provider': 'claude',
                'status': 'failed',
                'stopped': True,
                'error': '这条追问已在看板上停止，没有执行完',
                'updated_at': 300.0,
            }
        ticket = claude_state.claude_waits(self.board).open(
            self.sid, 'question', 60, {'questions': [{'question': '选哪个？', 'options': [{'label': 'A'}, {'label': 'B'}]}]}
        )
        status, body = self.call(
            'POST',
            f'/api/sessions/{self.sid}/questions',
            {'question_id': ticket['id'], 'turn_id': ticket['id'], 'answers': {'q0': 'A'}},
            origin=f'http://127.0.0.1:{paths.PORT}',
        )
        self.assertEqual(status, 200, body)
        self.assertNotIn(self.sid, self.board.followups)


if __name__ == '__main__':
    unittest.main()
