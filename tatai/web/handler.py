"""The board's request handler: the base class (transport, event stream, reading request bodies) and
Handler, which combines it with the per-domain handlers of tatai.web.handlers.

do_GET, do_POST and do_PUT check the Host header and look the path up in the route tables of
tatai.web.routes."""
from http.server import BaseHTTPRequestHandler
import json
import time
from urllib.parse import urlsplit

from tatai import paths
from tatai.core.board import Board
from tatai.web.auth import Principal, authorize_request, header_values, read_auth_enforce, resolve_principal
from tatai.web.handlers.admin import AdminHandlers
from tatai.web.handlers.antigravity import AntigravityHandlers
from tatai.web.handlers.claude import ClaudeHandlers
from tatai.web.handlers.codex import CodexHandlers
from tatai.web.handlers.feishu import FeishuHandlers
from tatai.web.handlers.followups import FollowupHandlers
from tatai.web.handlers.permissions import PermissionHandlers
from tatai.web.handlers.remote import RemoteHandlers
from tatai.web.handlers.sessions import SessionHandlers
from tatai.web.handlers.teams import TeamHandlers
from tatai.web.handlers.trae import TraeHandlers
from tatai.web.routes import GET_ROUTES, POST_ROUTES, PUT_ROUTES, route


EVENT_PING = 15
EVENT_STREAM_SECONDS = 300


class BaseHandler(BaseHTTPRequestHandler):
    """Writing responses, the event stream, host checks and reading request bodies."""

    def log_message(self, format_string, *args):
        return

    def send_bytes(self, status, data, content_type, cache='no-store', extra_headers=None):
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', cache)
        self.send_header('X-Content-Type-Options', 'nosniff')
        for header_name, header_value in (extra_headers or {}).items():
            self.send_header(header_name, header_value)
        self.end_headers()
        self.wfile.write(data)

    def stream_events(self):
        """Server-sent events: one tiny message whenever the board changes; the browser then fetches.

        Each stream ends after a few minutes and EventSource reconnects, so a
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
        ends = time.time() + seconds
        with board.events:
            seen = board.event_seq
        try:
            self.wfile.write(('retry: 3000\ndata: %s.%s\n\n' % (board.booted_at, seen)).encode())
            self.wfile.flush()
            while time.time() < ends:
                with board.events:
                    board.events.wait_for(lambda: board.event_seq != seen, timeout=min(ping, max(0.0, ends - time.time())))
                    current = board.event_seq
                if current != seen:
                    seen = current
                    self.wfile.write(('data: %s.%s\n\n' % (board.booted_at, seen)).encode())
                else:
                    self.wfile.write(b': ping\n\n')
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            return

    def send_json(self, status, value):
        self.send_bytes(status, json.dumps(value, ensure_ascii=False).encode('utf-8'), 'application/json; charset=utf-8')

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
        return resolve_principal(
            getattr(self, 'headers', None),
            board_token=getattr(server, 'token', None),
            connector_token=getattr(server, 'connector_token', None),
            auth=auth,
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
        if principal.authenticated and principal.kind in {'remote_device', 'local_tool'}:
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
        denied = authorize_request(method, path, principal, self._auth_enforce())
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


class Handler(SessionHandlers, FollowupHandlers, PermissionHandlers, CodexHandlers, ClaudeHandlers, AntigravityHandlers, TraeHandlers, RemoteHandlers, FeishuHandlers, TeamHandlers, AdminHandlers, BaseHandler):
    server: Board

    def do_GET(self):
        path = urlsplit(self.path).path
        if not self._authenticate_request('GET', path):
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
