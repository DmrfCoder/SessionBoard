"""Comprehensive tests for non-blocking heterogeneous async code review."""
from contextlib import closing
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

from tatai import paths
from tatai.core import async_code_review, team_orchestrator, team_policy, teams


class _DummyBoard:
    def __init__(self):
        self.bumps = 0
        self.lock = threading.Lock()

    def bump_event_seq(self):
        self.bumps += 1


def _wait_until(predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return bool(predicate())


class AsyncReviewTriggerAndClassificationTests(unittest.TestCase):
    def test_user_explicitly_requested_code_review_matrix(self):
        positive = (
            '做代码审查',
            '做下代码审查',
            '做一次代码审查',
            '请做代码审查',
            '代码审查',
            '请做个 code review',
            'code review',
            '帮我 review 一下代码',
            '帮我 review 一下改动',
            '帮我 review diff',
            'review PR',
            '独立审查代码',
            '审查一下改动',
            '不要改代码，只做代码审查',
        )
        for text in positive:
            with self.subTest(positive=text):
                self.assertTrue(team_policy.user_explicitly_requested_code_review(text))

        negative = (
            '',
            None,
            '修复登录 bug 并跑单测',
            '不要审查',
            '不用审查',
            '不需要 code review',
            '免审',
            '跳过审查',
            '给我 review',
            '给我review',
            '方案 review',
            '预期方案给我review',
            '设计 review',
            '计划 review',
            '你设计个ui给我review',
            '做代码审查，不用审查？还是免审吧',
        )
        for text in negative:
            with self.subTest(negative=text):
                self.assertFalse(team_policy.user_explicitly_requested_code_review(text))

    def test_non_code_exclusion_and_real_code_filtering(self):
        non_code = (
            'README.md',
            'docs/design.mdx',
            'tests/test_engine.py',
            '__tests__/widget.spec.ts',
            'web/styles/main.css',
            'web/panel.scss',
            'web/i18n/zh-CN.json',
            'src/locales/en.yaml',
            'assets/shot.png',
            'assets/preview.jpg',
            'assets/banner.jpeg',
            'assets/anim.gif',
            'assets/hero.webp',
            'assets/fav.ico',
            'assets/raw.bmp',
            'assets/logo.svg',
            '.ui-audit/report.json',
            '.ui-audit/index.html',
            '.ui-audit/desktop/shot.png',
        )
        for path in non_code:
            with self.subTest(non_code=path):
                self.assertTrue(team_policy.is_non_code_for_async_review(path))

        real_code = (
            'tatai/core/engine.py',
            'web/app.js',
            'styles/auth.css',
            'locales/secrets.json',
            '.github/workflows/ci.yml',
            'tatai/core/final_gate.py',
            'src/PaymentService.ts',
        )
        for path in real_code:
            with self.subTest(real_code=path):
                self.assertFalse(team_policy.is_non_code_for_async_review(path))

        mixed = [
            './tatai/core/engine.py',
            'tatai/core/engine.py',
            'tests/test_engine.py',
            '.ui-audit/shot.png',
            'docs/notes.md',
            'web/app.js (已删除/还原)',
        ]
        self.assertEqual(
            team_policy.real_code_files_for_async_review(mixed),
            ['tatai/core/engine.py', 'web/app.js'],
        )

    def test_should_trigger_async_code_review_thresholds_and_guards(self):
        # <4 real code files and <150 lines -> skipped
        self.assertEqual(
            team_policy.should_trigger_async_code_review(
                changed_files=['a.py', 'b.py', 'c.py', 'tests/test_a.py', 'docs/a.md', '.ui-audit/shot.png'],
                changed_lines=149,
                tests_passed=True,
            ),
            (False, 'below_threshold'),
        )
        # >=4 real code files -> triggered
        self.assertEqual(
            team_policy.should_trigger_async_code_review(
                changed_files=['a.py', 'b.py', 'c.py', 'd.py'],
                changed_lines=20,
                tests_passed=True,
            ),
            (True, 'large_file_count'),
        )
        # >=150 lines -> triggered
        self.assertEqual(
            team_policy.should_trigger_async_code_review(
                changed_files=['a.py'],
                changed_lines=150,
                tests_passed=True,
            ),
            (True, 'large_line_diff'),
        )
        # Sensitive/high-risk path triggers even on 1 file / 5 lines
        self.assertEqual(
            team_policy.should_trigger_async_code_review(
                changed_files=['src/auth/guard.py'],
                changed_lines=5,
                tests_passed=True,
            ),
            (True, 'sensitive_path'),
        )
        self.assertEqual(
            team_policy.should_trigger_async_code_review(
                changed_files=['tatai/core/final_gate.py'],
                changed_lines=5,
                tests_passed=True,
            ),
            (True, 'sensitive_path'),
        )
        # Only non-code artifacts (even >=4 files & >=150 lines) -> skipped
        self.assertEqual(
            team_policy.should_trigger_async_code_review(
                changed_files=['README.md', 'tests/test_a.py', 'web/a.css', '.ui-audit/a.png', 'assets/b.webp'],
                changed_lines=300,
                tests_passed=True,
            ),
            (False, 'no_real_code_changes'),
        )
        # Guards: read-only, sync-reviewed, failed tests / failure signal
        self.assertEqual(
            team_policy.should_trigger_async_code_review(
                changed_files=['a.py', 'b.py', 'c.py', 'd.py'],
                changed_lines=200,
                tests_passed=True,
                turn_read_only=True,
            ),
            (False, 'read_only'),
        )
        self.assertEqual(
            team_policy.should_trigger_async_code_review(
                changed_files=['a.py', 'b.py', 'c.py', 'd.py'],
                changed_lines=200,
                tests_passed=True,
                sync_review_already_ran=True,
            ),
            (False, 'already_reviewed_sync'),
        )
        self.assertEqual(
            team_policy.should_trigger_async_code_review(
                changed_files=['a.py', 'b.py', 'c.py', 'd.py'],
                changed_lines=200,
                tests_passed=False,
            ),
            (False, 'tests_not_passed'),
        )
        self.assertEqual(
            team_policy.should_trigger_async_code_review(
                changed_files=['a.py', 'b.py', 'c.py', 'd.py'],
                changed_lines=200,
                tests_passed=True,
                has_failure_signal=True,
            ),
            (False, 'tests_not_passed'),
        )


class AsyncReviewDiffAndTargetTests(unittest.TestCase):
    def test_capture_diff_snapshot_scopes_to_real_code_and_untracked(self):
        env = {
            'GIT_AUTHOR_NAME': 'Test',
            'GIT_AUTHOR_EMAIL': 't@example.com',
            'GIT_COMMITTER_NAME': 'Test',
            'GIT_COMMITTER_EMAIL': 't@example.com',
            'PATH': '/usr/bin:/bin:/usr/local/bin',
        }
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            subprocess.run(['git', '-C', str(repo), 'init'], check=True, capture_output=True, env=env)
            (repo / 'app.py').write_text('def run():\n    return 1\n', encoding='utf-8')
            (repo / 'README.md').write_text('hello\n', encoding='utf-8')
            subprocess.run(['git', '-C', str(repo), 'add', 'app.py', 'README.md'], check=True, capture_output=True, env=env)
            subprocess.run(['git', '-C', str(repo), 'commit', '-m', 'init'], check=True, capture_output=True, env=env)
            start_sha = subprocess.run(
                ['git', '-C', str(repo), 'rev-parse', 'HEAD'], check=True, capture_output=True, text=True, env=env,
            ).stdout.strip()

            (repo / 'app.py').write_text('def run():\n    return 2\n    # extra\n', encoding='utf-8')
            (repo / 'README.md').write_text('changed docs\n' * 50, encoding='utf-8')
            (repo / 'new_mod.py').write_text('x = 1\ny = 2\n', encoding='utf-8')
            (repo / '.ui-audit').mkdir()
            (repo / '.ui-audit' / 'shot.png').write_bytes(b'\x89PNG\r\n\x1a\n')

            snap = async_code_review.capture_diff_snapshot(
                str(repo),
                changed_files=['app.py', 'README.md', 'new_mod.py', '.ui-audit/shot.png'],
                turn_start_head=start_sha,
            )
            self.assertEqual(snap['real_code_files'], ['app.py', 'new_mod.py'])
            self.assertEqual(snap['head_sha'], start_sha)
            self.assertGreaterEqual(snap['changed_lines'], 4)
            self.assertIn('app.py', snap['diff_text'])
            self.assertIn('new_mod.py', snap['diff_text'])
            self.assertNotIn('README.md', snap['diff_text'])
            self.assertNotIn('shot.png', snap['diff_text'])

            # Invalid turn_start_head falls back cleanly to HEAD
            snap_bad = async_code_review.capture_diff_snapshot(
                str(repo),
                changed_files=['app.py'],
                turn_start_head='deadbeef' * 5,
            )
            self.assertEqual(snap_bad['head_sha'], start_sha)
            self.assertIn('app.py', snap_bad['diff_text'])

    def test_resolve_async_review_target_strict_heterogeneity_and_fallbacks(self):
        cfg = teams.daily_dev_preset()
        abundant = {
            'model': 'aiden_gw/gpt-6.1-sol',
            'provider': 'aiden_gw',
            'tier': 'aiden_primary',
            'fallback_from': None,
            'reason': 'aiden_primary_available',
        }
        # Codex writer + trusted Claude -> Claude primary, Antigravity fallback
        with patch.object(async_code_review.claude_launch, 'resolve_claude', return_value='/bin/claude'), \
             patch.object(async_code_review.claude_launch, 'is_trusted', return_value=True), \
             patch.object(async_code_review.app_server_bridge, 'resolve_codex_cli', return_value='/bin/codex'):
            target = async_code_review.resolve_async_review_target(
                cfg, '/home/user/proj', writer_models=[('gpt-6.2-sol', 'codex')],
            )
        self.assertEqual(target['host'], 'claude')
        self.assertEqual(target['model'], 'sonnet')
        self.assertEqual(target['effort'], 'medium')
        self.assertEqual(target['reviewer_family'], 'claude')
        self.assertEqual(target['writer_families'], ['codex'])
        self.assertEqual([t['host'] for t in target['fallback_targets']], ['antigravity'])
        self.assertEqual(target['fallback_targets'][0]['model'], 'gemini-4-neon-medium')

        # Codex writer + untrusted/no Claude -> Antigravity primary, no fallback
        with patch.object(async_code_review.claude_launch, 'resolve_claude', return_value=None):
            target_gy = async_code_review.resolve_async_review_target(
                cfg, '/home/user/proj', writer_models=[{'model': 'aiden_gw/gpt-6.1-sol', 'host': 'codex'}],
            )
        self.assertEqual(target_gy['host'], 'antigravity')
        self.assertEqual(target_gy['harness'], 'app')
        self.assertEqual(target_gy['model'], 'gemini-4-neon-medium')
        self.assertEqual(target_gy['reviewer_family'], 'gemini')
        self.assertEqual(target_gy['fallback_targets'], [])

        # Gemini writer -> Abundant Codex primary, Claude + Antigravity? No, only Claude fallback (Gemini wrote code!)
        with patch.object(async_code_review.app_server_bridge, 'resolve_codex_cli', return_value='/bin/codex'), \
             patch.object(async_code_review.app_server_bridge, 'resolve_aiden_61_route', return_value=abundant, create=True), \
             patch.object(async_code_review.claude_launch, 'resolve_claude', return_value='/bin/claude'), \
             patch.object(async_code_review.claude_launch, 'is_trusted', return_value=True):
            target_cdx = async_code_review.resolve_async_review_target(
                cfg, '/home/user/proj', writer_models=[('gemini-4-neon-high', 'antigravity')],
            )
        self.assertEqual(target_cdx['host'], 'codex')
        self.assertEqual(target_cdx['model'], 'aiden_gw/gpt-6.1-sol')
        self.assertEqual(target_cdx['effort'], 'medium')
        self.assertEqual(target_cdx['reviewer_family'], 'codex')
        self.assertEqual([t['reviewer_family'] for t in target_cdx['fallback_targets']], ['claude'])

        # All 3 families wrote code -> exclude ONLY the single most-frequent primary writer family (codex)
        with patch.object(async_code_review.app_server_bridge, 'resolve_codex_cli', return_value='/bin/codex'), \
             patch.object(async_code_review.claude_launch, 'resolve_claude', return_value='/bin/claude'), \
             patch.object(async_code_review.claude_launch, 'is_trusted', return_value=True):
            target_3 = async_code_review.resolve_async_review_target(
                cfg,
                '/home/user/proj',
                writer_models=[
                    ('gpt-6.2-sol', 'codex'),
                    ('aiden_gw/gpt-6.1-sol', 'codex'),
                    ('opus', 'claude'),
                    ('gemini-4-neon-high', 'antigravity'),
                ],
            )
        self.assertEqual(target_3['reviewer_family'], 'claude')
        self.assertEqual([t['reviewer_family'] for t in target_3['fallback_targets']], ['gemini'])

        # Exclude remaining families -> None
        with patch.object(async_code_review.claude_launch, 'resolve_claude', return_value=None):
            self.assertIsNone(
                async_code_review.resolve_async_review_target(
                    cfg,
                    '/home/user/proj',
                    writer_models=[('gpt-6.2-sol', 'codex')],
                    exclude_families=('gemini',),
                )
            )


class AsyncReviewPromptAndNormalizationTests(unittest.TestCase):
    def test_architect_prompt_adds_p1_contract_and_bounds_the_spec(self):
        snapshot = {'diff_text': '@@ -1 +1 @@\n-old\n+new'}
        spec = '合理例外及遗留边界：外部服务受限。' + '甲' * 1600 + '不应出现的尾部'
        default = async_code_review.build_async_review_prompt(snapshot)
        self.assertEqual(default, async_code_review.build_async_review_prompt(snapshot, architect_spec=spec))
        prompt = async_code_review.build_async_review_prompt(
            snapshot, architect_spec=spec, check_patch_workarounds=True,
        )
        self.assertIn(teams.ARCHITECT_ANTI_PATCH_P1_RULE, prompt)
        self.assertIn(teams.ARCHITECT_PATCH_SMELLS, prompt)
        self.assertIn('单点缺陷最小修复不得报 P1', prompt)
        self.assertIn('禁过度抽象或无故扩改', prompt)
        self.assertIn('不得仅以该做法重复报 P1', prompt)
        excerpt = prompt.split('本轮施工契约（审查依据）：\n', 1)[1].split('\n\n变更文件', 1)[0]
        self.assertTrue(excerpt.startswith('合理例外及遗留边界'))
        self.assertLessEqual(len(excerpt), 1600)
        self.assertNotIn('不应出现的尾部', excerpt)

    def test_prompt_normalization_and_fix_prompt(self):
        prompt = async_code_review.build_async_review_prompt(
            {
                'real_code_files': ['tatai/core/engine.py'],
                'changed_lines': 42,
                'head_sha': 'abc1234',
                'diff_text': '@@ -1 +1 @@\n-old\n+new',
            },
            user_goal='防止并发竞态崩溃',
        )
        self.assertIn('P0/P1', prompt)
        self.assertIn('严禁报告代码风格', prompt)
        self.assertIn('CLEAN', prompt)
        self.assertIn('防止并发竞态崩溃', prompt)

        # Empty or nit-only findings force verdict='CLEAN'
        cleaned = async_code_review.normalize_async_review_result({
            'verdict': 'ALERT',
            'summary': '只有命名建议',
            'findings': [
                {'severity': 'P2', 'file': 'a.py', 'title': 'nit', 'reason': 'style nit', 'impact': '', 'fix_hint': ''},
                {'severity': 'P1', 'file': 'a.py', 'title': 'empty reason', 'reason': '   ', 'impact': '', 'fix_hint': ''},
            ],
        })
        self.assertEqual(cleaned['verdict'], 'CLEAN')
        self.assertEqual(cleaned['findings'], [])

        # Valid P0/P1 findings force verdict='ALERT'
        alert = async_code_review.normalize_async_review_result({
            'verdict': 'CLEAN',
            'summary': '',
            'findings': [
                {
                    'severity': 'p0',
                    'file': 'tatai/core/engine.py',
                    'title': '空指针崩溃',
                    'reason': 'session 为 None 时直接下标访问',
                    'impact': '服务线程崩溃',
                    'fix_hint': '增加 None 守卫',
                },
            ],
        })
        self.assertEqual(alert['verdict'], 'ALERT')
        self.assertEqual(len(alert['findings']), 1)
        self.assertEqual(alert['findings'][0]['severity'], 'P0')

        fix_prompt = async_code_review.build_async_review_fix_prompt(alert)
        self.assertIn('[P0] tatai/core/engine.py', fix_prompt)
        self.assertIn('session 为 None 时直接下标访问', fix_prompt)
        self.assertIn('增加 None 守卫', fix_prompt)


class AsyncReviewLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.quota_patch = patch.object(team_orchestrator, '_quota_exhausted_until', {})
        self.quota_patch.start()
        self.tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.tmp.name)
        self.patch_data = patch.object(paths, 'DATA_DIR', self.data_dir)
        self.patch_data.start()
        teams._invalidate_cache()
        self.cfg = teams.daily_dev_preset()
        self.root_sid = 'async-review-root-1'
        teams.enable_team_session(self.root_sid, self.cfg, data_dir=self.data_dir)
        self.board = _DummyBoard()
        self.snapshot = {
            'real_code_files': ['a.py', 'b.py', 'c.py', 'd.py'],
            'changed_lines': 80,
            'diff_text': '@@ -1 +1 @@\n-x\n+y',
            'head_sha': 'abc',
        }

    def tearDown(self):
        async_code_review.cancel_async_review(self.root_sid, reason='teardown')
        teams._invalidate_cache()
        self.patch_data.stop()
        self.tmp.cleanup()
        self.quota_patch.stop()

    def test_clean_review_updates_state_silently_without_ledger_or_bump(self):
        with patch.object(async_code_review.claude_launch, 'resolve_claude', return_value='/bin/claude'), \
             patch.object(async_code_review.claude_launch, 'is_trusted', return_value=True):
            job_id = async_code_review.schedule_async_code_review(
                self.board,
                self.root_sid,
                team_cfg=self.cfg,
                cwd='/home/user/repo',
                snapshot=self.snapshot,
                user_goal='修复逻辑',
                writer_models=[('gpt-6.2-sol', 'codex')],
                trigger_reason='large_file_count',
                turn_seq=3,
                runner=lambda target, cwd, prompt, **kwargs: {
                    'verdict': 'CLEAN',
                    'summary': '无 P0/P1 问题',
                    'findings': [],
                },
            )
        self.assertIsNotNone(job_id)
        self.assertTrue(_wait_until(lambda: not async_code_review.is_async_review_active(self.root_sid)))
        state = teams.get_team_session(self.root_sid, data_dir=self.data_dir)['state']
        self.assertEqual(state['async_review_state']['status'], 'clean')
        self.assertEqual(state['async_review_state']['job_id'], job_id)
        self.assertFalse(state['async_review_state']['fallback_used'])
        self.assertEqual([a['status'] for a in state['async_review_state']['attempts']], ['ok'])
        self.assertEqual(teams.list_ledger_entries(self.root_sid, data_dir=self.data_dir), [])
        self.assertEqual(self.board.bumps, 0)

    def _seed_alert(self, alert_id, files, *, findings=None, status='open'):
        teams.append_ledger_entry(
            self.root_sid, 'system', 'historical alert', data_dir=self.data_dir,
            meta={'kind': 'async_review_alert', 'alert_id': alert_id, 'status': status,
                  'checked_files': files,
                  'findings': findings if findings is not None else [
                      {'severity': 'P1', 'file': f} for f in files]})

    def _clean_review(self):
        threads = []
        thread_type = threading.Thread
        def make_thread(*args, **kwargs):
            thread = thread_type(*args, **kwargs)
            threads.append(thread)
            return thread

        with patch.object(async_code_review.claude_launch, 'resolve_claude', return_value='/bin/claude'), \
             patch.object(async_code_review.claude_launch, 'is_trusted', return_value=True), \
             patch.object(async_code_review.threading, 'Thread', side_effect=make_thread):
            job_id = async_code_review.schedule_async_code_review(
                self.board, self.root_sid, team_cfg=self.cfg, cwd=str(self.data_dir),
                snapshot=self.snapshot, user_goal='修复逻辑',
                writer_models=[('gpt-6.2-sol', 'codex')],
                trigger_reason='large_file_count', turn_seq=3,
                runner=lambda *args, **kwargs: {
                    'verdict': 'CLEAN', 'summary': '无 P0/P1 问题', 'findings': []})
        self.assertIsNotNone(job_id)
        for thread in threads:
            thread.join(timeout=3)
            self.assertFalse(thread.is_alive())
        self.assertTrue(_wait_until(lambda: not async_code_review.is_async_review_active(self.root_sid)))
        state = teams.get_team_session(self.root_sid, data_dir=self.data_dir)['state']
        self.assertEqual(state['async_review_state']['status'], 'clean')

    def _alert_meta(self, alert_id):
        return teams.get_async_review_alert(self.root_sid, alert_id, data_dir=self.data_dir)['meta']

    def test_clean_review_resolves_fully_covered_historical_alert(self):
        self._seed_alert('covered', ['elsewhere.py'], findings=[
            {'severity': 'P0', 'file': str(self.data_dir / 'a.py')},
            {'severity': 'P1', 'file': './b.py (已删除/还原)'},
            {'severity': 'P1', 'file': 'old.py', 'resolved': True},
            {'severity': 'P2', 'file': 'nit.py'}])
        self._clean_review()
        meta = self._alert_meta('covered')
        self.assertEqual(meta['status'], 'resolved')
        self.assertEqual(meta['resolved_by'], 'async_review_clean')
        self.assertEqual(self.board.bumps, 1)
        self.assertEqual(async_code_review.resolve_covered_async_review_alerts(
            self.root_sid, self.snapshot['real_code_files'], data_dir=self.data_dir), [])

    def test_clean_review_leaves_unrelated_historical_alert_open(self):
        self._seed_alert('unrelated', ['other.py'])
        self._clean_review()
        self.assertEqual(self._alert_meta('unrelated')['status'], 'open')
        self.assertEqual(self.board.bumps, 0)

    def test_clean_review_resolves_only_fully_covered_alert_in_mixed_set(self):
        self._seed_alert('covered', ['a.py', 'b.py'])
        self._seed_alert('partial', ['a.py', 'outside.py'])
        self._seed_alert('unrelated', ['other.py'])
        self._clean_review()
        self.assertEqual(self._alert_meta('covered')['status'], 'resolved')
        for alert_id in ('partial', 'unrelated'):
            self.assertEqual(self._alert_meta(alert_id)['status'], 'open')
        self.assertEqual(self.board.bumps, 1)

    def test_covered_alert_resolution_legacy_fallback_and_empty_paths(self):
        self._seed_alert('legacy', ['./a.py (已删除/还原)'], findings=[{'severity': 'P1'}])
        self._seed_alert('empty', [], findings=[])
        self._seed_alert('missing-file', ['a.py'], findings=[{'severity': 'P1', 'file': ''}])
        self._seed_alert('dismissed', ['a.py'], status='dismissed')
        self.assertEqual(async_code_review.resolve_covered_async_review_alerts(
            self.root_sid, [], data_dir=self.data_dir), [])
        self.assertEqual(async_code_review.resolve_covered_async_review_alerts(
            self.root_sid, ['a.py'], resolved_by='sync_review_pass',
            data_dir=self.data_dir), ['legacy'])
        self.assertEqual(self._alert_meta('legacy')['resolved_by'], 'sync_review_pass')
        for alert_id in ('empty', 'missing-file'):
            self.assertEqual(self._alert_meta(alert_id)['status'], 'open')
        self.assertEqual(self._alert_meta('dismissed')['status'], 'dismissed')

    def test_alert_review_falls_back_to_secondary_heterogeneous_host_and_writes_ledger(self):
        seen_hosts = []
        seen_prompts = []

        def fake_runner(target, cwd, prompt, **kwargs):
            seen_hosts.append(target['host'])
            seen_prompts.append(prompt)
            if target['host'] == 'claude':
                raise RuntimeError('claude quota exhausted')
            return {
                'verdict': 'ALERT',
                'summary': '发现并发状态覆盖风险',
                'findings': [{
                    'severity': 'P0',
                    'file': 'a.py',
                    'title': '竞态条件',
                    'reason': '无锁写共享字典',
                    'impact': '状态丢失',
                    'fix_hint': '加锁保护',
                }],
            }

        with patch.object(async_code_review.claude_launch, 'resolve_claude', return_value='/bin/claude'), \
             patch.object(async_code_review.claude_launch, 'is_trusted', return_value=True):
            job_id = async_code_review.schedule_async_code_review(
                self.board,
                self.root_sid,
                team_cfg=self.cfg,
                cwd='/home/user/repo',
                snapshot=self.snapshot,
                user_goal='修复状态同步',
                writer_models=[('gpt-6.2-sol', 'codex')],
                trigger_reason='large_file_count',
                turn_seq=5,
                runner=fake_runner,
                architect_spec='当前不变量：状态只能单向收敛。',
                check_patch_workarounds=True,
            )
        self.assertIsNotNone(job_id)
        self.assertTrue(_wait_until(lambda: self.board.bumps == 1))
        self.assertEqual(seen_hosts, ['claude', 'antigravity'])
        for prompt in seen_prompts:
            self.assertIn(teams.ARCHITECT_ANTI_PATCH_P1_RULE, prompt)
            self.assertIn('当前不变量：状态只能单向收敛。', prompt)
        entries = teams.list_ledger_entries(self.root_sid, data_dir=self.data_dir)
        self.assertEqual(len(entries), 1)
        meta = entries[0]['meta']
        self.assertEqual(meta['kind'], 'async_review_alert')
        self.assertEqual(meta['alert_id'], job_id)
        self.assertEqual(meta['head_sha'], 'abc')
        self.assertEqual(meta['status'], 'open')
        self.assertEqual(meta['severity'], 'P0')
        self.assertEqual(meta['reviewer_host'], 'antigravity')
        self.assertEqual(meta['reviewer_family'], 'gemini')
        self.assertEqual(meta['writer_families'], ['codex'])
        self.assertEqual(meta['trigger_reason'], 'large_file_count')
        self.assertEqual(meta['checked_files'], ['a.py', 'b.py', 'c.py', 'd.py'])
        self.assertEqual(meta['changed_lines'], 80)
        self.assertTrue(meta['fallback_used'])
        self.assertEqual(meta['reviewer_harness'], 'app')
        self.assertEqual(meta['initial_reviewer_host'], 'claude')
        self.assertEqual([a['status'] for a in meta['attempts']], ['error', 'ok'])

    def test_auth_failure_cools_personal_host_and_subsequent_selection_skips_it(self):
        team_policy.clear_host_auth_unavailable()
        self.addCleanup(team_policy.clear_host_auth_unavailable)
        targets = [
            {'host': 'claude', 'model': 'sonnet', 'reviewer_family': 'claude'},
            {'host': 'antigravity', 'model': 'gemini-4-neon-medium', 'reviewer_family': 'gemini'},
        ]
        self._run_candidates(targets, [RuntimeError('Not logged in · Please run /login'),
                                     {'verdict': 'CLEAN', 'summary': 'ok', 'findings': []}])
        self.assertTrue(team_policy.host_auth_unavailable('claude'))
        with patch.object(async_code_review, '_claude_target_available', return_value=True):
            target = async_code_review.select_reviewer_target(
                '/test/repo', writer_models=[('gpt-6.2-sol', 'codex')])
        self.assertEqual(target['host'], 'antigravity')
        self.assertEqual(target['fallback_targets'], [])

    def _run_candidates(self, targets, call):
        target = dict(targets[0], fallback_targets=targets[1:], writer_families=['codex'])
        with patch.object(async_code_review, 'resolve_async_review_target', return_value=target), \
             patch.object(async_code_review.final_gate, 'run_readonly_structured_call', side_effect=call) as mock_call:
            job = async_code_review.schedule_async_code_review(
                self.board, self.root_sid, team_cfg=self.cfg, cwd='/test/repo',
                snapshot=self.snapshot, user_goal='修复', writer_models=[('gpt-6.2-sol', 'codex')],
                trigger_reason='large_file_count', turn_seq=7,
            )
            self.assertTrue(_wait_until(lambda: not async_code_review.is_async_review_active(self.root_sid)))
        state = teams.get_team_session(self.root_sid, data_dir=self.data_dir)['state']['async_review_state']
        self.assertEqual(state['job_id'], job)
        self.assertEqual(state['turn_seq'], 7)
        self.assertEqual(state['checked_files'], self.snapshot['real_code_files'])
        self.assertIn('started_at', state)
        for kwargs in (call.kwargs for call in mock_call.call_args_list):
            self.assertEqual(kwargs['app_title'], 'tower-async-review-probe')
        return state

    def test_all_failed_candidates_record_last_actual_target_and_redacted_attempts(self):
        targets = [
            {'host': 'claude', 'model': 'sonnet', 'reviewer_family': 'claude'},
            {'host': 'antigravity', 'model': 'gemini-4-neon-medium', 'reviewer_family': 'gemini'},
        ]
        timeout = subprocess.TimeoutExpired('gemini-app-final-gate', 120)
        with self.assertLogs(async_code_review.__name__, level='WARNING') as logs:
            state = self._run_candidates(targets, [RuntimeError('api_key=sk-secret-value'), timeout])
        self.assertEqual(state['status'], 'error')
        for key, value in {
            'reviewer_host': 'antigravity', 'reviewer_model': 'gemini-4-neon-medium',
            'reviewer_harness': 'app', 'reviewer_family': 'gemini',
            'initial_reviewer_host': 'claude', 'initial_reviewer_model': 'sonnet',
            'initial_reviewer_harness': 'cli', 'initial_reviewer_family': 'claude',
            'fallback_used': True,
        }.items():
            self.assertEqual(state[key], value)
        self.assertEqual([a['status'] for a in state['attempts']], ['error', 'timeout'])
        self.assertEqual([a['harness'] for a in state['attempts']], ['cli', 'app'])
        self.assertNotIn('sk-secret-value', str(state) + str(logs.output))
        self.assertTrue(all(a['duration_ms'] >= 0 for a in state['attempts']))

    def test_single_failure_and_successful_fallback_observations(self):
        primary = {'host': 'claude', 'model': 'sonnet', 'reviewer_family': 'claude'}
        state = self._run_candidates([primary], [RuntimeError('failure')])
        self.assertFalse(state['fallback_used'])
        self.assertEqual(len(state['attempts']), 1)
        self.assertEqual(state['reviewer_host'], 'claude')
        secondary = {'host': 'antigravity', 'model': 'gemini-4-neon-medium', 'reviewer_family': 'gemini'}
        state = self._run_candidates([primary, secondary], [RuntimeError('failure'),
            {'verdict': 'CLEAN', 'summary': 'ok', 'findings': []}])
        self.assertEqual(state['status'], 'clean')
        self.assertTrue(state['fallback_used'])
        self.assertEqual([a['status'] for a in state['attempts']], ['error', 'ok'])

    def test_fallback_running_state_is_updated_before_execution(self):
        targets = [
            {'host': 'claude', 'model': 'sonnet', 'reviewer_family': 'claude'},
            {'host': 'antigravity', 'model': 'gemini-4-neon-medium', 'reviewer_family': 'gemini'},
        ]
        observed = []

        def call(target, *args, **kwargs):
            if target['host'] == 'claude':
                raise RuntimeError('failure')
            observed.append(teams.get_team_session(self.root_sid, data_dir=self.data_dir)['state']['async_review_state'])
            return {'verdict': 'CLEAN', 'summary': 'ok', 'findings': []}

        self._run_candidates(targets, call)
        self.assertEqual(observed[0]['status'], 'running')
        self.assertEqual(observed[0]['reviewer_host'], 'antigravity')
        self.assertEqual(observed[0]['reviewer_harness'], 'app')
        self.assertTrue(observed[0]['fallback_used'])
        self.assertEqual(len(observed[0]['attempts']), 1)

    def test_company_preflight_skip_is_recorded_without_personal_quota_memory(self):
        targets = [
            {'host': 'codex', 'model': 'aiden_gw/gpt-6.1-sol', 'reviewer_family': 'codex'},
            {'host': 'codex', 'model': 'aiden_gw/gemini-4-neon', 'reviewer_family': 'gemini'},
        ]
        with patch.object(teams, 'is_company_only_team', return_value=True), \
             patch.object(async_code_review.final_gate, '_validate_company_review_target',
                          side_effect=[RuntimeError('api_key=sk-preflight-secret'), None]), \
             patch.object(team_orchestrator, 'mark_host_quota_exhausted') as mark:
            state = self._run_candidates(targets, [{'verdict': 'CLEAN', 'summary': 'ok', 'findings': []}])
        mark.assert_not_called()
        self.assertEqual([a['status'] for a in state['attempts']], ['skipped', 'ok'])
        self.assertNotIn('sk-preflight-secret', str(state))
        self.assertIn('heterogeneous', state)

    def test_exhausted_personal_candidates_keep_stable_order_and_are_not_dropped(self):
        with patch.object(async_code_review, '_codex_cli_available', return_value=True), \
             patch.object(async_code_review, '_claude_target_available', return_value=True), \
             patch.object(async_code_review.team_policy, 'resolve_abundant_route', return_value={
                 'model': 'aiden_gw/gpt-6.1-sol', 'provider': async_code_review.app_server_bridge.AIDEN_GW_PROVIDER,
             }), patch.object(team_orchestrator, 'host_quota_exhausted', return_value=True) as exhausted:
            target = async_code_review.select_reviewer_target('/test')
        self.assertEqual([target['host'], *[t['host'] for t in target['fallback_targets']]],
                         ['codex', 'claude', 'antigravity'])
        self.assertEqual([call.args[0] for call in exhausted.call_args_list], ['claude', 'antigravity'])

    def test_personal_quota_error_tails_are_remembered_but_aiden_is_not(self):
        err = RuntimeError('launch failed')
        err.stderr_tail = 'quota exhausted'
        with patch.object(team_orchestrator, 'mark_host_quota_exhausted', wraps=team_orchestrator.mark_host_quota_exhausted) as mark:
            self._run_candidates([{'host': 'claude', 'model': 'sonnet'}], [err])
            mark.assert_called_once()
        with patch.object(async_code_review, '_codex_cli_available', return_value=True), \
             patch.object(async_code_review, '_claude_target_available', return_value=True), \
             patch.object(async_code_review.team_policy, 'resolve_abundant_route', return_value={'model': 'gpt-6.2-sol'}):
            target = async_code_review.select_reviewer_target('/test')
        self.assertEqual([target['host'], *[t['host'] for t in target['fallback_targets']]],
                         ['codex', 'antigravity', 'claude'])
        with patch.object(team_orchestrator, 'mark_host_quota_exhausted') as mark:
            self._run_candidates([{'host': 'codex', 'model': 'gpt-6.1-sol',
                'model_provider': async_code_review.app_server_bridge.AIDEN_GW_PROVIDER}], [err])
            mark.assert_not_called()

    def test_cancel_async_review_discards_stale_alert_cleanly(self):
        entered = threading.Event()
        release = threading.Event()
        finished = threading.Event()

        def slow_runner(target, cwd, prompt, **kwargs):
            entered.set()
            release.wait(timeout=3.0)
            finished.set()
            return {
                'verdict': 'ALERT',
                'summary': '过期告警不应落库',
                'findings': [{
                    'severity': 'P0',
                    'file': 'a.py',
                    'title': 'stale',
                    'reason': 'stale finding',
                    'impact': 'none',
                    'fix_hint': 'ignore',
                }],
            }

        with patch.object(async_code_review.claude_launch, 'resolve_claude', return_value=None):
            job_id = async_code_review.schedule_async_code_review(
                self.board,
                self.root_sid,
                team_cfg=self.cfg,
                cwd='/home/user/repo',
                snapshot=self.snapshot,
                user_goal='测试取消',
                writer_models=[('gpt-6.2-sol', 'codex')],
                trigger_reason='large_file_count',
                turn_seq=100,
                runner=slow_runner,
            )
        self.assertIsNotNone(job_id)
        self.assertTrue(entered.wait(timeout=2.0))
        self.assertTrue(async_code_review.is_async_review_active(self.root_sid))
        from tatai.core.orchestration import runtime_bridge as bridge
        from tatai.core.orchestration.contracts import DeliveryState, RunRecord, RunStatus
        from tatai.core.orchestration.store import OrchestrationStore
        rid = self.root_sid + ':new-turn'
        with async_code_review._jobs_lock:
            self.assertEqual(async_code_review._active_jobs[self.root_sid]['turn_seq'], 100)
        with closing(OrchestrationStore(str(bridge._db_path(self.data_dir)))) as store:
            store.create_run(RunRecord(rid, self.root_sid, status=RunStatus.COMPLETED,
                delivery_state=DeliveryState.PREVIEW_PENDING_REVIEW,
                meta=dict(turn_seq=200, review_tier='async_gated_merge')))
        self.assertTrue(async_code_review.cancel_async_review(self.root_sid, reason='new_turn'))
        self.assertFalse(async_code_review.is_async_review_active(self.root_sid))
        release.set()
        self.assertTrue(finished.wait(timeout=2.0))
        time.sleep(0.05)

        state = teams.get_team_session(self.root_sid, data_dir=self.data_dir)['state']
        self.assertEqual(state['async_review_state']['turn_seq'], 100)
        with closing(OrchestrationStore(str(bridge._db_path(self.data_dir)))) as store:
            run = store.get_run(rid)
            self.assertEqual((run.status, run.delivery_state),
                             (RunStatus.COMPLETED, DeliveryState.PREVIEW_PENDING_REVIEW))
            self.assertNotIn('async_review_status', run.meta)
        self.assertEqual(state['async_review_state']['status'], 'cancelled')
        self.assertEqual(state['async_review_state']['cancel_reason'], 'new_turn')
        self.assertEqual(teams.list_ledger_entries(self.root_sid, data_dir=self.data_dir), [])
        self.assertEqual(self.board.bumps, 0)


