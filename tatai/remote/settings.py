"""Persistent remote-access settings stored at ``DATA_DIR/remote-settings.json`` (mode 0600, atomic).

Importing this module never imports optional third-party dependencies (``cryptography`` or ``websockets``).
All path lookups go through ``tatai.paths.DATA_DIR`` at call time so tests patching ``paths.DATA_DIR`` work.
"""

import json
import os
from pathlib import Path
import platform
import stat

from tatai import paths
from .constants import PIN_DIGITS
from .envelope import normalize_slug
from .link import RelayEndpoint
from .storage import StorageError, read_private_file, write_private_file
from .wire import encode_name

SETTINGS_FILE = 'remote-settings.json'
DEFAULT_RELAY_URL = 'https://jofun.net/tower'
DEFAULT_AGENT_NAME = '我的电脑'
DEFAULT_AGENT_NAME_MAX_BYTES = 64
MIN_CONFIRMATION_TIMEOUT = 15
MAX_CONFIRMATION_TIMEOUT = 3600
DEFAULT_CONFIRMATION_TIMEOUT = 120
MAX_SETTINGS_BYTES = 65536

SETTINGS_KEYS = frozenset({
    'enabled',
    'relay_url',
    'allow_folder_browse',
    'allow_global_settings',
    'confirmation_timeout',
    'agent_name',
    'custom_slug',
    'access_pin',
})
RESTART_KEYS = frozenset({
    'enabled',
    'relay_url',
    'confirmation_timeout',
    'agent_name',
    'custom_slug',
    'access_pin',
})
CAPABILITY_KEYS = frozenset({
    'allow_folder_browse',
    'allow_global_settings',
})


def settings_path(data_dir=None):
    base = Path(data_dir) if data_dir is not None else paths.DATA_DIR
    return base / SETTINGS_FILE


def _has_control_chars(text):
    return any(ord(ch) < 0x20 or 0x7F <= ord(ch) <= 0x9F for ch in text)


def default_agent_name(raw=None):
    """Default display name: cleaned ``platform.node()`` truncated to <= 64 UTF-8 bytes, or '我的电脑'."""
    source = platform.node() if raw is None else raw
    if not isinstance(source, str):
        return DEFAULT_AGENT_NAME
    cleaned = ''.join(ch for ch in source if ord(ch) >= 0x20 and not (0x7F <= ord(ch) <= 0x9F))
    cleaned = ' '.join(cleaned.split()).strip()
    if not cleaned:
        return DEFAULT_AGENT_NAME
    chars = []
    used = 0
    for ch in cleaned:
        size = len(ch.encode('utf-8'))
        if used + size > DEFAULT_AGENT_NAME_MAX_BYTES:
            break
        chars.append(ch)
        used += size
    result = ''.join(chars).strip()
    return result or DEFAULT_AGENT_NAME


def default_remote_settings():
    return {
        'enabled': False,
        'relay_url': DEFAULT_RELAY_URL,
        'allow_folder_browse': True,
        'allow_global_settings': False,
        'confirmation_timeout': DEFAULT_CONFIRMATION_TIMEOUT,
        'agent_name': default_agent_name(),
        'custom_slug': '',
        'access_pin': '',
    }


def validate_agent_name(value):
    """Validate an agent display name (1–96 UTF-8 bytes, no control characters)."""
    if not isinstance(value, str):
        raise ValueError('电脑名称必须是字符串')
    if _has_control_chars(value):
        raise ValueError('电脑名称不能包含控制字符')
    cleaned = value.strip()
    try:
        encode_name(cleaned)
    except ValueError:
        raise ValueError('电脑名称长度必须在 1–96 字节之间') from None
    return cleaned


