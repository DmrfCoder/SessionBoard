"""Isolated handoff contract, safety, persistence and lifecycle regressions."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import hashlib
import io
import json
from pathlib import Path
import subprocess
import sys
import time
import unittest
from urllib import error
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

from tatai.core.todo_sink import checkpoint as cp, client, config, filters
from tatai.core.todo_sink.evaluator import evaluate_session_todo, _checkpoint_runtime_state
from tatai.core.todo_sink.store import TodoSinkStore
from tatai.storage.db import open_db
from tatai.storage.conn_pool import close_pooled_connections
from tatai.storage.wal_keeper import close_wal_keeper
import test_todo_sink_unit as unit
import test_todo_sink_evaluator_service as service_tests


def snapshot(sid='s', version=1, **fields):
    return cp.build_checkpoint(node='mac', session_id=sid, checkpoint_version=version,
                               updated_at=2_000_000, **fields)


def independent_digest(item):
    return hashlib.sha256(json.dumps({k: v for k, v in item.items()
        if k not in ('integrity_sha256', 'integrity_ok')}, ensure_ascii=False, sort_keys=True,
        separators=(',', ':'), allow_nan=False).encode('utf-8')).hexdigest()


class CheckpointContractTests(unit.IsolatedCase):
    def test_real_l4_explicit_labels_and_text_matrix(self):
        for ctx in ({'is_l4': True}, {'security_level': 'L4'}, {'archive_level': 'l4'},
                    {'sec_label_name': 'L4-secret'}, {'classification': 'L4'}):
            with self.subTest(ctx=ctx):
                decision = filters.evaluate_exclusion(ctx)
                self.assertTrue(decision.excluded)
                self.assertTrue(decision.is_l4)
        positives = ['Push_Android', 'Push_Android2', 'Push_Android3', 'Push_Android3_fix',
                     'growth_client/Push_Android', '/cdProjects/L4', '/cdProjects/L4/app',
                     r'C:\cdProjects\L4\app', 'CoreApp_L4', 'SecretRepo_L4_2']
        negatives = ['Push_Android_L3', 'Push_Android_L3_2', '/cdProjects/L40/app',
                     'is_l4', 'allow_l4', 'include_l4', 'restricted_l4', 'test_l4',
                     'test_l4_filter', 'tower_l4_personalai', 'foo_is_l4',
                     '飞书 L4 治理讨论：按 is_l4 和 allow_l4 控制同步',
                     'known_l4 blocked_l4 explicit_l4 has_l4 no_l4 non_l4 mock_l4 fake_l4',
                     'check_l4 check_local_l4 record_known_l4 extra_local_l4 guard_l4 filter_l4',
                     'detect_l4 exclude_l4 verify_l4 assert_l4']
        for text in positives + negatives:
            with self.subTest(text=text):
                expected = text in positives
                self.assertEqual(bool(filters.detect_l4_in_text(text)), expected)
                for field in ('cwd', 'repo_name', 'project_name', 'title', 'git_branch'):
                    self.assertEqual(filters.evaluate_exclusion({field: text}).is_l4, expected)
                self.assertEqual(filters.evaluate_exclusion({}, extra_texts=(text,)).is_l4, expected)

    def test_privacy_blacklist_and_self_meta_preserved(self):
        decision = filters.evaluate_exclusion({'session_id': 's'}, blacklist={'excluded_session_ids': ['s']})
        self.assertTrue(decision.excluded)
        self.assertTrue(decision.privacy_blocked)
        self.assertFalse(decision.is_l4)
        self.assertTrue(filters.evaluate_exclusion({'privacy_excluded': True}).privacy_blocked)
        self.assertTrue(filters.evaluate_exclusion({'cwd': '/work/PersonalAI'}).is_self_meta)
        self.assertTrue(filters.evaluate_exclusion({'topic_key': 'agent-loop-private'}).excluded)
        self.assertFalse(filters.evaluate_exclusion({'cwd': '/work/PersonalAI/tower_agent_workspace/s'}).excluded)

    def test_endpoint_derivation_and_explicit_config(self):
        for endpoint, expected in (
            ('http://localhost:123/tower/api/focus/tower/events', 'http://localhost:123/tower/api/focus/tower/checkpoints'),
            ('https://example.test/custom/events', 'https://example.test/custom/checkpoints'),
            ('https://example.test/other', 'https://example.test/api/focus/tower/checkpoints')):
            self.assertEqual(config.derive_checkpoints_url(endpoint), expected)
        token = self.private('token', 'mock-token')
        for index, value in enumerate(('', 'https://example.test/checkpoints', 'bad-url',
                                       'https://example.test/c#fragment', 'https://user:pass@example.test/c')):
            path = self.private(f'config-{index}.json', json.dumps(dict(enabled=True, node='mac',
                endpoint='http://localhost:123/api/focus/tower/events', token_path=str(token), checkpoints_url=value)))
            result = config.load_sink_config(path, env={}, data_dir=self.data)
            if index < 2:
                self.assertTrue(result.enabled)
                self.assertEqual(result.checkpoints_url, value or 'http://localhost:123/api/focus/tower/checkpoints')
            else:
                self.assertFalse(result.enabled)
                self.assertEqual(result.disabled_reason, 'invalid_checkpoints_url')

    def test_contract_integrity_clipping_and_tampering(self):
        item = snapshot(title='标题'*400, rolling_summary='摘要'*1000,
                        dirty_files=[f'path-{n}-'+'x'*600 for n in range(150)],
                        recent_turns=[dict(role='assistant', text='内容'*1000) for _ in range(15)],
                        raw_meta={f'key{n}': 'value'*500 for n in range(30)})
        self.assertEqual(len(item), 25)
        self.assertEqual(set(item), set('node session_id checkpoint_version updated_at turn_settled_at quiescent has_pending_local_ops is_l4 privacy_blocked integrity_ok title project_name topic_id repo_name git_branch git_head diff_stat rolling_summary source_url dirty_files recent_turns entity_anchors external_receipts raw_meta integrity_sha256'.split()))
        self.assertRegex(item['integrity_sha256'], r'^[0-9a-f]{64}$')
        self.assertEqual(item['integrity_sha256'], independent_digest(item))
        self.assertEqual(cp.validate_checkpoint(item), item)
        self.assertLessEqual(len(client.encode_json(item)), cp.MAX_SINGLE_CHECKPOINT_BYTES)
        self.assertLessEqual(len(item['title']), 240)
        self.assertLessEqual(len(item['dirty_files']), 100)
        self.assertLessEqual(len(item['recent_turns']), 10)
        self.assertTrue(all(len(t['text']) <= 800 for t in item['recent_turns']))
        self.assertFalse(cp.verify_checkpoint_integrity(dict(item, title='tampered')))
        for mutation in (dict(item, updated_at=True), dict(item, checkpoint_version=0),
                         dict(item, node='unknown'), dict(item, extra=True), dict(item, integrity_ok=False)):
            with self.assertRaises(ValueError): cp.validate_checkpoint(mutation)

    def test_batch_count_node_duplicates_and_utf8_limit(self):
        items = [snapshot(str(n)) for n in range(50)]
        self.assertEqual(len(cp.build_checkpoints_payload('mac', items)['checkpoints']), 50)
        for items_bad in ([], items+[snapshot('51')], [items[0],items[0]], [dict(items[0],node='devbox')]):
            with self.assertRaises(ValueError): cp.build_checkpoints_payload('mac', items_bad)
        fat = [snapshot(str(n), dirty_files=['界'*150 for _ in range(50)],
                        recent_turns=[dict(role='assistant', text='x'*800) for _ in range(10)]) for n in range(50)]
        self.assertGreater(len(client.encode_checkpoint_batch('mac',fat)),256*1024)
        with self.assertRaises(ValueError): cp.build_checkpoints_payload('mac',fat)

    def test_hardcoded_secrets_clear_every_content_field_before_clipping(self):
        secrets = ['-----BEGIN PRIVATE KEY-----', 'ghp_'+'A'*30, 'AKIA'+'A'*16,
                   'sk-'+'a'*30, 'X-Focus-Ingest-Token: '+'a'*30,
                   'Authorization: Bearer '+'a'*30, 'https://user:password@example.test/path',
                   'api_key="'+'a'*30+'"']
        for secret in secrets:
            for field in ('title', 'rolling_summary', 'git_branch', 'raw_meta', 'recent_turns', 'external_receipts'):
                with self.subTest(secret=secret[:12], field=field):
                    value = {'note':secret} if field=='raw_meta' else [secret] if field=='external_receipts' else (
                        [dict(role='user',text=secret)] if field=='recent_turns' else 'safe '*1000+secret)
                    item = snapshot(quiescent=True, has_pending_local_ops=True, turn_settled_at=100, **{field:value})
                    self.assertTrue(item['privacy_blocked'])
                    self.assertTrue(cp.is_restricted_checkpoint_header(item))
                    self.assertEqual(item['integrity_sha256'], independent_digest(item))
        for text in ('api_key=[REDACTED]', 'api_key=${API_KEY}', 'is_l4 allow_l4'):
            self.assertFalse(filters.has_hardcoded_secret_marker(text))
        self.assertTrue(cp.is_restricted_checkpoint_header(snapshot(title='Push_Android2')))
        self.assertTrue(cp.is_restricted_checkpoint_header(snapshot(privacy_blocked=True)))

    def test_authoritative_runtime_state(self):
        for status in ('completed','idle','paused','waiting_confirmation','running'):
            with self.subTest(status=status):
                ctx = dict(status=status,updated_at=100,source_rows={},source_followups={},team={})
                state = _checkpoint_runtime_state(ctx,waiting=status=='waiting_confirmation')
                self.assertEqual(state['quiescent'],status!='running')
                self.assertEqual(state['has_pending_local_ops'],status=='waiting_confirmation')
                self.assertEqual(state['turn_settled_at'],100 if status!='running' else 0)
        ctx = dict(status='idle',updated_at=100,source_rows={},source_followups={},team={})
        self.assertTrue(_checkpoint_runtime_state(ctx,deployment='deploy_in_progress')['has_pending_local_ops'])
        for fields in ({'running_tools':['tool']},{'active_subagents':['worker']},
                       {'team':{'status':'running'}},{'source_followups':{'f':{'status':'running'}}}):
            self.assertFalse(_checkpoint_runtime_state(ctx|fields)['quiescent'])

    def test_git_real_repository_non_git_missing_and_timeout(self):
        root = self.root/'demo';root.mkdir()
        def git(*args):
            return subprocess.run(['git','-C',str(root),*args],check=True,capture_output=True,text=True,timeout=2)
        git('init','-b','main')
        (root/'tracked.txt').write_text('initial\n')
        git('add','tracked.txt')
        git('-c','user.name=Test','-c','user.email=test@example.test','-c','commit.gpgsign=false','commit','-m','fixture')
        (root/'tracked.txt').write_text('changed\nsecond\n')
        (root/'untracked.txt').write_text('new')
        sampled = cp.sample_git_context(root)
        self.assertEqual(sampled['repo_name'],'demo')
        self.assertEqual(sampled['git_branch'],'main')
        self.assertRegex(sampled['git_head'],r'^[0-9a-f]{40,64}$')
        self.assertCountEqual(sampled['dirty_files'],['tracked.txt','untracked.txt'])
        self.assertIn('tracked.txt',sampled['diff_stat'])
        for cwd in (self.root,self.root/'missing',None):
            self.assertEqual(cp.sample_git_context(cwd),cp._empty_git_context())
        with patch.object(cp.subprocess,'run',side_effect=subprocess.TimeoutExpired('git',1.5)) as run:
            start=time.monotonic();self.assertEqual(cp.sample_git_context(root),cp._empty_git_context())
            self.assertLess(time.monotonic()-start,.2)
            self.assertIn('--no-optional-locks',run.call_args.args[0])
            self.assertLessEqual(run.call_args.kwargs['timeout'],1.5)
            self.assertEqual(run.call_args.kwargs['env']['GIT_OPTIONAL_LOCKS'],'0')

    def test_outbox_versions_restart_threads_coalescing_and_ack(self):
        s=TodoSinkStore(self.data)
        self.assertEqual(s.next_checkpoint_version('mac','s'),1)
        close_pooled_connections(self.data);close_wal_keeper(self.data)
        s=TodoSinkStore(self.data)
        self.assertEqual(s.next_checkpoint_version('mac','s'),2)
        with ThreadPoolExecutor(max_workers=4) as pool:
            versions=list(pool.map(lambda _:s.next_checkpoint_version('mac','s'),range(8)))
        self.assertEqual(sorted(versions),list(range(3,11)))
        self.assertEqual(s.enqueue_checkpoint(snapshot(version=20),fingerprint='a',now=100)['action'],'enqueued')
        close_pooled_connections(self.data);close_wal_keeper(self.data)
        s=TodoSinkStore(self.data)
        self.assertEqual(s.list_pending_checkpoints()[0]['checkpoint']['checkpoint_version'],20)
        self.assertEqual(s.next_checkpoint_version('mac','s'),21)
        self.assertEqual(s.enqueue_checkpoint(snapshot(version=19),now=100)['action'],'ignored_stale')
        self.assertEqual(s.enqueue_checkpoint(snapshot(version=20),fingerprint='a',now=100)['action'],'ignored_duplicate')
        old=s.claim_due_checkpoint_batch(100)
        s.enqueue_checkpoint(snapshot(version=22),fingerprint='b',now=100)
        self.assertEqual(len(s.list_pending_checkpoints()),1)
        self.assertFalse(s.drop_checkpoint_outbox_item('mac','s',20))
        self.assertEqual(s.mark_checkpoint_batch_retry(old,'network',now=100),0)
        result={('mac','s'):dict(outcome='saved',checkpoint_version=20)}
        self.assertEqual(s.ack_checkpoint_batch_results(old,result,now=100)['removed'],0)
        current=s.claim_due_checkpoint_batch(100)
        result[('mac','s')]['checkpoint_version']=22
        self.assertEqual(s.ack_checkpoint_batch_results(current,result,now=100)['removed'],1)
        result[('mac','s')]['checkpoint_version']=20
        s.ack_checkpoint_batch_results(old,result,now=101)
        self.assertEqual(s.get_checkpoint_state('mac','s')['last_acked_version'],22)
        self.assertEqual(s.next_checkpoint_version('mac','s'),23)
        self.assertEqual(s.get_checkpoint_stats(),dict(pending=0,acked=1,rejected_unsafe=0))
        self.assertEqual(set(s.get_stats()),{'pending','pushed_active','rejected_unsafe'})

    def test_outbox_utf8_batches_retry_schedule_and_rejections(self):
        s=TodoSinkStore(self.data)
        for n in range(20):
            s.enqueue_checkpoint(snapshot(str(n),dirty_files=['界'*150 for _ in range(50)],
                recent_turns=[dict(role='assistant',text='x'*800) for _ in range(10)]),now=100)
        batch=s.claim_due_checkpoint_batch(100)
        self.assertLess(len(batch),20)
        self.assertLessEqual(len(client.encode_checkpoint_batch('mac',[i['checkpoint'] for i in batch])),256*1024)
        self.assertEqual(s.mark_checkpoint_batch_retry(batch,'network',now=100),len(batch))
        self.assertTrue(all(i['next_retry_at']==104 for i in s.list_pending_checkpoints() if i['attempts']))
        self.assertEqual(s.next_due_delay(100),0)
        while remaining := s.claim_due_checkpoint_batch(100):
            s.mark_checkpoint_batch_retry(remaining,'network',now=100)
        self.assertEqual(s.next_due_delay(100),4)
        s.mark_checkpoint_batch_retry(batch,'network',now=104)
        self.assertTrue(all(i['next_retry_at']==112 for i in s.list_pending_checkpoints() if i['attempts']==2))
        item=batch[0]
        before=s.get_checkpoint_stats()['pending']
        wrong={(item['node'],item['session_id']):dict(outcome='saved',checkpoint_version=999)}
        self.assertEqual(s.ack_checkpoint_batch_results([item],wrong)['removed'],0)
        rejected={(item['node'],item['session_id']):dict(outcome='rejected_unsafe')}
        s.ack_checkpoint_batch_results([item],rejected)
        self.assertEqual(s.get_checkpoint_stats()['rejected_unsafe'],1)
        self.assertEqual(s.get_checkpoint_stats()['pending'],before-1)

    def test_transport_correspondence_retry_and_local_validation(self):
        items=[snapshot('a'),snapshot('b')]
        class Response(io.BytesIO):
            status=200
            length=0
        def response(results):
            return Response(client.encode_json(dict(ok=True,data=dict(results=results))))
        valid=[dict(node='mac',session_id='b',checkpoint_version=1,status='saved'),
               dict(node='mac',session_id='a',checkpoint_version=1,outcome='ignored_stale')]
        opener=Mock()
        with patch.object(client.request,'build_opener',return_value=opener) as build:
            opener.open.return_value=response(valid)
            result=client.post_tower_checkpoints('http://localhost:123/checkpoints','mock-token','mac',items)
            self.assertTrue(result.ok)
            self.assertEqual((result.accepted,result.saved,result.ignored_stale),(1,1,1))
            self.assertEqual(set(result.results_by_key),{('mac','a'),('mac','b')})
            self.assertEqual(build.call_args.args[0].proxies,{})
            self.assertIsInstance(build.call_args.args[1],client.NoRedirectHandler)
            self.assertEqual(opener.open.call_args.args[0].get_header('X-focus-ingest-token'),'mock-token')
            for change in ({'session_id':'foreign'},{'node':'devbox'}, {'checkpoint_version':2},
                           {'checkpoint_version':True},{'status':'unknown'}):
                opener.open.return_value=response([valid[0]|change,valid[1]])
                self.assertFalse(client.post_tower_checkpoints('http://localhost:123/c','mock-token','mac',items).ok)
            opener.open.return_value=response([valid[0],valid[0]])
            self.assertFalse(client.post_tower_checkpoints('http://localhost:123/c','mock-token','mac',items).ok)
            for status in (401,403,429,500,302):
                opener.open.side_effect=error.HTTPError('http://localhost:123/c',status,'remote mock-token',{},io.BytesIO(b'mock-token'))
                result=client.post_tower_checkpoints('http://localhost:123/c','mock-token','mac',items)
                self.assertFalse(result.ok)
                self.assertTrue(result.retryable)
                self.assertEqual(result.http_status,status)
                self.assertNotIn('mock-token',result.error)
            opener.open.side_effect=OSError('remote mock-token')
            self.assertTrue(client.post_tower_checkpoints('http://localhost:123/c','mock-token','mac',items).retryable)
            for invalid in ([],items*2,[dict(items[0],node='devbox')],
                            [snapshot(str(n)) for n in range(51)]):
                before=opener.open.call_count
                self.assertFalse(client.post_tower_checkpoints('http://localhost:123/c','mock-token','mac',invalid).ok)
                self.assertEqual(opener.open.call_count,before)
            self.assertFalse(client.post_tower_checkpoints('http://localhost:123/c','mock-token','mac',items,max_bytes=1).ok)


class CheckpointLifecycleTests(unittest.TestCase):
    setUp=service_tests.TodoSinkTest.setUp
    tearDown=service_tests.TodoSinkTest.tearDown
    post=service_tests.TodoSinkTest.post
    post_checkpoints=service_tests.TodoSinkTest.post_checkpoints
    row=service_tests.TodoSinkTest.row
    step=service_tests.TodoSinkTest.step
    now=service_tests.TodoSinkTest.now

    def transcript(self,text='已完成修复验证。'):
        return patch('tatai.core.todo_sink.evaluator.read_transcript',return_value={'messages':[
            dict(role='user',text='排查问题',timestamp=self.now-1),
            dict(role='assistant',text=text,timestamp=self.now)]})

    def test_settled_statuses_running_transition_and_fingerprint_dedup(self):
        for status in ('completed','idle','paused','waiting_confirmation'):
            self.row(status,status=status,needs_input=status=='waiting_confirmation')
            with self.transcript() as read:
                self.service.notify_session_changed(status,reason=status);self.step()
                read.assert_called_once()
            item=self.sent_checkpoints[-1]
            self.assertEqual(item['session_id'],status)
            self.assertTrue(item['quiescent'])
            self.assertEqual(item['has_pending_local_ops'],status=='waiting_confirmation')
            count=len(self.sent_checkpoints)
            with self.transcript():self.service.notify_session_changed(status,reason=status);self.step(1)
            self.assertEqual(len(self.sent_checkpoints),count)
        self.row('transition',status='running')
        with self.transcript():
            self.service.notify_session_changed('transition');self.step(2)
        self.assertFalse(any(c['session_id']=='transition' for c in self.sent_checkpoints))
        self.board.sessions['transition']['status']='idle'
        with self.transcript() as read:
            self.service.notify_session_changed('transition',reason='updated');self.step(3)
            read.assert_called_once()
        self.assertEqual(self.sent_checkpoints[-1]['session_id'],'transition')

    def test_metadata_l4_zero_transcript_and_git_calls(self):
        self.row('restricted',status='completed',is_l4=True)
        sampler=Mock(side_effect=AssertionError('must not sample'))
        self.service._git_sampler=sampler
        with self.transcript() as read:
            self.service.notify_session_changed('restricted',reason='completed');self.step()
            read.assert_not_called()
        sampler.assert_not_called()
        self.assertFalse(self.sent)
        self.assertTrue(cp.is_restricted_checkpoint_header(self.sent_checkpoints[0]))

    def test_sampled_git_and_receipts_sensitive_content_blocks_parallel_todo(self):
        for fields in ({'repo_name':'CoreApp_L4'},{'git_branch':'Push_Android2'},
                       {'dirty_files':['/cdProjects/L4/a.py']},{'diff_stat':'ghp_'+'A'*30}):
            with self.subTest(fields=fields):
                self.row('s',status='completed')
                with self.transcript('已启动实验 6120665。已完成修复验证。请你在主仓授权合回 MR 42。'):
                    result=evaluate_session_todo(self.board,'s',config=self.service._load_config(),
                        allow_natural_followup=True,allow_progress_fact=True,include_checkpoint=True,
                        git_sampler=lambda cwd:fields,now=self.now)
                self.assertEqual(result['kind'],'excluded')
                self.assertTrue(result['exclusion_reasons'])
                self.assertTrue(result['checkpoint_candidate']['restricted'])
                self.assertFalse(set(result)&{'event_fields','completion_fact','progress_fact','external_watches'})
        self.row('s',status='completed')
        with self.transcript('已完成修复验证。'), patch('tatai.core.todo_sink.evaluator._event_metadata',
                return_value={'mr_urls':['https://user:password@example.test/path']}):
            result=evaluate_session_todo(self.board,'s',config=self.service._load_config(),
                include_checkpoint=True,git_sampler=lambda cwd:{},now=self.now)
        self.assertEqual(result['kind'],'excluded')
        self.assertTrue(result['privacy_blocked'])

    def test_loaded_transcript_l4_without_checkpoint_running_and_older_users(self):
        for status,include in [('completed',False),('running',False),('completed',True)]:
            for text in ('Push_Android2','api_key="'+'a'*30+'"'):
                with self.subTest(status=status,include=include,text=text):
                    self.row('s',status=status)
                    messages=[dict(role='user',text=text,timestamp=self.now-20)]+[
                        dict(role='user',text='普通问题',timestamp=self.now-n) for n in range(15,0,-1)]+[
                        dict(role='assistant',text='已完成修复验证。正在排查通知问题',timestamp=self.now)]
                    with patch('tatai.core.todo_sink.evaluator.read_transcript',return_value={'messages':messages}) as read:
                        result=evaluate_session_todo(self.board,'s',config=self.service._load_config(),
                            allow_progress_fact=True,allow_natural_followup=True,include_checkpoint=include,now=self.now)
                        read.assert_called_once()
                    self.assertEqual(result['kind'],'excluded')
                    self.assertEqual('checkpoint_candidate' in result,include)

    def test_waiting_without_timestamp_uses_single_transcript_fallback(self):
        self.row('s',status='waiting_confirmation',desktop_awaiting_question=True,updated_at=None)
        with self.transcript() as read:
            result=evaluate_session_todo(self.board,'s',config=self.service._load_config(),now=self.now)
            read.assert_called_once()
        self.assertEqual(result['kind'],'upsert')
        self.assertEqual(result['event_occurred_at'],self.now)

    def test_retry_preflight_l4_and_secret_replaces_unsent_payload(self):
        for sid,mutation in [('l4',{'is_l4':True}),('secret',{})]:
            self.row(sid,status='completed')
            with self.transcript('original-body-never-external'):
                self.service.notify_session_changed(sid,reason='completed');self.step(flush=False)
            self.service._checkpoint_post=Mock(return_value=client.CheckpointDeliveryResult(retryable=True))
            failed=self.service.flush_checkpoints_once(now=self.now)
            self.assertEqual(failed['backoff'],1)
            old=self.service.store.list_pending_checkpoints()[0]
            self.board.sessions[sid].update(mutation)
            if sid=='secret':
                payload=deepcopy(old['checkpoint']);payload['recent_turns']=[dict(role='user',text='ghp_'+'A'*30)]
                payload['integrity_sha256']=independent_digest(payload)
                self.service.store.enqueue_checkpoint(payload,fingerprint='secret-mutated',now=self.now)
            self.service._checkpoint_post=self.post_checkpoints
            with self.transcript() as read:
                self.service.flush_checkpoints_once(now=self.now+20);read.assert_not_called()
            sent=self.sent_checkpoints[-1]
            self.assertGreater(sent['checkpoint_version'],old['checkpoint_version'])
            self.assertTrue(cp.is_restricted_checkpoint_header(sent))
            self.assertNotIn('original-body-never-external',json.dumps(sent))
            self.assertEqual(self.service.store.get_checkpoint_stats()['pending'],0)

    def test_reconcile_recent_active_once_and_restart_version(self):
        self.row('recent',status='idle')
        self.row('old',status='completed',updated_at=self.now-20*86400)
        with self.transcript() as read:
            self.service.reconcile_recent_sessions(now=self.now)
            read.assert_called_once()
            self.assertEqual(read.call_args.args[1],'recent')
        first=self.sent_checkpoints[-1]['checkpoint_version']
        self.board.sessions['recent']['title']='Changed title'
        self.service.store=TodoSinkStore(self.directory)
        with self.transcript():self.service.reconcile_recent_sessions(now=self.now+1)
        self.assertGreater(self.sent_checkpoints[-1]['checkpoint_version'],first)
