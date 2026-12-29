"""Codex bridge process budgets and lossless cold ledger archival."""
from contextlib import closing
import json
import os
from pathlib import Path
import queue
import sqlite3
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

import app_server_bridge as bridge_module
from tatai.core import teams
from tatai.storage.wal_keeper import close_wal_keeper


_FAKE_CODEX = '''
import json
import sys
import time

def emit(message):
    print(json.dumps(message), flush=True)

def complete():
    emit({"method": "turn/completed", "params": {"threadId": thread, "turn": {"id": "turn", "status": "completed"}}})

for raw in sys.stdin:
    msg = json.loads(raw)
    method = msg.get("method")
    rpc = msg.get("id")
    if method == "initialize":
        emit({"id": rpc, "result": {}})
    elif method == "thread/start":
        thread = "00000000-0000-4000-8000-000000000099"
        emit({"id": rpc, "result": {"thread": {"id": thread}}})
    elif method == "thread/name/set":
        emit({"id": rpc, "result": {}})
    elif method == "model/list":
        emit({"id": rpc, "result": {"data": [{"id": "gpt-6.2-sol"}]}})
    elif method == "thread/resume":
        thread = msg["params"]["threadId"]
        emit({"id": rpc, "result": {"thread": {"id": thread}}})
    elif method == "turn/start":
        prompt = msg["params"]["input"][0]["text"]
        emit({"id": rpc, "result": {"turn": {"id": "turn"}}})
        if prompt == "exit":
            sys.exit(0)
        if prompt == "done":
            complete()
        if prompt == "done-and-exit":
            complete()
            sys.exit(0)
        if prompt == "activity":
            for _ in range(2):
                time.sleep(0.58)
                emit({"method": "item/agentMessage/delta", "params": {"delta": "working"}})
            complete()
        if prompt in ("tool-done", "tool-then-hold", "tool-hold"):
            emit({"method": "item/started", "params": {"item": {"id": "cmd", "type": "commandExecution"}}})
            if prompt != "tool-hold":
                time.sleep(0.7)
                emit({"method": "item/completed", "params": {"itemId": "cmd", "item": {"type": "commandExecution"}}})
                if prompt == "tool-done":
                    complete()
        if prompt == "retry-notices":
            for _ in range(8):
                time.sleep(0.2)
                emit({"method": "error", "params": {"willRetry": True, "error": {"message": "retrying"}}})
            complete()
        if prompt == "approval":
            emit({"id": 101, "method": "item/commandExecution/requestApproval",
                  "params": {"command": "echo approved", "itemId": "cmd", "turnId": "turn"}})
        if prompt == "question":
            emit({"id": 102, "method": "item/tool/requestUserInput",
                  "params": {"turnId": "turn", "questions": [{"id": "q", "question": "Continue?"}]}})
    elif method == "turn/interrupt":
        emit({"id": rpc, "result": {}})
        complete()
    elif rpc in (101, 102):
        complete()
'''


class CodexBridgeLimitTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        fake = self.root / 'fake-codex'
        fake.write_text(f'#!{sys.executable}\n' + _FAKE_CODEX, encoding='utf-8')
        fake.chmod(0o755)
        self.cli = self.enterContext(patch.object(bridge_module, 'resolve_codex_cli', return_value=str(fake)))
        self.enterContext(patch.dict(os.environ, {'TOWER_MAX_CODEX_BRIDGES': '1'}))
        self.bridges = []
        self.addCleanup(self.stop_bridges)

    def new_bridge(self, prompt, *, approval_store=None, lane='worker'):
        events = []
        running = threading.Event()
        question = threading.Event()

        def changed(_, **fields):
            events.append(fields)
            if fields.get('turn_id'):
                running.set()
            if fields.get('awaiting_question'):
                question.set()

        bridge = bridge_module.AppServerBridge(
            f'root-{len(self.bridges)}', prompt, changed, self.root / 'companion.log',
            approval_store=approval_store, permission_tier=bridge_module.apolicy.ASK,
            lane=lane,
        )
        bridge.test_events = events
        bridge.test_running = running
        bridge.test_question = question
        return bridge

    def start(self, bridge):
        thread = threading.Thread(target=bridge.run, daemon=True)
        self.bridges.append((bridge, thread))
        thread.start()
        return thread

    def stop_bridges(self):
        for bridge, thread in self.bridges:
            if thread.is_alive():
                bridge.interrupt_requested.set()
        for bridge, thread in self.bridges:
            thread.join(timeout=6)

    def wait_for_queue(self, count):
        deadline = time.monotonic() + 2
        with bridge_module._bridge_slots:
            while bridge_module.bridge_runtime_stats()['waiting_count'] != count:
                remaining = deadline - time.monotonic()
                self.assertGreater(remaining, 0, bridge_module.bridge_runtime_stats())
                bridge_module._bridge_slots.wait(timeout=min(remaining, 0.02))

    def assert_finished(self, thread):
        thread.join(timeout=3)
        self.assertFalse(thread.is_alive())

    def test_queued_cancel_wakes_immediately_and_release_starts_next_bridge(self):
        holder = self.new_bridge('hold')
        held = self.start(holder)
        self.assertTrue(holder.test_running.wait(timeout=2))
        first = self.new_bridge('done')
        canceled = self.start(first)
        self.wait_for_queue(1)
        second = self.new_bridge('done')
        admitted = self.start(second)
        self.wait_for_queue(2)
        stats = bridge_module.bridge_runtime_stats()
        self.assertEqual(stats['active_count'], 1)
        self.assertEqual(stats['max_concurrent'], 1)
        self.assertEqual(stats['active_pids'], [holder.process.pid])
        stats['active_pids'].clear()
        self.assertEqual(bridge_module.bridge_runtime_stats()['active_pids'], [holder.process.pid])

        first.interrupt_requested.set()
        canceled.join(timeout=0.4)
        self.assertFalse(canceled.is_alive())
        self.assertIsNone(first.process)
        self.assertEqual(first.test_events[-1]['error'], bridge_module.STOPPED_ERROR)
        self.assertIsNone(second.process)
        self.assertEqual(bridge_module.bridge_runtime_stats()['waiting_count'], 1)

        holder.interrupt()
        self.assert_finished(held)
        self.assert_finished(admitted)
        self.assertEqual(second.test_events[-1]['status'], 'completed')
        self.assertIsNotNone(holder.process.poll())
        self.assertEqual(bridge_module.bridge_runtime_stats()['active_count'], 0)
        self.assertEqual(bridge_module.bridge_runtime_stats()['waiting_count'], 0)

    def test_slot_timeout_and_spawn_failure_leave_no_reservation(self):
        holder = self.new_bridge('hold')
        held = self.start(holder)
        self.assertTrue(holder.test_running.wait(timeout=2))
        with patch.object(bridge_module, 'BRIDGE_SLOT_WAIT_TIMEOUT', 0.05):
            blocked = self.new_bridge('done')
            blocked.run()
        self.assertIsNone(blocked.process)
        self.assertIn('排队等待超过', blocked.test_events[-1]['error'])
        holder.interrupt()
        self.assert_finished(held)

        self.cli.return_value = str(self.root / 'no-executable')
        failed = self.new_bridge('done')
        failed.run()
        self.assertEqual(failed.test_events[-1]['status'], 'failed')
        self.assertEqual(bridge_module.bridge_runtime_stats()['active_count'], 0)
        self.assertEqual(bridge_module.bridge_runtime_stats()['active_pids'], [])

    def test_abandoned_thread_start_cancels_its_queued_launch(self):
        holder = self.new_bridge('hold')
        held = self.start(holder)
        self.assertTrue(holder.test_running.wait(timeout=2))
        startup = self.new_bridge('done')
        startup.start_params = {'cwd': str(self.root)}
        queued = self.start(startup)
        self.wait_for_queue(1)
        self.assertFalse(startup.thread_ready.wait(timeout=0.01))
        self.assert_finished(queued)
        self.assertEqual(startup.start_error, bridge_module.STOPPED_ERROR)
        self.assertIsNone(startup.process)
        holder.interrupt()
        self.assert_finished(held)

    def test_idle_reaps_and_process_exit_does_not_count_as_idle(self):
        initial = bridge_module.bridge_runtime_stats()['reaped_idle_count']
        silent = self.new_bridge('hold')
        silent.IDLE_RECEIVE_TIMEOUT_SECONDS = 0.08
        with patch.object(silent, '_interrupt_idle_turn', wraps=silent._interrupt_idle_turn) as interrupt:
            silent.run()
        interrupt.assert_called_once()
        self.assertIn('未返回消息', silent.test_events[-1]['error'])
        self.assertIn('未返回消息', silent.log_path.read_text())
        self.assertIsNotNone(silent.process.poll())
        self.assertEqual(bridge_module.bridge_runtime_stats()['reaped_idle_count'], initial + 1)

        exited = self.new_bridge('exit')
        self.assert_finished(self.start(exited))
        self.assertEqual(exited.test_events[-1]['status'], 'failed')
        self.assertIn('Codex', exited.test_events[-1]['error'])
        self.assertEqual(bridge_module.bridge_runtime_stats()['reaped_idle_count'], initial + 1)

        completed = self.new_bridge('done-and-exit')
        self.assert_finished(self.start(completed))
        self.assertEqual(completed.test_events[-1]['status'], 'completed')

    def test_messages_extend_idle_deadline(self):
        working = self.new_bridge('activity')
        working.IDLE_RECEIVE_TIMEOUT_SECONDS = 0.8
        self.assert_finished(self.start(working))
        self.assertEqual(working.test_events[-1]['status'], 'completed')
        self.assertEqual(working.latest_agent_text, 'workingworking')
        self.assertFalse(working._idle_reap)

    def test_model_idle_timeout_is_typed_and_shorter_than_tool_budget(self):
        silent = self.new_bridge('hold')
        silent.MODEL_IDLE_RECEIVE_TIMEOUT_SECONDS = 0.08
        silent.IDLE_RECEIVE_TIMEOUT_SECONDS = 3.0
        timeout_type = bridge_module.BridgeTimeoutError
        with patch.object(bridge_module, 'BridgeTimeoutError', wraps=timeout_type) as timeout:
            silent.run()
        timeout.assert_called_once()
        error = timeout_type(timeout.call_args.args[0])
        self.assertIsInstance(error, bridge_module.BridgeError)
        self.assertTrue(error.is_timeout)
        self.assertIn('未返回消息', str(error))
        self.assertIn('等待模型响应超时', str(error))
        self.assertTrue(silent._idle_reap)

    def test_local_tool_budget_and_completion_restore_model_timeout(self):
        for prompt in ('tool-done', 'tool-then-hold', 'tool-hold'):
            with self.subTest(prompt=prompt):
                working = self.new_bridge(prompt)
                working.MODEL_IDLE_RECEIVE_TIMEOUT_SECONDS = 0.08
                working.IDLE_RECEIVE_TIMEOUT_SECONDS = 1.2
                working.run()
                if prompt == 'tool-done':
                    self.assertEqual(working.test_events[-1]['status'], 'completed')
                    self.assertFalse(working._idle_reap)
                    self.assertEqual(working._active_tool_items, set())
                else:
                    phase = '工具执行超时' if prompt == 'tool-hold' else '等待模型响应超时'
                    self.assertIn(phase, working.test_events[-1]['error'])
                    self.assertTrue(working._idle_reap)

    def test_retry_notices_do_not_extend_model_idle_deadline(self):
        working = self.new_bridge('retry-notices')
        working.MODEL_IDLE_RECEIVE_TIMEOUT_SECONDS = 0.3
        working.IDLE_RECEIVE_TIMEOUT_SECONDS = 3.0
        working.run()
        self.assertTrue(working._idle_reap)
        self.assertIn('等待模型响应超时', working.test_events[-1]['error'])

    def test_all_local_item_types_and_fallback_ids_are_tracked(self):
        working = self.new_bridge('hold')
        for item_type in bridge_module._LOCAL_TOOL_ITEM_TYPES:
            working.handle_message({'method': 'item/started', 'params': {
                'itemId': item_type, 'item': {'type': item_type},
            }})
        working.handle_message({'method': 'item/started', 'params': {
            'item': {'id': 'model', 'type': 'reasoning'},
        }})
        self.assertEqual(working._active_tool_items, set(bridge_module._LOCAL_TOOL_ITEM_TYPES))
        working.handle_message({'method': 'turn/completed', 'params': {}})
        self.assertEqual(working._active_tool_items, set())

    def test_approval_pause_survives_empty_receives_and_resumes(self):
        ticks = queue.Queue()
        store = Mock()
        store.auto_resolve.return_value = None
        opened = queue.Queue()

        def open_ticket(**fields):
            opened.put(fields['on_decide'])
            return {'id': 'ticket'}

        store.open.side_effect = open_ticket
        waiting = self.new_bridge('approval', approval_store=store)
        receive = waiting.receive

        def record_timeout(timeout=60):
            try:
                return receive(timeout=timeout)
            except bridge_module._ReceiveTimeout:
                ticks.put(timeout)
                raise

        with (
            patch.dict(os.environ, {'TOWER_CODEX_BRIDGE_IDLE_TIMEOUT': '0.08'}),
            patch.object(waiting, 'receive', side_effect=record_timeout),
        ):
            t = self.start(waiting)
            answer = opened.get(timeout=2)
            self.assertEqual(ticks.get(timeout=2), 0.5)
            self.assertEqual(ticks.get(timeout=2), 0.5)
            self.assertIsNone(waiting.process.poll())
            answer(SimpleNamespace(decision=bridge_module.amodel.ALLOW_ONCE))
            self.assert_finished(t)
        self.assertEqual(waiting.test_events[-1]['status'], 'completed')
        self.assertFalse(waiting._idle_reap)

    def test_blocking_question_wait_does_not_consume_idle_budget(self):
        waiting = self.new_bridge('question')
        waiting.IDLE_RECEIVE_TIMEOUT_SECONDS = 0.05
        thread = self.start(waiting)
        self.assertTrue(waiting.test_question.wait(timeout=2))
        # This is a delay in the test fixture, not the bridge wait loop.
        self.assertFalse(threading.Event().wait(timeout=0.15))
        self.assertIsNone(waiting.process.poll())
        waiting.question_reply.put_nowait({'q': ['yes']})
        self.assert_finished(thread)
        self.assertEqual(waiting.test_events[-1]['status'], 'completed')
        self.assertFalse(waiting._idle_reap)

    def test_wait_for_thread_ready_excludes_slot_queue_wait_from_startup_timeout(self):
        holder = self.new_bridge('hold')
        held = self.start(holder)
        self.assertTrue(holder.test_running.wait(timeout=2))

        startup = self.new_bridge('done')
        startup.start_params = {'cwd': str(self.root)}
        queued = self.start(startup)
        self.wait_for_queue(1)

        # Hold the worker slot longer than startup_timeout (0.15s); releasing at 0.25s
        # must still let startup complete once it acquires the slot.
        release_timer = threading.Timer(0.25, holder.interrupt)
        release_timer.start()
        self.addCleanup(release_timer.cancel)
        ready = bridge_module.wait_for_bridge_thread_ready(
            startup, startup_timeout=0.15, slot_wait_timeout=2.0,
        )
        self.assertTrue(ready)
        self.assertIsNone(startup.start_error)
        self.assertEqual(startup.task_id, '00000000-0000-4000-8000-000000000099')
        startup.proceed.set()
        self.assert_finished(held)
        self.assert_finished(queued)
        self.assertEqual(startup.test_events[-1]['status'], 'completed')

    def test_short_rpc_pool_is_isolated_from_full_worker_slots(self):
        self.assertEqual(bridge_module.MAX_CONCURRENT_APP_SERVERS, 12)
        self.assertEqual(bridge_module.MAX_CONCURRENT_SHORT_RPCS, 4)
        holder = self.new_bridge('hold')
        held = self.start(holder)
        self.assertTrue(holder.test_running.wait(timeout=2))
        self.assertEqual(bridge_module.bridge_runtime_stats()['active_count'], 1)

        # Worker pool is saturated (TOWER_MAX_CODEX_BRIDGES=1), yet short metadata /
        # archive RPCs must complete immediately on their dedicated short-RPC pool.
        results = bridge_module.query_app_server([('model/list', {})], timeout=5)
        self.assertEqual(results, [{'data': [{'id': 'gpt-6.2-sol'}]}])
        stats = bridge_module.bridge_runtime_stats()
        self.assertEqual(stats['active_count'], 1)
        self.assertEqual(stats['short_rpc_active_count'], 0)
        self.assertEqual(stats['short_rpc_waiting_count'], 0)

        holder.interrupt()
        self.assert_finished(held)

    def test_priority_lane_bypasses_saturated_worker_slots(self):
        with patch.dict(os.environ, {'TOWER_MAX_CODEX_BRIDGES': '3', 'TOWER_MAX_CONCURRENT_WORKERS': '5'}):
            # limit_total=3 -> limit_worker=2 + 1 reserved priority slot
            w1 = self.new_bridge('hold', lane='worker')
            w2 = self.new_bridge('hold', lane='worker')
            t1, t2 = self.start(w1), self.start(w2)
            self.assertTrue(w1.test_running.wait(timeout=2))
            self.assertTrue(w2.test_running.wait(timeout=2))

            # 3rd worker queues behind the 2 active workers
            w3 = self.new_bridge('done', lane='worker')
            t3 = self.start(w3)
            self.wait_for_queue(1)

            # Priority lane immediately acquires the reserved 3rd slot and finishes
            prio = self.new_bridge('done', lane='priority')
            tp = self.start(prio)
            self.assert_finished(tp)
            self.assertEqual(prio.test_events[-1]['status'], 'completed')

            # Queued 3rd worker is still waiting until a worker slot frees
            self.assertIsNone(w3.process)
            w1.interrupt()
            w2.interrupt()
            self.assert_finished(t1)
            self.assert_finished(t2)
            self.assert_finished(t3)
            self.assertEqual(w3.test_events[-1]['status'], 'completed')

    def test_bridge_strips_companion_pipe_env_and_reaps_process_group_orphans(self):
        env_probe = self.root / 'env-probe.json'
        orphan_pid_file = self.root / 'orphan.pid'
        fake_orphan_codex = self.root / 'fake-codex-pg'
        fake_orphan_codex.write_text(
            f'#!{sys.executable}\n'
            'import json, os, subprocess, sys\n'
            f'open({str(env_probe)!r}, "w").write(json.dumps({{"pipe": os.environ.get("CODEX_APP_TOOLS_PIPE_PATH"), "pgid": os.getpgrp(), "pid": os.getpid()}}))\n'
            'child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])\n'
            f'open({str(orphan_pid_file)!r}, "w").write(str(child.pid))\n'
            'def emit(m): print(json.dumps(m), flush=True)\n'
            'for raw in sys.stdin:\n'
            '    msg = json.loads(raw)\n'
            '    m, rpc = msg.get("method"), msg.get("id")\n'
            '    if m == "initialize": emit({"id": rpc, "result": {}})\n'
            '    elif m == "thread/resume": emit({"id": rpc, "result": {"thread": {"id": msg["params"]["threadId"]}}})\n'
            '    elif m == "turn/start":\n'
            '        emit({"id": rpc, "result": {"turn": {"id": "turn"}}})\n'
            '        emit({"method": "turn/completed", "params": {"threadId": msg["params"]["threadId"], "turn": {"id": "turn", "status": "completed"}}})\n'
            '        sys.exit(0)\n',
            encoding='utf-8',
        )
        fake_orphan_codex.chmod(0o755)
        with patch.object(bridge_module, 'resolve_codex_cli', return_value=str(fake_orphan_codex)), \
             patch.dict(os.environ, {'CODEX_APP_TOOLS_PIPE_PATH': '/tmp/should-not-leak.sock'}):
            b = self.new_bridge('done')
            t = self.start(b)
            self.assert_finished(t)
        self.assertEqual(b.test_events[-1]['status'], 'completed')
        probe = json.loads(env_probe.read_text(encoding='utf-8'))
        self.assertIsNone(probe['pipe'])
        self.assertEqual(probe['pgid'], probe['pid'])
        self.assertNotEqual(probe['pgid'], os.getpgrp())
        orphan_pid = int(orphan_pid_file.read_text(encoding='utf-8').strip())
        # Verify the spawned grandchild in the bridge process group was reaped
        deadline = time.monotonic() + 2.0
        alive = True
        while time.monotonic() < deadline:
            try:
                os.kill(orphan_pid, 0)
            except ProcessLookupError:
                alive = False
                break
            time.sleep(0.05)
        self.assertFalse(alive, f'orphan pid {orphan_pid} survived process group cleanup')

    def test_overflow_and_http_4xx_error_classification(self):
        # Structured http_status=413 and overflow error codes
        self.assertTrue(bridge_module.is_payload_or_context_overflow_error('', http_status=413))
        for code in (
            'contextWindowExceeded',
            'context_length_exceeded',
            'payload_too_large',
            'request_too_large',
            'request_entity_too_large',
        ):
            self.assertTrue(bridge_module.is_payload_or_context_overflow_error('', code), code)
        for text in (
            'unexpected status 413 Payload Too Large: Entry too big',
            'HTTP 413 error from gateway',
            'status=413',
            'maximum context length exceeded',
            'input is too long for this model',
            'prompt is too long',
            'request body too large',
        ):
            self.assertTrue(bridge_module.is_payload_or_context_overflow_error(text), text)
        # Bare number 413 must NOT false-positive
        for benign in (
            'line 413 failed with assertion error',
            'issue #413 is still open',
            'processed 413 items',
            '503 Service Unavailable',
            'HTTP 429 rate limit exceeded',
        ):
            self.assertFalse(bridge_module.is_payload_or_context_overflow_error(benign), benign)

        # Structured extraction preserves httpStatusCode inside codexErrorInfo
        nested_err = {
            'message': 'unexpected status 413 Payload Too Large: Entry too big',
            'codexErrorInfo': {'httpConnectionFailed': {'httpStatusCode': 413}},
        }
        msg, code, status = bridge_module._extract_codex_error_details(nested_err)
        self.assertEqual(msg, 'unexpected status 413 Payload Too Large: Entry too big')
        self.assertEqual(code, 'httpConnectionFailed')
        self.assertEqual(status, 413)
        self.assertEqual(bridge_module._extract_codex_error_message(nested_err), (msg, code))

        # Transient classification: 413 / contextWindowExceeded / 400 / 422 are non-transient
        self.assertFalse(bridge_module._is_transient_codex_turn_error(
            'unexpected status 413 Payload Too Large: Entry too big', 'httpConnectionFailed', http_status=413,
        ))
        self.assertFalse(bridge_module._is_transient_codex_turn_error(
            'upstream gateway rejected request', 'httpConnectionFailed', http_status=413,
        ))
        self.assertFalse(bridge_module._is_transient_codex_turn_error(
            'context limit reached', 'contextWindowExceeded',
        ))
        self.assertFalse(bridge_module._is_transient_codex_turn_error(
            'bad request', 'httpConnectionFailed', http_status=400,
        ))
        self.assertFalse(bridge_module._is_transient_codex_turn_error(
            'HTTP 422 Unprocessable Entity', 'httpConnectionFailed',
        ))
        # 429 / 408 / 502 / 503 / network error remain transient
        self.assertTrue(bridge_module._is_transient_codex_turn_error(
            'HTTP 429 Too Many Requests', 'httpConnectionFailed', http_status=429,
        ))
        self.assertTrue(bridge_module._is_transient_codex_turn_error(
            'HTTP 408 Request Timeout', 'httpConnectionFailed', http_status=408,
        ))
        self.assertTrue(bridge_module._is_transient_codex_turn_error(
            '502 Bad Gateway', 'httpConnectionFailed', http_status=502,
        ))
        self.assertTrue(bridge_module._is_transient_codex_turn_error(
            '503 Service Unavailable', 'httpConnectionFailed', http_status=503,
        ))
        self.assertTrue(bridge_module._is_transient_codex_turn_error(
            'connection reset by peer', 'networkError',
        ))

    def test_bridge_does_not_retry_413_but_retries_503(self):
        turns_file = self.root / 'turns.json'
        fake_err_codex = self.root / 'fake-codex-err'
        fake_err_codex.write_text(
            f'#!{sys.executable}\n'
            'import json, sys\n'
            f'turns_file = {str(turns_file)!r}\n'
            'count = 0\n'
            'def emit(m): print(json.dumps(m), flush=True)\n'
            'for raw in sys.stdin:\n'
            '    msg = json.loads(raw)\n'
            '    m, rpc = msg.get("method"), msg.get("id")\n'
            '    if m == "initialize": emit({"id": rpc, "result": {}})\n'
            '    elif m == "thread/resume": emit({"id": rpc, "result": {"thread": {"id": msg["params"]["threadId"]}}})\n'
            '    elif m == "turn/start":\n'
            '        count += 1\n'
            '        open(turns_file, "w").write(json.dumps({"count": count}))\n'
            '        prompt = msg["params"]["input"][0]["text"]\n'
            '        tid = msg["params"]["threadId"]\n'
            '        emit({"id": rpc, "result": {"turn": {"id": f"turn-{count}"}}})\n'
            '        if prompt == "fail-413":\n'
            '            emit({"method": "turn/completed", "params": {"threadId": tid, "turn": {"id": f"turn-{count}", "status": "failed", "error": {"message": "unexpected status 413 Payload Too Large: Entry too big", "codexErrorInfo": {"httpConnectionFailed": {"httpStatusCode": 413}}}}}})\n'
            '        elif prompt == "fail-503-once":\n'
            '            if count == 1:\n'
            '                emit({"method": "turn/completed", "params": {"threadId": tid, "turn": {"id": f"turn-{count}", "status": "failed", "error": {"message": "503 Service Unavailable", "codexErrorInfo": {"httpConnectionFailed": {"httpStatusCode": 503}}}}}})\n'
            '            else:\n'
            '                emit({"method": "turn/completed", "params": {"threadId": tid, "turn": {"id": f"turn-{count}", "status": "completed"}}})\n',
            encoding='utf-8',
        )
        fake_err_codex.chmod(0o755)
        with patch.object(bridge_module, 'resolve_codex_cli', return_value=str(fake_err_codex)):
            b413 = self.new_bridge('fail-413')
            b413.TRANSIENT_TURN_RETRY_DELAYS = (0.01, 0.01)
            self.assert_finished(self.start(b413))
            self.assertEqual(b413._turn_retry_count, 0)
            self.assertEqual(json.loads(turns_file.read_text(encoding='utf-8'))['count'], 1)
            self.assertEqual(b413.test_events[-1]['status'], 'failed')
            self.assertIn('413', b413.test_events[-1]['error'])

            b503 = self.new_bridge('fail-503-once')
            b503.TRANSIENT_TURN_RETRY_DELAYS = (0.01, 0.01)
            self.assert_finished(self.start(b503))
            self.assertEqual(b503._turn_retry_count, 1)
            self.assertEqual(json.loads(turns_file.read_text(encoding='utf-8'))['count'], 2)
            self.assertEqual(b503.test_events[-1]['status'], 'completed')


