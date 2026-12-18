"""Unified host adapter interface, absolute path probing and version range checks.

Implements the host adapter contract from `docs/product-release-plan.md` 5.2 and
`docs/execution/decisions.md` D7 & D13 using only the Python 3.9 standard library:
- CLI and macOS `.app` bundle probing without spawning a user login shell;
- Semantic version parsing and verified version range evaluation;
- Read-only hook/plugin/install-report inspection;
- Per-endpoint `capabilities()` aligned with `tatai.core.approvals.model.ENDPOINTS`
  and `tatai.core.approvals.policy`.
"""
import copy
import json
import os
from pathlib import Path
import plistlib
import re
import subprocess
import threading
import time

from tatai import identity
from tatai.core.approvals import model as approval_model
from tatai.core.approvals import policy as approval_policy

DEFAULT_SYSTEM_BIN_DIRS = ('/opt/homebrew/bin', '/usr/local/bin')
DEFAULT_CACHE_TTL = 60.0
DEFAULT_VERSION_TIMEOUT = 5.0

STATUS_SUPPORTED = 'supported'
STATUS_UNVERIFIED = 'unverified'
STATUS_NOT_INSTALLED = 'not_installed'

_VERSION_RE = re.compile(
    r'(?<![0-9A-Za-z])v?(\d+)\.(\d+)(?:\.(\d+))?(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?(?:\+[0-9A-Za-z.-]+)?'
)

_CLEAN_ENV_DROP_PREFIXES = ('CLAUDE_CODE_', 'CLAUDE_AGENT_SDK_', 'ANTIGRAVITY_', 'SESSION_BOARD_')
_CLEAN_ENV_DROP_EXACT = frozenset({
    'CLAUDECODE', 'CLAUDE_PID', 'BOARD_DATA_DIR', 'BOARD_PORT',
    'TATAI_DATA_DIR', 'TATAI_PORT', 'TATAI_STATUSLINE_DATA_DIR', 'PLUGIN_DATA', 'CODEX_THREAD_ID',
}) | identity.RUNNER_IDENTITY_ENV_KEYS


class SemVer:
    """Comparable semantic version (major.minor.patch[-prerelease])."""

    __slots__ = ('major', 'minor', 'patch', 'prerelease', 'text')

    def __init__(self, major, minor, patch=0, prerelease=(), text=None):
        self.major = int(major)
        self.minor = int(minor)
        self.patch = int(patch)
        self.prerelease = tuple(prerelease)
        if text is None:
            base = f'{self.major}.{self.minor}.{self.patch}'
            if self.prerelease:
                base += '-' + '.'.join(str(part) for part in self.prerelease)
            text = base
        self.text = text

    @property
    def core(self):
        return (self.major, self.minor, self.patch)

    def _cmp_key(self):
        # Final release (no prerelease) sorts after any prerelease of the same core.
        is_final = 1 if not self.prerelease else 0
        # SemVer 2.0.0 §11.4.3: numeric identifiers always have lower precedence than non-numeric.
        pre_key = tuple((0, part) if isinstance(part, int) else (1, str(part)) for part in self.prerelease)
        return (self.major, self.minor, self.patch, is_final, pre_key)

    def __eq__(self, other):
        if not isinstance(other, SemVer):
            return NotImplemented
        return self._cmp_key() == other._cmp_key()

    def __lt__(self, other):
        if not isinstance(other, SemVer):
            return NotImplemented
        return self._cmp_key() < other._cmp_key()

    def __le__(self, other):
        if not isinstance(other, SemVer):
            return NotImplemented
        return self._cmp_key() <= other._cmp_key()

    def __gt__(self, other):
        if not isinstance(other, SemVer):
            return NotImplemented
        return self._cmp_key() > other._cmp_key()

    def __ge__(self, other):
        if not isinstance(other, SemVer):
            return NotImplemented
        return self._cmp_key() >= other._cmp_key()

    def __hash__(self):
        return hash(self._cmp_key())

    def __repr__(self):
        return f'SemVer({self.text!r})'

    def __str__(self):
        return self.text


