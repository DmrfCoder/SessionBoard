import io
import json
from email.message import Message
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

from tatai import paths
from tatai.core.todo_sink.client import TodoSinkDeliveryResult
from tatai.core.todo_sink.config import TodoSinkConfig
from tatai.core.todo_sink.evaluator import evaluate_session_todo, find_superseded_blocked_sessions
from tatai.core.todo_sink.service import TodoSinkService
from tatai.web.handlers.todo_sink import TodoSinkHandlers


class TodoSinkTest(unittest.TestCase):
    now = 2_000_000

    def setUp(self):
        temp = self.enterContext(TemporaryDirectory())
        self.directory = Path(temp)
        for module, target, replacement in (
            ('cli_continuations', 'root_for_child', lambda sid: None),
            ('cli_continuations', 'all_child_ids', set),
            ('teams', 'all_hidden_worker_session_ids', lambda **kw: set()),
            ('teams', 'root_for_worker_session', lambda sid, **kw: None),
            ('teams', 'resolve_single_model_target', lambda sid, **kw: None),
            ('teams', 'get_team_session', lambda sid, **kw: None),
        ):
            self.enterContext(patch(f'tatai.core.todo_sink.evaluator.{module}.{target}', side_effect=replacement))
        self.watches = self.enterContext(patch(
            'tatai.core.todo_sink.evaluator.schedule_store.list_active_watches', return_value=[]
        ))
        self.enterContext(patch('tatai.core.todo_sink.evaluator._hidden_deploys', return_value=set()))
        self.board = SimpleNamespace(sessions={}, archived_sessions={}, rollout_paths={}, session_topics={},
                                     custom_titles={}, followups={}, lock=threading.RLock())
        self.token = 'fixture-ingest-value'
        token_path = self.directory / 'ingest'
        token_path.write_text(self.token)
        token_path.chmod(0o600)
        self.config = self.directory / 'config'
        self.config.write_text(json.dumps({'enabled': True, 'node': 'mac', 'token_path': str(token_path)}))
        self.config.chmod(0o600)
        self.sent = []
        self.service = TodoSinkService(self.board, data_dir=temp, config_path=self.config, env={}, post_fn=self.post)

    def post(self, endpoint, token, node, events, *, timeout):
        self.assertEqual(token, self.token)
        self.assertEqual(node, 'mac')
        self.assertLessEqual(timeout, 5)
        self.sent.extend(events)
        results = [{
            'event_id': event['event_id'], 'canonical_key': event['canonical_key'],
            'outcome': 'upserted' if event['event_type'] == 'upsert' else 'closed',
        } for event in events]
        return TodoSinkDeliveryResult(ok=True, accepted=len(results), results=results)

    def row(self, sid, **fields):
        self.board.sessions[sid] = {
            'session_id': sid, 'created_by_board': True, 'title': 'Example',
            'status': 'running', 'cwd': '/project/demo', 'updated_at': self.now, **fields,
        }

    def step(self, offset=0, *, flush=True):
        now = self.now + offset
        result = self.service.process_pending_events(now=now)
        self.assertEqual(result.get('errors', 0), 0)
        if flush:
            return self.service.flush_once(now=now)
        return result

    def test_confirmation_reply_then_archive_and_deduplication(self):
        self.row('s', needs_input=True)
        self.service.notify_session_changed('s', reason='waiting_confirmation')
        self.step()
        self.service.notify_session_changed('s', reason='waiting_confirmation')
        self.assertEqual(self.step(1)['batches'], 0)
        self.assertEqual(self.sent[0]['tier'], 'action_now')
        self.board.sessions['s']['needs_input'] = False
        self.service.notify_user_replied('s', occurred_at=self.now + 2)
        self.step(2)
        self.assertEqual(self.sent[-1]['trigger_reason'], 'user_replied')
        self.assertEqual(self.sent[-1]['occurred_at'], self.now + 2)
        self.board.sessions['s']['needs_approval'] = True
        self.service.notify_session_changed('s', reason='approval_changed')
        self.step(3)
        self.service.notify_session_archived('s')
        self.step(4)
        self.assertEqual(self.sent[-1]['trigger_reason'], 'session_archived')
        self.assertEqual([event['event_type'] for event in self.sent], ['upsert', 'close', 'upsert', 'close'])
        self.assertEqual(len({event['event_seq'] for event in self.sent}), 4)

    def test_watch_start_and_completion(self):
        self.row('s')
        self.watches.return_value = [{'created_by_session_id': 'unrelated', 'target_config': {'session_id': 's'}}]
        self.service.notify_watch_changed('s', status='active')
        self.step()
        self.assertEqual((self.sent[-1]['tier'], self.sent[-1]['trigger_reason']), ('watching', 'async_watch'))
        self.watches.return_value = []
        self.service.notify_watch_changed('s', status='completed')
        self.step(1)
        self.assertEqual(self.sent[-1]['trigger_reason'], 'watch_completed')

    def test_question_wait_is_projected_to_root_without_reading_transcript(self):
        self.row('root')
        self.row('child', is_team_worker=True)
        self.board.claude_waits = SimpleNamespace(pending=lambda sid, kind: sid == 'child' and kind == 'question')
        with (
            patch('tatai.core.todo_sink.evaluator.cli_continuations.root_for_child',
                  side_effect=lambda sid: 'root' if sid == 'child' else None),
            patch('tatai.core.todo_sink.evaluator.read_transcript') as transcript,
        ):
            self.service.notify_session_changed('child')
            self.step()
            transcript.assert_not_called()
        self.assertEqual(self.sent[-1]['session_id'], 'root')
        self.assertEqual(self.sent[-1]['trigger_reason'], 'waiting_confirmation')

    def test_natural_followup_is_opt_in_and_never_exports_the_transcript(self):
        self.row('s', status='completed')
        with patch('tatai.core.todo_sink.evaluator.read_transcript', return_value={'messages': [
            {'role': 'user', 'text': '本轮处理发布准备。'},
            {'role': 'assistant', 'text': '保密的原始正文。请你在主仓授权合回 MR 42。'},
        ]}) as transcript:
            self.service.reconcile_recent_sessions(now=self.now, flush=False)
            transcript.assert_not_called()
            self.service.notify_session_changed('s', reason='completed')
            self.step(1)
            transcript.assert_called_once()
        self.assertEqual(self.sent[-1]['trigger_reason'], 'session_followup')
        self.assertEqual(self.sent[-1]['next_action'], '在主仓授权合回 MR 42')
        self.assertNotIn('保密的原始正文', json.dumps(self.sent, ensure_ascii=False))

    def test_stop_drains_notifications_and_unsubscribes(self):
        session_observer, approval_observer = Mock(), Mock()
        self.board.add_session_observer = Mock(return_value=session_observer)
        self.board.approvals = SimpleNamespace(subscribe=Mock(return_value=approval_observer))
        self.row('s', needs_input=True)
        self.service.start()
        self.service.notify_session_changed('s', reason='waiting_confirmation')
        self.service.stop()
        self.service.stop()
        self.assertFalse(self.service._worker.is_alive())
        session_observer.assert_called_once()
        approval_observer.assert_called_once()
        pending = self.service.store.list_pending_outbox()
        self.assertTrue(any(e['session_id'] == 's' for e in self.sent) or
                        any(item['session_id'] == 's' for item in pending))

    def test_exclusion_before_transcript_and_before_retry(self):
        self.row('never', needs_input=True, title='private-title')
        self.row('known', needs_input=True, title='private-title')
        self.service.notify_session_changed('known')
        self.step()
        self.service.notify_session_changed('never')
        self.step(1, flush=False)
        self.board.sessions['never']['security_level'] = 'L4'
        self.board.sessions['known']['security_level'] = 'L4'
        with patch('tatai.core.todo_sink.evaluator.read_transcript') as transcript:
            decision = evaluate_session_todo(self.board, 'known', config=TodoSinkConfig(),
                                             allow_natural_followup=True)
            self.assertEqual(decision['kind'], 'excluded')
            transcript.assert_not_called()
        self.service.notify_session_changed('known')
        self.step(2)
        self.assertEqual([event['session_id'] for event in self.sent], ['known', 'known'])
        close = self.sent[-1]
        self.assertEqual(close['trigger_reason'], 'l4_or_excluded')
        self.assertTrue(close['is_l4'])
        self.assertEqual(close['title'], 'Excluded session')
        self.assertEqual(close['source_url'], f'http://127.0.0.1:{paths.PORT}/')
        self.assertFalse({'topic_id', 'entity_anchors', 'mr_urls'} & close.keys())
        self.assertNotIn('private-title', json.dumps(close))
        self.assertEqual(self.service.store.list_pending_outbox(), [])

    def test_reconcile_dry_run_then_publish_recent_and_close_old(self):
        self.row('recent', needs_approval=True, updated_at=self.now - 13 * 86400)
        self.row('old', needs_approval=True, updated_at=self.now - 15 * 86400)
        self.row('watch')
        self.watches.return_value = [{'created_by_session_id': 'watch'}]
        self.service.notify_watch_changed('watch')
        self.step()
        self.watches.return_value = []
        self.board.archived_sessions['watch'] = self.now
        dry = self.service.reconcile_recent_sessions(now=self.now + 1, dry_run=True)
        self.assertEqual((dry['scanned'], dry['upsert'], dry['close']), (2, 1, 1))
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.service.store.list_pending_outbox(), [])
        result = self.service.reconcile_recent_sessions(now=self.now + 2)
        self.assertEqual(result['delivery']['accepted'], 2)
        self.assertEqual({(event['session_id'], event['trigger_reason']) for event in self.sent[1:]},
                         {('recent', 'waiting_confirmation'), ('watch', 'session_archived')})
        self.assertNotIn(self.token, json.dumps(result))

    def test_settled_only_supersedes_older_blockers_on_same_branch(self):
        def batch(batch_id, state, branch, sid, at, **fields):
            return dict(batch_id=batch_id, state=state, target_branch=branch, completed_at=at,
                        sources=[{'session_id': sid}], **fields)

        old = batch('a', 'blocked', 'main', 'old', 20)
        foreign = batch('b', 'blocked', 'other', 'foreign', 21)
        deferred = batch('c', 'blocked', 'main', 'waiting', 22, deferred_install={'status': 'waiting'})
        settled = batch('d', 'settled', 'main', 'current', 30)
        history = [old, foreign, deferred]
        jobs = [
            {'state': 'blocked', 'target_branch': 'main', 'bound_session_id': 'job', 'blocked_at': 25},
            {'state': 'blocked', 'target_branch': 'main', 'bound_session_id': 'later-job', 'blocked_at': 40},
        ]
        repo = '/project/demo'
        store = SimpleNamespace(
            data_dir=self.directory,
            get_worktree=lambda sid: {'session_id': sid, 'repo_root': repo},
            list_worktrees=lambda: [],
            get_repo_integrator=lambda root: {'meta': {'batches': history}},
            get_latest_integration_job=lambda sid: next((job for job in jobs if job['bound_session_id'] == sid), None),
            list_integration_jobs=lambda **kw: jobs,
        )
        self.board.worktree_store = store
        for sid in ('old', 'foreign', 'current', 'waiting', 'job'):
            self.row(sid)
            self.service.notify_session_changed(sid)
        self.step()
        self.assertEqual({event['session_id'] for event in self.sent}, {'old', 'foreign', 'waiting', 'job'})
        history.append(settled)
        self.assertEqual(find_superseded_blocked_sessions(store, repo, 'main', settled_batch_id='d'), ['old', 'job'])
        self.assertEqual(find_superseded_blocked_sessions(store, repo, 'other', settled_batch_id='d'), [])
        self.service.notify_deploy_batch_changed(repo, 'd', state='settled', target_branch='main',
                                                 source_session_ids=['current'])
        self.step(1)
        self.assertEqual({event['session_id'] for event in self.sent if event['trigger_reason'] == 'superseded'},
                         {'old', 'job'})
        self.assertTrue(self.service.store.get_session_state('tower:mac:foreign')['pushed_active'])

    def test_transport_error_never_persists_exception_with_token(self):
        self.row('s', needs_input=True)
        self.service.notify_session_changed('s')
        self.service._post = Mock(side_effect=ValueError(self.token))
        result = self.step()
        self.assertEqual(result['backoff'], 1)
        rows = self.service.store.list_pending_outbox()
        self.assertEqual(rows[0]['attempts'], 1)
        self.assertGreater(rows[0]['next_retry_at'], self.now)
        self.assertNotIn(self.token, json.dumps((result, rows)))
        self.assertEqual(self.step(1)['batches'], 0)


