"""Regression tests for recovering Antigravity desktop questions through the board."""
from contextlib import ExitStack
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from tests import test_antigravity_http as http_tests

import antigravity_launch
import antigravity_sessions
from tatai.core import team_orchestrator, teams
from tatai.hosts.antigravity import app, watch
from tatai.hosts.antigravity.state import antigravity_desktop_takeovers, antigravity_sidecar, antigravity_waits
from tatai.web import routes
from tatai.web.handlers import antigravity as handler


QUESTIONS = [{'question': '采用哪种方案？', 'options': ['方案 A', '方案 B']}]
ASK = {'name': 'ask_question', 'args': {'questions': QUESTIONS}}
OTHER_NATIVE = 'a2b2c3d4-e5f6-4789-89ab-cdef01234567'


class AntigravityDesktopTakeoverTests(unittest.TestCase):
    def setUp(self):
        http_tests.AntigravityHttpTests.setUp(self)
        self.patches = ExitStack()
        self.addCleanup(self.patches.close)
        self.gemini = self.root / 'gemini'
        self.patches.enter_context(patch.object(antigravity_sessions, 'GEMINI_HOME', self.gemini))
        self.patches.enter_context(patch.object(antigravity_launch, 'resolve_agy', return_value=None))

    hook = http_tests.AntigravityHttpTests.hook
    browser = http_tests.AntigravityHttpTests.browser
    poll_wait = http_tests.AntigravityHttpTests.poll_wait

    def transcript(self, native_id, records):
        path = self.gemini / 'antigravity' / 'brain' / native_id / '.system_generated/logs/transcript.jsonl'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(''.join(json.dumps(dict(record, step_index=i)) + '\n'
                                for i, record in enumerate(records)), encoding='utf-8')
        return path

    def desktop_question(self, native_id=None):
        native_id = native_id or self.native
        path = self.transcript(native_id, [
            {'type': 'USER_INPUT', 'source': 'USER_EXPLICIT', 'content': '开始执行'},
            {'type': 'PLANNER_RESPONSE', 'status': 'DONE', 'tool_calls': [ASK]},
        ])
        sid = self.hook('PreInvocation', conversationId=native_id, transcriptPath=str(path))['session_id']
        result = self.hook('PreToolUse', conversationId=native_id, transcriptPath=str(path), toolCall=ASK)
        self.assertIsNone(result['wait'])
        return sid, path

    def answer(self, sid, card_id='desktop-1'):
        return self.browser('POST', f'/api/sessions/{sid}/questions', {
            'question_id': card_id,
            'turn_id': card_id,
            'answers': {'q0': '方案 B'},
            'client_request_id': 'req_desktop_takeover',
        })

    def app_ready(self):
        self.patches.enter_context(patch.object(routes, 'antigravity_desktop_bridge_ready', return_value=True))
        self.patches.enter_context(patch.object(handler, 'antigravity_desktop_bridge_ready', return_value=True))

    def open_live_question(self, sid, path, tool_call=ASK):
        with self.board.lock:
            self.board.sessions[sid]['created_by_board'] = True
        wait = self.hook('PreToolUse', transcriptPath=str(path), toolCall=tool_call)['wait']
        self.assertEqual(wait['kind'], 'question')
        return wait['ticket']

    def test_stale_desktop_card_resolves_live_pretool_ticket_once(self):
        sid, path = self.desktop_question()
        self.app_ready()
        status, cards = self.browser('GET', f'/api/sessions/{sid}/questions')
        self.assertEqual(status, 200)
        card = cards['pending'][0]
        self.assertEqual(card['id'], 'desktop-1')
        ticket_id = self.open_live_question(sid, path)

        with patch.object(handler, 'cancel_antigravity_invocation') as cancel, \
                patch.object(handler, 'dispatch_antigravity_sidecar_followup') as dispatch, \
                patch.object(teams, 'record_user_question_confirmation') as record:
            status, result = self.answer(sid, card['id'])
            self.assertEqual(status, 200, result)
            self.assertTrue(result['resolved'])
            done = self.poll_wait(ticket_id)
            self.assertTrue(done['done'])
            self.assertIn('方案 B', done['output']['reason'])
            self.assertEqual(self.answer(sid, card['id'])[0], 409)
        cancel.assert_not_called()
        dispatch.assert_not_called()
        record.assert_called_once_with(sid, {'采用哪种方案？': '方案 B'}, source='board',
                                       provider='antigravity', ticket_id=ticket_id)

    def test_stale_desktop_card_rejects_mismatched_question_groups(self):
        sid, path = self.desktop_question()
        self.app_ready()
        other_question = {'question': '是否采用另一份计划？', 'options': ['好']}
        for questions in ([other_question], QUESTIONS + [other_question],
                          [dict(QUESTIONS[0], options=['其他方案'])]):
            with self.subTest(questions=questions):
                live_ask = {'name': 'ask_question', 'args': {'questions': questions}}
                ticket_id = self.open_live_question(sid, path, live_ask)
                with patch.object(handler, 'cancel_antigravity_invocation') as cancel:
                    status, result = self.answer(sid)
                self.assertEqual(status, 409, result)
                self.assertIsNone(antigravity_waits(self.board).poll(ticket_id)['result'])
                cancel.assert_not_called()

    def test_same_questions_at_another_step_do_not_consume_live_wait(self):
        sid, path = self.desktop_question()
        self.app_ready()
        self.board.sessions[sid]['created_by_board'] = True
        wait = self.hook('PreToolUse', transcriptPath=str(path), toolCall=ASK, stepIdx=2)['wait']
        with patch.object(handler, 'cancel_antigravity_invocation') as cancel:
            self.assertEqual(self.answer(sid, 'desktop-1')[0], 409)
        self.assertIsNone(antigravity_waits(self.board).poll(wait['ticket'])['result'])
        cancel.assert_not_called()

    def test_stale_desktop_card_cannot_consume_live_wait_after_takeover_claim(self):
        sid, path = self.desktop_question()
        self.app_ready()
        ticket_id = self.open_live_question(sid, path)
        with self.board.lock:
            antigravity_desktop_takeovers(self.board)[sid] = {'expires_at': time.time() + 10}

        with patch.object(handler, 'cancel_antigravity_invocation') as cancel:
            status, result = self.answer(sid)
        self.assertEqual(status, 409, result)
        self.assertIsNone(antigravity_waits(self.board).poll(ticket_id)['result'])
        cancel.assert_not_called()

    def test_restarted_hook_recovers_initial_board_and_team_transcripts(self):
        for marker in (
            '<session-board-request>launch_1234567890</session-board-request>',
            '<tower-team-context>编队任务</tower-team-context>',
        ):
            with self.subTest(marker=marker):
                path = self.transcript(self.native, [
                    {'type': 'USER_INPUT', 'content': marker},
                    {'type': 'USER_INPUT', 'content': '桌面应用继续执行'},
                    {'type': 'SYSTEM_MESSAGE', 'content': '应用重启后恢复任务'},
                ])
                self.assertTrue(antigravity_sessions.is_board_initiated_transcript(path))
                self.assertFalse(antigravity_sessions.last_turn_is_board_followup(path))
                self.board.sessions.clear()
                self.board.followups.clear()
                reply = self.hook('PreToolUse', transcriptPath=str(path), toolCall=ASK)
                self.assertEqual(reply['wait']['kind'], 'question')

    def test_ordinary_desktop_question_is_not_intercepted(self):
        sid, path = self.desktop_question()
        self.assertFalse(antigravity_sessions.is_board_initiated_transcript(path))
        self.assertEqual(self.board.sessions[sid]['origin'], 'app')
        self.assertTrue(self.board.sessions[sid]['desktop_awaiting_question'])

    def test_no_agy_cancels_desktop_stop_then_dispatches_to_app(self):
        sid, path = self.desktop_question()
        self.app_ready()
        status, result = self.browser('GET', f'/api/sessions/{sid}/questions')
        self.assertEqual(status, 200)
        self.assertTrue(result['pending'][0]['can_continue_from_board'])
        self.assertEqual(result['pending'][0]['desktop_continue_mode'], 'app_direct')

        def cancel(native_id):
            self.assertEqual(native_id, self.native)
            self.assertEqual(self.answer(sid)[0], 409)
            self.hook('Stop', transcriptPath=str(path), terminationReason='USER_CANCELED', fullyIdle=True)
            self.assertTrue(antigravity_desktop_takeovers(self.board)[sid]['cancel_stop_seen'])
            self.assertEqual(self.board.sessions[sid]['status'], 'running')
            return True

        sidecar = antigravity_sidecar(self.board)
        sidecar.poll(wait_seconds=0)
        with patch.object(handler, 'cancel_antigravity_invocation', side_effect=cancel) as cancel_rpc, \
                patch.object(app, 'direct_bridge_available', return_value=False), \
                patch.object(handler, 'dispatch_antigravity_sidecar_followup',
                             wraps=handler.dispatch_antigravity_sidecar_followup) as dispatch, \
                patch.object(teams, 'record_user_question_confirmation') as record:
            status, result = self.answer(sid)
        self.assertEqual(status, 200, result)
        self.assertFalse(result['resolved'])
        cancel_rpc.assert_called_once_with(self.native)
        dispatch.assert_called_once()
        record.assert_called_once()
        self.assertEqual(record.call_args.args[:2], (sid, {'采用哪种方案？': '方案 B'}))
        job = sidecar.poll(wait_seconds=0)
        self.assertEqual(job['native_session_id'], self.native)
        self.assertIn('<session-board-request>req_desktop_takeover</session-board-request>', job['prompt'])
        self.assertIn('方案 B', job['prompt'])
        self.assertNotIn('model', job)
        self.assertEqual(self.board.sessions[sid]['answered_desktop_question_step'], 1)
        self.hook('PreInvocation', transcriptPath=str(path), invocationNum=1, executionNum=2)
        self.assertNotIn(sid, antigravity_desktop_takeovers(self.board))
        self.assertTrue(self.board.sessions[sid]['board_driven_turn'])
        self.hook('Stop', transcriptPath=str(path), executionNum=2, fullyIdle=True)
        self.assertEqual(self.board.sessions[sid]['status'], 'completed')

    def test_cancel_failure_keeps_card_then_falls_back_to_available_cli(self):
        sid, _ = self.desktop_question()
        self.app_ready()
        with patch.object(handler, 'cancel_antigravity_invocation', return_value=False) as cancel, \
                patch.object(handler, 'dispatch_antigravity_sidecar_followup') as app_dispatch, \
                patch.object(handler, 'launch_antigravity_followup') as cli_dispatch:
            status, result = self.answer(sid)
            self.assertEqual(status, 503, result)
            self.assertNotIn(sid, antigravity_desktop_takeovers(self.board))
            self.assertNotIn('answered_desktop_question_step', self.board.sessions[sid])
            self.assertTrue(self.board.sessions[sid]['desktop_awaiting_question'])
            _, questions = self.browser('GET', f'/api/sessions/{sid}/questions')
            self.assertEqual(questions['pending'][0]['id'], 'desktop-1')
            cli_dispatch.assert_not_called()

            with patch.object(antigravity_launch, 'resolve_agy', return_value='/fake/agy'):
                status, result = self.answer(sid)

        self.assertEqual(status, 200, result)
        self.assertTrue(result['resolved'])
        self.assertEqual(cancel.call_count, 2)
        app_dispatch.assert_not_called()
        cli_dispatch.assert_called_once()
        self.assertEqual(cli_dispatch.call_args.args, (self.board, sid))
        self.assertIn('方案 B', cli_dispatch.call_args.kwargs['prompt'])
        self.assertNotIn(sid, antigravity_desktop_takeovers(self.board))

    def test_resumed_stop_without_pre_invocation_settles_followup(self):
        sid, path = self.desktop_question()
        self.app_ready()
        sidecar = antigravity_sidecar(self.board)
        sidecar.poll(wait_seconds=0)

        def cancel(_native_id):
            self.hook('Stop', transcriptPath=str(path), terminationReason='USER_CANCELED', fullyIdle=True)
            return True

        with patch.object(handler, 'cancel_antigravity_invocation', side_effect=cancel), \
                patch.object(app, 'direct_bridge_available', return_value=False):
            self.assertEqual(self.answer(sid)[0], 200)
        takeover = antigravity_desktop_takeovers(self.board)[sid]
        self.assertTrue(takeover['cancel_stop_seen'])
        self.assertTrue(takeover['dispatched'])
        claimed = sidecar.poll(wait_seconds=0)
        delivered = {'ok': True}
        job = sidecar.complete(claimed['job_id'], delivered)
        app.apply_antigravity_job_result(self.board, job, delivered)
        self.assertEqual(self.board.followups[sid]['status'], 'running')

        self.hook('Stop', transcriptPath=str(path), executionNum=2, fullyIdle=True)

        self.assertNotIn(sid, antigravity_desktop_takeovers(self.board))
        self.assertEqual(self.board.sessions[sid]['status'], 'completed')
        self.assertEqual(self.board.followups[sid]['status'], 'completed')

    def test_team_root_routes_to_inactive_worker_without_settling_canceled_turn(self):
        worker, path = self.desktop_question()
        primary = self.hook('PreInvocation', conversationId=OTHER_NATIVE)['session_id']
        cfg = teams.validate_team_config(teams.tiered_dev_preset())
        root = 'c2b2c3d4-e5f6-4789-89ab-cdef01234567'
        self.board.sessions[root] = dict(self.board.sessions[primary], session_id=root, is_team_root=True)
        teams.enable_team_session(root, cfg, virtual_root=True)
        first, second = [role['id'] for role in cfg['roles'][:2]]
        teams.bind_worker_session(root, first, primary, 'antigravity', OTHER_NATIVE)
        teams.bind_worker_session(root, second, worker, 'antigravity', self.native)
        teams.update_team_state(root, active_worker_sid=primary, status='running')
        self.app_ready()
        status, data = self.browser('GET', f'/api/sessions/{root}/questions')
        self.assertEqual(status, 200)
        card = data['pending'][0]
        self.assertEqual(card['native_session_id'], self.native)
        self.assertEqual(self.answer(root, f'desktop-1:{primary}')[0], 409)
        _, summary = self.browser('GET', '/api/sessions')
        root_row = next(row for row in summary['sessions'] if row['session_id'] == root)
        self.assertEqual(root_row['awaiting_ticket'], card['id'])

        def cancel(native_id):
            self.assertEqual(native_id, self.native)
            self.hook('Stop', transcriptPath=str(path), terminationReason='USER_CANCELED', fullyIdle=True)
            self.assertEqual(self.board.sessions[worker]['status'], 'running')
            return True

        with patch.object(handler, 'cancel_antigravity_invocation', side_effect=cancel), \
                patch.object(handler, 'dispatch_antigravity_sidecar_followup') as dispatch:
            status, result = self.answer(root, card['id'])
        self.assertEqual(status, 200, result)
        _, target_sid, spec = dispatch.call_args.args
        self.assertEqual(target_sid, worker)
        self.assertTrue(spec['internal_team_step'])
        self.assertNotIn('team_step_model', spec)
        with self.board.lock:
            self.board.sessions[worker]['status'] = 'completed'
            self.board.followups[worker] = {'status': 'failed', 'error': '旧轮次的失败结果'}
        stop = threading.Event()
        stop.wait = Mock(side_effect=lambda _: stop.set())
        with patch.object(team_orchestrator.time, 'sleep'):
            with self.assertRaises(InterruptedError):
                team_orchestrator._await_worker_completion(self.board, worker, stop)
        stop.wait.assert_called_once()

    def test_explicit_team_stop_prevents_dispatch_during_takeover(self):
        sid, _ = self.desktop_question()
        self.app_ready()

        def cancel(_native_id):
            team_orchestrator._abort_single_worker(self.board, sid, force=True)
            return True

        with patch.object(handler, 'cancel_antigravity_invocation', side_effect=cancel), \
                patch.object(team_orchestrator, 'cancel_antigravity_invocation', return_value=True), \
                patch.object(handler, 'dispatch_antigravity_sidecar_followup') as dispatch:
            status, result = self.answer(sid)
        self.assertEqual(status, 409, result)
        dispatch.assert_not_called()
        self.assertNotIn(sid, antigravity_desktop_takeovers(self.board))
        self.assertEqual(self.board.sessions[sid]['last_event'], 'board_stopped')

    def test_already_stopped_desktop_question_rejects_before_cancel_rpc(self):
        sid, _ = self.desktop_question()
        self.app_ready()
        with self.board.lock:
            self.board.sessions[sid]['last_event'] = 'board_stopped'
        with patch.object(handler, 'cancel_antigravity_invocation') as cancel:
            for app_ready in (True, False):
                with self.subTest(app_ready=app_ready), \
                        patch.object(handler, 'antigravity_desktop_bridge_ready', return_value=app_ready):
                    status, result = self.answer(sid)
                    self.assertEqual(status, 409, result)
        cancel.assert_not_called()
        self.assertNotIn(sid, antigravity_desktop_takeovers(self.board))

    def test_same_desktop_step_for_two_workers_records_both_confirmations(self):
        first, _ = self.desktop_question()
        second, _ = self.desktop_question(OTHER_NATIVE)
        root = 'c2b2c3d4-e5f6-4789-89ab-cdef01234567'
        cfg = teams.validate_team_config(teams.tiered_dev_preset())
        teams.enable_team_session(root, cfg, virtual_root=True)
        for worker, native, role in zip((first, second), (self.native, OTHER_NATIVE), cfg['roles']):
            teams.bind_worker_session(root, role['id'], worker, 'antigravity', native)

        with patch.object(antigravity_launch, 'resolve_agy', return_value='/fake/agy'), \
                patch.object(handler, 'launch_antigravity_followup') as dispatch:
            for worker in (first, second):
                status, result = self.answer(worker)
                self.assertEqual(status, 200, result)
        self.assertEqual(dispatch.call_count, 2)
        confirmations = [
            entry['meta'] for entry in teams.list_ledger_entries(root)
            if entry['entry_kind'] == 'user_confirmation'
        ]
        self.assertEqual(
            [(item['worker_session_id'], item['ticket_id']) for item in confirmations],
            [(first, f'desktop-1:{first}'), (second, f'desktop-1:{second}')],
        )

    def test_dispatch_failure_restores_card_and_clears_takeover(self):
        sid, path = self.desktop_question()
        self.app_ready()

        def cancel(_native_id):
            self.hook('Stop', transcriptPath=str(path), terminationReason='USER_CANCELED')
            return True

        with patch.object(handler, 'cancel_antigravity_invocation', side_effect=cancel), \
                patch.object(handler, 'dispatch_antigravity_sidecar_followup', side_effect=OSError('bridge failure')):
            status, result = self.answer(sid)
        self.assertEqual(status, 503, result)
        self.assertNotIn(sid, antigravity_desktop_takeovers(self.board))
        self.assertNotIn('answered_desktop_question_step', self.board.sessions[sid])
        self.assertTrue(self.board.sessions[sid]['desktop_awaiting_question'])
        self.assertTrue(self.board.sessions[sid]['needs_input'])

        sidecar = antigravity_sidecar(self.board)
        sidecar.poll(wait_seconds=0)
        with patch.object(handler, 'cancel_antigravity_invocation', side_effect=cancel), \
                patch.object(app, 'direct_bridge_available', return_value=False):
            self.assertEqual(self.answer(sid)[0], 200)
        claimed = sidecar.poll(wait_seconds=0)
        result = {'ok': False, 'stderr': 'bridge failure'}
        job = sidecar.complete(claimed['job_id'], result)
        app.apply_antigravity_job_result(self.board, job, result)
        self.assertNotIn(sid, antigravity_desktop_takeovers(self.board))
        self.assertNotIn('answered_desktop_question_step', self.board.sessions[sid])
        self.assertTrue(self.board.sessions[sid]['desktop_awaiting_question'])
        self.assertEqual(self.board.sessions[sid]['status'], 'running')

    def test_unclaimed_sidecar_takeover_expires_and_restores_running_question(self):
        sid, path = self.desktop_question()
        self.app_ready()
        sidecar = antigravity_sidecar(self.board)
        sidecar.poll(wait_seconds=0)

        def cancel(_native_id):
            self.hook('Stop', transcriptPath=str(path), terminationReason='USER_CANCELED', fullyIdle=True)
            return True

        with patch.object(handler, 'cancel_antigravity_invocation', side_effect=cancel), \
                patch.object(app, 'direct_bridge_available', return_value=False):
            self.assertEqual(self.answer(sid)[0], 200)
        self.assertIn(sid, antigravity_desktop_takeovers(self.board))
        self.assertEqual(self.board.sessions[sid]['answered_desktop_question_step'], 1)

        self.assertEqual(app.expire_stale_sidecar_jobs(self.board, now=time.time() + app.SIDE_CAR_CLAIM_TIMEOUT), 1)

        self.assertNotIn(sid, antigravity_desktop_takeovers(self.board))
        self.assertNotIn('answered_desktop_question_step', self.board.sessions[sid])
        self.assertTrue(self.board.sessions[sid]['desktop_awaiting_question'])
        self.assertTrue(self.board.sessions[sid]['needs_input'])
        self.assertEqual(self.board.sessions[sid]['status'], 'running')
        self.assertEqual(self.board.followups[sid]['status'], 'failed')
        _, questions = self.browser('GET', f'/api/sessions/{sid}/questions')
        self.assertEqual(questions['pending'][0]['id'], 'desktop-1')

    def test_team_workers_wait_until_restored_question_is_resolved(self):
        sid, _ = self.desktop_question()
        for is_root in (True, False):
            with self.subTest(is_root_worker=is_root):
                task = self.board.sessions[sid]
                task.update(status='running' if is_root else 'completed',
                            worker_status='running', desktop_awaiting_question=True, needs_input=True)
                self.board.followups[sid] = {'status': 'failed', 'error': '投递失败'}
                settled = Mock(return_value='已完成')
                stop = threading.Event()

                def resolve_then_settle(_timeout):
                    settled.assert_not_called()
                    task.update(status='completed', worker_status='completed',
                                desktop_awaiting_question=False, needs_input=False)
                    self.board.followups[sid]['status'] = 'completed'

                stop.wait = Mock(side_effect=resolve_then_settle)
                with patch.object(team_orchestrator.time, 'sleep'):
                    result = team_orchestrator._await_worker_completion(
                        self.board, sid, stop, is_root_worker=is_root, after_settle=settled,
                    )
                self.assertEqual(result, '已完成')
                stop.wait.assert_called_once()
                settled.assert_called_once_with()

    def test_offline_card_exposes_real_app_title_and_unarchives_worker(self):
        sid, path = self.desktop_question()
        annotation = self.gemini / 'antigravity' / 'annotations' / f'{self.native}.pbtxt'
        annotation.parent.mkdir()
        annotation.write_text('title: "App 里的实际标题"\narchived: true\n', encoding='utf-8')
        with patch.object(routes, 'schedule_unhide_background_conversation') as unhide:
            status, data = self.browser('GET', f'/api/sessions/{sid}/questions')
        self.assertEqual(status, 200)
        card = data['pending'][0]
        self.assertFalse(card['can_continue_from_board'])
        self.assertEqual(card['app_title'], 'App 里的实际标题')
        self.assertEqual(card['native_session_id'], self.native)
        self.assertTrue(card['app_archived'])
        unhide.assert_called_once_with(self.native)

        teams.record_worker_history(OTHER_NATIVE, sid, provider='antigravity', native_session_id=self.native)
        with self.board.lock:
            self.board.sessions[sid]['status_pending'] = True
        item = dict(
            native_session_id=self.native, transcript_path=str(path), title='App 里的实际标题',
            updated_at=time.time(), idle=True, running=False, archived=False,
        )
        with patch.object(antigravity_sessions, 'discover_sessions', return_value=([item], [])), \
                patch.object(watch, 'schedule_hide_background_conversation') as hide:
            watch.sync_antigravity_sessions(self.board, gemini_home=self.gemini)
        hide.assert_not_called()
        self.assertEqual(self.board.sessions[sid]['status'], 'running')


