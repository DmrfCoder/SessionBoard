"""Read Git state around one team step for change attribution."""

from collections.abc import Mapping
import os
from pathlib import Path
import re
import subprocess

from tatai import paths
from tatai.core.orchestration import cow_worktree


_GIT_TIMEOUT = 1.5
_MAX_WORKTREES = 12
_MAX_DELTAS = 8
_MAX_DELTA_FILES = 20
_MAX_CANDIDATE_SHAS = 32
_DELETION_SUFFIX = ' (已删除/还原)'
_GIT_CONTEXT = {
    'GIT_DIR', 'GIT_COMMON_DIR', 'GIT_WORK_TREE', 'GIT_INDEX_FILE', 'GIT_NAMESPACE',
    'GIT_OBJECT_DIRECTORY', 'GIT_ALTERNATE_OBJECT_DIRECTORIES', 'GIT_PREFIX',
}
_SHA = re.compile(r'(?:[0-9a-f]{40}|[0-9a-f]{64})')
_SHA_MENTION = re.compile(r'(?<![a-z0-9_])[0-9a-f]{7,40}(?![a-z0-9_])', re.I)
_PATH_TERMINATORS = r"""\s`'"，。；：、,;()\[\]<>"""
_PATH_PART = rf'(?:\\ |[^{_PATH_TERMINATORS}])'


def _real_path(path, *, base=''):
    if not isinstance(path, (str, os.PathLike)) or not path:
        return ''
    try:
        expanded = os.path.expanduser(os.fspath(path))
        return os.path.realpath(os.path.join(base, expanded)) if '\0' not in expanded else ''
    except (OSError, TypeError, ValueError):
        return ''


