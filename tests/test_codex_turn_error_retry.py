"""Regression tests for Codex AppServerBridge turn error propagation and transient backoff retry."""
import json
import os
from pathlib import Path
import sys
import tempfile
import textwrap
import unittest
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / 'scripts'))

import app_server_bridge
from tatai import paths
from tatai.hosts.codex import watch as codex_watch


def _make_fake_codex(root, script_body):
    fake = root / 'fake-codex'
    fake.write_text(
        f'#!{sys.executable}\n' + textwrap.dedent(script_body),
        encoding='utf-8',
    )
    fake.chmod(0o755)
    return str(fake)


class CodexTurnErrorRetryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.log = self.root / 'companion.log'

    def _run_bridge(self, fake_codex, *, retry_delays=(0.01, 0.01)):
        events = []
        completed_calls = []

        def on_change(sid, **fields):
            events.append((sid, dict(fields)))

        bridge = app_server_bridge.AppServerBridge(
            '01a23fd9-f605-7353-9777-f1c5bb02420a',
            '执行回测任务',
            on_change,
            self.log,
            cwd=str(self.root),
            on_complete=lambda b: completed_calls.append(b.latest_agent_text),
        )
        bridge.TRANSIENT_TURN_RETRY_DELAYS = retry_delays
        with patch.object(app_server_bridge, 'resolve_codex_cli', return_value=fake_codex):
            bridge.run()
        return bridge, events, completed_calls

    def test_transient_routing_error_auto_retries_and_succeeds(self):
        calls_log = self.root / 'turns.jsonl'
        fake = _make_fake_codex(self.root, f'''
            import json, sys
            turns = 0
            for raw in sys.stdin:
                msg = json.loads(raw)
                method = msg.get("method")
                rid = msg.get("id")
                if method == "initialize":
                    print(json.dumps({{"id": rid, "result": {{}}}}), flush=True)
                elif method == "thread/resume":
                    print(json.dumps({{"id": rid, "result": {{"thread": {{"id": msg["params"]["threadId"]}}}}}}), flush=True)
                elif method == "turn/start":
                    turns += 1
                    with open({str(calls_log)!r}, "a") as f:
                        f.write(json.dumps({{"turn": turns}}) + "\\n")
                    tid = msg["params"]["threadId"]
                    turn_id = f"turn-{{turns}}"
                    print(json.dumps({{"id": rid, "result": {{"turn": {{"id": turn_id}}}}}}), flush=True)
                    print(json.dumps({{"method": "turn/started", "params": {{"threadId": tid}}}}), flush=True)
                    if turns == 1:
                        print(json.dumps({{"method": "item/started", "params": {{"item": {{"id": "u1", "type": "userMessage"}}}}}}), flush=True)
                        print(json.dumps({{"method": "turn/completed", "params": {{
                            "threadId": tid,
                            "turn": {{
                                "id": turn_id,
                                "status": "failed",
                                "error": {{"message": "workspace routing discovery failed", "codexErrorInfo": "other"}},
                            }},
                        }}}}), flush=True)
                    else:
                        print(json.dumps({{"method": "item/completed", "params": {{
                            "turnId": turn_id,
                            "item": {{"id": "a1", "type": "agentMessage", "text": "自动重试后执行成功"}},
                        }}}}), flush=True)
                        print(json.dumps({{"method": "turn/completed", "params": {{
                            "threadId": tid,
                            "turn": {{"id": turn_id, "status": "completed"}},
                        }}}}), flush=True)
        ''')

        bridge, events, completed_calls = self._run_bridge(fake)
        self.assertEqual(len(calls_log.read_text().splitlines()), 2)
        self.assertIsNone(bridge.turn_error)
        self.assertEqual(bridge._turn_retry_count, 1)
        self.assertEqual(completed_calls, ['自动重试后执行成功'])
        statuses = [fields.get('status') for _, fields in events if 'status' in fields]
        self.assertNotIn('failed', statuses)
        self.assertEqual(statuses[-1], 'completed')
        self.assertTrue(any('workspace routing discovery failed' in (fields.get('notice') or '') for _, fields in events))

    def test_transient_error_exhausts_retries_and_propagates_real_error(self):
        calls_log = self.root / 'turns_fail.jsonl'
        fake = _make_fake_codex(self.root, f'''
            import json, sys
            turns = 0
            for raw in sys.stdin:
                msg = json.loads(raw)
                method = msg.get("method")
                rid = msg.get("id")
                if method == "initialize":
                    print(json.dumps({{"id": rid, "result": {{}}}}), flush=True)
                elif method == "thread/resume":
                    print(json.dumps({{"id": rid, "result": {{"thread": {{"id": msg["params"]["threadId"]}}}}}}), flush=True)
                elif method == "turn/start":
                    turns += 1
                    with open({str(calls_log)!r}, "a") as f:
                        f.write(json.dumps({{"turn": turns}}) + "\\n")
                    tid = msg["params"]["threadId"]
                    turn_id = f"turn-{{turns}}"
                    print(json.dumps({{"id": rid, "result": {{"turn": {{"id": turn_id}}}}}}), flush=True)
                    print(json.dumps({{"method": "turn/completed", "params": {{
                        "threadId": tid,
                        "turn": {{
                            "id": turn_id,
                            "status": "failed",
                            "error": {{"message": "workspace routing discovery failed", "codexErrorInfo": "other"}},
                        }},
                    }}}}), flush=True)
        ''')

        bridge, events, completed_calls = self._run_bridge(fake, retry_delays=(0.01, 0.01))
        self.assertEqual(len(calls_log.read_text().splitlines()), 3)
        self.assertEqual(bridge._turn_retry_count, 2)
        self.assertEqual(completed_calls, [])
        last_status = events[-1][1]
        self.assertEqual(last_status['status'], 'failed')
        self.assertIn('自动重试 2 次后仍失败', last_status['error'])
        self.assertIn('workspace routing discovery failed', last_status['error'])

    def test_permanent_error_does_not_retry_and_propagates_immediately(self):
        calls_log = self.root / 'turns_perm.jsonl'
        fake = _make_fake_codex(self.root, f'''
            import json, sys
            for raw in sys.stdin:
                msg = json.loads(raw)
                method = msg.get("method")
                rid = msg.get("id")
                if method == "initialize":
                    print(json.dumps({{"id": rid, "result": {{}}}}), flush=True)
                elif method == "thread/resume":
                    print(json.dumps({{"id": rid, "result": {{"thread": {{"id": msg["params"]["threadId"]}}}}}}), flush=True)
                elif method == "turn/start":
                    with open({str(calls_log)!r}, "a") as f:
                        f.write("1\\n")
                    tid = msg["params"]["threadId"]
                    print(json.dumps({{"id": rid, "result": {{"turn": {{"id": "t1"}}}}}}), flush=True)
                    print(json.dumps({{"method": "turn/completed", "params": {{
                        "threadId": tid,
                        "turn": {{
                            "id": "t1",
                            "status": "failed",
                            "error": {{"message": "invalid_request: model not found"}},
                        }},
                    }}}}), flush=True)
        ''')

        bridge, events, completed_calls = self._run_bridge(fake)
        self.assertEqual(len(calls_log.read_text().splitlines()), 1)
        self.assertEqual(bridge._turn_retry_count, 0)
        self.assertEqual(completed_calls, [])
        self.assertEqual(events[-1][1]['status'], 'failed')
        self.assertIn('model not found', events[-1][1]['error'])

    def test_mid_turn_transient_error_after_tool_item_does_not_retry(self):
        calls_log = self.root / 'turns_mid.jsonl'
        fake = _make_fake_codex(self.root, f'''
            import json, sys
            for raw in sys.stdin:
                msg = json.loads(raw)
                method = msg.get("method")
                rid = msg.get("id")
                if method == "initialize":
                    print(json.dumps({{"id": rid, "result": {{}}}}), flush=True)
                elif method == "thread/resume":
                    print(json.dumps({{"id": rid, "result": {{"thread": {{"id": msg["params"]["threadId"]}}}}}}), flush=True)
                elif method == "turn/start":
                    with open({str(calls_log)!r}, "a") as f:
                        f.write("1\\n")
                    tid = msg["params"]["threadId"]
                    print(json.dumps({{"id": rid, "result": {{"turn": {{"id": "t1"}}}}}}), flush=True)
                    print(json.dumps({{"method": "item/started", "params": {{"item": {{"id": "c1", "type": "commandExecution"}}}}}}), flush=True)
                    print(json.dumps({{"method": "turn/completed", "params": {{
                        "threadId": tid,
                        "turn": {{
                            "id": "t1",
                            "status": "failed",
                            "error": {{"message": "connection reset by peer"}},
                        }},
                    }}}}), flush=True)
        ''')

        bridge, events, completed_calls = self._run_bridge(fake)
        self.assertEqual(len(calls_log.read_text().splitlines()), 1)
        self.assertEqual(bridge._turn_retry_count, 0)
        self.assertEqual(events[-1][1]['status'], 'failed')
        self.assertIn('connection reset by peer', events[-1][1]['error'])

    def test_codex_rollout_watcher_records_and_clears_task_complete_error(self):
        import threading
        sid = '01a23fd9-f605-7353-9777-f1c5bb02420a'
        sdir = self.root / 'sessions' / '2026' / '12' / '04'
        sdir.mkdir(parents=True)
        rollout = sdir / f'rollout-2026-12-04T14-59-38-{sid}.jsonl'
        rollout.write_text(
            json.dumps({
                'timestamp': '2026-12-04T07:00:00.533Z',
                'type': 'event_msg',
                'payload': {
                    'type': 'task_complete',
                    'turn_id': 't1',
                    'last_agent_message': None,
                    'error': {'message': 'workspace routing discovery failed', 'codex_error_info': 'other'},
                    'duration_ms': 20580,
                },
            }) + '\n',
            encoding='utf-8',
        )

        class DummyBoard:
            def __init__(self):
                self.lock = threading.RLock()
                self.observed_since = 0.0
                self.excluded_sessions = set()
                self.rollout_paths = {}
                self.sessions = {sid: {'session_id': sid, 'provider': 'codex', 'status': 'running'}}

            def record_rollout_event(self, *_a, **_kw):
                pass

        board = DummyBoard()
        offsets, active_turns, stats_by_session = {}, {}, {}
        with (
            patch.object(paths, 'SESSIONS_DIR', self.root / 'sessions'),
            patch.object(codex_watch, 'sync_codex_app_unread', return_value=False),
            patch.object(codex_watch, 'persist_observed'),
        ):
            codex_watch.poll_rollouts_once(board, offsets=offsets, active_turns=active_turns, stats_by_session=stats_by_session)
        self.assertEqual(board.sessions[sid].get('last_error'), 'workspace routing discovery failed')

        # Subsequent clean completion clears last_error
        with rollout.open('a', encoding='utf-8') as f:
            f.write(json.dumps({
                'timestamp': '2026-12-04T07:01:00.000Z',
                'type': 'event_msg',
                'payload': {'type': 'task_complete', 'turn_id': 't2', 'last_agent_message': 'ok', 'duration_ms': 1000},
            }) + '\n')
        with (
            patch.object(paths, 'SESSIONS_DIR', self.root / 'sessions'),
            patch.object(codex_watch, 'sync_codex_app_unread', return_value=False),
            patch.object(codex_watch, 'persist_observed'),
        ):
            codex_watch.poll_rollouts_once(board, offsets=offsets, active_turns=active_turns, stats_by_session=stats_by_session)
        self.assertNotIn('last_error', board.sessions[sid])

    def test_error_notification_before_clean_turn_completed_propagates_failure(self):
        calls_log = self.root / 'turns_safety.jsonl'
        fake = _make_fake_codex(self.root, f'''
            import json, sys
            for raw in sys.stdin:
                msg = json.loads(raw)
                method = msg.get("method")
                rid = msg.get("id")
                if method == "initialize":
                    print(json.dumps({{"id": rid, "result": {{}}}}), flush=True)
                elif method == "thread/resume":
                    print(json.dumps({{"id": rid, "result": {{"thread": {{"id": msg["params"]["threadId"]}}}}}}), flush=True)
                elif method == "turn/start":
                    with open({str(calls_log)!r}, "a") as f:
                        f.write("1\\n")
                    tid = msg["params"]["threadId"]
                    print(json.dumps({{"id": rid, "result": {{"turn": {{"id": "t1"}}}}}}), flush=True)
                    print(json.dumps({{"method": "error", "params": {{
                        "willRetry": False,
                        "error": {{
                            "message": "This request was blocked by our safety systems. Reason: Potentially unintended activity.",
                            "codexErrorInfo": "misalignment_policy_violation",
                        }},
                    }}}}), flush=True)
                    print(json.dumps({{"method": "turn/completed", "params": {{
                        "threadId": tid,
                        "turn": {{"id": "t1", "status": "completed"}},
                    }}}}), flush=True)
        ''')

        bridge, events, completed_calls = self._run_bridge(fake)
        self.assertEqual(len(calls_log.read_text().splitlines()), 1)
        self.assertEqual(bridge._turn_retry_count, 0)
        self.assertEqual(completed_calls, [])
        self.assertEqual(events[-1][1]['status'], 'failed')
        self.assertIn('blocked by our safety systems', events[-1][1]['error'])


if __name__ == '__main__':
    unittest.main()
