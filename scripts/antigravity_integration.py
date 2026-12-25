"""Own-project Antigravity plugin lifecycle: install, restore, uninstall.

Installs `session-board-antigravity` from an immutable snapshot under
`data/runtime/plugin-packages/session-board-antigravity/` using the official
`agy plugin` CLI (`agy plugin install` / `uninstall` / `list --json`), without
ever hand-editing `~/.gemini/config/config.json`. Foreign plugins with the same
name are refused. Uninstall preserves the user's selection record unless
`forget=True` (`antigravity-disable`).
"""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time

_REPO_ROOT = str(Path(__file__).resolve().parents[1])
if _REPO_ROOT not in sys.path:
    sys.path.insert(1, _REPO_ROOT)

try:
    from tatai import identity as _identity
except ImportError:
    _identity = None

import project_install as install

PLUGIN = _identity.ANTIGRAVITY_PLUGIN if _identity else 'session-board-antigravity'
SIDECAR_NAME = _identity.ANTIGRAVITY_SIDECAR if _identity else 'app_bridge'
HOOKS_KEY = _identity.SERVICE if _identity else 'session-board'
REGISTRATION = 'antigravity-integration.json'


class AntigravityIntegrationError(RuntimeError):
    pass


def try_cli_path():
    found = shutil.which('agy')
    candidates = ([Path(found)] if found else []) + [
        Path('/opt/homebrew/bin/agy'),
        Path('/usr/local/bin/agy'),
        Path.home() / '.local/bin/agy',
        Path('/Applications/Antigravity.app/Contents/Resources/app/bin/agy'),
        Path('/Applications/Antigravity.app/Contents/Resources/bin/agy'),
    ]
    for candidate in candidates:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
    return None


def cli_path():
    found = try_cli_path()
    if found is not None:
        return found
    raise AntigravityIntegrationError('Antigravity CLI (agy) was not found')


def _desktop_available(home=None):
    resolved_home = Path(home) if home is not None else Path.home()
    if (resolved_home / '.gemini').is_dir():
        return True
    for app_dir in (Path('/Applications'), resolved_home / 'Applications'):
        if (app_dir / 'Gemini.app').is_dir() or (app_dir / 'Antigravity.app').is_dir():
            return True
    return False


def _plugins_dir(home=None):
    base = Path(home) if home is not None else Path.home()
    return base / '.gemini' / 'config' / 'plugins'


def run(cli, *args, timeout=90, home=None):
    env = {**os.environ, 'PYTHONDONTWRITEBYTECODE': '1'}
    if home is not None:
        env['HOME'] = str(home)
    result = subprocess.run([str(cli), *args], capture_output=True, text=True, timeout=timeout, env=env)
    return {'args': list(args), 'returncode': result.returncode,
            'stdout': result.stdout[-8000:], 'stderr': result.stderr[-4000:]}


def _json(result, what):
    if result['returncode']:
        raise AntigravityIntegrationError(what + ' failed: ' + (result['stderr'] or result['stdout'])[:300])
    try:
        return json.loads(result['stdout'] or 'null')
    except ValueError as exc:
        raise AntigravityIntegrationError(what + ' returned invalid JSON') from exc


def plugins(cli, home=None):
    value = _json(run(cli, 'plugin', 'list', '--json', home=home), 'Listing Antigravity plugins')
    return value if isinstance(value, list) else []


def _validate_sidecar_command(root, bridge_dir, command, args):
    if (not isinstance(command, str) or not command.strip()
            or not isinstance(args, list) or not args
            or not all(isinstance(arg, str) for arg in args)
            or any(arg in {'-c', '-m'} for arg in args)):
        return False
    cmd = command.strip()
    base = os.path.basename(cmd)
    if base in {'python3', 'python'}:
        return any(arg == 'bridge_client.py' or arg.endswith('/bridge_client.py') for arg in args)
    if cmd == '/bin/sh':
        if len(args) < 2:
            return False
        wrapper_path = Path(root) / 'scripts' / 'run-python.sh'
        if wrapper_path.is_symlink() or not wrapper_path.is_file():
            return False
        wrapper_arg = Path(args[0])
        resolved_wrapper = (wrapper_arg if wrapper_arg.is_absolute() else (bridge_dir / wrapper_arg)).resolve()
        if resolved_wrapper != wrapper_path.resolve():
            return False
        rest = args[1:]
        index = 0
        while index < len(rest) and rest[index] in {'--wait', '-B', '-I'}:
            index += 1
        return index == len(rest) - 1 and (rest[index] == 'bridge_client.py' or rest[index].endswith('/bridge_client.py'))
    return False


