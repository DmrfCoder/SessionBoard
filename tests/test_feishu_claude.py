"""Feishu completion reminders cover Claude sessions and link to the task."""
from pathlib import Path
import sys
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
        with patch.object(fb.Notifier, 'send', side_effect=lambda task, key: self.sent.append(fb.reminder(task))):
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


if __name__ == '__main__':
    unittest.main()
