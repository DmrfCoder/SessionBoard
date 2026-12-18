"""Regression coverage for conflict turns kept in their original session."""
import json
import sys
from pathlib import Path
from threading import RLock
from types import SimpleNamespace
import time
from unittest.mock import Mock, patch
from urllib.parse import urlencode
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

import session_hosts
from scripts.read_session import concise_messages, read_offline
from tatai import paths
from tatai.core import events, team_orchestrator, teams, transcripts
from tatai.core.board import Board
from tatai.storage.stores import WorktreeStore
from tatai.web import routes, summary
from tatai.web.handlers import worktree as handler
from tatai.web.handlers.peers import PeerHandlers
from tests.test_worktree_core import GitWorktreeFixture


class WorktreeConflictIsolationTests(GitWorktreeFixture):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(paths, 'DATA_DIR', self.data))
        self.enterContext(patch.object(paths, 'READ_MARKERS_FILE', self.data / 'read-markers.json'))
        self.enterContext(patch.object(session_hosts, 'DB', self.data / 'session-hosts.sqlite3'))
        self.addCleanup(teams._invalidate_cache)
        self.sid = str(uuid.uuid4())
        self.row, self.checkout = self.create(self.sid)
        self.at = time.time() - 60
        self.task = {
            'session_id': self.sid, 'cwd': str(self.checkout), 'status': 'completed', 'provider': 'codex',
            'observed_by_board': True, 'prompt_at': self.at - 7, 'completed_at': self.at, 'updated_at': self.at,
            'last_activity_at': self.at, 'app_unread': True, 'last_turn_tokens': 24,
            'last_turn_duration_ms': 7000, 'last_turn_usage': {'total_tokens': 24}, 'title': '业务会话',
        }
        self.other_sid = str(uuid.uuid4())
        other = dict(self.task, session_id=self.other_sid, last_activity_at=self.at + 1,
                     cwd=str(self.repo), app_unread=False)
        self.board = SimpleNamespace(
            lock=RLock(), worktree_store=self.store, sessions={self.sid: self.task, self.other_sid: other},
            followups={}, pending_cli_followups={}, rollout_paths={}, archived_sessions={}, read_markers={},
            transcripts={}, excluded_sessions=set(), bump_event_seq=Mock(), record_followup_request=Mock(),
        )
        self.addCleanup(team_orchestrator._active_stop_events.pop, self.sid, None)

    def prepare(self, *, prompt=None):
        with self.board.lock:
            self.row = handler.arm_worktree_auto_merge(self.board, self.sid, request_id='business_request', prompt=prompt)
            job = handler._create_turn_integration(self.store, self.row)
            job = handler._transition_integration_job(
                self.store, self.row, job, 'blocked', blocker='merge_conflict', armed=False,
                meta={'conflict_files': ['module/file.py']},
            )
            return handler._prepare_conflict_resolution(self.board, self.sid, self.row, self.store, job)

    def transition(self, job, state, **kwargs):
        with self.board.lock:
            return handler._transition_integration_job(self.store, self.row, job, state, **kwargs)

    def guard(self):
        return self.store.get_worktree(self.sid)['meta'].get('conflict_activity_guard')

    def summaries(self):
        return routes._session_summary_rows(self.board, is_local=True)

    def assert_unread(self, expected):
        row = next(item for item in self.summaries() if item['session_id'] == self.sid)
        self.assertEqual(row['unread'], expected)
        self.assertNotIn('_conflict_alert_unread', row)
        menu = summary.build_summary(self.board)
        peer = PeerHandlers()
        peer.server = self.board
        local = peer._local_computer_info()
        self.assertEqual((menu['unread_count'], menu['attention_count']), (expected, expected))
        self.assertEqual((local['unreadCount'], local['attentionCount']), (expected, expected))
        return row

    def activity_from_conflict(self, status):
        self.task.update(status=status, prompt_at=time.time(), updated_at=time.time(),
                         last_activity_at=time.time(), app_unread=True, last_turn_tokens=1000,
                         last_turn_duration_ms=10, last_turn_usage={'total_tokens': 1000})

    def test_projection_keeps_order_both_during_and_after_repair(self):
        self.board.read_markers[self.sid] = self.at
        job, _, request_id = self.prepare()
        self.activity_from_conflict('running')
        self.board.followups[self.sid]['status'] = 'running'
        sig_running = events.board_signature(self.board)
        self.assertEqual(handler._classify_auto_merge_turn(self.board, self.sid), ('running', None))
        self.assertEqual(self.guard()['request_id'], request_id)
        running = self.assert_unread(False)
        self.assertTrue(running['worktree_conflict_running'])
        self.assertEqual(running['status'], 'running')
        self.assertEqual(self.summaries()[0]['session_id'], self.other_sid)
        for field in ('last_activity_at', 'last_turn_tokens', 'last_turn_duration_ms', 'last_turn_usage'):
            self.assertEqual(running[field], self.guard()['baseline'][field])

        self.board.read_markers.clear()
        self.assert_unread(True)
        self.board.read_markers[self.sid] = self.at
        self.activity_from_conflict('completed')
        self.board.followups[self.sid]['status'] = 'completed'
        queued = self.transition(job, 'queued', armed=True)
        self.assertFalse(self.guard()['active'])
        self.transition(queued, 'merged', armed=False)
        self.board.worktree_store = WorktreeStore(self.data)
        self.task.update(updated_at=time.time() + 10, last_activity_at=time.time() + 10)
        done = self.assert_unread(False)
        self.assertFalse(done['worktree_conflict_running'])
        self.assertEqual(done['last_activity_at'], self.at)
        self.assertEqual(done['last_turn_tokens'], 24)
        self.assertEqual(done['last_turn_duration_ms'], 7000)
        self.assertEqual(done['last_turn_usage'], {'total_tokens': 24})
        self.assertEqual(self.task['last_turn_tokens'], 1000)
        cached_activity = {}
        self.assertNotEqual(events.board_signature(self.board, transcript_snapshot=cached_activity), sig_running)
        self.assertEqual(cached_activity[self.sid][2], self.at)

    def test_deploy_after_conflict_uses_business_baseline_and_advances_read_marker(self):
        job, _, _ = self.prepare(prompt='请合回主干后部署到生产环境')
        self.assertTrue(job['deploy_requested'])
        self.activity_from_conflict('completed')
        self.board.followups[self.sid]['status'] = 'completed'
        queued = self.transition(job, 'queued', armed=True)
        self.transition(queued, 'merged', armed=False)
        baseline = self.guard()['baseline']
        started = self.guard()['settled_at'] + 5
        child_sid = str(uuid.uuid4())
        child = self.board.sessions[child_sid] = {
            'session_id': child_sid, 'cwd': str(self.repo), 'provider': 'codex',
            'observed_by_board': True, 'turn_id': 'deploy-turn',
        }
        # Exercise the direct handoff shape used by existing non-integrator jobs.
        launch_id = str(uuid.uuid4())
        self.store.update_worktree_meta(self.sid, {'deploy_handoff': {
            'state': 'queued', 'target_branch': 'main', 'merged_commit': 'merged-head',
            'request_at': started, 'at': started, 'launch_id': launch_id,
        }})
        with patch.object(handler.time, 'time', return_value=started):
            handler._finish_deploy_handoff(self.board, self.store, self.sid, launch_id, sid=child_sid)
        self.board.mark_read = Mock(side_effect=lambda sid: Board.mark_read(self.board, sid))

        def assert_projection(status, activity, unread):
            row = routes.serialize_session_by_id(self.board, self.sid)
            self.assertEqual((row['status'], row['last_activity_at'], row['unread']), (status, activity, unread))
            self.assertFalse(row['worktree_conflict_running'])
            for field in ('last_turn_tokens', 'last_turn_duration_ms', 'last_turn_usage'):
                self.assertEqual(row[field], baseline[field])
            self.assertEqual(self.summaries()[0]['session_id'], self.sid if activity > self.at + 1 else self.other_sid)
            menu = summary.build_summary(self.board)
            self.assertEqual((menu['total_count'], menu['running_count'], menu['unread_count']),
                             (2, int(status == 'running'), int(unread)))
            snapshot = {}
            events.board_signature(self.board, transcript_snapshot=snapshot)
            self.assertEqual(set(snapshot), {self.sid, self.other_sid})
            self.assertEqual((snapshot[self.sid][0], snapshot[self.sid][2]), (status, activity))
            return row

        for offset, child_status in enumerate(('completed', 'failed')):
            with self.subTest(child_status=child_status):
                self.board.read_markers[self.sid] = self.at
                child.pop('completed_at', None)
                child.update(status='running', turn_started_at=started, current_turn_tokens=42)
                running = assert_projection('running', self.at, False)
                self.assertEqual((running['turn_started_at'], running['current_turn_tokens']), (started, 42))
                self.assertTrue(running['worktree_deploy_running'])
                self.assertEqual(self.task['status'], 'completed')
                self.assertNotIn('turn_started_at', self.task)
                self.assertEqual(self.task['last_turn_tokens'], 1000)

                finished = started + 5 + offset
                child.update(status=child_status, completed_at=finished)
                done = assert_projection('completed', finished, True)
                self.assertFalse(done['worktree_deploy_running'])
                self.assertEqual(done['worktree']['deploy_completed'], child_status == 'completed')
                self.board.mark_read(self.sid)
                self.assertEqual(self.board.read_markers[self.sid], self.at)
                handler.mark_deploy_children_read(self.board, self.sid)
                self.board.mark_read.assert_called_with(child_sid)
                self.assertEqual(self.board.read_markers[self.sid], finished)
                self.assertFalse(self.guard()['baseline']['app_unread'])
                assert_projection('completed', finished, False)

    def test_blocked_alert_is_read_once_and_retry_keeps_business_baseline(self):
        job, _, _ = self.prepare()
        self.activity_from_conflict('completed')
        self.board.followups[self.sid]['status'] = 'failed'
        self.board.read_markers[self.sid] = self.at
        self.store.patch_integration_job_meta(job['job_id'], {'repair_dispatched': True})
        with self.board.lock:
            fresh = self.store.get_worktree(self.sid)
            self.assertTrue(handler._observe_integration_turn(self.board, self.store, fresh, True, {}))
        blocked = self.store.get_integration_job(job['job_id'])
        self.assertEqual(blocked['blocker'], 'turn_failed')
        self.assertTrue(self.guard()['alert_unread'])
        self.assertFalse(self.guard()['active'])
        self.assert_unread(True)
        alert_signature = events.board_signature(self.board)
        Board.mark_read(self.board, self.sid)
        self.assertEqual(self.board.read_markers[self.sid], self.at)
        self.assertFalse(self.guard()['alert_unread'])
        self.assertFalse(self.guard()['baseline']['app_unread'])
        self.assertNotEqual(events.board_signature(self.board), alert_signature)
        self.task['app_unread'] = True
        self.assert_unread(False)
        self.transition(blocked, 'blocked', blocker='turn_failed', armed=False)
        self.assert_unread(False)

        with self.board.lock:
            prepared = handler._prepare_conflict_resolution(
                self.board, self.sid, self.row, self.store, self.store.get_integration_job(job['job_id']), manual=True,
            )
        self.assertTrue(self.guard()['manual'])
        self.assertEqual(prepared[0]['conflict_attempts'], 2)
        self.assertEqual(self.guard()['baseline']['last_activity_at'], self.at)
        self.assert_unread(False)

    def test_dispatch_error_and_new_business_turns(self):
        prepared = self.prepare()
        with patch('tatai.core.dispatch.dispatch_worktree_conflict_followup', side_effect=RuntimeError('launch failed')):
            with self.assertLogs(handler._LOG, level='ERROR'):
                handler._dispatch_conflict_resolution(self.board, self.sid, self.row, self.store, prepared)
        self.assertTrue(self.guard()['alert_unread'])
        self.assertFalse(self.guard()['active'])
        with self.board.lock:
            handler.arm_worktree_auto_merge(self.board, self.sid, request_id='next_business')
        self.assertIsNone(self.guard())

    def test_desktop_start_expires_settled_guard_but_watcher_completion_does_not(self):
        job, _, _ = self.prepare()
        self.activity_from_conflict('completed')
        self.transition(job, 'merged', armed=False)
        self.board.read_markers[self.sid] = self.at
        later = self.guard()['settled_at'] + 5
        self.task.update(last_activity_at=later, updated_at=later, completed_at=later)
        self.assert_unread(False)
        self.task['prompt_at'] = later
        self.assertEqual(self.assert_unread(True)['last_activity_at'], later)
        self.board.followups[self.sid]['status'] = 'completed'
        Board.record_rollout_event(self.board, self.sid, 'user_message', later, 'native-turn', '新业务')
        self.assertIsNone(self.guard())

    def test_legacy_and_live_native_messages_are_grouped_until_the_next_user(self):
        history = [
            {'role': 'user', 'text': '上轮业务'},
            {'role': 'assistant', 'text': '业务终答', 'phase': 'final_answer'},
            {'role': 'user', 'text': '【Tower 内部任务】解冲突并复测（第 3 次）\n目标主干分支：release/v2\n'
                                     '冲突文件：\n- \'path with space.py\'\n- a/b.py\n后续说明'},
            {'role': 'assistant', 'text': '历史解冲突终答', 'phase': 'final_answer'},
            {'role': 'user', 'team_meta': {'kind': 'user_confirmation'}, 'text': '内部轮次确认'},
            {'role': 'user', 'worktree_deploy_child': True, 'text': '部署子会话'},
            {'role': 'user', 'text': '另一次解冲突', 'request_id': 'worktree_conflict_live'},
            {'role': 'assistant', 'text': '内部过程', 'phase': 'commentary'},
            {'role': 'assistant', 'text': '内部终答', 'phase': 'final_answer'},
            {'role': 'user', 'text': '新业务轮'},
            {'role': 'assistant', 'text': '新业务回复', 'phase': 'final_answer'},
        ]
        for host in ('codex', 'claude', 'antigravity'):
            with self.subTest(host=host):
                self.task['provider'] = host
                raw = {'messages': history, 'revision': 12}
                with patch.object(transcripts, '_read_session_transcript', return_value=raw):
                    result = transcripts.read_transcript(self.board, self.sid, include_question_cards=True)
                messages = result['messages']
                self.assertEqual([msg.get('worktree_conflict_group') for msg in messages],
                                 [None, None] + ['conflict:idx:2'] * 4 + ['conflict:worktree_conflict_live'] * 3
                                 + [None, None])
                self.assertEqual([i for i, msg in enumerate(messages) if msg.get('worktree_conflict_trigger')], [2, 6])
                self.assertEqual(messages[3]['worktree_conflict_attempt'], 3)
                self.assertEqual(messages[3]['worktree_conflict_branch'], 'release/v2')
                self.assertEqual(messages[3]['worktree_conflict_files'], ['path with space.py', 'a/b.py'])
                self.assertIs(transcripts.transcript_since(result, 8), result)
                self.assertEqual(concise_messages(messages), history[:2] + history[-2:])
                self.assertTrue(all('worktree_conflict_child' not in msg for msg in history))

    def read_messages(self, **query):
        url = f'/api/sessions/{self.sid}/messages'
        request = SimpleNamespace(
            server=self.board, path=url + '?' + urlencode(query),
            current_principal=lambda: SimpleNamespace(kind='owner'), send_json=Mock(),
            _session_followup_payload=Mock(return_value=({}, [], False)), _public_queued_messages=lambda _: [],
        )
        with patch.object(routes, '_session_questions', return_value={}):
            routes.get_messages(request, url, routes.MESSAGE_PATH_RE.fullmatch(url))
        status, result = request.send_json.call_args.args
        self.assertEqual(status, 200)
        return result, request._session_followup_payload.call_args.kwargs['messages']

    def test_native_cache_and_final_only_follow_conflict_state_without_log_append(self):
        job, prompt, request_id = self.prepare()
        self.board.followups[self.sid]['status'] = 'completed'
        path = self.data / 'rollout.jsonl'
        native = []
        for role, text in [('user', '业务'), ('assistant', '业务终答'),
                           ('user', prompt), ('assistant', '解冲突终答')]:
            native.append(json.dumps({
                'timestamp': time.time(), 'type': 'response_item',
                'payload': {'type': 'message', 'role': role, 'content': [{
                    'type': 'input_text' if role == 'user' else 'output_text', 'text': text,
                }]},
            }))
        path.write_text('\n'.join(native) + '\n', encoding='utf-8')
        self.board.rollout_paths[self.sid] = path
        running, landed = self.read_messages()
        self.assertEqual(running['messages'][-1]['worktree_conflict_state'], 'running')
        self.assertEqual(running['messages'][-1]['worktree_conflict_files'], ['module/file.py'])
        self.assertEqual([m['text'] for m in landed], ['业务', '业务终答'])
        self.assertIsNone(transcripts.cached_transcript_snapshot(self.board, self.sid, has_history=False))

        self.transition(job, 'blocked', blocker='git_error', armed=False)
        blocked, _ = self.read_messages(since=len(running['messages']), rev=running['revision'], stamp=running['stamp'])
        self.assertNotEqual(running['revision'], blocked['revision'])
        self.assertNotEqual(running['stamp'], blocked['stamp'])
        self.assertEqual(blocked['messages'][-1]['worktree_conflict_state'], 'blocked')
        snapshot = transcripts.cached_transcript_snapshot(
            self.board, self.sid, has_history=False, include_question_cards=True,
        )
        self.assertEqual(snapshot['result']['messages'], blocked['messages'])
        with patch.object(transcripts, '_read_projected_transcript', side_effect=AssertionError('rebuilt conflict timeline')):
            self.assertTrue(self.read_messages(since=4, rev=blocked['revision'], stamp=blocked['stamp'])[0]['unchanged'])

        # Editing an attempt in place can leave the board stamp and native log
        # intact, but it must invalidate the projected snapshot.
        attempts = self.store.get_integration_job(job['job_id'])['meta']['conflict_requests']
        self.store.patch_integration_job_meta(job['job_id'], {
            'conflict_requests': {**attempts, request_id: dict(attempts[request_id], state='completed')},
        })
        self.assertIsNone(transcripts.cached_transcript_snapshot(
            self.board, self.sid, has_history=False, include_question_cards=True,
        ))
        updated, _ = self.read_messages(since=4, rev=blocked['revision'], stamp=blocked['stamp'])
        self.assertEqual(updated['messages'][-1]['worktree_conflict_state'], 'completed')
        self.assertNotEqual(updated['revision'], blocked['revision'])
        final, _ = self.read_messages(final_only=1)
        self.assertEqual([m['text'] for m in final['messages']], ['业务', '业务终答'])

    def test_team_turn_preserves_business_context_and_marks_ledger_and_live_tail(self):
        teams.enable_team_session(self.sid, {'id': 'conflict-test', 'mode': 'dynamic',
                                             'roles': [{'id': 'lead', 'mention': 'lead', 'host': 'codex'}]})
        teams.update_team_state(self.sid, status='completed', last_user_prompt='原始业务目标')
        teams.append_ledger_entry(self.sid, 'user', '原始业务目标')
        teams.append_ledger_entry(self.sid, 'user', '以前的内部任务', meta={'request_id': 'worktree_conflict_old'})
        teams.append_ledger_entry(self.sid, 'role_reply', '以前的解冲突终答', role_id='lead')
        job, _, request_id = self.prepare()

        def repair(*args, **kwargs):
            teams.append_ledger_entry(self.sid, 'role_reply', '编队解冲突终答', role_id='lead')
            return 'completed'

        orch = team_orchestrator
        with patch.object(orch.threading, 'Thread') as thread, \
                patch.object(orch.goal_anchor, 'continue_team_goal', wraps=orch.goal_anchor.continue_team_goal) as goal, \
                patch.object(orch, '_run_dynamic_flow', side_effect=repair), \
                patch.object(orch.teams, 'auto_waive_discussion_acceptance_items') as waive, \
                patch.object(orch.teams, 'upsert_acceptance_items') as acceptance, \
                patch.object(orch.followup_outbox, 'upsert') as outbox, \
                patch.object(orch.followup_outbox, 'reconcile') as reconcile, \
                patch.object(handler, 'dispatch_ready_worktree_auto_merges'):
            handler._dispatch_conflict_resolution(
                self.board, self.sid, self.row, self.store, (job, '@lead 处理冲突', request_id),
            )
            state = teams.get_team_session(self.sid)['state']
            self.assertEqual(state['active_internal_worktree_task'], 'resolve_conflict')
            self.assertEqual(state['last_user_prompt'], '原始业务目标')
            teams.update_team_state(self.sid, active_worker_sid=self.other_sid, active_role_id='lead')
            with patch.object(orch, 'read_raw_host_transcript', return_value={'messages': [
                {'role': 'user', 'text': 'Worker 收到的内部指令'},
                {'role': 'assistant', 'phase': 'commentary', 'text': '正在复测'},
            ]}):
                live = transcripts.read_transcript(self.board, self.sid)['messages']
            self.assertEqual(live[-1]['text'], '正在复测')
            self.assertEqual(live[-1]['worktree_conflict_group'], f'conflict:{request_id}')
            self.assertEqual(live[-1]['worktree_conflict_files'], ['module/file.py'])
            self.assertEqual(live[-1]['worktree_conflict_state'], 'running')
            thread.call_args.kwargs['target']()
            self.assertEqual([entry['text'] for entry in goal.call_args.args[1]], ['原始业务目标'])
            waive.assert_not_called()
            acceptance.assert_not_called()
            outbox.assert_not_called()
            reconcile.assert_not_called()
        self.assertIsNone(teams.get_team_session(self.sid)['state']['active_internal_worktree_task'])
        self.assertEqual(self.task['last_activity_at'], self.at)
        self.assertEqual(self.task['last_turn_duration_ms'], 7000)
        self.assertTrue(self.task['app_unread'])
        saved = self.store.get_integration_job(job['job_id'])
        self.transition(saved, 'queued', armed=True)
        final = transcripts.read_transcript(self.board, self.sid)['messages']
        self.assertEqual(final[-1]['text'], '编队解冲突终答')
        self.assertEqual(final[-1]['worktree_conflict_state'], 'completed')
        self.assertEqual([m['text'] for m in concise_messages(final)], ['原始业务目标'])
        offline = read_offline(self.sid, [self.data], final_only=True)
        self.assertEqual([m['text'] for m in offline['messages']], ['原始业务目标'])
