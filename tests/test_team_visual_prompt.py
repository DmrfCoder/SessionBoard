import unittest
from unittest.mock import patch

from tatai.core import teams


class TeamVisualPromptTests(unittest.TestCase):
    def _worker_prompt(self, host, model, role_id='coder', instruction='解释模块依赖', **options):
        config = teams.daily_dev_preset()
        role = next(role for role in config['roles'] if role['id'] == role_id)
        role.update(host=host, model=model)
        with patch.object(teams, 'list_ledger_entries', return_value=[]):
            prompt, _ = teams.build_worker_prompt_with_delta(
                'visual-prompt', config, role, instruction, **options,
            )
        self.assertEqual(teams.strip_team_envelopes(prompt), instruction)
        return prompt

    def test_model_family_wins_over_host_with_host_defaults(self):
        cases = [
            ('codex', 'gemini-4-neon-high', '优先用 `html-visual`，可用标签页、点击展开详情或图例高亮'),
            ('antigravity', '', '优先用 `html-visual`，可用标签页'),
            ('antigravity', 'anthropic/claude-opus-4', '优先用 `html-visual` 交互图或精排 `svg`'),
            ('claude', '', '优先用 `html-visual` 交互图或精排 `svg`'),
            ('antigravity', 'gpt-6.2-sol', '优先用结构化 `svg`，需要交互时用 `html-visual`'),
            ('claude', 'openai/o3-mini', '优先用结构化 `svg`'),
            ('antigravity', 'codex', '优先用结构化 `svg`'),
            ('codex', '', '优先用结构化 `svg`'),
        ]
        for host, model, preference in cases:
            with self.subTest(host=host, model=model):
                prompt = self._worker_prompt(host, model)
                self.assertIn(preference, prompt)
                self.assertIn('Tower 支持 `html-visual` 交互图和 `svg` 矢量图围栏', prompt)
                self.assertIn('仅在用户明确要求或极简直线流程（≤10 节点）时使用 `mermaid`', prompt)
                self.assertIn('单文件 100% 自包含，禁用外部 CDN、远程字体、外链图片', prompt)
                self.assertIn('`100vh`（含 `min-height: 100vh`）', prompt)

    def test_read_only_work_has_conditional_guidance_and_preserves_receipt_rules(self):
        for role, action in [('researcher', 'research'), ('reviewer', 'review')]:
            with self.subTest(action=action):
                prompt = self._worker_prompt(
                    'antigravity', '', role_id=role, instruction='核对改动', action_mode=action,
                )
                guidance = next(line for line in prompt.splitlines() if line.startswith('需要图解时'))
                self.assertLess(len(guidance), 200)
                self.assertIn('回执纪律（铁证即止 + 精简回传）', prompt)


class TeamVisualDeltaTests(unittest.TestCase):
    def _delta(self, text):
        return teams._summarize_delta_entries([
            {'seq': 4, 'entry_kind': 'role_reply', 'role_id': 'coder', 'text': text},
        ])

    def test_compacts_three_visual_fences_before_applying_reply_limit(self):
        markup = '图表源码' * 1500
        reply = (
            f'分析起点\n\n````html-visual\n<section>{markup}</section>\n```\n````\n\n'
            f'中段分析\n\n~~~ SVG\n<svg><rect width="10" height="10"/><desc>{markup}</desc></svg>\n~~~~\n\n'
            f'继续分析\n\n```HTML example\n<!DOCTYPE HTML><html><style>{markup}</style></html>\n```\n\n'
            '最终结论'
        )
        delta = self._delta(reply)
        self.assertIn(
            '分析起点\n\n（交互式 HTML 图表，源码已省略）\n\n'
            '中段分析\n\n（SVG 矢量图，源码已省略）\n\n'
            '继续分析\n\n（交互式 HTML 图表，源码已省略）\n\n最终结论',
            delta,
        )
        self.assertNotIn(markup, delta)

    def test_preserves_long_ordinary_html_fences_and_surrounding_text(self):
        snippet = '\n'.join('<div style="color:red">示例内容</div>' for _ in range(200))
        comments = '<html><!--\n' + '<style>示例样式</style>\n' * 200 + '--><p>正文</p></html>'
        body = f'原因分析\n\n```html\n{snippet}\n```\n\n另一个示例\n\n~~~html\n{comments}\n~~~\n\n复核结论'
        self.assertTrue(self._delta(body).endswith(body))

    def test_detects_only_real_visual_elements_and_attributes(self):
        for marker in (
            '<style>p { color: red }</style>',
            '<SVG viewBox="0 0 1 1"/>',
            '<canvas width="10"></canvas>',
            '<script>render()</script>',
            '<p data-label="a > b" STYLE \n = color:red>内容</p>',
        ):
            with self.subTest(marker=marker):
                self.assertIn(
                    '交互式 HTML 图表，源码已省略',
                    self._delta(f'```html\r\n  \ufeff<HTML lang="zh">{marker}</HTML>\r\n```'),
                )

        for markup in (
            '<html lang="zh"><p>文字 style=red 和 &lt;svg&gt;</p></html>',
            '<html><p data-example="> <style> style=red" data-style="color:red">内容</p></html>',
            '<!doctype html><html><title>样例 <style></title><textarea><svg/></textarea></html>',
            '<html><stylesheet>假标签</stylesheet><p mystyle="color:red">内容</p></html>',
            '<html><p =style="color:red">内容</p></html>',
            '<html><style data-example=">',
            '<htmlish><canvas></canvas></htmlish>',
        ):
            with self.subTest(markup=markup):
                fence = f'```html\n{markup}\n```'
                self.assertTrue(self._delta(fence).endswith(fence))

    def test_does_not_compact_fence_examples_inside_other_code_blocks(self):
        body = '使用说明\n\n````markdown\n```html-visual\n<section>示例</section>\n```\n````\n\n结论'
        self.assertTrue(self._delta(body).endswith(body))

    def test_preserves_empty_explicit_visual_fences(self):
        for language in ('html-visual', 'svg'):
            with self.subTest(language=language):
                body = f'```{language}\n \n```'
                self.assertTrue(self._delta(body).endswith(body))
