"""Images uploaded through the board: per-session files, new-session drafts, and the
checks that let a host session read only its own uploads."""
import os
from pathlib import Path
import re
import shutil
import stat
import tempfile
import time

from tatai import paths
import tatai.paths  # for functions whose own local variable is called `paths`
from tatai.core.ids import UUID_TEXT
from tatai.core.video_media import companion_paths, read_video_meta

_MEDIA_NAME = r'[A-Za-z0-9_-]{24}\.(?:jpg|png|webp|gif|mp4|mov|webm|m4v)'
_UPLOAD_PREFIX = rf'/api/sessions/({UUID_TEXT.pattern.removeprefix("^").removesuffix("$")})/uploads/'
UPLOADED_IMAGE_PATH_RE = re.compile(rf'^{_UPLOAD_PREFIX}({_MEDIA_NAME})$')
UPLOADED_MEDIA_PATH_RE = UPLOADED_IMAGE_PATH_RE
UPLOADED_SERVABLE_PATH_RE = re.compile(rf'^{_UPLOAD_PREFIX}({_MEDIA_NAME}|[A-Za-z0-9_-]{{24}}\.poster\.jpg)$')
UPLOADED_AGENT_READABLE_NAME_RE = re.compile(rf'^(?:{_MEDIA_NAME}|[A-Za-z0-9_-]{{24}}\.(?:poster|frames)\.jpg)$')

DRAFT_KEEP_SECONDS = 24 * 60 * 60
MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_MESSAGE_IMAGES = 8
IMAGE_FORMATS = {'image/jpeg': ('jpg', lambda data: data.startswith(b'\xff\xd8\xff')), 'image/png': ('png', lambda data: data.startswith(b'\x89PNG\r\n\x1a\n')), 'image/webp': ('webp', lambda data: data.startswith(b'RIFF') and data[8:12] == b'WEBP'), 'image/gif': ('gif', lambda data: data.startswith((b'GIF87a', b'GIF89a'))), 'image/heic': ('heic', lambda data: data[4:8] == b'ftyp' and data[8:12] in (b'heic', b'heix', b'hevc', b'hevx', b'mif1', b'msf1')), 'image/heif': ('heic', lambda data: data[4:8] == b'ftyp' and data[8:12] in (b'heic', b'heix', b'hevc', b'hevx', b'mif1', b'msf1'))}

MAX_VIDEO_BYTES = 64 * 1024 * 1024
VIDEO_EXTENSIONS = ('mp4', 'mov', 'webm', 'm4v')
_IMAGE_BRANDS = {b'heic', b'heix', b'hevc', b'hevx', b'mif1', b'msf1', b'avif', b'avis'}


def _valid_bmff(data):
    return (len(data) >= 12 and data[4:8] == b'ftyp'
            and int.from_bytes(data[:4], 'big') >= 8 and bytes(data[8:12]) not in _IMAGE_BRANDS)


def _valid_mov(data):
    return (len(data) >= 8 and int.from_bytes(data[:4], 'big') >= 8
            and data[4:8] in (b'ftyp', b'moov', b'mdat', b'wide', b'free', b'skip', b'pnot')
            and (data[4:8] != b'ftyp' or _valid_bmff(data)))


VIDEO_FORMATS = {'video/mp4': ('mp4', _valid_bmff), 'video/quicktime': ('mov', _valid_mov),
                 'video/webm': ('webm', lambda data: data.startswith(b'\x1a\x45\xdf\xa3')),
                 'video/x-m4v': ('m4v', _valid_bmff), 'video/m4v': ('m4v', _valid_bmff)}
MEDIA_FORMATS = {**IMAGE_FORMATS, **VIDEO_FORMATS}


def is_video_id(media_id):
    return isinstance(media_id, str) and media_id.rsplit('.', 1)[-1] in VIDEO_EXTENSIONS


def media_content_type(media_id):
    return {'jpg': 'image/jpeg', 'png': 'image/png', 'webp': 'image/webp', 'gif': 'image/gif',
            'mp4': 'video/mp4', 'mov': 'video/quicktime', 'webm': 'video/webm',
            'm4v': 'video/x-m4v'}[media_id.rsplit('.', 1)[-1]]


