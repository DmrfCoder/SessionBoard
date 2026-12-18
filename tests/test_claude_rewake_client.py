"""Official async hook protocol, exercised without a host executable."""
import importlib.util
import io
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import claude_hook as runtime
import service_control

CLIENT_PATH = ROOT / 'plugins/session-board-claude/scripts/claude_hook_client.py'
spec = importlib.util.spec_from_file_location('rewake_hook_client', CLIENT_PATH)
client = importlib.util.module_from_spec(spec)
spec.loader.exec_module(client)
MARKER = '【看板追问】'
REASON = MARKER + '\n继续核对'


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.data = Path(temporary.name)
        (self.data / 'token').write_text('board-token')
        # The hook reads host variables (an SDK entrypoint, a board CLI runner); a
        # test run inside such a host must not inherit them. Tests set their own.
        environment = patch.dict(os.environ)
        environment.start()
        self.addCleanup(environment.stop)
        for name in ('CLAUDE_CODE_ENTRYPOINT', 'SESSION_BOARD_CLI_RUNNER', 'SESSION_BOARD_ROOT_SESSION',
                     'SESSION_BOARD_CLI_PROVIDER', 'TATAI_CLI_PROVIDER', 'TOWER_CLI_PROVIDER',
                     'TATAI_CLI_RUNNER', 'TOWER_CLI_RUNNER', 'TATAI_ROOT_SESSION', 'TOWER_ROOT_SESSION',
                     'CODEX_THREAD_ID', 'BOARD_DATA_DIR', 'BOARD_PORT'):
            os.environ.pop(name, None)

    def run_hook(self, response=None, *, event='Stop', rewake=True, extra=None, parent=None, post=None):
        payload = {'hook_event_name': event, 'session_id': '12345678-0000-4000-8000-000000000001'}
        payload.update(extra or {})
        stdin = io.TextIOWrapper(io.BytesIO(json.dumps(payload).encode()))
        stdout, stderr = io.StringIO(), io.StringIO()
        calls = []

        def fake_post(path, value, token, timeout=5):
            calls.append((path, value, token))
            if post:
                return post(path, value, token)
            if isinstance(response, Exception):
                raise response
            return response

        with patch.object(runtime, 'DATA_DIR', self.data), \
                patch.object(service_control, 'ensure_server', return_value=True), \
                patch.object(runtime, 'post', side_effect=fake_post), \
                patch.object(runtime.os, 'getppid', side_effect=parent or [77] * 10), \
                patch.object(sys, 'argv', ['hook'] + (['--rewake'] if rewake else [])), \
                patch.object(sys, 'stdin', stdin), patch.object(sys, 'stdout', stdout), \
                patch.object(sys, 'stderr', stderr):
            code = runtime.main()
        return code, stdout.getvalue(), stderr.getvalue(), calls

    def test_root_stop_and_session_start_emit_only_board_reason_with_exit_two(self):
        for event in ('Stop', 'SessionStart'):
            with self.subTest(event=event):
                code, stdout, stderr, calls = self.run_hook(
                    {'output': {'decision': 'block', 'reason': REASON}}, event=event)
                self.assertEqual((code, stdout, stderr), (2, '', REASON))
                self.assertEqual(calls, [('/internal/claude-hooks', {
                    'hook_event_name': event, 'session_id': '12345678-0000-4000-8000-000000000001',
                    'board_async_rewake': True}, 'board-token')])

    def test_rewake_rejects_non_board_decisions_without_any_host_output(self):
        outputs = [None, {}, {'decision': 'allow', 'reason': REASON},
                   {'decision': 'block', 'reason': 'diagnostic'},
                   {'decision': 'block', 'reason': 2},
                   {'decision': 'block', 'reason': REASON, 'other': True}]
        for output in outputs:
            with self.subTest(output=output):
                self.assertEqual(self.run_hook({'output': output})[:3], (0, '', ''))
        for response in (RuntimeError('offline'), [], {'wait': 'bad'}):
            with self.subTest(response=response):
                self.assertEqual(self.run_hook(response)[:3], (0, '', ''))

    def test_rewake_is_ignored_for_subagents_and_other_events(self):
        for event, extra in [('Stop', {'agent_id': 'a1'}), ('SessionStart', {'agent_id': 'a1'}),
                             ('SubagentStop', {}), ('PermissionRequest', {}), ('UserPromptSubmit', {})]:
            with self.subTest(event=event, extra=extra):
                code, stdout, stderr, calls = self.run_hook(
                    {'output': {'decision': 'block', 'reason': REASON}}, event=event, extra=extra)
                self.assertEqual((code, stdout, stderr, calls), (0, '', '', []))

    def test_legacy_output_keeps_json_stdout_and_exit_zero(self):
        code, stdout, stderr, calls = self.run_hook(
            {'output': {'decision': 'block', 'reason': REASON}}, rewake=False)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(stdout), {'decision': 'block', 'reason': REASON})
        self.assertEqual(stderr, '')
        self.assertNotIn('board_async_rewake', calls[0][1])

    def test_rewake_wait_ticket_delivers_reason_without_stdout(self):
        def post(path, value, token):
            if path == '/internal/claude-hooks':
                return {'wait': {'ticket': 'ticket-1', 'kind': 'rewake'}}
            self.assertEqual((path, {k: v for k, v in value.items() if k != 'rearm'}, token),
                             ('/internal/claude-hooks/wait', {'ticket': 'ticket-1'}, 'board-token'))
            return {'done': True, 'output': {'decision': 'block', 'reason': REASON}}

        self.assertEqual(self.run_hook(post=post)[:3], (2, '', REASON))

    def test_rewake_switches_to_a_renewed_ticket_after_a_board_restart(self):
        seen = []

        def post(path, value, token):
            if path == '/internal/claude-hooks':
                return {'wait': {'ticket': 'aaaaaaaa.old', 'kind': 'rewake'}}
            seen.append(value)
            if value['ticket'] == 'aaaaaaaa.old':
                return {'done': False, 'ticket': 'bbbbbbbb.new'}
            return {'done': True, 'output': {'decision': 'block', 'reason': REASON}}

        with patch.object(runtime.time, 'sleep'):
            self.assertEqual(self.run_hook(post=post)[:3], (2, '', REASON))
        self.assertEqual([v['ticket'] for v in seen], ['aaaaaaaa.old', 'bbbbbbbb.new'])
        self.assertEqual(seen[0]['rearm'], '12345678-0000-4000-8000-000000000001')

    def test_one_shot_cli_and_sdk_runs_never_arm_a_listener(self):
        for entry in ('sdk-cli', 'sdk-ts', 'sdk-py'):
            with self.subTest(entry=entry), patch.dict(runtime.os.environ, {'CLAUDE_CODE_ENTRYPOINT': entry}):
                code, stdout, stderr, calls = self.run_hook({'wait': {'ticket': 'ticket-1', 'kind': 'rewake'}})
                self.assertEqual((code, stdout, stderr, calls), (0, '', '', []))
        for entry in ('cli', 'claude-desktop', 'claude-vscode'):
            with self.subTest(entry=entry), patch.dict(runtime.os.environ, {'CLAUDE_CODE_ENTRYPOINT': entry}):
                code, stdout, stderr, calls = self.run_hook({'output': {'decision': 'block', 'reason': REASON}})
                self.assertEqual((code, stderr, len(calls)), (2, REASON, 1))
        with patch.dict(runtime.os.environ, {'CLAUDE_CODE_ENTRYPOINT': 'sdk-cli'}):
            code, stdout, stderr, calls = self.run_hook({'output': None}, rewake=False)
        self.assertEqual(len(calls), 1, 'ordinary observation hooks still report one-shot runs')

    def test_rewake_does_not_poll_another_kind_of_ticket(self):
        code, stdout, stderr, calls = self.run_hook({'wait': {'ticket': 'foreign', 'kind': 'approval'}})
        self.assertEqual((code, stdout, stderr, len(calls)), (0, '', '', 1))

    def test_dead_parent_cannot_claim_a_wait_ticket_or_emit_output(self):
        code, stdout, stderr, calls = self.run_hook(
            {'wait': {'ticket': 'ticket-1', 'kind': 'rewake'}}, parent=[77, 78])
        self.assertEqual((code, stdout, stderr, len(calls)), (0, '', '', 1))
        self.assertEqual(self.run_hook({'output': {'decision': 'block', 'reason': REASON}}, parent=[77, 78])[:3],
                         (0, '', ''))

    def test_rewake_wait_survives_one_hour_but_expires_after_one_day(self):
        for finish, want in [(3700, {'decision': 'block', 'reason': REASON}), (86401, None)]:
            with self.subTest(finish=finish):
                clock = [0]
                calls = []

                def post(path, value, token):
                    calls.append(value)
                    if len(calls) == 1:
                        clock[0] = finish
                        return {'done': False}
                    return {'done': True, 'output': {'decision': 'block', 'reason': REASON}}

                with patch.object(runtime.time, 'monotonic', side_effect=lambda: clock[0]), \
                        patch.object(runtime.time, 'sleep', side_effect=lambda _: None), \
                        patch.object(runtime.os, 'getppid', return_value=77), \
                        patch.object(runtime, 'post', side_effect=post):
                    self.assertEqual(runtime.wait_for('ticket-1', 'token', 77, mode='rewake'), want)


class WrapperTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.data = Path(temporary.name)
        self.release = self.data / 'runtime/releases/test'
        (self.release / 'scripts').mkdir(parents=True)
        (self.data / 'runtime-location.json').write_text(json.dumps({'root': str(self.release)}))

    def command(self, rewake=True):
        source = ('import importlib.util, pathlib, sys; '
                  f'spec=importlib.util.spec_from_file_location("client", {str(CLIENT_PATH)!r}); '
                  'mod=importlib.util.module_from_spec(spec); spec.loader.exec_module(mod); '
                  f'mod.DATA=pathlib.Path({str(self.data)!r}); sys.exit(mod.main())')
        return [sys.executable, '-B', '-c', source] + (['--rewake'] if rewake else [])

    def run_client(self, source, *, rewake=True):
        (self.release / 'scripts/claude_hook.py').write_text(source)
        return subprocess.run(self.command(rewake), input=b'{"hook_event_name":"Stop"}', capture_output=True, timeout=5)

    def test_wrapper_forwards_only_authorized_exit_two_and_passes_the_mode(self):
        result = self.run_client('import sys\nassert sys.argv[1:] == ["--rewake"]\nsys.stderr.write(' + repr(REASON) + ')\nsys.exit(2)\n')
        self.assertEqual((result.returncode, result.stdout, result.stderr.decode()), (2, b'', REASON))

    def test_wrapper_never_promotes_diagnostics_or_wrong_mode_to_exit_two(self):
        cases = [('import sys\nsys.stderr.write("failure")\nsys.exit(2)\n', True),
                 ('import sys\nsys.stderr.write(' + repr(REASON) + ')\nsys.exit(2)\n', False),
                 ('import sys\nprint("{}"); sys.stderr.write(' + repr(REASON) + ')\nsys.exit(2)\n', True),
                 ('import sys\nprint("{}"); sys.stderr.write("warning")\n', True)]
        for source, rewake in cases:
            with self.subTest(rewake=rewake, source=source):
                result = self.run_client(source, rewake=rewake)
                self.assertEqual((result.returncode, result.stdout), (0, b''))
                if rewake:
                    self.assertEqual(result.stderr, b'')

    def test_wrapper_errors_are_silent_and_fail_open_in_rewake_mode(self):
        (self.data / 'runtime-location.json').write_text('invalid json')
        result = subprocess.run(self.command(), input=b'{}', capture_output=True, timeout=5)
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, b'', b''))

    def test_wrapper_preserves_legacy_json_output(self):
        result = self.run_client('print(\'{"hookSpecificOutput":{"permissionDecision":"allow"}}\')\n', rewake=False)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(json.loads(result.stdout), {'hookSpecificOutput': {'permissionDecision': 'allow'}})

    def test_rewake_budget_does_not_shorten_normal_hook_budgets(self):
        self.assertEqual(client.budget(b'{"hook_event_name":"Stop"}', rewake=True), 86405)
        self.assertEqual(client.budget(b'{"hook_event_name":"SessionStart"}', rewake=True), 86405)
        self.assertEqual(client.budget(b'{"hook_event_name":"PreToolUse","tool_name":"AskUserQuestion"}'), 3720)
        self.assertEqual(client.SHORT_TIMEOUT, 10)
        self.assertEqual(client.budget(b'{"hook_event_name":"Stop"}'), client.SHORT_TIMEOUT)
        self.assertEqual(client.budget(b'{"hook_event_name":"PermissionRequest"}'), client.SHORT_TIMEOUT)
        self.assertEqual(client.budget(b'{"hook_event_name":"SessionStart"}'), client.SHORT_TIMEOUT)

    def test_wrapper_termination_kills_runtime_before_it_can_claim(self):
        ready, claimed = self.data / 'ready', self.data / 'claimed'
        (self.release / 'scripts/claude_hook.py').write_text(
            'from pathlib import Path\nimport time\n' +
            f'Path({str(ready)!r}).write_text("ready")\ntime.sleep(1.3)\n' +
            f'Path({str(claimed)!r}).write_text("claimed")\n')
        process = subprocess.Popen(self.command(), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.addCleanup(lambda: process.poll() is None and process.kill())
        process.stdin.write(b'{"hook_event_name":"Stop"}')
        process.stdin.close()
        deadline = time.monotonic() + 3
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertTrue(ready.exists())
        process.send_signal(signal.SIGTERM)
        process.wait(timeout=3)
        time.sleep(1.4)
        self.assertEqual(process.returncode, 0)
        self.assertFalse(claimed.exists())
        process.stdout.close()
        process.stderr.close()

    def test_wrapper_parent_exit_kills_runtime_before_it_can_claim(self):
        ready, claimed = self.data / 'ready', self.data / 'claimed'
        (self.release / 'scripts/claude_hook.py').write_text(
            'from pathlib import Path\nimport time\n' +
            f'Path({str(ready)!r}).write_text("ready")\ntime.sleep(1.3)\n' +
            f'Path({str(claimed)!r}).write_text("claimed")\n')
        source = ('import pathlib, subprocess, sys, time\n'
                  f'p = subprocess.Popen({self.command()!r}, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n'
                  'p.stdin.write(b\'{"hook_event_name":"Stop"}\'); p.stdin.close()\n'
                  'deadline = time.monotonic() + 3\n'
                  f'while not pathlib.Path({str(ready)!r}).exists() and time.monotonic() < deadline: time.sleep(0.02)\n')
        result = subprocess.run([sys.executable, '-B', '-c', source], capture_output=True, timeout=5)
        self.assertEqual(result.returncode, 0)
        self.assertTrue(ready.exists())
        time.sleep(1.5)
        self.assertFalse(claimed.exists())


if __name__ == '__main__':
    unittest.main()
