"""Persistent Feishu channel settings and write-only App Secret storage.

Settings live at ``<DATA_DIR>/feishu-settings.json`` (mode 0600, ``O_NOFOLLOW``, atomic replace).
App Secrets are stored via an injectable :class:`SecretStore`: by default macOS Keychain
(``security add-generic-password -U -s tatai.feishu -a <app_id> -w ...``) with automatic fallback
to ``<DATA_DIR>/feishu-secret.json`` (mode 0600, ``O_NOFOLLOW``). HTTP responses never expose
``app_secret``; callers only see ``app_secret_set: bool``.

All path lookups resolve ``tatai.paths.DATA_DIR`` at call time so tests patching ``paths.DATA_DIR``
stay fully isolated.
"""

import errno
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import threading

from tatai import paths
from tatai.core.approvals.model import ENDPOINTS
from .config import (
    DOMAINS,
    RECEIVE_ID_TYPES,
    TOKEN_APIS,
    FeishuConfig,
    Recipient,
    Secret,
    _APP_ID,
    _ID,
    _SECRET,
    _check_base,
)
from .errors import FeishuConfigError, FeishuError, register_secret, scrub

SETTINGS_FILE = 'feishu-settings.json'
SECRET_FILE = 'feishu-secret.json'
KEYCHAIN_SERVICE = 'tatai.feishu'
KEYCHAIN_TIMEOUT = 3.0
MAX_SETTINGS_BYTES = 65536

CATEGORIES = ('completion', 'approval', 'question', 'error')
MODES = ('shared', 'custom')

PERSISTED_KEYS = frozenset({
    'enabled',
    'mode',
    'domain',
    'open_base',
    'accounts_base',
    'token_api',
    'app_id',
    'recipient',
    'allowed_operators',
    'categories',
    'endpoints',
    'projects',
})

UPDATE_KEYS = PERSISTED_KEYS | frozenset({
    'app_secret',
    'clear_app_secret',
    'adopt_detected_open_id',
})

_OPEN_ID_RE = re.compile(r'^ou_[A-Za-z0-9_\-]{1,125}$')


class FeishuStorageError(FeishuError):
    """A Feishu settings or secret file is unreadable, unsafe or malformed."""

    def __init__(self, message, path):
        self.path = str(path)
        super().__init__('%s（%s）' % (message, self.path))


def settings_path(data_dir=None):
    base = Path(data_dir) if data_dir is not None else paths.DATA_DIR
    return base / SETTINGS_FILE


def secret_path(data_dir=None):
    base = Path(data_dir) if data_dir is not None else paths.DATA_DIR
    return base / SECRET_FILE


# -- private 0600 O_NOFOLLOW file helpers -----------------------------------------------------


def _check_write_target(target, label, uid=None):
    """Refuse to overwrite a symlink, non-regular file, or file owned by another user."""
    uid = os.getuid() if uid is None else uid
    try:
        info = os.lstat(target)
    except FileNotFoundError:
        return
    except OSError:
        raise FeishuStorageError('无法检查%s状态' % label, target) from None
    if stat.S_ISLNK(info.st_mode):
        raise FeishuStorageError('%s是符号链接，已拒绝使用' % label, target)
    if not stat.S_ISREG(info.st_mode):
        raise FeishuStorageError('%s不是普通文件，已拒绝使用' % label, target)
    if info.st_uid != uid:
        raise FeishuStorageError('%s不属于当前用户，已拒绝使用' % label, target)


