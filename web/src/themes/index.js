import { DEFAULT_THEME_ID, THEME_STORAGE_KEY, getTheme, listThemes, normalizeThemeId } from './registry.js';

export { DEFAULT_THEME_ID, THEME_STORAGE_KEY, THEMES, listThemes, getTheme, normalizeThemeId } from './registry.js';

export function createThemeManager({
  document: doc = globalThis.document,
  window: win = globalThis,
  storage = null,
} = {}) {
  const listeners = new Set();
  let decorations;
  let disposed = false;

  function initialThemeId() {
    const search = win.location?.search;
    if (search) {
      const params = typeof URLSearchParams === 'function'
        ? new URLSearchParams(search)
        : (typeof URL === 'function' ? new URL('/' + search, 'https://t.invalid/').searchParams : null);
      for (const name of ['theme', 'skin']) {
        for (const id of params?.getAll(name) ?? []) {
          if (getTheme(id)) return id;
        }
      }
    }
    try {
      return normalizeThemeId((storage ?? win.localStorage)?.getItem(THEME_STORAGE_KEY));
    } catch {
      return DEFAULT_THEME_ID;
    }
  }

  let currentId = initialThemeId();

  function mountDecorations() {
    decorations = getTheme(currentId).createDecorations({ document: doc, window: win });
    decorations.mount();
  }

  function clearDecorations() {
    doc?.removeEventListener?.('DOMContentLoaded', mountDecorations);
    decorations?.dispose();
    decorations = undefined;
  }

  function scheduleDecorations() {
    if (!doc?.documentElement || !getTheme(currentId).createDecorations) return;
    if (doc.readyState === 'loading') {
      doc.addEventListener?.('DOMContentLoaded', mountDecorations, { once: true });
    } else {
      mountDecorations();
    }
  }

  if (doc?.documentElement) doc.documentElement.dataset.theme = currentId;
  scheduleDecorations();

  return {
    list: listThemes,
    current: () => currentId,
    get: () => getTheme(currentId),
    set(id, { persist = true } = {}) {
      if (disposed) return currentId;
      const nextId = normalizeThemeId(id);
      const changed = nextId !== currentId;
      if (changed) {
        clearDecorations();
        currentId = nextId;
        if (doc?.documentElement) doc.documentElement.dataset.theme = currentId;
      }
      if (persist) {
        try {
          (storage ?? win.localStorage)?.setItem(THEME_STORAGE_KEY, currentId);
        } catch {
          // The active theme still works when browser storage is unavailable.
        }
      }
      if (changed) {
        scheduleDecorations();
        const theme = getTheme(nextId);
        for (const listener of listeners) {
          try { listener(nextId, theme); } catch {}
        }
      }
      return currentId;
    },
    subscribe(listener) {
      if (disposed || typeof listener !== 'function') return () => {};
      listeners.add(listener);
      return () => listeners.delete(listener);
    },
    dispose() {
      if (disposed) return;
      disposed = true;
      clearDecorations();
      listeners.clear();
    },
  };
}
