"""Rename switch (SessionBoard -> Tatai / 塔台), atomic user data migration, and lossless rollback (M4-7).

Implements docs/product-release-plan.md section 5.1, docs/execution/decisions.md D2 & D11,
and docs/design/macos-app.md section 8.4.

Safety invariants:
- NEVER modifies the active repository unless explicitly targeted via `repo_root`.
- `apply_identity_profile` performs exact targeted value substitution on `tatai/identity.py`,
  `macos/Sources/TataiKit/Identity.swift`, and (when present) plugin hook clients, keeping
  `'tatai' <-> 'legacy'` 100% byte-for-byte reversible and cross-checked between Python and Swift.
- `migrate_user_data_to_tatai` runs pre-flight idle checks, checkpoints SQLite WAL files
  (`PRAGMA wal_checkpoint(TRUNCATE)`), preserves `0700` directory and `0600` sensitive file modes,
  rewrites absolute path prefixes in `runtime-location.json` and `runtime/interpreter`, never
  deletes `old_data_dir`, and records a full manifest for `rollback_user_data_to_legacy`.

Python 3.9+ standard library only.
"""
import errno
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
from urllib.parse import quote
import uuid

sys.dont_write_bytecode = True

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SCRIPTS_DIR = _REPO_ROOT / 'scripts'
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import project_install as install  # noqa: E402
import service_control as control  # noqa: E402


class RenameSwitchError(RuntimeError):
    """Raised when identity switching, user data migration, or rollback fails."""


# Canonical production target identity constants (D2 / M4-7).
TATAI_TARGET_IDENTITY = {
    'BUNDLE_NAME': 'Tatai',
    'PRODUCT_NAME': '塔台',
    'ENGLISH_NAME': 'Tatai',
    'PAGE_TITLE': '塔台 · AI 会话看板',
    'ANTIGRAVITY_SIDECAR_TITLE': '塔台 App Bridge',
    'SERVICE': 'tatai',
    'BUNDLE_IDENTIFIER': 'net.jofun.tatai',
    'LAUNCHD_LABEL': 'net.jofun.tatai',
    'TUNNEL_LAUNCHD_LABEL': 'net.jofun.tatai.tunnel',
    'DEFAULT_PORT': 50544,
    'GATEWAY_PORT': 50543,
    'TUNNEL_PORT': 50542,
    'DATA_DIR': '~/Library/Application Support/Tatai',
    'DATA_DIR_PARENT': 'Library/Application Support',
    'DATA_DIR_NAME': 'Tatai',
    'ENV_DATA_DIR': 'TATAI_DATA_DIR',
    'ENV_PORT': 'TATAI_PORT',
    'ENV_OBSERVED_SINCE': 'TATAI_OBSERVED_SINCE',
    'ENV_STATUSLINE_DATA_DIR': 'TATAI_STATUSLINE_DATA_DIR',
    'ENV_CLI_RUNNER': 'TATAI_CLI_RUNNER',
    'ENV_CLI_PROVIDER': 'TATAI_CLI_PROVIDER',
    'ENV_ROOT_SESSION': 'TATAI_ROOT_SESSION',
    'ENV_AGY_LAUNCH_ID': 'TATAI_AGY_LAUNCH_ID',
    'ENV_GATEWAY_HOST': 'TATAI_GATEWAY_HOST',
    'ENV_GATEWAY_PORT': 'TATAI_GATEWAY_PORT',
    'ENV_TUNNEL_PORT': 'TATAI_TUNNEL_PORT',
    'ENV_LOCAL_ORIGIN': 'TATAI_LOCAL_ORIGIN',
    'ENV_PUBLIC_ORIGINS': 'TATAI_PUBLIC_ORIGINS',
    'ENV_BASE_PATH': 'TATAI_BASE_PATH',
    'ENV_TOKEN_HASH_FILE': 'TATAI_TOKEN_HASH_FILE',
    'ENV_AUTH_ENFORCE': 'TATAI_AUTH_ENFORCE',
    'COOKIE_SESSION': 'tatai_auth',
    'CODEX_PLUGIN': 'tatai',
    'CODEX_MARKETPLACE': 'personal',
    'CLAUDE_PLUGIN': 'tatai-claude',
    'CLAUDE_MARKETPLACE': 'tatai-local',
    'CLAUDE_PLUGIN_ID': 'tatai-claude@tatai-local',
    'ANTIGRAVITY_PLUGIN': 'tatai-antigravity',
    'ANTIGRAVITY_SIDECAR': 'app_bridge',
    'ANTIGRAVITY_SIDECAR_ID': 'tatai-antigravity/app_bridge',
    'TRAE_SOCKET_PREFIX': 'tatai-trae-',
    'LOGO_BUNDLE_ID': 'net.jofun.tatai.antigravity.logo',
}

# Pre-switch SessionBoard identity constants (matches current tatai/identity.py & Identity.swift).
LEGACY_IDENTITY = {
    'BUNDLE_NAME': 'SessionBoard',
    'PRODUCT_NAME': 'SessionBoard',
    'ENGLISH_NAME': 'SessionBoard',
    'PAGE_TITLE': 'AI SessionBoard',
    'ANTIGRAVITY_SIDECAR_TITLE': 'SessionBoard App Bridge',
    'SERVICE': 'session-board',
    'BUNDLE_IDENTIFIER': 'net.jofun.tatai',
    'LAUNCHD_LABEL': 'com.codex.session-board-ui',
    'TUNNEL_LAUNCHD_LABEL': 'com.codex.session-board-tunnel',
    'DEFAULT_PORT': 50544,
    'GATEWAY_PORT': 50543,
    'TUNNEL_PORT': 50542,
    'DATA_DIR': '~/.codex/session-board-ui',
    'DATA_DIR_PARENT': '.codex',
    'DATA_DIR_NAME': 'session-board-ui',
    'ENV_DATA_DIR': 'BOARD_DATA_DIR',
    'ENV_PORT': 'BOARD_PORT',
    'ENV_OBSERVED_SINCE': 'BOARD_OBSERVED_SINCE',
    'ENV_STATUSLINE_DATA_DIR': 'SESSION_BOARD_DATA_DIR',
    'ENV_CLI_RUNNER': 'SESSION_BOARD_CLI_RUNNER',
    'ENV_CLI_PROVIDER': 'SESSION_BOARD_CLI_PROVIDER',
    'ENV_ROOT_SESSION': 'SESSION_BOARD_ROOT_SESSION',
    'ENV_AGY_LAUNCH_ID': 'SESSION_BOARD_AGY_LAUNCH_ID',
    'ENV_GATEWAY_HOST': 'BOARD_GATEWAY_HOST',
    'ENV_GATEWAY_PORT': 'BOARD_GATEWAY_PORT',
    'ENV_TUNNEL_PORT': 'BOARD_TUNNEL_PORT',
    'ENV_LOCAL_ORIGIN': 'BOARD_LOCAL_ORIGIN',
    'ENV_PUBLIC_ORIGINS': 'BOARD_PUBLIC_ORIGINS',
    'ENV_BASE_PATH': 'BOARD_BASE_PATH',
    'ENV_TOKEN_HASH_FILE': 'BOARD_TOKEN_HASH_FILE',
    'ENV_AUTH_ENFORCE': 'BOARD_AUTH_ENFORCE',
    'COOKIE_SESSION': 'session_board_auth',
    'CODEX_PLUGIN': 'session-board',
    'CODEX_MARKETPLACE': 'personal',
    'CLAUDE_PLUGIN': 'session-board-claude',
    'CLAUDE_MARKETPLACE': 'session-board-local',
    'CLAUDE_PLUGIN_ID': 'session-board-claude@session-board-local',
    'ANTIGRAVITY_PLUGIN': 'session-board-antigravity',
    'ANTIGRAVITY_SIDECAR': 'app_bridge',
    'ANTIGRAVITY_SIDECAR_ID': 'session-board-antigravity/app_bridge',
    'TRAE_SOCKET_PREFIX': 'session-board-trae-',
    'LOGO_BUNDLE_ID': 'session-board.antigravity.logo',
}

