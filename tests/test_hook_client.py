"""The standalone plugin must not make another project depend on its availability."""
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from scripts import hook as codex_hook

PATH=Path(__file__).resolve().parents[1]/'plugins/session-board/scripts/hook_client.py'
spec=importlib.util.spec_from_file_location('session_board_hook_client',PATH)
client=importlib.util.module_from_spec(spec);spec.loader.exec_module(client)


class Stream:
    def __init__(self,content=b''):self.buffer=io.BytesIO(content)
    def write(self,text):return self.buffer.write(text.encode())
    def flush(self):pass


class HookClientTest(unittest.TestCase):
    def setUp(self):
        temporary=tempfile.TemporaryDirectory();self.addCleanup(temporary.cleanup)
        self.data=Path(temporary.name)
        self.root=self.data/'runtime/releases/reviewed-release'
        self.root.mkdir(parents=True)
        self.stdin,self.stdout,self.stderr=Stream(b'{"hook_event_name":"PreToolUse"}'),Stream(),Stream()
        for item in [patch.object(client,'DATA',self.data),patch.object(client.sys,'stdin',self.stdin),
                     patch.object(client.sys,'stdout',self.stdout),patch.object(client.sys,'stderr',self.stderr)]:
            item.start();self.addCleanup(item.stop)

    def locate(self):
        (self.data/'runtime-location.json').write_text(json.dumps({'root':str(self.root)}))

    def test_missing_or_invalid_locator_only_reports_this_board_unavailable(self):
        with patch.object(client.subprocess,'run') as run:
            self.assertEqual(client.main(),0)
            (self.data/'runtime-location.json').write_text('not-json')
            self.assertEqual(client.main(),0)
            (self.data/'runtime-location.json').write_text(json.dumps({'root':'/another/project'}))
            self.assertEqual(client.main(),0)
        run.assert_not_called()
        self.assertEqual(self.stdout.buffer.getvalue(),b'')
        self.assertIn(b'SessionBoard observation unavailable',self.stderr.buffer.getvalue())

    def test_child_timeout_failure_or_invalid_output_is_fail_open(self):
        self.locate()
        results=[subprocess.TimeoutExpired('hook',client.SHORT_TIMEOUT),
                 SimpleNamespace(returncode=1,stdout=b'{"decision":"block"}',stderr=b'child diagnostic\n'),
                 SimpleNamespace(returncode=0,stdout=b'not-json',stderr=b'')]
        for result in results:
            with self.subTest(result=type(result).__name__):
                if isinstance(result,Exception):mock=patch.object(client.subprocess,'run',side_effect=result)
                else:mock=patch.object(client.subprocess,'run',return_value=result)
                with mock:self.assertEqual(client.main(),0)
        self.assertEqual(self.stdout.buffer.getvalue(),b'')
        self.assertIn(b'SessionBoard observation unavailable',self.stderr.buffer.getvalue())

    def test_valid_own_guard_is_forwarded_exactly_with_isolated_state(self):
        self.locate()
        guard=json.dumps({'hookSpecificOutput':{'hookEventName':'PreToolUse','permissionDecision':'deny',
            'permissionDecisionReason':'Only this board preview is waiting for confirmation'}}).encode()+b'\n'
        result=SimpleNamespace(returncode=0,stdout=guard,stderr=b'')
        with patch.dict(os.environ,{'PLUGIN_DATA':'/another/project','CONTEXT_DATA_DIR':'/another/project'}),\
             patch.object(client.subprocess,'run',return_value=result) as run:
            self.assertEqual(client.main(),0)
        self.assertEqual(self.stdout.buffer.getvalue(),guard)
        args,kwargs=run.call_args
        self.assertEqual(args[0][-1],str((self.root/'scripts/hook.py').resolve()))
        self.assertEqual(kwargs['env']['BOARD_DATA_DIR'],str(self.data))
        self.assertEqual(kwargs['env']['PLUGIN_DATA'],str(self.data))
        self.assertNotIn('CONTEXT_DATA_DIR',kwargs['env'])
        self.assertEqual(kwargs['timeout'], client.SHORT_TIMEOUT)


class CodexHookPostTests(unittest.TestCase):
    def test_main_uses_event_post_timeout(self):
        cases = (('UserPromptSubmit', 8.0), ('PreInvocation', 8.0), ('SessionStart', 4.0), ('PreToolUse', 5.0), ('Stop', 5.0), ('Interrupt', 4.0))
        service = SimpleNamespace(ensure_server=lambda **kwargs: True)
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(codex_hook, 'DATA_DIR', Path(directory)), \
                patch.dict(os.environ, {'TOWER_IGNORE_SESSION': '0', 'SESSION_BOARD_IGNORE': '0'}), \
                patch.dict(sys.modules, {'service_control': service}):
            (Path(directory) / 'token').write_text('test-token')
            for event, timeout in cases:
                payload = {'hook_event_name': event}
                with self.subTest(event=event), \
                        patch.object(sys, 'stdin', io.StringIO(json.dumps(payload))), \
                        patch.object(codex_hook.request, 'urlopen', return_value=io.BytesIO(b'{}')) as urlopen:
                    codex_hook.main()
                    urlopen.assert_called_once()
                    request = urlopen.call_args.args[0]
                    self.assertEqual(request.get_method(), 'POST')
                    self.assertTrue(request.full_url.endswith('/internal/board-hooks'))
                    self.assertEqual(urlopen.call_args.kwargs['timeout'], timeout)


