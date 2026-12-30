"""Local HTTP interface authentication and principal resolution (decisions.md D8, relay-protocol.md 11.1).

Three authenticated principal kinds are supported:

- ``browser``: local browser authenticated via an expiring HMAC-signed HttpOnly, SameSite=Strict
  session cookie obtained through a single-use bootstrap link (``/auth/bootstrap``).
- ``local_tool``: local host hooks, CLI helpers and the menu bar app authenticated via the 0600
  ``X-Board-Token`` file with no browser ``Origin`` header.
- ``remote_device``: requests forwarded by ``tatai.remote.forward.LocalForwarder`` carrying
  ``X-Tatai-Principal: remote-device``, a canonical 32-byte base64url ``X-Tatai-Device-Id``, and
  ``X-Tatai-Connector-Token`` matching the 0600 ``DATA_DIR/connector-token`` file.

Hard security rules apply regardless of ``auth.enforce``:

- Any request carrying any ``X-Tatai-*`` header MUST pass constant-time ``X-Tatai-Connector-Token``
  verification, strict ``X-Tatai-Principal`` / ``X-Tatai-Device-Id`` checks, and remote path
  restrictions, or it is rejected immediately with 403.
- ``remote_device`` principals are always denied access to ``/internal/*``, ``/api/hook``,
  ``/auth/*``, ``/health``, ``/api/claude-launch/*`` and non-``/api/`` paths (403).
"""
import base64
from dataclasses import dataclass
import errno
import hashlib
import hmac
import html
import json
import os
from pathlib import Path
import re
import secrets
import stat
import threading
import time
from typing import Optional
from urllib.parse import urlsplit

from tatai import identity, paths
from tatai.web.static import VISUAL_SANDBOX_HASHED_NAME

HEADER_BOARD_TOKEN = 'X-Board-Token'
HEADER_CONNECTOR_TOKEN = 'X-Tatai-Connector-Token'
HEADER_REMOTE_PRINCIPAL = 'X-Tatai-Principal'
HEADER_REMOTE_DEVICE_ID = 'X-Tatai-Device-Id'
HEADER_SHARE_ID = 'X-Tatai-Share-Id'
HEADER_GUEST_NAME = 'X-Tatai-Guest-Name'
REMOTE_PRINCIPAL_VALUE = 'remote-device'
SHARE_GUEST_PRINCIPAL_VALUE = 'share-guest'
REMOTE_HEADER_PREFIX = 'x-tatai-'
ALLOWED_REMOTE_HEADERS = frozenset({
    'x-tatai-principal',
    'x-tatai-device-id',
    'x-tatai-share-id',
    'x-tatai-guest-name',
    'x-tatai-connector-token',
})

CONNECTOR_TOKEN_FILENAME = 'connector-token'
AUTH_SETTINGS_FILENAME = 'auth-settings.json'
SESSION_SECRET_FILENAME = 'session-secret'
MIN_SESSION_SECRET_HEX_CHARS = 64
DEFAULT_SESSION_COOKIE_TTL = 30 * 24 * 3600
DEFAULT_SESSION_COOKIE_REFRESH_WINDOW = 15 * 24 * 3600
MIN_CONNECTOR_TOKEN_HEX_CHARS = 64  # 32 bytes hex

DEFAULT_BOOTSTRAP_TTL = 300
MAX_BOOTSTRAP_TTL = 3600
MAX_BOOTSTRAP_TICKETS = 64

_HEX_RE = re.compile(r'^[0-9a-fA-F]+$')
_B64URL_RE = re.compile(r'^[A-Za-z0-9_-]{43}$')
_SHARE_ID_RE = re.compile(r'^[A-Za-z0-9_-]{22}$')
_GUEST_NAME_B64_RE = re.compile(r'^[A-Za-z0-9_-]{0,160}$')
_SHARE_HOST_ICON_RE = re.compile(r'^/api/host-icons/(?:codex|claude|antigravity)\.png$')
_SHARE_IMAGE_SUFFIX_RE = re.compile(r'^/images/[0-9]+/[0-9]+$')
_SHARE_UPLOAD_GET_SUFFIX_RE = re.compile(r'^/uploads/[A-Za-z0-9_-]{24}\.(?:jpg|png|webp|gif|mp4|mov|webm|m4v|poster\.jpg)$')
_COOKIE_NONCE_RE = re.compile(r'^[A-Za-z0-9_-]{16,128}$')
_COOKIE_EXP_RE = re.compile(r'^[1-9][0-9]{0,19}$')
_COOKIE_MAC_RE = re.compile(r'^[0-9a-f]{64}$')
_TASK_PAGE_RE = re.compile(r'^/tasks/[0-9a-f-]{36}$')
_REMOTE_PAIRING_ACTION_RE = re.compile(r'^/api/remote/pairing/requests/[0-9a-f]{16}/(?:confirm|reject)$')
_REMOTE_FEISHU_PATHS = frozenset({
    '/api/feishu/status',
    '/api/feishu/settings',
    '/api/feishu/bind-code',
    '/api/feishu/bind-target',
    '/api/feishu/unbind',
    '/api/feishu/test-token',
    '/api/feishu/test-card',
    '/api/feishu/reconnect',
})

