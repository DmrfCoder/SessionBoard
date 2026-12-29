"""Git worktrees owned by Tower and read-only inspection of external checkouts."""
from __future__ import annotations

from collections import OrderedDict
from contextlib import closing, contextmanager, nullcontext
import fcntl
import hashlib
import json
import logging
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import sqlite3
import subprocess
import tempfile
import threading
import time
import uuid

from scripts import project_groups
from tatai.storage.db import resolve_data_dir
from tatai.storage.stores import get_worktree_store

WORKTREE_MANIFEST_FILENAME = 'tower-worktree.json'
WORKTREE_MANIFEST_VERSION = 1
_LOG = logging.getLogger(__name__)
_MANIFEST_META_FIELDS = (
    'bound_session_id', 'default_target_branch', 'auto_merge_on_complete',
    'auto_deploy_after_merge', 'title',
)
_MANIFEST_ROW_FIELDS = (
    'session_id', 'repo_root', 'worktree_path', 'branch_name', 'base_ref',
    'base_commit', 'host', 'channel', 'created_at', 'updated_at',
)

DEFAULT_THRESHOLDS = {
    'max_checkout_bytes': 500 * 1024 * 1024,
    'max_tracked_files': 20_000,
    'max_disk_free_ratio': 0.10,
    'min_remaining_disk_bytes': 10 * 1024 * 1024 * 1024,
    'max_total_quota_bytes': 10 * 1024 * 1024 * 1024,
}
DEFAULT_IDLE_CLEANUP_SECONDS = 24 * 3600
DEFAULT_AUTO_COMMIT_MAX_UNTRACKED_BYTES = 20 * 1024 * 1024
_ESTIMATE_CACHE = OrderedDict()
_ESTIMATE_LOCK = threading.Lock()
_TERMINAL_SESSIONS = {'completed', 'stopped', 'failed', 'cancelled', 'canceled', 'idle', 'archived'}
_MERGE_MODES = {'auto', 'ff-only', 'merge', 'squash'}
AUTO_MERGE_STATUSES = frozenset({'active', 'ready_to_merge', 'merged'})
AUTO_MERGE_WAIT_MESSAGES = {
    'main_checkout_busy': '主目录当前忙碌，已排队等待主干空闲后自动合回',
    'main_repo_dirty': '主仓有未提交改动或未完成的 Git 操作，已排队等待主仓干净后自动合回',
}
_GIT_CONTEXT = {
    'GIT_DIR', 'GIT_COMMON_DIR', 'GIT_WORK_TREE', 'GIT_INDEX_FILE', 'GIT_NAMESPACE',
    'GIT_OBJECT_DIRECTORY', 'GIT_ALTERNATE_OBJECT_DIRECTORIES', 'GIT_PREFIX',
    'GIT_QUARANTINE_PATH', 'GIT_GRAFT_FILE', 'GIT_SHALLOW_FILE',
    'GIT_LITERAL_PATHSPECS', 'GIT_GLOB_PATHSPECS', 'GIT_NOGLOB_PATHSPECS', 'GIT_ICASE_PATHSPECS',
}


class WorktreeError(RuntimeError):
    """A Git operation could not complete safely."""


class _MainCheckoutDirty(WorktreeError):
    """The main checkout changed after a successful merge preview."""


class _MainMergeConflict(WorktreeError):
    """Git reported merge conflicts and the original checkout was restored."""


def sanitize_error_detail(text, *, max_chars=2000) -> str | None:
    if text is None or max_chars <= 0:
        return None
    if isinstance(text, bytes):
        text = text.decode('utf-8', 'replace')
    else:
        text = str(text)
    text = re.sub(r'\x1b\[[0-?]*[ -/]*[@-~]', '', text)
    text = re.sub(r'[\x00-\x08\x0b-\x1f\x7f-\x9f\ud800-\udfff]', '', text)
    text = re.sub(r'(https?://)[^/\s?#]+@', r'\1***@', text, flags=re.IGNORECASE)
    text = re.sub(r'(\bauthorization[ \t]*:[ \t]*)[^\n]*(?:\n[ \t]+[^\n]*)*', r'\1***', text, flags=re.IGNORECASE)
    text = re.sub(r'(\bbearer\s+)\S+', r'\1***', text, flags=re.IGNORECASE)
    text = re.sub(r'(\bx-access-token:)[^\s@]+', r'\1***', text, flags=re.IGNORECASE)
    text = re.sub(r'\b(?:gh[pousr]_[A-Za-z0-9_]+|github_pat_[A-Za-z0-9_]+|glpat[-_][A-Za-z0-9_-]+)',
                  '***', text, flags=re.IGNORECASE).strip()
    if len(text) > max_chars:
        suffix = '…（已截断）'
        text = text[:max(0, max_chars - len(suffix))] + suffix[:max_chars]
    return text or None


def _git_failure_text(result):
    outputs = (part.decode('utf-8', 'replace').strip() for part in (result.stderr, result.stdout) if part)
    return '\n'.join(dict.fromkeys(part for part in outputs if part))


def _git_env():
    env = {key: value for key, value in os.environ.items() if key not in _GIT_CONTEXT}
    env.update(GIT_OPTIONAL_LOCKS='0', GIT_TERMINAL_PROMPT='0', LC_ALL='C')
    return env


def _git(cwd, *args, check=True, timeout=30):
    try:
        result = subprocess.run(
            ['git', '-C', os.fspath(cwd), *args], capture_output=True,
            env=_git_env(), timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        detail = _git_failure_text(exc)
        raise WorktreeError(f'Git {args[0]} 执行超时（{timeout} 秒）' + (f'\n{detail}' if detail else '')) from exc
    except OSError as exc:
        raise WorktreeError(f'Git {args[0]} 执行失败：{exc}') from exc
    if check and result.returncode:
        message = _git_failure_text(result)
        raise WorktreeError(message or f'Git {args[0]} 执行失败（{result.returncode}）')
    return result


@contextmanager
def _git_stdout(cwd, *args, timeout=60):
    """Stream large Git output and reap the process even when a reader stops early."""
    try:
        process = subprocess.Popen(
            ['git', '-C', os.fspath(cwd), *args], stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, env=_git_env(),
        )
    except OSError as exc:
        raise WorktreeError(f'Git {args[0]} 执行失败：{exc}') from exc
    timer = threading.Timer(timeout, process.kill)
    timer.daemon = True
    timer.start()
    try:
        yield process
    finally:
        timer.cancel()
        if process.poll() is None:
            process.kill()
        process.stdout.close()
        process.wait()


def _output(cwd, *args, check=True):
    return os.fsdecode(_git(cwd, *args, check=check).stdout).removesuffix('\n')


def _commit(cwd, revision, *, check=True):
    return _output(cwd, 'rev-parse', '--verify', '--end-of-options', revision + '^{commit}', check=check)


def _branch(cwd):
    return _output(cwd, 'symbolic-ref', '--quiet', 'HEAD', check=False).removeprefix('refs/heads/') or None


def _checkouts(cwd):
    result = _git(cwd, 'worktree', 'list', '--porcelain', '-z', check=False)
    if result.returncode == 0:
        blocks = (block.split(b'\0') for block in result.stdout.split(b'\0\0'))
    else:
        legacy = _git(cwd, 'worktree', 'list', '--porcelain')
        blocks = (block.splitlines() for block in legacy.stdout.split(b'\n\n'))
    for block in blocks:
        if not block[0].startswith(b'worktree '):
            continue
        root = str(Path(os.fsdecode(block[0][9:])).resolve())
        ref = next((os.fsdecode(line[7:]) for line in block if line.startswith(b'branch ')), None)
        yield root, ref


def _checkout_roots(cwd):
    if not cwd:
        return None, None
    path = Path(cwd).expanduser().resolve()
    if not path.is_dir():
        return None, None
    checkout = _output(path, 'rev-parse', '--show-toplevel', check=False)
    if not checkout:
        return None, None
    checkout = str(Path(checkout).resolve())
    common = _output(checkout, 'rev-parse', '--git-common-dir')
    if common == '.git':
        return checkout, checkout
    main, _ = next(_checkouts(checkout), (checkout, None))
    return main, checkout


def resolve_repo_root(cwd):
    """Return the primary checkout of a Git repository or None."""
    return _checkout_roots(cwd)[0]


def _worktrees_root(data_dir=None, store=None):
    base = resolve_data_dir(data_dir if data_dir is not None else getattr(store, 'data_dir', None))
    return base.expanduser().resolve() / 'worktrees'


def _manifest_git_dir(worktree_path, repo_root=None):
    path = Path(worktree_path).expanduser()
    if not path.is_absolute() or path.is_symlink() or path.resolve() != path or not path.is_dir():
        raise WorktreeError('Invalid manifest checkout path')
    root, checkout = _checkout_roots(path)
    if checkout != str(path) or root == checkout or (repo_root is not None and root != str(repo_root)):
        raise WorktreeError('Invalid manifest repository')
    git_dir = Path(_output(path, 'rev-parse', '--absolute-git-dir'))
    common = Path(_output(path, 'rev-parse', '--git-common-dir'))
    if not common.is_absolute():
        common = path / common
    control_root = common.resolve() / 'worktrees'
    if (git_dir.is_symlink() or git_dir.resolve() != git_dir or git_dir.parent != control_root
            or not git_dir.is_dir()):
        raise WorktreeError('Invalid linked worktree control directory')
    return git_dir


def write_worktree_manifest(record) -> bool:
    """Keep ownership outside the checkout, with the Git registration lifecycle."""
    temporary = None
    try:
        if not record or not record.get('managed_by_tower'):
            return False
        git_dir = _manifest_git_dir(record['worktree_path'], record['repo_root'])
        if _branch(record['worktree_path']) != record['branch_name']:
            return False
        meta = record.get('meta') or {}
        manifest = {key: record.get(key) for key in _MANIFEST_ROW_FIELDS}
        manifest.update({key: meta.get(key) for key in _MANIFEST_META_FIELDS})
        manifest['schema_version'] = WORKTREE_MANIFEST_VERSION
        fd, temporary = tempfile.mkstemp(prefix='.tower-worktree-', dir=git_dir)
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            os.fchmod(stream.fileno(), 0o600)
            json.dump(manifest, stream, ensure_ascii=False, allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, git_dir / WORKTREE_MANIFEST_FILENAME)
        return True
    except (OSError, WorktreeError, ValueError, TypeError, KeyError) as exc:
        _LOG.warning('Cannot persist worktree manifest: %s', exc)
        return False
    finally:
        if temporary and os.path.exists(temporary):
            try:
                os.unlink(temporary)
            except OSError:
                pass


def read_worktree_manifest(worktree_path, *, repo_root=None) -> dict | None:
    try:
        git_dir = _manifest_git_dir(worktree_path, repo_root)
        manifest_path = git_dir / WORKTREE_MANIFEST_FILENAME
        if manifest_path.is_symlink():
            return None
        manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
        if (not isinstance(manifest, dict) or type(manifest.get('schema_version')) is not int
                or manifest['schema_version'] != WORKTREE_MANIFEST_VERSION
                or not isinstance(manifest.get('session_id'), str) or not manifest['session_id'].strip()
                or manifest.get('worktree_path') != str(worktree_path)
                or manifest.get('repo_root') != _checkout_roots(worktree_path)[0]
                or not manifest.get('branch_name')
                or manifest['branch_name'] != _branch(worktree_path)):
            return None
        if any(not isinstance(manifest.get(key), str) or not manifest[key].strip()
               for key in ('repo_root', 'worktree_path', 'branch_name', 'base_ref', 'base_commit', 'host')):
            return None
        if any(manifest.get(key) is not None and not isinstance(manifest[key], str)
               for key in ('bound_session_id', 'default_target_branch', 'channel', 'title')):
            return None
        if any(manifest.get(key) is not None and not isinstance(manifest[key], bool)
               for key in ('auto_merge_on_complete', 'auto_deploy_after_merge')):
            return None
        return manifest
    except (OSError, WorktreeError, ValueError, TypeError, KeyError):
        return None


def _team_recovery_hints(store, data_dir):
    base = resolve_data_dir(data_dir if data_dir is not None else getattr(store, 'data_dir', None))
    path = base.expanduser().resolve() / 'teams.sqlite3'
    roots, workers, worker_roots = set(), set(), {}
    if not path.is_file():
        return roots, workers, worker_roots
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=1.0)) as conn:
        no_ckpt = getattr(sqlite3, 'SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE', None)
        if no_ckpt is not None and hasattr(conn, 'setconfig'):
            try:
                conn.setconfig(no_ckpt, True)
            except sqlite3.Error:
                pass
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if 'team_sessions' in tables:
            roots.update(row[0] for row in conn.execute('SELECT root_session_id FROM team_sessions'))
        for table in ('team_workers', 'team_worker_history'):
            if table in tables:
                workers.update(row[0] for row in conn.execute('SELECT worker_session_id FROM ' + table))
                if table == 'team_workers':
                    columns = {row[1] for row in conn.execute('PRAGMA table_info(team_workers)')}
                    if 'root_session_id' in columns:
                        worker_roots.update(conn.execute('SELECT worker_session_id, root_session_id FROM team_workers'))
    return roots, workers, worker_roots


