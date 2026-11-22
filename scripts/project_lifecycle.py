"""Manage only this project's service and plugins; uninstall preserves user data."""
import argparse
import json
from pathlib import Path
import subprocess
import sys
import time

import service_control as control
import project_install as install


class UninstallError(RuntimeError):
    """A failed uninstall whose recovery result is separate from its error."""
    def __init__(self, report):
        self.report = report
        super().__init__(report['error'])


def _restore_after_failed_uninstall(data):
    """Use only this project's formal install path after releasing its lock."""
    from contextlib import redirect_stderr, redirect_stdout
    from io import StringIO
    output, diagnostics = StringIO(), StringIO()
    try:
        with redirect_stdout(output), redirect_stderr(diagnostics):
            code = install_with_integrations(data, retained=True)
        result = {'ok': code == 0, 'exit_code': code}
        text = output.getvalue().strip()
        if text:
            try:
                result['installation'] = json.loads(text)
            except ValueError:
                result['installation_output'] = text[-4000:]
        if diagnostics.getvalue().strip():
            result['diagnostic'] = diagnostics.getvalue().strip()[-4000:]
        return result
    except Exception as exc:
        return {'ok': False, 'error': str(exc)[:2000]}


def uninstall(data, *, plugins=True, timeout=30):
    data = Path(data).resolve()
    state = {'changed': False, 'removed': []}
    try:
        return _uninstall_locked(data, plugins=plugins, timeout=timeout, state=state)
    except Exception as exc:
        # Preflight failures have changed nothing. Service-only intentionally
        # keeps its existing stop-only semantics and never installs plugins.
        if not plugins or not state['changed']:
            raise
        recovery = _restore_after_failed_uninstall(data)
        raise UninstallError({'ok': False, 'error': str(exc)[:2000],
            'service': control.SERVICE, 'data_preserved': str(data),
            'removed_before_failure': state['removed'], 'rollback_attempted': True,
            'rollback_success': recovery.get('ok') is True, 'rollback': recovery}) from exc


def _uninstall_locked(data, *, plugins=True, timeout=30, state=None):
    data = Path(data).resolve()
    deadline = time.monotonic() + timeout
    removed = state['removed'] if state is not None else []
    with control.startup_lock(data, min(2, timeout)):
        control._assert_idle(data)
        plist = control._plist_path()
        if plist.exists():
            _, verified_root=install._plist_owned(plist)
            install._assert_managed_listener(verified_root,data,deadline)
        elif control._listener_pids(deadline):
            raise control.ServiceControlError('Unmanaged listener found; uninstall refuses to stop it')
        import connection_lifecycle
        if plugins:
            connection_lifecycle.ensure_idle(data)
            import trae_integration
            trae_integration.ensure_idle(data)
            import claude_integration
            claude_cli = None
            if claude_integration.owned_here(data):
                # Only an installation that set up Claude ever calls the Claude CLI.
                claude_cli = claude_integration.cli_path()
                claude_integration.ownership(claude_cli, data)  # refuse foreign same-name entries first
            import antigravity_integration
            agy_cli = None
            if antigravity_integration.owned_here(data):
                agy_cli = antigravity_integration.cli_path()
                antigravity_integration.ownership(agy_cli)
        data.mkdir(parents=True,exist_ok=True,mode=0o700)
        if state is not None:
            state['changed'] = True
        install.atomic_json(data/'service-disabled.json', {'uninstalled_at':time.time(),'service':control.SERVICE})
        if plugins:
            connection_lifecycle.shutdown(data)
            trae_integration.shutdown(data)
        if plist.exists():
            value, root = install._plist_owned(plist)
            install._assert_managed_listener(root, data, deadline)
            if control._launch_info(deadline):
                control._launch(['launchctl', 'bootout', control._job()], deadline)
            while control._listener_pids(deadline):
                control._remaining(deadline)
                time.sleep(0.1)
            plist.unlink()
            removed.append(control.LABEL)
        elif control._listener_pids(deadline):
            raise control.ServiceControlError('Unmanaged listener found; uninstall refuses to stop it')
        import tunnel_control
        if tunnel_control.uninstall(data): removed.append(tunnel_control.LABEL)
        if plugins:
            trae_result=trae_integration.uninstall(data)
            if (trae_result.get('extension') or {}).get('removed'):
                removed.append(trae_result['extension']['extension'])
            claude_result = claude_integration.uninstall(data, claude_cli) if claude_cli else {'removed': []}
            removed.extend(claude_result['removed'])
            agy_result = antigravity_integration.uninstall(data, agy_cli) if agy_cli else {'removed': []}
            removed.extend(agy_result['removed'])
            # A runtime-only (Claude-only) install never registered the Codex plugin.
            installed = list(install.PLUGIN_NAMES) if previous_codex_choice(data) else []
            if installed:
                from app_server_bridge import resolve_codex_cli
                cli = resolve_codex_cli()
            for name in installed:
                r = subprocess.run([str(cli), 'plugin', 'remove', name+'@personal', '--json'],
                                   capture_output=True, text=True, timeout=45)
                if r.returncode:
                    raise RuntimeError('Official plugin uninstall failed for ' + name + ': ' + r.stderr[:200])
                removed.append(name+'@personal')
    return {'ok': True, 'removed': removed, 'data_preserved': str(data)}



