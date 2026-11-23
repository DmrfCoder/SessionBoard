// Shared strict-CSP DOM builders and formatters for Settings, Health Panel, and Onboarding.
// Zero innerHTML, zero inline style attributes, zero inline event handlers.

export const HOST_ORDER = ['codex', 'claude', 'antigravity', 'trae'];

export const HOST_ENDPOINTS = {
  codex: ['codex_app', 'codex_cli'],
  claude: ['claude_app', 'claude_cli'],
  antigravity: ['antigravity_app', 'antigravity_cli'],
  trae: ['trae'],
};

export const ENDPOINT_HOST = {
  codex_app: 'codex',
  codex_cli: 'codex',
  claude_app: 'claude',
  claude_cli: 'claude',
  antigravity_app: 'antigravity',
  antigravity_cli: 'antigravity',
  trae: 'trae',
};

export const ENDPOINT_ORDER = [
  'codex_app',
  'codex_cli',
  'claude_app',
  'claude_cli',
  'antigravity_app',
  'antigravity_cli',
  'trae',
];

export const HOST_DISPLAY_NAMES = {
  codex: 'Codex',
  claude: 'Claude',
  antigravity: 'Antigravity',
  trae: 'TRAE',
};

export const ENDPOINT_DISPLAY_NAMES = {
  codex_app: 'Codex 桌面端',
  codex_cli: 'Codex CLI',
  claude_app: 'Claude 桌面端（Code）',
  claude_cli: 'Claude Code 命令行',
  antigravity_app: 'Antigravity 桌面端',
  antigravity_cli: 'Antigravity CLI（agy）',
  trae: 'TRAE IDE',
};

export const TIER_LABELS = {
  ask: '每次询问',
  auto_edit: '自动放行编辑',
  turbo: '完全免授权',
  host: '沿用宿主设置',
};

export function tr(i18n, key, vars, fallback) {
  if (i18n && typeof i18n.t === 'function') {
    const res = i18n.t(key, vars, fallback);
    if (res !== undefined && res !== null) return String(res);
  }
  if (fallback !== undefined && fallback !== null) {
    let out = String(fallback);
    if (vars && typeof vars === 'object') {
      for (const [k, v] of Object.entries(vars)) {
        out = out.replaceAll(`{${k}}`, String(v ?? ''));
      }
    }
    return out;
  }
  return key;
}

export function el(doc, tag, opts = {}, ...children) {
  const node = doc.createElement(tag);
  if (opts && typeof opts === 'object') {
    if (opts.className) node.className = opts.className;
    if (opts.id) node.id = opts.id;
    if (opts.type !== undefined) node.type = opts.type;
    if (opts.name !== undefined) node.name = opts.name;
    if (opts.value !== undefined && opts.value !== null) node.value = String(opts.value);
    if (opts.placeholder !== undefined) node.placeholder = String(opts.placeholder);
    if (opts.checked !== undefined) node.checked = Boolean(opts.checked);
    if (opts.disabled !== undefined) node.disabled = Boolean(opts.disabled);
    if (opts.readOnly !== undefined) node.readOnly = Boolean(opts.readOnly);
    if (opts.rows !== undefined) node.rows = opts.rows;
    if (opts.min !== undefined) node.min = String(opts.min);
    if (opts.max !== undefined) node.max = String(opts.max);
    if (opts.step !== undefined) node.step = String(opts.step);
    if (opts.href !== undefined) node.href = opts.href;
    if (opts.target !== undefined) node.target = opts.target;
    if (opts.rel !== undefined) node.rel = opts.rel;
    if (opts.title !== undefined) node.title = opts.title;
    if (opts.text !== undefined && opts.text !== null) node.textContent = String(opts.text);
    if (opts.attrs && typeof opts.attrs === 'object') {
      for (const [k, v] of Object.entries(opts.attrs)) {
        if (v !== undefined && v !== null) node.setAttribute(k, String(v));
      }
    }
    if (opts.dataset && typeof opts.dataset === 'object') {
      for (const [k, v] of Object.entries(opts.dataset)) {
        if (v !== undefined && v !== null) {
          if (node.dataset) node.dataset[k] = String(v);
          node.setAttribute(`data-${k.replace(/[A-Z]/g, (m) => '-' + m.toLowerCase())}`, String(v));
        }
      }
    }
    if (opts.on && typeof opts.on === 'object') {
      for (const [evt, fn] of Object.entries(opts.on)) {
        if (typeof fn === 'function') node.addEventListener(evt, fn);
      }
    }
  }
  for (const child of children) {
    if (child === null || child === undefined || child === false) continue;
    if (typeof child === 'string' || typeof child === 'number') {
      node.append(doc.createTextNode(String(child)));
    } else if (Array.isArray(child)) {
      for (const item of child) {
        if (item !== null && item !== undefined && item !== false) {
          node.append(typeof item === 'string' || typeof item === 'number' ? doc.createTextNode(String(item)) : item);
        }
      }
    } else {
      node.append(child);
    }
  }
  return node;
}

