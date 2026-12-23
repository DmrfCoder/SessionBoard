"""Production-scale regression checks for the session list and board signature."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
import gzip
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

import cli_continuations
import session_hosts
from tatai import paths
from tatai.core import board as core_board, dispatch, events, hook_protocol, permissions, team_orchestrator, teams
from tatai.core.approvals.model import DECISIONS, ENDPOINTS
from tatai.hosts import origins, registry
from tatai.storage.conn_pool import close_pooled_connections
from tatai.storage.stores import WorktreeStore
from tatai.storage.wal_keeper import close_wal_keeper
from tatai.web import routes, summary
from tatai.web.auth import Principal
from tatai.web.handler import BaseHandler
from test_sessions_worktree_perf import NonReentrantLock


class SessionsRoutePerfTest(unittest.TestCase):
    def setUp(self):
        self.data = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(paths, 'DATA_DIR', self.data))
        self.enterContext(patch.object(session_hosts, 'DB', self.data / 'session-hosts.sqlite3'))
        self.addCleanup(teams._invalidate_cache)
        self.addCleanup(close_wal_keeper, self.data)
        self.addCleanup(close_pooled_connections, self.data)
        teams._invalidate_cache()

        server = self.server = core_board.Board.__new__(core_board.Board)
        server.lock = threading.RLock()
        server.sessions = core_board._TrackedSessionsMap(lock=server.lock)
        server.worktree_store = WorktreeStore(self.data)
        server.events = core_board._BoardEventStreams()
        server.event_seq = 0
        server.booted_at = 1
        server._init_event_tracking()
        server.remote_summary = server.feishu_summary = lambda: {}
        for name, value in (
            ('backfill_claude_effort', None), ('relay_connected', False), ('claude_status', {}),
            ('antigravity_status', {}), ('codex_project_roots', {}), ('antigravity_mid_turn_bridge_ready', False),
            ('_installed_hosts_map', {'codex': False, 'claude': False, 'antigravity': False}),
            ('load_ui_preferences', {}),
        ):
            self.enterContext(patch.object(routes, name, return_value=value))
        self.enterContext(patch.object(session_hosts, 'status', return_value={}))

    def add_session(self, sid, *, status='completed', **fields):
        self.server.sessions[sid] = {
            'session_id': sid, 'provider': 'codex', 'status': status,
            'created_by_board': True, 'title': sid, 'updated_at': time.time() - 1200,
            'cwd': str(self.data), **fields,
        }

    def request(self, *, detail='', etag=None, principal='browser', encoding=None):
        handler = object.__new__(BaseHandler)
        handler.server = self.server
        handler.headers = {'If-None-Match': etag} if etag else {}
        if encoding:
            handler.headers['Accept-Encoding'] = encoding
        handler.current_principal = lambda: Principal(principal, True, 'test')
        handler.from_local_browser = lambda: True
        handler.send_bytes = Mock()
        handler._send_not_modified = Mock()
        routes.get_sessions(handler, '/api/sessions' + detail, None)
        if handler._send_not_modified.called:
            return 304, handler._send_not_modified.call_args.args[0], b''
        status, body, _ = handler.send_bytes.call_args.args
        return status, handler.send_bytes.call_args.kwargs['extra_headers']['ETag'], body

    def seed_teams(self, count=310):
        teams.ensure_seeded()
        cfg = teams.validate_team_config(teams.daily_dev_preset())
        enabled = min(count, 306)
        states = {}
        for index in range(count):
            sid = f'team-{index}'
            status = 'running' if index < 5 else 'completed'
            self.add_session(sid, status=status)
            states[sid] = {
                'enabled': index < enabled,
                'status': status,
                'final_gate_state': {'status': 'fuse_warning', 'round': 2} if index == 5 else None,
            }
        with closing(teams._open_db(write=True)) as conn, conn:
            snapshot = json.dumps(teams._session_config_snapshot(conn, cfg))
            conn.execute('BEGIN IMMEDIATE')
            conn.executemany('INSERT INTO team_sessions VALUES(?, ?, ?, 1)', [
                (sid, snapshot, json.dumps(state)) for sid, state in states.items()
            ])
        return cfg, states

    def test_slim_list_4000_cold_transcripts_and_310_teams(self):
        cfg, states = self.seed_teams()
        transcript = self.data / 'cold-transcript.jsonl'
        transcript.write_text('first')
        for index in range(4000):
            sid = f'cold-{index}'
            self.add_session(sid)
            self.server.rollout_paths[sid] = str(transcript)
        self.server.sessions.clear_aliases()
        events.board_signature(self.server)
        stat = os.stat
        probes = []

        def traced_stat(path, *args, **kwargs):
            if not isinstance(path, int) and os.fspath(path) == str(transcript):
                probes.append(path)
            return stat(path, *args, **kwargs)

        with patch.object(os, 'stat', side_effect=traced_stat), \
             patch.object(teams, 'get_team_session', wraps=teams.get_team_session) as detail:
            status, _, raw = self.request()
        self.assertEqual(status, 200)
        self.assertEqual(probes, [])
        running = {sid for sid, state in states.items() if state['status'] == 'running'}
        self.assertLessEqual(teams.cache_stats()['team_sessions'], len(running))
        self.assertLessEqual({call.args[0] for call in detail.call_args_list}, running)
        rows = {task['session_id']: task for task in json.loads(raw)['sessions']}
        self.assertEqual(len(rows), 4310)
        self.assertEqual(rows['cold-0']['content_stamp'], events.content_stamp(self.server, self.server.sessions['cold-0']))
        for sid, state in states.items():
            expected = teams.serialize_team_session({'config': cfg, 'state': state}, slim=True)
            self.assertEqual(rows[sid].get('team'), expected)
            self.assertEqual(rows[sid].get('has_team_resume_config', False), not state['enabled'])

    def test_details_keep_full_roles_and_probe_transcripts_live(self):
        self.seed_teams(1)
        self.add_session('ordinary')
        transcript = self.data / 'ordinary.jsonl'
        transcript.write_text('first')
        self.server.rollout_paths['ordinary'] = str(transcript)
        _, _, raw = self.request(detail='?detail=full')
        team = next(task['team'] for task in json.loads(raw)['sessions'] if task['session_id'] == 'team-0')
        self.assertIn('prompt', team['roles'][0])
        detail = routes.serialize_session_by_id(self.server, 'team-0')
        self.assertEqual(detail['team'], team)
        teams.disable_team_session('team-0')
        _, _, raw = self.request(detail='?detail=full')
        disabled = next(task for task in json.loads(raw)['sessions'] if task['session_id'] == 'team-0')
        self.assertTrue(disabled['has_team_resume_config'])
        self.assertIn('prompt', disabled['team_resume_config']['roles'][0])
        first = routes.serialize_session_by_id(self.server, 'ordinary')['content_stamp']
        transcript.write_text('external edit')
        after = routes.serialize_session_by_id(self.server, 'ordinary')['content_stamp']
        self.assertNotEqual(after, first)

    def test_event_seq_and_version_fast_path_with_etag(self):
        for index in range(4000):
            self.add_session(f'cold-{index}')
        self.server.sessions.clear_aliases()
        with patch.object(routes, '_session_summary_rows', wraps=routes._session_summary_rows) as project, \
             patch.object(routes, '_session_list_memory', side_effect=AssertionError('full memory snapshot')):
            _, tag, _ = self.request()
            self.server.bump_event_seq()
            with patch.object(core_board._TrackedSessionsMap, 'items', side_effect=AssertionError('full row copy')):
                self.assertEqual(self.request(etag=tag), (304, tag, b''))
            project.assert_called_once()
            with self.server.lock:
                self.server.sessions['cold-0']['title'] = 'New title'
            status, next_tag, raw = self.request(etag=tag)
            self.assertEqual(status, 200)
            self.assertNotEqual(next_tag, tag)
            row = next(row for row in json.loads(raw)['sessions'] if row['session_id'] == 'cold-0')
            self.assertEqual(row['title'], 'New title')
            self.assertEqual(project.call_count, 2)

    def check_single_flight(self, *, fail_leader, write_during_build=False, expired_questions=False):
        self.add_session('ordinary')
        routes._session_list_inputs(self.server, True)
        entered, release, waiters_ready = (threading.Event() for _ in range(3))
        original_project = routes._session_summary_rows
        flight_class = routes._SessionsFlight
        request_count = 4
        join_lock = threading.Lock()
        done = threading.Event()
        joins = 0

        def wait(*, timeout):
            nonlocal joins
            self.assertEqual(timeout, 15.0)
            with join_lock:
                joins += 1
                if joins == request_count - 1:
                    waiters_ready.set()
            if not done.wait(10):
                raise AssertionError('flight did not wake its waiters')
            return True

        def project(*args, **kwargs):
            if not entered.is_set():
                result = original_project(*args, **kwargs)
                entered.set()
                if not release.wait(10):
                    raise AssertionError('leader did not resume')
                if fail_leader:
                    raise RuntimeError('injected projection failure')
                return result
            return original_project(*args, **kwargs)

        question_state = routes._session_question_cache_state

        def cache_state(*args):
            questions, expired = question_state(*args)
            return questions, expired or expired_questions

        with patch.object(routes, '_session_question_cache_state', side_effect=cache_state), \
             patch.object(routes, '_SessionsFlight', side_effect=lambda: flight_class(
            done=SimpleNamespace(wait=wait, set=done.set),
        )), patch.object(routes, '_session_summary_rows', side_effect=project) as builds, \
             ThreadPoolExecutor(request_count) as pool:
            leader = pool.submit(self.request)
            try:
                self.assertTrue(entered.wait(10))
                followers = [pool.submit(self.request) for _ in range(request_count - 1)]
                self.assertTrue(waiters_ready.wait(10))
                self.assertEqual(builds.call_count, 1)
                if write_during_build:
                    with self.server.lock:
                        self.server.sessions['ordinary']['title'] = 'New write'
            finally:
                release.set()
            results = [follower.result(timeout=10) for follower in followers]
            if fail_leader:
                with self.assertRaisesRegex(RuntimeError, 'injected projection failure'):
                    leader.result(timeout=10)
            else:
                results.append(leader.result(timeout=10))
                builds.assert_called_once()
            self.assertTrue(all(result == results[0] for result in results))
            status, _, body = results[0]
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body)['sessions'][0]['session_id'], 'ordinary')
            self.assertFalse(self.server._sessions_in_flight)
            if expired_questions:
                self.assertFalse(self.server._sessions_cache)
            if write_during_build:
                self.assertEqual(json.loads(body)['sessions'][0]['title'], 'ordinary')
                self.assertFalse(self.server._sessions_cache)
                self.assertEqual(json.loads(self.request()[2])['sessions'][0]['title'], 'New write')

    def test_four_concurrent_requests_share_one_projection(self):
        self.check_single_flight(fail_leader=False)

    def test_single_flight_leader_failure_releases_waiters(self):
        self.check_single_flight(fail_leader=True)

    def test_single_flight_delivers_built_snapshot_after_a_write(self):
        self.check_single_flight(fail_leader=False, write_during_build=True)

    def test_single_flight_shares_expired_questions_without_persisting_result(self):
        self.check_single_flight(fail_leader=False, expired_questions=True)

    def test_single_flight_timeout_calculates_without_replacing_leader(self):
        self.add_session('ordinary')
        entered, release = threading.Event(), threading.Event()
        done = Mock()
        done.wait.return_value = False
        flight = routes._SessionsFlight(done=done)
        original_project = routes._session_summary_rows

        def project(*args, **kwargs):
            if not entered.is_set():
                entered.set()
                self.assertTrue(release.wait(10))
            return original_project(*args, **kwargs)

        with patch.object(routes, '_SessionsFlight', return_value=flight) as create, \
             patch.object(routes, '_session_summary_rows', side_effect=project) as builds, \
             ThreadPoolExecutor(1) as pool:
            leader = pool.submit(self.request)
            try:
                self.assertTrue(entered.wait(10))
                fallback = self.request()
                self.assertIs(next(iter(self.server._sessions_in_flight.values())), flight)
                self.assertIsNone(flight.response)
                done.wait.assert_called_once_with(timeout=15.0)
                create.assert_called_once()
                self.assertEqual(builds.call_count, 2)
            finally:
                release.set()
            self.assertEqual(leader.result(timeout=10), fallback)
            done.set.assert_called_once()
            self.assertFalse(self.server._sessions_in_flight)

    def test_list_inputs_reuse_observed_hosts(self):
        for host in ('codex', 'claude', 'antigravity'):
            self.add_session(host, provider=host)
        installed_hosts_map = routes._installed_hosts_map
        routes._session_list_inputs(self.server, True)
        installed_hosts_map.assert_called_once_with(self.server, sessions=None)

    def test_incremental_wire_response_matches_full_projection(self):
        self.seed_teams()
        teams.append_ledger_entry('team-309', 'user', text='历史单模型')
        for i in range(4000):
            fields = {'provider': 'claude'} if i % 2 else {}
            self.add_session(f'cold-{i}', **fields)
        self.server.sessions['cold-0']['project_name'] = '原项目名'
        self.server.custom_titles['cold-1'] = '自定义标题'
        self.server.pinned_sessions = {'cold-2': 123}
        self.server.archived_sessions['cold-3'] = time.time()
        self.server.sessions.clear_aliases()
        self.request()
        cache = next(iter(self.server._session_row_caches.values()))
        self.assertEqual(sum(sid.startswith('cold-') for sid in cache.rows), 4000)

        dumps = json.dumps
        compiled = []

        def track_encoding(value, **kwargs):
            if isinstance(value, dict) and 'session_id' in value:
                compiled.append(value['session_id'])
            return dumps(value, **kwargs)

        self.server.sessions['team-0']['title'] = '正在执行'
        with patch.object(routes.json, 'dumps', side_effect=track_encoding), \
             patch.object(teams, 'ledger_stamp', wraps=teams.ledger_stamp) as ledger:
            incremental = self.request()
            ledger.assert_not_called()
        self.assertEqual(len(compiled), 5, f'{len(compiled)} encodes; examples: {compiled[:15]}')
        self.assertCountEqual(compiled, [f'team-{i}' for i in range(5)])
        with patch.object(type(self.server), 'session_row_revisions', return_value=None), \
             patch.dict(self.server._session_row_caches), \
             patch.dict(self.server._sessions_cache, clear=True):
            self.assertEqual(self.request(), incremental)

        self.server.sessions['cold-0']['project_name'] = '变更项目名'
        incremental = self.request()
        rows = {row['session_id']: row for row in json.loads(incremental[2])['sessions']}
        self.assertEqual(rows['cold-1']['project_name'], '变更项目名')
        with patch.object(type(self.server), 'session_row_revisions', return_value=None), \
             patch.dict(self.server._sessions_cache, clear=True):
            self.assertEqual(self.request(), incremental)

        store = self.server.worktree_store
        store.create_worktree(
            'team-0', repo_root=str(self.data), worktree_path=str(self.data / 'checkout'),
            branch_name='isolated', base_ref='main', base_commit='head', host='codex',
            managed_by_tower=True, status='active',
        )
        self.request()
        compiled.clear()
        store.update_worktree('team-0', branch_name='isolated-updated')
        with patch.object(routes.json, 'dumps', side_effect=track_encoding):
            incremental = self.request()
        self.assertCountEqual(compiled, [f'team-{i}' for i in range(5)])
        cache = next(iter(self.server._session_row_caches.values()))
        self.assertEqual(sum(sid.startswith('cold-') for sid in cache.rows), 4000)
        self.assertEqual(next(row['worktree']['branch_name'] for row in json.loads(incremental[2])['sessions']
                              if row['session_id'] == 'team-0'), 'isolated-updated')
        with patch.object(type(self.server), 'session_row_revisions', return_value=None), \
             patch.dict(self.server._sessions_cache, clear=True):
            self.assertEqual(self.request(), incremental)

    def test_pending_hook_reservation_excludes_cold_rows(self):
        self.add_session('cold-agy', provider='antigravity')
        self.request()
        row_cache = self.server._session_row_caches
        self.assertIn('cold-agy', next(iter(row_cache.values())).rows)
        registry = hook_protocol.in_flight_question_registry(self.server)
        token = registry.reserve('cold-agy')
        with patch.object(routes, 'content_stamp', wraps=routes.content_stamp) as stamp:
            self.request()
            stamp.assert_called_once()
        self.assertNotIn('cold-agy', next(iter(row_cache.values())).rows)
        self.assertTrue(registry.release('cold-agy', token))
        self.request()
        self.assertIn('cold-agy', next(iter(row_cache.values())).rows)

    def test_summary_reuses_counts_and_refreshes_dependencies(self):
        self.seed_teams()
        for i in range(4583):
            self.add_session(f'cold-{i}')
        self.server.sessions.clear_aliases()
        store = permissions.board_approvals(self.server)
        with patch.object(summary, '_summary_row_contribution', wraps=summary._summary_row_contribution) as count:
            first = summary.build_summary(self.server)
            self.assertEqual(first['total_count'], 4893)
            self.assertEqual(count.call_count, 4893)
            self.server.bump_event_seq()
            self.server.remote_summary = lambda: {'sessions': 7}
            count.reset_mock()
            with patch.object(core_board._TrackedSessionsMap, 'values', side_effect=AssertionError('copied sessions')), \
                 patch.object(core_board._TrackedSessionsMap, 'items', side_effect=AssertionError('scanned sessions')):
                second = summary.build_summary(self.server)
                count.assert_not_called()
                self.server.sessions['cold-0']['status'] = 'running'
                self.assertEqual(summary.build_summary(self.server)['running_count'], first['running_count'] + 1)
                self.assertEqual([call.args[1]['session_id'] for call in count.call_args_list], ['cold-0'])
            self.assertGreater(second['event_seq'], first['event_seq'])
            self.assertEqual(second['remote']['sessions'], 7)

            self.server.sessions['cold-1']['app_unread'] = True
            unread = summary.build_summary(self.server)['unread_count']
            self.assertEqual(unread, first['unread_count'] + 1)
            self.server.read_markers['cold-1'] = time.time()
            self.assertEqual(summary.build_summary(self.server)['unread_count'], unread - 1)
            store.open(session_id='cold-0', endpoint='codex_cli', channel='codex_app_server',
                       kind='command', options=DECISIONS)
            self.assertEqual(summary.build_summary(self.server)['needs_action_count'], first['needs_action_count'] + 1)
            teams.update_team_state('team-5', final_gate_state=None)
            self.assertEqual(summary.build_summary(self.server)['pending_count'], first['pending_count'])
            self.server.sessions['cold-2']['provider'] = 'claude'
            summary.build_summary(self.server)
            waits = routes.claude_waits(self.server)
            ticket = waits.open('cold-2', 'question', 120, detail={'questions': []})
            self.assertEqual(summary.build_summary(self.server)['pending_count'], first['pending_count'] + 1)
            waits.close(ticket['id'])
            self.assertEqual(summary.build_summary(self.server)['pending_count'], first['pending_count'])

    def test_summary_delta_matches_full_counts_for_external_dependencies(self):
        board = self.server
        store = board.worktree_store
        self.add_session('base', app_unread=True)
        self.add_session('deploy-child', status='running', launch_id='owned-launch')
        self.add_session('launch-alias', status='running', launch_id='owned-launch')

        def compare_counts():
            incremental = summary._summary_counts(board)
            with patch.object(board, 'memory_state_revision', return_value=None):
                self.assertEqual(summary._summary_counts(board), incremental)
            return incremental

        initial = compare_counts()
        self.add_session('added', status='running', provider='claude')
        self.assertEqual(compare_counts()[0], initial[0] + 1)
        board.sessions['added']['provider'] = 'antigravity'
        self.assertEqual(compare_counts()[7]['antigravity'], 1)
        del board.sessions['added']
        self.assertEqual(compare_counts(), initial)
        board.read_markers['base'] = time.time()
        read = compare_counts()
        self.assertEqual(read[2], initial[2] - 1)
        board.archived_sessions['base'] = time.time()
        self.assertEqual(compare_counts()[3], read[3] - 1)
        del board.archived_sessions['base']

        store.create_worktree(
            'base', repo_root=str(self.data), worktree_path=str(self.data / 'checkout'),
            branch_name='isolated', base_ref='main', base_commit='head', host='codex',
            managed_by_tower=True, status='active',
        )
        store.update_worktree_meta('base', {'conflict_activity_guard': {
            'active': True, 'alert_unread': True, 'baseline': {'status': 'running'},
        }})
        conflict = compare_counts()
        self.assertEqual(conflict[2], read[2] + 1)
        self.assertEqual(conflict[0], read[0] + 1)
        store.update_worktree_meta('base', {
            'conflict_activity_guard': None, 'deploy_session_ids': ['deploy-child'],
            'deploy_handoff': {'launch_id': 'owned-launch'},
        })
        deployment = compare_counts()
        self.assertEqual(deployment[3], read[3] - 2)
        store.upsert_repo_integrator(str(self.data), 'integrator', title='部署', host='claude', status='idle')
        self.assertEqual(compare_counts()[7]['claude'], 1)
        store.delete_repo_integrator(str(self.data))
        self.assertEqual(compare_counts(), deployment)

    def test_summary_with_310_teams_never_loads_details(self):
        self.seed_teams()
        with patch.object(teams, 'get_team_session') as detail:
            handler = SimpleNamespace(
                server=self.server, send_json=Mock(),
                current_principal=lambda: Principal('legacy', True, 'local', authenticated=False),
            )
            summary.get_summary(handler, '/api/summary', None)
        status, result = handler.send_json.call_args.args
        self.assertEqual(status, 200)
        self.assertEqual(result['total_count'], 310)
        self.assertEqual(result['running_count'], 5)
        self.assertEqual(result['pending_count'], 1)
        self.assertEqual(result['active_running_count'], 5)
        self.assertEqual(teams.cache_stats()['team_sessions'], 0)
        detail.assert_not_called()

    def test_summary_delta_with_non_reentrant_board_lock(self):
        self.server.lock = NonReentrantLock()
        self.add_session('active', status='running')
        self.server.sessions.clear_aliases()
        self.assertEqual(summary.build_summary(self.server)['running_count'], 1)
        self.server.sessions['active']['status'] = 'completed'
        self.assertEqual(summary.build_summary(self.server)['running_count'], 0)

    def test_cold_sweep_refreshes_external_edits_and_refills_route_cache(self):
        self.add_session('cold')
        self.add_session('hot', status='running')
        self.server.sessions.clear_aliases()
        for sid in ('cold', 'hot'):
            path = self.data / f'{sid}.jsonl'
            path.write_text('first')
            self.server.rollout_paths[sid] = str(path)
        cold_path = str(self.data / 'cold.jsonl')
        with patch.object(events.time, 'monotonic', return_value=1000) as tick:
            first = events.board_signature(self.server)
            stamps = self.server._signature_cache.host_stamps
            original = stamps['cold']
            self.request()
            (self.data / 'cold.jsonl').write_text('external cold transcript edit')
            tick.return_value += events.COLD_SWEEP_INTERVAL - 1
            with patch.object(events, 'transcript_file_stamp', wraps=events.transcript_file_stamp) as probe:
                self.assertEqual(events.board_signature(self.server), first)
                self.request()
                self.assertNotIn(cold_path, [call.args[0] for call in probe.call_args_list])
            stamps['orphan'] = 'stale'
            tick.return_value += 1
            with patch.object(events, 'transcript_file_stamp', wraps=events.transcript_file_stamp) as probe:
                second = events.board_signature(self.server)
                self.assertIn(cold_path, [call.args[0] for call in probe.call_args_list])
            stamps = self.server._signature_cache.host_stamps
            self.assertNotEqual(first, second)
            self.assertNotEqual(stamps['cold'], original)
            self.assertNotIn('orphan', stamps)
            with patch.object(events, 'transcript_file_stamp', wraps=events.transcript_file_stamp) as probe:
                self.request()
                self.assertNotIn(cold_path, [call.args[0] for call in probe.call_args_list])
            self.assertIn('cold', stamps)

    def test_batch_mid_turn_never_resolves_or_locks_per_row(self):
        self.seed_teams()
        for index in range(4000):
            self.add_session(f'cold-{index}')
        self.server.sessions.clear_aliases()
        events.board_signature(self.server)
        self.request()
        with patch('tatai.web.handlers.worktree.annotate_sessions', side_effect=lambda board, rows, **kw: [row.update(worktree=None) for row in rows]), patch.object(teams, 'resolve_single_model_target', side_effect=AssertionError('per-row target lookup')) as resolve, patch.object(team_orchestrator, 'is_team_run_active', side_effect=AssertionError('per-row active lock')) as active:
            rows = routes._session_summary_rows(self.server, is_local=True)
        self.assertEqual(len(rows), 4310)
        resolve.assert_not_called()
        active.assert_not_called()

    def test_mid_turn_batch_snapshots_preserve_capability(self):
        from tatai.core import mid_turn
        bridge = Mock(spec=mid_turn.AppServerBridge)
        bridge.can_steer.return_value = True
        bridge.waiting_on_approval = False
        bridge._open_approvals = {}
        bridge._pending_question = None
        for provider in ('codex', 'antigravity', 'claude', 'trae'):
            for status in ('running', 'completed'):
                with self.subTest(provider=provider, status=status):
                    task = {'provider': provider, 'status': status}
                    self.server.sessions['source'] = task
                    self.server.sessions['target'] = task
                    self.server.followups['target'] = {'status': status, 'bridge': bridge, 'transport': 'app_sidecar'}
                    with patch.object(teams, 'resolve_single_model_target', return_value='target'), patch.object(team_orchestrator, 'is_team_run_active', return_value=False):
                        plain = mid_turn.session_supports_mid_turn_followup(self.server, 'source', antigravity_mode='app', antigravity_bridge_ready=True)
                        batch = mid_turn.session_supports_mid_turn_followup(self.server, 'source', single_targets={'source': 'target'}, active_team_runs=frozenset(), antigravity_mode='app', antigravity_bridge_ready=True)
                    self.assertEqual(plain, batch)
                    if status == 'running' and provider in {'codex', 'antigravity'}:
                        self.assertTrue(batch)
                    if status != 'running':
                        self.assertFalse(batch)
        self.server.sessions['team'] = {'provider': 'codex', 'status': 'running'}
        with patch.object(team_orchestrator, 'is_team_run_active', return_value=True), patch.object(team_orchestrator, 'team_mid_turn_capability', return_value=True):
            plain = mid_turn.session_supports_mid_turn_followup(self.server, 'team')
            batch = mid_turn.session_supports_mid_turn_followup(self.server, 'team', single_targets={}, active_team_runs=frozenset({'team'}))
        self.assertTrue(plain)
        self.assertEqual(plain, batch)
        with patch.object(mid_turn, 'session_followup_wait_reason', side_effect=AssertionError('cold waits lookup')):
            self.assertFalse(mid_turn.session_supports_mid_turn_followup(self.server, 'cold', task={'provider': 'codex', 'status': 'completed'}, single_targets={}, active_team_runs=frozenset()))

    def test_inactive_team_capability_never_loads_details(self):
        with patch.object(teams, 'get_team_session') as detail:
            self.assertFalse(team_orchestrator.team_mid_turn_capability(self.server, 'historical'))
        detail.assert_not_called()

    def test_list_rebuild_reuses_permissions_origin_and_continuations(self):
        for index in range(4000):
            self.add_session(f'cold-{index}')
        for index in range(5):
            self.add_session(f'agy-{index}', provider='antigravity')
        reg = registry.get_registry()
        with ExitStack() as stack:
            for module in ('adapter', 'claude.adapter', 'codex.adapter', 'antigravity.adapter'):
                stack.enter_context(patch(
                    f'tatai.hosts.{module}.load_cached_models', side_effect=AssertionError('loaded models in list'),
                ))
            caps = stack.enter_context(patch.object(
                reg, 'endpoint_capabilities', side_effect=AssertionError('built full capability table'),
            ))
            tiers = stack.enter_context(patch.object(reg, 'endpoint_permission_tiers', wraps=reg.endpoint_permission_tiers))
            active_id = stack.enter_context(patch.object(
                cli_continuations, 'active_native_id', side_effect=AssertionError('looked up continuation per row'),
            ))
            origin = stack.enter_context(patch.object(origins, 'resolve_session_origin', wraps=origins.resolve_session_origin))
            stack.enter_context(patch.object(routes, 'resolve_session_origin', origin))
            rows = routes._session_summary_rows(self.server, is_local=True)
        self.assertEqual(len(rows), 4005)
        self.assertCountEqual([call.args[0]['session_id'] for call in origin.call_args_list
                               if call.args[0]['provider'] == 'antigravity'], [f'agy-{i}' for i in range(5)])
        self.assertLessEqual(tiers.call_count, 2 * len(ENDPOINTS))
        caps.assert_not_called()
        active_id.assert_not_called()

    def test_permission_snapshot_matches_legacy_projection_for_every_endpoint(self):
        perms = permissions.board_permissions(self.server)
        endpoint_by_sid = {}
        expected = {}
        for ep in (*ENDPOINTS, 'unknown'):
            for label, tier in (('default', None), ('override', 'ask')):
                sid = f'{ep}-{label}'
                self.add_session(sid)
                endpoint_by_sid[sid] = ep
                if tier:
                    # An override can survive a change of endpoint on the same session.
                    perms.set_session_override(sid, 'codex_cli', tier)
                expected[sid] = (perms.effective_tier_for(ep, sid),
                                 None if perms.allowed_tiers(ep) == ('host',) else perms.session_override(sid))
        reg = registry.get_registry()
        allowed, defaults, overrides = perms.list_snapshot()
        for ep in ENDPOINTS:
            self.assertEqual(allowed[ep], tuple(reg.endpoint_capabilities(ep)['permission_tiers']))
        defaults.clear()
        overrides.clear()
        with patch.object(routes, 'resolve_session_origin', side_effect=lambda task, **kw: {
            'origin': 'desktop', 'endpoint': endpoint_by_sid[task['session_id']],
        }), patch.object(perms, 'effective_tier_for', side_effect=AssertionError('tier lock per row')), \
             patch.object(perms, 'session_override', side_effect=AssertionError('override lock per row')):
            rows = routes._session_summary_rows(self.server, is_local=True)
        self.assertEqual({row['session_id']: (row['permission_tier'], row['permission_override']) for row in rows},
                         expected)

    def test_terminal_resume_reuses_prefetched_continuation(self):
        for provider in ('codex', 'claude', 'antigravity', 'trae'):
            task = {'provider': provider, 'session_id': f'{provider}-sid',
                    'native_session_id': 'original', 'cwd': '/tmp/path with spaces'}
            for cont in ({}, {'active_cli_id': 'new id'}, {'active_cli_id': 123}):
                with self.subTest(provider=provider, continuation=cont):
                    with patch.object(cli_continuations, 'get', return_value=cont):
                        expected = dispatch.terminal_resume_command(task)
                    with patch.object(cli_continuations, 'active_native_id', side_effect=AssertionError('lookup')):
                        self.assertEqual(dispatch.terminal_resume_command(
                            task, continuations={task['session_id']: cont},
                        ), expected)
                        self.assertEqual(dispatch.terminal_resume_command(task, active_id='explicit', continuations={}),
                                         dispatch.terminal_resume_command(task, active_id='explicit'))

    def test_gzip_level_one_preserves_response_and_etag(self):
        self.add_session('compressed', last_message='payload' * 1000)
        _, tag, raw = self.request()
        with patch.object(routes.gzip, 'compress', wraps=gzip.compress) as compress:
            status, encoded_tag, compressed = self.request(encoding='gzip')
            self.assertEqual((status, encoded_tag, gzip.decompress(compressed)), (200, tag, raw))
            self.assertEqual(self.request(encoding='gzip', etag=tag), (304, tag, b''))
            self.assertIs(self.request(encoding='gzip')[2], compressed)
        compress.assert_called_once_with(raw, compresslevel=1, mtime=0)
