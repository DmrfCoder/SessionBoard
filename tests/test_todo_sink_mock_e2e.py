"""Loopback integration of Tower's HTTP surface, SQLite outbox and Todo transport."""

from contextlib import closing, redirect_stderr, redirect_stdout
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import logging
from threading import Event, Lock, Thread
import time
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

import test_board_http as board_http

from tatai.core import schedule_store
from tatai.core.todo_sink import schema, checkpoint
from tatai.core.todo_sink.client import post_tower_events, post_tower_checkpoints
from tatai.core.todo_sink.service import TodoSinkService
from tatai.storage.db import open_db
from tatai.web import auth


INGEST = '/api/focus/tower/events'
CHECKPOINTS = '/api/focus/tower/checkpoints'
RECONCILE = '/api/todo-sink/reconcile'
INGEST_HEADER = 'X-Focus-Ingest-Token'


class MockPersonalAI(ThreadingHTTPServer):
    def __init__(self, token):
        super().__init__(('127.0.0.1', 0), MockPersonalAIHandler)
        self.token = token
        self.fault = None
        self.lock = Lock()
        self.request_arrived = Event()
        self.delay = Event()
        self.received = []
        self.latest = {}
        self.received_checkpoints = []
        self.latest_checkpoints = {}
        self.facts = []
        self.fact_cursors = {}
        self.trap_hits = 0

    @property
    def origin(self):
        return f'http://127.0.0.1:{self.server_port}'

    def receive(self, envelope):
        counts = dict.fromkeys(('accepted', 'upserted', 'closed', 'facts_saved', 'ignored_stale', 'rejected_unsafe'), 0)
        results = []
        seen = set()
        with self.lock:
            for event in envelope['events']:
                if not isinstance(event, dict):
                    event = {}
                key, event_id = event.get('canonical_key'), event.get('event_id')
                try:
                    schema.validate_event(event)
                    if event['node'] != envelope['source_node'] or event_id in seen:
                        raise ValueError
                except (TypeError, ValueError):
                    outcome = 'rejected_unsafe'
                else:
                    seen.add(event_id)
                    counts['accepted'] += 1
                    old = self.fact_cursors.get(key) if event['event_type'] == 'fact' else self.latest.get(key)
                    seq = event['event_seq']
                    if old and (seq < old['event_seq'] or (
                        seq == old['event_seq'] and (old['event_type'], event['event_type']) != ('upsert', 'close')
                    )):
                        outcome = 'ignored_stale'
                    else:
                        if event['event_type'] == 'fact':
                            outcome = 'fact_saved'
                            self.facts.append(event)
                            self.fact_cursors[key] = event
                        else:
                            outcome = 'upserted' if event['event_type'] == 'upsert' else 'closed'
                            self.latest[key] = event
                            if event['trigger_reason'] == 'l4_or_excluded':
                                self.facts[:] = [f for f in self.facts if f['session_id'] != event['session_id']]
                                for watch_key, watch in list(self.latest.items()):
                                    if watch_key.startswith('tower_watch:') and watch['session_id'] == event['session_id']:
                                        self.latest[watch_key] = dict(event, canonical_key=watch_key)
                self.received.append(event)
                counts['facts_saved' if outcome == 'fact_saved' else outcome] += 1
                results.append(dict(event_id=event_id, canonical_key=key, outcome=outcome))
        return {'ok': True, 'data': dict(counts, results=results)}

    def receive_checkpoints(self, envelope):
        counts = dict.fromkeys(('accepted', 'saved', 'ignored_stale', 'rejected'), 0)
        results = []
        seen = set()
        with self.lock:
            for item in envelope['checkpoints']:
                node, sid = item.get('node'), item.get('session_id')
                version = item.get('checkpoint_version')
                key = (node, sid)
                try:
                    checkpoint.validate_checkpoint(item)
                    if not checkpoint.verify_checkpoint_integrity(item) or node != envelope['source_node'] or key in seen:
                        raise ValueError
                except (TypeError, ValueError):
                    outcome = 'rejected_invalid'
                    counts['rejected'] += 1
                else:
                    seen.add(key)
                    old = self.latest_checkpoints.get(key)
                    if old and version <= old['checkpoint_version']:
                        outcome = 'ignored_stale'
                        counts['ignored_stale'] += 1
                    else:
                        outcome = 'restricted_saved' if checkpoint.is_restricted_checkpoint_header(item) else 'saved'
                        self.latest_checkpoints[key] = item
                        counts['accepted'] += 1
                        counts['saved'] += 1
                self.received_checkpoints.append(item)
                results.append(dict(node=node, session_id=sid, checkpoint_version=version, outcome=outcome))
        return {'ok': True, 'data': dict(counts, results=results)}


class MockPersonalAIHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, status, body=None, location=None):
        raw = json.dumps(body or {}).encode()
        self.send_response(status)
        if location:
            self.send_header('Location', location)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(raw)))
        self.end_headers()
        try:
            self.wfile.write(raw)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):
        if self.path == '/trap':
            with self.server.lock:
                self.server.trap_hits += 1
        self.reply(403)

    def do_POST(self):
        server = self.server
        if self.path == '/trap':
            self.do_GET()
            return
        if self.path not in (INGEST, CHECKPOINTS):
            self.reply(403)
            return
        if self.headers.get(INGEST_HEADER) != server.token:
            self.reply(401)
            return
        try:
            length = int(self.headers.get('Content-Length', '0'))
            if not 1 <= length <= 256 * 1024 or self.headers.get_content_type() != 'application/json':
                raise ValueError
            body = json.loads(self.rfile.read(length))
            items_key = 'checkpoints' if self.path == CHECKPOINTS else 'events'
            if (not isinstance(body, dict) or set(body) != {'schema_version', 'source_node', items_key}
                    or type(body['schema_version']) is not int or body['schema_version'] != 1
                    or body['source_node'] not in ('mac', 'devbox') or not isinstance(body[items_key], list)
                    or not 1 <= len(body[items_key]) <= 50
                    or not all(isinstance(item, dict) for item in body[items_key])):
                raise ValueError
        except (TypeError, ValueError):
            self.reply(400)
            return
        fault = server.fault
        server.request_arrived.set()
        if fault == 'unavailable':
            self.reply(503)
        elif fault == 'redirect':
            self.reply(302, location=server.origin + '/trap')
        elif fault == 'delay':
            server.delay.wait(2)
            self.reply(503)
        else:
            self.reply(200, server.receive_checkpoints(body) if self.path == CHECKPOINTS else server.receive(body))


