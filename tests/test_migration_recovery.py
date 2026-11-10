"""A failed one-time history migration can be safely retried without requests."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import migrate_data


class MigrationRecoveryTests(unittest.TestCase):
    def test_legacy_app_workflow_confirmation_is_not_a_board_request(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory); source = root / 'old'; source.mkdir(); target = root / 'new'
            pending = {'workflow-session': {'source': 'app', 'phase': 'awaiting',
                                            'prompt': 'never execute this workflow business request'}}
            (source / 'confirmation-pending.json').write_text(json.dumps(pending))
            migrate_data.migrate(source, target)
            migrated = target / 'confirmation-pending.json'
            content = json.loads(migrated.read_text()) if migrated.exists() else {}
            self.assertNotIn('workflow-session', content)

    def test_final_marker_failure_can_resume_without_copying_business_requests(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory); source = root / 'old'; source.mkdir(); target = root / 'new'
            (source / 'read-markers.json').write_text(json.dumps({'thread': 1}))
            with closing(sqlite3.connect(source / 'session-hosts.sqlite3')) as db:
                db.execute('CREATE TABLE session_hosts(session_id TEXT PRIMARY KEY, provider TEXT)')
                db.execute("INSERT INTO session_hosts VALUES ('history', 'trae')")
                db.execute('CREATE TABLE trae_requests(request_id TEXT, prompt TEXT, state TEXT)')
                db.execute("INSERT INTO trae_requests VALUES ('business', 'never send this', 'queued')")
                db.commit()
            actual_replace = migrate_data.os.replace
            def fail_final_marker(old, new):
                if Path(new).name == 'migration-from-combined.json':
                    raise OSError('simulated interruption before migration receipt')
                return actual_replace(old, new)
            with patch.object(migrate_data.os, 'replace', side_effect=fail_final_marker):
                with self.assertRaises(OSError):
                    migrate_data.migrate(source, target)
            report = migrate_data.migrate(source, target)
            self.assertIs(report['pending_requests_migrated'], False)
            with closing(sqlite3.connect(target / 'session-hosts.sqlite3')) as db:
                tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                self.assertNotIn('trae_requests', tables)
                self.assertEqual(db.execute('SELECT * FROM session_hosts').fetchall(), [('history', 'trae')])


if __name__ == '__main__':
    unittest.main()
