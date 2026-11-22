"""What a paired remote device may ask the local service for (specification 11.3 and 11.5).

``ROUTES`` below is the whole whitelist, as data, so a reviewer can compare it line by line with the table in the
specification. ``check_request()`` applies it; nothing outside the table is ever forwarded. Order of checks and
the status a refused request gets:

1. HEAD, unknown methods, a malformed path (characters outside ``[A-Za-z0-9._~/-]``, ``//``, ``/./``, ``/../``,
   a trailing ``/.`` or ``/..``, ``%``, ``\\``) or any (method, path) pair not in the table -> 403.
2. A route governed by a remote capability switch that is off -> 403.
3. A query string the route does not allow (any query on a route without parameters, an unknown or repeated
   parameter, a value that does not match) -> 400.
4. A body on a route without one -> 400; wrong content type -> 415; ``body_length`` over the route's limit -> 413
   (decided from the declared length, before any body byte is read).

Paths are matched exactly as received (no decoding or normalisation). Maintaining the list: change the
specification's table first, then this data, then the per-row tests in tests/test_relay_connector.py
(``WhitelistTest``); see docs/design/relay-connector.md.
"""

import re
from urllib.parse import unquote

UUID = '[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}'
NUMBER = '[0-9]+'
_SAFE_PATH = re.compile('/[A-Za-z0-9._~/-]*')
_DOT_SEGMENT = re.compile('(^|/)\\.{1,2}(/|$)')

# Body kinds.
NO_BODY = None
JSON = 'json'
IMAGE = 'image'
IMAGE_TYPES = frozenset({'image/jpeg', 'image/png', 'image/webp', 'image/gif', 'image/heic', 'image/heif'})

# Remote capability switches (11.5).
FOLDER_BROWSE = 'remote.allow_folder_browse'          # default on
GLOBAL_SETTINGS = 'remote.allow_global_settings'      # default off
CAPABILITY_DEFAULTS = {FOLDER_BROWSE: True, GLOBAL_SETTINGS: False}

KIB = 1024
MIB = 1024 * KIB


def _absolute_path(value):
    """``path=<encoded absolute path>``: percent-encoded, decoding to an absolute path without NUL."""
    if not re.fullmatch("[A-Za-z0-9._~!*'()%/+-]+", value) or re.search('%(?![0-9A-Fa-f]{2})', value):
        return False
    decoded = unquote(value, errors='strict')
    return decoded.startswith('/') and '\x00' not in decoded


class Param:
    __slots__ = ('name', 'check')

    def __init__(self, name, check):
        self.name = name
        self.check = re.compile(check).fullmatch if isinstance(check, str) else check


class Route:
    __slots__ = ('method', 'pattern', 'regex', 'params', 'body', 'max_body', 'capability', 'note')

    def __init__(self, method, pattern, params=(), body=NO_BODY, max_body=0, capability=None, note=''):
        self.method = method
        self.pattern = pattern
        self.regex = re.compile(pattern)
        self.params = {param.name: param for param in params}
        self.body = body
        self.max_body = max_body
        self.capability = capability
        self.note = note

    def __repr__(self):
        return 'Route(%s %s)' % (self.method, self.pattern)


S = '/api/sessions/' + UUID

