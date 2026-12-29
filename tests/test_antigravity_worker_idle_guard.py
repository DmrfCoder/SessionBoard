"""Unit tests for Antigravity worker empty-reply re-verification and atomic team settlement."""
import json
import sys
import tempfile
import threading
import time
from pathlib import Path
from threading import Event, Lock
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

import antigravity_sessions
import confirmation_gate
import followup_outbox
import session_hosts
from tatai import paths
from tatai.core import board as core_board
from tatai.core import final_gate, team_orchestrator, teams
from tatai.web import handler as web_handler


def _wait_until(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return bool(predicate())


class AntigravityEmptyReplyReverifyTests(unittest.TestCase):
    def setUp(self):
        self.root_sid = 'root-sid'
        self.worker_sid = 'agy-worker-1'
        self.native_id = 'agy-conv-123'
        self.board = SimpleNamespace(
            lock=Lock(),
            sessions={
                self.worker_sid: {
                    'id': self.worker_sid,
                    'provider': 'antigravity',
                    'endpoint': 'antigravity_app',
                    'native_session_id': self.native_id,
                    'status': 'completed',
                    'last_event': 'host_idle_verified',
                },
            },
            followups={
                self.worker_sid: {
                    'status': 'completed',
                    'transport': 'app_sidecar',
                },
            },
            antigravity_transcripts={self.worker_sid: Path('/tmp/fake-agy.jsonl')},
        )
        orig_extract = team_orchestrator._extract_latest_assistant_reply

        def fast_extract(*args, **kwargs):
            kwargs.setdefault('flush_wait', 0.0)
            return orig_extract(*args, **kwargs)

        self.patches = [
            patch.object(team_orchestrator, 'ANTIGRAVITY_EMPTY_REPLY_REVERIFY_TIMEOUT', 0.4),
            patch.object(team_orchestrator, 'ANTIGRAVITY_EMPTY_REPLY_STOP_FLUSH_GRACE', 0.2),
            patch.object(team_orchestrator, 'ANTIGRAVITY_EMPTY_REPLY_POLL_INTERVAL', 0.01),
            patch.object(team_orchestrator, 'ANTIGRAVITY_EMPTY_REPLY_PROBE_INTERVAL', 0.02),
            patch.object(team_orchestrator, 'ANTIGRAVITY_EMPTY_REPLY_CONFIRM_IDLE_POLLS', 3),
            patch.object(team_orchestrator, '_await_worker_completion', return_value=None),
            patch.object(team_orchestrator, '_extract_latest_assistant_reply', side_effect=fast_extract),
        ]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)

    def test_real_tool_transcript_never_becomes_a_reply(self):
        from tatai.hosts.antigravity.transcript import read_antigravity_transcript
        with tempfile.TemporaryDirectory() as tmp:
            transcript = Path(tmp) / 'transcript_full.jsonl'
            transcript.write_text(''.join(json.dumps(record) + '\n' for record in [
                {'type': 'USER_INPUT', 'source': 'USER_EXPLICIT', 'content': 'Analyze'},
                {'type': 'PLANNER_RESPONSE', 'source': 'MODEL',
                 'tool_calls': [{'name': 'run_command', 'args': {'CommandLine': 'git status'}}]},
                {'type': 'GENERIC', 'source': 'MODEL', 'status': 'DONE', 'content': 'Tool output'},
            ]))
            self.board.transcripts = {}
            with patch.object(antigravity_sessions, 'find_transcript', return_value=transcript), \
                 patch('tatai.hosts.antigravity.transcript.cli_continuations.get', return_value=None), \
                 patch.object(team_orchestrator, 'read_raw_host_transcript', read_antigravity_transcript):
                messages = read_antigravity_transcript(self.board, self.worker_sid)['messages']
                tool_messages = [msg for msg in messages if msg.get('role') == 'assistant']
                self.assertTrue(tool_messages)
                self.assertTrue(all(msg.get('tool_only') for msg in tool_messages))
                for final_only in (True, False):
                    reply = team_orchestrator._extract_latest_assistant_reply(
                        self.board, self.worker_sid, 0, flush_wait=0, final_only=final_only)
                    self.assertEqual(reply, '')

    def test_structured_tool_steps_and_errors_are_never_fallback_answers(self):
        for message in [
            {'text': '调用 `run_command`：git status', 'tool_steps': [{'name': 'run_command'}]},
            {'text': '系统重试/异常：connection failed', 'tool_only': True},
        ]:
            for phase in ('commentary', 'final_answer'):
                with self.subTest(message=message, phase=phase), patch.object(
                    team_orchestrator, 'read_raw_host_transcript', return_value={'messages': [
                        {'role': 'user', 'text': 'Analyze'}, dict(message, role='assistant', phase=phase),
                    ]},
                ):
                    self.assertEqual(team_orchestrator._extract_latest_assistant_reply(
                        self.board, self.worker_sid, 0, flush_wait=0, final_only=False), '')

    def test_long_reasoning_and_advancing_log_recovers_delayed_final_with_virtual_clock(self):
        # Virtual time exercises real 45/300s budgets without sleeping.
        for mode in ('tail_awaiting_reply', 'summary_stale', 'step_index', 'message_count'):
            with self.subTest(mode=mode):
                clock = {'now': 0.0}
                class ClockEvent:
                    def is_set(self):
                        return False
                    def wait(self, seconds):
                        clock['now'] += seconds

                def transcript(_board, _sid):
                    messages = [{'role': 'user', 'text': 'Analyze'}]
                    if mode == 'message_count':
                        messages += [{'role': 'assistant', 'tool_only': True, 'text': 'Tool step'}] * int(clock['now'] / 20)
                    if clock['now'] >= 100:
                        messages.append({'role': 'assistant', 'phase': 'final_answer', 'text': 'Delayed final answer'})
                    return {'messages': messages}

                def probe(*_args, **_kwargs):
                    return {
                        'known': True, 'has_transcript': True, 'idle': True, 'running': False,
                        mode: True if mode in ('tail_awaiting_reply', 'summary_stale') else False,
                        'tail_step_at': 0,
                        'tail_step_index': int(clock['now'] / 20) if mode == 'step_index' else 0,
                    }

                with patch.object(team_orchestrator.time, 'monotonic', side_effect=lambda: clock['now']), \
                     patch.object(team_orchestrator, 'ANTIGRAVITY_EMPTY_REPLY_REVERIFY_TIMEOUT', 45), \
                     patch.object(team_orchestrator, 'ANTIGRAVITY_AWAITING_REPLY_TIMEOUT', 300), \
                     patch.object(team_orchestrator, 'ANTIGRAVITY_EMPTY_REPLY_POLL_INTERVAL', 5), \
                     patch.object(team_orchestrator, 'ANTIGRAVITY_EMPTY_REPLY_PROBE_INTERVAL', 20), \
                     patch.object(team_orchestrator, 'read_raw_host_transcript', side_effect=transcript), \
                     patch.object(team_orchestrator, '_probe_antigravity_worker_status', side_effect=probe):
                    reply, _ = team_orchestrator._reverify_empty_antigravity_reply(
                        self.board, self.worker_sid, 0, ClockEvent(), deadline=400)
                self.assertEqual(reply, 'Delayed final answer')
                self.assertGreaterEqual(clock['now'], 100)

    def test_awaiting_reply_grace_is_bounded_by_stall_and_step_deadline(self):
        for event, awaiting, stale, deadline, expected in (
            ('host_idle_verified', True, False, 400, 300),
            ('host_idle_verified', False, True, 400, 300),
            ('host_idle_verified', True, False, 60, 60),
            ('Stop', False, False, 400, 12),
        ):
            with self.subTest(event=event, deadline=deadline):
                clock = {'now': 0.0}
                class ClockEvent:
                    def is_set(self):
                        return False
                    def wait(self, seconds):
                        clock['now'] += seconds
                self.board.sessions[self.worker_sid]['last_event'] = event
                payload = {'known': True, 'has_transcript': True, 'idle': False, 'running': False,
                           'tail_awaiting_reply': awaiting, 'summary_stale': stale}
                with patch.object(team_orchestrator.time, 'monotonic', side_effect=lambda: clock['now']), \
                     patch.object(team_orchestrator, 'ANTIGRAVITY_AWAITING_REPLY_TIMEOUT', 300), \
                     patch.object(team_orchestrator, 'ANTIGRAVITY_EMPTY_REPLY_STOP_FLUSH_GRACE', 12), \
                     patch.object(team_orchestrator, 'ANTIGRAVITY_EMPTY_REPLY_POLL_INTERVAL', 5), \
                     patch.object(team_orchestrator, 'ANTIGRAVITY_EMPTY_REPLY_PROBE_INTERVAL', 5), \
                     patch.object(team_orchestrator, 'read_raw_host_transcript', return_value={'messages': []}), \
                     patch.object(team_orchestrator, '_probe_antigravity_worker_status', return_value=payload):
                    reply, _ = team_orchestrator._reverify_empty_antigravity_reply(
                        self.board, self.worker_sid, 0, ClockEvent(), deadline=deadline)
                self.assertEqual(reply, '')
                self.assertEqual(clock['now'], expected)

    def test_terminal_probes_exit_quickly_even_with_stale_summary(self):
        for terminal in ('tail_is_error', 'tail_is_canceled', 'terminal_non_idle'):
            with self.subTest(terminal=terminal):
                clock = {'now': 0.0}
                class ClockEvent:
                    def is_set(self):
                        return False
                    def wait(self, seconds):
                        clock['now'] += seconds
                payload = {'known': True, 'has_transcript': True, 'idle': False, 'running': False,
                           'summary_stale': True, terminal: True}
                with patch.object(team_orchestrator.time, 'monotonic', side_effect=lambda: clock['now']), \
                     patch.object(team_orchestrator, 'ANTIGRAVITY_EMPTY_REPLY_STOP_FLUSH_GRACE', 12), \
                     patch.object(team_orchestrator, 'ANTIGRAVITY_EMPTY_REPLY_POLL_INTERVAL', 1), \
                     patch.object(team_orchestrator, 'ANTIGRAVITY_EMPTY_REPLY_PROBE_INTERVAL', 2), \
                     patch.object(team_orchestrator, 'read_raw_host_transcript', return_value={'messages': []}), \
                     patch.object(team_orchestrator, '_probe_antigravity_worker_status', return_value=payload):
                    reply, _ = team_orchestrator._reverify_empty_antigravity_reply(
                        self.board, self.worker_sid, 0, ClockEvent(), deadline=400)
                self.assertEqual(reply, '')
                self.assertLessEqual(clock['now'], 12)

    def test_recovers_late_reply_when_premature_idle_and_tail_awaiting_reply(self):
        calls = {'n': 0}

        def fake_transcript(_board, _sid):
            calls['n'] += 1
            if calls['n'] <= 3:
                return {'messages': [{'role': 'user', 'text': '请开始分析'}]}
            return {
                'messages': [
                    {'role': 'user', 'text': '请开始分析'},
                    {'role': 'assistant', 'phase': 'final_answer', 'text': '迟到的完整长回复'},
                ],
            }

        probe_payload = {
            'known': True,
            'running': False,
            'idle': True,
            'status_unknown': False,
            'tail_awaiting_reply': True,
            'has_transcript': True,
        }
        with patch.object(team_orchestrator, 'read_raw_host_transcript', side_effect=fake_transcript), \
             patch.object(antigravity_sessions, 'probe_conversation_status', return_value=probe_payload, create=True):
            reply = team_orchestrator._await_worker_reply(
                self.board, self.root_sid, self.worker_sid, 0, Event(), allow_wait=False, wait_stats=None,
            )

        self.assertEqual(reply, '迟到的完整长回复')
        self.assertGreaterEqual(calls['n'], 4)

    def test_keeps_waiting_past_reverify_timeout_while_probe_reports_running(self):
        started_at = time.monotonic()

        def fake_transcript(_board, _sid):
            if time.monotonic() - started_at < 0.06:
                return {'messages': [{'role': 'user', 'text': '请执行任务'}]}
            return {
                'messages': [
                    {'role': 'user', 'text': '请执行任务'},
                    {'role': 'assistant', 'phase': 'final_answer', 'text': '运行结束后成功落盘的回复'},
                ],
            }

        def fake_probe(_native_id, transcript_path=None):
            running = (time.monotonic() - started_at) < 0.08
            return {
                'known': True,
                'running': running,
                'idle': not running,
                'status_unknown': False,
                'tail_awaiting_reply': False,
                'has_transcript': True,
            }

        with patch.object(team_orchestrator, 'ANTIGRAVITY_EMPTY_REPLY_REVERIFY_TIMEOUT', 0.03), \
             patch.object(team_orchestrator, 'read_raw_host_transcript', side_effect=fake_transcript), \
             patch.object(antigravity_sessions, 'probe_conversation_status', side_effect=fake_probe, create=True):
            reply = team_orchestrator._await_worker_reply(
                self.board, self.root_sid, self.worker_sid, 0, Event(), allow_wait=False,
            )

        self.assertEqual(reply, '运行结束后成功落盘的回复')

    def test_exits_immediately_on_explicit_error_or_stop_event(self):
        empty_tr = {'messages': [{'role': 'user', 'text': 'hi'}]}
        scenarios = [
            ('followup_error', lambda: self.board.followups[self.worker_sid].update(error='429 quota exceeded'), Event()),
            ('task_last_error', lambda: self.board.sessions[self.worker_sid].update(last_error='worker crashed'), Event()),
            ('stop_event', lambda: None, self._set_event()),
        ]
        for label, mutate, stop_ev in scenarios:
            with self.subTest(label=label):
                self.board.sessions[self.worker_sid].pop('last_error', None)
                self.board.followups[self.worker_sid].pop('error', None)
                mutate()
                with patch.object(team_orchestrator, 'read_raw_host_transcript', return_value=empty_tr), \
                     patch.object(team_orchestrator, '_probe_antigravity_worker_status') as mock_probe:
                    t0 = time.monotonic()
                    if stop_ev.is_set():
                        with self.assertRaises(InterruptedError):
                            team_orchestrator._await_worker_reply(
                                self.board, self.root_sid, self.worker_sid, 0, stop_ev, allow_wait=False,
                            )
                    else:
                        reply = team_orchestrator._await_worker_reply(
                            self.board, self.root_sid, self.worker_sid, 0, stop_ev, allow_wait=False,
                        )
                        self.assertEqual(reply, '')
                    elapsed = time.monotonic() - t0
                self.assertLess(elapsed, 0.1)
                mock_probe.assert_not_called()

    @staticmethod
    def _set_event():
        ev = Event()
        ev.set()
        return ev

    def test_breaks_early_after_three_confirmed_idle_probes(self):
        empty_tr = {'messages': [{'role': 'user', 'text': 'hi'}]}
        idle_probe = {
            'known': True,
            'running': False,
            'idle': True,
            'status_unknown': False,
            'tail_awaiting_reply': False,
            'has_transcript': True,
        }
        probe_calls = {'n': 0}

        def fake_probe(_native_id, transcript_path=None):
            probe_calls['n'] += 1
            return dict(idle_probe)

        with patch.object(team_orchestrator, 'ANTIGRAVITY_EMPTY_REPLY_REVERIFY_TIMEOUT', 10.0), \
             patch.object(team_orchestrator, 'read_raw_host_transcript', return_value=empty_tr), \
             patch.object(antigravity_sessions, 'probe_conversation_status', side_effect=fake_probe, create=True):
            t0 = time.monotonic()
            reply = team_orchestrator._await_worker_reply(
                self.board, self.root_sid, self.worker_sid, 0, Event(), allow_wait=False,
            )
            elapsed = time.monotonic() - t0

        self.assertEqual(reply, '')
        # Initial probe + 3 confirmed idle re-probes -> breaks well before 10s timeout.
        self.assertEqual(probe_calls['n'], 4)
        self.assertLess(elapsed, 0.5)

    def test_tool_only_stub_never_short_circuits_reverify_and_recovers_late_final_reply(self):
        calls = {'n': 0}

        def fake_transcript(_board, _sid):
            calls['n'] += 1
            msgs = [
                {'role': 'user', 'text': '请汇总三路调研'},
                {'role': 'assistant', 'tool_only': True, 'text': '调用 `read_file`：output.txt'},
            ]
            if calls['n'] >= 4:
                msgs.append({
                    'role': 'assistant',
                    'tool_only': False,
                    'text': '### 一句话结论\n\n这是延迟落盘的完整最终回复。',
                })
            return {'messages': msgs}

        probe_payload = {
            'known': True,
            'running': False,
            'idle': True,
            'status_unknown': False,
            'tail_awaiting_reply': False,
            'tail_is_final_answer': False,
            'has_transcript': True,
        }
        self.board.sessions[self.worker_sid]['last_event'] = 'Stop'
        with patch.object(team_orchestrator, 'read_raw_host_transcript', side_effect=fake_transcript), \
             patch.object(antigravity_sessions, 'probe_conversation_status', return_value=probe_payload, create=True):
            reply = team_orchestrator._await_worker_reply(
                self.board, self.root_sid, self.worker_sid, 0, Event(), allow_wait=False,
            )

        self.assertIn('延迟落盘的完整最终回复', reply)
        self.assertNotIn('调用 `read_file`', reply)
        self.assertGreaterEqual(calls['n'], 4)

    def test_extract_latest_assistant_reply_never_falls_back_to_tool_only_stub(self):
        tool_only_tr = {
            'messages': [
                {'role': 'user', 'text': '核对 diff'},
                {'role': 'assistant', 'tool_only': True, 'text': '调用 `read_file`：diff_test.go'},
            ],
        }
        with patch.object(team_orchestrator, 'read_raw_host_transcript', return_value=tool_only_tr):
            reply = team_orchestrator._extract_latest_assistant_reply(
                self.board, self.worker_sid, 0, flush_wait=0.0, final_only=False,
            )
        self.assertEqual(reply, '')


class AtomicTeamSettlementTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.data = self.root / 'data'
        self.workspace = self.root / 'workspace'
        self.data.mkdir(parents=True)
        self.workspace.mkdir(parents=True)
        self.patches = [
            patch.object(final_gate, 'evaluate', return_value={
                'verdict': 'PASS', 'summary': 'ok', 'hard_issues': [], 'item_updates': [],
            }),
            patch.object(paths, 'DATA_DIR', self.data),
            patch.object(paths, 'READ_MARKERS_FILE', self.data / 'read-markers.json'),
            patch.object(paths, 'ARCHIVED_FILE', self.data / 'archived.json'),
            patch.object(paths, 'FOLLOWUP_REQUESTS_FILE', self.data / 'followup-requests.json'),
            patch.object(paths, 'CREATED_THREADS_FILE', self.data / 'created-threads.json'),
            patch.object(paths, 'UPLOADS_DIR', self.data / 'uploads'),
            patch.object(session_hosts, 'DATA_DIR', self.data),
            patch.object(session_hosts, 'DB', self.data / 'session-hosts.sqlite3'),
            patch.object(confirmation_gate, 'DATA_DIR', self.data),
            patch.object(confirmation_gate, 'SETTINGS_FILE', self.data / 'confirmation-settings.json'),
            patch.object(confirmation_gate, 'PENDING_FILE', self.data / 'confirmation-pending.json'),
            patch.object(confirmation_gate, 'LOCK_FILE', self.data / '.confirmation.lock'),
        ]
        for p in self.patches:
            p.start()
        followup_outbox._bump_cache()
        teams._invalidate_cache()
        self.board = core_board.Board(('127.0.0.1', 0), web_handler.Handler)

    def tearDown(self):
        self.board.server_close()
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def test_team_state_settled_before_followup_transitions_to_failed(self):
        root_sid = 'atomic-settlement-root-1'
        teams.enable_team_session(root_sid, teams.daily_dev_preset(), virtual_root=True)
        with self.board.lock:
            self.board.sessions[root_sid] = {
                'id': root_sid,
                'provider': 'codex',
                'cwd': str(self.workspace),
                'status': 'completed',
                'title': 'Atomic Settlement Test',
            }

        observed_team_status_on_followup_fail = []

        class TrackedFollowupDict(dict):
            def update(self, *args, **kwargs):
                super().update(*args, **kwargs)
                if self.get('status') == 'failed':
                    team_state = (teams.get_team_session(root_sid) or {}).get('state') or {}
                    observed_team_status_on_followup_fail.append(team_state.get('status'))

        def failing_worker(_role, _prompt, _instruction):
            with self.board.lock:
                cur = self.board.followups.get(root_sid)
                if cur is not None and not isinstance(cur, TrackedFollowupDict):
                    self.board.followups[root_sid] = TrackedFollowupDict(cur)
            raise RuntimeError('simulated step failure')

        team_orchestrator.start_team_turn(
            self.board, root_sid, prompt='触发失败', worker_executor=failing_worker,
        )

        settled = _wait_until(
            lambda: (
                not team_orchestrator.is_team_run_active(root_sid)
                and (self.board.followups.get(root_sid) or {}).get('status') == 'failed'
                and not any(
                    t.name.startswith(f'team-orch-{root_sid[:8]}') and t.is_alive()
                    for t in threading.enumerate()
                )
            ),
            timeout=5.0,
        )
        self.assertTrue(settled)
        self.assertEqual(observed_team_status_on_followup_fail, ['failed'])
        final_team_state = (teams.get_team_session(root_sid) or {}).get('state') or {}
        self.assertEqual(final_team_state.get('status'), 'failed')
        self.assertIn('simulated step failure', final_team_state.get('last_error') or '')

    def test_confirmed_idle_empty_antigravity_reply_raises_expected_error_in_role_attempt(self):
        root_sid = 'empty-role-attempt-root'
        worker_sid = 'empty-role-attempt-worker'
        teams.enable_team_session(root_sid, teams.daily_dev_preset(), virtual_root=True)
        info = teams.get_team_session(root_sid)
        team_cfg = info['config']
        role = {
            'id': 'architect', 'name': '架构师', 'mention': 'arch',
            'host': 'antigravity', 'model': '', 'effort': '', 'permission_mode': 'read_only',
        }
        with self.board.lock:
            self.board.sessions[root_sid] = {
                'id': root_sid,
                'provider': 'codex',
                'cwd': str(self.workspace),
                'status': 'running',
            }
            self.board.sessions[worker_sid] = {
                'id': worker_sid,
                'provider': 'antigravity',
                'endpoint': 'antigravity_app',
                'native_session_id': 'conv-empty-1',
                'cwd': str(self.workspace),
                'status': 'completed',
                'last_event': 'host_idle_verified',
            }
            self.board.followups[worker_sid] = {
                'status': 'completed',
                'transport': 'app_sidecar',
            }

        orig_extract = team_orchestrator._extract_latest_assistant_reply

        def fast_extract(*args, **kwargs):
            kwargs.setdefault('flush_wait', 0.0)
            return orig_extract(*args, **kwargs)

        idle_probe = {
            'known': True,
            'running': False,
            'idle': True,
            'status_unknown': False,
            'tail_awaiting_reply': False,
            'has_transcript': True,
        }
        from tatai.hosts.antigravity.transcript import read_antigravity_transcript
        transcript = self.root / 'transcript_full.jsonl'
        transcript.write_text(''.join(json.dumps(record) + '\n' for record in [
            {'type': 'USER_INPUT', 'source': 'USER_EXPLICIT', 'content': 'Analyze'},
            {'type': 'PLANNER_RESPONSE', 'source': 'MODEL',
             'tool_calls': [{'name': 'run_command', 'args': {'CommandLine': 'git status'}}]},
            {'type': 'GENERIC', 'source': 'MODEL', 'status': 'DONE', 'content': 'Tool output'},
        ]))
        with patch.object(team_orchestrator, 'ANTIGRAVITY_EMPTY_REPLY_REVERIFY_TIMEOUT', 10.0), \
             patch.object(team_orchestrator, 'ANTIGRAVITY_EMPTY_REPLY_POLL_INTERVAL', 0.01), \
             patch.object(team_orchestrator, 'ANTIGRAVITY_EMPTY_REPLY_PROBE_INTERVAL', 0.02), \
             patch.object(team_orchestrator, 'ANTIGRAVITY_EMPTY_REPLY_CONFIRM_IDLE_POLLS', 3), \
             patch.object(team_orchestrator, '_await_worker_completion', return_value=None), \
             patch.object(team_orchestrator, '_extract_latest_assistant_reply', side_effect=fast_extract), \
             patch.object(team_orchestrator, 'read_raw_host_transcript', read_antigravity_transcript), \
             patch.object(antigravity_sessions, 'find_transcript', return_value=transcript), \
             patch('tatai.hosts.antigravity.transcript.cli_continuations.get', return_value=None), \
             patch.object(antigravity_sessions, 'probe_conversation_status', return_value=idle_probe, create=True), \
             patch.object(team_orchestrator, '_launch_or_resume_antigravity_worker', return_value=(worker_sid, 0, 'app')), \
             patch.object(team_orchestrator, '_notify_role_delegation'):
            with self.assertRaisesRegex(RuntimeError, '执行结束但未返回任何有效内容'):
                team_orchestrator._execute_role_attempt(
                    self.board, root_sid, team_cfg, role, '请检查',
                    stop_event=Event(),
                )


if __name__ == '__main__':
    unittest.main()
