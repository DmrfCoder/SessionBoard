"""Exercise team queue actions through HTTP and relay admission with fake team workers."""
import base64
from contextlib import ExitStack, closing
from datetime import datetime, timezone
import http.client
import json
from pathlib import Path
from queue import Queue
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

import followup_outbox
import session_hosts
from tatai import paths
from tatai.core import board as core_board
from tatai.core import dispatch, team_orchestrator, teams
from tatai.core.followup_state import MAX_QUEUED_FOLLOWUPS, queued_followups_list
from tatai.web import auth, handler


SID = '01a13323-1f19-7ec2-af68-1fe2ce0cd6ae'
SESSION_API = f'/api/sessions/{SID}'


class TeamFollowupQueueTests(unittest.TestCase):
    def setUp(self):
        contexts = ExitStack()
        self.addCleanup(contexts.close)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        data = Path(temp.name)
        contexts.enter_context(patch.multiple(
            paths, DATA_DIR=data, CREATED_THREADS_FILE=data / 'created-threads.json',
            ARCHIVED_FILE=data / 'archived.json', READ_MARKERS_FILE=data / 'read-markers.json',
            FOLLOWUP_REQUESTS_FILE=data / 'followup-requests.json', UPLOADS_DIR=data / 'uploads',
        ))
        contexts.enter_context(patch.multiple(session_hosts, DATA_DIR=data, DB=data / 'session-hosts.sqlite3'))
        contexts.enter_context(patch.object(team_orchestrator, '_notify_completed_turn_archive'))
        self.board = core_board.Board(('127.0.0.1', 0), handler.Handler)
        self.addCleanup(self.board.server_close)
        self.port = self.board.server_address[1]
        contexts.enter_context(patch.object(paths, 'PORT', self.port))
        self.board.sessions[SID] = {
            'session_id': SID, 'provider': 'codex', 'is_team_root': True,
            'title': '协同排队测试', 'status': 'completed', 'updated_at': 1,
        }
        teams.enable_team_session(SID, teams.daily_dev_preset())
        self.started = Queue()
        self.first_finished = threading.Event()
        self.workers = []
        contexts.enter_context(patch.object(team_orchestrator, '_run_dynamic_flow', side_effect=self.run_turn))
        thread = threading.Thread(target=self.board.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 3)
        self.addCleanup(self.board.shutdown)
        self.addCleanup(self.drain_workers)

    def run_turn(self, board, sid, cfg, role, prompt, *, root_req_id, **kwargs):
        self.workers.append(threading.current_thread())
        self.started.put((root_req_id, prompt))
        if root_req_id == 'first_request':
            if not self.first_finished.wait(5):
                raise RuntimeError('测试未释放首轮')
        return 'completed'

    def drain_workers(self):
        self.first_finished.set()
        for worker in self.workers:
            worker.join(timeout=4)
            self.assertFalse(worker.is_alive())
        self.wait_for(lambda: not team_orchestrator.is_team_run_active(SID))

    def wait_for(self, predicate):
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(0.01)
        self.assertTrue(predicate())

    def call(self, suffix, payload=None, *, headers=None):
        with closing(http.client.HTTPConnection('127.0.0.1', self.port, timeout=3)) as conn:
            request_headers = headers if headers is not None else {'Origin': f'http://127.0.0.1:{self.port}'}
            if payload is not None:
                request_headers = {**request_headers, 'Content-Type': 'application/json'}
            conn.request('POST' if payload is not None else 'GET', SESSION_API + suffix,
                         body=json.dumps(payload).encode() if payload is not None else None,
                         headers=request_headers)
            response = conn.getresponse()
            return response.status, json.loads(response.read())

    def send(self, req_id, prompt='追加追问', **extras):
        return self.call('/followup', {'client_request_id': req_id, 'prompt': prompt, **extras})

    def start_first(self, prompt='正在执行'):
        status, result = self.send('first_request', prompt)
        self.assertEqual(status, 202)
        self.assertFalse(result['queued'])
        self.assertEqual(result['queued_messages'], [])
        self.assertEqual(result['outbox'], [])
        self.assertEqual(self.started.get(timeout=3), ('first_request', prompt))

    def assert_queue(self, *request_ids):
        status, data = self.call('/followup')
        self.assertEqual(status, 200)
        self.assertEqual([m['request_id'] for m in data['queued_messages']], list(request_ids))

    def test_busy_enqueue_is_idempotent_and_natural_completion_drains_fifo(self):
        self.start_first('相同提示词')
        for req_id in ('queued_first', 'queued_second'):
            status, data = self.send(req_id, '相同提示词')
            self.assertEqual(status, 202)
            self.assertTrue(data['queued'])
            self.assertEqual(data['queued_messages'][-1]['request_id'], req_id)
            self.assertIn(req_id, [item['requestId'] for item in data['outbox']])
        status, duplicate = self.send('queued_first', '重试应去重')
        self.assertEqual(status, 202)
        self.assertTrue(duplicate['duplicate'])
        self.assert_queue('queued_first', 'queued_second')
        self.first_finished.set()
        self.assertEqual(self.started.get(timeout=3), ('queued_first', '相同提示词'))
        self.assertEqual(self.started.get(timeout=3), ('queued_second', '相同提示词'))
        self.drain_workers()
        self.assert_queue()
        _, transcript = self.call('/messages')
        self.assertEqual([m['request_id'] for m in transcript['messages'] if m['role'] == 'user'],
                         ['first_request', 'queued_first', 'queued_second'])
        self.assertEqual(transcript['outbox'], [])
        self.assertEqual(followup_outbox.request_status(SID, 'queued_first'), {'status': 'delivered', 'landed': True})
        self.assertTrue(self.send('queued_first')[1]['duplicate'])

    def test_actions_edit_cancel_and_send_now_with_relay_and_guest_principals(self):
        self.start_first()
        quote = {'role': 'user', 'text': '正在执行', 'timestamp': '2026-12-05T01:59:12Z'}
        self.send('keep_request', '保留队首')
        self.send('drop_request', '删除这条')
        self.send('edit_request', '待修改', quote=quote)
        actions = ({'edit_queued': 'edit_request', 'prompt': '修改后的追问'},
                   {'cancel': True, 'request_id': 'drop_request'}, {'send_now': 'edit_request'})
        for mode in ('chat', 'view'):
            guest = auth.Principal(kind='share_guest', is_local=False, via='remote', share_session_id=SID,
                                   share_mode=mode, share_guest_name='访客', share_tool_policy='trusted')
            with patch.object(handler.Handler, '_resolve_current_principal', return_value=(guest, None)):
                for action in actions:
                    self.assertEqual(self.call('/followup', action)[0], 403)
        self.assert_queue('keep_request', 'drop_request', 'edit_request')

        relay_headers = {
            auth.HEADER_REMOTE_PRINCIPAL: auth.REMOTE_PRINCIPAL_VALUE,
            auth.HEADER_REMOTE_DEVICE_ID: base64.urlsafe_b64encode(b'd' * 32).rstrip(b'=').decode(),
            auth.HEADER_CONNECTOR_TOKEN: self.board.connector_token,
        }
        status, edited = self.call('/followup', actions[0], headers=relay_headers)
        self.assertEqual(status, 200, edited)
        item = next(m for m in edited['queued_messages'] if m['request_id'] == 'edit_request')
        self.assertEqual((item['text'], item['quote']), ('修改后的追问', quote))
        receipt = next(m for m in edited['outbox'] if m['requestId'] == 'edit_request')
        self.assertEqual((receipt['text'], receipt['quote']), ('修改后的追问', quote))
        status, canceled = self.call('/followup', actions[1], headers=relay_headers)
        self.assertEqual((status, canceled['canceled']), (200, 'drop_request'))
        self.assertNotIn('drop_request', [m['requestId'] for m in canceled['outbox']])
        status, rejected = self.call('/followup', actions[2], headers=relay_headers)
        self.assertEqual(status, 409)
        self.assertIn('不支持运行中直接追问', rejected['error'])
        self.assertNotIn('need_interrupt', rejected)
        self.assert_queue('keep_request', 'edit_request')
        self.assertEqual(self.call('/interrupt', {}, headers=relay_headers)[0], 200)
        self.drain_workers()
        self.assert_queue('keep_request', 'edit_request')
        self.assertTrue(self.started.empty())
        status, promoted = self.call('/followup', actions[2], headers=relay_headers)
        self.assertEqual(status, 200, promoted)
        self.assertTrue(promoted['dispatched'])
        self.assertFalse(promoted['need_interrupt'])
        self.assertFalse(promoted['mid_turn'])
        req_id, executed = self.started.get(timeout=3)
        self.assertEqual(req_id, 'edit_request')
        self.assertIn('用户新问题：\n修改后的追问', executed)
        self.assertIn('"text": "正在执行"', executed)
        self.assertEqual(self.started.get(timeout=3)[0], 'keep_request')

    def test_stopped_and_paused_queues_wait_for_explicit_send_now(self):
        for blocked in ('stopped', 'failed', 'paused_checkpoint'):
            with self.subTest(status=blocked):
                teams.update_team_state(SID, status=blocked)
                self.board.sessions[SID]['status'] = 'running'
                req_id = f'queued_{blocked}'
                self.assertTrue(self.send(req_id)[1]['queued'])
                self.board.sessions[SID]['status'] = 'completed'
                dispatch.dispatch_ready_cli_followups(self.board)
                self.assert_queue(req_id)
                self.assertTrue(self.started.empty())
                status, promoted = self.call('/followup', {'send_now': req_id})
                if blocked == 'paused_checkpoint':
                    self.assertEqual(status, 409, promoted)
                    self.assertIn('检查点', promoted['error'])
                    dispatch.dispatch_ready_cli_followups(self.board)
                    self.assert_queue(req_id)
                    self.assertTrue(self.started.empty())
                    self.assertEqual(self.call('/interrupt', {})[0], 200)
                    self.assert_queue(req_id)
                    self.assertTrue(self.started.empty())
                    status, promoted = self.call('/followup', {'send_now': req_id})
                self.assertEqual(status, 200, promoted)
                self.assertTrue(promoted['dispatched'])
                self.assertFalse(promoted['need_interrupt'])
                self.assertFalse(promoted['mid_turn'])
                self.assertEqual(self.started.get(timeout=3)[0], req_id)
                self.drain_workers()
                self.assert_queue()

    def test_manual_stop_without_promotion_preserves_head_for_cancel(self):
        self.start_first()
        self.assertTrue(self.send('leave_queued')[1]['queued'])
        self.assertEqual(self.call('/interrupt', {})[0], 200)
        self.drain_workers()
        dispatch.dispatch_ready_cli_followups(self.board)
        self.assert_queue('leave_queued')
        self.assertTrue(self.started.empty())
        self.assertEqual(self.call('/followup', {'cancel': True})[1]['canceled'], 'leave_queued')
        self.assert_queue()

    def test_stop_during_round_finalization_preserves_an_unpromoted_head(self):
        self.start_first()
        self.assertTrue(self.send('leave_queued')[1]['queued'])
        persisting = threading.Event()
        release = threading.Event()

        def persist(board):
            persisting.set()
            release.wait(3)

        with patch.object(team_orchestrator, 'persist_observed', side_effect=persist):
            try:
                self.first_finished.set()
                self.assertTrue(persisting.wait(3))
                self.assertEqual(self.call('/interrupt', {})[0], 200)
            finally:
                release.set()
            self.drain_workers()
        self.assertEqual(teams.get_team_session(SID)['state']['status'], 'stopped')
        self.assert_queue('leave_queued')
        self.assertTrue(self.started.empty())

    def test_admission_race_queues_and_dispatch_race_preserves_the_head(self):
        busy = team_orchestrator.TeamBusyError('正在抢占')
        with patch.object(team_orchestrator, 'start_team_turn', side_effect=busy):
            status, data = self.send('race_request')
            self.assertEqual(status, 202)
            self.assertTrue(data['queued'])
            status, _ = self.send('race_next')
            self.assertEqual(status, 202)
            dispatch.dispatch_ready_cli_followups(self.board)
            self.assert_queue('race_request', 'race_next')
        dispatch.dispatch_ready_cli_followups(self.board)
        self.assertEqual(self.started.get(timeout=3)[0], 'race_request')
        self.assertEqual(self.started.get(timeout=3)[0], 'race_next')

    def test_queue_limit_still_accepts_duplicates(self):
        teams.update_team_state(SID, status='running')
        for idx in range(MAX_QUEUED_FOLLOWUPS):
            self.assertEqual(self.send(f'queued_{idx}')[0], 202)
        self.assertEqual(self.send('excess_request')[0], 409)
        self.assertTrue(self.send('queued_0')[1]['duplicate'])
        with self.board.lock:
            self.assertEqual(len(queued_followups_list(self.board, SID)), MAX_QUEUED_FOLLOWUPS)

    def test_question_card_echo_does_not_land_matching_followups(self):
        teams.record_user_question_confirmation(
            SID, {'q': '先给我解释'}, questions=[{'id': 'q', 'question': '怎么收口？'}], ticket_id='ticket',
        )
        card_text = teams.list_ledger_entries(SID)[-1]['text']
        followup_outbox.upsert('waiting_followup', SID, 'codex', card_text)
        self.board.followups[SID] = {
            'status': 'running', 'original_prompt': card_text, 'client_request_id': 'synthetic_followup',
        }

        status, data = self.call('/messages')
        self.assertEqual(status, 200)
        card, = data['messages']
        self.assertEqual(card['team_meta']['kind'], 'user_confirmation')
        self.assertEqual({item['requestId'] for item in data['outbox']}, {'waiting_followup', 'synthetic_followup'})
        self.assertFalse(followup_outbox.request_status(SID, 'waiting_followup')['landed'])

        teams.append_ledger_entry(SID, 'user', card_text, meta={'request_id': 'waiting_followup'})
        status, data = self.call('/messages')
        self.assertEqual(status, 200)
        self.assertEqual(data['outbox'], [])
        self.assertTrue(followup_outbox.request_status(SID, 'waiting_followup')['landed'])

    def test_every_ledger_message_timestamp_is_iso_and_usable_in_quotes(self):
        kinds = ('user', 'role_reply', 'plan', 'handoff', 'checkpoint', 'gate', 'user_confirmation', 'system')
        seconds = 1796435952.345
        for idx, kind in enumerate(kinds):
            instant = seconds + idx
            stored = instant * 1000 if idx % 2 else instant
            with patch.object(teams.time, 'time', return_value=stored):
                teams.append_ledger_entry(SID, kind, f'测试 {kind}')
        messages = team_orchestrator.read_team_transcript(self.board, SID, include_question_cards=True)['messages']
        self.assertEqual(len(messages), len(kinds))
        for idx, msg in enumerate(messages):
            self.assertTrue(msg['timestamp'].endswith('Z'))
            parsed = datetime.fromisoformat(msg['timestamp'].replace('Z', '+00:00'))
            self.assertEqual(parsed.tzinfo, timezone.utc)
            self.assertAlmostEqual(parsed.timestamp(), seconds + idx, places=6)
            self.assertAlmostEqual(team_orchestrator._timestamp_epoch(msg['timestamp']), seconds + idx, places=6)
        iso = messages[1]['timestamp']
        self.assertEqual(team_orchestrator._iso_utc_timestamp(iso), iso)
        self.assertEqual(team_orchestrator._iso_utc_timestamp(str(seconds * 1000)), messages[0]['timestamp'])
        for invalid in ('', 'invalid', None, True, float('nan'), float('inf')):
            self.assertIsNone(team_orchestrator._iso_utc_timestamp(invalid))
        _, delta = self.call('/messages?since=2')
        self.assertEqual(delta['messages'][1]['timestamp'], iso)
        quote = {key: messages[1][key] for key in ('role', 'text', 'timestamp', 'phase')}
        self.assertEqual(self.send('quoted_request', quote=quote)[0], 202)
        self.assertIn(iso, self.started.get(timeout=3)[1])
