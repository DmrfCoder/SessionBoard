"""End-to-end encrypted single-session share handshake: SHARE_HELLO -> SHARE_REPLY -> SHARE_AUTH.

Mirrors ``pairing.py`` + ``handshake.py`` (and ``web/src/relay/share_auth.js``):

1. Guest extracts ``(agent_id, share_secret)`` from ``https://<relay>/share#v=1&a=...&s=...``,
   derives ``share_id = HKDF(share_secret, "tatai-relay-v1 share-id")``, and sends ``SHARE_HELLO``
   with an ephemeral P-256 ECDH key and 32-byte nonce.
2. Agent verifies the share exists and is active, computes ``IKM = ECDH || share_secret``, derives
   phase keys, signs the transcript with its long-term identity key, and returns encrypted
   ``SHARE_REPLY`` containing ``agent_public || flags || signature || finished_agent``.
3. Guest verifies ``agent_id == agent_id_for(agent_public)``, the ECDSA signature, and
   ``finished_agent`` BEFORE sending any passcode. If ``flags & SHARE_FLAG_PASSCODE`` and the guest
   has not entered a passcode yet, ``receive_reply`` raises ``SharePasscodeRequired`` so the UI
   prompts for the passcode without burning an attempt.
4. Guest sends encrypted ``SHARE_AUTH`` containing ``passcode_field || nickname_field || finished_guest``
   and both sides derive forward-secret AES-256-GCM traffic keys via ``derive_traffic_keys(IKM, th)``.
"""

from . import crypto
from .constants import (ErrorCode, FINISHED_SIZE, ID_SIZE, InnerType, MAX_NAME_BYTES, MAX_SHARE_PASSCODE_BYTES,
                        PUBLIC_KEY_SIZE, SHARE_CONTEXT, SHARE_FLAG_CHAT, SHARE_FLAG_PASSCODE, SHARE_SECRET_SIZE,
                        SIGNATURE_SIZE, SUPPORTED_VERSIONS)
from .errors import RelayProtocolError
from .messages import encode_hello, encode_reply_prefix, header, parse_hello, parse_reply, split_sealed
from .schedule import (Transcript, agent_id_for, check_selected_version, derive_phase_keys, derive_traffic_keys,
                       finished_mac, nonce_for, select_version, share_id_for, signature_message, validate_versions)
from .share_store import LINK_VERSION, validate_guest_name
from .wire import Reader, b64url_decode, u8


class ShareLink:
    """Parsed ``#v=1&a=...&s=...`` fragment from a single-session share URL."""

    __slots__ = ('version', 'agent_id', 'secret')

    def __init__(self, version, agent_id, secret):
        self.version = version
        self.agent_id = bytes(agent_id)
        self.secret = bytes(secret)

    def __repr__(self):
        return 'ShareLink(version=%r)' % self.version


def parse_share_link(text):
    """Parse a full share URL or its fragment. Raises ValueError on anything malformed."""
    if not isinstance(text, str) or not text:
        raise ValueError('invalid share link')
    fragment = text.split('#', 1)[1] if '#' in text else text
    fields = {}
    for part in fragment.split('&'):
        key, sep, value = part.partition('=')
        if not sep or key in fields:
            raise ValueError('invalid share link')
        fields[key] = value
    try:
        version_text, agent_text, secret_text = fields['v'], fields['a'], fields['s']
    except KeyError:
        raise ValueError('invalid share link') from None
    if not version_text.isdigit() or len(version_text) > 3:
        raise ValueError('invalid share link')
    return ShareLink(
        int(version_text),
        b64url_decode(agent_text, ID_SIZE),
        b64url_decode(secret_text, SHARE_SECRET_SIZE),
    )


class SharePasscodeRequired(RelayProtocolError):
    """Raised on the guest side after verifying the agent when the share link requires a passcode."""

    def __init__(self, *, can_chat=False):
        super().__init__(ErrorCode.SHARE_PASSCODE_REQUIRED, 'share passcode required')
        self.can_chat = bool(can_chat)


class ShareAuthResult:
    """Output of a completed share handshake (either side)."""

    __slots__ = ('version', 'keys', 'passcode', 'nickname', 'can_chat', 'passcode_required')

    def __init__(self, version, keys, passcode='', nickname='访客', can_chat=False, passcode_required=False):
        self.version = version
        self.keys = keys
        self.passcode = passcode
        self.nickname = nickname
        self.can_chat = bool(can_chat)
        self.passcode_required = bool(passcode_required)


def _encode_optional_text(value, max_bytes, label):
    if value is None or value == '':
        return b''
    if not isinstance(value, str):
        raise ValueError('invalid %s' % label)
    if any(ord(ch) < 0x20 or 0x7F <= ord(ch) <= 0x9F for ch in value):
        raise ValueError('control character in %s' % label)
    raw = value.encode('utf-8')
    if len(raw) > max_bytes:
        raise ValueError('%s too long' % label)
    return raw


