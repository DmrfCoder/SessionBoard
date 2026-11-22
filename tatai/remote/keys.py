"""Long-term identities, ephemeral keys and the injectable randomness source."""

from . import crypto
from .constants import NONCE_SIZE


class Identity:
    """A long-term ECDSA P-256 signing key (the agent identity, or a device key in tests)."""

    __slots__ = ('_key', 'public_raw', '_deterministic')

    def __init__(self, private_key, deterministic=False):
        self._key = private_key
        self.public_raw = crypto.public_key_bytes(private_key.public_key())
        self._deterministic = deterministic

    @classmethod
    def generate(cls):
        return cls(crypto.generate_private_key())

    @classmethod
    def from_scalar(cls, scalar, deterministic=False):
        return cls(crypto.private_key_from_scalar(scalar), deterministic)

    @classmethod
    def from_pkcs8_pem(cls, data):
        return cls(crypto.private_key_from_pkcs8_pem(data))

    def to_pkcs8_pem(self):
        """Unencrypted PKCS#8; the caller stores it with owner-only permissions."""
        return crypto.private_key_to_pkcs8_pem(self._key)

    def sign(self, message):
        return crypto.ecdsa_sign(self._key, message, self._deterministic)

    def __repr__(self):
        return 'Identity(public=%s...)' % self.public_raw[1:5].hex()


class EphemeralKey:
    """A single-use ECDH P-256 key; discarded once the handshake keys are derived."""

    __slots__ = ('_key', 'public_raw')

    def __init__(self, private_key):
        self._key = private_key
        self.public_raw = crypto.public_key_bytes(private_key.public_key())

    def exchange(self, peer_public_raw):
        return crypto.ecdh(self._key, peer_public_raw)

    def __repr__(self):
        return 'EphemeralKey(public=%s...)' % self.public_raw[1:5].hex()


class SystemRandomness:
    """Production randomness: OS CSPRNG bytes and OpenSSL-generated ephemeral keys."""

    def random_bytes(self, size):
        return crypto.random_bytes(size)

    def nonce(self):
        return self.random_bytes(NONCE_SIZE)

    def ephemeral(self):
        return EphemeralKey(crypto.generate_private_key())


class FixedRandomness(SystemRandomness):
    """Deterministic randomness for test vectors: hands out the given byte strings and scalars in order."""

    def __init__(self, chunks=(), scalars=()):
        self._chunks = [bytes(chunk) for chunk in chunks]
        self._scalars = list(scalars)

    def random_bytes(self, size):
        if not self._chunks or len(self._chunks[0]) != size:
            raise AssertionError('fixed randomness exhausted or size mismatch')
        return self._chunks.pop(0)

    def ephemeral(self):
        if not self._scalars:
            raise AssertionError('fixed ephemeral keys exhausted')
        return EphemeralKey(crypto.private_key_from_scalar(self._scalars.pop(0)))
