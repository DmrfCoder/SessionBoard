"""Regression tests for first-principles cross-session watch settlement, stagnant sanity checks, and depth rules."""

import http.client
import importlib.util
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(1, str(ROOT / 'scripts'))

from tatai import paths
from tatai.core import (
    schedule_engine,
    schedule_store,
    session_settlement,
    watch_observer,
    worktree_integrator,
)
from tatai.web import routes
from tatai.web.handlers import schedules as schedule_handlers, worktree as worktree_handlers

CLI_SPEC = importlib.util.spec_from_file_location('tower_schedule_cli', ROOT / 'scripts/tower_schedule.py')
CLI = importlib.util.module_from_spec(CLI_SPEC)
CLI_SPEC.loader.exec_module(CLI)

CALLER_SID = '11111111-1111-4111-8111-111111111111'
TARGET_SID = '22222222-2222-4222-8222-222222222222'
THIRD_SID = '33333333-3333-4333-8333-333333333333'


class FakeBoard:
    def __init__(self, data_dir):
        self.data_dir = Path(data_dir)
        self.lock = threading.RLock()
        self.sessions = {}
        self.followups = {}
        self.pending_cli_followups = {}
        self._event_seq = 0

    def bump_event_seq(self):
        self._event_seq += 1


class WorktreeCallbackSemanticsTests(unittest.TestCase):
    def test_callback_view_marks_dispatched_as_terminal_and_not_active(self):
        for state in ('armed', 'pending', 'dispatching'):
            view = worktree_integrator._callback_view({
                'batch_id': 'b1', 'batch_seq': 1, 'batch_state': 'started',
                'mode': 'continue', 'state': state, 'reason': None, 'handoff_turn_at': 10.0,
            })
            self.assertTrue(view['active'], state)
            self.assertFalse(view['terminal'], state)
        for state in ('dispatched', 'reported', 'canceled', 'failed', 'superseded', 'dismissed'):
            view = worktree_integrator._callback_view({
                'batch_id': 'b1', 'batch_seq': 1, 'batch_state': 'settled',
                'mode': 'continue', 'state': state, 'reason': None, 'handoff_turn_at': 10.0,
            })
            self.assertFalse(view['active'], state)
            self.assertTrue(view['terminal'], state)

    def test_public_worktree_marks_settled_deploy_with_dispatched_callback_as_settled(self):
        record = {
            'session_id': TARGET_SID,
            'repo_root': '/tmp/repo',
            'worktree_path': '/tmp/wt',
            'branch_name': 'tower/test',
            'host': 'team',
            'managed_by_tower': True,
            'status': 'active',
            'updated_at': 100.0,
            'meta': {
                'bound_session_id': TARGET_SID,
                'auto_merge': {'state': 'skipped', 'at': 100.0},
                'deploy_handoff': {
                    'batch_id': 'batch-291', 'batch_seq': 291, 'state': 'settled',
                    'integrator_session_id': 'int-1', 'continuation_state': 'dispatched',
                    'at': 95.0, 'completed_at': 95.0,
                    'request': {'requested': True, 'source': 'user_prompt', 'continue_after_deploy': True, 'at': 90.0},
                },
                'deploy_callbacks': {
                    'batch-291': {
                        'batch_id': 'batch-291', 'batch_seq': 291, 'batch_state': 'settled',
                        'mode': 'continue', 'state': 'dispatched', 'reason': None,
                        'handoff_turn_at': 90.0, 'request_at': 90.0, 'updated_at': 96.0, 'replay_count': 0,
                    },
                },
            },
        }
        view = worktree_handlers.public_worktree(record, default_auto_merge=True, default_auto_deploy=True)
        self.assertFalse(view['deploy_running'])
        self.assertTrue(view['deploy_completed'])
        self.assertFalse(view['callback_active'])
        self.assertFalse(view['merge_running'])
        self.assertFalse(view['integration_busy'])
        self.assertTrue(view['integration_settled'])
        self.assertFalse(view['deploy_callback']['active'])
        self.assertTrue(view['deploy_callback']['terminal'])


