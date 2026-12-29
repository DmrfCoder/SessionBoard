"""Batch watch enrichment, share privacy and session-list cache invalidation."""
import json
import time
import unittest
from unittest.mock import patch

from tests import test_sessions_cache_perf as cache_fixture
from tatai.core import schedule_store
from tatai.core.board import _EVENT_SESSION_MAPS, _TrackedSessionsMap
from tatai.web import routes, summary

SID = cache_fixture.SID


class AsyncWatchSessionsApiTests(unittest.TestCase):
    # Reuse only the isolated fixture/request helper, not the unrelated test suite.
    setUp = cache_fixture.SessionListCacheTest.setUp
    request = cache_fixture.SessionListCacheTest.request

    def enterContext(self, context):
        result = context.__enter__()
        self.addCleanup(context.__exit__, None, None, None)
        return result

    def watch(self, *, now=None, **overrides):
        payload = {
            'name': '查询守望', 'job_kind': 'async_watch', 'target_kind': 'session_followup',
            'schedule_kind': 'once', 'delay_seconds': 120,
            'target_config': {'session_id': SID, 'prompt': '复用已有查询拉数'},
            'watch_meta': {'summary': '等待查询', 'external_ids': ['query-1'], 'stage': 'query'},
            **overrides,
        }
        return schedule_store.create_job({key: value for key, value in payload.items() if value is not None}, now=now)

    def sessions(self, **options):
        status, headers, body = self.request(**options)
        return status, headers, json.loads(body)['sessions'] if body else None

    def test_complete_active_and_paused_batch_contract(self):
        job = self.watch()
        schedule_store.record_watch_check(job['job_id'], checked_at=time.time(), excerpt='就绪' * 200)
        other_sid = 'bbbbbbbb-cccc-4ddd-8eee-ffffffffffff'
        self.server.sessions[other_sid] = dict(self.session, session_id=other_sid)
        with (
            patch.object(schedule_store, 'list_watches_by_session', wraps=schedule_store.list_watches_by_session) as batch,
            patch.object(schedule_store, 'active_watch_armed_times',
                         side_effect=AssertionError('watch timestamps must come from the batch')),
        ):
            _, _, rows = self.sessions()
        batch.assert_called_once_with(include_paused=True)
        by_sid = {row['session_id']: row for row in rows}
        self.assertNotIn('async_watches', by_sid[other_sid])
        watch = by_sid[SID]['async_watches'][0]
        self.assertEqual(set(watch), set((
            'job_id name status mode summary external_ids stage root_run_id check_count wakeup_count '
            'chain_wakeups max_wakeups interval_seconds next_run_at expires_at chain_expires_at stalled_wakeups '
            'can_extend default_extend_seconds last_check_at last_check_excerpt paused_reason paused_by last_error '
            'consecutive_failures stagnant_last_verdict'
        ).split()))
        self.assertEqual((watch['job_id'], watch['status'], watch['mode'], watch['check_count']),
                         (job['job_id'], 'active', 'relay', 1))
        self.assertEqual(watch['external_ids'], ['query-1'])
        self.assertEqual((watch['chain_expires_at'], watch['max_wakeups'], watch['stalled_wakeups']),
                         (job['created_at'] + 28800, 8, 0))
        self.assertTrue(watch['can_extend'])
        self.assertEqual(watch['default_extend_seconds'], 14400)
        self.assertEqual(len(watch['last_check_excerpt']), 240)
        schedule_store.pause_session_watches(SID, reason='用户追问', paused_by='user_followup')
        _, _, rows = self.sessions()
        paused = next(row for row in rows if row['session_id'] == SID)['async_watches'][0]
        self.assertEqual((paused['status'], paused['paused_reason'], paused['paused_by']),
                         ('paused', '用户追问', 'user_followup'))

    def test_parked_watch_stays_visible_and_can_extend(self):
        job = self.watch(ttl_seconds=60, chain_ttl_seconds=60)
        schedule_store.consume_watch_wakeup(job['job_id'], now=job['expires_at'])
        _, headers, rows = self.sessions()
        parked, = rows[0]['async_watches']
        self.assertEqual((parked['status'], parked['paused_by'], parked['next_run_at']),
                         ('paused', 'limit_expired', None))
        self.assertTrue(parked['can_extend'])
        self.assertIsNone(parked['last_error'])
        schedule_store.extend_watch(job['job_id'], now=job['expires_at'])
        status, _, rows = self.sessions(tag=headers['ETag'])
        self.assertEqual(status, 200)
        active, = rows[0]['async_watches']
        self.assertEqual((active['status'], active['paused_by'], active['max_wakeups']), ('active', None, 14))
        self.assertEqual(active['chain_expires_at'], job['expires_at'] + 14400)

    def test_probe_error_fields_exposed_and_bounded(self):
        job = self.watch()
        with schedule_store._connection(write=True) as conn:
            conn.execute("UPDATE schedule_jobs SET status='paused_error', enabled=0, last_error=?, consecutive_failures=3 WHERE job_id=?",
                         ('SyntaxError:' + 'x' * 300, job['job_id']))
        _, _, rows = self.sessions()
        watch = next(row for row in rows if row['session_id'] == SID)['async_watches'][0]
        self.assertEqual(watch['status'], 'paused_error')
        self.assertEqual(watch['consecutive_failures'], 3)
        self.assertEqual(len(watch['last_error']), 240)
        self.assertTrue(watch['last_error'].startswith('SyntaxError:'))
        empty = routes._serialize_session_watch({})
        self.assertIsNone(empty['last_error'])
        self.assertEqual(empty['consecutive_failures'], 0)

    def test_callback_pending_is_exposed_and_never_hidden_by_active_watch(self):
        job = self.watch()
        pending = dict(job, status='callback_pending', pending_callback={
            'event_id': 'wevt_0123456789abcdef', 'status': 'dead_letter', 'wait_reason': 'checkpoint_blocked',
            'last_error': '等待人工放行', 'excerpt': '审批已完成，等待下发', 'attempt_count': 2, 'max_attempts': 5,
            'needs_confirm_unarchive': False, 'needs_confirm_restore_worktree': True,
            'feishu_notify_status': 'unconfigured',
        })
        self.session['app_unread'] = True
        with patch.object(schedule_store, 'list_watches_by_session', return_value={SID: [job, pending]}):
            _, _, rows = self.sessions()
            row = next(row for row in rows if row['session_id'] == SID)
            self.assertTrue(row['unread'])
            callback = row['async_watches'][1]['pending_callback']
            for key, value in pending['pending_callback'].items():
                self.assertEqual(callback[key], value)
            self.assertFalse(row['async_watches'][1]['can_extend'])
            with patch.object(summary.codex_app, 'relay_connected', return_value=False), \
                 patch.object(summary, 'direct_bridge_available', return_value=False), \
                 patch.object(summary.runtime_updater, 'board_runtime_updater') as updater:
                updater.return_value.summary_block.return_value = {}
                view = summary.build_summary(self.server)
                self.assertEqual(view['attention_count'], 1)
                self.assertEqual(view['unread_count'], 1)
                self.assertEqual(view['active_running_count'], 0)

    def test_share_guest_never_queries_or_exposes_watches(self):
        self.watch()
        self.session['async_watches'] = [{'summary': 'private stale state'}]
        with patch.object(schedule_store, 'list_watches_by_session', side_effect=AssertionError('guest watch query')):
            _, _, rows = self.sessions(kind='share_guest', local=False)
        self.assertNotIn('async_watches', rows[0])

    def test_cache_refreshes_without_event_bumps_for_all_store_changes(self):
        _, headers, rows = self.sessions()
        self.assertNotIn('async_watches', rows[0])
        job = self.watch()
        status, headers, rows = self.sessions(tag=headers['ETag'])
        self.assertEqual(status, 200)
        self.assertEqual(rows[0]['async_watches'][0]['check_count'], 0)
        self.assertEqual(self.sessions(tag=headers['ETag'])[0], 304)
        for action, expected in (
            (lambda: schedule_store.record_watch_check(job['job_id'], checked_at=time.time(), excerpt='new'), 'active'),
            (lambda: schedule_store.pause_session_watches(SID, reason='停止', paused_by='user_stop'), 'paused'),
            (lambda: schedule_store.resume_job(job['job_id']), 'active'),
            (lambda: schedule_store.delete_job(job['job_id']), None),
        ):
            action()
            status, headers, rows = self.sessions(tag=headers['ETag'])
            self.assertEqual(status, 200)
            if expected is None:
                self.assertNotIn('async_watches', rows[0])
            else:
                self.assertEqual(rows[0]['async_watches'][0]['status'], expected)
                self.assertEqual(rows[0]['async_watches'][0]['check_count'], 1)

    def test_store_unavailable_and_explicit_watch_enrichment(self):
        self.watch()
        with patch.object(schedule_store, 'list_watches_by_session', side_effect=OSError('missing storage')):
            _, _, rows = self.sessions()
        self.assertNotIn('async_watches', rows[0])
        rows = routes._session_summary_rows(self.server, is_local=True, include_watches=True)
        self.assertEqual(rows[0]['async_watches'][0]['summary'], '等待查询')

    def test_active_watch_preserves_unread_without_exposing_watch_details(self):
        self.session['app_unread'] = True
        self.assertTrue(routes.serialize_session_by_id(self.server, SID)['unread'])
        self.watch()
        _, _, guest = self.sessions(kind='share_guest', local=False)
        for row in (
            routes._session_summary_rows(self.server, is_local=True, include_watches=False)[0],
            routes.serialize_session_by_id(self.server, SID),
            guest[0],
        ):
            self.assertTrue(row['unread'])
            self.assertNotIn('async_watches', row)
        self.session['last_error'] = '查询需要处理'
        self.assertTrue(routes.serialize_session_by_id(self.server, SID)['unread'])

    def test_summary_cache_tracks_watch_timestamps_independently_of_session_revision(self):
        self.session['app_unread'] = True
        neighbor = 'bbbbbbbb-cccc-4ddd-8eee-ffffffffffff'
        self.server.sessions = _TrackedSessionsMap({
            SID: self.session, neighbor: dict(self.session, session_id=neighbor, app_unread=False),
        })
        self.session = self.server.sessions[SID]
        self.server.sessions.clear_aliases()
        self.server.memory_state_revision = lambda: (
            self.server.sessions.mutation_revision(), (None,) * len(_EVENT_SESSION_MAPS),
        )
        self.server.session_row_revisions = self.server.sessions.row_revisions
        self.stack.enter_context(patch.object(summary.codex_app, 'relay_connected', return_value=False))
        self.stack.enter_context(patch.object(summary, 'direct_bridge_available', return_value=False))
        updater = self.stack.enter_context(patch.object(summary.runtime_updater, 'board_runtime_updater'))
        updater.return_value.summary_block.return_value = {}

        def counts():
            view = summary.build_summary(self.server)
            return view['unread_count'], view['attention_count'], view['active_running_count'], view['running_count']

        self.assertEqual(counts(), (1, 1, 0, 0))
        self.assertIsNotNone(self.server._summary_row_cache)
        now = time.time()
        with patch.object(summary, '_summary_row_contribution', wraps=summary._summary_row_contribution) as count:
            def check_change(expected, *, changed=True):
                self.assertEqual(counts(), expected)
                self.assertEqual([call.args[1]['session_id'] for call in count.call_args_list], [SID] if changed else [])
                count.reset_mock()

            job = self.watch(now=now, dedupe_key='query-1')
            check_change((1, 1, 1, 0))
            schedule_store.pause_job(job['job_id'])
            check_change((1, 1, 0, 0))
            schedule_store.resume_job(job['job_id'])
            check_change((1, 1, 1, 0))

            self.session.update(prompt_at=now + 10, last_activity_at=now + 15)
            check_change((1, 1, 1, 0))
            _, headers, rows = self.sessions()
            watched = next(row for row in rows if row['session_id'] == SID)
            self.assertTrue(watched['unread'])
            self.assertEqual(watched['async_watches'][0]['status'], 'active')
            _, _, guest = self.sessions(kind='share_guest', local=False)
            guest_watch = next(row for row in guest if row['session_id'] == SID)
            self.assertTrue(guest_watch['unread'])
            self.assertNotIn('async_watches', guest_watch)

            schedule_store.record_watch_check(job['job_id'], checked_at=now + 18)
            check_change((1, 1, 1, 0), changed=False)
            rearmed = self.watch(now=now + 20, dedupe_key='query-1')
            self.assertEqual(rearmed['job_id'], job['job_id'])
            check_change((1, 1, 1, 0))
            status, _, rows = self.sessions(tag=headers['ETag'])
            self.assertEqual(status, 200)
            self.assertTrue(next(row for row in rows if row['session_id'] == SID)['unread'])

            self.session.update(prompt_at=now + 30, last_activity_at=now + 35)
            check_change((1, 1, 1, 0))
            schedule_store.delete_job(job['job_id'])
            check_change((1, 1, 0, 0))
            self.watch(now=now + 25)
            check_change((1, 1, 1, 0))

        self.server.read_markers = {SID: now + 35}
        self.assertEqual(counts(), (0, 0, 1, 0))
        _, _, rows = self.sessions()
        self.assertFalse(next(row for row in rows if row['session_id'] == SID)['unread'])

    def test_predicate_serializer_and_summary_watching_count(self):
        self.watch(target_kind='script_check', schedule_kind='interval', delay_seconds=None,
                   interval_seconds=120, script_content='exit 1',
                   target_config={'script_type': 'sh', 'condition': 'exit_zero',
                       'escalate_target': {'target_kind': 'session_followup',
                           'target_config': {'session_id': SID, 'prompt': '拉取结果'}}})
        _, _, rows = self.sessions()
        self.assertEqual(rows[0]['async_watches'][0]['mode'], 'predicate')
        view = routes._serialize_session_watch({'target_kind': 'script_check', 'watch_meta': {}})
        self.assertEqual(view['mode'], 'predicate')
        with patch.object(summary.codex_app, 'relay_connected', return_value=False), \
             patch.object(summary, 'direct_bridge_available', return_value=False), \
             patch.object(summary.runtime_updater, 'board_runtime_updater') as updater:
            updater.return_value.summary_block.return_value = {}
            self.assertEqual(summary.build_summary(self.server)['schedules']['watching'], 1)
            with patch.object(schedule_store, 'summary_counts', side_effect=OSError('missing storage')):
                self.assertEqual(summary.build_summary(self.server)['schedules'],
                                 {'active': 0, 'paused': 0, 'paused_error': 0, 'callback_pending': 0, 'running': 0})

    def test_observe_mode_and_latest_observation_in_sessions(self):
        job = self.watch(target_kind='script_check', schedule_kind='interval', delay_seconds=None,
                         interval_seconds=120, script_content='echo RUNNING',
                         target_config={'script_type': 'sh', 'condition': 'observe', 'escalate_target': {
                             'target_kind': 'session_followup',
                             'target_config': {'session_id': SID, 'prompt': '拉取原结果'},
                         }})
        schedule_store.record_watch_check(job['job_id'], checked_at=time.time(), excerpt='运行中',
                                          meta_updates={'observe_last_state': 'running',
                                                        'observe_last_verdict': 'running'})
        status, _, rows = self.sessions()
        self.assertEqual(status, 200)
        watch = rows[0]['async_watches'][0]
        self.assertEqual((watch['mode'], watch['observe_last_state'], watch['observe_last_verdict']),
                         ('observe', 'running', 'running'))