def _validate_sidecars(root, *, required=False):
    """Validate optional (1.0.0) or required (1.1.0+) sidecars/app_bridge layout and command."""
    sidecars_dir = Path(root) / 'sidecars'
    if not sidecars_dir.exists():
        if required:
            raise AntigravityIntegrationError('Antigravity plugin is missing sidecars/' + SIDECAR_NAME)
        return True
    if sidecars_dir.is_symlink() or not sidecars_dir.is_dir():
        raise AntigravityIntegrationError('Antigravity plugin sidecars must be a regular directory')
    entries = [item for item in sidecars_dir.iterdir() if item.name != '.DS_Store']
    if len(entries) != 1 or entries[0].name != SIDECAR_NAME or entries[0].is_symlink() or not entries[0].is_dir():
        raise AntigravityIntegrationError('Antigravity plugin contains unexpected Sidecar entries')
    bridge_dir = entries[0]
    spec_path = bridge_dir / 'sidecar.json'
    client_path = bridge_dir / 'bridge_client.py'
    if spec_path.is_symlink() or not spec_path.is_file() or client_path.is_symlink() or not client_path.is_file():
        raise AntigravityIntegrationError('Antigravity plugin Sidecar is missing sidecar.json or bridge_client.py')
    try:
        spec = json.loads(spec_path.read_text(encoding='utf-8'))
    except (OSError, ValueError) as exc:
        raise AntigravityIntegrationError('Invalid Antigravity Sidecar manifest: ' + str(exc)) from exc
    if not isinstance(spec, dict):
        raise AntigravityIntegrationError('Antigravity Sidecar manifest must be an object')
    command = spec.get('command')
    args = spec.get('args')
    if not _validate_sidecar_command(root, bridge_dir, command, args):
        raise AntigravityIntegrationError('Antigravity plugin Sidecar contains an unreviewed command')
    return True


def _validate_mcp_command(root, command, args):
    if (not isinstance(command, str) or not command.strip()
            or not isinstance(args, list) or not args
            or not all(isinstance(arg, str) for arg in args)
            or any(arg in {'-c', '-m'} for arg in args)):
        return False
    shim_path = Path(root) / 'scripts' / 'tower_mcp_shim.py'
    if shim_path.is_symlink() or not shim_path.is_file():
        return False
    cmd = command.strip()
    base = os.path.basename(cmd)
    if base in {'python3', 'python'}:
        return any(arg == 'scripts/tower_mcp_shim.py' or arg.endswith('/tower_mcp_shim.py') for arg in args)
    if cmd == '/bin/sh':
        if len(args) < 2:
            return False
        wrapper_path = Path(root) / 'scripts' / 'run-python.sh'
        if wrapper_path.is_symlink() or not wrapper_path.is_file():
            return False
        wrapper_arg = Path(args[0])
        resolved_wrapper = (wrapper_arg if wrapper_arg.is_absolute() else (Path(root) / wrapper_arg)).resolve()
        if resolved_wrapper != wrapper_path.resolve():
            return False
        rest = args[1:]
        index = 0
        while index < len(rest) and rest[index] in {'--wait', '-B', '-I'}:
            index += 1
        return index == len(rest) - 1 and (
            rest[index] == 'scripts/tower_mcp_shim.py' or rest[index].endswith('/tower_mcp_shim.py')
        )
    return False