def uploaded_servable_path(session_id, filename):
    if not UPLOADED_SERVABLE_PATH_RE.fullmatch(f'/api/sessions/{session_id}/uploads/{filename}'):
        raise ValueError('media id')
    path = paths.UPLOADS_DIR / session_id / filename
    if not path.is_file():
        raise ValueError('media missing')
    return path


def readable_upload_paths(media_paths):
    result = []
    for raw in media_paths or []:
        path = Path(raw)
        result.append(path)
        if is_video_id(path.name):
            result.extend(p for p in companion_paths(path) if p.suffix == '.jpg')
    return list(dict.fromkeys(result))


def attachment_descriptor(session_id, media_id, index, *, base_dir=None):
    url = f'/api/sessions/{session_id}/uploads/{media_id}'
    if not is_video_id(media_id):
        return {'url': url, 'alt': f'图片 {index}'}
    result = {'url': url, 'alt': f'视频 {index}', 'kind': 'video'}
    path = (Path(base_dir) if base_dir is not None else paths.UPLOADS_DIR) / session_id / media_id
    if path.with_suffix('.poster.jpg').is_file():
        result['poster_url'] = f'/api/sessions/{session_id}/uploads/{path.stem}.poster.jpg'
    meta = read_video_meta(path)
    for key in ('duration', 'width', 'height'):
        if key in meta:
            result[key] = meta[key]
    try:
        result['size'] = path.stat().st_size
    except OSError:
        if 'size' in meta:
            result['size'] = meta['size']
    return result


def _agent_upload_path(session_id, filename):
    if not UUID_TEXT.fullmatch(session_id) or not UPLOADED_AGENT_READABLE_NAME_RE.fullmatch(filename):
        raise ValueError('media id')
    path = paths.UPLOADS_DIR / session_id / filename
    if not path.is_file():
        raise ValueError('media missing')
    return path


def _copy_upload(source, target):
    with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as tmp:
        temp_path = Path(tmp.name)
        try:
            with source.open('rb') as src:
                shutil.copyfileobj(src, tmp, length=64 * 1024)
            tmp.close()
            os.replace(temp_path, target)
        finally:
            temp_path.unlink(missing_ok=True)


def uploaded_image_path(session_id, image_id):
    if not UPLOADED_IMAGE_PATH_RE.fullmatch(f'/api/sessions/{session_id}/uploads/{image_id}'):
        raise ValueError('image id')
    path = paths.UPLOADS_DIR / session_id / image_id
    if not path.is_file():
        raise ValueError('image missing')
    return path


def followup_image_paths(session_id, image_ids, *, request_session_id=None):
    """Make visible-session uploads available to the native session executing the turn."""
    source_id = request_session_id or session_id
    sources = [uploaded_image_path(source_id, image_id) for image_id in image_ids]
    if source_id == session_id or not sources:
        return sources
    directory = paths.UPLOADS_DIR / session_id
    targets = []
    try:
        directory.mkdir(mode=448, parents=True, exist_ok=True)
        for source in sources:
            target = directory / source.name
            for item in [source, *companion_paths(source)]:
                destination = directory / item.name
                if not destination.is_file():
                    _copy_upload(item, destination)
            targets.append(target)
    except OSError as exc:
        raise ValueError('无法准备会话图片，请重新上传后再试') from exc
    return targets


def claude_can_read_upload(session_id, tool_input):
    """Permit only a regular board-uploaded image in this Claude session's folder."""
    raw_path = tool_input.get('file_path') if isinstance(tool_input, dict) else None
    if not isinstance(raw_path, str) or '\x00' in raw_path:
        return False
    path = Path(raw_path)
    try:
        expected = _agent_upload_path(session_id, path.name)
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
            expected = _agent_upload_path(owner_id, path.name)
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
        companions = companion_paths(path)
        os.replace(path, target)
        for item in companions:
            os.replace(item, directory / item.name)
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
