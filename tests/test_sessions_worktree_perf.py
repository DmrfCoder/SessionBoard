"""Keep session grouping and Worktree projection off repeated filesystem and SQL reads."""
from contextlib import chdir
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import project_groups

from tatai.storage.stores import WorktreeStore
from tatai.web.handlers import worktree


class ProjectGroupsPerformanceTest(unittest.TestCase):
    def test_relative_paths_follow_the_current_directory(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        for name in ('first', 'second'):
            parent = base / name
            (parent / 'project').mkdir(parents=True)
            with chdir(parent):
                self.assertEqual(project_groups.project_root('project'), str(parent / 'project'))
                self.assertEqual(project_groups.project_root('invalid\x00path'), 'invalid\x00path')

    def test_apply_resolves_unique_paths_and_invalidates_retargeted_symlinks(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        project_groups.invalidate_git_root_cache()
        self.addCleanup(project_groups.invalidate_git_root_cache)
        folders = [base / f'project-{i}' for i in range(29)]
        for folder in folders:
            folder.mkdir()
        (folders[0] / 'src').mkdir()
        (folders[1] / 'src').mkdir()
        link = base / 'alias'
        link.symlink_to(folders[0])
        known = {str(folder): folder.name for folder in folders}
        known[str(link)] = 'duplicate name'
        cwd = [str(link / 'src'), str(folders[0]), str(folders[1])]

        def tasks():
            return [{'cwd': cwd[i % len(cwd)], 'provider': 'claude'} for i in range(240)]

        with patch.object(os.path, 'realpath', wraps=os.path.realpath) as realpath, \
                patch.object(project_groups, '_project_root', wraps=project_groups._project_root) as root:
            first = project_groups.apply(tasks(), known)
            # The known roots are resolved once each and the session roots once per cwd.
            self.assertEqual(root.call_count, len(known) + len(cwd))
            self.assertCountEqual(
                [call.args[0] for call in realpath.call_args_list],
                set(known) | set(cwd) | {str(Path.home()), str(folders[0] / 'src')},
            )
            self.assertEqual(first[0]['project_root'], str(folders[0]))
            self.assertEqual(first[0]['project_name'], folders[0].name)
            realpath.reset_mock()
            self.assertEqual(project_groups.apply(tasks(), known), first)
            realpath.assert_not_called()

            link.unlink()
            link.symlink_to(folders[1])
            project_groups.invalidate_git_root_cache()
            second = project_groups.apply(tasks(), known)
            self.assertGreater(realpath.call_count, 0)
            self.assertEqual(second[0]['project_root'], str(folders[1]))
            self.assertEqual(second[0]['project_name'], folders[1].name)


class NonReentrantLock:
    def __init__(self):
        self.lock = threading.Lock()
        self.owner = None

    def _is_owned(self):
        return self.owner == threading.get_ident()

    def __enter__(self):
        if self._is_owned():
            raise AssertionError('board.lock acquired twice by the same thread')
        self.lock.acquire()
        self.owner = threading.get_ident()

    def __exit__(self, *exc):
        self.owner = None
        self.lock.release()


class WorktreeSnapshotPerformanceTest(unittest.TestCase):
    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.store = WorktreeStore(base / 'data')
        self.repo = base / 'repo'
        self.repo.mkdir()
        (self.repo / '.git').mkdir()
        self.repo = str(self.repo)

    def create_waiter(self):
        return self.store.enqueue_waiter(
            'reservation', repo_root=self.repo, host='codex', title='Wait',
            payload={'bound_session_id': 'session', 'request': {'worktree_auto_merge': True}},
            waiting_for=['peer'],
        )

    def test_snapshot_reads_waiters_and_settings_on_one_connection(self):
        with patch.object(sqlite3, 'connect', side_effect=AssertionError('missing database opened')):
            self.assertEqual(self.store.read_snapshot(), {
                'worktrees': [], 'repo_integrators': [], 'integration_jobs': [], 'repo_leases': [],
                'waiters': [], 'settings': self.store._SETTINGS_DEFAULTS,
            })
        waiter = self.create_waiter()
        settings = self.store.set_settings({'auto_merge_on_complete': False, 'sync_remote_before_deploy': False})
        with patch.object(sqlite3, 'connect', wraps=sqlite3.connect) as connect:
            snapshot = self.store.read_snapshot()
        self.assertEqual(connect.call_count, 1)
        self.assertEqual(snapshot['waiters'], [waiter])
        self.assertEqual(snapshot['settings'], settings)

    def test_annotation_uses_snapshot_only_and_drops_expired_cached_lease(self):
        handoff = {'state': 'queued', 'deploy_session_id': 'child', 'launch_id': 'launch'}
        record = self.store.create_worktree(
            'session', repo_root=self.repo, worktree_path=self.repo + '-isolated', branch_name='isolated',
            base_ref='main', base_commit='head', host='codex', managed_by_tower=True, status='active',
            meta={'deploy_handoff': handoff, 'deferred_deploy_context': {'internal': True}},
        )
        self.create_waiter()
        self.store.set_settings({'auto_merge_on_complete': False})
        with patch.object(time, 'time', return_value=100):
            for state in ('merged', 'queued', 'merging'):
                latest = self.store.create_integration_job(
                    state, repo_root=self.repo, worktree_session_id='session', bound_session_id='session',
                    turn_key=state, branch_name='isolated', target_branch='main', state=state,
                )
            lease = self.store.acquire_repo_lease(self.repo, holder_kind='merge', holder_id='holder', lease_ttl=5)
            snapshot = self.store.read_snapshot()

        tasks = [{'session_id': 'session', 'status': 'completed', 'cwd': self.repo},
                 {'session_id': 'peer', 'status': 'running', 'cwd': self.repo},
                 {'session_id': 'integrator', 'is_repo_integrator': True}]
        board = SimpleNamespace(worktree_store=self.store, lock=NonReentrantLock(), followups={},
                                sessions={task['session_id']: task for task in tasks})
        with board.lock:
            self.assertEqual(worktree.hidden_deploy_session_ids(board), {'launch', 'child'})

        for now, wanted_lease in ((104, lease), (105, None)):
            with self.subTest(now=now), patch.object(time, 'time', return_value=now):
                legacy = [dict(task) for task in tasks]
                worktree.annotate_sessions(board, legacy, readonly={})
                actual = [dict(task) for task in tasks]
                with patch.object(self.store, '_reader', side_effect=AssertionError('SQLite read')), \
                        patch.object(self.store, '_read', wraps=self.store._read) as read, \
                        patch.object(self.store, 'get_settings', side_effect=AssertionError('settings read')):
                    worktree.annotate_sessions(board, actual, readonly={}, snapshot=snapshot)
                    standalone = worktree.public_worktree(record, snapshot=snapshot)
                read.assert_not_called()
                self.assertEqual(actual, legacy)
                annotation = actual[0]['worktree']
                self.assertEqual(annotation['repo_lease'], wanted_lease)
                self.assertEqual(standalone['repo_lease'], wanted_lease)
                self.assertEqual(annotation['latest_integration_job'], latest)
                self.assertEqual(annotation['integration_stats'], {
                    'total': 3, 'merged': 1, 'deployed': 0, 'blocked': 0, 'skipped': 0, 'queued': 1,
                })
                self.assertFalse(annotation['auto_merge_on_complete'])
                self.assertFalse(standalone['auto_merge_on_complete'])
                self.assertTrue(annotation['deploy_running'])
                self.assertEqual(actual[0]['worktree_wait']['launched_session_id'], 'session')
                self.assertNotIn('payload', actual[0]['worktree_wait'])
        self.assertEqual(snapshot['repo_leases'], [lease])

class WorktreeAnnotationDedupTest(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.store = WorktreeStore(self.base / 'data')
        self.repo = self.base / 'repo'
        self.repo.mkdir()
        (self.repo / '.git').mkdir()
        self.plain = self.base / 'plain'
        self.plain.mkdir()
        self.link = self.base / 'linked'
        self.link.mkdir()
        self.admin = self.base / 'admin'
        self.admin.mkdir()
        (self.admin / 'HEAD').write_text('ref: refs/heads/first\n')
        (self.link / '.git').write_text('gitdir: ' + str(self.admin))
        self.board = SimpleNamespace(worktree_store=self.store, lock=threading.RLock(),
                                     sessions={}, followups={}, pending_cli_followups={})

    def test_4000_rows_deduplicate_folders_and_refresh_linked_head(self):
        for parent in (self.repo, self.plain):
            (parent / 'sub').mkdir()
        cwds = [self.repo, self.repo / 'sub', self.plain / 'sub', self.link]
        tasks = [{'session_id': str(i), 'status': 'completed', 'cwd': str(cwds[i % 4])} for i in range(4000)]
        self.board.sessions = {task['session_id']: task for task in tasks}
        record = {'branch_name': 'first', 'managed_by_tower': False}
        real_is_dir, real_is_file = Path.is_dir, Path.is_file
        markers = []
        def is_dir(path):
            if path.name == '.git': markers.append(str(path))
            return real_is_dir(path)
        def is_file(path):
            if path.name == '.git': markers.append(str(path))
            return real_is_file(path)
        def inspect(cwd, stamp, data_dir):
            return dict(record, branch_name=(self.admin / 'HEAD').read_text().split('/')[-1].strip())
        with patch.object(worktree, '_external_record', side_effect=inspect), patch.object(worktree, 'public_worktree', side_effect=lambda rec, **kw: rec), patch.object(worktree, 'apply_conflict_activity_guard', side_effect=lambda board, task, rec: task), patch.object(Path, 'is_dir', is_dir), patch.object(Path, 'is_file', is_file), patch.object(os.path, 'realpath', side_effect=AssertionError('cold realpath')):
            worktree.annotate_sessions(self.board, tasks, readonly={}, snapshot=self.store.read_snapshot())
        self.assertLess(len(markers), 40)
        self.assertLessEqual(max(__import__('collections').Counter(markers).values()), 2)
        self.assertEqual(tasks[3]['worktree']['branch_name'], 'first')
        (self.admin / 'HEAD').write_text('ref: refs/heads/new-branch\n')
        with patch.object(worktree, '_external_record', side_effect=inspect), patch.object(worktree, 'public_worktree', side_effect=lambda rec, **kw: rec), patch.object(worktree, 'apply_conflict_activity_guard', side_effect=lambda board, task, rec: task):
            worktree.annotate_sessions(self.board, tasks, readonly={}, snapshot=self.store.read_snapshot())
        self.assertEqual(tasks[3]['worktree']['branch_name'], 'new-branch')

    def test_real_linked_worktree_branch_refresh_between_calls(self):
        repo = self.base / 'real-repo'
        repo.mkdir()
        def git(cwd, *args):
            return subprocess.run(['git', '-C', str(cwd), *args], check=True, capture_output=True)
        git(repo, 'init', '-b', 'main')
        git(repo, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
            'commit', '--allow-empty', '-m', 'isolated fixture')
        linked = self.base / 'real-linked'
        git(repo, 'worktree', 'add', '-b', 'first', str(linked))
        tasks = [{'session_id': 'external', 'status': 'completed', 'cwd': str(linked)}]
        self.board.sessions = {'external': dict(tasks[0])}
        worktree.annotate_sessions(self.board, tasks, readonly={}, snapshot=self.store.read_snapshot())
        self.assertEqual(tasks[0]['worktree']['branch_name'], 'first')
        self.assertFalse(tasks[0]['worktree']['managed_by_tower'])
        git(linked, 'switch', '-c', 'next-branch')
        worktree.annotate_sessions(self.board, tasks, readonly={}, snapshot=self.store.read_snapshot())
        self.assertEqual(tasks[0]['worktree']['branch_name'], 'next-branch')

    def test_main_concurrency_warning_keeps_two_active_peers(self):
        tasks = [{'session_id': str(i), 'status': 'running', 'cwd': str(self.repo), 'title': str(i)} for i in range(2)]
        self.board.sessions = {task['session_id']: task for task in tasks}
        with patch.object(worktree.teams, 'root_for_worker_session', return_value=None), patch.object(worktree, '_inactive_main_team', return_value=False):
            worktree.annotate_sessions(self.board, tasks, readonly={}, snapshot=self.store.read_snapshot())
        for task in tasks:
            self.assertEqual(task['main_concurrency_warning']['peer_count'], 1)
            self.assertEqual(task['main_concurrency_warning']['repo_root'], str(self.repo))

    def test_active_filter_skips_cold_copies_and_uses_team_snapshot(self):
        from tatai.core import team_orchestrator
        class ColdRow(dict):
            def keys(self):
                raise AssertionError('cold dict copy')
        self.board.sessions = {str(i): ColdRow(status='completed') for i in range(4000)}
        kinds = {'running': {'status': 'running'}, 'input': {'needs_input': True},
                 'question': {'desktop_awaiting_question': True}, 'followup': {}, 'queued': {}, 'team': {}}
        self.board.sessions.update({sid: dict(row, cwd=str(self.repo)) for sid, row in kinds.items()})
        self.board.followups = {'followup': {'status': 'waiting_session'}}
        self.board.pending_cli_followups = {'queued': [{}], 'bad': [None]}
        with patch.object(team_orchestrator, 'active_team_run_ids', return_value=frozenset({'team'})), patch.object(team_orchestrator, 'is_team_run_active', side_effect=AssertionError('per-row lock')), patch.object(worktree.teams, 'root_for_worker_session', return_value=None), patch.object(worktree, '_inactive_main_team', return_value=False):
            result = worktree._active_sessions(self.board, readonly={}, snapshot=self.store.read_snapshot())
        self.assertEqual({peer['session_id'] for peer in result}, set(kinds))
