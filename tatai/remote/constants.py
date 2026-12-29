"""Relay protocol v1 constants. The normative source is docs/design/relay-protocol.md.

web/src/relay/constants.js mirrors every value here; keep the two in sync.
"""

PROTOCOL_VERSION = 1
SUPPORTED_VERSIONS = (3, 2, 1)
ENVELOPE_VERSION = 1

# Domain separation. Every label below is ASCII and is never reused across purposes.
LABEL_PREFIX = b'tatai-relay-v1 '
HKDF_SALT = b'tatai-relay-v1'
AGENT_ID_LABEL = b'tatai-relay-v1 agent-id'
DEVICE_ID_LABEL = b'tatai-relay-v1 device-id'
PAIRING_ID_LABEL = b'tatai-relay-v1 pairing-id'
PAIRING_CONTEXT = b'tatai-relay-v1 pairing'
SHARE_ID_LABEL = b'tatai-relay-v1 share-id'
SHARE_CONTEXT = b'tatai-relay-v1 share'
HANDSHAKE_CONTEXT = b'tatai-relay-v1 handshake'
RELAY_AUTH_LABEL = b'tatai-relay-v1 relay-auth'

# Fixed sizes (bytes).
PUBLIC_KEY_SIZE = 65        # uncompressed SEC1 P-256 point: 0x04 || X || Y
SIGNATURE_SIZE = 64         # ECDSA P-256 r || s, IEEE P1363 (the WebCrypto format)
ID_SIZE = 32                # agent_id, device_id
NONCE_SIZE = 32             # handshake and relay challenge nonces
PAIRING_SECRET_SIZE = 16    # 128-bit one-time pairing secret
PAIRING_ID_SIZE = 16
SHARE_SECRET_SIZE = 16      # 128-bit single-session share secret (fragment-only)
SHARE_ID_SIZE = 16
MAX_SHARE_PASSCODE_BYTES = 64
SHARE_FLAG_PASSCODE = 0x01
SHARE_FLAG_CHAT = 0x02
KEY_SIZE = 32               # AES-256-GCM keys, finished keys
IV_SIZE = 12
TAG_SIZE = 16
FINISHED_SIZE = 32
PING_SIZE = 8
RECORD_HEADER_SIZE = 10     # version, type, u64 sequence number

# Pairing and handshake.
PAIRING_TTL_SECONDS = 600
MAX_PAIRING_FAILURES = 3
MAX_PAIRING_ATTEMPTS = 4
HANDSHAKE_TIMEOUT_SECONDS = 20
CONFIRMATION_TIMEOUT_SECONDS = 120     # how long an authenticated pairing waits for the user's confirmation
MAX_CONFIRMATION_TIMEOUT_SECONDS = 3600
VERIFICATION_CODE_DIGITS = 6
VERIFICATION_CODE_SIZE = 8             # KDF output bytes reduced modulo 10**6

# Link keepalive (envelope PING) while no end-to-end session carries heartbeats.
CLIENT_LINK_PING_SECONDS = 20
AGENT_LINK_PING_SECONDS = 30
MAX_NAME_BYTES = 96
MAX_VERSIONS = 8

# Message size limits.
MAX_ENVELOPE_SIZE = 16512
MAX_INNER_MESSAGE_SIZE = 16448
MAX_RECORD_PLAINTEXT = 16384
MUX_DATA_OVERHEAD = 6       # type, u32 stream id, flags
MAX_DATA_CHUNK = MAX_RECORD_PLAINTEXT - MUX_DATA_OVERHEAD

# Session limits.
MAX_RECORDS_PER_DIRECTION = 1 << 24
MAX_SESSION_SECONDS = 24 * 3600
HEARTBEAT_SECONDS = 20
IDLE_TIMEOUT_SECONDS = 60
MAX_CONCURRENT_STREAMS = 32
MAX_STREAM_ID = 0xFFFFFFFF
STREAM_WINDOW = 256 * 1024
CONNECTION_WINDOW = 1024 * 1024
MAX_WINDOW = 0x7FFFFFFF
MAX_PENDING_SEND = 16 * 1024 * 1024

# Application-layer limits.
MAX_REQUEST_BODY = 64 * 1024 * 1024
MAX_RESPONSE_BODY = 64 * 1024 * 1024
MAX_PATH_BYTES = 2048
MAX_HEADERS = 8
MAX_HEADER_NAME = 32
MAX_HEADER_VALUE = 512
REQUEST_HEADERS_V1 = ('accept', 'content-type', 'last-event-id')
RESPONSE_HEADERS_V1 = ('cache-control', 'content-length', 'content-type', 'retry-after')
REQUEST_HEADERS_V2 = REQUEST_HEADERS_V1 + ('accept-encoding', 'if-none-match')
RESPONSE_HEADERS_V2 = RESPONSE_HEADERS_V1 + ('content-encoding', 'etag')
REQUEST_HEADERS = REQUEST_HEADERS_V1
RESPONSE_HEADERS = RESPONSE_HEADERS_V1
EVENT_STREAM_TYPE = 'text/event-stream'


def request_headers_for(version):
    return REQUEST_HEADERS_V2 if version >= 2 else REQUEST_HEADERS_V1


def response_headers_for(version):
    return RESPONSE_HEADERS_V2 if version >= 2 else RESPONSE_HEADERS_V1

# Relay-provided defaults (the relay may announce tighter values in AGENT_READY).
DEFAULT_MAX_DEVICES = 5
DEFAULT_MAX_CLIENTS = 8