def recover_managed_worktree_path(store, worktree_path, *, data_dir=None, hint_session_ids=()) -> dict | None:
    """Recover only a registered checkout with deterministic, non-worker ownership."""
    worktrees_root = _worktrees_root(data_dir, store)
    try:
        raw = Path(worktree_path).expanduser()
        path = raw.absolute()
        if path.resolve() != path:
            return None
        relative = path.relative_to(worktrees_root)
        if len(relative.parts) < 2 or any(part.startswith('.') for part in relative.parts[:2]):
            return None
        checkout_dir = worktrees_root.joinpath(*relative.parts[:2])
        if checkout_dir.is_symlink() or checkout_dir.parent.is_symlink():
            return None
        root, checkout = _checkout_roots(checkout_dir)
        if (not root or checkout != str(checkout_dir) or checkout == root
                or checkout_dir.parent != worktrees_root / _repo_key(root)):
            return None
        branch = _branch(checkout)
        if not branch or dict(_checkouts(root)).get(checkout) != _local_ref(branch):
            return None
        with _repo_lock(root, worktrees_root):
            existing = [row for row in store.list_worktrees(repo_root=root) if row['worktree_path'] == checkout]
            if existing:
                if len(existing) != 1:
                    return None
                row = existing[0]
                if row['status'] not in {'creating', 'active', 'ready_to_merge', 'merged'}:
                    return None
                if not _valid_managed_checkout(row, worktrees_root):
                    return None
                if read_worktree_manifest(checkout, repo_root=root) is None:
                    write_worktree_manifest(row)
                return row
            manifest = read_worktree_manifest(checkout, repo_root=root)
            source = 'manifest'
            if manifest:
                sid = manifest['session_id']
                fields = {key: manifest.get(key) for key in _MANIFEST_ROW_FIELDS if key not in {'session_id', 'created_at', 'updated_at'}}
                meta = {key: manifest[key] for key in _MANIFEST_META_FIELDS if manifest.get(key) is not None}
            else:
                job = store.find_latest_integration_job_by_branch(root, branch)
                if job:
                    sid = job.get('worktree_session_id')
                    source = 'integration_job'
                    meta = {'bound_session_id': job.get('bound_session_id') or sid,
                            'default_target_branch': job.get('target_branch')}
                else:
                    source = 'session_hint'
                    roots, workers, worker_roots = _team_recovery_hints(store, data_dir)
                    hints = store.find_session_hints_for_worktree(worktree_path=checkout)
                    hinted_roots = set()
                    for hint_sid in hint_session_ids:
                        candidate = worker_roots.get(hint_sid, hint_sid)
                        hinted_roots.add(candidate)
                        hints.extend(store.find_session_hints_for_worktree(session_id=candidate))
                    workers.update(hint['session_id'] for hint in hints if hint['is_team_worker'])
                    candidates = roots | hinted_roots | {hint['session_id'] for hint in hints
                                                         if not hint['is_team_worker'] and hint['cwd'] == checkout}
                    for candidate in tuple(candidates):
                        if any(hint['is_team_worker'] for hint in
                               store.find_session_hints_for_worktree(session_id=candidate)):
                            workers.add(candidate)
                    candidates -= workers
                    candidates = {sid for sid in candidates if isinstance(sid, str)
                                  and (short := re.sub(r'[^a-zA-Z0-9]', '', sid)[:10])
                                  and branch.lower().startswith('tower/' + short.lower() + '-')}
                    if len(candidates) != 1:
                        return None
                    sid = candidates.pop()
                    meta = {'bound_session_id': sid, 'default_target_branch': _branch(root)}
                if not isinstance(sid, str) or not sid.strip():
                    return None
                settings = store.get_settings()
                meta.update(auto_merge_on_complete=bool(settings.get('auto_merge_on_complete', True)),
                            auto_deploy_after_merge=bool(settings.get('auto_deploy_after_merge', True)))
                target = _local_branch(root, meta.get('default_target_branch')) or _branch(root)
                meta['default_target_branch'] = target
                hints = store.find_session_hints_for_worktree(session_id=meta.get('bound_session_id') or sid)
                non_workers = [hint for hint in hints if not hint['is_team_worker']]
                hosts = {hint['provider'] for hint in non_workers if hint['provider']}
                titles = {hint['title'] for hint in non_workers if hint['title']}
                if len(titles) == 1:
                    meta['title'] = titles.pop()
                target_ref = _local_ref(target) if target else 'HEAD'
                base_commit = _output(root, 'merge-base', branch, target_ref, check=False) or _commit(checkout, 'HEAD')
                fields = {'repo_root': root, 'worktree_path': checkout, 'branch_name': branch,
                          'base_ref': target or 'HEAD', 'base_commit': base_commit,
                          'host': hosts.pop() if len(hosts) == 1 else 'codex', 'channel': None}
            # A different checkout or a terminal row is never overwritten or resurrected.
            if store.get_worktree(sid):
                return None
            meta.update(auto_merge_armed=False, recovered_from=source, recovered_at=time.time())
            try:
                file_count, size_bytes = _estimate_checkout(root, _commit(checkout, 'HEAD'))
            except (OSError, WorktreeError, ValueError):
                file_count, size_bytes = 0, 0
            row = store.create_worktree(sid, **fields, managed_by_tower=True, status='active', meta=meta,
                                        size_bytes=size_bytes, file_count=file_count)
            if row:
                if manifest:
                    timestamps = {key: manifest[key] for key in ('created_at', 'updated_at')
                                  if isinstance(manifest.get(key), (int, float))}
                    if timestamps:
                        with store._write() as conn:
                            conn.execute('UPDATE session_worktrees SET ' + ', '.join(key + '=?' for key in timestamps)
                                         + ' WHERE session_id=?', (*timestamps.values(), sid))
                        row = store.get_worktree(sid)
                write_worktree_manifest(row)
                project_groups.invalidate_git_root_cache()
            return row
    except (OSError, WorktreeError, ValueError, TypeError, sqlite3.Error) as exc:
        _LOG.warning('Cannot recover managed worktree %s: %s', worktree_path, exc)
        return None


def recover_untracked_worktrees(store, data_dir=None):
    known_paths = {row['worktree_path'] for row in store.list_worktrees()}
    root = _worktrees_root(data_dir, store)
    recovered = []
    if not root.is_dir():
        return recovered
    for bucket in sorted(root.iterdir()):
        if bucket.name.startswith('.') or bucket.is_symlink() or not bucket.is_dir():
            continue
        for checkout in sorted(bucket.iterdir()):
            if checkout.name.startswith('.') or checkout.is_symlink() or not checkout.is_dir():
                continue
            existed = str(checkout) in known_paths
            row = recover_managed_worktree_path(store, checkout, data_dir=data_dir)
            if row and not existed:
                recovered.append(row)
                known_paths.add(row['worktree_path'])
    return recovered


def _git_paths(output):
    return [os.fsdecode(path) for path in output.split(b'\0') if path]


def dirty_files(cwd):
    """Read tracked and untracked changes without refreshing the on-disk index."""
    status = _git(cwd, 'status', '--porcelain=v1', '-z', '--no-renames', '--untracked-files=all')
    return [entry[3:] for entry in _git_paths(status.stdout)]


def dirty_file_summary(cwd, limit=20):
    """Return a bounded path list and the total number of dirty paths."""
    files = dirty_files(cwd)
    return {'files': files[:max(0, limit)], 'count': len(files)}


def _ongoing_git_operation(cwd):
    git_dir = Path(_output(cwd, 'rev-parse', '--absolute-git-dir'))
    markers = ('MERGE_HEAD', 'CHERRY_PICK_HEAD', 'REVERT_HEAD', 'rebase-merge', 'rebase-apply', 'sequencer')
    return next((marker for marker in markers if (git_dir / marker).exists()), None)


def _operation_in_progress(cwd):
    return bool(_ongoing_git_operation(cwd))


def _is_secret_filename(name):
    if name == '.env' or name.startswith('.env.'):
        return name not in {'.env.example', '.env.sample', '.env.template'}
    return (
        name in {'id_rsa', 'id_ed25519', 'id_ecdsa', 'id_dsa', '.npmrc', '.pypirc', '.netrc'}
        or name.endswith(('.pem', '.key', '.p12', '.pfx', '.jks', '.keystore'))
        or ('credentials' in name and name.endswith('.json'))
        or ('secret' in name and name.endswith(('.json', '.yml', '.yaml', '.toml', '.txt')))
    )


def scan_unsafe_main_commit_files(repo_root, *, max_untracked_bytes=DEFAULT_AUTO_COMMIT_MAX_UNTRACKED_BYTES) -> dict:
    """Read pending changes without updating the Git index."""
    details = {
        'unsafe_secret_files': [],
        'unignored_artifact_dirs': [],
        'oversized_untracked_files': [],
    }
    root = Path(repo_root)
    status = _git(root, 'status', '--porcelain', '-z', '-uall')
    entries = iter(_git_paths(status.stdout))
    dirty_count = 0
    for entry in entries:
        dirty_count += 1
        change, path = entry[:2], entry[3:]
        # With -z the destination comes first, followed by the original path.
        if 'R' in change or 'C' in change:
            next(entries)
        if 'D' in change:
            continue
        parts = PurePosixPath(path).parts
        name = parts[-1].lower()
        if _is_secret_filename(name):
            details['unsafe_secret_files'].append(path)
        directories = parts[:-1]
        if ('.ui-audit' in directories or '__pycache__' in directories or name.endswith('.pyc')
                or (directories and directories[0] in {'build', 'dist', '.data'})):
            details['unignored_artifact_dirs'].append(path)
        if change == '??':
            file_stat = (root / path).lstat()
            if stat.S_ISREG(file_stat.st_mode) and file_stat.st_size > max_untracked_bytes:
                details['oversized_untracked_files'].append(path)

    blockers = [kind for kind, paths in details.items() if paths]
    return {
        'dirty_count': dirty_count, 'has_changes': bool(dirty_count), 'safe': not blockers,
        'blockers': blockers, 'flagged_files': sorted({path for paths in details.values() for path in paths}),
        'details': details,
    }


def clear_worktree_estimate_cache():
    with _ESTIMATE_LOCK:
        _ESTIMATE_CACHE.clear()


def _estimate_checkout(repo_root, commit):
    key = repo_root, commit
    now = time.monotonic()
    with _ESTIMATE_LOCK:
        cached = _ESTIMATE_CACHE.get(key)
        if cached and now - cached[0] < 60:
            _ESTIMATE_CACHE.move_to_end(key)
            return cached[1]

    file_count = size_bytes = 0
    # Without -z, Git quotes newline and tab characters in file names. Only the
    # fixed-width metadata before the first tab is needed here.
    with _git_stdout(repo_root, 'ls-tree', '-r', '-l', commit) as process:
        for line in process.stdout:
            fields = line.partition(b'\t')[0].split()
            if len(fields) == 4 and fields[1] == b'blob':
                file_count += 1
                size_bytes += int(fields[3])
        if process.wait():
            raise WorktreeError('无法估算 Git 检出体积')

    result = file_count, size_bytes
    with _ESTIMATE_LOCK:
        _ESTIMATE_CACHE[key] = (time.monotonic(), result)
        _ESTIMATE_CACHE.move_to_end(key)
        if len(_ESTIMATE_CACHE) > 128:
            _ESTIMATE_CACHE.popitem(last=False)
    return result


def _disk_free(root):
    for candidate in (root, *root.parents):
        try:
            return shutil.disk_usage(candidate).free
        except FileNotFoundError:
            continue
    raise WorktreeError('无法获取托管目录所在磁盘的可用空间')


def _active_checkouts(repo_root, active_sessions, store):
    main, isolated = [], []
    registered = None
    locations = {}
    sessions = active_sessions.values() if isinstance(active_sessions, dict) else active_sessions or ()
    for session in sessions:
        if session.get('status') in _TERMINAL_SESSIONS:
            continue
        cwd = session.get('cwd') or session.get('worktree_path') or session.get('repo_root')
        if not cwd:
            continue
        # Some App bridges keep the host session attached to the main project
        # while executing in the Worktree bound to its board session ID.
        if registered is None:
            registered = {
                row['session_id']: row for row in store.list_worktrees(
                    repo_root=repo_root, status=('creating', 'active', 'ready_to_merge'),
                ) if row['managed_by_tower']
            }
        sid = session.get('session_id') or session.get('id')
        if sid in registered:
            isolated.append(session)
            continue
        if cwd not in locations:
            locations[cwd] = _checkout_roots(cwd)
        main_root, checkout = locations[cwd]
        if main_root == repo_root:
            (main if checkout == repo_root else isolated).append(session)
    return main, isolated


