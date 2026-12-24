"""The board's request handler: the base class (transport, event stream, reading request bodies) and
Handler, which combines it with the per-domain handlers of tatai.web.handlers.

do_GET, do_HEAD, do_POST and do_PUT check the Host header and look the path up in the route tables of
tatai.web.routes."""
import gzip
import hashlib
from http.server import BaseHTTPRequestHandler
import json
import math
import select
import socket
import time
from urllib.parse import parse_qs, urlsplit

from tatai import paths
from tatai.core.board import Board, CLIENT_DISCONNECT_ERRORS, VIEWER_ID_RE
from tatai.remote.routes import PANEL_LIST_PATH
from tatai.web.auth import Principal, authorize_request, header_values, is_page_path, read_auth_enforce, resolve_principal
from tatai.web.handlers.admin import AdminHandlers
from tatai.web.handlers.antigravity import AntigravityHandlers
from tatai.web.handlers.capability_sync import CapabilitySyncHandlers
from tatai.web.handlers.claude import ClaudeHandlers
from tatai.web.handlers.codex import CodexHandlers
from tatai.web.handlers.extension_panels import ExtensionPanelHandlers
from tatai.web.handlers.feishu import FeishuHandlers
from tatai.web.handlers.followups import FollowupHandlers
from tatai.web.handlers.peers import PeerHandlers
from tatai.web.handlers.permissions import PermissionHandlers
from tatai.web.handlers.remote import RemoteHandlers
from tatai.web.handlers.schedules import ScheduleHandlers
from tatai.web.handlers.sessions import SessionHandlers
from tatai.web.handlers.shares import ShareHandlers, _share_guest_event_signature
from tatai.web.handlers.teams import TeamHandlers
from tatai.web.handlers.todo_sink import TodoSinkHandlers
from tatai.web.handlers.trae import TraeHandlers
from tatai.web.routes import HUMAN_INPUTS_PATH_RE, GET_ROUTES, PEER_PROXY_RE, POST_ROUTES, PUT_ROUTES, route


EVENT_PING = 15
EVENT_STREAM_SECONDS = 1800
GZIP_MIN_BYTES = 1024


def _viewer_socket_closed(conn):
    """Peek at an idle viewer socket without consuming data or changing its mode."""
    try:
        if not select.select([conn], [], [], 0)[0]:
            return False
        return conn.recv(1, socket.MSG_PEEK | getattr(socket, 'MSG_DONTWAIT', 0)) == b''
    except BlockingIOError:
        return False
    except (AttributeError, TypeError, ValueError):
        return False
    except (ConnectionResetError, BrokenPipeError, OSError):
        return True


def _accepts_gzip(headers):
    """True only when incoming Accept-Encoding explicitly allows gzip with q > 0."""
    if headers is None:
        return False
    raw_values = headers.get_all('Accept-Encoding') if hasattr(headers, 'get_all') else None
    if raw_values:
        raw = ','.join(str(v) for v in raw_values if isinstance(v, str) and v)
    else:
        single = headers.get('Accept-Encoding') if hasattr(headers, 'get') else None
        raw = single if isinstance(single, str) else ''
    if not raw:
        return False
    gzip_q = None
    for part in raw.split(','):
        token = part.strip()
        if not token:
            continue
        segments = [seg.strip() for seg in token.split(';')]
        encoding = segments[0].lower()
        if encoding != 'gzip':
            continue
        q = 1.0
        for param in segments[1:]:
            if param.lower().startswith('q='):
                try:
                    q = float(param[2:].strip())
                    if math.isnan(q):
                        q = 0.0
                except ValueError:
                    q = 0.0
                break
        gzip_q = q
    return gzip_q is not None and gzip_q > 0.0


def _etag_matches(if_none_match, etag):
    if not if_none_match or not etag:
        return False
    target = etag[2:] if etag.startswith(('W/', 'w/')) else etag
    for raw_tag in if_none_match.split(','):
        tag = raw_tag.strip()
        if tag == '*':
            return True
        if tag.startswith(('W/', 'w/')):
            tag = tag[2:]
        if tag == target:
            return True
    return False


