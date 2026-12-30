"""Team list projections and production-scale Feishu scanner regressions."""
from collections import Counter
from contextlib import closing
import json
from pathlib import Path
from queue import Queue
import sqlite3
import sys
import tempfile
from threading import RLock, Thread
from types import MappingProxyType, SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

from tatai import paths, storage
from tatai.core import teams
from tatai.hosts.claude.state import claude_waits
from tatai.integrations.channel import Delivery
from tatai.integrations.feishu import service as feishu_service
from tatai.integrations.feishu.service import FeishuService
from tatai.storage.conn_pool import _PooledConnectionProxy, close_pooled_connections
from tatai.storage.wal_keeper import close_wal_keeper


class TeamsProjectionAndFeishuTests(unittest.TestCase):
    def setUp(self):
        self.data = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(paths, 'DATA_DIR', self.data))
        self.addCleanup(teams._invalidate_cache)
        self.addCleanup(close_wal_keeper, self.data)
        self.addCleanup(close_pooled_connections, self.data)
        teams._invalidate_cache()
        teams.ensure_seeded()
        self.config = teams.daily_dev_preset()
        self.coordinator = teams.coordinator_role_id(self.config)
        self.sids = [f'00000000-0000-4000-8000-{i:012d}' for i in range(310)]
        self.active = frozenset(self.sids[:5])
        self.now = 1_765_300_000.0
        self.configs = {}
        self.states = {}
        with closing(teams._open_db(write=True)) as conn, conn:
            conn.execute('BEGIN IMMEDIATE')
            for i, sid in enumerate(self.sids):
                config = dict(self.config, description=f'Team {i}')
                snapshot = teams._session_config_snapshot(conn, config) if i % 2 == 0 else config
                state = {
                    'enabled': i < 306,
                    'status': 'running' if sid in self.active else 'completed',
                    'active_role_id': self.coordinator,
                    'sticky_role_id': self.coordinator,
                    'final_gate_state': {'status': 'ready', 'round': 2, 'private_detail': f'detail-{i}'},
                    'persisted_marker': i,
                }
                self.configs[sid] = json.dumps(snapshot)
                self.states[sid] = json.dumps(state)
            conn.executemany('INSERT INTO team_sessions VALUES(?, ?, ?, 1)', [
                (sid, self.configs[sid], self.states[sid]) for sid in self.sids
            ])
            conn.executemany(
                'INSERT INTO team_workers(root_session_id, role_id, worker_session_id, provider, created_at, updated_at) '
                'VALUES(?, ?, ?, ?, 1, 1)',
                [(sid, self.coordinator, f'worker-{i}', 'codex') for i, sid in enumerate(self.sids)],
            )

    def test_cold_projection_batches_sql_and_warm_lists_bypass_detail_cache(self):
        execute = _PooledConnectionProxy.execute
        with patch.object(_PooledConnectionProxy, 'execute', autospec=True, side_effect=execute) as sql:
            projection = teams.all_team_summaries()
            reads = [call.args[1] for call in sql.call_args_list if call.args[1].startswith('SELECT')]
            self.assertEqual(len(projection), 310)
            self.assertIsInstance(projection, MappingProxyType)
            self.assertEqual(sum(entry['enabled'] for entry in projection.values()), 306)
            for table in ('team_sessions', 'team_presets', 'team_workers', 'team_meta'):
                self.assertEqual(sum(f'FROM {table}' in query for query in reads), 2 if table == 'team_meta' else 1, reads)
            self.assertTrue(all('WHERE root_session_id' not in query for query in reads))
            sql.reset_mock()
            for sid, entry in projection.items():
                self.assertIs(teams.team_list_entry(sid), entry)
                self.assertEqual(teams.public_session_info(sid, slim=True), entry['public'])
            sql.assert_not_called()
        self.assertEqual(teams.cache_stats()['team_sessions'], 0)
        self.assertEqual(teams.active_team_session_ids(), self.active)

        for i, sid in enumerate(self.sids):
            details = teams.get_team_session(sid)
            entry = projection[sid]
            self.assertEqual(entry['public'], teams.serialize_team_session(details, slim=True))
            self.assertEqual(entry['coordinator_role_id'], teams.coordinator_role_id(details['config']))
            self.assertEqual(entry['coordinator_worker_sid'], teams.coordinator_worker_sid(details))
            self.assertEqual(entry['worker_sids'], (f'worker-{i}',))
            if entry['public'] is not None:
                self.assertTrue({'final_gate', 'research_route', 'acceptance_items'}.isdisjoint(entry['public']))
                self.assertTrue(all('prompt' not in role for role in entry['public']['roles']))
                self.assertNotIn('private_detail', entry['public']['final_gate_state'])

        sid = self.sids[0]
        owned = teams.public_session_info(sid, slim=True)
        owned['roles'].clear()
        self.assertTrue(teams.team_summary_info(sid)['roles'])
        self.assertIsNone(teams.team_list_entry('missing'))

    def test_single_team_writes_preserve_other_entries_and_track_active_state(self):
        sid = self.sids[0]
        active = set(teams.active_team_session_ids())
        original = teams.all_team_summaries()
        unrelated = {self.configs[other] for other in self.sids[1:]} | {self.states[other] for other in self.sids[1:]}
        execute = _PooledConnectionProxy.execute
        with patch.object(teams.json, 'loads', wraps=json.loads) as parse, \
             patch.object(_PooledConnectionProxy, 'execute', autospec=True, side_effect=execute) as sql:
            for change, expected in (
                ({'status': 'completed'}, False),
                ({'checkpoint': {'checkpoint_id': 'cp'}}, True),
                ({'checkpoint': None, 'stage_duration_notice': {'notice_id': 'notice'}}, True),
                ({'active_worker_sid': 'active-worker', 'stage_duration_notice': None}, True),
                ({'active_worker_sid': None, 'active_roles': [self.coordinator]}, True),
                ({'enabled': False}, False),
                ({'enabled': True, 'active_roles': [], 'status': 'paused_checkpoint'}, True),
                ({'status': 'completed'}, False),
            ):
                teams.update_team_state(sid, **change)
                if expected:
                    active.add(sid)
                else:
                    active.discard(sid)
                self.assertEqual(teams.active_team_session_ids(), frozenset(active))
                public = teams.team_summary_info(sid)
                if change.get('enabled') is False:
                    self.assertIsNone(public)
                else:
                    for key in change.keys() & {'status', 'checkpoint', 'stage_duration_notice', 'active_worker_sid', 'active_roles'}:
                        self.assertEqual(public[key], change[key])

            teams.bind_worker_session(sid, self.coordinator, 'replacement-worker', 'codex')
            current = teams.all_team_summaries()
            self.assertEqual(current[sid]['coordinator_worker_sid'], 'replacement-worker')
            self.assertEqual(current[sid]['worker_sids'], ('replacement-worker',))
            parse_count = parse.call_count
            teams.append_ledger_entry(sid, 'user', 'append only')
            self.assertIs(teams.all_team_summaries(), current)
            self.assertEqual(parse.call_count, parse_count)

        self.assertTrue(all(current[other] is original[other] for other in self.sids[1:]))
        self.assertEqual(original[sid]['public']['status'], 'running')
        self.assertEqual(original[sid]['worker_sids'], ('worker-0',))
        self.assertTrue(unrelated.isdisjoint(call.args[0] for call in parse.call_args_list))
        selects = [call.args[1] for call in sql.call_args_list if call.args[1].startswith('SELECT')]
        self.assertFalse(any('FROM team_sessions' in query and 'WHERE root_session_id=?' not in query for query in selects))
        self.assertFalse(any('FROM team_meta' in query and "key='__sessions_rev__'" not in query for query in selects))
        self.assertEqual(teams.cache_stats()['team_sessions'], 0)

    def test_external_wal_changes_refresh_both_indexes(self):
        sid, other = self.sids[0], self.sids[20]
        original = teams.all_team_summaries()
        self.assertEqual(teams.active_team_session_ids(), self.active)
        with closing(sqlite3.connect(teams._db_file(), isolation_level=None)) as external:
            external.execute('BEGIN IMMEDIATE')
            external.executemany('UPDATE team_sessions SET state_json=? WHERE root_session_id=?', [
                (json.dumps({'status': 'completed'}), sid),
                (json.dumps({'status': 'running'}), other),
            ])
            external.execute('UPDATE team_workers SET worker_session_id=? WHERE root_session_id=?',
                             ('external-worker', other))
            external.commit()
            self.assertEqual(teams.active_team_session_ids(), self.active - {sid} | {other})
            self.assertEqual(teams.team_summary_info(sid)['status'], 'completed')
            self.assertEqual(teams.team_summary_info(other)['status'], 'running')
            self.assertEqual(teams.team_list_entry(other)['coordinator_worker_sid'], 'external-worker')
        self.assertEqual(original[sid]['public']['status'], 'running')
        self.assertEqual(teams.cache_stats()['team_sessions'], 0)

    def test_legacy_catalog_is_seeded_without_evicting_details(self):
        legacy = self.data / 'legacy'
        self.addCleanup(close_wal_keeper, legacy)
        self.addCleanup(close_pooled_connections, legacy)
        sid = self.sids[0]
        teams.get_team_session(sid)
        details = teams._team_session_cache['entries']
        with closing(teams._open_db(legacy, write=True)) as conn:
            conn.execute('INSERT INTO team_sessions VALUES(?, ?, ?, 1)',
                         (sid, self.configs[sid], self.states[sid]))

        public = teams.team_summary_info(sid, legacy)
        self.assertEqual(public['status'], 'running')
        self.assertIs(teams._team_session_cache['entries'], details)
        self.assertEqual(tuple(details), (sid,))
        self.assertEqual(teams._team_summary_cache['seeded_fp'], teams._db_fingerprint(teams._db_file(legacy)))
        with closing(teams._open_db(legacy)) as conn:
            self.assertTrue(teams._REQUIRED_SEED_MARKERS <= teams._applied_seed_markers(conn))

    def make_service(self):
        board = SimpleNamespace(lock=RLock(), sessions={}, followups={}, server_port=51234)
        # An indexed board can independently report running single-model sessions.
        board.active_session_ids = lambda **kwargs: frozenset()
        callbacks = []

        def subscribe(callback):
            callbacks.append(callback)
            return lambda: callbacks.remove(callback)

        board.add_session_observer = subscribe
        for sid in self.sids:
            board.sessions[sid] = {
                'session_id': sid, 'status': 'running' if sid in self.active else 'completed',
                'provider': 'codex', 'observed_by_board': True, 'title': sid,
                'created_at': self.now - 3600, 'updated_at': self.now - 3600,
            }
        delivered, updated = [], []

        def deliver(notice, *, idempotency_key=None):
            delivered.append((notice, idempotency_key))
            return Delivery('feishu', f'om_{len(delivered)}')

        service = FeishuService(board, runtime_options={'clock': lambda: self.now})
        service._channel = SimpleNamespace(
            deliver=deliver, update=lambda delivery, notice: updated.append((delivery, notice)),
        )
        service._settings = {'enabled': True, 'categories': {'question': True, 'completion': True, 'error': True}}
        service._running = True
        service._subscribe_observers_locked()
        service.seed_existing()
        return board, service, delivered, updated, callbacks[0]

    def test_five_scans_only_touch_the_five_active_teams(self):
        _, service, delivered, _, _ = self.make_service()
        teams.all_team_summaries()
        teams.all_session_stamp_meta()
        execute = _PooledConnectionProxy.execute
        with patch.object(teams, 'team_summary_info', wraps=teams.team_summary_info) as lookup, \
             patch.object(teams, 'all_team_summaries', wraps=teams.all_team_summaries) as snapshots, \
             patch.object(teams, 'active_team_session_ids', wraps=teams.active_team_session_ids) as active, \
             patch.object(teams, 'get_team_session') as heavy, \
             patch.object(teams.copy, 'deepcopy', wraps=teams.copy.deepcopy) as deep_copy, \
             patch.object(_PooledConnectionProxy, 'execute', autospec=True, side_effect=execute) as sql, \
             patch.object(service, '_load_visible_tasks', wraps=service._load_visible_tasks) as load:
            for i in range(5):
                service.scan_once()
                self.assertEqual(active.call_count, i + 1)
                self.assertEqual(load.call_args.args[0], self.active)
                self.assertEqual(snapshots.call_count, i + 1)
            lookup.assert_not_called()
            heavy.assert_not_called()
            deep_copy.assert_not_called()
            sql.assert_not_called()
        self.assertEqual(delivered, [])
        self.assertEqual(teams.cache_stats()['team_sessions'], 0)

    def test_completed_board_row_with_running_team_does_not_read_or_notify(self):
        board, service, delivered, _, _ = self.make_service()
        sid = self.sids[0]
        board.sessions[sid]['status'] = 'completed'
        summaries = teams.all_team_summaries()
        with patch.object(service, '_read_final_message') as read, \
                patch.object(teams, 'get_team_session') as details:
            service._scan_task_completion(board.sessions[sid], service._settings, service._channel,
                team_summaries=summaries, deploy_records={}, active_watch_sids=set())
        read.assert_not_called()
        details.assert_not_called()
        self.assertEqual(delivered, [])
        self.assertIn(sid, service._state['active_sessions'])

    def test_event_burst_coalesces_all_dirty_ids_and_stop_interrupts_cooldown(self):
        _, service, _, _, notify = self.make_service()
        service.set_runtime_options(scan_interval=60, event_coalesce_interval=0.5)
        scans = Queue()
        cooling = Queue()
        stop_wait = service._stop_event.wait

        def scan(*, blocking=True):
            with service._candidate_lock:
                scans.put(set(service._dirty_candidates))
                service._dirty_candidates.clear()

        def wait(timeout):
            cooling.put(timeout)
            return stop_wait(timeout)

        with (
            patch.object(service, 'scan_once', side_effect=scan),
            patch.object(service._stop_event, 'wait', side_effect=wait),
        ):
            scanner = service._scanner = Thread(target=service._scan_loop, daemon=True)
            scanner.start()
            try:
                self.assertEqual(scans.get(timeout=2), set())
                for sid in self.sids[:50]:
                    notify(sid, 'updated')
                self.assertGreater(cooling.get(timeout=2), 0)
                self.assertEqual(scans.get(timeout=2), set(self.sids[:50]))
                self.assertTrue(scans.empty())

                service.set_runtime_options(event_coalesce_interval=60)
                notify(self.sids[50], 'updated')
                self.assertGreater(cooling.get(timeout=2), 30)
                service.scan_once()
                self.assertEqual(scans.get_nowait(), {self.sids[50]})
            finally:
                service.stop()
            self.assertFalse(scanner.is_alive())
            self.assertTrue(scans.empty())

    def test_completion_reuses_unchanged_ledger_and_checks_next_append(self):
        _, service, delivered, _, _ = self.make_service()
        sid = self.sids[0]
        task = {'session_id': sid, 'status': 'completed', 'created_at': self.now + 1}
        teams.append_ledger_entry(sid, 'user_confirmation', meta={'kind': 'design_confirm_dismissed'})
        with (
            patch.object(teams, 'list_ledger_entries', wraps=teams.list_ledger_entries) as entries,
            patch.object(teams, 'ledger_stamp', side_effect=AssertionError('queried a single ledger stamp')),
            patch.object(service, '_read_final_message', return_value={'text': '方案完成'}),
        ):
            def check_completion():
                service._scan_task_completion(
                    task, service._settings, service._channel, team_pub={'status': 'idle'},
                    team_flags=({sid}, set(), {}), team_stamp_meta=teams.all_session_stamp_meta(),
                    team_ledger_stamps=teams.all_ledger_stamps(), deploy_records={},
                )

            check_completion()
            # Alter the completion key without changing the team's ledger.
            task['last_error'] = '暂缓回执'
            check_completion()
            entries.assert_called_once_with(sid)
            self.assertEqual(delivered, [])
            teams.append_ledger_entry(sid, 'user', text='重新开始')
            task['last_error'] = '后续执行失败'
            check_completion()
            self.assertEqual(entries.call_count, 2)
            self.assertEqual(len(delivered), 1)

    def test_historical_burst_skips_transcripts_and_keeps_recent_completion_keys(self):
        board, service, delivered, _, notify = self.make_service()
        historical_ids = [f'historical-{number}' for number in range(3000)]
        recent_keys = {f'recent-{number}': f'key-{number}' for number in range(500)}
        service._state['last_completion_keys'].update(recent_keys)
        for sid in historical_ids:
            board.sessions[sid] = {
                'session_id': sid, 'status': 'completed', 'created_by_board': True,
                'created_at': self.now - 7200, 'updated_at': self.now - 3600,
            }
            notify(sid, 'updated')

        with (
            patch.object(feishu_service, 'read_transcript') as transcript,
            patch.object(storage, 'save_feishu_state') as save,
            patch.object(service, '_completion_source_sig') as signature,
            patch.object(teams, 'all_session_stamp_meta') as stamp_meta,
            patch.object(teams, 'all_ledger_stamps') as ledger_stamps,
            patch.object(teams, 'runtime_flags', return_value=(set(), set(historical_ids), {})),
        ):
            service.scan_once()
        transcript.assert_not_called()
        save.assert_not_called()
        signature.assert_not_called()
        stamp_meta.assert_not_called()
        ledger_stamps.assert_not_called()
        self.assertEqual(service._state['last_completion_keys'], recent_keys)
        self.assertEqual(service._dirty_candidates, set())
        self.assertEqual(delivered, [])

        sid = historical_ids[0]
        board.sessions[sid].update(status='running', updated_at=self.now + 1)
        notify(sid, 'status')
        service.scan_once()
        self.assertIn(sid, service._state['active_sessions'])
        board.sessions[sid].update(status='completed', updated_at=self.now + 2, turn_id='new-turn')
        notify(sid, 'status')
        with (
            patch.object(service, '_read_final_message', return_value={'text': '已完成新回合'}) as final,
            patch.object(storage, 'save_feishu_state', wraps=storage.save_feishu_state) as save,
            patch.object(service, '_reconcile_resolved_questions', side_effect=lambda *_: save.assert_called_once()),
        ):
            service.scan_once()
            notify(sid, 'updated')
            service.scan_once()
        final.assert_called()
        save.assert_called_once()
        self.assertEqual([notice.kind for notice, _ in delivered], ['completion'])
        self.assertIn(sid, service._state['last_completion_keys'])

    def test_twenty_active_registrations_save_once_even_if_reconciliation_fails(self):
        board, service, _, _, notify = self.make_service()
        active = {f'new-active-{number}' for number in range(20)}
        for sid in active:
            board.sessions[sid] = {'session_id': sid, 'status': 'running', 'created_by_board': True}
            notify(sid, 'status')

        with (
            patch.object(storage, 'save_feishu_state', wraps=storage.save_feishu_state) as save,
            patch.object(service, '_reconcile_resolved_questions', side_effect=RuntimeError('interrupted scan')),
            self.assertRaisesRegex(RuntimeError, 'interrupted scan'),
        ):
            service.scan_once()
        save.assert_called_once()
        stored_state = storage.load_feishu_state(self.data)[feishu_service.STATE_NAMESPACE]
        self.assertTrue(active <= set(stored_state['active_sessions']))
        self.assertFalse(service._scan_lock.locked())

    def test_display_events_do_not_wake_scanner_but_generic_and_routing_events_do(self):
        _, service, _, _, notify = self.make_service()
        sid = self.sids[42]
        for kind in ('app_unread', 'model', 'last_turn_tokens', 'view_ts'):
            notify(sid, kind)
        self.assertEqual(service._dirty_candidates, set())
        self.assertFalse(service._scan_wakeup.is_set())
        for kind in (None, 'updated', 'status', 'title', 'needs_input', 'project_name', 'desktop_local_id'):
            notify(sid, kind)
            self.assertEqual(service._dirty_candidates, {sid})
            self.assertTrue(service._scan_wakeup.is_set())
            service._dirty_candidates.clear()
            service._scan_wakeup.clear()

    def test_transitions_deliver_completion_checkpoint_stage_and_worker_question(self):
        board, service, delivered, updated, notify = self.make_service()
        completed, checkpoint, stage, question = self.sids[:4]
        dirty_only = self.sids[42]
        with patch.object(service, '_read_final_message', return_value={'text': '完成'}), \
             patch.object(service, '_read_question_context', return_value='提问上下文'), \
             patch.object(teams, 'get_team_session') as heavy, \
             patch.object(teams, 'team_summary_info', wraps=teams.team_summary_info) as lookup:
            teams.update_team_state(completed, status='completed')
            board.sessions[completed].update(status='completed', updated_at=self.now)
            # The observer has not fired yet. active_sessions still tracks the just-finished team.
            teams.update_team_state(checkpoint, status='paused_checkpoint', checkpoint={
                'kind': 'design_confirm', 'checkpoint_id': 'design-1', 'feishu_summary': '飞书方案', 'summary': '内部摘要',
            })
            board.sessions[checkpoint].update(status='completed', updated_at=self.now)
            teams.update_team_state(stage, stage_duration_notice={'notice_id': 'stage-1', 'text': '仍在执行'})
            teams.update_team_state(question, active_worker_sid='question-worker')
            board.sessions['question-worker'] = {'provider': 'claude', 'is_team_worker': True, 'status': 'running'}
            ticket = claude_waits(board).open(
                'question-worker', 'question', 120, detail={'questions': [{'question': '继续？', 'options': ['是', '否']}]},
            )
            board.sessions[dirty_only].update(created_at=self.now + 1, updated_at=self.now + 1)
            notify(dirty_only, 'completed')
            service.scan_once()
            lookup.assert_not_called()
            by_kind = Counter(notice.kind for notice, _ in delivered)
            self.assertEqual(by_kind, {'completion': 2, 'confirmation': 1, 'question': 1, 'text': 1})
            self.assertEqual(next(notice.data['summary'] for notice, _ in delivered if notice.kind == 'confirmation'), '飞书方案')
            self.assertIn(f'cfm:checkpoint:{checkpoint}:design-1', {key for _, key in delivered})
            self.assertIn(f'stage_notice:{stage}:stage-1', {key for _, key in delivered})
            self.assertTrue(any(key.startswith(f'done:{completed}:') for _, key in delivered))
            self.assertTrue(any(key.startswith(f'done:{dirty_only}:') for _, key in delivered))

            claude_waits(board).close(ticket['id'])
            teams.update_team_state(checkpoint, status='idle', checkpoint=None)
            teams.append_ledger_entry(checkpoint, 'user_confirmation', meta={
                'kind': 'design_confirm_dismissed', 'checkpoint_id': 'design-1',
            })
            notify(checkpoint, 'completed')
            service.scan_once()
            lookup.assert_not_called()
            self.assertEqual(len(delivered), 5)
            self.assertEqual([notice.data['state'] for _, notice in updated if notice.kind == 'confirmation'], ['cancelled'])
            heavy.assert_not_called()


    def test_external_ledger_domain_and_batch_stamps(self):
        original = teams.all_team_summaries()
        meta = teams.all_session_stamp_meta()
        teams._refresh_cache()
        teams.all_ledger_stamps()
        revision = teams.team_summaries_revision()
        with closing(sqlite3.connect(teams._db_file())) as ext, ext:
            ext.executemany("INSERT INTO team_ledger(root_session_id, entry_kind, text, created_at) VALUES(?, 'user', ?, 1)",
                            [(sid, str(i)) for i, sid in enumerate(self.sids[:10])])
        execute = _PooledConnectionProxy.execute
        with patch.object(_PooledConnectionProxy, 'execute', autospec=True, side_effect=execute) as sql:
            self.assertIs(teams.all_team_summaries(), original)
            self.assertIs(teams.all_session_stamp_meta(), meta)
            teams._refresh_cache()
            incremental = dict(teams.all_ledger_stamps())
            self.assertEqual(teams.team_summaries_revision(), revision)
            self.assertFalse(any('FROM team_sessions' in c.args[1] for c in sql.call_args_list))
        self.assertEqual(incremental[self.sids[0]], teams.ledger_stamp(self.sids[0]))
        teams._ledger_stamp_cache['fingerprint'] = None
        teams._ledger_stamp_cache['max_id'] = None
        self.assertEqual(incremental, dict(teams.all_ledger_stamps()))
        with closing(sqlite3.connect(teams._db_file())) as ext, ext:
            before = teams._sessions_revision(ext)
            ext.execute("UPDATE team_sessions SET state_json=json_set(state_json, '$.status', 'idle') WHERE root_session_id=?", (self.sids[0],))
            self.assertGreater(teams._sessions_revision(ext), before)
        self.assertEqual(teams.all_team_summaries()[self.sids[0]]['public']['status'], 'idle')
        self.assertGreater(teams.team_summaries_revision(), revision)
        self.assertNotIn(self.sids[0], teams.active_team_session_ids())
