"""Serve only image files explicitly referenced by visible Markdown messages."""
import hashlib
import os
from pathlib import Path
import re
from urllib.parse import unquote, urlsplit

MARKDOWN_IMAGE = re.compile(r'!\[(?:\\.|[^\]\\])*\]\(\s*(<[^>\n]+>|(?:\\.|[^\s)])+)(?:\s+["\'][^\n]*?["\'])?\s*\)')
FORMATS = {
    ".png": ("image/png", lambda b: b.startswith(b"\x89PNG\r\n\x1a\n")),
    ".jpg": ("image/jpeg", lambda b: b.startswith(b"\xff\xd8\xff")),
    ".jpeg": ("image/jpeg", lambda b: b.startswith(b"\xff\xd8\xff")),
    ".gif": ("image/gif", lambda b: b.startswith((b"GIF87a", b"GIF89a"))),
    ".webp": ("image/webp", lambda b: b.startswith(b"RIFF") and b[8:12] == b"WEBP"),
}
MAX_BYTES = 15 * 1024 * 1024


def image_mime(raw):
    # Native screenshot tools may save JPEG bytes with a .png filename.
    return next((mime for mime, matches in FORMATS.values() if matches(raw)), None)


def capture_images(text, session_id, timestamp, message_index, first_index, data_dir):
    """Return original Markdown source -> numeric board endpoint mappings.

    Retain the source text for quoting and context extraction. The cache key
    survives service restarts and disappearance of the original temporary file.
    No endpoint accepts a client-selected filesystem path.
    """
    refs, locations, seen = [], {}, set()
    for match in MARKDOWN_IMAGE.finditer(text):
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
        path = Path(unquote(parsed.path))
        fmt = FORMATS.get(path.suffix.lower())
        if not path.is_absolute() or fmt is None:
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
