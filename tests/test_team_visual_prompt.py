from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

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

    def test_all_hosts_and_models_share_the_visual_contract(self):
        guidance = prompts.visual_guidance_text()
        for required in (
            '图示用于讲清原理、架构、流转、分支或回环机制',
            '纯线性步骤或要点清单直接用文字列表/表格',
            '严禁用纵向 HTML 文字卡片夹字符箭头（↓/→）充当图示',
            '静态机制图一律优先原生 `svg`',
            '二维空间布局、顶部线型/色系图例、真实折线箭头与分支短标签',
            '单节点精炼留白，写明固定整数 `viewBox` 与浅色画布',
            '用原生 `<text>`/`<tspan>` 排版并禁 `<foreignObject>`',
            '需动画演示步骤流转或交互探索（播放/分步/点击高亮/滑块）时用 `html-visual`',
            '核心原理画布仍用内嵌 `<svg>` 驱动动效',
            '除非用户本轮明确要求 Mermaid，否则禁止输出 `mermaid` / `mmd` 代码块。',
            '单文件100%自包含，禁外部CDN、远程字体、外链图片、100vh、min-height: 100vh。',
        ):
            self.assertIn(required, guidance)
        self.assertLess(len(guidance), 400)
        for host in ('codex', 'claude', 'antigravity', 'trae'):
            for model in ('', 'gpt-6.2-sol', 'anthropic/claude-opus-4', 'gemini-4-neon-high'):
                with self.subTest(host=host, model=model):
                    self.assertEqual(prompts.visual_guidance_text(host, model), guidance)
                    self.assertIn(guidance, self._worker_prompt(host, model).splitlines())

    def test_read_only_work_has_conditional_guidance_and_preserves_receipt_rules(self):
        for role, action in [('researcher', 'research'), ('reviewer', 'review')]:
            with self.subTest(action=action):
                prompt = self._worker_prompt(
                    'antigravity', '', role_id=role, instruction='核对改动', action_mode=action,
                )
                self.assertIn(prompts.visual_guidance_text(), prompt.splitlines())
                self.assertIn('回执纪律（铁证即止 + 精简回传）', prompt)

    def _compact_state(self, **changes):
        return dict(enabled=True, blackboard_text='', blackboard_version=0,
                    rules_version=teams.COMPACT_PROMPT_RULES_VERSION,
                    visual_rules_version=teams.COMPACT_VISUAL_RULES_VERSION, **changes)

    def _compact_prompt(self, state, *, pipeline=False, **options):
        config = teams.daily_dev_preset()
        if pipeline:
            config['mode'] = 'pipeline'
        role = next(r for r in config['roles'] if r['id'] == 'coder')
        with patch.object(teams, 'list_ledger_entries', return_value=[]):
            return teams.build_worker_prompt_with_delta(
                'visual-prompt', config, role, 'task', lifecycle_state=state, **options)[0]

    def test_compact_contract_is_shared_bounded_and_has_no_legacy_tags(self):
        guidance = prompts.compact_visual_guidance_text()
        self.assertLessEqual(len(guidance), 155)
        for token in ('`svg`', '`html-visual`', '`mermaid`', '`viewBox`', '<text>', '<tspan>',
                      '<foreignObject>', '<svg>', '二维', '图例', '真箭头', '浅底',
                      '代码块', '自包含', 'CDN', '远程字体', '外链图', '100vh', '禁卡片配字符箭头'):
            self.assertIn(token, guidance)
        self.assertNotIn('<tower-', guidance + teams._COMPACT_SCHEDULE_WATCH_RULE)
        for host in ('codex', 'claude', 'antigravity'):
            self.assertEqual(prompts.compact_visual_guidance_text(host, 'any-model'), guidance)
        config = teams.tiered_dev_preset()
        role = next(r for r in config['roles'] if r['id'] == '3-1')
        with patch.object(teams, 'list_ledger_entries', return_value=[]):
            prompt, _ = teams.build_worker_prompt_with_delta(
                'visual-prompt', config, role, 'task', is_coordinator=True, allow_delegation=True)
        self.assertEqual(prompt.count(guidance), 1)

    def test_compact_coordinator_injects_once_per_lifecycle_trigger(self):
        for trigger in ({'is_cold_session': True}, {'session_rotated': True}, {'compaction_count': 1}):
            with self.subTest(trigger=trigger):
                state = self._compact_state(last_injected_rules_version=teams.COMPACT_PROMPT_RULES_VERSION, **trigger)
                prompt = self._compact_prompt(state, is_coordinator=True)
                self.assertEqual(prompt.count(prompts.compact_visual_guidance_text()), 1)
                self.assertEqual(prompt.count(teams._COMPACT_SCHEDULE_WATCH_RULE), 1)
                self.assertTrue(state['visual_guidance_injected'])
                # Existing transport envelopes are not part of injected static rules.
                self.assertNotIn('<tower-', state['static_rules'])
                self.assertNotIn('<tower-async-handoff', prompt)
                state.update(is_cold_session=False, session_rotated=False)
                hot = self._compact_prompt(state, is_coordinator=True)
                self.assertEqual(state['static_rules'], '')
                self.assertFalse(state['visual_guidance_injected'])
                self.assertNotIn(prompts.compact_visual_guidance_text(), hot)
                self.assertNotIn(teams._COMPACT_SCHEDULE_WATCH_RULE, hot)

    def test_background_worker_never_receives_visual_or_schedule_rules(self):
        for trigger in ({'is_cold_session': True}, {'session_rotated': True}, {'compaction_count': 1}):
            with self.subTest(trigger=trigger):
                state = self._compact_state(last_injected_visual_version='1', **trigger)
                prompt = self._compact_prompt(state, is_coordinator=False, user_input=False)
                self.assertFalse(state['visual_guidance_injected'])
                self.assertEqual(state['last_injected_visual_version'], '')
                self.assertNotIn(prompts.compact_visual_guidance_text(), prompt)
                self.assertNotIn('tower-schedule', prompt)

    def test_hot_background_worker_directly_named_gets_visual_once(self):
        state = self._compact_state(is_cold_session=True)
        self._compact_prompt(state, user_input=False)
        state['is_cold_session'] = False
        prompt = self._compact_prompt(state, user_input=True)
        self.assertEqual(state['static_rules'], '')
        self.assertTrue(state['visual_guidance_injected'])
        self.assertEqual(state['last_injected_visual_version'], '1')
        self.assertIn(prompts.compact_visual_guidance_text(), prompt)
        self.assertNotIn('tower-schedule', prompt)
        hot = self._compact_prompt(state, user_input=True)
        self.assertFalse(state['visual_guidance_injected'])
        self.assertNotIn(prompts.compact_visual_guidance_text(), hot)
        self.assertEqual(state['static_rules'], '')
        self._compact_prompt(state, user_input=False)
        self.assertEqual(state['last_injected_visual_version'], '1')

    def test_pipeline_visual_injects_on_cold_start_not_hot_steps(self):
        state = self._compact_state(is_cold_session=True)
        cold = self._compact_prompt(state, pipeline=True)
        self.assertIn(prompts.compact_visual_guidance_text(), cold)
        self.assertNotIn('tower-schedule', cold)
        state['is_cold_session'] = False
        hot = self._compact_prompt(state, pipeline=True)
        self.assertEqual(state['static_rules'], '')
        self.assertNotIn(prompts.compact_visual_guidance_text(), hot)

    def test_legacy_hot_callers_without_watermarks_remain_compatible(self):
        for changes in ({}, {'rules_version': teams.COMPACT_PROMPT_RULES_VERSION},
                        {'rules_version': teams.COMPACT_PROMPT_RULES_VERSION, 'last_injected_rules_version': None}):
            with self.subTest(changes=changes):
                state = dict(enabled=True, blackboard_text='', blackboard_version=0, **changes)
                prompt = self._compact_prompt(state, is_coordinator=True)
                self.assertEqual(state['static_rules'], '')
                self.assertFalse(state['visual_guidance_injected'])
                self.assertNotIn(prompts.compact_visual_guidance_text(), prompt)
                self.assertNotIn('tower-schedule', prompt)

    def test_visual_version_upgrade_does_not_reinject_core_or_schedule(self):
        state = self._compact_state(last_injected_rules_version=teams.COMPACT_PROMPT_RULES_VERSION, last_injected_visual_version='old')
        prompt = self._compact_prompt(state, is_coordinator=True)
        self.assertEqual(state['static_rules'], '')
        self.assertIn(prompts.compact_visual_guidance_text(), prompt)
        self.assertNotIn('tower-schedule', prompt)
        self.assertNotIn(prompts.compact_visual_guidance_text(),
                         self._compact_prompt(state, is_coordinator=True))

    def _micro_prompt(self, role_id, *, state=None, instruction='task', **options):
        config = teams.tiered_dev_preset()
        role = next(r for r in config['roles'] if r['id'] == role_id)
        state = state if state is not None else self._compact_state(is_cold_session=True)
        with patch.object(teams, 'list_ledger_entries', return_value=[]):
            prompt, _ = teams.build_worker_prompt_with_delta(
                'micro-prompt', config, role, instruction, lifecycle_state=state, **options)
        return prompt, state

    def test_role_micro_rules_are_precisely_isolated(self):
        rules = (teams._COMPACT_DESIGN_CONFIRM_RULE, teams._COMPACT_COORD_GOVERNANCE_RULE,
                 teams._COMPACT_REVIEW_FOCUS_RULE, teams._COMPACT_WORKER_VERIFY_LOG_RULE,
                 teams._COMPACT_OPERATOR_FALLBACK_RULE, teams._COMPACT_FRONTLINE_BOUNDARY_RULE)
        cases = [('3-1', dict(is_coordinator=True), {0, 1}),
                 ('2-2', dict(is_coordinator=True), {5}),
                 ('2-2', dict(action_mode='review', user_input=False), {2}),
                 ('2-1', dict(action_mode='code', user_input=False), {3}),
                 ('1-2', dict(action_mode='code', user_input=False), {3}),
                 ('1-2', dict(action_mode='ops', user_input=False), {3}),
                 ('1-2', dict(action_mode='research', user_input=False), set()),
                 ('qa', dict(user_input=False), {3}),
                 ('operator', dict(user_input=False), {4})]
        for role_id, options, expected in cases:
            with self.subTest(role=role_id, options=options):
                prompt, state = self._micro_prompt(role_id, **options)
                for index, rule in enumerate(rules):
                    self.assertEqual(rule in prompt, index in expected)
                state['is_cold_session'] = False
                hot, state = self._micro_prompt(role_id, state=state, **options)
                for rule in rules:
                    self.assertNotIn(rule, hot)
                self.assertEqual(state['outer_rules_chars'], 0)

    def test_batch_and_balanced_split_micro_rules_preserve_governance(self):
        coord = teams._COMPACT_COORD_GOVERNANCE_RULE
        worker = teams._COMPACT_WORKER_VERIFY_LOG_RULE
        for token in ('第一性原理治本禁补丁掩盖', '常规单测/小改/运维交低阶',
                      '摸底合并为 1–2 次批量只读', '大范围派低阶并发',
                      '跨 ≥2 独立边界或 >4 核心文件', '2–3 个轻重均衡小片并发',
                      '契约前置字段省略与匹配边界', '专职原始回执与截图收口'):
            self.assertIn(token, coord)
        for token in ('同类读查与改码合并批量完成', '避免单文件碎步多轮往返',
                      '最小跑测（禁小改跑全量）', '测试用摘要参数',
                      '长日志与真机 logcat 先写临时文件再抽关键片段'):
            self.assertIn(token, worker)
        self.assertNotIn('<tower-', coord + worker)
        for role_id, options, receives_coord, receives_worker in (
            ('3-1', dict(is_coordinator=True), True, False),
            ('2-2', dict(is_coordinator=True), False, False),
            ('2-2', dict(action_mode='review', user_input=False), False, False),
            ('2-1', dict(action_mode='code', user_input=False), False, True),
            ('1-2', dict(action_mode='code', user_input=False), False, True),
            ('1-2', dict(action_mode='research', user_input=False), False, False),
        ):
            with self.subTest(role=role_id, options=options):
                prompt, _ = self._micro_prompt(role_id, **options)
                self.assertEqual('摸底合并为 1–2 次批量只读' in prompt, receives_coord)
                self.assertEqual('2–3 个轻重均衡小片并发' in prompt, receives_coord)
                self.assertEqual('同类读查与改码合并批量完成' in prompt, receives_worker)

    def test_design_confirm_and_interactive_binding_skip_redundant_rules(self):
        prompt, _ = self._micro_prompt('3-1', is_coordinator=True, design_confirm_mode=True)
        self.assertNotIn(teams._COMPACT_DESIGN_CONFIRM_RULE, prompt)
        self.assertIn(teams._COMPACT_COORD_GOVERNANCE_RULE, prompt)
        with patch.object(teams, 'supports_interactive_archive_binding', return_value=True):
            prompt, _ = self._micro_prompt('3-1', is_coordinator=True)
        self.assertNotIn(teams._COMPACT_NON_INTERACTIVE_WORKFLOW_RULE, prompt)
        prompt, _ = self._micro_prompt('2-1', user_input=False)
        self.assertIn(teams._COMPACT_NON_INTERACTIVE_WORKFLOW_RULE, prompt)

    def test_second_review_converges_and_bounds_prior_findings(self):
        prior = '上轮阻塞证据' * 150
        prompt, _ = self._micro_prompt('2-2', action_mode='review', review_round=2,
                                       prior_review_findings=prior, user_input=False)
        self.assertIn('第 2 轮复审：单调收敛', prompt)
        self.assertIn('上轮审查发现：\n' + prior[:600], prompt)
        self.assertNotIn(prior[:601], prompt)
        state = self._compact_state(is_cold_session=False,
                                    last_injected_rules_version=teams.COMPACT_PROMPT_RULES_VERSION)
        hot, state = self._micro_prompt('2-2', state=state, action_mode='review', review_round=2,
                                       prior_review_findings=prior, user_input=False)
        self.assertIn('第 2 轮复审：单调收敛', hot)
        self.assertIn('上轮审查发现：\n' + prior[:600], hot)
        self.assertNotIn(prior[:601], hot)
        self.assertEqual(state['static_rules'], '')
        self.assertEqual(state['outer_rules_chars'], 0)
        empty, _ = self._micro_prompt('2-2', state=state, action_mode='review', review_round=2,
                                     user_input=False)
        self.assertIn('第 2 轮复审：单调收敛', empty)
        self.assertNotIn('上轮审查发现：', empty)
        for round_number in (1, True, '2'):
            prompt, _ = self._micro_prompt('2-2', action_mode='review', review_round=round_number,
                                           prior_review_findings=prior, user_input=False)
            self.assertNotIn('上轮审查发现：', prompt)

    def test_prior_hot_sessions_upgrade_to_v8_once_then_return_to_zero(self):
        self.assertEqual(teams.COMPACT_PROMPT_RULES_VERSION, '8')
        for old_version, role_id, rule, options in (
            (version, role_id, rule, options) for version in ('3', '4', '5', '6', '7')
            for role_id, rule, options in (
                ('3-1', teams._COMPACT_DESIGN_CONFIRM_RULE, dict(is_coordinator=True)),
                ('3-1', teams._COMPACT_COORD_GOVERNANCE_RULE, dict(is_coordinator=True)),
                ('3-1', teams._COMPACT_PROPOSAL_SELF_CHECK_RULE, dict(is_coordinator=True)),
                ('2-2', teams._COMPACT_FRONTLINE_BOUNDARY_RULE, dict(is_coordinator=True)),
                ('2-1', teams._COMPACT_WORKER_VERIFY_LOG_RULE, dict(action_mode='code', user_input=False)))
        ):
            with self.subTest(role=role_id, old_version=old_version):
                upgraded = self._compact_state(last_injected_rules_version=old_version,
                                               last_injected_visual_version=teams.COMPACT_VISUAL_RULES_VERSION)
                prompt, upgraded = self._micro_prompt(role_id, state=upgraded, **options)
                self.assertIn('常规改动定向自测达标即收口', upgraded['static_rules'])
                self.assertIn('非阻塞后台审查', upgraded['static_rules'])
                self.assertNotIn('自动合回或部署优先自动审查', prompt)
                self.assertNotIn('异步审查 CLEAN 前禁止自动合回或部署', prompt)
                self.assertIn(rule, prompt)
                self.assertGreater(upgraded['outer_rules_chars'], 0)
                self.assertEqual(upgraded['last_injected_rules_version'], teams.COMPACT_PROMPT_RULES_VERSION)
                hot, upgraded = self._micro_prompt(role_id, state=upgraded, **options)
                self.assertEqual(upgraded['static_rules'], '')
                self.assertEqual(upgraded['outer_rules_chars'], 0)
                self.assertNotIn(rule, hot)

    def test_daily_parallel_review_is_conditional_not_per_change(self):
        lead = next(r for r in teams.daily_dev_preset()['roles'] if r['id'] == 'lead')
        self.assertNotIn('并发编码合龙后，按聚合模块边界', lead['prompt'])
        for required in ('仅用户明令或高危核心大改需要主路径同步审查时',
                         '仅派 1–2 张合并独立只读审查单', '常规改动定向自测达标即收口',
                         '大改/高敏由系统自动触发后台审查', '严禁重复跑全套回归'):
            self.assertIn(required, lead['prompt'])

    def test_latest_user_instruction_is_once_at_tail_with_goal_ledger(self):
        ledger = {'items': [{'kind': 'north_star'}], 'pending_messages': []}
        with patch.object(teams.goal_ledger, 'get_session_ledger', return_value=ledger), \
                patch.object(teams.goal_ledger, 'format_prompt_block', return_value='目标账本'):
            prompt, _ = self._micro_prompt('3-1', is_coordinator=True,
                                           latest_user_instruction='最新要求')
            self.assertEqual(prompt.count('最新要求'), 1)
            self.assertTrue(prompt.endswith('【当轮最新用户指令（当轮子任务）】\n最新要求\n\n当前编排步骤：\ntask'))
            prompt, _ = self._micro_prompt('3-1', is_coordinator=True,
                                           latest_user_instruction=' task ')
            self.assertTrue(prompt.endswith('【当轮最新用户指令（当轮子任务）】\ntask'))

    def test_orchestration_core_rules_remain_presentation_free(self):
        from tatai.core.orchestration import policy
        for token in ('svg', 'html-visual', 'mermaid', 'viewBox', 'tower-schedule', '<tower-'):
            self.assertNotIn(token, policy._COLD_RULES)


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
