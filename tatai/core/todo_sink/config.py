"""Read the optional, private Todo sink settings without exposing credentials."""

from dataclasses import dataclass, field, replace
from functools import lru_cache
import ipaddress
import json
import os
from pathlib import Path
import re
import stat
import unicodedata
from urllib.parse import urlsplit, urlunsplit

from tatai import paths

DEFAULT_CONFIG_PATH = Path('~/.config/personalai/tower_todo_sink.json')
CONFIG_ENV_VAR = 'TOWER_TODO_SINK_CONFIG'
PRIVACY_BLACKLIST_ENV_VAR = 'TOWER_TODO_PRIVACY_BLACKLIST'
DEFAULT_PRIVACY_BLACKLIST_PATH = Path('~/.config/personalai/privacy_blacklist.json')
DEFAULT_ENDPOINTS = {
    'mac': 'http://10.37.62.124:8787/api/focus/tower/events',
    'devbox': 'http://127.0.0.1:8787/api/focus/tower/events',
}
MAX_HTTP_TIMEOUT_SECONDS = 5.0
_BLACKLIST_KEYS = ('excluded_paths', 'excluded_projects', 'excluded_topics', 'excluded_session_ids')
_HOST_LABEL = re.compile(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', re.I | re.ASCII)
_ENCODED_UNSAFE = re.compile(r'%(?:0[0-9a-f]|1[0-9a-f]|7f|5c)', re.I)
_REMOTE_SLUG = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,63}', re.ASCII)
_STAT_ERROR = object()
_TOKEN_HEADER = re.compile(r'(?i)x-focus-ingest-token\s*[:=]\s*[^\r\n]*')


@dataclass
class TodoSinkConfig:
    enabled: bool = False
    endpoint: str = ''
    token_path: str = ''
    node: str = ''
    ui_base_url: str = ''
    config_path: str = ''
    privacy_blacklist: dict = field(default_factory=dict)
    disabled_reason: str = ''
    checkpoints_url: str = ''


def _read_owned_file(path, *, max_bytes=65536, require_private=True):
    # NONBLOCK lets us reject FIFOs at fstat without waiting for a writer.
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or (require_private and info.st_mode & 0o077)):
            raise PermissionError('unsafe_private_file')
        if info.st_size > max_bytes:
            raise ValueError('private_file_too_large')
        data = stream.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise ValueError('private_file_too_large')
    return data.decode('utf-8')


def _read_private_file(path, *, max_bytes=65536):
    return _read_owned_file(path, max_bytes=max_bytes, require_private=True)


def _is_loopback_url(url):
    if not isinstance(url, str) or not url.strip():
        return True
    try:
        host = (urlsplit(url).hostname or '').rstrip('.').lower()
    except ValueError:
        return False
    if not host:
        return False
    if host in ('localhost', '127.0.0.1', '::1'):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _remote_settings_candidates(*, env, data_dir=None):
    candidates = []
    seen = set()

    def _add(base):
        if base is None:
            return
        try:
            candidate = (Path(base).expanduser() / 'remote-settings.json').absolute()
        except (OSError, ValueError, TypeError, RuntimeError):
            return
        key = str(candidate)
        if key not in seen:
            seen.add(key)
            candidates.append(candidate)

    has_data_dir = data_dir is not None and bool(str(data_dir).strip())
    if has_data_dir:
        _add(data_dir)

    board_data_dir = env.get('BOARD_DATA_DIR')
    has_board_data_dir = isinstance(board_data_dir, str) and bool(board_data_dir.strip())
    if has_board_data_dir:
        _add(board_data_dir.strip())

    proc_home = os.environ.get('HOME')
    env_home = env.get('HOME')
    home_overridden = bool(env_home) and env_home != proc_home
    if not has_data_dir and not has_board_data_dir and not home_overridden:
        _add(paths.DATA_DIR)

    home = env_home or proc_home
    if isinstance(home, str) and home.strip():
        home_path = Path(home)
        _add(home_path / 'Library' / 'Application Support' / 'Tower')
        _add(home_path / '.tower-devbox')

    return tuple(candidates)


def _remote_ui_base_url_from_settings(raw):
    if not isinstance(raw, dict) or raw.get('enabled') is not True:
        return None
    relay_url = raw.get('relay_url')
    custom_slug = raw.get('custom_slug')
    if not isinstance(relay_url, str) or not isinstance(custom_slug, str):
        return None
    relay_url = relay_url.strip()
    custom_slug = custom_slug.strip()
    if relay_url.lower().startswith('wss://'):
        relay_url = 'https://' + relay_url[6:]
    elif relay_url.lower().startswith('ws://'):
        relay_url = 'http://' + relay_url[5:]
    relay_url = relay_url.rstrip('/')
    if relay_url.endswith('/v1/agent'):
        relay_url = relay_url[:-len('/v1/agent')].rstrip('/')
    if not validate_http_url(relay_url) or '?' in relay_url or '#' in relay_url:
        return None
    if not _REMOTE_SLUG.fullmatch(custom_slug):
        return None
    resolved = f'{relay_url}/{custom_slug}'
    if not validate_http_url(resolved) or '?' in resolved or '#' in resolved:
        return None
    return resolved


