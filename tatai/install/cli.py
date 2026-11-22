"""CLI entry point invoked by build-app.sh and the macOS menu bar app (`python3 -B -m tatai.install.cli`)."""
import argparse
import json
from pathlib import Path
import sys

sys.dont_write_bytecode = True

from tatai.install.app_installer import (
    AppInstallError,
    assemble_bundle,
    install_or_upgrade_from_bundle,
    read_runtime_status,
    rollback_app_runtime,
)
from tatai.install.migration import (
    MigrationError,
    migrate_legacy_to_app,
    rollback_app_to_legacy,
)


def _print_json(payload, stream=None):
    print(json.dumps(payload, ensure_ascii=False), file=stream or sys.stdout)


def build_parser():
    parser = argparse.ArgumentParser(description='Tatai app-mode runtime installer and migration CLI')
    sub = parser.add_subparsers(dest='command', required=True)

    p_assemble = sub.add_parser('assemble-bundle', help='Assemble payload, plugins, and optional python into Contents/Resources')
    p_assemble.add_argument('--project-root', type=Path, required=True)
    p_assemble.add_argument('--resources-dir', type=Path, required=True)
    p_assemble.add_argument('--app-version', default='0.0.0')
    p_assemble.add_argument('--python-src', type=Path, default=None)
    p_assemble.add_argument('--use-local-python-shim', action='store_true')
    p_assemble.add_argument('--shim-python', default=None)
    p_assemble.add_argument('--compile-pyc', action='store_true')

    p_install = sub.add_parser('install-from-bundle', help='Install or upgrade immutable runtime from bundle Resources')
    p_install.add_argument('--bundle-resources', type=Path, required=True)
    p_install.add_argument('--data-dir', type=Path, required=True)
    p_install.add_argument('--bundle-id', default='net.jofun.tatai')
    p_install.add_argument('--installed-by', default=None)
    p_install.add_argument('--no-prune', action='store_true')

    p_rollback = sub.add_parser('rollback', help='Roll back app runtime to the previous version')
    p_rollback.add_argument('--data-dir', type=Path, required=True)
    p_rollback.add_argument('--report-dir', type=Path, default=None)

    p_migrate = sub.add_parser('migrate-from-legacy', help='Migrate a legacy LaunchAgent install to app mode')
    p_migrate.add_argument('--bundle-resources', type=Path, required=True)
    p_migrate.add_argument('--data-dir', type=Path, required=True)
    p_migrate.add_argument('--plist-path', type=Path, default=None)
    p_migrate.add_argument('--home', type=Path, default=None)
    p_migrate.add_argument('--bundle-id', default='net.jofun.tatai')
    p_migrate.add_argument('--installed-by', default=None)

    p_mig_rb = sub.add_parser('rollback-to-legacy', help='Roll back an app migration to the legacy LaunchAgent install')
    p_mig_rb.add_argument('--data-dir', type=Path, required=True)
    p_mig_rb.add_argument('--report-dir', type=Path, default=None)
    p_mig_rb.add_argument('--plist-path', type=Path, default=None)
    p_mig_rb.add_argument('--home', type=Path, default=None)

    p_status = sub.add_parser('status', help='Print current runtime-location, interpreter, and service-owner status')
    p_status.add_argument('--data-dir', type=Path, required=True)

    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == 'assemble-bundle':
            result = assemble_bundle(
                args.project_root,
                args.resources_dir,
                app_version=args.app_version,
                python_src=args.python_src,
                use_local_python_shim=args.use_local_python_shim,
                shim_python=args.shim_python,
                compile_pyc=args.compile_pyc,
            )
        elif args.command == 'install-from-bundle':
            result = install_or_upgrade_from_bundle(
                args.bundle_resources,
                args.data_dir,
                bundle_id=args.bundle_id,
                installed_by=args.installed_by,
                prune_stale=not args.no_prune,
            )
        elif args.command == 'rollback':
            result = rollback_app_runtime(args.data_dir, report_dir=args.report_dir)
        elif args.command == 'migrate-from-legacy':
            result = migrate_legacy_to_app(
                args.data_dir,
                args.bundle_resources,
                plist_path=args.plist_path,
                home=args.home,
                bundle_id=args.bundle_id,
                installed_by=args.installed_by,
            )
        elif args.command == 'rollback-to-legacy':
            result = rollback_app_to_legacy(
                args.data_dir,
                report_dir=args.report_dir,
                plist_path=args.plist_path,
                home=args.home,
            )
        elif args.command == 'status':
            result = {'ok': True, **read_runtime_status(args.data_dir)}
        else:
            parser.error('Unknown command')
            return 2
        _print_json(result)
        return 0
    except (AppInstallError, MigrationError, OSError, ValueError) as exc:
        payload = {'ok': False, 'error': str(exc)[:1000]}
        if getattr(exc, 'report_dir', None):
            payload['report_dir'] = exc.report_dir
        _print_json(payload, stream=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
