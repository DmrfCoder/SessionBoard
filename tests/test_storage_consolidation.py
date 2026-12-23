"""Comprehensive tests for M1-5 consolidated SQLite board state storage (`board-state.sqlite3`).

Covers:
- Automatic single-transaction migration of all 14 legacy JSON state files with 0600 backups
- Retention of standalone bootstrap/auth/relay/session-hosts/user-config files untouched
- Strict idempotency and crash-recovery (post-commit pre-unlink) safety
- Incremental migration when tests write fresh legacy JSON files
- Live SQLite mutations followed by lossless rollback to JSON + `.rolled-back.<ts>` archival + re-migration
- Corrupt / truncated / invalid-schema JSON fault tolerance (never blocks startup)
- Rejection of unknown higher schema versions (`schema_migrations` and `PRAGMA user_version`)
- Symlink refusal security guards (database, WAL sidecar, data dir, legacy JSON files)
- External statusline JSON cache sync without deleting the statusline cache file
- Conservative ephemeral attachment/handoff/report cleanup (`prune_ephemeral_files`)
- `scripts/storage_admin.py` CLI (`status`, `migrate`, `rollback`, `prune`)
- Dynamic `paths.DATA_DIR`, partial test patching, and custom-path backward compatibility
"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import io
import json
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))

import antigravity_followups
import antigravity_statusline
import claude_followups
import claude_statusline
import confirmation_gate
import feishu_bridge
import observed_sessions
import session_hosts
from tatai.storage.schema import MIGRATIONS
from tatai import paths, storage
from tatai.core import board as core_board
from tatai.hosts.antigravity import state as antigravity_state
from tatai.storage.errors import UnsafeStoragePathError, UnsupportedSchemaVersionError
from tatai.storage.stores import get_worktree_store
from tatai.web import handler as web_handler
import storage_admin

SID_CODEX = '01a1bf0d-720f-7763-b544-b8daa71b4001'
SID_CLAUDE = '01a1bf0d-720f-7763-b544-b8daa71b4002'
SID_AGY = '01a1bf0d-720f-7763-b544-b8daa71b4003'
SID_TRAE = '01a1bf0d-720f-7763-b544-b8daa71b4004'
SID_NEW = '01a1bf0d-720f-7763-b544-b8daa71b4099'


def _populate_all_legacy_files(data_dir):
    """Populate `data_dir` with realistic payloads for all 14 migratable JSON state files."""
    data_dir = Path(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    files = {
        'observed-sessions.json': {
            'version': 1,
            'sessions': {
                SID_CODEX: {
                    'session_id': SID_CODEX,
                    'provider': 'codex',
                    'native_session_id': SID_CODEX,
                    'title': 'Codex 任务',
                    'cwd': '/work/codex-app',
                    'project_name': 'codex-app',
                    'status': 'completed',
                    'model': 'gpt-5-codex',
                    'effort': 'high',
                    'created_by_board': True,
                    'app_unread': False,
                    'created_at': 1000.0,
                    'updated_at': 1050.0,
                    'last_activity_at': 1050.0,
                    'prompt_at': 1040.0,
                    'last_turn_tokens': 12345,
                    'last_turn_duration_ms': 4200,
                    'origin': 'board',
                    'endpoint': 'codex_cli',
                },
                SID_CLAUDE: {
                    'session_id': SID_CLAUDE,
                    'provider': 'claude',
                    'native_session_id': '2b3c4d5e-0000-4000-8000-0000000000bb',
                    'title': 'Claude 桌面会话',
                    'cwd': '/work/claude-proj',
                    'project_name': 'claude-proj',
                    'status': 'running',
                    'model': '<synthetic>',  # must be stripped during migration
                    'effort': 'max',
                    'desktop_local_id': 'local_abc123',
                    'created_at': 2000.0,
                    'updated_at': 2100.0,
                    'last_activity_at': 2100.0,
                },
                SID_AGY: {
                    'session_id': SID_AGY,
                    'provider': 'antigravity',
                    'native_session_id': '3c4d5e6f-0000-4000-8000-0000000000cc',
                    'title': 'Antigravity IDE 任务',
                    'cwd': '/work/agy-proj',
                    'project_name': 'agy-proj',
                    'status': 'completed',
                    'model': 'gemini-3-pro',
                    'origin': 'app',
                    'endpoint': 'antigravity_app',
                    'sub_origin': 'ide',
                    'created_at': 3000.0,
                    'updated_at': 3020.0,
                    'last_activity_at': 3020.0,
                },
            },
        },
        'created-threads.json': {
            SID_CODEX: {
                'session_id': SID_CODEX,
                'provider': 'codex',
                'title': 'Codex 任务',
                'cwd': '/work/codex-app',
                'created_by_board': True,
                'status': 'completed',
                'created_at': 1000.0,
                'updated_at': 1050.0,
                'last_activity_at': 1050.0,
            },
        },
        'read-markers.json': {
            SID_CODEX: 1050.0,
            SID_AGY: 3020.0,
        },
        'archived-sessions.json': {
            SID_AGY: 3100.5,
        },
        'followup-requests.json': {
            f'{SID_CODEX}:req-alpha-01': 1045.0,
            f'{SID_CLAUDE}:req-beta-02': 2050.0,
        },
        'observation-boundary.json': {
            'boot_id': 1700000000,
            'observed_since': 1700001234.5,
        },
        'claude-prefs.json': {
            SID_CLAUDE: {'standby_minutes': 15, 'away': True, 'remote_allow': True},
        },
        'antigravity-prefs.json': {
            SID_AGY: {
                'standby_minutes': 15,
                'away': True,
                'remote_allow': False,
                'standby_auto_by_away': True,
            },
        },
        'antigravity-transport.json': {
            'mode': 'cli',
            'updated_at': 3050.0,
        },
        'claude-plan-usage.json': {
            'windows': [
                {'windowDurationMins': 300, 'remainingPercent': 72.5, 'resetsAt': 1795070000.0},
                {'windowDurationMins': 10080, 'remainingPercent': 88.0, 'resetsAt': 1795500000.0},
            ],
            'sampledAt': 5000.0,
            'extraModels': [{'model': 'Sonnet', 'remainingPercent': 95.0}],
        },
        'antigravity-plan-usage.json': {
            'windows': [
                {'windowDurationMins': 300, 'remainingPercent': 81.0, 'resetsAt': 1795071111.0},
            ],
            'sampledAt': 5100.0,
            'planTier': 'Pro',
        },
        'confirmation-settings.json': {
            SID_CODEX: True,
            SID_CLAUDE: True,
        },
        'confirmation-pending.json': {
            SID_CLAUDE: {
                'phase': 'awaiting',
                'source': 'board',
                'prompt': '请先复述再重构存储层',
                'turn_id': 'turn-restate-42',
                'summary': '计划拆分为 SQLite 存储包',
            },
        },
        'feishu-state.json': {
            'version': 2,
            'started_at': 4000.0,
            'last_final_keys': {SID_CODEX: 'deadbeef' * 8},
            'active_sessions': [SID_CLAUDE],
            'cards': {SID_CODEX: {'message_id': 'om_123', 'at': 4100.0, 'count': 2}},
            'awaiting_sent': ['boot.ticket1'],
        },
    }
    raw_bytes = {}
    for name, payload in files.items():
        content = json.dumps(payload, ensure_ascii=False, indent=2).encode('utf-8')
        (data_dir / name).write_bytes(content)
        raw_bytes[name] = content
    return files, raw_bytes


def _populate_standalone_files(data_dir):
    """Create retained standalone files that must NEVER be migrated or deleted."""
    data_dir = Path(data_dir)
    standalone = {
        'runtime-location.json': b'{"schema": 2, "root": "/tmp/release"}\n',
        'service-disabled.json': b'{"disabled": false}\n',
        'service-owner.json': b'{"owner": "launchd"}\n',
        'token': b'board-token-secret',
        'connector-token': b'a' * 64,
        'auth-settings.json': b'{"enforce": false}\n',
        'feishu-config.json': b'{"profile": "p", "chat_id": "oc_1"}\n',
    }
    for name, body in standalone.items():
        p = data_dir / name
        p.write_bytes(body)
        os.chmod(p, 0o600)
    (data_dir / 'relay').mkdir(mode=0o700, exist_ok=True)
    relay_dev = data_dir / 'relay' / 'devices.json'
    relay_dev.write_bytes(b'{"devices": []}\n')
    os.chmod(relay_dev, 0o600)
    hosts_db = data_dir / 'session-hosts.sqlite3'
    with closing(sqlite3.connect(str(hosts_db))) as conn:
        conn.execute('CREATE TABLE IF NOT EXISTS session_hosts(session_id TEXT PRIMARY KEY)')
        conn.commit()
    os.chmod(hosts_db, 0o600)
    return standalone


class StorageConsolidationTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.data = self.root / 'board-data'
        self.data.mkdir(mode=0o700)

    def test_worktree_settings_keep_legacy_value_when_persisting_new_toggle(self):
        merge = 'auto_merge_on_complete'
        commit = 'auto_commit_main_after_deploy'
        isolated = 'enforce_isolated_writes'
        sync = 'sync_remote_before_deploy'
        storage.set_kv(self.data, 'worktree_settings', {merge: False})
        with storage.open_db(self.data, readonly=True) as conn:
            schema_before = storage.read_schema_version(conn)

        store = get_worktree_store(self.data)
        self.assertEqual(store.get_settings(), {merge: False, commit: True, isolated: True, sync: True, 'auto_deploy_after_merge': True})
        expected = {merge: False, commit: False, isolated: True, sync: True, 'auto_deploy_after_merge': True}
        self.assertEqual(store.set_settings({commit: False}), expected)
        with self.assertRaises(ValueError):
            store.set_settings({sync: 'false'})
        expected[sync] = False
        self.assertEqual(store.set_settings({sync: False}), expected)
        self.assertEqual(storage.get_kv(self.data, 'worktree_settings'), expected)
        with storage.open_db(self.data, readonly=True) as conn:
            self.assertEqual(storage.read_schema_version(conn), schema_before)

    def test_schema_upgrades_previous_versions_without_overwriting_rows(self):
        for version in (1, 2, 3):
            with self.subTest(version=version):
                data = self.root / f'v{version}'
                data.mkdir(mode=0o700)
                with closing(sqlite3.connect(str(data / storage.DB_FILENAME))) as conn:
                    for number, name, ddl in MIGRATIONS[:version]:
                        conn.executescript(ddl)
                        conn.execute('INSERT INTO schema_migrations VALUES (?, ?, ?)', (number, name, 10))
                    conn.execute(f'PRAGMA user_version={version}')
                    conn.execute('INSERT INTO read_markers VALUES (?, ?, ?)', (SID_CODEX, 1, 2))
                    if version >= 2:
                        conn.execute(
                            "INSERT INTO worktree_repo_prefs VALUES ('/repo', 'use_worktree', 30)",
                        )
                    conn.commit()

                store = get_worktree_store(data)
                self.assertEqual(store.list_integration_jobs(), [])
                with storage.open_db(data, readonly=True) as conn:
                    self.assertEqual(storage.read_schema_version(conn), storage.SCHEMA_VERSION)
                    self.assertEqual(tuple(conn.execute('SELECT * FROM read_markers').fetchone()), (SID_CODEX, 1, 2))
                    migrations = conn.execute('SELECT version, applied_at FROM schema_migrations ORDER BY version').fetchall()
                    self.assertEqual([row['version'] for row in migrations], [v for v, _, _ in MIGRATIONS])
                    self.assertEqual([row['applied_at'] for row in migrations[:version]], [10] * version)
                    indexes = {row['name']: row['unique'] for row in conn.execute(
                        'PRAGMA index_list(worktree_integration_jobs)',
                    )}
                    self.assertEqual(indexes['idx_wt_int_jobs_turn'], 1)
                    self.assertIn('idx_wt_int_jobs_repo_state', indexes)
                    self.assertIn('idx_wt_int_jobs_session', indexes)
                if version >= 2:
                    self.assertEqual(store.get_repo_preference('/repo'), 'use_worktree')

    @staticmethod
    def _integration_job(store, job_id, turn_key, **fields):
        values = {
            'repo_root': '/repo', 'worktree_session_id': SID_CODEX, 'bound_session_id': SID_CODEX,
            'branch_name': 'tower/isolated', 'target_branch': 'main',
        }
        return store.create_integration_job(job_id, turn_key=turn_key, **{**values, **fields})

    def test_integration_jobs_are_idempotent_per_turn_and_conditionally_updated(self):
        store = get_worktree_store(self.data)
        first = self._integration_job(store, 'job-a', 'turn-1', head_commit='a', meta={'base': 'base'})
        duplicate = self._integration_job(store, 'other-id', 'turn-1', state='pending', head_commit='b')
        self.assertEqual(duplicate, first)
        self.assertIsNone(store.get_integration_job('other-id'))
        self.assertEqual(store.get_integration_job_by_turn(SID_CODEX, 'turn-1'), first)
        self.assertIsNone(store.update_integration_job('job-a', expected_state='merging', state='merged'))
        updated = store.update_integration_job(
            'job-a', expected_state='queued', state='blocked', blocker='merge_conflict', blocked_at=50,
        )
        self.assertEqual((updated['state'], updated['blocker'], updated['blocked_at']), ('blocked', 'merge_conflict', 50))
        patched = store.patch_integration_job_meta('job-a', {'conflict_files': ['example.txt']})
        self.assertEqual(patched['meta'], {'base': 'base', 'conflict_files': ['example.txt']})
        second = self._integration_job(store, 'job-b', 'turn-2', deploy_requested=True)
        self.assertEqual(store.get_latest_integration_job(SID_CODEX), second)
        self.assertEqual(store.list_integration_jobs(repo_root='/repo', state=('blocked', 'queued'), limit=1), [patched])
        self.assertEqual(store.list_integration_jobs(worktree_session_id=SID_CODEX, deploy_requested=True), [second])
        self.assertEqual(store.count_integration_jobs(repo_root='/repo', deploy_requested=False), 1)
        self.assertEqual(store.integration_job_stats(repo_root='/repo'), {'blocked': 1, 'queued': 1})

    def test_repository_lease_excludes_other_holders_and_allows_expired_takeover(self):
        store = get_worktree_store(self.data)
        self._integration_job(store, 'job', 'turn')
        with patch('tatai.storage.stores.time.time', return_value=100):
            lease = store.acquire_repo_lease('/repo', holder_kind='deploy', holder_id='old', lease_ttl=10)
            self.assertEqual(lease['expires_at'], 110)
            self.assertIsNone(store.acquire_repo_lease('/repo', holder_kind='post_commit', holder_id='other'))
            self.assertIsNone(store.claim_next_integration_job('/repo'))
            self.assertFalse(store.release_repo_lease('/repo', holder_kind='merge', holder_id='old'))
            self.assertTrue(store.renew_repo_lease('/repo', holder_kind='deploy', holder_id='old', lease_ttl=10))
            self.assertIsNotNone(store.acquire_repo_lease('/independent', holder_kind='deploy', holder_id='old', lease_ttl=5))
        with patch('tatai.storage.stores.time.time', return_value=110):
            self.assertIsNone(store.get_repo_lease('/repo'))
            self.assertFalse(store.renew_repo_lease('/repo', holder_kind='deploy', holder_id='old'))
            self.assertEqual(store.claim_next_integration_job('/repo')['job_id'], 'job')
            self.assertEqual(store.get_repo_lease('/repo')['holder_id'], 'job')
            self.assertFalse(store.release_repo_lease('/repo', holder_kind='deploy', holder_id='old'))
            self.assertEqual(store.cleanup_expired_repo_leases(), 1)
            self.assertEqual(len(store.list_repo_leases(include_expired=True)), 1)
            self.assertEqual(store.repo_lease_stats(), {'merge': 1})

    def test_repository_lease_can_fence_stale_owners_with_reused_holder_id(self):
        store = get_worktree_store(self.data)
        with patch('tatai.storage.stores.time.time', return_value=100):
            old = store.acquire_repo_lease('/repo', holder_kind='merge', holder_id='job', lease_ttl=1)
        with patch('tatai.storage.stores.time.time', return_value=101):
            current = store.acquire_repo_lease('/repo', holder_kind='merge', holder_id='job')
            self.assertFalse(store.renew_repo_lease('/repo', holder_kind='merge', holder_id='job',
                                                    acquired_at=old['acquired_at']))
            self.assertFalse(store.release_repo_lease('/repo', holder_kind='merge', holder_id='job',
                                                      acquired_at=old['acquired_at']))
            self.assertEqual(store.get_repo_lease('/repo'), current)

    def test_integration_claim_is_fifo_and_atomic(self):
        store = get_worktree_store(self.data)
        with patch('tatai.storage.stores.time.time', return_value=100):
            self._integration_job(store, 'blocked', 'turn-0', state='blocked')
            self._integration_job(store, 'z-older', 'turn-1')
            self._integration_job(store, 'a-newer', 'turn-2')

        # A failing job update must also roll back the lease insert.
        with storage.open_db(self.data) as conn:
            conn.execute("""
                CREATE TRIGGER reject_claim BEFORE UPDATE OF state ON worktree_integration_jobs
                WHEN NEW.state='merging' BEGIN SELECT RAISE(ABORT, 'reject claim'); END
            """)
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'reject claim'):
            store.claim_next_integration_job('/repo')
        self.assertIsNone(store.get_repo_lease('/repo'))
        self.assertEqual(store.get_integration_job('z-older')['state'], 'queued')
        with storage.open_db(self.data) as conn:
            conn.execute('DROP TRIGGER reject_claim')

        ready = threading.Barrier(4)

        def claim(holder_id):
            ready.wait(timeout=5)
            return holder_id, get_worktree_store(self.data).claim_next_integration_job('/repo', holder_id=holder_id)

        with ThreadPoolExecutor(max_workers=4) as pool:
            winners = [(holder_id, job) for holder_id, job in pool.map(claim, ('a', 'b', 'c', 'd')) if job]
        self.assertEqual(len(winners), 1)
        holder_id, job = winners[0]
        self.assertEqual((job['job_id'], job['state']), ('z-older', 'merging'))
        self.assertEqual(store.get_repo_lease('/repo')['holder_id'], holder_id)
        self.assertEqual(store.get_integration_job('a-newer')['state'], 'queued')
        self.assertTrue(store.release_repo_lease('/repo', holder_kind='merge', holder_id=holder_id))
        self.assertEqual(store.claim_next_integration_job('/repo')['job_id'], 'a-newer')

    def test_repo_integrator_crud_preserves_active_batch_fields(self):
        store = get_worktree_store(self.data)
        row = store.upsert_repo_integrator('/repo', SID_CODEX, title='集成与发布')
        self.assertEqual((row['status'], row['host']), ('idle', 'codex'))
        self.assertIsNone(store.update_repo_integrator('/repo', expected_status='blocked', status='deploying'))
        store.update_repo_integrator('/repo', expected_status='idle', status='deploying',
                                     active_batch_id='batch-1', active_run_session_id='run-1')
        renamed = store.upsert_repo_integrator('/repo', SID_CODEX, title='仓库集成与发布')
        self.assertEqual(renamed['created_at'], row['created_at'])
        self.assertEqual((renamed['status'], renamed['active_batch_id']), ('deploying', 'batch-1'))
        self.assertEqual(store.get_repo_integrator_by_session(SID_CODEX), renamed)
        self.assertEqual(store.list_repo_integrators(status='deploying'), [renamed])
        with self.assertRaises(sqlite3.IntegrityError):
            store.upsert_repo_integrator('/other', SID_CODEX, title='重复的会话')
        self.assertTrue(store.delete_repo_integrator('/repo'))
        self.assertIsNone(store.get_repo_integrator('/repo'))

    def _patch_board_env(self):
        patches = [
            patch.object(paths, 'DATA_DIR', self.data),
            patch.object(paths, 'CREATED_THREADS_FILE', self.data / 'created-threads.json'),
            patch.object(paths, 'READ_MARKERS_FILE', self.data / 'read-markers.json'),
            patch.object(paths, 'ARCHIVED_FILE', self.data / 'archived-sessions.json'),
            patch.object(paths, 'FOLLOWUP_REQUESTS_FILE', self.data / 'followup-requests.json'),
            patch.object(paths, 'CLAUDE_USAGE_PATH', self.data / 'claude-plan-usage.json'),
            patch.object(paths, 'ANTIGRAVITY_USAGE_PATH', self.data / 'antigravity-plan-usage.json'),
            patch.object(paths, 'GLOBAL_STATE', self.data / 'codex-global-state.json'),
            patch.object(paths, 'SESSIONS_DIR', self.data / 'rollouts'),
            patch.object(session_hosts, 'DATA_DIR', self.data),
            patch.object(session_hosts, 'DB', self.data / 'session-hosts.sqlite3'),
            patch.object(session_hosts, 'observed_sessions', return_value=[]),
            patch.object(confirmation_gate, 'DATA_DIR', self.data),
            patch.object(confirmation_gate, 'SETTINGS_FILE', self.data / 'confirmation-settings.json'),
            patch.object(confirmation_gate, 'PENDING_FILE', self.data / 'confirmation-pending.json'),
            patch.object(confirmation_gate, 'LOCK_FILE', self.data / '.confirmation.lock'),
            patch.object(feishu_bridge, 'DATA_DIR', self.data),
            patch.object(feishu_bridge, 'STATE_PATH', self.data / 'feishu-state.json'),
            patch.object(core_board, 'observation_boundary', return_value=1700001234.5),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def test_auto_migration_of_all_14_legacy_files_with_backups_and_idempotency(self):
        _, raw_bytes = _populate_all_legacy_files(self.data)
        standalone = _populate_standalone_files(self.data)

        report = storage.migrate_legacy_files(self.data)
        self.assertTrue(report['ok'])
        self.assertTrue(report['changed'])
        self.assertEqual(set(report['migrated'].keys()), set(storage.LEGACY_FILENAMES))
        self.assertEqual(report['corrupt_skipped'], {})
        self.assertEqual(report['unsafe_skipped'], {})

        # DB exists with 0600 permissions, WAL mode, busy_timeout=5000 and the current schema.
        db_file = self.data / storage.DB_FILENAME
        self.assertTrue(db_file.is_file())
        self.assertEqual(stat.S_IMODE(db_file.stat().st_mode), 0o600)
        with storage.open_db(self.data, readonly=True) as conn:
            self.assertEqual(storage.read_schema_version(conn), storage.SCHEMA_VERSION)
            tables = {row['name'] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertTrue({
                'session_worktrees', 'worktree_wait_queue', 'worktree_repo_prefs',
                'worktree_integration_jobs', 'worktree_repo_leases', 'worktree_repo_integrators',
                'turn_triggers',
            } <= tables)
            self.assertEqual(conn.execute('PRAGMA journal_mode').fetchone()[0].lower(), 'wal')
            self.assertEqual(conn.execute('PRAGMA busy_timeout').fetchone()[0], 5000)
            migs = conn.execute('SELECT version, name FROM schema_migrations').fetchall()
            self.assertEqual([(r['version'], r['name']) for r in migs], [(v, name) for v, name, _ in MIGRATIONS])

        # All 14 legacy JSON files were archived out of data_dir and backed up verbatim with 0600 mode.
        backup_dir = Path(report['backup_dir'])
        self.assertTrue(backup_dir.is_dir())
        for name, expected_bytes in raw_bytes.items():
            self.assertFalse((self.data / name).exists(), f'{name} should be archived after migration')
            bfile = backup_dir / name
            self.assertTrue(bfile.is_file(), f'{name} missing from backup dir')
            self.assertEqual(bfile.read_bytes(), expected_bytes)
            self.assertEqual(stat.S_IMODE(bfile.stat().st_mode), 0o600)

        # Retained standalone files are untouched.
        for name, body in standalone.items():
            self.assertEqual((self.data / name).read_bytes(), body)
        self.assertTrue((self.data / 'relay' / 'devices.json').is_file())
        self.assertTrue((self.data / 'session-hosts.sqlite3').is_file())

        # Verify every consolidated store reads back accurately through real domain APIs.
        self._patch_board_env()
        board = core_board.Board(('127.0.0.1', 0), web_handler.Handler)
        self.addCleanup(board.server_close)
        self.assertEqual(set(board.sessions.keys()), {SID_CODEX, SID_CLAUDE, SID_AGY})
        self.assertEqual(board.sessions[SID_CODEX]['model'], 'gpt-5-codex')
        self.assertNotIn('model', board.sessions[SID_CLAUDE], 'synthetic placeholder must be stripped')
        self.assertTrue(board.sessions[SID_CLAUDE]['status_pending'])
        self.assertEqual(board.sessions[SID_AGY]['sub_origin'], 'ide')
        self.assertEqual(board.read_markers, {SID_CODEX: 1050.0, SID_AGY: 3020.0})
        self.assertEqual(board.archived_sessions, {SID_AGY: 3100.5})
        self.assertEqual(board.followup_requests, {f'{SID_CODEX}:req-alpha-01': 1045.0, f'{SID_CLAUDE}:req-beta-02': 2050.0})
        self.assertEqual(storage.get_kv(self.data, 'observation_boundary'), {'boot_id': 1700000000, 'observed_since': 1700001234.5})
        self.assertEqual(antigravity_state.get_antigravity_transport_mode(self.data), 'cli')
        self.assertEqual(
            claude_followups.Preferences(self.data / 'claude-prefs.json').get(SID_CLAUDE),
            {'standby_minutes': 15, 'away': True, 'remote_allow': True},
        )
        self.assertEqual(
            antigravity_followups.Preferences(self.data / 'antigravity-prefs.json').get(SID_AGY),
            {'standby_minutes': 15, 'away': True, 'remote_allow': False},
        )
        self.assertEqual(storage.get_usage_snapshot(self.data, 'claude')['sampledAt'], 5000.0)
        self.assertEqual(storage.get_usage_snapshot(self.data, 'claude')['extraModels'][0]['model'], 'Sonnet')
        self.assertEqual(storage.get_usage_snapshot(self.data, 'antigravity')['planTier'], 'Pro')
        self.assertTrue(confirmation_gate.read_enabled(SID_CODEX))
        self.assertTrue(confirmation_gate.read_enabled(SID_CLAUDE))
        self.assertFalse(confirmation_gate.read_enabled(SID_AGY))
        self.assertEqual(confirmation_gate.pending_board_request(SID_CLAUDE)['phase'], 'awaiting')
        with patch.object(feishu_bridge.Notifier, 'seed_existing') as seed:
            notifier = feishu_bridge.Notifier({'profile': 'p', 'chat_id': 'oc_1'})
            seed.assert_not_called()
        self.assertEqual(notifier.state['cards'][SID_CODEX]['message_id'], 'om_123')
        self.assertEqual(notifier.state['awaiting_sent'], ['boot.ticket1'])

        # Strict idempotency: running migrate again does nothing and creates no second backup dir.
        second = storage.migrate_legacy_files(self.data)
        self.assertTrue(second['ok'])
        self.assertFalse(second['changed'])
        self.assertIsNone(second['backup_dir'])
        self.assertEqual(len(list((self.data / storage.BACKUP_DIRNAME).iterdir())), 1)

        # Crash recovery: if a leftover original with identical bytes re-appears (crash before unlink),
        # re-migration cleans it up without overwriting newer SQLite edits!
        board.mark_read(SID_CODEX)
        storage.save_read_marker(self.data, SID_CODEX, 9999.0)
        (self.data / 'read-markers.json').write_bytes(raw_bytes['read-markers.json'])
        recovery = storage.migrate_legacy_files(self.data)
        self.assertIn('read-markers.json', recovery['already_imported'])
        self.assertFalse((self.data / 'read-markers.json').exists())
        self.assertEqual(storage.load_read_markers(self.data)[SID_CODEX], 9999.0)

    def test_live_mutations_rollback_and_remigrate_roundtrip(self):
        _populate_all_legacy_files(self.data)
        self._patch_board_env()

        # Boot triggers transparent automatic migration on first open.
        board = core_board.Board(('127.0.0.1', 0), web_handler.Handler)
        self.addCleanup(board.server_close)
        self.assertTrue((self.data / storage.DB_FILENAME).is_file())
        self.assertFalse((self.data / 'read-markers.json').exists())

        # Mutate state across every consolidated domain.
        board.sessions[SID_NEW] = {
            'session_id': SID_NEW,
            'provider': 'codex',
            'native_session_id': SID_NEW,
            'title': '新建 SQLite 会话',
            'cwd': '/work/new-proj',
            'project_name': 'new-proj',
            'status': 'completed',
            'created_by_board': True,
            'created_at': 6000.0,
            'updated_at': 6010.0,
            'last_activity_at': 6010.0,
        }
        board.save_created_threads()
        board.mark_read(SID_NEW)
        board.set_archived(SID_CODEX, True)
        board.set_archived(SID_AGY, False)
        board.record_followup_request(SID_NEW, 'req-after-migrate')
        antigravity_state.set_antigravity_transport_mode('app', self.data)
        claude_followups.Preferences(self.data / 'claude-prefs.json').update(
            SID_CLAUDE, {'standby_minutes': 30, 'away': False}
        )
        antigravity_followups.Preferences(self.data / 'antigravity-prefs.json').update(
            SID_AGY, {'away': False}
        )
        storage.save_usage_snapshot(self.data, 'claude', {
            'windows': [{'windowDurationMins': 300, 'remainingPercent': 55.0}],
            'sampledAt': 7000.0,
        })
        storage.save_usage_snapshot(self.data, 'antigravity', {
            'windows': [{'windowDurationMins': 300, 'remainingPercent': 66.0}],
            'sampledAt': 7100.0,
            'planTier': 'Ultra',
        })
        confirmation_gate.approve_board_request(SID_CLAUDE)
        confirmation_gate.set_enabled(SID_NEW, True)
        storage.set_kv(self.data, 'observation_boundary', {'boot_id': 1700009999, 'observed_since': 1700010000.0})
        notifier = feishu_bridge.Notifier({'profile': 'p', 'chat_id': 'oc_1'})
        notifier.state['last_final_keys'][SID_NEW] = 'cafebabe'
        notifier.save()

        # Confirm NO scattered JSON files were recreated during runtime mutations.
        for name in storage.LEGACY_FILENAMES:
            self.assertFalse((self.data / name).exists(), f'runtime write must not recreate {name}')

        # Execute rollback!
        rb = storage.rollback_to_json(self.data)
        self.assertTrue(rb['ok'])
        self.assertFalse((self.data / storage.DB_FILENAME).exists())
        self.assertFalse((self.data / (storage.DB_FILENAME + '-wal')).exists())
        self.assertFalse((self.data / (storage.DB_FILENAME + '-shm')).exists())
        archived_db = Path(rb['archived_db'])
        self.assertTrue(archived_db.is_file())
        self.assertIn('.rolled-back.', archived_db.name)
        self.assertEqual(stat.S_IMODE(archived_db.stat().st_mode), 0o600)

        # Verify all 14 JSON files exist with 0600 permissions and carry the LATEST mutated state.
        for name in storage.LEGACY_FILENAMES:
            restored_file = self.data / name
            self.assertTrue(restored_file.is_file(), f'rollback must restore {name}')
            self.assertEqual(stat.S_IMODE(restored_file.stat().st_mode), 0o600)

        obs_json = json.loads((self.data / 'observed-sessions.json').read_text(encoding='utf-8'))
        self.assertEqual(obs_json['version'], 1)
        self.assertIn(SID_NEW, obs_json['sessions'])
        self.assertEqual(obs_json['sessions'][SID_NEW]['title'], '新建 SQLite 会话')
        self.assertIn(SID_NEW, json.loads((self.data / 'created-threads.json').read_text(encoding='utf-8')))
        self.assertEqual(json.loads((self.data / 'read-markers.json').read_text(encoding='utf-8'))[SID_NEW], 6010.0)
        arch_json = json.loads((self.data / 'archived-sessions.json').read_text(encoding='utf-8'))
        self.assertIn(SID_CODEX, arch_json)
        self.assertNotIn(SID_AGY, arch_json)
        self.assertIn(f'{SID_NEW}:req-after-migrate', json.loads((self.data / 'followup-requests.json').read_text(encoding='utf-8')))
        self.assertEqual(json.loads((self.data / 'observation-boundary.json').read_text(encoding='utf-8'))['boot_id'], 1700009999)
        self.assertEqual(json.loads((self.data / 'antigravity-transport.json').read_text(encoding='utf-8'))['mode'], 'app')
        self.assertEqual(json.loads((self.data / 'claude-prefs.json').read_text(encoding='utf-8'))[SID_CLAUDE]['standby_minutes'], 30)
        self.assertEqual(json.loads((self.data / 'antigravity-prefs.json').read_text(encoding='utf-8'))[SID_AGY]['standby_minutes'], 0)
        self.assertEqual(json.loads((self.data / 'claude-plan-usage.json').read_text(encoding='utf-8'))['sampledAt'], 7000.0)
        self.assertEqual(json.loads((self.data / 'antigravity-plan-usage.json').read_text(encoding='utf-8'))['planTier'], 'Ultra')
        self.assertTrue(json.loads((self.data / 'confirmation-settings.json').read_text(encoding='utf-8'))[SID_NEW])
        self.assertEqual(json.loads((self.data / 'confirmation-pending.json').read_text(encoding='utf-8'))[SID_CLAUDE]['phase'], 'approved')
        self.assertEqual(json.loads((self.data / 'feishu-state.json').read_text(encoding='utf-8'))['last_final_keys'][SID_NEW], 'cafebabe')

        # Re-migrating the rolled-back JSON files restores the exact latest state into a fresh DB.
        remig = storage.migrate_legacy_files(self.data)
        self.assertTrue(remig['ok'])
        self.assertEqual(storage.load_read_markers(self.data)[SID_NEW], 6010.0)
        self.assertEqual(antigravity_state.get_antigravity_transport_mode(self.data), 'app')
        self.assertEqual(confirmation_gate.pending_board_request(SID_CLAUDE)['phase'], 'approved')

    def test_corrupt_json_files_are_backed_up_and_skipped_without_blocking_startup(self):
        # Mix valid JSON files with multiple corruption modes.
        (self.data / 'read-markers.json').write_text(json.dumps({SID_CODEX: 555.0}), encoding='utf-8')
        (self.data / 'archived-sessions.json').write_text('{truncated json', encoding='utf-8')
        (self.data / 'observed-sessions.json').write_text(json.dumps({'version': 999, 'sessions': {}}), encoding='utf-8')
        (self.data / 'feishu-state.json').write_bytes(b'\xff\xfe\x00not-utf8')
        (self.data / 'claude-prefs.json').write_text('[1, 2, 3]', encoding='utf-8')
        (self.data / 'antigravity-transport.json').write_text(json.dumps({'mode': 'invalid-mode'}), encoding='utf-8')

        report = storage.migrate_legacy_files(self.data)
        self.assertTrue(report['ok'])
        self.assertIn('read-markers.json', report['migrated'])
        for bad in (
            'archived-sessions.json',
            'observed-sessions.json',
            'feishu-state.json',
            'claude-prefs.json',
            'antigravity-transport.json',
        ):
            self.assertIn(bad, report['corrupt_skipped'])
            self.assertFalse((self.data / bad).exists())
            self.assertTrue((Path(report['backup_dir']) / bad).is_file())

        # Valid file data was still committed cleanly.
        self.assertEqual(storage.load_read_markers(self.data), {SID_CODEX: 555.0})
        # Raw corrupt bytes were preserved verbatim in backup.
        self.assertEqual((Path(report['backup_dir']) / 'feishu-state.json').read_bytes(), b'\xff\xfe\x00not-utf8')

        # Board boots cleanly without errors after corrupt files were quarantined.
        self._patch_board_env()
        board = core_board.Board(('127.0.0.1', 0), web_handler.Handler)
        self.addCleanup(board.server_close)
        self.assertEqual(board.read_markers, {SID_CODEX: 555.0})

    def test_unknown_higher_schema_version_is_refused_and_never_overwritten(self):
        # Case 1: higher version in schema_migrations table.
        with storage.open_db(self.data, readonly=False) as conn:
            conn.execute("INSERT INTO schema_migrations(version, name, applied_at) VALUES(99, 'future_v99', 1.0)")
            conn.execute("INSERT INTO runtime_kv(key, value_json, updated_at) VALUES('future_key', '\"keep\"', 1.0)")

        with self.assertRaises(UnsupportedSchemaVersionError) as ctx:
            storage.connect(self.data, readonly=False)
        self.assertEqual(ctx.exception.db_version, 99)
        self.assertEqual(ctx.exception.supported_version, storage.SCHEMA_VERSION)

        with self.assertRaises(UnsupportedSchemaVersionError):
            storage.connect(self.data, readonly=True)
        with self.assertRaises(UnsupportedSchemaVersionError):
            storage.migrate_legacy_files(self.data)
        with self.assertRaises(UnsupportedSchemaVersionError):
            storage.rollback_to_json(self.data)

        status = storage.storage_status(self.data)
        self.assertFalse(status['ok'])
        self.assertEqual(status['schema_version'], 99)
        self.assertIn('error', status)

        # Verify the future row was completely untouched.
        with closing(sqlite3.connect(str(self.data / storage.DB_FILENAME))) as raw:
            val = raw.execute("SELECT value_json FROM runtime_kv WHERE key='future_key'").fetchone()[0]
            self.assertEqual(val, '"keep"')

        # Case 2: higher version in PRAGMA user_version alone.
        data2 = self.root / 'future-pragma'
        data2.mkdir(mode=0o700)
        with closing(sqlite3.connect(str(data2 / storage.DB_FILENAME))) as raw:
            raw.execute('PRAGMA user_version = 42')
            raw.commit()
        with self.assertRaises(UnsupportedSchemaVersionError) as ctx2:
            storage.open_db(data2, readonly=False).__enter__()
        self.assertEqual(ctx2.exception.db_version, 42)

    def test_symlink_safety_guards_refuse_symlinks(self):
        outside = self.root / 'outside-secret.txt'
        outside.write_text('top-secret-content', encoding='utf-8')

        # 1. Symlinked database file is refused.
        sym_dir = self.root / 'sym-db'
        sym_dir.mkdir(mode=0o700)
        os.symlink(str(outside), str(sym_dir / storage.DB_FILENAME))
        with self.assertRaises(UnsafeStoragePathError):
            storage.connect(sym_dir, readonly=False)

        # 2. Symlinked data directory is refused.
        real_dir = self.root / 'real-dir'
        real_dir.mkdir(mode=0o700)
        link_dir = self.root / 'link-dir'
        os.symlink(str(real_dir), str(link_dir))
        with self.assertRaises(UnsafeStoragePathError):
            storage.connect(link_dir, readonly=False)

        # 3. Symlinked legacy JSON file is skipped without reading or deleting target.
        leg_dir = self.root / 'sym-legacy'
        leg_dir.mkdir(mode=0o700)
        os.symlink(str(outside), str(leg_dir / 'read-markers.json'))
        res = storage.migrate_legacy_files(leg_dir)
        self.assertIn('read-markers.json', res['unsafe_skipped'])
        self.assertTrue(outside.is_file())
        self.assertEqual(outside.read_text(encoding='utf-8'), 'top-secret-content')
        self.assertTrue((leg_dir / 'read-markers.json').is_symlink())

    def test_external_statusline_cache_sync_ingests_newer_without_deleting_json(self):
        # Start with an older migrated snapshot in SQLite.
        storage.save_usage_snapshot(self.data, 'claude', {
            'windows': [{'windowDurationMins': 300, 'remainingPercent': 90.0}],
            'sampledAt': 1000.0,
        })
        usage_json = self.data / 'claude-plan-usage.json'

        # External statusline writes a newer JSON cache.
        claude_statusline.record(
            {'rate_limits': {'five_hour': {'used_percentage': 40, 'resets_at': 1795070000}}},
            usage_json,
            now=2000.0,
        )
        synced = storage.sync_usage_from_json(self.data, 'claude', usage_json)
        self.assertEqual(synced['sampledAt'], 2000.0)
        self.assertEqual(synced['windows'][0]['remainingPercent'], 60)
        self.assertTrue(usage_json.is_file(), 'statusline JSON cache must not be deleted on live sync')
        self.assertEqual(storage.get_usage_snapshot(self.data, 'claude')['sampledAt'], 2000.0)

        # Older JSON file never overwrites newer SQLite snapshot.
        usage_json.write_text(json.dumps({
            'windows': [{'windowDurationMins': 300, 'remainingPercent': 99.0}],
            'sampledAt': 1500.0,
        }), encoding='utf-8')
        synced2 = storage.sync_usage_from_json(self.data, 'claude', usage_json)
        self.assertEqual(synced2['sampledAt'], 2000.0)
        self.assertEqual(storage.get_usage_snapshot(self.data, 'claude')['sampledAt'], 2000.0)

    def test_prune_ephemeral_files_protects_active_sessions_and_respects_age_and_budget(self):
        now = 1_800_000_000.0
        old_ts = now - 45 * 86400  # 45 days old (> 30d)
        mid_ts = now - 10 * 86400  # 10 days old (< 30d)
        recent_ts = now - 3600     # 1 hour old

        # Register SID_CLAUDE as running (active), SID_CODEX as old completed (inactive), SID_AGY as recent completed (active).
        storage.upsert_observed_sessions(self.data, [
            {'session_id': SID_CLAUDE, 'provider': 'claude', 'status': 'running', 'updated_at': old_ts, 'last_activity_at': old_ts},
            {'session_id': SID_CODEX, 'provider': 'codex', 'status': 'completed', 'updated_at': old_ts, 'last_activity_at': old_ts},
            {'session_id': SID_AGY, 'provider': 'antigravity', 'status': 'completed', 'updated_at': recent_ts, 'last_activity_at': recent_ts},
        ])

        def touch(rel, size, mtime):
            p = self.data / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b'x' * size)
            os.utime(p, (mtime, mtime))
            return p

        active_running_upload = touch(f'uploads/{SID_CLAUDE}/keep-running.png', 2000, old_ts)
        active_recent_upload = touch(f'uploads/{SID_AGY}/keep-recent.png', 2000, recent_ts)
        old_inactive_upload = touch(f'uploads/{SID_CODEX}/expire-me.png', 3000, old_ts)
        mid_inactive_upload = touch(f'uploads/{SID_CODEX}/mid-size.png', 4000, mid_ts)
        old_draft = touch('uploads/.drafts/d1/old-draft.png', 1500, now - 48 * 3600)
        fresh_draft = touch('uploads/.drafts/d2/fresh-draft.png', 1500, now - 600)
        active_handoff = touch(f'handoffs/{SID_CLAUDE}.md', 1000, old_ts)
        old_handoff = touch(f'handoffs/{SID_CODEX}.md', 1200, old_ts)
        old_inline = touch('inline-images/old.png', 1800, old_ts)
        fresh_inline = touch('inline-images/fresh.png', 1800, recent_ts)
        # 6 install reports: keep newest 5, prune oldest 1 when expired.
        report_files = []
        for idx in range(6):
            r = touch(f'install-reports/2026010{idx}/report.json', 500, old_ts + idx * 100)
            report_files.append(r)

        # Dry run reports what would be removed without touching disk.
        dry = storage.prune_ephemeral_files(self.data, max_age_days=30, max_total_bytes=100_000, dry_run=True, now=now)
        self.assertTrue(dry['dry_run'])
        self.assertEqual(dry['removed_files'], 5)  # old_inactive_upload, old_draft, old_handoff, old_inline, oldest report
        self.assertGreaterEqual(dry['skipped_active_files'], 2)
        self.assertTrue(old_inactive_upload.is_file())

        # Actual age-based run.
        res = storage.prune_ephemeral_files(self.data, max_age_days=30, max_total_bytes=100_000, now=now)
        self.assertEqual(res['removed_files'], 5)
        self.assertFalse(old_inactive_upload.exists())
        self.assertFalse(old_draft.exists())
        self.assertFalse(old_handoff.exists())
        self.assertFalse(old_inline.exists())
        self.assertFalse(report_files[0].exists())
        # Protected active files and non-expired files remain.
        self.assertTrue(active_running_upload.is_file())
        self.assertTrue(active_recent_upload.is_file())
        self.assertTrue(active_handoff.is_file())
        self.assertTrue(mid_inactive_upload.is_file())
        self.assertTrue(fresh_draft.is_file())
        self.assertTrue(fresh_inline.is_file())
        for rf in report_files[1:]:
            self.assertTrue(rf.is_file())

        # Tight byte ceiling evicts oldest non-protected files (mid_inactive_upload) while keeping active files!
        res2 = storage.prune_ephemeral_files(self.data, max_age_days=30, max_total_bytes=7500, now=now)
        self.assertFalse(mid_inactive_upload.exists())
        self.assertTrue(active_running_upload.is_file())
        self.assertTrue(active_recent_upload.is_file())
        self.assertTrue(active_handoff.is_file())
        self.assertGreater(res2['removed_bytes'], 0)

    def test_storage_admin_cli_status_migrate_prune_and_rollback(self):
        _populate_all_legacy_files(self.data)

        def run_cli(*argv):
            out, err = io.StringIO(), io.StringIO()
            with patch('sys.stdout', out), patch('sys.stderr', err):
                code = storage_admin.main(['--data-dir', str(self.data), *argv])
            return code, out.getvalue(), err.getvalue()

        # 1. status before migration
        code, out, _ = run_cli('status')
        self.assertEqual(code, 0)
        st_before = json.loads(out)
        self.assertFalse(st_before['db_exists'])
        self.assertEqual(len(st_before['pending_legacy_files']), 14)

        # 2. migrate
        code, out, _ = run_cli('migrate')
        self.assertEqual(code, 0)
        mig = json.loads(out)
        self.assertTrue(mig['ok'])
        self.assertEqual(len(mig['migrated']), 14)

        # 3. status after migration
        code, out, _ = run_cli('status')
        self.assertEqual(code, 0)
        st_after = json.loads(out)
        self.assertTrue(st_after['db_exists'])
        self.assertEqual(st_after['schema_version'], storage.SCHEMA_VERSION)
        self.assertEqual(st_after['tables']['worktree_integration_jobs'], 0)
        self.assertEqual(st_after['tables']['observed_sessions'], 3)
        self.assertEqual(st_after['tables']['read_markers'], 2)
        self.assertEqual(st_after['tables']['confirmation_settings'], 2)
        self.assertEqual(len(st_after['backup_dirs']), 1)
        self.assertEqual(st_after['pending_legacy_files'], [])
        self.assertGreater(st_after['db_size_bytes'], 0)

        # 4. prune --dry-run
        code, out, _ = run_cli('prune', '--dry-run', '--max-age-days', '30')
        self.assertEqual(code, 0)
        self.assertTrue(json.loads(out)['dry_run'])

        # 5. rollback via subprocess invocation to verify standalone script entrypoint
        proc = subprocess.run(
            [sys.executable, str(ROOT / 'scripts' / 'storage_admin.py'), '--data-dir', str(self.data), 'rollback'],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        rb = json.loads(proc.stdout)
        self.assertTrue(rb['ok'])
        self.assertEqual(rb['total_files'], 14)
        self.assertFalse((self.data / storage.DB_FILENAME).exists())

        # 6. second rollback on missing DB exits non-zero cleanly
        code, _, err = run_cli('rollback')
        self.assertEqual(code, 1)
        self.assertFalse(json.loads(err)['ok'])

    def test_custom_paths_and_partial_test_patches_remain_compatible(self):
        # Custom filename for observed_sessions stays plain JSON without creating board-state.sqlite3.
        custom_obs = self.data / 'custom-observed.json'
        observed_sessions.upsert(custom_obs, [{'session_id': SID_CODEX, 'status': 'completed', 'updated_at': 10}])
        self.assertTrue(custom_obs.is_file())
        self.assertFalse((self.data / storage.DB_FILENAME).exists())
        self.assertIn(SID_CODEX, observed_sessions.read(custom_obs))

        # Custom filename for Preferences stays plain JSON.
        custom_prefs = self.data / 'custom-prefs.json'
        prefs = claude_followups.Preferences(custom_prefs)
        prefs.update(SID_CLAUDE, {'standby_minutes': 5, 'away': True})
        self.assertTrue(custom_prefs.is_file())
        self.assertEqual(prefs.get(SID_CLAUDE)['standby_minutes'], 5)

        # Partial patch of ONLY feishu_bridge.STATE_PATH isolates DB into the patched parent dir.
        iso_dir = self.root / 'feishu-isolated'
        iso_dir.mkdir(mode=0o700)
        (iso_dir / 'state.json').write_text(json.dumps({
            'version': 2,
            'started_at': 123.0,
            'last_final_keys': {SID_CODEX: 'abc'},
            'active_sessions': [],
        }), encoding='utf-8')
        with patch.object(feishu_bridge, 'STATE_PATH', iso_dir / 'state.json'), \
                patch.object(feishu_bridge.Notifier, 'seed_existing') as seed:
            n = feishu_bridge.Notifier({'profile': 'p', 'chat_id': 'oc_1'})
            seed.assert_not_called()
        self.assertEqual(n.state['last_final_keys'][SID_CODEX], 'abc')
        self.assertTrue((iso_dir / storage.DB_FILENAME).is_file())
        self.assertFalse((iso_dir / 'state.json').exists())

    def test_statusline_cache_not_spammed_by_routine_writes_and_http_serves_migrated_usage(self):
        # 1. Populate both usage JSONs and migrate them into SQLite.
        (self.data / 'claude-plan-usage.json').write_text(json.dumps({
            'windows': [{'windowDurationMins': 300, 'remainingPercent': 77.0, 'resetsAt': time.time() + 3600}],
            'sampledAt': time.time(),
            'extraModels': [{'model': 'Opus', 'remainingPercent': 80.0}],
        }), encoding='utf-8')
        (self.data / 'antigravity-plan-usage.json').write_text(json.dumps({
            'windows': [{'windowDurationMins': 300, 'remainingPercent': 84.0, 'resetsAt': time.time() + 3600}],
            'sampledAt': time.time(),
            'planTier': 'Pro',
        }), encoding='utf-8')
        storage.migrate_legacy_files(self.data)
        self.assertFalse((self.data / 'claude-plan-usage.json').exists())
        self.assertFalse((self.data / 'antigravity-plan-usage.json').exists())
        backups_before = list((self.data / storage.BACKUP_DIRNAME).iterdir())
        self.assertEqual(len(backups_before), 1)

        # 2. HTTP endpoints still serve the migrated snapshots directly from SQLite!
        self._patch_board_env()
        board = core_board.Board(('127.0.0.1', 0), web_handler.Handler)
        self.addCleanup(board.server_close)
        handler = web_handler.Handler.__new__(web_handler.Handler)
        handler.server = board
        handler.headers = {'Host': paths.HOST}
        captured = []
        handler.send_json = lambda code, body: captured.append((code, body))

        from tatai.web import routes as web_routes
        handler.path = '/api/claude-usage-limits'
        with patch.object(claude_statusline, 'trigger_background_sample', return_value=False):
            web_routes.get_claude_usage_limits(handler, '/api/claude-usage-limits', None)
        self.assertEqual(captured[-1][0], 200)
        self.assertEqual(captured[-1][1]['windows'][0]['remainingPercent'], 77.0)
        self.assertEqual(captured[-1][1]['extraModels'][0]['model'], 'Opus')

        handler.path = '/api/antigravity-usage-limits'
        with patch.object(antigravity_statusline, 'trigger_background_sample', return_value=False):
            web_routes.get_antigravity_usage_limits(handler, '/api/antigravity-usage-limits', None)
        self.assertEqual(captured[-1][0], 200)
        self.assertEqual(captured[-1][1]['planTier'], 'Pro')
        self.assertEqual(captured[-1][1]['windows'][0]['remainingPercent'], 84.0)

        # 3. External statusline later writes a fresh cache; routine board writes must NOT spam backups or delete it.
        fresh_ts = time.time() + 10
        claude_statusline.record(
            {'rate_limits': {'five_hour': {'used_percentage': 12, 'resets_at': fresh_ts + 3600}}},
            self.data / 'claude-plan-usage.json',
            now=fresh_ts,
        )
        storage.save_read_marker(self.data, SID_CODEX, 1234.0)
        self.assertTrue((self.data / 'claude-plan-usage.json').is_file())
        self.assertEqual(len(list((self.data / storage.BACKUP_DIRNAME).iterdir())), 1)

        handler.path = '/api/claude-usage-limits'
        with patch.object(claude_statusline, 'trigger_background_sample', return_value=False):
            web_routes.get_claude_usage_limits(handler, '/api/claude-usage-limits', None)
        self.assertEqual(captured[-1][1]['windows'][0]['remainingPercent'], 88)
        self.assertEqual(storage.get_usage_snapshot(self.data, 'claude')['windows'][0]['remainingPercent'], 88)

    def test_observation_boundary_persists_in_sqlite_and_resets_across_reboots(self):
        with patch.object(paths, 'DATA_DIR', self.data):
            with patch.object(core_board.subprocess, 'check_output', return_value='{ sec = 1000, usec = 0 }'):
                first = core_board.observation_boundary(1500.0)
                self.assertEqual(first, 1500.0)
                self.assertFalse((self.data / 'observation-boundary.json').exists())
                again = core_board.observation_boundary(1600.0)
                self.assertEqual(again, 1500.0)
            with patch.object(core_board.subprocess, 'check_output', return_value='{ sec = 2000, usec = 0 }'):
                after_reboot = core_board.observation_boundary(2100.0)
                self.assertEqual(after_reboot, 2100.0)

    def test_followup_requests_prune_and_concurrent_migration_is_safe(self):
        # Verify pruning keeps the latest entries when exceeding max_entries.
        for i in range(11):
            storage.record_followup_request(
                self.data, SID_CODEX, f'req-{i:04d}', accepted_at=100.0 + i, max_entries=10, keep_entries=5
            )
        remaining = storage.load_followup_requests(self.data)
        self.assertEqual(len(remaining), 5)
        self.assertIn(f'{SID_CODEX}:req-0010', remaining)
        self.assertNotIn(f'{SID_CODEX}:req-0000', remaining)

        # Concurrent multi-threaded migration on a fresh legacy directory succeeds cleanly.
        conc_dir = self.root / 'concurrent-mig'
        _populate_all_legacy_files(conc_dir)
        errors = []
        reports = []

        def worker():
            try:
                reports.append(storage.migrate_legacy_files(conc_dir))
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
        self.assertEqual(errors, [])
        self.assertEqual(len(reports), 6)
        self.assertEqual(sum(1 for r in reports if r['changed']), 1)
        self.assertEqual(len(list((conc_dir / storage.BACKUP_DIRNAME).iterdir())), 1)
        self.assertEqual(len(storage.read_observed_sessions(conc_dir)), 3)


if __name__ == '__main__':
    unittest.main()