# Custom URL slug + 6-digit PIN unlock.
MIN_SLUG_BYTES = 2
MAX_SLUG_BYTES = 32
PIN_DIGITS = 6
MAX_PIN_FAILURES = 5
PIN_LOCKOUT_SECONDS = 60
RESERVED_SLUGS = frozenset({
    'assets', 'licenses', 'v1', 'pair', 'share', 'tasks', 'api', 'healthz',
    'index.html', 'sha256sums', 'files.json', 'static', 'favicon.ico',
})


class InnerType:
    """Second byte of every end-to-end message carried inside DATA envelopes."""
    PAIR_HELLO = 0x01
    PAIR_REPLY = 0x02
    PAIR_AUTH = 0x03
    PAIR_DONE = 0x04
    PAIR_WAIT = 0x05
    PIN_HELLO = 0x06
    PIN_REPLY = 0x07
    PIN_AUTH = 0x08
    PIN_DONE = 0x09
    SHARE_HELLO = 0x0A
    SHARE_REPLY = 0x0B
    SHARE_AUTH = 0x0C
    HELLO = 0x10
    HELLO_REPLY = 0x11
    AUTH = 0x12
    RECORD = 0x20
    ALERT = 0x7F


class EnvelopeType:
    """Second byte of every relay-visible WebSocket message."""
    CHALLENGE = 0x01
    AGENT_AUTH = 0x02
    AGENT_READY = 0x03
    AGENT_SLUG = 0x04
    AGENT_SLUG_ACK = 0x05
    CONN_OPEN = 0x10
    CONN_READY = 0x11
    CONN_CLOSE = 0x12
    CONN_CLOSED = 0x13
    DATA = 0x20
    PING = 0x30
    PONG = 0x31
    ERROR = 0x3F
    CLIENT_OPEN = 0x40
    CLIENT_OPENED = 0x41
    CLIENT_DATA = 0x42
    CLIENT_OPEN_SLUG = 0x43
    CLIENT_SLUG_OPENED = 0x44
    BROKER_CAP = 0x50
    BROKER_GRANT = 0x51
    BROKER_PUB = 0x52
    BROKER_PURGE = 0x53
    BROKER_DEMAND = 0x54
    BROKER_PULL = 0x55
    BROKER_PULL_ERR = 0x56
    CLIENT_BROKER_SUB = 0x58
    CLIENT_BROKER_DATA = 0x59
    CLIENT_BROKER_SYNC = 0x5A


class MuxType:
    """First byte of every record plaintext."""
    ACCEPT = 0x01
    CLOSE = 0x02
    PING = 0x03
    PONG = 0x04
    WINDOW = 0x05
    CHANNEL_KEY = 0x06
    REQUEST = 0x10
    RESPONSE = 0x11
    DATA = 0x12
    CANCEL = 0x13


FLAG_END_STREAM = 0x01

METHODS = {'GET': 1, 'HEAD': 2, 'POST': 3, 'PUT': 4}
METHOD_NAMES = {code: name for name, code in METHODS.items()}


class ErrorCode:
    """One registry shared by alerts, CLOSE/CANCEL frames, envelope errors and WebSocket close codes (4000 + code)."""
    OK = 0
    SHUTDOWN = 1
    REKEY = 2
    REPLACED = 3
    PROTOCOL_ERROR = 10
    UNSUPPORTED_VERSION = 11
    UNEXPECTED_MESSAGE = 12
    MESSAGE_TOO_LARGE = 13
    DECRYPT_FAILED = 14
    REPLAY_OR_REORDER = 15
    HANDSHAKE_FAILED = 16
    BAD_KEY = 17
    FLOW_CONTROL_ERROR = 18
    TIMEOUT = 19
    PAIRING_INVALID = 30
    PAIRING_FAILED = 31
    DEVICE_LIMIT = 32
    DEVICE_NOT_RECOGNIZED = 33
    REVOKED = 34
    PAIRING_REJECTED = 35
    PAIRING_UNCONFIRMED = 36
    PAIRING_SUPERSEDED = 37
    PIN_INVALID = 38
    PIN_LOCKED = 39
    AGENT_OFFLINE = 40
    AGENT_AUTH_FAILED = 41
    RATE_LIMITED = 42
    TOO_MANY_CLIENTS = 43
    QUOTA_EXCEEDED = 44
    SLUG_TAKEN = 45
    SLUG_NOT_FOUND = 46
    SHARE_INVALID = 47
    SHARE_EXPIRED = 48
    SHARE_PASSCODE_REQUIRED = 49
    CANCELLED = 50
    REFUSED_STREAM = 51
    INTERNAL_ERROR = 53


ERROR_NAMES = {value: name.lower() for name, value in vars(ErrorCode).items() if name.isupper()}


# Broker v1: opaque channel/topic identifiers and bounded ciphertext chunks.
BROKER_CHANNEL_ID_SIZE = 16
BROKER_TOPIC_ID_SIZE = 16
MAX_BROKER_CHUNK_BYTES = 15360
MAX_BROKER_OBJECT_BYTES = 4 * 1024 * 1024
MAX_BROKER_DEMAND_TOPICS = 512


class BrokerKind:
    SNAPSHOT = 1
    DELTA = 2
    CACHE_OBJ = 3


class BrokerScope:
    OWNER = 1
    SHARE = 2


class BrokerSubFlags:
    SUBSCRIBE = 0x01
    UNSUBSCRIBE = 0x02
    FETCH_ONCE = 0x04


class BrokerGrantFlags:
    READ = 0x01
    REVOKE = 0x02


class BrokerStatus:
    UP_TO_DATE = 0
    SENT = 200
    FORBIDDEN = 403
    NOT_FOUND = 404
    MISS_TIMEOUT = 503