# Canonical Tower release target identity constants.
TOWER_TARGET_IDENTITY = {
    'BUNDLE_NAME': 'Tower',
    'PRODUCT_NAME': 'Tower',
    'ENGLISH_NAME': 'Tower',
    'PAGE_TITLE': 'Tower',
    'ANTIGRAVITY_SIDECAR_TITLE': 'Tower App Bridge',
    'SERVICE': 'tower',
    'BUNDLE_IDENTIFIER': 'net.jofun.tower',
    'LAUNCHD_LABEL': 'net.jofun.tower',
    'TUNNEL_LAUNCHD_LABEL': 'net.jofun.tower.tunnel',
    'DEFAULT_PORT': 50544,
    'GATEWAY_PORT': 50543,
    'TUNNEL_PORT': 50542,
    'DATA_DIR': '~/Library/Application Support/Tower',
    'DATA_DIR_PARENT': 'Library/Application Support',
    'DATA_DIR_NAME': 'Tower',
    'ENV_DATA_DIR': 'TOWER_DATA_DIR',
    'ENV_PORT': 'TOWER_PORT',
    'ENV_OBSERVED_SINCE': 'TOWER_OBSERVED_SINCE',
    'ENV_STATUSLINE_DATA_DIR': 'TOWER_STATUSLINE_DATA_DIR',
    'ENV_CLI_RUNNER': 'TOWER_CLI_RUNNER',
    'ENV_CLI_PROVIDER': 'TOWER_CLI_PROVIDER',
    'ENV_ROOT_SESSION': 'TOWER_ROOT_SESSION',
    'ENV_AGY_LAUNCH_ID': 'TOWER_AGY_LAUNCH_ID',
    'ENV_GATEWAY_HOST': 'TOWER_GATEWAY_HOST',
    'ENV_GATEWAY_PORT': 'TOWER_GATEWAY_PORT',
    'ENV_TUNNEL_PORT': 'TOWER_TUNNEL_PORT',
    'ENV_LOCAL_ORIGIN': 'TOWER_LOCAL_ORIGIN',
    'ENV_PUBLIC_ORIGINS': 'TOWER_PUBLIC_ORIGINS',
    'ENV_BASE_PATH': 'TOWER_BASE_PATH',
    'ENV_TOKEN_HASH_FILE': 'TOWER_TOKEN_HASH_FILE',
    'ENV_AUTH_ENFORCE': 'TOWER_AUTH_ENFORCE',
    'COOKIE_SESSION': 'tower_auth',
    'CODEX_PLUGIN': 'tower',
    'CODEX_MARKETPLACE': 'personal',
    'CLAUDE_PLUGIN': 'tower-claude',
    'CLAUDE_MARKETPLACE': 'tower-local',
    'CLAUDE_PLUGIN_ID': 'tower-claude@tower-local',
    'ANTIGRAVITY_PLUGIN': 'tower-antigravity',
    'ANTIGRAVITY_SIDECAR': 'app_bridge',
    'ANTIGRAVITY_SIDECAR_ID': 'tower-antigravity/app_bridge',
    'TRAE_SOCKET_PREFIX': 'tower-trae-',
    'LOGO_BUNDLE_ID': 'net.jofun.tower.antigravity.logo',
}

IDENTITY_PROFILES = {
    'tower': TOWER_TARGET_IDENTITY,
    'tatai': TATAI_TARGET_IDENTITY,
    'legacy': LEGACY_IDENTITY,
}

# Python constants written in `tatai/identity.py` (strictly matching existing module keys).
_PYTHON_IDENTITY_KEYS = (
    'BUNDLE_NAME',
    'PRODUCT_NAME',
    'PAGE_TITLE',
    'ANTIGRAVITY_SIDECAR_TITLE',
    'SERVICE',
    'LAUNCHD_LABEL',
    'TUNNEL_LAUNCHD_LABEL',
    'DEFAULT_PORT',
    'GATEWAY_PORT',
    'TUNNEL_PORT',
    'DATA_DIR_PARENT',
    'DATA_DIR_NAME',
    'ENV_DATA_DIR',
    'ENV_PORT',
    'ENV_OBSERVED_SINCE',
    'ENV_STATUSLINE_DATA_DIR',
    'ENV_CLI_RUNNER',
    'ENV_CLI_PROVIDER',
    'ENV_ROOT_SESSION',
    'ENV_AGY_LAUNCH_ID',
    'ENV_GATEWAY_HOST',
    'ENV_GATEWAY_PORT',
    'ENV_TUNNEL_PORT',
    'ENV_LOCAL_ORIGIN',
    'ENV_PUBLIC_ORIGINS',
    'ENV_BASE_PATH',
    'ENV_TOKEN_HASH_FILE',
    'ENV_AUTH_ENFORCE',
    'COOKIE_SESSION',
    'CODEX_PLUGIN',
    'CODEX_MARKETPLACE',
    'CLAUDE_PLUGIN',
    'CLAUDE_MARKETPLACE',
    'ANTIGRAVITY_PLUGIN',
    'ANTIGRAVITY_SIDECAR',
    'ANTIGRAVITY_SIDECAR_ID',
    'TRAE_SOCKET_PREFIX',
    'LOGO_BUNDLE_ID',
)

_READ_SESSION_SCRIPT = 'scripts/read_session.py'
_TOWER_SCHEDULE_SCRIPT = 'scripts/tower_schedule.py'

# Top-level runtime helper scripts carrying default data directory / env var constants.
_TOP_LEVEL_SCRIPT_PATHS = (
    'scripts/run-python.sh',
    'scripts/trae_hook_client.py',
    _READ_SESSION_SCRIPT,
    _TOWER_SCHEDULE_SCRIPT,
)

# Relative paths of legacy plugin hook clients (kept for callers/tests inspecting legacy layout).
_PLUGIN_HOOK_CLIENT_PATHS = (
    'plugins/session-board/scripts/hook_client.py',
    'plugins/session-board/scripts/relay_launcher.py',
    'plugins/session-board/scripts/run-python.sh',
    'plugins/session-board/.mcp.json',
    'plugins/session-board-claude/scripts/claude_hook_client.py',
    'plugins/session-board-claude/scripts/run-python.sh',
    'plugins/session-board-antigravity/scripts/antigravity_hook_client.py',
    'plugins/session-board-antigravity/scripts/tower_mcp_shim.py',
    'plugins/session-board-antigravity/scripts/run-python.sh',
    'plugins/session-board-antigravity/sidecars/app_bridge/bridge_client.py',
)

