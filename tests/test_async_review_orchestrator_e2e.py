"""End-to-end orchestration tests for Option B, simplified input-vs-output gate, and async heterogeneous code review."""
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
for _p in (str(REPO_ROOT), str(REPO_ROOT / 'scripts')):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tatai import paths
from tatai.core import async_code_review, board as core_board, final_gate, team_orchestrator, team_policy, teams
from tatai.web import handler as web_handler


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ['git', *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _wait_until(predicate, *, timeout: float = 5.0, interval: float = 0.02) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return bool(predicate())


class SimplifiedGateAndAsyncReviewE2ETests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.data_dir = self.root / 'data'
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.repo = self.root / 'repo'
        self.repo.mkdir(parents=True, exist_ok=True)
        _git(self.repo, 'init')
        _git(self.repo, 'config', 'user.email', 'test@example.com')
        _git(self.repo, 'config', 'user.name', 'Test User')
        (self.repo / 'app.py').write_text('VAL = 1\n', encoding='utf-8')
        _git(self.repo, 'add', '.')
        _git(self.repo, 'commit', '-m', 'init')

        self._patches = [
            patch.object(paths, 'DATA_DIR', self.data_dir),
            patch.object(paths, 'READ_MARKERS_FILE', self.data_dir / 'read-markers.json'),
            patch.object(paths, 'ARCHIVED_FILE', self.data_dir / 'archived.json'),
            patch.object(paths, 'FOLLOWUP_REQUESTS_FILE', self.data_dir / 'followup-requests.json'),
            patch.object(paths, 'CREATED_THREADS_FILE', self.data_dir / 'created-threads.json'),
            patch.object(paths, 'UPLOADS_DIR', self.data_dir / 'uploads'),
            patch.object(core_board.Board, 'available_models', return_value=[]),
            patch.object(team_orchestrator, '_should_call_archive_bridge', return_value=False),
            patch.object(team_orchestrator, 'schedule_hide_background_conversation'),
        ]
        for p in self._patches:
            p.start()
        teams._invalidate_cache()
        self.board = core_board.Board(('127.0.0.1', 0), web_handler.Handler)

    def tearDown(self):
        for sid in list(self.board.sessions):
            async_code_review.cancel_async_review(sid, reason='teardown')
        self.board.server_close()
        for p in reversed(self._patches):
            p.stop()
        self._tmp.cleanup()

    def test_historical_alert_causal_scope_is_read_only_and_fail_closed(self):
        sid = 'causal-test'
        alert = dict(kind='async_review_alert', status='open', turn_seq=1,
                     findings=[dict(severity='P1', file='app.py')])
        entries = [dict(seq=2, meta=alert)]
        def check(**kwargs):
            with patch.object(teams, 'get_team_session', return_value={'state': {}}), \
                    patch.object(teams, 'list_ledger_entries', return_value=entries):
                return team_orchestrator._blocking_async_review(sid, **kwargs)
        self.assertTrue(check())
        self.assertTrue(check(cwd=str(self.repo), turn_start_seq=2))
        # No upstream: a known integration target proves the old findings left no branch delta.
        base = _git(self.repo, 'rev-parse', 'HEAD')
        self.assertFalse(check(cwd=str(self.repo), turn_start_seq=10, base_ref=base))
        self.assertTrue(check(cwd=str(self.repo), turn_start_seq=10))
        self.assertTrue(check(cwd=str(self.repo), turn_start_seq=10, base_ref=base, current_turn_files=['app.py']))
        (self.repo / 'app.py').write_text('VAL=2')
        self.assertTrue(check(cwd=str(self.repo), turn_start_seq=10, base_ref=base))
        _git(self.repo, 'add', '.'); _git(self.repo, 'commit', '-m', 'new branch write')
        self.assertTrue(check(cwd=str(self.repo), turn_start_seq=10, base_ref=base))
        entries.append(dict(seq=5, meta={'worktree_deploy_settled': True}))
        self.assertFalse(check(cwd=str(self.repo), turn_start_seq=10))
        (self.repo / 'app.py').write_text('VAL=3')
        self.assertTrue(check(cwd=str(self.repo), turn_start_seq=10))
        non_git = self.root / 'nongit'; non_git.mkdir()
        self.assertTrue(check(cwd=str(non_git), turn_start_seq=10))
        self.assertEqual(alert['status'], 'open')

    def test_production_settled_receipts_and_state_keep_alert_safety(self):
        alert = dict(seq=2, entry_kind='system', meta=dict(kind='async_review_alert', status='open',
            turn_seq=1, findings=[dict(severity='P1', file='app.py')]))
        for receipt in (dict(seq=5, entry_kind='system_trigger', meta=dict(batch_state='settled')),
                        dict(seq=5, entry_kind='system_trigger', meta=dict(trigger=dict(batch_state='settled'))),
                        None):
            with self.subTest(receipt=receipt):
                entries = [alert] + ([receipt] if receipt else [])
                state = {} if receipt else dict(last_settled_deploy_seq=5)
                with patch.object(teams, 'get_team_session', return_value={'state': state}), \
                        patch.object(teams, 'list_ledger_entries', return_value=entries), \
                        patch.object(async_code_review, 'active_unmerged_workspace_files', return_value=set()) as active:
                    args = dict(cwd=str(self.repo), turn_start_seq=10, current_turn_files=['other.py'])
                    self.assertFalse(team_orchestrator._blocking_async_review('sid', **args))
                    self.assertFalse(active.call_args.kwargs['include_unmerged_commits'])
                    self.assertTrue(team_orchestrator._has_settled_deploy_boundary_since('sid', 3, state))
                    self.assertTrue(team_orchestrator._blocking_async_review('sid', **dict(args, current_turn_files=['app.py'])))
                    active.return_value = {'app.py'}
                    self.assertTrue(team_orchestrator._blocking_async_review('sid', **args))
                    active.return_value = set()
                    self.assertTrue(team_orchestrator._blocking_async_review('sid', **dict(args, turn_start_seq=2)))
        self.assertFalse(team_orchestrator._is_settled_deploy_ledger_entry(
            dict(entry_kind='role_reply', meta=dict(batch_state='settled'))))
        self.assertFalse(team_orchestrator._is_settled_deploy_ledger_entry(
            dict(entry_kind='system_trigger', text='not settled', meta=dict(batch_state='blocked'))))

    def test_worktree_base_ref_rejects_self_head_and_unmanaged(self):
        from tatai.web.handlers import worktree
        checkout = dict(managed_by_tower=True, branch_name='slice', base_ref='main', meta={})
        for changes, expected in [({}, 'main'), ({'base_ref': 'HEAD'}, None),
                                  ({'base_ref': 'slice'}, None), ({'managed_by_tower': False}, None),
                                  ({'meta': {'default_target_branch': 'integration'}}, 'integration')]:
            with patch.object(worktree, 'bound_worktree', return_value=dict(checkout, **changes)):
                self.assertEqual(team_orchestrator._worktree_integration_base_ref(self.board, 'sid'), expected)

    def _init_session(self, sid: str, cfg=None):
        team_cfg = dict(cfg or teams.tiered_dev_preset(), entry_role='2-2', entry_role_pinned=True)
        teams.enable_team_session(sid, team_cfg)
        self.board.sessions[sid] = {
            'session_id': sid,
            'provider': 'antigravity',
            'cwd': str(self.repo),
            'status': 'idle',
        }
        return team_cfg, {r['id']: r for r in teams.active_roles(team_cfg)}

    def test_only_architect_async_review_receives_current_turn_spec(self):
        sid = 'async-architect-review'
        cfg, roles = self._init_session(sid)
        teams.append_ledger_entry(sid, 'spec', '历史施工契约', role_id='3-1')
        start_seq = teams.append_ledger_entry(sid, 'user', '重构四个文件')
        spec = '问题本质与当前不变量，及明确的局部例外'
        teams.append_ledger_entry(sid, 'spec', spec, role_id='3-1')
        changed_files = [f'mod{i}.py' for i in range(4)]
        for file in changed_files:
            (self.repo / file).write_text('value = 2\n', encoding='utf-8')
        arguments = dict(
            team_cfg=cfg, roles_by_id=roles,
            closing_result=dict(changed_files=changed_files, clean_reply='Ran 12 tests in 0.04s OK'),
            cwd=str(self.repo), turn_start_seq=start_seq,
            turn_start_head=_git(self.repo, 'rev-parse', 'HEAD'), user_goal='重构四个文件',
        )
        with patch.object(async_code_review, 'schedule_async_code_review') as schedule:
            for rid in ('2-2', '3-1'):
                self.assertIsNotNone(team_orchestrator._maybe_schedule_async_code_review(
                    self.board, sid, current_role=roles[rid], **arguments,
                ))
                actual = schedule.call_args.kwargs
                if rid == '3-1':
                    self.assertIs(actual['check_patch_workarounds'], True)
                    self.assertEqual(actual['architect_spec'], spec)
                else:
                    self.assertNotIn('check_patch_workarounds', actual)
                    self.assertNotIn('architect_spec', actual)
        with patch.object(async_code_review, 'schedule_async_code_review') as schedule:
            def legacy_scheduler(board, root_session_id, *, team_cfg, cwd, snapshot, user_goal,
                                 writer_models, trigger_reason, turn_seq):
                self.assertTrue(snapshot['diff_text'])

            schedule.side_effect = legacy_scheduler
            self.assertIsNotNone(team_orchestrator._maybe_schedule_async_code_review(
                self.board, sid, current_role=roles['3-1'], **arguments,
            ))
            schedule.assert_called_once()

    def test_consultation_and_plan_review_turns_skip_final_gate(self):
        prompts = [
            '你先给我讲一下你的预期方案给我review',
            '这个报错是什么原因导致的？先别改代码',
            '你觉得这个思路如何，有没有更好的思路，你先别着急做',
        ]
        for idx, user_prompt in enumerate(prompts):
            with self.subTest(prompt=user_prompt):
                sid = f'consult-skip-0000-4000-8000-00000000000{idx}'
                self._init_session(sid)

                def worker(role, full_prompt, instr):
                    return '以下是详细分析与预期方案，供你 review。', f'w-{role["id"]}'

                with patch.object(final_gate, 'evaluate') as mock_gate:
                    team_orchestrator.start_team_turn(
                        self.board, sid, prompt=user_prompt, worker_executor=worker,
                    )
                    self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))
                mock_gate.assert_not_called()
                self.assertFalse(any(e['entry_kind'] == 'gate' for e in teams.list_ledger_entries(sid)))

    def test_option_b_skips_sync_review_and_procedural_guards_even_with_qa_screenshots(self):
        sid = 'option-b-no-guard-4000-8000-000000000001'
        self._init_session(sid)
        calls = []

        def worker(role, full_prompt, instr):
            rid = role['id']
            mode = role.get('action_mode')
            calls.append((rid, mode))
            if rid == '2-2' and mode is None:
                if len([c for c in calls if c == ('2-2', None)]) == 1:
                    return (
                        '<tower-delegate to="2-1" mode="code" scope="app.py">修改 app.py 并跑单测</tower-delegate>\n'
                        '<tower-delegate to="qa" mode="ops">在华为真机上截图留证</tower-delegate>',
                        'coord-2-2',
                    )
                return '已完成 app.py 修改、单测通过并在华为真机截图验证。', 'coord-2-2'
            if rid == '2-1' and mode == 'code':
                (self.repo / 'app.py').write_text('VAL = 2\n', encoding='utf-8')
                return '已更新 app.py，Ran 5 tests in 0.05s OK', 'w-2-1'
            if rid == 'qa' and mode == 'ops':
                shot_dir = self.repo / '.ui-audit' / 'demo'
                shot_dir.mkdir(parents=True, exist_ok=True)
                (shot_dir / 'huawei.png').write_bytes(b'\x89PNG\r\n\x1a\n')
                return '已在纯华为真机完成截图留证。', 'w-qa'
            raise AssertionError(f'unexpected call: {rid} {mode}')

        with patch.object(final_gate, 'evaluate', return_value={
            'verdict': 'PASS', 'summary': '输出完整覆盖需求', 'hard_issues': [], 'item_updates': [],
        }) as mock_gate, patch.object(async_code_review, 'schedule_async_code_review') as mock_async:
            team_orchestrator.start_team_turn(
                self.board, sid, prompt='修改 app.py 并在纯华为真机截图验证', worker_executor=worker,
            )
            self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))

        # Zero sync code review, zero pre-gate bounce guards, only 2 coordinator calls!
        self.assertEqual(calls, [('2-2', None), ('2-1', 'code'), ('qa', 'ops'), ('2-2', None)])
        mock_gate.assert_called_once()
        # Small 1-file non-sensitive edit + .png screenshot does NOT trigger async review
        mock_async.assert_not_called()
        entries = teams.list_ledger_entries(sid)
        self.assertFalse(any((e.get('meta') or {}).get('missing_independent_review_guard') for e in entries))
        self.assertFalse(any((e.get('meta') or {}).get('missing_terminal_verification_guard') for e in entries))

    def test_final_gate_cross_host_fallback_records_actual_host_and_harness(self):
        for direct in (True, False):
            with self.subTest(direct_diagnostics=direct):
                sid = f'gate-cross-host-{direct}'
                self._init_session(sid)
                coordinator_calls = []

                def worker(role, full_prompt, instr):
                    if role['id'] == '2-2' and role.get('action_mode') is None:
                        coordinator_calls.append(True)
                        if len(coordinator_calls) == 1:
                            return '<tower-delegate to="2-1" mode="code" scope="app.py">修改并跑单测</tower-delegate>', 'coord'
                        return '已修改并验证通过。', 'coord'
                    (self.repo / 'app.py').write_text(f'VAL = {3 if direct else 4}\n', encoding='utf-8')
                    return '已更新 app.py，Ran 5 tests in 0.05s OK', 'worker'

                def evaluate(target, cwd, *, diagnostics, **kwargs):
                    diagnostics.update({
                        'model': 'gemini-4-neon-medium', 'fallback_used': True,
                        'fallback_target': {'host': 'antigravity', 'harness': 'app'},
                    })
                    if direct:
                        diagnostics.update(host='antigravity', harness='app')
                        diagnostics['fallback_target'] = {'host': 'claude', 'harness': 'cli'}
                    return {'verdict': 'PASS', 'summary': 'ok', 'hard_issues': [], 'item_updates': []}

                with patch.object(final_gate, 'resolve_gate_target', return_value={
                    'host': 'claude', 'model': 'sonnet', 'effort': 'medium', 'harness': 'cli',
                }), patch.object(final_gate, 'evaluate', side_effect=evaluate), \
                     patch.object(async_code_review, 'schedule_async_code_review'):
                    team_orchestrator.start_team_turn(
                        self.board, sid, prompt='修改 app.py 并跑单测', worker_executor=worker,
                    )
                    self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))
                gates = [e for e in teams.list_ledger_entries(sid) if e['entry_kind'] == 'gate']
                self.assertEqual(len(gates), 1)
                state = teams.get_team_session(sid)['state']['final_gate_state']
                for meta in (gates[0]['meta'], state):
                    self.assertEqual(meta['host'], 'antigravity')
                    self.assertEqual(meta['harness'], 'app')
                    self.assertEqual(meta['model'], 'gemini-4-neon-medium')
                    self.assertTrue(meta['fallback_used'])

    def test_large_tested_change_triggers_non_blocking_async_review_alert_and_cancel(self):
        sid = 'async-e2e-alert-0000-4000-8000-000000000001'
        self._init_session(sid)
        release_review = threading.Event()
        review_started = threading.Event()
        captured = {}

        orig_schedule = async_code_review.schedule_async_code_review

        def fake_schedule(board, root_sid, **kwargs):
            captured.update(kwargs)
            return orig_schedule(
                board, root_sid, **kwargs, runner=fake_runner,
            )

        def fake_runner(target, cwd, prompt, *, output_schema, timeout, stop_event, **_extra):
            review_started.set()
            release_review.wait(timeout=3.0)
            if stop_event is not None and stop_event.is_set():
                raise InterruptedError('cancelled')
            return {
                'verdict': 'ALERT',
                'summary': '发现 1 个 P0 空指针边界风险',
                'findings': [{
                    'severity': 'P0',
                    'file': 'mod0.py',
                    'title': '空输入导致崩溃',
                    'reason': '未判空直接索引',
                    'impact': '服务 500 崩溃',
                    'fix_hint': '补充空值保护',
                }],
            }

        coord_calls = {'n': 0}

        def worker(role, full_prompt, instr):
            rid = role['id']
            mode = role.get('action_mode')
            if rid == '2-2' and mode is None:
                coord_calls['n'] += 1
                if coord_calls['n'] == 1:
                    return '<tower-delegate to="2-1" mode="code">重构 4 个模块并跑单测</tower-delegate>', 'c-22'
                return '已完成 4 个模块重构，单测全绿。', 'c-22'
            if rid == '2-1' and mode == 'code':
                for i in range(4):
                    (self.repo / f'mod{i}.py').write_text(f'def fn_{i}(x):\n    return x[0]\n', encoding='utf-8')
                return '已更新 mod0..mod3，Ran 12 tests in 0.04s OK', 'w-21'
            raise AssertionError(f'unexpected call: {rid} {mode}')

        fake_target = {
            'host': 'antigravity',
            'harness': 'app',
            'model': 'gemini-4-neon-medium',
            'effort': 'medium',
            'reviewer_family': 'gemini',
            'writer_families': ['codex'],
            'fallback_targets': [],
        }
        with patch.object(final_gate, 'evaluate', return_value={
            'verdict': 'PASS', 'summary': '交付完整', 'hard_issues': [], 'item_updates': [],
        }), patch.object(async_code_review, 'resolve_async_review_target', return_value=fake_target), \
             patch.object(async_code_review, 'schedule_async_code_review', side_effect=fake_schedule):
            team_orchestrator.start_team_turn(
                self.board, sid, prompt='重构 4 个核心模块并跑完单测', worker_executor=worker,
            )
            # Turn MUST complete immediately even while async review is still blocked on release_review!
            self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid), timeout=3.0))
            self.assertTrue(review_started.wait(timeout=2.0))
            self.assertEqual(captured.get('trigger_reason'), 'large_file_count')
            # Session is already idle while async review runs in background
            self.assertEqual(teams.public_session_info(sid)['status'], 'idle')
            # Release background reviewer -> P0 alert card lands asynchronously
            release_review.set()
            self.assertTrue(_wait_until(lambda: any(
                (e.get('meta') or {}).get('kind') == 'async_review_alert'
                for e in teams.list_ledger_entries(sid)
            ), timeout=3.0))

        alerts = [
            e['meta'] for e in teams.list_ledger_entries(sid)
            if (e.get('meta') or {}).get('kind') == 'async_review_alert'
        ]
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0]['status'], 'open')
        self.assertEqual(alerts[0]['severity'], 'P0')
        self.assertEqual(alerts[0]['reviewer_family'], 'gemini')
        self.assertEqual(len(alerts[0]['findings']), 1)

        # Resolve alert -> transcript cache invalidates cleanly via async_review_rev
        alert_id = alerts[0]['alert_id']
        review_state = teams.get_team_session(sid)['state']['async_review_state']
        self.assertIs(review_state['blocking_alert'], True)
        self.assertEqual(review_state['blocking_review_id'], alert_id)
        self.assertEqual(review_state['blocking_summary'], alerts[0]['summary'])
        self.assertEqual(review_state['blocking_turn_seq'], alerts[0]['turn_seq'])
        self.assertTrue(team_orchestrator._blocking_async_review(sid))
        tr_before = team_orchestrator.read_team_transcript(self.board, sid, ledger_only=True)
        card_before = [m for m in tr_before['messages'] if (m.get('team_meta') or {}).get('kind') == 'async_review_alert']
        self.assertEqual(card_before[0]['team_meta']['status'], 'open')

        _, changed = teams.resolve_async_review_alert(sid, alert_id, status='dismissed')
        self.assertTrue(changed)
        self.assertFalse(team_orchestrator._blocking_async_review(sid))
        tr_after = team_orchestrator.read_team_transcript(self.board, sid, ledger_only=True)
        card_after = [m for m in tr_after['messages'] if (m.get('team_meta') or {}).get('kind') == 'async_review_alert']
        self.assertEqual(card_after[0]['team_meta']['status'], 'dismissed')

    def test_followup_turn_cancels_inflight_stale_async_review(self):
        sid = 'async-e2e-cancel-000-4000-8000-000000000002'
        self._init_session(sid)
        review_started = threading.Event()
        review_cancelled = threading.Event()
        orig_schedule = async_code_review.schedule_async_code_review

        def slow_runner(target, cwd, prompt, *, output_schema, timeout, stop_event, **_extra):
            review_started.set()
            if stop_event is not None:
                stop_event.wait(timeout=3.0)
                if stop_event.is_set():
                    review_cancelled.set()
                    raise InterruptedError('cancelled')
            return {'verdict': 'ALERT', 'summary': 'stale', 'findings': [{
                'severity': 'P0', 'file': 'mod0.py', 'title': 'stale', 'reason': 'stale', 'impact': 'x', 'fix_hint': 'y',
            }]}

        def fake_schedule(board, root_sid, **kwargs):
            return orig_schedule(board, root_sid, **kwargs, runner=slow_runner)

        turn = {'n': 0}

        def worker(role, full_prompt, instr):
            rid = role['id']
            mode = role.get('action_mode')
            if rid == '2-2' and mode is None:
                if '重构 4 个核心模块' in instr:
                    turn['n'] += 1
                    return '<tower-delegate to="2-1" mode="code">重构 4 个模块</tower-delegate>', 'c-22'
                if '执行反馈' in instr or '已完成执行' in instr:
                    return '已完成 4 个模块重构，单测全绿。', 'c-22'
                return '好的，这是纯咨询说明。', 'c-22'
            if rid == '2-1' and mode == 'code':
                for i in range(4):
                    (self.repo / f'mod{i}.py').write_text(f'def fn_{i}(x):\n    return x\n', encoding='utf-8')
                return '已更新 mod0..mod3，Ran 8 tests in 0.03s OK', 'w-21'
            raise AssertionError(f'unexpected call: {rid} {mode}')

        fake_target = {
            'host': 'antigravity', 'harness': 'app', 'model': 'gemini-4-neon-medium',
            'effort': 'medium', 'reviewer_family': 'gemini', 'writer_families': ['codex'], 'fallback_targets': [],
        }
        with patch.object(final_gate, 'evaluate', return_value={
            'verdict': 'PASS', 'summary': '交付完整', 'hard_issues': [], 'item_updates': [],
        }), patch.object(async_code_review, 'resolve_async_review_target', return_value=fake_target), \
             patch.object(async_code_review, 'schedule_async_code_review', side_effect=fake_schedule):
            team_orchestrator.start_team_turn(
                self.board, sid, prompt='重构 4 个核心模块并跑单测', worker_executor=worker,
            )
            self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid), timeout=3.0))
            self.assertTrue(review_started.wait(timeout=2.0))
            # Start a new user follow-up while async review is still running -> cancels stale review!
            team_orchestrator.start_team_turn(
                self.board, sid, prompt='解释一下刚才的设计思路，先不改代码', worker_executor=worker,
            )
            self.assertTrue(review_cancelled.wait(timeout=2.0))
            self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid), timeout=3.0))

        self.assertFalse(any(
            (e.get('meta') or {}).get('kind') == 'async_review_alert'
            for e in teams.list_ledger_entries(sid)
        ))


    def test_clean_background_review_does_not_set_blocking_alert(self):
        sid = 'clean-blocking-state'
        cfg, _ = self._init_session(sid)
        target = dict(host='antigravity', harness='app', model='gemini-review', reviewer_family='gemini',
                      writer_families=['codex'], fallback_targets=[])
        with patch.object(async_code_review, 'resolve_async_review_target', return_value=target):
            job = async_code_review.schedule_async_code_review(self.board, sid, team_cfg=cfg, cwd=str(self.repo),
                snapshot=dict(real_code_files=['app.py'], changed_lines=3, diff_text='diff --git a/app.py b/app.py'),
                user_goal='验证', writer_models=[('gpt-test', 'codex')], trigger_reason='test', turn_seq=1,
                runner=lambda *args, **kwargs: dict(verdict='CLEAN', summary='未发现阻断缺陷', findings=[]))
            self.assertTrue(job)
            self.assertTrue(_wait_until(lambda: teams.get_team_session(sid)['state'].get('async_review_state', {}).get('status') == 'clean'))
        self.assertFalse(teams.get_team_session(sid)['state']['async_review_state'].get('blocking_alert'))
        self.assertFalse(team_orchestrator._blocking_async_review(sid))


class SyncReviewAlertResolutionTests(unittest.TestCase):
    def test_sync_pass_only_resolves_current_review_coverage(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(paths, 'DATA_DIR', Path(tmp)):
            sid = 'sync-alert'
            teams.enable_team_session(sid, teams.daily_dev_preset())
            teams.append_ledger_entry(sid, 'system', 'defect', meta=dict(
                kind='async_review_alert', alert_id='old', status='open', severity='P1',
                findings=[dict(file='src/a.py', severity='P1'), dict(file='src/b.py', severity='P1')]))
            role = dict(id='reviewer', action_mode='review', permission_mode='read_only')
            for verdict, files, expected in [('PASS', ['src/c.py'], True),
                                              ('PASS', ['src/a.py'], True),
                                              ('REVISE', ['src/a.py', 'src/b.py'], True),
                                              ('PASS', ['src/a.py', 'src/b.py'], False)]:
                team_orchestrator._record_review_history_entry({}, 'key', dict(
                    verdict=verdict, clean_reply='核验', reply_meta={}), role,
                    root_sid=sid, reviewed_files=files)
                self.assertEqual(bool(team_orchestrator._blocking_async_review(sid)), expected)


if __name__ == '__main__':
    unittest.main()
