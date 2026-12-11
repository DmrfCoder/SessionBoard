"""Zero-dependency RFC 8032 Ed25519 signing and verification (Python stdlib only).

Used to authenticate Tower OTA runtime update manifests without requiring external
compiled crypto libraries or macOS LibreSSL Ed25519 support.
"""
from __future__ import annotations

import base64
import hashlib
import json
import secrets

_P = 2**255 - 19
_L = 2**252 + 27742317777372353535851937790883648493
_D = (-121665 * pow(121666, _P - 2, _P)) % _P
_I = pow(2, (_P - 1) // 4, _P)
_BY = (4 * pow(5, _P - 2, _P)) % _P


def _xrecover(y: int) -> int:
    xx = (y * y - 1) * pow(_D * y * y + 1, _P - 2, _P) % _P
    x = pow(xx, (_P + 3) // 8, _P)
    if (x * x - xx) % _P != 0:
        x = (x * _I) % _P
    if x % 2 != 0:
        x = _P - x
    return x


_BX = _xrecover(_BY)
_B = (_BX % _P, _BY % _P, 1, (_BX * _BY) % _P)
_ZERO = (0, 1, 1, 0)


def _point_add(p1: tuple[int, int, int, int], p2: tuple[int, int, int, int]) -> tuple[int, int, int, int]:
    x1, y1, z1, t1 = p1
    x2, y2, z2, t2 = p2
    a = ((y1 - x1) * (y2 - x2)) % _P
    b = ((y1 + x1) * (y2 + x2)) % _P
    c = (2 * _D * t1 * t2) % _P
    d = (2 * z1 * z2) % _P
    e = (b - a) % _P
    f = (d - c) % _P
    g = (d + c) % _P
    h = (b + a) % _P
    return ((e * f) % _P, (g * h) % _P, (f * g) % _P, (e * h) % _P)


def _point_mul(s: int, pt: tuple[int, int, int, int]) -> tuple[int, int, int, int]:
    q = _ZERO
    addend = pt
    while s > 0:
        if s & 1:
            q = _point_add(q, addend)
        addend = _point_add(addend, addend)
        s >>= 1
    return q


def _encode_point(pt: tuple[int, int, int, int]) -> bytes:
    x, y, z, _ = pt
    zi = pow(z, _P - 2, _P)
    x = (x * zi) % _P
    y = (y * zi) % _P
    out = bytearray(y.to_bytes(32, 'little'))
    out[31] |= (x & 1) << 7
    return bytes(out)


def _decode_point(raw: bytes) -> tuple[int, int, int, int] | None:
    if not isinstance(raw, (bytes, bytearray)) or len(raw) != 32:
        return None
    y = int.from_bytes(raw, 'little') & ((1 << 255) - 1)
    sign_bit = (raw[31] >> 7) & 1
    if y >= _P:
        return None
    u = (y * y - 1) % _P
    v = (_D * y * y + 1) % _P
    xx = (u * pow(v, _P - 2, _P)) % _P
    x = pow(xx, (_P + 3) // 8, _P)
    if (x * x - xx) % _P != 0:
        x = (x * _I) % _P
        if (x * x - xx) % _P != 0:
            return None
    if x == 0 and sign_bit:
        return None
    if (x & 1) != sign_bit:
        x = _P - x
    return (x, y, 1, (x * y) % _P)


def _clamp_scalar(digest_low: bytes) -> int:
    arr = bytearray(digest_low)
    arr[0] &= 248
    arr[31] &= 127
    arr[31] |= 64
    return int.from_bytes(arr, 'little')


def generate_keypair() -> tuple[bytes, bytes]:
    """Generate a random `(seed_32, public_key_32)` Ed25519 keypair."""
    seed = secrets.token_bytes(32)
    return seed, public_key_from_seed(seed)


def public_key_from_seed(seed: bytes) -> bytes:
    """Derive the 32-byte Ed25519 public key from a 32-byte private seed."""
    seed = bytes(seed)
    if len(seed) != 32:
        raise ValueError('Ed25519 seed must be exactly 32 bytes')
    h = hashlib.sha512(seed).digest()
    a = _clamp_scalar(h[:32])
    return _encode_point(_point_mul(a, _B))


def sign(seed: bytes, message: bytes) -> bytes:
    """Return the 64-byte RFC 8032 Ed25519 signature over `message`."""
    seed = bytes(seed)
    if len(seed) != 32:
        raise ValueError('Ed25519 seed must be exactly 32 bytes')
    msg = bytes(message)
    h = hashlib.sha512(seed).digest()
    a = _clamp_scalar(h[:32])
    prefix = h[32:]
    pub = _encode_point(_point_mul(a, _B))
    r = int.from_bytes(hashlib.sha512(prefix + msg).digest(), 'little') % _L
    r_enc = _encode_point(_point_mul(r, _B))
    k = int.from_bytes(hashlib.sha512(r_enc + pub + msg).digest(), 'little') % _L
    s = (r + k * a) % _L
    return r_enc + s.to_bytes(32, 'little')


def verify(public_key: bytes, message: bytes, signature: bytes) -> bool:
    """Verify a 64-byte RFC 8032 Ed25519 signature; returns False on any malformed input."""
    try:
        pub = bytes(public_key)
        sig = bytes(signature)
        msg = bytes(message)
    except (TypeError, ValueError):
        return False
    if len(pub) != 32 or len(sig) != 64:
        return False
    a_pt = _decode_point(pub)
    r_pt = _decode_point(sig[:32])
    if a_pt is None or r_pt is None:
        return False
    s = int.from_bytes(sig[32:], 'little')
    if s >= _L:
        return False
    k = int.from_bytes(hashlib.sha512(sig[:32] + pub + msg).digest(), 'little') % _L
    lhs = _point_mul(s, _B)
    rhs = _point_add(r_pt, _point_mul(k, a_pt))
    return _encode_point(lhs) == _encode_point(rhs)


def parse_public_key_hex(raw: str | None) -> bytes | None:
    """Parse a 64-char hex or base64 Ed25519 public key into 32 bytes, or None if empty/invalid."""
    text = str(raw or '').strip()
    if not text:
        return None
    if len(text) == 64:
        try:
            key = bytes.fromhex(text)
            return key if len(key) == 32 and _decode_point(key) is not None else None
        except ValueError:
            return None
    try:
        key = base64.b64decode(text, validate=True)
        return key if len(key) == 32 and _decode_point(key) is not None else None
    except ValueError:
        return None


def canonical_manifest_bytes(manifest: dict) -> bytes:
    """Serialize release metadata (excluding `signature`) deterministically for Ed25519 signing."""
    if not isinstance(manifest, dict):
        raise ValueError('Manifest must be a dict')
    payload = {k: v for k, v in manifest.items() if k != 'signature'}
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')


def sign_manifest(seed: bytes, manifest: dict) -> str:
    """Return base64-encoded Ed25519 signature over canonical manifest JSON."""
    raw = sign(seed, canonical_manifest_bytes(manifest))
    return base64.b64encode(raw).decode('ascii')


def verify_manifest(public_key: bytes, manifest: dict) -> bool:
    """Verify `manifest['signature']` (base64 Ed25519) against `public_key`."""
    if not isinstance(manifest, dict):
        return False
    sig_b64 = manifest.get('signature')
    if not isinstance(sig_b64, str) or not sig_b64.strip():
        return False
    try:
        sig = base64.b64decode(sig_b64.strip(), validate=True)
    except ValueError:
        return False
    return verify(public_key, canonical_manifest_bytes(manifest), sig)