def _plugin_dir_specs_for_target(target_spec):
    return (
        {
            'legacy_dir': LEGACY_IDENTITY['CODEX_PLUGIN'],
            'target_dir': target_spec['CODEX_PLUGIN'],
            'client_files': (
                'scripts/hook_client.py',
                'scripts/relay_launcher.py',
                'scripts/run-python.sh',
                _READ_SESSION_SCRIPT,
                _TOWER_SCHEDULE_SCRIPT,
                '.mcp.json',
            ),
            'manifest_rewrites': (
                (
                    '.codex-plugin/plugin.json',
                    (
                        ('"name": "session-board"', f'"name": "{target_spec["CODEX_PLUGIN"]}"'),
                        ('"displayName": "独立会话看板"', f'"displayName": "{target_spec["PRODUCT_NAME"]}"'),
                    ),
                ),
            ),
        },
        {
            'legacy_dir': LEGACY_IDENTITY['CLAUDE_PLUGIN'],
            'target_dir': target_spec['CLAUDE_PLUGIN'],
            'client_files': (
                'scripts/claude_hook_client.py',
                'scripts/run-python.sh',
                _READ_SESSION_SCRIPT,
                _TOWER_SCHEDULE_SCRIPT,
            ),
            'manifest_rewrites': (
                (
                    '.claude-plugin/plugin.json',
                    (
                        ('"name": "session-board-claude"', f'"name": "{target_spec["CLAUDE_PLUGIN"]}"'),
                    ),
                ),
            ),
        },
        {
            'legacy_dir': LEGACY_IDENTITY['ANTIGRAVITY_PLUGIN'],
            'target_dir': target_spec['ANTIGRAVITY_PLUGIN'],
            'client_files': (
                'scripts/antigravity_hook_client.py',
                'scripts/tower_mcp_shim.py',
                'scripts/run-python.sh',
                _READ_SESSION_SCRIPT,
                _TOWER_SCHEDULE_SCRIPT,
                'sidecars/app_bridge/bridge_client.py',
            ),
            'manifest_rewrites': (
                (
                    'plugin.json',
                    (
                        ('"name": "session-board-antigravity"', f'"name": "{target_spec["ANTIGRAVITY_PLUGIN"]}"'),
                        ('"displayName": "SessionBoard Antigravity"', f'"displayName": "{target_spec["PRODUCT_NAME"]} Antigravity"'),
                    ),
                ),
                (
                    'hooks.json',
                    (
                        ('__HOOKS_TOP_KEY__', None),
                    ),
                ),
                (
                    'sidecars/app_bridge/sidecar.json',
                    (
                        ('"display_name": "SessionBoard App Bridge"', f'"display_name": "{target_spec["ANTIGRAVITY_SIDECAR_TITLE"]}"'),
                    ),
                ),
            ),
        },
    )


# Backwards-compatible default spec tuple for 'tatai' callers.
_PLUGIN_DIR_SPECS = tuple(
    {**item, 'tatai_dir': item['target_dir']}
    for item in _plugin_dir_specs_for_target(TATAI_TARGET_IDENTITY)
)

# SQLite databases migrated via WAL checkpoint + integrity check.
_SQLITE_FILENAMES = ('board-state.sqlite3', 'session-hosts.sqlite3')

# Sensitive directories whose contents must keep 0700 dirs and 0600 files.
_SENSITIVE_DIRS = ('relay', 'remote')

# Data/runtime directories migrated verbatim (with 0700 dirs and preserved exec bit / 0600).
_DATA_DIRS = ('uploads', 'handoffs', 'inline-images', 'host-icons', 'runtime', 'trae')

# Files in old_data_dir that must never be copied into new_data_dir.
_SKIP_ROOT_FILES = frozenset({
    '.migrated-to-tatai.json',
    'menubar.lock',
    'service-control.lock',
    'service-disabled.json',
    'remote-personal-url',
    'remote-access-token',
    'remote-access.sha256',
    'tunnel-remote-port',
    'tunnel-ed25519',
    'tunnel-ed25519.pub',
})

_MIGRATION_MARKER = '.migrated-to-tatai.json'

_PY_ASSIGN_RE = re.compile(r"^([A-Z_]+)\s*=\s*(?:'([^']*)'|(\d+))(.*)$", re.MULTILINE)
_SWIFT_FIELD_STR_RE = re.compile(r'^(\s*)([a-zA-Z0-9_]+):\s*"([^"]*)"(,?)$', re.MULTILINE)
_SWIFT_FIELD_INT_RE = re.compile(r'^(\s*)([a-zA-Z0-9_]+):\s*(\d+)(,?)$', re.MULTILINE)
_SWIFT_FIELD_LIST_RE = re.compile(r'^(\s*)([a-zA-Z0-9_]+):\s*\[([^\]]*)\](,?)$', re.MULTILINE)


def _swift_values_for_profile(spec):
    return {
        'appName': spec['BUNDLE_NAME'],
        'displayName': spec['PRODUCT_NAME'],
        'bundleIdentifier': spec['BUNDLE_IDENTIFIER'],
        'serviceName': spec['SERVICE'],
        'dataDirectoryRelativePath': f"{spec['DATA_DIR_PARENT']}/{spec['DATA_DIR_NAME']}",
        'defaultPort': int(spec['DEFAULT_PORT']),
        'protectedPorts': [int(spec['TUNNEL_PORT']), int(spec['GATEWAY_PORT']), int(spec['DEFAULT_PORT'])],
        'legacyLaunchdLabel': spec['LAUNCHD_LABEL'],
        'dataDirectoryEnvironmentVariable': spec['ENV_DATA_DIR'],
        'portEnvironmentVariable': spec['ENV_PORT'],
    }


def parse_python_identity(identity_py_path):
    """Parse `NAME = 'value'` and `NAME = 123` assignments from `tatai/identity.py`."""
    path = Path(identity_py_path)
    if not path.is_file() or path.is_symlink():
        raise RenameSwitchError('Missing or invalid identity.py: ' + str(path))
    source = path.read_text(encoding='utf-8')
    values = {}
    for match in _PY_ASSIGN_RE.finditer(source):
        name, str_val, int_val, _ = match.groups()
        values[name] = int(int_val) if int_val is not None else str_val
    return values


def parse_swift_identity(identity_swift_path):
    """Parse `AppIdentity.current = AppIdentity(...)` fields from `Identity.swift`."""
    path = Path(identity_swift_path)
    if not path.is_file() or path.is_symlink():
        raise RenameSwitchError('Missing or invalid Identity.swift: ' + str(path))
    source = path.read_text(encoding='utf-8')
    anchor = 'public static let current = AppIdentity('
    start = source.find(anchor)
    if start < 0:
        raise RenameSwitchError('Could not locate AppIdentity.current in ' + str(path))
    end = source.find('\n    )', start)
    if end < 0:
        raise RenameSwitchError('Could not locate end of AppIdentity.current in ' + str(path))
    block = source[start:end + 6]

    values = {}
    for match in _SWIFT_FIELD_STR_RE.finditer(block):
        values[match.group(2)] = match.group(3)
    for match in _SWIFT_FIELD_INT_RE.finditer(block):
        values[match.group(2)] = int(match.group(3))
    for match in _SWIFT_FIELD_LIST_RE.finditer(block):
        items = [part.strip() for part in match.group(3).split(',') if part.strip()]
        values[match.group(2)] = [int(item) for item in items]
    return values


