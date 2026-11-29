const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const {test} = require('node:test');
const {legacy} = require('./harness/frontend.cjs');

const ROOT = path.resolve(__dirname, '..');
const bundleCode = legacy('overlays.js', 'overlay-bindings.js');

function matchesSimple(el, part) {
  if (!el) return false;
  let rest = part.trim();
  if (!rest) return false;
  const tagMatch = /^[a-z0-9-]+/i.exec(rest);
  if (tagMatch) {
    if (el.tagName !== tagMatch[0].toUpperCase()) return false;
    rest = rest.slice(tagMatch[0].length);
  }
  for (const m of rest.matchAll(/#([a-z0-9_-]+)/gi)) {
    if (el.id !== m[1]) return false;
  }
  for (const m of rest.matchAll(/\.([a-z0-9_-]+)/gi)) {
    if (!el.classList.contains(m[1])) return false;
  }
  return true;
}

function matchesBranch(el, branch) {
  const parts = branch.trim().split(/\s+/).filter(Boolean);
  if (!parts.length || !matchesSimple(el, parts[parts.length - 1])) return false;
  let cur = el.parentNode;
  for (let i = parts.length - 2; i >= 0; i--) {
    let matched = false;
    while (cur) {
      if (matchesSimple(cur, parts[i])) {
        matched = true;
        cur = cur.parentNode;
        break;
      }
      cur = cur.parentNode;
    }
    if (!matched) return false;
  }
  return true;
}

function matchesSelector(el, selector) {
  for (const branch of selector.split(',')) {
    if (matchesBranch(el, branch)) return true;
  }
  return false;
}

function makeEl(tag, {id = '', clientWidth = 0, clientHeight = 0, offsetWidth = 0, offsetHeight = 0} = {}) {
  const classes = new Set();
  const listeners = new Map();
  const el = {
    tagName: tag.toUpperCase(),
    id,
    parentNode: null,
    children: [],
    style: {transform: ''},
    src: '',
    alt: '',
    textContent: '',
    hidden: false,
    clientWidth,
    clientHeight,
    offsetWidth,
    offsetHeight,
    listeners,
    classList: {
      add(...cs) { for (const c of cs) classes.add(c); },
      remove(...cs) { for (const c of cs) classes.delete(c); },
      toggle(c, on) {
        const next = on === undefined ? !classes.has(c) : !!on;
        if (next) classes.add(c); else classes.delete(c);
        return next;
      },
      contains(c) { return classes.has(c); },
    },
    setAttribute() {},
    removeAttribute(name) { if (name === 'src') this.src = ''; },
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(fn);
    },
    dispatch(type, event = {}) {
      const ev = {
        target: this,
        currentTarget: this,
        defaultPrevented: false,
        propagationStopped: false,
        preventDefault() { this.defaultPrevented = true; },
        stopPropagation() { this.propagationStopped = true; },
        ...event,
      };
      for (const fn of [...(listeners.get(type) || [])]) fn(ev);
      return ev;
    },
    closest(sel) {
      let cur = this;
      while (cur) {
        if (matchesSelector(cur, sel)) return cur;
        cur = cur.parentNode;
      }
      return null;
    },
    focus() {},
  };
  return el;
}

function createHarness({viewW = 400, viewH = 800, imgW = 360, imgH = 240, omitGeometry = false} = {}) {
  let now = 100000;
  const FakeDate = Object.assign(function FakeDate(...args) {
    return new Date(...args);
  }, {
    now: () => now,
  });

  const controls = new Map();
  const docListeners = new Map();
  const winListeners = new Map();
  const histEntries = [{state: {sbNav: 'detail'}, url: '/?task=demo'}];
  let histIndex = 0;

  const box = makeEl('div', {
    id: 'lightbox',
    clientWidth: omitGeometry ? 0 : viewW,
    clientHeight: omitGeometry ? 0 : viewH,
  });
  box.hidden = true;
  if (!omitGeometry) {
    box.getBoundingClientRect = () => ({left: 0, top: 0, width: viewW, height: viewH, right: viewW, bottom: viewH});
  }

  const image = makeEl('img', {
    id: 'lightbox-image',
    offsetWidth: omitGeometry ? 0 : imgW,
    offsetHeight: omitGeometry ? 0 : imgH,
  });
  image.parentNode = box;

  const closeBtn = makeEl('button', {id: 'lightbox-close'});
  closeBtn.parentNode = box;
  const prevBtn = makeEl('button', {id: 'lightbox-prev'});
  prevBtn.hidden = true;
  prevBtn.parentNode = box;
  const nextBtn = makeEl('button', {id: 'lightbox-next'});
  nextBtn.hidden = true;
  nextBtn.parentNode = box;
  const caption = makeEl('div', {id: 'lightbox-caption'});
  caption.hidden = true;
  caption.parentNode = box;

  for (const el of [box, image, closeBtn, prevBtn, nextBtn, caption]) {
    controls.set(el.id, el);
  }

  const getEl = id => {
    if (!controls.has(id)) {
      const el = makeEl('div', {id});
      if (['new-task-modal', 'settings-panel', 'detail-more-menu', 'question-panel'].includes(id)) {
        el.hidden = true;
      }
      controls.set(id, el);
    }
    return controls.get(id);
  };

  const history = {
    get length() { return histEntries.length; },
    get state() { return histEntries[histIndex]?.state ?? null; },
    pushState(state, _title, url) {
      histEntries.length = histIndex + 1;
      histEntries.push({state: state == null ? null : structuredClone(state), url: String(url)});
      histIndex = histEntries.length - 1;
    },
    back() { if (histIndex > 0) histIndex--; },
  };

  const scope = {
    Math, Number, String, Array, Object, Boolean, Date: FakeDate,
    location: {pathname: '/', search: '?task=demo'},
    history,
    draft: null,
    $: getEl,
    document: {
      addEventListener(type, fn) {
        if (!docListeners.has(type)) docListeners.set(type, []);
        docListeners.get(type).push(fn);
      },
    },
  };
  if (!omitGeometry) {
    scope.window = {
      innerWidth: viewW,
      innerHeight: viewH,
      addEventListener(type, fn) {
        if (!winListeners.has(type)) winListeners.set(type, []);
        winListeners.get(type).push(fn);
      },
    };
  }

  vm.createContext(scope);
  vm.runInContext(bundleCode, scope);

  const dispatchDoc = (type, event = {}) => {
    const ev = {
      defaultPrevented: false,
      propagationStopped: false,
      preventDefault() { this.defaultPrevented = true; },
      stopPropagation() { this.propagationStopped = true; },
      ...event,
    };
    for (const fn of [...(docListeners.get(type) || [])]) fn(ev);
    return ev;
  };

  const advanceTime = ms => { now += ms; };

  const openSampleGallery = () => {
    scope.openLightbox('/img/1.png', 'pic-1', [
      {src: '/img/1.png', alt: 'pic-1'},
      {src: '/img/2.png', alt: 'pic-2'},
    ], 0);
  };

  return {scope, getEl, box, image, closeBtn, prevBtn, nextBtn, dispatchDoc, advanceTime, openSampleGallery};
}

