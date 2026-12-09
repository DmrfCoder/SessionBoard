import assert from 'node:assert/strict';
import { existsSync, readFileSync, readdirSync } from 'node:fs';
import { test } from 'node:test';
import {
  createThemeManager, DEFAULT_THEME_ID, THEME_STORAGE_KEY, THEMES, getTheme, listThemes, normalizeThemeId,
} from '../web/src/themes/index.js';
import { createPeachCatDecorations } from '../web/src/themes/peach-cat.js';

const scope = 'html[data-theme="peach-cat"]';
const css = readFileSync(new URL('../web/src/styles/theme-peach-cat.css', import.meta.url), 'utf8');
const svgNamespace = 'http://www.w3.org/2000/svg';
const overlaySelector = '.tatai-overlay > .tatai-card';
const badgeSelector = '.peach-cat-selected-badge';

class Target extends EventTarget {
  listeners = new Map();

  addEventListener(type, listener, options) {
    super.addEventListener(type, listener, options);
    if (!this.listeners.has(type)) this.listeners.set(type, new Set());
    this.listeners.get(type).add(listener);
  }

  removeEventListener(type, listener) {
    super.removeEventListener(type, listener);
    this.listeners.get(type)?.delete(listener);
  }

  count(type) {
    return this.listeners.get(type)?.size ?? 0;
  }
}

class Element {
  dataset = {};
  attributes = new Map();
  parentNode = null;
  children = [];
  textContent = '';
  #className;

  constructor(tag, { id = '', className = '', namespaceURI = null } = {}) {
    this.tag = tag;
    this.id = id;
    this.#className = className;
    this.namespaceURI = namespaceURI;
  }

