"""Exercise step attribution with disposable repositories and linked worktrees."""

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

from tatai import paths
from tatai.core import step_state_sensor as sensor
from tatai.core import convergence_guard
from tatai.core.orchestration import cow_worktree


EMPTY_DIFF = {'committed_files': [], 'external_worktree_files': [], 'commit_deltas': []}


class StepStateSensorTests(unittest.TestCase):
    def setUp(self):
        fixture = tempfile.TemporaryDirectory(
            prefix='tower-step-state-sensor-',
        )
        self.addCleanup(fixture.cleanup)
        self.root = Path(fixture.name).resolve()
        self.home = self.root / 'home'
        self.data = self.root / 'data'
        env = patch.dict(os.environ, {
            'GIT_CONFIG_GLOBAL': os.devnull,
            'GIT_CONFIG_NOSYSTEM': '1',
            'GIT_CEILING_DIRECTORIES': str(self.root),
            'HOME': str(self.home),
        })
        env.start()
        self.addCleanup(env.stop)
        data = patch.object(paths, 'DATA_DIR', self.data)
        data.start()
        self.addCleanup(data.stop)
        self.repo = self.init_repo('primary')
        self.write(self.repo, 'base.txt', 'base')
        self.initial = self.commit(self.repo)

    def git(self, cwd, *args, env=None):
        return subprocess.run(
            ['git', '-C', str(cwd), *args], check=True, capture_output=True,
            env={**os.environ, **(env or {})},
        ).stdout

    def init_repo(self, name):
        repo = self.root / name
        repo.mkdir()
        self.git(repo, 'init', '-b', 'main')
        self.git(repo, 'config', 'user.name', 'Tower Tests')
        self.git(repo, 'config', 'user.email', 'tower@example.test')
        return repo

    def write(self, worktree, name, content='changed'):
        target = worktree / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding='utf-8')
        return target

    def commit(self, worktree, *options, timestamp=None):
        self.git(worktree, 'add', '-A')
        env = {'GIT_COMMITTER_DATE': f'{timestamp} +0000'} if timestamp is not None else None
        self.git(worktree, 'commit', '-m', 'fixture change', *options, env=env)
        return self.git(worktree, 'rev-parse', 'HEAD').decode().strip()

    def worktree(self, path, *, base='HEAD'):
        self.git(self.repo, 'worktree', 'add', '--detach', str(path), base)
        return path

    def test_internal_slices_never_attributed_even_when_explicitly_named(self):
        normal = self.worktree(self.root / 'user-linked')
        baseline = cow_worktree.capture_anonymous_baseline(str(self.repo))
        for kind in ('marked-custom', 'tower-dag-cow-', 'tower-parallel-'):
            for created_during_step in (False, True):
                with self.subTest(kind=kind, created_during_step=created_during_step):
                    if kind == 'marked-custom':
                        slices_root = self.root / ('custom-' + str(created_during_step))
                    else:
                        temp = tempfile.TemporaryDirectory(prefix=kind)
                        self.addCleanup(temp.cleanup)
                        slices_root = Path(temp.name).resolve()
                    target = slices_root / 'slice-0'
                    inputs = dict(instruction_text=f'检查 {target}', scope_paths=[str(target)])
                    if created_during_step:
                        before = sensor.capture_step_repo_state(self.repo, **inputs)
                    item = cow_worktree.spawn_isolated_slice(
                        baseline, slices_root=str(slices_root), slice_id='slice-0')
                    self.addCleanup(cow_worktree.cleanup_slices, baseline, [item])
                    if kind != 'marked-custom':
                        (Path(item.git_dir) / cow_worktree.COW_SLICE_MARKER).unlink()
                    self.write(target, 'prior-dirty.txt', 'before')
                    if not created_during_step:
                        before = sensor.capture_step_repo_state(self.repo, **inputs)
                    self.assertNotIn(str(target), before['linked_worktrees'])
                    self.assertNotIn(str(target), before['explicit_worktrees'])
                    self.write(target, 'foreign-commit.txt')
                    sha = self.commit(target)
                    self.write(target, 'foreign-dirty.txt')
                    self.write(normal, 'user-dirty.txt', kind + str(created_during_step))
                    after, registered = sensor._take_snapshot(
                        self.repo, [str(target)], [str(target), sha])
                    self.assertNotIn(str(target), after['linked_worktrees'])
                    self.assertEqual(registered[str(target)], sha)
                    self.assertIn(str(normal), after['linked_worktrees'])
                    changes = sensor.diff_step_repo_state(
                        self.repo, before, **inputs,
                        clean_reply=f'在 {target} 已提交 {sha} ({sha[:12]})',
                        step_started_at=time.time() - 1)
                    self.assertEqual(changes, {
                        **EMPTY_DIFF,
                        'external_worktree_files': [str(normal / 'user-dirty.txt')],
                    })
                    # Explicit trajectory edit exclusions must not re-admit a slice.
                    self.assertEqual(sensor.diff_step_repo_state(
                        self.repo, before, **inputs, clean_reply=sha,
                        step_started_at=time.time() - 1, excluded_worktrees=[str(target)],
                        trajectory={'mode': 'shell_or_unknown',
                                    'external_edited_paths': [str(target / 'foreign-dirty.txt')]}
                    ), changes)
                    cow_worktree.cleanup_slices(baseline, [item])

    def test_persisted_slice_pollution_is_filtered_before_convergence(self):
        polluted = [
            '/private/var/folders/q1/history/T/tower-dag-cow-old/slice-0/src/a.py',
            '/var/folders/q1/history/T/tower-parallel-old/slice-1/gone.py (已删除/还原)',
            '/tmp/tower-dag-cow-old/slice-2',
            '/private/tmp/tower-parallel-old/slice-3/fetched.md',
        ]
        real = ['src/real.py', str(self.root / 'external' / 'real.txt'),
                '/Users/person/tower-dag-cow-user/slice-0/real.py']
        result = {
            'changed_files': [real[0], polluted[0]],
            'external_changed_files': [*polluted[1:], *real[1:]],
            'reply_meta': {'tracked_doc_fetch_paths': polluted,
                           'scoped_changed_files': [real[0], polluted[0]]},
            'commit_deltas': [{'sha': 'abc', 'worktree': '/tmp/tower-dag-cow-old/slice-4',
                               'files': ['committed.py']}],
        }
        for scoped in (False, True):
            self.assertEqual(convergence_guard.step_changed_files(result, scoped=scoped), real)
        self.assertEqual(convergence_guard._without_ephemeral_doc_fetch_changes(
            [*polluted, *real], tracked=polluted), real)
        nested_meta = {'reply_meta': {**result['reply_meta'],
                                     'changed_files': result['changed_files'],
                                     'external_changed_files': result['external_changed_files'],
                                     'commit_deltas': result['commit_deltas']}}
        self.assertEqual(convergence_guard.step_changed_files(nested_meta), real)

    def test_clean_checkout_after_commit_reports_all_new_commit_files(self):
        before = sensor.capture_step_repo_state(self.repo)
        self.assertEqual(before, {
            'is_git': True, 'repo_root': str(self.repo), 'head_sha': self.initial,
            'linked_worktrees': {}, 'explicit_worktrees': set(),
        })
        self.write(self.repo, '带 空格\n名称.txt')
        first = self.commit(self.repo)
        self.write(self.repo, 'another.txt')
        second = self.commit(self.repo)
        self.assertEqual(self.git(self.repo, 'status', '--porcelain'), b'')

        changes = sensor.diff_step_repo_state(self.repo, before)

        self.assertCountEqual(changes['committed_files'], ['带 空格\n名称.txt', 'another.txt'])
        self.assertEqual(changes['commit_deltas'], [
            {'sha': second, 'files': ['another.txt'], 'worktree': None},
            {'sha': first, 'files': ['带 空格\n名称.txt'], 'worktree': None},
        ])
        self.assertEqual(changes['external_worktree_files'], [])

    def test_first_commit_on_unborn_head(self):
        unborn = self.init_repo('unborn')
        before = sensor.capture_step_repo_state(unborn)
        self.assertTrue(before['is_git'])
        self.assertEqual(before['head_sha'], '')
        self.write(unborn, 'first.txt')
        sha = self.commit(unborn)
        self.assertEqual(sensor.diff_step_repo_state(unborn, before), {
            **EMPTY_DIFF, 'committed_files': ['first.txt'],
            'commit_deltas': [{'sha': sha, 'files': ['first.txt'], 'worktree': None}],
        })

    def test_amend_measures_the_change_against_the_previous_head(self):
        before = sensor.capture_step_repo_state(self.repo)
        self.write(self.repo, 'amend.txt')
        sha = self.commit(self.repo, '--amend')
        self.assertEqual(sensor.diff_step_repo_state(self.repo, before), {
            **EMPTY_DIFF, 'committed_files': ['amend.txt'],
            'commit_deltas': [{'sha': sha, 'files': ['amend.txt'], 'worktree': None}],
        })

    def test_prior_dirty_file_committed_during_step_replaces_removal_marker(self):
        self.write(self.repo, 'base.txt')
        before = sensor.capture_step_repo_state(self.repo)
        self.commit(self.repo)
        changes = sensor.diff_step_repo_state(self.repo, before)

        self.assertEqual(sensor.merge_raw_diff_with_commits(
            ['base.txt (已删除/还原)', 'really-deleted.txt (已删除/还原)', 'base.txt'],
            changes['committed_files'],
        ), ['base.txt', 'really-deleted.txt (已删除/还原)'])

    def test_new_temporary_worktree_uses_its_branch_point(self):
        self.write(self.repo, 'main-only.txt')
        self.commit(self.repo)
        before = sensor.capture_step_repo_state(self.repo)
        linked = self.worktree(self.root / 'temporary worktree', base=self.initial)
        self.assertEqual(sensor.diff_step_repo_state(self.repo, before), EMPTY_DIFF)
        changed = self.write(linked, 'temporary.txt')
        sha = self.commit(linked)

        self.assertEqual(sensor.diff_step_repo_state(self.repo, before), {
            **EMPTY_DIFF, 'external_worktree_files': [str(changed)],
            'commit_deltas': [{'sha': sha, 'files': ['temporary.txt'], 'worktree': str(linked)}],
        })

    def test_existing_worktree_commit_and_dirty_changes_are_separate_from_local_paths(self):
        linked = self.worktree(self.root / 'existing')
        committed = self.write(linked, 'base.txt')
        restored = self.write(linked, 'restored.txt')
        untouched = self.write(linked, 'untouched.txt')
        dirty = self.write(linked, 'dirty.txt', 'before the step')
        before = sensor.capture_step_repo_state(self.repo)
        self.assertEqual(before['linked_worktrees'][str(linked)]['head'], self.initial)
        self.assertIn('dirty.txt', before['linked_worktrees'][str(linked)]['dirty'])

        restored.unlink()
        self.git(linked, 'add', 'base.txt')
        self.git(linked, 'commit', '-m', 'only the tracked file')
        sha = self.git(linked, 'rev-parse', 'HEAD').decode().strip()
        self.write(linked, 'dirty.txt', 'changed during the step')
        new = self.write(linked, 'new.txt')
        changes = sensor.diff_step_repo_state(self.repo, before)

        self.assertCountEqual(changes['external_worktree_files'], [
            str(committed), str(dirty), str(new), f'{restored} (已删除/还原)',
        ])
        self.assertNotIn(str(untouched), changes['external_worktree_files'])
        self.assertEqual(changes['committed_files'], [])
        self.assertEqual(changes['commit_deltas'], [
            {'sha': sha, 'files': ['base.txt'], 'worktree': str(linked)},
        ])

    def test_removed_worktree_commit_recovered_from_abbreviated_sha(self):
        before = sensor.capture_step_repo_state(self.repo)
        started = time.time()
        linked = self.worktree(self.root / 'temporary')
        self.write(linked, 'recovered.txt')
        sha = self.commit(linked, timestamp=int(started) - 5)
        self.git(self.repo, 'worktree', 'remove', str(linked))
        self.assertFalse(linked.exists())
        self.assertEqual(self.git(self.repo, 'cat-file', '-t', sha), b'commit\n')

        changes = sensor.diff_step_repo_state(
            self.repo, before, clean_reply=f'提交 `{sha[:12]}`，完整 SHA {sha}。', step_started_at=started,
        )
        self.assertEqual(changes, {
            **EMPTY_DIFF, 'committed_files': ['recovered.txt'],
            'commit_deltas': [{'sha': sha, 'files': ['recovered.txt'], 'worktree': None}],
        })

    def test_removed_worktree_rejects_old_missing_and_noncommit_objects(self):
        before = sensor.capture_step_repo_state(self.repo)
        started = time.time()
        linked = self.worktree(self.root / 'temporary')
        self.write(linked, 'old.txt')
        stale = self.commit(linked, timestamp=int(started) - 6)
        blob = self.git(linked, 'rev-parse', 'HEAD:old.txt').decode().strip()
        self.git(self.repo, 'worktree', 'remove', str(linked))

        self.assertEqual(sensor.diff_step_repo_state(
            self.repo, before, clean_reply=f'`{stale}` {blob} deadbeef {self.initial}',
            step_started_at=started,
        ), EMPTY_DIFF)

    def test_removed_worktree_sha_can_come_from_other_step_inputs(self):
        before = sensor.capture_step_repo_state(self.repo)
        started = time.time()
        for source in ('instruction_text', 'scope_paths', 'trajectory'):
            with self.subTest(source=source):
                path = self.root / source
                linked = self.worktree(path)
                self.write(linked, f'{source}.txt')
                sha = self.commit(linked)
                self.git(self.repo, 'worktree', 'remove', str(linked))
                options = {
                    'instruction_text': f'核对 {sha}',
                    'scope_paths': [sha[:12]],
                    'trajectory': {'mode': 'shell_or_unknown', 'command': f'git show {sha}'},
                }
                changes = sensor.diff_step_repo_state(
                    self.repo, before, step_started_at=started, **{source: options[source]},
                )
                self.assertEqual(changes['committed_files'], [f'{source}.txt'])

    def test_managed_siblings_are_excluded_even_if_foreign_sha_is_in_reply(self):
        managed = [
            self.data / 'worktrees' / 'foreign',
            self.home / 'Library/Application Support/Tower/worktrees' / 'foreign',
            self.home / '.codex/session-board-ui/worktrees' / 'foreign',
        ]
        siblings = [self.worktree(path) for path in managed]
        before = sensor.capture_step_repo_state(self.repo)
        self.assertEqual(before['linked_worktrees'], {})
        started = time.time()
        shas = []
        for sibling in siblings:
            self.write(sibling, 'foreign.txt')
            shas.append(self.commit(sibling))
            self.write(sibling, 'foreign-dirty.txt')
        self.assertEqual(sensor.diff_step_repo_state(
            self.repo, before, step_started_at=started, clean_reply=' '.join(shas),
        ), EMPTY_DIFF)

    def test_managed_cwd_is_observed_and_an_explicit_sibling_is_admitted(self):
        managed = self.data / 'worktrees'
        current = self.worktree(managed / 'current')
        explicit = self.worktree(managed / 'wanted space')
        excluded = self.worktree(managed / 'wanted space-extra')
        nested = current / 'nested'
        nested.mkdir()
        alias = self.root / 'explicit-alias'
        alias.symlink_to(explicit, target_is_directory=True)
        scope = [str(alias / 'explicit.txt')]
        before = sensor.capture_step_repo_state(nested, scope_paths=scope)
        self.assertEqual(before['repo_root'], str(current))
        self.assertEqual(before['explicit_worktrees'], {str(explicit)})
        self.assertNotIn(str(excluded), before['linked_worktrees'])

        self.write(current, 'current.txt')
        self.commit(current)
        changed = self.write(explicit, 'explicit.txt')
        self.commit(explicit)
        self.write(excluded, 'excluded.txt')
        self.commit(excluded)
        changes = sensor.diff_step_repo_state(nested, before)
        self.assertEqual(changes['committed_files'], ['current.txt'])
        self.assertEqual(changes['external_worktree_files'], [str(changed)])

    def test_excluded_main_ignores_path_mentions_dirty_changes_and_referenced_commits(self):
        current = self.worktree(self.data / 'worktrees' / 'current')
        alias = self.root / 'main-alias'
        alias.symlink_to(self.repo, target_is_directory=True)
        exclusion = (alias,)
        instruction = f'仅查日志，禁止触碰主仓 `{self.repo}`。'
        legacy = sensor.capture_step_repo_state(current, instruction_text=instruction)
        self.assertIn(str(self.repo), legacy['linked_worktrees'])
        before = sensor.capture_step_repo_state(current, instruction_text=instruction, excluded_worktrees=exclusion)
        self.assertEqual(before['linked_worktrees'], {})
        self.assertEqual(before['explicit_worktrees'], set())
        started = time.time()
        self.write(self.repo, 'concurrent-a.py')
        self.write(self.repo, 'concurrent-b.py')
        sha = self.commit(self.repo)
        self.write(self.repo, 'base.txt', 'concurrent dirty edit')
        self.write(self.repo, 'concurrent-dirty.py')
        reply = f'只读查证主仓 `{self.repo}` 当前提交 {sha[:12]}。'

        for baseline in (before, legacy):
            with self.subTest(legacy=baseline is legacy):
                self.assertEqual(sensor.diff_step_repo_state(
                    current, baseline, instruction_text=instruction, clean_reply=reply,
                    trajectory={'mode': 'shell_or_unknown', 'command': f'git -C "{self.repo}" show {sha}'},
                    step_started_at=started, excluded_worktrees=exclusion,
                ), EMPTY_DIFF)

    def test_excluded_main_admits_only_traced_files_in_dirty_changes_and_commits(self):
        current = self.worktree(self.data / 'worktrees' / 'current')
        exclusions = (self.repo,)
        before = sensor.capture_step_repo_state(current, excluded_worktrees=exclusions)
        started = time.time()
        traced_commit_file = self.write(self.repo, 'edited-and-committed.py')
        self.write(self.repo, 'someone-elses-commit.py')
        sha = self.commit(self.repo)
        traced_dirty = self.write(self.repo, 'edited.py')
        self.write(self.repo, 'someone-elses-dirty.py')
        sibling_prefix = self.root / f'{self.repo.name}-different'

        self.assertEqual(sensor.diff_step_repo_state(
            current, before, clean_reply=sha, step_started_at=started, excluded_worktrees=exclusions,
            trajectory={'mode': 'explicit_edits', 'external_edited_paths': [str(sibling_prefix / 'other.py')]},
        ), EMPTY_DIFF)
        changes = sensor.diff_step_repo_state(
            current, before, clean_reply=sha, step_started_at=started, excluded_worktrees=exclusions,
            trajectory={'mode': 'explicit_edits', 'external_edited_paths': [traced_commit_file, str(traced_dirty)]},
        )
        self.assertCountEqual(changes['external_worktree_files'], [str(traced_commit_file), str(traced_dirty)])
        self.assertEqual(changes['committed_files'], [])
        self.assertEqual(changes['commit_deltas'], [
            {'sha': sha, 'files': [traced_commit_file.name], 'worktree': str(self.repo)},
        ])

    def test_original_excluded_head_stays_known_after_branch_moves_away(self):
        current = self.worktree(self.data / 'worktrees' / 'current')
        self.write(self.repo, 'prior-main.py')
        prior_main = self.commit(self.repo)
        exclusions = (self.repo,)
        before = sensor.capture_step_repo_state(current, excluded_worktrees=exclusions)
        started = time.time()
        self.git(self.repo, 'reset', '--soft', self.initial)

        self.assertEqual(sensor.diff_step_repo_state(
            current, before, clean_reply=f'日志引用了主仓旧 HEAD {prior_main}',
            step_started_at=started, excluded_worktrees=exclusions,
        ), EMPTY_DIFF)

    def test_instruction_reply_and_trajectory_can_name_worktrees(self):
        managed = self.home / 'Library/Application Support/Tower/worktrees'
        named = self.worktree(managed / 'chosen checkout')
        foreign = self.worktree(managed / 'chosen checkout-extra')
        instruction = f'执行路径为 {named}/base.txt，处理变更。'
        snapshot = sensor.capture_step_repo_state(self.repo, instruction_text=instruction)
        self.assertEqual(snapshot['explicit_worktrees'], {str(named)})
        self.assertNotIn(str(foreign), snapshot['linked_worktrees'])

        before = sensor.capture_step_repo_state(self.repo)
        started = time.time()
        changed = self.write(named, 'named.txt')
        sha = self.commit(named)
        dirty = self.write(named, 'dirty.txt')
        self.write(foreign, 'foreign.txt')
        self.commit(foreign)

        for source in (
            {'clean_reply': f'在 `~/Library/Application Support/Tower/worktrees/{named.name}` 提交 {sha}。'},
            {'trajectory': {'mode': 'explicit_edits', 'external_edited_paths': [str(dirty)]}},
        ):
            with self.subTest(source=source):
                changes = sensor.diff_step_repo_state(self.repo, before, step_started_at=started, **source)
                self.assertCountEqual(changes['external_worktree_files'], [str(changed), str(dirty)])
                self.assertEqual(changes['commit_deltas'], [
                    {'sha': sha, 'files': ['named.txt'], 'worktree': str(named)},
                ])

    def test_worktree_snapshot_cap_prioritizes_explicit_checkout(self):
        for index in range(12):
            self.worktree(self.root / f'checkout-{index:02d}')
        priority = self.worktree(self.root / 'z-checkout')
        before = sensor.capture_step_repo_state(self.repo, scope_paths=[str(priority)])
        self.assertEqual(len(before['linked_worktrees']), 12)
        self.assertIn(str(priority), before['linked_worktrees'])
        self.assertEqual(before['explicit_worktrees'], {str(priority)})

    def test_managed_paths_with_a_common_prefix_need_an_exact_mention(self):
        managed = self.data / 'worktrees'
        base = self.worktree(managed / 'worker')
        named = self.worktree(managed / 'worker extra')
        unicode = self.worktree(managed / 'worker其他')
        for instruction in (
            f'检查 {named}/base.txt',
            f'检查 "{named}/base.txt"',
            f'检查 {named}/base.txt，另外确认 {managed}。',
        ):
            with self.subTest(instruction=instruction):
                before = sensor.capture_step_repo_state(self.repo, instruction_text=instruction)
                self.assertEqual(before['explicit_worktrees'], {str(named)})
                self.assertNotIn(str(base), before['linked_worktrees'])
                self.assertNotIn(str(unicode), before['linked_worktrees'])
        before = sensor.capture_step_repo_state(self.repo, instruction_text=f'检查 {unicode}/base.txt')
        self.assertEqual(before['explicit_worktrees'], {str(unicode)})

    def test_commit_receipts_are_bounded_without_truncating_step_file_truth(self):
        before = sensor.capture_step_repo_state(self.repo)
        started = time.time()
        linked = self.worktree(self.root / 'temporary')
        self.write(linked, 'orphan.txt')
        orphan = self.commit(linked)
        self.git(self.repo, 'worktree', 'remove', str(linked))
        for index in range(9):
            self.write(self.repo, f'commit-{index}.txt')
            if index == 8:
                for number in range(21):
                    self.write(self.repo, f'many-files/{number:02d}.txt')
            latest = self.commit(self.repo)
        changes = sensor.diff_step_repo_state(
            self.repo, before, clean_reply=orphan, step_started_at=started,
        )
        self.assertEqual(len(changes['committed_files']), 31)
        self.assertIn('orphan.txt', changes['committed_files'])
        self.assertEqual(len(changes['commit_deltas']), 8)
        self.assertEqual(changes['commit_deltas'][0]['sha'], latest)
        self.assertEqual(len(changes['commit_deltas'][0]['files']), 20)

    def test_ephemeral_doc_fetch_files_are_ignored_in_dirty_and_committed_paths(self):
        linked = self.worktree(self.root / 'doc-checkout')
        before = sensor.capture_step_repo_state(self.repo)
        noise = 'notes/Doc-Fetch-Resources/temp.png'
        self.write(linked, noise)
        self.assertEqual(sensor.diff_step_repo_state(self.repo, before), EMPTY_DIFF)
        self.commit(linked)
        self.write(self.repo, noise)
        self.commit(self.repo)
        self.assertEqual(sensor.diff_step_repo_state(self.repo, before), EMPTY_DIFF)
        self.assertEqual(sensor.merge_raw_diff_with_commits([noise], [noise]), [])

    def test_read_only_trace_skips_git_even_if_cwd_and_sibling_both_commit(self):
        linked = self.worktree(self.root / 'concurrent')
        before = sensor.capture_step_repo_state(self.repo)
        self.write(self.repo, 'concurrent-main.txt')
        self.commit(self.repo)
        self.write(linked, 'concurrent-linked.txt')
        self.commit(linked)
        with patch.object(sensor, '_git', side_effect=AssertionError('read-only step queried Git')):
            self.assertEqual(sensor.diff_step_repo_state(
                self.repo, before, trajectory={'mode': 'none'},
            ), EMPTY_DIFF)

    def test_non_git_and_git_timeout_degrade_without_observing_changes(self):
        plain = self.root / 'plain'
        plain.mkdir()
        non_git = {
            'is_git': False, 'repo_root': '', 'head_sha': '',
            'linked_worktrees': {}, 'explicit_worktrees': set(),
        }
        self.assertEqual(sensor.capture_step_repo_state(plain), non_git)
        self.assertEqual(sensor.capture_step_repo_state(self.root / 'missing'), non_git)
        self.assertEqual(sensor.diff_step_repo_state(plain, non_git), EMPTY_DIFF)
        before = sensor.capture_step_repo_state(self.repo)
        with patch.object(sensor.subprocess, 'run', side_effect=subprocess.TimeoutExpired('git', 1.5)):
            self.assertEqual(sensor.capture_step_repo_state(self.repo), non_git)
            self.assertEqual(sensor.diff_step_repo_state(self.repo, before), EMPTY_DIFF)

    def test_all_sensor_git_calls_disable_optional_locks_and_bound_time(self):
        linked = self.worktree(self.root / 'existing')
        git_dir = Path(os.fsdecode(self.git(linked, 'rev-parse', '--absolute-git-dir')).strip())
        index = git_dir / 'index'
        before_index = (index.read_bytes(), index.stat().st_mtime_ns)
        started = time.time()
        with patch.object(sensor.subprocess, 'run', wraps=subprocess.run) as calls:
            before = sensor.capture_step_repo_state(self.repo)
            self.write(linked, 'dirty.txt')
            changes = sensor.diff_step_repo_state(
                self.repo, before, clean_reply='deadbeef', step_started_at=started,
            )
        self.assertEqual(changes['external_worktree_files'], [str(linked / 'dirty.txt')])
        self.assertTrue(calls.call_args_list)
        for call in calls.call_args_list:
            self.assertIn('--no-optional-locks', call.args[0])
            self.assertLessEqual(call.kwargs['timeout'], 1.5)
        self.assertEqual((index.read_bytes(), index.stat().st_mtime_ns), before_index)
