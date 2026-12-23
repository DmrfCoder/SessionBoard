import {el} from './settings/dom.js';

export const MAX_QUICK_LINKS = 12;
const SPACE = /[\p{White_Space}\x1c-\x1f]+/gu;
const INVALID_URL_CHAR = /[\p{White_Space}\p{Surrogate}\x00-\x1f\x7f]/u;

export function quickLinkLabel(raw) {
  if (typeof raw !== 'string') return '';
  const label = raw.replace(SPACE, ' ').replace(/^ | $/g, '');
  return [...label].length <= 32 && !/\p{Surrogate}/u.test(label) ? label : '';
}

export function quickLinkUrl(raw) {
  if (typeof raw !== 'string' || [...raw].length > 2048 || INVALID_URL_CHAR.test(raw)
      || !/^https?:\/\/[^/?#]+/i.test(raw)) return '';
  try {
    const url = new URL(raw);
    return url.host && (url.protocol === 'https:' || url.protocol === 'http:') ? raw : '';
  } catch {
    return '';
  }
}

function externalIcon(doc) {
  const ns = 'http://www.w3.org/2000/svg';
  const icon = doc.createElementNS(ns, 'svg');
  for (const [key, value] of Object.entries({
    viewBox: '0 0 16 16', fill: 'none', stroke: 'currentColor', 'stroke-width': '1.4',
    'stroke-linecap': 'round', 'stroke-linejoin': 'round', 'aria-hidden': 'true',
  })) icon.setAttribute(key, value);
  const path = doc.createElementNS(ns, 'path');
  path.setAttribute('d', 'M9 3h4v4m0-4L7 9m0-5H4a1 1 0 0 0-1 1v7a1 1 0 0 0 1 1h7a1 1 0 0 0 1-1V9');
  icon.append(path);
  return icon;
}

export function createQuickLinks({document: doc, isGuest}) {
  let version = -1;

  function update(prefs) {
    const bar = doc.getElementById('quick-links-bar');
    if (!bar) return;
    if (isGuest() || doc.documentElement?.classList?.contains('tatai-share-guest')
        || !Array.isArray(prefs?.quick_links)) {
      version = -1;
      bar.hidden = true;
      bar.replaceChildren();
      return;
    }
    const nextVersion = Number(prefs.quick_links_updated_at) || 0;
    if (nextVersion <= version) return;
    version = nextVersion;
    const anchors = [];
    for (const link of prefs.quick_links.slice(0, MAX_QUICK_LINKS)) {
      const label = quickLinkLabel(link?.label);
      const href = quickLinkUrl(link?.url);
      if (!label || !href) continue;
      anchors.push(el(doc, 'a', {
        className: 'quick-link-pill', href, target: '_blank', rel: 'noopener noreferrer', title: label,
      }, el(doc, 'span', {text: label}), externalIcon(doc)));
    }
    bar.replaceChildren(...anchors);
    bar.hidden = !anchors.length;
  }

  return {update};
}