function parseTransform(transform) {
  if (!transform) return {tx: 0, ty: 0, scale: 1};
  const m = /^translate3d\((-?[\d.]+)px,(-?[\d.]+)px,0\)\s+scale\(([\d.]+)\)$/.exec(transform.trim());
  assert.ok(m, `unexpected transform format: "${transform}"`);
  return {tx: Number(m[1]), ty: Number(m[2]), scale: Number(m[3])};
}

test('clicking #lightbox-image or backdrop closes #lightbox immediately without toggling .actual', () => {
  const h = createHarness();
  h.openSampleGallery();
  assert.equal(h.box.hidden, false);

  h.box.dispatch('click', {target: h.image});
  assert.equal(h.box.hidden, true, 'clicking #lightbox-image must immediately close #lightbox');
  assert.equal(h.box.classList.contains('actual'), false, 'clicking #lightbox-image must never add .actual');
  assert.equal(h.box.classList.contains('is-zoomed'), false);
  assert.equal(h.image.style.transform, '');

  // Re-open: nav buttons step images without closing; backdrop click closes
  h.openSampleGallery();
  h.nextBtn.dispatch('click');
  assert.equal(h.box.hidden, false);
  assert.equal(h.image.src, '/img/2.png');

  h.box.dispatch('click', {target: h.box});
  assert.equal(h.box.hidden, true, 'clicking #lightbox backdrop must close #lightbox');
});

test('2-finger pinch scales to scale(2), adds .is-zoomed, suppresses synthetic click and gallery swipe', () => {
  const h = createHarness({viewW: 400, viewH: 800, imgW: 360, imgH: 240});
  h.openSampleGallery();

  h.box.dispatch('touchstart', {
    target: h.image,
    touches: [{clientX: 150, clientY: 400}, {clientX: 250, clientY: 400}],
  });
  const moveEv = h.box.dispatch('touchmove', {
    target: h.image,
    touches: [{clientX: 100, clientY: 400}, {clientX: 300, clientY: 400}],
  });
  assert.equal(moveEv.defaultPrevented, true, 'pinch touchmove must preventDefault');

  h.box.dispatch('touchend', {target: h.image, touches: [], changedTouches: [{clientX: 300, clientY: 400}]});

  assert.equal(h.box.hidden, false);
  assert.equal(h.box.classList.contains('is-zoomed'), true);
  assert.equal(h.box.classList.contains('actual'), false);
  assert.equal(h.image.style.transform, 'translate3d(0px,0px,0) scale(2)');

  // Synthetic click immediately after touchend must be suppressed
  h.box.dispatch('click', {target: h.image});
  assert.equal(h.box.hidden, false, 'synthetic click right after pinch must not close lightbox');

  // Horizontal 1-finger swipe while zoomed must NOT step gallery
  h.advanceTime(400);
  h.box.dispatch('touchstart', {target: h.image, touches: [{clientX: 280, clientY: 400}]});
  h.box.dispatch('touchend', {target: h.image, touches: [], changedTouches: [{clientX: 120, clientY: 400}]});
  assert.equal(h.image.src, '/img/1.png', 'gallery swipe must be suppressed while zoomed');

  // Stepping to next image resets zoom cleanly
  h.nextBtn.dispatch('click');
  assert.equal(h.image.src, '/img/2.png');
  assert.equal(h.image.style.transform, '');
  assert.equal(h.box.classList.contains('is-zoomed'), false);
});