class PeriodicWatchProjectionTests(unittest.TestCase):
    def job(self):
        return dict(job_id='sched_periodic', job_kind='async_watch', target_kind='session_followup',
                    schedule_kind='interval', status='active', interval_seconds=180,
                    watch_meta=dict(check_count=12, last_check_at=200, last_check_excerpt='审批中',
                                    last_check_request_id='schedule_check', backoff_intervals=[180, 300, 600],
                                    recent_checks=[dict(at=i, summary='等待', outcome='still_waiting',
                                                        request_id=str(i), private='not public') for i in range(15)]))

    def test_public_periodic_fields_and_ring_buffer(self):
        view = routes._serialize_session_watch(self.job())
        self.assertEqual(view['mode'], 'periodic')
        self.assertEqual(view['backoff_intervals'], [180, 300, 600])
        self.assertEqual((view['check_count'], view['last_check_at'], view['last_check_excerpt']), (12, 200, '审批中'))
        self.assertEqual([c['at'] for c in view['recent_checks']], list(range(5, 15)))
        self.assertNotIn('private', view['recent_checks'][0])
        self.assertFalse(view['checking_now'])

    def test_checking_now_exact_request_and_running_state(self):
        for state in ('starting', 'running', 'waiting_session'):
            view = summary.periodic_watch_fields(self.job(), followup=dict(
                status=state, client_request_id='schedule_check'))
            self.assertTrue(view['checking_now'])
        for state, request in (('completed', 'schedule_check'), ('running', 'other')):
            self.assertFalse(summary.periodic_watch_fields(self.job(), followup=dict(
                status=state, client_request_id=request))['checking_now'])
        self.assertTrue(summary.periodic_watch_fields(self.job(), task=dict(
            team=dict(status='running', turn_id='schedule_check')))['checking_now'])

    def test_pre_ack_checking_now_uses_exact_periodic_trigger(self):
        job = self.job()
        fstate = dict(status='running', client_request_id='next_check', system_trigger=dict(
            kind='async_watch', watch_trigger='periodic_check', job_id=job['job_id']))
        self.assertTrue(summary.periodic_watch_fields(job, followup=fstate)['checking_now'])
        fstate['system_trigger']['job_id'] = 'other'
        self.assertFalse(summary.periodic_watch_fields(job, followup=fstate)['checking_now'])

    def test_periodic_verdict_overrides_old_watch_for_direct_and_team(self):
        from tatai.web.handlers import worktree
        for team in (None, dict(enabled=True, last_turn_outcome='awaiting_async')):
            for quiet in (True, False):
                with self.subTest(team=team, quiet=quiet):
                    task = dict(status='completed', prompt_at=200, _periodic_watch_request_id='check',
                                _periodic_watch_verdict=dict(is_periodic=True, request_id='check',
                                                            quiet_noop=quiet, started_at=200),
                                async_watches=[dict(status='active', created_at=100, handoff_at=300)])
                    self.assertEqual(worktree.silent_background_watch_handoff(
                        task, is_background_turn=True, team=team, active_watch=True, watch_armed_at=300), quiet)

    def test_quiet_verdict_is_fail_visible_for_error_question_stop_and_deploy(self):
        from tatai.web.handlers import worktree
        task = dict(status='completed', _periodic_watch_request_id='check',
                    _periodic_watch_verdict=dict(is_periodic=True, request_id='check', quiet_noop=True))
        for fields in (dict(last_error='故障'), dict(needs_input=True), dict(stop_requested=True),
                       dict(_deploy_terminal_notice_unread=True), dict(_conflict_alert_unread=True)):
            self.assertFalse(worktree.silent_background_watch_handoff(
                dict(task, **fields), is_background_turn=True))
        self.assertFalse(worktree.silent_background_watch_handoff(task, is_background_turn=True, has_error=True))

    def test_new_watch_allows_silent_handoff_but_stale_verdict_does_not(self):
        from tatai.web.handlers import worktree
        task = dict(status='completed', prompt_at=200, _periodic_watch_request_id='check',
                    _periodic_watch_verdict=dict(is_periodic=True, request_id='check', quiet_noop=False,
                                                started_at=200),
                    async_watches=[dict(status='active', created_at=210)])
        self.assertTrue(worktree.silent_background_watch_handoff(task, is_background_turn=True))
        task.update(prompt_at=500, async_watches=[])
        task['_periodic_watch_verdict']['quiet_noop'] = True
        self.assertFalse(worktree.silent_background_watch_handoff(task, is_background_turn=True))