def verify_identity_alignment(repo_root, *, expected_profile=None):
    """Verify Python `tatai/identity.py` and Swift `Identity.swift` agree 100% (mirroring IdentityTests.swift)."""
    root = Path(repo_root).resolve()
    py_path = root / 'tatai' / 'identity.py'
    swift_path = root / 'macos' / 'Sources' / 'TataiKit' / 'Identity.swift'

    py_vals = parse_python_identity(py_path)
    swift_vals = parse_swift_identity(swift_path)

    mismatches = []

    def check(label, left, right):
        if left != right:
            mismatches.append(f'{label}: swift={left!r} != python={right!r}')

    check('appName == BUNDLE_NAME', swift_vals.get('appName'), py_vals.get('BUNDLE_NAME', py_vals.get('PRODUCT_NAME')))
    check('displayName == PRODUCT_NAME', swift_vals.get('displayName'), py_vals.get('PRODUCT_NAME'))
    check('serviceName == SERVICE', swift_vals.get('serviceName'), py_vals.get('SERVICE'))
    expected_rel = f"{py_vals.get('DATA_DIR_PARENT')}/{py_vals.get('DATA_DIR_NAME')}"
    check('dataDirectoryRelativePath', swift_vals.get('dataDirectoryRelativePath'), expected_rel)
    check('defaultPort == DEFAULT_PORT', swift_vals.get('defaultPort'), py_vals.get('DEFAULT_PORT'))
    expected_ports = {py_vals.get('DEFAULT_PORT'), py_vals.get('GATEWAY_PORT'), py_vals.get('TUNNEL_PORT')}
    check('protectedPorts', set(swift_vals.get('protectedPorts') or []), expected_ports)
    check('legacyLaunchdLabel == LAUNCHD_LABEL', swift_vals.get('legacyLaunchdLabel'), py_vals.get('LAUNCHD_LABEL'))
    check('dataDirectoryEnvironmentVariable == ENV_DATA_DIR',
          swift_vals.get('dataDirectoryEnvironmentVariable'), py_vals.get('ENV_DATA_DIR'))
    check('portEnvironmentVariable == ENV_PORT',
          swift_vals.get('portEnvironmentVariable'), py_vals.get('ENV_PORT'))

    detected_profile = 'custom'
    for profile_name, spec in IDENTITY_PROFILES.items():
        if all(py_vals.get(k) == spec[k] for k in _PYTHON_IDENTITY_KEYS):
            detected_profile = profile_name
            break

    if expected_profile is not None:
        if expected_profile not in IDENTITY_PROFILES:
            raise RenameSwitchError('Unknown identity profile: ' + str(expected_profile))
        spec = IDENTITY_PROFILES[expected_profile]
        for key in _PYTHON_IDENTITY_KEYS:
            if py_vals.get(key) != spec[key]:
                mismatches.append(f'python.{key}={py_vals.get(key)!r} != expected {spec[key]!r}')
        swift_expected = _swift_values_for_profile(spec)
        for key, exp_val in swift_expected.items():
            if swift_vals.get(key) != exp_val:
                mismatches.append(f'swift.{key}={swift_vals.get(key)!r} != expected {exp_val!r}')

    if mismatches:
        raise RenameSwitchError('Identity alignment check failed: ' + '; '.join(mismatches))

    return {
        'ok': True,
        'profile': detected_profile,
        'python': py_vals,
        'swift': swift_vals,
    }


def _rewrite_python_identity_text(source, spec):
    lines = source.splitlines(keepends=True)
    out = []
    seen = set()
    for line in lines:
        m = re.match(r"^([A-Z_]+)(\s*=\s*)(?:'([^']*)'|(\d+))(.*)$", line.rstrip('\r\n'))
        if m and m.group(1) in _PYTHON_IDENTITY_KEYS and m.group(1) in spec:
            name, eq, str_val, int_val, tail = m.groups()
            seen.add(name)
            ending = line[len(line.rstrip('\r\n')):]
            val = spec[name]
            if int_val is not None:
                rendered = str(int(val))
            else:
                escaped = str(val).replace('\\', '\\\\').replace("'", "\\'")
                rendered = f"'{escaped}'"
            out.append(f'{name}{eq}{rendered}{tail}{ending}')
        else:
            out.append(line)
    missing = [k for k in _PYTHON_IDENTITY_KEYS if k not in seen]
    if missing:
        raise RenameSwitchError('tatai/identity.py is missing expected keys: ' + ', '.join(missing))
    return ''.join(out)


def _rewrite_swift_identity_text(source, spec):
    anchor = 'public static let current = AppIdentity('
    start = source.find(anchor)
    if start < 0:
        raise RenameSwitchError('Could not locate AppIdentity.current in Identity.swift')
    end = source.find('\n    )', start)
    if end < 0:
        raise RenameSwitchError('Could not locate end of AppIdentity.current in Identity.swift')

    swift_map = _swift_values_for_profile(spec)
    block = source[start:end + 6]
    out_lines = []
    seen = set()

    for line in block.splitlines(keepends=True):
        ending = line[len(line.rstrip('\r\n')):]
        stripped = line.rstrip('\r\n')
        m_str = re.match(r'^(\s*)([a-zA-Z0-9_]+)(:\s*)"([^"]*)"(,?)$', stripped)
        if m_str and m_str.group(2) in swift_map and isinstance(swift_map[m_str.group(2)], str):
            indent, field, sep, _, comma = m_str.groups()
            seen.add(field)
            escaped = swift_map[field].replace('\\', '\\\\').replace('"', '\\"')
            out_lines.append(f'{indent}{field}{sep}"{escaped}"{comma}{ending}')
            continue
        m_int = re.match(r'^(\s*)([a-zA-Z0-9_]+)(:\s*)(\d+)(,?)$', stripped)
        if m_int and m_int.group(2) in swift_map and isinstance(swift_map[m_int.group(2)], int):
            indent, field, sep, _, comma = m_int.groups()
            seen.add(field)
            out_lines.append(f'{indent}{field}{sep}{swift_map[field]}{comma}{ending}')
            continue
        m_list = re.match(r'^(\s*)([a-zA-Z0-9_]+)(:\s*)\[([^\]]*)\](,?)$', stripped)
        if m_list and m_list.group(2) in swift_map and isinstance(swift_map[m_list.group(2)], list):
            indent, field, sep, _, comma = m_list.groups()
            seen.add(field)
            rendered = ', '.join(str(x) for x in swift_map[field])
            out_lines.append(f'{indent}{field}{sep}[{rendered}]{comma}{ending}')
            continue
        out_lines.append(line)

    missing = [k for k in swift_map if k not in seen]
    if missing:
        raise RenameSwitchError('Identity.swift is missing expected fields: ' + ', '.join(missing))

    return source[:start] + ''.join(out_lines) + source[end + 6:]


def _rewrite_plugin_client_text(source, profile, *, from_spec=None):
    """Switch hardcoded default data directory & env var in plugin hook clients (reversible)."""
    old_rel = f"{LEGACY_IDENTITY['DATA_DIR_PARENT']}/{LEGACY_IDENTITY['DATA_DIR_NAME']}"
    old_env = LEGACY_IDENTITY['ENV_DATA_DIR']

    if profile != 'legacy':
        target = IDENTITY_PROFILES[profile]
        new_rel = f"{target['DATA_DIR_PARENT']}/{target['DATA_DIR_NAME']}"
        new_env = target['ENV_DATA_DIR']
        return source.replace(old_rel, new_rel).replace(old_env, new_env)

    active_from = from_spec or TATAI_TARGET_IDENTITY
    new_rel = f"{active_from['DATA_DIR_PARENT']}/{active_from['DATA_DIR_NAME']}"
    new_env = active_from['ENV_DATA_DIR']
    return source.replace(new_rel, old_rel).replace(new_env, old_env)


def _rewrite_runtime_helper(path, source, profile, from_spec):
    if path == 'scripts/tower_mcp_shim.py':
        # Compatibility aliases/fallback paths are not branding tokens. Rewriting
        # them globally would drop BOARD_DATA_DIR injection and break reversibility.
        spec = IDENTITY_PROFILES[profile]
        data_dir = f"{spec['DATA_DIR_PARENT']}/{spec['DATA_DIR_NAME']}"
        source = re.sub(r"^DATA = Path\.home\(\) / '[^']*'$",
                        f"DATA = Path.home() / {data_dir!r}", source, flags=re.MULTILINE)
        return re.sub(r"^DATA_DIR_ENV = '[^']*'$",
                      f"DATA_DIR_ENV = {spec['ENV_DATA_DIR']!r}", source, flags=re.MULTILINE)
    if path in (_READ_SESSION_SCRIPT, _TOWER_SCHEDULE_SCRIPT):
        # This client probes all identities. Only change its preferred profile directory.
        spec = IDENTITY_PROFILES[profile]
        data_dir = f"{spec['DATA_DIR_PARENT']}/{spec['DATA_DIR_NAME']}"
        return re.sub(r"^DEFAULT_DATA_DIR = '[^']*'$", f'DEFAULT_DATA_DIR = {data_dir!r}', source, flags=re.MULTILINE)
    return _rewrite_plugin_client_text(source, profile, from_spec=from_spec)


