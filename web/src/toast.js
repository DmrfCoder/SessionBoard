const MAX_VISIBLE = 3;
const TOAST_DURATION = 5000;

export function createToast({document: doc = globalThis.document} = {}) {
  const visible = new Map();
  let stack = null;
  let disposed = false;

  function mount() {
    const host = doc?.body || doc?.documentElement;
    if (stack || !host) return;
    stack = doc.createElement('div');
    stack.className = 'tatai-toast-stack';
    stack.setAttribute('role', 'status');
    stack.setAttribute('aria-live', 'polite');
    stack.setAttribute('aria-atomic', 'false');
    stack.setAttribute('aria-relevant', 'additions');
    host.append(stack);
  }

  mount();

  function remove(key) {
    const item = visible.get(key);
    if (!item) return;
    clearTimeout(item.timer);
    item.node.remove();
    visible.delete(key);
  }

  function show(message, tone = 'info') {
    if (disposed) return;
    const label = String(message ?? '').trim();
    if (!label) return;
    mount();
    if (!stack) return;
    const kind = tone === 'ok' ? 'success' : ['error', 'success', 'info'].includes(tone) ? tone : 'info';
    const key = JSON.stringify([kind, label]);
    let item = visible.get(key);
    if (item) {
      clearTimeout(item.timer);
      visible.delete(key);
    } else {
      if (visible.size >= MAX_VISIBLE) remove(visible.keys().next().value);
      const node = doc.createElement('div');
      node.className = 'tatai-toast is-' + kind;
      node.textContent = label;
      stack.append(node);
      item = {node};
    }
    item.timer = setTimeout(() => remove(key), TOAST_DURATION);
    visible.set(key, item);
  }

  function dispose() {
    disposed = true;
    for (const key of visible.keys()) remove(key);
    stack?.remove();
    stack = null;
  }

  return {
    show,
    success: message => show(message, 'success'),
    error: message => show(message, 'error'),
    info: message => show(message, 'info'),
    dispose,
  };
}
