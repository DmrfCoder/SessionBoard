"""Git transport and three-way reconciliation for one capability repository.

The checkout is the editable copy. Git ancestry tracks the last common state,
and a private local ref keeps a snapshot reachable until publication completes.
The returned baseline and pending_local dictionaries are safe to pass back on
the next run. Rollback creates a local commit for the next ordinary sync.
"""

from __future__ import annotations

from collections import deque
from contextlib import contextmanager
from datetime import datetime, timezone
import errno
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
from time import sleep


_STATUS_PREFIX = "refs/heads/tower-status/"
_STATUS_TRACKING = "refs/tower-sync/status/"
_ASSET_ROOTS = {"skills": None, "plugins": None, "clis": ".json", "rules": ".md", "waivers": ".json"}
_EXCLUDES = tuple(
    f":(top,glob,exclude)**/{pattern}"
    for pattern in (".git", ".git/**", "__pycache__", "__pycache__/**",
                    ".DS_Store", "node_modules", "node_modules/**", "*.pyc")
)
_OID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
_DEVICE_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,127}")
_STATUS_MAX_BYTES = 64 * 1024


class GitError(RuntimeError):
    """A Git failure safe to return to Tower's status surfaces."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code

    def as_result(self) -> dict:
        return {"ok": False, "error": self.code, "message": str(self),
                "auth_error": self.code == "auth_error"}


def _git_error(result: subprocess.CompletedProcess, operation: str) -> GitError:
    # Raw stderr/stdout may contain a credential-bearing URL or server output.
    output = (result.stderr + b"\n" + (result.stdout or b"")).lower()
    if any(marker in output for marker in (
        b"protected branch", b"protected ref", b"gh006", b"gh013",
        b"branch policy", b"branch permission",
        b"is protected", b"not allow to operate the branch",
        b"not allowed to operate the branch",
    )):
        return GitError("branch_protected", "The server protects this branch.")
    if re.search(rb"permission to [^\r\n]+ denied", output) or any(marker in output for marker in (
        b"authentication failed", b"authorization failed", b"permission denied",
        b"terminal prompts disabled", b"could not read username", b"could not read password",
        b"access denied", b"repository not found", b"not authorized", b"not allowed to push",
        b"write access to repository not granted", b"requested url returned error: 401",
        b"requested url returned error: 403", b"invalid username or token", b"invalid credentials",
    )):
        return GitError("auth_error", "Git credentials or repository access need attention.")
    if operation == "push" and any(marker in output for marker in (
        b"(non-fast-forward)", b"(fetch first)", b"(stale info)",
        b"(failed to update ref)",
    )):
        return GitError("non_fast_forward", "The remote branch moved during publication.")
    if b"couldn't find remote ref" in output:
        return GitError("missing_branch", "The selected remote branch does not exist.")
    return GitError("push_failed" if operation == "push" else "git_error", f"Git {operation} failed.")


def _git(repo: Path, operation: str, *args: str, data: bytes | None = None,
         index: Path | None = None, timeout: float = 30, check: bool = True,
         stdout=None):
    env = {
        key: value for key, value in os.environ.items()
        if not key.startswith("GIT_TRACE") and key not in {
            "GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE",
            "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES",
            "GIT_NAMESPACE", "GIT_CURL_VERBOSE", "GIT_EXTERNAL_DIFF",
        }
    }
    env.update(
        LC_ALL="C", GIT_TERMINAL_PROMPT="0", GIT_ASKPASS="/usr/bin/false",
        SSH_ASKPASS="/usr/bin/false", GCM_INTERACTIVE="Never",
        GIT_AUTHOR_NAME="Tower Capability Sync", GIT_AUTHOR_EMAIL="capability-sync@tower.local",
        GIT_COMMITTER_NAME="Tower Capability Sync", GIT_COMMITTER_EMAIL="capability-sync@tower.local",
    )
    if index is not None:
        env["GIT_INDEX_FILE"] = str(index)
    try:
        result = subprocess.run(
            ["git", "-c", "protocol.ext.allow=never", "-c", "core.sshCommand=ssh -o BatchMode=yes",
             "-c", "commit.gpgSign=false", operation, *args],
            cwd=repo, env=env, input=data, stdin=subprocess.DEVNULL if data is None else None,
            stdout=subprocess.PIPE if stdout is None else stdout, stderr=subprocess.PIPE,
            timeout=timeout, check=False,
        )
    except subprocess.TimeoutExpired:
        raise GitError("timeout", f"Git {operation} timed out.") from None
    except OSError:
        raise GitError("git_unavailable", "Unable to run Git.") from None
    if check and result.returncode:
        raise _git_error(result, operation)
    return result


def _output(repo: Path, operation: str, *args: str, **kwargs) -> bytes:
    return _git(repo, operation, *args, **kwargs).stdout


def _oid(repo: Path, revision: str) -> str | None:
    result = _git(repo, "rev-parse", "--verify", "--quiet", "--end-of-options", revision, check=False)
    if result.returncode == 1:
        return None
    if result.returncode:
        raise _git_error(result, "rev-parse")
    return result.stdout.strip().decode("ascii")


def _asset_ref(repo: Path, branch: str) -> str:
    ref = f"refs/heads/{branch}"
    if not branch or branch.startswith("-") or branch == "tower-status" or ref.startswith(_STATUS_PREFIX):
        raise GitError("invalid_branch", "Choose an asset branch outside the device status namespace.")
    if _git(repo, "check-ref-format", ref, check=False).returncode:
        raise GitError("invalid_branch", "The asset branch name is invalid.")
    return ref


def _status_ref(device_id: str) -> str:
    if not isinstance(device_id, str) or not _DEVICE_ID.fullmatch(device_id):
        raise GitError("invalid_device_id", "The device ID is invalid.")
    return _STATUS_PREFIX + device_id


@contextmanager
def _locked_repo(repo: Path, sync_branch: str = "main"):
    """Serialize local checkout and ref changes across Tower processes."""
    repo.parent.mkdir(parents=True, exist_ok=True)
    with (repo.parent / f".{repo.name}.sync-lock").open("ab") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EAGAIN):
                raise GitError("busy", "A capability Git operation is already running.") from None
            raise
        repo.mkdir(exist_ok=True)
        ref = _asset_ref(repo, sync_branch)
        if not (repo / ".git").exists():
            _git(repo, "init", "--quiet", f"--initial-branch={ref.removeprefix('refs/heads/')}")
        yield


def _commit(repo: Path, tree: str, parent: str | None, message: str) -> str:
    args = ["-p", parent] if parent else []
    return _output(repo, "commit-tree", tree, *args, "-m", message).strip().decode("ascii")


def _push(repo: Path, url: str, oid: str, ref: str, *, dry_run: bool = False,
          status: bool = False, timeout: float = 30) -> None:
    args = ["--porcelain", "--no-verify", "--no-follow-tags", "--recurse-submodules=no", "--signed=false"]
    if dry_run:
        args.append("--dry-run")
    if status and not ref.startswith(_STATUS_PREFIX):
        raise GitError("invalid_branch", "Only a device status branch can be force-updated.")
    refspec = f"{'+' if status else ''}{oid}:{ref}"
    _git(repo, "push", *args, "--", url, refspec, timeout=timeout)


def probe_repo(repo_url: str, *, sync_branch: str = "main", device_id: str, timeout: int = 20) -> dict:
    """Check read access and attempt dry-run pushes without changing either ref.

    A successful dry run cannot verify policies enforced by receive hooks.
    """
    result = {"ok": False, "auth_error": False, "branch_exists": False, "pull_ok": False,
              "push_ok": False, "status_read_ok": False, "status_write_ok": False,
              "write_verified": False, "branch_protected": False, "sync_branch": sync_branch}
    try:
        with TemporaryDirectory(prefix="tower-capability-probe-") as temp:
            repo = Path(temp)
            ref = _asset_ref(repo, sync_branch)
            status_ref = _status_ref(device_id)
            _git(repo, "init", "--quiet")
            listed = _git(repo, "ls-remote", "--exit-code", "--refs", "--", repo_url, ref,
                          timeout=timeout, check=False)
            if listed.returncode == 2:
                raise GitError("missing_branch", "The selected remote branch does not exist.")
            if listed.returncode:
                raise _git_error(listed, "ls-remote")
            result["branch_exists"] = True
            _git(repo, "fetch", "--no-tags", "--no-recurse-submodules", "--", repo_url, ref,
                 timeout=timeout)
            result["pull_ok"] = True
            _git(repo, "ls-remote", "--refs", "--", repo_url, status_ref, timeout=timeout)
            result["status_read_ok"] = True
            parent = _oid(repo, "FETCH_HEAD^{commit}")
            assert parent is not None
            tree = _oid(repo, f"{parent}^{{tree}}")
            assert tree is not None
            probe = _commit(repo, tree, parent, "Tower capability permission probe")
            write_error = None
            try:
                _push(repo, repo_url, probe, ref, dry_run=True, timeout=timeout)
            except GitError as exc:
                if exc.code != "branch_protected":
                    raise
                result.update(branch_protected=True, suggested_sync_branch="tower-sync")
                write_error = exc
            else:
                result["push_ok"] = True
            probe = _commit(repo, tree, None, "Tower device status permission probe")
            _push(repo, repo_url, probe, status_ref, dry_run=True, status=True, timeout=timeout)
            result["status_write_ok"] = True
            if write_error is not None:
                raise write_error
            result.update(ok=True, write_check="dry_run_accepted")
    except GitError as exc:
        result.update(exc.as_result())
    return result


def _entries(repo: Path, revision: str | None) -> dict:
    if revision is None:
        return {}
    entries = {}
    for item in _output(repo, "ls-tree", "-r", "-z", revision).split(b"\0"):
        if item:
            header, path = item.split(b"\t", 1)
            mode, _, oid = header.decode("ascii").split()
            entries[os.fsdecode(path)] = (mode, oid)
    return entries


def _assets(entries: dict) -> dict:
    assets = {}
    for path, entry in entries.items():
        parts = path.split("/")
        root = parts[0]
        if root not in _ASSET_ROOTS:
            continue
        if len(parts) < 2:
            raise GitError("invalid_asset", "A capability root must be a directory.")
        suffix = _ASSET_ROOTS[root]
        if root == "waivers" and (
            len(parts) != 2 or not parts[1].endswith(".json") or entry[0] not in {"100644", "100755"}
        ):
            raise GitError("invalid_asset", "Waiver records must be regular JSON files.")
        if (suffix is None and len(parts) >= 3) or (
            suffix is not None and len(parts) == 2 and parts[1].endswith(suffix)
        ):
            assets.setdefault("/".join(parts[:2]), {})[path] = entry
        elif entry[0] not in {"100644", "100755"}:
            raise GitError("invalid_asset", "The capability layout contains an unsupported Git file type.")
    return assets


def _validate_asset(repo: Path, asset: str, entries: dict, link_cache: dict) -> None:
    links = {}
    for path, (mode, oid) in entries.items():
        if mode in {"100644", "100755"}:
            continue
        if mode != "120000" or path == asset:
            raise GitError("invalid_asset", "The asset contains an unsupported Git file type.")
        if oid not in link_cache:
            link_cache[oid] = os.fsdecode(_output(repo, "cat-file", "blob", oid))
        links[path.removeprefix(f"{asset}/")] = link_cache[oid]
    for source in links:
        # Follow links within this asset's virtual tree before checkout. Resolving
        # '..' after expanding each link catches chained escapes as well.
        remaining = deque(source.split("/"))
        resolved = []
        followed = set()
        while remaining:
            part = remaining.popleft()
            if part in ("", "."):
                continue
            if part == "..":
                if not resolved:
                    raise GitError("invalid_asset", "A capability symlink escapes its asset directory.")
                resolved.pop()
                continue
            relative = "/".join((*resolved, part))
            if relative not in links:
                resolved.append(part)
                continue
            target = links[relative]
            if relative in followed or not target or target.startswith("/") or "\0" in target:
                raise GitError("invalid_asset", "A capability symlink has an unsafe target.")
            followed.add(relative)
            remaining.extendleft(reversed(target.split("/")))


def _snapshot(repo: Path, head: str | None) -> tuple[str, dict]:
    """Capture editable assets in an alternate index without staging user edits."""
    previous = _assets(_entries(repo, head))
    paths = set(previous)
    for root, suffix in _ASSET_ROOTS.items():
        folder = repo / root
        if folder.is_symlink():
            raise GitError("invalid_asset", "A capability root must be a directory.")
        if not folder.is_dir():
            continue
        for child in folder.iterdir():
            if suffix is None:
                eligible = child.is_dir() and not child.is_symlink()
            else:
                eligible = child.name.endswith(suffix) and child.is_file() and not child.is_symlink()
            if eligible:
                paths.add(f"{root}/{child.name}")
            elif root == "waivers" or f"{root}/{child.name}" in previous:
                raise GitError("invalid_asset", "An asset changed to an unsupported file type.")
    with TemporaryDirectory(prefix="tower-capability-index-") as temp:
        index = Path(temp) / "index"
        _git(repo, "read-tree", head or "--empty", index=index)
        if paths:
            _git(repo, "add", "-A", "-f", "--", *(f":(top,literal){path}" for path in sorted(paths)),
                 *_EXCLUDES, index=index)
        tree = _output(repo, "write-tree", index=index).strip().decode("ascii")
    assets = _assets(_entries(repo, tree))
    if head and tree == _oid(repo, f"{head}^{{tree}}"):
        return head, assets
    return _commit(repo, tree, head, "Snapshot local capability changes"), assets


def _tree_with_assets(repo: Path, base: str, before: dict, after: dict) -> str:
    with TemporaryDirectory(prefix="tower-capability-index-") as temp:
        index = Path(temp) / "index"
        _git(repo, "read-tree", base, index=index)
        entries = []
        for asset in before.keys() | after.keys():
            old, new = before.get(asset, {}), after.get(asset, {})
            for path in old.keys() - new.keys():
                entries.append((path, "0", "0" * len(base)))
        for asset, new in after.items():
            old = before.get(asset, {})
            for path, (mode, oid) in new.items():
                if old.get(path) != (mode, oid):
                    entries.append((path, mode, oid))
        data = b"".join(f"{mode} {oid}\t".encode("ascii") + os.fsencode(path) + b"\0"
                        for path, mode, oid in entries)
        if data:
            _git(repo, "update-index", "-z", "--index-info", data=data, index=index)
        return _output(repo, "write-tree", index=index).strip().decode("ascii")


_CONFLICT = object()


def _three_way(base, local, remote):
    if local == remote or remote == base:
        return local
    if local == base:
        return remote
    return _CONFLICT


def _merge_file(repo: Path, base, local, remote):
    if not all(entry and entry[0] in {"100644", "100755"} for entry in (base, local, remote)):
        return _CONFLICT
    mode = _three_way(base[0], local[0], remote[0])
    oid = _three_way(base[1], local[1], remote[1])
    if oid is not _CONFLICT:
        return mode, oid
    with TemporaryDirectory(prefix="tower-capability-merge-") as temp:
        files = [Path(temp) / name for name in ("local", "base", "remote")]
        for path, entry in zip(files, (local, base, remote)):
            path.write_bytes(_output(repo, "cat-file", "blob", entry[1]))
        merged = _git(repo, "merge-file", "-p", "--", *(str(path) for path in files), check=False)
    if merged.returncode == 0:
        oid = _output(repo, "hash-object", "-w", "--stdin", data=merged.stdout).strip().decode("ascii")
        return mode, oid
    if 1 <= merged.returncode <= 127 or b"cannot merge binary files" in merged.stderr.lower():
        return _CONFLICT
    raise _git_error(merged, "merge-file")


def _merge_asset(repo: Path, base: dict, local: dict, remote: dict):
    merged = _three_way(base, local, remote)
    if merged is not _CONFLICT:
        return merged
    if not local or not remote:
        return _CONFLICT
    merged = {}
    for path in base.keys() | local.keys() | remote.keys():
        versions = (base.get(path), local.get(path), remote.get(path))
        entry = _three_way(*versions)
        if entry is _CONFLICT:
            entry = _merge_file(repo, *versions)
        if entry is _CONFLICT:
            return _CONFLICT
        if entry is not None:
            merged[path] = entry
    for path in merged:
        parent = Path(path).parent
        while parent != Path("."):
            if str(parent) in merged:
                return _CONFLICT
            parent = parent.parent
    return merged


def _save_conflict(repo: Path, store: Path, scope: str, asset: str, snapshot: str,
                   remote: str, local: dict) -> dict:
    parent = store / scope / asset
    parent.mkdir(parents=True, exist_ok=True)
    destination = parent / f"{snapshot}-{remote}"
    if not destination.exists():
        with TemporaryDirectory(prefix=".conflict-", dir=parent) as temp:
            backup = Path(temp) / "snapshot"
            backup.mkdir()
            for path, (mode, oid) in local.items():
                target = backup / "local" / path
                target.parent.mkdir(parents=True, exist_ok=True)
                # Keep symlink targets as data in the backup. The Git mode records
                # their type, and the original blob remains in the snapshot.
                target.write_bytes(_output(repo, "cat-file", "blob", oid))
                if mode == "100755":
                    target.chmod(0o755)
            (backup / "conflict.json").write_text(json.dumps({
                "asset": asset, "scope": scope, "local_commit": snapshot, "remote_commit": remote,
                "local_deleted": not local, "local_modes": {path: mode for path, (mode, _) in local.items()},
            }), encoding="utf-8")
            backup.rename(destination)
    return {"asset": asset, "scope": scope, "kind": "merge_conflict",
            "local_commit": snapshot, "remote_commit": remote,
            "local_deleted": not local, "backup_path": str(destination)}


def _make_candidate(repo: Path, snapshot: str, local: dict, remote: str, scope: str,
                    conflicts_store: Path, link_cache: dict) -> tuple[str, list[dict], list[str]]:
    common = _git(repo, "merge-base", snapshot, remote, check=False)
    if common.returncode not in (0, 1):
        raise _git_error(common, "merge-base")
    base = _assets(_entries(repo, common.stdout.strip().decode("ascii") or None))
    upstream = _assets(_entries(repo, remote))
    for asset, entries in upstream.items():
        _validate_asset(repo, asset, entries, link_cache)
    selected = dict(upstream)
    conflicts = []
    changed = []
    for asset in sorted(base.keys() | local.keys()):
        original, ours, theirs = base.get(asset, {}), local.get(asset, {}), upstream.get(asset, {})
        if ours == original:
            continue
        merged = _merge_asset(repo, original, ours, theirs)
        if merged is _CONFLICT:
            conflicts.append(_save_conflict(repo, conflicts_store, scope, asset, snapshot, remote, ours))
        elif merged != theirs:
            _validate_asset(repo, asset, merged, link_cache)
            selected[asset] = merged
            changed.append(asset)
    if not changed:
        return remote, conflicts, changed
    tree = _tree_with_assets(repo, remote, upstream, selected)
    candidate = _commit(repo, tree, remote, "Sync Tower capabilities")
    return candidate, conflicts, changed


def _apply_checkout(repo: Path, head: str | None, snapshot: str, candidate: str) -> None:
    # Align the index with what was captured, then let Git refuse any update
    # that would overwrite an edit or an untracked file added during sync.
    if snapshot != head:
        _git(repo, "reset", "--mixed", "--quiet", snapshot)
    if candidate != snapshot:
        result = _git(repo, "reset", "--keep", "--quiet", candidate, check=False)
        if result.returncode:
            raise GitError("checkout_blocked", "Local files changed during sync or prevent checkout.")


def _check_candidate(repo, remote, candidate, scope, pre_push_check):
    """Export exact object bytes. Checkout filters and attributes play no part."""
    upstream = _assets(_entries(repo, remote))
    after = _assets(_entries(repo, candidate))
    managed = {name for name in upstream if not name.startswith("waivers/")}
    deleted_count = len(managed - after.keys())
    with TemporaryDirectory(prefix=".tower-pre-push-", dir=repo.parent) as temp:
        root = Path(temp)
        links = []
        directories = {root}
        try:
            for name, entries in after.items():
                waiver = f"waivers/{name.replace('/', '--')}.json"
                if (not name.startswith("waivers/") and entries == upstream.get(name)
                        and after.get(waiver) == upstream.get(waiver)):
                    continue
                for path, (mode, oid) in entries.items():
                    parts = path.split("/")
                    if any(not part or part in (".", "..") or part.lower() in {
                        ".git", "__pycache__", ".ds_store", "node_modules",
                    } or part.lower().endswith(".pyc") for part in parts):
                        return {"ok": False, "blocked": [{"reason": "invalid_staged_path"}]}
                    target = root.joinpath(*parts)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    directories.update(parent for parent in target.parents if parent.is_relative_to(root))
                    if mode == "120000":
                        links.append((target, os.fsdecode(_output(repo, "cat-file", "blob", oid))))
                    elif mode in ("100644", "100755"):
                        with target.open("xb") as stream:
                            _git(repo, "cat-file", "blob", oid, stdout=stream)
                        target.chmod(0o500 if mode == "100755" else 0o400)
                    else:
                        return {"ok": False, "blocked": [{"reason": "invalid_staged_file_type"}]}
            for target, destination in links:
                target.symlink_to(destination)
            for directory in directories:
                directory.chmod(0o500)
            report = pre_push_check(scope, root, deleted_count, len(managed))
            if isinstance(report, dict) and report.get("ok") is True:
                return report
            return report if isinstance(report, dict) else {
                "ok": False, "blocked": [{"reason": "invalid_gate_report"}],
            }
        finally:
            for directory in directories:
                directory.chmod(0o700)


def _pull_checkout(repo: Path, repo_url: str, ref: str, tracking_ref: str, pending_ref: str,
                   baseline: dict) -> str:
    previous_remote = _oid(repo, f"{tracking_ref}^{{commit}}")
    expected = baseline.get("commit")
    if (not isinstance(expected, str) or not _OID.fullmatch(expected)
            or not _oid(repo, f"{expected}^{{commit}}")):
        expected = previous_remote
    _git(repo, "fetch", "--no-tags", "--no-recurse-submodules", "--no-write-fetch-head",
         "--", repo_url, f"+{ref}:{tracking_ref}")
    try:
        remote = _oid(repo, f"{tracking_ref}^{{commit}}")
        if remote is None:
            raise GitError("invalid_remote", "The asset branch does not point to a commit.")
        if expected and _git(repo, "merge-base", "--is-ancestor", expected, remote, check=False).returncode:
            raise GitError("remote_history_changed", "The asset branch history was replaced.")
        link_cache = {}
        for asset, entries in _assets(_entries(repo, remote)).items():
            _validate_asset(repo, asset, entries, link_cache)
    except (GitError, OSError):
        # Keep the last accepted upstream ref as an ancestry anchor, including
        # for callers that have no persisted baseline on the next retry.
        if previous_remote:
            _git(repo, "update-ref", tracking_ref, previous_remote)
        else:
            _git(repo, "update-ref", "-d", tracking_ref)
        raise
    _git(repo, "reset", "--hard", "--quiet", remote)
    _git(repo, "clean", "-fdq")
    _git(repo, "update-ref", "-d", pending_ref)
    return remote


def sync_repo(repo_dir: Path, *, repo_url: str, scope: str, sync_branch: str, baseline: dict,
              pending_local: dict, conflicts_store: Path, device_id: str,
              retry_delays: tuple[float, ...] = (2.0, 5.0, 10.0), pre_push_check=None,
              pull_only: bool = False) -> dict:
    """Synchronize one checkout and return publication, checkout and conflict state.

    baseline maps commit to the last applied remote revision. pending_local is
    an optional status record from the previous invocation; the checkout and
    private Git ref carry the durable content across invocations. Pull-only
    checkouts instead discard local changes after validating the fetched commit.
    """
    result = {"ok": False, "auth_error": False, "pending_publish": False, "pending_local": {},
              "baseline": dict(baseline), "conflicts": [], "files_synced": False,
              "push_attempts": 0}
    try:
        if scope not in {"company", "personal"}:
            raise GitError("invalid_scope", "The capability repository scope is invalid.")
        _status_ref(device_id)
        with _locked_repo(repo_dir, sync_branch):
            ref = _asset_ref(repo_dir, sync_branch)
            head = _oid(repo_dir, "HEAD^{commit}")
            current_ref = _output(repo_dir, "symbolic-ref", "-q", "HEAD").strip().decode("utf-8")
            if current_ref != ref:
                if head:
                    raise GitError("wrong_branch", "The capability checkout is on a different branch.")
                _git(repo_dir, "symbolic-ref", "HEAD", ref)
            pending_ref = f"refs/tower-sync/pending/{sync_branch}"
            tracking_ref = f"refs/tower-sync/upstream/{sync_branch}"
            if pull_only:
                remote = _pull_checkout(repo_dir, repo_url, ref, tracking_ref, pending_ref, baseline)
                result.update(ok=True, files_synced=True, local_commit=remote, baseline={"commit": remote})
                return result
            previous_pending = _oid(repo_dir, pending_ref)
            previous_remote = _oid(repo_dir, tracking_ref)
            link_cache = {}
            delays = iter(retry_delays[:3])
            while True:
                snapshot, local = _snapshot(repo_dir, head)
                for asset, entries in local.items():
                    _validate_asset(repo_dir, asset, entries, link_cache)
                if snapshot != head or previous_pending or pending_local or result["pending_publish"]:
                    result.update(pending_publish=bool(head or local),
                                  pending_local={"commit": snapshot} if head or local else {})
                    _git(repo_dir, "update-ref", pending_ref, snapshot)
                _git(repo_dir, "fetch", "--no-tags", "--no-recurse-submodules", "--no-write-fetch-head",
                     "--", repo_url, f"+{ref}:{tracking_ref}")
                remote = _oid(repo_dir, f"{tracking_ref}^{{commit}}")
                assert remote is not None
                expected = baseline.get("commit")
                if not isinstance(expected, str) or not _OID.fullmatch(expected):
                    expected = previous_remote
                if expected and _oid(repo_dir, f"{expected}^{{commit}}"):
                    ancestry = _git(repo_dir, "merge-base", "--is-ancestor", expected, remote, check=False)
                    if ancestry.returncode:
                        raise GitError("remote_history_changed", "The asset branch history was replaced.")
                candidate, conflicts, changed = _make_candidate(
                    repo_dir, snapshot, local, remote, scope, conflicts_store, link_cache)
                result["conflicts"] = list({
                    record["asset"]: record for record in [*result["conflicts"], *conflicts]
                }.values())
                result.update(pending_publish=bool(changed),
                              pending_local={"commit": candidate, "assets": changed} if changed else {})
                if changed:
                    _git(repo_dir, "update-ref", pending_ref, candidate)
                # Apply first so edits made during a push build on the merged
                # checkout and can be captured on the next attempt or round.
                _apply_checkout(repo_dir, head, snapshot, candidate)
                head = candidate
                result.update(baseline={"commit": remote}, local_commit=candidate)
                previous_remote = remote
                if changed:
                    if pre_push_check is not None:
                        try:
                            report = _check_candidate(repo_dir, remote, candidate, scope, pre_push_check)
                        except (OSError, RuntimeError, ValueError, TypeError):
                            report = {"ok": False, "blocked": [{"reason": "staged_check_failed"}]}
                        if report.get("ok") is not True:
                            result.update(error="safety_gate", gate_blocked=True, gate_report=report,
                                          blocked=report.get("blocked", []))
                            return result
                    result["push_attempts"] += 1
                    try:
                        _push(repo_dir, repo_url, candidate, ref)
                    except GitError as exc:
                        if exc.code != "non_fast_forward":
                            raise
                        delay = next(delays, None)
                        if delay is not None:
                            sleep(delay)
                            continue
                        result.update(exc.as_result())
                    else:
                        result.update(baseline={"commit": candidate}, pending_publish=False, pending_local={})
                if not result["pending_publish"]:
                    _git(repo_dir, "update-ref", "-d", pending_ref)
                    result.update(files_synced=True, ok=True)
                return result
    except GitError as exc:
        result.update(exc.as_result())
    except OSError:
        result.update(GitError("local_io_error", "Unable to update local capability storage.").as_result())
    return result


def publish_device_status(repo_dir: Path, *, repo_url: str, device_id: str, payload: dict) -> dict:
    """Publish the device snapshot, using a fast-forward when force-push is rejected."""
    try:
        ref = _status_ref(device_id)
        status = {**payload, "device_id": device_id}
        content = json.dumps(status, ensure_ascii=True, allow_nan=False, sort_keys=True).encode("ascii")
        if len(content) > _STATUS_MAX_BYTES:
            raise GitError("status_too_large", "The device status exceeds the snapshot size limit.")
        with _locked_repo(repo_dir):
            oid = _output(repo_dir, "hash-object", "-w", "--stdin", data=content).strip()
            tree = _output(repo_dir, "mktree", data=b"100644 blob " + oid + b"\tstatus.json\n")
            tree = tree.strip().decode("ascii")
            commit = _commit(repo_dir, tree, None, "Tower device status")
            try:
                _push(repo_dir, repo_url, commit, ref, status=True)
            except GitError as exc:
                if exc.code not in {"branch_protected", "non_fast_forward", "push_failed"}:
                    raise
                if _output(repo_dir, "ls-remote", "--refs", "--", repo_url, ref).strip():
                    tracking = _STATUS_TRACKING + device_id
                    _git(repo_dir, "fetch", "--no-tags", "--no-recurse-submodules", "--no-write-fetch-head",
                         "--", repo_url, f"+{ref}:{tracking}")
                    parent = _oid(repo_dir, f"{tracking}^{{commit}}")
                    if parent is None:
                        raise GitError("invalid_status", "The device status ref does not point to a commit.")
                    if _oid(repo_dir, f"{parent}^{{tree}}") == tree:
                        return {"ok": True, "auth_error": False, "commit": parent}
                    commit = _commit(repo_dir, tree, parent, "Tower device status")
                _push(repo_dir, repo_url, commit, ref, status=False)
        return {"ok": True, "auth_error": False, "commit": commit}
    except (TypeError, ValueError):
        return GitError("invalid_status", "The device status must be a JSON object.").as_result()
    except GitError as exc:
        return exc.as_result()
    except OSError:
        return GitError("local_io_error", "Unable to update local capability storage.").as_result()


def fetch_device_statuses(repo_dir: Path, *, repo_url: str) -> list[dict]:
    """Return current snapshots. Failed access raises GitError instead of returning stale data."""
    with _locked_repo(repo_dir):
        _git(repo_dir, "fetch", "--no-tags", "--no-recurse-submodules", "--prune", "--no-write-fetch-head", "--",
             repo_url, f"+{_STATUS_PREFIX}*:{_STATUS_TRACKING}*")
        refs = _output(repo_dir, "for-each-ref", "--format=%(refname)", _STATUS_TRACKING).splitlines()
        statuses = []
        for raw_ref in refs:
            ref = raw_ref.decode("utf-8", errors="replace")
            device = ref.removeprefix(_STATUS_TRACKING)
            if not _DEVICE_ID.fullmatch(device):
                continue
            oid = _oid(repo_dir, f"{ref}:status.json")
            if oid is None:
                continue
            if int(_output(repo_dir, "cat-file", "-s", oid)) > _STATUS_MAX_BYTES:
                continue
            result = _git(repo_dir, "cat-file", "blob", oid, check=False)
            if result.returncode:
                continue
            try:
                status = json.loads(result.stdout)
            except (UnicodeError, ValueError):
                continue
            if isinstance(status, dict) and status.get("device_id") == device:
                statuses.append(status)
    return statuses


def list_history(repo_dir: Path, *, limit: int = 20) -> list[dict]:
    if limit <= 0 or not (repo_dir / ".git").exists() or _oid(repo_dir, "HEAD^{commit}") is None:
        return []
    raw = _output(repo_dir, "log", f"--max-count={limit}", "-z", "--format=%H%x00%ct%x00%s", "HEAD")
    fields = raw.decode("utf-8", errors="replace").removesuffix("\0").split("\0")
    return [{"commit": oid, "timestamp": datetime.fromtimestamp(int(timestamp), timezone.utc).isoformat(),
             "subject": subject}
            for oid, timestamp, subject in zip(fields[::3], fields[1::3], fields[2::3])]


def rollback_to_commit(repo_dir: Path, *, commit_sha: str, sync_branch: str) -> dict:
    """Restore an earlier branch tree in a new commit, retaining all branch history."""
    try:
        if not _OID.fullmatch(commit_sha):
            raise GitError("invalid_commit", "A full commit ID is required for rollback.")
        with _locked_repo(repo_dir, sync_branch):
            ref = _asset_ref(repo_dir, sync_branch)
            head = _oid(repo_dir, "HEAD^{commit}")
            if not head or _output(repo_dir, "symbolic-ref", "-q", "HEAD").strip().decode("utf-8") != ref:
                raise GitError("wrong_branch", "The capability checkout is on a different branch.")
            if _git(repo_dir, "merge-base", "--is-ancestor", commit_sha, head, check=False).returncode:
                raise GitError("invalid_commit", "The rollback commit is outside the asset branch history.")
            if _output(repo_dir, "status", "--porcelain", "-z"):
                raise GitError("dirty_checkout", "Publish or save local changes before rolling back.")
            tree = _oid(repo_dir, f"{commit_sha}^{{tree}}")
            assert tree is not None
            if tree == _oid(repo_dir, f"{head}^{{tree}}"):
                return {"ok": True, "auth_error": False, "commit": head, "changed": False}
            commit = _commit(repo_dir, tree, head, f"Revert capabilities to {commit_sha}")
            _git(repo_dir, "reset", "--keep", "--quiet", commit)
            _git(repo_dir, "update-ref", f"refs/tower-sync/pending/{sync_branch}", commit)
            return {"ok": True, "auth_error": False, "commit": commit, "changed": True,
                    "pending_publish": True}
    except GitError as exc:
        return exc.as_result()
    except OSError:
        return GitError("local_io_error", "Unable to update local capability storage.").as_result()
