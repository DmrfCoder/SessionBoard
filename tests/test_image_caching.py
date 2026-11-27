"""Tests for Tier 3 HTTP image caching (Cache-Control, ETag, 304 Not Modified) and remote_gateway pass-through."""
import base64
import hashlib
import http.client
import importlib.util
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
import confirmation_gate
import server
import session_hosts

SID = '01a13466-d540-77d1-aa45-31a91ffb6766'
TOKEN = '0123456789abcdef'
PNG_V1 = base64.b64decode(
    'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a7n8AAAAASUVORK5CYII='
)
PNG_V2 = (
    b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01'
    b'\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0'
    b'\x00\x00\x03\x01\x01\x00\xc9\xfe\x92\xef\x00\x00\x00\x00IEND\xaeB`\x82'
)
SVG_BYTES = b'<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10"><rect width="10" height="10"/></svg>'


class ImageCachingHttpTests(unittest.TestCase):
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
        self.workspace = self.home / 'cdProjects' / 'cache-demo'
        self.workspace.mkdir(parents=True)

        patches = [
            patch.object(server, 'DATA_DIR', self.data),
            patch.object(server, 'ANTIGRAVITY_WAKE_ENABLED', False),
            patch.object(server, 'CLAUDE_USAGE_PATH', self.data / 'claude-plan-usage.json'),
            patch.object(server, 'ANTIGRAVITY_USAGE_PATH', self.data / 'antigravity-plan-usage.json'),
            patch.object(server.claude_statusline, 'trigger_background_sample', return_value=False),
            patch.object(server.antigravity_statusline, 'trigger_background_sample', return_value=False),
            patch.object(server, 'READ_MARKERS_FILE', self.data / 'read-markers.json'),
            patch.object(server, 'ARCHIVED_FILE', self.data / 'archived.json'),
            patch.object(server, 'FOLLOWUP_REQUESTS_FILE', self.data / 'followup-requests.json'),
            patch.object(server, 'CREATED_THREADS_FILE', self.data / 'created-threads.json'),
            patch.object(server, 'UPLOADS_DIR', self.data / 'uploads'),
            patch.object(server, 'DRAFTS_DIR', self.data / 'uploads/.drafts'),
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

        self.board = server.Board(('127.0.0.1', 0), server.Handler)
        self.port = self.board.server_address[1]
        p_port = patch.object(server, 'PORT', self.port)
        p_port.start()
        self.addCleanup(p_port.stop)

        inline_src = self.workspace / 'inline-shot.png'
        inline_src.write_bytes(PNG_V1)
        rollout = self.root / 'rollout.jsonl'
        rollout.write_text(
            json.dumps({
                'type': 'response_item',
                'timestamp': '2026-11-24T12:00:00Z',
                'payload': {
                    'type': 'message',
                    'role': 'assistant',
                    'phase': 'final_answer',
                    'content': [{'type': 'output_text', 'text': f'![shot]({inline_src})'}],
                },
            }) + '\n',
            encoding='utf-8',
        )

        self.upload_id = 'Ab3_-' * 4 + 'Zz09.png'
        upload_dir = self.data / 'uploads' / SID
        upload_dir.mkdir(parents=True)
        (upload_dir / self.upload_id).write_bytes(PNG_V1)

        with self.board.lock:
            self.board.sessions[SID] = {
                'session_id': SID,
                'native_session_id': SID,
                'provider': 'codex',
                'cwd': str(self.workspace),
                'title': 'Image Cache Test',
                'status': 'completed',
                'updated_at': time.time(),
                'last_activity_at': time.time(),
                'observed_by_board': True,
            }
            self.board.rollout_paths[SID] = rollout

        self.thread = threading.Thread(target=self.board.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True)
        self.thread.start()
        self.addCleanup(self._stop_board)

    def _stop_board(self):
        self.board.shutdown()
        self.board.server_close()

    def request_board(self, path, headers=None):
        req_headers = {'Host': f'127.0.0.1:{self.port}'}
        if headers:
            req_headers.update(headers)
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=3)
        try:
            conn.request('GET', path, headers=req_headers)
            resp = conn.getresponse()
            body = resp.read()
            hdrs = {k.lower(): v for k, v in resp.getheaders()}
            return resp.status, hdrs, body
        finally:
            conn.close()

    def test_uploaded_image_returns_immutable_cache_etag_and_304(self):
        url = f'/api/sessions/{SID}/uploads/{self.upload_id}'
        status, headers, body = self.request_board(url)
        self.assertEqual(status, 200)
        self.assertEqual(body, PNG_V1)
        self.assertEqual(headers.get('cache-control'), 'private, max-age=31536000, immutable')
        etag = headers.get('etag')
        self.assertTrue(etag and etag.startswith('"') and etag.endswith('"'), etag)
        self.assertEqual(headers.get('x-content-type-options'), 'nosniff')

        status304, headers304, body304 = self.request_board(url, {'If-None-Match': etag})
        self.assertEqual(status304, 304)
        self.assertEqual(body304, b'')
        self.assertEqual(headers304.get('etag'), etag)
        self.assertEqual(headers304.get('cache-control'), 'private, max-age=31536000, immutable')

        # Weak ETag comparison should also match per RFC 9110
        status_weak, _, body_weak = self.request_board(url, {'If-None-Match': f'"other", W/{etag}'})
        self.assertEqual(status_weak, 304)
        self.assertEqual(body_weak, b'')

        # Mismatched ETag returns 200 with full bytes
        status_miss, _, body_miss = self.request_board(url, {'If-None-Match': '"00000000"'})
        self.assertEqual(status_miss, 200)
        self.assertEqual(body_miss, PNG_V1)

    def test_transcript_image_returns_private_cache_etag_and_304(self):
        url = f'/api/sessions/{SID}/images/0/0'
        status, headers, body = self.request_board(url)
        self.assertEqual(status, 200)
        self.assertEqual(body, PNG_V1)
        self.assertEqual(headers.get('cache-control'), 'private, max-age=604800')
        etag = headers.get('etag')
        self.assertTrue(etag)

        status304, headers304, body304 = self.request_board(url, {'If-None-Match': etag})
        self.assertEqual(status304, 304)
        self.assertEqual(body304, b'')
        self.assertEqual(headers304.get('etag'), etag)
        self.assertEqual(headers304.get('cache-control'), 'private, max-age=604800')

    def test_host_icon_returns_etag_and_304(self):
        with patch.object(server, 'host_app_icon', return_value=PNG_V1):
            status, headers, body = self.request_board('/api/host-icons/codex.png')
            self.assertEqual(status, 200)
            self.assertEqual(body, PNG_V1)
            self.assertEqual(headers.get('cache-control'), 'private, max-age=86400')
            etag = headers.get('etag')
            self.assertTrue(etag)

            status304, headers304, body304 = self.request_board('/api/host-icons/codex.png', {'If-None-Match': etag})
            self.assertEqual(status304, 304)
            self.assertEqual(body304, b'')
            self.assertEqual(headers304.get('etag'), etag)

    def test_file_raw_image_must_revalidate_and_refreshes_when_disk_changes(self):
        img = self.workspace / 'preview.png'
        img.write_bytes(PNG_V1)
        url = f'/api/sessions/{SID}/file-raw?path={quote("preview.png")}'

        status, headers, body = self.request_board(url)
        self.assertEqual(status, 200)
        self.assertEqual(body, PNG_V1)
        self.assertEqual(headers.get('cache-control'), 'private, max-age=0, must-revalidate')
        etag1 = headers.get('etag')
        self.assertTrue(etag1)

        # Unchanged file -> 304
        status304, headers304, body304 = self.request_board(url, {'If-None-Match': etag1})
        self.assertEqual(status304, 304)
        self.assertEqual(body304, b'')
        self.assertEqual(headers304.get('etag'), etag1)

        # File updated on disk -> immediate 200 with new ETag and fresh bytes
        img.write_bytes(PNG_V2)
        status2, headers2, body2 = self.request_board(url, {'If-None-Match': etag1})
        self.assertEqual(status2, 200)
        self.assertEqual(body2, PNG_V2)
        etag2 = headers2.get('etag')
        self.assertTrue(etag2 and etag2 != etag1)

        # Download mode & non-image raw files remain no-store
        st_dl, hdrs_dl, _ = self.request_board(url + '&download=1')
        self.assertEqual(st_dl, 200)
        self.assertEqual(hdrs_dl.get('cache-control'), 'no-store')

        txt = self.workspace / 'note.txt'
        txt.write_text('hello', encoding='utf-8')
        st_txt, hdrs_txt, _ = self.request_board(f'/api/sessions/{SID}/file-raw?path=note.txt')
        self.assertEqual(st_txt, 200)
        self.assertEqual(hdrs_txt.get('cache-control'), 'no-store')

        # SVG retains sandbox CSP on both 200 and 304
        svg = self.workspace / 'diagram.svg'
        svg.write_bytes(SVG_BYTES)
        svg_url = f'/api/sessions/{SID}/file-raw?path=diagram.svg'
        st_svg, hdrs_svg, _ = self.request_board(svg_url)
        self.assertEqual(st_svg, 200)
        self.assertIn('sandbox', hdrs_svg.get('content-security-policy', ''))
        st_svg304, hdrs_svg304, body_svg304 = self.request_board(svg_url, {'If-None-Match': hdrs_svg['etag']})
        self.assertEqual(st_svg304, 304)
        self.assertEqual(body_svg304, b'')
        self.assertIn('sandbox', hdrs_svg304.get('content-security-policy', ''))

    def test_remote_gateway_passes_through_image_cache_and_304_while_json_stays_no_store(self):
        token_file = self.root / 'access.sha256'
        token_file.write_text(hashlib.sha256(TOKEN.encode()).hexdigest(), encoding='utf-8')
        with patch.dict(
            os.environ,
            BOARD_TOKEN_HASH_FILE=str(token_file),
            BOARD_BASE_PATH='/condex',
            BOARD_PUBLIC_ORIGINS='http://jofun.net,https://jofun.net',
            BOARD_TUNNEL_PORT=str(self.port),
            BOARD_LOCAL_ORIGIN=f'http://127.0.0.1:{self.port}',
        ):
            spec = importlib.util.spec_from_file_location('gateway_cache_test', REPO_ROOT / 'scripts/remote_gateway.py')
            gw_mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(gw_mod)

        gw = gw_mod.Gateway(('127.0.0.1', 0), gw_mod.Handler)
        gw_thread = threading.Thread(target=gw.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True)
        gw_thread.start()
        self.addCleanup(lambda: (gw.shutdown(), gw.server_close()))

        def gw_get(path, extra_headers=None):
            hdrs = {'Host': 'jofun.net', 'Cookie': f'board_access={TOKEN}'}
            if extra_headers:
                hdrs.update(extra_headers)
            conn = http.client.HTTPConnection('127.0.0.1', gw.server_port, timeout=3)
            try:
                conn.request('GET', path, headers=hdrs)
                resp = conn.getresponse()
                body = resp.read()
                return resp.status, {k.lower(): v for k, v in resp.getheaders()}, body
            finally:
                conn.close()

        # Upload image through gateway -> Cache-Control & ETag forwarded, If-None-Match -> 304
        up_url = f'/condex/api/sessions/{SID}/uploads/{self.upload_id}'
        st, hdrs, body = gw_get(up_url)
        self.assertEqual(st, 200)
        self.assertEqual(body, PNG_V1)
        self.assertEqual(hdrs.get('cache-control'), 'private, max-age=31536000, immutable')
        etag = hdrs.get('etag')
        self.assertTrue(etag)

        st304, hdrs304, body304 = gw_get(up_url, {'If-None-Match': etag})
        self.assertEqual(st304, 304)
        self.assertEqual(body304, b'')
        self.assertEqual(hdrs304.get('etag'), etag)
        self.assertEqual(hdrs304.get('cache-control'), 'private, max-age=31536000, immutable')

        # JSON endpoint through gateway stays Cache-Control: no-store
        st_json, hdrs_json, _ = gw_get('/condex/api/sessions')
        self.assertEqual(st_json, 200)
        self.assertEqual(hdrs_json.get('cache-control'), 'no-store')
        self.assertIsNone(hdrs_json.get('etag'))


if __name__ == '__main__':
    unittest.main()
