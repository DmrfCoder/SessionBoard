"""Project Skills under Tower ownership. Callers serialize runs and persist the ledger.

The ledger is keyed by absolute link path. Each entry records the raw target,
the link's filesystem identity, its source kind, and any original backup.
"""

import ctypes
from dataclasses import dataclass
import errno
import hashlib
import os
from pathlib import Path
import re
import shutil
import stat
import sys
import tempfile
import time

from . import models


_IGNORED = {".git", "__pycache__", ".DS_Store", "node_modules"}
_RUN_NAME = re.compile(r"run-[0-9]{20}-[a-z0-9_]{8}")
_HOSTS = models.HOST_SKILL_ROOTS


def _absolute(path):
    path = Path(os.path.abspath(path))
    # macOS exposes its temporary directories through these system aliases.
    if sys.platform == "darwin" and len(path.parts) > 1:
        alias = Path("/") / path.parts[1]
        expected = Path("/private") / alias.name
        if alias.name in {"tmp", "var"} and alias.is_symlink():
            if os.readlink(alias) == str(expected):
                return expected.joinpath(*path.parts[2:])
    return path


def _stat(path):
    try:
        return path.lstat()
    except FileNotFoundError:
        return None


def _physical_directory(path, *, create=False):
    for directory in (*reversed(path.parents), path):
        info = _stat(directory)
        if info is None and create:
            directory.mkdir(exist_ok=True)
            info = directory.lstat()
        if info is None or not stat.S_ISDIR(info.st_mode):
            raise ValueError(f"Expected a physical directory: {directory}")


def _valid_name(name):
    return (
        isinstance(name, str) and name not in {"", ".", ".."}
        and "/" not in name and "\x00" not in name and not name.startswith(".")
    )


def _identity(info):
    return info.st_dev, info.st_ino, getattr(info, "st_birthtime", None)


def _owned(path, entry, info):
    return (
        isinstance(entry, dict) and info is not None and stat.S_ISLNK(info.st_mode)
        and list(_identity(info)) == entry.get("identity")
        and os.readlink(path) == entry.get("target")
    )


def _rename(first, second, *, exchange):
    """Atomically exchange entries or rename without overwriting a destination."""
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform == "darwin":
        result = libc.renamex_np(os.fsencode(first), os.fsencode(second), 0x2 if exchange else 0x4)
    elif sys.platform.startswith("linux") and hasattr(libc, "renameat2"):
        result = libc.renameat2(-100, os.fsencode(first), -100, os.fsencode(second), 0x2 if exchange else 0x1)
    else:
        raise OSError(errno.ENOTSUP, "Atomic Skill rename is unavailable")
    if result:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), str(second))


def _file_fingerprint(path, info, *, dir_fd=None):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(path, flags, dir_fd=dir_fd), "rb") as stream:
        opened = os.fstat(stream.fileno())
        if not stat.S_ISREG(opened.st_mode) or _identity(info) != _identity(opened):
            raise ValueError(f"Skill changed while scanning: {path}")
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    return ("file", digest, bool(info.st_mode & 0o111)), opened.st_size


def _fingerprint(path, *, filtered=False, validate=False):
    """Hash regular files and link text without walking through nested links."""
    files = {}
    size = 0
    root_info = path.lstat()
    if stat.S_ISLNK(root_info.st_mode):
        return {"": ("link", os.readlink(path))}, 0
    if stat.S_ISREG(root_info.st_mode):
        fingerprint, size = _file_fingerprint(path, root_info)
        return {"": fingerprint}, size
    if not stat.S_ISDIR(root_info.st_mode):
        raise ValueError(f"Unsupported Skill entry: {path}")

    def fail(error):
        raise error

    for directory, folders, names, fd in os.fwalk(path, onerror=fail):
        relative = Path(directory).relative_to(path)
        for name in folders + names:
            if filtered and (name in _IGNORED or name.endswith(".pyc")):
                if name in folders:
                    folders.remove(name)
                continue
            entry = relative / name
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if stat.S_ISLNK(info.st_mode):
                target = os.readlink(name, dir_fd=fd)
                if validate:
                    resolved = (path / entry).resolve(strict=True)
                    if Path(target).is_absolute() or not resolved.is_relative_to(path):
                        raise ValueError(f"Escaping or nonportable Skill symlink: {entry}")
                files[str(entry)] = ("link", target)
            elif stat.S_ISDIR(info.st_mode):
                files[str(entry)] = ("directory",)
            elif stat.S_ISREG(info.st_mode):
                files[str(entry)], entry_size = _file_fingerprint(name, info, dir_fd=fd)
                size += entry_size
            else:
                raise ValueError(f"Unsupported Skill entry: {entry}")
    return files, size


