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
# Mount points of external drives. A visible home folder may be a symlink into one of these (projects
# moved off a full internal disk); any other symlink target outside home stays refused.
EXTERNAL_VOLUME_ROOTS = ('/Volumes',)


def _visible_parts(parts):
    return not any(part.startswith('.') or part in _DENIED_HOME_PARTS for part in parts)


def _under(path, root):
    root = root.rstrip('/') or '/'
    return path == root or path.startswith(root + '/')


def _linked_into_external_volume(path, real, home):
    """The home-side path when `path` sits visibly under home and resolves into a mounted external volume."""
    lexical = os.path.abspath(path)
    for home_form in {str(HOME).rstrip('/'), home.rstrip('/')}:
        if not _under(lexical, home_form) or lexical == home_form:
            continue
        rel_parts = Path(lexical).relative_to(home_form).parts
        if not _visible_parts(rel_parts):
            return None
        for root in EXTERNAL_VOLUME_ROOTS:
            volumes = _real(root) or root
            if _under(real, volumes) and real != volumes:
                inside = Path(real).relative_to(volumes).parts
                # Skip the volume name itself; reject hidden or sensitive folders on the drive.
                if len(inside) >= 1 and _visible_parts(inside[1:]):
                    return str(Path(home, *rel_parts))
        return None
    return None


def inside_home(path):
    """The folder's path when it is the home folder or a safe visible subfolder below it, otherwise None.

    Usually the real path. A visible home folder that is a symlink into an external volume (for example
    `~/cdProjects/app -> /Volumes/Drive/app`) is accepted too and returned as its home-side path, so
    sessions keep the project path the user sees and existing sessions were recorded with.
    """
    if not isinstance(path, str) or not os.path.isabs(path) or not os.path.isdir(path):
        return None
    real = _real(path)
    home = _real(str(HOME))
    if not real or not home:
        return None
    if not _under(real, home):
        return _linked_into_external_volume(path, real, home)
    if real != home:
        try:
            rel_parts = Path(real).relative_to(Path(home)).parts
        except ValueError:
            return None
        if not _visible_parts(rel_parts):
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
                if item.name.startswith('.'):
                    continue
                if not item.is_dir(follow_symlinks=False):
                    # Show linked project folders (e.g. moved to an external drive) that pass the same check.
                    if not (item.is_symlink() and item.is_dir() and inside_home(os.path.join(folder, item.name))):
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
