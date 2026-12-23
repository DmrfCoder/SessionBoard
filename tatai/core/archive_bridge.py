"""Discover Tower extensions and send authenticated, fail-open loopback requests."""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, field, replace
import errno
from functools import partial
from http.client import HTTPConnection, HTTPException, HTTPResponse, HTTPSConnection, RemoteDisconnected
from io import BufferedReader, RawIOBase
from itertools import chain
import json
from math import isfinite
import os
from pathlib import Path
import re
import socket
from stat import S_ISREG
from threading import Lock
from time import monotonic
from unicodedata import category
from urllib import error as urllib_error
from urllib import request as urllib_request
from urllib.parse import urlencode, urlsplit

from tatai.core.hook_protocol import EVENT_QUESTION_ANSWERED, PROTOCOL_VERSION

DEFAULT_BACKEND_URL = 'http://127.0.0.1:50541'
DEFAULT_TIMEOUT = 0.8
DEFAULT_BINDING_TIMEOUT = 0.35
_TRUTHY = frozenset({'1', 'true', 'yes', 'on'})
_LOOPBACK_AUTHORITY = re.compile(r'(?:127\.0\.0\.1|localhost|\[::1\])(?::[0-9]+)?', re.IGNORECASE | re.ASCII)
_RUNBOOK_NOTE_LIMIT = 768
_RUNBOOK_TOTAL_LIMIT = 4096
_MAX_RESPONSE_BYTES = 1024 * 1024
_MAX_PANEL_RESPONSE_BYTES = 8 * 1024 * 1024
_MAX_PANEL_ERROR_BYTES = 64 * 1024
_PANEL_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,63}')
_PANEL_ICON = re.compile(r'[a-z0-9_-]{1,32}')
_PANEL_PATH = re.compile(r'[A-Za-z0-9._/-]{1,256}')
_PANEL_QUERY_KEY = re.compile(r'[A-Za-z0-9_.-]{1,64}')
_PANEL_ITEM_ID = re.compile(r'[A-Za-z0-9._-]{1,128}')
_POLICY_PATH = '/api/hooks/policy'
_DEFAULT_POLICY_EVENTS = frozenset({'SessionStart', 'UserPromptSubmit', 'PreInvocation', 'PreToolUse', 'Stop', 'Interrupt'})
_ARCHIVE_PATHS = {
    'delegation': '/api/sessions/delegation',
    'runbook_notes': '/api/sessions/runbook-notes',
    'delegation_summary': '/api/sessions/delegation-summary',
    'binding': '/api/internal/binding',
}
_BINDING_CACHE_LIMIT = 512
_BINDING_HIT_TTL = 10
_BINDING_MISS_TTL = 3
_BINDING_BACKOFF_TTL = 15
_BINDING_CACHE_LOCK = Lock()
_BINDING_CACHE = OrderedDict()
_BINDING_BACKOFF = {}


@dataclass(frozen=True)
class TransportResult:
    data: dict | list | str | int | float | bool | None = None
    error_kind: str | None = None
    http_status: int | None = None
    detail: str = ''
    elapsed_ms: int = 0
    retryable: bool = False


@dataclass(frozen=True)
class UIPanelSpec:
    title: str
    icon: str
    page_path: str
    api_prefix: str


@dataclass(frozen=True)
class HookExtension:
    id: str | None
    name: str
    backend_url: str
    token_file: Path | None
    capabilities: frozenset[str]
    enabled: bool = True
    priority: int = 100
    policy_path: str = _POLICY_PATH
    archive_bridge_paths: dict[str, str] = field(default_factory=dict)
    events: frozenset[str] | None = None
    protocol_version: int = 1
    ui_panel: UIPanelSpec | None = None

    def handles(self, event):
        if event == EVENT_QUESTION_ANSWERED:
            return self.supports_question_answered()
        events = _DEFAULT_POLICY_EVENTS if self.events is None else self.events
        return 'hook_policy' in self.capabilities and event in events

    def supports_question_answered(self):
        return self.id is not None and 'hook_policy' in self.capabilities and (
            self.protocol_version >= PROTOCOL_VERSION or EVENT_QUESTION_ANSWERED in (self.events or ())
        )

    def read_token(self):
        return _read_token() if self.token_file is None else _read_token(self.token_file)


