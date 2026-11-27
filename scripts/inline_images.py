"""Serve only image files explicitly referenced by visible Markdown messages."""
import hashlib
import os
from pathlib import Path
import re
import threading
from urllib.parse import unquote, urlsplit

import file_preview

MARKDOWN_IMAGE = re.compile(r'!\[(?:\\.|[^\]\\])*\]\(\s*(<[^>\n]+>|(?:\\.|[^\s)])+)(?:\s+["\'][^\n]*?["\'])?\s*\)')
FORMATS = {
    ".png": ("image/png", lambda b: b.startswith(b"\x89PNG\r\n\x1a\n")),
    ".jpg": ("image/jpeg", lambda b: b.startswith(b"\xff\xd8\xff")),
    ".jpeg": ("image/jpeg", lambda b: b.startswith(b"\xff\xd8\xff")),
    ".gif": ("image/gif", lambda b: b.startswith((b"GIF87a", b"GIF89a"))),
    ".webp": ("image/webp", lambda b: b.startswith(b"RIFF") and b[8:12] == b"WEBP"),
}
MAX_BYTES = 15 * 1024 * 1024
_REPO_ROOT_CACHE_MAX = 512
_REPO_ROOT_CACHE = {}
_REPO_ROOT_CACHE_LOCK = threading.Lock()


def _cached_repo_root(cwd_root, *, home=None, data_dir=None):
    if cwd_root is None:
        return None
    finder = file_preview._find_repo_root
    key = (id(finder), str(cwd_root), str(home or ""), str(data_dir or ""))
    with _REPO_ROOT_CACHE_LOCK:
        if key in _REPO_ROOT_CACHE:
            return _REPO_ROOT_CACHE[key]
    resolved = finder(
        cwd_root,
        prefixes=file_preview.safe_user_prefixes(home=home),
        home=home,
        data_dir=data_dir,
    )
    with _REPO_ROOT_CACHE_LOCK:
        if len(_REPO_ROOT_CACHE) >= _REPO_ROOT_CACHE_MAX:
            _REPO_ROOT_CACHE.pop(next(iter(_REPO_ROOT_CACHE)), None)
        _REPO_ROOT_CACHE[key] = resolved
    return resolved


def _is_within(path, root):
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def image_mime(raw):
    # Native screenshot tools may save JPEG bytes with a .png filename.
    return next((mime for mime, matches in FORMATS.values() if matches(raw)), None)


def capture_images(text, session_id, timestamp, message_index, first_index, data_dir, *, cwd=None, home=None):
    """Return original Markdown source -> numeric board endpoint mappings.

    Retain the source text for quoting and context extraction. The cache key
    survives service restarts and disappearance of the original temporary file.
    No endpoint accepts a client-selected filesystem path.
    """
    refs, locations, seen = [], {}, set()
    if not text or "![" not in text:
        return refs, locations
    matches = list(MARKDOWN_IMAGE.finditer(text))
    if not matches:
        return refs, locations
    cwd_root = None
    if isinstance(cwd, (str, Path)) and str(cwd).strip():
        try:
            cwd_root = Path(cwd).resolve(strict=False)
        except (OSError, RuntimeError, ValueError):
            cwd_root = None
    repo_root = _cached_repo_root(cwd_root, home=home, data_dir=data_dir)
    allowed_roots = [r for r in (cwd_root, repo_root) if r is not None]
    for match in matches:
        source = match.group(1).strip("<>")
        if source in seen:
            continue
        seen.add(source)
        try:
            parsed = urlsplit(source)
        except ValueError:
            continue
        if parsed.scheme and (parsed.scheme != "file" or parsed.netloc not in {"", "localhost"}):
            continue
        raw_path = unquote(parsed.path)
        if not raw_path or "\x00" in raw_path:
            continue
        is_relative = False
        rel_root = cwd_root
        try:
            if not parsed.scheme and (raw_path == "~" or raw_path.startswith("~/")):
                if raw_path == "~":
                    continue
                home_path = Path(home) if home is not None else Path.home()
                path = (home_path / raw_path[2:]).resolve(strict=False)
            else:
                candidate = Path(raw_path)
                if not candidate.is_absolute():
                    if parsed.scheme == "file" or cwd_root is None:
                        continue
                    is_relative = True
                    path = (cwd_root / candidate).resolve(strict=False)
                    if _is_within(path, cwd_root) and not path.exists() and repo_root is not None:
                        repo_cand = (repo_root / candidate).resolve(strict=False)
                        if _is_within(repo_cand, repo_root) and repo_cand.is_file():
                            path = repo_cand
                            rel_root = repo_root
                else:
                    path = candidate.resolve(strict=False)
        except (OSError, RuntimeError, ValueError):
            continue
        fmt = FORMATS.get(path.suffix.lower())
        if fmt is None:
            continue
        if is_relative and not _is_within(path, rel_root):
            continue
        if not file_preview.is_allowed_preview_path(path, allowed_roots, data_dir=data_dir, home=home):
            continue
        key = hashlib.sha256(f"{session_id}:{timestamp}:{source}".encode()).hexdigest()
        saved = Path(data_dir) / "inline-images" / (key + path.suffix.lower())
        try:
            if not saved.is_file():
                if not path.is_file() or path.stat().st_size > MAX_BYTES:
                    continue
                raw = path.read_bytes()
                mime = image_mime(raw)
                if len(raw) > MAX_BYTES or not mime:
                    continue
                saved.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                temporary = saved.with_name(saved.name + f".{os.getpid()}.tmp")
                descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(descriptor, "wb") as out:
                    out.write(raw)
                os.replace(temporary, saved)
            index = first_index + len(refs)
            refs.append(dict(source=source, url=f"/api/sessions/{session_id}/images/{message_index}/{index}"))
            locations[(message_index, index)] = dict(kind="file", path=str(saved))
        except OSError:
            continue
    return refs, locations


def read_saved_image(location):
    try:
        path = Path(location["path"])
        fmt = FORMATS.get(path.suffix.lower())
        if fmt is None or path.stat().st_size > MAX_BYTES:
            return None
        raw = path.read_bytes()
        mime = image_mime(raw)
        return (mime, raw) if len(raw) <= MAX_BYTES and mime else None
    except (OSError, KeyError, TypeError):
        return None
