// Immutable video bytes live separately from image/draft caches. Metadata-only LRU scans
// avoid deserializing large video buffers on mobile WebViews.
const VIDEO_PATH = /^\/api\/sessions\/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\/uploads\/[A-Za-z0-9_-]{24}\.(?:mp4|mov|webm|m4v)$/;
export function isPersistableVideoPath(path) {
  return typeof path === 'string' && VIDEO_PATH.test(path);
}

export function createIdbVideoStore({indexedDB = globalThis.indexedDB,
  dbName = 'session-board-videos', maxEntries = 12, maxBytes = 96 * 1024 * 1024,
  maxItemBytes = 64 * 1024 * 1024, now = () => Date.now()} = {}) {
  if (typeof indexedDB?.open !== 'function') return null;
  let opening;
  const open = () => {
    if (!opening) {
      opening = new Promise((resolve, reject) => {
        const req = indexedDB.open(dbName, 1);
        req.onupgradeneeded = () => {
          for (const name of ['meta', 'blobs']) {
            if (!req.result.objectStoreNames.contains(name)) req.result.createObjectStore(name);
          }
        };
        req.onerror = () => reject(req.error);
        req.onblocked = () => reject(new Error('IndexedDB blocked'));
        req.onsuccess = () => {
          const db = req.result;
          db.onversionchange = () => { db.close(); opening = null; };
          resolve(db);
        };
      }).catch(err => { opening = null; throw err; });
    }
    return opening;
  };
  const run = async (stores, mode, work) => {
    const db = await open();
    return new Promise((resolve, reject) => {
      const tx = db.transaction(stores, mode);
      let result;
      tx.oncomplete = () => resolve(result);
      tx.onerror = () => reject(tx.error);
      tx.onabort = () => reject(tx.error || new Error('IndexedDB aborted'));
      try { work(tx, value => { result = value; }); }
      catch (err) { try { tx.abort(); } catch {} reject(err); }
    });
  };
  const scan = (tx, done) => {
    const seen = [], req = tx.objectStore('meta').openCursor();
    req.onsuccess = () => {
      const cursor = req.result;
      if (!cursor) { done(seen.sort((a, b) => a.lastUsedAt - b.lastUsedAt)); return; }
      seen.push({key: cursor.key, size: Number(cursor.value?.size) || 0,
        lastUsedAt: Number(cursor.value?.lastUsedAt) || 0});
      cursor.continue();
    };
  };
  const remove = (tx, key) => {
    tx.objectStore('meta').delete(key);
    tx.objectStore('blobs').delete(key);
  };
  return {
    async get(path) {
      if (!isPersistableVideoPath(path)) return null;
      try {
        const record = await run(['meta', 'blobs'], 'readonly', (tx, done) => {
          const record = {};
          for (const name of ['meta', 'blobs']) {
            const req = tx.objectStore(name).get(path);
            req.onsuccess = () => { record[name] = req.result; done(record); };
          }
        });
        const raw = record?.blobs, meta = record?.meta;
        const isBuffer = Object.prototype.toString.call(raw) === '[object ArrayBuffer]';
        const size = isBuffer || ArrayBuffer.isView(raw) ? raw.byteLength : 0;
        if (!meta || !size || size !== meta.size || size > maxItemBytes || size > maxBytes) return null;
        const blob = new Blob([raw], {type: meta.type || 'video/mp4'});
        // Re-read inside the write transaction so a concurrent eviction cannot resurrect metadata.
        await run(['meta'], 'readwrite', tx => {
          const store = tx.objectStore('meta'), req = store.get(path);
          req.onsuccess = () => { if (req.result) store.put({...req.result, lastUsedAt: now()}, path); };
        }).catch(() => {});
        return blob;
      } catch { return null; }
    },
    async put(path, blob) {
      if (!isPersistableVideoPath(path) || typeof Blob !== 'function' || !(blob instanceof Blob)
        || blob.size <= 0 || blob.size > maxItemBytes || blob.size > maxBytes || maxEntries < 1) return;
      try {
        const bytes = new Uint8Array(await blob.arrayBuffer());
        const write = () => run(['meta', 'blobs'], 'readwrite', tx => {
          tx.objectStore('blobs').put(bytes, path);
          tx.objectStore('meta').put({size: bytes.byteLength, type: blob.type, lastUsedAt: now()}, path);
          scan(tx, seen => {
            let count = seen.length, total = seen.reduce((sum, item) => sum + item.size, 0);
            for (const item of seen) {
              if (count <= maxEntries && total <= maxBytes) break;
              if (item.key === path) continue;
              remove(tx, item.key); count--; total -= item.size;
            }
          });
        });
        try { await write(); } catch (err) {
          if (err?.name !== 'QuotaExceededError') return;
          await run(['meta', 'blobs'], 'readwrite', tx => scan(tx, seen => {
            let freed = 0;
            for (const item of seen) {
              if (item.key === path) continue;
              remove(tx, item.key); freed += item.size;
              if (freed >= bytes.byteLength) break;
            }
          }));
          await write(); // At most one retry; private-mode/quota failures stay invisible to playback.
        }
      } catch {}
    },
    async delete(path) {
      if (!isPersistableVideoPath(path)) return;
      try { await run(['meta', 'blobs'], 'readwrite', tx => remove(tx, path)); } catch {}
    },
  };
}
