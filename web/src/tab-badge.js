// Dynamic browser tab unread badge & active session title: updates both the SVG favicon
// (red count badge at top-right: 1..9 exact digit, 10+ as "9+") and `document.title`
// (mobile active session -> clean session name; desktop -> "[ (N) ] Session · Tower"; list -> "[ (N) ] Tower").

const BASE_TOWER_SVG_INNER = [
  "<defs>",
  "<linearGradient id='bg' x1='0' y1='0' x2='0' y2='1'><stop offset='0%' stop-color='#1c2945'/><stop offset='100%' stop-color='#0a1224'/></linearGradient>",
  "<radialGradient id='glow' cx='50%' cy='38%' r='52%'><stop offset='0%' stop-color='#29adfa' stop-opacity='.26'/><stop offset='100%' stop-color='#1a4d99' stop-opacity='0'/></radialGradient>",
  "</defs>",
  "<rect x='.5' y='.5' width='23' height='23' rx='5.2' fill='url(#bg)' stroke='#ffffff' stroke-opacity='.14' stroke-width='.6'/>",
  "<rect x='.5' y='.5' width='23' height='23' rx='5.2' fill='url(#glow)'/>",
  "<g transform='translate(2.64 2.64) scale(.78)'>",
  "<polygon points='5.5,6.6 18.5,6.6 16.3,11 7.7,11' fill='#38bdf8' fill-opacity='.38' stroke='#f8fafc' stroke-width='1.8' stroke-linejoin='round'/>",
  "<path d='M10 6.6L10.5 11M14 6.6L13.5 11' stroke='#f8fafc' stroke-width='1.3' stroke-linecap='round'/>",
  "<path d='M4.3 6.6H19.7M12 6.6V3.6M9 11L7.3 20.4M15 11L16.7 20.4M8.3 14.8H15.7M5.2 20.4H18.8' stroke='#f8fafc' stroke-width='1.8' stroke-linecap='round' stroke-linejoin='round'/>",
  "<circle cx='12' cy='2.2' r='1.35' fill='#56dcff'/>",
  "</g>",
].join('');

export function buildTowerFaviconDataUri(rawCount = 0) {
  const count = Number.isFinite(Number(rawCount)) ? Math.max(0, Math.floor(Number(rawCount))) : 0;
  let badgeSvg = '';
  if (count > 0 && count <= 9) {
    badgeSvg = [
      "<circle cx='17.6' cy='6.4' r='6.1' fill='#ef4444' stroke='#0a1224' stroke-width='1.3'/>",
      `<text x='17.6' y='6.7' text-anchor='middle' dominant-baseline='central' fill='#ffffff' font-family='system-ui,-apple-system,BlinkMacSystemFont,sans-serif' font-size='8.8' font-weight='800'>${count}</text>`,
    ].join('');
  } else if (count > 9) {
    badgeSvg = [
      "<rect x='9.6' y='0.4' width='14' height='11.8' rx='5.9' fill='#ef4444' stroke='#0a1224' stroke-width='1.2'/>",
      "<text x='16.6' y='6.6' text-anchor='middle' dominant-baseline='central' fill='#ffffff' font-family='system-ui,-apple-system,BlinkMacSystemFont,sans-serif' font-size='7.4' font-weight='800'>9+</text>",
    ].join('');
  }
  const svg = `<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24'>${BASE_TOWER_SVG_INNER}${badgeSvg}</svg>`;
  return `data:image/svg+xml,${encodeURIComponent(svg)}`;
}

export function countAttentionTasks(tasks) {
  if (!Array.isArray(tasks)) return 0;
  let count = 0;
  for (const task of tasks) {
    if (!task || task.board_archived) continue;
    if (
      task.unread
      || task.needs_approval
      || Number(task.pending_approvals) > 0
      || task.awaiting
      || task.needs_input
    ) {
      count += 1;
    }
  }
  return count;
}

export function formatTabTitle(rawCount = 0, baseTitle = 'Tower', activeTitle = '', options = {}) {
  const count = Number.isFinite(Number(rawCount)) ? Math.max(0, Math.floor(Number(rawCount))) : 0;
  const cleanBase = String(baseTitle || 'Tower').replace(/^\(\d+\+?\)\s*/, '').trim() || 'Tower';
  const cleanActive = String(activeTitle || '').replace(/\s+/g, ' ').trim();
  const prefix = count > 0 ? `(${count > 99 ? '99+' : count}) ` : '';
  if (options?.compact && (!cleanActive || options.showConnectionInSession)) {
    if (options.connectionStatus === 'loading') return `${prefix}🟡 ${cleanBase}`;
    if (options.connectionStatus === 'error') return `${prefix}🔴 ${cleanBase} · 离线`;
    if (!cleanActive && options.connectionStatus === 'online') return `${prefix}🟢 ${cleanBase}`;
  }
  if (!cleanActive) {
    return `${prefix}${cleanBase}`;
  }
  if (options?.compact) {
    return cleanActive;
  }
  return `${prefix}${cleanActive} · ${cleanBase}`;
}