class TodoSinkMockE2E(unittest.TestCase):
    def setUp(self):
        self.fixture = board_http.BoardHTTPTest()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.board = self.fixture.board
        self.folder = self.fixture.folder
        self.token = uuid4().hex
        self.receiver = MockPersonalAI(self.token)
        server_thread = Thread(target=self.receiver.serve_forever, kwargs={'poll_interval': 0.01}, daemon=True)
        server_thread.start()

        def stop_receiver():
            self.receiver.delay.set()
            self.receiver.shutdown()
            self.receiver.server_close()
            server_thread.join(2)

        self.addCleanup(stop_receiver)
        self.logs = io.StringIO()
        self.enterContext(redirect_stdout(self.logs))
        self.enterContext(redirect_stderr(self.logs))
        capture = logging.StreamHandler(self.logs)
        logging.getLogger().addHandler(capture)
        self.addCleanup(logging.getLogger().removeHandler, capture)
        self.now = time.time()
        self.ui = f'http://127.0.0.1:{self.fixture.port}'
        self.token_file = self.folder / 'fixture-token'
        self.token_file.write_text(self.token)
        self.token_file.chmod(0o600)
        self.config_file = self.folder / 'fixture-config.json'
        self.config = {'enabled': True, 'node': 'mac', 'endpoint': self.receiver.origin + INGEST,
                       'token_path': str(self.token_file), 'ui_base_url': self.ui}
        self.write_config()
        self.model = Mock(return_value=None)
        self.service = self.new_service(model_classifier=self.model)
        self.board._todo_sink = self.service
        self.addCleanup(self.assert_no_token_leak)

    def write_config(self, **overrides):
        self.config_file.write_text(json.dumps(self.config | overrides))
        self.config_file.chmod(0o600)

    def new_service(self, **options):
        return TodoSinkService(self.board, data_dir=self.folder, config_path=self.config_file, env={}, **options)

    def assert_no_token_leak(self):
        self.assertFalse(self.token in self.logs.getvalue(), 'ingest credential appeared in captured log')
        with open_db(self.folder) as conn:
            values = conn.execute('SELECT last_error, payload_json FROM todo_sink_outbox UNION ALL SELECT last_error, payload_json FROM todo_sink_checkpoint_outbox').fetchall()
        self.assertFalse(any(self.token in value for row in values for value in row),
                         'ingest credential appeared in outbox')

    def call(self, origin_port, path, body=None, headers=None, *, method='POST'):
        headers = dict(headers or {})
        if isinstance(body, (dict, list)):
            headers.setdefault('Content-Type', 'application/json')
            body = json.dumps(body).encode()
        with closing(http.client.HTTPConnection('127.0.0.1', origin_port, timeout=4)) as connection:
            connection.request(method, path, body=body, headers=headers)
            response = connection.getresponse()
            raw = response.read()
        self.assertFalse(self.token.encode() in raw, 'ingest credential appeared in HTTP response')
        return response.status, json.loads(raw)

    def tower(self, path, body=None, headers=None):
        return self.call(self.fixture.port, path, body, headers)

    def reconcile(self, **body):
        status, data = self.tower(RECONCILE, body, {'X-Board-Token': self.board.token})
        self.assertEqual(status, 200)
        return data['data']

    def receiver_call(self, body, token=None, path=INGEST, **options):
        headers = {INGEST_HEADER: self.token if token is None else token}
        headers.update(options.pop('headers', {}))
        return self.call(self.receiver.server_port, path, body, headers, **options)

    def row(self, sid=None, **overrides):
        sid = sid or str(uuid4())
        self.board.sessions[sid] = dict(session_id=sid, provider='codex', created_by_board=True,
                                        **({'title': 'fixture session', 'status': 'running',
                                            'updated_at': self.now, 'cwd': str(self.folder / 'demo')} | overrides))
        return sid

    def emit(self, sid, reason='explicit'):
        self.board.notify_todo_sink('notify_session_changed', sid, reason=reason)

    def drain(self, *, flush=True, now=None):
        stamp = self.now if now is None else now
        result = self.service.process_pending_events(now=stamp)
        self.assertEqual(result.get('errors', 0), 0)
        return self.service.flush_once(now=stamp) if flush else result

    def latest(self, sid, trigger, tier=None):
        event = self.receiver.latest[f'tower:mac:{sid}']
        self.assertEqual((event['trigger_reason'], event.get('tier')), (trigger, tier))
        self.assertEqual(event['event_type'], 'upsert' if tier else 'close')
        return event

    def watch(self, sid, *, via_http=False, created_at=None, enabled=True):
        payload = {
            'name': 'mock integration watch', 'job_kind': 'async_watch', 'target_kind': 'script_check',
            'created_by_session_id': sid, 'enabled': enabled,
            'target_config': {'script_type': 'sh', 'script_content': 'exit 0', 'condition': 'exit_zero',
                              'escalate_target': {'target_kind': 'session_followup',
                                                  'target_config': {'session_id': sid, 'prompt': 'fixture'}}},
        }
        if via_http:
            status, reply = self.tower('/api/schedules', payload, {'X-Board-Token': self.board.token})
            self.assertEqual(status, 201)
            return reply['job']['job_id']
        return schedule_store.create_job(payload, now=created_at)['job_id']

    def batch(self, sid, state, branch='main', **fields):
        return {
            'batch_id': uuid4().hex, 'state': state, 'target_branch': branch, 'kind': 'deploy',
            'queued_at': int(self.now) - 900,
            'sources': [{'session_id': sid, 'request': {'source': 'agent_handoff'}}],
            'run_session_id': None, 'launch_id': uuid4().hex, **fields,
        }

    def history(self, *batches):
        root = str(self.folder / 'demo')
        current = batches[-1]
        state = current['state']
        active = state in ('queued', 'started')
        self.board.worktree_store.upsert_repo_integrator(
            root, 'fixture-integrator', title='fixture deploy',
            status='deploying' if active else 'blocked' if state == 'blocked' else 'idle',
            active_batch_id=current['batch_id'] if active else None, meta={'batches': list(batches)},
        )
        return root

    def question_answer(self, sid):
        return self.tower(f'/api/sessions/{sid}/questions', {'answers': {}}, {'Origin': self.ui})[0]

    def test_confirmation_question_reply_archive_delete_and_abandon(self):
        for metadata in ({'needs_input': True}, {'team': {'status': 'paused_checkpoint',
                                                          'checkpoint': {'kind': 'design_confirm'}}}):
            sid = self.row(**metadata)
            self.emit(sid)
            self.drain()
            self.latest(sid, 'waiting_confirmation', 'action_now')
            self.assertEqual(self.question_answer(sid), 200)
            self.drain()
            self.latest(sid, 'user_replied')
        sid = self.row(status='completed', needs_input=True)
        self.emit(sid)
        self.drain()
        self.latest(sid, 'waiting_confirmation', 'action_now')
        self.board.sessions[sid]['needs_input'] = False
        with patch.object(board_http.codex_turns, 'AppServerBridge') as bridge:
            status, _ = self.tower(f'/api/sessions/{sid}/followup',
                                   {'prompt': '继续任务', 'client_request_id': 'fixture-new-reply'},
                                   {'Origin': self.ui})
            self.assertEqual(status, 202)
            bridge.return_value.start.assert_called_once()
        self.drain()
        self.latest(sid, 'user_replied')
        for action in ('archive', 'delete', 'cancel', 'stop'):
            sid = self.row(needs_input=True)
            self.emit(sid)
            self.drain()
            self.latest(sid, 'waiting_confirmation', 'action_now')
            if action == 'archive':
                self.assertTrue(self.board.set_archived(sid, True))
            elif action == 'delete':
                with self.board.lock:
                    self.board.sessions.pop(sid)
                    self.board.mark_observed_deleted(sid)
            elif action == 'cancel':
                self.board.sessions[sid].update(status='completed', needs_input=False)
                self.board.followups[sid] = {'status': 'completed', 'confirmation_pending': True}
                self.emit(sid)
                self.assertEqual(self.drain()['batches'], 0)
                self.latest(sid, 'waiting_confirmation', 'action_now')
                with patch('tatai.core.dispatch.cancel_board_request'):
                    self.assertEqual(self.tower(f'/api/sessions/{sid}/confirmation/resolve',
                                                {'decision': 'cancel'}, {'Origin': self.ui})[0], 200)
            else:
                self.board.sessions[sid].update(turn_id='fixture-turn')
                with patch('tatai.web.handlers.followups.interrupt_app_turn', return_value={'ok': True}):
                    self.assertEqual(self.tower(f'/api/sessions/{sid}/interrupt',
                                                {'turn_id': 'fixture-turn'}, {'Origin': self.ui})[0], 200)
            self.drain()
            self.latest(sid, 'session_archived' if action in ('archive', 'delete') else 'user_abandoned')
        self.model.assert_not_called()

    def test_deployment_and_real_schedule_watch_lifecycles(self):
        sid = self.row()
        batch = self.batch(sid, 'queued')
        root = self.history(batch)
        for state, deferred in [('queued', None), ('started', None), ('blocked', 'waiting'), ('blocked', None),
                                ('settled', None)]:
            batch.update(state=state, deferred_install={'status': deferred})
            self.history(batch)
            self.board.notify_todo_sink('notify_deploy_batch_changed', root, batch['batch_id'], state=state,
                                       target_branch='main', source_session_ids=[sid])
            self.drain()
            if state == 'settled':
                self.latest(sid, 'deploy_settled')
            elif state == 'blocked' and not deferred:
                self.latest(sid, 'deploy_blocked', 'action_now')
            else:
                self.latest(sid, 'deploy_in_progress', 'watching')
                self.assertEqual(self.question_answer(sid), 200)
                self.drain()
                self.latest(sid, 'deploy_in_progress', 'watching')

        watched = self.row()
        job = self.watch(watched, via_http=True)
        self.drain()
        self.latest(watched, 'async_watch', 'watching')
        self.assertEqual(self.question_answer(watched), 200)
        self.drain()
        self.latest(watched, 'async_watch', 'watching')
        status, reply = self.tower(f'/api/schedules/{job}/delete', {},
                                   {'X-Board-Token': self.board.token})
        self.assertEqual(status, 200)
        self.assertTrue(reply['deleted'])
        self.drain()
        self.latest(watched, 'watch_completed')
        self.model.assert_not_called()

    def test_natural_stop_suppressions_and_metadata(self):
        denied = ('纯问答', '纯方案讨论', '建议你可以先优化', 'AI 自审缺少回执，建议复核', '向用户汇报')
        mr = 'https://code.byted.org/team/repo/merge_requests/42'
        action = '请你在主仓授权合回 MR 42。'
        self.model.return_value = {'title': '凭空替换', 'summary': '', 'next_action': '提交另一工单'}
        waiting = self.row(status='completed', pending_questions=[{'created_at': int(self.now) - 30}])
        sid = self.row(status='completed')
        self.board.session_topics[sid] = {'topic_key': 'tower-fixture'}
        with patch('tatai.core.todo_sink.evaluator.read_transcript', return_value={'messages': []}) as transcript:
            self.emit(waiting, 'completed')
            self.drain()
            transcript.assert_called_once()
            self.model.assert_not_called()
            for text in denied:
                transcript.return_value = {'messages': [{'role': 'assistant', 'text': text + '。' + action}]}
                self.emit(sid, 'completed')
                self.assertEqual(self.drain()['batches'], 0)
            transcript.return_value = {'messages': [{'role': 'assistant', 'timestamp': int(self.now) - 60,
                                                       'text': f'正文标记。{action} libra:7 mr:42 {mr}'}]}
            self.emit(sid, 'completed')
            self.drain()
        event = self.latest(sid, 'session_followup', 'action_now')
        self.assertEqual(event['occurred_at'], int(self.now) - 60)
        self.assertEqual(event['next_action'], '在主仓授权合回 MR 42')
        self.assertCountEqual(event['entity_anchors'], ['libra:7', 'mr:42', 'topic:tower-fixture'])
        self.assertEqual(event['mr_urls'], [mr])
        self.assertNotIn('正文标记', json.dumps(event, ensure_ascii=False))
        self.latest(waiting, 'waiting_confirmation', 'action_now')

    def test_protocol_ordering_deduplication_and_batch_validation(self):
        sid = self.row(needs_input=True)
        self.emit(sid)
        self.drain()
        upsert = self.latest(sid, 'waiting_confirmation', 'action_now')
        self.emit(sid)
        self.assertEqual(self.drain()['batches'], 0)
        old = dict(upsert, event_id=uuid4().hex, event_seq=upsert['event_seq'] - 1)
        close = schema.build_close_event(node='mac', session_id=sid, event_seq=upsert['event_seq'],
                                         ui_base_url=self.ui, trigger_reason='user_replied', close_reason='answered')
        payload = lambda events: {'schema_version': 1, 'source_node': 'mac', 'events': events}
        def outcome(event):
            status, response = self.receiver_call(payload([event]))
            self.assertEqual(status, 200)
            return response['data']['results'][0]['outcome']
        self.assertEqual(outcome(old), 'ignored_stale')
        self.assertEqual(outcome(close), 'closed')
        self.assertEqual(outcome(upsert), 'ignored_stale')
        self.assertEqual(outcome(dict(upsert, source_url='javascript:fixture')), 'rejected_unsafe')
        self.assertEqual(outcome(dict(upsert, title='x' * 151)), 'rejected_unsafe')
        self.latest(sid, 'user_replied')
        store = self.service.store
        store.enqueue_event(upsert, now=self.now)
        store.enqueue_event(close, now=self.now)
        store.enqueue_event(upsert, now=self.now)
        self.assertEqual([row['event_id'] for row in store.list_pending_outbox()], [close['event_id']])
        for body in (payload([]), payload([upsert] * 51), dict(payload([upsert]), schema_version=True),
                     dict(payload([upsert]), source_node='other')):
            self.assertEqual(self.receiver_call(body, headers={'Content-Type': 'application/json'})[0], 400)
        # Declare oversize with a tiny body: the receiver rejects headers before reading,
        # so writing a huge body races its early close and can raise BrokenPipeError.
        self.assertEqual(self.receiver_call({}, headers={'Content-Length': str(256 * 1024 + 1)})[0], 400)
        self.assertEqual(self.receiver_call(payload([upsert]), headers={'Content-Type': 'text/plain'})[0], 400)

    def test_503_backoff_coalescing_restart_redirect_and_timeout(self):
        sid = self.row(needs_input=True)
        self.receiver.fault = 'unavailable'
        self.emit(sid)
        self.assertEqual(self.drain()['backoff'], 1)
        old = self.service.store.list_pending_outbox()[0]
        self.assertEqual(self.service.flush_once(now=self.now)['batches'], 0)
        self.assertEqual(self.service.flush_once(now=old['next_retry_at'])['backoff'], 1)
        second = self.service.store.list_pending_outbox()[0]
        self.assertGreater(second['next_retry_at'] - old['next_retry_at'], old['next_retry_at'] - self.now)
        self.emit(sid)
        self.board.sessions[sid]['needs_input'] = False
        self.board.notify_todo_sink('notify_user_replied', sid)
        self.drain(flush=False)
        pending = self.service.store.list_pending_outbox()
        self.assertEqual([item['trigger_reason'] for item in pending], ['user_replied'])
        self.assertGreater(pending[0]['event_seq'], old['event_seq'])
        self.service.stop()
        self.service = self.new_service()
        self.board._todo_sink = self.service
        self.receiver.fault = None
        self.assertEqual(self.service.flush_once(now=self.now + 60)['closed'], 1)
        self.latest(sid, 'user_replied')
        self.board.sessions[sid]['needs_input'] = True
        self.emit(sid, 'waiting_confirmation')
        self.drain(now=self.now + 61)
        event = self.latest(sid, 'waiting_confirmation', 'action_now')
        self.assertGreater(event['event_seq'], pending[0]['event_seq'])
        self.receiver.fault = 'redirect'
        result = post_tower_events(self.config['endpoint'], self.token, 'mac', [event])
        self.assertEqual(result.http_status, 302)
        self.assertFalse(result.ok)
        self.assertEqual(self.receiver.trap_hits, 0)

        self.receiver.fault = 'delay'
        self.receiver.request_arrived.clear()
        other = self.row(needs_input=True)
        self.service = self.new_service(http_timeout=0.6)
        self.board._todo_sink = self.service
        self.service.start()
        self.addCleanup(self.service.stop)
        self.emit(other)
        self.assertTrue(self.receiver.request_arrived.wait(2))
        started = time.monotonic()
        self.board.notify_todo_sink('notify_user_replied', other)
        self.assertLess(time.monotonic() - started, 0.35)
        timed_out = post_tower_events(self.config['endpoint'], self.token, 'mac', [event], timeout=0.2)
        self.assertTrue(timed_out.retryable)
        self.assertIsNone(timed_out.http_status)
        self.service.stop()
        self.assertTrue(self.service.store.list_pending_outbox())

    def test_token_isolation_and_private_config(self):
        sid = self.row(needs_input=True)
        for enforce in (False, True):
            with self.subTest(enforce=enforce), patch.object(board_http.web_handler.BaseHandler,
                                                            '_auth_enforce', return_value=enforce):
                remote = {auth.HEADER_CONNECTOR_TOKEN: self.board.connector_token,
                          auth.HEADER_REMOTE_PRINCIPAL: auth.REMOTE_PRINCIPAL_VALUE,
                          auth.HEADER_REMOTE_DEVICE_ID: 'A' * 43}
                guest = {auth.HEADER_CONNECTOR_TOKEN: self.board.connector_token,
                         auth.HEADER_REMOTE_PRINCIPAL: auth.SHARE_GUEST_PRINCIPAL_VALUE,
                         auth.HEADER_SHARE_ID: self.board.share_store().create(
                             sid, mode='chat', tool_policy='readonly').share_id_str}
                for headers, expected in (({}, 401), ({'X-Board-Token': self.token}, 401), (remote, 403), (guest, 403)):
                    self.assertEqual(self.tower(RECONCILE, {}, headers)[0], expected)
                self.assertTrue(self.reconcile(dry_run=True)['enabled'])

        for mode in ('wide-config', 'wide-token', 'disabled', 'missing-token', 'missing-config'):
            with self.subTest(mode=mode):
                self.write_config(**({'enabled': False} if mode == 'disabled' else {}))
                self.token_file.write_text(self.token)
                self.token_file.chmod(0o600)
                if mode == 'wide-config':
                    self.config_file.chmod(0o644)
                elif mode == 'wide-token':
                    self.token_file.chmod(0o644)
                elif mode == 'missing-token':
                    self.token_file.unlink()
                elif mode == 'missing-config':
                    self.config_file.unlink()
                self.emit(sid)
                report = self.reconcile()
                self.assertFalse(report['enabled'])
                self.assertTrue(report['disabled_reason'])
                self.assertEqual(self.receiver.received, [])
        self.token_file.write_text(self.token)
        self.token_file.chmod(0o600)
        self.write_config()
        self.assertEqual(self.reconcile()['delivery']['upserted'], 1)
        event = self.latest(sid, 'waiting_confirmation', 'action_now')
        envelope = {'schema_version': 1, 'source_node': 'mac', 'events': [event]}
        for scope in ('manager', 'knowledge'):
            self.assertIn(self.receiver_call(envelope, token=scope + '-' + uuid4().hex)[0], (401, 403))
        for path in ('/api/admin/status', '/api/kb/search'):
            for method in ('GET', 'POST'):
                self.assertEqual(self.receiver_call(None, path=path, method=method)[0], 403)
        self.assertEqual(len(self.receiver.received), 1)

    def test_exclusion_matrix_and_redacted_close(self):
        private = self.row(needs_input=True)
        self.write_config(excluded_session_ids=[private])
        excluded = [private]
        for metadata in (
            {'privacy_excluded': True}, {'cwd': '/work/PersonalAI'}, {'topic_key': 'agent-loop-private'},
        ):
            excluded.append(self.row(needs_input=True, **metadata))
        for sid in excluded:
            self.emit(sid)
        self.drain()
        self.assertEqual(self.receiver.received, [])
        allowed = self.row(needs_input=True, cwd='/work/Push_Android_L3',
                           title='private lane mr:42 https://code.byted.org/team/repo/merge_requests/42')
        self.board.session_topics[allowed] = {'topic_key': 'original-topic'}
        self.emit(allowed)
        self.drain()
        event = self.latest(allowed, 'waiting_confirmation', 'action_now')
        self.assertIn('mr_urls', event)
        self.assertIn('topic_id', event)
        self.assertEqual(len(self.receiver.facts), 1)
        self.assertEqual(self.receiver.facts[0]['trigger_reason'], 'session_progress_fact')
        self.write_config(excluded_session_ids=[private, allowed])
        self.emit(allowed)
        self.drain()
        close = self.latest(allowed, 'l4_or_excluded')
        self.assertEqual((close['title'], close['summary'], close['project_name'], close['source_url']),
                         ('Excluded session', '', 'excluded', self.ui + '/'))
        self.assertFalse({'topic_id', 'entity_anchors', 'mr_urls'} & close.keys())
        self.assertNotIn('private lane', json.dumps(close))
        self.assertEqual(self.receiver.facts, [])
        count = len(self.receiver.received)
        self.emit(allowed)
        self.drain()
        self.assertEqual(len(self.receiver.received), count)

    def test_settled_only_supersedes_same_project_and_branch(self):
        old, new, foreign = (self.row() for _ in range(3))
        blocked = self.batch(old, 'blocked')
        other_branch = self.batch(foreign, 'blocked', branch='release/v2')
        current = self.batch(new, 'started')
        repo = self.history(blocked, other_branch, current)
        for sid in (old, new, foreign):
            self.emit(sid)
        self.drain()
        self.latest(old, 'deploy_blocked', 'action_now')
        self.latest(foreign, 'deploy_blocked', 'action_now')
        self.latest(new, 'deploy_in_progress', 'watching')
        current['state'] = 'settled'
        self.history(blocked, other_branch, current)
        self.board.notify_todo_sink('notify_deploy_batch_changed', repo, current['batch_id'], state='settled',
                                   target_branch='main', source_session_ids=[new])
        self.assertEqual(self.drain()['closed'], 2)
        self.latest(new, 'deploy_settled')
        self.latest(old, 'superseded')
        self.latest(foreign, 'deploy_blocked', 'action_now')

    def test_http_reconcile_aligns_four_live_states_and_closes_old_records(self):
        older = self.now - 15 * 86400
        archived = self.row(needs_input=True, updated_at=older)
        excluded = self.row(needs_input=True, updated_at=older)
        finished = self.row(updated_at=older)
        old_job = self.watch(finished)
        for sid in (archived, excluded, finished):
            self.emit(sid)
        self.assertEqual(self.drain()['upserted'], 3)
        self.board.archived_sessions[archived] = self.now
        self.board.sessions[archived]['status'] = 'completed'
        self.write_config(excluded_session_ids=[excluded])
        schedule_store.delete_job(old_job)

        waiting = self.row()
        blocked, deploying, watched = (self.row() for _ in range(3))
        clock = int(self.now)
        blocked_at, started_at, approval_created, watch_created = (
            clock - 660, clock - 500, clock - 420, clock - 300,
        )
        self.history(self.batch(blocked, 'blocked', blocked_at=blocked_at),
                     self.batch(deploying, 'started', started_at=started_at))
        with patch.object(self.board.approvals, 'clock', return_value=approval_created):
            ticket = self.board.approvals.open(
                session_id=waiting, endpoint='codex_cli', channel='codex_app_server',
                kind='command', options=['allow_once', 'deny'], ttl=3600,
            )
        self.assertEqual(ticket['state'], 'pending')
        watch = schedule_store.get_job(self.watch(watched, created_at=watch_created))
        self.assertEqual((watch['status'], watch['created_at']), ('active', watch_created))
        old = self.row(needs_approval=True, updated_at=older)
        chat = self.row(status='completed')
        with patch('tatai.core.todo_sink.evaluator.read_transcript', return_value={'messages': []}) as transcript:
            result = self.reconcile()
            self.assertEqual({call.args[1] for call in transcript.call_args_list},
                             {waiting, blocked, deploying, watched, chat})
        self.assertEqual((result['days'], result['upsert'], result['close']), (14, 4, 3))
        self.assertEqual((result['delivery']['accepted'], result['delivery']['upserted'],
                          result['delivery']['closed'], result['delivery']['pending']), (7, 4, 3, 0))
        for sid, trigger, tier in ((waiting, 'waiting_confirmation', 'action_now'),
                                   (blocked, 'deploy_blocked', 'action_now'),
                                   (deploying, 'deploy_in_progress', 'watching'),
                                   (watched, 'async_watch', 'watching'),
                                   (archived, 'session_archived', None),
                                   (excluded, 'l4_or_excluded', None),
                                   (finished, 'watch_completed', None)):
            self.latest(sid, trigger, tier)
        self.assertEqual({e['session_id'] for e in self.receiver.latest.values() if e['event_type'] == 'upsert'},
                         {waiting, blocked, deploying, watched})
        self.assertFalse({old, chat} & {e['session_id'] for e in self.receiver.received})
        self.assertEqual(
            {e['session_id']: e['occurred_at'] for e in self.receiver.latest.values() if e['event_type'] == 'upsert'},
            {waiting: approval_created, blocked: blocked_at, deploying: started_at, watched: watch_created},
        )
        self.assertEqual(self.reconcile()['delivery']['batches'], 0)

    def test_http_reconcile_rejects_queue_noise_system_pauses_and_expired_questions(self):
        root = str(self.folder / 'demo')
        for state in ('queued', 'blocked'):
            sid = self.row()
            job = self.board.worktree_store.create_integration_job(
                uuid4().hex, repo_root=root, worktree_session_id=sid, bound_session_id=sid,
                turn_key='fixture-turn', branch_name='fixture-worktree', target_branch='main', state=state,
                blocked_at=int(self.now) - 120 if state == 'blocked' else None,
            )
            self.assertEqual(job['state'], state)
            self.assertFalse(job['deploy_requested'])

        zombie, implicit, missing_time = (self.row() for _ in range(3))
        self.history(
            self.batch(zombie, 'queued'),
            self.batch(missing_time, 'blocked', queued_at=None),
            self.batch(implicit, 'started', sources=[{'session_id': implicit, 'request': {'source': 'implicit'}}]),
        )
        for checkpoint in (
            {'kind': 'service_restart'}, {'kind': 'company_channel'},
            {'kind': 'design_confirm', 'company_only': True},
        ):
            self.row(team={'status': 'paused_checkpoint',
                           'checkpoint': {**checkpoint, 'paused_at': int(self.now) - 60}})
        expired = self.row()
        self.board.questions.cache = {
            expired: (time.monotonic() - 3, {'pending': [{'created_at': int(self.now) - 60}]}),
        }
        expired_watch = schedule_store.get_job(self.watch(self.row(), created_at=int(self.now) - 86400))
        self.assertEqual(expired_watch['status'], 'active')
        self.assertLess(expired_watch['expires_at'], self.now)
        disabled_watch = schedule_store.get_job(self.watch(self.row(), enabled=False))
        self.assertFalse(disabled_watch['enabled'])

        result = self.reconcile(flush=True)
        self.assertEqual(result['scanned'], 11)
        self.assertEqual(result['upsert'], 0)
        self.assertEqual(result['delivery']['accepted'], 0)
        self.assertEqual(result['delivery']['pending'], 0)
        self.assertEqual(self.receiver.received, [])
        self.model.assert_not_called()

    def test_http_reconcile_closes_pushed_and_pending_legacy_noise_in_one_pass(self):
        clock = int(self.now)
        completed_blocker = self.row()
        self.history(self.batch(completed_blocker, 'blocked'),
                     self.batch(self.row(), 'settled', completed_at=clock - 480))

        def enqueue_legacy(sid, trigger, tier):
            detail = {'next_action': 'fixture legacy action'} if tier == 'action_now' else {
                'watch_condition': 'fixture legacy watch',
            }
            event = schema.build_upsert_event(
                node='mac', session_id=sid, event_seq=self.service.store.next_event_seq(clock - 600),
                ui_base_url=self.ui, occurred_at=clock - 3600, trigger_reason=trigger, tier=tier, **detail,
            )
            self.service.store.enqueue_event(event, fingerprint=schema.compute_event_fingerprint(event),
                                             now=clock - 600)
            return event

        pushed = (
            (self.row(), 'deploy_blocked', 'action_now', 'deploy_settled'),
            (completed_blocker, 'deploy_blocked', 'action_now', 'superseded'),
            (self.row(), 'deploy_in_progress', 'watching', 'deploy_settled'),
            (self.row(), 'async_watch', 'watching', 'watch_completed'),
            (self.row(), 'waiting_confirmation', 'action_now', 'user_replied'),
            (self.row(status='completed'), 'session_followup', 'action_now', 'user_replied'),
        )
        originals = {sid: enqueue_legacy(sid, trigger, tier) for sid, trigger, tier, _ in pushed}
        self.assertEqual(self.drain()['upserted'], len(pushed))
        self.assertEqual({row['session_id'] for row in self.service.store.list_pushed_active(node='mac')},
                         set(originals))
        pending = (
            (self.row(), 'deploy_blocked', 'action_now', 'deploy_settled'),
            (self.row(), 'waiting_confirmation', 'action_now', 'user_replied'),
        )
        originals.update({sid: enqueue_legacy(sid, trigger, tier) for sid, trigger, tier, _ in pending})
        self.assertEqual({row['session_id'] for row in self.service.store.list_pending_outbox()},
                         {sid for sid, *_ in pending})

        earliest = int(time.time())
        with patch('tatai.core.todo_sink.evaluator.read_transcript', return_value={'messages': [
            {'role': 'assistant', 'text': '纯问答，本轮已经结束。'},
        ]}):
            result = self.reconcile(flush=True)
        latest = int(time.time())
        expected = len(originals)
        self.assertEqual((result['upsert'], result['close']), (0, expected))
        self.assertEqual((result['delivery']['accepted'], result['delivery']['closed'],
                          result['delivery']['pending'], result['delivery']['pushed_active']),
                         (expected, expected, 0, 0))
        self.assertEqual(self.service.store.list_pending_outbox(), [])
        events = self.receiver.received[len(pushed):]
        self.assertEqual({e['session_id'] for e in events}, set(originals))
        self.assertEqual(len(events), expected)
        for sid, _, _, reason in (*pushed, *pending):
            event = self.latest(sid, reason)
            self.assertGreater(event['event_seq'], originals[sid]['event_seq'])
            self.assertGreaterEqual(event['occurred_at'], earliest)
            self.assertLessEqual(event['occurred_at'], latest)
        self.assertTrue(all(e['event_type'] == 'close' for e in self.receiver.latest.values()))
        self.assertEqual(self.reconcile(flush=True)['delivery']['batches'], 0)

    def test_http_out_of_window_active_pushed_and_pending_not_closed(self):
        clock=int(self.now)
        sids=[]
        expected={}
        for pending in (False,True):
            approval=self.row(updated_at=clock-15*86400,needs_approval=True)
            watch=self.row(updated_at=clock-15*86400)
            blocked=self.row(updated_at=clock-15*86400)
            sids.extend([approval,watch,blocked])
            self.board.sessions[approval]['pending_approvals']=[{'state':'pending','created_at':clock-120}]
            self.watch(watch,created_at=clock-100)
            # One branch per blocked source keeps both explicit histories live.
            batch=self.batch(blocked,'blocked',branch='branch-'+str(pending),blocked_at=clock-80)
            if pending:
                batches.append(batch)
            else:
                batches=[batch]
            self.history(*batches)
            for sid,trigger,tier,stamp in [(approval,'waiting_confirmation','action_now',clock-120),
                                          (watch,'async_watch','watching',clock-100),
                                          (blocked,'deploy_blocked','action_now',clock-80)]:
                expected[sid]=stamp
                self.emit(sid)
            self.drain(flush=not pending)
        original_pending={i['session_id']:i['event'] for i in self.service.store.list_pending_outbox()}
        self.assertEqual(len(original_pending),3)
        result=self.reconcile(days=1,flush=False)
        self.assertEqual(result['close'],0)
        self.assertEqual({i['session_id']:i['event'] for i in self.service.store.list_pending_outbox()},original_pending)
        self.assertEqual(len(self.service.store.list_pushed_active()),3)
        result=self.reconcile(days=14,flush=True)
        self.assertEqual(result['close'],0)
        self.assertEqual({e['session_id']:e['occurred_at'] for e in self.receiver.latest.values()},expected)
        self.assertTrue(all(e['event_type']=='upsert' for e in self.receiver.latest.values()))
        resolved=sids[0]
        self.board.sessions[resolved]['needs_approval']=False
        self.board.sessions[resolved]['pending_approvals']=[]
        result=self.reconcile(days=1,flush=True)
        self.assertEqual(result['close'],1)
        self.assertEqual(result['delivery']['closed'],1)
        self.latest(resolved,'user_replied')
        self.assertTrue(all(e['event_type']=='upsert' for e in self.receiver.latest.values() if e['session_id']!=resolved))
        self.assertEqual({e['session_id']:e['occurred_at'] for e in self.receiver.latest.values() if e['event_type']=='upsert'},
                         {sid:stamp for sid,stamp in expected.items() if sid!=resolved})

    def exit_transcript(self, text):
        return patch('tatai.core.todo_sink.evaluator.read_transcript', return_value={'messages': [
            {'role': 'user', 'text': '/Users/u/Downloads/1223_honor.txt 处理日志', 'timestamp': self.now - 1},
            {'role': 'assistant', 'text': text, 'timestamp': self.now},
        ]})

    def test_external_objects_full_lifecycle_and_blacklist(self):
        sid = self.row(status='completed', cwd='/project/Push_Android_L3')
        text = ('已启动实验 6120665。已创建 [MR !42](https://code.byted.org/g/r/merge_requests/42)，待合并。'
                '已提交灰度 [发布单 900123](https://settings.bytedance.net/deploy/900123)。')
        with self.exit_transcript(text) as read:
            self.emit(sid, 'completed'); result = self.drain()
            read.assert_called_once()
        self.assertEqual(result['upserted'], 3)
        keys = {'tower_watch:libra:6120665', 'tower_watch:mr:42', 'tower_watch:settings_deploy:900123'}
        self.assertTrue(keys <= self.receiver.latest.keys())
        for reason in ('user_replied', 'watch_completed', 'session_archived', 'user_abandoned'):
            self.service._submit('close', sid, self.now, reason=reason)
            self.drain()
        self.reconcile()
        self.assertTrue(all(self.receiver.latest[key]['event_type'] == 'upsert' for key in keys))
        self.write_config(excluded_session_ids=[sid])
        with self.exit_transcript('must not read') as read:
            self.emit(sid, 'updated'); self.drain()
            read.assert_not_called()
        for key in keys:
            event = self.receiver.latest[key]
            self.assertEqual((event['event_type'], event['trigger_reason']), ('close', 'l4_or_excluded'))
            self.assertFalse(set(event) & {'topic_id', 'entity_anchors', 'mr_urls', 'settings_deploy_urls', 'artifacts'})
            self.assertNotIn(self.token, json.dumps(event))
        count = len(self.receiver.received)
        self.emit(sid, 'updated'); self.drain()
        self.assertEqual(len(self.receiver.received), count)

    def test_completion_fact_independent_table_dedup_and_cleanup(self):
        sid = self.row(status='completed', cwd='/project/Push_Android_L3')
        text = '已完成 PushSDK 3.9.49-rc.1.1-bugfix 升级并推送远端分支 rc/develop（尚未创建 MR）。'
        with self.exit_transcript(text):
            self.emit(sid, 'completed'); result = self.drain()
        self.assertEqual(result['facts_saved'], 1)
        self.assertEqual(len(self.receiver.facts), 1)
        self.assertNotIn(f'tower:mac:{sid}', self.receiver.latest)
        fact = self.receiver.facts[0]
        self.assertTrue({'1223_honor.txt', '3.9.49-rc.1.1-bugfix'} <= set(fact['artifacts']))
        self.assertNotIn('/Users/', json.dumps(fact))
        self.assertFalse(self.service.store.list_pushed_active())
        self.service = self.new_service(); self.board._todo_sink = self.service
        with self.exit_transcript(text):
            self.emit(sid, 'completed'); result = self.drain()
        self.assertEqual(result['facts_saved'], 0)
        self.assertEqual(len(self.receiver.facts), 1)
        self.write_config(excluded_session_ids=[sid])
        self.emit(sid, 'updated'); self.drain()
        self.assertFalse(self.receiver.facts)
        self.assertFalse(self.service.store.has_pushed_fact('mac', sid))
        self.latest(sid, 'l4_or_excluded')

    def test_unsafe_exit_metadata_never_reads_or_sends(self):
        blacklisted = self.row(status='completed')
        self.write_config(excluded_session_ids=[blacklisted])
        sids = [blacklisted]
        for fields in (dict(privacy_excluded=True), dict(cwd='/project/PersonalAI'),
                       dict(topic_key='agent-loop-private')):
            sids.append(self.row(status='completed', **fields))
        for sid in sids:
            with self.exit_transcript('已启动实验 6120665。已完成修复验证。') as read, \
                 patch('tatai.core.todo_sink.evaluator.goal_ledger.get_session_ledger') as ledger:
                self.emit(sid, 'completed'); self.drain()
                read.assert_not_called(); ledger.assert_not_called()
        self.assertFalse(self.receiver.received)

    def test_mixed_batch_contract_and_retry_exclusion(self):
        sid = self.row(status='completed', cwd='/project/Push_Android_L3')
        base = dict(node='mac', session_id=sid, ui_base_url=self.ui, title='Completed repair',
                    summary='Repair verified', event_seq=1)
        events = [
            schema.build_upsert_event(**base, tier='action_now', trigger_reason='waiting_confirmation', next_action='Approve'),
            schema.build_upsert_event(**dict(base, event_seq=2), tier='watching', trigger_reason='external_watch',
                                      primary_anchor='libra:6120665', entity_anchors=['libra:6120665'], watch_condition='Review tomorrow'),
            schema.build_close_event(**dict(base, event_seq=3), trigger_reason='user_replied', close_reason='Replied'),
            schema.build_fact_event(**dict(base, event_seq=4)),
        ]
        result = post_tower_events(self.receiver.origin + INGEST, self.token, 'mac', events)
        self.assertTrue(result.ok)
        self.assertEqual((result.accepted, result.upserted, result.closed, result.facts_saved), (4, 2, 1, 1))
        self.assertEqual({e['outcome'] for e in result.results}, {'upserted', 'closed', 'fact_saved'})
        boundary = [dict(events[0], session_id=f'boundary-{index}', canonical_key=f'tower:mac:boundary-{index}',
                         event_id=str(uuid4())) for index in range(50)]
        self.assertEqual(post_tower_events(self.receiver.origin + INGEST, self.token, 'mac', boundary).accepted, 50)
        oversized = [dict(events[0], event_id=str(uuid4())) for _ in range(51)]
        self.assertFalse(post_tower_events(self.receiver.origin + INGEST, self.token, 'mac', oversized).ok)
        huge = dict(events[0], project_name='x' * (256 * 1024))
        self.assertFalse(post_tower_events(self.receiver.origin + INGEST, self.token, 'mac', [huge]).ok)
        retry_sid = self.row(status='completed', cwd='/project/Push_Android_L3')
        self.receiver.fault = 'unavailable'
        with self.exit_transcript('已启动实验 7120665。已完成修复验证。'):
            self.emit(retry_sid, 'completed'); result = self.drain()
        self.assertEqual(result['backoff'], 2)
        self.assertEqual({i['event_type'] for i in self.service.store.list_pending_outbox()}, {'upsert', 'fact'})
        count = len(self.receiver.received)
        self.write_config(excluded_session_ids=[retry_sid])
        self.receiver.fault = None
        with self.exit_transcript('must not read') as read:
            result = self.service.flush_once(now=self.now + 20)
            read.assert_not_called()
        self.assertEqual(len(self.receiver.received), count)
        self.assertEqual(result['pending'], 0)

    def test_libra_draft_action_now_lifecycle_and_fact_cleanup(self):
        sid = self.row(status='completed', cwd='/project/Push_Android_L3')
        text = ('已经给新实验 `6120665` 加上了「抖音版本 `>= 41.0.0`」的过滤条件并回读核验生效，'
                '目前仍保持未启动/待提审状态（未切线上流量）。均未启动或提交审批。')
        with self.exit_transcript(text) as read:
            self.emit(sid, 'completed'); result = self.drain()
            read.assert_called_once()
        self.assertEqual((result['upserted'], result['facts_saved']), (1, 1))
        key = 'tower_watch:libra:6120665'
        event = self.receiver.latest[key]
        self.assertEqual((event['tier'], event['title'], event['next_action']),
                         ('action_now', '实验 6120665 待提审启动', '前往 Libra 核对配置并提审启动实验 6120665'))
        self.assertNotIn('watch_condition', event)
        self.assertEqual(len(self.receiver.facts), 1)
        for reason in ('user_replied', 'watch_completed', 'session_archived'):
            self.service._submit('close', sid, self.now, reason=reason); self.drain()
        self.reconcile()
        self.assertEqual(self.receiver.latest[key]['event_type'], 'upsert')
        self.assertEqual(self.receiver.latest[key]['tier'], 'action_now')
        self.write_config(excluded_session_ids=[sid])
        with self.exit_transcript('must not read') as read:
            self.emit(sid, 'updated'); self.drain()
            read.assert_not_called()
        self.assertFalse(self.receiver.facts)
        closed = self.receiver.latest[key]
        self.assertEqual((closed['event_type'], closed['trigger_reason']), ('close', 'l4_or_excluded'))
        self.assertFalse(set(closed) & {'topic_id', 'entity_anchors', 'mr_urls', 'settings_deploy_urls', 'artifacts'})
        self.assertNotIn(self.token, json.dumps(closed))
        count = len(self.receiver.received)
        self.emit(sid, 'updated'); self.drain()
        self.assertEqual(len(self.receiver.received), count)

    def test_startup_historical_exits_backfill_once(self):
        honor = self.row(status='completed', cwd='/project/Push_Android_L3')
        draft = self.row(status='completed', cwd='/project/Push_Android_L3')
        old = self.row(status='completed', updated_at=self.now-20*86400)
        completed = Event()
        service = self.new_service(startup_reconcile_delay=0)
        self.service = service; self.board._todo_sink = service
        self.addCleanup(service.stop)
        original = service.reconcile_recent_sessions
        def reconcile(**kwargs):
            result = original(**kwargs); completed.set(); return result
        def messages(board, sid, **kwargs):
            text = ('已完成 PushSDK 3.9.49-rc.1.1-bugfix 升级并推送分支 rc/develop。' if sid==honor else
                    '已更新实验 6120665 配置并回读核验生效，当前未启动待提审。')
            return {'messages': [dict(role='user', text='排查 1223_honor.txt', timestamp=self.now-1),
                                 dict(role='assistant', text=text, timestamp=self.now)]}
        with patch.object(service, 'reconcile_recent_sessions', side_effect=reconcile) as reconcile_mock, \
             patch('tatai.core.todo_sink.evaluator.read_transcript', side_effect=messages) as read:
            before = time.monotonic(); service.start()
            self.assertLess(time.monotonic()-before, .5)
            self.assertTrue(completed.wait(3))
            service.stop()
            reconcile_mock.assert_called_once_with(days=14, flush=True)
            self.assertEqual({call.args[1] for call in read.call_args_list}, {honor, draft})
        self.assertEqual(len(self.receiver.facts), 2)
        self.assertEqual(self.receiver.latest['tower_watch:libra:6120665']['tier'], 'action_now')
        self.assertNotIn(f'tower:mac:{old}', self.receiver.latest)
        with patch('tatai.core.todo_sink.evaluator.read_transcript', side_effect=messages):
            result = service.reconcile_recent_sessions(now=self.now)
        self.assertEqual(result['duplicate'], 3)
        self.assertEqual(result['delivery']['accepted'], 0)

    def test_startup_real_l4_never_restores_restricted_content(self):
        sid = self.row(status='completed', cwd='/project/Push_Android_L3')
        base = dict(node='mac', session_id=sid, ui_base_url=self.ui, title='Old repair', summary='Verified')
        event = schema.build_fact_event(**base, event_seq=1)
        self.service.store.enqueue_event(event, now=self.now-2)
        self.service.flush_once(now=self.now-2)
        self.assertEqual(len(self.receiver.facts), 1)
        self.board.sessions[sid].update(is_l4=True, cwd='/project/Push_Android2')
        skipped = self.row(status='completed', cwd='/project/Push_Android3')
        with patch('tatai.core.todo_sink.evaluator.read_transcript') as read:
            first = self.service.reconcile_recent_sessions(now=self.now)
            again = self.service.reconcile_recent_sessions(now=self.now+1)
            read.assert_not_called()
        self.assertEqual((first['fact'], first['upsert']), (0, 0))
        self.assertFalse(self.receiver.facts)
        self.assertTrue(self.latest(sid, 'l4_or_excluded')['is_l4'])
        self.assertFalse(any(e['session_id'] == skipped for e in self.receiver.received))
        self.assertEqual(len(self.receiver.received_checkpoints), 2)
        self.assertTrue(all(checkpoint.is_restricted_checkpoint_header(c) for c in self.receiver.received_checkpoints))
        self.assertEqual(again['delivery']['batches'], 0)

    def test_startup_scheme_a_bridge_workspace_and_uggt_live_facts_e2e(self):
        remote_pin = 'pin-secret-never-leak'
        (self.folder / 'remote-settings.json').write_text(json.dumps({
            'enabled': True, 'relay_url': 'https://jofun.net/tower',
            'custom_slug': 'xuefanggang', 'access_pin': remote_pin,
        }))
        ws_running = self.row(
            status='running', cwd='/work/PersonalAI/tower_agent_workspace/chat-1',
            project_root='/work/PersonalAI', title='代理工作区知微排查',
        )
        fg_done = self.row(status='completed', source_kind='feishu_group', title='飞书群实验与知微推进')
        non_uuid = self.row('manual-non-uuid-1', status='completed', source_kind='manual', title='手工非UUID任务')
        self_repo = self.row(status='completed', cwd='/work/PersonalAI', title='PersonalAI主仓')
        blacklisted = self.row(status='completed', title='隐私黑名单会话')
        self.write_config(excluded_session_ids=[blacklisted])

        uggt_bare = 'agt_0123456789abcdef'
        uggt_explicit = 'https://uggt.bytedance.net/workbench?task=agt_fedcba9876543210'
        completed = Event()
        self.service = self.new_service(startup_reconcile_delay=0)
        self.board._todo_sink = self.service
        self.addCleanup(self.service.stop)
        original = self.service.reconcile_recent_sessions

        def reconcile(**kwargs):
            result = original(**kwargs)
            completed.set()
            return result

        def messages(board, sid, **kwargs):
            self.assertNotIn(sid, (self_repo, blacklisted))
            if sid == ws_running:
                text = f'正在排查通知回调异常，已提交知微单 {uggt_bare} 并抓取系统日志。'
            elif sid == fg_done:
                text = (f'已更新实验 6120665 配置并保存，当前未启动待提审。'
                        f'知微报告 {uggt_explicit} 已核验完成。请你在主仓授权合回 MR 42。')
            else:
                text = '已完成推送链路回归验证并归档产物 1223_honor.txt。'
            return {'messages': [
                dict(role='user', text='排查任务进展', timestamp=self.now - 1),
                dict(role='assistant', text=text, timestamp=self.now),
            ]}

        with patch('tatai.core.todo_sink.evaluator.read_transcript', side_effect=messages) as read, \
             patch.object(self.service, 'reconcile_recent_sessions', side_effect=reconcile) as startup:
            self.service.start()
            self.assertTrue(completed.wait(3))
            self.service.stop()
            startup.assert_called_once_with(days=14, flush=True)
            self.assertEqual({call.args[1] for call in read.call_args_list}, {ws_running, fg_done, non_uuid})

        facts_by_sid = {f['session_id']: f for f in self.receiver.facts}
        self.assertEqual(set(facts_by_sid), {ws_running, fg_done, non_uuid})
        self.assertNotIn(f'tower:mac:{ws_running}', self.receiver.latest)
        self.assertNotIn(f'tower:mac:{fg_done}', self.receiver.latest)
        self.assertNotIn(f'tower:mac:{non_uuid}', self.receiver.latest)
        self.assertFalse({self_repo, blacklisted} & {e['session_id'] for e in self.receiver.received})

        ws_fact = facts_by_sid[ws_running]
        self.assertEqual((ws_fact['trigger_reason'], ws_fact['session_status']),
                         ('session_progress_fact', 'running'))
        self.assertEqual(ws_fact['source_url'], f'https://jofun.net/tower/xuefanggang/tasks/{ws_running}')
        self.assertEqual(ws_fact['uggt_urls'], [f'http://uggt.bytedance.net/workbench?task={uggt_bare}'])
        self.assertIn(f'uggt:{uggt_bare}', ws_fact['entity_anchors'])

        fg_fact = facts_by_sid[fg_done]
        self.assertEqual((fg_fact['trigger_reason'], fg_fact['session_status']),
                         ('session_completed_fact', 'completed'))
        self.assertEqual(fg_fact['source_url'], f'https://jofun.net/tower/xuefanggang/tasks/{fg_done}')
        self.assertEqual(fg_fact['uggt_urls'], [uggt_explicit])
        self.assertIn('uggt:agt_fedcba9876543210', fg_fact['entity_anchors'])

        watch = self.receiver.latest['tower_watch:libra:6120665']
        self.assertEqual((watch['event_type'], watch['tier'], watch['source_url']),
                         ('upsert', 'action_now', f'https://jofun.net/tower/xuefanggang/tasks/{fg_done}'))

        manual_fact = facts_by_sid[non_uuid]
        self.assertEqual(manual_fact['trigger_reason'], 'session_completed_fact')
        self.assertEqual(manual_fact['source_url'], f'https://jofun.net/tower/xuefanggang/?task={non_uuid}')
        self.assertNotIn(remote_pin, json.dumps(self.receiver.received, ensure_ascii=False))

        with patch('tatai.core.todo_sink.evaluator.read_transcript', side_effect=messages):
            again = self.service.reconcile_recent_sessions(now=self.now + 1)
        self.assertEqual((again['duplicate'], again['delivery']['batches']), (4, 0))

    def test_checkpoint_settlement_and_startup_reconcile_loopback(self):
        sid = self.row(status='completed')
        with patch('tatai.core.todo_sink.evaluator.read_transcript', return_value={'messages': [
            dict(role='assistant', text='已完成修复验证。', timestamp=self.now)]}) as read:
            self.emit(sid, 'completed'); self.drain()
            read.assert_called_once()
        cp = self.receiver.latest_checkpoints[('mac', sid)]
        self.assertTrue(cp['quiescent'])
        self.assertTrue(checkpoint.verify_checkpoint_integrity(cp))
        recent = self.row(status='idle')
        with patch('tatai.core.todo_sink.evaluator.read_transcript', return_value={'messages': []}) as read:
            report = self.service.reconcile_recent_sessions(now=self.now+1)
            self.assertEqual([c.args[1] for c in read.call_args_list].count(recent), 1)
        self.assertIn(('mac', recent), self.receiver.latest_checkpoints)
        self.assertGreaterEqual(report['checkpoints'].get('enqueued', 0), 1)

    def test_checkpoint_loopback_retry_then_new_l4_is_safe_header(self):
        sid = self.row(status='completed')
        self.receiver.fault = 'unavailable'
        with patch('tatai.core.todo_sink.evaluator.read_transcript', return_value={'messages': [
            dict(role='assistant', text='local-original-never-send', timestamp=self.now)]}):
            self.emit(sid, 'completed'); first = self.drain()
        self.assertEqual(first['checkpoint_backoff'], 1)
        old = self.service.store.list_pending_checkpoints()[0]
        self.assertEqual(old['attempts'], 1)
        self.assertFalse(self.receiver.received_checkpoints)
        self.board.sessions[sid]['is_l4'] = True
        self.receiver.fault = None
        with patch('tatai.core.todo_sink.evaluator.read_transcript') as read:
            delivery = self.service.flush_once(now=self.now+20)
            read.assert_not_called()
        sent = self.receiver.latest_checkpoints[('mac', sid)]
        self.assertGreater(sent['checkpoint_version'], old['checkpoint_version'])
        self.assertTrue(checkpoint.is_restricted_checkpoint_header(sent))
        self.assertNotIn('local-original-never-send', json.dumps(self.receiver.received_checkpoints))
        self.assertEqual(delivery['checkpoint_pending'], 0)

    def test_checkpoint_receiver_contract_auth_integrity_and_monotonicity(self):
        cp = checkpoint.build_checkpoint(node='mac', session_id='cp-' + 'protocol-sample', checkpoint_version=2)
        payload = checkpoint.build_checkpoints_payload('mac', [cp])
        self.assertEqual(self.receiver_call(payload, path=CHECKPOINTS, token='wrong')[0], 401)
        self.assertEqual(self.receiver_call(dict(payload, schema_version=2), path=CHECKPOINTS)[0], 400)
        self.assertEqual(self.receiver_call(dict(payload, source_node='invalid'), path=CHECKPOINTS)[0], 400)
        self.assertEqual(self.receiver_call({}, path=CHECKPOINTS, headers={'Content-Length': str(256*1024+1)})[0], 400)
        first = post_tower_checkpoints(self.receiver.origin+CHECKPOINTS, self.token, 'mac', [cp])
        self.assertEqual((first.ok, first.saved), (True, 1))
        stale = post_tower_checkpoints(self.receiver.origin+CHECKPOINTS, self.token, 'mac', [dict(cp, checkpoint_version=1,
            integrity_sha256=checkpoint.compute_checkpoint_integrity_sha256(dict(cp, checkpoint_version=1)))])
        self.assertEqual(stale.ignored_stale, 1)
        invalid = dict(cp, title='tampered')
        self.assertEqual(post_tower_checkpoints(self.receiver.origin+CHECKPOINTS, self.token, 'mac', [invalid]).rejected, 1)
        self.assertEqual(self.receiver.latest_checkpoints[('mac','cp-protocol-sample')]['checkpoint_version'], 2)
