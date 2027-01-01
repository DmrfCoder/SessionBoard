"""Delivery settlement ordering and queue admission, without host runners or services."""
import ast
from contextlib import ExitStack
from pathlib import Path
import sys
import threading
from types import SimpleNamespace
from unittest.mock import Mock, patch

import unittest
from functools import partial, update_wrapper

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from tatai.core import board as core_board, deploy_queue, dispatch, schedule_store
from tatai.core import team_orchestrator, teams, worktree_integrator
from tatai.web.handlers import followups, worktree

SID = 'settlement-order-test'


def fake_board(events):
    return SimpleNamespace(
        lock=threading.RLock(), sessions={SID: {'session_id': SID, 'provider': 'codex',
            'status': 'running', 'updated_at': 1, 'turn_id': 'turn'}},
        followups={SID: {'status': 'running', 'submitted_at': 1}},
        pending_cli_followups={}, excluded_sessions=set(), read_markers={}, archived_sessions={},
        bump_event_seq=Mock(), notify_scheduler_session_idle=lambda sid: events.append('idle'),
        _persist_queued=False,
    )


def test_team_settlement_tail(outcome, report, waiting, busy, restarted):
    # Execute the actual final settlement block with controlled dependencies. Avoid launching
    # unrelated model runners; AST boundaries ensure reintroducing early idle fails this test.
    source = ast.parse(Path(team_orchestrator.__file__).read_text())
    start = next(n for n in source.body if isinstance(n, ast.FunctionDef) and n.name == 'start_team_turn')
    orchestrate = next(n for n in ast.walk(start) if isinstance(n, ast.FunctionDef) and n.name == '_orchestrate')
    release = max(i for i, n in enumerate(orchestrate.body) if isinstance(n, ast.Try)
                   and any(isinstance(x, ast.Name) and x.id == '_active_runs_lock'
                           for node in n.finalbody for x in ast.walk(node)))
    tail = ast.Module(body=orchestrate.body[release + 1:], type_ignores=[])
    events = []
    board = fake_board(events)
    board.bump_event_seq = lambda: events.append('bump')
    with ExitStack() as stack:
        stack.enter_context(patch.object(deploy_queue, 'ensure_completed_turn_armed',
                                         side_effect=lambda *a, **kw: events.append('arm')))
        stack.enter_context(patch.object(worktree, 'dispatch_ready_worktree_auto_merges',
                                         side_effect=lambda *a: events.append('merge')))
        stack.enter_context(patch.object(worktree_integrator, 'flush_pending_post_deploy_continuations',
                                         side_effect=lambda *a: events.append('flush')))
        stack.enter_context(patch.object(worktree, 'worktree_delivery_busy', return_value=busy, create=True))
        env = dict(board=board, root_session_id=SID, outcome=outcome, gate_warning=False,
                   is_post_deploy_report=report, waiting_for_deploy=waiting, waiting_for_watch=False,
                   is_worktree_conflict=False, turn_read_only=report, req_id='req',
                   _LOG=Mock(), worktree_handlers=worktree, is_team_run_active=lambda sid: restarted,
                   _notify_scheduler_idle=lambda *a: events.append('idle'),
                   _dispatch_next_team_followup=lambda *a: events.append('followup'))
        exec(compile(tail, team_orchestrator.__file__, 'exec'), env)
    assert events[0] == 'bump'
    assert events.index('flush') < events.index('followup')
    if outcome in {'completed', 'awaiting_async'} and not report:
        assert events.index('merge') < events.index('flush')
    if waiting or busy or restarted:
        assert 'idle' not in events
    else:
        assert events[-1] == 'idle'


