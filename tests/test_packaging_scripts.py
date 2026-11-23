"""M5-1 end-to-end tests for packaging, inside-out signing, notarization, DMG, and Sparkle appcast.

Runs entirely inside `$TMPDIR` with zero production touches and zero real Apple network calls.
Uses a temp-directory stdlib PNG generator as `sips` so `build-app.sh` produces a real
`AppIcon.icns` while keeping `tests/harness/isolate.py`'s guard log completely empty.
"""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import plistlib
import shutil
import stat
import subprocess
import sys
import sysconfig
import tempfile
import unittest
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[1]
MACOS_DIR = ROOT / 'macos'
SCRIPTS_DIR = MACOS_DIR / 'scripts'
ENTITLEMENTS_PATH = MACOS_DIR / 'entitlements' / 'Tatai.entitlements'
BUILD_APP_SH = SCRIPTS_DIR / 'build-app.sh'
SIGN_APP_SH = SCRIPTS_DIR / 'sign-app.sh'
NOTARIZE_APP_SH = SCRIPTS_DIR / 'notarize-app.sh'
BUILD_DMG_SH = SCRIPTS_DIR / 'build-dmg.sh'
BUILD_RELEASE_DMG_SH = SCRIPTS_DIR / 'build-release-dmg.sh'
GENERATE_APPCAST_PY = SCRIPTS_DIR / 'generate-appcast.py'

SPARKLE_NS = 'http://www.andymatuschak.org/xml-namespaces/sparkle'


def _load_appcast_module():
    spec = importlib.util.spec_from_file_location('tatai_generate_appcast', GENERATE_APPCAST_PY)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _write_fake_sips(bin_dir):
    """Create a pure-stdlib fake `sips` in a temp dir so `build-app.sh` never invokes blocked `/usr/bin/sips`."""
    script = bin_dir / 'sips'
    script.write_text(
        f"""#!{sys.executable}
import struct
import sys
import zlib

args = sys.argv[1:]
width = height = 64
out_path = None
i = 0
while i < len(args):
    if args[i] == '-z' and i + 2 < len(args):
        height = int(args[i + 1])
        width = int(args[i + 2])
        i += 3
    elif args[i] == '--out' and i + 1 < len(args):
        out_path = args[i + 1]
        i += 2
    else:
        i += 1

if not out_path:
    sys.exit(0)

def chunk(tag, data):
    return struct.pack('>I', len(data)) + tag + data + struct.pack('>I', zlib.crc32(tag + data) & 0xffffffff)

row = b'\\x00' + (b'\\x1e\\x29\\x3b\\xff' * width)
raw = zlib.compress(row * height, 1)
png = (
    b'\\x89PNG\\r\\n\\x1a\\n'
    + chunk(b'IHDR', struct.pack('>IIBBBBB', width, height, 8, 6, 0, 0, 0))
    + chunk(b'IDAT', raw)
    + chunk(b'IEND', b'')
)
with open(out_path, 'wb') as f:
    f.write(png)
""",
        encoding='utf-8',
    )
    script.chmod(0o755)
    return script


def _find_stdlib_macho_so():
    """Find a small real Mach-O .so inside the current Python installation (read-only)."""
    lib_dynload = Path(sysconfig.get_path('platstdlib')) / 'lib-dynload'
    if lib_dynload.is_dir():
        for entry in sorted(lib_dynload.iterdir()):
            if entry.is_file() and not entry.is_symlink() and entry.suffix == '.so':
                return entry
    return None