class PeriodicTeamSettlementTests(unittest.TestCase):
    from tests.test_watch_unread_precision import WatchUnreadPrecisionTests as _Fixture
    setUp = _Fixture.setUp
    watch = _Fixture.watch

    def test_quiet_team_pass_skips_gate_review_distill_and_preserves_unread(self):
        from tests.test_watch_unread_precision import SID as team_sid
        from tatai.core import schedule_engine, team_orchestrator as orchestrator, teams, turn_triggers, goal_ledger
        from unittest.mock import Mock
        import threading
        job = self.watch()
        self.task['app_unread'] = True
        trigger = turn_triggers.build_async_watch_trigger(
            job, {}, prompt='检查审批状态', context={'watch_trigger': 'periodic_check'})
        worker = Mock(return_value=('<tower-watch-still-waiting summary="审批中"/>', team_sid))
        with patch.object(schedule_engine, 'settle_periodic_watch_turn', create=True,
                          return_value=dict(is_periodic=True, quiet_noop=True, done=False)) as settle, \
             patch.object(orchestrator, '_audit_closing_reply') as gate, \
             patch.object(orchestrator, '_maybe_schedule_async_code_review') as review, \
             patch.object(goal_ledger, 'schedule_distill') as distill:
            orchestrator.start_team_turn(self.board, team_sid, prompt='检查审批状态',
                                         system_trigger=trigger, worker_executor=worker)
            for thread in threading.enumerate():
                if thread.name == f'team-orch-{team_sid[:8]}':
                    thread.join(timeout=6)
                    self.assertFalse(thread.is_alive())
        self.assertEqual(worker.call_count, 1)
        self.assertIn('单角色', worker.call_args.args[2])
        settle.assert_called_once()
        gate.assert_not_called()
        review.assert_not_called()
        distill.assert_not_called()
        state = teams.get_team_session(team_sid)['state']
        self.assertEqual(state['last_turn_outcome'], 'awaiting_async', state.get('last_error'))
        self.assertEqual(self.task['last_activity_at'], self.at)
        self.assertTrue(self.task['app_unread'])

    def test_visible_periodic_team_report_marks_unread_with_old_watch(self):
        from tests.test_watch_unread_precision import SID as team_sid
        from tatai.core import schedule_engine, team_orchestrator as orchestrator, teams, turn_triggers
        from unittest.mock import Mock
        import threading
        job = self.watch()
        trigger = turn_triggers.build_async_watch_trigger(
            job, {}, prompt='检查审批状态', context={'watch_trigger': 'periodic_check'})
        worker = Mock(return_value=('审批通过，已推进下发。', team_sid))
        with patch.object(schedule_engine, 'settle_periodic_watch_turn', create=True,
                          return_value=dict(is_periodic=True, quiet_noop=False, done=False)):
            orchestrator.start_team_turn(self.board, team_sid, prompt='检查审批状态',
                                         system_trigger=trigger, worker_executor=worker)
            for thread in threading.enumerate():
                if thread.name == f'team-orch-{team_sid[:8]}':
                    thread.join(timeout=6)
                    self.assertFalse(thread.is_alive())
        state = teams.get_team_session(team_sid)['state']
        self.assertEqual(state['last_turn_outcome'], 'completed', state.get('last_error'))
        self.assertTrue(self.task['app_unread'])
        self.assertGreater(self.task['last_activity_at'], self.at)