def test_board_settlement(method, status, preserve, report, waiting, busy):
    events = []
    board = fake_board(events)
    board.pending_cli_followups[SID] = [{'request_id': 'next'}]
    with ExitStack() as stack:
        stack.enter_context(patch.object(core_board.threading, 'Thread',
            side_effect=lambda *a, **kw: SimpleNamespace(start=lambda: events.append('queued'))))
        stack.enter_context(patch.object(core_board, 'persist_observed', side_effect=lambda *a: events.append('persist')))
        stack.enter_context(patch.object(core_board, 'wake_worktree_waiters', side_effect=lambda *a: events.append('wake')))
        stack.enter_context(patch.object(core_board, '_notify_feishu', side_effect=lambda *a: events.append('feishu')))
        stack.enter_context(patch.object(core_board, '_settle_worktree_deploy_report', return_value=(report, waiting)))
        stack.enter_context(patch.object(core_board.cli_continuations, 'root_for_child', return_value=None))
        stack.enter_context(patch.object(core_board.cli_restart_resume, 'clear_inflight_cli_turn'))
        stack.enter_context(patch.object(teams, 'root_for_worker_session', return_value=None))
        stack.enter_context(patch.object(team_orchestrator, 'is_team_run_active', return_value=False))
        stack.enter_context(patch.object(schedule_store, 'session_watch_armed_at', return_value=None))
        stack.enter_context(patch.object(worktree, 'settle_background_periodic_watch'))
        stack.enter_context(patch.object(worktree, 'worktree_delivery_busy', return_value=busy, create=True))
        if method == 'rollout':
            core_board.Board.record_rollout_event(board, SID,
                'task_complete' if status == 'completed' else 'turn_aborted', 2, turn_id='turn')
        else:
            core_board.Board.update_followup(board, SID, status=status, _preserve_task_status=preserve)
    expect_wake = not report and not preserve and (method == 'rollout' or status in {'completed', 'failed'})
    assert ('wake' in events) == expect_wake
    # Preserving task status deliberately bypasses deployment-report settlement.
    expect_idle = not busy and (not waiting or preserve or status == 'canceled')
    assert ('idle' in events) == expect_idle
    if expect_idle:
        assert events[-1] == 'idle'
        assert events.index('persist') < events.index('idle')
        if expect_wake:
            assert events.index('wake') < events.index('idle')
    if 'queued' in events and expect_wake:
        assert events.index('wake') < events.index('queued')
    if 'queued' in events and expect_idle:
        assert events.index('queued') < events.index('idle')


def test_queue_delivery_admission_outside_lock(team, busy, manual, count=1):
    board = fake_board([])
    board.sessions[SID]['status'] = 'completed'
    board.followups.clear()
    head = {'request_id': 'queued', 'prompt': 'followup', 'clean_prompt': 'followup',
            'provider': 'team' if team else 'codex', 'team_turn': team}
    board.pending_cli_followups[SID] = [dict(head, request_id='queued' if i == 0 else f'queued-{i}') for i in range(count)]
    checks = []

    def queue_busy(*args):
        assert not board.lock._is_owned(), 'delivery admission must not acquire locks under board.lock'
        checks.append(SID)
        return busy

    with ExitStack() as stack:
        stack.enter_context(patch.object(worktree, 'worktree_followup_queue_busy', side_effect=queue_busy, create=True))
        stack.enter_context(patch.object(teams, 'is_team_session', return_value=team))
        stack.enter_context(patch.object(teams, 'get_team_session', return_value={'state': {'status': 'idle'}}))
        stack.enter_context(patch.object(team_orchestrator, 'is_team_run_active', return_value=False))
        start = stack.enter_context(patch.object(team_orchestrator, 'start_team_turn'))
        launch = stack.enter_context(patch.object(dispatch, 'launch_cli_followup_spec'))
        stack.enter_context(patch.object(dispatch, 'register_followup_intent'))
        stack.enter_context(patch.object(dispatch.followup_outbox, 'request_status', return_value=None))
        stack.enter_context(patch.object(dispatch.followup_outbox, 'sync_from_followup'))
        stack.enter_context(patch.object(dispatch.cli_restart_resume, 'has_pending_cli_restart_resume', return_value=False))
        stack.enter_context(patch.object(followups, 'refresh_followup_watch_context', side_effect=lambda b, s, spec, **kw: spec))
        dispatch.dispatch_ready_cli_followups(board, send_now=(SID, 'queued') if manual else None)
    admitted = manual or not busy
    assert (start if team else launch).call_count == count * int(admitted)
    assert bool(board.pending_cli_followups.get(SID)) == (not admitted)
    assert bool(checks) == (not manual)
    assert not board._dispatching_cli_followups


def load_tests(loader, tests, pattern):
    suite = unittest.TestSuite()
    def add(fn, *args):
        suite.addTest(unittest.FunctionTestCase(update_wrapper(partial(fn, *args), fn), description=f'{fn.__name__}{args}'))
    for outcome, report in [('completed', False), ('awaiting_async', False), ('completed', True), ('stopped', False)]:
        for waiting, busy, restarted in [(False, False, False), (True, False, False), (False, True, False), (False, False, True)]:
            add(test_team_settlement_tail, outcome, report, waiting, busy, restarted)
    for method, status, preserve, report in [
        ('rollout', 'completed', False, False), ('rollout', 'failed', False, False),
        ('rollout', 'completed', False, True), ('followup', 'completed', False, False),
        ('followup', 'failed', False, False), ('followup', 'canceled', False, False),
        ('followup', 'completed', True, False), ('followup', 'completed', False, True),
    ]:
        for waiting, busy in [(False, False), (True, False), (False, True)]:
            add(test_board_settlement, method, status, preserve, report, waiting, busy)
    for team in [False, True]:
        for busy, manual in [(True, False), (True, True), (False, False)]:
            add(test_queue_delivery_admission_outside_lock, team, busy, manual)
    add(test_queue_delivery_admission_outside_lock, True, False, False, 2)
    return suite
