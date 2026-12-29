"""Unit tests for Antigravity dual-protocol archive compat, throttled backfill, and settled deploy archiving."""
from http.server import BaseHTTPRequestHandler, HTTPServer
import io
import json
import logging
from pathlib import Path
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib import error as urllib_error
import uuid

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / 'scripts'))

import antigravity_sessions as agy_sessions
import session_hosts
from tatai import paths
from tatai.core import teams, worktree_integrator
from tatai.hosts.antigravity import app as agy_app
from tatai.hosts.antigravity import state as agy_state
from tatai.hosts.antigravity import watch as agy_watch
from tatai.storage.stores import WorktreeStore


class _FakeResp:
    def __init__(self, status=200):
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def _http_error(url, code, msg='Not Found'):
    return urllib_error.HTTPError(url, code, msg, hdrs={}, fp=io.BytesIO(b'{"code":"unimplemented"}'))


class AntigravityArchiveProtocolCompatTests(unittest.TestCase):
    def setUp(self):
        with agy_app._bg_archive_lock:
            agy_app._ARCHIVED_BG_CONVERSATIONS.clear()
            agy_app._ARCHIVING_BG_INFLIGHT.clear()
            agy_app._UNARCHIVING_BG_INFLIGHT.clear()
            agy_app._UNARCHIVE_BG_ATTEMPTED_AT.clear()
            agy_app._ARCHIVE_RPC_PATH_BY_PORT.clear()
            agy_app._ARCHIVE_AUTH_VERIFIED.clear()
            agy_app._ARCHIVE_AUTH_BLOCKED_UNTIL.clear()
            agy_app._ARCHIVE_WARN_LAST_AT.clear()

    def tearDown(self):
        with agy_app._bg_archive_lock:
            agy_app._ARCHIVED_BG_CONVERSATIONS.clear()
            agy_app._ARCHIVING_BG_INFLIGHT.clear()
            agy_app._UNARCHIVING_BG_INFLIGHT.clear()
            agy_app._UNARCHIVE_BG_ATTEMPTED_AT.clear()
            agy_app._ARCHIVE_RPC_PATH_BY_PORT.clear()
            agy_app._ARCHIVE_AUTH_VERIFIED.clear()
            agy_app._ARCHIVE_AUTH_BLOCKED_UNTIL.clear()
            agy_app._ARCHIVE_WARN_LAST_AT.clear()

    def test_annotations_rpc_primary_path_payload_and_port_cache(self):
        conv1 = str(uuid.uuid4())
        conv2 = str(uuid.uuid4())
        seen = []

        def fake_urlopen(req, timeout=1.5):
            headers_low = {k.lower(): v for k, v in req.header_items()}
            seen.append((req.full_url, headers_low, json.loads(req.data.decode('utf-8'))))
            if req.full_url.endswith(agy_app._ARCHIVE_RPC_ANNOTATIONS_PATH):
                return _FakeResp(200)
            raise AssertionError(f'Unexpected URL: {req.full_url}')

        hubs = [{'http_port': 54320, 'csrf_token': 'tok-ls'}]
        with patch.object(agy_app, '_discover_all_daemon_hubs', return_value=hubs), \
                patch('urllib.request.urlopen', side_effect=fake_urlopen):
            self.assertTrue(agy_app.hide_background_conversation(conv1, force=True))
            self.assertEqual(len(seen), 1)
            self.assertEqual(
                seen[0][2],
                {'cascadeId': conv1, 'annotations': {'archived': True}, 'mergeAnnotations': True},
            )
            self.assertEqual(seen[0][1].get('x-codeium-csrf-token'), 'tok-ls')
            self.assertEqual(seen[0][1].get('x-antigravity-csrf-token'), 'tok-ls')
            self.assertTrue(agy_app.hide_background_conversation(conv2, force=True))
            self.assertEqual(len(seen), 2)
            self.assertEqual(
                agy_app._ARCHIVE_RPC_PATH_BY_PORT[54320],
                agy_app._ARCHIVE_RPC_ANNOTATIONS_PATH,
            )

    def test_jetski_fallback_dual_csrf_headers_and_port_cache(self):
        conv1 = str(uuid.uuid4())
        conv2 = str(uuid.uuid4())
        seen = []

        def fake_urlopen(req, timeout=1.5):
            headers_low = {k.lower(): v for k, v in req.header_items()}
            seen.append((req.full_url, headers_low, json.loads(req.data.decode('utf-8'))))
            self.assertEqual(headers_low.get('x-codeium-csrf-token'), 'tok-jetski')
            self.assertEqual(headers_low.get('x-antigravity-csrf-token'), 'tok-jetski')
            if req.full_url.endswith(agy_app._ARCHIVE_RPC_ANNOTATIONS_PATH):
                raise _http_error(req.full_url, 404, 'Not Found')
            if req.full_url.endswith('/product.v1.ConversationService/UpdateConversation'):
                raise _http_error(req.full_url, 404, 'Not Found')
            if req.full_url.endswith('/jetski.product.v1.ConversationService/UpdateConversation'):
                return _FakeResp(200)
            raise AssertionError(f'Unexpected URL: {req.full_url}')

        hubs = [{'http_port': 54321, 'csrf_token': 'tok-jetski'}]
        with patch.object(agy_app, '_discover_all_daemon_hubs', return_value=hubs), \
                patch('urllib.request.urlopen', side_effect=fake_urlopen):
            self.assertTrue(agy_app.hide_background_conversation(conv1, force=True))
            # First call probed LanguageServer annotations (404), /product.v1... (404), then succeeded on /jetski.product.v1...
            self.assertEqual(len(seen), 3)
            self.assertTrue(seen[0][0].endswith(agy_app._ARCHIVE_RPC_ANNOTATIONS_PATH))
            self.assertTrue(seen[1][0].endswith('/product.v1.ConversationService/UpdateConversation'))
            self.assertTrue(seen[2][0].endswith('/jetski.product.v1.ConversationService/UpdateConversation'))
            self.assertEqual(seen[2][2], {'conversationId': conv1, 'annotations': {'archived': True}})

            # Second call on the same port hits cached /jetski.product.v1... directly in 1 request.
            self.assertTrue(agy_app.hide_background_conversation(conv2, force=True))
            self.assertEqual(len(seen), 4)
            self.assertTrue(seen[3][0].endswith('/jetski.product.v1.ConversationService/UpdateConversation'))

    def test_cached_path_falls_back_when_hub_switches_protocol(self):
        conv = str(uuid.uuid4())
        agy_app._remember_archive_path(54322, '/jetski.product.v1.ConversationService/UpdateConversation')
        seen_urls = []

        def fake_urlopen(req, timeout=1.5):
            seen_urls.append(req.full_url)
            if req.full_url.endswith('/jetski.product.v1.ConversationService/UpdateConversation'):
                raise _http_error(req.full_url, 404, 'Not Found')
            if req.full_url.endswith(agy_app._ARCHIVE_RPC_ANNOTATIONS_PATH):
                raise _http_error(req.full_url, 404, 'Not Found')
            return _FakeResp(200)

        hubs = [{'http_port': 54322, 'csrf_token': 'tok-prod'}]
        with patch.object(agy_app, '_discover_all_daemon_hubs', return_value=hubs), \
                patch('urllib.request.urlopen', side_effect=fake_urlopen):
            self.assertTrue(agy_app.hide_background_conversation(conv, force=True))
            self.assertEqual(
                [u.split('54322', 1)[1] for u in seen_urls],
                [
                    '/jetski.product.v1.ConversationService/UpdateConversation',
                    agy_app._ARCHIVE_RPC_ANNOTATIONS_PATH,
                    '/product.v1.ConversationService/UpdateConversation',
                ],
            )
            self.assertEqual(
                agy_app._ARCHIVE_RPC_PATH_BY_PORT[54322],
                '/product.v1.ConversationService/UpdateConversation',
            )

    def test_unhide_reuses_dual_path_and_dual_csrf_headers(self):
        conv = str(uuid.uuid4())
        agy_app._ARCHIVED_BG_CONVERSATIONS[conv] = True
        calls = []

        class _JetskiHandler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get('Content-Length') or 0)
                body = json.loads(self.rfile.read(length).decode('utf-8'))
                calls.append((
                    self.path,
                    self.headers.get('x-codeium-csrf-token'),
                    self.headers.get('x-antigravity-csrf-token'),
                    body,
                ))
                if self.path != '/jetski.product.v1.ConversationService/UpdateConversation':
                    self.send_response(404)
                    self.end_headers()
                    return
                if self.headers.get('x-codeium-csrf-token') != 'real-csrf':
                    self.send_response(401)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.end_headers()
                self.wfile.write(b'{}')

            def log_message(self, *_args):
                pass

        srv = HTTPServer(('127.0.0.1', 0), _JetskiHandler)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        threading.Thread(target=srv.serve_forever, kwargs={'poll_interval': 0.02}, daemon=True).start()

        hubs = [{'http_port': srv.server_port, 'csrf_token': 'real-csrf'}]
        with patch.object(agy_app, '_discover_all_daemon_hubs', return_value=hubs):
            self.assertTrue(agy_app.unhide_background_conversation(conv))
        self.assertEqual(len(calls), 3)
        self.assertEqual(calls[2][0], '/jetski.product.v1.ConversationService/UpdateConversation')
        self.assertEqual(calls[2][1], 'real-csrf')
        self.assertEqual(calls[2][2], 'real-csrf')
        self.assertEqual(calls[2][3], {'conversationId': conv, 'annotations': {'archived': False}})
        self.assertNotIn(conv, agy_app._ARCHIVED_BG_CONVERSATIONS)

    def test_auth_401_trips_circuit_breaker_and_resets_on_new_csrf_token(self):
        conv1 = str(uuid.uuid4())
        conv2 = str(uuid.uuid4())
        conv3 = str(uuid.uuid4())
        seen = []

        def fake_urlopen(req, timeout=1.5):
            seen.append((req.full_url, req.get_header('X-codeium-csrf-token')))
            if req.get_header('X-codeium-csrf-token') == 'tok-v1':
                raise _http_error(req.full_url, 401, 'Unauthorized')
            return _FakeResp(200)

        hubs_v1 = [{'http_port': 55666, 'csrf_token': 'tok-v1'}]
        with patch.object(agy_app, '_discover_all_daemon_hubs', return_value=hubs_v1), \
                patch('urllib.request.urlopen', side_effect=fake_urlopen), \
                self.assertLogs(agy_app.__name__, level=logging.WARNING) as logs:
            self.assertFalse(agy_app.hide_background_conversation(conv1, force=True))
            self.assertTrue(agy_app.is_archive_auth_blocked())
            # Second conversation on same (port, token) skips HTTP entirely and emits no extra warning.
            self.assertFalse(agy_app.hide_background_conversation(conv2, force=True))

        self.assertEqual(len(logs.output), 1)
        self.assertIn('auth rejected', logs.output[0])
        self.assertEqual(len(seen), 3)  # Only conv1 probed the 3 paths; conv2 did 0 HTTP calls.

        # Restarted hub with a fresh CSRF token bypasses the old cooldown immediately.
        hubs_v2 = [{'http_port': 55666, 'csrf_token': 'tok-v2'}]
        with patch.object(agy_app, '_discover_all_daemon_hubs', return_value=hubs_v2), \
                patch('urllib.request.urlopen', side_effect=fake_urlopen):
            self.assertFalse(agy_app.is_archive_auth_blocked())
            self.assertTrue(agy_app.hide_background_conversation(conv3, force=True))
        self.assertEqual(len(seen), 4)

    def test_all_hubs_fail_emits_rate_limited_warning(self):
        conv = str(uuid.uuid4())
        hubs = [{'http_port': 55555, 'csrf_token': 'tok-fail'}]

        def always_404(req, timeout=1.5):
            raise _http_error(req.full_url, 404, 'Not Found')

        with patch.object(agy_app, '_discover_all_daemon_hubs', return_value=hubs), \
                patch('urllib.request.urlopen', side_effect=always_404), \
                self.assertLogs(agy_app.__name__, level=logging.WARNING) as logs:
            self.assertFalse(agy_app.hide_background_conversation(conv, force=True))
            # Second failure within _ARCHIVE_WARN_INTERVAL should be throttled.
            with agy_app._bg_archive_lock:
                agy_app._ARCHIVING_BG_INFLIGHT.clear()
            self.assertFalse(agy_app.hide_background_conversation(conv, force=True))

        self.assertEqual(len(logs.output), 1)
        self.assertIn(conv, logs.output[0])
        self.assertIn('404', logs.output[0])

    def test_hide_skips_rpc_when_conversation_already_archived_on_disk(self):
        conv = str(uuid.uuid4())
        with tempfile.TemporaryDirectory() as root:
            gemini = Path(root) / '.gemini'
            ann = gemini / 'antigravity' / 'annotations' / f'{conv}.pbtxt'
            ann.parent.mkdir(parents=True, exist_ok=True)
            ann.write_text('title: "worker"\narchived: true\n', encoding='utf-8')
            hubs = [{'http_port': 54325, 'csrf_token': 'tok-ls'}]
            with patch.object(agy_app, '_discover_all_daemon_hubs', return_value=hubs), \
                    patch('urllib.request.urlopen', side_effect=AssertionError('must not call RPC')):
                self.assertTrue(agy_app.hide_background_conversation(conv, gemini_home=gemini, force=True))
                self.assertIn(conv, agy_app._ARCHIVED_BG_CONVERSATIONS)

    def test_hide_refuses_to_archive_running_or_awaiting_conversation(self):
        conv = str(uuid.uuid4())
        hubs = [{'http_port': 54326, 'csrf_token': 'tok-ls'}]
        for probe_state in (
            {'known': True, 'running': True, 'idle': False, 'tail_awaiting_reply': False, 'status_unknown': False},
            {'known': True, 'running': False, 'idle': True, 'tail_awaiting_reply': True, 'status_unknown': False},
            {'known': False, 'running': False, 'idle': False, 'tail_awaiting_reply': False, 'status_unknown': True},
        ):
            with self.subTest(probe_state=probe_state):
                with agy_app._bg_archive_lock:
                    agy_app._ARCHIVING_BG_INFLIGHT.clear()
                with patch.object(agy_sessions, 'is_conversation_archived', return_value=False), \
                        patch.object(agy_sessions, 'probe_conversation_status', return_value=probe_state), \
                        patch.object(agy_app, '_discover_all_daemon_hubs', return_value=hubs), \
                        patch('urllib.request.urlopen', side_effect=AssertionError('must not cancel running cascade')):
                    self.assertFalse(agy_app.hide_background_conversation(conv, force=True))

    def test_per_conversation_404_after_verified_hub_does_not_trip_auth_cooldown(self):
        ok_conv = str(uuid.uuid4())
        missing_conv = str(uuid.uuid4())
        hubs = [{'http_port': 54327, 'csrf_token': 'tok-valid'}]
        seen = []

        def fake_urlopen(req, timeout=1.5):
            seen.append(req.full_url)
            body = json.loads(req.data.decode('utf-8'))
            cid = body.get('cascadeId') or body.get('conversationId')
            if req.full_url.endswith(agy_app._ARCHIVE_RPC_ANNOTATIONS_PATH):
                if cid == ok_conv:
                    return _FakeResp(200)
                raise urllib_error.HTTPError(
                    req.full_url, 404, 'Not Found', hdrs={},
                    fp=io.BytesIO(b'{"code":"not_found","message":"conversation not found"}'),
                )
            raise _http_error(req.full_url, 401, 'Unauthorized')

        with patch.object(agy_app, '_discover_all_daemon_hubs', return_value=hubs), \
                patch('urllib.request.urlopen', side_effect=fake_urlopen):
            self.assertTrue(agy_app.hide_background_conversation(ok_conv, force=True))
            self.assertFalse(agy_app.hide_background_conversation(missing_conv, force=True))
            self.assertFalse(agy_app.is_archive_auth_blocked())
        # Must NOT have fallen through to legacy /jetski 401 path after not_found on annotations RPC.
        self.assertEqual(len(seen), 2)
        self.assertTrue(all(u.endswith(agy_app._ARCHIVE_RPC_ANNOTATIONS_PATH) for u in seen))


class AntigravityBackfillAndDeployArchiveTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.data = self.root / 'data'
        self.data.mkdir(parents=True)
        self.gemini = self.root / '.gemini'
        self.workspace = self.root / 'proj'
        self.workspace.mkdir()
        self.store = WorktreeStore(self.data)
        for target, attr, val in [
            (paths, 'DATA_DIR', self.data),
            (session_hosts, 'DATA_DIR', self.data),
            (session_hosts, 'DB', self.data / 'session-hosts.sqlite3'),
            (agy_sessions, 'GEMINI_HOME', self.gemini),
        ]:
            p = patch.object(target, attr, val)
            p.start()
            self.addCleanup(p.stop)
        self.board = SimpleNamespace(
            lock=threading.RLock(),
            worktree_store=self.store,
            sessions={},
            followups={},
            excluded_sessions=set(),
            antigravity_transcripts={},
            read_markers={},
            bump_event_seq=Mock(),
        )

    def _wait_backfill_idle(self, timeout=3.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            state = getattr(self.board, '_agy_archive_backfill', None)
            if not isinstance(state, dict):
                return True
            with state['lock']:
                worker = state['worker']
                if not state['queue'] and (worker is None or not worker.is_alive()):
                    return True
            time.sleep(0.01)
        return False

    def test_full_sync_backfills_missed_workers_and_settled_deploy_sequentially(self):
        root_native = str(uuid.uuid4())
        root_sid = session_hosts.register('antigravity', root_native, str(self.workspace))
        daily = dict(teams.daily_dev_preset())
        teams.enable_team_session(root_sid, daily, data_dir=self.data)

        worker_natives = [str(uuid.uuid4()) for _ in range(6)]
        for idx, wn in enumerate(worker_natives):
            wsid = session_hosts.register('antigravity', wn, str(self.workspace))
            teams.bind_worker_session(root_sid, f'role-{idx}', wsid, 'antigravity', wn, data_dir=self.data)

        # Worker waiting on desktop question must NOT be archived.
        awaiting_native = str(uuid.uuid4())
        awaiting_sid = session_hosts.register('antigravity', awaiting_native, str(self.workspace))
        teams.bind_worker_session(root_sid, 'role-q', awaiting_sid, 'antigravity', awaiting_native, data_dir=self.data)
        self.board.sessions[awaiting_sid] = {
            'session_id': awaiting_sid, 'provider': 'antigravity', 'native_session_id': awaiting_native,
            'is_team_worker': True, 'status': 'running', 'desktop_awaiting_question': True,
        }

        # Already archived worker must NOT be re-archived.
        archived_native = str(uuid.uuid4())
        archived_sid = session_hosts.register('antigravity', archived_native, str(self.workspace))
        teams.bind_worker_session(root_sid, 'role-done', archived_sid, 'antigravity', archived_native, data_dir=self.data)

        # Integrator with 1 settled deploy, 1 blocked deploy, and 1 active/running deploy.
        settled_native = str(uuid.uuid4())
        settled_sid = session_hosts.register('antigravity', settled_native, str(self.workspace))
        blocked_native = str(uuid.uuid4())
        blocked_sid = session_hosts.register('antigravity', blocked_native, str(self.workspace))
        running_native = str(uuid.uuid4())
        running_sid = session_hosts.register('antigravity', running_native, str(self.workspace))

        integ = worktree_integrator.ensure_repo_integrator(self.store, self.workspace, host='antigravity')
        active_batch_id = str(uuid.uuid4())
        batches = [
            {
                'batch_id': str(uuid.uuid4()), 'batch_seq': 1, 'kind': 'deploy', 'state': 'settled',
                'run_session_id': settled_sid, 'launch_id': str(uuid.uuid4()),
                'batch_size': 1, 'target_branch': 'main', 'target_commit': 'abc', 'job_ids': [],
                'source_sessions': [], 'sources': [], 'message': 'ok',
                'queued_at': 1.0, 'started_at': 1.0, 'completed_at': 2.0, 'post_deploy_commit': None,
            },
            {
                'batch_id': str(uuid.uuid4()), 'batch_seq': 2, 'kind': 'deploy', 'state': 'blocked',
                'run_session_id': blocked_sid, 'launch_id': str(uuid.uuid4()),
                'batch_size': 1, 'target_branch': 'main', 'target_commit': 'abc', 'job_ids': [],
                'source_sessions': [], 'sources': [], 'message': 'blocked',
                'queued_at': 3.0, 'started_at': 3.0, 'completed_at': 4.0, 'post_deploy_commit': None,
            },
            {
                'batch_id': active_batch_id, 'batch_seq': 3, 'kind': 'deploy', 'state': 'started',
                'run_session_id': running_sid, 'launch_id': str(uuid.uuid4()),
                'batch_size': 1, 'target_branch': 'main', 'target_commit': 'abc', 'job_ids': [],
                'source_sessions': [], 'sources': [], 'message': 'running',
                'queued_at': 5.0, 'started_at': 5.0, 'completed_at': None, 'post_deploy_commit': None,
            },
        ]
        self.store.update_repo_integrator(
            str(self.workspace.resolve()), status='deploying', active_batch_id=active_batch_id,
            active_run_session_id=running_sid, meta={**integ['meta'], 'batches': batches},
        )

        discovered = [
            {'native_session_id': root_native, 'title': '主会话', 'cwd': str(self.workspace), 'updated_at': 10.0, 'archived': False},
            *[
                {'native_session_id': wn, 'title': f'worker-{i}', 'cwd': str(self.workspace), 'updated_at': 10.0 + i, 'archived': False}
                for i, wn in enumerate(worker_natives)
            ],
            {'native_session_id': awaiting_native, 'title': 'worker-q', 'cwd': str(self.workspace), 'updated_at': 20.0, 'archived': False},
            {'native_session_id': archived_native, 'title': 'worker-archived', 'cwd': str(self.workspace), 'updated_at': 21.0, 'archived': True},
            {'native_session_id': settled_native, 'title': 'Tower 主干部署第 1 批', 'cwd': str(self.workspace), 'updated_at': 22.0, 'archived': False, 'running': False, 'idle': True},
            {'native_session_id': blocked_native, 'title': 'Tower 主干部署第 2 批', 'cwd': str(self.workspace), 'updated_at': 23.0, 'archived': False, 'running': False, 'idle': True},
            {'native_session_id': running_native, 'title': 'Tower 主干部署第 3 批', 'cwd': str(self.workspace), 'updated_at': 24.0, 'archived': False, 'running': True, 'idle': False},
        ]

        archived_order = []
        active_concurrency = 0
        max_concurrency = 0
        probe_lock = threading.Lock()

        def fake_hide(native_id, *, gemini_home=None, force=False, **_kwargs):
            nonlocal active_concurrency, max_concurrency
            with probe_lock:
                active_concurrency += 1
                max_concurrency = max(max_concurrency, active_concurrency)
            time.sleep(0.005)
            with probe_lock:
                archived_order.append((native_id, force))
                active_concurrency -= 1
            return True

        with patch.object(agy_sessions, 'discover_sessions', return_value=(discovered, set())), \
                patch.object(agy_sessions, 'drain_unarchived_background_ids', return_value=[]), \
                patch.object(agy_watch, 'BACKFILL_ARCHIVE_INTERVAL', 0.0), \
                patch.object(agy_watch, 'hide_background_conversation', side_effect=fake_hide):
            agy_watch.sync_antigravity_sessions(self.board, gemini_home=self.gemini)
            self.assertTrue(self._wait_backfill_idle())

        # Strictly sequential execution (single background worker, max concurrency == 1).
        self.assertEqual(max_concurrency, 1)
        archived_ids = {nid for nid, _ in archived_order}
        self.assertEqual(archived_ids, set(worker_natives) | {settled_native})
        self.assertNotIn(root_native, archived_ids)
        self.assertNotIn(awaiting_native, archived_ids)
        self.assertNotIn(archived_native, archived_ids)
        self.assertNotIn(blocked_native, archived_ids)
        self.assertNotIn(running_native, archived_ids)
        # Tower board still keeps the settled deploy session record.
        self.assertIn(settled_sid, self.board.sessions)

    def test_backfill_retries_failed_items_after_interval(self):
        natives = [str(uuid.uuid4()) for _ in range(4)]
        attempts = {nid: 0 for nid in natives}

        def flaky_hide(native_id, **_kwargs):
            attempts[native_id] += 1
            return attempts[native_id] >= 2

        with patch.object(agy_watch, 'BACKFILL_ARCHIVE_INTERVAL', 0.0), \
                patch.object(agy_watch, 'BACKFILL_RETRY_INTERVAL', 60.0), \
                patch.object(agy_watch, 'hide_background_conversation', side_effect=flaky_hide):
            agy_watch._dispatch_archive_candidates(
                self.board, [(nid, True) for nid in natives], gemini_home=self.gemini,
            )
            self.assertTrue(self._wait_backfill_idle())
            self.assertEqual(set(self.board._agy_archive_backfill['retry'].keys()), set(natives))

            # Immediately after failure, 60s backoff must prevent premature retry.
            agy_watch._maybe_retry_archive_backfill(self.board)
            self.assertTrue(self._wait_backfill_idle())
            self.assertTrue(all(v == 1 for v in attempts.values()))

            # Once backoff interval elapses, retry runs and clears the retry map.
            self.board._agy_archive_backfill['last_retry_at'] -= 61.0
            agy_watch._maybe_retry_archive_backfill(self.board)
            self.assertTrue(self._wait_backfill_idle())
            self.assertEqual(self.board._agy_archive_backfill['retry'], {})
            self.assertTrue(all(v == 2 for v in attempts.values()))

    def test_integrator_finish_archives_only_settled_antigravity_deploy(self):
        root = str(self.workspace.resolve())
        integ = worktree_integrator.ensure_repo_integrator(self.store, root, host='antigravity')

        def setup_active_batch(sid, *, provider='antigravity', status='completed', awaiting_q=False):
            batch_id = str(uuid.uuid4())
            now = time.time()
            with self.store._write() as conn:
                lease = self.store._acquire_lease_in_tx(conn, root, 'deploy', batch_id, integ['session_id'], now, 120.0)
                row = worktree_integrator._read_integrator(self.store, conn, root)
                batch = {
                    'batch_id': batch_id, 'batch_seq': row['meta'].get('next_batch_seq', 1),
                    'kind': 'deploy', 'state': 'started', 'run_session_id': sid,
                    'launch_id': str(uuid.uuid4()), 'batch_size': 0, 'target_branch': 'main',
                    'target_commit': 'head123', 'job_ids': [], 'source_sessions': [], 'sources': [],
                    'message': 'running', 'queued_at': now, 'started_at': now, 'completed_at': None,
                    'post_deploy_commit': None, 'lease_acquired_at': lease['acquired_at'],
                }
                worktree_integrator._save_batch(self.store, conn, row, batch, new=True)
            self.board.sessions[sid] = {
                'session_id': sid,
                'provider': provider,
                'native_session_id': sid.split(':', 1)[1] if ':' in sid else sid,
                'status': status,
                'desktop_awaiting_question': awaiting_q,
            }
            return batch_id

        # 1) Cleanly settled Antigravity deploy -> archives sidebar, keeps board record.
        ok_native = str(uuid.uuid4())
        ok_sid = f'antigravity:{ok_native}'
        ok_batch = setup_active_batch(ok_sid, provider='antigravity', status='completed')
        with patch.object(agy_app, 'schedule_hide_background_conversation') as hide_mock:
            self.assertTrue(worktree_integrator._finish(self.board, root, ok_batch))
        hide_mock.assert_called_once_with(ok_native, force=True)
        self.assertIn(ok_sid, self.board.sessions)

        # 2) Blocked/failed Antigravity deploy -> NEVER archived.
        fail_native = str(uuid.uuid4())
        fail_sid = f'antigravity:{fail_native}'
        fail_batch = setup_active_batch(fail_sid, provider='antigravity', status='completed')
        with patch.object(agy_app, 'schedule_hide_background_conversation') as hide_mock:
            self.assertTrue(worktree_integrator._finish(self.board, root, fail_batch, error='部署受阻'))
        hide_mock.assert_not_called()

        # 3) Running or desktop_awaiting_question Antigravity deploy -> NEVER archived.
        q_native = str(uuid.uuid4())
        q_sid = f'antigravity:{q_native}'
        q_batch = setup_active_batch(q_sid, provider='antigravity', status='completed', awaiting_q=True)
        with patch.object(agy_app, 'schedule_hide_background_conversation') as hide_mock:
            self.assertTrue(worktree_integrator._finish(self.board, root, q_batch))
        hide_mock.assert_not_called()

        # 4) Codex deploy -> NEVER calls Antigravity archive.
        codex_sid = str(uuid.uuid4())
        codex_batch = setup_active_batch(codex_sid, provider='codex', status='completed')
        with patch.object(agy_app, 'schedule_hide_background_conversation') as hide_mock:
            self.assertTrue(worktree_integrator._finish(self.board, root, codex_batch))
        hide_mock.assert_not_called()

        # 5) Deferred local install later completes ('ok') -> transitions to settled and archives.
        def_native = str(uuid.uuid4())
        def_sid = f'antigravity:{def_native}'
        def_batch = setup_active_batch(def_sid, provider='antigravity', status='completed')
        with patch.object(agy_app, 'schedule_hide_background_conversation') as hide_mock:
            worktree_integrator._finish(
                self.board, root, def_batch,
                error='本机安装待空闲生效',
                deferred_install={'status': 'waiting', 'started_at': time.time(), 'source': 'marker'},
            )
        hide_mock.assert_not_called()

        with patch.object(agy_app, 'schedule_hide_background_conversation') as hide_mock:
            worktree_integrator._apply_deferred_install_outcome(
                self.board, self.store, root, def_batch,
                {'status': 'ok', 'completed_at': time.time(), 'version': '1.0.99'},
            )
        hide_mock.assert_called_once_with(def_native, force=True)

    def test_backfill_bails_immediately_when_hub_is_auth_blocked(self):
        ids = [str(uuid.uuid4()) for _ in range(8)]
        attempts = []

        def fake_hide(native_id, *, gemini_home=None, force=False, **_kwargs):
            attempts.append(native_id)
            return False

        with patch.object(agy_watch, 'hide_background_conversation', side_effect=fake_hide), \
                patch.object(agy_watch, 'is_archive_auth_blocked', return_value=True), \
                patch.object(agy_watch, 'BACKFILL_ARCHIVE_INTERVAL', 0.0):
            agy_watch._enqueue_archive_backfill(
                self.board, [(nid, True) for nid in ids], gemini_home=self.gemini,
            )
            self.assertTrue(self._wait_backfill_idle())

        # Bailed after the very first failure instead of spinning through all 8 items.
        self.assertEqual(len(attempts), 1)
        state = agy_watch._archive_backfill_state(self.board)
        self.assertEqual(set(state['retry'].keys()), set(ids))
        self.assertFalse(state['queue'])

        # Retry tick while still auth-blocked does not spawn a new worker.
        state['last_retry_at'] = 0.0
        with patch.object(agy_watch, 'hide_background_conversation', side_effect=fake_hide), \
                patch.object(agy_watch, 'is_archive_auth_blocked', return_value=True):
            agy_watch._maybe_retry_archive_backfill(self.board)
        self.assertEqual(len(attempts), 1)

    def test_sync_and_backfill_defer_active_running_team_worker_until_idle(self):
        root_native = str(uuid.uuid4())
        worker_native = str(uuid.uuid4())
        root_sid = session_hosts.register('antigravity', root_native, str(self.workspace))
        worker_sid = session_hosts.register('antigravity', worker_native, str(self.workspace))
        teams.enable_team_session(root_sid, dict(teams.daily_dev_preset()), data_dir=self.data)
        teams.bind_worker_session(root_sid, 'coder', worker_sid, 'antigravity', worker_native, data_dir=self.data)

        # Active sidecar worker must NOT be archived during sync or backfill retry.
        self.board.sessions[worker_sid] = {
            'session_id': worker_sid, 'provider': 'antigravity', 'native_session_id': worker_native,
            'is_team_worker': True, 'status': 'running',
        }
        self.board.followups[worker_sid] = {
            'provider': 'antigravity', 'transport': 'app_sidecar', 'status': 'running',
            'internal_team_step': True,
        }
        discovered_running = [
            {'native_session_id': root_native, 'title': '主会话', 'cwd': str(self.workspace), 'updated_at': 10.0, 'archived': False},
            {'native_session_id': worker_native, 'title': 'worker', 'cwd': str(self.workspace), 'updated_at': 11.0, 'archived': False, 'running': True, 'idle': False},
        ]
        with patch.object(agy_sessions, 'discover_sessions', return_value=(discovered_running, set())), \
                patch.object(agy_sessions, 'drain_unarchived_background_ids', return_value=[]), \
                patch.object(agy_watch, 'schedule_hide_background_conversation') as hide_mock:
            agy_watch.sync_antigravity_sessions(self.board, gemini_home=self.gemini)
        hide_mock.assert_not_called()

        # Backfill worker must also defer an active worker instead of calling hide_background_conversation.
        called = []
        with patch.object(agy_watch, 'BACKFILL_ARCHIVE_INTERVAL', 0.0), \
                patch.object(agy_watch, 'hide_background_conversation', side_effect=lambda nid, **_: called.append(nid) or True):
            agy_watch._enqueue_archive_backfill(self.board, [(worker_native, True)], gemini_home=self.gemini)
            self.assertTrue(self._wait_backfill_idle())
        self.assertEqual(called, [])
        self.assertIn(worker_native, self.board._agy_archive_backfill['retry'])

        # Once the worker completes and becomes idle, backfill retry archives it cleanly.
        self.board.sessions[worker_sid]['status'] = 'completed'
        self.board.followups[worker_sid]['status'] = 'completed'
        self.board._agy_archive_backfill['last_retry_at'] -= 61.0
        with patch.object(agy_watch, 'BACKFILL_ARCHIVE_INTERVAL', 0.0), \
                patch.object(agy_watch, 'hide_background_conversation', side_effect=lambda nid, **_: called.append(nid) or True):
            agy_watch._maybe_retry_archive_backfill(self.board)
            self.assertTrue(self._wait_backfill_idle())
        self.assertEqual(called, [worker_native])
        self.assertNotIn(worker_native, self.board._agy_archive_backfill['retry'])


if __name__ == '__main__':
    unittest.main()