def _read_remote_settings(path):
    try:
        raw = json.loads(_read_owned_file(path, max_bytes=65536, require_private=False))
    except (OSError, ValueError, TypeError, RuntimeError):
        return None
    return _remote_ui_base_url_from_settings(raw)


def validate_http_url(url):
    if not isinstance(url, str) or not url or '\\' in url or _ENCODED_UNSAFE.search(url):
        return False
    if any(ch.isspace() or unicodedata.category(ch).startswith('C') for ch in url):
        return False
    try:
        parts = urlsplit(url)
        host = parts.hostname
        port = parts.port
        if (parts.scheme not in ('http', 'https') or not host or '@' in parts.netloc
                or '%' in host or port == 0 or parts.netloc.endswith(':')):
            return False
        if '[' in parts.netloc or ']' in parts.netloc:
            return bool(re.fullmatch(r'\[[0-9a-f:.]+\](?::[0-9]+)?', parts.netloc, re.I)
                        and ipaddress.IPv6Address(host))
        host = host.removesuffix('.').encode('idna').decode('ascii')
        return len(host) <= 253 and all(_HOST_LABEL.fullmatch(label) for label in host.split('.'))
    except (ValueError, UnicodeError):
        return False


def derive_checkpoints_url(endpoint: str) -> str:
    if not validate_http_url(endpoint):
        raise ValueError('invalid endpoint')
    parts = urlsplit(endpoint)
    path = parts.path
    if path.endswith('/events'):
        path = path[:-len('/events')] + '/checkpoints'
    else:
        path = '/api/focus/tower/checkpoints'
    return urlunsplit((parts.scheme, parts.netloc, path, '', ''))


def scrub_secret_text(text, secret=None, max_len=240):
    if not isinstance(text, str) or not text:
        return ''
    # Without a known token, arbitrary transport exceptions cannot be safely echoed.
    if not isinstance(secret, str) or not secret:
        return '[REDACTED]'[:max_len]
    scrubbed = _TOKEN_HEADER.sub('[REDACTED]', text.replace(secret, '[REDACTED]'))
    return ' '.join(scrubbed.split())[:max_len]


def load_ingest_token(token_path):
    try:
        token = _read_private_file(Path(token_path).expanduser()).strip(' \t\r\n')
    except FileNotFoundError:
        return None, 'token_missing'
    except (OSError, ValueError, TypeError, RuntimeError):
        return None, 'token_unavailable'
    if not token or any(not 33 <= ord(ch) <= 126 for ch in token):
        return None, 'token_invalid'
    return token, ''


def load_privacy_blacklist(config_data=None, *, env=None):
    env = os.environ if env is None else env
    config_data = config_data if isinstance(config_data, dict) else {}
    raw_path = (config_data.get('privacy_blacklist_path') or env.get(PRIVACY_BLACKLIST_ENV_VAR)
                or DEFAULT_PRIVACY_BLACKLIST_PATH)
    try:
        external = json.loads(_read_private_file(Path(raw_path).expanduser()))
    except (OSError, ValueError, TypeError, RuntimeError):
        external = {}
    if not isinstance(external, dict):
        external = {}

    rules = {}
    for source in (config_data, external):
        for name in _BLACKLIST_KEYS:
            values = source.get(name)
            if isinstance(values, str):
                values = [values]
            if isinstance(values, (list, tuple)):
                entries = [value.strip() for value in values if isinstance(value, str) and value.strip()]
                if entries:
                    rules[name] = list(dict.fromkeys([*rules.get(name, ()), *entries]))
    return rules


