"""Relay protocol v1 core: pairing, handshake, encrypted records and stream multiplexing.

Specification: docs/design/relay-protocol.md. Browser counterpart: web/src/relay/.

Everything here is pure state machines (bytes in, bytes and events out) with no sockets, threads or
clocks, so different I/O layers can drive it. Importing this package, or any of its modules, never
requires the optional ``cryptography`` dependency; operations that need it raise
:class:`~tatai.remote.errors.CryptoUnavailable`. Use :func:`crypto_available` to decide whether to
offer relay features at all.
"""

from .constants import PROTOCOL_VERSION, SUPPORTED_VERSIONS
from .crypto import available as crypto_available, require as require_crypto
from .errors import CryptoUnavailable, RelayProtocolError

__all__ = ['PROTOCOL_VERSION', 'SUPPORTED_VERSIONS', 'CryptoUnavailable', 'RelayProtocolError',
           'crypto_available', 'require_crypto']
