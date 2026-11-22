"""Tests for secure in-web file and folder preview (scripts/file_preview.py + server HTTP routes)."""
import http.client
import json
import os
from pathlib import Path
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

        # Direct allowlist check: arbitrary file directly under $HOME outside safe prefixes is denied
        fake_home = Path('/Users/alice')
        self.assertFalse(file_preview.is_allowed_preview_path(
            fake_home / 'private-notes.txt',
            allowed_roots=[fake_home / 'cdProjects' / 'demo'],
            home=fake_home,
        ))
        self.assertTrue(file_preview.is_allowed_preview_path(
            fake_home / 'Documents' / 'spec.md',
            allowed_roots=[fake_home / 'cdProjects' / 'demo'],
            home=fake_home,
        ))

        # Malicious `base` pointing to ~/.ssh must also return 403
        st_base, _, _ = self.get(
            f'/api/sessions/{self.sid}/file?path=config&base={quote(str(ssh_dir), safe="")}'
        )
        self.assertEqual(st_base, 403)

        # Missing regular file in allowed dir returns 404 (not 403)
        st_404, _, _ = self.get(f'/api/sessions/{self.sid}/file?path={quote("does-not-exist.md", safe="")}')
        self.assertEqual(st_404, 404)


if __name__ == '__main__':
    unittest.main()
