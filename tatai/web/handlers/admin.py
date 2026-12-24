"""Local-only administration HTTP handlers for Settings (M4-1), Health Panel (M4-2), and Onboarding (M4-3).

Security boundary:
- Every ``/api/admin/*`` endpoint strictly requires a local principal (``self.from_local_browser() == True``);
  remote devices are rejected both at the auth layer (``tatai/web/auth.py``) and here with ``403``.
- All write endpoints (``POST`` / ``PUT``) additionally verify browser CSRF ``Origin`` via
  ``self.valid_write_origin()``.
- All filesystem inspections and deletions check ``lstat`` / ``O_NOFOLLOW`` and never follow symlinks.
- Host hook registration refuses with ``409`` when ``TATAI_ALLOW_HOOK_REGISTRATION == '0'`` (App Translocation).
"""
import errno
import json
import math
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import time
from urllib.parse import parse_qs, urlsplit

from tatai import identity, paths, storage
from tatai.core import runtime_updater
from tatai.hosts import registry as host_registry
from tatai.hosts.adapter import STATUS_NOT_INSTALLED, STATUS_SUPPORTED, STATUS_UNVERIFIED
from tatai.hosts.origins import PROVIDERS
from tatai.install import guards as install_guards
from tatai.integrations.feishu.errors import scrub as scrub_text

VALID_HOSTS = frozenset(PROVIDERS)
VALID_ENDPOINTS = frozenset({
    'codex_app',
    'codex_cli',
    'claude_app',
    'claude_cli',
    'antigravity_app',
    'antigravity_cli',
    'trae',
})
HOST_TO_ENDPOINTS = {
    'codex': ('codex_app', 'codex_cli'),
    'claude': ('claude_app', 'claude_cli'),
    'antigravity': ('antigravity_app', 'antigravity_cli'),
    'trae': ('trae',),
}
APP_PREFS_KEY = 'app_prefs'
DEFAULT_APP_PREFS = {
    'onboarding_completed': False,
    'onboarding_dismissed': False,
    'auto_open_at_login': True,
    'enabled_endpoints': None,
}
APP_PREFS_KEYS = frozenset(DEFAULT_APP_PREFS.keys())

_CLEARABLE_SQLITE_TABLES = (
    'observed_sessions',
    'created_threads',
    'read_markers',
    'archived_sessions',
    'followup_requests',
    'session_prefs',
    'usage_snapshots',
    'confirmation_settings',
    'confirmation_pending',
    'feishu_state',
)
_CLEARABLE_LEGACY_FILES = (
    'session-dispatch-sources.json',
    'observed-sessions.json',
    'created-threads.json',
    'read-markers.json',
    'archived-sessions.json',
    'followup-requests.json',
    'pinned-sessions.json',
    'custom-titles.json',
    'approvals.json',
)
_CLEARABLE_EPHEMERAL_DIRS = ('uploads', 'handoffs', 'inline-images', 'hook-spool')
_INSTALL_REPORT_DIRS = (
    'install-reports',
    'claude-install-reports',
    'antigravity-install-reports',
    'trae-install-reports',
)

_MAX_LOG_READ_BYTES = 256 * 1024
_MAX_LOG_RECENT = 10
_RECENT_WINDOW_SECONDS = 24 * 3600

_TOKEN_SCRUB_RE = re.compile(r'(?:Bearer\s+\S+|X-Board-Token:\s*\S+|X-Tatai-Connector-Token:\s*\S+)', re.I)


def _scrub_error(value, limit=240):
    text = scrub_text(value, limit=limit * 2)
    text = _TOKEN_SCRUB_RE.sub('[REDACTED]', text)
    return text[:limit]


def _safe_lstat(path):
    try:
        return os.lstat(str(path))
    except OSError:
        return None


def _dir_usage(directory, *, exclude_names=()):
    """Recursively measure regular non-symlink files inside ``directory``."""
    total_bytes = 0
    file_count = 0
    info = _safe_lstat(directory)
    if info is None or stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        return {'exists': False, 'bytes': 0, 'files': 0}
    stack = [Path(directory)]
    excluded = set(exclude_names)
    while stack:
        current = stack.pop()
        try:
            entries = list(current.iterdir())
        except OSError:
            continue
        for entry in entries:
            if current == Path(directory) and entry.name in excluded:
                continue
            einfo = _safe_lstat(entry)
            if einfo is None or stat.S_ISLNK(einfo.st_mode):
                continue
            if stat.S_ISREG(einfo.st_mode):
                total_bytes += einfo.st_size
                file_count += 1
            elif stat.S_ISDIR(einfo.st_mode):
                stack.append(entry)
    return {'exists': True, 'bytes': total_bytes, 'files': file_count}


def _logs_usage(data_dir):
    total_bytes = 0
    file_count = 0
    base = Path(data_dir)
    info = _safe_lstat(base)
    if info is None or stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        return {'exists': False, 'bytes': 0, 'files': 0}
    try:
        entries = list(base.iterdir())
    except OSError:
        return {'exists': False, 'bytes': 0, 'files': 0}
    for entry in entries:
        if not entry.name.endswith('.log'):
            continue
        einfo = _safe_lstat(entry)
        if einfo is not None and not stat.S_ISLNK(einfo.st_mode) and stat.S_ISREG(einfo.st_mode):
            total_bytes += einfo.st_size
            file_count += 1
    return {'exists': file_count > 0, 'bytes': total_bytes, 'files': file_count}


def _safe_unlink_regular(path):
    """Unlink ``path`` only if it exists and is a regular non-symlink file."""
    info = _safe_lstat(path)
    if info is None or stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        return False
    try:
        Path(path).unlink(missing_ok=True)
        return True
    except OSError:
        return False


def _safe_clear_directory(directory):
    """Delete regular files and non-symlink subdirectories inside ``directory``; never follow symlinks."""
    removed_files = 0
    removed_bytes = 0
    root = Path(directory)
    info = _safe_lstat(root)
    if info is None or stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        return removed_files, removed_bytes

    def _walk_delete(node):
        nonlocal removed_files, removed_bytes
        try:
            children = list(node.iterdir())
        except OSError:
            return
        for child in children:
            cinfo = _safe_lstat(child)
            if cinfo is None or stat.S_ISLNK(cinfo.st_mode):
                continue
            if stat.S_ISREG(cinfo.st_mode):
                try:
                    child.unlink(missing_ok=True)
                    removed_files += 1
                    removed_bytes += cinfo.st_size
                except OSError:
                    pass
            elif stat.S_ISDIR(cinfo.st_mode):
                _walk_delete(child)
                try:
                    child.rmdir()
                except OSError:
                    pass

    _walk_delete(root)
    return removed_files, removed_bytes


