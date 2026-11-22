"""The agent's long-term identity key on disk (decision D6, specification 18.1).

One unencrypted PKCS#8 PEM file, ``<data_dir>/relay/agent-identity.pem``, mode 0600, owned by the current user.
It is generated the first time the relay feature is enabled and checked on every load (see storage.py): a file
with group/other permissions, another owner, or a symlink in its place is refused with a clear error instead of
being used or silently replaced.

Resetting the identity changes ``agent_id``: every paired device (pinned to the old public key) stops working
and must scan a new QR code. Callers must ask the user first; :class:`~tatai.remote.service.RelayService`
also clears the device registry when it resets.
"""

import os

from .storage import StorageError, ensure_private_directory, read_private_file, relay_directory, write_private_file

IDENTITY_FILE = 'agent-identity.pem'


class IdentityStore:
    def __init__(self, data_dir, uid=None):
        self.directory = relay_directory(data_dir)
        self.path = os.path.join(self.directory, IDENTITY_FILE)
        self._uid = uid

    def exists(self):
        return os.path.lexists(self.path)

    def load(self):
        """Return the stored Identity, or None when there is none yet. Raises StorageError when it is unsafe."""
        from .keys import Identity
        ensure_private_directory(self.directory, self._uid)
        data = read_private_file(self.path, self._uid, limit=16384)
        if data is None:
            return None
        try:
            return Identity.from_pkcs8_pem(data)
        except Exception:   # malformed PEM, wrong key type; the message must not echo the content
            raise StorageError('中继身份密钥文件已损坏，无法读取', self.path) from None

    def load_or_create(self):
        """The identity, generating and storing a new one on first use."""
        identity = self.load()
        if identity is None:
            identity = self._write_new()
        return identity

    def reset(self):
        """Replace the identity with a fresh one. Every paired device becomes invalid; confirm with the user first."""
        ensure_private_directory(self.directory, self._uid)
        return self._write_new()

    def _write_new(self):
        from .keys import Identity
        identity = Identity.generate()
        write_private_file(self.path, identity.to_pkcs8_pem())
        return identity

    def __repr__(self):
        return 'IdentityStore(%r)' % self.path
