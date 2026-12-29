"""Tests for Slice 2: B-tier gate bypass, A-tier review exemption, disclosed_blocker, and telemetry."""
from datetime import datetime
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from threading import Event
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

import confirmation_gate
import eval_team_health
import followup_outbox
import session_hosts
from tatai import paths
from tatai.core import board as core_board
from tatai.core import final_gate, team_orchestrator, teams
from tatai.web import handler as web_handler


def _git_env() -> dict[str, str]:
    return {
        'GIT_AUTHOR_NAME': 'Test',
        'GIT_AUTHOR_EMAIL': 'test@example.com',
        'GIT_COMMITTER_NAME': 'Test',
        'GIT_COMMITTER_EMAIL': 'test@example.com',
        'PATH': os.environ.get('PATH', '/usr/bin:/bin:/usr/local/bin'),
    }


def _create_health_schema(conn: sqlite3.Connection) -> None:
    conn.execute(
        'CREATE TABLE IF NOT EXISTS team_sessions ('
        'root_session_id TEXT PRIMARY KEY, '
        'config_json TEXT NOT NULL, '
        'state_json TEXT NOT NULL, '
        'updated_at REAL NOT NULL)'
    )
    conn.execute(
        'CREATE TABLE IF NOT EXISTS team_ledger ('
        'seq INTEGER PRIMARY KEY AUTOINCREMENT, '
        'root_session_id TEXT NOT NULL, '
        'entry_kind TEXT NOT NULL, '
        'role_id TEXT, '
        'text TEXT NOT NULL, '
        'meta_json TEXT, '
        'created_at REAL NOT NULL)'
    )