def parse_version(raw):
    """Extract the first SemVer-like token from a version string or CLI `--version` output."""
    if isinstance(raw, SemVer):
        return raw
    if not isinstance(raw, str) or not raw.strip():
        return None
    match = _VERSION_RE.search(raw)
    if not match:
        return None
    major = int(match.group(1))
    minor = int(match.group(2))
    patch = int(match.group(3)) if match.group(3) is not None else 0
    raw_pre = match.group(4)
    prerelease = ()
    if raw_pre:
        parts = []
        for token in raw_pre.split('.'):
            if token.isdigit():
                parts.append(int(token))
            else:
                parts.append(token)
        prerelease = tuple(parts)
    canonical = f'{major}.{minor}.{patch}' + (f'-{raw_pre}' if raw_pre else '')
    return SemVer(major, minor, patch, prerelease, text=canonical)


class VersionRange:
    """Verified inclusive-lower / exclusive-upper version range for a host component."""

    def __init__(self, *, min_version=None, max_exclusive=None, max_inclusive=None, verified_version=None):
        self.min_version = parse_version(min_version) if min_version is not None else None
        self.max_exclusive = parse_version(max_exclusive) if max_exclusive is not None else None
        self.max_inclusive = parse_version(max_inclusive) if max_inclusive is not None else None
        self.verified_version = str(verified_version) if verified_version else None

    @property
    def spec(self):
        parts = []
        if self.min_version is not None:
            parts.append(f'>= {self.min_version.text}')
        if self.max_exclusive is not None:
            parts.append(f'< {self.max_exclusive.text}')
        if self.max_inclusive is not None:
            parts.append(f'<= {self.max_inclusive.text}')
        return ', '.join(parts) if parts else None

    def contains(self, version):
        parsed = parse_version(version)
        if parsed is None:
            return False
        if self.min_version is not None and parsed < self.min_version:
            return False
        if self.max_exclusive is not None:
            if not self.max_exclusive.prerelease:
                if parsed.core >= self.max_exclusive.core:
                    return False
            elif parsed >= self.max_exclusive:
                return False
        if self.max_inclusive is not None and parsed > self.max_inclusive:
            return False
        return True

    def __repr__(self):
        return f'VersionRange({self.spec!r})'


def evaluate_version(installed, raw_version, version_range):
    """Evaluate a component's installation and version against its verified range."""
    if not installed:
        return {
            'installed': False,
            'version': None,
            'raw_version': None,
            'verified_range': version_range.spec if version_range else None,
            'verified_version': version_range.verified_version if version_range else None,
            'supported_status': STATUS_NOT_INSTALLED,
            'status_message': None,
        }
    clean_raw = None
    if isinstance(raw_version, str):
        first_line = next((line.strip() for line in raw_version.splitlines() if line.strip()), '')
        clean_raw = first_line[:160] if first_line else None
    parsed = parse_version(raw_version) if isinstance(raw_version, (str, SemVer)) else None
    if parsed is None:
        return {
            'installed': True,
            'version': None,
            'raw_version': clean_raw,
            'verified_range': version_range.spec if version_range else None,
            'verified_version': version_range.verified_version if version_range else None,
            'supported_status': STATUS_UNVERIFIED,
            'status_message': '当前版本未知，未经验证，可能不稳定',
        }
    if version_range is None:
        return {
            'installed': True,
            'version': parsed.text,
            'raw_version': clean_raw,
            'verified_range': None,
            'verified_version': None,
            'supported_status': STATUS_UNVERIFIED,
            'status_message': f'当前版本 {parsed.text} 未经验证，可能不稳定',
        }
    if version_range.contains(parsed):
        return {
            'installed': True,
            'version': parsed.text,
            'raw_version': clean_raw,
            'verified_range': version_range.spec,
            'verified_version': version_range.verified_version,
            'supported_status': STATUS_SUPPORTED,
            'status_message': None,
        }
    return {
        'installed': True,
        'version': parsed.text,
        'raw_version': clean_raw,
        'verified_range': version_range.spec,
        'verified_version': version_range.verified_version,
        'supported_status': STATUS_UNVERIFIED,
        'status_message': f'当前版本 {parsed.text} 未经验证，可能不稳定（已验证范围：{version_range.spec}）',
    }


