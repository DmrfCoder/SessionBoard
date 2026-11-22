"""Per-connection session handshake: HELLO -> HELLO_REPLY -> AUTH, mutually authenticated with forward secrecy.

The structure follows SIGMA-I / TLS 1.3 with mutual authentication: ephemeral ECDH gives forward secrecy,
each side signs the transcript with its long-term key and proves key possession with a finished MAC, and
the device's identity travels encrypted so the relay never sees it.
"""

from . import crypto
from .constants import (ErrorCode, HANDSHAKE_CONTEXT, InnerType, PUBLIC_KEY_SIZE, SIGNATURE_SIZE,
                        SUPPORTED_VERSIONS)
from .errors import RelayProtocolError
from .messages import AUTH_PLAINTEXT, encode_hello, encode_reply_prefix, header, parse_hello, parse_reply, split_sealed
from .schedule import (Transcript, agent_id_for, check_selected_version, derive_phase_keys, derive_traffic_keys,
                       device_id_for, finished_mac, nonce_for, select_version, signature_message, validate_versions)


class HandshakeResult:
    __slots__ = ('version', 'keys', 'device_public', 'device_id')

    def __init__(self, version, keys, device_public, device_id):
        self.version = version
        self.keys = keys
        self.device_public = device_public
        self.device_id = device_id


def _fail(detail):
    return RelayProtocolError(ErrorCode.HANDSHAKE_FAILED, detail)


class AgentHandshake:
    def __init__(self, identity, randomness, versions=SUPPORTED_VERSIONS):
        self._identity = identity
        self._randomness = randomness
        self._versions = validate_versions(versions)
        self._state = 'start'

    def receive_hello(self, data):
        if self._state != 'start':
            raise RelayProtocolError(ErrorCode.UNEXPECTED_MESSAGE, 'handshake already started')
        hello = parse_hello(data, InnerType.HELLO)
        self.version = select_version(hello.versions, self._versions)
        if not crypto.ct_equal(hello.agent_id, agent_id_for(self._identity.public_raw)):
            raise _fail('hello addressed to another agent')
        ephemeral = self._randomness.ephemeral()
        nonce = self._randomness.nonce()
        prefix = encode_reply_prefix(InnerType.HELLO_REPLY, self.version, self._versions, ephemeral.public_raw, nonce)
        self._shared = ephemeral.exchange(hello.ephemeral)
        self._transcript = Transcript(HANDSHAKE_CONTEXT)
        self._transcript.add(data, prefix)
        self._keys = derive_phase_keys(self._shared, 'hs', self._transcript.digest())
        self._transcript.add(self._identity.public_raw)
        signature = self._identity.sign(signature_message('hs agent-sig', self._transcript.digest()))
        self._transcript.add(signature)
        finished = finished_mac(self._keys.finished_agent, self._transcript.digest())
        self._transcript.add(finished)
        sealed = crypto.aes_gcm_seal(self._keys.a2d.key, nonce_for(self._keys.a2d.iv, 0), signature + finished, prefix)
        self._state = 'replied'
        return prefix + sealed

    def receive_auth(self, data):
        if self._state != 'replied':
            raise RelayProtocolError(ErrorCode.UNEXPECTED_MESSAGE, 'handshake not awaiting auth')
        self._state = 'failed'
        aad, ciphertext = split_sealed(data, InnerType.AUTH, self.version)
        if len(ciphertext) != AUTH_PLAINTEXT + 16:
            raise RelayProtocolError(ErrorCode.PROTOCOL_ERROR, 'auth length')
        plaintext = crypto.aes_gcm_open(self._keys.d2a.key, nonce_for(self._keys.d2a.iv, 0), ciphertext, aad,
                                        ErrorCode.HANDSHAKE_FAILED)
        device_public = plaintext[:PUBLIC_KEY_SIZE]
        signature = plaintext[PUBLIC_KEY_SIZE:PUBLIC_KEY_SIZE + SIGNATURE_SIZE]
        finished = plaintext[PUBLIC_KEY_SIZE + SIGNATURE_SIZE:]
        crypto.parse_public_key(device_public)
        self._transcript.add(device_public)
        if not crypto.ecdsa_verify(device_public, signature, signature_message('hs device-sig', self._transcript.digest())):
            raise _fail('device signature invalid')
        self._transcript.add(signature)
        if not crypto.ct_equal(finished, finished_mac(self._keys.finished_device, self._transcript.digest())):
            raise _fail('device finished mismatch')
        self._transcript.add(finished)
        keys = derive_traffic_keys(self._shared, self._transcript.digest())
        self._shared = None
        self._state = 'done'
        return HandshakeResult(self.version, keys, device_public, device_id_for(device_public))


