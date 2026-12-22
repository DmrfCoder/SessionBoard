import json
import sqlite3
from contextlib import closing
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

import antigravity_sessions
import cli_continuations
import session_hosts
import tests.test_antigravity_http as agy_http
from tatai.core import goal_anchor, teams
from tatai.core.watchers import sync_antigravity_sessions


def write_steps(path, steps, mode='w'):
    with path.open(mode, encoding='utf-8') as stream:
        for step in steps:
            stream.write(json.dumps(step, ensure_ascii=False) + '\n')


def step(kind, index, source='SYSTEM', **fields):
    return dict(type=kind, step_index=index, source=source,
                created_at=f'2026-12-02T03:00:{index:02d}Z', **fields)


class GoalAnchorTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.data = Path(temp.name)
        self.transcript = self.data / 'transcript.jsonl'

    def test_compaction_pins_persistent_checklist_for_worker_across_recovery_paths(self):
        root, child = 'team-root', 'team-worker'
        teams.enable_team_session(root, teams.daily_dev_preset(), data_dir=self.data)
        teams.bind_worker_session(root, 'lead', child, 'antigravity', data_dir=self.data)
        teams.upsert_acceptance_items(root, ['必须覆盖三条端到端场景', '必须跑真机'], data_dir=self.data)
        second = teams.list_acceptance_items(root, data_dir=self.data)[1]
        teams.waive_acceptance_item(root, second['item_key'], data_dir=self.data)
        consume = goal_anchor.consume_compaction_reinjection
        for n, recovery, archive in (
            (1, {'snapshot': {'created_at': '现在', 'step_index': 0, 'text': '旧快照'}, 'goals': []}, None),
            (2, {'snapshot': None, 'goals': ['用户原始目标']}, None),
            (3, {'snapshot': None, 'goals': []}, 3),
            (4, {'snapshot': None, 'goals': []}, None),
        ):
            data = dict(recovery, step=n, cycle=n)
            result = consume(self.data, child, self.transcript, recovery=data, archive_step=archive)
            self.assertTrue(result['system_message'].startswith('外部持久任务验收清单'))
            self.assertIn('必须覆盖三条端到端场景', result['system_message'])
            self.assertNotIn('必须跑真机', result['system_message'])
            self.assertIsNone(consume(self.data, child, self.transcript, recovery=data, archive_step=archive))

    def test_cli_child_compaction_resolves_worker_or_explicit_owner_without_merging_dedup_keys(self):
        root, worker = 'team-root', 'team-antigravity-worker'
        native_ids = ('11111111-1111-4111-8111-111111111111', '22222222-2222-4222-8222-222222222222')
        teams.enable_team_session(root, teams.daily_dev_preset(), data_dir=self.data)
        teams.bind_worker_session(root, 'lead', worker, 'antigravity', data_dir=self.data)
        teams.upsert_acceptance_items(root, ['必须在 CLI 子续写保留验收清单'], data_dir=self.data)
        recovery = {'step': 12, 'cycle': 1, 'snapshot': None, 'goals': []}
        with patch.object(session_hosts, 'DATA_DIR', self.data), \
             patch.object(session_hosts, 'DB', self.data / 'session-hosts.sqlite3'):
            children = []
            for native_id in native_ids:
                if not children:
                    cli_continuations.bind_child(worker, 'antigravity', native_id)
                children.append(session_hosts.canonical('antigravity', native_id))
            for sid, kwargs in ((children[0], {}), (children[1], {'checklist_session_id': worker})):
                anchor = goal_anchor.consume_compaction_reinjection(
                    self.data, sid, self.transcript, recovery=recovery, archive_step=12, **kwargs,
                )
                self.assertIn('必须在 CLI 子续写保留验收清单', anchor['system_message'])
                self.assertIsNone(goal_anchor.consume_compaction_reinjection(
                    self.data, sid, self.transcript, recovery=recovery, archive_step=12, **kwargs,
                ))
            with closing(sqlite3.connect(self.data / 'goal-anchors.sqlite3')) as db:
                rows = db.execute('SELECT session_id, last_reinjected_step FROM goal_anchors').fetchall()
                self.assertEqual(set(rows), {(sid, 12) for sid in children})

    def test_filter_preserves_short_concrete_instructions(self):
        for text in ('继续任务！', '好的，', 'OK.', '确认', '请继续。', '……'):
            self.assertFalse(goal_anchor.is_substantive_goal(text))
        for text in ('继续验收刘佳', '测 A', '确认验收口径', '回退'):
            self.assertTrue(goal_anchor.is_substantive_goal(text))
        ledger = [{'entry_kind': 'user', 'text': '验证刘佳会话'}, {'entry_kind': 'user', 'text': '好的'}]
        self.assertTrue(goal_anchor.continue_team_goal('继续', ledger).endswith('验证刘佳会话'))
        self.assertEqual(goal_anchor.continue_team_goal('测 B', ledger), '测 B')

    def test_short_execution_prompts_inherit_the_last_substantive_goal(self):
        original = '修复登录超时并跑定向回归'
        ledger = [{'entry_kind': 'user', 'text': text} for text in (original, '继续完成', '做呀')]
        for followup in ('继续完成', '做呀！', '做吧', '干呀', '干吧', '快做', '继续做', '继续落地',
                         '开工', '开工吧', '直接做', '直接干', '赶紧修啊'):
            with self.subTest(followup=followup):
                self.assertFalse(goal_anchor.is_substantive_goal(followup))
                inherited = goal_anchor.continue_team_goal(followup, ledger)
                self.assertEqual(goal_anchor.strip_continue_goal_prefix(inherited), original)
        for new_goal in ('继续完成登录修复', '直接做登录回归', '做？'):
            self.assertEqual(goal_anchor.continue_team_goal(new_goal, ledger), new_goal)

    def test_expanded_acknowledgements_exclude_choice_and_task_replies(self):
        acks = (
            '开始', '开始吧！', '开始做', '开始做吧', '开始执行', '执行', '执行吧。',
            '按方案做', '按方案推进', '按此方案', '按此方案执行', '按这个来', '按上述方案执行',
            '同意方案', '批准', '放行', 'LGTM!', 'Approved.', 'Proceed', 'Go!',
            '请开始', '可以开始', '开始推进', '请执行', '照此执行', '按方案执行',
            '按方案来', '按此方案做', '按这个做', '按这个执行', '按上述方案', '按上述方案做',
            '同意继续', '好吧', '行吧', '就这样', '就这么做', '就这样吧',
            'approve', 'confirm', 'confirmed', 'Sounds good!', "Let's go!", 'do it', 'ship it',
            'yep', 'yeah', 'sure',
        )
        for text in acks:
            self.assertFalse(goal_anchor.is_substantive_goal(text), f'expected acknowledgement: {text!r}')
        for entry in goal_anchor._ACKNOWLEDGEMENTS:
            self.assertFalse(goal_anchor.is_substantive_goal(entry), f'unnormalized entry: {entry!r}')
        for bad in (None, 123, '', '   '):
            self.assertFalse(goal_anchor.is_substantive_goal(bad))
        for substantive in (
            '1. 选项 A 2. 认可', '按方案B做', '测 B', '只修登录 bug',
            '同意方案，开始写代码', '按方案 A 执行', '执行 pytest', 'approve PR 42',
        ):
            self.assertTrue(goal_anchor.is_substantive_goal(substantive), f'expected substantive: {substantive!r}')

    def test_resume_acknowledgements_continue_the_existing_goal(self):
        goal = '执行 wave03，汇总剩余样本。'
        ledger = [{'entry_kind': 'user', 'text': goal}]
        for command in ('恢复执行', '恢复任务', '接着跑'):
            with self.subTest(command=command):
                self.assertFalse(goal_anchor.is_substantive_goal(command))
                self.assertEqual(goal_anchor.continue_team_goal(command, ledger),
                                 goal_anchor._CONTINUE_GOAL_PREFIX + goal)

    def test_team_goal_stops_before_context_notice_and_historical_permission_boundary(self):
        goal = '修复登录并补齐测试。\n\n必须保留兼容性。'
        for boundary in ('上下文提示', '权限边界'):
            with self.subTest(boundary=boundary):
                content = ('【看板追问】\n<tower-team-context>\n'
                           '本轮用户原始总目标（最高优先级）：\n' + goal +
                           '\n\n' + boundary + '：上一轮曾被用户手动停止；本轮权限正常。'
                           '\n\n你的默认角色职责（基线参考）：协调\n</tower-team-context>')
                write_steps(self.transcript, [step('SYSTEM_MESSAGE', 0, content=content)])
                self.assertEqual(goal_anchor.extract_goals_from_antigravity_transcript(self.transcript), [goal])

    def test_strip_continue_goal_prefix(self):
        prefix = goal_anchor._CONTINUE_GOAL_PREFIX
        self.assertEqual(
            goal_anchor.strip_continue_goal_prefix(f'  {prefix}  重构登录认证并补全单测  '),
            '重构登录认证并补全单测',
        )
        self.assertEqual(goal_anchor.strip_continue_goal_prefix('  只修登录 bug  '), '只修登录 bug')
        self.assertEqual(goal_anchor.strip_continue_goal_prefix(f'前置说明：{prefix}保留'), f'前置说明：{prefix}保留')
        for empty in (prefix, f' {prefix} ', '', '   ', None, 123):
            self.assertEqual(goal_anchor.strip_continue_goal_prefix(empty), '')

    def test_resolve_effective_turn_goal(self):
        prefix = goal_anchor._CONTINUE_GOAL_PREFIX
        prefixed_goal = f'{prefix}修复登录重定向漏洞并补充测试'
        self.assertEqual(
            goal_anchor.resolve_effective_turn_goal('  只修登录 bug  ', prefixed_goal),
            '只修登录 bug',
        )
        self.assertEqual(
            goal_anchor.resolve_effective_turn_goal('测 B', prefixed_goal),
            '测 B',
        )
        self.assertEqual(
            goal_anchor.resolve_effective_turn_goal('按方案B做', prefixed_goal),
            '按方案B做（延续目标：修复登录重定向漏洞并补充测试）',
        )
        self.assertEqual(
            goal_anchor.resolve_effective_turn_goal('1. 选项 A 2. 认可', prefixed_goal),
            '1. 选项 A 2. 认可（延续目标：修复登录重定向漏洞并补充测试）',
        )
        for short_ack in ('确认', '按方案做', 'ok', 'LGTM!', '开始执行'):
            self.assertEqual(
                goal_anchor.resolve_effective_turn_goal(short_ack, prefixed_goal),
                '修复登录重定向漏洞并补充测试',
            )
            self.assertEqual(
                goal_anchor.resolve_effective_turn_goal(short_ack, '修复登录重定向漏洞'),
                '修复登录重定向漏洞',
            )
        for weak_goal in ('', '   ', None, prefix, '继续', f'{prefix}好的'):
            self.assertEqual(goal_anchor.resolve_effective_turn_goal('确认', weak_goal), '确认')
        self.assertEqual(goal_anchor.resolve_effective_turn_goal('', prefixed_goal), '修复登录重定向漏洞并补充测试')
        self.assertEqual(goal_anchor.resolve_effective_turn_goal(None, prefixed_goal), '修复登录重定向漏洞并补充测试')
        self.assertEqual(goal_anchor.resolve_effective_turn_goal(None, '继续'), '继续')
        self.assertEqual(goal_anchor.resolve_effective_turn_goal(123, None), '')

    def test_format_gate_turn_request(self):
        prefix = goal_anchor._CONTINUE_GOAL_PREFIX
        prefixed_goal = f'{prefix}修复登录重定向漏洞并补充测试'
        self.assertEqual(
            goal_anchor.format_gate_turn_request('  只修登录 bug  ', prefixed_goal),
            '只修登录 bug',
        )
        self.assertEqual(
            goal_anchor.format_gate_turn_request('1. 选项 A 2. 认可', prefixed_goal),
            '用户本轮拍板「1. 选项 A 2. 认可」；对应核心目标：修复登录重定向漏洞并补充测试',
        )
        self.assertEqual(
            goal_anchor.format_gate_turn_request('1. 选项 A 2. 认可', prefixed_goal, executed_delivery=True),
            '用户本轮拍板「1. 选项 A 2. 认可」并已触发实际编码/验证交付；对应核心目标：修复登录重定向漏洞并补充测试',
        )
        formatted = goal_anchor.format_gate_turn_request('确认', prefixed_goal)
        self.assertEqual(
            formatted,
            '用户本轮回复「确认」确认继续/执行以下目标：修复登录重定向漏洞并补充测试',
        )
        self.assertNotIn(prefix, formatted)
        self.assertEqual(
            goal_anchor.format_gate_turn_request('按方案做', prefixed_goal),
            '用户本轮回复「按方案做」确认继续/执行以下目标：修复登录重定向漏洞并补充测试',
        )
        for empty_turn in ('', '   ', None, 123):
            self.assertEqual(
                goal_anchor.format_gate_turn_request(empty_turn, prefixed_goal),
                '修复登录重定向漏洞并补充测试',
            )
        for weak_goal in ('', None, prefix, '好的', f'{prefix}确认'):
            self.assertEqual(goal_anchor.format_gate_turn_request('确认', weak_goal), '确认')
        self.assertEqual(goal_anchor.format_gate_turn_request('', ''), '')
        self.assertEqual(goal_anchor.format_gate_turn_request(None, None), '')

    def test_short_choice_approval_classification_and_goal_recovery(self):
        choices = (
            '1. 选项 A 2. 认可', '按方案B做', '选方案 2', '选项 A', '选 A',
            '选方案 B', '方案 B', '按方案 2 推进', '同意选项1', '1. A 2. 同意',
            '直接上方案B', '采用方案一', '按方案 A 执行',
        )
        for text in choices:
            self.assertTrue(goal_anchor.is_short_choice_approval(text), f'expected short choice: {text!r}')

        non_choices = (
            '确认', '认可', '按方案做', '测 B', '只修登录 bug', '查一下为什么慢',
            '耗时必须在30秒以内', '按方案B修复登录超时并在30秒内完成回测',
            '同意方案，开始写代码', '选 A 还是选 B', '方案 B 行吗？', '不要选方案 B',
            '筛选 B', '同意 PR 42', '方案', '按方案' + 'A' * 50, '', None, 123,
        )
        for text in non_choices:
            self.assertFalse(goal_anchor.is_short_choice_approval(text), f'expected non-choice: {text!r}')

        ledger = [
            {'entry_kind': 'user', 'text': '实现职级路由并必须实测通过'},
            {'entry_kind': 'user', 'text': '方案 B'},
            {'entry_kind': 'user', 'text': '确认'},
        ]
        continued = goal_anchor.continue_team_goal('1. 选项 A 2. 认可', ledger)
        self.assertTrue(continued.startswith(goal_anchor._CHOICE_GOAL_PREFIX))
        self.assertIn('1. 选项 A 2. 认可', continued)
        self.assertIn('实现职级路由并必须实测通过', continued)
        self.assertEqual(goal_anchor.strip_continue_goal_prefix(continued), '实现职级路由并必须实测通过')
        self.assertEqual(goal_anchor.continue_team_goal('测 B', ledger), '测 B')
        self.assertEqual(goal_anchor.continue_team_goal('1. 选项 A 2. 认可', []), '1. 选项 A 2. 认可')

        resolved = goal_anchor.resolve_effective_turn_goal('1. 选项 A 2. 认可', continued)
        self.assertIn('1. 选项 A 2. 认可', resolved)
        self.assertIn('实现职级路由并必须实测通过', resolved)
        self.assertEqual(goal_anchor.resolve_effective_turn_goal('1. 选项 A 2. 认可', ''), '1. 选项 A 2. 认可')

        delivered = goal_anchor.format_gate_turn_request('1. 选项 A 2. 认可', continued, executed_delivery=True)
        self.assertIn('1. 选项 A 2. 认可', delivered)
        self.assertIn('实现职级路由并必须实测通过', delivered)
        self.assertIn('交付', delivered)
        delivered_no_goal = goal_anchor.format_gate_turn_request('1. 选项 A 2. 认可', '', executed_delivery=True)
        self.assertIn('1. 选项 A 2. 认可', delivered_no_goal)
        self.assertIn('passed', delivered_no_goal)

    def test_extract_native_board_and_team_goals_with_budget(self):
        followup = '【看板追问】\n<session-board-request>req_anchor_01</session-board-request>\n'
        first = step('USER_INPUT', 0, 'USER_EXPLICIT', content='<USER_REQUEST>\n检查回放\n</USER_REQUEST>')
        write_steps(self.transcript, [
            first,
            step('SYSTEM_MESSAGE', 1, content='内部系统指令'),
            step('SYSTEM_MESSAGE', 2, content=followup + '验收刘佳会话'),
            step('SYSTEM_MESSAGE', 3, content=followup + '<tower-team-context>\n'
                 '本轮用户原始总目标（最高优先级）：\n保留具体约束\n\n第二段条件'
                 '\n\n你的默认角色职责（基线参考）：协调\n</tower-team-context>\n内部派单'),
            step('USER_INPUT', 4, 'USER_EXPLICIT', content='继续。'),
            {**first, 'step_index': 5},
        ])
        self.assertEqual(goal_anchor.extract_goals_from_antigravity_transcript(self.transcript),
                         ['检查回放', '验收刘佳会话', '保留具体约束\n\n第二段条件'])
        write_steps(self.transcript, [
            step('USER_INPUT', n, 'USER_EXPLICIT', content=str(n) + '验收' * 300) for n in range(6)
        ])
        goals = goal_anchor.extract_goals_from_antigravity_transcript(self.transcript)
        self.assertTrue(all('（中间省略）' in goal for goal in goals))
        self.assertEqual([goal[0] for goal in goals], list('02345'))

    def test_goal_recovery_skips_automatic_turns_and_cleans_human_attachments(self):
        human = ('<session-board-request>req_human</session-board-request>\n验证手机回放'
                 '\n<tower-async-watch-status>{"stdout_tail":"运行中"}</tower-async-watch-status>'
                 '\n<tower-async-watch-paused>{"remaining_wakeups":2}</tower-async-watch-paused>')
        automatic = (
            '禁止重复提交\n<tower-async-watch>{"remaining_wakeups":2}</tower-async-watch>',
            '执行巡检\n<tower-schedule-run job_id="job" run_id="run"></tower-schedule-run>',
            'Tower 发布终态回执已送达。继续处理',
            '<tower-worktree-status>签名通过</tower-worktree-status>\nTower 发布终态回执已送达。继续处理',
            '<tower-post-deploy-report request_id="req_report">只读回报</tower-post-deploy-report>',
        )
        followup = '【看板追问】\n'
        write_steps(self.transcript, [
            step('SYSTEM_MESSAGE', n, content=followup + text)
            for n, text in enumerate((human, *automatic))
        ])
        self.assertEqual(goal_anchor.extract_goals_from_antigravity_transcript(self.transcript), ['验证手机回放'])
        ledger = [{'entry_kind': 'user', 'text': text} for text in (human, *automatic)]
        ledger.append({'entry_kind': 'user', 'text': '返修清单', 'meta': {'gate_rework': True}})
        self.assertTrue(goal_anchor.continue_team_goal('继续', ledger).endswith('验证手机回放'))
        self.assertEqual(goal_anchor.continue_team_goal(automatic[0], ledger), '验证手机回放')
        self.assertEqual(goal_anchor.continue_team_goal(human, []), '验证手机回放')

    def test_threshold_cycle_and_existing_database(self):
        with sqlite3.connect(self.data / 'goal-anchors.sqlite3') as db:
            db.execute('CREATE TABLE goal_anchors(session_id TEXT PRIMARY KEY,last_reinjected_step INTEGER NOT NULL)')
            db.execute('INSERT INTO goal_anchors VALUES (?,?)', ('native', 1))
        prompt = goal_anchor.consume_high_watermark_prompt
        write_steps(self.transcript, [step('PLANNER_RESPONSE', 0, 'MODEL', input_tokens=419839)])
        self.assertIsNone(prompt(self.data, 'native', self.transcript))
        write_steps(self.transcript, [step('PLANNER_RESPONSE', 1, 'MODEL', input_tokens=419840)], 'a')
        self.assertIn('<tower-goal-snapshot>', prompt(self.data, 'native', self.transcript)['system_message'])
        self.assertIsNone(prompt(self.data, 'native', self.transcript))
        write_steps(self.transcript, [
            step('CHECKPOINT', 2), step('PLANNER_RESPONSE', 3, 'MODEL', input_tokens=420000),
        ], 'a')
        self.assertIsNotNone(prompt(self.data, 'native', self.transcript))
        self.assertIsNone(prompt(self.data, 'native', self.transcript))

    def test_unsnapshotted_compaction_retains_opening_and_tail_criteria(self):
        write_steps(self.transcript, [
            step('USER_INPUT', 0, 'USER_EXPLICIT', content='开篇总目标：刘佳会话闭环回测。'),
            step('PLANNER_RESPONSE', 1, 'MODEL', content='<tower-goal-snapshot>上一周期的旧快照</tower-goal-snapshot>'),
            step('CHECKPOINT', 2),
            *(step('USER_INPUT', i, 'USER_EXPLICIT', content=f'追问 {i}') for i in range(3, 11)),
            step('USER_INPUT', 11, 'USER_EXPLICIT', content='步骤说明' * 200 + '硬性验收：每条指标均须提交回放证据。'),
            step('CHECKPOINT', 12),
        ])
        payload = goal_anchor.consume_compaction_reinjection(self.data, 'native', self.transcript)
        message = payload['system_message']
        self.assertIn('开篇总目标：刘佳会话闭环回测。', message)
        self.assertIn('硬性验收：每条指标均须提交回放证据。', message)
        self.assertNotIn('追问 3', message)
        self.assertNotIn('上一周期的旧快照', message)

    def test_persisted_snapshot_survives_a_missing_transcript_line(self):
        write_steps(self.transcript, [
            step('PLANNER_RESPONSE', 0, 'MODEL', input_tokens=435200),
        ])
        self.assertIsNotNone(goal_anchor.consume_high_watermark_prompt(self.data, 'native', self.transcript))
        write_steps(self.transcript, [
            step('PLANNER_RESPONSE', 1, 'MODEL', content='<tower-goal-snapshot>仍需校验恢复证据</tower-goal-snapshot>'),
        ], 'a')
        goal_anchor.observe_goal_snapshot(self.data, 'native', self.transcript)
        write_steps(self.transcript, [
            step('USER_INPUT', 2, 'USER_EXPLICIT', content='加验用例 REC-01'),
            step('CHECKPOINT', 3),
        ])
        message = goal_anchor.consume_compaction_reinjection(self.data, 'native', self.transcript)['system_message']
        self.assertIn('仍需校验恢复证据', message)
        self.assertIn('加验用例 REC-01', message)

    def test_context_is_current_model_step_and_after_handles_incremental_read(self):
        write_steps(self.transcript, [
            step('PLANNER_RESPONSE', 1, 'MODEL', input_tokens=5000, cache_read_tokens=510000),
            step('CHECKPOINT', 2, input_tokens=6000, cache_read_tokens=510000),
            step('CHECKPOINT', 3),
        ])
        state = {}
        items, offset = antigravity_sessions.read_messages(self.transcript, state=state, include_compactions=True)
        self.assertIsNone(items[-1]['compaction_meta']['after_tokens'])
        info = antigravity_sessions.context_and_compaction_info(self.transcript)
        self.assertEqual((info['context_tokens'], info['context_limit'], info['compaction_count']), (515000, 512000, 2))
        self.assertEqual((info['last_compaction_step'], info['last_compaction_at']), (3, '2026-12-02T03:00:03Z'))
        write_steps(self.transcript, [
            step('PLANNER_RESPONSE', 4, 'MODEL', input_tokens=25000, cache_read_tokens=1000),
            step('PLANNER_RESPONSE', 5, 'MODEL', input_tokens=26000, cache_read_tokens=2000),
            step('PLANNER_RESPONSE', 6, input_tokens=90000),
        ], 'a')
        antigravity_sessions.read_messages(self.transcript, offset, state=state, include_compactions=True)
        self.assertEqual(items[-1]['compaction_meta']['after_tokens'], 26000)
        info = antigravity_sessions.context_and_compaction_info(self.transcript)
        self.assertEqual(info['context_tokens'], 28000)
        self.assertEqual([(x['before_tokens'], x['after_tokens']) for x in info['compactions']],
                         [(516000, 26000), (515000, 26000)])

    def test_reinjection_once_per_step_uses_pre_compaction_goals(self):
        write_steps(self.transcript, [
            step('USER_INPUT', 0, 'USER_EXPLICIT', content='验收刘佳会话'),
            step('CHECKPOINT', 1),
            step('USER_INPUT', 2, 'USER_EXPLICIT', content='提交完整回放报告'),
        ])
        consume = goal_anchor.consume_compaction_reinjection
        old = consume(self.data, 'session', self.transcript)
        self.assertIn('验收刘佳会话', old['system_message'])
        self.assertNotIn('提交完整回放报告', old['system_message'])
        self.assertIsNone(consume(self.data, 'session', self.transcript))
        write_steps(self.transcript, [step('CHECKPOINT', 3)], 'a')
        self.assertIn('提交完整回放报告', consume(self.data, 'session', self.transcript)['system_message'])
        self.assertIsNone(consume(self.data, 'session', self.transcript))