def _is_executable(path):
    try:
        candidate = Path(path)
        return candidate.is_file() and os.access(candidate, os.X_OK)
    except OSError:
        return False


def _nvm_bin_dirs(home):
    """Return `~/.nvm/versions/node/*/bin` directories sorted newest SemVer first."""
    nvm_root = Path(home) / '.nvm' / 'versions' / 'node'
    try:
        entries = list(nvm_root.iterdir())
    except OSError:
        return []
    ranked = []
    for entry in entries:
        bin_dir = entry / 'bin'
        try:
            if not bin_dir.is_dir():
                continue
        except OSError:
            continue
        ver = parse_version(entry.name) or SemVer(0, 0, 0)
        ranked.append((ver, entry.name, bin_dir))
    ranked.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return [item[2] for item in ranked]


def _default_applications_dirs(home):
    return (Path('/Applications'), Path(home) / 'Applications')


def _system_bin_label(directory):
    norm = os.path.normpath(str(directory))
    if norm == '/opt/homebrew/bin':
        return 'homebrew'
    if norm == '/usr/local/bin':
        return 'usr_local'
    return 'system_bin'


def probe_cli_binary(
    binary_names,
    *,
    path=None,
    home=None,
    system_bin_dirs=None,
    applications_dirs=None,
    app_bundle_relpaths=(),
    extra_candidates=(),
    fallback_candidates=(),
):
    """Locate a host CLI executable without invoking a user login shell (D13).

    Search priority:
    1. Explicit `extra_candidates` (e.g. env overrides) as `(path, source)` pairs;
    2. Inherited `PATH` directories;
    3. Fixed system bin dirs (`/opt/homebrew/bin`, `/usr/local/bin`);
    4. Fixed user bin dirs (`~/.local/bin`, `~/.volta/bin`, `~/.asdf/shims`,
       newest `~/.nvm/versions/node/*/bin`);
    5. `.app` bundle internal binaries under `/Applications` and `~/Applications`
       and host-specific `fallback_candidates`.

    Returns `(absolute_path_str, source_label)` or `(None, None)`.
    """
    names = (binary_names,) if isinstance(binary_names, str) else tuple(binary_names)
    resolved_home = Path(home) if home is not None else Path.home()
    env_path = os.environ.get('PATH', '') if path is None else str(path)
    sys_dirs = DEFAULT_SYSTEM_BIN_DIRS if system_bin_dirs is None else tuple(system_bin_dirs)
    app_dirs = _default_applications_dirs(resolved_home) if applications_dirs is None else tuple(Path(d) for d in applications_dirs)

    # 1. Explicit high-priority candidates
    for candidate, label in extra_candidates:
        if candidate and _is_executable(candidate):
            return str(Path(candidate)), label

    seen_dirs = set()

    def _scan_dir(directory, label):
        if not directory:
            return None
        norm = os.path.normpath(str(directory))
        if norm in seen_dirs:
            return None
        seen_dirs.add(norm)
        base = Path(norm)
        for name in names:
            candidate = base / name
            if _is_executable(candidate):
                return str(candidate), label
        return None

    # 2. Inherited PATH
    for entry in env_path.split(os.pathsep):
        if not entry:
            continue
        found = _scan_dir(entry, 'path')
        if found:
            return found

    # 3. Fixed system bin dirs
    for entry in sys_dirs:
        found = _scan_dir(entry, _system_bin_label(entry))
        if found:
            return found

    # 4. Fixed user bin dirs + newest nvm Node version
    user_dirs = [
        (resolved_home / '.local' / 'bin', 'local_bin'),
        (resolved_home / '.volta' / 'bin', 'volta'),
        (resolved_home / '.asdf' / 'shims', 'asdf'),
    ]
    user_dirs.extend((nvm_dir, 'nvm') for nvm_dir in _nvm_bin_dirs(resolved_home))
    for directory, label in user_dirs:
        found = _scan_dir(directory, label)
        if found:
            return found

    # 5. App-bundle internal binaries & host-specific fallbacks
    for app_dir in app_dirs:
        for rel in app_bundle_relpaths:
            candidate = app_dir / rel
            if _is_executable(candidate):
                return str(candidate), 'app_bundle'
    for candidate, label in fallback_candidates:
        if candidate and _is_executable(candidate):
            return str(Path(candidate)), label

    return None, None


