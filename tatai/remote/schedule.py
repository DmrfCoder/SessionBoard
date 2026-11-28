"""Identifiers, transcript hashing, the key schedule and version negotiation."""

import hashlib
import struct

from . import crypto
from .constants import (ErrorCode, HKDF_SALT, IV_SIZE, KEY_SIZE, LABEL_PREFIX, MAX_VERSIONS, PAIRING_ID_LABEL,
                        PAIRING_ID_SIZE, SHARE_ID_LABEL, SHARE_ID_SIZE, FINISHED_SIZE, VERIFICATION_CODE_DIGITS,
                        VERIFICATION_CODE_SIZE)
from .errors import RelayProtocolError
# The identifiers live in ids.py (standard library only, vendored by the relay); re-exported for existing callers.
from .ids import agent_id_for, device_id_for  # noqa: F401


def pairing_id_for(secret):
    """A one-way lookup handle for the pairing secret; safe for the relay to see."""
    return crypto.hkdf_sha256(secret, HKDF_SALT, PAIRING_ID_LABEL, PAIRING_ID_SIZE)


def share_id_for(secret):
    """A one-way lookup handle for a single-session share secret."""
    return crypto.hkdf_sha256(secret, HKDF_SALT, SHARE_ID_LABEL, SHARE_ID_SIZE)


class Transcript:
    """Ordered list of byte strings; digest = SHA-256 over u32 length || bytes of each entry."""

    __slots__ = ('_entries',)

    def __init__(self, context):
        self._entries = [bytes(context)]

    def add(self, *entries):
        self._entries.extend(bytes(entry) for entry in entries)

    def digest(self):
        h = hashlib.sha256()
        for entry in self._entries:
            h.update(struct.pack('>I', len(entry)))
            h.update(entry)
        return h.digest()


def kdf(ikm, label, transcript_hash, length):
    """HKDF-SHA256(IKM, salt = "tatai-relay-v1", info = prefix || label || 0x00 || transcript hash)."""
    info = LABEL_PREFIX + label.encode('ascii') + b'\x00' + bytes(transcript_hash)
    return crypto.hkdf_sha256(ikm, HKDF_SALT, info, length)


def signature_message(purpose, transcript_hash):
    return LABEL_PREFIX + purpose.encode('ascii') + b'\x00' + bytes(transcript_hash)


class DirectionKeys:
    __slots__ = ('key', 'iv')

    def __init__(self, key, iv):
        self.key = key
        self.iv = iv

    def __repr__(self):
        return 'DirectionKeys(<redacted>)'


class PhaseKeys:
    """Keys of a pairing ("pair") or handshake ("hs") exchange."""

    __slots__ = ('a2d', 'd2a', 'finished_agent', 'finished_device')

    def __init__(self, a2d, d2a, finished_agent, finished_device):
        self.a2d = a2d
        self.d2a = d2a
        self.finished_agent = finished_agent
        self.finished_device = finished_device

    def __repr__(self):
        return 'PhaseKeys(<redacted>)'


class TrafficKeys:
    __slots__ = ('a2d', 'd2a')

    def __init__(self, a2d, d2a):
        self.a2d = a2d
        self.d2a = d2a

    def __repr__(self):
        return 'TrafficKeys(<redacted>)'


def derive_phase_keys(ikm, phase, transcript_hash):
    def direction(name):
        return DirectionKeys(kdf(ikm, '%s %s key' % (phase, name), transcript_hash, KEY_SIZE),
                             kdf(ikm, '%s %s iv' % (phase, name), transcript_hash, IV_SIZE))
    return PhaseKeys(direction('a2d'), direction('d2a'),
                     kdf(ikm, phase + ' agent finished', transcript_hash, FINISHED_SIZE),
                     kdf(ikm, phase + ' device finished', transcript_hash, FINISHED_SIZE))


def derive_traffic_keys(ikm, transcript_hash):
    def direction(name):
        return DirectionKeys(kdf(ikm, 'app %s key' % name, transcript_hash, KEY_SIZE),
                             kdf(ikm, 'app %s iv' % name, transcript_hash, IV_SIZE))
    return TrafficKeys(direction('a2d'), direction('d2a'))


def verification_code(ikm, transcript_hash):
    """The 6-digit pairing code both screens show: u64(KDF(IKM, "pair verification code", th, 8)) mod 10**6.

    IKM is the pairing IKM (ECDH shared secret || pairing secret) and th is the complete pairing transcript.
    The modulo bias is below 2**-44 per value (2**64 mod 10**6 = 551616), which is negligible.
    """
    raw = kdf(ikm, 'pair verification code', transcript_hash, VERIFICATION_CODE_SIZE)
    return int.from_bytes(raw, 'big') % 10 ** VERIFICATION_CODE_DIGITS


def format_verification_code(code):
    """Display form: zero-padded and split in two groups, e.g. 042 917."""
    digits = '%06d' % code
    return digits[:3] + ' ' + digits[3:]


def nonce_for(iv, sequence):
    """96-bit AES-GCM nonce: the per-direction IV XOR the 64-bit big-endian sequence number."""
    return (int.from_bytes(iv, 'big') ^ sequence).to_bytes(IV_SIZE, 'big')


def finished_mac(key, transcript_hash):
    return crypto.hmac_sha256(key, transcript_hash)


def validate_versions(versions):
    """A version list is 1..8 distinct values in 1..255, strictly descending (one canonical encoding)."""
    versions = tuple(versions)
    if not 1 <= len(versions) <= MAX_VERSIONS or any(not 1 <= v <= 255 for v in versions) \
            or any(a <= b for a, b in zip(versions, versions[1:])):
        raise RelayProtocolError(ErrorCode.PROTOCOL_ERROR, 'invalid version list')
    return versions


def select_version(offered, supported):
    common = set(offered) & set(supported)
    if not common:
        raise RelayProtocolError(ErrorCode.UNSUPPORTED_VERSION, 'no common protocol version')
    return max(common)


def check_selected_version(selected, offered, agent_versions):
    """Device-side downgrade check: the agent must pick the highest version both sides list."""
    if selected not in offered or selected not in agent_versions:
        raise RelayProtocolError(ErrorCode.UNSUPPORTED_VERSION, 'selected version was not offered')
    if selected != max(set(offered) & set(agent_versions)):
        raise RelayProtocolError(ErrorCode.UNSUPPORTED_VERSION, 'version downgrade')
