"""Cryptographic primitives for relay protocol v1 (suite: P-256, ECDSA-SHA256, HKDF-SHA256, AES-256-GCM).

``cryptography`` is imported lazily on first use (backend.py), so importing this module never fails.
SHA-256, HMAC and constant-time comparison come from the standard library.
"""

import hashlib
import hmac
import os

from .backend import available, lib as _lib, require
from .errors import RelayProtocolError
from .sig import P256_ORDER, ecdsa_verify, parse_public_key

# available(), require(), P256_ORDER, parse_public_key() and ecdsa_verify() live in backend.py and sig.py (which the
# relay vendors without this module) and are re-exported here, so existing callers keep using crypto.*.
__all__ = ['P256_ORDER', 'aes_gcm_open', 'aes_gcm_seal', 'available', 'ct_equal', 'ecdh', 'ecdsa_sign',
           'ecdsa_verify', 'generate_private_key', 'hkdf_sha256', 'hmac_sha256', 'parse_public_key',
           'private_key_from_pkcs8_pem', 'private_key_from_scalar', 'private_key_scalar', 'private_key_to_pkcs8_pem',
           'public_key_bytes', 'random_bytes', 'require', 'sha256']


def sha256(data):
    return hashlib.sha256(bytes(data)).digest()


def hmac_sha256(key, data):
    return hmac.new(bytes(key), bytes(data), hashlib.sha256).digest()


def ct_equal(left, right):
    """Constant-time comparison for anything derived from keys (ids, MACs, public keys)."""
    return hmac.compare_digest(bytes(left), bytes(right))


def random_bytes(size):
    """Operating-system CSPRNG."""
    return os.urandom(size)


def hkdf_sha256(ikm, salt, info, length):
    lib = _lib()
    return lib.HKDF(algorithm=lib.hashes.SHA256(), length=length, salt=bytes(salt), info=bytes(info)).derive(bytes(ikm))


def aes_gcm_seal(key, nonce, plaintext, aad):
    return _lib().AESGCM(bytes(key)).encrypt(bytes(nonce), bytes(plaintext), bytes(aad))


def aes_gcm_open(key, nonce, ciphertext, aad, code):
    lib = _lib()
    try:
        return lib.AESGCM(bytes(key)).decrypt(bytes(nonce), bytes(ciphertext), bytes(aad))
    except lib.InvalidTag:
        raise RelayProtocolError(code, 'authentication tag mismatch') from None


def generate_private_key():
    lib = _lib()
    return lib.ec.generate_private_key(lib.ec.SECP256R1())


def private_key_from_scalar(scalar):
    if not 0 < scalar < P256_ORDER:
        raise ValueError('scalar out of range')
    lib = _lib()
    return lib.ec.derive_private_key(scalar, lib.ec.SECP256R1())


def private_key_scalar(private_key):
    return private_key.private_numbers().private_value


def public_key_bytes(public_key):
    lib = _lib()
    return public_key.public_bytes(lib.serialization.Encoding.X962, lib.serialization.PublicFormat.UncompressedPoint)


def ecdh(private_key, peer_public_raw):
    """Return the 32-byte x-coordinate of the shared point (identical to WebCrypto deriveBits(ECDH, 256))."""
    lib = _lib()
    return private_key.exchange(lib.ec.ECDH(), parse_public_key(peer_public_raw))


def ecdsa_sign(private_key, message, deterministic=False):
    """ECDSA-P256-SHA256 signature as raw r || s. Deterministic (RFC 6979) signing is used only for test vectors."""
    lib = _lib()
    if deterministic:
        algorithm = lib.ec.ECDSA(lib.hashes.SHA256(), deterministic_signing=True)
    else:
        algorithm = lib.ec.ECDSA(lib.hashes.SHA256())
    r, s = lib.decode_dss_signature(private_key.sign(bytes(message), algorithm))
    return r.to_bytes(32, 'big') + s.to_bytes(32, 'big')


def private_key_to_pkcs8_pem(private_key):
    lib = _lib()
    return private_key.private_bytes(lib.serialization.Encoding.PEM, lib.serialization.PrivateFormat.PKCS8,
                                     lib.serialization.NoEncryption())


def private_key_from_pkcs8_pem(data):
    lib = _lib()
    key = lib.serialization.load_pem_private_key(bytes(data), password=None)
    if not isinstance(key, lib.ec.EllipticCurvePrivateKey) or key.curve.name != 'secp256r1':
        raise ValueError('not a P-256 private key')
    return key
