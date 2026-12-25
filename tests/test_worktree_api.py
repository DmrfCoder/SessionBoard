"""Exercise the Worktree HTTP routes against temporary Git repos and a real Board."""
from contextlib import ExitStack
import http.client
import json
import os
from pathlib import Path
import subprocess
import tempfile
import sys
import threading
import time
from types import SimpleNamespace
import uuid
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

import claude_launch
import folder_picker
import session_hosts
from scripts import antigravity_app_sidecar
from scripts import claude_launch as core_claude_launch
from tatai import paths
from tatai.core import dispatch, final_gate, schedule_engine, team_orchestrator, teams, transcripts, worktree, worktree_integrator
from tatai.core.board import Board
from tatai.core.dispatch import dispatch_ready_worktree_waiters, launch_cli_followup_spec
from tatai.core.worktree_guard import (
    AUTO_DEPLOY_HANDOFF_GUIDANCE, DEPLOY_HANDOFF_TAG, MAIN_READONLY_REASON, WORKTREE_CONTEXT_MARKER,
    WORKTREE_AUTO_DEPLOY_CONSTRAINT, WORKTREE_MERGE_ONLY_CONSTRAINT, _CONTEXT_AUTO_DEPLOY_HANDOFF_GUIDANCE,
)
from tatai.web import auth, routes
from tatai.web.handler import Handler
from tatai.web.handlers import antigravity, claude, codex, followups
from tatai.web.handlers import worktree as worktree_handlers
from tests.test_worktree_core import GitWorktreeFixture


MERGE_REPLY = '改动已验收。\n<tower-merge-to-main />'
DEPLOY_REPLY = '改动已验收。\n<tower-deploy-after-merge>执行主干部署并核验首页</tower-deploy-after-merge>'