def read_private_file(path, *, label='飞书配置文件', uid=None, limit=MAX_SETTINGS_BYTES):
    """Read an owner-only 0600 regular file without following symlinks. Returns None if absent."""
    uid = os.getuid() if uid is None else uid
    path_str = os.fspath(path)
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_CLOEXEC', 0)
    try:
        fd = os.open(path_str, flags)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise FeishuStorageError('%s是符号链接，已拒绝使用' % label, path_str) from None
        raise FeishuStorageError('无法读取%s' % label, path_str) from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise FeishuStorageError('%s不是普通文件，已拒绝使用' % label, path_str)
        if info.st_uid != uid:
            raise FeishuStorageError('%s不属于当前用户，已拒绝使用' % label, path_str)
        if info.st_mode & 0o077:
            raise FeishuStorageError('%s权限过宽（应为 600），已拒绝使用；请执行 chmod 600' % label, path_str)
        if info.st_size > limit:
            raise FeishuStorageError('%s过大，已拒绝使用' % label, path_str)
        chunks = []
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            chunks.append(chunk)
        return b''.join(chunks)
    except OSError:
        raise FeishuStorageError('无法读取%s' % label, path_str) from None
    finally:
        os.close(fd)


def write_private_file(path, data, *, label='飞书配置文件', uid=None):
    """Atomically write ``data`` to ``path`` with strict 0600 permissions and no symlink following."""
    path_str = os.fspath(path)
    directory = os.path.dirname(path_str)
    os.makedirs(directory, mode=0o700, exist_ok=True)
    _check_write_target(path_str, label, uid=uid)
    temporary = os.path.join(directory, '.%s.%s.tmp' % (os.path.basename(path_str), os.urandom(6).hex()))
    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, 'O_NOFOLLOW', 0)
        | getattr(os, 'O_CLOEXEC', 0)
    )
    try:
        fd = os.open(temporary, flags, 0o600)
        try:
            os.fchmod(fd, 0o600)
            view = memoryview(data)
            while view:
                written = os.write(fd, view)
                view = view[written:]
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(temporary, path_str)
    except OSError:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise FeishuStorageError('无法写入%s' % label, path_str) from None
    try:
        dir_fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except OSError:
        pass


# -- SecretStore implementations --------------------------------------------------------------


class SecretStore:
    """Abstract write-only-to-UI App Secret store keyed by ``app_id``."""

    backend_name = 'custom'

    def get(self, app_id):
        raise NotImplementedError

    def set(self, app_id, secret):
        raise NotImplementedError

    def delete(self, app_id):
        raise NotImplementedError

    def has(self, app_id):
        if not app_id:
            return False
        return bool(self.get(app_id))


class MemorySecretStore(SecretStore):
    """In-memory secret store for tests (never touches disk or macOS Keychain)."""

    backend_name = 'memory'

    def __init__(self, initial=None):
        self._lock = threading.Lock()
        self._secrets = {}
        for k, v in (initial or {}).items():
            if isinstance(k, str) and k and isinstance(v, str) and v:
                register_secret(v)
                self._secrets[k] = v

    def get(self, app_id):
        if not app_id:
            return None
        with self._lock:
            val = self._secrets.get(app_id)
        if val:
            register_secret(val)
        return val

    def set(self, app_id, secret):
        if not app_id:
            raise FeishuConfigError('app_id', '保存 App Secret 前请先填写 App ID')
        validate_app_secret(secret)
        register_secret(secret)
        with self._lock:
            self._secrets[app_id] = secret
        return self.backend_name

    def delete(self, app_id):
        if not app_id:
            return
        with self._lock:
            self._secrets.pop(app_id, None)


