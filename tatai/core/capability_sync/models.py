"""Local settings and synchronization records for Capability Sync."""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import stat
from uuid import uuid4

from tatai import paths


SCOPES = ('company', 'personal')
SYNC_MODES = ('bidirectional', 'pull_only')
HOST_SKILL_DIRS = {
    'agents': '.agents/skills',
    'codex': '.codex/skills',
    'claude': '.claude/skills',
    'antigravity': '.gemini/config/skills',
    'trae': '.trae/skills',
    'cursor': '.cursor/skills',
}
HOST_SKILL_ROOTS = tuple(HOST_SKILL_DIRS)
STATUS_BRANCH_PREFIX = 'tower-status/'
_DEVICE_ID = re.compile(r'[0-9a-f]{32}')


def capability_sync_root(data_dir: Path | None = None) -> Path:
    base = Path(paths.DATA_DIR if data_dir is None else data_dir).resolve()
    return base / 'capability-sync'


def _reload_rule(value, evidence='unverified', **details):
    return {'boundary': value, 'value': value, 'evidence': evidence, **details}


def _host_reload_matrix() -> dict:
    return {
        'codex': {
            'skill_symlink_dedup': _reload_rule('same_target_once', 'measured'),
            # The original boundary refers to the open conversation. The
            # measured value describes an explicit catalog refresh.
            'skill': _reload_rule('explicit_catalog_refresh', 'measured',
                                  boundary='unknown', current_conversation='unverified'),
            'plugin': _reload_rule('unknown'),
            'global_rules': _reload_rule('session_start', 'official_docs'),
        },
        'claude': {
            'skill_symlink_dedup': _reload_rule('same_target_once', 'official_docs'),
            'skill': _reload_rule('current_session', 'official_docs',
                                  external_symlink_target_watch='unverified'),
            'plugin': _reload_rule('session_start_or_manual_reload', 'official_docs'),
            'global_rules': _reload_rule('session_start', 'official_docs'),
        },
        'antigravity': {
            'skill_symlink_dedup': _reload_rule('unknown'),
            'skill': _reload_rule('every_turn', 'official_docs'),
            'plugin': _reload_rule('unknown'),
            'global_rules': _reload_rule('every_turn', 'official_docs'),
        },
        'trae': {
            'skill_symlink_dedup': _reload_rule('unknown'),
            'skill': _reload_rule('new_session_recommended', 'official_docs'),
            'plugin': _reload_rule('unknown'),
            'global_rules': _reload_rule('unknown'),
        },
    }


def _default_config() -> dict:
    return {
        'enabled': False,
        'auto_sync': True,
        'cli_auto_align': True,
        'global_rules_enabled': True,
        'poll_interval_sec': 120,
        'debounce_sec': 20,
        'repos': {
            scope: {'enabled': False, 'url': '', 'branch': 'main', 'sync_mode': 'bidirectional'}
            for scope in SCOPES
        },
        'host_reload_matrix': _host_reload_matrix(),
    }


def _with_defaults(value: dict, defaults: dict) -> dict:
    for key, default in defaults.items():
        if key not in value:
            value[key] = default
        elif isinstance(default, dict) and isinstance(value[key], dict):
            _with_defaults(value[key], default)
    return value


@contextmanager
def _state_directory(data_dir: Path | None, *, create: bool = False):
    root = capability_sync_root(data_dir)
    if create:
        root.mkdir(parents=True, mode=0o700, exist_ok=True)
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        yield fd
    finally:
        os.close(fd)


def _read(directory: int, name: str) -> str:
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    with os.fdopen(fd, encoding='utf-8') as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError(f'{name} must be a regular file')
        return stream.read()


def _write(directory: int, name: str, content: str, *, replace: bool = True) -> None:
    temporary = f'.{name}.{uuid4().hex}.tmp'
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    fd = os.open(temporary, flags, 0o600, dir_fd=directory)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        if replace:
            try:
                current = os.stat(name, dir_fd=directory, follow_symlinks=False)
            except FileNotFoundError:
                pass
            else:
                if not stat.S_ISREG(current.st_mode):
                    raise ValueError(f'{name} must be a regular file')
            os.replace(temporary, name, src_dir_fd=directory, dst_dir_fd=directory)
        else:
            # Publish a complete identity with create-if-absent semantics.
            os.link(temporary, name, src_dir_fd=directory, dst_dir_fd=directory)
    finally:
        try:
            os.unlink(temporary, dir_fd=directory)
        except FileNotFoundError:
            pass


def _load(name: str, data_dir: Path | None) -> dict:
    try:
        with _state_directory(data_dir) as directory:
            content = _read(directory, name)
    except FileNotFoundError:
        return {}
    value = json.loads(content)
    if not isinstance(value, dict):
        raise ValueError(f'{name} must contain a JSON object')
    return value


def _save(name: str, value: dict, data_dir: Path | None) -> None:
    if not isinstance(value, dict):
        raise ValueError(f'{name} must contain a JSON object')
    content = json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False)
    with _state_directory(data_dir, create=True) as directory:
        _write(directory, name, content + '\n')


def load_config(data_dir: Path | None = None) -> dict:
    config = _load('config.json', data_dir)
    matrix = config.get('host_reload_matrix', {})
    for entries in matrix.values() if isinstance(matrix, dict) else ():
        if isinstance(entries, dict):
            for kind, rule in list(entries.items()):
                if rule == {'boundary': 'unknown', 'evidence': 'unverified'}:
                    del entries[kind]
    return _with_defaults(config, _default_config())


def save_config(value: dict, data_dir: Path | None = None) -> None:
    _save('config.json', value, data_dir)


def load_baseline(data_dir: Path | None = None) -> dict:
    return _load('baseline.json', data_dir)


def save_baseline(value: dict, data_dir: Path | None = None) -> None:
    _save('baseline.json', value, data_dir)


def load_quarantine(data_dir: Path | None = None) -> dict:
    return _load('quarantine.json', data_dir)


def save_quarantine(value: dict, data_dir: Path | None = None) -> None:
    _save('quarantine.json', value, data_dir)


def load_conflicts(data_dir: Path | None = None) -> dict:
    return _load('conflicts.json', data_dir)


def save_conflicts(value: dict, data_dir: Path | None = None) -> None:
    _save('conflicts.json', value, data_dir)


def load_pending_publish(data_dir: Path | None = None) -> dict:
    return _load('pending-publish.json', data_dir)


def save_pending_publish(value: dict, data_dir: Path | None = None) -> None:
    _save('pending-publish.json', value, data_dir)


def load_managed_links(data_dir: Path | None = None) -> dict:
    return _load('managed-links.json', data_dir)


def save_managed_links(value: dict, data_dir: Path | None = None) -> None:
    _save('managed-links.json', value, data_dir)


def load_state(data_dir: Path | None = None) -> dict:
    return _load('state.json', data_dir)


def save_state(value: dict, data_dir: Path | None = None) -> None:
    _save('state.json', value, data_dir)


def ensure_device_identity(data_dir: Path | None = None) -> str:
    name = 'device_id'
    with _state_directory(data_dir, create=True) as directory:
        try:
            identity = _read(directory, name).strip()
        except FileNotFoundError:
            identity = uuid4().hex
            try:
                _write(directory, name, identity + '\n', replace=False)
            except FileExistsError:
                identity = _read(directory, name).strip()
    if not _DEVICE_ID.fullmatch(identity):
        raise ValueError('device_id must contain a device identifier')
    return identity