class AntigravityTranscriptAndArchiveTests(unittest.TestCase):
    def test_ownership_scan_is_bounded_and_invalidates_when_transcript_changes(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / 'transcript.jsonl'
            first = json.dumps({'type': 'SYSTEM_MESSAGE', 'content': '初始化'}) + '\n'
            board = json.dumps({
                'type': 'USER_INPUT',
                'content': '<session-board-request>launch_1234567890</session-board-request>',
            }) + '\n'
            path.write_text(first * 10 + board, encoding='utf-8')
            self.assertFalse(antigravity_sessions.is_board_initiated_transcript(path))
            path.write_text(first * 9 + board + first, encoding='utf-8')
            self.assertTrue(antigravity_sessions.is_board_initiated_transcript(path))

    def test_desktop_first_turn_keeps_ownership_after_board_followup(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / 'transcript.jsonl'
            followup = {'type': 'SYSTEM_MESSAGE', 'content': '【看板追问】继续执行'}
            for source in ('USER_EXPLICIT', None):
                with self.subTest(source=source):
                    first = {'type': 'USER_INPUT', 'source': source, 'content': '从桌面发起'}
                    path.write_text(json.dumps(first) + '\n' + json.dumps(followup) + '\n', encoding='utf-8')
                    self.assertFalse(antigravity_sessions.is_board_initiated_transcript(path))

    def test_ownership_requires_valid_protocol_markers(self):
        cases = (
            ('请排查 【看板追问】 解析', False),
            ('请排查 【看板新会话】 解析', False),
            ('请排查 <session-board-request>launch_1234 缺闭合', False),
            ('<session-board-request>bad id</session-board-request>', False),
            ('请排查 <tower-team-context> 解析', False),
            ('  【看板新会话】执行任务', True),
            ('<tower-team-context>\n<tower-archive-policy>{}</tower-archive-policy>', True),
            ('【看板追问】继续执行', True),
        )
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / 'transcript.jsonl'
            for content, expected in cases:
                with self.subTest(content=content):
                    path.write_text(json.dumps({'type': 'USER_INPUT', 'content': content}) + '\n', encoding='utf-8')
                    self.assertEqual(antigravity_sessions.is_board_initiated_transcript(path), expected)

    def test_unarchive_guard_blocks_default_paths_and_allows_explicit_fixture(self):
        with tempfile.TemporaryDirectory() as root, \
                patch.object(app, 'ANTIGRAVITY_DIRECT_HUB_ENABLED', True), \
                patch.object(app, '_resolve_gemini_home', return_value=Path(root)) as resolve_home, \
                patch.object(app, '_pid_is_alive', return_value=True), \
                patch.object(app, '_UNARCHIVE_BG_ATTEMPTED_AT', {}), \
                patch.object(app, '_UNARCHIVING_BG_INFLIGHT', set()):
            daemon = Path(root) / 'antigravity' / 'daemon'
            daemon.mkdir(parents=True)
            (daemon / 'hub_test.json').write_text(
                json.dumps({'pid': 123, 'httpPort': 12345, 'csrfToken': 'fake-token'}), encoding='utf-8',
            )
            self.assertEqual(app._discover_all_daemon_hubs(), [])
            resolve_home.assert_not_called()
            self.assertEqual(app._discover_all_daemon_hubs(gemini_home=root)[0]['http_port'], 12345)
            self.assertEqual(app._discover_all_daemon_hubs(home=root)[0]['http_port'], 12345)

            with patch.object(app.threading, 'Thread') as thread:
                app.schedule_unhide_background_conversation(OTHER_NATIVE)
                thread.assert_not_called()
                app.schedule_unhide_background_conversation(OTHER_NATIVE, gemini_home=root)
                thread.return_value.start.assert_called_once()

    def test_unhide_sends_archived_false_and_evicts_cached_archive(self):
        hubs = [{'http_port': 12345, 'csrf_token': 'fake-token'}]
        archived = {OTHER_NATIVE: True}
        with patch.object(app, '_discover_all_daemon_hubs', return_value=hubs), \
                patch.object(app, '_ARCHIVED_BG_CONVERSATIONS', archived), \
                patch('urllib.request.urlopen') as urlopen:
            urlopen.return_value.__enter__.return_value.status = 200
            self.assertTrue(app.unhide_background_conversation(OTHER_NATIVE))
        request = urlopen.call_args.args[0]
        self.assertTrue(request.full_url.endswith(app._ARCHIVE_RPC_ANNOTATIONS_PATH))
        self.assertEqual(json.loads(request.data), {
            'cascadeId': OTHER_NATIVE, 'annotations': {'archived': False}, 'mergeAnnotations': True,
        })
        self.assertNotIn(OTHER_NATIVE, archived)

    def test_cancel_antigravity_invocation_sends_codeium_csrf_header(self):
        captured = {}

        class FakeResp:
            status = 200
            def __enter__(self): return self
            def __exit__(self, *args): return False

        def fake_urlopen(req, timeout=2.5):
            captured['url'] = req.full_url
            captured['headers'] = {k.lower(): v for k, v in req.header_items()}
            captured['body'] = json.loads(req.data.decode('utf-8'))
            return FakeResp()

        hubs = [{'http_port': 50466, 'csrf_token': 'secret-csrf-token'}]
        with patch.object(app, 'ANTIGRAVITY_DIRECT_HUB_ENABLED', True), \
                patch.object(app, 'discover_local_hubs', return_value=hubs), \
                patch.object(app, 'order_hubs_for_conversation', return_value=hubs), \
                patch.object(app, '_discover_all_daemon_hubs', return_value=[]):
            ok = app.cancel_antigravity_invocation(OTHER_NATIVE, urlopen=fake_urlopen)
        self.assertTrue(ok)
        self.assertEqual(
            captured['url'],
            'http://127.0.0.1:50466/exa.language_server_pb.LanguageServerService/CancelCascadeInvocation',
        )
        self.assertEqual(captured['headers'].get('x-codeium-csrf-token'), 'secret-csrf-token')
        self.assertEqual(captured['headers'].get('x-antigravity-csrf-token'), 'secret-csrf-token')
        self.assertEqual(captured['body'], {'cascadeId': OTHER_NATIVE})


class InactiveTeamDesktopQuestionResumeTests(unittest.TestCase):
    def setUp(self):
        http_tests.AntigravityHttpTests.setUp(self)
        self.patches = ExitStack()
        self.addCleanup(self.patches.close)
        self.gemini = self.root / 'gemini'
        self.patches.enter_context(patch.object(antigravity_sessions, 'GEMINI_HOME', self.gemini))
        self.patches.enter_context(patch.object(antigravity_launch, 'resolve_agy', return_value=None))

    hook = http_tests.AntigravityHttpTests.hook
    browser = http_tests.AntigravityHttpTests.browser
    transcript = AntigravityDesktopTakeoverTests.transcript
    desktop_question = AntigravityDesktopTakeoverTests.desktop_question
    answer = AntigravityDesktopTakeoverTests.answer
    app_ready = AntigravityDesktopTakeoverTests.app_ready

    def test_answering_stopped_or_failed_team_worker_resumes_team_attached_to_worker(self):
        cases = (
            ('stopped', '3-1', self.native, 'd2b2c3d4-e5f6-4789-89ab-cdef01234567'),
            ('failed', '2-2', OTHER_NATIVE, 'e2b2c3d4-e5f6-4789-89ab-cdef01234567'),
        )
        for team_status, role_id, native_id, root in cases:
            with self.subTest(team_status=team_status):
                worker, path = self.desktop_question(native_id)
                cfg = teams.validate_team_config(teams.tiered_dev_preset())
                self.board.sessions[root] = {
                    'session_id': root, 'provider': 'antigravity', 'status': 'completed',
                    'is_team_root': True, 'cwd': str(self.root), 'title': '测试协同',
                }
                teams.enable_team_session(root, cfg, virtual_root=True)
                teams.bind_worker_session(root, role_id, worker, 'antigravity', native_id)
                teams.update_team_state(
                    root,
                    status=team_status,
                    active_role_id=None,
                    active_worker_sid=None,
                    last_user_prompt='原始协同目标',
                    last_error='协同任务已停止' if team_status == 'stopped' else 'Tower 服务重启时任务已超过自动恢复时效窗口',
                )
                self.app_ready()
                _, data = self.browser('GET', f'/api/sessions/{root}/questions')
                card = data['pending'][0]
                captured_resume = {}

                def fake_start_team_turn(board, root_sid, **kwargs):
                    captured_resume['root_sid'] = root_sid
                    captured_resume['kwargs'] = kwargs
                    return 'team_req_resumed'

                def cancel(_native_id):
                    self.hook('Stop', conversationId=native_id, transcriptPath=str(path),
                              terminationReason='USER_CANCELED', fullyIdle=True)
                    return True

                with patch.object(handler, 'cancel_antigravity_invocation', side_effect=cancel), \
                        patch.object(handler, 'dispatch_antigravity_sidecar_followup') as dispatch, \
                        patch.object(team_orchestrator, 'start_team_turn', side_effect=fake_start_team_turn):
                    status, result = self.answer(root, card['id'])
                self.assertEqual(status, 200, result)
                dispatch.assert_called_once()
                self.assertNotIn('<tower-visual-guidance>', dispatch.call_args.args[2]['raw_prompt'])
                self.assertEqual(captured_resume.get('root_sid'), root)
                kwargs = captured_resume['kwargs']
                self.assertTrue(kwargs['resume_checkpoint'])
                self.assertFalse(kwargs['record_user_entry'])
                cp = kwargs['override_checkpoint']
                self.assertEqual(cp['kind'], 'desktop_question_resume')
                self.assertEqual(cp['dynamic_resume_role_id'], role_id)
                self.assertIsNone(cp['dynamic_coordinator_role_id'])
                self.assertEqual(cp['user_goal'], '原始协同目标')
                self.assertEqual(cp['turn_commitment'], teams.TURN_COMMITMENT_AUTHORIZED)
                att = cp['worker_attaches'][role_id]
                self.assertEqual(att['worker_sid'], worker)
                self.assertEqual(att['host'], 'antigravity')
                self.assertTrue(att['live_in_process'])

    def test_try_attach_inflight_worker_live_in_process_skips_stale_idle_probe_and_preserves_native_id(self):
        worker, _ = self.desktop_question()
        root = 'f2b2c3d4-e5f6-4789-89ab-cdef01234567'
        cfg = teams.validate_team_config(teams.tiered_dev_preset())
        role = next(r for r in cfg['roles'] if r['id'] == '3-1')
        self.board.sessions[root] = {
            'session_id': root, 'provider': 'antigravity', 'status': 'running',
            'is_team_root': True, 'cwd': str(self.root), 'title': '测试协同',
        }
        teams.enable_team_session(root, cfg, virtual_root=True)
        teams.bind_worker_session(root, '3-1', worker, 'antigravity', self.native)
        with self.board.lock:
            self.board.sessions[worker]['status'] = 'completed'
            self.board.followups[worker] = {'status': 'starting'}
        attach_info = {
            'worker_sid': worker,
            'baseline_count': 1,
            'host': 'antigravity',
            'harness': 'app',
            'dispatched_at': time.time(),
            'live_in_process': True,
        }
        stop = threading.Event()
        with patch.object(team_orchestrator, '_probe_antigravity_worker_status') as probe, \
                patch.object(team_orchestrator, '_await_worker_reply', return_value='已按确认方案完成') as await_reply, \
                patch.object(team_orchestrator, '_apply_aiden_gemini_override') as aiden_override:
            res = team_orchestrator._execute_role_step(
                self.board,
                root,
                cfg,
                role,
                '原始协同目标',
                step_index=1,
                total_steps=None,
                user_goal='原始协同目标',
                stop_event=stop,
                resume_attach=attach_info,
            )
        aiden_override.assert_not_called()
        probe.assert_not_called()
        await_reply.assert_called_once()
        self.assertEqual(res['worker_sid'], worker)
        self.assertEqual(res['raw_reply'], '已按确认方案完成')
        bound = teams.get_team_session(root)['workers']['3-1']
        self.assertEqual(bound['worker_session_id'], worker)
        self.assertEqual(bound['native_session_id'], self.native)
