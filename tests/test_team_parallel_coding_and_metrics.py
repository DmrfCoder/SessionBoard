"""Tests for lightweight scope-based parallel coding, same-role read-only multi-instance
parallelism, 7-tuple delegation checkpointing, and Codex follow-up token-metrics cache race fix.
"""
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Barrier, Lock
import time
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


def _git(cwd, *args):
    subprocess.run(
        ['git', '-C', str(cwd), *args],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


class TeamParallelCodingAndMetricsTests(unittest.TestCase):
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

    def _init_session(self, sid, cfg=None, *, git_repo=False):
        if git_repo:
            _git(self.workspace, 'init', '-q')
            _git(self.workspace, 'config', 'user.email', 'test@example.com')
            _git(self.workspace, 'config', 'user.name', 'Test')
            (self.workspace / 'tatai' / 'core').mkdir(parents=True, exist_ok=True)
            (self.workspace / 'web' / 'src').mkdir(parents=True, exist_ok=True)
            (self.workspace / 'tests').mkdir(parents=True, exist_ok=True)
            (self.workspace / 'tatai' / 'core' / 'a.py').write_text('val = 1\n', encoding='utf-8')
            (self.workspace / 'web' / 'src' / 'b.js').write_text('export const b = 1;\n', encoding='utf-8')
            _git(self.workspace, 'add', '.')
            _git(self.workspace, 'commit', '-q', '-m', 'init')

        now = time.time()
        self.board.sessions[sid] = {
            'session_id': sid,
            'provider': 'antigravity',
            'is_team_root': True,
            'title': '并行与指标测试',
            'cwd': str(self.workspace),
            'project_name': 'workspace',
            'created_at': now,
            'updated_at': now,
            'last_activity_at': now,
            'status': 'completed',
            'observed_by_board': True,
        }
        cfg = cfg or teams.daily_dev_preset()
        cfg['final_gate']['enabled'] = False
        teams.enable_team_session(sid, cfg, data_dir=self.data)
        return cfg

    # ----- 1. Codex reused-worker token metrics cache race fix -----

    def test_usage_signature_and_extract_step_turn_metrics_flush_wait_and_stale_guard(self):
        self.assertIsNone(team_orchestrator._usage_signature(None, None))
        self.assertIsNone(team_orchestrator._usage_signature({'total_tokens': True}, False))
        self.assertEqual(team_orchestrator._usage_signature(None, 209757), ('tok', 209757))
        self.assertEqual(
            team_orchestrator._usage_signature({
                'total_tokens': 1735570,
                'input_tokens': 1200000,
                'cache_read_tokens': 500000,
                'output_tokens': 35570,
            }),
            (1735570, 1200000, 500000, 0, 35570, 0),
        )
        self.assertEqual(
            team_orchestrator._usage_signature({
                'tokens': 209757,
                'input_tokens': 100000,
                'cache_read_tokens': 100000,
                'cache_write_tokens': 2000,
                'output_tokens': 7757,
                'reasoning_tokens': 500,
            }),
            (209757, 100000, 100000, 2000, 7757, 500),
        )

        wsid = 'codex-race-worker-1'
        hop1_usage = {
            'total_tokens': 1735570,
            'input_tokens': 1200000,
            'cache_read_tokens': 500000,
            'cache_write_tokens': 0,
            'output_tokens': 35570,
        }
        pre_sig = team_orchestrator._usage_signature(hop1_usage)
        self.board.sessions[wsid] = {
            'session_id': wsid,
            'provider': 'codex',
            'last_turn_usage': dict(hop1_usage),
            'last_turn_tokens': 1735570,
        }

        # Case A: Disk falls back to stale 1,735,570 across all retries -> drop tokens rather than double-counting!
        stale_msgs = [
            {'role': 'user', 'text': 'hop1'},
            {'role': 'assistant', 'text': 'hop1 ok', 'turn_metrics': {'tokens': 1735570, 'input_tokens': 1200000, 'cache_read_tokens': 500000, 'cache_write_tokens': 0, 'output_tokens': 35570}},
            {'role': 'user', 'text': 'hop2'},
            {'role': 'assistant', 'text': 'hop2 ok', 'turn_metrics': {'tokens': 1735570, 'input_tokens': 1200000, 'cache_read_tokens': 500000, 'cache_write_tokens': 0, 'output_tokens': 35570}},
        ]
        with patch.object(team_orchestrator, 'read_raw_host_transcript', return_value={'messages': stale_msgs}) as read_mock, \
             patch.object(team_orchestrator.time, 'sleep') as sleep_mock:
            m_stale = team_orchestrator._extract_step_turn_metrics(
                self.board, wsid, baseline_count=2, pre_usage_sig=pre_sig,
                is_reused_worker=True, duration_ms=1234, allow_flush_wait=True,
            )
        self.assertEqual(m_stale, {'duration_ms': 1234})
        self.assertNotIn('tokens', m_stale)
        self.assertEqual(read_mock.call_count, 3)
        self.assertEqual(sleep_mock.call_count, 2)

        # Case B: Disk initially stale on attempts 0 & 1, then flushes Hop 2's 209,757 on attempt 2!
        hop2_msgs = stale_msgs[:3] + [
            {'role': 'assistant', 'text': 'hop2 ok', 'turn_metrics': {'tokens': 209757, 'input_tokens': 150000, 'cache_read_tokens': 50000, 'cache_write_tokens': 0, 'output_tokens': 9757}},
        ]
        with patch.object(team_orchestrator, 'read_raw_host_transcript', side_effect=[
            {'messages': stale_msgs},
            {'messages': stale_msgs},
            {'messages': hop2_msgs},
        ]) as read_mock2, patch.object(team_orchestrator.time, 'sleep') as sleep_mock2:
            m_flushed = team_orchestrator._extract_step_turn_metrics(
                self.board, wsid, baseline_count=2, pre_usage_sig=pre_sig,
                is_reused_worker=True, duration_ms=456, allow_flush_wait=True,
            )
        self.assertEqual(read_mock2.call_count, 3)
        self.assertEqual(sleep_mock2.call_count, 2)
        self.assertEqual(m_flushed['tokens'], 209757)
        self.assertEqual(m_flushed['input_tokens'], 150000)
        self.assertEqual(m_flushed['output_tokens'], 9757)
        self.assertEqual(m_flushed['duration_ms'], 456)

        # Case C: Fresh session (non-reused) with empty transcript and mocked wtask['last_turn_usage'] -> records normally
        fresh_sid = 'codex-fresh-worker-1'
        self.board.sessions[fresh_sid] = {
            'session_id': fresh_sid,
            'provider': 'codex',
            'last_turn_usage': {
                'total_tokens': 42000,
                'input_tokens': 30000,
                'cache_read_tokens': 10000,
                'cache_write_tokens': 0,
                'output_tokens': 2000,
            },
        }
        with patch.object(team_orchestrator, 'read_raw_host_transcript', return_value={'messages': []}):
            m_fresh = team_orchestrator._extract_step_turn_metrics(
                self.board, fresh_sid, baseline_count=0, pre_usage_sig=None,
                is_reused_worker=False, duration_ms=800,
            )
        self.assertEqual(m_fresh['tokens'], 42000)
        self.assertEqual(m_fresh['input_tokens'], 30000)
        self.assertEqual(m_fresh['output_tokens'], 2000)
        self.assertEqual(m_fresh['duration_ms'], 800)

        # Case D: <tower-wait> wakeup producing two independent turn_metrics in delta_msgs sums fields
        wait_msgs = [
            {'role': 'user', 'text': 'hop1'},
            {'role': 'assistant', 'text': 'hop1 ok', 'turn_metrics': {'tokens': 1735570}},
            {'role': 'user', 'text': 'hop2'},
            {'role': 'assistant', 'text': 'waiting', 'turn_metrics': {'tokens': 100000, 'input_tokens': 80000, 'cache_read_tokens': 10000, 'cache_write_tokens': 0, 'output_tokens': 10000}},
            {'role': 'user', 'text': 'wakeup'},
            {'role': 'assistant', 'text': 'final', 'turn_metrics': {'tokens': 109757, 'input_tokens': 70000, 'cache_read_tokens': 30000, 'cache_write_tokens': 0, 'output_tokens': 9757, 'reasoning_tokens': 500}},
        ]
        with patch.object(team_orchestrator, 'read_raw_host_transcript', return_value={'messages': wait_msgs}):
            m_wait = team_orchestrator._extract_step_turn_metrics(
                self.board, wsid, baseline_count=2, pre_usage_sig=pre_sig,
                is_reused_worker=True, duration_ms=999,
            )
        self.assertEqual(m_wait['tokens'], 209757)
        self.assertEqual(m_wait['input_tokens'], 150000)
        self.assertEqual(m_wait['cache_read_tokens'], 40000)
        self.assertEqual(m_wait['output_tokens'], 19757)
        self.assertEqual(m_wait['reasoning_tokens'], 500)

    def test_reused_codex_worker_step_prefers_disk_delta_over_stale_memory_end_to_end(self):
        sid = '3b000001-0000-4000-8000-000000000001'
        cfg = teams.daily_dev_preset()
        for r in cfg['roles']:
            if r['id'] == 'coder':
                r['host'] = 'codex'
                r['session_policy'] = 'reuse'
        self._init_session(sid, cfg)

        wsid = 'codex-worker-reused-e2e'
        hop1_usage = {
            'total_tokens': 1735570,
            'input_tokens': 1200000,
            'cache_read_tokens': 500000,
            'cache_write_tokens': 0,
            'output_tokens': 35570,
        }
        transcript_store = {wsid: []}
        lead_calls = {'n': 0}
        coder_calls = {'n': 0}

        def fake_read_raw(board, session_id):
            return {'messages': list(transcript_store.get(session_id) or [])}

        def fake_exec(role, full_prompt, instruction):
            if role['id'] == 'lead':
                lead_calls['n'] += 1
                if lead_calls['n'] == 1:
                    return ('<tower-delegate to="coder">第1棒实现</tower-delegate>', sid)
                if lead_calls['n'] == 2:
                    return ('<tower-delegate to="coder">第2棒追问修复</tower-delegate>', sid)
                return ('全部完成', sid)
            coder_calls['n'] += 1
            if coder_calls['n'] == 1:
                self.board.sessions[wsid] = {
                    'session_id': wsid,
                    'provider': 'codex',
                    'last_turn_usage': dict(hop1_usage),
                    'last_turn_tokens': 1735570,
                }
                transcript_store[wsid].extend([
                    {'role': 'user', 'text': 'hop1'},
                    {
                        'role': 'assistant',
                        'text': '第1棒完成',
                        'turn_metrics': {
                            'tokens': 1735570,
                            'input_tokens': 1200000,
                            'cache_read_tokens': 500000,
                            'cache_write_tokens': 0,
                            'output_tokens': 35570,
                        },
                    },
                ])
                return ('第1棒完成', wsid)

            # Hop 2: memory STILL lags with Hop 1's 1,735,570, while disk JSONL already wrote Hop 2's 209,757!
            transcript_store[wsid].extend([
                {'role': 'user', 'text': 'hop2'},
                {
                    'role': 'assistant',
                    'text': '第2棒修复完成',
                    'turn_metrics': {
                        'tokens': 209757,
                        'input_tokens': 150000,
                        'cache_read_tokens': 50000,
                        'cache_write_tokens': 0,
                        'output_tokens': 9757,
                    },
                },
            ])
            return ('第2棒修复完成', wsid)

        with patch.object(team_orchestrator, 'read_raw_host_transcript', side_effect=fake_read_raw):
            team_orchestrator.start_team_turn(self.board, sid, prompt='执行两棒 Codex 修复', worker_executor=fake_exec)
            self.assertTrue(_wait_until(
                lambda: (teams.public_session_info(sid, data_dir=self.data) or {}).get('status') == 'idle'
                and not team_orchestrator.is_team_run_active(sid)
            ))

        coder_replies = [
            e['meta']['turn_metrics']
            for e in teams.list_ledger_entries(sid)
            if e['entry_kind'] == 'role_reply' and e['role_id'] == 'coder'
        ]
        self.assertEqual(len(coder_replies), 2)
        self.assertEqual(coder_replies[0]['tokens'], 1735570)
        self.assertEqual(coder_replies[1]['tokens'], 209757)
        self.assertEqual(coder_replies[1]['input_tokens'], 150000)
        self.assertEqual(coder_replies[1]['output_tokens'], 9757)

    # ----- 2. Same-role read-only multi-instance parallel & standard serial -----

    def test_same_role_readonly_multi_instance_parallel_and_standard_serial(self):
        sid = '3b000002-0000-4000-8000-000000000002'
        cfg = teams.daily_dev_preset()
        self._init_session(sid, cfg)

        # Pre-bind a main `researcher` session to verify parallel clones do NOT overwrite it
        teams.bind_worker_session(sid, 'researcher', 'main-researcher-sid', 'antigravity', 'main-res-nat')

        barrier = Barrier(3, timeout=3.0)
        lead_calls = {'n': 0}
        observed_slots = {}
        observed_lock = Lock()
        lead_second_prompt = {}
        ops_inflight = {'n': 0, 'max': 0}
        ops_lock = Lock()
        worker_seq = {'n': 0}

        def fake_exec(role, full_prompt, instruction):
            rid = role['id']
            if rid == 'lead':
                lead_calls['n'] += 1
                if lead_calls['n'] == 1:
                    return (
                        '<tower-delegate to="researcher" slice="模块A">调研模块 A</tower-delegate>\n'
                        '<tower-delegate to="researcher" slice="模块B">调研模块 B</tower-delegate>\n'
                        '<tower-delegate to="reviewer">审阅架构</tower-delegate>',
                        sid,
                    )
                if lead_calls['n'] == 2:
                    lead_second_prompt['text'] = instruction
                    return (
                        '<tower-delegate to="ops">检查节点 1</tower-delegate>\n'
                        '<tower-delegate to="ops">检查节点 2</tower-delegate>',
                        sid,
                    )
                return ('全部完成', sid)

            if rid == 'ops':
                with ops_lock:
                    ops_inflight['n'] += 1
                    ops_inflight['max'] = max(ops_inflight['max'], ops_inflight['n'])
                try:
                    time.sleep(0.03)
                    return (f'ops:{instruction}', f'w-ops-{instruction[-1]}')
                finally:
                    with ops_lock:
                        ops_inflight['n'] -= 1

            with observed_lock:
                worker_seq['n'] += 1
                my_wsid = f"w-{rid}-{worker_seq['n']}"
            barrier.wait()
            pub = teams.public_session_info(sid, data_dir=self.data)
            with observed_lock:
                key = f"{rid}:{instruction}"
                observed_slots[key] = list(pub['active_roles'])
            # Stagger completion: reviewer fastest, 模块A slowest
            if rid == 'reviewer':
                time.sleep(0.01)
            elif '模块 B' in instruction:
                time.sleep(0.04)
            else:
                time.sleep(0.08)
            return (f'{rid}:{instruction} done', my_wsid)

        team_orchestrator.start_team_turn(self.board, sid, prompt='并发只读调研', worker_executor=fake_exec)
        self.assertTrue(_wait_until(
            lambda: (teams.public_session_info(sid, data_dir=self.data) or {}).get('status') == 'idle'
            and not team_orchestrator.is_team_run_active(sid)
        ))

        # All 3 read-only workers observed 3 concurrent slots (with 2 distinct researcher slot_ids)
        self.assertEqual(len(observed_slots), 3)
        for slots in observed_slots.values():
            self.assertEqual(len(slots), 3)
            self.assertEqual([s['role_id'] for s in slots], ['researcher', 'researcher', 'reviewer'])
            self.assertEqual(slots[0]['slot_id'], 'researcher#1')
            self.assertEqual(slots[0]['instance_index'], 1)
            self.assertEqual(slots[0]['slice_label'], '模块A')
            self.assertEqual(slots[1]['slot_id'], 'researcher#2')
            self.assertEqual(slots[1]['instance_index'], 2)
            self.assertEqual(slots[1]['slice_label'], '模块B')
            self.assertNotIn('slot_id', slots[2])

        # Fixed concurrency slot pool: ordinal 1 reuses `researcher`, ordinal 2 binds `researcher#slot2`
        info = teams.get_team_session(sid)
        self.assertIn('researcher', info['workers'])
        self.assertIn('researcher#slot2', info['workers'])
        pool_workers = [info['workers']['researcher'], info['workers']['researcher#slot2']]
        self.assertEqual(len({w['worker_session_id'] for w in pool_workers}), 2)
        for w in pool_workers:
            self.assertEqual(teams.root_for_worker_session(w['worker_session_id'], data_dir=self.data), sid)

        # Feedback & ledger committed strictly in original delegation order with slice titles
        fb = lead_second_prompt['text']
        self.assertIn('[@researcher 仓库调研员 · 模块A 执行反馈]', fb)
        self.assertIn('[@researcher 仓库调研员 · 模块B 执行反馈]', fb)
        self.assertLess(fb.index('模块A 执行反馈'), fb.index('模块B 执行反馈'))
        self.assertLess(fb.index('模块B 执行反馈'), fb.index('@reviewer'))

        entries = teams.list_ledger_entries(sid)
        first_batch_replies = [
            e for e in entries
            if e['entry_kind'] == 'role_reply' and e['role_id'] in {'researcher', 'reviewer'}
        ]
        self.assertEqual([e['meta'].get('slice_label') for e in first_batch_replies], ['模块A', '模块B', None])
        self.assertEqual([e['meta'].get('instance_index') for e in first_batch_replies], [1, 2, None])

        # Standard role (`ops`) did NOT run concurrently with itself
        self.assertEqual(ops_inflight['max'], 1)

    # ----- 3. Lightweight scope-based zero-overlap parallel coding & auto-degradation -----

    def test_parallel_write_with_disjoint_scopes_runs_concurrently_and_attributes_files(self):
        sid = '3b000003-0000-4000-8000-000000000003'
        cfg = teams.daily_dev_preset()
        self._init_session(sid, cfg, git_repo=True)
        teams.bind_worker_session(sid, 'coder', 'main-coder-sid', 'claude', 'main-coder-nat')

        barrier = Barrier(2, timeout=3.0)
        lead_calls = {'n': 0}
        seen_prompts = {}
        observed_active = []
        active_lock = Lock()
        lead_second_prompt = {}

        def fake_exec(role, full_prompt, instruction):
            if role['id'] == 'lead':
                lead_calls['n'] += 1
                if lead_calls['n'] == 1:
                    return (
                        '<tower-delegate to="coder" slice="可逆开关" scope="tatai/core/a.py,tests/test_a.py">实现可逆开关</tower-delegate>\n'
                        '<tower-delegate to="coder" slice="前端渲染" scope="web/src/b.js,tests/test_b.cjs">实现前端渲染</tower-delegate>',
                        sid,
                    )
                lead_second_prompt['text'] = instruction
                return ('双路编码已合并验收通过', sid)

            barrier.wait()
            pub = teams.public_session_info(sid, data_dir=self.data)
            with active_lock:
                observed_active.append(list(pub['active_roles']))
            if '可逆开关' in instruction:
                seen_prompts['a'] = full_prompt
                (self.workspace / 'tatai' / 'core' / 'a.py').write_text('val = 42\n', encoding='utf-8')
                time.sleep(0.06)
                return ('开关已实现', 'w-coder-a')
            seen_prompts['b'] = full_prompt
            (self.workspace / 'web' / 'src' / 'b.js').write_text('export const b = 99;\n', encoding='utf-8')
            time.sleep(0.02)
            return ('前端已实现', 'w-coder-b')

        team_orchestrator.start_team_turn(
            self.board,
            sid,
            prompt='请重构并跑全量回归，实现可逆开关和前端渲染',
            worker_executor=fake_exec,
        )
        self.assertTrue(_wait_until(
            lambda: (teams.public_session_info(sid, data_dir=self.data) or {}).get('status') == 'idle'
            and not team_orchestrator.is_team_run_active(sid)
        ))

        # Active slots carried slot_id, instance_index, slice_label, scope_paths
        self.assertEqual(len(observed_active), 2)
        for slots in observed_active:
            self.assertEqual([s['slot_id'] for s in slots], ['coder#1', 'coder#2'])
            self.assertEqual([s['instance_index'] for s in slots], [1, 2])
            self.assertEqual([s['slice_label'] for s in slots], ['可逆开关', '前端渲染'])
            self.assertEqual(slots[0]['scope_paths'], ['tatai/core/a.py', 'tests/test_a.py'])
            self.assertEqual(slots[1]['scope_paths'], ['web/src/b.js', 'tests/test_b.cjs'])

        # Parallel scope note + targeted verification (never auto_full during parallel write!)
        self.assertIn('同目录并行文件边界纪律', seen_prompts['a'])
        self.assertIn('tatai/core/a.py, tests/test_a.py', seen_prompts['a'])
        self.assertIn('web/src/b.js, tests/test_b.cjs', seen_prompts['a'])
        self.assertIn('本单验证档位【精准局部快测 L1】', seen_prompts['a'])
        self.assertNotIn('本单验证档位【全量回归 L2】', seen_prompts['a'])
        self.assertIn('同目录并行文件边界纪律', seen_prompts['b'])
        self.assertIn('本单验证档位【精准局部快测 L1】', seen_prompts['b'])

        # Fixed concurrency slot pool: ordinal 1 reuses `coder`, ordinal 2 binds `coder#slot2`
        info = teams.get_team_session(sid)
        self.assertIn('coder', info['workers'])
        self.assertIn('coder#slot2', info['workers'])
        pool_coders = [info['workers']['coder'], info['workers']['coder#slot2']]
        self.assertEqual(len({w['worker_session_id'] for w in pool_coders}), 2)
        for w in pool_coders:
            self.assertEqual(teams.root_for_worker_session(w['worker_session_id'], data_dir=self.data), sid)

        # Handoffs, replies, changed_files attribution, and feedback titles
        entries = teams.list_ledger_entries(sid)
        handoffs = [e['meta'] for e in entries if e['entry_kind'] == 'handoff' and e['meta'].get('to_mention') == 'coder']
        self.assertEqual(len(handoffs), 2)
        self.assertEqual(handoffs[0]['parallel_size'], 2)
        self.assertEqual(handoffs[0]['parallel_batch_id'], handoffs[1]['parallel_batch_id'])
        self.assertEqual(handoffs[0]['slice_label'], '可逆开关')
        self.assertEqual(handoffs[0]['scope_paths'], ['tatai/core/a.py', 'tests/test_a.py'])
        self.assertEqual(handoffs[1]['slice_label'], '前端渲染')
        self.assertEqual(handoffs[1]['scope_paths'], ['web/src/b.js', 'tests/test_b.cjs'])

        coder_replies = [e['meta'] for e in entries if e['entry_kind'] == 'role_reply' and e['role_id'] == 'coder']
        self.assertEqual(len(coder_replies), 2)
        self.assertEqual(coder_replies[0]['slice_label'], '可逆开关')
        self.assertEqual(coder_replies[0]['scope_paths'], ['tatai/core/a.py', 'tests/test_a.py'])
        self.assertEqual(coder_replies[0]['instance_index'], 1)
        self.assertEqual(coder_replies[0]['parallel_size'], 2)
        self.assertEqual(coder_replies[0]['changed_files'], ['tatai/core/a.py'])
        self.assertEqual(coder_replies[1]['slice_label'], '前端渲染')
        self.assertEqual(coder_replies[1]['scope_paths'], ['web/src/b.js', 'tests/test_b.cjs'])
        self.assertEqual(coder_replies[1]['instance_index'], 2)
        self.assertEqual(coder_replies[1]['parallel_size'], 2)
        self.assertEqual(coder_replies[1]['changed_files'], ['web/src/b.js'])

        fb = lead_second_prompt['text']
        self.assertIn('[@coder 编码工程师 · 可逆开关 执行反馈]', fb)
        self.assertIn('[@coder 编码工程师 · 前端渲染 执行反馈]', fb)
        self.assertLess(fb.index('可逆开关 执行反馈'), fb.index('前端渲染 执行反馈'))

        # Direct unit check for `_filter_files_by_scope` deletion & empty-intersection fallback
        self.assertEqual(
            team_orchestrator._filter_files_by_scope(
                ['tatai/core/a.py (已删除/还原)', 'web/src/b.js'],
                ['tatai/core/a.py'],
            ),
            ['tatai/core/a.py (已删除/还原)'],
        )
        self.assertEqual(
            team_orchestrator._filter_files_by_scope(['README.md'], ['tatai/core/a.py']),
            ['README.md'],
        )

    def test_parallel_write_degrades_to_serial_when_scope_missing_overlapping_broad_or_disabled(self):
        cases = [
            (
                'missing_scope',
                '<tower-delegate to="coder" slice="A">改A</tower-delegate>'
                '<tower-delegate to="coder" slice="B">改B</tower-delegate>',
            ),
            (
                'overlapping_parent_child_scope',
                '<tower-delegate to="coder" slice="A" scope="tatai/core">改A</tower-delegate>'
                '<tower-delegate to="coder" slice="B" scope="tatai/core/a.py">改B</tower-delegate>',
            ),
            (
                'identical_file_scope',
                '<tower-delegate to="coder" slice="A" scope="tatai/core/a.py">改A</tower-delegate>'
                '<tower-delegate to="coder" slice="B" scope="tatai/core/a.py">改B</tower-delegate>',
            ),
            (
                'broad_dot_or_glob_scope',
                '<tower-delegate to="coder" slice="A" scope=".">改A</tower-delegate>'
                '<tower-delegate to="coder" slice="B" scope="*">改B</tower-delegate>',
            ),
            (
                'explicit_parallel_false',
                '<tower-delegate to="coder" slice="A" scope="tatai/core/a.py">改A</tower-delegate>'
                '<tower-delegate to="coder" slice="B" scope="web/src/b.js" parallel="false">改B</tower-delegate>',
            ),
        ]

        for idx, (label, del_xml) in enumerate(cases):
            with self.subTest(case=label):
                sid = f'3b00001{idx}-0000-4000-8000-00000000001{idx}'
                cfg = teams.daily_dev_preset()
                self._init_session(sid, cfg)
                inflight = {'n': 0, 'max': 0}
                lock = Lock()
                lead_calls = {'n': 0}

                def fake_exec(role, full_prompt, instruction, xml=del_xml, root_sid=sid):
                    if role['id'] == 'lead':
                        lead_calls['n'] += 1
                        if lead_calls['n'] == 1:
                            return (xml, root_sid)
                        return ('顺序完成', root_sid)
                    with lock:
                        inflight['n'] += 1
                        inflight['max'] = max(inflight['max'], inflight['n'])
                    try:
                        time.sleep(0.03)
                        return (f'done:{instruction}', f'w-{instruction}')
                    finally:
                        with lock:
                            inflight['n'] -= 1

                team_orchestrator.start_team_turn(self.board, sid, prompt=label, worker_executor=fake_exec)
                self.assertTrue(_wait_until(
                    lambda s=sid: (teams.public_session_info(s, data_dir=self.data) or {}).get('status') == 'idle'
                    and not team_orchestrator.is_team_run_active(s)
                ))
                self.assertEqual(inflight['max'], 1, f'{label} unexpectedly overlapped!')
                handoffs = [
                    e['meta'] for e in teams.list_ledger_entries(sid)
                    if e['entry_kind'] == 'handoff' and e['meta'].get('to_mention') == 'coder'
                ]
                self.assertEqual(len(handoffs), 2)
                self.assertTrue(all('parallel_batch_id' not in h for h in handoffs))

    def test_parallel_write_respects_convergence_cycle_guard_and_checkpoint_roundtrip(self):
        # New files advance the wave. Repeating an overlapping file and then making no changes stalls twice.
        sid = '3b000004-0000-4000-8000-000000000004'
        cfg = teams.daily_dev_preset()
        cfg['max_role_cycles'] = 2
        cfg['max_hops'] = 20
        self._init_session(sid, cfg, git_repo=True)

        lead_calls = {'n': 0}
        coder_calls = {'n': 0}
        coder_lock = Lock()

        def fake_exec(role, full_prompt, instruction):
            if role['id'] == 'lead':
                lead_calls['n'] += 1
                if lead_calls['n'] == 1:
                    return ('<tower-delegate to="coder" scope="tatai/core/init.py">首轮修复</tower-delegate>', sid)
                if lead_calls['n'] == 2:
                    return (
                        '<tower-delegate to="coder" slice="A" scope="tatai/core/new.py">切片A</tower-delegate>\n'
                        '<tower-delegate to="coder" slice="B" scope="web/src/b.js">切片B</tower-delegate>',
                        sid,
                    )
                return (
                    f'<tower-delegate to="coder" slice="B" scope="web/src/b.js">波{lead_calls["n"]}复查</tower-delegate>',
                    sid,
                )
            with coder_lock:
                coder_calls['n'] += 1
                idx = coder_calls['n']
            file_path = {
                '首轮修复': 'tatai/core/init.py',
                '切片A': 'tatai/core/new.py',
                '切片B': 'web/src/b.js',
                '波3复查': 'web/src/b.js',
            }.get(instruction)
            if file_path:
                (self.workspace / file_path).write_text(f'# change {idx}\n', encoding='utf-8')
            return (f'coder#{idx} done', f'w-coder-{idx}')

        team_orchestrator.start_team_turn(self.board, sid, prompt='收敛限流测试', worker_executor=fake_exec)
        self.assertTrue(_wait_until(
            lambda: (teams.public_session_info(sid, data_dir=self.data) or {}).get('status') == 'paused_checkpoint'
            and not team_orchestrator.is_team_run_active(sid)
        ))
        self.assertEqual(coder_calls['n'], 5)
        pub = teams.public_session_info(sid, data_dir=self.data)
        self.assertEqual(pub['hop_count'], 4)
        cp = pub['checkpoint']
        self.assertEqual(cp['kind'], 'convergence_guard')
        self.assertEqual((cp['stall_kind'], cp['stall_count']), ('role_stall', 2))
        self.assertEqual(cp['pending_instruction'], '波5复查')
        self.assertEqual(cp['next_role_id'], 'coder')
        self.assertEqual(cp['slice'], 'B')
        self.assertEqual(cp['scope'], ['web/src/b.js'])

        # 2) Serialization + checkpoint resume preserves 7-tuple parallel_meta cleanly
        by_id = {r['id']: r for r in cfg['roles']}
        ser_7 = team_orchestrator._serialize_delegation_item(
            (
                by_id['coder'], '修 B', False, 'medium', True, 'targeted',
                {'slice': '切片B', 'scope': ['web/src/b.js'], 'parallel': False},
            ),
            handoff_logged=True,
        )
        self.assertEqual(ser_7, {
            'role_id': 'coder',
            'brief': '修 B',
            'allow_cli_fallback': False,
            'effort_override': 'medium',
            'force_fresh': True,
            'verify_mode': 'targeted',
            'slice': '切片B',
            'scope': ['web/src/b.js'],
            'parallel': False,
            'handoff_logged': True,
        })
        self.assertEqual(
            team_orchestrator._normalize_delegation_tuple((by_id['coder'], 'x', False, None), include_parallel=True),
            (by_id['coder'], 'x', False, None, False, None, {}),
        )
        self.assertEqual(
            team_orchestrator._normalize_delegation_tuple(
                (by_id['coder'], 'x', False, 'low', True, 'none', {'slice': ' s1 ', 'scope': ['./a.py']}),
                include_parallel=True,
            ),
            (by_id['coder'], 'x', False, 'low', True, 'none', {'slice': 's1', 'scope': ['a.py']}),
        )

        # Harness unavailable mid-parallel-batch -> pause -> resume preserves slice & scope
        sid_cp = '3b000005-0000-4000-8000-000000000005'
        self._init_session(sid_cp, teams.daily_dev_preset())
        allow_b = {'ok': False}
        resumed_meta = []

        def pause_resume_exec(role, full_prompt, instruction):
            if role['id'] == 'lead':
                if '执行反馈' not in instruction:
                    return (
                        '<tower-delegate to="coder" slice="切片A" scope="tatai/core/a.py">改A</tower-delegate>\n'
                        '<tower-delegate to="coder" slice="切片B" scope="web/src/b.js">改B</tower-delegate>',
                        sid_cp,
                    )
                return ('恢复完成', sid_cp)
            if '改B' in instruction and not allow_b['ok']:
                raise team_orchestrator._HarnessUnavailablePause(
                    role=role, host=role['host'], reason='桌面端暂离线', can_fallback_cli=True,
                )
            resumed_meta.append(instruction)
            return (f'ok:{instruction}', f'w-{len(resumed_meta)}')

        team_orchestrator.start_team_turn(self.board, sid_cp, prompt='中断恢复切片保留', worker_executor=pause_resume_exec)
        self.assertTrue(_wait_until(
            lambda: (teams.public_session_info(sid_cp, data_dir=self.data) or {}).get('status') == 'paused_checkpoint'
            and not team_orchestrator.is_team_run_active(sid_cp)
        ))
        cp2 = teams.public_session_info(sid_cp, data_dir=self.data)['checkpoint']
        self.assertEqual(cp2['slice'], '切片B')
        self.assertEqual(cp2['scope'], ['web/src/b.js'])

        allow_b['ok'] = True
        team_orchestrator.start_team_turn(
            self.board, sid_cp, resume_checkpoint=True, expected_checkpoint_id=cp2['checkpoint_id'],
            worker_executor=pause_resume_exec,
        )
        self.assertTrue(_wait_until(
            lambda: (teams.public_session_info(sid_cp, data_dir=self.data) or {}).get('status') == 'idle'
            and not team_orchestrator.is_team_run_active(sid_cp)
        ))
        replies = [e['meta'] for e in teams.list_ledger_entries(sid_cp) if e['entry_kind'] == 'role_reply' and e['role_id'] == 'coder']
        self.assertEqual([r.get('slice_label') for r in replies], ['切片A', '切片B'])
        self.assertEqual([r.get('scope_paths') for r in replies], [['tatai/core/a.py'], ['web/src/b.js']])

    def test_ops_progress_across_seven_dispatches_and_review_milestone(self):
        sid = '3b000020-0000-4000-8000-000000000020'
        cfg = self._init_session(sid, git_repo=True)
        self.assertEqual(cfg['max_role_cycles'], 3)
        ops_briefs = (
            '定位镜像构建停在 Ghidra 归档下载的原因',
            '使用本地预传归档制作 Apple 工具镜像并跑无网探针',
            '测量官方 iOS 固件下载速度并记录低速阈值',
            '提取真实 ARM64e 系统组件并检查伪代码结果',
            '比对线上 502 响应和旧进程退出时间线',
            '核查生产机 Nginx 站点配置和重载权限',
            '执行零中断切流发布并用连续探针验收',
        )
        tasks = [('ops', brief) for brief in ops_briefs[:-1]]
        tasks.extend((('coder', '实现优雅停机'), ('reviewer', '独立审查切流差异'), ('ops', ops_briefs[-1])))
        calls = []

        def worker(role, full_prompt, instruction):
            rid = role['id']
            if rid == 'lead':
                if '执行反馈' in instruction:
                    return ('已交付', sid)
                return (''.join(
                    f'<tower-delegate to="{target}" parallel="false">{brief}</tower-delegate>'
                    for target, brief in tasks
                ), sid)
            calls.append((rid, instruction))
            if rid == 'coder':
                (self.workspace / 'tatai/core/a.py').write_text('graceful_shutdown = True\n', encoding='utf-8')
            if rid == 'reviewer':
                return ('<tower-verdict status="PASS">独立审查通过</tower-verdict>', 'w-reviewer')
            return ('阶段结果已核实', f'w-{rid}')

        team_orchestrator.start_team_turn(self.board, sid, prompt='复现跨阶段交付', worker_executor=worker)
        self.assertTrue(_wait_until(
            lambda: not team_orchestrator.is_team_run_active(sid)
            and teams.public_session_info(sid, data_dir=self.data)['status'] == 'idle'
        ))
        self.assertEqual(calls, tasks)
        self.assertEqual(teams.public_session_info(sid, data_dir=self.data)['hop_count'], len(tasks))
        self.assertFalse(any(e['entry_kind'] == 'checkpoint' for e in teams.list_ledger_entries(sid)))

    def test_productive_mixed_phases_exceed_budget_with_or_without_convergence_guard(self):
        for max_hops, max_cycles, phase_count in ((20, 3, 5), (2, 0, 1)):
            with self.subTest(max_hops=max_hops, max_cycles=max_cycles):
                sid = f'3b000030-0000-4000-8000-{max_hops:012d}'
                cfg = teams.daily_dev_preset()
                cfg.update(max_hops=max_hops, max_role_cycles=max_cycles)
                self._init_session(sid, cfg, git_repo=True)
                phases = [f'模块{max_hops}-{i}' for i in range(phase_count)]
                targets = ('researcher', 'coder', 'ops', 'reviewer', 'qa')
                rounds = [(rid, phase) for phase in phases for rid in targets]
                teams.upsert_acceptance_items(sid, [f'{phase} 的集成检查须通过' for phase in phases])
                item_keys = dict(zip(phases, (item['item_key'] for item in teams.list_acceptance_items(sid))))
                completed = []
                closing_frames = []

                def worker(role, full_prompt, instruction):
                    rid = role['id']
                    if rid == 'lead':
                        if '执行反馈' not in instruction:
                            return (''.join(
                                f'<tower-delegate to="{target}" parallel="false" slice="{phase}">'
                                f'{phase}</tower-delegate>' for target, phase in rounds
                            ), sid)
                        closing_frames.append(teams.get_team_session(sid)['state']['inflight_checkpoint'])
                        return ('已汇总全部交付证据', sid)
                    completed.append((rid, instruction))
                    if rid == 'coder':
                        (self.workspace / f'{instruction}.py').write_text('verified = True\n', encoding='utf-8')
                    if rid == 'reviewer':
                        return ('<tower-verdict status="PASS">独立审查通过</tower-verdict>', 'w-reviewer')
                    if rid == 'qa':
                        cwd = str(self.workspace)
                        fingerprint = team_orchestrator._goal_tree_fingerprint(cwd, team_orchestrator._git_head_sha(cwd))
                        teams.apply_gate_acceptance_updates(sid, [
                            {'item_key': item_keys[phase], 'status': 'passed', 'evidence': '当前版本集成检查通过'}
                            for phase in phases[:phases.index(instruction) + 1]
                        ], verified_tree_sha=fingerprint)
                    return (f'{instruction} {rid} 阶段已核验', f'w-{rid}')

                team_orchestrator.start_team_turn(self.board, sid, prompt='验证持续有效推进', worker_executor=worker)
                self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid), timeout=30.0))

                pub = teams.public_session_info(sid, data_dir=self.data)
                self.assertEqual(pub['status'], 'idle', pub['last_error'])
                self.assertEqual((pub['hop_count'], pub['budget_hop_count']), (5 * phase_count, 0))
                self.assertEqual(completed, rounds)
                self.assertTrue(all(item['status'] == 'passed' for item in pub['acceptance_items']))
                self.assertNotIn('dynamic_safety_cap', closing_frames[0])
                self.assertEqual(closing_frames[0]['dynamic_convergence_state']['passed_acceptance_count'], phase_count)
                self.assertFalse(any(e['entry_kind'] == 'checkpoint' for e in teams.list_ledger_entries(sid)))

    def test_mixed_productive_and_stalled_waves_charge_one_budget_per_stalled_wave(self):
        sid = '3b000031-0000-4000-8000-000000000031'
        cfg = teams.daily_dev_preset()
        cfg.update(max_hops=4, max_role_cycles=0)
        self._init_session(sid, cfg)
        probe = '<tower-delegate to="ops" slice="探针" parallel="false">核验灰度探针</tower-delegate>'

        def worker(role, full_prompt, instruction):
            rid = role['id']
            if rid == 'lead':
                return (
                    '<tower-delegate to="researcher" parallel="false">梳理配置</tower-delegate>'
                    '<tower-delegate to="ops">检查服务配置</tower-delegate>'
                    '<tower-delegate to="qa">验证客户端入口</tower-delegate>'
                    '<tower-delegate to="coder">实现配置修复</tower-delegate>'
                    '<tower-delegate to="ops" slice="告警">核查失败告警</tower-delegate>'
                    '<tower-delegate to="qa" slice="告警">复核失败告警</tower-delegate>'
                    '<tower-delegate to="reviewer" parallel="false">审查变更</tower-delegate>'
                    + probe * 2
                    + '<tower-delegate to="coder">待派发的后续实现</tower-delegate>',
                    sid,
                )
            if rid == 'qa' or instruction == '核查失败告警':
                return ('检查失败：客户端入口不可用', f'w-{rid}')
            if rid == 'reviewer':
                return ('<tower-verdict status="REVISE">需补充边界检查</tower-verdict>', 'w-reviewer')
            return ('已执行并回传结果', f'w-{rid}')

        team_orchestrator.start_team_turn(self.board, sid, prompt='核对混合推进波次的预算', worker_executor=worker)
        self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))
        pub = teams.public_session_info(sid, data_dir=self.data)
        self.assertEqual(pub['status'], 'paused_checkpoint', pub['last_error'])
        # Wave 1 (researcher) + Wave 2 (ops ok + qa fail -> net progress exempt) + Wave 6 (probe #1) are exempt;
        # Wave 3 (coder empty write), Wave 4 (ops+qa all fail), Wave 5 (reviewer REVISE), Wave 7 (probe #2 repeat) charge 4/4.
        self.assertEqual((pub['hop_count'], pub['budget_hop_count']), (7, 4))
        cp = pub['checkpoint']
        self.assertEqual(
            (cp['kind'], cp['hop_limit_kind'], cp['hop_count'], cp['hop_limit'], cp['total_hop_count']),
            ('hop_limit_guard', 'budget', 4, 4, 7),
        )
        self.assertEqual(cp['pending_instruction'], '待派发的后续实现')
        self.assertIn('有效产出波次已免扣预算（累计已推进 7 波）', cp['reason'])
        self.assertIn('非产出/返修波次已消耗 4/4 预算', cp['reason'])
        convergence = cp['dynamic_convergence_state']
        self.assertEqual(convergence['rework_loop_streak'], 0)
        self.assertTrue(next(iter(convergence['rework_buckets'].values()))['pending_rework'])
        self.assertEqual(convergence['role_stall_counts']['qa'], 1)
        self.assertEqual(sorted(unit['stall_count'] for unit in convergence['unit_states']['qa'].values()), [1, 1])

        team_orchestrator.start_team_turn(
            self.board, sid, prompt='结束上一轮，开始新轮次',
            worker_executor=lambda *args: ('新轮次直接回复', sid),
        )
        self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))
        pub = teams.public_session_info(sid, data_dir=self.data)
        self.assertEqual((pub['status'], pub['hop_count'], pub['budget_hop_count']), ('idle', 0, 0))

    def test_parallel_review_pass_does_not_mask_a_failed_sibling(self):
        for both_review in (False, True):
            with self.subTest(both_review=both_review):
                sid = f'3b000032-0000-4000-8000-{int(both_review):012d}'
                cfg = teams.daily_dev_preset()
                cfg.update(max_hops=3, max_role_cycles=0)
                self._init_session(sid, cfg)
                ops_mode = ' mode="review" slice="integration" scope="integration.py"' if both_review else ''
                closing_frames = []

                def worker(role, full_prompt, instruction):
                    if role['id'] == 'lead':
                        if '执行反馈' in instruction:
                            closing_frames.append(teams.get_team_session(sid)['state']['inflight_checkpoint'])
                            return ('已汇总回执', sid)
                        return (
                            '<tower-delegate to="reviewer" slice="core" scope="core.py" parallel="false">初审边界</tower-delegate>'
                            f'<tower-delegate to="ops"{ops_mode} parallel="false">核对集成边界</tower-delegate>'
                            '<tower-delegate to="reviewer" slice="core" scope="core.py">审查本次返修</tower-delegate>'
                            f'<tower-delegate to="ops"{ops_mode}>核对集成边界</tower-delegate>'
                            '<tower-delegate to="qa" parallel="false">待派发的验收</tower-delegate>',
                            sid,
                        )
                    if role['id'] == 'reviewer':
                        if instruction == '初审边界':
                            return ('<tower-verdict status="REVISE">仍缺边界证据</tower-verdict>', 'w-reviewer')
                        return ('先前单测失败已修复。<tower-verdict status="PASS">通过</tower-verdict>', 'w-reviewer')
                    if role['id'] == 'qa':
                        return ('验收通过', 'w-qa')
                    if both_review:
                        return ('<tower-verdict status="REVISE">仍缺集成证据</tower-verdict>', 'w-ops')
                    return ('回归失败：集成入口不可用', 'w-ops')

                team_orchestrator.start_team_turn(self.board, sid, prompt='验证并行审查计费', worker_executor=worker)
                self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))

                pub = teams.public_session_info(sid, data_dir=self.data)
                if both_review:
                    self.assertEqual(pub['status'], 'paused_checkpoint', pub['last_error'])
                    self.assertEqual((pub['hop_count'], pub['budget_hop_count']), (3, 3))
                    cp = pub['checkpoint']
                    self.assertEqual((cp['kind'], cp['next_role_id']), ('hop_limit_guard', 'qa'))
                    convergence = cp['dynamic_convergence_state']
                    self.assertEqual(convergence['role_stall_counts'], {'ops': 1})
                    self.assertEqual(convergence['rework_loop_streak'], 0)
                    self.assertEqual([b['slice'] for b in convergence['rework_buckets'].values()], ['integration'])
                    self.assertEqual(convergence['last_revise_mention'], 'ops')
                else:
                    self.assertEqual(pub['status'], 'idle', pub['last_error'])
                    self.assertEqual((pub['hop_count'], pub['budget_hop_count']), (4, 2))
                    self.assertEqual(len(closing_frames), 1)
                    convergence = closing_frames[0]['dynamic_convergence_state']
                    self.assertEqual(convergence['role_stall_counts']['reviewer'], 0)
                    self.assertEqual(convergence['role_stall_counts']['ops'], 2)
                    self.assertEqual(convergence['rework_loop_streak'], 0)
                    self.assertEqual(convergence['rework_buckets'], {})
                replies = [entry for entry in teams.list_ledger_entries(sid)
                           if entry['entry_kind'] == 'role_reply' and entry['meta'].get('parallel_batch_id')]
                self.assertEqual([(entry['role_id'], entry['meta']['verdict']) for entry in replies],
                                 [('reviewer', 'PASS'), ('ops', 'REVISE' if both_review else None)])

    def test_parallel_writer_charges_budget_for_an_empty_sibling_slice(self):
        for slice_a_writes in (True, False):
            with self.subTest(slice_a_writes=slice_a_writes):
                sid = f'3b000033-0000-4000-8000-{int(slice_a_writes):012d}'
                cfg = teams.daily_dev_preset()
                cfg.update(max_hops=1, max_role_cycles=0)
                self._init_session(sid, cfg)
                closing_frames = []

                def worker(role, full_prompt, instruction):
                    if role['id'] == 'lead':
                        if '执行反馈' in instruction:
                            closing_frames.append(teams.get_team_session(sid)['state']['inflight_checkpoint'])
                            return ('已汇总回执', sid)
                        return (
                            '<tower-delegate to="coder" slice="A" scope="a.py">实现切片 A</tower-delegate>'
                            '<tower-delegate to="coder" slice="B" scope="b.py">实现切片 B</tower-delegate>'
                            '<tower-delegate to="qa">待派发的验收</tower-delegate>',
                            sid,
                        )
                    if role['id'] == 'qa':
                        return ('验收通过', 'w-qa')
                    if instruction == '实现切片 A' and slice_a_writes:
                        (self.workspace / 'a.py').write_text('enabled = True\n', encoding='utf-8')
                        return ('已实现开关', 'w-coder-a')
                    return ('已处理切片', f'w-coder-{"a" if instruction == "实现切片 A" else "b"}')

                team_orchestrator.start_team_turn(self.board, sid, prompt='验证并行写切片计费', worker_executor=worker)
                self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))

                pub = teams.public_session_info(sid, data_dir=self.data)
                if slice_a_writes:
                    self.assertEqual(pub['status'], 'idle', pub['last_error'])
                    self.assertEqual((pub['hop_count'], pub['budget_hop_count']), (2, 0))
                    self.assertEqual(len(closing_frames), 1)
                    self.assertEqual(closing_frames[0]['dynamic_convergence_state']['role_stall_counts']['coder'], 1)
                else:
                    self.assertEqual(pub['status'], 'paused_checkpoint', pub['last_error'])
                    self.assertEqual((pub['hop_count'], pub['budget_hop_count']), (1, 1))
                    cp = pub['checkpoint']
                    self.assertEqual((cp['kind'], cp['next_role_id']), ('hop_limit_guard', 'qa'))
                    self.assertEqual(cp['dynamic_convergence_state']['role_stall_counts'], {'coder': 1})
                slices = [entry['meta'] for entry in teams.list_ledger_entries(sid)
                          if entry['entry_kind'] == 'role_reply' and entry['role_id'] == 'coder']
                expected_a = ['a.py'] if slice_a_writes else []
                self.assertEqual([(meta['slice_label'], meta['scoped_changed_files']) for meta in slices],
                                 [('A', expected_a), ('B', [])])
                self.assertEqual(slices[0]['parallel_batch_id'], slices[1]['parallel_batch_id'])

    def test_distinct_first_review_rejections_do_not_pause_writes_or_further_reviews(self):
        sid = '3b000036-0000-4000-8000-000000000036'
        self._init_session(sid, git_repo=True)
        slices = ('anchors', 'backfetch', 'benchmark')
        calls = []
        closing_frames = []

        def worker(role, full_prompt, instruction):
            rid = role['id']
            if rid == 'lead':
                if '执行反馈' in instruction:
                    closing_frames.append(teams.get_team_session(sid)['state']['inflight_checkpoint'])
                    return '完成首审与返修派发', sid
                orders = [
                    f'<tower-delegate to="reviewer" slice="{name}" scope="tatai/core/{name}.py" parallel="false">'
                    f'初审 {name}</tower-delegate>' for name in slices
                ]
                orders += [
                    '<tower-delegate to="coder" slice="anchors" scope="tatai/core/anchors.py">返修 anchors</tower-delegate>',
                    '<tower-delegate to="reviewer" slice="index" scope="tatai/core/index.py">初审 index</tower-delegate>',
                ]
                return ''.join(orders), sid
            calls.append((rid, instruction))
            if rid == 'coder':
                (self.workspace / 'tatai/core/anchors.py').write_text('anchor = 1\n', encoding='utf-8')
                return '已修复锚点', 'w-coder'
            verdict = 'PASS' if instruction == '初审 index' else 'REVISE'
            return f'<tower-verdict status="{verdict}">已审查该分片</tower-verdict>', 'w-reviewer'

        team_orchestrator.start_team_turn(self.board, sid, prompt='逐片首审并派发返修', worker_executor=worker)
        self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))
        pub = teams.public_session_info(sid, data_dir=self.data)
        self.assertEqual((pub['status'], pub['budget_hop_count']), ('idle', 3), pub['last_error'])
        self.assertEqual(calls, [('reviewer', f'初审 {name}') for name in slices] + [
            ('coder', '返修 anchors'), ('reviewer', '初审 index'),
        ])
        state = closing_frames[0]['dynamic_convergence_state']
        self.assertEqual(state['rework_loop_streak'], 0)
        self.assertEqual({b['slice']: b['reworked_since_revise'] for b in state['rework_buckets'].values()},
                         {'anchors': True, 'backfetch': False, 'benchmark': False})

    def test_daily_dev_reviewer_nudges_then_pauses_matching_rework_and_pass_resets_it(self):
        for idx, (verdicts, paused_before_review) in enumerate((
            (['REVISE'] * 5, 4),
            (['REVISE', 'REVISE', 'PASS', 'REVISE', 'REVISE', 'PASS'], None),
            (['REVISE', 'REVISE', None, 'REVISE', 'PASS'], None),
        )):
            with self.subTest(verdicts=verdicts):
                sid = f'3b00002{idx + 1}-0000-4000-8000-00000000002{idx + 1}'
                cfg = teams.daily_dev_preset()
                if idx == 2:
                    # Leave room for the missing-verdict case to reach its final PASS.
                    cfg['max_role_cycles'] = 4
                self._init_session(sid, cfg, git_repo=idx == 0)
                coder_calls = []
                review_calls = []
                coder_order = '<tower-delegate to="coder" slice="anchors" scope="tatai/core/a.py">按意见实现改动</tower-delegate>'
                review_order = '<tower-delegate to="reviewer" slice="anchors" scope="tatai/core/a.py">评审本次文件差异</tower-delegate>'

                def worker(role, full_prompt, instruction):
                    if role['id'] == 'lead':
                        if '已向主控请求调整' in instruction:
                            self.assertIn('已跳过同一波次内重复派发', instruction)
                            return coder_order, sid
                        if '执行反馈' in instruction:
                            return ('已交付', sid)
                        orders = [review_order] + [coder_order + review_order for _ in verdicts[1:]]
                        if paused_before_review:
                            orders.insert(paused_before_review,
                                          '<tower-delegate to="coder" slice="other" scope="web/src/b.js">实现独立分片</tower-delegate>')
                        return ''.join(orders), sid
                    if role['id'] == 'coder':
                        coder_calls.append(instruction)
                        if instruction == '实现独立分片':
                            (self.workspace / 'web/src/b.js').write_text('export const b = 2;\n', encoding='utf-8')
                            return '独立分片完成', 'w-coder'
                        (self.workspace / 'tatai/core/a.py').write_text(
                            f'iteration = {len(coder_calls)}\n', encoding='utf-8',
                        )
                        return ('改动已提交审查', 'w-coder')
                    self.assertIn('<tower-verdict status="REVISE">', full_prompt)
                    verdict = verdicts[len(review_calls)]
                    review_calls.append(verdict)
                    if verdict is None:
                        return ('已记录差异，等待独立验证', 'w-reviewer')
                    return (f'<tower-verdict status="{verdict}">核对实现</tower-verdict>', 'w-reviewer')

                team_orchestrator.start_team_turn(self.board, sid, prompt='验证审查返修闭环', worker_executor=worker)
                status = 'paused_checkpoint' if paused_before_review else 'idle'
                self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))
                pub = teams.public_session_info(sid, data_dir=self.data)
                self.assertEqual(pub['status'], status, (pub['last_error'], coder_calls, review_calls))
                if paused_before_review:
                    self.assertEqual(review_calls, verdicts[:3])
                    self.assertEqual(coder_calls, ['按意见实现改动'] * 2 + ['实现独立分片'])
                    cp = pub['checkpoint']
                    self.assertEqual((cp['kind'], cp['stall_kind'], cp['stall_count'], cp['stall_limit']),
                                     ('convergence_guard', 'rework_loop', 2, 3))
                    self.assertEqual(cp['next_role_id'], 'coder')
                    self.assertIn('再次派发同一工作', cp['reason'])
                    self.assertEqual(len(cp['stall_trace']), 3)
                    self.assertEqual(cp['dynamic_convergence_state']['rework_loop_streak'], 2)
                else:
                    self.assertEqual(review_calls, verdicts)
                    self.assertEqual(len(coder_calls), len(verdicts) - 1)
                    self.assertFalse(any(e['entry_kind'] == 'checkpoint' for e in teams.list_ledger_entries(sid)))

    def test_daily_dev_default_reviewer_pass_clears_ops_stalls(self):
        sid = '3b000025-0000-4000-8000-000000000025'
        self._init_session(sid)
        calls = []

        def worker(role, full_prompt, instruction):
            rid = role['id']
            if rid == 'lead':
                if '执行反馈' in instruction:
                    return '已核对回执', sid
                probe = '<tower-delegate to="ops" parallel="false">重测服务探针</tower-delegate>'
                return probe * 2 + '<tower-delegate to="reviewer">独立审查探针实现</tower-delegate>' + probe * 2, sid
            calls.append(rid)
            if rid == 'reviewer':
                self.assertIn('<tower-verdict status="PASS">', full_prompt)
                return '<tower-verdict status="PASS">探针实现审查通过</tower-verdict>', 'w-reviewer'
            return '检查失败：服务无法连接', 'w-ops'

        team_orchestrator.start_team_turn(self.board, sid, prompt='验证审查通过后重置运维停滞', worker_executor=worker)
        self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))
        pub = teams.public_session_info(sid, data_dir=self.data)
        self.assertEqual(pub['status'], 'idle', pub['last_error'])
        self.assertEqual(calls, ['ops', 'ops', 'reviewer', 'ops', 'ops'])
        entries = teams.list_ledger_entries(sid)
        review, = [e for e in entries if e['entry_kind'] == 'role_reply' and e['role_id'] == 'reviewer']
        self.assertEqual(review['meta']['verdict'], 'PASS')
        self.assertFalse(any(e['entry_kind'] == 'checkpoint' for e in entries))

    def test_code_change_restarts_downstream_ops_stall_window(self):
        sid = '3b000024-0000-4000-8000-000000000024'
        self._init_session(sid, git_repo=True)
        calls = []

        def worker(role, full_prompt, instruction):
            rid = role['id']
            if rid == 'lead':
                if '执行反馈' in instruction:
                    return ('已汇总回执', sid)
                probe = '<tower-delegate to="ops" parallel="false">重测</tower-delegate>'
                return (probe * 2 + '<tower-delegate to="coder">修复探针</tower-delegate>' + probe * 2, sid)
            calls.append(rid)
            if rid == 'coder':
                (self.workspace / 'tatai/core/a.py').write_text('probe = True\n', encoding='utf-8')
                return ('已改动探针', 'w-coder')
            return ('验证失败：探针返回 503', 'w-ops') if calls.count('ops') < 4 else ('验证通过', 'w-ops')

        team_orchestrator.start_team_turn(self.board, sid, prompt='验证新改动重启下游计数', worker_executor=worker)
        self.assertTrue(_wait_until(
            lambda: not team_orchestrator.is_team_run_active(sid)
            and teams.public_session_info(sid, data_dir=self.data)['status'] == 'idle'
        ))
        self.assertEqual(calls, ['ops', 'ops', 'coder', 'ops', 'ops'])
        self.assertFalse(any(e['entry_kind'] == 'checkpoint' for e in teams.list_ledger_entries(sid)))

    # ----- 4. Interrupting same-role parallel clones -----

    def test_interrupt_team_session_stops_all_parallel_same_role_clones(self):
        sid = '3b000006-0000-4000-8000-000000000006'
        self._init_session(sid)
        b1, b2, b3 = Mock(), Mock(), Mock()
        with self.board.lock:
            self.board.sessions['w-coder-1'] = {'session_id': 'w-coder-1', 'provider': 'claude'}
            self.board.sessions['w-coder-2'] = {'session_id': 'w-coder-2', 'provider': 'claude'}
            self.board.sessions['w-res-1'] = {'session_id': 'w-res-1', 'provider': 'codex', 'turn_id': 't-res-1'}
            self.board.followups['w-coder-1'] = {'bridge': b1}
            self.board.followups['w-coder-2'] = {'bridge': b2}
            self.board.followups['w-res-1'] = {'bridge': b3}
        teams.update_team_state(
            sid,
            status='running',
            active_role_id='coder',
            active_worker_sid='w-coder-1',
            active_roles=[
                {'role_id': 'coder', 'slot_id': 'coder#1', 'instance_index': 1, 'slice_label': 'A', 'worker_sid': 'w-coder-1'},
                {'role_id': 'coder', 'slot_id': 'coder#2', 'instance_index': 2, 'slice_label': 'B', 'worker_sid': 'w-coder-2'},
                {'role_id': 'researcher', 'worker_sid': 'w-res-1'},
            ],
        )
        with patch.object(team_orchestrator, 'mark_claude_stopped') as claude_stop, \
             patch.object(team_orchestrator, 'interrupt_app_turn') as codex_stop:
            res = team_orchestrator.interrupt_team_session(self.board, sid)
        self.assertTrue(res['ok'])
        b1.interrupt.assert_called_once_with()
        b2.interrupt.assert_called_once_with()
        b3.interrupt.assert_called_once_with()
        self.assertEqual(claude_stop.call_count, 2)
        codex_stop.assert_called_once_with('w-res-1', 't-res-1')
        st = teams.get_team_session(sid)['state']
        self.assertEqual(st['status'], 'stopped')
        self.assertEqual(st['active_roles'], [])

    # ----- 5. Intra-turn high-context auto-rotation (>=65% window / 260K fallback / compaction) -----

    def test_intra_turn_high_context_rotation_thresholds_and_safety_boundaries(self):
        # Part A: End-to-end single turn exercising intra-turn thresholds on `coder` (`reuse_within_turn`)
        # and verifying `@lead` never rotates even at >=70% watermark.
        sid = '3b000007-0000-4000-8000-000000000007'
        cfg = teams.daily_dev_preset()
        cfg['max_role_cycles'] = 10
        cfg['max_hops'] = 20
        self._init_session(sid, cfg)

        # Bind lead to root_sid with 70% context + compaction -> must NEVER rotate
        teams.bind_worker_session(sid, 'lead', sid, 'antigravity', sid, data_dir=self.data)
        self.board.sessions[sid].update(context_tokens=332_500, context_window=475_000, compaction_count=1)

        seen_cursors = []
        seen_prompts = []
        worker_sids = []
        coder_seq = {'n': 0}
        orig_build_prompt = teams.build_worker_prompt_with_delta

        # Pre-planned metrics applied to the active coder session AFTER each coder step completes
        post_step_metrics = [
            {'context_tokens': 200_000, 'context_limit': 475_000, 'compaction_count': 0},    # 42.1% -> reuse
            {'context_tokens': 371_000, 'context_limit': 475_000, 'compaction_count': 0},    # 78.1% -> rotate
            {'context_tokens': 260_000, 'context_window': 0, 'compaction_count': 0},         # model-inferred 475K (54.7% <78%) -> reuse
            {'context_tokens': 371_000, 'context_window': 0, 'compaction_count': 0},         # model-inferred 475K (78.1% >=78%) -> rotate
            {'context_tokens': 40_000, 'context_limit': 475_000, 'compaction_count': 2},     # compaction>=2 -> rotate
            None,
        ]
        lead_script = [
            '<tower-delegate to="coder">步骤1-初始</tower-delegate>',
            '<tower-delegate to="coder">步骤2-42%应复用</tower-delegate>',
            '<tower-delegate to="coder">步骤3-65.3%应轮换</tower-delegate>',
            '<tower-delegate to="coder">步骤4-未知窗口250K应复用</tower-delegate>',
            '<tower-delegate to="coder">步骤5-未知窗口260K应轮换</tower-delegate>',
            '<tower-delegate to="coder">步骤6-compaction应轮换</tower-delegate>',
            '单轮全部完成',
        ]

        def spy_build_prompt(*args, **kwargs):
            role_spec = args[2]
            if role_spec['id'] == 'coder':
                seen_cursors.append(kwargs.get('cursor_seq', 0))
            return orig_build_prompt(*args, **kwargs)

        def fake_exec(role, full_prompt, instruction):
            if role['id'] == 'lead':
                return (lead_script.pop(0), sid)
            seen_prompts.append(full_prompt)
            cur_cursor = seen_cursors[-1]
            existing = (teams.get_team_session(sid, data_dir=self.data)['workers'] or {}).get('coder')
            if existing and cur_cursor > 0:
                wsid = existing['worker_session_id']
            else:
                coder_seq['n'] += 1
                wsid = f'w-intra-coder-{coder_seq["n"]}'
                self.board.sessions[wsid] = {'session_id': wsid, 'provider': role['host']}
            worker_sids.append(wsid)
            next_metrics = post_step_metrics.pop(0)
            if next_metrics:
                self.board.sessions[wsid].update(next_metrics)
            return (f'coder回执#{len(worker_sids)}', wsid)

        with patch.object(teams, 'build_worker_prompt_with_delta', side_effect=spy_build_prompt):
            team_orchestrator.start_team_turn(self.board, sid, prompt='同轮高水位轮换验证', worker_executor=fake_exec)
            self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))

        # Step 1: cold start; Step 2 (42.1%): reuse; Step 3 (65.3%): rotate; Step 4 (w=0,250K): reuse;
        # Step 5 (w=0,260K): rotate; Step 6 (compaction=1): rotate.
        self.assertEqual(len(worker_sids), 6)
        self.assertEqual(worker_sids[0], worker_sids[1])
        self.assertNotEqual(worker_sids[2], worker_sids[1])
        self.assertEqual(worker_sids[3], worker_sids[2])
        self.assertNotEqual(worker_sids[4], worker_sids[3])
        self.assertNotEqual(worker_sids[5], worker_sids[4])

        # Cursors reset to 0 on every rotation and remain > 0 on reuse
        self.assertEqual(seen_cursors[0], 0)
        self.assertGreater(seen_cursors[1], 0)
        self.assertEqual(seen_cursors[2], 0)
        self.assertGreater(seen_cursors[3], 0)
        self.assertEqual(seen_cursors[4], 0)
        self.assertEqual(seen_cursors[5], 0)

        # Rotated step 3 starts clean with cursor=0 and carries full shared-ledger history
        self.assertIn('同轮高水位轮换验证', seen_prompts[2])
        self.assertIn('coder回执#2', seen_prompts[2])

        entries = teams.list_ledger_entries(sid)
        coder_replies = [e['meta'] for e in entries if e['entry_kind'] == 'role_reply' and e['role_id'] == 'coder']
        self.assertEqual(len(coder_replies), 6)
        self.assertFalse(coder_replies[1].get('session_rotated'))
        self.assertIsNone(coder_replies[1].get('rotation_reason'))
        self.assertTrue(coder_replies[2].get('session_rotated'))
        self.assertEqual(coder_replies[2].get('rotation_reason'), 'intra_turn_high_context')
        self.assertFalse(coder_replies[3].get('session_rotated'))
        self.assertTrue(coder_replies[4].get('session_rotated'))
        self.assertEqual(coder_replies[4].get('rotation_reason'), 'intra_turn_high_context')
        self.assertTrue(coder_replies[5].get('session_rotated'))
        self.assertEqual(coder_replies[5].get('rotation_reason'), 'intra_turn_high_context')

        # Coordinator `@lead` NEVER rotated despite 70% context + compaction_count=1
        lead_replies = [e['meta'] for e in entries if e['entry_kind'] == 'role_reply' and e['role_id'] == 'lead']
        self.assertGreaterEqual(len(lead_replies), 2)
        self.assertTrue(all(not m.get('session_rotated') for m in lead_replies))

        # Part B: Explicit `session_policy='reuse'` must NEVER rotate even at 70% context + compaction
        sid_reuse = '3b000008-0000-4000-8000-000000000008'
        cfg_reuse = teams.daily_dev_preset()
        for r in cfg_reuse['roles']:
            if r['id'] == 'coder':
                r['session_policy'] = 'reuse'
        self._init_session(sid_reuse, cfg_reuse)

        reuse_cursors = []
        reuse_sids = []
        reuse_lead_script = [
            '<tower-delegate to="coder">首步</tower-delegate>',
            '<tower-delegate to="coder">70%水位仍应复用</tower-delegate>',
            '显式reuse完成',
        ]

        def spy_reuse_prompt(*args, **kwargs):
            if args[2]['id'] == 'coder':
                reuse_cursors.append(kwargs.get('cursor_seq', 0))
            return orig_build_prompt(*args, **kwargs)

        def fake_reuse_exec(role, full_prompt, instruction):
            if role['id'] == 'lead':
                return (reuse_lead_script.pop(0), sid_reuse)
            wsid = 'w-explicit-reuse-1'
            self.board.sessions[wsid] = {
                'session_id': wsid,
                'provider': role['host'],
                'context_tokens': 332_500,  # 70% of 475_000
                'context_window': 475_000,
                'compaction_count': 2,
            }
            reuse_sids.append(wsid)
            return ('reuse ok', wsid)

        with patch.object(teams, 'build_worker_prompt_with_delta', side_effect=spy_reuse_prompt):
            team_orchestrator.start_team_turn(self.board, sid_reuse, prompt='显式reuse不轮换', worker_executor=fake_reuse_exec)
            self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid_reuse)))

        self.assertEqual(reuse_sids, ['w-explicit-reuse-1', 'w-explicit-reuse-1'])
        self.assertEqual(reuse_cursors[0], 0)
        self.assertGreater(reuse_cursors[1], 0)
        reuse_replies = [
            e['meta'] for e in teams.list_ledger_entries(sid_reuse)
            if e['entry_kind'] == 'role_reply' and e['role_id'] == 'coder'
        ]
        self.assertTrue(all(not m.get('session_rotated') for m in reuse_replies))


if __name__ == '__main__':
    unittest.main()