class SessionSettlementTests(unittest.TestCase):
    def setUp(self):
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(paths, 'DATA_DIR', Path(self.tmp)))
        self.board = FakeBoard(self.tmp)
        self.board.sessions[TARGET_SID] = {
            'session_id': TARGET_SID, 'status': 'idle', 'provider': 'codex', 'updated_at': 100.0,
        }
        self.wt_state = {
            'has_worktree': False, 'merge_running': False, 'deploy_running': False, 'deploy_completed': False,
            'callback_active': False, 'callback_state': None, 'deploy_state': None, 'handoff_waiting': False,
            'integration_busy': False, 'integration_blocked': False, 'integration_settled': True,
            'last_updated_at': 0.0,
        }
        self.enterContext(patch.object(worktree_handlers, 'worktree_integration_state',
                                       side_effect=lambda *a, **kw: dict(self.wt_state)))

    def test_settled_after_dispatched_callback_and_settle_grace(self):
        self.wt_state.update(has_worktree=True, deploy_state='completed', deploy_completed=True,
                             callback_state='dispatched', callback_active=False, integration_busy=False,
                             integration_settled=True, last_updated_at=100.0)
        # Within settle grace window -> still settling.
        during_grace = session_settlement.evaluate_session_settlement(
            self.board, TARGET_SID, settle_seconds=10, now=105.0,
        )
        self.assertFalse(during_grace['settled'])
        self.assertEqual(during_grace['state'], 'settling')
        # After grace window -> settled (dispatched callback is NEVER treated as busy).
        settled = session_settlement.evaluate_session_settlement(
            self.board, TARGET_SID, settle_seconds=10, now=115.0,
        )
        self.assertTrue(settled['settled'])
        self.assertFalse(settled['blocked'])
        self.assertEqual(settled['state'], 'settled')

    def test_active_deploy_or_callback_keeps_waiting(self):
        self.wt_state.update(has_worktree=True, deploy_state='completed', callback_state='pending',
                             callback_active=True, integration_busy=True, integration_settled=False)
        res = session_settlement.evaluate_session_settlement(self.board, TARGET_SID, now=200.0)
        self.assertFalse(res['settled'])
        self.assertEqual(res['state'], 'worktree_callback_active')

        ignored = session_settlement.evaluate_session_settlement(
            self.board, TARGET_SID, wait_for_deploy=False, now=200.0,
        )
        self.assertTrue(ignored['settled'])

    def test_blockers_wake_immediately_without_settle_delay(self):
        self.board.sessions[TARGET_SID]['needs_input'] = True
        res = session_settlement.evaluate_session_settlement(
            self.board, TARGET_SID, settle_seconds=60, now=101.0,
        )
        self.assertTrue(res['settled'])
        self.assertTrue(res['blocked'])
        self.assertEqual(res['state'], 'blocked_question')

    def test_delivery_job_pending_then_consumed_then_settled(self):
        delivery = schedule_store.create_job({
            'name': '派单给目标会话',
            'schedule_kind': 'once',
            'delay_seconds': 5,
            'target_kind': 'session_followup',
            'target_config': {'session_id': TARGET_SID, 'prompt': '执行重部署'},
            'created_by_session_id': CALLER_SID,
        }, now=100.0)
        # Before delivery fires, target is idle -> must still wait!
        pending = session_settlement.evaluate_session_settlement(
            self.board, TARGET_SID, delivery_job_id=delivery['job_id'], now=102.0,
        )
        self.assertFalse(pending['settled'])
        self.assertEqual(pending['state'], 'delivery_pending')

        # Delivery run in flight -> still waiting.
        run = schedule_store.create_manual_run(delivery['job_id'], now=105.0)
        schedule_store.update_run(run['run_id'], target_session_id=TARGET_SID, request_id='req-1')
        in_flight = session_settlement.evaluate_session_settlement(
            self.board, TARGET_SID, delivery_job_id=delivery['job_id'], now=106.0,
        )
        self.assertFalse(in_flight['settled'])
        self.assertEqual(in_flight['state'], 'delivery_in_flight')

        # Delivery finishes and target is idle -> settled!
        schedule_store.finish_run(run['run_id'], status='succeeded', now=120.0)
        done = session_settlement.evaluate_session_settlement(
            self.board, TARGET_SID, delivery_job_id=delivery['job_id'], now=140.0,
        )
        self.assertTrue(done['settled'])
        self.assertFalse(done['blocked'])
        self.assertEqual(done['state'], 'settled')

    def test_child_watch_keeps_parent_waiting_and_paused_error_wakes(self):
        child = schedule_store.create_job({
            'name': '目标自有守望', 'job_kind': 'async_watch', 'schedule_kind': 'once', 'delay_seconds': 60,
            'target_kind': 'session_followup',
            'target_config': {'session_id': TARGET_SID, 'prompt': '续跑'},
        }, now=100.0)
        waiting = session_settlement.evaluate_session_settlement(self.board, TARGET_SID, now=200.0)
        self.assertFalse(waiting['settled'])
        self.assertEqual(waiting['state'], 'child_watch_active')
        self.assertEqual(waiting['active_child_watches'], [child['job_id']])

        schedule_store.pause_job(child['job_id'], reason='探针失败', is_error=True)
        blocked = session_settlement.evaluate_session_settlement(self.board, TARGET_SID, now=200.0)
        self.assertTrue(blocked['settled'])
        self.assertTrue(blocked['blocked'])
        self.assertEqual(blocked['state'], 'child_watch_paused')


class NativeSessionWatchAndMigrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(paths, 'DATA_DIR', Path(self.tmp)))
        self.board = FakeBoard(self.tmp)
        self.board.sessions[CALLER_SID] = {'session_id': CALLER_SID, 'status': 'idle', 'provider': 'codex', 'updated_at': 100.0}
        self.board.sessions[TARGET_SID] = {'session_id': TARGET_SID, 'status': 'running', 'provider': 'codex', 'updated_at': 100.0}
        self.wt_state = {
            'has_worktree': False, 'merge_running': False, 'deploy_running': False, 'deploy_completed': False,
            'callback_active': False, 'callback_state': None, 'deploy_state': None, 'handoff_waiting': False,
            'integration_busy': False, 'integration_blocked': False, 'integration_settled': True,
            'last_updated_at': 0.0,
        }
        self.enterContext(patch.object(worktree_handlers, 'worktree_integration_state',
                                       side_effect=lambda *a, **kw: dict(self.wt_state)))

    def test_v3_database_migrates_to_v4_and_accepts_session_watch(self):
        db = Path(self.tmp) / 'schedules.sqlite3'
        legacy_schema = schedule_store._SCHEMA.replace(
            "('session_followup', 'new_session', 'script_check', 'session_watch')",
            "('session_followup', 'new_session', 'script_check')",
        )
        with sqlite3.connect(db) as conn:
            conn.executescript(legacy_schema + schedule_store._WATCH_SCHEMA)
            conn.execute('ALTER TABLE schedule_watch_chains ADD COLUMN last_stage_sig TEXT')
            conn.execute('ALTER TABLE schedule_watch_chains ADD COLUMN stalled_wakeups INTEGER NOT NULL DEFAULT 0')
            conn.execute("""
                INSERT INTO schedule_jobs (
                    job_id, name, enabled, status, schedule_kind, run_at, timezone,
                    misfire_policy, misfire_grace_seconds, overlap_policy,
                    target_kind, target_config_json, notify_policy, max_consecutive_failures,
                    created_at, updated_at, job_kind
                ) VALUES (
                    'sched_aaaaaaaaaaaa', 'legacy', 1, 'active', 'once', 200.0, 'Asia/Shanghai',
                    'run_once', 86400, 'queue', 'session_followup',
                    '{"session_id": "11111111-1111-4111-8111-111111111111", "prompt": "hi"}',
                    'always', 3, 100.0, 100.0, 'schedule'
                )
            """)
            conn.execute("""
                INSERT INTO schedule_runs (
                    run_id, job_id, scheduled_for, trigger_source, idempotency_key, status, started_at
                ) VALUES (
                    'srun_1111111111111111', 'sched_aaaaaaaaaaaa', 200.0, 'manual', 'k1', 'succeeded', 100.0
                )
            """)
            conn.execute('PRAGMA user_version=3')

        created = schedule_store.create_job({
            'name': '等待知微收口',
            'job_kind': 'async_watch',
            'target_kind': 'session_watch',
            'target_config': {
                'watch_session_id': TARGET_SID,
                'settle_seconds': 10,
                'escalate_target': {
                    'target_kind': 'session_followup',
                    'target_config': {'session_id': CALLER_SID, 'prompt': '读取回执并终验'},
                },
            },
        }, now=100.0)
        self.assertEqual(created['target_kind'], 'session_watch')
        self.assertEqual(created['interval_seconds'], 30)
        self.assertEqual(schedule_store.get_job('sched_aaaaaaaaaaaa')['name'], 'legacy')
        self.assertEqual(schedule_store.get_run('srun_1111111111111111')['status'], 'succeeded')
        with sqlite3.connect(db) as conn:
            self.assertEqual(conn.execute('PRAGMA user_version').fetchone()[0], 5)
            self.assertEqual(conn.execute('PRAGMA foreign_key_check').fetchall(), [])

    def test_rejects_self_watch(self):
        with self.assertRaisesRegex(schedule_store.ScheduleValidationError, '不能与原会话相同'):
            schedule_store.create_job({
                'name': '自守望', 'job_kind': 'async_watch', 'target_kind': 'session_watch',
                'target_config': {
                    'watch_session_id': CALLER_SID,
                    'escalate_target': {
                        'target_kind': 'session_followup',
                        'target_config': {'session_id': CALLER_SID, 'prompt': '续跑'},
                    },
                },
            })

    def test_engine_session_watch_waits_then_wakes_on_settlement(self):
        now = [100.0]
        engine = schedule_engine.ScheduleEngine(self.board, clock=lambda: now[0])
        self.addCleanup(engine.stop)
        captured = []
        self.enterContext(patch.object(
            engine, '_start_host',
            side_effect=lambda entry, sid, provider, config, prompt, *args: (captured.append(('session_followup', dict(config, prompt=prompt), 0)), True)[1],
        ))
        self.enterContext(patch.object(schedule_engine, 'bound_worktree', return_value=None))
        self.enterContext(patch.object(engine, '_queue_callback', side_effect=lambda entry, cb: cb(entry)))

        job = schedule_store.create_job({
            'name': '等待知微收口', 'job_kind': 'async_watch', 'target_kind': 'session_watch',
            'target_config': {
                'watch_session_id': TARGET_SID, 'settle_seconds': 10,
                'escalate_target': {
                    'target_kind': 'session_followup',
                    'target_config': {'session_id': CALLER_SID, 'prompt': '读取回执'},
                },
            },
        }, now=now[0])

        # Check 1: target still running -> wait (no wakeup).
        now[0] = 130.0
        run1 = schedule_store.create_manual_run(job['job_id'], now=now[0])
        engine._execute(schedule_engine._Execution(schedule_store.get_job(job['job_id']), run1), False, False)
        self.assertEqual(schedule_store.get_run(run1['run_id'])['status'], 'succeeded')
        self.assertEqual(len(captured), 0)

        # Check 2: target finishes + deploy settled + callback dispatched -> wakes immediately after settle grace.
        self.board.sessions[TARGET_SID].update(status='idle', updated_at=140.0)
        self.wt_state.update(has_worktree=True, deploy_state='completed', deploy_completed=True,
                             callback_state='dispatched', callback_active=False, integration_busy=False,
                             integration_settled=True, last_updated_at=140.0)
        now[0] = 160.0
        run2 = schedule_store.create_manual_run(job['job_id'], now=now[0])
        engine._execute(schedule_engine._Execution(schedule_store.get_job(job['job_id']), run2), False, False)
        self.assertEqual(len(captured), 1)
        kind, cfg, _ = captured[0]
        self.assertEqual(kind, 'session_followup')
        self.assertEqual(cfg['session_id'], CALLER_SID)
        self.assertIn(TARGET_SID, cfg['prompt'])
        self.assertEqual(schedule_store.get_job(job['job_id'])['status'], 'completed')

    def test_cli_watch_session_builds_expected_payload(self):
        args = CLI.parser().parse_args([
            'watch', '--name', '等知微', '--session-id', CALLER_SID,
            '--watch-session', TARGET_SID, '--delivery-job-id', 'sched_1234567890ab',
            '--prompt', '读取回执并终验',
        ])
        method, path, payload = CLI.command_request(args)
        self.assertEqual((method, path), ('POST', '/api/schedules'))
        self.assertEqual((payload['job_kind'], payload['target_kind'], payload['schedule_kind']),
                         ('async_watch', 'session_watch', 'interval'))
        self.assertEqual(payload['interval_seconds'], 30)
        self.assertTrue(payload['preflight'])
        self.assertEqual(payload['target_config']['watch_session_id'], TARGET_SID)
        self.assertEqual(payload['target_config']['delivery_job_id'], 'sched_1234567890ab')
        self.assertEqual(payload['target_config']['escalate_target']['target_config']['session_id'], CALLER_SID)
        self.assertEqual(payload['watch_meta']['external_ids'], [TARGET_SID, 'sched_1234567890ab'])


class StagnantPredicateWatchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(paths, 'DATA_DIR', Path(self.tmp)))
        self.board = FakeBoard(self.tmp)
        self.board.sessions[CALLER_SID] = {'session_id': CALLER_SID, 'status': 'idle', 'provider': 'codex', 'cwd': self.tmp}

    def _watch_job(self, stdout_line, now):
        script = f'import sys; print({stdout_line!r}); sys.exit(1)\n'
        return schedule_store.create_job({
            'name': '自定义布尔守望', 'job_kind': 'async_watch', 'target_kind': 'script_check',
            'schedule_kind': 'interval', 'interval_seconds': 120,
            'script_content': script,
            'target_config': {
                'script_type': 'py', 'condition': 'exit_zero',
                'escalate_target': {
                    'target_kind': 'session_followup',
                    'target_config': {'session_id': CALLER_SID, 'prompt': '核查进展'},
                },
            },
        }, now=now)

    def test_stagnant_buggy_script_wakes_caller_instead_of_spinning_forever(self):
        now = [1000.0]
        judge = Mock(return_value={'ok': True, 'verdict': 'terminal', 'reason': '目标会话已处于 idle 且无活跃任务，疑因脚本误判未触发'})
        engine = schedule_engine.ScheduleEngine(self.board, clock=lambda: now[0], observation_judge=judge)
        self.addCleanup(engine.stop)
        woke = []
        self.enterContext(patch.object(
            engine, '_start_host',
            side_effect=lambda entry, sid, provider, config, prompt, *args: (woke.append(prompt), True)[1],
        ))
        self.enterContext(patch.object(schedule_engine, 'bound_worktree', return_value=None))
        self.enterContext(patch.object(engine, '_queue_callback', side_effect=lambda entry, cb: cb(entry)))

        payload = '{"status":"idle","total":868,"active_jobs":[],"handoff_busy":true,"trigger":false}'
        job = self._watch_job(payload, now[0])
        for step in range(watch_observer.STAGNANT_CHECK_THRESHOLD):
            now[0] = 1000.0 + (step + 1) * 120.0
            run = schedule_store.create_manual_run(job['job_id'], now=now[0])
            engine._execute(schedule_engine._Execution(schedule_store.get_job(job['job_id']), run), False, False)
        self.assertEqual(judge.call_count, 1)
        self.assertEqual(len(woke), 1)
        self.assertIn('stagnant_terminal', woke[0])
        self.assertEqual(schedule_store.get_job(job['job_id'])['status'], 'completed')

    def test_stagnant_legitimate_running_job_is_cached_with_zero_false_wakeups(self):
        now = [1000.0]
        judge = Mock(return_value={'ok': True, 'verdict': 'running', 'reason': '离线作业仍在执行'})
        engine = schedule_engine.ScheduleEngine(self.board, clock=lambda: now[0], observation_judge=judge)
        self.addCleanup(engine.stop)
        woke = []
        self.enterContext(patch.object(
            engine, '_session',
            side_effect=lambda entry, kind, config, depth, **kw: (woke.append(config['prompt']), {'status': 'succeeded'})[1],
        ))
        self.enterContext(patch.object(schedule_engine, 'bound_worktree', return_value=None))
        self.enterContext(patch.object(engine, '_queue_callback', side_effect=lambda entry, cb: cb(entry)))

        job = self._watch_job('RUNNING', now[0])
        for step in range(watch_observer.STAGNANT_CHECK_THRESHOLD + 5):
            now[0] = 1000.0 + (step + 1) * 120.0
            run = schedule_store.create_manual_run(job['job_id'], now=now[0])
            engine._execute(schedule_engine._Execution(schedule_store.get_job(job['job_id']), run), False, False)
        # Judge called only once for the verified running hash, never again, and zero false wakeups!
        self.assertEqual(judge.call_count, 1)
        self.assertEqual(len(woke), 0)
        self.assertEqual(schedule_store.get_job(job['job_id'])['status'], 'active')


class CrossSessionDepthRuleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(paths, 'DATA_DIR', Path(self.tmp)))
        self.board = FakeBoard(self.tmp)

    def test_watch_wakeup_allows_one_shot_peer_dispatch_but_blocks_self_and_bounce(self):
        parent_watch = schedule_store.create_job({
            'name': '多轮守望', 'job_kind': 'async_watch', 'schedule_kind': 'once', 'delay_seconds': 30,
            'spawn_depth': 3,
            'target_kind': 'session_followup',
            'target_config': {'session_id': CALLER_SID, 'prompt': '继续检查'},
        }, now=100.0)
        watch_run = schedule_store.create_manual_run(parent_watch['job_id'], now=100.0)
        schedule_store.update_run(watch_run['run_id'], target_session_id=CALLER_SID, request_id='req-watch')
        self.board.followups[CALLER_SID] = {'client_request_id': 'req-watch'}

        # 1. Peer one-shot session_followup is allowed at depth 1 (even though watch is depth 3!).
        peer_payload = {
            'name': '派单给知微', 'schedule_kind': 'once', 'delay_seconds': 5,
            'target_kind': 'session_followup',
            'target_config': {'session_id': TARGET_SID, 'prompt': '触发重部署'},
            'created_by_session_id': CALLER_SID,
        }
        lineage = schedule_handlers._inherit_spawn_depth(peer_payload, self.board)
        self.assertEqual(peer_payload['spawn_depth'], 1)
        self.assertEqual(peer_payload['root_run_id'], parent_watch['root_run_id'])
        peer_job = schedule_store.create_job(peer_payload, now=100.0, **lineage)
        self.assertEqual(peer_job['spawn_depth'], 1)

        # 2. Self-targeted one-shot session_followup from deep watch is STILL blocked (must use async_watch).
        self_payload = {
            'name': '自发定时', 'schedule_kind': 'once', 'delay_seconds': 5,
            'target_kind': 'session_followup',
            'target_config': {'session_id': CALLER_SID, 'prompt': '自循环'},
            'created_by_session_id': CALLER_SID,
        }
        schedule_handlers._inherit_spawn_depth(self_payload, self.board)
        self.assertEqual(self_payload['spawn_depth'], 4)
        with self.assertRaisesRegex(schedule_store.ScheduleValidationError, '2 层'):
            schedule_store.create_job(self_payload, now=100.0)

        # 3. Peer receiving the once dispatch (job_kind='schedule', depth=1) CANNOT bounce back another schedule!
        peer_run = schedule_store.create_manual_run(peer_job['job_id'], now=105.0)
        schedule_store.update_run(peer_run['run_id'], target_session_id=TARGET_SID, request_id='req-peer')
        self.board.followups[TARGET_SID] = {'client_request_id': 'req-peer'}
        bounce_payload = {
            'name': '反弹派单', 'schedule_kind': 'once', 'delay_seconds': 5,
            'target_kind': 'session_followup',
            'target_config': {'session_id': THIRD_SID, 'prompt': '反弹'},
            'created_by_session_id': TARGET_SID,
        }
        schedule_handlers._inherit_spawn_depth(bounce_payload, self.board)
        self.assertEqual(bounce_payload['spawn_depth'], 2)
        with self.assertRaisesRegex(schedule_store.ScheduleValidationError, '2 层'):
            schedule_store.create_job(bounce_payload, now=105.0)


if __name__ == '__main__':
    unittest.main()
