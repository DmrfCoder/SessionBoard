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
from tatai.web.handlers.antigravity import AntigravityHandlers
from tatai.web.handlers.claude import ClaudeHandlers
from tatai.web.handlers.codex import CodexHandlers
from tatai.web.handlers.followups import FollowupHandlers
from tatai.web.handlers.sessions import SessionHandlers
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

    def valid_host(self):
        return self.headers.get('Host') in {f'{paths.HOST}:{paths.PORT}', paths.HOST}

    def read_browser_json(self, limit):
        if self.headers.get('Origin') != f'http://{paths.HOST}:{paths.PORT}':
            raise PermissionError('origin')
        if self.headers.get('Content-Type', '').split(';')[0] != 'application/json':
            raise ValueError('content type')
        length = int(self.headers.get('Content-Length', '0'))
        if not 0 < length <= limit:
            raise ValueError('length')
        return json.loads(self.rfile.read(length))

    def from_local_browser(self):
        """True for a browser on this Mac; False for requests relayed by the remote gateway.

        The gateway (scripts/remote_gateway.py) forwards only Host, Accept, Origin
        and Content-Type, so a relayed request never carries a User-Agent, while
        every browser sends one. tests/test_claude_followups.py pins this contract.
        """
        return bool(self.headers.get('User-Agent'))

    def read_plugin_json(self):
        if self.headers.get('Origin') is not None or self.headers.get('X-Board-Token') != self.server.token:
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


class Handler(SessionHandlers, FollowupHandlers, CodexHandlers, ClaudeHandlers, AntigravityHandlers, TraeHandlers, BaseHandler):
    server: Board

    def do_GET(self):
        if not self.valid_host():
            self.send_error(403)
            return
        path = urlsplit(self.path).path
        route(self, GET_ROUTES, path)

    def do_POST(self):
        path = urlsplit(self.path).path
        if not self.valid_host():
            self.send_error(403)
            return
        route(self, POST_ROUTES, path)

    def do_PUT(self):
        path = urlsplit(self.path).path
        if not self.valid_host():
            self.send_error(403)
        else:
            route(self, PUT_ROUTES, path)