_TRUTHY = frozenset({'1', 'true', 'yes', 'on'})
_FALSY = frozenset({'0', 'false', 'no', 'off'})


@dataclass(frozen=True)
class Principal:
    """Immutable authenticated (or transition-mode legacy) caller identity."""

    kind: str
    is_local: bool
    via: str
    device_id: Optional[str] = None
    authenticated: bool = True
    share_id: Optional[str] = None
    share_session_id: Optional[str] = None
    share_mode: Optional[str] = None
    share_tool_policy: Optional[str] = None
    share_guest_name: Optional[str] = None

    def to_dict(self):
        data = {
            'kind': self.kind,
            'is_local': self.is_local,
            'via': self.via,
            'device_id': self.device_id,
            'authenticated': self.authenticated,
        }
        if self.share_id is not None:
            data.update({
                'share_id': self.share_id,
                'share_session_id': self.share_session_id,
                'share_mode': self.share_mode,
                'share_tool_policy': self.share_tool_policy,
                'share_guest_name': self.share_guest_name,
            })
        return data


@dataclass(frozen=True)
class AuthError:
    """Structured rejection returned by authentication / authorization checks."""

    status: int
    code: str
    message: str
    html: bool = False


def write_private_text(path, text):
    """Atomically write ``text`` to ``path`` with strict 0600 permissions (no symlink following)."""
    target = Path(path)
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = target.with_name(f'.{target.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp')
    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, 'O_NOFOLLOW', 0)
        | getattr(os, 'O_CLOEXEC', 0)
    )
    fd = os.open(str(temporary), flags, 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as output:
            fd = -1
            output.write(text)
            output.flush()
            os.fsync(output.fileno())
    except BaseException:
        if fd >= 0:
            os.close(fd)
        try:
            temporary.unlink()
        except OSError:
            pass
        raise
    os.replace(str(temporary), str(target))
    return target


def _read_private_text_checked(path, limit=4096, mode_mask=0o077):
    """Read an owner-only regular file without following symlinks.

    Returns ``(text, status)`` where ``status`` is one of:
    ``'ok'``, ``'missing'``, ``'bad_perms'``, ``'oversized'``, ``'corrupt'``,
    or raises ``PermissionError`` for symlinks / non-regular files / foreign owners.
    """
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_CLOEXEC', 0)
    try:
        fd = os.open(str(path), flags)
    except FileNotFoundError:
        return (None, 'missing')
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise PermissionError(f'refusing symlinked auth file: {path}') from None
        raise
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise PermissionError(f'refusing non-regular auth file: {path}')
        if info.st_uid != os.getuid():
            raise PermissionError(f'refusing auth file owned by another user: {path}')
        if info.st_mode & mode_mask:
            return (None, 'bad_perms')
        if info.st_size > limit:
            return (None, 'oversized')
        chunks = []
        while True:
            chunk = os.read(fd, 4096)
            if not chunk:
                break
            chunks.append(chunk)
        return (b''.join(chunks).decode('utf-8', errors='strict'), 'ok')
    except UnicodeDecodeError:
        return (None, 'corrupt')
    finally:
        os.close(fd)


def valid_connector_token(value):
    return (
        isinstance(value, str)
        and len(value) >= MIN_CONNECTOR_TOKEN_HEX_CHARS
        and bool(_HEX_RE.fullmatch(value))
    )


def load_or_create_connector_token(data_dir=None):
    """Load or generate a >= 32-byte hex connector token stored at ``DATA_DIR/connector-token`` (0600)."""
    base = Path(data_dir) if data_dir is not None else paths.DATA_DIR
    token_path = base / CONNECTOR_TOKEN_FILENAME
    text, status = _read_private_text_checked(token_path, limit=4096)
    if status == 'ok':
        candidate = text.strip()
        if valid_connector_token(candidate):
            return candidate
    token = secrets.token_hex(32)
    write_private_text(token_path, token)
    return token


def valid_session_secret_hex(value):
    return (
        isinstance(value, str)
        and len(value) >= MIN_SESSION_SECRET_HEX_CHARS
        and len(value) % 2 == 0
        and bool(_HEX_RE.fullmatch(value))
    )


def load_or_create_session_secret(data_dir=None) -> bytes:
    """Reuse an owner-only signing key; repair missing, damaged or loosely protected files."""
    base = Path(data_dir) if data_dir is not None else paths.DATA_DIR
    secret_path = base / SESSION_SECRET_FILENAME
    text, status = _read_private_text_checked(secret_path)
    if status == 'ok' and valid_session_secret_hex(text.strip()):
        return bytes.fromhex(text.strip())
    return rotate_session_secret(base)


def rotate_session_secret(data_dir=None) -> bytes:
    """Atomically replace the signing key, refusing unsafe existing targets."""
    base = Path(data_dir) if data_dir is not None else paths.DATA_DIR
    secret_path = base / SESSION_SECRET_FILENAME
    _read_private_text_checked(secret_path)
    secret = secrets.token_bytes(32)
    write_private_text(secret_path, secret.hex())
    return secret


def auth_settings_path(data_dir=None):
    base = Path(data_dir) if data_dir is not None else paths.DATA_DIR
    return base / AUTH_SETTINGS_FILENAME


def _parse_bool_env(raw):
    if raw is None:
        return None
    cleaned = raw.strip().lower()
    if not cleaned:
        return None
    if cleaned in _TRUTHY:
        return True
    if cleaned in _FALSY:
        return False
    return None


def read_auth_enforce(data_dir=None):
    """Return whether ``auth.enforce`` is active.

    Precedence: ``BOARD_AUTH_ENFORCE`` environment variable (when set to a recognized boolean),
    then ``DATA_DIR/auth-settings.json``, otherwise ``False`` for smooth compatibility with
    existing tunnel installs and legacy tests.
    """
    env_value = _parse_bool_env(os.environ.get(identity.ENV_AUTH_ENFORCE))
    if env_value is not None:
        return env_value
    settings_file = auth_settings_path(data_dir)
    try:
        # Non-secret config file: must not be writable by group/others, even if hand-edited.
        text, status = _read_private_text_checked(settings_file, limit=65536, mode_mask=0o022)
    except (OSError, PermissionError):
        return False
    if status != 'ok' or not text:
        return False
    try:
        data = json.loads(text)
    except ValueError:
        return False
    if not isinstance(data, dict):
        return False
    if isinstance(data.get('enforce'), bool):
        return data['enforce']
    nested = data.get('auth')
    if isinstance(nested, dict) and isinstance(nested.get('enforce'), bool):
        return nested['enforce']
    return False


def set_auth_enforce(enabled, data_dir=None):
    """Atomically persist ``auth.enforce`` to ``DATA_DIR/auth-settings.json`` (0600)."""
    if not isinstance(enabled, bool):
        raise ValueError('auth.enforce must be a boolean')
    settings_file = auth_settings_path(data_dir)
    existing = {}
    try:
        text, status = _read_private_text_checked(settings_file, limit=65536, mode_mask=0o022)
        if status == 'ok' and text:
            loaded = json.loads(text)
            if isinstance(loaded, dict):
                existing = loaded
    except (OSError, PermissionError, ValueError):
        existing = {}
    existing['enforce'] = enabled
    write_private_text(settings_file, json.dumps(existing, ensure_ascii=False, indent=2) + '\n')
    return enabled


def valid_device_id(value):
    """Validate a canonical 32-byte unpadded base64url device_id (43 ASCII chars)."""
    if not isinstance(value, str) or not _B64URL_RE.fullmatch(value):
        return False
    try:
        raw = base64.urlsafe_b64decode(value + '=')
    except ValueError:
        return False
    if len(raw) != 32:
        return False
    canonical = base64.urlsafe_b64encode(raw).rstrip(b'=').decode('ascii')
    return canonical == value


def validate_next_path(next_path):
    """Validate that ``next_path`` is a safe same-origin relative path starting with a single ``/``."""
    if not isinstance(next_path, str) or not next_path or len(next_path) > 2048:
        raise ValueError('invalid next path')
    if not next_path.startswith('/') or next_path.startswith('//'):
        raise ValueError('invalid next path')
    if '\\' in next_path:
        raise ValueError('invalid next path')
    if any(not (0x21 <= ord(ch) <= 0x7E) for ch in next_path):
        raise ValueError('invalid next path')
    parts = urlsplit(next_path)
    if parts.scheme or parts.netloc:
        raise ValueError('invalid next path')
    if not parts.path.startswith('/') or parts.path.startswith('//'):
        raise ValueError('invalid next path')
    if parts.path == '/auth/bootstrap':
        raise ValueError('invalid next path')
    return next_path


def valid_share_id(value):
    """Validate a canonical 16-byte unpadded base64url share_id (22 ASCII chars)."""
    if not isinstance(value, str) or not _SHARE_ID_RE.fullmatch(value):
        return False
    try:
        raw = base64.urlsafe_b64decode(value + '==')
    except ValueError:
        return False
    if len(raw) != 16:
        return False
    canonical = base64.urlsafe_b64encode(raw).rstrip(b'=').decode('ascii')
    return canonical == value


def decode_guest_name_header(value):
    """Decode base64url-encoded UTF-8 guest name carried on X-Tatai-Guest-Name."""
    if not value:
        return '访客'
    if not isinstance(value, str) or not _GUEST_NAME_B64_RE.fullmatch(value):
        return None
    pad = '=' * (-len(value) % 4)
    try:
        raw = base64.urlsafe_b64decode(value + pad)
        text = raw.decode('utf-8')
    except (ValueError, UnicodeDecodeError):
        return None
    if any(ord(ch) < 0x20 or 0x7F <= ord(ch) <= 0x9F for ch in text):
        return None
    cleaned = ' '.join(text.split()).strip()
    return (cleaned or '访客')[:32]


def share_path_allowed(method, path, session_id, mode):
    """Hard single-session defense-in-depth path policy for authenticated share guests."""
    if not isinstance(path, str) or not isinstance(session_id, str) or not session_id:
        return False
    if method == 'GET':
        if path in {'/api/share/session', '/api/events'}:
            return True
        if _SHARE_HOST_ICON_RE.fullmatch(path):
            return True
        prefix = f'/api/sessions/{session_id}'
        if not path.startswith(prefix):
            return False
        rest = path[len(prefix):]
        if rest in {'/messages', '/followup', '/questions'}:
            return True
        if _SHARE_IMAGE_SUFFIX_RE.fullmatch(rest) or _SHARE_UPLOAD_GET_SUFFIX_RE.fullmatch(rest):
            return True
        return False
    if method == 'POST' and mode == 'chat':
        prefix = f'/api/sessions/{session_id}'
        if not path.startswith(prefix):
            return False
        rest = path[len(prefix):]
        return rest in {'/followup', '/uploads', '/questions'}
    return False


def remote_path_allowed(path):
    """Defense-in-depth server-side path policy for authenticated remote devices (11.3 & 11.6)."""
    if not isinstance(path, str) or not path.startswith('/api/'):
        return False
    if path == '/api/hook' or path.startswith('/api/claude-launch/') or path == '/api/share/session':
        return False
    if path == '/api/admin' or path.startswith('/api/admin/'):
        return False
    if path == '/api/nodes' or path.startswith('/api/nodes/'):
        return False
    if path == '/api/todo-sink' or path.startswith('/api/todo-sink/'):
        return False
    if path.startswith('/api/sessions/') and ':' in path:
        return False
    if path == '/api/feishu' or path.startswith('/api/feishu/'):
        return path in _REMOTE_FEISHU_PATHS
    if path == '/api/remote' or path.startswith('/api/remote/'):
        return path == '/api/remote/pairing/requests' or bool(_REMOTE_PAIRING_ACTION_RE.fullmatch(path))
    return True


def is_page_path(path):
    return path == '/' or bool(_TASK_PAGE_RE.fullmatch(path))


def is_preview_frame_path(path):
    return (
        isinstance(path, str)
        and not path.startswith(('/api/', '/internal/'))
        and (path == '/preview-frame.html' or path.endswith('/preview-frame.html'))
    )


def is_mermaid_frame_path(path):
    return (
        isinstance(path, str)
        and not path.startswith(('/api/', '/internal/'))
        and path.endswith('/mermaid-frame.html')
    )


def is_visual_sandbox_path(path):
    if not isinstance(path, str):
        return False
    prefix, sep, name = path.rpartition('/')
    return bool(sep and name in ('visual-sandbox.html', VISUAL_SANDBOX_HASHED_NAME)
                and (not prefix or _TASK_PAGE_RE.fullmatch(prefix)))


def header_values(headers, name):
    """Return all header values matching ``name`` case-insensitively (works for HTTPMessage and dict)."""
    if headers is None:
        return []
    if hasattr(headers, 'get_all'):
        return [v for v in (headers.get_all(name) or ()) if v is not None]
    target = name.lower()
    return [value for key, value in headers.items() if isinstance(key, str) and key.lower() == target and value is not None]


_header_values = header_values


def _header_names_with_prefix(headers, prefix):
    if headers is None:
        return []
    low = prefix.lower()
    keys = headers.keys() if hasattr(headers, 'keys') else ()
    return [k.lower() for k in keys if isinstance(k, str) and k.lower().startswith(low)]


def _extract_cookie_values(headers, cookie_name):
    """Extract all values for ``cookie_name`` without choking on malformed foreign localhost cookies."""
    found = []
    for raw_header in _header_values(headers, 'Cookie'):
        if not isinstance(raw_header, str):
            continue
        for chunk in raw_header.split(';'):
            name, sep, value = chunk.partition('=')
            if sep and name.strip() == cookie_name:
                val = value.strip()
                if val:
                    found.append(val)
    return found


def _constant_time_equal(provided, expected):
    if not isinstance(provided, str) or not isinstance(expected, str) or not expected:
        return False
    return hmac.compare_digest(provided.encode('utf-8'), expected.encode('utf-8'))


class AuthManager:
    """Expiring session cookie signer and single-use bootstrap ticket manager."""

    def __init__(self, board_token=None, connector_token=None, data_dir=None, enforce=None,
                 clock=time.monotonic, max_tickets=MAX_BOOTSTRAP_TICKETS,
                 session_secret=None, session_ttl=DEFAULT_SESSION_COOKIE_TTL,
                 session_refresh_window=DEFAULT_SESSION_COOKIE_REFRESH_WINDOW, wall_clock=time.time):
        self._board_token = board_token
        self._connector_token = connector_token
        self._data_dir = Path(data_dir) if data_dir is not None else None
        self._enforce_override = bool(enforce) if enforce is not None else None
        self._clock = clock
        self._max_tickets = max(1, int(max_tickets))
        self._wall_clock = wall_clock
        self._session_ttl = int(session_ttl)
        self._session_refresh_window = int(session_refresh_window)
        if self._session_ttl <= 0 or self._session_refresh_window < 0:
            raise ValueError('invalid session lifetime or refresh window')
        if session_secret is not None:
            if isinstance(session_secret, str) and valid_session_secret_hex(session_secret):
                session_secret = bytes.fromhex(session_secret)
            if not isinstance(session_secret, (bytes, bytearray)) or len(session_secret) < 32:
                raise ValueError('session_secret must contain at least 32 bytes')
            self._session_secret = bytes(session_secret)
        elif self._data_dir is not None:
            self._session_secret = load_or_create_session_secret(self._data_dir)
        else:
            self._session_secret = secrets.token_bytes(32)
        self._tickets = {}  # sha256(ticket) -> (expires_at, next_path)
        self._lock = threading.Lock()

    def __repr__(self):
        return f'AuthManager(enforce={self.enforce!r})'

    @property
    def enforce(self):
        if self._enforce_override is not None:
            return self._enforce_override
        return read_auth_enforce(self._data_dir)

    @enforce.setter
    def enforce(self, value):
        if value is None:
            self._enforce_override = None
        elif isinstance(value, bool):
            self._enforce_override = value
        else:
            raise ValueError('enforce must be a boolean or None')

    def _sign_session_nonce(self, payload):
        with self._lock:
            return hmac.new(self._session_secret, payload.encode('ascii'), hashlib.sha256).hexdigest()

    def issue_session_cookie_value(self, ttl=None):
        actual_ttl = self._session_ttl if ttl is None else int(ttl)
        if actual_ttl <= 0:
            raise ValueError('session ttl must be positive')
        exp = int(self._wall_clock()) + actual_ttl
        nonce = secrets.token_urlsafe(24)
        payload = f'v1.{exp}.{nonce}'
        return f'{payload}.{self._sign_session_nonce(payload)}'

    def session_cookie_header(self, value=None, max_age=None):
        actual_max_age = self._session_ttl if max_age is None else int(max_age)
        token = value if value is not None else self.issue_session_cookie_value(ttl=actual_max_age)
        return f'{identity.COOKIE_SESSION}={token}; Max-Age={actual_max_age}; HttpOnly; SameSite=Strict; Path=/'

    def verify_session_cookie(self, value):
        if not isinstance(value, str):
            return False
        parts = value.split('.')
        if len(parts) != 4:
            return False
        version, exp, nonce, provided_mac = parts
        if (version != 'v1' or not _COOKIE_EXP_RE.fullmatch(exp)
                or not _COOKIE_NONCE_RE.fullmatch(nonce) or not _COOKIE_MAC_RE.fullmatch(provided_mac)):
            return False
        expected_mac = self._sign_session_nonce(f'{version}.{exp}.{nonce}')
        return hmac.compare_digest(provided_mac, expected_mac) and int(exp) > int(self._wall_clock())

    def refresh_cookie_header_if_needed(self, headers):
        for value in _extract_cookie_values(headers, identity.COOKIE_SESSION):
            if self.verify_session_cookie(value):
                if int(value.split('.')[1]) - int(self._wall_clock()) <= self._session_refresh_window:
                    return self.session_cookie_header()
                return None
        return None

    def rotate_session_secret(self):
        with self._lock:
            secret = (rotate_session_secret(self._data_dir) if self._data_dir is not None
                      else secrets.token_bytes(32))
            self._session_secret = secret

    def _prune_locked(self, now):
        expired = [digest for digest, (expires_at, _) in self._tickets.items() if expires_at <= now]
        for digest in expired:
            del self._tickets[digest]

    def issue_bootstrap_ticket(self, ttl=DEFAULT_BOOTSTRAP_TTL, next_path='/'):
        """Issue a single-use bootstrap ticket valid for ``ttl`` seconds, bound to a safe ``next_path``."""
        if isinstance(ttl, bool) or not isinstance(ttl, (int, float)) or not (0 < ttl <= MAX_BOOTSTRAP_TTL):
            raise ValueError(f'ttl must be between 0 and {MAX_BOOTSTRAP_TTL} seconds')
        safe_next = validate_next_path(next_path)
        ticket = secrets.token_urlsafe(32)
        digest = hashlib.sha256(ticket.encode('ascii')).digest()
        now = self._clock()
        with self._lock:
            self._prune_locked(now)
            while len(self._tickets) >= self._max_tickets:
                oldest = next(iter(self._tickets))
                del self._tickets[oldest]
            self._tickets[digest] = (now + float(ttl), safe_next)
        return ticket

    def consume_bootstrap_ticket(self, ticket):
        """Atomically verify and consume a bootstrap ticket, returning its ``next_path`` or ``None``."""
        if not isinstance(ticket, str) or not ticket or len(ticket) > 256:
            return None
        try:
            raw = ticket.encode('ascii')
        except UnicodeEncodeError:
            return None
        digest = hashlib.sha256(raw).digest()
        now = self._clock()
        with self._lock:
            self._prune_locked(now)
            entry = self._tickets.pop(digest, None)
        if entry is None:
            return None
        expires_at, next_path = entry
        if expires_at <= now:
            return None
        return next_path

    def pending_ticket_count(self):
        now = self._clock()
        with self._lock:
            self._prune_locked(now)
            return len(self._tickets)

    def bootstrap_url(self, ticket, host=None, port=None):
        actual_host = host or paths.HOST
        actual_port = port if port is not None else paths.PORT
        return f'http://{actual_host}:{actual_port}/auth/bootstrap?ticket={ticket}'


def resolve_principal(headers, board_token=None, connector_token=None, auth=None, enforce=None, share_store=None):
    """Resolve the request's ``Principal`` from HTTP headers.

    Returns ``(principal, None)`` or ``(None, AuthError)``.
    Any presence of ``X-Tatai-*`` headers forces strict remote-device or share-guest authentication
    and returns a 403 ``AuthError`` on any validation failure, regardless of ``enforce``.
    """
    actual_enforce = enforce if enforce is not None else (auth.enforce if auth is not None else read_auth_enforce())
    expected_board = board_token if board_token is not None else (auth._board_token if auth is not None else None)
    expected_connector = (
        connector_token if connector_token is not None else (auth._connector_token if auth is not None else None)
    )

    # 1. Hard rule: any X-Tatai-* header must strictly authenticate as remote_device or share_guest, else 403.
    remote_header_names = _header_names_with_prefix(headers, REMOTE_HEADER_PREFIX)
    if remote_header_names:
        if any(name not in ALLOWED_REMOTE_HEADERS for name in remote_header_names):
            return (None, AuthError(403, 'invalid_remote_identity', '远程设备身份头不被允许'))
        if _header_values(headers, HEADER_BOARD_TOKEN):
            return (None, AuthError(403, 'invalid_remote_identity', '远程请求不得混用本机令牌'))
        token_vals = _header_values(headers, HEADER_CONNECTOR_TOKEN)
        principal_vals = _header_values(headers, HEADER_REMOTE_PRINCIPAL)
        if len(token_vals) != 1 or len(principal_vals) != 1:
            return (None, AuthError(403, 'invalid_remote_identity', '远程设备身份头不完整或重复'))
        if not expected_connector or not _constant_time_equal(token_vals[0], expected_connector):
            return (None, AuthError(403, 'invalid_remote_identity', '连接器内部令牌校验失败'))
        principal_kind = principal_vals[0]
        if principal_kind == REMOTE_PRINCIPAL_VALUE:
            device_vals = _header_values(headers, HEADER_REMOTE_DEVICE_ID)
            if len(device_vals) != 1 or _header_values(headers, HEADER_SHARE_ID) or _header_values(headers, HEADER_GUEST_NAME):
                return (None, AuthError(403, 'invalid_remote_identity', '远程设备身份头不完整或重复'))
            device_id = device_vals[0]
            if not valid_device_id(device_id):
                return (None, AuthError(403, 'invalid_remote_identity', '远程设备标识格式无效'))
            return (
                Principal(
                    kind='remote_device',
                    is_local=False,
                    via='remote',
                    device_id=device_id,
                    authenticated=True,
                ),
                None,
            )
        if principal_kind == SHARE_GUEST_PRINCIPAL_VALUE:
            share_vals = _header_values(headers, HEADER_SHARE_ID)
            guest_vals = _header_values(headers, HEADER_GUEST_NAME)
            if len(share_vals) != 1 or len(guest_vals) > 1 or _header_values(headers, HEADER_REMOTE_DEVICE_ID):
                return (None, AuthError(403, 'invalid_share_identity', '访客身份头不完整或格式无效'))
            share_id_str = share_vals[0]
            if not valid_share_id(share_id_str):
                return (None, AuthError(403, 'invalid_share_identity', '分享标识格式无效'))
            guest_name = decode_guest_name_header(guest_vals[0] if guest_vals else '')
            if guest_name is None:
                return (None, AuthError(403, 'invalid_share_identity', '访客昵称格式无效'))
            if share_store is None:
                return (None, AuthError(403, 'share_unavailable', '分享服务不可用'))
            record = share_store.get_active_by_id_str(share_id_str)
            if record is None:
                return (None, AuthError(403, 'share_invalid', '该分享链接已失效或已被撤销'))
            return (
                Principal(
                    kind='share_guest',
                    is_local=False,
                    via='share',
                    device_id=None,
                    authenticated=True,
                    share_id=share_id_str,
                    share_session_id=record.session_id,
                    share_mode=record.mode,
                    share_tool_policy=record.tool_policy,
                    share_guest_name=guest_name,
                ),
                None,
            )
        return (None, AuthError(403, 'invalid_remote_identity', '远程主体标识无效'))

    # 2. Local tool / hook / menu bar app (X-Board-Token with no browser Origin header).
    board_token_vals = _header_values(headers, HEADER_BOARD_TOKEN)
    origin_vals = _header_values(headers, 'Origin')
    if len(board_token_vals) == 1 and not origin_vals and _constant_time_equal(board_token_vals[0], expected_board):
        return (
            Principal(kind='local_tool', is_local=True, via='local', device_id=None, authenticated=True),
            None,
        )

    # 3. Local browser authenticated by HttpOnly session cookie.
    if auth is not None:
        for cookie_val in _extract_cookie_values(headers, identity.COOKIE_SESSION):
            if auth.verify_session_cookie(cookie_val):
                return (
                    Principal(kind='browser', is_local=True, via='local', device_id=None, authenticated=True),
                    None,
                )

    # 4. Unauthenticated request.
    if actual_enforce:
        return (
            Principal(kind='unauthenticated', is_local=False, via='remote', device_id=None, authenticated=False),
            None,
        )

    # Transition compatibility mode (auth.enforce=False): preserve legacy User-Agent heuristic ONLY here.
    ua_vals = _header_values(headers, 'User-Agent')
    is_local = bool(ua_vals and any(isinstance(v, str) and v for v in ua_vals))
    return (
        Principal(
            kind='legacy',
            is_local=is_local,
            via='local' if is_local else 'remote',
            device_id=None,
            authenticated=False,
        ),
        None,
    )


def authorize_request(method, path, principal, enforce):
    """Check whether ``principal`` may access ``(method, path)``. Returns ``None`` or ``AuthError``."""
    # Hard rule: share_guest is strictly isolated to its single shared session regardless of enforce.
    if principal.kind == 'share_guest':
        if not share_path_allowed(method, path, principal.share_session_id, principal.share_mode):
            return AuthError(403, 'forbidden', '访客无权访问此接口')
        return None

    # Hard rule: remote_device can never reach internal, hook, auth, health or non-API paths.
    if principal.kind == 'remote_device':
        if not remote_path_allowed(path):
            return AuthError(403, 'forbidden', '远程设备无权访问此接口')
        return None

    if not enforce:
        return None

    # Health check stays reachable for local probes (service_control, menu bar app).
    if path == '/health':
        return None

    # Bootstrap exchange route handles its own single-use ticket validation.
    if method == 'GET' and path == '/auth/bootstrap':
        return None

    # Public static assets and sandbox frames contain no user data.
    if method in {'GET', 'HEAD'} and is_visual_sandbox_path(path):
        return None

    if method == 'GET' and (
        path.startswith('/assets/') or path in {'/favicon.ico', '/apple-touch-icon.png'}
        or is_preview_frame_path(path) or is_mermaid_frame_path(path)
    ):
        return None

    # Internal routes are strictly local_tool only.
    if path.startswith('/internal/'):
        if principal.authenticated and principal.kind == 'local_tool':
            return None
        return AuthError(403, 'forbidden', '内部接口仅允许本机受信任工具访问')

    # Legacy hook endpoint is strictly local_tool only.
    if path == '/api/hook':
        if principal.authenticated and principal.kind == 'local_tool':
            return None
        if not principal.authenticated:
            return AuthError(401, 'authentication_required', '访问看板接口需要本机鉴权')
        return AuthError(403, 'forbidden', '钩子接口仅允许本机受信任工具访问')

    # All other /api/* routes require any authenticated principal (browser, local_tool, remote_device).
    if path.startswith('/api/'):
        if principal.authenticated:
            return None
        return AuthError(
            401,
            'authentication_required',
            '访问看板接口需要鉴权，请从菜单栏点击「打开看板」或通过本机命令行重新打开',
        )

    # HTML dashboard entry requires an authenticated local browser cookie.
    if method == 'GET' and is_page_path(path):
        if principal.authenticated and principal.kind == 'browser':
            return None
        return AuthError(401, 'authentication_required', unauthorized_page_html(), html=True)

    return None


def _guide_html(title, heading, body_text):
    safe_title = html.escape(title)
    safe_heading = html.escape(heading)
    safe_body = html.escape(body_text)
    return (
        '<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
        f'<title>{safe_title}</title>'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        '<style>body{font-family:-apple-system,BlinkMacSystemFont,"PingFang SC",sans-serif;'
        'background:#f6f7f9;color:#1d2129;margin:0;padding:48px 20px;}'
        '.card{max-width:460px;margin:0 auto;background:#fff;border:1px solid #e5e6eb;'
        'border-radius:12px;padding:28px 24px;box-shadow:0 4px 16px rgba(0,0,0,.04);}'
        'h1{font-size:18px;margin:0 0 12px;}p{font-size:14px;line-height:1.6;color:#4e5969;margin:0 0 12px;}'
        'code{background:#f2f3f5;padding:2px 6px;border-radius:4px;font-size:13px;}</style></head>'
        f'<body><div class="card"><h1>{safe_heading}</h1><p>{safe_body}</p>'
        '<p>本机命令行也可以运行 <code>python3 scripts/open_board_url.py</code> 获取一次性打开链接。</p>'
        '</div></body></html>'
    )


def unauthorized_page_html():
    return _guide_html(
        f'{identity.PRODUCT_NAME} - 需要本机鉴权',
        '请从菜单栏重新打开看板',
        '当前看板已开启本机接口鉴权，浏览器需要通过一次性引导链接获取本地会话 Cookie 才能访问。请点击菜单栏中的「打开看板」重新进入。',
    )


def bootstrap_error_html(message):
    return _guide_html(
        f'{identity.PRODUCT_NAME} - 引导链接无效',
        '无法打开看板',
        message,
    )
