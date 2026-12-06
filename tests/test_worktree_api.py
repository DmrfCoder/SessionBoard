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
import uuid
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

import claude_launch
import folder_picker
import session_hosts
from scripts import antigravity_app_sidecar
from scripts import claude_launch as core_claude_launch
from tatai import paths
from tatai.core import team_orchestrator, teams, worktree
from tatai.core.board import Board
from tatai.core.dispatch import dispatch_ready_worktree_waiters
from tatai.core.worktree_guard import WORKTREE_CONTEXT_MARKER
from tatai.web.handler import Handler
from tatai.web.handlers import antigravity, claude, codex, followups
from tests.test_worktree_core import GitWorktreeFixture


class WorktreeAPITests(GitWorktreeFixture):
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

    def call(self, path, payload=None, *, plugin=False):
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=15)
        headers = {'X-Board-Token': self.board.token} if plugin else {
            'Origin': f'http://127.0.0.1:{self.port}',
        }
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

    def sessions(self):
        code, body = self.call('/api/sessions')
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

    def test_preflight_concurrency_preference_and_disk_gate(self):
        launched, _ = self.mock_codex()
        self.git(self.repo, 'branch', 'other')
        preflight = {'cwd': str(self.repo), 'host': 'codex', 'base_ref': 'other'}
        code, empty = self.call('/api/worktrees/preflight', preflight)
        self.assertEqual(code, 200, empty)
        self.assertFalse(empty['default_enable_worktree'])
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
        self.assertEqual(listing['worktrees'], [managed])
        self.assertEqual(listing['managed_total_bytes'], managed['size_bytes'])
        self.assertEqual(self.call('/api/worktrees/preference', {'repo_root': str(self.repo), 'preference': None})[0], 200)
        self.assertIsNone(self.store.get_repo_preference(str(self.repo)))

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
        self.assertEqual(send.call_args.kwargs['prompt'].count(WORKTREE_CONTEXT_MARKER), 1)

    def test_team_codex_workers_attach_to_main_project_and_run_in_worktree(self):
        root_sid = str(uuid.uuid4())
        _, checkout = self.create(session_id=root_sid, host='team')
        for harness in ('app', 'cli'):
            with self.subTest(harness=harness):
                worker_sid = str(uuid.uuid4())
                role = {'id': 'lead', 'name': '研发', 'harness': harness}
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
                    self.assertTrue(app.call_args.args[1].startswith('['))
                else:
                    self.assertEqual(cli_start.call_args.kwargs['start_params'], params)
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
                self.board, root_sid, {'id': 'operator', 'name': '电脑操作员', 'harness': 'app'},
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
        code, created = self.start_codex(worktree_mode='worktree')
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

        _, new = self.start_codex(worktree_mode='worktree')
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
        item = self.sessions()[sid]
        self.assertEqual(item['project_root'], str(self.repo))
        self.assertFalse(item['worktree']['managed_by_tower'])
        _, state = self.call(self.worktree_url(sid, 'status'))
        self.assertEqual(state['status_detail']['branch_name'], 'manual')
        self.assertEqual(self.call(self.worktree_url(sid, 'remove'), {'force': True})[0], 400)
        self.assertTrue(external.is_dir())