test('1-finger pan while zoomed updates translate3d, suppresses trailing click, and clean tap closes & resets transform', () => {
  const h = createHarness({omitGeometry: true});
  h.openSampleGallery();

  // Pinch symmetrically around (0, 0) (when geometry is omitted center is 0,0) -> scale(2)
  h.box.dispatch('touchstart', {
    target: h.image,
    touches: [{clientX: -50, clientY: 0}, {clientX: 50, clientY: 0}],
  });
  h.box.dispatch('touchmove', {
    target: h.image,
    touches: [{clientX: -100, clientY: 0}, {clientX: 100, clientY: 0}],
  });
  h.box.dispatch('touchend', {target: h.image, touches: [], changedTouches: []});
  assert.equal(h.image.style.transform, 'translate3d(0px,0px,0) scale(2)');

  h.advanceTime(350);

  // 1-finger pan by (+40, +30)
  h.box.dispatch('touchstart', {target: h.image, touches: [{clientX: 200, clientY: 300}]});
  const panEv = h.box.dispatch('touchmove', {target: h.image, touches: [{clientX: 240, clientY: 330}]});
  assert.equal(panEv.defaultPrevented, true, '1-finger pan touchmove while zoomed must preventDefault');
  h.box.dispatch('touchend', {target: h.image, touches: [], changedTouches: [{clientX: 240, clientY: 330}]});

  assert.equal(h.image.style.transform, 'translate3d(40px,30px,0) scale(2)');

  // Trailing synthetic click right after drag must be suppressed
  h.box.dispatch('click', {target: h.image});
  assert.equal(h.box.hidden, false, 'trailing click after pan drag must not close lightbox');

  // After 350ms, a clean single tap closes #lightbox and resets style.transform to ''
  h.advanceTime(350);
  h.box.dispatch('touchstart', {target: h.image, touches: [{clientX: 200, clientY: 300}]});
  h.box.dispatch('touchend', {target: h.image, touches: [], changedTouches: [{clientX: 200, clientY: 300}]});
  h.box.dispatch('click', {target: h.image});

  assert.equal(h.box.hidden, true, 'clean tap while zoomed must close #lightbox');
  assert.equal(h.image.style.transform, '', 'closing #lightbox must reset style.transform');
  assert.equal(h.box.classList.contains('is-zoomed'), false);
});

test('pinching below 1x snaps back cleanly to 1x on touchend, and 2->1 finger lift re-anchors without jumping', () => {
  const h = createHarness({viewW: 400, viewH: 800, imgW: 360, imgH: 240});
  h.openSampleGallery();

  // Pinch below 1x (0.8x)
  h.box.dispatch('touchstart', {
    target: h.image,
    touches: [{clientX: 150, clientY: 400}, {clientX: 250, clientY: 400}],
  });
  h.box.dispatch('touchmove', {
    target: h.image,
    touches: [{clientX: 160, clientY: 400}, {clientX: 240, clientY: 400}],
  });
  assert.equal(parseTransform(h.image.style.transform).scale, 0.8);
  assert.equal(h.box.classList.contains('is-zoomed'), false);

  h.box.dispatch('touchend', {target: h.image, touches: [], changedTouches: []});
  assert.equal(h.image.style.transform, '', 'pinch below 1x must snap back cleanly to scale=1 on touchend');
  assert.equal(h.box.hidden, false);

  // Synthetic click after sub-1x pinch is still suppressed
  h.box.dispatch('click', {target: h.image});
  assert.equal(h.box.hidden, false);

  // 2-finger pinch to 2x, lift one finger leaving finger at (100, 400), then drag +25,+15 without jumping
  h.advanceTime(400);
  h.box.dispatch('touchstart', {
    target: h.image,
    touches: [{clientX: 150, clientY: 400}, {clientX: 250, clientY: 400}],
  });
  h.box.dispatch('touchmove', {
    target: h.image,
    touches: [{clientX: 100, clientY: 400}, {clientX: 300, clientY: 400}],
  });
  // Lift second finger first -> 1 finger still down at (100, 400)
  h.box.dispatch('touchend', {
    target: h.image,
    touches: [{clientX: 100, clientY: 400}],
    changedTouches: [{clientX: 300, clientY: 400}],
  });
  // Drag remaining finger by (+25, +15)
  h.box.dispatch('touchmove', {
    target: h.image,
    touches: [{clientX: 125, clientY: 415}],
  });
  assert.equal(h.image.style.transform, 'translate3d(25px,15px,0) scale(2)', 'lifting one finger must re-anchor pan without jump');

  h.box.dispatch('touchend', {target: h.image, touches: [], changedTouches: [{clientX: 125, clientY: 415}]});
  assert.equal(h.image.style.transform, 'translate3d(25px,15px,0) scale(2)');
});