class PeriodicSessionHTTPProjectionTests(unittest.TestCase):
    setUp = AsyncWatchSessionsApiTests.setUp
    request = AsyncWatchSessionsApiTests.request
    sessions = AsyncWatchSessionsApiTests.sessions
    watch = AsyncWatchSessionsApiTests.watch

    def test_session_list_exposes_live_periodic_check_and_recent_history(self):
        job = self.watch()
        periodic = dict(job, schedule_kind='interval', watch_meta=dict(
            check_count=2, last_check_request_id='schedule_live', last_check_at=100,
            last_check_excerpt='审批中', backoff_intervals=[180, 300, 600],
            recent_checks=[dict(at=100, summary='审批中', outcome='still_waiting', request_id='schedule_live')]))
        self.server.followups[SID] = dict(status='running', client_request_id='schedule_live')
        with patch.object(schedule_store, 'list_watches_by_session', return_value={SID: [periodic]}):
            status, _, rows = self.sessions()
        self.assertEqual(status, 200)
        watch = next(row for row in rows if row['session_id'] == SID)['async_watches'][0]
        self.assertEqual(watch['mode'], 'periodic')
        self.assertTrue(watch['checking_now'])
        self.assertEqual(watch['check_count'], 2)
        self.assertEqual(watch['backoff_intervals'], [180, 300, 600])
        self.assertEqual(watch['recent_checks'][0]['summary'], '审批中')


if __name__ == '__main__':
    unittest.main()