def _config_file_key(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    except OSError:
        return _STAT_ERROR
    # Permission changes must invalidate a cached decision even without a write.
    return (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size,
            info.st_ctime_ns, info.st_mode, info.st_uid)


@lru_cache(maxsize=32)
def _sink_config_settings(path, file_key, uid, home, default_port):
    config = TodoSinkConfig(config_path=str(path))
    if file_key is None:
        config.disabled_reason = 'config_missing'
        return config, {}
    try:
        data = json.loads(_read_private_file(path))
    except PermissionError:
        config.disabled_reason = 'config_unavailable'
        return config, {}
    except (ValueError, TypeError, RuntimeError):
        config.disabled_reason = 'config_unavailable'
        return config, {}
    if not isinstance(data, dict):
        config.disabled_reason = 'config_invalid'
        return config, {}
    if data.get('enabled') is not True:
        config.disabled_reason = 'config_disabled'
        return config, {}
    node = data.get('node')
    if not isinstance(node, str) or node not in DEFAULT_ENDPOINTS:
        config.disabled_reason = 'invalid_node'
        return config, {}
    endpoint = data.get('endpoint', DEFAULT_ENDPOINTS[node])
    if 'ui_base_url' not in data or data['ui_base_url'] == '':
        ui_base_url = f'http://127.0.0.1:{default_port}'
    else:
        ui_base_url = data['ui_base_url']
    if not validate_http_url(endpoint) or '#' in endpoint:
        config.disabled_reason = 'invalid_endpoint'
        return config, {}
    checkpoints_url = data.get('checkpoints_url', '')
    if checkpoints_url != '' and (not validate_http_url(checkpoints_url) or '#' in checkpoints_url):
        config.disabled_reason = 'invalid_checkpoints_url'
        return config, {}
    config.checkpoints_url = checkpoints_url or derive_checkpoints_url(endpoint)
    if not validate_http_url(ui_base_url) or '?' in ui_base_url or '#' in ui_base_url:
        config.disabled_reason = 'invalid_ui_base_url'
        return config, {}

    token_path = data.get('token_path')
    if not isinstance(token_path, str) or not token_path.strip():
        config.disabled_reason = 'token_missing'
        return config, {}
    config.node = node
    config.endpoint = endpoint
    config.token_path = str(Path(token_path).expanduser())
    config.ui_base_url = ui_base_url.rstrip('/')
    blacklist = {key: data[key] for key in (*_BLACKLIST_KEYS, 'privacy_blacklist_path') if key in data}
    return config, blacklist


@lru_cache(maxsize=32)
def _sink_config_with_dependencies(path, file_key, uid, home, default_port, env_signature,
                                   token_key, blacklist_key, remote_keys):
    config, data = _sink_config_settings(path, file_key, uid, home, default_port)
    _, reason = load_ingest_token(config.token_path)
    if reason:
        return TodoSinkConfig(disabled_reason=reason)
    ui_base_url = config.ui_base_url
    if _is_loopback_url(ui_base_url):
        for remote_path_str, remote_key in remote_keys:
            if remote_key is None:
                continue
            resolved = _read_remote_settings(Path(remote_path_str))
            if resolved:
                ui_base_url = resolved
                break
    return replace(config, enabled=True, ui_base_url=ui_base_url, privacy_blacklist=load_privacy_blacklist(
        data, env=dict(env_signature),
    ))


def load_sink_config(config_path=None, *, env=None, default_port=50544, data_dir=None):
    env = os.environ if env is None else env
    raw_path = config_path if config_path is not None else (env.get(CONFIG_ENV_VAR) or DEFAULT_CONFIG_PATH)
    display_path = ''
    try:
        display_path = Path(raw_path).expanduser()
        # Keep the final path component intact so O_NOFOLLOW still rejects symlinks.
        path = display_path.absolute()
        key = _config_file_key(path)
        uid, home = os.getuid(), os.environ.get('HOME')
        if key is _STAT_ERROR:
            return TodoSinkConfig(config_path=str(display_path), disabled_reason='config_unavailable')
        config, data = _sink_config_settings(path, key, uid, home, default_port)
        if not config.token_path:
            return replace(config, config_path=str(display_path))
        env_signature = tuple((name, env.get(name)) for name in (CONFIG_ENV_VAR, PRIVACY_BLACKLIST_ENV_VAR))
        token_key = _config_file_key(Path(config.token_path))
        blacklist_path = data.get('privacy_blacklist_path') or env.get(PRIVACY_BLACKLIST_ENV_VAR)
        try:
            blacklist_key = _config_file_key(Path(blacklist_path or DEFAULT_PRIVACY_BLACKLIST_PATH).expanduser())
        except (ValueError, TypeError, RuntimeError):
            blacklist_key = _STAT_ERROR
        remote_keys = ()
        if _is_loopback_url(config.ui_base_url):
            remote_candidates = _remote_settings_candidates(env=env, data_dir=data_dir)
            remote_keys = tuple((str(candidate), _config_file_key(candidate)) for candidate in remote_candidates)
        has_remote_stat_error = any(rkey is _STAT_ERROR for _, rkey in remote_keys)
        load = _sink_config_with_dependencies
        if token_key is _STAT_ERROR or blacklist_key is _STAT_ERROR or has_remote_stat_error:
            load = load.__wrapped__
        config = load(path, key, uid, home, default_port, env_signature, token_key, blacklist_key, remote_keys)
        return replace(config, config_path=str(display_path),
                       privacy_blacklist={name: list(values) for name, values in config.privacy_blacklist.items()})
    except FileNotFoundError:
        return TodoSinkConfig(config_path=str(display_path), disabled_reason='config_missing')
    except (OSError, ValueError, TypeError, RuntimeError):
        return TodoSinkConfig(config_path=str(display_path), disabled_reason='config_unavailable')
