#!/usr/bin/env python3
"""Import a supplied board snapshot into this standalone board's display metadata."""
import argparse
import hashlib
import json
from pathlib import Path
import sys

import observed_sessions

DEFAULT_DATA = Path.home() / '.codex/session-board-ui'


def import_snapshot(snapshot, data_dir, *, apply=False):
    body = Path(snapshot).read_bytes()
    if len(body) > 8 * 1024 * 1024:
        raise ValueError('board snapshot exceeds the metadata import limit')
    raw = json.loads(body)
    if not isinstance(raw, dict) or not isinstance(raw.get('sessions'), list):
        raise ValueError('expected a board /api/sessions snapshot')
    rows = [observed_sessions.metadata(row, restoring=True) for row in raw['sessions']]
    if len({row['session_id'] for row in rows}) != len(rows):
        raise ValueError('duplicate session identity in snapshot')
    path = Path(data_dir) / 'observed-sessions.json'
    result = {'ok': True, 'mode': 'apply' if apply else 'plan', 'source_sha256': hashlib.sha256(body).hexdigest(),
              'sessions': len(rows), 'running_pending_verification': sum(row['status'] == 'running' for row in rows)}
    if apply:
        result.update(observed_sessions.upsert(path, rows))
    else:
        existing = observed_sessions.read(path, readonly=True)
        result.update(existing=len(existing), missing=sum(row['session_id'] not in existing for row in rows))
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('snapshot', type=Path)
    parser.add_argument('--data-dir', type=Path, default=DEFAULT_DATA)
    parser.add_argument('--apply', action='store_true', help='write only this standalone board metadata file')
    args = parser.parse_args(argv)
    try:
        if args.apply and args.data_dir.resolve() != DEFAULT_DATA.resolve():
            raise ValueError('formal import is restricted to this independent board data directory')
        print(json.dumps(import_snapshot(args.snapshot, args.data_dir, apply=args.apply), ensure_ascii=False))
        return 0
    except (OSError, ValueError, TypeError, KeyError) as exc:
        print(json.dumps({'ok': False, 'error': str(exc)[:300]}), file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
