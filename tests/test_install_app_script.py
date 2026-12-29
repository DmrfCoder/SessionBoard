"""Exercise the macOS installer with temporary bundles and real process locks."""
from contextlib import closing, nullcontext, redirect_stderr, redirect_stdout
import fcntl
import io
import json
import os
from pathlib import Path
import plistlib
import shlex
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock, patch
from urllib.request import urlopen

from tatai.install import guards

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / 'macos/scripts/install-app.sh'
PAYLOAD = Path('Contents/Resources/payload')
VERIFY_FILES = (
    'assets/dashboard.html',
    'tatai/core/team_orchestrator.py',
    'tatai/hosts/antigravity/watch.py',
    'tatai/install/guards.py',
    'tatai/web/handlers/antigravity.py',
)

APP_SOURCE = r"""
#include <fcntl.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/file.h>
#include <sys/wait.h>
#include <unistd.h>

static volatile sig_atomic_t stopping;
static void request_stop(int signo) { stopping = signo; }

int main(int argc, char *argv[]) {
    if (argc != 3 && argc != 5) return 2;
    const char *stop_file = getenv("TOWER_FIXTURE_STOP_FILE");
    if (strcmp(argv[2], "stuck") == 0) {
        signal(SIGTERM, SIG_IGN);
    } else {
        signal(SIGTERM, request_stop);
    }
    int lock = open(argv[1], O_RDWR | O_CREAT | O_CLOEXEC, 0600);
    if (lock < 0 || flock(lock, LOCK_EX | LOCK_NB) < 0) return 3;
    pid_t backend = -1;
    if (argc == 5) {
        backend = fork();
        if (backend == 0) {
            execl(argv[3], argv[3], argv[4], (char *) NULL);
            _exit(4);
        }
        if (backend < 0) return 4;
    }
    ftruncate(lock, 0);
    dprintf(lock, "%d\n", getpid());
    while (!stopping) {
        if (stop_file && access(stop_file, F_OK) == 0) break;
        usleep(10000);
    }
    if (backend > 0) {
        kill(backend, SIGTERM);
        waitpid(backend, NULL, 0);
    }
    return 0;
}
"""

BACKEND_SOURCE = """
import http.server
import json
import os
from pathlib import Path
import signal
import threading
import time

root = Path(__file__).resolve().parents[1]
data = Path(os.environ['TOWER_INSTALL_DATA_DIR'])
stop_file = Path(os.environ['TOWER_FIXTURE_STOP_FILE'])
(data / 'backend-pid').write_text(str(os.getpid()))

def request_stop(signum, frame):
    raise SystemExit(0)

signal.signal(signal.SIGTERM, request_stop)

class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == '/health?scope=runtime':
            runtime = {'root': str(root), 'data_dir': str(data), 'pid': os.getpid(),
                       'version': json.loads((root / 'manifest.json').read_text())['version']}
            body = json.dumps({'service': 'tower', 'pid': os.getpid(), 'runtime': runtime}).encode()
        elif self.path == '/' and self.headers.get('X-Board-Token') == 'test-token':
            if os.environ.get('TEST_BAD_PAGE') == '1' and root.name == 'new':
                body = b'bad homepage'
            elif os.environ.get('TEST_SANDBOX_PAGE'):
                import hashlib
                page = (root / 'assets/dashboard.html').read_text(encoding='utf-8')
                sandbox = hashlib.sha256((root / 'assets/visual-sandbox.html').read_bytes()).hexdigest()[:16]
                if os.environ['TEST_SANDBOX_PAGE'] == 'wrong':
                    sandbox = '0' * 16
                meta = f'<meta name="board-visual-sandbox" content="/visual-sandbox-{sandbox}.html">'
                body = page.replace('<title>', meta + '\\n<title>', 1).encode('utf-8')
            else:
                body = (root / 'assets/dashboard.html').read_bytes()
        else:
            self.send_error(403)
            return
        self.send_response(200)
        self.end_headers()
        self.wfile.write(body)

server = http.server.HTTPServer(('127.0.0.1', int(os.environ['TOWER_INSTALL_PORT'])), Handler)

def watch_for_stop():
    while not stop_file.exists():
        time.sleep(0.02)
    server.shutdown()

try:
    threading.Thread(target=watch_for_stop, daemon=True).start()
    server.serve_forever(poll_interval=0.02)
finally:
    server.server_close()
    (data / 'backend-stopped').write_text(str(os.getpid()))
"""

MOCK_LAUNCHER = """
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

target = Path(os.environ['TOWER_INSTALL_TARGET'])
data = Path(os.environ['TOWER_INSTALL_DATA_DIR'])
marker = (target / 'marker').read_text()
if os.environ.get('TEST_LAUNCH_FAIL_NEW') == '1' and marker == 'new':
    sys.exit(19)

with (data / 'launches').open('a') as stream:
    stream.write(marker + ' ' + os.environ['TOWER_LOCK_WAIT_SECONDS'] + '\\n')
args = [str(target / 'Contents/MacOS/Tower'), str(data / 'menubar.lock'), 'normal']
if os.environ.get('TEST_BACKEND') == '1':
    payload = target / 'Contents/Resources/payload'
    runtime = data / 'runtime/releases' / marker
    shutil.copytree(payload, runtime, dirs_exist_ok=True)
    (data / 'runtime-location.json').write_text(json.dumps({'root': str(runtime)}))
    args.extend([sys.executable, str(runtime / 'scripts/server.py')])

subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
"""


class InstallAppScriptTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temporary = tempfile.TemporaryDirectory(prefix='tower-install-fixture-')
        cls.addClassCleanup(temporary.cleanup)
        cls.executable = Path(temporary.name) / 'app'
        source = cls.executable.with_suffix('.c')
        source.write_text(APP_SOURCE, encoding='utf-8')
        subprocess.run(['cc', str(source), '-o', str(cls.executable)], check=True, capture_output=True)

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='tower-install-test-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.home = self.root / 'home'
        self.data = self.home / 'Library/Application Support/Tower'
        self.legacy = self.home / '.codex/session-board-ui'
        self.data.mkdir(parents=True)
        self.target = self.root / 'Applications' / 'Tower.app'
        self.source = self.root / 'dist' / 'Tower.app'
        self.staging = self.target.with_name('.Tower.app.staging')
        self.backup = self.target.with_name('.Tower.app.prev')
        self.lock = self.data / 'menubar.lock'
        self.stop_file = self.data / 'fixture-stop'
        self.make_bundle(self.source, 'new')
        self.make_bundle(self.target, 'old')
        with socket.socket() as listener:
            listener.bind(('127.0.0.1', 0))
            self.port = listener.getsockname()[1]
        self.env = {
            'HOME': str(self.home), 'PATH': os.environ['PATH'], 'PYTHONDONTWRITEBYTECODE': '1',
            'TOWER_INSTALL_DATA_DIR': str(self.data), 'TOWER_INSTALL_PORT': str(self.port),
            'TOWER_FIXTURE_STOP_FILE': str(self.stop_file),
        }
        launcher = self.root / 'launcher.py'
        launcher.write_text(MOCK_LAUNCHER, encoding='utf-8')
        self.launch_cmd = shlex.join([sys.executable, '-B', str(launcher)])
        mock_bin = self.root / 'bin'
        mock_bin.mkdir()
        if not shutil.which('ditto'):
            ditto = mock_bin / 'ditto'
            ditto.write_text('#!/bin/sh\nexec cp -Rp "$1" "$2"\n')
            ditto.chmod(0o755)
        codesign = mock_bin / 'codesign'
        codesign.write_text(
            '#!/bin/sh\n'
            'printf "%s|%s|%s|%s\n" "$1" "$2" "$3" "$4" >> "$TEST_SIGNATURES"\n'
            'if [ "${TEST_FAIL_VERIFY_TARGET:-}" = "$4" ] && [ "$(cat "$4/marker")" = new ]; then exit 4; fi\n'
        )
        codesign.chmod(0o755)
        self.env['PATH'] = str(mock_bin) + os.pathsep + self.env['PATH']
        self.env['TEST_SIGNATURES'] = str(self.root / 'signatures')
        self.addCleanup(self.stop_fixture)

    def make_bundle(self, bundle, version):
        executable = bundle / 'Contents/MacOS/Tower'
        executable.parent.mkdir(parents=True)
        shutil.copy2(self.executable, executable)
        info = {'CFBundleIdentifier': 'net.jofun.tower', 'CFBundleExecutable': 'Tower'}
        (bundle / 'Contents/Info.plist').write_bytes(plistlib.dumps(info))
        (bundle / 'marker').write_text(version, encoding='utf-8')
        cache = bundle / 'Contents/Resources/python/lib/mock.pyc'
        cache.parent.mkdir(parents=True)
        cache.write_bytes(version.encode())

    def add_payload(self, bundle, version):
        payload = bundle / PAYLOAD
        for relative in VERIFY_FILES:
            path = payload / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / relative, path)
        backend = payload / 'scripts/server.py'
        backend.parent.mkdir()
        backend.write_text(BACKEND_SOURCE, encoding='utf-8')
        (payload / 'manifest.json').write_text(json.dumps({'content_hash': version, 'version': f'code-{version}'}))
        (self.data / 'token').write_text('test-token')

    def set_status(self, directory, status):
        directory.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(directory / 'teams.sqlite3')) as conn:
            conn.execute('CREATE TABLE IF NOT EXISTS team_sessions '
                         '(root_session_id TEXT PRIMARY KEY, config_json, state_json, updated_at)')
            conn.execute('INSERT OR REPLACE INTO team_sessions VALUES (?, ?, ?, ?)',
                         ('guard-session', '{}', json.dumps({'status': status}), time.time()))
            conn.commit()

    def wait_for(self, predicate, *, timeout=5):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(0.05)
        self.fail('Timed out waiting for the isolated installer fixture')

    def stop_fixture(self):
        # The launcher can exit before its fixture, leaving that process under PID 1.
        self.stop_file.write_text('1')

        def fixtures_stopped():
            for pid_path in (self.lock, self.data / 'backend-pid'):
                try:
                    pid = int(pid_path.read_text())
                    if pid > 1:
                        os.kill(pid, 0)
                        return False
                except (FileNotFoundError, ProcessLookupError, ValueError):
                    pass
            return True

        self.wait_for(fixtures_stopped, timeout=3)

    def start_old(self, *, stuck=False, backend=False, reap=True):
        command = [str(self.target / 'Contents/MacOS/Tower'), str(self.lock), 'stuck' if stuck else 'normal']
        if backend:
            self.add_payload(self.target, 'old')
            runtime = self.data / 'runtime/releases/old'
            shutil.copytree(self.target / PAYLOAD, runtime)
            (self.data / 'runtime-location.json').write_text(json.dumps({'root': str(runtime)}))
            command.extend([sys.executable, str(runtime / 'scripts/server.py')])
        process = subprocess.Popen(command, env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if reap:
            watcher = threading.Thread(target=process.wait, daemon=True)
            watcher.start()
        self.addCleanup(lambda: process.wait(timeout=5))

        def terminate():
            if process.poll() is None:
                process.kill()

        self.addCleanup(terminate)
        self.wait_for(lambda: self.lock.exists() and self.lock.read_text().strip() == str(process.pid))
        if backend:
            def backend_ready():
                try:
                    with urlopen(f'http://127.0.0.1:{self.port}/health?scope=runtime', timeout=0.2) as response:
                        return response.status == 200
                except OSError:
                    return False

            self.wait_for(backend_ready)
        return process

    def args(self, *args, offline=True):
        command = [str(SCRIPT), '--source', str(self.source), '--target', str(self.target), '--port', str(self.port)]
        if offline:
            command += ['--skip-codesign', '--skip-http-verify']
        return [*command, *args]

    def run_install(self, *args, offline=True, timeout=65):
        return subprocess.run(self.args(*args, offline=offline), env=self.env, text=True, capture_output=True,
                              timeout=timeout)

    def assert_installed(self, result):
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('INSTALL_STATUS=OK', result.stdout)
        self.assertEqual((self.target / 'marker').read_text(), 'new')
        self.assertFalse(self.backup.exists())
        self.assertFalse(self.staging.exists())

    def assert_rolled_back(self, result):
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn('INSTALL_STATUS=ROLLED_BACK', result.stderr)
        self.assertEqual((self.target / 'marker').read_text(), 'old')
        self.assertFalse(self.backup.exists())
        self.assertFalse(self.staging.exists())

    def test_bash_syntax(self):
        subprocess.run(['bash', '-n', str(SCRIPT)], check=True)

    def test_foreground_install_writes_local_receipt_before_replace_and_on_success(self):
        source = SCRIPT.read_text().split("<<'PY'\n", 1)[1].split('\ntry:\n    main()\n', 1)[0]
        namespace = {'__name__': __name__}
        receipt_path = self.data / 'local-install-receipt.json'
        info_path = self.source / 'Contents/Info.plist'
        info = plistlib.loads(info_path.read_bytes())
        info['CFBundleShortVersionString'] = '9.9.1'
        info_path.write_bytes(plistlib.dumps(info))
        argv = ['-', *self.args('--skip-relaunch')]
        with patch.object(sys, 'argv', argv), patch.object(sys, 'path', list(sys.path)), \
             patch.dict(os.environ, self.env, clear=True), redirect_stdout(io.StringIO()):
            exec(compile(source, str(SCRIPT), 'exec'), namespace)
            installer = namespace['Installer'](namespace['parse_args']())
            replace = installer.replace

            def inspect_before_replace(*args):
                initial = json.loads(receipt_path.read_text(encoding='utf-8'))
                self.assertEqual(initial['status'], 'installing')
                self.assertEqual(initial['phase'], 'stop')
                self.assertEqual(initial['pid'], os.getpid())
                self.assertGreater(initial['pid'], 0)
                self.assertEqual(initial['repo_root'], str(ROOT.resolve()))
                self.assertEqual(initial['source'], str(self.source))
                self.assertEqual(initial['target'], str(self.target))
                self.assertEqual(initial['version'], '9.9.1')
                self.assertFalse(initial['deferred'])
                self.assertIsNone(initial['log'])
                self.assertIsNone(initial['completed_at'])
                self.assertIsNone(initial['error'])
                self.assertEqual(initial['started_at'], installer.started_at)
                self.assertGreaterEqual(initial['updated_at'], initial['started_at'])
                self.assertEqual((self.target / 'marker').read_text(), 'old')
                replace(*args)
                info['CFBundleShortVersionString'] = '9.9.2'
                (self.target / 'Contents/Info.plist').write_bytes(plistlib.dumps(info))

            with patch.object(installer, 'replace', side_effect=inspect_before_replace) as replaced:
                installer.run()
                replaced.assert_called_once()
        final = json.loads(receipt_path.read_text(encoding='utf-8'))
        self.assertEqual(final['status'], 'ok')
        self.assertEqual(final['phase'], 'done')
        self.assertEqual(final['version'], '9.9.2')
        self.assertIsNotNone(final['completed_at'])
        self.assertEqual(final['completed_at'], final['updated_at'])
        self.assertIsNone(final['error'])
        self.assertFalse((self.data / 'pending-local-install.json').exists())
        self.assertFalse(list(self.data.glob('.local-install-receipt.json.*.tmp')))

    def test_launch_timeout_reports_last_unmet_readiness_condition(self):
        source = SCRIPT.read_text().split("<<'PY'\n", 1)[1].split('\ntry:\n    main()\n', 1)[0]
        namespace = {'__name__': __name__}
        argv = ['-', *self.args('--launch-cmd', 'true', offline=False)]
        with patch.object(sys, 'argv', argv), patch.object(sys, 'path', list(sys.path)), \
             patch.dict(os.environ, self.env, clear=True):
            exec(compile(source, str(SCRIPT), 'exec'), namespace)
            installer = namespace['Installer'](namespace['parse_args']())

        app = SimpleNamespace(pid=123, alive=lambda: True)
        backend = SimpleNamespace(pid=456, parent=app.pid)
        executable = self.target / 'Contents/MacOS/Tower'
        runtime = installer.releases / 'old'
        launch_command = Mock()
        namespace.update(
            processes=lambda: {app.pid: app},
            executable_path=lambda pid: executable,
            read_json=lambda path: {'content_hash': 'new', 'version': 'code-new'},
            subprocess=SimpleNamespace(run=launch_command, TimeoutExpired=subprocess.TimeoutExpired),
        )

        for recorded, released, final_health, diagnostic in (
            (None, True, None, '等待 menubar.lock 记录新 App PID'),
            (app.pid, True, None, '等待新 App PID 123 持有 menubar.lock'),
            (app.pid, False, None, '等待健康接口 /health?scope=runtime 返回 HTTP 200'),
            (app.pid, False, {'runtime': {'version': 'code-old'}},
             f'运行时内容哈希不匹配（期望 new，实际运行时路径 {runtime}）'),
        ):
            with self.subTest(diagnostic=diagnostic):
                timeout = namespace['LAUNCH_READY_TIMEOUT_SECONDS']
                clock = SimpleNamespace(
                    monotonic=Mock(side_effect=[0, 0, 0, timeout - 0.1, timeout - 0.1, timeout]),
                    sleep=Mock(),
                )
                namespace.update(time=clock, lock_pid=lambda path: recorded,
                                 file_lock=lambda path: nullcontext(released))
                launch_command.reset_mock()
                with patch.object(installer, 'health', side_effect=[None, final_health]), \
                     patch.object(installer, 'service_from_health', return_value=(backend, runtime)), \
                     self.assertRaises(namespace['InstallError']) as error:
                    installer.launch(executable, (set(), set()), expected_payload=self.target / PAYLOAD)

                launch_command.assert_called_once()
                self.assertEqual(timeout, 150)
                self.assertEqual(launch_command.call_args.kwargs['timeout'], timeout)
                self.assertEqual(clock.sleep.call_count, 2)
                self.assertAlmostEqual(clock.sleep.call_args.args[0], 0.1)
                self.assertIn(f'等待新 App 与健康后端超时（{timeout} 秒）', str(error.exception))
                self.assertIn(diagnostic, str(error.exception))

    def test_legacy_guard_blocks_and_default_force_allows(self):
        self.set_status(self.legacy, 'running')
        result = self.run_install('--guard', '--skip-relaunch')
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn('guard-session', result.stdout)
        self.assertEqual((self.target / 'marker').read_text(), 'old')
        self.assertFalse(self.staging.exists())
        receipt = json.loads((self.data / 'local-install-receipt.json').read_text())
        self.assertEqual(receipt['status'], 'blocked')
        self.assertEqual(receipt['phase'], 'blocked')
        self.assertIsNotNone(receipt['completed_at'])
        self.assertTrue(receipt['error'])
        self.assertFalse((self.data / 'pending-local-install.json').exists())
        result = self.run_install('--skip-relaunch')
        self.assertIn('TEAM_GUARD=FORCED', result.stdout)
        self.assert_installed(result)

    def load_installer(self, *args):
        source = SCRIPT.read_text().split("<<'PY'\n", 1)[1].split('\ntry:\n    main()\n', 1)[0]
        namespace = {'__name__': __name__}
        with patch.object(sys, 'argv', ['-', *self.args(*args)]), \
             patch.object(sys, 'path', list(sys.path)), patch.dict(os.environ, self.env, clear=True), \
             patch.object(signal, 'signal'):
            exec(compile(source, str(SCRIPT), 'exec'), namespace)
            installer = namespace['Installer'](namespace['parse_args']())
        return namespace, installer

    def test_default_force_skips_unreadable_team_database(self):
        result, reads, sleeps = self.run_with_guard_reads(RuntimeError('cannot read team database'))
        self.assert_installed(result)
        self.assertEqual(reads, 2)
        self.assertEqual(sleeps, [])
        self.assertIn('TEAM_GUARD=FORCED_READ_SKIPPED', result.stdout)
        self.assertTrue(json.loads((self.data / 'local-install-receipt.json').read_text())['forced'])

    def test_guard_parameters_are_mutually_exclusive(self):
        for args in [('--force', '--guard'), ('--force', '--wait-idle'), ('--guard', '--wait-idle')]:
            with self.subTest(args=args):
                result = self.run_install(*args)
                self.assertEqual(result.returncode, 2)
                self.assertIn('互斥', result.stderr)
                self.assertFalse((self.data / 'local-install-receipt.json').exists())
                self.assertEqual((self.target / 'marker').read_text(), 'old')

    def test_force_remains_a_compatible_parameter(self):
        self.set_status(self.data, 'running')
        result = self.run_install('--force', '--skip-relaunch')
        self.assert_installed(result)
        self.assertIn('TEAM_GUARD=FORCED', result.stdout)

    def test_critical_signals_and_broken_stdout_do_not_interrupt_replace_and_launch(self):
        self.set_status(self.data, 'running')
        namespace, installer = self.load_installer('--launch-cmd', self.launch_cmd)
        namespace['_ACTIVE_INSTALLER'] = installer
        stop = installer.stop

        def interrupted_stop(*args, **kwargs):
            namespace['interrupted'](signal.SIGHUP, None)
            namespace['interrupted'](signal.SIGTERM, None)
            return stop(*args, **kwargs)

        broken = Mock()
        broken.write.side_effect = BrokenPipeError('caller exited')
        with patch.object(installer, 'stop', side_effect=interrupted_stop), \
             patch.dict(os.environ, self.env, clear=True), patch.object(sys, 'stdout', broken):
            installer.run()
        self.assertEqual(installer.deferred_signals, ['SIGHUP', 'SIGTERM'])
        self.assertEqual((self.target / 'marker').read_text(), 'new')
        self.assertEqual((self.data / 'launches').read_text(), 'new 8\n')
        receipt = json.loads((self.data / 'local-install-receipt.json').read_text())
        self.assertEqual(receipt['status'], 'ok')
        self.assertEqual(receipt['app_pid'], int(self.lock.read_text()))
        self.assertIsNone(receipt['backend_pid'])
        self.assertFalse(self.backup.exists())

    def test_noncritical_signal_still_aborts(self):
        namespace, installer = self.load_installer('--skip-relaunch')
        namespace['_ACTIVE_INSTALLER'] = installer
        with self.assertRaises(namespace['InstallError']):
            namespace['interrupted'](signal.SIGTERM, None)

    def test_paused_service_owner_is_atomically_unpaused_before_launch(self):
        owner = self.data / 'service-owner.json'
        owner.write_text(json.dumps({'paused': True, 'owner': 'tower'}))
        result = self.run_install('--launch-cmd', self.launch_cmd)
        self.assert_installed(result)
        self.assertIn('SERVICE_OWNER_UNPAUSED=1', result.stdout)
        self.assertEqual(json.loads(owner.read_text()), {'paused': False, 'owner': 'tower'})
        self.assertFalse(list(self.data.glob('.service-owner.json.*.tmp')))

    def test_invalid_or_missing_owner_is_ignored_and_skip_launch_does_not_unpause(self):
        namespace, installer = self.load_installer('--skip-relaunch')
        owner = self.data / 'service-owner.json'
        for text in ['bad json', '[]', '{"paused": false}']:
            owner.write_text(text)
            installer.unpause_service_owner()
            self.assertEqual(owner.read_text(), text)
        owner.write_text('{"paused": true}')
        installer.launch(self.executable, (set(), set()), expected_payload=self.target / PAYLOAD)
        self.assertTrue(json.loads(owner.read_text())['paused'])
        owner.unlink()
        installer.unpause_service_owner()

    def test_launchservices_failures_and_absent_process_fall_back_to_executable(self):
        for error in [None, subprocess.CalledProcessError(1, 'open'), subprocess.TimeoutExpired('open', 12)]:
            with self.subTest(error=error):
                namespace, installer = self.load_installer()
                clock = [0.0]

                def sleep(seconds):
                    clock[0] += seconds

                def launch(command, **kwargs):
                    if error and command[0] == 'open':
                        raise error

                runs, popen = Mock(side_effect=launch), Mock()
                namespace['time'] = SimpleNamespace(monotonic=lambda: clock[0], sleep=sleep)
                namespace['subprocess'] = SimpleNamespace(
                    run=runs, Popen=popen, DEVNULL=subprocess.DEVNULL,
                    TimeoutExpired=subprocess.TimeoutExpired, SubprocessError=subprocess.SubprocessError,
                )
                namespace['processes'] = lambda: {}
                with patch.object(installer, 'launch_readiness', return_value=(None, None)), \
                     redirect_stdout(io.StringIO()):
                    installer.launch(self.executable, (set(), set()), expected_payload=self.target / PAYLOAD)
                self.assertEqual(sum(c.args[0][0] == 'open' for c in runs.call_args_list), 2)
                self.assertEqual(sum(c.args[0][0].endswith('lsregister') for c in runs.call_args_list), 1)
                popen.assert_called_once()
                self.assertEqual(popen.call_args.args[0], [str(self.executable), '--data-dir', str(self.data), '--port', str(self.port)])
                self.assertTrue(popen.call_args.kwargs['start_new_session'])
                self.assertEqual(popen.call_args.kwargs['env']['TOWER_LOCK_WAIT_SECONDS'], '8')

    def test_running_new_app_does_not_get_a_duplicate_fallback_launch(self):
        namespace, installer = self.load_installer()
        run, popen = Mock(), Mock()
        namespace['subprocess'] = SimpleNamespace(run=run, Popen=popen, DEVNULL=subprocess.DEVNULL,
                                                SubprocessError=subprocess.SubprocessError)
        namespace['processes'] = lambda: {}
        with patch.object(installer, 'app_processes', return_value=[SimpleNamespace(pid=123)]), \
             patch.object(installer, 'launch_readiness', return_value=(None, None)):
            installer.launch(self.executable, (set(), set()), expected_payload=self.target / PAYLOAD)
        run.assert_called_once()
        popen.assert_not_called()

    def test_wait_idle_times_out_without_stopping_app(self):
        process = self.start_old()
        self.set_status(self.data, 'running')
        result = self.run_install('--wait-idle', '0', '--skip-relaunch')
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertIsNone(process.poll())
        self.assertEqual((self.target / 'marker').read_text(), 'old')

    def test_wait_idle_continues_after_session_finishes(self):
        self.set_status(self.data, 'running')
        with subprocess.Popen(self.args('--wait-idle', '10', '--skip-relaunch'), env=self.env, text=True,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE) as installer:
            initial = []
            for line in installer.stdout:
                initial.append(line)
                if line.startswith('TEAM_RUNNING '):
                    break
            self.assertTrue(any(line.startswith('TEAM_RUNNING ') for line in initial), initial)
            self.assertEqual((self.target / 'marker').read_text(), 'old')
            self.set_status(self.data, 'idle')
            stdout, stderr = installer.communicate(timeout=15)
            result = subprocess.CompletedProcess(installer.args, installer.returncode, ''.join(initial) + stdout, stderr)
        self.assert_installed(result)

    def run_with_guard_reads(self, reads, *args):
        script = SCRIPT.read_text().split("<<'PY'\n", 1)[1].rsplit('\nPY\n', 1)[0]
        source, entry = script.rsplit('\ntry:\n', 1)
        namespace = {'__name__': __name__}
        argv = ['-', *self.args('--skip-relaunch', *args)]
        stdout, stderr = io.StringIO(), io.StringIO()
        clock = SimpleNamespace(monotonic=time.monotonic, sleep=Mock())
        with patch.object(sys, 'argv', argv), patch.object(sys, 'path', list(sys.path)), \
             patch.dict(os.environ, self.env, clear=True), patch.object(signal, 'signal'), \
             patch.object(guards, 'list_active_team_runs_multi', side_effect=reads) as read, \
             redirect_stdout(stdout), redirect_stderr(stderr):
            exec(compile(source, str(SCRIPT), 'exec'), namespace)
            namespace['time'] = clock
            status = 0
            try:
                exec(compile('try:\n' + entry, str(SCRIPT), 'exec'), namespace)
            except SystemExit as exc:
                status = exc.code
        result = subprocess.CompletedProcess(argv, status, stdout.getvalue(), stderr.getvalue())
        return result, read.call_count, [call.args[0] for call in clock.sleep.call_args_list]

    def test_wait_idle_retries_transient_team_database_errors_and_resumes_install(self):
        result, reads, sleeps = self.run_with_guard_reads([
            RuntimeError('cannot read team database'), sqlite3.OperationalError('database is locked'), [], [],
        ], '--wait-idle', '30')
        self.assert_installed(result)
        self.assertEqual(reads, 4)
        self.assertEqual(sleeps, [2, 2])
        self.assertIn('TEAM_GUARD=READ_RETRY attempt=1/5 error=cannot read team database', result.stdout)
        self.assertIn('TEAM_GUARD=READ_RETRY attempt=2/5 error=database is locked', result.stdout)
        self.assertEqual(result.stdout.count('TEAM_GUARD=IDLE'), 2)

    def test_wait_idle_exits_after_consecutive_team_database_errors(self):
        failure = sqlite3.OperationalError('database is locked')
        result, reads, sleeps = self.run_with_guard_reads(failure, '--wait-idle', '30')
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(reads, 6)
        self.assertEqual(sleeps, [2] * 5)
        self.assertIn('TEAM_GUARD=READ_RETRY attempt=5/5 error=database is locked', result.stdout)
        self.assertIn('INSTALL_STATUS=FAILED database is locked', result.stderr)
        self.assertNotIn('INSTALL_PHASE=staging', result.stdout)
        self.assertEqual((self.target / 'marker').read_text(), 'old')

    def test_team_database_error_exits_without_retry_when_waiting_is_unavailable(self):
        for args in (('--guard',), ('--wait-idle', '0'), ('--wait-idle', '30', '--dry-run')):
            with self.subTest(args=args):
                failure = RuntimeError('cannot read team database')
                result, reads, sleeps = self.run_with_guard_reads(failure, *args)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertEqual(reads, 1)
                self.assertEqual(sleeps, [])
                self.assertIn('INSTALL_STATUS=FAILED cannot read team database', result.stderr)
                self.assertNotIn('INSTALL_PHASE=staging', result.stdout)

    def test_dry_run_checks_sig_and_guard_without_staging(self):
        result = self.run_install('--dry-run', offline=False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('INSTALL_STATUS=DRY_RUN', result.stdout)
        self.assertEqual((self.target / 'marker').read_text(), 'old')
        self.assertFalse(self.staging.exists())
        self.assertFalse(self.target.with_name('.Tower.app.install.lock').exists())
        self.assertFalse((self.data / 'local-install-receipt.json').exists())
        self.assertEqual((self.root / 'signatures').read_text().splitlines(),
                         [f'--verify|--deep|--strict|{self.source}'])

    def test_blocked_dry_run_does_not_write_local_receipt(self):
        self.set_status(self.data, 'running')
        result = self.run_install('--guard', '--dry-run')
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertFalse((self.data / 'local-install-receipt.json').exists())

    def test_failed_dry_run_does_not_write_local_receipt(self):
        shutil.rmtree(self.source)
        result = self.run_install('--dry-run')
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertFalse((self.data / 'local-install-receipt.json').exists())

    def test_detached_install_waits_then_finishes_in_own_session(self):
        self.set_status(self.data, 'running')
        log = self.root / 'install.log'
        result = self.run_install('--detach', '--log', str(log), '--wait-idle', '10', '--skip-relaunch')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('INSTALL_STATUS=DETACHED', result.stdout)
        self.wait_for(lambda: 'TEAM_RUNNING' in log.read_text())
        self.assertEqual((self.target / 'marker').read_text(), 'old')
        self.assertFalse((self.data / 'local-install-receipt.json').exists())
        self.set_status(self.data, 'idle')
        self.wait_for(lambda: 'INSTALL_STATUS=OK' in log.read_text())
        self.assertEqual((self.target / 'marker').read_text(), 'new')

    def test_sigterm_releases_lock_and_starts_a_different_app(self):
        old = self.start_old()
        result = self.run_install('--launch-cmd', self.launch_cmd)
        self.assert_installed(result)
        self.assertIn(f'PROCESS_SIGNAL=SIGTERM pid={old.pid}', result.stdout)
        self.assertNotIn('PROCESS_SIGNAL=SIGKILL', result.stdout)
        self.assertEqual(old.wait(timeout=3), 0)
        self.assertNotEqual(int(self.lock.read_text()), old.pid)
        self.assertEqual((self.data / 'launches').read_text(), 'new 8\n')

    def test_stop_ignores_unreaped_app_after_sigterm(self):
        old = self.start_old(reap=False)
        result = self.run_install('--skip-relaunch', timeout=8)
        self.assert_installed(result)
        self.assertIn(f'PROCESS_SIGNAL=SIGTERM pid={old.pid}', result.stdout)
        state = subprocess.check_output(['ps', '-p', str(old.pid), '-o', 'state='], text=True).strip()
        self.assertTrue(state.startswith('Z'), state)
        self.assertEqual(old.wait(timeout=3), 0)

    def test_stop_sends_sigterm_to_orphaned_backend(self):
        old = self.start_old(stuck=True, backend=True)
        backend_pid = int((self.data / 'backend-pid').read_text())
        old.kill()
        self.assertEqual(old.wait(timeout=3), -signal.SIGKILL)

        result = self.run_install('--skip-relaunch', timeout=8)
        self.assert_installed(result)
        self.assertIn(f'OLD_PROCESSES app=[] backend=[{backend_pid}]', result.stdout)
        self.assertIn(f'PROCESS_SIGNAL=SIGTERM pid={backend_pid}', result.stdout)
        self.assertNotIn('PROCESS_SIGNAL=SIGKILL', result.stdout)
        self.assertEqual((self.data / 'backend-stopped').read_text(), str(backend_pid))

    def test_stuck_old_app_is_force_stopped_and_lock_is_released(self):
        old = self.start_old(stuck=True, backend=True)
        backend_pid = int((self.data / 'backend-pid').read_text())
        result = self.run_install('--skip-relaunch')
        self.assert_installed(result)
        self.assertIn(f'PROCESS_SIGNAL=SIGTERM pid={old.pid}', result.stdout)
        self.assertIn(f'PROCESS_SIGNAL=SIGKILL pid={old.pid}', result.stdout)
        self.assertIn(f'PROCESS_SIGNAL=SIGKILL pid={backend_pid}', result.stdout)
        self.assertEqual(old.wait(timeout=3), -signal.SIGKILL)
        with self.lock.open() as stream:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_stale_lock_pid_cannot_signal_an_unrelated_process(self):
        with subprocess.Popen(['sleep', '15']) as unrelated:
            try:
                self.lock.write_text(str(unrelated.pid))
                result = self.run_install('--skip-relaunch')
                self.assert_installed(result)
                self.assertIsNone(unrelated.poll())
                self.assertNotIn('PROCESS_SIGNAL', result.stdout)
            finally:
                unrelated.terminate()

    def test_failed_launch_restores_previous_bundle_and_restarts_it(self):
        self.env['TEST_LAUNCH_FAIL_NEW'] = '1'
        result = self.run_install('--launch-cmd', self.launch_cmd)
        self.assert_rolled_back(result)
        self.assertEqual((self.data / 'launches').read_text(), 'old 8\n')
        receipt = json.loads((self.data / 'local-install-receipt.json').read_text())
        self.assertEqual(receipt['status'], 'failed')
        self.assertEqual(receipt['phase'], 'failed')
        self.assertIsNotNone(receipt['completed_at'])
        self.assertTrue(receipt['error'])
        self.assertFalse((self.data / 'pending-local-install.json').exists())

    def test_failure_before_replace_writes_failed_local_receipt(self):
        shutil.rmtree(self.source)
        result = self.run_install('--skip-relaunch')
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        receipt = json.loads((self.data / 'local-install-receipt.json').read_text())
        self.assertEqual(receipt['status'], 'failed')
        self.assertEqual(receipt['phase'], 'failed')
        self.assertIsNotNone(receipt['completed_at'])
        self.assertTrue(receipt['error'])

    def test_old_app_reacquiring_lock_before_replace_aborts_without_rollback(self):
        source = SCRIPT.read_text().split("<<'PY'\n", 1)[1].split('\ntry:\n    main()\n', 1)[0]
        namespace = {'__name__': __name__}

        def stop_then_restart(*args, **kwargs):
            self.start_old()
            return set(), set()

        argv = ['-', *self.args('--skip-relaunch')]
        with patch.object(sys, 'argv', argv), patch.object(sys, 'path', list(sys.path)), \
             patch.dict(os.environ, self.env, clear=True):
            exec(compile(source, str(SCRIPT), 'exec'), namespace)
            installer = namespace['Installer'](namespace['parse_args']())
            with patch.object(installer, 'stop', side_effect=stop_then_restart), \
                 patch.object(installer, 'rollback', wraps=installer.rollback) as rollback:
                with self.assertRaisesRegex(namespace['InstallError'], '^实例在替换前重新启动，停止安装$'):
                    installer.run()
                rollback.assert_not_called()
        self.assertEqual((self.target / 'marker').read_text(), 'old')
        self.assertEqual((self.target / 'Contents/Resources/python/lib/mock.pyc').read_bytes(), b'old')
        self.assertFalse(self.backup.exists())
        self.assertFalse(self.staging.exists())

    def test_external_volume_projects_are_primed_through_the_new_backend(self):
        source = SCRIPT.read_text().split("<<'PY'\n", 1)[1].split('\ntry:\n    main()\n', 1)[0]
        namespace = {'__name__': __name__}
        (self.home / 'code').mkdir()
        (self.home / 'code' / 'eat').symlink_to('/Volumes/FakeDrive/Projects/eat')
        (self.home / 'code' / 'memo').symlink_to('/Volumes/FakeDrive/Projects/memo')
        (self.home / 'code' / 'local').mkdir()
        with sqlite3.connect(self.data / 'board-state.sqlite3') as conn:
            conn.execute('CREATE TABLE observed_sessions (session_id TEXT, cwd TEXT, last_activity_at REAL)')
            conn.executemany('INSERT INTO observed_sessions VALUES (?, ?, ?)', [
                ('a', str(self.home / 'code' / 'eat' / 'apps'), 30.0),
                ('b', str(self.home / 'code' / 'memo'), 20.0),
                ('c', str(self.home / 'code' / 'local'), 40.0),
                ('d', '/Volumes/Other/x', 10.0),
            ])
        (self.data / 'token').write_text('tok')
        argv = ['-', *self.args('--skip-relaunch')]
        with patch.object(sys, 'argv', argv), patch.object(sys, 'path', list(sys.path)), \
             patch.dict(os.environ, self.env, clear=True):
            exec(compile(source, str(SCRIPT), 'exec'), namespace)
            installer = namespace['Installer'](namespace['parse_args']())
            # One project per volume, newest first; never touches the volume itself.
            self.assertEqual(installer.external_volume_projects(),
                             {'FakeDrive': str(self.home / 'code' / 'eat' / 'apps')})
            opened = []

            class Response:
                def __enter__(self):
                    return self

                def __exit__(self, *exc):
                    return False

                def read(self):
                    return b'{}'

            def fake_open(request, timeout=None):
                opened.append((request.full_url, request.headers.get('X-board-token'), timeout))
                return Response()

            out = io.StringIO()
            with patch.object(namespace['LOOPBACK'], 'open', side_effect=fake_open), redirect_stdout(out):
                installer.prime_volume_access()
            self.assertIn('VOLUME_ACCESS_OK volume=FakeDrive', out.getvalue())
            self.assertEqual(opened[0][1:], ('tok', 10))
            self.assertIn('/api/folders?path=', opened[0][0])
            out = io.StringIO()
            with patch.object(namespace['LOOPBACK'], 'open', side_effect=TimeoutError()), redirect_stdout(out):
                installer.prime_volume_access()
            self.assertIn('VOLUME_ACCESS_PENDING volume=FakeDrive', out.getvalue())
            self.assertIn('可移除宗卷', out.getvalue())

    def test_failed_installed_signature_restores_previous_bundle(self):
        self.env['TEST_FAIL_VERIFY_TARGET'] = str(self.target)
        result = self.run_install('--skip-relaunch', offline=False)
        self.assert_rolled_back(result)
        self.assertEqual((self.root / 'signatures').read_text().splitlines(), [
            f'--verify|--deep|--strict|{path}' for path in (self.source, self.staging, self.target, self.target)
        ])

    def test_full_verification_checks_runtime_files_homepage_and_pyc(self):
        self.add_payload(self.source, 'new')
        self.env['TEST_BACKEND'] = '1'
        result = self.run_install('--launch-cmd', self.launch_cmd, offline=False)
        self.assert_installed(result)
        self.assertIn('VERIFIED_PYC count=1', result.stdout)
        receipt = json.loads((self.data / 'local-install-receipt.json').read_text())
        self.assertTrue(receipt['forced'])
        self.assertEqual(receipt['app_pid'], int(self.lock.read_text()))
        self.assertEqual(receipt['backend_pid'], int((self.data / 'backend-pid').read_text()))
        for relative in VERIFY_FILES:
            self.assertIn(relative, result.stdout)
        self.assertEqual((self.root / 'signatures').read_text().splitlines(), [
            f'--verify|--deep|--strict|{path}' for path in (self.source, self.staging, self.target)
        ])

    def add_visual_sandbox(self, bundle):
        sandbox = bundle / PAYLOAD / 'assets/visual-sandbox.html'
        shutil.copyfile(ROOT / 'assets/visual-sandbox.html', sandbox)

    def test_homepage_with_injected_visual_sandbox_meta_verifies(self):
        self.add_payload(self.source, 'new')
        self.add_visual_sandbox(self.source)
        self.env.update(TEST_BACKEND='1', TEST_SANDBOX_PAGE='1')
        result = self.run_install('--launch-cmd', self.launch_cmd, offline=False)
        self.assert_installed(result)

    def test_homepage_naming_another_sandbox_rolls_back(self):
        self.add_payload(self.source, 'new')
        self.add_visual_sandbox(self.source)
        self.add_payload(self.target, 'old')
        self.add_visual_sandbox(self.target)
        self.env.update(TEST_BACKEND='1', TEST_SANDBOX_PAGE='wrong')
        result = self.run_install('--launch-cmd', self.launch_cmd, offline=False)
        self.assert_rolled_back(result)
        self.assertIn('运行态 HTTP 首页 SHA256 不一致', result.stderr)

    def test_unhealthy_homepage_stops_new_backend_and_rolls_back(self):
        self.add_payload(self.source, 'new')
        self.add_payload(self.target, 'old')
        self.env.update(TEST_BACKEND='1', TEST_BAD_PAGE='1')
        result = self.run_install('--launch-cmd', self.launch_cmd, offline=False)
        self.assert_rolled_back(result)
        self.assertIn('运行态 HTTP 首页 SHA256 不一致', result.stderr)
        self.assertEqual((self.data / 'launches').read_text(), 'new 8\nold 8\n')
        with urlopen(f'http://127.0.0.1:{self.port}/health?scope=runtime', timeout=1) as response:
            self.assertEqual(json.load(response)['runtime']['version'], 'code-old')

    def test_detached_wait_idle_writes_pending_install_receipt_and_transitions_to_ok(self):
        info = {'CFBundleIdentifier': 'net.jofun.tower', 'CFBundleExecutable': 'Tower',
                'CFBundleShortVersionString': '9.9.1'}
        (self.source / 'Contents/Info.plist').write_bytes(plistlib.dumps(info))
        self.set_status(self.data, 'running')
        log = self.root / 'receipt-ok.log'
        result = self.run_install('--detach', '--log', str(log), '--wait-idle', '10', '--skip-relaunch')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        receipt_path = self.data / 'pending-local-install.json'
        self.assertTrue(receipt_path.is_file())
        initial = json.loads(receipt_path.read_text(encoding='utf-8'))
        self.assertEqual(initial['status'], 'waiting')
        self.assertEqual(initial['repo_root'], str(ROOT))
        self.assertEqual(initial['version'], '9.9.1')
        self.assertIsNone(initial['completed_at'])
        self.wait_for(lambda: 'TEAM_RUNNING' in log.read_text())
        self.set_status(self.data, 'idle')
        self.wait_for(lambda: 'INSTALL_STATUS=OK' in log.read_text())
        self.wait_for(lambda: json.loads(receipt_path.read_text(encoding='utf-8')).get('status') == 'ok')
        final = json.loads(receipt_path.read_text(encoding='utf-8'))
        self.assertIsNotNone(final['completed_at'])
        self.assertIsNone(final['error'])

    def test_detached_wait_idle_timeout_transitions_receipt_to_blocked(self):
        self.set_status(self.data, 'running')
        log = self.root / 'receipt-timeout.log'
        result = self.run_install('--detach', '--log', str(log), '--wait-idle', '0', '--skip-relaunch')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        receipt_path = self.data / 'pending-local-install.json'
        self.wait_for(lambda: 'INSTALL_STATUS=BLOCKED' in log.read_text())
        self.wait_for(lambda: json.loads(receipt_path.read_text(encoding='utf-8')).get('status') == 'blocked')
        final = json.loads(receipt_path.read_text(encoding='utf-8'))
        self.assertIsNotNone(final['completed_at'])
        self.assertIn('超时', final['error'])


class ServeTerminationTests(unittest.TestCase):
    def test_sigterm_requests_shutdown_once_restores_handler_and_closes_board(self):
        from tatai.web import app

        board = MagicMock()
        board.token = 'token'
        board.connector_token = 'connector'
        context = MagicMock()
        context.__enter__.return_value = board
        context.__exit__.side_effect = lambda *args: board.server_close()
        handlers = {}
        previous = object()

        def register(signum, handler):
            handlers[signum] = handler
            return previous

        def serve_forever(**kwargs):
            self.assertEqual(kwargs, {'poll_interval': 0.5})
            handlers[signal.SIGTERM](signal.SIGTERM, None)
            handlers[signal.SIGTERM](signal.SIGTERM, None)

        def thread(**kwargs):
            stub = Mock()
            if kwargs.get('name') == 'board-sigterm-shutdown':
                stub.start.side_effect = kwargs['target']
            return stub

        board.serve_forever.side_effect = serve_forever
        with tempfile.TemporaryDirectory() as tmp, \
             patch.object(app.paths, 'DATA_DIR', Path(tmp)), \
             patch.object(app, 'Board', return_value=context), \
             patch.object(app.signal, 'signal', side_effect=register) as signals, \
             patch.object(app.faulthandler, 'register'), \
             patch.object(app.threading, 'Thread', side_effect=thread), \
             patch.object(app.threading, 'Timer'), \
             patch.object(app, 'LogMaintenance'), \
             patch.object(app.runtime_updater, 'board_runtime_updater'), \
             patch.object(app.runtime_updater, 'clear_pending_switch_if_active'), \
             patch.dict(sys.modules, {'trae_native_transport': Mock()}):
            app.serve()
        board.shutdown.assert_called_once()
        board.server_close.assert_called_once()
        board.stop_scheduler.assert_called_once()
        self.assertEqual(signals.call_args_list[-1].args, (signal.SIGTERM, previous))


if __name__ == '__main__':
    unittest.main()