def _is_disabled():
    return str(os.environ.get('LARKAI_BRIDGE_DISABLED') or '').strip().lower() in _TRUTHY


def _backend_url():
    raw = str(os.environ.get('LARKAI_BACKEND_URL') or '').strip().rstrip('/')
    return raw or DEFAULT_BACKEND_URL


def _data_dir():
    raw = str(os.environ.get('LARKAI_DATA_DIR') or '').strip()
    if raw:
        return Path(raw).expanduser()
    return Path.home() / '.codex' / 'session-board'


def _read_token(token_file=None):
    """Read the current token without allowing a special file to block the bridge."""
    try:
        path = _data_dir() / 'token' if token_file is None else token_file
        return _read_regular_file(path).strip() or None
    except (OSError, ValueError, RuntimeError):
        return None


def _read_regular_file(path):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK), encoding='utf-8') as stream:
        if not S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError('expected a regular file')
        return stream.read()


def _validate_backend_url(base):
    if not isinstance(base, str) or any(
        char.isspace() or ord(char) < 32 or char in '\\?#' for char in base
    ):
        return None
    try:
        parsed = urlsplit(base)
        _ = parsed.port  # Reject malformed or out-of-range ports.
        if parsed.scheme in {'http', 'https'} and _LOOPBACK_AUTHORITY.fullmatch(parsed.netloc):
            return parsed
    except ValueError:
        pass
    return None


def _legacy_extension():
    return HookExtension(
        id=None, name='Legacy loopback endpoint', backend_url=_backend_url(),
        token_file=None, capabilities=frozenset({'hook_policy', 'archive_bridge'}),
    )


def _extension_dirs():
    override = os.environ.get('TOWER_HOOK_EXTENSIONS_DIR')
    if override is not None:
        return [Path(part) for part in override.split(os.pathsep) if part]
    home = Path.home()
    return [home / 'Library/Application Support/Tower/extensions',
            home / '.codex/session-board-ui/extensions']


def _valid_route(path):
    return (isinstance(path, str) and path.startswith('/') and not path.startswith('//')
            and not any(char.isspace() or ord(char) < 32 or char in '\\#' for char in path))


def _parse_ui_panel(extension_id, raw):
    if not _PANEL_ID.fullmatch(extension_id) or not isinstance(raw, dict):
        return None
    title = raw.get('title')
    if not isinstance(title, str):
        return None
    title = ''.join(char for char in title if category(char) not in {'Cc', 'Cf', 'Cs'}).strip()
    icon = raw.get('icon', 'panel')
    page, prefix = raw.get('page_path'), raw.get('api_prefix')
    if not (0 < len(title) <= 40 and isinstance(icon, str) and _PANEL_ICON.fullmatch(icon)
            and _valid_route(page) and not any(char in page for char in '?%') and '..' not in page.split('/')
            and _valid_route(prefix) and prefix.startswith('/api/') and prefix.endswith('/')
            and not any(char in prefix for char in '?%') and '//' not in prefix
            and not {'.', '..'}.intersection(prefix.split('/'))):
        return None
    return UIPanelSpec(title, icon, page, prefix)


def _read_extension(path):
    try:
        if not path.is_file():
            return None
        data = json.loads(_read_regular_file(path))
        if not isinstance(data, dict) or type(data.get('v')) is not int or data['v'] != 1:
            return None
        extension_id = data.get('id')
        if (not isinstance(extension_id, str) or not extension_id.strip()
                or any(ord(char) < 32 or ord(char) == 127 for char in extension_id)):
            return None
        raw_id = extension_id
        extension_id = raw_id.strip()
        name = data.get('name', extension_id)
        enabled = data.get('enabled', True)
        priority = data.get('priority', 100)
        backend = data.get('backend_url')
        token = data.get('token_file')
        policy_path = data.get('policy_path', _POLICY_PATH)
        archive_paths = data.get('archive_bridge_paths', {})
        capabilities = data.get('capabilities')
        events = data.get('events', [])
        version = data.get('protocol_version', 1)
        if not (
            isinstance(name, str) and type(enabled) is bool and type(priority) is int
            and type(version) is int and version in (1, PROTOCOL_VERSION)
            and _validate_backend_url(backend) and isinstance(token, str) and token.strip()
            and _valid_route(policy_path) and isinstance(archive_paths, dict)
            and all(key in _ARCHIVE_PATHS and _valid_route(route) for key, route in archive_paths.items())
            and isinstance(capabilities, list) and all(isinstance(item, str) for item in capabilities)
            and isinstance(events, list) and all(isinstance(item, str) for item in events)
        ):
            return None
        token_file = path.parent / Path(token).expanduser()
        if not token_file.is_file():
            return None
        panel = None
        if 'ui_panel' in capabilities:
            panel = _parse_ui_panel(raw_id, data.get('ui_panel'))
            if panel is None:
                capabilities = [item for item in capabilities if item != 'ui_panel']
        return HookExtension(
            id=extension_id, name=name, enabled=enabled, priority=priority,
            backend_url=backend.rstrip('/'), token_file=token_file, policy_path=policy_path,
            capabilities=frozenset(capabilities), archive_bridge_paths=archive_paths,
            events=frozenset(events) if 'events' in data else None,
            protocol_version=version, ui_panel=panel,
        )
    except (OSError, ValueError, RuntimeError):
        return None


