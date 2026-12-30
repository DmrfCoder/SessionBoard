"""Tests for event-driven Feishu scanning, Waits.pending_session_ids, and design_confirm cards."""

from pathlib import Path
import sys
import sqlite3
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(REPO_ROOT / 'scripts') not in sys.path:
    sys.path.insert(1, str(REPO_ROOT / 'scripts'))

from claude_followups import Waits  # noqa: E402
from tatai import paths  # noqa: E402
from tatai.core import schedule_store, teams  # noqa: E402
from tatai.hosts.antigravity.state import antigravity_waits  # noqa: E402
from tatai.hosts.claude.state import claude_waits  # noqa: E402
from tatai.integrations.channel import Action, Delivery  # noqa: E402
from tatai.integrations.feishu import cards, service as feishu_service_mod  # noqa: E402
from tatai.integrations.feishu.service import (  # noqa: E402
    DEFAULT_SCAN_INTERVAL,
    IDLE_SCAN_INTERVAL,
    FeishuService,
)

from tests.test_worktree_core import GitWorktreeFixture
from tatai.core import transcripts
from tatai.web.handlers import worktree as worktree_handlers


class _FakeChannel:
    def __init__(self):
        self.delivered = []
        self.updated = []
        self._seq = 0

    def deliver(self, notice, *, idempotency_key=None):
        self._seq += 1
        mid = f'om_{self._seq}'
        self.delivered.append((notice.kind, dict(notice.data), idempotency_key))
        return Delivery('feishu', mid)

    def update(self, delivery, notice):
        self.updated.append((delivery.message_id, notice.kind, dict(notice.data)))


class _ObservableFakeBoard:
    def __init__(self):
        self.lock = threading.RLock()
        self.sessions = {}
        self.rollout_paths = {}
        self.claude_transcripts = {}
        self.antigravity_transcripts = {}
        self.excluded_sessions = set()
        self.followups = {}
        self.events = None
        self.server_port = 51234
        self._observer_lock = threading.Lock()
        self._observers = []

    def add_session_observer(self, callback):
        with self._observer_lock:
            self._observers.append(callback)

        def _unsub():
            with self._observer_lock:
                if callback in self._observers:
                    self._observers.remove(callback)

        return _unsub

    def notify_session(self, sid, event_kind='updated'):
        with self._observer_lock:
            cbs = list(self._observers)
        for cb in cbs:
            cb(sid, event_kind)

    def active_session_ids(self, *, provider=None):
        with self.lock:
            return {
                sid
                for sid, task in self.sessions.items()
                if isinstance(task, dict)
                and task.get('status') == 'running'
                and (provider is None or (task.get('provider') or 'codex') == provider)
            }


class CheckpointSemanticsTests(unittest.TestCase):
    def test_checkpoint_types_preserve_manual_and_legacy_semantics(self):
        self.assertEqual(teams.AUTO_RESUME_CHECKPOINT_KINDS,
                         frozenset({'service_restart', 'desktop_question_resume'}))
        for cp, auto, human in (
            (None, False, False), ({}, False, False), ('', False, False), (False, False, False),
            ({'kind': 'service_restart'}, True, False),
            ({'kind': 'desktop_question_resume'}, True, False),
            ({'kind': 'design_confirm'}, False, True),
            ({'kind': 'recovery_human_verify'}, False, True),
            ({'kind': 'stage_confirm'}, False, True),
            ({'kind': 'unknown'}, False, True), ({'summary': 'legacy'}, False, True),
            ('legacy', False, True), (['legacy'], False, True),
        ):
            with self.subTest(checkpoint=cp):
                self.assertIs(teams.is_auto_resume_checkpoint(cp), auto)
                self.assertIs(teams.checkpoint_requires_human(cp), human)


class WaitsPendingSessionIdsTests(unittest.TestCase):
    def test_pending_session_ids_filters_kind_decided_and_expired(self):
        waits = Waits()
        t_q1 = waits.open('sid-q1', 'question', 60, detail={'questions': []})
        t_q2 = waits.open('sid-q2', 'question', 60, detail={'questions': []})
        waits.open('sid-perm', 'permission', 60, detail={})
        t_exp = waits.open('sid-exp', 'question', 1, detail={'questions': []})
        with waits.lock:
            waits.tickets[t_exp['id']]['deadline'] = time.time() - 5

        self.assertTrue(waits.resolve('sid-q2', 'question', t_q2['id'], {'q0': 'A'}))
        self.assertEqual(waits.pending_session_ids('question'), {'sid-q1'})
        self.assertEqual(waits.pending_session_ids('permission'), {'sid-perm'})
        self.assertEqual(waits.pending_session_ids(), {'sid-q1', 'sid-perm'})
        self.assertIsNotNone(waits.poll(t_q1['id']))


class FeishuEventDrivenScanTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.data = self.root / 'data'
        self.data.mkdir(mode=0o700)
        self.transcript_dir = self.root / 'transcripts'
        self.transcript_dir.mkdir()
        self.now = [1_765_300_000.0]

        patches = [
            patch.object(paths, 'DATA_DIR', self.data),
            patch.object(feishu_service_mod.cli_continuations, 'all_child_ids', return_value=set()),
            patch.object(teams, 'all_hidden_worker_session_ids', return_value=set()),
            patch.object(teams, 'runtime_flags', return_value=(frozenset(), frozenset(), {})),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def _make_board_with_3000_sessions(self):
        board = _ObservableFakeBoard()
        now = self.now[0]
        # Shared real transcript files (created quickly) so Path(path).stat() is exercised on real paths.
        real_paths = []
        for idx in range(10):
            p = self.transcript_dir / f'rollout-{idx}.jsonl'
            p.write_text('{"type": "assistant", "text": "old"}\n', encoding='utf-8')
            real_paths.append(p)

        for i in range(3000):
            sid = f'00000000-0000-4000-8000-{i:012d}'
            p = real_paths[i % len(real_paths)]
            board.sessions[sid] = {
                'session_id': sid,
                'provider': 'codex',
                'status': 'completed',
                'title': f'Old task {i}',
                'project_name': 'demo',
                'cwd': '/tmp/demo',
                'observed_by_board': True,
                'created_at': now - 7200 - i,
                'updated_at': now - 3600 - i,
                'last_activity_at': now - 3600 - i,
            }
            board.rollout_paths[sid] = str(p)
        return board

    def _make_ready_service(self, board):
        svc = FeishuService(board, runtime_options={'clock': lambda: self.now[0]})
        channel = _FakeChannel()
        with svc._lock:
            svc._settings = {
                'enabled': True,
                'recipient': {'type': 'open_id', 'id': 'ou_owner01'},
                'allowed_operators': [],
                'categories': {'completion': True, 'approval': True, 'question': True, 'error': True},
                'endpoints': None,
                'projects': None,
            }
            svc._channel = channel
            svc._running = True
            svc._subscribe_observers_locked()
        return svc, channel

    def test_deployment_snapshot_caches_active_managed_rows_and_notice_keys(self):
        board = _ObservableFakeBoard()
        svc, _ = self._make_ready_service(board)
        store = Mock(data_dir=self.data)
        store.write_revision.return_value = 1
        rows = [
            {'session_id': 'active', 'managed_by_tower': True, 'status': 'active', 'meta': {}},
            {'session_id': 'unmanaged', 'managed_by_tower': False, 'status': 'active', 'meta': {}},
            {'session_id': 'terminal', 'managed_by_tower': True, 'status': 'merged',
             'meta': {'deploy_terminal_notice': {'batch_id': 'b', 'batch_state': 'settled', 'callback_state': 'failed', 'at': 10}}},
        ]
        store.list_worktrees.return_value = rows
        with patch.object(worktree_handlers, 'worktree_store', return_value=store):
            records, keys = svc._deployment_scan_records()
            self.assertEqual(set(records), {'active', 'terminal'})
            self.assertEqual(keys, {'terminal': feishu_service_mod._deploy_notice_key(
                'terminal', rows[2]['meta']['deploy_terminal_notice'])})
            for _ in range(5):
                self.assertIs(svc._deployment_scan_records()[0], records)
            store.list_worktrees.assert_called_once_with()
            store.write_revision.return_value = 2
            svc._deployment_scan_records()
            self.assertEqual(store.list_worktrees.call_count, 2)

    def test_snapshot_read_failure_passes_empty_snapshot_without_per_session_lookup(self):
        board = _ObservableFakeBoard()
        sid = '11111111-2222-4333-8444-555555555555'
        task = board.sessions[sid] = {'session_id': sid, 'provider': 'codex', 'status': 'completed',
            'created_at': self.now[0] + 1, 'last_activity_at': self.now[0] + 1, 'observed_by_board': True}
        svc, channel = self._make_ready_service(board)
        with patch.object(svc, '_deployment_scan_records', side_effect=sqlite3.OperationalError('read failed')), \
                patch.object(svc, '_read_final_message', return_value={'text': '最终完成'}), \
                patch.object(worktree_handlers, 'bound_worktree') as lookup, \
                patch.object(svc, '_scan_task_completion', wraps=svc._scan_task_completion) as scan:
            svc.scan_once()
        self.assertEqual(scan.call_args.kwargs['deploy_records'], {})
        lookup.assert_not_called()
        self.assertEqual(len(channel.delivered), 1)

    def test_start_and_stop_manage_session_observer_lifecycle(self):
        board = _ObservableFakeBoard()
        svc = FeishuService(board, runtime_options={'clock': lambda: self.now[0]})
        self.assertEqual(len(board._observers), 0)
        with svc._lock:
            svc._subscribe_observers_locked()
        self.assertEqual(len(board._observers), 1)
        self.assertIsNotNone(svc._unsubscribe_sessions)
        svc.stop()
        self.assertEqual(len(board._observers), 0)
        self.assertIsNone(svc._unsubscribe_sessions)

    def test_path_fix_fast_seed_and_zero_stat_idle_scan_over_3000_sessions(self):
        board = self._make_board_with_3000_sessions()
        svc, channel = self._make_ready_service(board)

        # 1. Verify Path import bug is fixed in _completion_source_sig
        sample_sid = '00000000-0000-4000-8000-000000000000'
        sig = svc._completion_source_sig(sample_sid, board.sessions[sample_sid])
        self.assertIsNotNone(sig)
        self.assertEqual(sig[0][0], 'file')

        # 2. Verify seed_existing() reads 0 transcripts for sessions older than 600s
        read_sids = []

        def tracked_read(sid):
            read_sids.append(sid)
            return {'text': 'done'}

        with patch.object(svc, '_read_final_message', side_effect=tracked_read):
            svc.seed_existing()

        self.assertEqual(read_sids, [])
        self.assertTrue(svc._cold_reconciled)

        # 3. Verify steady-state idle scan_once() performs 0 stat() calls and 0 _read_final_message calls in < 5ms
        stat_calls = []
        orig_stat = Path.stat

        def tracked_stat(self_path, *args, **kwargs):
            stat_calls.append(str(self_path))
            return orig_stat(self_path, *args, **kwargs)

        with patch.object(svc, '_read_final_message', side_effect=tracked_read), \
             patch.object(Path, 'stat', tracked_stat):
            t0 = time.perf_counter()
            svc.scan_once()
            elapsed_ms = (time.perf_counter() - t0) * 1000.0

        self.assertEqual(stat_calls, [])
        self.assertEqual(read_sids, [])
        self.assertEqual(channel.delivered, [])
        self.assertLess(elapsed_ms, 5.0)
        self.assertEqual(svc._scan_interval(), IDLE_SCAN_INTERVAL)

    def test_observer_mutation_and_wait_ticket_touch_only_target_session(self):
        board = self._make_board_with_3000_sessions()
        now = self.now[0]
        run_sid = '11111111-1111-4111-8111-111111111111'
        claude_sid = '22222222-2222-4222-8222-222222222222'
        board.sessions[run_sid] = {
            'session_id': run_sid,
            'provider': 'codex',
            'status': 'running',
            'title': 'Active Task',
            'project_name': 'demo',
            'cwd': '/tmp/demo',
            'observed_by_board': True,
            'created_at': now - 5,
            'updated_at': now - 2,
            'last_activity_at': now - 2,
        }
        board.sessions[claude_sid] = {
            'session_id': claude_sid,
            'provider': 'claude',
            'status': 'running',
            'title': 'Claude Q',
            'project_name': 'demo',
            'cwd': '/tmp/demo',
            'observed_by_board': True,
            'created_at': now - 5,
            'updated_at': now - 2,
            'last_activity_at': now - 2,
        }

        svc, channel = self._make_ready_service(board)
        svc.seed_existing()
        self.assertEqual(svc._scan_interval(), DEFAULT_SCAN_INTERVAL)

        # Mutate 1 running session -> completed and notify observer
        read_sids = []

        def fake_final(sid):
            read_sids.append(sid)
            return {'text': f'Answer for {sid}'}

        with board.lock:
            board.sessions[run_sid]['status'] = 'completed'
            board.sessions[run_sid]['updated_at'] = now + 1
            board.sessions[run_sid]['last_activity_at'] = now + 1
        board.notify_session(run_sid, 'completed')

        with patch.object(svc, '_read_final_message', side_effect=fake_final):
            svc.scan_once()

        self.assertEqual(read_sids, [run_sid])
        self.assertEqual(len(channel.delivered), 1)
        self.assertEqual(channel.delivered[0][0], 'completion')
        self.assertIn('Active Task', channel.delivered[0][1]['title'])

        # Open a Claude wait ticket on claude_sid -> only claude_sid is scanned for questions
        ticket = claude_waits(board).open(
            claude_sid,
            'question',
            120,
            detail={'questions': [{'question': '继续？', 'options': ['是', '否']}]},
        )
        read_sids.clear()
        with patch.object(svc, '_read_question_context', side_effect=lambda sid: (read_sids.append(sid) or 'ctx')), \
             patch.object(svc, '_read_final_message', side_effect=AssertionError('unexpected completion read')):
            svc.scan_once()

        self.assertEqual(read_sids, [claude_sid])
        self.assertEqual(len(channel.delivered), 2)
        self.assertEqual(channel.delivered[1][0], 'question')
        self.assertIn('Claude Q', channel.delivered[1][1]['title'])

        # Clean up wait ticket
        claude_waits(board).close(ticket['id'])
        svc.scan_once()
        # Antigravity wait ticket works identically via inherited Waits.pending_session_ids
        agy_sid = '33333333-3333-4333-8333-333333333333'
        board.sessions[agy_sid] = {
            'session_id': agy_sid,
            'provider': 'antigravity',
            'status': 'running',
            'title': 'Agy Q',
            'project_name': 'demo',
            'cwd': '/tmp/demo',
            'observed_by_board': True,
            'created_at': now - 5,
            'updated_at': now - 2,
            'last_activity_at': now - 2,
        }
        board.notify_session(agy_sid, 'created')
        agy_ticket = antigravity_waits(board).open(
            agy_sid,
            'question',
            120,
            detail={'questions': [{'question': '选择分支？', 'options': ['main', 'dev']}]},
        )
        agy_reads = []
        with patch.object(svc, '_read_question_context', side_effect=lambda sid: (agy_reads.append(sid) or 'agy-ctx')), \
             patch.object(svc, '_read_final_message', side_effect=AssertionError('unexpected completion read')):
            svc.scan_once()
        self.assertEqual(agy_reads, [agy_sid])
        self.assertEqual(channel.delivered[-1][0], 'question')
        self.assertIn('Agy Q', channel.delivered[-1][1]['title'])
        antigravity_waits(board).close(agy_ticket['id'])

    def test_watch_handoff_is_persistently_silent_and_new_final_is_delivered(self):
        for index, action in enumerate(
            (schedule_store.pause_job, schedule_store.delete_job, schedule_store.consume_watch_wakeup), start=1,
        ):
            with self.subTest(action=action.__name__):
                board = _ObservableFakeBoard()
                now = self.now[0]
                sid = f'11111111-1111-4111-8111-{index:012d}'
                task = board.sessions[sid] = {
                    'session_id': sid, 'status': 'running', 'observed_by_board': True,
                    'created_at': now, 'last_activity_at': now, 'prompt_at': now,
                }
                job = schedule_store.create_job({
                    'name': '查询守望', 'job_kind': 'async_watch', 'target_kind': 'session_followup',
                    'delay_seconds': 120, 'target_config': {'session_id': sid, 'prompt': '读取结果'},
                }, now=now)
                svc, channel = self._make_ready_service(board)
                intermediate = {'text': '查询已提交，守望中。', 'timestamp': now}
                with patch.object(svc, '_read_final_message', return_value=intermediate) as read:
                    board.notify_session(sid, 'running')
                    svc.scan_once()
                    self.assertIn(sid, svc._state['active_sessions'])
                    task.update(status='completed', last_activity_at=now + 1)
                    board.notify_session(sid, 'completed')
                    with patch.object(schedule_store, 'active_watch_armed_times',
                                      wraps=schedule_store.active_watch_armed_times) as batch:
                        svc.scan_once()
                    batch.assert_called_once_with()
                    key = svc._state['last_completion_keys'][sid]
                    self.assertNotIn(sid, svc._state['active_sessions'])
                    self.assertEqual(svc._load_state()['last_completion_keys'][sid], key)
                    self.assertEqual(channel.delivered, [])

                    action(job['job_id'])
                    svc._completion_scan_fp.clear()
                    board.notify_session(sid, 'updated')
                    svc.scan_once()
                    self.assertEqual(channel.delivered, [])
                    if action is schedule_store.consume_watch_wakeup:
                        task['status'] = 'running'
                        board.notify_session(sid, 'running')
                        svc.scan_once()
                        read.return_value = {'text': '查询结果已交付。', 'timestamp': now + 5}
                        task.update(status='completed', last_activity_at=now + 5)
                        board.notify_session(sid, 'completed')
                        svc.scan_once()
                        self.assertEqual(len(channel.delivered), 1)
                        self.assertEqual(channel.delivered[0][1]['summary'], '查询结果已交付。')
                        self.assertNotEqual(svc._state['last_completion_keys'][sid], key)
                svc.stop()

    def test_watch_followup_completion_sends_cards_while_watches_remain_active(self):
        board = _ObservableFakeBoard()
        now = self.now[0]
        for index, provider in enumerate(('codex', 'claude', 'antigravity', 'trae'), start=1):
            sid = f'11111111-1111-4111-8111-{index:012d}'
            board.sessions[sid] = {
                'session_id': sid, 'status': 'running', 'provider': provider, 'observed_by_board': True,
                'created_at': now, 'last_activity_at': now, 'prompt_at': now,
            }
            schedule_store.create_job({
                'name': '查询守望', 'job_kind': 'async_watch', 'target_kind': 'session_followup',
                'delay_seconds': 120, 'target_config': {'session_id': sid, 'prompt': '读取结果'},
            }, now=now + 1)

        svc, channel = self._make_ready_service(board)
        self.addCleanup(svc.stop)
        lookup = schedule_store.active_watch_armed_times

        def active():
            self.assertFalse(board.lock._is_owned())
            return lookup()

        with patch.object(svc, '_read_final_message', return_value={'text': '已登记查询。', 'timestamp': now + 2}) as final, \
                patch.object(schedule_store, 'active_watch_armed_times', side_effect=active) as batch, \
                patch.object(schedule_store, 'session_watch_armed_at') as single_lookup:
            svc.scan_once()
            for sid, task in board.sessions.items():
                task.update(status='completed', last_activity_at=now + 2)
                board.notify_session(sid, 'completed')
            svc.scan_once()
            self.assertEqual(channel.delivered, [])

            for sid, task in board.sessions.items():
                task.update(status='running', prompt_at=now + 3, last_activity_at=now + 3)
                board.notify_session(sid, 'running')
            svc.scan_once()
            final.return_value = {'text': '这是追问的答复。', 'timestamp': now + 4}
            for sid, task in board.sessions.items():
                task.update(status='completed', last_activity_at=now + 4)
                board.notify_session(sid, 'completed')
            svc.scan_once()
            self.assertEqual(len(channel.delivered), len(board.sessions))
            self.assertTrue(all(card[1]['summary'] == '这是追问的答复。' for card in channel.delivered))
            self.assertEqual(batch.call_count, 4)
            single_lookup.assert_not_called()
            svc.scan_once()
            self.assertEqual(len(channel.delivered), len(board.sessions))

    def test_watch_does_not_silence_failures_or_manual_attention(self):
        for task_fields, team_pub in (
            ({'last_error': '查询失败'}, {}),
            ({'needs_input': True}, {}),
            ({'needs_approval': True}, {}),
            ({'pending_approvals': 1}, {}),
            ({'awaiting': 'question'}, {}),
            ({}, {'checkpoint': {'kind': 'stage_budget'}}),
            ({}, {'final_gate_state': {'status': 'fuse_warning'}}),
        ):
            with self.subTest(task_fields=task_fields, team=team_pub):
                board = _ObservableFakeBoard()
                sid = '11111111-1111-4111-8111-111111111111'
                task = board.sessions[sid] = {
                    'session_id': sid, 'status': 'completed', 'observed_by_board': True,
                    'created_at': self.now[0], 'last_activity_at': self.now[0], **task_fields,
                }
                svc, channel = self._make_ready_service(board)
                with patch.object(schedule_store, 'session_watch_armed_at', return_value=self.now[0]) as watch, \
                     patch.object(svc, '_read_final_message', return_value={'text': '待确认', 'timestamp': time.time_ns()}):
                    svc._scan_task_completion(task, svc._settings, channel, team_pub=team_pub)
                watch.assert_called_once_with(sid)
                self.assertEqual(len(channel.delivered), 1)
                self.assertEqual(channel.delivered[0][1]['failed'], bool(task.get('last_error')))
                svc.stop()

    def test_auto_resume_pauses_stay_active_until_real_completion_or_failure(self):
        from tatai.core import team_orchestrator

        for kind in ('service_restart', 'desktop_question_resume'):
            for outcome in ('completed', 'failed'):
                with self.subTest(kind=kind, outcome=outcome):
                    board = _ObservableFakeBoard()
                    sid = '11111111-1111-4111-8111-111111111111'
                    task = board.sessions[sid] = {
                        'session_id': sid, 'provider': 'codex', 'status': 'completed',
                        'observed_by_board': True, 'created_at': self.now[0] + 1,
                        'last_activity_at': self.now[0] + 2,
                    }
                    svc, channel = self._make_ready_service(board)
                    svc._completion_scan_fp[sid] = ('old',)
                    tpub = {'enabled': True, 'status': 'paused_checkpoint',
                            'checkpoint': {'kind': kind, 'checkpoint_id': 'restart'}}
                    summaries = {sid: {'public': tpub}}
                    with (
                        patch.object(team_orchestrator, 'is_team_run_active', return_value=False),
                        patch.object(feishu_service_mod, '_team_public', wraps=feishu_service_mod._team_public) as public,
                        patch.object(teams, 'public_session_info', side_effect=AssertionError('unexpected DB lookup')),
                        patch.object(svc, '_read_final_message', return_value={'text': '完成', 'timestamp': self.now[0] + 3}) as final,
                    ):
                        svc._scan_task_confirmations(task, svc._settings, channel, set(), team_pub=tpub)
                        public.reset_mock()
                        active = svc._state['active_sessions']
                        scan_active = (active, set(active))
                        for _ in range(2):
                            svc._scan_task_completion(task, svc._settings, channel,
                                                      team_summaries=summaries, scan_active=scan_active)
                        self.assertEqual(public.call_count, 2)
                        self.assertIn(sid, svc._state['active_sessions'])
                        self.assertIn(sid, scan_active[1])
                        self.assertNotIn(sid, svc._completion_scan_fp)
                        self.assertEqual(channel.delivered, [])
                        final.assert_not_called()
                        public.reset_mock()
                        svc._scan_task_completion(dict(task, status='running'), svc._settings, channel)
                        public.assert_not_called()
                        tpub.update(status=outcome, checkpoint=None)
                        if outcome == 'failed':
                            task['last_error'] = 'Tower 重启恢复超时，自动续跑失败。'
                        for _ in range(2):
                            svc._scan_task_completion(task, svc._settings, channel, team_summaries=summaries,
                                                      active_watch_sids=set(), scan_active=scan_active)
                        self.assertEqual(len(channel.delivered), 1)
                        self.assertEqual(channel.delivered[0][0], 'completion')
                        self.assertEqual(channel.delivered[0][1]['failed'], outcome == 'failed')
                        self.assertNotIn(sid, svc._state['active_sessions'])
                    svc.stop()

    def test_manual_checkpoints_still_send_confirmations(self):
        for kind in ('design_confirm', 'recovery_human_verify'):
            with self.subTest(kind=kind):
                board = _ObservableFakeBoard()
                sid = '11111111-1111-4111-8111-111111111111'
                task = board.sessions[sid] = {'session_id': sid, 'status': 'completed'}
                svc, channel = self._make_ready_service(board)
                svc._scan_task_confirmations(task, svc._settings, channel, set(), team_pub={
                    'status': 'paused_checkpoint', 'checkpoint': {'kind': kind, 'checkpoint_id': kind},
                })
                self.assertEqual([card[0] for card in channel.delivered], ['confirmation'])
                self.assertEqual(channel.delivered[0][1]['checkpoint_kind'], kind)
                svc.stop()

    def test_restart_does_not_resend_existing_or_delivered_checkpoint_confirmation(self):
        from tatai.integrations.feishu import service as feishu_service
        board = _ObservableFakeBoard()
        sid = '12121212-1212-4212-8212-121212121212'
        task = board.sessions[sid] = {
            'session_id': sid,
            'provider': 'codex',
            'status': 'completed',
            'observed_by_board': True,
        }
        old_tpub = {
            'enabled': True,
            'status': 'paused_checkpoint',
            'checkpoint': {'kind': 'company_channel', 'checkpoint_id': 'cp-old', 'reason': '公司渠道已暂停'},
        }
        # 1. Pre-existing paused checkpoint before Tower startup must be seeded and never sent.
        svc1, ch1 = self._make_ready_service(board)
        with patch.object(feishu_service, '_team_public', return_value=old_tpub):
            svc1.seed_existing()
            svc1._scan_task_confirmations(task, svc1._settings, ch1, set(), team_pub=old_tpub)
        self.assertEqual(ch1.delivered, [])

        # 2. A genuinely new checkpoint delivers once and persists its key across service restarts.
        new_tpub = {
            'enabled': True,
            'status': 'paused_checkpoint',
            'checkpoint': {'kind': 'company_channel', 'checkpoint_id': 'cp-new', 'reason': '公司渠道已暂停'},
        }
        svc1._scan_task_confirmations(task, svc1._settings, ch1, set(), team_pub=new_tpub)
        self.assertEqual([card[0] for card in ch1.delivered], ['confirmation'])
        svc1.stop()

        # Simulate Tower restart: fresh FeishuService instance with empty in-memory dicts.
        svc2, ch2 = self._make_ready_service(board)
        svc2._scan_task_confirmations(task, svc2._settings, ch2, set(), team_pub=new_tpub)
        self.assertEqual(ch2.delivered, [])
        svc2.stop()

    def test_design_confirm_checkpoint_card_and_no_duplicate_completion(self):
        from tatai.core import team_orchestrator

        board = _ObservableFakeBoard()
        now = self.now[0]
        team_sid = '44444444-4444-4444-8444-444444444444'
        board.sessions[team_sid] = {
            'session_id': team_sid,
            'provider': 'codex',
            'status': 'completed',
            'title': '多Agent重构',
            'project_name': 'SessionBoard',
            'cwd': '/tmp/SessionBoard',
            'observed_by_board': True,
            'created_at': now + 1,
            'updated_at': now + 2,
            'last_activity_at': now + 2,
        }

        svc, channel = self._make_ready_service(board)
        svc.seed_existing()

        tpub = {
            'enabled': True,
            'status': 'paused_checkpoint',
            'checkpoint': {
                'checkpoint_id': 'cp_design_01',
                'kind': 'design_confirm',
                'summary': '架构方案：拆分为 3 个独立模块并补全单元测试。',
            },
        }
        with patch.object(teams, 'runtime_flags', return_value=(frozenset({team_sid}), frozenset(), {})), \
             patch.object(teams, 'is_team_session', side_effect=lambda sid: sid == team_sid), \
             patch.object(teams, 'public_session_info', side_effect=lambda sid, **kw: tpub if sid == team_sid else None), \
             patch.object(team_orchestrator, 'is_team_run_active', return_value=False), \
             patch.object(svc, '_read_final_message', return_value={'text': '设计已完成'}):
            svc.scan_once()

        # Should emit ONLY the confirmation card (no duplicate green completion card!)
        self.assertEqual(len(channel.delivered), 1)
        kind, card_data, idk = channel.delivered[0]
        self.assertEqual(kind, 'confirmation')
        self.assertEqual(idk, f'cfm:checkpoint:{team_sid}:cp_design_01')
        self.assertEqual(card_data['mode'], 'checkpoint')
        self.assertEqual(card_data['checkpoint_kind'], 'design_confirm')

        rendered = cards.confirmation_card(card_data)
        elements = rendered['body']['elements']
        self.assertEqual(elements[0]['tag'], 'div')
        self.assertEqual(elements[0]['text']['content'], '方案待确认')
        buttons = [
            btn
            for el in elements if el.get('tag') == 'column_set'
            for col in el.get('columns', [])
            for btn in col.get('elements', []) if btn.get('tag') == 'button'
        ]
        primary_btn = next(b for b in buttons if b['text']['content'] == '确认继续执行')
        cb_val = next(beh['value'] for beh in primary_btn['behaviors'] if beh.get('type') == 'callback')
        self.assertEqual(cards.parse_action(cb_val), ('confirmation', card_data['request_id'], 'resume_checkpoint'))

        # Clicking the button forwards expected_checkpoint_id to start_team_turn
        with patch.object(team_orchestrator, 'start_team_turn') as resume_mock:
            reply = svc._handle_confirmation_action(Action(
                channel='feishu',
                event_id='ev_dc_1',
                kind='confirmation',
                ref_id=card_data['request_id'],
                choice='resume_checkpoint',
                operator='ou_owner01',
                delivery=Delivery('feishu', 'om_1'),
            ))
        self.assertEqual(reply.level, 'success')
        resume_mock.assert_called_once()
        _, kwargs = resume_mock.call_args
        self.assertTrue(kwargs.get('resume_checkpoint'))
        self.assertEqual(kwargs.get('expected_checkpoint_id'), 'cp_design_01')

    def test_design_confirm_prefers_feishu_summary_over_summary(self):
        from tatai.core import team_orchestrator

        board = _ObservableFakeBoard()
        now = self.now[0]
        team_sid = '55555555-5555-4555-8555-555555555555'
        board.sessions[team_sid] = {
            'session_id': team_sid,
            'provider': 'codex',
            'status': 'completed',
            'title': 'Feishu 摘要测试',
            'project_name': 'SessionBoard',
            'cwd': '/tmp/SessionBoard',
            'observed_by_board': True,
            'created_at': now + 1,
            'updated_at': now + 2,
            'last_activity_at': now + 2,
        }
        svc, channel = self._make_ready_service(board)
        svc.seed_existing()

        tpub = {
            'enabled': True,
            'status': 'paused_checkpoint',
            'checkpoint': {
                'checkpoint_id': 'cp_feishu_sum_1',
                'kind': 'design_confirm',
                'summary': '简短摘要',
                'feishu_summary': '完整提案与 <tower-spec> 工单派发详情',
            },
        }
        with patch.object(teams, 'runtime_flags', return_value=(frozenset({team_sid}), frozenset(), {})), \
             patch.object(teams, 'is_team_session', side_effect=lambda sid: sid == team_sid), \
             patch.object(teams, 'public_session_info', side_effect=lambda sid, **kw: tpub if sid == team_sid else None), \
             patch.object(team_orchestrator, 'is_team_run_active', return_value=False), \
             patch.object(svc, '_read_final_message', return_value={'text': '设计完成'}):
            svc.scan_once()

        self.assertEqual(len(channel.delivered), 1)
        kind, card_data, _ = channel.delivered[0]
        self.assertEqual(kind, 'confirmation')
        self.assertIn('完整提案与', card_data['summary'])
        self.assertNotEqual(card_data['summary'], '简短摘要')

    def test_design_confirm_local_reconciliation_distinguishes_dismiss_revise_and_approve(self):
        from tatai.core import team_orchestrator

        def run_reconcile_scenario(cp_id, post_tpub, ledger_entries):
            board = _ObservableFakeBoard()
            now = self.now[0]
            team_sid = '66666666-6666-4666-8666-666666666666'
            board.sessions[team_sid] = {
                'session_id': team_sid,
                'provider': 'codex',
                'status': 'completed',
                'title': '本地同步测试',
                'project_name': 'SessionBoard',
                'cwd': '/tmp/SessionBoard',
                'observed_by_board': True,
                'created_at': now + 1,
                'updated_at': now + 2,
                'last_activity_at': now + 2,
            }
            svc, channel = self._make_ready_service(board)
            svc.seed_existing()

            paused_tpub = {
                'enabled': True,
                'status': 'paused_checkpoint',
                'checkpoint': {
                    'checkpoint_id': cp_id,
                    'kind': 'design_confirm',
                    'feishu_summary': '方案正文',
                },
            }
            state_box = {'tpub': paused_tpub, 'entries': []}
            with patch.object(teams, 'runtime_flags', return_value=(frozenset({team_sid}), frozenset(), {})), \
                 patch.object(teams, 'is_team_session', side_effect=lambda sid: sid == team_sid), \
                 patch.object(teams, 'public_session_info', side_effect=lambda sid, **kw: state_box['tpub']), \
                 patch.object(teams, 'list_ledger_entries', side_effect=lambda sid, **kw: state_box['entries']), \
                 patch.object(team_orchestrator, 'is_team_run_active', return_value=False), \
                 patch.object(svc, '_read_final_message', return_value={'text': '方案完成'}):
                svc.scan_once()
                self.assertEqual(len(channel.delivered), 1)
                state_box['tpub'] = post_tpub
                state_box['entries'] = ledger_entries
                board.notify_session(team_sid, 'updated')
                svc.scan_once()
            self.assertEqual(len(channel.updated), 1)
            return channel.updated[0][2]

        # 1. Local dismiss -> 'cancelled' (grey), NEVER 'confirmed'
        dismissed_data = run_reconcile_scenario(
            'cp_dismiss_1',
            {'enabled': True, 'status': 'idle', 'checkpoint': None},
            [{'seq': 1, 'entry_kind': 'user_confirmation',
              'meta': {'kind': 'design_confirm_dismissed', 'checkpoint_id': 'cp_dismiss_1'}}],
        )
        self.assertEqual(dismissed_data['state'], 'cancelled')
        self.assertEqual(cards.confirmation_card(dismissed_data)['header']['template'], 'grey')

        # 2. Local revision (checkpoint replaced/running without approval of old cp_id) -> 'expired' (grey), NEVER 'confirmed'
        revised_data = run_reconcile_scenario(
            'cp_revise_1',
            {'enabled': True, 'status': 'running', 'checkpoint': None},
            [{'seq': 1, 'entry_kind': 'user', 'meta': {}}],
        )
        self.assertEqual(revised_data['state'], 'expired')
        self.assertEqual(cards.confirmation_card(revised_data)['header']['template'], 'grey')

        # 3. Local approval -> 'confirmed' (green)
        approved_data = run_reconcile_scenario(
            'cp_approve_1',
            {'enabled': True, 'status': 'running', 'checkpoint': None},
            [{'seq': 1, 'entry_kind': 'user_confirmation',
              'meta': {'kind': 'design_confirm_approved', 'checkpoint_id': 'cp_approve_1'}}],
        )
        self.assertEqual(approved_data['state'], 'confirmed')
        self.assertEqual(cards.confirmation_card(approved_data)['header']['template'], 'green')

    def test_dismissed_design_checkpoint_suppresses_completion_card(self):
        from tatai.core import team_orchestrator

        board = _ObservableFakeBoard()
        now = self.now[0]
        sid_evt = '77777777-7777-4777-8777-777777777777'
        sid_ledger = '88888888-8888-4888-8888-888888888888'
        board.sessions[sid_evt] = {
            'session_id': sid_evt,
            'provider': 'codex',
            'status': 'completed',
            'last_event': 'team_design_dismissed',
            'title': '暂缓事件测试',
            'project_name': 'SessionBoard',
            'cwd': '/tmp/SessionBoard',
            'observed_by_board': True,
            'created_at': now + 1,
            'updated_at': now + 2,
            'last_activity_at': now + 2,
        }
        board.sessions[sid_ledger] = {
            'session_id': sid_ledger,
            'provider': 'codex',
            'status': 'completed',
            'last_event': 'team_turn_done',
            'title': '暂缓台账测试',
            'project_name': 'SessionBoard',
            'cwd': '/tmp/SessionBoard',
            'observed_by_board': True,
            'created_at': now + 1,
            'updated_at': now + 2,
            'last_activity_at': now + 2,
        }
        svc, channel = self._make_ready_service(board)
        svc.seed_existing()

        ledger_entries = [
            {'seq': 1, 'entry_kind': 'user', 'meta': {}},
            {'seq': 2, 'entry_kind': 'user_confirmation',
             'meta': {'kind': 'design_confirm_dismissed', 'checkpoint_id': 'cp_d1'}},
        ]
        tpub_idle = {'enabled': True, 'status': 'idle', 'checkpoint': None}
        board.notify_session(sid_evt, 'completed')
        board.notify_session(sid_ledger, 'completed')

        with patch.object(teams, 'runtime_flags', return_value=(frozenset({sid_evt, sid_ledger}), frozenset(), {})), \
             patch.object(teams, 'is_team_session', return_value=True), \
             patch.object(teams, 'public_session_info', return_value=tpub_idle), \
             patch.object(teams, 'list_ledger_entries', return_value=ledger_entries), \
             patch.object(team_orchestrator, 'is_team_run_active', return_value=False), \
             patch.object(svc, '_read_final_message', return_value={'text': '方案正文'}):
            svc.scan_once()
            # Subsequent idle scan also emits zero completion cards
            board.notify_session(sid_evt, 'updated')
            board.notify_session(sid_ledger, 'updated')
            svc.scan_once()

        self.assertEqual(channel.delivered, [])
        self.assertIn(sid_evt, svc._state['last_completion_keys'])
        self.assertIn(sid_ledger, svc._state['last_completion_keys'])

    def test_stage_duration_notice_delivers_non_blocking_card_once_per_window(self):
        board = _ObservableFakeBoard()
        now = self.now[0]
        sid = '99999999-9999-4999-8999-999999999999'
        board.sessions[sid] = {
            'session_id': sid,
            'provider': 'codex',
            'status': 'running',
            'last_event': 'team_step',
            'title': '长跑任务',
            'project_name': 'SessionBoard',
            'cwd': '/tmp/SessionBoard',
            'observed_by_board': True,
            'created_at': now + 1,
            'updated_at': now + 2,
            'last_activity_at': now + 2,
        }
        svc, channel = self._make_ready_service(board)
        svc.seed_existing()

        notice_w1 = {
            'notice_id': 'w1-1',
            'window': 1,
            'stage_exec_secs': 5520.0,
            'stage_uncached_tokens': 1_200_000,
            'total_hops': 6,
            'text': '长任务进度提醒：本阶段已连续执行 92 分钟、累计非缓存输入 1.20M（累计已推进 6 波，下一棒 @coder），将继续自动执行不暂停。',
            'next_role_mention': 'coder',
            'at': now + 3,
        }
        tpub = {'enabled': True, 'status': 'running', 'checkpoint': None, 'stage_duration_notice': notice_w1}
        board.notify_session(sid, 'updated')

        with patch.object(teams, 'runtime_flags', return_value=(frozenset({sid}), frozenset(), {})), \
             patch.object(teams, 'is_team_session', return_value=True), \
             patch.object(teams, 'public_session_info', side_effect=lambda *_a, **_kw: dict(tpub)):
            svc.scan_once()
            # Same notice_id on next scan must be deduplicated
            board.notify_session(sid, 'updated')
            svc.scan_once()
            self.assertEqual(len(channel.delivered), 1)
            kind, data, idem = channel.delivered[0]
            self.assertEqual(kind, 'text')
            self.assertTrue(data.get('as_card'))
            self.assertIn('长任务进度提醒', data.get('title', ''))
            self.assertIn('继续自动执行不暂停', data.get('text', ''))
            self.assertEqual(idem, f'stage_notice:{sid}:w1-1')

            # Second window emits a new non-blocking notice card
            tpub['stage_duration_notice'] = dict(notice_w1, notice_id='w2-2', window=2, stage_exec_secs=11_000.0)
            board.notify_session(sid, 'updated')
            svc.scan_once()
            self.assertEqual(len(channel.delivered), 2)
            self.assertEqual(channel.delivered[1][2], f'stage_notice:{sid}:w2-2')

            # Non-running team sessions do not emit stale duration notices
            tpub['status'] = 'idle'
            tpub['stage_duration_notice'] = dict(notice_w1, notice_id='w3-3', window=3)
            board.notify_session(sid, 'updated')
            svc.scan_once()
            self.assertEqual(len(channel.delivered), 2)


class WorktreeFeishuTerminalTests(GitWorktreeFixture):
    SID = '11111111-2222-4333-8444-555555555555'

    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(paths, 'DATA_DIR', self.data))
        self.addCleanup(teams._invalidate_cache)
        _, checkout = self.create(self.SID)
        self.now = time.time()
        self.task = {'session_id': self.SID, 'provider': 'codex', 'status': 'completed',
                     'cwd': str(checkout), 'title': '修复并验收', 'created_at': self.now,
                     'last_activity_at': self.now, 'updated_at': self.now, 'completed_at': self.now,
                     'turn_started_at': self.now, 'observed_by_board': True}
        self.board = SimpleNamespace(lock=threading.RLock(), sessions={self.SID: self.task},
                                     followups={}, worktree_store=self.store, rollout_paths={},
                                     excluded_sessions=set(), read_markers={}, bump_event_seq=Mock())
        self.service = FeishuService(self.board, runtime_options={'clock': lambda: self.now + 1})
        self.service._state['started_at'] = self.now - 1
        self.channel = _FakeChannel()
        self.settings = {'enabled': True, 'categories': {'completion': True, 'error': True}}
        self.final = {'role': 'assistant', 'phase': 'final_answer', 'text': '最终验收通过', 'timestamp': self.now}
        self.read = self.enterContext(patch.object(self.service, '_read_final_message', return_value=self.final))

    def scan(self, *, records=None, team_pub=None):
        self.service._scan_task_completion(self.task, self.settings, self.channel,
            team_pub=team_pub or {}, deploy_records={} if records is None else records,
            active_watch_sids=set())

    def snapshot(self, **meta):
        record = self.store.get_worktree(self.SID)
        record = {**record, 'meta': {'bound_session_id': self.SID, **meta}}
        return worktree_handlers.completion_notification_records(self.board, records=[record])

    def assert_running_without_read(self):
        self.assertEqual(self.channel.delivered, [])
        self.assertIn(self.SID, self.service._state['active_sessions'])
        self.assertNotIn(self.SID, self.service._state['last_completion_keys'])
        self.assertNotIn(self.SID, self.service._completion_scan_fp)
        self.read.assert_not_called()

    def test_team_running_and_active_followups_and_restart_remain_running(self):
        self.scan(team_pub={'status': 'running'})
        self.assert_running_without_read()
        for status in ('starting', 'running', 'waiting_relay', 'waiting_session'):
            with self.subTest(status=status):
                self.board.followups[self.SID] = {'status': status}
                self.scan()
                self.assert_running_without_read()
        self.board.followups.clear()
        self.board._pending_cli_restart_resumes = {self.SID: {'request_id': 'resume'}}
        self.scan()
        self.assert_running_without_read()

    def test_worktree_pending_and_active_integration_states_do_not_read_or_deliver(self):
        cases = [
            {'pending_post_deploy_continuation': {'batch_id': 'batch', 'turn_at': self.now}},
            {'pending_handoff_rejection': {'request_id': 'reject', 'staged_at': self.now}},
        ] + [{'auto_merge': {'state': state}} for state in ('resolving_conflict', 'conflict_returning')] + [
            {'auto_merge': {'state': state}, 'auto_merge_armed': True, 'auto_merge_on_complete': True,
             'deferred_deploy': {'requested': True, 'source': 'agent_handoff', 'at': self.now}}
            for state in ('queued', 'pending', 'merging')
        ]
        for meta in cases:
            with self.subTest(meta=meta):
                self.scan(records=self.snapshot(**meta))
                self.assert_running_without_read()

    def test_silent_conflict_remembers_completion_without_sending_card(self):
        self.service._state['active_sessions'].append(self.SID)
        records = self.snapshot(conflict_activity_guard={'active': False, 'started_at': self.now})
        self.scan(records=records)
        key = self.service._state['last_completion_keys'][self.SID]
        self.assertIn(self.SID, self.service._completion_scan_fp)
        self.assertNotIn(self.SID, self.service._state['active_sessions'])
        self.assertEqual(self.channel.delivered, [])
        # Re-entering activity with the same final key must still retire a silent repair.
        self.service._state['active_sessions'].append(self.SID)
        self.scan(records=records)
        self.assertNotIn(self.SID, self.service._state['active_sessions'])
        self.assertEqual(self.service._state['last_completion_keys'][self.SID], key)
        self.assertEqual(self.channel.delivered, [])

    def test_late_fresh_guard_catches_unarmed_authorized_handoff(self):
        self.store.update_worktree_meta(self.SID, {'auto_merge_armed': False,
            'auto_merge_on_complete': True, 'auto_deploy_after_merge': True})
        self.board.followups[self.SID] = {'status': 'completed', 'submitted_at': self.now,
                                        'client_request_id': 'late-handoff'}
        records = worktree_handlers.completion_notification_records(self.board)
        self.final['text'] = '修改完成。\n<tower-deploy-after-merge continue="true">部署并继续验收</tower-deploy-after-merge>'
        raw = {'messages': [{'role': 'user', 'text': '修改', 'timestamp': self.now}, self.final]}
        with patch.object(transcripts, 'read_raw_host_transcript', return_value=raw), \
                patch.object(worktree_handlers, 'session_completion_suppression_state',
                             wraps=worktree_handlers.session_completion_suppression_state) as guard:
            self.scan(records=records)
        self.assertEqual([call.kwargs['allow_prepare'] for call in guard.call_args_list], [False, True])
        meta = self.store.get_worktree(self.SID)['meta']
        self.assertTrue(meta['auto_merge_armed'])
        self.assertTrue(meta['deferred_deploy']['requested'])
        self.assertEqual(self.channel.delivered, [])
        self.assertIn(self.SID, self.service._state['active_sessions'])
        self.assertNotIn(self.SID, self.service._state['last_completion_keys'])
        self.assertNotIn(self.SID, self.service._completion_scan_fp)

    def test_late_guard_catches_stale_pending_or_silent_conflict_snapshot(self):
        for silent in (False, True):
            with self.subTest(silent=silent):
                records = self.snapshot()
                self.store.update_worktree_meta(self.SID, {
                    'pending_post_deploy_continuation': None if silent else {'batch_id': 'batch', 'turn_at': self.now},
                    'conflict_activity_guard': {'active': False, 'started_at': self.now} if silent else None,
                })
                self.service._state['last_completion_keys'].clear()
                self.service._completion_scan_fp.clear()
                self.scan(records=records)
                self.assertEqual(self.channel.delivered, [])
                self.assertEqual(self.SID in self.service._state['last_completion_keys'], silent)
                self.assertEqual(self.SID in self.service._state['active_sessions'], not silent)

    def test_final_and_merge_only_and_new_human_reply_and_error_are_delivered(self):
        cases = (
            ('最终验收通过', {}),
            ('代码已完成。\n<tower-merge-to-main />', {}),
            ('新的追问已回答', {'auto_merge_armed': True, 'auto_merge_on_complete': True,
                'last_human_turn_at': self.now + 1,
                'deferred_deploy': {'requested': True, 'source': 'agent_handoff', 'at': self.now,
                                   'turn_at': self.now, 'handoff_recorded_at': self.now}}),
            ('', {'pending_post_deploy_continuation': {'batch_id': 'batch', 'turn_at': self.now}}),
        )
        for i, (text, meta) in enumerate(cases):
            with self.subTest(text=text):
                self.service._state['last_completion_keys'].clear()
                self.service._completion_scan_fp.clear()
                self.final['text'] = text
                self.task['last_error'] = '需要人工介入' if i == 3 else None
                self.store.update_worktree_meta(self.SID, {
                    'auto_merge_armed': False, 'auto_merge_on_complete': True, 'auto_deploy_after_merge': True,
                    'pending_post_deploy_continuation': None, 'deferred_deploy': {}, 'last_human_turn_at': 0, **meta,
                })
                self.board.followups[self.SID] = {'status': 'completed', 'submitted_at': self.now,
                                                'client_request_id': 'final-' + str(i)}
                raw = {'messages': [{'role': 'user', 'text': '修改', 'timestamp': self.now}, self.final]}
                with patch.object(transcripts, 'read_raw_host_transcript', return_value=raw):
                    self.scan(records=worktree_handlers.completion_notification_records(self.board))
                self.assertEqual(len(self.channel.delivered), i + 1)
                if i == 1:
                    self.assertTrue(self.store.get_worktree(self.SID)['meta']['auto_merge_armed'])
                    self.assertFalse(self.store.get_worktree(self.SID)['meta']['deferred_deploy'].get('requested'))
                self.assertEqual(self.channel.delivered[-1][1]['failed'], i == 3)

    def test_confirmation_pending_is_not_an_active_followup(self):
        self.board.followups[self.SID] = {'status': 'running', 'confirmation_pending': True}
        self.scan()
        self.read.assert_called_once()
        self.assertEqual(self.channel.delivered, [])
        self.assertIn(self.SID, self.service._state['last_completion_keys'])


if __name__ == '__main__':
    unittest.main()