def _classify_service_control_error(action, message):
    low = (str(message or '') + ' ' + str(action or '')).lower()
    if 'lsof' in low and ('timeout' in low or 'timed out' in low):
        return 'lsof_timeout'
    if 'ps ' in low or 'ps failed' in low or 'ps timed out' in low:
        return 'ps_timeout'
    if 'launchctl' in low or 'launchagent' in low or 'plist' in low:
        return 'launchd'
    if 'runtime' in low or 'version' in low or 'unmanaged' in low or 'refus' in low:
        return 'runtime_mismatch'
    if 'starting' in low or '启动中' in low:
        return 'starting'
    if 'timeout' in low or 'timed out' in low or '超时' in low:
        return 'wait_timeout'
    return 'other'


def read_service_control_failures(data_dir=None, *, now=None):
    """Parse `<DATA_DIR>/service-control.log` safely and summarize recent hook startup failures."""
    base = Path(data_dir) if data_dir is not None else paths.DATA_DIR
    log_path = base / 'service-control.log'
    now_ts = float(time.time() if now is None else now)
    cutoff = now_ts - _RECENT_WINDOW_SECONDS
    empty = {
        'total': 0,
        'recent_24h': 0,
        'categories': {},
        'recent': [],
    }
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_CLOEXEC', 0)
    try:
        fd = os.open(str(log_path), flags)
    except OSError:
        return empty
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            return empty
        size = info.st_size
        if size > _MAX_LOG_READ_BYTES:
            os.lseek(fd, size - _MAX_LOG_READ_BYTES, os.SEEK_SET)
        chunks = []
        while True:
            chunk = os.read(fd, 16384)
            if not chunk:
                break
            chunks.append(chunk)
        raw = b''.join(chunks).decode('utf-8', errors='replace')
    except OSError:
        return empty
    finally:
        os.close(fd)

    lines = raw.splitlines()
    if size > _MAX_LOG_READ_BYTES and lines:
        lines = lines[1:]  # Drop potentially truncated leading line.

    total = 0
    recent_24h = 0
    categories = {}
    parsed_entries = []
    for line in lines:
        text = line.strip()
        if not text:
            continue
        try:
            row = json.loads(text)
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        ts = row.get('time')
        ts_val = float(ts) if isinstance(ts, (int, float)) and not isinstance(ts, bool) and math.isfinite(ts) else 0.0
        action = str(row.get('action') or 'ensure_server')[:80]
        err = _scrub_error(row.get('error') or '', limit=220)
        cat = _classify_service_control_error(action, err)
        total += 1
        if ts_val >= cutoff:
            recent_24h += 1
        categories[cat] = categories.get(cat, 0) + 1
        parsed_entries.append({
            'time': ts_val,
            'action': action,
            'category': cat,
            'error': err,
        })

    recent = parsed_entries[-_MAX_LOG_RECENT:][::-1]
    return {
        'total': total,
        'recent_24h': recent_24h,
        'categories': categories,
        'recent': recent,
    }


def count_spool_pending(data_dir=None):
    """Count pending hook-spool JSON event files in `<DATA_DIR>/hook-spool/` (M2-4 compatible)."""
    base = Path(data_dir) if data_dir is not None else paths.DATA_DIR
    spool_dir = base / 'hook-spool'
    info = _safe_lstat(spool_dir)
    if info is None or stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        return 0
    count = 0
    try:
        for entry in spool_dir.iterdir():
            name = entry.name
            if name.startswith('.') or not name.endswith('.json'):
                continue
            einfo = _safe_lstat(entry)
            if einfo is not None and not stat.S_ISLNK(einfo.st_mode) and stat.S_ISREG(einfo.st_mode):
                count += 1
    except OSError:
        return 0
    return count


def _normalize_enabled_endpoints(value):
    if value is None:
        return None
    if not isinstance(value, list):
        return None
    seen = []
    for item in value:
        if isinstance(item, str) and item in VALID_ENDPOINTS and item not in seen:
            seen.append(item)
    return seen


def _normalize_app_prefs(raw):
    prefs = dict(DEFAULT_APP_PREFS)
    if isinstance(raw, dict):
        for key in ('onboarding_completed', 'onboarding_dismissed', 'auto_open_at_login'):
            if isinstance(raw.get(key), bool):
                prefs[key] = raw[key]
        if 'enabled_endpoints' in raw:
            prefs['enabled_endpoints'] = _normalize_enabled_endpoints(raw.get('enabled_endpoints'))
    return prefs


def read_app_prefs_readonly(data_dir=None):
    """Read `app_prefs` without triggering SQLite creation or legacy migrations (safe for /api/summary)."""
    base = storage.resolve_data_dir(data_dir)
    if not storage.db_exists(base):
        return dict(DEFAULT_APP_PREFS)
    try:
        with storage.open_db(base, readonly=True) as conn:
            row = conn.execute('SELECT value_json FROM runtime_kv WHERE key=?', (APP_PREFS_KEY,)).fetchone()
        if row is None:
            return dict(DEFAULT_APP_PREFS)
        return _normalize_app_prefs(json.loads(row['value_json']))
    except Exception:
        return dict(DEFAULT_APP_PREFS)


def write_app_prefs(updates, data_dir=None):
    """Validate and persist partial or full `app_prefs` updates to `runtime_kv`."""
    if not isinstance(updates, dict) or not updates:
        raise ValueError('请求体必须为非空 JSON 对象')
    unknown = sorted(set(updates.keys()) - APP_PREFS_KEYS)
    if unknown:
        raise ValueError(f'不支持的应用偏好字段：{", ".join(unknown)}')
    normalized_updates = {}
    for key, value in updates.items():
        if key == 'enabled_endpoints':
            if value is not None:
                if not isinstance(value, list) or any(not isinstance(ep, str) or ep not in VALID_ENDPOINTS for ep in value):
                    raise ValueError('字段 enabled_endpoints 必须为合法子端列表或 null')
                normalized_updates[key] = _normalize_enabled_endpoints(value)
            else:
                normalized_updates[key] = None
        else:
            if not isinstance(value, bool):
                raise ValueError(f'字段 {key} 必须为布尔值')
            normalized_updates[key] = value
    current = read_app_prefs_readonly(data_dir)
    merged = dict(current)
    merged.update(normalized_updates)
    storage.set_kv(data_dir, APP_PREFS_KEY, merged)
    return merged