class ReviewCausalMetadataAndAuthTests(unittest.TestCase):
    def setUp(self):
        team_policy.clear_host_auth_unavailable()
        self.addCleanup(team_policy.clear_host_auth_unavailable)

    def test_explicit_auth_errors_only_and_bounded_expiring_cooldown(self):
        for text in ('Not logged in · Please run /login', 'AUTHENTICATION_ERROR',
                     'not authenticated', 'Login Required', 'Invalid API Key'):
            self.assertTrue(team_policy.is_host_auth_unavailable_error(text))
        for text in ('timeout', 'rate limit', 'network unavailable', 'invalid request',
                     'authentication_errorish', None):
            self.assertFalse(team_policy.is_host_auth_unavailable_error(text))
        self.assertEqual(team_policy.mark_host_auth_unavailable(' Claude ', now=10,
                                                               cooldown_seconds=20), 30)
        self.assertTrue(team_policy.host_auth_unavailable('claude', now=29))
        self.assertFalse(team_policy.host_auth_unavailable('claude', now=30))
        self.assertFalse(team_policy.host_auth_unavailable('claude', now=0))
        self.assertEqual(team_policy.mark_host_auth_unavailable('claude', now=10,
                                                               cooldown_seconds=9999), 1810)
        team_policy.clear_host_auth_unavailable('CLAUDE')
        self.assertFalse(team_policy.host_auth_unavailable('claude', now=11))

    def test_unresolved_paths_and_checked_files_fallback(self):
        alert = {'findings': [
            {'severity': 'P0', 'file': './a.py'},
            {'severity': 'P1', 'file': 'dir\\b.py'},
            {'severity': 'P1', 'file': 'fixed.py', 'resolved': True},
            {'severity': 'P2', 'file': 'minor.py'},
            {'severity': 'P0', 'file': ' '}, None], 'checked_files': ['./legacy.py']}
        self.assertEqual(async_code_review.alert_unresolved_files(alert), {'a.py', 'dir/b.py'})
        self.assertEqual(async_code_review.alert_unresolved_files(
            {'findings': [{'severity': 'P1', 'file': '', 'resolved': False}],
             'checked_files': ['./legacy.py']}), {'legacy.py'})
        self.assertEqual(async_code_review.alert_unresolved_files({}), set())

    def test_real_git_dirty_unmerged_and_merged_paths_and_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertIsNone(async_code_review.active_unmerged_workspace_files(tmp))
            def git(*args):
                return subprocess.run(['git', '-C', tmp, *args], capture_output=True,
                                      text=True, check=True).stdout.strip()
            git('init', '-b', 'main')
            git('config', 'user.email', 'test@example.invalid')
            git('config', 'user.name', 'Test')
            (root / 'tracked.py').write_text('base')
            git('add', '.')
            git('commit', '-m', 'base')
            self.assertIsNone(async_code_review.active_unmerged_workspace_files(tmp))
            self.assertEqual(async_code_review.active_unmerged_workspace_files(
                tmp, include_unmerged_commits=False), set())
            git('checkout', '-b', 'slice')
            (root / 'branch.py').write_text('new')
            git('add', '.')
            git('commit', '-m', 'branch')
            (root / 'tracked.py').write_text('dirty')
            (root / 'untracked.py').write_text('new')
            (root / 'staged.py').write_text('staged')
            git('add', 'staged.py')
            expected = {'tracked.py', 'untracked.py', 'staged.py'}
            self.assertEqual(async_code_review.active_unmerged_workspace_files(
                tmp, base_ref='main'), expected | {'branch.py'})
            self.assertEqual(async_code_review.active_unmerged_workspace_files(
                tmp, include_unmerged_commits=False), expected)
            self.assertIsNone(async_code_review.active_unmerged_workspace_files(tmp, base_ref='missing'))
            git('add', '.')
            git('commit', '-m', 'finish')
            git('checkout', 'main')
            git('merge', '--ff-only', 'slice')
            git('checkout', 'slice')
            self.assertEqual(async_code_review.active_unmerged_workspace_files(tmp, base_ref='main'), set())
            git('update-ref', 'refs/remotes/test/main', git('rev-parse', 'main'))
            git('config', 'branch.slice.remote', '.')
            git('config', 'branch.slice.merge', 'refs/heads/main')
            self.assertEqual(async_code_review.active_unmerged_workspace_files(tmp), set())
            with patch.object(async_code_review, '_run_git', return_value=None):
                self.assertIsNone(async_code_review.active_unmerged_workspace_files(tmp))
            real_run = async_code_review._run_git
            def fail_diff(cwd, args):
                return None if args[0] == 'diff' else real_run(cwd, args)
            with patch.object(async_code_review, '_run_git', side_effect=fail_diff):
                self.assertIsNone(async_code_review.active_unmerged_workspace_files(tmp, base_ref='main'))
        self.assertIsNone(async_code_review.active_unmerged_workspace_files(''))
        self.assertIsNone(async_code_review.active_unmerged_workspace_files('/nonexistent-test-workspace'))


if __name__ == '__main__':
    unittest.main()