test('desktop wheel zooms in/out, mouse drag pans when zoomed (clamped to bounds), and clean click closes', () => {
  const h = createHarness({viewW: 400, viewH: 800, imgW: 360, imgH: 240});
  h.openSampleGallery();

  const wheelEv = h.box.dispatch('wheel', {
    target: h.image,
    ctrlKey: true,
    deltaY: -70,
    clientX: 200,
    clientY: 400,
  });
  assert.equal(wheelEv.defaultPrevented, true, 'wheel on open lightbox must preventDefault');
  const zoomed = parseTransform(h.image.style.transform);
  assert.ok(zoomed.scale > 1.5, `expected wheel zoom scale > 1.5, got ${zoomed.scale}`);
  assert.equal(h.box.classList.contains('is-zoomed'), true);

  // Mouse drag pans when zoomed and sets is-panning while dragging
  const downEv = h.box.dispatch('mousedown', {target: h.image, button: 0, clientX: 200, clientY: 400});
  assert.equal(downEv.defaultPrevented, true, 'mousedown while zoomed must preventDefault to avoid native image drag');

  h.dispatchDoc('mousemove', {clientX: 250, clientY: 430});
  assert.equal(h.box.classList.contains('is-panning'), true);
  const panned = parseTransform(h.image.style.transform);
  assert.equal(panned.tx, 50);
  assert.equal(panned.ty, 30);

  // Excessive drag is clamped to layout pan bounds
  h.dispatchDoc('mousemove', {clientX: 1200, clientY: 1400});
  const clamped = parseTransform(h.image.style.transform);
  const expectedMaxX = Math.max((360 * (clamped.scale - 1)) / 2, (360 * clamped.scale - 400) / 2);
  const expectedMaxY = Math.max((240 * (clamped.scale - 1)) / 2, (240 * clamped.scale - 800) / 2);
  assert.ok(Math.abs(clamped.tx - expectedMaxX) < 0.05, `tx ${clamped.tx} must clamp to ${expectedMaxX}`);
  assert.ok(Math.abs(clamped.ty - expectedMaxY) < 0.05, `ty ${clamped.ty} must clamp to ${expectedMaxY}`);

  h.dispatchDoc('mouseup', {clientX: 1200, clientY: 1400});
  assert.equal(h.box.classList.contains('is-panning'), false);

  // Click immediately following mouse drag is suppressed
  h.box.dispatch('click', {target: h.image});
  assert.equal(h.box.hidden, false, 'click immediately after mouse drag must not close lightbox');

  // Wheel zooming back out resets to 1x
  h.box.dispatch('wheel', {target: h.image, ctrlKey: true, deltaY: 200, clientX: 200, clientY: 400});
  assert.equal(h.image.style.transform, '');
  assert.equal(h.box.classList.contains('is-zoomed'), false);

  // Zoom in again, wait past suppression, then clean click (no drag) closes #lightbox
  h.box.dispatch('wheel', {target: h.image, ctrlKey: true, deltaY: -70, clientX: 200, clientY: 400});
  assert.equal(h.box.classList.contains('is-zoomed'), true);
  h.advanceTime(300);
  h.box.dispatch('mousedown', {target: h.image, button: 0, clientX: 200, clientY: 400});
  h.dispatchDoc('mousemove', {clientX: 202, clientY: 401});
  h.dispatchDoc('mouseup', {clientX: 202, clientY: 401});
  h.box.dispatch('click', {target: h.image});
  assert.equal(h.box.hidden, true, 'clean click on #lightbox-image while zoomed must close #lightbox');
  assert.equal(h.image.style.transform, '');
});

test('Safari GestureEvent handles macOS trackpad pinch, snaps sub-1x, and avoids double-zoom with iOS touch or ctrl-wheel', () => {
  const h = createHarness({viewW: 400, viewH: 800, imgW: 360, imgH: 240});
  h.openSampleGallery();

  // 1) Desktop macOS Safari: gesturestart -> gesturechange(scale: 2) -> gestureend
  const gs = h.box.dispatch('gesturestart', {target: h.image, scale: 1, clientX: 200, clientY: 400});
  assert.equal(gs.defaultPrevented, true, 'gesturestart must preventDefault');

  const gc = h.box.dispatch('gesturechange', {target: h.image, scale: 2, clientX: 200, clientY: 400});
  assert.equal(gc.defaultPrevented, true, 'gesturechange must preventDefault');
  assert.equal(h.image.style.transform, 'translate3d(0px,0px,0) scale(2)');
  assert.equal(h.box.classList.contains('is-zoomed'), true);

  // Concurrent ctrl-wheel while Safari gesture is active must NOT double-zoom
  const wDuring = h.box.dispatch('wheel', {target: h.image, ctrlKey: true, deltaY: -70, clientX: 200, clientY: 400});
  assert.equal(wDuring.defaultPrevented, true);
  assert.equal(h.image.style.transform, 'translate3d(0px,0px,0) scale(2)', 'ctrl-wheel must not double-zoom during active Safari gesture');

  const ge = h.box.dispatch('gestureend', {target: h.image, scale: 2});
  assert.equal(ge.defaultPrevented, true, 'gestureend must preventDefault');
  assert.equal(h.image.style.transform, 'translate3d(0px,0px,0) scale(2)');

  // Trailing synthetic click right after gestureend is suppressed
  h.box.dispatch('click', {target: h.image});
  assert.equal(h.box.hidden, false, 'synthetic click right after Safari gestureend must be suppressed');

  // 2) Sub-1x Safari gesture snaps back cleanly to 1x on gestureend
  h.nextBtn.dispatch('click'); // resets zoom to 1x
  assert.equal(h.image.style.transform, '');
  h.box.dispatch('gesturestart', {target: h.image, scale: 1, clientX: 200, clientY: 400});
  h.box.dispatch('gesturechange', {target: h.image, scale: 0.8, clientX: 200, clientY: 400});
  assert.equal(parseTransform(h.image.style.transform).scale, 0.8);
  h.box.dispatch('gestureend', {target: h.image, scale: 0.8});
  assert.equal(h.image.style.transform, '', 'Safari gesture below 1x must snap back to scale=1 on gestureend');
  assert.equal(h.box.classList.contains('is-zoomed'), false);

  // 3) iOS Safari: concurrent 2-finger touch pinch + GestureEvent must preventDefault without double-multiplying
  h.advanceTime(400);
  h.box.dispatch('touchstart', {
    target: h.image,
    touches: [{clientX: 150, clientY: 400}, {clientX: 250, clientY: 400}],
  });
  const iosGs = h.box.dispatch('gesturestart', {target: h.image, scale: 1, clientX: 200, clientY: 400});
  assert.equal(iosGs.defaultPrevented, true, 'iOS gesturestart during touch must still preventDefault');

  h.box.dispatch('touchmove', {
    target: h.image,
    touches: [{clientX: 100, clientY: 400}, {clientX: 300, clientY: 400}],
  });
  const iosGc = h.box.dispatch('gesturechange', {target: h.image, scale: 2, clientX: 200, clientY: 400});
  assert.equal(iosGc.defaultPrevented, true, 'iOS gesturechange during touch must still preventDefault');
  assert.equal(h.image.style.transform, 'translate3d(0px,0px,0) scale(2)', 'iOS GestureEvent must not double-zoom alongside 2-finger touch pinch');

  h.box.dispatch('gestureend', {target: h.image, scale: 2});
  h.box.dispatch('touchend', {target: h.image, touches: [], changedTouches: []});
  assert.equal(h.image.style.transform, 'translate3d(0px,0px,0) scale(2)');

  // 4) Closing lightbox mid-Safari-gesture clears gesture state so wheel works after reopen
  h.box.dispatch('gesturestart', {target: h.image, scale: 1, clientX: 200, clientY: 400});
  h.closeBtn.dispatch('click');
  assert.equal(h.box.hidden, true);
  h.openSampleGallery();
  h.box.dispatch('wheel', {target: h.image, ctrlKey: true, deltaY: -70, clientX: 200, clientY: 400});
  assert.ok(parseTransform(h.image.style.transform).scale > 1.5, 'wheel zoom must work cleanly after closing mid-Safari-gesture');
});

