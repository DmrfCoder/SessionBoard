// Custom URL slug + 6-digit PIN unlock logic (no DOM).
// Verifies the 6-digit PIN via SPAKE2, registers a persistent non-extractable WebCrypto device key in
// IndexedDB, and hands back the stored record so future visits skip the PIN prompt completely.

import { ErrorCode } from '../relay/constants.js';
import { normalizeSlug } from '../relay/envelope.js';
import { RelayProtocolError } from '../relay/errors.js';
import { requestPersistentStorage } from '../relay/keystore.js';
import { validatePin } from '../relay/spake2.js';
import { COPY } from './copy.js';
import { LinkUnreachable } from './link.js';
import { cleanDeviceName } from './pairing.js';

// Accept either a bare slug ("xue") or a full URL ("https://jofun.net/tower/xue") pasted by the user.
export function parseSlugInput(input, shellBase = '') {
  if (typeof input !== 'string') return null;
  let raw = input.trim();
  if (!raw) return null;
  if (/^https?:\/\//i.test(raw)) {
    try {
      const u = new URL(raw);
      raw = u.pathname;
    } catch {
      return null;
    }
  }
  if (shellBase && raw.startsWith(shellBase + '/')) {
    raw = raw.slice(shellBase.length + 1);
  }
  raw = raw.replace(/^\/+|\/+$/g, '');
  if (raw.includes('/')) raw = raw.split('/')[0];
  try {
    return normalizeSlug(raw);
  } catch {
    return null;
  }
}

export function pinErrorMessage(error) {
  if (error instanceof LinkUnreachable) return COPY.pin.errors.unreachable;
  if (error?.storageFailure) return COPY.pin.errors.storage;
  if (!(error instanceof RelayProtocolError)) return COPY.pin.errors.failed;
  switch (error.code) {
    case ErrorCode.PIN_INVALID: return COPY.pin.errors.pin_invalid;
    case ErrorCode.PIN_LOCKED: return COPY.pin.errors.pin_locked;
    case ErrorCode.SLUG_NOT_FOUND: return COPY.pin.errors.slug_not_found;
    case ErrorCode.AGENT_OFFLINE: return COPY.pin.errors.agent_offline;
    case ErrorCode.RATE_LIMITED:
    case ErrorCode.TOO_MANY_CLIENTS: return COPY.pin.errors.busy;
    case ErrorCode.TIMEOUT: return COPY.pin.errors.timeout;
    default: return COPY.pin.errors.failed;
  }
}

function markingStore(store) {
  return {
    get: (id) => store.get(id),
    list: () => store.list(),
    delete: (id) => store.delete(id),
    async put(record) {
      try {
        return await store.put(record);
      } catch (err) {
        const marked = err instanceof Error ? err : new Error(String(err));
        marked.storageFailure = true;
        throw marked;
      }
    },
  };
}

export async function unlockDeviceWithPin({
  slug,
  pin,
  expectedAgentId = '',
  deviceName,
  openLink,
  store,
  shellBase = '',
  persist = requestPersistentStorage,
}) {
  const parsedSlug = parseSlugInput(slug, shellBase);
  if (!parsedSlug) {
    const e = new TypeError(COPY.pin.slugInvalid);
    e.userMessage = COPY.pin.slugInvalid;
    throw e;
  }
  let validPin;
  try {
    validPin = validatePin(pin);
  } catch {
    const e = new TypeError(COPY.pin.pinInvalidFormat);
    e.userMessage = COPY.pin.pinInvalidFormat;
    throw e;
  }
  const cleanName = cleanDeviceName(deviceName) || '远程浏览器';
  const wrappedStore = markingStore(store);
  const { client } = await openLink({ store: wrappedStore });
  try {
    const record = await client.unlockWithPin(parsedSlug, validPin, cleanName, {expectedAgentId});
    await persist().catch(() => false);
    return record;
  } finally {
    client.close(ErrorCode.OK).catch(() => {});
  }
}
