"""First-contact pairing: the QR link, its one-time secret, and both sides of the PAIR_* exchange."""

from . import crypto
from .constants import (ErrorCode, ID_SIZE, InnerType, MAX_CONFIRMATION_TIMEOUT_SECONDS, MAX_PAIRING_FAILURES,
                        PAIRING_CONTEXT, PAIRING_SECRET_SIZE, PAIRING_TTL_SECONDS, PUBLIC_KEY_SIZE, SIGNATURE_SIZE,
                        SUPPORTED_VERSIONS)
from .errors import RelayProtocolError
from .messages import encode_hello, encode_reply_prefix, header, parse_hello, parse_reply, split_sealed
from .schedule import (Transcript, agent_id_for, check_selected_version, derive_phase_keys, device_id_for,
                       finished_mac, nonce_for, pairing_id_for, select_version, signature_message, validate_versions,
                       verification_code)
from .wire import Reader, b64url_decode, b64url_encode, decode_name, name_field, read_name, u16

LINK_VERSION = 1

# Fixed AES-GCM sequence numbers under the pairing keys, one per message type.
A2D_REPLY, A2D_WAIT, A2D_DONE = 0, 1, 2
D2A_AUTH = 0


class PairingOffer:
    """Agent-side record of the secret shown in the QR code. Valid for 10 minutes and for one device."""

    __slots__ = ('agent_id', 'secret', 'pairing_id', 'created_at', 'expires_at', 'consumed', 'failures', 'attempts')

    def __init__(self, agent_id, secret, created_at, ttl=PAIRING_TTL_SECONDS):
        if len(secret) != PAIRING_SECRET_SIZE or len(agent_id) != ID_SIZE:
            raise ValueError('invalid pairing offer')
        self.agent_id = bytes(agent_id)
        self.secret = bytes(secret)
        self.pairing_id = pairing_id_for(secret)
        self.created_at = created_at
        self.expires_at = created_at + ttl
        self.consumed = False
        self.failures = 0
        self.attempts = 0

    @classmethod
    def create(cls, agent_id, now, randomness, ttl=PAIRING_TTL_SECONDS):
        return cls(agent_id, randomness.random_bytes(PAIRING_SECRET_SIZE), now, ttl)

    def usable(self, now):
        return not self.consumed and self.failures < MAX_PAIRING_FAILURES and now < self.expires_at

    def fragment(self):
        return 'v=%d&a=%s&s=%s' % (LINK_VERSION, b64url_encode(self.agent_id), b64url_encode(self.secret))

    def url(self, relay_origin):
        """The QR content. Everything after '#' stays in the browser and is never sent to the relay."""
        return relay_origin.rstrip('/') + '/pair#' + self.fragment()

    def __repr__(self):
        return 'PairingOffer(expires_at=%r, consumed=%r)' % (self.expires_at, self.consumed)


class PairingLink:
    """What the device learns from the QR code."""

    __slots__ = ('version', 'agent_id', 'secret')

    def __init__(self, version, agent_id, secret):
        self.version = version
        self.agent_id = agent_id
        self.secret = secret

    def __repr__(self):
        return 'PairingLink(version=%r)' % self.version


def parse_pairing_link(text):
    """Parse a full pairing URL or just its fragment. Raises ValueError on anything malformed."""
    fragment = text.split('#', 1)[1] if '#' in text else text
    fields = {}
    for part in fragment.split('&'):
        key, sep, value = part.partition('=')
        if not sep or key in fields:
            raise ValueError('invalid pairing link')
        fields[key] = value
    try:
        version_text, agent_text, secret_text = fields['v'], fields['a'], fields['s']
    except KeyError:
        raise ValueError('invalid pairing link') from None
    if not version_text.isdigit() or len(version_text) > 3:
        raise ValueError('invalid pairing link')
    return PairingLink(int(version_text), b64url_decode(agent_text, ID_SIZE),
                       b64url_decode(secret_text, PAIRING_SECRET_SIZE))


class PairedDevice:
    __slots__ = ('public_raw', 'device_id', 'name', 'verification_code')

    def __init__(self, public_raw, device_id, name, verification_code):
        self.public_raw = public_raw
        self.device_id = device_id
        self.name = name
        self.verification_code = verification_code


class PairingResult:
    __slots__ = ('status', 'agent_public', 'agent_id', 'agent_name')

    def __init__(self, status, agent_public, agent_id, agent_name):
        self.status = status
        self.agent_public = agent_public
        self.agent_id = agent_id
        self.agent_name = agent_name


def _fail(detail):
    return RelayProtocolError(ErrorCode.PAIRING_FAILED, detail)


