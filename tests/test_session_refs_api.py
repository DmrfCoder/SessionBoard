"""Cross-host reference submission over real loopback HTTP and isolated state."""
from contextlib import ExitStack, closing
import http.client
import json
from pathlib import Path
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock, patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

import antigravity_sessions
import confirmation_gate
import followup_outbox
import session_hosts
from tatai import paths
from tatai.core import dispatch, prompts, session_refs, team_orchestrator, teams, transcripts, worktree, worktree_integrator
from tatai.core.board import Board
from tatai.core.followup_state import queued_followups_list
from tatai.web.handler import Handler
from tatai.web.handlers import antigravity, claude, codex, followups
from tatai.web.handlers import worktree as worktree_handlers
from tatai.web.limits import MAX_PROMPT_CHARS, MAX_QUESTION_CHARS
from tests import test_worktree_core


class SessionReferenceApiTests(test_worktree_core.GitWorktreeFixture):
    def setUp(self):
        super().setUp()
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.data.mkdir(exist_ok=True)
        self.use = stack.enter_context
        self.use(patch.multiple(
            paths, DATA_DIR=self.data, CREATED_THREADS_FILE=self.data / 'created.json',
            ARCHIVED_FILE=self.data / 'archived.json', READ_MARKERS_FILE=self.data / 'read.json',
            FOLLOWUP_REQUESTS_FILE=self.data / 'requests.json',
            UPLOADS_DIR=self.data / 'uploads', DRAFTS_DIR=self.data / 'drafts',
        ))
        self.use(patch.multiple(session_hosts, DATA_DIR=self.data, DB=self.data / 'hosts.sqlite3'))
        self.use(patch.object(codex.folder_picker, 'HOME', self.root))
        self.use(patch.object(claude.claude_launch, 'CLAUDE_CONFIG', self.root / 'claude.json'))
        self.use(patch.object(worktree, '_disk_free', return_value=100 * 1024**3))
        self.use(patch.object(Handler, '_auth_enforce', return_value=False))
        self.use(patch.object(followups, 'read_enabled', return_value=False))
        self.use(patch.object(dispatch, 'wake_worktree_waiters'))
        self.board = Board(('127.0.0.1', 0), Handler)
        self.port = self.board.server_address[1]
        self.use(patch.object(paths, 'PORT', self.port))
        thread = threading.Thread(target=self.board.serve_forever, kwargs={'poll_interval': 0.02}, daemon=True)
        thread.start()
        self.addCleanup(self.board.server_close)
        self.addCleanup(thread.join, 3)
        self.addCleanup(self.board.shutdown)

        self.source = self.session('codex', title='来源会话')
        self.project_id = str(uuid.uuid4())
        self.history_text = '来源会话的实际历史内容'
        self.history_reads = []
        self.original_transcript = transcripts.read_transcript
        self.use(patch.object(transcripts, 'read_transcript', side_effect=self.read_history))
        self.public = {
            'session_id': self.source, 'title': '来源会话', 'project_name': '测试项目', 'provider': 'codex',
        }

    def session(self, provider, **fields):
        uid = uuid.uuid4()
        native = uid.hex[:24] if provider == 'trae' else str(uid)
        sid = session_hosts.register(provider, native, str(self.repo))
        self.board.sessions[sid] = {
            'session_id': sid, 'native_session_id': native, 'provider': provider,
            'observed_by_board': True, 'status': 'completed', 'title': provider,
            'project_name': '测试项目', 'cwd': str(self.repo), 'updated_at': time.time(), **fields,
        }
        return sid

    def read_history(self, board, sid, **kwargs):
        if sid != self.source:
            return self.original_transcript(board, sid, **kwargs)
        self.assertTrue(board.lock.acquire(blocking=False), 'reference history was read under board.lock')
        board.lock.release()
        self.history_reads.append(sid)
        return {'messages': [
            {'role': 'user', 'text': self.history_text},
            {'role': 'assistant', 'text': self.history_text, 'phase': 'final_answer'},
        ] if self.history_text else []}

    def call(self, path, payload=None, *, guest=False):
        headers = {'Origin': f'http://127.0.0.1:{self.port}'} if guest else {'X-Board-Token': self.board.token}
        with closing(http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)) as conn:
            if payload is not None:
                headers['Content-Type'] = 'application/json'
            conn.request('GET' if payload is None else 'POST', path, body=None if payload is None else json.dumps(payload),
                         headers=headers)
            response = conn.getresponse()
            return response.status, json.loads(response.read())

    def create(self, host, **fields):
        project = self.project_id if host in {'codex', 'local'} else str(self.repo)
        return self.call('/api/threads', {
            'host': host, 'projectId': project, 'prompt': '请查看任务背景',
            'worktree_mode': 'direct', 'referenced_sessions': [{'session_id': self.source}], **fields,
        })

    def followup(self, sid, **fields):
        return self.call(f'/api/sessions/{sid}/followup', {
            'prompt': '比较方案', 'referenced_sessions': [self.source], **fields,
        })

    def mock_codex_create(self):
        self.use(patch.object(codex, 'query_app_server', return_value=[
            {'project': {'name': '测试项目', 'roots': [{'path': str(self.repo)}]}},
        ]))

        def make_bridge(*args, **kwargs):
            return Mock(task_id=str(uuid.uuid4()), start_error=None,
                        thread_ready=Mock(wait=Mock(return_value=True)))

        return self.use(patch.object(codex, 'AppServerBridge', side_effect=make_bridge))

    def assert_referenced(self, question, text, *, quote=None):
        self.assertIn(self.history_text, question)
        self.assertEqual(prompts.extract_referenced_sessions(question), [self.public])
        visible, actual_quote, stage, _ = prompts.presented_prompt(question)
        self.assertEqual(visible, text)
        self.assertEqual((actual_quote or {}).get('text'), (quote or {}).get('text'))
        return stage

    def assert_reply_style(self, question):
        self.assertEqual(question.count(prompts.REPLY_STYLE_START), 1)
        self.assertEqual(question.count(prompts.USER_REPLY_STYLE_RULE), 1)
        self.assertNotIn(prompts.REPLY_STYLE_START, prompts.presented_prompt(question)[0])

    def assert_first_turn_guidance(self, question):
        self.assert_reply_style(question)
        visual = prompts.with_visual_guidance('').lstrip()
        self.assertEqual(question.count(visual), 1)
        self.assertIn(visual + '\n\n' + prompts.REPLY_STYLE_START, question)
        self.assertEqual(prompts.clean_automatic_title(question), '请查看任务背景')

    def test_create_codex_direct_and_readonly(self):
        factory = self.mock_codex_create()
        for mode in ('direct', 'readonly_main'):
            with self.subTest(mode=mode):
                code, body = self.create('codex', worktree_mode=mode)
                self.assertEqual(code, 201, body)
                sid = body['threadId']
                self.assert_referenced(self.board.followups[sid]['bridge'].prompt, '请查看任务背景')
                self.assert_first_turn_guidance(self.board.followups[sid]['bridge'].prompt)
                self.assertEqual(self.board.sessions[sid]['title'], '请查看任务背景')
                if mode == 'readonly_main':
                    self.assertTrue(factory.call_args.kwargs['read_only'])
                    self.assertEqual(factory.call_args.kwargs['start_params']['sandbox'], 'read-only')

    def test_create_claude(self):
        with patch.object(claude.cli_turn_runner, 'CliTurnRunner'), \
                patch.object(claude.cli_turn_runner, 'build_claude_command', return_value=['claude']) as build:
            code, body = self.create('claude')
        self.assertEqual(code, 201, body)
        self.assert_referenced(build.call_args.args[1], '请查看任务背景')
        self.assert_first_turn_guidance(build.call_args.args[1])
        self.assertEqual(build.call_args.kwargs['title'], '请查看任务背景')
        self.assertEqual(self.board.sessions[body['threadId']]['title'], '请查看任务背景')

    def test_create_antigravity_cli(self):
        with patch.object(antigravity, 'get_antigravity_transport_mode', return_value='cli'), \
                patch.object(antigravity, '_use_legacy_agy_cli', return_value=True), \
                patch.object(antigravity.cli_turn_runner, 'build_antigravity_command', return_value=['agy']) as build, \
                patch.object(antigravity.cli_turn_runner, 'CliTurnRunner') as factory:
            def runner_for(**kw):
                native = str(uuid.uuid4())
                runner = Mock(native_session_id=native)
                runner.start.side_effect = lambda: kw['on_session_id'](native, runner)
                return runner
            factory.side_effect = lambda provider, **kw: runner_for(**kw)
            code, body = self.create('antigravity')
        self.assertEqual(code, 201, body)
        question = antigravity_sessions.extract_board_followup(build.call_args.args[1])[0]
        self.assert_referenced(question, '请查看任务背景')
        self.assert_first_turn_guidance(question)
        self.assertEqual(self.board.sessions[body['threadId']]['title'], '请查看任务背景')

    def test_create_antigravity_app(self):
        with patch.object(antigravity, 'get_antigravity_transport_mode', return_value='app'), \
                patch.object(antigravity, 'direct_bridge_available', return_value=True), \
                patch.object(antigravity, 'excluded_launch_conv_ids', return_value=set()), \
                patch.object(antigravity, 'run_direct_agentapi_job', return_value={
                    'ok': True, 'conversation_id': str(uuid.uuid4()),
                }) as send:
            code, body = self.create('antigravity')
        self.assertEqual(code, 201, body)
        job = send.call_args.args[0]
        question = antigravity_sessions.extract_board_followup(job['prompt'])[0]
        self.assert_referenced(question, '请查看任务背景')
        self.assert_first_turn_guidance(question)
        self.assertEqual(job['title'], '请查看任务背景')
        self.assertEqual(self.board.sessions[body['threadId']]['title'], '请查看任务背景')

    def test_create_and_followup_team_pass_clean_display_and_ledger_metadata(self):
        config = {'id': 'session-refs', 'roles': [{'id': 'lead', 'host': 'codex'}]}
        with patch.object(team_orchestrator, 'start_team_turn', return_value='team_ref_request') as start:
            code, body = self.create('team', team=config)
            self.assertEqual(code, 201, body)
            sid = body['threadId']
            self.assertEqual(self.board.sessions[sid]['title'], '请查看任务背景')
            for expected in ('请查看任务背景', '比较方案'):
                kw = start.call_args.kwargs
                self.assert_referenced(kw['prompt'], expected)
                self.assertEqual(kw['display_text'], expected)
                self.assertNotIn(prompts.REPLY_STYLE_START, kw['prompt'])
                self.assertEqual(kw['user_meta']['referenced_sessions'], [self.public])
                if expected == '请查看任务背景':
                    self.board.sessions[sid]['status'] = 'completed'
                    code, body = self.followup(sid)
                    self.assertEqual(code, 202, body)

    def test_waiter_promotion_reloads_history(self):
        self.mock_codex_create()
        self.session('codex', status='running')
        code, queued = self.create('codex', worktree_mode='wait_main')
        self.assertEqual(code, 202, queued)
        self.assertEqual(self.history_reads, [])
        sid = queued['threadId']
        self.assertEqual(self.store.get_waiter(sid)['payload']['request']['referenced_sessions'],
                         [{'session_id': self.source}])
        self.history_text = '排队后新增的对话'
        code, promoted = self.call(f'/api/sessions/{sid}/worktree/wait-promote', {'base_ref': 'main'})
        self.assertEqual(code, 200, promoted)
        bridge, = [row['bridge'] for row in self.board.followups.values() if 'bridge' in row]
        self.assert_referenced(bridge.prompt, '请查看任务背景')
        self.assert_reply_style(bridge.prompt)
        self.assertEqual(self.history_reads, [self.source])

    def test_followup_single_hosts_preserve_wrappers_and_outbox(self):
        quote = {'role': 'assistant', 'text': '要引用的单条消息'}
        for host in ('codex', 'claude', 'antigravity', 'trae'):
            with self.subTest(host=host), \
                    patch.object(followups, 'effective_antigravity_transport', return_value='cli'), \
                    patch.object(followups, 'launch_cli_followup_spec') as launch, \
                    patch.object(followups, 'read_transcript', return_value={'messages': [quote]}), \
                    patch('trae_native_bridge.TraeNativeBridge') as trae:
                sid = self.session(host)
                code, body = self.followup(sid, quote=quote)
                self.assertEqual(code, 202, body)
                if host == 'trae':
                    question = trae.call_args.args[1]
                else:
                    spec = launch.call_args.args[2]
                    self.assertEqual(spec['clean_prompt'], '比较方案')
                    question = spec['prompt']
                self.assertEqual(question.count(prompts.VISUAL_GUIDANCE_START), 1)
                self.assertIn(prompts.visual_guidance_text(host), question)
                self.assertEqual(question.count(prompts.REPLY_STYLE_START), 1)
                self.assertIn(prompts.USER_REPLY_STYLE_RULE, question)
                self.assert_referenced(question, '比较方案', quote=quote)
                self.assertEqual(body['outbox'][0]['text'], '比较方案')
                self.assertEqual(body['outbox'][0]['referenced_sessions'], [self.public])

    def test_followup_antigravity_app_sends_context(self):
        sid = self.session('antigravity')
        with patch.object(followups, 'effective_antigravity_transport', return_value='app'), \
                patch.object(followups, 'direct_bridge_available', return_value=True), \
                patch.object(followups, 'start_direct_antigravity_send') as send:
            code, body = self.followup(sid)
        self.assertEqual(code, 202, body)
        delivered = antigravity_sessions.extract_board_followup(send.call_args.kwargs['prompt'])[0]
        self.assertEqual(delivered.count(prompts.VISUAL_GUIDANCE_START), 1)
        self.assertIn(prompts.visual_guidance_text('antigravity'), delivered)
        self.assertEqual(delivered.count(prompts.REPLY_STYLE_START), 1)
        self.assert_referenced(delivered, '比较方案')
        self.assertEqual(body['outbox'][0]['referenced_sessions'], [self.public])

    def test_team_worker_followup_and_queue_edit_skip_reply_style(self):
        sid = self.session('claude', status='running', is_team_worker=True)
        code, queued = self.followup(sid)
        self.assertEqual(code, 202, queued)
        self.assertTrue(queued['queued'])
        spec, = queued_followups_list(self.board, sid)
        self.assertNotIn(prompts.REPLY_STYLE_START, spec['prompt'])
        code, edited = self.call(f'/api/sessions/{sid}/followup', {
            'edit_queued': queued['client_request_id'], 'prompt': '修改后的问题',
        })
        self.assertEqual(code, 200, edited)
        spec, = queued_followups_list(self.board, sid)
        self.assertNotIn(prompts.REPLY_STYLE_START, spec['prompt'])

    def test_trae_messages_expose_only_visible_text_and_public_metadata(self):
        sid = self.session('trae')
        with patch('trae_native_bridge.TraeNativeBridge') as send:
            code, body = self.followup(sid)
        self.assertEqual(code, 202, body)
        session_hosts.normalize_trae({
            'hook_event_name': 'UserPromptSubmit',
            'session_id': self.board.sessions[sid]['native_session_id'],
            'prompt': session_hosts.native_prompt({
                'request_id': body['client_request_id'], 'native_nonce': 'test-nonce',
                'prompt': send.call_args.args[1],
            }),
        })
        url = f'/api/sessions/{sid}/messages'
        code, body = self.call(url)
        self.assertEqual(code, 200, body)
        row, = body['messages']
        self.assertEqual((row['text'], row['referenced_sessions']), ('比较方案', [self.public]))
        guest = SimpleNamespace(kind='share_guest', authenticated=True, share_session_id=sid, share_mode='chat')
        with patch.object(Handler, '_resolve_current_principal', return_value=(guest, None)):
            code, body = self.call(url, guest=True)
        self.assertEqual(code, 200, body)
        row, = body['messages']
        self.assertEqual(row['text'], '比较方案')
        self.assertNotIn('referenced_sessions', row)

    def test_queue_edit_updates_metadata_and_send_now_uses_edited_context(self):
        for host in ('codex', 'claude', 'antigravity', 'team'):
            with self.subTest(host=host), patch.object(followups, 'effective_antigravity_transport', return_value='cli'):
                sid = self.session('codex' if host == 'team' else host, status='running')
                if host == 'team':
                    teams.enable_team_session(sid, teams.daily_dev_preset())
                url = f'/api/sessions/{sid}/followup'
                code, queued = self.followup(sid)
                self.assertEqual(code, 202, queued)
                self.assertTrue(queued['queued'])
                req_id = queued['client_request_id']
                spec, = queued_followups_list(self.board, sid)
                self.assertEqual(spec['prompt'].count(prompts.REPLY_STYLE_START), 0 if host == 'team' else 1)
                self.assertEqual(queued['queued_messages'][0]['referenced_sessions'], [self.public])
                self.assertEqual(queued['outbox'][0]['referenced_sessions'], [self.public])
                self.history_text = f'{host} 更新后的来源上下文'
                code, edited = self.call(url, {'edit_queued': req_id, 'prompt': '修改后的问题'})
                self.assertEqual(code, 200, edited)
                spec, = queued_followups_list(self.board, sid)
                self.assertEqual(spec['prompt'].count(prompts.VISUAL_GUIDANCE_START), 0 if host == 'team' else 1)
                self.assertEqual(spec['prompt'].count(prompts.REPLY_STYLE_START), 0 if host == 'team' else 1)
                self.assert_referenced(spec['prompt'], '修改后的问题')
                self.assertEqual(edited['outbox'][0]['text'], '修改后的问题')
                self.assertEqual(edited['outbox'][0]['referenced_sessions'], [self.public])
                self.assertEqual(edited['queued_messages'][0]['referenced_sessions'], [self.public])
                if host == 'team':
                    self.board.sessions[sid]['status'] = 'completed'
                    self.check_team_send_now(sid, req_id)
                else:
                    code, cleared = self.call(url, {
                        'edit_queued': req_id, 'prompt': '移除引用', 'referenced_sessions': [],
                    })
                    self.assertEqual(code, 200, cleared)
                    self.assertEqual(cleared['outbox'][0]['referenced_sessions'], [])
                    self.assertEqual(cleared['queued_messages'][0]['referenced_sessions'], [])
                    self.assertNotIn(prompts.SESSION_REFS_START, queued_followups_list(self.board, sid)[0]['prompt'])

    def check_team_send_now(self, sid, req_id):
        teams.update_team_state(sid, status='idle')

        def start(board, root, **kw):
            self.assert_referenced(kw['prompt'], '修改后的问题')
            teams.append_ledger_entry(root, 'user', kw['display_text'], meta={'request_id': req_id})
            followup_outbox.sync_from_followup(root, req_id, status='running')
            followup_outbox.reconcile(root, [{'role': 'user', 'request_id': req_id}])
            return req_id

        with patch.object(team_orchestrator, 'start_team_turn', side_effect=start) as send:
            code, body = self.call(f'/api/sessions/{sid}/followup', {'send_now': req_id})
        send.assert_called_once()
        self.assertEqual(code, 200, body)
        code, body = self.call(f'/api/sessions/{sid}/messages')
        self.assertEqual(code, 200, body)
        user, = [message for message in body['messages'] if message['role'] == 'user']
        self.assertEqual(user['text'], '修改后的问题')
        self.assertEqual(user['referenced_sessions'], [self.public])

    def test_guest_rejects_explicit_refs_and_ignores_text_uuids(self):
        sid = self.session('codex')
        principal = SimpleNamespace(kind='share_guest', authenticated=True, share_session_id=sid,
                                    share_mode='chat', share_guest_name='来访者', share_tool_policy='trusted')
        url = f'/api/sessions/{sid}/followup'
        question = f'查看 @{self.source} 和 @<{self.source}>'
        with patch.object(Handler, 'current_principal', return_value=principal), \
                patch.object(Handler, '_resolve_current_principal', return_value=(principal, None)), \
                patch.object(followups, 'launch_cli_followup_spec') as launch:
            code, body = self.call(url, {'prompt': question, 'referenced_sessions': [self.source]}, guest=True)
            self.assertEqual(code, 403, body)
            code, body = self.call(url, {'prompt': question}, guest=True)
        self.assertEqual(code, 202, body)
        self.assertEqual(self.history_reads, [])
        self.assertNotIn(prompts.SESSION_REFS_START, launch.call_args.args[2]['prompt'])
        self.assertEqual(body['outbox'][0]['referenced_sessions'], [])

    def test_acl_applies_before_reading_history_or_preparing_worktree(self):
        hidden = self.session('codex', is_team_worker=True)
        archived = self.session('codex')
        self.board.archived_sessions[archived] = time.time()
        sid = self.session('codex')
        for reference, expected in ((sid, 400), (hidden, 404), (archived, 404), (str(uuid.uuid4()), 404)):
            with self.subTest(reference=reference):
                code, body = self.followup(sid, referenced_sessions=[reference])
                self.assertEqual(code, expected, body)
        with patch.object(worktree_handlers.WorktreeLaunch, 'prepare') as prepare:
            code, body = self.create('claude', worktree_mode='wait_main', referenced_sessions=[hidden])
        self.assertEqual(code, 404, body)
        prepare.assert_not_called()
        self.assertEqual(self.history_reads, [])

    def test_team_root_and_underlying_worker_cannot_reference_each_other(self):
        root = self.session('codex')
        worker = self.session('claude', is_team_worker=True)
        with patch.object(teams, 'resolve_single_model_target', side_effect={root: worker}.get), \
                patch.object(teams, 'root_for_worker_session', side_effect={worker: root}.get):
            for sid, reference in ((root, worker), (worker, root)):
                code, body = self.followup(sid, referenced_sessions=[reference])
                self.assertEqual(code, 400, body)
        self.assertEqual(self.history_reads, [])

    def test_integrator_rejects_explicit_references(self):
        row = worktree_integrator.ensure_repo_integrator(self.store, self.repo)
        with patch.object(worktree_integrator, 'handle_followup') as send:
            code, body = self.followup(row['session_id'])
        self.assertEqual(code, 400, body)
        self.assertEqual(body['error'], '主仓排查不支持引用其他会话')
        send.assert_not_called()
        self.assertEqual(self.history_reads, [])

    def test_quote_near_question_limit_and_confirmation_keep_reference_context(self):
        sid = self.session('codex')
        prompt = '问' * MAX_PROMPT_CHARS
        quote = {'role': 'assistant', 'text': '背景' * 6000}
        previous_limit = len(prompts.with_reply_language(prompts.quoted_followup(prompt, quote)))
        self.assertLess(previous_limit, MAX_QUESTION_CHARS)
        self.history_text = '长背景' * 1000
        confirmation_gate.set_enabled(sid, True)
        with patch.object(followups, 'read_enabled', return_value=True), \
                patch.object(followups, 'read_transcript', return_value={'messages': [quote]}), \
                patch.object(followups, 'MAX_QUESTION_CHARS', previous_limit), \
                patch.object(followups, 'launch_cli_followup_spec') as launch:
            code, body = self.followup(sid, prompt=prompt, quote=quote)
        self.assertEqual(code, 202, body)
        question = launch.call_args.args[2]['prompt']
        self.assertGreater(len(question), MAX_QUESTION_CHARS)
        self.assertEqual(prompts.extract_referenced_sessions(question), [self.public])
        self.assertEqual(prompts.presented_prompt(question)[:3], (
            prompt, {**quote, 'timestamp': None, 'phase': None}, 'preview',
        ))
        self.assertEqual(prompts.extract_referenced_sessions(confirmation_gate.pending_board_request(sid)['prompt']),
                         [self.public])
        self.assertEqual(body['outbox'][0]['text'], prompt)
        self.assertTrue(confirmation_gate.finish_board_restatement(sid, '复述完成'))
        self.board.followups[sid].update(status='completed', confirmation_pending=True)
        with patch.object(followups, 'launch_cli_followup_spec') as execute:
            code, body = self.call(f'/api/sessions/{sid}/confirmation/resolve', {'decision': 'confirm'})
        self.assertEqual(code, 202, body)
        spec = execute.call_args.args[2]
        self.assertEqual(prompts.extract_referenced_sessions(spec['prompt']), [self.public])
        self.assertEqual(spec['prompt'].count(prompts.VISUAL_GUIDANCE_START), 1)
        self.assertEqual(spec['prompt'].count(prompts.REPLY_STYLE_START), 1)
        self.assertEqual(spec['clean_prompt'], prompt)

    def test_empty_history_is_readable_and_tiny_budget_is_bounded(self):
        self.history_text = ''
        sid = self.session('codex')
        with patch.object(followups, 'launch_cli_followup_spec') as launch:
            code, body = self.followup(sid, prompt=f'查看 @<{self.source}>', referenced_sessions=None)
        self.assertEqual(code, 202, body)
        self.assertIn('（暂无可提取对话记录）', launch.call_args.args[2]['prompt'])
        self.assertEqual(body['outbox'][0]['referenced_sessions'], [self.public])
        for budget in (-1, 0, 10):
            self.assertEqual(session_refs._message_line('assistant', '文本', budget), '')

    def test_legacy_outbox_row_and_schema_are_compatible(self):
        old_schema = followup_outbox._SCHEMA.replace("  referenced_sessions_json TEXT NOT NULL DEFAULT '[]',\n", '')
        with closing(session_hosts.database()) as db, db:
            db.executescript(old_schema)
            db.execute(
                'INSERT INTO board_outbox(request_id, session_id, provider, text, state, created_at, updated_at) '
                "VALUES (?,?,'codex','已有的排队消息','queued',1,1)",
                ('old_request', self.source),
            )
        self.assertEqual(followup_outbox.list_unlanded(self.source)[0]['referenced_sessions'], [])
        self.assertTrue(followup_outbox.edit_queued(self.source, 'old_request', '更新', [self.public]))
        item, = followup_outbox.list_unlanded(self.source)
        self.assertEqual((item['text'], item['referenced_sessions']), ('更新', [self.public]))