  get className() { return this.#className; }

  set className(value) {
    this.#className = value;
    this.notify({ type: 'attributes', attributeName: 'class', target: this });
  }

  setAttribute(name, value) {
    this.attributes.set(name, value);
    if (name === 'class') this.className = value;
  }

  notify(record) {
    for (let element = this; element; element = element.parentNode) element.onMutation?.(record);
  }

  append(...nodes) {
    const addedNodes = [];
    for (const node of nodes) {
      if (typeof node === 'string') {
        this.textContent += node;
      } else {
        node.remove();
        node.parentNode = this;
        this.children.push(node);
        addedNodes.push(node);
      }
    }
    if (addedNodes.length) this.notify({ type: 'childList', target: this, addedNodes, removedNodes: [] });
  }

  replaceChildren(...nodes) {
    const removedNodes = this.children;
    for (const child of removedNodes) child.parentNode = null;
    this.children = [];
    if (removedNodes.length) this.notify({ type: 'childList', target: this, addedNodes: [], removedNodes });
    this.append(...nodes);
  }

  remove() {
    if (!this.parentNode) return;
    const parent = this.parentNode;
    parent.children.splice(parent.children.indexOf(this), 1);
    this.parentNode = null;
    parent.notify({ type: 'childList', target: parent, addedNodes: [], removedNodes: [this] });
  }

  matches(selector) {
    return selector.split(',').some((part) => {
      const [first, child] = part.trim().split(' > ');
      if (child) return this.matches(child) && this.parentNode?.matches(first);
      if (first.startsWith('#')) return this.id === first.slice(1);
      if (first.startsWith('.')) return first.slice(1).split('.').every((name) => this.className.split(' ').includes(name));
      return this.tag === first;
    });
  }

  querySelectorAll(selector) {
    return this.children.flatMap((child) => [
      ...(child.matches(selector) ? [child] : []),
      ...child.querySelectorAll(selector),
    ]);
  }

  querySelector(selector) { return this.querySelectorAll(selector)[0] ?? null; }
}

function setup({ search = '', saved, blocked = false, board = true, readyState = 'complete' } = {}) {
  const win = new Target();
  const doc = new Target();
  const root = new Element('html');
  const body = new Element('body');
  const composer = new Element('div', { id: 'composer-card' });
  const footer = new Element('footer', { className: 'sidebar-footer' });
  const list = new Element('nav', { id: 'list' });
  const first = new Element('a', { className: 'task selected' });
  const second = new Element('a', { className: 'task' });
  root.append(body);
  if (board) body.append(composer, footer, list);
  list.append(first, second);

  let overlayScans = 0;
  Object.assign(doc, {
    documentElement: root,
    body: readyState === 'loading' ? null : body,
    readyState,
    querySelector: (selector) => root.querySelector(selector),
    querySelectorAll(selector) {
      if (selector === overlaySelector) overlayScans++;
      return root.querySelectorAll(selector);
    },
    getElementById: (id) => root.querySelector('#' + id),
    createElement: (tag) => new Element(tag),
    createElementNS: (namespaceURI, tag) => new Element(tag, { namespaceURI }),
  });

  const stored = new Map(saved === undefined ? [] : [[THEME_STORAGE_KEY, saved]]);
  Object.defineProperty(win, 'localStorage', {
    get() {
      if (blocked) throw new Error('storage blocked');
      return {
        getItem: (key) => stored.get(key) ?? null,
        setItem(key, value) { stored.set(key, value); },
      };
    },
  });

  const observers = [];
  const frames = new Map();
  let frameId = 0;
  Object.assign(win, {
    location: { search },
    MutationObserver: class {
      records = [];
      target = null;

      constructor(callback) {
        this.callback = callback;
        observers.push(this);
      }

      observe(target, options) {
        assert.ok(options.subtree && options.childList);
        assert.ok(!target.onMutation);
        this.target = target;
        target.onMutation = (record) => {
          if (record.type === 'childList' || options.attributeFilter?.includes(record.attributeName)) {
            this.records.push(record);
          }
        };
      }

      disconnect() {
        if (this.target) delete this.target.onMutation;
        this.target = null;
        this.records.length = 0;
      }
    },
    requestAnimationFrame(callback) {
      frames.set(++frameId, callback);
      return frameId;
    },
    cancelAnimationFrame(id) { assert.ok(frames.delete(id)); },
  });

  return {
    win, doc, root, body, composer, footer, list, first, second, stored, observers, frames,
    manager: (options = {}) => createThemeManager({ document: doc, window: win, ...options }),
    ready() {
      doc.body = body;
      doc.readyState = 'interactive';
      doc.dispatchEvent(new Event('DOMContentLoaded'));
    },
    addOverlay() {
      const overlay = new Element('div', { className: 'tatai-overlay' });
      const card = new Element('div', { className: 'tatai-card' });
      overlay.append(card);
      body.append(overlay);
      return { overlay, card };
    },
    select(item) {
      for (const task of [first, second]) task.className = task === item ? 'task selected' : 'task';
    },
    flushMutations() {
      for (let pass = 0; pass < 10; pass++) {
        const pending = observers.filter((observer) => observer.records.length);
        if (!pending.length) return;
        for (const observer of pending) observer.callback(observer.records.splice(0));
      }
      assert.fail('Sticker-induced mutation loop');
    },
    flushFrame() {
      const callbacks = [...frames.values()];
      frames.clear();
      for (const callback of callbacks) callback();
    },
    activeObservers: () => observers.filter(({ target }) => target).length,
    overlayScans: () => overlayScans,
  };
}

test('the immutable theme registry exposes classic and peach-cat', () => {
  assert.ok(Object.isFrozen(THEMES));
  assert.equal(listThemes(), THEMES);
  assert.deepEqual(THEMES.map(({ id, name, icon, badge, swatchClass }) => [id, name, icon, badge, swatchClass]), [
    ['classic', '经典原版', '🧊', '默认', 'cn-theme-swatch-classic'],
    ['peach-cat', '蜜桃金点猫', '🍑', '手账插画', 'cn-theme-swatch-peach-cat'],
  ]);
  assert.ok(THEMES.every((theme) => Object.isFrozen(theme) && theme.description));
  assert.equal(getTheme(DEFAULT_THEME_ID).createDecorations, null);
  assert.equal(getTheme('peach-cat').createDecorations, createPeachCatDecorations);
  for (const id of [undefined, null, '', 'constructor', 'PEACH-CAT', { id: 'peach-cat' }]) {
    assert.equal(normalizeThemeId(id), 'classic');
  }
  assert.equal(normalizeThemeId('peach-cat'), 'peach-cat');
});

test('classic initializes synchronously and never creates observers or stickers', () => {
  const page = setup({ readyState: 'loading' });
  page.addOverlay();
  const themes = page.manager();
  assert.equal(themes.list(), THEMES);
  assert.equal(themes.current(), 'classic');
  assert.equal(themes.get(), getTheme('classic'));
  assert.equal(page.root.dataset.theme, 'classic');
  assert.equal(page.doc.count('DOMContentLoaded'), 0);
  page.ready();
  assert.equal(page.observers.length, 0);
  assert.equal(page.win.count('pagehide'), 0);
  assert.equal(page.root.querySelectorAll('.peach-cat-sticker').length, 0);
  assert.equal(page.stored.size, 0);
});

test('switching to peach-cat mounts all artwork, persists and cleans up when switched back', () => {
  const page = setup();
  const { card } = page.addOverlay();
  const themes = page.manager();
  themes.set('peach-cat');
  assert.equal(page.root.dataset.theme, 'peach-cat');
  assert.equal(themes.get(), getTheme('peach-cat'));
  assert.equal(page.stored.get(THEME_STORAGE_KEY), 'peach-cat');
  assert.equal(page.activeObservers(), 2);

  const composerCat = page.composer.querySelector('.peach-cat-peeking-wrap');
  const overlayCat = card.querySelector('.peach-cat-overlay-cat');
  const sleeping = page.footer.querySelector('.peach-cat-sleeping');
  const badge = page.first.querySelector(badgeSelector);
  assert.equal(composerCat.querySelector('.peach-cat-speech').textContent, '喵～今天也要写无 Bug 的代码！');
  assert.equal(overlayCat.querySelector('.peach-cat-speech').textContent, '喵～门口我来守，PIN 你来输！');
  assert.equal(sleeping.querySelector('text').textContent, 'zZ');
  for (const [svg, viewBox] of [
    [composerCat.querySelector('.peach-cat-peeking'), '0 0 96 60'],
    [overlayCat.querySelector('.peach-cat-peeking'), '0 0 96 60'],
    [sleeping, '0 0 88 52'],
    [badge, '17 4 62 48'],
  ]) {
    assert.equal(svg.tag, 'svg');
    assert.equal(svg.attributes.get('viewBox'), viewBox);
    assert.equal(svg.attributes.get('aria-hidden'), 'true');
    assert.ok(svg.children.length);
    for (const element of [svg, ...svg.querySelectorAll('g,path,circle,ellipse,polygon,text')]) {
      assert.equal(element.namespaceURI, svgNamespace);
    }
  }

  themes.set('peach-cat');
  assert.equal(page.first.querySelector(badgeSelector), badge);
  assert.equal(page.observers.length, 2);
  assert.equal(card.children.length, 1);
  page.flushMutations();
  page.select(page.second);
  page.flushMutations();
  assert.equal(page.frames.size, 1);

  themes.set('classic');
  assert.equal(page.root.dataset.theme, 'classic');
  assert.equal(page.stored.get(THEME_STORAGE_KEY), 'classic');
  assert.equal(page.root.querySelectorAll('.peach-cat-sticker').length, 0);
  assert.equal(page.activeObservers(), 0);
  assert.equal(page.frames.size, 0);
  assert.equal(page.win.count('pagehide'), 0);
  assert.equal(page.win.count('pageshow'), 0);
});

test('the badge follows selection, ignores its own mutations and restores after a cached navigation', () => {
  const page = setup({ saved: 'peach-cat' });
  const theme = page.manager();
  const badge = page.first.querySelector(badgeSelector);
  page.flushMutations();
  const scans = page.overlayScans();

  page.select(page.second);
  page.flushMutations();
  assert.equal(page.frames.size, 1);
  page.flushFrame();
  page.flushMutations();
  assert.equal(page.second.querySelector(badgeSelector), badge);
  assert.equal(page.frames.size, 0);
  assert.equal(page.overlayScans(), scans);

  page.select(null);
  page.flushMutations();
  page.flushFrame();
  assert.equal(badge.parentNode, null);
  page.select(page.first);
  page.flushMutations();
  assert.equal(page.frames.size, 1);
  page.win.dispatchEvent(new Event('pagehide'));
  assert.equal(page.activeObservers(), 0);
  assert.equal(page.frames.size, 0);

  const restored = () => Object.assign(new Event('pageshow'), { persisted: true });
  page.win.dispatchEvent(restored());
  assert.equal(page.activeObservers(), 2);
  assert.equal(page.first.querySelector(badgeSelector), badge);
  theme.dispose();
  page.win.dispatchEvent(restored());
  assert.equal(page.activeObservers(), 0);
  assert.equal(page.root.querySelectorAll('.peach-cat-sticker').length, 0);
});

test('a late cloud overlay and its replacement or redrawn card receive exactly one cat', () => {
  const page = setup({ board: false });
  const decorations = createPeachCatDecorations({ document: page.doc, window: page.win });
  decorations.mount();
  decorations.mount();
  assert.equal(page.activeObservers(), 1);
  assert.equal(page.win.count('pagehide'), 1);

  const { card, overlay } = page.addOverlay();
  page.flushMutations();
  const cat = card.querySelector('.peach-cat-overlay-cat');
  assert.ok(cat);
  assert.equal(card.children.length, 1);
  assert.equal(page.overlayScans(), 2);

  card.replaceChildren(new Element('h2'));
  page.flushMutations();
  assert.equal(card.children.length, 2);
  assert.equal(card.querySelector('.peach-cat-overlay-cat'), cat);

  const replacement = new Element('div', { className: 'tatai-card' });
  overlay.replaceChildren(replacement);
  page.flushMutations();
  assert.equal(cat.parentNode, null);
  assert.equal(replacement.querySelectorAll('.peach-cat-overlay-cat').length, 1);

  page.body.append(page.composer, page.footer, page.list);
  page.flushMutations();
  assert.equal(page.activeObservers(), 2);
  assert.ok(page.first.querySelector(badgeSelector));
  decorations.dispose();
  decorations.dispose();
  assert.equal(page.root.querySelectorAll('.peach-cat-sticker').length, 0);
  assert.equal(page.activeObservers(), 0);
  assert.equal(page.win.count('pagehide'), 0);
  assert.equal(page.win.count('pageshow'), 0);
});

test('URL overrides and temporary selections take effect without writing preferences', () => {
  for (const [search, saved, expected] of [
    ['?theme=peach-cat', 'classic', 'peach-cat'],
    ['?theme=classic', 'peach-cat', 'classic'],
    ['?skin=peach-cat', 'classic', 'peach-cat'],
    ['?theme=unknown&skin=peach-cat', 'classic', 'peach-cat'],
    ['?theme=classic&skin=peach-cat', 'peach-cat', 'classic'],
    ['?theme=unknown&skin=', 'peach-cat', 'peach-cat'],
    ['?theme=unknown', 'damaged', 'classic'],
  ]) {
    const page = setup({ search, saved });
    const manager = page.manager();
    assert.equal(page.root.dataset.theme, expected, search);
    manager.set(expected === 'classic' ? 'peach-cat' : 'classic', { persist: false });
    assert.equal(page.stored.get(THEME_STORAGE_KEY), saved);
    manager.dispose();
  }
});

test('storage injection is honored and blocked reads or writes do not prevent switching', () => {
  const blocked = setup({ blocked: true });
  const manager = blocked.manager();
  assert.equal(manager.current(), 'classic');
  manager.set('peach-cat');
  assert.equal(blocked.root.dataset.theme, 'peach-cat');
  assert.equal(blocked.activeObservers(), 2);
  manager.dispose();

  const injected = setup({ blocked: true });
  const storage = {
    getItem(key) {
      assert.equal(key, 'tatai.ui.theme');
      return 'peach-cat';
    },
    setItem() { throw new Error('storage quota reached'); },
  };
  const customManager = injected.manager({ storage });
  assert.equal(customManager.current(), 'peach-cat');
  customManager.set('classic');
  assert.equal(injected.root.dataset.theme, 'classic');
  assert.equal(injected.activeObservers(), 0);
});

test('subscriptions receive changes after application and disposal cancels a pending mount', () => {
  const page = setup({ readyState: 'loading', saved: 'peach-cat' });
  const themes = page.manager();
  assert.equal(page.root.dataset.theme, 'peach-cat');
  assert.equal(page.doc.count('DOMContentLoaded'), 1);
  assert.equal(page.observers.length, 0);
  const seen = [];
  const off = themes.subscribe((id, theme) => seen.push([id, theme, page.root.dataset.theme]));
  themes.set('classic');
  assert.equal(page.doc.count('DOMContentLoaded'), 0);
  themes.set('classic');
  off();
  themes.set('peach-cat');
  assert.deepEqual(seen, [['classic', getTheme('classic'), 'classic']]);
  assert.equal(page.doc.count('DOMContentLoaded'), 1);

  themes.subscribe(() => seen.push('late'));
  themes.dispose();
  assert.equal(page.doc.count('DOMContentLoaded'), 0);
  page.ready();
  themes.set('classic');
  assert.equal(seen.length, 1);
  assert.equal(page.observers.length, 0);
  assert.equal(page.root.querySelectorAll('.peach-cat-sticker').length, 0);
});

test('peach-cat mounted after DOMContentLoaded can be disposed without leaving a listener', () => {
  const page = setup({ readyState: 'loading', search: '?theme=peach-cat' });
  const themes = page.manager();
  assert.equal(page.activeObservers(), 0);
  page.ready();
  assert.equal(page.activeObservers(), 2);
  assert.equal(page.stored.size, 0);
  themes.dispose();
  assert.equal(page.activeObservers(), 0);
  assert.equal(page.doc.count('DOMContentLoaded'), 0);
});

test('the native theme modules meet shell CSP and direct-page isolation', () => {
  for (const path of ['../web/local-skins/', '../web/skins/']) {
    assert.equal(existsSync(new URL(path, import.meta.url)), false, path);
  }
  const themeDir = new URL('../web/src/themes/', import.meta.url);
  const forbidden = [
    'RelayClient', 'RelayConnection', '/v1/client', 'tatai-relay', 'createRelayTransport',
    'PairingFlow', 'parsePairingFragment', 'pairingPage', 'relayEndpoint',
  ];
  const unsafe = /\b(?:innerHTML|outerHTML|insertAdjacentHTML)\b|\b(?:style|on[a-z]+)\s*=|\bsetAttribute(?:NS)?\s*\([^)]*['"](?:style|on[a-z]+)['"]|\b(?:eval|Function)\s*\(|\bset(?:Timeout|Interval)\s*\(\s*['"`]/i;
  for (const name of readdirSync(themeDir).filter((file) => file.endsWith('.js'))) {
    const source = readFileSync(new URL(name, themeDir), 'utf8');
    assert.doesNotMatch(source, unsafe, name);
    assert.doesNotMatch(source, /url\s*\(\s*['"]?https?:/i, name);
    for (const word of forbidden) assert.ok(!source.includes(word), `${name} contains ${word}`);
  }
});

function ruleDeclarations(source) {
  return new Map(Array.from(source.replace(/\/\*[\s\S]*?\*\//g, '').matchAll(/([^{}]+)\{([^{}]*)\}/g), ([, selector, body]) => [
    selector.trim(),
    new Map(Array.from(body.matchAll(/([\w-]+)\s*:\s*([^;]+);/g), ([, name, value]) => [name, value.trim()])),
  ]));
}

function mediaRules(query) {
  const match = [...css.matchAll(/^@media \(([^)]+)\) \{([\s\S]*?)^\}/gm)].find(([, condition]) => condition === query);
  assert.ok(match, query);
  return ruleDeclarations(match[2]);
}

test('every peach-cat style rule is scoped and the stylesheet has no external dependencies', () => {
  assert.doesNotMatch(css, /@import\b|url\s*\(|tower-skin-toggle|tower-overlay-skin-toggle|peach-cat-overlay-tools|data-tower-theme/i);
  const rules = ruleDeclarations(css);
  assert.ok(rules.size > 0);
  for (const selector of rules.keys()) {
    let withoutFunctions = selector;
    while (withoutFunctions.includes('(')) {
      const stripped = withoutFunctions.replace(/\([^()]*\)/g, '');
      assert.notEqual(stripped, withoutFunctions, selector);
      withoutFunctions = stripped;
    }
    for (const part of withoutFunctions.split(',')) {
      assert.match(part.trim(), /^html\[data-theme="peach-cat"\](?:$|[\s:.#\[])/);
    }
  }
});

test('system dark mode keeps settings, Worktree, quota and cloud controls readable', () => {
  const rules = ruleDeclarations(css);
  const worktree = rules.get(`${scope} :is(#worktree-detail, .worktree-detail, .quota-usage-backdrop)`);
  assert.equal(worktree?.get('color-scheme'), 'light');
  assert.equal(worktree?.get('--bg-surface'), 'var(--peach-surface)');
  assert.equal(worktree?.get('--text-primary'), 'var(--peach-ink)');
  assert.equal(worktree?.get('--quota-fill'), 'var(--peach-pink-deep)');

  const dark = mediaRules('prefers-color-scheme: dark');
  for (const target of ['.cn-modal-backdrop', '.cn-modal', '.worktree-detail', '.quota-usage-backdrop', '.tatai-card', '.computer-popover']) {
    const entry = [...dark].find(([selector]) => selector.split(/[\s,()]+/).includes(target));
    assert.ok(entry, target);
    const [, declarations] = entry;
    assert.equal(declarations.get('color-scheme'), 'light', target);
    assert.equal(declarations.get('--bg-surface'), 'var(--peach-surface)', target);
    assert.equal(declarations.get('--text-primary'), 'var(--peach-ink)', target);
    assert.equal(declarations.get('--text-secondary'), 'var(--peach-ink-soft)', target);
  }
  for (const [selector, background, color] of [
    ['.worktree-badge', '--peach-mac-peach', '--peach-ink'],
    ['.worktree-badge-readonly', '--peach-bg-stage', '--peach-ink-soft'],
    [':is(.worktree-alert, .worktree-badge-warning)', '--peach-mac-lemon', '--peach-ink'],
    ['.worktree-auto-merge-success', '--peach-mac-mint', '--peach-ink'],
    ['.quota-usage-modal .quota-window.alert strong', '--peach-mac-lemon', '--peach-ink'],
  ]) {
    const declarations = dark.get(`${scope} ${selector}`);
    assert.equal(declarations?.get('background'), `var(${background})`, selector);
    assert.equal(declarations?.get('color'), `var(${color})`, selector);
  }
  const selected = rules.get(`${scope} .cn-theme-card.is-active`);
  assert.equal(selected?.get('background'), 'var(--peach-pink-soft)');
  assert.equal(selected?.get('border'), 'var(--peach-outline)');
  assert.equal(selected?.get('box-shadow'), 'var(--peach-card-shadow)');
  assert.equal(rules.get(`${scope} .tatai-card`)?.has('padding-block-start'), false);
});

test('the mobile swipe tray is hidden at rest and clipped to the card while swiping', () => {
  const rules = mediaRules('max-width: 760px');
  const wrapper = `${scope} .task-swipe`;
  const idle = `${wrapper}:not(.swiping, .swiped)`;
  assert.equal(rules.get(wrapper)?.get('border-radius'), '14px');
  assert.equal(rules.get(wrapper)?.get('overflow'), 'hidden');
  assert.equal(rules.get(`${wrapper}:has(.task.selected)`)?.get('margin-top'), '14px');
  assert.equal(rules.get(idle)?.get('overflow'), 'visible');
  assert.equal(rules.get(`${idle} .task-swipe-tray`)?.get('display'), 'none');
  for (const [selector, declarations] of rules) {
    if (!selector.startsWith(wrapper)) continue;
    for (const property of declarations.keys()) assert.doesNotMatch(property, /^padding(?:-|$)/, selector);
  }
});
