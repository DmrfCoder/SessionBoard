"""Copy owned board data from the combined installation without modifying it.

Workflow databases, frozen inputs, queues, tokens and runtime releases are never
adopted. The board gets its own token and only observes existing session history.
"""
import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
import time

FILES = ('read-markers.json', 'followup-requests.json', 'created-threads.json',
         'observation-boundary.json', 'confirmation-settings.json',
         'confirmation-pending.json', 'feishu-config.json', 'feishu-state.json',
         'remote-personal-url', 'remote-access-token', 'remote-access.sha256')
DIRECTORIES = ('uploads', 'inline-images')
HOST_TABLES = ('session_hosts', 'trae_turns', 'trae_messages')


def migrate_pending(source, target):
    origin = source/'confirmation-pending.json'
    if not origin.is_file(): return None
    raw = origin.read_bytes()
    backup = target/'legacy-confirmation-pending.json'
    if backup.exists() and backup.read_bytes() != raw:
        raise ValueError('Legacy confirmation audit has changed')
    if not backup.exists():
        backup.write_bytes(raw); backup.chmod(0o600)
    try: saved = json.loads(raw)
    except ValueError: saved = {}
    owned = {k:v for k,v in saved.items() if isinstance(v,dict) and v.get('source')=='board'} if isinstance(saved,dict) else {}
    expected = (json.dumps(owned,ensure_ascii=False,indent=2)+'\n').encode()
    destination=target/'confirmation-pending.json'
    if destination.exists() and destination.read_bytes() not in {raw,expected}:
        raise ValueError('Active board confirmation state must not be overwritten')
    destination.write_bytes(expected); destination.chmod(0o600)
    return {'kept_board_requests':len(owned),'legacy_preserved':str(backup),
            'runtime_sha256':hashlib.sha256(expected).hexdigest()}


def migrate(source, target):
    source, target = Path(source).resolve(), Path(target).resolve()
    if source == target or source in target.parents or target in source.parents:
        raise ValueError('Migration requires disjoint source and destination directories')
    target.mkdir(parents=True, mode=0o700, exist_ok=True)
    marker = target / 'migration-from-combined.json'
    if marker.exists():
        saved = json.loads(marker.read_text())
        if saved['source'] != str(source):
            raise ValueError('This board already adopted data from another installation')
        if saved.get('schema',1)<2:
            saved['confirmation_migration']=migrate_pending(source,target)
            saved['schema']=2
            marker.write_text(json.dumps(saved,ensure_ascii=False,indent=2)+'\n')
        return dict(saved, duplicate=True)
    report = {'schema':2,'source': str(source), 'target': str(target), 'created_at': time.time(),
              'files': {}, 'host_tables': {}, 'pending_requests_migrated': False}
    for name in FILES:
        if name=='confirmation-pending.json':
            report['confirmation_migration']=migrate_pending(source,target)
            continue
        origin, destination = source / name, target / name
        if not origin.is_file():
            continue
        if destination.exists() and destination.read_bytes() != origin.read_bytes():
            raise ValueError('Existing destination must not be overwritten: ' + name)
        if not destination.exists():
            shutil.copy2(origin, destination)
            destination.chmod(0o600)
        report['files'][name] = hashlib.sha256(destination.read_bytes()).hexdigest()
    for name in DIRECTORIES:
        origin, destination = source / name, target / name
        if not origin.is_dir():
            continue
        for path in origin.rglob('*'):
            if not path.is_file() or path.is_symlink():
                continue
            dest = destination / path.relative_to(origin)
            dest.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
            if dest.exists() and dest.read_bytes() != path.read_bytes():
                raise ValueError('Existing image differs: ' + str(dest.relative_to(target)))
            if not dest.exists():
                shutil.copy2(path, dest)
                dest.chmod(0o600)
    original = source / 'session-hosts.sqlite3'
    if original.is_file():
        dest = target / original.name
        journal = target / 'migration-in-progress.json'
        if dest.exists():
            saved = json.loads(journal.read_text()) if journal.is_file() else {}
            if (saved.get('source') != str(source) or
                    saved.get('database_sha256') != hashlib.sha256(dest.read_bytes()).hexdigest()):
                raise ValueError('Existing session-host database is not a resumable migration')
            report['host_tables'] = saved['host_tables']
        else:
            fd, temporary_name = tempfile.mkstemp(prefix='.session-hosts-migration-', dir=target)
            os.close(fd)
            temporary_db = Path(temporary_name)
            try:
                with closing(sqlite3.connect(original.as_uri() + '?mode=ro', uri=True)) as old:
                    old.execute('PRAGMA query_only=ON')
                    with closing(sqlite3.connect(temporary_db)) as new:
                        for name in HOST_TABLES:
                            schema = old.execute('SELECT sql FROM sqlite_master WHERE type=? AND name=?',
                                                 ('table', name)).fetchone()
                            if not schema:
                                continue
                            new.execute(schema[0])
                            rows = old.execute('SELECT * FROM ' + name).fetchall()
                            if rows:
                                new.executemany('INSERT INTO ' + name + ' VALUES (' +
                                                ','.join('?' for _ in rows[0]) + ')', rows)
                            report['host_tables'][name] = len(rows)
                        new.commit()
                saved = {'source': str(source), 'host_tables': report['host_tables'],
                         'database_sha256': hashlib.sha256(temporary_db.read_bytes()).hexdigest()}
                temp_journal = journal.with_suffix('.tmp')
                temp_journal.write_text(json.dumps(saved))
                temp_journal.chmod(0o600)
                os.replace(temp_journal, journal)
                # A concurrent live destination is never replaced.
                os.link(temporary_db, dest)
            finally:
                temporary_db.unlink(missing_ok=True)
            dest.chmod(0o600)
    # No source token, native receipt, queued TRAE task or workflow row is copied.
    temporary = marker.with_suffix('.tmp')
    temporary.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n')
    temporary.chmod(0o600)
    os.replace(temporary, marker)
    return report


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--source', type=Path, default=Path.home()/'.codex/session-board')
    p.add_argument('--target', type=Path, default=Path.home()/'.codex/session-board-ui')
    args = p.parse_args()
    print(json.dumps(migrate(args.source, args.target), ensure_ascii=False))


if __name__ == '__main__':
    main()
