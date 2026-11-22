"""Public-key parsing and ECDSA-P256-SHA256 verification (specification 4.2).

This is all the relay needs to check an agent's challenge signature. ``cryptography`` is loaded lazily through
backend.py, so importing this module never fails.
"""

from .backend import lib as _lib
from .constants import ErrorCode, PUBLIC_KEY_SIZE, SIGNATURE_SIZE
from .errors import RelayProtocolError

# Order of the P-256 group (FIPS 186-4, D.1.2.3).
P256_ORDER = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551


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
