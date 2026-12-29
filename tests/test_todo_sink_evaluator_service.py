import io
from copy import deepcopy
import json
import os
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
from tatai.core.todo_sink.client import TodoSinkDeliveryResult, CheckpointDeliveryResult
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
        self.sent_checkpoints = []
        self.service = TodoSinkService(self.board, data_dir=temp, config_path=self.config, env={}, post_fn=self.post, checkpoint_post_fn=self.post_checkpoints)

    def tearDown(self):
        log = os.environ.get("TATAI_TEST_GUARD_LOG")
        if log:
            self.assertEqual(Path(log).read_text(), "")

    def post(self, endpoint, token, node, events, *, timeout):
        self.assertEqual(token, self.token)
        self.assertEqual(node, 'mac')
        self.assertLessEqual(timeout, 5)
        self.sent.extend(events)
        results = [{
            'event_id': event['event_id'], 'canonical_key': event['canonical_key'],
            'outcome': {'upsert': 'upserted', 'close': 'closed', 'fact': 'fact_saved'}[event['event_type']],
        } for event in events]
        return TodoSinkDeliveryResult(ok=True, accepted=len(results), results=results)

    def post_checkpoints(self, endpoint, token, node, checkpoints, *, timeout):
        from tatai.core.todo_sink.checkpoint import validate_checkpoint
        self.assertEqual(token, self.token)
        self.assertEqual(node, 'mac')
        self.assertLessEqual(timeout, 5)
        for item in checkpoints:
            validate_checkpoint(item)
        self.sent_checkpoints.extend(deepcopy(checkpoints))
        results = [dict(node=node, session_id=item['session_id'],
                        checkpoint_version=item['checkpoint_version'], outcome='saved')
                   for item in checkpoints]
        return CheckpointDeliveryResult(ok=True, accepted=len(results), saved=len(results), results=results)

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
        self.watches.return_value = [{'created_by_session_id': 'unrelated', 'target_config': {'session_id': 's'}, 'status': 'active', 'created_at': self.now}]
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
        self.board.claude_waits = SimpleNamespace(pending=lambda sid, kind: [{'created_at': self.now}] if sid == 'child' and kind == 'question' else [])
        with (
            patch('tatai.core.todo_sink.evaluator.cli_continuations.root_for_child',
                  side_effect=lambda sid: 'root' if sid == 'child' else None),
            patch('tatai.core.todo_sink.evaluator.read_transcript', return_value={'messages': []}) as transcript,
        ):
            direct = evaluate_session_todo(self.board, 'child', config=TodoSinkConfig())
            self.assertEqual((direct['session_id'], direct['event_fields']['trigger_reason']),
                             ('root', 'waiting_confirmation'))
            transcript.assert_not_called()
            self.service.notify_session_changed('child')
            self.step()
            transcript.assert_called_once()
            self.assertEqual(transcript.call_args.args[1], 'root')
        self.assertEqual(self.sent[-1]['session_id'], 'root')
        self.assertEqual(self.sent[-1]['trigger_reason'], 'waiting_confirmation')

    def test_natural_followup_is_opt_in_and_never_exports_the_transcript(self):
        self.row('s', status='completed')
        with patch('tatai.core.todo_sink.evaluator.read_transcript', return_value={'messages': [
            {'role': 'user', 'text': '本轮处理发布准备。'},
            {'role': 'assistant', 'text': '保密的原始正文。请你在主仓授权合回 MR 42。'},
        ]}) as transcript:
            self.service.reconcile_recent_sessions(now=self.now, flush=False)
            transcript.assert_called_once()
            self.assertFalse(self.service.store.list_pending_outbox())
            transcript.reset_mock()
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
        self.board.sessions['never']['privacy_excluded'] = True
        self.board.sessions['known']['privacy_excluded'] = True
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
        self.assertFalse(close['is_l4'])
        self.assertEqual(close['title'], 'Excluded session')
        self.assertEqual(close['source_url'], f'http://127.0.0.1:{paths.PORT}/')
        self.assertFalse({'topic_id', 'entity_anchors', 'mr_urls'} & close.keys())
        self.assertNotIn('private-title', json.dumps(close))
        self.assertEqual(self.service.store.list_pending_outbox(), [])

    def test_reconcile_dry_run_then_publish_recent_and_close_old(self):
        self.row('recent', needs_approval=True, updated_at=self.now - 13 * 86400)
        self.row('old', needs_approval=True, updated_at=self.now - 15 * 86400)
        self.row('watch')
        self.watches.return_value = [{'created_by_session_id': 'watch', 'status': 'active', 'created_at': self.now}]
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
            get_repo_integrator=lambda root: {'status': 'deploying', 'active_batch_id': 'c', 'meta': {'batches': history}},
            get_latest_integration_job=lambda sid: next((job for job in jobs if job['bound_session_id'] == sid), None),
            list_integration_jobs=lambda **kw: jobs,
        )
        self.board.worktree_store = store
        for sid in ('old', 'foreign', 'current', 'waiting', 'job'):
            self.row(sid)
            self.service.notify_session_changed(sid)
        self.step()
        self.assertEqual({event['session_id'] for event in self.sent}, {'old', 'foreign', 'waiting'})
        history.append(settled)
        self.assertEqual(find_superseded_blocked_sessions(store, repo, 'main', settled_batch_id='d'), ['old'])
        self.assertEqual(find_superseded_blocked_sessions(store, repo, 'other', settled_batch_id='d'), [])
        self.service.notify_deploy_batch_changed(repo, 'd', state='settled', target_branch='main',
                                                 source_session_ids=['current'])
        self.step(1)
        self.assertEqual({event['session_id'] for event in self.sent if event['trigger_reason'] == 'superseded'},
                         {'old'})
        self.assertTrue(self.service.store.get_session_state('tower:mac:foreign')['pushed_active'])

    def decision(self, sid='s', natural=False):
        return evaluate_session_todo(self.board, sid, config=TodoSinkConfig(),
                                     allow_natural_followup=natural, now=self.now)

    def deployment_fixture(self, batches, *, active='b', status='deploying', jobs=None):
        repo = '/project/demo'
        store = Mock()
        store.data_dir = self.directory
        store.get_worktree.side_effect = lambda sid: {'session_id': sid, 'repo_root': repo}
        store.list_worktrees.return_value = []
        store.get_repo_integrator.return_value = dict(status=status, active_batch_id=active,
                                                      meta={'batches': batches})
        self._fixture_revision = getattr(self, '_fixture_revision', 0) + 1
        store.write_revision.side_effect = lambda: self._fixture_revision

        def read_snapshot():
            row = deepcopy(store.get_repo_integrator.return_value)
            row.update(repo_root=repo, session_id='integrator')
            for batch in row['meta']['batches']:
                batch.setdefault('run_session_id', None)
                batch.setdefault('launch_id', None)
            records = [{'session_id': sid, 'repo_root': repo, 'managed_by_tower': False, 'meta': {}}
                       for sid in self.board.sessions]
            return {'worktrees': records, 'repo_integrators': [row], 'repo_leases': []}

        store.read_snapshot.side_effect = read_snapshot
        store.get_latest_integration_job.return_value = jobs
        store.list_integration_jobs.return_value = [jobs] if jobs else []
        self.board.worktree_store = store
        return store

    def batch(self, state, **changes):
        result = dict(batch_id='b', state=state, target_branch='main', queued_at=self.now-100,
                      started_at=self.now-80, blocked_at=self.now-60, sources=[{'session_id': 's'}])
        result.update(changes)
        return result

    def test_bottom_layer_jobs_never_create_deployment_or_superseded(self):
        self.row('s')
        for state in ('queued', 'merging', 'blocked'):
            with self.subTest(state=state):
                store = self.deployment_fixture([], jobs=dict(state=state, blocked_at=self.now-50))
                self.assertEqual(self.decision()['kind'], 'noop')
                self.assertEqual(find_superseded_blocked_sessions(store, '/project/demo', 'main'), [])
                store.get_latest_integration_job.assert_not_called()
                store.list_integration_jobs.assert_not_called()

    def test_explicit_active_batches_and_actual_source_times(self):
        self.row('s')
        for state, trigger, stamp in [('queued', 'deploy_in_progress', self.now-80),
                                      ('started', 'deploy_in_progress', self.now-80),
                                      ('blocked', 'deploy_blocked', self.now-60)]:
            with self.subTest(state=state):
                self.deployment_fixture([self.batch(state)])
                result = self.decision()
                self.assertEqual(result['event_fields']['trigger_reason'], trigger)
                self.assertEqual(result['event_occurred_at'], stamp)

    def test_stale_implicit_terminal_and_troubleshoot_batches_do_not_create(self):
        self.row('s')
        cases = [(self.batch('queued'), 'other'), (self.batch('started'), 'other'),
                 (self.batch('started', kind='troubleshoot'), 'b'),
                 (self.batch('settled'), 'b'), (self.batch('dismissed'), 'b')]
        implicit = self.batch('started'); implicit['sources'][0]['implicit'] = True
        cases.append((implicit, 'b'))
        implicit_request = self.batch('blocked'); implicit_request['sources'][0]['request'] = {'source': 'implicit'}
        cases.append((implicit_request, 'b'))
        for batch, active in cases:
            with self.subTest(batch=batch):
                self.deployment_fixture([batch], active=active)
                self.assertEqual(self.decision()['kind'], 'noop')
        self.deployment_fixture([self.batch('blocked'), dict(batch_id='new', state='settled',
            target_branch='main', sources=[{'session_id': 'new'}], completed_at=self.now)])
        result = self.decision()
        self.assertEqual(result['kind'], 'noop')
        self.assertEqual(result['deploy_terminal'], 'superseded')
        self.deployment_fixture([self.batch('blocked', target_commit='abc')], status='idle')
        store = self.board.worktree_store
        self.assertEqual(self.decision()['event_fields']['trigger_reason'], 'deploy_blocked')
        self.assertEqual(self.decision()['event_fields']['trigger_reason'], 'deploy_blocked')
        store.read_snapshot.assert_called_once()
        store.get_repo_integrator.assert_not_called()
        store.list_repo_integrators.assert_not_called()
        store.get_repo_integrator.return_value['last_deployed_commit'] = 'abc'
        self._fixture_revision += 1
        self.assertEqual(self.decision()['kind'], 'noop')
        self.assertEqual(store.read_snapshot.call_count, 2)

    def test_human_checkpoints_only_and_pending_approval_timestamps(self):
        for kind in ('service_restart', 'company_channel', 'hop_limit_guard', None):
            self.row('s', team={'status': 'paused_checkpoint', 'checkpoint': {'kind': kind, 'created_at': self.now-30}})
            self.assertEqual(self.decision()['kind'], 'noop')
        for kind in ('design_confirm', 'stage_confirm', 'human_confirm', 'manual_confirm', 'user_confirm'):
            self.row('s', team={'status': 'paused_checkpoint', 'checkpoint': {'kind': kind, 'created_at': self.now-30}})
            self.assertEqual(self.decision()['event_occurred_at'], self.now-30)
            self.board.sessions['s']['team']['company_only'] = True
            self.assertEqual(self.decision()['kind'], 'noop')
        self.row('s')
        self.board.approvals = SimpleNamespace(pending=lambda sid: [dict(state='pending', created_at=self.now-20)])
        self.assertEqual(self.decision()['event_occurred_at'], self.now-20)
        self.board.approvals.pending = lambda sid: [dict(state='approved', created_at=self.now-20)]
        self.assertEqual(self.decision()['kind'], 'noop')

    def test_question_cache_two_second_ttl_and_real_timestamp(self):
        self.row('s')
        for age, expected in [(0, 'upsert'), (1.999, 'upsert'), (2, 'noop'), (10, 'noop'), (-1, 'noop')]:
            self.board.questions = SimpleNamespace(cache={'s': (100-age,
                {'pending': [{'created_at': self.now-40}]})})
            with patch('tatai.core.todo_sink.evaluator.time.monotonic', return_value=100):
                result = self.decision()
            self.assertEqual(result['kind'], expected)
            if expected == 'upsert':
                self.assertEqual(result['event_occurred_at'], self.now-40)

    def test_watch_activity_expiry_enabled_and_source_time(self):
        self.row('s')
        valid = dict(created_by_session_id='s', status='active', enabled=1,
                     created_at=self.now-50, last_run_at=self.now-10, expires_at=self.now+1)
        self.watches.return_value = [valid]
        self.assertEqual(self.decision()['event_occurred_at'], self.now-10)
        for changes in ({'status': 'completed'}, {'enabled': 0}, {'expires_at': self.now},
                        {'expires_at': self.now-1}):
            self.watches.return_value = [dict(valid, **changes)]
            self.assertEqual(self.decision()['kind'], 'noop')

    def test_missing_source_time_is_noop_not_reconcile_now(self):
        self.row('s', needs_input=True, updated_at=0)
        with patch('tatai.core.todo_sink.evaluator.read_transcript', return_value={'messages': []}):
            result = self.decision()
        self.assertEqual(result['kind'], 'noop')
        self.assertTrue(result['missing_occurred_at'])
        self.row('s', updated_at=0)
        self.watches.return_value = [dict(status='active', created_by_session_id='s')]
        self.assertEqual(self.decision()['kind'], 'noop')
        self.watches.return_value = []
        batch = self.batch('blocked')
        for field in ('blocked_at', 'queued_at', 'started_at'):
            batch.pop(field)
        self.deployment_fixture([batch])
        self.assertEqual(self.decision()['kind'], 'noop')

    def test_realtime_and_reconcile_preserve_each_upsert_source_time(self):
        self.row('s')
        cfg = self.service._load_config()
        cases = [('waiting_confirmation', 'action_now'), ('deploy_blocked', 'action_now'),
                 ('deploy_in_progress', 'watching'), ('async_watch', 'watching'), ('session_followup', 'action_now')]
        for index, (trigger, tier) in enumerate(cases):
            self.service = TodoSinkService(self.board, data_dir=self.directory / f'time-store-{index}',
                                           config_path=self.config, env={}, post_fn=self.post, checkpoint_post_fn=self.post_checkpoints)
            self.board.sessions.clear()
            sid = 'time-'+str(index); self.row(sid)
            source_time = self.now-100-index
            fields = dict(tier=tier, trigger_reason=trigger, title='Real event', summary='', project_name='demo')
            fields['next_action' if tier == 'action_now' else 'watch_condition'] = 'Handle real event'
            result = dict(session_id=sid, kind='upsert', is_l4=False, is_self_meta=False,
                          exclusion_reasons=(), event_occurred_at=source_time, event_fields=fields)
            with patch.object(self.service, '_decision', return_value=result):
                self.service.notify_session_changed(sid)
                self.step(index, flush=False)
                item = next(i for i in self.service.store.list_pending_outbox() if i['session_id']==sid)
                self.assertEqual(item['event']['occurred_at'], source_time)
                with patch('tatai.core.todo_sink.service.list_recent_unarchived_sessions', return_value=[{'session_id': sid}]):
                    self.service.reconcile_recent_sessions(now=self.now+500, flush=False)
            item = next(i for i in self.service.store.list_pending_outbox() if i['session_id']==sid)
            self.assertEqual(item['event']['occurred_at'], source_time)
            if tier == 'action_now':
                self.service.notify_user_replied(sid, occurred_at=self.now+600)
                self.step(600, flush=False)
                closed = next(i for i in self.service.store.list_pending_outbox() if i['session_id']==sid)
                self.assertEqual(closed['event']['occurred_at'], self.now+600)

    def test_single_reconcile_closes_noop_pushed_and_pending_old_todos(self):
        cfg = self.service._load_config()
        cases = [('deploy_blocked', 'deploy_settled'), ('deploy_in_progress', 'deploy_settled'),
                 ('async_watch', 'watch_completed'), ('waiting_confirmation', 'user_replied'),
                 ('session_followup', 'user_replied')]
        for pushed in (False, True):
            for index, (trigger, close_reason) in enumerate(cases):
                sid = f'old-{pushed}-{index}'; self.row(sid)
                tier = 'watching' if trigger in ('deploy_in_progress', 'async_watch') else 'action_now'
                fields = dict(tier=tier, trigger_reason=trigger, title='Old', summary='', project_name='demo')
                fields['next_action' if tier == 'action_now' else 'watch_condition'] = 'Old action'
                decision = dict(kind='upsert',session_id=sid,is_l4=False,is_self_meta=False,
                    exclusion_reasons=(),event_occurred_at=self.now-100,event_fields=fields)
                self.service._apply(decision,cfg,{},self.now,self.now)
                if pushed:
                    batch=self.service.store.claim_due_batch(now=self.now)
                    self.service.store.ack_batch_results(batch,{i['event_id']:'upserted' for i in batch})
        report=self.service.reconcile_recent_sessions(now=self.now+1,flush=False)
        self.assertEqual(report['close'],10)
        pending=self.service.store.list_pending_outbox()
        self.assertEqual(len(pending),10)
        for item in pending:
            self.assertEqual(item['event_type'],'close')
            self.assertEqual(item['event']['occurred_at'],self.now+1)
            self.assertEqual(item['trigger_reason'],cases[int(item['session_id'].split('-')[-1])][1])
        self.assertEqual(self.service.reconcile_recent_sessions(now=self.now+2,flush=False)['close'],0)

    def test_recent_valid_natural_todo_retained_but_new_activity_and_expiry_close(self):
        self.row('s',status='completed')
        transcript={'messages':[{'role':'assistant','text':'请合并 Codebase MR 42','timestamp':self.now-50}]}
        with patch('tatai.core.todo_sink.evaluator.read_transcript',return_value=transcript):
            self.service.notify_session_changed('s',reason='completed');self.step()
            self.assertEqual(self.sent[-1]['occurred_at'],self.now-50)
            self.assertEqual(self.service.reconcile_recent_sessions(now=self.now+1,flush=False)['close'],0)
            self.board.sessions['s']['prompt_at']=self.now+2
            self.assertEqual(self.service.reconcile_recent_sessions(now=self.now+3,flush=False)['close'],1)
        self.assertEqual(self.service.store.list_pending_outbox()[0]['trigger_reason'],'user_replied')

    def test_natural_source_timestamp_and_missing_all_sources(self):
        self.row('s', status='completed', updated_at=0)
        messages={'messages':[{'role':'assistant','text':'请合并 Codebase MR 42','timestamp':self.now-70}]}
        with patch('tatai.core.todo_sink.evaluator.read_transcript',return_value=messages):
            result=self.decision(natural=True)
            self.assertEqual(result['event_occurred_at'],self.now-70)
        messages['messages'][0].pop('timestamp')
        with patch('tatai.core.todo_sink.evaluator.read_transcript',return_value=messages):
            self.assertEqual(self.decision(natural=True)['kind'],'noop')

    def test_explicit_confirm_card_time_and_noop_terminal_override(self):
        self.row('s')
        self.board.followups['s']={'status':'running','confirmation_pending':{'created_at':self.now-25}}
        self.assertEqual(self.decision()['event_occurred_at'],self.now-25)
        self.board.followups.clear()
        cfg=self.service._load_config()
        source=dict(session_id='s',kind='upsert',is_l4=False,is_self_meta=False,exclusion_reasons=(),
                    event_occurred_at=self.now-30,event_fields=dict(tier='action_now',trigger_reason='deploy_blocked',
                    next_action='Handle release',title='Old',summary='',project_name='demo'))
        self.service._apply(source,cfg,{},self.now,self.now)
        noop=dict(session_id='s',kind='noop',is_l4=False,is_self_meta=False,exclusion_reasons=(),
                  deploy_terminal='superseded')
        with patch.object(self.service,'_decision',return_value=noop):
            report=self.service.reconcile_recent_sessions(now=self.now+1,flush=False)
        self.assertEqual(report['close'],1)
        self.assertEqual(self.service.store.list_pending_outbox()[0]['trigger_reason'],'superseded')

    def test_out_of_window_pending_natural_action_closes_even_if_still_concrete(self):
        self.row('s',status='completed',updated_at=self.now-15*86400)
        messages={'messages':[{'role':'assistant','text':'请合并 Codebase MR 42','timestamp':self.now-15*86400}]}
        with patch('tatai.core.todo_sink.evaluator.read_transcript',return_value=messages):
            self.service.notify_session_changed('s',reason='completed');self.step(flush=False)
            self.assertEqual(self.service.reconcile_recent_sessions(now=self.now+1,flush=False)['close'],1)
        self.assertEqual(self.service.store.list_pending_outbox()[0]['trigger_reason'],'user_replied')

    def test_out_of_window_active_pushed_and_pending_todos_preserved(self):
        triggers = [('waiting_confirmation', 'action_now'), ('async_watch', 'watching'),
                    ('deploy_blocked', 'action_now'), ('deploy_in_progress', 'watching')]
        decisions = {}
        cfg = self.service._load_config()
        for pushed in (False, True):
            for index, (trigger, tier) in enumerate(triggers):
                sid = f'active-{pushed}-{index}'
                self.row(sid, updated_at=self.now-15*86400)
                fields = dict(tier=tier, trigger_reason=trigger, title='Active', summary='', project_name='demo')
                fields['next_action' if tier == 'action_now' else 'watch_condition'] = 'Real activity'
                decisions[sid] = dict(kind='upsert', session_id=sid, is_l4=False, is_self_meta=False,
                    exclusion_reasons=(), event_occurred_at=self.now-100-index, event_fields=fields)
                self.service._apply(decisions[sid], cfg, {}, self.now, self.now)
                if pushed:
                    batch = [i for i in self.service.store.claim_due_batch(now=self.now) if i['session_id']==sid]
                    self.service.store.ack_batch_results(batch,{i['event_id']:'upserted' for i in batch})
        before = {i['session_id']:i['event'] for i in self.service.store.list_pending_outbox()}
        with patch.object(self.service, '_decision', side_effect=lambda sid,*a,**kw: decisions[sid]):
            for days in (14,1):
                self.assertEqual(self.service.reconcile_recent_sessions(days=days, now=self.now+1,flush=False)['close'],0)
            pending = {i['session_id']:i['event'] for i in self.service.store.list_pending_outbox()}
            self.assertEqual(pending,before)
            self.assertEqual(len(self.service.store.list_pushed_active()),4)
            sid='active-True-0'
            decisions[sid]=dict(kind='noop',session_id=sid,is_l4=False,is_self_meta=False,exclusion_reasons=())
            self.assertEqual(self.service.reconcile_recent_sessions(days=1,now=self.now+2,flush=True)['close'],1)
        self.assertEqual(self.service.store.get_session_state('tower:mac:'+sid)['pushed_active'],0)
        for other in decisions.keys()-{sid}:
            self.assertEqual(self.service.store.get_session_state('tower:mac:'+other)['pushed_active'],1)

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