class WorktreeAPITests(GitWorktreeFixture):
    def test_worktree_created_order_uses_indexes_on_new_and_existing_schema(self):
        from tatai.storage import db
        from tatai.storage.conn_pool import close_pooled_connections
        tables = {'session_worktrees': 'idx_session_worktrees_created',
                  'worktree_integration_jobs': 'idx_wt_int_jobs_created',
                  'worktree_repo_integrators': 'idx_wt_repo_integrators_created'}
        def check(conn):
            for table, index in tables.items():
                plan = ' '.join(str(tuple(row)) for row in conn.execute(
                    f'EXPLAIN QUERY PLAN SELECT * FROM {table} ORDER BY created_at, rowid'))
                self.assertIn(index, plan)
                self.assertNotIn('USE TEMP B-TREE', plan)
        with db.open_db(data_dir=self.data) as conn:
            check(conn)
            for index in tables.values():
                conn.execute(f'DROP INDEX {index}')
        close_pooled_connections(self.data / 'board-state.sqlite3')
        with patch.object(db, 'is_schema_initialized', return_value=False):
            with db.open_db(data_dir=self.data) as conn:
                check(conn)
                self.assertEqual(conn.execute('PRAGMA user_version').fetchone()[0], db.SCHEMA_VERSION)

    def setUp(self):
        super().setUp()
        self.fixture = fixture = ExitStack()
        self.addCleanup(fixture.close)
        self.data.mkdir()
        fixtures = {
            'DATA_DIR': self.data,
            'UPLOADS_DIR': self.data / 'uploads',
            'DRAFTS_DIR': self.data / 'uploads' / '.drafts',
            'CREATED_THREADS_FILE': self.data / 'created-threads.json',
            'READ_MARKERS_FILE': self.data / 'read-markers.json',
            'ARCHIVED_FILE': self.data / 'archived-sessions.json',
            'FOLLOWUP_REQUESTS_FILE': self.data / 'followup-requests.json',
        }
        for name, value in fixtures.items():
            fixture.enter_context(patch.object(paths, name, value))
        fixture.enter_context(patch.object(session_hosts, 'DATA_DIR', self.data))
        fixture.enter_context(patch.object(session_hosts, 'DB', self.data / 'host-state.sqlite3'))
        fixture.enter_context(patch.object(folder_picker, 'HOME', self.root))
        for module in (claude_launch, core_claude_launch):
            fixture.enter_context(patch.object(module, 'CLAUDE_CONFIG', self.root / 'claude.json'))
        fixture.enter_context(patch.object(worktree, '_disk_free', return_value=100 * 1024**3))
        fixture.enter_context(patch.object(Handler, '_auth_enforce', return_value=False))
        fixture.enter_context(patch('tatai.web.routes.codex_project_roots', return_value={str(self.repo): '仓库'}))
        fixture.enter_context(patch('tatai.web.routes._installed_hosts_map', return_value={}))
        fixture.enter_context(patch.object(followups, 'read_enabled', return_value=False))
        fixture.enter_context(patch.object(worktree_integrator, '_verification_receipt', return_value=True))
        self.model_replies = {}
        read_native = transcripts.read_raw_host_transcript

        def read_reply(board, sid):
            if sid in self.model_replies:
                return {'messages': [self.model_replies[sid]], 'revision': 1}
            return read_native(board, sid)

        fixture.enter_context(patch.object(transcripts, 'read_raw_host_transcript', side_effect=read_reply))
        dispatch_internal = dispatch.dispatch_worktree_internal_followup

        def deliver_internal(board, sid, prompt, request_id, *, task_kind='resolve_conflict'):
            if task_kind == 'post_deploy_report':
                worktree_handlers.finish_post_deploy_report(board, sid, request_id, completed=True)
                return
            return dispatch_internal(board, sid, prompt, request_id, task_kind=task_kind)

        fixture.enter_context(patch.object(dispatch, 'dispatch_worktree_internal_followup', side_effect=deliver_internal))
        self.board = Board(('127.0.0.1', 0), Handler)
        self.port = self.board.server_address[1]
        fixture.enter_context(patch.object(paths, 'PORT', self.port))
        self.thread = threading.Thread(target=self.board.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.stop)
        self.project_id = str(uuid.uuid4())

    def stop(self):
        self.board.shutdown()
        self.board.server_close()
        self.thread.join(3)

    def call(self, path, payload=None, *, plugin=False, extra_headers=None):
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=15)
        headers = {'X-Board-Token': self.board.token} if plugin else {
            'Origin': f'http://127.0.0.1:{self.port}',
        }
        headers.update(extra_headers or {})
        body = None
        if payload is not None:
            body = json.dumps(payload).encode()
            headers['Content-Type'] = 'application/json'
        try:
            conn.request('POST' if body else 'GET', path, body=body, headers=headers)
            response = conn.getresponse()
            return response.status, json.loads(response.read())
        finally:
            conn.close()

    def sessions(self, *, detail=None):
        code, body = self.call('/api/sessions' if detail is None else f'/api/sessions?detail={detail}')
        self.assertEqual(code, 200, body)
        return {item['session_id']: item for item in body['sessions']}

    def session(self, *, status='running', cwd=None, provider='codex'):
        sid = str(uuid.uuid4())
        with self.board.lock:
            self.board.sessions[sid] = {
                'session_id': sid, 'status': status, 'cwd': str(cwd or self.repo),
                'provider': provider, 'created_by_board': True, 'title': f'会话 {sid[:8]}',
                'created_at': time.time(), 'updated_at': time.time(),
            }
        return sid

    def codex_project(self, requests, **kwargs):
        self.assertEqual(requests, [('project/read', {'projectId': self.project_id})])
        return [{'project': {'name': '仓库', 'roots': [{'path': str(self.repo)}]}}]

    def start_codex(self, **extra):
        return self.call('/api/threads', {'projectId': self.project_id, 'prompt': '会话测试', **extra})

    def worktree_url(self, sid, action):
        return f'/api/sessions/{sid}/worktree/{action}'

    def mock_codex(self):
        launched = []
        ids = []

        def bridge_factory(*args, **kwargs):
            sid = str(uuid.uuid4())
            ids.append(sid)

            def started():
                launched.append(kwargs['cwd'])

            ready = threading.Event()
            ready.set()
            return Mock(task_id=sid, start_error=None, thread_ready=ready, proceed=Mock(set=started),
                        pending_questions=Mock(return_value=[]))

        self.fixture.enter_context(patch.object(codex, 'query_app_server', side_effect=self.codex_project))
        self.fixture.enter_context(patch.object(codex, 'AppServerBridge', side_effect=bridge_factory))
        return launched, ids

    def dispatch_auto_merges(self, board=None):
        board = board or self.board
        with patch.object(board.questions, 'get', return_value={'pending': []}):
            dispatch_ready_worktree_waiters(board)
            while workers := [worker for worker in threading.enumerate()
                              if worker.name.startswith(('worktree-queue', 'worktree-auto-merge-', 'worktree-post-deploy-'))]:
                for worker in workers:
                    worker.join(10)
                    self.assertFalse(worker.is_alive())

    def model_reply(self, sid, text=MERGE_REPLY):
        if teams.is_team_session(sid):
            config = teams.get_team_session(sid)['config']
            teams.append_ledger_entry(sid, 'role_reply', text, role_id=teams.coordinator_role_id(config))
        else:
            self.model_replies[sid] = {
                'role': 'assistant', 'phase': 'final_answer', 'text': text, 'timestamp': time.time(),
            }

    def integrator_batch(self):
        return self.store.get_repo_integrator(str(self.repo))['meta']['batches'][-1]

    def finish_deploy_handoff(self, source, deploy_sid):
        launch_id = str(uuid.uuid4())
        at = time.time()
        self.store.update_worktree_meta(source, {
            'deferred_deploy': {'requested': True, 'at': at},
            'deploy_handoff': {
                'state': 'queued', 'repo_root': str(self.repo), 'target_branch': 'main',
                'merged_commit': self.git(self.repo, 'rev-parse', 'HEAD').stdout.strip(),
                'launch_id': launch_id, 'at': at, 'request_at': at,
            },
        })
        worktree_handlers._finish_deploy_handoff(self.board, self.store, source, launch_id, sid=deploy_sid)

    def test_parent_messages_refresh_when_hidden_deploy_replaces_same_length_reply(self):
        from tatai.core import transcripts

        parent = self.session(status='completed')
        _, checkout = self.create(parent)
        self.board.sessions[parent]['cwd'] = str(checkout)
        child = self.session(status='running')
        self.finish_deploy_handoff(parent, child)
        at = time.time()
        native = {
            parent: {'revision': 1, 'messages': [{'role': 'user', 'text': '请部署', 'timestamp': at - 1}]},
            child: {'revision': 2, 'messages': [
                {'role': 'user', 'text': '【Tower 主干部署】系统交接', 'timestamp': at},
                {'role': 'assistant', 'phase': 'commentary', 'text': '正在构建', 'timestamp': at + 1},
            ]},
        }
        url = f'/api/sessions/{parent}/messages'
        with patch.object(transcripts, 'read_raw_host_transcript', side_effect=lambda board, sid: native[sid]):
            code, first = self.call(url)
            self.assertEqual(code, 200, first)
            old_url = f"{url}?since={len(first['messages'])}&rev={first['revision']}&stamp={first['stamp']}"
            code, unchanged = self.call(old_url)
            self.assertEqual(code, 200, unchanged)
            self.assertTrue(unchanged['unchanged'])
            native[child]['messages'][1].update(phase='final_answer', text='部署完成')
            self.board.sessions[child].update(status='completed', completed_at=at + 2, last_activity_at=at + 2)
            code, changed = self.call(old_url)
        self.assertEqual(code, 200, changed)
        self.assertFalse(changed.get('unchanged'))
        self.assertNotEqual(first['stamp'], changed['stamp'])
        self.assertIn('部署完成', [m['text'] for m in changed['messages'] if m.get('worktree_deploy_child')])
        self.assertIn('completed', [m['event_state'] for m in changed['messages'] if m.get('kind') == 'worktree_deploy_event'])

    def deploy_hook(self, sid, host='codex', *, native=None, command='make macos-install', **tool_input):
        native = native or sid
        if host == 'antigravity':
            route = '/internal/antigravity-hooks'
            payload = {'hookEventName': 'PreToolUse', 'conversationId': native, 'cwd': str(self.repo),
                       'toolCall': {'name': 'run_command', 'args': {'CommandLine': command, **tool_input}}}
        else:
            route = f'/internal/{"board" if host == "codex" else "claude"}-hooks'
            payload = {'hook_event_name': 'PreToolUse', 'session_id': native, 'cwd': str(self.repo),
                       'tool_name': 'Bash', 'tool_input': {'command': command, **tool_input}}
        code, response = self.call(route, payload, plugin=True)
        self.assertEqual(code, 200, response)
        output = response['output'] or {}
        decision = (output.get('hookSpecificOutput') or {}).get('permissionDecision') or output.get('decision')
        self.assertNotEqual(decision, 'deny', response)

    def assert_committed_release(self, receipt, *, previous_head):
        self.assertEqual((receipt['state'], receipt['branch'], receipt['pushed']), ('committed', 'main', False))
        self.assertNotEqual(previous_head, receipt['commit'])
        self.assertEqual(self.git(self.repo, 'rev-parse', 'HEAD').stdout.strip(), receipt['commit'])
        self.assertEqual(self.git(self.repo, 'status', '--porcelain').stdout, '')

    def test_deployment_pretooluse_blocks_all_supported_hosts(self):
        command = 'make macos-install'
        for host, cli in (('codex', True), ('claude', True), ('antigravity', False), ('antigravity', True)):
            with self.subTest(host=host, cli=cli):
                native = str(uuid.uuid4())
                sid = native if host == 'codex' else session_hosts.register(host, native, str(self.repo))
                row, path = self.create(sid, host=host)
                if host == 'antigravity':
                    route = '/internal/antigravity-hooks'
                    payload = {'hookEventName': 'PreToolUse', 'conversationId': native, 'cliRunner': cli,
                               'cwd': str(path if cli else self.repo),
                               'toolCall': {'name': 'run_command', 'args': {'CommandLine': command}}}
                else:
                    route = f'/internal/{"board" if host == "codex" else "claude"}-hooks'
                    payload = {'hook_event_name': 'PreToolUse', 'session_id': native, 'cliRunner': cli,
                               'cwd': str(path), 'tool_name': 'Bash', 'tool_input': {'command': command}}
                code, response = self.call(route, payload, plugin=True)
                self.assertEqual(code, 200, response)
                output = response['output']
                decision = (output.get('hookSpecificOutput') or {}).get('permissionDecision') or output.get('decision')
                self.assertEqual(decision, 'deny')
                record = self.store.get_worktree(row['session_id'])
                deferred = worktree_handlers.public_worktree(record)['deferred_deploy']
                self.assertEqual((deferred['requested'], deferred['host'], deferred['blocked_command']),
                                 (True, host, command))

    def test_auto_merge_launches_one_deployment_session_from_main(self):
        launched, _ = self.mock_codex()
        with patch.object(codex, 'codex_project_for', return_value=self.project_id):
            code, body = self.start_codex(worktree_mode='worktree', prompt='修改代码并安装 Tower')
            self.assertEqual(code, 201, body)
            sid = body['threadId']
            record = worktree_handlers.bound_worktree(self.board, sid)
            checkout = Path(record['worktree_path'])
            (checkout / 'deployable.txt').write_text('changes to deploy')
            hook = {'hook_event_name': 'PreToolUse', 'session_id': sid, 'tool_name': 'Bash',
                    'tool_input': {'command': 'make macos-install'}}
            _, response = self.call('/internal/board-hooks', hook, plugin=True)
            self.assertEqual(response['output']['hookSpecificOutput']['permissionDecision'], 'deny')
            # Publish completion without waking unrelated host threads.
            with self.board.lock:
                self.board.sessions[sid]['status'] = 'completed'
                self.board.followups[sid]['status'] = 'completed'
            self.dispatch_auto_merges()
            public = self.sessions()[sid]['worktree']
            handoff = public['deploy_handoff']
            self.assertNotIn('deploy_handoff', public['auto_merge'])
            commit = self.git(self.repo, 'rev-parse', 'HEAD').stdout.strip()
            self.assertEqual((handoff['state'], handoff['target_commit'], handoff['target_branch']),
                             ('started', commit, 'main'))
            self.assertFalse(public['deferred_deploy']['requested'])
            deploy_sid = self.integrator_batch()['run_session_id']
            integrator = self.sessions()[handoff['integrator_session_id']]
            self.assertTrue(integrator['is_repo_integrator'])
            self.assertEqual(integrator['status'], 'running')
            self.assertEqual(self.sessions()[sid]['status'], 'completed')
            self.assertEqual(self.board.sessions[deploy_sid]['cwd'], str(self.repo))
            self.assertIsNone(worktree_handlers.bound_worktree(self.board, deploy_sid))
            prompt = self.board.followups[deploy_sid]['bridge'].prompt
            for value in (commit, str(self.repo), '修改代码并安装 Tower', 'make macos-install',
                          'git add -A', 'git commit', 'Tower 会在验收后推送部署期间产生的主干提交'):
                self.assertIn(value, prompt)
            self.assertEqual((self.repo / 'deployable.txt').read_text(), 'changes to deploy')
            self.assertEqual(launched, [str(checkout), str(self.repo)])

            (self.repo / 'release-receipt.txt').write_text('complete release')
            self.deploy_hook(deploy_sid)
            with self.board.lock:
                self.board.sessions[deploy_sid]['status'] = 'completed'
                self.board.followups[deploy_sid]['status'] = 'completed'
            self.dispatch_auto_merges()
            self.call('/internal/board-hooks', hook, plugin=True)
            worktree_handlers.arm_worktree_auto_merge(self.board, sid)
            self.dispatch_auto_merges()
            self.assertEqual(launched, [str(checkout), str(self.repo)])
            record = self.store.get_worktree(record['session_id'])
            self.assertFalse(record['meta']['deferred_deploy']['requested'])
            settled = record['meta']['deploy_handoff']
            self.assertEqual(settled['state'], 'settled')
            self.assertNotIn(record['session_id'], worktree_handlers._armed_deploy_handoffs(self.board))
            receipt = settled['post_deploy_commit']
            self.assert_committed_release(receipt, previous_head=commit)
            self.assertEqual(self.git(self.repo, 'show', 'HEAD:release-receipt.txt').stdout, 'complete release')
            self.assertEqual(self.sessions()[sid]['worktree']['deploy_handoff']['post_deploy_commit'], receipt)
            self.assertNotIn(deploy_sid, self.sessions())
            self.assertNotIn('post_deploy_commit', self.board.sessions[deploy_sid])
            self.assertIn(record['session_id'], worktree_handlers.dispatch_idle_worktree_gc(
                self.board, force=True, idle_seconds=0,
            )['cleaned'])

    def test_handoff_requires_clean_deployment_turn_and_skips_when_disabled(self):
        cases = [
            ('failed', {}, None), ('completed', {'last_error': 'deployment failed'}, None),
            ('completed', {'last_event': 'turn_aborted'}, None),
            ('completed', {'needs_approval': True}, None),
            ('completed', {'needs_input': True}, None),
            ('completed', {}, {'status': 'paused_checkpoint'}),
            ('completed', {}, None),
        ]
        for i, (status, flags, team_state) in enumerate(cases):
            with self.subTest(status=status, flags=flags, team_state=team_state):
                source = self.session(status='completed')
                _, path = self.create(source)
                self.board.sessions[source]['cwd'] = str(path)
                deploy_sid = self.session(status=status)
                self.board.sessions[deploy_sid].update(flags)
                if team_state:
                    teams.enable_team_session(deploy_sid, {'id': 'release', 'roles': [{'id': 'lead', 'host': 'codex'}]})
                    teams.update_team_state(deploy_sid, **team_state)
                self.finish_deploy_handoff(source, deploy_sid)
                (self.repo / 'deployed.txt').write_text('full release')
                disabled = i == len(cases) - 1
                if disabled:
                    self.store.set_settings({'auto_commit_main_after_deploy': False})
                with patch.object(worktree, 'auto_commit_main_after_deploy') as commit:
                    self.dispatch_auto_merges()
                    commit.assert_not_called()
                handoff = self.store.get_worktree(source)['meta']['deploy_handoff']
                self.assertEqual(handoff['state'], 'settled' if disabled else 'blocked')
                self.assertNotIn('post_deploy_commit', handoff)
                self.assertNotIn(source, worktree_handlers._armed_deploy_handoffs(self.board))

    def test_legacy_started_handoff_settles_without_authorizing_commit(self):
        (self.repo / 'example.txt').write_text('unverified changes\n')
        before = self.snapshot()
        for reconcile, status in ((True, 'completed'), (False, 'completed'), (False, 'running')):
            with self.subTest(reconcile=reconcile, status=status):
                source = self.session(status='completed')
                self.create(source)
                deploy_sid = self.session(status=status)
                historical = {
                    'state': 'started', 'repo_root': str(self.repo), 'target_branch': 'main',
                    'deploy_session_id': deploy_sid, 'deployed_commit': before['main'].strip(),
                    'at': time.time() - 60, 'message': '历史部署交接',
                }
                self.store.update_worktree_meta(source, {'deploy_handoff': historical})
                with patch.object(worktree, 'auto_commit_main_after_deploy') as commit:
                    if reconcile:
                        worktree_handlers.reconcile_worktree_dispatch(self.board, {})
                        self.assertEqual(self.store.get_worktree(source)['meta']['deploy_handoff']['state'], 'settled')
                    self.dispatch_auto_merges()
                    if status == 'running':
                        self.board.sessions[deploy_sid]['status'] = 'completed'
                        self.dispatch_auto_merges()
                    commit.assert_not_called()
                record = self.store.get_worktree(source)
                settled = record['meta']['deploy_handoff']
                self.assertGreater(settled['at'], historical['at'])
                self.assertEqual(settled, {**historical, 'state': 'settled', 'at': settled['at']})
                self.assertEqual(worktree_handlers.public_worktree(record)['deploy_handoff']['state'], 'started')
                self.assertNotIn(source, worktree_handlers._armed_deploy_handoffs(self.board))
                self.assertEqual(self.snapshot(), before)

    def test_restart_settles_completed_handoff_after_a_newer_followup_without_committing(self):
        source = self.session(status='completed')
        self.create(source)
        deploy_sid = self.session(status='completed')
        submitted_at = time.time() - 60
        self.board.followups[deploy_sid] = {'submitted_at': submitted_at, 'status': 'completed'}
        self.finish_deploy_handoff(source, deploy_sid)
        historical = self.store.get_worktree(source)['meta']['deploy_handoff']
        self.assertEqual(historical['deploy_submitted_at'], submitted_at)
        self.assertEqual(worktree_handlers._armed_deploy_handoffs(self.board)[source], deploy_sid)
        self.board.followups[deploy_sid]['submitted_at'] = time.time()
        self.board.save_observed_sessions()
        (self.repo / 'example.txt').write_text('unverified changes after followup\n')
        before = self.snapshot()

        with patch.object(worktree, 'auto_commit_main_after_deploy') as commit:
            restarted = Board(('127.0.0.1', 0), Handler)
            self.addCleanup(restarted.server_close)
            self.assertEqual(restarted.sessions[deploy_sid]['status'], 'completed')
            self.assertNotIn(deploy_sid, restarted.followups)
            self.assertNotIn(source, worktree_handlers._armed_deploy_handoffs(restarted))
            # The Board constructor runs the startup reconciliation.
            settled = self.store.get_worktree(source)['meta']['deploy_handoff']
            self.assertEqual(settled, {**historical, 'state': 'settled', 'at': settled['at']})
            self.dispatch_auto_merges(restarted)
            commit.assert_not_called()
        self.assertEqual(self.snapshot(), before)

    def test_restart_settles_handoff_with_commit_receipt_without_retrying(self):
        (self.repo / 'example.txt').write_text('unverified changes after restart\n')
        before = self.snapshot()
        for state in ('committing', 'committed'):
            with self.subTest(state=state):
                source = self.session(status='completed')
                self.create(source)
                deploy_sid = self.session(status='completed')
                receipt = {
                    'state': state, 'deploy_session_id': deploy_sid, 'at': time.time() - 60,
                    'commit': before['main'].strip() if state == 'committed' else None,
                }
                historical = {
                    'state': 'started', 'repo_root': str(self.repo), 'target_branch': 'main',
                    'deploy_session_id': deploy_sid, 'at': receipt['at'], 'post_deploy_commit': receipt,
                }
                self.store.update_worktree_meta(source, {'deploy_handoff': historical})
                with patch.object(worktree, 'auto_commit_main_after_deploy') as commit:
                    restarted = Board(('127.0.0.1', 0), Handler)
                    self.addCleanup(restarted.server_close)
                    settled = self.store.get_worktree(source)['meta']['deploy_handoff']
                    self.assertEqual(settled['state'], 'settled')
                    self.assertEqual(settled['deploy_session_id'], deploy_sid)
                    result = settled['post_deploy_commit']
                    if state == 'committing':
                        self.assertEqual(result['state'], 'blocked')
                        self.assertEqual(result['blocker'], 'interrupted')
                        self.assertEqual(result['message'], '自动提交中断，请核对主仓 Git 状态')
                        self.assertEqual(result['deploy_session_id'], deploy_sid)
                    else:
                        self.assertEqual(result, receipt)
                    self.dispatch_auto_merges(restarted)
                    commit.assert_not_called()
                self.assertEqual(self.snapshot(), before)

    def test_main_deploy_hooks_commit_all_changes_locally_for_supported_hosts(self):
        remote = self.root / 'remote.git'
        subprocess.run(['git', 'init', '--bare', str(remote)], check=True, capture_output=True)
        self.git(self.repo, 'remote', 'add', 'origin', str(remote))
        for host in ('antigravity', 'claude', 'codex'):
            with self.subTest(host=host):
                sid = self.session(provider=host)
                native = sid
                if host != 'codex':
                    sid = session_hosts.register(host, native, str(self.repo))
                    self.board.sessions[sid] = dict(self.board.sessions.pop(native), session_id=sid)
                self.deploy_hook(sid, host, native=native)
                head = self.git(self.repo, 'rev-parse', 'HEAD').stdout.strip()
                self.board.sessions[sid]['status'] = 'completed'
                (self.repo / 'example.txt').write_text(f'{host}: tracked edit')
                (self.repo / f'{host}.txt').write_text(f'{host}: new file')
                self.dispatch_auto_merges()
                self.assert_committed_release(self.sessions()[sid]['post_deploy_commit'], previous_head=head)
                self.assertEqual(self.git(self.repo, 'show', f'HEAD:{host}.txt').stdout, f'{host}: new file')
                self.assertEqual(self.git(self.repo, 'show', 'HEAD:example.txt').stdout, f'{host}: tracked edit')
        self.assertEqual(self.git(remote, 'for-each-ref').stdout, '')

    def test_main_deploy_hook_pushes_auto_commit_to_configured_upstream(self):
        remote = self.root / 'remote.git'
        self.git(self.repo, 'init', '--bare', str(remote))
        self.git(self.repo, 'remote', 'add', 'origin', str(remote))
        self.git(self.repo, 'push', '-u', 'origin', 'HEAD:refs/heads/release/stable')
        sid = self.session(provider='codex')
        self.deploy_hook(sid, 'codex', native=sid)
        self.board.sessions[sid]['status'] = 'completed'
        (self.repo / 'example.txt').write_text('fully deployed release')
        self.dispatch_auto_merges()
        receipt = self.sessions()[sid]['post_deploy_commit']
        head = self.git(self.repo, 'rev-parse', 'HEAD').stdout.strip()
        self.assertEqual((receipt['state'], receipt['pushed'], receipt['commit']), ('committed', True, head))
        self.assertEqual(self.git(remote, 'rev-parse', 'refs/heads/release/stable').stdout.strip(), head)

    def test_main_deploy_from_hidden_worker_waits_for_root_completion(self):
        sid = self.session()
        worker = self.session()
        self.board.sessions[worker]['is_team_worker'] = True
        teams.enable_team_session(sid, {'id': 'release', 'roles': [{'id': 'lead', 'host': 'codex'}]})
        teams.bind_worker_session(sid, 'lead', worker, 'codex')
        teams.update_team_state(sid, status='running')
        self.deploy_hook(worker)
        (self.repo / 'release.txt').write_text('team release')
        self.board.sessions[worker]['status'] = 'completed'
        head = self.git(self.repo, 'rev-parse', 'HEAD').stdout.strip()
        self.dispatch_auto_merges()
        self.assertEqual(self.git(self.repo, 'rev-parse', 'HEAD').stdout.strip(), head)
        self.board.sessions[sid]['status'] = 'completed'
        teams.update_team_state(sid, status='idle', last_turn_outcome='completed')
        self.dispatch_auto_merges()
        self.assert_committed_release(self.sessions()[sid]['post_deploy_commit'], previous_head=head)

    def test_main_deploy_sensitive_files_and_busy_main_block_the_entire_commit(self):
        for unsafe in ('.env', '.ui-audit/screenshot.png', None):
            with self.subTest(unsafe=unsafe):
                sid = self.session()
                self.deploy_hook(sid)
                self.board.sessions[sid]['status'] = 'completed'
                (self.repo / 'example.txt').write_text('deployed with other changes')
                (self.repo / 'new-source.txt').write_text('deployed')
                peer = None
                if unsafe:
                    path = self.repo / unsafe
                    path.parent.mkdir(exist_ok=True)
                    path.write_text('fixture')
                else:
                    peer = self.session()
                before = self.snapshot()
                status = self.git(self.repo, 'status', '--porcelain', '-uall').stdout
                self.dispatch_auto_merges()
                receipt = self.sessions()[sid]['post_deploy_commit']
                self.assertEqual((receipt['state'], receipt['pushed']), ('blocked', False))
                if unsafe:
                    self.assertIn(unsafe, receipt['flagged_files'])
                    path.unlink()
                    if path.parent != self.repo:
                        path.parent.rmdir()
                else:
                    self.assertEqual(receipt['blocker'], 'main_checkout_busy')
                    self.board.sessions[peer]['status'] = 'completed'
                self.assertEqual(self.snapshot()['index'], before['index'])
                self.assertEqual(self.snapshot()['main'], before['main'])
                expected = [line for line in status.splitlines() if not unsafe or line[3:] != unsafe]
                self.assertEqual(self.git(self.repo, 'status', '--porcelain', '-uall').stdout.splitlines(), expected)

    def test_main_deploy_never_commits_disabled_failed_superseded_or_restarted_turns(self):
        (self.repo / 'release.txt').write_text('deployed')
        before = self.snapshot()
        for condition in ('disabled', 'failed', 'superseded', 'non_deploy_command', 'restarted'):
            with self.subTest(condition=condition):
                sid = self.session()
                if condition == 'disabled':
                    self.store.set_settings({'auto_commit_main_after_deploy': False})
                self.deploy_hook(sid, command='git status' if condition == 'non_deploy_command' else 'make macos-install')
                task = self.board.sessions[sid]
                task['status'] = 'completed'
                if condition == 'failed':
                    task['last_error'] = 'deployment failed'
                if condition == 'superseded':
                    task['prompt_at'] = time.time()
                board = self.board
                if condition == 'restarted':
                    self.board.save_created_threads()
                    board = Board(('127.0.0.1', 0), Handler)
                    self.addCleanup(board.server_close)
                    board.sessions[sid] = dict(task)
                with patch.object(worktree, 'auto_commit_main_after_deploy') as commit:
                    self.dispatch_auto_merges(board)
                    if condition == 'disabled':
                        self.store.set_settings({'auto_commit_main_after_deploy': True})
                        self.dispatch_auto_merges(board)
                    commit.assert_not_called()
                if condition == 'restarted':
                    self.board.sessions.pop(sid)
                self.assertEqual(self.snapshot(), before)

    def test_antigravity_canceled_stop_does_not_commit_a_captured_deployment(self):
        native = str(uuid.uuid4())
        sid = session_hosts.register('antigravity', native, str(self.repo))
        with self.board.lock:
            self.board.sessions[sid] = {
                'session_id': sid, 'provider': 'antigravity', 'status': 'running', 'cwd': str(self.repo),
                'created_by_board': True, 'title': '部署测试', 'updated_at': time.time(),
            }
        self.deploy_hook(sid, 'antigravity', native=native)
        (self.repo / 'release.txt').write_text('deployed')
        before = self.snapshot()
        code, body = self.call('/internal/antigravity-hooks', {
            'hookEventName': 'Stop', 'conversationId': native, 'cwd': str(self.repo),
            'terminationReason': 'USER_CANCELED',
        }, plugin=True)
        self.assertEqual(code, 200, body)
        self.assertEqual(self.board.sessions[sid]['last_event'], 'board_stopped')
        self.dispatch_auto_merges()
        self.assertNotIn('post_deploy_commit', self.sessions()[sid])
        self.assertEqual(self.snapshot(), before)

    def test_handoff_marks_uncached_native_codex_question_blocked_before_git(self):
        source = self.session(status='completed')
        _, path = self.create(source)
        self.board.sessions[source]['cwd'] = str(path)
        sid = self.session(status='completed')
        self.finish_deploy_handoff(source, sid)
        with patch.object(self.board.questions, 'get', return_value={'pending': [{'id': 'q'}]}), \
                patch.object(worktree, 'auto_commit_main_after_deploy') as commit:
            worktree_handlers.dispatch_ready_worktree_auto_merges(self.board)
            for thread in threading.enumerate():
                if thread.name == f'worktree-post-deploy-{sid[:8]}':
                    thread.join(10)
            commit.assert_not_called()
        handoff = self.store.get_worktree(source)['meta']['deploy_handoff']
        self.assertEqual(handoff['state'], 'blocked')
        self.assertEqual(handoff['post_deploy_commit']['blocker'], 'session_not_ready')

    def test_handoff_waits_for_main_and_blocks_if_branch_changes(self):
        for wrong_branch in (False, True):
            with self.subTest(wrong_branch=wrong_branch):
                sid = self.session(status='completed')
                row, path = self.create(sid)
                self.board.sessions[sid]['cwd'] = str(path)
                (path / f'publish-{wrong_branch}.txt').write_text('publish')
                worktree_handlers.check_worktree_deploy_guard(self.board, sid, 'Bash', {'command': 'make macos-install'})
                original_merge = worktree.auto_merge_worktree
                dirt = self.repo / 'main-dirt'

                def dirty_after_merge(*args, **kwargs):
                    result = original_merge(*args, **kwargs)
                    dirt.write_text('user changes')
                    return result

                worktree_handlers.arm_worktree_auto_merge(self.board, sid)
                with patch.object(worktree, 'auto_merge_worktree', side_effect=dirty_after_merge), \
                        patch.object(worktree_handlers, '_session_launcher') as launcher:
                    self.dispatch_auto_merges()
                    launcher.assert_not_called()
                handoff = self.store.get_worktree(row['session_id'])['meta']['deploy_handoff']
                self.assertEqual(handoff['state'], 'queued')
                self.assertEqual(dirt.read_text(), 'user changes')
                dirt.unlink()
                if wrong_branch:
                    self.git(self.repo, 'checkout', '-b', 'other')
                def deploy(*args):
                    return 201, {'threadId': self.session()}

                with patch.object(worktree_handlers.WorktreeLaunch, 'run',
                                  side_effect=deploy) as launch:
                    self.dispatch_auto_merges()
                handoff = self.store.get_worktree(row['session_id'])['meta']['deploy_handoff']
                self.assertEqual(handoff['state'], 'blocked' if wrong_branch else 'started')
                self.assertEqual(launch.call_count, 0 if wrong_branch else 1)
                if not wrong_branch:
                    self.board.sessions[self.integrator_batch()['run_session_id']]['status'] = 'completed'
                    self.dispatch_auto_merges()

    def test_restart_recovers_deployment_after_git_merge_without_a_receipt(self):
        launched, _ = self.mock_codex()
        sid = self.session(status='completed')
        _, checkout = self.create(sid, auto_deploy_after_merge=False)
        self.board.sessions[sid]['cwd'] = str(checkout)
        board = self.board
        previous_commit = None
        for turn in range(1, 4):
            with self.subTest(turn=turn), patch.object(codex, 'codex_project_for', return_value=self.project_id):
                (checkout / 'deployable.txt').write_text(f'turn {turn}\n')
                commit = self.commit(checkout, f'change for turn {turn}')
                worktree_handlers.arm_worktree_auto_merge(board, sid)
                worktree_handlers.check_worktree_deploy_guard(
                    board, sid, 'Bash', {'command': 'make macos-install'},
                )
                self.store.update_worktree_meta(sid, {
                    'auto_merge': {'state': 'merging', 'target_branch': 'main', 'at': time.time()},
                })
                # Simulate Git succeeding before the merge worker can persist the receipt.
                self.git(self.repo, 'merge', '--ff-only', commit)
                row = self.store.get_worktree(sid)
                self.assertEqual(row['meta'].get('merged_commit'), previous_commit)
                if turn == 3:
                    # The retry persisted a verified no-changes outcome and stopped before queuing it.
                    verified = worktree.auto_merge_worktree(row, store=self.store)
                    self.assertEqual((verified['reason'], verified['merged_commit']), ('no_changes', commit))
                board.save_observed_sessions()
                board.save_created_threads()

                board = Board(('127.0.0.1', 0), Handler)
                self.addCleanup(board.server_close)
                if turn != 3:
                    self.assertEqual(self.store.get_worktree(sid)['meta']['auto_merge']['state'], 'queued')
                self.dispatch_auto_merges(board)
                meta = self.store.get_worktree(sid)['meta']
                self.assertEqual((meta['auto_merge']['reason'], meta['merged_target'], meta['merged_commit']),
                                 ('no_changes', 'main', commit))
                handoff = meta['deploy_handoff']
                self.assertEqual((handoff['state'], handoff['target_commit']), ('started', commit))
                self.assertFalse(meta['deferred_deploy']['requested'])
                self.assertEqual(launched, [str(self.repo)] * turn)
                self.assertEqual(board.sessions[self.integrator_batch()['run_session_id']]['cwd'], str(self.repo))
                self.dispatch_auto_merges(board)
                self.assertEqual(len(launched), turn)
                board.sessions[self.integrator_batch()['run_session_id']]['status'] = 'completed'
                board.followups[self.integrator_batch()['run_session_id']]['status'] = 'completed'
                self.dispatch_auto_merges(board)
                previous_commit = commit

    def test_manual_merge_response_exposes_queued_deployment_with_auto_merge_disabled(self):
        sid = self.session(status='completed')
        _, checkout = self.create(sid, auto_merge_on_complete=False)
        self.board.sessions[sid]['cwd'] = str(checkout)
        (checkout / 'deployable.txt').write_text('manual merge\n')
        commit = self.commit(checkout, 'changes to deploy')
        worktree_handlers.check_worktree_deploy_guard(self.board, sid, 'Bash', {'command': 'make macos-install'})

        code, merged = self.call(self.worktree_url(sid, 'merge'), {'target_branch': 'main'})

        self.assertEqual(code, 200, merged)
        self.assertEqual(merged['status'], 'cleaned')
        self.assertEqual(merged['record'], merged['worktree'])
        public = merged['worktree']
        self.assertIsNone(public['auto_merge'])
        handoff = public['deploy_handoff']
        self.assertEqual((handoff['state'], handoff['target_branch'], handoff['merged_commit']),
                         ('queued', 'main', commit))
        self.assertEqual(handoff, self.store.get_worktree(sid)['meta']['deploy_handoff'])
        self.assertFalse(checkout.exists())

    def test_antigravity_pending_deploy_handoff_binds_native_session_once(self):
        sid = self.session(status='completed', provider='antigravity')
        row, path = self.create(sid, host='antigravity')
        self.board.sessions[sid]['cwd'] = str(path)
        (path / 'handoff.txt').write_text('publish from main')
        worktree_handlers.check_worktree_deploy_guard(
            self.board, sid, 'run_command', {'CommandLine': 'make macos-install'},
        )
        worktree_handlers.arm_worktree_auto_merge(self.board, sid)
        with patch.object(antigravity, 'get_antigravity_transport_mode', return_value='app'), \
                patch.object(antigravity, 'resolve_project_id_for_cwd', return_value='registered-main-project'), \
                patch.object(antigravity, 'direct_bridge_available', return_value=True), \
                patch.object(antigravity, 'run_direct_agentapi_job', return_value={'ok': True}) as job, \
                patch.object(antigravity.time, 'sleep'):
            self.dispatch_auto_merges()
            self.dispatch_auto_merges()
        job.assert_called_once()
        params = job.call_args.args[0]
        self.assertEqual((params['cwd'], params['project_id']), (str(self.repo), 'registered-main-project'))
        pending = self.store.get_worktree(row['session_id'])['meta']['deploy_handoff']
        self.assertEqual(pending['state'], 'queued')
        self.assertEqual(self.integrator_batch()['launch_id'], params['launch_id'])
        deploy_sid = self.session(provider='antigravity')
        worktree_handlers.finish_antigravity_launch(self.board, params['launch_id'], sid=deploy_sid)
        worktree_handlers.finish_antigravity_launch(self.board, params['launch_id'], sid=deploy_sid)
        meta = self.store.get_worktree(row['session_id'])['meta']
        self.assertEqual((meta['deploy_handoff']['state'], self.integrator_batch()['run_session_id']),
                         ('started', deploy_sid))
        self.assertFalse(meta['deferred_deploy']['requested'])

        # A late authoritative UUID replaces a provisional binding without exposing either child.
        canonical = self.session(provider='antigravity')
        self.board.antigravity_launches[params['launch_id']]['bound_authoritative'] = True
        worktree_handlers.finish_antigravity_launch(self.board, params['launch_id'], sid=canonical)
        self.assertEqual(self.integrator_batch()['run_session_id'], canonical)
        self.assertTrue({canonical, deploy_sid, params['launch_id']} <= worktree_handlers.hidden_deploy_session_ids(self.board))
        self.assertFalse({canonical, deploy_sid, params['launch_id']} & self.sessions().keys())

    def test_team_deploy_handoff_preserves_team_config_and_uses_main_checkout(self):
        sid = self.session(status='completed')
        row, path = self.create(sid, host='team')
        self.board.sessions[sid].update(cwd=str(path), is_team_root=True)
        teams.enable_team_session(sid, {'id': 'deployment-test', 'roles': [
            {'id': 'lead', 'host': 'codex'}, {'id': 'reviewer', 'host': 'antigravity'},
        ]})
        teams.update_team_state(sid, status='completed')
        expected = teams.get_team_session(sid)['config']
        (path / 'team-release.txt').write_text('team release')
        worktree_handlers.check_worktree_deploy_guard(self.board, sid, 'Bash', {'command': 'make macos-install'})
        worktree_handlers.arm_worktree_auto_merge(self.board, sid)
        with patch.object(team_orchestrator, 'start_team_turn') as start:
            self.dispatch_auto_merges()
        meta = self.store.get_worktree(row['session_id'])['meta']
        handoff = meta['deploy_handoff']
        self.assertEqual(handoff['state'], 'started')
        deploy_sid = self.integrator_batch()['run_session_id']
        self.assertEqual(start.call_args.args[1], deploy_sid)
        self.assertEqual(self.board.sessions[deploy_sid]['cwd'], str(self.repo))
        expected['final_gate'] = {**expected['final_gate'], 'enabled': False}
        expected['roles'] = [{**role, 'archive_mode': 'skip_context', 'review_gate': False} for role in expected['roles']]
        self.assertEqual(teams.get_team_session(deploy_sid)['config'], expected)

    def test_conflict_dispatch_in_current_single_and_team_session(self):
        def start_repair(_board, session_id, **_kwargs):
            teams.update_team_state(session_id, status='running')
            return 'internal-task'

        for team in (False, True):
            with self.subTest(team=team):
                sid = self.session(status='completed')
                row, path = self.create(sid, host='team' if team else 'codex')
                self.board.sessions[sid]['cwd'] = str(path)
                if team:
                    teams.enable_team_session(sid, {'id': 'repair-test', 'roles': [{'id': 'lead', 'host': 'codex'}]})
                    teams.update_team_state(sid, status='completed')
                (path / 'example.txt').write_text(f'isolated {team}\n')
                self.commit(path, 'isolated edit')
                (self.repo / 'example.txt').write_text(f'main {team}\n')
                self.commit(self.repo, 'main edit')
                worktree_handlers.arm_worktree_auto_merge(self.board, sid)
                self.model_reply(sid, DEPLOY_REPLY)
                with patch.object(team_orchestrator, 'start_team_turn', side_effect=start_repair) as team_turn, \
                        patch('tatai.core.dispatch.launch_codex_followup') as single_turn:
                    self.dispatch_auto_merges()
                self.assertEqual(team_turn.call_count, int(team))
                self.assertEqual(single_turn.call_count, int(not team))
                sent = (team_turn if team else single_turn).call_args
                self.assertEqual(sent.args[1], sid)
                for value in (str(path), 'main', 'example.txt', '测试', '严禁'):
                    self.assertIn(value, sent.kwargs['prompt'])
                self.assertEqual(self.store.get_worktree(row['session_id'])['meta']['auto_merge']['state'],
                                 'conflict_returning')
                self.assertEqual((self.repo / 'example.txt').read_text(), f'main {team}\n')

                self.git(path, 'merge', 'main', check=False)
                (path / 'example.txt').write_text(f'combined {team}\n')
                self.commit(path, 'resolve conflict and validate')
                with self.board.lock:
                    self.board.sessions[sid]['status'] = 'completed'
                    self.board.followups[sid] = {'status': 'completed'}
                    if team:
                        teams.update_team_state(sid, status='completed')
                with patch.object(worktree_integrator, 'dispatch_deployments'):
                    self.dispatch_auto_merges()
                meta = self.store.get_worktree(row['session_id'])['meta']
                self.assertEqual((meta['auto_merge']['state'], meta['auto_merge_conflict_attempts']), ('merged', 0))
                self.assertEqual((self.repo / 'example.txt').read_text(), f'combined {team}\n')
                job = self.store.get_latest_integration_job(sid)
                self.assertEqual(job['conflict_attempts'], 1)
                self.assertIs(job['meta']['turn_internal'], False)
                self.assertTrue(job['deploy_requested'])
                self.assertEqual(meta['deploy_handoff']['request']['source'], 'agent_handoff')
                self.assertEqual(meta['deploy_handoff']['merged_commit'], job['merged_commit'])
                self.store.update_integration_job(job['job_id'], state='deployed')
                self.store.update_worktree_meta(sid, {
                    'deploy_handoff': {**meta['deploy_handoff'], 'state': 'settled'},
                    'deferred_deploy': {**meta['deferred_deploy'], 'requested': False},
                })

    def test_conflict_attempt_limit_and_failed_resolution_are_terminal(self):
        for failed in (False, True):
            with self.subTest(failed=failed):
                sid = self.session(status='completed')
                row, path = self.create(sid)
                self.board.sessions[sid]['cwd'] = str(path)
                (path / 'example.txt').write_text(f'checkout {failed}\n')
                self.commit(path, 'conflicting checkout')
                (self.repo / 'example.txt').write_text(f'main {failed}\n')
                self.commit(self.repo, 'conflicting main')
                worktree_handlers.arm_worktree_auto_merge(self.board, sid)
                self.model_reply(sid)
                with patch('tatai.core.dispatch.launch_codex_followup') as launch:
                    self.dispatch_auto_merges()
                    self.board.followups[sid] = {'status': 'failed' if failed else 'completed'}
                    self.dispatch_auto_merges()
                    if not failed:
                        self.board.followups[sid] = {'status': 'completed'}
                        self.dispatch_auto_merges()
                    self.dispatch_auto_merges()
                    self.assertEqual(launch.call_count, 1)
                meta = self.store.get_worktree(row['session_id'])['meta']
                self.assertEqual(meta['auto_merge']['state'], 'blocked')
                self.assertEqual(meta['auto_merge']['blocker'], 'turn_failed' if failed else 'conflict_limit_reached')
                self.assertEqual(meta['auto_merge_conflict_attempts'], 1)
                self.assertEqual((self.repo / 'example.txt').read_text(), f'main {failed}\n')

    def test_gate_error_reject_pause_and_failure_persist_blocked_job(self):
        # Final-gate error/reject must NOT block auto-merge; only pause and turn failure block.
        for verdict in ('ERROR', 'REJECT'):
            with self.subTest(verdict=verdict):
                sid = self.session(status='completed')
                row, checkout = self.create(sid, auto_deploy_after_merge=False)
                fname = f'gate-{verdict.lower()}.txt'
                (checkout / fname).write_text('work under review\n')
                self.board.sessions[sid]['cwd'] = str(checkout)
                teams.enable_team_session(sid, {'id': 'test-gate', 'roles': [{'id': 'lead', 'host': 'codex'}]})
                teams.update_team_state(
                    sid, status='idle', last_turn_outcome='completed',
                    final_gate_state={'gate_verdict': verdict, 'summary': '终验状态'},
                )
                worktree_handlers.arm_worktree_auto_merge(self.board, sid)
                self.model_reply(sid)
                self.dispatch_auto_merges()
                saved = self.store.get_worktree(row['session_id'])
                self.assertEqual(saved['meta']['auto_merge']['state'], 'merged')
                self.assertTrue((self.repo / fname).exists())

        cases = [
            ('paused_checkpoint', 'paused_checkpoint', None, 'turn_paused'),
            ('failed', 'failed', None, 'turn_failed'),
        ]
        for status, outcome, verdict, blocker in cases:
            with self.subTest(blocker=blocker):
                sid = self.session(status='completed')
                row, checkout = self.create(sid)
                (checkout / 'gate.txt').write_text('work under review\n')
                self.board.sessions[sid]['cwd'] = str(checkout)
                teams.enable_team_session(sid, {'id': 'test-gate', 'roles': [{'id': 'lead', 'host': 'codex'}]})
                teams.update_team_state(
                    sid, status=status, last_turn_outcome=outcome,
                    final_gate_state={'gate_verdict': verdict, 'summary': '终验 180s 超时'} if verdict else None,
                )
                worktree_handlers.arm_worktree_auto_merge(self.board, sid)
                self.dispatch_auto_merges()
                saved = self.store.get_worktree(row['session_id'])
                self.assertFalse(saved['meta']['auto_merge_armed'])
                self.assertEqual(saved['meta']['auto_merge']['blocker'], blocker)
                code, result = self.call(self.worktree_url(sid, 'status'))
                self.assertEqual(code, 200, result)
                job = result['latest_integration_job']
                self.assertEqual((job['state'], job['blocker']), ('blocked', blocker))
                self.assertEqual(saved['meta']['auto_merge']['job_id'], job['job_id'])
                self.assertGreater(job['blocked_at'], 0)
                self.assertEqual(result['integration_stats']['blocked'], 1)
                self.assertEqual(self.sessions()[sid]['worktree']['latest_integration_job'], job)
                self.assertFalse((self.repo / 'gate.txt').exists())

    def test_manual_merge_force_and_stash_restore_main_changes(self):
        sid = self.session(status='completed')
        row, checkout = self.create(sid)
        self.board.sessions[sid]['cwd'] = str(checkout)
        (checkout / 'feature.txt').write_text('confirmed change\n')
        self.commit(checkout, 'feature')
        teams.enable_team_session(sid, {'id': 'test-force', 'roles': [{'id': 'lead', 'host': 'codex'}]})
        teams.update_team_state(sid, status='paused_checkpoint', last_turn_outcome='paused_checkpoint')
        worktree_handlers.arm_worktree_auto_merge(self.board, sid)
        self.dispatch_auto_merges()
        dirty_file = self.repo / 'local.txt'
        dirty_file.write_text('preserve main work\n')
        url = self.worktree_url(sid, 'merge')
        code, result = self.call(url, {'stash_main': True, 'cleanup_after': False})
        self.assertEqual((code, result['blockers']), (409, ['turn_paused']))
        self.board.followups[sid] = {'status': 'running'}
        self.assertEqual(self.call(url, {'force': True, 'stash_main': True})[0], 409)
        self.board.followups[sid] = {'status': 'completed'}
        with patch.object(self.board.questions, 'get', return_value={'pending': []}):
            code, result = self.call(url, {'force': True, 'stash_main': True, 'cleanup_after': False})
        self.assertEqual(code, 200, result)
        self.assertTrue(result['stash_restored'])
        self.assertFalse(result['stash_preserved'])
        self.assertIn('stash_ref', result)
        self.assertIn('stash_message', result)
        self.assertEqual(dirty_file.read_text(), 'preserve main work\n')
        self.assertEqual((self.repo / 'feature.txt').read_text(), 'confirmed change\n')
        job = self.store.get_latest_integration_job(row['session_id'])
        self.assertEqual(job['state'], 'merged')
        self.assertTrue(job['meta']['bypassed_gate'])
        self.assertFalse(self.store.get_worktree(row['session_id'])['meta']['auto_merge_armed'])
        self.assertIsNone(self.store.get_repo_lease(self.repo))

    def test_manual_conflict_retry_then_skip_releases_the_current_turn(self):
        sid = self.session(status='completed')
        row, checkout = self.create(sid)
        self.board.sessions[sid]['cwd'] = str(checkout)
        (checkout / 'example.txt').write_text('isolated\n')
        self.commit(checkout, 'isolated')
        (self.repo / 'example.txt').write_text('main\n')
        self.commit(self.repo, 'main')
        worktree_handlers.arm_worktree_auto_merge(self.board, sid)
        self.model_reply(sid)
        with patch('tatai.core.dispatch.dispatch_worktree_conflict_followup') as launch:
            self.dispatch_auto_merges()
            self.board.followups[sid] = {'status': 'completed'}
            self.dispatch_auto_merges()
            job = self.store.get_latest_integration_job(row['session_id'])
            self.assertEqual(job['blocker'], 'conflict_limit_reached')
            url = self.worktree_url(sid, 'resolve-conflict')
            self.assertEqual(self.call(url, {'job_id': 'stale'})[0], 409)
            code, result = self.call(url, {'job_id': job['job_id']})
            self.assertEqual(code, 200, result)
            self.assertEqual(result['latest_integration_job']['state'], 'conflict_returning')
            self.assertEqual(result['latest_integration_job']['job_id'], job['job_id'])
            self.assertEqual(launch.call_count, 2)
            self.assertEqual(launch.call_args.args[1], sid)
        code, result = self.call(self.worktree_url(sid, 'skip-integration'), {'job_id': job['job_id']})
        self.assertEqual(code, 200, result)
        skipped = result['latest_integration_job']
        self.assertEqual((skipped['state'], skipped['blocker'], skipped['message']),
                         ('skipped', 'user_skipped', '已跳过本轮自动合回'))
        self.board.followups[sid] = {'status': 'completed'}
        self.dispatch_auto_merges()
        self.assertFalse(self.store.get_worktree(row['session_id'])['meta']['auto_merge_armed'])
        self.assertEqual(self.store.get_latest_integration_job(row['session_id'])['state'], 'skipped')
        self.assertEqual((self.repo / 'example.txt').read_text(), 'main\n')

    def test_integration_actions_reject_guests_wrong_method_and_oversized_body(self):
        sid = self.session(status='completed')
        self.create(sid)
        headers = {
            auth.HEADER_CONNECTOR_TOKEN: self.board.connector_token,
            auth.HEADER_REMOTE_PRINCIPAL: auth.SHARE_GUEST_PRINCIPAL_VALUE,
            auth.HEADER_SHARE_ID: 'A' * 22,
        }
        for action in ('merge', 'resolve-conflict', 'skip-integration'):
            url = self.worktree_url(sid, action)
            conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=15)
            try:
                conn.request('GET', url)
                self.assertEqual(conn.getresponse().status, 404)
            finally:
                conn.close()
            self.assertEqual(self.call(url, {'job_id': 'x' * (16 * 1024)})[0], 400)
            for mode in ('view', 'chat'):
                guest = Mock(session_id=sid, mode=mode, tool_policy='readonly')
                shares = Mock(get_active_by_id_str=Mock(return_value=guest))
                with patch.object(self.board, 'share_store', return_value=shares):
                    self.assertEqual(self.call(url, {}, extra_headers=headers)[0], 403)
        for flag in ('force', 'stash_main'):
            self.assertEqual(self.call(self.worktree_url(sid, 'merge'), {flag: 'true'})[0], 400)

    def setup_callback_handoff(self, sid):
        row, checkout = self.create(sid)
        self.board.sessions[sid].update(cwd=str(checkout), app_unread=True)
        now = time.time()
        handoff = {
            'integrator_session_id': worktree_integrator.integrator_session_id(self.repo),
            'batch_id': str(uuid.uuid4()), 'batch_seq': 5, 'state': 'started', 'request_at': now,
            'target_branch': 'main', 'request': {'turn_at': now, 'handoff_turn_at': now},
        }
        self.store.update_worktree_meta(sid, {'deploy_handoff': handoff, 'last_human_turn_at': now})
        return handoff

    def test_deploy_callback_http_cancel_restore_replay_and_conflict(self):
        sid = self.session(status='completed')
        handoff = self.setup_callback_handoff(sid)
        url = self.worktree_url(sid, 'deploy-callback')
        self.assertEqual(self.call(url, {'action': 'cancel', 'batch_seq': True})[0], 400)
        self.assertEqual(self.call(url, {'action': 'cancel', 'batch_seq': 6})[0], 409)
        code, body = self.call(url, {'action': 'cancel', 'batch_seq': 5})
        self.assertEqual(code, 200, body)
        self.assertEqual(body['worktree']['deploy_callback'], body['deploy_callback'])
        self.assertEqual(body['deploy_callback']['state'], 'canceled')
        self.assertTrue(body['deploy_callback']['can_restore'])
        self.assertEqual(self.call(url, {'action': 'cancel', 'batch_seq': 5})[0], 409)
        code, body = self.call(url, {'action': 'restore', 'batch_id': handoff['batch_id']})
        self.assertEqual(code, 200, body)
        self.assertEqual(body['deploy_callback']['state'], 'armed')
        self.assertEqual(self.call(url, {'action': 'replay'})[0], 409)
        self.assertEqual(self.call(url, {'action': 'cancel'})[0], 200)
        record = self.store.get_worktree(sid)
        with self.store._write() as conn:
            meta = record['meta']
            meta['deploy_handoff']['state'] = 'settled'
            meta['deploy_callbacks'][handoff['batch_id']]['batch_state'] = 'settled'
            worktree_integrator._write_callback_meta(self.store, conn, record)
        self.board.sessions[sid]['status'] = 'running'
        code, body = self.call(url, {'action': 'replay', 'batch_id': handoff['batch_id'], 'batch_seq': 5})
        self.assertEqual(code, 200, body)
        self.assertEqual(body['deploy_callback']['state'], 'pending')
        pending = self.store.get_worktree(sid)['meta']['pending_post_deploy_continuation']
        self.assertIn('_replay_', pending['request_id'])
        self.assertEqual(self.call(url, {'action': 'restore'})[0], 409)

    def test_deploy_callback_http_rejects_share_guest(self):
        sid = self.session(status='completed')
        self.setup_callback_handoff(sid)
        headers = {
            auth.HEADER_CONNECTOR_TOKEN: self.board.connector_token,
            auth.HEADER_REMOTE_PRINCIPAL: auth.SHARE_GUEST_PRINCIPAL_VALUE,
            auth.HEADER_SHARE_ID: 'A' * 22,
        }
        guest = Mock(session_id=sid, mode='chat', tool_policy='trusted')
        shares = Mock(get_active_by_id_str=Mock(return_value=guest))
        with patch.object(self.board, 'share_store', return_value=shares):
            self.assertEqual(self.call(self.worktree_url(sid, 'deploy-callback'), {'action': 'cancel'},
                                       extra_headers=headers)[0], 403)
        self.assertTrue(worktree_handlers.has_active_deploy_callback(self.board, sid))

    def test_integrator_activity_keeps_actual_input_state_and_surfaces_unread_notice(self):
        sid = self.session(status='completed')
        handoff = self.setup_callback_handoff(sid)
        task = self.sessions()[sid]
        self.assertEqual(task['status'], 'completed')
        self.assertFalse(task.get('worktree_deploy_running'))
        self.assertTrue(task['worktree']['deploy_running'])
        self.assertTrue(task['handoff_report_pending'])
        self.assertEqual(task['deploy_callback']['state'], 'armed')
        self.assertFalse(task['unread'])
        worktree_handlers.arm_worktree_auto_merge(self.board, sid, prompt='看一下部署进度')
        task = self.sessions()[sid]
        self.assertFalse(task['handoff_report_pending'])
        self.assertTrue(task['unread'])
        self.assertEqual(task['deploy_callback']['state'], 'armed')
        notice = {'batch_id': 'previous-blocked-batch', 'batch_seq': 4, 'batch_state': 'blocked',
                  'callback_state': 'superseded', 'reason': 'newer_deploy_batch', 'summary': '旧批次受阻',
                  'at': time.time()}
        self.board.sessions[sid]['app_unread'] = False
        self.store.update_worktree_meta(sid, {'deploy_terminal_notice': notice})
        projected = self.sessions()[sid]
        self.assertTrue(projected['unread'])
        self.assertGreaterEqual(projected['last_activity_at'], notice['at'])
        self.assertNotEqual(projected['content_stamp'], task['content_stamp'])
        self.assertEqual(projected['worktree']['deploy_terminal_notice'], notice)
        self.assertEqual(projected['deploy_callback']['batch_id'], handoff['batch_id'])
        self.board.read_markers[sid] = notice['at']
        self.assertFalse(self.sessions()[sid]['unread'])

    def test_stop_dialogue_preserves_background_callback_and_explains_it(self):
        sid = self.session(status='running')
        self.setup_callback_handoff(sid)
        self.board.sessions[sid]['turn_id'] = 'human-turn'
        with patch.object(followups, 'interrupt_app_turn', return_value={'ok': True, 'notice': '本轮已停止'}) as stop:
            code, body = self.call(f'/api/sessions/{sid}/interrupt', {'turn_id': 'human-turn'})
        self.assertEqual(code, 200, body)
        stop.assert_called_once_with(sid, 'human-turn')
        self.assertIn('本轮已停止', body['notice'])
        self.assertIn('第 5 批主干部署的自动回调仍有效', body['notice'])
        self.assertTrue(worktree_handlers.has_active_deploy_callback(self.board, sid))

    def test_integrator_manual_deployment_and_interrupt_forwarding(self):
        integrator = worktree_integrator.ensure_repo_integrator(self.store, self.repo)
        sid = integrator['session_id']
        url = self.worktree_url(sid, 'integrator-deploy')
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=15)
        try:
            conn.request('GET', url)
            self.assertEqual(conn.getresponse().status, 404)
        finally:
            conn.close()
        with patch.object(Handler, 'current_principal',
                          return_value=SimpleNamespace(kind='share_guest', authenticated=True)):
            self.assertEqual(self.call(url, {})[0], 403)
        self.assertEqual(self.call(url, {'deploy_prompt': 'x' * (16 * 1024)})[0], 400)
        self.assertEqual(self.call(url + '?batch_id=x', {})[0], 400)
        with patch.object(worktree_handlers.WorktreeLaunch, 'run', autospec=True,
                          side_effect=lambda launch, handler: (201, {'threadId': self.session()})) as launch:
            code, response = self.call(url, {'deploy_prompt': '执行主干验证'})
            self.assertEqual((code, response['integrator_session_id']), (202, sid))
            self.dispatch_auto_merges()
            launch.assert_called_once()
            self.assertIn('执行主干验证', launch.call_args.args[0].payload['prompt'])
        batch = self.integrator_batch()
        child = batch['run_session_id']
        self.assertNotIn(child, self.sessions())
        self.assertEqual(self.sessions()[sid]['integrator']['active_batch']['batch_id'], batch['batch_id'])
        self.assertEqual(routes.serialize_session_by_id(self.board, sid)['title'], '集成与发布')

        def acknowledge_stop(handler, target):
            self.assertEqual(target, child)
            handler.send_json(202, {'ok': True, 'status': 'interrupting'})

        with patch.object(Handler, 'handle_interrupt', autospec=True, side_effect=acknowledge_stop) as stop:
            self.assertEqual(self.call(f'/api/sessions/{sid}/interrupt', {})[0], 202)
            stop.assert_called_once()
        self.assertIsNone(self.store.get_repo_lease(str(self.repo)))
        self.assertEqual(self.integrator_batch()['state'], 'blocked')
        code, transcript = self.call(f'/api/sessions/{sid}/messages')
        self.assertEqual(code, 200, transcript)
        self.assertEqual([item['event_state'] for item in transcript['messages']], ['running', 'blocked'])
        self.assertTrue(self.sessions()[sid]['unread'])
        self.assertEqual(self.call(f'/api/sessions/{sid}/read', {})[0], 200)
        self.assertFalse(self.sessions()[sid]['unread'])

    def recovery_integrator(self):
        # Keep requests queued deterministically; these tests never start a real host.
        self.enterContext(patch('tatai.core.dispatch.wake_worktree_waiters'))
        self.enterContext(patch('tatai.core.board.wake_worktree_waiters'))
        row = worktree_integrator.ensure_repo_integrator(self.store, self.repo)
        return row['session_id']

    def block_integrator(self, sid):
        row = worktree_integrator.integrator_row(self.board, sid)
        batch = {
            'batch_id': str(uuid.uuid4()), 'batch_seq': 1, 'batch_size': 0, 'kind': 'deploy',
            'state': 'blocked', 'target_branch': 'main',
            'target_commit': self.git(self.repo, 'rev-parse', 'HEAD').stdout.strip(),
            'run_session_id': None, 'launch_id': str(uuid.uuid4()), 'job_ids': [],
            'source_sessions': [], 'sources': [], 'message': '推送失败', 'error_detail': 'remote rejected',
            'queued_at': time.time(), 'started_at': None, 'completed_at': time.time(),
            'post_deploy_commit': None,
        }
        self.store.update_repo_integrator(str(self.repo), status='blocked',
                                         meta={**row['meta'], 'batches': [batch]})
        return batch

    def test_integrator_recovery_http_queue_cancel_and_dismiss(self):
        sid = self.recovery_integrator()
        batch = self.block_integrator(sid)
        url = self.worktree_url(sid, 'integrator-troubleshoot')
        self.assertEqual(self.call(url, {'batch_id': 'stale'})[0], 409)
        code, body = self.call(url, {'batch_id': batch['batch_id'], 'prompt': '检查推送权限',
                                     'model': 'model-test', 'effort': 'high'})
        self.assertEqual((code, body['integrator_action']), (202, 'troubleshoot'))
        manual = worktree_integrator.integrator_row(self.board, sid)['meta']['manual_request']
        self.assertEqual((manual['target_batch_id'], manual['prompt'], manual['model'], manual['effort']),
                         (batch['batch_id'], '检查推送权限', 'model-test', 'high'))
        for action in ('integrator-deploy', 'integrator-troubleshoot', 'integrator-dismiss-blocker'):
            self.assertEqual(self.call(self.worktree_url(sid, action), {})[0], 409, action)
        self.assertEqual(self.call(self.worktree_url(sid, 'integrator-cancel-queue'), {})[0], 200)
        self.assertIsNone(worktree_integrator.integrator_row(self.board, sid)['meta']['manual_request'])
        self.assertEqual(self.call(self.worktree_url(sid, 'integrator-cancel-queue'), {})[0], 409)
        self.assertEqual(self.call(self.worktree_url(sid, 'integrator-dismiss-blocker'),
                                   {'batch_id': batch['batch_id']})[0], 200)
        row = worktree_integrator.integrator_row(self.board, sid)
        self.assertEqual(row['status'], 'idle')
        self.assertTrue(row['meta']['batches'][0]['dismissed'])
        self.assertIsNone(self.sessions()[sid]['integrator']['blocked_batch'])
        missing = self.worktree_url(str(uuid.uuid4()), 'integrator-troubleshoot')
        self.assertEqual(self.call(missing, {})[0], 404)

    def test_integrator_deploy_skip_remote_sync_is_request_local_boolean(self):
        sid = self.recovery_integrator()
        url = self.worktree_url(sid, 'integrator-deploy')
        settings = self.call('/api/worktrees')[1]['settings']
        for invalid in ('true', 1, None, []):
            self.assertEqual(self.call(url, {'skip_remote_sync': invalid})[0], 400)
        self.assertEqual(self.call(url, {'skip_remote_sync': True})[0], 202)
        manual = worktree_integrator.integrator_row(self.board, sid)['meta']['manual_request']
        self.assertTrue(manual['skip_remote_sync'])
        self.assertEqual(self.call('/api/worktrees')[1]['settings'], settings)
        self.assertEqual(self.call(self.worktree_url(sid, 'integrator-cancel-queue'), {})[0], 200)
        self.assertEqual(self.call(url, {})[0], 202)
        self.assertFalse(worktree_integrator.integrator_row(self.board, sid)['meta']['manual_request']['skip_remote_sync'])

    def test_integrator_followup_http_routes_modes_and_conflicts(self):
        sid = self.recovery_integrator()
        url = f'/api/sessions/{sid}/followup'
        for invalid in ({'prompt': '检查', 'image_ids': ['image']}, {'prompt': '检查', 'mode': 'bad'}, {}):
            self.assertEqual(self.call(url, invalid)[0], 400)
        for mode, kind in (('followup', 'troubleshoot'), ('troubleshoot', 'troubleshoot'), ('deploy', 'deploy')):
            code, body = self.call(url, {'prompt': '检查主仓', 'mode': mode})
            self.assertEqual((code, body['integrator_action']), (202, kind))
            manual = worktree_integrator.integrator_row(self.board, sid)['meta']['manual_request']
            self.assertEqual((manual['kind'], manual['prompt']), (kind, '检查主仓'))
            self.assertEqual(self.call(url, {'prompt': '继续'})[0], 409)
            self.assertEqual(self.call(self.worktree_url(sid, 'integrator-cancel-queue'), {})[0], 200)
        self.store.update_repo_integrator(str(self.repo), active_batch_id='running-batch', status='deploying')
        for target in (url, *(self.worktree_url(sid, op) for op in (
                'integrator-deploy', 'integrator-troubleshoot', 'integrator-dismiss-blocker', 'integrator-cancel-queue'))):
            self.assertEqual(self.call(target, {'prompt': '继续'})[0], 409, target)

    def test_integrator_recovery_http_guest_query_origin_and_json_guards(self):
        sid = self.recovery_integrator()
        urls = [f'/api/sessions/{sid}/followup', *(self.worktree_url(sid, op) for op in (
            'integrator-deploy', 'integrator-troubleshoot', 'integrator-dismiss-blocker', 'integrator-cancel-queue'))]
        with patch.object(Handler, 'current_principal',
                          return_value=SimpleNamespace(kind='share_guest', authenticated=True)):
            for url in urls:
                self.assertEqual(self.call(url, {'prompt': '检查'})[0], 403, url)
        for url in urls:
            self.assertEqual(self.call(url + '?batch_id=x', {'prompt': '检查'})[0], 400, url)
            self.assertEqual(self.call(url, {'prompt': '检查'}, extra_headers={'Origin': 'https://evil.invalid'})[0], 403)
        url = urls[0]
        self.assertEqual(self.call(url, [1])[0], 400)
        from tatai.web.limits import MAX_PROMPT_BODY
        self.assertEqual(self.call(url, {'prompt': 'x' * MAX_PROMPT_BODY})[0], 400)
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=15)
        try:
            conn.request('POST', url, body=b'{invalid', headers={
                'Origin': f'http://127.0.0.1:{self.port}', 'Content-Type': 'application/json'})
            response = conn.getresponse()
            self.assertEqual(response.status, 400)
            response.read()
        finally:
            conn.close()

    def test_idle_gc_preserves_busy_dirty_external_and_follows_up_in_recreated_worktree(self):
        ready = self.session(status='completed')
        dirty = self.session(status='completed')
        active = self.session(status='running')
        queued = self.session(status='completed')
        rows = {}
        for sid in (ready, dirty, active, queued):
            row, path = self.create(sid)
            rows[sid] = path
            self.board.sessions[sid]['cwd'] = str(path)
            if sid == ready:
                (path / 'merged.txt').write_text('safe to reclaim')
                self.assertEqual(worktree.auto_merge_worktree(row, store=self.store)['state'], 'merged')
        (rows[dirty] / 'unsaved.txt').write_text('preserve this')
        self.board.pending_cli_followups[queued] = [{'provider': 'codex', 'request_id': 'queued-gc'}]
        external = self.root / 'external'
        self.git(self.repo, 'worktree', 'add', '-b', 'manual-gc', str(external))
        self.session(cwd=external)
        self.assertIsNone(worktree_handlers.dispatch_idle_worktree_gc(self.board))
        result = worktree_handlers.dispatch_idle_worktree_gc(self.board, force=True, idle_seconds=0)
        self.assertEqual(result['cleaned'], [ready])
        self.assertFalse(rows[ready].exists())
        self.assertTrue(all(path.exists() for sid, path in rows.items() if sid != ready))
        self.assertTrue(external.exists())
        self.assertEqual(self.sessions()[ready]['worktree']['gc']['reason'], 'idle_expired')

        with patch('tatai.core.dispatch.launch_codex_followup') as launch:
            code, response = self.call(f'/api/sessions/{ready}/followup', {'prompt': '继续验证'})
        self.assertEqual(code, 202, response)
        recreated = self.store.get_worktree(ready)
        recreated_path = Path(recreated['worktree_path'])
        self.assertEqual(recreated['status'], 'active')
        self.assertTrue(recreated['managed_by_tower'])
        self.assertNotEqual(recreated_path, rows[ready])
        self.assertNotEqual(recreated_path, self.repo)
        self.assertTrue(recreated_path.is_dir())
        self.assertEqual(launch.call_args.kwargs['cwd'], str(recreated_path))
        self.assertEqual(self.board.sessions[ready]['cwd'], str(recreated_path))
        self.board.followups[ready]['status'] = 'starting'
        self.assertNotIn(ready, {task['session_id'] for task in worktree_handlers.active_main_sessions(
            self.board, str(self.repo),
        )})

    def test_global_and_session_settings_api_and_creation_defaults(self):
        self.mock_codex()
        defaults = {
            'auto_merge_on_complete': True, 'auto_commit_main_after_deploy': True, 'enforce_isolated_writes': True,
            'sync_remote_before_deploy': True, 'auto_deploy_after_merge': True,
        }
        listing = self.call('/api/worktrees')[1]
        self.assertEqual(listing['settings'], defaults)
        self.assertTrue(listing['default_auto_deploy_after_merge'])
        self.assertTrue(listing['default_sync_remote_before_deploy'])
        preflight = self.call('/api/worktrees/preflight', {'cwd': str(self.repo)})[1]
        self.assertEqual(preflight['settings'], defaults)
        self.assertTrue(preflight['default_auto_merge_on_complete'])
        self.assertTrue(preflight['default_auto_deploy_after_merge'])
        self.assertTrue(preflight['default_auto_commit_main_after_deploy'])
        self.assertTrue(preflight['default_sync_remote_before_deploy'])
        for invalid in ({}, {'auto_merge_on_complete': None}, {'auto_merge_on_complete': 1},
                        {'auto_merge_on_complete': 'false'}, {'auto_commit_main_after_deploy': None},
                        {'auto_commit_main_after_deploy': 0}, {'auto_commit_main_after_deploy': 'false'},
                        {'auto_commit_main_after_deploy': False, 'unexpected': True},
                        {'enforce_isolated_writes': 'false'}, {'sync_remote_before_deploy': 0},
                        {'sync_remote_before_deploy': 'false'}, {'sync_remote_before_deploy': None},
                        {'auto_deploy_after_merge': 1}, {'auto_deploy_after_merge': None}):
            self.assertEqual(self.call('/api/worktrees/settings', invalid)[0], 400)
        self.assertEqual(self.call('/api/worktrees/settings', {'auto_merge_on_complete': False}),
                         (200, {'ok': True, 'settings': {**defaults, 'auto_merge_on_complete': False}}))
        updates = {'auto_commit_main_after_deploy': False, 'sync_remote_before_deploy': False,
                   'auto_deploy_after_merge': False}
        disabled = {**defaults, **updates, 'auto_merge_on_complete': False}
        self.assertEqual(self.call('/api/worktrees/settings', updates), (200, {'ok': True, 'settings': disabled}))
        listing = self.call('/api/worktrees')[1]
        self.assertEqual(listing['settings'], disabled)
        self.assertFalse(listing['default_auto_commit_main_after_deploy'])
        self.assertFalse(listing['default_auto_deploy_after_merge'])
        self.assertFalse(listing['default_sync_remote_before_deploy'])
        preflight = self.call('/api/worktrees/preflight', {'cwd': str(self.repo)})[1]
        self.assertEqual(preflight['settings'], disabled)
        self.assertFalse(preflight['default_auto_commit_main_after_deploy'])
        self.assertFalse(preflight['default_auto_merge_on_complete'])
        self.assertFalse(preflight['default_auto_deploy_after_merge'])
        self.assertFalse(preflight['default_sync_remote_before_deploy'])
        enabled = self.call('/api/worktrees/settings', {'sync_remote_before_deploy': True})[1]['settings']
        self.assertEqual(enabled, {**disabled, 'sync_remote_before_deploy': True})
        self.assertEqual(self.start_codex(worktree_mode='worktree', worktree_auto_merge=1)[0], 400)
        self.assertEqual(self.start_codex(worktree_mode='worktree', worktree_auto_deploy='off')[0], 400)
        code, created = self.start_codex(worktree_mode='worktree', worktree_auto_merge=None)
        self.assertEqual(code, 201, created)
        sid = created['threadId']
        state = self.call(self.worktree_url(sid, 'status'))[1]['worktree']
        self.assertFalse(state['auto_merge_on_complete'])
        self.assertFalse(state['auto_deploy_after_merge'])
        self.assertIsNone(state['auto_merge'])
        self.assertFalse(self.sessions()[sid]['worktree']['auto_merge_on_complete'])
        url = self.worktree_url(sid, 'settings')
        self.assertEqual(self.call(url, {'auto_merge_on_complete': 'true'})[0], 400)
        self.assertEqual(self.call(url, {'auto_deploy_after_merge': None})[0], 400)
        code, response = self.call(url, {'auto_deploy_after_merge': True})
        self.assertEqual(code, 200, response)
        self.assertTrue(response['worktree']['auto_deploy_after_merge'])
        self.assertFalse(response['worktree']['auto_merge_on_complete'])
        self.assertIs(self.sessions()[sid]['worktree']['meta']['auto_deploy_after_merge'], True)
        code, response = self.call(url, {'auto_merge_on_complete': True})
        self.assertEqual(code, 200, response)
        self.assertTrue(response['worktree']['auto_merge_on_complete'])
        self.assertTrue(self.call('/api/worktrees')[1]['worktrees'][0]['auto_merge_on_complete'])
        self.board.update_followup(sid, status='completed')
        self.assertEqual(self.call(self.worktree_url(sid, 'remove'), {})[0], 200)
        self.assertEqual(self.call(url, {'auto_merge_on_complete': False})[0], 400)

    def test_legacy_session_without_override_tracks_global_default_in_full_and_slim_reads(self):
        sid = self.session(status='completed')
        row, checkout = self.create(sid)
        self.board.sessions[sid]['cwd'] = str(checkout)
        meta = {key: value for key, value in row['meta'].items() if key != 'auto_deploy_after_merge'}
        self.store.update_worktree(sid, meta=meta)
        self.assertTrue(self.sessions()[sid]['worktree']['auto_deploy_after_merge'])
        for expected in (False, True):
            self.assertEqual(self.call('/api/worktrees/settings', {'auto_deploy_after_merge': expected})[0], 200)
            self.assertIs(self.sessions()[sid]['worktree']['auto_deploy_after_merge'], expected)
            status = self.call(self.worktree_url(sid, 'status'))[1]['worktree']
            self.assertIs(status['auto_deploy_after_merge'], expected)

    def test_share_guest_cannot_write_auto_commit_global_setting(self):
        sid = self.session()
        headers = {
            auth.HEADER_CONNECTOR_TOKEN: self.board.connector_token,
            auth.HEADER_REMOTE_PRINCIPAL: auth.SHARE_GUEST_PRINCIPAL_VALUE,
            auth.HEADER_SHARE_ID: 'A' * 22,
        }
        for mode in ('view', 'chat'):
            record = Mock(session_id=sid, mode=mode, tool_policy='readonly')
            share_store = Mock(get_active_by_id_str=Mock(return_value=record))
            with self.subTest(mode=mode), patch.object(self.board, 'share_store', return_value=share_store):
                status, response = self.call('/api/worktrees/settings', {'auto_commit_main_after_deploy': False},
                                             extra_headers=headers)
                self.assertEqual(status, 403, response)
                self.assertTrue(self.store.get_settings()['auto_commit_main_after_deploy'])

    def test_wait_promote_inherits_queued_choice_or_accepts_boolean_override(self):
        self.mock_codex()
        self.session()
        self.call('/api/worktrees/settings', {'auto_merge_on_complete': False, 'auto_deploy_after_merge': False})
        _, queued = self.start_codex(worktree_mode='wait_main')
        _, overridden = self.start_codex(worktree_mode='wait_main', worktree_auto_merge=False,
                                         worktree_auto_deploy=False)
        self.assertIs(queued['worktree_wait']['worktree_auto_merge'], False)
        self.assertIs(self.store.get_waiter(queued['session_id'])['payload']['request']['worktree_auto_merge'], False)
        self.assertIs(queued['worktree_wait']['worktree_auto_deploy'], False)
        self.assertIs(self.store.get_waiter(queued['session_id'])['payload']['request']['worktree_auto_deploy'], False)
        self.call('/api/worktrees/settings', {'auto_merge_on_complete': True, 'auto_deploy_after_merge': True})
        inherited_url = self.worktree_url(queued['session_id'], 'wait-promote')
        self.assertEqual(self.call(inherited_url, {'worktree_auto_merge': 'false'})[0], 400)
        self.assertEqual(self.call(inherited_url, {'worktree_auto_deploy': 'false'})[0], 400)
        for url, payload, enabled in (
            (inherited_url, {}, False),
            (self.worktree_url(overridden['session_id'], 'wait-promote'),
             {'worktree_auto_merge': True, 'worktree_auto_deploy': True}, True),
        ):
            code, body = self.call(url, payload)
            self.assertEqual(code, 200, body)
            self.assertIs(self.sessions()[body['session_id']]['worktree']['auto_merge_on_complete'], enabled)
            self.assertIs(self.sessions()[body['session_id']]['worktree']['auto_deploy_after_merge'], enabled)

    def test_auto_merge_dispatches_once_per_clean_turn_and_keeps_followup_checkout(self):
        self.mock_codex()
        _, created = self.start_codex(worktree_mode='worktree', worktree_auto_deploy=False)
        sid = created['threadId']
        record = self.sessions()[sid]['worktree']
        checkout = Path(record['worktree_path'])
        self.assertTrue(record['auto_merge_on_complete'])
        with patch.object(worktree, 'auto_merge_worktree', wraps=worktree.auto_merge_worktree) as merge:
            (checkout / 'example.txt').write_text('first turn\n')
            self.model_reply(sid)
            with patch('tatai.core.board.wake_worktree_waiters'):
                self.board.update_followup(sid, status='completed')
            self.dispatch_auto_merges()
            self.dispatch_auto_merges()
            self.assertEqual(merge.call_count, 1)
            self.assertEqual((self.repo / 'example.txt').read_text(), 'first turn\n')
            self.assertEqual(self.sessions()[sid]['worktree']['status'], 'active')

            def start_followup(board, continuation_sid, **kwargs):
                self.assertEqual(continuation_sid, sid)
                self.assertEqual(kwargs['cwd'], str(checkout))
                board.followups[sid] = {'status': 'completed'}

            with patch('tatai.core.dispatch.launch_codex_followup', side_effect=start_followup):
                launch_cli_followup_spec(self.board, sid, {
                    'provider': 'codex', 'request_id': 'next-turn', 'prompt': 'second turn',
                })
            (checkout / 'example.txt').write_text('second turn\n')
            self.model_reply(sid)
            self.dispatch_auto_merges()
            self.assertEqual(merge.call_count, 2)
            self.assertEqual((self.repo / 'example.txt').read_text(), 'second turn\n')
            self.assertEqual(self.sessions()[sid]['worktree']['auto_merge']['state'], 'merged')

    def test_scheduled_launch_forwards_auto_deploy_override(self):
        engine = schedule_engine.ScheduleEngine(self.board, session_launcher=lambda _board: SimpleNamespace())
        launch = Mock(reservation_id='scheduled-checkout')
        launch.run.return_value = 201, {'threadId': 'scheduled-session'}
        entry = SimpleNamespace(job={'id': 'scheduled-job', 'name': '定时修改'})
        with patch.object(schedule_engine, 'WorktreeLaunch', return_value=launch) as factory, \
                patch.object(schedule_engine.turn_triggers, 'record_turn_trigger'), \
                patch.object(schedule_engine.hook_protocol, 'register_dispatch_intent'), \
                patch.object(engine, '_metadata'), patch.object(engine, '_attach_new_turn') as attach:
            engine._launch_session(entry, {
                'host': 'codex', 'cwd': str(self.repo), 'worktree_mode': 'worktree', 'worktree_auto_deploy': False,
            }, '定时修改', time.monotonic() + 5, {}, '定时修改')
        self.assertIs(factory.call_args.args[1]['worktree_auto_deploy'], False)
        attach.assert_called_once_with(entry, 'scheduled-session')

    def test_auto_deploy_requires_a_normal_handoff_and_accepts_an_undeployed_target(self):
        options = (
            ('hold', '调整筛选', False, True, None),
            ('merge', '调整筛选', False, True, None),
            ('tag', '调整筛选', False, True, 'agent_handoff'),
            ('no-changes', '为什么这么设计', False, False, None),
            ('no-changes-tag', '为什么这么设计', False, False, 'agent_handoff'),
            ('declined', '调整筛选，本轮不要部署', False, True, None),
            ('internal', '内部任务', True, True, None),
        )
        for name, prompt, internal, changed, source in options:
            with self.subTest(name=name):
                sid = self.session(status='completed')
                row, checkout = self.create(sid)
                self.board.sessions[sid]['cwd'] = str(checkout)
                self.board.followups[sid] = {'status': 'completed', 'original_prompt': prompt}
                armed = worktree_handlers.arm_worktree_auto_merge(
                    self.board, sid, record=row, prompt=prompt, internal=internal, request_id=name,
                )
                self.assertIs(armed['meta']['auto_deploy_armed'], not internal)
                if changed:
                    (checkout / f'{name}.txt').write_text(prompt)
                if name in {'tag', 'no-changes-tag', 'internal'}:
                    self.model_reply(sid, DEPLOY_REPLY)
                elif name in {'merge', 'declined'}:
                    self.model_reply(sid)
                with patch.object(worktree_integrator, 'dispatch_deployments') as deploy:
                    self.dispatch_auto_merges()
                    self.dispatch_auto_merges()
                meta = self.store.get_worktree(sid)['meta']
                job = self.store.get_latest_integration_job(sid)
                self.assertIs(meta['auto_merge']['state'] == 'merged', name in {'merge', 'tag', 'declined'})
                self.assertIs(job['deploy_requested'], source is not None)
                if source is None:
                    self.assertFalse(meta.get('deploy_handoff'))
                    if not changed:
                        self.assertEqual(job['meta']['reason'], 'no_changes')
                        self.assertFalse((meta.get('deferred_deploy') or {}).get('requested'))
                else:
                    handoff = meta['deploy_handoff']
                    self.assertEqual(handoff['state'], 'queued')
                    self.assertEqual(handoff['request']['source'], source)
                    self.assertIs(handoff['request']['authorized_by_setting'], True)
                    self.assertEqual(handoff['merged_commit'], job['merged_commit'])
                    self.assertEqual(handoff['integration_job_id'], job['job_id'])
                    if changed:
                        self.assertTrue(any(call.kwargs.get('roots') == {str(self.repo)} for call in deploy.call_args_list))
                    else:
                        self.assertTrue(job['message'])
                        self.assertTrue(any(any(
                            record['session_id'] == sid and record['meta'].get('deploy_handoff') == handoff
                            for record in call.args[1]
                        ) for call in deploy.call_args_list))
                    # Leave later subtests free to claim the same repository's merge lease.
                    self.store.update_integration_job(job['job_id'], state='deployed')
                    self.store.update_worktree_meta(sid, {
                        'deploy_handoff': {**handoff, 'state': 'settled'},
                        'deferred_deploy': {**meta['deferred_deploy'], 'requested': False},
                    })

    def test_preview_turns_hold_accumulated_changes_until_the_model_delivers(self):
        for release in (False, True):
            with self.subTest(release=release), patch.object(worktree_integrator, 'dispatch_deployments'):
                sid = self.session(status='completed')
                row, checkout = self.create(sid)
                self.board.sessions[sid]['cwd'] = str(checkout)
                feature = f'preview-{release}.txt'
                main_head = self.git(self.repo, 'rev-parse', 'HEAD').stdout.strip()
                (checkout / feature).write_text('first change\n')
                self.commit(checkout, 'keep the first edit isolated')
                with patch.object(worktree, 'auto_merge_worktree', wraps=worktree.auto_merge_worktree) as merge, \
                        patch('tatai.core.dispatch.dispatch_worktree_conflict_followup') as repair:
                    for turn, prompt in enumerate(('先留在隔离分支', '只看 Demo', '改代码做一个预览')):
                        worktree_handlers.arm_worktree_auto_merge(self.board, sid, prompt=prompt, request_id=f'demo-{turn}')
                        if turn == 2:
                            (checkout / feature).write_text('preview revision\n')
                        self.model_reply(sid, '预览完成，等你确认。')
                        self.dispatch_auto_merges()
                        job = self.store.get_latest_integration_job(sid)
                        self.assertEqual((job['state'], job['meta']['reason']), ('skipped', 'model_held'))
                        self.assertFalse(job['deploy_requested'])
                        self.assertIsNone(self.store.get_repo_lease(self.repo))
                        self.assertEqual(self.git(self.repo, 'rev-parse', 'HEAD').stdout.strip(), main_head)
                    merge.assert_not_called()
                    repair.assert_not_called()

                    worktree_handlers.arm_worktree_auto_merge(self.board, sid, request_id='deliver')
                    self.model_reply(sid, DEPLOY_REPLY if release else MERGE_REPLY)
                    self.dispatch_auto_merges()
                    merge.assert_called_once()
                job = self.store.get_latest_integration_job(sid)
                self.assertEqual((job['state'], job['deploy_requested']), ('merged', release))
                self.assertEqual((self.repo / feature).read_text(), 'preview revision\n')
                meta = self.store.get_worktree(row['session_id'])['meta']
                self.assertEqual(bool(meta.get('deploy_handoff')), release)

    def test_deployment_declined_next_turn_holds_the_unmerged_preview(self):
        sid = self.session()
        _, checkout = self.create(sid)
        self.board.sessions[sid]['cwd'] = str(checkout)
        (checkout / 'preview.txt').write_text('待确认的预览\n')
        self.commit(checkout, 'preview only')
        first = worktree_handlers.arm_worktree_auto_merge(
            self.board, sid, prompt='请部署到生产', request_id='deploy-first',
        )['meta']['deferred_deploy']
        self.assertTrue(first['requested'])
        self.assertEqual(first['source'], 'user_prompt')
        self.assertFalse(first.get('merged_commit'))
        head = self.git(self.repo, 'rev-parse', 'HEAD').stdout.strip()

        second = worktree_handlers.arm_worktree_auto_merge(
            self.board, sid, prompt='先别部署，先给我改个 demo 预览', request_id='preview-second',
        )['meta']
        self.assertEqual(second['deferred_deploy']['handoff_turn_at'], first['turn_at'])
        self.assertEqual(second['deferred_deploy']['turn_at'], second['auto_merge_armed_at'])
        self.assertFalse(second['deferred_deploy']['requested'])
        self.model_reply(sid, '预览已经准备好，等你确认。')
        self.board.sessions[sid]['status'] = 'completed'
        with patch.object(worktree, 'auto_merge_worktree') as merge, \
                patch.object(worktree_handlers, '_queue_deploy_handoff', wraps=worktree_handlers._queue_deploy_handoff) as queue:
            self.dispatch_auto_merges()
        merge.assert_not_called()
        self.assertFalse(any(call.kwargs.get('integration_job_id') for call in queue.call_args_list))
        job = self.store.get_latest_integration_job(sid)
        self.assertEqual((job['state'], job['meta']['reason'], job['deploy_requested']),
                         ('skipped', 'model_held', False))
        meta = self.store.get_worktree(sid)['meta']
        self.assertFalse(meta['deferred_deploy']['requested'])
        self.assertFalse(meta.get('deploy_handoff'))
        self.assertEqual(self.git(self.repo, 'rev-parse', 'HEAD').stdout.strip(), head)

    def test_delivery_tags_obey_the_session_switches(self):
        cases = (
            ('merge-off', MERGE_REPLY, False, False, None),
            ('both-off', DEPLOY_REPLY, False, False, 'auto_deploy_disabled'),
            ('deploy-off', DEPLOY_REPLY, True, True, 'auto_deploy_disabled'),
            ('deploy-closed-mid-turn', DEPLOY_REPLY, True, False, 'auto_deploy_disabled'),
        )
        for name, reply, allow_merge, initially_off, warning in cases:
            with self.subTest(name=name):
                sid = self.session(status='completed')
                _, checkout = self.create(sid, auto_merge_on_complete=allow_merge,
                                          auto_deploy_after_merge=not initially_off)
                self.board.sessions[sid]['cwd'] = str(checkout)
                (checkout / name).touch()
                worktree_handlers.arm_worktree_auto_merge(self.board, sid)
                if name == 'deploy-closed-mid-turn':
                    code, _ = self.call(self.worktree_url(sid, 'settings'), {'auto_deploy_after_merge': False})
                    self.assertEqual(code, 200)
                self.model_reply(sid, reply)
                self.dispatch_auto_merges()
                meta = self.store.get_worktree(sid)['meta']
                self.assertEqual((self.repo / name).exists(), allow_merge)
                self.assertFalse(meta.get('deploy_handoff'))
                self.assertEqual((meta.get('deploy_handoff_warning') or {}).get('reason'), warning)
                if allow_merge:
                    job = self.store.get_latest_integration_job(sid)
                    self.assertEqual(job['meta']['delivery_action'], 'merge')

    def test_invalid_delivery_replies_hold_and_report_one_warning(self):
        for reply, reason in (
            (DEPLOY_REPLY + '\n<tower-merge-to-main />', 'conflicting_tags'),
            ('已完成。\n<tower-merge-to-main>合回', 'invalid_tag'),
        ):
            with self.subTest(reason=reason):
                sid = self.session(status='completed')
                _, checkout = self.create(sid)
                self.board.sessions[sid]['cwd'] = str(checkout)
                (checkout / reason).touch()
                worktree_handlers.arm_worktree_auto_merge(self.board, sid)
                self.model_reply(sid, reply)
                self.dispatch_auto_merges()
                saved = self.store.get_worktree(sid)['meta']['deploy_handoff_warning']
                self.dispatch_auto_merges()
                current = self.store.get_worktree(sid)['meta']
                self.assertEqual(current['deploy_handoff_warning'], saved)
                self.assertEqual(saved['reason'], reason)
                self.assertEqual(current['auto_merge']['reason'], 'model_held')
                self.assertFalse(current.get('deploy_handoff'))
                self.assertFalse((self.repo / reason).exists())

    def test_switching_off_revokes_queued_setting_authority_but_preserves_explicit_deploy(self):
        for explicit in (False, True):
            with self.subTest(explicit=explicit), patch.object(worktree_integrator, 'dispatch_deployments'):
                busy = self.session()
                sid = self.session(status='completed')
                row, checkout = self.create(sid)
                self.board.sessions[sid]['cwd'] = str(checkout)
                (checkout / f'change-{explicit}.txt').write_text('change')
                worktree_handlers.arm_worktree_auto_merge(
                    self.board, sid, record=row,
                    prompt='调整筛选并部署到生产' if explicit else '调整筛选',
                )
                self.model_reply(sid, DEPLOY_REPLY)
                self.dispatch_auto_merges()
                job = self.store.get_latest_integration_job(sid)
                self.assertEqual(job['state'], 'queued')
                self.assertTrue(job['deploy_requested'])
                code, response = self.call(self.worktree_url(sid, 'settings'), {'auto_deploy_after_merge': False})
                self.assertEqual(code, 200, response)
                self.assertIs(response['worktree']['deferred_deploy']['requested'], explicit)
                self.assertIs(self.store.get_integration_job(job['job_id'])['deploy_requested'], explicit)
                self.board.sessions[busy]['status'] = 'completed'
                self.dispatch_auto_merges()
                current = self.store.get_worktree(sid)['meta']
                self.assertEqual(current['auto_merge']['state'], 'merged')
                if explicit:
                    self.assertEqual(current['deploy_handoff']['request']['source'], 'user_prompt')
                else:
                    self.assertFalse(current.get('deploy_handoff'))
                    self.assertFalse(current['deferred_deploy']['requested'])

    def test_switching_off_preserves_pending_manual_handoff(self):
        sid = self.session(status='completed')
        row, checkout = self.create(sid)
        self.board.sessions[sid]['cwd'] = str(checkout)
        armed = worktree_handlers.arm_worktree_auto_merge(self.board, sid, record=row, prompt='调整筛选')
        intent = worktree_handlers._deploy_intent(
            row, 'manual_merge_deploy', turn_at=armed['meta']['auto_merge_armed_at'],
        )
        current = self.store.update_worktree_meta(sid, {'deferred_deploy': intent})
        job = worktree_handlers._create_turn_integration(self.store, current)
        code, body = self.call(self.worktree_url(sid, 'settings'), {'auto_deploy_after_merge': False})
        self.assertEqual(code, 200, body)
        self.assertTrue(body['worktree']['deferred_deploy']['requested'])
        self.assertTrue(self.store.get_integration_job(job['job_id'])['deploy_requested'])

    def test_switching_off_while_merge_worker_is_in_flight_revokes_claimed_request(self):
        sid = self.session(status='completed')
        row, checkout = self.create(sid)
        self.board.sessions[sid]['cwd'] = str(checkout)
        (checkout / 'in-flight.txt').write_text('change')
        worktree_handlers.arm_worktree_auto_merge(self.board, sid, record=row, prompt='调整筛选')
        self.model_reply(sid, DEPLOY_REPLY)
        real_merge = worktree.auto_merge_worktree

        def disable_before_git(*args, **kwargs):
            job = self.store.get_latest_integration_job(sid)
            self.assertEqual((job['state'], job['deploy_requested']), ('merging', True))
            response = self.call(self.worktree_url(sid, 'settings'), {'auto_deploy_after_merge': False})
            self.assertEqual(response[0], 200, response)
            return real_merge(*args, **kwargs)

        with patch.object(worktree, 'auto_merge_worktree', side_effect=disable_before_git) as merge, \
                patch.object(worktree_integrator, 'dispatch_deployments'):
            self.dispatch_auto_merges()
        merge.assert_called_once()
        job = self.store.get_latest_integration_job(sid)
        self.assertEqual((job['state'], job['deploy_requested']), ('merged', False))
        self.assertFalse(self.store.get_worktree(sid)['meta'].get('deploy_handoff'))

    def test_auto_merge_blocks_unclean_singles_and_disabled_sessions(self):
        configurations = [
            ('failed', {}, {}, True), ('stopped', {}, {}, True),
            ('completed', {}, {'status': 'failed'}, True), ('completed', {}, {'status': 'stopped'}, True),
            ('completed', {}, {'status': 'needs_approval'}, True),
            ('completed', {}, {'status': 'completed', 'confirmation_pending': True}, True),
            ('completed', {}, {'status': 'completed', 'confirmation_stage': 'restating'}, True),
            ('completed', {'last_event': 'turn_aborted'}, {}, True),
            ('completed', {'last_error': 'launch failed'}, {}, True),
            ('completed', {'needs_input': True}, {}, True),
            ('completed', {}, {'bridge': Mock(pending_questions=Mock(return_value=[{'id': 'question'}]))}, True),
            ('completed', {'is_team_worker': True}, {}, True),
            ('completed', {}, {}, False),
        ]
        for status, extra, followup, enabled in configurations:
            sid = self.session(status=status, provider='codex')
            row, path = self.create(sid, auto_merge_on_complete=enabled)
            (path / 'pending.txt').write_text('pending\n')
            self.board.sessions[sid].update(cwd=str(path), **extra)
            self.board.followups[sid] = followup
            worktree_handlers.arm_worktree_auto_merge(self.board, sid, record=row)
        queued_sid = self.session(status='completed')
        row, _ = self.create(queued_sid)
        worktree_handlers.arm_worktree_auto_merge(self.board, queued_sid, record=row)
        self.board.pending_cli_followups[queued_sid] = [{'request_id': 'queued'}]
        with patch.object(worktree, 'auto_merge_worktree') as merge:
            self.dispatch_auto_merges()
            merge.assert_not_called()

    def test_auto_merge_dispatch_is_nonblocking_and_does_not_reenter(self):
        sid = self.session(status='completed')
        row, checkout = self.create(sid, auto_deploy_after_merge=False)
        (checkout / 'edited.txt').touch()
        worktree_handlers.arm_worktree_auto_merge(self.board, sid, record=row)
        self.model_reply(sid)
        started, release = threading.Event(), threading.Event()
        worker = []

        def merge(record, **kwargs):
            worker.append(threading.current_thread())
            with self.board.lock:
                started.set()
            if release.wait(5):
                return real_merge(record, **kwargs)

        real_merge = worktree.auto_merge_worktree
        with patch.object(worktree, 'auto_merge_worktree', side_effect=merge) as merge_call, \
                patch.object(self.board.questions, 'get', return_value={'pending': []}):
            try:
                worktree_handlers.dispatch_ready_worktree_auto_merges(self.board)
                self.assertTrue(started.wait(2))
                self.assertEqual(self.store.get_worktree(sid)['meta']['auto_merge']['state'], 'merging')
                worktree_handlers.dispatch_ready_worktree_auto_merges(self.board)
                merge_call.assert_called_once()
            finally:
                release.set()
                if worker:
                    worker[0].join(5)
            self.assertEqual(self.store.get_worktree(sid)['meta']['auto_merge']['state'], 'merged')

    def test_auto_merge_observes_team_running_and_requires_clean_team_outcome(self):
        self.mock_codex()
        for idx, status in enumerate(('completed', 'paused_checkpoint', 'failed', 'stopped', 'fuse_warning', 'idle')):
            with self.subTest(status=status):
                sid = self.session()
                row, path = self.create(sid, auto_deploy_after_merge=False)
                self.board.sessions[sid]['cwd'] = str(path)
                teams.enable_team_session(sid, {'id': 'test-auto-merge', 'roles': [{'id': 'lead', 'host': 'codex'}]})
                teams.update_team_state(sid, status='running')
                self.dispatch_auto_merges()
                (path / f'team-{idx}.txt').write_text('team edit\n')
                self.board.sessions[sid]['status'] = 'completed'
                teams.update_team_state(sid, status=status)
                self.model_reply(sid)
                self.dispatch_auto_merges()
                auto = self.store.get_worktree(row['session_id'])['meta'].get('auto_merge')
                expected = 'merged' if status in {'completed', 'fuse_warning'} else 'blocked' if status != 'idle' else None
                self.assertEqual(auto and auto['state'], expected)
                self.assertEqual((self.repo / f'team-{idx}.txt').exists(), status in {'completed', 'fuse_warning'})

    def test_team_orchestrator_triggers_on_clean_finish_and_preserves_fuse_warning(self):
        for warned in (False, True):
            with self.subTest(fuse_warning=warned):
                sid = self.session(status='completed')
                row, path = self.create(sid, auto_deploy_after_merge=False)
                self.board.sessions[sid].update(cwd=str(path), is_team_root=True)
                teams.enable_team_session(sid, {'id': 'test-auto-merge', 'roles': [{'id': 'lead', 'host': 'codex'}]})
                entry = f'team-result-{warned}.txt'
                checked = threading.Event()

                def flow(*args, **kwargs):
                    (path / entry).write_text('team result\n')
                    self.model_reply(sid)
                    if warned:
                        teams.update_team_state(sid, final_gate_state={'gate_verdict': 'FUSE_WARNING'})
                    return 'completed'

                real_dispatch = worktree_handlers.dispatch_ready_worktree_auto_merges

                def check_on_finish(board):
                    real_dispatch(board)
                    checked.set()

                with patch.object(team_orchestrator, '_run_dynamic_flow', side_effect=flow), \
                        patch.object(team_orchestrator, '_notify_completed_turn_archive'), \
                        patch.object(team_orchestrator, '_dispatch_next_team_followup'), \
                        patch.object(worktree_handlers, 'dispatch_ready_worktree_auto_merges', side_effect=check_on_finish):
                    team_orchestrator.start_team_turn(self.board, sid, prompt='apply team edits')
                    if warned:
                        for thread in threading.enumerate():
                            if thread.name == f'team-orch-{sid[:8]}':
                                thread.join(5)
                        self.assertFalse(checked.is_set())
                    else:
                        self.assertTrue(checked.wait(5))
                    self.dispatch_auto_merges()
                state = teams.get_team_session(sid)['state']
                self.assertEqual(state['status'], 'idle')
                self.assertEqual(state['last_turn_outcome'], 'fuse_warning' if warned else 'completed')
                auto = self.store.get_worktree(row['session_id'])['meta'].get('auto_merge')
                self.assertEqual(auto and auto['state'], 'merged')
                self.assertTrue((self.repo / entry).exists())

    def test_auto_merge_historical_completion_does_not_rearm_after_restart(self):
        self.mock_codex()
        _, created = self.start_codex(worktree_mode='worktree')
        sid = created['threadId']
        record = self.sessions()[sid]['worktree']
        (Path(record['worktree_path']) / 'pending.txt').write_text('older edits\n')
        old_completion = time.time()
        self.board.sessions[sid].update(status='completed', completed_at=old_completion, updated_at=old_completion)
        self.board.save_observed_sessions()
        self.board.save_created_threads()
        # The next launch was armed, but startup lost it before the host received the turn.
        worktree_handlers.arm_worktree_auto_merge(self.board, sid)
        restored = Board(('127.0.0.1', 0), Handler)
        self.addCleanup(restored.server_close)
        self.assertEqual(restored.sessions[sid]['status'], 'completed')
        with patch.object(worktree, 'auto_merge_worktree') as merge:
            self.dispatch_auto_merges(restored)
            merge.assert_not_called()
        self.assertFalse((self.repo / 'pending.txt').exists())
        self.assertFalse(self.store.get_worktree(record['session_id'])['meta']['auto_merge_armed'])

    def test_restart_resumes_the_armed_turn_and_clears_it_after_merging(self):
        self.mock_codex()
        _, created = self.start_codex(worktree_mode='worktree', worktree_auto_deploy=False)
        sid = created['threadId']
        record = worktree_handlers.bound_worktree(self.board, sid)
        checkout = Path(record['worktree_path'])
        (checkout / 'pending.txt').write_text('armed edits\n')
        self.assertTrue(record['meta']['auto_merge_armed'])
        self.model_reply(sid)
        completed_at = time.time()
        self.board.sessions[sid].update(status='completed', completed_at=completed_at, updated_at=completed_at)
        self.board.save_observed_sessions()
        self.board.save_created_threads()
        restored = Board(('127.0.0.1', 0), Handler)
        self.addCleanup(restored.server_close)
        self.dispatch_auto_merges(restored)
        self.dispatch_auto_merges(restored)
        meta = self.store.get_worktree(record['session_id'])['meta']
        self.assertEqual(meta['auto_merge']['state'], 'merged')
        self.assertFalse(meta['auto_merge_armed'])
        self.assertEqual((self.repo / 'pending.txt').read_text(), 'armed edits\n')

    def test_restart_does_not_merge_a_failed_followup_marked_completed_by_host(self):
        sid = self.session(status='completed')
        row, path = self.create(sid)
        self.board.sessions[sid]['cwd'] = str(path)
        (path / 'failed-edit.txt').write_text('unverified change\n')
        worktree_handlers.arm_worktree_auto_merge(
            self.board, sid, record=row, prompt='部署到线上', request_id='failed-worktree-turn',
        )
        self.board.sessions[sid]['updated_at'] = time.time()
        self.board.save_created_threads()
        with patch('followup_outbox.request_status', return_value={'status': 'failed'}) as receipt:
            restored = Board(('127.0.0.1', 0), Handler)
        self.addCleanup(restored.server_close)
        receipt.assert_called_with(sid, 'failed-worktree-turn')
        self.dispatch_auto_merges(restored)
        meta = self.store.get_worktree(row['session_id'])['meta']
        self.assertFalse(meta['auto_merge_armed'])
        self.assertFalse(meta['deferred_deploy']['requested'])
        self.assertFalse((self.repo / 'failed-edit.txt').exists())

    def test_busy_and_dirty_main_wait_without_spending_retries_then_resume(self):
        sid = self.session(status='completed')
        row, checkout = self.create(sid, auto_deploy_after_merge=False)
        self.board.sessions[sid]['cwd'] = str(checkout)
        (checkout / 'queued-edit.txt').write_text('will be merged\n')
        main_sid = self.session(cwd=str(self.repo))
        record_id = row['session_id']
        worktree_handlers.arm_worktree_auto_merge(self.board, sid, record=row)
        self.model_reply(sid)
        self.dispatch_auto_merges()
        busy = self.store.get_worktree(record_id)['meta']['auto_merge']
        self.assertEqual((busy['state'], busy['blocker'], busy['retry_count']), ('queued', 'main_checkout_busy', 0))
        for _ in range(6):
            self.dispatch_auto_merges()
        self.assertEqual(self.store.get_worktree(record_id)['meta']['auto_merge'], busy)

        self.board.sessions[main_sid]['status'] = 'completed'
        dirt = self.repo / 'uncommitted.txt'
        dirt.write_text('preserve me\n')
        self.dispatch_auto_merges()
        dirty = self.store.get_worktree(record_id)['meta']['auto_merge']
        self.assertEqual((dirty['state'], dirty['blocker'], dirty['retry_count']), ('queued', 'main_repo_dirty', 0))
        job = self.store.get_latest_integration_job(record_id)
        self.assertEqual((job['meta']['dirty_files'], job['meta']['dirty_count']), (['uncommitted.txt'], 1))
        self.assertGreater(job['blocked_at'], 0)
        self.assertIsNone(self.store.get_repo_lease(self.repo))
        with patch.object(worktree, 'dirty_files', wraps=worktree.dirty_files) as probe:
            for _ in range(6):
                self.dispatch_auto_merges()
            self.assertEqual(probe.call_count, 1)
        self.assertEqual(self.store.get_worktree(record_id)['meta']['auto_merge'], dirty)
        self.assertFalse((self.repo / 'queued-edit.txt').exists())
        dirt.unlink()
        _, _, probes = worktree_handlers._auto_merge_turns(self.board)
        probes.clear()
        self.dispatch_auto_merges()
        meta = self.store.get_worktree(record_id)['meta']
        self.assertEqual(meta['auto_merge']['state'], 'merged')
        self.assertFalse(meta['auto_merge_armed'])
        self.assertEqual((self.repo / 'queued-edit.txt').read_text(), 'will be merged\n')

    def test_empty_turns_skip_merge_while_main_is_busy_or_dirty_and_do_not_delay_other_deployments(self):
        def completed_turn(prompt=None):
            sid = self.session(status='completed')
            row, checkout = self.create(sid)
            self.board.sessions[sid]['cwd'] = str(checkout)
            return worktree_handlers.arm_worktree_auto_merge(self.board, sid, record=row, prompt=prompt)

        def assert_skipped(row, job_id=None):
            record_id = row['session_id']
            job, = self.store.list_integration_jobs(worktree_session_id=record_id)
            self.assertEqual((job['state'], job['meta']['reason'], job['blocker']), ('skipped', 'no_changes', None))
            self.assertEqual((job['head_commit'], job['merged_commit']), (row['base_commit'], row['base_commit']))
            self.assertGreater(job['completed_at'], 0)
            if job_id:
                self.assertEqual(job['job_id'], job_id)
                self.assertTrue(job['meta']['retained'])
            meta = self.store.get_worktree(record_id)['meta']
            self.assertFalse(meta['auto_merge_armed'])
            self.assertEqual((meta['merged_target'], meta['merged_head'], meta['merged_commit']),
                             ('main', row['base_commit'], row['base_commit']))
            return job

        peer = self.session()
        busy = completed_turn()
        deploy = completed_turn('请再次部署到生产')
        deploy_sid = self.session(status='completed')
        with patch.object(worktree_handlers.WorktreeLaunch, 'run', return_value=(201, {'threadId': deploy_sid})) as launch, \
                patch.object(worktree, 'auto_merge_worktree', wraps=worktree.auto_merge_worktree) as merge:
            self.dispatch_auto_merges()
            assert_skipped(busy)
            deploy_job = assert_skipped(deploy)
            self.assertTrue(deploy_job['deploy_requested'])
            self.assertEqual(self.store.get_worktree(deploy['session_id'])['meta']['deploy_handoff']['state'], 'queued')
            launch.assert_not_called()

            self.board.sessions[peer]['status'] = 'completed'
            main_dirt = self.repo / 'main-edit.txt'
            main_dirt.write_text('keep this\n')
            dirty = completed_turn()
            sid = dirty['session_id']
            pending = self.store.create_integration_job(
                'pending-empty-turn', repo_root=self.repo, worktree_session_id=sid, bound_session_id=sid,
                turn_key=worktree_handlers._integration_turn_key(dirty), branch_name=dirty['branch_name'],
                target_branch='main', state='pending', meta={'retained': True},
            )
            self.dispatch_auto_merges()
            assert_skipped(dirty, pending['job_id'])
            self.assertEqual(self.store.count_integration_jobs(repo_root=self.repo, state='queued'), 0)
            self.assertEqual(main_dirt.read_text(), 'keep this\n')
            launch.assert_not_called()
            merge.assert_not_called()

            main_dirt.unlink()
            self.dispatch_auto_merges()
            launch.assert_called_once()
            self.assertEqual(self.integrator_batch()['job_ids'], [deploy_job['job_id']])

    def test_first_prompt_deploys_after_merge_and_fresh_followup_redeploys_same_head(self):
        launched, _ = self.mock_codex()
        self.store.set_settings({'auto_commit_main_after_deploy': False})
        with patch.object(codex, 'codex_project_for', return_value=self.project_id):
            code, body = self.start_codex(worktree_mode='worktree', prompt='修复登录并部署到生产环境')
            self.assertEqual(code, 201, body)
            sid = body['threadId']
            record = worktree_handlers.bound_worktree(self.board, sid)
            checkout = Path(record['worktree_path'])
            self.assertEqual(record['meta']['deferred_deploy']['source'], 'user_prompt')
            (checkout / 'deploy.txt').write_text('feature\n')
            parent_sid = self.session(status='completed')
            _, parent_checkout = self.create(parent_sid)
            self.board.sessions[parent_sid].update(cwd=str(parent_checkout), title='前一轮发布')
            busy_sid = self.session()
            self.store.update_worktree_meta(parent_sid, {'deploy_session_ids': [{'session_id': busy_sid}]})
            self.board.sessions[sid]['status'] = 'completed'
            self.board.followups[sid]['status'] = 'completed'
            self.dispatch_auto_merges()
            sessions = self.sessions()
            busy = sessions[sid]['worktree']['auto_merge']
            self.assertEqual((busy['state'], busy['blocker']), ('queued', 'main_checkout_busy'))
            self.assertEqual(busy['busy_sessions'], [
                {'session_id': parent_sid, 'title': '前一轮发布', 'status': 'running'},
            ])
            self.assertIn('前一轮发布', busy['message'])
            self.assertNotIn(busy_sid, sessions)
            self.assertFalse((self.repo / 'deploy.txt').exists())
            self.board.sessions[busy_sid]['status'] = 'completed'
            self.dispatch_auto_merges()
            initial = self.store.get_worktree(record['session_id'])['meta']['deploy_handoff']
            self.assertEqual(initial['state'], 'started')
            self.assertEqual(launched, [str(checkout), str(self.repo)])
            deploy_sid = self.integrator_batch()['run_session_id']
            self.assertNotIn(deploy_sid, self.sessions())
            self.board.sessions[deploy_sid]['status'] = 'completed'
            self.board.followups[deploy_sid]['status'] = 'completed'
            self.dispatch_auto_merges()
            with patch('tatai.core.dispatch.launch_codex_followup'):
                launch_cli_followup_spec(self.board, sid, {
                    'provider': 'codex', 'request_id': 'redeploy', 'prompt': '请再次部署到生产',
                })
            self.dispatch_auto_merges()
            meta = self.store.get_worktree(record['session_id'])['meta']
            self.assertEqual(meta['auto_merge']['reason'], 'no_changes')
            second = meta['deploy_handoff']
            self.assertEqual((second['state'], second['merged_commit']), ('started', initial['merged_commit']))
            self.assertGreater(second['request_at'], initial['request_at'])
            self.assertNotEqual(self.integrator_batch()['run_session_id'], deploy_sid)
            self.assertEqual(launched, [str(checkout), str(self.repo), str(self.repo)])

    def test_only_the_current_assistant_final_reply_can_declare_handoff(self):
        tag = f'<{DEPLOY_HANDOFF_TAG}>发布当前版本到生产</{DEPLOY_HANDOFF_TAG}>'
        main_head = self.git(self.repo, 'rev-parse', 'HEAD').stdout.strip()
        for mode in ('old', 'user', 'commentary', 'template', 'declined', 'guest', 'current'):
            with self.subTest(mode=mode):
                sid = self.session(status='completed')
                row, checkout = self.create(sid)
                self.board.sessions[sid]['cwd'] = str(checkout)
                if mode == 'guest':
                    with patch('tatai.core.dispatch.launch_codex_followup'):
                        launch_cli_followup_spec(self.board, sid, {
                            'provider': 'codex', 'request_id': 'guest-deployment', 'prompt': '请发布到生产环境',
                            'guest_tool_policy': 'owner_approval',
                        })
                    armed = self.store.get_worktree(row['session_id'])
                    self.assertIsNotNone(worktree_handlers.check_worktree_deploy_guard(
                        self.board, sid, 'Bash', {'command': 'npm publish'},
                    ))
                else:
                    armed = worktree_handlers.arm_worktree_auto_merge(
                        self.board, sid, record=row, prompt='本轮不要发布' if mode == 'declined' else None,
                    )
                (checkout / f'current-tag-{mode}.txt').write_text('verified change')
                at = armed['meta']['auto_merge_armed_at']
                reply = {'role': 'user' if mode == 'user' else 'assistant',
                         'phase': 'commentary' if mode == 'commentary' else 'final_answer',
                         'timestamp': at - 1 if mode == 'old' else at + 1,
                         'text': WORKTREE_MERGE_ONLY_CONSTRAINT if mode == 'template' else tag}
                with patch('tatai.core.transcripts.read_raw_host_transcript', return_value={'messages': [reply]}), \
                        patch.object(worktree_handlers.WorktreeLaunch, 'run',
                                     return_value=(201, {'threadId': self.session(status='completed')})) as launch:
                    self.dispatch_auto_merges()
                meta = self.store.get_worktree(row['session_id'])['meta']
                if mode == 'current':
                    self.assertEqual(meta['deferred_deploy']['source'], 'agent_handoff')
                    self.assertNotEqual(meta['deploy_handoff']['merged_commit'], main_head)
                    job = self.store.get_latest_integration_job(sid)
                    self.assertTrue(job['deploy_requested'])
                    self.assertEqual(job['state'], 'merged')
                    self.assertEqual(self.integrator_batch()['job_ids'], [job['job_id']])
                    launch.assert_called_once()
                else:
                    self.assertNotIn('deferred_deploy', meta)
                    launch.assert_not_called()

    def test_manual_merge_can_decline_a_registered_deployment(self):
        sid = self.session(status='completed')
        row, checkout = self.create(sid, auto_merge_on_complete=False)
        self.board.sessions[sid]['cwd'] = str(checkout)
        worktree_handlers.arm_worktree_auto_merge(self.board, sid, record=row, prompt='请发布到生产')
        code, body = self.call(self.worktree_url(sid, 'merge'), {'deploy_after_merge': False})
        self.assertEqual(code, 200, body)
        self.assertTrue(body['already_merged'])
        self.assertFalse(body['worktree']['deferred_deploy']['requested'])
        self.dispatch_auto_merges()
        self.assertNotIn('deploy_handoff', self.store.get_worktree(row['session_id'])['meta'])

    def test_manual_merge_deploy_launches_from_main_and_can_redeploy_after_cleanup(self):
        sid = self.session(status='completed')
        row, checkout = self.create(sid, auto_merge_on_complete=False)
        self.board.sessions[sid]['cwd'] = str(checkout)
        self.store.set_settings({'auto_commit_main_after_deploy': False})
        url = self.worktree_url(sid, 'merge')
        for bad in (None, 'true', 1):
            self.assertEqual(self.call(url, {'deploy_after_merge': bad})[0], 400)
        self.assertEqual(self.call(url, {'deploy_after_merge': True, 'deploy_prompt': False})[0], 400)
        (checkout / 'manual.txt').write_text('merged before deployment\n')
        first_head = self.commit(checkout, 'Save Worktree changes')
        job = worktree_handlers._create_turn_integration(self.store, self.store.get_worktree(sid))
        calls = []

        def start_deploy(launch, _handler):
            calls.append(launch.payload)
            deploy_sid = self.session(cwd=str(self.repo))
            return 201, {'threadId': deploy_sid}

        with patch.object(self.board.questions, 'get', return_value={'pending': []}), \
                patch.object(worktree_handlers.WorktreeLaunch, 'run', autospec=True, side_effect=start_deploy):
            payload = {'deploy_after_merge': True, 'deploy_prompt': '仅发布生产网页'}
            code, body = self.call(url, payload)
            self.assertEqual(code, 200, body)
            self.assertEqual(body['record'], body['worktree'])
            self.assertEqual(body['worktree']['deferred_deploy']['source'], 'manual_merge_deploy')
            self.assertEqual(body['status'], 'cleaned')
            self.assertTrue(body['merge_changes']['auto_saved_only'])
            self.assertEqual(self.store.get_integration_job(job['job_id'])['meta']['merge_changes'],
                             body['merge_changes'])
            event = self.store.get_repo_integrator(str(self.repo))['meta']['events'][-1]
            self.assertEqual((event['change_summary'], event['change_summary_source']),
                             (payload['deploy_prompt'], 'deploy_summary'))
            self.dispatch_auto_merges()
            record = self.store.get_worktree(row['session_id'])
            handoff = record['meta']['deploy_handoff']
            self.assertEqual((handoff['state'], handoff['merged_commit']), ('started', first_head))
            self.assertEqual(len(calls), 1)
            self.assertEqual((calls[0]['folderPath'], calls[0]['worktree_mode']), (str(self.repo), 'direct'))
            self.assertIn(payload['deploy_prompt'], calls[0]['prompt'])
            self.assertFalse(checkout.exists())
            self.assertEqual(self.call(url, payload)[0], 409)

            self.board.sessions[self.integrator_batch()['run_session_id']]['status'] = 'completed'
            self.dispatch_auto_merges()
            (self.repo / 'later.txt').write_text('current main head\n')
            later_head = self.commit(self.repo, 'another main change')
            code, body = self.call(url, {'deploy_after_merge': True})
            self.assertEqual(code, 200, body)
            self.assertEqual(body['worktree']['deploy_handoff']['merged_commit'], later_head)
            self.dispatch_auto_merges()
            self.assertEqual(len(calls), 2)
            self.assertIn(later_head, calls[1]['prompt'])

    def test_team_ledger_handoff_is_from_current_reply(self):
        sid = self.session(status='completed')
        row, checkout = self.create(sid)
        self.board.sessions[sid].update(cwd=str(checkout), is_team_root=True)
        teams.enable_team_session(sid, {'id': 'handoff-team', 'roles': [{'id': 'lead', 'host': 'codex'}]})
        tag = f'<{DEPLOY_HANDOFF_TAG}>合回后部署站点</{DEPLOY_HANDOFF_TAG}>'
        teams.append_ledger_entry(sid, 'role_reply', tag, role_id='lead')
        armed = worktree_handlers.arm_worktree_auto_merge(self.board, sid, record=row)
        teams.append_ledger_entry(sid, 'user', tag)
        self.assertEqual(worktree_handlers._read_agent_delivery_decision(self.board, sid, armed)['action'], 'hold')
        teams.append_ledger_entry(sid, 'role_reply', tag, role_id='lead')
        self.assertEqual(worktree_handlers._read_agent_delivery_decision(self.board, sid, armed)['summary'],
                         '合回后部署站点')

    def test_only_final_coordinator_merge_control_is_consumed_and_hidden(self):
        sid = self.session(status='completed')
        _, checkout = self.create(sid, host='team')
        self.board.sessions[sid].update(cwd=str(checkout), is_team_root=True)
        teams.enable_team_session(sid, {'id': 'merge-control', 'roles': [
            {'id': 'lead', 'host': 'codex'}, {'id': 'worker', 'host': 'codex'},
        ]})
        teams.update_team_state(sid, status='completed')
        (checkout / 'team-change.txt').write_text('team delivery')
        merge = '<tower-merge-to-main />'
        cancel = '<tower-cancel-deploy-callback batch_seq="1">取消回调</tower-cancel-deploy-callback>'

        def commit_reply(role, text, meta=None):
            team_orchestrator._commit_role_reply(self.board, sid, {'id': role}, {
                'raw_reply': text, 'clean_reply': text, 'reply_meta': meta or {},
            })
            return teams.list_ledger_entries(sid)[-1]

        worktree_handlers.arm_worktree_auto_merge(self.board, sid, request_id='worker-only')
        for role, meta in (
            ('worker', {}), ('lead', {'slot_id': 'parallel'}), ('lead', {'parallel_batch_id': 'batch'}),
            ('lead', {'is_intermediate': True}), ('lead', {'is_mid_turn_reply': True}),
        ):
            entry = commit_reply(role, f'预览完成。\n{merge}', meta)
            self.assertNotIn(merge, entry['text'])
            self.assertEqual('_worktree_merge_control' in entry['meta'], role == 'worker')
        self.dispatch_auto_merges()
        self.assertEqual(self.store.get_latest_integration_job(sid)['meta']['reason'], 'model_held')

        worktree_handlers.arm_worktree_auto_merge(self.board, sid, request_id='coordinator-delivery')
        for tags in ((cancel, merge), (merge, cancel)):
            entry = commit_reply('lead', '\n'.join(('已验收。', *tags)), {'is_coordinator': True})
            self.assertEqual(entry['text'], '已验收。')
            self.assertEqual(entry['meta']['_worktree_merge_control'], merge)
            self.assertEqual(entry['meta']['_deploy_callback_cancel_control'], cancel)
        transcript = team_orchestrator.read_team_transcript(self.board, sid, ledger_only=True)['messages']
        self.assertNotIn('_worktree_merge_control', transcript[-1]['team_meta'])
        commit_reply('worker', '尚在预览。')
        self.dispatch_auto_merges()
        job = self.store.get_latest_integration_job(sid)
        self.assertEqual((job['state'], job['meta']['delivery_action'], job['deploy_requested']), ('merged', 'merge', False))
        self.assertEqual((self.repo / 'team-change.txt').read_text(), 'team delivery')

    def test_team_gate_deferral_is_only_enabled_in_the_managed_checkout(self):
        sid = self.session(status='completed')
        row, checkout = self.create(sid, host='team')
        self.board.sessions[sid].update(cwd=str(checkout), is_team_root=True)
        config = teams.daily_dev_preset()
        teams.enable_team_session(sid, config)
        role = teams.active_roles(config)[0]
        text = '修复登录后部署到生产环境'
        draft = {'clean_reply': '登录已修复，等待合回后部署。', 'reply_meta': {'host': role['host']}}
        for cwd in (checkout, self.repo):
            with self.subTest(cwd=cwd), patch.object(final_gate, 'classify_gate_mode', return_value='full'), \
                    patch.object(final_gate, 'evaluate', return_value={'verdict': 'PASS'}) as evaluate:
                result = team_orchestrator._audit_closing_reply(
                    self.board, sid, config, role, draft, teams.normalize_final_gate(config.get('final_gate')), str(cwd),
                    user_goal=text, turn_user_text=text, turn_start_seq=0, initial_workspace={},
                    round_number=1, stop_event=None,
                )
                self.assertEqual(result['gate_verdict'], 'PASS')
                kwargs = evaluate.call_args.kwargs
                if cwd == checkout:
                    self.assertIs(kwargs['worktree_deploy_deferred'], True)
                    self.assertEqual(kwargs['worktree_context'], {'branch': row['branch_name']})
                else:
                    self.assertIs(kwargs['worktree_deploy_deferred'], False)
                    self.assertIsNone(kwargs['worktree_context'])

    def test_auto_merge_observes_short_sidecar_followup_without_rearming_stale_running_row(self):
        sid = self.session(status='running', provider='antigravity')
        row, path = self.create(sid, auto_deploy_after_merge=False)
        self.board.sessions[sid].update(cwd=str(path), status_pending=True)
        self.dispatch_auto_merges()
        self.board.sessions[sid].update(status='completed', status_pending=False)
        (path / 'pending.txt').write_text('pending\n')
        self.dispatch_auto_merges()
        self.assertIsNone(self.store.get_worktree(row['session_id'])['meta'].get('auto_merge'))
        self.board.followups[sid] = {'status': 'completed', 'sidecar_job_id': 'sc_started_in_this_process'}
        with patch.object(worktree_handlers, '_latest_worktree_reply', return_value=(MERGE_REPLY, None)):
            self.dispatch_auto_merges()
        self.dispatch_auto_merges()
        self.assertEqual(self.store.get_worktree(row['session_id'])['meta']['auto_merge']['state'], 'merged')
        self.assertEqual((self.repo / 'pending.txt').read_text(), 'pending\n')

    def test_preflight_concurrency_preference_and_disk_gate(self):
        launched, _ = self.mock_codex()
        self.git(self.repo, 'branch', 'other')
        preflight = {'cwd': str(self.repo), 'host': 'codex', 'base_ref': 'other'}
        code, empty = self.call('/api/worktrees/preflight', preflight)
        self.assertEqual(code, 200, empty)
        self.assertTrue(empty['default_enable_worktree'])
        self.assertTrue(empty['enforce_isolated_writes'])
        self.assertEqual(empty['main_write_policy'], 'isolated_only')
        self.assertEqual(set(empty['branches']), {'main', 'other'})
        peer = self.session()
        other_peer = self.session()
        tasks = self.sessions()
        self.assertEqual(tasks[peer]['main_concurrency_warning']['peer_count'], 1)
        self.assertEqual(tasks[peer]['main_concurrency_warning']['peers'][0]['session_id'], other_peer)
        _, active = self.call('/api/worktrees/preflight', preflight)
        self.assertTrue(active['default_enable_worktree'])
        self.assertEqual(active['host_support']['mode'], 'native')
        _, trae = self.call('/api/worktrees/preflight', dict(preflight, host='trae'))
        self.assertFalse(trae['host_support']['supported'])
        self.assertEqual(self.call('/api/threads', {'host': 'trae', 'worktree_mode': 'worktree'})[0], 400)

        with patch.dict(worktree.DEFAULT_THRESHOLDS, {'max_checkout_bytes': 1}):
            code, blocked = self.start_codex(worktree_mode='auto', worktree_base_ref='other')
            self.assertEqual(code, 409, blocked)
            self.assertEqual(blocked['code'], 'worktree_disk_confirm_required')
            self.assertFalse(blocked['preflight']['force_confirm_low_disk'])
            self.assertEqual(launched, [])
            self.assertEqual(self.store.list_worktrees(), [])
            code, saved = self.call('/api/worktrees/preference', {
                'repo_root': str(self.repo), 'preference': 'use_worktree',
            })
            self.assertEqual((code, saved['preference']), (200, 'use_worktree'))
            with patch.object(worktree, '_disk_free', return_value=10):
                code, blocked = self.start_codex(worktree_mode='auto')
                self.assertEqual(code, 409, blocked)
                self.assertEqual(blocked['code'], 'worktree_disk_confirm_required')
                self.assertTrue(blocked['preflight']['force_confirm_low_disk'])
                self.assertEqual(launched, [])
            code, result = self.start_codex(worktree_mode='auto', worktree_base_ref='other')
        self.assertEqual(code, 201, result)
        managed = self.sessions()[result['threadId']]['worktree']
        self.assertEqual(managed['base_ref'], 'other')
        self.assertEqual(managed['meta']['default_target_branch'], 'other')
        self.assertEqual(launched, [managed['worktree_path']])
        _, listing = self.call('/api/worktrees')
        self.assertEqual(listing['worktrees'], [self.sessions(detail='full')[result['threadId']]['worktree']])
        self.assertEqual(listing['managed_total_bytes'], managed['size_bytes'])
        self.assertEqual(self.call('/api/worktrees/preference', {'repo_root': str(self.repo), 'preference': None})[0], 200)
        self.assertIsNone(self.store.get_repo_preference(str(self.repo)))

    def test_auto_isolates_without_a_peer_or_preference_and_setting_restores_flexible_mode(self):
        launched, _ = self.mock_codex()
        code, reply = self.start_codex(worktree_mode='auto')
        self.assertEqual(code, 201, reply)
        self.assertEqual(launched, [self.sessions()[reply['threadId']]['worktree']['worktree_path']])
        self.board.update_followup(reply['threadId'], status='completed')
        with self.board.lock:
            self.board.sessions[reply['threadId']]['status'] = 'completed'

        code, reply = self.call('/api/worktrees/settings', {'enforce_isolated_writes': False})
        self.assertEqual(code, 200, reply)
        code, pf = self.call('/api/worktrees/preflight', {'cwd': str(self.repo)})
        self.assertEqual(code, 200, pf)
        self.assertFalse(pf['enforce_isolated_writes'])
        self.assertEqual(pf['main_write_policy'], 'flexible')
        self.assertFalse(pf['default_enable_worktree'])
        code, reply = self.start_codex(worktree_mode='auto')
        self.assertEqual(code, 201, reply)
        self.assertEqual(launched[-1], str(self.repo))
        self.assertIsNone(self.sessions()[reply['threadId']]['worktree'])

    def test_direct_main_launch_bypasses_checkout_confirmation_and_can_remember(self):
        launched, _ = self.mock_codex()
        self.session()
        with patch.dict(worktree.DEFAULT_THRESHOLDS, {'max_checkout_bytes': 1}), \
                patch.object(worktree, '_disk_free', return_value=10):
            code, reply = self.start_codex(worktree_mode='direct')
            self.assertEqual(code, 201, reply)
            self.assertIsNone(self.store.get_repo_preference(str(self.repo)))
            code, reply = self.start_codex(worktree_mode='direct', worktree_remember_pref='direct_main')
            self.assertEqual(code, 201, reply)
        self.assertEqual(launched, [str(self.repo), str(self.repo)])
        self.assertEqual(self.store.get_repo_preference(str(self.repo)), 'direct_main')
        self.assertEqual(self.store.list_worktrees(), [])

    def test_big_repo_honors_remembered_main_preferences_in_auto_mode(self):
        launched, _ = self.mock_codex()
        peer = self.session()
        with patch.dict(worktree.DEFAULT_THRESHOLDS, {'max_checkout_bytes': 1}):
            for preference in ('direct_main', 'wait_main', 'use_worktree'):
                with self.subTest(preference=preference):
                    self.store.set_repo_preference(str(self.repo), preference)
                    code, pf = self.call('/api/worktrees/preflight', {'cwd': str(self.repo)})
                    self.assertEqual(code, 200, pf)
                    self.assertTrue(pf['enforce_isolated_writes'])
                    self.assertTrue(pf['confirm_reasons'])
                    self.assertFalse(pf['needs_disk_confirm'])
                    self.assertEqual(pf['repo_preference'], preference)
            self.store.set_repo_preference(str(self.repo), 'direct_main')
            with patch.object(worktree, '_disk_free', return_value=10):
                code, blocked = self.start_codex(worktree_mode='auto')
                self.assertEqual(code, 409, blocked)
                self.assertTrue(blocked['preflight']['force_confirm_low_disk'])
            code, reply = self.start_codex(worktree_mode='auto')
            self.assertEqual(code, 201, reply)
            self.store.set_repo_preference(str(self.repo), 'wait_main')
            code, queued = self.start_codex(worktree_mode='auto')
            self.assertEqual(code, 202, queued)
        self.assertEqual(launched, [str(self.repo)])
        self.assertEqual(self.store.list_worktrees(), [])
        self.assertEqual(self.sessions()[queued['session_id']]['status'], 'waiting_main')
        waiting_for = self.store.get_waiter(queued['session_id'])['waiting_for']
        self.assertIn(peer, [session['session_id'] for session in waiting_for])

    def test_readonly_codex_first_turn_skips_disk_preflight_and_survives_restart(self):
        self.mock_codex()
        with patch.object(worktree, 'preflight_worktree', side_effect=AssertionError('unexpected disk preflight')):
            code, reply = self.start_codex(worktree_mode='readonly_main')
        self.assertEqual(code, 201, reply)
        sid = reply['threadId']
        bridge = self.board.followups[sid]['bridge']
        self.assertTrue(codex.AppServerBridge.call_args.kwargs['read_only'])
        self.assertEqual(codex.AppServerBridge.call_args.kwargs['start_params']['sandbox'], 'read-only')
        self.assertIn(MAIN_READONLY_REASON, bridge.prompt)
        self.assertTrue(self.sessions()[sid]['main_readonly'])
        self.assertEqual(self.sessions()[sid]['cwd'], str(self.repo))
        self.assertEqual(self.store.list_worktrees(), [])
        self.assertIsNone(self.sessions()[sid]['main_concurrency_warning'])

        restored = Board(('127.0.0.1', 0), Handler)
        self.addCleanup(restored.server_close)
        restored.sessions[sid].pop('main_readonly', None)
        self.assertIs(routes.serialize_session_by_id(restored, sid)['main_readonly'], True)
        denial = worktree_handlers.check_main_readonly_guard(restored, 'Write', {}, sid)
        self.assertEqual(denial['reason'], MAIN_READONLY_REASON)
        self.assertIsNone(worktree_handlers.check_main_readonly_guard(restored, 'Bash', {'command': 'git status'}, sid))
        self.assertEqual(worktree_handlers.active_main_sessions(self.board, str(self.repo)), [])
        self.assertEqual(self.call('/api/worktrees/preflight', {'cwd': str(self.repo)})[1]['active_main_sessions'], [])

        source = self.session(status='completed')
        _, checkout = self.create(source)
        (checkout / 'integrated.txt').write_text('merge while the question is running')
        self.git(checkout, 'add', 'integrated.txt')
        self.git(checkout, 'commit', '-m', 'Integration result')
        code, merged = self.call(self.worktree_url(source, 'merge'), {})
        self.assertEqual(code, 200, merged)
        self.assertTrue((self.repo / 'integrated.txt').is_file())

    def test_readonly_pretooluse_blocks_writes_and_allows_queries_in_every_host(self):
        for host in ('codex', 'claude', 'antigravity'):
            native = str(uuid.uuid4())
            sid = native if host == 'codex' else session_hosts.register(host, native, str(self.repo))
            worktree_handlers._bind_main_readonly(self.board, sid, str(self.repo))
            for command, expected in (('git status --short', False), ('git reset --hard', True)):
                with self.subTest(host=host, command=command):
                    if host == 'antigravity':
                        route = '/internal/antigravity-hooks'
                        payload = {'hookEventName': 'PreToolUse', 'conversationId': native, 'cwd': str(self.repo),
                                   'toolCall': {'name': 'run_command', 'args': {'CommandLine': command}}}
                    else:
                        route = f'/internal/{"board" if host == "codex" else "claude"}-hooks'
                        payload = {'hook_event_name': 'PreToolUse', 'session_id': native, 'cwd': str(self.repo),
                                   'tool_name': 'Bash', 'tool_input': {'command': command}}
                    code, response = self.call(route, payload, plugin=True)
                    self.assertEqual(code, 200, response)
                    output = response['output'] or {}
                    detail = output.get('hookSpecificOutput') or output
                    self.assertEqual(detail.get('permissionDecision', detail.get('decision')) == 'deny', expected)
                    if expected:
                        self.assertIn(MAIN_READONLY_REASON, json.dumps(detail, ensure_ascii=False))

    def test_readonly_claude_uses_vetted_stdio_tools_from_its_first_turn(self):
        request = {'host': 'claude', 'projectId': str(self.repo), 'prompt': '请解释这里的代码',
                   'worktree_mode': 'readonly_main'}
        with patch.object(claude.cli_turn_runner, 'CliTurnRunner') as runner:
            code, reply = self.call('/api/threads', request)
        self.assertEqual(code, 201, reply)
        self.assertTrue(self.sessions()[reply['threadId']]['main_readonly'])
        options = runner.call_args.kwargs
        self.assertTrue(options['read_only'])
        self.assertTrue(options['stdio_control'])
        self.assertIn(MAIN_READONLY_REASON, options['prompt'])
        decide = options['read_only_tool_denial']
        self.assertEqual(decide(None, None, 'Write', {}), MAIN_READONLY_REASON)
        self.assertEqual(decide(None, None, 'Bash', {'command': 'git status'}), '')
        self.assertEqual(decide(None, None, 'Bash', {'command': 'make test'}), MAIN_READONLY_REASON)

    def test_readonly_claude_followup_vets_stdio_tool_requests(self):
        with patch.object(claude.cli_turn_runner.claude_launch, 'resolve_claude', return_value='/fixture/claude'), \
                patch.object(claude.cli_turn_runner.CliTurnRunner, 'start', autospec=True) as start:
            code, reply = self.call('/api/threads', {
                'host': 'claude', 'projectId': str(self.repo), 'prompt': '解释这段代码',
                'worktree_mode': 'readonly_main',
            })
            self.assertEqual(code, 201, reply)
            sid = reply['threadId']
            self.board.update_followup(sid, status='completed')
            code, reply = self.call(f'/api/sessions/{sid}/followup', {'prompt': '继续检查代码'})
        self.assertEqual(code, 202, reply)
        self.assertFalse(reply['queued'])
        self.assertEqual(start.call_count, 2)
        runner = start.call_args.args[0]
        self.assertTrue(runner.stdio_control)
        cases = (
            ('Read', {'file_path': str(self.repo / 'example.txt')}, True),
            ('Bash', {'command': 'git status --short'}, True),
            ('Write', {'file_path': str(self.repo / 'example.txt')}, False),
            ('Bash', {'command': 'git status && git diff'}, False),
            ('Bash', {'command': 'git status > report.txt'}, False),
            ('Bash', {'command': 'make test'}, False),
        )
        with patch.object(runner, '_send_control_response') as respond:
            for tool, tool_input, allowed in cases:
                with self.subTest(tool=tool, tool_input=tool_input):
                    runner._handle_can_use_tool('query', {'tool_name': tool, 'input': tool_input})
                    decision = ({'behavior': 'allow', 'updatedInput': tool_input} if allowed
                                else {'behavior': 'deny', 'message': MAIN_READONLY_REASON})
                    self.assertEqual(respond.call_args.args, ('query', decision))

    def test_readonly_antigravity_acp_followup_vets_permission_requests(self):
        native = str(uuid.uuid4())

        def start_acp(runner):
            if not runner.native_session_id:
                runner._notify_session_id(native)

        with patch.object(antigravity, 'get_antigravity_transport_mode', return_value='cli'), \
                patch.object(antigravity.agy_acp.antigravity_launch, 'resolve_agy', return_value='/fixture/agy'), \
                patch.object(antigravity.agy_acp.AcpTurnRunner, 'start', autospec=True, side_effect=start_acp) as start:
            code, reply = self.call('/api/threads', {
                'host': 'antigravity', 'projectId': str(self.repo), 'prompt': '解释这段代码',
                'worktree_mode': 'readonly_main',
            })
            self.assertEqual(code, 201, reply)
            sid = reply['threadId']
            self.board.update_followup(sid, status='completed')
            code, reply = self.call(f'/api/sessions/{sid}/followup', {'prompt': '继续检查代码'})
        self.assertEqual(code, 202, reply)
        self.assertFalse(reply['queued'])
        self.assertEqual(start.call_count, 2)
        runner = start.call_args.args[0]
        options = [{'kind': kind, 'optionId': kind} for kind in ('allow_once', 'reject_once')]
        cases = (
            ('read', 'read_file', {'path': 'example.txt'}, True),
            ('execute', 'run_command', {'CommandLine': 'git status --short'}, True),
            ('execute', 'run_command', {'CommandLine': 'git add example.txt'}, False),
            ('execute', 'run_command', {'CommandLine': 'git status > report.txt'}, False),
            ('edit', 'write_file', {'path': 'example.txt'}, False),
        )
        with patch.object(runner, '_send_outcome') as respond:
            for kind, tool, tool_input, allowed in cases:
                with self.subTest(tool=tool, tool_input=tool_input):
                    runner._on_permission({'id': 1, 'params': {'options': options, 'toolCall': {
                        'kind': kind, 'name': tool, 'rawInput': tool_input,
                    }}})
                    self.assertEqual(respond.call_args.args, (1, {
                        'outcome': 'selected', 'optionId': 'allow_once' if allowed else 'reject_once',
                    }))
                    self.assertEqual(runner.read_only_tool_denial(sid, native, tool, tool_input),
                                     '' if allowed else MAIN_READONLY_REASON)

    def test_readonly_antigravity_app_guard_precedes_native_create_response(self):
        native = str(uuid.uuid4())

        def launch_app(job, **kwargs):
            self.assertIn(MAIN_READONLY_REASON, job['prompt'])
            self.assertEqual((job['project_id'], job['cwd']), ('main-app-project', str(self.repo)))
            code, result = self.call('/internal/antigravity-hooks', {
                'hookEventName': 'PreToolUse', 'conversationId': native,
                'lastUserInput': job['prompt'], 'cwd': str(self.repo),
                'toolCall': {'name': 'write_file', 'args': {'path': 'example.txt'}},
            }, plugin=True)
            self.assertEqual(code, 200, result)
            self.assertEqual(result['output']['decision'], 'deny')
            self.assertEqual(result['output']['reason'], MAIN_READONLY_REASON)
            return {'ok': True, 'conversation_id': native}

        with patch.object(antigravity, 'get_antigravity_transport_mode', return_value='app'), \
             patch.object(antigravity, 'direct_bridge_available', return_value=True), \
             patch.object(antigravity, 'resolve_project_id_for_cwd', return_value='main-app-project'), \
             patch.object(antigravity, 'run_direct_agentapi_job', side_effect=launch_app):
            code, reply = self.call('/api/threads', {
                'host': 'antigravity', 'projectId': str(self.repo), 'prompt': '读代码', 'worktree_mode': 'readonly_main',
            })
        self.assertEqual(code, 201, reply)
        self.assertTrue(self.sessions()[reply['threadId']]['main_readonly'])
        self.assertEqual(self.store.list_worktrees(), [])

    def test_claude_worktree_is_trusted_automatically_and_rolls_back(self):
        request = {'host': 'claude', 'projectId': str(self.repo), 'prompt': 'Claude 测试', 'worktree_mode': 'worktree'}
        with patch.object(claude.cli_turn_runner, 'CliTurnRunner') as runner:
            runner.return_value.start.side_effect = OSError('模拟启动失败')
            code, failure = self.call('/api/threads', request)
            self.assertEqual(code, 503, failure)
            self.assertEqual(self.store.list_worktrees(), [])
            self.assertEqual(self.git(self.repo, 'worktree', 'list', '--porcelain').stdout.count('worktree '), 1)
            runner.return_value.start.side_effect = None
            # No separate "trust the worktree" confirmation is required any more.
            code, result = self.call('/api/threads', request)
            self.assertEqual(code, 201, result)
        sid = result['threadId']
        record = self.sessions()[sid]['worktree']
        self.assertTrue(claude_launch.is_trusted(record['worktree_path']))
        self.assertFalse(claude_launch.is_trusted(self.repo))
        self.assertEqual(runner.call_args.kwargs['cwd'], record['worktree_path'])
        self.board.update_followup(sid, status='completed')
        self.assertEqual(self.call(self.worktree_url(sid, 'remove'), {})[0], 200)
        config = json.loads(claude_launch.CLAUDE_CONFIG.read_text())
        self.assertEqual(config['projects'], {})

    def test_app_launch_followup_and_first_pretooluse_hook(self):
        native = str(uuid.uuid4())
        hook_path = '/internal/antigravity-hooks'
        first_hook = []

        def dispatch(job, **kwargs):
            self.assertEqual(job['project_id'], 'main-app-project')
            self.assertEqual(job['cwd'], str(self.repo))
            record, = self.store.list_worktrees()
            self.assertIn(record['worktree_path'], job['prompt'])
            self.assertEqual(job['prompt'].count(WORKTREE_CONTEXT_MARKER), 1)
            first_hook.append(self.call(hook_path, {
                'hookEventName': 'PreToolUse', 'conversationId': native, 'cwd': str(self.repo),
                'lastUserInput': job['prompt'],
                'toolCall': {'name': 'read_file', 'args': {'path': str(self.repo / 'example.txt')}},
            }, plugin=True))
            return {'ok': True, 'conversation_id': native}

        with patch.object(antigravity, 'get_antigravity_transport_mode', return_value='app'),                 patch.object(antigravity, 'direct_bridge_available', return_value=True),                 patch.object(antigravity, 'resolve_project_id_for_cwd', return_value='main-app-project') as project,                 patch.object(antigravity, 'run_direct_agentapi_job', side_effect=dispatch):
            code, result = self.call('/api/threads', {
                'host': 'antigravity', 'projectId': str(self.repo), 'prompt': 'Gemini 测试',
                'worktree_mode': 'worktree',
            })
        self.assertEqual(code, 201, result)
        project.assert_called_once_with(str(self.repo))
        sid = result['threadId']
        task = self.sessions()[sid]
        checkout = Path(task['worktree']['worktree_path'])
        self.assertEqual(task['cwd'], str(checkout))
        self.assertEqual(task['project_root'], str(self.repo))
        hook_code, hook = first_hook[0]
        self.assertEqual(hook_code, 200, hook)
        self.assertEqual(hook['output']['decision'], 'deny')
        self.assertIn(str(checkout / 'example.txt'), hook['output']['reason'])

        _, allowed = self.call(hook_path, {
            'hookEventName': 'PreToolUse', 'conversationId': native, 'cwd': str(self.repo),
            'toolCall': {'name': 'read_file', 'args': {'path': str(checkout / 'example.txt')}},
        }, plugin=True)
        self.assertEqual(allowed['output'].get('decision', 'allow'), 'allow')
        self.board.update_followup(sid, status='completed')
        with patch.object(followups, 'direct_bridge_available', return_value=True),                 patch.object(followups, 'start_direct_antigravity_send') as send:
            code, followup = self.call(f'/api/sessions/{sid}/followup', {
                'prompt': '继续处理', 'client_request_id': 'worktree-app-followup',
            })
        self.assertEqual(code, 202, followup)
        self.assertFalse(followup['queued'])
        self.assertEqual(send.call_args.kwargs['cwd'], str(self.repo))
        self.assertIn(str(checkout), send.call_args.kwargs['prompt'])
        self.assertEqual(send.call_args.kwargs['prompt'].count(WORKTREE_CONTEXT_MARKER), 1)

    def test_main_fifo_only_wakes_head_and_preserves_dirty_handoff(self):
        launched, ids = self.mock_codex()
        peer = self.session()
        (self.repo / 'example.txt').write_text('previous session edits\n')
        code, head = self.start_codex(worktree_mode='wait_main')
        self.assertEqual(code, 202, head)
        _, tail = self.start_codex(worktree_mode='wait_main')
        first, second = (item['session_id'] for item in (head, tail))
        self.assertEqual(head['threadId'], first)
        self.assertEqual(self.sessions()[first]['status'], 'waiting_main')
        _, preflight = self.call('/api/worktrees/preflight', {'cwd': str(self.repo)})
        self.assertEqual([item['session_id'] for item in preflight['active_main_sessions']], [peer])
        self.assertEqual(dispatch_ready_worktree_waiters(self.board), [])
        self.assertEqual(launched, [])

        self.board.record_rollout_event(peer, 'task_complete', time.time())
        self.assertTrue(self.board.worktree_dispatch_lock.acquire(timeout=8))
        self.board.worktree_dispatch_lock.release()
        self.assertEqual(launched, [str(self.repo)])
        visible = self.sessions()
        self.assertNotIn(first, visible)
        self.assertEqual(visible[second]['worktree_wait']['status'], 'waiting')
        self.assertEqual(visible[ids[0]]['worktree_wait']['status'], 'dispatched')
        self.assertIn('1 个文件', visible[ids[0]]['worktree_wait']['dirty_warning'])
        self.assertEqual(dispatch_ready_worktree_waiters(self.board), [])

        self.board.update_followup(ids[0], status='completed')
        self.assertTrue(self.board.worktree_dispatch_lock.acquire(timeout=8))
        self.board.worktree_dispatch_lock.release()
        self.assertEqual(launched, [str(self.repo), str(self.repo)])

    def test_sidecar_launch_and_resume_use_main_project_environment(self):
        launch_id = str(uuid.uuid4())
        native_id = str(uuid.uuid4())
        project_id = str(uuid.uuid4())
        sid = session_hosts.canonical('antigravity', native_id)
        _, checkout = self.create(session_id=launch_id, host='antigravity')
        queue = antigravity.antigravity_sidecar(self.board)
        poll = '/internal/antigravity-sidecar/poll'

        with patch.object(antigravity, 'resolve_project_id_for_cwd', return_value=project_id) as resolve:
            queue.enqueue('new_conversation', launch_id=launch_id, prompt='首轮')
            status, result = self.call(poll, {'wait_seconds': 0}, plugin=True)
            self.assertEqual(status, 200, result)
            launch_job = result['job']

            # The claim only exposes native_session_id on a send. Its board
            # session may report cwd without repeating the ID in the payload.
            self.board.sessions[sid] = {'cwd': str(checkout)}
            queue.enqueue('send_message', session_id=sid, native_session_id=native_id,
                          prompt='续写', model='gemini-4-neon')
            status, result = self.call(poll, {'wait_seconds': 0}, plugin=True)
            self.assertEqual(status, 200, result)
            send_job = result['job']

        self.assertEqual([call.args for call in resolve.call_args_list], [(str(self.repo),)] * 2)
        for job, expected_command, expected_id in (
            (launch_job, ['new-conversation', '--', '首轮'], native_id),
            (send_job, ['send-message', '--as-user', '--model=gemini-4-neon', native_id, '续写'], None),
        ):
            with self.subTest(kind=job['kind']), patch.dict(os.environ, {'ANTIGRAVITY_PROJECT_ID': 'default'}):
                self.assertEqual(job['project_id'], project_id)
                stdout = f'projectId={project_id}\nconversationId={native_id}'
                run = Mock(return_value=subprocess.CompletedProcess([], 0, stdout, ''))
                result = antigravity_app_sidecar.execute_job(job, ['agentapi'], True, run=run)
                self.assertTrue(result['ok'], result)
                self.assertEqual(result['conversation_id'], expected_id)
                self.assertEqual(run.call_args.args[0], ['agentapi', *expected_command])
                self.assertEqual(run.call_args.kwargs['env'], {**os.environ, 'ANTIGRAVITY_PROJECT_ID': project_id})

        with patch.object(antigravity, 'resolve_project_id_for_cwd', return_value=None):
            queue.enqueue('send_message', native_session_id=native_id, prompt='续写')
            status, result = self.call(poll, {'wait_seconds': 0}, plugin=True)
            self.assertEqual(status, 200, result)
            self.assertNotIn('project_id', result['job'])

    def test_direct_agentapi_job_with_project_id_does_not_duplicate_env_kwarg(self):
        from tatai.hosts.antigravity import app as agy_app
        project_id = str(uuid.uuid4())
        retry_project_id = str(uuid.uuid4())
        native_id = str(uuid.uuid4())
        seen_envs = []

        def fake_subprocess_run(cmd, *, capture_output=False, text=False, timeout=None, env=None, cwd=None):
            seen_envs.append(dict(env or {}))
            if len(seen_envs) == 1:
                return subprocess.CompletedProcess(
                    cmd, 1, '', f'does not match target project_id "{retry_project_id}"',
                )
            return subprocess.CompletedProcess(cmd, 0, f'conversationId={native_id}', '')

        hub = {'http_port': 43210, 'csrf_token': 'tok-123', 'pid': os.getpid()}
        job = {
            'job_id': 'job-direct-wt',
            'kind': 'new_conversation',
            'prompt': 'hello worktree',
            'cwd': str(self.repo),
            'project_id': project_id,
        }
        with patch.object(agy_app, 'resolve_direct_agentapi', return_value=['agentapi']), \
             patch.object(agy_app, 'discover_local_hubs', return_value=[hub]), \
             patch.object(agy_app, 'order_hubs_for_conversation', return_value=[hub]):
            result = agy_app.run_direct_agentapi_job(job, run=fake_subprocess_run)

        self.assertTrue(result['ok'], result)
        self.assertEqual(result['conversation_id'], native_id)
        self.assertEqual(len(seen_envs), 2)
        self.assertEqual(seen_envs[0]['ANTIGRAVITY_PROJECT_ID'], project_id)
        self.assertEqual(seen_envs[0]['ANTIGRAVITY_LS_ADDRESS'], 'localhost:43210')
        self.assertEqual(seen_envs[1]['ANTIGRAVITY_PROJECT_ID'], retry_project_id)
        self.assertEqual(seen_envs[1]['ANTIGRAVITY_CSRF_TOKEN'], 'tok-123')

    def test_waiting_session_and_images_survive_board_restart(self):
        launched, ids = self.mock_codex()
        self.session()
        draft_id = str(uuid.uuid4())
        image_name = 'a' * 24 + '.png'
        draft = paths.DRAFTS_DIR / draft_id
        draft.mkdir(parents=True)
        (draft / image_name).write_bytes(b'fixture image')
        code, queued = self.start_codex(
            worktree_mode='wait_main', draftId=draft_id, image_ids=[image_name],
        )
        self.assertEqual(code, 202, queued)
        (draft / image_name).unlink()
        self.board.save_observed_sessions()
        self.board.save_created_threads()

        restored = Board(('127.0.0.1', 0), Handler)
        self.addCleanup(restored.server_close)
        sid = queued['session_id']
        self.assertEqual(restored.sessions[sid]['status'], 'waiting_main')
        self.assertEqual(restored.sessions[sid]['worktree_wait']['status'], 'waiting')
        for task in restored.sessions.values():
            if task['session_id'] != sid:
                task['status'] = 'completed'
        outcomes = dispatch_ready_worktree_waiters(restored)
        self.assertEqual(outcomes[0]['status'], 'dispatched')
        self.assertEqual(launched, [str(self.repo)])
        self.assertNotIn(sid, restored.sessions)
        self.assertEqual((paths.UPLOADS_DIR / ids[0] / image_name).read_bytes(), b'fixture image')

    def test_interrupted_waiter_releases_repo_claim_at_startup(self):
        launched, _ = self.mock_codex()
        self.session()
        _, first = self.start_codex(worktree_mode='wait_main')
        _, second = self.start_codex(worktree_mode='wait_main')
        claimed = self.store.claim_waiter(str(self.repo))
        self.assertEqual(claimed['session_id'], first['session_id'])
        self.assertEqual(claimed['status'], 'dispatching')

        restored = Board(('127.0.0.1', 0), Handler)
        self.addCleanup(restored.server_close)
        self.assertEqual(restored.sessions[first['session_id']]['worktree_wait']['status'], 'failed')
        outcomes = dispatch_ready_worktree_waiters(restored)
        self.assertEqual([(row['session_id'], row['status']) for row in outcomes],
                         [(second['session_id'], 'dispatched')])
        self.assertEqual(launched, [str(self.repo)])

    def test_wait_promote_and_cancel(self):
        launched, _ = self.mock_codex()
        self.session()
        _, first = self.start_codex(worktree_mode='wait_main')
        _, second = self.start_codex(worktree_mode='wait_main')
        cancelled_sid = second['session_id']
        code, cancel = self.call(self.worktree_url(cancelled_sid, 'wait-cancel'), {})
        self.assertEqual(code, 200, cancel)
        self.assertEqual(cancel['worktree_wait']['status'], 'cancelled')
        self.assertEqual(self.sessions()[cancelled_sid]['status'], 'completed')
        self.assertEqual(self.call(self.worktree_url(cancelled_sid, 'wait-promote'), {})[0], 409)

        code, promoted = self.call(self.worktree_url(first['session_id'], 'wait-promote'), {'base_ref': 'main'})
        self.assertEqual(code, 200, promoted)
        self.assertEqual(promoted['worktree_wait']['status'], 'promoted')
        record = self.sessions()[promoted['session_id']]['worktree']
        self.assertEqual(launched, [record['worktree_path']])

        claude_launch.ensure_trusted_folder(self.repo)
        code, queued = self.call('/api/threads', {
            'host': 'claude', 'folderPath': str(self.repo), 'prompt': '排队测试',
            'worktree_mode': 'wait_main',
        })
        self.assertEqual(code, 202, queued)
        with patch.object(claude.cli_turn_runner, 'CliTurnRunner'):
            code, promoted = self.call(self.worktree_url(queued['session_id'], 'wait-promote'), {})
        # Promoting a Claude waiter no longer asks to trust the new worktree.
        self.assertEqual(code, 200, promoted)
        self.assertNotEqual(promoted.get('code'), 'claude_worktree_trust_required')
        self.assertEqual(promoted['worktree_wait']['status'], 'promoted')
        self.assertTrue(claude_launch.is_trusted(self.sessions()[promoted['session_id']]['worktree']['worktree_path']))

    def test_team_shares_one_checkout_and_honors_claude_trust(self):
        request = {
            'host': 'team', 'projectId': str(self.repo), 'prompt': '团队工作区',
            'worktree_mode': 'worktree',
            'team': {'id': 'worktree-test', 'roles': [
                {'id': 'lead', 'host': 'antigravity'},
                {'id': 'reviewer', 'host': 'claude'},
            ]},
        }
        with patch('tatai.core.team_orchestrator.start_team_turn') as start:
            code, result = self.call('/api/threads', request)
            self.assertEqual(code, 201, result)
        sid = result['threadId']
        start.assert_called_once()
        self.assertEqual(start.call_args.args[1], sid)
        record, = self.store.list_worktrees()
        self.assertEqual(self.board.sessions[sid]['cwd'], record['worktree_path'])
        self.assertTrue(claude_launch.is_trusted(record['worktree_path']))

    def test_team_app_worker_uses_main_project_and_guarded_shared_checkout(self):
        request = {
            'host': 'team', 'projectId': str(self.repo), 'prompt': '团队隔离',
            'team': {'id': 'team-app-worktree', 'roles': [{'id': 'lead', 'host': 'antigravity', 'harness': 'app'}]},
            'worktree_mode': 'worktree',
        }
        with patch.object(team_orchestrator, 'start_team_turn'):
            code, result = self.call('/api/threads', request)
        self.assertEqual(code, 201, result)
        root_sid = result['threadId']
        checkout = self.board.sessions[root_sid]['cwd']
        native = str(uuid.uuid4())
        hook_results = []

        def app_start(job, **kwargs):
            self.assertEqual(job['project_id'], 'main-app-project')
            self.assertEqual(job['cwd'], str(self.repo))
            self.assertIn(checkout, job['prompt'])
            self.assertNotIn(AUTO_DEPLOY_HANDOFF_GUIDANCE, job['prompt'])
            hook_results.append(self.call('/internal/antigravity-hooks', {
                'hookEventName': 'PreToolUse', 'conversationId': native, 'cwd': str(self.repo),
                'lastUserInput': job['prompt'],
                'toolCall': {'name': 'run_command', 'args': {'command': 'pwd', 'cwd': str(self.repo)}},
            }, plugin=True))
            return {'ok': True, 'conversation_id': native}

        role = teams.get_team_session(root_sid)['config']['roles'][0]
        with patch.object(team_orchestrator, 'check_native_harness_ready', return_value=(True, '', {'direct': True})),                 patch.object(team_orchestrator, 'resolve_project_id_for_cwd', return_value='main-app-project'),                 patch.object(team_orchestrator, 'run_direct_agentapi_job', side_effect=app_start),                 patch.object(team_orchestrator, 'schedule_hide_background_conversation'),                 patch('tatai.hosts.antigravity.app.schedule_hide_background_conversation'),                 patch('tatai.core.dispatch.direct_bridge_available', return_value=True),                 patch('tatai.core.dispatch.start_direct_antigravity_send') as send:
            worker_sid, _, harness = team_orchestrator._launch_or_resume_antigravity_worker(
                self.board, root_sid, role, checkout, '首轮', '首轮', [], None,
            )
            team_orchestrator._launch_or_resume_antigravity_worker(
                self.board, root_sid, role, checkout, '续写', '续写', [], {'worker_session_id': worker_sid},
            )
        self.assertEqual(harness, 'app')
        self.assertEqual(teams.root_for_worker_session(worker_sid), root_sid)
        self.assertEqual(self.board.sessions[worker_sid]['cwd'], checkout)
        hook_code, hook = hook_results[0]
        self.assertEqual(hook_code, 200, hook)
        self.assertEqual(hook['output']['decision'], 'deny')
        self.assertIn(checkout, hook['output']['reason'])
        self.assertEqual(send.call_args.kwargs['cwd'], str(self.repo))
        self.assertIn(checkout, send.call_args.kwargs['prompt'])
        self.assertNotIn(AUTO_DEPLOY_HANDOFF_GUIDANCE, send.call_args.kwargs['prompt'])
        self.assertEqual(send.call_args.kwargs['prompt'].count(WORKTREE_CONTEXT_MARKER), 1)

    def test_team_deploy_guidance_uses_turn_policy_for_delegating_coordinator(self):
        sid = self.session(status='completed')
        _, checkout = self.create(sid, host='team')
        self.board.sessions[sid].update(cwd=str(checkout), is_team_root=True)
        teams.enable_team_session(sid, {'mode': 'dynamic', 'roles': [{'id': 'lead', 'host': 'antigravity'}]})
        config = teams.get_team_session(sid)['config']
        role = {**config['roles'][0], 'coordinator_delegate_only': True, 'permission_mode': 'read_only'}
        for coordinator, state, expected in (
            (True, {}, True),
            (False, {}, False),
            (True, {'turn_read_only': True}, False),
            (True, {'active_internal_worktree_task': 'resolve_conflict'}, False),
        ):
            with self.subTest(coordinator=coordinator, state=state):
                teams.update_team_state(sid, turn_read_only=False, active_internal_worktree_task=None)
                teams.update_team_state(sid, **state)
                with patch.object(team_orchestrator, '_wait_workspace_accessible', side_effect=RuntimeError('stop')), \
                        patch.object(worktree_handlers, 'worktree_deploy_prompt',
                                     wraps=worktree_handlers.worktree_deploy_prompt) as inject:
                    with self.assertRaisesRegex(RuntimeError, '^stop$'):
                        team_orchestrator._execute_role_attempt(
                            self.board, sid, config, role, '汇总改动', dynamic_controller=coordinator,
                        )
                self.assertIs(inject.call_args.kwargs['allow_auto_deploy'], expected)
                self.assertIs(inject.call_args.kwargs['allow_auto_merge'], expected)
                delivered = worktree_handlers.worktree_deploy_prompt(*inject.call_args.args, **inject.call_args.kwargs)
                self.assertEqual(WORKTREE_AUTO_DEPLOY_CONSTRAINT in delivered, expected)

        with patch.object(team_orchestrator, 'check_native_harness_ready', return_value=(True, '', {'direct': True})), \
                patch.object(team_orchestrator, 'resolve_project_id_for_cwd', return_value='main-app-project'), \
                patch.object(team_orchestrator, 'run_direct_agentapi_job', side_effect=RuntimeError('stop')) as app:
            with self.assertRaisesRegex(RuntimeError, '^stop$'):
                team_orchestrator._launch_or_resume_antigravity_worker(
                    self.board, sid, role, str(checkout), '汇总改动', '汇总改动', [], None,
                    is_coordinator=True, harness_override='app',
                )
        prompt = app.call_args.args[0]['prompt']
        self.assertIn(WORKTREE_AUTO_DEPLOY_CONSTRAINT, prompt)
        self.assertIn(_CONTEXT_AUTO_DEPLOY_HANDOFF_GUIDANCE, prompt)

    def test_team_codex_workers_attach_to_main_project_and_run_in_worktree(self):
        root_sid = str(uuid.uuid4())
        _, checkout = self.create(session_id=root_sid, host='team')
        for harness in ('app', 'cli'):
            with self.subTest(harness=harness):
                worker_sid = str(uuid.uuid4())
                role = {'id': 'lead', 'name': '研发', 'host': 'codex', 'harness': harness}
                ready = threading.Event()
                ready.set()
                cli = Mock(task_id=worker_sid, thread_ready=ready, start_error=None)
                with (
                    patch.object(team_orchestrator, 'check_native_harness_ready', return_value=(True, '', {})),
                    patch.object(team_orchestrator, 'codex_app_runs_unattended', return_value=True),
                    patch.object(team_orchestrator, 'codex_project_for', return_value=self.project_id) as project,
                    patch.object(team_orchestrator, 'start_named_thread',
                                 return_value={'id': worker_sid, 'path': '/tmp/rollout.jsonl'}) as app,
                    patch.object(team_orchestrator, 'AppNativeBridge'),
                    patch.object(team_orchestrator, 'AppServerBridge', return_value=cli) as cli_start,
                    patch.object(teams, 'bind_worker_session'),
                ):
                    team_orchestrator._launch_or_resume_codex_worker(
                        self.board, root_sid, role, str(checkout), '首轮', '首轮', [], None,
                    )
                project.assert_called_once_with(str(self.repo))
                params = {'cwd': str(checkout), 'projectId': self.project_id}
                if harness == 'app':
                    self.assertEqual(app.call_args.args[0], params)
                    self.assertIn('@lead', app.call_args.args[1])
                else:
                    self.assertEqual(cli_start.call_args.kwargs['start_params'], params)
                    self.assertIn('@lead', cli_start.call_args.kwargs['thread_name'])
                self.assertEqual(self.board.sessions[worker_sid]['cwd'], str(checkout))

    def test_team_codex_app_role_runs_on_cli_when_the_app_would_ask_for_approval(self):
        root_sid = str(uuid.uuid4())
        _, checkout = self.create(session_id=root_sid, host='team')
        worker_sid = str(uuid.uuid4())
        ready = threading.Event()
        ready.set()
        cli = Mock(task_id=worker_sid, thread_ready=ready, start_error=None)
        with (
            patch.object(team_orchestrator, 'codex_app_runs_unattended', return_value=False),
            patch.object(team_orchestrator, 'resolve_codex_cli', return_value='/usr/bin/codex'),
            patch.object(team_orchestrator, 'check_native_harness_ready') as native,
            patch.object(team_orchestrator, 'codex_project_for', return_value=self.project_id),
            patch.object(team_orchestrator, 'start_named_thread') as app,
            patch.object(team_orchestrator, 'AppServerBridge', return_value=cli) as cli_start,
            patch.object(teams, 'bind_worker_session'),
        ):
            _, _, harness = team_orchestrator._launch_or_resume_codex_worker(
                self.board, root_sid, {'id': 'operator', 'name': '电脑操作员', 'host': 'codex', 'harness': 'app'},
                str(checkout), '走查', '走查', [], None,
            )
        self.assertEqual(harness, 'cli')
        native.assert_not_called()
        app.assert_not_called()
        self.assertEqual(cli_start.call_args.kwargs['permission_tier'], 'turbo')

    def test_codex_app_unattended_reads_only_top_level_defaults(self):
        cases = {
            'approval_policy = "never"\nsandbox_mode = "danger-full-access"\n[desktop]\nx = 1\n': True,
            "approval_policy = 'never'  # unattended\nsandbox_mode='danger-full-access'\n": True,
            'approval_policy = "never"\n': False,
            'model = "x"\n[profiles.a]\napproval_policy = "never"\nsandbox_mode = "danger-full-access"\n': False,
            'approval_policy = "on-request"\nsandbox_mode = "danger-full-access"\n': False,
        }
        for body, expected in cases.items():
            with self.subTest(body=body), tempfile.TemporaryDirectory() as home:
                Path(home, 'config.toml').write_text(body, encoding='utf-8')
                with patch.dict(os.environ, {'CODEX_HOME': home}):
                    self.assertIs(team_orchestrator.codex_app_runs_unattended(), expected)
        with tempfile.TemporaryDirectory() as home, patch.dict(os.environ, {'CODEX_HOME': home}):
            self.assertFalse(team_orchestrator.codex_app_runs_unattended())

    def test_status_diff_merge_preview_merge_and_force_remove(self):
        self.mock_codex()
        code, created = self.start_codex(worktree_mode='worktree', worktree_auto_merge=False)
        self.assertEqual(code, 201, created)
        sid = created['threadId']
        self.board.update_followup(sid, status='completed')
        record = self.sessions()[sid]['worktree']
        checkout = Path(record['worktree_path'])
        path = checkout / 'example.txt'
        path.write_text('isolated\n')
        (checkout / 'excluded.txt').write_text('exclude this from the filtered diff\n')
        code, status = self.call(self.worktree_url(sid, 'status'))
        self.assertEqual(code, 200, status)
        self.assertEqual(status['status_detail']['uncommitted_count'], 2)
        self.assertGreater(status['status_detail']['disk_bytes'], 0)
        code, diff = self.call(self.worktree_url(sid, 'diff?file=example.txt'))
        self.assertEqual(code, 200, diff)
        self.assertEqual(diff['base_ref'], 'HEAD')
        self.assertEqual([item['path'] for item in diff['files']], ['example.txt'])
        self.assertIn('+isolated', diff['diff'])

        code, preview_file = self.call(f'/api/sessions/{sid}/file?path=example.txt')
        self.assertEqual(code, 200, preview_file)
        self.assertIn(str(path), json.dumps(preview_file))
        code, blocked = self.call(self.worktree_url(sid, 'remove'), {})
        self.assertEqual(code, 409, blocked)
        self.assertTrue(blocked['requires_force'])
        self.assertTrue(blocked['has_uncommitted'])
        code, preview = self.call(self.worktree_url(sid, 'merge-preview'), {'target_branch': 'main'})
        self.assertEqual(code, 200, preview)
        self.assertIn('worktree_dirty', preview['blockers'])
        self.assertTrue(preview['has_uncommitted'])
        self.assertEqual(self.call(self.worktree_url(sid, 'merge'), {'target_branch': 'main'})[0], 409)
        peer = self.session()
        code, busy = self.call(self.worktree_url(sid, 'merge'), {'target_branch': 'main', 'commit_dirty': True})
        self.assertEqual(code, 409, busy)
        self.assertIn('main_checkout_busy', busy['blockers'])
        self.assertTrue(worktree.dirty_files(checkout))
        self.board.sessions[peer]['status'] = 'completed'
        self.assertEqual((self.repo / 'example.txt').read_text(), 'base\n')
        code, merged = self.call(self.worktree_url(sid, 'merge'), {
            'target_branch': 'main', 'commit_dirty': True, 'commit_message': 'save isolated changes',
            'cleanup_after': True,
        })
        self.assertEqual(code, 200, merged)
        self.assertEqual(merged['status'], 'cleaned')
        self.assertFalse(checkout.exists())
        self.assertEqual(self.sessions()[sid]['project_root'], str(self.repo))
        self.assertEqual((self.repo / 'example.txt').read_text(), 'isolated\n')

        _, new = self.start_codex(worktree_mode='worktree', worktree_auto_merge=False)
        new_sid = new['threadId']
        self.board.update_followup(new_sid, status='completed')
        dirty = Path(self.sessions()[new_sid]['worktree']['worktree_path'])
        (dirty / 'remove.txt').write_text('discard after explicit confirmation')
        code, removed = self.call(self.worktree_url(new_sid, 'remove'), {'force': True, 'delete_branch': True})
        self.assertEqual(code, 200, removed)
        self.assertFalse(dirty.exists())

    def test_external_worktree_is_read_only_even_for_trae(self):
        external = self.root / 'manual-checkout'
        self.git(self.repo, 'worktree', 'add', '-b', 'manual', str(external))
        sid = self.session(cwd=external, provider='trae')
        for detail in (None, 'slim'):
            with self.subTest(detail=detail):
                item = self.sessions(detail=detail)[sid]
                self.assertEqual(item['project_root'], str(self.repo))
                self.assertFalse(item['worktree']['managed_by_tower'])
                self.assertIsNone(item['worktree']['deploy_callback'])
        _, state = self.call(self.worktree_url(sid, 'status'))
        self.assertEqual(state['status_detail']['branch_name'], 'manual')
        self.assertFalse(state['worktree']['auto_merge_on_complete'])
        self.assertEqual(self.call(self.worktree_url(sid, 'settings'), {'auto_merge_on_complete': True})[0], 400)
        self.assertEqual(self.call(self.worktree_url(sid, 'remove'), {'force': True})[0], 400)
        self.assertTrue(external.is_dir())