def _rewrite_manifest_text(source, pairs, profile, *, from_spec=None, label='manifest'):
    """Apply exact reversible string/regex substitutions to a JSON plugin manifest and verify JSON."""
    updated = source
    target = IDENTITY_PROFILES[profile] if profile != 'legacy' else (from_spec or TATAI_TARGET_IDENTITY)
    for old_token, new_token in pairs:
        if old_token == '__HOOKS_TOP_KEY__':
            legacy_key = LEGACY_IDENTITY['SERVICE']
            target_key = target['SERVICE']
            if profile != 'legacy':
                updated = re.sub(
                    r'^(\s*)"' + re.escape(legacy_key) + r'"(\s*:\s*\{)',
                    r'\1"' + target_key + r'"\2',
                    updated,
                    count=1,
                    flags=re.MULTILINE,
                )
            else:
                updated = re.sub(
                    r'^(\s*)"' + re.escape(target_key) + r'"(\s*:\s*\{)',
                    r'\1"' + legacy_key + r'"\2',
                    updated,
                    count=1,
                    flags=re.MULTILINE,
                )
        elif profile != 'legacy':
            updated = updated.replace(old_token, new_token)
        else:
            updated = updated.replace(new_token, old_token)
    try:
        json.loads(updated)
    except ValueError as exc:
        raise RenameSwitchError(f'Rewritten JSON manifest is invalid ({label}): {exc}') from exc
    return updated


def _atomic_write_preserving_mode(path, content_bytes):
    target = Path(path)
    mode = stat.S_IMODE(target.stat().st_mode) if target.exists() else 0o644
    install.atomic_bytes(target, content_bytes, mode)


def apply_identity_profile(repo_root, profile='tatai', *, dry_run=False, include_plugins=True):
    """Atomically switch `tatai/identity.py`, `Identity.swift`, top-level scripts, and plugins to `profile`.

    Supported profiles: `'tower'`, `'tatai'`, and `'legacy'` (pre-switch SessionBoard).
    Re-verifies 100% Python <-> Swift alignment after writing, and guarantees `<target> <-> 'legacy'`
    is 100% byte-for-byte reversible across all switched files and plugin directory names.
    """
    if profile not in IDENTITY_PROFILES:
        raise RenameSwitchError('Unsupported identity profile (expected tower, tatai, or legacy): ' + repr(profile))
    root = Path(repo_root).resolve()
    spec = IDENTITY_PROFILES[profile]

    py_path = root / 'tatai' / 'identity.py'
    swift_path = root / 'macos' / 'Sources' / 'TataiKit' / 'Identity.swift'
    if not py_path.is_file() or py_path.is_symlink():
        raise RenameSwitchError('Missing regular file: ' + str(py_path))
    if not swift_path.is_file() or swift_path.is_symlink():
        raise RenameSwitchError('Missing regular file: ' + str(swift_path))

    current_py = parse_python_identity(py_path)
    current_profile_spec = TATAI_TARGET_IDENTITY
    for p_name, p_spec in IDENTITY_PROFILES.items():
        if p_name != 'legacy' and current_py.get('SERVICE') == p_spec['SERVICE']:
            current_profile_spec = p_spec
            break

    planned = []
    planned_renames = []

    py_before = py_path.read_text(encoding='utf-8')
    py_after = _rewrite_python_identity_text(py_before, spec)
    planned.append((py_path, py_before != py_after, py_after.encode('utf-8')))

    swift_before = swift_path.read_text(encoding='utf-8')
    swift_after = _rewrite_swift_identity_text(swift_before, spec)
    planned.append((swift_path, swift_before != swift_after, swift_after.encode('utf-8')))

    for rel in _TOP_LEVEL_SCRIPT_PATHS:
        p = root / rel
        if p.is_file() and not p.is_symlink():
            before = p.read_text(encoding='utf-8')
            after = _rewrite_runtime_helper(rel, before, profile, current_profile_spec)
            planned.append((p, before != after, after.encode('utf-8')))

    if include_plugins:
        plugins_root = root / 'plugins'
        active_target_spec = spec if profile != 'legacy' else current_profile_spec
        for pspec in _plugin_dir_specs_for_target(active_target_spec):
            src_name = pspec['legacy_dir'] if profile != 'legacy' else pspec['target_dir']
            dst_name = pspec['target_dir'] if profile != 'legacy' else pspec['legacy_dir']
            src_dir = plugins_root / src_name
            dst_dir = plugins_root / dst_name
            if src_dir.is_symlink() or dst_dir.is_symlink():
                raise RenameSwitchError(f'Refusing symlinked plugin directory under {plugins_root}')
            if src_dir.is_dir() and dst_dir.is_dir() and src_dir != dst_dir:
                raise RenameSwitchError(
                    f'Ambiguous plugin directories under {plugins_root}: both {src_name} and {dst_name} exist'
                )
            if src_dir.is_dir():
                read_dir = src_dir
                write_dir = dst_dir
                if src_dir != dst_dir:
                    planned_renames.append((src_dir, dst_dir))
            elif dst_dir.is_dir():
                read_dir = dst_dir
                write_dir = dst_dir
            else:
                continue

            for rel in pspec['client_files']:
                src_file = read_dir / rel
                if src_file.is_file() and not src_file.is_symlink():
                    before = src_file.read_text(encoding='utf-8')
                    after = _rewrite_runtime_helper(rel, before, profile, current_profile_spec)
                    if rel.endswith('.json'):
                        try:
                            json.loads(after)
                        except ValueError as exc:
                            raise RenameSwitchError(f'Rewritten JSON file is invalid ({rel}): {exc}') from exc
                    planned.append((write_dir / rel, before != after, after.encode('utf-8')))

            for rel, pairs in pspec['manifest_rewrites']:
                src_file = read_dir / rel
                if src_file.is_file() and not src_file.is_symlink():
                    before = src_file.read_text(encoding='utf-8')
                    after = _rewrite_manifest_text(
                        before, pairs, profile, from_spec=current_profile_spec, label=f'{dst_name}/{rel}'
                    )
                    planned.append((write_dir / rel, before != after, after.encode('utf-8')))

    if not dry_run:
        for src_dir, dst_dir in planned_renames:
            os.rename(src_dir, dst_dir)
        for path, changed, payload in planned:
            if changed:
                _atomic_write_preserving_mode(path, payload)
        alignment = verify_identity_alignment(root, expected_profile=profile)
    else:
        alignment = None

    return {
        'ok': True,
        'profile': profile,
        'dry_run': bool(dry_run),
        'repo_root': str(root),
        'renamed_dirs': [
            {'from': str(src.relative_to(root)), 'to': str(dst.relative_to(root))}
            for src, dst in planned_renames
        ],
        'files': [
            {'path': str(p.relative_to(root)), 'changed': bool(ch)}
            for p, ch, _ in planned
        ],
        'alignment': alignment,
    }


# ---------------------------------------------------------------------------
# User data directory migration & lossless rollback (M4-7)
# ---------------------------------------------------------------------------


def _default_launchctl(args):
    return subprocess.run(
        ['launchctl', *args],
        capture_output=True,
        text=True,
        timeout=15,
        env={**os.environ, 'LC_ALL': 'C'},
    )


def _norm_cmd_result(raw):
    if raw is None:
        return {'returncode': 0, 'stdout': '', 'stderr': ''}
    if isinstance(raw, int):
        return {'returncode': raw, 'stdout': '', 'stderr': ''}
    if isinstance(raw, dict):
        return {
            'returncode': int(raw.get('returncode', 0)),
            'stdout': str(raw.get('stdout') or ''),
            'stderr': str(raw.get('stderr') or ''),
        }
    return {
        'returncode': int(getattr(raw, 'returncode', 0)),
        'stdout': str(getattr(raw, 'stdout', '') or ''),
        'stderr': str(getattr(raw, 'stderr', '') or ''),
    }


