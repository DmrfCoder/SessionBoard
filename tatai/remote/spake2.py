"""SPAKE2 over P-256 (RFC 9382) for 6-digit PIN device unlock and key registration.

Ensures neither an eavesdropper nor an active MITM relay can test PIN candidates offline:
every wrong PIN attempt requires an active online exchange against the Mac connector's
rate-limited lockout gate. Upon successful mutual confirmation, exchanges and authenticates
the Mac's long-term ``agent_public`` and the browser's newly generated P-256 ``device_public``.
"""

import re

from . import crypto
from .constants import (
    ErrorCode,
    FINISHED_SIZE,
    InnerType,
    IV_SIZE,
    KEY_SIZE,
    PIN_DIGITS,
    PROTOCOL_VERSION,
    PUBLIC_KEY_SIZE,
    SIGNATURE_SIZE,
)
from .envelope import normalize_slug
from .errors import RelayProtocolError
from .ids import agent_id_for, device_id_for
from .sig import P256_ORDER
from .wire import Reader, decode_name, encode_name, u8, u16

P256_P = 0xFFFFFFFF00000001000000000000000000000000FFFFFFFFFFFFFFFFFFFFFFFF
P256_B = 0x5AC635D8AA3A93E7B3EBBD55769886BC651D06B0CC53B0F63BCE3C3E27D2604B
P256_GX = 0x6B17D1F2E12C4247F8BCE6E563A440F277037D812DEB33A0F4A13945D898C296
P256_GY = 0x4FE342E2FE1A7F9B8EE7EB4A7C0F9E162BCE33576B315ECECBB6406837BF51F5

# RFC 9382 section 4 P-256 M and N generator points (uncompressed SEC1).
M_UNCOMPRESSED = bytes.fromhex(
    '04886e2f97ace46e55ba9dd7242579f2993b64e16ef3dcab95afd497333d8fa12f'
    '5ff355163e43ce224e0b0e65ff02ac8e5c7be09419c785e0ca547d55a12e2d20'
)
N_UNCOMPRESSED = bytes.fromhex(
    '04d8bbd6c639c62937b04d997f38c3770719c629d7014d49a24b4f98baa1292b49'
    '07d60aa6bfade45008a636337f5168c64d9bd36034808cd564490b1e656edbe7'
)

PIN_SALT = b'tatai-relay-v1 pin-salt'
PIN_W_INFO = b'spake2-w'
PIN_TRANSCRIPT_LABEL = b'tatai-relay-v1 pin-spake2\x00'
PIN_KEYS_INFO = b'tatai-relay-v1 pin-keys'
PIN_AGENT_CONFIRM = b'agent-confirm\x00'
PIN_DEVICE_CONFIRM = b'device-confirm\x00'
PIN_AGENT_SIG = b'tatai-relay-v1 pin-agent-sig\x00'
PIN_DEVICE_SIG = b'tatai-relay-v1 pin-device-sig\x00'

_PIN_RE = re.compile(r'^[0-9]{%d}$' % PIN_DIGITS)


def validate_pin(pin):
    """Validate a 6-digit numeric access PIN."""
    if not isinstance(pin, str):
        raise ValueError('访问密码必须是 6 位数字字符串')
    cleaned = pin.strip()
    if not _PIN_RE.fullmatch(cleaned):
        raise ValueError(f'访问密码必须是 {PIN_DIGITS} 位纯数字（0–9）')
    return cleaned


def _decode_point(raw):
    raw = bytes(raw)
    if len(raw) != PUBLIC_KEY_SIZE or raw[0] != 0x04:
        raise RelayProtocolError(ErrorCode.BAD_KEY, 'invalid uncompressed P-256 point')
    x = int.from_bytes(raw[1:33], 'big')
    y = int.from_bytes(raw[33:65], 'big')
    if x >= P256_P or y >= P256_P:
        raise RelayProtocolError(ErrorCode.BAD_KEY, 'point coordinate out of range')
    if (y * y) % P256_P != (x * x * x - 3 * x + P256_B) % P256_P:
        raise RelayProtocolError(ErrorCode.BAD_KEY, 'point not on P-256 curve')
    return (x, y, 1)


def _point_neg(pt):
    if pt is None:
        return None
    x, y, z = pt
    return (x, (-y) % P256_P, z)


def _point_double(pt):
    if pt is None or pt[1] == 0:
        return None
    x1, y1, z1 = pt
    z2 = (z1 * z1) % P256_P
    m = (3 * (x1 - z2) * (x1 + z2)) % P256_P
    y2 = (y1 * y1) % P256_P
    s = (4 * x1 * y2) % P256_P
    x3 = (m * m - 2 * s) % P256_P
    y4 = (y2 * y2) % P256_P
    y3 = (m * (s - x3) - 8 * y4) % P256_P
    z3 = (2 * y1 * z1) % P256_P
    return (x3, y3, z3)


