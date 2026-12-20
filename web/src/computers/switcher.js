// Unified Multi-Computer Switcher UI (zero-reload hot-swap, in-board PIN binding, inline rename/unbind,
// keyboard shortcuts, and non-blocking offline recovery banner). Shared by both the local board and the
// remote web shell without owning a socket or relay connection.

import { isRecoveryBuffered } from '../remote/status.js';

const LAPTOP_SVG = '<svg viewBox="0 0 18 18" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="2.5" y="3.25" width="13" height="9" rx="1.75"/><path d="M1.25 14.5h15.5"/></svg>';
const PLUS_SVG = '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" aria-hidden="true"><path d="M8 3.2v9.6M3.2 8h9.6"/></svg>';
const MORE_SVG = '<svg viewBox="0 0 16 16" fill="currentColor" aria-hidden="true"><circle cx="3.5" cy="8" r="1.25"/><circle cx="8" cy="8" r="1.25"/><circle cx="12.5" cy="8" r="1.25"/></svg>';
const CHECK_SVG = '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M3.5 8.5 6.5 11.5 12.5 5"/></svg>';
const EDIT_SVG = '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M11.3 2.7a1.5 1.5 0 0 1 2.1 2.1L6 12.2l-3.1.8.8-3.1 7.6-7.2z"/></svg>';
const REFRESH_SVG = '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M13 8a5 5 0 1 1-1.35-3.4"/><path d="M13 2.75v2.75h-2.75"/></svg>';
const CLOSE_SVG = '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" aria-hidden="true"><path d="M4.25 4.25 11.75 11.75M11.75 4.25 4.25 11.75"/></svg>';
const UP_SVG = '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4.25 9.75 8 6l3.75 3.75"/></svg>';
const DOWN_SVG = '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4.25 6.25 8 10l3.75-3.75"/></svg>';

function makeEl(doc, tag, props = {}, ...children) {
  const node = doc.createElement(tag);
  for (const [k, v] of Object.entries(props || {})) {
    if (v === null || v === undefined || v === false) continue;
    if (k === 'class') node.className = v;
    else if (k === 'text') node.textContent = String(v);
    else if (k === 'html') node.innerHTML = String(v);
    else if (k === 'dataset' && typeof v === 'object') {
      for (const [dk, dv] of Object.entries(v)) {
        if (dv !== undefined && dv !== null) node.dataset[dk] = String(dv);
      }
    } else if (k.startsWith('on') && typeof v === 'function') {
      node.addEventListener(k.slice(2), v);
    } else if (k in node && k !== 'list' && k !== 'role') {
      try { node[k] = v; } catch { node.setAttribute(k, String(v)); }
    } else {
      node.setAttribute(k, v === true ? '' : String(v));
    }
  }
  for (const ch of children.flat()) {
    if (ch === null || ch === undefined || ch === false) continue;
    node.append(typeof ch === 'string' ? doc.createTextNode(ch) : ch);
  }
  return node;
}

function stateTone(state) {
  if (state === 'connected') return 'online';
  if (state === 'unpaired') return 'unpaired';
  if (state === 'connecting' || state === 'waiting' || state === 'idle') return 'connecting';
  if (state === 'revoked' || state === 'keyLost') return 'revoked';
  return 'offline';
}

function stateLabel(comp) {
  if (!comp) return '';
  const st = comp.state;
  if (st === 'unpaired' || comp.needsUnlock) return '待解锁 · 输入 6 位访问密码';
  if (st === 'connected') return comp.kind === 'local' ? '本机已就绪' : '已连接';
  if (st === 'connecting' || st === 'idle') return '正在连接…';
  if (st === 'waiting') return comp.reason === 'offline' ? '当前离线 · 自动重连中' : '重新连接中…';
  if (st === 'offline') return '当前离线 · 自动重连中';
  if (st === 'revoked' || st === 'keyLost') return '授权已失效 · 需重新验证';
  return '未连接';
}

function isEditableEl(target) {
  if (!target || typeof target !== 'object') return false;
  const tag = String(target.tagName || '').toUpperCase();
  return tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || Boolean(target.isContentEditable);
}

