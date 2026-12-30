"""Feishu completion reminders cover Claude sessions and link to the task."""
from pathlib import Path
import sys
import json
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import feishu_bridge as fb

SID = '6cebb373-c7d0-5c25-afe7-656bc41dd7f4'


class FeishuClaudeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        for name, value in [('STATE_PATH', root / 'state.json'), ('REMOTE_URL_PATH', root / 'remote-personal-url')]:
            p = patch.object(fb, name, value)
            p.start()
            self.addCleanup(p.stop)
        (root / 'remote-personal-url').write_text('https://jofun.net/condex-mini/' + 'T' * 16 + '\n')
        self.task = {'session_id': SID, 'provider': 'claude', 'project_name': 'demo', 'title': '修复登录',
                     'status': 'running', 'created_at': 1e12}
        self.messages = [{'role': 'user', 'text': '修复登录'}]
        self.sent = []
        board = patch.object(fb, 'board', side_effect=self.board)
        board.start()
        self.addCleanup(board.stop)

    def board(self, path):
        if path == '/api/sessions':
            return {'sessions': [dict(self.task)]}
        return {'messages': self.messages}

    def test_claude_completion_is_reminded_once_with_a_task_link(self):
        notifier = fb.Notifier({'profile': 'p', 'chat_id': 'c'})
        with patch.object(fb.Notifier, 'send', side_effect=lambda task, key, *rest: self.sent.append(fb.reminder(task))):
            notifier.scan()
            self.messages = self.messages + [{'role': 'assistant', 'phase': 'commentary', 'text': '处理中', 'timestamp': 't1'}]
            notifier.scan()
            self.assertEqual(self.sent, [])
            self.task['status'] = 'completed'
            self.messages = self.messages + [{'role': 'assistant', 'phase': 'final_answer', 'text': '完成', 'timestamp': 't2'}]
            notifier.scan()
            notifier.scan()
        self.assertEqual(len(self.sent), 1)
        self.assertTrue(self.sent[0].startswith('Claude 会话已完成：demo-修复登录'))
        self.assertTrue(self.sent[0].endswith('/condex-mini/' + 'T' * 16 + '?task=' + SID))

    def test_codex_wording_is_unchanged(self):
        self.assertTrue(fb.reminder({'session_id': SID, 'title': 'x'}).startswith('Codex 会话已完成'))

    def test_feishu_bridge_uses_identity_paths_data_dir(self):
        from tatai import paths
        self.assertEqual(fb.DATA_DIR, paths.DATA_DIR)
        self.assertEqual(fb.CONFIG_PATH, paths.DATA_DIR / 'feishu-config.json')
        self.assertEqual(fb.BOARD, f'http://{paths.HOST}:{paths.PORT}')


class FeishuCardTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        for name, value in [('STATE_PATH', root / 'state.json'), ('REMOTE_URL_PATH', root / 'remote-personal-url')]:
            p = patch.object(fb, name, value)
            p.start()
            self.addCleanup(p.stop)
        (root / 'remote-personal-url').write_text('https://jofun.net/condex-mini/' + 'T' * 16 + '\n')
        self.task = {'session_id': SID, 'provider': 'claude', 'project_name': 'MoneyManager', 'title': '服务端是挂了吗',
                     'status': 'completed', 'last_turn_duration_ms': 71000, 'last_turn_tokens': 17784812}
        self.message = {'role': 'assistant', 'phase': 'final_answer',
                        'text': '## 结论\n服务端**没挂**，只是部署被拦下了。\n```bash\nsecret command\n```\n细节见下。'}
        with patch.object(fb.Notifier, 'seed_existing'):
            self.notifier = fb.Notifier({'profile': 'p', 'chat_id': 'oc_x'})
        self.calls = []

    def lark(self, *args):
        self.calls.append(args)
        if args[:2] == ('im', '+messages-send'):
            return {'ok': True, 'data': {'message_id': 'om_%d' % len(self.calls)}}
        return {'code': 0}

    def texts(self, body):
        return [e['text']['content'] for e in body['elements'] if e.get('tag') == 'div' and 'text' in e]

    def fields(self, body):
        return [f['text']['content'] for f in body['elements'][0]['fields']]

    def test_card_is_laid_out_like_a_page(self):
        body = fb.card(self.task, self.message, finished_at=0)
        self.assertEqual(body['header']['template'], 'green')
        self.assertIn('MoneyManager · 服务端是挂了吗', body['header']['title']['content'])
        self.assertTrue(body['config']['update_multi'], 'the card can be updated later')
        self.assertEqual(self.fields(body), ['**状态**\n✅ 已完成', '**应用**\nClaude', '**本轮耗时**\n1 分 11 秒',
                                            '**Token**\n1778 万 Token'])
        summary = self.texts(body)[0]
        self.assertTrue(summary.startswith('**📝 结果摘要**\n**结论**\n'), 'headings become bold subheads')
        self.assertIn('服务端**没挂**，只是部署被拦下了。', summary)
        self.assertIn('（代码略）', summary)
        self.assertNotIn('secret command', summary, 'code blocks stay out of the summary')
        button = next(e for e in body['elements'] if e['tag'] == 'action')['actions'][0]
        self.assertEqual(button['text']['content'], '打开会话')
        self.assertTrue(button['url'].endswith('?task=' + SID))

    def test_lists_tables_and_long_replies_stay_readable(self):
        text = '- 第一项\n* 第二项\n1. 编号项\n| 名称 | 结果 |\n|---|---|\n| 部署 | 成功 |\n<at id=all></at> 提醒'
        summary = fb.structured_summary(text)
        self.assertEqual(summary.splitlines(), ['• 第一项', '• 第二项', '1. 编号项', '名称 · 结果', '部署 · 成功',
                                                '＜at id=all＞＜/at＞ 提醒'])
        long = fb.structured_summary('\n'.join(f'第 {i} 行' for i in range(40)))
        self.assertTrue(long.endswith('…（完整内容见看板）'))
        self.assertLessEqual(len(long.splitlines()), fb.SUMMARY_LINES + 1)

    def test_next_step_recap_and_question_lead_and_summary_can_be_turned_off(self):
        message = dict(self.message, next_step={'recap': '已经准备好部署脚本。', 'ask': '现在上线吗？', 'active': True})
        self.assertEqual(self.texts(fb.card(self.task, message)),
                         ['**📝 结果摘要**\n已经准备好部署脚本。', '**❓ 等你决定**\n现在上线吗？'])
        self.assertEqual(self.texts(fb.card(self.task, message, include_summary=False)), [])
        failed = fb.card(dict(self.task, last_error='boom'), message)
        self.assertEqual(failed['header']['template'], 'red')
        self.assertEqual(self.fields(failed)[0], '**状态**\n❌ 出错')

    def test_each_finish_notifies_and_an_earlier_card_folds_away(self):
        with patch.object(self.notifier, 'lark', side_effect=self.lark), patch.object(fb.time, 'time', return_value=1000.0):
            self.notifier.send(self.task, 'k1', self.message)
        with patch.object(self.notifier, 'lark', side_effect=self.lark), patch.object(fb.time, 'time', return_value=1300.0):
            self.notifier.send(self.task, 'k2', self.message)
        self.assertEqual([c[:2] for c in self.calls], [('im', '+messages-send'), ('im', '+messages-send'), ('api', 'PATCH')],
                         'the second finish is a new message; the first card folds')
        self.assertEqual(self.calls[2][2], '/open-apis/im/v1/messages/om_1')
        folded = json.loads(json.loads(self.calls[2][4])['content'])
        self.assertEqual(folded['header']['template'], 'grey')
        self.assertIn('见下方最新卡片', folded['elements'][0]['text']['content'])
        newest = json.loads(self.calls[1][self.calls[1].index('--content') + 1])
        note = next(e for e in newest['elements'] if e['tag'] == 'note')['elements'][0]['content']
        self.assertIn('10 分钟内第 2 次完成', note)
        self.calls.clear()
        with patch.object(self.notifier, 'lark', side_effect=self.lark), patch.object(fb.time, 'time', return_value=1300.0 + fb.MERGE_SECONDS):
            self.notifier.send(self.task, 'k3', self.message)
        self.assertEqual([c[:2] for c in self.calls], [('im', '+messages-send')], 'an older card is left as it was')

    def test_waiting_on_a_question_reminds_once_per_card(self):
        task = {**self.task, 'status': 'running', 'awaiting': 'question', 'awaiting_ticket': 'b.t1',
                'awaiting_deadline': 1000.0 + 3600}
        with patch.object(self.notifier, 'lark', side_effect=self.lark), patch.object(fb.time, 'time', return_value=1000.0):
            self.notifier.remind_awaiting(task)
            self.notifier.remind_awaiting(task)
            self.notifier.remind_awaiting({**self.task, 'status': 'running'})
        self.assertEqual(len(self.calls), 1, 'one reminder per waiting card; nothing when nothing waits')
        body = json.loads(self.calls[0][self.calls[0].index('--content') + 1])
        self.assertEqual(body['header']['template'], 'orange')
        text = self.texts(body)[0]
        self.assertIn('Claude 正在等你回答问题', text)
        self.assertIn('约 60 分钟内', text)
        button = body['elements'][-1]['actions'][0]
        self.assertTrue(button['url'].endswith('task=' + SID))
        with patch.object(self.notifier, 'lark', side_effect=self.lark), patch.object(fb.time, 'time', return_value=1000.0):
            self.notifier.remind_awaiting({**task, 'awaiting': 'approval', 'awaiting_ticket': 'b.t2'})
        self.assertEqual(len(self.calls), 2, 'a later approval is a new reminder')

    def test_card_problems_never_lose_the_reminder(self):
        def failing_update(*args):
            if args[:2] == ('api', 'PATCH'):
                raise RuntimeError('network EOF')
            return self.lark(*args)
        with patch.object(self.notifier, 'lark', side_effect=self.lark), patch.object(fb.time, 'time', return_value=1000.0):
            self.notifier.send(self.task, 'k1', self.message)
        with patch.object(self.notifier, 'lark', side_effect=failing_update), patch.object(fb.time, 'time', return_value=1100.0):
            self.notifier.send(self.task, 'k2', self.message)
        self.assertIn(('im', '+messages-send'), [c[:2] for c in self.calls[1:]], 'a fold that fails still sent the new card')

        def no_cards(*args):
            self.calls.append(args)
            if '--msg-type' in args:
                raise RuntimeError('cards not allowed')
            return {'ok': True, 'data': {'message_id': 'om_text'}}
        self.calls.clear()
        with patch.object(self.notifier, 'lark', side_effect=no_cards), patch.object(fb.time, 'sleep'):
            self.notifier.send(dict(self.task, session_id='7' + SID[1:]), 'k9', self.message)
        self.assertIn('--text', self.calls[-1])
        self.assertTrue(self.calls[-1][self.calls[-1].index('--text') + 1].startswith('Claude 会话已完成'))


