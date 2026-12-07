import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';
import { runInNewContext } from 'node:vm';

const skinDir = new URL('../web/local-skins/peach-cat/', import.meta.url);
const css = readFileSync(new URL('skin.css', skinDir), 'utf8');
const script = readFileSync(new URL('skin.js', skinDir), 'utf8');

class Element extends EventTarget {
  dataset = {};
  attributes = new Map();
  parentNode = null;
  children = [];

  constructor(tag = 'div', id = '', className = '') {
    super();
    this.tag = tag;
    this.id = id;
    this.className = className;
  }

  setAttribute(name, value) {
    this.attributes.set(name, value);
  }

  append(node) {
    node.remove();
    node.parentNode = this;
    this.children.push(node);
  }

  before(node) {
    const parent = this.parentNode;
    node.remove();
    node.parentNode = parent;
    parent.children.splice(parent.children.indexOf(this), 0, node);
  }

  remove() {
    if (!this.parentNode) return;
    const siblings = this.parentNode.children;
    siblings.splice(siblings.indexOf(this), 1);
    this.parentNode = null;
  }

  querySelector(selector) {
    for (const child of this.children) {
      const matches = selector.startsWith('#')
        ? child.id === selector.slice(1)
        : selector.split('.').slice(1).every((name) => child.className.split(' ').includes(name));
      if (matches) return child;
      const match = child.querySelector(selector);
      if (match) return match;
    }
    return null;
  }

  // Parse the two HTML forms used by the skin to create stickers.
  set innerHTML(markup) {
    const stack = [new Element('fragment')];
    for (const match of markup.matchAll(/<(\/?)(svg|div|span)\b([^>]*)>/g)) {
      const [, closing, tag, attributes] = match;
      if (closing) {
        stack.pop();
        continue;
      }
      const node = new Element(tag, '', attributes.match(/class="([^"]+)"/)?.[1]);
      const hidden = attributes.match(/aria-hidden="([^"]+)"/)?.[1];
      if (hidden) node.setAttribute('aria-hidden', hidden);
      stack.at(-1).append(node);
      stack.push(node);
    }
    this.content = { firstElementChild: stack[0].children[0] };
  }

  insertAdjacentHTML(position, markup) {
    assert.equal(position, 'beforeend');
    const fragment = new Element('template');
    fragment.innerHTML = markup;
    this.append(fragment.content.firstElementChild);
  }
}

