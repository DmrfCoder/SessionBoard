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
        results=[subprocess.TimeoutExpired('hook',8),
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


class CodexHookPostTests(unittest.TestCase):
    def test_main_uses_event_post_timeout(self):
        cases = (('UserPromptSubmit', 6.5), ('PreInvocation', 6.5), ('SessionStart', 3), ('Stop', 3))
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


if __name__=='__main__':unittest.main()
