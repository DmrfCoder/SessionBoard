"""Images uploaded through the board: per-session files, new-session drafts, and the
checks that let a host session read only its own uploads."""
import os
from pathlib import Path
import re
import stat
import time

from tatai import paths
import tatai.paths  # for functions whose own local variable is called `paths`
from tatai.core.ids import UUID_TEXT

UPLOADED_IMAGE_PATH_RE = re.compile('^/api/sessions/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})/uploads/([A-Za-z0-9_-]{24}\\.(?:jpg|png|webp|gif))$')
DRAFT_KEEP_SECONDS = 24 * 60 * 60
MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_MESSAGE_IMAGES = 8
IMAGE_FORMATS = {'image/jpeg': ('jpg', lambda data: data.startswith(b'\xff\xd8\xff')), 'image/png': ('png', lambda data: data.startswith(b'\x89PNG\r\n\x1a\n')), 'image/webp': ('webp', lambda data: data.startswith(b'RIFF') and data[8:12] == b'WEBP'), 'image/gif': ('gif', lambda data: data.startswith((b'GIF87a', b'GIF89a'))), 'image/heic': ('heic', lambda data: data[4:8] == b'ftyp' and data[8:12] in (b'heic', b'heix', b'hevc', b'hevx', b'mif1', b'msf1')), 'image/heif': ('heic', lambda data: data[4:8] == b'ftyp' and data[8:12] in (b'heic', b'heix', b'hevc', b'hevx', b'mif1', b'msf1'))}


def uploaded_image_path(session_id, image_id):
    if not UPLOADED_IMAGE_PATH_RE.fullmatch(f'/api/sessions/{session_id}/uploads/{image_id}'):
        raise ValueError('image id')
    path = paths.UPLOADS_DIR / session_id / image_id
    if not path.is_file():
        raise ValueError('image missing')
    return path


def claude_can_read_upload(session_id, tool_input):
    """Permit only a regular board-uploaded image in this Claude session's folder."""
    raw_path = tool_input.get('file_path') if isinstance(tool_input, dict) else None
    if not isinstance(raw_path, str) or '\x00' in raw_path:
        return False
    path = Path(raw_path)
    try:
        expected = uploaded_image_path(session_id, path.name)
        if path != expected:
            return False
        info = expected.lstat()
        return (stat.S_ISREG(info.st_mode) and info.st_nlink == 1
                and expected.resolve(strict=True) == paths.UPLOADS_DIR.parent.resolve() / paths.UPLOADS_DIR.name / session_id / path.name)
    except (OSError, ValueError, RuntimeError):
        return False


def antigravity_can_read_upload(session_id, tool_name, tool_input, launch_id=None):
    """Permit only a regular board-uploaded image in this Antigravity session's folder."""
    if tool_name not in {'read_file', 'view_file'} or not isinstance(tool_input, dict):
        return False
    raw_path = tool_input.get('Path') or tool_input.get('AbsolutePath') or tool_input.get('file_path')
    if not isinstance(raw_path, str) or '\x00' in raw_path:
        return False
    path = Path(raw_path)
    owners = [session_id] + ([launch_id] if isinstance(launch_id, str) and UUID_TEXT.fullmatch(launch_id) else [])
    for owner_id in owners:
        try:
            expected = uploaded_image_path(owner_id, path.name)
            if path != expected:
                continue
            info = expected.lstat()
            if (stat.S_ISREG(info.st_mode) and info.st_nlink == 1
                    and expected.resolve(strict=True) == paths.UPLOADS_DIR.parent.resolve() / paths.UPLOADS_DIR.name / owner_id / path.name):
                return True
        except (OSError, ValueError, RuntimeError):
            continue
    return False


def draft_images(draft_id, image_ids):
    """Validated paths of a new-session draft's uploaded images (none when there are none)."""
    if image_ids in (None, []):
        return []
    if (not isinstance(draft_id, str) or not UUID_TEXT.fullmatch(draft_id) or not isinstance(image_ids, list)
            or len(image_ids) > MAX_MESSAGE_IMAGES or len(set(image_ids)) != len(image_ids)):
        raise ValueError('images')
    paths = []
    for image_id in image_ids:
        if not isinstance(image_id, str) or not UPLOADED_IMAGE_PATH_RE.fullmatch(f'/api/sessions/{draft_id}/uploads/{image_id}'):
            raise ValueError('image id')
        path = tatai.paths.DRAFTS_DIR / draft_id / image_id
        if not path.is_file():
            raise ValueError('image missing')
        paths.append(path)
    return paths


def adopt_draft_images(paths, session_id):
    """File a draft's images under the session they started, where the board serves them."""
    if not paths:
        return []
    directory = tatai.paths.UPLOADS_DIR / session_id
    directory.mkdir(mode=448, parents=True, exist_ok=True)
    adopted = []
    for path in paths:
        target = directory / path.name
        os.replace(path, target)
        adopted.append(target)
    try:
        paths[0].parent.rmdir()
    except OSError:
        pass
    return adopted


def prune_drafts(now=None):
    now = time.time() if now is None else now
    try:
        drafts = list(paths.DRAFTS_DIR.iterdir())
    except OSError:
        return
    for draft in drafts:
        try:
            if now - draft.stat().st_mtime > DRAFT_KEEP_SECONDS:
                for item in draft.iterdir():
                    item.unlink()
                draft.rmdir()
        except OSError:
            continue