export function clear(node) {
  if (!node) return;
  if (typeof node.replaceChildren === 'function') {
    node.replaceChildren();
    return;
  }
  while (node.firstChild) node.removeChild(node.firstChild);
}

export function badge(doc, text, tone = 'neutral', extraClass = '') {
  const cls = `cn-badge cn-badge-${tone}${extraClass ? ' ' + extraClass : ''}`;
  return el(doc, 'span', {className: cls, text});
}

export function noticeBox(doc, text, tone = 'info', extraChildren = []) {
  return el(
    doc,
    'div',
    {className: `cn-notice cn-notice-${tone}`},
    el(doc, 'div', {className: 'cn-notice-text', text}),
    ...extraChildren,
  );
}

export function formatBytes(bytes) {
  const n = Number(bytes);
  if (!Number.isFinite(n) || n <= 0) return '0 B';
  if (n < 1024) return `${Math.round(n)} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  if (n < 1024 * 1024 * 1024) return `${(n / (1024 * 1024)).toFixed(2)} MB`;
  return `${(n / (1024 * 1024 * 1024)).toFixed(2)} GB`;
}

export function formatTimestamp(ts) {
  const n = Number(ts);
  if (!Number.isFinite(n) || n <= 0) return '—';
  const ms = n > 1e12 ? n : n * 1000;
  try {
    const d = new Date(ms);
    const pad = (v) => String(v).padStart(2, '0');
    return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
  } catch {
    return '—';
  }
}

export function formatCountdown(seconds) {
  const s = Math.max(0, Math.floor(Number(seconds) || 0));
  const mins = Math.floor(s / 60);
  const rem = s % 60;
  return `${mins}:${String(rem).padStart(2, '0')}`;
}

export function errorMessage(res, fallback = '操作失败，请稍后重试') {
  if (!res) return fallback;
  const d = res.data;
  if (d && typeof d === 'object') {
    if (typeof d.message === 'string' && d.message.trim()) return d.message.trim();
    if (typeof d.error === 'string' && d.error.trim()) return d.error.trim();
  }
  if (res.status === 403) return '当前身份无权执行该操作';
  if (res.status === 409) return '当前状态不允许此操作，请刷新后重试';
  return fallback;
}

export async function copyToClipboard(text, customCopy) {
  if (typeof customCopy === 'function') {
    try {
      return Boolean(await customCopy(text));
    } catch {
      return false;
    }
  }
  try {
    if (globalThis.navigator?.clipboard?.writeText) {
      await globalThis.navigator.clipboard.writeText(text);
      return true;
    }
  } catch {
    // ignore
  }
  return false;
}

export function versionStatusMeta(status) {
  if (status === 'supported') return {label: '已验证', tone: 'ok'};
  if (status === 'unverified') return {label: '未验证版本', tone: 'warn'};
  return {label: '未安装', tone: 'muted'};
}

export function formatHostVersions(hostItem) {
  const det = hostItem?.detection || {};
  const parts = [];
  if (det.cli_version) parts.push(`CLI ${det.cli_version}`);
  if (det.app_version) parts.push(`App ${det.app_version}`);
  if (!parts.length && det.version) parts.push(`v${det.version}`);
  const endpoints = det.endpoints || {};
  if (!parts.length) {
    for (const [ep, info] of Object.entries(endpoints)) {
      if (info && info.version) {
        const shortName = ep.endsWith('_cli') ? 'CLI' : ep.endsWith('_app') ? 'App' : ep.toUpperCase();
        parts.push(`${shortName} ${info.version}`);
      }
    }
  }
  return parts.length ? parts.join(' · ') : (hostItem?.installed ? '已发现（未读到版本号）' : '未检测到本机安装');
}

export function formatVerifiedRange(hostItem) {
  const det = hostItem?.detection || {};
  const ranges = [];
  if (det.verified_range) ranges.push(String(det.verified_range));
  const endpoints = det.endpoints || {};
  for (const [ep, info] of Object.entries(endpoints)) {
    if (info && info.verified_range && !ranges.includes(String(info.verified_range))) {
      const label = ep.endsWith('_cli') ? 'CLI' : ep.endsWith('_app') ? 'App' : '';
      ranges.push(label ? `${label} ${info.verified_range}` : String(info.verified_range));
    }
  }
  return ranges.join(' / ');
}