class ColdLedgerArchiveTests(unittest.TestCase):
    def setUp(self):
        self.data = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.addCleanup(close_wal_keeper, self.data)
        self.addCleanup(teams._invalidate_cache)
        self.now = time.time()
        self.old = self.now - 40 * 86400
        self.archive = self.data / 'teams-archive.sqlite3'

    def seed(self, roots):
        with closing(teams._open_db(self.data, write=True)) as conn:
            conn.execute('BEGIN IMMEDIATE')
            with conn:
                for sid, state, updated, dates in roots:
                    conn.execute('INSERT INTO team_sessions VALUES (?, ?, ?, ?)',
                                 (sid, '{}', json.dumps(state), updated))
                    conn.executemany(
                        'INSERT INTO team_ledger(root_session_id, entry_kind, role_id, text, meta_json, created_at) '
                        'VALUES (?, ?, ?, ?, ?, ?)',
                        [(sid, 'role_reply', 'lead', f'{sid} 历史 {i}', '{ "x": [1,2] }', date)
                         for i, date in enumerate(dates)],
                    )

    def rows(self, path):
        with closing(sqlite3.connect(path)) as conn:
            return conn.execute('SELECT * FROM team_ledger ORDER BY seq').fetchall()

    def archive_entries(self, **kwargs):
        return teams.archive_cold_ledger_entries(data_dir=self.data, **kwargs)

    def test_dry_run_and_retention_move_only_cold_old_rows_losslessly(self):
        self.assertEqual(self.archive_entries(dry_run=True)['archived_rows'], 0)
        self.assertFalse(teams._db_file(self.data).exists())
        self.seed([
            ('cold', {'status': 'idle', 'last_turn_outcome': 'completed'}, self.old, [self.old] * 5),
            ('mixed', {'status': 'completed'}, self.old, [self.old, self.now, self.old, self.old]),
            ('recent', {'status': 'idle'}, self.now, [self.old] * 4),
            ('running', {'status': 'running'}, self.old, [self.old] * 4),
            ('paused', {'status': 'paused_checkpoint'}, self.old, [self.old] * 4),
            ('async', {'status': 'idle', 'last_turn_outcome': 'awaiting_async'}, self.old, [self.old] * 4),
            ('checkpoint', {'status': 'idle', 'checkpoint': {'kind': 'human'}}, self.old, [self.old] * 4),
        ])
        source = teams._db_file(self.data)
        before = self.rows(source)
        stamp_before = teams.ledger_stamp('cold', self.data)
        forecast = self.archive_entries(keep_recent_per_session=2, dry_run=True)
        self.assertEqual(forecast, {
            'archived_sessions': 2, 'archived_rows': 4, 'kept_rows': 5,
            'archive_path': str(self.archive), 'dry_run': True,
        })
        self.assertFalse(self.archive.exists())
        self.assertEqual(self.rows(source), before)
        self.assertEqual(teams.ledger_stamp('cold', self.data), stamp_before)

        actual = self.archive_entries(keep_recent_per_session=2)
        self.assertEqual(actual, dict(forecast, dry_run=False))
        moved = self.rows(self.archive)
        self.assertEqual(moved, before[:3] + before[5:6])
        self.assertEqual(sorted(self.rows(source) + moved), before)
        self.assertEqual(teams.ledger_stamp('cold', self.data).split(':')[2], '2')
        self.assertEqual(self.archive_entries(keep_recent_per_session=2)['archived_rows'], 0)

    def test_archive_commit_survives_source_delete_failure_and_retries(self):
        self.seed([('cold', {'status': 'stopped'}, self.old, [self.old] * 4)])
        source = teams._db_file(self.data)
        before = self.rows(source)
        with closing(teams._open_db(self.data, write=True)) as conn:
            conn.execute("CREATE TRIGGER stop_delete BEFORE DELETE ON team_ledger "
                         "BEGIN SELECT RAISE(ABORT, 'simulate interrupted cleanup'); END")
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'simulate interrupted cleanup'):
            self.archive_entries(keep_recent_per_session=1)
        self.assertEqual(self.rows(self.archive), before[:3])
        self.assertEqual(self.rows(source), before)
        with closing(teams._open_db(self.data, write=True)) as conn:
            conn.execute('DROP TRIGGER stop_delete')
        self.assertEqual(self.archive_entries(keep_recent_per_session=1)['archived_rows'], 3)
        self.assertEqual(self.rows(self.archive), before[:3])
        self.assertEqual(self.rows(source), before[3:])

    def test_conflicting_archive_copy_and_symlink_cannot_delete_hot_rows(self):
        self.seed([('cold', {'status': 'failed'}, self.old, [self.old] * 4)])
        source = teams._db_file(self.data)
        before = self.rows(source)
        self.archive.symlink_to(source)
        with self.assertRaises(PermissionError):
            self.archive_entries(keep_recent_per_session=1)
        self.assertEqual(self.rows(source), before)
        self.archive.unlink()

        self.archive_entries(keep_recent_per_session=1)
        with closing(teams._open_db(self.data, write=True)) as conn:
            conn.executemany('INSERT INTO team_ledger VALUES (?, ?, ?, ?, ?, ?, ?)', before[:3])
        with closing(sqlite3.connect(self.archive)) as conn, conn:
            conn.execute("UPDATE team_ledger SET text='conflict' WHERE seq=?", (before[0][0],))
        with self.assertRaisesRegex(sqlite3.IntegrityError, '源记录不一致'):
            self.archive_entries(keep_recent_per_session=1)
        self.assertEqual(self.rows(source), before)


