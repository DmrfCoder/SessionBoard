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

        # Isolated worker bindings did NOT clobber main `researcher` worker, and reverse lookup resolves to `sid`
        info = teams.get_team_session(sid)
        self.assertEqual(info['workers']['researcher']['worker_session_id'], 'main-researcher-sid')
        clone_workers = [
            w for k, w in info['workers'].items()
            if k.startswith('researcher#')
        ]
        self.assertEqual(len(clone_workers), 2)
        self.assertEqual(len({w['worker_session_id'] for w in clone_workers}), 2)
        for w in clone_workers:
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

        # Isolated worker bindings preserved main coder & resolved root_for_worker_session
        info = teams.get_team_session(sid)
        self.assertEqual(info['workers']['coder']['worker_session_id'], 'main-coder-sid')
        coder_clones = {k: w for k, w in info['workers'].items() if k.startswith('coder#')}
        self.assertEqual(len(coder_clones), 2)
        for w in coder_clones.values():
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
        # 1) Convergence cycle guard stops 2nd disjoint @coder when max_role_cycles=2 and 1 already ran
        sid = '3b000004-0000-4000-8000-000000000004'
        cfg = teams.daily_dev_preset()
        cfg['max_role_cycles'] = 2
        cfg['max_hops'] = 20
        self._init_session(sid, cfg)

        lead_calls = {'n': 0}
        coder_calls = {'n': 0}

        def fake_exec(role, full_prompt, instruction):
            if role['id'] == 'lead':
                lead_calls['n'] += 1
                if lead_calls['n'] == 1:
                    return ('<tower-delegate to="coder" scope="tatai/core/init.py">首轮修复</tower-delegate>', sid)
                return (
                    '<tower-delegate to="coder" slice="A" scope="tatai/core/a.py">切片A</tower-delegate>\n'
                    '<tower-delegate to="coder" slice="B" scope="web/src/b.js">切片B</tower-delegate>',
                    sid,
                )
            coder_calls['n'] += 1
            return (f'coder#{coder_calls["n"]} done', f'w-coder-{coder_calls["n"]}')

        team_orchestrator.start_team_turn(self.board, sid, prompt='收敛限流测试', worker_executor=fake_exec)
        self.assertTrue(_wait_until(
            lambda: (teams.public_session_info(sid, data_dir=self.data) or {}).get('status') == 'paused_checkpoint'
            and not team_orchestrator.is_team_run_active(sid)
        ))
        self.assertEqual(coder_calls['n'], 2)  # 1 initial + 1st of pair; 2nd paused before execution!
        pub = teams.public_session_info(sid, data_dir=self.data)
        cp = pub['checkpoint']
        self.assertEqual(cp['kind'], 'convergence_guard')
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
            {'context_tokens': 200_000, 'context_window': 475_000, 'compaction_count': 0},   # 42.1% -> reuse
            {'context_tokens': 310_000, 'context_window': 475_000, 'compaction_count': 0},   # 65.3% -> rotate
            {'context_tokens': 250_000, 'context_window': 0, 'compaction_count': 0},         # fallback <260K -> reuse
            {'context_tokens': 260_000, 'context_window': 0, 'compaction_count': 0},         # fallback >=260K -> rotate
            {'context_tokens': 40_000, 'context_window': 475_000, 'compaction_count': 1},    # compaction>=1 -> rotate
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
