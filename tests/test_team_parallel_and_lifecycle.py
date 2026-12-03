"""Tests for Workstream 1B:
1. `turn_start_seq` & `final_gate_state` preservation across service restart + retry.
2. Parallel fan-out for non-conflicting multi-delegations, `active_roles`, partial pauses,
   convergence guard ordering, and multi-worker `interrupt_team_session`.
3. Layered `session_policy` (`auto` / `reuse` / `fresh`), `fresh="true"` delegate attribute,
   and `reuse_within_turn` cross-turn high-context rotation.
4. Human-precondition acceptance tiering (`requires_human`), SQLite migration, `final_gate`
   prompt inclusion, and non-destructive `lead` prompt v4 migration.
"""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
from threading import Barrier, Event, Lock
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

import confirmation_gate
import followup_outbox
import session_hosts
from tatai import paths
from tatai.core import board as core_board
from tatai.core import final_gate, team_orchestrator, teams
from tatai.web import handler as web_handler


def _wait_until(predicate, timeout=6.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.025)
    return bool(predicate())


class TeamParallelAndLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.data = self.root / 'data'
        self.workspace = self.root / 'workspace'
        self.data.mkdir(parents=True)
        self.workspace.mkdir(parents=True)
        self.patches = [
            patch.object(final_gate, 'evaluate', return_value={
                'verdict': 'PASS', 'summary': '默认门禁通过', 'hard_issues': [], 'item_updates': [],
            }),
            patch.object(paths, 'DATA_DIR', self.data),
            patch.object(paths, 'READ_MARKERS_FILE', self.data / 'read-markers.json'),
            patch.object(paths, 'ARCHIVED_FILE', self.data / 'archived.json'),
            patch.object(paths, 'FOLLOWUP_REQUESTS_FILE', self.data / 'followup-requests.json'),
            patch.object(paths, 'CREATED_THREADS_FILE', self.data / 'created-threads.json'),
            patch.object(paths, 'UPLOADS_DIR', self.data / 'uploads'),
            patch.object(session_hosts, 'DATA_DIR', self.data),
            patch.object(session_hosts, 'DB', self.data / 'session-hosts.sqlite3'),
            patch.object(confirmation_gate, 'DATA_DIR', self.data),
            patch.object(confirmation_gate, 'SETTINGS_FILE', self.data / 'confirmation-settings.json'),
            patch.object(confirmation_gate, 'PENDING_FILE', self.data / 'confirmation-pending.json'),
            patch.object(confirmation_gate, 'LOCK_FILE', self.data / '.confirmation.lock'),
        ]
        for p in self.patches:
            p.start()
        followup_outbox._bump_cache()
        teams._invalidate_cache()
        self.board = core_board.Board(('127.0.0.1', 0), web_handler.Handler)
        self.board.available_models = Mock(return_value=[])

    def tearDown(self):
        self.board.server_close()
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def _init_session(self, sid, cfg=None):
        now = time.time()
        self.board.sessions[sid] = {
            'session_id': sid,
            'provider': 'antigravity',
            'is_team_root': True,
            'title': '1B 测试会话',
            'cwd': str(self.workspace),
            'project_name': 'workspace',
            'created_at': now,
            'updated_at': now,
            'last_activity_at': now,
            'status': 'completed',
            'observed_by_board': True,
        }
        cfg = cfg or teams.daily_dev_preset()
        teams.enable_team_session(sid, cfg, data_dir=self.data)
        return cfg

    # ----- 1. Service restart + retry `turn_start_seq` & `final_gate_state` preservation -----

    def test_restart_and_retry_preserves_turn_start_seq_and_gate_reject_round(self):
        sid = '1b000001-0000-4000-8000-000000000001'
        cfg = teams.daily_dev_preset()
        cfg['final_gate']['max_rejections'] = 2
        self._init_session(sid, cfg)

        # Simulate Turn 1 already completed earlier so ledger has prior entries.
        teams.append_ledger_entry(sid, 'user', '旧需求')
        teams.append_ledger_entry(sid, 'role_reply', '旧回执', role_id='coder')

        # Turn 2 begins at user_seq, produces pre-restart coder/ops receipts AND a gate rejection (round 1),
        # then Tower crashes mid-turn while running.
        user_seq = teams.append_ledger_entry(sid, 'user', '请完成新接口开发并跑通全链路')
        teams.append_ledger_entry(
            sid, 'role_reply', '已修改接口源码', role_id='coder',
            meta={'permission_mode': 'write', 'changed_files': ['api.py']},
        )
        teams.append_ledger_entry(
            sid, 'role_reply', '全链路回测耗时 18 秒，3/3 通过', role_id='ops',
            meta={'permission_mode': 'standard', 'changed_files': []},
        )
        teams.append_ledger_entry(
            sid, 'gate', '终验门禁拦截打回',
            meta={'gate_verdict': 'REJECT', 'round': 1},
        )
        teams.update_team_state(
            sid,
            status='running',
            turn_id='team_req_crashed',
            turn_start_seq=user_seq,
            last_user_prompt='请完成新接口开发并跑通全链路',
            active_role_id='lead',
            active_roles=[{'role_id': 'lead', 'worker_sid': None}],
            final_gate_state={'status': 'reject', 'round': 1, 'gate_verdict': 'REJECT', 'summary': '待补齐'},
        )
        self.board.sessions[sid]['status'] = 'running'

        self.assertEqual(team_orchestrator.reconcile_interrupted_team_sessions(self.board), 1)
        st_failed = teams.get_team_session(sid)['state']
        self.assertEqual(st_failed['status'], 'failed')
        self.assertEqual(st_failed['active_roles'], [])
        self.assertEqual(st_failed['turn_start_seq'], user_seq)
        self.assertEqual(st_failed['final_gate_state']['status'], 'reject')

        seen_gate_calls = []

        def fake_gate(target, cwd, **kwargs):
            seen_gate_calls.append(kwargs)
            return {'verdict': 'PASS', 'summary': '核对到重启前回执', 'hard_issues': [], 'item_updates': []}

        def fake_exec(role, full_prompt, instruction):
            if role['id'] == 'lead':
                return ('已核实接口与全链路回测结果，交付完成。', sid)
            return ('ok', None)

        handler = SimpleNamespace(
            server=self.board,
            read_browser_json=Mock(return_value={'action': 'retry'}),
            send_json=Mock(),
        )
        orig_start = team_orchestrator.start_team_turn
        with patch.object(final_gate, 'evaluate', side_effect=fake_gate), \
             patch.object(
                 team_orchestrator,
                 'start_team_turn',
                 side_effect=lambda *a, **kw: orig_start(*a, worker_executor=fake_exec, **kw),
             ):
            web_handler.Handler.handle_session_team_action(handler, sid)
            status_code, resp = handler.send_json.call_args.args
            self.assertEqual(status_code, 202, resp)
            self.assertTrue(_wait_until(
                lambda: (teams.public_session_info(sid, data_dir=self.data) or {}).get('status') == 'idle'
                and not team_orchestrator.is_team_run_active(sid)
            ))

        self.assertEqual(len(seen_gate_calls), 1)
        receipts = seen_gate_calls[0]['receipts']
        self.assertEqual([r['role'] for r in receipts], ['coder', 'ops'])
        self.assertIn('全链路回测耗时 18 秒', receipts[1]['reply'])
        # Gate round continued from previous reject round (1 -> 2), not reset to 1!
        gate_entries = [e for e in teams.list_ledger_entries(sid) if e['entry_kind'] == 'gate']
        self.assertEqual(gate_entries[-1]['meta']['round'], 2)
        self.assertEqual(teams.get_team_session(sid)['state']['turn_start_seq'], user_seq)

    def test_retry_without_saved_turn_start_seq_scans_latest_user_entry(self):
        sid = '1b000002-0000-4000-8000-000000000002'
        self._init_session(sid)
        teams.append_ledger_entry(sid, 'role_reply', '更早无关记录', role_id='coder')
        user_seq = teams.append_ledger_entry(sid, 'user', '执行并验收')
        teams.append_ledger_entry(
            sid, 'role_reply', '重启前的真实测试回执', role_id='ops',
            meta={'permission_mode': 'standard', 'changed_files': []},
        )
        # Simulate missing turn_start_seq in persisted state (legacy/corrupted)
        teams.update_team_state(sid, status='failed', turn_start_seq=None, last_user_prompt='执行并验收')

        seen_receipts = []

        def fake_gate(target, cwd, **kwargs):
            seen_receipts.extend(kwargs['receipts'])
            return {'verdict': 'PASS', 'summary': 'ok', 'hard_issues': [], 'item_updates': []}

        with patch.object(final_gate, 'evaluate', side_effect=fake_gate):
            team_orchestrator.start_team_turn(
                self.board,
                sid,
                prompt='执行并验收',
                record_user_entry=False,
                worker_executor=lambda role, *_: ('已汇总交付完成', sid),
            )
            self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))

        self.assertEqual([r['role'] for r in seen_receipts], ['ops'])
        self.assertEqual(teams.get_team_session(sid)['state']['turn_start_seq'], user_seq)

    # ----- 2. Parallel fan-out, active_roles, partial pause, serial write & interrupt -----

    def test_parallel_non_write_delegations_overlap_order_and_active_roles(self):
        sid = '1b000003-0000-4000-8000-000000000003'
        cfg = teams.daily_dev_preset()
        cfg['final_gate']['enabled'] = False
        self._init_session(sid, cfg)

        barrier = Barrier(3, timeout=3.0)
        lead_calls = {'n': 0}
        observed_active = {}
        active_lock = Lock()
        lead_second_prompt = {}

        def fake_exec(role, full_prompt, instruction):
            rid = role['id']
            if rid == 'lead':
                lead_calls['n'] += 1
                if lead_calls['n'] == 1:
                    return (
                        '并发调研与核查：\n'
                        '<tower-delegate to="researcher">摸底代码结构</tower-delegate>\n'
                        '<tower-delegate to="reviewer">审阅模块边界</tower-delegate>\n'
                        '<tower-delegate to="ops">检查服务状态</tower-delegate>',
                        sid,
                    )
                lead_second_prompt['text'] = instruction
                return ('已汇总三路并发结果', sid)

            # Force true concurrent overlap across researcher, reviewer, ops
            barrier.wait()
            pub = teams.public_session_info(sid, data_dir=self.data)
            with active_lock:
                observed_active[rid] = (
                    [slot['role_id'] for slot in pub['active_roles']],
                    pub['active_role_id'],
                )
            # Make researcher finish slowest so deterministic ordering is actively tested
            delays = {'ops': 0.01, 'reviewer': 0.04, 'researcher': 0.08}
            time.sleep(delays[rid])
            return (f'{rid} 完成输出', f'worker-{rid}-1')

        team_orchestrator.start_team_turn(self.board, sid, prompt='请并行排查', worker_executor=fake_exec)
        self.assertTrue(_wait_until(
            lambda: (teams.public_session_info(sid, data_dir=self.data) or {}).get('status') == 'idle'
            and not team_orchestrator.is_team_run_active(sid)
        ))

        # All 3 sibling roles appeared concurrently in active_roles, with head kept as active_role_id
        for rid in ('researcher', 'reviewer', 'ops'):
            roles_seen, head_id = observed_active[rid]
            self.assertEqual(roles_seen, ['researcher', 'reviewer', 'ops'])
            self.assertEqual(head_id, 'researcher')

        # Feedback assembled strictly in original delegation order despite staggered finish times
        fb = lead_second_prompt['text']
        self.assertLess(fb.index('@researcher'), fb.index('@reviewer'))
        self.assertLess(fb.index('@reviewer'), fb.index('@ops'))

        # Handoffs logged before execution with parallel metadata; replies committed in original order
        entries = teams.list_ledger_entries(sid)
        handoffs = [e['meta'] for e in entries if e['entry_kind'] == 'handoff' and e['meta'].get('to_mention') != 'lead']
        self.assertEqual([h['to_mention'] for h in handoffs], ['researcher', 'reviewer', 'ops'])
        batch_ids = {h.get('parallel_batch_id') for h in handoffs}
        self.assertEqual(len(batch_ids), 1)
        self.assertTrue(all(h.get('parallel_size') == 3 for h in handoffs))
        replies = [e['role_id'] for e in entries if e['entry_kind'] == 'role_reply' and e['role_id'] != 'lead']
        self.assertEqual(replies, ['researcher', 'reviewer', 'ops'])
        pub_done = teams.public_session_info(sid, data_dir=self.data)
        self.assertEqual(pub_done['hop_count'], 3)
        self.assertEqual(pub_done['active_roles'], [])

    def test_parallel_batching_respects_write_roles_duplicates_caps_and_cycle_guard(self):
        sid = '1b000004-0000-4000-8000-000000000004'
        cfg = teams.daily_dev_preset()
        cfg['final_gate']['enabled'] = False
        cfg['max_role_cycles'] = 2
        cfg['max_hops'] = 20
        self._init_session(sid, cfg)

        lead_calls = {'n': 0}
        inflight = set()
        inflight_lock = Lock()
        max_seen_concurrent = {'n': 0}
        coder_overlap = {'hit': False}

        def fake_exec(role, full_prompt, instruction):
            rid = role['id']
            if rid == 'lead':
                lead_calls['n'] += 1
                if lead_calls['n'] == 1:
                    # Batching check:
                    # 0:researcher + 1:ops -> parallel(2)
                    # 2:ops (duplicate with 1) -> stops batch 1; starts batch 2 with 3:qa -> parallel(2)
                    # 4:coder (write) -> serial!
                    # 5:reviewer -> serial!
                    return (
                        '<tower-delegate to="researcher">r1</tower-delegate>\n'
                        '<tower-delegate to="ops">o1</tower-delegate>\n'
                        '<tower-delegate to="ops">o2</tower-delegate>\n'
                        '<tower-delegate to="qa">q1</tower-delegate>\n'
                        '<tower-delegate to="coder">c1</tower-delegate>\n'
                        '<tower-delegate to="reviewer">rev1</tower-delegate>',
                        sid,
                    )
                if lead_calls['n'] == 2:
                    # ops already ran 2 times (at limit 2): researcher should run first, then convergence_guard on ops!
                    return (
                        '<tower-delegate to="researcher">r2</tower-delegate>\n'
                        '<tower-delegate to="ops">o3</tower-delegate>\n'
                        '<tower-delegate to="qa">q2</tower-delegate>',
                        sid,
                    )
                return ('最终收口完成', sid)

            with inflight_lock:
                if rid == 'coder' and inflight:
                    coder_overlap['hit'] = True
                if rid in inflight:
                    raise AssertionError(f'duplicate concurrent execution of {rid}')
                inflight.add(rid)
                max_seen_concurrent['n'] = max(max_seen_concurrent['n'], len(inflight))
            try:
                time.sleep(0.03)
                return (f'{rid} done', f'w-{rid}')
            finally:
                with inflight_lock:
                    inflight.discard(rid)

        team_orchestrator.start_team_turn(self.board, sid, prompt='混合批处理测试', worker_executor=fake_exec)
        self.assertTrue(_wait_until(
            lambda: (teams.public_session_info(sid, data_dir=self.data) or {}).get('status') == 'paused_checkpoint'
            and not team_orchestrator.is_team_run_active(sid)
        ))
        self.assertFalse(coder_overlap['hit'])
        self.assertEqual(max_seen_concurrent['n'], 2)
        pub_paused = teams.public_session_info(sid, data_dir=self.data)
        self.assertEqual(pub_paused['checkpoint']['kind'], 'convergence_guard')
        self.assertEqual(pub_paused['checkpoint']['next_role_id'], 'ops')
        # researcher (r2) completed before convergence_guard halted on ops, and qa (q2) stayed remaining!
        self.assertEqual(len(pub_paused['checkpoint']['dynamic_feedback_blocks']), 1)
        self.assertIn('@researcher', pub_paused['checkpoint']['dynamic_feedback_blocks'][0])
        self.assertEqual([d['role_id'] for d in pub_paused['checkpoint']['dynamic_remaining_delegations']], ['qa'])

        # Resume from convergence_guard -> finishes ops (o3) + qa (q2) -> lead summarizes
        team_orchestrator.start_team_turn(self.board, sid, prompt='', resume_checkpoint=True, worker_executor=fake_exec)
        self.assertTrue(_wait_until(
            lambda: (teams.public_session_info(sid, data_dir=self.data) or {}).get('status') == 'idle'
            and not team_orchestrator.is_team_run_active(sid)
        ))

    def test_parallel_partial_harness_pause_preserves_completed_siblings(self):
        sid = '1b000005-0000-4000-8000-000000000005'
        cfg = teams.daily_dev_preset()
        cfg['final_gate']['enabled'] = False
        self._init_session(sid, cfg)

        app_connected = {'ok': False}
        calls = []
        calls_lock = Lock()
        lead_final_prompt = {}

        def fake_exec(role, full_prompt, instruction):
            with calls_lock:
                calls.append(role['id'])
            if role['id'] == 'lead':
                if '执行反馈' not in instruction:
                    return (
                        '<tower-delegate to="researcher">摸底</tower-delegate>\n'
                        '<tower-delegate to="operator">实机点击</tower-delegate>\n'
                        '<tower-delegate to="qa">手机核验</tower-delegate>\n'
                        '<tower-delegate to="coder">后续编码</tower-delegate>',
                        sid,
                    )
                lead_final_prompt['text'] = instruction
                return ('已收齐四路结果并结单', sid)
            if role['id'] == 'operator' and not app_connected['ok']:
                time.sleep(0.03)
                raise team_orchestrator._HarnessUnavailablePause(
                    role=role, host='codex', reason='Codex App 离线', can_fallback_cli=True,
                )
            time.sleep(0.02)
            return (f"{role['id']} 完整回执", f"ws-{role['id']}")

        team_orchestrator.start_team_turn(self.board, sid, prompt='并发部分暂停', worker_executor=fake_exec)
        self.assertTrue(_wait_until(
            lambda: (teams.public_session_info(sid, data_dir=self.data) or {}).get('status') == 'paused_checkpoint'
            and not team_orchestrator.is_team_run_active(sid)
        ))

        pub = teams.public_session_info(sid, data_dir=self.data)
        cp = pub['checkpoint']
        self.assertEqual(cp['kind'], 'harness_unavailable')
        self.assertEqual(cp['blocked_role_id'], 'operator')
        self.assertEqual(pub['active_roles'], [])
        # Completed siblings (researcher & qa) preserved in order; unlaunched coder stays remaining!
        self.assertEqual(len(cp['dynamic_feedback_blocks']), 2)
        self.assertIn('researcher 完整回执', cp['dynamic_feedback_blocks'][0])
        self.assertIn('qa 完整回执', cp['dynamic_feedback_blocks'][1])
        self.assertEqual([d['role_id'] for d in cp['dynamic_remaining_delegations']], ['coder'])
        self.assertEqual(pub['hop_count'], 3)  # researcher + operator + qa logged before launch

        # Connect and resume -> runs operator (no duplicate run of researcher/qa!), then coder, then lead
        app_connected['ok'] = True
        team_orchestrator.start_team_turn(self.board, sid, prompt='', resume_checkpoint=True, worker_executor=fake_exec)
        self.assertTrue(_wait_until(
            lambda: (teams.public_session_info(sid, data_dir=self.data) or {}).get('status') == 'idle'
            and not team_orchestrator.is_team_run_active(sid)
        ))
        self.assertEqual(calls.count('researcher'), 1)
        self.assertEqual(calls.count('qa'), 1)
        self.assertEqual(calls.count('coder'), 1)
        self.assertEqual(teams.public_session_info(sid, data_dir=self.data)['hop_count'], 4)
        for token in ('researcher 完整回执', 'qa 完整回执', 'operator 完整回执', 'coder 完整回执'):
            self.assertIn(token, lead_final_prompt['text'])

    def test_interrupt_team_session_interrupts_all_active_parallel_workers(self):
        sid = '1b000006-0000-4000-8000-000000000006'
        self._init_session(sid)
        b1, b2, b3 = Mock(), Mock(), Mock()
        with self.board.lock:
            self.board.sessions['w-agy'] = {'session_id': 'w-agy', 'provider': 'antigravity'}
            self.board.sessions['w-claude'] = {'session_id': 'w-claude', 'provider': 'claude'}
            self.board.sessions['w-codex'] = {'session_id': 'w-codex', 'provider': 'codex', 'turn_id': 'turn-c1'}
            self.board.followups['w-agy'] = {'bridge': b1}
            self.board.followups['w-claude'] = {'bridge': b2}
            self.board.followups['w-codex'] = {'bridge': b3}
        teams.update_team_state(
            sid,
            status='running',
            active_role_id='researcher',
            active_worker_sid='w-agy',
            active_roles=[
                {'role_id': 'researcher', 'worker_sid': 'w-agy'},
                {'role_id': 'ops', 'worker_sid': 'w-claude'},
                {'role_id': 'qa', 'worker_sid': 'w-codex'},
            ],
        )
        with patch.object(team_orchestrator, 'mark_claude_stopped') as claude_stop, \
             patch.object(team_orchestrator, 'interrupt_app_turn') as codex_stop:
            res = team_orchestrator.interrupt_team_session(self.board, sid)
        self.assertTrue(res['ok'])
        b1.interrupt.assert_called_once_with()
        b2.interrupt.assert_called_once_with()
        b3.interrupt.assert_called_once_with()
        claude_stop.assert_called_once_with('w-claude')
        codex_stop.assert_called_once_with('w-codex', 'turn-c1')
        self.assertIn('w-agy', team_orchestrator.antigravity_stops(self.board))
        st = teams.get_team_session(sid)['state']
        self.assertEqual(st['status'], 'stopped')
        self.assertEqual(st['active_roles'], [])
        self.assertIsNone(st['active_worker_sid'])

    def test_parallel_role_slot_preserves_per_worker_baseline_when_head_finishes_first(self):
        import concurrent.futures

        sid = '1b000010-0000-4000-8000-000000000010'
        cfg = teams.daily_dev_preset()
        cfg['final_gate']['enabled'] = False
        self._init_session(sid, cfg)

        by_id = {r['id']: r for r in cfg['roles']}
        role_a = by_id['researcher']
        role_b = by_id['ops']
        state_lock = Lock()
        both_launched = Barrier(2, timeout=3.0)
        a_finished = Event()

        def fake_agy_launcher(board, root_sid, role, cwd, full_prompt, clean_prompt, image_paths, existing_worker, **kw):
            return 'w-role-a', 0, 'cli'

        def fake_codex_launcher(board, root_sid, role, cwd, full_prompt, clean_prompt, image_paths, existing_worker, **kw):
            return 'w-role-b', 42, 'cli'

        def fake_await(board, root_sid, worker_sid, baseline, stop_event, **kw):
            both_launched.wait()
            if worker_sid == 'w-role-a':
                return 'roleA 完成'
            self.assertTrue(a_finished.wait(timeout=3.0))
            st_mid = teams.get_team_session(root_sid, data_dir=self.data)['state']
            self.assertEqual(st_mid['active_role_id'], 'ops')
            self.assertEqual(st_mid['active_worker_sid'], 'w-role-b')
            self.assertEqual(st_mid['active_worker_baseline'], 42)
            self.assertEqual([s['role_id'] for s in st_mid['active_roles']], ['ops'])
            self.assertEqual(st_mid['active_roles'][0]['worker_baseline'], 42)
            return 'roleB 完成'

        batch_slots = [
            team_orchestrator._make_active_role_slot(role_a, harness='cli', worker_sid=None, brief='调研'),
            team_orchestrator._make_active_role_slot(role_b, harness='cli', worker_sid=None, brief='运维'),
        ]
        teams.update_team_state(
            sid,
            status='running',
            active_roles=batch_slots,
            **team_orchestrator._head_fields_from_slots(batch_slots),
        )

        def run_a():
            try:
                return team_orchestrator._execute_role_step(
                    self.board, sid, cfg, role_a, '调研',
                    parallel_group=True, defer_commit=True, state_lock=state_lock,
                )
            finally:
                a_finished.set()

        def run_b():
            return team_orchestrator._execute_role_step(
                self.board, sid, cfg, role_b, '运维',
                parallel_group=True, defer_commit=True, state_lock=state_lock,
            )

        with patch.object(team_orchestrator, '_should_call_archive_bridge', return_value=False), \
             patch.object(team_orchestrator, '_launch_or_resume_antigravity_worker', side_effect=fake_agy_launcher), \
             patch.object(team_orchestrator, '_launch_or_resume_codex_worker', side_effect=fake_codex_launcher), \
             patch.object(team_orchestrator, '_await_worker_reply', side_effect=fake_await):
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                fa = pool.submit(run_a)
                fb = pool.submit(run_b)
                fa.result(timeout=5.0)
                fb.result(timeout=5.0)

        st_end = teams.get_team_session(sid, data_dir=self.data)['state']
        self.assertEqual(st_end['active_roles'], [])
        self.assertIsNone(st_end['active_worker_sid'])
        self.assertEqual(st_end['active_worker_baseline'], 0)

    # ----- 3. Layered session_policy & delegate fresh="true" -----

    def test_session_policy_resolution_and_delegate_fresh_backward_compatibility(self):
        cfg = teams.validate_team_config(teams.daily_dev_preset())
        by_id = {r['id']: r for r in cfg['roles']}
        for role in cfg['roles']:
            self.assertEqual(role['session_policy'], 'auto')
        bad = teams.validate_role_spec({'id': 'x', 'mention': 'x', 'name': 'X', 'host': 'codex', 'session_policy': 'bogus'})
        self.assertEqual(bad['session_policy'], 'auto')

        self.assertEqual(teams.resolve_role_session_policy(cfg, by_id['lead'], is_coordinator=True), 'reuse')
        self.assertEqual(
            teams.resolve_role_session_policy(cfg, dict(by_id['reviewer'], session_policy='fresh'), is_root_worker=True),
            'reuse',
        )
        self.assertEqual(teams.resolve_role_session_policy(cfg, by_id['reviewer']), 'fresh')
        self.assertEqual(teams.resolve_role_session_policy(cfg, by_id['researcher']), 'fresh')
        self.assertEqual(teams.resolve_role_session_policy(cfg, {'id': 'r1', 'mention': 'r1', 'review_gate': True}), 'fresh')
        self.assertEqual(teams.resolve_role_session_policy(cfg, by_id['coder']), 'reuse_within_turn')
        self.assertEqual(teams.resolve_role_session_policy(cfg, by_id['ops']), 'reuse_within_turn')
        self.assertEqual(teams.resolve_role_session_policy(cfg, dict(by_id['coder'], session_policy='fresh')), 'fresh')
        self.assertEqual(teams.resolve_role_session_policy(cfg, dict(by_id['reviewer'], session_policy='reuse')), 'reuse')

        # parse_delegations default returns 4-tuples; include_fresh / extended returns 5-tuples
        text = '<tower-delegate to="coder" fresh="true" effort="high">新开实现</tower-delegate>'
        self.assertEqual(teams.parse_delegations(text, cfg['roles']), [(by_id['coder'], '新开实现', False, 'high')])
        self.assertEqual(
            teams.parse_delegations(text, cfg['roles'], include_fresh=True),
            [(by_id['coder'], '新开实现', False, 'high', True)],
        )
        self.assertEqual(
            teams.parse_delegations_extended(text, cfg['roles']),
            [(by_id['coder'], '新开实现', False, 'high', True)],
        )

    def test_orchestrator_layered_worker_session_rotation(self):
        sid = '1b000007-0000-4000-8000-000000000007'
        cfg = teams.daily_dev_preset()
        cfg['final_gate']['enabled'] = False
        self._init_session(sid, cfg)

        # Bind lead to root_sid (must NEVER rotate even under high context)
        teams.bind_worker_session(sid, 'lead', sid, 'antigravity', sid, data_dir=self.data)
        self.board.sessions[sid].update(context_tokens=500_000, compaction_count=3)

        counter = {'n': 0}
        seen_prompts = {}
        seen_cursors = {}
        worker_sessions_used = {}
        orig_build_prompt = teams.build_worker_prompt_with_delta

        def spy_build_prompt(*args, **kwargs):
            role_spec = args[2]
            seen_cursors.setdefault(role_spec['id'], []).append(kwargs.get('cursor_seq', 0))
            return orig_build_prompt(*args, **kwargs)

        def fake_exec(role, full_prompt, instruction):
            rid = role['id']
            seen_prompts.setdefault(rid, []).append(full_prompt)
            if rid == 'lead':
                return (lead_script.pop(0), sid)
            worker_sessions_used.setdefault(rid, [])
            cur_cursor = seen_cursors[rid][-1]
            existing = (teams.get_team_session(sid, data_dir=self.data)['workers'] or {}).get(rid)
            if existing and cur_cursor > 0:
                wsid = existing['worker_session_id']
            else:
                counter['n'] += 1
                wsid = f'worker-{rid}-{counter["n"]}'
                self.board.sessions[wsid] = {'session_id': wsid, 'provider': role['host']}
            worker_sessions_used[rid].append(wsid)
            return (f'{rid} 回复 #{len(worker_sessions_used[rid])}', wsid)

        with patch.object(teams, 'build_worker_prompt_with_delta', side_effect=spy_build_prompt):
            # Turn 1:
            # - coder runs twice in same turn (even with high context after 1st call -> REUSE within turn!)
            # - reviewer runs twice in same turn (fresh policy -> ROTATE on 2nd call!)
            lead_script = [
                '<tower-delegate to="coder">首轮开发</tower-delegate>',
                '<tower-delegate to="coder">同轮返修</tower-delegate>',
                '<tower-delegate to="reviewer">首次审查</tower-delegate>',
                '<tower-delegate to="reviewer">再次审查</tower-delegate>',
                'Turn 1 结束',
            ]
            team_orchestrator.start_team_turn(self.board, sid, prompt='第一轮任务', worker_executor=fake_exec)
            self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))

            self.assertEqual(len(worker_sessions_used['coder']), 2)
            self.assertEqual(worker_sessions_used['coder'][0], worker_sessions_used['coder'][1])
            self.assertGreater(seen_cursors['coder'][1], 0)
            self.assertEqual(len(worker_sessions_used['reviewer']), 2)
            self.assertEqual(seen_cursors['reviewer'], [0, 0])
            self.assertNotEqual(worker_sessions_used['reviewer'][0], worker_sessions_used['reviewer'][1])
            # Second reviewer call rotated -> cursor_seq=0 so it gets full delta including coder's work!
            self.assertIn('第一轮任务', seen_prompts['reviewer'][1])
            self.assertIn('coder 回复 #1', seen_prompts['reviewer'][1])

            # Mark coder session as heavy context before Turn 2 -> new turn rotates coder!
            coder_wsid_1 = worker_sessions_used['coder'][0]
            self.board.sessions[coder_wsid_1].update(context_tokens=150_000)

            lead_script = [
                '<tower-delegate to="coder">跨轮高上下文任务</tower-delegate>',
                '<tower-delegate to="coder" fresh="true">同轮强制新开阶段</tower-delegate>',
                'Turn 2 结束',
            ]
            team_orchestrator.start_team_turn(self.board, sid, prompt='第二轮任务', worker_executor=fake_exec)
            self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))

        self.assertEqual(len(worker_sessions_used['coder']), 4)
        coder_wsid_2 = worker_sessions_used['coder'][2]
        coder_wsid_3 = worker_sessions_used['coder'][3]
        self.assertEqual(seen_cursors['coder'][2], 0)
        self.assertEqual(seen_cursors['coder'][3], 0)
        self.assertNotEqual(coder_wsid_2, coder_wsid_1)
        self.assertNotEqual(coder_wsid_3, coder_wsid_2)

        entries = teams.list_ledger_entries(sid)
        coder_replies = [e['meta'] for e in entries if e['entry_kind'] == 'role_reply' and e['role_id'] == 'coder']
        reviewer_replies = [e['meta'] for e in entries if e['entry_kind'] == 'role_reply' and e['role_id'] == 'reviewer']
        self.assertFalse(coder_replies[1].get('session_rotated'))
        self.assertTrue(coder_replies[2].get('session_rotated'))
        self.assertEqual(coder_replies[2].get('rotation_reason'), 'new_turn_high_context')
        self.assertTrue(coder_replies[3].get('session_rotated'))
        self.assertEqual(coder_replies[3].get('rotation_reason'), 'delegate_fresh')
        self.assertTrue(reviewer_replies[1].get('session_rotated'))
        self.assertEqual(reviewer_replies[1].get('rotation_reason'), 'role_fresh_policy')
        fresh_handoffs = [e['meta'] for e in entries if e['entry_kind'] == 'handoff' and e['meta'].get('force_fresh')]
        self.assertEqual(len(fresh_handoffs), 1)
        self.assertEqual(fresh_handoffs[0]['rotation_reason'], 'delegate_fresh')
        # Lead stayed on root_sid without rotation
        lead_replies = [e['meta'] for e in entries if e['entry_kind'] == 'role_reply' and e['role_id'] == 'lead']
        self.assertTrue(all(not m.get('session_rotated') for m in lead_replies))

        # Also verify real-launcher path passes existing_worker=None on rotation and existing_worker!=None on reuse!
        seen_existing_arg = []

        def fake_codex_launcher(board, root_sid, role, cwd, full_prompt, clean_prompt, image_paths, existing_worker, **kw):
            seen_existing_arg.append(existing_worker)
            new_wsid = f'real-codex-{len(seen_existing_arg)}'
            teams.bind_worker_session(root_sid, role['id'], new_wsid, 'codex', new_wsid, data_dir=self.data)
            return new_wsid, 0, 'codex_cli'

        coder_role = next(r for r in cfg['roles'] if r['id'] == 'coder')
        with patch.object(team_orchestrator, '_launch_or_resume_codex_worker', side_effect=fake_codex_launcher), \
             patch.object(team_orchestrator, '_await_worker_reply', return_value='codex 执行完成'):
            team_orchestrator._execute_role_step(self.board, sid, cfg, coder_role, '同轮续写', turn_start_seq=0)
            team_orchestrator._execute_role_step(
                self.board, sid, cfg, coder_role, '强制新开', turn_start_seq=0, force_fresh=True,
            )
        self.assertIsNotNone(seen_existing_arg[0])
        self.assertIsNone(seen_existing_arg[1])
        # After rotation to fresh worker, cursor_seq reset cleanly to 0 + new commit seq!
        self.assertEqual(teams.get_team_session(sid, data_dir=self.data)['workers']['coder']['worker_session_id'], 'real-codex-2')

    # ----- 4. Human-precondition acceptance tiering & Lead prompt v4 migration -----

    def test_requires_human_migration_parsing_detection_api_and_final_gate(self):
        sid = '1b000008-0000-4000-8000-000000000008'
        # 1) Legacy DB without `requires_human` column: read-only returns False, write migrates via ALTER TABLE
        with closing(sqlite3.connect(self.data / 'teams.sqlite3')) as conn, conn:
            old_schema = teams._SCHEMA.replace('    requires_human INTEGER NOT NULL DEFAULT 0,\n', '')
            conn.executescript(old_schema)
            conn.execute(
                'INSERT INTO team_acceptance_items '
                '(root_session_id, item_key, text, source, required, status, evidence, updated_by, created_at, updated_at) '
                'VALUES (?,?,?,?,?,?,?,?,?,?)',
                (sid, 'legacy-item', '必须通过自动化单测', 'user', 1, 'pending', '', 'user', 1.0, 1.0),
            )
        legacy_items = teams.list_acceptance_items(sid, data_dir=self.data)
        self.assertEqual(len(legacy_items), 1)
        self.assertFalse(legacy_items[0]['requires_human'])

        # 2) Directive parsing & conservative detection
        self.assertFalse(teams._detect_requires_human('真机回测必须小于30秒'))
        self.assertFalse(teams._detect_requires_human('必须覆盖全部三个全链路场景'))
        self.assertTrue(teams._detect_requires_human('需先解锁物理手机屏幕后再实机验证'))
        self.assertTrue(teams._detect_requires_human('需要人工扫码登录账号'))

        raw = '<tower-acceptance kind="human"><item>请用户解锁实体手机</item></tower-acceptance>'
        # Backward compatible str equality + meta propagation
        self.assertEqual(teams.parse_acceptance_directives(raw), ['请用户解锁实体手机'])
        self.assertEqual(
            teams.parse_acceptance_directives(raw, include_meta=True),
            [{'text': '请用户解锁实体手机', 'requires_human': True}],
        )
        teams.upsert_acceptance_items(sid, teams.parse_acceptance_directives(raw), source='lead', updated_by='lead', data_dir=self.data)

        # 3) HTTP acceptance_add supports explicit requires_human and exposes it via public_session_info
        self._init_session(sid)
        handler = SimpleNamespace(server=self.board, read_browser_json=Mock(), send_json=Mock())
        handler.read_browser_json.return_value = {
            'action': 'acceptance_add', 'text': '自定义人工前置步骤', 'requires_human': True,
        }
        web_handler.Handler.handle_session_team_action(handler, sid)
        code, resp = handler.send_json.call_args.args
        self.assertEqual(code, 200, resp)
        items_by_text = {it['text']: it for it in resp['team']['acceptance_items']}
        self.assertFalse(items_by_text['必须通过自动化单测']['requires_human'])
        self.assertTrue(items_by_text['请用户解锁实体手机']['requires_human'])
        self.assertTrue(items_by_text['自定义人工前置步骤']['requires_human'])

        # 4) format_acceptance_block tags [需人工前置] and includes early reminder
        block = teams.format_acceptance_block(sid, data_dir=self.data)
        self.assertIn('[需人工前置]', block)
        self.assertIn('切勿拖到最终结单', block)

        # 5) final_gate._build_prompt serializes requires_human on every item & instructs needs_user_waiver
        prompt = final_gate._build_prompt(
            '测试目标',
            [{'item_key': 'k1', 'required': True, 'status': 'pending', 'text': '人工确认'}],
            [],
            [],
            '草稿',
        )
        self.assertIn('needs_user_waiver', prompt)
        payload = json.loads(prompt.split('\n\n', 1)[1])
        self.assertEqual(payload['acceptance_items'][0]['requires_human'], False)

    def test_daily_dev_v4_upgrades_only_factory_v3_prompt_and_docs_fresh(self):
        # Fresh catalog contains v4 lead prompt + delegation protocol documents fresh="true" without naming @reviewer
        catalog = teams.load_catalog(self.data)
        daily = next(p for p in catalog['presets'] if p['id'] == 'daily-dev')
        lead = next(r for r in daily['roles'] if r['id'] == 'lead')
        self.assertIn('compaction', lead['prompt'])
        self.assertIn('fresh="true"', lead['prompt'])
        self.assertIn('[需人工前置]', lead['prompt'])

        # Simulate existing v3 DB with unmodified v3 factory lead prompt -> v4 upgrades it
        daily_v3_preset = json.loads(json.dumps(daily))
        daily_v3_preset['roles'][0]['prompt'] = teams._DAILY_DEV_V3_FACTORY_LEAD_PROMPT
        with closing(sqlite3.connect(self.data / 'teams.sqlite3')) as db, db:
            db.execute("DELETE FROM team_meta WHERE key='seed_daily_dev_v4'")
            db.execute("UPDATE team_presets SET spec_json=? WHERE preset_id='daily-dev'", (json.dumps(daily_v3_preset),))
        upgraded = next(p for p in teams.load_catalog(self.data)['presets'] if p['id'] == 'daily-dev')
        self.assertEqual(upgraded['roles'][0]['prompt'], lead['prompt'])

        # User-customized lead prompt must NEVER be overwritten by v4 migration
        custom_preset = json.loads(json.dumps(daily))
        custom_prompt = teams._DAILY_DEV_V3_FACTORY_LEAD_PROMPT + '\n用户定制的额外纪律'
        custom_preset['roles'][0]['prompt'] = custom_prompt
        with closing(sqlite3.connect(self.data / 'teams.sqlite3')) as db, db:
            db.execute("DELETE FROM team_meta WHERE key='seed_daily_dev_v4'")
            db.execute("UPDATE team_presets SET spec_json=? WHERE preset_id='daily-dev'", (json.dumps(custom_preset),))
        kept = next(p for p in teams.load_catalog(self.data)['presets'] if p['id'] == 'daily-dev')
        self.assertEqual(kept['roles'][0]['prompt'], custom_prompt)

        # Delegation protocol snippet documents fresh="true" and preserves reviewer toggle isolation
        sid = '1b000009-0000-4000-8000-000000000009'
        daily_rev_off = json.loads(json.dumps(daily))
        next(r for r in daily_rev_off['roles'] if r['id'] == 'reviewer')['enabled'] = False
        teams.enable_team_session(sid, daily_rev_off, data_dir=self.data)
        prompt, _ = teams.build_worker_prompt_with_delta(
            sid, daily_rev_off, lead, '开始任务', allow_delegation=True, is_coordinator=True, data_dir=self.data,
        )
        proto = prompt.split('委派协议')[1]
        self.assertIn('fresh="true"', proto)
        self.assertNotIn('@reviewer', proto)


if __name__ == '__main__':
    unittest.main()