def _git(cwd, *args):
    """Return raw output on success so NUL records preserve Git filenames."""
    env = {key: value for key, value in os.environ.items() if key not in _GIT_CONTEXT}
    env.update(GIT_NO_LAZY_FETCH='1', GIT_TERMINAL_PROMPT='0')
    try:
        proc = subprocess.run(
            ['git', '--no-optional-locks', '--no-pager', '-C', cwd, *args],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=False, timeout=_GIT_TIMEOUT,
            env=env,
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    return proc.stdout if proc.returncode == 0 else None


def _read_worktrees(repo_root):
    output = _git(repo_root, 'worktree', 'list', '--porcelain', '-z')
    worktrees = {}
    for record in (output or b'').split(b'\0\0'):
        first, *fields = record.split(b'\0')
        if not first.startswith(b'worktree ') or any(
            field == b'bare' or field.startswith(b'prunable') for field in fields
        ):
            continue
        path = _real_path(os.fsdecode(first[9:]))
        head = next((os.fsdecode(field[5:]) for field in fields if field.startswith(b'HEAD ')), '')
        if path and _SHA.fullmatch(head):
            # Git prints a null object ID for an unborn branch.
            worktrees[path] = head if head.strip('0') else ''
    return worktrees


def _is_doc_fetch_artifact(path):
    return 'doc-fetch-resources' in path.removesuffix(_DELETION_SUFFIX).lower().split('/')[:-1]


def _dirty_files(worktree, only_paths=None):
    pathspecs = ['--', *(f':(literal){path}' for path in sorted(only_paths))] if only_paths else []
    output = _git(
        worktree, '-c', 'core.fsmonitor=false', 'status', '--porcelain=v1', '-z',
        '--no-renames', '--untracked-files=all', *pathspecs,
    )
    if output is None:
        return None
    dirty = {}
    for entry in output.split(b'\0'):
        if len(entry) < 4:
            continue
        path = os.fsdecode(entry[3:])
        if _is_doc_fetch_artifact(path):
            continue
        code = os.fsdecode(entry[:2])
        try:
            stat = os.lstat(os.path.join(worktree, path))
            dirty[path] = (code, stat.st_mtime_ns, stat.st_size, stat.st_ctime_ns)
        except OSError:
            dirty[path] = (code, -1, -1, -1)
    return dirty


def _strings(value, depth=0):
    if isinstance(value, str):
        yield value
    elif isinstance(value, Path):
        yield str(value)
    elif depth < 4:
        if isinstance(value, Mapping):
            value = value.values()
        elif not isinstance(value, (list, tuple, set)):
            return
        for item in value:
            yield from _strings(item, depth + 1)


def _mentioned_paths(cwd, worktrees, scopes, texts):
    values = list(scopes)
    if texts and worktrees:
        home = os.path.expanduser('~')
        spellings = set()
        for worktree in worktrees:
            spellings.add(worktree)
            if worktree.startswith(home + os.sep):
                spellings.add('~' + worktree[len(home):])
            relative = os.path.relpath(worktree, cwd)
            spellings.add(relative if relative.startswith('../') else './' + relative)
        # Consume the longest checkout path first so a mention of "worktree B"
        # cannot also name a different checkout whose path ends at "worktree".
        spellings.update(path.replace(' ', r'\ ') for path in tuple(spellings))
        known = '|'.join(re.escape(path) for path in sorted(spellings, key=lambda path: (-len(path), path)))
        path_token = re.compile(
            rf"""(?P<quote>[`'"])(?P<quoted>[^\r\n]*?)(?P=quote)"""
            rf'|(?<![a-zA-Z0-9_./~\\-])(?P<bare>'
            rf'(?:(?:{known})(?:/{_PATH_PART}*)?|(?:/|~/|\.\.?/){_PATH_PART}+))'
            rf'(?=$|[{_PATH_TERMINATORS}])'
        )
        for text in texts:
            values.extend((match['quoted'] or match['bare'] or '').replace(r'\ ', ' ')
                          for match in path_token.finditer(text))
    return {path for value in values if (path := _real_path(value, base=cwd))}


def _excluded_checkout_edits(cwd, excluded_worktrees, trajectory=None):
    edits = {
        path for value in _strings((trajectory or {}).get('external_edited_paths'))
        if (path := _real_path(value, base=cwd))
    }
    return {
        worktree: {os.path.relpath(path, worktree) for path in edits if path.startswith(worktree + os.sep)}
        for value in excluded_worktrees
        if (worktree := _real_path(value, base=cwd))
    }


def _take_snapshot(cwd, scopes, texts, *, previously_explicit=(), excluded_edits=None):
    state = {
        'is_git': False, 'repo_root': '', 'head_sha': '',
        'linked_worktrees': {}, 'explicit_worktrees': set(),
    }
    cwd = _real_path(cwd)
    if not cwd:
        return state, {}
    top = _git(cwd, 'rev-parse', '--show-toplevel')
    repo_root = _real_path(os.fsdecode(top).removesuffix('\n')) if top else ''
    if not repo_root:
        return state, {}
    worktrees = _read_worktrees(repo_root)
    head = worktrees.get(repo_root)
    if head is None:
        output = _git(repo_root, 'rev-parse', '--verify', 'HEAD')
        head = os.fsdecode(output).strip() if output else ''
        if not _SHA.fullmatch(head):
            return state, {}
    state.update(is_git=True, repo_root=repo_root, head_sha=head)

    managed_roots = tuple(filter(None, map(_real_path, (
        Path(paths.DATA_DIR) / 'worktrees',
        '~/Library/Application Support/Tower/worktrees',
        '~/.codex/session-board-ui/worktrees',
    ))))
    excluded_edits = excluded_edits or {}
    if excluded_edits:
        state['excluded_worktree_heads'] = {
            worktree: head for worktree, head in worktrees.items() if worktree in excluded_edits
        }
    mentioned = _mentioned_paths(cwd, worktrees, scopes, texts)
    explicit = state['explicit_worktrees']
    eligible = {}
    for worktree, head in worktrees.items():
        if worktree == repo_root:
            continue
        if cow_worktree.is_cow_slice_worktree(worktree):
            continue
        if worktree in excluded_edits:
            if not excluded_edits[worktree]:
                continue
            explicit.add(worktree)
        elif worktree in previously_explicit or any(
            path == worktree or path.startswith(worktree + os.sep) for path in mentioned
        ):
            explicit.add(worktree)
        elif any(worktree == root or worktree.startswith(root + os.sep) for root in managed_roots):
            continue
        eligible[worktree] = head

    # Give named checkouts priority over incidental siblings when the cap is reached.
    dirty_snapshots = state['linked_worktrees']
    for worktree in sorted(eligible, key=lambda path: (path not in explicit, path))[:_MAX_WORKTREES]:
        if not os.path.exists(os.path.join(worktree, '.git')):
            continue
        dirty = _dirty_files(worktree, excluded_edits.get(worktree))
        if dirty is not None:
            dirty_snapshots[worktree] = {'head': eligible[worktree], 'dirty': dirty}
    return state, worktrees


def capture_step_repo_state(cwd, *, scope_paths=None, instruction_text='', excluded_worktrees=()) -> dict:
    """Capture the current checkout HEAD and eligible linked checkout states."""
    scopes = tuple(_strings(scope_paths))
    state, _ = _take_snapshot(
        cwd, scopes, (*scopes, *_strings(instruction_text)),
        excluded_edits=_excluded_checkout_edits(cwd, excluded_worktrees) if excluded_worktrees else None,
    )
    return state


def _files(output, only_paths=None):
    return list(dict.fromkeys(
        path for entry in (output or b'').split(b'\0')
        if entry and not _is_doc_fetch_artifact(path := os.fsdecode(entry))
        and (only_paths is None or path in only_paths)
    ))


def _commit_files(repo, sha, only_paths=None):
    return _files(_git(
        repo, 'diff-tree', '--root', '--first-parent', '-m', '-r', '--no-commit-id',
        '--no-renames', '--name-only', '-z', sha, '--',
    ), only_paths)


def _record_delta(deltas, sha, files, worktree):
    if files and len(deltas) < _MAX_DELTAS:
        deltas.append({'sha': sha, 'files': files[:_MAX_DELTA_FILES], 'worktree': worktree})


def _head_changes(repo, before, after, deltas, *, worktree=None, only_paths=None):
    if not after or before == after:
        return []
    if before:
        files = _files(
            _git(repo, 'diff', '--no-ext-diff', '--no-renames', '--name-only', '-z', before, after, '--'),
            only_paths,
        )
        if _git(repo, 'merge-base', '--is-ancestor', before, after) is None:
            # An amend or other non-forward move is measured against the previous tree.
            _record_delta(deltas, after, files, worktree)
            return files
    else:
        files = _files(_git(repo, 'ls-tree', '-r', '--name-only', '-z', after), only_paths)
    remaining = _MAX_DELTAS - len(deltas)
    if remaining > 0:
        excluded = [f'^{before}'] if before else []
        history = _git(repo, 'rev-list', f'--max-count={remaining}', after, *excluded, '--')
        for sha in os.fsdecode(history or b'').splitlines():
            touched = _commit_files(repo, sha, only_paths)
            files.extend(touched)
            _record_delta(deltas, sha, touched, worktree)
    return list(dict.fromkeys(files))


def _first_observed_head(worktree, step_started_at, default):
    """Use checkout history when a linked checkout had no pre-step snapshot."""
    history = _git(worktree, 'reflog', 'show', '--date=unix', '--format=%H %gD', 'HEAD', '--')
    oldest = default
    for line in os.fsdecode(history or b'').splitlines():
        sha, _, selector = line.partition(' ')
        timestamp = re.fullmatch(r'HEAD@\{(\d+)\}', selector)
        if not timestamp or not _SHA.fullmatch(sha):
            continue
        oldest = sha
        if step_started_at is not None and int(timestamp[1]) < step_started_at:
            return sha
    return oldest


def _reply_commit_files(repo, texts, started_at, known_heads, deltas):
    if started_at is None:
        return []
    mentions = (match[0].lower() for text in texts for match in _SHA_MENTION.finditer(text))
    candidates = set()
    resolved = {delta['sha'] for delta in deltas}
    files = []
    for value in mentions:
        if value in candidates:
            continue
        if len(candidates) >= _MAX_CANDIDATE_SHAS:
            break
        candidates.add(value)
        if value in resolved or _git(repo, 'cat-file', '-t', value) != b'commit\n':
            continue
        receipt = _git(repo, 'show', '-s', '--no-notes', '--no-show-signature', '--format=%H %ct', value, '--')
        sha, _, timestamp = os.fsdecode(receipt or b'').strip().partition(' ')
        if not _SHA.fullmatch(sha) or sha in resolved or not timestamp.isdecimal():
            continue
        if int(timestamp) < started_at - 5:
            continue
        # Objects still reachable from an observed checkout are handled by its
        # own delta. This also excludes commits from foreign Tower checkouts.
        if known_heads and not _git(repo, 'rev-list', '--max-count=1', sha, '--not', *known_heads, '--'):
            continue
        resolved.add(sha)
        touched = _commit_files(repo, sha)
        files.extend(touched)
        _record_delta(deltas, sha, touched, None)
    return files


def diff_step_repo_state(
    cwd, before_state, *, scope_paths=None, instruction_text='', trajectory=None,
    clean_reply='', step_started_at=None, excluded_worktrees=(),
) -> dict:
    """Collect step commits and changes outside the current checkout."""
    committed, external, deltas = [], [], []
    result = {'committed_files': committed, 'external_worktree_files': external, 'commit_deltas': deltas}
    if isinstance(trajectory, Mapping) and trajectory.get('mode') == 'none':
        return result
    if not isinstance(before_state, Mapping) or not before_state.get('is_git'):
        return result
    try:
        started_at = int(step_started_at) if step_started_at is not None else None
    except (ValueError, TypeError, OverflowError):
        started_at = None

    scopes = tuple(_strings(scope_paths))
    excluded_edits = (
        _excluded_checkout_edits(cwd, excluded_worktrees, trajectory if isinstance(trajectory, Mapping) else None)
        if excluded_worktrees else {}
    )
    # Prioritize the reply when the fallback has many possible object IDs to check.
    texts = (*_strings(clean_reply), *scopes, *_strings(instruction_text), *_strings(trajectory))
    after_state, registered = _take_snapshot(
        cwd, scopes, texts, previously_explicit=before_state.get('explicit_worktrees') or (),
        excluded_edits=excluded_edits,
    )
    repo = after_state['repo_root']
    if not after_state['is_git'] or repo != before_state.get('repo_root'):
        return result
    before_head = before_state.get('head_sha')
    if not isinstance(before_head, str) or (before_head and not _SHA.fullmatch(before_head)):
        return result
    committed.extend(_head_changes(repo, before_head, after_state['head_sha'], deltas))

    before_linked = before_state.get('linked_worktrees') or {}
    before_excluded_heads = before_state.get('excluded_worktree_heads') or {}
    for worktree, after in after_state['linked_worktrees'].items():
        before = before_linked.get(worktree)
        if before is not None:
            old_head = before['head']
        elif worktree in before_excluded_heads:
            old_head = before_excluded_heads[worktree]
        else:
            old_head = _first_observed_head(worktree, started_at, before_head)
        # A traced edit only admits that path, even if other workers change the same checkout.
        only_paths = excluded_edits.get(worktree)
        touched = dict.fromkeys(_head_changes(
            repo, old_head, after['head'], deltas, worktree=worktree, only_paths=only_paths,
        ))
        old_dirty = before['dirty'] if before is not None else {}
        for path, fingerprint in after['dirty'].items():
            if only_paths is not None and path not in only_paths:
                continue
            if old_dirty.get(path) == fingerprint:
                continue
            if before is None and started_at is not None and max(fingerprint[1], fingerprint[3]) // 10**9 < started_at:
                continue
            touched[path] = None
        for path in sorted(old_dirty.keys() - after['dirty'].keys() - touched.keys()):
            if only_paths is None or path in only_paths:
                touched[path + _DELETION_SUFFIX] = None
        external.extend(os.path.join(worktree, path) for path in touched)

    # Include registered HEADs even when their checkouts were excluded from snapshots.
    known = dict.fromkeys((before_head, after_state['head_sha'], *registered.values(), *before_excluded_heads.values(),
                           *(checkout['head'] for checkout in before_linked.values())))
    committed.extend(_reply_commit_files(repo, texts, started_at, [sha for sha in known if sha], deltas))
    committed[:] = dict.fromkeys(committed)
    return result


def merge_raw_diff_with_commits(raw_diff, committed_files) -> list[str]:
    """Merge path evidence and replace false dirty-snapshot removal markers."""
    committed = dict.fromkeys(path for path in committed_files or () if not _is_doc_fetch_artifact(path))
    merged = {}
    for entry in raw_diff or ():
        if _is_doc_fetch_artifact(entry):
            continue
        path = entry.removesuffix(_DELETION_SUFFIX)
        merged[path if path in committed else entry] = None
    merged.update(committed)
    return list(merged)