class FileSecretStore(SecretStore):
    """0600 ``O_NOFOLLOW`` JSON file secret store at ``<DATA_DIR>/feishu-secret.json``."""

    backend_name = 'file'

    def __init__(self, data_dir=None, *, uid=None):
        self._data_dir = Path(data_dir) if data_dir is not None else None
        self._uid = uid
        self._lock = threading.Lock()

    @property
    def path(self):
        return secret_path(self._data_dir)

    def _load_map(self):
        raw = read_private_file(self.path, label='飞书密钥文件', uid=self._uid)
        if raw is None:
            return {}
        try:
            data = json.loads(raw.decode('utf-8'))
        except (UnicodeDecodeError, ValueError):
            raise FeishuStorageError('飞书密钥文件已损坏，无法读取', self.path) from None
        if not isinstance(data, dict):
            raise FeishuStorageError('飞书密钥文件格式无法识别', self.path)
        secrets_map = data.get('secrets') if isinstance(data.get('secrets'), dict) else data
        result = {}
        for k, v in secrets_map.items():
            if isinstance(k, str) and k and isinstance(v, str) and v:
                register_secret(v)
                result[k] = v
        return result

    def _save_map(self, secrets_map):
        if not secrets_map:
            target = self.path
            try:
                _check_write_target(str(target), '飞书密钥文件', uid=self._uid)
                target.unlink()
            except FileNotFoundError:
                pass
            except OSError:
                raise FeishuStorageError('无法清理飞书密钥文件', target) from None
            return
        encoded = (json.dumps({'version': 1, 'secrets': secrets_map}, ensure_ascii=False, indent=2) + '\n').encode('utf-8')
        write_private_file(self.path, encoded, label='飞书密钥文件', uid=self._uid)

    def get(self, app_id):
        if not app_id:
            return None
        with self._lock:
            val = self._load_map().get(app_id)
        if val:
            register_secret(val)
        return val

    def set(self, app_id, secret):
        if not app_id:
            raise FeishuConfigError('app_id', '保存 App Secret 前请先填写 App ID')
        validate_app_secret(secret)
        register_secret(secret)
        with self._lock:
            data = self._load_map()
            data[app_id] = secret
            self._save_map(data)
        return self.backend_name

    def delete(self, app_id):
        if not app_id:
            return
        with self._lock:
            if not self.path.exists() and not self.path.is_symlink():
                return
            data = self._load_map()
            if app_id in data:
                del data[app_id]
                self._save_map(data)


def _security_quote(value):
    """Double-quote a token for `/usr/bin/security -i` stdin without exposing secrets in argv."""
    text = str(value)
    if '\n' in text or '\r' in text or '\x00' in text:
        raise ValueError('Keychain 参数包含不允许的控制字符')
    return '"' + text.replace('\\', '\\\\').replace('"', '\\"') + '"'


class KeychainSecretStore(SecretStore):
    """macOS Keychain secret store with automatic fallback to :class:`FileSecretStore`.

    Writes via ``/usr/bin/security -i`` on stdin so secrets never appear in process ``argv``,
    and reads/deletes via ``find-generic-password`` / ``delete-generic-password`` with a short
    timeout. Never invokes ``security`` when ``app_id`` is empty or on non-Darwin platforms.
    """

    backend_name = 'keychain'

    def __init__(self, fallback=None, *, data_dir=None, service=KEYCHAIN_SERVICE,
                 timeout=KEYCHAIN_TIMEOUT, runner=None, platform_name=None,
                 security_bin='/usr/bin/security'):
        self.fallback = fallback if fallback is not None else FileSecretStore(data_dir)
        self.service = service
        self.timeout = float(timeout)
        self._runner = runner or subprocess.run
        self._platform = sys.platform if platform_name is None else platform_name
        self._security_bin = security_bin
        self._lock = threading.Lock()
        self.last_backend = None

    def _use_keychain(self):
        return self._platform == 'darwin'

    def _run_security(self, args, *, input_text=None):
        kwargs = {
            'capture_output': True,
            'text': True,
            'timeout': self.timeout,
        }
        if input_text is not None:
            kwargs['input'] = input_text
        return self._runner([self._security_bin] + list(args), **kwargs)

    def get(self, app_id):
        if not app_id:
            return None
        with self._lock:
            if self._use_keychain():
                try:
                    result = self._run_security([
                        'find-generic-password', '-s', self.service, '-a', app_id, '-w',
                    ])
                    if result.returncode == 0:
                        value = (result.stdout or '').rstrip('\r\n')
                        if value:
                            register_secret(value)
                            self.last_backend = 'keychain'
                            return value
                except (OSError, subprocess.SubprocessError):
                    pass
            value = self.fallback.get(app_id)
            if value:
                self.last_backend = self.fallback.backend_name
            return value

    def set(self, app_id, secret):
        if not app_id:
            raise FeishuConfigError('app_id', '保存 App Secret 前请先填写 App ID')
        validate_app_secret(secret)
        register_secret(secret)
        with self._lock:
            if self._use_keychain():
                try:
                    stdin_cmd = 'add-generic-password -U -s %s -a %s -w %s\n' % (
                        _security_quote(self.service),
                        _security_quote(app_id),
                        _security_quote(secret),
                    )
                    result = self._run_security(['-i'], input_text=stdin_cmd)
                    err_lines = [
                        ln.strip() for ln in (result.stderr or '').splitlines()
                        if ln.strip() and not ln.strip().startswith('security>')
                    ]
                    if result.returncode == 0 and not err_lines:
                        # Remove any stale fallback file copy so secret stays only in Keychain.
                        try:
                            self.fallback.delete(app_id)
                        except FeishuStorageError:
                            pass
                        self.last_backend = 'keychain'
                        return 'keychain'
                except (OSError, ValueError, subprocess.SubprocessError):
                    pass
            backend = self.fallback.set(app_id, secret)
            self.last_backend = backend
            return backend

    def delete(self, app_id):
        if not app_id:
            return
        with self._lock:
            if self._use_keychain():
                try:
                    self._run_security([
                        'delete-generic-password', '-s', self.service, '-a', app_id,
                    ])
                except (OSError, subprocess.SubprocessError):
                    pass
            self.fallback.delete(app_id)