def hook_extensions():
    """Return enabled extensions in routing order, or the legacy endpoint."""
    found = {}
    for directory in _extension_dirs():
        try:
            manifests = sorted(directory.expanduser().glob('*.json'))
        except (OSError, ValueError, RuntimeError):
            continue
        for manifest in manifests:
            if extension := _read_extension(manifest):
                found.setdefault(extension.id, extension)
    return sorted((extension for extension in found.values() if extension.enabled),
                  key=lambda extension: (extension.priority, extension.id)) or [_legacy_extension()]


class _NoRedirect(urllib_request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Never forward a local token or payload to a redirect destination.
        return None


def _remaining(deadline):
    seconds = deadline - monotonic()
    if seconds <= 0:
        raise TimeoutError('Request timed out')
    return seconds


class _DeadlineReader(RawIOBase):
    def __init__(self, raw, sock, deadline):
        self.raw = raw
        self.sock = sock
        self.deadline = deadline

    def readable(self):
        return True

    def readinto(self, buffer):
        self.sock.settimeout(_remaining(self.deadline))
        return self.raw.readinto(buffer)

    def close(self):
        self.raw.close()
        super().close()


class _DeadlineResponse(HTTPResponse):
    def __init__(self, sock, *args, deadline, **kwargs):
        super().__init__(sock, *args, **kwargs)
        # urllib's socket timeout is per read. Recompute it for each read of headers and body.
        self.fp = BufferedReader(_DeadlineReader(self.fp.detach(), sock, deadline))


class _DeadlineConnection:
    def __init__(self, *args, deadline, **kwargs):
        super().__init__(*args, **kwargs)
        self.deadline = deadline
        self.response_class = partial(_DeadlineResponse, deadline=deadline)

    def connect(self):
        self.timeout = _remaining(self.deadline)
        super().connect()

    def send(self, data):
        if self.sock is None and self.auto_open:
            self.connect()
        if self.sock is not None:
            self.sock.settimeout(_remaining(self.deadline))
        super().send(data)


class _DeadlineHTTPConnection(_DeadlineConnection, HTTPConnection):
    pass


class _DeadlineHTTPSConnection(_DeadlineConnection, HTTPSConnection):
    pass


class _DeadlineHTTPHandler(urllib_request.HTTPHandler):
    def __init__(self, deadline):
        super().__init__()
        self.connection = partial(_DeadlineHTTPConnection, deadline=deadline)

    def http_open(self, req):
        return self.do_open(self.connection, req)


class _DeadlineHTTPSHandler(urllib_request.HTTPSHandler):
    def __init__(self, deadline):
        super().__init__()
        self.connection = partial(_DeadlineHTTPSConnection, deadline=deadline)

    def https_open(self, req):
        return self.do_open(self.connection, req, context=self._context)


def _open_response(extension, parsed, route, token, timeout, *, body, deadline=None):
    headers = {'X-Board-Token': token, 'Host': parsed.netloc}
    if body is not None:
        headers['Content-Type'] = 'application/json'
    if extension.id is not None:
        headers['X-Tower-Extension-Id'] = extension.id.encode('utf-8')
    req = urllib_request.Request(extension.backend_url + route, data=body, headers=headers)
    handlers = ()
    if deadline is not None:
        handlers = ((_DeadlineHTTPHandler(deadline),) if parsed.scheme == 'http'
                    else (_DeadlineHTTPSHandler(deadline),))
    opener = urllib_request.build_opener(urllib_request.ProxyHandler({}), _NoRedirect(), *handlers)
    return opener.open(req, timeout=timeout)


def _open_json_request(extension, parsed, route, token, timeout, *, body=None):
    with _open_response(extension, parsed, route, token, max(0.05, float(timeout)), body=body) as resp:
        raw = resp.read(_MAX_RESPONSE_BYTES + 1)
    if not raw or len(raw) > _MAX_RESPONSE_BYTES:
        return None
    data = json.loads(raw.decode('utf-8'))
    return data if isinstance(data, dict) else None


def _post_json(path, payload, timeout=DEFAULT_TIMEOUT, *, disabled=None, extension=None):
    """POST JSON to the selected endpoint with strict fail-open semantics."""
    if disabled is None:
        disabled = _is_disabled()
    if disabled:
        return None
    extension = extension or _legacy_extension()
    parsed = _validate_backend_url(extension.backend_url)
    if parsed is None or not isinstance(payload, dict):
        return None
    token = extension.read_token()
    if not token:
        return None

    route = path if str(path).startswith('/') else '/' + str(path)
    if not _valid_route(route):
        return None
    try:
        body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
        return _open_json_request(extension, parsed, route, token, timeout, body=body)
    except urllib_error.HTTPError as exc:
        exc.close()
        return None
    except (urllib_error.URLError, OSError, TimeoutError, ValueError, TypeError):
        return None
    except Exception:
        return None


_ORIGINAL_POST_JSON = _post_json


def _connection_failure(exc, status):
    cause = exc.reason if isinstance(exc, urllib_error.URLError) else exc
    code = getattr(cause, 'errno', None)
    if isinstance(cause, ConnectionRefusedError) or code == errno.ECONNREFUSED:
        kind, detail = 'connection_refused', 'Connection refused'
    elif (isinstance(cause, (TimeoutError, socket.timeout)) or code == errno.ETIMEDOUT
          or (isinstance(exc, urllib_error.URLError) and 'timed out' in str(cause).lower())):
        kind, detail = 'timeout', 'Request timed out'
    elif (isinstance(cause, (ConnectionResetError, BrokenPipeError, ConnectionAbortedError, RemoteDisconnected))
          or code in {errno.ECONNRESET, errno.EPIPE, errno.ECONNABORTED}):
        kind, detail = 'connection_reset', type(cause).__name__
    else:
        kind, detail = 'connection_error', type(cause).__name__
    return TransportResult(error_kind=kind, http_status=status, detail=detail,
                           retryable=kind != 'connection_refused')


def _post_json_result(path, payload, timeout=DEFAULT_TIMEOUT, *, disabled=None, extension=None):
    """POST to a loopback extension and retain the outcome and request duration."""
    start = monotonic()
    result = _send_json(path, payload, timeout, disabled, extension, start)
    return replace(result, elapsed_ms=int((monotonic() - start) * 1000))


def _send_json(path, payload, timeout, disabled, extension, start):
    if (disabled is None and _is_disabled()) or disabled:
        return TransportResult(error_kind='disabled', detail='Bridge disabled')
    extension = extension or _legacy_extension()
    if not extension.enabled:
        return TransportResult(error_kind='disabled', detail='Extension disabled')
    parsed = _validate_backend_url(extension.backend_url)
    if parsed is None or not isinstance(path, str) or not isinstance(payload, dict):
        return TransportResult(error_kind='invalid_config', detail='Invalid backend URL, route or payload')
    route = path if path.startswith('/') else '/' + path
    if not _valid_route(route):
        return TransportResult(error_kind='invalid_config', detail='Invalid backend URL, route or payload')
    try:
        timeout = float(timeout)
        if not isfinite(timeout) or timeout <= 0:
            raise ValueError('invalid timeout')
        body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
    except (ValueError, TypeError, OverflowError, RecursionError):
        return TransportResult(error_kind='invalid_config', detail='Invalid timeout or JSON payload')
    status = None
    try:
        token = extension.read_token()
        if not token:
            return TransportResult(error_kind='missing_token', detail='Extension token unavailable')
        deadline = start + timeout
        with _open_response(extension, parsed, route, token, _remaining(deadline), body=body, deadline=deadline) as resp:
            status = resp.status
            if not 200 <= status < 300:
                return _http_failure(status)
            raw = resp.read(_MAX_RESPONSE_BYTES + 1)
        if not raw or len(raw) > _MAX_RESPONSE_BYTES:
            return TransportResult(error_kind='invalid_response', http_status=status,
                                   detail='Empty response' if not raw else 'Response exceeds size limit')
        try:
            data = json.loads(raw.decode('utf-8'))
        except (ValueError, RecursionError):
            return TransportResult(error_kind='invalid_json', http_status=status, detail='Malformed JSON response')
        if not isinstance(data, dict):
            return TransportResult(error_kind='invalid_response', http_status=status, detail='Expected a JSON object')
        return TransportResult(data=data, http_status=status)
    except urllib_error.HTTPError as exc:
        exc.close()
        return _http_failure(exc.code)
    except (OSError, HTTPException) as exc:
        return _connection_failure(exc, status)
    except Exception as exc:
        return TransportResult(error_kind='unexpected_error', http_status=status, detail=type(exc).__name__)


def _http_failure(status):
    if 300 <= status < 400:
        return TransportResult(error_kind='redirect_blocked', http_status=status, detail='HTTP redirect blocked')
    return TransportResult(error_kind='http_status', http_status=status, detail=f'HTTP {status}',
                           retryable=status in {408, 429} or 500 <= status < 600)


def _panel_extensions():
    for extension in hook_extensions():
        if extension.enabled and extension.ui_panel is not None and 'ui_panel' in extension.capabilities:
            if token := extension.read_token():
                yield extension, token


def _panel_metadata(extension):
    return {'id': extension.id, 'title': extension.ui_panel.title, 'icon': extension.ui_panel.icon}


def list_ui_panels():
    return [_panel_metadata(extension) for extension, _ in _panel_extensions()]


def _panel_target(extension_id):
    if isinstance(extension_id, str) and _PANEL_ID.fullmatch(extension_id):
        return next(((ext, token) for ext, token in _panel_extensions() if ext.id == extension_id), None)
    return None


def _panel_json(raw, token):
    data = json.loads(raw.decode('utf-8'))
    # Fail closed if an extension accidentally echoes its credential in a JSON key or value.
    encoded = json.dumps(data, ensure_ascii=False, allow_nan=False).encode('utf-8')
    if json.dumps(token, ensure_ascii=False)[1:-1].encode('utf-8') in encoded:
        raise ValueError('Response contains a credential')
    return data


def _request_panel(extension, token, route, *, body=None, timeout, pass_http_errors=False):
    parsed = _validate_backend_url(extension.backend_url)
    if parsed is None:
        return TransportResult(error_kind='upstream_error', detail='Invalid extension backend')
    deadline = monotonic() + timeout
    try:
        try:
            with _open_response(extension, parsed, route, token, _remaining(deadline),
                                body=body, deadline=deadline) as response:
                status = response.status
                if not 200 <= status < 300:
                    return TransportResult(error_kind='upstream_error', detail=f'HTTP {status}')
                raw = response.read(_MAX_PANEL_RESPONSE_BYTES + 1)
                if len(raw) > _MAX_PANEL_RESPONSE_BYTES or response.length:
                    return TransportResult(error_kind='upstream_error', detail='Invalid extension response length')
        except urllib_error.HTTPError as exc:
            with exc:
                status = exc.code
                if not pass_http_errors or not 400 <= status < 600:
                    return TransportResult(error_kind='upstream_error', detail=f'HTTP {status}')
                raw = exc.read(_MAX_PANEL_ERROR_BYTES)
                try:
                    data = _panel_json(raw, token)
                except (ValueError, RecursionError):
                    data = None
            detail = data.get('error') if isinstance(data, dict) else None
            return TransportResult(data=data if isinstance(data, dict) else {}, http_status=status,
                                   detail=detail if isinstance(detail, str) and detail else f'HTTP {status}')
        return TransportResult(data=_panel_json(raw, token), http_status=status)
    except (OSError, HTTPException) as exc:
        failure = _connection_failure(exc, None)
        return replace(failure, error_kind='timeout' if failure.error_kind == 'timeout' else 'upstream_error')
    except (ValueError, RecursionError):
        return TransportResult(error_kind='upstream_error', detail='Invalid extension JSON response')


def fetch_extension_panel_page(extension_id, *, timeout=10.0):
    target = _panel_target(extension_id)
    if target is None:
        return TransportResult(error_kind='not_found', detail='Extension panel not found')
    extension, token = target
    result = _request_panel(extension, token, extension.ui_panel.page_path, timeout=timeout)
    if result.error_kind:
        return result
    data = result.data
    html = data.get('html') if isinstance(data, dict) else None
    if not isinstance(html, str) or not html.strip():
        return TransportResult(error_kind='upstream_error', detail='Invalid extension panel HTML')
    version = data.get('version')
    return replace(result, data={'ok': True, **_panel_metadata(extension), 'html': html,
                                 'version': version if isinstance(version, str) else ''})


def proxy_extension_panel_rpc(extension_id, *, method, rel_path, query=None, body=None, timeout=30.0):
    if not isinstance(method, str) or method not in {'GET', 'POST'}:
        return 400, {'error': 'Invalid extension request method'}
    if not (isinstance(rel_path, str) and _PANEL_PATH.fullmatch(rel_path)
            and not rel_path.startswith('/') and '//' not in rel_path
            and not {'.', '..'}.intersection(rel_path.split('/'))):
        return 400, {'error': 'Invalid extension request path'}
    if query is not None and not (
        isinstance(query, dict) and len(query) <= 16 and all(
            isinstance(key, str) and _PANEL_QUERY_KEY.fullmatch(key)
            and isinstance(value, str) and len(value) <= 1024 and not any(c in value for c in '\x00\r\n')
            for key, value in query.items()
        )
    ):
        return 400, {'error': 'Invalid extension request query'}
    if body is not None and (not isinstance(body, dict) or (method == 'GET' and body)):
        return 400, {'error': 'Invalid extension request body'}
    try:
        timeout = float(timeout)
        if not isfinite(timeout):
            raise ValueError('Invalid timeout')
        timeout = max(1.0, min(120.0, timeout))
        suffix = '?' + urlencode(query) if query else ''
        payload = json.dumps(body or {}, allow_nan=False).encode('utf-8') if method == 'POST' else None
    except (ValueError, TypeError, OverflowError, RecursionError):
        return 400, {'error': 'Invalid extension request arguments'}
    target = _panel_target(extension_id)
    if target is None:
        return 404, {'error': 'Extension panel not found'}
    extension, token = target
    result = _request_panel(extension, token, extension.ui_panel.api_prefix + rel_path + suffix,
                            body=payload, timeout=timeout, pass_http_errors=True)
    if result.error_kind:
        return (504 if result.error_kind == 'timeout' else 502), {'error': result.detail}
    ok = 200 <= result.http_status < 300
    response = {'ok': ok, 'status': result.http_status, 'data': result.data}
    if not ok:
        response['error'] = result.detail
    return 200, response


def post_json_result(path, payload, timeout=DEFAULT_TIMEOUT, *, disabled=None, extension=None):
    if _post_json is _ORIGINAL_POST_JSON:
        return _post_json_result(path, payload, timeout=timeout, disabled=disabled, extension=extension)
    start = monotonic()
    data = _post_json(path, payload, timeout=timeout, disabled=disabled, extension=extension)
    elapsed_ms = int((monotonic() - start) * 1000)
    if isinstance(data, dict):
        return TransportResult(data=data, elapsed_ms=elapsed_ms)
    return TransportResult(error_kind='unavailable', detail='No policy response', elapsed_ms=elapsed_ms)


def _get_json_with_status(path, params, timeout, *, extension, token):
    """Return (JSON or None, whether the endpoint needs a retry delay)."""
    parsed = _validate_backend_url(extension.backend_url)
    if parsed is None or not _valid_route(path):
        return None, False
    try:
        if params:
            separator = '&' if '?' in path else '?'
            path += separator + urlencode(params)
        return _open_json_request(extension, parsed, path, token, timeout), False
    except urllib_error.HTTPError as exc:
        exc.close()
        return None, exc.code in {404, 405} or 500 <= exc.code < 600
    except (OSError, HTTPException):
        return None, True
    except Exception:
        return None, False


def _get_json(path, params=None, timeout=DEFAULT_TIMEOUT, *, disabled=None, extension=None):
    """GET JSON from a loopback extension, failing open if it cannot be read."""
    if disabled is None:
        disabled = _is_disabled()
    if disabled:
        return None
    extension = extension or _legacy_extension()
    token = extension.read_token()
    if not token:
        return None
    data, _ = _get_json_with_status(path, params, timeout, extension=extension, token=token)
    return data


def _binding_url(raw):
    if not isinstance(raw, str):
        return None
    url = raw.strip()
    if any(char.isspace() or char == '\\' or category(char) in {'Cc', 'Cf', 'Cs'} for char in url):
        return None
    try:
        parsed = urlsplit(url)
        _ = parsed.port
        if parsed.scheme in {'http', 'https'} and parsed.netloc and parsed.hostname:
            return url
    except ValueError:
        pass
    return None


def _normalize_binding(response, extension=None):
    if not response or response.get('ok') is False or response.get('bound') is False:
        return None
    binding = response.get('binding')
    if not isinstance(binding, dict) or not isinstance(binding.get('title'), str):
        return None
    clean = ''.join(char for char in binding['title']
                    if char.isspace() or category(char) not in {'Cc', 'Cf', 'Cs'})
    title = ' '.join(clean.split())[:200].rstrip()
    if not title:
        return None
    normalized = {'title': title, 'url': _binding_url(binding.get('doc_url') or binding.get('url'))}
    if extension is not None and extension.ui_panel is not None:
        for item_id in (binding.get('item_id'), binding.get('topic_id')):
            if isinstance(item_id, str) and _PANEL_ITEM_ID.fullmatch(item_id):
                normalized.update(panel_id=extension.id, item_id=item_id)
                break
    return normalized


def clear_binding_cache():
    with _BINDING_CACHE_LOCK:
        _BINDING_CACHE.clear()
        _BINDING_BACKOFF.clear()


def fetch_session_binding(session_id, *, candidate_ids=(), timeout=DEFAULT_BINDING_TIMEOUT, use_cache=True):
    """Read the first binding found, in extension priority and session ID order."""
    if _is_disabled():
        return None
    ids = []
    for candidate in chain((session_id,), candidate_ids):
        if isinstance(candidate, str) and (candidate := candidate.strip()) and candidate not in ids:
            ids.append(candidate)
            if len(ids) == 4:
                break
    if not ids:
        return None

    endpoints = []
    for extension in hook_extensions():
        if extension.enabled and 'archive_bridge' in extension.capabilities:
            if token := extension.read_token():
                route = extension.archive_bridge_paths.get('binding', _ARCHIVE_PATHS['binding'])
                endpoints.append((extension, route, token))
    if not endpoints:
        return None

    key = (tuple((ext.id, ext.backend_url, ext.token_file, ext.ui_panel, route)
                 for ext, route, _ in endpoints), tuple(ids))
    if use_cache:
        with _BINDING_CACHE_LOCK:
            cached = _BINDING_CACHE.pop(key, None)
            if cached is not None and cached[0] > monotonic():
                _BINDING_CACHE[key] = cached
                return cached[1].copy() if cached[1] is not None else None

    binding = None
    next_retry = float('inf')
    for extension, route, token in endpoints:
        backend = extension.backend_url
        with _BINDING_CACHE_LOCK:
            retry_at = _BINDING_BACKOFF.get(backend, 0)
            if retry_at <= monotonic():
                _BINDING_BACKOFF.pop(backend, None)
                retry_at = 0
        if retry_at:
            next_retry = min(next_retry, retry_at)
            continue
        for candidate in ids:
            data, should_back_off = _get_json_with_status(
                route, {'session_id': candidate}, timeout, extension=extension, token=token,
            )
            if should_back_off:
                retry_at = monotonic() + _BINDING_BACKOFF_TTL
                with _BINDING_CACHE_LOCK:
                    _BINDING_BACKOFF[backend] = retry_at
                next_retry = min(next_retry, retry_at)
                break
            binding = _normalize_binding(data, extension)
            if binding is not None:
                break
        if binding is not None:
            break

    if use_cache:
        with _BINDING_CACHE_LOCK:
            now = monotonic()
            # Let a cached miss expire as soon as an unavailable extension can retry.
            if binding is None:
                entry = (min(now + _BINDING_MISS_TTL, next_retry), None)
            else:
                entry = (now + _BINDING_HIT_TTL, binding.copy())
            _BINDING_CACHE[key] = entry
            _BINDING_CACHE.move_to_end(key)
            if len(_BINDING_CACHE) > _BINDING_CACHE_LIMIT:
                _BINDING_CACHE.popitem(last=False)
    return binding


def _notify_archive(operation, payload, timeout):
    if _is_disabled():
        return None
    for extension in hook_extensions():
        if 'archive_bridge' in extension.capabilities:
            route = extension.archive_bridge_paths.get(operation, _ARCHIVE_PATHS[operation])
            return _post_json(route, payload, timeout=timeout, extension=extension, disabled=False)
    return None


def notify_worker_delegation(
    worker_session_id,
    *,
    root_session_id,
    role_spec,
    archive_mode,
    host='',
    model='',
    harness='auto',
    team_mode='dynamic',
    workspace='',
    timeout=DEFAULT_TIMEOUT,
):
    """Register an orchestrated worker session's delegation and archive policy."""
    wsid = str(worker_session_id or '').strip()
    rsid = str(root_session_id or '').strip()
    if not wsid or not rsid:
        return None
    role = role_spec if isinstance(role_spec, dict) else {}
    payload = {
        'v': 1,
        'session_id': wsid,
        'worker_session_id': wsid,
        'root_session_id': rsid,
        'role_id': str(role.get('id') or ''),
        'role_mention': str(role.get('mention') or ''),
        'role_name': str(role.get('name') or ''),
        'archive_mode': str(archive_mode or 'read_only'),
        'host': str(host or role.get('host') or ''),
        'model': str(model or role.get('model') or ''),
        'harness': str(harness or role.get('harness') or 'auto'),
        'team_mode': str(team_mode or 'dynamic'),
        'workspace': str(workspace or ''),
    }
    return _notify_archive('delegation', payload, timeout)


def _bounded_runbook_notes(notes):
    if not isinstance(notes, (list, tuple)):
        return []
    kept = {}
    remaining = _RUNBOOK_TOTAL_LIMIT
    for note in notes:
        if not isinstance(note, str):
            continue
        note = note.replace('\r\n', '\n').strip()
        if not note:
            continue
        if len(note) > _RUNBOOK_NOTE_LIMIT:
            note = note[:_RUNBOOK_NOTE_LIMIT - 1].rstrip() + '…'
        if note in kept:
            continue
        if remaining < 2:
            break
        if len(note) > remaining:
            note = note[:remaining - 1].rstrip() + '…'
        if note not in kept:
            kept[note] = None
            remaining -= len(note)
    return list(kept)


def notify_turn_runbook_notes(
    root_session_id,
    *,
    turn_id,
    notes,
    worker_session_id='',
    workspace='',
    timeout=DEFAULT_TIMEOUT,
):
    """Forward this turn's reusable operational notes to the local archive bridge."""
    rsid = str(root_session_id or '').strip()
    clean_notes = _bounded_runbook_notes(notes)
    if not rsid or not clean_notes:
        return None
    payload = {
        'v': 1,
        'root_session_id': rsid,
        'worker_session_id': str(worker_session_id or '').strip(),
        'turn_id': str(turn_id or ''),
        'notes': clean_notes,
        'workspace': str(workspace or ''),
    }
    return _notify_archive('runbook_notes', payload, timeout)


def notify_pipeline_summary(
    root_session_id,
    *,
    turn_id,
    prompt,
    answer,
    workspace='',
    timeout=DEFAULT_TIMEOUT,
    runbook_notes=None,
):
    """Submit a single consolidated pipeline turn summary for single-writer archive update."""
    rsid = str(root_session_id or '').strip()
    clean_answer = str(answer or '').strip()
    if not rsid or not clean_answer:
        return None
    payload = {
        'v': 1,
        'root_session_id': rsid,
        'turn_id': str(turn_id or ''),
        'prompt': str(prompt or '')[:20000],
        'answer': clean_answer[:60000],
        'workspace': str(workspace or ''),
    }
    notes = _bounded_runbook_notes(runbook_notes)
    if notes:
        payload['runbook_notes'] = notes
    return _notify_archive('delegation_summary', payload, timeout)
