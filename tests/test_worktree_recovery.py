from contextlib import closing
import json
from pathlib import Path
import sqlite3
from unittest.mock import patch

from tatai.core import worktree
from tatai.storage.db import db_path
from tests.test_worktree_core import GitWorktreeFixture


class WorktreeRecoveryTests(GitWorktreeFixture):
    def manifest_path(self, checkout):
        return Path(self.git(checkout, 'rev-parse', '--absolute-git-dir').stdout.strip()) / worktree.WORKTREE_MANIFEST_FILENAME

    def drop_identity(self, row, checkout, manifest=False):
        self.assertTrue(self.store.delete_worktree(row['session_id']))
        if manifest:
            self.manifest_path(checkout).unlink()

    def thread(self, sid, checkout, worker=False, source='created_threads'):
        with closing(sqlite3.connect(db_path(self.data))) as conn, conn:
            payload = json.dumps({'is_team_worker': worker, 'provider': 'claude', 'title': 'Recovered'})
            if source == 'created_threads':
                conn.execute('INSERT INTO created_threads (session_id,cwd,payload_json) VALUES (?,?,?)',
                             (sid, str(checkout), payload))
            else:
                conn.execute('INSERT INTO observed_sessions '
                             '(session_id,provider,native_session_id,cwd,status,metadata_json) VALUES (?,?,?,?,?,?)',
                             (sid, 'claude', sid, str(checkout), 'idle', payload))

    def teams(self, roots=(), workers=()):
        self.data.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.data / 'teams.sqlite3')) as conn, conn:
            conn.execute('CREATE TABLE team_sessions (root_session_id TEXT PRIMARY KEY)')
            conn.execute('CREATE TABLE team_workers (worker_session_id TEXT, root_session_id TEXT)')
            conn.executemany('INSERT INTO team_sessions VALUES (?)', [(sid,) for sid in roots])
            conn.executemany('INSERT INTO team_workers VALUES (?,?)',
                             [(sid, None) if isinstance(sid, str) else sid for sid in workers])

    def test_create_manifest_clean_and_removed_with_gitdir(self):
        row, checkout = self.create(title='Original', auto_merge_on_complete=False)
        manifest = self.manifest_path(checkout)
        self.assertTrue(manifest.is_file())
        self.assertEqual(manifest.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.git(checkout, 'status', '--porcelain').stdout, '')
        self.assertEqual(self.git(self.repo, 'status', '--porcelain').stdout, '')
        self.assertEqual(json.loads(manifest.read_text())['title'], 'Original')
        self.git(self.repo, 'worktree', 'remove', str(checkout))
        self.assertFalse(manifest.parent.exists())
        self.store.update_worktree(row['session_id'], status='cleaned')
        recreated = worktree.recreate_cleaned_worktree(row['session_id'], store=self.store)
        self.assertTrue(recreated['ok'], recreated)
        self.assertTrue(self.manifest_path(recreated['worktree_path']).is_file())
        self.assertEqual(self.git(recreated['worktree_path'], 'status', '--porcelain').stdout, '')

    def test_p0_restores_identity_policies_and_binding_unarmed(self):
        row, checkout = self.create(title='Original', host='claude', channel='cli',
                                    auto_merge_on_complete=False, auto_deploy_after_merge=True,
                                    meta={'bound_session_id': 'root-other', 'auto_merge_armed': True})
        self.drop_identity(row, checkout)
        recovered = worktree.recover_managed_worktree_path(self.store, checkout)
        self.assertIsNotNone(recovered)
        for key in worktree._MANIFEST_ROW_FIELDS:
            self.assertEqual(recovered[key], row[key], key)
        for key in worktree._MANIFEST_META_FIELDS:
            self.assertEqual(recovered['meta'].get(key), row['meta'].get(key), key)
        self.assertFalse(recovered['meta']['auto_merge_armed'])
        self.assertEqual(recovered['meta']['recovered_from'], 'manifest')

    def test_p1_job_beats_many_worker_hints_and_preserves_target(self):
        row, checkout = self.create(session_id='job-owner')
        self.git(self.repo, 'branch', 'release')
        self.store.create_integration_job('job-one', repo_root=self.repo, worktree_session_id='job-owner',
                                         bound_session_id='original-root', turn_key='one',
                                         branch_name=row['branch_name'], target_branch='release')
        for i in range(20):
            self.thread('worker-' + str(i), checkout, True)
            self.thread('worker-' + str(i), checkout, True, 'observed_sessions')
        self.drop_identity(row, checkout, True)
        recovered = worktree.recover_managed_worktree_path(self.store, checkout)
        self.assertEqual(recovered['session_id'], 'job-owner')
        self.assertEqual(recovered['meta']['bound_session_id'], 'original-root')
        self.assertEqual(recovered['meta']['default_target_branch'], 'release')
        self.assertFalse(recovered['meta']['auto_merge_armed'])

    def test_fallback_policies_base_commit_size_and_cache_invalidation(self):
        for source, merge, deploy in (('integration_job', True, False), ('session_hint', False, True)):
            with self.subTest(source=source):
                sid = 'fallback-' + source
                row, checkout = self.create(session_id=sid)
                base = self.git(checkout, 'rev-parse', 'HEAD').stdout.strip()
                (checkout / 'added.txt').write_text('history\n')
                head = self.commit(checkout, 'isolated change')
                self.store.set_settings({'auto_merge_on_complete': merge, 'auto_deploy_after_merge': deploy})
                if source == 'integration_job':
                    self.store.create_integration_job('job-fallback', repo_root=self.repo,
                                                     worktree_session_id=sid, bound_session_id=sid, turn_key='one',
                                                     branch_name=row['branch_name'], target_branch='deleted-target')
                else:
                    self.thread(sid, checkout, source='observed_sessions')
                self.drop_identity(row, checkout, True)
                with patch.object(worktree.project_groups, 'invalidate_git_root_cache') as invalidate:
                    recovered = worktree.recover_managed_worktree_path(self.store, checkout)
                self.assertEqual(recovered['meta']['auto_merge_on_complete'], merge)
                self.assertEqual(recovered['meta']['auto_deploy_after_merge'], deploy)
                self.assertFalse(recovered['meta']['auto_merge_armed'])
                self.assertEqual(recovered['meta']['default_target_branch'], 'main')
                self.assertEqual(recovered['base_commit'], base)
                self.assertNotEqual(recovered['base_commit'], head)
                self.assertEqual((recovered['file_count'], recovered['size_bytes']), (2, 13))
                invalidate.assert_called_once_with()

    def test_p2_worker_hint_maps_to_root_without_registering_worker(self):
        row, checkout = self.create(session_id='MixedRoot-ID')
        self.git(checkout, 'branch', '-m', 'temporary-case-rename')
        self.git(checkout, 'branch', '-m', row['branch_name'].upper())
        self.teams(workers=[('worker-session', 'MixedRoot-ID')])
        self.drop_identity(row, checkout, True)
        recovered = worktree.recover_managed_worktree_path(self.store, checkout,
                                                          hint_session_ids=('worker-session',))
        self.assertEqual(recovered['session_id'], 'MixedRoot-ID')
        self.assertIsNone(self.store.get_worktree('worker-session'))
        self.assertTrue(recovered['meta']['auto_merge_on_complete'])
        self.assertTrue(recovered['meta']['auto_deploy_after_merge'])
        self.assertFalse(recovered['meta']['auto_merge_armed'])

    def test_p2_explicit_root_hint_and_failed_estimate(self):
        row, checkout = self.create(session_id='explicit-root')
        self.drop_identity(row, checkout, True)
        with patch.object(worktree, '_estimate_checkout', side_effect=worktree.WorktreeError('estimate failed')):
            recovered = worktree.recover_managed_worktree_path(self.store, checkout,
                                                              hint_session_ids=('explicit-root',))
        self.assertEqual(recovered['session_id'], 'explicit-root')
        self.assertEqual((recovered['file_count'], recovered['size_bytes']), (0, 0))

    def test_p2_history_worker_excluded(self):
        row, checkout = self.create(session_id='history-root')
        self.thread('history-root', checkout, source='observed_sessions')
        self.teams()
        with closing(sqlite3.connect(self.data / 'teams.sqlite3')) as conn, conn:
            conn.execute('CREATE TABLE team_worker_history (worker_session_id TEXT)')
            conn.execute('INSERT INTO team_worker_history VALUES (?)', ('history-root',))
        self.drop_identity(row, checkout, True)
        self.assertIsNone(worktree.recover_managed_worktree_path(self.store, checkout,
                                                               hint_session_ids=('history-root',)))

    def test_existing_valid_manifest_not_rewritten(self):
        row, checkout = self.create()
        path = self.manifest_path(checkout)
        before = path.read_bytes(), path.stat().st_mtime_ns
        with patch.object(worktree, 'write_worktree_manifest') as write:
            recovered = worktree.recover_managed_worktree_path(self.store, checkout)
        self.assertEqual(recovered['session_id'], row['session_id'])
        write.assert_not_called()
        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)

    def test_scan_queries_known_paths_only_once(self):
        rows = [self.create(session_id='scan-' + str(i))[0] for i in range(3)]
        with patch.object(self.store, 'list_worktrees', wraps=self.store.list_worktrees) as read, \
                patch.object(worktree, 'recover_managed_worktree_path', side_effect=rows):
            self.assertEqual(worktree.recover_untracked_worktrees(self.store), [])
        read.assert_called_once_with()

    def test_recovery_read_connections_have_short_timeout(self):
        self.create()
        self.teams()
        with patch.object(sqlite3, 'connect', wraps=sqlite3.connect) as connect:
            self.store.find_session_hints_for_worktree(worktree_path='/missing')
            worktree._team_recovery_hints(self.store, None)
        self.assertEqual(connect.call_count, 3)
        for call in connect.call_args_list:
            self.assertEqual(call.kwargs['timeout'], 1.0)

    def test_p2_created_thread_unique_root(self):
        row, checkout = self.create(session_id='root-session')
        self.thread('root-session', checkout)
        self.thread('worker-session', checkout, True)
        self.drop_identity(row, checkout, True)
        recovered = worktree.recover_managed_worktree_path(self.store, checkout)
        self.assertEqual(recovered['session_id'], 'root-session')
        self.assertEqual(recovered['host'], 'claude')
        self.assertFalse(recovered['meta']['auto_merge_armed'])

    def test_p2_team_root_from_store_data_dir_not_global(self):
        row, checkout = self.create(session_id='team-root')
        self.teams(['team-root'], ['worker-session'])
        self.drop_identity(row, checkout, True)
        with patch('tatai.storage.db.paths.DATA_DIR', self.root / 'wrong-data'):
            recovered = worktree.recover_managed_worktree_path(self.store, checkout)
        self.assertEqual(recovered['session_id'], 'team-root')
        self.assertFalse((self.root / 'wrong-data').exists())

    def test_p2_worker_only_and_observed_only_rejected(self):
        row, checkout = self.create(session_id='root-session')
        self.thread('root-session', checkout, True)
        self.thread('root-session', checkout, False, 'observed_sessions')
        self.drop_identity(row, checkout, True)
        self.assertIsNone(worktree.recover_managed_worktree_path(self.store, checkout))

    def test_p2_team_worker_excluded_even_without_payload_flag(self):
        row, checkout = self.create(session_id='root-session')
        self.thread('root-session', checkout)
        self.teams(['root-session'], ['root-session'])
        self.drop_identity(row, checkout, True)
        self.assertIsNone(worktree.recover_managed_worktree_path(self.store, checkout))

    def test_p2_short_id_collision_rejected(self):
        row, checkout = self.create(session_id='abcdefghij-1')
        self.thread('abcdefghij-1', checkout)
        self.thread('abcdefghij-2', checkout)
        self.drop_identity(row, checkout, True)
        self.assertIsNone(worktree.recover_managed_worktree_path(self.store, checkout))

    def test_terminal_rows_never_revived(self):
        for status in ('cleaned', 'abandoned', 'broken'):
            with self.subTest(status=status):
                row, checkout = self.create(session_id='terminal-' + status)
                self.store.update_worktree(row['session_id'], status=status)
                self.assertIsNone(worktree.recover_managed_worktree_path(self.store, checkout))
                self.assertEqual(self.store.get_worktree(row['session_id'])['status'], status)

    def test_existing_backfilled_and_subdir_locates_root(self):
        row, checkout = self.create()
        self.manifest_path(checkout).unlink()
        subdir = checkout / 'nested'
        subdir.mkdir()
        recovered = worktree.recover_managed_worktree_path(self.store, subdir)
        self.assertEqual(recovered['session_id'], row['session_id'])
        self.assertTrue(self.manifest_path(checkout).is_file())
        self.drop_identity(row, checkout)
        self.assertEqual(worktree.recover_managed_worktree_path(self.store, subdir)['worktree_path'], str(checkout))

    def test_reconcile_recovers_without_changing_result_contract(self):
        row, checkout = self.create()
        self.drop_identity(row, checkout)
        result = worktree.reconcile_worktrees(self.store)
        self.assertEqual(result, {'orphaned': [], 'errors': {}})
        self.assertEqual(self.store.get_worktree(row['session_id'])['status'], 'active')
        self.assertEqual(worktree.recover_untracked_worktrees(self.store), [])

    def test_manifest_invalid_identity_and_symlink_rejected(self):
        row, checkout = self.create()
        path = self.manifest_path(checkout)
        manifest = json.loads(path.read_text())
        manifest['branch_name'] = 'wrong'
        path.write_text(json.dumps(manifest))
        self.assertIsNone(worktree.read_worktree_manifest(checkout))
        alias = self.root / 'alias'
        alias.symlink_to(checkout, target_is_directory=True)
        self.assertIsNone(worktree.recover_managed_worktree_path(self.store, alias))

    def test_hint_reads_missing_tables_are_readonly(self):
        other = self.root / 'other-data'
        other.mkdir()
        database = other / 'board-state.sqlite3'
        with closing(sqlite3.connect(database)) as conn, conn:
            conn.execute('CREATE TABLE sentinel (id TEXT)')
        before = database.read_bytes()
        store = type(self.store)(other)
        self.assertEqual(store.find_session_hints_for_worktree(worktree_path='/somewhere'), [])
        self.assertIsNone(store.find_latest_integration_job_by_branch('/repo', 'branch'))
        self.assertEqual(database.read_bytes(), before)