@unittest.skipUnless(sys.platform == 'darwin', 'macOS packaging scripts require Darwin toolchain')
class PackagingScriptsTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix='tatai-pkg-test-')
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name).resolve()
        self.fake_bin = self.tmp / 'fake-bin'
        self.fake_bin.mkdir(parents=True, exist_ok=True)
        _write_fake_sips(self.fake_bin)

    def _env(self, extra=None):
        env = dict(os.environ)
        env['PATH'] = str(self.fake_bin) + os.pathsep + env.get('PATH', '')
        env['BUILD_PYTHON'] = sys.executable
        env['SIGN_PYTHON'] = sys.executable
        if extra:
            env.update(extra)
        return env

    def _build_unsigned_app(self, version='1.0.0'):
        out_dir = self.tmp / 'app-out'
        result = subprocess.run(
            [
                '/bin/sh',
                str(BUILD_APP_SH),
                '--use-local-python-shim',
                '--shim-python',
                sys.executable,
                '--configuration',
                'debug',
                '--output-dir',
                str(out_dir),
                '--version',
                version,
            ],
            cwd=str(ROOT),
            env=self._env(),
            capture_output=True,
            text=True,
            timeout=180,
        )
        self.assertEqual(
            result.returncode,
            0,
            f'build-app.sh failed:\nSTDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}',
        )
        apps = list(out_dir.glob('*.app'))
        self.assertEqual(len(apps), 1, f'Expected 1 .app bundle in {out_dir}, got {apps}')
        return apps[0]

    def test_entitlements_plist_is_minimal_and_valid(self):
        self.assertTrue(ENTITLEMENTS_PATH.is_file())
        lint = subprocess.run(
            ['plutil', '-lint', str(ENTITLEMENTS_PATH)],
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(lint.returncode, 0, lint.stdout + lint.stderr)
        parsed = plistlib.loads(ENTITLEMENTS_PATH.read_bytes())
        self.assertIsInstance(parsed, dict)
        self.assertNotIn('com.apple.security.get-task-allow', parsed)
        self.assertNotIn('com.apple.security.cs.disable-library-validation', parsed)
        # Default release entitlements must stay minimal (empty dict).
        self.assertEqual(parsed, {})
        # Documented ctypes switch must be present in XML comments.
        raw_text = ENTITLEMENTS_PATH.read_text(encoding='utf-8')
        self.assertIn('com.apple.security.cs.allow-unsigned-executable-memory', raw_text)

    def test_scripts_have_valid_syntax_and_never_pass_deep(self):
        for script in (SIGN_APP_SH, NOTARIZE_APP_SH, BUILD_DMG_SH, BUILD_RELEASE_DMG_SH):
            self.assertTrue(script.is_file(), str(script))
            self.assertTrue(os.access(script, os.X_OK), f'not executable: {script}')
            check = subprocess.run(['/bin/sh', '-n', str(script)], capture_output=True, text=True, timeout=15)
            self.assertEqual(check.returncode, 0, f'sh -n failed for {script}: {check.stderr}')

        # Verify sign-app.sh never passes `--deep` in executable code lines.
        code_lines = [
            line for line in SIGN_APP_SH.read_text(encoding='utf-8').splitlines()
            if line.strip() and not line.strip().startswith('#')
        ]
        self.assertFalse(any('--deep' in line for line in code_lines), 'sign-app.sh must never invoke --deep')

    def test_end_to_end_build_sign_adhoc_dmg_and_appcast(self):
        app = self._build_unsigned_app(version='1.0.0')

        # Inject a real embedded Mach-O executable and a real Mach-O .so inside Resources/python/
        # so inside-out discovery & signing is verified on genuine nested Mach-O binaries.
        info = plistlib.loads((app / 'Contents' / 'Info.plist').read_bytes())
        main_exec = app / 'Contents' / 'MacOS' / info['CFBundleExecutable']
        embedded_exec = app / 'Contents' / 'Resources' / 'python' / 'bin' / 'python3.12-testbin'
        embedded_exec.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(main_exec, embedded_exec)
        embedded_exec.chmod(0o755)

        sample_so = _find_stdlib_macho_so()
        embedded_so = None
        if sample_so is not None:
            embedded_so = app / 'Contents' / 'Resources' / 'python' / 'lib' / 'python3.12' / 'lib-dynload' / sample_so.name
            embedded_so.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(sample_so, embedded_so)
            embedded_so.chmod(0o755)

        # 1. Dry-run ordering check: deepest libraries -> executables -> outer .app LAST, never --deep.
        plan = subprocess.run(
            ['/bin/sh', str(SIGN_APP_SH), '--app', str(app), '--ad-hoc', '--dry-run'],
            env=self._env(),
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(plan.returncode, 0, plan.stdout + plan.stderr)
        plan_lines = [ln for ln in plan.stdout.splitlines() if ln.startswith('[dry-run]')]
        self.assertGreaterEqual(len(plan_lines), 2)
        self.assertFalse(any('--deep' in ln for ln in plan_lines))
        self.assertTrue(plan_lines[-1].startswith('[dry-run][app] '), f'outer .app must be signed last: {plan_lines}')
        if embedded_so is not None:
            lib_idx = next(i for i, ln in enumerate(plan_lines) if str(embedded_so) in ln)
            exec_idx = next(i for i, ln in enumerate(plan_lines) if str(embedded_exec) in ln)
            self.assertLess(lib_idx, exec_idx)
            self.assertLess(exec_idx, len(plan_lines) - 1)
            self.assertNotIn('--entitlements', plan_lines[lib_idx])
            self.assertIn('--entitlements', plan_lines[exec_idx])

        # 2. Real inside-out ad-hoc Hardened Runtime signing + strict verification.
        sign = subprocess.run(
            ['/bin/sh', str(SIGN_APP_SH), '--app', str(app), '--ad-hoc'],
            env=self._env(),
            capture_output=True,
            text=True,
            errors='replace',
            timeout=60,
        )
        self.assertEqual(sign.returncode, 0, f'sign-app.sh failed:\n{sign.stdout}\n{sign.stderr}')

        verify = subprocess.run(
            ['codesign', '--verify', '--strict', '--verbose=2', str(app)],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(verify.returncode, 0, verify.stdout + verify.stderr)

        # Confirm Hardened Runtime flag is recorded in signature metadata.
        display = subprocess.run(
            ['codesign', '-dvv', str(app)],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(display.returncode, 0, display.stderr)
        self.assertIn('runtime', display.stderr.lower())

        # Verify embedded Mach-O binaries are individually signed as well.
        verify_exec = subprocess.run(
            ['codesign', '--verify', '--strict', str(embedded_exec)],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(verify_exec.returncode, 0, verify_exec.stderr)
        if embedded_so is not None:
            verify_so = subprocess.run(
                ['codesign', '--verify', '--strict', str(embedded_so)],
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(verify_so.returncode, 0, verify_so.stderr)

        # Verify sign-app.sh refreshed runtime-manifest.json to match signed embedded Mach-O binaries
        # so install_or_upgrade_from_bundle succeeds cleanly on the signed .app bundle.
        if str(ROOT) not in sys.path:
            sys.path.insert(0, str(ROOT))
        if str(ROOT / 'scripts') not in sys.path:
            sys.path.insert(1, str(ROOT / 'scripts'))
        from tatai.install import app_installer
        signed_data = self.tmp / 'signed-install-data'
        signed_data.mkdir()
        installed = app_installer.install_or_upgrade_from_bundle(
            app / 'Contents' / 'Resources',
            signed_data,
            installed_by='1.0.0',
        )
        self.assertTrue(installed['ok'])
        self.assertTrue(installed['auth_enforce_initialized'])
        self.assertTrue((signed_data / 'runtime' / 'plugins' / 'plugins-manifest.json').is_file())

        # 3. Build compressed UDZO .dmg + .dmg.sha256 and inspect genuine DMG header via hdiutil imageinfo.
        dmg_path = self.tmp / 'dist' / 'Tatai-1.0.0-universal.dmg'
        dmg_run = subprocess.run(
            [
                '/bin/sh',
                str(BUILD_DMG_SH),
                '--app',
                str(app),
                '--output',
                str(dmg_path),
                '--volname',
                '塔台',
                '--no-sign',
            ],
            env=self._env(),
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(dmg_run.returncode, 0, f'build-dmg.sh failed:\n{dmg_run.stdout}\n{dmg_run.stderr}')
        self.assertTrue(dmg_path.is_file())
        self.assertGreater(dmg_path.stat().st_size, 4096)

        sha_file = Path(str(dmg_path) + '.sha256')
        self.assertTrue(sha_file.is_file())
        actual_sha = hashlib.sha256(dmg_path.read_bytes()).hexdigest()
        sha_line = sha_file.read_text(encoding='utf-8').strip()
        self.assertEqual(sha_line, f'{actual_sha}  {dmg_path.name}')

        img_info = subprocess.run(
            ['hdiutil', 'imageinfo', '-plist', str(dmg_path)],
            capture_output=True,
            timeout=30,
        )
        self.assertEqual(img_info.returncode, 0, img_info.stderr.decode('utf-8', 'replace'))
        dmg_meta = plistlib.loads(img_info.stdout)
        self.assertEqual(dmg_meta.get('Format'), 'UDZO')

        # 4. Generate Sparkle 2 appcast.xml & release-manifest.json and validate XML & escaping.
        appcast_out = self.tmp / 'dist' / 'appcast.xml'
        manifest_out = self.tmp / 'dist' / 'release-manifest.json'
        fake_ed_sig = 'QUJDREVGR0hJSktMTU5PUFFSU1RVVldYWVowMTIzNDU2Nzg5'
        notes = (
            '## 塔台 v1.0.0 正式发布\n'
            '- 支持七端统一观测与审批（Codex / Claude / Antigravity / TRAE）\n'
            '- 校验特殊字符转义：<script>alert("xss")</script> & A > B\n'
        )
        appcast_run = subprocess.run(
            [
                sys.executable,
                str(GENERATE_APPCAST_PY),
                '--artifact',
                str(dmg_path),
                '--version',
                '1.0.0',
                '--build',
                '100',
                '--cdn-base',
                'https://dl.tatai.example.cn/releases/',
                '--min-macos',
                '13.0',
                '--ed-signature',
                fake_ed_sig,
                '--require-ed-signature',
                '--notes',
                notes,
                '--appcast-out',
                str(appcast_out),
                '--manifest-out',
                str(manifest_out),
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(appcast_run.returncode, 0, appcast_run.stdout + appcast_run.stderr)

        xml_text = appcast_out.read_text(encoding='utf-8')
        # Ensure raw unescaped <script> never appears anywhere in XML output.
        self.assertNotIn('<script>', xml_text)
        root = ET.fromstring(xml_text)
        self.assertEqual(root.tag, 'rss')
        self.assertEqual(root.attrib.get('version'), '2.0')

        channel = root.find('channel')
        self.assertIsNotNone(channel)
        items = channel.findall('item')
        self.assertEqual(len(items), 1)
        item = items[0]
        self.assertEqual(item.findtext(f'{{{SPARKLE_NS}}}version'), '100')
        self.assertEqual(item.findtext(f'{{{SPARKLE_NS}}}shortVersionString'), '1.0.0')
        self.assertEqual(item.findtext(f'{{{SPARKLE_NS}}}minimumSystemVersion'), '13.0')

        desc = item.findtext('description') or ''
        self.assertIn('&lt;script&gt;', desc)
        self.assertIn('塔台 v1.0.0 正式发布', desc)

        enclosure = item.find('enclosure')
        self.assertIsNotNone(enclosure)
        self.assertEqual(
            enclosure.attrib['url'],
            'https://dl.tatai.example.cn/releases/Tatai-1.0.0-universal.dmg',
        )
        self.assertEqual(int(enclosure.attrib['length']), dmg_path.stat().st_size)
        self.assertEqual(enclosure.attrib[f'{{{SPARKLE_NS}}}edSignature'], fake_ed_sig)

        manifest = json.loads(manifest_out.read_text(encoding='utf-8'))
        self.assertEqual(manifest['schema'], 1)
        self.assertEqual(manifest['latest']['version'], '1.0.0')
        self.assertEqual(manifest['latest']['build'], '100')
        self.assertEqual(manifest['latest']['sha256'], actual_sha)
        self.assertEqual(manifest['latest']['size'], dmg_path.stat().st_size)
        self.assertEqual(manifest['latest']['ed_signature'], fake_ed_sig)
        self.assertEqual(manifest['latest']['min_macos'], '13.0')

        # 5. Merging a second release keeps both versions in newest-first order.
        appcast_out_2 = self.tmp / 'dist' / 'appcast-v2.xml'
        manifest_out_2 = self.tmp / 'dist' / 'release-manifest-v2.json'
        appcast_run_2 = subprocess.run(
            [
                sys.executable,
                str(GENERATE_APPCAST_PY),
                '--filename',
                'Tatai-1.0.1-universal.dmg',
                '--size',
                '20480000',
                '--sha256',
                'b' * 64,
                '--version',
                '1.0.1',
                '--build',
                '101',
                '--cdn-base',
                'https://dl.tatai.example.cn/releases',
                '--ed-signature',
                fake_ed_sig,
                '--notes',
                '- 修复小问题',
                '--previous-manifest',
                str(manifest_out),
                '--appcast-out',
                str(appcast_out_2),
                '--manifest-out',
                str(manifest_out_2),
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(appcast_run_2.returncode, 0, appcast_run_2.stderr)
        root2 = ET.fromstring(appcast_out_2.read_text(encoding='utf-8'))
        versions = [
            it.findtext(f'{{{SPARKLE_NS}}}shortVersionString')
            for it in root2.findall('./channel/item')
        ]
        self.assertEqual(versions, ['1.0.1', '1.0.0'])

    def test_build_release_dmg_offline_tatai_profile_keeps_repo_legacy(self):
        dist_dir = self.tmp / 'release-dist'
        host_arch = os.uname().machine
        proc = subprocess.run(
            [
                '/bin/sh',
                str(BUILD_RELEASE_DMG_SH),
                '--use-local-python-shim',
                '--shim-python',
                sys.executable,
                '--configuration',
                'debug',
                '--archs',
                host_arch,
                '--output-dir',
                str(dist_dir),
                '--version',
                '1.0.0',
                '--ad-hoc',
                '--keep-app',
            ],
            cwd=str(ROOT),
            env=self._env(),
            capture_output=True,
            text=True,
            timeout=240,
        )
        self.assertEqual(proc.returncode, 0, f'build-release-dmg.sh failed:\n{proc.stdout}\n{proc.stderr}')

        dmg = dist_dir / 'Tower-1.0.0-universal.dmg'
        sha = dist_dir / 'Tower-1.0.0-universal.dmg.sha256'
        app = dist_dir / 'Tower.app'
        self.assertTrue(dmg.is_file())
        self.assertTrue(sha.is_file())
        self.assertTrue(app.is_dir())

        plist = plistlib.loads((app / 'Contents' / 'Info.plist').read_bytes())
        self.assertEqual(plist['CFBundleName'], 'Tower')
        self.assertEqual(plist['CFBundleExecutable'], 'Tower')
        self.assertEqual(plist['CFBundleDisplayName'], 'Tower')
        self.assertEqual(plist['CFBundleIdentifier'], 'net.jofun.tower')
        self.assertEqual(plist['CFBundleShortVersionString'], '1.0.0')

        # Bundled plugins inside Tower.app must use formal tower* names.
        for plugin_name in ('tower', 'tower-claude', 'tower-antigravity'):
            self.assertTrue((app / 'Contents' / 'Resources' / 'plugins' / plugin_name).is_dir(), plugin_name)

        # Source checkout must stay untouched on legacy profile (D2).
        if str(ROOT) not in sys.path:
            sys.path.insert(0, str(ROOT))
        from tatai.install import rename_switch
        report = rename_switch.verify_identity_alignment(ROOT, expected_profile='legacy')
        self.assertEqual(report['profile'], 'legacy')

    def test_sign_app_rejects_missing_identity_and_get_task_allow(self):
        # Create a lightweight minimal valid .app layout for fast negative-path testing.
        fake_app = self.tmp / 'Dummy.app'
        (fake_app / 'Contents' / 'MacOS').mkdir(parents=True)
        with (fake_app / 'Contents' / 'Info.plist').open('wb') as fh:
            plistlib.dump(
                {
                    'CFBundleIdentifier': 'net.jofun.tatai',
                    'CFBundleExecutable': 'Dummy',
                    'CFBundleName': 'Dummy',
                },
                fh,
            )
        (fake_app / 'Contents' / 'MacOS' / 'Dummy').write_bytes(b'#!/bin/sh\nexit 0\n')
        (fake_app / 'Contents' / 'MacOS' / 'Dummy').chmod(0o755)

        # Release mode without CODESIGN_IDENTITY fails with Chinese instructions.
        env = self._env({'CODESIGN_IDENTITY': ''})
        missing = subprocess.run(
            ['/bin/sh', str(SIGN_APP_SH), '--app', str(fake_app)],
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertNotEqual(missing.returncode, 0)
        self.assertIn('CODESIGN_IDENTITY', missing.stderr)

        # Release mode with get-task-allow=true must be rejected before signing.
        bad_ent = self.tmp / 'bad.entitlements'
        with bad_ent.open('wb') as fh:
            plistlib.dump({'com.apple.security.get-task-allow': True}, fh)
        rejected = subprocess.run(
            [
                '/bin/sh',
                str(SIGN_APP_SH),
                '--app',
                str(fake_app),
                '--identity',
                'Developer ID Application: Test (TEAMID)',
                '--entitlements',
                str(bad_ent),
                '--dry-run',
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertNotEqual(rejected.returncode, 0)
        self.assertIn('get-task-allow', rejected.stderr)

    def test_notarize_app_dry_run_missing_creds_and_fake_pipeline(self):
        fake_app = self.tmp / 'NotaryTest.app'
        (fake_app / 'Contents' / 'MacOS').mkdir(parents=True)
        with (fake_app / 'Contents' / 'Info.plist').open('wb') as fh:
            plistlib.dump(
                {'CFBundleIdentifier': 'net.jofun.tatai', 'CFBundleExecutable': 'NotaryTest'},
                fh,
            )
        (fake_app / 'Contents' / 'MacOS' / 'NotaryTest').write_bytes(b'#!/bin/sh\nexit 0\n')

        clean_env = self._env({
            'NOTARY_KEYCHAIN_PROFILE': '',
            'APPLE_API_KEY_PATH': '',
            'APPLE_API_KEY_ID': '',
            'APPLE_API_ISSUER_ID': '',
            'APPLE_ID': '',
            'APPLE_TEAM_ID': '',
            'APPLE_APP_PASSWORD': '',
        })

        # 1. Missing credentials without --dry-run fails with clear Chinese guide.
        fail = subprocess.run(
            ['/bin/sh', str(NOTARIZE_APP_SH), '--app', str(fake_app), '--skip-codesign-check'],
            env=clean_env,
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertNotEqual(fail.returncode, 0)
        self.assertIn('NOTARY_KEYCHAIN_PROFILE', fail.stderr)
        self.assertIn('APPLE_API_KEY_PATH', fail.stderr)

        # 2. --dry-run succeeds and prints the full planned pipeline.
        dry = subprocess.run(
            ['/bin/sh', str(NOTARIZE_APP_SH), '--app', str(fake_app), '--skip-codesign-check', '--dry-run'],
            env=clean_env,
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(dry.returncode, 0, dry.stdout + dry.stderr)
        self.assertIn('ditto -c -k --keepParent', dry.stdout)
        self.assertIn('xcrun notarytool submit', dry.stdout)
        self.assertIn('xcrun stapler staple', dry.stdout)
        self.assertIn('spctl -a -vvv -t install', dry.stdout)

        # 3. Fake xcrun + spctl end-to-end execution verifies exact step sequence & real ditto zip creation.
        call_log = self.tmp / 'notary-calls.log'
        fake_xcrun = self.fake_bin / 'xcrun'
        fake_xcrun.write_text(
            f'#!/bin/sh\necho "xcrun $*" >> "{call_log}"\nexit 0\n',
            encoding='utf-8',
        )
        fake_xcrun.chmod(0o755)
        fake_spctl = self.fake_bin / 'spctl'
        fake_spctl.write_text(
            f'#!/bin/sh\necho "spctl $*" >> "{call_log}"\nexit 0\n',
            encoding='utf-8',
        )
        fake_spctl.chmod(0o755)

        run_ok = subprocess.run(
            [
                '/bin/sh',
                str(NOTARIZE_APP_SH),
                '--app',
                str(fake_app),
                '--keychain-profile',
                'tatai-test-profile',
                '--skip-codesign-check',
            ],
            env=clean_env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(run_ok.returncode, 0, run_ok.stdout + run_ok.stderr)
        lines = call_log.read_text(encoding='utf-8').splitlines()
        self.assertEqual(len(lines), 3)
        self.assertTrue(lines[0].startswith('xcrun notarytool submit '))
        self.assertIn('--keychain-profile tatai-test-profile', lines[0])
        self.assertIn('--wait', lines[0])
        self.assertTrue(lines[0].split()[3].endswith('.zip'))
        self.assertEqual(lines[1], f'xcrun stapler staple {fake_app}')
        self.assertEqual(lines[2], f'spctl -a -vvv -t install {fake_app}')

    def test_appcast_module_validation(self):
        mod = _load_appcast_module()
        with self.assertRaises(mod.AppcastError):
            mod.validate_cdn_base('http://insecure.example.cn/releases/')
        self.assertEqual(
            mod.validate_cdn_base('https://dl.example.cn/releases'),
            'https://dl.example.cn/releases/',
        )
        with self.assertRaises(mod.AppcastError):
            mod.build_release_entry(
                version='1.0.0',
                build='1',
                cdn_base='https://dl.example.cn/releases/',
                filename='Tatai.dmg',
                size=1024,
                sha256='a' * 64,
                require_ed_signature=True,
            )


if __name__ == '__main__':
    unittest.main()