class FeishuCardRetryTests(FeishuCardTests):
    def test_a_brief_network_drop_retries_the_card_instead_of_sending_text(self):
        attempts = []

        def flaky(*args):
            attempts.append(args)
            if len(attempts) < 3:
                raise RuntimeError('API call failed: EOF')
            return self.lark(*args)
        with patch.object(self.notifier, 'lark', side_effect=flaky), patch.object(fb.time, 'sleep') as sleep:
            self.notifier.send(self.task, 'k1', self.message)
        self.assertEqual(len(attempts), 3)
        self.assertTrue(all('--msg-type' in a for a in attempts), 'only card attempts, no text fallback')
        identities = {a[a.index('--idempotency-key') + 1] for a in attempts}
        self.assertEqual(len(identities), 1, 'retries reuse one idempotency key')
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [2, 4])

    test_card_is_laid_out_like_a_page = None
    test_lists_tables_and_long_replies_stay_readable = None
    test_next_step_recap_and_question_lead_and_summary_can_be_turned_off = None
    test_each_finish_notifies_and_an_earlier_card_folds_away = None


class FeishuCardReplyTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        p = patch.object(fb, 'REMOTE_URL_PATH', Path(temporary.name) / 'none')
        p.start()
        self.addCleanup(p.stop)
        self.step = {'recap': '代码已提交。', 'ask': '要我打包构建 99 并上传 TestFlight 吗？', 'active': True,
                     'actions': [{'label': '发 99'}, {'label': '先不发'}, {'label': '提交', 'app_action': 'commit'}]}
        self.message = {'role': 'assistant', 'phase': 'final_answer', 'text': '完成', 'timestamp': 't', 'next_step': self.step}
        self.key = fb.final_key(self.message)
        self.task = {'session_id': SID, 'provider': 'claude', 'project_name': 'demo', 'title': '引导', 'status': 'completed'}
        self.replies = fb.CardReplies({'profile': 'p', 'chat_id': 'oc_mine'})
        self.posted, self.updated = [], []
        for target, name, fake in [(fb, 'board', self.board), (self.replies, 'post_followup', lambda *a: self.posted.append(a)),
                                   (self.replies, 'update_card', lambda *a: self.updated.append(a))]:
            q = patch.object(target, name, side_effect=fake)
            q.start()
            self.addCleanup(q.stop)

    def board(self, path):
        if path == '/api/sessions':
            return {'sessions': [dict(self.task)]}
        return {'messages': [{'role': 'user', 'text': '做'}, self.message]}

    def click(self, label='发 99', key=None, chat='oc_mine', event_id='ev_000000001'):
        return self.replies.handle({'chat_id': chat, 'event_id': event_id, 'message_id': 'om_1',
                                    'action_value': json.dumps({'sb': 'reply', 'sid': SID, 'key': key or self.key, 'label': label})})

    def test_card_shows_the_reply_choices_but_not_app_actions(self):
        body = fb.card(self.task, self.message, key=self.key)
        buttons = next(e for e in body['elements'] if e['tag'] == 'action')['actions']
        self.assertEqual([b['text']['content'] for b in buttons], ['发 99', '先不发', '打开会话'])
        self.assertEqual(buttons[0]['value'], {'sb': 'reply', 'sid': SID, 'key': self.key, 'label': '发 99'})
        answered = fb.card(self.task, self.message, key=self.key, answered='发 99')
        self.assertEqual([b['text']['content'] for b in next(e for e in answered['elements'] if e['tag'] == 'action')['actions']], ['打开会话'])

    def test_click_becomes_the_sessions_follow_up_once(self):
        self.assertEqual(self.click(), 'sent')
        self.assertEqual(self.posted[0][:2], (SID, '发 99'))
        self.assertEqual(self.updated[0][0], 'om_1')
        self.assertEqual(self.click(), 'ignored', 'the same click event is handled once')
        self.assertEqual(len(self.posted), 1)

    def test_only_this_chat_and_the_latest_open_question_count(self):
        self.assertEqual(self.click(chat='oc_someone_else', event_id='ev_000000002'), 'ignored')
        self.assertEqual(self.click(key='old', event_id='ev_000000003'), 'stale')
        self.assertEqual(self.click(label='提交', event_id='ev_000000004'), 'stale', 'app actions cannot be sent as replies')
        self.task['status'] = 'running'
        self.assertEqual(self.click(event_id='ev_000000005'), 'stale', 'a session already working on a message is left alone')
        self.assertEqual(self.posted, [])


