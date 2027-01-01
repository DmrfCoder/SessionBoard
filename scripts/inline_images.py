"""Serve only image files explicitly referenced by visible Markdown messages."""
import hashlib
import html
import string
import os
from pathlib import Path
import re
import threading
from urllib.parse import unquote, urlsplit

import file_preview

MARKDOWN_IMAGE = re.compile(r'!\[(?:\\.|[^\]\\])*\]\(\s*(<[^>\n]+>|(?:\\.|[^\s)])+)(?:\s+["\'][^\n]*?["\'])?\s*\)')
HTML_IMAGE = re.compile(r'<img\b(?:[^>"\']|"[^"]*"|\'[^\']*\')*>', re.IGNORECASE)
HTML_ATTR = re.compile(
    r'''([^\s/<>="'`]+)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|[^\s>]+))?''', re.DOTALL,
)
COMMONMARK_ESCAPE = re.compile(r'\\([' + re.escape(string.punctuation) + r'])')


def has_inline_image_syntax(text):
    return bool(isinstance(text, str) and text and ('![' in text or '<img' in text.lower()))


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


def capture_images(text, session_id, timestamp, message_index, first_index, data_dir, *, cwd=None, home=None, extra_roots=()):
    """Capture only authorized local image references as durable numeric endpoints."""
    refs, locations, seen = [], {}, set()
    if not has_inline_image_syntax(text):
        return refs, locations
    matches = [(m.start(), COMMONMARK_ESCAPE.sub(r'\1', m.group(1).strip("<>")))
               for m in MARKDOWN_IMAGE.finditer(text)]
    for tag in HTML_IMAGE.finditer(text):
        for attr in HTML_ATTR.finditer(tag.group()[4:-1]):
            if attr.group(1).lower() == "src":
                source = attr.group(2) if attr.group(2) is not None else attr.group(3)
                if source is not None:
                    matches.append((tag.start(), html.unescape(source)))
                break
    if not matches:
        return refs, locations

    def resolve_root(root):
        if isinstance(root, (str, Path)) and str(root).strip():
            try:
                return Path(root).resolve(strict=False)
            except (OSError, RuntimeError, ValueError):
                pass
        return None

    cwd_root = resolve_root(cwd)
    repo_root = _cached_repo_root(cwd_root, home=home, data_dir=data_dir)
    roots = [cwd_root, repo_root]
    for root in extra_roots:
        resolved = resolve_root(root)
        roots.extend((resolved, _cached_repo_root(resolved, home=home, data_dir=data_dir)))
    allowed_roots = list(dict.fromkeys(root for root in roots if root is not None))
    for _, source in sorted(matches, key=lambda item: item[0]):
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
        try:
            candidate = Path(raw_path)
            if not parsed.scheme and (raw_path == "~" or raw_path.startswith("~/")):
                if raw_path == "~":
                    continue
                home_path = Path(home) if home is not None else Path.home()
                candidates = [((home_path / raw_path[2:]).resolve(strict=False), None)]
            elif candidate.is_absolute():
                candidates = [(candidate.resolve(strict=False), None)]
            elif parsed.scheme == "file":
                continue
            else:
                candidates = [((root / candidate).resolve(strict=False), root) for root in allowed_roots]
        except (OSError, RuntimeError, ValueError):
            continue
        key = hashlib.sha256(f"{session_id}:{timestamp}:{source}".encode()).hexdigest()
        for path, base_root in candidates:
            if base_root is not None and not _is_within(path, base_root):
                continue
            if path.suffix.lower() not in FORMATS:
                continue
            if not file_preview.is_allowed_preview_path(path, allowed_roots, data_dir=data_dir, home=home):
                continue
            saved = Path(data_dir) / "inline-images" / (key + path.suffix.lower())
            temporary = None
            try:
                if not saved.is_file():
                    if not path.is_file() or path.stat().st_size > MAX_BYTES:
                        continue
                    raw = path.read_bytes()
                    if len(raw) > MAX_BYTES or not image_mime(raw):
                        continue
                    saved.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                    temporary = saved.with_name(saved.name + f".{os.getpid()}.{threading.get_ident()}.tmp")
                    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                    with os.fdopen(descriptor, "wb") as out:
                        out.write(raw)
                    os.replace(temporary, saved)
                index = first_index + len(refs)
                refs.append(dict(source=source, url=f"/api/sessions/{session_id}/images/{message_index}/{index}"))
                locations[(message_index, index)] = dict(kind="file", path=str(saved))
                break
            except OSError:
                continue
            finally:
                if temporary is not None:
                    try:
                        temporary.unlink(missing_ok=True)
                    except OSError:
                        pass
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