def _validate_mcp_config(root, *, required=False):
    """Validate optional (1.0/1.1) or required (1.2+) mcp_config.json layout and command."""
    mcp_path = Path(root) / 'mcp_config.json'
    if not mcp_path.exists():
        if required:
            raise AntigravityIntegrationError('Antigravity plugin is missing mcp_config.json')
        return True
    if mcp_path.is_symlink() or not mcp_path.is_file():
        raise AntigravityIntegrationError('Antigravity plugin mcp_config.json must be a regular file')
    try:
        cfg = json.loads(mcp_path.read_text(encoding='utf-8'))
    except (OSError, ValueError) as exc:
        raise AntigravityIntegrationError('Invalid Antigravity mcp_config.json: ' + str(exc)) from exc
    servers = cfg.get('mcpServers') if isinstance(cfg, dict) else None
    if not isinstance(servers, dict) or set(servers.keys()) != {'tower_orchestration'}:
        raise AntigravityIntegrationError('Antigravity plugin mcp_config.json contains unexpected MCP servers')
    entry = servers.get('tower_orchestration')
    if not isinstance(entry, dict) or not _validate_mcp_command(root, entry.get('command'), entry.get('args')):
        raise AntigravityIntegrationError('Antigravity plugin MCP server contains an unreviewed command')
    return True


