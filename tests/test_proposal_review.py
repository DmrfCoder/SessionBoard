"""Cover proposal routing, output validation and the bounded heterogeneous review call."""

import os
from pathlib import Path
import subprocess
import sys
import threading
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

from tatai.core import proposal_review as review, teams


# Replay the no-tag shape and evidence from seq 32318, using a concise reconstruction.
ORIGINAL_REQUEST = '取包失败希望系统自己闭环解决，先复盘原因。'
ORIGINAL_DRAFT = """
### 一、现场复盘
复盘发现取包链路有三处不同的失败。样本一已从设备拉回包，入库阶段返回
invalid_record，具体是哪一条校验未通过仍不清楚。样本二连续三台设备发生超时，
现有日志只看到安装流程没有在当前轮给出结果。调度将这些结果归为 failed，
统一等待六小时后重试，因而恢复过程被延后。

### 二、建议的改造方向
建议拆分失败子码，把设备超时、商店无结果和入库校验失败分别计数，并在状态展示里附上
阶段和错误码。拆开 AI 点击与宿主轮询，给两边对齐固定时间预算，任何一路超过预算就
交还调度。针对 failed 增加指数退避，并在下一轮优先重试之前失败的任务。

### 三、落地建议
第一批先加详细子码和运行日志，用同批设备查看回传差异。第二批改等待预算，避免旧定时窗口
和新轮询窗口互相叠加。第三批接入重试策略，确定告警与再次调度间隔。上线后按各阶段的
失败分布确认数量是否下降，再决定是否扩充边界处理。
""".strip()
FACT_REPORT = """
复盘记录显示两类现场症状。第一条任务在 18:30 返回 invalid_record。设备侧日志确认安装结束，
回传端也记录到了拉取完成。接下来的入库环节返回非成功状态。当天的日志没有展开具体校验字段，
目前只能定位到入库阶段。第二条任务在三台设备上出现超时，执行记录显示每台设备都进入商店，
第三台机器在任务上限前仍未返回可继续信号。两条任务随后在调度视图里显示 failed。
现有调度记录显示再次执行时间排在六小时后。此段记录仅依据日志与状态表，缺失的字段保留为未知。
历史数据的样本窗口只覆盖当天该次批量执行，暂时无法推及其余日期的任务。负责人已记录这两类
现象出现的时间以及设备标识。现有监控只保留各阶段的计数，无法从聚合值拆回当次的校验明细。
设备日志时间统一换算为北京时间，所有完成事件均早于调度记录中的再次执行时间。
""".strip()

PASS = {'verdict': 'PASS', 'summary': '证据边界清楚', 'issues': []}
ISSUE = {
    'category': 'unverified_assumption',
    'excerpt': '一方应用使用内部制品直达源',
    'reason': '证据没有确认该取包来源存在',
    'fix_hint': '先复核所有应用是否必须走商店',
}
REJECT = {'verdict': 'REJECT', 'summary': '取包来源未经确认', 'issues': [ISSUE]}
CODEX = {'host': 'codex', 'model': 'gpt-6.2-sol', 'reviewer_family': 'codex'}
CLAUDE = {'host': 'claude', 'model': 'sonnet', 'reviewer_family': 'claude'}
TARGET = dict(CODEX, fallback_targets=[CLAUDE])


class ProposalReviewRoutingTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop('TOWER_PROPOSAL_REVIEW_ENABLED', None)

    def gate(self, **overrides):
        kwargs = dict(
            is_architect=True, turn_read_only=False, has_code_changes=False, turn_committed=False,
            draft=ORIGINAL_DRAFT, turn_user_text=ORIGINAL_REQUEST,
        )
        return review.should_review_proposal(**(kwargs | overrides))

    def test_internal_control_turns_never_review_even_structured_proposals(self):
        for kind in ('deploy_receipt', 'deploy_resume', 'conflict_resolution',
                     'gate_rework', 'review_rework', 'async_watch'):
            with self.subTest(kind=kind):
                self.assertEqual(self.gate(
                    turn_trigger_kind=kind, is_internal_control_turn=True,
                    draft='<tower-spec>到期方案</tower-spec>'),
                    (False, 'internal_control_turn'))

    def test_async_watch_heartbeat_and_plain_callback_are_internal(self):
        for draft in ('任务还在跑，继续等。', ORIGINAL_DRAFT, '<tower-no-proposal/>'):
            with self.subTest(draft=draft):
                self.assertEqual(self.gate(turn_trigger_kind='async_watch', draft=draft),
                                 (False, 'internal_control_turn'))

    def test_async_watch_due_structured_proposal_is_reviewed(self):
        for draft in ('<tower-spec>到期方案</tower-spec>',
                      '到期方案。<tower-design-confirm/>', '<tower-design-confirm/>'):
            with self.subTest(draft=draft):
                self.assertEqual(self.gate(turn_trigger_kind=' Async_Watch ', draft=draft),
                                 (True, 'structured_proposal'))
        for flag in ('has_spec', 'design_confirm_requested'):
            self.assertEqual(self.gate(turn_trigger_kind='async_watch', **{flag: True}),
                             (True, 'structured_proposal'))

    def test_default_config_and_limits(self):
        self.assertEqual(review.normalize_proposal_review_config({}), {
            'enabled': True, 'max_rejections': 1, 'timeout': 40,
        })
        self.assertEqual(review.normalize_proposal_review_config({'proposal_review': {
            'max_rejections': 5, 'timeout': 1000,
        }}), {'enabled': True, 'max_rejections': 1, 'timeout': 40})
        self.assertEqual(review.normalize_proposal_review_config({'proposal_review': {
            'max_rejections': 'bad', 'timeout': 'nan',
        }}), {'enabled': True, 'max_rejections': 1, 'timeout': 40})
        self.assertEqual(review.normalize_proposal_review_config({'proposal_review': {
            'max_rejections': 0, 'timeout': 12,
        }}), {'enabled': True, 'max_rejections': 0, 'timeout': 12})

    def test_disabled_by_either_switch(self):
        self.assertEqual(self.gate(review_cfg={'enabled': False}), (False, 'disabled'))
        with patch.dict(os.environ, TOWER_PROPOSAL_REVIEW_ENABLED='off'):
            self.assertEqual(self.gate(review_cfg={'enabled': True}), (False, 'disabled'))
        with patch.dict(os.environ, TOWER_PROPOSAL_REVIEW_ENABLED='true'):
            self.assertEqual(self.gate(review_cfg={'enabled': '0'}), (False, 'disabled'))

    def test_original_case_without_tags_and_readonly_research_handoff(self):
        self.assertGreaterEqual(len(ORIGINAL_DRAFT), 300)
        self.assertNotIn('<tower-', ORIGINAL_DRAFT)
        self.assertEqual(self.gate(), (True, 'default_proposal_review'))
        self.assertEqual(self.gate(turn_user_text='根据查证回执继续', has_readonly_research=True),
                         (True, 'default_proposal_review'))

    def test_direct_first_turn_architecture_proposal(self):
        draft = (
            '### 改造方案\n目标是让入库和设备运行分别恢复，证据仍需补齐。\n'
            '1. 拆分入库与执行状态。每个环节独立记录结果，允许设备已经成功时仅重试入库。\n'
            '2. 建立可观测的阶段边界。以状态事件与实际产物为证据，不把耗时当作失败原因。\n'
            + '对未证假设先以日志确认，再决定适用范围。' * 11
        )
        self.assertEqual(self.gate(turn_user_text='请直接给我一个架构改造方案', draft=draft),
                         (True, 'default_proposal_review'))

    def test_colloquial_failure_replays_and_short_unstructured_proposals(self):
        drafts = (
            '对应的治本解法：把单路研究硬压到 10–15 步，再降低思考档，整体降 40%–60%。',
            '4 个核心优化方向：缓存、并发、缩短链路、常规排查降档。你看要直接开干吗？',
            '先把状态边界拆开，失败只重跑对应阶段，保留退出条件。',
            '完成了。',
        )
        for draft in drafts:
            with self.subTest(draft=draft):
                self.assertEqual(self.gate(draft=draft, turn_user_text='再总结一下'),
                                 (True, 'default_proposal_review'))

    def test_explicit_non_proposal_and_structured_priority(self):
        for tag in ('<tower-no-proposal/>', '<tower-no-proposal />',
                    '<TOWER-NO-PROPOSAL></TOWER-NO-PROPOSAL>'):
            with self.subTest(tag=tag):
                self.assertEqual(self.gate(draft='当前进度已查清。\n' + tag),
                                 (False, 'no_proposal_declared'))
                self.assertEqual(self.gate(draft=tag), (False, 'empty_draft'))
                for structured in ('<tower-spec>拆开状态</tower-spec>', '<tower-design-confirm/>'):
                    self.assertEqual(self.gate(draft='拟拆开状态。' + structured + tag),
                                     (True, 'structured_proposal'))
                for flag in ('has_spec', 'design_confirm_requested'):
                    self.assertEqual(self.gate(draft='拟拆开状态。' + tag, **{flag: True}),
                                     (True, 'structured_proposal'))

    def test_examples_do_not_declare_non_proposal(self):
        for example in ('`<tower-no-proposal/>`', '``<tower-no-proposal/>``',
                        '```xml\n<tower-no-proposal/>\n```',
                        '~~~xml\n<tower-no-proposal/>\n~~~',
                        '    <tower-no-proposal/>', '\t<tower-no-proposal/>',
                        '> ```xml\n> <tower-no-proposal/>\n> ```'):
            text = '建议拆开状态。\n' + example
            with self.subTest(example=example):
                self.assertEqual(teams.extract_and_strip_no_proposal(text), (False, text))
                self.assertEqual(self.gate(draft=text), (True, 'default_proposal_review'))
                self.assertIn(example, teams.clean_display_reply(text))

    def test_no_proposal_parser_and_display_cleanup(self):
        text = '当前结果。\n\n<tower-no-proposal/>\n\n\n下一段。\n<TOWER-NO-PROPOSAL />'
        self.assertEqual(teams.extract_and_strip_no_proposal(text), (True, '当前结果。\n\n下一段。'))
        self.assertEqual(teams.clean_display_reply(text), '当前结果。\n\n下一段。')
        mixed = '`<tower-no-proposal/>`\n<tower-no-proposal></tower-no-proposal>'
        self.assertEqual(teams.extract_and_strip_no_proposal(mixed), (True, '`<tower-no-proposal/>`'))
        for invalid in ('<tower-no-proposal-extra/>', '<tower-no-proposal reason="fact"/>'):
            self.assertEqual(teams.extract_and_strip_no_proposal(invalid), (False, invalid))
        envelope = '结果。\n<SYSTEM_MESSAGE>\n[Message] timestamp=123\n<tower-no-proposal/>\n</SYSTEM_MESSAGE>'
        self.assertEqual(teams.extract_and_strip_no_proposal(envelope), (False, '结果。'))

    def test_direct_ledger_insert_strips_declaration_and_preserves_example(self):
        conn = Mock()
        for text, expected in (('结果。\n<tower-no-proposal/>', '结果。'),
                               ('`<tower-no-proposal/>`', '`<tower-no-proposal/>`')):
            with self.subTest(text=text):
                teams._insert_ledger_entry(conn, 'isolated', 'role_reply', text, '3-1', {}, 0)
                self.assertEqual(conn.execute.call_args.args[1][3], expected)

    def test_review_can_proactively_offer_actions_with_confirmation(self):
        drafts = (
            '### 下一批 4 项治本动作\n'
            '1. 修正代理网关的缓存能力判定。\n'
            '2. 将换新收口到用户开启新任务的边界。\n'
            '3. 将主动提案纳入独立前提质检。\n'
            '4. 修正健康度统计的重复计量。\n'
            + FACT_REPORT + '\n你确认后我再落地。',
            '### 收紧后的 3 项方案\n'
            '1. 全角色热复用只拦降档，不拦升档。\n'
            '2. 按真实用户任务边界识别换新，不猜缓存有效时长。\n'
            '3. 按守恒律校准缓存写入量，保留独立审查深度。\n'
            + FACT_REPORT + '\n拍板即可。',
        )
        for draft in drafts:
            for request in ('再复盘一次，看看时间和 Token 是否最优', '看看效果', '排查一下原因'):
                with self.subTest(draft=draft[:30], request=request):
                    self.assertEqual(self.gate(turn_user_text=request, draft=draft),
                                     (True, 'default_proposal_review'))

    def test_default_review_does_not_require_actions_or_confirmation(self):
        actions = '### 最小改动\n1. 统一能力判定。\n2. 修正任务边界。\n'
        cases = (
            FACT_REPORT,
            '### 当前指标\n1. 缓存命中率提高。\n2. 返工占比下降。\n' + FACT_REPORT,
            actions + FACT_REPORT,  # Suggestions without implementation invitation.
            '### 最小改动\n1. 统一能力判定。\n' + FACT_REPORT + '\n确认后落地。',
            '### 最小改动\n### 原因\n' + FACT_REPORT + '\n确认后落地。',
        )
        for draft in cases:
            with self.subTest(draft=draft[:30]):
                self.assertEqual(self.gate(turn_user_text='复盘一下效果', draft=draft),
                                 (True, 'default_proposal_review'))
        for cta in ('确认后落地', '回我“落地”', '你确认后', '拍板即可', '确认后我再落地'):
            with self.subTest(cta=cta):
                draft = actions + FACT_REPORT + '\n' + cta
                self.assertEqual(self.gate(turn_user_text='复盘一下效果', draft=draft),
                                 (True, 'default_proposal_review'))

    def test_proactive_proposal_still_obeys_fast_exits(self):
        draft = '### 治本动作\n1. 统一能力。\n2. 修正边界。\n' + FACT_REPORT + '\n确认后落地。'
        cases = (
            ({'is_architect': False}, 'not_architect'),
            ({'turn_read_only': True}, 'read_only_turn'),
            ({'has_code_changes': True}, 'implementation_turn'),
            ({'turn_committed': True}, 'implementation_turn'),
            ({'review_cfg': {'enabled': False}}, 'disabled'),
            ({'round_number': 2}, 'review_limit'),
            ({'turn_user_text': '只修这一处边界判断'}, 'small_fix'),
        )
        for options, reason in cases:
            with self.subTest(options=options):
                self.assertEqual(self.gate(**({'turn_user_text': '复盘效果', 'draft': draft} | options)),
                                 (False, reason))

    def test_real_case_shapes_keep_untagged_designs_and_skip_factual_queries(self):
        cases = (
            (32318, '这种取包失败的我希望系统可以自己闭环解决，先复盘原因。', ORIGINAL_DRAFT, True),
            (32325, '上述方案能否从第一性原理通用地解决拉不到包的问题？',
             '### 一、旧方案复盘\n### 二、通用取包闭环架构\n### 三、可达边界\n' + FACT_REPORT, True),
            (32340, '一方应用和三方应用一样，都要走商店下载最新包。',
             '### 通用商店取包闭环方案\n#### 1. 下载与等待解耦\n#### 2. 硬边界\n' + FACT_REPORT, True),
            (32425, '从用户体验出发制定优化方案给我 review。',
             '### 一、现行缺陷\n### 二、优化架构\n### 三、批次回调与会话交互解耦\n' + FACT_REPORT, True),
            (32349, '为什么部署后没有回调会话？',
             '### 已查证事实\n### 原因\n' + FACT_REPORT + '\n<tower-no-proposal/>', False),
            (31903, '报告分享给别人之后，追问会复用我的会话还是新建会话？', FACT_REPORT + '\n<tower-no-proposal/>', False),
            (31238, '这是要用大模型来做总结对吧，你打算用什么模型来做？', FACT_REPORT + '\n<tower-no-proposal/>', False),
            (None, '只修这一处空值判断。', ORIGINAL_DRAFT, False),
            (None, '请先复盘原因。', '### 已查证事实\n### 原因\n' + FACT_REPORT + '\n<tower-no-proposal/>', False),
        )
        for seq, user_text, draft, expected in cases:
            with self.subTest(seq=seq, user_text=user_text):
                goal = ORIGINAL_REQUEST if seq == 32340 else ''
                self.assertEqual(self.gate(turn_user_text=user_text, user_goal=goal, draft=draft)[0], expected)

    def test_structured_proposals_before_or_after_tag_parsing(self):
        cases = (
            {'draft': '建议拆状态，先验证失败来源。<tower-design-confirm/>'},
            {'draft': '<tower-spec>保留商店来源，分离入库和设备执行，先查拒收条件。</tower-spec>'},
            {'draft': '以下是拟定的架构变更。', 'design_confirm_requested': True},
            {'draft': '以下是拟定的架构变更。', 'has_spec': True},
        )
        for options in cases:
            with self.subTest(options=options):
                self.assertEqual(self.gate(**options), (True, 'structured_proposal'))

    def test_skips_ineligible_turns_before_inspecting_tags(self):
        cases = (
            ({'is_architect': False}, 'not_architect'),
            ({'turn_read_only': True}, 'read_only_turn'),
            ({'has_code_changes': True}, 'implementation_turn'),
            ({'turn_committed': True}, 'implementation_turn'),
            ({'round_number': 2}, 'review_limit'),
            ({'review_cfg': {'max_rejections': 0}}, 'review_limit'),
        )
        for options, reason in cases:
            with self.subTest(options=options):
                self.assertEqual(self.gate(draft='<tower-spec>逐步拆分状态</tower-spec>', **options), (False, reason))

    def test_skips_empty_short_fact_only_and_minimal_single_fix(self):
        self.assertGreaterEqual(len(FACT_REPORT), 300)
        cases = (
            ({'draft': ''}, 'empty_draft'),
            ({'draft': '<tower-design-confirm/>'}, 'empty_draft'),
            ({'draft': '调度现在每六小时重试。<tower-no-proposal/>'}, 'no_proposal_declared'),
            ({'draft': FACT_REPORT + '\n<tower-no-proposal/>', 'has_readonly_research': True}, 'no_proposal_declared'),
            ({'turn_user_text': '只修这一处边界判断。', 'draft': ORIGINAL_DRAFT}, 'small_fix'),
            ({'turn_user_text': '单点小修，处理该空值即可', 'draft': '<tower-spec>将空值条件提前</tower-spec>'},
             'small_fix'),
        )
        for options, reason in cases:
            with self.subTest(options=options):
                self.assertEqual(self.gate(**options), (False, reason))

    def test_shared_picker_excludes_coordinator_family_and_lowers_cli_effort(self):
        original = dict(CODEX, effort='medium', fallback_targets=[dict(CLAUDE, effort='medium')])
        with patch.object(review.async_code_review, 'resolve_async_review_target', return_value=original) as picker:
            target = review.resolve_proposal_review_target(
                {}, '/isolated', coordinator_model='gemini-4-neon-xhigh', coordinator_host='antigravity',
                session_aiden_degraded=True, exclude_aiden_models=('team-gpt-test',),
            )
        picker.assert_called_once_with(
            {}, '/isolated', writer_models=[('gemini-4-neon-xhigh', 'antigravity')],
            session_aiden_degraded=True, exclude_aiden_models=('team-gpt-test',),
        )
        self.assertEqual(target['effort'], 'low')
        self.assertEqual(target['fallback_targets'][0]['effort'], 'low')
        self.assertEqual(original['effort'], 'medium')
        self.assertEqual(original['fallback_targets'][0]['effort'], 'medium')

    def test_picker_cannot_use_the_coordinator_as_its_only_candidate(self):
        with (patch.object(review.async_code_review, '_codex_cli_available', return_value=False),
              patch.object(review.async_code_review, '_claude_target_available', return_value=False)):
            self.assertIsNone(review.resolve_proposal_review_target({}, '/isolated', coordinator_host='antigravity'))
        self.assertIsNone(review.resolve_proposal_review_target({}, '/isolated'))