export function createTabBadge({
  document: doc = globalThis.document,
  window: win = globalThis.window,
  basePath = '',
  baseTitle = 'Tower',
  showConnectionInSession = false,
} = {}) {
  let mounted = false;
  let currentCount = 0;
  let currentPageTitle = '';
  let currentConnectionStatus = '';
  let compactOverride = null;
  let svgLink = null;
  let altLink = null;
  let mqBound = false;
  const cleanBase = String(basePath || '').replace(/\/+$/, '');

  function isCompactViewport() {
    if (typeof compactOverride === 'boolean') return compactOverride;
    try {
      return Boolean(typeof win?.matchMedia === 'function' && win.matchMedia('(max-width:760px)').matches);
    } catch {
      return false;
    }
  }

  function applyTitle() {
    const expectedTitle = formatTabTitle(currentCount, baseTitle, currentPageTitle, {
      compact: isCompactViewport(),
      connectionStatus: currentConnectionStatus,
      showConnectionInSession,
    });
    if (doc && doc.title !== expectedTitle) {
      doc.title = expectedTitle;
    }
    return expectedTitle;
  }

  function findHeadLinks() {
    if (!doc?.head) return [];
    if (typeof doc.head.querySelectorAll === 'function') {
      return [...doc.head.querySelectorAll('link')];
    }
    return Array.isArray(doc.head.children)
      ? doc.head.children.filter((n) => String(n.tagName || '').toUpperCase() === 'LINK')
      : [];
  }

  function setLinkAttr(node, name, val) {
    node[name] = val;
    node.setAttribute?.(name, val);
  }

  function mount() {
    if (!mqBound && typeof win?.matchMedia === 'function') {
      try {
        const mq = win.matchMedia('(max-width:760px)');
        if (typeof mq?.addEventListener === 'function') {
          mq.addEventListener('change', applyTitle);
          mqBound = true;
        }
      } catch {
        // ignore stub matchMedia without listener support
      }
    }
    if (!doc?.head) return;
    const links = findHeadLinks();
    svgLink = links.find((l) => (l.getAttribute?.('rel') || l.rel) === 'icon' && ((l.getAttribute?.('type') || l.type || '').includes('svg') || String(l.getAttribute?.('href') || l.href || '').startsWith('data:image/svg+xml'))) || null;
    altLink = links.find((l) => {
      const rel = l.getAttribute?.('rel') || l.rel || '';
      return rel === 'alternate icon' || rel === 'x-Static-icon';
    }) || null;
    const touchLink = links.find((l) => (l.getAttribute?.('rel') || l.rel) === 'apple-touch-icon') || null;

    if (!svgLink) {
      svgLink = doc.createElement('link');
      setLinkAttr(svgLink, 'rel', 'icon');
      setLinkAttr(svgLink, 'type', 'image/svg+xml');
      setLinkAttr(svgLink, 'href', buildTowerFaviconDataUri(currentCount));
      doc.head.append(svgLink);
    }
    if (!altLink) {
      altLink = doc.createElement('link');
      setLinkAttr(altLink, 'rel', currentCount > 0 ? 'x-Static-icon' : 'alternate icon');
      setLinkAttr(altLink, 'type', 'image/x-icon');
      setLinkAttr(altLink, 'href', `${cleanBase}/favicon.ico`);
      doc.head.append(altLink);
    }
    if (!touchLink) {
      const apple = doc.createElement('link');
      setLinkAttr(apple, 'rel', 'apple-touch-icon');
      setLinkAttr(apple, 'type', 'image/png');
      setLinkAttr(apple, 'href', `${cleanBase}/apple-touch-icon.png`);
      doc.head.append(apple);
    }
    mounted = true;
    applyTitle();
  }

  function setCount(nextCount) {
    const normalized = Number.isFinite(Number(nextCount)) ? Math.max(0, Math.floor(Number(nextCount))) : 0;
    if (!mounted) mount();
    const prev = currentCount;
    currentCount = normalized;
    applyTitle();
    if (svgLink && (prev !== normalized || !String(svgLink.getAttribute?.('href') || svgLink.href || '').startsWith('data:image/svg+xml'))) {
      setLinkAttr(svgLink, 'href', buildTowerFaviconDataUri(normalized));
    }
    if (altLink) {
      setLinkAttr(altLink, 'rel', normalized > 0 ? 'x-Static-icon' : 'alternate icon');
    }
    return currentCount;
  }

  function setPageTitle(nextTitle = '', opts = {}) {
    if (!mounted) mount();
    currentPageTitle = String(nextTitle || '').replace(/\s+/g, ' ').trim();
    compactOverride = typeof opts?.compact === 'boolean' ? opts.compact : null;
    return applyTitle();
  }

  function setConnectionStatus(nextStatus = '') {
    const normalized = nextStatus === 'online' || nextStatus === 'loading' || nextStatus === 'error' ? nextStatus : '';
    if (!mounted) mount();
    if (currentConnectionStatus === normalized) return doc?.title || '';
    currentConnectionStatus = normalized;
    return applyTitle();
  }

  function syncFromTasks(tasks) {
    return setCount(countAttentionTasks(tasks));
  }

  function syncFromComputers(computers, activeId = '', activeTasks = null) {
    const items = Array.isArray(computers) ? computers : [];
    if (!items.length) {
      return Array.isArray(activeTasks) ? syncFromTasks(activeTasks) : setCount(0);
    }
    let total = 0;
    let matchedActive = false;
    for (const comp of items) {
      if (!comp) continue;
      if (activeId && comp.id === activeId && Array.isArray(activeTasks)) {
        total += countAttentionTasks(activeTasks);
        matchedActive = true;
        continue;
      }
      if (comp.attentionCount !== undefined && comp.attentionCount !== null && Number.isFinite(Number(comp.attentionCount))) {
        total += Math.max(0, Math.floor(Number(comp.attentionCount)));
      } else {
        total += Math.max(0, Math.floor(Number(comp.unreadCount) || 0))
          + Math.max(0, Math.floor(Number(comp.pendingCount) || 0));
      }
    }
    if (!matchedActive && !activeId && Array.isArray(activeTasks)) {
      total = countAttentionTasks(activeTasks);
    }
    return setCount(total);
  }

  return {
    mount,
    setCount,
    setPageTitle,
    setConnectionStatus,
    syncFromTasks,
    syncFromComputers,
    getCount: () => currentCount,
    getPageTitle: () => currentPageTitle,
  };
}
