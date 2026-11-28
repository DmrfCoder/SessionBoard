// Unified Multi-Computer Switcher UI (zero-reload hot-swap, in-board PIN binding, inline rename/unbind,
// keyboard shortcuts, and non-blocking offline recovery banner). Shared by both the local board and the
// remote web shell without importing any socket or relay modules.

const LAPTOP_SVG = '<svg viewBox="0 0 18 18" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="2.5" y="3.25" width="13" height="9" rx="1.75"/><path d="M1.25 14.5h15.5"/></svg>';
const PLUS_SVG = '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" aria-hidden="true"><path d="M8 3.2v9.6M3.2 8h9.6"/></svg>';
const MORE_SVG = '<svg viewBox="0 0 16 16" fill="currentColor" aria-hidden="true"><circle cx="3.5" cy="8" r="1.25"/><circle cx="8" cy="8" r="1.25"/><circle cx="12.5" cy="8" r="1.25"/></svg>';
const CHECK_SVG = '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M3.5 8.5 6.5 11.5 12.5 5"/></svg>';
const EDIT_SVG = '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M11.3 2.7a1.5 1.5 0 0 1 2.1 2.1L6 12.2l-3.1.8.8-3.1 7.6-7.2z"/></svg>';
const REFRESH_SVG = '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M13 8a5 5 0 1 1-1.35-3.4"/><path d="M13 2.75v2.75h-2.75"/></svg>';
const CLOSE_SVG = '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" aria-hidden="true"><path d="M4.25 4.25 11.75 11.75M11.75 4.25 4.25 11.75"/></svg>';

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
  if (state === 'connecting' || state === 'waiting' || state === 'idle') return 'connecting';
  if (state === 'revoked' || state === 'keyLost') return 'revoked';
  return 'offline';
}