export function mountComputerSwitcher({
  manager,
  doc = globalThis.document,
  win = globalThis,
  onOpenLocalRemoteSettings = null,
} = {}) {
  if (!manager || !doc) return null;
  const slot = typeof doc.getElementById === 'function' ? doc.getElementById('computer-switcher-slot') : null;
  if (!slot) return null;

  let popoverOpen = false;
  let bindModalOpen = false;
  let bindInitialSlug = '';
  let bindInitialAlias = '';
  let bindExpectedAgentId = '';
  let bindLeadText = '';
  let renamingId = null;
  let renameDraft = '';
  let confirmRemoveId = null;
  let bindBusy = false;
  let bindError = '';
  let popoverError = '';
  let showAdvancedRelay = false;
  const peerActions = new Map();
  const failedRenameDrafts = new Map();
  const reconnectErrors = new Map();
  let popoverVersion = 0;

  let triggerBtn = null;
  let currentTabsEl = null;
  let popoverBackdrop = null;
  let popoverEl = null;
  let bindBackdrop = null;
  let bannerEl = null;
  let dragState = null;
  let settleState = null;
  let pendingTriggerRerender = false;
  let suppressClickUntil = 0;

  const formatPx = (value) => `${Math.round(value * 100) / 100}px`;

  function clearSettleState() {
    const ss = settleState;
    if (!ss) return;
    settleState = null;
    if (ss.rafId) {
      try { win.cancelAnimationFrame?.(ss.rafId); } catch {}
    }
    if (ss.timer) {
      try { win.clearTimeout?.(ss.timer); } catch {}
    }
    try { ss.node?.removeEventListener?.('transitionend', ss.onEnd); } catch {}
    ss.node?.classList?.remove?.('is-settling');
    if (ss.node?.style) {
      ss.node.style.transition = '';
      ss.node.style.transform = '';
    }
  }

  function settleTabNode(node, fromOffsetX, {fromScale = 1.03} = {}) {
    clearSettleState();
    if (!node || !node.style || typeof win.requestAnimationFrame !== 'function') return;
    const reducedMotion = Boolean(win.matchMedia?.('(prefers-reduced-motion: reduce)')?.matches);
    if (reducedMotion) return;

    node.classList?.add?.('is-settling');
    node.style.transition = 'none';
    node.style.transform = `translateX(${formatPx(fromOffsetX)}) scale(${fromScale})`;
    try { void node.offsetWidth; } catch {}

    const ss = {
      node,
      rafId: 0,
      timer: 0,
      onEnd: (ev) => {
        if (ev?.propertyName && ev.propertyName !== 'transform') return;
        if (settleState === ss) clearSettleState();
      },
    };
    settleState = ss;
    node.addEventListener?.('transitionend', ss.onEnd);
    ss.rafId = win.requestAnimationFrame(() => {
      if (settleState !== ss) return;
      ss.rafId = 0;
      node.style.transition = '';
      node.style.transform = '';
    });
    if (typeof win.setTimeout === 'function') {
      ss.timer = win.setTimeout(() => {
        if (settleState === ss) clearSettleState();
      }, 240);
      if (typeof ss.timer?.unref === 'function') ss.timer.unref();
    }
  }

  function clearDragState({commit = false, animateSettle = true} = {}) {
    const st = dragState;
    if (!st) return;
    dragState = null;
    if (st.holdTimer) {
      win.clearTimeout?.(st.holdTimer);
    }
    try {
      win.removeEventListener?.('pointermove', st.onMove);
      win.removeEventListener?.('pointerup', st.onUp);
      win.removeEventListener?.('pointercancel', st.onCancel);
    } catch {}
    try { st.dragNode?.releasePointerCapture?.(st.pointerId); } catch {}
    const wasDragging = Boolean(st.dragging);
    const moved = Boolean(wasDragging && st.targetIndex !== null && st.targetIndex !== st.fromIndex);
    const visualDx = Number(st.visualDx) || 0;
    const dragVisualLeft = st.dragRect ? st.dragRect.left + visualDx : null;
    const expectedSlotLeft = st.slotLefts ? st.slotLefts[st.targetIndex] : null;
    const pickedId = st.orderedIds?.[st.fromIndex];

    st.tabsEl?.classList?.remove?.('is-reordering', 'is-unclipped');
    for (const node of st.nodes || []) {
      node.classList?.remove?.('is-dragging', 'is-shifted');
      if (node.style) {
        node.style.transform = '';
        node.style.transition = '';
      }
    }
    if (wasDragging) {
      suppressClickUntil = Date.now() + 320;
    }
    if (commit && moved && typeof manager.reorder === 'function') {
      const nextIds = [...st.orderedIds];
      const [picked] = nextIds.splice(st.fromIndex, 1);
      if (picked !== undefined) {
        const insertAt = Math.max(0, Math.min(nextIds.length, st.targetIndex));
        nextIds.splice(insertAt, 0, picked);
        pendingTriggerRerender = false;
        manager.reorder(nextIds);
        if (animateSettle && currentTabsEl) {
          const newNode = [...(currentTabsEl.children || [])].find((n) => n?.dataset?.computerId === pickedId);
          if (newNode) {
            const newRect = typeof newNode.getBoundingClientRect === 'function' ? newNode.getBoundingClientRect() : null;
            const targetLeft = newRect && newRect.width > 0 ? newRect.left : expectedSlotLeft;
            const invertX = dragVisualLeft !== null && targetLeft !== null ? dragVisualLeft - targetLeft : 0;
            settleTabNode(newNode, invertX);
          }
        }
        return;
      }
    }
    if (pendingTriggerRerender) {
      pendingTriggerRerender = false;
      renderTrigger();
      return;
    }
    if (animateSettle && wasDragging && st.dragNode) {
      settleTabNode(st.dragNode, visualDx);
    }
  }

  function moveComputerBy(id, delta) {
    if (typeof manager.reorder !== 'function') return;
    const ids = manager.list().map((c) => c.id);
    const idx = ids.indexOf(id);
    if (idx < 0) return;
    const target = idx + delta;
    if (target < 0 || target >= ids.length) return;
    const [picked] = ids.splice(idx, 1);
    ids.splice(target, 0, picked);
    manager.reorder(ids);
  }

  function bindTabDrag(tabsEl, orderedIds) {
    if (orderedIds.length <= 1 || typeof manager.reorder !== 'function') return;
    const nodes = [...(tabsEl.children || [])];
    nodes.forEach((tabNode, fromIndex) => {
      tabNode.addEventListener?.('pointerdown', (e) => {
        if (e.pointerType === 'mouse' && e.button !== 0) return;
        clearSettleState();
        clearDragState({commit: false, animateSettle: false});
        const startX = Number(e.clientX) || 0;
        const startY = Number(e.clientY) || 0;
        const isTouch = e.pointerType === 'touch' || e.pointerType === 'pen';
        const st = {
          pointerId: e.pointerId,
          tabsEl,
          dragNode: tabNode,
          nodes,
          orderedIds: [...orderedIds],
          fromIndex,
          startX,
          startY,
          isTouch,
          dragging: false,
          targetIndex: fromIndex,
          rects: null,
          dragRect: null,
          slotLefts: null,
          shiftDist: 0,
          minDx: -Infinity,
          maxDx: Infinity,
          visualDx: 0,
          holdTimer: 0,
          onMove: null,
          onUp: null,
          onCancel: null,
        };

        const applySiblingShifts = () => {
          const shiftDist = st.shiftDist;
          nodes.forEach((n, i) => {
            if (i === st.fromIndex) return;
            let offset = 0;
            if (shiftDist > 0) {
              if (st.targetIndex < st.fromIndex && i >= st.targetIndex && i < st.fromIndex) {
                offset = shiftDist;
              } else if (st.targetIndex > st.fromIndex && i > st.fromIndex && i <= st.targetIndex) {
                offset = -shiftDist;
              }
            }
            if (n.style) {
              n.style.transform = `translateX(${formatPx(offset)})`;
            }
            n.classList?.toggle?.('is-shifted', offset !== 0);
          });
        };

        const beginDrag = () => {
          if (dragState !== st || st.dragging) return;
          st.dragging = true;
          const rects = nodes.map((n) => (typeof n.getBoundingClientRect === 'function' ? n.getBoundingClientRect() : null));
          st.rects = rects;
          const dragRect = rects[fromIndex];
          st.dragRect = dragRect && dragRect.width > 0 ? dragRect : null;
          let gap = 0;
          for (let i = 0; i + 1 < rects.length; i++) {
            const a = rects[i];
            const b = rects[i + 1];
            if (a && b) {
              const aRight = a.right !== undefined ? a.right : a.left + a.width;
              gap = Math.max(0, b.left - aRight);
              break;
            }
          }
          if (st.dragRect) {
            const dragWidth = st.dragRect.width;
            st.shiftDist = dragWidth + gap;
            st.slotLefts = rects.map((r, k) => {
              if (!r) return st.dragRect.left;
              if (k < fromIndex) return r.left;
              if (k > fromIndex) {
                const rRight = r.right !== undefined ? r.right : r.left + r.width;
                return rRight - dragWidth;
              }
              return st.dragRect.left;
            });
            st.minDx = st.slotLefts[0] - st.dragRect.left;
            st.maxDx = st.slotLefts[st.slotLefts.length - 1] - st.dragRect.left;
          }
          const isScrollable = (tabsEl.scrollWidth || 0) > (tabsEl.clientWidth || 0) + 1;
          tabsEl.classList?.add?.('is-reordering');
          if (!isScrollable) {
            tabsEl.classList?.add?.('is-unclipped');
          }
          tabNode.classList?.add?.('is-dragging');
          if (tabNode.style) {
            tabNode.style.transform = 'translateX(0px) scale(1.03)';
          }
          applySiblingShifts();
          try { void tabsEl.offsetWidth; } catch {}
          try { tabNode.setPointerCapture?.(st.pointerId); } catch {}
          if (isTouch) {
            try { win.navigator?.vibrate?.(10); } catch {}
          }
        };

        const clampVisualDx = (dx) => {
          if (!Number.isFinite(st.minDx) || !Number.isFinite(st.maxDx)) return dx;
          if (dx < st.minDx) return st.minDx - Math.min(8, (st.minDx - dx) * 0.18);
          if (dx > st.maxDx) return st.maxDx + Math.min(8, (dx - st.maxDx) * 0.18);
          return dx;
        };

        const updateDropTarget = (clientX) => {
          if (!st.dragging) return;
          const dx = clientX - st.startX;
          const visualDx = clampVisualDx(dx);
          st.visualDx = visualDx;
          if (tabNode.style) {
            tabNode.style.transform = `translateX(${formatPx(visualDx)}) scale(1.03)`;
          }
          const slotLefts = st.slotLefts;
          let targetIdx = st.targetIndex;
          if (slotLefts && slotLefts.length === orderedIds.length && st.dragRect) {
            const dragLeft = st.dragRect.left + dx;
            while (targetIdx < slotLefts.length - 1) {
              const span = slotLefts[targetIdx + 1] - slotLefts[targetIdx];
              const hyst = Math.min(4, Math.max(0, span * 0.06));
              const boundary = (slotLefts[targetIdx] + slotLefts[targetIdx + 1]) / 2;
              if (dragLeft > boundary + hyst) {
                targetIdx += 1;
              } else {
                break;
              }
            }
            while (targetIdx > 0) {
              const span = slotLefts[targetIdx] - slotLefts[targetIdx - 1];
              const hyst = Math.min(4, Math.max(0, span * 0.06));
              const boundary = (slotLefts[targetIdx - 1] + slotLefts[targetIdx]) / 2;
              if (dragLeft < boundary - hyst) {
                targetIdx -= 1;
              } else {
                break;
              }
            }
          } else {
            const rects = st.rects || [];
            let found = false;
            targetIdx = st.fromIndex;
            for (let i = 0; i < rects.length; i++) {
              const r = rects[i];
              if (!r) continue;
              const mid = r.left + r.width / 2;
              if (clientX < mid) {
                targetIdx = i > st.fromIndex ? i - 1 : i;
                found = true;
                break;
              }
            }
            if (!found && rects.length) {
              targetIdx = rects.length - 1;
            }
          }
          targetIdx = Math.max(0, Math.min(orderedIds.length - 1, targetIdx));
          if (targetIdx !== st.targetIndex) {
            st.targetIndex = targetIdx;
            applySiblingShifts();
            if (isTouch) {
              try { win.navigator?.vibrate?.(6); } catch {}
            }
          }
        };

        st.onMove = (ev) => {
          if (dragState !== st) return;
          if (st.pointerId !== undefined && ev.pointerId !== undefined && ev.pointerId !== st.pointerId) return;
          const cx = Number(ev.clientX) || 0;
          const cy = Number(ev.clientY) || 0;
          const dx = Math.abs(cx - st.startX);
          const dy = Math.abs(cy - st.startY);
          if (!st.dragging) {
            if (st.isTouch) {
              if (dx > 8 || dy > 8) {
                clearDragState({commit: false, animateSettle: false});
              }
              return;
            }
            if (dy > 14 && dy > dx) {
              clearDragState({commit: false, animateSettle: false});
              return;
            }
            if (dx >= 6) {
              beginDrag();
            } else {
              return;
            }
          }
          ev.preventDefault?.();
          updateDropTarget(cx);
        };

        st.onUp = (ev) => {
          if (dragState !== st) return;
          if (st.pointerId !== undefined && ev.pointerId !== undefined && ev.pointerId !== st.pointerId) return;
          clearDragState({commit: true});
        };

        st.onCancel = () => {
          if (dragState !== st) return;
          clearDragState({commit: false});
        };

        dragState = st;
        if (isTouch && typeof win.setTimeout === 'function') {
          st.holdTimer = win.setTimeout(() => beginDrag(), 240);
        }
        win.addEventListener?.('pointermove', st.onMove, {passive: false});
        win.addEventListener?.('pointerup', st.onUp);
        win.addEventListener?.('pointercancel', st.onCancel);
      });
    });
  }

  function closePopover() {
    if (!popoverOpen) return;
    popoverOpen = false;
    popoverVersion++;
    renamingId = null;
    renameDraft = '';
    confirmRemoveId = null;
    popoverError = '';
    if (popoverBackdrop) {
      popoverBackdrop.remove();
      popoverBackdrop = null;
      popoverEl = null;
    }
    triggerBtn?.setAttribute?.('aria-expanded', 'false');
    triggerBtn?.classList?.remove?.('is-open');
  }

  function openPopover() {
    if (popoverOpen) return;
    popoverOpen = true;
    confirmRemoveId = null;
    renamingId = null;
    popoverError = '';
    manager.refreshPeers?.();
    renderPopover();
    triggerBtn?.setAttribute?.('aria-expanded', 'true');
    triggerBtn?.classList?.add?.('is-open');
  }

  function togglePopover() {
    if (popoverOpen) closePopover();
    else openPopover();
  }

  function closeBindModal() {
    if (!bindModalOpen) return;
    bindModalOpen = false;
    bindBusy = false;
    bindError = '';
    bindInitialSlug = '';
    bindInitialAlias = '';
    bindExpectedAgentId = '';
    bindLeadText = '';
    showAdvancedRelay = false;
    if (bindBackdrop) {
      bindBackdrop.remove();
      bindBackdrop = null;
    }
  }

  function openBindModal({slug = '', alias = '', lead = '', expectedAgentId = ''} = {}) {
    closePopover();
    bindModalOpen = true;
    bindBusy = false;
    bindError = '';
    bindInitialSlug = String(slug || '');
    bindInitialAlias = String(alias || '');
    bindExpectedAgentId = expectedAgentId;
    bindLeadText = String(lead || '');
    showAdvancedRelay = false;
    renderBindModal();
  }

  async function selectComputer(id) {
    const target = manager.list().find((comp) => comp.id === id);
    if (target && (target.state === 'unpaired' || target.needsUnlock)) {
      openBindModal({
        slug: target.slug,
        alias: target.alias || target.name,
        expectedAgentId: target.id,
        lead: `输入「${target.name}」的 6 位访问密码，解锁后即可切换到这台电脑。`,
      });
      return null;
    }
    const activeId = manager.activeId();
    closePopover();
    if (id === activeId) return target || manager.active?.() || null;
    return await manager.switchTo(id);
  }

  async function runPeerAction(id, action, message, run, onError) {
    if (peerActions.has(id)) return;
    peerActions.set(id, action);
    popoverError = '';
    const version = popoverVersion;
    renderAll();
    try {
      await run();
    } catch (err) {
      const error = err?.message || message;
      if (popoverVersion === version) popoverError = error;
      onError?.(error, popoverOpen && popoverVersion === version);
      globalThis.Tatai?.toast?.show?.(error, 'error');
    } finally {
      peerActions.delete(id);
      renderAll();
    }
  }

  function commitRename(id) {
    if (renamingId !== id || peerActions.has(id)) return;
    const draft = renameDraft;
    renamingId = null;
    failedRenameDrafts.delete(id);
    return runPeerAction(id, 'rename', '更新备注失败', () => manager.rename(id, draft.trim()), (_error, restore) => {
      failedRenameDrafts.set(id, draft);
      if (restore && !renamingId && !confirmRemoveId) {
        renamingId = id;
        renameDraft = draft;
      }
    });
  }

  function commitRemove(id) {
    if (confirmRemoveId !== id) return;
    return runPeerAction(id, 'remove', '解绑失败', async () => {
      await manager.remove(id);
      if (confirmRemoveId === id) confirmRemoveId = null;
    });
  }

  function reconnect(id) {
    if (typeof manager.reconnect !== 'function' || peerActions.has(id)) return;
    reconnectErrors.delete(id);
    return runPeerAction(id, 'reconnect', '重试连接失败', () => manager.reconnect(id), (error) => {
      reconnectErrors.set(id, error);
    });
  }

  function displayedComputer(comp) {
    if (comp && peerActions.get(comp.id) === 'reconnect') {
      return {...comp, state: 'connecting', reason: null, retryAt: 0, recoveryUntil: 0};
    }
    return comp;
  }

  function renderTrigger() {
    if (dragState?.dragging) {
      pendingTriggerRerender = true;
      return;
    }
    const rawItems = manager.list().map(displayedComputer);
    const items = rawItems.length
      ? rawItems
      : [manager.active() || {id: 'local', kind: 'local', name: '本机电脑', state: 'connected'}];
    const active = displayedComputer(manager.active()) || items[0];
    const activeId = active?.id || manager.activeId();
    const isMulti = items.length > 1;
    slot.classList?.toggle?.('has-multi', isMulti);

    const tabsEl = makeEl(doc, 'div', {
      class: 'computer-tabs',
      role: 'tablist',
      'aria-label': '切换电脑',
      dataset: {count: String(items.length)},
    });

    let activeTabNode = null;
    items.forEach((comp, idx) => {
      const isCurrent = comp.id === activeId;
      const needsUnlock = comp.state === 'unpaired' || comp.needsUnlock;
      const tone = stateTone(comp.state);
      const kindLabel = comp.kind === 'local' ? '本机' : '远程';
      const shortcutTip = idx < 9 ? ` · ⌥${idx + 1} 快切` : '';

      let badgeNode = null;
      if (needsUnlock) {
        badgeNode = makeEl(doc, 'span', {class: 'computer-tab-unlock', text: '待解锁'});
      } else if ((comp.pendingCount || 0) > 0) {
        badgeNode = makeEl(doc, 'span', {
          class: 'computer-tab-badge is-pending',
          text: String(comp.pendingCount),
          title: `${comp.pendingCount} 个待处理`,
        });
      } else if ((comp.runningCount || 0) > 0) {
        badgeNode = makeEl(doc, 'span', {
          class: 'computer-tab-badge is-running',
          text: String(comp.runningCount),
          title: `${comp.runningCount} 个运行中`,
        });
      } else if ((comp.unreadCount || 0) > 0) {
        badgeNode = makeEl(doc, 'span', {
          class: 'computer-tab-badge is-unread',
          text: String(comp.unreadCount),
          title: `${comp.unreadCount} 个未读`,
        });
      }

      const tabBtn = makeEl(
        doc,
        'button',
        {
          type: 'button',
          class: `computer-tab${isCurrent ? ' is-active' : ''}${comp.kind === 'remote' ? ' is-remote' : ''}${isMulti && typeof manager.reorder === 'function' ? ' is-draggable' : ''}${tone === 'offline' || tone === 'revoked' ? ` is-${tone}` : ''}`,
          role: 'tab',
          'aria-selected': String(isCurrent),
          dataset: {computerId: comp.id},
          title: `${comp.name || '我的电脑'}（${kindLabel} · ${stateLabel(comp)}）${shortcutTip}${isMulti && typeof manager.reorder === 'function' ? ' · 拖拽可调整顺序' : ''}`,
          onclick: (ev) => {
            ev.preventDefault();
            ev.stopPropagation();
            if (Date.now() < suppressClickUntil) return;
            if (isCurrent) {
              if (!isMulti) {
                togglePopover();
              } else if (comp.kind === 'remote' && (comp.state === 'offline' || comp.state === 'waiting')) {
                reconnect(comp.id);
              }
              return;
            }
            selectComputer(comp.id);
          },
        },
        !needsUnlock ? makeEl(doc, 'span', {class: `computer-dot is-${tone}`, 'aria-hidden': 'true'}) : null,
        !isMulti ? makeEl(doc, 'span', {class: 'computer-switcher-icon', html: LAPTOP_SVG}) : null,
        makeEl(doc, 'span', {class: 'computer-tab-name', text: comp.name || '我的电脑'}),
        badgeNode,
      );
      if (isCurrent) activeTabNode = tabBtn;
      tabsEl.append(tabBtn);
    });

    const addBtn = isMulti
      ? makeEl(doc, 'button', {
          type: 'button',
          id: 'computer-quick-add',
          class: 'computer-strip-act',
          title: '绑定另一台电脑',
          'aria-label': '绑定另一台电脑',
          html: PLUS_SVG,
          onclick: (ev) => {
            ev.preventDefault();
            ev.stopPropagation();
            openBindModal();
          },
        })
      : makeEl(
          doc,
          'button',
          {
            type: 'button',
            id: 'computer-quick-add',
            class: 'computer-add-pill',
            title: '绑定另一台电脑，一键横向切换',
            onclick: (ev) => {
              ev.preventDefault();
              ev.stopPropagation();
              openBindModal();
            },
          },
          makeEl(doc, 'span', {class: 'computer-add-pill-icon', html: PLUS_SVG}),
          makeEl(doc, 'span', {text: '绑定电脑'}),
        );

    const manageBtn = makeEl(doc, 'button', {
      type: 'button',
      id: 'computer-switcher-btn',
      class: `computer-strip-act computer-manage-btn${popoverOpen ? ' is-open' : ''}`,
      'aria-haspopup': 'menu',
      'aria-expanded': String(popoverOpen),
      'aria-label': '管理已绑定电脑',
      title: '管理电脑（改备注 / 解绑 / 本机远程入口 · ⌘⇧M）',
      html: MORE_SVG,
      onclick: (ev) => {
        ev.preventDefault();
        ev.stopPropagation();
        togglePopover();
      },
    });

    const strip = makeEl(
      doc,
      'div',
      {class: `computer-strip${isMulti ? ' is-multi' : ' is-single'}`},
      tabsEl,
      makeEl(doc, 'div', {class: 'computer-strip-actions'}, addBtn, manageBtn),
    );
    if (isMulti) {
      bindTabDrag(tabsEl, items.map((c) => c.id));
    }

    clearSettleState();
    currentTabsEl = tabsEl;
    triggerBtn = manageBtn;
    slot.replaceChildren(strip);
    slot.hidden = false;
    if (isMulti && activeTabNode?.scrollIntoView) {
      try { activeTabNode.scrollIntoView({block: 'nearest', inline: 'nearest'}); } catch {}
    }
  }

  function renderPopover() {
    if (!popoverOpen) return;
    if (popoverBackdrop) popoverBackdrop.remove();

    const items = manager.list().map(displayedComputer);
    const activeId = manager.activeId();
    const onlineCount = items.filter((c) => c.state === 'connected').length;

    const listEl = makeEl(doc, 'div', {class: 'computer-list', role: 'menu', 'aria-label': '切换电脑'});
    items.forEach((comp, idx) => {
      const isCurrent = comp.id === activeId;
      const tone = stateTone(comp.state);
      const isEditing = renamingId === comp.id;
      const isConfirming = confirmRemoveId === comp.id;
      const action = peerActions.get(comp.id);

      if (isEditing) {
        const input = makeEl(doc, 'input', {
          type: 'text',
          class: 'computer-rename-input',
          value: renameDraft,
          maxLength: 48,
          placeholder: comp.agentName || '输入自定义备注名（留空恢复默认）',
          'aria-label': '重命名电脑备注',
          oninput: (e) => { renameDraft = e.target.value; },
          onkeydown: (e) => {
            if (e.key === 'Enter' && !e.isComposing && e.keyCode !== 229) {
              e.preventDefault();
              commitRename(comp.id);
            } else if (e.key === 'Escape') {
              e.preventDefault();
              e.stopPropagation();
              renamingId = null;
              renderPopover();
            }
          },
        });
        const editRow = makeEl(
          doc,
          'div',
          {class: 'computer-item is-editing'},
          input,
          makeEl(
            doc,
            'div',
            {class: 'computer-edit-actions'},
            makeEl(doc, 'button', {
              type: 'button',
              class: 'computer-mini-btn is-primary',
              text: '保存',
              onclick: () => commitRename(comp.id),
            }),
            makeEl(doc, 'button', {
              type: 'button',
              class: 'computer-mini-btn',
              text: '取消',
              onclick: () => {
                renamingId = null;
                renderPopover();
              },
            }),
          ),
        );
        listEl.append(editRow);
        win.setTimeout?.(() => { input.focus?.(); input.select?.(); }, 10);
        return;
      }

      const badges = [];
      if (comp.runningCount > 0) {
        badges.push(makeEl(doc, 'span', {class: 'computer-stat-chip is-running', text: `${comp.runningCount} 运行`}));
      }
      if (comp.pendingCount > 0) {
        badges.push(makeEl(doc, 'span', {class: 'computer-stat-chip is-pending', text: `${comp.pendingCount} 待处理`}));
      }
      if (comp.unreadCount > 0) {
        badges.push(makeEl(doc, 'span', {class: 'computer-stat-chip is-unread', text: `${comp.unreadCount} 未读`}));
      }

      const sublineParts = [];
      if (badges.length && comp.state === 'connected') {
        sublineParts.push(...badges);
        if (comp.slug) sublineParts.push(makeEl(doc, 'span', {class: 'computer-sub-slug', text: `/${comp.slug}`}));
      } else {
        sublineParts.push(makeEl(doc, 'span', {class: `computer-sub-state is-${tone}`, text: stateLabel(comp)}));
        if (comp.slug) sublineParts.push(makeEl(doc, 'span', {class: 'computer-sub-slug', text: `· /${comp.slug}`}));
      }

      const actions = makeEl(doc, 'div', {class: 'computer-item-actions'});
      if (action === 'rename') {
        actions.append(makeEl(doc, 'span', {class: 'computer-sub-state is-optimistic-pending', role: 'status', text: '正在保存…'}));
      } else if (isConfirming) {
        const removing = action === 'remove';
        actions.append(
          makeEl(doc, 'button', {
            type: 'button',
            class: `computer-mini-btn is-danger${removing ? ' is-action-busy' : ''}`,
            disabled: removing,
            'aria-busy': String(removing),
            text: removing ? '正在解绑…' : '确认解绑',
            onclick: (e) => {
              e.stopPropagation();
              commitRemove(comp.id);
            },
          }),
          makeEl(doc, 'button', {
            type: 'button',
            class: 'computer-mini-btn',
            text: '取消',
            disabled: removing,
            onclick: (e) => {
              e.stopPropagation();
              confirmRemoveId = null;
              renderPopover();
            },
          }),
        );
      } else {
        if (items.length > 1 && typeof manager.reorder === 'function') {
          actions.append(
            makeEl(doc, 'button', {
              type: 'button',
              class: 'computer-icon-act computer-reorder-act',
              html: UP_SVG,
              disabled: idx === 0,
              title: '向前移动',
              'aria-label': `向前移动 ${comp.name || '电脑'}`,
              onclick: (e) => {
                e.stopPropagation();
                moveComputerBy(comp.id, -1);
              },
            }),
            makeEl(doc, 'button', {
              type: 'button',
              class: 'computer-icon-act computer-reorder-act',
              html: DOWN_SVG,
              disabled: idx === items.length - 1,
              title: '向后移动',
              'aria-label': `向后移动 ${comp.name || '电脑'}`,
              onclick: (e) => {
                e.stopPropagation();
                moveComputerBy(comp.id, 1);
              },
            }),
          );
        }
        if (idx < 9) {
          actions.append(makeEl(doc, 'kbd', {class: 'computer-kbd', text: `⌥${idx + 1}`}));
        }
        if (comp.kind === 'remote') {
          if (comp.state === 'revoked' || comp.state === 'keyLost') {
            actions.append(
              makeEl(doc, 'button', {
                type: 'button',
                class: 'computer-mini-btn is-primary',
                disabled: !!action,
                text: '重验',
                title: '重新输入 6 位密码恢复连接',
                onclick: (e) => {
                  e.stopPropagation();
                  openBindModal({
                    slug: comp.slug || '',
                    alias: comp.alias || '',
                    lead: `「${comp.name}」的免密授权已失效，请重新输入 6 位密码恢复连接。`,
                  });
                },
              }),
            );
          } else if (comp.state === 'offline' || comp.state === 'waiting') {
            actions.append(
              makeEl(doc, 'button', {
                type: 'button',
                class: 'computer-icon-act',
                html: REFRESH_SVG,
                title: '立即重试连接',
                'aria-label': '立即重试连接',
                onclick: (e) => {
                  e.stopPropagation();
                  reconnect(comp.id);
                },
              }),
            );
          }
          actions.append(
            makeEl(doc, 'button', {
              type: 'button',
              class: 'computer-icon-act',
              html: EDIT_SVG,
              disabled: !!action,
              title: '自定义备注名',
              'aria-label': '自定义备注名',
              onclick: (e) => {
                e.stopPropagation();
                renamingId = comp.id;
                renameDraft = failedRenameDrafts.get(comp.id) ?? (comp.alias || comp.name || '');
                confirmRemoveId = null;
                renderPopover();
              },
            }),
            makeEl(doc, 'button', {
              type: 'button',
              class: 'computer-icon-act is-danger',
              html: CLOSE_SVG,
              disabled: !!action,
              title: '解绑此电脑',
              'aria-label': '解绑此电脑',
              onclick: (e) => {
                e.stopPropagation();
                confirmRemoveId = comp.id;
                renderPopover();
              },
            }),
          );
        }
      }

      const row = makeEl(
        doc,
        'div',
        {
          class: `computer-item${isCurrent ? ' is-active' : ''}${isConfirming ? ' is-confirming' : ''}`,
          role: 'menuitemradio',
          'aria-checked': String(isCurrent),
          tabIndex: 0,
          dataset: {computerId: comp.id},
          onclick: () => {
            if (isConfirming) return;
            selectComputer(comp.id);
          },
          onkeydown: (e) => {
            if (!isConfirming && e.target === e.currentTarget && (e.key === 'Enter' || e.key === ' ')) {
              e.preventDefault();
              selectComputer(comp.id);
            }
          },
        },
        makeEl(doc, 'span', {class: `computer-dot is-${tone}`, 'aria-hidden': 'true'}),
        makeEl(
          doc,
          'div',
          {class: 'computer-item-main'},
          makeEl(
            doc,
            'div',
            {class: 'computer-item-top'},
            makeEl(doc, 'span', {class: 'computer-item-name', text: comp.name || '我的电脑'}),
            makeEl(doc, 'span', {class: `computer-kind-pill is-${comp.kind}`, text: comp.kind === 'local' ? '本机' : comp.kind === 'discovered' ? '待解锁' : '远程'}),
            isCurrent ? makeEl(doc, 'span', {class: 'computer-check', html: CHECK_SVG}) : null,
          ),
          makeEl(doc, 'div', {class: 'computer-item-sub'}, ...sublineParts),
        ),
        actions,
      );
      listEl.append(row);
    });

    const footer = makeEl(
      doc,
      'div',
      {class: 'computer-popover-foot'},
      makeEl(
        doc,
        'button',
        {
          type: 'button',
          class: 'computer-add-btn',
          id: 'computer-add-btn',
          onclick: () => openBindModal(),
        },
        makeEl(doc, 'span', {class: 'computer-add-icon', html: PLUS_SVG}),
        makeEl(doc, 'span', {text: '绑定另一台电脑'}),
      ),
      manager.mode === 'local' && typeof onOpenLocalRemoteSettings === 'function'
        ? makeEl(doc, 'button', {
            type: 'button',
            class: 'computer-remote-link-btn',
            text: '本机远程入口 →',
            title: '查看本机的专属后缀、6 位密码与二维码，以便在其他设备绑定这台电脑',
            onclick: () => {
              closePopover();
              onOpenLocalRemoteSettings();
            },
          })
        : null,
    );

    popoverEl = makeEl(
      doc,
      'div',
      {class: 'computer-popover', id: 'computer-popover', role: 'dialog', 'aria-label': '我的电脑'},
      makeEl(doc, 'div', {class: 'computer-sheet-handle', 'aria-hidden': 'true'}),
      makeEl(
        doc,
        'div',
        {class: 'computer-popover-head'},
        makeEl(
          doc,
          'div',
          {class: 'computer-popover-title-wrap'},
          makeEl(doc, 'strong', {text: '我的电脑'}),
          makeEl(doc, 'span', {class: 'computer-online-summary', text: `${onlineCount} / ${items.length} 在线`}),
        ),
        makeEl(doc, 'span', {class: 'computer-shortcut-hint', text: '⌥1–9 快切'}),
      ),
      listEl,
      popoverError ? makeEl(doc, 'div', {class: 'computer-popover-error', role: 'alert', text: popoverError}) : null,
      footer,
    );

    popoverBackdrop = makeEl(
      doc,
      'div',
      {
        class: 'computer-popover-backdrop',
        id: 'computer-popover-backdrop',
        onclick: (e) => {
          if (e.target === popoverBackdrop) closePopover();
        },
      },
      popoverEl,
    );
    doc.body?.append(popoverBackdrop);

    // Anchor nicely below the computer switcher strip on desktop viewports.
    const anchorEl = slot || triggerBtn;
    if (anchorEl?.getBoundingClientRect && win.innerWidth > 760) {
      const rect = anchorEl.getBoundingClientRect();
      if (rect && rect.height > 0) {
        popoverEl.style.top = `${Math.round(rect.bottom + 8)}px`;
        popoverEl.style.left = `${Math.max(12, Math.round(rect.left))}px`;
      }
    }
  }

  function renderBindModal() {
    if (!bindModalOpen) return;
    if (bindBackdrop) bindBackdrop.remove();

    let slugVal = bindInitialSlug;
    let pinVal = '';
    let aliasVal = bindInitialAlias;
    let relayVal = manager.defaultRelayUrl?.() || 'https://jofun.net/tower';
    const expectedAgentId = bindExpectedAgentId;

    const slugInput = makeEl(doc, 'input', {
      type: 'text',
      id: 'bind-computer-slug',
      class: 'computer-field-input',
      value: slugVal,
      readOnly: Boolean(expectedAgentId),
      autocomplete: 'off',
      spellcheck: false,
      placeholder: '例如 home-mac 或粘贴完整链接 https://jofun.net/tower/home-mac',
      oninput: (e) => { slugVal = e.target.value; },
    });

    const pinInput = makeEl(doc, 'input', {
      type: 'text',
      id: 'bind-computer-pin',
      class: 'computer-field-input is-pin',
      inputMode: 'numeric',
      maxLength: 6,
      autocomplete: 'one-time-code',
      placeholder: '6 位数字密码',
      oninput: (e) => {
        const clean = String(e.target.value || '').replace(/\D+/g, '').slice(0, 6);
        e.target.value = clean;
        pinVal = clean;
      },
    });

    const aliasInput = makeEl(doc, 'input', {
      type: 'text',
      id: 'bind-computer-alias',
      class: 'computer-field-input',
      value: aliasVal,
      maxLength: 48,
      placeholder: '例如：家里 Mac Studio / 公司 MacBook（选填）',
      oninput: (e) => { aliasVal = e.target.value; },
    });

    const relayInput = makeEl(doc, 'input', {
      type: 'url',
      id: 'bind-computer-relay',
      class: 'computer-field-input',
      value: relayVal,
      placeholder: 'https://jofun.net/tower',
      oninput: (e) => { relayVal = e.target.value; },
    });

    const errBox = makeEl(doc, 'div', {
      class: 'computer-bind-error',
      role: 'alert',
      hidden: !bindError,
      text: bindError,
    });

    const submitBtn = makeEl(doc, 'button', {
      type: 'submit',
      class: 'computer-bind-submit',
      id: 'bind-computer-submit',
      disabled: bindBusy,
      text: bindBusy ? '端到端安全验证中…' : '验证并绑定',
    });

    const setErr = (msg) => {
      bindError = msg || '';
      errBox.textContent = bindError;
      errBox.hidden = !bindError;
    };

    let relayWrap = null;
    let relayToggleBtn = null;
    if (manager.canCustomizeRelay) {
      relayWrap = makeEl(
        doc,
        'div',
        {class: 'computer-field', hidden: !showAdvancedRelay},
        makeEl(doc, 'label', {for: 'bind-computer-relay', text: '中继服务地址'}),
        relayInput,
      );
      relayToggleBtn = makeEl(doc, 'button', {
        type: 'button',
        class: 'computer-advanced-toggle',
        text: showAdvancedRelay ? '收起自定义中继地址' : '使用自建中继服务？展开高级设置',
        onclick: () => {
          showAdvancedRelay = !showAdvancedRelay;
          if (relayWrap) relayWrap.hidden = !showAdvancedRelay;
          if (relayToggleBtn) {
            relayToggleBtn.textContent = showAdvancedRelay ? '收起自定义中继地址' : '使用自建中继服务？展开高级设置';
          }
        },
      });
    }

    const form = makeEl(
      doc,
      'form',
      {
        class: 'computer-bind-form',
        onsubmit: async (e) => {
          e.preventDefault();
          if (bindBusy) return;
          const cleanTarget = String(slugVal || '').trim();
          const cleanPin = String(pinVal || '').replace(/\D+/g, '').trim();
          if (!cleanTarget) {
            setErr('请填写另一台电脑的专属链接或后缀');
            slugInput.focus?.();
            return;
          }
          if (!/^[0-9]{6}$/.test(cleanPin)) {
            setErr('请输入完整的 6 位数字访问密码');
            pinInput.focus?.();
            return;
          }
          bindBusy = true;
          setErr('');
          submitBtn.disabled = true;
          submitBtn.textContent = '端到端安全验证中…';
          try {
            await manager.bind({
              slug: cleanTarget,
              pin: cleanPin,
              alias: String(aliasVal || '').trim(),
              relayUrl: manager.canCustomizeRelay ? String(relayVal || '').trim() : undefined,
              ...(expectedAgentId ? {expectedAgentId} : {}),
            });
            closeBindModal();
          } catch (err) {
            bindBusy = false;
            submitBtn.disabled = false;
            submitBtn.textContent = '验证并绑定';
            setErr(err?.userMessage || err?.message || '验证失败，请确认对方电脑在线且后缀与密码正确');
          }
        },
      },
      bindLeadText
        ? makeEl(doc, 'div', {class: expectedAgentId ? 'computer-bind-lead' : 'computer-bind-lead is-warn', text: bindLeadText})
        : makeEl(doc, 'div', {
            class: 'computer-bind-lead',
            text: '在另一台电脑打开 Tower → 设置 → 远程访问，开启远程访问后即可查看专属链接/后缀与 6 位密码。密码仅用于首次端到端加密握手，之后自动免密切换。',
          }),
      makeEl(
        doc,
        'div',
        {class: 'computer-field'},
        makeEl(doc, 'label', {for: 'bind-computer-slug', text: '专属链接或后缀'}),
        slugInput,
      ),
      makeEl(
        doc,
        'div',
        {class: 'computer-field'},
        makeEl(doc, 'label', {for: 'bind-computer-pin', text: '6 位访问密码'}),
        pinInput,
      ),
      makeEl(
        doc,
        'div',
        {class: 'computer-field'},
        makeEl(doc, 'label', {for: 'bind-computer-alias', text: '自定义备注名（选填）'}),
        aliasInput,
      ),
      manager.canCustomizeRelay
        ? makeEl(doc, 'div', {class: 'computer-advanced-wrap'}, relayToggleBtn, relayWrap)
        : null,
      errBox,
      makeEl(
        doc,
        'div',
        {class: 'computer-bind-actions'},
        makeEl(doc, 'button', {
          type: 'button',
          class: 'subtle-button',
          text: '取消',
          onclick: () => closeBindModal(),
        }),
        submitBtn,
      ),
    );

    const dialog = makeEl(
      doc,
      'div',
      {
        class: 'computer-bind-modal',
        role: 'dialog',
        'aria-modal': 'true',
        'aria-labelledby': 'bind-computer-title',
      },
      makeEl(
        doc,
        'div',
        {class: 'computer-bind-head'},
        makeEl(doc, 'h3', {id: 'bind-computer-title', text: expectedAgentId ? '解锁远程电脑' : bindLeadText ? '重新验证远程电脑' : '绑定另一台电脑'}),
        makeEl(doc, 'button', {
          type: 'button',
          class: 'computer-bind-close',
          'aria-label': '关闭',
          html: CLOSE_SVG,
          onclick: () => closeBindModal(),
        }),
      ),
      form,
    );

    bindBackdrop = makeEl(
      doc,
      'div',
      {
        class: 'computer-bind-backdrop',
        id: 'computer-bind-backdrop',
        onclick: (e) => {
          if (e.target === bindBackdrop && !bindBusy) closeBindModal();
        },
      },
      dialog,
    );
    doc.body?.append(bindBackdrop);
    win.setTimeout?.(() => {
      if (slugVal) pinInput.focus?.();
      else slugInput.focus?.();
    }, 20);
  }

  let bannerTickTimer = 0;
  let bannerRecoveryTimer = 0;

  function syncBannerTick(needsTick) {
    if (!needsTick) {
      if (bannerTickTimer) {
        win.clearInterval?.(bannerTickTimer);
        bannerTickTimer = 0;
      }
      return;
    }
    if (!bannerTickTimer && typeof win.setInterval === 'function') {
      bannerTickTimer = win.setInterval(() => {
        renderOfflineBanner();
      }, 1000);
      if (typeof bannerTickTimer?.unref === 'function') bannerTickTimer.unref();
    }
  }

  function renderOfflineBanner() {
    win.clearTimeout?.(bannerRecoveryTimer);
    bannerRecoveryTimer = 0;
    const active = displayedComputer(manager.active());
    const items = manager.list();
    const detailSection = typeof doc.querySelector === 'function' ? doc.querySelector('section.detail') : null;
    if (!detailSection) {
      syncBannerTick(false);
      return;
    }

    const needsBanner = Boolean(
      active
      && active.kind === 'remote'
      && ['offline', 'waiting', 'connecting', 'revoked', 'keyLost'].includes(active.state),
    );

    const isRevoked = active?.state === 'revoked' || active?.state === 'keyLost';
    const now = Date.now();
    const buffered = needsBanner && isRecoveryBuffered({
      ...active, terminal: isRevoked, agentOnline: active.state !== 'offline',
    }, now);
    if (buffered) {
      bannerRecoveryTimer = win.setTimeout?.(renderOfflineBanner, active.recoveryUntil - now);
      bannerRecoveryTimer?.unref?.();
    }

    if (!needsBanner || buffered) {
      syncBannerTick(false);
      if (bannerEl) {
        bannerEl.remove();
        bannerEl = null;
      }
      return;
    }

    const alternatives = items.filter((c) => c.id !== active.id && c.state !== 'unpaired' && !c.needsUnlock);
    const otherOnline = alternatives.find((c) => c.state === 'connected') || alternatives[0];
    const retrySec = !isRevoked && Number(active.retryAt) > 0
      ? Math.max(0, Math.round((Number(active.retryAt) - Date.now()) / 1000))
      : 0;
    const retrySuffix = retrySec > 0 ? `（${retrySec} 秒后重试）` : '';
    syncBannerTick(!isRevoked && Number(active.retryAt) > Date.now());
    const retrying = peerActions.get(active.id) === 'reconnect';
    const text = reconnectErrors.get(active.id) || (isRevoked
      ? `「${active.name}」的免密授权已失效，需要重新输入 6 位密码验证。`
      : active.state === 'offline' || active.reason === 'offline'
        ? `「${active.name}」不在线：请确认电脑已开机、Tower 正在运行并已联网${retrySuffix}`
        : `正在重新连接「${active.name}」…${retrySuffix}`);

    const actions = [];
    if (isRevoked) {
      actions.push(
        makeEl(doc, 'button', {
          type: 'button',
          class: 'computer-banner-btn is-primary',
          text: '重新验证密码',
          onclick: () => openBindModal({
            slug: active.slug || '',
            alias: active.alias || '',
            lead: `「${active.name}」的免密授权已失效，请重新输入 6 位密码。`,
          }),
        }),
      );
    } else {
      actions.push(
        makeEl(doc, 'button', {
          type: 'button',
          class: `computer-banner-btn${retrying ? ' is-action-busy' : ''}`,
          disabled: retrying || typeof manager.reconnect !== 'function',
          'aria-busy': String(retrying),
          text: retrying ? '正在重试…' : '立即重试',
          onclick: () => reconnect(active.id),
        }),
      );
    }
    if (otherOnline) {
      actions.push(
        makeEl(doc, 'button', {
          type: 'button',
          class: 'computer-banner-btn is-accent',
          text: `切回「${otherOnline.name}」`,
          onclick: () => selectComputer(otherOnline.id),
        }),
      );
    }

    const nextBanner = makeEl(
      doc,
      'div',
      {
        class: `computer-status-banner is-${isRevoked ? 'error' : 'warn'}`,
        id: 'computer-status-banner',
        role: 'status',
      },
      makeEl(doc, 'span', {class: `computer-dot is-${stateTone(active.state)}`, 'aria-hidden': 'true'}),
      makeEl(doc, 'span', {class: 'computer-banner-text', text}),
      makeEl(doc, 'div', {class: 'computer-banner-actions'}, ...actions),
    );

    if (bannerEl) {
      bannerEl.replaceWith(nextBanner);
    } else {
      detailSection.prepend(nextBanner);
    }
    bannerEl = nextBanner;
  }

  function renderAll() {
    renderTrigger();
    renderOfflineBanner();
    if (popoverOpen) renderPopover();
  }

  const unsub = manager.subscribe(renderAll);
  renderAll();

  const onKeydown = (e) => {
    if (e.key === 'Escape') {
      if (bindModalOpen && !bindBusy) {
        e.preventDefault();
        closeBindModal();
        return;
      }
      if (popoverOpen) {
        e.preventDefault();
        closePopover();
        return;
      }
    }
    if ((e.metaKey || e.ctrlKey) && e.shiftKey && String(e.key || '').toLowerCase() === 'm') {
      e.preventDefault();
      togglePopover();
      return;
    }
    if (e.altKey && !e.metaKey && !e.ctrlKey && !isEditableEl(e.target) && !bindModalOpen) {
      const code = String(e.code || '');
      const digitMatch = /^Digit([1-9])$/.exec(code);
      if (digitMatch) {
        const idx = Number(digitMatch[1]) - 1;
        const items = manager.list();
        if (idx >= 0 && idx < items.length) {
          e.preventDefault();
          selectComputer(items[idx].id);
        }
      }
    }
  };
  win.addEventListener?.('keydown', onKeydown);

  return {
    openPopover,
    closePopover,
    openBindModal,
    closeBindModal,
    selectComputer,
    render: renderAll,
    dispose() {
      clearSettleState();
      clearDragState({commit: false, animateSettle: false});
      unsub?.();
      syncBannerTick(false);
      win.clearTimeout?.(bannerRecoveryTimer);
      closePopover();
      closeBindModal();
      if (bannerEl) bannerEl.remove();
      win.removeEventListener?.('keydown', onKeydown);
    },
  };
}
