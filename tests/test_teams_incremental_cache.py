"""Incremental team cache, connection reuse and timeline ownership regressions."""
from contextlib import closing
import copy
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
from threading import RLock
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

from tatai import paths
from tatai.core import team_orchestrator, teams
from tatai.storage.conn_pool import _PooledConnectionProxy, close_pooled_connections
from tatai.storage.wal_keeper import close_wal_keeper


class TeamsIncrementalCacheTests(unittest.TestCase):
    def setUp(self):
        self.data = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(paths, 'DATA_DIR', self.data))
        self.addCleanup(teams._invalidate_cache)
        self.addCleanup(close_wal_keeper, self.data)
        teams.ensure_seeded()
        self.config = teams.daily_dev_preset()

    def seed_history(self, roots=100, entries_per_root=20):
        configs = [json.dumps(dict(self.config, description=f'config-{i}')) for i in range(roots)]
        states = [json.dumps({'status': 'completed', 'test_marker': i}) for i in range(roots)]
        with closing(teams._open_db(write=True)) as conn, conn:
            conn.execute('BEGIN IMMEDIATE')
            conn.executemany('INSERT INTO team_sessions VALUES(?, ?, ?, 1)', [
                (f'root-{i}', configs[i], states[i]) for i in range(roots)
            ])
            conn.executemany(
                "INSERT INTO team_ledger(root_session_id, entry_kind, text, created_at) VALUES(?, 'user', ?, 1)",
                [(f'root-{i}', f'entry-{j}') for i in range(roots) for j in range(entries_per_root)],
            )
        return set(configs[1:] + states[1:])

    def test_twenty_appends_and_state_changes_preserve_unrelated_snapshots(self):
        unrelated_json = self.seed_history()
        close_pooled_connections(self.data)
        real_connect = sqlite3.connect
        statements = []

        def trace(*args, **kwargs):
            conn = real_connect(*args, **kwargs)
            conn.set_trace_callback(statements.append)
            return conn

        with patch.object(sqlite3, 'connect', side_effect=trace) as opened:
            original_meta = teams.all_session_stamp_meta()
            teams.runtime_flags()
            self.assertEqual(teams.ledger_stamp('root-0').split(':')[2], '20')
            original_stamps = teams._ledger_stamp_cache['stamps']
            untouched_stamp = original_stamps['root-99']
            untouched = teams.get_team_session('root-1', copy_result=False)
            with closing(teams._open_db(write=True)):
                pass
            self.assertEqual(opened.call_count, 2)
            opened.reset_mock()
            statements.clear()
            loads = json.loads
            with patch.object(teams.json, 'loads', wraps=loads) as parse:
                for i in range(20):
                    seq = teams.append_ledger_entry('root-0', 'user', f'new-text-{i}')
                    self.assertEqual(teams.ledger_stamp('root-0').split(':')[1:3],
                                     [str(seq), str(21 + i)])
                    self.assertIs(teams.all_session_stamp_meta(), original_meta)
                    self.assertIs(teams.get_team_session('root-1', copy_result=False), untouched)
                for i in range(20):
                    teams.update_team_state('root-0', status='running', active_worker_sid=f'worker-{i}')
                    self.assertEqual(teams.session_stamp_meta('root-0')[1:3], ('running', f'worker-{i}'))
                    self.assertIn('root-99', teams.runtime_flags()[0])
                    self.assertIs(teams.get_team_session('root-1', copy_result=False), untouched)
                self.assertFalse(any(call.args[0] in unrelated_json for call in parse.call_args_list))
            opened.assert_not_called()
        self.assertEqual(sum('GROUP BY' in statement.upper() for statement in statements), 0)
        self.assertEqual(original_meta['root-0'][1], 'completed')
        self.assertEqual(original_stamps['root-0'].split(':')[2], '20')
        self.assertEqual(teams.ledger_stamp('root-99'), untouched_stamp)

    def test_external_wal_write_invalidates_warmed_projections(self):
        self.seed_history(2, 1)
        before = teams.all_session_stamp_meta()
        old_stamp = teams.ledger_stamp('root-1')
        with closing(sqlite3.connect(teams._db_file(), isolation_level=None)) as external:
            external.execute(
                'UPDATE team_sessions SET state_json=? WHERE root_session_id=?',
                (json.dumps({'status': 'running', 'active_worker_sid': 'external-worker'}), 'root-1'),
            )
            teams.append_ledger_entry('root-0', 'user', 'local write after external commit')
            after = teams.all_session_stamp_meta()
        self.assertEqual(before['root-1'][1], 'completed')
        self.assertEqual(after['root-1'][1:3], ('running', 'external-worker'))
        self.assertNotEqual(teams.ledger_stamp('root-1'), old_stamp)

    def test_external_commit_in_the_post_commit_window_is_not_misattributed(self):
        self.seed_history(2, 1)
        original = teams.all_session_stamp_meta()
        old_ledger = teams.ledger_stamp('root-1')
        execute = _PooledConnectionProxy.execute
        injected = False

        def interleave(conn, statement, *args, **kwargs):
            nonlocal injected
            if statement == 'PRAGMA busy_timeout=0' and not injected:
                injected = True
                with closing(sqlite3.connect(teams._db_file(), isolation_level=None)) as external:
                    external.execute(
                        "UPDATE team_sessions SET state_json=? WHERE root_session_id='root-1'",
                        (json.dumps({'status': 'external'}),),
                    )
            return execute(conn, statement, *args, **kwargs)

        with patch.object(_PooledConnectionProxy, 'execute', new=interleave):
            teams.append_ledger_entry('root-0', 'user', 'local')
        self.assertTrue(injected)
        self.assertEqual(original['root-1'][1], 'completed')
        self.assertEqual(teams.session_stamp_meta('root-1')[1], 'external')
        self.assertNotEqual(teams.ledger_stamp('root-1'), old_ledger)

    def test_worker_rotation_and_enable_disable_update_reverse_links(self):
        teams.enable_team_session('root', self.config)
        role = teams.coordinator_role_id(self.config)
        teams.runtime_flags()
        teams.all_session_stamp_meta()
        teams.ledger_stamp('root')
        teams.bind_worker_session('root', role, 'worker-1', 'codex')
        self.assertEqual(teams.root_for_worker_session('worker-1'), 'root')
        teams.disable_team_session('root')
        self.assertFalse(teams.is_team_session('root'))
        self.assertEqual(teams.resolve_single_model_target('root'), 'worker-1')
        teams.bind_worker_session('root', role, 'worker-2', 'codex')
        self.assertEqual(teams.resolve_single_model_target('root'), 'worker-2')
        self.assertEqual(teams.root_for_worker_session('worker-1'), 'root')
        teams.enable_team_session('root', self.config)
        self.assertTrue(teams.is_team_session('root'))
        self.assertIsNone(teams.resolve_single_model_target('root'))

    def test_team_session_lru_caps_positive_and_negative_entries(self):
        self.seed_history(65, 0)
        for i in range(64):
            teams.get_team_session(f'root-{i}')
        kept = teams.get_team_session('root-0', copy_result=False)
        teams.get_team_session('root-64')
        teams.get_team_session('missing')
        self.assertEqual(teams.cache_stats(), {'team_sessions': 64, 'max_team_sessions': 64})
        self.assertNotIn('root-1', teams._team_session_cache['entries'])
        self.assertIs(teams.get_team_session('root-0', copy_result=False), kept)

    def test_timeline_hit_avoids_deepcopy_and_returns_owned_containers(self):
        board = SimpleNamespace(lock=RLock(), sessions={}, rollout_paths={}, transcripts={})
        teams.enable_team_session('root', self.config)
        teams.append_ledger_entry('root', 'user', 'original', meta={'image_ids': ['img']})
        with patch.object(team_orchestrator, '_format_team_ledger', wraps=team_orchestrator._format_team_ledger) as format_ledger:
            first = team_orchestrator.read_team_transcript(board, 'root', ledger_only=True)
            first['revision'] = -1
            first['messages'][0]['text'] = 'changed'
            first['messages'][0]['images'][0]['alt'] = 'changed'
            first['messages'].append({'text': 'extra'})
            with patch.object(copy, 'deepcopy', side_effect=AssertionError('timeline used deepcopy')), \
                    patch.object(team_orchestrator, 'deepcopy', side_effect=AssertionError('timeline used deepcopy')):
                second = team_orchestrator.read_team_transcript(board, 'root', ledger_only=True)
            self.assertNotEqual(second['revision'], -1)
            self.assertEqual([m['text'] for m in second['messages']], ['original'])
            self.assertEqual(second['messages'][0]['images'][0]['alt'], 'img')
            format_ledger.assert_called_once()
