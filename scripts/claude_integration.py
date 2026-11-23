"""Own-project Claude Code plugin lifecycle: install, restore, uninstall.

The plugin is published through a local marketplace owned by this project
(data/claude-marketplace) and installed with the official `claude plugin` CLI
at user scope. Only this project's marketplace and plugin are ever touched;
another marketplace or plugin with the same name makes the installer refuse.
Uninstall keeps the selection record so a later `install` restores it.
"""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time

_REPO_ROOT = str(Path(__file__).resolve().parents[1])
if _REPO_ROOT not in sys.path:
    sys.path.insert(1, _REPO_ROOT)

try:
    from tatai import identity as _identity
except ImportError:
    _identity = None

import project_install as install

MARKETPLACE = _identity.CLAUDE_MARKETPLACE if _identity else 'session-board-local'
PLUGIN = _identity.CLAUDE_PLUGIN if _identity else 'session-board-claude'
PLUGIN_ID = PLUGIN + '@' + MARKETPLACE
MIN_VERSION = (2, 1, 319)
REGISTRATION = 'claude-integration.json'


class ClaudeIntegrationError(RuntimeError):
    pass


def cli_path():
    found = shutil.which('claude')
    candidates = ([Path(found)] if found else []) + [Path.home() / '.local/bin/claude']
    for candidate in candidates:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
    raise ClaudeIntegrationError('Claude Code CLI (claude) was not found')


def run(cli, *args, timeout=90):
    result = subprocess.run([str(cli), *args], capture_output=True, text=True, timeout=timeout,
                            env={**os.environ, 'PYTHONDONTWRITEBYTECODE': '1'})
    return {'args': list(args), 'returncode': result.returncode,
            'stdout': result.stdout[-8000:], 'stderr': result.stderr[-4000:]}


def cli_version(cli):
    result = run(cli, '--version', timeout=30)
    match = re.search(r'(\d+)\.(\d+)\.(\d+)', result['stdout'])
    if result['returncode'] or not match:
        raise ClaudeIntegrationError('Cannot read the Claude Code version')
    return tuple(int(part) for part in match.groups())


def _json(result, what):
    if result['returncode']:
        raise ClaudeIntegrationError(what + ' failed: ' + (result['stderr'] or result['stdout'])[:300])
    try:
        return json.loads(result['stdout'] or 'null')
    except ValueError as exc:
        raise ClaudeIntegrationError(what + ' returned invalid JSON') from exc


def marketplaces(cli):
    value = _json(run(cli, 'plugin', 'marketplace', 'list', '--json'), 'Listing Claude marketplaces')
    return value if isinstance(value, list) else []


def plugins(cli):
    value = _json(run(cli, 'plugin', 'list', '--json'), 'Listing Claude plugins')
    return value if isinstance(value, list) else []


def _plugin_name(item):
    raw = item.get('id') or item.get('name') or ''
    return raw.split('@', 1)[0] if isinstance(raw, str) else ''


def _plugin_marketplace(item):
    raw = item.get('id') or ''
    if isinstance(raw, str) and '@' in raw:
        return raw.split('@', 1)[1]
    return item.get('marketplace')


def ownership(cli, data):
    """Return (marketplace registered here?, plugin installed from here?) or refuse."""
    root = (Path(data) / 'claude-marketplace').resolve()
    ours_market = False
    for item in marketplaces(cli):
        if item.get('name') != MARKETPLACE:
            continue
        location = item.get('installLocation') or item.get('path') or item.get('source')
        if not isinstance(location, str) or Path(location).resolve() != root:
            raise ClaudeIntegrationError('A different marketplace named ' + MARKETPLACE + ' exists; refusing to replace it')
        ours_market = True
    ours_plugin = False
    for item in plugins(cli):
        if _plugin_name(item) != PLUGIN:
            continue
        if _plugin_marketplace(item) != MARKETPLACE:
            raise ClaudeIntegrationError('Another plugin named ' + PLUGIN + ' is installed; refusing to replace it')
        ours_plugin = True
    return ours_market, ours_plugin


def owned_here(data):
    """True when this data directory ever set up the Claude integration."""
    data = Path(data)
    return (data / REGISTRATION).is_file() or (data / 'claude-marketplace').exists()


def read_registration(data):
    path = Path(data) / REGISTRATION
    if not path.is_file():
        return None
    value = json.loads(path.read_text())
    return value if isinstance(value, dict) else None