def retained_distribution_plan(data):
    """Recover an exact own distribution without requiring its source checkout."""
    import os
    import stat
    data = Path(data).resolve()
    locator_path = data / 'runtime-location.json'
    if locator_path.is_symlink():
        raise RuntimeError('Runtime locator must be an owned regular file')
    locator = json.loads(locator_path.read_text())
    runtime = Path(locator['root']).resolve()
    if data / 'runtime/releases' not in runtime.parents:
        raise RuntimeError('Retained runtime does not belong to this project installation')
    candidates = sorted((data / 'install-reports').glob('*/report.json'),
                        key=lambda path: path.stat().st_mtime, reverse=True)
    for path in candidates:
        if path.is_symlink():
            continue
        info = path.stat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
            continue
        saved = json.loads(path.read_text())
        plan = saved.get('plan')
        if saved.get('ok') is not True or not isinstance(plan, dict):
            continue
        if Path(plan.get('release_root', '')).resolve() != runtime:
            continue
        if Path(plan.get('data_dir', '')).resolve() != data or Path(plan.get('home', '')).resolve() != Path.home().resolve():
            raise RuntimeError('Retained installer plan has a different project home or data directory')
        if (plan.get('release_hash') != locator.get('content_hash')
                or plan.get('runtime_version') != locator.get('version')
                or install.manifest_hash(plan['files']) != plan['release_hash']):
            raise RuntimeError('Retained installer plan no longer matches the runtime locator')
        install._verify_tree(runtime, plan['files'])
        if install.build_version(runtime) != plan['runtime_version']:
            raise RuntimeError('Retained runtime version changed')
        packages = plan.get('packages')
        names = {item.get('name') for item in packages} if isinstance(packages, list) else None
        if names not in ({*()}, set(install.PLUGIN_NAMES)) or len(packages) != len(names):
            raise RuntimeError('Retained distribution includes another project package')
        restored = []
        for package in packages:
            name, version = package['name'], package['version']
            snapshot = Path(package['snapshot']).resolve()
            owned = data / 'runtime/plugin-packages' / name
            expected_cache = Path.home() / '.codex/plugins/cache/personal' / name / version
            if (owned not in snapshot.parents or snapshot.name != package['content_hash']
                    or install.manifest_hash(package['files']) != package['content_hash']
                    or package.get('plugin_id') != name + '@personal'
                    or Path(package['registration']).absolute() != Path.home() / 'plugins' / name
                    or Path(package['installed_root']).absolute() != expected_cache):
                raise RuntimeError('Retained package paths or identity do not belong to this project')
            install._verify_tree(snapshot, package['files'])
            manifest = json.loads((snapshot / '.codex-plugin/plugin.json').read_text())
            if manifest.get('name') != name or manifest.get('version') != version:
                raise RuntimeError('Retained package manifest differs from its installation plan')
            restored.append({**package, 'source': str(snapshot), 'snapshot': str(snapshot)})
        expected_locator = data / 'runtime-location.json'
        expected_marketplace = Path.home() / '.agents/plugins/marketplace.json'
        if Path(plan['locator']).absolute() != expected_locator or Path(plan['marketplace']).absolute() != expected_marketplace:
            raise RuntimeError('Retained distribution has foreign registration paths')
        return {**plan, 'project_root': str(runtime), 'release_root': str(runtime), 'packages': restored}
    raise RuntimeError('No successful own installation report matches the retained runtime')


def previous_codex_choice(data):
    """Whether the last successful install included the Codex plugin (default: yes)."""
    reports = sorted((Path(data) / 'install-reports').glob('*/report.json'),
                     key=lambda path: path.stat().st_mtime, reverse=True)
    for path in reports:
        try:
            saved = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if saved.get('ok') is True and isinstance(saved.get('plan'), dict):
            return bool(saved['plan'].get('packages'))
    return True


