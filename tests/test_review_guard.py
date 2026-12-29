"""Unit tests for tatai.core.review_guard."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

from tatai.core import review_guard


class EvaluateReviewToolCallTests(unittest.TestCase):
    def test_blocks_skill_manuals_and_host_global_configs_across_aliases(self):
        blocked_cases = [
            ('read_file', {'Path': '~/.agents/skills/my-skill/SKILL.md'}),
            ('view_file', {'AbsolutePath': '/Users/tester/.gemini/antigravity/builtin/skills/foo/SKILL.md'}),
            ('Read', {'file_path': '~/.gemini/config/plugins/marketplaces/plugin.json'}),
            ('list_dir', {'DirectoryPath': '~/.gemini/skills'}),
            ('find_by_name', {'SearchDirectory': '~/.claude/skills/helper'}),
            ('grep_search', {'SearchPath': '~/.claude/plugins/cache'}),
            ('view_file_outline', {'TargetFile': '~/.codex/skills/custom/guide.md'}),
            ('read_file', {'paths': ['src/app.py', 'docs/SKILL.md']}),
            ('read_file', {'files': [{'path': '~/.agents/skills/foo/bar.md'}]}),
            ('read_file', json.dumps({'path': '~/.agents/skills'})),
            ('read_file', {'cwd': '~/.agents', 'path': 'skills/demo/readme.md'}),
        ]
        for tool_name, tool_input in blocked_cases:
            with self.subTest(tool_name=tool_name, tool_input=tool_input):
                res = review_guard.evaluate_review_tool_call(tool_name, tool_input)
                self.assertFalse(res['allow'])
                self.assertEqual(res['code'], 'review_skill_manual_blocked')
                self.assertIn('封闭只读代码审查模式', res['reason'])

    def test_blocks_shell_commands_referencing_skill_or_host_config(self):
        blocked_cmds = [
            ('run_command', {'CommandLine': 'cat ~/.agents/skills/demo/SKILL.md'}),
            ('Bash', {'command': 'head -n 20 $HOME/.agents/skills/foo.md'}),
            ('run_command', {'commandLine': 'ls -la .gemini/antigravity/builtin/skills'}),
            ('Bash', {'cmd': 'grep -n foo ~/.claude/plugins/installed.json'}),
            ('send_command_input', {'command': 'cat ~/.codex/skills/rule.md'}),
            ('run_command', {'CommandLine': 'cat ./SKILL.md'}),
        ]
        for tool_name, tool_input in blocked_cmds:
            with self.subTest(tool_name=tool_name, tool_input=tool_input):
                res = review_guard.evaluate_review_tool_call(tool_name, tool_input)
                self.assertFalse(res['allow'])
                self.assertEqual(res['code'], 'review_skill_manual_blocked')

    def test_blocks_write_and_edit_tools_unconditionally(self):
        write_tools = [
            'write_file',
            'edit_file',
            'write_to_file',
            'replace_file_content',
            'multi_replace_file_content',
            'Write',
            'Edit',
            'MultiEdit',
            'NotebookEdit',
        ]
        for tool_name in write_tools:
            with self.subTest(tool_name=tool_name):
                res = review_guard.evaluate_review_tool_call(tool_name, {'Path': 'src/app.py'})
                self.assertFalse(res['allow'])
                self.assertEqual(res['code'], 'review_write_tool_blocked')
                self.assertIn('只读代码审查模式', res['reason'])

    def test_allows_normal_repo_reads_searches_git_tests_and_ask_question(self):
        allowed_cases = [
            ('read_file', {'Path': 'tatai/core/review_guard.py'}),
            ('Read', {'file_path': 'tatai/core/final_gate.py'}),
            ('grep_search', {'Query': 'SKILL.md', 'SearchPath': 'tatai/core'}),
            ('Grep', {'pattern': 'has_sensitive_changes', 'path': 'tatai/core'}),
            ('Glob', {'path': 'tests/', 'pattern': 'test_*.py'}),
            ('find_by_name', {'SearchDirectory': 'tatai'}),
            ('list_dir', {'DirectoryPath': 'tatai/core'}),
            ('run_command', {'CommandLine': 'git diff --unified=3 HEAD -- tatai/core/review_guard.py'}),
            ('Bash', {'command': 'git status --short && git show HEAD:tatai/core/final_gate.py'}),
            ('run_command', {'CommandLine': 'python3 -m unittest tests.test_review_guard'}),
            ('run_command', {'CommandLine': 'pytest tests/test_review_guard.py'}),
            ('Bash', {'command': 'node --test tests/sample.test.mjs'}),
            ('ask_question', {'question': '请确认接口契约是否需要兼容旧字段？'}),
        ]
        for tool_name, tool_input in allowed_cases:
            with self.subTest(tool_name=tool_name, tool_input=tool_input):
                res = review_guard.evaluate_review_tool_call(tool_name, tool_input, cwd='/repo')
                self.assertEqual(res, {'allow': True, 'reason': '', 'code': 'allow'})

    def test_fail_safe_on_malformed_or_empty_tool_input(self):
        for bad_input in (None, '', '{not valid json', 12345, ['list'], json.dumps(['a', 'b'])):
            res = review_guard.evaluate_review_tool_call('read_file', bad_input)
            self.assertEqual(res['allow'], True)
            self.assertEqual(res['code'], 'allow')

        res_write = review_guard.evaluate_review_tool_call('Write', '{not valid json')
        self.assertFalse(res_write['allow'])
        self.assertEqual(res_write['code'], 'review_write_tool_blocked')


class BuildFunctionContextDiffPacketTests(unittest.TestCase):
    def _init_git_repo(self, root: Path) -> str:
        env = dict(os.environ, GIT_OPTIONAL_LOCKS='0')
        subprocess.run(['git', 'init', str(root)], check=True, capture_output=True, text=True, env=env)
        subprocess.run(['git', '-C', str(root), 'config', 'user.email', 'test@example.com'], check=True, capture_output=True, env=env)
        subprocess.run(['git', '-C', str(root), 'config', 'user.name', 'Test User'], check=True, capture_output=True, env=env)
        return self._head_sha_or_empty(root)

    def _head_sha_or_empty(self, root: Path) -> str:
        proc = subprocess.run(['git', '-C', str(root), 'rev-parse', 'HEAD'], capture_output=True, text=True, check=False)
        return proc.stdout.strip() if proc.returncode == 0 else ''

    def _commit_all(self, root: Path, msg: str) -> str:
        subprocess.run(['git', '-C', str(root), 'add', '-A'], check=True, capture_output=True)
        subprocess.run(['git', '-C', str(root), 'commit', '-m', msg], check=True, capture_output=True)
        return self._head_sha_or_empty(root)

    def test_empty_inputs_return_empty_mode(self):
        text, meta = review_guard.build_function_context_diff_packet('', ['a.py'])
        self.assertEqual(text, '')
        self.assertEqual(meta, {'mode': 'empty', 'truncated': False, 'char_count': 0, 'file_count': 0})

        text2, meta2 = review_guard.build_function_context_diff_packet('/tmp', [])
        self.assertEqual(text2, '')
        self.assertEqual(meta2, {'mode': 'empty', 'truncated': False, 'char_count': 0, 'file_count': 0})

    def test_selects_function_context_when_within_budget_and_includes_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._init_git_repo(root)
            src = root / 'calc.py'
            lines = [
                'def compute_total(items):',
                '    # leading line 1',
                '    # leading line 2',
                '    # leading line 3',
                '    # leading line 4',
                '    # leading line 5',
                '    total = 0',
                '    for item in items:',
                '        total += item',
                '    # trailing line 1',
                '    # trailing line 2',
                '    # trailing line 3',
                '    # trailing line 4',
                '    # trailing line 5',
                '    return total',
                '',
            ]
            src.write_text('\n'.join(lines), encoding='utf-8')
            self._commit_all(root, 'initial')

            # Edit only the middle line; function_context should include signature & return.
            lines[8] = '        total += max(0, item)'
            src.write_text('\n'.join(lines), encoding='utf-8')

            evidence = 'unittest passed (42 tests)  ' + ('x' * 1000)
            packet, meta = review_guard.build_function_context_diff_packet(
                str(root),
                ['calc.py', 'calc.py (已删除/还原)'],
                max_chars=24000,
                objective_evidence=evidence,
            )
            self.assertEqual(meta['mode'], 'function_context')
            self.assertFalse(meta['truncated'])
            self.assertEqual(meta['file_count'], 1)
            self.assertEqual(meta['char_count'], len(packet))
            self.assertIn('def compute_total(items):', packet)
            self.assertIn('return total', packet)
            self.assertIn('前置客观验证回执', packet)
            # Objective evidence clipped to 900 chars.
            evidence_body = packet.split('前置客观验证回执（同轮已执行，可直接采信，勿重复跑全套常规回归）：\n', 1)[1].split('\n\n', 1)[0]
            self.assertEqual(len(evidence_body), 900)

    def test_degrades_from_function_context_to_unified_6_then_unified_3_with_marker(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._init_git_repo(root)
            src = root / 'big_fn.py'
            body = ['def giant_workflow(data):']
            for i in range(1, 18):
                body.append(f'    step_{i} = "{i}_" + ("a" * 30)')
            body.append('    target = data.get("x")')
            for i in range(18, 35):
                body.append(f'    tail_{i} = "{i}_" + ("b" * 30)')
            body.append('    return target')
            src.write_text('\n'.join(body) + '\n', encoding='utf-8')
            base_sha = self._commit_all(root, 'base')

            # Modify one line in the middle and commit so base_ref diff is also tested.
            body[18] = '    target = data.get("y", 0)'
            src.write_text('\n'.join(body) + '\n', encoding='utf-8')
            self._commit_all(root, 'edit target')

            full_pkt, full_meta = review_guard.build_function_context_diff_packet(
                str(root), ['big_fn.py'], max_chars=24000, base_ref=base_sha
            )
            self.assertEqual(full_meta['mode'], 'function_context')
            self.assertFalse(full_meta['truncated'])

            # Pick a cap smaller than function_context, larger than unified_6.
            u6_proc = subprocess.run(
                ['git', '-C', str(root), 'diff', '--unified=6', base_sha, '--', 'big_fn.py'],
                capture_output=True, text=True, check=True,
            )
            u3_proc = subprocess.run(
                ['git', '-C', str(root), 'diff', '--unified=3', base_sha, '--', 'big_fn.py'],
                capture_output=True, text=True, check=True,
            )
            self.assertLess(len(u6_proc.stdout), len(full_pkt))
            mid_cap = len(full_pkt) - 100
            self.assertGreater(mid_cap, len(u6_proc.stdout) + 250)

            u6_pkt, u6_meta = review_guard.build_function_context_diff_packet(
                str(root), ['big_fn.py'], max_chars=mid_cap, base_ref=base_sha
            )
            self.assertEqual(u6_meta['mode'], 'unified_6')
            self.assertFalse(u6_meta['truncated'])
            self.assertIn('git diff --unified=6', u6_pkt)

            # Force degradation to unified_3 and truncation marker.
            small_cap = min(len(u3_proc.stdout) + 50, len(u6_pkt) - 50)
            u3_pkt, u3_meta = review_guard.build_function_context_diff_packet(
                str(root), ['big_fn.py'], max_chars=small_cap, base_ref=base_sha
            )
            self.assertEqual(u3_meta['mode'], 'unified_3')
            self.assertTrue(u3_meta['truncated'])
            self.assertLessEqual(len(u3_pkt), small_cap)
            self.assertIn('diff 内容已截断', u3_pkt)

    def test_untracked_file_preview_and_non_git_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._init_git_repo(root)
            (root / 'tracked.py').write_text('x = 1\n', encoding='utf-8')
            self._commit_all(root, 'init')

            new_file = root / 'new_mod.py'
            new_file.write_text('def hello():\n    return "world"\n', encoding='utf-8')
            bin_file = root / 'blob.bin'
            bin_file.write_bytes(b'\x00\x01\x02\x03')

            pkt, meta = review_guard.build_function_context_diff_packet(
                str(root), ['new_mod.py', 'blob.bin', '/external/outside.py']
            )
            self.assertEqual(meta['mode'], 'function_context')
            self.assertFalse(meta['truncated'])
            self.assertIn('新建未跟踪文件预览', pkt)
            self.assertIn('+def hello():', pkt)
            self.assertIn('二进制新建文件，已省略内容', pkt)
            self.assertIn('外部路径变更', pkt)

        # Non-git directory fallback
        with tempfile.TemporaryDirectory() as plain_dir:
            fb_pkt, fb_meta = review_guard.build_function_context_diff_packet(
                plain_dir, ['a.py', 'b.py (已删除/还原)']
            )
            self.assertEqual(fb_meta['mode'], 'fallback')
            self.assertFalse(fb_meta['truncated'])
            self.assertEqual(fb_meta['file_count'], 2)
            self.assertIn('本单变更文件列表', fb_pkt)
            self.assertIn('- a.py', fb_pkt)
            self.assertIn('- b.py', fb_pkt)


class ClassifyReviewTierTests(unittest.TestCase):
    def test_security_sanitization_keywords_trigger_deep(self):
        for brief in (
            'Fix sanitization bug in input parser',
            '调整日志脱敏与 mask_canary 逻辑',
            'Handle PreToolUse hook_policy check',
        ):
            res = review_guard.classify_review_tier(['src/helper.py'], brief=brief, changed_lines=20)
            self.assertEqual(res['tier'], 'deep')
            self.assertIsNone(res['recommended_effort'])
            self.assertIn('deep_risk_keyword', res['reasons'])

        res_diff = review_guard.classify_review_tier(
            ['src/helper.py'],
            diff_text='+    desensitize_payload(raw)\n',
            changed_lines=10,
        )
        self.assertEqual(res_diff['tier'], 'deep')
        self.assertIsNone(res_diff['recommended_effort'])

    def test_high_risk_path_triggers_deep(self):
        res = review_guard.classify_review_tier(['tatai/core/auth_service.py'], changed_lines=12)
        self.assertEqual(res['tier'], 'deep')
        self.assertIsNone(res['recommended_effort'])

    def test_large_volume_triggers_deep(self):
        # 251 lines and 5-9 files stay standard/medium under the raised 10-file / 500-line threshold
        res_mid_lines = review_guard.classify_review_tier(['src/a.py'], changed_lines=251)
        self.assertEqual(res_mid_lines['tier'], 'standard')
        self.assertEqual(res_mid_lines['recommended_effort'], 'medium')
        self.assertFalse(res_mid_lines['all_low_risk_assets'])

        res_mid_files = review_guard.classify_review_tier(
            [f'src/f{i}.py' for i in range(9)],
            changed_lines=120,
        )
        self.assertEqual(res_mid_files['tier'], 'standard')
        self.assertEqual(res_mid_files['recommended_effort'], 'medium')
        self.assertFalse(res_mid_files['all_low_risk_assets'])

        res_lines = review_guard.classify_review_tier(['src/a.py'], changed_lines=501)
        self.assertEqual(res_lines['tier'], 'deep')
        self.assertIsNone(res_lines['recommended_effort'])
        self.assertIn('large_change_volume', res_lines['reasons'])
        self.assertFalse(res_lines['all_low_risk_assets'])

        res_files = review_guard.classify_review_tier(
            [f'src/f{i}.py' for i in range(10)],
            changed_lines=40,
        )
        self.assertEqual(res_files['tier'], 'deep')
        self.assertIsNone(res_files['recommended_effort'])
        self.assertIn('large_change_volume', res_files['reasons'])
        self.assertFalse(res_files['all_low_risk_assets'])

    def test_pure_tests_and_docs_trigger_light_with_medium_effort(self):
        res = review_guard.classify_review_tier(
            ['tests/test_alpha.py', 'docs/guide.md', 'styles/main.css', 'locales/zh.json'],
            changed_lines=200,
        )
        self.assertEqual(res['tier'], 'light')
        self.assertEqual(res['recommended_effort'], 'medium')
        self.assertIn('low_risk_assets', res['reasons'])
        self.assertTrue(res['all_low_risk_assets'])

    def test_round1_production_code_stays_standard_while_low_risk_assets_go_light(self):
        small_prod = review_guard.classify_review_tier(['src/a.py', 'src/b.py'], changed_lines=60, review_round=1)
        self.assertEqual(small_prod['tier'], 'standard')
        self.assertEqual(small_prod['recommended_effort'], 'medium')
        self.assertFalse(small_prod['all_low_risk_assets'])

        standard = review_guard.classify_review_tier(
            ['src/a.py', 'src/b.py', 'src/c.py', 'src/d.py', 'src/e.py', 'src/f.py'],
            changed_lines=320,
            review_round=1,
        )
        self.assertEqual(standard['tier'], 'standard')
        self.assertEqual(standard['recommended_effort'], 'medium')
        self.assertFalse(standard['all_low_risk_assets'])

        explicit_standard = review_guard.classify_review_tier(
            ['src/a.py', 'src/b.py'],
            changed_lines=60,
            review_round=1,
            explicit_effort='high',
        )
        self.assertEqual(explicit_standard['tier'], 'standard')
        self.assertIsNone(explicit_standard['recommended_effort'])

    def test_rereview_round_behavior(self):
        # Round >= 2 micro fix (<= 4 files, <= 80 lines, non-deep-risk) -> light/medium (not all_low_risk_assets)
        micro = review_guard.classify_review_tier(
            ['src/a.py', 'src/b.py'],
            changed_lines=60,
            review_round=2,
        )
        self.assertEqual(micro['tier'], 'light')
        self.assertEqual(micro['recommended_effort'], 'medium')
        self.assertIn('rereview_micro', micro['reasons'])
        self.assertFalse(micro['all_low_risk_assets'])

        # Round >= 2 with 0 newly changed files since snapshot (incremental_empty) -> light/medium
        empty_inc = review_guard.classify_review_tier(
            ['src/a.py', 'src/b.py'],
            file_count=0,
            changed_lines=0,
            review_round=2,
        )
        self.assertEqual(empty_inc['tier'], 'light')
        self.assertEqual(empty_inc['recommended_effort'], 'medium')
        self.assertIn('rereview_micro', empty_inc['reasons'])
        self.assertFalse(empty_inc['all_low_risk_assets'])

        # Round >= 2 major rework (> 80 lines) stays standard with medium effort
        major_rework = review_guard.classify_review_tier(
            ['src/a.py'],
            changed_lines=95,
            review_round=2,
        )
        self.assertEqual(major_rework['tier'], 'standard')
        self.assertEqual(major_rework['recommended_effort'], 'medium')
        self.assertFalse(major_rework['all_low_risk_assets'])

        # Round >= 2 touching sanitization security must stay deep!
        sec_r2 = review_guard.classify_review_tier(
            ['src/sanitizer.py'],
            brief='Fix sanitization edge case',
            changed_lines=15,
            review_round=2,
        )
        self.assertEqual(sec_r2['tier'], 'deep')
        self.assertIsNone(sec_r2['recommended_effort'])

        # Round >= 2 micro fix with 4 files (<= 4) and <= 80 lines -> light/medium
        micro_4 = review_guard.classify_review_tier(
            ['src/a.py', 'src/b.py', 'src/c.py', 'src/d.py'],
            changed_lines=48,
            review_round=2,
        )
        self.assertEqual(micro_4['tier'], 'light')
        self.assertEqual(micro_4['recommended_effort'], 'medium')
        self.assertIn('rereview_micro', micro_4['reasons'])

    def test_context_and_comment_lines_do_not_trigger_deep_while_changed_line_does(self):
        context_only_diff = (
            'diff --git a/src/handler.py b/src/handler.py\n'
            '--- a/src/handler.py\n'
            '+++ b/src/handler.py\n'
            '@@ -10,6 +10,7 @@ def auth_wrapper(req):\n'
            '     # sanitize_input() note in untouched comment\n'
            '     clean = sanitize_input(req)\n'
            '+    # TODO: check auth later\n'
            '+    result = format_output(clean)\n'
            '     return result\n'
        )
        res_ctx = review_guard.classify_review_tier(
            ['src/handler.py'],
            diff_text=context_only_diff,
            changed_lines=2,
        )
        self.assertEqual(res_ctx['tier'], 'standard')
        self.assertEqual(res_ctx['reasons'], ['standard_default'])

        added_sec_diff = (
            'diff --git a/src/handler.py b/src/handler.py\n'
            '--- a/src/handler.py\n'
            '+++ b/src/handler.py\n'
            '@@ -10,5 +10,6 @@ def run(req):\n'
            '     raw = req.body\n'
            '+    clean = sanitize_input(raw)\n'
            '     return clean\n'
        )
        res_added = review_guard.classify_review_tier(
            ['src/handler.py'],
            diff_text=added_sec_diff,
            changed_lines=1,
        )
        self.assertEqual(res_added['tier'], 'deep')
        self.assertIn('deep_risk_keyword', res_added['reasons'])

    def test_generic_words_stay_standard_while_real_risk_terms_trigger_deep(self):
        benign = review_guard.classify_review_tier(
            ['src/layout.py'],
            brief='更新 JSON schema 字段并优化并发分片和 scroll lock 逻辑，方便后续 deploy 验证',
            diff_text='+    schema_cfg = {"lock": False, "deploy_preview": True}\n',
            changed_lines=12,
        )
        self.assertEqual(benign['tier'], 'standard')
        self.assertEqual(benign['reasons'], ['standard_default'])

        for files, brief, diff in (
            (['src/db.py'], 'Apply db_schema_migration v2', ''),
            (['src/pool.py'], '', '+    # handle\n+    avoid_deadlock(workers)\n'),
            (['tatai/core/auth_service.py'], 'Small refactor', ''),
            (['.github/workflows/deploy.yml'], 'Update workflow trigger', ''),
        ):
            with self.subTest(files=files, brief=brief, diff=diff):
                res = review_guard.classify_review_tier(
                    files,
                    brief=brief,
                    diff_text=diff,
                    changed_lines=10,
                )
                self.assertEqual(res['tier'], 'deep')

    def test_low_risk_shard_ignores_brief_keywords_and_six_test_files(self):
        six_tests = [f'tests/test_part_{i}.py' for i in range(1, 7)] + ['docs/notes.md']
        res = review_guard.classify_review_tier(
            six_tests,
            brief='验证日志脱敏与 auth 边界场景的单元测试覆盖',
            diff_text='+    assert mask_canary("x") == "x"\n',
            changed_lines=320,
        )
        self.assertEqual(res['tier'], 'light')
        self.assertEqual(res['recommended_effort'], 'medium')
        self.assertEqual(res['reasons'], ['low_risk_assets'])

    def test_explicit_effort_never_overridden(self):
        res = review_guard.classify_review_tier(
            ['tests/test_alpha.py'],
            changed_lines=10,
            explicit_effort='high',
        )
        self.assertEqual(res['tier'], 'light')
        self.assertIsNone(res['recommended_effort'])


class WarmReviewCacheFreshTests(unittest.TestCase):
    def test_missing_or_non_positive_timestamp_is_fail_open(self):
        for ts in (None, 0, -5, 'invalid'):
            fresh, reason = review_guard.is_warm_review_cache_fresh(ts, now=1000.0)
            self.assertTrue(fresh)
            self.assertEqual(reason, 'unknown_timestamp')

    def test_normal_and_heavy_context_ttls(self):
        # Normal context (< 100k tokens): 600s TTL
        self.assertEqual(
            review_guard.is_warm_review_cache_fresh(1000.0, now=1599.0, context_tokens=50000),
            (True, 'fresh'),
        )
        self.assertEqual(
            review_guard.is_warm_review_cache_fresh(1000.0, now=1600.0, context_tokens=50000),
            (False, 'cache_expired'),
        )

        # Heavy context (>= 100k tokens): 420s TTL
        self.assertEqual(
            review_guard.is_warm_review_cache_fresh(1000.0, now=1419.0, context_tokens=100000),
            (True, 'fresh'),
        )
        self.assertEqual(
            review_guard.is_warm_review_cache_fresh(1000.0, now=1420.0, context_tokens=100000),
            (False, 'cache_expired'),
        )


def _init_temp_git_repo(root: Path) -> None:
    env = dict(os.environ, GIT_OPTIONAL_LOCKS='0')
    subprocess.run(['git', 'init', str(root)], check=True, capture_output=True, text=True, env=env)
    subprocess.run(['git', '-C', str(root), 'config', 'user.email', 'test@example.com'], check=True, capture_output=True, env=env)
    subprocess.run(['git', '-C', str(root), 'config', 'user.name', 'Test User'], check=True, capture_output=True, env=env)


def _commit_temp_git_repo(root: Path, msg: str) -> str:
    subprocess.run(['git', '-C', str(root), 'add', '-A'], check=True, capture_output=True)
    subprocess.run(['git', '-C', str(root), 'commit', '-m', msg], check=True, capture_output=True)
    proc = subprocess.run(['git', '-C', str(root), 'rev-parse', 'HEAD'], capture_output=True, text=True, check=True)
    return proc.stdout.strip()


def _write_large_function_file(path: Path, fn_name: str, line_count: int) -> list[str]:
    pad = 'x' * 75
    lines = [f'def {fn_name}(payload):']
    for i in range(1, line_count + 1):
        lines.append(f'    step_{i} = "{fn_name}_{i}_{pad}"')
    lines.append('    return payload')
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('\n'.join(lines) + '\n', encoding='utf-8')
    return lines


class EstimateFileDiffBytesTests(unittest.TestCase):
    def test_estimates_modified_committed_unmodified_and_untracked_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_temp_git_repo(root)
            mod_lines = _write_large_function_file(root / 'mod.py', 'process_mod', 30)
            (root / 'clean.py').write_text('def untouched():\n    return 1\n', encoding='utf-8')
            base_sha = _commit_temp_git_repo(root, 'base')

            # Edit middle line in mod.py and commit, then also add untracked small & large files.
            mod_lines[15] = '    step_15 = "updated_value"'
            (root / 'mod.py').write_text('\n'.join(mod_lines) + '\n', encoding='utf-8')
            _commit_temp_git_repo(root, 'update mod')

            (root / 'small_new.py').write_text('def small():\n    return 42\n', encoding='utf-8')
            large_lines = ['import json', 'from pathlib import Path', '', 'class HugeService:']
            for i in range(1, 220):
                if i % 40 == 1:
                    large_lines.append(f'    def handle_{i}(self, item):')
                large_lines.append(f'        val_{i} = "{i}_" + ("z" * 55)')
            (root / 'large_new.py').write_text('\n'.join(large_lines) + '\n', encoding='utf-8')

            estimates = review_guard.estimate_file_diff_bytes(
                str(root),
                ['mod.py', 'clean.py', 'small_new.py', 'large_new.py'],
                base_ref=base_sha,
            )

            exact_mod = subprocess.run(
                ['git', '-C', str(root), 'diff', '--function-context', base_sha, '--', 'mod.py'],
                capture_output=True, text=True, check=True,
            ).stdout
            self.assertEqual(estimates['mod.py'], len(exact_mod))
            self.assertEqual(estimates['clean.py'], 0)
            self.assertGreaterEqual(estimates['small_new.py'], len('def small():\n    return 42\n'))
            self.assertGreater(estimates['large_new.py'], 0)
            self.assertLessEqual(estimates['large_new.py'], 2400)

    def test_non_git_and_empty_inputs_fallback_safely(self):
        self.assertEqual(review_guard.estimate_file_diff_bytes('', ['a.py']), {})
        self.assertEqual(review_guard.estimate_file_diff_bytes('/nonexistent-path-xyz', ['a.py']), {})
        with tempfile.TemporaryDirectory() as plain_dir:
            (Path(plain_dir) / 'a.py').write_text('x = 1\n', encoding='utf-8')
            self.assertEqual(review_guard.estimate_file_diff_bytes(plain_dir, ['a.py']), {})


class PlanReviewShardsByDiffBudgetTests(unittest.TestCase):
    def test_micro_change_budget_boundary(self):
        paths = ['a.py', 'b.py', 'c.py', 'tests/test_a.py']
        for chars, lines, expected_count in ((36000, 800, 1), (36001, 800, 2),
                                             (36000, 801, 2)):
            with self.subTest(chars=chars, lines=lines):
                with patch.object(review_guard, 'estimate_file_diff_bytes',
                                  return_value={'a.py': chars}), patch.object(
                        review_guard, '_collect_numstat_line_counts', return_value={'a.py': lines}), patch.object(
                        review_guard, '_list_untracked_rel_paths', return_value=[]):
                    result = review_guard.plan_review_shards_by_diff_budget(
                        str(Path(__file__).resolve().parents[1]), paths,
                        max_packet_chars=24000, max_lines=800, separate_low_risk=True)
                self.assertEqual(len(result), expected_count)
                self.assertEqual(sorted(p for shard in result for p in shard), sorted(paths))

    def test_tiny_low_risk_group_does_not_get_its_own_cold_shard(self):
        paths = ['a.py', 'b.py', 'c.py', 'd.py', 'tests/test_a.py']
        with patch.object(review_guard, 'estimate_file_diff_bytes',
                          return_value={'a.py': 26000, 'tests/test_a.py': 100}), patch.object(
                review_guard, '_collect_numstat_line_counts', return_value={}), patch.object(
                review_guard, '_list_untracked_rel_paths', return_value=[]):
            result = review_guard.plan_review_shards_by_diff_budget(
                str(Path(__file__).resolve().parents[1]), paths,
                max_packet_chars=24000, separate_low_risk=True)
        self.assertEqual(sorted(p for shard in result for p in shard), sorted(paths))
        self.assertFalse(any(shard == ['tests/test_a.py'] for shard in result))

    def test_empty_single_and_small_change_do_not_shard(self):
        self.assertEqual(review_guard.plan_review_shards_by_diff_budget('/tmp', []), [])
        self.assertEqual(review_guard.plan_review_shards_by_diff_budget('/tmp', ['only.py']), [['only.py']])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_temp_git_repo(root)
            (root / 'a.py').write_text('def a():\n    return 1\n', encoding='utf-8')
            (root / 'b.py').write_text('def b():\n    return 2\n', encoding='utf-8')
            base_sha = _commit_temp_git_repo(root, 'base')
            (root / 'a.py').write_text('def a():\n    return 10\n', encoding='utf-8')
            (root / 'b.py').write_text('def b():\n    return 20\n', encoding='utf-8')

            shards = review_guard.plan_review_shards_by_diff_budget(
                str(root), ['a.py', 'b.py'], base_ref=base_sha, max_packet_chars=24000
            )
            self.assertEqual(shards, [['a.py', 'b.py']])

    def test_three_heavy_files_exceeding_budget_split_so_each_hits_function_context(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_temp_git_repo(root)
            names = ['alpha.py', 'beta.py', 'gamma.py']
            originals = {n: _write_large_function_file(root / n, n[:-3], 130) for n in names}
            base_sha = _commit_temp_git_repo(root, 'base')

            for n in names:
                lines = list(originals[n])
                lines[65] = f'    step_65 = "edited_{n}"'
                (root / n).write_text('\n'.join(lines) + '\n', encoding='utf-8')
            _commit_temp_git_repo(root, 'edit three heavy files')

            # Unsharded packet exceeds 24KB and degrades out of function_context.
            _, unsharded_meta = review_guard.build_function_context_diff_packet(
                str(root), names, max_chars=24000, base_ref=base_sha
            )
            self.assertNotEqual(unsharded_meta['mode'], 'function_context')

            shards = review_guard.plan_review_shards_by_diff_budget(
                str(root), names, base_ref=base_sha, max_packet_chars=24000, max_shards=3
            )
            self.assertGreaterEqual(len(shards), 2)
            self.assertLessEqual(len(shards), 3)
            self.assertEqual(sorted(p for shard in shards for p in shard), sorted(names))

            for shard in shards:
                _, shard_meta = review_guard.build_function_context_diff_packet(
                    str(root), shard, max_chars=24000, base_ref=base_sha
                )
                self.assertEqual(shard_meta['mode'], 'function_context')
                self.assertFalse(shard_meta['truncated'])

    def test_source_test_pairing_fits_under_budget_and_splits_when_oversized(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_temp_git_repo(root)
            # Two medium pairs (~7KB + ~5KB = ~12KB each <= 19.2KB budget, total ~24KB > 19.2KB).
            med_files = {
                'pkg/foo.py': 75,
                'tests/test_foo.py': 55,
                'pkg/bar.go': 75,
                'pkg/bar_test.go': 55,
            }
            originals = {p: _write_large_function_file(root / p, f'fn_{i}', n) for i, (p, n) in enumerate(med_files.items())}
            base_sha = _commit_temp_git_repo(root, 'base')
            for p, orig in originals.items():
                edited = list(orig)
                edited[25] = '    step_25 = "changed"'
                (root / p).write_text('\n'.join(edited) + '\n', encoding='utf-8')
            _commit_temp_git_repo(root, 'edit medium pairs')

            paired_shards = review_guard.plan_review_shards_by_diff_budget(
                str(root),
                ['pkg/foo.py', 'pkg/bar.go', 'tests/test_foo.py', 'pkg/bar_test.go'],
                base_ref=base_sha,
                max_packet_chars=24000,
                max_shards=3,
            )
            self.assertEqual(paired_shards, [['pkg/foo.py', 'pkg/bar.go',
                                              'tests/test_foo.py', 'pkg/bar_test.go']])

        # A pair exceeding the 1.5x micro-change allowance must still split.
        with tempfile.TemporaryDirectory() as tmp2:
            root2 = Path(tmp2)
            _init_temp_git_repo(root2)
            foo_lines = _write_large_function_file(root2 / 'foo.py', 'foo_big', 250)
            tfoo_lines = _write_large_function_file(root2 / 'tests/test_foo.py', 'test_foo_big', 220)
            base2 = _commit_temp_git_repo(root2, 'base')
            foo_lines[75] = '    step_75 = "changed"'
            tfoo_lines[60] = '    step_60 = "changed"'
            (root2 / 'foo.py').write_text('\n'.join(foo_lines) + '\n', encoding='utf-8')
            (root2 / 'tests/test_foo.py').write_text('\n'.join(tfoo_lines) + '\n', encoding='utf-8')

            split_shards = review_guard.plan_review_shards_by_diff_budget(
                str(root2), ['foo.py', 'tests/test_foo.py'], base_ref=base2, max_packet_chars=24000, max_shards=3
            )
            self.assertEqual(split_shards, [['foo.py'], ['tests/test_foo.py']])

    def test_respects_max_shards_cap(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_temp_git_repo(root)
            names = ['f1.py', 'f2.py', 'f3.py', 'f4.py']
            originals = {n: _write_large_function_file(root / n, n[:-3], 130) for n in names}
            base_sha = _commit_temp_git_repo(root, 'base')
            for n in names:
                lines = list(originals[n])
                lines[65] = '    step_65 = "edited"'
                (root / n).write_text('\n'.join(lines) + '\n', encoding='utf-8')

            shards = review_guard.plan_review_shards_by_diff_budget(
                str(root), names, base_ref=base_sha, max_packet_chars=24000, max_shards=2
            )
            self.assertEqual(len(shards), 2)
            self.assertEqual(sorted(p for s in shards for p in s), sorted(names))

    def test_separate_low_risk_splits_prod_and_test_doc_shards_into_disjoint_tiers(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_temp_git_repo(root)
            files = {
                'pkg/engine.py': 130,
                'pkg/router.py': 130,
                'tests/test_engine.py': 110,
                'docs/overview.md': 110,
            }
            originals = {
                p: _write_large_function_file(root / p, f'fn_{i}', n)
                for i, (p, n) in enumerate(files.items())
            }
            base_sha = _commit_temp_git_repo(root, 'base')
            for p, orig in originals.items():
                edited = list(orig)
                edited[25] = '    step_25 = "changed"'
                (root / p).write_text('\n'.join(edited) + '\n', encoding='utf-8')
            _commit_temp_git_repo(root, 'edit prod and tests')

            shards = review_guard.plan_review_shards_by_diff_budget(
                str(root),
                ['pkg/engine.py', 'tests/test_engine.py', 'pkg/router.py', 'docs/overview.md'],
                base_ref=base_sha,
                max_packet_chars=24000,
                max_shards=3,
                separate_low_risk=True,
            )
            self.assertLessEqual(len(shards), 3)
            self.assertGreaterEqual(len(shards), 2)
            self.assertEqual(
                sorted(p for s in shards for p in s),
                ['docs/overview.md', 'pkg/engine.py', 'pkg/router.py', 'tests/test_engine.py'],
            )
            low_shards = [s for s in shards if all(review_guard._default_is_low_risk_path(p) for p in s)]
            prod_shards = [s for s in shards if all(not review_guard._default_is_low_risk_path(p) for p in s)]
            self.assertEqual(len(low_shards) + len(prod_shards), len(shards))
            self.assertGreaterEqual(len(low_shards), 1)
            self.assertGreaterEqual(len(prod_shards), 1)
            for ls in low_shards:
                self.assertEqual(review_guard.classify_review_tier(ls, changed_lines=80)['tier'], 'light')
            for ps in prod_shards:
                self.assertIn(review_guard.classify_review_tier(ps, changed_lines=80)['tier'], {'standard', 'deep'})

    def test_separate_low_risk_merges_into_single_shard_when_fitting_default_budget(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_temp_git_repo(root)
            # ~21KB total: >50% of 32KB target_budget, <=12 files, <=800 lines, <=32KB -> 1 merged shard!
            files = {
                'pkg/engine.py': 70,
                'pkg/router.py': 70,
                'tests/test_engine.py': 50,
                'docs/overview.md': 50,
            }
            originals = {
                p: _write_large_function_file(root / p, f'fn_{i}', n)
                for i, (p, n) in enumerate(files.items())
            }
            base_sha = _commit_temp_git_repo(root, 'base')
            for p, orig in originals.items():
                edited = list(orig)
                edited[25] = '    step_25 = "changed"'
                (root / p).write_text('\n'.join(edited) + '\n', encoding='utf-8')
            _commit_temp_git_repo(root, 'edit prod and tests')

            all_paths = ['pkg/engine.py', 'tests/test_engine.py', 'pkg/router.py', 'docs/overview.md']
            shards = review_guard.plan_review_shards_by_diff_budget(
                str(root),
                all_paths,
                base_ref=base_sha,
                separate_low_risk=True,
            )
            self.assertEqual(shards, [all_paths])


class SnapshotTreeAndIncrementalDiffTests(unittest.TestCase):
    def test_snapshot_tree_non_mutating_and_incremental_diff_for_tracked_and_untracked(self):
        self.assertEqual(review_guard.capture_worktree_snapshot_tree(''), '')
        with tempfile.TemporaryDirectory() as plain_dir:
            self.assertEqual(review_guard.capture_worktree_snapshot_tree(plain_dir), '')

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_temp_git_repo(root)
            tracked = root / 'app.py'
            tracked.write_text('def calc(x):\n    y = x + 1\n    return y\n', encoding='utf-8')
            _commit_temp_git_repo(root, 'base')

            # Round 1 uncommitted changes: edit tracked file + create untracked file
            tracked.write_text('def calc(x):\n    y = x + 100\n    return y\n', encoding='utf-8')
            untracked = root / 'helper.py'
            untracked.write_text('def helper_v1():\n    return "round1_marker"\n', encoding='utf-8')

            index_file = root / '.git' / 'index'
            index_bytes_before = index_file.read_bytes()
            status_before = subprocess.run(
                ['git', '-C', str(root), 'status', '--porcelain'],
                capture_output=True, text=True, check=True,
            ).stdout

            snap1 = review_guard.capture_worktree_snapshot_tree(str(root), ['app.py', 'helper.py'])
            self.assertRegex(snap1, r'^[0-9a-f]{40}$')

            # Verify real index, working tree status, and stash list were untouched
            self.assertEqual(index_file.read_bytes(), index_bytes_before)
            status_after = subprocess.run(
                ['git', '-C', str(root), 'status', '--porcelain'],
                capture_output=True, text=True, check=True,
            ).stdout
            self.assertEqual(status_after, status_before)
            stash_out = subprocess.run(
                ['git', '-C', str(root), 'stash', 'list'],
                capture_output=True, text=True, check=True,
            ).stdout
            self.assertEqual(stash_out.strip(), '')

            # 0 changes since snap1 -> incremental_empty
            empty_pkt, empty_meta = review_guard.build_function_context_diff_packet(
                str(root),
                ['app.py', 'helper.py'],
                base_ref=snap1,
                is_incremental_snapshot=True,
            )
            self.assertEqual(empty_meta['mode'], 'incremental_empty')
            self.assertFalse(empty_meta['truncated'])
            self.assertEqual(empty_pkt, '本片文件在上一轮审查快照之后无新增代码改动（增量 diff 为空）。')

            # Round 2 small edits to both tracked and untracked uncommitted files
            tracked.write_text('def calc(x):\n    y = x + 100\n    return y + 1\n', encoding='utf-8')
            untracked.write_text('def helper_v1():\n    return "round2_marker"\n', encoding='utf-8')

            inc_pkt, inc_meta = review_guard.build_function_context_diff_packet(
                str(root),
                ['app.py', 'helper.py'],
                base_ref=snap1,
                is_incremental_snapshot=True,
            )
            self.assertEqual(inc_meta['mode'], 'function_context')
            self.assertFalse(inc_meta['truncated'])
            # Must contain only Round 2 deltas, NOT Round 1 initial baseline (+1 -> +100) or full untracked dump
            self.assertIn('-    return y', inc_pkt)
            self.assertIn('+    return y + 1', inc_pkt)
            self.assertNotIn('-    y = x + 1', inc_pkt)
            self.assertIn('-    return "round1_marker"', inc_pkt)
            self.assertIn('+    return "round2_marker"', inc_pkt)
            self.assertNotIn('新建未跟踪文件预览', inc_pkt)


class UntrackedStructuralSkeletonTests(unittest.TestCase):
    def test_large_new_python_and_go_files_emit_structural_skeleton_while_small_stays_full(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_temp_git_repo(root)
            (root / 'tracked.py').write_text('x = 1\n', encoding='utf-8')
            _commit_temp_git_repo(root, 'init')

            # Small untracked file (<= 4000 chars) keeps full preview.
            (root / 'tiny.py').write_text('def tiny():\n    return "ok"\n', encoding='utf-8')

            # Large untracked Python file (> 4000 chars, ~400 lines).
            py_lines = ['import os', 'from typing import Any', '', 'class BigEngine:']
            for i in range(1, 395):
                if i % 90 == 1:
                    py_lines.append(f'    async def run_stage_{i}(self, ctx: Any) -> dict:')
                py_lines.append(f'        payload_{i} = "py_{i}_" + ("a" * 35)')
            py_lines.append('def standalone_helper(flag: bool) -> int:')
            py_lines.append('    return 1 if flag else 0')
            (root / 'big_engine.py').write_text('\n'.join(py_lines) + '\n', encoding='utf-8')

            # Large untracked Go file (> 4000 chars).
            go_lines = [
                'package worker',
                '',
                'import (',
                '    "context"',
                '    "fmt"',
                ')',
                '',
                'type PoolConfig struct {',
                '    Concurrency int',
                '}',
                'type Executor interface {',
                '    Run(ctx context.Context) error',
                '}',
                'func NewPool(cfg PoolConfig) *PoolConfig {',
            ]
            for i in range(1, 220):
                if i == 110:
                    go_lines.append('}')
                    go_lines.append('func (p *PoolConfig) Execute(ctx context.Context) error {')
                go_lines.append(f'    _ = fmt.Sprintf("step_%d_%s", {i}, "{"g" * 35}")')
            go_lines.append('    return nil')
            go_lines.append('}')
            (root / 'pkg').mkdir()
            (root / 'pkg' / 'worker.go').write_text('\n'.join(go_lines) + '\n', encoding='utf-8')

            section = review_guard._collect_untracked_section(
                str(root), ['tiny.py', 'big_engine.py', 'pkg/worker.go']
            )
            self.assertIn('+def tiny():', section)
            self.assertIn('新建大文件结构骨架预览', section)
            self.assertIn('import os', section)
            self.assertIn('class BigEngine:', section)
            self.assertIn('async def run_stage_1(self, ctx: Any) -> dict:', section)
            self.assertIn('def standalone_helper(flag: bool) -> int:', section)
            self.assertIn('package worker', section)
            self.assertIn('type PoolConfig struct {', section)
            self.assertIn('type Executor interface {', section)
            self.assertIn('func NewPool(cfg PoolConfig) *PoolConfig {', section)
            self.assertIn('func (p *PoolConfig) Execute(ctx context.Context) error {', section)

            # Individual skeleton blocks are cleanly capped at <= 2400 chars.
            py_block, _ = review_guard._render_untracked_file_block(str(root), 'big_engine.py')
            go_block, _ = review_guard._render_untracked_file_block(str(root), 'pkg/worker.go')
            self.assertLessEqual(len(py_block), 2400)
            self.assertLessEqual(len(go_block), 2400)

            pkt, meta = review_guard.build_function_context_diff_packet(
                str(root), ['tiny.py', 'big_engine.py', 'pkg/worker.go'], max_chars=24000
            )
            self.assertEqual(meta['mode'], 'function_context')
            self.assertFalse(meta['truncated'])
            self.assertIn('新建大文件结构骨架预览', pkt)


if __name__ == '__main__':
    unittest.main()