class TodoSinkExitTests(unittest.TestCase):
    now = TodoSinkTest.now
    setUp = TodoSinkTest.setUp
    tearDown = TodoSinkTest.tearDown
    row = TodoSinkTest.row
    step = TodoSinkTest.step
    post = TodoSinkTest.post
    post_checkpoints = TodoSinkTest.post_checkpoints
    def transcript(self, text, *, stamp=None):
        return patch('tatai.core.todo_sink.evaluator.read_transcript', return_value={'messages': [
            {'role': 'user', 'text': '/Users/u/Downloads/1223_honor.txt 请处理日志', 'timestamp': self.now - 2},
            {'role': 'user', 'text': '完成修改并验证', 'timestamp': self.now - 1},
            {'role': 'assistant', 'text': text, 'timestamp': stamp or self.now},
        ]})

    def complete(self, text, *, sid='s', status='completed', flush=True, offset=0):
        self.row(sid, status=status, cwd='/project/Push_Android_L3', title='荣耀日志修复')
        with self.transcript(text, stamp=self.now + offset) as read:
            self.service.notify_session_changed(sid, reason=status)
            result = self.step(offset, flush=flush)
            read.assert_called_once()
        return result

    def test_exit_three_single_read_and_independent_keys(self):
        text = ('已启动实验 6120665。已创建 [MR !42](https://code.byted.org/g/r/merge_requests/42)，待合并。'
                '已提交灰度 [发布单 900123](https://settings.bytedance.net/deploy/900123)。'
                '已完成修复验证。请你在主仓授权合回 MR 42。')
        for status in ('completed', 'idle'):
            with self.subTest(status=status):
                sid = status
                self.complete(text, sid=sid, status=status, flush=False)
                items = [i for i in self.service.store.list_pending_outbox() if i['session_id'] == sid]
                # The three external objects are globally coalesced, while session and fact are separate.
                self.assertEqual({i['event_type'] for i in items}, {'upsert', 'fact'})
                self.assertIn(f'fact:tower:mac:{sid}', {i['store_key'] for i in items})
                self.assertIn(f'tower:mac:{sid}', {i['store_key'] for i in items})
                self.assertEqual(next(i for i in items if i['store_key'] == f'tower:mac:{sid}')['trigger_reason'],
                                 'session_followup')
                watches = [i['event'] for i in items if i['canonical_key'].startswith('tower_watch:')]
                self.assertEqual(len(watches), 3)
                self.assertEqual(next(e for e in watches if e['canonical_key'].endswith('mr:42'))['mr_urls'],
                                 ['https://code.byted.org/g/r/merge_requests/42'])
                self.assertEqual(next(e for e in watches if 'settings_deploy' in e['canonical_key'])['settings_deploy_urls'],
                                 ['https://settings.bytedance.net/deploy/900123'])

    def historical_messages(self, sid):
        text = ('已完成 PushSDK 3.9.49-rc.1.1-bugfix 升级并推送远端分支 rc/develop。' if sid == 'honor'
                else '已更新实验 6120665 并回读核验生效，目前未启动，待提审。')
        return {'messages': [dict(role='user', text='处理 1223_honor.txt', timestamp=self.now-1),
                             dict(role='assistant', text=text, timestamp=self.now)]}

    def seed_old_exclusion(self, sid):
        from tatai.core.todo_sink import schema
        cfg = self.service._load_config()
        common = dict(node=cfg.node, session_id=sid, ui_base_url=cfg.ui_base_url,
                      title='Old completed work', summary='Fixed', occurred_at=self.now-10)
        events = [schema.build_upsert_event(**common, event_seq=1, tier='action_now',
                                           trigger_reason='session_followup', next_action='Approve MR'),
                  schema.build_fact_event(**common, event_seq=2),
                  schema.build_upsert_event(**common, event_seq=3, tier='watching',
                      trigger_reason='external_watch', primary_anchor='libra:6120665',
                      entity_anchors=['libra:6120665'], watch_condition='Review tomorrow')]
        for event in events:
            self.service.store.enqueue_event(event, fingerprint='old', now=self.now-10)
        self.service.flush_once(now=self.now-10)
        for key in (f'tower:mac:{sid}', 'tower_watch:libra:6120665'):
            event = schema.build_sanitized_excluded_close_event(node='mac', session_id=sid,
                ui_base_url=cfg.ui_base_url, event_seq=4, canonical_key=key, is_l4=True)
            self.service.store.enqueue_event(event, now=self.now-9)
        batch = self.service.store.claim_due_batch(now=self.now-9)
        # Seed acknowledged old-policy history without using the new retry invalidation.
        self.service.store.ack_batch_results(batch, {i['event_id']: dict(
            canonical_key=i['canonical_key'], outcome='closed') for i in batch}, now=self.now-9)
        return cfg

    def test_real_l4_historical_backfill_is_restricted(self):
        from tatai.core.todo_sink.checkpoint import is_restricted_checkpoint_header
        for index, fields in enumerate((dict(is_l4=True), dict(security_level='L4'),
                                       dict(cwd='/project/Push_Android2'))):
            self.row(f'restricted-{index}', status='completed', **fields)
        with patch('tatai.core.todo_sink.evaluator.read_transcript') as read:
            first = self.service.reconcile_recent_sessions(now=self.now)
            second = self.service.reconcile_recent_sessions(now=self.now+1)
            read.assert_not_called()
        self.assertEqual((first['fact'], first['upsert']), (0, 0))
        self.assertFalse(self.sent)
        self.assertEqual(len(self.sent_checkpoints), 3)
        self.assertTrue(all(is_restricted_checkpoint_header(c) for c in self.sent_checkpoints))
        self.assertEqual(second['delivery']['accepted'], 0)

    def test_previously_pushed_session_becoming_l4_closes_safely(self):
        self.row('s', needs_input=True)
        with patch('tatai.core.todo_sink.evaluator.read_transcript', return_value={'messages': []}):
            self.service.notify_session_changed('s'); self.step()
        self.assertEqual(self.sent[-1]['event_type'], 'upsert')
        self.board.sessions['s']['is_l4'] = True
        with patch('tatai.core.todo_sink.evaluator.read_transcript') as read:
            self.service.notify_session_changed('s'); self.step(1)
            read.assert_not_called()
        close = self.sent[-1]
        self.assertEqual((close['event_type'], close['trigger_reason'], close['is_l4']),
                         ('close', 'l4_or_excluded', True))
        self.assertNotIn('recent_turns', close)

    def test_old_ack_exclusion_restores_exits_not_closed_main(self):
        self.row('draft', status='completed', cwd='/project/Push_Android_L3')
        self.seed_old_exclusion('draft')
        self.assertEqual(self.service.store.get_fact_state('mac', 'draft')['last_event_type'], 'close')
        self.assertEqual(self.service.store.get_session_state('tower_watch:libra:6120665')['last_event_type'], 'close')
        with self.transcript('已更新实验 6120665 并保存，未启动待提审。已完成修复验证。'):
            first = self.service.reconcile_recent_sessions(now=self.now)
            second = self.service.reconcile_recent_sessions(now=self.now+1)
        self.assertEqual((first['upsert'], first['fact'], second['duplicate']), (1, 1, 2))
        state = self.service.store.get_session_state('tower:mac:draft')
        self.assertEqual((state['last_event_type'], state['last_trigger_reason']), ('close', 'l4_or_excluded'))
        for key in ('tower_watch:libra:6120665', 'fact:tower:mac:draft'):
            self.assertGreater(self.service.store.get_session_state(key)['last_event_seq'], 4)
        for reason in ('user_replied', 'watch_completed', 'session_archived'):
            self.service._submit('close', 'draft', self.now+2, reason=reason); self.step(2)
        self.assertEqual(len(self.service.store.list_pushed_active()), 1)

    def test_obsolete_close_discard_and_deleted_fail_closed(self):
        from tatai.core.todo_sink import schema
        self.row('restored', status='completed', cwd='/project/Push_Android_L3')
        cfg = self.service._load_config()
        def queue_close(sid):
            event = schema.build_sanitized_excluded_close_event(node='mac', session_id=sid,
                        event_seq=self.service.store.next_event_seq(self.now), ui_base_url=cfg.ui_base_url, is_l4=True)
            self.service.store.enqueue_event(event, now=self.now)
            return event
        stale = queue_close('restored')
        self.assertFalse(self.service.store.drop_outbox_item(stale['canonical_key'], 'wrong-id'))
        self.service.flush_once(now=self.now)
        self.assertFalse(self.sent)
        self.assertFalse(self.service.store.list_pending_outbox())
        queue_close('restored')
        with self.transcript('已更新实验 6120665 并保存，未启动待提审。已完成修复验证。'):
            result = self.service.reconcile_recent_sessions(now=self.now+1)
        self.assertEqual(result['dropped'], 1)
        self.assertFalse(any(e['event_type']=='close' for e in self.sent))
        queue_close('deleted')
        self.service.flush_once(now=self.now+2)
        self.assertEqual((self.sent[-1]['session_id'], self.sent[-1]['trigger_reason']), ('deleted', 'l4_or_excluded'))

    def test_historical_backfill_duplicate_and_closed_main_preserved(self):
        for sid in ('honor', 'draft', 'old'):
            self.row(sid, status='completed', cwd='/project/Push_Android_L3',
                     updated_at=self.now - 20*86400 if sid == 'old' else self.now)
        cfg = self.service._load_config(); pending = {}
        main = dict(kind='upsert', session_id='draft', is_l4=False, is_self_meta=False,
                    event_occurred_at=self.now, event_fields=dict(title='Approve', project_name='demo',
                    tier='action_now', trigger_reason='session_followup', next_action='Approve MR'))
        self.service._apply(main, cfg, pending, self.now, self.now)
        self.service.flush_once(now=self.now)
        self.service.notify_user_replied('draft'); self.step(1)
        with patch('tatai.core.todo_sink.evaluator.read_transcript',
                   side_effect=lambda board, sid, **kw: self.historical_messages(sid)) as read:
            first = self.service.reconcile_recent_sessions(now=self.now+2)
            self.assertEqual({call.args[1] for call in read.call_args_list}, {'draft', 'honor'})
            second = self.service.reconcile_recent_sessions(now=self.now+3)
        self.assertEqual((first['upsert'], first['fact']), (1, 2))
        self.assertEqual(second['duplicate'], 3)
        self.assertEqual(second['delivery']['accepted'], 0)
        self.assertEqual(self.service.store.get_session_state('tower:mac:draft')['last_event_type'], 'close')
        self.assertEqual(self.service.store.get_session_state('tower:mac:draft')['last_trigger_reason'], 'user_replied')
        self.assertFalse(any(e['session_id']=='old' for e in self.sent))
        for sid in ('honor', 'draft'):
            self.board.sessions[sid]['privacy_excluded'] = True
        with patch('tatai.core.todo_sink.evaluator.read_transcript') as read:
            self.service.reconcile_recent_sessions(now=self.now+4); read.assert_not_called()
        self.assertFalse(self.service.store.list_pushed_active())
        self.assertFalse(self.service.store.list_pushed_fact_session_ids())

    def test_reconcile_unsafe_and_archived_skip_natural_reads(self):
        cases = [dict(privacy_excluded=True), dict(cwd='/project/PersonalAI'),
                 dict(topic_key='agent-loop-meta'), dict(cwd='/project/demo')]
        for index, fields in enumerate(cases):
            self.row(f'unsafe-{index}', status='completed', **fields)
        config = json.loads(self.config.read_text())
        config['excluded_session_ids'] = ['unsafe-3']
        self.config.write_text(json.dumps(config))
        self.row('archived', status='completed')
        self.board.archived_sessions['archived'] = self.now
        with patch('tatai.core.todo_sink.evaluator.read_transcript') as read, \
             patch('tatai.core.todo_sink.evaluator.goal_ledger.get_session_ledger') as ledger:
            result = self.service.reconcile_recent_sessions(now=self.now)
            read.assert_not_called(); ledger.assert_not_called()
        self.assertEqual(result['fact'], 0)
        self.assertFalse(self.sent)

    def test_startup_background_once_and_nonblocking_stop_delay(self):
        entered, release, flushed = threading.Event(), threading.Event(), threading.Event()
        service = TodoSinkService(self.board, data_dir=self.directory, config_path=self.config, env={},
                                  startup_reconcile_delay=0, post_fn=self.post, checkpoint_post_fn=self.post_checkpoints)
        self.addCleanup(service.stop)
        self.addCleanup(release.set)
        def reconcile(**kwargs):
            entered.set(); release.wait(2)
            return {'delivery': {'pending': 0}}
        with patch.object(service, 'reconcile_recent_sessions', side_effect=reconcile) as reconcile_mock, \
             patch.object(service, 'flush_once', side_effect=lambda: (flushed.set() or {'pending': 0})):
            import time
            before = time.monotonic(); service.start()
            self.assertLess(time.monotonic()-before, .5)
            self.assertTrue(entered.wait(2))
            release.set(); service._wake.set()
            self.assertTrue(flushed.wait(2))
            service.stop()
            reconcile_mock.assert_called_once_with(days=14, flush=True)
        delayed = TodoSinkService(self.board, data_dir=self.directory, config_path=self.config, env={},
                                  startup_reconcile_delay=60, post_fn=self.post, checkpoint_post_fn=self.post_checkpoints)
        with patch.object(delayed, 'reconcile_recent_sessions') as reconcile_mock:
            before = time.monotonic(); delayed.start(); delayed.stop()
            self.assertLess(time.monotonic()-before, .5)
            reconcile_mock.assert_not_called()
            self.assertIsNone(delayed._startup_reconcile_at)

    def test_draft_action_now_and_fact(self):
        self.complete('已经给新实验 `6120665` 加上了「抖音版本 `>= 41.0.0`」的过滤条件并回读核验生效，目前仍保持未启动/待提审状态（未切线上流量）。均未启动或提交审批。')
        watches = [e for e in self.sent if e['trigger_reason'] == 'external_watch']
        self.assertEqual(len(watches), 1)
        event = watches[0]
        self.assertEqual((event['canonical_key'], event['tier'], event['title'], event['next_action']),
                         ('tower_watch:libra:6120665', 'action_now', '实验 6120665 待提审启动',
                          '前往 Libra 核对配置并提审启动实验 6120665'))
        self.assertNotIn('watch_condition', event)
        self.assertEqual(len([e for e in self.sent if e['trigger_reason'] == 'session_completed_fact']), 1)

    def test_draft_lifecycle_upgrade_and_exclusion(self):
        self.complete('已将实验 6120665 受众配置更新并保存，当前待提审。')
        self.assertEqual(self.sent[0]['tier'], 'action_now')
        for reason in ('user_replied', 'watch_completed', 'session_archived'):
            self.service._submit('close', 's', self.now + 1, reason=reason)
            self.step(1)
        self.service.reconcile_recent_sessions(now=self.now + 2)
        self.assertEqual(self.service.store.list_pushed_active()[0]['last_tier'], 'action_now')
        self.assertFalse(any(e['event_type'] == 'close' and e['canonical_key'].startswith('tower_watch:') for e in self.sent))
        self.complete('已启动实验 6120665，建议观察 7 天留存。', offset=3)
        latest = next(e for e in reversed(self.sent) if e['canonical_key'] == 'tower_watch:libra:6120665')
        self.assertEqual(latest['tier'], 'watching')
        self.assertTrue(latest['watch_condition'])
        self.assertNotIn('next_action', latest)
        self.board.sessions['s']['privacy_excluded'] = True
        self.service.notify_session_changed('s', reason='updated'); self.step(4)
        self.assertFalse(self.service.store.list_pushed_active())
        self.assertEqual(self.sent[-1]['trigger_reason'], 'l4_or_excluded')

    def test_draft_excluded_before_send_is_dropped(self):
        self.complete('已将实验 6120665 更新并保存，当前待提审。', flush=False)
        self.assertTrue(any(i['event'].get('tier') == 'action_now' for i in self.service.store.list_pending_outbox()))
        self.board.sessions['s']['privacy_excluded'] = True
        with self.transcript('must not read') as read:
            self.service.notify_session_changed('s', reason='updated'); self.step(1)
            read.assert_not_called()
        self.assertFalse(self.sent)
        self.assertFalse(self.service.store.list_pending_outbox())

    def test_fact_artifacts_restart_dedup_and_new_progress(self):
        text = '已完成 PushSDK 3.9.49-rc.1.1-bugfix 升级并推送远端分支 rc/develop（尚未创建 MR）。'
        self.complete(text)
        self.assertFalse(any(e['trigger_reason'] == 'external_watch' for e in self.sent))
        fact = self.sent[-1]
        self.assertEqual((fact['event_type'], fact['trigger_reason']), ('fact', 'session_completed_fact'))
        self.assertTrue({'1223_honor.txt', '3.9.49-rc.1.1-bugfix'} <= set(fact['artifacts']))
        self.assertNotIn('/Users/', json.dumps(fact))
        self.assertNotIn(self.token, json.dumps(fact))
        self.assertEqual(self.service.store.get_fact_state('mac', 's')['pushed_active'], 0)
        self.assertFalse(self.service.store.list_pushed_active())
        self.complete(text, offset=1)
        self.assertEqual(len(self.sent), 1)
        self.service = TodoSinkService(self.board, data_dir=self.directory, config_path=self.config, env={}, post_fn=self.post, checkpoint_post_fn=self.post_checkpoints)
        self.complete(text, offset=2)
        self.assertEqual(len(self.sent), 1)
        self.complete('已完成 PushSDK 3.9.50 升级并验证。', offset=3)
        self.assertEqual(len(self.sent), 2)

    def test_ordinary_closes_and_reconcile_preserve_watches(self):
        self.complete('已启动实验 6120665。')
        for reason in ('user_replied', 'watch_completed', 'session_archived', 'user_abandoned'):
            self.service._submit('close', 's', self.now, reason=reason)
            self.step(1)
        self.service.reconcile_recent_sessions(now=self.now + 2)
        self.assertEqual(len(self.service.store.list_pushed_active()), 1)
        self.assertFalse(any(e['event_type'] == 'close' and e['canonical_key'].startswith('tower_watch:') for e in self.sent))

    def test_excluded_unsent_drop_and_pushed_fanout_dedup(self):
        self.complete('已启动实验 6120665。已完成修复验证。', flush=False)
        self.board.sessions['s']['privacy_excluded'] = True
        with self.transcript('must not read') as read:
            self.service.notify_session_changed('s', reason='updated')
            self.step(1)
            read.assert_not_called()
        self.assertFalse(self.sent)
        self.assertFalse(self.service.store.list_pending_outbox())
        self.complete('已启动实验 6120665。已创建 MR https://code.byted.org/g/r/merge_requests/42。已完成修复验证。', sid='p')
        self.board.sessions['p']['privacy_excluded'] = True
        self.service.notify_session_changed('p', reason='updated')
        self.step(2, flush=False)
        before = len(self.service.store.list_pending_outbox())
        self.service.notify_session_changed('p', reason='updated')
        result = self.step(3, flush=False)
        self.assertEqual(result['duplicate'], 1)
        self.assertEqual(len(self.service.store.list_pending_outbox()), before)
        self.service.flush_once(now=self.now + 3)
        closes = [e for e in self.sent if e['event_type'] == 'close']
        self.assertEqual(len(closes), 3)
        for event in closes:
            self.assertEqual(event['trigger_reason'], 'l4_or_excluded')
            self.assertFalse(set(event) & {'entity_anchors', 'mr_urls', 'settings_deploy_urls', 'topic_id', 'artifacts'})
        count = len(self.sent)
        self.service.notify_session_changed('p', reason='updated'); self.step(4)
        self.assertEqual(len(self.sent), count)

    def test_metadata_exclusion_never_reads_transcript_or_ledger(self):
        cases = [dict(privacy_excluded=True), dict(cwd='/project/PersonalAI'),
                 dict(topic_key='agent-loop-meta'), dict(cwd='/project/demo')]
        config = json.loads(self.config.read_text())
        config['excluded_session_ids'] = ['unsafe-3']
        self.config.write_text(json.dumps(config))
        for index, fields in enumerate(cases):
            sid = f'unsafe-{index}'
            self.row(sid, status='completed', **fields)
            with patch('tatai.core.todo_sink.evaluator.read_transcript') as read, \
                 patch('tatai.core.todo_sink.evaluator.goal_ledger.get_session_ledger') as ledger, \
                 patch('tatai.core.todo_sink.evaluator.goal_ledger.list_public_ledger_summaries') as summaries:
                self.service.notify_session_changed(sid, reason='completed'); self.step()
                read.assert_not_called(); ledger.assert_not_called(); summaries.assert_not_called()
        self.assertFalse(self.sent)

    def test_fact_only_realtime_cleanup_and_private_blacklist(self):
        self.complete('已完成日志定位并验证。')
        config = json.loads(self.config.read_text())
        config['excluded_session_ids'] = ['s']
        self.config.write_text(json.dumps(config))
        with self.transcript('private content') as read, \
             patch('tatai.core.todo_sink.evaluator.goal_ledger.get_session_ledger') as ledger:
            self.service.notify_session_changed('s', reason='updated'); self.step(1)
            read.assert_not_called(); ledger.assert_not_called()
        self.assertEqual(self.sent[-1]['trigger_reason'], 'l4_or_excluded')
        self.assertFalse(self.service.store.has_pushed_fact('mac', 's'))
        count = len(self.sent)
        self.service.notify_session_changed('s', reason='updated'); self.step(2)
        self.assertEqual(len(self.sent), count)

    def test_fact_only_historical_cleanup_outside_window(self):
        self.complete('已完成日志定位与修复验证。')
        self.board.sessions['s'].update(privacy_excluded=True, updated_at=self.now - 20 * 86400)
        self.service.reconcile_recent_sessions(now=self.now + 20 * 86400)
        self.assertEqual(self.sent[-1]['trigger_reason'], 'l4_or_excluded')
        self.assertFalse(self.service.store.has_pushed_fact('mac', 's'))
        count = len(self.sent)
        self.service.reconcile_recent_sessions(now=self.now + 21 * 86400)
        self.assertEqual(len(self.sent), count)

    def test_bridge_workspace_and_feishu_merge_rules(self):
        natural_text = (
            '已启动实验 6120665。已创建 [MR !42](https://code.byted.org/g/r/merge_requests/42)，待合并。'
            '已完成修复验证。请你在主仓授权合回 MR 42。'
        )
        bridge_cases = [
            ('bridge-ws', dict(cwd='/code/PersonalAI/tower_agent_workspace/chat-1',
                               project_root='/code/PersonalAI', status='completed')),
            ('bridge-group', dict(source_kind='feishu_group', status='completed')),
            ('bridge-dm', dict(source_kind='feishu_dm', status='completed')),
        ]
        for sid, fields in bridge_cases:
            with self.subTest(natural=sid):
                self.row(sid, title='桥接任务修复', **fields)
                with self.transcript(natural_text) as read:
                    self.service.notify_session_changed(sid, reason='completed')
                    self.step()
                    read.assert_called_once()
                events = [e for e in self.sent if e['session_id'] == sid]
                self.assertFalse(any(e['event_type'] == 'upsert' and e['canonical_key'] == f'tower:mac:{sid}'
                                     for e in events))
                self.assertTrue(any(e['trigger_reason'] == 'session_completed_fact' for e in events))
                self.assertEqual({e['canonical_key'] for e in events if e['trigger_reason'] == 'external_watch'},
                                 {'tower_watch:libra:6120665', 'tower_watch:mr:42'})

        progress_text = '正在排查知微单 agt_0123456789abcdef 回调链路，已定位异常分支等待确认。'
        self.row('bridge-wait', cwd='/code/PersonalAI/tower_agent_workspace/chat-2',
                 project_root='/code/PersonalAI', needs_input=True, title='桥接待确认')
        with self.transcript(progress_text) as read:
            self.service.notify_session_changed('bridge-wait', reason='waiting_confirmation')
            self.step(1)
            read.assert_called_once()
        wait_events = [e for e in self.sent if e['session_id'] == 'bridge-wait']
        self.assertEqual(next(e for e in wait_events
                              if e['event_type'] == 'upsert' and e['canonical_key'] == 'tower:mac:bridge-wait')['trigger_reason'],
                         'waiting_confirmation')
        self.assertEqual(next(e for e in wait_events if e['event_type'] == 'fact')['trigger_reason'],
                         'session_progress_fact')

        for sid, state, expected_trigger in (
            ('bridge-blocked', 'blocked', 'deploy_blocked'),
            ('bridge-deploying', 'started', 'deploy_in_progress'),
        ):
            with self.subTest(deploy=sid):
                self.row(sid, source_kind='feishu_group', title='桥接发布任务')
                batch = TodoSinkTest.batch(self, state, sources=[{'session_id': sid}])
                TodoSinkTest.deployment_fixture(self, [batch])
                with self.transcript(progress_text) as read:
                    self.service.notify_session_changed(sid, reason='updated')
                    self.step(2)
                    read.assert_called_once()
                deploy_events = [e for e in self.sent if e['session_id'] == sid]
                self.assertEqual(next(e for e in deploy_events
                                      if e['event_type'] == 'upsert' and e['canonical_key'] == f'tower:mac:{sid}')['trigger_reason'],
                                 expected_trigger)
                self.assertEqual(next(e for e in deploy_events if e['event_type'] == 'fact')['trigger_reason'],
                                 'session_progress_fact')

    def test_live_fact_lifecycle_uggt_and_single_read(self):
        (self.directory / 'remote-settings.json').write_text(json.dumps({
            'enabled': True, 'relay_url': 'https://jofun.net/tower', 'custom_slug': 'xuefanggang',
        }))
        sid = '11111111-2222-3333-4444-555555555555'
        expected_url = f'https://jofun.net/tower/xuefanggang/tasks/{sid}'
        uggt_id = 'agt_0123456789abcdef'
        self.row(sid, status='running', cwd='/project/Push_Android_L3', title='知微通知链路排查')
        self.row('empty-shell', status='running', cwd='/project/demo', title='Example')

        running_msg = {'messages': [
            {'role': 'user', 'text': '排查通知到达问题', 'timestamp': self.now - 2},
            {'role': 'assistant', 'text': f'正在排查通知到达链路，已提交知微任务 {uggt_id} 并抓取关键日志。',
             'timestamp': self.now},
        ]}
        with patch('tatai.core.todo_sink.evaluator.read_transcript', return_value=running_msg) as read:
            self.service.notify_session_changed(sid, reason='updated')
            self.step(0)
            read.assert_called_once()
        self.assertFalse(any(e['event_type'] == 'upsert' and e['canonical_key'] == f'tower:mac:{sid}'
                             for e in self.sent))
        fact1 = next(e for e in self.sent if e['session_id'] == sid and e['event_type'] == 'fact')
        self.assertEqual((fact1['trigger_reason'], fact1['session_status'], fact1['source_url']),
                         ('session_progress_fact', 'running', expected_url))
        self.assertEqual(fact1['uggt_urls'], [f'http://uggt.bytedance.net/workbench?task={uggt_id}'])
        self.assertIn(f'uggt:{uggt_id}', fact1['entity_anchors'])

        # Waiting confirmation without confirmation_at must still read transcript only once.
        self.board.sessions[sid]['needs_input'] = True
        waiting_msg = {'messages': [
            {'role': 'user', 'text': '继续核对知微结论', 'timestamp': self.now + 1},
            {'role': 'assistant',
             'text': f'已核对知微报告 https://uggt.bytedance.net/workbench?task={uggt_id} ，已定位根因等待确认方案。',
             'timestamp': self.now + 2},
        ]}
        with patch('tatai.core.todo_sink.evaluator.read_transcript', return_value=waiting_msg) as read:
            self.service.notify_session_changed(sid, reason='waiting_confirmation')
            self.step(2)
            read.assert_called_once()
        main_wait = next(e for e in self.sent if e['event_type'] == 'upsert' and e['canonical_key'] == f'tower:mac:{sid}')
        self.assertEqual((main_wait['trigger_reason'], main_wait['session_status'], main_wait['source_url']),
                         ('waiting_confirmation', 'waiting_confirmation', expected_url))
        fact2 = [e for e in self.sent if e['session_id'] == sid and e['event_type'] == 'fact'][-1]
        self.assertEqual((fact2['trigger_reason'], fact2['session_status'], fact2['source_url']),
                         ('session_progress_fact', 'waiting_confirmation', expected_url))
        self.assertEqual(fact2['uggt_urls'], [f'https://uggt.bytedance.net/workbench?task={uggt_id}'])
        self.assertGreater(fact2['event_seq'], fact1['event_seq'])

        # Completion smoothly overwrites the same fact canonical_key.
        self.board.sessions[sid].update(needs_input=False, status='completed')
        done_msg = {'messages': [
            {'role': 'user', 'text': '执行修复', 'timestamp': self.now + 3},
            {'role': 'assistant',
             'text': f'已完成通知链路修复并验证通过，知微报告 https://uggt.bytedance.net/workbench?task={uggt_id} 已归档。',
             'timestamp': self.now + 4},
        ]}
        with patch('tatai.core.todo_sink.evaluator.read_transcript', return_value=done_msg) as read:
            self.service.notify_session_changed(sid, reason='completed')
            self.step(4)
            read.assert_called_once()
        fact3 = [e for e in self.sent if e['session_id'] == sid and e['event_type'] == 'fact'][-1]
        self.assertEqual((fact3['trigger_reason'], fact3['session_status'], fact3['source_url']),
                         ('session_completed_fact', 'completed', expected_url))
        self.assertEqual(fact3['canonical_key'], fact1['canonical_key'])
        self.assertGreater(fact3['event_seq'], fact2['event_seq'])

        # Empty shell never emits progress_fact; second reconcile is fully duplicate.
        def messages_for(board, target_sid, **kwargs):
            return done_msg if target_sid == sid else {'messages': []}
        with patch('tatai.core.todo_sink.evaluator.read_transcript', side_effect=messages_for):
            first_rec = self.service.reconcile_recent_sessions(now=self.now + 5)
            second_rec = self.service.reconcile_recent_sessions(now=self.now + 6)
        self.assertFalse(any(e['session_id'] == 'empty-shell' for e in self.sent))
        self.assertGreaterEqual(first_rec['duplicate'], 1)
        self.assertEqual(second_rec['delivery']['batches'], 0)
        self.assertEqual(second_rec['fact'], 0)

    def test_scheme_a_remote_url_and_reconcile_backfill_for_bridge_sessions(self):
        (self.directory / 'remote-settings.json').write_text(json.dumps({
            'enabled': True, 'relay_url': 'https://jofun.net/tower', 'custom_slug': 'xuefanggang',
        }))
        ws_sid = 'aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee'
        fg_sid = 'feishu-bridge-1'
        self.row(ws_sid, status='completed', cwd='/code/PersonalAI/tower_agent_workspace/chat-9',
                 project_root='/code/PersonalAI', title='代理工作区知微排查')
        self.row(fg_sid, status='completed', source_kind='feishu_group', title='飞书群MR推进')
        self.seed_old_exclusion(ws_sid)
        self.seed_old_exclusion(fg_sid)
        self.sent.clear()

        def messages_for(board, sid, **kwargs):
            if sid == ws_sid:
                text = '已完成知微分析 agt_abcdef0123456789 并更新实验 6120665 待提审。'
            else:
                text = '已创建 MR https://code.byted.org/g/r/merge_requests/42 并完成回归验证。'
            return {'messages': [
                {'role': 'user', 'text': '处理任务', 'timestamp': self.now - 1},
                {'role': 'assistant', 'text': text, 'timestamp': self.now},
            ]}

        with patch('tatai.core.todo_sink.evaluator.read_transcript', side_effect=messages_for):
            first = self.service.reconcile_recent_sessions(now=self.now)
            second = self.service.reconcile_recent_sessions(now=self.now + 1)

        self.assertEqual((first['fact'], first['upsert']), (2, 2))
        self.assertEqual(second['duplicate'], 4)
        self.assertEqual(second['delivery']['batches'], 0)
        ws_fact = next(e for e in self.sent if e['session_id'] == ws_sid and e['event_type'] == 'fact')
        fg_fact = next(e for e in self.sent if e['session_id'] == fg_sid and e['event_type'] == 'fact')
        self.assertEqual(ws_fact['source_url'], f'https://jofun.net/tower/xuefanggang/tasks/{ws_sid}')
        self.assertEqual(ws_fact['uggt_urls'], ['http://uggt.bytedance.net/workbench?task=agt_abcdef0123456789'])
        self.assertEqual(fg_fact['source_url'], f'https://jofun.net/tower/xuefanggang/?task={fg_sid}')
        self.assertEqual(fg_fact['mr_urls'], ['https://code.byted.org/g/r/merge_requests/42'])
        for sid in (ws_sid, fg_sid):
            state = self.service.store.get_session_state(f'tower:mac:{sid}')
            self.assertEqual((state['last_event_type'], state['last_trigger_reason']), ('close', 'l4_or_excluded'))
