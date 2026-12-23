from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

from tatai.core import prompts, worktree_guard


class WorktreePromptCleaningTests(unittest.TestCase):
    def test_deploy_guidance_is_hidden_from_messages_and_titles(self):
        user_text = '整理会话列表'
        for prefix in (
            *worktree_guard.WORKTREE_DEPLOY_CONSTRAINTS,
            worktree_guard.build_worktree_prompt_context('/isolated', '/main'),
            worktree_guard.build_worktree_prompt_context('/isolated', '/main', auto_deploy=True),
            worktree_guard.build_worktree_prompt_context('/isolated', '/main', auto_merge=False, auto_deploy=True),
        ):
            with self.subTest(prefix=prefix.splitlines()[0]):
                wrapped = prefix + '\n\n' + user_text
                self.assertEqual(prompts.editable_prompt(wrapped), user_text)
                self.assertEqual(prompts.clean_automatic_title(wrapped), user_text)

    def test_titles_truncated_inside_delivery_guidance_do_not_leak(self):
        for notice in worktree_guard.WORKTREE_DEPLOY_NOTICES:
            for guidance in worktree_guard.DEPLOY_HANDOFF_GUIDANCES:
                clipped = notice + guidance[:25] + '…'
                self.assertEqual(prompts.clean_automatic_title(clipped), '')
        self.assertEqual(prompts.clean_automatic_title('讨论如何开启「合回后自动部署」'), '讨论如何开启「合回后自动部署」')