function stateLabel(comp) {
  if (!comp) return '';
  const st = comp.state;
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
  let bindLeadText = '';
  let renamingId = null;
  let renameDraft = '';
  let confirmRemoveId = null;
  let bindBusy = false;
  let bindError = '';
  let showAdvancedRelay = false;
  let toastText = '';
  let toastTimer = 0;

  let triggerBtn = null;
  let popoverBackdrop = null;
  let popoverEl = null;
  let bindBackdrop = null;
  let bannerEl = null;
  let toastEl = null;

  function showToast(msg) {
    toastText = String(msg || '');
    if (toastTimer) win.clearTimeout?.(toastTimer);
    renderToast();
    if (toastText) {
      toastTimer = win.setTimeout?.(() => {
        toastText = '';
        renderToast();
      }, 2800) || 0;
    }
  }

  function renderToast() {
    if (!toastText) {
      if (toastEl) {
        toastEl.remove();
        toastEl = null;
      }
      return;
    }
    if (!toastEl) {
      toastEl = makeEl(doc, 'div', {class: 'computer-toast', role: 'status', 'aria-live': 'polite'});
      doc.body?.append(toastEl);
    }
    toastEl.textContent = toastText;
  }

  function closePopover() {
    if (!popoverOpen) return;
    popoverOpen = false;
    renamingId = null;
    renameDraft = '';
    confirmRemoveId = null;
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
    bindLeadText = '';
    showAdvancedRelay = false;
    if (bindBackdrop) {
      bindBackdrop.remove();
      bindBackdrop = null;
    }
  }

  function openBindModal({slug = '', alias = '', lead = ''} = {}) {
    closePopover();
    bindModalOpen = true;
    bindBusy = false;
    bindError = '';
    bindInitialSlug = String(slug || '');
    bindInitialAlias = String(alias || '');
    bindLeadText = String(lead || '');
    showAdvancedRelay = false;
    renderBindModal();
  }

  async function selectComputer(id) {
    const activeId = manager.activeId();
    closePopover();
    if (id === activeId) return;
    const list = manager.list();
    const target = list.find((c) => c.id === id);
    await manager.switchTo(id);
    if (target) {
      showToast(`已切换到「${target.name}」`);
    }
  }

  async function commitRename(id) {
    const next = renameDraft.trim();
    renamingId = null;
    renameDraft = '';
    try {
      await manager.rename(id, next);
      showToast('已更新电脑备注名称');
    } catch (err) {
      showToast(err?.message || '更新备注失败');
    }
    if (popoverOpen) renderPopover();
  }

  async function commitRemove(id) {
    const target = manager.list().find((c) => c.id === id);
    confirmRemoveId = null;
    try {
      await manager.remove(id);
      showToast(`已解绑「${target?.name || '远程电脑'}」`);
    } catch (err) {
      showToast(err?.message || '解绑失败');
    }
    if (popoverOpen) renderPopover();
  }

  function renderTrigger() {
    const rawItems = manager.list();
    const items = rawItems.length
      ? rawItems
      : [manager.active() || {id: 'local', kind: 'local', name: '本机电脑', state: 'connected'}];
    const active = manager.active() || items[0];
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
      const tone = stateTone(comp.state);
      const kindLabel = comp.kind === 'local' ? '本机' : '远程';
      const shortcutTip = idx < 9 ? ` · ⌥${idx + 1} 快切` : '';

      let badgeNode = null;
      if ((comp.pendingCount || 0) > 0) {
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
          class: `computer-tab${isCurrent ? ' is-active' : ''}${comp.kind === 'remote' ? ' is-remote' : ''}${tone === 'offline' || tone === 'revoked' ? ` is-${tone}` : ''}`,
          role: 'tab',
          'aria-selected': String(isCurrent),
          dataset: {computerId: comp.id},
          title: `${comp.name || '我的电脑'}（${kindLabel} · ${stateLabel(comp)}）${shortcutTip}`,
          onclick: (ev) => {
            ev.preventDefault();
            ev.stopPropagation();
            if (isCurrent) {
              if (!isMulti) {
                togglePopover();
              } else if (comp.kind === 'remote' && (comp.state === 'offline' || comp.state === 'waiting')) {
                manager.reconnect?.(comp.id);
                showToast(`正在重连「${comp.name}」…`);
              }
              return;
            }
            selectComputer(comp.id);
          },
        },
        makeEl(doc, 'span', {class: `computer-dot is-${tone}`, 'aria-hidden': 'true'}),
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

    const items = manager.list();
    const activeId = manager.activeId();
    const onlineCount = items.filter((c) => c.state === 'connected').length;

    const listEl = makeEl(doc, 'div', {class: 'computer-list', role: 'menu', 'aria-label': '切换电脑'});
    items.forEach((comp, idx) => {
      const isCurrent = comp.id === activeId;
      const tone = stateTone(comp.state);
      const isEditing = renamingId === comp.id;
      const isConfirming = confirmRemoveId === comp.id;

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
            if (e.key === 'Enter') {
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
      if (isConfirming) {
        actions.append(
          makeEl(doc, 'button', {
            type: 'button',
            class: 'computer-mini-btn is-danger',
            text: '确认解绑',
            onclick: (e) => {
              e.stopPropagation();
              commitRemove(comp.id);
            },
          }),
          makeEl(doc, 'button', {
            type: 'button',
            class: 'computer-mini-btn',
            text: '取消',
            onclick: (e) => {
              e.stopPropagation();
              confirmRemoveId = null;
              renderPopover();
            },
          }),
        );
      } else {
        if (idx < 9) {
          actions.append(makeEl(doc, 'kbd', {class: 'computer-kbd', text: `⌥${idx + 1}`}));
        }
        if (comp.kind === 'remote') {
          if (comp.state === 'revoked' || comp.state === 'keyLost') {
            actions.append(
              makeEl(doc, 'button', {
                type: 'button',
                class: 'computer-mini-btn is-primary',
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
                  manager.reconnect?.(comp.id);
                  showToast(`正在重连「${comp.name}」…`);
                },
              }),
            );
          }
          actions.append(
            makeEl(doc, 'button', {
              type: 'button',
              class: 'computer-icon-act',
              html: EDIT_SVG,
              title: '自定义备注名',
              'aria-label': '自定义备注名',
              onclick: (e) => {
                e.stopPropagation();
                renamingId = comp.id;
                renameDraft = comp.alias || comp.name || '';
                confirmRemoveId = null;
                renderPopover();
              },
            }),
            makeEl(doc, 'button', {
              type: 'button',
              class: 'computer-icon-act is-danger',
              html: CLOSE_SVG,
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
            if (e.key === 'Enter' || e.key === ' ') {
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
            makeEl(doc, 'span', {class: `computer-kind-pill is-${comp.kind}`, text: comp.kind === 'local' ? '本机' : '远程'}),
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

    const slugInput = makeEl(doc, 'input', {
      type: 'text',
      id: 'bind-computer-slug',
      class: 'computer-field-input',
      value: slugVal,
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
            const added = await manager.bind({
              slug: cleanTarget,
              pin: cleanPin,
              alias: String(aliasVal || '').trim(),
              relayUrl: manager.canCustomizeRelay ? String(relayVal || '').trim() : undefined,
            });
            closeBindModal();
            showToast(`已绑定并切换到「${added?.name || cleanTarget}」`);
          } catch (err) {
            bindBusy = false;
            submitBtn.disabled = false;
            submitBtn.textContent = '验证并绑定';
            setErr(err?.userMessage || err?.message || '验证失败，请确认对方电脑在线且后缀与密码正确');
          }
        },
      },
      bindLeadText
        ? makeEl(doc, 'div', {class: 'computer-bind-lead is-warn', text: bindLeadText})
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
        makeEl(doc, 'h3', {id: 'bind-computer-title', text: bindLeadText ? '重新验证远程电脑' : '绑定另一台电脑'}),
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

  function renderOfflineBanner() {
    const active = manager.active();
    const items = manager.list();
    const detailSection = typeof doc.querySelector === 'function' ? doc.querySelector('section.detail') : null;
    if (!detailSection) return;

    const needsBanner = Boolean(
      active
      && active.kind === 'remote'
      && ['offline', 'waiting', 'revoked', 'keyLost'].includes(active.state),
    );

    if (!needsBanner) {
      if (bannerEl) {
        bannerEl.remove();
        bannerEl = null;
      }
      return;
    }

    const otherOnline = items.find((c) => c.id !== active.id && c.state === 'connected') || items.find((c) => c.id !== active.id);
    const isRevoked = active.state === 'revoked' || active.state === 'keyLost';
    const text = isRevoked
      ? `「${active.name}」的免密授权已失效，需要重新输入 6 位密码验证。`
      : active.state === 'offline' || active.reason === 'offline'
        ? `「${active.name}」当前不在线，正在后台自动等待恢复连接。`
        : `正在重新连接「${active.name}」…`;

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
          class: 'computer-banner-btn',
          text: '立即重试',
          onclick: () => manager.reconnect?.(active.id),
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
    render: renderAll,
    dispose() {
      unsub?.();
      closePopover();
      closeBindModal();
      if (bannerEl) bannerEl.remove();
      if (toastEl) toastEl.remove();
      win.removeEventListener?.('keydown', onKeydown);
    },
  };
}
