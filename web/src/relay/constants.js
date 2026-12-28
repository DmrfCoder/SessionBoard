// Relay protocol constants. The normative source is docs/design/relay-protocol.md;
// tatai/remote/constants.py mirrors every value here, keep the two in sync.

const ascii = (text) => new TextEncoder().encode(text);

export const PROTOCOL_VERSION = 1;
export const SUPPORTED_VERSIONS = Object.freeze([3, 2, 1]);
export const ENVELOPE_VERSION = 1;
export const HELLO_FRAMING = 1;
export const LINK_VERSION = 1;

export const LABEL_PREFIX = ascii('tatai-relay-v1 ');
export const HKDF_SALT = ascii('tatai-relay-v1');
export const AGENT_ID_LABEL = ascii('tatai-relay-v1 agent-id');
export const DEVICE_ID_LABEL = ascii('tatai-relay-v1 device-id');
export const PAIRING_ID_LABEL = ascii('tatai-relay-v1 pairing-id');
export const PAIRING_CONTEXT = ascii('tatai-relay-v1 pairing');
export const SHARE_ID_LABEL = ascii('tatai-relay-v1 share-id');
export const SHARE_CONTEXT = ascii('tatai-relay-v1 share');
export const HANDSHAKE_CONTEXT = ascii('tatai-relay-v1 handshake');
export const RELAY_AUTH_LABEL = ascii('tatai-relay-v1 relay-auth');

export const PUBLIC_KEY_SIZE = 65;
export const SIGNATURE_SIZE = 64;
export const ID_SIZE = 32;
export const NONCE_SIZE = 32;
export const PAIRING_SECRET_SIZE = 16;
export const PAIRING_ID_SIZE = 16;
export const SHARE_SECRET_SIZE = 16;
export const SHARE_ID_SIZE = 16;
export const MAX_SHARE_PASSCODE_BYTES = 64;
export const SHARE_FLAG_PASSCODE = 0x01;
export const SHARE_FLAG_CHAT = 0x02;
export const KEY_SIZE = 32;
export const IV_SIZE = 12;
export const TAG_SIZE = 16;
export const FINISHED_SIZE = 32;
export const PING_SIZE = 8;
export const RECORD_HEADER_SIZE = 10;

export const PAIRING_TTL_SECONDS = 600;
export const HANDSHAKE_TIMEOUT_SECONDS = 20;
export const CONFIRMATION_TIMEOUT_SECONDS = 120;
export const MAX_CONFIRMATION_TIMEOUT_SECONDS = 3600;
export const VERIFICATION_CODE_DIGITS = 6;
export const VERIFICATION_CODE_SIZE = 8;
export const CLIENT_LINK_PING_SECONDS = 20;
export const AGENT_LINK_PING_SECONDS = 30;
export const MAX_NAME_BYTES = 96;
export const MAX_VERSIONS = 8;
export const MIN_SLUG_BYTES = 2;
export const MAX_SLUG_BYTES = 32;
export const PIN_DIGITS = 6;
export const MAX_PIN_FAILURES = 5;
export const PIN_LOCKOUT_SECONDS = 60;
export const RESERVED_SLUGS = Object.freeze([
  'assets', 'licenses', 'v1', 'pair', 'share', 'tasks', 'api', 'healthz',
  'index.html', 'sha256sums', 'files.json', 'static', 'favicon.ico',
]);

export const MAX_ENVELOPE_SIZE = 16512;
export const MAX_INNER_MESSAGE_SIZE = 16448;
export const MAX_RECORD_PLAINTEXT = 16384;
export const MUX_DATA_OVERHEAD = 6;
export const MAX_DATA_CHUNK = MAX_RECORD_PLAINTEXT - MUX_DATA_OVERHEAD;

export const MAX_RECORDS_PER_DIRECTION = 2 ** 24;
export const MAX_SESSION_SECONDS = 24 * 3600;
export const HEARTBEAT_SECONDS = 20;
export const IDLE_TIMEOUT_SECONDS = 60;
export const MAX_CONCURRENT_STREAMS = 32;
export const MAX_STREAM_ID = 0xffffffff;
export const STREAM_WINDOW = 256 * 1024;
export const CONNECTION_WINDOW = 1024 * 1024;
export const MAX_WINDOW = 0x7fffffff;
export const MAX_PENDING_SEND = 16 * 1024 * 1024;

export const MAX_REQUEST_BODY = 64 * 1024 * 1024;
export const MAX_RESPONSE_BODY = 64 * 1024 * 1024;
export const MAX_PATH_BYTES = 2048;
export const MAX_HEADERS = 8;
export const MAX_HEADER_NAME = 32;
export const MAX_HEADER_VALUE = 512;
export const REQUEST_HEADERS_V1 = Object.freeze(['accept', 'content-type', 'last-event-id']);
export const RESPONSE_HEADERS_V1 = Object.freeze(['cache-control', 'content-length', 'content-type', 'retry-after']);
export const REQUEST_HEADERS_V2 = Object.freeze([...REQUEST_HEADERS_V1, 'accept-encoding', 'if-none-match']);
export const RESPONSE_HEADERS_V2 = Object.freeze([...RESPONSE_HEADERS_V1, 'content-encoding', 'etag']);
export const REQUEST_HEADERS = REQUEST_HEADERS_V1;
export const RESPONSE_HEADERS = RESPONSE_HEADERS_V1;
export const requestHeadersFor = (version) => version >= 2 ? REQUEST_HEADERS_V2 : REQUEST_HEADERS_V1;
export const responseHeadersFor = (version) => version >= 2 ? RESPONSE_HEADERS_V2 : RESPONSE_HEADERS_V1;
export const EVENT_STREAM_TYPE = 'text/event-stream';