def _decode_optional_text(raw, max_bytes, label):
    if len(raw) > max_bytes:
        raise RelayProtocolError(ErrorCode.PROTOCOL_ERROR, '%s too long' % label)
    try:
        text = raw.decode('utf-8')
    except UnicodeDecodeError:
        raise RelayProtocolError(ErrorCode.PROTOCOL_ERROR, 'invalid utf-8 in %s' % label) from None
    if any(ord(ch) < 0x20 or 0x7F <= ord(ch) <= 0x9F for ch in text):
        raise RelayProtocolError(ErrorCode.PROTOCOL_ERROR, 'control character in %s' % label)
    return text


def _fail(detail):
    return RelayProtocolError(ErrorCode.HANDSHAKE_FAILED, detail)


class AgentShareAuth:
    """Agent side of one guest share handshake: SHARE_HELLO -> SHARE_REPLY; SHARE_AUTH -> TrafficKeys."""

    def __init__(self, identity, record, randomness, versions=SUPPORTED_VERSIONS):
        self._identity = identity
        self.record = record
        self._randomness = randomness
        self._versions = validate_versions(versions)
        self._state = 'start'
        self._transcript = None
        self._ikm = None
        self._keys = None
        self.version = None

    def receive_hello(self, data):
        if self._state != 'start':
            raise RelayProtocolError(ErrorCode.UNEXPECTED_MESSAGE, 'share auth already started')
        self._state = 'failed'
        hello = parse_hello(data, InnerType.SHARE_HELLO)
        self.version = select_version(hello.versions, self._versions)
        if not crypto.ct_equal(hello.agent_id, agent_id_for(self._identity.public_raw)) \
                or not crypto.ct_equal(hello.pairing_id, self.record.share_id):
            raise RelayProtocolError(ErrorCode.SHARE_INVALID, 'unknown share')
        ephemeral = self._randomness.ephemeral()
        nonce = self._randomness.nonce()
        prefix = encode_reply_prefix(InnerType.SHARE_REPLY, self.version, self._versions, ephemeral.public_raw, nonce)
        shared = ephemeral.exchange(hello.ephemeral)
        self._transcript = Transcript(SHARE_CONTEXT)
        self._transcript.add(data, prefix)
        self._ikm = shared + self.record.secret
        self._keys = derive_phase_keys(self._ikm, 'share', self._transcript.digest())
        flags = (SHARE_FLAG_PASSCODE if self.record.has_passcode else 0) | (
            SHARE_FLAG_CHAT if self.record.mode == 'chat' else 0
        )
        flags_byte = bytes([flags])
        self._transcript.add(self._identity.public_raw, flags_byte)
        signature = self._identity.sign(signature_message('share agent-sig', self._transcript.digest()))
        self._transcript.add(signature)
        finished = finished_mac(self._keys.finished_agent, self._transcript.digest())
        self._transcript.add(finished)
        plaintext = self._identity.public_raw + flags_byte + signature + finished
        sealed = crypto.aes_gcm_seal(self._keys.a2d.key, nonce_for(self._keys.a2d.iv, 0), plaintext, prefix)
        self._state = 'replied'
        return prefix + sealed

    def receive_auth(self, data):
        if self._state != 'replied':
            raise RelayProtocolError(ErrorCode.UNEXPECTED_MESSAGE, 'share auth not awaiting auth')
        self._state = 'failed'
        aad, ciphertext = split_sealed(data, InnerType.SHARE_AUTH, self.version)
        plaintext = crypto.aes_gcm_open(
            self._keys.d2a.key,
            nonce_for(self._keys.d2a.iv, 0),
            ciphertext,
            aad,
            ErrorCode.HANDSHAKE_FAILED,
        )
        reader = Reader(plaintext)
        passcode_bytes = reader.take(reader.u8())
        nickname_bytes = reader.take(reader.u8())
        finished = reader.take(FINISHED_SIZE)
        reader.end()
        passcode = _decode_optional_text(passcode_bytes, MAX_SHARE_PASSCODE_BYTES, 'passcode')
        nickname = validate_guest_name(_decode_optional_text(nickname_bytes, MAX_NAME_BYTES, 'nickname'))
        self._transcript.add(passcode_bytes, nickname_bytes)
        if not crypto.ct_equal(finished, finished_mac(self._keys.finished_device, self._transcript.digest())):
            raise _fail('guest finished mismatch')
        self._transcript.add(finished)
        keys = derive_traffic_keys(self._ikm, self._transcript.digest())
        self._ikm = None
        self._state = 'done'
        return ShareAuthResult(
            self.version,
            keys,
            passcode=passcode,
            nickname=nickname,
            can_chat=(self.record.mode == 'chat'),
            passcode_required=self.record.has_passcode,
        )