class AgentPairing:
    """Agent side of one attempt: PAIR_HELLO -> PAIR_REPLY; PAIR_AUTH -> device; optionally PAIR_WAIT; PAIR_DONE."""

    def __init__(self, identity, offer, randomness, versions=SUPPORTED_VERSIONS):
        self._identity = identity
        self.offer = offer
        self._randomness = randomness
        self._versions = validate_versions(versions)
        self._state = 'start'

    def receive_hello(self, data):
        if self._state != 'start':
            raise RelayProtocolError(ErrorCode.UNEXPECTED_MESSAGE, 'pairing already started')
        hello = parse_hello(data, InnerType.PAIR_HELLO)
        self.version = select_version(hello.versions, self._versions)
        if not crypto.ct_equal(hello.agent_id, agent_id_for(self._identity.public_raw)) \
                or not crypto.ct_equal(hello.pairing_id, self.offer.pairing_id):
            raise RelayProtocolError(ErrorCode.PAIRING_INVALID, 'unknown pairing')
        ephemeral = self._randomness.ephemeral()
        nonce = self._randomness.nonce()
        prefix = encode_reply_prefix(InnerType.PAIR_REPLY, self.version, self._versions, ephemeral.public_raw, nonce)
        shared = ephemeral.exchange(hello.ephemeral)
        self._transcript = Transcript(PAIRING_CONTEXT)
        self._transcript.add(data, prefix)
        self._ikm = shared + self.offer.secret
        self._keys = derive_phase_keys(self._ikm, 'pair', self._transcript.digest())
        self._transcript.add(self._identity.public_raw)
        signature = self._identity.sign(signature_message('pair agent-sig', self._transcript.digest()))
        self._transcript.add(signature)
        finished = finished_mac(self._keys.finished_agent, self._transcript.digest())
        self._transcript.add(finished)
        sealed = crypto.aes_gcm_seal(self._keys.a2d.key, nonce_for(self._keys.a2d.iv, A2D_REPLY),
                                     self._identity.public_raw + signature + finished, prefix)
        self._state = 'replied'
        return prefix + sealed

    def receive_auth(self, data):
        if self._state != 'replied':
            raise RelayProtocolError(ErrorCode.UNEXPECTED_MESSAGE, 'pairing not awaiting auth')
        self._state = 'failed'
        aad, ciphertext = split_sealed(data, InnerType.PAIR_AUTH, self.version)
        plaintext = crypto.aes_gcm_open(self._keys.d2a.key, nonce_for(self._keys.d2a.iv, D2A_AUTH), ciphertext, aad,
                                        ErrorCode.PAIRING_FAILED)
        reader = Reader(plaintext)
        device_public = reader.take(PUBLIC_KEY_SIZE)
        crypto.parse_public_key(device_public)
        name_bytes = reader.take(reader.u8())
        name = decode_name(name_bytes)
        signature = reader.take(SIGNATURE_SIZE)
        finished = reader.take(32)
        reader.end()
        self._transcript.add(device_public, name_bytes)
        if not crypto.ecdsa_verify(device_public, signature,
                                   signature_message('pair device-sig', self._transcript.digest())):
            raise _fail('device signature invalid')
        self._transcript.add(signature)
        if not crypto.ct_equal(finished, finished_mac(self._keys.finished_device, self._transcript.digest())):
            raise _fail('device finished mismatch')
        self._transcript.add(finished)
        code = verification_code(self._ikm, self._transcript.digest())
        self._state = 'authenticated'
        return PairedDevice(device_public, device_id_for(device_public), name, code)

    @property
    def authenticated(self):
        """True once PAIR_AUTH verified, until PAIR_DONE: the agent can then answer with an encrypted PAIR_DONE."""
        return self._state in ('authenticated', 'waiting')

    def wait(self, timeout_seconds):
        """PAIR_WAIT: tell the device its proof was accepted and the user now has timeout_seconds to confirm."""
        if self._state != 'authenticated':
            raise RelayProtocolError(ErrorCode.UNEXPECTED_MESSAGE, 'pairing not authenticated')
        if not 1 <= timeout_seconds <= MAX_CONFIRMATION_TIMEOUT_SECONDS:
            raise ValueError('confirmation timeout out of range')
        self._state = 'waiting'
        aad = header(self.version, InnerType.PAIR_WAIT)
        return aad + crypto.aes_gcm_seal(self._keys.a2d.key, nonce_for(self._keys.a2d.iv, A2D_WAIT),
                                         u16(timeout_seconds), aad)

    def done(self, status, agent_name):
        if not self.authenticated:
            raise RelayProtocolError(ErrorCode.UNEXPECTED_MESSAGE, 'pairing not authenticated')
        self._state = 'done'
        aad = header(self.version, InnerType.PAIR_DONE)
        sealed = crypto.aes_gcm_seal(self._keys.a2d.key, nonce_for(self._keys.a2d.iv, A2D_DONE),
                                     u16(status) + name_field(agent_name), aad)
        return aad + sealed


