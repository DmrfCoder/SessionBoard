// Broker v1: standard WebCrypto, with bounded streaming gzip and no plaintext on the relay.
import { BrokerKind, ErrorCode, MAX_BROKER_CHUNK_BYTES, MAX_BROKER_OBJECT_BYTES } from './constants.js';
import { concat, toBytes, u8, u64 } from './bytes.js';
import { aesGcmOpen, aesGcmSeal, constantTimeEqual, hmacSha256, importAesKey, randomBytes, sha256 } from './crypto.js';
import { RelayProtocolError } from './errors.js';

const MAX_BROKER_PLAINTEXT_BYTES = 32 * 1024 * 1024;
const utf8 = (text) => new TextEncoder().encode(text);
const invalid = (detail) => new RelayProtocolError(ErrorCode.PROTOCOL_ERROR, detail);
const tooLarge = () => new RelayProtocolError(ErrorCode.MESSAGE_TOO_LARGE, 'broker object too large');
const fixed = (value, size) => {
  const bytes = toBytes(value);
  if (bytes.length !== size) throw invalid('invalid broker identifier or key');
  return bytes;
};
const checked64 = (value) => {
  if (typeof value !== 'bigint' && !Number.isSafeInteger(value)) throw invalid('unsafe broker sequence');
  return u64(value);
};
export async function ownerChannelId(agentId) {
  return (await sha256(concat(utf8('tatai-broker-v1:owner:'), fixed(agentId, 32)))).slice(0, 16);
}
export async function shareChannelId(agentId, shareIdBytes) {
  return (await sha256(concat(utf8('tatai-broker-v1:share:'), fixed(agentId, 32), fixed(shareIdBytes, 16)))).slice(0, 16);
}
export async function topicIdFor(channelKey, topicName) {
  if (typeof topicName !== 'string') throw invalid('invalid topic name');
  return (await hmacSha256(fixed(channelKey, 32), concat(utf8('tatai-broker-v1:topic:'), utf8(topicName)))).slice(0, 16);
}
export function brokerAad(agentId, channelId, topicId, keyEpoch, seq, kind) {
  if (!Object.values(BrokerKind).includes(kind)) throw invalid('invalid broker kind');
  return concat(utf8('tatai-broker-v1\x00'), fixed(agentId, 32), fixed(channelId, 16), fixed(topicId, 16),
    checked64(keyEpoch), checked64(seq), u8(kind));
}

async function transformBounded(bytes, stream, limit = MAX_BROKER_OBJECT_BYTES) {
  const reader = new Blob([bytes]).stream().pipeThrough(stream).getReader();
  const chunks = [];
  let size = 0;
  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      size += value.length;
      if (size > limit) throw tooLarge();
      chunks.push(value);
    }
  } catch (err) {
    await reader.cancel().catch(() => {});
    throw err;
  } finally { reader.releaseLock(); }
  return concat(...chunks);
}

// Metadata is positional to match the binary codec; options never change the authenticated fields.
export async function sealBrokerBlob(channelKey, agentId, channelId, topicId, keyEpoch, seq, kind, bodyBytes, { compress = false } = {}) {
  const keyBytes = fixed(channelKey, 32);
  const body = toBytes(bodyBytes);
  if (body.length > MAX_BROKER_PLAINTEXT_BYTES) throw tooLarge();
  const aad = brokerAad(agentId, channelId, topicId, keyEpoch, seq, kind);
  let encoded = body, compFlag = 0;
  if (compress) {
    if (typeof CompressionStream !== 'function') throw invalid('gzip compression unavailable');
    encoded = await transformBounded(body, new CompressionStream('gzip'));
    compFlag = 1;
  }
  if (encoded.length + 29 > MAX_BROKER_OBJECT_BYTES) throw tooLarge();
  const nonce = randomBytes(12);
  return concat(nonce, await aesGcmSeal(await importAesKey(keyBytes), nonce, concat(u8(compFlag), encoded), aad));
}
export async function openBrokerBlob(channelKey, agentId, channelId, topicId, keyEpoch, seq, kind, blob) {
  const keyBytes = fixed(channelKey, 32);
  const bytes = toBytes(blob);
  if (bytes.length > MAX_BROKER_OBJECT_BYTES) throw tooLarge();
  if (bytes.length < 29) throw invalid('truncated broker blob');
  const aad = brokerAad(agentId, channelId, topicId, keyEpoch, seq, kind);
  const plain = await aesGcmOpen(await importAesKey(keyBytes), bytes.subarray(0, 12), bytes.subarray(12), aad, ErrorCode.DECRYPT_FAILED);
  if (plain[0] === 0) return plain.slice(1);
  if (plain[0] !== 1) throw invalid('unknown broker compression');
  if (typeof DecompressionStream !== 'function') throw invalid('gzip decompression unavailable');
  return transformBounded(plain.subarray(1), new DecompressionStream('gzip'), MAX_BROKER_PLAINTEXT_BYTES);
}
export function splitBrokerChunks(blob) {
  const bytes = toBytes(blob);
  if (bytes.length > MAX_BROKER_OBJECT_BYTES) throw tooLarge();
  const chunkCnt = Math.max(1, Math.ceil(bytes.length / MAX_BROKER_CHUNK_BYTES));
  return Array.from({ length: chunkCnt }, (_, chunkIdx) => ({ chunkIdx, chunkCnt,
    payload: bytes.slice(chunkIdx * MAX_BROKER_CHUNK_BYTES, (chunkIdx + 1) * MAX_BROKER_CHUNK_BYTES) }));
}
export function reassembleBrokerChunks(chunks) {
  const list = Array.from(chunks);
  if (!list.length) throw invalid('missing broker chunks');
  const count = list[0].chunkCnt;
  if (!Number.isInteger(count) || count < 1 || count > 65535 || list.length !== count) throw invalid('incomplete broker chunks');
  const ordered = new Array(count);
  let size = 0;
  for (const chunk of list) {
    for (const field of ['seq', 'keyEpoch', 'kind']) {
      if (list[0][field] !== undefined && chunk[field] !== list[0][field]) throw invalid('mixed broker objects');
    }
    for (const field of ['channelId', 'topicId']) {
      if (list[0][field] !== undefined && !constantTimeEqual(chunk[field], list[0][field])) throw invalid('mixed broker objects');
    }
    const { chunkIdx, chunkCnt } = chunk;
    const payload = toBytes(chunk.payload);
    if (chunkCnt !== count || !Number.isInteger(chunkIdx) || chunkIdx < 0 || chunkIdx >= count || ordered[chunkIdx]) throw invalid('invalid or duplicate broker chunk');
    if (payload.length > MAX_BROKER_CHUNK_BYTES) throw tooLarge();
    size += payload.length;
    if (size > MAX_BROKER_OBJECT_BYTES) throw tooLarge();
    ordered[chunkIdx] = payload;
  }
  return concat(...ordered);
}
