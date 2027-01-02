"""Real delivery/scheduler integration; only external model launch is substituted.

All Git, SQLite, Board settlement, admission, dispatch and release decisions use
production code. Disposable repositories live inside this Worktree. No real host,
application install, network deployment or project merge is performed.
"""
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import uuid
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import confirmation_gate
import followup_outbox
import session_hosts
from tatai import paths
from tatai.core import board as board_mod, dispatch, schedule_engine, schedule_store
from tatai.core import teams, team_orchestrator, transcripts, transcript_tail_store, worktree
from tatai.core import worktree_integrator as integration
from tatai.core.followup_state import queued_followups_list
from tatai.web import handler
from tatai.web.handlers import worktree as handlers
from tests.test_worktree_core import GitWorktreeFixture

HANDOFF = '<tower-deploy-after-merge continue="true">发布并验收</tower-deploy-after-merge>'


class ClosedLoopDeliveryE2E(GitWorktreeFixture):
    def setUp(self):
        # The base fixture is not called because its default temp is outside CoW.
        (ROOT / 'artifacts').mkdir(exist_ok=True)
        temp = tempfile.TemporaryDirectory(prefix='closed-loop-', dir=ROOT / 'artifacts')
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.enterContext(patch.dict(os.environ, {'GIT_CONFIG_GLOBAL': os.devnull, 'GIT_CONFIG_NOSYSTEM': '1'}))
        self.data, self.repo = self.root / 'data', self.root / 'repo'
        self.data.mkdir(); self.repo.mkdir()
        self.git(self.repo, 'init', '-b', 'main')
        self.git(self.repo, 'config', 'user.name', 'Tower E2E')
        self.git(self.repo, 'config', 'user.email', 'e2e@example.test')
        (self.repo / 'example.txt').write_text('base\n'); self.commit(self.repo, 'base')
        self.enterContext(patch.multiple(paths, DATA_DIR=self.data, CREATED_THREADS_FILE=self.data/'created.json',
            ARCHIVED_FILE=self.data/'archived.json', READ_MARKERS_FILE=self.data/'read.json',
            FOLLOWUP_REQUESTS_FILE=self.data/'requests.json', UPLOADS_DIR=self.data/'uploads'))
        self.enterContext(patch.multiple(session_hosts, DATA_DIR=self.data, DB=self.data/'hosts.sqlite3'))
        self.enterContext(patch.multiple(confirmation_gate, DATA_DIR=self.data, SETTINGS_FILE=self.data/'confirm.json',
            PENDING_FILE=self.data/'pending.json', LOCK_FILE=self.data/'.confirm.lock'))
        self.enterContext(patch('scripts.claude_launch.CLAUDE_CONFIG', self.root/'claude.json'))
        for key in ('_INITIAL_CREATED_THREADS_FILE', '_INITIAL_ARCHIVED_FILE', '_INITIAL_READ_MARKERS_FILE',
                    '_INITIAL_FOLLOWUP_REQUESTS_FILE'):
            self.enterContext(patch.object(board_mod, key, self.data/(key+'.json')))
        teams._invalidate_cache(); followup_outbox._bump_cache()
        self.addCleanup(teams._invalidate_cache); self.addCleanup(followup_outbox._bump_cache)
        self.board = board_mod.Board(('127.0.0.1', 0), handler.Handler)
        self.addCleanup(self.board.server_close)
        self.store = self.board.worktree_store
        self.store.set_settings({'auto_commit_main_after_deploy': False, 'sync_remote_before_deploy': False})
        self.sid = str(uuid.uuid4()); _, self.checkout = self.create(self.sid)
        self.board.data_dir = self.data
        self.board.sessions[self.sid] = dict(session_id=self.sid, provider='codex', status='completed',
            cwd=str(self.checkout), title='闭环', created_by_board=True, updated_at=time.time())
        self.now = time.time(); self.reply = HANDOFF; self.action = None; self.turns = []; self.sent = []
        self.engine = schedule_engine.ScheduleEngine(self.board, clock=lambda: self.now,
            followup_dispatcher=self.external_followup)
        self.board._scheduler = self.engine; self.addCleanup(self.engine.stop)
        self.addCleanup(lambda: transcript_tail_store.flush(self.board))
        real_start = team_orchestrator.start_team_turn
        def start(board, sid, **kw):
            self.turns.append((kw.get('request_id'), (kw.get('user_meta') or {}).get('internal_worktree_task')))
            return real_start(board, sid, **dict(kw, worker_executor=self.model))
        self.enterContext(patch.object(team_orchestrator, 'start_team_turn', start))
        self.enterContext(patch.object(handlers.WorktreeLaunch, 'run', autospec=True, side_effect=self.external_launch))
        self.enterContext(patch.object(dispatch, 'launch_codex_followup', side_effect=self.external_followup))
        self.addCleanup(self.drain)

    def external_launch(self, launch, _handler):
        self.assertEqual(Path(launch.payload['folderPath']).resolve(), self.repo)
        sid = str(uuid.uuid4())
        self.board.sessions[sid] = dict(session_id=sid, provider='codex', status='running', cwd=str(self.repo))
        return 201, {'threadId': sid}

    def external_followup(self, board, sid, spec=None, **kwargs):
        spec = spec or kwargs
        rid = spec.get('request_id'); self.sent.append(rid)
        board.followups[sid] = dict(status='running', client_request_id=rid, provider='codex')
        board.sessions[sid]['status'] = 'running'

    def model(self, *args, **kwargs):
        if self.action:
            action, self.action = self.action, None; action()
        return self.reply, None

    def drain(self):
        for _ in range(20):
            workers = [t for t in threading.enumerate() if t.name.startswith(
                ('team-orch-', 'worktree-auto-merge-', 'worktree-followup-', 'worktree-post-deploy-', 'worktree-queue'))]
            if not workers: return
            for worker in workers:
                worker.join(10); self.assertFalse(worker.is_alive(), worker.name)
        self.fail('worker did not settle')

    def record(self): return self.store.get_worktree(self.sid)
    def arm(self, prompt='修复问题', **kw):
        return handlers.arm_worktree_auto_merge(self.board, self.sid, prompt=prompt, **kw)
    def team(self):
        cfg = teams.daily_dev_preset(); cfg.update(mode='pipeline', coordinator_role='lead')
        cfg['roles'] = [dict(cfg['roles'][0], host='codex', harness='cli', can_delegate=False, review_gate=False)]
        cfg['final_gate']['enabled'] = False
        teams.enable_team_session(self.sid, cfg); self.board.sessions[self.sid]['is_team_root'] = True
    def turn(self, reply=HANDOFF, prompt='完成修复', **kw):
        self.reply = reply; team_orchestrator.start_team_turn(self.board, self.sid, prompt=prompt, **kw); self.drain()
    def observe(self): handlers._observe_integration_turn(self.board, self.store, self.record(), True, {})
    def merge(self): handlers.dispatch_ready_worktree_auto_merges(self.board); self.drain()
    def batch(self):
        row = self.store.get_repo_integrator(str(self.repo)); self.assertIsNotNone(row)
        self.assertTrue(row['meta'].get('batches')); return row, row['meta']['batches'][-1]
    def watch(self, *, active=False, old=False):
        job = schedule_store.create_job(dict(name='守望', job_kind='async_watch', schedule_kind='once', delay_seconds=30,
            created_by_session_id=self.sid, target_kind='session_followup',
            target_config={'session_id':self.sid,'prompt':'外部任务已完成'}, watch_meta={'external_ids':['e2e']}), now=self.now)
        if active: return job
        run = schedule_store.create_manual_run(job['job_id'], now=self.now)
        entry = schedule_engine._Execution(job, run); entry.run['watch_trigger'] = 'relay'
        entry.job, event = schedule_store.enqueue_watch_callback(job['job_id'], run_id=run['run_id'], trigger='relay',
            target_session_id=self.sid, payload=self.engine._build_watch_callback_payload(entry), now=self.now)
        if old:
            self.board.sessions[self.sid]['status']='running'; self.deliver(entry,event)
            self.board.sessions[self.sid]['status']='completed'
            self.assertEqual(schedule_store.get_callback_event(event['event_id'])['wait_reason'],'session_busy')
        return entry,event
    def deliver(self, entry,event):
        claimed = next((e for e in schedule_store.claim_due_callback_events(self.now,session_id=self.sid)
                        if e['event_id']==event['event_id']),None)
        claimed = claimed or schedule_store.claim_callback_event(event['event_id'],now=self.now)
        self.assertIsNotNone(claimed); self.engine._deliver_callback_event(entry,claimed)
        return schedule_store.get_callback_event(event['event_id'])
    def deferred(self, entry,event, reason):
        self.assertEqual(handlers.worktree_delivery_busy(self.board,self.sid),reason)
        result=self.deliver(entry,event)
        self.assertEqual((result['status'],result['wait_reason'],result['attempt_count']),('pending','worktree_delivery_busy',0))
    def finish_host(self):
        self.board.sessions[self.sid]['status']='completed'; self.board.followups.pop(self.sid,None)
    def queue(self,rid='queued-human'):
        self.board.pending_cli_followups[self.sid]=[dict(provider='codex',request_id=rid,prompt='进度如何',clean_prompt='进度如何')]
    def old_wakeup(self,entry,event):
        self.assertTrue(self.engine._wake.is_set()); self.assertIn(self.sid,self.engine._idle_sessions)
        self.reply='普通终答'; result=self.deliver(entry,event); self.drain()
        self.assertEqual(result['status'],'delivered'); self.assertEqual(result['attempt_count'],0)

    def test_team_old_watch_waits_through_merge_deploy_and_callback(self):
        self.team(); entry,event=self.watch(old=True)
        self.arm(); (self.checkout/'fix.txt').write_text('fixed\n')
        teams.update_team_state(self.sid,status='idle',last_turn_outcome='completed')
        teams.append_ledger_entry(self.sid,'role_reply',HANDOFF,role_id='lead')
        self.deferred(entry,event,'handoff_pending')
        # Main's active human turn keeps the actual integration job queued.
        self.board.sessions['main-peer']=dict(session_id='main-peer',provider='codex',status='running',cwd=str(self.repo))
        self.turn(); self.deferred(entry,event,'merge_active')
        self.assertNotIn(self.sid,self.engine._idle_sessions)
        self.board.sessions.pop('main-peer'); self.merge()
        self.assertEqual((self.repo/'fix.txt').read_text(),'fixed\n')
        row,batch=self.batch(); self.deferred(entry,event,'deploy_active')
        self.board.sessions[self.sid]['status']='running'
        integration._finish(self.board,str(self.repo),batch['batch_id'],final_answer='发布完成')
        self.finish_host(); self.deferred(entry,event,'callback_pending')
        self.engine._wake.clear(); self.engine._idle_sessions.clear(); self.reply='普通终答，验收完成'
        integration.flush_pending_post_deploy_continuations(self.board); self.drain()
        self.assertIn('post_deploy_continue',[kind for _,kind in self.turns]); self.old_wakeup(entry,event)

    def test_single_model_queue_does_not_deadlock_queued_merge_and_wakes_during_deploy(self):
        self.arm('部署到生产'); (self.checkout/'fix.txt').write_text('fixed\n'); self.observe()
        self.queue(); self.assertTrue(handlers.worktree_followup_queue_busy(self.board,self.sid))
        dispatch.dispatch_ready_cli_followups(self.board); self.assertTrue(queued_followups_list(self.board,self.sid))
        self.merge(); self.assertEqual((self.repo/'fix.txt').read_text(),'fixed\n')
        self.assertIn('queued-human',self.sent); self.assertFalse(queued_followups_list(self.board,self.sid))
        self.assertEqual(self.batch()[1]['state'],'started')

    def test_send_now_bypasses_delivery_queue_gate(self):
        self.arm('部署到生产'); (self.checkout/'fix.txt').write_text('fixed'); self.observe(); self.queue()
        dispatch.dispatch_ready_cli_followups(self.board,send_now=(self.sid,'queued-human')); self.drain()
        self.assertIn('queued-human',self.sent)

    def test_progress_hold_keeps_authority_but_merge_or_decline_revokes(self):
        self.team(); self.arm(); (self.checkout/'fix.txt').write_text('fixed')
        teams.update_team_state(self.sid,status='idle',last_turn_outcome='completed')
        teams.append_ledger_entry(self.sid,'role_reply',HANDOFF,role_id='lead'); self.observe()
        original=self.record()['meta']['deferred_deploy']
        self.arm('进度如何',request_id='progress')
        teams.append_ledger_entry(self.sid,'role_reply','仍在推进',role_id='lead'); self.observe()
        carried=self.record()['meta']['deferred_deploy']; self.assertTrue(carried['requested'])
        self.assertEqual(carried['handoff_turn_at'],original['handoff_turn_at']); self.merge()
        self.assertEqual(self.batch()[1]['state'],'started')

    def test_single_new_watch_callback_pending_cannot_premerge_or_lock_itself(self):
        self.arm('部署到生产'); self.now=time.time(); entry,event=self.watch(); (self.checkout/'fix.txt').write_text('fixed')
        self.observe(); self.assertIsNone(self.store.get_latest_integration_job(self.sid))
        self.assertIsNone(handlers.worktree_delivery_busy(self.board,self.sid,candidate_watch_job=entry.job))
        self.assertEqual(self.deliver(entry,event)['status'],'delivered')

    def test_team_awaiting_async_wakes_and_finishes_real_merge(self):
        self.team(); created=[]
        def new_watch():
            self.now=time.time(); created.append(self.watch(active=True))
        self.action=new_watch
        self.turn('等待外部任务',prompt='部署到生产')
        self.assertEqual(teams.get_team_session(self.sid)['state']['last_turn_outcome'],'awaiting_async')
        self.assertIsNone(handlers.worktree_delivery_busy(self.board,self.sid))
        job=created[0];run=schedule_store.create_manual_run(job['job_id'],now=self.now)
        entry=schedule_engine._Execution(job,run);entry.run['watch_trigger']='relay'
        entry.job,event=schedule_store.enqueue_watch_callback(job['job_id'],run_id=run['run_id'],trigger='relay',
            target_session_id=self.sid,payload=self.engine._build_watch_callback_payload(entry),now=self.now)
        (self.checkout/'fix.txt').write_text('fixed');self.reply=HANDOFF
        self.assertEqual(self.deliver(entry,event)['status'],'delivered');self.drain()
        self.assertEqual(self.batch()[1]['state'],'started')

    def test_cancel_and_dismiss_terminal_delivery_wake_without_polling(self):
        self.team();(self.checkout/'fix.txt').write_text('fixed');self.turn();row,batch=self.batch()
        entry,event=self.watch();self.deferred(entry,event,'deploy_active')
        self.board.sessions[self.sid]['status']='running'
        integration._finish(self.board,str(self.repo),batch['batch_id'],error='外部部署失败')
        self.finish_host(); self.engine._wake.clear();self.engine._idle_sessions.clear()
        integration.cancel_deploy_callback(self.board,self.sid,batch_id=batch['batch_id'])
        self.assertTrue(self.engine._wake.is_set())
        self.engine._wake.clear();self.engine._idle_sessions.clear()
        integration.dismiss_blocker(self.board,row['session_id'],{'batch_id':batch['batch_id']})
        self.old_wakeup(entry,event)

    def test_deferred_waiting_local_install_does_not_block_watch(self):
        self.team();(self.checkout/'fix.txt').write_text('fixed');self.turn();row,batch=self.batch()
        integration._finish(self.board,str(self.repo),batch['batch_id'],error='等待安装',deferred_install={'status':'waiting'})
        entry,event=self.watch();self.assertIsNone(handlers.worktree_delivery_busy(self.board,self.sid))
        self.reply='普通终答';self.assertEqual(self.deliver(entry,event)['status'],'delivered');self.drain()

    def scheduled_followup(self, policy):
        job=schedule_store.create_job(dict(name='定时追问',job_kind='schedule',schedule_kind='once',delay_seconds=30,
            overlap_policy=policy,created_by_session_id=self.sid,target_kind='session_followup',
            target_config={'session_id':self.sid,'prompt':'核对进度'}),now=self.now)
        run=schedule_store.create_manual_run(job['job_id'],now=self.now)
        return schedule_engine._Execution(job,run)

    def test_scheduled_queue_waits_but_skip_reports_delivery_overlap(self):
        self.arm('部署到生产');(self.checkout/'fix.txt').write_text('fixed');self.observe()
        skip=self.scheduled_followup('skip')
        result=self.engine._followup(skip,skip.job['target_config'],'核对进度',time.monotonic()+10,
            schedule_engine.turn_triggers.build_schedule_trigger(skip.job,skip.run,prompt='核对进度'),'核对进度')
        self.assertEqual(result['status'],'skipped');self.assertIn('Worktree',result['summary'])
        queued=self.scheduled_followup('queue');started=threading.Event();done=threading.Event();errors=[]
        def run():
            started.set()
            try:self.engine._followup(queued,queued.job['target_config'],'核对进度',time.monotonic()+10,
                schedule_engine.turn_triggers.build_schedule_trigger(queued.job,queued.run,prompt='核对进度'),'核对进度')
            except BaseException as exc:errors.append(exc)
            finally:done.set()
        thread=threading.Thread(target=run,name='e2e-scheduled-followup');thread.start()
        try:
            self.assertTrue(started.wait(2));self.assertFalse(done.is_set());self.assertFalse(self.sent)
            self.merge();row,batch=self.batch()
            integration.cancel_deploy_callback(self.board,self.sid,batch_id=batch['batch_id'])
            integration._finish(self.board,str(self.repo),batch['batch_id'],final_answer='发布完成')
            self.assertTrue(done.wait(5));self.assertFalse(errors)
            self.assertIn('schedule_'+queued.run['run_id'],self.sent)
        finally:
            queued.cancel.set();thread.join(5);self.assertFalse(thread.is_alive())

    def test_explicit_merge_downgrades_carried_agent_authority(self):
        self.team();self.arm();(self.checkout/'fix.txt').write_text('fixed')
        teams.update_team_state(self.sid,status='idle',last_turn_outcome='completed')
        teams.append_ledger_entry(self.sid,'role_reply',HANDOFF,role_id='lead');self.observe()
        self.arm('进度如何',request_id='merge-only')
        teams.append_ledger_entry(self.sid,'role_reply','<tower-merge-to-main />',role_id='lead');self.observe()
        self.assertFalse(self.record()['meta']['deferred_deploy']['requested']);self.merge()
        self.assertEqual((self.repo/'fix.txt').read_text(),'fixed')
        row=self.store.get_repo_integrator(str(self.repo))
        self.assertFalse((row or {}).get('meta',{}).get('batches'))

    def test_user_decline_revokes_carried_agent_authority(self):
        self.team();self.arm();(self.checkout/'fix.txt').write_text('fixed')
        teams.update_team_state(self.sid,status='idle',last_turn_outcome='completed')
        teams.append_ledger_entry(self.sid,'role_reply',HANDOFF,role_id='lead');self.observe()
        self.arm('不要部署',request_id='decline')
        self.assertFalse(self.record()['meta']['deferred_deploy']['requested'])
        self.assertTrue(self.record()['meta']['deploy_declined'])
        teams.append_ledger_entry(self.sid,'role_reply','继续保留改动',role_id='lead');self.observe();self.merge()
        row=self.store.get_repo_integrator(str(self.repo));self.assertFalse((row or {}).get('meta',{}).get('batches'))

    def test_conflict_repair_carries_original_handoff_to_real_deployment(self):
        self.team();(self.checkout/'example.txt').write_text('branch fix\n');self.commit(self.checkout,'branch fix')
        (self.repo/'example.txt').write_text('main change\n');self.commit(self.repo,'main change')
        original_model=self.model
        def model(*args,**kw):
            if self.turns[-1][1]=='resolve_conflict':
                self.git(self.checkout,'merge','main',check=False)
                (self.checkout/'example.txt').write_text('main change\nbranch fix\n')
                self.commit(self.checkout,'resolve conflict')
                return '解冲突复测完成',None
            return original_model(*args,**kw)
        # worker_executor remains the official external model seam.
        self.model=model
        self.turn();self.merge()
        self.assertEqual((self.repo/'example.txt').read_text(),'main change\nbranch fix\n')
        job=self.store.get_latest_integration_job(self.sid)
        self.assertEqual(job['conflict_attempts'],1);self.assertNotEqual(job['blocker'],'user_skipped')
        self.assertEqual(self.batch()[1]['state'],'started')

    def test_conflict_returning_superseded_by_human_still_preserves_authority(self):
        self.team();self.arm();(self.checkout/'fix.txt').write_text('fixed')
        teams.update_team_state(self.sid,status='idle',last_turn_outcome='completed')
        teams.append_ledger_entry(self.sid,'role_reply',HANDOFF,role_id='lead');self.observe()
        job=self.store.get_latest_integration_job(self.sid)
        prepared=handlers._prepare_conflict_resolution(self.board,self.sid,self.record(),self.store,job)
        self.assertIsNotNone(prepared)
        self.arm('进度如何',request_id='progress-after-conflict')
        carried=self.record()['meta']['deferred_deploy'];self.assertTrue(carried['requested'])
        self.assertEqual(carried['source'],'agent_handoff')
        teams.append_ledger_entry(self.sid,'role_reply','仍在推进',role_id='lead');self.observe();self.merge()
        self.assertEqual(self.batch()[1]['state'],'started')

    def test_thread_start_failure_releases_pending_watch(self):
        self.now=time.time()-60
        entry,event=self.watch()
        self.arm('部署到生产');(self.checkout/'fix.txt').write_text('fixed');self.observe()
        # An already-queued job owns older callbacks, not watches armed by its own turn.
        self.deferred(entry,event,'merge_active')
        self.engine._wake.clear();self.engine._idle_sessions.clear()
        real_start=threading.Thread.start
        def start(thread):
            if thread.name.startswith('worktree-auto-merge-'):raise RuntimeError('thread unavailable')
            return real_start(thread)
        with patch.object(threading.Thread,'start',start):self.merge()
        self.assertEqual(self.store.get_latest_integration_job(self.sid)['state'],'blocked')
        self.old_wakeup(entry,event)

    def test_direct_launch_failure_releases_pending_watch(self):
        self.store.update_worktree_meta(self.sid,{'auto_merge_armed':False,
            'deploy_handoff':{'state':'queued','launch_id':'direct-e2e'}})
        entry,event=self.watch();self.deferred(entry,event,'deploy_active')
        self.engine._wake.clear();self.engine._idle_sessions.clear()
        handlers._finish_deploy_handoff(self.board,self.store,self.sid,'direct-e2e',error='external launch failed')
        self.old_wakeup(entry,event)

    def test_unavailable_checkout_skips_merge_and_releases_watch(self):
        self.arm('部署到生产');(self.checkout/'fix.txt').write_text('fixed');self.observe()
        entry,event=self.watch();self.deferred(entry,event,'merge_active')
        self.store.update_worktree_meta(self.sid,{'auto_merge_armed':False})
        self.store.update_worktree(self.sid,status='cleaned')
        self.engine._wake.clear();self.engine._idle_sessions.clear();self.merge()
        self.assertEqual(self.store.get_latest_integration_job(self.sid)['state'],'skipped')
        self.assertTrue(self.engine._wake.is_set())

    def test_single_board_turn_settlement_observes_before_idle_broadcast(self):
        entry,event=self.watch(old=True);self.arm()
        (self.checkout/'fix.txt').write_text('fixed')
        path=self.data/'rollout.jsonl'
        stamp=time.time()
        messages=[{'timestamp':stamp,'type':'response_item','payload':{'type':'message','role':'assistant',
            'phase':'final_answer','content':[{'type':'output_text','text':HANDOFF}]}}]
        path.write_text('\n'.join(json.dumps(item) for item in messages)+'\n')
        self.board.rollout_paths[self.sid]=path
        self.board.sessions[self.sid].update(status='running',turn_id='e2e-turn',updated_at=stamp-1)
        self.board.sessions['main-peer']=dict(session_id='main-peer',provider='codex',status='running',cwd=str(self.repo))
        self.engine._wake.clear();self.engine._idle_sessions.clear()
        self.board.record_rollout_event(self.sid,'task_complete',time.time(),turn_id='e2e-turn')
        self.drain()
        self.assertEqual(self.store.get_latest_integration_job(self.sid)['state'],'queued')
        self.assertNotIn(self.sid,self.engine._idle_sessions)
        self.deferred(entry,event,'merge_active')
        self.board.sessions['main-peer']['status']='completed'
        # Remove it from the active main checkout without mutating the production store.
        self.board.sessions['main-peer']['cwd']=str(self.root)
        self.merge();self.assertEqual(self.batch()[1]['state'],'started')

    def test_user_skip_merge_releases_watch_without_reviving_delivery(self):
        entry,event=self.watch(old=True);self.arm('部署到生产');(self.checkout/'fix.txt').write_text('fixed');self.observe()
        self.deferred(entry,event,'merge_active');self.engine._wake.clear();self.engine._idle_sessions.clear()
        handlers._post_integration_action(self.board,self.store,self.record(),'skip-integration',{})
        self.assertEqual(self.store.get_latest_integration_job(self.sid)['blocker'],'user_skipped')
        self.assertFalse(self.record()['meta']['deferred_deploy']['requested'])
        self.old_wakeup(entry,event)
        self.assertFalse((self.repo/'fix.txt').exists())

    def test_exhausted_merge_recovery_releases_watch(self):
        entry,event=self.watch(old=True);self.arm('部署到生产');(self.checkout/'fix.txt').write_text('fixed');self.observe()
        self.deferred(entry,event,'merge_active');job=self.store.get_latest_integration_job(self.sid)
        self.store.update_integration_job(job['job_id'],expected_state='queued',state='merging',
            meta={**job['meta'],'restart_recoveries':handlers._MAX_INTEGRATION_RECOVERIES})
        self.engine._wake.clear();self.engine._idle_sessions.clear()
        handlers._reconcile_integration_jobs(self.board,self.store)
        self.assertEqual(self.store.get_latest_integration_job(self.sid)['state'],'blocked')
        self.old_wakeup(entry,event)

    def test_passive_queue_blocked_during_handoff_pending_and_merges_without_deadlock(self):
        entry,event=self.watch(old=True);self.arm('部署到生产');(self.checkout/'fix.txt').write_text('fixed\n')
        self.queue()
        self.assertEqual(handlers.worktree_delivery_busy(self.board,self.sid),'handoff_pending')
        self.assertEqual(self.engine._worktree_delivery_busy(self.sid,candidate_watch_job=entry.job),'handoff_pending')
        result=self.deliver(entry,event)
        self.assertEqual((result['status'],result['attempt_count']),('pending',0))
        self.assertIn(result['wait_reason'],{'session_busy','worktree_delivery_busy'})
        self.assertTrue(handlers.worktree_followup_queue_busy(self.board,self.sid))
        dispatch.dispatch_ready_cli_followups(self.board)
        self.assertTrue(queued_followups_list(self.board,self.sid))
        self.assertFalse(self.sent)
        self.merge()
        self.assertEqual((self.repo/'fix.txt').read_text(),'fixed\n')
        self.assertEqual(self.batch()[1]['state'],'started')
        self.assertIn('queued-human',self.sent)
        self.assertFalse(queued_followups_list(self.board,self.sid))

    def test_passive_queue_and_team_dispatching_blocked_during_pending_merge_without_deadlock(self):
        self.team();self.arm();(self.checkout/'fix.txt').write_text('fixed\n')
        teams.update_team_state(self.sid,status='idle',last_turn_outcome='completed')
        teams.append_ledger_entry(self.sid,'role_reply',HANDOFF,role_id='lead');self.observe()
        job=self.store.get_latest_integration_job(self.sid)
        self.store.update_integration_job(job['job_id'],expected_state='queued',state='pending')
        head=dict(provider='team',team_turn=True,request_id='queued-team',prompt='进度如何',clean_prompt='进度如何')
        self.board.pending_cli_followups[self.sid]=[head]
        self.assertEqual(handlers.worktree_delivery_busy(self.board,self.sid),'merge_active')
        self.assertTrue(handlers.worktree_followup_queue_busy(self.board,self.sid))
        # Post-reservation re-check in _dispatch_ready_team_followup must still block while holding dispatching.
        self.board._dispatching_cli_followups={self.sid}
        try:
            self.assertIsNone(dispatch._dispatch_ready_team_followup(
                self.board,self.sid,dict(self.board.sessions[self.sid]),dict(head),
            ))
        finally:
            self.board._dispatching_cli_followups.discard(self.sid)
        self.assertTrue(queued_followups_list(self.board,self.sid))
        self.assertFalse(self.turns)
        dispatch.dispatch_ready_cli_followups(self.board)
        self.assertTrue(queued_followups_list(self.board,self.sid))
        self.assertFalse(self.turns)
        self.reply='普通回复'
        self.merge()
        self.assertEqual((self.repo/'fix.txt').read_text(),'fixed\n')
        self.assertEqual(self.batch()[1]['state'],'started')
        self.assertIn('queued-team',[rid for rid,_ in self.turns])
        self.assertFalse(queued_followups_list(self.board,self.sid))