class DevicePairing:
    """Device side: start() -> PAIR_HELLO, receive_reply() -> PAIR_AUTH (``verification_code`` is then known),
    receive_wait() for an optional PAIR_WAIT, receive_done() -> PairingResult."""

    def __init__(self, link, identity, device_name, randomness, versions=SUPPORTED_VERSIONS):
        if link.version != LINK_VERSION:
            raise RelayProtocolError(ErrorCode.UNSUPPORTED_VERSION, 'unknown pairing link version')
        self._link = link
        self._identity = identity
        self._name_field = name_field(device_name)
        self._randomness = randomness
        self._versions = validate_versions(versions)
        self._state = 'start'

    def start(self):
        if self._state != 'start':
            raise RelayProtocolError(ErrorCode.UNEXPECTED_MESSAGE, 'pairing already started')
        self._ephemeral = self._randomness.ephemeral()
        nonce = self._randomness.nonce()
        self._hello = encode_hello(InnerType.PAIR_HELLO, self._versions, self._link.agent_id,
                                   self._ephemeral.public_raw, nonce, pairing_id_for(self._link.secret))
        self._state = 'hello'
        return self._hello

    def receive_reply(self, data):
        if self._state != 'hello':
            raise RelayProtocolError(ErrorCode.UNEXPECTED_MESSAGE, 'pairing not awaiting reply')
        self._state = 'failed'
        reply = parse_reply(data, InnerType.PAIR_REPLY)
        check_selected_version(reply.version, self._versions, reply.versions)
        self.version = reply.version
        shared = self._ephemeral.exchange(reply.ephemeral)
        self._ephemeral = None
        transcript = Transcript(PAIRING_CONTEXT)
        transcript.add(self._hello, reply.prefix)
        ikm = shared + self._link.secret
        keys = derive_phase_keys(ikm, 'pair', transcript.digest())
        plaintext = crypto.aes_gcm_open(keys.a2d.key, nonce_for(keys.a2d.iv, A2D_REPLY), reply.ciphertext,
                                        reply.prefix, ErrorCode.PAIRING_FAILED)
        agent_public = plaintext[:PUBLIC_KEY_SIZE]
        signature = plaintext[PUBLIC_KEY_SIZE:PUBLIC_KEY_SIZE + SIGNATURE_SIZE]
        finished = plaintext[PUBLIC_KEY_SIZE + SIGNATURE_SIZE:]
        if not crypto.ct_equal(agent_id_for(agent_public), self._link.agent_id):
            raise _fail('agent key does not match the QR code')
        transcript.add(agent_public)
        if not crypto.ecdsa_verify(agent_public, signature, signature_message('pair agent-sig', transcript.digest())):
            raise _fail('agent signature invalid')
        transcript.add(signature)
        if not crypto.ct_equal(finished, finished_mac(keys.finished_agent, transcript.digest())):
            raise _fail('agent finished mismatch')
        transcript.add(finished, self._identity.public_raw, self._name_field[1:])
        device_signature = self._identity.sign(signature_message('pair device-sig', transcript.digest()))
        transcript.add(device_signature)
        device_finished = finished_mac(keys.finished_device, transcript.digest())
        transcript.add(device_finished)
        self.verification_code = verification_code(ikm, transcript.digest())
        aad = header(self.version, InnerType.PAIR_AUTH)
        sealed = crypto.aes_gcm_seal(keys.d2a.key, nonce_for(keys.d2a.iv, D2A_AUTH),
                                     self._identity.public_raw + self._name_field + device_signature + device_finished,
                                     aad)
        self._keys = keys
        self._agent_public = agent_public
        self._state = 'authenticated'
        return aad + sealed

    def receive_wait(self, data):
        """PAIR_WAIT: the computer verified this device and asks its user to confirm; returns the timeout in seconds."""
        if self._state != 'authenticated':
            raise RelayProtocolError(ErrorCode.UNEXPECTED_MESSAGE, 'pairing not awaiting confirmation')
        self._state = 'failed'
        aad, ciphertext = split_sealed(data, InnerType.PAIR_WAIT, self.version)
        reader = Reader(crypto.aes_gcm_open(self._keys.a2d.key, nonce_for(self._keys.a2d.iv, A2D_WAIT), ciphertext,
                                            aad, ErrorCode.PAIRING_FAILED))
        timeout = reader.u16()
        reader.end()
        if not 1 <= timeout <= MAX_CONFIRMATION_TIMEOUT_SECONDS:
            raise RelayProtocolError(ErrorCode.PROTOCOL_ERROR, 'confirmation timeout out of range')
        self._state = 'waiting'
        return timeout

    def receive_done(self, data):
        if self._state not in ('authenticated', 'waiting'):
            raise RelayProtocolError(ErrorCode.UNEXPECTED_MESSAGE, 'pairing not awaiting done')
        self._state = 'failed'
        aad, ciphertext = split_sealed(data, InnerType.PAIR_DONE, self.version)
        plaintext = crypto.aes_gcm_open(self._keys.a2d.key, nonce_for(self._keys.a2d.iv, A2D_DONE), ciphertext, aad,
                                        ErrorCode.PAIRING_FAILED)
        reader = Reader(plaintext)
        status = reader.u16()
        agent_name = read_name(reader)
        reader.end()
        self._state = 'done'
        return PairingResult(status, self._agent_public, self._link.agent_id, agent_name)
