"""Tests for layered verification tiers, coordinator fast-track, change-scope measurement,
and stratified final_gate (`skip` / `light` / `full`).
"""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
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
    return subprocess.run(
        ['git', '-C', str(cwd), *args],
        capture_output=True,
        text=True,
        check=True,
    )


class LayeredVerifyUnitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.data = self.root / 'data'
        self.data.mkdir(parents=True)
        self.patches = [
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
        teams._invalidate_cache()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def test_normalize_and_parse_delegations_backward_compatible(self):
        self.assertEqual(teams.VALID_VERIFY_MODES, ('none', 'targeted', 'full'))
        for raw, expected in (
            ('none', 'none'),
            ('skip', 'none'),
            ('targeted', 'targeted'),
            ('LIGHT', 'targeted'),
            (' fast ', 'targeted'),
            ('full', 'full'),
            ('HEAVY', 'full'),
            ('bogus', None),
            ('', None),
            (None, None),
            (123, None),
        ):
            self.assertEqual(teams.normalize_verify_mode(raw), expected)

        cfg = teams.daily_dev_preset()
        by_id = {r['id']: r for r in cfg['roles']}
        text = (
            '<tower-delegate to="coder" fresh="true" effort="medium" verify="fast">修复空指针</tower-delegate>'
            '<tower-delegate to="ops" verify="full">跑全链路</tower-delegate>'
            '<tower-delegate to="researcher" verify="skip">读文档</tower-delegate>'
        )

        # Default 4-tuple
        self.assertEqual(
            teams.parse_delegations(text, cfg['roles']),
            [
                (by_id['coder'], '修复空指针', False, 'medium'),
                (by_id['ops'], '跑全链路', False, None),
                (by_id['researcher'], '读文档', False, None),
            ],
        )
        # include_fresh=True -> 5-tuple
        self.assertEqual(
            teams.parse_delegations(text, cfg['roles'], include_fresh=True),
            [
                (by_id['coder'], '修复空指针', False, 'medium', True),
                (by_id['ops'], '跑全链路', False, None, False),
                (by_id['researcher'], '读文档', False, None, False),
            ],
        )
        # include_verify=True only -> 5-tuple
        self.assertEqual(
            teams.parse_delegations(text, cfg['roles'], include_verify=True),
            [
                (by_id['coder'], '修复空指针', False, 'medium', 'targeted'),
                (by_id['ops'], '跑全链路', False, None, 'full'),
                (by_id['researcher'], '读文档', False, None, 'none'),
            ],
        )
        # include_fresh=True, include_verify=True -> 6-tuple (plus v2 / full helpers)
        expected_6 = [
            (by_id['coder'], '修复空指针', False, 'medium', True, 'targeted'),
            (by_id['ops'], '跑全链路', False, None, False, 'full'),
            (by_id['researcher'], '读文档', False, None, False, 'none'),
        ]
        self.assertEqual(teams.parse_delegations(text, cfg['roles'], include_fresh=True, include_verify=True), expected_6)
        self.assertEqual(teams.parse_delegations_v2(text, cfg['roles']), expected_6)
        self.assertEqual(teams.parse_delegations_full(text, cfg['roles']), expected_6)

    def test_build_worker_prompt_injects_contracts_and_coordinator_fast_track(self):
        cfg = teams.daily_dev_preset()
        by_id = {r['id']: r for r in cfg['roles']}
        sid = '2b000001-0000-4000-8000-000000000001'
        teams.enable_team_session(sid, cfg, data_dir=self.data)

        # Factory @coder prompt reinforces verification tier discipline
        self.assertIn('优先按本单指定的验证档位执行', by_id['coder']['prompt'])

        # Worker verification tier contracts (L0 / L1 / L2)
        p_none, _ = teams.build_worker_prompt_with_delta(
            sid, cfg, by_id['coder'], '改注释', verify_mode='skip', data_dir=self.data,
        )
        self.assertIn('本单验证档位【免测 L0】', p_none)

        p_targeted, _ = teams.build_worker_prompt_with_delta(
            sid, cfg, by_id['coder'], '修 bug', verify_mode='targeted', data_dir=self.data,
        )
        self.assertIn('本单验证档位【精准局部快测 L1】', p_targeted)
        self.assertIn('严禁在当前中间开发、返修循环或简单小修中执行全量测试套件', p_targeted)

        p_full, _ = teams.build_worker_prompt_with_delta(
            sid, cfg, by_id['coder'], '收口', verify_mode='heavy', data_dir=self.data,
        )
        self.assertIn('本单验证档位【全量回归 L2】', p_full)

        # Coordinator must NOT receive worker L0/L1/L2 contract, even if verify_mode passed,
        # and MUST receive verify attribute docs + Fast-Track guidance.
        p_lead, _ = teams.build_worker_prompt_with_delta(
            sid, cfg, by_id['lead'], '修个小问题',
            allow_delegation=True, is_coordinator=True, verify_mode='targeted', data_dir=self.data,
        )
        self.assertNotIn('本单验证档位【', p_lead)
        proto = p_lead.split('委派协议')[1]
        self.assertIn('verify="targeted"', proto)
        self.assertIn('verify="full"', proto)
        self.assertIn('verify="none"', proto)
        self.assertIn('Fast-Track', proto)

        # Custom team template (no researcher/reviewer, custom write role @dev) still gets full protocol
        custom_cfg = teams.validate_team_config({
            'id': 'custom-mini',
            'name': '精简小队',
            'mode': 'dynamic',
            'coordinator_role': 'captain',
            'roles': [
                {
                    'id': 'captain', 'mention': 'captain', 'name': '队长',
                    'host': 'codex', 'permission_mode': 'write', 'can_delegate': True,
                    'prompt': '统筹',
                },
                {
                    'id': 'dev', 'mention': 'dev', 'name': '开发',
                    'host': 'codex', 'permission_mode': 'write', 'can_delegate': False,
                    'prompt': '写代码',
                },
            ],
        })
        sid2 = '2b000002-0000-4000-8000-000000000002'
        teams.enable_team_session(sid2, custom_cfg, data_dir=self.data)
        p_custom, _ = teams.build_worker_prompt_with_delta(
            sid2, custom_cfg, custom_cfg['roles'][0], '修个小 bug',
            allow_delegation=True, is_coordinator=True, data_dir=self.data,
        )
        custom_proto = p_custom.split('委派协议')[1]
        self.assertIn('to="dev" verify="targeted"', custom_proto)
        self.assertIn('@dev', custom_proto)
        self.assertNotIn('@reviewer', custom_proto)
        self.assertNotIn('@researcher', custom_proto)

    def test_resolve_step_verify_mode_defaults_and_overrides(self):
        cfg = teams.daily_dev_preset()
        by_id = {r['id']: r for r in cfg['roles']}
        resolve = team_orchestrator._resolve_step_verify_mode

        # Explicit overrides apply across roles
        self.assertEqual(resolve(by_id['coder'], 'full', brief='修小 bug'), ('full', 'explicit'))
        self.assertEqual(resolve(by_id['ops'], 'fast', brief='快测'), ('targeted', 'explicit'))
        self.assertEqual(resolve(by_id['reviewer'], 'skip', brief='只读'), ('none', 'explicit'))

        # Read-only and standard roles default to (None, None)
        self.assertEqual(resolve(by_id['reviewer'], None, brief='代码审查'), (None, None))
        self.assertEqual(resolve(by_id['researcher'], None, brief='读仓库'), (None, None))
        self.assertEqual(resolve(by_id['ops'], None, brief='跑全链路'), (None, None))

        # Write role (@coder): normal & localized fixes -> targeted
        self.assertEqual(
            resolve(by_id['coder'], None, brief='修复 parser.py 空指针', user_goal='修 parser.py 空指针'),
            ('targeted', 'auto_targeted'),
        )
        # Incremental command `make test-py` / `make test-changed` must NOT trigger auto_full
        self.assertEqual(
            resolve(by_id['coder'], None, brief='改完运行 make test-py', user_goal='改完运行 make test-changed'),
            ('targeted', 'auto_targeted'),
        )
        # Bare `make test` or explicit full regression demand on initial call -> auto_full
        self.assertEqual(
            resolve(by_id['coder'], None, brief='修复并运行 make test', user_goal='修复问题'),
            ('full', 'auto_full'),
        )
        self.assertEqual(
            resolve(by_id['coder'], None, brief='先改第一处', user_goal='重构并跑全量回归'),
            ('full', 'auto_full'),
        )
        # Revision loop / subsequent call suppresses user_goal full demand unless brief asks directly
        self.assertEqual(
            resolve(by_id['coder'], None, brief='修复审查第2条', user_goal='重构并跑全量回归', is_revision=True),
            ('targeted', 'auto_revision'),
        )
        self.assertEqual(
            resolve(by_id['coder'], None, brief='再改一下边界', user_goal='重构并跑全量回归', prior_calls=1),
            ('targeted', 'auto_revision'),
        )
        self.assertEqual(
            resolve(by_id['coder'], None, brief='最终修改后跑完整回归', user_goal='重构并跑全量回归', prior_calls=1, is_revision=True),
            ('full', 'auto_full'),
        )

    def test_checkpoint_serialization_and_legacy_deserialization(self):
        cfg = teams.daily_dev_preset()
        by_id = {r['id']: r for r in cfg['roles']}

        ser_6 = team_orchestrator._serialize_delegation_item(
            (by_id['coder'], '修 bug', False, 'medium', True, 'targeted'),
            handoff_logged=True,
        )
        self.assertEqual(ser_6, {
            'role_id': 'coder',
            'brief': '修 bug',
            'allow_cli_fallback': False,
            'effort_override': 'medium',
            'force_fresh': True,
            'verify_mode': 'targeted',
            'handoff_logged': True,
        })

        # None verify_mode omits key; legacy 5-tuple works seamlessly
        ser_5 = team_orchestrator._serialize_delegation_item(
            (by_id['ops'], '复核', True, None, False),
        )
        self.assertEqual(ser_5, {
            'role_id': 'ops',
            'brief': '复核',
            'allow_cli_fallback': True,
            'effort_override': None,
        })
        self.assertNotIn('verify_mode', ser_5)

        # Normalize 4-tuple, 5-tuple, 6-tuple
        self.assertEqual(
            team_orchestrator._normalize_delegation_tuple((by_id['coder'], 'x', False, None)),
            (by_id['coder'], 'x', False, None, False, None),
        )
        self.assertEqual(
            team_orchestrator._normalize_delegation_tuple((by_id['coder'], 'x', False, 'low', True)),
            (by_id['coder'], 'x', False, 'low', True, None),
        )

    def test_final_gate_classify_and_resolve_target_and_prompt(self):
        cfg = teams.daily_dev_preset()

        # Legacy caller without diff metrics MUST remain 'full'
        self.assertEqual(final_gate.classify_gate_mode(cfg, {'executed_roles': ['coder']}), 'full')
        self.assertEqual(final_gate.classify_gate_mode(cfg, {'changed_files': ['a.py']}), 'full')
        self.assertEqual(
            final_gate.classify_gate_mode(cfg, {'executed_roles': ['coder'], 'changed_file_count': 1, 'changed_lines': None}),
            'full',
        )

        # Trivial fix (<=2 files, <=40 lines, <=1 role, passing verification, 0 unmet, no failure) -> 'skip'
        trivial_ctx = {
            'executed_roles': ['coder'],
            'changed_files': ['auth.py', 'test_auth.py'],
            'changed_file_count': 2,
            'changed_lines': 28,
            'acceptance_items': [],
            'has_passing_verification': True,
            'has_failure_signal': False,
            'explicit_full_verification': False,
            'previous_rejection': False,
        }
        self.assertEqual(final_gate.classify_gate_mode(cfg, trivial_ctx), 'skip')
        self.assertFalse(final_gate.should_run_final_gate(cfg, trivial_ctx))

        # Pure doc edit -> 'skip'
        doc_ctx = {
            'executed_roles': ['coder'],
            'changed_files': ['README.md'],
            'changed_file_count': 1,
            'changed_lines': 12,
            'acceptance_items': [],
            'has_passing_verification': False,
        }
        self.assertEqual(final_gate.classify_gate_mode(cfg, doc_ctx), 'skip')

        # Code edit WITHOUT passing verification -> NOT skipped ('light')
        unverified_ctx = dict(trivial_ctx, has_passing_verification=False)
        self.assertEqual(final_gate.classify_gate_mode(cfg, unverified_ctx), 'light')
        self.assertTrue(final_gate.should_run_final_gate(cfg, unverified_ctx))

        # Failure signal / previous rejection / explicit full verification -> NEVER skipped or downgraded
        self.assertEqual(final_gate.classify_gate_mode(cfg, dict(trivial_ctx, has_failure_signal=True)), 'full')
        self.assertEqual(final_gate.classify_gate_mode(cfg, dict(trivial_ctx, previous_rejection=True)), 'full')
        self.assertEqual(final_gate.classify_gate_mode(cfg, dict(trivial_ctx, explicit_full_verification=True)), 'full')

        # Trivial diff WITH unmet required acceptance item -> 'light' (<=2 unmet) or 'full' (>2 unmet)
        one_unmet = [{'item_key': 'k1', 'required': True, 'status': 'pending'}]
        three_unmet = [{'item_key': f'k{i}', 'required': True, 'status': 'pending'} for i in range(3)]
        self.assertEqual(final_gate.classify_gate_mode(cfg, dict(trivial_ctx, acceptance_items=one_unmet)), 'light')
        self.assertEqual(final_gate.classify_gate_mode(cfg, dict(trivial_ctx, acceptance_items=three_unmet)), 'full')

        # Medium localized fix (3-5 files, <=150 lines) -> 'light'
        medium_ctx = dict(trivial_ctx, changed_files=['a.py', 'b.py', 'c.py'], changed_file_count=3, changed_lines=120)
        self.assertEqual(final_gate.classify_gate_mode(cfg, medium_ctx), 'light')

        # Large fix (>5 files or >150 lines) -> 'full'
        self.assertEqual(final_gate.classify_gate_mode(cfg, dict(medium_ctx, changed_file_count=6)), 'full')
        self.assertEqual(final_gate.classify_gate_mode(cfg, dict(medium_ctx, changed_lines=151)), 'full')

        # resolve_gate_target steps down effort to 'medium' on light tier and sets gate_tier
        target_light = final_gate.resolve_gate_target(cfg, '/unused', gate_mode='light')
        self.assertEqual(target_light['effort'], 'medium')
        self.assertEqual(target_light['gate_tier'], 'light')
        self.assertEqual(target_light['model'], 'gpt-6.2-sol')

        agy_cfg = json.loads(json.dumps(cfg))
        agy_cfg['final_gate'].update(host='antigravity', model='', effort='xhigh')
        target_agy_light = final_gate.resolve_gate_target(agy_cfg, '/unused', gate_mode='light')
        self.assertEqual(target_agy_light['effort'], 'medium')
        self.assertEqual(target_agy_light['model'], 'gemini-4-neon-medium')
        self.assertEqual(target_agy_light['gate_tier'], 'light')

        target_full = final_gate.resolve_gate_target(cfg, '/unused', gate_mode='full')
        self.assertEqual(target_full['effort'], 'xhigh')
        self.assertEqual(target_full['gate_tier'], 'full')

        # _build_prompt includes layered verification acceptance wording
        prompt = final_gate._build_prompt('修复小 bug', [], [], [], '草稿')
        self.assertIn('分层验证核验规则', prompt)
        self.assertIn('严禁仅因未运行无关全仓测试套件而驳回', prompt)

    def test_measure_turn_change_scope_and_signal_helpers(self):
        # Non-git directory returns (None, None)
        non_git = self.root / 'plain'
        non_git.mkdir()
        self.assertEqual(team_orchestrator._measure_turn_change_scope(str(non_git), {}, {}, ['a.py']), (None, None))

        # Real git repo with initial commit + pre-existing dirty file
        repo = self.root / 'repo'
        repo.mkdir()
        _git(repo, 'init', '-q')
        _git(repo, 'config', 'user.email', 'test@example.com')
        _git(repo, 'config', 'user.name', 'Test')
        (repo / 'app.py').write_text('def add(a, b):\n    return a - b\n', encoding='utf-8')
        (repo / 'pre_dirty.py').write_text('x = 1\n', encoding='utf-8')
        _git(repo, 'add', '.')
        _git(repo, 'commit', '-q', '-m', 'init')

        # Pre-existing dirty file untouched during the turn
        (repo / 'pre_dirty.py').write_text('x = 2\n' * 100, encoding='utf-8')
        init_ws = team_orchestrator._snapshot_workspace_files(str(repo))

        # Turn edits 0 files -> (0, 0) despite pre-existing dirty file!
        cur_ws_same = team_orchestrator._snapshot_workspace_files(str(repo))
        self.assertEqual(team_orchestrator._measure_turn_change_scope(str(repo), init_ws, cur_ws_same, []), (0, 0))

        # Turn fixes app.py (2 lines diff) and adds untracked test_app.py (5 lines)
        (repo / 'app.py').write_text('def add(a, b):\n    return a + b\n', encoding='utf-8')
        (repo / 'test_app.py').write_text('import app\n\ndef test_add():\n    assert app.add(1, 2) == 3\n', encoding='utf-8')
        cur_ws = team_orchestrator._snapshot_workspace_files(str(repo))
        files, lines = team_orchestrator._measure_turn_change_scope(str(repo), init_ws, cur_ws, ['app.py', 'test_app.py'])
        self.assertEqual(files, 2)
        self.assertEqual(lines, 6)  # 1 del + 1 add in app.py + 4 lines in test_app.py

        # Huge untracked file is capped at 200 lines
        (repo / 'big.txt').write_text('line\n' * 400, encoding='utf-8')
        cur_ws_big = team_orchestrator._snapshot_workspace_files(str(repo))
        files_big, lines_big = team_orchestrator._measure_turn_change_scope(str(repo), init_ws, cur_ws_big, ['big.txt'])
        self.assertEqual(files_big, 3)
        self.assertEqual(lines_big, 206)

        # Binary untracked file triggers changed_lines=None fallback
        (repo / 'img.bin').write_bytes(b'\x89PNG\r\n\x1a\n\x00\x00\x01')
        cur_ws_bin = team_orchestrator._snapshot_workspace_files(str(repo))
        files_bin, lines_bin = team_orchestrator._measure_turn_change_scope(str(repo), init_ws, cur_ws_bin, ['img.bin'])
        self.assertEqual(files_bin, 4)
        self.assertIsNone(lines_bin)

    def test_measure_turn_change_scope_untracked_dir_fallback_full(self):
        # Untracked directory (e.g. `?? new_dir/` from porcelain status) must NOT count as 0 lines
        dir_repo = self.root / 'dir_repo'
        dir_repo.mkdir()
        _git(dir_repo, 'init', '-q')
        _git(dir_repo, 'config', 'user.email', 'test@example.com')
        _git(dir_repo, 'config', 'user.name', 'Test')
        (dir_repo / 'base.py').write_text('x = 1\n', encoding='utf-8')
        _git(dir_repo, 'add', '.')
        _git(dir_repo, 'commit', '-q', '-m', 'init')
        dir_init_ws = team_orchestrator._snapshot_workspace_files(str(dir_repo))
        (dir_repo / 'new_dir').mkdir()
        (dir_repo / 'new_dir' / 'sub.py').write_text('y = 2\n', encoding='utf-8')
        dir_cur_ws = {'new_dir/': ('??', 0, 0)}
        files_dir, lines_dir = team_orchestrator._measure_turn_change_scope(
            str(dir_repo), dir_init_ws, dir_cur_ws, ['new_dir/'],
        )
        self.assertEqual(files_dir, 1)
        self.assertIsNone(lines_dir)
        self.assertEqual(
            final_gate.classify_gate_mode(
                teams.daily_dev_preset(),
                {
                    'executed_roles': ['coder'],
                    'changed_files': ['new_dir/'],
                    'changed_file_count': files_dir,
                    'changed_lines': lines_dir,
                    'has_passing_verification': True,
                },
            ),
            'full',
        )

    def test_measure_turn_change_scope_committed_edits_fallback_full(self):
        # Committed tracked edits during turn: `git diff --numstat HEAD` emits empty output -> fallback (file_count, None) -> 'full'
        commit_repo = self.root / 'commit_repo'
        commit_repo.mkdir()
        _git(commit_repo, 'init', '-q')
        _git(commit_repo, 'config', 'user.email', 'test@example.com')
        _git(commit_repo, 'config', 'user.name', 'Test')
        (commit_repo / 'big_change.py').write_text('a = 1\n', encoding='utf-8')
        _git(commit_repo, 'add', '.')
        _git(commit_repo, 'commit', '-q', '-m', 'init')
        commit_init_ws = team_orchestrator._snapshot_workspace_files(str(commit_repo))
        (commit_repo / 'big_change.py').write_text('\n'.join(f'line_{i} = {i}' for i in range(250)) + '\n', encoding='utf-8')
        _git(commit_repo, 'add', 'big_change.py')
        _git(commit_repo, 'commit', '-q', '-m', 'coder committed mid-turn')
        commit_cur_ws = team_orchestrator._snapshot_workspace_files(str(commit_repo))
        files_committed, lines_committed = team_orchestrator._measure_turn_change_scope(
            str(commit_repo), commit_init_ws, commit_cur_ws, ['big_change.py'],
        )
        self.assertEqual(files_committed, 1)
        self.assertIsNone(lines_committed)
        self.assertEqual(
            final_gate.classify_gate_mode(
                teams.daily_dev_preset(),
                {
                    'executed_roles': ['coder'],
                    'changed_files': ['big_change.py'],
                    'changed_file_count': files_committed,
                    'changed_lines': lines_committed,
                    'has_passing_verification': True,
                },
            ),
            'full',
        )

    def test_signal_helpers_negations_and_failures(self):
        self.assertFalse(team_orchestrator._receipts_have_failure_signal([
            {'text': '已修复登录报错；运行 make test-py T="tests.test_auth"：Ran 4 tests in 0.05s OK (0 failed)', 'meta': {}},
        ]))
        self.assertTrue(team_orchestrator._receipts_have_passing_verification([
            {'text': '已修复登录报错；运行 make test-py T="tests.test_auth"：Ran 4 tests in 0.05s OK (0 failed)'},
        ]))
        self.assertTrue(team_orchestrator._receipts_have_failure_signal([
            {'text': '已修复超时，但单测运行超时 (timeout)', 'meta': {}},
        ]))
        self.assertTrue(team_orchestrator._receipts_have_failure_signal([
            {'text': '1 failed, 2 passed', 'meta': {}},
        ]))
        self.assertTrue(team_orchestrator._receipts_have_failure_signal([
            {'text': '需要修改', 'meta': {'verdict': 'REVISE'}},
        ]))
        self.assertFalse(team_orchestrator._receipts_have_passing_verification([
            {'text': '测试未通过'},
        ]))
        self.assertFalse(team_orchestrator._receipts_have_passing_verification([
            {'text': '已修改 app.py'},
        ]))


class LayeredVerifyOrchestratorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.data = self.root / 'data'
        self.repo = self.root / 'repo'
        self.data.mkdir(parents=True)
        self.repo.mkdir(parents=True)
        _git(self.repo, 'init', '-q')
        _git(self.repo, 'config', 'user.email', 'test@example.com')
        _git(self.repo, 'config', 'user.name', 'Test')
        (self.repo / 'bug.py').write_text('VAL = 1\n', encoding='utf-8')
        for idx in range(4):
            (self.repo / f'mod{idx}.py').write_text(f'X{idx} = 0\n', encoding='utf-8')
        _git(self.repo, 'add', '.')
        _git(self.repo, 'commit', '-q', '-m', 'init')

        self.patches = [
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
            'title': '分层验证端到端测试',
            'cwd': str(self.repo),
            'project_name': 'repo',
            'created_at': now,
            'updated_at': now,
            'last_activity_at': now,
            'status': 'completed',
            'observed_by_board': True,
        }
        cfg = cfg or teams.daily_dev_preset()
        teams.enable_team_session(sid, cfg, data_dir=self.data)
        return cfg

    def test_e2e_trivial_bug_fix_uses_targeted_contract_and_skips_heavy_gate(self):
        sid = '2b000010-0000-4000-8000-000000000010'
        self._init_session(sid)
        seen_coder_prompts = []

        def worker(role, full_prompt, instruction):
            if role['id'] == 'lead':
                if not seen_coder_prompts:
                    # Omit verify= attribute -> orchestrator auto-resolves targeted for @coder
                    return ('<tower-delegate to="coder">修复 bug.py 返回值并跑定向单测</tower-delegate>', sid)
                return ('已修复 bug.py 并通过定向单测，问题解决。', sid)
            seen_coder_prompts.append(full_prompt)
            (self.repo / 'bug.py').write_text('VAL = 2\n', encoding='utf-8')
            return ('已修复 bug.py。运行定向单测 make test-py T="tests.test_bug"：Ran 2 tests in 0.02s OK (0 failed)', 'w-coder-1')

        with patch.object(final_gate, 'evaluate') as gate_eval:
            team_orchestrator.start_team_turn(
                self.board, sid, prompt='修复 bug.py 返回值错误', worker_executor=worker,
            )
            self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))

        gate_eval.assert_not_called()
        self.assertEqual(len(seen_coder_prompts), 1)
        self.assertIn('本单验证档位【精准局部快测 L1】', seen_coder_prompts[0])

        entries = teams.list_ledger_entries(sid)
        handoffs = [e['meta'] for e in entries if e['entry_kind'] == 'handoff' and e['meta'].get('to_mention') == 'coder']
        self.assertEqual(handoffs[0]['verify_mode'], 'targeted')
        coder_replies = [e['meta'] for e in entries if e['entry_kind'] == 'role_reply' and e['role_id'] == 'coder']
        self.assertEqual(coder_replies[0]['verify_mode'], 'targeted')
        self.assertEqual(coder_replies[0]['verify_source'], 'auto_targeted')
        self.assertFalse(any(e['entry_kind'] == 'gate' for e in entries))

    def test_e2e_medium_fix_uses_light_gate_and_explicit_full_or_failure_uses_full_gate(self):
        # 1) Medium 3-file edit -> light gate (effort='medium', gate_tier='light')
        sid_med = '2b000011-0000-4000-8000-000000000011'
        self._init_session(sid_med)
        lead_calls_med = {'n': 0}

        def worker_med(role, full_prompt, instruction):
            if role['id'] == 'lead':
                lead_calls_med['n'] += 1
                if lead_calls_med['n'] == 1:
                    return ('<tower-delegate to="coder" verify="targeted">修改三个模块并快测</tower-delegate>', sid_med)
                return ('三个模块已修改并验证完成。', sid_med)
            for idx in range(3):
                (self.repo / f'mod{idx}.py').write_text('\n'.join(f'line_{n} = {n}' for n in range(25)) + '\n', encoding='utf-8')
            return ('已修改 mod0..mod2，定向单测全部通过（Ran 6 tests OK）。', 'w-coder-med')

        with patch.object(final_gate, 'evaluate', return_value={
            'verdict': 'PASS', 'summary': '轻门禁核对通过', 'hard_issues': [], 'item_updates': [],
        }) as gate_eval:
            team_orchestrator.start_team_turn(
                self.board, sid_med, prompt='调整三个模块配置解析', worker_executor=worker_med,
            )
            self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid_med)))

        gate_eval.assert_called_once()
        target_med = gate_eval.call_args.args[0]
        self.assertEqual(target_med['effort'], 'medium')
        self.assertEqual(target_med['gate_tier'], 'light')
        gate_entries_med = [e for e in teams.list_ledger_entries(sid_med) if e['entry_kind'] == 'gate']
        self.assertEqual(gate_entries_med[-1]['meta']['gate_tier'], 'light')

        # 2) Reset repo clean, then run trivial 1-file fix where worker receipt has failure signal -> full gate!
        _git(self.repo, 'checkout', '--', '.')
        sid_fail = '2b000012-0000-4000-8000-000000000012'
        self._init_session(sid_fail)
        lead_calls_fail = {'n': 0}

        def worker_fail(role, full_prompt, instruction):
            if role['id'] == 'lead':
                lead_calls_fail['n'] += 1
                if lead_calls_fail['n'] == 1:
                    return ('<tower-delegate to="coder" verify="targeted">修 bug.py</tower-delegate>', sid_fail)
                return ('已完成修改，交付完成。', sid_fail)
            (self.repo / 'bug.py').write_text('VAL = 3\n', encoding='utf-8')
            return ('已改 bug.py，测试运行 FAILED (failures=1)', 'w-coder-fail')

        with patch.object(final_gate, 'evaluate', return_value={
            'verdict': 'PASS', 'summary': '兜底核对', 'hard_issues': [], 'item_updates': [],
        }) as gate_eval_fail:
            team_orchestrator.start_team_turn(
                self.board, sid_fail, prompt='修复 bug.py', worker_executor=worker_fail,
            )
            self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid_fail)))

        gate_eval_fail.assert_called_once()
        target_fail = gate_eval_fail.call_args.args[0]
        self.assertEqual(target_fail['effort'], 'xhigh')
        self.assertEqual(target_fail['gate_tier'], 'full')

        # 3) Trivial 1-file fix where user explicitly demands full regression -> full gate!
        _git(self.repo, 'checkout', '--', '.')
        sid_full = '2b000014-0000-4000-8000-000000000014'
        self._init_session(sid_full)
        lead_calls_full = {'n': 0}

        def worker_full(role, full_prompt, instruction):
            if role['id'] == 'lead':
                lead_calls_full['n'] += 1
                if lead_calls_full['n'] == 1:
                    return ('<tower-delegate to="coder" verify="targeted">修 bug.py</tower-delegate>', sid_full)
                return ('已修复并完成验证，交付完成。', sid_full)
            (self.repo / 'bug.py').write_text('VAL = 4\n', encoding='utf-8')
            return ('已修改 bug.py，定向单测全部通过（Ran 3 tests OK）。', 'w-coder-full')

        with patch.object(final_gate, 'evaluate', return_value={
            'verdict': 'PASS', 'summary': '全量门禁核对', 'hard_issues': [], 'item_updates': [],
        }) as gate_eval_full:
            team_orchestrator.start_team_turn(
                self.board, sid_full, prompt='修复 bug.py 并跑全量回归', worker_executor=worker_full,
            )
            self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid_full)))

        gate_eval_full.assert_called_once()
        target_full = gate_eval_full.call_args.args[0]
        self.assertEqual(target_full['effort'], 'xhigh')
        self.assertEqual(target_full['gate_tier'], 'full')

    def test_parallel_batch_and_legacy_checkpoint_resume(self):
        # 1) Parallel non-write batch preserves explicit verify_mode on parallel handoffs/replies
        sid_par = '2b000015-0000-4000-8000-000000000015'
        cfg_par = self._init_session(sid_par)
        cfg_par['final_gate']['enabled'] = False
        teams.enable_team_session(sid_par, cfg_par, data_dir=self.data)
        lead_calls = {'n': 0}
        seen_par = {}

        def par_worker(role, full_prompt, instruction):
            if role['id'] == 'lead':
                lead_calls['n'] += 1
                if lead_calls['n'] == 1:
                    return (
                        '<tower-delegate to="researcher">查目录</tower-delegate>'
                        '<tower-delegate to="ops" verify="none">核查日志</tower-delegate>',
                        sid_par,
                    )
                return ('并发检查完成。', sid_par)
            seen_par[role['id']] = full_prompt
            return (f"{role['id']} 完成", f"w-{role['id']}")

        team_orchestrator.start_team_turn(self.board, sid_par, prompt='核查现状', worker_executor=par_worker)
        self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid_par)))
        self.assertNotIn('本单验证档位【', seen_par['researcher'])
        self.assertIn('本单验证档位【免测 L0】', seen_par['ops'])
        entries_par = teams.list_ledger_entries(sid_par)
        ops_handoff = next(e['meta'] for e in entries_par if e['entry_kind'] == 'handoff' and e['meta'].get('to_mention') == 'ops')
        self.assertEqual(ops_handoff['verify_mode'], 'none')
        ops_reply = next(e['meta'] for e in entries_par if e['entry_kind'] == 'role_reply' and e['role_id'] == 'ops')
        self.assertEqual(ops_reply['verify_mode'], 'none')

        # 2) Legacy checkpoint dict without `verify_mode` resumes cleanly
        sid_leg = '2b000016-0000-4000-8000-000000000016'
        cfg_leg = self._init_session(sid_leg)
        cfg_leg['final_gate']['enabled'] = False
        teams.enable_team_session(sid_leg, cfg_leg, data_dir=self.data)
        legacy_cp = {
            'checkpoint_id': 'legacycp001',
            'kind': 'harness_unavailable',
            'blocked_role_id': 'coder',
            'blocked_role_name': '编码工程师',
            'blocked_role_mention': 'coder',
            'blocked_host': 'codex',
            'reason': '旧版检查点',
            'pending_instruction': '继续修 bug',
            'dynamic_resume_role_id': 'coder',
            'dynamic_coordinator_role_id': 'lead',
            'dynamic_remaining_delegations': [
                {'role_id': 'ops', 'brief': '跑测试', 'allow_cli_fallback': False, 'effort_override': None},
            ],
            'dynamic_feedback_blocks': [],
            'dynamic_hops': 1,
            'dynamic_handoff_logged': True,
            'user_goal': '修 bug',
        }
        teams.update_team_state(sid_leg, status='paused_checkpoint', checkpoint=legacy_cp, last_user_prompt='修 bug')
        resumed_prompts = {}

        def leg_worker(role, full_prompt, instruction):
            if role['id'] == 'lead':
                return ('旧版恢复执行完成。', sid_leg)
            resumed_prompts[role['id']] = full_prompt
            return (f"{role['id']} ok", f"w-leg-{role['id']}")

        team_orchestrator.start_team_turn(
            self.board, sid_leg, resume_checkpoint=True, expected_checkpoint_id='legacycp001',
            worker_executor=leg_worker,
        )
        self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid_leg)))
        # @coder still defaults to targeted, @ops stays without forced contract
        self.assertIn('本单验证档位【精准局部快测 L1】', resumed_prompts['coder'])
        self.assertNotIn('本单验证档位【', resumed_prompts['ops'])

    def test_checkpoint_pause_and_resume_preserves_verify_mode(self):
        sid = '2b000013-0000-4000-8000-000000000013'
        cfg = self._init_session(sid)
        cfg['final_gate']['enabled'] = False
        teams.enable_team_session(sid, cfg, data_dir=self.data)
        by_id = {r['id']: r for r in cfg['roles']}
        seen_prompts = []

        def pause_worker(role, full_prompt, instruction):
            if role['id'] == 'lead':
                return (
                    '<tower-delegate to="coder" verify="targeted">第一单修复</tower-delegate>'
                    '<tower-delegate to="ops" verify="full">第二单全量回测</tower-delegate>',
                    sid,
                )
            raise team_orchestrator._HarnessUnavailablePause(
                role=role, host=role['host'], reason='桌面端暂未启动', can_fallback_cli=True,
            )

        team_orchestrator.start_team_turn(self.board, sid, prompt='分步修复并验收', worker_executor=pause_worker)
        self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))

        paused_state = teams.get_team_session(sid)['state']
        self.assertEqual(paused_state['status'], 'paused_checkpoint')
        cp = paused_state['checkpoint']
        self.assertEqual(cp['verify_mode'], 'targeted')
        self.assertEqual(cp['dynamic_remaining_delegations'][0]['verify_mode'], 'full')

        def resume_worker(role, full_prompt, instruction):
            if role['id'] == 'lead':
                return ('已汇总收口。', sid)
            seen_prompts.append((role['id'], full_prompt))
            return (f"{role['id']} 完成", f"w-{role['id']}")

        team_orchestrator.start_team_turn(
            self.board, sid, resume_checkpoint=True, expected_checkpoint_id=cp['checkpoint_id'],
            worker_executor=resume_worker,
        )
        self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))

        self.assertEqual([rid for rid, _ in seen_prompts], ['coder', 'ops'])
        self.assertIn('本单验证档位【精准局部快测 L1】', seen_prompts[0][1])
        self.assertIn('本单验证档位【全量回归 L2】', seen_prompts[1][1])


class AcceptanceExtractionAndGoalFirstGateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.data = self.root / 'data'
        self.repo = self.root / 'repo'
        self.data.mkdir(parents=True)
        self.repo.mkdir(parents=True)
        _git(self.repo, 'init', '-q')
        _git(self.repo, 'config', 'user.email', 'test@example.com')
        _git(self.repo, 'config', 'user.name', 'Test')
        (self.repo / 'app.py').write_text('VAL = 1\n', encoding='utf-8')
        _git(self.repo, 'add', '.')
        _git(self.repo, 'commit', '-q', '-m', 'init')

        self.patches = [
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
            'title': '终验第一性原理测试',
            'cwd': str(self.repo),
            'project_name': 'repo',
            'created_at': now,
            'updated_at': now,
            'last_activity_at': now,
            'status': 'completed',
            'observed_by_board': True,
        }
        cfg = cfg or teams.daily_dev_preset()
        teams.enable_team_session(sid, cfg, data_dir=self.data)
        return cfg

    def test_casual_recap_lists_and_hypotheticals_do_not_create_acceptance_items(self):
        recap_prompt = (
            '所以我总结下几个方案：\n'
            '1. 协议重放\n'
            '2. 看官方日志\n'
            '3. pixel root+动态hook\n'
            '是这三吧，有遗漏吗'
        )
        self.assertTrue(teams.is_acceptance_query(recap_prompt))
        self.assertEqual(teams.extract_user_acceptance_items(recap_prompt), [])

        recap_no_q = (
            '所以我总结下几个方案：\n'
            '1. 协议重放\n'
            '2. 看官方日志\n'
            '3. pixel root+动态hook'
        )
        self.assertEqual(teams.extract_user_acceptance_items(recap_no_q), [])

        casual_directions = '总结一下方向：\n1. 方案一：协议重放\n2. 方案二：pixel root+动态hook'
        self.assertEqual(teams.extract_user_acceptance_items(casual_directions), [])

        hypothetical = (
            '分析一下可选思路：\n'
            '1. 比如必须在30秒以内返回结果。\n'
            '- 例如需要通过全链路测试。\n'
            '假设不能修改现有接口协议。\n'
            '如果必须真机实测会不会太慢。\n'
            '有可能必须真机解锁吗，感觉麻烦。'
        )
        self.assertEqual(teams.extract_user_acceptance_items(hypothetical), [])

        for query in (
            '思路梳理：\n1. 方案A\n2. 方案B\n是这几个吧',
            '目前方案：\n1. 第一步\n2. 第二步\n没漏吧',
            '这样理解对吗？',
            '按这个拆分行吗？',
            '你看这个方案合理吗，有啥建议',
        ):
            self.assertTrue(teams.is_acceptance_query(query), query)
            self.assertEqual(teams.extract_user_acceptance_items(query), [], query)

        real_acceptance = '请实施并验收。\n1. 耗时必须在30秒以内。\n- 必须覆盖三个案例。'
        self.assertFalse(teams.is_acceptance_query(real_acceptance))
        self.assertEqual(
            teams.extract_user_acceptance_items(real_acceptance),
            ['耗时必须在30秒以内。', '必须覆盖三个案例。'],
        )

        mixed_action_q = '耗时必须在30秒以内，请修复并确认能跑通吗？'
        self.assertFalse(teams.is_acceptance_query(mixed_action_q))
        self.assertEqual(teams.extract_user_acceptance_items(mixed_action_q), [mixed_action_q])

        mixed_multiline_q = '1. 耗时必须在30秒以内。\n2. 必须覆盖三个案例。\n这样行吗？'
        self.assertFalse(teams.is_acceptance_query(mixed_multiline_q))
        self.assertEqual(
            teams.extract_user_acceptance_items(mixed_multiline_q),
            ['耗时必须在30秒以内。', '必须覆盖三个案例。'],
        )

    def test_9bc37dc4_recap_skips_final_gate_even_with_existing_pending_item(self):
        sid = '9bc37dc4-0000-4000-8000-000000000001'
        self._init_session(sid)
        teams.upsert_acceptance_items(sid, ['必须覆盖三条全链路场景'])
        recap_prompt = (
            '所以我总结下几个方案：\n'
            '1. 协议重放\n'
            '2. 看官方日志\n'
            '3. pixel root+动态hook\n'
            '是这三吧，有遗漏吗'
        )
        with patch.object(final_gate, 'evaluate') as gate_eval:
            team_orchestrator.start_team_turn(
                self.board,
                sid,
                prompt=recap_prompt,
                worker_executor=lambda *args: ('对，就是这三条主线；另外还可以补充抓包对比。', sid),
            )
            self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))

        gate_eval.assert_not_called()
        items = teams.list_acceptance_items(sid)
        self.assertEqual([it['text'] for it in items], ['必须覆盖三条全链路场景'])
        self.assertEqual(items[0]['status'], 'pending')

    def test_build_prompt_goal_first_and_plain_language_contract(self):
        prompt = final_gate._build_prompt(
            '整体任务：修复登录与优化日志',
            [{'item_key': 'k1', 'required': True, 'status': 'pending', 'text': '耗时必须低于30秒'}],
            [],
            [],
            '讨论草稿回复',
            turn_user_prompt='先确认下这几个排查方向对不对？',
        )
        self.assertIn('current_turn_user_request', prompt)
        self.assertIn('以用户真实目标为最高基准', prompt)
        self.assertIn('简洁自然的大白话', prompt)
        self.assertIn('严禁在 `summary` 和 `reason` 中出现内部系统术语或机械计数', prompt)
        payload = json.loads(prompt.split('\n\n', 1)[1])
        self.assertEqual(payload['current_turn_user_request'], '先确认下这几个排查方向对不对？')
        self.assertEqual(payload['user_goal'], '整体任务：修复登录与优化日志')

    def test_gate_ledger_meta_enriches_goal_snippet_item_text_and_next_step_hint(self):
        # 1) REJECT round + FUSE_WARNING round enrich target_goal_snippet, item_text, and next_step_hint
        sid = '9bc37dc4-0000-4000-8000-000000000002'
        cfg = self._init_session(sid)
        cfg['max_hops'] = 1
        cfg['final_gate']['max_rejections'] = 1
        teams.enable_team_session(sid, cfg, data_dir=self.data)
        seen_turn_prompts = []
        raw_issue = {'category': 'unmet_criterion', 'item_key': '', 'reason': '缺少30秒以内的实测耗时', 'action_required': 'needs_execution'}

        def worker(role, full_prompt, instruction):
            if role['id'] == 'ops':
                return ('已运行部分检查，但未测耗时。', 'w-ops')
            if '终验门禁驳回单' in instruction:
                return ('<tower-delegate to="ops">再跑一次</tower-delegate>', sid) if len(seen_turn_prompts) == 1 else ('补充说明完成。', sid)
            if len(seen_turn_prompts) == 0:
                return ('<tower-delegate to="ops">执行回归</tower-delegate>', sid)
            return ('已整理好结果。', sid)

        def fake_eval(target, cwd, **kwargs):
            seen_turn_prompts.append(kwargs.get('turn_user_prompt'))
            key = kwargs['items'][0]['item_key']
            raw_issue['item_key'] = key
            return {
                'verdict': 'REJECT',
                'summary': '还缺30秒以内的实测结果',
                'hard_issues': [raw_issue],
                'item_updates': [{'item_key': key, 'status': 'failed', 'evidence': '未提供耗时数据'}],
            }

        user_prompt = '请优化性能。\n1. 耗时必须在30秒以内。\n第二行补充说明'
        with patch.object(final_gate, 'evaluate', side_effect=fake_eval):
            team_orchestrator.start_team_turn(self.board, sid, prompt=user_prompt, worker_executor=worker)
            self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))

        self.assertTrue(all(p == user_prompt for p in seen_turn_prompts))
        self.assertNotIn('item_text', raw_issue)  # Never mutate original issue dicts

        gate_entries = [e for e in teams.list_ledger_entries(sid) if e['entry_kind'] == 'gate']
        self.assertEqual([e['meta']['gate_verdict'] for e in gate_entries], ['REJECT', 'FUSE_WARNING'])

        reject_meta = gate_entries[0]['meta']
        self.assertEqual(reject_meta['target_goal_snippet'], '请优化性能。 1. 耗时必须在30秒以内。 第二行补充说明')
        self.assertEqual(reject_meta['hard_issues'][0]['item_text'], '耗时必须在30秒以内。')
        self.assertEqual(reject_meta['next_step_hint'], '已自动退回主控按上述问题补充处理，完成后将再次复核。')

        fuse_meta = gate_entries[1]['meta']
        self.assertEqual(fuse_meta['target_goal_snippet'], '请优化性能。 1. 耗时必须在30秒以内。 第二行补充说明')
        self.assertEqual(fuse_meta['hard_issues'][0]['item_text'], '耗时必须在30秒以内。')
        self.assertEqual(
            fuse_meta['next_step_hint'],
            '已达到自动复核打回上限，上方已展示当前回复；你可直接采纳、继续追问，或在顶部验收清单中豁免/删除不适用项。',
        )


if __name__ == '__main__':
    unittest.main()
