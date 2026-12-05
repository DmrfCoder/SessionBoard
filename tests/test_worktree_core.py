import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from scripts import project_groups
from tatai.core import worktree
from tatai.storage.stores import get_worktree_store


class GitWorktreeFixture(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        env = patch.dict(os.environ, {'GIT_CONFIG_GLOBAL': os.devnull, 'GIT_CONFIG_NOSYSTEM': '1'})
        env.start()
        self.addCleanup(env.stop)
        self.data = self.root / 'data'
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        self.git(self.repo, 'init', '-b', 'main')
        self.git(self.repo, 'config', 'user.name', 'Tower Tests')
        self.git(self.repo, 'config', 'user.email', 'tower@example.test')
        (self.repo / 'example.txt').write_text('base\n')
        self.commit(self.repo, 'base')
        self.store = get_worktree_store(self.data)
        self.claude_config = self.root / 'claude.json'
        config = patch('scripts.claude_launch.CLAUDE_CONFIG', self.claude_config)
        config.start()
        self.addCleanup(config.stop)
        self.addCleanup(worktree.clear_worktree_estimate_cache)
        self.addCleanup(project_groups.invalidate_git_root_cache)

    def git(self, cwd, *args, check=True):
        return subprocess.run(
            ['git', '-C', str(cwd), *args], check=check, capture_output=True, text=True,
        )

    def commit(self, cwd, message):
        self.git(cwd, 'add', '-A')
        self.git(cwd, 'commit', '-m', message)
        return self.git(cwd, 'rev-parse', 'HEAD').stdout.strip()

    def create(self, session_id='1234567890-session', **kwargs):
        row = worktree.create_worktree(self.repo, session_id=session_id, store=self.store, **kwargs)
        self.assertTrue(row['ok'], row)
        return row, Path(row['worktree_path'])

    def snapshot(self):
        index = self.repo / '.git' / 'index'
        return {
            'index': index.read_bytes(),
            'index_mtime': index.stat().st_mtime_ns,
            'head': (self.repo / '.git' / 'HEAD').read_bytes(),
            'main': self.git(self.repo, 'rev-parse', 'HEAD').stdout,
            'tracked': (self.repo / 'example.txt').read_bytes(),
            'entries': sorted(path.name for path in self.repo.iterdir()),
            'merge_head': (self.repo / '.git' / 'MERGE_HEAD').exists(),
        }


class WorktreeCoreTests(GitWorktreeFixture):
    def legacy_preview(self, row):
        run_git = worktree._git

        def emulate_old_git(cwd, *args, **kw):
            if args[:2] == ('merge-tree', '--write-tree'):
                return subprocess.CompletedProcess(args, 129, b'', b'error: unknown option')
            return run_git(cwd, *args, **kw)

        with patch.object(worktree, '_git', side_effect=emulate_old_git):
            return worktree.preview_merge(row)

    def test_preflight_size_cache_thresholds_preferences_and_low_disk(self):
        worktree.clear_worktree_estimate_cache()
        disk_usage = shutil._ntuple_diskusage
        with patch.object(worktree.shutil, 'disk_usage', return_value=disk_usage(100, 0, 100)), \
                patch.object(worktree, '_git_stdout', wraps=worktree._git_stdout) as stream:
            thresholds = {'min_remaining_disk_bytes': 0, 'max_checkout_bytes': 5, 'max_tracked_files': 1}
            first = worktree.preflight_worktree(self.repo, store=self.store, thresholds=thresholds)
            self.assertEqual(first['estimated_checkout_bytes'], 5)
            self.assertEqual(first['tracked_file_count'], 1)
            self.assertFalse(first['default_enable_worktree'])
            self.assertFalse(first['force_confirm_low_disk'])
            self.assertTrue(first['needs_disk_confirm'])
            self.assertEqual(len(first['confirm_reasons']), 2)
            self.assertTrue(first['git_history_shared'])
            self.store.set_repo_preference(self.repo, 'wait_main')
            second = worktree.preflight_worktree(self.repo, store=self.store, thresholds=thresholds)
            self.assertFalse(second['needs_disk_confirm'])
            self.assertEqual(second['repo_preference'], 'wait_main')
            self.assertEqual(stream.call_count, 1)
            third = worktree.preflight_worktree(self.repo, store=self.store, thresholds={
                **thresholds, 'max_disk_free_ratio': 0.04,
            })
            self.assertTrue(third['needs_disk_confirm'])
            self.assertTrue(third['force_confirm_low_disk'])
            fourth = worktree.preflight_worktree(self.repo, store=self.store, thresholds={
                **thresholds, 'min_remaining_disk_bytes': 96,
            })
            self.assertTrue(fourth['force_confirm_low_disk'])
            worktree.clear_worktree_estimate_cache()
            worktree.preflight_worktree(self.repo, store=self.store, thresholds=thresholds)
            self.assertEqual(stream.call_count, 2)
        self.assertFalse(worktree.preflight_worktree(self.root, store=self.store)['is_git_repo'])

    def test_smart_default_grouping_and_quota_with_linked_checkouts(self):
        row, path = self.create(title='Fix: path [ab] !')
        self.assertEqual(row['branch_name'], 'tower/1234567890-fix-path-ab')
        self.assertEqual(self.store.managed_total_bytes(), 5)
        self.assertEqual(project_groups.project_root(str(path)), str(self.repo))
        self.assertEqual(worktree.resolve_repo_root(path), str(self.repo))
        (self.repo / 'main.local').write_text('unsaved')
        (self.repo / 'nested').mkdir()
        sessions = [
            {'session_id': 'main', 'cwd': str(self.repo / 'nested'), 'status': 'running'},
            {'session_id': row['session_id'], 'cwd': str(self.repo), 'status': 'running'},
            {'session_id': 'linked', 'cwd': str(path)},
            {'session_id': 'done', 'cwd': str(self.repo), 'status': 'completed'},
        ]
        limits = {'max_total_quota_bytes': 9, 'min_remaining_disk_bytes': 0}
        with patch.object(worktree.shutil, 'disk_usage', return_value=shutil._ntuple_diskusage(1000, 0, 1000)):
            preview = worktree.preflight_worktree(path, store=self.store, active_sessions=sessions, thresholds=limits)
            isolated = worktree.preflight_worktree(path, store=self.store, active_sessions=sessions[1:], thresholds=limits)
        self.assertEqual(preview['repo_root'], str(self.repo))
        self.assertEqual(preview['active_main_sessions'], sessions[:1])
        self.assertEqual(preview['active_worktree_sessions'], sessions[1:3])
        self.assertTrue(preview['default_enable_worktree'])
        self.assertTrue(preview['main_concurrency_warning'])
        self.assertTrue(isolated['default_enable_worktree'])
        self.assertFalse(isolated['main_concurrency_warning'])
        self.assertTrue(preview['main_dirty'])
        self.assertEqual(preview['main_dirty_files'], ['main.local'])
        self.assertTrue(preview['needs_disk_confirm'])
        self.assertTrue(any('总配额' in reason for reason in preview['confirm_reasons']))

    def test_create_pins_selected_commit_ignores_main_dirt_and_resolves_collision(self):
        self.git(self.repo, 'branch', 'selected')
        (self.repo / 'example.txt').write_text('new main\n')
        self.commit(self.repo, 'other head')
        (self.repo / 'example.txt').write_text('dirty main\n')
        row, path = self.create(title='测试', base_ref='selected')
        second, _ = self.create(session_id='1234567890-another', title='测试', base_ref='selected')
        self.assertNotEqual(row['branch_name'], second['branch_name'])
        self.assertTrue(second['branch_name'].startswith(row['branch_name'] + '-'))
        self.assertEqual((path / 'example.txt').read_text(), 'base\n')
        self.assertEqual((self.repo / 'example.txt').read_text(), 'dirty main\n')
        repeat, _ = self.create()
        self.assertEqual(repeat['worktree_path'], str(path))

    def test_create_failure_rolls_back_after_checkout_hook(self):
        hooks = self.root / 'hooks'
        hooks.mkdir()
        post_checkout = hooks / 'post-checkout'
        post_checkout.write_text('#!/bin/sh\nexit 1\n')
        post_checkout.chmod(0o700)
        self.git(self.repo, 'config', 'core.hooksPath', str(hooks))
        result = worktree.create_worktree(self.repo, session_id='broken', store=self.store)
        self.assertFalse(result['ok'], result)
        row = self.store.get_worktree('broken')
        self.assertEqual(row['status'], 'broken')
        self.assertFalse(Path(row['worktree_path']).exists())
        self.assertEqual(self.git(self.repo, 'branch', '--list', 'tower/*').stdout, '')
        self.assertEqual(self.store.managed_total_bytes(), 0)

    def test_status_diff_filter_and_output_limit(self):
        row, path = self.create()
        (path / 'example.txt').write_text('committed\n')
        commit = self.commit(path, 'isolated change')
        (path / 'example.txt').write_text('staged\n')
        self.git(path, 'add', 'example.txt')
        (path / 'example.txt').write_text('unstaged\n')
        (path / 'new [file].txt').write_text('untracked\n')
        status = worktree.get_worktree_status(row)
        self.assertEqual(status['ahead_count'], 1)
        self.assertEqual(status['behind_count'], 0)
        self.assertEqual(status['unmerged_commits'], [{'commit': commit, 'subject': 'isolated change'}])
        self.assertCountEqual(status['uncommitted_files'], ['example.txt', 'new [file].txt'])
        self.assertGreater(status['disk_bytes'], 0)
        diff = worktree.get_worktree_diff(row)
        self.assertEqual({item['kind'] for item in diff['files']}, {'committed', 'staged', 'unstaged', 'untracked'})
        for text in ('+committed', '+staged', '+unstaged', '+untracked'):
            self.assertIn(text, diff['diff'])
        self.assertEqual(diff['commits'][0]['commit'], commit)
        filtered = worktree.get_worktree_diff(row, file_path='new [file].txt')
        self.assertIn('+untracked', filtered['diff'])
        self.assertNotIn('+staged', filtered['diff'])
        truncated = worktree.get_worktree_diff(row, max_chars=11)
        self.assertTrue(truncated['truncated'])
        self.assertEqual(len(truncated['diff']), 11)
        with self.assertRaises(ValueError):
            worktree.get_worktree_diff(row, file_path='../example.txt')

    def test_modern_preview_conflict_and_clean_preview_leave_main_index_intact(self):
        row, path = self.create()
        (path / 'example.txt').write_text('isolated\n')
        self.commit(path, 'isolated')
        (self.repo / 'separate.txt').write_text('independent change\n')
        self.commit(self.repo, 'main independent change')
        before = self.snapshot()
        clean = worktree.preview_merge(row)
        self.assertTrue(clean['can_merge'], clean)
        self.assertFalse(clean['can_fast_forward'])
        self.assertTrue(self.legacy_preview(row)['can_merge'])
        self.assertEqual(self.snapshot(), before)
        (self.repo / 'example.txt').write_text('conflicting main\n')
        self.commit(self.repo, 'conflict')
        before = self.snapshot()
        conflict = worktree.preview_merge(row)
        self.assertFalse(conflict['can_merge'])
        self.assertEqual(conflict['conflict_files'], ['example.txt'])
        self.assertIn('merge_conflict', conflict['blockers'])
        blocked = worktree.merge_worktree(row, store=self.store)
        self.assertFalse(blocked['ok'])
        self.assertEqual(blocked['conflict_files'], ['example.txt'])
        self.assertEqual(self.snapshot(), before)

        legacy = self.legacy_preview(row)
        self.assertFalse(legacy['can_merge'], legacy)
        self.assertEqual(legacy['conflict_files'], ['example.txt'])
        self.assertEqual(self.snapshot(), before)

    def test_legacy_preview_blocks_divergent_renames(self):
        row, path = self.create()
        self.git(path, 'mv', 'example.txt', 'isolated.txt')
        self.commit(path, 'isolated rename')
        self.git(self.repo, 'mv', 'example.txt', 'main.txt')
        self.commit(self.repo, 'main rename')
        index = self.repo / '.git' / 'index'
        before = index.read_bytes(), index.stat().st_mtime_ns
        result = self.legacy_preview(row)
        self.assertFalse(result['can_merge'], result)
        self.assertIn('merge_conflict', result['blockers'])
        self.assertTrue({'isolated.txt', 'main.txt'} <= set(result['conflict_files']))
        self.assertEqual((index.read_bytes(), index.stat().st_mtime_ns), before)

    def test_merge_fast_forward_off_checkout_preserves_dirty_main(self):
        self.git(self.repo, 'branch', 'target')
        row, path = self.create()
        (path / 'example.txt').write_text('isolated\n')
        head = self.commit(path, 'isolated')
        (self.repo / 'example.txt').write_text('main dirty\n')
        before = self.snapshot()
        result = worktree.merge_worktree(row, target_branch='target', mode='ff-only', store=self.store)
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['status'], 'cleaned')
        self.assertEqual(self.git(self.repo, 'rev-parse', 'target').stdout.strip(), head)
        self.assertEqual(self.snapshot(), before)
        self.assertFalse(path.exists())
        self.assertEqual(self.store.get_worktree(row['session_id'])['status'], 'cleaned')
        self.assertEqual(project_groups.project_root(str(path)), str(path))

    def test_merge_commit_and_ff_only_divergence(self):
        row, path = self.create()
        (path / 'worktree.txt').write_text('isolated\n')
        isolated = self.commit(path, 'isolated')
        (self.repo / 'main.txt').write_text('main\n')
        main = self.commit(self.repo, 'main')
        self.assertIn('not_fast_forward', worktree.preview_merge(row, mode='ff-only')['blockers'])
        result = worktree.merge_worktree(row, mode='merge', cleanup_after=False, store=self.store)
        self.assertTrue(result['ok'], result)
        self.assertEqual(self.git(self.repo, 'rev-list', '--parents', '-n', '1', 'HEAD').stdout.split()[1:], [main, isolated])
        self.assertTrue(path.exists())
        self.assertFalse(worktree.get_worktree_status(result['record'])['has_unmerged_unpushed'])

    def test_squash_commit_dirty_and_keep_main_clean(self):
        row, path = self.create()
        (path / 'example.txt').write_text('new content\n')
        self.assertIn('worktree_dirty', worktree.preview_merge(row, mode='squash')['blockers'])
        result = worktree.merge_worktree(
            row, mode='squash', commit_dirty=True, commit_message='squash work', store=self.store,
        )
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['status'], 'cleaned')
        self.assertEqual((self.repo / 'example.txt').read_text(), 'new content\n')
        self.assertEqual(self.git(self.repo, 'log', '-1', '--format=%s').stdout.strip(), 'squash work')
        self.assertEqual(self.git(self.repo, 'rev-list', '--count', 'HEAD').stdout.strip(), '2')
        self.assertFalse(path.exists())
        self.assertEqual(self.store.managed_total_bytes(), 0)

    def test_failed_merge_and_squash_commits_restore_main_checkout(self):
        for mode, hook_name in (('merge', 'commit-msg'), ('squash', 'pre-commit')):
            with self.subTest(mode=mode):
                row, path = self.create(session_id=mode)
                (path / 'example.txt').write_text(f'{mode} content\n')
                (path / 'isolated.txt').write_text('isolated new file\n')
                head = self.commit(path, mode)
                before = self.snapshot()
                index_tree = self.git(self.repo, 'write-tree').stdout

                hook = self.repo / '.git' / 'hooks' / hook_name
                hook.write_text('#!/bin/sh\necho "test hook rejected commit" >&2\nexit 1\n')
                hook.chmod(0o700)
                try:
                    result = worktree.merge_worktree(row, mode=mode, store=self.store)
                finally:
                    hook.unlink()

                self.assertFalse(result['ok'], result)
                self.assertIn('test hook rejected commit', result['error'])
                after = self.snapshot()
                for field in ('head', 'main', 'tracked', 'entries', 'merge_head'):
                    self.assertEqual(after[field], before[field], field)
                self.assertEqual(self.git(self.repo, 'write-tree').stdout, index_tree)
                self.assertEqual(worktree.dirty_files(self.repo), [])
                for marker in ('MERGE_HEAD', 'MERGE_MSG', 'SQUASH_MSG'):
                    self.assertFalse((self.repo / '.git' / marker).exists(), marker)
                self.assertEqual(self.git(path, 'rev-parse', 'HEAD').stdout.strip(), head)
                self.assertEqual(self.store.get_worktree(mode)['status'], 'active')

    def test_dirty_main_and_non_checked_out_merge_blockers(self):
        row, path = self.create()
        self.git(self.repo, 'branch', 'target')
        (path / 'example.txt').write_text('change\n')
        self.commit(path, 'isolated')
        (self.repo / 'example.txt').write_text('main dirty\n')
        (self.repo / 'staged.txt').write_text('staged\n')
        self.git(self.repo, 'add', 'staged.txt')
        before = self.snapshot()
        result = worktree.merge_worktree(row, store=self.store)
        self.assertFalse(result['ok'])
        self.assertIn('main_repo_dirty', result['blockers'])
        result = worktree.merge_worktree(row, target_branch='target', mode='merge', store=self.store)
        self.assertIn('target_requires_checkout', result['blockers'])
        self.assertEqual(self.snapshot(), before)
        self.assertTrue(path.exists())

    def test_remove_requires_force_for_dirty_and_unprotected_commits(self):
        row, path = self.create(host='claude')
        (path / 'new.txt').write_text('new\n')
        result = worktree.remove_worktree(row, store=self.store)
        self.assertTrue(result['requires_force'])
        self.assertTrue(result['has_uncommitted'])
        self.commit(path, 'new')
        result = worktree.remove_worktree(row, store=self.store)
        self.assertTrue(result['requires_force'])
        self.assertTrue(result['has_unmerged_unpushed'])
        with patch('scripts.claude_launch.revoke_trusted_folder', create=True) as revoke:
            result = worktree.remove_worktree(row, store=self.store, force=True)
            revoke.assert_called_once_with(str(path))
        self.assertTrue(result['ok'], result)
        self.assertFalse(path.exists())
        self.assertEqual(self.git(self.repo, 'branch', '--list', row['branch_name']).stdout, '')

    def test_pushed_commit_is_protected_and_branch_can_be_retained(self):
        row, path = self.create()
        (path / 'new.txt').write_text('new\n')
        head = self.commit(path, 'new')
        self.git(self.repo, 'update-ref', 'refs/remotes/origin/saved', head)
        self.assertFalse(worktree.get_worktree_status(row)['has_unmerged_unpushed'])
        result = worktree.remove_worktree(row, store=self.store, delete_branch=False)
        self.assertTrue(result['ok'], result)
        self.assertEqual(self.git(self.repo, 'rev-parse', row['branch_name']).stdout.strip(), head)

    def test_remove_team_worktree_revokes_claude_trust(self):
        row, path = self.create(host='team')
        self.claude_config.write_text(json.dumps({'projects': {
            str(path): {'hasTrustDialogAccepted': True, 'keptSetting': True},
            str(self.repo): {'hasTrustDialogAccepted': True},
        }}))
        for _ in range(2):
            result = worktree.remove_worktree(row, store=self.store)
            self.assertTrue(result['ok'], result)
            self.assertFalse(path.exists())
            self.assertEqual(json.loads(self.claude_config.read_text())['projects'], {
                str(path): {'keptSetting': True},
                str(self.repo): {'hasTrustDialogAccepted': True},
            })

    def test_external_and_out_of_scope_checkouts_are_never_removed(self):
        path = self.root / 'external'
        self.git(self.repo, 'worktree', 'add', '-b', 'external', str(path))
        external = worktree.inspect_external_worktree(path, data_dir=self.data)
        self.assertFalse(external['managed_by_tower'])
        self.assertEqual(external['repo_root'], str(self.repo))
        self.assertEqual(external['branch_name'], 'external')
        self.assertFalse(worktree.remove_worktree(external, force=True, store=self.store)['ok'])
        falsely_managed = {**external, 'managed_by_tower': True, 'session_id': 'forged'}
        self.assertFalse(worktree.remove_worktree(falsely_managed, force=True, store=self.store)['ok'])
        self.assertTrue(path.is_dir())
        _, managed = self.create()
        self.assertIsNone(worktree.inspect_external_worktree(managed, data_dir=self.data))
        nested_manual = managed.parent / 'manual'
        self.git(self.repo, 'worktree', 'add', '-b', 'manual', str(nested_manual))
        falsely_managed.update(worktree_path=str(nested_manual), branch_name='manual')
        self.assertFalse(worktree.remove_worktree(falsely_managed, force=True, store=self.store)['ok'])
        self.assertTrue(nested_manual.is_dir())

    def test_reconcile_orphan_preserves_branch_and_invalidates_cached_group(self):
        row, path = self.create()
        self.assertEqual(project_groups.project_root(str(path)), str(self.repo))
        external = self.root / 'external'
        self.git(self.repo, 'worktree', 'add', '-b', 'external', str(external))
        shutil.rmtree(external)
        shutil.rmtree(path)
        result = worktree.reconcile_worktrees(self.store)
        self.assertEqual(result, {'orphaned': [row['session_id']], 'errors': {}})
        self.assertEqual(self.store.get_worktree(row['session_id'])['status'], 'orphaned')
        self.assertEqual(self.store.managed_total_bytes(), 0)
        self.assertNotIn(str(path), self.git(self.repo, 'worktree', 'list', '--porcelain').stdout)
        self.assertIn(str(external), self.git(self.repo, 'worktree', 'list', '--porcelain').stdout)
        self.assertTrue(self.git(self.repo, 'branch', '--list', row['branch_name']).stdout)
        self.assertEqual(project_groups.project_root(str(path)), str(path))