class FinalAssistantMessageTests(unittest.TestCase):
    def test_only_true_final_replies_are_selected(self):
        from tatai.integrations.feishu.service import _final_assistant_message

        final = {'role': 'assistant', 'phase': 'final_answer', 'text': '最终验收通过'}
        exclusions = [
            {'tool_only': True}, {'worktree_conflict_child': True}, {'worktree_deploy_child': True},
            {'is_intermediate': True}, {'team_meta': {'is_intermediate': True, 'kind': 'role_reply'}},
        ] + [{'team_meta': {'kind': kind}} for kind in (
            'plan', 'gate', 'handoff', 'checkpoint', 'system', 'role_live', 'mode_divider',
            'probe_wait_rejected', 'worktree_handoff_rejected')]
        for extra in exclusions:
            with self.subTest(extra=extra):
                intermediate = {**final, 'text': '阶段消息', **extra}
                self.assertIs(_final_assistant_message([final, intermediate]), final)
                self.assertIsNone(_final_assistant_message([intermediate]))
        for meta in (None, {}, {'kind': None}, {'kind': ''}, {'kind': 'role_reply', 'is_intermediate': False}):
            with self.subTest(meta=meta):
                reply = {**final, 'team_meta': meta}
                self.assertIs(_final_assistant_message([final, reply]), reply)
        self.assertIsNone(_final_assistant_message([
            None, 'not a message', {'role': 'user', 'phase': 'final_answer'},
            {'role': 'assistant', 'phase': 'commentary'},
        ]))


if __name__ == '__main__':
    unittest.main()
