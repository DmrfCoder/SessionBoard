"""One project per folder, whichever host owns the session.

Codex names a project after its Codex App project; Claude and TRAE only know the
folder. Grouping by those names split one folder into several groups (记账 vs
MoneyManager). Here every session is mapped to the root of the repository it runs
in (a subfolder or a git worktree counts as its main checkout; a folder inside a
Codex App project counts as that project), and every session
under one root gets the same name: the Codex project name when there is one,
otherwise the folder name.
"""
from functools import lru_cache
import os
from pathlib import Path

FALLBACK_NAME = '本地任务'


@lru_cache(maxsize=2048)
def _canonical_path(path, *, cwd=None):
    """Resolve symlinks so symlinked checkouts merge with their real path."""
    cleaned = path.rstrip('/') or '/'
    try:
        resolved = os.path.realpath(cleaned if cwd is None else os.path.join(cwd, cleaned))
        return resolved.rstrip('/') or '/'
    except (OSError, ValueError):
        return cleaned


@lru_cache(maxsize=1024)
def _git_root(cwd):
    """The main checkout of the git repository containing ``cwd``, or None."""
    try:
        path = Path(_canonical_path(cwd))
        home = Path(_canonical_path(str(Path.home())))
        for folder in (path, *path.parents):
            marker = folder / '.git'
            if marker.is_dir():
                return str(folder)
            if marker.is_file():
                # A linked worktree: ".git" holds "gitdir: <main>/.git/worktrees/<name>".
                text = marker.read_text(encoding='utf-8', errors='replace').strip()
                if text.startswith('gitdir:'):
                    gitdir = Path(text[len('gitdir:'):].strip())
                    if not gitdir.is_absolute():
                        gitdir = (folder / gitdir).resolve()
                    else:
                        gitdir = Path(_canonical_path(str(gitdir)))
                    parts = gitdir.parts
                    if len(parts) >= 3 and parts[-2] == 'worktrees' and parts[-3] == '.git':
                        main = Path(*parts[:-3])
                        if main.is_dir():
                            return _canonical_path(str(main))
                return str(folder)
            if folder == home:
                return None
    except (OSError, ValueError):
        return None
    return None


def invalidate_git_root_cache(path=None):
    """Invalidate both positive and negative lookups after checkout changes."""
    _git_root.cache_clear()
    _canonical_path.cache_clear()


def _inside(path, root):
    return path == root or path.startswith(root.rstrip('/') + '/')


def project_root(cwd, known_roots=()):
    """The project folder for ``cwd``: its git checkout, lifted to the nearest
    enclosing known project folder (Codex App projects need not be git repos)."""
    if not isinstance(cwd, str) or not cwd.strip():
        return ''
    return _project_root(cwd, (_resolve_path(known) for known in known_roots
                               if isinstance(known, str) and known.strip()))


def _resolve_path(path):
    if os.path.isabs(path):
        return _canonical_path(path)
    # Include the working directory in the cache key for relative paths.
    try:
        cwd = os.getcwd()
    except OSError:
        return path.rstrip('/') or '/'
    return _canonical_path(path, cwd=cwd)


def _project_root(cwd, canonical_roots):
    canonical_cwd = _resolve_path(cwd)
    root = _git_root(canonical_cwd) or canonical_cwd
    return max((known for known in canonical_roots if _inside(root, known)), key=len, default=root)


def apply(tasks, codex_roots=None):
    """Set ``project_root`` and a shared ``project_name`` on each task in place.

    ``codex_roots`` maps a Codex App project's root folder to its name.
    """
    names = {}
    for root_path, name in (codex_roots or {}).items():
        root = project_root(root_path)
        if root and isinstance(name, str) and name.strip():
            names.setdefault(root, name.strip())
    # The naming keys are already canonical project roots, with aliases deduplicated.
    known = tuple(names)
    roots_by_cwd = {}
    for task in tasks:
        cwd = task.get('cwd')
        if not isinstance(cwd, str) or not cwd.strip():
            task['project_root'] = ''
            continue
        if cwd not in roots_by_cwd:
            roots_by_cwd[cwd] = _project_root(cwd, known)
        task['project_root'] = roots_by_cwd[cwd]
    # A Codex session's own project assignment wins over a folder name.
    for task in tasks:
        root, name = task['project_root'], task.get('project_name')
        if (root and task.get('provider', 'codex') == 'codex' and isinstance(name, str) and name.strip()
                and name not in {Path(task.get('cwd') or '').name, Path(root).name}):
            names.setdefault(root, name.strip())
    for task in tasks:
        root = task['project_root']
        if root:
            task['project_name'] = names.get(root) or Path(root).name or root
        elif not task.get('project_name'):
            task['project_name'] = FALLBACK_NAME
    # Grouping uses real paths, but the root a new session starts in must stay the
    # home-side path the person opened (e.g. ~/cdProjects/x linking to an external
    # disk): sessions may only start inside the home folder.
    preferred = _home_side_roots(tasks, codex_roots)
    for task in tasks:
        root = task['project_root']
        if root in preferred:
            task['project_root'] = preferred[root]
    return tasks


def _home_side_roots(tasks, codex_roots):
    """Map each real project root outside home to a symlinked path inside home that resolves to it."""
    home = str(Path.home()).rstrip('/')
    roots = {task['project_root'] for task in tasks if task.get('project_root')}
    outside = {root for root in roots if not _inside(root, home)}
    if not outside:
        return {}
    preferred = {}

    def offer(path, from_codex):
        if not isinstance(path, str) or not path.strip():
            return
        raw = path.rstrip('/') or '/'
        if not _inside(raw, home):
            return
        current = Path(raw)
        for folder in (current, *current.parents):
            text = str(folder)
            if not _inside(text, home) or text == home:
                return
            real = _canonical_path(text)
            if real in outside:
                rank = (not from_codex, len(text))
                if real not in preferred or rank < preferred[real][0]:
                    preferred[real] = (rank, text)
                return

    for root_path in (codex_roots or {}):
        offer(root_path, True)
    for task in tasks:
        offer(task.get('cwd'), False)
    return {real: text for real, (_, text) in preferred.items()}
