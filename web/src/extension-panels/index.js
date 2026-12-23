import {pageBase} from '../net/direct.js';
import {prepareVisualHtmlDocument, resolveSandboxPath, sandboxFallbackPath} from '../visual/index.js';

const ROOT = '/api/extensions/panels';
const ID = /^[A-Za-z0-9._-]{1,128}$/;
const PATH = /^[A-Za-z0-9._/-]{1,256}$/;
const validId = value => typeof value === 'string' && ID.test(value);
const isObject = value => value && typeof value === 'object' && !Array.isArray(value);
const panelPath = id => ROOT + '/' + encodeURIComponent(id);

function safeUrl(raw) {
  if (typeof raw !== 'string') return null;
  try {
    const url = new URL(raw);
    return ['http:', 'https:'].includes(url.protocol) && !url.username && !url.password ? url.href : null;
  } catch {
    return null;
  }
}

export function createExtensionPanels({
  net, i18n, themes, document: doc = globalThis.document, window: win = globalThis,
  isGuest = () => false, basePath = pageBase(doc), onNotify, copyText,
} = {}) {
  const text = (key, fallback) => i18n?.t?.('extensionPanels.' + key, null, fallback) ?? fallback;
  let panels = [];
  let button, discovery, active, dialog, heading, tabs, content, opener, unbindSwitch;
  let destroyed = false;
  let sequence = 0;

  function element(tag, className, label) {
    const node = doc.createElement(tag);
    if (className) node.className = className;
    if (label) node.textContent = label;
    return node;
  }

  function action(label, fn, className = '') {
    const node = element('button', className, label);
    node.type = 'button';
    node.addEventListener('click', fn);
    return node;
  }

  function publish(next) {
    const changed = JSON.stringify(next) !== JSON.stringify(panels);
    panels = next;
    if (button) {
      const title = panels.length === 1 ? panels[0].title : text('title', '扩展面板');
      button.hidden = destroyed || isGuest() || !panels.length;
      button.title = title;
      button.setAttribute('aria-label', title);
    }
    if (changed) doc.dispatchEvent(new win.Event('tower-extension-panels-change'));
  }

  async function read(path, signal) {
    const response = await net.request(path, {signal});
    if (!response.ok) throw new Error('HTTP ' + response.status);
    const result = await response.json();
    if (result?.ok !== true) throw new Error('Invalid panel response');
    return result;
  }

  async function refresh() {
    discovery?.abort();
    if (destroyed || isGuest()) {
      publish([]);
      close();
      return;
    }
    const request = new AbortController();
    discovery = request;
    try {
      const result = await read(ROOT, request.signal);
      if (request.signal.aborted || isGuest()) return;
      const known = new Map();
      for (const panel of Array.isArray(result.panels) ? result.panels : []) {
        if (validId(panel?.id) && typeof panel.title === 'string' && panel.title.trim() && !known.has(panel.id)) {
          known.set(panel.id, {id: panel.id, title: panel.title, icon: panel.icon});
        }
      }
      publish([...known.values()]);
      if (active && !known.has(active.panel.id)) close();
      else if (active) updateHeader(active.panel);
    } catch {
      if (!request.signal.aborted) {
        publish([]);
        close();
      }
    } finally {
      if (discovery === request) discovery = null;
    }
  }

  function hasPanel(id) {
    return !destroyed && !isGuest() && panels.some(panel => panel.id === id);
  }

  const onEntry = () => open(panels[0]?.id);
  function bindBoard(binding = {}) {
    button?.removeEventListener('click', onEntry);
    unbindSwitch?.();
    button = binding.button;
    button?.addEventListener('click', onEntry);
    publish(panels);
    unbindSwitch = binding.computers?.subscribeSwitch?.(() => {
      discovery?.abort();
      close();
      publish([]);
      queueMicrotask(refresh);
    });
    return refresh();
  }

  function stop(state) {
    if (!state) return;
    active = null;
    state.controller.abort();
    win.clearTimeout(state.readyTimer);
    win.clearTimeout(state.fallbackTimer);
    for (const {controller, timer} of state.requests.values()) {
      win.clearTimeout(timer);
      controller.abort();
    }
    state.requests.clear();
    state.frame?.remove();
  }

  function close() {
    stop(active);
    if (!dialog) return;
    const node = dialog;
    dialog = heading = tabs = content = null;
    if (node.open) node.close();
    node.remove();
    if (opener?.isConnected) opener.focus();
    opener = null;
  }

  function mountDialog() {
    if (dialog) return;
    opener = doc.activeElement;
    dialog = element('dialog', 'extension-panels-dialog');
    dialog.id = 'extension-panels-dialog';
    dialog.setAttribute('aria-labelledby', 'extension-panels-title');
    const header = element('header', 'extension-panels-header');
    heading = element('h2', 'extension-panels-title');
    heading.id = 'extension-panels-title';
    tabs = element('nav', 'extension-panels-tabs');
    tabs.setAttribute('aria-label', text('title', '扩展面板'));
    const controls = element('div', 'extension-panels-actions');
    controls.append(
      action(text('refresh', '刷新'), () => active && load(active.panel, active.itemId)),
      action(text('close', '关闭'), close),
    );
    header.append(heading, tabs, controls);
    content = element('div', 'extension-panels-content');
    dialog.append(header, content);
    dialog.addEventListener('cancel', event => { event.preventDefault(); close(); });
    dialog.addEventListener('click', event => { if (event.target === dialog) close(); });
    (doc.getElementById('console-modal-root') || doc.body).append(dialog);
    dialog.showModal();
  }

  function updateHeader(panel) {
    const icon = doc.createElementNS('http://www.w3.org/2000/svg', 'svg');
    icon.setAttribute('viewBox', '0 0 24 24');
    icon.setAttribute('aria-hidden', 'true');
    const outline = doc.createElementNS('http://www.w3.org/2000/svg', 'path');
    outline.setAttribute('d', panel.icon === 'archive'
      ? 'M4 8h16v12H4zM3 4h18v4H3zM9 12h6'
      : 'M3 4h18v16H3zM3 9h18M9 9v11');
    icon.append(outline);
    heading.replaceChildren(icon, doc.createTextNode(panel.title));
    tabs.hidden = panels.length < 2;
    tabs.replaceChildren(...(tabs.hidden ? [] : panels.map(entry => {
      const tab = action(entry.title, () => open(entry.id));
      tab.setAttribute('aria-current', entry.id === panel.id ? 'true' : 'false');
      return tab;
    })));
  }

  function status(label) {
    const node = element('div', 'extension-panels-status', label);
    node.setAttribute('role', 'status');
    content.replaceChildren(node);
    return node;
  }

  function showError(state, error) {
    if (active !== state || isGuest()) return;
    state.frame?.remove();
    state.frame = null;
    win.clearTimeout(state.readyTimer);
    const node = status(text('loadFailed', '面板加载失败'));
    if (error?.message) node.append(element('span', '', error.message));
    node.append(action(text('retry', '重试'), () => load(state.panel, state.itemId)));
  }

  function send(state, type, fields) {
    if (active !== state || isGuest() || !state.frame?.contentWindow) return;
    state.frame.contentWindow.postMessage({type, channelId: state.channelId, ...fields}, '*');
  }

  function mountFrame(state, url, fallback) {
    state.frame?.remove();
    const frame = element('iframe', 'extension-panels-frame');
    const channelId = win.crypto?.randomUUID?.() || 'panel-' + ++sequence + '-' + Math.random().toString(36).slice(2);
    const html = prepareVisualHtmlDocument(state.html, channelId, {
      mode: 'extension', parser: new win.DOMParser(),
    });
    state.channelId = channelId;
    state.frame = frame;
    state.preparedHtml = html;
    state.rendered = state.ready = false;
    frame.hidden = true;
    frame.title = state.panel.title;
    frame.setAttribute('sandbox', 'allow-scripts');
    frame.setAttribute('referrerpolicy', 'no-referrer');
    const retry = () => {
      if (active !== state || state.frame !== frame || state.rendered) return;
      win.clearTimeout(state.readyTimer);
      win.clearTimeout(state.fallbackTimer);
      if (fallback) {
        try {
          mountFrame(state, fallback, null);
        } catch (error) {
          showError(state, error);
        }
      }
      else showError(state, new Error(text('sandboxUnavailable', '沙箱未响应')));
    };
    frame.addEventListener('error', retry);
    if (fallback) frame.addEventListener('load', () => {
      if (active === state && state.frame === frame && !state.rendered) {
        state.fallbackTimer = win.setTimeout(retry, 250);
      }
    }, {once: true});
    state.readyTimer = win.setTimeout(retry, 10000);
    frame.src = url + '#' + channelId;
    content.append(frame);
  }

  async function load(panel, itemId) {
    if (!hasPanel(panel.id)) return;
    stop(active);
    mountDialog();
    const state = {panel, itemId, controller: new AbortController(), requests: new Map()};
    active = state;
    updateHeader(panel);
    state.loading = status(text('loading', '正在加载面板…'));
    try {
      const result = await read(panelPath(panel.id) + '/page', state.controller.signal);
      if (active !== state || isGuest()) return;
      if (typeof result.html !== 'string' || !result.html.trim()) throw new Error('Invalid panel document');
      state.html = result.html;
      state.panel = {...panel, title: typeof result.title === 'string' && result.title.trim() ? result.title : panel.title};
      updateHeader(state.panel);
      const url = resolveSandboxPath(doc, basePath);
      mountFrame(state, url, sandboxFallbackPath(url));
    } catch (error) {
      showError(state, error);
    }
  }

  function open(panelId, {itemId} = {}) {
    if (!hasPanel(panelId)) return;
    const target = validId(itemId) ? itemId : null;
    if (active?.panel.id === panelId) {
      active.itemId = target;
      if (active.ready) send(active, 'tower-ext-navigate', {itemId: target});
      return;
    }
    return load(panels.find(panel => panel.id === panelId), target);
  }

  async function rpc(state, message) {
    const {reqId, method, path, query, body, timeoutMs} = message;
    if (!validId(reqId) || state.requests.has(reqId)) return;
    const reply = (ok, status, data, error) => send(state, 'tower-ext-rpc-reply', {reqId, ok, status, data, error});
    if (!['GET', 'POST'].includes(method) || typeof path !== 'string' || !PATH.test(path)
      || path.startsWith('/') || path.includes('//') || path.split('/').includes('..')
      || (query != null && !isObject(query)) || (body != null && !isObject(body))
      || !Number.isInteger(timeoutMs) || timeoutMs < 1000 || timeoutMs > 120000) {
      reply(false, 400, null, 'Invalid panel request');
      return;
    }
    const request = new AbortController();
    const timer = win.setTimeout(() => request.abort(), timeoutMs + 2000);
    state.requests.set(reqId, {controller: request, timer});
    try {
      const response = await net.request(panelPath(state.panel.id) + '/rpc', {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({method, path, query: query ?? null, body: body ?? null, timeout_ms: timeoutMs}),
        signal: request.signal,
      });
      const result = await response.json().catch(() => null);
      const upstream = response.ok && Number.isInteger(result?.status);
      reply(upstream && result.ok === true, upstream ? result.status : response.status,
        upstream ? result.data ?? null : null, typeof result?.error === 'string' ? result.error : undefined);
    } catch {
      const timeout = request.signal.aborted;
      reply(false, timeout ? 504 : 502, null, timeout ? 'Panel request timed out' : 'Panel request failed');
    } finally {
      win.clearTimeout(timer);
      state.requests.delete(reqId);
    }
  }

  async function receive(event) {
    const state = active;
    const message = event.data;
    if (!state?.frame || isGuest() || event.origin !== 'null' || event.source !== state.frame.contentWindow) return;
    // The shared sandbox bootstrap uses id. The extension protocol uses channelId.
    if (message?.type === 'tower-visual-ready' && message.id === state.channelId && !state.rendered) {
      state.rendered = true;
      win.clearTimeout(state.readyTimer);
      win.clearTimeout(state.fallbackTimer);
      state.frame.contentWindow.postMessage({type: 'tower-visual-render', id: state.channelId, html: state.preparedHtml}, '*');
      state.preparedHtml = state.html = null;
      state.readyTimer = win.setTimeout(() => {
        if (!state.ready) showError(state, new Error(text('sandboxUnavailable', '沙箱未响应')));
      }, 10000);
      return;
    }
    if (message?.channelId !== state.channelId || !state.rendered) return;
    if (message.type === 'tower-ext-ready' && !state.ready) {
      state.ready = true;
      win.clearTimeout(state.readyTimer);
      state.frame.hidden = false;
      state.loading?.remove();
      send(state, 'tower-ext-init', {theme: themes?.current?.() || 'classic', itemId: state.itemId});
    } else if (state.ready) {
      if (message.type === 'tower-ext-rpc') await rpc(state, message);
      if (message.type === 'tower-ext-open-url') {
        const url = safeUrl(message.url);
        if (url) win.open(url, '_blank', 'noopener,noreferrer');
      }
      if (message.type === 'tower-ext-copy' && validId(message.reqId) && typeof message.text === 'string') {
        let ok = false;
        try {
          if (copyText) ok = Boolean(await copyText(message.text));
          else if (win.navigator?.clipboard?.writeText) {
            await win.navigator.clipboard.writeText(message.text);
            ok = true;
          }
        } catch {}
        if (!ok) onNotify?.(text('copyFailed', '复制失败'));
        send(state, 'tower-ext-copy-reply', {reqId: message.reqId, ok});
      }
      if (message.type === 'tower-ext-escape') close();
    }
  }

  win.addEventListener('message', receive);
  const unbindTheme = themes?.subscribe?.(theme => {
    if (active?.ready) send(active, 'tower-ext-theme', {theme});
  });

  function destroy() {
    destroyed = true;
    discovery?.abort();
    close();
    publish([]);
    button?.removeEventListener('click', onEntry);
    unbindSwitch?.();
    unbindTheme?.();
    win.removeEventListener('message', receive);
  }

  return {bindBoard, hasPanel, open, close, refresh, destroy};
}
