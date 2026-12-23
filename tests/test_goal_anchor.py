import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

import antigravity_sessions
import cli_continuations
import tests.test_antigravity_http as agy_http
from tatai.core import goal_anchor, goal_ledger, teams
from tatai.core.watchers import sync_antigravity_sessions


def write_steps(path, steps, mode='w'):
    with path.open(mode, encoding='utf-8') as stream:
        for step in steps:
            stream.write(json.dumps(step, ensure_ascii=False) + '\n')


def step(kind, index, source='SYSTEM', **fields):
    return dict(type=kind, step_index=index, source=source,
                created_at=f'2026-12-02T03:00:{index:02d}Z', **fields)


class GoalAnchorTests(unittest.TestCase):
    def test_direct_watch_cleanup_inline_and_truncated(self):
        for suffix in (
            '<tower-async-watch-status>机器快照</tower-async-watch-status>',
            '<tower-async-watch-status>截断快照',
            '<tower-async-watch-status',
            '<tower-async-watch-paused>暂停快照',
        ):
            with self.subTest(suffix=suffix):
                self.assertEqual(teams.strip_async_watch_context('继续推进 ' + suffix), '继续推进')
                self.assertEqual(teams.strip_async_watch_context(suffix), '')
        paused = '<tower-async-watch-paused>暂停快照</tower-async-watch-paused>'
        self.assertEqual(teams.strip_async_watch_context(paused, keep_paused=True), paused)
        self.assertEqual(teams.strip_async_watch_context('<tower-async-watch-paused>截断', keep_paused=True),
                         '<tower-async-watch-paused>截断')


    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.transcript = Path(temp.name) / 'transcript.jsonl'

    def test_goal_attachment_cleanup_and_query_fallback(self):
        original = '按第一性原理分 3 步根治'
        queries = ('总结下任务进展', '最新进展如何了')
        entries = [{'entry_kind': 'user', 'text': text} for text in (original, *queries)]
        for attachment in (
            '<tower-async-watch-status>机器快照</tower-async-watch-status>',
            '<tower-async-watch-status>截断快照',
            '<tower-async-watch-paused>暂停快照',
            '<tower-schedule-run run_id="schedule_srun_1">截断任务',
        ):
            with self.subTest(attachment=attachment):
                self.assertEqual(goal_anchor.clean_goal_text(f'{original}\n{attachment}'), original)
                self.assertEqual(goal_anchor.clean_goal_text(attachment), '')
                self.assertEqual(goal_anchor.resolve_effective_turn_goal(attachment, original), original)
                self.assertEqual(goal_anchor.format_gate_turn_request(attachment, original), original)
                self.assertEqual(goal_anchor.continue_team_goal(attachment, []), '')
        self.assertEqual(goal_anchor.resolve_effective_turn_goal(
            '推进', original + '\n<tower-async-watch-status>截断快照'), original)
        self.assertTrue(goal_anchor.continue_team_goal('推进', entries).endswith(original))
        self.assertTrue(goal_anchor.continue_team_goal('推进', entries[1:]).endswith(queries[-1]))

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

    def test_goal_continuation_skips_automatic_turns_and_cleans_human_attachments(self):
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
        ledger = [{'entry_kind': 'user', 'text': text} for text in (human, *automatic)]
        ledger.append({'entry_kind': 'user', 'text': '返修清单', 'meta': {'gate_rework': True}})
        self.assertTrue(goal_anchor.continue_team_goal('继续', ledger).endswith('验证手机回放'))
        self.assertEqual(goal_anchor.continue_team_goal(automatic[0], ledger), '验证手机回放')
        self.assertEqual(goal_anchor.continue_team_goal(human, []), '验证手机回放')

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


