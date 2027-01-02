"""Tests for secure in-web file and folder preview (scripts/file_preview.py + server HTTP routes)."""
import http.client
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.parse import quote

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / 'scripts'))

import antigravity_sessions as agy_sessions
import antigravity_statusline
import claude_statusline
import cli_continuations
import confirmation_gate
import file_preview
import session_hosts
from tatai import paths
from tatai.core import board as core_board
from tatai.hosts.antigravity import app as antigravity_app
from tatai.web import handler as web_handler

PNG_BYTES = (
    b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01'
    b'\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0'
    b'\x00\x00\x03\x01\x01\x00\xc9\xfe\x92\xef\x00\x00\x00\x00IEND\xaeB`\x82'
)
SVG_BYTES = b'<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10"><rect width="10" height="10"/></svg>'
PDF_BYTES = b'%PDF-1.4\n1 0 obj\n<<>>\nendobj\n%%EOF\n'


class HtmlAssetShimTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which('node'), 'Node.js is required to execute the HTML asset shim')
    def test_scans_in_each_ready_state_and_requests_only_local_references(self):
        script = file_preview._HTML_ASSET_SHIM.removeprefix('<script>').removesuffix('</script>')
        check = subprocess.run(['node', '-e', r'''
const assert = require('node:assert/strict');
const vm = require('node:vm');
const script = require('node:fs').readFileSync(0, 'utf8');
const localPaths = ['figures/diagram.png', 'file:///work/diagram.png', 'FILE://localhost/work/diagram.png'];
const otherPaths = ['https://example.invalid/a.png', '//example.invalid/a.png', 'file://remote/work/diagram.png',
  'data:image/png;base64,AA==', 'blob:preview', '#image'];
for (const readyState of ['loading', 'interactive', 'complete']) {
  const requests = [];
  const listeners = new Map();
  const img = src => ({tagName: 'IMG', nodeType: 1, dataset: {}, getAttribute: () => src});
  const images = localPaths.concat(otherPaths).map(img);
  let onMutations, observedBody;
  const document = {readyState, body: {}, querySelectorAll: () => images,
    addEventListener: (type, callback) => listeners.set(type, callback)};
  vm.runInNewContext(script, {
    document,
    window: {addEventListener() {}, parent: {postMessage: message => requests.push(message.path)}},
    MutationObserver: class {
      constructor(callback) { onMutations = callback; }
      observe(body) { observedBody = body; }
    },
  });
  if (readyState === 'loading') {
    assert.equal(requests.length, 0);
    assert.equal(observedBody, undefined);
    listeners.get('DOMContentLoaded')();
  } else {
    assert.equal(listeners.has('DOMContentLoaded'), false);
  }
  assert.deepEqual(requests, localPaths);
  assert.equal(observedBody, document.body);
  onMutations([{addedNodes: [img('figures/dynamic.png')]}]);
  assert.deepEqual(requests, [...localPaths, 'figures/dynamic.png']);
}
'''], input=script, capture_output=True, text=True, timeout=10)
        self.assertEqual(check.returncode, 0, check.stderr)


class FilePreviewHttpTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.home = self.root / 'home'
        self.home.mkdir()
        self.data = self.root / 'data'
        self.data.mkdir()
        self.gemini = self.home / '.gemini'
        self.gemini.mkdir()
        self.workspace = self.home / 'cdProjects' / 'demo-app'
        self.workspace.mkdir(parents=True)
        self.native = '332da222-1111-4222-8333-444444444444'
        self.child_native = 'c9999999-1111-4222-8333-444444444444'

        patches = [
            patch.object(paths, 'DATA_DIR', self.data),
            patch.object(antigravity_app, 'ANTIGRAVITY_WAKE_ENABLED', False),
            patch.object(paths, 'CLAUDE_USAGE_PATH', self.data / 'claude-plan-usage.json'),
            patch.object(paths, 'ANTIGRAVITY_USAGE_PATH', self.data / 'antigravity-plan-usage.json'),
            patch.object(claude_statusline, 'trigger_background_sample', return_value=False),
            patch.object(antigravity_statusline, 'trigger_background_sample', return_value=False),
            patch.object(paths, 'READ_MARKERS_FILE', self.data / 'read-markers.json'),
            patch.object(paths, 'ARCHIVED_FILE', self.data / 'archived.json'),
            patch.object(paths, 'FOLLOWUP_REQUESTS_FILE', self.data / 'followup-requests.json'),
            patch.object(paths, 'CREATED_THREADS_FILE', self.data / 'created-threads.json'),
            patch.object(paths, 'UPLOADS_DIR', self.data / 'uploads'),
            patch.object(paths, 'DRAFTS_DIR', self.data / 'uploads/.drafts'),
            patch.object(session_hosts, 'DATA_DIR', self.data),
            patch.object(session_hosts, 'DB', self.data / 'session-hosts.sqlite3'),
            patch.object(confirmation_gate, 'DATA_DIR', self.data),
            patch.object(confirmation_gate, 'SETTINGS_FILE', self.data / 'confirmation-settings.json'),
            patch.object(confirmation_gate, 'PENDING_FILE', self.data / 'confirmation-pending.json'),
            patch.object(confirmation_gate, 'LOCK_FILE', self.data / '.confirmation.lock'),
            patch.object(agy_sessions, 'GEMINI_HOME', self.gemini),
            patch.object(Path, 'home', return_value=self.home),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

        self.board = core_board.Board(('127.0.0.1', 0), web_handler.Handler)
        self.port = self.board.server_address[1]
        p_port = patch.object(paths, 'PORT', self.port)
        p_port.start()
        self.addCleanup(p_port.stop)
        self.thread = threading.Thread(target=self.board.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True)
        self.thread.start()
        self.addCleanup(self.board.server_close)
        self.addCleanup(self.board.shutdown)

        self.sid = session_hosts.register('antigravity', self.native, str(self.workspace))
        with self.board.lock:
            self.board.sessions[self.sid] = {
                'session_id': self.sid,
                'provider': 'antigravity',
                'native_session_id': self.native,
                'cwd': str(self.workspace),
                'project_name': 'demo-app',
                'title': 'File Preview Session',
                'status': 'completed',
                'observed_by_board': True,
                'created_at': time.time(),
                'updated_at': time.time(),
                'last_activity_at': time.time(),
            }

    def get(self, path):
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
        try:
            conn.request('GET', path, headers={'Host': f'127.0.0.1:{self.port}'})
            resp = conn.getresponse()
            raw = resp.read()
            headers = {k.lower(): v for k, v in resp.getheaders()}
            ct = headers.get('content-type', '')
            body = json.loads(raw) if 'application/json' in ct else raw
            return resp.status, headers, body
        finally:
            conn.close()

    def test_resolves_file_uri_anchors_relative_bare_cli_brain_artifacts_dirs_and_raw_files(self):
        # 1) Code file via file://...#L10-L20
        code_file = self.workspace / 'src' / 'app.py'
        code_file.parent.mkdir(parents=True)
        code_file.write_text('\n'.join(f'line_{i} = {i}' for i in range(1, 31)) + '\n', encoding='utf-8')
        uri = f'file://{code_file}#L10-L20'
        st, _, data = self.get(f'/api/sessions/{self.sid}/file?path={quote(uri, safe="")}')
        self.assertEqual(st, 200, data)
        self.assertEqual(data['kind'], 'text')
        self.assertEqual(data['language'], 'python')
        self.assertEqual(data['line_start'], 10)
        self.assertEqual(data['line_end'], 20)
        self.assertEqual(data['total_lines'], 30)
        self.assertIn('line_15 = 15', data['content'])
        self.assertIn('/file-raw?path=', data['raw_url'])
        st, _, raw_code = self.get(data['raw_url'])
        self.assertEqual(st, 200)
        self.assertIn(b'line_30 = 30', raw_code)

        # 2) Workspace-relative markdown path docs/foo.md
        md_file = self.workspace / 'docs' / 'foo.md'
        md_file.parent.mkdir(parents=True)
        md_file.write_text('# Design Doc\n\nSee ![shot](../research/shots/01-cover.png)\n', encoding='utf-8')
        st, _, data = self.get(f'/api/sessions/{self.sid}/file?path={quote("docs/foo.md", safe="")}')
        self.assertEqual(st, 200, data)
        self.assertEqual(data['kind'], 'markdown')
        self.assertEqual(data['name'], 'foo.md')
        self.assertEqual(data['dir'], str(md_file.parent))
        self.assertFalse(data['truncated'])
        self.assertIn('# Design Doc', data['content'])
        self.assertIn('/file-raw?path=', data['raw_url'])
        st, _, raw_md = self.get(data['raw_url'])
        self.assertEqual(st, 200)
        self.assertIn(b'# Design Doc', raw_md)

        # 3) Bare CLI filename nested under research/shots/01-cover.png (newest mtime wins)
        older = self.workspace / 'archive' / '01-cover.png'
        older.parent.mkdir(parents=True)
        older.write_bytes(PNG_BYTES)
        os.utime(older, (1000, 1000))

        newer = self.workspace / 'research' / 'shots' / '01-cover.png'
        newer.parent.mkdir(parents=True)
        newer.write_bytes(PNG_BYTES)
        os.utime(newer, (2000, 2000))

        st, _, data = self.get(f'/api/sessions/{self.sid}/file?path={quote("01-cover.png", safe="")}')
        self.assertEqual(st, 200, data)
        self.assertEqual(data['kind'], 'image')
        self.assertEqual(data['path'], str(newer))
        self.assertIn('/file-raw?path=', data['raw_url'])

        # Verify raw image bytes via file-raw
        st, hdrs, raw = self.get(data['raw_url'])
        self.assertEqual(st, 200)
        self.assertEqual(hdrs['content-type'], 'image/png')
        self.assertEqual(raw, PNG_BYTES)

        # Relative image resolved via `base` param from docs/foo.md
        st, hdrs, raw = self.get(
            f'/api/sessions/{self.sid}/file-raw?path={quote("../research/shots/01-cover.png", safe="")}'
            f'&base={quote(str(md_file.parent), safe="")}'
        )
        self.assertEqual(st, 200)
        self.assertEqual(raw, PNG_BYTES)

        # 4) Antigravity brain artifact & child CLI brain artifact
        brain_dir = self.gemini / 'antigravity' / 'brain' / self.native
        shots_dir = brain_dir / 'shots'
        shots_dir.mkdir(parents=True)
        artifact = brain_dir / 'm1-ui-verification.md'
        artifact.write_text('# M1 Verification\n\n````carousel\n![Home](shots/01-home.png)\n````\n', encoding='utf-8')
        (shots_dir / '01-home.png').write_bytes(PNG_BYTES)
        (shots_dir / '02-detail.svg').write_bytes(SVG_BYTES)
        (shots_dir / '.hidden').write_text('ignore', encoding='utf-8')
        (shots_dir / 'secret.pem').write_text('PRIVATE', encoding='utf-8')

        st, _, data = self.get(f'/api/sessions/{self.sid}/file?path={quote(str(artifact), safe="")}')
        self.assertEqual(st, 200, data)
        self.assertEqual(data['kind'], 'markdown')
        self.assertEqual(data['path'], str(artifact))

        # Bare filename lookup also finds Antigravity brain artifact!
        st, _, data = self.get(f'/api/sessions/{self.sid}/file?path={quote("m1-ui-verification.md", safe="")}')
        self.assertEqual(st, 200, data)
        self.assertEqual(data['path'], str(artifact))

        # Child CLI continuation brain dir is also allowed
        cli_continuations.bind_child(self.sid, 'antigravity', self.child_native, mode='handoff', cwd=str(self.workspace))
        child_brain = self.gemini / 'antigravity-cli' / 'brain' / self.child_native
        child_brain.mkdir(parents=True)
        child_doc = child_brain / 'cli-summary.md'
        child_doc.write_text('# CLI Summary\n', encoding='utf-8')
        st, _, data = self.get(f'/api/sessions/{self.sid}/file?path={quote("cli-summary.md", safe="")}')
        self.assertEqual(st, 200, data)
        self.assertEqual(data['path'], str(child_doc))

        # 5) Directory listing of shots/ hides dotfiles & .pem, exposes image raw_urls
        st, _, dir_data = self.get(f'/api/sessions/{self.sid}/file?path={quote(str(shots_dir), safe="")}')
        self.assertEqual(st, 200, dir_data)
        self.assertEqual(dir_data['kind'], 'directory')
        names = [e['name'] for e in dir_data['entries']]
        self.assertEqual(names, ['01-home.png', '02-detail.svg'])
        self.assertTrue(dir_data['entries'][0]['is_image'])
        self.assertIsNotNone(dir_data['entries'][0]['raw_url'])

        # SVG served with sandbox CSP so inline scripts can never run
        st, hdrs, raw_svg = self.get(dir_data['entries'][1]['raw_url'])
        self.assertEqual(st, 200)
        self.assertEqual(hdrs['content-type'], 'image/svg+xml')
        self.assertIn("default-src 'none'", hdrs.get('content-security-policy', ''))
        self.assertIn('sandbox', hdrs.get('content-security-policy', ''))
        self.assertEqual(raw_svg, SVG_BYTES)

        # 6) PDF and Binary handling + download=1 header
        pdf_file = self.workspace / 'report.pdf'
        pdf_file.write_bytes(PDF_BYTES)
        st, _, pdf_data = self.get(f'/api/sessions/{self.sid}/file?path={quote("report.pdf", safe="")}')
        self.assertEqual(st, 200)
        self.assertEqual(pdf_data['kind'], 'pdf')
        st, hdrs, raw_pdf = self.get(pdf_data['raw_url'])
        self.assertEqual(st, 200)
        self.assertEqual(hdrs['content-type'], 'application/pdf')
        self.assertEqual(raw_pdf, PDF_BYTES)

        bin_file = self.workspace / 'blob.bin'
        bin_file.write_bytes(b'\x00\x01\x02\x03binary')
        st, _, bin_data = self.get(f'/api/sessions/{self.sid}/file?path={quote("blob.bin", safe="")}')
        self.assertEqual(st, 200)
        self.assertEqual(bin_data['kind'], 'binary')
        st, hdrs, raw_bin = self.get(bin_data['download_url'])
        self.assertEqual(st, 200)
        self.assertIn('attachment;', hdrs.get('content-disposition', ''))
        self.assertEqual(raw_bin, b'\x00\x01\x02\x03binary')

    def test_security_blocks_sensitive_files_credentials_symlinks_and_path_traversal_with_403(self):
        # Create sensitive targets in workspace & home
        env_file = self.workspace / '.env'
        env_file.write_text('API_KEY=secret\n', encoding='utf-8')
        env_local = self.workspace / '.env.local'
        env_local.write_text('DB_PASS=secret\n', encoding='utf-8')
        pem_file = self.workspace / 'cert.pem'
        pem_file.write_text('PRIVATE KEY', encoding='utf-8')

        ssh_dir = self.home / '.ssh'
        ssh_dir.mkdir(parents=True)
        id_rsa = ssh_dir / 'id_rsa'
        id_rsa.write_text('OPENSSH PRIVATE KEY', encoding='utf-8')
        (ssh_dir / 'config').write_text('Host *\n', encoding='utf-8')

        creds = self.home / '.local-credentials'
        creds.write_text('secret=1\n', encoding='utf-8')

        token_file = self.data / 'token'
        token_file.write_text('board-secret-token', encoding='utf-8')
        tunnel_key = self.data / 'tunnel-ed25519'
        tunnel_key.write_text('tunnel-key', encoding='utf-8')

        session_secret = self.data / 'session-secret'
        session_secret.write_text('a' * 64, encoding='utf-8')
        (self.workspace / 'session-link.txt').symlink_to(session_secret)

        # Symlink inside workspace escaping to ~/.ssh/id_rsa
        escape_link = self.workspace / 'innocent.txt'
        escape_link.symlink_to(id_rsa)

        blocked_refs = [
            '.env',
            '.env.local',
            str(env_file),
            str(pem_file),
            '~/.ssh/id_rsa',
            str(id_rsa),
            '~/.local-credentials',
            str(creds),
            str(token_file),
            str(session_secret),
            'session-link.txt',
            str(tunnel_key),
            'innocent.txt',
            '../../.ssh/config',
            '../../../etc/passwd',
            '/etc/hosts',
        ]
        for ref in blocked_refs:
            st, _, body = self.get(f'/api/sessions/{self.sid}/file?path={quote(ref, safe="")}')
            self.assertEqual(st, 403, f'/file should block {ref!r} with 403, got {st}: {body}')
            st_raw, _, body_raw = self.get(f'/api/sessions/{self.sid}/file-raw?path={quote(ref, safe="")}')
            self.assertEqual(st_raw, 403, f'/file-raw should block {ref!r} with 403, got {st_raw}: {body_raw}')

        # Direct allowlist check: patched paths.DATA_DIR secrets are denied even without explicit data_dir
        self.assertFalse(file_preview.is_allowed_preview_path(
            token_file,
            allowed_roots=[self.data],
            home=self.home,
        ))
        self.assertFalse(file_preview.is_allowed_preview_path(
            tunnel_key,
            allowed_roots=[self.data],
            home=self.home,
        ))

        # Direct allowlist check: current user's custom folders/files under $HOME are allowed,
        # while other users' homes, system dirs, and privacy/credential denylists are blocked.
        fake_home = Path('/Users/alice')
        self.assertTrue(file_preview.is_allowed_preview_path(
            fake_home / 'v2rayN-jp-configs' / 'v2rayN-mac-jp-antigravity-v3.json',
            allowed_roots=[fake_home / 'cdProjects' / 'demo'],
            home=fake_home,
        ))
        self.assertTrue(file_preview.is_allowed_preview_path(
            fake_home / 'private-notes.txt',
            allowed_roots=[fake_home / 'cdProjects' / 'demo'],
            home=fake_home,
        ))
        self.assertTrue(file_preview.is_allowed_preview_path(
            fake_home / 'Documents' / 'spec.md',
            allowed_roots=[fake_home / 'cdProjects' / 'demo'],
            home=fake_home,
        ))
        self.assertTrue(file_preview.is_allowed_preview_path(
            fake_home / '.gemini' / 'config' / 'skills' / 'demo' / 'SKILL.md',
            allowed_roots=[fake_home / 'cdProjects' / 'demo'],
            home=fake_home,
        ))
        self.assertTrue(file_preview.is_allowed_preview_path(
            fake_home / '.claude' / 'CLAUDE.md',
            allowed_roots=[fake_home / 'cdProjects' / 'demo'],
            home=fake_home,
        ))
        self.assertTrue(file_preview.is_allowed_preview_path(
            fake_home / 'Library' / 'Logs' / 'app.log',
            allowed_roots=[fake_home / 'cdProjects' / 'demo'],
            home=fake_home,
        ))
        for denied_path in (
            Path('/Users/otheruser/notes.txt'),
            Path('/Users/alice2/notes.txt'),
            Path('/etc/hosts'),
            Path('/System/Library/CoreServices/SystemVersion.plist'),
            Path('/Library/Preferences/com.apple.loginwindow.plist'),
            fake_home / '.zsh_history',
            fake_home / '.docker' / 'config.json',
            fake_home / '.Docker' / 'Config.json',
            fake_home / 'Library' / 'Safari' / 'Bookmarks.plist',
            fake_home / 'library' / 'SAFARI' / 'Bookmarks.plist',
            fake_home / 'Library' / 'Messages' / 'chat.db',
            fake_home / 'Library' / 'Mail' / 'V10' / 'Envelope',
            fake_home / 'Library' / 'Accounts' / 'Accounts4.sqlite',
            fake_home / 'Library' / 'IdentityServices' / 'ids.db',
            fake_home / 'Library' / 'Application Support' / 'Google' / 'Chrome' / 'Default' / 'Login Data',
            fake_home / 'Library' / 'Application Support' / 'Firefox' / 'Profiles' / 'default' / 'logins.json',
            fake_home / 'Library' / 'Application Support' / 'Arc' / 'User Data' / 'Default' / 'History',
        ):
            self.assertFalse(
                file_preview.is_allowed_preview_path(
                    denied_path,
                    allowed_roots=[fake_home / 'cdProjects' / 'demo'],
                    home=fake_home,
                ),
                f'expected {denied_path} to be denied',
            )

        # Malicious `base` pointing to ~/.ssh must also return 403
        st_base, _, _ = self.get(
            f'/api/sessions/{self.sid}/file?path=config&base={quote(str(ssh_dir), safe="")}'
        )
        self.assertEqual(st_base, 403)

        # Missing regular file in allowed dir returns 404 (not 403)
        st_404, _, _ = self.get(f'/api/sessions/{self.sid}/file?path={quote("does-not-exist.md", safe="")}')
        self.assertEqual(st_404, 404)

    def test_allows_custom_home_folders_skills_and_scoped_relative_parent(self):
        # Custom folder directly under ~/ (exact user bug report case)
        cfg_dir = self.home / 'v2rayN-jp-configs'
        cfg_docs = cfg_dir / 'docs'
        cfg_docs.mkdir(parents=True)
        cfg_file = cfg_dir / 'v2rayN-mac-jp-antigravity-v3.json'
        cfg_file.write_text('{"outbounds": [{"tag": "jp-v3"}]}\n', encoding='utf-8')
        (cfg_dir / '.env').write_text('SECRET=1\n', encoding='utf-8')
        (cfg_dir / 'priv.pem').write_text('PRIVATE', encoding='utf-8')

        # Verify allowance comes from home_path itself in safe_user_prefixes (not tempdir /var/folders)
        temp_roots = {Path('/tmp').resolve(), Path('/private/tmp').resolve(), Path('/var/folders').resolve()}
        home_only_prefixes = [p for p in file_preview.safe_user_prefixes(home=self.home) if p not in temp_roots]
        self.assertIn(self.home.resolve(), home_only_prefixes)
        resolved_cfg, _, _ = file_preview.resolve_preview_path(
            str(cfg_file),
            {'cwd': str(self.workspace), 'native_session_id': self.native},
            home=self.home,
            data_dir=self.data,
            safe_prefixes=home_only_prefixes,
        )
        self.assertEqual(resolved_cfg, cfg_file.resolve())

        for ref in (
            str(cfg_file),
            '~/v2rayN-jp-configs/v2rayN-mac-jp-antigravity-v3.json',
            f'file://{cfg_file}',
        ):
            st, _, data = self.get(f'/api/sessions/{self.sid}/file?path={quote(ref, safe="")}')
            self.assertEqual(st, 200, f'expected 200 for {ref!r}, got {st}: {data}')
            self.assertEqual(data['kind'], 'text')
            self.assertEqual(data['language'], 'json')
            self.assertIn('jp-v3', data['content'])

        # Directory listing on ~/v2rayN-jp-configs works and filters sensitive entries
        st, _, dir_data = self.get(f'/api/sessions/{self.sid}/file?path={quote(str(cfg_dir), safe="")}')
        self.assertEqual(st, 200, dir_data)
        self.assertEqual(dir_data['kind'], 'directory')
        names = [e['name'] for e in dir_data['entries']]
        self.assertIn('v2rayN-mac-jp-antigravity-v3.json', names)
        self.assertIn('docs', names)
        self.assertNotIn('.env', names)
        self.assertNotIn('priv.pem', names)

        # Relative `..` within the same top-level folder under ~/ is allowed
        st, _, rel_data = self.get(
            f'/api/sessions/{self.sid}/file?path={quote("../v2rayN-mac-jp-antigravity-v3.json", safe="")}'
            f'&base={quote(str(cfg_docs), safe="")}'
        )
        self.assertEqual(st, 200, rel_data)
        self.assertEqual(rel_data['kind'], 'text')
        self.assertEqual(rel_data['language'], 'json')

        # Files under ~/.gemini/config/skills/demo/SKILL.md, ~/.claude, and ~/Library/Logs preview cleanly
        skill_md = self.gemini / 'config' / 'skills' / 'demo' / 'SKILL.md'
        skill_md.parent.mkdir(parents=True)
        skill_md.write_text('# Demo Skill\n', encoding='utf-8')
        st, _, skill_data = self.get(f'/api/sessions/{self.sid}/file?path={quote("~/.gemini/config/skills/demo/SKILL.md", safe="")}')
        self.assertEqual(st, 200, skill_data)
        self.assertEqual(skill_data['kind'], 'markdown')
        self.assertIn('# Demo Skill', skill_data['content'])

        claude_md = self.home / '.claude' / 'CLAUDE.md'
        claude_md.parent.mkdir(parents=True)
        claude_md.write_text('# Claude Notes\n', encoding='utf-8')
        st, _, claude_data = self.get(f'/api/sessions/{self.sid}/file?path={quote(str(claude_md), safe="")}')
        self.assertEqual(st, 200, claude_data)
        self.assertEqual(claude_data['kind'], 'markdown')

        lib_log = self.home / 'Library' / 'Logs' / 'demo.log'
        lib_log.parent.mkdir(parents=True)
        lib_log.write_text('ok line\n', encoding='utf-8')
        st, _, log_data = self.get(f'/api/sessions/{self.sid}/file?path={quote(str(lib_log), safe="")}')
        self.assertEqual(st, 200, log_data)
        self.assertEqual(log_data['kind'], 'text')

    def test_hardened_denylist_relative_escape_and_fifo_nonblocking(self):
        docs_dir = self.home / 'Documents'
        docs_dir.mkdir(parents=True)
        (docs_dir / 'outside-secret.txt').write_text('OUTSIDE', encoding='utf-8')

        cfg_docs = self.home / 'v2rayN-jp-configs' / 'docs'
        cfg_docs.mkdir(parents=True)

        # Shell histories & docker auth config
        history_files = [
            self.home / '.zsh_history',
            self.home / '.bash_history',
            self.home / '.sh_history',
            self.home / '.python_history',
            self.home / '.psql_history',
            self.home / '.mysql_history',
        ]
        for hf in history_files:
            hf.write_text('export SECRET=1\n', encoding='utf-8')

        docker_cfg = self.home / '.docker' / 'config.json'
        docker_cfg.parent.mkdir(parents=True)
        docker_cfg.write_text('{"auths": {}}\n', encoding='utf-8')

        # macOS privacy vaults under ~/Library
        privacy_files = [
            self.home / 'Library' / 'Mail' / 'V10' / 'Envelope',
            self.home / 'Library' / 'Messages' / 'chat.db',
            self.home / 'Library' / 'Safari' / 'Bookmarks.plist',
            self.home / 'Library' / 'Accounts' / 'Accounts4.sqlite',
            self.home / 'Library' / 'IdentityServices' / 'ids.db',
            self.home / 'Library' / 'Application Support' / 'Google' / 'Chrome' / 'Default' / 'Login Data',
            self.home / 'Library' / 'Application Support' / 'Firefox' / 'Profiles' / 'p1' / 'logins.json',
            self.home / 'Library' / 'Application Support' / 'Arc' / 'User Data' / 'Default' / 'History',
        ]
        for pf in privacy_files:
            pf.parent.mkdir(parents=True, exist_ok=True)
            pf.write_text('PRIVATE', encoding='utf-8')

        # Board secrets & relay files
        relay_dir = self.data / 'relay'
        relay_dir.mkdir(parents=True)
        board_secrets = [
            self.data / 'connector-token',
            self.data / 'feishu-secret.json',
            self.data / 'feishu-oauth.json',
            self.data / 'remote-settings.json',
            self.data / 'auth-settings.json',
            self.data / 'permissions.json',
            self.data / 'approvals.json',
            self.data / 'board-state.sqlite3',
            relay_dir / 'devices.json',
        ]
        for bs in board_secrets:
            bs.write_text('SECRET', encoding='utf-8')

        blocked_refs = (
            [str(p) for p in history_files]
            + ['~/.zsh_history', '~/.docker/config.json', str(docker_cfg)]
            + [str(p) for p in privacy_files]
            + [str(self.home / 'Library' / 'Safari'), str(self.home / 'Library' / 'Messages')]
            + [str(p) for p in board_secrets]
            + [
                '/Users/otheruser/notes.txt',
                '/etc/hosts',
                '../../Documents/outside-secret.txt',
                '%2e%2e/%2e%2e/Documents/outside-secret.txt',
                '%2e%2e%2f%2e%2e%2fDocuments%2foutside-secret.txt',
            ]
        )
        for ref in blocked_refs:
            st, _, body = self.get(f'/api/sessions/{self.sid}/file?path={quote(ref, safe="")}')
            self.assertEqual(st, 403, f'/file should block {ref!r} with 403, got {st}: {body}')
            st_raw, _, body_raw = self.get(f'/api/sessions/{self.sid}/file-raw?path={quote(ref, safe="")}')
            self.assertEqual(st_raw, 403, f'/file-raw should block {ref!r} with 403, got {st_raw}: {body_raw}')

        # Relative `..` jumping across unrelated top-level folders under ~/ via `base` stays blocked
        for base_dir in (self.workspace, cfg_docs):
            st, _, body = self.get(
                f'/api/sessions/{self.sid}/file?path={quote("../../Documents/outside-secret.txt", safe="")}'
                f'&base={quote(str(base_dir), safe="")}'
            )
            self.assertEqual(st, 403, f'base={base_dir} traversal should be 403, got {st}: {body}')

        # FIFO named pipe inside workspace must return 403 immediately (never hang!)
        fifo_path = self.workspace / 'hang.pipe'
        os.mkfifo(str(fifo_path))
        t0 = time.monotonic()
        st_fifo, _, _ = self.get(f'/api/sessions/{self.sid}/file?path=hang.pipe')
        st_fifo_raw, _, _ = self.get(f'/api/sessions/{self.sid}/file-raw?path=hang.pipe')
        elapsed = time.monotonic() - t0
        self.assertEqual(st_fifo, 403)
        self.assertEqual(st_fifo_raw, 403)
        self.assertLess(elapsed, 1.5, 'FIFO preview blocked server thread')

        st_dir, _, dir_data = self.get(f'/api/sessions/{self.sid}/file?path={quote(str(self.workspace), safe="")}')
        self.assertEqual(st_dir, 200)
        self.assertNotIn('hang.pipe', [e['name'] for e in dir_data['entries']])

    def test_html_keeps_large_subdirectory_image_for_authorized_raw_preview(self):
        report = self.workspace / 'reports' / 'index.html'
        relative_image = 'figures/diagram 01.png'
        image = report.parent / relative_image
        image.parent.mkdir(parents=True)
        content = PNG_BYTES.ljust(file_preview.MAX_HTML_ASSET_BYTES + 100, b'\0')
        image.write_bytes(content)
        report.write_text(f'<html><head></head><body><img src="{relative_image}"></body></html>', encoding='utf-8')

        status, _, meta = self.get(f'/api/sessions/{self.sid}/file?path={quote(str(report), safe="")}')
        self.assertEqual(status, 200, meta)
        self.assertIn(file_preview._HTML_ASSET_SHIM, meta['bundled_html'])
        self.assertIn(f'src="{relative_image}"', meta['bundled_html'])
        for path in (relative_image, image.as_uri(), image.as_uri().replace('file:///', 'file://localhost/', 1)):
            with self.subTest(path=path):
                status, headers, raw = self.get(
                    f'/api/sessions/{self.sid}/file-raw?path={quote(path, safe="")}'
                    f'&base={quote(str(report.parent), safe="")}'
                )
                self.assertEqual(status, 200)
                self.assertEqual(headers['content-type'], 'image/png')
                self.assertEqual(raw, content)

    def test_codex_visualizations_allowed_while_host_auth_credentials_blocked(self):
        vis_file = (
            self.home / '.codex' / 'visualizations' / '2026' / '11' / '19'
            / '01a1f2a9-6aa5-7902-bb70-677d87bff29d' / 'recipe-cover-comparison.html'
        )
        vis_file.parent.mkdir(parents=True)
        vis_html = b'<section><h3>Comparison</h3><img src="data:image/png;base64,AA=="></section>'
        vis_file.write_bytes(vis_html)

        codex_auth = self.home / '.codex' / 'auth.json'
        codex_auth.write_text('{"tokens": {"access_token": "secret"}}\n', encoding='utf-8')
        claude_creds = self.home / '.claude' / '.credentials.json'
        claude_creds.parent.mkdir(parents=True, exist_ok=True)
        claude_creds.write_text('{"claudeAiOauth": {"accessToken": "secret"}}\n', encoding='utf-8')

        st_meta, _, meta = self.get(f'/api/sessions/{self.sid}/file?path={quote(str(vis_file), safe="")}')
        self.assertEqual(st_meta, 200, meta)
        self.assertEqual(meta['kind'], 'html')
        self.assertIn('bundled_html', meta)

        st_raw, hdrs_raw, raw = self.get(f'/api/sessions/{self.sid}/file-raw?path={quote(str(vis_file), safe="")}')
        self.assertEqual(st_raw, 200, raw)
        self.assertEqual(raw, vis_html)
        self.assertEqual(hdrs_raw.get('content-type'), 'application/octet-stream')
        self.assertIn('sandbox', hdrs_raw.get('content-security-policy', ''))

        for blocked in (str(codex_auth), '~/.codex/auth.json', str(claude_creds), '~/.claude/.credentials.json'):
            st, _, body = self.get(f'/api/sessions/{self.sid}/file?path={quote(blocked, safe="")}')
            self.assertEqual(st, 403, f'/file should block {blocked!r} with 403, got {st}: {body}')
            st_r, _, body_r = self.get(f'/api/sessions/{self.sid}/file-raw?path={quote(blocked, safe="")}')
            self.assertEqual(st_r, 403, f'/file-raw should block {blocked!r} with 403, got {st_r}: {body_r}')

    def test_resolves_enclosing_git_repo_root_and_deep_bare_search_while_blocking_home_root_and_secrets(self):
        # Real-world scenario: session cwd is in a nested subdirectory of a Git repo,
        # while Claude writes screenshots under a sibling repo-root-relative folder.
        repo = self.home / 'cdProjects' / 'jofun-eat'
        (repo / '.git').mkdir(parents=True)
        sub_cwd = repo / 'research' / '2026-11-21'
        sub_cwd.mkdir(parents=True)

        shots = repo / 'research' / '2026-11-25' / 'eat-me-tab-demo' / 'shots'
        shots.mkdir(parents=True)
        shot_names = [
            'd01-chef-me.png',
            'd02-chef-me-scrolled.png',
            'd03-member-me.png',
            'd04-member-me-scrolled.png',
            'd05-solo-me.png',
            'd06-solo-me-scrolled.png',
        ]
        for name in shot_names:
            (shots / name).write_bytes(PNG_BYTES)

        # 6 subdirectories deep under repo root (tests WALK_MAX_DEPTH = 6)
        deep_file = repo / 'a' / 'b' / 'c' / 'd' / 'e' / 'f' / 'deep-shot.png'
        deep_file.parent.mkdir(parents=True)
        deep_file.write_bytes(PNG_BYTES)

        # Sensitive files inside repo & outside under $HOME
        (repo / '.env').write_text('SECRET=1\n', encoding='utf-8')
        ssh_dir = self.home / '.ssh'
        ssh_dir.mkdir(parents=True, exist_ok=True)
        (ssh_dir / 'id_rsa').write_text('PRIVATE', encoding='utf-8')
        docs_dir = self.home / 'Documents'
        docs_dir.mkdir(parents=True, exist_ok=True)
        (docs_dir / 'outside.txt').write_text('OUTSIDE', encoding='utf-8')

        sub_native = '342fc12a-eab2-5916-8296-fc15724443f6'
        sub_sid = session_hosts.register('claude', sub_native, str(sub_cwd))
        with self.board.lock:
            self.board.sessions[sub_sid] = {
                'session_id': sub_sid,
                'provider': 'claude',
                'native_session_id': sub_native,
                'cwd': str(sub_cwd),
                'project_name': '2026-11-21',
                'title': 'eat · 审查亲友点菜功能的表现',
                'status': 'completed',
                'observed_by_board': True,
                'created_at': time.time(),
                'updated_at': time.time(),
                'last_activity_at': time.time(),
            }

        # 1) session_roots discovers project_root right after cwd
        roots = file_preview.session_roots({'cwd': str(sub_cwd)}, home=self.home)
        self.assertEqual(roots['cwd'], sub_cwd.resolve())
        self.assertEqual(roots['project_root'], repo.resolve())
        self.assertEqual(roots['allowed_roots'][:2], [sub_cwd.resolve(), repo.resolve()])

        # 2) Relative directory path from repo root resolves cleanly (directory gallery)
        rel_dir = 'research/2026-11-25/eat-me-tab-demo/shots/'
        st, _, dir_data = self.get(f'/api/sessions/{sub_sid}/file?path={quote(rel_dir, safe="")}')
        self.assertEqual(st, 200, dir_data)
        self.assertEqual(dir_data['kind'], 'directory')
        self.assertEqual([e['name'] for e in dir_data['entries']], shot_names)

        # 3) Repo-relative image path via /file-raw returns exact PNG bytes
        rel_img = 'research/2026-11-25/eat-me-tab-demo/shots/d01-chef-me.png'
        st, hdrs, raw = self.get(f'/api/sessions/{sub_sid}/file-raw?path={quote(rel_img, safe="")}')
        self.assertEqual(st, 200)
        self.assertEqual(hdrs['content-type'], 'image/png')
        self.assertEqual(raw, PNG_BYTES)

        # 4) Bare filename resolves via repo-root bounded walk (5 levels deep and 6 subdirs deep)
        st, _, img_data = self.get(f'/api/sessions/{sub_sid}/file?path={quote("d01-chef-me.png", safe="")}')
        self.assertEqual(st, 200, img_data)
        self.assertEqual(img_data['kind'], 'image')
        self.assertEqual(img_data['path'], str((shots / 'd01-chef-me.png').resolve()))

        st, _, raw_bare = self.get(f'/api/sessions/{sub_sid}/file-raw?path={quote("d01-chef-me.png", safe="")}')
        self.assertEqual(st, 200)
        self.assertEqual(raw_bare, PNG_BYTES)

        st, _, deep_data = self.get(f'/api/sessions/{sub_sid}/file?path={quote("deep-shot.png", safe="")}')
        self.assertEqual(st, 200, deep_data)
        self.assertEqual(deep_data['path'], str(deep_file.resolve()))

        # 5) Relative `base` resolves locally against session/repo roots
        resolved_rel_base, _, _ = file_preview.resolve_preview_path(
            'd02-chef-me-scrolled.png',
            {'cwd': str(sub_cwd)},
            base=rel_dir,
            home=self.home,
            data_dir=self.data,
        )
        self.assertEqual(resolved_rel_base, (shots / 'd02-chef-me-scrolled.png').resolve())

        # 6) Git worktree (.git as a regular file) is also recognized as a repo root
        wt_repo = self.home / 'cdProjects' / 'jofun-wt'
        wt_sub = wt_repo / 'research' / 'day1'
        wt_sub.mkdir(parents=True)
        (wt_repo / '.git').write_text('gitdir: /tmp/worktrees/jofun-wt\n', encoding='utf-8')
        wt_roots = file_preview.session_roots({'cwd': str(wt_sub)}, home=self.home)
        self.assertEqual(wt_roots['project_root'], wt_repo.resolve())

        # 7) Security: $HOME itself is NEVER treated as a repo root even if ~/.git exists!
        (self.home / '.git').mkdir(exist_ok=True)
        notes_dir = self.home / 'Documents' / 'notes'
        notes_dir.mkdir(parents=True, exist_ok=True)
        home_roots = file_preview.session_roots({'cwd': str(notes_dir)}, home=self.home)
        self.assertIsNone(home_roots['project_root'])

        # 8) Security: .env, .ssh, and escaping outside repo remain 403 denied
        for blocked in ('.env', '../../.env', '../../../../.ssh/id_rsa', '../../../../Documents/outside.txt'):
            st, _, body = self.get(f'/api/sessions/{sub_sid}/file?path={quote(blocked, safe="")}')
            self.assertEqual(st, 403, f'expected 403 for {blocked!r}, got {st}: {body}')
            st_r, _, body_r = self.get(f'/api/sessions/{sub_sid}/file-raw?path={quote(blocked, safe="")}')
            self.assertEqual(st_r, 403, f'expected 403 on file-raw for {blocked!r}, got {st_r}: {body_r}')

    def test_home_root_parent_dir_file_tilde_uri_and_custom_folder_cwd_parent_resolution(self):
        # Populate ~/ with custom folders, ordinary files, and sensitive files
        cfg_dir = self.home / 'v2rayN-jp-configs'
        cfg_docs = cfg_dir / 'docs'
        cfg_docs.mkdir(parents=True)
        cfg_file = cfg_dir / 'v2rayN-mac-jp-antigravity-v3.json'
        cfg_file.write_text('{"tag": "jp-v3"}\n{"line": 2}\n', encoding='utf-8')
        (cfg_docs / 'readme.md').write_text('# Docs\n', encoding='utf-8')
        home_note = self.home / 'notes.txt'
        home_note.write_text('plain home note\n', encoding='utf-8')

        # Sensitive items in ~/ that must never appear in ~/ listing
        (self.home / '.env').write_text('SECRET=1\n', encoding='utf-8')
        (self.home / '.zsh_history').write_text('secret cmd\n', encoding='utf-8')
        (self.home / '.local-credentials').write_text('token=1\n', encoding='utf-8')
        (self.home / 'priv.pem').write_text('PRIVATE KEY\n', encoding='utf-8')
        ssh_dir = self.home / '.ssh'
        ssh_dir.mkdir(parents=True, exist_ok=True)
        (ssh_dir / 'id_rsa').write_text('PRIVATE', encoding='utf-8')

        docs_outside = self.home / 'Documents'
        docs_outside.mkdir(parents=True, exist_ok=True)
        (docs_outside / 'outside.txt').write_text('OUTSIDE', encoding='utf-8')

        # 1) Previewing '~' and '~/' returns 200 directory with parent_dir=None and filters sensitive items
        for home_ref in ('~', '~/'):
            st, _, data = self.get(f'/api/sessions/{self.sid}/file?path={quote(home_ref, safe="")}')
            self.assertEqual(st, 200, f'{home_ref!r} should return 200, got {st}: {data}')
            self.assertEqual(data['kind'], 'directory')
            self.assertEqual(data['path'], str(self.home.resolve()))
            self.assertIsNone(data['parent_dir'], f'{home_ref!r} must stop cleanly with parent_dir=None')
            names = [e['name'] for e in data['entries']]
            self.assertIn('v2rayN-jp-configs', names)
            self.assertIn('notes.txt', names)
            for forbidden in ('.env', '.ssh', '.zsh_history', '.local-credentials', 'priv.pem'):
                self.assertNotIn(forbidden, names)

        # 2) Subfolder directory payloads expose parent_dir walking cleanly up to ~/
        st_cfg, _, cfg_dir_data = self.get(f'/api/sessions/{self.sid}/file?path={quote("~/v2rayN-jp-configs", safe="")}')
        self.assertEqual(st_cfg, 200, cfg_dir_data)
        self.assertEqual(cfg_dir_data['parent_dir'], str(self.home.resolve()))

        st_docs, _, docs_dir_data = self.get(f'/api/sessions/{self.sid}/file?path={quote("~/v2rayN-jp-configs/docs", safe="")}')
        self.assertEqual(st_docs, 200, docs_dir_data)
        self.assertEqual(docs_dir_data['parent_dir'], str(cfg_dir.resolve()))

        # 3) file://~/... URI (including line anchor #L1) and file://~/ resolve cleanly
        tilde_uri = 'file://~/v2rayN-jp-configs/v2rayN-mac-jp-antigravity-v3.json#L1'
        st_uri, _, uri_data = self.get(f'/api/sessions/{self.sid}/file?path={quote(tilde_uri, safe="")}')
        self.assertEqual(st_uri, 200, uri_data)
        self.assertEqual(uri_data['kind'], 'text')
        self.assertEqual(uri_data['path'], str(cfg_file.resolve()))
        self.assertEqual(uri_data['dir'], str(cfg_dir.resolve()))
        self.assertEqual(uri_data['line_start'], 1)
        self.assertEqual(uri_data['line_end'], 1)

        st_home_uri, _, home_uri_data = self.get(f'/api/sessions/{self.sid}/file?path={quote("file://~/", safe="")}')
        self.assertEqual(st_home_uri, 200, home_uri_data)
        self.assertEqual(home_uri_data['kind'], 'directory')
        self.assertIsNone(home_uri_data['parent_dir'])

        # Reject file://~otheruser/... with 400
        st_bad_uri, _, _ = self.get(f'/api/sessions/{self.sid}/file?path={quote("file://~otheruser/secret.txt", safe="")}')
        self.assertEqual(st_bad_uri, 400)

        # 4) Session with non-Git custom folder cwd=~/v2rayN-jp-configs/docs resolves ../ sibling without base,
        #    and relative base='..', while ../../Documents/outside.txt remains 403!
        custom_native = '77777777-1111-4222-8333-444444444444'
        custom_sid = session_hosts.register('codex', custom_native, str(cfg_docs))
        with self.board.lock:
            self.board.sessions[custom_sid] = {
                'session_id': custom_sid,
                'provider': 'codex',
                'native_session_id': custom_native,
                'cwd': str(cfg_docs),
                'project_name': 'docs',
                'title': 'Custom Folder Session',
                'status': 'completed',
                'observed_by_board': True,
                'created_at': time.time(),
                'updated_at': time.time(),
                'last_activity_at': time.time(),
            }

        st_rel, _, rel_data = self.get(
            f'/api/sessions/{custom_sid}/file?path={quote("../v2rayN-mac-jp-antigravity-v3.json", safe="")}'
        )
        self.assertEqual(st_rel, 200, rel_data)
        self.assertEqual(rel_data['path'], str(cfg_file.resolve()))

        # Relative base='..' inside the same custom top-level folder also works
        st_rel_base, _, rel_base_data = self.get(
            f'/api/sessions/{custom_sid}/file?path={quote("v2rayN-mac-jp-antigravity-v3.json", safe="")}'
            f'&base={quote("..", safe="")}'
        )
        self.assertEqual(st_rel_base, 200, rel_base_data)
        self.assertEqual(rel_base_data['path'], str(cfg_file.resolve()))

        # Crossing out of ~/v2rayN-jp-configs into ~/Documents stays 403 (with or without base)
        st_esc, _, esc_body = self.get(
            f'/api/sessions/{custom_sid}/file?path={quote("../../Documents/outside.txt", safe="")}'
        )
        self.assertEqual(st_esc, 403, esc_body)
        st_esc_base, _, esc_base_body = self.get(
            f'/api/sessions/{custom_sid}/file?path=outside.txt&base={quote("../../Documents", safe="")}'
        )
        self.assertEqual(st_esc_base, 403, esc_base_body)

        # 5) Pure-chat session under DATA_DIR/chat MUST NOT escape via .. into DATA_DIR
        chat_dir = self.data / 'chat'
        chat_dir.mkdir(parents=True, exist_ok=True)
        (self.data / 'board-note.txt').write_text('INTERNAL', encoding='utf-8')
        chat_native = '88888888-1111-4222-8333-444444444444'
        chat_sid = session_hosts.register('codex', chat_native, str(chat_dir))
        with self.board.lock:
            self.board.sessions[chat_sid] = {
                'session_id': chat_sid,
                'provider': 'codex',
                'native_session_id': chat_native,
                'cwd': str(chat_dir),
                'project_name': 'chat',
                'title': 'Pure Chat Session',
                'status': 'completed',
                'observed_by_board': True,
                'created_at': time.time(),
                'updated_at': time.time(),
                'last_activity_at': time.time(),
            }
        st_chat_esc, _, chat_esc_body = self.get(
            f'/api/sessions/{chat_sid}/file?path={quote("../board-note.txt", safe="")}'
        )
        self.assertEqual(st_chat_esc, 403, chat_esc_body)

    def test_pptx_preview_slides_tables_images_notes_and_corrupt_fallback(self):
        import base64
        import zipfile

        # 1x1 transparent PNG
        png_bytes = base64.b64decode(
            'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII='
        )
        deck_path = self.workspace / 'demo-deck.pptx'
        with zipfile.ZipFile(deck_path, 'w') as zf:
            zf.writestr(
                'ppt/presentation.xml',
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<p:presentation xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main"'
                ' xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
                '<p:sldIdLst>'
                '<p:sldId id="256" r:id="rId1"/>'
                '<p:sldId id="257" r:id="rId2"/>'
                '</p:sldIdLst>'
                '<p:sldSz cx="12192000" cy="6858000"/>'
                '</p:presentation>',
            )
            zf.writestr(
                'ppt/_rels/presentation.xml.rels',
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slide" Target="slides/slide1.xml"/>'
                '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slide" Target="slides/slide2.xml"/>'
                '</Relationships>',
            )
            zf.writestr(
                'ppt/slides/slide1.xml',
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main"'
                ' xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"'
                ' xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
                '<p:cSld>'
                '<p:bg><p:bgPr><a:solidFill><a:srgbClr val="11131A"/></a:solidFill></p:bgPr></p:bg>'
                '<p:spTree>'
                '<p:sp><p:nvSpPr><p:cNvPr id="2" name="Title"/><p:cNvSpPr/><p:nvPr/></p:nvSpPr>'
                '<p:spPr><a:xfrm><a:off x="914400" y="457200"/><a:ext cx="9144000" cy="914400"/></a:xfrm>'
                '<a:prstGeom prst="roundRect"><a:avLst><a:gd name="adj" fmla="val 20000"/></a:avLst></a:prstGeom>'
                '<a:solidFill><a:srgbClr val="FD438E"/></a:solidFill></p:spPr>'
                '<p:txBody><a:bodyPr anchor="ctr"/><a:lstStyle/>'
                '<a:p><a:pPr algn="ctr"/>'
                '<a:r><a:rPr sz="2800" b="1"><a:solidFill><a:srgbClr val="FFFFFF"/></a:solidFill>'
                '<a:highlight><a:srgbClr val="FFFF00"/></a:highlight></a:rPr><a:t>2027 全域经营共创</a:t></a:r>'
                '</a:p></p:txBody></p:sp>'
                '<p:pic><p:nvPicPr><p:cNvPr id="3" name="Logo"/><p:cNvPicPr/><p:nvPr/></p:nvPicPr>'
                '<p:blipFill><a:blip r:embed="rIdImg"/></p:blipFill>'
                '<p:spPr><a:xfrm><a:off x="914400" y="1828800"/><a:ext cx="914400" cy="914400"/></a:xfrm></p:spPr></p:pic>'
                '</p:spTree></p:cSld></p:sld>',
            )
            zf.writestr(
                'ppt/slides/_rels/slide1.xml.rels',
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                '<Relationship Id="rIdImg" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" Target="../media/pixel.png"/>'
                '<Relationship Id="rIdNote" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/notesSlide" Target="../notesSlides/notesSlide1.xml"/>'
                '</Relationships>',
            )
            zf.writestr('ppt/media/pixel.png', png_bytes)
            zf.writestr(
                'ppt/notesSlides/notesSlide1.xml',
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<p:notes xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main"'
                ' xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
                '<p:cSld><p:spTree>'
                '<p:sp><p:nvSpPr><p:cNvPr id="2" name="Notes"/><p:cNvSpPr/><p:nvPr><p:ph type="body"/></p:nvPr></p:nvSpPr>'
                '<p:txBody><a:bodyPr/><a:lstStyle/><a:p><a:r><a:t>开场口播：聚焦品牌双极增长。</a:t></a:r></a:p></p:txBody></p:sp>'
                '</p:spTree></p:cSld></p:notes>',
            )
            zf.writestr(
                'ppt/slides/slide2.xml',
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main"'
                ' xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
                '<p:cSld><p:spTree>'
                '<p:graphicFrame><p:nvGraphicFramePr><p:cNvPr id="4" name="Tbl"/><p:cNvGraphicFramePr/><p:nvPr/></p:nvGraphicFramePr>'
                '<p:xfrm><a:off x="457200" y="457200"/><a:ext cx="9144000" cy="1828800"/></p:xfrm>'
                '<a:graphic><a:graphicData><a:tbl>'
                '<a:tblGrid><a:gridCol w="4572000"/><a:gridCol w="4572000"/></a:tblGrid>'
                '<a:tr h="914400">'
                '<a:tc><a:txBody><a:bodyPr/><a:lstStyle/><a:p><a:r><a:t>品牌</a:t></a:r></a:p></a:txBody>'
                '<a:tcPr><a:solidFill><a:srgbClr val="152CA7"/></a:solidFill></a:tcPr></a:tc>'
                '<a:tc><a:txBody><a:bodyPr/><a:lstStyle/><a:p><a:r><a:t>目标</a:t></a:r></a:p></a:txBody></a:tc>'
                '</a:tr></a:tbl></a:graphicData></a:graphic></p:graphicFrame>'
                '</p:spTree></p:cSld></p:sld>',
            )

        st, _, data = self.get(f'/api/sessions/{self.sid}/file?path=demo-deck.pptx')
        self.assertEqual(st, 200, data)
        self.assertEqual(data['kind'], 'pptx')
        self.assertEqual(data['total_slides'], 2)
        self.assertEqual(len(data['slides']), 2)
        self.assertAlmostEqual(data['width'], 1280.0, places=1)
        self.assertAlmostEqual(data['height'], 720.0, places=1)

        s1 = data['slides'][0]
        self.assertEqual(s1['bg'], {'type': 'solid', 'color': '#11131A'})
        self.assertIn('2027 全域经营共创', s1['title'])
        self.assertIn('开场口播', s1['notes'])
        shapes = [it for it in s1['items'] if it['k'] == 'shape']
        images = [it for it in s1['items'] if it['k'] == 'image']
        self.assertEqual(len(shapes), 1)
        self.assertEqual(shapes[0]['g'], 'roundRect')
        self.assertEqual(shapes[0]['tx']['p'][0]['r'][0]['hl'], '#FFFF00')
        self.assertEqual(len(images), 1)
        self.assertTrue(data['media'][images[0]['media']].startswith('data:image/png;base64,'))

        s2 = data['slides'][1]
        tables = [it for it in s2['items'] if it['k'] == 'table']
        self.assertEqual(len(tables), 1)
        self.assertEqual(tables[0]['rows'][0]['c'][0]['bg'], '#152CA7')
        self.assertIn('品牌 | 目标', data['content'])

        # Download endpoint serves proper PPTX MIME + attachment header
        st_dl, hdrs_dl, raw_dl = self.get(
            f'/api/sessions/{self.sid}/file-raw?path=demo-deck.pptx&download=1',
        )
        self.assertEqual(st_dl, 200)
        self.assertEqual(raw_dl, deck_path.read_bytes())
        self.assertIn('presentationml.presentation', hdrs_dl.get('content-type', ''))
        self.assertIn('attachment;', hdrs_dl.get('content-disposition', ''))

        # Corrupted PPTX falls back gracefully to binary with preview_error instead of 500
        bad_path = self.workspace / 'broken.pptx'
        bad_path.write_bytes(b'not a valid zip archive')
        st_bad, _, bad_data = self.get(f'/api/sessions/{self.sid}/file?path=broken.pptx')
        self.assertEqual(st_bad, 200, bad_data)
        self.assertEqual(bad_data['kind'], 'binary')
        self.assertTrue(bad_data.get('preview_error'))

    def test_html_inlines_nested_relative_iframes_and_prevents_cycles_and_traversal(self):
        demos = self.workspace / '.ui-audit' / 'holdings-demos'
        demos.mkdir(parents=True)
        (demos / 'shared.css').write_text('body { color: #123456; }', encoding='utf-8')
        (demos / 'demo-ui.js').write_text('window.__DEMO_OK = true;', encoding='utf-8')
        (demos / 'demo-a.html').write_text(
            '<!doctype html><html><head>'
            '<link rel="stylesheet" href="shared.css">'
            '<script src="demo-ui.js" defer></script>'
            '</head><body><h1>Variant A</h1></body></html>',
            encoding='utf-8',
        )
        # Cyclic iframe pair: cycle-a -> cycle-b -> cycle-a
        (demos / 'cycle-a.html').write_text(
            '<html><body><iframe src="cycle-b.html"></iframe></body></html>',
            encoding='utf-8',
        )
        (demos / 'cycle-b.html').write_text(
            '<html><body><iframe src="cycle-a.html"></iframe></body></html>',
            encoding='utf-8',
        )
        # Unauthorized secret outside workspace
        secret = self.home / 'outside-secret.html'
        secret.write_text('<h1>TOP SECRET</h1>', encoding='utf-8')
        (demos / 'index.html').write_text(
            '<!doctype html><html><head><link rel="stylesheet" href="shared.css"></head><body>'
            '<iframe id="preview" src="demo-a.html"></iframe>'
            '<iframe id="ext" src="https://example.com/embed"></iframe>'
            f'<iframe id="bad" src="{secret}"></iframe>'
            '</body></html>',
            encoding='utf-8',
        )

        st, _, data = self.get(
            f'/api/sessions/{self.sid}/file?path={quote(".ui-audit/holdings-demos/index.html", safe="")}',
        )
        self.assertEqual(st, 200, data)
        bundled = data['bundled_html']
        # Nested demo-a.html must be statically inlined as srcdoc with its CSS and JS bundled!
        self.assertIn('data-tower-src="demo-a.html"', bundled)
        self.assertIn('srcdoc="', bundled)
        self.assertNotIn('<iframe id="preview" src="demo-a.html"', bundled)
        self.assertIn('Variant A', bundled)
        self.assertIn('__DEMO_OK', bundled)
        # External iframe stays untouched; unauthorized path must NEVER be inlined.
        self.assertIn('src="https://example.com/embed"', bundled)
        self.assertNotIn('TOP SECRET', bundled)
        # Runtime shim must support dynamic iframe subdoc loading and relative navigation.
        self.assertIn('tower-preview-subdoc', bundled)
        self.assertIn('tower-preview-navigate', bundled)

        # Cycle terminates cleanly without RecursionError.
        st_c, _, cyc = self.get(
            f'/api/sessions/{self.sid}/file?path={quote(".ui-audit/holdings-demos/cycle-a.html", safe="")}',
        )
        self.assertEqual(st_c, 200, cyc)
        self.assertIn('data-tower-src="cycle-b.html"', cyc['bundled_html'])


if __name__ == '__main__':
    unittest.main()
