// Pure multi-computer tab ordering & persistence helpers (zero network or socket imports).

export const ORDER_STORAGE_KEY = 'tatai.computer.order.v1';
const MAX_ORDER_ITEMS = 32;
const VALID_ID_RE = /^[A-Za-z0-9._-]{1,64}$/;

export function normalizeOrderList(raw) {
  if (!Array.isArray(raw)) return [];
  const out = [];
  const seen = new Set();
  for (const item of raw) {
    if (typeof item !== 'string') continue;
    const id = item.trim();
    if (!id || !VALID_ID_RE.test(id) || seen.has(id)) continue;
    seen.add(id);
    out.push(id);
    if (out.length >= MAX_ORDER_ITEMS) break;
  }
  return out;
}

export function readSavedOrder(storage) {
  try {
    const raw = storage?.getItem?.(ORDER_STORAGE_KEY);
    if (!raw) return {order: [], updatedAt: 0};
    const parsed = JSON.parse(raw);
    if (!parsed || typeof parsed !== 'object') return {order: [], updatedAt: 0};
    const order = normalizeOrderList(parsed.order);
    const ts = Number(parsed.updatedAt);
    return {order, updatedAt: Number.isFinite(ts) && ts > 0 ? Math.floor(ts) : 0};
  } catch {
    return {order: [], updatedAt: 0};
  }
}

export function writeSavedOrder(storage, order, updatedAt = Date.now()) {
  try {
    const clean = normalizeOrderList(order);
    const ts = Number.isFinite(Number(updatedAt)) && Number(updatedAt) > 0 ? Math.floor(Number(updatedAt)) : Date.now();
    storage?.setItem?.(ORDER_STORAGE_KEY, JSON.stringify({order: clean, updatedAt: ts}));
  } catch {}
}

export function ordersEqual(a, b) {
  if (!Array.isArray(a) || !Array.isArray(b) || a.length !== b.length) return false;
  for (let i = 0; i < a.length; i++) {
    if (a[i] !== b[i]) return false;
  }
  return true;
}

export function applyComputerOrder(items, savedOrder, getKey) {
  const list = Array.isArray(items) ? [...items] : [];
  const cleanOrder = normalizeOrderList(savedOrder);
  if (!cleanOrder.length || list.length <= 1) return list;
  const rank = new Map();
  cleanOrder.forEach((id, idx) => rank.set(id, idx));
  return list
    .map((item, idx) => {
      const key = typeof getKey === 'function' ? getKey(item) : item?.id;
      const altKey = item?.id;
      const pos = rank.has(key) ? rank.get(key) : (rank.has(altKey) ? rank.get(altKey) : Number.MAX_SAFE_INTEGER);
      return {item, idx, pos};
    })
    .sort((a, b) => (a.pos !== b.pos ? a.pos - b.pos : a.idx - b.idx))
    .map((entry) => entry.item);
}
