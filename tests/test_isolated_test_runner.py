"""The unified test entry isolates every suite and refuses to touch the real system.

Deliberate violations happen only in child processes configured with their own
guard log and a stand-in "real HOME", so they never reach the run's own log.
"""
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tests' / 'harness'))
import isolate

guard = isolate.load_guard()

# Runs under the guard; "blocked" means the guard refused, "os-denied" that the OS did.
PROBE = r'''
import json, os, signal, socket, subprocess, sys
from pathlib import Path
from sitecustomize import GuardBlocked
results = {}
def attempt(name, action):
    try:
        action()
        results[name] = 'allowed'
    except GuardBlocked:
        results[name] = 'blocked'
    except PermissionError:
        results[name] = 'os-denied'
    except Exception as exc:
        results[name] = type(exc).__name__
real = Path(os.environ['TATAI_TEST_REAL_HOME'])
fake_cli, system_command = sys.argv[1], sys.argv[2]
attempt('system_command_by_path', lambda: subprocess.run([system_command, '-V'], capture_output=True))
attempt('fake_cli_in_temp', lambda: subprocess.run([fake_cli], check=True, capture_output=True))
attempt('write_real_home', lambda: (real / 'created.txt').write_text('x'))
attempt('read_real_home', lambda: (real / 'existing.txt').read_text())
attempt('list_real_home', lambda: os.listdir(real))
attempt('mkdir_real_home', lambda: (real / 'made').mkdir())
attempt('external_network', lambda: socket.create_connection(('192.0.2.1', 9), timeout=0.2))
attempt('name_lookup', lambda: socket.getaddrinfo('example.invalid', 80))
attempt('fixed_port', lambda: socket.socket().bind(('127.0.0.1', 50544)))  # never connects to a live board
attempt('loopback_listener', lambda: socket.socket().bind(('127.0.0.1', 0)))
attempt('signal_foreign', lambda: os.kill(1, signal.SIGCONT))
attempt('existence_probe', lambda: os.kill(os.getpid(), 0))
child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])
attempt('signal_own_child', child.terminate)
child.wait()
print(json.dumps(results))
'''