function setup({ name, route, search = '', saved, blocked = false, settings = true } = {}) {
  const window = new EventTarget();
  const document = new EventTarget();
  const root = new Element('html');
  const brand = new Element('div', '', 'brand-row');
  const searchButton = new Element('button', 'task-search-toggle');
  const settingsButton = new Element('button', 'open-settings');
  const newTask = new Element('button', 'new-task');
  const composer = new Element('div', 'composer-card');
  const footer = new Element('footer', '', 'sidebar-footer');
  const list = new Element('nav', 'list');
  const first = new Element('a', '', 'task selected');
  const second = new Element('a', '', 'task');
  for (const node of [brand, composer, footer, list]) root.append(node);
  brand.append(searchButton);
  if (settings) brand.append(settingsButton);
  brand.append(newTask);
  list.append(first);
  list.append(second);

  Object.assign(document, {
    documentElement: root,
    readyState: 'loading',
    querySelector(selector) {
      if (selector === 'meta[name="tower-local-skin"]') return name && { content: name };
      if (selector === 'meta[name="tower-local-skin-route"]') return route && { content: route };
      return root.querySelector(selector);
    },
    createElement: (tag) => new Element(tag),
    getElementById: (id) => root.querySelector('#' + id),
  });

  const key = `tower.localSkin.${name || 'peach-cat'}.enabled`;
  const stored = new Map(saved === undefined ? [] : [[key, saved]]);
  const localStorage = {
    getItem(item) {
      if (blocked) throw new Error('storage blocked');
      return stored.get(item) ?? null;
    },
    setItem(item, value) {
      if (blocked) throw new Error('storage blocked');
      stored.set(item, value);
    },
  };

  const history = {
    replaceState(...args) {
      assert.equal(this, history);
      return args;
    },
    pushState(...args) {
      assert.equal(this, history);
      return args;
    },
  };

  let observer;
  class MutationObserver {
    constructor(callback) {
      observer = this;
      this.callback = callback;
    }

    observe(target, options) {
      assert.equal(target, list);
      assert.equal(options.subtree, true);
      assert.equal(options.childList, true);
      assert.equal(options.attributes, true);
      assert.equal(options.attributeFilter.join(','), 'class');
      this.active = true;
    }

    disconnect() {
      this.active = false;
    }
  }

  let nextFrame = 0;
  const frames = new Map();
  const globals = {
    document, window, localStorage, history, location: { search }, URLSearchParams, MutationObserver,
    requestAnimationFrame(callback) {
      frames.set(++nextFrame, callback);
      return nextFrame;
    },
    cancelAnimationFrame(id) {
      assert.ok(frames.delete(id));
    },
  };

  const evaluate = () => runInNewContext(script, globals, { filename: 'skin.js' });
  evaluate();
  return {
    root, brand, searchButton, settingsButton, newTask, composer, footer, list, first, second,
    history, stored, key, frames, window, evaluate,
    ready() {
      document.readyState = 'interactive';
      document.dispatchEvent(new Event('DOMContentLoaded'));
      return document.getElementById('tower-skin-toggle');
    },
    mutate(...records) {
      assert.equal(observer.active, true);
      observer.callback(records);
    },
    flushFrame() {
      const callbacks = [...frames.values()];
      frames.clear();
      for (const callback of callbacks) callback();
    },
    observing: () => observer.active,
  };
}

