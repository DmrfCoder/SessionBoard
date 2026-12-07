"""Unit tests for tatai.core.review_guard."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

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
        res_lines = review_guard.classify_review_tier(['src/a.py'], changed_lines=251)
        self.assertEqual(res_lines['tier'], 'deep')
        self.assertIn('large_change_volume', res_lines['reasons'])

        res_files = review_guard.classify_review_tier(
            ['src/a.py', 'src/b.py', 'src/c.py', 'src/d.py', 'src/e.py'],
            changed_lines=40,
        )
        self.assertEqual(res_files['tier'], 'deep')
        self.assertIn('large_change_volume', res_files['reasons'])

    def test_pure_tests_and_docs_trigger_light_with_medium_effort(self):
        res = review_guard.classify_review_tier(
            ['tests/test_alpha.py', 'docs/guide.md', 'styles/main.css', 'locales/zh.json'],
            changed_lines=200,
        )
        self.assertEqual(res['tier'], 'light')
        self.assertEqual(res['recommended_effort'], 'medium')
        self.assertIn('low_risk_assets', res['reasons'])

    def test_round1_production_code_stays_standard_while_low_risk_assets_go_light(self):
        small_prod = review_guard.classify_review_tier(['src/a.py', 'src/b.py'], changed_lines=60, review_round=1)
        self.assertEqual(small_prod['tier'], 'standard')
        self.assertIsNone(small_prod['recommended_effort'])

        standard = review_guard.classify_review_tier(
            ['src/a.py', 'src/b.py', 'src/c.py', 'src/d.py'],
            changed_lines=180,
            review_round=1,
        )
        self.assertEqual(standard['tier'], 'standard')
        self.assertIsNone(standard['recommended_effort'])

    def test_rereview_round_behavior(self):
        # Round >= 2 micro fix (<= 3 files, <= 80 lines, non-deep-risk) -> light/medium
        micro = review_guard.classify_review_tier(
            ['src/a.py', 'src/b.py'],
            changed_lines=60,
            review_round=2,
        )
        self.assertEqual(micro['tier'], 'light')
        self.assertEqual(micro['recommended_effort'], 'medium')
        self.assertIn('rereview_micro', micro['reasons'])

        # Round >= 2 major rework (> 80 lines) stays standard (high rigor)
        major_rework = review_guard.classify_review_tier(
            ['src/a.py'],
            changed_lines=95,
            review_round=2,
        )
        self.assertEqual(major_rework['tier'], 'standard')
        self.assertIsNone(major_rework['recommended_effort'])

        # Round >= 2 touching sanitization security must stay deep!
        sec_r2 = review_guard.classify_review_tier(
            ['src/sanitizer.py'],
            brief='Fix sanitization edge case',
            changed_lines=15,
            review_round=2,
        )
        self.assertEqual(sec_r2['tier'], 'deep')
        self.assertIsNone(sec_r2['recommended_effort'])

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


if __name__ == '__main__':
    unittest.main()
