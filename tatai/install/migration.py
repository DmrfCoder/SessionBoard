"""Legacy script-installation to macOS app migration and full reverse rollback (M4-5c).

Implements docs/design/macos-app.md sections 8.2 and 8.3 with injectable external
command runners (`launchctl`, activity check, listener probe, plugin refresh/restore)
so the complete migration and rollback lifecycle can be rehearsed safely in `$TMPDIR`
without ever touching real LaunchAgents, real host configs, or production ports.
"""
import json
import os
from pathlib import Path
import plistlib
import subprocess
import sys
import time
import uuid

sys.dont_write_bytecode = True

from tatai import identity
from tatai.install.app_installer import (
    AppInstallError,
    _ensure_scripts_on_path,
    install_or_upgrade_from_bundle,
)

_ensure_scripts_on_path()

import project_install as install  # noqa: E402
import service_control as control  # noqa: E402


class MigrationError(AppInstallError):
    """Raised when legacy-to-app migration or rollback fails."""


def _default_launchctl(args):
    return subprocess.run(
        ['launchctl', *args],
        capture_output=True,
        text=True,
        timeout=15,
        env={**os.environ, 'LC_ALL': 'C'},
    )


def _normalize_command_result(raw):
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
    result = _normalize_command_result(fn(list(args)))
    if result['returncode'] != 0 and not optional:
        detail = (result['stderr'] or result['stdout']).strip()[:300]
        raise MigrationError('launchctl ' + ' '.join(args) + ' failed: ' + detail)
    return result


def _validate_owned_plist_bytes(raw_bytes):
    try:
        value = plistlib.loads(raw_bytes)
    except (ValueError, plistlib.InvalidFileException) as exc:
        raise MigrationError('Invalid LaunchAgent plist data: ' + str(exc)) from exc
    if not isinstance(value, dict) or value.get('Label') != identity.LAUNCHD_LABEL:
        raise MigrationError('LaunchAgent plist label does not belong to this board')
    args = value.get('ProgramArguments')
    if not isinstance(args, list) or len(args) != 2 or not all(isinstance(a, str) for a in args):
        raise MigrationError('LaunchAgent plist ProgramArguments does not match two-argument Python server')
    root = Path(args[1]).resolve().parents[1]
    if not (root / 'scripts' / 'server.py').is_file():
        raise MigrationError('LaunchAgent server script does not exist: ' + str(args[1]))
    return value, root


def _refresh_trae_hooks(data_dir, report_dir):
    """Snapshot and refresh registered TRAE hook configs to use `run-python.sh`."""
    import trae_integration
    data = Path(data_dir).resolve()
    records = trae_integration.registrations(data)
    if not records:
        return {'registered': False, 'refreshed': [], 'backed_up_files': []}

    hooks_backup_dir = Path(report_dir) / 'hooks-before' / 'trae'
    hooks_backup_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    home = data.parent.parent

    # Snapshot all candidate files before mutating anything.
    candidate_paths = []
    for item in records:
        workspace = item.get('workspace')
        if isinstance(workspace, str) and workspace:
            candidate_paths.append(Path(workspace).resolve() / '.trae' / 'hooks.json')
        if isinstance(item.get('global_hooks_path'), str) and item['global_hooks_path']:
            candidate_paths.append(Path(item['global_hooks_path']).resolve())
    for global_dir in (home / '.trae-cn', home / '.trae'):
        candidate_paths.append(global_dir / 'hooks.json')
    candidate_paths.append(data / 'trae-hook-client.py')
    candidate_paths.append(data / 'trae-installations.json')
    candidate_paths.append(data / 'trae' / 'run-python.sh')

    backed_up = []
    seen = set()
    for idx, target in enumerate(candidate_paths):
        key = str(target)
        if key in seen:
            continue
        seen.add(key)
        existed = target.is_file() and not target.is_symlink()
        backup_name = None
        if existed:
            backup_name = f'{idx:02d}-{target.name}'
            install.atomic_bytes(hooks_backup_dir / backup_name, target.read_bytes(), 0o600)
        backed_up.append({
            'path': key,
            'existed': existed,
            'backup': backup_name,
            'mode': (target.stat().st_mode & 0o777) if existed else None,
        })

    install.atomic_json(hooks_backup_dir / 'manifest.json', {'schema': 1, 'files': backed_up})

    refreshed = []
    seen_ws = set()
    for item in records:
        raw_ws = item.get('workspace')
        if not isinstance(raw_ws, str) or not raw_ws:
            continue
        workspace = Path(raw_ws).resolve()
        if str(workspace) in seen_ws or not workspace.is_dir():
            continue
        seen_ws.add(str(workspace))
        scope = item.get('scope') or (
            'both' if item.get('hooks_path') and item.get('global_hooks_path')
            else 'user' if item.get('global_hooks_path')
            else 'project'
        )
        plan = trae_integration.hook_plan(workspace, data, scope=scope, native_channel=False)
        receipt = trae_integration.install_hooks(plan)
        refreshed.append({
            'workspace': str(workspace),
            'scope': scope,
            'hooks_changed': receipt.get('hooks_changed', []),
        })
    return {'registered': True, 'refreshed': refreshed, 'backed_up_files': [entry['path'] for entry in backed_up]}


