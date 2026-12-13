"""Signed OTA runtime hot-updater with shell-expiry detection and idle-guarded switching.

Single stable channel (`https://jofun.net/tower/releases/latest.json` by default).
Security & reliability invariants:
- Fail-closed Ed25519 signature verification against a pinned public key (or `TOWER_UPDATE_PUBLIC_KEY`).
- Strict HTTPS-only feed and archive URLs (loopback HTTP allowed only with `TOWER_UPDATE_ALLOW_LOCAL_HTTP=1`).
- Streaming download with 50 MiB cap, SHA-256 + byte-size verification, and safe tar extraction
  (regular files and directories only; symlinks, hardlinks, absolute paths, and `..` are rejected).
- Never hot-applies a runtime whose `min_shell_version` or `min_python_version` exceeds the host;
  surfaces `shell_upgrade_required` with an installer download link instead.
- Never disrupts in-flight work: automatic switching waits until `build_service_activity(board)['idle']`
  is True and no multi-agent team runs or worktree deployments are active.
- Atomically flips `runtime-location.json` with a standard `-app-install` backup report and emits
  `runtime/pending-ota-switch.json` so the macOS menu bar `ServiceSupervisor` cleanly relaunches
  with automatic crash-loop rollback armed.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
from pathlib import Path
import re
import shutil
import sys
import tarfile
import tempfile
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlsplit
from urllib.request import Request, urlopen

from tatai import paths, storage
from tatai.core import ed25519_sig
from tatai.install import app_installer, guards as install_guards

_LOG = logging.getLogger(__name__)

# Replaced by `scripts/publish_runtime_update.py --init-key --write-pinned-key` on release setup.
PINNED_UPDATE_PUBLIC_KEY_HEX = '77604d05fb42b4bdd5389dc1fb1a8f87ca8d8bbeb83c58316486bf3b3f36d054'

DEFAULT_UPDATE_FEED_URL = 'https://jofun.net/tower/releases/latest.json'
UPDATE_PREFS_KV_KEY = 'runtime_update_prefs'
DEFAULT_CHECK_INTERVAL_SECS = 600.0
INITIAL_CHECK_DELAY_SECS = 15.0
IDLE_RETRY_INTERVAL_SECS = 30.0
MAX_MANIFEST_BYTES = 256 * 1024
MAX_ARCHIVE_BYTES = 50 * 1024 * 1024
DOWNLOAD_TIMEOUT_SECS = 30.0
PENDING_SWITCH_FILENAME = 'pending-ota-switch.json'

_SHA256_RE = re.compile(r'^[0-9a-f]{64}$')
_SAFE_ARCHIVE_NAME_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,120}\.tar\.gz$')


class RuntimeUpdateError(RuntimeError):
    """Raised when an OTA manifest, signature, archive, or activation check fails."""


def _allow_local_http() -> bool:
    return os.environ.get('TOWER_UPDATE_ALLOW_LOCAL_HTTP') == '1'


def validate_release_url(url: str, *, base_url: str | None = None) -> str:
    """Resolve and validate an update manifest or archive URL (HTTPS only in production)."""
    raw = str(url or '').strip()
    if not raw:
        raise RuntimeUpdateError('更新地址为空')
    resolved = urljoin(base_url, raw) if base_url else raw
    parsed = urlsplit(resolved)
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or '').lower()
    if scheme == 'https' and parsed.netloc:
        return resolved
    if scheme == 'http' and _allow_local_http() and host in {'127.0.0.1', 'localhost', '::1'}:
        return resolved
    raise RuntimeUpdateError('更新地址必须为合法的 HTTPS URL')


def configured_feed_url() -> str:
    env_url = (os.environ.get('TOWER_UPDATE_FEED_URL') or '').strip()
    return env_url or DEFAULT_UPDATE_FEED_URL


def configured_public_key() -> bytes | None:
    env_key = (os.environ.get('TOWER_UPDATE_PUBLIC_KEY') or '').strip()
    raw = env_key or PINNED_UPDATE_PUBLIC_KEY_HEX
    return ed25519_sig.parse_public_key_hex(raw)


def read_update_prefs(data_dir: Path | None = None) -> dict:
    """Read persisted OTA update preferences (defaults to `auto_update_enabled=True`)."""
    base = Path(data_dir) if data_dir is not None else paths.DATA_DIR
    raw = storage.get_kv(base, UPDATE_PREFS_KV_KEY)
    enabled = True
    if isinstance(raw, dict) and isinstance(raw.get('auto_update_enabled'), bool):
        enabled = raw['auto_update_enabled']
    return {'auto_update_enabled': enabled}


def save_update_prefs(auto_update_enabled: bool, data_dir: Path | None = None) -> dict:
    if not isinstance(auto_update_enabled, bool):
        raise ValueError('auto_update_enabled 必须为布尔值')
    base = Path(data_dir) if data_dir is not None else paths.DATA_DIR
    payload = {'auto_update_enabled': auto_update_enabled, 'updated_at': time.time()}
    storage.set_kv(base, UPDATE_PREFS_KV_KEY, payload)
    return {'auto_update_enabled': auto_update_enabled}


def _parse_version(raw: str | None) -> tuple[int, ...]:
    return app_installer.parse_semver_tuple(raw)


def _current_python_version() -> str:
    v = sys.version_info
    return f'{v.major}.{v.minor}.{v.micro}'


def _current_shell_version() -> str:
    return (os.environ.get('TOWER_APP_SHELL_VERSION') or '').strip()


def _is_bundled_app_mode(data_dir: Path) -> bool:
    env_mode = (os.environ.get('TOWER_APP_MODE') or '').strip().lower()
    if env_mode == 'bundled':
        return True
    if env_mode == 'development':
        return False
    owner_path = Path(data_dir) / 'service-owner.json'
    if owner_path.is_symlink() or not owner_path.is_file():
        return False
    try:
        owner = json.loads(owner_path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return False
    return isinstance(owner, dict) and owner.get('owner') == 'app'


def _read_current_runtime_info(data_dir: Path, runtime_info: dict | None = None) -> dict:
    locator_path = Path(data_dir) / 'runtime-location.json'
    locator = {}
    if not locator_path.is_symlink() and locator_path.is_file():
        try:
            raw = json.loads(locator_path.read_text(encoding='utf-8'))
            if isinstance(raw, dict):
                locator = raw
        except (OSError, ValueError):
            locator = {}
    rt = dict(runtime_info or {})
    root = str(rt.get('root') or locator.get('root') or '')
    content_hash = str(locator.get('content_hash') or '').strip().lower()
    if not _SHA256_RE.fullmatch(content_hash) and root:
        cand = Path(root).name.strip().lower()
        if _SHA256_RE.fullmatch(cand):
            content_hash = cand
    version = '0.0.0'
    for candidate in (
        locator.get('version'),
        locator.get('installed_by'),
        rt.get('version'),
        _current_shell_version(),
    ):
        cand_str = str(candidate or '').strip()
        if cand_str and _parse_version(cand_str) != (0, 0, 0):
            version = cand_str
            break
    try:
        ota_build = int(locator.get('ota_build') or 0)
    except (TypeError, ValueError):
        ota_build = 0
    return {
        'root': root,
        'version': version,
        'content_hash': content_hash,
        'ota_build': ota_build,
        'source': str(locator.get('source') or 'bundle'),
        'shell_version': _current_shell_version(),
        'python_version': _current_python_version(),
    }


def _pending_switch_path(data_dir: Path) -> Path:
    return Path(data_dir) / 'runtime' / PENDING_SWITCH_FILENAME


def clear_pending_switch_if_active(data_dir: Path | None = None, *, current_root: str | None = None) -> bool:
    """Remove `pending-ota-switch.json` once the newly booted process is running that release."""
    base = Path(data_dir) if data_dir is not None else paths.DATA_DIR
    marker = _pending_switch_path(base)
    if marker.is_symlink() or not marker.is_file():
        return False
    try:
        data = json.loads(marker.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        marker.unlink(missing_ok=True)
        return True
    target_root = str((data or {}).get('release_root') or '')
    if current_root and target_root:
        try:
            if Path(current_root).resolve() == Path(target_root).resolve():
                marker.unlink(missing_ok=True)
                return True
        except OSError:
            pass
    return False


def read_pending_runtime_switch(data_dir: Path | None = None, *, current_root: str | None = None) -> dict | None:
    """Return a validated pending OTA switch descriptor if a newer release awaits supervisor restart."""
    base = Path(data_dir) if data_dir is not None else paths.DATA_DIR
    marker = _pending_switch_path(base)
    if marker.is_symlink() or not marker.is_file():
        return None
    try:
        payload = json.loads(marker.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    target_str = payload.get('release_root')
    py_str = payload.get('python')
    if not isinstance(target_str, str) or not isinstance(py_str, str):
        return None
    releases_root = (base / 'runtime' / 'releases').resolve()
    try:
        target_resolved = Path(target_str).resolve()
    except OSError:
        return None
    if releases_root not in target_resolved.parents or not (target_resolved / 'scripts' / 'server.py').is_file():
        return None
    # A bundle install or rollback may have superseded this pending switch.
    try:
        locator = json.loads((base / 'runtime-location.json').read_text(encoding='utf-8'))
        if not isinstance(locator, dict) or locator.get('root') != str(target_resolved) or locator.get('python') != py_str:
            return None
        app_installer.validate_ota_identity(target_resolved)
    except (OSError, ValueError, app_installer.AppInstallError):
        return None
    if current_root:
        try:
            if Path(current_root).resolve() == target_resolved:
                marker.unlink(missing_ok=True)
                return None
        except OSError:
            pass
    return {
        'runtime_root': str(target_resolved),
        'python': py_str,
        'version': str(payload.get('version') or ''),
        'content_hash': str(payload.get('content_hash') or ''),
        'report_dir': str(payload.get('report_dir') or '') or None,
    }


def validate_signed_manifest(manifest: dict, public_key: bytes, *, feed_url: str) -> dict:
    """Validate structure, types, URLs, and Ed25519 signature of a downloaded `latest.json`."""
    if not isinstance(manifest, dict):
        raise RuntimeUpdateError('更新清单格式无效')
    if not ed25519_sig.verify_manifest(public_key, manifest):
        raise RuntimeUpdateError('更新清单数字签名校验失败，已拒绝安装')
    version = str(manifest.get('version') or '').strip()
    if not version or len(version) > 64:
        raise RuntimeUpdateError('更新清单缺少有效版本号')
    try:
        build = int(manifest.get('build') or 0)
    except (TypeError, ValueError) as exc:
        raise RuntimeUpdateError('更新清单 build 序号无效') from exc
    content_hash = str(manifest.get('content_hash') or '').strip().lower()
    if not _SHA256_RE.fullmatch(content_hash):
        raise RuntimeUpdateError('更新清单 content_hash 格式无效')
    archive_sha256 = str(manifest.get('archive_sha256') or '').strip().lower()
    if not _SHA256_RE.fullmatch(archive_sha256):
        raise RuntimeUpdateError('更新清单 archive_sha256 格式无效')
    try:
        archive_size = int(manifest.get('archive_size') or 0)
    except (TypeError, ValueError) as exc:
        raise RuntimeUpdateError('更新清单 archive_size 无效') from exc
    if archive_size <= 0 or archive_size > MAX_ARCHIVE_BYTES:
        raise RuntimeUpdateError('更新包体积超出安全上限')
    archive_ref = manifest.get('archive_url') or manifest.get('archive_name')
    if manifest.get('archive_name') and not _SAFE_ARCHIVE_NAME_RE.fullmatch(str(manifest['archive_name']).strip()):
        raise RuntimeUpdateError('更新包文件名非法')
    archive_url = validate_release_url(str(archive_ref or ''), base_url=feed_url)
    dmg_url = ''
    if manifest.get('dmg_url'):
        dmg_url = validate_release_url(str(manifest['dmg_url']), base_url=feed_url)
    return {
        'schema': int(manifest.get('schema') or 1),
        'channel': str(manifest.get('channel') or 'stable').strip() or 'stable',
        'version': version,
        'build': build,
        'content_hash': content_hash,
        'archive_url': archive_url,
        'archive_sha256': archive_sha256,
        'archive_size': archive_size,
        'min_shell_version': str(manifest.get('min_shell_version') or '').strip(),
        'min_python_version': str(manifest.get('min_python_version') or '').strip(),
        'dmg_url': dmg_url,
        'notes': str(manifest.get('notes') or '').strip()[:2000],
        'published_at': str(manifest.get('published_at') or '').strip(),
    }


def _safe_extract_tar_gz(archive_path: Path, dest_dir: Path) -> None:
    """Safely extract regular files and directories from a `.tar.gz` archive (no links or traversal)."""
    dest_resolved = dest_dir.resolve()
    with tarfile.open(archive_path, mode='r:gz') as tf:
        for member in tf.getmembers():
            if not member.name or member.name.startswith('/') or member.name.startswith('\\'):
                raise RuntimeUpdateError('更新包内含非法绝对路径: ' + str(member.name))
            rel = Path(member.name)
            if any(part in {'..', ''} for part in rel.parts if part != '.'):
                raise RuntimeUpdateError('更新包内含非法路径穿越: ' + str(member.name))
            if member.issym() or member.islnk() or member.isdev() or member.isfifo():
                raise RuntimeUpdateError('更新包禁止包含软链接或特殊设备文件: ' + str(member.name))
            target = (dest_resolved / rel).resolve()
            if target != dest_resolved and dest_resolved not in target.parents:
                raise RuntimeUpdateError('更新包解压路径越界: ' + str(member.name))
            if member.isdir():
                target.mkdir(mode=0o700, parents=True, exist_ok=True)
            elif member.isreg():
                target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                extracted = tf.extractfile(member)
                if extracted is None:
                    raise RuntimeUpdateError('无法读取更新包文件内容: ' + str(member.name))
                with extracted, target.open('wb') as out:
                    shutil.copyfileobj(extracted, out, length=65536)
                os.chmod(target, 0o700 if (member.mode & 0o111) else 0o600)
            else:
                raise RuntimeUpdateError('更新包包含不支持的条目类型: ' + str(member.name))


def _http_fetch_bytes(url: str, *, max_bytes: int, timeout: float = DOWNLOAD_TIMEOUT_SECS) -> bytes:
    req = Request(url, headers={'User-Agent': 'TowerRuntimeUpdater/1.0', 'Cache-Control': 'no-cache'})
    try:
        with urlopen(req, timeout=timeout) as resp:
            if getattr(resp, 'status', 200) != 200:
                raise RuntimeUpdateError(f'更新源返回异常状态码 HTTP {resp.status}')
            chunks = []
            total = 0
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise RuntimeUpdateError('下载内容超过安全体积限制')
                chunks.append(chunk)
            return b''.join(chunks)
    except (HTTPError, URLError, OSError, TimeoutError) as exc:
        raise RuntimeUpdateError(f'拉取更新失败：{exc}') from exc


def _http_download_verified(url: str, dest: Path, *, expected_sha256: str, expected_size: int,
                            timeout: float = DOWNLOAD_TIMEOUT_SECS) -> None:
    req = Request(url, headers={'User-Agent': 'TowerRuntimeUpdater/1.0', 'Cache-Control': 'no-cache'})
    digest = hashlib.sha256()
    total = 0
    tmp = dest.with_name('.' + dest.name + '.part')
    try:
        with urlopen(req, timeout=timeout) as resp, tmp.open('wb') as out:
            if getattr(resp, 'status', 200) != 200:
                raise RuntimeUpdateError(f'下载更新包失败 HTTP {resp.status}')
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_ARCHIVE_BYTES or total > expected_size:
                    raise RuntimeUpdateError('更新包体积超过清单声明大小')
                digest.update(chunk)
                out.write(chunk)
        if total != expected_size:
            raise RuntimeUpdateError(f'更新包大小不匹配（期望 {expected_size}，实际 {total}）')
        if digest.hexdigest() != expected_sha256:
            raise RuntimeUpdateError('更新包 SHA-256 校验失败')
        os.replace(tmp, dest)
    except RuntimeUpdateError:
        tmp.unlink(missing_ok=True)
        raise
    except (HTTPError, URLError, OSError, TimeoutError) as exc:
        tmp.unlink(missing_ok=True)
        raise RuntimeUpdateError(f'下载更新包失败：{exc}') from exc


class RuntimeUpdater:
    """In-process coordinator for background runtime OTA checks, staging, and idle switching."""

    def __init__(self, board=None, *, data_dir: Path | None = None, runtime_info: dict | None = None,
                 feed_url: str | None = None, public_key: bytes | None = None,
                 check_interval: float = DEFAULT_CHECK_INTERVAL_SECS,
                 idle_retry_interval: float = IDLE_RETRY_INTERVAL_SECS):
        self.board = board
        self.data_dir = Path(data_dir) if data_dir is not None else paths.DATA_DIR
        self._runtime_info = dict(runtime_info or {})
        self._feed_url_override = feed_url
        self._public_key_override = public_key
        self._check_interval = max(1.0, float(check_interval))
        self._idle_retry_interval = max(1.0, float(idle_retry_interval))
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._wakeup = threading.Event()
        self._thread: threading.Thread | None = None

        self._state = 'idle'
        self._checked_at: float | None = None
        self._latest: dict | None = None
        self._staged_dir: Path | None = None
        self._staged_manifest: dict | None = None
        self._busy_reason: str | None = None
        self._error: str | None = None
        self._last_applied: dict | None = None

    def _effective_feed_url(self) -> str:
        return self._feed_url_override or configured_feed_url()

    def _effective_public_key(self) -> bytes | None:
        return self._public_key_override if self._public_key_override is not None else configured_public_key()

    def _current_info(self) -> dict:
        rt = self._runtime_info
        if not rt:
            try:
                import tatai.web.routes as web_routes
                rt = dict(getattr(web_routes, 'RUNTIME', None) or {})
            except Exception:
                rt = {}
        return _read_current_runtime_info(self.data_dir, rt)

    def _is_host_idle(self) -> tuple[bool, str | None]:
        active_teams = install_guards.list_active_team_runs(self.data_dir)
        if active_teams:
            return False, f'当前有 {len(active_teams)} 个运行中的多 Agent 协同会话，等待完成后自动升级'
        if self.board is not None:
            try:
                from tatai.web.summary import build_service_activity
                activity = build_service_activity(self.board)
                if not activity.get('idle', True):
                    busy = int(activity.get('active_count') or 1)
                    return False, f'当前有 {busy} 个进行中的会话任务，等待空闲后自动升级'
            except Exception:
                pass
            try:
                from tatai.core import worktree_integrator
                rows = worktree_integrator._store(self.board).list_repo_integrators()
                if any(row.get('active_batch_id') for row in rows):
                    return False, '当前有进行中的主仓集成部署任务，等待结束后自动升级'
            except Exception:
                pass
        return True, None

    def status(self) -> dict:
        prefs = read_update_prefs(self.data_dir)
        cur = self._current_info()
        bundled = _is_bundled_app_mode(self.data_dir)
        pub_configured = self._effective_public_key() is not None
        with self._lock:
            latest = dict(self._latest) if isinstance(self._latest, dict) else None
            state = self._state
            checked_at = self._checked_at
            busy_reason = self._busy_reason
            error = self._error
            has_staged = bool(self._staged_dir and self._staged_manifest)
        return {
            'ok': True,
            'channel': 'stable',
            'state': state,
            'auto_update_enabled': prefs['auto_update_enabled'],
            'supported': bundled,
            'public_key_configured': pub_configured,
            'feed_url': self._effective_feed_url(),
            'current_version': cur['version'],
            'current_build': cur['ota_build'],
            'current_hash': cur['content_hash'],
            'current_source': cur['source'],
            'shell_version': cur['shell_version'],
            'python_version': cur['python_version'],
            'latest_version': (latest or {}).get('version'),
            'latest_build': (latest or {}).get('build'),
            'latest_hash': (latest or {}).get('content_hash'),
            'latest_notes': (latest or {}).get('notes') or '',
            'min_shell_version': (latest or {}).get('min_shell_version') or '',
            'shell_upgrade_required': state == 'shell_upgrade_required',
            'dmg_url': (latest or {}).get('dmg_url') or '',
            'ready_to_apply': has_staged and state in {'ready_to_apply', 'waiting_idle'},
            'busy_reason': busy_reason,
            'error': error,
            'checked_at': checked_at,
        }

    def summary_block(self) -> dict:
        """Compact update status included in `GET /api/summary` for the macOS menu bar."""
        st = self.status()
        return {
            'state': st['state'],
            'auto_update_enabled': st['auto_update_enabled'],
            'current_version': st['current_version'],
            'latest_version': st['latest_version'],
            'shell_upgrade_required': st['shell_upgrade_required'],
            'ready_to_apply': st['ready_to_apply'],
            'dmg_url': st['dmg_url'],
            'busy_reason': st['busy_reason'],
        }

    def set_auto_update_enabled(self, enabled: bool) -> dict:
        save_update_prefs(bool(enabled), self.data_dir)
        if enabled:
            self._wakeup.set()
            with self._lock:
                if self._state == 'ready_to_apply' and self._staged_manifest:
                    self._state = 'waiting_idle'
        else:
            with self._lock:
                if self._state == 'waiting_idle' and self._staged_manifest:
                    self._state = 'ready_to_apply'
                    self._busy_reason = None
        return self.status()

    def _is_newer_release(self, manifest: dict, current: dict) -> bool:
        if manifest['content_hash'] and current['content_hash'] and manifest['content_hash'] == current['content_hash']:
            return False
        latest_ver = _parse_version(manifest['version'])
        cur_ver = _parse_version(current['version'])
        if latest_ver > cur_ver:
            return True
        if latest_ver < cur_ver:
            return False
        if manifest['build'] > 0 and current['ota_build'] > 0:
            return manifest['build'] > current['ota_build']
        return manifest['content_hash'] != current['content_hash']

    def _needs_shell_upgrade(self, manifest: dict, current: dict) -> bool:
        min_shell = manifest.get('min_shell_version') or ''
        if min_shell and current['shell_version']:
            if _parse_version(current['shell_version']) < _parse_version(min_shell):
                return True
        min_py = manifest.get('min_python_version') or ''
        if min_py and current['python_version']:
            if _parse_version(current['python_version']) < _parse_version(min_py):
                return True
        return False

    def _stage_verified_archive(self, manifest: dict) -> Path:
        staging_base = self.data_dir / 'runtime' / 'ota-staging'
        staging_base.mkdir(mode=0o700, parents=True, exist_ok=True)
        target_dir = staging_base / manifest['content_hash']
        if (target_dir / 'payload' / 'manifest.json').is_file():
            return target_dir
        archive_path = staging_base / f"{manifest['content_hash'][:16]}.tar.gz"
        _http_download_verified(
            manifest['archive_url'],
            archive_path,
            expected_sha256=manifest['archive_sha256'],
            expected_size=manifest['archive_size'],
        )
        tmp_extract = Path(tempfile.mkdtemp(prefix='.ota-extract-', dir=str(staging_base)))
        try:
            _safe_extract_tar_gz(archive_path, tmp_extract)
            payload_manifest = tmp_extract / 'payload' / 'manifest.json'
            if not payload_manifest.is_file():
                raise RuntimeUpdateError('更新包缺少 payload/manifest.json')
            parsed = json.loads(payload_manifest.read_text(encoding='utf-8'))
            if (parsed.get('content_hash') or parsed.get('manifest_hash')) != manifest['content_hash']:
                raise RuntimeUpdateError('更新包内部哈希与签名清单不一致')
            if target_dir.exists():
                shutil.rmtree(target_dir, ignore_errors=True)
            os.replace(tmp_extract, target_dir)
        finally:
            archive_path.unlink(missing_ok=True)
            if tmp_extract.exists():
                shutil.rmtree(tmp_extract, ignore_errors=True)
        return target_dir

    def check_now(self, *, auto_apply_if_idle: bool = True) -> dict:
        """Fetch and verify `latest.json`, stage any compatible update, and optionally apply if idle."""
        pub = self._effective_public_key()
        now = time.time()
        if pub is None:
            with self._lock:
                self._checked_at = now
                self._state = 'unconfigured'
                self._error = '尚未配置更新签名公钥，已安全禁用远程热更新'
            return self.status()

        feed = validate_release_url(self._effective_feed_url())
        with self._lock:
            self._state = 'checking'
            self._error = None
        try:
            raw_bytes = _http_fetch_bytes(feed, max_bytes=MAX_MANIFEST_BYTES)
            try:
                raw_manifest = json.loads(raw_bytes.decode('utf-8'))
            except (UnicodeDecodeError, ValueError) as exc:
                raise RuntimeUpdateError('更新清单 JSON 解析失败') from exc
            manifest = validate_signed_manifest(raw_manifest, pub, feed_url=feed)
            current = self._current_info()
            with self._lock:
                self._checked_at = time.time()
                self._latest = manifest
            if not self._is_newer_release(manifest, current):
                with self._lock:
                    self._state = 'up_to_date'
                    self._busy_reason = None
                    self._error = None
                return self.status()
            if self._needs_shell_upgrade(manifest, current):
                with self._lock:
                    self._state = 'shell_upgrade_required'
                    self._staged_dir = None
                    self._staged_manifest = None
                    self._busy_reason = None
                    self._error = None
                return self.status()

            with self._lock:
                self._state = 'downloading'
            staged_dir = self._stage_verified_archive(manifest)
            try:
                app_installer.validate_ota_identity(staged_dir / 'payload')
            except app_installer.AppInstallError as exc:
                raise RuntimeUpdateError(str(exc)) from exc
            auto_enabled = read_update_prefs(self.data_dir)['auto_update_enabled']
            with self._lock:
                self._staged_dir = staged_dir
                self._staged_manifest = manifest
                self._state = 'waiting_idle' if auto_enabled else 'ready_to_apply'
                self._error = None
            if auto_apply_if_idle and auto_enabled:
                self.try_apply_staged(force=False)
            return self.status()
        except RuntimeUpdateError as exc:
            with self._lock:
                self._checked_at = time.time()
                self._state = 'error'
                self._error = str(exc)[:240]
            _LOG.warning('Runtime update check failed: %s', exc)
            return self.status()

    def try_apply_staged(self, *, force: bool = False) -> dict:
        """Activate the staged OTA runtime when host is idle (or immediately when `force=True`)."""
        with self._lock:
            staged_dir = self._staged_dir
            manifest = dict(self._staged_manifest) if isinstance(self._staged_manifest, dict) else None
        if not staged_dir or not manifest or not staged_dir.is_dir():
            raise RuntimeUpdateError('当前没有已就绪的待安装更新包')
        if not _is_bundled_app_mode(self.data_dir):
            raise RuntimeUpdateError('当前为源码开发模式，仅桌面打包应用支持自动热切换')
        if not force:
            idle, reason = self._is_host_idle()
            if not idle:
                with self._lock:
                    self._state = 'waiting_idle'
                    self._busy_reason = reason
                return self.status()

        result = app_installer.stage_and_activate_ota_runtime(
            staged_dir,
            self.data_dir,
            expected_content_hash=manifest['content_hash'],
            release_version=manifest['version'],
            ota_build=manifest['build'],
            published_at=manifest.get('published_at') or '',
            block_if_active_teams=not force,
        )
        shutil.rmtree(staged_dir, ignore_errors=True)
        with self._lock:
            self._staged_dir = None
            self._staged_manifest = None
            self._busy_reason = None
            self._error = None
            self._last_applied = result
            self._state = 'restarting'
        if self.board is not None and hasattr(self.board, 'bump_event_seq'):
            try:
                self.board.bump_event_seq()
            except Exception:
                pass
        return self.status()

    def start_background_loop(self) -> bool:
        """Start the daemon polling thread (skipped during isolated tests or dev checkouts)."""
        if os.environ.get('TATAI_TEST_GUARD_LOG'):
            return False
        if not _is_bundled_app_mode(self.data_dir):
            return False
        if self._effective_public_key() is None:
            return False
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return False
            self._stop.clear()
            self._thread = threading.Thread(
                target=self._loop, daemon=True, name='tower-runtime-updater',
            )
            self._thread.start()
            return True

    def stop_background_loop(self) -> None:
        self._stop.set()
        self._wakeup.set()

    def _loop(self) -> None:
        if self._stop.wait(INITIAL_CHECK_DELAY_SECS):
            return
        last_check = 0.0
        while not self._stop.is_set():
            self._wakeup.clear()
            now = time.monotonic()
            with self._lock:
                has_waiting = (self._state == 'waiting_idle' and self._staged_manifest is not None)
            if has_waiting and read_update_prefs(self.data_dir)['auto_update_enabled']:
                try:
                    self.try_apply_staged(force=False)
                except Exception as exc:
                    _LOG.warning('OTA idle-apply attempt failed: %s', exc)
                if self._state == 'restarting':
                    return
            if (now - last_check) >= self._check_interval:
                last_check = now
                try:
                    self.check_now(auto_apply_if_idle=True)
                except Exception as exc:
                    _LOG.warning('Background OTA check error: %s', exc)
                if self._state == 'restarting':
                    return
            wait_secs = self._idle_retry_interval if self._state == 'waiting_idle' else self._check_interval
            self._wakeup.wait(timeout=wait_secs)
            if self._stop.is_set():
                return


def board_runtime_updater(board) -> RuntimeUpdater:
    """Return or lazily attach a `RuntimeUpdater` instance to `board`."""
    existing = getattr(board, 'runtime_updater', None)
    if isinstance(existing, RuntimeUpdater):
        return existing
    updater = RuntimeUpdater(board=board, data_dir=paths.DATA_DIR)
    setattr(board, 'runtime_updater', updater)
    return updater