test('compiled CSS in assets/dashboard.html sets touch-action:none and overflow:hidden on .lightbox while preserving viewport zoom locks', () => {
  const builtHtml = fs.readFileSync(path.join(ROOT, 'assets/dashboard.html'), 'utf8');
  const metaMatch = builtHtml.match(/<meta\s+name="viewport"\s+content="([^"]+)"/i);
  assert.ok(metaMatch, 'viewport meta tag must exist');
  assert.match(metaMatch[1], /\bmaximum-scale=1\b/, 'viewport meta must preserve maximum-scale=1');

  const styleMatch = /<style>([\s\S]*?)<\/style>/.exec(builtHtml);
  assert.ok(styleMatch, 'built assets/dashboard.html must contain inline <style>');
  const topCss = styleMatch[1].replace(/@media[^{]*\{(?:[^{}]*\{[^}]*\})*[^}]*\}/g, '');

  const ruleBody = selector => {
    const escaped = selector.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
    const re = new RegExp(`(?:^|\\n)\\s*${escaped}\\s*\\{([^}]*)\\}`, 'g');
    const bodies = [];
    let m;
    while ((m = re.exec(topCss))) bodies.push(m[1]);
    assert.ok(bodies.length > 0, `compiled CSS must define top-level rule for ${selector}`);
    return bodies.join(';');
  };
  const hasDecl = (body, prop, value) => {
    const p = prop.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
    const v = value.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
    return new RegExp(`(?:^|;)\\s*${p}\\s*:\\s*${v}\\s*(?:;|$)`).test(body);
  };

  assert.ok(hasDecl(ruleBody(':root'), 'touch-action', 'manipulation'), ':root must keep touch-action:manipulation');

  const lbBody = ruleBody('.lightbox');
  assert.ok(hasDecl(lbBody, 'touch-action', 'none'), '.lightbox must set touch-action:none');
  assert.ok(hasDecl(lbBody, 'overflow', 'hidden'), '.lightbox must set overflow:hidden');

  const lbImgBody = ruleBody('.lightbox img');
  assert.ok(hasDecl(lbImgBody, 'cursor', 'zoom-out'), '.lightbox img must set cursor:zoom-out');
  assert.ok(hasDecl(lbImgBody, 'transform-origin', 'center center'), '.lightbox img must set transform-origin:center center');
  assert.ok(hasDecl(lbImgBody, 'will-change', 'transform'), '.lightbox img must set will-change:transform');

  const lbZoomedImg = ruleBody('.lightbox.is-zoomed img');
  assert.ok(hasDecl(lbZoomedImg, 'cursor', 'grab'), '.lightbox.is-zoomed img must set cursor:grab');
});

