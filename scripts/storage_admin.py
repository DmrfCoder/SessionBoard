#!/usr/bin/env python3
"""Administration CLI for `<DATA_DIR>/board-state.sqlite3`: status, migrate, rollback, prune."""
import argparse
import json
from pathlib import Path
import sys

_REPO_ROOT = str(Path(__file__).resolve().parents[1])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from tatai import paths
from tatai.storage import (
    DEFAULT_MAX_AGE_DAYS,
    DEFAULT_MAX_TOTAL_BYTES,
    StorageError,
    migrate_legacy_files,
    prune_ephemeral_files,
    rollback_to_json,
    storage_status,
)


def _build_parser():
    parser = argparse.ArgumentParser(
        description='Manage board-state.sqlite3: inspect status, migrate legacy JSON, rollback to JSON, or prune ephemeral files.',
    )
    parser.add_argument(
        '--data-dir',
        type=Path,
        default=None,
        help='Board data directory (defaults to BOARD_DATA_DIR or ~/.codex/session-board-ui)',
    )
    sub = parser.add_subparsers(dest='command', required=True)

    sub.add_parser('status', help='Output JSON status: schema version, table counts, backups, and DB size')

    mig = sub.add_parser('migrate', help='Idempotently migrate legacy runtime JSON files into board-state.sqlite3')
    mig.add_argument(
        '--keep-originals',
        action='store_true',
        help='Back up and import legacy JSON files without removing original files (for inspection)',
    )

    sub.add_parser(
        'rollback',
        help='Export latest SQLite state back to legacy JSON files (0600 atomic) and archive board-state.sqlite3',
    )

    prn = sub.add_parser('prune', help='Prune expired or over-quota ephemeral attachments and handoffs')
    prn.add_argument('--max-age-days', type=float, default=DEFAULT_MAX_AGE_DAYS)
    prn.add_argument('--max-total-bytes', type=int, default=DEFAULT_MAX_TOTAL_BYTES)
    prn.add_argument('--dry-run', action='store_true')

    return parser


def main(argv=None):
    parser = _build_parser()
    args = parser.parse_args(argv)
    data_dir = args.data_dir if args.data_dir is not None else paths.DATA_DIR
    try:
        if args.command == 'status':
            result = storage_status(data_dir)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0 if result.get('ok', True) else 2
        if args.command == 'migrate':
            result = migrate_legacy_files(data_dir, remove_originals=not args.keep_originals)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
        if args.command == 'rollback':
            result = rollback_to_json(data_dir)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
        if args.command == 'prune':
            result = prune_ephemeral_files(
                data_dir,
                max_age_days=args.max_age_days,
                max_total_bytes=args.max_total_bytes,
                dry_run=args.dry_run,
            )
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
        parser.error(f'unknown command: {args.command}')
        return 2
    except (StorageError, FileNotFoundError, ValueError, OSError) as exc:
        print(json.dumps({'ok': False, 'error': str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
