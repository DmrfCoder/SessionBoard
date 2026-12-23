"""Project host assets and reconcile declarative CLI recipes.

Callers serialize sync runs and persist the returned ledger and backoff state.
Collect local edits before pulling Git, then project the merged checkout.
"""

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from uuid import uuid4

from .models import SCOPES


_PLUGIN_DIRS = {
    'codex': '.codex/plugins/local',
    'claude': '.claude/plugins/local',
    'antigravity': '.gemini/config/plugins',
}
_NATIVE_MANIFESTS = {
    'codex': '.codex-plugin/plugin.json',
    'claude': '.claude-plugin/plugin.json',
    'antigravity': 'plugin.json',
}
_PROTECTED = frozenset({
    'session-board', 'session-board-claude', 'session-board-antigravity', 'tower-antigravity',
})
_RULE_FILES = {
    'codex': '.codex/AGENTS.md',
    'claude': '.claude/CLAUDE.md',
    'antigravity': '.gemini/GEMINI.md',
}
_NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,127}')
_NPM_PACKAGE = re.compile(r'(?:@[a-z0-9][a-z0-9._-]*/)?[a-z0-9][a-z0-9._-]{0,127}')
_IGNORED = {'.git', '__pycache__', '.DS_Store', 'node_modules'}
_MARKER = re.compile(r'<!-- (BEGIN|END) TOWER-SYNC:(personal|company) -->')
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_MAX_BYTES = 10 * 1024 * 1024


def _lstat(path):
    try:
        return path.lstat()
    except FileNotFoundError:
        return None


def _scopes(enabled_scopes):
    selected = set(enabled_scopes)
    if not selected.issubset(SCOPES):
        raise ValueError('unknown scope')
    return tuple(scope for scope in SCOPES if scope in selected)


