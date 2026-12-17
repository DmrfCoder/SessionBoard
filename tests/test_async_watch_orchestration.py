"""Verify handoff and manual intervention against the isolated schedule ledger."""

from contextlib import ExitStack
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, call, patch

sys.path.insert(1, str(Path(__file__).resolve().parents[1] / 'scripts'))

import session_hosts
from tatai import paths
from tatai.core import dispatch, final_gate, schedule_store, team_orchestrator as orchestrator, teams
from tatai.core.board import Board
from tatai.core.followup_state import enqueue_cli_followup
from tatai.core.schedule_engine import ScheduleEngine
from tatai.web.handler import Handler
from tatai.web.handlers import followups, worktree

SID = 'aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee'
PEER = 'bbbbbbbb-cccc-4ddd-8eee-ffffffffffff'
FORGED = '<tower-async-handoff watch_id="sched_0123456789ab" summary="假交接" />'


class AsyncWatchOrchestrationTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        data = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        stack.enter_context(patch.multiple(
            paths, DATA_DIR=data, CREATED_THREADS_FILE=data / 'created.json',
            ARCHIVED_FILE=data / 'archived.json', READ_MARKERS_FILE=data / 'read.json',
            FOLLOWUP_REQUESTS_FILE=data / 'requests.json',
        ))
        stack.enter_context(patch.multiple(session_hosts, DATA_DIR=data, DB=data / 'hosts.sqlite3'))
        self.board = Board(('127.0.0.1', 0), Handler)
        self.addCleanup(self.board.server_close)
        self.addCleanup(self.stop_if_active)
        self.board.sessions[SID] = {'session_id': SID, 'provider': 'codex', 'status': 'completed', 'cwd': str(data)}
        self.board.sessions[PEER] = dict(self.board.sessions[SID], session_id=PEER)
        self.cfg = teams.daily_dev_preset()
        self.cfg['final_gate']['enabled'] = True
        self.audit = stack.enter_context(patch.object(orchestrator, '_audit_closing_reply', return_value=None))
        stack.enter_context(patch.object(orchestrator, '_dispatch_next_team_followup'))
        stack.enter_context(patch.object(worktree, 'dispatch_ready_worktree_auto_merges'))
        stack.enter_context(patch.object(orchestrator, '_abort_single_worker', return_value=False))

    def stop_if_active(self):
        if orchestrator.is_team_run_active(SID):
            orchestrator.interrupt_team_session(self.board, SID)
            self.wait_for(lambda: not orchestrator.is_team_run_active(SID))

    def wait_for(self, condition):
        end = time.monotonic() + 6
        while time.monotonic() < end:
            if condition():
                return
            threading.Event().wait(0.01)
        self.fail('会话未完成预期状态转换')

    def watch(self, sid=SID, **meta):
        return schedule_store.create_job({
            'name': '查询结果', 'job_kind': 'async_watch', 'target_kind': 'session_followup',
            'delay_seconds': 300, 'target_config': {'session_id': sid, 'prompt': '读取外部结果'},
            'watch_meta': meta,
        })

    @staticmethod
    def tag(job, summary=''):
        return f'<tower-async-handoff watch_id="{job["job_id"]}" summary="{summary}" />'

    def handler(self, payload):
        handler = object.__new__(Handler)
        handler.server = self.board
        handler.read_browser_json = Mock(return_value=payload)
        handler.valid_write_origin = Mock(return_value=True)
        handler._guest_followup_context = Mock(return_value=None)
        handler.send_json = Mock()
        return handler

    def enable_team(self):
        teams.enable_team_session(SID, self.cfg)
        self.board.sessions[SID]['is_team_root'] = True

    def run_team(self, worker):
        orchestrator.start_team_turn(self.board, SID, prompt='执行异步查询并拉取结果', worker_executor=worker)
        self.wait_for(lambda: not orchestrator.is_team_run_active(SID))
        return teams.get_team_session(SID)['state']

    def test_handoff_parser_ignores_markdown_examples_and_reads_paired_body(self):
        for example in (f'`{FORGED}`', f'```xml\n{FORGED}\n```', f'> ```\n> {FORGED}\n> ```',
                        f'    {FORGED}', f'\t{FORGED}'):
            self.assertEqual(teams.extract_async_handoff_directive(example), (example, None))
        tag = '<tower-async-handoff watch_id="sched_0123456789ab">查询 42</tower-async-handoff>'
        self.assertEqual(teams.extract_async_handoff_directive(f'已提交。\n{tag}'), (
            '已提交。', {'watch_id': 'sched_0123456789ab', 'summary': '查询 42'},
        ))

    def test_verified_handoff_skips_gate_while_worktree_waits_then_allows_final_delivery(self):
        self.enable_team()
        registered = []

        def executor(_role, _prompt, _instruction):
            job = self.watch(external_ids=['TQS-42'])
            registered.append(job)
            return ('已提交查询。\n' + self.tag(job), SID)

        state = self.run_team(executor)
        self.assertEqual((state['status'], state['last_turn_outcome'], state['last_error']),
                         ('idle', 'awaiting_async', None))
        for key in ('turn_id', 'active_worker_sid', 'active_role_id', 'active_probe'):
            self.assertIsNone(state[key])
        self.assertEqual(state['active_roles'], [])
        self.assertEqual(self.board.followups[SID]['status'], 'completed')
        self.assertEqual(self.board.sessions[SID]['status'], 'completed')
        replies = [e for e in teams.list_ledger_entries(SID) if e['entry_kind'] == 'role_reply']
        self.assertEqual(replies[-1]['text'], '已提交查询。')
        self.assertFalse(replies[-1]['meta']['is_intermediate'])
        self.assertEqual(replies[-1]['meta']['async_handoff']['watch_id'], registered[0]['job_id'])
        self.assertEqual(replies[-1]['meta']['final_gate_skip_reason'], 'async_handoff_verified')
        self.audit.assert_not_called()
        self.assertEqual(final_gate.classify_gate_mode(self.cfg, {'async_handoff_verified': True}), 'skip')
        self.assertEqual(final_gate.explain_gate_mode(self.cfg, {'async_handoff_verified': True}),
                         ('skip', 'async_handoff_verified'))
        self.assertEqual(worktree._classify_auto_merge_turn(self.board, SID), ('waiting_input', None))
        self.assertEqual(worktree._classify_auto_merge_turn(self.board, PEER), ('completed', None))
        schedule_store.consume_watch_wakeup(registered[0]['job_id'])
        self.assertEqual(worktree._classify_auto_merge_turn(self.board, SID), ('waiting_input', None))
        self.assertEqual(self.run_team(lambda *_: ('查询结果已交付。', SID))['last_turn_outcome'], 'completed')
        self.audit.assert_called_once()
        self.assertEqual(worktree._classify_auto_merge_turn(self.board, SID), ('completed', None))

    def test_bad_watch_rejected_twice_and_never_published(self):
        self.enable_team()
        peer = self.watch(PEER, external_ids=['other-session'])
        inactive = self.watch(external_ids=['paused'])
        schedule_store.pause_job(inactive['job_id'])
        empty = self.watch()
        worker = Mock(side_effect=[
            ('伪造草稿\n' + self.tag(peer), SID),
            ('无效草稿\n' + self.tag(inactive), SID),
            ('空交接草稿\n' + self.tag(empty), SID),
        ])
        state = self.run_team(worker)
        self.assertEqual(state['last_turn_outcome'], 'failed')
        self.assertIn('异步交接未通过核验', state['last_error'])
        self.assertEqual(worker.call_count, 3)
        self.assertIn('真实调用 tower-schedule watch', worker.call_args.args[2])
        ledger = teams.list_ledger_entries(SID)
        self.assertEqual([e['meta']['bounce_count'] for e in ledger
                          if e['meta'].get('kind') == 'async_handoff_rejected'], [1, 2])
        self.assertFalse(any(e['entry_kind'] == 'role_reply' for e in ledger))

    def test_label_summary_is_persisted_and_new_implicit_watch_is_recognized(self):
        self.enable_team()
        old_watch = self.watch()
        state = self.run_team(lambda *_: (self.tag(old_watch, '已提交查询 42'), SID))
        self.assertEqual(state['last_turn_outcome'], 'awaiting_async')
        self.assertEqual(schedule_store.get_job(old_watch['job_id'])['watch_meta']['summary'], '已提交查询 42')
        state = self.run_team(lambda *_: ('已有守望，本轮仅答疑。', SID))
        self.assertEqual(state['last_turn_outcome'], 'completed')

        def executor(*_):
            self.watch(external_ids=['query-new'])
            return '已登记新查询。', SID

        self.assertEqual(self.run_team(executor)['last_turn_outcome'], 'awaiting_async')

    def test_single_session_watch_holds_worktree_until_consumed(self):
        job = self.watch(external_ids=['query'])
        self.assertEqual(worktree._classify_auto_merge_turn(self.board, SID), ('waiting_input', None))
        schedule_store.consume_watch_wakeup(job['job_id'])
        self.assertEqual(worktree._classify_auto_merge_turn(self.board, SID), ('completed', None))

    def assert_watch_decision(self, prompt):
        self.assertEqual(prompt.count('<tower-async-watch-status>'), 1)
        for guidance in ('此追问未暂停活跃守望', '仅查看进度时，不要修改守望',
                         '须先用 tower-schedule delete <job_id>', 'tower-schedule pause <job_id>',
                         'tower-schedule resume <job_id>', '主控在执行第一步统筹落实并核对回执'):
            self.assertIn(guidance, prompt)
        self.assertNotIn('<tower-async-watch-paused>', prompt)

    def test_manual_team_followup_preserves_watch_and_keeps_display_text_clean(self):
        self.enable_team()
        job = self.watch(external_ids=['TQS-42'], summary='影子仓查询', next_action='读取查询结果')
        schedule_store.record_watch_check(job['job_id'], checked_at=time.time(), excerpt='运行中')
        handler = self.handler({'prompt': '先查已有结果', 'client_request_id': 'manual-followup'})
        with patch.object(orchestrator, 'start_team_turn', return_value='manual-followup') as start:
            handler.handle_followup(SID)
        handler.send_json.assert_called_once()
        self.assertEqual(handler.send_json.call_args.args[0], 202)
        sent = start.call_args.kwargs
        self.assertEqual(sent['display_text'], '先查已有结果')
        self.assert_watch_decision(sent['prompt'])
        for value in ('TQS-42', job['job_id'], '"check_count": 1',
                      '"summary": "影子仓查询"', '"next_action": "读取查询结果"'):
            self.assertIn(value, sent['prompt'])
        self.assertEqual(schedule_store.get_job(job['job_id'])['status'], 'active')

    def test_codex_followup_preserves_watch_and_deploy_callback_across_duplicate(self):
        job = self.watch(external_ids=['已有查询'])
        store = worktree.worktree_store(self.board)
        root = Path(self.board.sessions[SID]['cwd'])
        checkout = root / 'checkout'
        checkout.mkdir()
        now = time.time()
        store.create_worktree(
            SID, repo_root=str(root), worktree_path=str(checkout), branch_name='tower/test',
            base_ref='main', base_commit='deadbeef', host='codex', managed_by_tower=True, status='active',
            meta={'deferred_deploy': {'requested': True, 'at': now, 'turn_at': now}, 'auto_merge_armed': True},
        )
        payload = {'prompt': '先看结果', 'client_request_id': 'codex-manual-followup'}
        handler = self.handler(payload)
        with patch.object(followups, 'launch_cli_followup_spec') as launch:
            handler.handle_followup(SID)
            self.assertEqual(handler.send_json.call_args.args[0], 202)
            spec = launch.call_args.args[2]
            self.assertEqual(spec['clean_prompt'], '先看结果')
            self.assertIn(job['job_id'], spec['prompt'])
            self.assert_watch_decision(spec['prompt'])
            self.assertEqual(schedule_store.get_job(job['job_id'])['status'], 'active')
            other = self.watch()
            handler.handle_followup(SID)
        self.assertTrue(handler.send_json.call_args.args[1]['duplicate'])
        self.assertEqual(schedule_store.get_job(other['job_id'])['status'], 'active')
        launch.assert_called_once()
        self.assertTrue(worktree.has_active_deploy_callback(self.board, SID))
        self.assertIsNone(store.get_worktree(SID)['meta'].get('post_deploy_continue_reset_at'))

    def test_followup_with_image_preserves_watch_for_single_model_and_team(self):
        job = self.watch()
        image_id = 'example.png'
        path = Path(self.board.sessions[SID]['cwd']) / image_id
        payload = {'prompt': '结合附件看一下', 'image_ids': [image_id]}
        with (
            patch.object(followups, 'followup_image_paths', return_value=[path]),
            patch.object(followups, 'launch_cli_followup_spec') as launch,
        ):
            self.handler({**payload, 'client_request_id': 'single-with-image'}).handle_followup(SID)
        spec = launch.call_args.args[2]
        self.assertEqual(spec['clean_prompt'], payload['prompt'])
        self.assertEqual(spec['image_paths'], [path])
        self.assert_watch_decision(spec['prompt'])

        self.enable_team()
        with (
            patch.object(followups, 'uploaded_image_path', return_value=path),
            patch.object(orchestrator, 'start_team_turn', return_value='team-with-image') as start,
        ):
            self.handler({**payload, 'client_request_id': 'team-with-image'}).handle_followup(SID)
        sent = start.call_args.kwargs
        self.assertEqual(sent['display_text'], payload['prompt'])
        self.assertEqual(sent['image_paths'], [path])
        self.assert_watch_decision(sent['prompt'])
        self.assertEqual(schedule_store.get_job(job['job_id'])['status'], 'active')

    def test_direct_followup_answers_native_question_with_context_kept_out_of_receipt(self):
        job = self.watch(external_ids=['TQS-question'])
        answer = '用已有结果'
        group = {'id': 'question', 'turn_id': 'turn', 'questions': [{'id': 'choice'}]}
        handler = self.handler({'prompt': answer, 'client_request_id': 'question-reply'})
        with (
            patch.object(followups, '_native_question_groups', return_value=[group]),
            patch.object(self.board.questions, 'answer', return_value={'ok': True}) as deliver,
            patch.object(followups.hook_bridge, 'notify_question_answered') as notify,
        ):
            handler.handle_followup(SID)
        self.assertTrue(handler.send_json.call_args.args[1]['answered_question'])
        self.assert_watch_decision(deliver.call_args.args[1]['answers']['choice'])
        self.assertEqual(notify.call_args.args[3], {'choice': answer})
        self.assertEqual(schedule_store.get_job(job['job_id'])['status'], 'active')

    def test_status_query_preserves_watches_and_only_adds_snapshot_to_host_prompt(self):
        active = self.watch(external_ids=['TQS-42'])
        paused = self.watch(external_ids=['TQS-43'])
        failed = self.watch(external_ids=['TQS-44'])
        schedule_store.pause_job(paused['job_id'], reason='人工核对')
        schedule_store.pause_job(failed['job_id'], reason='探针故障', is_error=True)
        schedule_store.record_watch_check(active['job_id'], checked_at=time.time(), excerpt='仍在运行')
        prompt = '守望正常在跑吗'
        handler = self.handler({'prompt': prompt, 'client_request_id': 'observe-codex'})
        with patch.object(followups, 'launch_cli_followup_spec') as launch:
            handler.handle_followup(SID)
            spec = launch.call_args.args[2]
        self.assertEqual(spec['clean_prompt'], prompt)
        self.assertIn('<tower-async-watch-status>', spec['prompt'])
        for value in (active['job_id'], paused['job_id'], failed['job_id'], 'TQS-42', '仍在运行', '人工核对',
                      'paused_error', '探针故障',
                      'consecutive_failures', 'last_check_at', 'last_error', 'paused_by', 'expires_at'):
            self.assertIn(value, spec['prompt'])
        self.assertNotIn('<tower-async-watch-paused>', spec['prompt'])
        self.assertEqual(schedule_store.get_job(active['job_id'])['status'], 'active')
        self.assertEqual(schedule_store.get_job(paused['job_id'])['status'], 'paused')

    def test_stopped_team_query_and_unlock_use_different_guidance_with_no_watch_mutation(self):
        self.enable_team()
        teams.update_team_state(SID, status='stopped', record_manual_stop=True)
        job = self.watch()
        handler = self.handler({'prompt': '停在哪里了', 'client_request_id': 'observe-team'})
        with patch.object(orchestrator, 'start_team_turn', return_value='observe-team') as start:
            handler.handle_followup(SID)
        self.assertEqual(start.call_args.kwargs['display_text'], '停在哪里了')
        sent = start.call_args.kwargs['prompt']
        self.assertIn(job['job_id'], sent)
        self.assertIn('仅根据台账回答，不运行探针、不修改守望', sent)
        self.assertNotIn('tower-schedule delete', sent)
        self.assertTrue(orchestrator.is_post_stop_readonly_followup(
            self.board, SID, '守望正常在跑吗', is_team=True, image_paths=['picture.png'],
        ))
        intent = '查一下 1976558 现状并处置守望'
        with patch.object(orchestrator, 'start_team_turn', return_value='unlock-team') as start:
            self.handler({'prompt': intent, 'client_request_id': 'unlock-team'}).handle_followup(SID)
        self.assertEqual(start.call_args.kwargs['display_text'], intent)
        self.assert_watch_decision(start.call_args.kwargs['prompt'])
        self.assertEqual(schedule_store.get_job(job['job_id'])['status'], 'active')

    def test_status_query_send_now_refreshes_snapshot_without_pausing_new_watch(self):
        self.enable_team()
        self.board.sessions[SID]['status'] = 'running'
        teams.update_team_state(SID, status='running')
        self.watch(external_ids=['first'])
        req = 'queued-observation'
        self.handler({'prompt': '查看守望状态', 'client_request_id': req}).handle_followup(SID)
        job = self.watch(external_ids=['second'])
        with (
            patch.object(followups, 'session_supports_mid_turn_followup', return_value=True),
            patch.object(orchestrator, 'send_team_mid_turn_followup', return_value={'ok': True}) as steer,
        ):
            self.handler({'send_now': req}).handle_followup(SID)
        sent = steer.call_args.args[2]
        self.assertEqual(sent['clean_prompt'], '查看守望状态')
        self.assertEqual(sent['prompt'].count('<tower-async-watch-status>'), 1)
        self.assertIn('second', sent['prompt'])
        self.assertEqual(schedule_store.get_job(job['job_id'])['status'], 'active')

    def test_mid_turn_send_now_preserves_a_watch_created_after_enqueue(self):
        self.enable_team()
        self.board.sessions[SID]['status'] = 'running'
        teams.update_team_state(SID, status='running')
        request_id = 'queued-manual'
        handler = self.handler({'prompt': '优先核对', 'client_request_id': request_id})
        handler.handle_followup(SID)
        self.assertTrue(handler.send_json.call_args.args[1]['queued'])
        job = self.watch()
        handler = self.handler({'send_now': request_id})
        with patch.object(followups, 'session_supports_mid_turn_followup', return_value=True), patch.object(
                orchestrator, 'send_team_mid_turn_followup', return_value={'ok': True}) as steer:
            handler.handle_followup(SID)
        self.assertTrue(handler.send_json.call_args.args[1]['mid_turn'])
        spec = steer.call_args.args[2]
        self.assertEqual(spec['clean_prompt'], '优先核对')
        self.assertIn(job['job_id'], spec['prompt'])
        self.assert_watch_decision(spec['prompt'])
        self.assertEqual(schedule_store.get_job(job['job_id'])['status'], 'active')

    def test_team_fifo_refreshes_deleted_and_new_watches_before_start(self):
        self.enable_team()
        self.board.sessions[SID]['status'] = 'running'
        teams.update_team_state(SID, status='running')
        old = self.watch(external_ids=['old-team'])
        req = 'team-fifo'
        handler = self.handler({'prompt': '先查已有结果', 'client_request_id': req})
        handler.handle_followup(SID)
        self.assertTrue(handler.send_json.call_args.args[1]['queued'])
        schedule_store.delete_job(old['job_id'])
        new = self.watch(external_ids=['new-team'])
        self.board.sessions[SID]['status'] = 'completed'
        teams.update_team_state(SID, status='idle')
        with patch.object(orchestrator, 'start_team_turn', return_value=req) as start:
            dispatch.dispatch_ready_cli_followups(self.board, team_session_id=SID)
        sent = start.call_args.kwargs
        self.assertEqual(sent['display_text'], '先查已有结果')
        self.assert_watch_decision(sent['prompt'])
        self.assertIn(new['job_id'], sent['prompt'])
        self.assertNotIn(old['job_id'], sent['prompt'])

    def test_codex_fifo_refreshes_watch_from_original_session_after_routing(self):
        self.board.sessions[PEER]['status'] = 'running'
        handler = self.handler({'prompt': '先看结果', 'client_request_id': 'codex-fifo'})
        with patch.object(teams, 'resolve_single_model_target', return_value=PEER):
            handler.handle_followup(SID)
        self.assertTrue(handler.send_json.call_args.args[1]['queued'])
        job = self.watch(external_ids=['new-from-original'], summary='原会话作业')
        schedule_store.record_watch_check(job['job_id'], checked_at=time.time(), excerpt='等待回执')
        self.board.sessions[PEER]['status'] = 'completed'
        with patch.object(dispatch, 'launch_cli_followup_spec') as launch:
            dispatch.dispatch_ready_cli_followups(self.board)
        self.assertEqual(launch.call_args.args[1], PEER)
        spec = launch.call_args.args[2]
        self.assertEqual(spec['clean_prompt'], '先看结果')
        self.assert_watch_decision(spec['prompt'])
        self.assertEqual(spec['prompt'], spec['raw_prompt'])
        self.assertIn('等待回执', spec['prompt'])
        self.assertIn('原会话作业', spec['prompt'])
        self.assertEqual(schedule_store.get_job(job['job_id'])['status'], 'active')

    def test_sidecar_queue_refresh_preserves_delivery_wrapper_and_replaces_context(self):
        job = self.watch(external_ids=['old-sidecar'])
        raw = '先看结果' + followups._manual_watch_context(self.board, SID)
        req = 'sidecar-fifo'
        enqueue_cli_followup(self.board, SID, {
            'request_id': req, 'provider': 'antigravity', 'transport': 'app_sidecar',
            'prompt': followups.antigravity_queue.delivery_text(raw, req),
            'raw_prompt': raw, 'clean_prompt': '先看结果',
        })
        schedule_store.delete_job(job['job_id'])
        new = self.watch(external_ids=['new-sidecar'])
        with (
            patch.object(dispatch, 'effective_antigravity_transport', return_value='app'),
            patch.object(dispatch, 'dispatch_antigravity_sidecar_followup') as launch,
        ):
            dispatch.dispatch_ready_cli_followups(self.board, send_now=(SID, req))
        spec = launch.call_args.args[2]
        self.assertEqual(spec['clean_prompt'], '先看结果')
        self.assertEqual(spec['prompt'], followups.antigravity_queue.delivery_text(spec['raw_prompt'], req))
        self.assert_watch_decision(spec['prompt'])
        self.assertIn(new['job_id'], spec['prompt'])
        self.assertNotIn(job['job_id'], spec['prompt'])
        schedule_store.delete_job(new['job_id'])
        refreshed = followups.refresh_followup_watch_context(self.board, SID, spec)
        self.assertEqual(refreshed['prompt'], followups.antigravity_queue.delivery_text('先看结果', req))

    def test_manual_context_deduplicates_watches_across_sessions(self):
        job = self.watch()
        other = self.watch(PEER)
        with patch.object(schedule_store, 'list_active_watches', side_effect=[[job], [job, other]]) as watches:
            context = followups._manual_watch_context(self.board, SID, PEER)
        snapshot = json.loads(context.splitlines()[-2])
        self.assertEqual([entry['job_id'] for entry in snapshot], [job['job_id'], other['job_id']])
        self.assertEqual(watches.call_args_list, [call(SID, include_paused=True), call(PEER, include_paused=True)])

    def test_refresh_skips_guest_workflow_and_confirmation_queue_entries(self):
        self.watch()
        for excluded in ({'guest_name': '访客'}, {'guest_tool_policy': 'trusted'}, {'workflow': True},
                         {'request_id': 'workflow_example'}, {'workflow_read_only': True},
                         {'stage': 'restating'}):
            with self.subTest(excluded=excluded):
                spec = {'prompt': '查询进度', 'clean_prompt': '查询进度', **excluded}
                self.assertEqual(followups.refresh_followup_watch_context(self.board, SID, spec), spec)

    def test_scheduled_dispatch_does_not_pause_associated_watch(self):
        self.enable_team()
        other = self.watch(external_ids=['另一路'])
        relay = self.watch(external_ids=['即将调度'])
        engine = ScheduleEngine(self.board, tick_seconds=0.02)
        self.addCleanup(engine.stop)
        with patch.object(orchestrator, 'start_team_turn', return_value='scheduled') as start:
            engine.trigger_now(relay['job_id'])
            self.wait_for(lambda: start.called)
        self.assertNotIn('<tower-async-watch-paused>', start.call_args.kwargs['prompt'])
        self.assertEqual(schedule_store.get_job(other['job_id'])['status'], 'active')
        self.assertEqual(schedule_store.get_job(relay['job_id'])['status'], 'completed')

    def test_stop_pauses_for_team_and_idle_single_model(self):
        self.enable_team()
        team_watch = self.watch()
        single_watch = self.watch(PEER)
        engine = Mock()
        handler = self.handler({})
        with patch.object(self.board, 'scheduler_engine', return_value=engine):
            self.handler({}).handle_interrupt(SID)
            handler.handle_interrupt(PEER)
        self.assertEqual(schedule_store.get_job(team_watch['job_id'])['watch_meta']['paused_by'], 'user_stop')
        self.assertEqual(handler.send_json.call_args.args[0], 200)
        self.assertEqual(schedule_store.get_job(single_watch['job_id'])['watch_meta']['paused_by'], 'user_stop')
        self.assertEqual(engine.cancel_pending_session_watch_runs.call_args_list, [call(SID), call(PEER)])


if __name__ == '__main__':
    unittest.main()