def _copy_entry(source, destination):
    mode = source.lstat().st_mode
    if stat.S_ISLNK(mode):
        destination.symlink_to(os.readlink(source))
    elif stat.S_ISDIR(mode):
        shutil.copytree(source, destination, symlinks=True)
    elif stat.S_ISREG(mode):
        shutil.copy2(source, destination, follow_symlinks=False)
    else:
        raise ValueError("Unsupported Skill entry")


class _Backups:
    def __init__(self, root, protected, retention):
        if retention < 1:
            raise ValueError("backup_retention must be positive")
        self.root = _absolute(root)
        if any(self.root.is_relative_to(path) or path.is_relative_to(self.root)
               for path in protected):
            raise ValueError("Backup directory overlaps a Skill or host root")
        self.retention = retention
        self.run = None

    def _runs(self):
        if _stat(self.root) is None:
            return []
        _physical_directory(self.root)
        return sorted(
            (path for path in self.root.iterdir()
             if _RUN_NAME.fullmatch(path.name) and stat.S_ISDIR(path.lstat().st_mode)),
            reverse=True,
        )

    def save(self, host, source, *, reuse=False):
        snapshot = _fingerprint(source)
        if reuse:
            for run in self._runs():
                host_backup = run / host
                info = _stat(host_backup)
                if info is None or not stat.S_ISDIR(info.st_mode):
                    continue
                prior = host_backup / source.name
                if _stat(prior) is not None and _fingerprint(prior) == snapshot:
                    return prior, snapshot
        if self.run is None:
            _physical_directory(self.root, create=True)
            self.run = Path(tempfile.mkdtemp(prefix=f"run-{time.time_ns():020d}-", dir=self.root))
        host_backup = self.run / host
        _physical_directory(host_backup, create=True)
        destination = host_backup / source.name
        _copy_entry(source, destination)
        if _fingerprint(destination) != snapshot:
            raise ValueError(f"Skill changed during backup: {source}")
        return destination, snapshot

    def prune(self):
        if self.run is None:
            return
        runs = self._runs()
        # Keep the current run even if the system clock moved backward.
        older = [path for path in runs if path != self.run]
        keep = {self.run, *older[:self.retention - 1]}
        for path in runs:
            if path not in keep and _stat(path / ".keep-displaced") is None:
                shutil.rmtree(path)

    def keep_displaced(self):
        (self.run / ".keep-displaced").touch()

    def save_referent(self, host, name, source):
        destination = self.run / ".referents" / host / name
        if destination.is_relative_to(source):
            # The external directory stays in place. Archiving it here would
            # recurse into the archive itself.
            return None
        _physical_directory(destination.parent, create=True)
        snapshot = _fingerprint(source)
        _copy_entry(source, destination)
        if _fingerprint(destination) != snapshot or _fingerprint(source) != snapshot:
            raise ValueError("Skill link target changed during backup")
        return destination


def _result(ledger):
    return {
        "managed_links": ledger, "projected": [], "removed": [], "restored": [],
        "cleaned_count": 0, "released_bytes": 0, "backup_path": None,
        "divergent_conflicts": [], "errors": [],
    }


def _record_error(report, path, error):
    report["errors"].append({"path": str(path), "error": str(error)})


def _host_directories(host_roots, report, *, create):
    roots = {}
    aliases = []
    for host in _HOSTS:
        if host not in host_roots:
            continue
        root = _absolute(host_roots[host])
        try:
            info = _stat(root)
            if info is None and not create:
                continue
            if info is not None and stat.S_ISLNK(info.st_mode):
                _physical_directory(root.parent, create=False)
                aliases.append(root)
                continue
            _physical_directory(root, create=create)
            if any(root.is_relative_to(other) or other.is_relative_to(root)
                   for other in roots.values()):
                raise ValueError("Host Skill roots overlap")
            roots[host] = root
        except (OSError, ValueError) as error:
            _record_error(report, root, error)
    # Resolve aliases only after all physical roots have been checked.
    for root in aliases:
        try:
            if root.resolve(strict=True) not in roots.values():
                raise ValueError("Host Skill root is not a shared directory")
        except (OSError, RuntimeError, ValueError) as error:
            _record_error(report, root, error)
    return roots