def _run_launchctl(runner, args, *, optional=False):
    fn = runner or _default_launchctl
    res = _norm_cmd_result(fn(list(args)))
    if res['returncode'] != 0 and not optional:
        detail = (res['stderr'] or res['stdout']).strip()[:300]
        raise RenameSwitchError('launchctl ' + ' '.join(args) + ' failed: ' + detail)
    return res


def _read_regular_bytes(path):
    """Read a regular file without following symlinks (`O_NOFOLLOW`)."""
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_CLOEXEC', 0)
    try:
        fd = os.open(os.fspath(path), flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise RenameSwitchError('Refusing symlink in data directory: ' + str(path)) from None
        raise RenameSwitchError(f'Cannot open file {path}: {exc}') from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise RenameSwitchError('Refusing non-regular file in data directory: ' + str(path))
        chunks = []
        while True:
            buf = os.read(fd, 65536)
            if not buf:
                break
            chunks.append(buf)
        return b''.join(chunks), stat.S_IMODE(st.st_mode)
    finally:
        os.close(fd)


def _sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def _copy_sqlite_cleanly(src_path, dst_path):
    """Checkpoint WAL (`PRAGMA wal_checkpoint(TRUNCATE)`), copy atomically as 0600, and verify integrity."""
    src_info = os.lstat(src_path)
    if stat.S_ISLNK(src_info.st_mode) or not stat.S_ISREG(src_info.st_mode):
        raise RenameSwitchError('Refusing non-regular SQLite database: ' + str(src_path))

    # 1. Flush and truncate WAL on source so the main .sqlite3 file holds 100% of committed state.
    conn = sqlite3.connect(str(src_path), timeout=10.0)
    try:
        conn.execute('PRAGMA busy_timeout=5000')
        checkpoint_row = conn.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()
    finally:
        conn.close()

    # 2. Read the single checkpointed database file safely and write atomically (0600).
    raw, _ = _read_regular_bytes(src_path)
    install.atomic_bytes(dst_path, raw, 0o600)

    # 3. Verify integrity of the migrated single-file copy in immutable read-only mode
    # so verification itself never creates stray -wal/-shm sidecars.
    uri = 'file:' + quote(str(dst_path), safe='/') + '?mode=ro&immutable=1'
    verify_conn = sqlite3.connect(uri, uri=True, timeout=10.0)
    try:
        row = verify_conn.execute('PRAGMA integrity_check').fetchone()
        if not row or str(row[0]).lower() != 'ok':
            raise RenameSwitchError(f'SQLite integrity_check failed for {dst_path}: {row}')
    finally:
        verify_conn.close()

    return {
        'size': len(raw),
        'sha256': _sha256_bytes(raw),
        'mode': '0600',
        'wal_checkpoint': list(checkpoint_row) if checkpoint_row is not None else None,
    }


def _copy_tree_secure(src_dir, dst_dir, *, force_file_mode=None, record_prefix='', entries=None):
    """Copy a directory tree strictly enforcing 0700 dirs and 0600 (or preserved exec) files; refuses symlinks."""
    src_root = Path(src_dir)
    dst_root = Path(dst_dir)
    if src_root.is_symlink() or not src_root.is_dir():
        raise RenameSwitchError('Refusing non-directory or symlink source tree: ' + str(src_root))

    dst_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(dst_root, 0o700)

    for dirpath, dirnames, filenames in os.walk(str(src_root), followlinks=False):
        current = Path(dirpath)
        rel_dir = current.relative_to(src_root)
        target_dir = dst_root / rel_dir
        target_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(target_dir, 0o700)

        kept = []
        for d in sorted(dirnames):
            cand = current / d
            if cand.is_symlink():
                # Skip symlinks safely without traversing outside the data directory.
                continue
            kept.append(d)
        dirnames[:] = kept

        for name in sorted(filenames):
            src_file = current / name
            if src_file.is_symlink() or not src_file.is_file():
                continue
            # Never copy SQLite WAL/SHM sidecars or lock files inside subtrees.
            if name.endswith(('-wal', '-shm', '.lock')):
                continue
            raw, orig_mode = _read_regular_bytes(src_file)
            if force_file_mode is not None:
                mode = force_file_mode
            else:
                mode = 0o700 if (orig_mode & 0o111) else 0o600
            dst_file = target_dir / name
            install.atomic_bytes(dst_file, raw, mode)
            if entries is not None:
                rel_posix = (Path(record_prefix) / rel_dir / name).as_posix()
                entries.append({
                    'relative_path': rel_posix,
                    'size': len(raw),
                    'sha256': _sha256_bytes(raw),
                    'mode': oct(mode),
                })


def _rewrite_prefix_in_value(value, old_prefix, new_prefix):
    if isinstance(value, str):
        if value == old_prefix or value.startswith(old_prefix + os.sep):
            return new_prefix + value[len(old_prefix):]
        return value
    if isinstance(value, list):
        return [_rewrite_prefix_in_value(v, old_prefix, new_prefix) for v in value]
    if isinstance(value, dict):
        return {k: _rewrite_prefix_in_value(v, old_prefix, new_prefix) for k, v in value.items()}
    return value


def _rewrite_migrated_paths(new_data, old_prefix, new_prefix):
    """Rewrite absolute path prefixes inside `runtime-location.json`, `runtime/interpreter`, and JSON state."""
    rewritten = []

    # 1. runtime-location.json
    locator_path = new_data / 'runtime-location.json'
    if locator_path.is_file() and not locator_path.is_symlink():
        raw, _ = _read_regular_bytes(locator_path)
        obj = json.loads(raw.decode('utf-8'))
        updated = _rewrite_prefix_in_value(obj, old_prefix, new_prefix)
        if updated != obj:
            install.atomic_json(locator_path, updated)
            rewritten.append({'file': 'runtime-location.json', 'before': obj, 'after': updated})

    # 2. runtime/interpreter
    interp_path = new_data / 'runtime' / 'interpreter'
    if interp_path.is_file() and not interp_path.is_symlink():
        raw, _ = _read_regular_bytes(interp_path)
        text = raw.decode('utf-8').strip()
        new_text = _rewrite_prefix_in_value(text, old_prefix, new_prefix)
        if new_text != text:
            install.atomic_bytes(interp_path, (new_text + '\n').encode('utf-8'), 0o600)
            rewritten.append({'file': 'runtime/interpreter', 'before': text, 'after': new_text})

    # 3. trae-installations.json (keeps workspace/global hooks references accurate)
    trae_reg = new_data / 'trae-installations.json'
    if trae_reg.is_file() and not trae_reg.is_symlink():
        raw, _ = _read_regular_bytes(trae_reg)
        obj = json.loads(raw.decode('utf-8'))
        updated = _rewrite_prefix_in_value(obj, old_prefix, new_prefix)
        if updated != obj:
            install.atomic_json(trae_reg, updated)
            rewritten.append({'file': 'trae-installations.json'})

    return rewritten


def _handle_legacy_launchagents(home_dir, report_dir, *, launchctl=None, remove=False):
    """Back up and optionally unload/remove owned legacy SessionBoard & tunnel LaunchAgents."""
    agents_dir = Path(home_dir) / 'Library' / 'LaunchAgents'
    owned_labels = (
        LEGACY_IDENTITY['LAUNCHD_LABEL'],
        LEGACY_IDENTITY['TUNNEL_LAUNCHD_LABEL'],
    )
    backup_dir = Path(report_dir) / 'legacy-launchagents'
    domain = 'gui/' + str(os.getuid())
    handled = []

    for label in owned_labels:
        plist_path = agents_dir / (label + '.plist')
        if not plist_path.exists() or plist_path.is_symlink():
            continue
        raw, mode = _read_regular_bytes(plist_path)
        try:
            parsed = plistlib.loads(raw)
        except (ValueError, plistlib.InvalidFileException) as exc:
            raise RenameSwitchError(f'Corrupt LaunchAgent plist {plist_path}: {exc}') from exc
        if not isinstance(parsed, dict) or parsed.get('Label') != label:
            raise RenameSwitchError(f'Refusing LaunchAgent plist with mismatched Label: {plist_path}')

        backup_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        backup_file = backup_dir / (label + '.plist')
        install.atomic_bytes(backup_file, raw, 0o600)

        entry = {
            'label': label,
            'plist_path': str(plist_path),
            'backup_file': str(backup_file.relative_to(report_dir)),
            'mode': oct(mode),
            'removed': False,
            'was_loaded': False,
            'launchctl_steps': [],
        }

        if remove:
            job = f'{domain}/{label}'
            probe = _run_launchctl(launchctl, ['print', job], optional=True)
            entry['launchctl_steps'].append({'args': ['print', job], 'returncode': probe['returncode']})
            if probe['returncode'] == 0:
                entry['was_loaded'] = True
                bootout = _run_launchctl(launchctl, ['bootout', job], optional=False)
                entry['launchctl_steps'].append({'args': ['bootout', job], 'returncode': bootout['returncode']})
            plist_path.unlink()
            entry['removed'] = True
        handled.append(entry)

    return handled


def migrate_user_data_to_tatai(
    old_data_dir,
    new_data_dir,
    *,
    home=None,
    activity_checker=None,
    stop_legacy_service_fn=None,
    launchctl=None,
    remove_legacy_launchagents=False,
    plugin_switcher=None,
    dry_run=False,
    force=False,
):
    """Atomically migrate legacy SessionBoard user data into Tatai's data directory.

    - Runs pre-flight idle checks before mutating anything.
    - Checkpoints SQLite WAL files (`PRAGMA wal_checkpoint(TRUNCATE)`) for clean single-file copies.
    - Preserves `0700` directory and `0600` sensitive file permissions (including `relay/` & `remote/`).
    - Rewrites absolute path prefixes inside `runtime-location.json` and `runtime/interpreter`.
    - Leaves `old_data_dir` completely intact (never deletes user data) and writes a read-only
      completion marker `.migrated-to-tatai.json` (mode `0400`) in `old_data_dir`.
    - Produces `<new_data_dir>/install-reports/<ts>-rename-migration/manifest.json` for full rollback.
    """
    old_raw_path = Path(old_data_dir)
    new_raw_path = Path(new_data_dir)

    if old_raw_path.is_symlink():
        raise RenameSwitchError('Refusing symlinked old_data_dir: ' + str(old_raw_path))
    if new_raw_path.is_symlink():
        raise RenameSwitchError('Refusing symlinked new_data_dir: ' + str(new_raw_path))
    if not old_raw_path.is_dir():
        raise RenameSwitchError('Source legacy data directory does not exist: ' + str(old_raw_path))

    old_data = old_raw_path.resolve()
    new_data = new_raw_path.resolve()

    if old_data == new_data or old_data in new_data.parents or new_data in old_data.parents:
        raise RenameSwitchError('old_data_dir and new_data_dir must not be equal or nested')

    if new_data.exists() and not force:
        existing = [p.name for p in new_data.iterdir() if p.name != '.DS_Store']
        if existing:
            raise RenameSwitchError(
                f'Target data directory {new_data} is not empty ({existing[:5]}); pass force=True to overwrite'
            )

    # 1. Pre-flight idle checks (zero side effects if busy).
    try:
        control._assert_idle(old_data)
    except control.ServiceControlError as exc:
        raise RenameSwitchError(str(exc)) from exc

    if activity_checker is not None:
        activity = activity_checker(old_data)
        if isinstance(activity, dict):
            active_count = int(activity.get('active_count', 0) or 0)
            is_idle = activity.get('idle', active_count == 0)
            if not is_idle or active_count > 0:
                raise RenameSwitchError(
                    f'Board service has {active_count} active turns/follow-ups; wait until idle before migrating'
                )

    home_dir = Path(home).resolve() if home is not None else Path.home().resolve()

    if dry_run:
        discovered_files = sorted(
            p.name for p in old_data.iterdir()
            if p.is_file() and not p.is_symlink() and p.name not in _SKIP_ROOT_FILES
            and not p.name.endswith(('-wal', '-shm', '.log'))
        )
        discovered_dirs = sorted(
            p.name for p in old_data.iterdir()
            if p.is_dir() and not p.is_symlink() and p.name in (_SENSITIVE_DIRS + _DATA_DIRS)
        )
        return {
            'ok': True,
            'dry_run': True,
            'old_data_dir': str(old_data),
            'new_data_dir': str(new_data),
            'files': discovered_files,
            'directories': discovered_dirs,
        }

    # 2. Optional legacy service shutdown hook before copying live state.
    stopped_legacy = False
    if stop_legacy_service_fn is not None:
        stop_legacy_service_fn()
        stopped_legacy = True

    # 3. Create new_data_dir (0700) and report directory.
    new_data.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(new_data, 0o700)

    report_name = time.strftime('%Y%m%d-%H%M%S') + '-' + uuid.uuid4().hex[:8] + '-rename-migration'
    report_dir = new_data / 'install-reports' / report_name
    report_dir.mkdir(mode=0o700, parents=True)
    os.chmod(report_dir, 0o700)

    migrated_sqlite = []
    migrated_files = []
    migrated_dirs = []

    # 4. Migrate SQLite databases cleanly with WAL checkpoint + integrity check.
    sqlite_candidates = list(_SQLITE_FILENAMES)
    for item in sorted(old_data.iterdir()):
        if item.is_file() and not item.is_symlink() and item.suffix == '.sqlite3' and item.name not in sqlite_candidates:
            sqlite_candidates.append(item.name)

    for db_name in sqlite_candidates:
        src_db = old_data / db_name
        if src_db.exists() or src_db.is_symlink():
            info = _copy_sqlite_cleanly(src_db, new_data / db_name)
            migrated_sqlite.append({'name': db_name, **info})

    # 5. Migrate top-level config, permission, approval, Feishu, and integration files (0600).
    sqlite_set = set(sqlite_candidates)
    for item in sorted(old_data.iterdir()):
        if item.name in sqlite_set or item.name in _SKIP_ROOT_FILES:
            continue
        if item.is_symlink() or not item.is_file():
            continue
        if item.name.endswith(('-wal', '-shm', '.log', '.lock')):
            continue
        raw, orig_mode = _read_regular_bytes(item)
        # Keep scripts executable if needed (e.g. statusline scripts), sensitive JSON/secrets strictly 0600.
        mode = 0o700 if (item.suffix in ('.sh',) and (orig_mode & 0o111)) else 0o600
        install.atomic_bytes(new_data / item.name, raw, mode)
        migrated_files.append({
            'relative_path': item.name,
            'size': len(raw),
            'sha256': _sha256_bytes(raw),
            'mode': oct(mode),
        })

    # 6. Migrate sensitive directories (`relay/`, `remote/`) strictly enforcing 0700/0600.
    for dirname in _SENSITIVE_DIRS:
        src_sub = old_data / dirname
        if src_sub.is_dir() and not src_sub.is_symlink():
            sub_entries = []
            _copy_tree_secure(
                src_sub,
                new_data / dirname,
                force_file_mode=0o600,
                record_prefix=dirname,
                entries=sub_entries,
            )
            migrated_dirs.append({'name': dirname, 'sensitive': True, 'file_count': len(sub_entries)})
            migrated_files.extend(sub_entries)

    # 7. Migrate uploads, handoffs, inline-images, host-icons, runtime, trae.
    for dirname in _DATA_DIRS:
        src_sub = old_data / dirname
        if src_sub.is_dir() and not src_sub.is_symlink():
            sub_entries = []
            _copy_tree_secure(
                src_sub,
                new_data / dirname,
                force_file_mode=None,
                record_prefix=dirname,
                entries=sub_entries,
            )
            migrated_dirs.append({'name': dirname, 'sensitive': False, 'file_count': len(sub_entries)})
            migrated_files.extend(sub_entries)

    # 8. Rewrite absolute old_data_dir prefixes inside runtime-location.json & runtime/interpreter.
    path_rewrites = _rewrite_migrated_paths(new_data, str(old_data), str(new_data))

    # 9. Back up & optionally unload legacy SessionBoard + tunnel LaunchAgents.
    launchagents = _handle_legacy_launchagents(
        home_dir,
        report_dir,
        launchctl=launchctl,
        remove=bool(remove_legacy_launchagents),
    )

    # 10. Optional plugin switch hook (uninstall session-board* plugins, register tatai* plugins).
    plugin_result = None
    if plugin_switcher is not None:
        plugin_result = plugin_switcher({
            'old_data_dir': str(old_data),
            'new_data_dir': str(new_data),
            'home': str(home_dir),
            'report_dir': str(report_dir),
            'legacy_identity': LEGACY_IDENTITY,
            'target_identity': TATAI_TARGET_IDENTITY,
        })

    # 11. Write read-only completion marker into old_data_dir (NEVER delete old_data_dir!).
    migrated_at = time.time()
    marker_path = old_data / _MIGRATION_MARKER
    if marker_path.exists() and not marker_path.is_symlink():
        os.chmod(marker_path, 0o600)
    marker_payload = {
        'schema': 1,
        'migrated_at': migrated_at,
        'old_data_dir': str(old_data),
        'new_data_dir': str(new_data),
        'report_dir': str(report_dir),
        'note': 'Data migrated to Tatai. Original legacy directory is preserved untouched for lossless rollback.',
    }
    install.atomic_bytes(
        marker_path,
        (json.dumps(marker_payload, ensure_ascii=False, indent=2) + '\n').encode('utf-8'),
        0o400,
    )

    # 12. Write manifest.json inside report_dir.
    manifest = {
        'schema': 1,
        'action': 'rename-migration',
        'ok': True,
        'migrated_at': migrated_at,
        'old_data_dir': str(old_data),
        'new_data_dir': str(new_data),
        'home': str(home_dir),
        'report_dir': str(report_dir),
        'marker_path': str(marker_path),
        'stopped_legacy_service': stopped_legacy,
        'sqlite_databases': migrated_sqlite,
        'directories': migrated_dirs,
        'files': migrated_files,
        'path_rewrites': path_rewrites,
        'legacy_launchagents': launchagents,
        'plugins': plugin_result,
        'target_identity': {
            'product_name': TATAI_TARGET_IDENTITY['PRODUCT_NAME'],
            'english_name': TATAI_TARGET_IDENTITY['ENGLISH_NAME'],
            'service': TATAI_TARGET_IDENTITY['SERVICE'],
            'launchd_label': TATAI_TARGET_IDENTITY['LAUNCHD_LABEL'],
            'data_dir': TATAI_TARGET_IDENTITY['DATA_DIR'],
        },
    }
    install.atomic_json(report_dir / 'manifest.json', manifest)
    return manifest


def _latest_rename_report(new_data_dir):
    reports_root = Path(new_data_dir) / 'install-reports'
    if not reports_root.is_dir():
        return None
    candidates = [
        entry for entry in reports_root.iterdir()
        if entry.is_dir() and not entry.is_symlink()
        and entry.name.endswith('-rename-migration')
        and (entry / 'manifest.json').is_file()
    ]
    if not candidates:
        return None
    candidates.sort(key=lambda p: (p.stat().st_mtime, p.name), reverse=True)
    return candidates[0]


def rollback_user_data_to_legacy(
    new_data_dir,
    *,
    report_dir=None,
    home=None,
    launchctl=None,
    stop_new_service_fn=None,
    plugin_restorer=None,
):
    """Losslessly roll back a Tatai rename migration back to the preserved legacy directory."""
    new_data = Path(new_data_dir).resolve()
    target_report = Path(report_dir).resolve() if report_dir is not None else _latest_rename_report(new_data)
    if target_report is None or not target_report.is_dir() or target_report.is_symlink():
        raise RenameSwitchError('No rename-migration report directory found in ' + str(new_data))

    manifest_file = target_report / 'manifest.json'
    if not manifest_file.is_file() or manifest_file.is_symlink():
        raise RenameSwitchError('Missing manifest.json in ' + str(target_report))
    manifest = json.loads(manifest_file.read_text(encoding='utf-8'))

    old_data = Path(manifest['old_data_dir']).resolve()
    if not old_data.is_dir() or old_data.is_symlink():
        raise RenameSwitchError('Preserved legacy data directory is missing: ' + str(old_data))

    home_dir = Path(home).resolve() if home is not None else Path(manifest.get('home') or Path.home()).resolve()

    # 1. Stop new Tatai service if stopper hook provided.
    stopped_new = False
    if stop_new_service_fn is not None:
        stop_new_service_fn()
        stopped_new = True

    # 2. Restore legacy plugins if restorer hook provided.
    restored_plugins = None
    if plugin_restorer is not None:
        restored_plugins = plugin_restorer(manifest, target_report)

    # 3. Restore backed-up legacy LaunchAgents and bootstrap previously loaded jobs.
    domain = 'gui/' + str(os.getuid())
    restored_launchagents = []
    for entry in manifest.get('legacy_launchagents') or []:
        if not entry.get('removed'):
            continue
        backup_file = target_report / entry['backup_file']
        if not backup_file.is_file():
            raise RenameSwitchError('Missing LaunchAgent backup file: ' + str(backup_file))
        raw, _ = _read_regular_bytes(backup_file)
        plist_path = Path(entry['plist_path'])
        install.atomic_bytes(plist_path, raw, 0o600)
        steps = []
        if entry.get('was_loaded'):
            boot = _run_launchctl(launchctl, ['bootstrap', domain, str(plist_path)], optional=False)
            steps.append({'args': ['bootstrap', domain, str(plist_path)], 'returncode': boot['returncode']})
        restored_launchagents.append({
            'label': entry['label'],
            'plist_path': str(plist_path),
            'bootstrapped': bool(entry.get('was_loaded')),
            'launchctl_steps': steps,
        })

    # 4. Remove read-only completion marker from old_data_dir so legacy directory is clean and active.
    marker_removed = False
    marker_path = old_data / _MIGRATION_MARKER
    if marker_path.is_file() and not marker_path.is_symlink():
        os.chmod(marker_path, 0o600)
        marker_path.unlink()
        marker_removed = True

    # 5. Verify legacy SQLite databases remain intact and healthy.
    verified_legacy_dbs = []
    for db_entry in manifest.get('sqlite_databases') or []:
        db_path = old_data / db_entry['name']
        if not db_path.is_file():
            raise RenameSwitchError('Preserved legacy SQLite database missing: ' + str(db_path))
        conn = sqlite3.connect(str(db_path), timeout=10.0)
        try:
            row = conn.execute('PRAGMA integrity_check').fetchone()
            if not row or str(row[0]).lower() != 'ok':
                raise RenameSwitchError(f'Legacy SQLite integrity_check failed for {db_path}: {row}')
        finally:
            conn.close()
        verified_legacy_dbs.append(db_entry['name'])

    rollback_report = {
        'schema': 1,
        'action': 'rename-migration-rollback',
        'ok': True,
        'rolled_back_at': time.time(),
        'old_data_dir': str(old_data),
        'new_data_dir': str(new_data),
        'home': str(home_dir),
        'report_dir': str(target_report),
        'stopped_new_service': stopped_new,
        'marker_removed': marker_removed,
        'restored_launchagents': restored_launchagents,
        'restored_plugins': restored_plugins,
        'verified_legacy_databases': verified_legacy_dbs,
    }
    install.atomic_json(target_report / 'rollback-report.json', rollback_report)
    return rollback_report