def read_app_bundle_info(bundle_path):
    """Read Info.plist metadata from a macOS `.app` bundle (pure stdlib, read-only)."""
    bundle = Path(bundle_path)
    if not bundle.is_dir():
        return None
    plist_path = bundle / 'Contents' / 'Info.plist'
    version = None
    bundle_id = None
    display_name = bundle.stem
    try:
        with plist_path.open('rb') as stream:
            info = plistlib.load(stream)
        if isinstance(info, dict):
            raw_ver = info.get('CFBundleShortVersionString') or info.get('CFBundleVersion')
            if isinstance(raw_ver, str) and raw_ver.strip():
                version = raw_ver.strip()
            raw_bid = info.get('CFBundleIdentifier')
            if isinstance(raw_bid, str) and raw_bid.strip():
                bundle_id = raw_bid.strip()
            raw_name = info.get('CFBundleDisplayName') or info.get('CFBundleName')
            if isinstance(raw_name, str) and raw_name.strip():
                display_name = raw_name.strip()
    except (OSError, plistlib.InvalidFileException, ValueError, KeyError, TypeError):
        pass
    return {
        'installed': True,
        'path': str(bundle),
        'app_name': bundle.name,
        'display_name': display_name,
        'bundle_id': bundle_id,
        'raw_version': version,
    }


def probe_app_bundle(bundle_names, *, applications_dirs=None, home=None):
    """Find the first installed macOS `.app` bundle among `bundle_names`."""
    names = (bundle_names,) if isinstance(bundle_names, str) else tuple(bundle_names)
    resolved_home = Path(home) if home is not None else Path.home()
    app_dirs = _default_applications_dirs(resolved_home) if applications_dirs is None else tuple(Path(d) for d in applications_dirs)
    for app_dir in app_dirs:
        for name in names:
            info = read_app_bundle_info(app_dir / name)
            if info is not None:
                return info
    return None


def _clean_probe_env():
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(_CLEAN_ENV_DROP_PREFIXES) and key not in _CLEAN_ENV_DROP_EXACT
    }
    env['PYTHONDONTWRITEBYTECODE'] = '1'
    return env


def default_command_runner(argv, timeout=DEFAULT_VERSION_TIMEOUT):
    """Run a host CLI probe command safely with cleaned environment and strict timeout."""
    return subprocess.run(
        list(argv),
        capture_output=True,
        text=True,
        timeout=timeout,
        env=_clean_probe_env(),
    )


def _normalize_runner_result(result):
    if isinstance(result, dict):
        return (
            int(result.get('returncode', 0)),
            str(result.get('stdout') or ''),
            str(result.get('stderr') or ''),
        )
    if isinstance(result, tuple) and len(result) == 3:
        return int(result[0]), str(result[1] or ''), str(result[2] or '')
    return (
        int(getattr(result, 'returncode', 0)),
        str(getattr(result, 'stdout', '') or ''),
        str(getattr(result, 'stderr', '') or ''),
    )


def query_cli_version(binary_path, *, args=('--version',), runner=None, timeout=DEFAULT_VERSION_TIMEOUT):
    """Execute `[binary_path, *args]` and return `(raw_output, error_str)`."""
    if not binary_path:
        return None, None
    run_fn = runner or default_command_runner
    try:
        result = run_fn([str(binary_path), *args], timeout=timeout)
        rc, stdout, stderr = _normalize_runner_result(result)
    except Exception as exc:
        return None, f'{type(exc).__name__}: {str(exc)[:200]}'
    combined = (stdout or '').strip() or (stderr or '').strip()
    if rc != 0 and not parse_version(combined):
        return combined or None, f'exit code {rc}: {(stderr or stdout or "").strip()[:200]}'
    return combined or None, None