test('mobile horizontal swipe switches photos with drag follow, fast flick, boundary clamp, and cancels cleanly', () => {
  const h = createHarness({viewW: 400, viewH: 800, imgW: 360, imgH: 240});
  h.scope.openLightbox('/img/1.png', '图片 1', [
    {src: '/img/1.png', alt: '图片 1'},
    {src: '/img/2.png', alt: '图片 2'},
    {src: '/img/3.png', alt: '图片 3'},
  ], 0, {swipe: true});

  assert.equal(h.image.src, '/img/1.png');
  assert.equal(h.getEl('lightbox-caption').textContent, '1 / 3 · 图片 1');

  // At first photo, swiping right applies 0.28x edge resistance and snaps back without wrapping to 3/3
  h.box.dispatch('touchstart', {target: h.image, touches: [{clientX: 120, clientY: 400}]});
  const edgeMove = h.box.dispatch('touchmove', {target: h.image, touches: [{clientX: 220, clientY: 402}]});
  assert.equal(edgeMove.defaultPrevented, true, 'horizontal swipe touchmove must preventDefault');
  assert.equal(h.box.classList.contains('is-swiping'), true);
  assert.equal(h.image.style.transform, 'translate3d(28px,0,0)', 'first-photo right drag must use 0.28x rubber-band');
  h.box.dispatch('touchend', {target: h.image, touches: [], changedTouches: [{clientX: 220, clientY: 402}]});
  assert.equal(h.image.src, '/img/1.png', 'swiping right on first photo must stay on first photo');
  assert.equal(h.image.style.transform, '');
  assert.equal(h.box.classList.contains('is-swiping'), false);

  // Trailing synthetic click right after edge bounce must not close lightbox
  h.box.dispatch('click', {target: h.image});
  assert.equal(h.box.hidden, false);

  // Swipe left (>= 40px) follows finger 1:1 and advances to photo 2/3
  h.advanceTime(400);
  h.box.dispatch('touchstart', {target: h.image, touches: [{clientX: 280, clientY: 400}]});
  const dragLeft = h.box.dispatch('touchmove', {target: h.image, touches: [{clientX: 210, clientY: 404}]});
  assert.equal(dragLeft.defaultPrevented, true);
  assert.equal(h.image.style.transform, 'translate3d(-70px,0,0)');
  h.box.dispatch('touchend', {target: h.image, touches: [], changedTouches: [{clientX: 210, clientY: 404}]});
  assert.equal(h.image.src, '/img/2.png');
  assert.equal(h.getEl('lightbox-caption').textContent, '2 / 3 · 图片 2');
  assert.equal(h.image.style.transform, '');

  // Fast flick left (28px in 40ms -> velocity 0.7 px/ms) advances to photo 3/3
  h.advanceTime(400);
  h.box.dispatch('touchstart', {target: h.image, touches: [{clientX: 220, clientY: 400}]});
  h.advanceTime(40);
  h.box.dispatch('touchmove', {target: h.image, touches: [{clientX: 192, clientY: 402}]});
  h.box.dispatch('touchend', {target: h.image, touches: [], changedTouches: [{clientX: 192, clientY: 402}]});
  assert.equal(h.image.src, '/img/3.png');
  assert.equal(h.getEl('lightbox-caption').textContent, '3 / 3 · 图片 3');

  // At last photo, swiping left rubber-bands and stays on 3/3
  h.advanceTime(400);
  h.box.dispatch('touchstart', {target: h.image, touches: [{clientX: 260, clientY: 400}]});
  h.box.dispatch('touchmove', {target: h.image, touches: [{clientX: 160, clientY: 400}]});
  assert.equal(h.image.style.transform, 'translate3d(-28px,0,0)');
  h.box.dispatch('touchend', {target: h.image, touches: [], changedTouches: [{clientX: 160, clientY: 400}]});
  assert.equal(h.image.src, '/img/3.png');

  // Swipe right returns to photo 2/3
  h.advanceTime(400);
  h.box.dispatch('touchstart', {target: h.image, touches: [{clientX: 140, clientY: 400}]});
  h.box.dispatch('touchmove', {target: h.image, touches: [{clientX: 210, clientY: 402}]});
  h.box.dispatch('touchend', {target: h.image, touches: [], changedTouches: [{clientX: 210, clientY: 402}]});
  assert.equal(h.image.src, '/img/2.png');

  // Vertical drag locks to Y axis and does NOT switch photos; touchcancel mid-swipe resets transform cleanly
  h.advanceTime(400);
  h.box.dispatch('touchstart', {target: h.image, touches: [{clientX: 200, clientY: 300}]});
  const vertMove = h.box.dispatch('touchmove', {target: h.image, touches: [{clientX: 206, clientY: 360}]});
  assert.equal(vertMove.defaultPrevented, false);
  h.box.dispatch('touchend', {target: h.image, touches: [], changedTouches: [{clientX: 250, clientY: 360}]});
  assert.equal(h.image.src, '/img/2.png', 'vertical gesture must not switch photos');

  h.advanceTime(400);
  h.box.dispatch('touchstart', {target: h.image, touches: [{clientX: 260, clientY: 400}]});
  h.box.dispatch('touchmove', {target: h.image, touches: [{clientX: 190, clientY: 400}]});
  assert.equal(h.image.style.transform, 'translate3d(-70px,0,0)');
  h.box.dispatch('touchcancel', {target: h.image, touches: [], changedTouches: [{clientX: 190, clientY: 400}]});
  assert.equal(h.image.style.transform, '', 'touchcancel must reset drag transform');
  assert.equal(h.image.src, '/img/2.png');
});

