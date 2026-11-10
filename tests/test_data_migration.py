from pathlib import Path
from contextlib import closing
import hashlib
import json
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'scripts'))
import migrate_data


class MigrationTest(unittest.TestCase):
    def make_source(self, root):
        source = root/'old'
        source.mkdir()
        for name in migrate_data.FILES:
            (source/name).write_text(name)
        (source/'token').write_text('do-not-copy-authentication')
        (source/'delivery.sqlite3').write_text('do-not-copy-workflow')
        for folder in migrate_data.DIRECTORIES:
            (source/folder/'thread').mkdir(parents=True)
            (source/folder/'thread/image.png').write_bytes(b'preserve-bytes')
        with closing(sqlite3.connect(source/'session-hosts.sqlite3')) as db:
            for name in migrate_data.HOST_TABLES:
                db.execute('CREATE TABLE '+name+'(id TEXT PRIMARY KEY, value TEXT)')
                db.execute('INSERT INTO '+name+' VALUES (?,?)',('one','history'))
            db.execute('CREATE TABLE trae_requests(id TEXT, prompt TEXT)')
            db.execute('INSERT INTO trae_requests VALUES (?,?)',('active','never replay this'))
            db.commit()
        return source

    def test_preserves_owned_data_without_copying_business_requests_or_mutating_source(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory); source=self.make_source(root); target=root/'new'
            previous={str(p.relative_to(source)):hashlib.sha256(p.read_bytes()).hexdigest()
                      for p in source.rglob('*') if p.is_file()}
            report=migrate_data.migrate(source,target)
            self.assertEqual(report['host_tables'],dict.fromkeys(migrate_data.HOST_TABLES,1))
            for name in migrate_data.FILES:
                dest='legacy-confirmation-pending.json' if name=='confirmation-pending.json' else name
                self.assertEqual((source/name).read_bytes(),(target/dest).read_bytes())
            self.assertFalse((target/'token').exists())
            self.assertFalse((target/'delivery.sqlite3').exists())
            with closing(sqlite3.connect(target/'session-hosts.sqlite3')) as db:
                tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                self.assertEqual(tables,set(migrate_data.HOST_TABLES))
            current={str(p.relative_to(source)):hashlib.sha256(p.read_bytes()).hexdigest()
                     for p in source.rglob('*') if p.is_file()}
            self.assertEqual(previous,current)

    def test_repeat_migration_never_reverts_new_board_changes(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory); source=self.make_source(root); target=root/'new'
            migrate_data.migrate(source,target)
            (target/'read-markers.json').write_text('new read state')
            self.assertTrue(migrate_data.migrate(source,target)['duplicate'])
            self.assertEqual((target/'read-markers.json').read_text(),'new read state')

    def test_conflicting_destination_is_not_overwritten(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory); source=self.make_source(root); target=root/'new'
            target.mkdir(); (target/'read-markers.json').write_text('owned elsewhere')
            with self.assertRaises(ValueError): migrate_data.migrate(source,target)
            self.assertEqual((target/'read-markers.json').read_text(),'owned elsewhere')


if __name__=='__main__': unittest.main()
