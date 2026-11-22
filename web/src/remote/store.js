// The shell's key store: IndexedDB (web/src/relay/keystore.js) when this browser can open it, otherwise
// memory -- pairing then lasts only as long as the page (iOS Lockdown Mode disables IndexedDB; some private
// modes refuse it). Which one is decided once, by ready(); `persistent` tells the page which it got.

import { IndexedDBKeyStore, MemoryKeyStore } from '../relay/keystore.js';

export class ShellKeyStore {
  #store = null; #ready = null; #factory;

  constructor({indexedDB = globalThis.indexedDB} = {}) {
    this.#factory = indexedDB;
    this.persistent = false;
  }

  ready() {
    this.#ready ??= (async () => {
      try {
        const store = new IndexedDBKeyStore({indexedDB: this.#factory});
        await store.list();
        this.#store = store;
        this.persistent = true;
      } catch {
        this.#store = new MemoryKeyStore();
        this.persistent = false;
      }
    })();
    return this.#ready;
  }

  async get(agentId) { await this.ready(); return this.#store.get(agentId); }
  async put(record) { await this.ready(); return this.#store.put(record); }
  async delete(agentId) { await this.ready(); return this.#store.delete(agentId); }
  async list() { await this.ready(); return this.#store.list(); }
}
