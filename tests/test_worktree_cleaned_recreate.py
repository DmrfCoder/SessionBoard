"""Tests for recreating cleaned Tower worktrees on resume instead of silently falling back to main."""
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT / 'scripts') not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / 'scripts'))

from tatai.core import worktree
from tatai.storage.stores import WorktreeStore
from tatai.web.handlers import worktree as handlers


def _git(repo, *args):
    subprocess.run(['git', '-C', str(repo), *args], check=True, capture_output=True)


class CleanedWorktreeRecreateTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        _git(self.repo, 'init', '-b', 'main')
        _git(self.repo, 'config', 'user.email', 'test@example.com')
        _git(self.repo, 'config', 'user.name', 'Test User')
        (self.repo / 'README.md').write_text('v1\n', encoding='utf-8')
        _git(self.repo, 'add', 'README.md')
        _git(self.repo, 'commit', '-m', 'init')
        self.data_dir = self.root / 'data'
        self.data_dir.mkdir()
        self.store = WorktreeStore(self.data_dir)
        self.saved = 0
        self.bumped = 0

    def _make_board(self, sessions):
        owner = self

        class DummyBoard:
            def __init__(self):
                self.lock = threading.RLock()
                self.sessions = dict(sessions)
                self.followups = {}
                self.pending_cli_followups = {}
                self.worktree_store = owner.store

            def save_created_threads(self):
                owner.saved += 1

            def bump_event_seq(self):
                owner.bumped += 1

        return DummyBoard()

    def _create_and_clean(self, sid='sess-1', title='权益监控'):
        created = worktree.create_worktree(
            str(self.repo),
            session_id=sid,
            title=title,
            host='antigravity',
            store=self.store,
            auto_merge_on_complete=True,
            auto_deploy_after_merge=True,
        )
        self.assertTrue(created['ok'], created)
        removed = worktree.remove_worktree(created, store=self.store, force=True)
        self.assertTrue(removed['ok'], removed)
        cleaned = self.store.get_worktree(sid)
        self.assertEqual(cleaned['status'], 'cleaned')
        self.assertFalse(Path(cleaned['worktree_path']).exists())
        return cleaned

    def test_restore_cleaned_worktree_recreates_fresh_worktree_for_writable_turn(self):
        cleaned = self._create_and_clean('sess-1')
        # Advance main branch so recreated worktree picks up latest commit.
        (self.repo / 'README.md').write_text('v2\n', encoding='utf-8')
        _git(self.repo, 'add', 'README.md')
        _git(self.repo, 'commit', '-m', 'v2')
        latest_head = subprocess.check_output(['git', '-C', str(self.repo), 'rev-parse', 'HEAD'], text=True).strip()

        board = self._make_board({
            'sess-1': {
                'session_id': 'sess-1',
                'title': '权益监控',
                'cwd': cleaned['worktree_path'],
                'provider': 'antigravity',
                'status': 'completed',
            },
        })
        ok = handlers.restore_cleaned_worktree_cwd(board, 'sess-1', record=cleaned)
        self.assertTrue(ok)
        updated = self.store.get_worktree('sess-1')
        self.assertEqual(updated['status'], 'active')
        self.assertNotEqual(updated['worktree_path'], cleaned['worktree_path'])
        self.assertTrue(Path(updated['worktree_path']).is_dir())
        self.assertEqual(updated['base_commit'], latest_head)
        self.assertTrue(updated['meta'].get('auto_merge_on_complete'))
        self.assertTrue(updated['meta'].get('auto_deploy_after_merge'))
        self.assertEqual(board.sessions['sess-1']['cwd'], updated['worktree_path'])
        self.assertNotEqual(board.sessions['sess-1']['cwd'], str(self.repo))

        # Idempotent if called again on the already-active worktree.
        again = worktree.recreate_cleaned_worktree('sess-1', store=self.store)
        self.assertTrue(again['ok'])
        self.assertEqual(again['worktree_path'], updated['worktree_path'])

    def test_restore_cleaned_worktree_keeps_main_fallback_only_for_read_only_or_isolated_direct_pref(self):
        cleaned = self._create_and_clean('sess-ro')
        board = self._make_board({
            'sess-ro': {
                'session_id': 'sess-ro',
                'title': '只读汇报',
                'cwd': cleaned['worktree_path'],
                'provider': 'codex',
                'status': 'completed',
            },
        })
        ok = handlers.restore_cleaned_worktree_cwd(board, 'sess-ro', record=cleaned, read_only=True)
        self.assertTrue(ok)
        self.assertEqual(board.sessions['sess-ro']['cwd'], str(self.repo))
        self.assertEqual(self.store.get_worktree('sess-ro')['status'], 'cleaned')

    def test_restore_cleaned_worktree_blocks_instead_of_falling_back_to_main_on_recreate_error(self):
        cleaned = self._create_and_clean('sess-err')
        board = self._make_board({
            'sess-err': {
                'session_id': 'sess-err',
                'title': '权益监控',
                'cwd': cleaned['worktree_path'],
                'provider': 'antigravity',
                'status': 'completed',
            },
        })
        with patch.object(worktree, 'recreate_cleaned_worktree', return_value={'ok': False, 'error': 'disk full'}):
            ok = handlers.restore_cleaned_worktree_cwd(board, 'sess-err', record=cleaned)
        self.assertFalse(ok)
        self.assertEqual(board.sessions['sess-err']['cwd'], cleaned['worktree_path'])

    def test_direct_pref_still_recreates_when_another_active_worktree_exists(self):
        cleaned = self._create_and_clean('sess-a')
        other = worktree.create_worktree(str(self.repo), session_id='sess-b', title='其他会话', store=self.store)
        self.assertTrue(other['ok'])
        self.store.set_repo_preference(str(self.repo), 'direct_main')
        board = self._make_board({
            'sess-a': {
                'session_id': 'sess-a',
                'title': '权益监控',
                'cwd': cleaned['worktree_path'],
                'provider': 'antigravity',
                'status': 'completed',
            },
        })
        ok = handlers.restore_cleaned_worktree_cwd(board, 'sess-a', record=cleaned)
        self.assertTrue(ok)
        updated = self.store.get_worktree('sess-a')
        self.assertEqual(updated['status'], 'active')
        self.assertEqual(board.sessions['sess-a']['cwd'], updated['worktree_path'])


if __name__ == '__main__':
    unittest.main()
