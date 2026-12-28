"""Real Git integration tests; all repositories and worktrees are temporary."""
import concurrent.futures
import os
import shutil
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from tatai.core.orchestration.cow_worktree import (
    COW_SLICE_MARKER, is_cow_slice_worktree, is_ephemeral_cow_slice_path,
    capture_anonymous_baseline, capture_slice_result, cleanup_slices, IsolatedSlice,
    integrate_slices, is_git_workspace, plan_write_execution,
    spawn_isolated_slice,
)


class CowWorktreeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='tower-cow-test-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / 'repo'
        self.root.mkdir()
        self.slices_root = Path(self.temp.name) / 'slices'
        self.git('init', '-q')
        self.git('config', 'user.name', 'Test')
        self.git('config', 'user.email', 'test@localhost')
        self.git('config', 'core.filemode', 'true')
        self.write('first.txt', 'first\n')
        self.write('second.txt', 'second\n')
        self.write('delete.txt', 'delete\n')
        self.write('.gitignore', 'node_modules/\n.venv/\n')
        self.git('add', '-A')
        self.git('commit', '-qm', 'initial')

    def git(self, *args, cwd=None):
        env = dict(os.environ, GIT_OPTIONAL_LOCKS='0')
        return subprocess.check_output(['git', *args], cwd=cwd or self.root, env=env)

    def write(self, name, data, root=None):
        path = (root or self.root) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(data)
        return path

    def state(self, root=None):
        root = root or self.root
        index = self.git('rev-parse', '--git-path', 'index', cwd=root).decode().strip()
        index_path = Path(index) if os.path.isabs(index) else root / index
        return (self.git('rev-parse', 'HEAD', cwd=root), index_path.read_bytes(),
                self.git('status', '--porcelain=v1', '-z', '--untracked-files=all', cwd=root),
                self.git('show-ref', cwd=root))

    def slices(self, baseline, count=2, **kwargs):
        items = [spawn_isolated_slice(baseline, slices_root=str(self.slices_root),
                                      slice_id='slice-' + str(n), **kwargs)
                 for n in range(count)]
        self.addCleanup(cleanup_slices, baseline, items)
        return items

    def test_baseline_captures_dirty_staged_untracked_without_pollution(self):
        self.write('first.txt', 'staged\n')
        self.git('add', 'first.txt')
        self.write('first.txt', 'unstaged\n')
        self.write('new file.txt', 'untracked\n')
        (self.root / 'delete.txt').unlink()
        before = self.state()
        baseline = capture_anonymous_baseline(str(self.root))
        self.assertEqual(before, self.state())
        self.assertEqual(baseline.status_porcelain, os.fsdecode(before[2]))
        self.assertEqual(baseline.head_sha, before[0].decode().strip())
        item = self.slices(baseline, 1)[0]
        target = Path(item.slice_dir)
        self.assertEqual((target / 'first.txt').read_text(), 'unstaged\n')
        self.assertEqual((target / 'new file.txt').read_text(), 'untracked\n')
        self.assertFalse((target / 'delete.txt').exists())
        self.assertEqual(self.git('rev-parse', 'HEAD', cwd=target).decode().strip(),
                         baseline.baseline_commit)
        self.assertNotEqual(baseline.baseline_commit, baseline.head_sha)

    def test_two_and_three_parallel_writers_integrate_precisely(self):
        for count in (2, 3):
            with self.subTest(count=count):
                self.write('first.txt', 'original dirty\n')
                self.write('untouched.txt', 'leave alone\n')
                baseline = capture_anonymous_baseline(str(self.root))
                before = self.state()
                items = self.slices(baseline, count)
                initial_slice_state = [self.state(Path(i.slice_dir)) for i in items]

                def worker(pair):
                    n, item = pair
                    target = Path(item.slice_dir)
                    if n == 0:
                        self.write('first.txt', 'merged first\n', target)
                        self.write('new dir/new file.txt', 'new\n', target)
                        script = self.write('run.sh', '#!/bin/sh\necho ok\n', target)
                        script.chmod(0o755)
                    elif n == 1:
                        self.write('second.txt', 'merged second\n', target)
                        (target / 'delete.txt').unlink(missing_ok=True)
                        (target / 'pointer').symlink_to('second.txt')
                    else:
                        self.write('third.txt', 'third\n', target)
                    state = self.state(target)
                    result = capture_slice_result(item)
                    self.assertEqual(state, self.state(target))
                    self.assertEqual(initial_slice_state[n][0], state[0])
                    return result

                with concurrent.futures.ThreadPoolExecutor(max_workers=count) as pool:
                    results = list(pool.map(worker, enumerate(items)))
                dry = integrate_slices(baseline, results, apply_to_workspace=False)
                self.assertTrue(dry.ok)
                self.assertEqual(before, self.state())
                # Unrelated edits arriving after baseline must not be overwritten.
                self.write('untouched.txt', 'later user edit\n')
                outcome = integrate_slices(baseline, results)
                self.assertTrue(outcome.ok)
                self.assertEqual(outcome.merged_tree, dry.merged_tree)
                self.assertEqual((self.root / 'first.txt').read_text(), 'merged first\n')
                self.assertEqual((self.root / 'second.txt').read_text(), 'merged second\n')
                self.assertEqual((self.root / 'untouched.txt').read_text(), 'later user edit\n')
                self.assertFalse((self.root / 'delete.txt').exists())
                self.assertEqual(os.readlink(self.root / 'pointer'), 'second.txt')
                self.assertEqual((self.root / 'run.sh').stat().st_mode & 0o777, 0o755)
                self.assertEqual(before[:2], self.state()[:2])
                self.assertEqual(before[3], self.state()[3])
                self.assertIn('new dir/new file.txt', outcome.merged_files)
                cleanup_slices(baseline, items)
                self.assertFalse(self.slices_root.joinpath('slice-0').exists())
                # Restore the initial fixture without altering refs or the index.
                for name in ('pointer', 'run.sh', 'third.txt'):
                    (self.root / name).unlink(missing_ok=True)
                shutil.rmtree(self.root / 'new dir')
                self.write('second.txt', 'second\n')
                self.write('delete.txt', 'delete\n')

    def test_conflict_exact_paths_and_no_partial_apply(self):
        baseline = capture_anonymous_baseline(str(self.root))
        items = self.slices(baseline, 3)
        results = []
        for n, item in enumerate(items):
            target = Path(item.slice_dir)
            self.write('first.txt', 'conflict ' + str(n) + '\n', target)
            self.write('unique-' + str(n), 'unique\n', target)
            results.append(capture_slice_result(item))
        before = self.state()
        outcome = integrate_slices(baseline, results)
        self.assertFalse(outcome.ok)
        self.assertEqual(outcome.conflicts, ['first.txt'])
        self.assertEqual(outcome.conflicting_slice_id, 'slice-1')
        self.assertEqual(outcome.merged_files, [])
        self.assertEqual(before, self.state())
        self.assertFalse((self.root / 'unique-0').exists())
        self.assertEqual((self.root / 'first.txt').read_text(), 'first\n')

    def test_dependency_links_excluded_restored_and_cleanup_safe(self):
        for name in ('node_modules', '.venv'):
            self.write(name + '/precious.txt', 'dependency\n')
        baseline = capture_anonymous_baseline(str(self.root))
        items = self.slices(baseline, shared_readonly_dirs=('node_modules', '.venv'))
        for item in items:
            target = Path(item.slice_dir)
            self.assertEqual(item.symlinked_dirs, ('node_modules', '.venv'))
            self.assertTrue((target / 'node_modules').is_symlink())
            self.write('first.txt', 'same change\n', target)
            result = capture_slice_result(item)
            self.assertEqual(result.changed_files, ['first.txt'])
            self.assertTrue((target / 'node_modules').is_symlink())
            tree_paths = self.git('ls-tree', '-r', '--name-only', result.result_tree)
            self.assertNotIn(b'node_modules', tree_paths)
        cleanup_slices(baseline, items)
        cleanup_slices(baseline, items)  # Idempotent cleanup.
        for name in ('node_modules', '.venv'):
            self.assertEqual((self.root / name / 'precious.txt').read_text(), 'dependency\n')
        worktrees = self.git('worktree', 'list', '--porcelain').decode()
        self.assertEqual(worktrees.count('worktree '), 1)

    def test_dependency_links_restored_on_capture_failure(self):
        self.write('node_modules/keep', 'keep\n')
        baseline = capture_anonymous_baseline(str(self.root))
        item = self.slices(baseline, 1, shared_readonly_dirs=('node_modules',))[0]
        with mock.patch('tatai.core.orchestration.cow_worktree._temporary_index',
                        side_effect=RuntimeError('injected failure')):
            with self.assertRaisesRegex(RuntimeError, 'injected'):
                capture_slice_result(item)
        self.assertTrue((Path(item.slice_dir) / 'node_modules').is_symlink())

    def test_empty_result_noop_and_untrusted_changed_files(self):
        baseline = capture_anonymous_baseline(str(self.root))
        item = self.slices(baseline, 1)[0]
        result = capture_slice_result(item)
        self.assertEqual(result.changed_files, [])
        before = self.state()
        self.assertEqual(integrate_slices(baseline, [result]).merged_files, [])
        self.assertEqual(integrate_slices(baseline, []).merged_files, [])
        self.assertEqual(before, self.state())
        self.write('new.txt', 'new\n', Path(item.slice_dir))
        result = capture_slice_result(item)
        result.changed_files.clear()
        self.assertEqual(integrate_slices(baseline, [result]).merged_files, ['new.txt'])

    def test_slice_marker_is_admin_only_and_removed_with_checkout(self):
        baseline = capture_anonymous_baseline(str(self.root))
        before = self.state()
        item = self.slices(baseline, 1)[0]
        target = Path(item.slice_dir)
        marker = Path(item.git_dir) / COW_SLICE_MARKER
        self.assertEqual(marker.read_text(encoding='utf-8'), '1\n')
        self.assertFalse((target / COW_SLICE_MARKER).exists())
        self.assertFalse(is_ephemeral_cow_slice_path(str(target)))
        self.assertTrue(is_cow_slice_worktree(str(target)))
        self.assertEqual(self.git('status', '--porcelain', cwd=target), b'')
        result = capture_slice_result(item)
        self.assertEqual(result.result_tree, baseline.baseline_tree)
        self.assertEqual(result.changed_files, [])
        self.assertEqual(integrate_slices(baseline, [result]).merged_files, [])
        self.assertEqual(before, self.state())
        cleanup_slices(baseline, [item])
        self.assertFalse(marker.exists())
        self.assertFalse(target.exists())

    def test_ephemeral_slice_paths_in_readonly_sandbox_without_writable_temp(self):
        with mock.patch.object(tempfile, 'gettempdir', side_effect=FileNotFoundError(
            'No usable temporary directory found',
        )), mock.patch.dict(os.environ, {'TMPDIR': '/sandbox/readonly-temp'}):
            for path in (
                '/private/var/folders/ab/session/T/tower-dag-cow-abc/slice-0/x.py',
                '/sandbox/readonly-temp/tower-parallel-xyz/slice-1/y.py',
                '/tmp/tower-dag-cow-abc/slice-0/x.py',
            ):
                with self.subTest(path=path):
                    self.assertTrue(is_ephemeral_cow_slice_path(path))
            for path in ('/Users/me/project/x.py', '/sandbox/readonly-temp/project/y.py',
                         '/Users/me/tower-parallel-xyz/slice-1/y.py'):
                with self.subTest(path=path):
                    self.assertFalse(is_ephemeral_cow_slice_path(path))

    def test_ephemeral_slice_paths_require_temp_ancestor_and_immediate_slice(self):
        roots = [tempfile.gettempdir(), os.path.realpath(tempfile.gettempdir()),
                 '/tmp', '/private/tmp', '/var/tmp', '/private/var/tmp',
                 '/var/folders/ab/session/T', '/private/var/folders/ab/session/T']
        for root in roots:
            for prefix in ('tower-dag-cow-', 'tower-parallel-'):
                base = root + '/' + prefix + 'run/slice-0'
                for suffix in ('', '/src/real.py', ' (已删除/还原)', '/gone.py (已删除/还原)'):
                    with self.subTest(path=base + suffix):
                        self.assertTrue(is_ephemeral_cow_slice_path(base + suffix))
                        self.assertTrue(is_cow_slice_worktree(base + suffix))
        for path in ('', 'tower-dag-cow-run/slice-0/a.py',
                     '/Users/me/tower-dag-cow-run/slice-0/a.py',
                     '/tmp/user/tower-dag-cow-run/slice-0/a.py',
                     '/tmp/tower-dag-cow-/slice-0', '/tmp/tower-parallel-run/slice-',
                     '/tmp/tower-dag-cow-run/other/slice-0',
                     '/tmp/tower-dag-cow-run', '/tmp/normal/slice-0',
                     '/var/folders/ab/session/not-T/tower-dag-cow-run/slice-0'):
            with self.subTest(path=path):
                self.assertFalse(is_ephemeral_cow_slice_path(path))

    def test_marker_relative_gitdir_and_malformed_git_files(self):
        root = Path(self.temp.name) / 'plain-checkout'
        root.mkdir()
        admin = root.parent / 'admin'
        admin.mkdir()
        (admin / COW_SLICE_MARKER).write_text('1\n')
        (root / '.git').write_text('gitdir: ../admin\n')
        self.assertTrue(is_cow_slice_worktree(str(root)))
        for content in ('not a gitdir\n', 'gitdir: \n', 'gitdir: missing\n',
                        'gitdir: bad\x00path\n'):
            (root / '.git').write_text(content)
            self.assertFalse(is_cow_slice_worktree(str(root)))
        (root / '.git').write_bytes(b'\xff')
        self.assertFalse(is_cow_slice_worktree(str(root)))

    def test_empty_repo_and_nested_workspace_detection(self):
        empty = Path(self.temp.name) / 'empty'
        empty.mkdir()
        self.git('init', '-q', cwd=empty)
        self.write('new.txt', 'new\n', empty)
        before = self.git('status', '--porcelain=v1', '-z', cwd=empty)
        baseline = capture_anonymous_baseline(str(empty))
        self.assertEqual(baseline.head_sha, '')
        self.assertEqual(before, self.git('status', '--porcelain=v1', '-z', cwd=empty))
        self.assertFalse((empty / '.git/index').exists())
        item = spawn_isolated_slice(baseline, slices_root=str(self.slices_root), slice_id='empty')
        self.addCleanup(cleanup_slices, baseline, [item])
        self.assertEqual((Path(item.slice_dir) / 'new.txt').read_text(), 'new\n')
        nested = self.root / 'nested'
        nested.mkdir()
        self.assertEqual(is_git_workspace(str(nested)), (True, str(self.root.resolve())))

    def test_non_git_fallback_and_single_writer_fast_path(self):
        plain = Path(self.temp.name) / 'plain'
        plain.mkdir()
        self.assertEqual(is_git_workspace(str(plain)), (False, ''))
        self.assertEqual(is_git_workspace(str(plain / 'missing')), (False, ''))
        self.assertEqual(plan_write_execution(str(plain), 2)['mode'], 'serial_path_lock')
        for count in (0, 1):
            self.assertEqual(plan_write_execution(str(plain), count)['mode'], 'shared_main')
        self.assertEqual(plan_write_execution(str(self.root), 3)['mode'], 'cow_isolated_slices')
        with self.assertRaises(ValueError):
            capture_anonymous_baseline(str(plain))

    def test_reject_unsafe_slice_and_dependency_paths(self):
        baseline = capture_anonymous_baseline(str(self.root))
        for slice_id in ('../repo', '/tmp/bad', '..', '', 'a/b'):
            with self.assertRaises(ValueError):
                spawn_isolated_slice(baseline, slices_root=str(self.slices_root),
                                     slice_id=slice_id)
        with self.assertRaises(ValueError):
            spawn_isolated_slice(baseline, slices_root=str(self.root / 'slices'), slice_id='x')
        with self.assertRaises(ValueError):
            spawn_isolated_slice(baseline, slices_root=str(self.slices_root), slice_id='bad',
                                 shared_readonly_dirs=('../escape',))
        self.assertFalse((self.slices_root / 'bad').exists())

    def test_mode_only_changes_and_file_directory_transitions(self):
        self.write('script', '#!/bin/sh\n')
        self.write('becomes-dir', 'file\n')
        self.write('becomes-file/old', 'old\n')
        baseline = capture_anonymous_baseline(str(self.root))
        item = self.slices(baseline, 1)[0]
        target = Path(item.slice_dir)
        (target / 'script').chmod(0o755)
        (target / 'becomes-dir').unlink()
        self.write('becomes-dir/new', 'new\n', target)
        (target / 'becomes-file/old').unlink()
        (target / 'becomes-file').rmdir()
        self.write('becomes-file', 'file\n', target)
        result = capture_slice_result(item)
        before = self.state()
        outcome = integrate_slices(baseline, [result])
        self.assertTrue(outcome.ok)
        self.assertEqual((self.root / 'script').stat().st_mode & 0o777, 0o755)
        self.assertEqual((self.root / 'becomes-dir/new').read_text(), 'new\n')
        self.assertEqual((self.root / 'becomes-file').read_text(), 'file\n')
        self.assertEqual(before[:2], self.state()[:2])

    def test_delete_modify_conflict_with_unusual_filename(self):
        name = 'odd \tname\n.txt'
        self.write(name, 'base\n')
        baseline = capture_anonymous_baseline(str(self.root))
        items = self.slices(baseline)
        self.write(name, 'changed\n', Path(items[0].slice_dir))
        (Path(items[1].slice_dir) / name).unlink()
        results = [capture_slice_result(item) for item in items]
        before = self.state()
        outcome = integrate_slices(baseline, results)
        self.assertFalse(outcome.ok)
        self.assertEqual(outcome.conflicts, [name])
        self.assertEqual(outcome.conflicting_slice_id, 'slice-1')
        self.assertEqual(before, self.state())
        self.assertEqual((self.root / name).read_text(), 'base\n')

    def test_committed_slice_captures_integrates_and_cleans(self):
        baseline = capture_anonymous_baseline(str(self.root))
        items = self.slices(baseline)
        for n, item in enumerate(items):
            target = Path(item.slice_dir)
            self.write('committed-' + str(n), 'committed\n', target)
            self.git('add', '-A', cwd=target)
            self.git('-c', 'user.name=Worker', '-c', 'user.email=worker@localhost',
                     'commit', '-qm', 'worker result', cwd=target)
            self.assertNotEqual(self.git('rev-parse', 'HEAD', cwd=target).decode().strip(),
                                baseline.baseline_commit)
            self.assertTrue(Path(item.git_dir).is_dir())
        results = [capture_slice_result(item) for item in items]
        self.assertTrue(integrate_slices(baseline, results).ok)
        cleanup_slices(baseline, items)
        self.assertFalse(self.slices_root.exists())
        self.assertEqual(self.git('worktree', 'list', '--porcelain').count(b'worktree '), 1)

    def test_cleanup_continues_after_invalid_target_and_prunes(self):
        baseline = capture_anonymous_baseline(str(self.root))
        items = self.slices(baseline)
        other = Path(self.temp.name) / 'other-repo'
        other.mkdir()
        self.git('init', '-q', cwd=other)
        invalid = IsolatedSlice('invalid', str(other), str(self.root), baseline.baseline_commit)
        with self.assertRaisesRegex(RuntimeError, 'invalid'):
            cleanup_slices(baseline, [invalid] + items)
        self.assertTrue(other.is_dir())
        self.assertFalse(self.slices_root.exists())
        self.assertEqual(self.git('worktree', 'list', '--porcelain').count(b'worktree '), 1)

    def test_symlink_parent_refuses_external_write(self):
        baseline = capture_anonymous_baseline(str(self.root))
        item = self.slices(baseline, 1)[0]
        self.write('folder/file', 'worker\n', Path(item.slice_dir))
        result = capture_slice_result(item)
        outside = Path(self.temp.name) / 'outside'
        outside.mkdir()
        (self.root / 'folder').symlink_to(outside, target_is_directory=True)
        with self.assertRaises(ValueError):
            integrate_slices(baseline, [result])
        self.assertFalse((outside / 'file').exists())
        self.assertEqual((self.root / 'first.txt').read_text(), 'first\n')


if __name__ == '__main__':
    unittest.main()
