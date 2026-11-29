// Pairing records of this browser (one per paired computer, in the key store of web/src/relay/keystore.js)
// and which computer the board shows. The choice is remembered in localStorage; it is not a secret.

const ACTIVE_KEY = 'tatai.relay.activeAgent';
const SLUG_MAP_KEY = 'tatai.relay.slugMap';

// Why a stored record cannot be used: null when it is fine, 'unpaired' when there is none, 'keyLost' when
// the private key handle did not survive (cleared or corrupted storage, the WebKit IndexedDB problems noted
// in the specification 17.1) or the record is damaged.
export function recordProblem(record) {
  if (!record) return 'unpaired';
  const key = record.devicePrivateKey;
  const isKey = typeof CryptoKey === 'function' ? key instanceof CryptoKey : Boolean(key && key.type);
  if (!isKey || key.type !== 'private' || !key.usages?.includes('sign')) return 'keyLost';
  const fine = (bytes) => bytes instanceof Uint8Array && bytes.length === 65 && bytes[0] === 4;
  if (!fine(record.agentPublic) || !fine(record.devicePublic) || typeof record.agentId !== 'string') return 'keyLost';
  return null;
}

// Most recently paired first.
export async function listRecords(store) {
  const records = await store.list();
  return [...records].sort((a, b) => (b.pairedAt ?? 0) - (a.pairedAt ?? 0));
}

export function rememberActive(agentId, storage = globalThis.localStorage) {
  try { storage?.setItem(ACTIVE_KEY, agentId); } catch { /* private mode */ }
}

export function forgetActive(storage = globalThis.localStorage) {
  try { storage?.removeItem(ACTIVE_KEY); } catch { /* private mode */ }
}

export function rememberSlugMap(records, storage = globalThis.localStorage) {
  if (!storage || !Array.isArray(records)) return;
  try {
    const map = {};
    for (const r of records) {
      if (r && typeof r.slug === 'string' && r.slug && typeof r.agentId === 'string' && r.agentId) {
        map[r.slug.toLowerCase()] = r.agentId;
      }
    }
    storage.setItem(SLUG_MAP_KEY, JSON.stringify(map));
  } catch { /* private mode */ }
}

export function lookupRememberedAgentId(slug = '', storage = globalThis.localStorage) {
  if (!storage) return null;
  try {
    const cleanSlug = String(slug || '').trim().toLowerCase();
    if (cleanSlug) {
      const raw = storage.getItem(SLUG_MAP_KEY);
      if (raw) {
        const parsed = JSON.parse(raw);
        if (parsed && typeof parsed === 'object' && typeof parsed[cleanSlug] === 'string' && parsed[cleanSlug]) {
          return parsed[cleanSlug];
        }
      }
      return null;
    }
    return storage.getItem(ACTIVE_KEY) ?? null;
  } catch {
    return null;
  }
}

// The computer to show: the remembered one if it is still paired, else the most recently paired.
export function chooseActive(records, storage = globalThis.localStorage) {
  let remembered = null;
  try { remembered = storage?.getItem(ACTIVE_KEY) ?? null; } catch { /* private mode */ }
  return records.find((r) => r.agentId === remembered) ?? records[0] ?? null;
}