class GuestShareAuth:
    """Guest side: start() -> SHARE_HELLO; receive_reply() -> SHARE_AUTH (traffic keys in ``result``)."""

    def __init__(self, link, randomness, *, passcode='', nickname='', versions=SUPPORTED_VERSIONS):
        if link.version != LINK_VERSION:
            raise RelayProtocolError(ErrorCode.UNSUPPORTED_VERSION, 'unknown share link version')
        self._link = link
        self._randomness = randomness
        self._passcode_bytes = _encode_optional_text(passcode, MAX_SHARE_PASSCODE_BYTES, 'passcode')
        self._nickname_bytes = _encode_optional_text(nickname, MAX_NAME_BYTES, 'nickname')
        self._versions = validate_versions(versions)
        self._state = 'start'
        self._ephemeral = None
        self._hello = None
        self.result = None

    def start(self):
        if self._state != 'start':
            raise RelayProtocolError(ErrorCode.UNEXPECTED_MESSAGE, 'share auth already started')
        self._state = 'failed'
        self._ephemeral = self._randomness.ephemeral()
        nonce = self._randomness.nonce()
        self._hello = encode_hello(
            InnerType.SHARE_HELLO,
            self._versions,
            self._link.agent_id,
            self._ephemeral.public_raw,
            nonce,
            share_id_for(self._link.secret),
        )
        self._state = 'hello'
        return self._hello

    def receive_reply(self, data):
        if self._state != 'hello':
            raise RelayProtocolError(ErrorCode.UNEXPECTED_MESSAGE, 'share auth not awaiting reply')
        self._state = 'failed'
        reply = parse_reply(data, InnerType.SHARE_REPLY)
        check_selected_version(reply.version, self._versions, reply.versions)
        shared = self._ephemeral.exchange(reply.ephemeral)
        self._ephemeral = None
        transcript = Transcript(SHARE_CONTEXT)
        transcript.add(self._hello, reply.prefix)
        ikm = shared + self._link.secret
        keys = derive_phase_keys(ikm, 'share', transcript.digest())
        plaintext = crypto.aes_gcm_open(
            keys.a2d.key,
            nonce_for(keys.a2d.iv, 0),
            reply.ciphertext,
            reply.prefix,
            ErrorCode.HANDSHAKE_FAILED,
        )
        agent_public = plaintext[:PUBLIC_KEY_SIZE]
        flags_byte = plaintext[PUBLIC_KEY_SIZE:PUBLIC_KEY_SIZE + 1]
        signature = plaintext[PUBLIC_KEY_SIZE + 1:PUBLIC_KEY_SIZE + 1 + SIGNATURE_SIZE]
        finished = plaintext[PUBLIC_KEY_SIZE + 1 + SIGNATURE_SIZE:]
        if not crypto.ct_equal(agent_id_for(agent_public), self._link.agent_id):
            raise _fail('agent key does not match the share link')
        transcript.add(agent_public, flags_byte)
        if not crypto.ecdsa_verify(agent_public, signature, signature_message('share agent-sig', transcript.digest())):
            raise _fail('agent signature invalid')
        transcript.add(signature)
        if not crypto.ct_equal(finished, finished_mac(keys.finished_agent, transcript.digest())):
            raise _fail('agent finished mismatch')
        transcript.add(finished)
        flags = flags_byte[0]
        passcode_required = bool(flags & SHARE_FLAG_PASSCODE)
        can_chat = bool(flags & SHARE_FLAG_CHAT)
        if passcode_required and not self._passcode_bytes:
            raise SharePasscodeRequired(can_chat=can_chat)
        transcript.add(self._passcode_bytes, self._nickname_bytes)
        guest_finished = finished_mac(keys.finished_device, transcript.digest())
        transcript.add(guest_finished)
        traffic_keys = derive_traffic_keys(ikm, transcript.digest())
        aad = header(reply.version, InnerType.SHARE_AUTH)
        body = (
            u8(len(self._passcode_bytes)) + self._passcode_bytes
            + u8(len(self._nickname_bytes)) + self._nickname_bytes
            + guest_finished
        )
        sealed = crypto.aes_gcm_seal(keys.d2a.key, nonce_for(keys.d2a.iv, 0), body, aad)
        self.result = ShareAuthResult(
            reply.version,
            traffic_keys,
            passcode=self._passcode_bytes.decode('utf-8'),
            nickname=validate_guest_name(self._nickname_bytes.decode('utf-8')),
            can_chat=can_chat,
            passcode_required=passcode_required,
        )
        self._state = 'done'
        return aad + sealed
