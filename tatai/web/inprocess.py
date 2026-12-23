"""Run a finite request through the board's HTTP handler without a socket."""
from dataclasses import dataclass
from http.client import HTTPMessage
from io import BytesIO

from tatai.web.handler import Handler


class ResponseTooLarge(Exception):
    """The handler exceeded the response budget."""


class DispatchCancelled(Exception):
    """The caller abandoned the request."""


@dataclass(frozen=True)
class InProcessResponse:
    status: int
    headers: HTTPMessage
    body: bytes

    @property
    def content_type(self):
        return self.headers.get('Content-Type', '')


class _ResponseBuffer(BytesIO):
    def __init__(self, limit, cancelled):
        super().__init__()
        self.limit = limit
        self.cancelled = cancelled
        self.body_allowed = False

    def write(self, data):
        if self.cancelled is not None and self.cancelled():
            raise DispatchCancelled()
        if not self.body_allowed:
            return len(data)
        if self.limit is not None and self.tell() + len(data) > self.limit:
            raise ResponseTooLarge()
        return super().write(data)


class _InProcessHandler(Handler):
    def __init__(self, server, method, target, headers, body, limit, cancelled):
        # BaseHTTPRequestHandler.__init__ would open socket streams and run its receive loop.
        self.server = server
        self.client_address = ('127.0.0.1', 0)
        self.request_version = 'HTTP/1.1'
        self.requestline = f'{method} {target} HTTP/1.1'
        self.command = method
        self.path = target
        self.close_connection = True
        self.headers = HTTPMessage()
        for name, value in headers:
            self.headers[name] = value.lstrip(' \t')
        self.status = 502
        self.response_headers = HTTPMessage()
        self.rfile = BytesIO(body)
        self.wfile = _ResponseBuffer(limit, cancelled)
        self._cancelled = cancelled

    def check_cancelled(self):
        if self._cancelled is not None and self._cancelled():
            raise DispatchCancelled()

    def send_response_only(self, code, message=None):
        self.check_cancelled()
        self.status = code
        self.response_headers = HTTPMessage()
        self.wfile.body_allowed = self.command != 'HEAD' and code not in (204, 304) and not 100 <= code < 200

    def send_header(self, keyword, value):
        self.response_headers[keyword] = str(value)

    def end_headers(self):
        self.check_cancelled()
        if self.command != 'HEAD' and self.response_headers.get_content_type() == 'text/event-stream':
            raise ValueError('event streams require the streaming transport')


def dispatch_inprocess(server, method, target, headers, body_bytes, *, max_response_bytes=None, cancelled=None):
    """Dispatch through the original method, authentication and routing entry points."""
    handler = _InProcessHandler(server, method, target, headers, body_bytes, max_response_bytes, cancelled)
    with handler.rfile, handler.wfile:
        handler.check_cancelled()
        invoke = getattr(handler, f'do_{method}', None) if method in {'GET', 'HEAD', 'POST', 'PUT', 'DELETE'} else None
        if invoke is None:
            handler.send_error(501, f'Unsupported method ({method!r})')
        else:
            invoke()
        handler.check_cancelled()
        return InProcessResponse(handler.status, handler.response_headers, handler.wfile.getvalue())
