"""Sessions in one folder share one project group, whichever host runs them."""
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import project_groups


class ProjectGroupsTest(unittest.TestCase):
    def setUp(self):
        project_groups._git_root.cache_clear()
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name).resolve()

    def tearDown(self):
        self.tmp.cleanup()
        project_groups._git_root.cache_clear()

    def folder(self, relative):
        path = self.base / relative
        path.mkdir(parents=True, exist_ok=True)
        return str(path)

    def test_codex_project_name_covers_claude_sessions_in_same_and_sub_folders(self):
        root = self.folder('MoneyManager')  # not a git repository
        ios = self.folder('MoneyManager/ios')
        tasks = [
            {'session_id': 'c1', 'provider': 'codex', 'cwd': root, 'project_name': '记账'},
            {'session_id': 'a1', 'provider': 'claude', 'cwd': root, 'project_name': 'MoneyManager'},
            {'session_id': 'a2', 'provider': 'claude', 'cwd': ios, 'project_name': 'ios'},
        ]
        project_groups.apply(tasks, {root: '记账'})
        self.assertEqual({t['project_name'] for t in tasks}, {'记账'})
        self.assertEqual({t['project_root'] for t in tasks}, {root})

    def test_codex_session_assignment_names_folder_without_app_config(self):
        root = self.folder('jofun-eat')
        tasks = [
            {'session_id': 'a1', 'provider': 'claude', 'cwd': root, 'project_name': 'jofun-eat'},
            {'session_id': 'c1', 'provider': 'codex', 'cwd': root, 'project_name': 'eat'},
        ]
        project_groups.apply(tasks)
        self.assertEqual([t['project_name'] for t in tasks], ['eat', 'eat'])

    def test_git_subfolder_and_worktree_join_main_checkout(self):
        repo = self.folder('hotspot-web-factory')
        (Path(repo) / '.git' / 'worktrees' / 'adsense').mkdir(parents=True)
        sub = self.folder('hotspot-web-factory/docs/indexing-requests')
        worktree = self.folder('worktrees/adsense/hotspot-web-factory')
        (Path(worktree) / '.git').write_text(f'gitdir: {repo}/.git/worktrees/adsense\n')
        tasks = [
            {'session_id': 'a1', 'provider': 'claude', 'cwd': sub},
            {'session_id': 'c1', 'provider': 'codex', 'cwd': worktree, 'project_name': '热点网站'},
        ]
        project_groups.apply(tasks)
        self.assertEqual({t['project_root'] for t in tasks}, {repo})
        self.assertEqual({t['project_name'] for t in tasks}, {'热点网站'})

    def test_unrelated_folders_keep_folder_names(self):
        memo, other = self.folder('memo'), self.folder('scratch/e2e')
        tasks = [
            {'session_id': 'a1', 'provider': 'claude', 'cwd': memo},
            {'session_id': 'a2', 'provider': 'claude', 'cwd': other},
            {'session_id': 'a3', 'provider': 'claude', 'cwd': ''},
        ]
        project_groups.apply(tasks)
        self.assertEqual([t['project_name'] for t in tasks], ['memo', 'e2e', '本地任务'])

    def test_folder_name_codex_sessions_do_not_rename_project(self):
        root = self.folder('growthGt')
        tasks = [
            {'session_id': 'c1', 'provider': 'codex', 'cwd': root, 'project_name': 'growthGt'},
            {'session_id': 'a1', 'provider': 'claude', 'cwd': root},
        ]
        project_groups.apply(tasks, {root: '增长'})
        self.assertEqual({t['project_name'] for t in tasks}, {'增长'})

    def test_symlink_and_real_path_merge_into_single_project_group(self):
        real_repo = self.folder('volumes/jofun-eat')
        (Path(real_repo) / '.git').mkdir()
        real_sub = self.folder('volumes/jofun-eat/apps/ios')
        link_parent = Path(self.folder('cdProjects'))
        link_repo = link_parent / 'jofun-eat'
        link_repo.symlink_to(real_repo)
        link_sub = str(link_repo / 'apps/ios')

        tasks = [
            {'session_id': 'c1', 'provider': 'codex', 'cwd': str(link_repo), 'project_name': 'eat'},
            {'session_id': 'a1', 'provider': 'claude', 'cwd': link_sub, 'project_name': 'ios'},
            {'session_id': 'g1', 'provider': 'antigravity', 'cwd': real_repo, 'project_name': 'jofun-eat'},
            {'session_id': 'a2', 'provider': 'claude', 'cwd': real_sub, 'project_name': 'ios'},
        ]
        project_groups.apply(tasks, {str(link_repo): 'eat'})
        self.assertEqual({t['project_root'] for t in tasks}, {real_repo})
        self.assertEqual({t['project_name'] for t in tasks}, {'eat'})

    def test_external_disk_project_keeps_home_side_root_for_new_sessions(self):
        home = Path(self.folder('home'))
        real_repo = self.folder('Volumes/ELEMENTS/jofun-eat')
        (Path(real_repo) / '.git').mkdir()
        real_sub = self.folder('Volumes/ELEMENTS/jofun-eat/apps/ios')
        (home / 'cdProjects').mkdir()
        link_repo = home / 'cdProjects' / 'jofun-eat'
        link_repo.symlink_to(real_repo)
        other_real = self.folder('Volumes/ELEMENTS/elsewhere')

        tasks = [
            {'session_id': 'a1', 'provider': 'claude', 'cwd': str(link_repo / 'apps/ios')},
            {'session_id': 'g1', 'provider': 'antigravity', 'cwd': real_sub},
            {'session_id': 'x1', 'provider': 'claude', 'cwd': other_real},
        ]
        with patch.object(Path, 'home', return_value=home):
            project_groups.apply(tasks, {str(link_repo): 'eat'})
        by_id = {t['session_id']: t for t in tasks}
        # One group, started from the home-side path the person opened, never the external real path.
        self.assertEqual(by_id['a1']['project_root'], str(link_repo))
        self.assertEqual(by_id['g1']['project_root'], str(link_repo))
        self.assertEqual({by_id['a1']['project_name'], by_id['g1']['project_name']}, {'eat'})
        # A project reachable only by its real path keeps that path.
        self.assertEqual(by_id['x1']['project_root'], other_real)

    def test_non_git_symlink_and_real_path_merge_with_codex_root(self):
        real_dir = self.folder('volumes/MoneyManager')
        real_sub = self.folder('volumes/MoneyManager/ios')
        link_parent = Path(self.folder('cdProjects'))
        link_dir = link_parent / 'MoneyManager'
        link_dir.symlink_to(real_dir)

        tasks = [
            {'session_id': 'c1', 'provider': 'codex', 'cwd': str(link_dir)},
            {'session_id': 'a1', 'provider': 'claude', 'cwd': real_sub},
        ]
        project_groups.apply(tasks, {str(link_dir): '记账'})
        self.assertEqual({t['project_root'] for t in tasks}, {real_dir})
        self.assertEqual({t['project_name'] for t in tasks}, {'记账'})


if __name__ == '__main__':
    unittest.main()