class ProposalReviewEvaluationTests(unittest.TestCase):
    def evaluate(self, target=TARGET, **kwargs):
        return review.evaluate_proposal(
            target, '/isolated', turn_user_text=ORIGINAL_REQUEST, draft=ORIGINAL_DRAFT, **kwargs,
        )

    def test_prompt_bounds_sections_and_only_names_hard_defects(self):
        prompt = review.build_proposal_review_prompt(
            turn_user_text='甲' * 2000, user_goal='乙' * 2000,
            evidence_excerpts=('丙' * 2000, '丁' * 2000, '戊'), draft='己' * 11000,
        )
        self.assertEqual(prompt.count('甲'), 1600)
        self.assertEqual(prompt.count('乙'), 1600)
        evidence = prompt.split('证据摘要\n', 1)[1].split('\n\n方案草稿', 1)[0]
        self.assertEqual(len(evidence), 3500)
        self.assertEqual(evidence.count('丙') + evidence.count('丁') + 1, 3500)
        self.assertNotIn('戊', prompt)
        self.assertEqual(prompt.count('己'), 10000)
        categories = review.PROPOSAL_REVIEW_OUTPUT_SCHEMA['properties']['issues']['items']['properties']['category']
        for category in categories['enum']:
            self.assertIn(category, prompt)
        self.assertIn('单点最小直修、纯事实汇报直接 PASS', prompt)
        self.assertIn('鼓励用精简大白话写方案', prompt)
        self.assertIn('严禁因草稿省略内部文件路径、函数/字段名、行号或 file:// 链接而判 REJECT', prompt)
        self.assertIn('已确认约束与待确认假设', prompt)
        self.assertIn('内部代码事实未知、未确认或相互矛盾时', prompt)
        self.assertIn('既有代码路径或配置值未出现在摘要里就判 REJECT', prompt)
        self.assertIn('此项排除架构师引用的仓库内部源码实现事实', prompt)
        self.assertIn('盲重试、局部特判', prompt)
        self.assertIn('留下同一失效机制', prompt)
        self.assertIn('失败退出/预算上限或不可达硬边界', prompt)

    def test_review_prompt_principles_and_hidden_tag_cleanup(self):
        prompt = review.build_proposal_review_prompt(
            turn_user_text='给我优化方向', draft='模型耗时占比未知，但降档能省一半。\n<tower-no-proposal/>',
        )
        self.assertNotIn('<tower-no-proposal/>', prompt)
        for principle in ('自相矛盾', '计入当期方案或收益预期', '硬截断步数/范围/数据上限',
                          '缺实测占比证据前直接下调核心主推理/分析链路的思考档位',
                          '关键词/正则硬规则替代结构化状态契约', '非方案文本直接 PASS',
                          '纯进度同步', '纯概念科普', '纯确认反问', '失败退出/预算上限',
                          '保留核心主推理深度，仅用轻量前置探路/路由辅助',
                          '降档与激进项明确剥离出当期方案与收益预期',
                          '单列为待观测后决策项，不属暗中降质，应 PASS'):
            self.assertIn(principle, prompt)

    def test_visual_fences_are_removed_before_draft_truncation(self):
        draft = (
            '方案开头\n````html-visual\n' + '图' * 15000 + '\n```\n仍在图内\n````\n'
            '```SVG\n<svg/>\n```\n```html title\n<div/>\n```\n'
            '```python\nresult = 1\n```\n终止条件和不可达边界'
        )
        stripped = review._strip_visual_blocks(draft)
        self.assertEqual(stripped.count('[图示略]'), 3)
        self.assertNotIn('仍在图内', stripped)
        self.assertIn('```python\nresult = 1\n```', stripped)
        self.assertTrue(review.build_proposal_review_prompt(turn_user_text='提问', draft=draft).endswith(
            '终止条件和不可达边界',
        ))
        self.assertEqual(review._strip_visual_blocks('前言\n```svg\n未闭合'), '前言\n[图示略]')
        sample = '````markdown\n```html\n示例代码\n```\n````'
        self.assertEqual(review._strip_visual_blocks(sample), sample)

    def test_recent_user_turns_are_rendered_with_per_turn_and_section_limits(self):
        prompt = review.build_proposal_review_prompt(
            turn_user_text='当前提问', recent_user_turns=iter(('甲' * 700, ' ', '乙' * 800, '丙' * 900)),
        )
        constraints = prompt.split('近期用户约束\n', 1)[1].split('\n\n用户提问', 1)[0]
        self.assertEqual(len(constraints), 1500)
        self.assertEqual([len(line) for line in constraints.splitlines()], [600, 600, 298])
        with patch.object(review.final_gate, 'run_readonly_structured_call', return_value=PASS) as runner:
            self.evaluate(recent_user_turns='沿用用户约束')
        self.assertIn('近期用户约束\n沿用用户约束', runner.call_args.args[2])
        self.assertNotIn('近期用户约束\n', review.build_proposal_review_prompt(turn_user_text='当前提问'))

    def test_default_runner_uses_shared_readonly_call(self):
        with patch.object(review.final_gate, 'run_readonly_structured_call', return_value=PASS) as runner:
            result = self.evaluate()
        self.assertEqual((result['status'], result['verdict']), ('passed', 'PASS'))
        self.assertEqual(result['reviewer_host'], 'codex')
        self.assertEqual(result['reviewer_model'], CODEX['model'])
        self.assertIsInstance(result['duration_ms'], int)
        self.assertIs(runner.call_args.kwargs['output_schema'], review.PROPOSAL_REVIEW_OUTPUT_SCHEMA)
        self.assertGreater(runner.call_args.kwargs['timeout'], 0)
        self.assertLessEqual(runner.call_args.kwargs['timeout'], 40)
        self.assertEqual(runner.call_args.args[:2], (TARGET, '/isolated'))

    def test_reject_keeps_only_actionable_whitelisted_issues(self):
        raw = dict(REJECT, issues=[ISSUE, dict(ISSUE, category='style'), dict(ISSUE, reason='')])
        result = self.evaluate(runner=Mock(return_value=raw))
        self.assertEqual((result['status'], result['verdict']), ('rejected', 'REJECT'))
        self.assertEqual(result['issues'], [ISSUE])
        self.assertEqual(result['issue_categories'], ['unverified_assumption'])
        instruction = review.build_proposal_rework_instruction(result)
        for value in ISSUE.values():
            self.assertIn(value, instruction)
        self.assertIn('避免重扫全仓', instruction)
        self.assertIn('修订时保持精简大白话', instruction)
        self.assertIn('默认不增加内部文件路径、行号、代码符号或 file:// 链接', instruction)

    def test_reject_without_a_valid_issue_is_pass(self):
        raw = dict(REJECT, issues=[dict(ISSUE, category='style'), 'invalid'])
        result = self.evaluate(runner=Mock(return_value=raw))
        self.assertEqual((result['status'], result['verdict'], result['issues']), ('passed', 'PASS', []))
        self.assertNotEqual(result['summary'], raw['summary'])
        self.assertEqual(review.build_proposal_rework_instruction(result), '')

    def test_fallback_after_transport_error_uses_remaining_deadline(self):
        runner = Mock(side_effect=[RuntimeError('primary unavailable'), REJECT])
        with patch.object(review.time, 'monotonic', side_effect=[100, 101, 106, 107, 108]):
            result = self.evaluate(runner=runner)
        self.assertEqual((result['status'], result['reviewer_family']), ('rejected', 'claude'))
        self.assertEqual([call.args[0]['host'] for call in runner.call_args_list], ['codex', 'claude'])
        self.assertEqual([call.kwargs['timeout'] for call in runner.call_args_list], [39, 34])
        self.assertEqual(result['duration_ms'], 8000)

    def test_all_failures_and_no_target_fail_open(self):
        runner = Mock(side_effect=[RuntimeError('primary failed'), subprocess.TimeoutExpired('reviewer', 1)])
        result = self.evaluate(runner=runner)
        self.assertEqual((result['status'], result['verdict'], result['issues']), ('error', 'PASS', []))
        self.assertEqual(result['reviewer_host'], 'claude')
        self.assertEqual(runner.call_count, 2)
        missing = self.evaluate(None)
        self.assertEqual((missing['status'], missing['verdict']), ('error', 'PASS'))

    def test_timeout_budget_cannot_be_extended_by_fallback(self):
        runner = Mock(side_effect=subprocess.TimeoutExpired('reviewer', 1))
        with patch.object(review.time, 'monotonic', side_effect=[100, 100, 101, 101]):
            result = self.evaluate(timeout=1, runner=runner)
        self.assertEqual((result['status'], result['verdict']), ('error', 'PASS'))
        self.assertIn('超时', result['summary'])
        runner.assert_called_once()

    def test_stop_event_interrupts_before_start_or_after_first_attempt(self):
        stop = threading.Event()
        runner = Mock(return_value=PASS)
        stop.set()
        with self.assertRaises(InterruptedError):
            self.evaluate(stop_event=stop, runner=runner)
        runner.assert_not_called()
        stop.clear()

        def interrupted(*args, **kwargs):
            stop.set()
            raise InterruptedError('stopped')

        runner.side_effect = interrupted
        with self.assertRaises(InterruptedError):
            self.evaluate(stop_event=stop, runner=runner)
        runner.assert_called_once()
        self.assertIs(runner.call_args.kwargs['stop_event'], stop)