def preflight_worktree(repo_root, *, base_ref=None, active_sessions=None, store=None,
                       data_dir=None, thresholds=None):
    """Estimate checkout size and classify same-repo sessions before any checkout."""
    root = resolve_repo_root(repo_root)
    if root is None:
        return {'is_git_repo': False, 'default_enable_worktree': False, 'main_concurrency_warning': False}
    store = store if store is not None else get_worktree_store(data_dir)
    ref = base_ref or 'HEAD'
    if base_ref is None:
        commit = _commit(root, ref, check=False)
        if not commit:
            return {
                'is_git_repo': False,
                'unborn_head': True,
                'default_enable_worktree': False,
                'main_concurrency_warning': False,
            }
    else:
        commit = _commit(root, ref)
    file_count, size_bytes = _estimate_checkout(root, commit)
    disk_free = _disk_free(_worktrees_root(data_dir, store))
    managed_total = store.managed_total_bytes()
    preference = store.get_repo_preference(root)
    main, isolated = _active_checkouts(root, active_sessions, store)
    dirt = dirty_files(root)
    limits = {**DEFAULT_THRESHOLDS, **(thresholds or {})}
    reasons = []
    if size_bytes >= limits['max_checkout_bytes']:
        reasons.append('预计检出体积达到大仓阈值')
    if file_count >= limits['max_tracked_files']:
        reasons.append('预计检出文件数量达到大仓阈值')
    ratio_exceeded = size_bytes > disk_free * limits['max_disk_free_ratio']
    remaining_low = disk_free - size_bytes < limits['min_remaining_disk_bytes']
    if ratio_exceeded:
        reasons.append('预计检出体积超过可用磁盘空间的占比上限')
    if remaining_low:
        reasons.append('检出后可用磁盘空间低于最低余量')
    if managed_total + size_bytes > limits['max_total_quota_bytes']:
        reasons.append('创建后预计超过托管 Worktree 总配额')
    force_confirm = ratio_exceeded or remaining_low
    return {
        'is_git_repo': True, 'repo_root': root, 'current_branch': _branch(root),
        'base_ref': ref, 'base_commit': commit, 'tracked_file_count': file_count,
        'estimated_checkout_bytes': size_bytes, 'disk_free_bytes': disk_free,
        'managed_total_bytes': managed_total, 'main_dirty': bool(dirt), 'main_dirty_files': dirt,
        'repo_preference': preference, 'active_main_sessions': main,
        'active_worktree_sessions': isolated, 'default_enable_worktree': bool(main or isolated),
        'main_concurrency_warning': bool(main), 'force_confirm_low_disk': force_confirm,
        'needs_disk_confirm': force_confirm or bool(reasons and not preference),
        'confirm_reasons': reasons, 'git_history_shared': True,
    }


def _repo_key(root):
    return hashlib.sha256(os.fsencode(root)).hexdigest()[:24]


def _mkdir_owned(path):
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.is_symlink() or path.stat().st_uid != os.getuid():
        raise WorktreeError('托管 Worktree 目录的路径或所有者无效')


