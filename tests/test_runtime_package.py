"""The installed runtime carries the tatai package and the service starts from it.

Stages a release from this checkout into a temporary data directory, the way
the installer does, without installing anything: no LaunchAgent, plugin or
host configuration is touched.
"""
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from urllib import error, request

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import project_install as install
import service_runtime


def free_port():
    with socket.socket() as probe:
        probe.bind(('127.0.0.1', 0))
        return probe.getsockname()[1]


class RuntimePackageTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.data, self.home = self.base / 'data', self.base / 'home'
        self.data.mkdir()
        self.home.mkdir()
        self.plan = install.make_plan(ROOT, self.data, self.home, codex=False)
        self.release = Path(self.plan['release_root'])
        install.stage_tree(ROOT, self.release, self.plan['files'])

    def test_release_contains_the_whole_tatai_package(self):
        packaged = {name for name in self.plan['files'] if name.startswith('tatai/')}
        source = {path.relative_to(ROOT).as_posix() for path in (ROOT / 'tatai').rglob('*.py')
                  if '__pycache__' not in path.parts}
        self.assertIn('tatai/__init__.py', packaged)
        self.assertEqual(source - packaged, set())
        self.assertTrue((self.release / 'tatai' / '__init__.py').is_file())
        install._verify_tree(self.release, self.plan['files'])
        self.assertEqual(service_runtime.build_version(self.release), self.plan['runtime_version'])

    def test_runtime_version_of_a_release_without_tatai_is_unchanged(self):
        # Rollback and health checks recompute the version of older releases.
        older = self.base / 'older'
        (older / 'scripts').mkdir(parents=True)
        (older / 'assets').mkdir()
        (older / 'scripts' / 'server.py').write_text('# older runtime\n')
        (older / 'assets' / 'page.html').write_text('<p>older</p>\n')
        with patch.object(service_runtime, 'BUILD_DIRECTORIES', ('scripts', 'assets')):
            before = service_runtime.build_version(older)
        self.assertEqual(service_runtime.build_version(older), before)

    def test_service_starts_from_the_staged_release(self):
        port = free_port()
        environment = {**os.environ, 'HOME': str(self.home), 'BOARD_DATA_DIR': str(self.data),
                       'BOARD_PORT': str(port), 'PYTHONDONTWRITEBYTECODE': '1'}
        log = (self.base / 'server.log').open('w')
        self.addCleanup(log.close)
        process = subprocess.Popen([sys.executable, str(self.release / 'scripts' / 'server.py')],
                                   cwd=str(self.base), env=environment, stdout=log, stderr=subprocess.STDOUT)

        def stop():
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=10)
        self.addCleanup(stop)
        base = f'http://127.0.0.1:{port}'
        health = None
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline and process.poll() is None:
            try:
                with request.urlopen(base + '/health?scope=runtime', timeout=1) as response:
                    health = json.loads(response.read())
                break
            except (OSError, error.URLError):
                time.sleep(0.1)
        self.assertIsNotNone(health, (self.base / 'server.log').read_text())
        self.assertEqual(health['runtime']['root'], str(self.release))
        self.assertEqual(health['runtime']['version'], self.plan['runtime_version'])
        self.assertEqual(health['runtime']['data_dir'], str(self.data))
        with request.urlopen(base + '/', timeout=5) as response:
            self.assertEqual(response.status, 200)
            self.assertIn(b'<title>', response.read())
        # Right after start the TRAE worker may still be creating session-hosts.sqlite3, and a
        # request in that window loses its connection (also on tatai-v1); ask again briefly.
        sessions = None
        deadline = time.monotonic() + 5
        while sessions is None and time.monotonic() < deadline:
            try:
                with request.urlopen(base + '/api/sessions', timeout=10) as response:
                    sessions = json.loads(response.read())['sessions']
            except (OSError, error.URLError):
                time.sleep(0.1)
        self.assertEqual(sessions, [], (self.base / 'server.log').read_text())
        self.assertEqual(list(self.release.rglob('__pycache__')), [])


if __name__ == '__main__':
    unittest.main()