def validate_remote_settings(raw, *, allow_insecure_loopback=False, base=None):
    """Validate and normalize remote settings; merges ``raw`` onto ``base`` (defaults when omitted)."""
    if not isinstance(raw, dict):
        raise ValueError('远程配置必须是 JSON 对象')
    unknown = sorted(set(raw.keys()) - SETTINGS_KEYS)
    if unknown:
        raise ValueError(f'包含不支持的远程配置项：{unknown[0]}')
    merged = dict(default_remote_settings() if base is None else base)
    merged.update(raw)

    enabled = merged.get('enabled')
    if not isinstance(enabled, bool):
        raise ValueError('enabled 必须是布尔值')

    relay_url = merged.get('relay_url')
    if not isinstance(relay_url, str):
        raise ValueError('中继地址必须是字符串')
    relay_url = relay_url.strip()
    if enabled:
        if not relay_url:
            raise ValueError('启用远程访问前必须填写有效的 https:// 或 wss:// 中继地址')
        RelayEndpoint(relay_url, allow_insecure_loopback=allow_insecure_loopback)
    elif relay_url:
        RelayEndpoint(relay_url, allow_insecure_loopback=allow_insecure_loopback)

    allow_folder_browse = merged.get('allow_folder_browse')
    if not isinstance(allow_folder_browse, bool):
        raise ValueError('allow_folder_browse 必须是布尔值')

    allow_global_settings = merged.get('allow_global_settings')
    if not isinstance(allow_global_settings, bool):
        raise ValueError('allow_global_settings 必须是布尔值')

    timeout = merged.get('confirmation_timeout')
    if isinstance(timeout, bool) or not isinstance(timeout, int) or not (
        MIN_CONFIRMATION_TIMEOUT <= timeout <= MAX_CONFIRMATION_TIMEOUT
    ):
        raise ValueError(f'配对确认时限必须是 {MIN_CONFIRMATION_TIMEOUT}–{MAX_CONFIRMATION_TIMEOUT} 之间的整数秒')

    agent_name = validate_agent_name(merged.get('agent_name'))

    raw_slug = merged.get('custom_slug', '')
    if not isinstance(raw_slug, str):
        raise ValueError('专属路径后缀必须是字符串')
    custom_slug = normalize_slug(raw_slug) if raw_slug.strip() else ''

    raw_pin = merged.get('access_pin', '')
    if not isinstance(raw_pin, str):
        raise ValueError('访问密码必须是 6 位数字')
    access_pin = raw_pin.strip()
    if access_pin and (len(access_pin) != PIN_DIGITS or not access_pin.isascii() or not access_pin.isdigit()):
        raise ValueError(f'访问密码必须是 {PIN_DIGITS} 位纯数字')

    return {
        'enabled': enabled,
        'relay_url': relay_url,
        'allow_folder_browse': allow_folder_browse,
        'allow_global_settings': allow_global_settings,
        'confirmation_timeout': timeout,
        'agent_name': agent_name,
        'custom_slug': custom_slug,
        'access_pin': access_pin,
    }


def _check_write_target(target, uid=None):
    """Refuse to overwrite a symlink, non-regular file, or file owned by another user."""
    uid = os.getuid() if uid is None else uid
    try:
        info = os.lstat(target)
    except FileNotFoundError:
        return
    except OSError:
        raise StorageError('无法检查远程配置文件状态', target) from None
    if stat.S_ISLNK(info.st_mode):
        raise StorageError('远程配置文件是符号链接，已拒绝使用', target)
    if not stat.S_ISREG(info.st_mode):
        raise StorageError('远程配置文件不是普通文件，已拒绝使用', target)
    if info.st_uid != uid:
        raise StorageError('远程配置文件不属于当前用户，已拒绝使用', target)


def load_remote_settings(data_dir=None, *, allow_insecure_loopback=False, uid=None):
    """Load and validate ``DATA_DIR/remote-settings.json`` (returns defaults when absent).

    Raises ``StorageError`` if the file is a symlink, has unsafe permissions, wrong owner, or invalid JSON,
    and ``ValueError`` if field values are out of range.
    """
    target = settings_path(data_dir)
    raw_bytes = read_private_file(str(target), uid=uid, limit=MAX_SETTINGS_BYTES)
    if raw_bytes is None:
        return default_remote_settings()
    try:
        data = json.loads(raw_bytes.decode('utf-8'))
    except (UnicodeDecodeError, ValueError):
        raise StorageError('远程配置文件已损坏，无法读取', str(target)) from None
    if not isinstance(data, dict):
        raise StorageError('远程配置文件格式无法识别', str(target))
    # Ignore unrecognized future keys when reading from disk while validating all known fields.
    known = {key: value for key, value in data.items() if key in SETTINGS_KEYS}
    return validate_remote_settings(known, allow_insecure_loopback=allow_insecure_loopback)


def save_remote_settings(settings, data_dir=None, *, allow_insecure_loopback=False, uid=None):
    """Validate and atomically persist ``DATA_DIR/remote-settings.json`` with strict 0600 permissions."""
    normalized = validate_remote_settings(settings, allow_insecure_loopback=allow_insecure_loopback)
    target = settings_path(data_dir)
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    _check_write_target(str(target), uid=uid)
    encoded = (json.dumps(normalized, ensure_ascii=False, indent=2) + '\n').encode('utf-8')
    write_private_file(str(target), encoded)
    return normalized
