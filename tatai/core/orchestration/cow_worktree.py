"""Anonymous Git snapshots and isolated parallel writers; no host dependencies.

Shared dependency links are read-only by contract, not an OS sandbox. Callers
must enforce that permission in the worker environment. No operation writes
HEAD, refs or the user's index; worktree administrative registrations are used.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
import os
from pathlib import Path, PurePosixPath
import shutil
import subprocess
import tempfile
from typing import Iterator


COW_SLICE_MARKER = 'tower-cow-slice'


def is_ephemeral_cow_slice_path(path: str) -> bool:
    """Recognize current and persisted legacy internal temporary slice paths."""
    if not isinstance(path, str):
        return False
    path = path.removesuffix(' (已删除/还原)')
    if not path or not os.path.isabs(path):
        return False
    parts = Path(os.path.normpath(path)).parts
    temp_roots = {'/tmp', '/private/tmp', '/var/tmp', '/private/var/tmp'}

    def add_temp_root(value):
        if value:
            try:
                temp_roots.add(os.path.normpath(value))
                temp_roots.add(os.path.realpath(value))
            except OSError:
                pass

    for value in (os.environ.get('TMPDIR'), os.environ.get('TEMP'),
                  os.environ.get('TMP'), tempfile.tempdir):
        add_temp_root(value)
    try:
        add_temp_root(tempfile.gettempdir())
    except OSError:
        # Read-only sandboxes cannot probe for a writable temporary directory.
        pass
    for index, part in enumerate(parts[:-1]):
        if not any(part.startswith(prefix) and len(part) > len(prefix)
                   for prefix in ('tower-dag-cow-', 'tower-parallel-')):
            continue
        if not parts[index + 1].startswith('slice-') or len(parts[index + 1]) <= len('slice-'):
            continue
        ancestor = Path(*parts[:index])
        mac_parts = ancestor.parts[1:]
        if mac_parts[:1] == ('private',):
            mac_parts = mac_parts[1:]
        if (str(ancestor) in temp_roots or
                (len(mac_parts) >= 5 and mac_parts[:2] == ('var', 'folders')
                 and mac_parts[-1] == 'T')):
            return True
    return False


def is_cow_slice_worktree(worktree_path: str) -> bool:
    """Identify marked slices anywhere, plus legacy slices in temporary roots."""
    try:
        root = Path(worktree_path)
        git_file = root / '.git'
        if git_file.is_file():
            for line in git_file.read_text(encoding='utf-8').splitlines():
                if line.startswith('gitdir:'):
                    git_dir = line[len('gitdir:'):].strip()
                    if git_dir:
                        admin = Path(git_dir)
                        if not admin.is_absolute():
                            admin = root / admin
                        if (admin / COW_SLICE_MARKER).is_file():
                            return True
                    break
    except (OSError, ValueError):
        pass
    return is_ephemeral_cow_slice_path(worktree_path)


@dataclass(frozen=True)
class BaselineSnapshot:
    repo_root: str
    head_sha: str
    baseline_commit: str
    baseline_tree: str
    status_porcelain: str


@dataclass(frozen=True)
class IsolatedSlice:
    slice_id: str
    slice_dir: str
    repo_root: str
    baseline_commit: str
    symlinked_dirs: tuple[str, ...] = ()
    git_dir: str = ''


@dataclass(frozen=True)
class SliceResult:
    slice_id: str
    result_commit: str
    result_tree: str
    changed_files: list[str]


@dataclass
class IntegrationOutcome:
    ok: bool
    merged_files: list[str] = field(default_factory=list)
    conflicts: list[str] = field(default_factory=list)
    conflicting_slice_id: str = ''
    merged_tree: str = ''
    merged_commit: str = ''


def _git(cwd: str, *args: str, index: str = '', check: bool = True,
         data: bytes | None = None) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
    env.update(GIT_OPTIONAL_LOCKS='0', GIT_CONFIG_NOSYSTEM='1')
    if index:
        env['GIT_INDEX_FILE'] = index
    result = subprocess.run(
        ['git', '-c', 'user.name=Tower Orchestration', '-c',
         'user.email=orchestration@localhost', '-c', 'core.fsmonitor=false',
         '-c', 'core.hooksPath=/dev/null', '-c', 'core.filemode=true', *args], cwd=cwd, env=env,
        input=data, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if check and result.returncode:
        raise RuntimeError(result.stderr.decode('utf-8', 'replace').strip()
                           or 'Git operation failed: ' + args[0])
    return result


def _decode(value: bytes) -> str:
    return os.fsdecode(value)


def is_git_workspace(cwd: str) -> tuple[bool, str]:
    try:
        result = _git(cwd, 'rev-parse', '--show-toplevel', check=False)
        if result.returncode == 0:
            return True, os.path.realpath(_decode(result.stdout).rstrip('\n'))
    except (OSError, ValueError):
        pass
    return False, ''


@contextmanager
def _temporary_index() -> Iterator[str]:
    fd, path = tempfile.mkstemp(prefix='tower-cow-index-')
    os.close(fd)
    os.unlink(path)  # Git requires a missing index, not an empty index file.
    try:
        yield path
    finally:
        for name in (path, path + '.lock'):
            if os.path.lexists(name):
                os.unlink(name)


def _commit(cwd: str, tree: str, parents: tuple[str, ...] = ()) -> str:
    args = ['commit-tree', tree]
    for parent in parents:
        args.extend(['-p', parent])
    return _decode(_git(cwd, *args, data=b'Tower anonymous snapshot\n').stdout).strip()


def capture_anonymous_baseline(cwd: str) -> BaselineSnapshot:
    valid, root = is_git_workspace(cwd)
    if not valid:
        raise ValueError('Not a Git workspace')
    status = _decode(_git(root, 'status', '--porcelain=v1', '-z',
                          '--untracked-files=all').stdout)
    head = _git(root, 'rev-parse', '--verify', 'HEAD', check=False)
    head_sha = _decode(head.stdout).strip() if head.returncode == 0 else ''
    with _temporary_index() as index:
        _git(root, 'read-tree', head_sha or '--empty', index=index)
        _git(root, 'add', '-A', '--', '.', index=index)
        tree = _decode(_git(root, 'write-tree', index=index).stdout).strip()
    commit = _commit(root, tree, (head_sha,) if head_sha else ())
    return BaselineSnapshot(root, head_sha, commit, tree, status)


def _relative_path(name: str) -> str:
    path = PurePosixPath(name)
    if (not name or path.is_absolute() or '..' in path.parts
            or any(part.lower() == '.git' for part in path.parts) or '\x00' in name or str(path) == '.'):
        raise ValueError('Unsafe relative path')
    return str(path)


def _safe_destination(root: Path, name: str) -> Path:
    path = root / _relative_path(name)
    parent = path.parent
    while parent != root:
        if parent.is_symlink():
            raise ValueError('Refusing to traverse a symlink parent')
        parent = parent.parent
    return path


def spawn_isolated_slice(baseline: BaselineSnapshot, *, slices_root: str,
                         slice_id: str,
                         shared_readonly_dirs: tuple[str, ...] = ()) -> IsolatedSlice:
    if (not slice_id or slice_id in ('.', '..') or
            any(not (c.isascii() and (c.isalnum() or c in '-_.')) for c in slice_id)):
        raise ValueError('Unsafe slice ID')
    root = Path(slices_root).resolve()
    repo = Path(baseline.repo_root).resolve()
    if root == repo or repo in root.parents:
        raise ValueError('Slices must be outside the source workspace')
    root.mkdir(parents=True, exist_ok=True)
    target = root / slice_id
    if os.path.lexists(target):
        raise FileExistsError(str(target))
    links = []
    _git(str(repo), 'worktree', 'add', '--detach', str(target), baseline.baseline_commit)
    git_dir = ''
    try:
        git_dir = str(_git_path(target, '--git-dir'))
        Path(git_dir, COW_SLICE_MARKER).write_text('1\n', encoding='utf-8')
        for name in shared_readonly_dirs:
            name = _relative_path(name)
            source = _safe_destination(repo, name)
            dest = _safe_destination(target, name)
            if source.is_dir() and not os.path.lexists(dest):
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.symlink_to(source, target_is_directory=True)
                links.append(name)
    except BaseException:
        cleanup_slices(baseline, [IsolatedSlice(slice_id, str(target), str(repo),
                                               baseline.baseline_commit, tuple(links), git_dir)])
        raise
    return IsolatedSlice(slice_id, str(target), str(repo),
                         baseline.baseline_commit, tuple(links), git_dir)


@contextmanager
def _without_dependency_links(slice_obj: IsolatedSlice) -> Iterator[None]:
    saved = []
    root = Path(slice_obj.slice_dir)
    try:
        for name in slice_obj.symlinked_dirs:
            path = _safe_destination(root, name)
            if not path.is_symlink():
                raise ValueError('Shared dependency link was replaced')
            target = os.readlink(path)
            path.unlink()
            saved.append((path, target))
        yield
    finally:
        for path, target in saved:
            if not os.path.lexists(path):
                path.symlink_to(target, target_is_directory=True)


def _changed(cwd: str, before: str, after: str) -> list[str]:
    raw = _git(cwd, 'diff-tree', '--no-commit-id', '--name-only',
               '--no-renames', '-r', '-z', before, after).stdout
    return [_decode(item) for item in raw.split(b'\0') if item]


def capture_slice_result(slice_obj: IsolatedSlice) -> SliceResult:
    cwd = slice_obj.slice_dir
    with _without_dependency_links(slice_obj), _temporary_index() as index:
        _git(cwd, 'read-tree', slice_obj.baseline_commit, index=index)
        _git(cwd, 'add', '-A', '--', '.', index=index)
        tree = _decode(_git(cwd, 'write-tree', index=index).stdout).strip()
    commit = _commit(cwd, tree, (slice_obj.baseline_commit,))
    return SliceResult(slice_obj.slice_id, commit, tree,
                       _changed(cwd, slice_obj.baseline_commit, commit))


def _tree_entries(cwd: str, tree: str) -> dict[str, tuple[str, str]]:
    entries = {}
    for item in _git(cwd, 'ls-tree', '-r', '-z', tree).stdout.split(b'\0'):
        if item:
            meta, path = item.split(b'\t', 1)
            mode, _kind, oid = meta.split(b' ')
            entries[_decode(path)] = (_decode(mode), _decode(oid))
    return entries


def _apply_tree(baseline: BaselineSnapshot, tree: str, changed: list[str]) -> None:
    root = Path(baseline.repo_root)
    entries = _tree_entries(str(root), tree)
    # Validate and load every blob before writing anything.
    pending = []
    for name in changed:
        path = _safe_destination(root, name)
        entry = entries.get(name)
        if entry:
            mode, oid = entry
            if mode not in ('100644', '100755', '120000'):
                raise ValueError('Unsupported tree entry mode: ' + mode)
            blob = _git(str(root), 'cat-file', 'blob', oid).stdout
            if mode == '120000' and b'\x00' in blob:
                raise ValueError('Invalid symlink target')
            pending.append((path, mode, blob))
    for name in sorted((n for n in changed if n not in entries),
                       key=lambda n: (-n.count('/'), n)):
        path = _safe_destination(root, name)
        if path.is_dir() and not path.is_symlink():
            path.rmdir()  # Never recursively delete unrelated user data.
        elif os.path.lexists(path):
            path.unlink()
        parent = path.parent
        while parent != root:
            try:
                parent.rmdir()
            except OSError:
                break
            parent = parent.parent
    for path, mode, blob in sorted(pending, key=lambda item: len(item[0].parts)):
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, temp = tempfile.mkstemp(prefix='.tower-cow-', dir=str(path.parent))
        try:
            with os.fdopen(fd, 'wb') as stream:
                stream.write(blob)
            if mode == '120000':
                os.unlink(temp)
                os.symlink(_decode(blob), temp)
            else:
                os.chmod(temp, 0o755 if mode == '100755' else 0o644)
            if path.is_dir() and not path.is_symlink():
                path.rmdir()
            os.replace(temp, path)
        finally:
            if os.path.lexists(temp):
                os.unlink(temp)


def integrate_single_slice(baseline: BaselineSnapshot, slice_result: SliceResult,
                           *, apply_to_workspace: bool = True) -> IntegrationOutcome:
    if baseline is None or not baseline.repo_root:
        return IntegrationOutcome(True)
    valid, cwd = is_git_workspace(baseline.repo_root)
    if not valid:
        return IntegrationOutcome(True)
    if not slice_result.result_commit or not _changed(cwd, baseline.baseline_tree, slice_result.result_commit):
        return IntegrationOutcome(True, merged_files=[], merged_tree=baseline.baseline_tree,
                                  merged_commit=baseline.baseline_commit)
    current = capture_anonymous_baseline(cwd)
    merged = _git(cwd, 'merge-tree', '--write-tree', '--name-only', '-z',
                  '--merge-base', baseline.baseline_commit, current.baseline_commit,
                  slice_result.result_commit, check=False)
    parts = merged.stdout.split(b'\0')
    if merged.returncode:
        if merged.returncode != 1:
            raise RuntimeError(_decode(merged.stderr) or 'merge-tree failed')
        conflicts = []
        for part in parts[1:]:
            if not part:
                break
            conflicts.append(_decode(part))
        if not conflicts:
            raise RuntimeError('merge-tree returned a conflict without paths')
        return IntegrationOutcome(False, conflicts=sorted(set(conflicts)),
                                  conflicting_slice_id=slice_result.slice_id)
    tree = _decode(parts[0]).strip()
    merged_commit = _commit(cwd, tree, (current.baseline_commit, slice_result.result_commit))
    changed = _changed(cwd, current.baseline_tree, tree)
    if changed and apply_to_workspace:
        _apply_tree(baseline, tree, changed)
    return IntegrationOutcome(True, merged_files=changed, merged_tree=tree,
                              merged_commit=merged_commit)


def integrate_slices(baseline: BaselineSnapshot, slice_results: list[SliceResult],
                     *, apply_to_workspace: bool = True) -> IntegrationOutcome:
    cwd = baseline.repo_root
    acc = baseline.baseline_commit
    tree = baseline.baseline_tree
    for result in slice_results:
        # Verify actual trees, rather than trusting caller-provided changed_files.
        if not _changed(cwd, baseline.baseline_tree, result.result_commit):
            continue
        merged = _git(cwd, 'merge-tree', '--write-tree', '--name-only', '-z',
                      '--merge-base', baseline.baseline_commit, acc,
                      result.result_commit, check=False)
        parts = merged.stdout.split(b'\0')
        if merged.returncode:
            if merged.returncode != 1:
                raise RuntimeError(_decode(merged.stderr) or 'merge-tree failed')
            conflicts = []
            for part in parts[1:]:
                if not part:
                    break
                conflicts.append(_decode(part))
            if not conflicts:
                raise RuntimeError('merge-tree returned a conflict without paths')
            return IntegrationOutcome(False, conflicts=sorted(set(conflicts)),
                                      conflicting_slice_id=result.slice_id)
        tree = _decode(parts[0]).strip()
        acc = _commit(cwd, tree, (acc, result.result_commit))
    changed = _changed(cwd, baseline.baseline_tree, tree)
    if changed and apply_to_workspace:
        _apply_tree(baseline, tree, changed)
    return IntegrationOutcome(True, merged_files=changed, merged_tree=tree,
                              merged_commit=acc)


def _git_path(cwd: Path, flag: str) -> Path:
    raw = _decode(_git(str(cwd), 'rev-parse', flag).stdout).strip()
    path = Path(raw)
    return (path if path.is_absolute() else cwd / path).resolve()


def _cleanup_one(repo: Path, item: IsolatedSlice) -> None:
    path = Path(item.slice_dir).absolute()
    if (Path(item.repo_root).resolve() != repo or path.is_symlink()
            or path.resolve() == repo or repo in path.resolve().parents
            or path.resolve() in repo.parents):
        raise ValueError('Unsafe cleanup target')
    if not path.exists():
        return
    valid, worktree_root = is_git_workspace(str(path))
    if not valid or Path(worktree_root).resolve() != path.resolve():
        raise ValueError('Cleanup target is not its own Git worktree')
    common = _git_path(repo, '--git-common-dir')
    actual = _git_path(path, '--git-dir')
    if (actual.parent != common / 'worktrees' or _git_path(path, '--git-common-dir') != common
            or (item.git_dir and Path(item.git_dir).resolve() != actual)):
        raise ValueError('Cleanup target does not belong to this repository worktree registry')
    for name in item.symlinked_dirs:
        link = _safe_destination(path, name)
        if link.is_symlink():
            link.unlink()
    result = _git(str(repo), 'worktree', 'remove', '--force', str(path), check=False)
    if result.returncode and path.exists():
        shutil.rmtree(path)  # Does not follow directory symlinks.
    try:
        path.parent.rmdir()  # Remove only an empty slices container.
    except OSError:
        pass


def cleanup_slices(baseline: BaselineSnapshot, slices: list[IsolatedSlice]) -> None:
    repo = Path(baseline.repo_root).resolve()
    errors = []
    try:
        for item in slices:
            try:
                _cleanup_one(repo, item)
            except Exception as exc:
                errors.append(item.slice_id + ': ' + str(exc))
    finally:
        try:
            _git(str(repo), 'worktree', 'prune')
        except Exception as exc:
            errors.append('prune: ' + str(exc))
    if errors:
        raise RuntimeError('; '.join(errors))


def plan_write_execution(cwd: str, write_count: int) -> dict:
    if write_count <= 1:
        return {'mode': 'shared_main'}
    valid, root = is_git_workspace(cwd)
    return {'mode': 'cow_isolated_slices', 'repo_root': root} if valid else {
        'mode': 'serial_path_lock'}