def _replace(path, expected, prepare, *, snapshot=None):
    """Swap the entry, then verify the displaced entry before disposing of it."""
    stage = Path(tempfile.mkdtemp(prefix=".tower-skill-", dir=path.parent))
    staged = stage / path.name
    cleanup = True
    try:
        prepare(staged)
        if _identity(path.lstat()) != _identity(expected):
            raise ValueError("Skill entry changed before replacement")
        _rename(staged, path, exchange=True)
        cleanup = False
        try:
            if _identity(staged.lstat()) != _identity(expected):
                raise ValueError("Skill entry changed during replacement")
            if snapshot is not None and _fingerprint(staged) != snapshot:
                raise ValueError("Skill content changed after backup")
        except BaseException:
            _rename(staged, path, exchange=True)
            cleanup = True
            raise
        cleanup = True
    finally:
        if cleanup:
            shutil.rmtree(stage)


def _install_link(path, target, kind, ledger, report, *, expected=None,
                  backup=None, snapshot=None):
    if expected is None:
        path.symlink_to(target)
    else:
        _replace(path, expected, lambda staged: staged.symlink_to(target), snapshot=snapshot)
    previous = ledger.get(str(path), {})
    ledger[str(path)] = {
        "target": str(target), "identity": list(_identity(path.lstat())), "kind": kind,
        "backup": str(backup) if backup is not None else previous.get("backup"),
    }
    report["projected"].append(str(path))
    if snapshot is not None:
        report["cleaned_count"] += 1
        report["released_bytes"] += snapshot[1]


def _conflict(report, host, path, reason, backup=None, *, active_source=None, **details):
    report["divergent_conflicts"].append({
        "host": host, "name": path.name, "path": str(path), "reason": reason,
        "backup_path": str(backup) if backup is not None else None,
        "displaced": active_source is not None,
        "active_source": str(active_source) if active_source is not None else None,
        **details,
    })


def _same_content(path, canonical_hash, allowed_roots):
    if path.is_symlink():
        path = path.resolve(strict=True)
        _physical_directory(path)
        if not any(path.is_relative_to(root) for root in allowed_roots):
            marker = _stat(path / "SKILL.md")
            if marker is None or not stat.S_ISREG(marker.st_mode):
                raise ValueError("External link does not point to a physical Skill")
    return _fingerprint(path, filtered=True, validate=True)[0] == canonical_hash


def _project(canonical_skills, roots, ledger, backups, report, *, force, create, archive_displaced=None):
    for name, target in canonical_skills.items():
        target = _absolute(target)
        try:
            if not _valid_name(name):
                raise ValueError(f"Invalid Skill name: {name!r}")
            if any(target.is_relative_to(root) or root.is_relative_to(target)
                   for root in roots.values()):
                raise ValueError("Canonical Skill overlaps a host Skill root")
            _physical_directory(target)
            canonical_hash = _fingerprint(target, filtered=True, validate=True)[0]
        except (OSError, RuntimeError, ValueError) as error:
            _record_error(report, target, error)
            continue
        for host, root in roots.items():
            path = root / name
            try:
                info = _stat(path)
                entry = ledger.get(str(path))
                if info is None:
                    if create:
                        _install_link(path, target, "canonical", ledger, report)
                    continue
                owned = _owned(path, entry, info)
                if owned:
                    if entry["target"] == str(target) and entry["kind"] == "canonical":
                        continue
                    if entry["kind"] == "canonical":
                        _install_link(path, target, "canonical", ledger, report, expected=info)
                        continue
                if not (stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode) or stat.S_ISREG(info.st_mode)):
                    _conflict(report, host, path, "unsupported_entry")
                    continue
                reason = "different_content"
                try:
                    identical = _same_content(path, canonical_hash, (*roots.values(), target))
                except (OSError, RuntimeError, ValueError):
                    identical = False
                    reason = "unsafe_or_unreadable_content"
                replacing = identical or force
                backup, snapshot = backups.save(host, path, reuse=not replacing)
                if replacing:
                    details = {}
                    if not identical:
                        if archive_displaced is None:
                            backups.keep_displaced()
                            if stat.S_ISLNK(info.st_mode):
                                try:
                                    source = _skill_directory(path)
                                except (OSError, RuntimeError, ValueError):
                                    source = None
                                if source is not None:
                                    referent = backups.save_referent(host, path.name, source)
                                    if referent is not None:
                                        details["referent_backup"] = str(referent)
                        else:
                            details["archive_path"] = str(archive_displaced(host, path, backup, target))
                    _install_link(path, target, "canonical", ledger, report, expected=info,
                                  backup=(entry.get("backup") or backup) if owned else backup,
                                  snapshot=snapshot)
                    if not identical:
                        _conflict(report, host, path, reason, backup, active_source=target, **details)
                else:
                    _conflict(report, host, path, reason, backup)
            except (OSError, RuntimeError, ValueError) as error:
                _record_error(report, path, error)


