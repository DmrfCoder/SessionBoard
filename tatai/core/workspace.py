"""The board's own working folder for chats that belong to no project."""
import claude_launch

from tatai import paths

CHAT_NAME = '纯聊天'


def chat_folder():
    """The board's own empty working folder for "no project" chats (both hosts need a cwd)."""
    folder = paths.DATA_DIR / CHAT_NAME
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    return claude_launch.real_path(str(folder)) or str(folder)