def _version_status_label(supported_status):
    if supported_status == STATUS_SUPPORTED:
        return 'supported'
    if supported_status == STATUS_UNVERIFIED:
        return 'unverified'
    return 'missing'


def _build_host_health_item(host_id, host_entry, *, enabled_endpoints=None):
    detection = host_entry.get('detection') or {}
    hooks = host_entry.get('hooks') or {}
    caps = host_entry.get('capabilities') or {}
    raw_status = detection.get('supported_status') or STATUS_NOT_INSTALLED
    version_status = _version_status_label(raw_status)
    installed = bool(detection.get('installed'))
    configured = bool(hooks.get('configured'))
    install_status = hooks.get('install_status') or ('installed' if configured else 'not_installed')

    endpoints_out = {}
    for ep_name, ep_det in (detection.get('endpoints') or {}).items():
        if isinstance(ep_det, dict):
            ep_raw = ep_det.get('supported_status') or STATUS_NOT_INSTALLED
            endpoints_out[ep_name] = {
                **ep_det,
                'version_status': _version_status_label(ep_raw),
            }

    host_eps = list(host_entry.get('endpoints') or HOST_TO_ENDPOINTS.get(host_id, ()))
    enabled_set = set(enabled_endpoints) if isinstance(enabled_endpoints, list) else None
    host_selected_eps = [ep for ep in host_eps if ep in enabled_set] if enabled_set is not None else list(host_eps)

    # When a subset of sub-endpoints is enabled for a configured host, evaluate version status only on those.
    status_message = detection.get('status_message')
    if configured and host_selected_eps and endpoints_out:
        selected_statuses = [
            endpoints_out[ep]['version_status']
            for ep in host_selected_eps
            if ep in endpoints_out and endpoints_out[ep].get('installed')
        ]
        if selected_statuses:
            if 'unverified' in selected_statuses:
                version_status = 'unverified'
                unv_msgs = [
                    endpoints_out[ep].get('status_message')
                    for ep in host_selected_eps
                    if ep in endpoints_out and endpoints_out[ep].get('version_status') == 'unverified'
                ]
                status_message = next((m for m in unv_msgs if m), status_message)
            else:
                version_status = 'supported'
                raw_status = STATUS_SUPPORTED
                status_message = None

    issues = []
    host_wanted = configured or (enabled_set is None and install_status == 'error') or bool(host_selected_eps)

    if configured and installed and version_status == 'unverified':
        issues.append({
            'severity': 'info',
            'code': 'unverified_version',
            'message': status_message or '当前版本未经验证，如遇异常可关注更新',
        })
    if install_status == 'error' and host_wanted and not configured:
        last_err = (hooks.get('last_install') or {}).get('error') or '最近一次插件安装失败'
        issues.append({
            'severity': 'error',
            'code': 'install_error',
            'message': _scrub_error(last_err, 200),
        })
    if installed and not configured:
        issues.append({
            'severity': 'info',
            'code': 'hooks_not_installed',
            'message': '本机已检测到该宿主，未启用接入（按需一键安装）',
        })
    if host_id == 'antigravity' and configured:
        mode = hooks.get('transport_mode') or 'app'
        if mode == 'app' and not hooks.get('sidecar_connected'):
            issues.append({
                'severity': 'info',
                'code': 'sidecar_disconnected',
                'message': '观测钩子已就绪；如需桌面端原会话直连，请在 Antigravity 的 Automations 中启用「'
                           + identity.ANTIGRAVITY_SIDECAR_TITLE + '」',
            })

    if any(i['severity'] == 'error' for i in issues):
        health_level = 'error'
    elif any(i['severity'] == 'warn' for i in issues):
        health_level = 'warn'
    elif not installed:
        health_level = 'missing'
    else:
        health_level = 'ok'

    return {
        'host': host_id,
        'display_name': host_entry.get('display_name') or host_id,
        'endpoints': host_eps,
        'enabled_endpoints': host_selected_eps if configured else [],
        'installed': installed,
        'supported_status': raw_status,
        'version_status': version_status,
        'status_message': status_message,
        'health_level': health_level,
        'detection': {**detection, 'status_message': status_message, 'endpoints': endpoints_out},
        'hooks': hooks,
        'capabilities': caps,
        'issues': issues,
        'can_install': True,
        'can_uninstall': configured,
        'can_repair': bool(installed or configured),
    }


def _build_storage_inventory(data_dir=None):
    base = storage.resolve_data_dir(data_dir)
    status = storage.storage_status(base)
    uploads = _dir_usage(base / 'uploads', exclude_names=('.drafts',))
    drafts = _dir_usage(base / 'uploads' / '.drafts')
    handoffs = _dir_usage(base / 'handoffs')
    inline_images = _dir_usage(base / 'inline-images')
    backups = _dir_usage(base / storage.BACKUP_DIRNAME)
    reports_bytes = 0
    reports_files = 0
    for dirname in _INSTALL_REPORT_DIRS:
        usage = _dir_usage(base / dirname)
        reports_bytes += usage['bytes']
        reports_files += usage['files']
    install_reports = {'exists': reports_files > 0, 'bytes': reports_bytes, 'files': reports_files}
    logs = _logs_usage(base)

    directories = {
        'uploads': uploads,
        'drafts': drafts,
        'handoffs': handoffs,
        'inline_images': inline_images,
        'backups': backups,
        'install_reports': install_reports,
        'logs': logs,
    }
    ephemeral_total = uploads['bytes'] + drafts['bytes'] + handoffs['bytes'] + inline_images['bytes'] + install_reports['bytes']
    db_total = int(status.get('db_size_bytes') or 0) + int((status.get('session_hosts_db') or {}).get('size_bytes') or 0)
    total_data_bytes = db_total + ephemeral_total + backups['bytes'] + logs['bytes']
    return {
        **status,
        'directories': directories,
        'ephemeral_total_bytes': ephemeral_total,
        'total_data_bytes': total_data_bytes,
    }