class GoalAnchorHookTests(unittest.TestCase):
    setUp = agy_http.AntigravityHttpTests.setUp
    hook = agy_http.AntigravityHttpTests.hook
    browser = agy_http.AntigravityHttpTests.browser

    def test_board_queue_and_native_hook_share_request_id(self):
        with patch.object(goal_ledger, 'schedule_distill') as schedule:
            initial = self.hook('PreInvocation', invocationNum=1, turnId='opening')
            sid = initial['session_id']
            request_id = 'req_goal_queue'
            text = '补测中途断点恢复'
            with patch('tatai.web.handlers.followups.read_transcript', return_value={
                'messages': [{'role': 'assistant', 'text': '上一轮已覆盖启动流程'}],
            }):
                status, response = self.browser('POST', f'/api/sessions/{sid}/followup', {
                    'prompt': text, 'client_request_id': request_id,
                })
            self.assertEqual(status, 202)
            self.assertTrue(response['queued'])
            pending = goal_ledger.get_session_ledger(sid)['pending_messages']
            self.assertEqual([(row['text'], row['source']) for row in pending],
                             [('实现新特性', 'hook'), (text, 'board')])
            self.assertEqual(pending[-1]['assistant_context'], '上一轮已覆盖启动流程')
            emitted = self.hook('PreInvocation', turnId='queued', lastUserInput=(
                f'<USER_REQUEST><session-board-request>{request_id}</session-board-request>\n'
                f'【看板追问】\n{text}</USER_REQUEST>'
            ))
            self.assertNotIn('injectSteps', emitted['output'])
            self.assertEqual(goal_ledger.get_session_ledger(sid)['pending_messages'], pending)
            self.assertTrue(all(call.kwargs['cwd'] == str(self.workspace) for call in schedule.call_args_list))

    def test_native_repeated_hook_keeps_later_input_in_same_host_turn(self):
        first = '最初要求' + '甲' * 17000
        second = '同一轮里的补充要求'
        with patch.object(goal_ledger, 'schedule_distill'):
            for text in (first, first, second):
                hook = self.hook('PreInvocation', turnId='shared',
                                 lastUserInput=f'<USER_REQUEST>{text}</USER_REQUEST>')
                self.assertNotIn('injectSteps', hook['output'])
        pending = goal_ledger.get_session_ledger(hook['session_id'])['pending_messages']
        self.assertEqual([row['text'] for row in pending], [first, second])

    def test_compaction_reinjects_ledgers_and_keeps_historical_timeline(self):
        gemini = self.root / 'gemini'
        transcript = gemini / 'antigravity' / 'brain' / self.native / '.system_generated/logs/transcript.jsonl'
        transcript.parent.mkdir(parents=True)
        write_steps(transcript, [
            step('USER_INPUT', 0, 'USER_EXPLICIT', content='验收刘佳会话'),
            step('PLANNER_RESPONSE', 1, 'MODEL', input_tokens=516000, content=(
                '可见答复\n<tower-goal-snapshot>历史快照</tower-goal-snapshot>'
            )),
        ])
        delta = {'system_message': 'CLI 增量'}
        with patch.object(antigravity_sessions, 'GEMINI_HOME', gemini):
            with (patch.object(goal_ledger, 'schedule_distill'),
                  patch.object(cli_continuations, 'consume_unsynced_for_app', return_value=delta)):
                hook = self.hook('PreInvocation', transcriptPath=str(transcript), turnId='opening',
                                 lastUserInput='<USER_REQUEST>验收刘佳会话</USER_REQUEST>')
            sid = hook['session_id']
            context = hook['output']['injectSteps'][0]['systemMessage']
            self.assertIn('CLI 增量', context['systemMessage'])
            self.assertNotIn('验收刘佳会话', context['systemMessage'])
            self.assertNotIn('metadata', context)

            ledger = goal_ledger.catch_up_sync(sid, distiller=lambda _: {
                'north_stars': [{'item_key': 'goal', 'text': '验收刘佳会话'}],
                'constraints': [], 'subtasks': [],
            })
            self.assertEqual(ledger['distilled_seq'], ledger['last_raw_seq'])
            with patch.object(goal_ledger, 'schedule_distill'):
                def preinvoke(**kwargs):
                    return self.hook('PreInvocation', transcriptPath=str(transcript), **kwargs)['output']

                updated = preinvoke(lastUserInput='')
                self.assertIn('验收刘佳会话', updated['injectSteps'][0]['systemMessage']['systemMessage'])
                self.assertNotIn('injectSteps', preinvoke(lastUserInput=''))

                edited_goal = '验收刘佳会话及回测结果'
                goal_ledger.edit_item(sid, 'goal', edited_goal)
                edited = preinvoke(lastUserInput='')
                self.assertIn(edited_goal, edited['injectSteps'][0]['systemMessage']['systemMessage'])
                self.assertNotIn('injectSteps', preinvoke(lastUserInput=''))

                pending_texts = ['补测重启恢复' + '甲' * 17000, '补测跨设备同步']
                for index, text in enumerate(pending_texts):
                    output = preinvoke(turnId=f'pending-{index}', lastUserInput=f'<USER_REQUEST>{text}</USER_REQUEST>')
                    self.assertNotIn('injectSteps', output)
                repeated = self.hook('PreInvocation', transcriptPath=str(transcript), lastUserInput='')
                self.assertNotIn('injectSteps', repeated['output'])
                write_steps(transcript, [
                    step('CHECKPOINT', 2),
                    step('PLANNER_RESPONSE', 3, 'MODEL', input_tokens=26000, content='继续回测'),
                ], 'a')
                recovered = self.hook('PreInvocation', transcriptPath=str(transcript), lastUserInput='')
                message = recovered['output']['injectSteps'][0]['systemMessage']['systemMessage']
                self.assertIn(edited_goal, message)
                self.assertTrue(all(text in message for text in pending_texts))
                self.assertLess(message.index(pending_texts[0]), message.index(pending_texts[1]))
                repeated = self.hook('PreInvocation', transcriptPath=str(transcript), lastUserInput='')
                self.assertNotIn('injectSteps', repeated['output'])

            sync_antigravity_sessions(self.board, gemini_home=gemini)
            _, sessions = self.browser('GET', '/api/sessions')
            row = next(x for x in sessions['sessions'] if x['session_id'] == sid)
            self.assertEqual((row['context_tokens'], row['compaction_count']), (26000, 1))
            _, rendered = self.browser('GET', f'/api/sessions/{sid}/messages')
            self.assertIn('可见答复', [msg['text'] for msg in rendered['messages']])
            self.assertTrue(any(msg.get('kind') == 'compaction' for msg in rendered['messages']))
            self.assertNotIn('tower-goal-snapshot', json.dumps(rendered))


if __name__ == '__main__':
    unittest.main()