class TodoSinkHandlerTest(unittest.TestCase):
    def test_handler_bounds_origin_and_local_authentication(self):
        service = Mock()
        service.reconcile_recent_sessions.return_value = {'enabled': True}

        def request(*, kind='local_tool', authenticated=True, origin=True, body=b'', headers=None):
            handler = TodoSinkHandlers()
            handler.current_principal = lambda: SimpleNamespace(kind=kind, authenticated=authenticated)
            handler.valid_write_origin = lambda: origin
            handler.server = SimpleNamespace(todo_sink_service=lambda: service)
            handler.headers = Message()
            header_values = headers if headers is not None else {
                'Content-Length': str(len(body)), 'Content-Type': 'application/json',
            }
            for name, value in header_values.items():
                handler.headers[name] = value
            handler.rfile = io.BytesIO(body)
            handler.send_json = lambda code, data: (code, data)
            return handler.handle_todo_sink_reconcile()[0]

        self.assertEqual(request(authenticated=False), 401)
        self.assertEqual(request(kind='remote_device'), 403)
        self.assertEqual(request(kind='share_guest'), 403)
        self.assertEqual(request(kind='browser', origin=False), 403)
        self.assertEqual(request(body=b'{"days":true}'), 400)
        self.assertEqual(request(body=b'{"days":91}'), 400)
        self.assertEqual(request(body=b'{"flush":1}'), 400)
        self.assertEqual(request(body=b'[]'), 400)
        self.assertEqual(request(body=b' ' * (16 * 1024 + 1)), 400)
        self.assertEqual(request(body=b'{}', headers={'Content-Length': '2'}), 400)
        service.reconcile_recent_sessions.assert_not_called()
        self.assertEqual(request(headers={}), 200)
        service.reconcile_recent_sessions.assert_called_once_with(days=14, flush=True, dry_run=False)
        self.assertEqual(request(kind='browser', body=b'{"days":7,"flush":false,"dry_run":true}'), 200)
        service.reconcile_recent_sessions.assert_called_with(days=7, flush=False, dry_run=True)