ROUTES = (
    # ---- GET ----
    Route('GET', '/api/sessions', note='会话列表'),
    Route('GET', '/api/events', note='事件流，不缓冲，逐块转发'),
    Route('GET', '/api/models'),
    Route('GET', '/api/projects', params=[Param('host', 'claude|antigravity')]),
    Route('GET', '/api/folders', params=[Param('path', _absolute_path)], capability=FOLDER_BROWSE,
          note='列出个人目录下的文件夹名'),
    Route('GET', '/api/usage-limits'),
    Route('GET', '/api/claude-usage-limits'),
    Route('GET', '/api/antigravity-usage-limits', params=[Param('refresh', '1')]),
    Route('GET', '/api/antigravity-transport'),
    Route('GET', '/api/antigravity-launch/' + UUID, note='新建 Antigravity 会话时轮询'),
    Route('GET', '/api/host-icons/(codex|claude|antigravity)\\.png'),
    Route('GET', S + '/messages', params=[Param('since', NUMBER)]),
    Route('GET', S + '/images/' + NUMBER + '/' + NUMBER),
    Route('GET', S + '/uploads/[A-Za-z0-9_-]{24}\\.(jpg|png|webp|gif)'),
    Route('GET', S + '/followup'),
    Route('GET', S + '/questions'),
    Route('GET', S + '/confirmation'),
    # ---- POST ----
    Route('POST', '/api/threads', body=JSON, max_body=256 * KIB, note='新建会话'),
    Route('POST', '/api/antigravity-transport', body=JSON, max_body=1 * KIB, capability=GLOBAL_SETTINGS,
          note='修改全局设置'),
    Route('POST', S + '/followup', body=JSON, max_body=256 * KIB),
    Route('POST', S + '/questions', body=JSON, max_body=32 * KIB),
    Route('POST', S + '/approval', body=JSON, max_body=1 * KIB, note='本机服务自己限 256 B'),
    Route('POST', S + '/interrupt', body=JSON, max_body=1 * KIB),
    Route('POST', S + '/confirmation/resolve', body=JSON, max_body=1 * KIB),
    Route('POST', S + '/read', body=JSON, max_body=1 * KIB),
    Route('POST', S + '/archive', body=JSON, max_body=1 * KIB),
    Route('POST', S + '/uploads', body=IMAGE, max_body=8 * MIB),
    Route('POST', '/api/drafts/' + UUID + '/uploads', body=IMAGE, max_body=8 * MIB),
    # ---- PUT ----
    Route('PUT', S + '/confirmation', body=JSON, max_body=1 * KIB),
)


class Decision:
    __slots__ = ('allowed', 'status', 'reason', 'route')

    def __init__(self, allowed, status, reason, route=None):
        self.allowed = allowed
        self.status = status
        self.reason = reason       # short English tag for tests and logs (never the path)
        self.route = route

    def __repr__(self):
        return 'Decision(%r, %r, %r)' % (self.allowed, self.status, self.reason)


def _deny(status, reason, route=None):
    return Decision(False, status, reason, route)


def safe_path(path):
    """The path part (before '?') obeys 11.3's character and segment rules."""
    return (bool(_SAFE_PATH.fullmatch(path)) and '//' not in path and not _DOT_SEGMENT.search(path))


def find_route(method, path, routes=ROUTES):
    for route in routes:
        if route.method == method and route.regex.fullmatch(path):
            return route
    return None


def _query_ok(route, query):
    if query is None:
        return True
    if not route.params or query == '':
        return False
    seen = set()
    for part in query.split('&'):
        name, sep, value = part.partition('=')
        param = route.params.get(name)
        if not sep or param is None or name in seen or not value:
            return False
        seen.add(name)
        try:
            if not param.check(value):
                return False
        except (ValueError, UnicodeDecodeError):
            return False
    return True


def media_type(value):
    return (value or '').split(';', 1)[0].strip().lower()


def check_request(method, target, headers, body_length, capabilities, routes=ROUTES):
    """Decide whether to forward. ``target`` is the path with its query; ``headers`` the protocol request headers
    (lower-case pairs); ``capabilities`` maps the two switch names to booleans (missing = default)."""
    path, sep, query = target.partition('?')
    query = query if sep else None
    if method not in ('GET', 'POST', 'PUT'):
        return _deny(403, 'method')
    if not safe_path(path):
        return _deny(403, 'path')
    route = find_route(method, path, routes)
    if route is None:
        return _deny(403, 'not_allowed')
    if route.capability is not None:
        enabled = capabilities.get(route.capability, CAPABILITY_DEFAULTS[route.capability])
        if not enabled:
            return _deny(403, 'capability', route)
    if not _query_ok(route, query):
        return _deny(400, 'query', route)
    if route.body is NO_BODY:
        if body_length:
            return _deny(400, 'body', route)
        return Decision(True, 0, 'ok', route)
    content_type = media_type(dict(headers).get('content-type'))
    if route.body == JSON and content_type != 'application/json':
        return _deny(415, 'content_type', route)
    if route.body == IMAGE and content_type not in IMAGE_TYPES:
        return _deny(415, 'content_type', route)
    if body_length > route.max_body:
        return _deny(413, 'too_large', route)
    return Decision(True, 0, 'ok', route)
