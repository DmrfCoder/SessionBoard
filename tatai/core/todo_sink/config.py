"""Read the optional, private Todo sink settings without exposing credentials."""

from dataclasses import dataclass, field
import ipaddress
import json
import os
from pathlib import Path
import re
import stat
import unicodedata
from urllib.parse import urlsplit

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


def _read_private_file(path, *, max_bytes=65536):
    # NONBLOCK lets us reject FIFOs at fstat without waiting for a writer.
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o077):
            raise PermissionError('unsafe_private_file')
        if info.st_size > max_bytes:
            raise ValueError('private_file_too_large')
        data = stream.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise ValueError('private_file_too_large')
    return data.decode('utf-8')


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


def load_sink_config(config_path=None, *, env=None, default_port=50544):
    env = os.environ if env is None else env
    raw_path = config_path if config_path is not None else (env.get(CONFIG_ENV_VAR) or DEFAULT_CONFIG_PATH)
    config = TodoSinkConfig()
    try:
        path = Path(raw_path).expanduser()
        config.config_path = str(path)
        data = json.loads(_read_private_file(path))
    except FileNotFoundError:
        config.disabled_reason = 'config_missing'
        return config
    except (OSError, ValueError, TypeError, RuntimeError):
        config.disabled_reason = 'config_unavailable'
        return config
    if not isinstance(data, dict):
        config.disabled_reason = 'config_invalid'
        return config
    if data.get('enabled') is not True:
        config.disabled_reason = 'config_disabled'
        return config
    node = data.get('node')
    if not isinstance(node, str) or node not in DEFAULT_ENDPOINTS:
        config.disabled_reason = 'invalid_node'
        return config
    endpoint = data.get('endpoint', DEFAULT_ENDPOINTS[node])
    ui_base_url = data.get('ui_base_url', f'http://127.0.0.1:{default_port}')
    if not validate_http_url(endpoint) or '#' in endpoint:
        config.disabled_reason = 'invalid_endpoint'
        return config
    if not validate_http_url(ui_base_url) or '?' in ui_base_url or '#' in ui_base_url:
        config.disabled_reason = 'invalid_ui_base_url'
        return config

    token_path = data.get('token_path')
    if not isinstance(token_path, str) or not token_path.strip():
        config.disabled_reason = 'token_missing'
        return config
    _, reason = load_ingest_token(token_path)
    if reason:
        config.disabled_reason = reason
        return config
    config.enabled = True
    config.node = node
    config.endpoint = endpoint
    config.token_path = str(Path(token_path).expanduser())
    config.ui_base_url = ui_base_url.rstrip('/')
    config.privacy_blacklist = load_privacy_blacklist(data, env=env)
    return config