def _default_install_host(host, data_dir, payload, board=None):
    """Fallback host hook/plugin installer delegating to the project's integration modules."""
    data = Path(data_dir).resolve()
    if host == 'claude':
        import claude_integration
        return claude_integration.apply(data)
    if host == 'antigravity':
        import antigravity_integration
        return antigravity_integration.apply(data)
    if host == 'trae':
        import trae_integration
        workspace = payload.get('workspace') if isinstance(payload, dict) else None
        if isinstance(workspace, str) and workspace.strip():
            scope = payload.get('scope') if payload.get('scope') in {'user', 'project', 'both'} else 'user'
            native_channel = bool(payload.get('native_channel', False))
            plan = trae_integration.hook_plan(workspace.strip(), data, scope=scope, native_channel=native_channel)
            return trae_integration.install_hooks(plan)
        if trae_integration.registrations(data) or trae_integration.global_registered(data):
            result = trae_integration.reinstall_registered(data)
            if not result.get('ok'):
                raise RuntimeError('TRAE 集成重装未全部成功')
            return result
        plan = trae_integration.hook_plan(None, data, scope='user', native_channel=False)
        return trae_integration.install_hooks(plan)
    if host == 'codex':
        import project_install as install
        from app_server_bridge import resolve_codex_cli
        project_root = Path(__file__).resolve().parents[3]
        plugins_root = data / 'runtime' / 'plugins'
        plan = install.make_plan(project_root, data, Path.home(), codex=True, plugins_root=plugins_root)
        report_dir = data / 'install-reports' / str(time.time_ns())
        report_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        for pkg in plan.get('packages', ()):
            install.stage_tree(Path(pkg['source']), Path(pkg['snapshot']), pkg['files'])
        install.snapshot_packages(plan, report_dir)
        install.register_packages(plan, report_dir)
        cli = resolve_codex_cli()
        for pkg in plan.get('packages', ()):
            install.add_plugin(cli, pkg, report_dir)
        trusted = install.trust_reviewed_hooks(plan)
        report = {'ok': True, 'plan': plan, 'trusted_hooks': trusted, 'installed_at': time.time()}
        install.atomic_json(report_dir / 'report.json', report)
        return {'ok': True, 'plugins': [p['plugin_id'] for p in plan.get('packages', ())], 'trusted_hooks': trusted}
    raise ValueError(f'不支持的宿主：{host}')


def _default_uninstall_host(host, data_dir, payload, board=None):
    """Fallback host hook/plugin uninstaller delegating to the project's integration modules."""
    data = Path(data_dir).resolve()
    if host == 'claude':
        import claude_integration
        return claude_integration.uninstall(data, forget=True)
    if host == 'antigravity':
        import antigravity_integration
        return antigravity_integration.uninstall(data, forget=True)
    if host == 'trae':
        import trae_integration
        return trae_integration.uninstall(data)
    if host == 'codex':
        import project_install as install
        from app_server_bridge import resolve_codex_cli
        cli = resolve_codex_cli()
        removed = []
        for name in install.PLUGIN_NAMES:
            plugin_id = f'{name}@{identity.CODEX_MARKETPLACE}'
            res = subprocess.run(
                [str(cli), 'plugin', 'remove', plugin_id, '--json'],
                capture_output=True,
                text=True,
                timeout=45,
                env={**os.environ, 'PYTHONDONTWRITEBYTECODE': '1'},
            )
            if res.returncode:
                raise RuntimeError(f'卸载 Codex 插件 {plugin_id} 失败：{(res.stderr or res.stdout)[:200]}')
            removed.append(plugin_id)
        return {'ok': True, 'removed': removed}
    raise ValueError(f'不支持的宿主：{host}')


def _clear_approvals_store(board, data_dir):
    """Remove `approvals.json` and reset in-memory ApprovalStore tickets cleanly."""
    removed_file = _safe_unlink_regular(Path(data_dir) / 'approvals.json')
    approvals = getattr(board, 'approvals', None)
    if approvals is not None:
        lock = getattr(approvals, '_lock', None)
        if lock is not None:
            with lock:
                if hasattr(approvals, '_tickets') and isinstance(approvals._tickets, dict):
                    approvals._tickets.clear()
                if hasattr(approvals, '_callbacks') and isinstance(approvals._callbacks, dict):
                    approvals._callbacks.clear()
                rules = getattr(approvals, 'rules', None)
                if rules is not None and hasattr(rules, 'clear_all') and callable(rules.clear_all):
                    rules.clear_all()
    return removed_file


def _clear_credentials_and_channels(board, data_dir):
    """Optionally reset remote relay pairing/identity and Feishu channel settings/secrets."""
    base = Path(data_dir)
    cleared = {'remote': False, 'feishu': False}

    # 1. Stop and wipe remote relay config, paired devices and identity key.
    stop_relay = getattr(board, 'stop_relay', None)
    if callable(stop_relay):
        try:
            stop_relay()
        except Exception:
            pass
    relay_lock = getattr(board, '_relay_lock', None)
    if relay_lock is not None:
        with relay_lock:
            board._relay_service = None
            board._relay_settings = None
            board._relay_settings_error = None
    removed_remote = _safe_unlink_regular(base / 'remote-settings.json')
    rf, _ = _safe_clear_directory(base / 'relay')
    cleared['remote'] = bool(removed_remote or rf > 0)

    # 2. Stop and wipe Feishu settings and stored secret (without touching real keychain unless configured).
    feishu_app_id = ''
    feishu_service = None
    feishu_lock = getattr(board, '_feishu_lock', None)
    if feishu_lock is not None:
        with feishu_lock:
            feishu_service = getattr(board, '_feishu_service', None)
    try:
        from tatai.integrations.feishu.settings import load_feishu_settings
        cfg = load_feishu_settings(base)
        if isinstance(cfg, dict) and isinstance(cfg.get('app_id'), str):
            feishu_app_id = cfg['app_id']
    except Exception:
        feishu_app_id = ''
    stop_feishu = getattr(board, 'stop_feishu', None)
    if callable(stop_feishu):
        try:
            stop_feishu()
        except Exception:
            pass
    if feishu_service is not None and feishu_app_id:
        secret_store = getattr(feishu_service, '_secret_store', None)
        if secret_store is not None and hasattr(secret_store, 'delete'):
            try:
                secret_store.delete(feishu_app_id)
            except Exception:
                pass
    if feishu_lock is not None:
        with feishu_lock:
            board._feishu_service = None
    removed_f_cfg = _safe_unlink_regular(base / 'feishu-settings.json')
    removed_f_sec = _safe_unlink_regular(base / 'feishu-secret.json')
    cleared['feishu'] = bool(removed_f_cfg or removed_f_sec or feishu_app_id)
    return cleared


