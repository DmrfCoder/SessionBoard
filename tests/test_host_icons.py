"""Host icons come from the user's installed desktop app, never from this repository."""
from pathlib import Path
import plistlib
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import server
from tatai import paths
from tatai.web import icons, static

PNG = b'\x89PNG\r\n\x1a\n' + b'\x00' * 8


class HostIconTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        for name, value in (('DATA_DIR', self.root / 'data'), ('HOST_ICON_DIRS', (self.root / 'Applications',))):
            patcher = patch.object({'DATA_DIR': paths, 'HOST_ICON_DIRS': icons}[name], name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.calls = []

    def app(self, bundle, icon='electron'):
        contents = self.root / 'Applications' / bundle / 'Contents'
        (contents / 'Resources').mkdir(parents=True)
        with (contents / 'Info.plist').open('wb') as stream:
            plistlib.dump({'CFBundleIconFile': icon}, stream)
        (contents / 'Resources' / 'electron.icns').write_bytes(b'icns')

    def sips(self, args, **kwargs):
        self.calls.append(args)
        Path(args[args.index('--out') + 1]).write_bytes(PNG)

    def test_installed_app_icon_is_converted_once_and_cached(self):
        self.app('ChatGPT.app')
        with patch.object(server.subprocess, 'run', side_effect=self.sips):
            first = server.host_app_icon(('ChatGPT.app', 'Codex.app'), 'codex')
            second = server.host_app_icon(('ChatGPT.app', 'Codex.app'), 'codex')
        self.assertEqual((first, second), (PNG, PNG))
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0][0], '/usr/bin/sips')

    def test_older_app_name_is_a_fallback_and_missing_app_is_none(self):
        with patch.object(server.subprocess, 'run', side_effect=self.sips):
            self.assertIsNone(server.host_app_icon(('ChatGPT.app', 'Codex.app'), 'codex'))
            self.app('Codex.app', icon='electron.icns')
            self.assertEqual(server.host_app_icon(('ChatGPT.app', 'Codex.app'), 'codex'), PNG)

    def test_conversion_failure_is_none(self):
        self.app('ChatGPT.app')
        with patch.object(server.subprocess, 'run', side_effect=server.subprocess.CalledProcessError(1, 'sips')):
            self.assertIsNone(server.host_app_icon(('ChatGPT.app',), 'codex'))


    def test_tab_and_host_icons_map_to_installed_apps(self):
        self.assertEqual(server.HOST_ICON_APPS['/api/host-icons/claude.png'], (('Claude.app',), 'claude'))
        self.assertEqual(server.HOST_ICON_APPS['/api/host-icons/codex.png'][0][0], 'ChatGPT.app')
        self.assertIn('Gemini.app', server.HOST_ICON_APPS['/api/host-icons/antigravity.png'][0])
        self.assertIn('<link rel="icon" type="image/png" href="api/host-icons/claude.png">', static.PAGE)
        self.assertIn('<title>AI SessionBoard</title>', static.PAGE)

    def test_gemini_app_uses_antigravity_logo_bundle_not_gemini_star(self):
        self.app('Gemini.app', icon='AppIcon')
        with patch.object(server.subprocess, 'run', side_effect=self.sips):
            # Plain Gemini.app without AntigravityLogo.bundle must not serve Gemini's own icon
            self.assertIsNone(server.host_app_icon(('Antigravity.app', 'Gemini.app'), 'antigravity'))

        bundle_car = self.root / 'Applications' / 'Gemini.app' / 'Contents' / 'Resources' / 'AntigravityLogo.bundle' / 'Assets.car'
        bundle_car.parent.mkdir(parents=True)
        bundle_car.write_bytes(b'car-bytes')

        osascript_calls = []

        def fake_osascript(args, **kwargs):
            osascript_calls.append(args)
            Path(args[-1]).write_bytes(PNG)

        with patch.object(server.subprocess, 'run', side_effect=fake_osascript):
            first = server.host_app_icon(('Antigravity.app', 'Gemini.app'), 'antigravity')
            second = server.host_app_icon(('Antigravity.app', 'Gemini.app'), 'antigravity')
        self.assertEqual((first, second), (PNG, PNG))
        self.assertEqual(len(osascript_calls), 1)
        self.assertEqual(osascript_calls[0][0], '/usr/bin/osascript')
        self.assertTrue(any(p.name.startswith('antigravity-logo-') for p in (self.root / 'data' / 'host-icons').iterdir()))


if __name__ == '__main__':
    unittest.main()