def package(source):
    """Validate a plugin source tree and describe it."""
    source = Path(source)
    if not source.is_dir() or source.is_symlink():
        raise ClaudeIntegrationError('Claude plugin source is missing: ' + str(source))
    files = install.file_manifest(source)
    try:
        manifest = json.loads((source / '.claude-plugin/plugin.json').read_text())
        hooks = json.loads((source / 'hooks/hooks.json').read_text())['hooks']
    except (OSError, ValueError, KeyError) as exc:
        raise ClaudeIntegrationError('Invalid Claude plugin package: ' + str(exc)) from exc
    version = manifest.get('version')
    if manifest.get('name') != PLUGIN or not isinstance(version, str) or not re.fullmatch(r'[A-Za-z0-9._-]+', version):
        raise ClaudeIntegrationError('Claude plugin manifest name/version mismatch')
    for groups in hooks.values():
        for group in groups:
            for hook in group['hooks']:
                if hook.get('type') != 'command' or 'claude_hook_client.py' not in hook.get('command', ''):
                    raise ClaudeIntegrationError('Claude plugin contains an unreviewed Hook handler')
    return {'source': str(source), 'files': files, 'version': version, 'content_hash': install.manifest_hash(files)}


def plan(data, source=None):
    data = Path(data).resolve()
    if (data / 'service-disabled.json').is_file():
        raise ClaudeIntegrationError('This project is uninstalled; install it before enabling Claude')
    location = json.loads((data / 'runtime-location.json').read_text())
    runtime = Path(location['root']).resolve()
    if data / 'runtime/releases' not in runtime.parents or not (runtime / 'scripts/claude_hook.py').is_file():
        raise ClaudeIntegrationError('Install this project runtime (with Claude support) before its Claude integration')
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
                raise ClaudeIntegrationError('No Claude plugin source or retained snapshot is available')
    item = package(source)
    item['snapshot'] = str(data / 'runtime/plugin-packages' / PLUGIN / item['content_hash'])
    item.update(data_dir=str(data), runtime_root=str(runtime), marketplace_root=str(data / 'claude-marketplace'),
                plugin_id=PLUGIN_ID)
    return item


def _write_marketplace(item, report_dir):
    """Atomically replace the own marketplace tree; keep the previous one for rollback."""
    root = Path(item['marketplace_root'])
    if root.is_symlink():
        raise ClaudeIntegrationError('Own Claude marketplace must not be a symlink')
    root.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix='.claude-marketplace-', dir=str(root.parent)))
    try:
        install.stage_tree(Path(item['snapshot']), staging / PLUGIN, item['files'])
        install.atomic_json(staging / '.claude-plugin/marketplace.json', {
            'name': MARKETPLACE, 'owner': {'name': 'SessionBoard (local)'},
            'plugins': [{'name': PLUGIN, 'source': './' + PLUGIN, 'version': item['version'],
                         'description': '独立会话看板：观测 Claude 原会话（仅本机）。'}]})
        backup = None
        if root.exists():
            backup = Path(report_dir) / 'claude-marketplace-before'
            os.rename(root, backup)
        os.rename(staging, root)
        return str(backup) if backup else None
    finally:
        if staging.exists():
            shutil.rmtree(staging)


def _restore_marketplace(item, backup):
    root = Path(item['marketplace_root'])
    if root.exists() and not root.is_symlink():
        shutil.rmtree(root)
    if backup and Path(backup).is_dir():
        os.rename(backup, root)


def _verify_installed(cli, item):
    for entry in plugins(cli):
        if _plugin_name(entry) == PLUGIN and _plugin_marketplace(entry) == MARKETPLACE:
            if entry.get('enabled') is False:
                raise ClaudeIntegrationError('Claude plugin installed but not enabled')
            if entry.get('version') not in {None, item['version']}:
                raise ClaudeIntegrationError('Claude plugin version does not match the reviewed package')
            return entry
    raise ClaudeIntegrationError('Claude plugin was not found after installation')


