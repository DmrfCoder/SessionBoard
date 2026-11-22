// Injectable storage for pairing records. A record is
//   { agentId: base64url, agentPublic: Uint8Array, agentName, deviceId: base64url, devicePublic: Uint8Array,
//     devicePrivateKey: CryptoKey (non-extractable ECDSA), pairedAt: ms }
// One record per paired computer; each pairing generates its own device key (see the specification).

function copy(record) {
  return {
    ...record,
    agentPublic: new Uint8Array(record.agentPublic),
    devicePublic: new Uint8Array(record.devicePublic),
  };
}

// In-memory store for tests and for browsers without IndexedDB (pairing then lasts only for the page).
export class MemoryKeyStore {
  #records = new Map();

  async get(agentId) {
    const record = this.#records.get(agentId);
    return record ? copy(record) : null;
  }

  async put(record) {
    if (!record?.agentId || !(record.devicePrivateKey instanceof CryptoKey)) throw new TypeError('invalid pairing record');
    this.#records.set(record.agentId, copy(record));
  }

  async delete(agentId) {
    return this.#records.delete(agentId);
  }

  async list() {
    return [...this.#records.values()].map(copy);
  }
}

const STORE = 'pairings';

function promisify(request) {
  return new Promise((resolve, reject) => {
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(request.error);
  });
}

// IndexedDB store. CryptoKey objects are structured-cloneable, so the non-extractable private key is stored
// as an opaque handle: script can use it to sign but can never read the key bytes. Records are fetched only
// by primary key (no indexes), avoiding a known WebKit problem with CryptoKey values inside indexed records.
export class IndexedDBKeyStore {
  #name;
  #factory;
  #db = null;

  constructor({ name = 'tatai-relay', indexedDB = globalThis.indexedDB } = {}) {
    if (!indexedDB) throw new TypeError('IndexedDB unavailable');
    this.#name = name;
    this.#factory = indexedDB;
  }

  async #open() {
    if (this.#db) return this.#db;
    const request = this.#factory.open(this.#name, 1);
    request.onupgradeneeded = () => {
      if (!request.result.objectStoreNames.contains(STORE)) request.result.createObjectStore(STORE, { keyPath: 'agentId' });
    };
    this.#db = await promisify(request);
    this.#db.onversionchange = () => {
      this.#db?.close();
      this.#db = null;
    };
    return this.#db;
  }

  async #run(mode, action) {
    const db = await this.#open();
    const tx = db.transaction(STORE, mode);
    const result = await promisify(action(tx.objectStore(STORE)));
    await new Promise((resolve, reject) => {
      tx.oncomplete = resolve;
      tx.onerror = () => reject(tx.error);
      tx.onabort = () => reject(tx.error);
    });
    return result;
  }

  async get(agentId) {
    return (await this.#run('readonly', (store) => store.get(agentId))) ?? null;
  }

  async put(record) {
    if (!record?.agentId || !(record.devicePrivateKey instanceof CryptoKey)) throw new TypeError('invalid pairing record');
    await this.#run('readwrite', (store) => store.put(record));
  }

  async delete(agentId) {
    await this.#run('readwrite', (store) => store.delete(agentId));
    return true;
  }

  async list() {
    return this.#run('readonly', (store) => store.getAll());
  }
}

// Ask the browser not to evict this origin's storage. Safari grants it mainly to Home Screen web apps;
// Chromium grants it on engagement heuristics. Returns false when unsupported or refused.
export async function requestPersistentStorage() {
  try {
    return Boolean(await globalThis.navigator?.storage?.persist?.());
  } catch {
    return false;
  }
}