class GateLighteningUnitTests(unittest.TestCase):
    def setUp(self) -> None:
        self.roles = {
            '2-1': {'id': '2-1', 'host': 'codex', 'model': 'gpt-6.2-sol', 'permission_mode': 'write'},
            '1-2': {'id': '1-2', 'host': 'codex', 'model': 'gpt-6.1-sol', 'permission_mode': 'write'},
            '2-2': {'id': '2-2', 'host': 'antigravity', 'model': 'gemini-4-neon-high', 'permission_mode': 'read_only', 'review_gate': True},
            '3-1': {'id': '3-1', 'host': 'claude', 'model': 'claude-opus-4-7', 'permission_mode': 'read_only'},
        }

    def test_entry_model_and_host_respects_aiden_offloaded_gpt_vs_gemini(self) -> None:
        gemini_aiden_entry = {
            'role_id': '2-2',
            'meta': {
                'effective_model': 'aiden_gw/gemini-4-neon',
                'to_host': 'codex',
                'aiden_gemini_origin_host': 'antigravity',
            },
        }
        self.assertEqual(
            team_orchestrator._entry_model_and_host(gemini_aiden_entry, self.roles),
            ('aiden_gw/gemini-4-neon', 'antigravity'),
        )

        # Offloaded reviewer ran on aiden_gw/gpt-6.1-sol -> MUST remain codex family, even if origin_host is set
        gpt_offload_entry = {
            'role_id': '2-2',
            'meta': {
                'effective_model': 'aiden_gw/gpt-6.1-sol',
                'to_host': 'codex',
                'review_aiden_offloaded': True,
                'aiden_gemini_origin_host': 'antigravity',
            },
        }
        self.assertEqual(
            team_orchestrator._entry_model_and_host(gpt_offload_entry, self.roles),
            ('aiden_gw/gpt-6.1-sol', 'codex'),
        )

        # Sub-instance falls back to base role id
        sub_entry = {'role_id': '2-1#1', 'meta': {}}
        self.assertEqual(
            team_orchestrator._entry_model_and_host(sub_entry, self.roles),
            ('gpt-6.2-sol', 'codex'),
        )

    def test_receipts_have_clean_heterogeneous_review_cases(self) -> None:
        codex_write = {
            'seq': 1,
            'role_id': '2-1',
            'text': '已修改 src/service.py',
            'meta': {
                'permission_mode': 'write',
                'action_mode': 'code',
                'changed_files': ['src/service.py'],
                'effective_model': 'gpt-6.2-sol',
                'to_host': 'codex',
            },
        }
        gemini_review = {
            'seq': 2,
            'role_id': '2-2',
            'text': '审查结论：PASS，未发现阻断性问题。',
            'meta': {
                'permission_mode': 'read_only',
                'action_mode': 'review',
                'verdict': 'PASS',
                'effective_model': 'aiden_gw/gemini-4-neon',
                'to_host': 'codex',
                'aiden_gemini_origin_host': 'antigravity',
            },
        }
        aiden_gpt_review = {
            'seq': 2,
            'role_id': '2-2',
            'text': '审查结论：PASS，未发现阻断性问题。',
            'meta': {
                'permission_mode': 'read_only',
                'action_mode': 'review',
                'verdict': 'PASS',
                'effective_model': 'aiden_gw/gpt-6.1-sol',
                'to_host': 'codex',
                'review_aiden_offloaded': True,
                'aiden_gemini_origin_host': 'antigravity',
            },
        }
        self.assertTrue(team_orchestrator._receipts_have_clean_heterogeneous_review(
            [codex_write, gemini_review], self.roles,
        ))
        self.assertFalse(team_orchestrator._receipts_have_clean_heterogeneous_review(
            [codex_write, aiden_gpt_review], self.roles,
        ))

        # Unreviewed subsequent production write invalidates heterogeneous review
        later_prod_write = {
            'seq': 3,
            'role_id': '2-1',
            'text': '又改了 src/handler.py',
            'meta': {
                'permission_mode': 'write',
                'action_mode': 'code',
                'changed_files': ['src/handler.py'],
                'effective_model': 'gpt-6.2-sol',
                'to_host': 'codex',
            },
        }
        self.assertFalse(team_orchestrator._receipts_have_clean_heterogeneous_review(
            [codex_write, gemini_review, later_prod_write], self.roles,
        ))

        # Pure low-risk asset write has no production writes -> returns False
        low_risk_write = {
            'seq': 1,
            'role_id': '1-2',
            'text': '调整样式',
            'meta': {
                'permission_mode': 'write',
                'action_mode': 'code',
                'changed_files': ['web/styles/theme.css', 'tests/test_ui.py'],
                'effective_model': 'gpt-6.1-sol',
                'to_host': 'codex',
            },
        }
        self.assertFalse(team_orchestrator._receipts_have_clean_heterogeneous_review(
            [low_risk_write, gemini_review], self.roles,
        ))

    def test_heterogeneous_review_normalizes_cross_coordinate_scopes(self):
        with tempfile.TemporaryDirectory() as tmp:
            cwd = str(Path(tmp) / 'repo')
            Path(cwd).mkdir()
            alias = Path(tmp) / 'alias'
            alias.symlink_to(cwd, target_is_directory=True)
            write = {'seq': 1, 'role_id': '2-1', 'text': '完成', 'meta': {
                'action_mode': 'code', 'permission_mode': 'write',
                'external_changed_files': [cwd + '/src/service.py'],
                'commit_deltas': [{'sha': 'x', 'worktree': cwd, 'files': ['src/service.py']}],
            }}
            review = {'seq': 2, 'role_id': '2-2', 'text': 'PASS', 'meta': {
                'action_mode': 'review', 'permission_mode': 'read_only', 'verdict': 'PASS',
            }}
            for scope in ['src', './src/service.py', str(alias / 'src/service.py'), '.', cwd]:
                review['meta']['scope_paths'] = [scope]
                self.assertTrue(team_orchestrator._receipts_have_clean_heterogeneous_review(
                    [write, review], self.roles, cwd=cwd))
            review['meta']['scope_paths'] = [cwd + '/src/service.py (已删除/还原)']
            write['meta'] = {'action_mode': 'code', 'permission_mode': 'write', 'changed_files': ['src/service.py']}
            self.assertTrue(team_orchestrator._receipts_have_clean_heterogeneous_review([write, review], self.roles, cwd=cwd))
            write['meta']['changed_files'] = [str(Path(tmp) / 'other/service.py')]
            review['meta']['scope_paths'] = ['.']
            self.assertFalse(team_orchestrator._receipts_have_clean_heterogeneous_review([write, review], self.roles, cwd=cwd))
            self.assertTrue(team_orchestrator._receipts_have_clean_heterogeneous_review([write, review], self.roles))

    def test_superseded_review_normalizes_both_directions_without_external_dot_coverage(self):
        with tempfile.TemporaryDirectory() as cwd:
            bad = {'text': 'REVISE', 'meta': {'scope_paths': ['src/a.py'], 'verdict': 'REVISE'}}
            good = {'text': 'PASS', 'meta': {'scope_paths': [cwd + '/src/a.py'], 'verdict': 'PASS'}}
            for left, right in [('src/a.py', cwd + '/src/a.py'),
                                (cwd + '/src/a.py (已删除/还原)', './src/a.py'),
                                (cwd + '/src/a.py', cwd), ('src/a.py', '**')]:
                bad['meta']['scope_paths'] = [left]
                good['meta']['scope_paths'] = [right]
                self.assertTrue(team_orchestrator._review_entry_is_superseded(1, bad, [(2, good)], cwd=cwd))
            bad['meta']['scope_paths'] = [str(Path(cwd).parent / 'external/a.py')]
            good['meta']['scope_paths'] = ['.']
            self.assertFalse(team_orchestrator._review_entry_is_superseded(1, bad, [(2, good)], cwd=cwd))
            self.assertTrue(team_orchestrator._review_entry_is_superseded(1, bad, [(2, good)]))
            good['meta']['scope_paths'] = ['src/a.py']
            bad['meta']['scope_paths'] = ['src/a.py', 'src/b.py']
            self.assertFalse(team_orchestrator._review_entry_is_superseded(1, bad, [(2, good)], cwd=cwd))
            self.assertFalse(team_orchestrator._review_entry_is_superseded(2, bad, [(1, good)], cwd=cwd))

    def test_turn_requests_uncommitted_commit_detector(self) -> None:
        affirmative = (
            '修复后请 git commit 一下',
            '修完后提交代码',
            '验证通过后提交收口',
            '请把改动提交到隔离分支',
            '做一次提交',
            '完成后请完成提交',
            '顺手帮我提交',
            '修好后顺手提交一下',
        )
        for text in affirmative:
            with self.subTest(text=text):
                self.assertTrue(team_orchestrator._turn_requests_uncommitted_commit(text, False))
                self.assertFalse(team_orchestrator._turn_requests_uncommitted_commit(text, True))

        negative_or_question = (
            '',
            '帮我修复问题，不要提交',
            '先不提交，先给我看结果',
            '暂不提交代码',
            '这里还有未提交的改动吗？',
            '当前改动尚未提交',
            '无需提交代码，只运行单测',
            '不提交，保持工作区改动',
            '需要提交代码吗？',
            '是否 git commit？',
        )
        for text in negative_or_question:
            with self.subTest(text=text):
                self.assertFalse(team_orchestrator._turn_requests_uncommitted_commit(text, False))


