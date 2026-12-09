const SVG_NS = 'http://www.w3.org/2000/svg';
const OVERLAY_CARD = '.tatai-overlay > .tatai-card';
const BOARD_ANCHORS = '#composer-card, .sidebar-footer, #list, .tatai-overlay';
const STICKER_HOSTS = `#composer-card, .sidebar-footer, ${OVERLAY_CARD}`;

function placeSticker(sticker, host) {
  if (!host) sticker.remove();
  else if (sticker.parentNode !== host) host.append(sticker);
}

export function createPeachCatDecorations({ document: doc = globalThis.document, window: win = globalThis } = {}) {
  function svgElement(tag, attributes, ...children) {
    const element = doc.createElementNS(SVG_NS, tag);
    for (const [name, value] of Object.entries(attributes)) element.setAttribute(name, value);
    element.append(...children);
    return element;
  }

  function catFace() {
    return [
      svgElement('path', { d: 'M22 26L19 7L35 17ZM61 17L77 7L74 26Z', fill: '#F5C078', stroke: '#3B2338', 'stroke-width': '2.5', 'stroke-linejoin': 'round' }),
      svgElement('path', { d: 'M24 22L23 13L31 18ZM65 18L73 13L72 22Z', fill: '#FFB3C6' }),
      svgElement('path', { d: 'M18 46C18 24 29 14 48 14S78 24 78 46Z', fill: '#FFF8EE', stroke: '#3B2338', 'stroke-width': '2.5', 'stroke-linejoin': 'round' }),
      svgElement('path', { d: 'M24 26C31 16 65 16 72 26C63 23 33 23 24 26Z', fill: '#F6C886' }),
      svgElement('path', { d: 'M43 16.5V22M48 15.5V22.5M53 16.5V22', stroke: '#D98E43', 'stroke-width': '2.2', 'stroke-linecap': 'round' }),
      svgElement('g', { fill: '#52C7A4', stroke: '#3B2338', 'stroke-width': '2' },
        svgElement('circle', { cx: '35', cy: '31', r: '4.8' }),
        svgElement('circle', { cx: '61', cy: '31', r: '4.8' }),
      ),
      svgElement('g', { fill: '#FFFFFF' },
        svgElement('circle', { cx: '33.5', cy: '29.4', r: '1.7' }),
        svgElement('circle', { cx: '59.5', cy: '29.4', r: '1.7' }),
      ),
      svgElement('g', { fill: '#FFA6C1', opacity: '.85' },
        svgElement('ellipse', { cx: '26.5', cy: '36.5', rx: '4.2', ry: '2.2' }),
        svgElement('ellipse', { cx: '69.5', cy: '36.5', rx: '4.2', ry: '2.2' }),
      ),
      svgElement('polygon', { points: '45.8,33.5 50.2,33.5 48,36.2', fill: '#FF7EA8' }),
      svgElement('path', { d: 'M42.5 38.2C44 40.5 47 40.2 48 37.8C49 40.2 52 40.5 53.5 38.2', fill: 'none', stroke: '#3B2338', 'stroke-width': '2', 'stroke-linecap': 'round' }),
    ];
  }

  function peekingCat(position, speech) {
    const wrapper = doc.createElement('div');
    wrapper.className = `peach-cat-sticker ${position}`;
    wrapper.setAttribute('aria-hidden', 'true');

    const caption = doc.createElement('span');
    caption.className = 'peach-cat-speech';
    caption.textContent = speech;
    wrapper.append(
      svgElement('svg', { class: 'peach-cat-sticker peach-cat-peeking', 'aria-hidden': 'true', viewBox: '0 0 96 60' },
        ...catFace(),
        svgElement('g', { fill: '#FFF8EE', stroke: '#3B2338', 'stroke-width': '2.5' },
          svgElement('ellipse', { cx: '24', cy: '48', rx: '9', ry: '6.5' }),
          svgElement('ellipse', { cx: '72', cy: '48', rx: '9', ry: '6.5' }),
        ),
        svgElement('path', { d: 'M21 48V51M24 48.5V51.5M27 48V51M69 48V51M72 48.5V51.5M75 48V51', stroke: '#3B2338', 'stroke-width': '1.6', 'stroke-linecap': 'round' }),
        svgElement('path', { d: 'M66 13L72 9L71 16Z', fill: '#FF90B0', stroke: '#3B2338', 'stroke-width': '1.8', 'stroke-linejoin': 'round' }),
        svgElement('circle', { cx: '66', cy: '13.5', r: '2.2', fill: '#FFF2AD', stroke: '#3B2338', 'stroke-width': '1.6' }),
      ),
      caption,
    );
    return wrapper;
  }

  function sleepingCat() {
    return svgElement('svg', { class: 'peach-cat-sticker peach-cat-sleeping', 'aria-hidden': 'true', viewBox: '0 0 88 52' },
      svgElement('path', { d: 'M70 39C79 39 84 31 80 25C77 21 71 24 72 30', fill: '#F5C078', stroke: '#3B2338', 'stroke-width': '2.4', 'stroke-linecap': 'round' }),
      svgElement('ellipse', { cx: '45', cy: '36', rx: '28', ry: '14', fill: '#FFF8EE', stroke: '#3B2338', 'stroke-width': '2.4' }),
      svgElement('path', { d: 'M27 27C36 20 58 21 67 30C61 33 39 33 27 27Z', fill: '#F6C886' }),
      svgElement('path', { d: 'M40 24L42 29M47 23L48 29M54 25L53 30', fill: 'none', stroke: '#D98E43', 'stroke-width': '2', 'stroke-linecap': 'round' }),
      svgElement('circle', { cx: '24', cy: '33', r: '13.5', fill: '#FFF8EE', stroke: '#3B2338', 'stroke-width': '2.4' }),
      svgElement('path', { d: 'M13 24L11 12L21 19ZM27 19L35 12L35 24Z', fill: '#F5C078', stroke: '#3B2338', 'stroke-width': '2.3', 'stroke-linejoin': 'round' }),
      svgElement('path', { d: 'M14 21L13.5 16L18 19.5ZM29.5 19.5L33 16L33 21.5Z', fill: '#FFB3C6' }),
      svgElement('path', { d: 'M21 22.5V25.5M24 22V25.5M27 22.5V25.5', stroke: '#D98E43', 'stroke-width': '1.8', 'stroke-linecap': 'round' }),
      svgElement('path', { d: 'M16.5 32.5C18 34.5 20.5 34.5 21.5 32.5M26.5 32.5C28 34.5 30.5 34.5 31.5 32.5', fill: 'none', stroke: '#3B2338', 'stroke-width': '2', 'stroke-linecap': 'round' }),
      svgElement('g', { fill: '#FFB0C7', opacity: '.85' },
        svgElement('ellipse', { cx: '15', cy: '36', rx: '2.6', ry: '1.5' }),
        svgElement('ellipse', { cx: '33', cy: '36', rx: '2.6', ry: '1.5' }),
      ),
      svgElement('polygon', { points: '22.8,35 25.2,35 24,36.8', fill: '#FF7CA3' }),
      svgElement('text', { x: '2', y: '13', fill: '#DF5E85', 'font-size': '9', 'font-weight': '900' },
        'zZ',
      ),
    );
  }

  const overlayCats = new Map();
  let composerCat;
  let footerCat;
  let badge;
  let list;
  let listObserver;
  let bodyObserver;
  let frame = null;

  function syncBadge() {
    frame = null;
    placeSticker(badge, list?.querySelector('.task.selected'));
  }

  function cancelBadgeFrame() {
    if (frame === null) return;
    win.cancelAnimationFrame(frame);
    frame = null;
  }

  function syncDecorations() {
    placeSticker(composerCat, doc.getElementById('composer-card'));
    placeSticker(footerCat, doc.querySelector('.sidebar-footer'));

    const nextList = doc.getElementById('list');
    if (list !== nextList) {
      listObserver.disconnect();
      cancelBadgeFrame();
      list = nextList;
      if (list) {
        listObserver.observe(list, { childList: true, subtree: true, attributes: true, attributeFilter: ['class'] });
      }
      syncBadge();
    }

    const cards = new Set(doc.querySelectorAll(OVERLAY_CARD));
    for (const [card, sticker] of overlayCats) {
      if (cards.has(card)) continue;
      sticker.remove();
      overlayCats.delete(card);
    }
    for (const card of cards) {
      if (!overlayCats.has(card)) {
        overlayCats.set(card, peekingCat('peach-cat-overlay-cat', '喵～门口我来守，PIN 你来输！'));
      }
      placeSticker(overlayCats.get(card), card);
    }
  }

  function changesStickerHost({ target, addedNodes, removedNodes }) {
    if (target.matches?.(STICKER_HOSTS)) {
      // A host can lose its sticker when its contents are redrawn.
      return removedNodes.length > 0 ||
        Array.from(addedNodes).some((node) => !node.matches?.('.peach-cat-sticker'));
    }
    if (target.matches?.('.tatai-overlay')) return true;
    return [...addedNodes, ...removedNodes].some((node) =>
      node.matches?.(BOARD_ANCHORS) || node.querySelector?.(BOARD_ANCHORS));
  }

  function observePage() {
    bodyObserver.observe(doc.body, { childList: true, subtree: true });
    syncDecorations();
  }

  function pausePage() {
    bodyObserver.disconnect();
    listObserver.disconnect();
    list = undefined;
    cancelBadgeFrame();
  }

  function restorePage(event) {
    if (event.persisted) observePage();
  }

  return {
    mount() {
      if (bodyObserver || !doc?.body) return;
      composerCat = peekingCat('peach-cat-peeking-wrap', '喵～今天也要写无 Bug 的代码！');
      footerCat = sleepingCat();
      badge = svgElement('svg', {
        class: 'peach-cat-sticker peach-cat-selected-badge',
        'aria-hidden': 'true',
        viewBox: '17 4 62 48',
      }, ...catFace());

      listObserver = new win.MutationObserver((records) => {
        // Moving the badge produces its own child-list records.
        const changed = records.some((record) => record.type === 'attributes'
          ? record.target !== badge
          : [...record.addedNodes, ...record.removedNodes].some((node) => node !== badge));
        if (changed && frame === null) frame = win.requestAnimationFrame(syncBadge);
      });
      bodyObserver = new win.MutationObserver((records) => {
        if (records.some(changesStickerHost)) syncDecorations();
      });
      observePage();
      win.addEventListener('pagehide', pausePage);
      win.addEventListener('pageshow', restorePage);
    },
    dispose() {
      if (!bodyObserver) return;
      pausePage();
      win.removeEventListener('pagehide', pausePage);
      win.removeEventListener('pageshow', restorePage);
      composerCat.remove();
      footerCat.remove();
      badge.remove();
      for (const sticker of overlayCats.values()) sticker.remove();
      overlayCats.clear();
      composerCat = footerCat = badge = undefined;
      listObserver = bodyObserver = undefined;
    },
  };
}