export const InnerType = Object.freeze({
  PAIR_HELLO: 0x01, PAIR_REPLY: 0x02, PAIR_AUTH: 0x03, PAIR_DONE: 0x04, PAIR_WAIT: 0x05,
  PIN_HELLO: 0x06, PIN_REPLY: 0x07, PIN_AUTH: 0x08, PIN_DONE: 0x09,
  SHARE_HELLO: 0x0a, SHARE_REPLY: 0x0b, SHARE_AUTH: 0x0c,
  HELLO: 0x10, HELLO_REPLY: 0x11, AUTH: 0x12, RECORD: 0x20, ALERT: 0x7f,
});

export const EnvelopeType = Object.freeze({
  CHALLENGE: 0x01, AGENT_AUTH: 0x02, AGENT_READY: 0x03, AGENT_SLUG: 0x04, AGENT_SLUG_ACK: 0x05,
  CONN_OPEN: 0x10, CONN_READY: 0x11, CONN_CLOSE: 0x12, CONN_CLOSED: 0x13,
  DATA: 0x20, PING: 0x30, PONG: 0x31, ERROR: 0x3f,
  CLIENT_OPEN: 0x40, CLIENT_OPENED: 0x41, CLIENT_DATA: 0x42,
  CLIENT_OPEN_SLUG: 0x43, CLIENT_SLUG_OPENED: 0x44,
  BROKER_CAP: 0x50, BROKER_GRANT: 0x51, BROKER_PUB: 0x52, BROKER_PURGE: 0x53,
  BROKER_DEMAND: 0x54, BROKER_PULL: 0x55, BROKER_PULL_ERR: 0x56,
  CLIENT_BROKER_SUB: 0x58, CLIENT_BROKER_DATA: 0x59, CLIENT_BROKER_SYNC: 0x5a,
});

export const MuxType = Object.freeze({
  ACCEPT: 0x01, CLOSE: 0x02, PING: 0x03, PONG: 0x04, WINDOW: 0x05, CHANNEL_KEY: 0x06,
  REQUEST: 0x10, RESPONSE: 0x11, DATA: 0x12, CANCEL: 0x13,
});

export const FLAG_END_STREAM = 0x01;
export const METHODS = Object.freeze({ GET: 1, HEAD: 2, POST: 3, PUT: 4 });
export const METHOD_NAMES = Object.freeze(Object.fromEntries(Object.entries(METHODS).map(([k, v]) => [v, k])));

export const ErrorCode = Object.freeze({
  OK: 0, SHUTDOWN: 1, REKEY: 2, REPLACED: 3,
  PROTOCOL_ERROR: 10, UNSUPPORTED_VERSION: 11, UNEXPECTED_MESSAGE: 12, MESSAGE_TOO_LARGE: 13,
  DECRYPT_FAILED: 14, REPLAY_OR_REORDER: 15, HANDSHAKE_FAILED: 16, BAD_KEY: 17, FLOW_CONTROL_ERROR: 18,
  TIMEOUT: 19, PAIRING_INVALID: 30, PAIRING_FAILED: 31, DEVICE_LIMIT: 32, DEVICE_NOT_RECOGNIZED: 33,
  REVOKED: 34, PAIRING_REJECTED: 35, PAIRING_UNCONFIRMED: 36, PAIRING_SUPERSEDED: 37,
  PIN_INVALID: 38, PIN_LOCKED: 39,
  AGENT_OFFLINE: 40, AGENT_AUTH_FAILED: 41, RATE_LIMITED: 42, TOO_MANY_CLIENTS: 43,
  QUOTA_EXCEEDED: 44, SLUG_TAKEN: 45, SLUG_NOT_FOUND: 46,
  SHARE_INVALID: 47, SHARE_EXPIRED: 48, SHARE_PASSCODE_REQUIRED: 49,
  CANCELLED: 50, REFUSED_STREAM: 51, INTERNAL_ERROR: 53,
});

export const ERROR_NAMES = Object.freeze(Object.fromEntries(Object.entries(ErrorCode).map(([k, v]) => [v, k.toLowerCase()])));

// Broker v1 payloads are opaque to the relay; authentication and content keys are separate.
export const BROKER_CHANNEL_ID_SIZE = 16;
export const BROKER_TOPIC_ID_SIZE = 16;
export const MAX_BROKER_CHUNK_BYTES = 15360;
export const MAX_BROKER_OBJECT_BYTES = 4 * 1024 * 1024;
export const MAX_BROKER_DEMAND_TOPICS = 512;
export const BrokerKind = Object.freeze({ SNAPSHOT: 1, DELTA: 2, CACHE_OBJ: 3 });
export const BrokerScope = Object.freeze({ OWNER: 1, SHARE: 2 });
export const BrokerSubFlags = Object.freeze({ SUBSCRIBE: 0x01, UNSUBSCRIBE: 0x02, FETCH_ONCE: 0x04 });
export const BrokerGrantFlags = Object.freeze({ READ: 0x01, REVOKE: 0x02 });
export const BrokerStatus = Object.freeze({ UP_TO_DATE: 0, SENT: 200, FORBIDDEN: 403, NOT_FOUND: 404, MISS_TIMEOUT: 503 });
