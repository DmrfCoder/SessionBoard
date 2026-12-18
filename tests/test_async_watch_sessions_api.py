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

    def watch(self, **overrides):
        payload = {
            'name': '查询守望', 'job_kind': 'async_watch', 'target_kind': 'session_followup',
            'schedule_kind': 'once', 'delay_seconds': 120,
            'target_config': {'session_id': SID, 'prompt': '复用已有查询拉数'},
            'watch_meta': {'summary': '等待查询', 'external_ids': ['query-1'], 'stage': 'query'},
            **overrides,
        }
        return schedule_store.create_job({key: value for key, value in payload.items() if value is not None})

    def sessions(self, **options):
        status, headers, body = self.request(**options)
        return status, headers, json.loads(body)['sessions'] if body else None

    def test_complete_active_and_paused_batch_contract(self):
        job = self.watch()
        schedule_store.record_watch_check(job['job_id'], checked_at=time.time(), excerpt='就绪' * 200)
        other_sid = 'bbbbbbbb-cccc-4ddd-8eee-ffffffffffff'
        self.server.sessions[other_sid] = dict(self.session, session_id=other_sid)
        with patch.object(schedule_store, 'list_watches_by_session', wraps=schedule_store.list_watches_by_session) as batch:
            _, _, rows = self.sessions()
        batch.assert_called_once_with(include_paused=True)
        by_sid = {row['session_id']: row for row in rows}
        self.assertNotIn('async_watches', by_sid[other_sid])
        watch = by_sid[SID]['async_watches'][0]
        self.assertEqual(set(watch), set('job_id name status mode summary external_ids stage root_run_id check_count wakeup_count chain_wakeups max_wakeups interval_seconds next_run_at expires_at last_check_at last_check_excerpt paused_reason paused_by last_error consecutive_failures'.split()))
        self.assertEqual((watch['job_id'], watch['status'], watch['mode'], watch['check_count']),
                         (job['job_id'], 'active', 'relay', 1))
        self.assertEqual(watch['external_ids'], ['query-1'])
        self.assertEqual(len(watch['last_check_excerpt']), 240)
        schedule_store.pause_session_watches(SID, reason='用户追问', paused_by='user_followup')
        _, _, rows = self.sessions()
        paused = next(row for row in rows if row['session_id'] == SID)['async_watches'][0]
        self.assertEqual((paused['status'], paused['paused_reason'], paused['paused_by']),
                         ('paused', '用户追问', 'user_followup'))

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

    def test_active_watch_mutes_rows_without_exposing_watch_details(self):
        self.session['app_unread'] = True
        self.assertTrue(routes.serialize_session_by_id(self.server, SID)['unread'])
        self.watch()
        _, _, guest = self.sessions(kind='share_guest', local=False)
        for row in (
            routes._session_summary_rows(self.server, is_local=True, include_watches=False)[0],
            routes.serialize_session_by_id(self.server, SID),
            guest[0],
        ):
            self.assertFalse(row['unread'])
            self.assertNotIn('async_watches', row)
        self.session['last_error'] = '查询需要处理'
        self.assertTrue(routes.serialize_session_by_id(self.server, SID)['unread'])

    def test_summary_cache_tracks_watch_set_independently_of_session_revision(self):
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

        def attention():
            view = summary.build_summary(self.server)
            return view['unread_count'], view['attention_count']

        self.assertEqual(attention(), (1, 1))
        self.assertIsNotNone(self.server._summary_row_cache)
        job = self.watch()
        with patch.object(summary, '_summary_row_contribution', wraps=summary._summary_row_contribution) as count:
            self.assertEqual(attention(), (0, 0))
        self.assertEqual([call.args[1]['session_id'] for call in count.call_args_list], [SID])
        schedule_store.pause_job(job['job_id'])
        self.assertEqual(attention(), (1, 1))
        schedule_store.resume_job(job['job_id'])
        self.assertEqual(attention(), (0, 0))
        self.session['last_error'] = '查询需要处理'
        self.assertEqual(attention(), (1, 1))
        self.session.pop('last_error')
        schedule_store.delete_job(job['job_id'])
        self.assertEqual(attention(), (1, 1))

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
                                 {'active': 0, 'paused': 0, 'paused_error': 0, 'running': 0})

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


if __name__ == '__main__':
    unittest.main()