def _is_our_installed_dir(path):
    """True only when an installed plugin directory contains our reviewed Hook (and optional Sidecar) handlers."""
    try:
        root = Path(path)
        manifest = json.loads((root / 'plugin.json').read_text(encoding='utf-8'))
        hooks = json.loads((root / 'hooks.json').read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return False
    if manifest.get('name') != PLUGIN or not isinstance(hooks, dict) or HOOKS_KEY not in hooks:
        return False
    spec = hooks[HOOKS_KEY]
    if not isinstance(spec, dict):
        return False
    for event_name, entries in spec.items():
        if event_name == 'enabled':
            continue
        if not isinstance(entries, list):
            return False
        for item in entries:
            handlers = item.get('hooks', []) if isinstance(item, dict) and 'hooks' in item else [item]
            for handler in handlers:
                if not isinstance(handler, dict) or 'antigravity_hook_client.py' not in handler.get('command', ''):
                    return False
    try:
        _validate_sidecars(root, required=False)
        _validate_mcp_config(root, required=False)
    except AntigravityIntegrationError:
        return False
    return True


def ownership(cli=None, home=None):
    """Return True if our plugin is currently installed, False if absent; raise if foreign."""
    if cli is not None:
        for item in plugins(cli, home=home):
            if item.get('name') != PLUGIN:
                continue
            path = item.get('path')
            if not isinstance(path, str) or not _is_our_installed_dir(path):
                raise AntigravityIntegrationError('Another plugin named ' + PLUGIN + ' is installed; refusing to replace it')
            return True
    target = _plugins_dir(home) / PLUGIN
    if target.is_symlink():
        raise AntigravityIntegrationError('Refusing symlinked plugin directory at ' + str(target))
    if target.exists():
        if not _is_our_installed_dir(target):
            raise AntigravityIntegrationError('Foreign plugin directory exists at ' + str(target) + '; refusing to replace it')
        return True
    return False


def owned_here(data):
    """True when this data directory ever set up the Antigravity integration."""
    return (Path(data) / REGISTRATION).is_file()


def read_registration(data):
    path = Path(data) / REGISTRATION
    if not path.is_file():
        return None
    value = json.loads(path.read_text(encoding='utf-8'))
    return value if isinstance(value, dict) else None


def package(source):
    """Validate an Antigravity plugin source tree and describe it."""
    source = Path(source)
    if not source.is_dir() or source.is_symlink():
        raise AntigravityIntegrationError('Antigravity plugin source is missing: ' + str(source))
    files = install.file_manifest(source)
    try:
        manifest = json.loads((source / 'plugin.json').read_text(encoding='utf-8'))
        hooks = json.loads((source / 'hooks.json').read_text(encoding='utf-8'))
    except (OSError, ValueError) as exc:
        raise AntigravityIntegrationError('Invalid Antigravity plugin package: ' + str(exc)) from exc
    version = manifest.get('version')
    if manifest.get('name') != PLUGIN or not isinstance(version, str) or not re.fullmatch(r'[A-Za-z0-9._-]+', version):
        raise AntigravityIntegrationError('Antigravity plugin manifest name/version mismatch')
    spec = hooks.get(HOOKS_KEY) if isinstance(hooks, dict) else None
    if not isinstance(spec, dict) or not spec:
        raise AntigravityIntegrationError(f'Antigravity plugin hooks.json missing {HOOKS_KEY} spec')
    for event_name, entries in spec.items():
        if event_name == 'enabled':
            continue
        if not isinstance(entries, list) or not entries:
            raise AntigravityIntegrationError('Invalid Antigravity Hook event list: ' + str(event_name))
        for item in entries:
            handlers = item.get('hooks', []) if isinstance(item, dict) and 'hooks' in item else [item]
            for handler in handlers:
                if (not isinstance(handler, dict) or handler.get('type', 'command') != 'command'
                        or 'antigravity_hook_client.py' not in handler.get('command', '')):
                    raise AntigravityIntegrationError('Antigravity plugin contains an unreviewed Hook handler')
    _validate_sidecars(source, required=True)
    _validate_mcp_config(source, required=True)
    return {'source': str(source), 'files': files, 'version': version, 'content_hash': install.manifest_hash(files)}


def plan(data, source=None):
    data = Path(data).resolve()
    if (data / 'service-disabled.json').is_file():
        raise AntigravityIntegrationError('This project is uninstalled; install it before enabling Antigravity')
    location = json.loads((data / 'runtime-location.json').read_text(encoding='utf-8'))
    runtime = Path(location['root']).resolve()
    if data / 'runtime/releases' not in runtime.parents or not (runtime / 'scripts/antigravity_hook.py').is_file():
        raise AntigravityIntegrationError('Install this project runtime (with Antigravity support) before its Antigravity integration')
    if source is None:
        candidate = Path(__file__).resolve().parents[1] / 'plugins' / PLUGIN
        bundled_candidate = data / 'runtime' / 'plugins' / PLUGIN
        if candidate.is_dir():
            source = candidate
        elif bundled_candidate.is_dir() and not bundled_candidate.is_symlink():
            source = bundled_candidate
        else:
            saved = read_registration(data) or {}
            source = saved.get('snapshot')
            if not source:
                raise AntigravityIntegrationError('No Antigravity plugin source or retained snapshot is available')
    item = package(source)
    # Named subdir so `agy plugin install` derives the exact install directory name `session-board-antigravity`.
    item['snapshot'] = str(data / 'runtime/plugin-packages' / PLUGIN / item['content_hash'] / PLUGIN)
    item.update(data_dir=str(data), runtime_root=str(runtime), plugin_id=PLUGIN)
    return item


def _verify_installed(cli, item, home=None):
    for entry in plugins(cli, home=home):
        if entry.get('name') == PLUGIN:
            if entry.get('enabled') is False:
                raise AntigravityIntegrationError('Antigravity plugin installed but disabled')
            if entry.get('version') not in {None, item['version']}:
                raise AntigravityIntegrationError('Antigravity plugin version does not match the reviewed package')
            return entry
    raise AntigravityIntegrationError('Antigravity plugin was not found after installation')


def _install_direct_dir(snapshot_dir, files, home=None):
    """Atomically install validated plugin files into `~/.gemini/config/plugins/<PLUGIN>` without touching `config.json`."""
    plugins_root = _plugins_dir(home)
    if plugins_root.is_symlink():
        raise AntigravityIntegrationError('Refusing symlinked Antigravity plugins directory: ' + str(plugins_root))
    plugins_root.mkdir(mode=0o755, parents=True, exist_ok=True)
    target = plugins_root / PLUGIN
    if target.is_symlink():
        raise AntigravityIntegrationError('Refusing symlinked Antigravity plugin directory: ' + str(target))
    if target.exists() and not _is_our_installed_dir(target):
        raise AntigravityIntegrationError('Foreign plugin directory exists at ' + str(target) + '; refusing to replace it')
    staging = plugins_root / f'.{PLUGIN}.tmp-{time.time_ns()}'
    try:
        install.stage_tree(Path(snapshot_dir), staging, files)
        if target.exists():
            backup = plugins_root / f'.{PLUGIN}.old-{time.time_ns()}'
            os.rename(target, backup)
            try:
                os.rename(staging, target)
            except Exception:
                if not target.exists() and backup.exists():
                    os.rename(backup, target)
                raise
            finally:
                if backup.exists():
                    shutil.rmtree(backup, ignore_errors=True)
        else:
            os.rename(staging, target)
    finally:
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)
    if not _is_our_installed_dir(target):
        raise AntigravityIntegrationError('Direct Antigravity plugin directory verification failed after install')
    manifest = json.loads((target / 'plugin.json').read_text(encoding='utf-8'))
    return {'name': manifest.get('name', PLUGIN), 'enabled': True, 'version': manifest.get('version'), 'path': str(target)}


