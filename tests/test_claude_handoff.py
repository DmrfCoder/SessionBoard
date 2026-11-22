"""A queued follow-up whose Claude session can no longer receive it is answered by a new session."""
from pathlib import Path
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import claude_app_wake as wake
import claude_followups as cf
import claude_launch
import server
from tatai.hosts.claude import state as claude_state
from tatai.hosts.claude import legacy as claude_legacy
from tatai import paths
import session_hosts as hosts

LOCAL_ID = 'local_d3014aa7-5502-47aa-8222-c0b02151f286'
NATIVE = '2df9c479-ed5a-402d-a91d-677c4cf44558'


class HandoffDueTests(unittest.TestCase):
    def task(self, **values):
        return {'provider': 'claude', 'desktop_local_id': LOCAL_ID, 'status': 'completed', **values}

    def request(self):
        return {'state': 'queued', 'created_at': 100.0}

    def test_app_session_hands_off_only_after_both_wakes_failed(self):
        now = 1000
        self.assertFalse(wake.handoff_due(self.task(), self.request(), receiver=False, now=now))
        self.assertFalse(wake.handoff_due(self.task(), self.request(), receiver=False, now=now,
                                          attempt={'count': 1, 'at': now - 500}))
        self.assertTrue(wake.handoff_due(self.task(), self.request(), receiver=False, now=now,
                                         attempt={'count': wake.MAX_ATTEMPTS, 'at': now - wake.RETRY_AFTER}))

    def test_session_the_board_cannot_reopen_waits_a_few_minutes(self):
        task = self.task(desktop_local_id=None)
        self.assertFalse(wake.handoff_due(task, self.request(), receiver=False, now=100 + wake.HANDOFF_AFTER - 1))
        self.assertTrue(wake.handoff_due(task, self.request(), receiver=False, now=100 + wake.HANDOFF_AFTER))

    def test_reachable_sessions_are_never_handed_off(self):
        now = 100 + wake.HANDOFF_AFTER * 10
        gone = {'count': wake.MAX_ATTEMPTS, 'at': 0}
        self.assertFalse(wake.handoff_due(self.task(), self.request(), receiver=True, now=now, attempt=gone))
        self.assertFalse(wake.handoff_due(self.task(status='running'), self.request(), receiver=False, now=now, attempt=gone))
        self.assertFalse(wake.handoff_due(self.task(archived=True), self.request(), receiver=False, now=now, attempt=gone))
        self.assertFalse(wake.handoff_due(self.task(), {'state': 'delivered', 'created_at': 0}, receiver=False, now=now, attempt=gone))


class BoardHandoffTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(claude_launch.real_path(temporary.name))
        self.root = root
        for target, name, value in [(hosts, 'DATA_DIR', root), (hosts, 'DB', root / 'hosts.sqlite3'),
                                    (paths, 'DATA_DIR', root), (paths, 'UPLOADS_DIR', root / 'uploads')]:
            p = patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)
        for target, name, value in [(wake, 'available', lambda *a, **k: False),
                                    (claude_launch, 'is_trusted', lambda *a, **k: True)]:
            p = patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.project = root / 'project'
        self.project.mkdir()
        self.board = SimpleNamespace(lock=threading.RLock(), excluded_sessions=set(), sessions={}, followups={})
        self.sid = hosts.canonical('claude', NATIVE)
        self.board.sessions[self.sid] = {'session_id': self.sid, 'provider': 'claude', 'status': 'completed',
                                         'native_session_id': NATIVE, 'cwd': str(self.project), 'title': '当前工程的作用'}
        self.launched = []

    def launcher(self, cwd, prompt, **options):
        self.launched.append((cwd, prompt, options))
        return options['native']

    def test_stale_follow_up_moves_to_a_new_session_in_the_same_folder(self):
        image = self.root / 'uploads' / self.sid / 'a.png'
        image.parent.mkdir(parents=True)
        image.write_bytes(b'x')
        prompt = ('看看这个报告\n\n<codex-board-images>\n请先读取：\n{"images": [{"id": "a.png", "path": "%s"}]}\n'
                  '</codex-board-images>' % image)
        cf.enqueue(self.sid, 'req_handoff_01', prompt)
        created = cf.open_request(self.sid)['created_at']
        self.assertEqual(claude_legacy.hand_off_stale_claude_followups(self.board, now=created + 10, launcher=self.launcher), [])
        moved = claude_legacy.hand_off_stale_claude_followups(self.board, now=created + wake.HANDOFF_AFTER, launcher=self.launcher)
        self.assertEqual(len(moved), 1)
        target = moved[0][1]
        cwd, sent, options = self.launched[0]
        self.assertEqual(cwd, str(self.project))
        self.assertTrue(sent.startswith('【转自失效的原会话】') and sent.endswith(prompt))
        self.assertIn(NATIVE, sent)
        self.assertEqual((options['readable'], options['title']), ([str(image)], '续：看看这个报告'))
        self.assertEqual(hosts.canonical('claude', options['native']), target)
        self.assertEqual(options['upload_dirs'], [paths.UPLOADS_DIR / target, str(image.parent)],
                         'its own later follow-up images and the moved images pass the read block')
        self.assertEqual(cf.latest_request(self.sid)['state'], 'moved')
        self.assertIsNone(cf.open_request(self.sid), 'the original session can take a new follow-up')
        restored = claude_state.restore_claude_followup(SimpleNamespace(followups={}), self.sid)
        self.assertEqual((restored['status'], restored['moved_to']), ('moved', target))
        self.assertEqual(claude_legacy.hand_off_stale_claude_followups(self.board, now=created + 9999, launcher=self.launcher), [])
        self.assertEqual(len(self.launched), 1, 'one hand-off per follow-up')

    def test_a_failed_start_puts_the_follow_up_back_and_says_why(self):
        cf.enqueue(self.sid, 'req_handoff_02', '继续')
        created = cf.open_request(self.sid)['created_at']

        def broken(*args, **kwargs):
            raise RuntimeError('本机没有找到 claude 命令行')

        self.assertEqual(claude_legacy.hand_off_stale_claude_followups(self.board, now=created + wake.HANDOFF_AFTER, launcher=broken), [])
        self.assertEqual(cf.open_request(self.sid)['state'], 'queued')
        self.assertIn('claude 命令行', claude_legacy.claude_handoffs(self.board)['req_handoff_02']['error'])

    def test_untrusted_folder_is_not_trusted_on_the_users_behalf(self):
        cf.enqueue(self.sid, 'req_handoff_03', '继续')
        created = cf.open_request(self.sid)['created_at']
        with patch.object(claude_launch, 'is_trusted', return_value=False):
            claude_legacy.hand_off_stale_claude_followups(self.board, now=created + wake.HANDOFF_AFTER, launcher=self.launcher)
        self.assertEqual((self.launched, cf.open_request(self.sid)['state']), ([], 'queued'))


if __name__ == '__main__':
    unittest.main()
