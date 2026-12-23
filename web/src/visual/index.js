import { classifyVisualCodeBlock, closeUnclosedVisualFences } from './detect.js';
import { pageBase } from '../net/direct.js';

export { classifyVisualCodeBlock, closeUnclosedVisualFences };

const MIN_HEIGHT = 220;
const MAX_HEIGHT = 720;
const SANDBOX_PATH = /^\/(?:[^?#]*\/)?visual-sandbox(?:-[0-9a-f]{16})?\.html$/;
const HASHED_SANDBOX_SUFFIX = /visual-sandbox-[0-9a-f]{16}\.html$/;
const INVALID_SANDBOX_PATH = /\/\/|[\\\u0000-\u0020\u007f]|%(?:2f|5c|(?![0-9a-f]{2}))/i;
// The response and iframe supply sandboxing and ancestor checks. Browsers ignore those directives in meta.
const VISUAL_META_CSP = [
  "default-src 'none'", "script-src 'unsafe-inline'", "style-src 'unsafe-inline'", 'img-src data: blob:', 'font-src data:',
  "connect-src 'none'", "frame-src 'none'", "child-src 'none'", "object-src 'none'", "media-src 'none'",
  "form-action 'none'", "base-uri 'none'",
].join('; ');

function visualFrameBridge(id, mode, minHeight, maxHeight, reportInitialHeight) {
  const send = window.parent.postMessage.bind(window.parent);
  if (mode === 'lightbox') {
    window.addEventListener('keydown', event => {
      if (event.isTrusted && event.key === 'Escape') send({ type: 'tower-visual-escape', id }, '*');
    }, true);
    return;
  }

  let queued = false;
  let locked = false;
  let width = window.innerWidth;
  let lastSent = minHeight;
  let previousReport;
  const visited = new Set();

  function resetCycle() {
    locked = false;
    previousReport = undefined;
    visited.clear();
    visited.add(lastSent);
  }
  resetCycle();

  function measure() {
    queued = false;
    const body = document.body;
    if (!body || !window.innerWidth) return;
    if (width !== window.innerWidth) {
      width = window.innerWidth;
      resetCycle();
    }
    if (locked) return;

    const viewport = window.innerHeight;
    const rect = body.getBoundingClientRect();
    const margin = parseFloat(window.getComputedStyle(body).marginBottom) || 0;
    const bodyHeight = rect.top + window.scrollY + Math.max(rect.height, body.scrollHeight) + margin;
    const rootHeight = document.documentElement.scrollHeight;
    const rawHeight = Math.ceil(Math.max(bodyHeight, rootHeight > viewport ? rootHeight : 0));
    const height = Math.min(maxHeight, Math.max(minHeight, rawHeight));
    if (height === lastSent) {
      // A remounted host may still be reserving space for the previous frame height.
      if (reportInitialHeight) send({ type: 'tower-visual-height', id, height }, '*');
      reportInitialHeight = false;
      return;
    }
    reportInitialHeight = false;

    // Keep the viewport from the last report even if the model defers its resize work.
    const viewportGrowth = previousReport ? viewport - previousReport.viewport : 0;
    const tracksViewport = viewportGrowth > 0 && rawHeight > previousReport.rawHeight &&
      Math.abs(rawHeight - previousReport.rawHeight - viewportGrowth) <= 2;
    if (visited.has(height) || tracksViewport) {
      locked = true;
      return;
    }

    visited.add(height);
    previousReport = { rawHeight, viewport };
    lastSent = height;
    send({ type: 'tower-visual-height', id, height }, '*');
  }

  function schedule() {
    if (queued) return;
    queued = true;
    window.requestAnimationFrame(measure);
  }

  for (const type of ['click', 'input', 'change', 'keydown']) {
    window.addEventListener(type, event => {
      if (!event.isTrusted || event.repeat) return;
      resetCycle();
      schedule();
    }, true);
  }
  window.addEventListener('resize', schedule);
  window.addEventListener('load', schedule);
  window.addEventListener('DOMContentLoaded', () => {
    if (typeof ResizeObserver === 'function') {
      const observer = new ResizeObserver(schedule);
      observer.observe(document.documentElement);
      if (document.body) observer.observe(document.body);
    }
    schedule();
  }, { once: true });
}

export function prepareVisualHtmlDocument(rawHtml, channelId, {
  mode = 'chat', parser = new DOMParser(), reportInitialHeight = false,
} = {}) {
  const parsed = parser.parseFromString(rawHtml, 'text/html');
  const roots = [parsed];
  while (roots.length) {
    for (const element of roots.pop().querySelectorAll('base, meta[http-equiv], template')) {
      if (element.localName === 'base' ||
          (element.localName === 'meta' && element.getAttribute('http-equiv')?.trim().toLowerCase() === 'refresh')) {
        element.remove();
      } else if (element.localName === 'template' && element.content) {
        roots.push(element.content);
      }
    }
  }
  const policy = parsed.createElement('meta');
  policy.httpEquiv = 'Content-Security-Policy';
  policy.content = VISUAL_META_CSP;
  const referrer = parsed.createElement('meta');
  referrer.name = 'referrer';
  referrer.content = 'no-referrer';
  const bridge = parsed.createElement('script');
  const id = JSON.stringify(String(channelId)).replace(/</g, '\\u003c');
  bridge.textContent = mode === 'extension' ? `window.__TOWER_PANEL_CHANNEL__ = ${id};`
    : `(${visualFrameBridge})(${id},${JSON.stringify(mode === 'lightbox' ? 'lightbox' : 'chat')},${MIN_HEIGHT},${MAX_HEIGHT},${Boolean(reportInitialHeight)});`;
  parsed.head.prepend(policy, referrer, bridge);
  return '<!doctype html>\n' + parsed.documentElement.outerHTML;
}

const SVG_NS = 'http://www.w3.org/2000/svg';
const XLINK_NS = 'http://www.w3.org/1999/xlink';
const svgWords = words => new Set(words.split(/\s+/));
const DRAWABLE = svgWords('circle ellipse line path polygon polyline rect text image use');
const SVG_CONTAINERS = svgWords('svg g a switch');
const SVG_DEFINITIONS = svgWords(`defs symbol marker clipPath mask pattern linearGradient radialGradient stop filter
  feBlend feColorMatrix feComponentTransfer feComposite feConvolveMatrix feDiffuseLighting feDisplacementMap
  feDistantLight feDropShadow feFlood feFuncA feFuncB feFuncG feFuncR feGaussianBlur feMerge feMergeNode
  feMorphology feOffset fePointLight feSpecularLighting feSpotLight feTile feTurbulence`);
const SVG_TEXT = svgWords('title desc text tspan textPath');
const SVG_ATTRIBUTES = svgWords(`id class role aria-label aria-labelledby aria-describedby
  viewBox preserveAspectRatio version width height x y x1 x2 y1 y2 cx cy r rx ry fx fy fr dx dy d points
  pathLength transform rotate textLength lengthAdjust startOffset method spacing side
  gradientUnits gradientTransform spreadMethod offset markerWidth markerHeight markerUnits refX refY orient
  patternUnits patternContentUnits patternTransform clipPathUnits maskUnits maskContentUnits
  filterUnits primitiveUnits in in2 result stdDeviation mode type values operator k1 k2 k3 k4
  amplitude exponent intercept slope tableValues kernelMatrix kernelUnitLength order targetX targetY divisor
  bias edgeMode preserveAlpha surfaceScale diffuseConstant specularConstant specularExponent
  limitingConeAngle pointsAtX pointsAtY pointsAtZ azimuth elevation z baseFrequency numOctaves seed
  stitchTiles scale xChannelSelector yChannelSelector radius`);
const SVG_PRESENTATION = svgWords(`alignment-baseline baseline-shift clip-path clip-rule color color-interpolation
  color-interpolation-filters direction display dominant-baseline fill fill-opacity fill-rule filter flood-color
  flood-opacity font-family font-size font-style font-weight font-variant letter-spacing lighting-color
  marker marker-start marker-mid marker-end mask opacity overflow paint-order shape-rendering stop-color
  stop-opacity stroke stroke-dasharray stroke-dashoffset stroke-linecap stroke-linejoin stroke-miterlimit
  stroke-opacity stroke-width text-anchor text-decoration transform transform-box transform-origin
  vector-effect visibility white-space word-spacing writing-mode`);
const FRAGMENT = /^#[\w:.-]+$/;
const LOCAL_URL = /^url\(\s*(["']?)(#[\w:.-]+)\1\s*\)$/i;

function cleanPresentation(value) {
  const local = LOCAL_URL.exec(value.trim());
  if (local) return `url(${local[2]})`;
  if (/[\\;{}@<>]|\/\*|url\s*\(/i.test(value)) return '';
  // Only color and geometry functions are useful here. Reject indirect or resource-producing CSS functions.
  for (const [, name] of value.matchAll(/([\w-]+)\s*\(/g)) {
    if (!/^(?:rgba?|hsla?|hwb|lab|lch|oklab|oklch|color|matrix(?:3d)?|translate[xyz]?|scale[xyz]?|rotate[xyz]?|skew[xy]?)$/i.test(name)) return '';
  }
  return value;
}

function cleanStyle(style) {
  const declarations = [];
  for (let index = 0; index < style.length; index++) {
    const name = style.item(index);
    if (!SVG_PRESENTATION.has(name)) continue;
    const value = cleanPresentation(style.getPropertyValue(name));
    if (value) declarations.push(`${name}:${value}${style.getPropertyPriority(name) ? '!important' : ''}`);
  }
  return declarations.join(';');
}

function cleanStylesheet(source, window) {
  if (!window.CSSStyleSheet?.prototype?.replaceSync) return '';
  const sheet = new window.CSSStyleSheet();
  // Constructed sheets never load @import. Skip those rules before parsing to avoid a console warning.
  if (/@import/i.test(source)) return '';
  sheet.replaceSync(source);
  const rules = [];
  for (const rule of sheet.cssRules) {
    if (rule.type !== 1) continue;
    const style = cleanStyle(rule.style);
    if (style) rules.push(`${rule.selectorText}{${style}}`);
  }
  return rules.join('\n');
}

const BARE_AMPERSAND_RE = /&(?!(?:#(?:\d+|x[0-9a-fA-F]+)|amp|lt|gt|quot|apos);)/g;
const SVG_NUMBER = '[+-]?(?:\\d+(?:\\.\\d*)?|\\.\\d+)(?:[eE][+-]?\\d+)?';
const VIEWBOX_SEPARATOR = '(?:\\s*,\\s*|\\s+)';
const VIEWBOX_RE = new RegExp(
  `^\\s*${SVG_NUMBER}${VIEWBOX_SEPARATOR}${SVG_NUMBER}${VIEWBOX_SEPARATOR}(${SVG_NUMBER})${VIEWBOX_SEPARATOR}(${SVG_NUMBER})\\s*$`,
);
const SVG_PIXEL_LENGTH_RE = new RegExp(`^(${SVG_NUMBER})(?:px)?$`);

function positiveSvgDimension(value) {
  const dimension = Number(value);
  return Number.isFinite(dimension) && dimension > 0 ? dimension : undefined;
}

export function sanitizeVisualSvg(rawSvg, window = globalThis) {
  const invalid = { ok: false };
  if (typeof rawSvg !== 'string' || !rawSvg.trim() || /<!doctype\b/i.test(rawSvg)) return invalid;
  try {
    const parser = new window.DOMParser();
    let parsed = parser.parseFromString(rawSvg, 'image/svg+xml');
    if (parsed.getElementsByTagNameNS('*', 'parsererror').length && rawSvg.includes('&')) {
      const escaped = rawSvg.replace(BARE_AMPERSAND_RE, '&amp;');
      if (escaped !== rawSvg) parsed = parser.parseFromString(escaped, 'image/svg+xml');
    }
    const root = parsed.documentElement;
    if (root?.localName !== 'svg' || (root.namespaceURI && root.namespaceURI !== SVG_NS) ||
        parsed.getElementsByTagNameNS('*', 'parsererror').length) return invalid;

    const target = parsed.implementation.createDocument(SVG_NS, 'svg');
    const styleElement = target.createElementNS(SVG_NS, 'rect');
    const pending = [{ node: root, clean: target.documentElement, visible: true }];
    let drawable = false;
    while (pending.length) {
      const { node, clean, visible } = pending.pop();
      for (const { namespaceURI, localName, value } of node.attributes) {
        if (!namespaceURI && localName === 'style') {
          styleElement.style.cssText = value;
          const style = cleanStyle(styleElement.style);
          if (style) clean.setAttribute('style', style);
        } else if (!namespaceURI && SVG_PRESENTATION.has(localName)) {
          const safe = cleanPresentation(value);
          if (safe) clean.setAttribute(localName, safe);
        } else if (!namespaceURI && SVG_ATTRIBUTES.has(localName)) {
          clean.setAttribute(localName, value);
        }
      }
      const href = (node.getAttribute('href') ?? node.getAttributeNS(XLINK_NS, 'href'))?.trim();
      if (href && FRAGMENT.test(href)) clean.setAttribute('href', href);
      if ((node.localName === 'image' || node.localName === 'use') && !clean.hasAttribute('href')) {
        clean.remove();
        continue;
      }
      if (visible && DRAWABLE.has(node.localName)) drawable = true;
      for (const child of node.childNodes) {
        if (child.nodeType === 3 || child.nodeType === 4) {
          if (SVG_TEXT.has(node.localName)) clean.append(target.createTextNode(child.data));
          continue;
        }
        if (child.nodeType !== 1 || child.namespaceURI !== node.namespaceURI) continue;
        const tag = child.localName;
        if (tag === 'style') {
          const css = cleanStylesheet(child.textContent, window);
          if (css) {
            const sheet = target.createElementNS(SVG_NS, 'style');
            sheet.textContent = css;
            clean.append(sheet);
          }
        } else if (SVG_CONTAINERS.has(tag) || DRAWABLE.has(tag) || SVG_DEFINITIONS.has(tag) || SVG_TEXT.has(tag)) {
          const safeChild = target.createElementNS(SVG_NS, tag);
          clean.append(safeChild);
          pending.push({ node: child, clean: safeChild, visible: visible && !SVG_DEFINITIONS.has(tag) });
        }
      }
    }
    if (!drawable) return invalid;
    const cleanRoot = target.documentElement;
    const vbMatch = VIEWBOX_RE.exec(cleanRoot.getAttribute('viewBox') || '');
    const vbW = positiveSvgDimension(vbMatch?.[1]);
    const vbH = positiveSvgDimension(vbMatch?.[2]);
    const wAttr = (cleanRoot.getAttribute('width') || '').trim();
    const hAttr = (cleanRoot.getAttribute('height') || '').trim();
    let width = vbW;
    let height = vbH;
    if (vbW && vbH) {
      if (!wAttr || wAttr.endsWith('%')) cleanRoot.setAttribute('width', vbMatch[1]);
      if (!hAttr || hAttr.endsWith('%')) cleanRoot.setAttribute('height', vbMatch[2]);
    } else {
      width = positiveSvgDimension(SVG_PIXEL_LENGTH_RE.exec(wAttr)?.[1]);
      height = positiveSvgDimension(SVG_PIXEL_LENGTH_RE.exec(hAttr)?.[1]);
    }
    const svg = new window.XMLSerializer().serializeToString(cleanRoot);
    const result = { ok: true, dataUrl: 'data:image/svg+xml;charset=utf-8,' + encodeURIComponent(svg) };
    if (width && height) Object.assign(result, { width, height });
    return result;
  } catch {
    return invalid;
  }
}

function isCanonicalSandboxPath(path) {
  if (typeof path !== 'string' || !SANDBOX_PATH.test(path) || INVALID_SANDBOX_PATH.test(path)) return false;
  // Reject paths the browser would normalize, including encoded dot segments.
  const origin = 'https://tower.invalid';
  const url = new URL(path, origin);
  return url.origin === origin && url.pathname === path;
}

export function sandboxFallbackPath(path) {
  if (!isCanonicalSandboxPath(path) || !HASHED_SANDBOX_SUFFIX.test(path)) return null;
  return path.replace(HASHED_SANDBOX_SUFFIX, 'visual-sandbox.html');
}

export function resolveSandboxPath(doc, basePath) {
  const path = doc?.querySelector?.('meta[name="board-visual-sandbox"]')?.content;
  if (isCanonicalSandboxPath(path)) return path;
  const base = String(basePath).trim().replace(/^\/+|\/+$/g, '');
  return `${base ? '/' + base : ''}/visual-sandbox.html`;
}

export function createVisualRenderer({
  window: win = globalThis,
  document: doc = win.document,
  basePath = pageBase(doc),
  sandboxUrl = resolveSandboxPath(doc, basePath),
  initTimeoutMs = 10000,
  loadFallbackDelayMs = 250,
  maxActiveChatFrames = 8,
  lazyRootMargin = '400px 0px',
} = {}) {
  const frames = new Map();
  const hosts = new Map();
  const activeChatFrames = new Set();
  let observer;
  let sequence = 0;
  let disposed = false;
  let activeSandboxUrl = sandboxUrl;

  function receive(event) {
    const data = event.data;
    const state = frames.get(data?.id);
    if (!state || event.origin !== 'null' || !state.frame.isConnected || event.source !== state.frame.contentWindow) return;
    if (data.type === 'tower-visual-ready' && !state.sent) {
      state.sent = true;
      state.stopWaiting();
      try {
        state.frame.contentWindow.postMessage({ type: 'tower-visual-render', id: data.id, html: state.html }, '*');
        state.html = null;
      } catch {
        state.fail();
      }
    } else if (state.sent && state.mode === 'lightbox' && data.type === 'tower-visual-escape') {
      state.onEscape?.();
    } else if (state.sent && state.mode === 'chat' && data.type === 'tower-visual-height' && Number.isFinite(data.height)) {
      const height = Math.min(MAX_HEIGHT, Math.max(MIN_HEIGHT, Math.ceil(data.height)));
      state.frame.height = String(height);
      state.onHeight?.(height);
    }
  }

  function attachFrame(container, rawHtml, {
    title, mode = 'chat', onEscape, onError, onHeight, reportInitialHeight = false,
  }) {
    let cleanupAttempt;
    function unmount() {
      cleanupAttempt?.();
      cleanupAttempt = undefined;
    }
    function mountAttempt(url, fallbackUrl) {
      const id = win.crypto?.randomUUID?.() || `visual-${++sequence}-${Math.random().toString(36).slice(2)}`;
      const frame = doc.createElement('iframe');
      frame.className = 'visual-diagram-frame';
      frame.setAttribute('sandbox', 'allow-scripts');
      frame.referrerPolicy = 'no-referrer';
      frame.title = title || '';
      if (mode === 'chat') frame.height = String(MIN_HEIGHT);

      let html;
      try {
        html = prepareVisualHtmlDocument(rawHtml, id, { mode, parser: new win.DOMParser(), reportInitialHeight });
      } catch {
        onError?.();
        return false;
      }
      let initTimer, loadTimer;
      function stopWaiting() {
        win.clearTimeout(initTimer);
        win.clearTimeout(loadTimer);
        if (fallbackUrl) {
          frame.removeEventListener?.('error', failIfWaiting);
          frame.removeEventListener?.('load', onFrameLoad);
        }
      }
      function fail() {
        if (!frames.has(id)) return;
        unmount();
        if (fallbackUrl) {
          activeSandboxUrl = fallbackUrl;
          mountAttempt(fallbackUrl, null);
        } else {
          onError?.();
        }
      }
      function failIfWaiting() {
        if (!state.sent) fail();
      }
      function onFrameLoad() {
        if (!state.sent && loadTimer === undefined && frames.has(id)) {
          loadTimer = win.setTimeout(failIfWaiting, loadFallbackDelayMs);
        }
      }
      const state = { frame, mode, html, onEscape, onHeight, unmount, fail, stopWaiting, sent: false };
      cleanupAttempt = () => {
        if (!frames.delete(id)) return;
        stopWaiting();
        state.html = null;
        frame.remove();
        if (!frames.size) win.removeEventListener('message', receive);
      };
      if (!frames.size) win.addEventListener('message', receive);
      frames.set(id, state);
      if (fallbackUrl) {
        frame.addEventListener?.('error', failIfWaiting);
        frame.addEventListener?.('load', onFrameLoad);
      }
      initTimer = win.setTimeout(failIfWaiting, initTimeoutMs);
      frame.src = `${url}#${id}`;
      container.append(frame);
      return true;
    }
    return mountAttempt(activeSandboxUrl, sandboxFallbackPath(activeSandboxUrl)) ? unmount : null;
  }

  function showPlaceholder({ host, height }) {
    host.classList.add('visual-diagram-placeholder');
    if (height > MIN_HEIGHT) host.style.minHeight = `${height}px`;
  }

  function activate(state) {
    const { host, rawHtml, options, lazy } = state;
    state.unmount = attachFrame(host, rawHtml, {
      ...options,
      reportInitialHeight: state.height > MIN_HEIGHT,
      onHeight(height) {
        state.height = height;
        if (host.style.minHeight) host.style.minHeight = '';
      },
      onError() {
        host.remove();
        options.onError?.();
      },
    });
    if (!state.unmount || !lazy) return;
    host.classList.remove('visual-diagram-placeholder');
    activeChatFrames.add(state);
  }

  function releaseFrame(state) {
    activeChatFrames.delete(state);
    state.unmount?.();
    state.unmount = null;
  }

  function updateVisibility(entries) {
    if (disposed) return;
    const entering = new Set();
    for (const entry of entries) {
      const state = hosts.get(entry.target);
      if (!state || !state.host.isConnected || entry.time < state.observedAt || state.intersecting === entry.isIntersecting) continue;
      state.intersecting = entry.isIntersecting;
      if (!state.intersecting) continue;
      // A return to the viewport makes an already mounted frame the most recently used.
      if (activeChatFrames.delete(state)) activeChatFrames.add(state);
      else entering.add(state);
    }
    for (const state of entering) {
      if (state.intersecting && hosts.has(state.host)) activate(state);
    }
    // Keep visible frames usable even if the viewport temporarily needs more than the pool limit.
    for (const state of activeChatFrames) {
      if (activeChatFrames.size <= maxActiveChatFrames) break;
      if (state.intersecting) continue;
      showPlaceholder(state);
      releaseFrame(state);
    }
  }

  function mountHtml(container, rawHtml, options = {}) {
    if (disposed) return () => {};
    if (!win.customElements || !win.HTMLElement) return attachFrame(container, rawHtml, options) || (() => {});

    // Conversation nodes can be cached while disconnected. Give each attachment a fresh iframe and channel.
    const tag = 'tower-visual-host';
    if (!win.customElements.get(tag)) {
      win.customElements.define(tag, class extends win.HTMLElement {
        connectedCallback() { this.connectFrame?.(); }
        disconnectedCallback() { this.disconnectFrame?.(); }
      });
    }
    const host = doc.createElement(tag);
    const lazy = (options.mode ?? 'chat') === 'chat' && typeof win.IntersectionObserver === 'function';
    const state = { host, rawHtml, options, lazy, height: MIN_HEIGHT };
    host.connectFrame = () => {
      if (disposed) return;
      hosts.set(host, state);
      if (!lazy) {
        activate(state);
        return;
      }
      state.intersecting = false;
      state.observedAt = win.performance?.now();
      showPlaceholder(state);
      observer ??= new win.IntersectionObserver(updateVisibility, { rootMargin: lazyRootMargin });
      observer.observe(host);
    };
    host.disconnectFrame = () => {
      if (!hosts.delete(host)) return;
      if (lazy) observer?.unobserve(host);
      releaseFrame(state);
    };
    container.append(host);
    return () => host.remove();
  }

  return {
    classifyVisualCodeBlock,
    closeUnclosedVisualFences,
    sanitizeVisualSvg: source => sanitizeVisualSvg(source, win),
    mountHtml,
    dispose() {
      disposed = true;
      observer?.disconnect();
      observer = undefined;
      for (const state of hosts.values()) releaseFrame(state);
      hosts.clear();
      for (const state of frames.values()) state.unmount();
    },
  };
}