def _remove_owned(path, expected):
    stage = Path(tempfile.mkdtemp(prefix=".tower-skill-", dir=path.parent))
    staged = stage / path.name
    try:
        _rename(path, staged, exchange=False)
        if _identity(staged.lstat()) != _identity(expected):
            _rename(staged, path, exchange=False)
            raise ValueError("Skill link changed during removal")
        staged.unlink()
    finally:
        if _stat(staged) is None:
            stage.rmdir()


def _prune_canonical(canonical_skills, roots, ledger, report):
    for key, entry in list(ledger.items()):
        path = Path(key)
        if path.parent not in roots.values() or entry.get("kind") != "canonical":
            continue
        if path.name in canonical_skills:
            continue
        try:
            info = _stat(path)
            if _owned(path, entry, info):
                _remove_owned(path, info)
                report["removed"].append(key)
            del ledger[key]
        except (OSError, ValueError) as error:
            _record_error(report, path, error)


def _finish(backups, report):
    if backups.run is not None:
        report["backup_path"] = str(backups.run)
        try:
            backups.prune()
        except OSError as error:
            _record_error(report, backups.root, error)
    return report


def project_skills(canonical_skills, *, host_roots, managed_links, backup_root,
                   backup_retention=10, force_replace_duplicates=True, archive_displaced=None):
    """Project canonical Skills and reconcile existing entries in enabled hosts."""
    report = _result(managed_links)
    protected = [_absolute(path) for path in (*host_roots.values(), *canonical_skills.values())]
    backups = _Backups(backup_root, protected, backup_retention)
    roots = _host_directories(host_roots, report, create=bool(canonical_skills))
    _project(canonical_skills, roots, managed_links, backups, report,
             force=force_replace_duplicates, create=True, archive_displaced=archive_displaced)
    _prune_canonical(canonical_skills, roots, managed_links, report)
    return _finish(backups, report)


@dataclass
class _HostCopy:
    host: str
    path: Path
    info: os.stat_result
    source: Path | None = None
    identity: tuple | None = None
    fingerprint: dict | None = None


def _skill_directory(path):
    source = path.resolve(strict=True)
    _physical_directory(source)
    marker = _stat(source / "SKILL.md")
    if marker is None or not stat.S_ISREG(marker.st_mode):
        raise ValueError("Not a physical Skill")
    return source


def _latest_file_mtime(path):
    latest = 0
    for _, _, names, directory in os.fwalk(path):
        for name in names:
            info = os.stat(name, dir_fd=directory, follow_symlinks=False)
            if stat.S_ISREG(info.st_mode):
                latest = max(latest, info.st_mtime_ns)
    return latest