test('swipe gallery is scoped strictly to same-message photos and composer #pending-photos, not cross-message or swipe:false galleries', () => {
  const h = createHarness({viewW: 400, viewH: 800, imgW: 360, imgH: 240});

  const makeDomNode = (tag, {id = '', cls = [], src = '', alt = ''} = {}) => {
    const node = makeEl(tag, {id});
    for (const c of cls) node.classList.add(c);
    node.src = src;
    node.currentSrc = src;
    node.alt = alt;
    node.querySelector = sel => node.querySelectorAll(sel)[0] || null;
    node.querySelectorAll = sel => {
      const out = [];
      const walk = cur => {
        for (const ch of cur.children || []) {
          if (matchesSelector(ch, sel)) out.push(ch);
          walk(ch);
        }
      };
      walk(node);
      return out;
    };
    return node;
  };
  const append = (parent, child) => { child.parentNode = parent; parent.children.push(child); return child; };

  // Build #messages with two separate .message blocks
  const messagesEl = makeDomNode('div', {id: 'messages'});
  const msg1 = append(messagesEl, makeDomNode('section', {cls: ['message', 'user']}));
  const msg1Img1 = append(msg1, makeDomNode('img', {src: '/m1/a.jpg', alt: '图A'}));
  append(msg1, makeDomNode('img', {src: '/m1/b.jpg', alt: '图B'}));
  const msg2 = append(messagesEl, makeDomNode('section', {cls: ['message', 'user']}));
  append(msg2, makeDomNode('img', {src: '/m2/c.jpg', alt: '图C'}));

  // Clicking msg1Img1 opens 2-photo gallery strictly for msg1 (excludes msg2's 图C)
  h.dispatchDoc('click', {target: msg1Img1});
  assert.equal(h.box.hidden, false);
  assert.equal(h.getEl('lightbox-caption').textContent, '1 / 2 · 图A');
  h.box.dispatch('touchstart', {target: h.image, touches: [{clientX: 280, clientY: 400}]});
  h.box.dispatch('touchmove', {target: h.image, touches: [{clientX: 200, clientY: 400}]});
  h.box.dispatch('touchend', {target: h.image, touches: [], changedTouches: [{clientX: 200, clientY: 400}]});
  assert.equal(h.image.src, '/m1/b.jpg');
  // Another left swipe clamps at msg1's 2nd photo and never jumps into msg2
  h.advanceTime(400);
  h.box.dispatch('touchstart', {target: h.image, touches: [{clientX: 280, clientY: 400}]});
  h.box.dispatch('touchmove', {target: h.image, touches: [{clientX: 200, clientY: 400}]});
  h.box.dispatch('touchend', {target: h.image, touches: [], changedTouches: [{clientX: 200, clientY: 400}]});
  assert.equal(h.image.src, '/m1/b.jpg');
  h.closeBtn.dispatch('click');

  // Build #pending-photos with 3 staged composer photos
  const pendingWrap = makeDomNode('div', {id: 'pending-photos'});
  const tile1 = append(pendingWrap, makeDomNode('div', {cls: ['pending-photo']}));
  append(tile1, makeDomNode('img', {src: 'blob:draft-1', alt: '草稿图1.png'}));
  const tile2 = append(pendingWrap, makeDomNode('div', {cls: ['pending-photo']}));
  const draftImg2 = append(tile2, makeDomNode('img', {src: 'blob:draft-2', alt: '草稿图2.png'}));
  const tile3 = append(pendingWrap, makeDomNode('div', {cls: ['pending-photo']}));
  append(tile3, makeDomNode('img', {src: 'blob:draft-3', alt: '草稿图3.png'}));

  // Clicking 2nd composer photo opens 3-photo swipeable gallery starting at 2 / 3
  h.dispatchDoc('click', {target: draftImg2});
  assert.equal(h.box.hidden, false);
  assert.equal(h.image.src, 'blob:draft-2');
  assert.equal(h.getEl('lightbox-caption').textContent, '2 / 3 · 草稿图2.png');

  h.box.dispatch('touchstart', {target: h.image, touches: [{clientX: 280, clientY: 400}]});
  h.box.dispatch('touchmove', {target: h.image, touches: [{clientX: 200, clientY: 400}]});
  h.box.dispatch('touchend', {target: h.image, touches: [], changedTouches: [{clientX: 200, clientY: 400}]});
  assert.equal(h.image.src, 'blob:draft-3');
  assert.equal(h.getEl('lightbox-caption').textContent, '3 / 3 · 草稿图3.png');

  h.advanceTime(400);
  h.box.dispatch('touchstart', {target: h.image, touches: [{clientX: 120, clientY: 400}]});
  h.box.dispatch('touchmove', {target: h.image, touches: [{clientX: 210, clientY: 400}]});
  h.box.dispatch('touchend', {target: h.image, touches: [], changedTouches: [{clientX: 210, clientY: 400}]});
  assert.equal(h.image.src, 'blob:draft-2');
  h.closeBtn.dispatch('click');

  // Non-scoped gallery ({swipe: false}, e.g. file preview directory) disables touch swipe while keeping button nav
  h.scope.openLightbox('/fp/1.png', '1.png', [
    {src: '/fp/1.png', alt: '1.png'},
    {src: '/fp/2.png', alt: '2.png'},
  ], 0, {swipe: false});
  h.box.dispatch('touchstart', {target: h.image, touches: [{clientX: 280, clientY: 400}]});
  const noSwipeMove = h.box.dispatch('touchmove', {target: h.image, touches: [{clientX: 180, clientY: 400}]});
  assert.equal(noSwipeMove.defaultPrevented, false);
  assert.equal(h.image.style.transform, '');
  h.box.dispatch('touchend', {target: h.image, touches: [], changedTouches: [{clientX: 180, clientY: 400}]});
  assert.equal(h.image.src, '/fp/1.png', 'touch swipe must stay disabled when swipe:false');
  h.nextBtn.dispatch('click');
  assert.equal(h.image.src, '/fp/2.png', 'explicit button nav still works');
});

