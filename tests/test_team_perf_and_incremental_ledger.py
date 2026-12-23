"""Equivalence and work-count checks for the team transcript hot paths."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
import threading
from types import MappingProxyType, SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

import followup_outbox
from tatai import paths
from tatai.core import team_orchestrator as orchestrator, teams, transcript_cache
from tatai.storage.conn_pool import close_pooled_connections
from tatai.storage.wal_keeper import close_wal_keeper


ROOT = '11111111-1111-4111-8111-111111111111'
WORKER = '22222222-2222-4222-8222-222222222222'


def original_control_matches(text, pattern, group):
    fence = None
    start = 0
    for match in teams._CONTROL_FENCE_RE.finditer(text):
        quote, list_marker, marker, info = match.groups()
        quote_depth = quote.count('>')
        if fence:
            delim, depth = fence
            if (quote_depth == depth and not list_marker and marker[0] == delim[0]
                    and len(marker) >= len(delim) and not info.strip()):
                fence = None
                start = match.end()
        elif marker[0] == '~' or '`' not in info:
            yield from (token for token in pattern.finditer(text, start, match.start())
                        if token.group(group) is not None)
            fence = marker, quote_depth
    if not fence:
        yield from (token for token in pattern.finditer(text, start) if token.group(group) is not None)


class TeamControlScanTest(unittest.TestCase):
    def test_control_matches_include_the_same_ranges_and_capture_groups(self):
        tags = ('<TOWER-STEP-STATUS>ok</Tower-Step-Status>'
                '<tower-design-confirm title="hi"/>\n<tower-async-handoff/>\n'
                '<tower-probe>claim</tower-probe><tower-delegate to="@lead">task</tower-delegate>\n'
                '<tower-wait>pause</tower-wait><tower-verdict status="PASS">ok</tower-verdict>'
                '<tower-archive-policy>{}</tower-archive-policy><tower-spec>spec</tower-spec>')
        samples = [
            'ordinary prose ' * 100, '</tower-spec></tower-delegate></tower-wait></tower-verdict>',
            tags, f'`{tags}` and ``quoted {tags}``', f'```xml\n{tags}\n```\n{tags}',
            f'> 1. ~~~~\n{tags}\n> ~~~~\n{tags}', f'~~~\n{tags}', f'```bad`info\n{tags}',
            f'    <tower-async-handoff/>\r\n{tags}', 'line\n \n\t\nnext',
            '<SYSTEM_MESSAGE>\n<session-board-request>\n<tower-team-context>\n',
        ]
        patterns = [
            (teams._STEP_STATUS_SCAN_RE, 'tag'), (teams._DESIGN_CONFIRM_SCAN_RE, 'tag'),
            (teams._ASYNC_HANDOFF_SCAN_RE, 'tag'), (teams._PROBE_SCAN_RE, 'kind'),
            (teams._TURN_ENVELOPE_RE, 'control'), (teams._VERDICT_PASS_RE, 'control'),
            *((pattern, 'control') for pattern in teams._TOWER_TAG_CONTROL_SCANS
              if 'control' in pattern.groupindex),
            (teams._SPEC_GAP_SCAN_RE, 'control'),
        ]
        for pattern, group in patterns:
            for text in samples:
                with self.subTest(group=group, pattern=pattern.pattern, text=text[:50]):
                    want = [(match.span(), match.groups(), match.groupdict())
                            for match in original_control_matches(text, pattern, group)]
                    got = [(match.span(), match.groups(), match.groupdict())
                           for match in teams._iter_control_matches(text, pattern, group)]
                    self.assertEqual(got, want)
        with patch.object(teams, '_CONTROL_FENCE_RE', None):
            self.assertTrue(list(teams._iter_control_matches(tags, teams._STEP_STATUS_SCAN_RE, 'tag')))
            self.assertEqual(list(teams._iter_control_matches('abc', teams._STEP_STATUS_SCAN_RE, 'tag')), [])


class TeamPerfLedgerTest(unittest.TestCase):
    def setUp(self):
        self.data = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(paths, 'DATA_DIR', self.data))
        self.enterContext(patch.object(followup_outbox, 'has_unlanded', return_value=False))
        self.addCleanup(close_wal_keeper, self.data)
        self.addCleanup(close_pooled_connections, self.data)
        self.addCleanup(teams._invalidate_cache)
        self.board = SimpleNamespace(lock=threading.RLock(), sessions={
            ROOT: {'session_id': ROOT, 'is_team_root': True, 'status': 'completed', 'provider': 'codex'},
        }, rollout_paths={}, transcripts={})
        self.config = teams.daily_dev_preset()

    def append(self, kind, text='', **kwargs):
        return teams.append_ledger_entry(ROOT, kind, text, **kwargs)

    def read(self, *, images=None, board=None):
        return orchestrator.read_team_transcript(
            self.board if board is None else board, ROOT, include_question_cards=True,
            project_triggers=False, native_images=images,
        )

    def fresh_board(self):
        return SimpleNamespace(**{key: vars(self.board)[key] for key in ('lock', 'sessions', 'rollout_paths', 'transcripts')})

    def assert_prefix_equals_full(self, before):
        config = teams.get_team_session(ROOT)['config']
        entries = teams.list_ledger_entries(ROOT)
        formatted, sources = orchestrator._format_team_ledger(ROOT, entries, config, True)
        prefix = transcript_cache.get_formatted_transcript(self.board, ('team_ledger', ROOT, True))
        self.assertNotIn('entries', prefix)
        self.assertEqual(prefix['tail_entries'], entries[prefix['last_user_entry_idx']:])
        self.assertEqual(prefix['max_created_at'], max((row['created_at'] for row in entries), default=0.0))
        self.assertEqual(prefix['messages'], formatted)
        self.assertEqual(prefix['image_sources'], sources)
        images = {}
        cold_images = {}
        self.assertEqual(self.read(images=images), self.read(images=cold_images, board=self.fresh_board()))
        self.assertEqual(images, cold_images)
        if before is not None:
            self.assertIs(prefix['messages'][0], before['messages'][0])
        return prefix

    def test_incremental_tail_matches_full_replay_and_remaps_images(self):
        teams.enable_team_session(ROOT, self.config, virtual_root=True)
        self.append('user', 'history')
        self.append('role_reply', 'answer', role_id='lead')
        self.append('user', 'second turn')
        cut = self.append('role_reply', 'draft', role_id='lead')
        self.read()
        prefix = self.assert_prefix_equals_full(None)
        self.assertFalse(prefix['messages'][-1]['team_meta']['is_intermediate'])
        additions = [
            ('handoff', 'delegate', {'role_id': 'lead'}),
            ('system_trigger', 'external', {'meta': {'trigger': {'kind': 'async_watch'}}}),
            ('gate', 'passed', {'meta': {'verdict': 'PASS'}}),
            ('user', 'picture', {'meta': {'native_session_id': WORKER, 'single_model_message': {
                'role': 'user', 'text': 'picture', 'images': [{'url': f'/api/sessions/{WORKER}/images/2/0'}],
            }}}),
            ('role_reply', 'final', {'role_id': 'lead'}),
            ('user_confirmation', 'confirmed', {}),
        ]
        for kind, text, kwargs in additions:
            with self.subTest(kind=kind):
                seq = self.append(kind, text, **kwargs)
                with (patch.object(teams, 'list_ledger_entries', wraps=teams.list_ledger_entries) as query,
                      patch.object(orchestrator, '_format_team_ledger', wraps=orchestrator._format_team_ledger) as formatting):
                    self.read()
                query.assert_called_once_with(ROOT, after_seq=cut)
                self.assertLess(len(formatting.call_args.args[1]), prefix['entry_count'] + 1)
                prefix = self.assert_prefix_equals_full(prefix)
                if kind == 'handoff':
                    self.assertTrue(prefix['messages'][-2]['team_meta']['is_intermediate'])
                cut = seq
        images = {}
        self.read(images=images)
        self.assertEqual(list(images.values()), [(WORKER, 2, 0)])

    def test_append_weighs_only_the_tail_and_preserves_the_full_snapshot_weight(self):
        teams.enable_team_session(ROOT, self.config, virtual_root=True)
        for i in range(30):
            self.append('user', f'old turn {i}')
            self.append('role_reply', f'old answer {i}', role_id='lead')
        self.append('user', 'current')
        self.read()
        self.append('role_reply', 'new answer', role_id='lead')
        with (patch.object(orchestrator, 'estimate_item_bytes', wraps=orchestrator.estimate_item_bytes) as weigh,
              patch.object(transcript_cache, '_estimated_bytes', side_effect=AssertionError('reweighed entire cache'))):
            result = self.read()
        self.assertEqual(len(result['messages']), 62)
        rows = [call.args[0][0]['text'] for call in weigh.call_args_list
                if isinstance(call.args[0][0], dict) and 'text' in call.args[0][0]]
        self.assertEqual(rows, ['current', 'new answer'])
        prefix_id = ('team_ledger', ROOT, True)
        prefix = transcript_cache.get_formatted_transcript(self.board, prefix_id)
        self.assertEqual(len(prefix['tail_entries']), 2)
        cold_board = self.fresh_board()
        self.assertEqual(self.read(board=cold_board), result)
        cold_prefix = transcript_cache.get_formatted_transcript(cold_board, prefix_id)
        for field in ('prefix_digest', 'immutable_bytes', 'messages_bytes', 'image_sources'):
            self.assertEqual(prefix[field], cold_prefix[field])

    def test_three_long_teams_share_prefix_and_snapshot_budget(self):
        roots = (ROOT, WORKER, '33333333-3333-4333-8333-333333333333')
        last_seqs = {}
        for sid in roots:
            self.board.sessions[sid] = dict(self.board.sessions[ROOT], session_id=sid)
            teams.enable_team_session(sid, self.config, virtual_root=True)
            for i in range(20):
                teams.append_ledger_entry(sid, 'user', f'turn {i}')
                last_seqs[sid] = teams.append_ledger_entry(sid, 'role_reply', f'answer {i} ' + 'x' * (512 * 1024),
                                                            role_id='lead')

        def read(sid, *, ledger_only=False):
            return orchestrator.read_team_transcript(self.board, sid, ledger_only=ledger_only,
                                                     project_triggers=False, copy_result=False)

        def cached(sid, *, ledger_only=False):
            return orchestrator.cached_team_transcript(self.board, sid, ledger_only=ledger_only)

        with patch.object(orchestrator, 'put_formatted_transcript', wraps=orchestrator.put_formatted_transcript) as put:
            self.assertEqual(len(read(ROOT)['messages']), 40)
        put.assert_called_once()
        prefix_id = ('team_ledger', ROOT, False)
        first = transcript_cache.get_formatted_transcript(self.board, prefix_id)
        stats = transcript_cache.transcript_cache_stats(self.board)['formatted']
        self.assertEqual(stats['entries'], 1)
        self.assertGreater(first['prefix_bytes'], 10 * 1024**2)
        self.assertLess(first['prefix_bytes'], 11 * 1024**2)
        self.assertLess(stats['bytes'], first['prefix_bytes'] + 65536)
        self.assertIs(cached(ROOT)['result']['messages'][0], first['messages'][0])

        ledger = read(ROOT, ledger_only=True)
        second = transcript_cache.get_formatted_transcript(self.board, prefix_id)
        self.assertEqual(set(second['snapshots']), {False, True})
        self.assertEqual(set(first['snapshots']), {False})
        self.assertIs(cached(ROOT, ledger_only=True)['result'], ledger)
        for sid in roots[1:]:
            self.assertEqual(len(read(sid)['messages']), 40)
        stats = transcript_cache.transcript_cache_stats(self.board)['formatted']
        self.assertEqual(stats['entries'], 3)
        self.assertLessEqual(stats['bytes'], transcript_cache.FORMATTED_CACHE_MAX_BYTES)

        self.append('system', 'after three cold reads')
        with (patch.object(teams, 'list_ledger_entries', wraps=teams.list_ledger_entries) as query,
              patch.object(orchestrator, '_format_team_ledger', wraps=orchestrator._format_team_ledger) as format):
            updated = read(ROOT)
        query.assert_called_once_with(ROOT, after_seq=last_seqs[ROOT])
        self.assertEqual(len(format.call_args.args[1]), 3)
        self.assertEqual(updated['messages'][-1]['text'], 'after three cold reads')
        self.assertIsNone(cached(ROOT, ledger_only=True))
        self.assertTrue(all(cached(sid) is not None for sid in roots))

    def test_unobservable_running_worker_still_publishes_a_prefix(self):
        teams.enable_team_session(ROOT, self.config, virtual_root=True)
        self.append('user', 'first')
        teams.update_team_state(ROOT, status='running', active_worker_sid=WORKER, active_role_id='lead')
        with patch.object(orchestrator, 'read_raw_host_transcript', return_value={'messages': []}):
            self.read()
        prefix = transcript_cache.get_formatted_transcript(self.board, ('team_ledger', ROOT, True))
        self.assertEqual(prefix['snapshots'], {})
        self.assertIsNone(orchestrator.cached_team_transcript(self.board, ROOT, include_question_cards=True))
        self.assertEqual(transcript_cache.transcript_cache_stats(self.board)['formatted']['bytes'],
                         prefix['prefix_bytes'])

    def test_legacy_single_model_tail_uses_the_latest_ledger_timestamp(self):
        self.board.sessions[ROOT]['is_team_root'] = False
        # Older teams can have ledger history without a surviving team row.
        self.append('user', 'historical')
        first = self.append('user', 'latest recorded')
        with closing(sqlite3.connect(teams._db_file())) as conn, conn:
            conn.execute("UPDATE team_ledger SET created_at=20 WHERE seq=?", (first,))
            conn.execute("UPDATE team_ledger SET created_at=10 WHERE seq<>?", (first,))
        native = {'messages': [
            {'role': 'assistant', 'text': 'already recorded', 'timestamp': 20},
            {'role': 'assistant', 'text': 'native tail', 'timestamp': 21},
        ]}
        with (patch.object(orchestrator, 'read_raw_host_transcript', return_value=native),
              patch.object(teams, 'list_ledger_entries', wraps=teams.list_ledger_entries) as query):
            answer = self.read()
            query.assert_called_once_with(ROOT)
        self.assertEqual([msg['text'] for msg in answer['messages']],
                         ['historical', 'latest recorded', 'native tail'])

    def test_non_append_and_projection_config_changes_force_full_replay(self):
        teams.enable_team_session(ROOT, self.config, virtual_root=True)
        first = self.append('user', 'old')
        second = self.append('user', 'new')
        self.read()
        mutations = [
            ("UPDATE team_ledger SET text='edited' WHERE seq=?", (first,)),
            ("DELETE FROM team_ledger WHERE seq=?", (first,)),
            ("INSERT INTO team_ledger(seq,root_session_id,entry_kind,text,created_at) VALUES(?,?,'user','inserted',1)",
             (first, ROOT)),
            ("UPDATE team_ledger SET seq=? WHERE seq=?", (second + 10, second)),
        ]
        for sql, params in mutations:
            with self.subTest(sql=sql):
                with closing(sqlite3.connect(teams._db_file())) as conn, conn:
                    conn.execute(sql, params)
                # Even an edit followed by an append with a plausible count
                # cannot reuse the old immutable prefix.
                self.append('system', 'extra')
                with patch.object(teams, 'list_ledger_entries', wraps=teams.list_ledger_entries) as query:
                    self.read()
                query.assert_called_once_with(ROOT)
                self.assert_prefix_equals_full(None)

        teams.update_team_state(ROOT, async_review_rev=1)
        self.append('system', 'review changed')
        with patch.object(teams, 'list_ledger_entries', wraps=teams.list_ledger_entries) as query:
            self.read()
        query.assert_called_once_with(ROOT)
        teams.enable_team_session(ROOT, {**self.config, 'name': 'changed preset'}, virtual_root=True)
        self.append('system', 'formatting changed')
        with patch.object(teams, 'list_ledger_entries', wraps=teams.list_ledger_entries) as query:
            self.read()
        query.assert_called_once_with(ROOT)
        self.assert_prefix_equals_full(None)

    def test_history_edit_racing_the_delta_query_returns_a_full_snapshot(self):
        teams.enable_team_session(ROOT, self.config, virtual_root=True)
        first = self.append('user', 'before edit')
        prior = self.append('user', 'current turn')
        self.read()
        self.append('role_reply', 'new reply', role_id='lead')
        real_list = teams.list_ledger_entries

        def rewrite_then_query(sid, *, after_seq=0):
            if after_seq:
                with closing(sqlite3.connect(teams._db_file())) as conn, conn:
                    conn.execute("UPDATE team_ledger SET text='edited during fetch' WHERE seq=?", (first,))
            return real_list(sid, after_seq=after_seq)

        with patch.object(teams, 'list_ledger_entries', side_effect=rewrite_then_query) as query:
            result = self.read()
        self.assertEqual(result['messages'][0]['text'], 'edited during fetch')
        self.assertEqual([call.kwargs for call in query.call_args_list], [{'after_seq': prior}, {}])

    def test_external_wal_change_rebuilds_only_one_summary_in_205(self):
        teams.ensure_seeded()
        config = json.dumps(self.config)
        state = json.dumps({'status': 'idle'})
        sids = [f'team-{n}' for n in range(205)]
        with closing(teams._open_db(write=True)) as conn, conn:
            conn.executemany('INSERT INTO team_sessions VALUES (?, ?, ?, 1)', ((sid, config, state) for sid in sids))
        original = teams.all_team_summaries()
        self.assertIsInstance(original, MappingProxyType)
        rev = teams.team_summaries_revision()
        with closing(sqlite3.connect(teams._db_file())) as ext, ext:
            ext.execute("UPDATE team_sessions SET state_json=? WHERE root_session_id=?", ('{"status":"running"}', sids[0]))
        with (patch.object(teams, '_team_summary_entry', wraps=teams._team_summary_entry) as build,
              patch.object(teams, 'validate_role_spec', wraps=teams.validate_role_spec) as roles,
              patch.object(teams.json, 'loads', wraps=json.loads) as parse):
            updated = teams.all_team_summaries()
            build.assert_called_once()
            self.assertEqual(parse.call_count, 2)
            self.assertGreater(roles.call_count, 0)
            count = roles.call_count
            self.assertIs(teams.all_team_summaries(), updated)
            self.assertEqual(roles.call_count, count)
        self.assertTrue(all(updated[sid] is original[sid] for sid in sids[1:]))
        self.assertEqual(updated[sids[0]]['public']['status'], 'running')
        self.assertEqual(teams.team_summaries_revision(), rev + 1)
        with closing(sqlite3.connect(teams._db_file())) as ext, ext:
            ext.execute('DELETE FROM team_sessions WHERE root_session_id=?', (sids[-1],))
        self.assertNotIn(sids[-1], teams.all_team_summaries())
        self.assertEqual(teams.team_summaries_revision(), rev + 2)

    def test_presets_invalidate_summary_projections_as_one_snapshot(self):
        teams.ensure_seeded()
        roots = ('one', 'two')
        with closing(teams._open_db(write=True)) as conn, conn:
            conn.executemany('INSERT INTO team_sessions VALUES (?, ?, ?, 1)',
                             ((sid, json.dumps(self.config), '{"status":"idle"}') for sid in roots))
        initial = teams.all_team_summaries()
        with closing(sqlite3.connect(teams._db_file())) as conn, conn:
            conn.execute("UPDATE team_presets SET spec_json=json_set(spec_json, '$.name', 'changed')")
        with patch.object(teams, '_team_summary_entry', wraps=teams._team_summary_entry) as build:
            fresh = teams.all_team_summaries()
        self.assertEqual(build.call_count, 2)
        self.assertEqual(set(fresh), set(initial))

    def test_live_snapshot_ticks_and_invalidates_on_source_change_and_question(self):
        teams.enable_team_session(ROOT, self.config, virtual_root=True)
        self.append('user', 'historical')
        teams.update_team_state(ROOT, status='running', active_role_id='lead',
                                active_worker_sid=WORKER, active_worker_baseline=0,
                                active_roles=[{'role_id': 'lead', 'worker_sid': WORKER, 'started_at': 12.0}])
        self.board.sessions[ROOT].update(status='running', turn_started_at=10.0)
        self.board.sessions[WORKER] = {'session_id': WORKER, 'native_session_id': WORKER, 'status': 'running',
                                       'provider': 'codex'}
        path = self.data / 'worker.jsonl'
        path.write_text('first')
        self.board.rollout_paths[WORKER] = path

        def read_worker(_board, _sid):
            return {'messages': [{'role': 'assistant', 'phase': 'commentary', 'text': path.read_text()}],
                    'current_turn_metrics': {'total_tokens': 15}}

        clock = Mock(return_value=14.0)
        with (patch.object(orchestrator, 'read_raw_host_transcript', side_effect=read_worker) as native,
              patch.object(orchestrator, 'time', SimpleNamespace(time=clock))):
            first = self.read()
            clock.return_value = 16.0
            hit = self.read()
            snapshot = orchestrator.cached_team_transcript(self.board, ROOT, include_question_cards=True)
            self.assertEqual(snapshot['result']['current_turn_metrics']['duration_ms'], 6000)
            self.assertEqual(snapshot['revision'], first['revision'])
            native.assert_called_once_with(self.board, WORKER)
            self.assertEqual(first['revision'], hit['revision'])
            self.assertEqual(first['current_turn_metrics']['duration_ms'], 4000)
            self.assertEqual(hit['current_turn_metrics']['duration_ms'], 6000)
            self.assertEqual(hit['current_turn_metrics']['active_roles'][0]['duration_ms'], 4000)
            path.write_text('later')
            updated = self.read()
            self.assertEqual(native.call_count, 2)
            self.assertEqual(updated['messages'][-1]['text'], 'later')
            self.assertNotEqual(updated['revision'], hit['revision'])
            self.board.sessions[WORKER]['desktop_awaiting_question'] = True
            question = self.read()
            self.assertTrue(question['messages'][-1]['asks_question'])
            self.assertNotEqual(question['revision'], updated['revision'])


class TranscriptBudgetTest(unittest.TestCase):
    def test_precomputed_weight_preserves_entry_and_byte_eviction(self):
        cache = transcript_cache.BoundedTranscriptCache(max_entries=2, max_bytes=10)
        with patch.object(transcript_cache, '_estimated_bytes', return_value=4) as weigh:
            cache.touch('a', 'value', weight=3)
            cache.touch('b', 'value', weight=3)
            cache.touch('c', 'value', weight=3)
            self.assertEqual(list(cache), ['b', 'c'])
            cache.touch('d', 'value', weight=8)
            self.assertEqual(list(cache), ['d'])
            cache.touch('d', 'oversize', weight=11)
            self.assertFalse(cache)
            weigh.assert_not_called()
            cache.touch('bad-weight', 'value', weight=True)
            weigh.assert_called_once_with('bad-weight', 'value', 10)
        self.assertEqual(cache.stats(), {'entries': 1, 'bytes': 4})

    def test_known_shapes_still_charge_nested_blobs_and_evict_by_size_and_count(self):
        cache = transcript_cache.BoundedTranscriptCache(max_entries=2, max_bytes=6000)
        message = {'text': 'a' * 512, 'tool_steps': [{'output': 'small'}]}
        for key in ('one', 'two', 'three'):
            cache[key] = {'result': {'messages': [message]}}
        self.assertEqual(list(cache), ['two', 'three'])
        cache['oversized'] = {'messages': [{'text': '', 'tool_steps': [{'output': 'a' * 10000}]}]}
        self.assertNotIn('oversized', cache)
        cache['another'] = {'entries': [{'text': 'b' * 4000}]}
        self.assertEqual(list(cache), ['another'])
        self.assertLessEqual(cache.stats()['bytes'], 6000)
