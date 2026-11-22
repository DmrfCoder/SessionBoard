"""Lazy loader for the optional ``cryptography`` dependency.

Importing this module never imports ``cryptography``; the first call to :func:`lib` does. It is separate from
crypto.py so that code needing only signature verification (sig.py, and the relay's copy of the envelope
code) does not carry the whole primitive set with it.
"""

from types import SimpleNamespace

from .errors import CryptoUnavailable

_LIB = None


def lib():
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
        lib()
    except CryptoUnavailable:
        return False
    return True


def require():
    """Raise CryptoUnavailable with a user-facing explanation when the dependency is missing."""
    lib()