@contextmanager
def _directory(path, *, create=False):
    """Walk physical directories with pinned descriptors."""
    path = Path(os.path.abspath(path))
    # The operating system exposes the system temp directories through aliases.
    if len(path.parts) > 1 and path.parts[1] in ('tmp', 'var'):
        alias = Path('/') / path.parts[1]
        if alias.is_symlink() and os.readlink(alias) == str(Path('/private') / alias.name):
            path = Path('/private').joinpath(*path.parts[1:])
    fd = os.open(path.anchor, _DIR_FLAGS)
    try:
        for component in path.parts[1:]:
            if create:
                try:
                    os.mkdir(component, mode=0o700, dir_fd=fd)
                except FileExistsError:
                    pass
            child = os.open(component, _DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def _read_at(fd, name):
    try:
        child = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    except FileNotFoundError:
        return None, 0o600
    with os.fdopen(child, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_BYTES:
            raise ValueError('invalid_file')
        data = stream.read(_MAX_BYTES + 1)
        if len(data) > _MAX_BYTES:
            raise ValueError('invalid_file')
        return data, stat.S_IMODE(info.st_mode)


def _read_file(path):
    with _directory(path.parent) as directory:
        return _read_at(directory, path.name)[0]


def _atomic_write(directory, name, content, mode, expected):
    temporary = f'.tower-sync-{uuid4().hex}'
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
    try:
        with os.fdopen(fd, 'wb') as stream:
            os.fchmod(stream.fileno(), mode & 0o777)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        if _read_at(directory, name)[0] != expected:
            raise ValueError('concurrent_edit')
        if expected is None:
            os.link(temporary, name, src_dir_fd=directory, dst_dir_fd=directory)
        else:
            os.replace(temporary, name, src_dir_fd=directory, dst_dir_fd=directory)
    finally:
        try:
            os.unlink(temporary, dir_fd=directory)
        except FileNotFoundError:
            pass


def _children(path):
    try:
        with _directory(path) as directory:
            return sorted(os.listdir(directory))
    except FileNotFoundError:
        return []


def _skip(name):
    return name in _IGNORED or name.endswith('.pyc')


def _tree_hash(root):
    with _directory(root):
        pass
    root = root.resolve()
    records = []
    for folder, dirs, files, fd in os.fwalk(root, onerror=_raise):
        for name in dirs + files:
            if _skip(name):
                if name in dirs:
                    dirs.remove(name)
                continue
            path = Path(folder) / name
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            relative = path.relative_to(root).as_posix()
            if stat.S_ISLNK(info.st_mode):
                target = os.readlink(name, dir_fd=fd)
                resolved = (path.parent / target).resolve(strict=True)
                lexical = Path(os.path.normpath(path.parent / target))
                if (Path(target).is_absolute() or not lexical.is_relative_to(root)
                        or not resolved.is_relative_to(root) or path.parent.is_relative_to(resolved)
                        or any(_skip(part) for part in resolved.relative_to(root).parts)):
                    raise ValueError('escaping_symlink')
                records.append((relative, 'link', target))
            elif stat.S_ISREG(info.st_mode):
                content, mode = _read_at(fd, name)
                records.append((relative, mode & 0o100, hashlib.sha256(content).hexdigest()))
            elif not stat.S_ISDIR(info.st_mode):
                raise ValueError('invalid_file')
    return hashlib.sha256(json.dumps(sorted(records)).encode()).hexdigest()


def _raise(error):
    raise error


def _replace_tree(source, target, *, source_hash, expected_hash):
    with _directory(target.parent, create=True):
        pass
    staging = Path(tempfile.mkdtemp(prefix='.tower-sync-', dir=target.parent))
    stage = staging / 'plugin'
    previous = staging / 'previous'
    keep_backup = False
    try:
        shutil.copytree(source, stage, symlinks=True, ignore=lambda _, names: [n for n in names if _skip(n)])
        if _tree_hash(stage) != source_hash:
            raise ValueError('concurrent_edit')
        if _lstat(target) is not None:
            if expected_hash is None or _tree_hash(target) != expected_hash:
                raise ValueError('concurrent_edit')
            target.rename(previous)
        elif expected_hash is not None:
            raise ValueError('concurrent_edit')
        try:
            stage.rename(target)
        except OSError:
            if previous.exists():
                keep_backup = True
                previous.rename(target)
                keep_backup = False
            raise
    finally:
        if not keep_backup:
            shutil.rmtree(staging)


def _plugin_hosts(source, *, read_manifest=_read_file):
    documents = {'plugin.json': 'antigravity'}
    documents.update({path: host for host, path in _NATIVE_MANIFESTS.items() if path != 'plugin.json'})
    hosts = set()
    for relative, default in documents.items():
        try:
            raw = read_manifest(source / relative)
        except FileNotFoundError:
            continue
        if raw is None:
            continue
        metadata = json.loads(raw)
        if not isinstance(metadata, dict):
            raise ValueError('invalid_manifest')
        name = metadata.get('name', source.name)
        if not isinstance(name, str) or name.casefold() != source.name.casefold():
            raise ValueError('manifest_name_mismatch')
        if metadata.get('builtin') or metadata.get('built_in') or metadata.get('source') == 'builtin':
            return ()
        targets = metadata.get('hosts', metadata.get('host', metadata.get('target_host', default)))
        if targets is None:
            continue
        if isinstance(targets, str):
            targets = [targets]
        if not isinstance(targets, list) or any(not isinstance(host, str) or host not in _PLUGIN_DIRS for host in targets):
            raise ValueError('invalid_plugin_host')
        hosts.update(targets)
    if not hosts:
        raise ValueError('missing_plugin_host')
    return tuple(sorted(hosts))


def _plugin_roots(home, host_roots):
    if host_roots is not None:
        return {host: Path(os.path.abspath(path)) for host, path in host_roots.items() if host in _PLUGIN_DIRS}
    return {host: (home or Path.home()).absolute() / relative for host, relative in _PLUGIN_DIRS.items()}


def _plugin_report(managed_links):
    return {'managed_links': dict(managed_links), 'projected': [], 'collected': [], 'removed': [], 'conflicts': [], 'errors': []}


def _owned_plugin(entry, path, roots):
    return (
        isinstance(entry, dict) and entry.get('kind') == 'plugin'
        and entry.get('host') in roots and roots[entry['host']] == path.parent
        and _NAME.fullmatch(path.name) and path.name.casefold() not in _PROTECTED
    )


def _remove_plugin(target, owned, report):
    if _lstat(target) is not None:
        if _tree_hash(target) != owned.get('tree_hash'):
            report['conflicts'].append({'path': str(target), 'reason': 'local_edit'})
            return
        if not shutil.rmtree.avoids_symlink_attacks:
            raise ValueError('safe_removal_unavailable')
        shutil.rmtree(target)
    report['managed_links'].pop(str(target), None)
    report['removed'].append(str(target))


def uninstall_host_plugins(home=None, *, managed_links, host_roots=None):
    """Remove unchanged projections recorded in the local ledger."""
    roots = _plugin_roots(home, host_roots)
    report = _plugin_report(managed_links)
    for key, entry in managed_links.items():
        target = Path(key)
        if not _owned_plugin(entry, target, roots):
            continue
        try:
            _remove_plugin(target, entry, report)
        except FileNotFoundError:
            if _lstat(target) is None:
                report['managed_links'].pop(key, None)
                continue
            report['errors'].append({'path': key, 'reason': 'plugin_remove_failed'})
        except (OSError, RuntimeError, ValueError):
            report['errors'].append({'path': key, 'reason': 'plugin_remove_failed'})
    return report


def sync_host_plugins(repos_root, *, home=None, enabled_scopes=SCOPES, managed_links,
                      host_roots=None, direction='both'):
    """Copy declared plugins and collect changes against the last shared tree hash.

    Use direction='collect' before Git and direction='project' after Git.
    """
    if direction not in ('both', 'collect', 'project'):
        raise ValueError('invalid plugin sync direction')
    scopes = _scopes(enabled_scopes)
    roots = _plugin_roots(home, host_roots)
    report = _plugin_report(managed_links)
    installed = report['managed_links']
    candidates = {}
    inaccessible = set()
    for scope in scopes:
        directory = repos_root / scope / 'plugins'
        try:
            names = _children(directory)
        except OSError:
            inaccessible.add(scope)
            report['errors'].append({'scope': scope, 'reason': 'plugin_root_unreadable'})
            continue
        for name in names:
            if not _NAME.fullmatch(name) or name.casefold() in _PROTECTED:
                continue
            source = directory / name
            try:
                digest = _tree_hash(source)
                for host in _plugin_hosts(source):
                    if host in roots:
                        key = (host, name.casefold())
                        candidates.setdefault(key, []).append((scope, source, digest))
            except (OSError, RuntimeError, ValueError):
                inaccessible.add(scope)
                report['errors'].append({'scope': scope, 'name': name, 'reason': 'invalid_plugin'})
    for (host, _), options in candidates.items():
        if len(options) != 1:
            report['conflicts'].append({'host': host, 'name': options[0][1].name, 'reason': 'ambiguous_plugin'})
            continue
        scope, source, remote_hash = options[0]
        target = roots[host] / source.name
        key = str(target)
        owned = installed.get(key)
        try:
            local_hash = None if _lstat(target) is None else _tree_hash(target)
            if owned is None:
                if local_hash is not None and local_hash != remote_hash:
                    raise ValueError('unmanaged_plugin')
                if local_hash is None and direction == 'collect':
                    continue
            elif (not _owned_plugin(owned, target, roots) or owned.get('scope') != scope
                  or owned.get('source') != str(source)):
                raise ValueError('plugin_ownership_conflict')
            baseline = owned.get('tree_hash') if owned else None
            if local_hash == remote_hash:
                pass
            elif local_hash is not None and local_hash != baseline:
                if remote_hash != baseline:
                    raise ValueError('simultaneous_edits')
                if direction == 'project':
                    raise ValueError('local_edit')
                if host not in _plugin_hosts(target):
                    raise ValueError('plugin_host_changed')
                _replace_tree(target, source, source_hash=local_hash, expected_hash=remote_hash)
                remote_hash = local_hash
                report['collected'].append({'scope': scope, 'name': source.name})
            else:
                if direction == 'collect':
                    continue
                _replace_tree(source, target, source_hash=remote_hash, expected_hash=local_hash)
                report['projected'].append(key)
            installed[key] = {
                'kind': 'plugin', 'scope': scope, 'host': host,
                'source': str(source), 'tree_hash': remote_hash,
            }
        except ValueError as exc:
            report['conflicts'].append({'scope': scope, 'name': source.name, 'path': key,
                                        'reason': exc.args[0] if type(exc) is ValueError else 'invalid_plugin'})
        except (OSError, RuntimeError):
            report['errors'].append({'scope': scope, 'name': source.name, 'path': key, 'reason': 'plugin_sync_failed'})
    if direction != 'collect':
        for key, entry in managed_links.items():
            target = Path(key)
            if (not _owned_plugin(entry, target, roots) or entry['scope'] in inaccessible
                    or (entry['host'], target.name.casefold()) in candidates):
                continue
            try:
                _remove_plugin(target, entry, report)
            except (OSError, RuntimeError, ValueError):
                report['errors'].append({'path': key, 'reason': 'plugin_remove_failed'})
    return report


_MANAGERS = {'npm_global', 'brew', 'bytedcli_dep', 'bundled_script', 'custom'}
_RETRY_SECONDS = (60, 300, 900, 3600)
_VERSION = re.compile(r'[vV]?([0-9]{1,8}(?:\.[0-9]{1,8}){1,3})(?:-([0-9A-Za-z.-]{1,80}))?(?:\+[0-9A-Za-z.-]{1,80})?')
_INTERPRETERS = {'sh', 'bash', 'zsh', 'fish', 'env', 'sudo', 'osascript', 'perl', 'ruby', 'node', 'php'}


def _recipe_key(recipe):
    return f"{recipe['scope']}/{recipe['name']}"


def _argv(value):
    if isinstance(value, str):
        value = shlex.split(value)
    if not isinstance(value, (list, tuple)) or not value or any(
        not isinstance(arg, str) or not arg or '\0' in arg for arg in value
    ):
        raise ValueError('invalid_command')
    return list(value)


def _probe_argv(recipe, *, auth=False):
    field = 'auth_check_cmd' if auth else 'check_cmd'
    command = _argv(recipe.get(field) or [recipe['name'], '--version'])
    verb = tuple(command[1:])
    if command[0] != recipe['name']:
        raise ValueError('invalid_probe_executable')
    if not auth and verb in {('--version',), ('-V',), ('version',)}:
        return command
    if (auth and command[0] not in _INTERPRETERS
            and not re.match(r'^(python|pypy|lua|jsc|deno|bun)', command[0])
            and verb in {('auth', 'status'), ('login', 'status'), ('whoami',), ('status',)}):
        return command
    raise ValueError('invalid_probe_arguments')


def _version_key(text):
    match = _VERSION.fullmatch(text) if isinstance(text, str) else None
    if not match:
        raise ValueError('invalid_version')
    parts = tuple(map(int, match[1].split('.')))
    prerelease = match[2]
    identifiers = tuple(
        (0, int(item)) if item.isdigit() else (1, item) for item in prerelease.split('.')
    ) if prerelease else ()
    return (parts + (0,) * (4 - len(parts)), prerelease is None, identifiers)


def _version_pattern(recipe):
    pattern = recipe.get('version_regex')
    if not pattern:
        return _VERSION
    # Restrict repetition in repository-supplied expressions. In particular,
    # groups cannot be repeated and assertions/backreferences are unsupported.
    if (not isinstance(pattern, str) or len(pattern) > 120 or pattern.count('|') > 2
            or any(token in pattern for token in ('(?=', '(?!', '(?<', '(?P', '(?#', '{'))
            or re.search(r'\\[1-9]|\)[*+]|\([?](?!:)', pattern)
            or pattern.count('*') + pattern.count('+') > 5):
        raise ValueError('invalid_version_regex')
    return re.compile(pattern)


_PLATFORMS = {
    'darwin': 'darwin', 'macos': 'darwin', 'osx': 'darwin',
    'linux': 'linux', 'win32': 'win32', 'windows': 'win32',
}
_MANAGER_PLATFORMS = {'brew': ('darwin',)}


def _normalize_platform(value, *, host=False):
    if not isinstance(value, str):
        return None
    name = value.strip().casefold()
    if host:
        if name.startswith(('linux', 'darwin')):
            return 'linux' if name.startswith('linux') else 'darwin'
        if name in ('cygwin', 'msys'):
            return 'win32'
    return _PLATFORMS.get(name)


def _recipe_matches_platform(recipe, platform_name=None) -> bool:
    declared = recipe.get('platforms')
    if isinstance(declared, list) and declared:
        supported = {_normalize_platform(value) for value in declared}
    else:
        manager = recipe.get('manager')
        supported = _MANAGER_PLATFORMS.get(manager) if isinstance(manager, str) else None
    platform = _normalize_platform(sys.platform if platform_name is None else platform_name, host=True)
    return not supported or (platform is not None and platform in supported)


def _validate_recipe(recipe):
    if (not isinstance(recipe, dict) or not isinstance(recipe.get('name'), str)
            or not _NAME.fullmatch(recipe['name']) or recipe.get('scope') not in SCOPES
            or not isinstance(recipe.get('manager'), str) or recipe['manager'] not in _MANAGERS):
        raise ValueError('invalid_recipe')
    if 'platforms' in recipe:
        platforms = recipe['platforms']
        if not isinstance(platforms, list) or not platforms or any(
            _normalize_platform(value) is None for value in platforms
        ):
            raise ValueError('invalid_platforms')
    _probe_argv(recipe)
    if recipe.get('auth_check_cmd'):
        _probe_argv(recipe, auth=True)
    if recipe.get('min_version'):
        _version_key(recipe['min_version'])
    _version_pattern(recipe)
    manager = recipe['manager']
    package = recipe.get('package')
    if manager in {'npm_global', 'brew', 'bytedcli_dep'}:
        validator = _NPM_PACKAGE if manager == 'npm_global' else _NAME
        if not isinstance(package, str) or not validator.fullmatch(package):
            raise ValueError('invalid_package')
        if manager == 'bytedcli_dep' and recipe['scope'] != 'company':
            raise ValueError('company_package_required')
    if manager == 'bundled_script':
        value = recipe.get('script_relpath')
        if not isinstance(value, str) or not value or '\0' in value:
            raise ValueError('invalid_script_path')
        relative = Path(value)
        if relative.is_absolute() or not relative.parts or '..' in relative.parts:
            raise ValueError('invalid_script_path')


def load_cli_recipes(repos_root, *, enabled_scopes=SCOPES):
    """Load recipes from subscribed checkouts. Invalid files become per-item errors."""
    recipes = []
    for scope in _scopes(enabled_scopes):
        repository = repos_root / scope
        directory = repository / 'clis'
        try:
            names = _children(directory)
        except OSError:
            recipes.append({'scope': scope, 'name': '', 'manager': '', 'error': 'recipes_unreadable'})
            continue
        for filename in names:
            path = directory / filename
            if path.suffix != '.json' or not _NAME.fullmatch(path.stem):
                continue
            try:
                data = _read_file(path)
                recipe = json.loads(data)
                _validate_recipe(recipe)
                if recipe['name'] != path.stem or recipe['scope'] != scope:
                    raise ValueError('recipe_identity_mismatch')
                recipe['_repository'] = str(repository.absolute())
            except (OSError, TypeError, ValueError, re.error):
                recipe = {'scope': scope, 'name': path.stem, 'manager': '', 'error': 'invalid_recipe'}
            recipes.append(recipe)
    return recipes


def _run(argv, *, timeout):
    env = dict(os.environ, BYTEDCLI_NO_AUTO_UPGRADE='1', HOMEBREW_NO_AUTO_UPDATE='1', CI='1')
    return subprocess.run(argv, timeout=timeout, env=env, cwd='/', stdin=subprocess.DEVNULL,
                          capture_output=True, text=True, errors='replace', check=False)


def _status(recipe, runner, bin_dir=None, *, platform_name=None):
    result = {key: recipe.get(key) for key in ('name', 'scope', 'manager', 'min_version')}
    result.update(status='error', installed_version=None, auth_ok=None, message='invalid_recipe')
    minimum = result['min_version']
    if not isinstance(minimum, str) or not _VERSION.fullmatch(minimum):
        result['min_version'] = None
    if recipe.get('error'):
        return result
    try:
        _validate_recipe(recipe)
        if not _recipe_matches_platform(recipe, platform_name):
            result.update(status='not_applicable', message='unsupported_platform')
            return result
        probe = _probe_argv(recipe)
        if recipe['manager'] == 'bundled_script':
            local = Path(bin_dir or Path.home() / '.local' / 'bin') / recipe['name']
            try:
                with _directory(local.parent) as fd:
                    data, mode = _read_at(fd, local.name)
            except FileNotFoundError:
                data, mode = None, 0
            if data is None or not mode & 0o100:
                result.update(status='missing', message='cli_missing')
                return result
            probe[0] = str(local)
        try:
            completed = runner(probe, timeout=15)
        except FileNotFoundError:
            result.update(status='missing', message='cli_missing')
            return result
        if completed.returncode != 0:
            result['message'] = 'version_check_failed'
            return result
        output = (completed.stdout or '')[:2048]
        pattern = _version_pattern(recipe)
        match = next((found for line in output.splitlines()
                      if (found := pattern.search(line[:160]))), None)
        if match is None:
            result['message'] = 'version_unrecognized'
            return result
        version = match.group(1) if recipe.get('version_regex') and match.lastindex else match[0]
        installed_version = _version_key(version)
        result['installed_version'] = version
        minimum = recipe.get('min_version')
        if minimum and installed_version < _version_key(minimum):
            result.update(status='outdated', message='cli_outdated')
        else:
            result.update(status='ready', message='cli_ready')
        if recipe.get('auth_check_cmd'):
            auth_command = _probe_argv(recipe, auth=True)
            auth_command[0] = probe[0]
            auth = runner(auth_command, timeout=15)
            result['auth_ok'] = auth.returncode == 0
            if not result['auth_ok'] and result['status'] == 'ready':
                result.update(status='auth_required', message='login_required')
    except (OSError, TypeError, ValueError, subprocess.SubprocessError, re.error):
        result.update(status='error', message='cli_check_failed')
    return result


def check_cli_recipes(recipes, *, run_cmd=None, bundled_bin_dir=None, platform_name=None):
    """Return health only. Never return subprocess output or run install commands."""
    return [_status(recipe, run_cmd or _run, bundled_bin_dir, platform_name=platform_name) for recipe in recipes]


def _install_script(recipe, state, bin_dir):
    repository = Path(recipe['_repository'])
    source = repository / recipe['script_relpath']
    data = _read_file(source)
    if not data or not data.startswith(b'#!'):
        raise ValueError('invalid_bundled_script')
    digest = hashlib.sha256(data).hexdigest()
    with _directory(bin_dir, create=True) as directory:
        old, _ = _read_at(directory, recipe['name'])
        if old is not None and hashlib.sha256(old).hexdigest() not in (state.get('script_digest'), digest):
            raise ValueError('unmanaged_cli')
        if old != data:
            _atomic_write(directory, recipe['name'], data, 0o700, old)
    state['script_digest'] = digest


def _install_argv(recipe, status, custom_allowlist):
    manager = recipe['manager']
    package = recipe.get('package')
    if manager == 'npm_global':
        return ['npm', 'install', '--global', '--ignore-scripts', '--no-audit', '--', package]
    if manager == 'brew':
        verb = 'upgrade' if status == 'outdated' else 'install'
        return ['brew', verb, '--formula', '--', package]
    if manager == 'bytedcli_dep':
        command = ['bytedcli', 'self', 'plugin', 'install', '--name', package]
        if recipe.get('min_version'):
            command += ['--version', recipe['min_version'].lstrip('vV')]
        return command
    return _argv(custom_allowlist[_recipe_key(recipe)])


def reconcile_cli_recipes(recipes, *, backoff_state, allow_auto_install=True, is_idle=True,
                          timeout_sec=120, now_ts=None, run_cmd=None, custom_allowlist=None,
                          bundled_bin_dir=None, platform_name=None):
    """Align missing or outdated tools, persisting per-scope retry state in place.

    custom_allowlist is local configuration keyed by 'scope/name'. A remote
    whitelisted_custom declaration can request approval but cannot grant it.
    """
    runner = run_cmd or _run
    custom_allowlist = custom_allowlist or {}
    now = time.time() if now_ts is None else now_ts
    results = []
    recipes = list(recipes)
    counts = {}
    for recipe in recipes:
        if _recipe_matches_platform(recipe, platform_name):
            name = str(recipe.get('name', '')).casefold()
            counts[name] = counts.get(name, 0) + 1
    for recipe in recipes:
        key = _recipe_key(recipe)
        state = backoff_state.get(key, {})
        if state.get('retry_after', 0) > now and _recipe_matches_platform(recipe, platform_name):
            results.append({**state.get('status', {}), 'name': recipe['name'], 'scope': recipe['scope'],
                            'manager': recipe['manager'], 'status': 'error', 'message': 'retry_deferred',
                            'retry_after': state['retry_after']})
            continue
        result = _status(recipe, runner, bundled_bin_dir, platform_name=platform_name)
        results.append(result)
        if result['status'] in ('ready', 'auth_required', 'not_applicable'):
            backoff_state.pop(key, None)
            if 'script_digest' in state:
                backoff_state[key] = {'script_digest': state['script_digest']}
            continue
        if result['status'] not in ('missing', 'outdated'):
            continue
        if counts[recipe['name'].casefold()] > 1:
            result.update(status='error', message='ambiguous_cli')
            continue
        if recipe['manager'] == 'custom' and (
            recipe.get('whitelisted_custom') is not True or key not in custom_allowlist
        ):
            result.update(status='approval_required', message='approval_required')
            continue
        if not allow_auto_install or not is_idle:
            continue
        try:
            if recipe['manager'] == 'bundled_script':
                _install_script(recipe, state, Path(bundled_bin_dir or Path.home() / '.local' / 'bin'))
            else:
                command = _install_argv(recipe, result['status'], custom_allowlist)
                if runner(command, timeout=timeout_sec).returncode != 0:
                    raise ValueError('installation_failed')
            updated = _status(recipe, runner, bundled_bin_dir, platform_name=platform_name)
            if updated['status'] not in ('ready', 'auth_required'):
                raise ValueError('cli_not_ready_after_install')
            result.update(updated)
            backoff_state.pop(key, None)
            if 'script_digest' in state:
                backoff_state[key] = {'script_digest': state['script_digest']}
        except (OSError, TypeError, KeyError, ValueError, subprocess.SubprocessError):
            failures = min(state.get('failures', 0) + 1, len(_RETRY_SECONDS))
            retry_after = now + _RETRY_SECONDS[failures - 1]
            result.update(status='error', message='cli_align_failed', retry_after=retry_after)
            state.update(failures=failures, retry_after=retry_after, status=result.copy())
            backoff_state[key] = state
    return results


def _rule_body(text):
    return text + '\n' if text and not text.endswith('\n') else text


def _rule_blocks(text):
    blocks = {}
    opening = None
    for marker in _MARKER.finditer(text):
        action, scope = marker.groups()
        if action == 'BEGIN':
            if opening is not None or scope in blocks:
                raise ValueError('invalid_rule_markers')
            opening = marker
            continue
        if opening is None or opening[2] != scope:
            raise ValueError('invalid_rule_markers')
        start = opening.end()
        if text.startswith('\r\n', start):
            start += 2
        elif text.startswith('\n', start):
            start += 1
        end = marker.end()
        if text.startswith('\r\n', end):
            end += 2
        elif text.startswith('\n', end):
            end += 1
        blocks[scope] = (opening.start(), end, text[start:marker.start()])
        opening = None
    if opening is not None:
        raise ValueError('invalid_rule_markers')
    return blocks


def _render_rule(scope, body):
    return f'<!-- BEGIN TOWER-SYNC:{scope} -->\n{body}<!-- END TOWER-SYNC:{scope} -->\n'


def _rule_matches(text, baseline):
    if baseline is None:
        return False
    if isinstance(baseline, dict):
        return _rule_matches(text, baseline.get('text')) or (
            hashlib.sha256(text.encode()).hexdigest() == baseline.get('hash')
        )
    return isinstance(baseline, str) and (
        _rule_body(baseline) == text or hashlib.sha256(text.encode()).hexdigest() == baseline
    )


def _edit_rule_file(path, desired, selected, baseline, conflicts, unavailable):
    if not desired and _lstat(path) is None:
        return False
    with _directory(path.parent, create=bool(desired)) as directory:
        original, mode = _read_at(directory, path.name)
        text = (original or b'').decode('utf-8')
        blocks = _rule_blocks(text)
        replacements = []
        for scope, (start, end, body) in blocks.items():
            if scope in unavailable:
                continue
            if scope in desired and desired[scope] == body:
                continue
            if (scope in selected and baseline is not None
                    and not _rule_matches(body, baseline.get(scope))):
                conflicts.append({'path': str(path), 'scope': scope, 'reason': 'local_rule_edit'})
                continue
            value = _render_rule(scope, desired[scope]) if scope in desired else ''
            replacements.append((start, end, value))
        for start, end, value in sorted(replacements, reverse=True):
            text = text[:start] + value + text[end:]
        for scope, body in desired.items():
            if scope not in blocks:
                text += _render_rule(scope, body)
        encoded = text.encode()
        if encoded != (original or b''):
            _atomic_write(directory, path.name, encoded, mode, original)
            return True
    return False


def _apply_rules(home, desired, selected=(), baseline_rules=None, unavailable=()):
    report = {'updated': [], 'conflicts': [], 'errors': []}
    for host, relative in _RULE_FILES.items():
        path = home / relative
        try:
            if _edit_rule_file(path, desired, selected, baseline_rules, report['conflicts'], unavailable):
                report['updated'].append(host)
        except (OSError, ValueError):
            report['errors'].append({'host': host, 'reason': 'rule_file_unavailable'})
    return report


def sync_global_rules(repos_root, *, home=None, scopes=SCOPES, enabled_scopes=None,
                      baseline_rules=None, direction='project'):
    """Collect before Git and project after Git using the last projected rule bodies."""
    if direction not in ('collect', 'project'):
        raise ValueError('invalid rule sync direction')
    home = home or Path.home()
    selected = _scopes(scopes if enabled_scopes is None else enabled_scopes)
    desired = {}
    errors = []
    for scope in selected:
        try:
            raw = _read_file(repos_root / scope / 'rules' / 'global.md')
            if raw is not None:
                body = raw.decode('utf-8')
                if _MARKER.search(body):
                    raise ValueError('reserved_rule_marker')
                desired[scope] = _rule_body(body)
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            errors.append({'scope': scope, 'reason': 'repository_rule_unavailable'})
    unavailable = {error['scope'] for error in errors}
    if direction == 'collect':
        baseline = desired if baseline_rules is None else baseline_rules
        report = extract_rule_block_edits(
            home, enabled_scopes=set(selected) - unavailable, baseline_rules=baseline,
        )
        report['errors'].extend(errors)
        for scope, body in report['edits'].items():
            if desired.get(scope) == body:
                continue
            if (scope not in desired or not _rule_matches(desired[scope], baseline.get(scope))):
                report['conflicts'].append({'scope': scope, 'reason': 'simultaneous_rule_edits'})
                continue
            path = repos_root / scope / 'rules' / 'global.md'
            try:
                with _directory(path.parent) as fd:
                    original, mode = _read_at(fd, path.name)
                    if original is None or _rule_body(original.decode()) != desired[scope]:
                        raise ValueError('concurrent_edit')
                    _atomic_write(fd, path.name, body.encode(), mode, original)
            except (OSError, ValueError):
                report['errors'].append({'scope': scope, 'reason': 'repository_rule_write_failed'})
        return report
    report = _apply_rules(home, desired, selected, baseline_rules, unavailable)
    report['errors'].extend(errors)
    report['baseline_rules'] = {
        **{scope: value for scope, value in (baseline_rules or {}).items() if scope in unavailable},
        **desired,
    }
    return report


def extract_rule_block_edits(home, *, enabled_scopes, baseline_rules):
    """Return changed content keyed by scope for the caller's rules/global.md writes."""
    selected = _scopes(enabled_scopes)
    changed = {scope: {} for scope in selected}
    report = {'edits': {}, 'conflicts': [], 'errors': []}
    for host, relative in _RULE_FILES.items():
        try:
            raw = _read_file(home / relative)
            if raw is None:
                continue
            blocks = _rule_blocks(raw.decode('utf-8'))
            for scope, (_, _, body) in blocks.items():
                if scope in changed and scope in baseline_rules and not _rule_matches(body, baseline_rules[scope]):
                    changed[scope][host] = body
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            report['errors'].append({'host': host, 'reason': 'rule_file_unavailable'})
    for scope, versions in changed.items():
        values = set(versions.values())
        if len(values) == 1:
            report['edits'][scope] = values.pop()
        elif len(values) > 1:
            report['conflicts'].append({'scope': scope, 'hosts': sorted(versions), 'reason': 'divergent_rule_edits'})
    return report


def uninstall_rule_blocks(home=None):
    return _apply_rules(home or Path.home(), {})
