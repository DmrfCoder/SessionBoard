"""Opt-in, per-device coordinator for the two capability repositories."""

from __future__ import annotations

from contextlib import contextmanager
from copy import deepcopy
import hashlib
from importlib import import_module
from itertools import zip_longest
import json
import logging
import math
import os
from pathlib import Path, PurePosixPath
import platform
import re
import shutil
import socket
import stat
import tempfile
import threading
import time
from urllib.parse import urlsplit

from . import git_engine, models, projector, scanner


_LOG = logging.getLogger(__name__)
_KINDS = {'skill': 'skills', 'plugin': 'plugins', 'cli': 'clis', 'rule': 'rules'}
_SUFFIXES = {'clis': '.json', 'rules': '.md'}
LOCAL_WATCH_INTERVAL = 15.0
_IGNORED = {'.git', '__pycache__', '.DS_Store', 'node_modules',
            '.venv', 'venv', '.pytest_cache', '.mypy_cache', '.ruff_cache'}
_ATTACH_LOCK = threading.RLock()
_CLI_FIELDS = ('status', 'installed_version', 'min_version', 'auth_ok', 'message')
_STATUS_HISTORY_LIMIT = 20
_SNAPSHOT_HISTORY_LIMIT = 100  # Maximum history limit accepted by the HTTP API.
_CLI_STATUSES = {'ready', 'auth_required', 'approval_required', 'outdated', 'missing', 'error', 'not_applicable'}


def _merge_config(target, patch):
    for key, value in patch.items():
        if isinstance(value, dict) and isinstance(target.get(key), dict):
            _merge_config(target[key], value)
        else:
            target[key] = deepcopy(value)
    return target


def _asset_name(name):
    if (not isinstance(name, str) or not name or name.startswith('.') or
            '/' in name or '\\' in name or any(ord(char) < 32 for char in name)):
        raise ValueError('Invalid capability asset name')
    return name


def _asset_key(kind, name):
    folder = _KINDS[kind]
    name = _asset_name(name)
    suffix = _SUFFIXES.get(folder, '')
    if suffix and not name.endswith(suffix):
        name += suffix
    return f'{folder}/{name}'


def _skip(name):
    return name in _IGNORED or name.startswith('.tower-skill-') or name.endswith('.pyc')


def _repo_address(url):
    if not url:
        return ''
    if not isinstance(url, str) or url.startswith('-') or any(ord(char) < 32 for char in url):
        raise ValueError('Invalid capability Git URL')
    if '://' in url:
        parts = urlsplit(url)
        if parts.scheme == 'file' and parts.netloc in ('', 'localhost'):
            return str(Path(parts.path).resolve())
        if parts.scheme not in ('https', 'http', 'ssh') or not parts.hostname:
            raise ValueError('Unsupported capability Git URL')
        if parts.password or (parts.scheme in ('https', 'http') and parts.username) or parts.query or parts.fragment:
            raise ValueError('Use the Git credential helper or SSH credentials')
        return f'{parts.hostname.lower()}:{parts.port or ""}:{parts.path.strip("/").removesuffix(".git")}'
    if Path(url).is_absolute():
        return str(Path(url).resolve())
    if re.fullmatch(r'(?:[\w.-]+@)?[\w.-]+:[^:]+', url):
        host, path = url.split(':', 1)
        return f'{host.rsplit("@", 1)[-1].lower()}::{path.strip("/").removesuffix(".git")}'
    raise ValueError('Use an absolute path, HTTPS URL or SSH Git address')


def _is_pull_only(repo) -> bool:
    return repo.get('sync_mode', 'bidirectional') == 'pull_only'


def _validate_config(config):
    repos = config.get('repos')
    if not isinstance(repos, dict) or set(repos) != set(models.SCOPES):
        raise ValueError('Capability Sync needs separate company and personal repository settings')
    addresses = []
    for repo in repos.values():
        if not isinstance(repo, dict) or not isinstance(repo.get('enabled'), bool):
            raise ValueError('Invalid capability repository settings')
        if repo.get('sync_mode', 'bidirectional') not in models.SYNC_MODES:
            raise ValueError('Invalid capability sync mode')
        url = repo.get('url')
        if not isinstance(url, str) or (repo['enabled'] and not url):
            raise ValueError('An enabled repository needs a Git URL')
        address = _repo_address(url)
        if address:
            addresses.append(address)
        branch = repo.get('branch')
        if (not isinstance(branch, str) or not branch or branch.startswith('-') or
                branch == 'tower-status' or branch.startswith(models.STATUS_BRANCH_PREFIX)):
            raise ValueError('Invalid capability sync branch')
    if len(addresses) != len(set(addresses)):
        raise ValueError('Company and personal capabilities require separate Git repositories')
    for key in ('enabled', 'auto_sync', 'cli_auto_align', 'global_rules_enabled'):
        if not isinstance(config.get(key), bool):
            raise ValueError('Expected a boolean capability setting')
    for key in ('poll_interval_sec', 'debounce_sec'):
        value = config.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            raise ValueError('Invalid capability poll timing')
        if value < (0 if key == 'debounce_sec' else 0.05):
            raise ValueError('Invalid capability poll timing')


def _subscribed(config):
    if not config['enabled']:
        return {}
    return {scope: settings for scope, settings in config['repos'].items()
            if settings.get('enabled') and settings.get('url')}


def _optional_extras():
    module = f'{__package__}.plugins_cli_rules'
    try:
        return import_module(module)
    except ModuleNotFoundError as exc:
        if exc.name != module:
            raise
        return None


def _error(code, **info):
    return {'ok': False, 'error': code, **info}


def _reload_boundaries(config):
    return {host: {kind: {**rule, 'boundary': rule.get('value', rule.get('boundary'))}
                   for kind, rule in entries.items()}
            for host, entries in config['host_reload_matrix'].items()}


