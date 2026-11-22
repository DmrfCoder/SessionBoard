"""Browse and create project folders for a board "new task", inside the user's home only."""
import os
from pathlib import Path
import re

HOME = Path.home()
MAX_ENTRIES = 500
NAME = re.compile(r'[^/\x00]{1,80}')


def _real(path):
    import claude_launch
    return claude_launch.real_path(str(path))


_DENIED_HOME_PARTS = frozenset({'.ssh', '.gnupg', '.aws', '.kube', 'Keychains', 'Cookies'})


def inside_home(path):
    """The folder's real path when it is the home folder or a safe visible subfolder below it, otherwise None."""
    if not isinstance(path, str) or not os.path.isabs(path) or not os.path.isdir(path):
        return None
    real = _real(path)
    home = _real(str(HOME))
    if not real or not home or not (real == home or real.startswith(home.rstrip('/') + '/')):
        return None
    if real != home:
        try:
            rel_parts = Path(real).relative_to(Path(home)).parts
        except ValueError:
            return None
        if any(part.startswith('.') or part in _DENIED_HOME_PARTS for part in rel_parts):
            return None
    return real


def list_folders(path=None):
    folder = inside_home(path or str(HOME))
    if folder is None:
        raise ValueError('只能浏览个人目录下的文件夹')
    entries = []
    try:
        with os.scandir(folder) as items:
            for item in items:
                if item.name.startswith('.') or not item.is_dir(follow_symlinks=False):
                    continue
                entries.append({'name': item.name, 'path': os.path.join(folder, item.name)})
    except PermissionError:
        raise ValueError('没有权限读取这个文件夹')
    entries.sort(key=lambda entry: entry['name'].lower())
    home = _real(str(HOME))
    parent = str(Path(folder).parent) if folder != home else None
    return {'path': folder, 'parent': parent, 'home': home, 'folders': entries[:MAX_ENTRIES],
            'truncated': len(entries) > MAX_ENTRIES}


def target_folder(path, new_name=None):
    """The chosen folder, creating one new subfolder when asked. Returns its real path."""
    folder = inside_home(path)
    if folder is None:
        raise ValueError('请选择个人目录下的文件夹')
    if new_name is None or new_name == '':
        return folder
    name = new_name.strip() if isinstance(new_name, str) else ''
    if not NAME.fullmatch(name) or name.startswith('.') or name in {'..'}:
        raise ValueError('新文件夹名不能为空、不能以点开头，也不能包含斜杠')
    created = Path(folder) / name
    created.mkdir(mode=0o755, exist_ok=True)
    return inside_home(str(created))
