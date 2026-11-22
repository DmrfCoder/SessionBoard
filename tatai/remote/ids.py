"""Self-certifying identifiers derived from public keys (specification 3.2). Standard library only."""

import hashlib

from .constants import AGENT_ID_LABEL, DEVICE_ID_LABEL


def agent_id_for(public_raw):
    """agent_id = SHA-256(label || 0x00 || agent public key): self-certifying, no registry needed."""
    return hashlib.sha256(AGENT_ID_LABEL + b'\x00' + bytes(public_raw)).digest()


def device_id_for(public_raw):
    return hashlib.sha256(DEVICE_ID_LABEL + b'\x00' + bytes(public_raw)).digest()
