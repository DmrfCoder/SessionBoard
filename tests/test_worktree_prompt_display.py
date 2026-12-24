import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import antigravity_sessions
import claude_sessions

from tatai.core import prompts, session_search, transcripts, worktree_guard
from tatai.core.prompts import clean_automatic_title, editable_prompt, presented_prompt, strip_prompt_prefixes, with_reply_language
from tatai.hosts.codex.transcript import rollout_title
from tatai.web.handlers.worktree import antigravity_worktree_prompt, main_readonly_prompt, worktree_deploy_prompt


RECORD = {
    'managed_by_tower': True,
    'worktree_path': '/example/isolated checkout',
    'repo_root': '/example/main',
    'branch_name': 'tower/task',
    'meta': {},
}
WORKSPACE = f"请在工作目录 {RECORD['worktree_path']} 下处理以下任务：\n\n"
USER_TEXT = '修改筛选交互\n\n保留历史选择'
HISTORICAL_NOTICE = (
    '当前会话在 Tower 托管的 Worktree 中。只能在隔离目录开发和验证。'
    '严禁在隔离副本直接覆盖安装、发布或生产部署。请先完成本轮并合回主干，'
    '部署由 Tower 在合回后基于主仓目录接力。'
)
HISTORICAL_LEGACY_GUIDANCE = (
    '若用户本轮明确要求部署、发布或安装，在完成隔离区修改与验证后，'
    '请在最终回复末尾单独一行附上 <tower-deploy-after-merge>部署要求摘要</tower-deploy-after-merge>。'
    '使用实际部署目标和要求替换摘要，未获授权时不要添加这个标签。'
)
HISTORICAL_GUIDANCE = HISTORICAL_LEGACY_GUIDANCE + (
    '摘要仅写主干部署与基础健康核验。长耗时评测、业务验收与多轮迭代留给原隔离会话。'
    '若发布完成后需唤醒本隔离会话继续验收或迭代，请改用 '
    '<tower-deploy-after-merge continue="true">部署要求摘要</tower-deploy-after-merge>。'
)
HISTORICAL_CONSTRAINT = HISTORICAL_NOTICE + HISTORICAL_GUIDANCE
PREVIOUS_DELIVERY_OPTIONS = (
    '结合对话上下文自主决定本轮是否交付。纯问答、调研、Demo 预览、未验收、等待用户确认或用户要求暂缓时，'
    '请省略所有交接标签，改动会暂留隔离分支。每轮最多输出一种交接标签。'
    '代码已完成并验证、适合合回但暂不部署时，在最终回复末尾单独一行附上 '
    '<tower-merge-to-main />，Tower 仅合回主干。'
)
PREVIOUS_DEPLOY_DETAILS = (
    '标签摘要仅写主干部署目标与基础健康核验。若部署后仍需唤醒原隔离会话继续验收或迭代，请改用 '
    '<tower-deploy-after-merge continue="true">部署要求摘要</tower-deploy-after-merge>。'
)
PREVIOUS_CONTEXT_RECEIPT = (
    '交接时只需简述隔离区验证。部署提交后仍在等待结果，请勿宣称已上线。'
    'Tower 会在主干部署结束并取得真实回执后自动唤醒本会话，由你输出最终验收回复。'
)