class GateLighteningAndDisclosedBlockerE2ETests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.data = self.root / 'data'
        self.workspace = self.root / 'workspace'
        self.data.mkdir(parents=True)
        self.workspace.mkdir(parents=True)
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
            patch.object(team_orchestrator, '_should_call_archive_bridge', return_value=False),
            patch.object(team_orchestrator, 'schedule_hide_background_conversation'),
        ]
        for p in self.patches:
            p.start()
        followup_outbox._bump_cache()
        teams._invalidate_cache()
        self.board = core_board.Board(('127.0.0.1', 0), web_handler.Handler)

    def tearDown(self) -> None:
        self.board.server_close()
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def _init_git_repo(self, files: dict[str, str] | None = None) -> None:
        env = _git_env()
        subprocess.run(['git', '-C', str(self.workspace), 'init'], check=True, capture_output=True, env=env)
        base_files = files or {
            'src/mod_a.py': 'def a():\n    return 1\n',
            'src/mod_b.py': 'def b():\n    return 2\n',
            'src/mod_c.py': 'def c():\n    return 3\n',
        }
        for rel, content in base_files.items():
            target = self.workspace / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding='utf-8')
        subprocess.run(['git', '-C', str(self.workspace), 'add', '.'], check=True, capture_output=True, env=env)
        subprocess.run(['git', '-C', str(self.workspace), 'commit', '-m', 'init'], check=True, capture_output=True, env=env)

    def _write_lines(self, rel: str, total_lines: int) -> None:
        target = self.workspace / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        body = '\n'.join(f'x_{i} = {i}' for i in range(total_lines)) + '\n'
        target.write_text(body, encoding='utf-8')

    def _setup_session(self, root_sid: str) -> tuple[dict, dict]:
        cfg = teams.validate_team_config(teams.tiered_dev_preset())
        teams.enable_team_session(root_sid, cfg, virtual_root=True)
        self.board.sessions[root_sid] = {
            'session_id': root_sid, 'provider': 'antigravity', 'cwd': str(self.workspace), 'status': 'running',
        }
        roles = {r['id']: r for r in teams.active_roles(cfg)}
        return cfg, roles

    def _run_audit(
        self,
        root_sid: str,
        cfg: dict,
        roles: dict,
        *,
        turn_seq: int,
        turn_user_text: str,
        user_goal: str,
        draft: str,
        res: dict | None = None,
    ):
        reply_obj = res if res is not None else {
            'clean_reply': draft,
            'changed_files': [],
            'reply_meta': {'host': 'claude'},
        }
        return team_orchestrator._audit_closing_reply(
            self.board, root_sid, cfg, roles['3-1'],
            reply_obj,
            teams.normalize_final_gate(cfg['final_gate']),
            str(self.workspace),
            user_goal=user_goal,
            turn_user_text=turn_user_text,
            turn_start_seq=turn_seq,
            initial_workspace={},
            round_number=1,
            stop_event=Event(),
        ), reply_obj

    def test_b_tier_heterogeneous_review_bypasses_ai_gate_end_to_end(self) -> None:
        self._init_git_repo()
        for rel in ('src/mod_a.py', 'src/mod_b.py', 'src/mod_c.py'):
            self._write_lines(rel, 40)  # 3 files * ~40 lines = ~120 changed lines
        cfg, roles = self._setup_session('b-tier-bypass-ok')
        turn_seq = teams.append_ledger_entry('b-tier-bypass-ok', 'user', '优化三个业务模块并运行单测')
        teams.append_ledger_entry(
            'b-tier-bypass-ok', 'role_reply', '已修改 3 个业务模块',
            role_id='2-1',
            meta={
                'permission_mode': 'write',
                'action_mode': 'code',
                'changed_files': ['src/mod_a.py', 'src/mod_b.py', 'src/mod_c.py'],
                'effective_model': 'gpt-6.2-sol',
                'to_host': 'codex',
            },
        )
        teams.append_ledger_entry(
            'b-tier-bypass-ok', 'role_reply', '独立只读审查 PASS：逻辑一致，无阻断问题。',
            role_id='2-2',
            meta={
                'permission_mode': 'read_only',
                'action_mode': 'review',
                'verdict': 'PASS',
                'effective_model': 'gemini-4-neon-high',
                'to_host': 'antigravity',
            },
        )
        teams.append_ledger_entry(
            'b-tier-bypass-ok', 'role_reply', 'Ran 18 tests in 0.4s\nOK',
            role_id='1-2',
            meta={
                'permission_mode': 'standard',
                'action_mode': 'ops',
                'changed_files': [],
                'effective_model': 'gpt-6.1-sol',
                'to_host': 'codex',
            },
        )

        with patch.object(
            final_gate,
            'evaluate',
            return_value={'verdict': 'PASS', 'summary': '轻量核对通过', 'hard_issues': [], 'advisory_notes': []},
        ) as mock_eval:
            audit, res = self._run_audit(
                'b-tier-bypass-ok', cfg, roles,
                turn_seq=turn_seq,
                turn_user_text='优化三个业务模块并运行单测',
                user_goal='优化三个业务模块并运行单测',
                draft='已完成三个业务模块优化，独立审查 PASS 且 18 项单测全部通过。',
            )
        # Simplified binary gate always runs ultra-light input-vs-output check on task deliveries.
        self.assertIsNotNone(audit)
        self.assertEqual(audit['gate_tier'], 'light')
        self.assertEqual(audit['tier_reason'], 'delivery_review')
        mock_eval.assert_called_once()

    def test_b_tier_bypass_guardrails_still_invoke_ai_gate(self) -> None:
        def _run_guardrail_case(
            name: str,
            *,
            changed_files: list[str],
            lines_per_file: int = 40,
            review_model: str = 'gemini-4-neon-high',
            review_host: str = 'antigravity',
            review_aiden_offloaded: bool = False,
            turn_text: str = '优化业务模块并运行单测',
            user_goal: str = '优化业务模块并运行单测',
            draft: str = '已完成修改并通过单测。',
            add_pending_required: bool = False,
        ) -> None:
            with self.subTest(case=name):
                base_repo_files = {p: 'x = 0\n' for p in changed_files}
                repo_dir = self.root / f'ws_{name}'
                repo_dir.mkdir(parents=True, exist_ok=True)
                old_ws = self.workspace
                self.workspace = repo_dir
                try:
                    self._init_git_repo(base_repo_files)
                    for rel in changed_files:
                        self._write_lines(rel, lines_per_file)
                    sid = f'guard-{name}'
                    cfg, roles = self._setup_session(sid)
                    turn_seq = teams.append_ledger_entry(sid, 'user', turn_text)
                    if add_pending_required:
                        teams.upsert_acceptance_items(
                            sid,
                            [{'text': '必须完成全量回归测试', 'required': True}],
                            turn_start_seq=turn_seq,
                        )
                    teams.append_ledger_entry(
                        sid, 'role_reply', '完成代码修改',
                        role_id='2-1',
                        meta={
                            'permission_mode': 'write',
                            'action_mode': 'code',
                            'changed_files': changed_files,
                            'effective_model': 'gpt-6.2-sol',
                            'to_host': 'codex',
                        },
                    )
                    review_meta = {
                        'permission_mode': 'read_only',
                        'action_mode': 'review',
                        'verdict': 'PASS',
                        'effective_model': review_model,
                        'to_host': review_host,
                    }
                    if review_aiden_offloaded:
                        review_meta['review_aiden_offloaded'] = True
                        review_meta['aiden_gemini_origin_host'] = 'antigravity'
                    teams.append_ledger_entry(
                        sid, 'role_reply', '独立只读审查 PASS',
                        role_id='2-2',
                        meta=review_meta,
                    )
                    teams.append_ledger_entry(
                        sid, 'role_reply', 'Ran 12 tests in 0.2s\nOK',
                        role_id='1-2',
                        meta={
                            'permission_mode': 'standard',
                            'action_mode': 'ops',
                            'changed_files': [],
                            'effective_model': 'gpt-6.1-sol',
                            'to_host': 'codex',
                        },
                    )
                    with patch.object(
                        final_gate,
                        'evaluate',
                        return_value={'verdict': 'PASS', 'summary': 'ok', 'advisory_notes': []},
                    ) as mock_eval:
                        audit, _ = self._run_audit(
                            sid, cfg, roles,
                            turn_seq=turn_seq,
                            turn_user_text=turn_text,
                            user_goal=user_goal,
                            draft=draft,
                        )
                    self.assertIsNotNone(audit)
                    mock_eval.assert_called_once()
                finally:
                    self.workspace = old_ws

        _run_guardrail_case(
            'same_family_aiden_gpt_review',
            changed_files=['src/a.py', 'src/b.py', 'src/c.py'],
            review_model='aiden_gw/gpt-6.1-sol',
            review_host='codex',
            review_aiden_offloaded=True,
        )
        _run_guardrail_case(
            'high_risk_path',
            changed_files=['tatai/core/final_gate.py', 'src/b.py', 'src/c.py'],
        )
        _run_guardrail_case(
            'heavy_delivery_request',
            changed_files=['src/a.py', 'src/b.py', 'src/c.py'],
            turn_text='修改后帮我打包安装并重启应用生效',
            user_goal='修改后帮我打包安装并重启应用生效',
        )
        _run_guardrail_case(
            'unbacked_heavy_claim',
            changed_files=['src/a.py', 'src/b.py', 'src/c.py'],
            draft='已完成修改并重新安装部署到 /Applications/Tower.app 且重启生效。',
        )
        _run_guardrail_case(
            'pending_required_item',
            changed_files=['src/a.py', 'src/b.py', 'src/c.py'],
            add_pending_required=True,
        )
        _run_guardrail_case(
            'over_10_files',
            changed_files=[f'src/m_{i}.py' for i in range(11)],
            lines_per_file=10,
        )
        _run_guardrail_case(
            'over_500_lines',
            changed_files=['src/a.py', 'src/b.py', 'src/c.py'],
            lines_per_file=180,
        )
        _run_guardrail_case(
            'commit_requested_uncommitted',
            changed_files=['src/a.py', 'src/b.py', 'src/c.py'],
            turn_text='修改三个模块并帮我提交代码',
            user_goal='修改三个模块并帮我提交代码',
        )

    def test_disclosed_blocker_passes_without_waiver_bounce_or_verified_snapshot(self) -> None:
        self._init_git_repo()
        self._write_lines('src/mod_a.py', 50)
        self._write_lines('src/mod_b.py', 50)
        self._write_lines('src/mod_c.py', 50)
        cfg, roles = self._setup_session('disclosed-blocker-pass')
        turn_seq = teams.append_ledger_entry('disclosed-blocker-pass', 'user', '修复并验证真机实验，未达标时如实说明')
        teams.append_ledger_entry(
            'disclosed-blocker-pass', 'role_reply', '完成实验修改',
            role_id='2-1',
            meta={
                'permission_mode': 'write', 'action_mode': 'code',
                'changed_files': ['src/mod_a.py', 'src/mod_b.py', 'src/mod_c.py'],
                'effective_model': 'gpt-6.2-sol', 'to_host': 'codex',
            },
        )
        teams.append_ledger_entry(
            'disclosed-blocker-pass', 'role_reply', 'Ran 5 tests in 0.1s\nOK',
            role_id='1-2',
            meta={'permission_mode': 'standard', 'action_mode': 'ops', 'changed_files': []},
        )

        gate_return = {
            'verdict': 'PASS', 'summary': '如实披露未达标', 'hard_issues': [],
            'advisory_notes': [{'reason': '外部限制待用户决策'}], 'advisory_only': True,
        }
        with patch.object(final_gate, 'evaluate', return_value=gate_return):
            audit, res = self._run_audit(
                'disclosed-blocker-pass', cfg, roles,
                turn_seq=turn_seq,
                turn_user_text='结单汇报实验结论',
                user_goal='修复并验证真机实验',
                draft='已如实披露：真机实验未达标，受限于外部环境限制暂无法复现收益，待用户决策下一步。',
                res={'clean_reply': '已如实披露：真机实验未达标。', 'changed_files': [], 'reply_meta': {'host': 'claude', 'is_coordinator': True}, 'actual_harness': 'app'},
            )
        self.assertEqual(audit['gate_verdict'], 'PASS')
        self.assertTrue(audit.get('advisory_only'))
        self.assertEqual(audit['advisory_notes'], gate_return['advisory_notes'])

        entries = teams.list_ledger_entries('disclosed-blocker-pass', after_seq=turn_seq)
        gate_entries = [e for e in entries if e.get('entry_kind') == 'gate']
        self.assertEqual(len(gate_entries), 1)
        self.assertEqual(gate_entries[0]['text'], '自动复核通过')

        self.assertNotIn('waiver_question_guidance', audit)
        self.assertEqual(audit['gate_verdict'], 'PASS')

        # Must NOT save last_verified_snapshot
        state = (teams.get_team_session('disclosed-blocker-pass') or {}).get('state') or {}
        self.assertIsNone(state.get('last_verified_snapshot'))

    def test_anti_fabrication_guards_keep_reject_despite_disclosed_blocker(self) -> None:
        self._init_git_repo()
        self._write_lines('src/mod_a.py', 50)
        cfg, roles = self._setup_session('anti-fab-hidden')
        turn_seq = teams.append_ledger_entry('anti-fab-hidden', 'user', '修复并验证')
        teams.append_ledger_entry(
            'anti-fab-hidden', 'role_reply', '完成修改',
            role_id='2-1',
            meta={'permission_mode': 'write', 'action_mode': 'code', 'changed_files': ['src/mod_a.py']},
        )
        # (a) hidden_failure + disclosed_blocker -> stays REJECT
        with patch.object(
            final_gate,
            'evaluate',
            return_value={
                'verdict': 'REJECT',
                'summary': '隐瞒失败',
                'hard_issues': [{
                    'category': 'hidden_failure',
                    'item_key': 'real-check',
                    'reason': '存在未披露的失败信号',
                    'action_required': 'disclosed_blocker',
                }],
            },
        ):
            audit_a, _ = self._run_audit(
                'anti-fab-hidden', cfg, roles,
                turn_seq=turn_seq,
                turn_user_text='汇报进度',
                user_goal='修复并验证',
                draft='全部正常。',
            )
        self.assertEqual(audit_a['gate_verdict'], 'REJECT')

        # (b) Simplified input-vs-output gate no longer polices receipt claims via forbid_disclosed_blocker;
        #     explicit disclosed_blocker (outside hidden_failure) passes transparently as advisory_only.
        sid_b = 'anti-fab-unbacked'
        cfg_b, roles_b = self._setup_session(sid_b)
        turn_seq_b = teams.append_ledger_entry(sid_b, 'user', '修改并验证')
        teams.append_ledger_entry(
            sid_b, 'role_reply', '完成修改',
            role_id='2-1',
            meta={'permission_mode': 'write', 'action_mode': 'code', 'changed_files': ['src/mod_a.py']},
        )
        with patch.object(
            final_gate,
            'evaluate',
            return_value={
                'verdict': 'REJECT',
                'summary': '已披露外部卡点',
                'hard_issues': [{
                    'category': 'unmet_criterion',
                    'item_key': 'heavy-deploy',
                    'reason': '已如实披露环境限制',
                    'action_required': 'disclosed_blocker',
                }],
            },
        ):
            audit_b, _ = self._run_audit(
                sid_b, cfg_b, roles_b,
                turn_seq=turn_seq_b,
                turn_user_text='修改并验证',
                user_goal='修改并验证',
                draft='已如实披露环境限制。',
            )
        self.assertEqual(audit_b['gate_verdict'], 'REJECT')
        self.assertFalse(audit_b.get('advisory_only'))

    def test_entry_coordinator_missing_review_bounce_a_tier_exemption(self) -> None:
        # 1. Pure styles + tests WITH passing verification -> None
        sid_ok = 'a-tier-exempt-ok'
        cfg, roles = self._setup_session(sid_ok)
        start = teams.append_ledger_entry(sid_ok, 'user', '调整样式并补单测')
        teams.append_ledger_entry(
            sid_ok, 'role_reply', '已修改样式与单测',
            role_id='1-2',
            meta={'permission_mode': 'write', 'action_mode': 'code', 'changed_files': ['web/styles/theme.css', 'tests/test_ui.py']},
        )
        teams.append_ledger_entry(
            sid_ok, 'role_reply', 'Ran 8 tests in 0.1s\nOK',
            role_id='1-2',
            meta={'permission_mode': 'standard', 'action_mode': 'ops', 'changed_files': []},
        )
        self.assertIsNone(team_orchestrator._entry_coordinator_missing_review_bounce(
            sid_ok, cfg, roles['2-2'], entry_id='2-2', coord_id='3-1',
            turn_start_seq=start, write_role_ids={'1-2'},
        ))

        # 2. Pure styles + tests WITHOUT passing verification -> bounces
        sid_no_ver = 'a-tier-no-verify'
        cfg_nv, roles_nv = self._setup_session(sid_no_ver)
        start_nv = teams.append_ledger_entry(sid_no_ver, 'user', '调整样式并补单测')
        teams.append_ledger_entry(
            sid_no_ver, 'role_reply', '已修改样式与单测，尚未跑测试',
            role_id='1-2',
            meta={'permission_mode': 'write', 'action_mode': 'code', 'changed_files': ['web/styles/theme.css', 'tests/test_ui.py']},
        )
        self.assertIsNotNone(team_orchestrator._entry_coordinator_missing_review_bounce(
            sid_no_ver, cfg_nv, roles_nv['2-2'], entry_id='2-2', coord_id='3-1',
            turn_start_seq=start_nv, write_role_ids={'1-2'},
        ))

        # 3. Any production file (src/app.py) or high-risk (.github/workflows/ci.yml) -> bounces even with passing verification
        for unsafe in ('src/app.py', '.github/workflows/ci.yml'):
            with self.subTest(unsafe=unsafe):
                sid_u = f"a-tier-unsafe-{unsafe.replace('/', '_')}"
                cfg_u, roles_u = self._setup_session(sid_u)
                start_u = teams.append_ledger_entry(sid_u, 'user', '修改文件并运行单测')
                teams.append_ledger_entry(
                    sid_u, 'role_reply', '修改完成',
                    role_id='2-1',
                    meta={'permission_mode': 'write', 'action_mode': 'code', 'changed_files': [unsafe, 'tests/test_ui.py']},
                )
                teams.append_ledger_entry(
                    sid_u, 'role_reply', 'Ran 8 tests in 0.1s\nOK',
                    role_id='1-2',
                    meta={'permission_mode': 'standard', 'action_mode': 'ops', 'changed_files': []},
                )
                self.assertIsNotNone(team_orchestrator._entry_coordinator_missing_review_bounce(
                    sid_u, cfg_u, roles_u['2-2'], entry_id='2-2', coord_id='3-1',
                    turn_start_seq=start_u, write_role_ids={'2-1'},
                ))

    def test_eval_team_health_telemetry_counters_and_markdown(self) -> None:
        db_path = str(self.root / 'health.sqlite3')
        conn = sqlite3.connect(db_path)
        _create_health_schema(conn)
        cur_ts = datetime(2026, 12, 6, 10, 0, 0).timestamp()
        conn.execute(
            'INSERT INTO team_sessions(root_session_id, config_json, state_json, updated_at) VALUES(?, ?, ?, ?)',
            ('s_b_tier', json.dumps({'id': 'tiered-dev'}), json.dumps({'status': 'idle'}), cur_ts + 100),
        )
        entries = [
            ('s_b_tier', 'user', None, '修复三个模块', None, cur_ts + 10),
            (
                's_b_tier', 'role_reply', '3-1', '已完成交付',
                json.dumps({
                    'is_coordinator': True,
                    'final_gate_skip_reason': 'fast_track_b_tier_verified',
                    'turn_metrics': {'duration_ms': 1000, 'input_tokens': 100, 'output_tokens': 50, 'tokens': 150},
                }),
                cur_ts + 20,
            ),
            ('s_b_tier', 'user', None, '真机实验核对', None, cur_ts + 30),
            (
                's_b_tier', 'gate', None, '自动复核通过',
                json.dumps({
                    'gate_verdict': 'PASS',
                    'disclosed_blocker_pass': True,
                    'gate_tier': 'full',
                    'advisory_notes': [{'category': 'unmet_criterion', 'action_required': 'disclosed_blocker', 'reason': '真机限制'}],
                }),
                cur_ts + 40,
            ),
            # Negative control: REJECT gate with disclosed_blocker must NOT increment disclosed_blocker_pass_count
            (
                's_b_tier', 'gate', None, '终验门禁拦截打回',
                json.dumps({
                    'gate_verdict': 'REJECT',
                    'hard_issues': [{'category': 'hidden_failure', 'action_required': 'disclosed_blocker', 'reason': 'hidden'}],
                }),
                cur_ts + 50,
            ),
        ]
        conn.executemany(
            'INSERT INTO team_ledger(root_session_id, entry_kind, role_id, text, meta_json, created_at) '
            'VALUES(?, ?, ?, ?, ?, ?)',
            entries,
        )
        conn.commit()
        conn.close()

        report = eval_team_health.run_evaluation(
            db_path=db_path,
            preset='tiered-dev',
            current_start_str='2026-12-06 09:50:00',
            current_end_str='2026-12-06 11:00:00',
            baseline_hours=0.0,
        )
        l2 = report['current']['layer2_efficiency']
        self.assertEqual(l2['b_tier_gate_bypass_count'], 1)
        self.assertEqual(l2['disclosed_blocker_pass_count'], 1)

        md = eval_team_health.render_markdown(report)
        self.assertIn('B级跨族快道跳过门禁 (`fast_track_b_tier_verified`) 1 次', md)
        self.assertIn('已披露卡点放行 (`disclosed_blocker_pass`) 1 次', md)

    def test_sharded_heterogeneous_coverage_and_commit_inheritance_guardrails(self) -> None:
        from tatai.core import team_policy

        roles = {r['id']: r for r in teams.active_roles(teams.tiered_dev_preset())}
        # Arbitrary custom gateway prefixes resolve cleanly to their underlying model family.
        self.assertEqual(team_policy.model_family('coco/gpt-6.1-sol', 'codex'), 'codex')
        self.assertEqual(team_policy.model_family('custom_gw/gemini-4-neon-medium', 'codex'), 'gemini')
        self.assertFalse(team_policy.is_heterogeneous_pair('gpt-6.2-sol', 'codex', 'coco/gpt-6.1-sol', 'codex'))

        # Two production files written by Codex:
        multi_prod_write = {
            'seq': 1,
            'role_id': '2-1',
            'text': '已修改 src/a.py、src/b.py、tests/test_a.py',
            'meta': {
                'permission_mode': 'write',
                'action_mode': 'code',
                'changed_files': ['src/a.py', 'src/b.py', 'tests/test_a.py'],
                'effective_model': 'gpt-6.2-sol',
                'to_host': 'codex',
            },
        }
        # Partial cross-family coverage (src/a.py by Gemini, src/b.py only by same-family Codex) -> False
        rev_a_gemini = {
            'seq': 2, 'role_id': '2-2', 'text': 'PASS',
            'meta': {
                'permission_mode': 'read_only', 'action_mode': 'review', 'verdict': 'PASS',
                'scope_paths': ['src/a.py'], 'effective_model': 'gemini-4-neon-medium', 'to_host': 'antigravity',
            },
        }
        rev_b_codex = {
            'seq': 3, 'role_id': '1-2', 'text': 'PASS',
            'meta': {
                'permission_mode': 'read_only', 'action_mode': 'review', 'verdict': 'PASS',
                'scope_paths': ['src/b.py'], 'effective_model': 'aiden_gw/gpt-6.1-sol', 'to_host': 'codex',
            },
        }
        self.assertFalse(team_orchestrator._receipts_have_clean_heterogeneous_review(
            [multi_prod_write, rev_a_gemini, rev_b_codex], roles,
        ))

        # Full prod coverage by Gemini + test-only shard offloaded to Aiden GPT -> True
        rev_prod_gemini = {
            'seq': 2, 'role_id': '2-2', 'text': 'PASS',
            'meta': {
                'permission_mode': 'read_only', 'action_mode': 'review', 'verdict': 'PASS',
                'scope_paths': ['src/a.py', 'src/b.py'], 'effective_model': 'gemini-4-neon-medium', 'to_host': 'antigravity',
            },
        }
        rev_tests_aiden = {
            'seq': 3, 'role_id': '2-2', 'text': 'PASS',
            'meta': {
                'permission_mode': 'read_only', 'action_mode': 'review', 'verdict': 'PASS',
                'scope_paths': ['tests/test_a.py'], 'effective_model': 'aiden_gw/gpt-6.1-sol', 'to_host': 'codex',
                'review_aiden_offloaded': True,
            },
        }
        self.assertTrue(team_orchestrator._receipts_have_clean_heterogeneous_review(
            [multi_prod_write, rev_prod_gemini, rev_tests_aiden], roles,
        ))

        # Short approval inherits commit request from effective_turn_goal, while explicit negation overrides it.
        self.assertTrue(team_orchestrator._turn_requests_uncommitted_commit(
            '确认', False, effective_turn_goal='修复后提交代码',
        ))
        self.assertFalse(team_orchestrator._turn_requests_uncommitted_commit(
            '先别提交，只修复问题', False, effective_turn_goal='修复后提交代码',
        ))
        self.assertFalse(team_orchestrator._turn_requests_uncommitted_commit(
            '确认', True, effective_turn_goal='修复后提交代码',
        ))


if __name__ == '__main__':
    unittest.main()