def default_secret_store(data_dir=None):
    return KeychainSecretStore(fallback=FileSecretStore(data_dir))


# -- validation & defaults --------------------------------------------------------------------


def default_categories():
    return {name: True for name in CATEGORIES}


def default_feishu_settings():
    return {
        'enabled': False,
        'mode': 'shared',
        'domain': 'feishu',
        'open_base': '',
        'accounts_base': '',
        'token_api': 'internal',
        'app_id': '',
        'recipient': None,
        'allowed_operators': [],
        'categories': default_categories(),
        'endpoints': None,
        'projects': None,
    }


def validate_app_secret(value):
    if not isinstance(value, str) or not _SECRET.match(value):
        raise FeishuConfigError('app_secret', 'App Secret 为空或格式不对（应为 8–256 位可见 ASCII 字符）')
    register_secret(value)
    return value


def normalize_recipient(raw):
    """Validate and normalize a recipient mapping into ``{'type': ..., 'id': ...}`` or None."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise FeishuConfigError('recipient', '接收者配置必须是对象或 null')
    rec_type = raw.get('type')
    if rec_type is None and 'id_type' in raw:
        rec_type = raw.get('id_type')
    rec_id = raw.get('id')
    if not isinstance(rec_type, str) or not isinstance(rec_id, str):
        raise FeishuConfigError('recipient', '接收者必须包含 type 和 id 字符串')
    rec_type = rec_type.strip()
    rec_id = rec_id.strip()
    if not rec_type and not rec_id:
        return None
    Recipient(rec_type, rec_id).validate()
    return {'type': rec_type, 'id': rec_id}


def _normalize_allowed_operators(raw):
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise FeishuConfigError('allowed_operators', 'allowed_operators 必须是 open_id 字符串列表')
    out = []
    seen = set()
    for item in raw:
        if not isinstance(item, str):
            raise FeishuConfigError('allowed_operators', 'allowed_operators 中的每项都必须是字符串')
        value = item.strip()
        if not value:
            continue
        if not _OPEN_ID_RE.match(value):
            raise FeishuConfigError('allowed_operators', '允许操作的成员必须填写合法的 open_id（以 ou_ 开头）')
        if value not in seen:
            seen.add(value)
            out.append(value)
    return out


def _normalize_categories(raw, base_categories=None):
    merged = dict(default_categories())
    if isinstance(base_categories, dict):
        for k in CATEGORIES:
            if isinstance(base_categories.get(k), bool):
                merged[k] = base_categories[k]
    if raw is None:
        return merged
    if not isinstance(raw, dict):
        raise FeishuConfigError('categories', '通知分类配置必须是对象')
    unknown = sorted(set(raw.keys()) - set(CATEGORIES))
    if unknown:
        raise FeishuConfigError('categories', '包含不支持的通知分类：%s' % unknown[0])
    for key, value in raw.items():
        if not isinstance(value, bool):
            raise FeishuConfigError('categories', '通知分类 %s 必须是布尔值' % key)
        merged[key] = value
    return merged


def _normalize_endpoints(raw):
    if raw is None:
        return None
    if not isinstance(raw, list):
        raise FeishuConfigError('endpoints', 'endpoints 必须是 null（全部端）或端标识列表')
    out = []
    seen = set()
    valid = set(ENDPOINTS)
    for item in raw:
        if not isinstance(item, str) or item not in valid:
            raise FeishuConfigError('endpoints', '包含不支持的端标识：%r' % (item,))
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


def _normalize_projects(raw):
    if raw is None:
        return None
    if not isinstance(raw, list):
        raise FeishuConfigError('projects', 'projects 必须是 null（全部项目）或项目路径/名称列表')
    out = []
    seen = set()
    for item in raw:
        if not isinstance(item, str):
            raise FeishuConfigError('projects', '项目过滤列表中的每项必须是字符串')
        cleaned = item.strip()
        if not cleaned or len(cleaned) > 1024 or any(ord(ch) < 0x20 for ch in cleaned):
            raise FeishuConfigError('projects', '项目过滤项格式无效')
        if cleaned not in seen:
            seen.add(cleaned)
            out.append(cleaned)
    return out


def validate_feishu_settings(raw, *, base=None, has_secret=None):
    """Validate and normalize persisted settings (without ``app_secret``)."""
    if not isinstance(raw, dict):
        raise FeishuConfigError('settings', '飞书配置必须是 JSON 对象')
    unknown = sorted(set(raw.keys()) - PERSISTED_KEYS)
    if unknown:
        raise FeishuConfigError(unknown[0], '包含不支持的飞书配置项：%s' % unknown[0])

    merged = dict(default_feishu_settings() if base is None else base)
    for key, value in raw.items():
        if key == 'categories':
            continue
        merged[key] = value

    enabled = merged.get('enabled')
    if not isinstance(enabled, bool):
        raise FeishuConfigError('enabled', 'enabled 必须是布尔值')

    domain = merged.get('domain')
    if not isinstance(domain, str) or domain not in DOMAINS:
        raise FeishuConfigError('domain', '域名只能是 feishu（飞书）或 lark（Lark 海外版）')

    token_api = merged.get('token_api', 'internal')
    if not isinstance(token_api, str) or token_api not in TOKEN_APIS:
        raise FeishuConfigError('token_api', 'token_api 只能是 internal 或 oauth')

    open_base = merged.get('open_base', '')
    if open_base is None:
        open_base = ''
    if not isinstance(open_base, str):
        raise FeishuConfigError('open_base', 'open_base 必须是字符串')
    open_base = open_base.strip()
    if open_base:
        open_base = _check_base('open_base', open_base)

    accounts_base = merged.get('accounts_base', '')
    if accounts_base is None:
        accounts_base = ''
    if not isinstance(accounts_base, str):
        raise FeishuConfigError('accounts_base', 'accounts_base 必须是字符串')
    accounts_base = accounts_base.strip()
    if accounts_base:
        accounts_base = _check_base('accounts_base', accounts_base)

    app_id = merged.get('app_id', '')
    if app_id is None:
        app_id = ''
    if not isinstance(app_id, str):
        raise FeishuConfigError('app_id', 'app_id 必须是字符串')
    app_id = app_id.strip()
    if app_id and not _APP_ID.match(app_id):
        raise FeishuConfigError('app_id', 'App ID 格式不对（在开发者后台「凭证与基础信息」里复制）')

    if 'mode' in raw and raw['mode'] is not None:
        mode = raw['mode']
        if not isinstance(mode, str) or mode not in MODES:
            raise FeishuConfigError('mode', 'mode 只能是 shared（官方共享机器人）或 custom（企业自建机器人）')
    elif 'app_id' in raw and isinstance(raw.get('app_id'), str) and raw['app_id'].strip():
        if isinstance(base, dict) and base.get('mode') == 'shared' and raw['app_id'].strip() == (base.get('app_id') or ''):
            mode = 'shared'
        else:
            mode = 'custom'
    elif isinstance(base, dict) and base.get('mode') in MODES:
        mode = base['mode']
    elif app_id:
        mode = 'custom'
    else:
        mode = 'shared'

    recipient = normalize_recipient(merged.get('recipient'))
    allowed_operators = _normalize_allowed_operators(merged.get('allowed_operators'))
    base_cats = (base or {}).get('categories') if isinstance(base, dict) else None
    categories = _normalize_categories(raw.get('categories') if 'categories' in raw else merged.get('categories'),
                                       base_categories=base_cats)
    endpoints = _normalize_endpoints(merged.get('endpoints'))
    projects = _normalize_projects(merged.get('projects'))

    if enabled and mode == 'custom':
        if not app_id:
            raise FeishuConfigError('app_id', '启用自建飞书通知前请先填写有效的 App ID')
        if has_secret is False:
            raise FeishuConfigError('app_secret', '启用自建飞书通知前请先填写有效的 App Secret')

    return {
        'enabled': enabled,
        'mode': mode,
        'domain': domain,
        'open_base': open_base,
        'accounts_base': accounts_base,
        'token_api': token_api,
        'app_id': app_id,
        'recipient': recipient,
        'allowed_operators': allowed_operators,
        'categories': categories,
        'endpoints': endpoints,
        'projects': projects,
    }


def public_feishu_settings(settings, *, app_secret_set):
    """Sanitized settings dictionary for HTTP responses (never contains ``app_secret``)."""
    rec = settings.get('recipient')
    mode = settings.get('mode') if settings.get('mode') in MODES else ('custom' if settings.get('app_id') else 'shared')
    return {
        'enabled': bool(settings.get('enabled')),
        'mode': mode,
        'domain': settings.get('domain') or 'feishu',
        'open_base': settings.get('open_base') or '',
        'accounts_base': settings.get('accounts_base') or '',
        'token_api': settings.get('token_api') or 'internal',
        'app_id': settings.get('app_id') or '',
        'app_secret_set': bool(app_secret_set),
        'recipient': ({'type': rec['type'], 'id': rec['id']} if isinstance(rec, dict) else None),
        'allowed_operators': list(settings.get('allowed_operators') or []),
        'categories': dict(settings.get('categories') or default_categories()),
        'endpoints': list(settings['endpoints']) if isinstance(settings.get('endpoints'), list) else None,
        'projects': list(settings['projects']) if isinstance(settings.get('projects'), list) else None,
        'available_endpoints': list(ENDPOINTS),
    }


def load_feishu_settings(data_dir=None, *, uid=None):
    """Load and validate ``<DATA_DIR>/feishu-settings.json`` (returns disabled defaults if absent)."""
    target = settings_path(data_dir)
    raw = read_private_file(target, label='飞书配置文件', uid=uid)
    if raw is None:
        return default_feishu_settings()
    try:
        data = json.loads(raw.decode('utf-8'))
    except (UnicodeDecodeError, ValueError):
        raise FeishuStorageError('飞书配置文件已损坏，无法读取', target) from None
    if not isinstance(data, dict):
        raise FeishuStorageError('飞书配置文件格式无法识别', target)
    known = {k: v for k, v in data.items() if k in PERSISTED_KEYS}
    return validate_feishu_settings(known)


def save_feishu_settings(settings, data_dir=None, *, has_secret=None, uid=None):
    """Validate and atomically write ``<DATA_DIR>/feishu-settings.json`` with strict 0600 mode."""
    normalized = validate_feishu_settings(settings, has_secret=has_secret)
    target = settings_path(data_dir)
    encoded = (json.dumps(normalized, ensure_ascii=False, indent=2) + '\n').encode('utf-8')
    write_private_file(target, encoded, label='飞书配置文件', uid=uid)
    return normalized


def build_feishu_config(settings, app_secret, *, need_recipient=True):
    """Construct a validated :class:`FeishuConfig` from persisted settings + resolved App Secret."""
    rec = settings.get('recipient')
    recipient = Recipient(rec['type'], rec['id']) if isinstance(rec, dict) else None
    cfg = FeishuConfig(
        app_id=settings.get('app_id') or '',
        app_secret=Secret(app_secret or ''),
        recipient=recipient,
        domain=settings.get('domain') or 'feishu',
        open_base=settings.get('open_base') or '',
        accounts_base=settings.get('accounts_base') or '',
        token_api=settings.get('token_api') or 'internal',
    )
    return cfg.validate(need_recipient=need_recipient)


# -- authorization & filtering ----------------------------------------------------------------


def is_operator_allowed(settings, operator_open_id):
    """Whether ``operator_open_id`` may click approval/question buttons on cards.

    Rules:
    - When ``allowed_operators`` is non-empty, only listed ``open_id`` values are allowed.
    - When ``allowed_operators`` is empty and ``recipient.type == 'open_id'``, that recipient's
      ``open_id`` is allowed automatically.
    - When ``recipient.type == 'chat_id'`` (or any non-``open_id`` target) and
      ``allowed_operators`` is empty, refuse all clicks and guide the owner to configure
      ``allowed_operators`` in settings so other group members cannot approve or answer.
    """
    operator = str(operator_open_id or '').strip()
    if not operator or not _ID.match(operator):
        return False, '无法识别操作者身份，已拒绝操作'
    allowed = settings.get('allowed_operators') or []
    if allowed:
        if operator in allowed:
            return True, ''
        return False, '无权操作此卡片（你的 open_id 不在允许名单中）'
    recipient = settings.get('recipient')
    if isinstance(recipient, dict) and recipient.get('type') == 'open_id':
        if operator == recipient.get('id'):
            return True, ''
        return False, '无权操作此卡片（仅限通知接收者本人操作）'
    if isinstance(recipient, dict) and recipient.get('type') == 'chat_id':
        return False, '群聊卡片需先在塔台设置页配置允许操作的成员 open_id'
    return False, '请先在塔台设置页绑定你的 open_id 或配置允许操作的成员'


def _norm_path(value):
    expanded = os.path.expanduser(value)
    norm = os.path.normpath(os.path.abspath(expanded))
    try:
        real = os.path.realpath(expanded)
    except OSError:
        real = norm
    return norm, real


def project_matches(projects_filter, *, project_name=None, cwd=None):
    """True when ``projects_filter`` is None (all projects) or matches ``project_name`` / ``cwd``."""
    if projects_filter is None:
        return True
    if not projects_filter:
        return False
    pname = str(project_name or '').strip()
    cwd_str = str(cwd or '').strip()
    cwd_base = Path(cwd_str).name if cwd_str else ''
    cwd_norm, cwd_real = _norm_path(cwd_str) if cwd_str else ('', '')
    for entry in projects_filter:
        if not isinstance(entry, str):
            continue
        item = entry.strip()
        if not item:
            continue
        if pname and item == pname:
            return True
        if cwd_base and item == cwd_base:
            return True
        if cwd_str and (item.startswith('/') or item.startswith('~')):
            target_norm, target_real = _norm_path(item)
            if (cwd_norm == target_norm or cwd_real == target_real
                    or cwd_norm.startswith(target_norm + os.sep)
                    or cwd_real.startswith(target_real + os.sep)):
                return True
    return False


def should_notify(settings, *, category, endpoint=None, project_name=None, cwd=None):
    """Evaluate category, endpoint and project filters against ``settings``."""
    if not settings.get('enabled'):
        return False
    categories = settings.get('categories') or default_categories()
    if category not in categories or not categories.get(category, False):
        return False
    endpoints = settings.get('endpoints')
    if endpoints is not None:
        if not endpoint or endpoint not in endpoints:
            return False
    if not project_matches(settings.get('projects'), project_name=project_name, cwd=cwd):
        return False
    return True


def scrub_settings_error(exc):
    return scrub(str(exc), 240)