class GoalAnchorHookTests(unittest.TestCase):
    setUp = agy_http.AntigravityHttpTests.setUp
    hook = agy_http.AntigravityHttpTests.hook
    browser = agy_http.AntigravityHttpTests.browser

    def test_high_watermark_to_snapshot_recovery_through_http(self):
        gemini = self.root / 'gemini'
        transcript = gemini / 'antigravity' / 'brain' / self.native / '.system_generated/logs/transcript.jsonl'
        transcript.parent.mkdir(parents=True)
        write_steps(transcript, [
            step('USER_INPUT', 0, 'USER_EXPLICIT', content='旧指令：使用方案 A'),
            step('PLANNER_RESPONSE', 1, 'MODEL', input_tokens=435200, content='正在回测'),
        ])
        with patch.object(antigravity_sessions, 'GEMINI_HOME', gemini):
            first = self.hook('PreInvocation', transcriptPath=str(transcript))
            self.assertIn('800 字', first['output']['injectSteps'][0]['systemMessage']['systemMessage'])
            write_steps(transcript, [
                step('PLANNER_RESPONSE', 2, 'MODEL',
                     content='可见答复\n\n<tower-goal-snapshot>现场：方案 A 已推翻</tower-goal-snapshot>'),
            ], 'a')
            self.hook('PostInvocation', transcriptPath=str(transcript))
            db_path = self.data / 'goal-anchors.sqlite3'
            with sqlite3.connect(db_path) as db:
                self.assertEqual(db.execute('SELECT snapshot_step,snapshot_compaction_count FROM goal_snapshots').fetchone(),
                                 (2, 0))
            write_steps(transcript, [
                step('SYSTEM_MESSAGE', 3, content='【看板追问】\n增加刘佳的断点恢复回测'),
                step('CHECKPOINT', 4),
                step('PLANNER_RESPONSE', 5, 'MODEL', input_tokens=26000, content='继续执行'),
            ], 'a')
            recovered = self.hook('PreInvocation', transcriptPath=str(transcript))
            message = recovered['output']['injectSteps'][0]['systemMessage']['systemMessage']
            self.assertIn('现场：方案 A 已推翻', message)
            self.assertIn('增加刘佳的断点恢复回测', message)
            self.assertNotIn('旧指令：使用方案 A', message)
            _, rendered = self.browser('GET', f"/api/sessions/{first['session_id']}/messages")
            self.assertIn('可见答复', [msg['text'] for msg in rendered['messages']])
            self.assertNotIn('tower-goal-snapshot', json.dumps(rendered))

    def test_archive_only_when_bridge_confirms_the_same_checkpoint(self):
        from tatai.core import archive_bridge
        gemini = self.root / 'gemini'
        transcript = gemini / 'antigravity' / 'brain' / self.native / '.system_generated/logs/transcript.jsonl'
        transcript.parent.mkdir(parents=True)
        write_steps(transcript, [
            step('USER_INPUT', 0, 'USER_EXPLICIT', content='旧原文目标'),
            step('CHECKPOINT', 1),
            step('PLANNER_RESPONSE', 2, 'MODEL', input_tokens=26000, content='继续执行'),
        ])
        policy = {'ok': True, 'output': {'goal_archive_step': 1,
                                        'hookSpecificOutput': {'additionalContext': '档案中已同步的现场验收项'}}}
        with patch.object(antigravity_sessions, 'GEMINI_HOME', gemini), \
                patch.dict('os.environ', {'LARKAI_HOOK_BRIDGE_DISABLED': '0'}), \
                patch.object(archive_bridge, '_post_json', return_value=policy) as rpc:
            hook = self.hook('PreInvocation', transcriptPath=str(transcript))
            self.assertEqual(rpc.call_args.args[1]['goal_recovery']['checkpoint_step'], 1)
            self.assertIn('档案中已同步的现场验收项', json.dumps(hook, ensure_ascii=False))
            self.assertNotIn('旧原文目标', json.dumps(hook, ensure_ascii=False))
            write_steps(transcript, [step('CHECKPOINT', 3)], 'a')
            hook = self.hook('PreInvocation', transcriptPath=str(transcript))
            self.assertIn('旧原文目标', json.dumps(hook, ensure_ascii=False))

    def test_preinvocation_combines_delta_and_anchor_and_publishes_timeline(self):
        gemini = self.root / 'gemini'
        transcript = gemini / 'antigravity' / 'brain' / self.native / '.system_generated/logs/transcript.jsonl'
        transcript.parent.mkdir(parents=True)
        write_steps(transcript, [
            step('USER_INPUT', 0, 'USER_EXPLICIT', content='验收刘佳会话'),
            step('CHECKPOINT', 1, input_tokens=516000),
            step('PLANNER_RESPONSE', 2, 'MODEL', input_tokens=26000, content='继续回测'),
        ])
        delta = {'system_message': 'CLI 增量', 'user_markdown': 'CLI 提示'}
        with patch.object(antigravity_sessions, 'GEMINI_HOME', gemini), \
                patch.object(cli_continuations, 'consume_unsynced_for_app', side_effect=[delta, None]):
            hook = self.hook('PreInvocation', transcriptPath=str(transcript))
            context = hook['output']['injectSteps'][0]['systemMessage']
            self.assertIn('CLI 增量', context['systemMessage'])
            self.assertIn('验收刘佳会话', context['systemMessage'])
            self.assertNotIn('metadata', context)
            self.assertNotIn('injectSteps', self.hook('PreInvocation', transcriptPath=str(transcript))['output'])

            sync_antigravity_sessions(self.board, gemini_home=gemini)
            sid = hook['session_id']
            _, sessions = self.browser('GET', '/api/sessions')
            row = next(x for x in sessions['sessions'] if x['session_id'] == sid)
            self.assertEqual((row['context_tokens'], row['compaction_count']), (26000, 1))
            _, transcript_response = self.browser('GET', f'/api/sessions/{sid}/messages')
            messages = transcript_response['messages']
            self.assertEqual([m['role'] for m in messages], ['user', 'system', 'assistant'])
            self.assertEqual(messages[1]['kind'], 'compaction')
            self.assertEqual(messages[1]['compaction_meta']['after_tokens'], 26000)

            self.hook('Stop', transcriptPath=str(transcript), lastAssistantMessage='继续回测')
            self.board.mark_read(sid)
            write_steps(transcript, [step('CHECKPOINT', 3, input_tokens=26000)], 'a')
            sync_antigravity_sessions(self.board, gemini_home=gemini)
            _, sessions = self.browser('GET', '/api/sessions')
            row = next(x for x in sessions['sessions'] if x['session_id'] == sid)
            self.assertEqual(row['compaction_count'], 2)
            self.assertFalse(row['unread'])
