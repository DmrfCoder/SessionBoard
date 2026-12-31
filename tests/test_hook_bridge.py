"""Policy merging, team isolation and transport failure cases for Tower's Hook gateway."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import StringIO
import json
import os
from pathlib import Path
import shlex
import socket
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
import uuid
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

import antigravity_hook_dispatch
import session_hosts
from antigravity_followups import delivery_text
from tatai import paths
from tatai.core import hook_bridge, team_orchestrator, teams, worktree_guard, worktree_integrator
from tatai.core.board import Board
from tatai.web.handler import Handler
from tatai.web.handlers import antigravity as antigravity_handler
from tatai.web.handlers import worktree as worktree_handlers
from tests.test_worktree_core import GitWorktreeFixture
from tests.test_team_archive_policy import _MockLarkAIServer, _write_extension

ROOT = 'root-session'
WORKER = 'reviewer-session'


class HookBridgeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data = Path(tmp.name)
        patcher = patch.object(paths, 'DATA_DIR', self.data)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.board = SimpleNamespace(lock=threading.RLock(), sessions={}, followups={})
        env = patch.dict('os.environ', {'LARKAI_HOOK_BRIDGE_DISABLED': '0', 'LARKAI_BRIDGE_DISABLED': '0',
                                        'TOWER_HOOK_EXTENSIONS_DIR': str(self.data / 'extensions')})
        env.start()
        self.addCleanup(env.stop)

    def event(self, name, **fields):
        return {'hook_event_name': name, 'provider': 'codex', 'session_id': ROOT, **fields}

    def apply(self, event, local=None):
        return hook_bridge.merge_output(event, local, hook_bridge.request_policy(self.board, event))

    def request(self, name, **fields):
        return hook_bridge.request_policy(self.board, self.event(name, **fields))

    def register_extension(self, extension_id, server=None, **fields):
        token = self.data / f'{extension_id}.token'
        token.write_text(server.expected_token if server else 'test-token', encoding='utf-8')
        _write_extension(self.data / 'extensions', extension_id,
                         server.url if server else 'http://127.0.0.1:41000', token, **fields)
        return token

    def antigravity_hook_handler(self, *, decide=None):
        handler = antigravity_handler.AntigravityHandlers()
        handler.server = self.board
        handler.read_plugin_json = Mock()
        handler.send_json = Mock()
        handler.antigravity_decide = decide or Mock(return_value=({}, None, False, None))
        handler._record_antigravity_activity_locked = Mock()
        handler._finish_antigravity_activity_io = Mock()
        return handler

    def test_post_tool_use_requires_explicit_extension_subscription(self):
        server = _MockLarkAIServer()
        self.addCleanup(server.close)
        self.register_extension('archive', server)
        self.register_extension('workflow', server)

        with patch.object(hook_bridge, 'ThreadPoolExecutor', wraps=hook_bridge.ThreadPoolExecutor) as pool:
            self.assertEqual(self.request('PostToolUse'), {})
            self.assertEqual(server.requests, [])
            pool.assert_not_called()

            self.register_extension('explicit', server, events=['PostToolUse'])
            self.assertEqual(self.request('PostToolUse'), {})
            request, = server.requests
            self.assertEqual(request['headers']['x-tower-extension-id'], 'explicit')
            self.assertEqual(request['body']['hook_event_name'], 'PostToolUse')
            pool.assert_not_called()

    def archive_turn(self, board, event, provider, host_root):
        return ({'turn_id': event.get('turn_id', 'archive-turn'),
                 'phase': event.get('test_phase', 'continuation'),
                 'is_new_user_turn': event.get('test_new_turn', False)}, {}, None)

    def test_archive_workers_share_coordinator_snapshot_without_http_fanout(self):
        self.enable_team()
        server = _MockLarkAIServer(handler_fn=lambda *args: (200, {'additionalContext': '主控只读摘要'}))
        self.addCleanup(server.close)
        self.register_extension('archive', server, events=['UserPromptSubmit'])
        with patch.object(hook_bridge, '_turn_payload', side_effect=self.archive_turn):
            self.assertEqual(self.request('UserPromptSubmit', test_new_turn=True), {'context': '主控只读摘要'})
            with ThreadPoolExecutor(max_workers=8) as pool:
                outputs = list(pool.map(lambda i: self.request(
                    'UserPromptSubmit', session_id=f'child-{i}', team_root_session_id=ROOT,
                    is_coordinator=False, archive_mode='read_only'), range(16)))
            self.assertEqual(outputs, [{'context': '主控只读摘要'}] * 16)
            self.assertEqual(len(server.requests), 1)
            for i in range(16):
                guard = self.board._hook_policy_guard[(('codex', f'child-{i}'), 'archive')]
                self.assertTrue(guard.initial_prompt_entry_settled)
                self.assertTrue(guard.jit_entry_attempted)
        snapshot = self.board._hook_entry_contexts[(ROOT, 'archive')]
        self.assertEqual(snapshot.contexts, ('主控只读摘要',))
        self.assertEqual(snapshot.turn_id, 'archive-turn')
        self.assertGreater(snapshot.fetched_at, 0)

    def test_archive_hot_coordinator_returns_without_wait_and_deduplicates_refresh(self):
        self.enable_team()
        self.register_extension('archive', events=['UserPromptSubmit'])
        started, release = threading.Event(), threading.Event()
        requests = []

        def respond(extension, payload):
            requests.append(payload)
            if len(requests) == 1:
                return {'additionalContext': '旧摘要'}
            started.set()
            if not release.wait(3):
                raise AssertionError('refresh was not released')
            return {'additionalContext': '新摘要'}

        with patch.object(hook_bridge, '_turn_payload', side_effect=self.archive_turn), \
                patch.object(hook_bridge, '_request_extension', side_effect=respond), \
                ThreadPoolExecutor(max_workers=1) as pool:
            self.request('UserPromptSubmit', test_new_turn=True)
            try:
                # The refresh remains deliberately blocked while the foreground must return.
                output = pool.submit(self.request, 'UserPromptSubmit').result(timeout=1)
                self.assertEqual(output, {'context': '旧摘要'})
                self.assertTrue(started.wait(1))
                self.assertEqual(self.request('UserPromptSubmit'), {'context': '旧摘要'})
                self.assertEqual(len(requests), 2)
            finally:
                release.set()
                self.wait_archive_refresh()
            self.assertEqual(self.board._hook_entry_contexts[(ROOT, 'archive')].contexts, ('新摘要',))

    def wait_archive_refresh(self):
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            with self.board.lock:
                if not self.board._hook_entry_refreshes:
                    return
            time.sleep(0.005)
        self.fail('archive refresh did not finish')

    def test_archive_new_user_turn_is_synchronous_and_overwrites_snapshot(self):
        self.enable_team()
        self.register_extension('archive', events=['UserPromptSubmit'])
        with patch.object(hook_bridge, '_turn_payload', side_effect=self.archive_turn), \
                patch.object(hook_bridge, '_request_extension', side_effect=[
                    {'additionalContext': '第一轮'}, {'additionalContext': '第二轮'},
                ]) as post:
            self.request('UserPromptSubmit', test_new_turn=True)
            self.assertEqual(self.request('UserPromptSubmit', test_new_turn=True, turn_id='next-turn'),
                             {'context': '第二轮'})
            self.assertEqual(post.call_count, 2)
            snapshot = self.board._hook_entry_contexts[(ROOT, 'archive')]
            self.assertEqual((snapshot.turn_id, snapshot.contexts), ('next-turn', ('第二轮',)))
            self.assertFalse(self.board._hook_entry_refreshes)

    def test_archive_old_refresh_cannot_overwrite_new_turn(self):
        self.enable_team()
        self.register_extension('archive', events=['UserPromptSubmit'])
        started, release = threading.Event(), threading.Event()

        def respond(extension, payload):
            if payload['turn']['is_new_user_turn']:
                return {'additionalContext': payload['turn']['turn_id']}
            started.set()
            release.wait(3)
            return {'additionalContext': '过期刷新'}

        with patch.object(hook_bridge, '_turn_payload', side_effect=self.archive_turn), \
                patch.object(hook_bridge, '_request_extension', side_effect=respond):
            self.request('UserPromptSubmit', test_new_turn=True)
            try:
                self.assertEqual(self.request('UserPromptSubmit'), {'context': 'archive-turn'})
                self.assertTrue(started.wait(1))
                self.assertEqual(self.request('UserPromptSubmit', test_new_turn=True, turn_id='next-turn'),
                                 {'context': 'next-turn'})
            finally:
                release.set()
                self.wait_archive_refresh()
            self.assertEqual(self.board._hook_entry_contexts[(ROOT, 'archive')].contexts, ('next-turn',))

    def test_archive_failed_refresh_is_silent_and_required_or_recovery_entries_stay_sync(self):
        self.enable_team()
        self.register_extension('archive', events=['UserPromptSubmit'])
        with patch.object(hook_bridge, '_turn_payload', side_effect=self.archive_turn), \
                patch.object(hook_bridge, '_request_extension', side_effect=[
                    {'additionalContext': '摘要'}, RuntimeError('后台不可用'),
                    {'additionalContext': '强制响应'}, {'additionalContext': '恢复响应'},
                ]) as post, patch('sys.stderr', StringIO()) as stderr:
            self.request('UserPromptSubmit', test_new_turn=True)
            self.assertEqual(self.request('UserPromptSubmit'), {'context': '摘要'})
            self.wait_archive_refresh()
            guard = self.board._hook_policy_guard[(('codex', ROOT), 'archive')]
            self.assertFalse(guard.entry_degraded)
            self.assertEqual(stderr.getvalue(), '')
            self.assertEqual(hook_bridge.request_policy(self.board, self.event('UserPromptSubmit'),
                                                       require_response=True), {'context': '强制响应'})
            self.assertEqual(self.request('UserPromptSubmit', test_phase='recovery'), {'context': '恢复响应'})
            self.assertEqual(post.call_count, 4)

    def test_archive_blocked_or_unavailable_entries_are_not_cached(self):
        self.enable_team()
        self.register_extension('archive', events=['UserPromptSubmit'])
        with patch.object(hook_bridge, '_turn_payload', side_effect=self.archive_turn):
            for response in ({'decision': 'deny', 'reason': '拦截', 'additionalContext': '不能继承'},
                             {'continue': False, 'stopReason': '停止', 'additionalContext': '不能继承'},
                             None):
                with self.subTest(response=response), patch.object(hook_bridge, '_request_extension',
                                                                   return_value=response), patch('sys.stderr', StringIO()):
                    self.request('UserPromptSubmit', test_new_turn=True)
                    self.assertNotIn((ROOT, 'archive'), self.board._hook_entry_contexts)

    def test_archive_worker_missing_cache_keeps_entry_but_never_jit_retries(self):
        self.enable_team()
        self.register_extension('archive', events=['UserPromptSubmit'])
        worker = dict(session_id=WORKER, archive_mode='read_only')
        failure = hook_bridge.archive_bridge.TransportResult(error_kind='timeout', retryable=True)
        with patch.object(hook_bridge, '_turn_payload', side_effect=self.archive_turn), \
                patch.object(hook_bridge, '_request_extension', return_value=failure) as post, \
                patch('sys.stderr', StringIO()):
            self.request('UserPromptSubmit', **worker)
            self.assertEqual(post.call_count, 1)
            teams.update_team_state(ROOT, turn_read_only=False)
            self.assertEqual(self.request('PreToolUse', tool_name='Read', **worker), {})
            self.assertEqual(post.call_count, 1)
            self.assertTrue(self.board._hook_policy_guard[(('codex', WORKER), 'archive')].entry_degraded)

    def test_two_extensions_run_in_parallel_and_merge_in_priority_order(self):
        def delayed(context):
            def respond(path, payload, headers):
                time.sleep(0.15)
                return 200, context
            return respond

        first = _MockLarkAIServer('first-token', delayed({
            'additionalContext': '甲', 'hookSpecificOutput': {'additionalContext': '共享'},
        }))
        self.addCleanup(first.close)
        second = _MockLarkAIServer('second-token', delayed({
            'output': {'additionalContext': '共享', 'hookSpecificOutput': {'additionalContext': '乙'},
                       'decision': 'deny', 'reason': '乙拒绝'},
        }))
        self.addCleanup(second.close)
        self.register_extension('alpha', second, priority=20, policy_path='/second')
        self.register_extension('zeta', first, priority=10, policy_path='/first', events=['UserPromptSubmit'])

        start = time.monotonic()
        output = self.apply(self.event('UserPromptSubmit', prompt='合并'))
        elapsed = time.monotonic() - start
        print(f'双回环桩服务（各延迟 0.15s）并行耗时 {elapsed:.3f}s，阈值 0.250s', file=sys.stderr)
        self.assertLess(elapsed, 0.25)
        self.assertEqual(output, {'continue': False, 'stopReason': '乙拒绝', 'hookSpecificOutput': {
            'hookEventName': 'UserPromptSubmit', 'additionalContext': '甲\n\n共享\n\n乙',
        }})
        for server, extension_id, route in ((first, 'zeta', '/first'), (second, 'alpha', '/second')):
            record, = server.requests
            self.assertEqual(record['path'], route)
            self.assertEqual(record['headers']['x-tower-extension-id'], extension_id)
            self.assertEqual(record['headers']['x-board-token'], server.expected_token)

        with patch.object(hook_bridge, 'ThreadPoolExecutor') as pool:
            self.assertEqual(self.request('PreToolUse')['block'], '乙拒绝')
            pool.assert_not_called()
        self.assertEqual(len(first.requests), 1)
        self.assertEqual(len(second.requests), 2)
        with patch.dict(os.environ, {'LARKAI_HOOK_BRIDGE_DISABLED': 'yes'}):
            self.assertEqual(self.request('UserPromptSubmit'), {})
        self.assertEqual(len(first.requests), 1)
        self.assertEqual(len(second.requests), 2)

    def test_extension_denials_merge_all_reason_shapes_and_keep_checkpoint_typed(self):
        self.register_extension('b')
        self.register_extension('a')
        responses = {
            'a': {'reason': '首因', 'permissionDecisionReason': '共享', 'additionalContext': '上下文 A',
                  'hookSpecificOutput': {'permissionDecision': 'deny', 'permissionDecisionReason': '内层原因'}},
            'b': {'continue': False, 'stopReason': '停止原因', 'reason': '共享', 'additionalContext': '上下文 B',
                  'goal_archive_step': 7},
        }
        event = self.event('PreInvocation', provider='antigravity', goal_recovery={
            'step': 7, 'snapshot': None, 'latest_goal_at': 10,
        })
        with patch.object(hook_bridge.archive_bridge, '_post_json',
                          side_effect=lambda path, body, **kw: responses[kw['extension'].id]):
            result = hook_bridge.request_policy(self.board, event)
            self.assertEqual(result, {'block': '首因\n\n共享\n\n内层原因\n\n停止原因',
                                      'context': '上下文 A\n\n上下文 B', 'goal_archive_step': 7, 'enforced': False})
            rendered = hook_bridge.merge_output(event, {}, result)
            self.assertEqual(rendered['terminationBehavior'], 'terminate')
            self.assertEqual(rendered['injectSteps'][0]['errorMessage']['userMessage'], result['block'])
            responses['a']['additionalContext'] = '甲' * 15999
            result = hook_bridge.request_policy(self.board, event)
            self.assertEqual(result['context'], '甲' * 15999 + '\n')
            self.assertNotIn('goal_archive_step', result)
            responses['a']['additionalContext'] = '短上下文'
            responses['b']['goal_archive_step'] = True
            self.assertNotIn('goal_archive_step', hook_bridge.request_policy(self.board, event))

    def test_entry_timeout_preflight_and_read_only_are_isolated_per_extension(self):
        release = threading.Event()

        def slow_entry(path, payload, headers):
            if payload['hook_event_name'] == 'UserPromptSubmit':
                release.wait(1)
                return 200, {}
            return 200, {'decision': 'deny', 'reason': '慢扩展拒绝'}

        slow = _MockLarkAIServer(handler_fn=slow_entry)
        self.addCleanup(slow.close)
        self.addCleanup(release.set)
        fast = _MockLarkAIServer(handler_fn=lambda path, body, headers: (200, {
            'decision': 'deny', 'reason': '健康扩展拒绝',
        } if body['hook_event_name'] == 'PreToolUse' else {'additionalContext': '健康上下文'}))
        self.addCleanup(fast.close)
        self.register_extension('slow', slow)
        self.register_extension('fast', fast)
        # The archive switch has no effect on registered policy endpoints.
        with patch.dict(os.environ, {'LARKAI_BRIDGE_DISABLED': '1'}), \
                patch.object(hook_bridge, 'INITIAL_ENTRY_TIMEOUT', 0.09), patch('sys.stderr', StringIO()):
            self.assertEqual(self.request('UserPromptSubmit'), {'context': '健康上下文'})
            self.assertTrue(hook_bridge.needs_entry_policy_preflight(self.board, 'codex', ROOT))
            self.assertEqual(self.request('PreToolUse'), {'block': '健康扩展拒绝\n\n慢扩展拒绝', 'enforced': False})
            self.assertNotIn('entry_policy_degraded', fast.requests[-1]['body'])
            self.assertTrue(slow.requests[-1]['body']['entry_policy_degraded'])
            slow_token = self.data / 'slow.token'
            slow_token.write_text('wrong-token', encoding='utf-8')
            event = self.event('PreToolUse', tool_name='Bash', enforce_workflow_read_only=True)
            result = hook_bridge.request_policy(self.board, event, require_response=True)
            self.assertEqual(result['block'], '健康扩展拒绝\n\n' + hook_bridge._READONLY_REASON)
            self.assertNotIn('entry_policy_degraded', slow.requests[-1]['body'])
            self.assertEqual(hook_bridge.request_policy(self.board, event)['block'], result['block'])
        (self.data / 'extensions' / 'slow.json').unlink()
        self.assertFalse(hook_bridge.needs_entry_policy_preflight(self.board, 'codex', ROOT))

    def test_extension_http_request_preserves_enforcement_after_entry_degrades(self):
        def respond(path, body, headers):
            if body['hook_event_name'] == 'UserPromptSubmit':
                return 503, {}
            return 200, {'decision': 'deny', 'reason': '扩展拒绝'}

        server = _MockLarkAIServer(handler_fn=respond)
        self.addCleanup(server.close)
        self.register_extension('archive', server)

        with patch('sys.stderr', StringIO()) as stderr:
            self.request('UserPromptSubmit')
        self.assertEqual(len(server.requests), 2)
        self.assertGreater(server.requests[0]['body']['client_timeout_ms'],
                           server.requests[1]['body']['client_timeout_ms'])
        self.assertIn('http_status=503', stderr.getvalue())
        for fields in ({'enforce': True}, {'team_turn_read_only': True}):
            with self.subTest(fields=fields):
                self.assertEqual(self.request('PreToolUse', **fields),
                                 {'block': '扩展拒绝', 'enforced': True})
                body = server.requests[-1]['body']
                self.assertIs(body.get('enforce'), True)
                self.assertNotIn('entry_policy_degraded', body)

        with patch('sys.stderr', new_callable=StringIO):
            self.assertEqual(self.request('PreToolUse', enforce=False), {'block': '扩展拒绝', 'enforced': False})
            self.assertEqual(self.request('PreToolUse', enforce=False), {})
        body = server.requests[-1]['body']
        self.assertNotIn('enforce', body)
        self.assertIs(body.get('entry_policy_degraded'), True)

    def test_transport_retry_uses_remaining_budget_and_skips_other_failures(self):
        bridge = hook_bridge.archive_bridge
        endpoint = bridge._legacy_extension()
        payload = {'client_timeout_ms': 1500}
        for kind, retryable, elapsed, retries in (
            ('http_status', True, 0.1, 1), ('connection_reset', True, 0.1, 1),
            ('connection_error', True, 0.1, 1), ('http_status', True, 1.16, 0),
            ('http_status', False, 0.1, 0), ('connection_refused', False, 0.1, 0),
            ('timeout', True, 0.1, 0),
        ):
            with self.subTest(kind=kind, retryable=retryable, elapsed=elapsed):
                now = 0.0
                failure = bridge.TransportResult(error_kind=kind, retryable=retryable)

                def advance(seconds):
                    nonlocal now
                    now += seconds

                def send(path, request, *, timeout, **kwargs):
                    if now == 0:
                        self.assertEqual(timeout, 1.5)
                        advance(elapsed)
                    else:
                        self.assertAlmostEqual(timeout, 1.32)
                        self.assertEqual(request['client_timeout_ms'], 1320)
                        advance(timeout)
                    return failure

                with patch.object(bridge, 'post_json_result', side_effect=send) as post, \
                        patch.object(hook_bridge, 'monotonic', lambda: now), \
                        patch.object(hook_bridge, 'sleep', side_effect=advance) as wait:
                    result = hook_bridge._request_extension(endpoint, payload)
                self.assertEqual(post.call_count, 1 + retries)
                self.assertEqual(wait.call_count, retries)
                self.assertEqual(result.error_kind, kind)
                self.assertLessEqual(now, 1.5)
                if retries:
                    self.assertEqual(result.elapsed_ms, 1500)

    def test_stop_fuse_releases_only_the_extension_that_repeats(self):
        self.register_extension('a')
        self.register_extension('b', events=['Stop'])
        other_reasons = iter(['另一个原因一', '另一个原因二', '另一个原因三', '另一个原因四'])

        def policy(path, payload, *, extension, **kwargs):
            if extension.id == 'a':
                return {'permissionDecision': 'deny', 'permissionDecisionReason': '同因'}
            return {'continue': False, 'stopReason': next(other_reasons)}

        with patch.object(hook_bridge.archive_bridge, '_post_json', side_effect=policy), \
                patch('sys.stderr', new_callable=StringIO) as stderr:
            for expected in ('同因\n\n另一个原因一', '同因\n\n另一个原因二', '另一个原因三'):
                self.assertEqual(self.request('Stop'), {'block': expected, 'enforced': False})
            self.assertEqual(self.request('Stop'), {})
        self.assertIn("'a'", stderr.getvalue())
        self.assertIn("'b'", stderr.getvalue())
        for field in (f"session_id={ROOT!r}", f"root_session_id={ROOT!r}", "extension.id='a'",
                      "provider=codex", "hook_event_name=Stop", "reason='同因'"):
            self.assertIn(field, stderr.getvalue())
        records = hook_bridge.get_policy_diagnostics(self.board, session_id=ROOT, root_session_id=ROOT)
        self.assertEqual({row['extension_id'] for row in records if row['fused']}, {'a', 'b'})

    def test_pretool_fuse_is_per_extension_and_latched_until_next_turn(self):
        self.register_extension('a')
        self.register_extension('b')
        reasons = iter(('异因一', '异因二', '异因三', '异因四', '异因五', '新轮乙'))

        def respond(path, payload, *, extension, **kwargs):
            if payload['hook_event_name'] != 'PreToolUse':
                return {'ok': True, 'output': {}}
            reason = '同因' if extension.id == 'a' else next(reasons)
            return {'decision': 'deny', 'reason': reason}

        with patch.object(hook_bridge.archive_bridge, '_post_json', side_effect=respond), \
                patch('sys.stderr', new_callable=StringIO) as stderr:
            expected = ('同因\n\n异因一', '同因\n\n异因二', '异因三', None)
            for block in expected:
                self.assertEqual(self.request('PreToolUse', turn_id='turn-1').get('block'), block)
            self.request('PostToolUse')
            self.assertEqual(self.request('PreToolUse', turn_id='turn-1'), {})
            self.assertEqual(self.request('PreToolUse', turn_id='turn-2'),
                             {'block': '同因\n\n新轮乙', 'enforced': False})
        self.assertEqual(stderr.getvalue().count('released PreToolUse'), 2)
        for field in (f"session_id={ROOT!r}", f"root_session_id={ROOT!r}", "extension.id='a'",
                      "provider=codex", "hook_event_name=PreToolUse", "reason='同因'"):
            self.assertIn(field, stderr.getvalue())
        self.assertEqual(hook_bridge.get_policy_diagnostics(self.board, session_id='other', clear=True), [])
        rows = hook_bridge.get_policy_diagnostics(self.board, session_id=ROOT, root_session_id=ROOT, clear=True)
        fused = [(row['extension_id'], row['consecutive_denials']) for row in rows if row['fused']]
        self.assertEqual(fused, [('a', 3), ('b', 4)])
        self.assertEqual(hook_bridge.get_policy_diagnostics(self.board), [])

    def test_pretool_progress_and_new_context_reset_only_the_rejection_streak(self):
        denied = {'decision': 'deny', 'reason': '入口仍未完成'}
        for progress, reply in (('PostToolUse', None), ('UserPromptSubmit', {'additionalContext': '继续方式'}),
                                ('PreToolUse', {'decision': 'allow'})):
            with self.subTest(progress=progress), patch.object(hook_bridge.archive_bridge, '_post_json') as post:
                post.return_value = denied
                for _ in range(2):
                    self.assertIn('block', self.request('PreToolUse'))
                post.return_value = reply
                self.request(progress)
                post.return_value = denied
                self.assertIn('block', self.request('PreToolUse'))
                self.request('Interrupt')

    def test_antigravity_fuse_resets_on_new_execution_without_a_stop(self):
        with patch.object(hook_bridge.archive_bridge, '_post_json',
                          return_value={'ok': True, 'output': {}}) as post, \
                patch('sys.stderr', new_callable=StringIO):
            agy = {'provider': 'antigravity', 'prompt': '检查'}
            self.request('PreInvocation', execution_num=1, invocation_num=1, **agy)
            post.return_value = {'decision': 'deny', 'reason': '等待登记'}
            for _ in range(3):
                self.request('PreToolUse', provider='antigravity')
            post.return_value = {'ok': True, 'output': {}}
            self.request('PreInvocation', execution_num=1, invocation_num=2, **agy)
            post.return_value = {'decision': 'deny', 'reason': '等待登记'}
            self.assertEqual(self.request('PreToolUse', provider='antigravity'), {})
            post.return_value = {'ok': True, 'output': {}}
            self.request('PreInvocation', execution_num=2, invocation_num=1, **agy)
            post.return_value = {'decision': 'deny', 'reason': '等待登记'}
            self.assertIn('block', self.request('PreToolUse', provider='antigravity'))

    def test_soft_fuse_never_suppresses_enforced_or_local_policy(self):
        with patch.object(hook_bridge.archive_bridge, '_post_json', return_value={
            'decision': 'deny', 'reason': '强制检查',
        }), patch('sys.stderr', new_callable=StringIO):
            for _ in range(3):
                policy = self.request('PreToolUse', tool_name='read_file')
            self.assertEqual(policy, {})
            for flag in ('enforce', 'workflow_read_only', 'team_turn_read_only',
                         'team_worker_read_only', 'team_role_read_only'):
                with self.subTest(flag=flag):
                    for _ in range(4):
                        policy = self.request('PreToolUse', tool_name='read_file', **{flag: True})
                        self.assertEqual(policy, {'block': '强制检查', 'enforced': True})
                    policy = self.request('PreToolUse', tool_name='Edit', **{flag: True})
                    self.assertTrue(policy.get('enforced'))
            event = self.event('PreToolUse', tool_name='Bash')
            with patch.object(hook_bridge.archive_bridge, '_post_json', return_value=None):
                self.assertEqual(hook_bridge.request_policy(self.board, event, require_response=True),
                                 {'block': hook_bridge._READONLY_REASON, 'enforced': True})

    def test_diagnostics_are_bounded_and_filter_cli_continuations_by_host_session(self):
        self.enable_team()
        teams.update_team_state(ROOT, turn_read_only=False)
        with patch.object(hook_bridge, '_DIAGNOSTIC_LIMIT', 3), \
                patch.object(hook_bridge.cli_continuations, 'root_for_child',
                             side_effect=lambda sid, provider: WORKER if sid == 'child' else None), \
                patch.object(hook_bridge.archive_bridge, '_post_json',
                             return_value={'decision': 'deny', 'reason': '扩展拒绝'}), \
                patch('sys.stderr', new_callable=StringIO):
            for sid in ('other', 'child', 'child'):
                self.request('Interrupt', session_id=sid)
                for _ in range(3):
                    self.request('PreToolUse', session_id=sid, team_permission_mode='write')
            all_rows = hook_bridge.get_policy_diagnostics(self.board)
            self.assertEqual(len(all_rows), 3)
            all_rows[0]['reason'] = 'mutation outside the lock'
            self.assertEqual(hook_bridge.get_policy_diagnostics(self.board)[0]['reason'], '扩展拒绝')
            self.assertEqual(hook_bridge.get_policy_diagnostics(self.board, session_id=WORKER,
                                                               root_session_id='other', clear=True), [])
            rows = hook_bridge.get_policy_diagnostics(self.board, session_id=WORKER,
                                                       root_session_id=ROOT, clear=True)
        self.assertEqual(len(rows), 3)
        self.assertTrue(all(row['session_id'] == 'child' for row in rows))
        self.assertEqual(hook_bridge.get_policy_diagnostics(self.board), [])

    def enable_team(self):
        cfg = next(p for p in teams.legacy_seed_presets() if p['id'] == 'smart-hub')
        team = teams.enable_team_session(ROOT, cfg)
        coord = team['coordinator_role']
        teams.bind_worker_session(ROOT, coord, ROOT, 'codex')
        teams.bind_worker_session(ROOT, 'verifier', WORKER, 'codex')
        teams.update_team_state(ROOT, status='running', turn_read_only=True, turn_id='workflow-run')

    def test_context_merge_all_native_shapes_and_normalized_payload(self):
        self.board.sessions[ROOT] = {'cwd': '/workspace', 'model': 'model-name'}
        event = self.event('UserPromptSubmit', prompt='检查拓扑', native_session_id='native', turn_id='host-turn')
        local = {'hookSpecificOutput': {'hookEventName': 'UserPromptSubmit', 'additionalContext': 'Tower context'}}
        with patch.object(hook_bridge.archive_bridge, '_post_json', return_value={'additionalContext': 'LarkAI context'}) as post:
            self.assertEqual(self.apply(event, local)['hookSpecificOutput']['additionalContext'], 'Tower context\n\nLarkAI context')
            route, payload = post.call_args.args
            self.assertEqual(route, '/api/hooks/policy')
            self.assertEqual(payload['root_session_id'], ROOT)
            self.assertEqual(payload['native_session_id'], 'native')
            self.assertEqual(payload['turn_id'], 'host-turn')
            self.assertEqual(payload['cwd'], '/workspace')
            self.assertEqual(payload['model'], 'model-name')
            self.assertFalse(payload['is_team_session'])
            self.assertFalse(payload['subagent'])
            self.assertFalse(payload['is_child_continuation'])
            self.assertNotIn('archive_mode', payload)
            self.assertEqual(payload['client_timeout_ms'], 5000)
            self.assertEqual(post.call_args.kwargs['timeout'], 5.0)
            existing = {'systemMessage': {'systemMessage': 'Tower context'}}
            agy = self.event('PreInvocation', provider='antigravity')
            merged = self.apply(agy, {'injectSteps': [existing]})
            self.assertEqual(merged['injectSteps'], [existing, {'systemMessage': {'systemMessage': 'LarkAI context'}}])
            for unsupported in ('PreToolUse', 'Stop'):
                ev = self.event(unsupported, provider='antigravity', tool_name='read_file')
                out = self.apply(ev, {'decision': 'allow'})
                self.assertNotIn('injectSteps', out)
                self.assertEqual(out, {'decision': 'allow'})

    def test_prompt_entry_strips_worktree_prefixes_but_preserves_board_and_team_envelopes(self):
        server = _MockLarkAIServer(handler_fn=lambda *_: (200, {'ok': True, 'output': {}}))
        self.addCleanup(server.close)
        self.register_extension('archive', server)
        context = worktree_guard.build_worktree_prompt_context('/isolated checkout', '/example/main')
        status = worktree_guard.build_worktree_status_block(['分支待合回'])
        workspace = '请在工作目录 /isolated checkout 下处理以下任务：\n\n'
        readonly = worktree_guard.MAIN_READONLY_REASON + '。\n\n'
        legacy = worktree_guard.WORKTREE_DEPLOY_NOTICE + worktree_guard.LEGACY_DEPLOY_HANDOFF_GUIDANCE
        team = (
            '<tower-team-context>\n'
            '<tower-archive-policy>{"archive_mode":"coordinator_write"}</tower-archive-policy>\n'
            '</tower-team-context>\n\n'
        )
        new_prefix = '\n\n'.join((context, worktree_guard.WORKTREE_DEPLOY_CONSTRAINT, status)) + '\n\n'
        for name, provider in (('PreInvocation', 'antigravity'), ('UserPromptSubmit', 'codex')):
            for raw, expected in (
                (new_prefix + team + '1', team + '1'),
                (delivery_text(workspace + new_prefix + team + '1', 'req_board_123'),
                 delivery_text(workspace + team + '1', 'req_board_123')),
                (new_prefix + delivery_text(workspace + readonly + legacy + '\n\n' + team + '1', 'req_board_456'),
                 delivery_text(workspace + team + '1', 'req_board_456')),
            ):
                with self.subTest(event=name, outer=raw.splitlines()[0]):
                    self.request(name, provider=provider, prompt=raw)
                    self.assertEqual(server.requests[-1]['body']['prompt'], expected)

    def test_user_worktree_discussion_and_non_entry_prompt_are_preserved(self):
        server = _MockLarkAIServer(handler_fn=lambda *_: (200, {'ok': True, 'output': {}}))
        self.addCleanup(server.close)
        self.register_extension('archive', server)
        rules = worktree_guard.WORKTREE_DEPLOY_CONSTRAINT
        discussion = f'    请解释这段 Worktree 规则。\n\n{rules}\n\n{worktree_guard.MAIN_READONLY_REASON}。'
        raw = rules + '\n\n' + discussion
        for name, expected in (('UserPromptSubmit', discussion), ('PreToolUse', raw)):
            with self.subTest(event=name):
                self.request(name, prompt=raw)
                self.assertEqual(server.requests[-1]['body']['prompt'], expected)

    def test_prompt_entry_timeout_stays_long_until_first_success_and_after_degradation(self):
        for provider, name in (('antigravity', 'PreInvocation'), ('codex', 'UserPromptSubmit')):
            with self.subTest(provider=provider), patch.object(hook_bridge.archive_bridge, '_post_json') as post:
                def request(timeout, response, event_name=name, prompt='检查拓扑', **extra):
                    post.return_value = response
                    self.request(event_name, provider=provider, prompt=prompt, **extra)
                    self.assertEqual(post.call_args.kwargs['timeout'], timeout)
                    self.assertEqual(post.call_args.args[1]['client_timeout_ms'], int(timeout * 1000))

                allow = {'ok': True, 'output': {}}
                request(1.2, allow, 'SessionStart')
                guard = self.board._hook_policy_guard[((provider, ROOT), None)]
                self.assertFalse(guard.initial_prompt_entry_settled)
                request(5.0, None)
                self.assertTrue(guard.entry_degraded)
                self.assertFalse(guard.initial_prompt_entry_settled)
                request(5.0, {'additionalContext': '档案上下文'})
                self.assertFalse(guard.entry_degraded)
                self.assertTrue(guard.initial_prompt_entry_settled)
                request(3.5, allow, prompt='下一轮')
                request(3.5, None, prompt='再下一轮')
                self.assertTrue(guard.entry_degraded)
                request(5.0, {'additionalContext': '已恢复'}, prompt='再下一轮', entry_policy_degraded=True)
                self.assertFalse(guard.entry_degraded)
                request(3.5, allow)

    def test_needs_entry_policy_preflight_checks_worker_guard_without_creating_it(self):
        def needs():
            return hook_bridge.needs_entry_policy_preflight(self.board, 'antigravity', WORKER, root_session_id=ROOT)

        with patch.object(hook_bridge.archive_bridge, '_read_token', return_value=None) as token, \
                patch.object(hook_bridge.archive_bridge, '_is_disabled', return_value=False) as disabled, \
                patch.object(hook_bridge.archive_bridge, '_post_json', return_value={'ok': True, 'output': {}}) as post:
            self.assertFalse(needs())
            token.return_value = 'test-token'
            with patch.dict('os.environ', {'LARKAI_HOOK_BRIDGE_DISABLED': 'yes'}):
                self.assertFalse(needs())
            disabled.return_value = True
            self.assertFalse(needs())
            disabled.return_value = False
            self.assertTrue(needs())
            self.assertFalse(hasattr(self.board, '_hook_policy_guard'))
            fields = {'provider': 'antigravity', 'session_id': WORKER, 'team_root_session_id': ROOT}
            self.request('PreInvocation', provider='antigravity')
            self.assertTrue(needs())
            self.request('SessionStart', **fields)
            self.assertTrue(needs())
            self.request('PreInvocation', **fields)
            self.assertFalse(needs())
            post.return_value = None
            self.request('PreInvocation', **fields)
            self.assertTrue(needs())

    def test_preflight_reason_and_fallback_diagnostic(self):
        def reason():
            return hook_bridge.entry_policy_preflight_reason(
                self.board, 'antigravity', WORKER, root_session_id=ROOT)
        with patch.object(hook_bridge.archive_bridge, '_read_token', return_value='test-token'), \
                patch.object(hook_bridge.archive_bridge, '_is_disabled', return_value=False):
            self.assertEqual(reason(), 'missing_guard')
            key = (('antigravity', WORKER), None)
            guard = hook_bridge._PolicyGuard()
            self.board._hook_policy_guard = {key: guard}
            self.assertEqual(reason(), 'unsettled')
            guard.entry_degraded = True
            self.assertEqual(reason(), 'entry_degraded')
            guard.entry_degraded = False
            guard.initial_prompt_entry_settled = True
            self.assertIsNone(reason())
            self.board._hook_policy_guard = {}
            with patch.object(hook_bridge, 'request_policy', return_value={'context': 'same'}) as request, \
                    patch('sys.stderr', new=StringIO()) as stderr:
                result = hook_bridge.probe_entry_policy(
                    self.board, provider='antigravity', session_id=WORKER,
                    root_session_id=ROOT, role_id='3-1')
            self.assertEqual(result, {'context': 'same'})
            self.assertEqual(request.call_count, 1)
            record = hook_bridge.get_policy_diagnostics(self.board)[-1]
            self.assertEqual((record['kind'], record['reason']), ('entry_preflight_fallback', 'missing_guard'))
            self.assertIn('reason=missing_guard', stderr.getvalue())
            self.assertEqual(hook_bridge.get_policy_diagnostics(self.board, clear=True), [])
            self.assertEqual(hook_bridge.get_policy_diagnostics(self.board)[-1], record)

    def test_question_answer_settles_missing_and_degraded_worker_entry_guards(self):
        self.register_extension('archive', events=['UserPromptSubmit', 'QuestionAnswered'], protocol_version=2)
        self.board.sessions[WORKER] = {'provider': 'codex', 'team_root_session_id': ROOT,
                                      'root_board_sid': 'host-root'}
        self.assertTrue(hook_bridge.needs_entry_policy_preflight(self.board, 'codex', WORKER, root_session_id=ROOT))
        keys = [('codex', WORKER), ('codex', ROOT), ('codex', 'host-root')]
        unrelated = hook_bridge._PolicyGuard()
        unrelated.entry_degraded = True
        with self.board.lock:
            hook_bridge._policy_guard(self.board, (('codex', 'unrelated-worker'), 'archive'))
            self.board._hook_policy_guard[(('codex', 'unrelated-worker'), 'archive')] = unrelated
            for key in keys[:2]:
                guard = hook_bridge._policy_guard(self.board, (key, 'archive'))
                guard.entry_degraded = True
                guard.unsettled_entry_prompt = '原调查'
        group = {'id': 'binding-question', 'questions': [{'id': 'archive', 'question': '绑定哪份档案？'}]}
        with patch.object(hook_bridge, 'request_policy', return_value={}):
            hook_bridge.notify_question_answered(self.board, WORKER, group, {'archive': '现有档案'},
                                                 delivery_channel='app_server_sync')
        self.assertFalse(hook_bridge.needs_entry_policy_preflight(self.board, 'codex', WORKER, root_session_id=ROOT))
        for key in keys:
            guard = self.board._hook_policy_guard[(key, 'archive')]
            self.assertTrue(guard.initial_prompt_entry_settled)
            self.assertFalse(guard.entry_degraded)
            self.assertIsNone(guard.unsettled_entry_prompt)
        self.assertTrue(unrelated.entry_degraded)
        self.assertFalse(unrelated.initial_prompt_entry_settled)

    def test_question_delivery_failure_does_not_settle_missing_entry(self):
        self.register_extension('archive', events=['UserPromptSubmit', 'QuestionAnswered'], protocol_version=2)
        group = {'id': 'binding-question', 'questions': [{'id': 'archive', 'question': '绑定档案？'}]}
        with patch.object(hook_bridge, 'request_policy', return_value={'_question_answered_delivery_failed': True}):
            result = hook_bridge.notify_question_answered(self.board, WORKER, group, {'archive': '现有'},
                                                         delivery_channel='app_server_sync')
        self.assertTrue(result['_question_answered_delivery_failed'])
        self.assertTrue(hook_bridge.needs_entry_policy_preflight(self.board, 'codex', WORKER, root_session_id=ROOT))

    def test_legacy_failed_question_receipt_keeps_entry_unsettled(self):
        self.register_extension('legacy-entry', events=['UserPromptSubmit'], protocol_version=1)
        group = {'id': 'binding-question', 'questions': [{'id': 'archive', 'question': '绑定档案？'}]}
        with patch.object(hook_bridge, '_request_extension', return_value=None), patch('sys.stderr', StringIO()):
            result = hook_bridge.notify_question_answered(self.board, WORKER, group, {'archive': '现有'},
                                                         delivery_channel='app_server_sync')
        self.assertTrue(result['_question_answered_delivery_failed'])
        self.assertTrue(hook_bridge.needs_entry_policy_preflight(self.board, 'codex', WORKER))

    def test_successful_missing_guard_probe_is_settled_and_failed_probe_stays_degraded(self):
        self.register_extension('archive', events=['UserPromptSubmit'])
        self.assertEqual(hook_bridge.entry_policy_preflight_reason(self.board, 'codex', WORKER), 'missing_guard')
        with self.board.lock:
            root_guard = hook_bridge._policy_guard(self.board, (('codex', ROOT), 'archive'))
            root_guard.entry_degraded = True
        with patch.object(hook_bridge, 'request_policy', return_value={'context': '已召回档案'}):
            result = hook_bridge.probe_entry_policy(self.board, provider='codex', session_id=WORKER,
                                                   root_session_id=ROOT, role_id='2-1')
        self.assertEqual(result['context'], '已召回档案')
        self.assertFalse(hook_bridge.needs_entry_policy_preflight(self.board, 'codex', WORKER))
        self.assertTrue(root_guard.entry_degraded)  # A worker probe cannot settle a different entry.
        guard = self.board._hook_policy_guard[(('codex', WORKER), 'archive')]
        guard.entry_degraded = True
        guard.initial_prompt_entry_settled = False
        with patch.object(hook_bridge, 'request_policy', return_value={}):
            hook_bridge.probe_entry_policy(self.board, provider='codex', session_id=WORKER,
                                          root_session_id=ROOT, role_id='2-1')
        self.assertTrue(guard.entry_degraded)
        self.assertTrue(hook_bridge.needs_entry_policy_preflight(self.board, 'codex', WORKER))

    def test_probe_entry_policy_uses_normal_prompt_hook_and_worker_identity(self):
        self._enable_tiered_team()
        self.board.sessions[WORKER] = {'native_session_id': 'native-worker'}
        with patch.object(hook_bridge.archive_bridge, '_post_json', return_value={'additionalContext': '补回档案'}) as post:
            for provider, name in (('antigravity', 'PreInvocation'), ('claude', 'UserPromptSubmit'), ('codex', 'UserPromptSubmit')):
                with self.subTest(provider=provider):
                    result = hook_bridge.probe_entry_policy(
                        self.board, provider=provider, session_id=WORKER, root_session_id=ROOT,
                        role_id='2-2', cwd='/workspace', prompt='检查拓扑', model='test-model',
                    )
                    self.assertEqual(result, {'context': '补回档案'})
                    payload = post.call_args.args[1]
                    self.assertEqual(payload['native_session_id'], 'native-worker')
                    self.assertEqual({key: payload[key] for key in (
                        'provider', 'hook_event_name', 'session_id', 'host_session_id', 'root_session_id',
                        'team_role_id', 'archive_mode', 'is_coordinator', 'cwd', 'prompt', 'model', 'client_timeout_ms',
                    )}, {
                        'provider': provider, 'hook_event_name': name, 'session_id': WORKER,
                        'host_session_id': WORKER, 'root_session_id': ROOT, 'team_role_id': '2-2',
                        'archive_mode': 'coordinator_write', 'is_coordinator': True,
                        'cwd': '/workspace', 'prompt': '检查拓扑', 'model': 'test-model', 'client_timeout_ms': 5000,
                    })
                    self.assertTrue(self.board._hook_policy_guard[((provider, WORKER), None)].initial_prompt_entry_settled)

    def test_pre_tool_union_and_offline_read_only(self):
        edit = self.event('PreToolUse', tool_name='functions.apply_patch')
        tower_deny = {'hookSpecificOutput': {'permissionDecision': 'deny', 'permissionDecisionReason': 'Tower'}}
        with patch.object(hook_bridge.archive_bridge, '_post_json', return_value={'decision': 'allow'}):
            self.assertEqual(self.apply(edit, tower_deny), tower_deny)
        with patch.object(hook_bridge.archive_bridge, '_post_json', return_value={'decision': 'deny', 'reason': 'LarkAI'}) as post:
            self.assertEqual(self.apply(edit)['hookSpecificOutput']['permissionDecisionReason'], 'LarkAI')
            self.assertEqual(post.call_args.args[1]['client_timeout_ms'], 1500)
            self.assertEqual(post.call_args.kwargs['timeout'], 1.5)
        self.enable_team()
        with patch.object(hook_bridge.archive_bridge, '_post_json', return_value=None):
            for session, provider, tool in [(ROOT, 'codex', 'apply_patch'), (WORKER, 'antigravity', 'write_to_file'),
                                             (WORKER, 'claude', 'Bash'), (WORKER, 'trae', 'exec_command')]:
                read_only_event = self.event('PreToolUse', session_id=session, provider=provider, tool_name=tool)
                out = self.apply(read_only_event)
                self.assertEqual(out.get('decision') or out['hookSpecificOutput']['permissionDecision'], 'deny')
            self.assertIsNone(self.apply(self.event('PreToolUse', tool_name='read_file')))
            teams.update_team_state(ROOT, status='idle', turn_read_only=False)
            self.assertIsNone(self.apply(edit))

    def test_antigravity_read_only_team_roles_are_enforced_by_hooks(self):
        cfg = next(p for p in teams.legacy_seed_presets() if p['id'] == 'smart-hub')
        team = teams.enable_team_session(ROOT, cfg)
        teams.bind_worker_session(ROOT, team['coordinator_role'], ROOT, 'codex')
        teams.update_team_state(ROOT, status='running', turn_read_only=False, turn_id='team-turn')
        research_sid, writer_sid = 'agy-research', 'agy-writer'
        writer_role = next(r['id'] for r in cfg['roles'] if r.get('permission_mode') == 'write' and r['id'] != team['coordinator_role'])
        teams.bind_worker_session(ROOT, f'{writer_role}#research', research_sid, 'antigravity')
        teams.bind_worker_session(ROOT, writer_role, writer_sid, 'antigravity')

        def decision(session, tool, provider='antigravity', **extra):
            out = self.apply(self.event('PreToolUse', session_id=session, provider=provider, tool_name=tool, **extra))
            if not out:
                return 'allow'
            return out.get('decision') or out['hookSpecificOutput']['permissionDecision']

        with patch.object(hook_bridge.archive_bridge, '_post_json', return_value=None):
            # Routed research session on a writable role: writes and mutating shell blocked, reads allowed.
            self.assertEqual(decision(research_sid, 'write_to_file'), 'deny')
            self.assertEqual(decision(research_sid, 'run_command', tool_input={'CommandLine': 'rm -rf src'}), 'deny')
            self.assertEqual(decision(research_sid, 'run_command', tool_input={'CommandLine': 'git diff --stat'}), 'allow')
            self.assertEqual(decision(research_sid, 'view_file'), 'allow')
            # The same role's normal writable session is untouched.
            self.assertEqual(decision(writer_sid, 'write_to_file'), 'allow')
            # Cold start before binding: the launch flag alone enforces read-only.
            self.assertEqual(decision('agy-cold', 'write_to_file', team_root_session_id=ROOT,
                                      team_role_id=writer_role, team_role_read_only=True), 'deny')
            # Codex keeps relying on its own sandbox (no new hook-level shell gating).
            self.assertEqual(decision(research_sid, 'exec_command', provider='codex',
                                      tool_input={'command': 'python3 build.py'}), 'allow')

    def test_hidden_probe_is_isolated_from_first_hook_and_remembers_identity(self):
        from collections import OrderedDict
        from tatai.core import final_gate

        with (patch.object(final_gate, '_known_app_probes', OrderedDict()),
              patch.object(hook_bridge.archive_bridge, 'hook_extensions') as extensions,
              patch.object(hook_bridge.human_inputs, 'board_human_inputs') as human,
              patch.object(hook_bridge, '_payload', side_effect=AssertionError('payload side effects'))):
            first = self.event('PreInvocation', provider='antigravity', session_id='probe-zero',
                               native_session_id='native-zero', source='desktop_native',
                               protocol_prompt='  <tower-async-review-probe>\nRead only',
                               raw_last_user_input='human-looking text')
            self.assertEqual(hook_bridge.request_policy(self.board, first), {})
            for name in ('SessionStart', 'PreInvocation', 'PostToolUse', 'Stop', 'Interrupt'):
                self.assertEqual(self.request(name, provider='antigravity', session_id='probe-zero'), {})
            for tool, args in (
                ('write_to_file', {}), ('run_command', {'CommandLine': 'git add .'}),
                ('browser_navigate', {'url': 'https://example.com'}),
                ('invoke_subagent', {'TypeName': 'coder'}), ('task', {}), ('agent', {}),
            ):
                with self.subTest(tool=tool):
                    result = self.request('PreToolUse', provider='antigravity', session_id='probe-zero',
                                          tool_name=tool, tool_input=args)
                    self.assertTrue(result['enforced'])
                    self.assertTrue(result['block'])
            for tool, args in (('view_file', {}), ('run_command', {'CommandLine': 'git diff --stat'})):
                self.assertEqual(self.request('PreToolUse', provider='antigravity', session_id='probe-zero',
                                              tool_name=tool, tool_input=args), {})
            extensions.assert_not_called()
            human.assert_not_called()
            self.assertTrue(final_gate.is_app_probe_conversation('native-zero'))
            self.assertFalse(final_gate.is_app_gate_conversation('native-zero'))

    def test_hidden_probe_session_start_annotation_title_remembers_stop(self):
        from collections import OrderedDict
        from tatai.core import final_gate

        with (patch.object(final_gate, '_known_app_probes', OrderedDict()),
              patch.object(hook_bridge.archive_bridge, 'hook_extensions') as extensions,
              patch.object(hook_bridge.human_inputs, 'board_human_inputs') as human,
              patch.object(hook_bridge, '_payload', side_effect=AssertionError('payload side effects'))):
            self.assertEqual(self.request(
                'SessionStart', provider='antigravity', session_id='annotation-probe',
                native_session_id='annotation-native',
                annotation_title='tower-async-review-probe'), {})
            self.assertTrue(final_gate.is_app_probe_conversation('annotation-native'))
            self.assertEqual(self.request(
                'Stop', provider='antigravity', session_id='annotation-probe'), {})
            extensions.assert_not_called()
            human.assert_not_called()

    def test_probe_mentions_are_not_hidden_and_launches_are_exempt(self):
        from collections import OrderedDict
        from tatai.core import final_gate

        with patch.object(final_gate, '_known_app_probes', OrderedDict()):
            for prompt in ('Discuss <tower-final-gate-probe>\nplease',
                           '<tower-final-gate-probe> is a tag', '<unrelated>\ntext'):
                self.assertFalse(hook_bridge._is_app_final_gate(
                    self.event('PreInvocation', provider='antigravity', prompt=prompt), ROOT, ROOT))
            event = self.event('PreInvocation', provider='antigravity',
                               session_title='tower-watch-judge-probe')
            self.assertTrue(hook_bridge._is_app_final_gate(event, 'title-id', 'title-id'))
            self.assertFalse(hook_bridge._is_app_final_gate(dict(event, launch_id='user-launch'),
                                                          'title-id', 'title-id'))
            self.assertFalse(hook_bridge._is_app_final_gate(dict(event, provider='codex'), ROOT, ROOT))

    def test_repeated_entry_context_does_not_reset_stop_fuse(self):
        guard = hook_bridge._PolicyGuard()
        guard.start_turn()
        guard.settle_entry(['same context'])
        self.assertTrue(guard.context_injected_since_block)
        self.assertIsNone(guard.stop_block_warning('register entry', tightened=False))
        guard.settle_entry(('  same   context ',))
        self.assertFalse(guard.context_injected_since_block)
        self.assertEqual(guard.consecutive_stop_blocks, 1)
        self.assertIsNone(guard.stop_block_warning('register entry', tightened=False))
        guard.settle_entry('same context')
        self.assertIsNotNone(guard.stop_block_warning('register entry', tightened=False))
        guard.settle_entry('new context')
        self.assertEqual(guard.consecutive_stop_blocks, 0)
        self.assertTrue(guard.context_injected_since_block)
        guard.entry_degraded = True
        guard.stop_block_warning('register entry', tightened=False)
        guard.settle_entry('new context')
        self.assertEqual(guard.consecutive_stop_blocks, 0)
        guard.finish_turn()
        self.assertIsNone(guard.last_injected_context_fp)
        guard.settle_entry('new context')
        guard.start_turn()
        self.assertIsNone(guard.last_injected_context_fp)

    def test_gemini_app_final_gate_conversation_is_read_only(self):
        from tatai.core import final_gate

        def decision(tool, **extra):
            out = self.apply(self.event('PreToolUse', session_id='gate-conv', provider='antigravity',
                                        native_session_id='gate-conv', tool_name=tool, **extra))
            if not out:
                return 'allow'
            return out.get('decision') or out['hookSpecificOutput']['permissionDecision']

        with patch.object(hook_bridge.archive_bridge, '_post_json', return_value=None):
            self.assertEqual(decision('write_to_file'), 'allow')
            with patch.object(final_gate, '_active_app_gates', {'gate-conv'}):
                self.assertEqual(decision('write_to_file'), 'deny')
                self.assertEqual(decision('run_command', tool_input={'CommandLine': 'rm -rf .'}), 'deny')
                self.assertEqual(decision('run_command', tool_input={'CommandLine': 'git diff --stat'}), 'allow')
                self.assertEqual(decision('view_file'), 'allow')

    def test_antigravity_tool_hooks_filter_invocation_only_fields(self):
        illegal = {'injectSteps': [{'systemMessage': {'systemMessage': 'internal'}}],
                   'terminationBehavior': 'terminate'}
        cases = (
            ({}, {'decision': 'allow'}),
            ({'context': 'next invocation only'}, {'decision': 'allow'}),
            ({'context': 'internal', 'block': 'blocked'}, {'decision': 'deny', 'reason': 'blocked'}),
            ({'context': 'internal', 'stop_reason': 'stop'}, {'decision': 'deny', 'reason': 'stop'}),
        )
        for policy, expected in cases:
            with self.subTest(policy=policy):
                pre = self.event('PreToolUse', provider='antigravity')
                self.assertEqual(hook_bridge.merge_output(pre, {'decision': 'allow', **illegal}, policy), expected)
                post = self.event('PostToolUse', provider='antigravity')
                self.assertEqual(hook_bridge.merge_output(post, illegal, policy), {})
        with patch.object(hook_bridge.archive_bridge, '_post_json',
                          return_value={'continue': False, 'stopReason': 'restore failed'}):
            self.assertEqual(self.apply(pre, {'decision': 'allow', **illegal}),
                             {'decision': 'deny', 'reason': 'restore failed'})

        for name in ('PreInvocation', 'Stop'):
            ev = self.event(name, provider='antigravity')
            self.assertEqual(hook_bridge.merge_output(ev, illegal, {}), illegal)

    def test_online_shell_policy_and_local_file_gate(self):
        self.enable_team()
        shell = self.event('PreToolUse', session_id=WORKER, tool_name='Bash',
                           tool_input={'command': 'git status --short'})
        edit = self.event('PreToolUse', session_id=WORKER, tool_name='Edit')
        with patch.object(hook_bridge.archive_bridge, '_post_json', return_value={'ok': True, 'output': {}}):
            self.assertIsNone(self.apply(shell))
            self.assertEqual(self.apply(edit)['hookSpecificOutput']['permissionDecision'], 'deny')
        with patch.object(hook_bridge.archive_bridge, '_post_json', return_value={
            'ok': True, 'output': {'decision': 'deny', 'reason': '写入命令'},
        }):
            self.assertEqual(self.apply(shell)['hookSpecificOutput']['permissionDecisionReason'], '写入命令')
        for invalid in (None, {}, {'ok': True, 'output': None}, {'ok': False},
                        {'ok': True, 'output': {'hookSpecificOutput': {}}}):
            with self.subTest(invalid=invalid), patch.object(hook_bridge.archive_bridge, '_post_json', return_value=invalid):
                self.assertEqual(self.apply(shell)['hookSpecificOutput']['permissionDecision'], 'deny')
                self.assertEqual(self.apply(edit)['hookSpecificOutput']['permissionDecision'], 'deny')

    def test_workflow_read_only_coordinators_use_registered_shell_policy(self):
        self._enable_tiered_team()
        self.register_extension('workflow', events=['PreToolUse'])
        read_only = {'block': hook_bridge._READONLY_REASON, 'enforced': True}
        denied = {'block': '策略拒绝命令', 'enforced': True}
        allowed_response = {'output': {'decision': 'allow'}}
        for role_id, worker_sid, provider, shell in (
            ('2-2', WORKER, 'antigravity', 'run_command'),
            ('3-1', ROOT, 'codex', 'Bash'),
        ):
            teams.bind_worker_session(ROOT, role_id, worker_sid, provider)
            for cold_start in (False, True):
                with self.subTest(role=role_id, cold_start=cold_start):
                    sid = f'cold-{role_id}' if cold_start else worker_sid
                    slot = {'role_id': role_id, 'worker_sid': sid, 'permission_mode': 'read_only', 'read_only': True}
                    teams.update_team_state(
                        ROOT, status='running', turn_id='workflow_check', turn_read_only=True,
                        active_role_id=role_id, active_role_is_coordinator=True,
                        active_worker_sid=None if cold_start else sid, active_roles=[] if cold_start else [slot],
                    )
                    fields = {'session_id': sid, 'provider': provider, 'turn_id': 'host-turn'}
                    if cold_start:
                        fields.update(team_root_session_id=ROOT, team_role_id=role_id, is_coordinator=True,
                                      team_permission_mode='read_only', team_role_read_only=True)
                    shell_fields = dict(fields, tool_name=shell, tool_input={'command': 'git add report.txt'})
                    response = Mock(status=200)
                    response.__enter__ = Mock(return_value=response)
                    response.__exit__ = Mock(return_value=False)
                    response.read.return_value = json.dumps(allowed_response).encode()
                    with patch.object(hook_bridge.archive_bridge, '_open_response',
                                      return_value=response) as transport:
                        self.assertEqual(self.request('PreToolUse', **shell_fields), {})
                        self.assertEqual(transport.call_args.args[0].id, 'workflow')
                        payload = json.loads(transport.call_args.kwargs['body'])
                        self.assertEqual(payload['team_role_id'], role_id)
                        self.assertIs(payload['is_coordinator'], True)
                        self.assertIs(payload['team_turn_read_only'], True)
                        self.assertIs(payload['team_worker_read_only'], False)
                        self.assertIs(payload['team_role_read_only'], False)
                        self.assertIs(payload['enforce'], True)
                        for tool in ('write_to_file', 'Edit'):
                            self.assertEqual(self.request('PreToolUse', tool_name=tool, **fields), read_only)

                        response.read.return_value = json.dumps({'output': {
                            'decision': 'deny', 'reason': denied['block'],
                        }}).encode()
                        for _ in range(4):
                            self.assertEqual(self.request('PreToolUse', **shell_fields), denied)
                        response.read.return_value = b''
                        for _ in range(4):
                            self.assertEqual(self.request('PreToolUse', **shell_fields), read_only)
                        for error in (ConnectionRefusedError, TimeoutError, RuntimeError):
                            transport.side_effect = error
                            self.assertEqual(self.request('PreToolUse', **shell_fields), read_only)

                    with patch.object(hook_bridge.archive_bridge, 'hook_extensions', return_value=[]):
                        for _ in range(4):
                            self.assertEqual(self.request('PreToolUse', **shell_fields), read_only)

    def test_workflow_coordinator_read_only_flags_and_explicit_worker_restriction(self):
        self._enable_tiered_team()
        self.register_extension('workflow')
        teams.bind_worker_session(ROOT, '2-2', WORKER, 'antigravity')
        teams.update_team_state(
            ROOT, status='running', turn_id='workflow_check', turn_read_only=False,
            active_role_id='2-2', active_role_is_coordinator=True, active_worker_sid=WORKER,
            active_roles=[{'role_id': '2-2', 'worker_sid': WORKER, 'permission_mode': 'read_only', 'read_only': True}],
        )
        shell = dict(session_id=WORKER, provider='antigravity', tool_name='run_command',
                     tool_input={'CommandLine': 'git add report.txt'})
        with patch.object(hook_bridge.archive_bridge, '_post_json', return_value={'decision': 'allow'}) as post:
            for flag in ('workflow_read_only', 'enforce_workflow_read_only', 'team_turn_read_only'):
                with self.subTest(flag=flag):
                    self.assertEqual(self.request('PreToolUse', **shell, **{flag: True}), {})
                    payload = post.call_args.args[1]
                    self.assertTrue(payload['workflow_read_only'] or payload['team_turn_read_only'])
                    self.assertIs(payload['team_worker_read_only'], False)
                    self.assertIs(payload['team_role_read_only'], False)
            for flags in ({}, {'team_turn_read_only': True, 'team_worker_read_only': True}):
                with self.subTest(flags=flags):
                    self.assertEqual(self.request('PreToolUse', **shell, **flags),
                                     {'block': hook_bridge._WORKER_SHELL_REASON, 'enforced': True})
                    payload = post.call_args.args[1]
                    self.assertIs(payload['team_worker_read_only'], True)
                    self.assertIs(payload['team_role_read_only'], not flags)

    def test_workflow_read_only_workers_keep_local_shell_restrictions(self):
        from tatai.core import final_gate

        cfg = self._enable_tiered_team()
        next(role for role in cfg['roles'] if role['id'] == '3-1')['permission_mode'] = 'read_only'
        teams.update_team_session_config(ROOT, cfg)
        self.register_extension('workflow')
        cases = (
            ('delegated-1-2', '1-2', {}, {}, False),
            ('delegated-2-1', '2-1', {}, {}, False),
            ('review', '2-2#review', {}, {}, False),
            ('plan', '2-2#plan', {}, {}, False),
            ('research', '2-2#research', {}, {}, False),
            ('slot-id', '2-2', {'slot_id': '2-2#batch:1'}, {}, False),
            ('action-mode', '2-2', {'action_mode': 'review'}, {}, False),
            ('nested', '2-2', {}, {'session_id': 'nested-agent', 'subagent': True}, False),
            ('app-final-gate', '2-2', {}, {'native_session_id': 'gate-conv'}, True),
            ('static-read-only', '3-1', {}, {}, True),
            ('non-workflow', '2-2', {}, {}, True),
            ('root-delegated', '2-2', {}, {'root_board_sid': ROOT, 'team_role_id': '2-2#review'}, False),
            ('cold-delegated', '2-2', {}, {'session_id': 'cold-delegate', 'team_root_session_id': ROOT,
                                         'team_role_id': '2-2', 'team_action_mode': 'plan',
                                         'team_permission_mode': 'read_only', 'team_role_read_only': True}, False),
        )
        with patch.object(hook_bridge.archive_bridge, '_post_json', return_value={'decision': 'allow'}) as post, \
                patch.object(final_gate, '_active_app_gates', {'gate-conv'}):
            for name, role_key, slot_fields, event_fields, coordinator in cases:
                with self.subTest(case=name):
                    sid = ROOT if name == 'root-delegated' else f'worker-{name}'
                    role_id = teams.base_role_id(role_key)
                    teams.bind_worker_session(ROOT, role_key, sid, 'antigravity')
                    slot = {'role_id': role_id, 'worker_sid': sid, 'permission_mode': 'read_only',
                            'read_only': True, **slot_fields}
                    teams.update_team_state(
                        ROOT, status='running', turn_id='team-turn' if name == 'non-workflow' else 'workflow_check',
                        turn_read_only=True, active_role_id=role_id, active_worker_sid=sid,
                        active_role_is_coordinator=coordinator, active_roles=[slot],
                    )
                    fields = {'session_id': sid, 'root_board_sid': sid, **event_fields}
                    if name == 'cold-delegated':
                        fields.pop('root_board_sid')
                    post.reset_mock()
                    self.assertEqual(self.request(
                        'PreToolUse', provider='antigravity', is_coordinator=name not in {'delegated-1-2', 'delegated-2-1'},
                        tool_name='run_command', tool_input={'CommandLine': 'git add report.txt'}, **fields,
                    ), {'block': hook_bridge._WORKER_SHELL_REASON, 'enforced': True})
                    if name == 'app-final-gate':
                        post.assert_not_called()
                        continue
                    payload = post.call_args.args[1]
                    self.assertIs(payload['is_coordinator'], coordinator)
                    self.assertIs(payload['team_worker_read_only'], True)
                    self.assertIs(payload['team_role_read_only'], True)

    def test_worker_read_only_shell_commands(self):
        mutates = hook_bridge._is_mutating_shell_command
        for tool_input in (None, {}, {'cmd': []}, {'script': ' '}):
            with self.subTest(tool_input=tool_input):
                self.assertTrue(mutates(tool_input))
        blocked = (
            'cat report > copy', 'cat report 1>copy', 'cat report >>copy', 'cat report >|copy',
            'cat report <>copy', 'cat report &>copy', 'git diff | tee copy',
            'git status && touch copy', 'git status\nmkdir new-dir', 'rm file', 'cp file copy',
            'sed -ni 1p file', 'sed --in-place s/a/b/ file', 'sed -n "w copy" file',
            'perl -pi -e "s/a/b/" file', 'ruby -i -pe "gsub(/a/, %q(b))" file',
            "awk -i inplace '{print}' file", "awk '{print}' --profile=copy file",
            'git -C /tmp add file', 'git diff --output=copy', 'git stash apply', 'git branch -D old',
            'git tag new', 'git push', 'git fetch', 'find . -delete', 'find . -exec cat {} +',
            'find . -fprint copy', 'rg --pre filter pattern', 'make sync-team-catalog',
            'npm ci', 'pip install package', 'brew uninstall package', 'wget https://example.com',
            'curl -q -o copy https://example.com', 'curl -q -O https://example.com',
            'curl -q --output=copy https://example.com',
            """python3 -c "open('copy', 'w')" """, """python3 -c "open('copy', mode='a')" """,
            """python3 -c "from pathlib import Path; Path('copy').write_text('data')" """,
            """python3 -c "import os; os.rename('file','copy')" """,
            """node -e "require('fs').writeFileSync('copy','data')" """,
            'sqlite3 database "CREATE TABLE records(id)"',
        )
        allowed = (
            'git status --short', 'git -C /tmp diff 2>&1 | head -30', 'git log 1>&2',
            'git show HEAD >/dev/null', 'git grep needle 2>> /dev/null',
            'git ls-files &> /dev/null', 'git rev-parse HEAD', 'git branch --show-current',
            'ls -la && cat /tmp/outside.log | tail -10 | wc -l',
            """rg 'a > b && c' file | grep 'quoted text'""",
            """find . -name '*.py' | head -10""", "sed -n '1,30p' file",
            "stat file; file file\ncat file | jq '.items[]'", 'cat </tmp/outside.log',
            """python3 -B -c "import json; print(json.load(open('/tmp/a.json', 'r')))" """,
            """python3 -c "from pathlib import Path; print(Path('/tmp/a.log').read_text())" """,
            'curl -q -sS https://example.com',
        )
        for expected, commands in ((True, blocked), (False, allowed)):
            for command in commands:
                with self.subTest(command=command, blocked=expected):
                    self.assertIs(mutates({'CommandLine': command}), expected)

    def test_hook_schedule_queries_use_the_same_strict_command_policy(self):
        repo = Path(__file__).resolve().parents[1]
        scripts = repo / 'plugins' / 'session-board-antigravity' / 'scripts'
        prefix = f'python3 -B {shlex.quote(str(repo / "scripts" / "tower_schedule.py"))}'
        wrapped = f'/bin/sh {shlex.quote(str(scripts / "run-python.sh"))} -B {shlex.quote(str(scripts / "tower_schedule.py"))}'
        cases = (
            (False, f'{prefix} list --format json'),
            (False, f'{wrapped} runs sched_0123456789ab'),
            (False, f'{wrapped} preview --every 2m'),
            (False, 'python3 scripts/tower_schedule.py get sched_0123456789ab'),
            (True, f'{prefix} list 2>&1'),
            (True, f'{prefix} list </dev/null'),
            (True, f'{prefix} list >/dev/null'),
            (True, f'{wrapped} update sched_0123456789ab'),
            (True, f'{prefix} preview --json-file=some-file'),
            (True, f'{prefix} list --status "$(date)"'),
            (True, 'python3 /tmp/tower_schedule.py list'),
        )
        for expected, command in cases:
            with self.subTest(command=command):
                self.assertIs(hook_bridge._is_mutating_shell_command({'command': command}, cwd=repo), expected)

    def test_worker_read_only_permission_precedence_and_policy(self):
        self._enable_tiered_team()
        teams.update_team_state(ROOT, status='running')
        cold = dict(session_id=WORKER, team_root_session_id=ROOT, team_role_id='2-1', is_coordinator=False)
        with patch.object(hook_bridge.archive_bridge, '_post_json', return_value={'decision': 'allow'}) as post:
            for tool in ('write_file', 'edit_file', 'write_to_file', 'replace_file_content', 'multi_replace_file_content',
                         'apply_patch', 'delete_file', 'create_file', 'NotebookEdit', 'MultiEdit', 'Write', 'Edit'):
                with self.subTest(tool=tool):
                    result = self.request(
                        'PreToolUse', provider='antigravity', team_permission_mode='read_only', tool_name=tool, **cold,
                    )
                    self.assertIn('禁止修改', result['block'])
                    self.assertTrue(post.call_args.args[1]['team_worker_read_only'])
            for tool in ('run_command', 'Bash', 'shell', 'exec', 'terminal'):
                result = self.request(
                    'PreToolUse', provider='antigravity', team_permission_mode='read_only', tool_name=tool,
                    tool_input={'CommandLine': 'git add file'}, **cold,
                )
                self.assertIn('禁止执行', result['block'])

        teams.update_team_state(ROOT, active_roles=[{'role_id': '2-1', 'permission_mode': 'read_only'}])
        with patch.object(hook_bridge.archive_bridge, '_post_json', return_value=None) as post:
            self.assertIn('block', self.request('PreToolUse', tool_name='Write', **cold))
            self.assertNotIn('block', self.request(
                'PreToolUse', tool_name='Write', team_permission_mode='write', **cold,
            ))
            self.assertFalse(post.call_args.args[1]['team_worker_read_only'])
            for tool in ('read_file', 'grep_search', 'list_dir'):
                self.assertEqual(self.request('PreToolUse', tool_name=tool, **cold), {})
            for command in ('git diff', 'rg needle', 'cat /tmp/log', """python3 -c "print(open('/tmp/log').read())" """):
                self.assertEqual(self.request(
                    'PreToolUse', tool_name='run_command', tool_input={'commandLine': command}, **cold,
                ), {})

    def test_delegated_worker_and_nested_subagent_inherit_live_read_only_slot(self):
        self._enable_tiered_team()
        teams.bind_worker_session(ROOT, '2-2#review', WORKER, 'antigravity')
        with patch.object(hook_bridge.archive_bridge, '_post_json', return_value=None) as post:
            for mode in ('review', 'plan'):
                teams.update_team_state(ROOT, status='running', active_role_id='2-2', active_worker_sid=WORKER,
                                        active_role_is_coordinator=False, active_roles=[
                                            {'role_id': '2-2', 'worker_sid': WORKER, 'action_mode': mode,
                                             'permission_mode': 'read_only'},
                                            {'role_id': '2-2', 'worker_sid': 'another-worker', 'permission_mode': 'write'},
                                        ])
                for identity in ({'session_id': WORKER},
                                 {'session_id': 'nested', 'root_board_sid': WORKER, 'subagent': True}):
                    with self.subTest(mode=mode, identity=identity):
                        self.assertIn('block', self.request('PreToolUse', provider='antigravity', tool_name='Write', **identity))
                        payload = post.call_args.args[1]
                        self.assertTrue(payload['team_worker_read_only'])
                        self.assertFalse(payload['is_coordinator'])
                        self.assertEqual(payload['host_session_id'], WORKER)
            for role in ('2-2', '3-1'):
                teams.update_team_state(ROOT, active_role_id=role, active_role_is_coordinator=True,
                                        active_worker_sid=ROOT, active_roles=[
                                            {'role_id': role, 'worker_sid': ROOT, 'permission_mode': 'write'},
                                        ])
                self.assertEqual(self.request('PreToolUse', provider='antigravity', tool_name='Write'), {})
                self.assertFalse(post.call_args.args[1]['team_worker_read_only'])
                self.assertTrue(post.call_args.args[1]['is_coordinator'])

    def test_role_permission_fallback_for_worker_without_live_slot(self):
        cfg = self._enable_tiered_team()
        next(role for role in cfg['roles'] if role['id'] == '2-1')['permission_mode'] = 'read_only'
        teams.update_team_session_config(ROOT, cfg)
        teams.bind_worker_session(ROOT, '2-1', WORKER, 'antigravity')
        with patch.object(hook_bridge.archive_bridge, '_post_json', return_value=None) as post:
            self.assertIn('block', self.request('PreToolUse', provider='antigravity', session_id=WORKER, tool_name='Write'))
            self.assertTrue(post.call_args.args[1]['team_worker_read_only'])

    def test_native_runner_reuses_readonly_policy_and_fails_closed(self):
        self.board.sessions[ROOT] = {'provider': 'claude', 'native_session_id': ROOT}
        args = (self.board, ROOT, 'claude', ROOT, 'Bash', {'command': 'git status'})
        with patch.object(hook_bridge.archive_bridge, '_post_json', return_value={'ok': True, 'output': {}}) as post:
            self.assertIsNone(hook_bridge.runner_read_only_denial(*args))
            self.assertTrue(post.call_args.args[1]['workflow_read_only'])
        with patch.object(hook_bridge.archive_bridge, '_post_json', return_value=None):
            self.assertIsNotNone(hook_bridge.runner_read_only_denial(*args))
        with patch.object(hook_bridge.cli_continuations, 'root_for_child',
                          side_effect=lambda sid, provider: ROOT if sid == 'cli-native' else None), \
                patch.object(hook_bridge.archive_bridge, '_post_json', return_value={'ok': True, 'output': {}}) as post:
            self.assertIsNone(hook_bridge.runner_read_only_denial(
                self.board, ROOT, 'antigravity', 'cli-native', 'run_command', {'command': 'git status'}))
            self.assertTrue(post.call_args.args[1]['is_child_continuation'])

    def _continuation_ids(self, provider):
        root_native = '409abf19-01c7-4e2b-9168-234c82073114'
        child_native = '7d3e2a10-5b6c-4d8e-9f01-23456789abcd'
        root_sid = session_hosts.canonical(provider, root_native)
        child_sid = session_hosts.canonical(provider, child_native)
        return root_native, root_sid, child_native, child_sid

    def _post_continuation(self, provider, root_sid, child_sid, child_native):
        event = {'hook_event_name': 'PreToolUse', 'provider': provider, 'session_id': child_sid,
                 'native_session_id': child_native, 'is_child_continuation': True,
                 'cli_runner': True, 'tool_name': 'Read'}
        with patch.object(hook_bridge.cli_continuations, 'root_for_child',
                          side_effect=lambda sid, prov: root_sid if sid == child_sid else None), \
                patch.object(hook_bridge.archive_bridge, '_post_json', return_value={'ok': True, 'output': {}}) as post:
            hook_bridge.request_policy(self.board, event)
        return post.call_args.args[1]

    def test_continuation_carries_the_root_native_id_from_the_board(self):
        for provider in ('claude', 'antigravity'):
            with self.subTest(provider=provider):
                root_native, root_sid, child_native, child_sid = self._continuation_ids(provider)
                self.board.sessions = {root_sid: {'provider': provider, 'native_session_id': root_native}}
                payload = self._post_continuation(provider, root_sid, child_sid, child_native)
                self.assertTrue(payload['is_child_continuation'])
                self.assertEqual(payload['host_session_id'], root_sid)
                self.assertEqual(payload['native_session_id'], child_native)
                self.assertEqual(payload['host_native_session_id'], root_native)
                self.assertEqual(session_hosts.canonical(provider, payload['host_native_session_id']),
                                 payload['host_session_id'])

    def test_continuation_falls_back_to_the_session_hosts_table(self):
        with patch.object(session_hosts, 'DB', self.data / 'session-hosts.sqlite3'):
            for provider in ('claude', 'antigravity'):
                with self.subTest(provider=provider):
                    root_native, root_sid, child_native, child_sid = self._continuation_ids(provider)
                    self.assertEqual(session_hosts.register(provider, root_native), root_sid)
                    self.board.sessions = {}
                    payload = self._post_continuation(provider, root_sid, child_sid, child_native)
                    self.assertEqual(payload['host_native_session_id'], root_native)

    def test_root_turn_carries_its_own_native_id(self):
        for provider in ('claude', 'antigravity'):
            with self.subTest(provider=provider):
                root_native, root_sid, _, _ = self._continuation_ids(provider)
                self.board.sessions = {}
                event = {'hook_event_name': 'PreToolUse', 'provider': provider, 'session_id': root_sid,
                         'native_session_id': root_native, 'tool_name': 'Read'}
                with patch.object(hook_bridge.archive_bridge, '_post_json', return_value={'ok': True, 'output': {}}) as post:
                    hook_bridge.request_policy(self.board, event)
                payload = post.call_args.args[1]
                self.assertFalse(payload['is_child_continuation'])
                self.assertEqual(payload['host_native_session_id'], payload['native_session_id'])
                self.assertEqual(payload['host_native_session_id'], root_native)

    def test_root_native_id_is_omitted_when_unknown_or_unverifiable(self):
        with patch.object(session_hosts, 'DB', self.data / 'session-hosts.sqlite3'):
            for provider in ('claude', 'antigravity'):
                root_native, root_sid, child_native, child_sid = self._continuation_ids(provider)
                cases = {
                    'unknown root': {},
                    'board native does not map to the root': {
                        root_sid: {'provider': provider, 'native_session_id': child_native}},
                    'malformed board native': {root_sid: {'provider': provider, 'native_session_id': 'not-a-uuid'}},
                    'empty board native': {root_sid: {'provider': provider, 'native_session_id': ''}},
                }
                for label, sessions in cases.items():
                    with self.subTest(provider=provider, case=label):
                        self.board.sessions = sessions
                        payload = self._post_continuation(provider, root_sid, child_sid, child_native)
                        self.assertTrue(payload['is_child_continuation'])
                        self.assertEqual(payload['host_session_id'], root_sid)
                        self.assertNotIn('host_native_session_id', payload)
        codex_sid = '01a248d1-541b-72d0-ad16-386b3cda0088'
        event = {'hook_event_name': 'PreToolUse', 'provider': 'codex', 'session_id': codex_sid,
                 'native_session_id': codex_sid, 'tool_name': 'Read'}
        with patch.object(hook_bridge.archive_bridge, '_post_json', return_value={'ok': True, 'output': {}}) as post:
            hook_bridge.request_policy(self.board, event)
        self.assertNotIn('host_native_session_id', post.call_args.args[1])

    def test_stop_skips_background_and_reports_board_interrupt(self):
        with patch.object(hook_bridge.archive_bridge, '_post_json', return_value={'ok': True, 'output': {}}) as post:
            self.assertEqual(hook_bridge.request_policy(self.board, self.event('Stop', fully_idle=False)), {})
            post.assert_not_called()
            for key in ('board_stopped', 'user_canceled'):
                with self.subTest(key=key):
                    event = self.event('Stop', **{key: True})
                    self.assertEqual(hook_bridge.request_policy(self.board, event), {})
                    self.assertEqual(post.call_args.args[1]['hook_event_name'], 'Interrupt')
                    self.assertEqual(event['hook_event_name'], 'Stop')

    def test_stop_is_only_enforced_on_coordinator(self):
        self.enable_team()
        with patch.object(hook_bridge.archive_bridge, '_post_json', return_value={'decision': 'block', 'reason': '未提交'}) as post:
            self.assertEqual(self.apply(self.event('Stop')), {'decision': 'block', 'reason': '未提交'})
            self.assertTrue(post.call_args.args[1]['is_coordinator'])
            self.assertIsNone(self.apply(self.event('Stop', session_id=WORKER)))
            worker_payload = post.call_args.args[1]
            self.assertFalse(worker_payload['is_coordinator'])
            self.assertEqual(worker_payload['team_role_id'], 'verifier')
            self.assertEqual(worker_payload['root_session_id'], ROOT)
            self.assertTrue(worker_payload['team_turn_read_only'])
            self.assertIsNone(self.apply(self.event('Stop', subagent=True)))

    def test_registered_extension_stop_is_only_enforced_on_coordinator(self):
        self.enable_team()
        self.register_extension('workflow')
        reason = '未提交'
        cases = (
            ({'session_id': 'standalone-subagent', 'subagent': True}, (True, False, False), None),
            ({'session_id': WORKER}, (False, True, False), None),
            ({}, (False, True, True), {'decision': 'block', 'reason': reason}),
        )
        for output in ({'continue': False, 'stopReason': reason}, {'decision': 'block', 'reason': reason}):
            for fields, flags, expected in cases:
                with self.subTest(output=output, fields=fields), patch.object(
                    hook_bridge.archive_bridge, '_post_json', return_value={'ok': True, 'output': output},
                ) as post:
                    actual = self.apply(self.event('Stop', **fields))
                    post.assert_called_once()
                    self.assertEqual(post.call_args.kwargs['extension'].id, 'workflow')
                    payload = post.call_args.args[1]
                    self.assertEqual((payload['subagent'], payload['is_team_session'], payload['is_coordinator']),
                                     flags)
                    self.assertEqual(actual, expected)

    def test_antigravity_entry_failure_recovers_on_empty_invocation(self):
        agy = {'provider': 'antigravity', 'prompt': '检查 CPU'}
        with patch.object(hook_bridge.archive_bridge, '_post_json', return_value=None) as post, \
                patch('sys.stderr', new_callable=StringIO) as stderr:
            self.assertEqual(self.request('PreInvocation', invocation_num=1, **agy), {})
            self.assertNotIn('entry_policy_degraded', post.call_args.args[1])
            post.return_value = {'ok': True, 'output': {}}
            self.assertEqual(self.request('PreInvocation', invocation_num=2, **agy), {})
            self.assertTrue(post.call_args.args[1]['entry_policy_degraded'])
            post.return_value = {'decision': 'deny', 'reason': '请先登记'}
            self.assertEqual(self.request('PreToolUse', tool_name='read_file', **agy),
                             {'block': '请先登记', 'enforced': False})
            self.assertNotIn('entry_policy_degraded', post.call_args.args[1])
            post.return_value = {'decision': 'continue', 'reason': '请先登记'}
            self.assertEqual(self.request('Stop', **agy), {'block': '请先登记', 'enforced': False})
            self.assertNotIn('entry_policy_degraded', post.call_args.args[1])
            self.assertEqual(post.call_args.args[1]['client_timeout_ms'], 1500)
            self.assertIn('entry_failure', stderr.getvalue())
            post.return_value = {'additionalContext': '登记步骤'}
            self.assertEqual(self.request('PreInvocation', invocation_num=3, **agy), {'context': '登记步骤'})
            self.assertNotIn('entry_policy_degraded', post.call_args.args[1])
            post.return_value = {'decision': 'deny', 'reason': '请先登记'}
            self.assertEqual(self.request('PreToolUse', tool_name='read_file', **agy), {'block': '请先登记', 'enforced': False})
            self.assertNotIn('entry_policy_degraded', post.call_args.args[1])

    def test_user_prompt_failure_recovers_on_a_new_prompt_or_after_stop(self):
        with patch.object(hook_bridge.archive_bridge, '_post_json', return_value=None) as post, \
                patch('sys.stderr', new_callable=StringIO):
            self.assertEqual(self.request('UserPromptSubmit', prompt='第一条'), {})
            post.return_value = {'ok': True, 'output': {}}
            self.assertEqual(self.request('UserPromptSubmit', prompt='第一条'), {})
            post.return_value = {'decision': 'block', 'reason': '未登记'}
            self.assertEqual(self.request('PreToolUse'), {'block': '未登记', 'enforced': False})
            self.assertNotIn('entry_policy_degraded', post.call_args.args[1])
            post.return_value = {'ok': True, 'output': {}}
            self.assertEqual(self.request('UserPromptSubmit', prompt='第二条'), {})
            post.return_value = {'decision': 'block', 'reason': '未登记'}
            self.assertEqual(self.request('Stop'), {'block': '未登记', 'enforced': False})
            self.assertNotIn('entry_policy_degraded', post.call_args.args[1])

            post.return_value = None
            self.assertEqual(self.request('UserPromptSubmit', prompt='第二条'), {})
            post.return_value = {'decision': 'block', 'reason': '未登记'}
            # An identical UserPromptSubmit is a new user turn, so its fuse starts fresh.
            self.assertEqual(self.request('Stop'), {'block': '未登记', 'enforced': False})
            self.assertEqual(self.request('Stop'), {})
            self.assertTrue(post.call_args.args[1]['entry_policy_degraded'])
            post.return_value = {'ok': True, 'output': {}}
            self.assertEqual(self.request('UserPromptSubmit', prompt='第二条'), {})
            post.return_value = {'decision': 'block', 'reason': '未登记'}
            self.assertEqual(self.request('Stop'), {'block': '未登记', 'enforced': False})

    def test_antigravity_empty_invocation_can_recover_after_stop(self):
        agy = {'provider': 'antigravity', 'prompt': '继续'}
        with patch.object(hook_bridge.archive_bridge, '_post_json', return_value=None) as post:
            self.assertEqual(self.request('PreInvocation', execution_num=1, invocation_num=1, **agy), {})
            post.return_value = {'decision': 'allow'}
            self.assertEqual(self.request('Stop', **agy), {})
            self.assertEqual(self.request('PreInvocation', execution_num=1, invocation_num=2, **agy), {})
            self.assertTrue(post.call_args.args[1]['entry_policy_degraded'])
            self.assertEqual(self.request('PreInvocation', execution_num=2, invocation_num=1, **agy), {})
            self.assertNotIn('entry_policy_degraded', post.call_args.args[1])
            post.return_value = {'decision': 'continue', 'reason': '未登记'}
            self.assertEqual(self.request('Stop', **agy), {'block': '未登记', 'enforced': False})
            self.assertNotIn('entry_policy_degraded', post.call_args.args[1])

    def test_session_start_failure_does_not_degrade_tool_or_prompt_policy(self):
        with patch.object(hook_bridge.archive_bridge, '_post_json', return_value=None) as post, \
                patch('sys.stderr', new_callable=StringIO):
            with patch.dict('os.environ', {'LARKAI_HOOK_BRIDGE_DISABLED': '1'}):
                self.assertEqual(self.request('SessionStart'), {})
            post.assert_not_called()
            post.return_value = {'decision': 'deny', 'reason': '未登记'}
            self.assertEqual(self.request('PreToolUse'), {'block': '未登记', 'enforced': False})
            post.return_value = None
            self.assertEqual(self.request('SessionStart'), {})
            post.return_value = {'decision': 'deny', 'reason': '未登记'}
            self.assertEqual(self.request('PreToolUse'), {'block': '未登记', 'enforced': False})
            self.assertNotIn('entry_policy_degraded', post.call_args.args[1])
            post.return_value = {'ok': True, 'output': {}}
            self.assertEqual(self.request('UserPromptSubmit', prompt='正式入口'), {})
            self.assertNotIn('entry_policy_degraded', post.call_args.args[1])
            post.return_value = {'decision': 'deny', 'reason': '未登记'}
            self.assertEqual(self.request('PreToolUse'), {'block': '未登记', 'enforced': False})
        record, = [row for row in hook_bridge.get_policy_diagnostics(self.board) if row['kind'] == 'entry_failure']
        self.assertEqual((record['kind'], record['hook_event_name']), ('entry_failure', 'SessionStart'))

    def test_degraded_gate_modes_and_thresholds(self):
        self.register_extension('policy')
        for name, gate, reasons, expected in (
            ('PreToolUse', {}, ('',), (None,)),
            ('Stop', {}, ('',), (None,)),
            ('PreToolUse', {}, ('甲', '乙'), ('甲', None)),
            ('Stop', {'output': {'gate_mode': 'unknown'}}, ('甲', '乙'), ('甲', None)),
            ('PreToolUse', {'gate_mode': 'self_contained'}, ('甲', '甲', '甲'), ('甲', '甲', None)),
            ('Stop', {'output': {'hookSpecificOutput': {'gate_mode': 'self_contained'}}},
             ('甲', '乙', '丙', '丁'), ('甲', '乙', '丙', None)),
            ('PreToolUse', {'gate_mode': 'self_contained', 'output': {
                'gate_mode': 'advisory', 'hookSpecificOutput': {'gate_mode': 'default'},
            }}, ('参考做法',), (None,)),
            ('Stop', {'gate_mode': 'advisory'}, ('参考做法',), (None,)),
        ):
            with self.subTest(name=name, gate=gate, reasons=reasons), \
                    patch.object(hook_bridge, '_request_extension', return_value=None) as post, \
                    patch('sys.stderr', StringIO()) as stderr:
                self.request('UserPromptSubmit', prompt='入口失败')
                for reason, block in zip(reasons, expected):
                    post.return_value = {
                        **gate, 'output': {**gate.get('output', {}), 'decision': 'deny',
                                           'reason': reason, 'additionalContext': '建议上下文'},
                    }
                    result = self.request(name)
                    self.assertEqual(result.get('block'), block)
                    self.assertEqual(result['context'], '建议上下文')
                if not reasons[0]:
                    self.assertIn('suppressed unactionable external block after entry policy failure', stderr.getvalue())
                self.request('Interrupt')

    def test_advisory_legacy_stop_reason_is_context_on_entry_and_enforced_when_required(self):
        advisory = {'continue': False, 'stopReason': '登记指引', 'gate_mode': 'advisory'}
        with patch.object(hook_bridge, '_request_extension', return_value=advisory) as post:
            self.assertEqual(self.request('PreInvocation', provider='antigravity'), {'context': '登记指引'})
            for _ in range(5):
                self.assertEqual(self.request('PreToolUse', provider='antigravity', enforce=True),
                                 {'stop_reason': '登记指引', 'enforced': True})
            post.return_value = {**advisory, 'additionalContext': '只读上下文'}
            self.assertEqual(hook_bridge.runner_read_only_denial(
                self.board, ROOT, 'antigravity', ROOT, 'Bash', {'command': 'git status'},
            ), '登记指引')

    def test_jit_entry_recovers_once_with_concurrent_tool_hooks(self):
        TransportResult = hook_bridge.archive_bridge.TransportResult
        slow = TransportResult(error_kind='timeout', retryable=True, elapsed_ms=5000, detail='timed out')
        for provider in ('codex', 'claude', 'trae', 'antigravity'):
            with self.subTest(provider=provider), patch('sys.stderr', StringIO()):
                started, release = threading.Event(), threading.Event()
                entry = hook_bridge._prompt_entry_event(provider)

                def respond(extension, payload):
                    if payload['hook_event_name'] == entry:
                        if payload['client_timeout_ms'] == 2500:
                            started.set()
                            if not release.wait(3):
                                raise AssertionError('JIT did not release')
                            return {'additionalContext': '登记上下文'}
                        if payload['client_timeout_ms'] == 5000:
                            return slow
                    return {'ok': True, 'output': {}}

                fields = {'provider': provider, 'turn_id': 'turn-1'}
                with patch.object(hook_bridge, '_request_extension', side_effect=respond) as post, \
                        ThreadPoolExecutor(max_workers=2) as pool:
                    self.request(entry, prompt='原始用户请求', **fields)
                    first = pool.submit(self.request, 'PreToolUse', **fields)
                    try:
                        self.assertTrue(started.wait(2))
                        second = pool.submit(self.request, 'PreToolUse', **fields)
                        self.assertEqual(second.result(timeout=2), {})
                    finally:
                        release.set()
                    self.assertEqual(first.result(timeout=2), {} if provider == 'antigravity'
                                     else {'context': '登记上下文'})
                    guard = self.board._hook_policy_guard[((provider, ROOT), None)]
                    self.assertTrue(guard.jit_entry_attempted)
                    self.assertTrue(guard.initial_prompt_entry_settled)
                    self.assertFalse(guard.entry_degraded)
                    jit_calls = [call.args[1] for call in post.call_args_list
                                 if call.args[1]['client_timeout_ms'] == 2500]
                    self.assertEqual(len(jit_calls), 1)
                    self.assertEqual(jit_calls[0]['prompt'], '原始用户请求')
                    self.assertIsNone(jit_calls[0]['tool_input'])
                    initial = post.call_args_list[0].args[1]
                    recovery = jit_calls[0]
                    self.assertNotEqual(recovery['event_id'], initial['event_id'])
                    self.assertEqual(recovery['user_input'], initial['user_input'])
                    self.assertEqual(recovery['turn']['turn_id'], initial['turn']['turn_id'])
                    self.assertEqual(recovery['turn']['turn_seq'], initial['turn']['turn_seq'])
                    self.assertEqual(recovery['turn']['phase'], 'recovery')
                    self.assertTrue(recovery['turn']['is_new_user_turn'])
                    self.assertNotIn('entry_policy_degraded', post.call_args.args[1])
                    if provider == 'antigravity':
                        self.assertEqual(guard.pending_recovery_context, ('登记上下文',))
                        self.assertEqual(self.request(entry, **fields), {'context': '登记上下文'})
                        self.assertEqual(self.request(entry, **fields), {})

    def test_late_antigravity_recovery_cannot_repopulate_context_after_turn_ends(self):
        for next_event in ('Stop', 'PreInvocation'):
            with self.subTest(next_event=next_event), patch('sys.stderr', StringIO()):
                fields = {'provider': 'antigravity', 'session_id': next_event}
                timeout = hook_bridge.archive_bridge.TransportResult(error_kind='timeout', retryable=True)

                def respond(extension, payload):
                    if payload['client_timeout_ms'] == 5000:
                        return timeout
                    if payload['client_timeout_ms'] == 2500:
                        self.request(next_event, execution_num=2, **fields)
                        return {'additionalContext': '旧回合上下文'}
                    return {'ok': True, 'output': {}}

                with patch.object(hook_bridge, '_request_extension', side_effect=respond):
                    self.request('PreInvocation', execution_num=1, **fields)
                    self.request('PreToolUse', execution_num=1, **fields)
                    self.assertEqual(self.request('PreInvocation', execution_num=2, **fields), {})
                guard = self.board._hook_policy_guard[(('antigravity', next_event), None)]
                self.assertFalse(guard.pending_recovery_context)

    def test_entry_and_jit_failures_are_diagnosed_and_jit_is_not_repeated(self):
        self.register_extension('policy')
        transport = hook_bridge.archive_bridge.TransportResult(
            error_kind='http_status', http_status=503, elapsed_ms=110, retryable=True, detail='HTTP 503',
        )
        with patch.object(hook_bridge, '_request_extension', return_value=transport) as post, \
                patch('sys.stderr', StringIO()) as stderr:
            self.request('UserPromptSubmit', prompt='入口')
            self.request('PreToolUse', enforce=True)
            self.request('PreToolUse', team_turn_read_only=True, tool_name='Edit')
            with patch.object(hook_bridge, '_is_worktree_deploy_session', return_value=True):
                self.request('PreToolUse')
            self.request('PreToolUse')
            self.request('PreToolUse')
        self.assertEqual([call.args[1]['client_timeout_ms'] for call in post.call_args_list],
                         [5000, 1500, 1500, 2500, 1500, 1500])
        rows = hook_bridge.get_policy_diagnostics(self.board)
        self.assertEqual([row['kind'] for row in rows], ['entry_failure', 'jit_entry_failure'])
        for key, value in vars(transport).items():
            if key != 'data':
                self.assertEqual(stderr.getvalue().count(f'{key}={value!r}'), 2)
                self.assertTrue(all(row[key] == value for row in rows))

    def test_parallel_overlapping_pretool_denials_do_not_fuse_tightened_guard(self):
        self.register_extension('policy')
        timeout = hook_bridge.archive_bridge.TransportResult(
            error_kind='timeout', retryable=True, elapsed_ms=5000, detail='Request timed out',
        )
        denial = {'decision': 'deny', 'reason': '请先让用户完成问题档案绑定选择，选择前不执行原始请求。'}
        both_in = threading.Barrier(2)
        first_in = threading.Event()
        first_done = threading.Event()
        call_seq = []
        seq_lock = threading.Lock()

        def respond(extension, payload):
            if payload['hook_event_name'] == 'UserPromptSubmit':
                return timeout
            with seq_lock:
                idx = len(call_seq)
                call_seq.append(payload)
            if idx < 2:
                if idx == 0:
                    first_in.set()
                both_in.wait(timeout=3)
                if idx == 1:
                    first_done.wait(timeout=3)
                return denial
            return denial

        with patch.object(hook_bridge, '_request_extension', side_effect=respond), \
                patch('sys.stderr', StringIO()) as stderr, \
                ThreadPoolExecutor(max_workers=2) as pool:
            self.request('UserPromptSubmit', prompt='原始首条请求', turn_id='turn-1')
            fut1 = pool.submit(self.request, 'PreToolUse', turn_id='turn-1', tool_name='exec_command')
            self.assertTrue(first_in.wait(timeout=3))
            fut2 = pool.submit(self.request, 'PreToolUse', turn_id='turn-1', tool_name='exec_command')
            res1 = fut1.result(timeout=3)
            first_done.set()
            res2 = fut2.result(timeout=3)
            self.assertEqual(res1, {'block': denial['reason'], 'enforced': False})
            self.assertEqual(res2, {'block': denial['reason'], 'enforced': False})
            guard = self.board._hook_policy_guard[(('codex', ROOT), 'policy')]
            self.assertFalse(guard.pretool_fused)
            self.assertEqual(guard.consecutive_pretool_denies, 1)
            self.assertEqual(guard.same_reason_pretool_denies, 1)
            # A sequential retry after the model has observed Denial #1 still respects the tightened fuse.
            res3 = self.request('PreToolUse', turn_id='turn-1', tool_name='exec_command')
            self.assertEqual(res3, {})
            self.assertTrue(guard.pretool_fused)
            self.assertIn('released PreToolUse after repeated external blocks without progress', stderr.getvalue())

    def test_pretool_timeout_does_not_credit_tool_progress(self):
        self.register_extension('policy')
        timeout = hook_bridge.archive_bridge.TransportResult(
            error_kind='timeout', retryable=True, elapsed_ms=1500, detail='Request timed out',
        )
        with patch.object(hook_bridge, '_request_extension') as post, patch('sys.stderr', StringIO()):
            post.return_value = {'decision': 'deny', 'reason': '先完成档案绑定'}
            self.assertEqual(self.request('PreToolUse', turn_id='turn-1'), {'block': '先完成档案绑定', 'enforced': False})
            guard = self.board._hook_policy_guard[(('codex', ROOT), 'policy')]
            self.assertEqual(guard.consecutive_pretool_denies, 1)
            post.return_value = timeout
            self.assertEqual(self.request('PreToolUse', turn_id='turn-1'), {})
            self.assertFalse(guard.had_tool_progress)
            self.assertEqual(guard.consecutive_pretool_denies, 1)
            post.return_value = {'decision': 'allow'}
            self.assertEqual(self.request('PreToolUse', turn_id='turn-1'), {})
            self.assertTrue(guard.had_tool_progress)
            self.assertEqual(guard.consecutive_pretool_denies, 0)

    def test_probe_entry_policy_replays_unsettled_prompt_and_turn_after_stop(self):
        self._enable_tiered_team()
        self.register_extension('ai-coding-doc')
        timeout = hook_bridge.archive_bridge.TransportResult(
            error_kind='timeout', retryable=True, elapsed_ms=5000, detail='Request timed out',
        )
        wrapped_prompt = '<tower-archive-policy mode="coordinator_write" harness="app" />\n看下b1573cf2会话'
        with patch.object(hook_bridge, '_request_extension') as post, patch('sys.stderr', StringIO()):
            post.return_value = timeout
            self.assertEqual(
                self.request('UserPromptSubmit', session_id=WORKER, team_root_session_id=ROOT,
                             turn_id='turn-1', prompt=wrapped_prompt),
                {},
            )
            post.return_value = {'ok': True, 'output': {}}
            self.assertEqual(
                self.request('Stop', session_id=WORKER, team_root_session_id=ROOT, turn_id='turn-1'),
                {},
            )
            self.assertTrue(hook_bridge.needs_entry_policy_preflight(
                self.board, 'codex', WORKER, root_session_id=ROOT,
            ))
            post.return_value = {'additionalContext': '这是新会话的首条消息，请让用户选择绑定档案。'}
            result = hook_bridge.probe_entry_policy(
                self.board, provider='codex', session_id=WORKER, root_session_id=ROOT,
                role_id='2-2', cwd='/workspace', prompt='看下b1573cf2会话', model='aiden_gw/gemini-4-neon',
            )
        self.assertEqual(result, {'context': '这是新会话的首条消息，请让用户选择绑定档案。'})
        probe_payload = post.call_args.args[1]
        self.assertEqual(probe_payload['prompt'], wrapped_prompt)
        self.assertEqual(probe_payload['turn_id'], 'turn-1')
        self.assertTrue(probe_payload['entry_policy_degraded'])
        self.assertEqual(probe_payload['client_timeout_ms'], 5000)
        guard = self.board._hook_policy_guard[(('codex', WORKER), 'ai-coding-doc')]
        self.assertTrue(guard.initial_prompt_entry_settled)
        self.assertFalse(guard.entry_degraded)
        self.assertIsNone(guard.unsettled_entry_prompt)
        self.assertIsNone(guard.unsettled_entry_turn)

    def test_legacy_unconfigured_bridge_does_not_log_entry_failure(self):
        TransportResult = hook_bridge.archive_bridge.TransportResult
        with patch.object(hook_bridge, '_request_extension') as post, patch('sys.stderr', StringIO()) as stderr:
            for kind in ('disabled', 'missing_token'):
                post.return_value = TransportResult(error_kind=kind)
                self.request('SessionStart')
                self.request('UserPromptSubmit')
        self.assertEqual(stderr.getvalue(), '')
        self.assertEqual(hook_bridge.get_policy_diagnostics(self.board), [])

    def test_degraded_guard_preserves_local_and_required_read_only_enforcement(self):
        local_reason = hook_bridge._READONLY_REASON
        shell = (self.board, ROOT, 'codex', ROOT, 'Bash', {'command': 'git status'})
        with patch.object(hook_bridge.archive_bridge, '_post_json', return_value=None) as post:
            self.request('UserPromptSubmit', prompt='验证只读')
            self.assertEqual(hook_bridge.runner_read_only_denial(*shell), local_reason)
            self.assertNotIn('entry_policy_degraded', post.call_args.args[1])
            post.return_value = {'decision': 'deny', 'reason': '拒绝 shell'}
            self.assertEqual(hook_bridge.runner_read_only_denial(*shell), '拒绝 shell')
            self.assertNotIn('entry_policy_degraded', post.call_args.args[1])
            post.return_value = {'decision': 'block', 'reason': '必须结束校验'}
            for _ in range(4):
                result = hook_bridge.request_policy(self.board, self.event('Stop'), require_response=True)
                self.assertEqual(result, {'block': '必须结束校验', 'enforced': True})
                self.assertNotIn('entry_policy_degraded', post.call_args.args[1])
            for flag in ('workflow_read_only', 'team_turn_read_only'):
                with self.subTest(flag=flag):
                    if flag == 'workflow_read_only':
                        self.board.followups[ROOT] = {'status': 'running', flag: True}
                    else:
                        self.board.followups.clear()
                        self.enable_team()
                    post.return_value = {'decision': 'allow'}
                    self.assertEqual(self.request('PreToolUse', tool_name='Edit'), {'block': local_reason, 'enforced': True})
                    self.assertTrue(post.call_args.args[1][flag])
                    self.assertNotIn('entry_policy_degraded', post.call_args.args[1])
                    post.return_value = None
                    self.assertEqual(self.request('PreToolUse', tool_name='Bash'), {'block': local_reason, 'enforced': True})
                    post.return_value = {'decision': 'block', 'reason': '只读校验未完成'}
                    for _ in range(4):
                        self.assertEqual(self.request('Stop'), {'block': '只读校验未完成', 'enforced': True})
                        self.assertNotIn('entry_policy_degraded', post.call_args.args[1])

    def test_stop_fuses_on_third_same_reason_or_fourth_changed_reason(self):
        with patch.object(hook_bridge.archive_bridge, '_post_json') as post, \
                patch('sys.stderr', new_callable=StringIO) as stderr:
            for reasons in (('缺少  登记', '缺少\n登记', '缺少 登记'), ('a', 'b', 'c', 'd')):
                with self.subTest(reasons=reasons):
                    for reason in reasons[:-1]:
                        post.return_value = {'decision': 'block', 'reason': reason}
                        self.assertEqual(self.request('Stop'), {'block': reason, 'enforced': False})
                    post.return_value = {'decision': 'block', 'reason': reasons[-1]}
                    self.assertEqual(self.request('Stop'), {})
            self.assertEqual(stderr.getvalue().count('released Stop after repeated external blocks'), 2)

    def test_stop_streak_resets_on_tool_progress_or_turn_end(self):
        stop_block = {'decision': 'block', 'reason': '未完成'}
        cases = (
            ('PreToolUse', {'decision': 'allow'}),
            ('PostToolUse', None),
            ('Stop', {'decision': 'allow'}),
            ('Interrupt', {'decision': 'allow'}),
        )
        with patch.object(hook_bridge.archive_bridge, '_post_json') as post:
            for name, response in cases:
                with self.subTest(progress=name):
                    post.return_value = stop_block
                    for _ in range(2):
                        self.assertEqual(self.request('Stop'), {'block': '未完成', 'enforced': False})
                    post.reset_mock()
                    post.return_value = response
                    self.assertEqual(self.request(name), {})
                    if name == 'PostToolUse':
                        post.assert_not_called()
                        self.assertTrue(self.board._hook_policy_guard[(('codex', ROOT), None)].had_tool_progress)
                    post.return_value = stop_block
                    self.assertEqual(self.request('Stop'), {'block': '未完成', 'enforced': False})
                    post.return_value = {'decision': 'allow'}
                    self.assertEqual(self.request('Stop'), {})

    def test_tool_and_stop_deadlock_fuses_on_second_stop_without_progress(self):
        with patch.object(hook_bridge.archive_bridge, '_post_json') as post, \
                patch('sys.stderr', new_callable=StringIO) as stderr:
            for expected in ({'block': '暂不能结束', 'enforced': False}, {}):
                post.return_value = {'decision': 'deny', 'reason': '工具被拒'}
                self.assertEqual(self.request('PreToolUse'), {'block': '工具被拒', 'enforced': False})
                post.return_value = {'decision': 'block', 'reason': '暂不能结束'}
                self.assertEqual(self.request('Stop'), expected)
            self.assertIn('released Stop after repeated tool/Stop denial', stderr.getvalue())

    def test_new_context_clears_tool_and_stop_deadlock(self):
        for name, provider in (('UserPromptSubmit', 'claude'), ('PreInvocation', 'antigravity')):
            with self.subTest(name=name), patch.object(hook_bridge.archive_bridge, '_post_json') as post:
                post.return_value = {'decision': 'deny', 'reason': '工具被拒'}
                self.assertEqual(self.request('PreToolUse', provider=provider), {'block': '工具被拒', 'enforced': False})
                post.return_value = {'decision': 'block', 'reason': '暂不能结束'}
                self.assertEqual(self.request('Stop', provider=provider), {'block': '暂不能结束', 'enforced': False})
                post.return_value = {'additionalContext': '可执行的解锁步骤'}
                self.assertEqual(self.request(name, provider=provider), {'context': '可执行的解锁步骤'})
                post.return_value = {'decision': 'block', 'reason': '暂不能结束'}
                for _ in range(2):
                    self.assertEqual(self.request('Stop', provider=provider), {'block': '暂不能结束', 'enforced': False})

    def test_continuations_share_guard_and_background_and_subagents_are_isolated(self):
        def resolve(sid, provider):
            return ROOT if sid == 'cli-child' and provider == 'codex' else None

        with patch.object(hook_bridge.cli_continuations, 'root_for_child', side_effect=resolve), \
                patch.object(hook_bridge.archive_bridge, '_post_json', return_value={
                    'decision': 'block', 'reason': '未完成',
                }) as post, patch('sys.stderr', new_callable=StringIO):
            self.assertEqual(self.request('Stop'), {'block': '未完成', 'enforced': False})
            self.assertEqual(self.request('Stop', session_id='cli-child'), {'block': '未完成', 'enforced': False})
            self.assertEqual(post.call_args.args[1]['host_session_id'], ROOT)
            post.reset_mock()
            for flag in ('async_rewake', 'isolated_background', 'ephemeral'):
                self.assertEqual(self.request('PostToolUse', **{flag: True}), {})
            self.assertEqual(self.request('PostToolUse', subagent=True, root_board_sid=ROOT, session_id='sub'), {})
            self.assertEqual(self.request('PostToolUse', provider='claude'), {})
            post.assert_not_called()
            self.assertEqual(self.request('Stop', session_id='cli-child'), {})

    def test_guard_evicts_least_recently_used_and_is_scoped_to_board(self):
        self.request('PostToolUse')
        for sid in range(511):
            self.request('PostToolUse', session_id=str(sid))
        self.request('PostToolUse')
        self.request('PostToolUse', session_id='new')
        guards = self.board._hook_policy_guard
        self.assertEqual(len(guards), 512)
        self.assertNotIn((('codex', '0'), None), guards)
        self.assertIn((('codex', ROOT), None), guards)
        other = SimpleNamespace(lock=threading.RLock(), sessions={}, followups={})
        hook_bridge.request_policy(other, self.event('PostToolUse'))
        self.assertEqual(len(other._hook_policy_guard), 1)
        self.assertIsNot(other._hook_policy_guard[(('codex', ROOT), None)], guards[(('codex', ROOT), None)])

    def test_authenticated_transport_and_fail_open(self):
        records = []

        class Service(BaseHTTPRequestHandler):
            def do_POST(self):
                records.append((self.path, self.headers['X-Board-Token'],
                                json.loads(self.rfile.read(int(self.headers['Content-Length'])))))
                if len(records) > 1:
                    self.send_response(302)
                    self.send_header('Location', f'http://127.0.0.1:{self.server.server_port}/redirect')
                    self.end_headers()
                    return
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"additionalContext":"connected"}')

            def log_message(self, *args):
                pass

        (self.data / 'token').write_text('local-test-token')
        with ThreadingHTTPServer(('127.0.0.1', 0), Service) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            env = {'LARKAI_BACKEND_URL': f'http://127.0.0.1:{server.server_port}',
                   'LARKAI_DATA_DIR': str(self.data), 'LARKAI_HOOK_BRIDGE_DISABLED': '0'}
            event = self.event('SessionStart')
            try:
                with patch.dict('os.environ', env):
                    self.assertEqual(self.apply(event)['hookSpecificOutput']['additionalContext'], 'connected')
                    self.assertEqual(records[0][:2], ('/api/hooks/policy', 'local-test-token'))
                    self.assertIsNone(self.apply(event))  # 302 must not transmit another request
                with patch.dict('os.environ', dict(env, LARKAI_HOOK_BRIDGE_DISABLED='1')):
                    self.assertIsNone(self.apply(event))
                self.assertEqual(len(records), 2)
            finally:
                server.shutdown()
                thread.join(2)
        with socket.socket() as closed_port:
            closed_port.bind(('127.0.0.1', 0))
            with patch.dict('os.environ', dict(env, LARKAI_BACKEND_URL=f'http://127.0.0.1:{closed_port.getsockname()[1]}')):
                original = {'decision': 'allow'}
                self.assertIs(self.apply(self.event('Stop'), original), original)

    def _enable_tiered_team(self):
        cfg = next(p for p in teams.default_seed_presets() if p['id'] == 'tiered-dev')
        cfg.update(entry_role='2-2', entry_role_pinned=True)
        teams.enable_team_session(ROOT, cfg)
        return cfg

    def test_team_coordinator_browser_tools_are_denied_in_each_host(self):
        self._enable_tiered_team()
        tools = (
            ('call_mcp_tool', {'ServerName': 'chrome_devtools'}),
            ('chrome_devtools/evaluate_script', {}),
            ('mcp__chrome_devtools__evaluate_script', {}),
            ('mcp__playwright__browser_click', {}),
            ('browser_subagent', {}),
        )
        with patch.dict(os.environ, {'LARKAI_HOOK_BRIDGE_DISABLED': '1'}):
            for provider in ('antigravity', 'claude', 'codex', 'trae'):
                for role in ('2-2', '3-1'):
                    teams.update_team_state(
                        ROOT, status='running', active_role_id=role,
                        active_role_is_coordinator=True, active_worker_sid=ROOT,
                    )
                    for name, args in tools:
                        with self.subTest(provider=provider, role=role, tool=name):
                            if provider == 'antigravity':
                                with patch.object(session_hosts, 'register', return_value=ROOT):
                                    event = antigravity_hook_dispatch.normalize({
                                        'hookEventName': 'PreToolUse',
                                        'conversationId': str(uuid.uuid4()),
                                        'toolCall': {'name': name, 'args': args},
                                    }, gemini_home=self.data)
                            else:
                                event = self.event('PreToolUse', provider=provider, tool_name=name, tool_input=args)
                            policy = hook_bridge.request_policy(self.board, event)
                            self.assertIs(policy.get('enforced'), True)
                            reason = policy['block']
                            self.assertIn('委派给 @operator', reason)
                            self.assertIn('<tower-delegate to="operator">浏览器操作任务</tower-delegate>', reason)
                            output = hook_bridge.merge_output(event, {'decision': 'allow'}, policy)
                            if provider == 'antigravity':
                                self.assertEqual(output, {'decision': 'deny', 'reason': reason})
                            else:
                                self.assertEqual(output, {'hookSpecificOutput': {
                                    'hookEventName': 'PreToolUse', 'permissionDecision': 'deny',
                                    'permissionDecisionReason': reason,
                                }})

    def test_browser_tool_variants_and_non_browser_tools(self):
        for key, server in (
            ('ServerName', 'chrome_devtools'), ('server_name', 'chrome-devtools'),
            ('serverName', 'playwright'), ('server', 'puppeteer'), ('server', 'claude-in-chrome'),
            ('server', 'browser'), ('server', 'browser-use'), ('server', 'browser_use'),
        ):
            with self.subTest(key=key, server=server):
                self.assertTrue(hook_bridge._is_browser_tool('call_mcp_tool', {key: server}))
        for name in (
            'chrome-devtools/click', 'mcp_chrome_devtools_click', 'mcp__chrome-devtools__click',
            'playwright/click', 'mcp_playwright_click', 'puppeteer/click', 'mcp_puppeteer_click',
            'mcp__puppeteer__click', 'claude-in-chrome/click', 'mcp__claude-in-chrome__click',
            'mcp_claude_in_chrome_click', 'browser/click', 'mcp_browserNavigate', 'mcp_browser_use_click',
            'mcp__browser__click', 'mcp__browser-use__click', 'open_browser_url', 'read_browser_page',
        ):
            with self.subTest(tool=name):
                self.assertTrue(hook_bridge._is_browser_tool(name, None))

        self._enable_tiered_team()
        for name, args in (
            ('search_web', {}), ('web_search', {}), ('web_fetch', {}), ('read_url_content', {}),
            ('call_mcp_tool', {'ServerName': 'figma'}), ('call_mcp_tool', {'server': []}),
            ('mcp__figma__browser_click', {}), ('Bash', {'command': 'pwd'}), ('Read', {}),
        ):
            with self.subTest(tool=name, args=args):
                self.assertEqual(self.request('PreToolUse', tool_name=name, tool_input=args), {})

    def test_browser_rule_skips_non_coordinators_and_inactive_teams(self):
        cfg = self._enable_tiered_team()
        tools = {'tool_name': 'chrome_devtools/evaluate_script'}
        for fields in (
            {'session_id': 'ordinary-session'},
            {'team_role_id': 'operator', 'is_coordinator': True},
        ):
            with self.subTest(fields=fields):
                self.assertEqual(self.request('PreToolUse', **tools, **fields), {})
        self.assertEqual(self.request('PostToolUse', **tools), {})
        teams.disable_team_session(ROOT)
        self.assertEqual(self.request('PreToolUse', **tools), {})

        cfg['id'] = 'disabled-operator'
        next(role for role in cfg['roles'] if role['id'] == 'operator')['enabled'] = False
        teams.enable_team_session(ROOT, cfg)
        self.assertEqual(self.request('PreToolUse', **tools), {})

    def test_worker_and_native_subagent_cannot_bypass_browser_guard(self):
        self._enable_tiered_team()
        for fields in ({'team_role_id': '2-1'},
                       {'team_role_id': '2-2#review', 'is_coordinator': True},
                       {'team_role_id': '3-1', 'subagent': True}):
            result = self.request('PreToolUse', tool_name='mcp__browser__click', **fields)
            self.assertTrue(result.get('enforced'))
            self.assertIn('operator', result['block'])
        self.assertEqual(hook_bridge._subagent_type('spawn_agent', {}), 'self')
        self.assertEqual(hook_bridge._subagent_type('mcp__spawn_agent', {'agent_type': 'browser'}), 'browser')
        for readonly in (False, True):
            result = self.request('PreToolUse', tool_name='spawn_agent', tool_input={}, team_worker_read_only=readonly)
            self.assertTrue(result.get('enforced'))

    def test_auto_entry_is_root_coordinator_without_explicit_metadata(self):
        cfg = next(p for p in teams.default_seed_presets() if p['id'] == 'tiered-dev')
        teams.enable_team_session(ROOT, cfg)
        teams.update_team_state(ROOT, status='idle', active_role_id=None)
        payload = hook_bridge._payload(self.board, self.event('UserPromptSubmit'), 'codex', ROOT)
        self.assertEqual(payload['team_role_id'], teams.entry_role_id(cfg))
        self.assertTrue(payload['is_coordinator'])
        self.assertEqual(payload['archive_mode'], 'coordinator_write')

    def test_browser_rule_prompt_requires_active_operator_and_coordinator(self):
        cfg = self._enable_tiered_team()
        roles = {role['id']: role for role in cfg['roles']}
        operator = roles['operator']
        operator['mention'] = 'web-ops'
        for role_id, coordinator, enabled, expected in (
            ('2-2', True, True, True),
            ('3-1', True, True, True),
            ('operator', True, True, False),
            ('3-1', False, True, False),
            ('3-1', True, False, False),
        ):
            with self.subTest(role=role_id, coordinator=coordinator, operator_enabled=enabled):
                operator['enabled'] = enabled
                prompt, _ = teams.build_worker_prompt_with_delta(
                    ROOT, cfg, roles[role_id], '查看页面', is_coordinator=coordinator,
                )
                self.assertEqual('编队主控禁止直接调用浏览器工具' in prompt, expected)
                self.assertEqual('<tower-delegate to="web-ops">浏览器操作任务</tower-delegate>' in prompt, expected)

    def test_team_policy_resolves_archive_mode_and_honors_explicit_hook_metadata(self):
        self._enable_tiered_team()
        teams.update_team_state(ROOT, status='running', active_roles=[
            {'role_id': '2-2', 'worker_sid': 'review-slot', 'action_mode': 'review'},
        ])
        fields = {'provider': 'antigravity', 'session_id': WORKER,
                  'team_root_session_id': ROOT, 'team_role_id': '2-2'}
        cases = (
            ({}, False, 'read_only'),
            ({'is_coordinator': True, 'archive_mode': 'auto'}, True, 'coordinator_write'),
            ({'is_coordinator': True, 'archive_mode': 'invalid'}, True, 'coordinator_write'),
            ({'is_coordinator': True, 'archive_mode': 'skip_context'}, True, 'skip_context'),
            ({'is_coordinator': False, 'team_role_id': '3-1'}, False, 'read_only'),
            ({'is_coordinator': True, 'subagent': True}, False, 'read_only'),
            ({'is_coordinator': True, 'session_id': 'review-slot'}, False, 'read_only'),
            ({'is_coordinator': True, 'team_role_id': '2-2#review'}, False, 'read_only'),
            ({'session_id': ROOT}, False, 'coordinator_write'),
        )
        for extra, coordinator, archive_mode in cases:
            with self.subTest(extra=extra):
                event = self.event('PreInvocation', **(fields | extra))
                payload = hook_bridge._payload(self.board, event, 'antigravity', event['session_id'])
                self.assertIs(payload['is_coordinator'], coordinator)
                self.assertEqual(payload['archive_mode'], archive_mode)

    def test_channel_bucket_roles_keep_coordinator_archive_policy(self):
        self._enable_tiered_team()
        for role_id in ('2-2', '3-1'):
            for suffix in ('#codex:aiden_gw:', '#aiden', '#codex:provider:profile'):
                with self.subTest(role=role_id, suffix=suffix):
                    key = role_id + suffix
                    teams.bind_worker_session(ROOT, key, WORKER, 'codex')
                    teams.update_team_state(ROOT, status='running', active_role_id=role_id,
                                            active_role_is_coordinator=True, active_worker_sid=WORKER,
                                            active_harness='cli', active_roles=[])
                    for explicit in (None, key):
                        event = self.event('UserPromptSubmit', session_id=WORKER, team_role_id=explicit)
                        payload = hook_bridge._payload(self.board, event, 'codex', WORKER)
                        self.assertTrue(payload['is_coordinator'])
                        self.assertEqual(payload['archive_mode'], 'coordinator_write')
                        self.assertEqual(payload['team']['harness'], teams.archive_policy_harness(
                            'codex', 'cli', archive_mode='coordinator_write'))

    def test_channel_suffix_does_not_hide_delegated_slot_or_readonly_gate(self):
        self._enable_tiered_team()
        for token in ('research', 'review', 'plan', 'code', 'ops', 'readonly', 'codex-fallback', 'aiden-light'):
            for suffix in ('#codex:aiden_gw:', '#aiden', '#aiden-light'):
                with self.subTest(token=token, suffix=suffix):
                    key = '3-1#' + token + suffix
                    event = self.event('PreInvocation', provider='antigravity', session_id=WORKER,
                                       team_root_session_id=ROOT, team_role_id=key,
                                       is_coordinator=True, archive_mode='coordinator_write')
                    payload = hook_bridge._payload(self.board, event, 'antigravity', WORKER)
                    self.assertFalse(payload['is_coordinator'])
                    self.assertEqual(payload['archive_mode'], 'read_only')
                    self.assertEqual(payload['team_role_read_only'], token in {'research', 'review', 'plan'})

    def test_team_payload_harness_precedence(self):
        cfg = self._enable_tiered_team()
        role = next(r for r in cfg['roles'] if r['id'] == '3-1')
        role['harness'] = 'cli'
        teams.enable_team_session(ROOT, cfg)
        for event_harness, slot_harness, state_harness, expected in (
            ('app', 'cli', 'cli', 'app'), (None, 'app', 'cli', 'app'),
            (None, None, 'app', 'app'), (None, None, None, 'cli'),
        ):
            with self.subTest(event=event_harness, slot=slot_harness, state=state_harness):
                teams.update_team_state(ROOT, active_harness=state_harness, active_roles=[
                    {'role_id': '3-1', 'worker_sid': WORKER, 'harness': slot_harness}])
                event = self.event('UserPromptSubmit', session_id=WORKER, team_root_session_id=ROOT,
                                   team_role_id='3-1', is_coordinator=False, harness=event_harness)
                self.assertEqual(hook_bridge._payload(self.board, event, 'codex', WORKER)['team']['harness'], expected)

    def test_subagent_of_root_worker_has_read_only_archive_mode(self):
        self._enable_tiered_team()
        event = self.event('PreInvocation', session_id='native-subagent', subagent=True)
        payload = hook_bridge._payload(self.board, event, 'antigravity', ROOT)
        self.assertFalse(payload['is_coordinator'])
        self.assertEqual(payload['archive_mode'], 'read_only')

    def test_subagent_ignores_explicit_archive_write_mode(self):
        self._enable_tiered_team()
        for archive_mode in ('coordinator_write', 'slot_write'):
            with self.subTest(archive_mode=archive_mode):
                event = self.event(
                    'PreInvocation', session_id='native-subagent', subagent=True,
                    team_root_session_id=ROOT, is_coordinator=True, archive_mode=archive_mode,
                )
                payload = hook_bridge._payload(self.board, event, 'antigravity', WORKER)
                self.assertFalse(payload['is_coordinator'])
                self.assertEqual(payload['archive_mode'], 'read_only')

    def test_delegated_subslot_cannot_write_archive_even_when_reusing_root(self):
        cfg = next(p for p in teams.default_seed_presets() if p['id'] == 'tiered-dev')
        role_id = cfg['coordinator_role']
        role = next(role for role in cfg['roles'] if role['id'] == role_id)
        cases = (
            ('code', WORKER, 'coordinator_write', 'auto', 'read_only'),
            ('review', WORKER, 'slot_write', 'coordinator_write', 'read_only'),
            ('code', ROOT, None, 'slot_write', 'read_only'),
            ('review', ROOT, None, 'auto', 'read_only'),
            ('code', ROOT, 'coordinator_write', 'skip_context', 'skip_context'),
            ('review', ROOT, 'skip_context', 'slot_write', 'skip_context'),
        )
        for action, sid, event_mode, role_mode, expected in cases:
            with self.subTest(action=action, sid=sid, event_mode=event_mode, role_mode=role_mode):
                role['archive_mode'] = role_mode
                teams.enable_team_session(ROOT, cfg)
                teams.update_team_state(ROOT, status='running', active_roles=[
                    {'role_id': role_id, 'worker_sid': sid, 'action_mode': action},
                ])
                event = self.event(
                    'PreInvocation', session_id=sid, team_root_session_id=ROOT,
                    team_role_id=role_id, archive_mode=event_mode,
                )
                payload = hook_bridge._payload(self.board, event, 'antigravity', sid)
                self.assertFalse(payload['is_coordinator'])
                self.assertEqual(payload['archive_mode'], expected)

    def test_antigravity_first_launch_hook_notifies_delegation_before_policy(self):
        cfg = self._enable_tiered_team()
        teams.update_team_state(ROOT, status='running')
        role = next(role for role in cfg['roles'] if role['id'] == '2-1')
        receipt = {'ok': True}
        self.board.lock = threading.Lock()
        for name, response in (('SessionStart', receipt), ('PreToolUse', None), ('PreInvocation', TimeoutError())):
            with self.subTest(name=name, response=response):
                launch = {
                    'session_id': WORKER, 'team_root_session_id': ROOT, 'team_role_id': role['id'],
                    'team_is_coordinator': response is receipt, 'team_archive_mode': 'skip_context',
                    'team_permission_mode': 'write' if response is receipt else 'read_only',
                    'team_role_spec': role, 'team_mode': 'dynamic', 'model': 'launch-model', 'cwd': '/launch-workspace',
                }
                self.board.antigravity_launches = {'launch-id': launch}
                calls = []
                handler = self.antigravity_hook_handler()

                def notify(*args, **kwargs):
                    self.assertFalse(self.board.lock.locked())
                    self.assertTrue(launch['delegation_notified'])
                    calls.append('delegation')
                    if isinstance(response, Exception):
                        raise response
                    return response

                def policy(path, payload, **kwargs):
                    calls.append('policy')
                    self.assertEqual(path, '/api/hooks/policy')
                    self.assertEqual(payload['root_session_id'], ROOT)
                    self.assertEqual(payload['team_role_id'], role['id'])
                    self.assertIs(payload['is_coordinator'], launch['team_is_coordinator'])
                    self.assertEqual(payload['archive_mode'], launch['team_archive_mode'])
                    self.assertIs(payload['team_worker_read_only'], launch['team_permission_mode'] == 'read_only')
                    return {'ok': True, 'output': {}}

                with patch('antigravity_hook_dispatch.normalize') as normalize, \
                        patch.object(antigravity_handler.antigravity_sessions, 'subagent_parent_info', return_value=(None, None)), \
                        patch.object(antigravity_handler.antigravity_sessions, 'find_transcript', return_value=None), \
                        patch.object(hook_bridge.archive_bridge, 'notify_worker_delegation', side_effect=notify) as notify_mock, \
                        patch.object(hook_bridge.archive_bridge, '_post_json', side_effect=policy):
                    for event_name, launch_id in ((name, 'launch-id'), ('PreInvocation', None)):
                        normalize.return_value = self.event(event_name, provider='antigravity', session_id=WORKER,
                                                            native_session_id='native', launch_id=launch_id,
                                                            tool_name='write_to_file' if event_name == 'PreToolUse' else None)
                        antigravity_handler.AntigravityHandlers.handle_antigravity_hook(handler)
                        self.assertEqual(handler.send_json.call_args.args[0], 200, handler.send_json.call_args)
                        if event_name == 'PreToolUse':
                            self.assertEqual(handler.send_json.call_args.args[1]['output']['decision'], 'deny')

                self.assertEqual(calls, ['delegation', 'policy', 'policy'])
                notify_mock.assert_called_once_with(
                    WORKER, root_session_id=ROOT, role_spec=role, archive_mode='skip_context', host='antigravity',
                    model='launch-model', harness='app', team_mode='dynamic', workspace='/launch-workspace', timeout=0.5,
                )
                self.assertEqual(launch.get('delegation_response'), receipt if response is receipt else None)
                self.assertEqual(launch['delegation_notified_sid'], WORKER if response is receipt else None)

    def test_antigravity_cold_launch_keeps_metadata_with_worker_history_only(self):
        cfg = self._enable_tiered_team()
        role = next(role for role in cfg['roles'] if role['id'] == '2-2')
        teams.update_team_state(ROOT, status='running')

        for sid, first_hook in (('session-start-worker', 'SessionStart'), ('watch-worker', 'PreInvocation')):
            with self.subTest(first_hook=first_hook):
                self.board.antigravity_launches = {'launch-id': {
                    'session_id': sid, 'team_root_session_id': ROOT, 'team_role_id': role['id'],
                    'team_is_coordinator': True, 'team_archive_mode': 'coordinator_write',
                    'team_role_spec': role, 'team_mode': 'dynamic',
                }}
                calls = Mock()
                calls.notify.return_value = {}
                calls.policy.return_value = {'output': {}}

                def decide(event):
                    if event['hook_event_name'] == 'SessionStart':
                        teams.record_worker_history(ROOT, sid)
                    return {}, None, False, None

                handler = self.antigravity_hook_handler(decide=decide)
                with patch('antigravity_hook_dispatch.normalize') as normalize, \
                        patch.object(antigravity_handler.antigravity_sessions, 'subagent_parent_info', return_value=(None, None)), \
                        patch.object(antigravity_handler.antigravity_sessions, 'find_transcript', return_value=None), \
                        patch.object(hook_bridge.archive_bridge, 'notify_worker_delegation', calls.notify), \
                        patch.object(hook_bridge.archive_bridge, '_post_json', calls.policy):
                    def run_hook(name):
                        normalize.return_value = self.event(
                            name, provider='antigravity', session_id=sid,
                            native_session_id=sid, launch_id='launch-id',
                        )
                        antigravity_handler.AntigravityHandlers.handle_antigravity_hook(handler)
                        self.assertEqual(handler.send_json.call_args.args[0], 200, handler.send_json.call_args)

                    if first_hook == 'SessionStart':
                        run_hook(first_hook)
                    else:
                        teams.record_worker_history(ROOT, sid)
                    self.assertEqual(teams.root_for_worker_session(sid), ROOT)
                    self.assertEqual(teams.get_team_session(ROOT)['workers'], {})
                    run_hook('PreInvocation')

                calls.notify.assert_called_once()
                self.assertEqual([call[0] for call in calls.mock_calls],
                                 ['notify', 'policy', 'policy'] if first_hook == 'SessionStart' else ['notify', 'policy'])
                route, payload = calls.policy.call_args.args
                self.assertEqual(route, '/api/hooks/policy')
                self.assertEqual(payload['hook_event_name'], 'PreInvocation')
                self.assertEqual(payload['team_role_id'], role['id'])
                self.assertIs(payload['is_coordinator'], True)
                self.assertEqual(payload['archive_mode'], 'coordinator_write')

    def test_antigravity_reused_hook_uses_bound_role_and_live_archive_policy(self):
        cfg = self._enable_tiered_team()
        native_id = '70707070-8080-4090-80a0-b0b0b0b0b0b2'
        launch_id = '70707070-8080-4090-80a0-b0b0b0b0b0b3'
        sid = session_hosts.canonical('antigravity', native_id)
        teams.bind_worker_session(ROOT, '2-2', sid, 'antigravity', native_id)
        teams.update_team_state(
            ROOT, status='running', active_worker_sid=sid, active_role_id='2-2',
            active_role_is_coordinator=False,
        )
        launch = {
            'session_id': sid, 'team_root_session_id': ROOT, 'team_role_id': '3-1',
            'team_is_coordinator': False, 'team_archive_mode': 'coordinator_write',
            'team_permission_mode': 'read_only',
        }
        self.board.antigravity_launches = {launch_id: launch}
        self.board.lock = threading.Lock()
        handler = self.antigravity_hook_handler()

        with patch.object(session_hosts, 'DATA_DIR', self.data), \
             patch.object(session_hosts, 'DB', self.data / 'session-hosts.sqlite3'), \
             patch.object(antigravity_handler.antigravity_sessions, 'GEMINI_HOME', self.data / 'gemini'), \
             patch.object(hook_bridge.archive_bridge, 'notify_worker_delegation') as notify, \
             patch.object(hook_bridge.archive_bridge, '_post_json', return_value={'output': {}}) as post:
            for mode in ('read_only', 'skip_context'):
                cfg['roles'] = [dict(role, archive_mode=mode) if role['id'] == '2-2' else role for role in cfg['roles']]
                teams.update_team_session_config(ROOT, cfg)
                for launch_fields in ({'launchId': launch_id}, {}):
                    with self.subTest(mode=mode, explicit_launch=bool(launch_fields)):
                        post.reset_mock()
                        handler.read_plugin_json.return_value = {
                            'hookEventName': 'PreInvocation', 'conversationId': native_id,
                            'lastUserInput': '继续处理', **launch_fields,
                        }
                        antigravity_handler.AntigravityHandlers.handle_antigravity_hook(handler)
                        self.assertEqual(handler.send_json.call_args.args[0], 200, handler.send_json.call_args)
                        event = handler.antigravity_decide.call_args.args[0]
                        self.assertTrue({'team_role_id', 'is_coordinator', 'archive_mode',
                                         'team_permission_mode'}.isdisjoint(event))
                        post.assert_called_once()
                        route, payload = post.call_args.args
                        self.assertEqual(route, '/api/hooks/policy')
                        self.assertEqual(payload['root_session_id'], ROOT)
                        self.assertEqual(payload['team_role_id'], '2-2')
                        self.assertIs(payload['is_coordinator'], False)
                        self.assertEqual(payload['archive_mode'], mode)
            teams.update_team_state(ROOT, active_role_is_coordinator=True, active_roles=[
                {'role_id': '2-2', 'worker_sid': sid, 'permission_mode': 'write'},
            ])
            post.reset_mock()
            handler.antigravity_decide.reset_mock()
            handler.read_plugin_json.return_value = {
                'hookEventName': 'PreToolUse', 'conversationId': native_id, 'launchId': launch_id,
                'toolCall': {'name': 'write_to_file'},
            }
            antigravity_handler.AntigravityHandlers.handle_antigravity_hook(handler)
            self.assertEqual(handler.send_json.call_args.args[0], 200, handler.send_json.call_args)
            handler.antigravity_decide.assert_called_once()
            self.assertNotIn('team_permission_mode', handler.antigravity_decide.call_args.args[0])
            payload = post.call_args.args[1]
            self.assertTrue(payload['is_coordinator'])
            self.assertFalse(payload['team_worker_read_only'])
            notify.assert_not_called()

    def test_tiered_dev_entry_role_active_coordinator_and_stop_enforcement(self):
        self._enable_tiered_team()
        teams.bind_worker_session(ROOT, '2-2', ROOT, 'antigravity')
        teams.update_team_state(
            ROOT,
            status='running',
            active_role_id='2-2',
            active_role_is_coordinator=True,
            active_worker_sid=ROOT,
            active_roles=[{'role_id': '2-2', 'worker_sid': ROOT}],
        )
        with patch.object(hook_bridge.archive_bridge, '_post_json', return_value={'decision': 'continue', 'reason': '请先建档'}) as post:
            out = self.apply(self.event('Stop', provider='antigravity'))
            self.assertEqual(out, {'decision': 'continue', 'reason': '请先建档'})
            payload = post.call_args.args[1]
            self.assertTrue(payload['is_team_session'])
            self.assertEqual(payload['team_role_id'], '2-2')
            self.assertTrue(payload['is_coordinator'])

        triage_worker = 'triage-worker-sid'
        teams.bind_worker_session(ROOT, '2-2', triage_worker, 'antigravity')
        teams.update_team_state(
            ROOT,
            status='running',
            active_role_id='2-2',
            active_role_is_coordinator=True,
            active_worker_sid=triage_worker,
            active_roles=[{'role_id': '2-2', 'worker_sid': triage_worker}],
        )
        with patch.object(hook_bridge.archive_bridge, '_post_json', return_value={'additionalContext': '建档指引'}) as post:
            out = self.apply(self.event('PreInvocation', provider='antigravity', session_id=triage_worker))
            self.assertEqual(out['injectSteps'], [{'systemMessage': {'systemMessage': '建档指引'}}])
            payload = post.call_args.args[1]
            self.assertEqual(payload['team_role_id'], '2-2')
            self.assertTrue(payload['is_coordinator'])

    def test_tiered_dev_entry_role_idle_at_root_is_coordinator(self):
        self._enable_tiered_team()
        with patch.object(hook_bridge.archive_bridge, '_post_json', return_value={'ok': True, 'output': {}}) as post:
            # Before any worker binding in team_workers
            self.request('PreInvocation', provider='antigravity')
            unbound_payload = post.call_args.args[1]
            self.assertEqual(unbound_payload['team_role_id'], '2-2')
            self.assertTrue(unbound_payload['is_coordinator'])

            # After 2-2 is bound to root and idle
            teams.bind_worker_session(ROOT, '2-2', ROOT, 'antigravity')
            teams.update_team_state(ROOT, status='idle', active_role_id=None, active_worker_sid=None, active_roles=[])
            self.request('PreInvocation', provider='antigravity')
            idle_payload = post.call_args.args[1]
            self.assertEqual(idle_payload['team_role_id'], '2-2')
            self.assertTrue(idle_payload['is_coordinator'])

    def test_tiered_dev_escalated_architect_and_delegated_reviewer_roles(self):
        self._enable_tiered_team()
        architect_sid = 'architect-worker'
        reviewer_sid = 'reviewer-2-2-sid'
        teams.bind_worker_session(ROOT, '2-2', ROOT, 'antigravity')
        teams.bind_worker_session(ROOT, '3-1', architect_sid, 'antigravity')
        teams.update_team_state(
            ROOT,
            status='running',
            active_role_id='3-1',
            active_role_is_coordinator=True,
            active_worker_sid=architect_sid,
            active_roles=[{'role_id': '3-1', 'worker_sid': architect_sid}],
        )
        with patch.object(hook_bridge.archive_bridge, '_post_json', return_value={'decision': 'continue', 'reason': '未验收'}) as post:
            # @3-1 is coordinator and Stop block is enforced
            self.assertEqual(
                self.apply(self.event('Stop', provider='antigravity', session_id=architect_sid)),
                {'decision': 'continue', 'reason': '未验收'},
            )
            self.assertEqual(post.call_args.args[1]['team_role_id'], '3-1')
            self.assertTrue(post.call_args.args[1]['is_coordinator'])

            # Even if @3-1 shares ROOT where 2-2 was previously bound, active_worker_sid resolves 3-1
            teams.update_team_state(
                ROOT,
                status='running',
                active_role_id='3-1',
                active_role_is_coordinator=True,
                active_worker_sid=ROOT,
                active_roles=[{'role_id': '3-1', 'worker_sid': ROOT}],
            )
            self.assertEqual(
                self.apply(self.event('Stop', provider='antigravity', session_id=ROOT)),
                {'decision': 'continue', 'reason': '未验收'},
            )
            self.assertEqual(post.call_args.args[1]['team_role_id'], '3-1')
            self.assertTrue(post.call_args.args[1]['is_coordinator'])

            # @3-1 delegates @2-2 with mode="review" -> is_coordinator=False, Stop block suppressed
            teams.bind_worker_session(ROOT, '2-2#review', reviewer_sid, 'antigravity')
            teams.update_team_state(
                ROOT,
                status='running',
                active_role_id='2-2',
                active_role_is_coordinator=False,
                active_worker_sid=reviewer_sid,
                active_roles=[{'role_id': '2-2', 'worker_sid': reviewer_sid, 'action_mode': 'review'}],
            )
            self.assertIsNone(self.apply(self.event('Stop', provider='antigravity', session_id=reviewer_sid)))
            review_payload = post.call_args.args[1]
            self.assertEqual(review_payload['team_role_id'], '2-2')
            self.assertFalse(review_payload['is_coordinator'])

            # Parallel subslot with slot_id or explicit event is_coordinator=False -> is_coordinator=False
            teams.update_team_state(
                ROOT,
                status='running',
                active_role_id='2-2',
                active_role_is_coordinator=None,
                active_worker_sid=reviewer_sid,
                active_roles=[{'role_id': '2-2', 'worker_sid': reviewer_sid, 'slot_id': '2-2#batch1:1'}],
            )
            self.assertIsNone(self.apply(self.event('Stop', provider='antigravity', session_id=reviewer_sid)))
            self.assertFalse(post.call_args.args[1]['is_coordinator'])

            teams.update_team_state(
                ROOT,
                status='running',
                active_role_id='2-2',
                active_role_is_coordinator=True,
                active_worker_sid=ROOT,
                active_roles=[{'role_id': '2-2', 'worker_sid': ROOT}],
            )
            self.assertIsNone(self.apply(self.event('Stop', provider='antigravity', session_id=ROOT, is_coordinator=False)))
            self.assertFalse(post.call_args.args[1]['is_coordinator'])

    def test_tiered_dev_implementation_workers_are_never_coordinator(self):
        self._enable_tiered_team()
        for role_id, worker_sid in (('2-1', 'worker-2-1'), ('1-2', 'worker-1-2')):
            with self.subTest(role_id=role_id):
                teams.bind_worker_session(ROOT, role_id, worker_sid, 'codex')
                teams.update_team_state(
                    ROOT,
                    status='running',
                    active_role_id=role_id,
                    active_role_is_coordinator=False,
                    active_worker_sid=worker_sid,
                    active_roles=[{'role_id': role_id, 'worker_sid': worker_sid}],
                )
                with patch.object(hook_bridge.archive_bridge, '_post_json', return_value={'decision': 'block', 'reason': '未提交'}) as post:
                    self.assertIsNone(self.apply(self.event('Stop', session_id=worker_sid)))
                    payload = post.call_args.args[1]
                    self.assertEqual(payload['team_role_id'], role_id)
                    self.assertFalse(payload['is_coordinator'])

    def _assert_antigravity_cold_start_policy(self, launch_fields, *, expect_external=False):
        server = _MockLarkAIServer()
        self.addCleanup(server.close)
        self.register_extension('archive', server, events=['SessionStart', 'PreInvocation'])
        self.board.lock = threading.Lock()
        launch_id = 'dcbfd789-267e-425d-991a-5996de1c40bd'
        request_id = 'launch_' + launch_id.replace('-', '')
        launcher = antigravity_handler.antigravity_sidecar(self.board)
        launcher.register_launch_request(request_id, launch_id)
        launch = dict(session_id=None, transport='app_sidecar', created_at=time.time(),
                      cwd=str(self.data), launch_req_id=request_id, **launch_fields)
        self.board.antigravity_launches = {launch_id: launch}
        native_id = '44ecdbcf-75a1-4cc4-bd7b-76beefb9e085'
        handler = self.antigravity_hook_handler()
        marker = antigravity_handler.antigravity_sessions.BOARD_MARKER
        prompt = f'{marker}\n<session-board-request>{request_id}</session-board-request>\n部署验收'
        with patch.object(session_hosts, 'DATA_DIR', self.data), \
             patch.object(session_hosts, 'DB', self.data / 'session-hosts.sqlite3'), \
             patch.object(antigravity_handler.antigravity_sessions, 'GEMINI_HOME', self.data / 'gemini'), \
             patch.object(hook_bridge.archive_bridge, 'notify_worker_delegation') as notify, \
             patch.object(antigravity_handler, '_bind_antigravity_app_launch', return_value=None) as bind:
            for name, fields in (
                ('SessionStart', {'launchId': launch_id}),
                ('PreInvocation', {'lastUserInput': prompt}),
            ):
                with self.subTest(event=name):
                    launch.pop('delegation_notified', None)
                    self.assertIsNone(launch['session_id'])
                    handler.read_plugin_json.return_value = {
                        'hookEventName': name, 'cwd': str(self.data),
                        'conversationId': native_id, **({} if expect_external else fields),
                    }
                    antigravity_handler.AntigravityHandlers.handle_antigravity_hook(handler)
                    self.assertEqual(handler.send_json.call_args.args[0], 200, handler.send_json.call_args)
                    event = handler.antigravity_decide.call_args.args[0]
                    self.assertEqual(event.get('launch_id'), None if expect_external else launch_id)
                    if name == 'SessionStart':
                        bind.assert_not_called()
            notify.assert_not_called()
            if expect_external:
                bind.assert_not_called()
            else:
                bind.assert_called_once_with(self.board, launch_id, native_id, authoritative=True)
        self.assertEqual([req['body']['hook_event_name'] for req in server.requests],
                         ['SessionStart', 'PreInvocation'] if expect_external else [])

    def test_antigravity_single_deploy_cold_start_skips_external_policy(self):
        self._assert_antigravity_cold_start_policy({'worktree_deploy_source': 'integrator'})

    def test_antigravity_team_deploy_cold_start_skips_external_policy(self):
        from tatai.core import worktree_integrator
        from tatai.storage.stores import WorktreeStore

        store = self.board.worktree_store = WorktreeStore(self.data)
        worktree_integrator.ensure_repo_integrator(store, self.data, host='team')
        with store._write() as conn:
            row = worktree_integrator._read_integrator(store, conn, str(self.data.resolve()))
            worktree_integrator._save_batch(store, conn, row, {
                'batch_id': 'cold-start-batch', 'batch_seq': 1,
                'target_branch': 'main', 'target_commit': 'abc123',
                'state': 'started', 'run_session_id': ROOT, 'launch_id': None, 'run_session_ids': [ROOT],
                'started_at': time.time(), 'queued_at': time.time(),
                'batch_size': 1, 'post_deploy_commit': None, 'sources': [],
            }, new=True)

        self._assert_antigravity_cold_start_policy({
            'team_root_session_id': ROOT, 'team_role_id': '2-2', 'team_archive_mode': 'read_only',
        })

    def test_antigravity_manual_session_in_deploy_cwd_keeps_external_policy(self):
        self._assert_antigravity_cold_start_policy(
            {'worktree_deploy_source': 'integrator'}, expect_external=True,
        )

    def test_worktree_deploy_sessions_skip_external_hook_policies_while_keeping_local_guards(self):
        from tatai.core import worktree_integrator
        from tatai.storage.stores import WorktreeStore

        server = _MockLarkAIServer('test-token', lambda path, payload, headers: (200, {
            'decision': 'deny',
            'reason': '请先让用户完成问题档案绑定选择',
            'additionalContext': 'onboarding-popup',
        }))
        self.addCleanup(server.close)
        self.register_extension('ai-coding-doc', server)

        store = WorktreeStore(self.data)
        self.board.worktree_store = store
        repo = self.data / 'repo'
        repo.mkdir()
        integrator = worktree_integrator.ensure_repo_integrator(store, repo, host='team')
        deploy_team_root = 'deploy-team-root'
        deploy_worker_sid = 'deploy-worker-2-2'
        deploy_reviewer_sid = 'deploy-worker-review'
        launch_id = 'deploy-launch-1'
        with store._write() as conn:
            row = worktree_integrator._read_integrator(store, conn, str(repo.resolve()))
            batch = {
                'batch_id': 'batch-1', 'batch_seq': 1, 'target_branch': 'main', 'target_commit': 'abc123',
                'state': 'started', 'run_session_id': deploy_team_root, 'launch_id': launch_id,
                'run_session_ids': [deploy_team_root], 'batch_size': 1, 'job_ids': [],
                'sources': [], 'source_sessions': [], 'started_at': time.time(), 'completed_at': None,
                'queued_at': time.time(), 'message': '正在主仓执行部署与验收', 'post_deploy_commit': None,
            }
            worktree_integrator._save_batch(store, conn, row, batch, new=True)

        teams.enable_team_session(deploy_team_root, teams.tiered_dev_preset())
        teams.bind_worker_session(deploy_team_root, '2-2', deploy_worker_sid, 'antigravity')
        teams.bind_worker_session(deploy_team_root, '2-2#review', deploy_reviewer_sid, 'antigravity')
        teams.update_team_state(
            deploy_team_root,
            status='running',
            active_role_id='2-2',
            active_role_is_coordinator=True,
            active_worker_sid=deploy_worker_sid,
            active_roles=[
                {'role_id': '2-2', 'worker_sid': deploy_worker_sid},
                {'role_id': '2-2', 'worker_sid': deploy_reviewer_sid, 'action_mode': 'review',
                 'permission_mode': 'read_only'},
            ],
        )

        # Team deploy coordinator worker skips preflight & external hook policies completely.
        self.assertFalse(hook_bridge.needs_entry_policy_preflight(
            self.board, 'antigravity', deploy_worker_sid, root_session_id=deploy_team_root,
        ))
        self.assertEqual(self.request('PreInvocation', provider='antigravity', session_id=deploy_worker_sid), {})
        self.assertEqual(
            self.request('PreToolUse', provider='antigravity', session_id=deploy_worker_sid,
                         tool_name='run_command', tool_input={'CommandLine': 'make macos-install'}),
            {},
        )
        self.assertEqual(self.request('Stop', provider='antigravity', session_id=deploy_worker_sid), {})
        self.assertEqual(server.requests, [])

        # Read-only role inside a deploy team still keeps Tower's local write guard without external calls.
        local_guard = self.request(
            'PreToolUse', provider='antigravity', session_id=deploy_reviewer_sid,
            tool_name='edit_file', tool_input={'Path': str(repo / 'README.md')},
        )
        self.assertEqual(local_guard.get('block'), hook_bridge._WORKER_FILE_REASON)
        self.assertEqual(server.requests, [])

        # Pending Antigravity deploy launch before bind_launch is also exempted.
        pending_sid = 'deploy-pending-native-sid'
        self.board.antigravity_launches = {
            'pending-launch': {
                'worktree_deploy_source': integrator['session_id'],
                'session_id': pending_sid,
            },
        }
        self.assertFalse(hook_bridge.needs_entry_policy_preflight(self.board, 'antigravity', pending_sid))
        self.assertEqual(self.request('PreInvocation', provider='antigravity', session_id=pending_sid), {})
        self.assertEqual(server.requests, [])

        # Normal non-deploy sessions still evaluate external extensions as before.
        normal = self.request('PreToolUse', provider='antigravity', session_id='normal-user-session',
                              tool_name='run_command', tool_input={'CommandLine': 'ls'})
        self.assertIn('请先让用户完成问题档案绑定选择', normal.get('block') or '')
        self.assertEqual(len(server.requests), 1)


class AntigravityDeployLaunchTests(GitWorktreeFixture):
    def setUp(self):
        super().setUp()
        self.data.mkdir()
        patches = ExitStack()
        self.addCleanup(patches.close)
        for name, value in {
            'DATA_DIR': self.data,
            'UPLOADS_DIR': self.data / 'uploads',
            'DRAFTS_DIR': self.data / 'drafts',
            'CREATED_THREADS_FILE': self.data / 'created-threads.json',
        }.items():
            patches.enter_context(patch.object(paths, name, value))
        patches.enter_context(patch.object(session_hosts, 'DATA_DIR', self.data))
        patches.enter_context(patch.object(session_hosts, 'DB', self.data / 'session-hosts.sqlite3'))
        patches.enter_context(patch.object(antigravity_handler.folder_picker, 'HOME', self.root))
        patches.enter_context(patch.object(antigravity_handler.antigravity_sessions,
                                           'GEMINI_HOME', self.data / 'gemini'))
        patches.enter_context(patch.dict(os.environ, {
            'LARKAI_HOOK_BRIDGE_DISABLED': '0',
            'LARKAI_BRIDGE_DISABLED': '0',
            'TOWER_HOOK_EXTENSIONS_DIR': str(self.data / 'extensions'),
        }))
        self.board = Board(('127.0.0.1', 0), Handler)
        self.addCleanup(self.board.server_close)
        self.handler = worktree_handlers._session_launcher(self.board)
        self.handler.read_plugin_json = Mock()
        self.handler.send_json = Mock()

    def _deployment(self, host):
        row = worktree_integrator.ensure_repo_integrator(self.store, self.repo, host=host)
        source = str(uuid.uuid4())
        if host == 'team':
            teams.enable_team_session(source, teams.tiered_dev_preset())
        commit = self.git(self.repo, 'rev-parse', 'HEAD').stdout.strip()
        batch = {
            'batch_id': str(uuid.uuid4()), 'batch_seq': 1, 'state': 'queued',
            'target_branch': 'main', 'target_commit': commit, 'repo_root': str(self.repo),
            'run_session_id': None, 'run_session_ids': [], 'launch_id': str(uuid.uuid4()),
            'batch_size': 1, 'post_deploy_commit': None, 'job_ids': [], 'source_sessions': [],
            'started_at': None, 'queued_at': time.time(), 'host': host,
            'sources': [{
                'session_id': source, 'host': host, 'title': '发布工单',
                'branch_name': 'tower/source', 'target_branch': 'main', 'merged_commit': commit,
                'request': {'deploy_summary': '部署主干'}, 'job_id': None, 'record_id': None,
            }],
        }
        request = worktree_integrator._batch_request(row, batch, None)
        self.assertEqual(request['host'], host)
        lease = self.store.acquire_repo_lease(self.repo, holder_kind='deploy', holder_id=batch['batch_id'])
        batch['lease_acquired_at'] = lease['acquired_at']
        with self.store._write() as conn:
            worktree_integrator._save_batch(self.store, conn, row, batch, new=True)
        return worktree_handlers.WorktreeLaunch(
            self.board, request, deployment=(row['session_id'], batch['launch_id'], batch),
        )

    def _hook(self, native_id, name, **fields):
        self.handler.read_plugin_json.return_value = {
            'hookEventName': name, 'conversationId': native_id, 'cwd': str(self.repo), **fields,
        }
        self.handler.send_json.reset_mock()
        self.handler.handle_antigravity_hook()
        self.handler.send_json.assert_called_once()
        code, body = self.handler.send_json.call_args.args
        self.assertEqual(code, 200, body)
        return body

    def _exercise_launch(self, launch_job, *, team=False):
        def archive_policy(path, payload, headers):
            name = payload['hook_event_name']
            if name == 'PreInvocation':
                return 200, {'additionalContext': '问题档案绑定弹窗'}
            if name == 'PreToolUse':
                return 200, {'decision': 'deny', 'reason': '等待问题档案绑定'}
            return 200, {}

        server = _MockLarkAIServer('archive-test-token', archive_policy)
        self.addCleanup(server.close)
        token = self.data / 'extension.token'
        token.write_text(server.expected_token, encoding='utf-8')
        _write_extension(self.data / 'extensions', 'archive', server.url, token,
                         events=['SessionStart', 'PreInvocation', 'PreToolUse', 'Stop'])
        native = str(uuid.uuid4())
        manual_native = str(uuid.uuid4())
        checked = []

        def start(job, **kwargs):
            self.assertEqual(job['cwd'], str(self.repo))
            entry = antigravity_handler.antigravity_launches(self.board)[job['launch_id']]
            self.assertIsNone(entry['session_id'])
            self.assertRegex(job['launch_req_id'], r'^launch_[0-9a-f]{32}$')
            self.assertIn(f"<session-board-request>{job['launch_req_id']}</session-board-request>", job['prompt'])
            policy = teams.extract_team_archive_policy(job['prompt'])
            self.assertEqual(policy['archive_mode'], 'skip_context')
            self.assertIs(policy['user_input'], False)

            tool = {'name': 'run_command', 'args': {'command': 'pwd'}}
            manual = self._hook(manual_native, 'PreInvocation', lastUserInput='普通会话')
            self.assertIn('问题档案绑定弹窗', json.dumps(manual['output'], ensure_ascii=False))
            manual = self._hook(manual_native, 'PreToolUse', toolCall=tool)
            self.assertIn('等待问题档案绑定', json.dumps(manual['output'], ensure_ascii=False))
            self.assertIsNone(entry['session_id'])

            self._hook(native, 'SessionStart')
            self.assertIsNone(entry['session_id'])
            self.assertEqual([req['body']['hook_event_name'] for req in server.requests],
                             ['PreInvocation', 'PreToolUse', 'SessionStart'])
            calls = len(server.requests)
            invoked = self._hook(native, 'PreInvocation', lastUserInput=job['prompt'])
            self.assertEqual(entry['session_id'], invoked['session_id'])
            self.assertTrue(entry['bound_authoritative'])
            self.assertEqual(self.board.sessions[entry['session_id']]['launch_id'], job['launch_id'])
            tool_result = self._hook(native, 'PreToolUse', toolCall=tool)
            with patch.object(antigravity_handler, 'wake_worktree_waiters') as wake_waiters:
                stopped = self._hook(native, 'Stop')
                wake_waiters.assert_called_once_with(self.board)
            for outcome in (invoked, tool_result, stopped):
                self.assertIsNone(outcome['wait'])
                self.assertNotEqual(outcome['output'].get('decision'), 'deny')
                self.assertNotIn('问题档案绑定', json.dumps(outcome['output'], ensure_ascii=False))
            self.assertEqual(len(server.requests), calls)
            checked.append(entry['session_id'])
            return {'ok': True, 'conversation_id': native}

        transport = team_orchestrator if team else antigravity_handler
        with patch.object(transport, 'run_direct_agentapi_job', side_effect=start) as direct, \
             patch.object(hook_bridge.archive_bridge, 'notify_worker_delegation') as notify:
            result = launch_job()
            self.assertEqual(direct.call_count, 1, result)
            notify.assert_not_called()
        self.assertEqual(len(checked), 1)
        return result, checked[0]

    def test_single_host_desktop_deploy_cold_start_through_launch(self):
        launch = self._deployment('antigravity')
        with patch.object(antigravity_handler, 'get_antigravity_transport_mode', return_value='app'), \
             patch.object(antigravity_handler, 'direct_bridge_available', return_value=True), \
             patch.object(antigravity_handler, 'resolve_project_id_for_cwd', return_value='test-project'):
            (code, reply), worker_sid = self._exercise_launch(lambda: launch.run(self.handler))
        self.assertEqual(code, 201, reply)
        self.assertEqual(reply['threadId'], worker_sid)

    def test_team_desktop_deploy_cold_start_through_launch(self):
        launch = self._deployment('team')
        workers = []

        def start_worker(board, root_sid, *, prompt, image_paths, **_):
            config = teams.get_team_session(root_sid)['config']
            role = next(role for role in teams.active_roles(config) if role['host'] == 'antigravity')
            full_prompt, _ = teams.build_worker_prompt_with_delta(
                root_sid, config, role, prompt, harness='app', user_input=False,
            )
            workers.append(team_orchestrator._launch_or_resume_antigravity_worker(
                board, root_sid, role, str(self.repo), full_prompt, prompt, image_paths, None,
                harness_override='app', archive_mode=teams.resolve_role_archive_mode(config, role),
            ))

        # Start the first worker synchronously so the simulated host's hook sequence
        # runs before the launch reply, without running the rest of the team scheduler.
        with patch.object(team_orchestrator, 'start_team_turn', side_effect=start_worker), \
             patch.object(team_orchestrator, 'check_native_harness_ready', return_value=(True, '', {'direct': True})), \
             patch.object(team_orchestrator, 'resolve_project_id_for_cwd', return_value='test-project'), \
             patch.object(team_orchestrator, 'schedule_hide_background_conversation'), \
             patch('tatai.hosts.antigravity.app.schedule_hide_background_conversation'), \
             patch('tatai.web.handlers.teams.claude_launch.is_trusted', return_value=True):
            (code, reply), worker_sid = self._exercise_launch(lambda: launch.run(self.handler), team=True)
        self.assertEqual(code, 201, reply)
        self.assertEqual(workers, [(worker_sid, 0, 'app')])
        self.assertEqual(teams.root_for_worker_session(worker_sid), reply['threadId'])