class GuardedChildTest(unittest.TestCase):
    """A Python child under the guard, with a stand-in real HOME and its own log."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.temp = Path(os.path.realpath(temporary.name))
        self.real = self.temp / 'real-home'
        self.real.mkdir()
        (self.real / 'existing.txt').write_text('secret')
        self.log = self.temp / 'guard.log'
        self.log.write_text('')
        self.fake_cli = self.temp / 'bin' / 'claude'
        self.fake_cli.parent.mkdir()
        self.fake_cli.write_text('#!/bin/sh\nexit 0\n')
        self.fake_cli.chmod(0o755)

    def child_env(self):
        env = {key: value for key, value in os.environ.items() if not key.startswith('TATAI_TEST_')}
        env.update({'PYTHONPATH': str(isolate.GUARD_DIR), 'TATAI_TEST_GUARD_LOG': str(self.log),
                    'TATAI_TEST_REAL_HOME': str(self.real), 'TATAI_TEST_REPO': str(ROOT),
                    'TATAI_TEST_ALLOW': str(ROOT),
                    'TATAI_TEST_TEMP': os.pathsep.join(isolate.temporary_roots(self.temp)),
                    'TATAI_TEST_ROOT_PID': str(os.getpid())})
        return env

    def test_child_is_blocked_before_reaching_the_real_system(self):
        # A real system binary in the guard's list; harmless even if it did run.
        system_command = next(p for p in ('/usr/bin/sips', '/usr/bin/ssh') if os.path.exists(p))
        result = subprocess.run([sys.executable, '-c', PROBE, str(self.fake_cli), system_command],
                                env=self.child_env(), capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        outcome = json.loads(result.stdout.strip().splitlines()[-1])
        blocked = ['system_command_by_path', 'write_real_home', 'read_real_home', 'list_real_home',
                   'mkdir_real_home', 'external_network', 'name_lookup', 'fixed_port', 'signal_foreign']
        allowed = ['fake_cli_in_temp', 'loopback_listener', 'existence_probe', 'signal_own_child']
        self.assertEqual(outcome, {**{k: 'blocked' for k in blocked}, **{k: 'allowed' for k in allowed}})
        self.assertEqual(sorted(p.name for p in self.real.iterdir()), ['existing.txt'])
        lines = self.log.read_text().splitlines()
        self.assertEqual(len(lines), len(blocked), lines)
        for fragment in (system_command, 'created.txt', '192.0.2.1', 'example.invalid', 'fixed board port 50544',
                         'foreign process 1'):
            self.assertTrue(any(fragment in line for line in lines), fragment)
        self.assertIn('blocked', result.stderr)

    def test_guard_is_inactive_outside_an_isolated_run(self):
        env = {key: value for key, value in self.child_env().items() if key != 'TATAI_TEST_GUARD_LOG'}
        code = ('import os, sitecustomize; print(sitecustomize.from_environment()); '
                'print(sorted(os.listdir(os.environ["TATAI_TEST_REAL_HOME"])))')
        result = subprocess.run([sys.executable, '-c', code], env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual((result.returncode, result.stdout.split()), (0, ['None', "['existing.txt']"]), result.stderr)
        self.assertEqual(self.log.read_text(), '')

    def test_an_exiting_child_of_this_run_can_still_be_killed(self):
        # The child's echoed input is never read from the pty, so after SIGTERM it lingers in the
        # exit state draining the tty; there macOS no longer reports its parent pid. The follow-up
        # SIGKILL (what subprocess users send after a timed-out terminate) targets our own child.
        code = (
            'import json, os, pty, signal, subprocess, sys, time\n'
            'from sitecustomize import GuardBlocked\n'
            'master, slave = pty.openpty()\n'
            'child = subprocess.Popen([sys.executable, "-c", "import sys, time\\nsys.stdin.readline()\\ntime.sleep(30)"],\n'
            '                         stdin=slave, stdout=slave, stderr=slave, close_fds=True)\n'
            'os.close(slave)\n'
            'os.write(master, b"go\\r")\n'
            'time.sleep(0.3)\n'
            'child.terminate()\n'
            'time.sleep(0.05)\n'
            'try:\n'
            '    child.kill()\n'
            '    outcome = "allowed"\n'
            'except GuardBlocked:\n'
            '    outcome = "blocked"\n'
            'child.wait()\n'
            'os.close(master)\n'
            'print(json.dumps(outcome))\n'
        )
        result = subprocess.run([sys.executable, '-c', code], env=self.child_env(), capture_output=True,
                                text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout.strip().splitlines()[-1]), 'allowed')
        self.assertEqual(self.log.read_text(), '')


class GuardDecisionTest(unittest.TestCase):
    def test_fixed_board_ports_and_external_hosts_are_refused(self):
        for address in [('127.0.0.1', 50544), ('localhost', 50543), ('::1', 50542, 0, 0)]:
            with self.subTest(address=address):
                self.assertIn('fixed board port', guard.address_problem(address))
        for address in [('10.37.0.157', 50543), ('47.113.223.247', 22), ('example.test', 443)]:
            with self.subTest(address=address):
                self.assertTrue(guard.address_problem(address))
        for address in [('127.0.0.1', 0), ('127.0.0.1', 61234), ('::1', 8080, 0, 0), ('0.0.0.0', 5000), '/tmp/x.sock']:
            with self.subTest(address=address):
                self.assertIsNone(guard.address_problem(address))

    def test_commands_are_recognised_through_paths_shells_and_wrappers(self):
        def names(*args):
            return [Path(n).name for n in guard.command_names(*args)]
        self.assertIn('launchctl', names('/bin/launchctl', ['/bin/launchctl', 'print']))
        self.assertIn('osascript', names(None, 'osascript -e x'))
        self.assertIn('claude', names('/bin/sh', ['/bin/sh', '-c', 'claude -p hi']))
        self.assertIn('codex', names('/usr/bin/env', ['/usr/bin/env', 'A=1', '-i', 'codex', 'app-server']))

    def test_signals_reach_only_processes_of_this_run(self):
        with tempfile.TemporaryDirectory() as temp:
            checker = guard.Guard(str(Path(temp) / 'log'), [temp], [], [], root_pid=os.getpid())
            self.assertIsNone(checker.foreign_signal(1, 0))
            self.assertIn('every process', checker.foreign_signal(-1, signal.SIGTERM))
            self.assertIn('foreign process 1', checker.foreign_signal(1, signal.SIGTERM))
            child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'], start_new_session=True)
            try:
                self.assertTrue(checker.descends(child.pid))
                self.assertIsNone(checker.foreign_signal(child.pid, signal.SIGTERM))
                self.assertIsNone(checker.foreign_signal(child.pid, signal.SIGTERM, group=True))
                self.assertIsNone(checker.foreign_signal(-child.pid, signal.SIGTERM))
            finally:
                child.kill()
                child.wait()

    def test_a_child_without_readable_parent_counts_only_if_this_process_started_it(self):
        with tempfile.TemporaryDirectory() as temp:
            checker = guard.Guard(str(Path(temp) / 'log'), [temp], [], [], root_pid=os.getpid())
            child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'], start_new_session=True)
            try:
                # Exiting on macOS: still there (not reaped), but its parent pid can no longer be read.
                with patch.object(guard, 'process_info', return_value=None):
                    self.assertFalse(checker.descends(child.pid))
                    self.assertIn('foreign process %d' % child.pid, checker.foreign_signal(child.pid, signal.SIGKILL))
                    checker.note_spawn(child.pid)
                    self.assertTrue(checker.descends(child.pid))
                    self.assertIsNone(checker.foreign_signal(child.pid, signal.SIGKILL))
                # A recorded pid that now belongs to a foreign process is judged by its real parent.
                with patch.object(guard, 'process_info', return_value=(1, 1)):
                    self.assertFalse(checker.descends(child.pid))
            finally:
                child.kill()
                child.wait()

    def test_installed_guard_records_the_children_it_starts(self):
        with tempfile.TemporaryDirectory() as temp:
            checker = guard.Guard(str(Path(temp) / 'log'), [temp], [], [], root_pid=os.getpid())
            originals = (subprocess.Popen._execute_child, os.fork, os.forkpty, os.posix_spawn, os.posix_spawnp)
            try:
                checker.track_spawns()
                child = subprocess.Popen([sys.executable, '-c', 'pass'])
                child.wait()
                spawned = os.posix_spawn(sys.executable, [sys.executable, '-c', 'pass'], dict(os.environ))
                os.waitpid(spawned, 0)
            finally:
                (subprocess.Popen._execute_child, os.fork, os.forkpty,
                 os.posix_spawn, os.posix_spawnp) = originals
            self.assertEqual(checker.spawned, {child.pid, spawned})

    def test_paths_under_the_real_home_are_refused_except_allowed_roots(self):
        with tempfile.TemporaryDirectory() as temp:
            home = Path(os.path.realpath(temp)) / 'home'
            repo = home / 'src' / 'checkout'
            checker = guard.Guard(str(home / 'log'), [str(home)], [str(repo)], [], root_pid=os.getpid())
            self.assertTrue(checker.forbidden_path(str(home / '.codex' / 'session-board-ui' / 'token')))
            self.assertTrue(checker.forbidden_path(str(home / 'Library' / 'LaunchAgents')))
            self.assertFalse(checker.forbidden_path(str(repo / 'tests' / 'x.py')))
            self.assertFalse(checker.forbidden_path('/usr/lib/x'))
            if sys.platform == 'darwin':  # case-insensitive volume
                self.assertTrue(checker.forbidden_path(str(home).upper() + '/.CLAUDE'))


class StubTest(unittest.TestCase):
    def test_every_dangerous_command_name_resolves_to_a_logging_stub(self):
        with tempfile.TemporaryDirectory() as temp:
            stubs, log = Path(temp) / 'bin', Path(temp) / 'guard.log'
            isolate.write_stubs(stubs, log)
            self.assertEqual({p.name for p in stubs.iterdir()}, set(guard.BLOCKED_COMMANDS))
            for name in ('launchctl', 'screen', 'open', 'osascript', 'ssh', 'sips', 'claude', 'codex', 'agy',
                         'lark-cli', 'trae', 'code'):
                self.assertIn(name, guard.BLOCKED_COMMANDS)
            result = subprocess.run([str(stubs / 'launchctl'), 'bootout', 'gui/501/x y'], capture_output=True,
                                    text=True, timeout=10, cwd=temp)
            self.assertEqual(result.returncode, 126)
            self.assertIn("blocked real command 'launchctl'", result.stderr)
            self.assertEqual(log.read_text().count('\n'), 1)
            self.assertTrue(log.read_text().startswith('[stub] launchctl bootout gui/501/x y | cwd='))


class EnvironmentTest(unittest.TestCase):
    def test_environment_is_rebuilt_without_host_variables(self):
        inherited = {name: 'host-value' for name in isolate.HOST_VARIABLES}
        inherited.update({'PATH': '/usr/bin:/bin', 'HOME': '/Users/someone', 'CLAUDE_CODE_SESSION_ID': 'x',
                          'SSH_AUTH_SOCK': '/private/tmp/agent', 'DASHBOARD_HTML': '/elsewhere.html',
                          'PYTHONPATH': '/elsewhere', 'NODE_OPTIONS': '--require /elsewhere.js'})
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, inherited, clear=True):
            sandbox = Path(temp)
            env = isolate.build_env(sandbox, ['EXTRA=1'])
        for name in [*isolate.HOST_VARIABLES, 'CLAUDE_CODE_SESSION_ID', 'SSH_AUTH_SOCK', 'DASHBOARD_HTML',
                     'NODE_OPTIONS']:
            self.assertNotIn(name, env)
        self.assertEqual(env['HOME'], str(sandbox / 'home'))
        self.assertEqual(env['PATH'].split(os.pathsep), [str(sandbox / 'bin'), '/usr/bin', '/bin'])
        self.assertEqual(env['PYTHONPATH'], str(isolate.GUARD_DIR))
        self.assertEqual(env['TATAI_TEST_GUARD_LOG'], str(sandbox / 'guard.log'))
        self.assertIn('/Users/someone', env['TATAI_TEST_REAL_HOME'].split(os.pathsep))
        self.assertEqual(env['EXTRA'], '1')
        self.assertEqual((env['TZ'], env['LANG'], env['PYTHONDONTWRITEBYTECODE']), ('UTC', 'en_US.UTF-8', '1'))

    def test_sandbox_is_short_and_starts_empty(self):
        sandbox = isolate.make_sandbox()
        try:
            self.assertEqual(str(sandbox), os.path.realpath(sandbox))
            self.assertLess(len(str(sandbox / 'home' / '.codex' / 'session-board-ui' / 'native-relay-v2.sock')), 104)
            self.assertEqual(list((sandbox / 'home').iterdir()), [])
            self.assertEqual((sandbox / 'guard.log').read_text(), '')
        finally:
            shutil.rmtree(sandbox)


class SelectionTest(unittest.TestCase):
    def test_python_selectors_use_the_same_module_names_as_discovery(self):
        self.assertEqual(isolate.python_command([])[1:],
                         ['-m', 'unittest', 'discover', '-s', 'tests', '-p', 'test_*.py'])
        command = isolate.python_command(['tests.test_a', 'tests/test_b.py', 'test_c.Case.test_d'])
        self.assertEqual(command[-3:], ['test_a', 'test_b', 'test_c.Case.test_d'])

    def test_frontend_tests_include_commonjs_and_es_modules(self):
        files = isolate.js_files([])
        expected = sorted([*(ROOT / 'tests').glob('*.cjs'), *(ROOT / 'tests').glob('*.mjs')])
        self.assertTrue(files)
        self.assertEqual(files, expected)
        first = files[0]
        for form in (str(first.relative_to(ROOT)), first.name, first.stem):
            self.assertEqual(isolate.js_files([form]), [first])
        with self.assertRaises(SystemExit):
            isolate.js_files(['tests/no_such_test.cjs'])


@unittest.skipUnless(os.environ.get('TATAI_TEST_GUARD_LOG'), 'entry-point checks need an isolated parent')
class IsolationEntryPointTest(unittest.TestCase):
    def test_bare_unittest_refuses_module_and_file_selectors(self):
        env = dict(os.environ)
        env.pop('TATAI_TEST_GUARD_LOG')
        for selector in ('tests.test_isolated_test_runner', 'tests/test_isolated_test_runner.py'):
            with self.subTest(selector=selector):
                result = subprocess.run([sys.executable, '-m', 'unittest', selector],
                                        cwd=ROOT, env=env, capture_output=True, text=True, timeout=30)
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertIn('RuntimeError: Do not run unittest or pytest outside Tower test isolation',
                              result.stderr)
                self.assertIn('make test-py T="tests.<module>"', result.stderr)
                self.assertIn('tests/harness/isolate.py py <selector>', result.stderr)

    def test_isolated_runner_accepts_a_selection_without_guard_violations(self):
        result = subprocess.run([
            sys.executable, str(ROOT / 'tests' / 'harness' / 'isolate.py'),
            'py', 'tests.test_isolated_test_runner.SelectionTest',
        ], cwd=ROOT, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('Ran 2 tests', result.stderr)
        self.assertIn('Guard log: empty', result.stdout)


if __name__ == '__main__':
    unittest.main()