def _runtime_summary():
    from tatai.web import routes as web_routes
    rt = web_routes.RUNTIME
    if isinstance(rt, dict):
        return {
            'version': rt.get('version') or 'dev',
            'content_hash': rt.get('content_hash') or rt.get('hash') or '',
            'root': rt.get('root') or '',
            'pid': rt.get('pid') or os.getpid(),
            'product_name': identity.PRODUCT_NAME,
            'license': 'Apache-2.0',
            'data_dir': str(paths.DATA_DIR),
        }
    return {
        'version': 'dev',
        'content_hash': '',
        'root': '',
        'pid': os.getpid(),
        'product_name': identity.PRODUCT_NAME,
        'license': 'Apache-2.0',
        'data_dir': str(paths.DATA_DIR),
    }


def _read_aiden_gateway_status():
    """Read-only, side-effect-free Aiden gateway status snapshot with safe fallback."""
    default = {
        'configured': False,
        'online': False,
        'base_url': '',
        'available_models': [],
        'cooldowns': {},
        'aiden_61_ready': False,
        'last_ensure_error': None,
    }
    try:
        import app_server_bridge
        fn = getattr(app_server_bridge, 'aiden_gateway_runtime_status', None)
        if not callable(fn):
            return default
        raw = fn()
        if not isinstance(raw, dict):
            return default
        raw_err = raw.get('last_ensure_error')
        return {
            'configured': bool(raw.get('configured')),
            'online': bool(raw.get('online')),
            'base_url': str(raw.get('base_url') or ''),
            'available_models': list(raw.get('available_models') or ()),
            'cooldowns': dict(raw.get('cooldowns') or {}) if isinstance(raw.get('cooldowns'), dict) else {},
            'aiden_61_ready': bool(raw.get('aiden_61_ready')),
            'last_ensure_error': _scrub_error(raw_err, 220) if raw_err else None,
        }
    except Exception:
        return default


def _read_concurrency_stats():
    """Read-only snapshot of global concurrency pools with safe fallback."""
    try:
        from tatai.core import concurrency
        fn = getattr(concurrency, 'concurrency_runtime_stats', None)
        raw = fn() if callable(fn) else None
        return raw if isinstance(raw, dict) else {}
    except Exception:
        return {}


