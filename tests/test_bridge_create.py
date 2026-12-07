"""A new Codex task is created and given its first message by one app-server process."""
from pathlib import Path
import shutil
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
        tmp_dir = tempfile.mkdtemp(prefix='tatai-bridge-')
        self.addCleanup(shutil.rmtree, tmp_dir, True)
        bridge = bridge_module.AppServerBridge(None, '', lambda *a, **k: changes.append(k), Path(tmp_dir) / 'log',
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
        tmp_dir = tempfile.mkdtemp(prefix='tatai-bridge-')
        self.addCleanup(shutil.rmtree, tmp_dir, True)
        bridge = bridge_module.AppServerBridge(None, '', lambda *a, **k: None, Path(tmp_dir) / 'log',
                                               start_params={'cwd': '/work'})
        with patch.object(bridge, 'run'):
            bridge.start()

if __name__ == '__main__':
    unittest.main()


class StartNamedThreadTests(unittest.TestCase):
    def test_start_then_name_in_one_connection(self):
        import app_server_bridge
        calls = []

        class FakeClient:
            def __init__(self, *a, **k):
                self.process = None

            def request(self, method, params, timeout=None):
                calls.append((method, params))
                if method == 'thread/start':
                    return {'thread': {'id': 'thread-1', 'path': '/tmp/rollout-thread-1.jsonl'}}
                return {}

            def send(self, message):
                calls.append((message['method'], message.get('params')))

        class FakeProcess:
            stdin = stdout = type('S', (), {'close': lambda self: None})()

            def terminate(self):
                pass

            def wait(self, timeout=None):
                return 0

        with patch.object(app_server_bridge, 'AppServerBridge', FakeClient), \
                patch.object(app_server_bridge, 'resolve_codex_cli', return_value='/bin/codex'), \
                patch.object(app_server_bridge.subprocess, 'Popen', return_value=FakeProcess()):
            thread = app_server_bridge.start_named_thread({'cwd': '/tmp/x'}, '  [电脑操作员]\n 走查  ')
        self.assertEqual(thread['path'], '/tmp/rollout-thread-1.jsonl')
        self.assertEqual([m for m, _ in calls], ['initialize', 'initialized', 'thread/start', 'thread/name/set'])
        self.assertEqual(calls[-1][1], {'threadId': 'thread-1', 'name': '[电脑操作员] 走查'})


class NativeBridgeTranscriptWaitTests(unittest.TestCase):
    def test_waits_briefly_for_a_new_thread_rollout(self):
        import tempfile, threading, time
        from pathlib import Path
        import app_native_bridge
        with tempfile.TemporaryDirectory() as tmp:
            rollout = Path(tmp) / 'rollout-new.jsonl'
            bridge = app_native_bridge.AppNativeBridge('00000000-0000-4000-8000-000000000001', 'p',
                                                       lambda *a, **k: None, rollout, None)
            threading.Timer(0.3, lambda: rollout.write_text('{}\n')).start()
            self.assertEqual(bridge.transcript_path(wait=3), rollout)
            missing = app_native_bridge.AppNativeBridge('00000000-0000-4000-8000-000000000002', 'p',
                                                        lambda *a, **k: None, Path(tmp) / 'never.jsonl', None)
            started = time.monotonic()
            with patch.object(app_native_bridge.Path, 'home', return_value=Path(tmp)):
                with self.assertRaisesRegex(RuntimeError, '找不到此任务的本地会话记录'):
                    missing.transcript_path(wait=0.2)
            self.assertLess(time.monotonic() - started, 2)