class HookBudgetInvariantTests(unittest.TestCase):
    def load_client(self, relative):
        path = PATH.parents[3] / relative
        spec = importlib.util.spec_from_file_location('budget_' + path.stem, path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_host_entry_and_blocking_budgets_are_strictly_nested(self):
        from scripts import antigravity_hook, claude_hook, trae_hook
        from tatai.core import hook_bridge
        root = PATH.parents[3]
        hosts = (
            ('Codex', client, codex_hook, 'plugins/session-board/hooks/hooks.json', 'hooks'),
            ('Claude', self.load_client('plugins/session-board-claude/scripts/claude_hook_client.py'),
             claude_hook, 'plugins/session-board-claude/hooks/hooks.json', 'hooks'),
            ('Antigravity', self.load_client('plugins/session-board-antigravity/scripts/antigravity_hook_client.py'),
             antigravity_hook, 'plugins/session-board-antigravity/hooks.json', 'session-board'),
        )
        for host, wrapper, script, config, key in hosts:
            with self.subTest(host=host):
                self.assertEqual(wrapper.SHORT_TIMEOUT, 10)
                self.assertEqual(script.ENTRY_POST_TIMEOUT, 8.0)
                self.assertEqual(script.BLOCKING_POST_TIMEOUT, 5.0)
                self.assertGreater(wrapper.SHORT_TIMEOUT, script.ENTRY_POST_TIMEOUT)
                self.assertGreater(script.ENTRY_POST_TIMEOUT, hook_bridge.INITIAL_ENTRY_TIMEOUT)
                self.assertGreater(script.BLOCKING_POST_TIMEOUT,
                                   getattr(hook_bridge, 'JIT_ENTRY_TIMEOUT', 1.0) + hook_bridge.BLOCKING_TIMEOUT)
                events = json.loads((root / config).read_text())[key]
                self.assertTrue(events)
                for event, entries in events.items():
                    for entry in entries:
                        for handler in entry.get('hooks', [entry]):
                            expected = 3780 if host != 'Codex' and event == 'PreToolUse' else 12
                            self.assertEqual(handler['timeout'], expected, (host, event))
                            self.assertGreater(handler['timeout'], wrapper.SHORT_TIMEOUT)
                            self.assertEqual(handler['type'], 'command')
                            self.assertTrue(handler['command'].startswith('/bin/sh '))
                if host != 'Claude':
                    self.assertEqual(script.DEFAULT_POST_TIMEOUT, 4.0)
                if host == 'Antigravity':
                    for name in ('ENTRY_POST_TIMEOUT', 'BLOCKING_POST_TIMEOUT', 'DEFAULT_POST_TIMEOUT'):
                        self.assertEqual(getattr(wrapper, name), getattr(script, name))
        self.assertEqual(trae_hook.ENTRY_POST_TIMEOUT, 8.0)
        self.assertGreater(trae_hook.ENTRY_POST_TIMEOUT, hook_bridge.INITIAL_ENTRY_TIMEOUT)

    def test_claude_post_uses_event_entry_and_blocking_budgets(self):
        from scripts import claude_hook
        service = SimpleNamespace(ensure_server=lambda **kwargs: True)
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(claude_hook, 'DATA_DIR', Path(directory)), \
                patch.dict(os.environ, {}, clear=True), \
                patch.dict(sys.modules, {'service_control': service}), \
                patch.object(sys, 'argv', ['claude_hook.py']):
            (Path(directory) / 'token').write_text('test-token')
            for event, timeout in (('UserPromptSubmit', 8.0), ('PreInvocation', 8.0),
                                   ('SessionStart', 5.0), ('PreToolUse', 5.0), ('Stop', 5.0)):
                with self.subTest(event=event), \
                        patch.object(sys, 'stdin', Stream(json.dumps({'hook_event_name': event}).encode())), \
                        patch.object(claude_hook, 'post', return_value={}) as post:
                    self.assertEqual(claude_hook.main(), 0)
                    self.assertEqual(post.call_args.kwargs['timeout'], timeout)

    def test_trae_http_connection_uses_explicit_entry_budget(self):
        from scripts import trae_hook
        response = SimpleNamespace(status=200, read=lambda _limit: b'{}')
        connection = SimpleNamespace(request=lambda *args, **kwargs: None,
                                     getresponse=lambda: response, close=lambda: None)
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(trae_hook, 'DATA_DIR', Path(directory)), \
                patch.object(sys, 'argv', ['trae_hook.py']), \
                patch.object(sys, 'stdin', Stream(b'{}')), \
                patch.object(trae_hook.http.client, 'HTTPConnection', return_value=connection) as connect:
            (Path(directory) / 'token').write_text('test-token')
            trae_hook.main()
        self.assertEqual(connect.call_args.kwargs['timeout'], trae_hook.ENTRY_POST_TIMEOUT)


if __name__=='__main__':unittest.main()