@contextmanager
def _repo_lock(repo_root, worktrees_root):
    """Serialize Tower's mutations in one repository across board processes."""
    _mkdir_owned(worktrees_root)
    locks = worktrees_root / '.locks'
    _mkdir_owned(locks)
    fd = os.open(locks / _repo_key(repo_root), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _remote_sync_receipt():
    return {
        'ok': True, 'state': 'skipped', 'branch': None, 'upstream': None, 'remote': None,
        'remote_branch': None, 'before_commit': None, 'remote_commit': None, 'commit': None,
        'pulled': False, 'pushed': False, 'merge_mode': None, 'reason': None, 'blocker': None,
        'message': '', 'error_detail': None, 'at': time.time(),
    }


def _deploy_upstream(root, branch, receipt):
    remote = _output(root, 'config', '--get', '--', f'branch.{branch}.remote', check=False)
    merge_ref = _output(root, 'config', '--get', '--', f'branch.{branch}.merge', check=False)
    valid_branch = (merge_ref.startswith('refs/heads/')
                    and _git(root, 'check-ref-format', merge_ref, check=False).returncode == 0)
    remote_branch = merge_ref.removeprefix('refs/heads/') if valid_branch else None
    receipt.update(remote=remote or None, remote_branch=remote_branch,
                   upstream=f'{remote}/{remote_branch}' if remote and remote_branch else None)
    if remote == '.':
        receipt.update(reason='local_upstream', message='主干跟踪本地分支，已跳过远端同步')
    elif not remote and not _output(root, 'remote'):
        receipt.update(reason='no_remote', message='仓库未配置 Git 远端，已跳过远端同步')
    elif not remote or not valid_branch:
        receipt.update(reason='no_upstream', message='主干未配置有效远端上游，已跳过远端同步')
    else:
        return remote, merge_ref
    return None, None


def _active_session_details(sessions):
    if not isinstance(sessions, (list, tuple)):
        return None
    return ', '.join(
        str(session.get('session_id') or session.get('title') or '') if isinstance(session, dict) else str(session)
        for session in sessions[:3]
    ) or None


def _deploy_checkout_error(root, branch, commit, expected_branch, expected_commit, active_main_fn=None):
    if (not branch or not commit or expected_branch and branch != expected_branch
            or expected_commit and commit != expected_commit):
        return f'当前分支：{branch or "未检出分支"}；HEAD：{commit or "不可用"}\n预期分支：{expected_branch}；HEAD：{expected_commit}'
    if active_main_fn is not None and (busy := active_main_fn(root)):
        message = '主仓有活跃会话或同步执行权已变化'
        return f'{message}：{sessions}' if (sessions := _active_session_details(busy)) else message
    if operation := _ongoing_git_operation(root):
        return f'主仓有未完成的 Git 操作：{operation}'
    dirt = dirty_file_summary(root)
    if dirt['count']:
        return '\n'.join([f'主仓存在 {dirt["count"]} 个未提交文件', *dirt['files']])
    return None


def _push_deploy_commit(root, branch, remote, merge_ref, commit, timeout, *, receipt=None):
    upstream = _output(root, 'for-each-ref', '--format=%(refname)%09%(upstream)', '--', _local_ref(branch))
    tracking_ref = dict(line.split('\t', 1) for line in upstream.splitlines()).get(_local_ref(branch), '')
    if not tracking_ref.startswith('refs/remotes/') or _git(
            root, 'check-ref-format', tracking_ref, check=False).returncode:
        tracking_ref = None
    previous = _commit(root, tracking_ref, check=False) if tracking_ref else None
    result = _git(root, 'push', '--porcelain', '--no-force', '--no-follow-tags', '--recurse-submodules=no',
                  '--', remote, f'{commit}:{merge_ref}', check=False, timeout=timeout)
    if result.returncode:
        if receipt is not None:
            receipt['error_detail'] = sanitize_error_detail(_git_failure_text(result))
        # Porcelain distinguishes concurrent branch updates from hook and protected-branch rejections.
        rejected = f'!\t{commit}:{merge_ref}\t[rejected] '
        retry = any(line in (rejected + '(non-fast-forward)', rejected + '(fetch first)')
                    for line in os.fsdecode(result.stdout).splitlines())
        return False, retry
    if tracking_ref:
        # Push normally updates this ref itself. Fence the fallback against concurrent fetches.
        _git(root, 'update-ref', '--no-deref', '--', tracking_ref, commit, previous or '0' * len(commit), check=False)
    return True, False


def _fetch_deploy_commit(root, remote, merge_ref, timeout):
    refs = _git(root, 'ls-remote', '--heads', '--', remote, merge_ref, timeout=timeout).stdout.splitlines()
    if not any(line.partition(b'\t')[2] == os.fsencode(merge_ref) for line in refs):
        return None
    # A per-fetch ref avoids consuming FETCH_HEAD from a concurrent Git operation.
    fetched_ref = f'refs/tower/deploy-fetch/{uuid.uuid4().hex}'
    try:
        _git(root, 'fetch', '--no-tags', '--no-prune', '--no-prune-tags', '--no-recurse-submodules',
             '--no-write-fetch-head', '--',
             remote, f'{merge_ref}:{fetched_ref}', timeout=timeout)
        return _commit(root, fetched_ref)
    finally:
        _git(root, 'update-ref', '-d', '--', fetched_ref, check=False)


def sync_main_with_remote_before_deploy(repo_root, *, expected_branch=None, expected_commit=None, active_main_fn=None,
                                        store=None, data_dir=None, timeout=120, max_attempts=2) -> dict:
    """Bring the checked-out main branch and its configured upstream to one deployable commit."""
    receipt = _remote_sync_receipt()

    def blocked(blocker, message, detail=None):
        return {**receipt, 'ok': False, 'state': 'blocked', 'blocker': blocker, 'message': message,
                'error_detail': sanitize_error_detail(detail) or receipt['error_detail'] or message}

    try:
        root = resolve_repo_root(repo_root)
        if not root:
            return blocked('invalid_repo', '未找到部署对应的 Git 主目录')
        branch, head = _branch(root), _commit(root, 'HEAD', check=False)
        receipt.update(branch=branch, before_commit=head or None, commit=head or None)
        if detail := _deploy_checkout_error(root, branch, head, expected_branch, expected_commit, active_main_fn):
            return blocked('main_checkout_changed', '主仓状态已变化，无法同步远端，请检查后重试部署', detail)
        remote, merge_ref = _deploy_upstream(root, branch, receipt)
        if not remote:
            return receipt
        locks = _worktrees_root(data_dir, store)
        attempts = max(1, max_attempts)
        for attempt in range(attempts):
            try:
                remote_commit = _fetch_deploy_commit(root, remote, merge_ref, timeout)
            except WorktreeError as exc:
                return blocked('remote_fetch_failed', '部署前读取或拉取远端上游失败，请检查远端配置、网络与访问权限', exc)
            receipt['remote_commit'] = remote_commit
            with _repo_lock(root, locks):
                current_branch, current_head = _branch(root), _commit(root, 'HEAD', check=False)
                detail = _deploy_checkout_error(root, current_branch, current_head, branch, head, active_main_fn)
                if detail or _deploy_upstream(root, branch, {}) != (remote, merge_ref):
                    return blocked('main_checkout_changed', '同步期间主仓或上游设置已变化，请检查后重试部署',
                                   detail or f'预期上游：{remote} {merge_ref}')
                if head == remote_commit:
                    return {**receipt, 'state': 'synced' if receipt['pulled'] else 'up_to_date',
                            'message': '主干与远端上游已对齐', 'error_detail': None}
                if remote_commit and not _ancestor(root, remote_commit, head):
                    mode = 'ff-only' if _ancestor(root, head, remote_commit) else 'merge'
                    if mode == 'merge':
                        common = _git(root, 'merge-base', '--', head, remote_commit, check=False)
                        if common.returncode == 1:
                            return blocked('unrelated_histories', '本地主干与远端上游没有共同祖先，已阻止部署',
                                           _git_failure_text(common) or f'本地提交：{head}\n远端提交：{remote_commit}')
                        if common.returncode != 0:
                            return blocked('remote_merge_failed', '无法判断本地主干与远端上游的共同祖先',
                                           _git_failure_text(common))
                    try:
                        _merge_in_main(root, mode, remote_commit, None, receipt['upstream'])
                    except _MainMergeConflict as exc:
                        return blocked('remote_merge_conflict', '部署前合并远端上游发生冲突，已回滚主干合并', exc)
                    except WorktreeError as exc:
                        return blocked('remote_merge_failed', '部署前合并远端上游失败，请核对主仓 Git 状态', exc)
                    head = _commit(root, 'HEAD')
                    receipt.update(commit=head, pulled=True, merge_mode=mode)
                    if mode == 'ff-only':
                        return {**receipt, 'state': 'synced', 'message': f'主干已快进到远端提交 {head[:8]}',
                                'error_detail': None}
            receipt['error_detail'] = None
            try:
                pushed, retry = _push_deploy_commit(root, branch, remote, merge_ref, head, timeout, receipt=receipt)
            except WorktreeError as exc:
                receipt['error_detail'] = sanitize_error_detail(exc)
                pushed, retry = False, False
            if pushed:
                return {**receipt, 'state': 'synced' if receipt['pulled'] else 'pushed', 'pushed': True,
                        'message': f'部署目标 {head[:8]} 已推送至远端上游'}
            if not retry or attempt + 1 == attempts:
                message = '远端上游持续更新，部署前推送失败，请重试部署' if retry else (
                    '部署前推送远端上游失败，请检查网络、写权限及分支保护')
                return blocked('remote_push_failed', message)
    except (WorktreeError, OSError) as exc:
        return blocked('git_error', '部署前远端同步异常，请核对主仓 Git 状态', exc)


def push_main_to_remote(repo_root, *, expected_branch=None, expected_commit=None, store=None, data_dir=None,
                        timeout=120) -> dict:
    """Push a post-deployment commit without merging code that has yet to be deployed."""
    receipt = _remote_sync_receipt()

    def blocked(message, detail=None):
        return {**receipt, 'ok': False, 'state': 'blocked', 'blocker': 'remote_push_failed', 'message': message,
                'error_detail': sanitize_error_detail(detail) or receipt['error_detail'] or message}

    try:
        root = resolve_repo_root(repo_root)
        if not root:
            return blocked('未找到部署对应的 Git 主目录，无法推送部署后的提交')
        with _repo_lock(root, _worktrees_root(data_dir, store)):
            branch, head = _branch(root), _commit(root, 'HEAD', check=False)
            receipt.update(branch=branch, before_commit=head or None, commit=head or None)
            if detail := _deploy_checkout_error(root, branch, head, expected_branch, expected_commit):
                return blocked('部署后主仓状态已变化，请核对分支、提交和工作区后重试', detail)
            remote, merge_ref = _deploy_upstream(root, branch, receipt)
        if not remote:
            return receipt
        pushed, retry = _push_deploy_commit(root, branch, remote, merge_ref, head, timeout, receipt=receipt)
        if pushed:
            return {**receipt, 'state': 'pushed', 'pushed': True, 'message': f'部署后提交 {head[:8]} 已推送至远端上游'}
        if retry:
            return blocked('部署后推送失败：远端上游已有新提交，请在下次部署前同步')
    except (WorktreeError, OSError) as exc:
        receipt['error_detail'] = sanitize_error_detail(exc)
    return blocked('部署后推送远端上游失败，请检查网络、写权限及分支保护')


def auto_commit_main_after_deploy(repo_root, *, active_main_fn=None, commit_message=None, expected_branch=None,
                                  max_untracked_bytes=DEFAULT_AUTO_COMMIT_MAX_UNTRACKED_BYTES,
                                  store=None, data_dir=None) -> dict:
    """Record a verified full deployment as one local commit in the primary checkout."""
    root = resolve_repo_root(repo_root)
    branch = None

    def blocked(blocker, message, *, blockers=None, flagged_files=None, error_detail=None):
        return {
            'ok': False, 'state': 'blocked', 'blocker': blocker, 'blockers': blockers or [blocker],
            'flagged_files': flagged_files or [], 'branch': branch, 'commit': None, 'pushed': False, 'message': message,
            'error_detail': sanitize_error_detail(error_detail),
        }

    def clean():
        return {
            'ok': True, 'state': 'skipped', 'reason': 'clean', 'branch': branch,
            'commit': _commit(root, 'HEAD', check=False) or None, 'pushed': False,
            'message': '主干工作区已干净，无需自动提交',
        }

    if not root:
        return blocked('invalid_repo', '未找到部署对应的 Git 主目录')
    with _repo_lock(root, _worktrees_root(data_dir, store)):
        branch = _branch(root)
        if operation := _ongoing_git_operation(root):
            return blocked('main_operation_in_progress', '主目录仍有未完成的 Git 操作，已跳过部署后自动提交',
                           error_detail=operation)
        if not branch or (expected_branch and branch != expected_branch):
            return blocked('branch_mismatch', '主目录当前分支与部署分支不符，已跳过部署后自动提交')
        # Fast clean-tree check: if there are no uncommitted changes at all, skip immediately
        # without blocking on active main sessions or running the heavier unsafe-file scanner.
        if not _output(root, 'status', '--porcelain', '--untracked-files=normal', check=False).strip():
            return clean()
        if active_main_fn is not None and (busy := active_main_fn(root)):
            return blocked('main_checkout_busy', '主目录仍有其他活跃会话，已跳过部署后自动提交以免混入未完成改动',
                           error_detail=_active_session_details(busy))
        scan = scan_unsafe_main_commit_files(root, max_untracked_bytes=max_untracked_bytes)
        if not scan['has_changes']:
            return clean()
        if not scan['safe']:
            return blocked(
                scan['blockers'][0],
                '部署后全量自动提交已阻断：发现疑似敏感文件、未忽略临时目录或超大文件，请补进 .gitignore 或清理后再提交',
                blockers=scan['blockers'], flagged_files=scan['flagged_files'][:20],
            )

        index = Path(root) / _output(root, 'rev-parse', '--git-path', 'index')
        with tempfile.TemporaryDirectory(prefix='tower-auto-commit-', dir=index.parent) as temp_dir:
            original_index = Path(temp_dir) / 'index'
            if index.exists():
                shutil.copy2(index, original_index)
            try:
                _git(root, 'add', '-A', '--', '.')
                staged = _git(root, 'diff', '--cached', '--quiet', check=False)
                if staged.returncode == 0:
                    return clean()
                if staged.returncode != 1:
                    raise WorktreeError('无法读取部署后自动提交的暂存结果')
                msg = commit_message or f'chore(deploy): align main after full deployment ({branch})'
                _git(root, 'commit', '-m', msg, timeout=120)
            except WorktreeError as exc:
                try:
                    _git(root, 'reset', '--mixed', 'HEAD', check=False)
                finally:
                    # Recover pre-existing staged content, including partial staging.
                    if original_index.exists():
                        original_index.replace(index)
                    else:
                        index.unlink(missing_ok=True)
                return blocked('commit_failed', '部署后自动提交失败，已恢复暂存区并保留工作区改动', error_detail=exc)

        new_head = _commit(root, 'HEAD')
        return {
            'ok': True, 'state': 'committed', 'branch': branch, 'commit': new_head,
            'file_count': scan['dirty_count'], 'pushed': False,
            'message': f'已自动全量提交主干 {branch}（{new_head[:8]}，未自动推送远端）',
        }


def _local_ref(branch):
    return branch if branch.startswith('refs/heads/') else 'refs/heads/' + branch


def _local_branch(root, branch):
    if not branch or branch.startswith('-'):
        return None
    ref = _local_ref(branch)
    if _git(root, 'check-ref-format', ref, check=False).returncode == 0 and _commit(root, ref, check=False):
        return ref.removeprefix('refs/heads/')
    return None


def _unique_branch(root, session_id, title):
    short_id = re.sub(r'[^a-zA-Z0-9]', '', session_id)[:10] or uuid.uuid4().hex[:10]
    slug = re.sub(r'[^a-z0-9]+', '-', (title or '').lower()).strip('-')[:40].rstrip('-') or 'session'
    stem = f'tower/{short_id}-{slug}'
    candidate = stem
    used = set(_output(root, 'for-each-ref', '--format=%(refname)', 'refs/heads/tower').splitlines())
    while any(ref == _local_ref(candidate) or ref.startswith(_local_ref(candidate) + '/') for ref in used):
        candidate = f'{stem}-{uuid.uuid4().hex[:8]}'
    return candidate


def create_worktree(repo_root, *, session_id, title='', host='codex', channel=None,
                    base_ref=None, store=None, data_dir=None, meta=None, auto_merge_on_complete=True,
                    auto_deploy_after_merge=True):
    """Create a clean checkout pinned to the resolved base commit and persist its identity.

    A successful result contains the store record plus `ok`. A failed Git
    operation returns `ok=False` with an error and keeps a broken store record
    if the session had already been reserved.
    """
    root = resolve_repo_root(repo_root)
    if root is None:
        return {'ok': False, 'error': '所选目录不属于 Git 仓库'}
    store = store if store is not None else get_worktree_store(data_dir)
    if not isinstance(session_id, str) or not session_id:
        raise ValueError('session_id is required')
    worktrees_root = _worktrees_root(data_dir, store)
    with _repo_lock(root, worktrees_root):
        existing = store.get_worktree(session_id)
        if existing:
            if (existing['repo_root'] == root and existing['status'] in ('active', 'ready_to_merge')
                    and _valid_managed_checkout(existing, worktrees_root)):
                write_worktree_manifest(existing)
                return {**existing, 'ok': True}
            return {'ok': False, 'error': '该会话已有 Worktree 记录', 'record': existing}

        ref = base_ref or 'HEAD'
        try:
            if base_ref is None:
                commit = _commit(root, ref, check=False)
                if not commit:
                    return {'ok': False, 'error': '所选 Git 仓库尚无任何提交，无法创建 Worktree'}
            else:
                commit = _commit(root, ref)
            file_count, size_bytes = _estimate_checkout(root, commit)
            branch = _unique_branch(root, session_id, title)
        except WorktreeError as exc:
            return {'ok': False, 'error': str(exc)}
        bucket = worktrees_root / _repo_key(root)
        _mkdir_owned(bucket)
        path = bucket / uuid.uuid4().hex
        metadata = {**(meta or {}), 'title': title or (meta or {}).get('title') or '', 'default_target_branch': _local_branch(root, ref) or _branch(root),
                    'auto_merge_on_complete': bool(auto_merge_on_complete),
                    'auto_deploy_after_merge': bool(auto_deploy_after_merge)}
        row = store.create_worktree(
            session_id, repo_root=root, worktree_path=str(path), branch_name=branch,
            base_ref=ref, base_commit=commit, host=host, channel=channel, status='creating',
            managed_by_tower=True, size_bytes=size_bytes, file_count=file_count, meta=metadata,
        )
        if row is None:
            return {'ok': False, 'error': '该会话已有 Worktree 记录'}

        result = None
        try:
            result = _git(root, 'worktree', 'add', '-b', branch, '--', str(path), commit,
                          check=False, timeout=600)
            if result.returncode:
                raise WorktreeError(result.stderr.decode('utf-8', 'replace').strip() or 'Git Worktree 创建失败')
            row = store.update_worktree(session_id, expected_status='creating', status='active')
            if row is None:
                raise WorktreeError('无法保存已创建的 Worktree')
            write_worktree_manifest(row)
            return {**row, 'ok': True}
        except Exception as exc:
            cleanup_error = None
            try:
                registered = any(checkout == str(path) for checkout, _ in _checkouts(root))
                if registered:
                    _git(root, 'worktree', 'remove', '--force', '--', str(path))
                elif path.is_dir() and not path.is_symlink():
                    shutil.rmtree(path)
                # Git can leave the new branch behind after checkout or hook failure.
                if registered or (result is not None and
                                  b'Preparing worktree (new branch ' in result.stderr and
                                  b'already exists' not in result.stderr):
                    _git(root, 'update-ref', '-d', '--', _local_ref(branch), commit)
            except (WorktreeError, OSError) as rollback_exc:
                cleanup_error = str(rollback_exc)
            broken = store.update_worktree(
                session_id, expected_status='creating', status='broken',
                size_bytes=size_bytes if path.exists() else 0,
                meta={**metadata, 'error': str(exc), 'cleanup_error': cleanup_error},
            )
            return {'ok': False, 'error': str(exc), 'record': broken}
        finally:
            project_groups.invalidate_git_root_cache()


def recreate_cleaned_worktree(session_id, *, store=None, data_dir=None, title='', base_ref=None):
    """Recreate a fresh active worktree for a session whose previous Tower worktree was cleaned.

    Preserves the session's auto-merge/auto-deploy/target-branch preferences while checking out
    a brand-new branch and directory from the latest target commit, so resuming an older
    worktree session never silently falls back to editing the main repository.
    """
    store = store if store is not None else get_worktree_store(data_dir)
    if not isinstance(session_id, str) or not session_id:
        raise ValueError('session_id is required')
    existing = store.get_worktree(session_id)
    if not existing:
        return {'ok': False, 'error': '该会话没有 Worktree 记录'}
    root = resolve_repo_root(existing['repo_root'])
    if root is None:
        return {'ok': False, 'error': '原 Git 仓库目录已不可用', 'record': existing}
    worktrees_root = _worktrees_root(data_dir, store)
    with _repo_lock(root, worktrees_root):
        existing = store.get_worktree(session_id)
        if not existing:
            return {'ok': False, 'error': '该会话没有 Worktree 记录'}
        if (existing['repo_root'] == root and existing['status'] in ('active', 'ready_to_merge')
                and _valid_managed_checkout(existing, worktrees_root)):
            return {**existing, 'ok': True}
        if not existing['managed_by_tower'] or existing['status'] != 'cleaned':
            return {'ok': False, 'error': '该会话的 Worktree 当前状态不支持自动重建', 'record': existing}

        old_meta = dict(existing.get('meta') or {})
        preferred_ref = base_ref or old_meta.get('default_target_branch') or existing.get('base_ref') or 'HEAD'
        ref = preferred_ref
        try:
            commit = _commit(root, ref, check=False)
            if not commit:
                ref = 'HEAD'
                commit = _commit(root, ref, check=False)
            if not commit:
                return {'ok': False, 'error': '所选 Git 仓库尚无任何提交，无法重建 Worktree', 'record': existing}
            file_count, size_bytes = _estimate_checkout(root, commit)
            eff_title = title or old_meta.get('title') or ''
            branch = _unique_branch(root, session_id, eff_title)
        except WorktreeError as exc:
            return {'ok': False, 'error': str(exc), 'record': existing}

        bucket = worktrees_root / _repo_key(root)
        _mkdir_owned(bucket)
        path = bucket / uuid.uuid4().hex
        preserved_meta = {}
        for key in ('bound_session_id', 'default_target_branch', 'auto_merge_on_complete', 'auto_deploy_after_merge', 'claude_trusted', 'title'):
            if key in old_meta:
                preserved_meta[key] = old_meta[key]
        preserved_meta['default_target_branch'] = _local_branch(root, ref) or old_meta.get('default_target_branch') or _branch(root)
        if eff_title and 'title' not in preserved_meta:
            preserved_meta['title'] = eff_title

        result = None
        try:
            result = _git(root, 'worktree', 'add', '-b', branch, '--', str(path), commit,
                          check=False, timeout=600)
            if result.returncode:
                raise WorktreeError(result.stderr.decode('utf-8', 'replace').strip() or 'Git Worktree 重建失败')
            row = store.update_worktree(
                session_id,
                expected_status='cleaned',
                worktree_path=str(path),
                branch_name=branch,
                base_ref=ref,
                base_commit=commit,
                status='active',
                size_bytes=size_bytes,
                file_count=file_count,
                cleaned_at=None,
                meta=preserved_meta,
            )
            if row is None:
                raise WorktreeError('无法保存重建的 Worktree 记录')
            write_worktree_manifest(row)
            return {**row, 'ok': True}
        except Exception as exc:
            try:
                registered = any(checkout == str(path) for checkout, _ in _checkouts(root))
                if registered:
                    _git(root, 'worktree', 'remove', '--force', '--', str(path))
                elif path.is_dir() and not path.is_symlink():
                    shutil.rmtree(path)
                if registered or (result is not None and
                                  b'Preparing worktree (new branch ' in result.stderr and
                                  b'already exists' not in result.stderr):
                    _git(root, 'update-ref', '-d', '--', _local_ref(branch), commit)
            except (WorktreeError, OSError):
                pass
            return {'ok': False, 'error': str(exc), 'record': existing}
        finally:
            project_groups.invalidate_git_root_cache()


def inspect_external_worktree(cwd, *, data_dir=None):
    """Describe a user-owned linked worktree without registering or modifying it."""
    repo_root, checkout = _checkout_roots(cwd)
    if not checkout or checkout == repo_root or Path(checkout).is_relative_to(_worktrees_root(data_dir)):
        return None
    return {
        'repo_root': repo_root, 'worktree_path': checkout, 'branch_name': _branch(checkout),
        'head_commit': _commit(checkout, 'HEAD'), 'managed_by_tower': False,
    }


def _checkout_from_record(record):
    path = record['worktree_path']
    root, checkout = _checkout_roots(path)
    if not checkout or checkout != path or root != record['repo_root'] or root == checkout:
        raise WorktreeError('Worktree 目录已丢失或与记录不符')
    return path


def _valid_managed_checkout(record, worktrees_root):
    path = Path(record['worktree_path'])
    if (not record.get('managed_by_tower') or not path.is_relative_to(worktrees_root)
            or path.resolve() != path or path.parent != worktrees_root / _repo_key(record['repo_root'])):
        return False
    try:
        return _branch(_checkout_from_record(record)) == record['branch_name']
    except WorktreeError:
        return False


def _ancestor(cwd, ancestor, descendant):
    result = _git(cwd, 'merge-base', '--is-ancestor', '--', ancestor, descendant, check=False)
    if result.returncode > 1:
        raise WorktreeError(result.stderr.decode('utf-8', 'replace').strip() or '无法判断 Git 提交关系')
    return result.returncode == 0


def _already_merged(root, branch, head, target, meta):
    return _ancestor(root, head, target) or bool(
        meta.get('merged_target') == branch and meta.get('merged_head') == head
        and meta.get('merged_commit') and _ancestor(root, meta['merged_commit'], target)
    )


def _commit_list(cwd, *revisions, limit=200):
    limit_args = (f'--max-count={limit}',) if limit is not None else ()
    result = _git(cwd, 'log', '-z', *limit_args, '--format=%H%x00%s', *revisions, '--')
    fields = result.stdout.removesuffix(b'\0').split(b'\0') if result.stdout else []
    return [{'commit': os.fsdecode(sha), 'subject': subject.decode('utf-8', 'replace')}
            for sha, subject in zip(fields[::2], fields[1::2])]


def _collect_merge_changes(root, before_commit, head_commit, merged_commit, *,
                           already_merged=False, effective_mode=None):
    """Summarize the source history and the net diff at the target."""
    mechanical_prefixes = ('chore(worktree): auto-save before merge (', 'Squash ',
                           'Merge branch ', 'Merge commit ')
    try:
        commits, files = [], []
        if not already_merged and before_commit != merged_commit:
            # Prefer commits from the source branch, including when squash creates a new commit.
            commits = _commit_list(root, '--no-merges', f'{before_commit}..{head_commit}', limit=None)
            if not commits and head_commit != merged_commit:
                commits = _commit_list(root, '--no-merges', f'{before_commit}..{merged_commit}', limit=None)
            paths = _git(root, 'diff', '--name-only', '-z', before_commit, merged_commit, '--').stdout
            # Git paths can contain non-UTF-8 bytes. The summary is stored as SQLite text.
            files = [path.decode('utf-8', 'replace') for path in paths.split(b'\0') if path]
    except (WorktreeError, OSError):
        return {}

    subject = next((subject for commit in commits if (subject := commit['subject'].strip())
                    and subject != 'Save Worktree changes' and not subject.startswith(mechanical_prefixes)), '')
    empty = not commits and not files
    return {
        'summary': '无新增代码改动' if empty else subject[:160],
        'summary_source': 'empty' if empty else 'commit' if subject else '',
        'commit_count': len(commits), 'file_count': len(files),
        'commits': [{'hash': commit['commit'][:8], 'subject': commit['subject'][:160]} for commit in commits[:12]],
        'files_preview': files[:8], 'auto_saved_only': bool(commits and not subject),
    }


def _already_merged_changes(meta, *, root, target_branch, head_commit, target_commit, cleaned=False):
    prior_merged = bool(cleaned or (
        meta.get('merged_target') == target_branch and meta.get('merged_commit')
        and (not head_commit or meta.get('merged_head') == head_commit)
    ))
    if prior_merged:
        previous = meta.get('last_merge_changes')
        if isinstance(previous, dict) and previous and previous.get('summary_source') != 'empty':
            return dict(previous)
        return {}
    return _collect_merge_changes(root, target_commit, head_commit, target_commit, already_merged=True)


def _unprotected_commits(record, path, head, base):
    meta = record.get('meta') or {}
    root = record['repo_root']
    protected = [base]
    branches = {meta.get('default_target_branch'), meta.get('merged_target'), _branch(root)}
    for branch in branches - {None, record.get('branch_name'), _branch(path)}:
        ref_commit = _commit(root, _local_ref(branch), check=False)
        if ref_commit:
            protected.append(ref_commit)
    merged_head, merged_commit, merged_target = (
        meta.get('merged_head'), meta.get('merged_commit'), meta.get('merged_target'),
    )
    if merged_head and merged_commit and merged_target:
        target = _commit(root, _local_ref(merged_target), check=False)
        if target and _ancestor(root, merged_commit, target):
            protected.append(merged_head)
    return _commit_list(path, head, '--not', *protected, '--remotes')


def get_worktree_status(record):
    path = _checkout_from_record(record)
    branch, head = _branch(path), _commit(path, 'HEAD')
    base = record.get('base_commit') or head
    behind, ahead = map(int, _output(path, 'rev-list', '--left-right', '--count', f'{base}...{head}').split())
    dirt = dirty_files(path)
    unmerged = _unprotected_commits(record, path, head, base)
    file_count, disk_bytes = _estimate_checkout(record['repo_root'], head)
    in_progress = _operation_in_progress(path)
    return {
        'branch_name': branch, 'head_commit': head, 'ahead_count': ahead, 'behind_count': behind,
        'has_uncommitted': bool(dirt or in_progress), 'uncommitted_files': dirt,
        'has_unmerged_unpushed': bool(unmerged), 'unmerged_commits': unmerged,
        'operation_in_progress': in_progress, 'disk_bytes': disk_bytes,
        'disk_bytes_estimated': True, 'file_count': file_count, 'status': record.get('status'),
        'status_summary': 'dirty' if dirt or in_progress else 'unmerged_unpushed' if unmerged else 'clean',
    }


def _literal_path(file_path):
    path = PurePosixPath(file_path)
    if path.is_absolute() or '..' in path.parts or not path.parts or '\0' in file_path:
        raise ValueError('file_path must be relative to the Worktree')
    return path.as_posix()


def _bounded_diff(path, commands, max_chars):
    parts = []
    remaining = max_chars
    for args in commands:
        with _git_stdout(path, *args) as process:
            # Four bytes per Unicode character plus one to detect a longer stream.
            limit = remaining * 4 + 1
            data = process.stdout.read(limit)
            value = data.decode('utf-8', 'replace')
            parts.append(value[:remaining])
            if len(value) > remaining or len(data) == limit:
                return ''.join(parts), True
            if process.wait() not in ((0, 1) if '--no-index' in args else (0,)):
                raise WorktreeError('无法读取 Worktree Diff')
            remaining -= len(value)
    return ''.join(parts), False


def get_worktree_diff(record, *, file_path=None, max_chars=120000):
    path = _checkout_from_record(record)
    base = record.get('base_commit') or _commit(path, 'HEAD')
    target = _literal_path(os.fspath(file_path)) if file_path is not None else None
    literal = [f':(top,literal){target}'] if target is not None else []
    files, commands = [], []
    common = ('-c', 'core.bigFileThreshold=8m', 'diff', '--no-ext-diff', '--no-textconv', '--no-renames')
    revisions_by_kind = (
        ('committed', (base, 'HEAD')),
        ('staged', ('--cached', 'HEAD')),
        ('unstaged', ()),
    )
    for kind, revisions in revisions_by_kind:
        names = _git_paths(_git(path, *common, '--name-only', '-z', *revisions, '--', *literal).stdout)
        files.extend({'path': name, 'kind': kind} for name in names)
        if names:
            commands.append((*common, '--no-color', *revisions, '--', *literal))
    untracked = _git(path, 'ls-files', '--others', '--exclude-standard', '-z', '--', *literal)
    for name in _git_paths(untracked.stdout):
        files.append({'path': name, 'kind': 'untracked'})
        candidate = Path(path) / name
        if (candidate.parent.resolve().is_relative_to(path)
                and (candidate.is_symlink() or candidate.is_file())):
            commands.append((*common, '--no-index', '--no-color', '--', '/dev/null', name))
    diff, truncated = _bounded_diff(path, commands, max(0, min(int(max_chars), 1_000_000)))
    return {
        'base_commit': base, 'commits': _commit_list(path, f'{base}..HEAD'),
        'files': files, 'diff': diff, 'truncated': truncated,
    }


def _legacy_merge_conflicts(root, base, target, head):
    """Older Git can only prove trivial tree merges. Treat overlapping edits conservatively."""
    conflicts, seen = [], set()
    section = b''
    overlap = {b'changed in both', b'added in both', b'removed in local', b'removed in remote'}
    with _git_stdout(root, 'merge-tree', base, target, head) as process:
        for line in process.stdout:
            if not line.startswith(b' '):
                section = line.rstrip(b'\n')
            if section not in overlap:
                continue
            match = re.match(rb'^  (?:base|our|their)\s+[0-7]{6}\s+[0-9a-f]+\s+(.*)$', line)
            if match and match[1] not in seen:
                conflicts.append(os.fsdecode(match[1]))
                seen.add(match[1])
        if process.wait():
            raise WorktreeError('旧版 Git 合并预检失败')
    # The legacy command does not detect renames or all file/directory collisions.
    # If either is present, require a modern preview before changing the target.
    changed = []
    for tip in (target, head):
        renames = _git(root, 'diff', '--find-renames', '--diff-filter=R', '--name-only', '-z', base, tip, '--')
        conflicts.extend(_git_paths(renames.stdout))
        paths = _git(root, 'diff', '--no-renames', '--diff-filter=AMT', '--name-only', '-z', base, tip, '--')
        changed.append(set(_git_paths(paths.stdout)))
    target_paths, worktree_paths = changed
    for paths, opposite in ((target_paths, worktree_paths), (worktree_paths, target_paths)):
        for name in paths:
            for parent in PurePosixPath(name).parents:
                if parent.as_posix() in opposite:
                    conflicts.append(name)
                    conflicts.append(parent.as_posix())
    return sorted(set(conflicts))


def _merge_conflicts(root, base, target, head):
    result = _git(root, 'merge-tree', '--write-tree', '--name-only', '-z', target, head, check=False)
    if result.returncode == 0:
        return [], False
    if result.returncode == 1 and result.stdout:
        # Tree object, NUL-separated conflict names, then a blank field and messages.
        fields = result.stdout.split(b'\0')
        files = []
        for field in fields[1:]:
            if not field:
                break
            files.append(os.fsdecode(field))
        return list(dict.fromkeys(files)), True
    if b'unknown option' in result.stderr or b'usage: git merge-tree' in result.stderr:
        files = _legacy_merge_conflicts(root, base, target, head)
        return files, bool(files)
    raise WorktreeError(result.stderr.decode('utf-8', 'replace').strip() or 'Git 合并预检失败')


def preview_merge(record, *, target_branch=None, mode='auto'):
    """Check mergeability without writing any checkout or index."""
    if mode not in _MERGE_MODES:
        raise ValueError(f'Unsupported merge mode: {mode}')
    root = record['repo_root']
    blockers = []
    result = {
        'can_merge': False, 'can_fast_forward': False, 'blockers': blockers, 'conflict_files': [],
        'target_branch': target_branch, 'target_checked_out_in_main': False, 'mode': mode,
        'main_dirty_files': [], 'main_dirty_count': 0,
    }
    try:
        checkout = _checkout_from_record(record)
        worktree_branch = _branch(checkout)
        if not worktree_branch or worktree_branch != record.get('branch_name'):
            blockers.append('worktree_branch_changed')
        if dirty_files(checkout) or _operation_in_progress(checkout):
            blockers.append('worktree_dirty')

        meta = record.get('meta') or {}
        requested = target_branch or meta.get('default_target_branch') or _branch(root)
        branch = _local_branch(root, requested)
        result['target_branch'] = branch or requested
        if not branch or branch == worktree_branch or branch == record.get('branch_name'):
            blockers.append('invalid_target_branch')
            return result

        target_ref = _local_ref(branch)
        in_main = _output(root, 'symbolic-ref', '--quiet', 'HEAD', check=False) == target_ref
        result['target_checked_out_in_main'] = in_main
        main_dirty = dirty_file_summary(root)
        result.update(main_dirty_files=main_dirty['files'], main_dirty_count=main_dirty['count'])
        if in_main and (main_dirty['count'] or _operation_in_progress(root)):
            blockers.append('main_repo_dirty')

        target, head = _commit(root, target_ref), _commit(checkout, 'HEAD')
        ff = _ancestor(root, target, head)
        already_merged = _already_merged(root, branch, head, target, meta)
        effective_mode = ('ff-only' if ff else 'merge') if mode == 'auto' else mode
        result.update(
            can_fast_forward=ff, target_commit=target, head_commit=head,
            effective_mode=effective_mode, already_merged=already_merged,
        )
        if not already_merged:
            if mode == 'ff-only' and not ff:
                blockers.append('not_fast_forward')
            if any(path != root and ref == target_ref for path, ref in _checkouts(root)):
                blockers.append('target_checked_out_in_other_worktree')
            if not in_main and effective_mode != 'ff-only':
                blockers.append('target_requires_checkout')

            if not ff:
                base = _output(root, 'merge-base', target, head, check=False)
                if not base:
                    blockers.append('unrelated_histories')
                else:
                    files, conflicted = _merge_conflicts(root, base, target, head)
                    result['conflict_files'] = files
                    if conflicted:
                        blockers.append('merge_conflict')
    except WorktreeError as exc:
        blockers.append('git_error')
        result['error'] = str(exc)
    result['can_merge'] = not blockers
    return result


_BLOCKER_MESSAGES = {
    'worktree_dirty': '隔离工作区存在未提交改动或未完成的 Git 操作',
    'worktree_branch_changed': '隔离工作区已切换离开原分支',
    'main_repo_dirty': '主仓目标分支存在未提交改动或未完成的 Git 操作',
    'main_checkout_busy': '请等待主目录上的会话结束后再合并',
    'invalid_target_branch': '请选择有效的本地目标分支',
    'not_fast_forward': '分支已分叉，无法快进合并',
    'target_checked_out_in_other_worktree': '目标分支已在其他 Worktree 检出',
    'target_requires_checkout': '此合并需要提交，请先在主仓检出目标分支',
    'unrelated_histories': '目标分支与隔离分支没有共同提交',
    'merge_conflict': '合并预检发现冲突',
}


def _merge_in_main(root, mode, head, commit_message, branch):
    common = ('-c', 'merge.autoStash=false', 'merge', '--no-overwrite-ignore')
    if mode == 'ff-only':
        _git(root, *common, '--ff-only', '--', head, timeout=120)
        return

    git_dir = Path(_output(root, 'rev-parse', '--absolute-git-dir'))
    try:
        if mode == 'merge':
            message = ('-m', commit_message) if commit_message else ('--no-edit',)
            _git(root, *common, '--no-ff', *message, '--', head, timeout=120)
        else:
            _git(root, *common, '--squash', '--', head, timeout=120)
            staged = _git(root, 'diff', '--cached', '--quiet', check=False)
            if staged.returncode > 1:
                raise WorktreeError('无法读取 squash 合并的暂存结果')
            if staged.returncode == 1:
                _git(root, 'commit', '-m', commit_message or f'Squash {branch}', timeout=120)
    except WorktreeError as exc:
        conflicted = False
        try:
            if mode == 'merge':
                conflicted = bool(_git(root, 'ls-files', '--unmerged', check=False).stdout)
            if (git_dir / 'MERGE_HEAD').exists():
                _git(root, 'merge', '--abort', timeout=120)
            else:
                # Squash and some failed merge hooks leave an updated index without MERGE_HEAD.
                _git(root, 'reset', '--merge', 'HEAD', timeout=120)
            if mode == 'squash':
                (git_dir / 'SQUASH_MSG').unlink(missing_ok=True)
        except (WorktreeError, OSError) as rollback_exc:
            raise WorktreeError(f'{exc}\n主仓合并回滚失败：{rollback_exc}') from rollback_exc
        if conflicted:
            raise _MainMergeConflict(str(exc)) from exc
        raise


def _execute_merge(record, preview, commit_message):
    if preview['already_merged']:
        return preview['target_commit']
    root = record['repo_root']
    checkout = record['worktree_path']
    mode = preview['effective_mode']
    target_ref = _local_ref(preview['target_branch'])
    target, head = preview['target_commit'], preview['head_commit']
    if _commit(checkout, 'HEAD') != head or _commit(root, target_ref) != target:
        raise WorktreeError('分支在合并预检后已变化，请重新预检')
    if dirty_files(checkout) or _operation_in_progress(checkout):
        raise WorktreeError('隔离工作区在合并预检后发生改动')
    if not preview['target_checked_out_in_main']:
        _git(
            root, 'fetch', '--no-tags', '--no-write-fetch-head', '--no-recurse-submodules', '--no-auto-gc',
            '--', '.', f'{head}:{target_ref}', timeout=120,
        )
    else:
        if _output(root, 'symbolic-ref', '--quiet', 'HEAD', check=False) != target_ref:
            raise WorktreeError('主仓在合并预检后已切换分支，请重新预检')
        if dirty_files(root) or _operation_in_progress(root):
            raise _MainCheckoutDirty(_BLOCKER_MESSAGES['main_repo_dirty'])
        _merge_in_main(root, mode, head, commit_message, record['branch_name'])
    return _commit(root, target_ref)


def _find_main_stash(root, marker):
    fields = iter(_output(root, 'stash', 'list', '-z', '--format=%gd%x00%H%x00%gs').split('\0'))
    for ref, oid, subject in zip(fields, fields, fields):
        if subject.endswith(f': {marker}'):
            return ref, oid
    return None, None


def _stash_untracked_candidates(root, stash_oid):
    """Record stash paths that do not exist before apply, including ignored paths."""
    tree = _commit(root, f'{stash_oid}^3', check=False)
    if not tree:
        return {}
    candidates = {}
    for entry in _git_paths(_git(root, 'ls-tree', '-r', '-z', tree).stdout):
        header, name = entry.split('\t', 1)
        mode, kind, oid = header.split()
        path = Path(root) / name
        if kind != 'blob':
            continue
        if (os.path.lexists(path) or path.parent.resolve() != path.parent
                or any(parent.exists() and not parent.is_dir() for parent in path.parents
                       if parent.is_relative_to(root))):
            # Git can restore other paths before reporting this collision, so stop before apply.
            raise WorktreeError(f'主仓已占用暂存中的未跟踪路径：{name}')
        candidates[name] = mode, oid
    return candidates


def _remove_partial_stash_untracked(root, candidates):
    """Remove only new files whose contents match the still-protected stash."""
    for name, (mode, oid) in candidates.items():
        path = Path(root) / name
        if path.parent.resolve() != path.parent or not os.path.lexists(path):
            continue
        if mode == '120000':
            matches = path.is_symlink() and os.fsencode(os.readlink(path)) == _git(root, 'cat-file', 'blob', oid).stdout
        else:
            matches = (
                stat.S_ISREG(path.lstat().st_mode)
                and _output(root, 'hash-object', f'--path={name}', '--', name) == oid
            )
        if matches:
            path.unlink()


def _restore_main_stash(root, marker, stash_oid, *, reset_on_failure):
    receipt = {'stash_preserved': True, 'stash_ref': stash_oid}
    try:
        candidates = _stash_untracked_candidates(root, stash_oid) if reset_on_failure else {}
        try:
            _git(root, 'stash', 'apply', '--index', stash_oid, timeout=120)
        except WorktreeError as exc:
            if reset_on_failure:
                try:
                    _git(root, 'reset', '--merge', 'HEAD', timeout=120)
                    _remove_partial_stash_untracked(root, candidates)
                except (OSError, WorktreeError) as reset_exc:
                    raise WorktreeError(f'{exc}\n主仓暂存还原清理失败：{reset_exc}') from reset_exc
            raise

        ref, oid = _find_main_stash(root, marker)
        if oid != stash_oid:
            raise WorktreeError('暂存已还原，但无法确认可安全删除的 stash 条目')
        _git(root, 'stash', 'drop', ref)
    except (OSError, WorktreeError) as exc:
        return {**receipt, 'stash_error': str(exc)}
    return {'stash_preserved': False, 'stash_ref': None}


def _merge_with_main_stash(record, preview, commit_message):
    root = record['repo_root']
    target_ref = _local_ref(preview['target_branch'])
    if (_output(root, 'symbolic-ref', '--quiet', 'HEAD', check=False) != target_ref
            or _commit(root, target_ref) != preview['target_commit']):
        raise WorktreeError('主仓在合并预检后已变化，请重新预检')
    if _operation_in_progress(root):
        raise _MainCheckoutDirty(_BLOCKER_MESSAGES['main_repo_dirty'])
    if not dirty_files(root):
        return _execute_merge(record, preview, commit_message), {}

    marker = f'Tower worktree integration {uuid.uuid4().hex}'
    try:
        _git(root, 'stash', 'push', '--include-untracked', '-m', marker, timeout=120)
    except WorktreeError as exc:
        _, stash_oid = _find_main_stash(root, marker)
        return None, {'error': str(exc), 'stash_preserved': bool(stash_oid), 'stash_ref': stash_oid}

    _, stash_oid = _find_main_stash(root, marker)
    if not stash_oid:
        if not dirty_files(root):
            return _execute_merge(record, preview, commit_message), {}
        raise _MainCheckoutDirty('Git 未能暂存主仓改动，合回已取消')
    if dirty_files(root):
        receipt = _restore_main_stash(root, marker, stash_oid, reset_on_failure=False)
        return None, {
            'error': '暂存后主仓仍有改动，合回已取消', 'blockers': ['main_repo_dirty'],
            **receipt,
        }
    try:
        merged_commit = _execute_merge(record, preview, commit_message)
    except WorktreeError as exc:
        if (_output(root, 'symbolic-ref', '--quiet', 'HEAD', check=False) == target_ref
                and _commit(root, target_ref, check=False) == preview['target_commit']
                and not _operation_in_progress(root) and not dirty_files(root)):
            receipt = _restore_main_stash(root, marker, stash_oid, reset_on_failure=False)
        else:
            receipt = {'stash_preserved': True, 'stash_ref': stash_oid,
                       'stash_error': '主仓状态已变化，请核对后使用保留的 stash 还原'}
        return None, {'error': str(exc), **receipt}

    return merged_commit, _restore_main_stash(root, marker, stash_oid, reset_on_failure=True)


def merge_worktree(record, *, target_branch=None, mode='auto', commit_dirty=False,
                   commit_message=None, cleanup_after=True, store=None, data_dir=None,
                   deferred_deploy=None, skip_deploy=False, active_main_fn=None, ready_fn=None,
                   stash_main=False):
    """Confirm repository and branch state, merge, and optionally clean the managed checkout."""
    if mode not in _MERGE_MODES:
        raise ValueError(f'Unsupported merge mode: {mode}')
    if not record.get('managed_by_tower'):
        return {'ok': False, 'error': '该 Worktree 由用户管理'}
    store = store if store is not None else get_worktree_store(data_dir)
    worktrees_root = _worktrees_root(data_dir, store)
    root = record['repo_root']
    with _repo_lock(root, worktrees_root):
        current = store.get_worktree(record['session_id'])
        if not current or current['repo_root'] != root:
            return {'ok': False, 'error': '未找到该仓库的托管 Worktree 记录'}
        record = current
        cleaned = record['status'] == 'cleaned' and deferred_deploy is not None
        if not cleaned and not _valid_managed_checkout(record, worktrees_root):
            return {'ok': False, 'error': '托管 Worktree 路径或分支与记录不符'}
        stash_receipt = {}
        try:
            if ready_fn and not ready_fn():
                return {'ok': False, 'error': '请等待会话结束后再操作 Worktree',
                        'blockers': ['worktree_session_running']}
            meta = record['meta']
            if deferred_deploy is not None:
                requested = target_branch or (meta.get('merged_target') if cleaned else None)
                branch = _local_branch(root, requested or meta.get('default_target_branch') or _branch(root))
                blocker = ''
                if not branch or branch == record['branch_name']:
                    blocker = 'invalid_target_branch'
                elif _branch(root) != branch:
                    blocker = 'target_requires_checkout'
                elif active_main_fn and active_main_fn(root):
                    blocker = 'main_checkout_busy'
                elif _operation_in_progress(root) or ((not stash_main or cleaned) and dirty_files(root)):
                    blocker = 'main_repo_dirty'
                if blocker:
                    return {'ok': False, 'blockers': [blocker], 'error': _BLOCKER_MESSAGES[blocker]}
                target_branch = branch
            if cleaned:
                target = _commit(root, 'HEAD')
                if (target_branch != meta.get('merged_target') or not meta.get('merged_commit')
                        or not _ancestor(root, meta['merged_commit'], target)):
                    return {'ok': False, 'error': '目标分支已缺少原合回提交，请核对后再部署',
                            'blockers': ['invalid_target_branch']}
                preview = {'target_branch': target_branch, 'head_commit': meta.get('merged_head'),
                           'target_commit': target,
                           'already_merged': True, 'target_checked_out_in_main': True}
                merged_commit = target
            else:
                checkout = record['worktree_path']
                if commit_dirty and dirty_files(checkout) and not _operation_in_progress(checkout):
                    _git(checkout, 'add', '-A', '--', '.')
                    _git(checkout, 'commit', '-m', commit_message or 'Save Worktree changes', timeout=120)
                preview = preview_merge(record, target_branch=target_branch, mode=mode)
                can_stash = (
                    stash_main and preview['blockers'] == ['main_repo_dirty']
                    and preview['main_dirty_count'] and not _operation_in_progress(root)
                )
                if not preview['can_merge'] and not can_stash:
                    error = preview.get('error') or _BLOCKER_MESSAGES.get(preview['blockers'][0])
                    return {**preview, 'ok': False, 'error': error}
                if preview['target_checked_out_in_main'] and active_main_fn and active_main_fn(root):
                    return {'ok': False, 'error': _BLOCKER_MESSAGES['main_checkout_busy'],
                            'blockers': ['main_checkout_busy']}
                if ready_fn and not ready_fn():
                    return {'ok': False, 'error': '请等待会话结束后再操作 Worktree',
                            'blockers': ['worktree_session_running']}
                if can_stash:
                    merged_commit, stash_receipt = _merge_with_main_stash(record, preview, commit_message)
                    if merged_commit is None:
                        return {**preview, 'ok': False, **stash_receipt}
                    preview.update(can_merge=True, blockers=[])
                else:
                    merged_commit = _execute_merge(record, preview, commit_message)
        except _MainCheckoutDirty as exc:
            return {'ok': False, 'blockers': ['main_repo_dirty'], 'error': str(exc)}
        except WorktreeError as exc:
            return {'ok': False, 'error': str(exc)}

        if preview['already_merged']:
            merge_changes = _already_merged_changes(
                meta, cleaned=cleaned, root=root, target_branch=preview['target_branch'],
                head_commit=preview['head_commit'], target_commit=preview['target_commit'],
            )
        else:
            merge_changes = _collect_merge_changes(
                root, preview['target_commit'], preview['head_commit'], merged_commit,
                effective_mode=preview.get('effective_mode'),
            )
        merged_at = time.time()
        merge_meta = {
            'merged_target': preview['target_branch'],
            'merged_head': preview['head_commit'], 'merged_commit': merged_commit,
            'merged_at': merged_at, 'auto_merge_armed': False,
        }
        if merge_changes:
            merge_meta['last_merge_changes'] = merge_changes
        if (meta.get('auto_merge') or {}).get('state') == 'queued':
            merge_meta['auto_merge'] = {**meta['auto_merge'], 'state': 'merged', 'blocker': '', 'blockers': [],
                                        'merged_commit': merged_commit, 'target_branch': preview['target_branch'],
                                        'at': merged_at, 'message': f'已合回 {preview["target_branch"]}'}
        if deferred_deploy is not None:
            merge_meta['deferred_deploy'] = {**deferred_deploy, 'target_branch': preview['target_branch'],
                                            'merged_commit': merged_commit}
            merge_meta['deferred_deploy_context'] = None
        elif skip_deploy and (deferred := meta.get('deferred_deploy')) and deferred.get('requested'):
            handoff = meta.get('deploy_handoff') or {}
            if handoff.get('state') not in {'queued', 'started'} or handoff.get('request_at') != deferred.get('at'):
                merge_meta['deferred_deploy'] = {**deferred, 'requested': False}
        status = 'cleaned' if cleaned else 'merged'
        merged = store.update_worktree_meta(record['session_id'], merge_meta, status=status) or {
            **record, 'status': status, 'meta': {**record['meta'], **merge_meta},
        }
        result = {**preview, **stash_receipt, 'ok': True, 'status': status,
                  'merged_commit': merged_commit, 'record': merged, 'merge_changes': merge_changes}
        if cleanup_after and not cleaned:
            cleanup = _remove_worktree(merged, worktrees_root, force=False, delete_branch=True, store=store)
            result['cleanup'] = cleanup
            if cleanup['ok']:
                result.update(status='cleaned', record=cleanup['record'])
        return result


def stash_and_merge_worktree(record, **kwargs):
    """Merge with explicit permission to temporarily stash main checkout changes."""
    return merge_worktree(record, stash_main=True, **kwargs)


def inspect_no_changes(record, *, target_branch=None, data_dir=None, store=None) -> dict | None:
    """Check whether a managed checkout needs no merge, without locking or writing Git state."""
    if record.get('managed_by_tower') is not True or record.get('status') not in AUTO_MERGE_STATUSES:
        return None
    try:
        if not _valid_managed_checkout(record, _worktrees_root(data_dir, store)):
            return None
        checkout = record['worktree_path']
        if dirty_files(checkout) or _operation_in_progress(checkout):
            return None
        root, meta = record['repo_root'], record.get('meta') or {}
        branch = _local_branch(root, target_branch or meta.get('default_target_branch') or _branch(root))
        if not branch or branch == record['branch_name']:
            return None
        head, target = _commit(checkout, 'HEAD'), _commit(root, _local_ref(branch))
        if not _already_merged(root, branch, head, target, meta):
            return None
        return {
            'no_changes': True, 'target_branch': branch, 'head_commit': head, 'merged_commit': target,
            'merge_changes': _already_merged_changes(
                meta, root=root, target_branch=branch, head_commit=head, target_commit=target,
            ),
        }
    except (WorktreeError, OSError):
        # The regular merge path reports the Git error or checkout blocker.
        return None


def auto_merge_worktree(record, *, target_branch=None, active_main_fn=None, store=None,
                        data_dir=None, ready_fn=None, finish_lock=None, busy_retry_limit=None) -> dict:
    """Save and merge a completed turn, retaining its branch and checkout for follow-ups."""
    result_fields = {
        'target_branch': target_branch or (record.get('meta') or {}).get('default_target_branch'),
        'blocker': '', 'blockers': [], 'conflict_files': [], 'merged_commit': None,
        'head_commit': None, 'auto_committed': False,
    }
    if record.get('managed_by_tower') is not True or record.get('status') not in AUTO_MERGE_STATUSES:
        return {**result_fields, 'ok': False, 'status': 'blocked', 'state': 'blocked', 'record': None,
                'blocker': 'invalid_worktree', 'blockers': ['invalid_worktree'],
                'error': '此操作仅适用于仍可使用的托管 Worktree'}
    store = store if store is not None else get_worktree_store(data_dir)
    root, sid = record['repo_root'], record['session_id']
    worktrees_root = _worktrees_root(data_dir, store)
    with _repo_lock(root, worktrees_root):
        arm_at = (record.get('meta') or {}).get('auto_merge_armed_at')
        record = store.get_worktree(sid)
        if (not record or record['repo_root'] != root or not record['managed_by_tower']
                or record['status'] not in AUTO_MERGE_STATUSES):
            return {**result_fields, 'ok': False, 'status': 'blocked', 'state': 'blocked', 'record': None,
                    'blocker': 'invalid_worktree', 'blockers': ['invalid_worktree'],
                    'error': '未找到该仓库可使用的托管 Worktree'}
        meta = record['meta']
        if ready_fn is None:
            # A direct merge uses the current record. A dispatched worker stays bound to its scheduled turn.
            arm_at = meta.get('auto_merge_armed_at')
        branch = target_branch or meta.get('default_target_branch')

        def finish(state, fields=None, **details):
            result = {**result_fields, 'state': state, 'target_branch': branch, 'at': time.time(), **details}
            with finish_lock or nullcontext():
                current = store.get_worktree(sid)
                updates = dict(fields or {})
                same_turn = current and current['meta'].get('auto_merge_armed_at') == arm_at
                if same_turn:
                    updates.update(auto_merge=result, auto_merge_armed=state == 'queued')
                saved = (store.update_worktree_meta(
                    sid, updates, allowed_statuses=AUTO_MERGE_STATUSES,
                    **({'status': 'active'} if state == 'merged' else {}),
                ) if updates else current)
            return {'ok': state in {'merged', 'skipped'}, 'status': state, **result, 'record': saved}

        def blocked(blocker, *, blockers=None, conflict_files=None, message=None):
            if blocker in AUTO_MERGE_WAIT_MESSAGES:
                previous = meta.get('auto_merge') or {}
                queued_fields = {key: previous[key] for key in ('resolution_attempt',) if key in previous}
                queued_at = previous.get('queued_at')
                retry_count = previous.get('retry_count', 0)
                if blocker == 'main_checkout_busy' and busy_retry_limit is not None:
                    # The first busy result queues the merge. Only a retry dispatched while main
                    # appeared idle can spend that queue's retry budget.
                    retry_count += queued_at is not None
                    queued_fields['max_retries'] = busy_retry_limit
                    if retry_count >= busy_retry_limit:
                        return finish(
                            'blocked', blocker=blocker, blockers=blockers or [blocker],
                            queued_at=queued_at, retry_count=retry_count, **queued_fields,
                            message='主目录多次重新占用，自动合回已达重试上限，请手动合回',
                        )
                return finish(
                    'queued', blocker=blocker, blockers=blockers or [blocker],
                    queued_at=queued_at or time.time(), retry_count=retry_count,
                    message=f'{AUTO_MERGE_WAIT_MESSAGES[blocker]} {branch}', **queued_fields,
                )
            return finish('blocked', blocker=blocker, blockers=blockers or [blocker],
                          conflict_files=conflict_files or [],
                          message=message or _BLOCKER_MESSAGES.get(blocker) or 'Git 自动合回失败')

        def skip_reason():
            current = store.get_worktree(sid)
            if not current or current['meta'].get('auto_merge_on_complete', default_enabled) is not True:
                return 'disabled'
            if ready_fn is not None and not ready_fn():
                return 'session_not_ready'
            return None

        default_enabled = store.get_settings()['auto_merge_on_complete']
        if reason := skip_reason():
            return finish('skipped', reason=reason)
        try:
            if not _valid_managed_checkout(record, worktrees_root):
                return blocked('worktree_branch_changed', message='托管 Worktree 路径或分支与记录不符')
            checkout = record['worktree_path']
            requested = branch or _branch(root)
            local_branch = _local_branch(root, requested)
            branch = local_branch or requested
            if not local_branch or branch == record['branch_name']:
                return blocked('invalid_target_branch')
            target_ref = _local_ref(branch)
            dirt = dirty_files(checkout)
            if _operation_in_progress(checkout):
                return blocked('worktree_dirty')
            head, target = _commit(checkout, 'HEAD'), _commit(root, target_ref)
            result_fields['head_commit'] = head
            if not dirt and _already_merged(root, branch, head, target, meta):
                merge_changes = _already_merged_changes(
                    meta, root=root, target_branch=branch, head_commit=head, target_commit=target,
                )
                fields = {'merged_target': branch, 'merged_head': head, 'merged_commit': target}
                if merge_changes:
                    fields['last_merge_changes'] = merge_changes
                return finish('skipped', fields,
                              reason='no_changes', merged_commit=target, merge_changes=merge_changes)
            if _branch(root) == branch:
                if active_main_fn is not None and active_main_fn(root):
                    return blocked('main_checkout_busy')
                if dirty_files(root) or _operation_in_progress(root):
                    return blocked('main_repo_dirty')
            if reason := skip_reason():
                return finish('skipped', reason=reason)
            if dirt:
                if _branch(checkout) != record['branch_name']:
                    return blocked('worktree_branch_changed')
                if _operation_in_progress(checkout):
                    return blocked('worktree_dirty')
                _git(checkout, 'add', '-A', '--', '.')
                _git(checkout, 'commit', '-m', f"chore(worktree): auto-save before merge ({record['branch_name']})",
                     timeout=120)
                result_fields['auto_committed'] = True
                result_fields['head_commit'] = _commit(checkout, 'HEAD')

            preview = preview_merge(record, target_branch=branch, mode='auto')
            result_fields['head_commit'] = preview.get('head_commit') or result_fields['head_commit']
            if not preview['can_merge']:
                blockers = preview['blockers']
                return blocked(blockers[0], blockers=blockers, conflict_files=preview['conflict_files'],
                               message=preview.get('error'))
            if (preview['target_checked_out_in_main'] and active_main_fn is not None
                    and active_main_fn(root)):
                return blocked('main_checkout_busy')
            if reason := skip_reason():
                return finish('skipped', reason=reason)
            merged_commit = _execute_merge(record, preview, commit_message=None)
        except _MainCheckoutDirty:
            return blocked('main_repo_dirty')
        except (WorktreeError, OSError) as exc:
            return blocked('git_error', message=str(exc))

        merged_head = preview['head_commit']
        merge_changes = _collect_merge_changes(
            root, preview['target_commit'], merged_head, merged_commit,
            already_merged=preview['already_merged'], effective_mode=preview['effective_mode'],
        )
        return finish('merged', {'merged_target': branch, 'merged_head': merged_head,
                                'merged_commit': merged_commit, 'merged_at': time.time(),
                                'last_merge_changes': merge_changes},
                      merged_commit=merged_commit, merge_changes=merge_changes,
                      merged_head=merged_head, merge_mode_used=preview['effective_mode'],
                      message=f'已自动合回 {branch}')


def _remove_worktree(record, worktrees_root, *, force, delete_branch, store, gc_check=None):
    if not record.get('managed_by_tower'):
        return {'ok': False, 'error': '只能删除看板托管的 Worktree'}
    if record.get('status') == 'cleaned' and not Path(record['worktree_path']).exists():
        return {'ok': True, 'status': 'cleaned', 'record': record}
    if not _valid_managed_checkout(record, worktrees_root):
        return {'ok': False, 'error': '托管 Worktree 路径或分支与记录不符'}

    warnings = []
    path, root, branch = record['worktree_path'], record['repo_root'], record['branch_name']
    try:
        status = get_worktree_status(record)
        gc_meta = gc_check(record, status) if gc_check else None
        if gc_check and not gc_meta:
            return {'ok': False, 'skipped': True}
        if not force and (status['has_uncommitted'] or status['has_unmerged_unpushed']):
            return {**status, 'ok': False, 'requires_force': True, 'error': '仍有未提交或未保存的改动'}
        force_arg = ('--force',) if force else ()
        try:
            _git(root, 'worktree', 'remove', *force_arg, '--', path, timeout=120)
        finally:
            project_groups.invalidate_git_root_cache()
    except WorktreeError as exc:
        return {'ok': False, 'error': str(exc)}

    try:
        _git(root, 'worktree', 'prune', '--expire', 'never')
    except WorktreeError as exc:
        warnings.append(str(exc))
    if delete_branch:
        try:
            # Delete only the head inspected before removal. Git must also agree
            # the branch is no longer checked out in any other working tree.
            if any(ref == _local_ref(branch) for _, ref in _checkouts(root)):
                raise WorktreeError('该分支仍在其他工作区检出，已保留分支')
            _git(root, 'update-ref', '-d', '--', _local_ref(branch), status['head_commit'])
        except WorktreeError as exc:
            warnings.append(str(exc))
    try:
        from scripts.claude_launch import revoke_trusted_folder
        revoke_trusted_folder(path)
    except Exception as exc:
        warnings.append(f'Claude 目录信任清理失败：{exc}')
    cleaned = {'status': 'cleaned', 'cleaned_at': time.time(), 'size_bytes': 0, 'file_count': 0}
    if gc_meta:
        saved = store.update_worktree_meta(record['session_id'], {'gc': gc_meta}, **cleaned)
    else:
        saved = store.update_worktree(record['session_id'], **cleaned)
    saved = saved or {**record, **cleaned}
    return {'ok': True, 'status': 'cleaned', 'record': saved, 'warnings': warnings}


def remove_worktree(record, *, force=False, delete_branch=True, store=None, data_dir=None, _gc_check=None):
    """Remove only a Tower-managed checkout, with explicit override for unsaved work."""
    if not record.get('managed_by_tower'):
        return {'ok': False, 'error': '只能删除看板托管的 Worktree'}
    store = store if store is not None else get_worktree_store(data_dir)
    root = record['repo_root']
    worktrees_root = _worktrees_root(data_dir, store)
    with _repo_lock(root, worktrees_root):
        current = store.get_worktree(record['session_id'])
        if not current or current['repo_root'] != root:
            return {'ok': False, 'error': '未找到该仓库的托管 Worktree 记录'}
        if _gc_check and current != record:
            return {'ok': False, 'skipped': True}
        return _remove_worktree(
            current, worktrees_root, force=force, delete_branch=delete_branch, store=store, gc_check=_gc_check,
        )


def _gc_protected(record, active_session_ids):
    meta = record.get('meta') or {}
    handoff = meta.get('deploy_handoff') or {}
    deploy_sid = handoff.get('deploy_session_id')
    return (not record.get('managed_by_tower') or record.get('status') not in AUTO_MERGE_STATUSES
            or record['session_id'] in active_session_ids or meta.get('bound_session_id') in active_session_ids
            or (meta.get('auto_merge') or {}).get('state') in {'merging', 'queued', 'resolving_conflict'}
            or handoff.get('state') == 'queued'
            or (handoff.get('state') == 'started' and (not deploy_sid or deploy_sid in active_session_ids)))


def _last_worktree_activity(record):
    auto_merge = (record.get('meta') or {}).get('auto_merge') or {}
    return max(record.get('updated_at') or 0, auto_merge.get('at') or 0, record.get('created_at') or 0)


def _gc_merged(record, status):
    if status['has_uncommitted'] or status['has_unmerged_unpushed']:
        return False
    if status['ahead_count'] == 0:
        return True
    # A merge receipt from a prior turn does not cover new commits or a reset target.
    meta = record.get('meta') or {}
    branch = meta.get('merged_target') or meta.get('default_target_branch')
    if not meta.get('merged_commit') or not branch:
        return False
    root = record['repo_root']
    target = _commit(root, _local_ref(branch), check=False)
    return bool(target and _already_merged(root, branch, status['head_commit'], target, meta))


def gc_idle_worktrees(store, *, active_session_ids=(), idle_seconds=DEFAULT_IDLE_CLEANUP_SECONDS,
                      quota_bytes=None, now=None, data_dir=None) -> dict:
    """Reclaim clean, integrated Worktrees by age or least recent use under quota pressure."""
    now_ts = float(time.time() if now is None else now)
    quota = DEFAULT_THRESHOLDS['max_total_quota_bytes'] if quota_bytes is None else quota_bytes
    active = set(active_session_ids)
    cleaned, skipped, errors = [], [], {}
    candidates = []
    for record in store.list_worktrees():
        if _gc_protected(record, active):
            skipped.append(record['session_id'])
        else:
            candidates.append((_last_worktree_activity(record), record['session_id'], record))

    for last_activity, sid, record in sorted(candidates):
        try:
            if now_ts - last_activity >= idle_seconds:
                reason = 'idle_expired'
            elif store.managed_total_bytes() > quota:
                reason = 'quota_lru'
            else:
                skipped.append(sid)
                continue

            def check(current, status):
                if reason == 'quota_lru' and store.managed_total_bytes() <= quota:
                    return None
                if _gc_merged(current, status) and store.get_worktree(sid) == current:
                    return {'reason': reason, 'cleaned_at': now_ts}
                return None

            result = remove_worktree(record, force=False, delete_branch=True, store=store, data_dir=data_dir,
                                     _gc_check=check)
            if result['ok']:
                cleaned.append(sid)
                if result.get('warnings'):
                    errors[sid] = '\n'.join(result['warnings'])
            elif result.get('skipped') or result.get('requires_force'):
                skipped.append(sid)
            else:
                errors[sid] = result['error']
        except Exception as exc:
            errors[sid] = str(exc)
    return {'cleaned': cleaned, 'skipped': skipped, 'errors': errors}


def reconcile_worktrees(store, data_dir=None):
    """Recover interrupted launches and missing managed checkouts at board startup."""
    from tatai.core.worktree_queue import reconcile_wait_queue

    reconcile_wait_queue(store)
    recover_untracked_worktrees(store, data_dir=data_dir)
    worktrees_root = _worktrees_root(data_dir, store)
    orphaned, errors = [], {}
    records = store.list_worktrees()
    for root in dict.fromkeys(row['repo_root'] for row in records if row['managed_by_tower']):
        with _repo_lock(root, worktrees_root):
            missing = []
            for row in store.list_worktrees(repo_root=root):
                if not row['managed_by_tower'] or row['status'] == 'cleaned':
                    continue
                auto_merge = row['meta'].get('auto_merge') or {}
                if auto_merge.get('state') == 'merging':
                    store.update_worktree_meta(row['session_id'], {'auto_merge': {
                        **auto_merge, 'state': 'queued', 'blocker': '',
                        'blockers': [], 'conflict_files': [], 'at': time.time(),
                        'message': '服务重启后已重新排队等待主干空闲自动合回',
                    }})
                path = Path(row['worktree_path'])
                if path.parent != worktrees_root / _repo_key(root) or path.resolve() != path:
                    continue
                if not path.exists():
                    missing.append(row)
                    if row['status'] != 'orphaned':
                        store.update_worktree(row['session_id'], status='orphaned', size_bytes=0, file_count=0)
                        orphaned.append(row['session_id'])
                elif row['status'] == 'creating' and _valid_managed_checkout(row, worktrees_root):
                    store.update_worktree(row['session_id'], status='active', expected_status='creating')
            if missing:
                try:
                    registered = dict(_checkouts(root))
                    for row in missing:
                        path = row['worktree_path']
                        # Remove the missing managed registration specifically so recently
                        # removed or temporarily offline user worktrees remain registered.
                        if not Path(path).exists() and registered.get(path) == _local_ref(row['branch_name']):
                            _git(root, 'worktree', 'remove', '--force', '--', path)
                    _git(root, 'worktree', 'prune', '--expire', 'never')
                except WorktreeError as exc:
                    errors[root] = str(exc)
    if orphaned:
        project_groups.invalidate_git_root_cache()
    return {'orphaned': orphaned, 'errors': errors}