def _point_add(p1, p2):
    if p1 is None:
        return p2
    if p2 is None:
        return p1
    x1, y1, z1 = p1
    x2, y2, z2 = p2
    z1z1 = (z1 * z1) % P256_P
    z2z2 = (z2 * z2) % P256_P
    u1 = (x1 * z2z2) % P256_P
    u2 = (x2 * z1z1) % P256_P
    s1 = (y1 * z2 * z2z2) % P256_P
    s2 = (y2 * z1 * z1Z1) % P256_P if False else (y2 * z1 * z1z1) % P256_P
    if u1 == u2:
        return _point_double(p1) if s1 == s2 else None
    h = (u2 - u1) % P256_P
    r = (s2 - s1) % P256_P
    hh = (h * h) % P256_P
    hhh = (h * hh) % P256_P
    v = (u1 * hh) % P256_P
    x3 = (r * r - hhh - 2 * v) % P256_P
    y3 = (r * (v - x3) - s1 * hhh) % P256_P
    z3 = (h * z1 * z2) % P256_P
    return (x3, y3, z3)


def _scalar_mul(k, pt):
    if k % P256_ORDER == 0 or pt is None:
        return None
    acc = None
    addend = pt
    n = k
    while n > 0:
        if n & 1:
            acc = _point_add(acc, addend)
        addend = _point_double(addend)
        n >>= 1
    return acc


def _encode_point(pt):
    if pt is None or pt[2] == 0:
        raise RelayProtocolError(ErrorCode.BAD_KEY, 'point at infinity')
    x, y, z = pt
    inv_z = pow(z, P256_P - 2, P256_P)
    inv_z2 = (inv_z * inv_z) % P256_P
    inv_z3 = (inv_z2 * inv_z) % P256_P
    ax = (x * inv_z2) % P256_P
    ay = (y * inv_z3) % P256_P
    return b'\x04' + ax.to_bytes(32, 'big') + ay.to_bytes(32, 'big')


_G_PT = (P256_GX, P256_GY, 1)
_M_PT = _decode_point(M_UNCOMPRESSED)
_N_PT = _decode_point(N_UNCOMPRESSED)


def derive_pin_scalar(slug, pin):
    slug_norm = normalize_slug(slug).encode('ascii')
    pin_norm = validate_pin(pin).encode('ascii')
    okm = crypto.hkdf_sha256(slug_norm + b'\x00' + pin_norm, PIN_SALT, PIN_W_INFO, 48)
    return (int.from_bytes(okm, 'big') % (P256_ORDER - 1)) + 1


def _random_scalar(randomness):
    raw = randomness.random_bytes(48)
    return (int.from_bytes(raw, 'big') % (P256_ORDER - 1)) + 1


def _derive_schedule(slug, x_bytes, y_bytes, k_bytes, w_scalar):
    slug_raw = slug.encode('ascii')
    th = crypto.sha256(
        PIN_TRANSCRIPT_LABEL
        + u8(len(slug_raw))
        + slug_raw
        + x_bytes
        + y_bytes
        + k_bytes
        + w_scalar.to_bytes(32, 'big')
    )
    okm = crypto.hkdf_sha256(k_bytes, th, PIN_KEYS_INFO, 184)
    return {
        'th': th,
        'confirm_a': okm[0:32],
        'confirm_d': okm[32:64],
        's2c_key': okm[64:96],
        's2c_iv': okm[96:108],
        'c2s_key': okm[108:140],
        'c2s_iv': okm[140:152],
        'done_key': okm[152:184],
        'done_iv': b'\x00' * IV_SIZE,
    }


class UnlockedDevice:
    __slots__ = ('device_id', 'public_raw', 'name')

    def __init__(self, device_id, public_raw, name):
        self.device_id = device_id
        self.public_raw = public_raw
        self.name = name


class PinUnlockResult:
    __slots__ = ('status', 'agent_id', 'agent_public', 'agent_name')

    def __init__(self, status, agent_id, agent_public, agent_name):
        self.status = status
        self.agent_id = agent_id
        self.agent_public = agent_public
        self.agent_name = agent_name