def _remove_direct_dir(home=None):
    target = _plugins_dir(home) / PLUGIN
    if target.is_symlink():
        raise AntigravityIntegrationError('Refusing symlinked Antigravity plugin directory: ' + str(target))
    if not target.exists():
        return False
    if not _is_our_installed_dir(target):
        raise AntigravityIntegrationError('Foreign plugin directory exists at ' + str(target) + '; refusing to remove it')
    shutil.rmtree(target)
    return True


def apply(data, source=None, cli=None, home=None):
    """Install or upgrade the own Antigravity plugin; roll back own changes on failure.

    Uses official `agy plugin` CLI when `agy` is installed; falls back cleanly to atomic directory
    staging under `~/.gemini/config/plugins/<PLUGIN>` (never touching `config.json`) when only
    Antigravity Desktop (`Antigravity.app`) is installed without the standalone CLI.
    """
    item = plan(data, source)
    data = Path(item['data_dir'])
    resolved_cli = cli or try_cli_path()
    if resolved_cli is None and not _desktop_available(home=home):
        raise AntigravityIntegrationError('Antigravity Desktop or CLI (agy) was not found')
    report_dir = data / 'antigravity-install-reports' / str(time.time_ns())
    report_dir.mkdir(mode=0o700, parents=True)
    report = {'ok': False, 'plugin_id': PLUGIN, 'version': item['version'],
              'content_hash': item['content_hash'], 'mode': 'cli' if resolved_cli else 'desktop_dir', 'steps': []}
    plugin_before = ownership(resolved_cli, home=home)
    report['plugin_before'] = plugin_before
    previous = read_registration(data)
    try:
        install.stage_tree(Path(item['source']), Path(item['snapshot']), item['files'])
        if resolved_cli is not None:
            val = run(resolved_cli, 'plugin', 'validate', item['snapshot'], '--json', home=home)
            report['steps'].append(val)
            if val['returncode']:
                raise AntigravityIntegrationError('Antigravity plugin validation failed: ' + (val['stderr'] or val['stdout'])[:300])
            if plugin_before:
                step = run(resolved_cli, 'plugin', 'uninstall', PLUGIN, home=home)
                report['steps'].append(step)
                if step['returncode']:
                    raise AntigravityIntegrationError('Replacing the previous own Antigravity plugin failed')
            step = run(resolved_cli, 'plugin', 'install', item['snapshot'], home=home)
            report['steps'].append(step)
            if step['returncode']:
                raise AntigravityIntegrationError('Official Antigravity plugin install failed: ' + (step['stderr'] or step['stdout'])[:300])
            report['installed'] = _verify_installed(resolved_cli, item, home=home)
        else:
            report['installed'] = _install_direct_dir(Path(item['snapshot']), item['files'], home=home)
        install.atomic_json(data / REGISTRATION, {
            'schema': 1, 'enabled': True, 'plugin_id': PLUGIN, 'version': item['version'],
            'content_hash': item['content_hash'], 'snapshot': item['snapshot'],
            'mode': 'cli' if resolved_cli else 'desktop_dir',
            'installed_at': time.time()})
        report['ok'] = True
        if resolved_cli is not None:
            try:
                import antigravity_statusline
                report['status_line'] = antigravity_statusline.install_user_status_line(data, home=home)
            except Exception as exc:
                report['status_line'] = {'installed': False, 'error': str(exc)[:300]}
        else:
            report['status_line'] = {'installed': False, 'skipped': 'desktop_only_no_agy_cli'}
        return report
    except Exception as exc:
        report['error'] = str(exc)[:1000]
        report['rollback'] = _rollback(resolved_cli, plugin_before, previous, home=home)
        raise
    finally:
        install.atomic_json(report_dir / 'report.json', report)


def _rollback(cli, plugin_before, previous, home=None):
    steps = []
    try:
        if cli is not None:
            if ownership(cli, home=home):
                steps.append(run(cli, 'plugin', 'uninstall', PLUGIN, home=home))
            if plugin_before and previous and isinstance(previous.get('snapshot'), str) and Path(previous['snapshot']).is_dir():
                steps.append(run(cli, 'plugin', 'install', previous['snapshot'], home=home))
            return {'ok': all(step['returncode'] == 0 for step in steps), 'steps': steps,
                    'registration_kept': previous is not None}
        if ownership(None, home=home):
            _remove_direct_dir(home=home)
        if plugin_before and previous and isinstance(previous.get('snapshot'), str):
            prev_snap = Path(previous['snapshot'])
            if prev_snap.is_dir():
                prev_pkg = package(prev_snap)
                _install_direct_dir(prev_snap, prev_pkg['files'], home=home)
        return {'ok': True, 'steps': steps, 'registration_kept': previous is not None}
    except Exception as exc:
        return {'ok': False, 'error': str(exc)[:500], 'steps': steps}