class AdminHandlers:
    """Mixin on Handler implementing local-only ``/api/admin/*`` management endpoints."""

    def _require_local_admin(self):
        if not self.from_local_browser():
            self.send_json(403, {'error': 'forbidden', 'message': '本机管理接口仅允许本机操作'})
            return False
        return True

    def _read_required_admin_json(self, limit=16384):
        if not self.valid_write_origin():
            raise PermissionError('origin')
        content_type = self.headers.get('Content-Type', '').split(';', 1)[0].strip().lower()
        if content_type != 'application/json':
            raise ValueError('请求体必须为 application/json')
        try:
            length = int(self.headers.get('Content-Length', '0'))
        except ValueError:
            raise ValueError('无效的请求体长度') from None
        if not 0 < length <= limit:
            raise ValueError('请求体长度无效或超出上限')
        payload = json.loads(self.rfile.read(length))
        if not isinstance(payload, dict):
            raise ValueError('请求体必须是 JSON 对象')
        return payload

    def _read_optional_admin_json(self, limit=4096):
        if not self.valid_write_origin():
            raise PermissionError('origin')
        raw_len = self.headers.get('Content-Length')
        if raw_len is None or raw_len == '':
            return {}
        try:
            length = int(raw_len)
        except ValueError:
            raise ValueError('无效的请求体长度') from None
        if length == 0:
            return {}
        if not 0 < length <= limit:
            raise ValueError('请求体过大')
        content_type = self.headers.get('Content-Type', '').split(';', 1)[0].strip().lower()
        if content_type != 'application/json':
            raise ValueError('请求体必须为 application/json')
        payload = json.loads(self.rfile.read(length))
        if not isinstance(payload, dict):
            raise ValueError('请求体必须是 JSON 对象')
        return payload

    def _host_registry(self):
        return getattr(self.server, 'host_registry', None) or host_registry.get_registry()

    # ----- 1. GET /api/admin/health -----------------------------------------------------------------------

    def handle_admin_health(self):
        if not self._require_local_admin():
            return
        query = parse_qs(urlsplit(self.path).query)
        refresh = query.get('refresh') == ['1']
        probe_param = (query.get('probe') or [None])[0]
        registry = self._host_registry()
        probe = False if probe_param == '0' else True if probe_param == '1' else host_registry.default_probe_enabled(registry)

        app_prefs = read_app_prefs_readonly(paths.DATA_DIR)
        enabled_endpoints = app_prefs.get('enabled_endpoints')
        hosts_snap = registry.snapshot(board=self.server, data_dir=paths.DATA_DIR, refresh=refresh, detect=probe)
        hosts_health = {}
        for host_id in PROVIDERS:
            entry = (hosts_snap.get('hosts') or {}).get(host_id)
            if isinstance(entry, dict):
                hosts_health[host_id] = _build_host_health_item(host_id, entry, enabled_endpoints=enabled_endpoints)

        endpoints_out = {}
        for ep, ep_entry in (hosts_snap.get('endpoints') or {}).items():
            if not isinstance(ep_entry, dict):
                continue
            det = ep_entry.get('detection') or {}
            raw_status = det.get('supported_status') or STATUS_NOT_INSTALLED
            endpoints_out[ep] = {
                **ep_entry,
                'detection': {**det, 'version_status': _version_status_label(raw_status)},
            }

        hook_failures = read_service_control_failures(paths.DATA_DIR)
        spool_pending = count_spool_pending(paths.DATA_DIR)

        remote_fn = getattr(self.server, 'remote_status', None)
        remote_info = remote_fn() if callable(remote_fn) else {'enabled': False, 'state': 'disabled'}
        feishu_fn = getattr(self.server, 'feishu_status', None)
        feishu_info = feishu_fn() if callable(feishu_fn) else {'enabled': False, 'connection_state': 'idle'}
        aiden_gateway = _read_aiden_gateway_status()
        concurrency_stats = _read_concurrency_stats()

        allow_hook_reg = os.environ.get('TATAI_ALLOW_HOOK_REGISTRATION') != '0'
        app_location = {
            'allow_hook_registration': allow_hook_reg,
            'translocated': not allow_hook_reg,
            'warning': None if allow_hook_reg else '请先将应用移入“应用程序”文件夹后再安装宿主插件',
        }

        issues = []
        if not allow_hook_reg:
            issues.append({
                'source': 'app_location',
                'severity': 'error',
                'code': 'app_translocated',
                'message': app_location['warning'],
            })
        for host_id, h in hosts_health.items():
            for item in h.get('issues') or ():
                if item.get('severity') in ('warn', 'error'):
                    issues.append({'source': f'host:{host_id}', **item})
        if hook_failures['recent_24h'] > 0:
            issues.append({
                'source': 'hooks',
                'severity': 'warn',
                'code': 'recent_hook_failures',
                'message': f'近 24 小时记录到 {hook_failures["recent_24h"]} 次钩子连接失败',
            })
        if spool_pending > 0:
            issues.append({
                'source': 'hook_spool',
                'severity': 'warn',
                'code': 'spool_pending',
                'message': f'本地有 {spool_pending} 条暂存钩子事件等待重放',
            })
        if remote_info.get('state') == 'error':
            issues.append({
                'source': 'remote',
                'severity': 'error',
                'code': remote_info.get('reason') or 'remote_error',
                'message': remote_info.get('message') or '远程访问连接器异常',
            })
        elif remote_info.get('enabled') and remote_info.get('state') != 'online':
            issues.append({
                'source': 'remote',
                'severity': 'warn',
                'code': remote_info.get('reason') or remote_info.get('state') or 'remote_offline',
                'message': remote_info.get('message') or '远程访问尚未连上中继服务',
            })
        if feishu_info.get('enabled'):
            f_state = feishu_info.get('connection_state')
            if f_state == 'failed':
                issues.append({
                    'source': 'feishu',
                    'severity': 'error',
                    'code': 'feishu_failed',
                    'message': feishu_info.get('last_error') or '飞书长连接异常',
                })
            elif not feishu_info.get('available') or f_state in ('reconnecting', 'connecting'):
                issues.append({
                    'source': 'feishu',
                    'severity': 'warn',
                    'code': 'feishu_degraded',
                    'message': feishu_info.get('last_error') or '飞书通道尚未就绪',
                })
        if aiden_gateway.get('configured') and (
            not aiden_gateway.get('online')
            or (not aiden_gateway.get('aiden_61_ready') and not aiden_gateway.get('available_models'))
        ):
            err_hint = f"（{aiden_gateway['last_ensure_error']}）" if aiden_gateway.get('last_ensure_error') else ''
            issues.append({
                'source': 'aiden_gateway',
                'severity': 'warn',
                'code': 'aiden_gateway_offline',
                'title': 'Aiden 轻快通道已离线',
                'message': f'Aiden 轻快通道已离线，编排轻任务已退回官方模型{err_hint}',
            })

        if any(i['severity'] == 'error' for i in issues):
            overall_status = 'error'
        elif any(i['severity'] == 'warn' for i in issues):
            overall_status = 'warn'
        else:
            overall_status = 'ok'

        active_team_runs = install_guards.list_active_team_runs(paths.DATA_DIR)
        active_team_warning = (
            install_guards.format_active_team_warning(active_team_runs) if active_team_runs else None
        )
        if active_team_runs:
            issues.append({
                'source': 'teams',
                'severity': 'info',
                'code': 'active_team_runs',
                'message': active_team_warning,
            })

        self.send_json(200, {
            'schema': 1,
            'checked_at': time.time(),
            'probed': bool(probe),
            'overall_status': overall_status,
            'issue_count': len(issues),
            'issues': issues,
            'hosts': hosts_health,
            'endpoints': endpoints_out,
            'hook_failures': hook_failures,
            'spool_pending': spool_pending,
            'remote': remote_info,
            'feishu': feishu_info,
            'aiden_gateway': aiden_gateway,
            'concurrency': concurrency_stats,
            'allow_hook_registration': allow_hook_reg,
            'app_location': app_location,
            'runtime': _runtime_summary(),
            'active_team_runs': active_team_runs,
            'active_team_warning': active_team_warning,
        })

    # ----- 2. POST /api/admin/hosts/<host>/{install,uninstall,repair} -------------------------------------

    def _handle_host_action(self, host, action):
        if not self._require_local_admin():
            return
        if host not in VALID_HOSTS:
            self.send_json(400, {'ok': False, 'error': 'unknown_host', 'message': f'不支持的宿主：{host}'})
            return
        try:
            payload = self._read_optional_admin_json(4096)
        except PermissionError:
            self.send_json(403, {'ok': False, 'error': 'origin', 'message': '请求来源不被允许'})
            return
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            self.send_json(400, {'ok': False, 'error': 'invalid_request', 'message': _scrub_error(exc, 200)})
            return

        if action in ('install', 'repair') and os.environ.get('TATAI_ALLOW_HOOK_REGISTRATION') == '0':
            self.send_json(409, {
                'ok': False,
                'error': 'app_translocated',
                'message': '请先将应用移入“应用程序”文件夹后再安装宿主插件',
            })
            return

        registry = self._host_registry()
        adapter = registry.get(host)
        extra_kwargs = {k: v for k, v in payload.items() if k in {'workspace', 'scope', 'native_channel'}}

        try:
            if action == 'install':
                try:
                    result = adapter.install_hooks(data_dir=paths.DATA_DIR, **extra_kwargs)
                except NotImplementedError:
                    result = _default_install_host(host, paths.DATA_DIR, payload, board=self.server)
            elif action == 'uninstall':
                try:
                    result = adapter.uninstall_hooks(data_dir=paths.DATA_DIR, **extra_kwargs)
                except NotImplementedError:
                    result = _default_uninstall_host(host, paths.DATA_DIR, payload, board=self.server)
            elif action == 'repair':
                repair_fn = getattr(adapter, 'repair_hooks', None)
                if callable(repair_fn):
                    result = repair_fn(data_dir=paths.DATA_DIR, **extra_kwargs)
                else:
                    try:
                        result = adapter.install_hooks(data_dir=paths.DATA_DIR, repair=True, **extra_kwargs)
                    except TypeError:
                        result = adapter.install_hooks(data_dir=paths.DATA_DIR, **extra_kwargs)
                    except NotImplementedError:
                        result = _default_install_host(host, paths.DATA_DIR, payload, board=self.server)
                if host == 'antigravity':
                    from tatai.hosts.antigravity.state import antigravity_status
                    refreshed = antigravity_status(self.server)
                    if isinstance(result, dict):
                        result = dict(result, antigravity=refreshed)
                    else:
                        result = {'detail': result, 'antigravity': refreshed}
            else:
                self.send_json(400, {'ok': False, 'error': 'invalid_action', 'message': f'不支持的操作：{action}'})
                return
        except ValueError as exc:
            self.send_json(400, {'ok': False, 'error': 'invalid_request', 'message': _scrub_error(exc, 240)})
            return
        except PermissionError as exc:
            self.send_json(403, {'ok': False, 'error': 'forbidden', 'message': _scrub_error(exc, 240)})
            return
        except Exception as exc:
            self.send_json(503, {'ok': False, 'error': 'host_action_failed', 'message': _scrub_error(exc, 240)})
            return

        adapter.clear_cache()
        try:
            current_prefs = read_app_prefs_readonly(paths.DATA_DIR)
            current_eps = current_prefs.get('enabled_endpoints')
            if isinstance(current_eps, list):
                host_eps = list(HOST_TO_ENDPOINTS.get(host, ()))
                if action == 'uninstall':
                    next_eps = [ep for ep in current_eps if ep not in host_eps]
                    if next_eps != current_eps:
                        write_app_prefs({'enabled_endpoints': next_eps}, paths.DATA_DIR)
                elif action == 'install':
                    det = adapter.cached_detection() or adapter.detect()
                    ep_map = (det.get('endpoints') or {}) if isinstance(det, dict) else {}
                    installed_eps = [ep for ep in host_eps if isinstance(ep_map.get(ep), dict) and ep_map[ep].get('installed')]
                    to_add = installed_eps or host_eps
                    next_eps = list(current_eps)
                    for ep in to_add:
                        if ep not in next_eps:
                            next_eps.append(ep)
                    if next_eps != current_eps:
                        write_app_prefs({'enabled_endpoints': next_eps}, paths.DATA_DIR)
        except Exception:
            pass
        bump = getattr(self.server, 'bump_event_seq', None)
        if callable(bump):
            bump()
        hooks = adapter.hook_status(data_dir=paths.DATA_DIR, board=self.server)
        active_team_runs = install_guards.list_active_team_runs(paths.DATA_DIR)
        response_payload = {
            'ok': True,
            'host': host,
            'action': action,
            'result': result if isinstance(result, dict) else {'detail': result},
            'hooks': hooks,
            'active_team_runs': active_team_runs,
        }
        if active_team_runs:
            response_payload['active_team_warning'] = install_guards.format_active_team_warning(active_team_runs)
        self.send_json(200, response_payload)

    def handle_admin_host_install(self, host):
        self._handle_host_action(host, 'install')

    def handle_admin_host_uninstall(self, host):
        self._handle_host_action(host, 'uninstall')

    def handle_admin_host_repair(self, host):
        self._handle_host_action(host, 'repair')

    # ----- 3. Storage inspection, prune, and clear-all-data -----------------------------------------------

    def handle_admin_storage_get(self):
        if not self._require_local_admin():
            return
        try:
            inventory = _build_storage_inventory(paths.DATA_DIR)
        except Exception as exc:
            self.send_json(503, {'ok': False, 'error': 'storage_error', 'message': _scrub_error(exc, 240)})
            return
        self.send_json(200, inventory)

    def handle_admin_storage_prune(self):
        if not self._require_local_admin():
            return
        try:
            payload = self._read_optional_admin_json(4096)
            dry_run = payload.get('dry_run', False)
            if not isinstance(dry_run, bool):
                raise ValueError('dry_run 必须为布尔值')
            max_age_days = payload.get('max_age_days', storage.DEFAULT_MAX_AGE_DAYS)
            if isinstance(max_age_days, bool) or not isinstance(max_age_days, (int, float)) or not math.isfinite(max_age_days) or max_age_days < 0 or max_age_days > 3650:
                raise ValueError('max_age_days 必须为 0 至 3650 之间的数字')
            max_total_bytes = payload.get('max_total_bytes', storage.DEFAULT_MAX_TOTAL_BYTES)
            if max_total_bytes is not None:
                if isinstance(max_total_bytes, bool) or not isinstance(max_total_bytes, int) or max_total_bytes < 0:
                    raise ValueError('max_total_bytes 必须为非负整数或 null')
        except PermissionError:
            self.send_json(403, {'ok': False, 'error': 'origin', 'message': '请求来源不被允许'})
            return
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            self.send_json(400, {'ok': False, 'error': 'invalid_request', 'message': _scrub_error(exc, 240)})
            return

        try:
            result = storage.prune_ephemeral_files(
                paths.DATA_DIR,
                max_age_days=max_age_days,
                max_total_bytes=max_total_bytes,
                dry_run=dry_run,
            )
            inventory = _build_storage_inventory(paths.DATA_DIR)
        except Exception as exc:
            self.send_json(503, {'ok': False, 'error': 'prune_failed', 'message': _scrub_error(exc, 240)})
            return

        if not dry_run and result.get('removed_files', 0) > 0:
            bump = getattr(self.server, 'bump_event_seq', None)
            if callable(bump):
                bump()
        self.send_json(200, {**result, 'storage': inventory})

    def handle_admin_storage_clear(self):
        if not self._require_local_admin():
            return
        try:
            payload = self._read_required_admin_json(4096)
        except PermissionError:
            self.send_json(403, {'ok': False, 'error': 'origin', 'message': '请求来源不被允许'})
            return
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            self.send_json(400, {'ok': False, 'error': 'invalid_request', 'message': _scrub_error(exc, 240)})
            return

        if payload.get('confirm') != 'CLEAR':
            self.send_json(400, {
                'ok': False,
                'error': 'confirmation_required',
                'message': '清除全部数据必须显式传入 {"confirm": "CLEAR"} 确认',
            })
            return

        include_credentials = payload.get('include_credentials', False)
        if not isinstance(include_credentials, bool):
            self.send_json(400, {'ok': False, 'error': 'invalid_request', 'message': 'include_credentials 必须为布尔值'})
            return

        base = storage.resolve_data_dir(paths.DATA_DIR)
        cleared_tables = {}
        try:
            if storage.db_exists(base):
                with storage.open_db(base, readonly=False) as conn:
                    with storage.write_transaction(conn):
                        existing_tables = {
                            row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
                        }
                        for tbl in _CLEARABLE_SQLITE_TABLES:
                            if tbl in existing_tables:
                                cur = conn.execute(f'DELETE FROM {tbl}')
                                cleared_tables[tbl] = int(cur.rowcount or 0)
                        if 'runtime_kv' in existing_tables:
                            conn.execute("DELETE FROM runtime_kv WHERE key = 'observation_boundary'")
                            conn.execute('DELETE FROM runtime_kv WHERE key GLOB ?',
                                         (storage.VIEWED_MARKER_KV_PREFIX + '*',))
        except Exception as exc:
            self.send_json(503, {'ok': False, 'error': 'clear_failed', 'message': _scrub_error(exc, 240)})
            return

        removed_files = 0
        removed_bytes = 0
        for dirname in _CLEARABLE_EPHEMERAL_DIRS:
            f_cnt, b_cnt = _safe_clear_directory(base / dirname)
            removed_files += f_cnt
            removed_bytes += b_cnt

        for filename in _CLEARABLE_LEGACY_FILES:
            if filename == 'approvals.json':
                if _clear_approvals_store(self.server, base):
                    removed_files += 1
            else:
                if _safe_unlink_regular(base / filename):
                    removed_files += 1

        # Clear in-memory board session dictionaries while keeping local auth tokens intact.
        lock = getattr(self.server, 'lock', None)
        if lock is not None:
            with lock:
                for attr in (
                    'sessions',
                    'rollout_paths',
                    'claude_transcripts',
                    'antigravity_transcripts',
                    'transcripts',
                    'followups',
                    'read_markers',
                    'viewed_markers',
                    'archived_sessions',
                    'followup_requests',
                    'excluded_sessions',
                    'pinned_sessions',
                    'custom_titles',
                    'session_topics',
                    'session_dispatch_sources',
                ):
                    container = getattr(self.server, attr, None)
                    if hasattr(container, 'clear'):
                        container.clear()

        credentials_result = {'remote': False, 'feishu': False}
        if include_credentials:
            credentials_result = _clear_credentials_and_channels(self.server, base)

        bump = getattr(self.server, 'bump_event_seq', None)
        if callable(bump):
            bump()

        inventory = _build_storage_inventory(base)
        self.send_json(200, {
            'ok': True,
            'cleared_tables': cleared_tables,
            'removed_files': removed_files,
            'removed_bytes': removed_bytes,
            'credentials_cleared': include_credentials,
            'credentials': credentials_result,
            'storage': inventory,
        })

    # ----- 4. GET / PUT /api/admin/app-prefs --------------------------------------------------------------

    def handle_admin_app_prefs_get(self):
        if not self._require_local_admin():
            return
        prefs = read_app_prefs_readonly(paths.DATA_DIR)
        self.send_json(200, {'ok': True, 'prefs': prefs, **prefs})

    def handle_admin_app_prefs_put(self):
        if not self._require_local_admin():
            return
        try:
            payload = self._read_required_admin_json(4096)
        except PermissionError:
            self.send_json(403, {'ok': False, 'error': 'origin', 'message': '请求来源不被允许'})
            return
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            self.send_json(400, {'ok': False, 'error': 'invalid_request', 'message': _scrub_error(exc, 240)})
            return
        try:
            prefs = write_app_prefs(payload, paths.DATA_DIR)
        except ValueError as exc:
            self.send_json(400, {'ok': False, 'error': 'invalid_prefs', 'message': _scrub_error(exc, 240)})
            return
        except Exception as exc:
            self.send_json(503, {'ok': False, 'error': 'persist_failed', 'message': _scrub_error(exc, 240)})
            return

        bump = getattr(self.server, 'bump_event_seq', None)
        if callable(bump):
            bump()
        self.send_json(200, {'ok': True, 'prefs': prefs, **prefs})

    # ----- 5. Signed OTA runtime auto-update (/api/admin/update*) -----------------------------------------

    def handle_admin_update_get(self):
        if not self._require_local_admin():
            return
        self.send_json(200, runtime_updater.board_runtime_updater(self.server).status())

    def handle_admin_update_check(self):
        if not self._require_local_admin():
            return
        try:
            self._read_optional_admin_json(1024)
        except PermissionError:
            self.send_json(403, {'ok': False, 'error': 'origin', 'message': '请求来源不被允许'})
            return
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            self.send_json(400, {'ok': False, 'error': 'invalid_request', 'message': _scrub_error(exc, 240)})
            return
        result = runtime_updater.board_runtime_updater(self.server).check_now(auto_apply_if_idle=True)
        self.send_json(200, result)

    def handle_admin_update_apply(self):
        if not self._require_local_admin():
            return
        try:
            payload = self._read_optional_admin_json(1024)
            force = payload.get('force', False)
            if not isinstance(force, bool):
                raise ValueError('force 必须为布尔值')
        except PermissionError:
            self.send_json(403, {'ok': False, 'error': 'origin', 'message': '请求来源不被允许'})
            return
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            self.send_json(400, {'ok': False, 'error': 'invalid_request', 'message': _scrub_error(exc, 240)})
            return
        updater = runtime_updater.board_runtime_updater(self.server)
        try:
            result = updater.try_apply_staged(force=force)
        except runtime_updater.RuntimeUpdateError as exc:
            self.send_json(400, {'ok': False, 'error': 'update_apply_failed', 'message': _scrub_error(exc, 240)})
            return
        except Exception as exc:
            self.send_json(503, {'ok': False, 'error': 'update_apply_error', 'message': _scrub_error(exc, 240)})
            return
        if not force and result.get('state') == 'waiting_idle':
            self.send_json(409, {
                **result,
                'ok': False,
                'error': 'host_busy',
                'message': result.get('busy_reason') or '当前有运行中的任务，等待空闲后自动升级',
            })
            return
        self.send_json(200, result)

    def handle_admin_update_settings_put(self):
        if not self._require_local_admin():
            return
        try:
            payload = self._read_required_admin_json(1024)
            if not isinstance(payload.get('auto_update_enabled'), bool):
                raise ValueError('auto_update_enabled 必须为布尔值')
        except PermissionError:
            self.send_json(403, {'ok': False, 'error': 'origin', 'message': '请求来源不被允许'})
            return
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            self.send_json(400, {'ok': False, 'error': 'invalid_request', 'message': _scrub_error(exc, 240)})
            return
        try:
            result = runtime_updater.board_runtime_updater(self.server).set_auto_update_enabled(
                payload['auto_update_enabled']
            )
        except Exception as exc:
            self.send_json(503, {'ok': False, 'error': 'persist_failed', 'message': _scrub_error(exc, 240)})
            return
        bump = getattr(self.server, 'bump_event_seq', None)
        if callable(bump):
            bump()
        self.send_json(200, result)
