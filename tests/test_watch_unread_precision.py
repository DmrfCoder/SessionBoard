"""Background watch handoffs preserve existing business unread state."""
from contextlib import closing
from http.client import HTTPConnection
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import session_hosts
from tatai import paths
from tatai.core import schedule_store, teams, turn_triggers
from tatai.core import team_orchestrator as orchestrator
from tatai.core.board import Board
from tatai.web.auth import Principal
from tatai.web.handler import Handler
from tatai.web.handlers import worktree

SID = 'e8eda654-ab51-4571-8c7b-fab040ec351c'


class WatchUnreadPrecisionTests(unittest.TestCase):
    def setUp(self):
        data = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.multiple(
            paths, DATA_DIR=data, CREATED_THREADS_FILE=data / 'created.json',
            ARCHIVED_FILE=data / 'archived.json', READ_MARKERS_FILE=data / 'read.json',
            FOLLOWUP_REQUESTS_FILE=data / 'requests.json',
        ))
        self.enterContext(patch.multiple(session_hosts, DATA_DIR=data, DB=data / 'hosts.sqlite3'))
        self.board = self.enterContext(Board(('127.0.0.1', 0), Handler))
        self.at = time.time() - 60
        self.board.sessions[SID] = {
            'session_id': SID, 'status': 'completed', 'provider': 'codex', 'cwd': str(data),
            'updated_at': self.at, 'last_activity_at': self.at, 'app_unread': False, 'is_team_root': True,
        }
        self.task = self.board.sessions[SID]
        teams.enable_team_session(SID, teams.daily_dev_preset())
        self.enterContext(patch.object(orchestrator, '_audit_closing_reply', return_value=None))
        self.enterContext(patch.object(orchestrator, '_dispatch_next_team_followup'))
        self.enterContext(patch.object(worktree, 'dispatch_ready_worktree_auto_merges'))

    def watch(self, sid=SID):
        return schedule_store.create_job({
            'name': '查询结果', 'job_kind': 'async_watch', 'target_kind': 'session_followup',
            'delay_seconds': 300, 'target_config': {'session_id': sid, 'prompt': '读取外部结果'},
            'watch_meta': {'external_ids': ['query-42']},
        })

    def run_team(self, worker, *, sid=SID, background=False, watch_job=None, prompt='读取查询结果'):
        options = {}
        if background:
            source = schedule_store.consume_watch_wakeup((watch_job or self.watch(sid))['job_id'])
            self.assertIsNotNone(source)
            options['system_trigger'] = turn_triggers.build_async_watch_trigger(
                source, {}, prompt=prompt, context={},
            )
        orchestrator.start_team_turn(self.board, sid, prompt=prompt, worker_executor=worker, **options)
        for thread in threading.enumerate():
            if thread.name == f'team-orch-{sid[:8]}':
                thread.join(timeout=6)
                self.assertFalse(thread.is_alive())
        state = teams.get_team_session(sid)['state']
        task = self.board.sessions[sid]
        self.assertFalse(orchestrator.is_team_run_active(sid))
        self.assertNotIn('_active_background_turn_kind', task)
        self.assertIsInstance(task['last_turn_duration_ms'], int)
        return state

    def handoff(self, *_args, sid=SID):
        job = self.watch(sid)
        return f'继续检查。<tower-async-handoff watch_id="{job["job_id"]}" summary="等待结果" />', sid

    def test_sessions_http_distinguishes_watch_handoffs_from_user_and_final_replies(self):
        browser = Principal(kind='browser', is_local=True, via='local')
        self.enterContext(patch.object(Handler, '_resolve_current_principal', return_value=(browser, None)))
        self.task.update(created_by_board=True, title='已读巡检')
        viewed_sid = '9e8db7f2-89d6-4311-928e-c6ef3b7ca216'
        human_sid = 'bf10bd72-0e00-4ec0-ab37-5135ab221e8e'
        for sid, unread, title in ((viewed_sid, True, '已查看巡检'), (human_sid, False, '用户主动巡检')):
            self.board.sessions[sid] = dict(self.task, session_id=sid, title=title, app_unread=unread)
            teams.enable_team_session(sid, teams.daily_dev_preset())
        self.board.read_markers[SID] = self.at
        self.board.viewed_markers[viewed_sid] = self.at

        prohibition = '严禁重跑V26、启动GrowthGT、修改源码测试冻结输入、触碰主仓现网、提交合并部署'
        store = self.board.worktree_store
        store.create_worktree(
            SID, repo_root=str(paths.DATA_DIR / 'repo'), worktree_path=str(paths.DATA_DIR / 'checkout'),
            branch_name='tower/test', base_ref='main', base_commit='a' * 40,
            host='codex', managed_by_tower=True, status='active',
        )
        store.update_worktree_meta(SID, {'deferred_deploy': {
            'requested': True, 'source': 'user_prompt', 'deploy_summary': prohibition,
            'at': self.at, 'turn_at': self.at, 'target_branch': 'main', 'merged_commit': 'b' * 40,
        }})

        thread = threading.Thread(target=self.board.serve_forever, daemon=True)
        thread.start()

        def stop_server():
            self.board.shutdown()
            thread.join(timeout=3)
            self.assertFalse(thread.is_alive())

        self.addCleanup(stop_server)

        def sessions():
            with closing(HTTPConnection(*self.board.server_address, timeout=3)) as conn:
                conn.request('GET', '/api/sessions')
                response = conn.getresponse()
                body = response.read()
            self.assertEqual(response.status, 200, body)
            return {row['session_id']: row for row in json.loads(body)['sessions']}

        for sid, background in ((SID, True), (viewed_sid, True), (human_sid, False)):
            state = self.run_team(lambda *_args: self.handoff(sid=sid), sid=sid, background=background)
            self.assertEqual(state['last_turn_outcome'], 'awaiting_async', state.get('last_error'))

        rows = sessions()
        for sid, unread, viewed in ((SID, False, False), (viewed_sid, True, True), (human_sid, True, False)):
            with self.subTest(sid=sid):
                self.assertIs(rows[sid]['unread'], unread)
                self.assertIs(rows[sid]['unread_viewed'], viewed)
                self.assertTrue(any(watch['status'] == 'active' for watch in rows[sid]['async_watches']))
        self.assertIsNone(rows[SID]['worktree']['deploy_callback'])

        active_watch, = schedule_store.list_active_watches(SID)
        state = self.run_team(lambda *_args: ('外部查询已完成，结果已确认。', SID),
                              background=True, watch_job=active_watch)
        self.assertEqual(state['last_turn_outcome'], 'completed', state.get('last_error'))
        final = sessions()[SID]
        self.assertIs(final['unread'], True)
        self.assertIs(final['unread_viewed'], False)
        self.assertFalse(final.get('async_watches'))

    def assert_unread_view(self, *, unread, viewed):
        actual = worktree.business_session_unread(self.task, self.board.read_markers.get(SID, 0))
        self.assertIs(actual, unread)
        self.assertIs(worktree.business_session_unread_viewed(
            self.task, self.board.viewed_markers.get(SID, 0), unread=actual,
        ), viewed)

    def test_human_initiated_handoff_still_raises_unread_and_dot(self):
        state = self.run_team(self.handoff)
        self.assertEqual(state['last_turn_outcome'], 'awaiting_async', state.get('last_error'))
        self.assertGreater(self.task['last_activity_at'], self.at)
        self.assertTrue(self.task['app_unread'])
        self.assertEqual(teams.serialize_team_session(teams.get_team_session(SID))['last_turn_trigger_kind'], 'human')
        self.assert_unread_view(unread=True, viewed=False)

    def test_background_pure_handoff_preserves_read_and_viewed_watermarks(self):
        for already_unread in (False, True):
            with self.subTest(already_unread=already_unread):
                self.task['app_unread'] = already_unread
                self.board.read_markers[SID] = 0 if already_unread else self.at
                self.board.viewed_markers[SID] = self.at

                def worker(*args):
                    self.assertEqual(self.task['last_activity_at'], self.at)
                    self.assertIs(self.task['app_unread'], already_unread)
                    self.assertEqual(self.task['_active_background_turn_kind'], 'async_watch')
                    return self.handoff(*args)

                state = self.run_team(worker, background=True)
                self.assertEqual(state['last_turn_outcome'], 'awaiting_async', state.get('last_error'))
                self.assertEqual(state['last_turn_trigger_kind'], 'async_watch')
                self.assertEqual(self.task['last_activity_at'], self.at)
                self.assertGreater(self.task['completed_at'], self.at)
                self.assertIs(self.task['app_unread'], already_unread)
                self.assert_unread_view(unread=already_unread, viewed=already_unread)

    def test_manual_read_during_handoff_is_not_undone_by_settlement(self):
        self.task['app_unread'] = True

        def worker(*args):
            self.assertTrue(self.board.mark_read(SID))
            return self.handoff(*args)

        state = self.run_team(worker, background=True)
        self.assertEqual(state['last_turn_outcome'], 'awaiting_async', state.get('last_error'))
        self.assertFalse(self.task['app_unread'])
        self.assertEqual(self.task['last_activity_at'], self.at)
        self.assert_unread_view(unread=False, viewed=False)

    def test_background_final_checkpoint_gate_warning_and_error_raise_unread(self):
        for expected in ('completed', 'paused_checkpoint', 'fuse_warning', 'failed'):
            with self.subTest(outcome=expected):
                previous = self.task['last_activity_at']
                self.board.read_markers[SID] = self.board.viewed_markers[SID] = previous
                self.task['app_unread'] = False

                def settle(*_args, **_kwargs):
                    if expected == 'paused_checkpoint':
                        teams.update_team_state(SID, checkpoint={'kind': 'design_confirm'})
                    if expected == 'fuse_warning':
                        teams.update_team_state(SID, final_gate_state={
                            'status': 'fuse_warning', 'gate_verdict': 'FUSE_WARNING',
                        })
                        return 'completed'
                    if expected == 'failed':
                        raise RuntimeError('巡检失败')
                    return expected

                with patch.object(orchestrator, '_run_dynamic_flow', side_effect=settle):
                    state = self.run_team(Mock(), background=True)
                self.assertEqual(state['last_turn_outcome'], expected, state.get('last_error'))
                self.assertGreater(self.task['last_activity_at'], previous)
                self.assertTrue(self.task['app_unread'])
                self.assert_unread_view(unread=True, viewed=False)
                teams.update_team_state(SID, status='idle', checkpoint=None, final_gate_state=None)

    def test_structured_trigger_sources_use_exact_request(self):
        for kind in worktree.BACKGROUND_SILENT_HANDOFF_TRIGGERS:
            self.assertTrue(worktree.is_background_turn_trigger({'kind': kind}))
            self.assertTrue(worktree.is_background_turn_trigger(kind))
        for followup in (
            {'system_trigger_kind': 'async_review_fix'}, {'input_kind': 'scheduled'},
            {'intent_source': 'schedule'}, {'_schedule_admission': {'slot': 'one'}},
            {'client_request_id': 'schedule_one'}, {'client_request_id': 'worktree_post_deploy_one'},
        ):
            self.assertTrue(worktree.is_background_turn_trigger(followup=followup))
        self.assertTrue(worktree.is_background_turn_trigger(task={'_active_background_turn_kind': 'async_watch'}))
        self.assertFalse(worktree.is_background_turn_trigger(followup={'original_prompt': 'async_watch 定时巡检'}))
        source = turn_triggers.build_async_watch_trigger(self.watch(), {}, prompt='巡检', context={})
        turn_triggers.record_turn_trigger(SID, 'watch-exact', source)
        self.assertTrue(worktree.is_background_turn_trigger(request_id='watch-exact', session_id=SID))
        self.assertFalse(worktree.is_background_turn_trigger(request_id='human-next', session_id=SID))

    def test_pending_and_error_signals_prevent_silent_handoff(self):
        options = {'is_background_turn': True, 'active_watch': True, 'team': {'last_turn_outcome': 'awaiting_async'}}
        self.assertTrue(worktree.silent_background_watch_handoff({}, **options))
        for task in (
            {'needs_input': True}, {'needs_approval': True}, {'pending_approvals': 1}, {'awaiting': 'question'},
            {'last_error': '失败'}, {'stop_requested': True}, {'_conflict_alert_unread': True},
            {'_deploy_terminal_notice_unread': True},
        ):
            with self.subTest(task=task):
                self.assertFalse(worktree.silent_background_watch_handoff(task, **options))
        self.assertFalse(worktree.silent_background_watch_handoff({}, **options, has_error=True))
        for flags in ({'checkpoint': {'kind': 'design_confirm'}}, {'final_gate_state': {'status': 'fuse_warning'}}):
            team = {**options['team'], **flags}
            self.assertFalse(worktree.silent_background_watch_handoff({}, **{**options, 'team': team}))

    def test_background_prompt_cannot_arm_deploy_and_negated_legacy_request_is_ignored(self):
        data = paths.DATA_DIR
        store = self.board.worktree_store
        store.create_worktree(
            SID, repo_root=str(data / 'repo'), worktree_path=str(data / 'checkout'),
            branch_name='tower/test', base_ref='main', base_commit='a' * 40,
            host='codex', managed_by_tower=True, status='active',
        )
        state = self.run_team(self.handoff, background=True, prompt='请合并部署')
        self.assertEqual(state['last_turn_outcome'], 'awaiting_async', state.get('last_error'))
        record = store.get_worktree(SID)
        self.assertTrue(record['meta']['auto_merge_armed'])
        self.assertFalse((record['meta'].get('deferred_deploy') or {}).get('requested'))

        at = record['meta']['auto_merge_armed_at']
        record = store.update_worktree_meta(SID, {'deferred_deploy': {
            'requested': True, 'source': 'user_prompt', 'deploy_summary': '严禁写文件、提交合并部署',
            'at': at, 'turn_at': at, 'target_branch': 'main', 'merged_commit': 'b' * 40,
        }})
        self.assertIsNone(worktree.public_worktree(record)['deploy_callback'])
        self.assertFalse(worktree.public_worktree(record)['deferred_deploy']['requested'])
        projected = dict(self.task)
        self.assertIsNone(worktree.project_deploy_activity(self.board, projected, record))
        self.assertFalse(worktree.session_background_executing(projected))
        self.assertIsNone(worktree._queue_deploy_handoff(self.board, store, record))
        self.assertFalse(worktree._create_turn_integration(store, record)['deploy_requested'])
