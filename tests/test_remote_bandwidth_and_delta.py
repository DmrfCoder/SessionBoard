"""Verify remote tunnel prioritization, session list archived filtering/delta sync, file-raw gzip, and image preview."""

from contextlib import closing
import gzip
import http.client
import json
import os
from pathlib import Path
import struct
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
import zlib

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import session_hosts
from tatai import paths
from tatai.core import board, image_preview
from tatai.remote import forward
from tatai.remote.constants import CONNECTION_WINDOW, MAX_DATA_CHUNK, STREAM_WINDOW
from tatai.remote.schedule import DirectionKeys, TrafficKeys
from tatai.remote.session import (
    BULK_WINDOW_RESERVE,
    DataReceived,
    PRIORITY_HIGH,
    PRIORITY_LOW,
    PRIORITY_NORMAL,
    SecureSession,
)
from tatai.web import routes
from tatai.web.handler import Handler


def _session_pair():
    keys = TrafficKeys(
        a2d=DirectionKeys(b'\x11' * 32, b'\x22' * 12),
        d2a=DirectionKeys(b'\x33' * 32, b'\x44' * 12),
    )
    agent = SecureSession('agent', keys, 2, 0.0)
    device = SecureSession('device', keys, 2, 0.0)
    agent.accept('mac', 1000)
    for rec in agent.data_to_send():
        device.receive(rec, 0.0)
    return agent, device