class AgentPinUnlock:
    """Agent-side SPAKE2 responder verifying the 6-digit PIN and authenticating the device's P-256 key."""

    def __init__(self, identity, slug, pin, agent_name, randomness):
        self.identity = identity
        self.slug = normalize_slug(slug)
        self.w = derive_pin_scalar(self.slug, pin)
        self.agent_name = agent_name
        self._randomness = randomness
        self._keys = None
        self.authenticated = False

    def receive_hello(self, payload):
        reader = Reader(payload)
        version = reader.u8()
        if version != PROTOCOL_VERSION:
            raise RelayProtocolError(ErrorCode.UNSUPPORTED_VERSION, 'unsupported version')
        if reader.u8() != InnerType.PIN_HELLO:
            raise RelayProtocolError(ErrorCode.UNEXPECTED_MESSAGE, 'expected PIN_HELLO')
        slen = reader.u8()
        try:
            peer_slug = normalize_slug(reader.take(slen).decode('ascii'))
        except (UnicodeDecodeError, ValueError):
            raise RelayProtocolError(ErrorCode.PROTOCOL_ERROR, 'invalid slug') from None
        x_bytes = reader.take(PUBLIC_KEY_SIZE)
        reader.end()
        if peer_slug != self.slug:
            raise RelayProtocolError(ErrorCode.SLUG_NOT_FOUND, 'slug mismatch')

        x_pt = _decode_point(x_bytes)
        y_scalar = _random_scalar(self._randomness)
        y_pt = _point_add(_scalar_mul(y_scalar, _G_PT), _scalar_mul(self.w, _N_PT))
        y_bytes = _encode_point(y_pt)

        base_pt = _point_add(x_pt, _point_neg(_scalar_mul(self.w, _M_PT)))
        if base_pt is None:
            raise RelayProtocolError(ErrorCode.BAD_KEY, 'invalid SPAKE2 share')
        k_bytes = _encode_point(_scalar_mul(y_scalar, base_pt))

        keys = _derive_schedule(self.slug, x_bytes, y_bytes, k_bytes, self.w)
        self._keys = keys

        mac_a = crypto.hmac_sha256(keys['confirm_a'], PIN_AGENT_CONFIRM + keys['th'])
        name_raw = encode_name(self.agent_name)
        sig_a = self.identity.sign(PIN_AGENT_SIG + keys['th'])
        pt_agent = self.identity.public_raw + sig_a + u8(len(name_raw)) + name_raw
        header = bytes([PROTOCOL_VERSION, InnerType.PIN_REPLY]) + y_bytes + mac_a
        ct_agent = crypto.aes_gcm_seal(keys['s2c_key'], keys['s2c_iv'], pt_agent, header)
        return header + ct_agent

    def receive_auth(self, payload):
        if self._keys is None:
            raise RelayProtocolError(ErrorCode.UNEXPECTED_MESSAGE, 'PIN_AUTH before PIN_HELLO')
        reader = Reader(payload)
        if reader.u8() != PROTOCOL_VERSION:
            raise RelayProtocolError(ErrorCode.UNSUPPORTED_VERSION, 'unsupported version')
        if reader.u8() != InnerType.PIN_AUTH:
            raise RelayProtocolError(ErrorCode.UNEXPECTED_MESSAGE, 'expected PIN_AUTH')
        mac_d = reader.take(FINISHED_SIZE)
        ct_device = reader.rest()

        keys = self._keys
        expected_mac = crypto.hmac_sha256(keys['confirm_d'], PIN_DEVICE_CONFIRM + keys['th'])
        if not crypto.ct_equal(mac_d, expected_mac):
            raise RelayProtocolError(ErrorCode.PIN_INVALID, 'incorrect PIN')

        aad = bytes(payload[:2 + FINISHED_SIZE])
        pt = crypto.aes_gcm_open(keys['c2s_key'], keys['c2s_iv'], ct_device, aad, ErrorCode.PIN_INVALID)
        inner = Reader(pt)
        device_pub = inner.take(PUBLIC_KEY_SIZE)
        device_sig = inner.take(SIGNATURE_SIZE)
        nlen = inner.u8()
        device_name = decode_name(inner.take(nlen))
        inner.end()

        if not crypto.ecdsa_verify(device_pub, device_sig, PIN_DEVICE_SIG + keys['th']):
            raise RelayProtocolError(ErrorCode.HANDSHAKE_FAILED, 'device signature invalid')

        self.authenticated = True
        return UnlockedDevice(device_id_for(device_pub), device_pub, device_name)

    def done(self, status):
        keys = self._keys
        header = bytes([PROTOCOL_VERSION, InnerType.PIN_DONE])
        ct = crypto.aes_gcm_seal(keys['done_key'], keys['done_iv'], u16(status), header)
        return header + ct