def uninstall(data, cli=None, *, forget=False, home=None):
    """Remove only the own Antigravity plugin. Selection is kept unless forget=True."""
    data = Path(data).resolve()
    registration = read_registration(data)
    removed = []
    resolved_cli = cli or try_cli_path()
    if resolved_cli is not None:
        if ownership(resolved_cli, home=home):
            step = run(resolved_cli, 'plugin', 'uninstall', PLUGIN, home=home)
            if step['returncode']:
                raise AntigravityIntegrationError('Official Antigravity plugin uninstall failed: ' + (step['stderr'] or step['stdout'])[:200])
            removed.append(PLUGIN)
    else:
        if _remove_direct_dir(home=home):
            removed.append(PLUGIN)
    import antigravity_statusline
    if antigravity_statusline.remove_user_status_line(data, home=home)['removed']:
        removed.append('statusLine')
    if forget and registration:
        install.atomic_json(data / REGISTRATION, {**registration, 'enabled': False, 'disabled_at': time.time()})
    return {'removed': removed, 'registration_kept': bool(registration) and not forget, 'data_preserved': str(data)}


def sync_if_stale(data, source=None, cli=None, home=None):
    """Refresh only an enabled own registration; never block runtime upgrades."""
    try:
        registration = read_registration(data)
        if not registration or not registration.get('enabled'):
            return {'ok': True, 'synced': False, 'reason': 'not_registered'}
        if source is None:
            source = Path(data) / 'runtime' / 'plugins' / PLUGIN
        planned = plan(data, source=source)
        resolved_cli = cli or try_cli_path()
        target = _plugins_dir(home) / PLUGIN
        installed_enabled = resolved_cli is None
        if resolved_cli is not None:
            for entry in plugins(resolved_cli, home=home):
                if entry.get('name') == PLUGIN:
                    path = entry.get('path')
                    if not isinstance(path, str):
                        raise AntigravityIntegrationError('Installed plugin has no verified path')
                    target = Path(path)
                    installed_enabled = entry.get('enabled') is not False
                    break
        if target.is_symlink() or (target.exists() and not _is_our_installed_dir(target)):
            raise AntigravityIntegrationError('Refusing to replace a foreign Antigravity plugin')
        if (registration.get('content_hash') == planned['content_hash']
                and installed_enabled and target.is_dir()
                and install.manifest_hash(install.file_manifest(target)) == planned['content_hash']):
            return {'ok': True, 'synced': False, 'reason': 'up_to_date',
                    'content_hash': planned['content_hash']}
        report = apply(data, source=source, cli=resolved_cli, home=home)
        return {'ok': True, 'synced': True, 'reason': 'updated', 'version': report['version'],
                'content_hash': report['content_hash'],
                'previous_content_hash': registration.get('content_hash')}
    except Exception as exc:
        return {'ok': False, 'synced': False, 'error': str(exc)[:500]}


def reinstall_registered(data, home=None):
    """Restore the retained Antigravity selection after a backend (re)install."""
    try:
        registration = read_registration(data)
    except (OSError, ValueError) as exc:
        return {'ok': False, 'error': str(exc)[:500]}
    if not registration or not registration.get('enabled'):
        return {'ok': True, 'restored': False}
    try:
        report = apply(data, home=home)
        return {'ok': True, 'restored': True, 'version': report['version']}
    except Exception as exc:
        return {'ok': False, 'restored': False, 'error': str(exc)[:1000]}


def status(data, home=None):
    data = Path(data).resolve()
    registration = read_registration(data)
    result = {'registered': bool(registration and registration.get('enabled')), 'registration': registration}
    try:
        cli = try_cli_path()
        result['plugin'] = ownership(cli, home=home)
    except Exception as exc:
        result['error'] = str(exc)[:500]
    return result
