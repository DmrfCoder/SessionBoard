"""Best-effort video inspection and small, local visual companions."""
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import tempfile


def _find_tool(name):
    found = shutil.which(name)
    if found:
        return found
    for root in ('/opt/homebrew/bin', '/usr/local/bin'):
        candidate = Path(root) / name
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def companion_paths(media_path: Path) -> list[Path]:
    media_path = Path(media_path)
    return [p for suffix in ('.poster.jpg', '.frames.jpg', '.meta.json')
            if (p := media_path.with_suffix(suffix)).is_file()]


def read_video_meta(video_path: Path) -> dict:
    try:
        meta_path = Path(video_path).with_suffix('.meta.json')
        if meta_path.stat().st_size > 64 * 1024:
            return {}
        data = json.loads(meta_path.read_text(encoding='utf-8'))
        if not isinstance(data, dict):
            return {}
        out = {}
        for key in ('duration', 'width', 'height', 'size'):
            value = data.get(key)
            if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value >= 0:
                out[key] = value if key == 'duration' else int(value)
        if isinstance(data.get('has_audio'), bool):
            out['has_audio'] = data['has_audio']
        if isinstance(data.get('codec'), str):
            out['codec'] = data['codec'][:100]
        if isinstance(data.get('frame_timestamps'), list):
            out['frame_timestamps'] = [v for v in data['frame_timestamps'][:6]
                                       if isinstance(v, (int, float)) and not isinstance(v, bool)
                                       and math.isfinite(v) and v >= 0]
        for key in ('poster', 'keyframes'):
            if isinstance(data.get(key), str):
                out[key] = data[key]
        return out
    except (OSError, ValueError, TypeError, OverflowError):
        return {}


def _extract(tool, target, args, timeout):
    """Publish only complete frames, never leave partial output at the public path."""
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(dir=target.parent, suffix='.jpg', delete=False) as tmp:
            temp_path = Path(tmp.name)
        subprocess.run([tool, '-hide_banner', '-loglevel', 'error', '-nostdin', '-y', *args,
                        str(temp_path)], check=True, capture_output=True, timeout=timeout)
        with temp_path.open('rb') as result:
            if not result.read(3).startswith(b'\xff\xd8\xff'):
                return False
        os.chmod(temp_path, 0o600)
        os.replace(temp_path, target)
        return True
    except (OSError, subprocess.SubprocessError, ValueError):
        return False
    finally:
        if temp_path is not None:
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass


def process_uploaded_video(video_path: Path) -> dict:
    video_path = Path(video_path)
    meta = read_video_meta(video_path)
    try:
        meta['size'] = video_path.stat().st_size
    except OSError:
        return meta
    probe = _find_tool('ffprobe')
    if probe:
        try:
            result = subprocess.run([probe, '-v', 'error', '-show_format', '-show_streams',
                                     '-of', 'json', str(video_path)], check=True,
                                    capture_output=True, timeout=5)
            info = json.loads(result.stdout)
            streams = info.get('streams', [])
            video = next((s for s in streams if s.get('codec_type') == 'video'), {})
            duration = float(info.get('format', {}).get('duration') or video.get('duration') or 0)
            if math.isfinite(duration) and duration > 0:
                meta['duration'] = duration
            for key in ('width', 'height'):
                value = int(video.get(key) or 0)
                if value > 0:
                    meta[key] = value
            meta['has_audio'] = any(s.get('codec_type') == 'audio' for s in streams)
            if isinstance(video.get('codec_name'), str):
                meta['codec'] = video['codec_name'][:100]
        except (OSError, subprocess.SubprocessError, ValueError, TypeError, AttributeError, OverflowError):
            pass
    ffmpeg = _find_tool('ffmpeg')
    duration = meta.get('duration', 0)
    if ffmpeg:
        seek = min(1.0, duration * 0.15) if duration else 0
        poster = video_path.with_suffix('.poster.jpg')
        _extract(ffmpeg, poster,
                 ['-ss', str(seek), '-i', str(video_path), '-an', '-frames:v', '1',
                  '-vf', "scale=w='min(720,iw)':h='min(720,ih)':force_original_aspect_ratio=decrease",
                  '-q:v', '4'], 6)
        count = 6 if duration else 1
        timestamps = [round(duration * (i + 0.5) / count, 6) for i in range(count)] if duration else [0]
        keyframes = video_path.with_suffix('.frames.jpg')
        sampling = f'fps={count / duration}:start_time=0:round=near,' if duration else ''
        columns, rows = (3, 2) if count == 6 else (1, 1)
        filters = (sampling + 'scale=640:360:force_original_aspect_ratio=decrease,'
                   f'pad=640:360:(ow-iw)/2:(oh-ih)/2,tile={columns}x{rows}:nb_frames={count}')
        if _extract(ffmpeg, keyframes,
                    ['-ss', str(timestamps[0]), '-i', str(video_path), '-an',
                     '-vf', filters, '-frames:v', '1', '-q:v', '4'], 10):
            meta['frame_timestamps'] = timestamps
    for key, suffix in (('poster', '.poster.jpg'), ('keyframes', '.frames.jpg')):
        companion = video_path.with_suffix(suffix)
        if companion.is_file():
            meta[key] = companion.name
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=video_path.parent, delete=False) as tmp:
            temp_path = Path(tmp.name)
            json.dump(meta, tmp, ensure_ascii=False, allow_nan=False)
        os.chmod(temp_path, 0o600)
        os.replace(temp_path, video_path.with_suffix('.meta.json'))
    except (OSError, ValueError, TypeError):
        pass
    finally:
        if temp_path is not None:
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass
    return meta
