import base64
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
from queue import Queue
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urlencode

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

import followup_outbox
import session_hosts
from tatai import paths
from tatai.core import events, team_orchestrator, teams, transcript_cache, transcript_tail_store, transcripts, worktree_integrator
from tatai.hosts.codex import transcript as codex
from tatai.storage.stores import WorktreeStore
from tatai.web import routes


ROOT = '11111111-1111-4111-8111-111111111111'
WORKER = '22222222-2222-4222-8222-222222222222'
PNG = base64.b64decode(
    'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aS1sAAAAASUVORK5CYII='
)


def log_message(role, text, *, image=False):
    parts = [{'type': 'input_text' if role == 'user' else 'output_text', 'text': text}]
    if image:
        parts.append({'type': 'input_image', 'image_url': 'data:image/png;base64,' + base64.b64encode(PNG).decode()})
    return json.dumps({'type': 'response_item', 'payload': {'type': 'message', 'role': role, 'content': parts}}) + '\n'


class TranscriptInstantCacheTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data = Path(tmp.name)
        for change in (
            patch.object(paths, 'DATA_DIR', self.data),
            patch.object(session_hosts, 'DB', self.data / 'session-hosts.sqlite3'),
        ):
            change.start()
            self.addCleanup(change.stop)
        self.addCleanup(teams._invalidate_cache)
        self.addCleanup(followup_outbox._bump_cache)
        self.board = SimpleNamespace(
            lock=threading.RLock(), events=threading.Condition(), event_seq=0,
            sessions={}, rollout_paths={}, antigravity_transcripts={}, transcripts={},
        )
        self.addCleanup(lambda: transcript_tail_store.flush(self.board))

    def add_task(self, sid, **overrides):
        self.board.sessions[sid] = dict({
            'session_id': sid, 'native_session_id': sid, 'provider': 'codex',
            'status': 'completed', 'cwd': str(self.data),
        }, **overrides)
        return self.board.sessions[sid]

    def add_codex_log(self, sid, content):
        self.add_task(sid)
        path = self.data / (sid + '.jsonl')
        path.write_text(content, encoding='utf-8')
        self.board.rollout_paths[sid] = path
        return path

    def get_messages(self, sid, previous=None, **query):
        if previous is not None:
            query.update(since=len(previous['messages']), rev=previous['revision'], stamp=previous['stamp'])
        url = f'/api/sessions/{sid}/messages'
        handler = SimpleNamespace(
            server=self.board, path=url + '?' + urlencode(query),
            current_principal=lambda: SimpleNamespace(kind='owner'), send_json=Mock(),
            _session_followup_payload=Mock(return_value=({'status': 'completed'}, [{'requestId': 'out'}], True)),
            _public_queued_messages=lambda _sid: [{'request_id': 'queued'}],
        )
        routes.get_messages(handler, url, routes.MESSAGE_PATH_RE.fullmatch(url))
        code, payload = handler.send_json.call_args.args
        self.assertEqual(code, 200)
        return payload

    def test_settled_integrator_incremental_reads_reuse_parent_and_historical_child(self):
        path = self.add_codex_log(WORKER, log_message('assistant', '发布成功'))
        self.add_task(ROOT, title='原工作区标题')
        store = self.board.worktree_store = WorktreeStore(self.data)
        sid = worktree_integrator.integrator_session_id(self.data)
        batch = {
            'batch_id': 'batch-1', 'batch_seq': 1, 'batch_size': 1, 'state': 'settled', 'target_branch': 'main',
            'target_commit': 'commit', 'run_session_id': WORKER, 'launch_id': None, 'job_ids': [],
            'source_sessions': [{'session_id': ROOT}], 'queued_at': 1, 'started_at': 2, 'completed_at': 3,
            'message': '发布完成', 'post_deploy_commit': None,
        }
        event = {'kind': 'merge', 'at': 1, 'message': '已合回', 'source_session_id': ROOT}
        store.upsert_repo_integrator(str(self.data), sid, title='集成与发布', host='codex', status='idle',
                                     meta={'batches': [batch], 'events': [event]})

        first = self.get_messages(sid)
        self.assertTrue(any(msg.get('text') == '发布成功' for msg in first['messages']))
        with patch.object(routes, 'read_transcript', side_effect=AssertionError('integrator snapshot missed')):
            second = self.get_messages(sid, first)
        self.assertTrue(second['unchanged'])
        self.assertEqual(second['messages'], [])

        self.board.custom_titles = {ROOT: '更新的工作区标题'}
        with patch.object(transcripts, '_read_projected_transcript', side_effect=AssertionError('child snapshot missed')):
            renamed = self.get_messages(sid)
        self.assertNotEqual(renamed['revision'], first['revision'])
        self.assertEqual(renamed['messages'][0]['source_title'], '更新的工作区标题')

        store.update_repo_integrator(str(self.data), meta={
            'batches': [dict(batch, message='发布已核对')], 'events': [dict(event, message='合回已核对')],
        })
        changed = self.get_messages(sid)
        self.assertNotEqual(changed['revision'], renamed['revision'])
        self.assertEqual(changed['messages'][0]['text'], '合回已核对')
        self.assertTrue(any(msg.get('text') == '发布已核对' for msg in changed['messages']))

        with path.open('a', encoding='utf-8') as native_log:
            native_log.write(log_message('assistant', '发布补充说明'))
        self.assertTrue(any(msg.get('text') == '发布补充说明' for msg in self.get_messages(sid)['messages']))
        store.update_repo_integrator(str(self.data), active_batch_id=batch['batch_id'])
        self.assertIsNone(transcripts.cached_transcript_snapshot(
            self.board, sid, has_history=False, include_question_cards=True,
        ))

    def test_board_without_sessions_reads_native_log_and_skips_prewarm(self):
        path = self.add_codex_log(ROOT, log_message('assistant', 'native answer'))
        board = SimpleNamespace(lock=threading.Lock(), rollout_paths={ROOT: path}, transcripts={})

        self.assertIsNone(transcripts.warm_transcript_cache(board, ROOT))
        self.assertEqual(transcripts.read_transcript(board, ROOT)['messages'][0]['text'], 'native answer')
        self.assertIsNone(transcripts.cached_transcript_snapshot(board, ROOT, has_history=False))

    def test_mock_board_initializes_and_reuses_real_transcript_caches(self):
        path = self.add_codex_log(ROOT, log_message('assistant', 'cached answer'))
        board = Mock(lock=threading.RLock(), sessions=self.board.sessions)

        self.assertIsNone(transcripts.cached_transcript_snapshot(board, ROOT, has_history=False))
        board.rollout_paths = {ROOT: path}
        board.transcripts = {}
        warmed = transcripts.warm_transcript_cache(board, ROOT)
        self.assertEqual(warmed['messages'][0]['text'], 'cached answer')
        with patch.object(codex, '_sync_codex_file_entry', side_effect=AssertionError('unexpected native read')):
            self.assertEqual(transcripts.read_transcript(board, ROOT), warmed)

        with patch.object(transcripts.threading, 'Thread') as thread:
            transcripts.queue_transcript_prewarm(board, ROOT)
            transcripts.queue_transcript_prewarm(board, ROOT)
        queue, pending = board._transcript_prewarm
        self.assertEqual(queue.qsize(), 1)
        self.assertEqual(pending, {ROOT})
        thread.return_value.start.assert_called_once_with()

    def test_prewarm_queue_reports_full_and_retries(self):
        jobs, pending = self.board._transcript_prewarm = Queue(maxsize=1), set()
        self.assertTrue(transcripts.queue_transcript_prewarm(self.board, ROOT))
        self.assertTrue(transcripts.queue_transcript_prewarm(self.board, ROOT))
        self.assertFalse(transcripts.queue_transcript_prewarm(self.board, WORKER))
        self.assertEqual(pending, {ROOT})
        self.assertEqual(jobs.get_nowait(), ROOT)
        pending.remove(ROOT)
        self.assertTrue(transcripts.queue_transcript_prewarm(self.board, WORKER))

    def test_prefix_v2_wire_format_and_historical_edits(self):
        message = {
            'role': 'assistant', 'reply_source': 'cli', 'phase': 'final_answer', 'kind': 'worktree_deploy_event',
            'request_id': 'req-1', 'images': [{}], 'tool_steps': [{}, {}], 'asks_question': True,
            'worktree_conflict_child': True, 'worktree_conflict_state': 'running', 'worktree_conflict_manual': True,
            'worktree_conflict_attempt': 0, 'worktree_deploy_child': True, 'event_state': 'queued',
            'event_kind': 'deploy', 'dismissed': True, 'post_deploy_commit': {'status': 'saved', 'commit': 'abc'},
            'trigger': {'kind': 'workflow'}, 'team_meta': {
                'kind': 'role_reply', 'role_id': 'lead', 'is_intermediate': False, 'status': 'done',
                'resolved': True, 'gate_verdict': 'pass', 'checkpoint_kind': 'stage_confirm',
                'alert_id': 'alert-1', 'resolution': 'fixed',
            },
            'text': '发🚀',
        }
        signature = transcripts.transcript_prefix_sig_v2
        expected = 'v2:2:3:739c8cc1:57f5a307'
        self.assertEqual(signature([message, None]), expected)
        self.assertEqual(signature([message, {}]), expected)
        self.assertEqual(signature([]), 'v2:0:0:00000000:00000000')
        for change in (
            {'text': '改🚀'},
            {'worktree_conflict_state': 'blocked'},
            {'event_state': 'completed'},
            {'post_deploy_commit': dict(message['post_deploy_commit'], commit='xyz')},
            {'trigger': {'kind': 'schedule'}},
            {'team_meta': dict(message['team_meta'], is_intermediate=True)},
            {'team_meta': dict(message['team_meta'], is_intermediate=None)},
            {'team_meta': dict(message['team_meta'], resolved=False)},
            {'team_meta': dict(message['team_meta'], alert_state='reopened')},
        ):
            with self.subTest(change=change):
                self.assertNotEqual(signature([dict(message, **change), None]), expected)

    def test_messages_opts_into_team_suffix_with_v2(self):
        self.add_task(ROOT, is_team_root=True)
        teams.enable_team_session(ROOT, teams.daily_dev_preset(), virtual_root=True)
        teams.update_team_state(ROOT, status='completed')
        teams.append_ledger_entry(ROOT, 'user', 'first step')
        teams.append_ledger_entry(ROOT, 'user', 'historical conflict', meta={'request_id': 'worktree_conflict_old'})
        teams.append_ledger_entry(ROOT, 'role_reply', 'conflict resolved', role_id='lead')
        teams.append_ledger_entry(ROOT, 'user', 'next step')
        for index in range(10):
            teams.append_ledger_entry(ROOT, 'role_reply', f'reply {index}', role_id='lead')
        teams.append_ledger_entry(ROOT, 'system', 'status')
        teams.append_ledger_entry(ROOT, 'system', 'more status')
        before = self.get_messages(ROOT)
        teams.append_ledger_entry(ROOT, 'role_reply', 'new reply', role_id='lead')

        for pv in ({}, {'pv': 'invalid'}, {'pv': '1'}):
            result = self.get_messages(ROOT, before, **pv)
            self.assertNotIn('start', result)
            self.assertNotIn('prefix_sig_v2', result)
            self.assertEqual(result['messages'][-1]['text'], 'new reply')

        result = self.get_messages(ROOT, before, pv='2')
        self.assertEqual(result['start'], len(before['messages']) - 3)
        self.assertEqual([m['text'] for m in result['messages']], ['reply 9', 'status', 'more status', 'new reply'])
        prefix = before['messages'][:result['start']]
        self.assertEqual(result['prefix_sig'], transcripts.transcript_prefix_sig(prefix))
        self.assertEqual(result['prefix_sig_v2'], transcripts.transcript_prefix_sig_v2(prefix))

    def test_v2_replays_live_team_tail_and_stops_at_mode_divider(self):
        reply = {'role': 'assistant', 'team_meta': {'kind': 'role_reply'}}
        divider = {'role': 'assistant', 'team_meta': {'kind': 'mode_divider'}}
        live = {'role': 'assistant', 'team_meta': {'kind': 'role_live'}}
        deploy = {'role': 'event', 'event_state': 'running', 'kind': 'worktree_deploy_event'}
        conflict = {'role': 'event', 'worktree_conflict_state': 'running', 'worktree_conflict_child': True}
        for boundary in (reply, divider):
            data = {'messages': [{'role': 'user'}, reply, boundary, deploy, conflict, live, reply]}
            result = transcripts.transcript_since(data, 6, protocol_version=2)
            self.assertEqual(result['start'], 2)
            self.assertEqual(result['messages'], [boundary, deploy, conflict, live, reply])

    def test_complete_team_snapshot_is_borrowed_read_only_and_public_results_are_isolated(self):
        self.add_task(ROOT, is_team_root=True)
        teams.enable_team_session(ROOT, teams.daily_dev_preset(), virtual_root=True)
        teams.update_team_state(ROOT, status='completed')
        teams.append_ledger_entry(ROOT, 'user', 'prompt')
        teams.append_ledger_entry(ROOT, 'role_reply', 'answer', role_id='lead')
        team_snapshot = team_orchestrator.read_team_transcript(self.board, ROOT, include_question_cards=True)
        with patch.object(team_orchestrator, '_copy_team_transcript', side_effect=AssertionError('copied hot team')):
            first = self.get_messages(ROOT, include_meta=1)
        snapshot = transcripts.cached_transcript_snapshot(
            self.board, ROOT, has_history=True, include_question_cards=True,
        )
        cached = snapshot['result']
        self.assertIn('session_meta', first)
        self.assertNotIn('session_meta', cached)
        self.assertEqual(team_snapshot['messages'], cached['messages'])
        with patch.object(transcripts, '_read_projected_transcript', side_effect=AssertionError('rebuilt full timeline')):
            public = transcripts.read_transcript(self.board, ROOT, include_question_cards=True)
            public['messages'][-1]['team_meta']['is_intermediate'] = 'mutated'
            public['messages'].pop()
            borrowed = transcripts.read_transcript(self.board, ROOT, include_question_cards=True, copy_result=False)
        self.assertIs(borrowed, cached)
        self.assertEqual(borrowed['messages'], team_snapshot['messages'])

    def test_pure_team_timeline_uses_one_formatted_cache_entry(self):
        self.add_task(ROOT, is_team_root=True)
        teams.enable_team_session(ROOT, teams.daily_dev_preset(), virtual_root=True)
        teams.update_team_state(ROOT, status='completed')
        teams.append_ledger_entry(ROOT, 'user', 'prompt')
        teams.append_ledger_entry(ROOT, 'role_reply', 'answer', role_id='lead')
        result = transcripts.read_transcript(self.board, ROOT, copy_result=False)

        self.assertEqual(transcript_cache.transcript_cache_stats(self.board)['formatted']['entries'], 1)
        with (
            patch.object(WorktreeStore, 'list_worktrees', side_effect=AssertionError('scanned worktrees')),
            patch.object(WorktreeStore, 'get_repo_integrator_by_session', side_effect=AssertionError('queried integrator')),
            patch.object(teams, 'list_ledger_entries', side_effect=AssertionError('replayed ledger')),
        ):
            with patch.object(transcripts, '_has_worktree_control_tag',
                              wraps=transcripts._has_worktree_control_tag) as scan:
                snapshot = transcripts.cached_transcript_snapshot(self.board, ROOT, has_history=True)
                self.assertIs(snapshot['result'], result)
                calls = scan.call_count
                self.assertGreater(calls, 0)
                self.assertIs(transcripts.cached_transcript_snapshot(self.board, ROOT, has_history=True)['result'], result)
                self.assertEqual(scan.call_count, calls)
                rev = transcripts.turn_triggers.trigger_write_rev()
                with patch.object(transcripts.turn_triggers, 'trigger_write_rev', return_value=rev + 1):
                    self.assertIsNotNone(transcripts.cached_transcript_snapshot(self.board, ROOT, has_history=True))
                self.assertEqual(scan.call_count, calls * 2)
        with patch.object(followup_outbox, 'has_unlanded', side_effect=lambda sid: sid == ROOT):
            self.assertIsNone(transcripts.cached_transcript_snapshot(self.board, ROOT, has_history=True))

    def test_team_timeline_with_settled_deployment_keeps_full_snapshot(self):
        self.add_task(ROOT, is_team_root=True)
        teams.enable_team_session(ROOT, teams.daily_dev_preset(), virtual_root=True)
        teams.update_team_state(ROOT, status='completed')
        teams.append_ledger_entry(ROOT, 'user', 'prompt')
        teams.append_ledger_entry(ROOT, 'role_reply', 'answer', role_id='lead')
        store = self.board.worktree_store = WorktreeStore(self.data)
        store.create_worktree(
            ROOT, repo_root=str(self.data), worktree_path=str(self.data / 'worktree'), branch_name='feature',
            base_ref='main', base_commit='base', host='codex', managed_by_tower=True, status='merged', meta={
                'deploy_handoff': {'state': 'settled', 'target_branch': 'main', 'at': 10},
            },
        )

        result = transcripts.read_transcript(self.board, ROOT, copy_result=False)
        self.assertEqual(transcript_cache.transcript_cache_stats(self.board)['formatted']['entries'], 2)
        self.assertIn('worktree_deploy_event', {message.get('kind') for message in result['messages']})
        with patch.object(transcripts, '_read_projected_transcript', side_effect=AssertionError('rebuilt deployment')):
            snapshot = transcripts.cached_transcript_snapshot(self.board, ROOT, has_history=True)
            self.assertIs(snapshot['result'], result)
            self.assertIs(transcripts.read_transcript(self.board, ROOT, copy_result=False), result)

    def test_completed_team_cache_preserves_native_images_and_invalidates_sources(self):
        team_task = self.add_task(ROOT, provider='antigravity')
        root_log = self.data / 'transcript.jsonl'
        root_log.write_text('native', encoding='utf-8')
        self.board.antigravity_transcripts[ROOT] = root_log
        self.add_codex_log(WORKER, log_message('user', 'image question', image=True))
        teams.enable_team_session(ROOT, teams.daily_dev_preset())
        teams.update_team_state(ROOT, status='completed')
        teams.append_ledger_entry(ROOT, 'user', 'image question', meta={
            'native_session_id': WORKER,
            'single_model_message': {
                'role': 'user', 'text': 'image question', 'request_id': 'team_req_test',
                'images': [{'url': f'/api/sessions/{WORKER}/images/0/0'}],
            },
        })
        with (
            patch.object(teams, 'list_ledger_entries', wraps=teams.list_ledger_entries) as ledger,
            patch.object(team_orchestrator, 'read_raw_host_transcript', return_value={'messages': []}) as native,
        ):
            first = team_orchestrator.read_team_transcript(self.board, ROOT, include_question_cards=True)
            first['messages'][0]['images'][0]['url'] = 'changed by caller'
            mapped = {}
            hit = team_orchestrator.read_team_transcript(
                self.board, ROOT, native_images=mapped, include_question_cards=True,
            )
            self.assertEqual(hit['messages'][0]['images'][0]['url'], f'/api/sessions/{ROOT}/images/0/0')
            self.assertEqual(mapped, {(0, 0): (WORKER, 0, 0)})
            self.assertEqual(
                transcripts.read_transcript_image(self.board, ROOT, 0, 0, include_question_cards=True),
                ('image/png', PNG),
            )
            ledger.assert_called_once_with(ROOT)
            native.assert_called_once_with(self.board, ROOT)
            first_response = self.get_messages(ROOT)
            with patch.object(routes, 'read_transcript', side_effect=AssertionError('unchanged request read the team')):
                self.assertTrue(self.get_messages(ROOT, first_response)['unchanged'])

            with (
                patch.object(followup_outbox, 'has_unlanded', side_effect=lambda sid: sid == ROOT),
                patch.object(followup_outbox, 'reconcile') as reconcile,
            ):
                team_orchestrator.read_team_transcript(self.board, ROOT, include_question_cards=True)
                reconcile.assert_called_once_with(ROOT, [{'role': 'user', 'request_id': 'team_req_test'}])
            native.assert_called_once()

            old_stamp = events.content_stamp(self.board, team_task)
            root_log.write_text('native updated', encoding='utf-8')
            self.assertNotEqual(events.content_stamp(self.board, team_task), old_stamp)
            team_orchestrator.read_team_transcript(self.board, ROOT, include_question_cards=True)
            ledger.assert_called_once()
            self.assertEqual(native.call_count, 2)

            teams.append_ledger_entry(ROOT, 'system', 'new ledger entry')
            refreshed = team_orchestrator.read_team_transcript(self.board, ROOT, include_question_cards=True)
            self.assertEqual(refreshed['messages'][-1]['text'], 'new ledger entry')
            self.assertEqual(ledger.call_count, 2)
            self.assertEqual(native.call_count, 3)
            self.assertNotEqual(refreshed['revision'], hit['revision'])

    def test_disabled_team_prewarm_uses_coordinator_status_and_invalidates_native_delta(self):
        self.add_task(ROOT, provider='antigravity', is_team_root=True, status='idle')
        log = self.add_codex_log(WORKER, log_message('user', 'original prompt') + log_message('assistant', 'first delta'))
        config = teams.daily_dev_preset()
        teams.enable_team_session(ROOT, config, virtual_root=True, bind_role_id='lead',
                                  bind_worker_sid=WORKER, bind_provider='codex', bind_native_id=WORKER)
        teams.append_ledger_entry(ROOT, 'user', 'original prompt')
        teams.disable_team_session(ROOT, baseline_count=1)
        with patch.object(team_orchestrator, 'read_raw_host_transcript', wraps=transcripts.read_raw_host_transcript) as native:
            warmed = transcripts.warm_transcript_cache(self.board, ROOT)
            self.assertEqual(warmed['messages'][-1]['text'], 'first delta')
            first = self.get_messages(ROOT)
            native.assert_called_once_with(self.board, WORKER)
            with log.open('a', encoding='utf-8') as out:
                out.write(log_message('assistant', 'later delta'))
            updated = self.get_messages(ROOT, first)
            self.assertNotEqual(first['stamp'], updated['stamp'])
            self.assertEqual(updated['messages'][-1]['text'], 'later delta')
            self.assertEqual(native.call_count, 2)

    def test_team_snapshots_keep_question_cards_out_of_default_and_allow_ledger_only(self):
        self.add_task(ROOT, is_team_root=True)
        teams.enable_team_session(ROOT, teams.daily_dev_preset(), virtual_root=True)
        teams.append_ledger_entry(ROOT, 'user', 'visible')
        teams.append_ledger_entry(ROOT, 'user_confirmation', 'answered')
        with patch.object(teams, 'list_ledger_entries', wraps=teams.list_ledger_entries) as ledger:
            default = team_orchestrator.read_team_transcript(self.board, ROOT)
            with_cards = team_orchestrator.read_team_transcript(self.board, ROOT, include_question_cards=True)
            ledger_only = team_orchestrator.read_team_transcript(self.board, ROOT, ledger_only=True)
            self.assertEqual(default['messages'], ledger_only['messages'])
            self.assertEqual([item['text'] for item in with_cards['messages']], ['visible', 'answered'])
            self.assertEqual(team_orchestrator.read_team_transcript(self.board, ROOT), default)
            self.assertEqual(ledger.call_count, 2)

    def test_running_team_reuses_ledger_across_state_updates_but_refreshes_live_tail(self):
        self.add_task(ROOT, status='running', is_team_root=True, turn_started_at=10.0)
        teams.enable_team_session(ROOT, teams.daily_dev_preset(), virtual_root=True)
        teams.append_ledger_entry(ROOT, 'user', 'historical')
        teams.update_team_state(ROOT, status='running', active_worker_sid=WORKER, active_role_id='lead')
        with (
            patch.object(teams, 'list_ledger_entries', wraps=teams.list_ledger_entries) as ledger,
            patch.object(team_orchestrator, '_format_team_ledger', wraps=team_orchestrator._format_team_ledger) as format_entries,
            patch.object(team_orchestrator, 'time', SimpleNamespace(time=Mock(side_effect=[11.0, 13.5]))),
            patch.object(team_orchestrator, 'read_raw_host_transcript', side_effect=[
                {'messages': [{'role': 'assistant', 'text': 'partial'}]},
                {'messages': [{'role': 'assistant', 'text': 'expanded'}]},
            ]) as native,
        ):
            first = team_orchestrator.read_team_transcript(self.board, ROOT)
            teams.update_team_state(ROOT, active_harness='cli')
            second = team_orchestrator.read_team_transcript(self.board, ROOT)
        self.assertEqual([m['text'] for m in first['messages']], ['historical', 'partial'])
        self.assertEqual([m['text'] for m in second['messages']], ['historical', 'expanded'])
        self.assertEqual(first['current_turn_metrics']['duration_ms'], 1000)
        self.assertEqual(second['current_turn_metrics']['duration_ms'], 3500)
        self.assertEqual(second['current_turn_metrics']['active_roles'][0]['duration_ms'], 3500)
        self.assertEqual(native.call_count, 2)
        ledger.assert_called_once_with(ROOT)
        format_entries.assert_called_once()

    def test_running_team_same_length_body_and_phase_changes_invalidate_revision(self):
        task = self.add_task(ROOT, status='running', is_team_root=True)
        teams.enable_team_session(ROOT, teams.daily_dev_preset(), virtual_root=True)
        teams.append_ledger_entry(ROOT, 'user', 'prompt')
        teams.update_team_state(ROOT, status='running', active_worker_sid=WORKER, active_role_id='lead')
        live = {'role': 'assistant', 'phase': 'commentary', 'text': 'draft A'}
        with patch.object(team_orchestrator, 'read_raw_host_transcript', return_value={'messages': [live]}):
            initial = self.get_messages(ROOT)
            self.assertEqual(initial['messages'][-1]['team_meta']['kind'], 'role_live')
            self.assertGreater(initial['revision'], 0)
            self.assertLess(initial['revision'], 2**53)
            self.assertTrue(self.get_messages(ROOT, initial)['unchanged'])

            live['text'] = 'draft B'
            edited = self.get_messages(ROOT, initial)
            self.assertEqual(edited['stamp'], initial['stamp'])
            self.assertEqual(len(edited['messages']), len(initial['messages']))
            self.assertNotEqual(edited['revision'], initial['revision'])
            self.assertFalse(edited.get('unchanged', False))
            self.assertEqual(edited['messages'][-1]['text'], 'draft B')

            live['phase'] = 'final_answer'
            phased = self.get_messages(ROOT, edited)
            self.assertEqual(phased['stamp'], edited['stamp'])
            self.assertNotEqual(phased['revision'], edited['revision'])
            self.assertFalse(phased.get('unchanged', False))
            self.assertEqual(phased['messages'][-1]['phase'], 'final_answer')

        teams.append_ledger_entry(ROOT, 'role_reply', 'final B', role_id='lead')
        teams.update_team_state(ROOT, status='completed')
        task['status'] = 'completed'
        finished = self.get_messages(ROOT, phased)
        self.assertEqual(len(finished['messages']), len(phased['messages']))
        self.assertNotEqual(finished['revision'], phased['revision'])
        self.assertFalse(finished.get('unchanged', False))
        self.assertEqual(finished['messages'][-1]['team_meta']['kind'], 'role_reply')
        self.assertEqual(finished['messages'][-1]['text'], 'final B')

    def test_team_snapshot_reuses_transcript_after_outbox_lands_and_expires_on_reply(self):
        task = self.add_task(ROOT, is_team_root=True, status='idle')
        teams.enable_team_session(ROOT, teams.daily_dev_preset(), virtual_root=True)
        teams.append_ledger_entry(ROOT, 'user', 'prompt')
        warmed = self.get_messages(ROOT)
        base_stamp = events.content_stamp(self.board, task, include_outbox=False)
        self.assertEqual(warmed['stamp'], base_stamp)

        # Model the race where the response stamp was sampled before landing,
        # while the subsequent fast-path guard already sees no unlanded rows.
        with patch.object(followup_outbox, 'session_stamp', return_value='1:10.000000:1234abcd'):
            previous = dict(warmed, stamp=events.content_stamp(self.board, task))
            self.assertTrue(previous['stamp'].startswith(base_stamp + ':o'))
            self.assertFalse(followup_outbox.has_unlanded(ROOT))
            with patch.object(routes, 'read_transcript', side_effect=AssertionError('snapshot cache missed')):
                hit = self.get_messages(ROOT, previous)
            self.assertTrue(hit['unchanged'])
            self.assertEqual(hit['stamp'], previous['stamp'])
            self.assertFalse(self.get_messages(ROOT, warmed).get('unchanged', False))

            teams.append_ledger_entry(ROOT, 'role_reply', 'new answer', role_id='lead')
            teams.update_team_state(ROOT, status='completed')
            task['status'] = 'completed'
            with patch.object(routes, 'read_transcript', wraps=transcripts.read_transcript) as read:
                updated = self.get_messages(ROOT, previous)
                read.assert_called_once()
            self.assertFalse(updated.get('unchanged', False))
            self.assertNotEqual(updated['stamp'], hit['stamp'])
            self.assertNotEqual(updated['revision'], hit['revision'])
            self.assertEqual(updated['messages'][-1]['text'], 'new answer')

    def test_candidates_prioritize_recent_completions_and_changed_stamps(self):
        current = {str(i): ('completed', 'a', i, False) for i in range(1, 9)}
        current['archived'] = ('completed', 'a', 20, True)
        current['active'] = ('running', 'a', 24, False)
        self.assertEqual(events.detect_prewarm_candidates(None, current), ['8', '7', '6', '5', '4', '3'])
        previous = dict(current)
        current.update({
            'active': ('completed', 'a', 24, False),
            'archived': ('completed', 'b', 20, True),
            'new': ('completed', 'a', 19, False),
            '8': ('completed', 'b', 8, False),
            '7': ('running', 'b', 7, False),
        })
        self.assertEqual(events.detect_prewarm_candidates(previous, current), ['active', 'new', '8'])

    def test_bounded_watch_only_enqueues_when_explicitly_enabled(self):
        def signature(_board, *, transcript_snapshot):
            if transcript_snapshot is not None:
                transcript_snapshot[ROOT] = ('completed', 'a', 1, False)
            return 'signature'

        with (
            patch.object(events, 'replay_pending_spool'),
            patch.object(events, 'board_signature', side_effect=signature),
            patch.object(transcripts, 'queue_transcript_prewarm') as enqueue,
        ):
            events.watch_board_events(self.board, rounds=1)
            enqueue.assert_not_called()
            self.board.enable_transcript_prewarm = True
            events.watch_board_events(self.board, rounds=1)
            enqueue.assert_called_once_with(self.board, ROOT)

    def test_prewarm_and_http_unchanged_then_accurate_incremental_update(self):
        log = self.add_codex_log(ROOT, log_message('user', 'first prompt') + log_message('assistant', 'first answer'))
        warmed = transcripts.warm_transcript_cache(self.board, ROOT)
        with patch.object(codex, '_sync_codex_file_entry', side_effect=AssertionError('warm read parsed the log')):
            first = self.get_messages(ROOT)
        self.assertEqual(first['messages'], warmed['messages'])
        with patch.object(routes, 'read_transcript', side_effect=AssertionError('unchanged request read the transcript')):
            unchanged = self.get_messages(ROOT, first)
        self.assertTrue(unchanged['unchanged'])
        self.assertEqual(unchanged['messages'], [])
        self.assertEqual(unchanged['start'], 2)
        self.assertEqual(unchanged['total'], 2)
        self.assertEqual(unchanged['followup'], {'status': 'completed'})
        self.assertEqual(unchanged['queued_messages'], [{'request_id': 'queued'}])
        self.assertEqual(unchanged['outbox'], [{'requestId': 'out'}])

        with (
            patch.object(followup_outbox, 'has_unlanded', return_value=True),
            patch.object(routes, 'read_transcript', wraps=transcripts.read_transcript) as read,
        ):
            self.get_messages(ROOT, first)
            read.assert_called_once_with(self.board, ROOT, ledger_only=False, include_question_cards=True,
                                         copy_result=False)

        with log.open('a', encoding='utf-8') as out:
            out.write(log_message('user', 'second prompt') + log_message('assistant', 'second answer'))
        second = self.get_messages(ROOT)
        with log.open('a', encoding='utf-8') as out:
            out.write(log_message('user', 'third prompt') + log_message('assistant', 'third answer'))
        updated = self.get_messages(ROOT, second)
        self.assertNotEqual(updated['stamp'], second['stamp'])
        self.assertFalse(updated.get('unchanged'))
        self.assertEqual(updated['start'], 2)
        self.assertEqual(updated['total'], 6)
        self.assertEqual([m['text'] for m in updated['messages']],
                         ['second prompt', 'second answer', 'third prompt', 'third answer'])

    def test_same_size_rewrite_never_reuses_stale_response(self):
        log = self.add_codex_log(ROOT, log_message('assistant', 'before'))
        first = self.get_messages(ROOT)
        old_size = log.stat().st_size
        log.write_text(log_message('assistant', 'update'), encoding='utf-8')
        self.assertEqual(log.stat().st_size, old_size)
        second = self.get_messages(ROOT, first)
        self.assertNotEqual(second['stamp'], first['stamp'])
        self.assertFalse(second.get('unchanged'))
        self.assertEqual(second['messages'][0]['text'], 'update')

    def test_cold_parse_of_one_session_does_not_block_another(self):
        self.add_codex_log(ROOT, log_message('assistant', 'first'))
        self.add_codex_log(WORKER, log_message('assistant', 'second'))
        parsing_first = threading.Event()
        release_first = threading.Event()
        sync = codex._sync_codex_file_entry

        def slow_first(board, key, path):
            if path == self.board.rollout_paths[ROOT]:
                parsing_first.set()
                if not release_first.wait(5):
                    raise AssertionError('first parser was not released')
            return sync(board, key, path)

        with patch.object(codex, '_sync_codex_file_entry', side_effect=slow_first), ThreadPoolExecutor(2) as pool:
            first = pool.submit(transcripts.read_transcript, self.board, ROOT)
            try:
                self.assertTrue(parsing_first.wait(2))
                second = pool.submit(transcripts.read_transcript, self.board, WORKER)
                self.assertEqual(second.result(timeout=2)['messages'][0]['text'], 'second')
                self.assertFalse(first.done())
            finally:
                release_first.set()
            self.assertEqual(first.result(timeout=2)['messages'][0]['text'], 'first')

    def test_read_raw_host_transcript_falls_back_to_task_provider_when_session_hosts_missing_or_corrupt(self):
        self.add_task(ROOT, provider='antigravity')
        expected = {'messages': [{'role': 'assistant', 'text': 'from antigravity'}], 'revision': 7}
        with (
            patch.object(transcripts.session_hosts, 'owner', return_value={'session_id': ROOT, 'provider': 'codex', 'native_session_id': ROOT}),
            patch.object(transcripts, 'read_antigravity_transcript', return_value=expected) as read_ag,
        ):
            res = transcripts.read_raw_host_transcript(self.board, ROOT)
        self.assertEqual(res['messages'][0]['text'], 'from antigravity')
        read_ag.assert_called_once()

        self.add_task(WORKER, provider='antigravity')
        with (
            patch.object(transcripts.session_hosts, 'owner', side_effect=RuntimeError('database disk image is malformed')),
            patch.object(transcripts, 'read_antigravity_transcript', return_value=expected) as read_ag2,
        ):
            res2 = transcripts.read_raw_host_transcript(self.board, WORKER)
        self.assertEqual(res2['messages'][0]['text'], 'from antigravity')
        read_ag2.assert_called_once()

    def test_integrator_transcript_handles_superseded_batch_without_keyerror(self):
        integrator = {
            'session_id': ROOT,
            'active_run_session_id': None,
            'meta': {
                'events': [],
                'batches': [{
                    'batch_id': 'b-18',
                    'batch_seq': 18,
                    'batch_size': 1,
                    'kind': 'deploy',
                    'state': 'superseded',
                    'target_branch': 'main',
                    'target_commit': 'abc1234',
                    'run_session_id': None,
                    'started_at': None,
                    'queued_at': 100.0,
                    'completed_at': 105.0,
                    'message': '服务重启时该批次尚未开始执行，已自动重新排队',
                    'post_deploy_commit': None,
                    'sources': [],
                    'source_sessions': [],
                }],
            },
        }
        result = transcripts._integrator_transcript(self.board, integrator, set(), False, {})
        completed = [m for m in result['messages'] if m.get('event_state') == 'superseded']
        self.assertEqual(len(completed), 1)
        self.assertIn('自动重新排队', completed[0]['text'])


if __name__ == '__main__':
    unittest.main()