class BaseHandler(BaseHTTPRequestHandler):
    """Writing responses, the event stream, host checks and reading request bodies."""

    def log_message(self, format_string, *args):
        return

    def _close_after_disconnect(self):
        self.close_connection = True
        record = getattr(getattr(self, 'server', None), 'record_client_disconnect', None)
        if callable(record):
            record()

    def handle_one_request(self):
        try:
            super().handle_one_request()
        except CLIENT_DISCONNECT_ERRORS:
            self._close_after_disconnect()

    def send_bytes(self, status, data, content_type, cache='no-store', extra_headers=None):
        try:
            self.send_response(status)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(data)))
            self.send_header('Cache-Control', cache)
            self.send_header('X-Content-Type-Options', 'nosniff')
            for header_name, header_value in (extra_headers or {}).items():
                self.send_header(header_name, header_value)
            self.end_headers()
            if getattr(self, 'command', 'GET') != 'HEAD':
                self.wfile.write(data)
                flush = getattr(self.wfile, 'flush', None)
                if callable(flush):
                    flush()
        except CLIENT_DISCONNECT_ERRORS:
            self._close_after_disconnect()

    def send_cached_bytes(self, data, content_type, *, cache, etag=None, extra_headers=None, compress=False):
        tag = etag or f'"{hashlib.sha256(data).hexdigest()[:32]}"'
        headers = dict(extra_headers or {})
        if compress:
            headers.setdefault('Vary', 'Accept-Encoding')
        inm = self.headers.get('If-None-Match') if getattr(self, 'headers', None) is not None else None
        if getattr(self, 'command', 'GET') in {'GET', 'HEAD'} and _etag_matches(inm, tag):
            self._send_not_modified(tag, cache, headers)
            return
        body = data
        if compress and len(body) >= GZIP_MIN_BYTES and _accepts_gzip(getattr(self, 'headers', None)):
            body = gzip.compress(body, compresslevel=1 if len(body) >= 65536 else 5, mtime=0)
            headers['Content-Encoding'] = 'gzip'
        headers['ETag'] = tag
        self.send_bytes(200, body, content_type, cache=cache, extra_headers=headers)

    def _send_not_modified(self, tag, cache, extra_headers):
        try:
            self.send_response(304)
            self.send_header('Cache-Control', cache)
            self.send_header('ETag', tag)
            self.send_header('X-Content-Type-Options', 'nosniff')
            for header_name, header_value in (extra_headers or {}).items():
                self.send_header(header_name, header_value)
            self.end_headers()
        except CLIENT_DISCONNECT_ERRORS:
            self._close_after_disconnect()

    def stream_events(self):
        """Server-sent events: one tiny message whenever the board changes; the browser then fetches.

        Each stream ends after 30 minutes and EventSource reconnects, so a
        stream never outlives a board restart or a stale tunnel for long.
        """
        board = self.server
        (seconds, ping) = (EVENT_STREAM_SECONDS, EVENT_PING)
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream; charset=utf-8')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Accel-Buffering', 'no')
        self.send_header('Connection', 'close')
        self.end_headers()
        self.close_connection = True
        if getattr(self, 'command', 'GET') == 'HEAD':
            return
        principal = self.current_principal()
        local = principal.is_local
        share_session = (principal.share_session_id if principal.kind == 'share_guest' else None)
        share_sig = (_share_guest_event_signature(board, principal.share_id, share_session)
                     if share_session else None)
        changes_since = (getattr(board, 'event_changes_since', None)
                         if principal.kind != 'share_guest' else None)
        include_peers = local and hasattr(board, 'peer_event_seq')
        viewer_id = None
        viewer_visible = True
        if local:
            query = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
            vid = query.get('vid', [''])
            if query.get('viewer') == ['1'] and len(vid) == 1 and VIEWER_ID_RE.fullmatch(vid[0]):
                viewer_id = vid[0]
                viewer_visible = query.get('visible', ['1']) == ['1']
        peer_seen = 0

        def peer_changed():
            return include_peers and board.peer_event_seq != peer_seen

        def pending_peers():
            if not peer_changed():
                return ()
            return tuple(snapshot for seq, snapshot in board.peer_event_snapshots.values() if seq > peer_seen)

        def write_peers(snapshots):
            fields = (
                'id', 'state', 'reason', 'mirrorRev', 'mirrorLive', 'eventToken', 'totalCount',
                'runningCount', 'unreadCount', 'pendingCount', 'attentionCount',
            )
            for snapshot in snapshots:
                payload = json.dumps({key: snapshot[key] for key in fields}, ensure_ascii=False)
                self.wfile.write(f'event: peer\ndata: {payload}\n\n'.encode())

        ends = time.monotonic() + seconds
        with board.events:
            seen = board.event_seq
            peers = pending_peers()
            if include_peers:
                peer_seen = board.peer_event_seq
        stream = None
        try:
            if viewer_id is not None:
                stream = board.register_local_viewer_stream(viewer_id, viewer_visible)
                if _viewer_socket_closed(getattr(self, 'connection', None)):
                    return
            self.wfile.write(('retry: 3000\ndata: %s.%s\n\n' % (board.booted_at, seen)).encode())
            write_peers(peers)
            self.wfile.flush()
            next_ping = time.monotonic() + ping
            while time.monotonic() < ends:
                with board.events:
                    timeout = max(0.0, min(next_ping, ends) - time.monotonic())
                    if viewer_id is not None:
                        timeout = min(1.0, timeout)
                    board.events.wait_for(
                        lambda: board.event_seq != seen or peer_changed(),
                        timeout=timeout,
                    )
                    current = board.event_seq
                    peers = pending_peers()
                    if include_peers:
                        peer_seen = board.peer_event_seq
                if viewer_id is not None and _viewer_socket_closed(getattr(self, 'connection', None)):
                    break
                if current != seen:
                    prev_seen, seen = seen, current
                    changed = True
                    if share_session:
                        next_sig = _share_guest_event_signature(board, principal.share_id, share_session)
                        changed = next_sig != share_sig
                        share_sig = next_sig
                    if changed:
                        if changes_since is not None:
                            scope, sids = changes_since(prev_seen, seen)
                            if scope == 'sids' and sids:
                                delta = json.dumps({'seq': seen, 'sids': sids}, separators=(',', ':'))
                                self.wfile.write(f'event: delta\ndata: {delta}\n\n'.encode())
                        self.wfile.write(('data: %s.%s\n\n' % (board.booted_at, seen)).encode())
                        next_ping = time.monotonic() + ping
                write_peers(peers)
                if time.monotonic() >= min(next_ping, ends):
                    self.wfile.write(b': ping\n\nevent: ping\ndata: {}\n\n')
                    next_ping = time.monotonic() + ping
                self.wfile.flush()
                if viewer_id is not None and _viewer_socket_closed(getattr(self, 'connection', None)):
                    break
        except (BrokenPipeError, ConnectionResetError, OSError):
            return
        finally:
            if viewer_id is not None:
                board.unregister_local_viewer_stream(viewer_id, stream)

    def send_json(self, status, value):
        encoded = json.dumps(value, ensure_ascii=False).encode('utf-8')
        extra = {'Vary': 'Accept-Encoding'}
        headers = getattr(self, 'headers', None)
        if status == 200 and getattr(self, 'command', 'GET') in {'GET', 'HEAD'}:
            tag = f'"{hashlib.sha256(encoded).hexdigest()[:24]}"'
            if headers is not None and _etag_matches(headers.get('If-None-Match'), tag):
                self._send_not_modified(tag, 'no-store', extra)
                return
            extra['ETag'] = tag
        if len(encoded) >= GZIP_MIN_BYTES and _accepts_gzip(headers):
            encoded = gzip.compress(encoded, compresslevel=1 if len(encoded) >= 65536 else 5, mtime=0)
            extra['Content-Encoding'] = 'gzip'
        self.send_bytes(status, encoded, 'application/json; charset=utf-8', extra_headers=extra)

    def _allowed_ports(self):
        ports = {paths.PORT}
        server_port = getattr(getattr(self, 'server', None), 'server_port', None)
        if isinstance(server_port, int) and not isinstance(server_port, bool) and server_port > 0:
            ports.add(server_port)
        return ports

    def valid_host(self):
        hosts = header_values(getattr(self, 'headers', None), 'Host')
        allowed = {paths.HOST} | {f'{paths.HOST}:{p}' for p in self._allowed_ports()}
        return len(hosts) == 1 and hosts[0] in allowed

    def _auth_enforce(self):
        auth = getattr(getattr(self, 'server', None), 'auth', None)
        return auth.enforce if auth is not None else read_auth_enforce()

    def _resolve_current_principal(self):
        server = getattr(self, 'server', None)
        auth = getattr(server, 'auth', None)
        share_store_fn = getattr(server, 'share_store', None)
        share_store = None
        if callable(share_store_fn):
            try:
                share_store = share_store_fn()
            except Exception:
                share_store = None
        return resolve_principal(
            getattr(self, 'headers', None),
            board_token=getattr(server, 'token', None),
            connector_token=getattr(server, 'connector_token', None),
            auth=auth,
            share_store=share_store,
        )

    def current_principal(self):
        """Return the resolved Principal for the current request (browser, local_tool, remote_device, or legacy)."""
        cached = getattr(self, '_principal', None)
        if cached is not None:
            return cached
        principal, err = self._resolve_current_principal()
        if err is not None or principal is None:
            return Principal(kind='unauthenticated', is_local=False, via='remote', device_id=None, authenticated=False)
        return principal

    def valid_local_tool(self):
        """True only for an authenticated local tool (valid X-Board-Token in constant time and no Origin header)."""
        principal = self.current_principal()
        return principal.authenticated and principal.kind == 'local_tool'

    def valid_write_origin(self):
        """Browser CSRF check for write endpoints; authenticated remote_device/local_tool may omit Origin."""
        expected = {f'http://{paths.HOST}:{p}' for p in self._allowed_ports()}
        origins = header_values(getattr(self, 'headers', None), 'Origin')
        principal = self.current_principal()
        if principal.authenticated and principal.kind in {'remote_device', 'share_guest', 'local_tool'}:
            return not origins or (len(origins) == 1 and origins[0] in expected)
        return len(origins) == 1 and origins[0] in expected

    def send_auth_error(self, err):
        if err.html:
            self.send_bytes(err.status, err.message.encode('utf-8'), 'text/html; charset=utf-8')
        else:
            self.send_json(err.status, {'error': err.code, 'message': err.message})

    def _authenticate_request(self, method, path):
        self._principal = None
        if not self.valid_host():
            self.send_error(403)
            return False
        principal, err = self._resolve_current_principal()
        if err is not None:
            self.send_auth_error(err)
            return False
        self._principal = principal
        peer_proxy = PEER_PROXY_RE.fullmatch(path)
        panel_path = peer_proxy[2] if peer_proxy else path
        strict_api = (
            (method == 'POST' and path == '/api/approvals')
            or (path.startswith('/api/sessions/') and path.endswith('/human-inputs'))
            or path == '/api/schedules' or path.startswith('/api/schedules/')
            or path == '/api/capability-sync' or path.startswith('/api/capability-sync/')
            or path == '/api/nodes' or path.startswith('/api/nodes/')
            or path.startswith('/api/todo-sink/')
            or panel_path == PANEL_LIST_PATH or panel_path.startswith(PANEL_LIST_PATH + '/')
            or (path.startswith('/api/sessions/') and ':' in path)
        )
        denied = authorize_request(method, path, principal, strict_api or self._auth_enforce())
        if denied is not None:
            self.send_auth_error(denied)
            return False
        return True

    def read_browser_json(self, limit):
        if not self.valid_write_origin():
            raise PermissionError('origin')
        if self.headers.get('Content-Type', '').split(';')[0] != 'application/json':
            raise ValueError('content type')
        length = int(self.headers.get('Content-Length', '0'))
        if not 0 < length <= limit:
            raise ValueError('length')
        return json.loads(self.rfile.read(length))

    def from_local_browser(self):
        """True for local principals (local browser cookie or local tool); False for remote devices.

        User-Agent is consulted only in transition mode (auth.enforce=False) for unauthenticated requests.
        """
        return self.current_principal().is_local

    def read_plugin_json(self):
        if not self.valid_local_tool():
            raise PermissionError('local plugin authentication required')
        if self.headers.get('Content-Type', '').split(';')[0] != 'application/json':
            raise ValueError('application/json required')
        length = int(self.headers.get('Content-Length', '0'))
        if not 0 < length <= 2 * 1024 * 1024:
            raise ValueError('invalid plugin payload length')
        payload = json.loads(self.rfile.read(length))
        if not isinstance(payload, dict):
            raise ValueError('plugin payload must be an object')
        return payload