def install_with_integrations(data, *, retained=False, codex=None, enable_claude=False, enable_antigravity=False):
    """Finish backend installation, then restore retained own TRAE/Claude/Antigravity selections."""
    from contextlib import redirect_stdout
    from io import StringIO
    output=StringIO()
    source_root = Path(__file__).resolve().parents[1]
    if codex is None:
        codex = previous_codex_choice(data)
    use_retained = retained or any(not (source_root / 'plugins' / name).is_dir() for name in install.PLUGIN_NAMES)
    with redirect_stdout(output):
        if use_retained:
            plan = retained_distribution_plan(data)
            report_dir, result = install.apply_plan(plan)
            print(json.dumps({'ok': result.get('ok') is True, 'mode': 'apply',
                'report': str(report_dir / 'report.json'), 'app_restart_required': True,
                'retained_distribution': True}, ensure_ascii=False))
            code = 0 if result.get('ok') is True else 1
        else:
            code=install.main(['--apply','--data-dir',str(data)] + ([] if codex else ['--no-codex-plugin']))
    text=output.getvalue().strip()
    if code:
        if text:print(text)
        return code
    try:
        report=json.loads(text) if text else {'ok':True}
    except ValueError:
        report={'ok':True,'installation_output':text}
    import trae_integration
    restored=trae_integration.reinstall_registered(data)
    report['trae_restoration']=restored
    import claude_integration
    if enable_claude:
        try:
            claude=claude_integration.apply(data)
            claude_restored={'ok':True,'restored':True,'version':claude['version']}
        except Exception as exc:
            claude_restored={'ok':False,'restored':False,'error':str(exc)[:1000]}
    else:
        claude_restored=claude_integration.reinstall_registered(data)
    report['claude_restoration']=claude_restored
    import antigravity_integration
    if enable_antigravity:
        try:
            agy=antigravity_integration.apply(data)
            agy_restored={'ok':True,'restored':True,'version':agy['version']}
        except Exception as exc:
            agy_restored={'ok':False,'restored':False,'error':str(exc)[:1000]}
    else:
        agy_restored=antigravity_integration.reinstall_registered(data)
    report['antigravity_restoration']=agy_restored
    report['ok']=(report.get('ok',True) and restored.get('ok') is True
                  and claude_restored.get('ok') is True and agy_restored.get('ok') is True)
    if not report['ok']:
        report['error']='Backend installed, but retained TRAE/Claude/Antigravity integrations were not fully restored'
    print(json.dumps(report,ensure_ascii=False))
    return 0 if report['ok'] else 1


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('action', choices=['status', 'restart', 'uninstall', 'install',
                                      'claude-enable', 'claude-disable', 'claude-status',
                                      'antigravity-enable', 'antigravity-disable', 'antigravity-status'])
    p.add_argument('--data-dir', type=Path, default=control._default_data_dir())
    p.add_argument('--service-only', action='store_true')
    codex = p.add_mutually_exclusive_group()
    codex.add_argument('--codex-plugin', dest='codex', action='store_true', default=None,
                       help='Install the Codex plugin with the backend')
    codex.add_argument('--no-codex-plugin', dest='codex', action='store_false',
                       help='Install the backend without the Codex plugin (Codex config untouched)')
    p.add_argument('--claude', action='store_true', help='Also enable the Claude Code plugin during install')
    p.add_argument('--antigravity', action='store_true', help='Also enable the Antigravity plugin during install')
    args = p.parse_args()
    if args.action == 'install':
        return install_with_integrations(args.data_dir, codex=args.codex,
                                         enable_claude=args.claude, enable_antigravity=args.antigravity)
    if args.action.startswith('antigravity-'):
        import antigravity_integration
        try:
            if args.action == 'antigravity-enable':
                result = antigravity_integration.apply(args.data_dir)
                result = {'ok': True, 'plugin_id': result['plugin_id'], 'version': result['version'],
                          'restart_antigravity_sessions': 'Active and new Antigravity sessions discover global plugins automatically'}
            elif args.action == 'antigravity-disable':
                result = {'ok': True, **antigravity_integration.uninstall(args.data_dir, forget=True)}
            else:
                result = {'ok': True, **antigravity_integration.status(args.data_dir)}
        except Exception as exc:
            print(json.dumps({'ok': False, 'error': str(exc)[:2000]}, ensure_ascii=False))
            return 1
        print(json.dumps(result, ensure_ascii=False))
        return 0
    if args.action.startswith('claude-'):
        import claude_integration
        try:
            if args.action == 'claude-enable':
                result = claude_integration.apply(args.data_dir)
                result = {'ok': True, 'plugin_id': result['plugin_id'], 'version': result['version'],
                          'restart_claude_sessions': 'New Claude sessions load the plugin; running ones pick it up too'}
            elif args.action == 'claude-disable':
                result = {'ok': True, **claude_integration.uninstall(args.data_dir, forget=True)}
            else:
                result = {'ok': True, **claude_integration.status(args.data_dir)}
        except Exception as exc:
            print(json.dumps({'ok': False, 'error': str(exc)[:2000]}, ensure_ascii=False))
            return 1
        print(json.dumps(result, ensure_ascii=False))
        return 0
    if args.action == 'uninstall':
        try:
            result = uninstall(args.data_dir, plugins=not args.service_only)
        except UninstallError as exc:
            print(json.dumps(exc.report, ensure_ascii=False))
            return 1
        except Exception as exc:
            print(json.dumps({'ok': False, 'error': str(exc)[:2000], 'service': control.SERVICE,
                'rollback_attempted': False, 'rollback_success': None}, ensure_ascii=False))
            return 1
    elif args.action == 'restart':
        location = json.loads((args.data_dir/'runtime-location.json').read_text())
        result = control.restart(root=location['root'], data_dir=args.data_dir)
    else:
        result = {'service': control.SERVICE, 'label': control.LABEL,
                  'port': control.PORT, 'health': control._health(time.monotonic()+5),
                  'data_dir': str(args.data_dir)}
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    sys.exit(main())