class AidenPerModelCooldownTests(unittest.TestCase):
    def setUp(self):
        bridge_module.clear_aiden_model_cooldowns()
        self.addCleanup(bridge_module.clear_aiden_model_cooldowns)

    def test_mark_exhausted_aligns_to_quota_reset_and_falls_back_to_ttl(self):
        now = 1_700_000_000.0
        reset_at = now + 3600.0
        with patch.object(bridge_module.time, 'time', return_value=now), \
             patch.object(bridge_module, '_read_aiden_gw_config', return_value='http://127.0.0.1:4100/v1'), \
             patch.object(bridge_module, '_loopback_listening', return_value=True), \
             patch.object(
                 bridge_module,
                 '_fetch_aiden_json',
                 return_value={
                     'data': [{
                         'model': 'gpt-6.1-sol',
                         'quota_available_percent': 0.0,
                         'quota_reset_time_ms': int(reset_at * 1000),
                     }],
                 },
             ):
            until, source = bridge_module.mark_aiden_model_exhausted(
                'aiden_gw/gpt-6.1-sol', reason='daily_exhausted', fallback_ttl_secs=120.0,
            )
            self.assertEqual(source, 'quota_reset')
            self.assertAlmostEqual(until, reset_at, places=3)
            info = bridge_module.get_aiden_model_cooldown_info('gpt-6.1-sol')
            self.assertIsNotNone(info)
            self.assertAlmostEqual(info['until'], reset_at, places=3)
            self.assertEqual(info['reason'], 'daily_exhausted')

        # Fallback to TTL when gateway offline or reset timestamp missing/out-of-range
        bridge_module.clear_aiden_model_cooldowns()
        with patch.object(bridge_module.time, 'time', return_value=now), \
             patch.object(bridge_module, '_read_aiden_gw_config', return_value='http://127.0.0.1:4100/v1'), \
             patch.object(bridge_module, '_loopback_listening', return_value=False):
            until_ttl, source_ttl = bridge_module.mark_aiden_model_exhausted(
                'gpt-6.1-terra', reason='offline_429', fallback_ttl_secs=90.0,
            )
            self.assertEqual(source_ttl, 'ttl')
            self.assertAlmostEqual(until_ttl, now + 90.0, places=3)

        # Out-of-range resetsAt (> 86700s) also falls back to TTL
        bridge_module.clear_aiden_model_cooldowns()
        with patch.object(bridge_module.time, 'time', return_value=now), \
             patch.object(bridge_module, 'aiden_model_quota_reset_at', return_value=now + 100000.0):
            until_oob, source_oob = bridge_module.mark_aiden_model_exhausted(
                'aiden_gw/gpt-6.1-sol', reason='oob', fallback_ttl_secs=75.0,
            )
            self.assertEqual(source_oob, 'ttl')
            self.assertAlmostEqual(until_oob, now + 75.0, places=3)

    def test_bare_and_prefixed_lookup_expiry_cleanup_and_model_isolation(self):
        now = 2_000_000_000.0
        with patch.object(bridge_module.time, 'time', return_value=now):
            bridge_module.mark_aiden_model_cooldown('gpt-6.1-sol', reason='quota', until=now + 30.0)
            # Bare and prefixed lookup both hit
            self.assertTrue(bridge_module.is_aiden_model_in_cooldown('gpt-6.1-sol'))
            self.assertTrue(bridge_module.is_aiden_model_in_cooldown('aiden_gw/gpt-6.1-sol'))
            self.assertTrue(bridge_module.is_aiden_model_in_cooldown('AIDEN_GW/GPT-6.1-SOL'))
            info = bridge_module.get_aiden_model_cooldown_info('aiden_gw/gpt-6.1-sol')
            self.assertEqual(info, {'until': now + 30.0, 'reason': 'quota'})

            # Independent Aiden model is completely unaffected
            self.assertFalse(bridge_module.is_aiden_model_in_cooldown('gpt-6.1-terra'))
            self.assertFalse(bridge_module.is_aiden_model_in_cooldown('aiden_gw/gpt-6.1-terra'))
            self.assertIsNone(bridge_module.get_aiden_model_cooldown_info('gpt-6.1-terra'))

            # Prefixed write also hits bare lookup
            bridge_module.mark_aiden_model_cooldown('aiden_gw/gpt-6.1-terra', reason='terra_429', ttl_secs=60.0)
            self.assertTrue(bridge_module.is_aiden_model_in_cooldown('gpt-6.1-terra'))

        # After 31s, gpt-6.1-sol expires and cleans both keys, while gpt-6.1-terra remains active
        with patch.object(bridge_module.time, 'time', return_value=now + 31.0):
            self.assertIsNone(bridge_module.get_aiden_model_cooldown_info('aiden_gw/gpt-6.1-sol'))
            self.assertFalse(bridge_module.is_aiden_model_in_cooldown('gpt-6.1-sol'))
            self.assertNotIn('gpt-6.1-sol', bridge_module._AIDEN_MODEL_COOLDOWNS)
            self.assertNotIn('aiden_gw/gpt-6.1-sol', bridge_module._AIDEN_MODEL_COOLDOWNS)
            self.assertTrue(bridge_module.is_aiden_model_in_cooldown('gpt-6.1-terra'))

    def test_timeout_and_transient_errors_do_not_lock_24h_when_quota_is_healthy(self):
        now = 1_798_088_494.0
        reset_at = now + 76862.0  # ~21.35h later
        healthy_payload = {
            'data': [{
                'model': 'gemini-4-neon',
                'quota_available_percent': 87.53,
                'quota_reset_time_ms': int(reset_at * 1000),
            }],
        }
        exhausted_payload = {
            'data': [{
                'model': 'gemini-4-neon',
                'quota_available_percent': 0.0,
                'quota_reset_time_ms': int(reset_at * 1000),
            }],
        }
        # 1) 120s timeout / upstream stream aborted with 87.53% remaining quota -> skipped_transient, no cooldown
        with patch.object(bridge_module.time, 'time', return_value=now), \
             patch.object(bridge_module, '_read_aiden_gw_config', return_value='http://127.0.0.1:24336/v1'), \
             patch.object(bridge_module, '_loopback_listening', return_value=True), \
             patch.object(bridge_module, '_fetch_aiden_json', return_value=healthy_payload):
            for kwargs in (
                {'reason': "Command 'codex' timed out after 120 seconds", 'is_timeout': True},
                {'reason': 'upstream stream error: aborted', 'is_timeout': False},
                {'reason': 'Codex 超过 240 秒未返回消息（等待模型响应超时），已停止本轮并回收进程，请重试'},
                {'reason': 'Codex 超过 900 秒未返回消息，已停止本轮并回收进程，请重试'},
            ):
                until, source = bridge_module.mark_aiden_model_exhausted('aiden_gw/gemini-4-neon', **kwargs)
                self.assertEqual((until, source), (0.0, 'skipped_transient'))
                self.assertFalse(bridge_module.is_aiden_model_in_cooldown('gemini-4-neon'))
                self.assertFalse(bridge_module.is_aiden_model_in_cooldown('aiden_gw/gemini-4-neon'))
                self.assertTrue(bridge_module.is_aiden_unavailable_error(kwargs['reason']))

            # 2) 429 / 503 with 87.53% remaining quota -> short transient_ttl (60s), never 24h resetsAt
            for reason in ('HTTP 429 rate limit', '503 Service Unavailable'):
                bridge_module.clear_aiden_model_cooldowns()
                until, source = bridge_module.mark_aiden_model_exhausted(
                    'aiden_gw/gemini-4-neon', reason=reason, fallback_ttl_secs=600.0, transient_ttl_secs=60.0,
                )
                self.assertEqual(source, 'transient_ttl')
                self.assertAlmostEqual(until, now + 60.0, places=3)
                self.assertLess(until, reset_at - 3600.0)
                info = bridge_module.get_aiden_model_cooldown_info('gemini-4-neon')
                self.assertIsNotNone(info)
                self.assertAlmostEqual(info['until'], now + 60.0, places=3)

        # 3) Real 0% quota still aligns to 24h resetsAt (quota_reset)
        bridge_module.clear_aiden_model_cooldowns()
        with patch.object(bridge_module.time, 'time', return_value=now), \
             patch.object(bridge_module, '_read_aiden_gw_config', return_value='http://127.0.0.1:24336/v1'), \
             patch.object(bridge_module, '_loopback_listening', return_value=True), \
             patch.object(bridge_module, '_fetch_aiden_json', return_value=exhausted_payload):
            until, source = bridge_module.mark_aiden_model_exhausted(
                'aiden_gw/gemini-4-neon', reason='HTTP 429 quota exhausted',
            )
            self.assertEqual(source, 'quota_reset')
            self.assertAlmostEqual(until, reset_at, places=3)

    def test_clear_aiden_model_cooldown_is_isolated_and_clears_quota_cache(self):
        now = 2_100_000_000.0
        base = 'http://127.0.0.1:24336/v1'
        with patch.object(bridge_module.time, 'time', return_value=now):
            bridge_module.mark_aiden_model_cooldown('aiden_gw/gemini-4-neon', reason='stale', until=now + 3600.0)
            bridge_module.mark_aiden_model_cooldown('aiden_gw/gpt-6.1-sol', reason='other', until=now + 3600.0)
            with bridge_module._AIDEN_ROUTE_LOCK:
                bridge_module._AIDEN_QUOTA_PCT_CACHE[(base, 'gemini-4-neon')] = {'ts': now, 'pct': 0.0}
                bridge_module._AIDEN_QUOTA_PCT_CACHE[(base, 'gpt-6.1-sol')] = {'ts': now, 'pct': 12.0}

            self.assertTrue(bridge_module.clear_aiden_model_cooldown('aiden_gw/gemini-4-neon'))
            self.assertFalse(bridge_module.clear_aiden_model_cooldown('aiden_gw/gemini-4-neon'))
            self.assertFalse(bridge_module.is_aiden_model_in_cooldown('gemini-4-neon'))
            self.assertFalse(bridge_module.is_aiden_model_in_cooldown('aiden_gw/gemini-4-neon'))
            self.assertNotIn((base, 'gemini-4-neon'), bridge_module._AIDEN_QUOTA_PCT_CACHE)

            # Unrelated model cooldown & quota cache remain untouched
            self.assertTrue(bridge_module.is_aiden_model_in_cooldown('gpt-6.1-sol'))
            self.assertIn((base, 'gpt-6.1-sol'), bridge_module._AIDEN_QUOTA_PCT_CACHE)


class CodexBrowserMcpBridgeTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def _make_exec(self, rel_path, content='#!/bin/sh\nexit 0\n'):
        path = self.root / rel_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding='utf-8')
        path.chmod(0o755)
        return path

    def test_resolve_chrome_devtools_mcp_symlink_js_shebang_and_native(self):
        fake_node = self._make_exec('bin/node')
        js_target = self.root / 'pkg' / 'build' / 'src' / 'bin' / 'chrome-devtools-mcp.js'
        js_target.parent.mkdir(parents=True, exist_ok=True)
        js_target.write_text('console.log("ok");\n', encoding='utf-8')
        js_link = self.root / 'links' / 'mcp-link'
        js_link.parent.mkdir(parents=True, exist_ok=True)
        js_link.symlink_to(js_target)

        with patch.dict(os.environ, {
            'TOWER_NODE_BIN': str(fake_node),
            'TOWER_CHROME_DEVTOOLS_MCP_BIN': str(js_link),
        }):
            resolved = bridge_module.resolve_chrome_devtools_mcp()
        self.assertEqual(resolved, (str(fake_node), [os.path.realpath(str(js_target))]))

        # Extensionless file with node shebang also wraps with resolved node
        shebang_entry = self._make_exec('shebang/chrome-devtools-mcp', '#!/usr/bin/env node\nconsole.log(1);\n')
        with patch.dict(os.environ, {
            'TOWER_NODE_BIN': str(fake_node),
            'TOWER_CHROME_DEVTOOLS_MCP_BIN': str(shebang_entry),
        }):
            resolved_shebang = bridge_module.resolve_chrome_devtools_mcp()
        self.assertEqual(resolved_shebang, (str(fake_node), [os.path.realpath(str(shebang_entry))]))

        # Native executable without .js/.mjs or node shebang returns (real_path, [])
        native_bin = self._make_exec('native/chrome-devtools-mcp', '#!/bin/sh\necho native\n')
        with patch.dict(os.environ, {'TOWER_CHROME_DEVTOOLS_MCP_BIN': str(native_bin)}):
            resolved_native = bridge_module.resolve_chrome_devtools_mcp()
        self.assertEqual(resolved_native, (os.path.realpath(str(native_bin)), []))

        # DATA_DIR/tools/chrome-devtools-mcp discovery works when env var is unset
        data_dir = self.root / 'data'
        tool_js = data_dir / 'tools' / 'chrome-devtools-mcp' / 'build' / 'src' / 'index.js'
        tool_js.parent.mkdir(parents=True, exist_ok=True)
        tool_js.write_text('export {};\n', encoding='utf-8')
        from tatai import paths as tatai_paths
        with patch.dict(os.environ, {'TOWER_NODE_BIN': str(fake_node), 'TOWER_CHROME_DEVTOOLS_MCP_BIN': ''}), \
             patch.object(tatai_paths, 'DATA_DIR', data_dir), \
             patch.object(bridge_module.shutil, 'which', return_value=None):
            resolved_data = bridge_module.resolve_chrome_devtools_mcp()
        self.assertEqual(resolved_data, (str(fake_node), [os.path.realpath(str(tool_js))]))

    def test_launch_command_browser_mcp_flags_path_and_user_config_preservation(self):
        codex_home = self.root / 'codex_home'
        codex_home.mkdir()
        (codex_home / 'config.toml').write_text(
            '[mcp_servers.node_repl]\ncommand = "node"\n',
            encoding='utf-8',
        )
        fake_node = self._make_exec('custom_node_dir/node')
        mcp_js = self.root / 'mcp' / 'chrome-devtools-mcp.js'
        mcp_js.parent.mkdir(parents=True, exist_ok=True)
        mcp_js.write_text('console.log(1);\n', encoding='utf-8')

        channel = {
            'codex_profile': None,
            'model_provider': 'aiden_gw',
            'provider_info': {'base_url': 'http://127.0.0.1:24336/v1'},
            'wire_model': 'gpt-6.1-terra',
            'is_official': False,
        }

        # 1) enable_browser_mcp=False -> no browser MCP args, PATH unchanged
        bridge_off = bridge_module.AppServerBridge(
            'task-off', 'hi', lambda *a, **kw: None, self.root / 'off.log',
            model_provider='aiden_gw', enable_browser_mcp=False,
        )
        env_off = {'PATH': '/usr/bin', 'CODEX_HOME': str(codex_home)}
        with patch.object(bridge_module, '_read_aiden_gw_config', return_value='http://127.0.0.1:24336/v1'), \
             patch.object(bridge_module, '_ensure_aiden_gateway_running', return_value=True), \
             patch.object(bridge_module, 'resolve_chrome_devtools_mcp', return_value=(str(fake_node), [str(mcp_js)])):
            cmd_off = bridge_off._launch_command('/fake/codex', channel, env_off)
        self.assertFalse(any('chrome_devtools' in arg or 'chrome_isolated' in arg for arg in cmd_off))
        self.assertFalse(any('node_repl' in arg for arg in cmd_off))
        self.assertEqual(env_off['PATH'], '/usr/bin')
        self.assertIn('model_provider="aiden_gw"', cmd_off)

        # 2) enable_browser_mcp=True -> injects both MCPs, prepends PATH, never touches node_repl, keeps aiden_gw lock
        bridge_on = bridge_module.AppServerBridge(
            'task-on', 'hi', lambda *a, **kw: None, self.root / 'on.log',
            model_provider='aiden_gw', enable_browser_mcp=True,
        )
        env_on = {'PATH': '/usr/bin', 'CODEX_HOME': str(codex_home)}
        with patch.object(bridge_module, '_read_aiden_gw_config', return_value='http://127.0.0.1:24336/v1'), \
             patch.object(bridge_module, '_ensure_aiden_gateway_running', return_value=True), \
             patch.object(bridge_module, 'resolve_chrome_devtools_mcp', return_value=(str(fake_node), [str(mcp_js)])):
            cmd_on = bridge_on._launch_command('/fake/codex', channel, env_on)

        self.assertIn('model_provider="aiden_gw"', cmd_on)
        self.assertFalse(any('node_repl' in arg for arg in cmd_on))
        self.assertEqual(env_on['PATH'], f'{fake_node.parent}{os.pathsep}/usr/bin')
        self.assertIn(f'mcp_servers.chrome_devtools.command={json.dumps(str(fake_node))}', cmd_on)
        self.assertIn(
            f'mcp_servers.chrome_devtools.args={json.dumps([str(mcp_js), "--autoConnect"])}',
            cmd_on,
        )
        self.assertIn(f'mcp_servers.chrome_isolated.command={json.dumps(str(fake_node))}', cmd_on)
        self.assertIn(
            f'mcp_servers.chrome_isolated.args={json.dumps([str(mcp_js), "--isolated", "--headless"])}',
            cmd_on,
        )

        # 3) Existing user-configured chrome_devtools in config.toml is never overwritten
        (codex_home / 'config.toml').write_text(
            '[mcp_servers.node_repl]\ncommand = "node"\n'
            '[mcp_servers."chrome_devtools"]\ncommand = "/custom/mcp"\n',
            encoding='utf-8',
        )
        env_existing = {'PATH': f'{fake_node.parent}{os.pathsep}/usr/bin', 'CODEX_HOME': str(codex_home)}
        with patch.object(bridge_module, '_read_aiden_gw_config', return_value='http://127.0.0.1:24336/v1'), \
             patch.object(bridge_module, '_ensure_aiden_gateway_running', return_value=True), \
             patch.object(bridge_module, 'resolve_chrome_devtools_mcp', return_value=(str(fake_node), [str(mcp_js)])):
            cmd_existing = bridge_on._launch_command('/fake/codex', channel, env_existing)
        self.assertFalse(any('mcp_servers.chrome_devtools.' in arg for arg in cmd_existing))
        self.assertTrue(any('mcp_servers.chrome_isolated.' in arg for arg in cmd_existing))
        self.assertFalse(any('node_repl' in arg for arg in cmd_existing))
        # PATH not duplicated when already present
        self.assertEqual(env_existing['PATH'], f'{fake_node.parent}{os.pathsep}/usr/bin')

        # 4) Company channel with codex_profile keeps profile overrides intact alongside browser MCP
        (codex_home / 'ark-connector.config.toml').write_text(
            'model = "gpt-6.2-sol"\n'
            '[model_providers.ark]\n'
            'base_url = "https://ark.example.internal/v1"\n'
            'wire_api = "responses"\n',
            encoding='utf-8',
        )
        profile_channel = {
            'codex_profile': 'ark-connector',
            'model_provider': 'ark',
            'provider_info': None,
            'wire_model': 'gpt-6.2-sol',
            'is_official': False,
        }
        bridge_profile = bridge_module.AppServerBridge(
            'task-profile', 'hi', lambda *a, **kw: None, self.root / 'profile.log',
            model_provider='ark', codex_profile='ark-connector', enable_browser_mcp=True,
        )
        env_profile = {'PATH': '/usr/bin', 'CODEX_HOME': str(codex_home)}
        with patch.object(bridge_module, 'resolve_chrome_devtools_mcp', return_value=(str(fake_node), [str(mcp_js)])):
            cmd_profile = bridge_profile._launch_command('/fake/codex', profile_channel, env_profile)
        self.assertIn('model_provider="ark"', cmd_profile)
        self.assertTrue(any('mcp_servers.chrome_isolated.' in arg for arg in cmd_profile))
        self.assertFalse(any('node_repl' in arg for arg in cmd_profile))

    def test_read_codex_mcp_server_names_regex_fallback_and_quoted_names(self):
        codex_home = self.root / 'codex_regex'
        codex_home.mkdir()
        (codex_home / 'config.toml').write_text(
            '[mcp_servers.bare_one]\n'
            '[mcp_servers."quoted_two"]\n'
            "[mcp_servers.'single_three']\n"
            '[mcp_servers.nested_four.env]\n',
            encoding='utf-8',
        )
        with patch.object(bridge_module, 'tomllib', None):
            names = bridge_module._read_codex_mcp_server_names(codex_home)
        self.assertEqual(names, {'bare_one', 'quoted_two', 'single_three', 'nested_four'})

    def test_launch_codex_followup_forwards_enable_browser_mcp_only_to_bridge(self):
        from tatai.hosts.codex import turns as codex_turns

        board = SimpleNamespace(
            lock=threading.Lock(),
            sessions={},
            followups={},
            update_followup=lambda *a, **kw: None,
        )
        mock_bridge = Mock()
        mock_perms = Mock()
        mock_perms.ttl_for.return_value = 60

        with patch.object(codex_turns.cli_restart_resume, 'prepare_inflight_cli_turn', return_value={}) as prep_mock, \
             patch.object(codex_turns.cli_restart_resume, 'record_inflight_cli_turn'), \
             patch.object(codex_turns, '_find_codex_rollout', return_value=None), \
             patch.object(codex_turns.cli_continuations, 'get', return_value=None), \
             patch.object(codex_turns, 'board_permissions', return_value=mock_perms), \
             patch.object(codex_turns, 'board_approvals', return_value=Mock()), \
             patch.object(codex_turns, 'effective_endpoint', return_value='codex_cli'), \
             patch.object(codex_turns, 'effective_tier', return_value=bridge_module.apolicy.TURBO), \
             patch.object(codex_turns, '_set_followup_state'), \
             patch.object(codex_turns.followup_outbox, 'sync_from_followup'), \
             patch.object(codex_turns, 'AppServerBridge', return_value=mock_bridge) as bridge_cls:
            codex_turns.launch_codex_followup(
                board,
                'sess-browser',
                clean_prompt='open page',
                cwd=str(self.root),
                effort='medium',
                image_paths=[],
                model='aiden_gw/gpt-6.1-terra',
                prompt='open page',
                read_only=False,
                request_id='req-1',
                stage='followup',
                model_provider='aiden_gw',
                enable_browser_mcp=True,
            )

        self.assertNotIn('enable_browser_mcp', prep_mock.call_args.kwargs)
        self.assertTrue(bridge_cls.call_args.kwargs['enable_browser_mcp'])
        self.assertEqual(bridge_cls.call_args.kwargs['model_provider'], 'aiden_gw')
        mock_bridge.start.assert_called_once()