class WorktreePromptDisplayTest(unittest.TestCase):
    def test_previous_delivery_guidance_upgrades_in_cli_and_desktop_prompts(self):
        for automatic, old_intro, old_deploy in (
            (True, '本会话已授权你自主决定何时合回主干与部署。',
             '代码已完成并验证、符合用户意图且适合上线时，无需询问是否部署，在最终回复末尾单独一行附上 '
             '<tower-deploy-after-merge>部署要求摘要</tower-deploy-after-merge>。'),
            (False, '本会话已授权你自主决定何时合回主干，自动部署已关闭。',
             '若用户本轮明确要求基于当前代码仓部署、发包或覆盖安装，在完成隔离区修改与验证后，'
             '请在最终回复末尾单独一行附上 <tower-deploy-after-merge>部署要求摘要</tower-deploy-after-merge>。'
             '使用实际部署目标和要求替换摘要，未获授权时不要添加这个标签。'),
        ):
            old_guidance = old_intro + PREVIOUS_DELIVERY_OPTIONS + old_deploy + PREVIOUS_DEPLOY_DETAILS
            previous = worktree_guard.WORKTREE_DEPLOY_NOTICE + old_guidance + '\n\n' + USER_TEXT
            for transport in (worktree_deploy_prompt, antigravity_worktree_prompt):
                with self.subTest(automatic=automatic, transport=transport.__name__):
                    old_prompt = previous
                    if transport is antigravity_worktree_prompt:
                        old_prompt = (
                            '<tower-worktree-context>\n'
                            + old_guidance + PREVIOUS_CONTEXT_RECEIPT
                            + '\n</tower-worktree-context>\n\n' + previous
                        )
                    self.assertEqual(presented_prompt(old_prompt)[0], USER_TEXT)
                    upgraded = transport(old_prompt, RECORD, allow_auto_merge=True, allow_auto_deploy=automatic)
                    expected_blocks = 2 if transport is antigravity_worktree_prompt else 1
                    self.assertEqual(upgraded.count('收到拒绝后不要等待部署回执'), expected_blocks)
                    self.assertEqual(upgraded.count(old_intro), expected_blocks)
                    self.assertNotIn(old_guidance + PREVIOUS_CONTEXT_RECEIPT, upgraded)
                    self.assertEqual(presented_prompt(upgraded)[0], USER_TEXT)

    def test_host_injections_keep_model_constraints_and_display_user_text(self):
        deployment = worktree_guard.WORKTREE_AUTO_DEPLOY_CONSTRAINT + '\n\n'
        for transport, prompt, expected in (
            ('Antigravity desktop new', antigravity_worktree_prompt(WORKSPACE + USER_TEXT, RECORD),
             deployment + WORKSPACE + USER_TEXT),
            ('Antigravity desktop follow-up', antigravity_worktree_prompt(USER_TEXT, RECORD), deployment + USER_TEXT),
            ('Codex/Claude/Antigravity CLI', worktree_deploy_prompt(USER_TEXT, RECORD), deployment + USER_TEXT),
            ('main checkout readonly', main_readonly_prompt(USER_TEXT),
             worktree_guard.MAIN_READONLY_REASON + '。\n\n' + USER_TEXT),
        ):
            with self.subTest(transport=transport):
                if transport.startswith('Antigravity desktop'):
                    context = worktree_guard.build_worktree_prompt_context(
                        RECORD['worktree_path'], RECORD['repo_root'], RECORD['branch_name'], auto_deploy=True)
                    expected = context + '\n\n' + expected
                self.assertEqual(prompt, expected)
                self.assertEqual(presented_prompt(prompt), (USER_TEXT, None, None, []))
                self.assertEqual(editable_prompt(prompt), USER_TEXT)
                self.assertEqual(editable_prompt(prompt, keep_worktree_context=True), prompt)

    def test_auto_deploy_guidance_is_replaced_when_turn_or_session_policy_changes(self):
        enabled = antigravity_worktree_prompt(USER_TEXT, RECORD)
        for record, kwargs, hold_only in (
            (RECORD, {'allow_auto_deploy': False}, True),
            ({**RECORD, 'meta': {'auto_merge_on_complete': False}}, {}, True),
            ({**RECORD, 'meta': {'auto_deploy_after_merge': False}}, {}, False),
            (RECORD, {'allow_auto_merge': True, 'allow_auto_deploy': False}, False),
        ):
            with self.subTest(record=record, kwargs=kwargs):
                disabled = antigravity_worktree_prompt(enabled, record, **kwargs)
                constraint, guidance = (
                    (worktree_guard.WORKTREE_HOLD_ONLY_CONSTRAINT, worktree_guard.HOLD_ONLY_HANDOFF_GUIDANCE)
                    if hold_only else
                    (worktree_guard.WORKTREE_MERGE_ONLY_CONSTRAINT, worktree_guard._CONTEXT_DEPLOY_HANDOFF_GUIDANCE)
                )
                self.assertNotIn(worktree_guard.AUTO_DEPLOY_HANDOFF_GUIDANCE, disabled)
                self.assertEqual(disabled.count(constraint), 1)
                context, _, rest = disabled.partition('</tower-worktree-context>')
                self.assertEqual(context.count(guidance), 1)
                self.assertEqual(rest.count(constraint), 1)
                self.assertEqual(presented_prompt(disabled)[0], USER_TEXT)
                self.assertEqual(antigravity_worktree_prompt(disabled, RECORD), enabled)
                merge_only = antigravity_worktree_prompt(disabled, RECORD, allow_auto_merge=True, allow_auto_deploy=False)
                self.assertEqual(antigravity_worktree_prompt(merge_only, record, **kwargs), disabled)
                cli = worktree_deploy_prompt(worktree_deploy_prompt(USER_TEXT, RECORD), record, **kwargs)
                self.assertEqual(cli, constraint + '\n\n' + USER_TEXT)
                self.assertEqual(presented_prompt(cli)[0], USER_TEXT)

    def test_visual_guidance_is_hidden_with_language_references_images_and_quote(self):
        sid = '01234567-89ab-4cde-8123-0123456789ab'
        path = Path('/example/uploads') / sid / ('A' * 24 + '.png')
        quote = {'role': 'assistant', 'text': '旧回复', 'timestamp': None, 'phase': None}
        question = prompts.quoted_followup(prompts.image_prompt(USER_TEXT, [path]), quote)
        refs = prompts.SESSION_REFS_START + '引用历史' + prompts.SESSION_REFS_END
        images = [{'url': f'/api/sessions/{sid}/uploads/{path.name}', 'alt': '图片 1'}]
        for wrapped in (
            prompts.with_visual_guidance(with_reply_language(question), host='claude'),
            with_reply_language(prompts.with_visual_guidance(question, host='claude')),
        ):
            with self.subTest(wrapped=wrapped), patch.object(prompts, 'uploaded_image_path', return_value=path):
                self.assertEqual(prompts.with_visual_guidance(wrapped, host='codex'), wrapped)
                raw = worktree_deploy_prompt(
                    WORKSPACE + prompts.append_referenced_sessions_prompt(prompts.with_reply_style(wrapped), refs),
                    RECORD,
                )
                self.assertEqual(presented_prompt(raw), (USER_TEXT, quote, None, images))
                self.assertEqual(editable_prompt(raw), USER_TEXT)
                self.assertEqual(clean_automatic_title(raw), USER_TEXT)
                self.assertNotIn(prompts.VISUAL_GUIDANCE_START, editable_prompt(raw, keep_worktree_context=True))
                self.assertNotIn(prompts.REPLY_STYLE_START, editable_prompt(raw, keep_worktree_context=True))
        clipped = with_reply_language(USER_TEXT) + '\n\n' + prompts.VISUAL_GUIDANCE_START + '图示能…'
        self.assertEqual(clean_automatic_title(clipped), USER_TEXT)

    def test_reply_style_is_idempotent_and_hidden_from_automatic_titles(self):
        base = prompts.with_visual_guidance(with_reply_language(USER_TEXT))
        raw = prompts.with_reply_style(base)
        self.assertEqual(prompts.with_reply_style(raw), raw)
        self.assertEqual(raw.count(prompts.REPLY_STYLE_START), 1)
        self.assertIn(prompts.USER_REPLY_STYLE_RULE, raw)
        self.assertEqual(prompts.strip_reply_style(raw), base)
        self.assertEqual(clean_automatic_title(raw), USER_TEXT)
        style_at = raw.index(prompts.REPLY_STYLE_START)
        for end in range(style_at + 1, len(raw)):
            with self.subTest(end=end):
                self.assertEqual(clean_automatic_title(raw[:end] + '…'), USER_TEXT)
        flat = ' '.join(prompts.with_reply_style(USER_TEXT).split())
        flat_end = flat.index(prompts.REPLY_STYLE_START) + len('<tower-reply')
        self.assertEqual(clean_automatic_title(flat[:flat_end] + '...'), ' '.join(USER_TEXT.split()))

    def test_first_turn_guidance_is_hidden_even_when_the_title_is_truncated(self):
        annotated = prompts.with_visual_guidance(USER_TEXT)
        raw = prompts.with_reply_style(annotated)
        self.assertEqual(prompts.strip_visual_guidance(raw), prompts.with_reply_style(USER_TEXT))
        self.assertEqual(prompts.presented_prompt(raw)[0], USER_TEXT)
        marker_at = annotated.index(prompts.VISUAL_GUIDANCE_START)
        for end in range(marker_at + 1, len(annotated)):
            with self.subTest(end=end):
                self.assertEqual(clean_automatic_title(raw[:end] + '…'), USER_TEXT)

    def test_historical_constraints_and_confirmation_wrapper(self):
        legacy = worktree_guard.WORKTREE_DEPLOY_NOTICE + '\r\n\r\n'
        readonly = worktree_guard.MAIN_READONLY_REASON + '\r\n'
        confirmation = ('请先理解并复述下面的用户需求\n<待确认的用户需求>\n'
                        + with_reply_language(USER_TEXT) + '\n</待确认的用户需求>')
        self.assertEqual(presented_prompt('  \n' + readonly + legacy + legacy + WORKSPACE + confirmation),
                         (USER_TEXT, None, 'preview', []))

    def test_status_and_both_handoff_guides_are_stripped_from_display_titles_and_search(self):
        status = worktree_guard.build_worktree_status_block(['第 54 批 settled', '提交 abc123', '核验通过'])
        for guidance in ('', worktree_guard.LEGACY_DEPLOY_HANDOFF_GUIDANCE, worktree_guard.DEPLOY_HANDOFF_GUIDANCE):
            with self.subTest(guidance=guidance):
                deploy_prefix = worktree_guard.WORKTREE_DEPLOY_NOTICE + guidance + '\r\n\r\n'
                raw = f'{deploy_prefix}{WORKSPACE}{status}\n\n{USER_TEXT}'
                self.assertEqual(strip_prompt_prefixes(raw), USER_TEXT)
                self.assertEqual(presented_prompt(raw), (USER_TEXT, None, None, []))
                self.assertEqual(clean_automatic_title(raw), USER_TEXT)
                self.assertEqual(clean_automatic_title(deploy_prefix.rstrip()), '')
                self.assertEqual(session_search._index_message({'role': 'user', 'text': raw}).text,
                                 ' '.join(USER_TEXT.split()))
        flat = ' '.join((status + '\n\n' + USER_TEXT).split())
        self.assertEqual(clean_automatic_title(flat), ' '.join(USER_TEXT.split()))
        self.assertEqual(clean_automatic_title(status[:48] + '…'), '')
        self.assertEqual(clean_automatic_title(flat[:48] + '…'), '')
        self.assertEqual(session_search._index_message({'role': 'assistant', 'text': status + '\n已复核'}).text,
                         '已复核')

    def test_merge_handoff_is_hidden_in_projected_assistant_messages_and_search(self):
        tag = f'<{worktree_guard.MERGE_HANDOFF_TAG}>已跑相关测试</{worktree_guard.MERGE_HANDOFF_TAG}>'
        raw_reply = f'已验证。\n\n{tag}'
        quoted_reply = f'例如：\n{tag}'
        cancel = '<tower-cancel-deploy-callback batch_seq="1" />'
        dual_replies = [f'已验证。\n{first}\n{second}' for first, second in ((tag, cancel), (cancel, tag))]
        messages = [
            {'role': 'assistant', 'text': raw_reply},
            {'role': 'assistant', 'text': quoted_reply},
            {'role': 'user', 'text': f'请解释 {tag}'},
            *({'role': 'assistant', 'text': reply} for reply in dual_replies),
        ]
        with patch.object(transcripts, '_read_session_transcript', return_value={'messages': messages}), \
                patch.object(transcripts, '_with_worktree_conflict_messages', side_effect=lambda _b, _s, result: result), \
                patch.object(transcripts, 'with_system_trigger_messages', side_effect=lambda _b, _s, result: result), \
                patch('tatai.web.handlers.worktree.deployment_records', return_value={}):
            projected = transcripts._read_projected_transcript(
                SimpleNamespace(), 'example', set(), None, ledger_only=False,
                include_question_cards=False, copy_result=True,
            )
        self.assertEqual([message['text'] for message in projected['messages']],
                         ['已验证。', quoted_reply, f'请解释 {tag}', '已验证。', '已验证。'])
        self.assertEqual(messages[0]['text'], raw_reply)
        self.assertEqual([message['text'] for message in messages[-2:]], dual_replies)
        self.assertEqual(session_search._index_message(messages[0]).text, '已验证。')
        self.assertEqual(session_search._index_message(messages[2]).text, f'请解释 {tag}')

    def test_historical_worktree_injections_stay_hidden(self):
        for injected in (HISTORICAL_NOTICE, HISTORICAL_NOTICE + HISTORICAL_LEGACY_GUIDANCE, HISTORICAL_CONSTRAINT):
            with self.subTest(injected=injected):
                raw = WORKSPACE + injected + '\r\n\r\n' + USER_TEXT
                self.assertEqual(strip_prompt_prefixes(raw), USER_TEXT)
                self.assertEqual(presented_prompt(raw), (USER_TEXT, None, None, []))
                self.assertEqual(editable_prompt(raw), USER_TEXT)
                self.assertEqual(clean_automatic_title(raw), USER_TEXT)
                flat = ' '.join(USER_TEXT.split())
                self.assertEqual(session_search._index_message({'role': 'user', 'text': raw}, raw_prompt=True).text,
                                 flat)
                for end in range(80, len(injected)):
                    self.assertEqual(clean_automatic_title(injected[:end] + '…'), '')

        for body in ('请解释下面的规则\n\n' + HISTORICAL_CONSTRAINT,
                     HISTORICAL_NOTICE + ' 这条规则还有效吗？'):
            self.assertEqual(editable_prompt(HISTORICAL_CONSTRAINT + '\n\n' + body), body)
            self.assertEqual(clean_automatic_title(body), body)

    def test_worktree_constraints_after_the_workspace_prefix_are_hidden(self):
        deployment = worktree_deploy_prompt(USER_TEXT, RECORD)
        for raw in (WORKSPACE + deployment, antigravity_worktree_prompt(WORKSPACE + deployment, RECORD)):
            with self.subTest(raw=raw):
                self.assertEqual(presented_prompt(raw), (USER_TEXT, None, None, []))
                self.assertEqual(editable_prompt(raw), USER_TEXT)
                self.assertEqual(antigravity_sessions._clean_board_title(raw), '修改筛选交互')

    def test_workspace_prefix_is_removed_once_and_worktree_quotes_are_preserved(self):
        quoted_notice = '请解释下面的规则\n\n' + worktree_guard.WORKTREE_DEPLOY_CONSTRAINT
        body = WORKSPACE + quoted_notice
        raw = WORKSPACE + worktree_guard.WORKTREE_DEPLOY_CONSTRAINT + '\n\n' + body
        self.assertEqual(presented_prompt(raw), (body, None, None, []))

    def test_user_worktree_discussion_and_quoted_rules_remain_visible(self):
        outer = antigravity_worktree_prompt(USER_TEXT, RECORD).removesuffix(USER_TEXT)
        generated = outer.rstrip()
        for body in (
            '本会话在 Tower Git Worktree 隔离目录运行吗？',
            '当前会话在 Tower 托管的 Worktree 中。这段规则来自哪里？',
            worktree_guard.WORKTREE_DEPLOY_NOTICE + '这段话需要改写吗？',
            worktree_guard.MAIN_READONLY_REASON + '。这条限制怎么配置？',
            '请解释这段规则\n\n' + generated,
            '\x60\x60\x60text\n' + generated + '\n\x60\x60\x60',
            '<tower-worktree-context> 这个标签会出现在哪里？',
        ):
            with self.subTest(body=body):
                self.assertEqual(editable_prompt(body), body)
                self.assertEqual(editable_prompt(outer + body), body)

    def test_automatic_titles_clean_before_truncating(self):
        raw = antigravity_worktree_prompt(WORKSPACE + USER_TEXT, RECORD)
        payload = {'role': 'user', 'content': [
            {'type': 'input_text', 'text': '<environment_context>内部信息</environment_context>'},
            {'type': 'input_text', 'text': raw},
        ]}
        self.assertEqual(rollout_title(payload), '修改筛选交互')
        self.assertEqual(antigravity_sessions._clean_board_title(raw), '修改筛选交互')
        self.assertEqual(clean_automatic_title(worktree_deploy_prompt(USER_TEXT, RECORD)[:120]), '')
        self.assertEqual(clean_automatic_title(raw.splitlines()[0]), '')
        self.assertEqual(clean_automatic_title(raw[:120]), '')
        self.assertEqual(clean_automatic_title('讨论 Worktree 部署约束'), '讨论 Worktree 部署约束')
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'account' / 'project' / 'local_test.json'
            path.parent.mkdir(parents=True)
            native = 'aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee'
            path.write_text(json.dumps({'cliSessionId': native, 'title': raw}), encoding='utf-8')
            self.assertEqual(claude_sessions.desktop_metadata(temp)[native]['title'], USER_TEXT)
            path.write_text(json.dumps({'cliSessionId': native, 'title': raw[:120]}), encoding='utf-8')
            self.assertNotIn('title', claude_sessions.desktop_metadata(temp)[native])

    def test_automatic_titles_hide_short_ellipsis_and_flattened_worktree_prefixes(self):
        deployment = worktree_deploy_prompt(USER_TEXT, RECORD)
        context = antigravity_worktree_prompt(USER_TEXT, RECORD)
        for title in (deployment[:80], deployment[:95] + '…', deployment[:120] + '...',
                      ' '.join(context.splitlines())[:120]):
            with self.subTest(title=title):
                self.assertEqual(clean_automatic_title(title), '')

    def test_automatic_titles_preserve_worktree_discussion_and_ellipsis(self):
        intro = '当前会话在 Tower 托管的 Worktree 中。只能在隔离目录开发和验证。'
        for title in (
            intro + '这个解释对吗？…',
            intro + '怎样核对这条规则...',
            '讨论 <tower-worktree-context> 本会话在 Tower Git Worktree 隔离目录里执行吗？',
            '<tower-worktree-context> 这个标签会出现在哪里？',
        ):
            with self.subTest(title=title):
                self.assertEqual(clean_automatic_title(title), title)