def _restore_trae_hooks(report_dir):
    manifest_path = Path(report_dir) / 'hooks-before' / 'trae' / 'manifest.json'
    if not manifest_path.is_file():
        return {'restored': []}
    hooks_backup_dir = manifest_path.parent
    manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
    restored = []
    for entry in manifest.get('files', []):
        target = Path(entry['path'])
        if entry.get('existed') and entry.get('backup'):
            raw = (hooks_backup_dir / entry['backup']).read_bytes()
            mode = entry.get('mode') or 0o600
            install.atomic_bytes(target, raw, mode)
            restored.append({'path': str(target), 'action': 'restored'})
        else:
            if target.is_file() or target.is_symlink():
                target.unlink()
                restored.append({'path': str(target), 'action': 'removed'})
    return {'restored': restored}


def migrate_legacy_to_app(
    data_dir,
    bundle_resources_dir,
    *,
    plist_path=None,
    home=None,
    bundle_id=control.DEFAULT_APP_BUNDLE_ID,
    installed_by=None,
    launchctl=None,
    activity_checker=None,
    listener_pids_fn=None,
    plugin_refresher=None,
    stop_service_timeout=15.0,
):
    """Migrate a script + LaunchAgent installation to app-managed mode (design 8.2).

    Never touches the personal reverse tunnel LaunchAgent (`com.codex.session-board-tunnel`).
    Preserves the previous immutable release directory so `rollback_app_to_legacy` can
    restore the legacy installation without needing the original source checkout.
    """
    data = Path(data_dir).resolve()
    home_dir = Path(home).resolve() if home is not None else Path.home().resolve()
    plist = (
        Path(plist_path)
        if plist_path is not None
        else home_dir / 'Library' / 'LaunchAgents' / (identity.LAUNCHD_LABEL + '.plist')
    )
    tunnel_plist = plist.parent / (identity.TUNNEL_LAUNCHD_LABEL + '.plist')
    domain = 'gui/' + str(os.getuid())
    job = domain + '/' + identity.LAUNCHD_LABEL

    data.mkdir(mode=0o700, parents=True, exist_ok=True)
    with control.startup_lock(data, timeout=5):
        # 1. Pre-flight idle checks (both durable native-receipts and live activity endpoint if supplied).
        try:
            control._assert_idle(data)
        except control.ServiceControlError as exc:
            raise MigrationError(str(exc)) from exc
        if activity_checker is not None:
            activity = activity_checker(data)
            if isinstance(activity, dict):
                active_count = int(activity.get('active_count', 0) or 0)
                is_idle = activity.get('idle', active_count == 0)
                if not is_idle or active_count > 0:
                    raise MigrationError(
                        f'Board service is busy ({active_count} active turns/follow-ups); wait before migrating'
                    )

        # 2. Pre-flight LaunchAgent ownership verification before mutating anything.
        had_plist = plist.exists() or plist.is_symlink()
        old_root = None
        original_plist_bytes = None
        if had_plist:
            try:
                _, old_root = install._plist_owned(plist)
            except (install.InstallError, control.ServiceControlError, OSError, ValueError) as exc:
                raise MigrationError('Refusing to migrate unverified LaunchAgent plist: ' + str(exc)) from exc
            original_plist_bytes = plist.read_bytes()

        # 3. Create migration report directory and back up every pre-migration state file.
        report_name = time.strftime('%Y%m%d-%H%M%S') + '-' + uuid.uuid4().hex[:8] + '-app-migration'
        report_dir = data / 'install-reports' / report_name
        report_dir.mkdir(mode=0o700, parents=True)

        if original_plist_bytes is not None:
            install.atomic_bytes(report_dir / 'LaunchAgent-before.plist', original_plist_bytes, 0o600)
        had_locator = (data / 'runtime-location.json').is_file()
        had_interpreter = install.interpreter_path(data).is_file()
        had_disabled = (data / 'service-disabled.json').is_file()
        had_owner = (data / control.SERVICE_OWNER_FILE).is_file()
        install._backup(data / 'runtime-location.json', report_dir, 'runtime-location-before.json')
        install._backup(install.interpreter_path(data), report_dir, 'interpreter-before')
        install._backup(data / 'service-disabled.json', report_dir, 'service-disabled-before.json')
        install._backup(data / control.SERVICE_OWNER_FILE, report_dir, 'service-owner-before.json')
        # Back up a read-only copy of the personal tunnel plist if present; NEVER modify or remove it.
        tunnel_preserved = False
        if tunnel_plist.is_file() and not tunnel_plist.is_symlink():
            install.atomic_bytes(report_dir / 'tunnel-before.plist', tunnel_plist.read_bytes(), 0o600)
            tunnel_preserved = True

        report = {
            'schema': 1,
            'action': 'app-migration',
            'ok': False,
            'data_dir': str(data),
            'home': str(home_dir),
            'plist_path': str(plist),
            'launchd_domain': domain,
            'launchd_job': job,
            'had_plist': had_plist,
            'had_runtime_locator': had_locator,
            'had_interpreter': had_interpreter,
            'had_service_disabled': had_disabled,
            'had_service_owner': had_owner,
            'tunnel_plist_preserved': tunnel_preserved,
            'old_root': str(old_root) if old_root is not None else None,
            'launchctl_steps': [],
            'report_dir': str(report_dir),
        }

        try:
            # 4. Bootout & remove the board LaunchAgent plist (never touch personal tunnel plist).
            if had_plist:
                probe = _run_launchctl(launchctl, ['print', job], optional=True)
                report['launchctl_steps'].append({'args': ['print', job], 'returncode': probe['returncode']})
                if probe['returncode'] == 0:
                    bootout = _run_launchctl(launchctl, ['bootout', job], optional=False)
                    report['launchctl_steps'].append({'args': ['bootout', job], 'returncode': bootout['returncode']})
                if listener_pids_fn is not None:
                    deadline = time.monotonic() + max(0.5, float(stop_service_timeout))
                    while listener_pids_fn():
                        if time.monotonic() >= deadline:
                            raise MigrationError('Legacy board listener did not exit after launchctl bootout')
                        time.sleep(0.05)
                plist.unlink()

            # 5. Install app payload & Python runtime (keep legacy releases unpruned for rollback!).
            install_result = install_or_upgrade_from_bundle(
                bundle_resources_dir,
                data,
                bundle_id=bundle_id,
                installed_by=installed_by,
                locked=True,
                prune_stale=False,
                clear_disabled=True,
            )
            report['install'] = install_result
            report['new_release_root'] = install_result['release_root']
            report['new_python'] = install_result['python']
            report['new_content_hash'] = install_result['content_hash']
            report['new_python_hash'] = install_result['python_hash']

            # 6. Refresh registered host plugins / hooks to run-python.sh mode.
            plugin_summary = {'trae': _refresh_trae_hooks(data, report_dir)}
            if plugin_refresher is not None:
                plugin_summary['custom'] = plugin_refresher(data, Path(bundle_resources_dir).resolve(), report_dir)
            report['plugins'] = plugin_summary

            # 7. Ensure service-disabled.json is removed.
            (data / 'service-disabled.json').unlink(missing_ok=True)
            report['ok'] = True
            report['migrated_at'] = time.time()
            install.atomic_json(report_dir / 'migration-report.json', report)
            install.atomic_json(report_dir / 'report.json', report)
            return report
        except Exception as exc:
            report['error'] = str(exc)[:1000]
            install.atomic_json(report_dir / 'migration-report.json', report)
            install.atomic_json(report_dir / 'report.json', report)
            err = exc if isinstance(exc, MigrationError) else MigrationError(str(exc))
            err.report_dir = str(report_dir)
            raise err from exc


