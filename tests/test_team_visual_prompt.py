import unittest
from unittest.mock import patch

from tatai.core import prompts, teams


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
        svg_preference = '优先用结构化 `svg`，需要交互时用 `html-visual`。'
        cases = [
            ('codex', 'gemini-4-neon-high', '优先用 `html-visual`。'),
            ('antigravity', '', '优先用 `html-visual`。'),
            ('antigravity', 'anthropic/claude-opus-4', '优先用 `html-visual` 或精排 `svg`。'),
            ('claude', '', '优先用 `html-visual` 或精排 `svg`。'),
            ('antigravity', 'gpt-6.2-sol', svg_preference),
            ('claude', 'openai/o3-mini', svg_preference),
            ('antigravity', 'codex', svg_preference),
            ('codex', '', svg_preference),
        ]
        for host, model, preference in cases:
            with self.subTest(host=host, model=model):
                prompt = self._worker_prompt(host, model)
                guidance = next(line for line in prompt.splitlines() if line.startswith('图示能更直观'))
                self.assertEqual(guidance, prompts.visual_guidance_text(host, model))
                self.assertTrue(guidance.startswith(
                    '图示能更直观表达分支、状态或结构关系时，积极用 `html-visual` / `svg` 围栏；'
                    '简单文字或列表能说清时不必强画。' + preference
                ))
                self.assertIn('除非用户本轮明确要求 Mermaid，否则禁止输出 `mermaid` / `mmd` 代码块。', guidance)
                for phrase in ('极简直线流程', '可用标签页', '点击展开详情', '图例高亮'):
                    self.assertNotIn(phrase, guidance)
                self.assertIn('单文件100%自包含，禁外部CDN、远程字体、外链图片', guidance)
                self.assertIn('100vh、min-height: 100vh', guidance)
                self.assertLess(len(guidance), 200)

    def test_read_only_work_has_conditional_guidance_and_preserves_receipt_rules(self):
        for role, action in [('researcher', 'research'), ('reviewer', 'review')]:
            with self.subTest(action=action):
                prompt = self._worker_prompt(
                    'antigravity', '', role_id=role, instruction='核对改动', action_mode=action,
                )
                guidance = next(line for line in prompt.splitlines() if line.startswith('图示能更直观'))
                self.assertIn('简单文字或列表能说清时不必强画。', guidance)
                self.assertLess(len(guidance), 200)
                self.assertIn('回执纪律（铁证即止 + 精简回传）', prompt)


class MermaidGuardParsingTests(unittest.TestCase):
    def test_mermaid_fence_parses_top_level_markers_and_language_tokens(self):
        for text in (
            '```mermaid\nflowchart TD\n```',
            '说明\r\n   ~~~~ MMD title="流程"\r\ngraph TD\r\n~~~~~\t',
            '````MeRmAiD example\n```\ngraph TD',
            '~~~markdown\n```mermaid\ngraph TD\n```\n~~~\n```mmd\ngraph TD\n```',
        ):
            with self.subTest(text=text):
                self.assertTrue(teams.contains_mermaid_fence(text))

    def test_examples_and_inline_code_are_not_mermaid_fences(self):
        for text in (
            None, '请说明 `mermaid` 语法', '前缀 ```mermaid\n',
            '    ```mermaid\n    graph TD\n    ```',
            '````markdown\n```mermaid\ngraph TD\n```\n````',
            '~~~text\n```mermaid\ngraph TD\n```',
            '````text\n````~~~\n```mermaid\ngraph TD\n```',
            '```mermaid `invalid`\ngraph TD\n```',
            '```mermaid-js\ngraph TD\n```', '~~~mermaid:example\ngraph TD\n~~~',
        ):
            with self.subTest(text=text):
                self.assertFalse(teams.contains_mermaid_fence(text))

    def test_requires_an_affirmative_mermaid_request(self):
        for text in (
            '用 mermaid 画', '请输出 Mermaid 流程图', '直接给我一张 `mmd` 图',
            '请画一个简单的 Mermaid 图', '流程图用Mermaid',
            'draw a mermaid diagram', 'Generate the flowchart in Mermaid.', "I'd like a Mermaid diagram.",
            '不要写说明，图用 Mermaid', 'No explanation, use `mermaid`.',
        ):
            with self.subTest(text=text):
                self.assertTrue(teams.user_explicitly_requested_mermaid(text))
        for text in (
            'mermaid', '解释 Mermaid 与 SVG 的区别', 'why is Mermaid showing again?',
            '```text\nuse mermaid\n```', '> 用 Mermaid 画\n这是什么规则？',
            '把 Mermaid 改成 SVG', '把 `mermaid` 图改为 `html-visual`',
            'replace Mermaid with SVG', 'switch from Mermaid to HTML',
            '不要画 mermaid', '禁止使用 Mermaid', '别用 mermaid', '不用 mermaid',
            '去掉 mermaid', '取消 mermaid', '避免 mermaid', '不需要用 Mermaid', '不想用 Mermaid',
            'no mermaid', "don't draw a mermaid diagram", 'do not use mermaid',
            'never use mermaid', 'draw without mermaid', 'avoid mermaid', 'forbid mermaid', 'disable mermaid',
        ):
            with self.subTest(text=text):
                self.assertFalse(teams.user_explicitly_requested_mermaid(text))
        self.assertFalse(teams.user_explicitly_requested_mermaid('用 Mermaid 画', '本轮请不要用 Mermaid'))

    def test_direct_negation_is_not_an_affirmative_request(self):
        for text in (
            '不能用 mermaid', '不能输出 mermaid', '不再用 mermaid', '不使用 mermaid', '不采用 mermaid',
            '不输出 mermaid', '不生成 mermaid', '不画 mermaid', '不绘制 mermaid', '不提供 mermaid', '不制作 mermaid',
            'cannot use mermaid', "can't use mermaid", 'couldn’t use mermaid', "won't draw mermaid",
            'wouldn’t render mermaid', "shouldn't output mermaid", 'mustn’t produce mermaid',
            "doesn't use mermaid", 'didn’t generate mermaid',
        ):
            with self.subTest(text=text):
                self.assertFalse(teams.user_explicitly_requested_mermaid(text))
                self.assertFalse(teams.user_explicitly_requested_mermaid('请用 Mermaid 画流程图', text))

    def test_replacing_a_mermaid_diagram_overrides_an_earlier_request(self):
        for earlier, followup in (
            ('请用 mermaid 画流程图', '把 mermaid 流程图改成 svg'),
            ('请输出 Mermaid 流程图', '把 `mermaid` 代码块换成 `html-visual`'),
            ('请用 mermaid 画流程图', '把Mermaid流程图改成SVG图'),
            ('draw a mermaid diagram', 'replace the mermaid diagram with svg'),
            ('draw a mermaid diagram', 'convert mermaid flowchart to html-visual'),
            ('draw a mermaid diagram', 'change this Mermaid code block into HTML'),
        ):
            with self.subTest(followup=followup):
                self.assertTrue(teams.user_explicitly_requested_mermaid(earlier))
                self.assertFalse(teams.user_explicitly_requested_mermaid(earlier, followup))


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