def latest_install_report(reports_dir):
    """Read-only summary of the latest `report.json` under `reports_dir`."""
    root = Path(reports_dir)
    try:
        if not root.is_dir():
            return None
        dirs = [entry for entry in root.iterdir() if entry.is_dir()]
    except OSError:
        return None
    if not dirs:
        return None

    def _sort_key(entry):
        return (1, int(entry.name)) if entry.name.isdigit() else (0, entry.name)

    dirs.sort(key=_sort_key, reverse=True)
    for entry in dirs[:5]:
        report_file = entry / 'report.json'
        try:
            data = json.loads(report_file.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        return {
            'ok': bool(data.get('ok')),
            'version': data.get('version'),
            'error': data.get('error'),
            'report_id': entry.name,
            'mtime': report_file.stat().st_mtime if report_file.is_file() else None,
        }
    return None


def _normalize_model_entry(item, default_efforts=()):
    if not isinstance(item, dict):
        return None
    mid = item.get('id')
    if not isinstance(mid, str) or not mid.strip():
        return None
    name = item.get('name') or item.get('displayName') or mid
    raw_efforts = item.get('efforts')
    efforts = [e for e in raw_efforts if isinstance(e, str) and e] if isinstance(raw_efforts, (list, tuple)) else list(default_efforts)
    default_effort = item.get('default_effort') if isinstance(item.get('default_effort'), str) else None
    return {
        'id': mid.strip(),
        'name': str(name).strip() or mid.strip(),
        'efforts': efforts,
        'default_effort': default_effort,
    }


def load_cached_models(board_models=None, cache_path=None, builtin_models=(), default_efforts=()):
    """Prefer in-memory / disk dynamic model cache; fall back to host builtin table."""
    if isinstance(board_models, (list, tuple)) and board_models:
        normalized = [m for m in (_normalize_model_entry(x, default_efforts) for x in board_models) if m]
        if normalized:
            return normalized, 'dynamic'
    if cache_path is not None:
        try:
            raw = json.loads(Path(cache_path).read_text(encoding='utf-8'))
            items = raw.get('models') if isinstance(raw, dict) else raw
            if isinstance(items, list) and items:
                normalized = [m for m in (_normalize_model_entry(x, default_efforts) for x in items) if m]
                if normalized:
                    return normalized, 'dynamic'
        except (OSError, ValueError, TypeError):
            pass
    fallback = [m for m in (_normalize_model_entry(x, default_efforts) for x in builtin_models) if m]
    return fallback, ('builtin' if fallback else 'none')


def aggregate_supported_status(components):
    """Aggregate per-endpoint/component statuses into a host-level `(status, message)`."""
    statuses = [comp.get('supported_status') for comp in components if isinstance(comp, dict)]
    if not statuses or all(s == STATUS_NOT_INSTALLED for s in statuses):
        return STATUS_NOT_INSTALLED, None
    messages = [
        comp['status_message']
        for comp in components
        if isinstance(comp, dict) and comp.get('supported_status') == STATUS_UNVERIFIED and comp.get('status_message')
    ]
    if any(s == STATUS_UNVERIFIED for s in statuses):
        deduped = list(dict.fromkeys(messages))
        return STATUS_UNVERIFIED, '；'.join(deduped) if deduped else '当前版本未经验证，可能不稳定'
    return STATUS_SUPPORTED, None


def build_endpoint_capabilities(
    *,
    endpoint,
    host,
    display_name,
    permission_tiers,
    supports_followup,
    supports_new_session,
    supports_stop,
    supports_model_switch,
    supports_effort_switch,
    supports_question_card,
    supports_direct_app,
    models=(),
    efforts=(),
    models_source='none',
    notes=None,
):
    """Build a canonical endpoint capability record aligned with D7 and model.ENDPOINTS."""
    if endpoint not in approval_model.ENDPOINTS:
        raise ValueError(f'unknown endpoint: {endpoint}')
    tiers = tuple(permission_tiers)
    supports_approval = any(t in approval_policy.TIERS for t in tiers)
    default_tier = approval_policy.ASK if approval_policy.ASK in tiers else (tiers[0] if tiers else approval_policy.HOST)
    return {
        'endpoint': endpoint,
        'host': host,
        'display_name': display_name,
        'permission_tiers': list(tiers),
        'default_permission_tier': default_tier,
        'supports_approval': supports_approval,
        'supports_followup': bool(supports_followup),
        'supports_new_session': bool(supports_new_session),
        'supports_stop': bool(supports_stop),
        'supports_model_switch': bool(supports_model_switch),
        'supports_effort_switch': bool(supports_effort_switch),
        'supports_question_card': bool(supports_question_card),
        'supports_direct_app': bool(supports_direct_app),
        'models': copy.deepcopy(list(models)),
        'efforts': list(efforts),
        'models_source': models_source,
        'notes': notes,
    }


class HostAdapter:
    """Base class for the four host adapters (Codex, Claude, Antigravity, TRAE)."""

    host_id = ''
    display_name = ''
    endpoints = ()
    ENDPOINT_PERMISSION_TIERS = {}
    cli_binaries = ()
    app_bundles = ()
    app_bundle_cli_relpaths = ()
    version_ranges = {}

    def allowed_permission_tiers(self, endpoint):
        tiers = self.ENDPOINT_PERMISSION_TIERS.get(endpoint)
        return tuple(tiers) if tiers is not None else None

    def __init__(
        self,
        *,
        runner=None,
        home=None,
        path=None,
        applications_dirs=None,
        system_bin_dirs=None,
        cache_ttl=DEFAULT_CACHE_TTL,
    ):
        self._default_runner = runner
        self._default_home = home
        self._default_path = path
        self._default_applications_dirs = applications_dirs
        self._default_system_bin_dirs = system_bin_dirs
        self._cache_ttl = float(cache_ttl)
        self._cache_lock = threading.Lock()
        self._cached_detection = None
        self._cached_at = 0.0
        self._cached_cli_path = None
        self._cached_cli_at = 0.0

    def clear_cache(self):
        with self._cache_lock:
            self._cached_detection = None
            self._cached_at = 0.0
            self._cached_cli_path = None
            self._cached_cli_at = 0.0
            self._cached_installed = None
            self._cached_installed_at = 0.0

    def _extra_cli_candidates(self, *, home, applications_dirs):
        return ()

    def _fallback_cli_candidates(self, *, home, applications_dirs):
        return ()

    def _resolve_params(self, *, runner=None, home=None, path=None, applications_dirs=None, system_bin_dirs=None):
        overrides = any(x is not None for x in (runner, home, path, applications_dirs, system_bin_dirs))
        return (
            overrides,
            runner if runner is not None else self._default_runner,
            home if home is not None else self._default_home,
            path if path is not None else self._default_path,
            applications_dirs if applications_dirs is not None else self._default_applications_dirs,
            system_bin_dirs if system_bin_dirs is not None else self._default_system_bin_dirs,
        )

    def resolve_cli(self, *, refresh=False, home=None, path=None, applications_dirs=None, system_bin_dirs=None):
        """Return the absolute path to this host's CLI executable, or None."""
        overrides, _runner, eff_home, eff_path, eff_apps, eff_sys = self._resolve_params(
            home=home, path=path, applications_dirs=applications_dirs, system_bin_dirs=system_bin_dirs
        )
        now = time.monotonic()
        if not overrides and not refresh:
            with self._cache_lock:
                if self._cached_cli_at and (now - self._cached_cli_at) < self._cache_ttl:
                    return self._cached_cli_path
        resolved_home = Path(eff_home) if eff_home is not None else Path.home()
        eff_app_dirs = _default_applications_dirs(resolved_home) if eff_apps is None else tuple(Path(d) for d in eff_apps)
        binary, _source = probe_cli_binary(
            self.cli_binaries,
            path=eff_path,
            home=resolved_home,
            system_bin_dirs=eff_sys,
            applications_dirs=eff_app_dirs,
            app_bundle_relpaths=self.app_bundle_cli_relpaths,
            extra_candidates=self._extra_cli_candidates(home=resolved_home, applications_dirs=eff_app_dirs),
            fallback_candidates=self._fallback_cli_candidates(home=resolved_home, applications_dirs=eff_app_dirs),
        )
        if not overrides:
            with self._cache_lock:
                self._cached_cli_path = binary
                self._cached_cli_at = now
        return binary

    def is_installed(
        self,
        *,
        home=None,
        path=None,
        applications_dirs=None,
        system_bin_dirs=None,
    ):
        """Pure-filesystem check whether either the CLI binary or desktop App bundle exists (no subprocesses)."""
        overrides, _eff_runner, eff_home, eff_path, eff_apps, eff_sys = self._resolve_params(
            home=home,
            path=path,
            applications_dirs=applications_dirs,
            system_bin_dirs=system_bin_dirs,
        )
        now = time.monotonic()
        if not overrides:
            with self._cache_lock:
                if self._cached_detection is not None and (now - self._cached_at) < self._cache_ttl:
                    return bool(self._cached_detection.get('installed'))
                cached_inst = getattr(self, '_cached_installed', None)
                cached_inst_at = getattr(self, '_cached_installed_at', 0.0)
                if cached_inst is not None and (now - cached_inst_at) < 30.0:
                    return bool(cached_inst)
        resolved_home = Path(eff_home) if eff_home is not None else Path.home()
        eff_app_dirs = _default_applications_dirs(resolved_home) if eff_apps is None else tuple(Path(d) for d in eff_apps)
        app_found = probe_app_bundle(self.app_bundles, applications_dirs=eff_app_dirs, home=resolved_home) if self.app_bundles else None
        if app_found is not None:
            installed = True
        else:
            cli_path, _cli_source = probe_cli_binary(
                self.cli_binaries,
                path=eff_path,
                home=resolved_home,
                system_bin_dirs=eff_sys,
                applications_dirs=eff_app_dirs,
                app_bundle_relpaths=self.app_bundle_cli_relpaths,
                extra_candidates=self._extra_cli_candidates(home=resolved_home, applications_dirs=eff_app_dirs),
                fallback_candidates=self._fallback_cli_candidates(home=resolved_home, applications_dirs=eff_app_dirs),
            )
            installed = bool(cli_path)
        if not overrides:
            with self._cache_lock:
                self._cached_installed = installed
                self._cached_installed_at = now
        return installed

    def _detect_uncached(self, *, runner, home, path, applications_dirs, system_bin_dirs, data_dir=None):
        resolved_home = Path(home) if home is not None else Path.home()
        eff_app_dirs = _default_applications_dirs(resolved_home) if applications_dirs is None else tuple(Path(d) for d in applications_dirs)
        cli_path, cli_source = probe_cli_binary(
            self.cli_binaries,
            path=path,
            home=resolved_home,
            system_bin_dirs=system_bin_dirs,
            applications_dirs=eff_app_dirs,
            app_bundle_relpaths=self.app_bundle_cli_relpaths,
            extra_candidates=self._extra_cli_candidates(home=resolved_home, applications_dirs=eff_app_dirs),
            fallback_candidates=self._fallback_cli_candidates(home=resolved_home, applications_dirs=eff_app_dirs),
        )
        cli_raw_ver, cli_err = query_cli_version(cli_path, runner=runner) if cli_path else (None, None)
        cli_range = self.version_ranges.get(self._cli_endpoint()) if self._cli_endpoint() else None
        cli_eval = evaluate_version(bool(cli_path), cli_raw_ver, cli_range)
        cli_info = {
            **cli_eval,
            'path': cli_path,
            'source': cli_source,
            'error': cli_err,
        }

        app_raw = probe_app_bundle(self.app_bundles, applications_dirs=eff_app_dirs, home=resolved_home) if self.app_bundles else None
        app_range = self.version_ranges.get(self._app_endpoint()) if self._app_endpoint() else None
        app_eval = evaluate_version(app_raw is not None, app_raw.get('raw_version') if app_raw else None, app_range)
        app_info = {
            **app_eval,
            'path': app_raw.get('path') if app_raw else None,
            'app_name': app_raw.get('app_name') if app_raw else None,
            'bundle_id': app_raw.get('bundle_id') if app_raw else None,
        }

        endpoints_info = self._endpoint_detections(cli_info, app_info)
        host_status, host_msg = aggregate_supported_status(list(endpoints_info.values()))
        return {
            'host': self.host_id,
            'display_name': self.display_name,
            'installed': bool(cli_info['installed'] or app_info['installed']),
            'supported_status': host_status,
            'status_message': host_msg,
            'checked_at': time.time(),
            'cli': cli_info,
            'app': app_info,
            'endpoints': endpoints_info,
        }

    def _cli_endpoint(self):
        return next((ep for ep in self.endpoints if ep.endswith('_cli')), None)

    def _app_endpoint(self):
        return next((ep for ep in self.endpoints if ep.endswith('_app') or ep == 'trae'), None)

    def _endpoint_detections(self, cli_info, app_info):
        result = {}
        for ep in self.endpoints:
            if ep.endswith('_cli'):
                result[ep] = dict(cli_info, endpoint=ep)
            else:
                result[ep] = dict(app_info, endpoint=ep)
        return result

    def detect(
        self,
        *,
        refresh=False,
        runner=None,
        home=None,
        path=None,
        applications_dirs=None,
        system_bin_dirs=None,
        data_dir=None,
    ):
        """Probe CLI & desktop App installation, versions and verified ranges (cached)."""
        overrides, eff_runner, eff_home, eff_path, eff_apps, eff_sys = self._resolve_params(
            runner=runner,
            home=home,
            path=path,
            applications_dirs=applications_dirs,
            system_bin_dirs=system_bin_dirs,
        )
        now = time.monotonic()
        if not overrides and not refresh:
            with self._cache_lock:
                if self._cached_detection is not None and (now - self._cached_at) < self._cache_ttl:
                    return copy.deepcopy(self._cached_detection)
        result = self._detect_uncached(
            runner=eff_runner,
            home=eff_home,
            path=eff_path,
            applications_dirs=eff_apps,
            system_bin_dirs=eff_sys,
            data_dir=data_dir,
        )
        if not overrides:
            with self._cache_lock:
                self._cached_detection = copy.deepcopy(result)
                self._cached_at = now
                self._cached_cli_path = result['cli'].get('path')
                self._cached_cli_at = now
        return result

    def cached_detection(self):
        """Return the last cached detection snapshot (or a placeholder) without probing."""
        with self._cache_lock:
            if self._cached_detection is not None:
                return copy.deepcopy(self._cached_detection)
        endpoints_info = {}
        for ep in self.endpoints:
            vrange = self.version_ranges.get(ep)
            endpoints_info[ep] = {
                'endpoint': ep,
                'installed': False,
                'path': None,
                'version': None,
                'raw_version': None,
                'verified_range': vrange.spec if vrange else None,
                'verified_version': vrange.verified_version if vrange else None,
                'supported_status': STATUS_NOT_INSTALLED,
                'status_message': None,
            }
        return {
            'host': self.host_id,
            'display_name': self.display_name,
            'installed': False,
            'supported_status': STATUS_NOT_INSTALLED,
            'status_message': None,
            'checked_at': None,
            'probed': False,
            'cli': {'installed': False, 'path': None, 'source': None, 'version': None, 'supported_status': STATUS_NOT_INSTALLED, 'status_message': None},
            'app': {'installed': False, 'path': None, 'version': None, 'supported_status': STATUS_NOT_INSTALLED, 'status_message': None},
            'endpoints': endpoints_info,
        }

    def hook_status(self, *, data_dir=None, home=None, board=None):
        raise NotImplementedError

    def capabilities(self, *, board=None, data_dir=None):
        raise NotImplementedError

    def classify_origin(self, task, **hints):
        raise NotImplementedError

    def terminal_resume_command(self, task, active_id=None):
        return None

    def list_sessions(self, board):
        with board.lock:
            return [
                dict(task)
                for task in board.sessions.values()
                if (task.get('provider') or 'codex') == self.host_id
            ]

    def read_messages(self, board, session_id):
        raise NotImplementedError

    def install_hooks(self, *, data_dir=None, **kwargs):
        raise NotImplementedError(f'{self.host_id}: hook installation is managed by the host integration lifecycle')

    def uninstall_hooks(self, *, data_dir=None, **kwargs):
        raise NotImplementedError(f'{self.host_id}: hook uninstallation is managed by the host integration lifecycle')

    def start_turn(self, board, session_id, *, prompt, model=None, effort=None, permission_mode=None, **kwargs):
        raise NotImplementedError(f'{self.host_id}: unified permission-aware start_turn is wired in M2-2')

    def interrupt(self, board, session_id, **kwargs):
        raise NotImplementedError(f'{self.host_id}: unified interrupt is wired in M2-2')