def _latest_migration_report(data_dir):
    reports_root = Path(data_dir) / 'install-reports'
    if not reports_root.is_dir():
        return None
    candidates = [
        entry for entry in reports_root.iterdir()
        if entry.is_dir() and not entry.is_symlink()
        and entry.name.endswith('-app-migration')
        and (entry / 'migration-report.json').is_file()
    ]
    if not candidates:
        return None
    candidates.sort(key=lambda p: (p.stat().st_mtime, p.name), reverse=True)
    return candidates[0]


def rollback_app_to_legacy(
    data_dir,
    report_dir=None,
    *,
    plist_path=None,
    home=None,
    launchctl=None,
    stop_app_service_fn=None,
    plugin_restorer=None,
):
    """Reverse an app migration back to the legacy script + LaunchAgent state (design 8.3)."""
    data = Path(data_dir).resolve()
    target_report = Path(report_dir).resolve() if report_dir is not None else _latest_migration_report(data)
    if target_report is None or not target_report.is_dir() or target_report.is_symlink():
        raise MigrationError('No app-migration report directory found for rollback')
    report_file = target_report / 'migration-report.json'
    if not report_file.is_file():
        raise MigrationError('Missing migration-report.json in ' + str(target_report))
    migration = json.loads(report_file.read_text(encoding='utf-8'))

    home_dir = Path(home).resolve() if home is not None else Path(migration.get('home') or Path.home()).resolve()
    plist = (
        Path(plist_path)
        if plist_path is not None
        else Path(migration.get('plist_path') or (home_dir / 'Library' / 'LaunchAgents' / (identity.LAUNCHD_LABEL + '.plist')))
    )
    domain = migration.get('launchd_domain') or ('gui/' + str(os.getuid()))

    with control.startup_lock(data, timeout=5):
        # 1. Stop the app-managed service first if a stopper hook was supplied.
        stopped_service = False
        if stop_app_service_fn is not None:
            stop_app_service_fn()
            stopped_service = True

        # 2. Restore previous host hooks / plugins.
        restored_plugins = {'trae': _restore_trae_hooks(target_report)}
        if plugin_restorer is not None:
            restored_plugins['custom'] = plugin_restorer(data, target_report, migration)

        # 3. Remove/restore service-owner.json.
        saved_owner = target_report / 'service-owner-before.json'
        owner_path = data / control.SERVICE_OWNER_FILE
        if saved_owner.is_file():
            install.atomic_bytes(owner_path, saved_owner.read_bytes(), 0o600)
        else:
            owner_path.unlink(missing_ok=True)

        # 4. Restore runtime-location.json (schema 1 or prior schema) and runtime/interpreter.
        saved_locator = target_report / 'runtime-location-before.json'
        locator_path = data / 'runtime-location.json'
        if saved_locator.is_file():
            install.atomic_bytes(locator_path, saved_locator.read_bytes(), 0o600)
        else:
            locator_path.unlink(missing_ok=True)

        saved_interp = target_report / 'interpreter-before'
        interp_path = install.interpreter_path(data)
        if saved_interp.is_file():
            install.atomic_bytes(interp_path, saved_interp.read_bytes(), 0o600)
        else:
            interp_path.unlink(missing_ok=True)

        # 5. Restore service-disabled.json if it existed prior to migration.
        saved_disabled = target_report / 'service-disabled-before.json'
        disabled_path = data / 'service-disabled.json'
        if saved_disabled.is_file():
            install.atomic_bytes(disabled_path, saved_disabled.read_bytes(), 0o600)
        else:
            disabled_path.unlink(missing_ok=True)

        # 6. Restore LaunchAgent plist and call `launchctl bootstrap` (never touch personal tunnel plist).
        launchctl_steps = []
        saved_plist = target_report / 'LaunchAgent-before.plist'
        plist_restored = False
        if saved_plist.is_file():
            plist_bytes = saved_plist.read_bytes()
            _validate_owned_plist_bytes(plist_bytes)
            install.atomic_bytes(plist, plist_bytes, 0o600)
            boot = _run_launchctl(launchctl, ['bootstrap', domain, str(plist)], optional=False)
            launchctl_steps.append({'args': ['bootstrap', domain, str(plist)], 'returncode': boot['returncode']})
            plist_restored = True

        rollback_report = {
            'ok': True,
            'schema': 1,
            'action': 'app-migration-rollback',
            'rolled_back_at': time.time(),
            'report_dir': str(target_report),
            'stopped_app_service': stopped_service,
            'plist_restored': plist_restored,
            'plist_path': str(plist),
            'launchctl_steps': launchctl_steps,
            'plugins': restored_plugins,
        }
        install.atomic_json(target_report / 'rollback-report.json', rollback_report)
        return rollback_report