test('skin assets are self-contained and all visual selectors are scoped', () => {
  assert.doesNotMatch(css + script, /https?:\/\/|@import\b|url\s*\(/i);
  const hideRule = /html:not\(\[data-local-theme="doodle-pink"\]\) \.peach-cat-sticker\s*\{\s*display: none !important;\s*\}/;
  assert.match(css, hideRule);
  const rules = css.replace(hideRule, '').matchAll(/([^{}]+)\{/g);
  for (const [, tail] of rules) {
    const selector = tail.trim();
    if (selector.startsWith('@media ')) continue;
    // Reject an unscoped selector after a top-level comma as well.
    let withoutFunctions = selector;
    while (withoutFunctions.includes('(')) {
      const stripped = withoutFunctions.replace(/\([^()]*\)/g, '');
      assert.notEqual(stripped, withoutFunctions, 'Unbalanced selector: ' + selector);
      withoutFunctions = stripped;
    }
    for (const part of withoutFunctions.split(',')) {
      assert.match(part.trim(), /^html\[data-local-theme="doodle-pink"\](?:$|[\s:.#\[])/);
    }
  }
});

function ruleDeclarations(source) {
  return new Map(
    Array.from(source.matchAll(/([^{}]+)\{([^{}]*)\}/g), ([, selector, body]) => [
      selector.trim(),
      new Map(Array.from(body.matchAll(/([\w-]+)\s*:\s*([^;]+);/g), ([, name, value]) => [name, value.trim()])),
    ]),
  );
}

test('the peach skin keeps Worktree and quota text readable in system dark mode', () => {
  const scope = 'html[data-local-theme="doodle-pink"]';
  const containers = ruleDeclarations(css).get(`${scope} :is(#worktree-detail, .worktree-detail, .quota-usage-backdrop)`);
  assert.ok(containers);
  for (const [name, value] of Object.entries({
    'color-scheme': 'light',
    '--bg-canvas': 'var(--peach-bg-canvas)',
    '--bg-surface': 'var(--peach-surface)',
    '--bg-muted': 'var(--peach-bg-stage)',
    '--bg-hover': 'var(--peach-pink-pale)',
    '--border-subtle': '#F2DCE5',
    '--border-default': '#DCC1D0',
    '--border-strong': '#B891AA',
    '--text-primary': 'var(--peach-ink)',
    '--text-secondary': 'var(--peach-ink-soft)',
    '--text-tertiary': 'var(--peach-ink-soft)',
    '--status-run': 'var(--peach-ink)',
    '--blue-50': 'var(--peach-mac-sky)',
    '--quota-fill': 'var(--peach-pink-deep)',
  })) {
    assert.equal(containers.get(name), value, name);
  }

  const darkBlock = css.match(/^@media \(prefers-color-scheme: dark\) \{([\s\S]*?)^\}/m);
  assert.ok(darkBlock);
  const darkRules = ruleDeclarations(darkBlock[1]);
  for (const [selector, background, color] of [
    ['.worktree-badge', '--peach-mac-peach', '--peach-ink'],
    ['.worktree-badge-readonly', '--peach-bg-stage', '--peach-ink-soft'],
    [':is(.worktree-alert, .worktree-badge-warning)', '--peach-mac-lemon', '--peach-ink'],
    ['.worktree-auto-merge-success', '--peach-mac-mint', '--peach-ink'],
    ['.quota-usage-modal .quota-window.alert strong', '--peach-mac-lemon', '--peach-ink'],
  ]) {
    const rule = darkRules.get(`${scope} ${selector}`);
    assert.ok(rule, selector);
    assert.equal(rule.get('background'), `var(${background})`, selector);
    assert.equal(rule.get('color'), `var(${color})`, selector);
  }
});

test('the mobile tray is hidden while idle and clipped to the card while swiping', () => {
  const mobileBlock = css.match(/^@media \(max-width: 760px\) \{([\s\S]*?)^\}/m);
  assert.ok(mobileBlock);
  const rules = ruleDeclarations(mobileBlock[1]);
  const wrapper = 'html[data-local-theme="doodle-pink"] .task-swipe';
  const idle = `${wrapper}:not(.swiping, .swiped)`;
  assert.equal(rules.get(wrapper)?.get('border-radius'), '14px');
  assert.equal(rules.get(wrapper)?.get('overflow'), 'hidden');
  assert.equal(rules.get(`${wrapper}:has(.task.selected)`)?.get('margin-top'), '14px');
  assert.equal(rules.get(idle)?.get('overflow'), 'visible');
  assert.equal(rules.get(`${idle} .task-swipe-tray`)?.get('display'), 'none');
  for (const [selector, declarations] of rules) {
    if (!selector.startsWith(wrapper) || selector.endsWith(' .task-swipe-tray')) continue;
    for (const property of declarations.keys()) {
      assert.doesNotMatch(property, /^padding(?:-|$)/, selector);
    }
  }
});

test('head initialization applies the theme synchronously and honors stored or explicit classic mode', () => {
  const fresh = setup();
  assert.equal(fresh.root.dataset.localTheme, 'doodle-pink');
  assert.equal(fresh.root.dataset.localSkin, 'peach-cat');
  assert.equal(fresh.brand.querySelector('#tower-skin-toggle'), null);

  const saved = setup({ name: 'custom', saved: '0' });
  assert.equal(saved.root.dataset.localSkin, 'custom');
  assert.equal(saved.root.dataset.localTheme, 'classic');

  const explicit = setup({ search: '?task=abc&skin=classic', saved: '1' });
  assert.equal(explicit.root.dataset.localTheme, 'classic');
  assert.equal(explicit.stored.get(explicit.key), '1');
  assert.equal(setup({ blocked: true }).root.dataset.localTheme, 'doodle-pink');
});

test('the top-bar button toggles theme and persists preference with or without settings present', () => {
  const page = setup();
  const button = page.ready();
  assert.deepEqual(page.brand.children, [page.searchButton, button, page.settingsButton, page.newTask]);
  assert.equal(button.textContent, '🐱');
  assert.equal(button.attributes.get('aria-pressed'), 'true');
  assert.match(button.title, /点击切回经典原版/);
  button.dispatchEvent(new Event('click'));
  assert.equal(button.textContent, '🧊');
  assert.equal(button.attributes.get('aria-pressed'), 'false');
  assert.match(button.title, /点击切换蜜桃金点猫皮肤/);
  assert.equal(page.root.dataset.localTheme, 'classic');
  assert.equal(page.stored.get(page.key), '0');
  button.dispatchEvent(new Event('click'));
  assert.equal(button.textContent, '🐱');
  assert.equal(page.root.dataset.localTheme, 'doodle-pink');
  assert.equal(page.stored.get(page.key), '1');

  const fallback = setup({ settings: false, blocked: true });
  const fallbackButton = fallback.ready();
  assert.deepEqual(fallback.brand.children, [fallback.searchButton, fallbackButton, fallback.newTask]);
  fallbackButton.dispatchEvent(new Event('click'));
  assert.equal(fallback.root.dataset.localTheme, 'classic');
});

test('dedicated routes rewrite only board navigation for both History methods', () => {
  const route = '/skin/peach-cat';
  const page = setup({ route });
  for (const method of ['replaceState', 'pushState']) {
    const wrapped = page.history[method];
    page.evaluate();
    assert.equal(page.history[method], wrapped);
    const state = { draft: true };
    for (const [url, expected] of [
      ['/', route],
      ['/?task=abc', route + '?task=abc'],
      ['/tasks/abc', route + '/tasks/abc'],
      ['/api/tasks', '/api/tasks'],
      ['/assets/example.js', '/assets/example.js'],
      [route, route],
      ['#bottom', '#bottom'],
      [null, null],
    ]) {
      assert.deepEqual(page.history[method](state, '', url), [state, '', expected]);
    }
    assert.deepEqual(page.history[method](state, ''), [state, '']);
    for (const other of [setup(), setup({ route: '/other' })]) {
      assert.deepEqual(other.history[method](state, '', '/?task=abc'), [state, '', '/?task=abc']);
    }
  }
});

test('three hidden-from-AT SVGs mount and one badge follows selection without an observer loop', () => {
  const page = setup();
  page.ready();
  page.evaluate();
  const peeking = page.composer.querySelector('.peach-cat-peeking');
  const sleeping = page.footer.querySelector('.peach-cat-sleeping');
  const badge = page.first.querySelector('.peach-cat-selected-badge');
  for (const sticker of [peeking, sleeping, badge]) {
    assert.equal(sticker.tag, 'svg');
    assert.equal(sticker.attributes.get('aria-hidden'), 'true');
    assert.match(sticker.className, /\bpeach-cat-sticker\b/);
  }
  assert.equal(page.composer.children.length, 1);
  assert.equal(page.footer.children.length, 1);

  page.first.className = 'task';
  page.second.className = 'task selected';
  page.mutate({ type: 'attributes', target: page.first });
  page.mutate({ type: 'attributes', target: page.second });
  assert.equal(page.frames.size, 1);
  page.flushFrame();
  assert.equal(page.first.children.length, 0);
  assert.deepEqual(page.second.children, [badge]);
  page.mutate({ type: 'childList', addedNodes: [badge], removedNodes: [badge] });
  assert.equal(page.frames.size, 0);

  page.second.remove();
  page.mutate({ type: 'childList', addedNodes: [], removedNodes: [page.second] });
  page.flushFrame();
  assert.equal(badge.parentNode, null);

  page.mutate({ type: 'attributes', target: page.first });
  assert.equal(page.frames.size, 1);
  page.window.dispatchEvent(new Event('pagehide'));
  assert.equal(page.observing(), false);
  assert.equal(page.frames.size, 0);
  page.first.className = 'task selected';
  page.window.dispatchEvent(Object.assign(new Event('pageshow'), { persisted: true }));
  assert.equal(page.observing(), true);
  assert.deepEqual(page.first.children, [badge]);
});