def _make_synthetic_png(width, height):
    """Build a valid high-entropy PNG large enough to exceed MIN_OPTIMIZE_BYTES."""
    def chunk(tag, data):
        return struct.pack('>I', len(data)) + tag + data + struct.pack('>I', zlib.crc32(tag + data) & 0xFFFFFFFF)

    ihdr = struct.pack('>IIBBBBB', width, height, 8, 2, 0, 0, 0)
    # Use pseudo-random gradient + noise per row so PNG stays large while JPEG compresses sharply.
    rows = bytearray()
    for y in range(height):
        rows.append(0)
        row = bytearray(width * 3)
        base_r = (y * 255) // max(1, height - 1)
        for x in range(width):
            idx = x * 3
            noise = ((x * 37 + y * 17) ^ (x >> 2)) & 7
            row[idx] = min(255, base_r ^ noise)
            row[idx + 1] = min(255, ((x * 255) // max(1, width - 1)) ^ noise)
            row[idx + 2] = min(255, ((x + y) & 0xFF) ^ noise)
        rows.extend(row)
    idat = zlib.compress(bytes(rows), level=1)
    return b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', ihdr) + chunk(b'IDAT', idat) + chunk(b'IEND', b'')


class TunnelPriorityTest(unittest.TestCase):
    def test_high_priority_stream_preempts_bulk_queue_and_uses_reserved_window(self):
        agent, device = _session_pair()

        # Open 4 concurrent bulk streams (simulating large screenshots) and 1 high-priority control/list stream.
        bulk_sids = [device.open_request('GET', f'/api/sessions/00000000-0000-0000-0000-000000000001/images/0/{i}')
                     for i in range(4)]
        high_sid = device.open_request('GET', '/api/sessions?include_archived=0')
        for rec in device.data_to_send():
            agent.receive(rec, 0.1)

        for sid in bulk_sids:
            agent.set_stream_priority(sid, PRIORITY_LOW)
            agent.send_response(sid, 200, [('content-type', 'image/png')])
            # Each stream pushes a full STREAM_WINDOW (256 KiB); together they would exhaust the 1 MiB CONNECTION_WINDOW.
            agent.send_data(sid, b'B' * STREAM_WINDOW, end_stream=False)

        # Bulk streams must leave BULK_WINDOW_RESERVE free in the connection window.
        self.assertGreaterEqual(agent._conn_send_window, BULK_WINDOW_RESERVE)

        # Now the high-priority /api/sessions response arrives while bulk data frames are still queued.
        agent.set_stream_priority(high_sid, PRIORITY_HIGH)
        agent.send_response(high_sid, 200, [('content-type', 'application/json')])
        high_payload = b'{"sessions":[]}' * 2048  # 30 KiB (> 1 frame)
        agent.send_data(high_sid, high_payload, end_stream=True)

        # Pull only 4 data frames: ALL high-priority frames must come out BEFORE any bulk frame.
        records = agent.data_to_send(max_data_frames=4)
        received_order = []
        high_bytes = bytearray()
        for rec in records:
            for ev in device.receive(rec, 0.2):
                if isinstance(ev, DataReceived):
                    received_order.append(ev.stream_id)
                    if ev.stream_id == high_sid:
                        high_bytes.extend(ev.data)
                    device.ack(ev.stream_id, len(ev.data))

        self.assertEqual(bytes(high_bytes), high_payload)
        self.assertTrue(received_order)
        # First data frames belong to high_sid before any bulk frame is delivered.
        high_count = received_order.count(high_sid)
        self.assertEqual(received_order[:high_count], [high_sid] * high_count)

    def test_bulk_stream_alone_completes_beyond_connection_window_without_deadlock(self):
        agent, device = _session_pair()
        sid = device.open_request('GET', '/api/sessions/00000000-0000-0000-0000-000000000001/file-raw?path=big.bin')
        for rec in device.data_to_send():
            agent.receive(rec, 0.1)

        agent.set_stream_priority(sid, PRIORITY_LOW)
        agent.send_response(sid, 200, [('content-type', 'application/octet-stream')])
        total_size = CONNECTION_WINDOW + 3 * STREAM_WINDOW
        payload = bytes(range(256)) * (total_size // 256)
        offset = 0
        received = bytearray()
        ended = False

        for _ in range(500):
            while offset < len(payload) and agent.pending_bytes(sid) < STREAM_WINDOW:
                end = min(len(payload), offset + MAX_DATA_CHUNK)
                agent.send_data(sid, payload[offset:end], end_stream=(end == len(payload)))
                offset = end
            a2d = agent.data_to_send(max_data_frames=8)
            for rec in a2d:
                for ev in device.receive(rec, 0.2):
                    if isinstance(ev, DataReceived):
                        received.extend(ev.data)
                        device.ack(ev.stream_id, len(ev.data))
                        if ev.end_stream:
                            ended = True
            d2a = device.data_to_send()
            for rec in d2a:
                agent.receive(rec, 0.2)
            if ended:
                break

        self.assertTrue(ended, 'bulk stream stalled before END_STREAM')
        self.assertEqual(bytes(received), payload)

    def test_forward_stream_priority_classification(self):
        sid = '00000000-0000-0000-0000-000000000001'
        self.assertEqual(forward._stream_priority('GET', '/api/sessions?include_archived=0'), PRIORITY_HIGH)
        self.assertEqual(forward._stream_priority('GET', '/api/summary'), PRIORITY_HIGH)
        self.assertEqual(forward._stream_priority('GET', '/api/events'), PRIORITY_HIGH)
        self.assertEqual(forward._stream_priority('GET', f'/api/sessions/{sid}/messages'), PRIORITY_HIGH)
        self.assertEqual(forward._stream_priority('POST', f'/api/sessions/{sid}/followup'), PRIORITY_HIGH)
        self.assertEqual(forward._stream_priority('GET', f'/api/sessions/{sid}/images/0/0'), PRIORITY_LOW)
        self.assertEqual(forward._stream_priority('GET', f'/api/sessions/{sid}/uploads/abc.png'), PRIORITY_LOW)
        self.assertEqual(forward._stream_priority('GET', f'/api/sessions/{sid}/file-raw?path=a.png'), PRIORITY_LOW)
        self.assertEqual(forward._stream_priority('GET', '/api/models'), PRIORITY_NORMAL)


class SessionsDeltaAndFileRawTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        data_dir = self.root / 'data'
        data_dir.mkdir()
        self.work_dir = self.root / 'workspace'
        self.work_dir.mkdir()
        for stub in (
            patch.object(paths, 'DATA_DIR', data_dir),
            patch.object(session_hosts, 'observed_sessions', return_value=[]),
            patch.object(session_hosts, 'status', return_value={}),
            patch.object(board, 'observation_boundary', return_value=1),
            patch.object(routes, '_installed_hosts_map', return_value={}),
            patch.object(routes, 'relay_connected', return_value=False),
        ):
            stub.start()
            self.addCleanup(stub.stop)
        self.board = board.Board(('127.0.0.1', 0), Handler)
        self.port = self.board.server_address[1]
        self.cookie = self.board.auth.session_cookie_header().split(';', 1)[0]
        self.sids = [f'11111111-1111-1111-1111-{i:012d}' for i in range(1, 13)]
        with self.board.lock:
            for idx, sid in enumerate(self.sids):
                provider = 'claude' if idx % 3 == 0 else 'codex'
                self.board.sessions[sid] = {
                    'session_id': sid,
                    'title': f'Task {idx + 1}',
                    'provider': provider,
                    'cwd': str(self.work_dir),
                    'status': 'completed',
                    'created_by_board': True,
                    'created_at': 1000 + idx,
                    'updated_at': 2000 + idx,
                    'last_activity_at': 2000 + idx,
                }
        for sid in self.sids[:4]:
            self.board.set_archived(sid, True)
        self.thread = threading.Thread(target=self.board.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self._stop_board)

    def _stop_board(self):
        self.board.shutdown()
        self.board.server_close()
        self.thread.join(timeout=2)

    def _get(self, path, headers=None):
        req_headers = {
            'Origin': f'http://127.0.0.1:{self.port}',
            'Cookie': self.cookie,
            **(headers or {}),
        }
        with closing(http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)) as conn:
            conn.request('GET', path, headers=req_headers)
            resp = conn.getresponse()
            return resp.status, dict(resp.getheaders()), resp.read()

    def test_include_archived_filter_and_since_rev_delta(self):
        # 1. Default omits include_archived -> returns all 12 sessions for backward compatibility.
        st, _, raw_all = self._get('/api/sessions')
        self.assertEqual(st, 200)
        body_all = json.loads(raw_all)
        self.assertEqual(len(body_all['sessions']), 12)
        self.assertTrue(body_all['include_archived'])
        self.assertEqual(body_all['archived_count'], 4)
        self.assertEqual(body_all['archived_by_host'], {'claude': 2, 'codex': 2})
        self.assertTrue(body_all.get('sessions_rev', '').startswith('r'))

        # 2. include_archived=0 returns only the 8 active sessions plus exact archived counts.
        st, _, raw_active = self._get('/api/sessions?include_archived=0')
        self.assertEqual(st, 200)
        body_active = json.loads(raw_active)
        self.assertEqual(len(body_active['sessions']), 8)
        self.assertFalse(body_active['include_archived'])
        self.assertEqual(body_active['archived_count'], 4)
        self.assertEqual(body_active['archived_by_host'], {'claude': 2, 'codex': 2})
        self.assertTrue(all(not row.get('board_archived') for row in body_active['sessions']))
        rev1 = body_active['sessions_rev']

        # 3. Mutate 1 active session -> since_rev returns a small delta with only that 1 session.
        target_sid = self.sids[5]
        with self.board.lock:
            self.board.sessions[target_sid]['title'] = 'Updated Task 6'
            self.board.sessions[target_sid]['updated_at'] = 9999
            self.board.sessions[target_sid]['last_activity_at'] = 9999
            if hasattr(self.board, 'bump_memory_state_revision'):
                self.board.bump_memory_state_revision()

        st, _, raw_delta = self._get(f'/api/sessions?include_archived=0&since_rev={rev1}')
        self.assertEqual(st, 200)
        delta = json.loads(raw_delta)
        self.assertTrue(delta['delta'])
        self.assertEqual(delta['base_rev'], rev1)
        self.assertEqual([r['session_id'] for r in delta['upserted']], [target_sid])
        self.assertEqual(delta['upserted'][0]['title'], 'Updated Task 6')
        self.assertEqual(delta['removed'], [])
        self.assertEqual(delta['order'][0], target_sid)
        self.assertLess(len(raw_delta), len(raw_active))
        rev2 = delta['sessions_rev']

        # 4. Archive 1 active session -> delta removes it and increments archived_count to 5.
        self.board.set_archived(target_sid, True)
        st, _, raw_delta2 = self._get(f'/api/sessions?include_archived=0&since_rev={rev2}')
        self.assertEqual(st, 200)
        delta2 = json.loads(raw_delta2)
        self.assertTrue(delta2['delta'])
        self.assertEqual(delta2['removed'], [target_sid])
        self.assertEqual(delta2['archived_count'], 5)

        # 5. Unknown/expired since_rev falls back transparently to a full snapshot.
        st, _, raw_fallback = self._get('/api/sessions?include_archived=0&since_rev=rdeadbeef000000000000')
        self.assertEqual(st, 200)
        fb = json.loads(raw_fallback)
        self.assertNotIn('delta', fb)
        self.assertEqual(len(fb['sessions']), 7)

    def test_file_raw_gzips_compressible_text_and_supports_304(self):
        html_file = self.work_dir / 'compare.html'
        payload = ('<html><body>' + '<p>可视化对比内容</p>' * 400 + '</body></html>').encode('utf-8')
        html_file.write_bytes(payload)
        sid = self.sids[6]
        path = f'/api/sessions/{sid}/file-raw?path=compare.html'

        st, headers, raw = self._get(path, headers={'Accept-Encoding': 'gzip'})
        self.assertEqual(st, 200)
        lower_headers = {k.lower(): v for k, v in headers.items()}
        self.assertEqual(lower_headers.get('content-encoding'), 'gzip')
        self.assertLess(len(raw), len(payload) // 5)
        self.assertEqual(gzip.decompress(raw), payload)
        etag = lower_headers.get('etag')
        self.assertTrue(etag)

        st2, _, raw2 = self._get(path, headers={'Accept-Encoding': 'gzip', 'If-None-Match': etag})
        self.assertEqual(st2, 304)
        self.assertEqual(raw2, b'')


class ImagePreviewTest(unittest.TestCase):
    def setUp(self):
        image_preview.clear_cache()

    def test_local_small_and_gif_are_untouched(self):
        tiny = b'\x89PNG\r\n\x1a\n' + b'\x00' * 100
        self.assertEqual(image_preview.maybe_optimize_remote_image(tiny, 'image/png', remote=True), (tiny, 'image/png'))
        big_gif = b'GIF89a' + b'\x00' * (300 * 1024)
        self.assertEqual(image_preview.maybe_optimize_remote_image(big_gif, 'image/gif', remote=True), (big_gif, 'image/gif'))
        big_png = b'\x89PNG\r\n\x1a\n' + b'\x00' * (300 * 1024)
        self.assertEqual(image_preview.maybe_optimize_remote_image(big_png, 'image/png', remote=False), (big_png, 'image/png'))

    def test_large_remote_png_is_transcoded_to_smaller_jpeg_and_cached(self):
        png_bytes = _make_synthetic_png(1800, 1200)
        self.assertGreaterEqual(len(png_bytes), image_preview.MIN_OPTIMIZE_BYTES)
        fake_jpeg = b'\xff\xd8\xff\xe0' + b'\x00' * 16384
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            out_idx = cmd.index('--out') + 1
            Path(cmd[out_idx]).write_bytes(fake_jpeg)

        with patch.object(image_preview.os.path, 'isfile', return_value=True), \
                patch.object(image_preview.subprocess, 'run', side_effect=fake_run):
            out1, mime1 = image_preview.maybe_optimize_remote_image(png_bytes, 'image/png', remote=True)
            out2, mime2 = image_preview.maybe_optimize_remote_image(png_bytes, 'image/png', remote=True)

        self.assertEqual(len(calls), 1)
        self.assertIn('-Z', calls[0])
        self.assertIn('1600', calls[0])
        self.assertEqual((out1, mime1), (fake_jpeg, 'image/jpeg'))
        self.assertEqual((out2, mime2), (fake_jpeg, 'image/jpeg'))


if __name__ == '__main__':
    unittest.main()