test('continuous 3-slide carousel moves adjacent neighbor in lockstep during drag and smoothly settles on release', () => {
  const h = createHarness({viewW: 400, viewH: 800, imgW: 360, imgH: 240});
  const prevImg = h.getEl('lightbox-prev-img');
  const nextImg = h.getEl('lightbox-next-img');
  prevImg.hidden = true;
  nextImg.hidden = true;
  const rafQueue = [];
  const timerQueue = [];
  h.scope.requestAnimationFrame = fn => { rafQueue.push(fn); return rafQueue.length; };
  h.scope.setTimeout = (fn, ms) => { timerQueue.push({fn, ms}); return timerQueue.length; };
  h.scope.clearTimeout = () => {};

  h.scope.openLightbox('/c/1.png', '图 1', [
    {src: '/c/1.png', alt: '图 1'},
    {src: '/c/2.png', alt: '图 2'},
    {src: '/c/3.png', alt: '图 3'},
  ], 0, {swipe: true});

  // Neighbor preloaded off-screen to the right at +416px (400 + 16)
  assert.equal(prevImg.hidden, true);
  assert.equal(nextImg.hidden, false);
  assert.equal(nextImg.src, '/c/2.png');
  assert.equal(nextImg.style.transform, 'translate3d(416px,0,0)');

  // Dragging left by -100px moves current to -100px and next neighbor into view at +316px
  h.box.dispatch('touchstart', {target: h.image, touches: [{clientX: 280, clientY: 400}]});
  h.box.dispatch('touchmove', {target: h.image, touches: [{clientX: 180, clientY: 402}]});
  assert.equal(h.image.style.transform, 'translate3d(-100px,0,0)');
  assert.equal(nextImg.style.transform, 'translate3d(316px,0,0)');

  // Releasing swaps active image to /c/2.png starting at +316px while outgoing /c/1.png starts at -100px
  h.box.dispatch('touchend', {target: h.image, touches: [], changedTouches: [{clientX: 180, clientY: 402}]});
  assert.equal(h.image.src, '/c/2.png');
  assert.equal(h.image.style.transform, 'translate3d(316px,0,0)', 'incoming slide must hand off from exact release position');
  assert.equal(prevImg.src, '/c/1.png');
  assert.equal(prevImg.style.transform, 'translate3d(-100px,0,0)', 'outgoing slide must hand off from exact release position');
  assert.equal(rafQueue.length, 1);

  // Next frame triggers GPU settle transition to 0px / -416px
  rafQueue.shift()();
  assert.equal(h.box.classList.contains('is-settling'), true);
  assert.equal(h.image.style.transform, 'translate3d(0px,0,0)');
  assert.equal(prevImg.style.transform, 'translate3d(-416px,0,0)');

  // Settle completion cleans up transition class, resets active transform, and preloads both neighbors (1 & 3)
  assert.equal(timerQueue.length, 1);
  timerQueue.shift().fn();
  assert.equal(h.box.classList.contains('is-settling'), false);
  assert.equal(h.image.style.transform, '');
  assert.equal(prevImg.src, '/c/1.png');
  assert.equal(prevImg.style.transform, 'translate3d(-416px,0,0)');
  assert.equal(nextImg.src, '/c/3.png');
  assert.equal(nextImg.style.transform, 'translate3d(416px,0,0)');
});

test('outside pointerdown closes detail-more popover and swallows trailing click to prevent click-through', () => {
  const h = createHarness();
  const wrap = h.getEl('detail-more-wrap');
  wrap.contains = () => false;
  const menu = h.getEl('detail-more-menu');
  const btn = h.getEl('detail-more-btn');
  menu.hidden = true;
  h.scope.toggleDetailMore();
  assert.equal(menu.hidden, false);

  const outsideTarget = makeEl('a', {id: 'task-underneath'});
  let immediateStopped = false;
  const pdEv = h.dispatchDoc('pointerdown', {
    type: 'pointerdown',
    target: outsideTarget,
    clientX: 120,
    clientY: 220,
    stopImmediatePropagation() { immediateStopped = true; },
  });
  assert.equal(menu.hidden, true, 'outside pointerdown must close detail-more menu');
  assert.equal(pdEv.defaultPrevented, true, 'outside pointerdown must preventDefault');
  assert.equal(pdEv.propagationStopped, true, 'outside pointerdown must stopPropagation');
  assert.equal(immediateStopped, true);

  // Trailing synthetic click 60ms later at the same tap position must be swallowed
  h.advanceTime(60);
  let clickImmediateStopped = false;
  const clickEv = h.dispatchDoc('click', {
    type: 'click',
    target: outsideTarget,
    clientX: 122,
    clientY: 221,
    stopImmediatePropagation() { clickImmediateStopped = true; },
  });
  assert.equal(clickEv.defaultPrevented, true, 'trailing click after outside dismiss must be swallowed');
  assert.equal(clickEv.propagationStopped, true);
  assert.equal(clickImmediateStopped, true);

  // Subsequent intentional tap after guard clears works normally
  h.advanceTime(50);
  const nextClick = h.dispatchDoc('click', {
    type: 'click',
    target: outsideTarget,
    clientX: 122,
    clientY: 221,
  });
  assert.equal(nextClick.defaultPrevented, false, 'subsequent intentional tap must not be blocked');
});