def _dedup_upstream(canonical_skills, roots, ledger, backups, report, anchor_host):
    groups = {}
    for host, root in roots.items():
        try:
            for path in root.iterdir():
                if not _valid_name(path.name) or path.name in canonical_skills:
                    continue
                info = _stat(path)
                if info is not None and (
                    stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode) or stat.S_ISREG(info.st_mode)
                ):
                    groups.setdefault(path.name, []).append(_HostCopy(host, path, info))
        except OSError as error:
            _record_error(report, root, error)

    for group in groups.values():
        if len(group) < 2:
            continue
        candidates = []
        for copy in group:
            try:
                copy.source = _skill_directory(copy.path)
                if any(root.is_relative_to(copy.source) for root in roots.values()):
                    copy.source = None
                    continue
                copy.identity = _identity(copy.source.lstat())
                copy.fingerprint = _fingerprint(copy.source, filtered=True, validate=True)[0]
                candidates.append(copy)
            except (OSError, RuntimeError, ValueError):
                # A broken link or file can occupy a slot without being an anchor.
                continue
        if not candidates or all(copy.identity == candidates[0].identity for copy in group):
            continue
        diverged = any(copy.fingerprint != candidates[0].fingerprint for copy in candidates)
        try:
            selected = min(candidates, key=lambda copy: (
                not stat.S_ISDIR(copy.info.st_mode),
                -_latest_file_mtime(copy.source) if diverged else 0,
                copy.host != anchor_host, _HOSTS.index(copy.host),
            ))
        except OSError as error:
            _record_error(report, group[0].path, error)
            continue
        anchor = selected.source
        prepared = []
        for copy in group:
            if copy.identity == selected.identity:
                continue
            try:
                backup, snapshot = backups.save(copy.host, copy.path)
                different = copy.fingerprint != selected.fingerprint
                referent = None
                if different:
                    backups.keep_displaced()
                    if stat.S_ISLNK(copy.info.st_mode) and copy.source is not None:
                        referent = backups.save_referent(copy.host, copy.path.name, copy.source)
                prepared.append((copy, backup, snapshot, different, referent))
            except (OSError, RuntimeError, ValueError) as error:
                _record_error(report, copy.path, error)
        for copy, backup, snapshot, different, referent in prepared:
            try:
                if (_identity(anchor.lstat()) != selected.identity
                        or _fingerprint(anchor, filtered=True, validate=True)[0] != selected.fingerprint):
                    raise ValueError("Upstream anchor changed during deduplication")
                _install_link(copy.path, anchor, "upstream", ledger, report, expected=copy.info,
                              backup=backup, snapshot=snapshot)
                if different:
                    details = {"referent_backup": str(referent)} if referent else {}
                    _conflict(report, copy.host, copy.path, "upstream_different_content", backup,
                              active_source=anchor, **details)
            except (OSError, RuntimeError, ValueError) as error:
                _record_error(report, copy.path, error)


def consolidate_duplicates(*, canonical_skills, host_roots, managed_links, backup_root,
                           upstream_anchor_host="agents", backup_retention=10,
                           adopt_divergent_to_canonical=True, include_canonical=True):
    """Back up existing duplicates and converge on one source."""
    report = _result(managed_links)
    protected = [_absolute(path) for path in (*host_roots.values(), *canonical_skills.values())]
    backups = _Backups(backup_root, protected, backup_retention)
    roots = _host_directories(host_roots, report, create=False)
    if include_canonical:
        _project(canonical_skills, roots, managed_links, backups, report,
                 force=adopt_divergent_to_canonical, create=False)
    _dedup_upstream(canonical_skills, roots, managed_links, backups, report,
                    upstream_anchor_host)
    return _finish(backups, report)


def uninstall_managed_projections(*, managed_links, restore_backup_dir=None):
    """Remove exact inventoried links and optionally restore copies from a run."""
    report = _result(managed_links)
    restore_root = _absolute(restore_backup_dir) if restore_backup_dir is not None else None
    if restore_root is not None:
        try:
            _physical_directory(restore_root)
        except (OSError, ValueError) as error:
            _record_error(report, restore_root, error)
            return report
    for key, entry in list(managed_links.items()):
        path = Path(key)
        try:
            if not path.is_absolute() or path != _absolute(path):
                raise ValueError("Invalid managed Skill path")
            if _stat(path.parent) is None and _stat(path) is None:
                del managed_links[key]
                continue
            _physical_directory(path.parent)
            expected = _stat(path)
            if not _owned(path, entry, expected):
                del managed_links[key]
                continue
            backup = Path(entry["backup"]) if entry.get("backup") else None
            if backup is not None and restore_root is not None and backup.parent.parent == restore_root:
                if backup.parent.name not in _HOSTS or backup.name != path.name:
                    raise ValueError("Invalid Skill backup path")
                _physical_directory(backup.parent)
                snapshot = _fingerprint(backup)

                def restore(staged):
                    _copy_entry(backup, staged)
                    if _fingerprint(staged) != snapshot:
                        raise ValueError("Backup changed during restore")

                _replace(path, expected, restore)
                report["restored"].append(key)
            else:
                _remove_owned(path, expected)
                report["removed"].append(key)
            del managed_links[key]
        except (OSError, RuntimeError, ValueError) as error:
            _record_error(report, path, error)
    return report
