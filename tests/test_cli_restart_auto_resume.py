import sys
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

import followup_outbox
import session_hosts
from tatai import paths, storage
from tatai.core import cli_restart_resume as resume, dispatch, team_orchestrator, teams, worktree_integrator
from tatai.core.board import Board
from tatai.hosts.antigravity import turns as antigravity
from tatai.hosts.claude import turns as claude
from tatai.hosts.codex import turns as codex
from tatai.web.handlers import worktree


class TestBoard:
    update_followup = Board.update_followup

    def __init__(self, sessions=None):
        self.lock = threading.RLock()
        self.sessions = {sid: dict(task) for sid, task in (sessions or {}).items()}
        self.followups = {}
        self.transcripts = {}
        self.rollout_paths = {}
        self.archived_sessions = {}

    def bump_event_seq(self):
        pass


class CliRestartResumeTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(paths, 'DATA_DIR', self.directory))
        self.enterContext(patch.object(session_hosts, 'DATA_DIR', self.directory))
        self.enterContext(patch.object(session_hosts, 'DB', self.directory / 'hosts.sqlite3'))
        self.enterContext(patch.object(teams, 'is_team_session', return_value=False))
        self.enterContext(patch.object(teams, 'root_for_worker_session', return_value=None))
        self.enterContext(patch.object(worktree_integrator, 'integrator_parent', return_value=None))
        self.enterContext(patch.object(antigravity, '_use_legacy_agy_cli', return_value=False))
        self.messages = {}
        self.enterContext(patch.object(resume, 'read_raw_host_transcript', side_effect=self.read_messages))
        self.board = TestBoard()

    def read_messages(self, board, sid):
        self.assertFalse(board.lock._is_owned(), 'read transcript outside the session-state lock')
        return {'messages': self.messages.get(sid, [])}

    def add_session(self, provider='claude', **fields):
        native = str(uuid.uuid4())
        sid = session_hosts.canonical(provider, native)
        self.board.sessions[sid] = {
            'session_id': sid, 'native_session_id': native, 'provider': provider,
            'cwd': str(self.directory), 'created_by_board': True, 'status': 'completed', **fields,
        }
        return sid

    def saved(self):
        return storage.get_kv(self.directory, resume.INFLIGHT_CLI_TURNS_KV_KEY, default={})

    def checkpoint(self, sid, **fields):
        task = self.board.sessions[sid]
        task['status'] = 'running'
        entry = {
            'provider': task['provider'], 'request_id': 'request_original', 'turn_id': task.get('turn_id'),
            'clean_prompt': '继续修改', 'raw_prompt': '原始指令和附件', 'cwd': task['cwd'],
            'baseline_msg_count': len(self.messages.get(sid, ())), 'started_at': time.time(),
            **fields,
        }
        resume.record_inflight_cli_turn(self.board, sid, entry)
        return entry

    def reboot(self):
        board = TestBoard(self.board.sessions)
        self.assertNotEqual(resume.board_boot_token(self.board), resume.board_boot_token(board))
        self.board = board
        return resume.reconcile_interrupted_cli_turns(board)

    def dispatch_due(self):
        with patch.object(resume.time, 'time', return_value=time.time() + resume.CLI_RESTART_RESUME_DELAY + 1):
            return resume.dispatch_due_cli_restart_resumes(self.board)

    def install_fake_runners(self, sid, provider):
        launcher_target = {
            'claude': (claude.cli_turn_runner, 'CliTurnRunner'),
            'codex': (codex, 'AppServerBridge'),
            'antigravity': (antigravity.agy_acp, 'AcpTurnRunner'),
        }[provider]
        factory = self.enterContext(patch.object(*launcher_target))
        starts = []

        def build(*args, **kwargs):
            on_change = args[2] if provider == 'codex' else kwargs['on_change']
            runner = Mock()

            def start():
                self.assertIn(sid, self.saved(), 'the runner must start after persisting its checkpoint')
                starts.append((runner, on_change, self.saved()[sid]))

            runner.start.side_effect = start
            return runner

        factory.side_effect = build
        return starts

    def test_all_three_cli_runners_persist_and_resume(self):
        image = self.directory / 'attachment.png'
        for provider, landed in [('claude', True), ('codex', False), ('antigravity', True)]:
            with self.subTest(provider=provider):
                sid = self.add_session(provider)
                self.messages[sid] = [{'role': 'user', 'text': '之前的任务'}, {'role': 'assistant', 'text': '完成'}]
                starts = self.install_fake_runners(sid, provider)
                prompt = '核对实现和附件'
                spec = {
                    'provider': provider, 'request_id': 'request_original', 'prompt': prompt,
                    'clean_prompt': prompt, 'image_paths': [image], 'read_only': True, 'workflow_read_only': True,
                }
                dispatch.launch_cli_followup_spec(self.board, sid, spec)
                self.assertEqual(len(starts), 1)
                _, _, entry = starts[0]
                self.assertEqual((entry['baseline_msg_count'], entry['image_paths']), (2, [str(image)]))
                self.assertTrue(entry['read_only'] and entry['workflow_read_only'])
                self.assertIn(prompt, entry['raw_prompt'])
                if landed:
                    self.messages[sid].extend([
                        {'role': 'user', 'text': prompt},
                        {'role': 'assistant', 'text': '进度', 'phase': 'commentary'},
                        {'role': 'assistant', 'text': '只有工具', 'tool_only': True, 'phase': 'final_answer'},
                    ])
                self.assertEqual(self.reboot(), 1)
                self.assertEqual(resume.dispatch_due_cli_restart_resumes(self.board), 0)
                self.board.sessions[sid].update(
                    last_error='旧回合中断', completed_at=time.time(), last_event='orphaned_cli_turn',
                )
                with patch.object(dispatch, 'launch_cli_followup_spec', wraps=dispatch.launch_cli_followup_spec) as run:
                    self.assertEqual(self.dispatch_due(), 1)
                    spec = run.call_args.args[2]
                self.assertEqual(len(starts), 2)
                self.assertNotIn('last_error', self.board.sessions[sid])
                self.assertNotIn('completed_at', self.board.sessions[sid])
                self.assertNotIn('last_event', self.board.sessions[sid])
                _, callback, checkpoint = starts[1]
                self.assertRegex(spec['request_id'], r'^cli_restart_[0-9a-f]{16}$')
                self.assertEqual(spec['_restart_parent_request_id'], entry['request_id'])
                self.assertEqual(spec['image_paths'], [image])
                self.assertEqual(checkpoint['restart_attempts'], 1)
                self.assertEqual(len(checkpoint['recovery_attempts']), 1)
                self.assertEqual(checkpoint['boot_token'], resume.board_boot_token(self.board))
                if landed:
                    self.assertIn('原任务摘要：' + prompt, spec['prompt'])
                else:
                    self.assertEqual(spec['prompt'], entry['raw_prompt'])
                # A stale runner callback must not retire the new request.
                self.board.update_followup(sid, status='completed', _cli_request_id=entry['request_id'])
                self.assertEqual(self.saved()[sid]['request_id'], spec['request_id'])
                callback(sid, status='completed')
                self.assertNotIn(sid, self.saved())
                self.assertEqual(self.reboot(), 0)

    def test_only_the_last_message_can_prove_cli_completion(self):
        progress = {'role': 'assistant', 'text': '开始执行', 'phase': 'final_answer'}
        cases = (
            ('claude', [progress, {'role': 'assistant', 'tool_only': True}], False),
            ('antigravity', [progress, {'role': 'assistant', 'text': '执行中', 'phase': 'commentary'}], False),
            ('codex', [{**progress, 'tool_steps': [{'name': 'shell'}]}], False),
            ('codex', [{**progress, 'phase': None}], False),
            ('codex', [progress], True),
        )
        for provider, tail, finished in cases:
            with self.subTest(provider=provider, tail=tail):
                sid = self.add_session(provider)
                entry = self.checkpoint(sid)
                self.messages[sid] = [{'role': 'user', 'text': '继续修改'}, *tail]
                self.assertEqual(resume._transcript_already_finished(self.board, sid, entry), finished)
                self.assertEqual(self.reboot(), int(not finished))
                with patch.object(dispatch, 'launch_cli_followup_spec') as launch:
                    self.assertEqual(self.dispatch_due(), int(not finished))
                    self.assertEqual(launch.call_count, int(not finished))
                resume.clear_inflight_cli_turn(self.board, sid)

    def test_final_answer_before_reboot_or_during_delay_prevents_replay(self):
        for finish_after_boot in (False, True):
            sid = self.add_session()
            self.checkpoint(sid)
            self.messages[sid] = [{'role': 'user', 'text': '继续修改'}]
            final = {'role': 'assistant', 'text': '修改完成', 'phase': 'final_answer'}
            if not finish_after_boot:
                self.messages[sid].append(final)
            self.assertEqual(self.reboot(), int(finish_after_boot))
            if finish_after_boot:
                self.messages[sid].append(final)
            with patch.object(dispatch, 'launch_cli_followup_spec') as launch:
                self.assertEqual(self.dispatch_due(), 0)
                launch.assert_not_called()
            self.assertNotIn(sid, self.saved())
            self.assertEqual(self.board.sessions[sid]['status'], 'completed')

    def test_stop_markers_and_request_scoped_checkpoint_removal(self):
        for marker in ({'last_event': 'board_stopped'}, {'manual_stop_active': True}):
            sid = self.add_session(**marker)
            self.checkpoint(sid)
            self.assertEqual(self.reboot(), 0)
            self.assertNotIn(sid, self.saved())
        sid = self.add_session()
        self.checkpoint(sid)
        self.assertEqual(self.reboot(), 1)
        resume.clear_inflight_cli_turn(self.board, sid, request_id='stale')
        self.assertTrue(resume.has_pending_cli_restart_resume(self.board, sid))
        self.assertTrue(resume.stop_pending_cli_restart_resume(self.board, sid))
        self.assertEqual(self.board.sessions[sid]['last_event'], 'board_stopped')
        self.assertNotIn(sid, self.saved())
        self.assertEqual(self.reboot(), 0)

    def test_team_integrator_restatement_and_guest_approval_are_excluded(self):
        sid = self.add_session()
        for owner in (teams.is_team_session, teams.root_for_worker_session, worktree_integrator.integrator_parent):
            with patch.object(owner, 'return_value', True):
                self.checkpoint(sid)
                self.assertNotIn(sid, self.saved())
        self.board.sessions[sid]['is_team_worker'] = True
        self.checkpoint(sid)
        self.assertNotIn(sid, self.saved())
        self.board.sessions[sid].pop('is_team_worker')
        for flags in ({'stage': 'restating'}, {'guest_tool_policy': 'owner_approval'},
                      {'internal_worktree_task': 'post_deploy_report'}):
            self.checkpoint(sid, **flags)
            self.assertNotIn(sid, self.saved())

    def test_attempt_limit_and_age_discard_only_expired_checkpoints(self):
        now = time.time()
        expired = self.add_session()
        blocked = self.add_session()
        allowed = self.add_session()
        self.checkpoint(expired, started_at=now - resume.CLI_RESTART_RESUME_MAX_AGE - 1)
        self.checkpoint(blocked, request_id='too_many_restarts', recovery_attempts=[now - 30, now - 20, now - 10])
        followup_outbox.upsert('too_many_restarts', blocked, 'claude', '继续修改', state='queued')
        self.checkpoint(allowed, recovery_attempts=[now - 610, now - 20, now - 10])
        self.assertEqual(self.reboot(), 1)
        self.assertEqual(set(self.saved()), {allowed})
        self.assertEqual(followup_outbox.request_status(blocked, 'too_many_restarts')['status'], 'failed')
        for sid in (expired, blocked):
            self.assertIn('上限', self.board.sessions[sid]['last_error'])

    def test_blocked_workspace_retries_and_missing_workspace_settles(self):
        sid = self.add_session()
        self.checkpoint(sid)
        self.assertEqual(self.reboot(), 1)
        with patch.object(team_orchestrator, 'probe_workspace_access', return_value=(False, 'blocked')):
            self.assertEqual(self.dispatch_due(), 0)
        self.assertTrue(resume.has_pending_cli_restart_resume(self.board, sid))
        due = self.board._pending_cli_restart_resumes[sid]['resume_at']
        with patch.object(resume.time, 'time', return_value=due), patch.object(
            team_orchestrator, 'probe_workspace_access', return_value=(False, 'missing'),
        ):
            self.assertEqual(resume.dispatch_due_cli_restart_resumes(self.board), 0)
        self.assertNotIn(sid, self.saved())
        self.assertIn('工作目录已不存在', self.board.sessions[sid]['last_error'])

    def test_new_live_runner_wins_over_pending_restart(self):
        sid = self.add_session()
        self.checkpoint(sid)
        self.assertEqual(self.reboot(), 1)
        self.board.followups[sid] = {'status': 'running', 'client_request_id': 'new-user-request'}
        with patch.object(dispatch, 'launch_cli_followup_spec') as launch:
            self.assertEqual(self.dispatch_due(), 0)
            launch.assert_not_called()
        self.assertNotIn(sid, self.saved())
        self.assertEqual(self.board.followups[sid]['client_request_id'], 'new-user-request')

    def test_old_unlanded_outbox_is_retired_on_resume(self):
        sid = self.add_session()
        self.checkpoint(sid)
        followup_outbox.upsert('request_original', sid, 'claude', '继续修改', state='queued')
        self.assertEqual(self.reboot(), 1)
        with patch.object(dispatch, 'launch_cli_followup_spec') as launch:
            self.assertEqual(self.dispatch_due(), 1)
            launch.assert_called_once()
        self.assertEqual(followup_outbox.list_unlanded(sid), [])

    def test_stop_during_restart_admission_prevents_new_runner(self):
        sid = self.add_session('codex')
        self.checkpoint(sid)
        self.assertEqual(self.reboot(), 1)
        launch = dispatch.launch_cli_followup_spec

        def stop_before_launch(board, sid, spec):
            self.assertTrue(resume.stop_pending_cli_restart_resume(board, sid))
            return launch(board, sid, spec)

        with patch.object(dispatch, 'launch_cli_followup_spec', side_effect=stop_before_launch), patch.object(
            codex, 'AppServerBridge',
        ) as bridge:
            self.assertEqual(self.dispatch_due(), 0)
            bridge.return_value.start.assert_not_called()
        self.assertEqual(self.board.sessions[sid]['last_event'], 'board_stopped')
        self.assertNotIn(sid, self.saved())

    def surviving_cli(self, sid):
        """Start a process that outlives the reboot like a CLI spawned in its own session."""
        import subprocess
        proc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], start_new_session=True)
        self.addCleanup(lambda: proc.poll() is None and (proc.kill(), proc.wait()))
        resume.record_inflight_cli_process(self.board, sid, self.saved()[sid]['request_id'], proc.pid)
        self.assertEqual(self.saved()[sid]['cli_pid'], proc.pid)
        return proc

    def dispatch_at(self, offset):
        with patch.object(resume.time, 'time', return_value=time.time() + offset):
            return resume.dispatch_due_cli_restart_resumes(self.board)

    def test_restart_waits_for_surviving_cli_instead_of_running_beside_it(self):
        sid = self.add_session()
        self.checkpoint(sid)
        proc = self.surviving_cli(sid)
        # The surviving CLI already wrote a reply, but it is still mid-turn.
        self.messages[sid] = [{'role': 'user', 'text': '继续修改'},
                              {'role': 'assistant', 'text': '先装好再核验', 'phase': 'final_answer'}]
        self.assertEqual(self.reboot(), 1)
        with patch.object(dispatch, 'launch_cli_followup_spec') as launch:
            self.assertEqual(self.dispatch_due(), 0)
            launch.assert_not_called()
            self.assertTrue(resume.has_pending_cli_restart_resume(self.board, sid))
            self.assertIsNone(proc.poll(), 'waiting must not stop the surviving CLI')
            # It finishes its own turn; Tower adopts that result and never replays it.
            self.messages[sid].append({'role': 'assistant', 'text': '核验完成', 'phase': 'final_answer'})
            proc.terminate()
            proc.wait(timeout=5)
            self.assertEqual(self.dispatch_at(2 * resume.CLI_RESTART_RESUME_DELAY + 2), 0)
            launch.assert_not_called()
        self.assertNotIn(sid, self.saved())
        self.assertEqual(self.board.sessions[sid]['last_event'], 'restart_completed')

    def test_surviving_cli_is_stopped_after_wait_limit_then_resumed(self):
        sid = self.add_session()
        self.checkpoint(sid)
        proc = self.surviving_cli(sid)
        self.messages[sid] = [{'role': 'user', 'text': '继续修改'}]
        self.assertEqual(self.reboot(), 1)
        self.enterContext(patch.object(resume, 'CLI_RESTART_PREVIOUS_WAIT_MAX', 0.0))
        self.enterContext(patch.object(resume, 'CLI_RESTART_PREVIOUS_TERM_GRACE', 0.2))
        with patch.object(dispatch, 'launch_cli_followup_spec') as launch:
            self.assertEqual(self.dispatch_due(), 0)
            launch.assert_not_called()
            self.assertIsNotNone(proc.wait(timeout=5), 'the surviving CLI must be stopped')
            self.assertEqual(self.dispatch_at(resume.CLI_RESTART_RESUME_DELAY + 30), 1)
            launch.assert_called_once()

    def test_abandoning_a_restart_stops_the_surviving_cli(self):
        for abandon in ('stop', 'expire'):
            with self.subTest(abandon=abandon):
                sid = self.add_session()
                self.checkpoint(sid)
                proc = self.surviving_cli(sid)
                self.messages[sid] = [{'role': 'user', 'text': '继续修改'}]
                if abandon == 'stop':
                    self.assertEqual(self.reboot(), 1)
                    self.assertTrue(resume.stop_pending_cli_restart_resume(self.board, sid))
                else:
                    with patch.object(resume, 'CLI_RESTART_RESUME_MAX_AGE', -1.0):
                        self.assertEqual(self.reboot(), 0)
                self.assertIsNotNone(proc.wait(timeout=5))
                self.assertNotIn(sid, self.saved())

    def test_recycled_pid_is_not_mistaken_for_the_previous_cli(self):
        import os
        entry = {'cli_pid': os.getpid(), 'cli_pid_started': 'Thu Jan  1 00:00:00 1970'}
        self.assertFalse(resume.previous_cli_process_alive(entry))
        self.assertFalse(resume.previous_cli_process_alive({'cli_pid': os.getpid()}))
        entry['cli_pid_started'] = resume._process_identity(os.getpid())
        self.assertTrue(resume.previous_cli_process_alive(entry))

    def test_claude_runner_reports_its_pid_to_the_checkpoint(self):
        sid = self.add_session()
        factory = self.enterContext(patch.object(claude.cli_turn_runner, 'CliTurnRunner'))
        dispatch.launch_cli_followup_spec(self.board, sid, {
            'provider': 'claude', 'request_id': 'request_pid', 'prompt': '继续', 'clean_prompt': '继续',
            'cwd': str(self.directory), 'image_paths': [],
        })
        on_spawn = factory.call_args.kwargs['on_spawn']
        on_spawn(__import__('os').getpid())
        self.assertEqual(self.saved()[sid]['cli_pid'], __import__('os').getpid())
        self.assertTrue(self.saved()[sid]['cli_pid_started'])

    def test_orphan_cleanup_skips_pending_checkpoint(self):
        started = claude.SERVER_BOOTED_AT - 30
        pending = self.add_session(turn_id='claude-cli-pending', turn_started_at=started)
        orphan = self.add_session(turn_id='claude-cli-orphan', turn_started_at=started, status='running')
        self.checkpoint(pending)
        self.assertEqual(self.reboot(), 1)
        self.assertEqual(claude.end_orphaned_cli_turns(self.board), [orphan])
        self.assertEqual(self.board.sessions[pending]['last_event'], 'restart_resuming')

    def test_deploy_restart_stays_internal_and_preserves_flags(self):
        sid = self.add_session('codex', status='running')
        record = {'worktree_path': str(self.directory), 'repo_root': str(self.directory), 'managed_by_tower': False}
        with patch.object(codex, 'AppServerBridge') as runner, patch.object(
            worktree, 'bound_worktree', return_value=record,
        ), patch.object(worktree, 'arm_worktree_auto_merge') as arm:
            dispatch.dispatch_worktree_internal_followup(self.board, sid, '继续验收', 'deploy_restart_request',
                                                         task_kind='deploy_restart_resume')
            self.assertFalse(runner.call_args.kwargs['read_only'])
            runner.return_value.start.assert_called_once()
            arm.assert_not_called()
        self.assertTrue(self.board.followups[sid]['restart_resumed'])
        self.assertTrue(self.board.followups[sid]['suppress_outbox'])
        self.assertNotIn(sid, self.saved())
