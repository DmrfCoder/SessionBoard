"""Regression coverage for the board signature's team and transcript work."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import copy
import json
import os
from pathlib import Path
import sqlite3
from statistics import median
import sys
import tempfile
from threading import Event, Lock, RLock
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

import cli_continuations
import session_hosts
from tatai import paths
from tatai.core import board as core_board, events, teams
from tatai.storage.stores import WorktreeStore


class EventsSignaturePerfTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data = Path(tmp.name)
        for override in (patch.object(paths, 'DATA_DIR', self.data),
                         patch.object(session_hosts, 'DB', self.data / 'session-hosts.sqlite3')):
            override.start()
            self.addCleanup(override.stop)
        self.board = SimpleNamespace(
            lock=Lock(), sessions={}, rollout_paths={}, followups={},
            worktree_store=WorktreeStore(self.data),
        )

    def add_session(self, sid, **fields):
        self.board.sessions[sid] = dict(session_id=sid, status='completed', **fields)
        path = self.data / f'{sid}.jsonl'
        path.write_text('first', encoding='utf-8')
        self.board.rollout_paths[sid] = str(path)
        return path

    def use_tracked_board(self):
        board = core_board.Board.__new__(core_board.Board)
        vars(board).update(vars(self.board))
        board.lock = RLock()
        board.events = core_board._BoardEventStreams()
        board.event_seq = 0
        board.sessions = core_board._TrackedSessionsMap(board.sessions, lock=board.lock)
        board._init_event_tracking()
        self.board = board

    def test_signature_is_order_independent_without_json_encoding(self):
        self.add_session('root', active_subagents=[{'id': 'child', 'details': {'b': 2, 'a': 1}}])
        with patch('json.dumps', side_effect=AssertionError('signature encoded JSON')) as dumps:
            first = events.board_signature(self.board)
            subs = self.board.sessions['root']['active_subagents']
            subs[0] = {'details': {'a': 1, 'b': 2}, 'id': 'child'}
            self.assertEqual(events.board_signature(self.board), first)
            subs[0]['details']['a'] = 2
            self.assertNotEqual(events.board_signature(self.board), first)
            dumps.assert_not_called()

    def test_integrator_polling_reuses_history_but_detects_edits_and_live_fields(self):
        from tatai.web.handlers import worktree
        snapshots = events._SignatureCache()
        historical = [{'run_session_id': None, 'detail': {'message': str(i)}} for i in range(100)]
        snapshot = {'worktrees': [], 'repo_integrators': [object()]}
        state = {'batches': historical, 'events': [{'text': 'original'}], 'pending': True,
                 'pending_deploy_count': 0, 'queue_blocker': 'busy'}

        def views(*args, **kwargs):
            return [dict(session_id='integrator', is_repo_integrator=True, status='completed',
                         integrator=copy.deepcopy(state))]

        def stamp():
            deployments, conflicts, integrators, *_ = events._worktree_signature_inputs(
                self.board, snapshots, worktree, tracked=False,
            )
            return events.content_stamp(self.board, integrators['integrator'],
                                        deploy_records=deployments, conflict_records=conflicts)

        with patch.object(events, '_worktree_snapshot', side_effect=lambda *_: snapshot), \
             patch('tatai.core.worktree_integrator.integrator_session_views', side_effect=views), \
             patch('tatai.core.worktree_integrator.hidden_session_ids', return_value=set()), \
             patch.object(events, '_integrator_history', wraps=events._integrator_history) as digest:
            first = stamp()
            self.assertEqual(stamp(), first)
            digest.assert_called_once()
            state['queue_blocker'] = 'available'
            live = stamp()
            self.assertNotEqual(live, first)
            digest.assert_called_once()
            historical[0]['detail']['message'] = 'history edited'
            snapshot = dict(snapshot)
            edited = stamp()
            self.assertNotEqual(edited, live)
            self.assertEqual(digest.call_count, 2)
            state['events'][0]['text'] = 'event edited'
            snapshot = dict(snapshot)
            self.assertNotEqual(stamp(), edited)
            self.assertEqual(digest.call_count, 3)

    def test_default_content_stamp_reuses_worktree_record_maps(self):
        from tatai.web.handlers import worktree
        self.add_session('root')
        store = self.board.worktree_store
        task = self.board.sessions['root']
        with patch.object(store, 'list_worktrees', side_effect=AssertionError('bypassed snapshot')), \
             patch.object(store, 'read_snapshot', wraps=store.read_snapshot) as load, \
             patch.object(worktree, 'deployment_records', wraps=worktree.deployment_records) as deploy:
            first = events.content_stamp(self.board, task)
            self.assertEqual(events.content_stamp(self.board, task), first)
            load.assert_called_once()
            deploy.assert_called_once()

    def test_team_stamp_cache_is_immutable_and_tracks_external_wal_updates(self):
        cfg = teams.validate_team_config(dict(teams.daily_dev_preset(), id='test-template'))
        teams.save_catalog({'presets': [cfg]})
        teams.enable_team_session('root', cfg)
        teams.enable_team_session('other', cfg)
        with patch.object(teams, '_open_db', wraps=teams._open_db) as open_db:
            original = teams.all_session_stamp_meta()
            self.assertEqual(set(original), {'root', 'other'})
            self.assertEqual(original['root'], (True, 'idle', None, cfg['mode'], cfg['coordinator_role'], 'lead'))
            self.assertIs(teams.session_stamp_meta('root'), original['root'])
            self.assertIsNone(teams.session_stamp_meta('missing'))
            with self.assertRaises(TypeError):
                original['root'] = None
            open_db.assert_called_once_with(None, write=False)

        preset = dict(cfg, mode='pipeline', coordinator_role='coder')
        with closing(sqlite3.connect(self.data / 'teams.sqlite3')) as db, db:
            raw = db.execute('SELECT state_json FROM team_sessions WHERE root_session_id=?', ('root',)).fetchone()[0]
            state = dict(json.loads(raw), status='running', active_worker_sid='worker')
            db.execute('UPDATE team_sessions SET state_json=? WHERE root_session_id=?', (json.dumps(state), 'root'))
            db.execute('UPDATE team_presets SET spec_json=? WHERE preset_id=?', (json.dumps(preset), cfg['id']))

        self.assertEqual(teams.session_stamp_meta('root'), (True, 'running', 'worker', 'pipeline', 'coder', 'coder'))
        self.assertEqual(teams.session_stamp_meta('other'), (True, 'idle', None, 'pipeline', 'coder', 'coder'))
        self.assertEqual(original['root'][:3], (True, 'idle', None))

    def test_get_team_session_borrowed_reference_avoids_deepcopy(self):
        teams.enable_team_session('root', teams.daily_dev_preset())
        with patch.object(copy, 'deepcopy', side_effect=AssertionError('borrowed team data was copied')):
            borrowed = teams.get_team_session('root', allow_migration=False, copy_result=False)
            self.assertIsNotNone(borrowed)
            with patch.object(teams, '_open_db', side_effect=AssertionError('cache hit reopened the database')):
                self.assertIs(teams.get_team_session('root', allow_migration=False, copy_result=False), borrowed)
        owned = teams.get_team_session('root')
        self.assertEqual(owned, borrowed)
        owned['config']['roles'][0]['name'] = 'only this copy changes'
        self.assertNotEqual(owned['config']['roles'][0]['name'], borrowed['config']['roles'][0]['name'])

    def test_signature_does_not_copy_team_data_and_follows_worker_and_cli_files(self):
        self.add_session('root')
        visible = self.add_session('ordinary')
        worker = self.add_session('worker', is_team_worker=True)
        native_id = '22222222-2222-4222-8222-222222222222'
        chain = cli_continuations.bind_child('worker', 'codex', native_id)['cli_chain']
        continuation = self.add_session(chain[0]['child_session_id'])
        self.board.rollout_paths[native_id] = str(continuation)
        teams.enable_team_session('root', teams.daily_dev_preset(), bind_role_id='lead',
                                  bind_worker_sid='worker', bind_provider='codex')
        teams.update_team_state('root', status='running', active_worker_sid='worker')

        with (
            patch.object(copy, 'deepcopy', side_effect=AssertionError('signature used deepcopy')),
            patch.object(teams, 'get_team_session', side_effect=AssertionError('signature loaded a full team')),
        ):
            signature = events.board_signature(self.board)
            self.assertEqual(events.board_signature(self.board), signature)
            for path in (visible, worker, continuation):
                with self.subTest(path=path.name):
                    path.write_text('updated transcript output', encoding='utf-8')
                    changed = events.board_signature(self.board)
                    self.assertNotEqual(changed, signature)
                    signature = changed

    def test_hidden_idle_transcripts_are_only_probed_when_they_become_relevant(self):
        hidden = self.add_session('hidden', is_team_worker=True)
        task = self.board.sessions['hidden']
        stat = os.stat

        def traced_stat(path, *args, **kwargs):
            if isinstance(path, (str, os.PathLike)) and os.fspath(path) == str(hidden):
                probes.append(path)
            return stat(path, *args, **kwargs)

        probes = []
        with patch.object(os, 'stat', side_effect=traced_stat):
            before = events.board_signature(self.board)
            hidden.write_text('idle native edit', encoding='utf-8')
            self.assertEqual(events.board_signature(self.board), before)
            self.assertEqual(probes, [])

            task['updated_at'] = 100
            self.assertNotEqual(events.board_signature(self.board), before)
            self.assertEqual(probes, [])
            for changes in ({'status': 'running'}, {'status': 'launching'}, {'status_pending': True},
                            {'is_team_worker': False}):
                with self.subTest(changes=changes), patch.dict(task, changes):
                    probes.clear()
                    before = events.board_signature(self.board)
                    hidden.write_text(hidden.read_text(encoding='utf-8') + '!', encoding='utf-8')
                    self.assertNotEqual(events.board_signature(self.board), before)
                    self.assertEqual(probes, [str(hidden), str(hidden)])

            self.board.followups['hidden'] = {'status': 'waiting_relay'}
            probes.clear()
            events.board_signature(self.board)
            self.assertEqual(len(probes), 1)
            self.board.followups.clear()
            with patch.object(events.followup_outbox, 'unlanded_stamps', return_value={'hidden': (1, 123.0, 'digest')}):
                events.board_signature(self.board)
            self.assertEqual(len(probes), 2)

    def test_worktree_snapshot_extends_the_existing_view_tuple(self):
        view = events.worktree_view_snapshot(self.board, session_id='root')
        self.assertEqual(view[:5], events.worktree_view_inputs(self.board, session_id='root'))
        snapshot = view[5]
        self.assertIsNotNone(snapshot)
        self.assertIs(view[0], snapshot['worktrees'])
        self.assertIs(events.worktree_view_snapshot(self.board)[5], snapshot)

    def test_4000_cold_and_five_hot_sessions_do_not_scan_history_on_warm_ticks(self):
        self.check_incremental_signature_budget(4000)

    def test_4725_session_signature_budget(self):
        self.check_incremental_signature_budget(4720)

    def check_incremental_signature_budget(self, cold_count):
        now = time.time()
        for index in range(cold_count):
            self.add_session(f'cold-{index}', updated_at=now - 1200)
        for index in range(5):
            self.add_session(f'hot-{index}', updated_at=now)
        self.use_tracked_board()
        stat = os.stat
        cold_probes = []
        hot_probes = []

        def trace_stat(path, *args, **kwargs):
            name = os.path.basename(os.fspath(path)) if not isinstance(path, int) else ''
            if name.startswith('cold-'):
                cold_probes.append(name)
            elif name.startswith('hot-'):
                hot_probes.append(name)
            return stat(path, *args, **kwargs)

        with patch.object(os, 'stat', new=trace_stat):
            started = time.perf_counter()
            first = events.board_signature(self.board)
            initial_ms = (time.perf_counter() - started) * 1000
            self.assertEqual(len(cold_probes), cold_count)
            cold_probes.clear()
            hot_probes.clear()
            warm_ms = []
            with patch.object(
                core_board._TrackedSessionsMap, 'items', side_effect=AssertionError('full session traversal'),
            ):
                for _ in range(10):
                    started = time.perf_counter()
                    self.assertEqual(events.board_signature(self.board), first)
                    warm_ms.append((time.perf_counter() - started) * 1000)
                self.assertEqual(cold_probes, [])
                self.assertEqual(len(hot_probes), 50)
                Path(self.board.rollout_paths['hot-0']).write_text('new native content')
                changed = events.board_signature(self.board)
                self.assertNotEqual(changed, first)
                Path(self.board.rollout_paths['cold-0']).write_text('cold content change')
                self.assertEqual(events.board_signature(self.board), changed)
                self.board.mark_event_dirty('cold-0')
                self.assertNotEqual(events.board_signature(self.board), changed)
                self.assertEqual(cold_probes, ['cold-0.jsonl'])
        self.assertLess(median(warm_ms), initial_ms / 5)
        print(f'{cold_count:,} cold + 5 hot: initial {initial_ms:.2f} ms, '
              f'10 warm calls median {median(warm_ms):.3f} ms, 0 cold stats, 50 hot stats')

    def test_unmarked_cold_file_uses_periodic_sweep_and_explicit_hot_marking(self):
        path = self.add_session('cold', updated_at=time.time() - 1200)
        self.use_tracked_board()
        with patch.object(events.time, 'monotonic', return_value=1000) as tick:
            initial = events.board_signature(self.board)
            path.write_text('unmarked external change')
            self.assertEqual(events.board_signature(self.board), initial)
            tick.return_value += events.COLD_SWEEP_INTERVAL
            updated = events.board_signature(self.board)
            self.assertNotEqual(updated, initial)
            self.board.mark_session_hot('cold')
            self.assertEqual(events.board_signature(self.board), updated)
            path.write_text('native edit while explicitly hot')
            self.assertNotEqual(events.board_signature(self.board), updated)

    def test_cold_row_status_metadata_and_removal_observer_changes(self):
        path = self.add_session('cold', updated_at=time.time() - 1200)
        self.use_tracked_board()
        initial = events.board_signature(self.board)
        with self.board.lock:
            self.board.sessions['cold']['status_pending'] = True
        pending = events.board_signature(self.board)
        self.assertNotEqual(initial, pending)
        path.write_text('pending cold session is now active')
        writing = events.board_signature(self.board)
        self.assertNotEqual(pending, writing)
        with self.board.lock:
            self.board.sessions['cold']['status_pending'] = False
            self.board.custom_titles['cold'] = 'new title'
        titled = events.board_signature(self.board)
        self.assertNotEqual(writing, titled)
        with self.board.lock:
            self.board.custom_titles['cold'] = 'renamed again'
        renamed = events.board_signature(self.board)
        self.assertNotEqual(titled, renamed)
        with self.board.lock:
            self.board.sessions.pop('cold')
        snapshot = {}
        self.assertNotEqual(events.board_signature(self.board, transcript_snapshot=snapshot), renamed)
        self.assertEqual(snapshot, {})

    def test_active_deployment_reuses_cold_child_stamp_until_child_changes(self):
        now = time.time()
        self.add_session('parent', updated_at=now - 1200)
        child = self.add_session('deploy-child', updated_at=now - 1200)
        self.use_tracked_board()
        self.board.worktree_store.create_worktree(
            'parent', repo_root=str(self.data), worktree_path=str(self.data / 'checkout'),
            branch_name='isolated', base_ref='main', base_commit='head', host='codex',
            managed_by_tower=True, status='active',
            meta={'deploy_handoff': {'state': 'queued', 'deploy_session_id': 'deploy-child', 'at': now}},
        )
        before = events.board_signature(self.board)
        snapshot = {}
        with patch.object(events, 'transcript_file_stamp', wraps=events.transcript_file_stamp) as probe:
            self.assertEqual(events.board_signature(self.board), before)
            self.assertNotIn(str(child), [call.args[0] for call in probe.call_args_list])
            child.write_text('cold child received new native output')
            self.board.bump_event_seq('deploy-child')
            self.assertNotEqual(events.board_signature(self.board, transcript_snapshot=snapshot), before)
            self.assertEqual([call.args[0] for call in probe.call_args_list].count(str(child)), 1)
        self.assertEqual(set(snapshot), {'parent'})

    def test_cold_team_ledger_change_invalidates_the_visible_root(self):
        self.add_session('root', updated_at=time.time() - 1200)
        self.use_tracked_board()
        teams.enable_team_session('root', teams.daily_dev_preset())
        before = events.board_signature(self.board)
        teams.append_ledger_entry('root', 'spec', 'new specification')
        with patch.object(core_board._TrackedSessionsMap, 'items', side_effect=AssertionError('full session traversal')):
            after = events.board_signature(self.board)
            self.assertNotEqual(before, after)
            self.assertEqual(events.board_signature(self.board), after)

    def test_concurrent_signature_readers_do_not_lose_a_dirty_row_during_probing(self):
        self.add_session('cold', updated_at=time.time() - 1200)
        self.add_session('hot', updated_at=time.time())
        self.use_tracked_board()
        before = events.board_signature(self.board)
        entered, release = Event(), Event()
        content_stamp = events.content_stamp

        def blocked_stamp(board, task, **kwargs):
            if task['session_id'] == 'hot' and not entered.is_set():
                entered.set()
                if not release.wait(3):
                    raise AssertionError('probe did not resume')
            return content_stamp(board, task, **kwargs)

        with patch.object(events, 'content_stamp', side_effect=blocked_stamp), ThreadPoolExecutor(2) as pool:
            first = pool.submit(events.board_signature, self.board)
            try:
                self.assertTrue(entered.wait(3))
                with self.board.lock:
                    self.board.sessions['cold']['app_unread'] = True
                self.assertTrue(self.board.event_wake.is_set())
                second = pool.submit(events.board_signature, self.board)
            finally:
                release.set()
            self.assertEqual(first.result(timeout=3), before)
            after = second.result(timeout=3)
        self.assertNotEqual(after, before)
        self.assertEqual(events.board_signature(self.board), after)

    def test_periodic_sweep_probes_off_lock_and_keeps_a_concurrent_hot_update(self):
        cold_path = self.add_session('cold', updated_at=time.time() - 1200)
        self.add_session('hot', updated_at=time.time())
        self.use_tracked_board()
        before = events.board_signature(self.board)
        previous_stamp = self.board._signature_cache.host_stamps['cold']
        cold_path.write_text('new transcript data', encoding='utf-8')
        self.board._signature_cache.last_sweep -= events.COLD_SWEEP_INTERVAL
        entered, release = Event(), Event()
        raw_host_stamp = events._raw_host_stamp

        def blocked_probe(board, task, **kwargs):
            if task['session_id'] == 'cold' and not entered.is_set():
                self.assertFalse(board._event_signature_lock.locked())
                entered.set()
                self.assertTrue(release.wait(5))
            return raw_host_stamp(board, task, **kwargs)

        with patch.object(events, '_raw_host_stamp', side_effect=blocked_probe), ThreadPoolExecutor(2) as pool:
            sweep = pool.submit(events.board_signature, self.board)
            try:
                self.assertTrue(entered.wait(3))
                self.assertEqual(pool.submit(events.board_signature, self.board).result(timeout=1), before)
                with self.board.lock:
                    self.board.sessions['hot']['title'] = 'changed during sweep'
            finally:
                release.set()
            after = sweep.result(timeout=5)
        self.assertNotEqual(after, before)
        self.assertNotEqual(self.board._signature_cache.host_stamps['cold'], previous_stamp)
        self.assertEqual(events.board_signature(self.board), after)
        self.board.sessions['hot']['title'] = 'another title'
        self.assertNotEqual(events.board_signature(self.board), after)

    def test_first_signature_waits_for_a_complete_snapshot(self):
        self.add_session('cold', updated_at=time.time() - 1200)
        self.use_tracked_board()
        entered, release = Event(), Event()
        raw_host_stamp = events._raw_host_stamp

        def blocked_probe(board, task, **kwargs):
            if not entered.is_set():
                self.assertTrue(board._event_signature_lock.locked())
                entered.set()
                self.assertTrue(release.wait(5))
            return raw_host_stamp(board, task, **kwargs)

        with patch.object(events, '_raw_host_stamp', side_effect=blocked_probe), ThreadPoolExecutor(2) as pool:
            first = pool.submit(events.board_signature, self.board)
            try:
                self.assertTrue(entered.wait(3))
                second_entered = Event()

                def read():
                    second_entered.set()
                    return events.board_signature(self.board)

                second = pool.submit(read)
                self.assertTrue(second_entered.wait(3))
                self.assertFalse(second.done())
            finally:
                release.set()
            result = first.result(timeout=3)
            self.assertTrue(result)
            self.assertEqual(second.result(timeout=3), result)

    def test_discarded_sweep_restores_consumed_touches_after_invalidation(self):
        self.add_session('cold', updated_at=time.time() - 1200)
        self.add_session('hot', updated_at=time.time() - 1200)
        self.use_tracked_board()
        before = events.board_signature(self.board)
        previous = self.board._signature_cache
        previous.last_sweep -= events.COLD_SWEEP_INTERVAL
        before_revision = previous.board_revision
        self.board.mark_session_hot('cold')
        raw_host_stamp = events._raw_host_stamp
        probed = False

        def invalidate(board, task, **kwargs):
            nonlocal probed
            if not probed:
                probed = True
                self.assertEqual(previous.board_revision, before_revision)
                self.assertNotIn('cold', previous.hot_until)
                with board.lock:
                    board.sessions['hot']['title'] = 'new title'
                    board.mark_session_hot('hot')
                    board.mark_event_dirty()
            return raw_host_stamp(board, task, **kwargs)

        with patch.object(events, '_raw_host_stamp', side_effect=invalidate):
            self.assertEqual(events.board_signature(self.board), before)
        self.assertTrue(self.board._event_full_dirty)
        self.assertEqual(self.board._event_hot_sids, {'cold', 'hot'})
        self.assertNotEqual(events.board_signature(self.board), before)
        self.assertTrue({'cold', 'hot'} <= self.board._signature_cache.hot_until.keys())

    def test_watcher_waits_for_changes_and_adapts_to_activity_and_streams(self):
        self.use_tracked_board()
        waits = []
        updates = iter([False, True, False, False])
        self.board._signature_cache = SimpleNamespace(active=set())

        def signature(_board, *, transcript_snapshot):
            self.board._signature_cache.active = {'root'} if next(updates) else set()
            return 'same'

        def wait(timeout):
            waits.append(timeout)
            if len(waits) == 1:
                return True
            if len(waits) == 2:
                self.board.events.waiting = 1
            if len(waits) == 4:
                self.board._event_stop.set()
            return False

        with patch.object(self.board.event_wake, 'wait', side_effect=wait), \
             patch.object(events, 'replay_pending_spool'), \
             patch.object(events, 'board_signature', side_effect=signature):
            events.watch_board_events(self.board)
        self.assertEqual(waits, [5.0, 0.5, 2.0, 2.0])
        self.assertEqual(self.board.event_seq, 1)

    def test_prewarm_only_selects_three_recent_unarchived_completions(self):
        now = time.time()
        current = {str(i): ('completed', 'new', now - i, False) for i in range(6)}
        current['old'] = ('completed', 'new', now - 900, False)
        current['archived'] = ('completed', 'new', now + 1, True)
        self.assertEqual(events.detect_prewarm_candidates({}, current, max_per_tick=3, now=now), ['0', '1', '2'])