def apply(data, source=None, cli=None):
    """Install or upgrade the own Claude plugin; roll back own changes on failure."""
    item = plan(data, source)
    data = Path(item['data_dir'])
    cli = cli or cli_path()
    if cli_version(cli) < MIN_VERSION:
        raise ClaudeIntegrationError('Claude Code ' + '.'.join(map(str, MIN_VERSION)) + ' or newer is required')
    report_dir = data / 'claude-install-reports' / str(time.time_ns())
    report_dir.mkdir(mode=0o700, parents=True)
    report = {'ok': False, 'plugin_id': PLUGIN_ID, 'version': item['version'],
              'content_hash': item['content_hash'], 'steps': []}
    market_before, plugin_before = ownership(cli, data)
    report.update(marketplace_before=market_before, plugin_before=plugin_before)
    previous = read_registration(data)
    backup = None
    try:
        install.stage_tree(Path(item['source']), Path(item['snapshot']), item['files'])
        backup = _write_marketplace(item, report_dir)
        if market_before:
            step = run(cli, 'plugin', 'marketplace', 'update', MARKETPLACE)
        else:
            step = run(cli, 'plugin', 'marketplace', 'add', item['marketplace_root'])
        report['steps'].append(step)
        if step['returncode']:
            raise ClaudeIntegrationError('Registering the own Claude marketplace failed')
        if plugin_before:
            step = run(cli, 'plugin', 'uninstall', PLUGIN_ID)
            report['steps'].append(step)
            if step['returncode']:
                raise ClaudeIntegrationError('Replacing the previous own Claude plugin failed')
        step = run(cli, 'plugin', 'install', PLUGIN_ID, '--scope', 'user')
        report['steps'].append(step)
        if step['returncode']:
            raise ClaudeIntegrationError('Official Claude plugin install failed')
        report['installed'] = _verify_installed(cli, item)
        install.atomic_json(data / REGISTRATION, {
            'schema': 1, 'enabled': True, 'plugin_id': PLUGIN_ID, 'version': item['version'],
            'content_hash': item['content_hash'], 'snapshot': item['snapshot'],
            'marketplace_root': item['marketplace_root'], 'installed_at': time.time()})
        report['ok'] = True
        try:
            import claude_statusline
            report['status_line'] = claude_statusline.install_user_status_line(data)
        except Exception as exc:  # usage reporting is optional; never fail the plugin install
            report['status_line'] = {'installed': False, 'error': str(exc)[:300]}
        if backup:
            shutil.rmtree(backup, ignore_errors=True)
        return report
    except Exception as exc:
        report['error'] = str(exc)[:1000]
        report['rollback'] = _rollback(cli, item, backup, market_before, plugin_before, previous)
        raise
    finally:
        install.atomic_json(report_dir / 'report.json', report)


def _rollback(cli, item, backup, market_before, plugin_before, previous):
    """Return the own marketplace/plugin to exactly the pre-install selection."""
    steps = []
    try:
        _, plugin_now = ownership(cli, item['data_dir'])
        if plugin_now:
            steps.append(run(cli, 'plugin', 'uninstall', PLUGIN_ID))
        _restore_marketplace(item, backup)
        if market_before:
            steps.append(run(cli, 'plugin', 'marketplace', 'update', MARKETPLACE))
            if plugin_before:
                steps.append(run(cli, 'plugin', 'install', PLUGIN_ID, '--scope', 'user'))
        else:
            market_now, _ = ownership(cli, item['data_dir'])
            if market_now:
                steps.append(run(cli, 'plugin', 'marketplace', 'remove', MARKETPLACE))
        return {'ok': all(step['returncode'] == 0 for step in steps), 'steps': steps,
                'registration_kept': previous is not None}
    except Exception as exc:
        return {'ok': False, 'error': str(exc)[:500], 'steps': steps}


def uninstall(data, cli=None, *, forget=False):
    """Remove only the own plugin and marketplace. Selection is kept unless forget."""
    data = Path(data).resolve()
    registration = read_registration(data)
    removed = []
    try:
        cli = cli or cli_path()
    except ClaudeIntegrationError:
        if registration and registration.get('enabled'):
            raise
        return {'removed': removed, 'skipped': 'claude CLI not found and no Claude integration registered'}
    market, plugin = ownership(cli, data)
    if plugin:
        step = run(cli, 'plugin', 'uninstall', PLUGIN_ID)
        if step['returncode']:
            raise ClaudeIntegrationError('Official Claude plugin uninstall failed: ' + step['stderr'][:200])
        removed.append(PLUGIN_ID)
    if market:
        step = run(cli, 'plugin', 'marketplace', 'remove', MARKETPLACE)
        if step['returncode']:
            raise ClaudeIntegrationError('Removing the own Claude marketplace failed: ' + step['stderr'][:200])
        removed.append('marketplace:' + MARKETPLACE)
    import claude_statusline
    if claude_statusline.remove_user_status_line(data)['removed']:
        removed.append('statusLine')
    if forget and registration:
        install.atomic_json(data / REGISTRATION, {**registration, 'enabled': False, 'disabled_at': time.time()})
    return {'removed': removed, 'registration_kept': bool(registration) and not forget, 'data_preserved': str(data)}


def reinstall_registered(data):
    """Restore the retained Claude selection after a backend (re)install."""
    try:
        registration = read_registration(data)
    except (OSError, ValueError) as exc:
        return {'ok': False, 'error': str(exc)[:500]}
    if not registration or not registration.get('enabled'):
        return {'ok': True, 'restored': False}
    try:
        report = apply(data)
        return {'ok': True, 'restored': True, 'version': report['version']}
    except Exception as exc:
        return {'ok': False, 'restored': False, 'error': str(exc)[:1000]}


def status(data):
    data = Path(data).resolve()
    registration = read_registration(data)
    result = {'registered': bool(registration and registration.get('enabled')), 'registration': registration}
    try:
        cli = cli_path()
        result['cli_version'] = '.'.join(map(str, cli_version(cli)))
        result['marketplace'], result['plugin'] = ownership(cli, data)
    except Exception as exc:
        result['error'] = str(exc)[:500]
    return result
