"""On-demand preview transcoding for large images served over the remote relay tunnel.

Remote sessions often display full-resolution Retina / mobile device PNG screenshots (1-3.5 MiB each).
Sending raw multi-megabyte PNGs over a ~200 KiB/s encrypted tunnel causes head-of-line congestion.
For remote principals viewing non-download raster images above ``MIN_OPTIMIZE_BYTES``, this module
produces a cached max-1600px JPEG preview via macOS ``sips`` when the preview is substantially smaller
than the original. Local browsers, explicit downloads, small images, animated GIFs and SVGs are untouched.
"""

from collections import OrderedDict
import hashlib
import os
from pathlib import Path
import struct
import subprocess
import tempfile
import threading

MIN_OPTIMIZE_BYTES = 256 * 1024
DEFAULT_MAX_DIM = 1600
DEFAULT_QUALITY = 80
MAX_RATIO = 0.75
_CACHE_MAX_ENTRIES = 64
_CACHE_MAX_BYTES = 16 * 1024 * 1024
_OPTIMIZABLE_TYPES = frozenset({'image/png', 'image/jpeg', 'image/webp'})
_EXT_BY_TYPE = {'image/png': '.png', 'image/jpeg': '.jpg', 'image/webp': '.webp'}
_SIPS_PATH = '/usr/bin/sips'

_cache_lock = threading.Lock()
_cache = OrderedDict()  # key -> (bytes | None, content_type | None)
_cache_bytes = 0
_in_flight = {}  # key -> threading.Event


def _image_dimensions(data, content_type):
    """Best-effort (width, height) parser for PNG and JPEG headers without spawning a subprocess."""
    if content_type == 'image/png' and len(data) >= 24 and data[:8] == b'\x89PNG\r\n\x1a\n' and data[12:16] == b'IHDR':
        return struct.unpack('>II', data[16:24])
    if content_type == 'image/jpeg' and len(data) >= 4 and data[:2] == b'\xff\xd8':
        pos = 2
        n = len(data)
        while pos + 4 <= n:
            if data[pos] != 0xFF:
                break
            while pos < n and data[pos] == 0xFF:
                pos += 1
            if pos >= n:
                break
            marker = data[pos]
            pos += 1
            if marker in (0xD8, 0xD9, 0x01) or (0xD0 <= marker <= 0xD7):
                continue
            if pos + 2 > n:
                break
            seg_len = struct.unpack('>H', data[pos:pos + 2])[0]
            if seg_len < 2 or pos + seg_len > n:
                break
            if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                if pos + 7 <= n:
                    height, width = struct.unpack('>HH', data[pos + 3:pos + 7])
                    return width, height
                break
            pos += seg_len
    return None


def _transcode_with_sips(data, content_type, *, max_dim, quality):
    if not os.path.isfile(_SIPS_PATH):
        return None
    ext = _EXT_BY_TYPE.get(content_type)
    if not ext:
        return None
    dims = _image_dimensions(data, content_type)
    should_resize = dims is not None and max(dims) > max_dim
    try:
        with tempfile.TemporaryDirectory(prefix='tower-img-preview-') as tmp:
            src = Path(tmp) / ('src' + ext)
            dst = Path(tmp) / 'preview.jpg'
            src.write_bytes(data)
            cmd = [_SIPS_PATH]
            if should_resize:
                cmd.extend(['-Z', str(int(max_dim))])
            cmd.extend(['-s', 'format', 'jpeg', '-s', 'formatOptions', str(int(quality)), str(src), '--out', str(dst)])
            subprocess.run(cmd, check=True, capture_output=True, timeout=15)
            out = dst.read_bytes()
    except (OSError, subprocess.SubprocessError):
        return None
    if not out or not out.startswith(b'\xff\xd8\xff'):
        return None
    if len(out) >= int(len(data) * MAX_RATIO):
        return None
    return out, 'image/jpeg'


def _cache_put(key, value):
    global _cache_bytes
    size = len(value[0]) if value[0] is not None else 0
    if size > _CACHE_MAX_BYTES:
        return
    prev = _cache.pop(key, None)
    if prev is not None and prev[0] is not None:
        _cache_bytes -= len(prev[0])
    _cache[key] = value
    _cache_bytes += size
    while len(_cache) > _CACHE_MAX_ENTRIES or _cache_bytes > _CACHE_MAX_BYTES:
        _, evicted = _cache.popitem(last=False)
        if evicted[0] is not None:
            _cache_bytes -= len(evicted[0])


def clear_cache():
    global _cache_bytes
    with _cache_lock:
        _cache.clear()
        _cache_bytes = 0


def maybe_optimize_remote_image(
    data,
    content_type,
    *,
    remote=False,
    max_dim=DEFAULT_MAX_DIM,
    quality=DEFAULT_QUALITY,
    min_bytes=MIN_OPTIMIZE_BYTES,
):
    """Return a smaller JPEG preview for large remote raster images, or the original bytes unchanged."""
    if not remote or not isinstance(data, (bytes, bytearray)) or len(data) < min_bytes:
        return data, content_type
    base_type = (content_type or '').split(';', 1)[0].strip().lower()
    if base_type not in _OPTIMIZABLE_TYPES:
        return data, content_type
    raw = bytes(data)
    key = (hashlib.sha256(raw).digest(), len(raw), base_type, int(max_dim), int(quality))
    while True:
        with _cache_lock:
            cached = _cache.get(key)
            if cached is not None:
                _cache.move_to_end(key)
                return (cached[0], cached[1]) if cached[0] is not None else (data, content_type)
            waiter = _in_flight.get(key)
            if waiter is None:
                waiter = _in_flight[key] = threading.Event()
                leader = True
            else:
                leader = False
        if not leader:
            waiter.wait(timeout=16.0)
            continue
        try:
            converted = _transcode_with_sips(raw, base_type, max_dim=max_dim, quality=quality)
            entry = converted if converted is not None else (None, None)
            with _cache_lock:
                _cache_put(key, entry)
        finally:
            with _cache_lock:
                _in_flight.pop(key, None)
                waiter.set()
        return (entry[0], entry[1]) if entry[0] is not None else (data, content_type)
