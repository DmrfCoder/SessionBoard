"""Regression coverage for the board signature's team and transcript work."""
from contextlib import closing
import copy
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
from threading import Lock
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

import cli_continuations
import session_hosts
from tatai import paths
from tatai.core import events, teams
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