class DevicePinUnlock:
    """Device-side SPAKE2 initiator (used in Python E2E tests; browser counterpart is spake2.js)."""

    def __init__(self, slug, pin, identity, device_name, randomness):
        self.slug = normalize_slug(slug)
        self.w = derive_pin_scalar(self.slug, pin)
        self.identity = identity
        self.device_name = device_name
        encode_name(device_name)
        self._randomness = randomness
        self._x_scalar = None
        self._x_bytes = None
        self._keys = None
        self._agent_public = None
        self._agent_name = None

    def start(self):
        self._x_scalar = _random_scalar(self._randomness)
        x_pt = _point_add(_scalar_mul(self._x_scalar, _G_PT), _scalar_mul(self.w, _M_PT))
        self._x_bytes = _encode_point(x_pt)
        slug_raw = self.slug.encode('ascii')
        return bytes([PROTOCOL_VERSION, InnerType.PIN_HELLO]) + u8(len(slug_raw)) + slug_raw + self._x_bytes

    def receive_reply(self, payload):
        reader = Reader(payload)
        if reader.u8() != PROTOCOL_VERSION:
            raise RelayProtocolError(ErrorCode.UNSUPPORTED_VERSION, 'unsupported version')
        if reader.u8() != InnerType.PIN_REPLY:
            raise RelayProtocolError(ErrorCode.UNEXPECTED_MESSAGE, 'expected PIN_REPLY')
        y_bytes = reader.take(PUBLIC_KEY_SIZE)
        mac_a = reader.take(FINISHED_SIZE)
        ct_agent = reader.rest()

        y_pt = _decode_point(y_bytes)
        base_pt = _point_add(y_pt, _point_neg(_scalar_mul(self.w, _N_PT)))
        if base_pt is None:
            raise RelayProtocolError(ErrorCode.BAD_KEY, 'invalid SPAKE2 share')
        k_bytes = _encode_point(_scalar_mul(self._x_scalar, base_pt))

        keys = _derive_schedule(self.slug, self._x_bytes, y_bytes, k_bytes, self.w)
        self._keys = keys
        expected_mac = crypto.hmac_sha256(keys['confirm_a'], PIN_AGENT_CONFIRM + keys['th'])
        if not crypto.ct_equal(mac_a, expected_mac):
            raise RelayProtocolError(ErrorCode.PIN_INVALID, 'incorrect PIN')

        aad = bytes(payload[:2 + PUBLIC_KEY_SIZE + FINISHED_SIZE])
        pt = crypto.aes_gcm_open(keys['s2c_key'], keys['s2c_iv'], ct_agent, aad, ErrorCode.PIN_INVALID)
        inner = Reader(pt)
        agent_pub = inner.take(PUBLIC_KEY_SIZE)
        agent_sig = inner.take(SIGNATURE_SIZE)
        nlen = inner.u8()
        agent_name = decode_name(inner.take(nlen))
        inner.end()

        if not crypto.ecdsa_verify(agent_pub, agent_sig, PIN_AGENT_SIG + keys['th']):
            raise RelayProtocolError(ErrorCode.HANDSHAKE_FAILED, 'agent signature invalid')

        self._agent_public = agent_pub
        self._agent_name = agent_name

        mac_d = crypto.hmac_sha256(keys['confirm_d'], PIN_DEVICE_CONFIRM + keys['th'])
        name_raw = encode_name(self.device_name)
        sig_d = self.identity.sign(PIN_DEVICE_SIG + keys['th'])
        pt_dev = self.identity.public_raw + sig_d + u8(len(name_raw)) + name_raw
        header = bytes([PROTOCOL_VERSION, InnerType.PIN_AUTH]) + mac_d
        ct_dev = crypto.aes_gcm_seal(keys['c2s_key'], keys['c2s_iv'], pt_dev, header)
        return header + ct_dev

    def receive_done(self, payload):
        reader = Reader(payload)
        if reader.u8() != PROTOCOL_VERSION:
            raise RelayProtocolError(ErrorCode.UNSUPPORTED_VERSION, 'unsupported version')
        if reader.u8() != InnerType.PIN_DONE:
            raise RelayProtocolError(ErrorCode.UNEXPECTED_MESSAGE, 'expected PIN_DONE')
        ct = reader.rest()
        pt = crypto.aes_gcm_open(
            self._keys['done_key'],
            self._keys['done_iv'],
            ct,
            bytes(payload[:2]),
            ErrorCode.DECRYPT_FAILED,
        )
        inner = Reader(pt)
        status = inner.u16()
        inner.end()
        return PinUnlockResult(status, agent_id_for(self._agent_public), self._agent_public, self._agent_name)