class DeviceHandshake:
    def __init__(self, agent_id, agent_public, identity, randomness, versions=SUPPORTED_VERSIONS):
        if not crypto.ct_equal(agent_id_for(agent_public), agent_id):
            raise ValueError('agent public key does not match agent_id')
        self._agent_id = bytes(agent_id)
        self._agent_public = bytes(agent_public)
        self._identity = identity
        self._randomness = randomness
        self._versions = validate_versions(versions)
        self._state = 'start'

    def start(self):
        if self._state != 'start':
            raise RelayProtocolError(ErrorCode.UNEXPECTED_MESSAGE, 'handshake already started')
        self._ephemeral = self._randomness.ephemeral()
        nonce = self._randomness.nonce()
        self._hello = encode_hello(InnerType.HELLO, self._versions, self._agent_id, self._ephemeral.public_raw, nonce)
        self._state = 'hello'
        return self._hello

    def receive_reply(self, data):
        """Verify the agent and return the AUTH message; traffic keys are then available as ``result``."""
        if self._state != 'hello':
            raise RelayProtocolError(ErrorCode.UNEXPECTED_MESSAGE, 'handshake not awaiting reply')
        self._state = 'failed'
        reply = parse_reply(data, InnerType.HELLO_REPLY)
        check_selected_version(reply.version, self._versions, reply.versions)
        shared = self._ephemeral.exchange(reply.ephemeral)
        self._ephemeral = None
        transcript = Transcript(HANDSHAKE_CONTEXT)
        transcript.add(self._hello, reply.prefix)
        keys = derive_phase_keys(shared, 'hs', transcript.digest())
        plaintext = crypto.aes_gcm_open(keys.a2d.key, nonce_for(keys.a2d.iv, 0), reply.ciphertext, reply.prefix,
                                        ErrorCode.HANDSHAKE_FAILED)
        signature, finished = plaintext[:SIGNATURE_SIZE], plaintext[SIGNATURE_SIZE:]
        transcript.add(self._agent_public)
        if not crypto.ecdsa_verify(self._agent_public, signature,
                                   signature_message('hs agent-sig', transcript.digest())):
            raise _fail('agent signature invalid')
        transcript.add(signature)
        if not crypto.ct_equal(finished, finished_mac(keys.finished_agent, transcript.digest())):
            raise _fail('agent finished mismatch')
        transcript.add(finished, self._identity.public_raw)
        device_signature = self._identity.sign(signature_message('hs device-sig', transcript.digest()))
        transcript.add(device_signature)
        device_finished = finished_mac(keys.finished_device, transcript.digest())
        transcript.add(device_finished)
        aad = header(reply.version, InnerType.AUTH)
        sealed = crypto.aes_gcm_seal(keys.d2a.key, nonce_for(keys.d2a.iv, 0),
                                     self._identity.public_raw + device_signature + device_finished, aad)
        self.result = HandshakeResult(reply.version, derive_traffic_keys(shared, transcript.digest()),
                                      self._identity.public_raw, device_id_for(self._identity.public_raw))
        self._state = 'done'
        return aad + sealed