class Handler(SessionHandlers, FollowupHandlers, PermissionHandlers, CodexHandlers, ClaudeHandlers, AntigravityHandlers, TraeHandlers, RemoteHandlers, PeerHandlers, ShareHandlers, FeishuHandlers, TeamHandlers, AdminHandlers, ScheduleHandlers, CapabilitySyncHandlers, TodoSinkHandlers, ExtensionPanelHandlers, BaseHandler):
    server: Board

    def do_GET(self):
        path = urlsplit(self.path).path
        if not self._authenticate_request('GET', path):
            return
        route(self, GET_ROUTES, path)

    def do_HEAD(self):
        path = urlsplit(self.path).path
        if not self._authenticate_request('HEAD', path):
            return
        if is_page_path(path):
            # Dashboard cookie verification is keyed to GET in authorize_request.
            denied = authorize_request('GET', path, self.current_principal(), self._auth_enforce())
            if denied is not None:
                self.send_auth_error(denied)
                return
        peer_proxy = PEER_PROXY_RE.fullmatch(path)
        # Bootstrap consumes a ticket and the peer event route writes a live stream.
        if path == '/auth/bootstrap' or (peer_proxy and peer_proxy.group(2) == '/api/events'):
            self.send_bytes(405, b'', 'text/plain; charset=utf-8', extra_headers={'Allow': 'GET'})
            return
        route(self, GET_ROUTES, path)

    def do_POST(self):
        path = urlsplit(self.path).path
        if not self._authenticate_request('POST', path):
            return
        route(self, POST_ROUTES, path)

    def do_PUT(self):
        path = urlsplit(self.path).path
        if not self._authenticate_request('PUT', path):
            return
        route(self, PUT_ROUTES, path)
