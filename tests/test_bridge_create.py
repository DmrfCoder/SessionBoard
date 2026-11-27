"""A new Codex task is created and given its first message by one app-server process."""
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import app_server_bridge as bridge_module


class BridgeCreateTests(unittest.TestCase):
    def run_bridge(self, *, proceed=True, start_reply=None):
        calls, changes = [], []
        bridge = bridge_module.AppServerBridge(None, '', lambda *a, **k: changes.append(k), Path(tempfile.mkdtemp()) / 'log',
                                               start_params={'projectId': 'p1', 'cwd': '/work'})

        def request(method, params, timeout=60):
            calls.append((method, params))
            if method == 'thread/start':
                return start_reply if start_reply is not None else {'thread': {'id': 'thread-1'}}
            if method == 'turn/start':
                bridge.completed = True
                return {'turn': {'id': 'turn-1'}}
            return {}

        def board():
            bridge.thread_ready.wait(5)
            bridge.prompt = '第一条消息'
            if proceed:
                bridge.proceed.set()

        process = MagicMock()
        process.poll.return_value = 0
        with patch.object(bridge_module, 'resolve_codex_cli', return_value='/bin/codex'), \
                patch.object(bridge_module.subprocess, 'Popen', return_value=process), \
                patch.object(bridge, 'request', side_effect=request), patch.object(bridge, 'send'):
            helper = threading.Thread(target=board)
            helper.start()
            bridge.run()
            helper.join(5)
        return bridge, calls, changes

    def test_thread_start_then_first_turn_in_the_same_process(self):
        bridge, calls, changes = self.run_bridge()
        self.assertEqual([m for m, _ in calls], ['initialize', 'thread/start', 'turn/start'])
        self.assertEqual(calls[0][1]['capabilities'], {'experimentalApi': True})
        self.assertEqual(calls[2][1]['threadId'], 'thread-1')
        self.assertEqual(calls[2][1]['input'][0]['text'], '第一条消息')
        self.assertEqual(bridge.task_id, 'thread-1')

    def test_start_failure_is_reported_to_the_waiting_board(self):
        bridge, calls, changes = self.run_bridge(start_reply={'thread': {}})
        self.assertTrue(bridge.thread_ready.is_set())
        self.assertIn('有效任务 ID', bridge.start_error)
        self.assertNotIn('turn/start', [m for m, _ in calls])
        self.assertEqual(changes, [])


    def test_start_works_before_the_thread_id_exists(self):
        bridge = bridge_module.AppServerBridge(None, '', lambda *a, **k: None, Path(tempfile.mkdtemp()) / 'log',
                                               start_params={'cwd': '/work'})
        with patch.object(bridge, 'run'):
            bridge.start()

if __name__ == '__main__':
    unittest.main()