class CapabilitySyncService:
    def __init__(self, data_dir: Path | None = None, home: Path | None = None,
                 is_idle_fn=None, on_change=None):
        self.data_dir = Path(data_dir).resolve() if data_dir is not None else None
        self.home = Path(home or Path.home()).resolve()
        self.is_idle_fn = is_idle_fn or (lambda: False)
        self.on_change = on_change
        self._lock = threading.RLock()
        self._snapshot_lock = threading.Lock()
        self._snapshot = None
        self._lifecycle = threading.RLock()
        self._wake = threading.Event()
        self._stopping = threading.Event()
        self._thread = None
        self._revision = 0
        self._observed = None
        self._writing = False

    @property
    def root(self):
        return models.capability_sync_root(self.data_dir)

    def _repo(self, scope):
        if scope not in models.SCOPES:
            raise ValueError('Unknown capability scope')
        return self.root / 'repos' / scope

    def _host_roots(self):
        return {host: self.home / relative for host, relative in models.HOST_SKILL_DIRS.items()}

    def _notify(self):
        if self.on_change is not None:
            try:
                self.on_change()
            except Exception:
                _LOG.warning('Capability Sync change notification failed', exc_info=True)

    def start(self):
        with self._lifecycle:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stopping.clear()
            self._wake.clear()
            self._thread = threading.Thread(target=self._watch, name='capability-sync', daemon=True)
            self._thread.start()

    def stop(self):
        with self._lifecycle:
            self._stopping.set()
            self._wake.set()
            worker = self._thread
        if worker is not None and worker is not threading.current_thread():
            worker.join(timeout=1)

    def _fingerprint(self, repos):
        roots = list(self._host_roots().values())
        roots.extend(self._repo(scope) / folder for scope in repos for folder in _KINDS.values())
        roots.extend(self.home / relative for names in scanner._RULE_PATHS.values() for relative in names)
        result = {}

        seen = set()
        stack = [(root, None) for root in dict.fromkeys(os.path.abspath(str(root)) for root in roots)]
        while stack:
            if self._stopping.is_set():
                return result
            current, info = stack.pop()
            if current in seen:
                continue
            seen.add(current)
            try:
                info = info if info is not None else os.lstat(current)
            except OSError:
                continue
            result[current] = (info.st_mode, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
            if not stat.S_ISDIR(info.st_mode):
                continue
            try:
                with os.scandir(current) as entries:
                    for entry in entries:
                        if self._stopping.is_set():
                            return result
                        if _skip(entry.name):
                            continue
                        try:
                            info = entry.stat(follow_symlinks=False)
                        except OSError:
                            continue
                        result[entry.path] = (info.st_mode, info.st_ino, info.st_size,
                                              info.st_mtime_ns, info.st_ctime_ns)
                        if stat.S_ISDIR(info.st_mode):
                            # Carry directory metadata to avoid a second stat.
                            stack.append((entry.path, info))
            except OSError:
                continue
        return result

    def _watch(self):
        last_mono, last_wall = time.monotonic(), time.time()
        next_remote = last_mono
        seen_revision = -1
        due = None
        while not self._stopping.is_set():
            self._wake.clear()
            timeout = LOCAL_WATCH_INTERVAL
            try:
                with self._lock:
                    config = models.load_config(self.data_dir)
                    repos = _subscribed(config)
                    any_writable = any(not _is_pull_only(repo) for repo in repos.values())
                    enabled = bool(repos and config['auto_sync'])
                    interval = config['poll_interval_sec']
                    revision = self._revision
                    writing = self._writing
                timeout = min(LOCAL_WATCH_INTERVAL, interval)
                signature = self._fingerprint(repos) if enabled and any_writable and not writing else None
                with self._lock:
                    now, wall = time.monotonic(), time.time()
                    resumed = abs((wall - last_wall) - (now - last_mono)) > 60 or now - last_mono > 62
                    last_mono, last_wall = now, wall
                    trigger = None
                    valid = revision == self._revision and not writing and not self._writing
                    if valid and seen_revision != revision:
                        seen_revision = revision
                        next_remote, due = now, None
                    if valid and enabled:
                        if any_writable:
                            previous = self._observed
                            self._observed = signature
                            if previous is not None and signature != previous:
                                due = now + config['debounce_sec']
                        else:
                            due = None
                        if resumed:
                            trigger = 'resume'
                        elif due is not None and due <= now:
                            trigger = 'local_change'
                        elif now >= next_remote and due is None:
                            trigger = 'poll'
                        if due is not None:
                            timeout = min(timeout, max(0.05, due - now))
                    else:
                        next_remote, due = now, None
                if trigger is not None and not self._stopping.is_set():
                    self.sync_now(trigger=trigger)
                    due = None
                    timeout = min(LOCAL_WATCH_INTERVAL, interval)
                    next_remote = time.monotonic() + interval
                    last_mono, last_wall = time.monotonic(), time.time()
            except (OSError, ValueError, RuntimeError):
                _LOG.warning('Capability Sync background check failed', exc_info=True)
            self._wake.wait(timeout=timeout)

    def _assets(self, scope):
        repo = self._repo(scope)
        if repo.resolve() != repo.absolute() or (repo / '.git').is_symlink():
            raise ValueError('A capability checkout must be a physical directory')
        assets = {}
        for folder in _KINDS.values():
            parent = repo / folder
            if parent.is_symlink():
                raise ValueError('A capability asset directory must not be a symlink')
            if not parent.is_dir():
                continue
            suffix = _SUFFIXES.get(folder)
            for path in sorted(parent.iterdir()):
                if path.name.startswith('.') or _skip(path.name):
                    continue
                if suffix:
                    if not path.name.endswith(suffix):
                        continue
                elif path.is_file() and not path.is_symlink():
                    continue
                assets[f'{folder}/{path.name}'] = path
        return assets

    def _hashes(self, assets):
        hashes = {}
        for key, path in assets.items():
            try:
                hashes[key] = scanner.normalize_tree_hash(path)[0]
            except (OSError, RuntimeError, ValueError):
                hashes[key] = None
        return hashes

    def _host_skills(self):
        groups = {}
        for root in self._host_roots().values():
            if root.resolve() != root or not root.is_dir():
                continue
            for path in sorted(root.iterdir()):
                if (not path.name.startswith('.') and not path.is_symlink() and path.is_dir()
                        and (path / 'SKILL.md').is_file() and not (path / 'SKILL.md').is_symlink()):
                    groups.setdefault(path.name, []).append(path)
        return groups

    def _waiver_path(self, scope, key):
        folder, name = key.split('/')
        if folder not in _KINDS.values():
            raise ValueError('Invalid waiver asset')
        directory = self._repo(scope) / 'waivers'
        if directory.resolve() != directory.absolute():
            raise ValueError('Unsafe waiver directory')
        return directory / f'{folder}--{_asset_name(name)}.json'

    def _waived_hashes(self, scope, asset=None):
        directory = self._repo(scope) / 'waivers'
        if directory.resolve() != directory.absolute():
            return {}
        return scanner.load_waived_hashes(directory, scope=scope, asset=asset)

    def _write_waiver(self, scope, key, waivable_files):
        path = self._waiver_path(scope, key)
        path.parent.mkdir(exist_ok=True)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            if path.is_symlink() or (path.exists() and not path.is_file()):
                raise ValueError('Unsafe waiver file')
            record = {'kind': 'heuristic_credential_waiver', 'scope': scope, 'asset': key,
                      'files': waivable_files}
            models._write(directory, path.name, json.dumps(record, sort_keys=True) + '\n')
        finally:
            os.close(directory)

    def _install_asset(self, scope, key, source=None, *, content=None, files=None, replace=False,
                       allow_heuristic_waiver=False):
        folder, name = key.split('/')
        target = self._repo(scope) / folder / name
        if target.parent.resolve() != target.parent.absolute():
            return _error('unsafe_asset_path')
        # Build and validate the exact candidate before creating its canonical name.
        staging_root = self.root / 'staging'
        staging_root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix='asset-', dir=staging_root) as directory:
            staged = Path(directory) / name
            if source is not None:
                if source.is_symlink():
                    return _error('unsafe_asset_path')
                if folder == 'rules':
                    if not source.is_file():
                        return _error('invalid_initialization_plan')
                    shutil.copy2(source, staged)
                elif source.is_dir():
                    shutil.copytree(source, staged, symlinks=True,
                                    ignore=lambda _path, names: [item for item in names if _skip(item)])
                else:
                    shutil.copy2(source, staged)
            elif folder == 'skills':
                staged.mkdir()
                (staged / 'SKILL.md').write_text(content, encoding='utf-8')
                for relative, value in (files or {}).items():
                    parts = PurePosixPath(relative)
                    if not parts.parts or parts.is_absolute() or '..' in parts.parts or any(
                        part == '.git' or '\\' in part for part in parts.parts
                    ) or parts == PurePosixPath('SKILL.md'):
                        raise ValueError('Invalid Skill attachment path')
                    destination = staged.joinpath(*parts.parts)
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    destination.write_bytes(value if isinstance(value, bytes) else value.encode('utf-8'))
            else:
                staged.write_text(content, encoding='utf-8')
            waived = self._waived_hashes(scope, key)
            gate = scanner.run_safety_gate(staged, scope=scope, waived_hashes=waived)
            new_waiver = None
            if not gate['ok'] and allow_heuristic_waiver and not gate['has_non_waivable'] and gate['waivable_files']:
                new_waiver = {**waived, **gate['waivable_files']}
                gate = scanner.run_safety_gate(staged, scope=scope, waived_hashes=new_waiver)
            if not gate['ok']:
                return _error('safety_gate', blocked=gate['blocked'])
            if target.exists() or target.is_symlink():
                if not replace:
                    if self._hashes({key: target}) == self._hashes({key: staged}):
                        if new_waiver:
                            self._write_waiver(scope, key, new_waiver)
                        return {'ok': True, 'asset': key, 'unchanged': True}
                    return _error('asset_exists', asset=key)
                backup = self._preserve_for_replacement(target, scope)
                try:
                    if new_waiver:
                        self._write_waiver(scope, key, new_waiver)
                    staged.rename(target)
                except (OSError, ValueError):
                    if not target.exists() and not target.is_symlink():
                        backup.rename(target)
                    raise
                return {'ok': True, 'asset': key}
            target.parent.mkdir(parents=True, exist_ok=True)
            if new_waiver:
                self._write_waiver(scope, key, new_waiver)
            staged.rename(target)
        return {'ok': True, 'asset': key}

    def _preserve_for_replacement(self, target, scope):
        backup_root = self.root / 'replacement-backups' / scope
        backup_root.mkdir(parents=True, exist_ok=True)
        destination = Path(tempfile.mkdtemp(prefix='asset-', dir=backup_root)) / target.name
        target.rename(destination)
        return destination

    def _collect_skills(self, repos, baseline, *, pull_only_scopes=()):
        quarantine = models.load_quarantine(self.data_dir)
        host_skills = self._host_skills()
        known = {key for scope in models.SCOPES for key in self._assets(scope)}
        for name, sources in host_skills.items():
            key = _asset_key('skill', name)
            if key in known or scanner._upstream_cli(name):
                quarantine.pop(name, None)
                continue
            previous = quarantine.get(name, {})
            if previous.get('ignored'):
                continue
            decisions = {
                scanner.resolve_asset_scope(name, path, baseline=baseline, repos_root=self.root / 'repos')
                for path in sources
            }
            attributed = {scope for scope, _ in decisions}
            scope = next(iter(attributed)) if len(attributed) == 1 else None
            if scope in pull_only_scopes:
                continue
            if scope and key in baseline.get(scope, {}).get('assets', {}):
                reason = 'canonical_removed'
            elif scope in repos:
                digests = set(self._hashes({str(path): path for path in sources}).values())
                if len(digests) == 1 and None not in digests:
                    result = self._install_asset(scope, key, sources[0])
                    if result['ok']:
                        quarantine.pop(name, None)
                        continue
                    reason = result['error']
                else:
                    reason = 'divergent_sources'
            else:
                reason = 'scope_unavailable' if scope else 'unattributed'
            quarantine[name] = {'name': name, 'sources': [str(path) for path in sources], 'reason': reason,
                                **({'scope': scope} if scope else {})}
        quarantine = {name: row for name, row in quarantine.items() if name in host_skills}
        models.save_quarantine(quarantine, self.data_dir)
        return quarantine

    def _gate(self, scope, assets, old_hashes):
        deleted = len(old_hashes.keys() - assets.keys())
        blocked = []
        if deleted:
            deletion = scanner.run_safety_gate(
                self._repo(scope), scope=scope, deleted_count=deleted, total_managed=len(old_hashes))
            if deletion['mass_delete_blocked']:
                blocked.append({'reason': 'mass_delete', 'count': deleted})
        for key, path in assets.items():
            blocked.extend({'asset': key, **row}
                           for row in scanner.run_safety_gate(
                               path, scope=scope, waived_hashes=self._waived_hashes(scope, key))['blocked'])
        return blocked

    def _capture_new_assets(self, checkout, branch, assets, scope):
        """Keep a recoverable local commit for assets Git has never tracked."""
        with git_engine._locked_repo(checkout, branch):
            head = git_engine._oid(checkout, 'HEAD^{commit}')
            tracked = git_engine._assets(git_engine._entries(checkout, head))
            new_assets = assets.keys() - tracked.keys()
            if not new_assets:
                return
            with tempfile.TemporaryDirectory(prefix='capture-', dir=self.root) as directory:
                staging = Path(directory)
                index = staging / 'index'
                git_engine._git(checkout, 'read-tree', head or '--empty', index=index)
                for key in sorted(new_assets):
                    # Copy first so the files validated here are the files
                    # captured in the private commit, even during host edits.
                    source = assets[key]
                    if source.is_symlink():
                        raise ValueError('Unexpected capability symlink')
                    snapshot = staging / 'files' / key
                    snapshot.parent.mkdir(parents=True, exist_ok=True)
                    if source.is_dir():
                        shutil.copytree(source, snapshot, symlinks=True,
                                        ignore=lambda _path, names: [name for name in names if _skip(name)])
                    else:
                        shutil.copy2(source, snapshot)
                    if not scanner.run_safety_gate(
                        snapshot, scope=scope, waived_hashes=self._waived_hashes(scope, key)
                    )['ok']:
                        raise ValueError('New capability changed during capture')
                    entries = []
                    paths = (snapshot, ) if snapshot.is_file() else sorted(snapshot.rglob('*'))
                    for path in paths:
                        if path.is_symlink():
                            mode, content = '120000', os.fsencode(os.readlink(path))
                        elif path.is_file():
                            mode = '100755' if path.stat().st_mode & 0o100 else '100644'
                            content = path.read_bytes()
                        else:
                            continue
                        oid = git_engine._output(checkout, 'hash-object', '-w', '--stdin', data=content).strip()
                        relative = os.fsencode(path.relative_to(staging / 'files').as_posix())
                        entries.append(mode.encode() + b' ' + oid + b'\t' + relative + b'\0')
                    if entries:
                        git_engine._git(checkout, 'update-index', '-z', '--index-info',
                                        data=b''.join(entries), index=index)
                tree = git_engine._output(checkout, 'write-tree', index=index).strip().decode('ascii')
                commit = git_engine._commit(checkout, tree, head, 'Capture new Tower capabilities')
            git_engine._git(checkout, 'reset', '--mixed', '--quiet', commit)
            git_engine._git(checkout, 'update-ref', f'refs/tower-sync/pending/{branch}', commit)

    def _archive_displaced_skill(self, host, path, backup, target):
        scope, kind, name = target.relative_to(self.root / 'repos').parts
        if scope not in models.SCOPES or kind != 'skills':
            raise ValueError('Invalid displaced Skill destination')
        asset = f'skills/{name}'
        parent = self.root / 'conflicts' / scope / asset
        projector._physical_directory(parent, create=True)
        with tempfile.TemporaryDirectory(prefix='.displaced-', dir=parent) as temp:
            staged = Path(temp) / 'archive'
            local = staged / 'local' / asset
            local.parent.mkdir(parents=True)
            original = projector._fingerprint(backup)
            projector._copy_entry(backup, local)
            if projector._fingerprint(local) != original:
                raise ValueError('Displaced Skill archive could not be verified')
            modes = {}
            for relative, entry in original[0].items():
                if entry[0] != 'directory':
                    key = f'{asset}/{relative}' if relative else asset
                    modes[key] = '120000' if entry[0] == 'link' else '100755' if entry[2] else '100644'
            metadata = {'asset': asset, 'scope': scope, 'host': host, 'local_modes': modes}
            if backup.is_symlink():
                try:
                    referent = projector._skill_directory(path)
                except (OSError, RuntimeError, ValueError):
                    referent = None
                if referent is not None and not staged.is_relative_to(referent):
                    if path.readlink() != backup.readlink():
                        raise ValueError('Displaced Skill link changed during backup')
                    snapshot = projector._fingerprint(referent)
                    payload = staged / 'referent'
                    projector._copy_entry(referent, payload)
                    if (projector._fingerprint(payload) != snapshot
                            or projector._fingerprint(referent) != snapshot
                            or path.resolve(strict=True) != referent):
                        raise ValueError('Displaced Skill link target changed during backup')
                    metadata['has_referent'] = True
                    repos = self.root / 'repos'
                    if referent.is_relative_to(repos):
                        metadata['referent_scope'] = referent.relative_to(repos).parts[0]
            (staged / 'conflict.json').write_text(json.dumps(metadata, ensure_ascii=False), encoding='utf-8')
            destination = parent / f'displaced-{host}-{time.time_ns()}'
            projector._rename(staged, destination, exchange=False)
        return destination

    @staticmethod
    def _keep_conflict_backups(primary, additional):
        paths = [*primary.get('additional_backups', []), additional.get('backup_path'),
                 *additional.get('additional_backups', [])]
        primary['additional_backups'] = list(dict.fromkeys(
            path for path in paths if path and path != primary.get('backup_path')))

    def _record_displaced_skills(self, rows):
        if not any(row.get('archive_path') for row in rows):
            return
        conflicts = models.load_conflicts(self.data_dir)
        for row in rows:
            if not row.get('archive_path'):
                continue
            scope, _, name = Path(row['active_source']).relative_to(self.root / 'repos').parts
            asset = f'skills/{name}'
            record = {
                'kind': 'divergent_local_displaced', 'scope': scope, 'asset': asset,
                'host': row['host'], 'displaced': True,
                'reason': '本地差异副本已移出宿主目录并备份，当前仅 Tower 唯一源生效',
                'backup_path': row['archive_path'], 'active_source': row['active_source'],
                'additional_backups': [],
            }
            items = conflicts.setdefault(scope, {})
            if asset in items:
                self._keep_conflict_backups(items[asset], record)
            else:
                items[asset] = record
        models.save_conflicts(conflicts, self.data_dir)

    def _project(self, repos, *, adopt=True):
        canonical = {}
        collisions = []
        for scope in models.SCOPES:
            if scope not in repos:
                continue
            for key, path in self._assets(scope).items():
                if not key.startswith('skills/') or path.is_symlink() or not path.is_dir():
                    continue
                prior = canonical.setdefault(path.name, path)
                if prior != path:
                    collisions.append({'asset': key, 'reason': 'duplicate_scope'})
        kwargs = {
            'canonical_skills': canonical, 'host_roots': self._host_roots(),
            'managed_links': models.load_managed_links(self.data_dir), 'backup_root': self.root / 'dedup-backups',
        }
        self._writing = True
        try:
            first = projector.project_skills(**kwargs, force_replace_duplicates=adopt,
                                             archive_displaced=self._archive_displaced_skill)
            self._record_displaced_skills(first['divergent_conflicts'])
            models.save_managed_links(first['managed_links'], self.data_dir)
            kwargs['managed_links'] = first['managed_links']
            second = projector.consolidate_duplicates(**kwargs, include_canonical=False)
            models.save_managed_links(second['managed_links'], self.data_dir)
            return {
                'ok': not first['errors'] and not second['errors'],
                'cleaned_count': first['cleaned_count'] + second['cleaned_count'],
                'released_bytes': first['released_bytes'] + second['released_bytes'],
                'projected': first['projected'] + second['projected'],
                'removed': first['removed'] + second['removed'],
                'backup_path': second['backup_path'] or first['backup_path'],
                'backup_paths': sorted({path for path in (first['backup_path'], second['backup_path']) if path}),
                'divergent_conflicts': first['divergent_conflicts'] + second['divergent_conflicts'],
                'errors': first['errors'] + second['errors'],
                'scope_collisions': collisions,
                'duplicate_count': self._duplicate_count(),
            }
        finally:
            self._writing = False

    def _collect_extras(self, module, state, config, repos):
        if module is None:
            return
        plugins = module.sync_host_plugins(
            self.root / 'repos', home=self.home, enabled_scopes=repos,
            managed_links=state.get('managed_plugins', {}), direction='collect')
        state['managed_plugins'] = plugins['managed_links']
        if config['global_rules_enabled']:
            previous = state.get('rule_baselines', {})
            report = module.extract_rule_block_edits(self.home, enabled_scopes=repos, baseline_rules=previous)
            state['rule_collection'] = report
            for scope, text in report['edits'].items():
                key = 'rules/global.md'
                target = self._repo(scope) / key
                prior = previous[scope]
                expected = prior.get('text') if isinstance(prior, dict) else prior
                current = target.read_text(encoding='utf-8') if target.is_file() and not target.is_symlink() else None
                if current is None or (current.rstrip() != expected.rstrip() and current.rstrip() != text.rstrip()):
                    report['conflicts'].append({'scope': scope, 'reason': 'simultaneous_rule_edits'})
                    continue
                installed = self._install_asset(scope, key, content=text, replace=True)
                if not installed['ok']:
                    report['errors'].append({'scope': scope, 'reason': installed['error']})

    def _project_extras(self, module, state, config, repos, run_cli_reconcile):
        if module is None:
            return
        plugins = module.sync_host_plugins(
            self.root / 'repos', home=self.home, enabled_scopes=repos,
            managed_links=state.get('managed_plugins', {}), direction='project')
        state['managed_plugins'] = plugins['managed_links']
        state['plugins'] = {key: value for key, value in plugins.items() if key != 'managed_links'}
        if config['global_rules_enabled']:
            baselines = state.get('rule_baselines', {})
            comparison = dict(baselines)
            collection = state.get('rule_collection', {})
            conflicted = {row.get('scope') for row in (*collection.get('conflicts', []),
                                                       *collection.get('errors', []))}
            for scope, text in collection.get('edits', {}).items():
                if scope not in conflicted:
                    previous = baselines[scope]
                    comparison[scope] = {'text': previous.get('text') if isinstance(previous, dict) else previous,
                                         'hash': hashlib.sha256(text.encode()).hexdigest()}
            state['rules'] = module.sync_global_rules(
                self.root / 'repos', home=self.home, enabled_scopes=repos, baseline_rules=comparison)
            state['rule_baselines'] = {
                scope: path.read_text(encoding='utf-8') for scope in repos
                if (path := self._repo(scope) / 'rules/global.md').is_file() and not path.is_symlink()
            }
        state['clis'] = self._reconcile_clis(module, repos, state, apply_changes=(
            run_cli_reconcile and config['cli_auto_align'] and self.is_idle_fn()))

    def _reconcile_clis(self, module, repos, state, *, apply_changes, force_probe=False):
        recipes = module.load_cli_recipes(self.root / 'repos', enabled_scopes=repos)
        backoff = state.setdefault('cli_backoff', {})
        now = time.time()
        options = {'bundled_bin_dir': self.home / '.local/bin'}
        active, waiting = [], []
        deferred = []
        for recipe in recipes:
            if not module._recipe_matches_platform(recipe):
                active.append(recipe)
                continue
            key = f"{recipe['scope']}/{recipe['name']}"
            entry = backoff.get(key, {})
            deadline = max(entry.get('next_retry_at') or 0, entry.get('retry_after') or 0)
            if deadline <= now:
                active.append(recipe)
                continue
            waiting.append(recipe)
            entry['retry_after'] = deadline
            previous = entry.get('status')
            deferred.append({
                'status': 'error', 'installed_version': None, 'auth_ok': None,
                'min_version': recipe.get('min_version'), **(previous if isinstance(previous, dict) else {}),
                'name': recipe['name'], 'scope': recipe['scope'], 'manager': recipe['manager'],
                'message': 'retry_deferred', 'retry_after': deadline,
            })
        if apply_changes:
            health = module.reconcile_cli_recipes(
                recipes, backoff_state=backoff, now_ts=now, **options)
            if force_probe and waiting:
                fresh = module.check_cli_recipes(waiting, **options)
                waiting_keys = {(row['scope'], row['name']) for row in fresh}
                health = [row for row in health if (row['scope'], row['name']) not in waiting_keys] + fresh
        elif force_probe:
            health = module.check_cli_recipes(recipes, **options)
        else:
            health = (module.check_cli_recipes(active, **options) if active else []) + deferred
        for row in health:
            if row['status'] == 'not_applicable' or (force_probe and row['status'] in ('ready', 'auth_required')):
                key = f"{row['scope']}/{row['name']}"
                entry = backoff.pop(key, {})
                if 'script_digest' in entry:
                    backoff[key] = {'script_digest': entry['script_digest']}
        return {'ok': not any(row.get('status') == 'error' for row in health), 'scopes': {
            scope: {'recipes': [row for row in health if row.get('scope') == scope]} for scope in repos}}

    def _sync_scope(self, scope, repo, baseline, pending, device_id):
        checkout = self._repo(scope)
        if _is_pull_only(repo):
            commit = baseline.get('commit')
            if (commit and not pending and (checkout / '.git').is_dir()
                    and git_engine._oid(checkout, 'HEAD^{commit}') == commit
                    and not git_engine._oid(checkout, f"refs/tower-sync/pending/{repo['branch']}")
                    and not git_engine._output(checkout, 'status', '--porcelain', '-z', '--untracked-files=all')):
                refs = git_engine._output(
                    checkout, 'ls-remote', '--refs', '--', repo['url'], f"refs/heads/{repo['branch']}")
                if refs.split(b'\t', 1)[0].decode('ascii') == commit:
                    return {'ok': True, 'files_synced': True, 'local_commit': commit,
                            'baseline': {'commit': commit}, 'pending_publish': False,
                            'pending_local': {}, 'conflicts': [], 'push_attempts': 0}
            return git_engine.sync_repo(
                checkout, repo_url=repo['url'], scope=scope, sync_branch=repo['branch'], baseline=baseline,
                pending_local=pending, conflicts_store=self.root / 'conflicts', device_id=device_id,
                pull_only=True)
        assets = self._assets(scope)
        old = baseline.get('assets', {})
        if baseline.get('commit') and not pending and self._hashes(assets) == old:
            try:
                refs = git_engine._output(
                    checkout, 'ls-remote', '--exit-code', '--refs', '--',
                    repo['url'], f"refs/heads/{repo['branch']}")
            except git_engine.GitError as exc:
                return exc.as_result()
            if (refs.split(b'\t', 1)[0].decode('ascii') == baseline['commit']
                    and not git_engine._output(
                        checkout, 'status', '--porcelain', '-z', '--', *_KINDS.values(), 'waivers')):
                return {'ok': True, 'files_synced': True, 'local_commit': baseline['commit'],
                        'baseline': {'commit': baseline['commit']}, 'pending_publish': False, 'conflicts': []}
        blocked = self._gate(scope, assets, old)
        if blocked:
            return _error('safety_gate', blocked=blocked, pending_publish=True,
                          pending_local={'blocked': blocked}, files_synced=False, baseline=baseline,
                          gate_blocked=True, gate_report={'ok': False, 'blocked': blocked})
        if assets:
            self._capture_new_assets(checkout, repo['branch'], assets, scope)
        return git_engine.sync_repo(
            checkout, repo_url=repo['url'], scope=scope, sync_branch=repo['branch'], baseline=baseline,
            pending_local=pending, conflicts_store=self.root / 'conflicts', device_id=device_id,
            pre_push_check=self._pre_push_check)

    @staticmethod
    def _pre_push_check(scope, staged_root, deleted_count, total_managed):
        waived = scanner.load_waived_hashes(staged_root / 'waivers', scope=scope)
        return scanner.run_safety_gate(staged_root, scope=scope, deleted_count=deleted_count,
                                       total_managed=total_managed, waived_hashes=waived)

    @staticmethod
    def _cli_entries(state, scope):
        return {row['name']: row for row in state.get('clis', {}).get('scopes', {}).get(scope, {}).get('recipes', [])
                if row.get('scope') == scope and row.get('name')}

    def _device_payload(self, scope, result, config, state, conflicts, quarantine):
        repo = self._repo(scope)
        # Share only asset names already reachable from this repository's
        # published branch. A blocked local name belongs only on this device.
        published = result.get('baseline', {}).get('commit')
        try:
            assets = sorted(git_engine._assets(git_engine._entries(repo, published))) if published else []
        except git_engine.GitError:
            assets = []
        counts = {folder: sum(key.startswith(folder + '/') for key in assets) for folder in _KINDS.values()}
        stats = state.get('dedup', {})
        managed = models.load_managed_links(self.data_dir)
        cleaned = sum(bool(row.get('backup')) for row in managed.values()
                      if Path(row['target']).is_relative_to(repo))
        cli = state.get('clis', {}).get('scopes', {}).get(scope, {})
        payload = {
            'device_name': socket.gethostname(), 'arch': platform.machine(),
            'scope': scope, 'sync_mode': config['repos'][scope].get('sync_mode', 'bidirectional'),
            'timestamp': int(time.time() * 1000),
            'files_synced': result.get('local_commit') if result.get('files_synced') else None,
            'version': result.get('local_commit'), 'host_reload_boundary': _reload_boundaries(config),
            'skills_count': counts['skills'], 'plugins_count': counts['plugins'], 'clis_count': counts['clis'],
            'asset_counts': counts, 'conflict_count': len(conflicts),
            'quarantine_count': sum(row.get('scope') == scope and not row.get('ignored')
                                    for row in quarantine.values()),
            'dedup_count': cleaned, 'cli_health': self._cli_summary(cli),
            'pending_publish': bool(result.get('pending_publish')),
            'projection_ok': stats.get('ok', False),
            'skills': [], 'plugins': [], 'clis': [], 'details_truncated': False,
        }
        health = self._cli_entries(state, scope)
        # Use the exact JSON representation that the status publisher writes.
        # Reserve room for the device identifier, which the publisher adds.
        budget = git_engine._STATUS_MAX_BYTES - 256
        remaining = budget - len(json.dumps(payload, ensure_ascii=True))
        if remaining < 0:
            payload.update(host_reload_boundary={}, details_truncated=True)
            remaining = budget - len(json.dumps(payload, ensure_ascii=True))
        details = {folder: [] for folder in ('skills', 'plugins', 'clis')}
        skill_issues = {
            row['name']: row.get('reason', 'projection_conflict')
            for row in stats.get('divergent_conflicts', [])
            if (row.get('active_source') and Path(row['active_source']).is_relative_to(repo))
            or (not row.get('active_source') and state.get('dedup_scopes') == [scope])
        }
        plugin_issues = self._plugin_issues(state, scope)
        for key in assets:
            folder, name = key.split('/', 1)
            if folder not in details:
                continue
            if folder == 'clis':
                name = name.removesuffix('.json')
                status = health.get(name, {}).get('status')
                if status not in _CLI_STATUSES:
                    status = 'pending'
            else:
                issues = skill_issues if folder == 'skills' else plugin_issues
                status = 'error' if key in conflicts or name in issues else (
                    'synced' if result.get('files_synced') else 'pending')
            row = {'name': name, 'scope': scope, 'status': status}
            if status == 'error':
                reason = self._issue_code(conflicts.get(key, {}), 'sync_conflict') if key in conflicts else None
                if folder in ('skills', 'plugins'):
                    reason = reason or self._issue_code({'reason': issues.get(name)}, 'projection_conflict')
                elif folder == 'clis':
                    reason = self._issue_code(health.get(name, {}), 'cli_error')
                row['reason'] = reason
            details[folder].append(row)
        for group in zip_longest(*details.values()):
            for folder, row in zip(details, group):
                if row is None:
                    continue
                size = len(json.dumps(row, ensure_ascii=True)) + (2 if payload[folder] else 0)
                if size > remaining:
                    payload['details_truncated'] = True
                    continue
                payload[folder].append(row)
                remaining -= size
        return payload

    @staticmethod
    def _issue_code(row, fallback):
        for key in ('reason', 'kind', 'error'):
            value = row.get(key)
            if isinstance(value, str) and re.fullmatch(r'[a-z][a-z0-9_]{0,47}', value):
                return value
        return fallback

    def _plugin_issues(self, state, scope, *, include_unscoped=False):
        plugin = state.get('plugins', {})
        return {
            row.get('name') or Path(row.get('path') or '').name: self._issue_code(row, 'plugin_sync_failed')
            for row in (*plugin.get('conflicts', []), *plugin.get('errors', []))
            if row.get('scope') == scope or (include_unscoped and not row.get('scope'))
        }

    @staticmethod
    def _cli_summary(report):
        if not isinstance(report, dict):
            return {}
        entries = report.get('recipes', report.get('results', report.get('entries', [])))
        if isinstance(entries, dict):
            entries = list(entries.values())
        counts = {}
        for row in entries if isinstance(entries, list) else []:
            if isinstance(row, dict):
                status = row.get('status')
                if status in _CLI_STATUSES:
                    counts[status] = counts.get(status, 0) + 1
        return counts

    def _refresh_devices(self, state, scope, repo, payload, device_id, result):
        repo_state = state.setdefault('repos', {}).setdefault(scope, {})
        repo_state.update(payload)
        repo_state.update(last_sync_at=payload['timestamp'],
                          synced_at=payload['timestamp'] if payload['files_synced'] else repo_state.get('synced_at'),
                          blocked=result.get('blocked', []), last_error=result.get('error'))
        if result.get('gate_blocked'):
            repo_state['gate_blocked'] = True
            repo_state['gate_report'] = result['gate_report']
        else:
            repo_state.pop('gate_blocked', None)
            repo_state.pop('gate_report', None)
        repo_state['devices'] = []
        repo_state.update(status='unavailable', visibility='unavailable', available=False)
        if result.get('auth_error') or result.get('error') == 'missing_branch':
            return
        checkout = self._repo(scope)
        try:
            repo_state['devices'] = git_engine.fetch_device_statuses(checkout, repo_url=repo['url'])
        except (git_engine.GitError, OSError) as exc:
            repo_state['last_error'] = getattr(exc, 'code', 'local_io_error')
            return
        repo_state.update(status='available', visibility='available', available=True)
        published = git_engine.publish_device_status(
            checkout, repo_url=repo['url'], device_id=device_id, payload=payload)
        local = {**payload, 'device_id': device_id}
        if published['ok']:
            repo_state.pop('status_publish_error', None)
        else:
            repo_state['status_publish_error'] = published.get('error')
            if published.get('auth_error') and not _is_pull_only(repo):
                repo_state.update(status='unavailable', visibility='unavailable', available=False, devices=[])
                return
            local['status_publish_error'] = published.get('error')
        repo_state['devices'] = [row for row in repo_state['devices'] if row.get('device_id') != device_id]
        repo_state['devices'].append(local)

    def sync_now(self, trigger='manual', run_cli_reconcile=True):
        with self._write_view():
            config = models.load_config(self.data_dir)
            repos = _subscribed(config)
            if not repos:
                return _error('no_enabled_repositories')
            device_id = models.ensure_device_identity(self.data_dir)
            baseline = models.load_baseline(self.data_dir)
            pending = models.load_pending_publish(self.data_dir)
            conflicts = models.load_conflicts(self.data_dir)
            state = models.load_state(self.data_dir)
            module = _optional_extras()
            pull_only_scopes = {scope for scope, repo in repos.items() if _is_pull_only(repo)}
            writable_initialized = {
                scope: repo for scope, repo in repos.items()
                if scope not in pull_only_scopes and (baseline.get(scope, {}).get('commit') or self._assets(scope))
            }
            self._writing = True
            try:
                state.pop('rule_collection', None)
                if writable_initialized:
                    quarantine = self._collect_skills(
                        writable_initialized, baseline, pull_only_scopes=pull_only_scopes)
                    self._collect_extras(module, state, config, writable_initialized)
                else:
                    quarantine = models.load_quarantine(self.data_dir)
                results = {}
                for scope, repo in repos.items():
                    prior = baseline.get(scope, {})
                    try:
                        result = self._sync_scope(scope, repo, prior, pending.get(scope, {}), device_id)
                    except git_engine.GitError as exc:
                        result = exc.as_result()
                    except (OSError, RuntimeError, ValueError):
                        result = _error('local_asset_error')
                    results[scope] = result
                    if result.get('pending_publish'):
                        pending[scope] = result.get('pending_local') or {'pending': True}
                    elif result.get('ok'):
                        pending.pop(scope, None)
                    if result.get('files_synced'):
                        baseline[scope] = {**result['baseline'], 'assets': self._hashes(self._assets(scope))}
                    scope_conflicts = conflicts.setdefault(scope, {})
                    for record in result.get('conflicts', []):
                        previous = scope_conflicts.get(record['asset'], {})
                        if previous.get('displaced') or previous.get('additional_backups'):
                            self._keep_conflict_backups(record, previous)
                        scope_conflicts[record['asset']] = record
                    models.save_baseline(baseline, self.data_dir)
                    models.save_pending_publish(pending, self.data_dir)
                    models.save_conflicts(conflicts, self.data_dir)
                active_repos = {
                    scope: repo for scope, repo in repos.items()
                    if results[scope].get('files_synced') or baseline.get(scope, {}).get('commit')
                }
                if active_repos:
                    state['dedup'] = self._project(active_repos)
                    conflicts = models.load_conflicts(self.data_dir)
                    state['dedup_scopes'] = list(active_repos)
                    quarantine = {name: row for name, row in quarantine.items()
                                  if any(Path(source).is_dir() and not Path(source).is_symlink()
                                         for source in row.get('sources', []))}
                    if writable_initialized:
                        models.save_quarantine(quarantine, self.data_dir)
                    self._project_extras(module, state, config, active_repos, run_cli_reconcile)
                else:
                    state.setdefault('dedup', {'ok': True, 'duplicate_count': self._duplicate_count()})
                for scope, repo in repos.items():
                    result = results[scope]
                    payload = self._device_payload(scope, result, config, state, conflicts[scope], quarantine)
                    self._refresh_devices(state, scope, repo, payload, device_id, result)
                state.update(device_id=device_id, last_trigger=trigger, last_sync_at=int(time.time() * 1000))
                models.save_state(state, self.data_dir)
                self._observed = self._fingerprint(repos) if len(pull_only_scopes) < len(repos) else None
            finally:
                self._writing = False
                if threading.current_thread() is not self._thread:
                    self._wake.set()
        self._notify()
        return {'ok': state['dedup']['ok'] and all(result['ok'] for result in results.values()),
                'repos': results, 'dedup': state['dedup'], 'trigger': trigger}

    @staticmethod
    def _unavailable():
        return {'status': 'unavailable', 'visibility': 'unavailable', 'available': False, 'devices': []}

    @contextmanager
    def _write_view(self):
        with self._lock:
            if self._published_snapshot() is None:
                self._refresh_published_snapshot()
            try:
                yield
            finally:
                self._refresh_published_snapshot()

    def _published_snapshot(self):
        with self._snapshot_lock:
            return self._snapshot

    def _publish_snapshot(self, snapshot):
        with self._snapshot_lock:
            self._snapshot = snapshot

    def _refresh_published_snapshot(self):
        try:
            snapshot = self._read_views(self._duplicate_count())
        except (OSError, RuntimeError, ValueError):
            _LOG.warning('Could not refresh the Capability Sync read snapshot', exc_info=True)
            snapshot = None
        self._publish_snapshot(snapshot)

    def _read_snapshot(self, history_limit=_SNAPSHOT_HISTORY_LIMIT):
        # Keep the duplicate scan outside the lock, but skip it if a writer is
        # already active. Check again before reading the checkout.
        if self._lock.acquire(blocking=False):
            self._lock.release()
            duplicate_count = self._duplicate_count()
            if self._lock.acquire(blocking=False):
                try:
                    snapshot = self._read_views(duplicate_count, history_limit=history_limit)
                    self._publish_snapshot(snapshot)
                    return snapshot
                finally:
                    self._lock.release()
        snapshot = self._published_snapshot()
        if snapshot is not None:
            return snapshot
        return self._read_views(0, disk_only=True)

    def _read_views(self, duplicate_count, *, history_limit=_SNAPSHOT_HISTORY_LIMIT, disk_only=False):
        config = models.load_config(self.data_dir)
        state = models.load_state(self.data_dir)
        repos = _subscribed(config)
        shown = self._get_devices(state, repos)
        assets = self._get_assets(state, shown['repos'], duplicate_count, disk_only=disk_only)
        history = {} if disk_only else {
            scope: git_engine.list_history(self._repo(scope), limit=history_limit) for scope in repos
        }
        visible = [scope for scope, row in shown['repos'].items() if row['available']]
        status = {'config': config, **shown,
                  'inventory': assets['inventory'],
                  'cli_health': assets['cli_health'],
                  'quarantine': assets['quarantine'], 'conflicts': assets['conflicts'],
                  'dedup': assets['dedup'],
                  'history': {scope: history.get(scope, [])[:_STATUS_HISTORY_LIMIT] for scope in visible},
                  'device_id': state.get('device_id'), 'last_trigger': state.get('last_trigger'),
                  'last_sync_at': state.get('last_sync_at'), 'host_reload_boundary': _reload_boundaries(config)}
        return {'status': status, 'devices': shown, 'assets': assets, 'history': history}

    def get_devices(self):
        return deepcopy(self._read_snapshot()['devices'])

    def get_status(self):
        return deepcopy(self._read_snapshot()['status'])

    def _get_devices(self, state, repos):
        visible = {}
        devices = {}
        for scope in models.SCOPES:
            info = state.get('repos', {}).get(scope, {}) if scope in repos else {}
            if info.get('visibility') != 'available':
                visible[scope] = self._unavailable()
                continue
            visible[scope] = info
            for row in info.get('devices', []):
                if row.get('scope') != scope or not row.get('device_id'):
                    continue
                identity = row['device_id']
                device = devices.setdefault(identity, {
                    'device_id': identity, 'repos': {item: self._unavailable() for item in models.SCOPES},
                })
                timestamp = row.get('timestamp')
                if isinstance(timestamp, (int, float)) and timestamp >= device.get('timestamp', 0):
                    device.update(device_name=row.get('device_name'), arch=row.get('arch'), timestamp=timestamp)
                device['repos'][scope] = {**row, 'status': 'available',
                                         'visibility': 'available', 'available': True}
        return {'ok': True, 'repos': visible, 'devices': list(devices.values())}

    def _duplicate_count(self):
        return len(scanner.scan_duplicate_skills(self.home, data_dir=self.data_dir, include_hashes=False))

    def get_assets(self):
        assets = deepcopy(self._read_snapshot()['assets'])
        # Descriptions are only needed by the inventory view. Keep filesystem
        # reads outside the shared snapshot lock and off the status endpoint.
        for kind, folder in _KINDS.items():
            for row in assets['inventory'][folder]:
                path = self._repo(row['scope']) / row['asset']
                row.update(scanner.describe_capability(kind, path, name=row['name']))
                if kind == 'plugin':
                    row['hosts'] = scanner.describe_plugin_hosts(path)
        for row in assets['quarantine']:
            name = row['name']
            allowed = {root / name for root in self._host_roots().values()
                       if isinstance(name, str) and Path(name).name == name}
            for source in row.get('sources', []):
                path = Path(source)
                if path in allowed:
                    metadata = scanner.describe_capability('skill', path, name=name)
                    row.update(metadata)
                    if metadata.get('description'):
                        break
        return assets

    def _get_assets(self, state, status, duplicate_count, *, disk_only):
        baseline = models.load_baseline(self.data_dir)
        conflicts = models.load_conflicts(self.data_dir)
        pending = models.load_pending_publish(self.data_dir)
        quarantine = models.load_quarantine(self.data_dir)
        report = {folder: [] for folder in _KINDS.values()}
        for scope, repo in status.items():
            if disk_only or not repo.get('available'):
                continue
            cli = self._cli_entries(state, scope)
            plugin_issues = self._plugin_issues(state, scope, include_unscoped=all(
                other.get('available') for other in status.values()))
            for key in self._assets(scope):
                folder, name = key.split('/')
                row = {'scope': scope, 'name': name, 'asset': key,
                       'version': baseline.get(scope, {}).get('commit')}
                if folder == 'clis':
                    row['name'] = name.removesuffix('.json')
                    health = cli.get(row['name'], {})
                    row.update({field: health.get(field) for field in _CLI_FIELDS})
                elif folder == 'plugins':
                    issue = plugin_issues.get(name)
                    if key in conflicts.get(scope, {}):
                        issue = self._issue_code(conflicts[scope][key], 'sync_conflict')
                    row['status'] = 'error' if issue else 'synced'
                    if issue:
                        row['reason'] = issue
                report[folder].append(row)
        visible_scopes = {scope for scope, repo in status.items() if repo['available']}
        dedup = (state.get('dedup', {})
                 if set(state.get('dedup_scopes', models.SCOPES)) <= visible_scopes else {})
        report.update(
            ok=True, inventory={folder: report[folder] for folder in _KINDS.values()},
            dedup={**dedup, 'duplicate_count': duplicate_count},
            quarantine=[row for row in quarantine.values() if not row.get('ignored')
                        and (row.get('scope') is None or row.get('scope') in visible_scopes)],
            conflicts=[row for scope in visible_scopes for row in conflicts.get(scope, {}).values()],
            pending_publish={scope: pending[scope] for scope in visible_scopes if scope in pending},
            cli_health={scope: state.get('clis', {}).get('scopes', {}).get(scope, {})
                        for scope in visible_scopes},
        )
        return report

    def update_config(self, patch):
        with self._write_view():
            prior = models.load_config(self.data_dir)
            config = _merge_config(deepcopy(prior), patch)
            _validate_config(config)
            state = models.load_state(self.data_dir)
            for scope in models.SCOPES:
                previous, proposed = prior['repos'][scope], config['repos'][scope]
                rebound = any(previous[key] != proposed[key] for key in ('url', 'branch'))
                if rebound and previous['url'] and self._repo(scope).exists():
                    return _error('repository_binding_in_use', scope=scope)
                if rebound or previous['enabled'] != proposed['enabled'] or not config['enabled']:
                    state.setdefault('repos', {}).pop(scope, None)
            models.save_config(config, self.data_dir)
            models.save_state(state, self.data_dir)
            self._revision += 1
            self._wake.set()
        self._notify()
        return {'ok': True, 'config': config}

    def probe_repo(self, repo_url, sync_branch='main'):
        try:
            _repo_address(repo_url)
        except ValueError:
            return _error('invalid_repo_url')
        identity = models.ensure_device_identity(self.data_dir)
        return git_engine.probe_repo(repo_url, sync_branch=sync_branch, device_id=identity)

    def init_preview(self):
        inventory = scanner.scan_local_inventory(self.home, data_dir=self.data_dir)
        preview_id = hashlib.sha256(json.dumps(inventory, sort_keys=True).encode()).hexdigest()
        return {**inventory, 'preview_id': preview_id}

    def _init_branch(self, scope, repo):
        identity = models.ensure_device_identity(self.data_dir)
        result = git_engine.probe_repo(repo['url'], sync_branch=repo['branch'], device_id=identity)
        if result.get('error') != 'missing_branch':
            return result
        checkout = self._repo(scope)
        try:
            with git_engine._locked_repo(checkout, repo['branch']):
                ref = git_engine._asset_ref(checkout, repo['branch'])
                tree = git_engine._output(checkout, 'mktree', data=b'').strip().decode('ascii')
                commit = git_engine._commit(checkout, tree, None, 'Initialize Tower capabilities')
                git_engine._push(checkout, repo['url'], commit, ref)
        except git_engine.GitError as exc:
            if exc.code != 'non_fast_forward':
                return exc.as_result()
        return {'ok': True}

    @staticmethod
    def _scoped_selections(scope, rows):
        if isinstance(rows, dict):
            kinds = {**{kind: kind for kind in _KINDS}, **{value: key for key, value in _KINDS.items()}}
            for group, entries in rows.items():
                if group not in kinds or not isinstance(entries, list):
                    raise ValueError('Invalid capability assignment group')
                for row in entries:
                    if not isinstance(row, (str, dict)):
                        raise ValueError('Invalid capability assignment')
                    yield scope, {**({'name': row} if isinstance(row, str) else row), 'kind': kinds[group]}
        elif isinstance(rows, list):
            for row in rows:
                if not isinstance(row, (str, dict)):
                    raise ValueError('Invalid capability assignment')
                yield scope, {'name': row} if isinstance(row, str) else row
        else:
            raise ValueError('Invalid capability assignments')

    def _selections(self, plan):
        for scope in models.SCOPES:
            yield from self._scoped_selections(scope, plan.get(scope, []))
        assignments = plan.get('assignments', [])
        if isinstance(assignments, dict):
            for name, value in assignments.items():
                if name in models.SCOPES and isinstance(value, (list, dict)):
                    yield from self._scoped_selections(name, value)
                else:
                    yield value, {'name': name}
            return
        if not isinstance(assignments, list):
            raise ValueError('Invalid capability assignments')
        for row in assignments:
            yield row['scope'], row

    @staticmethod
    def _initialization_sources(inventory, kind, row):
        explicit = row.get('source_path', row.get('path'))
        candidates = [entry for entry in inventory[_KINDS[kind]] if entry['name'] == row['name']
                      and not entry.get('error') and (not explicit or entry['path'] == explicit)]
        physical = [entry for entry in candidates if not entry.get('is_symlink')]
        if physical or kind not in ('skill', 'plugin'):
            return physical
        return [entry for entry in candidates if entry.get('physical_path') and entry.get('tree_hash')
                and not entry.get('scope')]

    def _import_directory(self, scope, key, kind, entry):
        linked = entry.get('is_symlink')
        source = Path(entry['physical_path'] if linked else entry['path'])
        try:
            safe = (
                source.is_relative_to(self.home) and source.resolve(strict=True) == source
                and source.is_dir() and not source.is_symlink()
                and not source.is_relative_to((self.root / 'repos').resolve())
                and (not linked or Path(entry['path']).resolve(strict=True) == source)
            )
            marker = source / 'SKILL.md'
            if not safe or (kind == 'skill' and (marker.is_symlink() or not marker.is_file())):
                return _error('unsafe_asset_path')
        except (OSError, RuntimeError):
            return _error('unsafe_asset_path')
        return self._install_asset(scope, key, source)

    def init_apply(self, plan):
        try:
            nested = plan.get('plan', {})
            if not isinstance(nested, dict):
                raise ValueError('Invalid capability plan')
            plan = {**nested, **plan}
            selections = []
            rule_keys = set()
            for scope, row in self._selections(plan):
                if scope not in models.SCOPES:
                    raise ValueError('Invalid capability scope')
                name, kind = row['name'], row.get('kind', 'skill')
                if not isinstance(name, str) or not name:
                    raise ValueError('Invalid capability source name')
                key = _asset_key(kind, row.get('segment', 'global') if kind == 'rule' else name)
                if kind == 'rule':
                    if (scope, key) in rule_keys:
                        raise ValueError('Duplicate capability rule destination')
                    rule_keys.add((scope, key))
                selections.append((scope, row, key))
        except (AttributeError, KeyError, TypeError, ValueError):
            return _error('invalid_initialization_plan')
        with self._write_view():
            config = models.load_config(self.data_dir)
            if 'repos' in plan:
                _merge_config(config, {'enabled': True, 'repos': plan['repos']})
                _validate_config(config)
            for scope, _, _ in selections:
                if _is_pull_only(config['repos'][scope]):
                    return _error('repo_pull_only', scope=scope)
            inventory = self.init_preview() if selections else {}
            rule_sources = {}
            for scope, row, key in selections:
                if (scope, key) not in rule_keys:
                    continue
                paths = self._initialization_sources(inventory, 'rule', row)
                if (not paths or len({entry.get('tree_hash') for entry in paths}) != 1
                        or any(not Path(entry['path']).is_file() for entry in paths)):
                    return _error('invalid_initialization_plan')
                rule_sources[scope, key] = Path(paths[0]['path'])
            if 'repos' in plan:
                updated = self.update_config({'enabled': True, 'repos': plan['repos']})
                if not updated['ok']:
                    return updated
            repos = _subscribed(models.load_config(self.data_dir))
            if not repos:
                return _error('no_enabled_repositories')
            failures = {scope: result for scope, repo in repos.items()
                        if not _is_pull_only(repo) and not (result := self._init_branch(scope, repo))['ok']}
            if failures:
                return _error('repository_setup_failed', repos=failures)
            imports = []
            quarantine = models.load_quarantine(self.data_dir)
            for scope, row, key in selections:
                name, kind = row['name'], row.get('kind', 'skill')
                if scope not in repos:
                    imports.append(_error('scope_unavailable', scope=scope, name=name))
                    continue
                if kind == 'cli':
                    recipe = row.get('recipe')
                    result = (self._install_asset(scope, key, content=json.dumps(recipe, sort_keys=True) + '\n')
                              if isinstance(recipe, dict) else _error('recipe_required'))
                elif kind == 'rule':
                    result = self._install_asset(scope, key, rule_sources[scope, key])
                else:
                    paths = self._initialization_sources(inventory, kind, row)
                    unique = {entry.get('tree_hash') for entry in paths}
                    if len(unique) == 1 and paths:
                        result = self._import_directory(scope, key, kind, paths[0])
                    else:
                        result = _error('asset_missing' if not paths else 'choose_source')
                if result['ok'] and kind == 'skill':
                    quarantine.pop(name, None)
                imports.append({'name': name, 'scope': scope, **result})
            if imports:
                models.save_quarantine(quarantine, self.data_dir)
        synced = self.sync_now(trigger='initialize')
        preview = {'preview_id': plan['preview_id']} if isinstance(plan.get('preview_id'), str) else {}
        return {**synced, 'ok': synced['ok'] and all(row['ok'] for row in imports), 'imports': imports, **preview}

    def dedup_now(self, adopt_divergent=True):
        """Converge all host slots. Older board clients may still send the legacy flag."""
        with self._write_view():
            repos = _subscribed(models.load_config(self.data_dir))
            if not repos:
                return _error('no_enabled_repositories')
            state = models.load_state(self.data_dir)
            result = self._project(repos)
            state['dedup'] = result
            state['dedup_scopes'] = list(repos)
            models.save_state(state, self.data_dir)
            self._observed = self._fingerprint(repos)
        self._notify()
        return result

    def create_skill(self, name, scope, content, files=None):
        key = _asset_key('skill', name)
        if not isinstance(content, str):
            raise ValueError('Skill content must be text')
        with self._write_view():
            repos = _subscribed(models.load_config(self.data_dir))
            if scope not in repos:
                return _error('scope_unavailable', scope=scope)
            if _is_pull_only(repos[scope]):
                return _error('repo_pull_only', scope=scope)
            if any(key in self._assets(other) for other in models.SCOPES if other != scope):
                return _error('skill_owned_by_other_scope')
            result = self._install_asset(scope, key, content=content, files=files)
        if result['ok']:
            return {**result, 'sync': self.sync_now(trigger='create_skill')}
        return result

    def resolve_quarantine(self, name, action):
        key = _asset_key('skill', name)
        action = {'scope': action} if isinstance(action, str) else action
        scope = action.get('scope', action.get('action'))
        with self._write_view():
            quarantine = models.load_quarantine(self.data_dir)
            record = quarantine.get(name)
            if record is None:
                return _error('unknown_quarantine')
            if scope in ('ignore', 'dismiss'):
                record['ignored'] = True
                models.save_quarantine(quarantine, self.data_dir)
                result = {'ok': True, 'ignored': True}
            else:
                repos = _subscribed(models.load_config(self.data_dir))
                if scope not in repos:
                    return _error('scope_unavailable', scope=scope)
                if _is_pull_only(repos[scope]):
                    return _error('repo_pull_only', scope=scope)
                paths = self._host_skills().get(name, [])
                source = action.get('source_path')
                if source:
                    paths = [path for path in paths if str(path) == source]
                if not paths:
                    return _error('asset_missing')
                if len(set(self._hashes({str(path): path for path in paths}).values())) != 1:
                    return _error('choose_source', sources=[str(path) for path in paths])
                result = self._install_asset(scope, key, paths[0],
                                             allow_heuristic_waiver=action.get('allow_heuristic_waiver') is True)
                if not result['ok']:
                    return result
                del quarantine[name]
                models.save_quarantine(quarantine, self.data_dir)
        if result.get('ignored'):
            self._notify()
            return result
        return {**result, 'sync': self.sync_now(trigger='resolve_quarantine')}

    def resolve_conflict(self, scope, asset, strategy):
        folder, separator, name = asset.partition('/')
        if not separator or folder not in _KINDS.values():
            raise ValueError('Invalid capability asset')
        _asset_name(name)
        with self._write_view():
            repos = _subscribed(models.load_config(self.data_dir))
            if scope not in repos:
                return _error('scope_unavailable', scope=scope)
            if strategy in ('keep_local', 'local') and _is_pull_only(repos[scope]):
                return _error('repo_pull_only', scope=scope)
            conflicts = models.load_conflicts(self.data_dir)
            items = conflicts.get(scope, {})
            record = items.get(asset)
            if not record:
                return _error('unknown_conflict')
            if strategy in ('keep_local', 'local'):
                backup = Path(record['backup_path']).resolve()
                root = (self.root / 'conflicts' / scope / asset).resolve()
                if backup.parent != root:
                    return _error('unsafe_backup_path')
                target = self._repo(scope) / asset
                if record.get('kind') == 'divergent_local_displaced':
                    result = self._restore_displaced_skill(scope, asset, backup)
                    if not result['ok']:
                        return result
                elif record.get('local_deleted'):
                    if target.exists() or target.is_symlink():
                        self._preserve_for_replacement(target, scope)
                else:
                    source = backup / 'local' / asset
                    metadata = json.loads((backup / 'conflict.json').read_text(encoding='utf-8'))
                    with tempfile.TemporaryDirectory(prefix='resolution-', dir=self.root) as temp:
                        restored = Path(temp) / name
                        if source.is_dir():
                            shutil.copytree(source, restored)
                        else:
                            shutil.copy2(source, restored)
                        for path, mode in metadata.get('local_modes', {}).items():
                            if mode != '120000':
                                continue
                            relative = Path(path).relative_to(asset)
                            if '..' in relative.parts or not relative.parts:
                                return _error('unsafe_backup_path')
                            link = restored / relative
                            destination = os.fsdecode(link.read_bytes())
                            link.unlink()
                            link.symlink_to(destination)
                        result = self._install_asset(scope, asset, restored, replace=True)
                        if not result['ok']:
                            return result
            elif strategy not in ('keep_remote', 'remote', 'dismiss'):
                return _error('unknown_strategy')
            del items[asset]
            models.save_conflicts(conflicts, self.data_dir)
        if strategy in ('keep_local', 'local'):
            return {'ok': True, 'sync': self.sync_now(trigger='resolve_conflict')}
        self._notify()
        return {'ok': True}

    def _restore_displaced_skill(self, scope, asset, backup):
        try:
            metadata = json.loads((backup / 'conflict.json').read_text(encoding='utf-8'))
            if metadata.get('scope') != scope or metadata.get('asset') != asset:
                return _error('invalid_displaced_skill')
            source = backup / 'local' / asset
            if source.is_symlink() and metadata.get('has_referent'):
                if metadata.get('referent_scope', scope) != scope:
                    return _error('unsafe_displaced_scope')
                source = backup / 'referent'
            projector._physical_directory(source)
            marker = source / 'SKILL.md'
            if marker.is_symlink() or not marker.is_file():
                return _error('invalid_displaced_skill')
            return self._install_asset(scope, asset, source, replace=True)
        except (OSError, RuntimeError, ValueError):
            return _error('invalid_displaced_skill')

    def list_history(self, scope, limit=_STATUS_HISTORY_LIMIT):
        if limit <= 0:
            return []
        snapshot = self._read_snapshot(max(_SNAPSHOT_HISTORY_LIMIT, limit))
        return deepcopy(snapshot['history'].get(scope, [])[:limit])

    def rollback(self, scope, commit_sha):
        with self._write_view():
            repos = _subscribed(models.load_config(self.data_dir))
            if scope not in repos:
                return _error('scope_unavailable', scope=scope)
            if _is_pull_only(repos[scope]):
                return _error('repo_pull_only', scope=scope)
            result = git_engine.rollback_to_commit(
                self._repo(scope), commit_sha=commit_sha, sync_branch=repos[scope]['branch'])
        if result['ok'] and result.get('changed'):
            return {**result, 'sync': self.sync_now(trigger='rollback')}
        return result

    def reconcile_clis(self, apply_changes=True):
        with self._write_view():
            config = models.load_config(self.data_dir)
            repos = _subscribed(config)
            module = _optional_extras()
            if not repos or module is None or not hasattr(module, 'check_cli_recipes'):
                return _error('cli_reconciliation_unavailable')
            state = models.load_state(self.data_dir)
            idle = self.is_idle_fn() if apply_changes else False
            result = self._reconcile_clis(module, repos, state, apply_changes=bool(idle), force_probe=True)
            if apply_changes and not idle:
                result = {**result, 'deferred': 'device_busy'}
            state['clis'] = result
            models.save_state(state, self.data_dir)
        self._notify()
        return result

    def uninstall(self, restore_backup_dir=None):
        with self._write_view():
            if restore_backup_dir is not None:
                restore_backup_dir = Path(restore_backup_dir).resolve()
                if restore_backup_dir.parent != (self.root / 'dedup-backups').resolve():
                    return _error('invalid_backup_directory')
            config = models.load_config(self.data_dir)
            config['enabled'] = False
            models.save_config(config, self.data_dir)
            result = projector.uninstall_managed_projections(
                managed_links=models.load_managed_links(self.data_dir), restore_backup_dir=restore_backup_dir)
            models.save_managed_links(result['managed_links'], self.data_dir)
            state = models.load_state(self.data_dir)
            module = _optional_extras()
            if module is not None and hasattr(module, 'uninstall_host_plugins'):
                plugins = module.uninstall_host_plugins(self.home, managed_links=state.get('managed_plugins', {}))
                state['managed_plugins'] = plugins['managed_links']
                result['plugin_errors'] = plugins['errors']
                result['rule_errors'] = module.uninstall_rule_blocks(self.home)['errors']
            state['repos'] = {}
            models.save_state(state, self.data_dir)
            self._revision += 1
            self._observed = None
        self.stop()
        self._notify()
        return {'ok': not any(result.get(key) for key in ('errors', 'plugin_errors', 'rule_errors')), **result}


def board_capability_sync(board):
    """Attach one coordinator to a Board. Board owns start and stop."""
    with _ATTACH_LOCK:
        existing = getattr(board, 'capability_sync', None)
        if isinstance(existing, CapabilitySyncService):
            return existing

        def is_idle():
            from tatai.web.summary import build_service_activity
            return build_service_activity(board).get('idle', False)

        service = CapabilitySyncService(is_idle_fn=is_idle, on_change=getattr(board, 'notify_change', None))
        board.capability_sync = service
        return service
