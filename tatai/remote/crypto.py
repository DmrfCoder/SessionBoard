"""Cryptographic primitives for relay protocol v1 (suite: P-256, ECDSA-SHA256, HKDF-SHA256, AES-256-GCM).

``cryptography`` is imported lazily on first use, so importing this module never fails.
SHA-256, HMAC and constant-time comparison come from the standard library.
"""

import hashlib
import hmac
import os
from types import SimpleNamespace

from .constants import ErrorCode, PUBLIC_KEY_SIZE, SIGNATURE_SIZE
from .errors import CryptoUnavailable, RelayProtocolError

# Order of the P-256 group (FIPS 186-4, D.1.2.3).
P256_ORDER = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551

_LIB = None


def _lib():
    global _LIB
    if _LIB is None:
        try:
            from cryptography.exceptions import InvalidSignature, InvalidTag
            from cryptography.hazmat.primitives import hashes, serialization
            from cryptography.hazmat.primitives.asymmetric import ec
            from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature, encode_dss_signature
            from cryptography.hazmat.primitives.ciphers.aead import AESGCM
            from cryptography.hazmat.primitives.kdf.hkdf import HKDF
        except ImportError:
            raise CryptoUnavailable() from None
        _LIB = SimpleNamespace(
            InvalidSignature=InvalidSignature, InvalidTag=InvalidTag, hashes=hashes,
            serialization=serialization, ec=ec, decode_dss_signature=decode_dss_signature,
            encode_dss_signature=encode_dss_signature, AESGCM=AESGCM, HKDF=HKDF)
    return _LIB


def available():
    """True when the optional dependency is installed and relay features can be offered."""
    try:
        _lib()
    except CryptoUnavailable:
        return False
    return True


def require():
    """Raise CryptoUnavailable with a user-facing explanation when the dependency is missing."""
    _lib()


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


def parse_public_key(raw):
    """Load a peer public key. Only 65-byte uncompressed points are accepted; OpenSSL rejects points off the curve."""
    raw = bytes(raw)
    if len(raw) != PUBLIC_KEY_SIZE or raw[0] != 0x04:
        raise RelayProtocolError(ErrorCode.BAD_KEY, 'public key must be an uncompressed P-256 point')
    lib = _lib()
    try:
        return lib.ec.EllipticCurvePublicKey.from_encoded_point(lib.ec.SECP256R1(), raw)
    except ValueError:
        raise RelayProtocolError(ErrorCode.BAD_KEY, 'public key is not a valid P-256 point') from None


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


def ecdsa_verify(public_raw, signature, message):
    """Verify a raw r || s signature. Returns False (never raises) on any malformed or invalid input except bad keys."""
    lib = _lib()
    public_key = parse_public_key(public_raw)
    signature = bytes(signature)
    if len(signature) != SIGNATURE_SIZE:
        return False
    r = int.from_bytes(signature[:32], 'big')
    s = int.from_bytes(signature[32:], 'big')
    if not (0 < r < P256_ORDER and 0 < s < P256_ORDER):
        return False
    try:
        public_key.verify(lib.encode_dss_signature(r, s), bytes(message), lib.ec.ECDSA(lib.hashes.SHA256()))
    except lib.InvalidSignature:
        return False
    return True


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
