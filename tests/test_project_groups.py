"""Sessions in one folder share one project group, whichever host runs them."""
from pathlib import Path
import sys
import tempfile
import unittest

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


if __name__ == '__main__':
    unittest.main()
