// Composer permission tier indicator pill and per-session override selector.
// Strict CSP compliant: createElement + textContent + CSS classes only.

import {
  CONFIGURABLE_TIERS,
  TURBO_CONFIRM_STORAGE_KEY,
  allowedTiersForEndpoint,
  endpointDisplayName,
  isReadonlyEndpoint,
  resolveDraftEndpoint,
  resolveSessionEndpoint,
  tierDescription,
  tierLabel,
} from './constants.js';

function makeEl(doc, tag, className = '', text = '') {
  const el = doc.createElement(tag);
  if (className) el.className = className;
  if (text !== '' && text !== null && text !== undefined) el.textContent = String(text);
  return el;
}

export function createPermissionUI({
  doc = globalThis.document,
  i18n,
  storage = null,
  onSelectTier = async () => ({ok: false}),
  onBeforeOpen = null,
  deviceScope = () => '',
} = {}) {
  const t = (key, vars, fallback) => (i18n && typeof i18n.t === 'function' ? i18n.t(key, vars, fallback) : (fallback ?? key));

  let turboConfirmedMemory = false;
  let panelOpen = false;
  let readonlyNoteOpen = false;
  let turboConfirmPending = false;
  const tierUpdates = new Map();
  let errorText = '';
  let currentContext = null; // {mode: 'session'|'draft', sessionId, endpoint, tier, override, readonly, permissionsSnapshot}
  let bound = false;

  const byId = (id) => (doc && typeof doc.getElementById === 'function' ? doc.getElementById(id) : null);

  function getStorage() {
    if (storage) return storage;
    try {
      return globalThis.localStorage || null;
    } catch {
      return null;
    }
  }

  function hasTurboConfirmed() {
    if (turboConfirmedMemory) return true;
    try {
      const store = getStorage();
      if (store && store.getItem(TURBO_CONFIRM_STORAGE_KEY) === '1') {
        turboConfirmedMemory = true;
        return true;
      }
    } catch {
      // Ignore storage access errors in private mode.
    }
    return false;
  }

  function markTurboConfirmed() {
    turboConfirmedMemory = true;
    try {
      const store = getStorage();
      if (store) store.setItem(TURBO_CONFIRM_STORAGE_KEY, '1');
    } catch {
      // Fall back to in-memory confirmation for this page lifetime.
    }
  }

  function closePanel() {
    panelOpen = false;
    turboConfirmPending = false;
    readonlyNoteOpen = false;
    errorText = '';
    const panel = byId('permission-panel');
    const pill = byId('permission-pill');
    const note = byId('permission-readonly-note');
    if (panel) panel.hidden = true;
    if (note) note.hidden = true;
    if (pill) pill.setAttribute('aria-expanded', 'false');
  }

  function isPanelOpen() {
    const panel = byId('permission-panel');
    return Boolean(panelOpen && panel && !panel.hidden);
  }

  function hide() {
    currentContext = null;
    closePanel();
    const wrap = byId('permission-control');
    if (wrap) wrap.hidden = true;
  }

  function pendingTier(ctx) {
    const entry = tierUpdates.get(ctx?.key);
    if (entry?.until <= Date.now()) {
      tierUpdates.delete(ctx.key);
      return null;
    }
    return entry;
  }

  function applyPillAppearance(ctx) {
    const wrap = byId('permission-control');
    const pill = byId('permission-pill');
    const labelEl = byId('permission-pill-label');
    const overrideEl = byId('permission-override-tag');
    const chevronEl = byId('permission-pill-chevron');
    const noteEl = byId('permission-readonly-note');
    if (!wrap || !pill) return;

    if (!ctx || !ctx.tier) {
      wrap.hidden = true;
      closePanel();
      return;
    }

    wrap.hidden = false;
    const tier = ctx.tier;
    const isReadonly = Boolean(ctx.readonly || ctx.mode === 'draft' || tier === 'host');
    const tierText = tierLabel(tier, t);
    const epName = endpointDisplayName(ctx.endpoint, ctx.permissionsSnapshot, t);

    pill.className = `permission-pill tier-${tier}` + (isReadonly ? ' is-readonly' : '') + (ctx.mode === 'draft' ? ' is-draft' : '') + (ctx.override ? ' is-overridden' : '');
    const syncing = pendingTier(ctx)?.until === Infinity;
    pill.classList?.toggle?.('is-optimistic-pending', syncing);
    pill.setAttribute('aria-busy', String(syncing));
    pill.dataset.tier = tier;
    pill.dataset.endpoint = ctx.endpoint || '';
    pill.dataset.readonly = String(isReadonly);
    pill.dataset.override = ctx.override || '';
    pill.dataset.mode = ctx.mode;

    if (labelEl) {
      labelEl.textContent = ctx.mode === 'draft' && tier !== 'host'
        ? t('permissions.draftPrefix', {tier: tierText}, `默认：${tierText}`)
        : tierText;
    }
    if (overrideEl) {
      overrideEl.hidden = !(ctx.mode === 'session' && !isReadonly && Boolean(ctx.override));
      overrideEl.textContent = t('permissions.overrideTag', undefined, '本会话');
    }
    if (chevronEl) {
      chevronEl.hidden = isReadonly;
    }

    const hostHint = t('permissions.hostReadonlyHint', undefined, '该端由桌面应用或 IDE 自身控制权限');
    if (tier === 'host') {
      pill.title = `${tierText}：${hostHint}`;
      pill.setAttribute('aria-label', `${tierText}：${hostHint}`);
      pill.setAttribute('aria-haspopup', 'false');
      pill.setAttribute('aria-expanded', String(readonlyNoteOpen));
      if (noteEl) {
        noteEl.textContent = hostHint;
        noteEl.hidden = !readonlyNoteOpen;
      }
    } else if (ctx.mode === 'draft') {
      const desc = tierDescription(tier, ctx.permissionsSnapshot, t);
      const draftHint = t(
        'permissions.draftNoteConfigurable',
        {endpoint: epName, tier: tierText, desc},
        `新建「${epName}」会话将使用端默认权限档位「${tierText}」：${desc}`,
      );
      pill.title = draftHint;
      pill.setAttribute('aria-label', draftHint);
      pill.setAttribute('aria-haspopup', 'false');
      pill.setAttribute('aria-expanded', String(readonlyNoteOpen));
      if (noteEl) {
        noteEl.textContent = draftHint;
        noteEl.hidden = !readonlyNoteOpen;
      }
    } else {
      const desc = tierDescription(tier, ctx.permissionsSnapshot, t);
      pill.title = `${epName} · ${tierText}：${desc}`;
      pill.setAttribute('aria-label', `${t('permissions.pillAria', undefined, '当前会话权限档位')}：${tierText}`);
      pill.setAttribute('aria-haspopup', 'true');
      pill.setAttribute('aria-expanded', String(panelOpen));
      if (noteEl) noteEl.hidden = true;
    }
  }

  async function submitTier(nextTier) {
    const ctx = currentContext;
    if (ctx?.mode !== 'session' || ctx.readonly || pendingTier(ctx)?.until === Infinity) return;
    const {sessionId, key, scope, endpoint, permissionsSnapshot} = ctx;
    const defaultTier = permissionsSnapshot?.endpoints?.[endpoint]?.tier || permissionsSnapshot?.tiers?.[endpoint];
    const previous = pendingTier(ctx);
    const update = {tier: nextTier || defaultTier || ctx.tier, override: nextTier, until: Infinity};
    tierUpdates.set(key, update);
    closePanel();
    Object.assign(ctx, {tier: update.tier, override: update.override});
    applyPillAppearance(ctx);
    const current = () => currentContext?.key === key && deviceScope() === scope;
    try {
      const result = await onSelectTier(sessionId, nextTier);
      if (result?.ok) {
        update.tier = result.permission_tier || update.tier;
        update.override = result.permission_override ?? null;
        const settledMs = 12000;
        update.until = Date.now() + settledMs;
        setTimeout(() => { if (tierUpdates.get(key) === update) tierUpdates.delete(key); }, settledMs)?.unref?.();
        if (current()) {
          Object.assign(currentContext, {tier: update.tier, override: update.override});
          applyPillAppearance(currentContext);
        }
        return;
      }
      if (result?.status === 403 && result?.error === 'remote_cap_exceeded') {
        const guidance = t('permissions.remoteCapGuidance', undefined, '请在电脑端操作或调整远程权限上限');
        throw Error(result.message
          ? (result.message.includes('电脑端') ? result.message : `${result.message}（${guidance}）`)
          : t('permissions.remoteCapExceeded', undefined, '受远程权限上限保护，当前远程设备无法切换至高于上限的权限档位；请在电脑端操作或调整远程上限。'));
      }
      throw Error(result?.message || result?.error || t('permissions.networkError', undefined, '网络异常'));
    } catch (err) {
      if (previous?.until > Date.now()) tierUpdates.set(key, previous);
      else tierUpdates.delete(key);
      const msg = err?.message || t('permissions.networkError', undefined, '网络异常');
      const failure = t('permissions.saveFailed', {error: msg}, `更新权限档位失败：${msg}`);
      if (current()) {
        currentContext.tier = previous?.until > Date.now() ? previous.tier : currentContext.serverTier;
        currentContext.override = previous?.until > Date.now() ? previous.override : currentContext.serverOverride;
        errorText = failure;
        panelOpen = !currentContext.readonly;
        applyPillAppearance(currentContext);
        renderPanel();
      }
      if (globalThis.Tatai?.toast?.show) globalThis.Tatai?.toast?.show?.(failure, 'error');
      else if (!current() && typeof globalThis.showListNotice === 'function') globalThis.showListNotice(failure);
    }
  }

  function handleTierClick(tier) {
    if (!currentContext || currentContext.mode !== 'session' || pendingTier(currentContext)?.until === Infinity) return;
    if (tier === currentContext.tier) {
      closePanel();
      return;
    }
    if (tier === 'turbo' && currentContext.tier !== 'turbo' && !hasTurboConfirmed()) {
      turboConfirmPending = true;
      errorText = '';
      renderPanel();
      return;
    }
    turboConfirmPending = false;
    submitTier(tier);
  }

  function renderPanel() {
    const panel = byId('permission-panel');
    const pill = byId('permission-pill');
    if (!panel) return;
    if (!panelOpen || !currentContext || currentContext.mode !== 'session' || currentContext.readonly || currentContext.tier === 'host') {
      panel.hidden = true;
      if (pill && currentContext?.tier !== 'host' && currentContext?.mode !== 'draft') {
        pill.setAttribute('aria-expanded', 'false');
      }
      return;
    }

    const ctx = currentContext;
    const saving = pendingTier(ctx)?.until === Infinity;
    const epName = endpointDisplayName(ctx.endpoint, ctx.permissionsSnapshot, t);
    const defaultTier = ctx.permissionsSnapshot?.endpoints?.[ctx.endpoint]?.tier || ctx.permissionsSnapshot?.tiers?.[ctx.endpoint] || null;
    const allowed = allowedTiersForEndpoint(ctx.endpoint, ctx.permissionsSnapshot).filter((x) => CONFIGURABLE_TIERS.includes(x));
    const options = allowed.length ? allowed : CONFIGURABLE_TIERS;

    const head = makeEl(doc, 'div', 'permission-panel-head');
    const titleWrap = makeEl(doc, 'div', 'permission-panel-title-wrap');
    titleWrap.append(makeEl(doc, 'strong', 'permission-panel-title', t('permissions.panelTitle', undefined, '本会话权限档位')));
    if (epName) titleWrap.append(makeEl(doc, 'span', 'permission-panel-endpoint', epName));
    head.append(titleWrap);
    if (defaultTier && defaultTier !== 'host') {
      head.append(
        makeEl(
          doc,
          'span',
          'permission-panel-default',
          t('permissions.endpointDefault', {tier: tierLabel(defaultTier, t)}, `端默认：${tierLabel(defaultTier, t)}`),
        ),
      );
    }

    const list = makeEl(doc, 'div', 'permission-option-list');
    list.setAttribute('role', 'radiogroup');
    list.setAttribute('aria-label', t('permissions.panelTitle', undefined, '本会话权限档位'));

    for (const tier of options) {
      const selected = ctx.tier === tier;
      const btn = makeEl(doc, 'button', `permission-option tier-${tier}` + (selected ? ' is-selected' : ''));
      btn.type = 'button';
      btn.dataset.tier = tier;
      btn.setAttribute('role', 'radio');
      btn.setAttribute('aria-checked', String(selected));
      btn.disabled = saving;

      const top = makeEl(doc, 'span', 'permission-option-top');
      top.append(makeEl(doc, 'span', 'permission-dot'));
      top.append(makeEl(doc, 'span', 'permission-option-label', tierLabel(tier, t)));
      if (selected && ctx.override) {
        top.append(makeEl(doc, 'span', 'permission-override-tag', t('permissions.overrideTag', undefined, '本会话')));
      }
      btn.append(top);
      btn.append(makeEl(doc, 'span', 'permission-option-desc', tierDescription(tier, ctx.permissionsSnapshot, t)));
      btn.addEventListener('click', () => handleTierClick(tier));
      list.append(btn);
    }

    const children = [head, list];

    if (turboConfirmPending) {
      const confirmBox = makeEl(doc, 'div', 'permission-turbo-confirm');
      confirmBox.setAttribute('role', 'alertdialog');
      confirmBox.append(makeEl(doc, 'strong', 'permission-turbo-confirm-title', t('permissions.turboConfirmTitle', undefined, '确认开启完全免授权 (Turbo)？')));
      confirmBox.append(makeEl(doc, 'p', 'permission-turbo-confirm-body', t('permissions.turboConfirmBody', undefined, '模型将直接执行命令与修改文件而不再询问确认')));
      confirmBox.append(makeEl(doc, 'p', 'permission-turbo-confirm-sub', t('permissions.turboConfirmSub', undefined, '此设置仅对当前会话生效，你随时可以切回「每次询问」或「自动放行编辑」。')));

      const confirmActions = makeEl(doc, 'div', 'permission-turbo-confirm-actions');
      const approveBtn = makeEl(
        doc,
        'button',
        'approval-btn is-turbo-confirm',
        saving ? t('permissions.saving', undefined, '保存中…') : t('permissions.turboConfirmApprove', undefined, '我了解风险，开启 Turbo'),
      );
      approveBtn.type = 'button';
      approveBtn.dataset.action = 'confirm-turbo';
      approveBtn.disabled = saving;
      approveBtn.addEventListener('click', () => {
        markTurboConfirmed();
        turboConfirmPending = false;
        submitTier('turbo');
      });

      const cancelBtn = makeEl(doc, 'button', 'approval-btn is-ghost', t('permissions.turboConfirmCancel', undefined, '取消'));
      cancelBtn.type = 'button';
      cancelBtn.dataset.action = 'cancel-turbo';
      cancelBtn.disabled = saving;
      cancelBtn.addEventListener('click', () => {
        turboConfirmPending = false;
        renderPanel();
      });

      confirmActions.append(approveBtn, cancelBtn);
      confirmBox.append(confirmActions);
      children.push(confirmBox);
    }

    if (errorText) {
      const errEl = makeEl(doc, 'div', 'permission-error', errorText);
      errEl.setAttribute('role', 'alert');
      children.push(errEl);
    }

    if (ctx.override) {
      const foot = makeEl(doc, 'div', 'permission-panel-foot');
      const resetBtn = makeEl(
        doc,
        'button',
        'permission-reset-btn',
        saving ? t('permissions.saving', undefined, '保存中…') : t('permissions.resetDefault', undefined, '恢复默认端配置'),
      );
      resetBtn.type = 'button';
      resetBtn.dataset.action = 'reset-default';
      resetBtn.disabled = saving;
      resetBtn.addEventListener('click', () => {
        turboConfirmPending = false;
        submitTier(null);
      });
      foot.append(resetBtn);
      children.push(foot);
    }

    panel.replaceChildren(...children);
    panel.hidden = false;
    if (pill) pill.setAttribute('aria-expanded', 'true');
  }

  function handlePillClick() {
    if (!currentContext) return;
    if (currentContext.readonly || currentContext.mode === 'draft' || currentContext.tier === 'host') {
      // Fixed host endpoints and draft previews never show a tier-switching dropdown;
      // clicking toggles the compact read-only explanation note for touch devices.
      readonlyNoteOpen = !readonlyNoteOpen;
      panelOpen = false;
      const panel = byId('permission-panel');
      if (panel) panel.hidden = true;
      applyPillAppearance(currentContext);
      return;
    }
    const nextOpen = !panelOpen;
    if (nextOpen && typeof onBeforeOpen === 'function') onBeforeOpen();
    panelOpen = nextOpen;
    if (!panelOpen) {
      turboConfirmPending = false;
      errorText = '';
    }
    renderPanel();
  }

  function bindEvents() {
    if (bound || !doc) return;
    bound = true;
    const pill = byId('permission-pill');
    pill?.addEventListener('click', handlePillClick);

    doc.addEventListener('keydown', (event) => {
      if (event.key === 'Escape' && (panelOpen || readonlyNoteOpen)) {
        closePanel();
        byId('permission-pill')?.focus?.();
      }
    });

    const dismissPermissionOutside = (event) => {
      if (!panelOpen && !readonlyNoteOpen) return;
      const target = event.target;
      const panel = byId('permission-panel');
      const pillEl = byId('permission-pill');
      const noteEl = byId('permission-readonly-note');
      if (panel?.contains?.(target) || pillEl?.contains?.(target) || noteEl?.contains?.(target)) return;
      closePanel();
      event?.preventDefault?.();
      event?.stopPropagation?.();
      event?.stopImmediatePropagation?.();
      if (event?.type === 'pointerdown' && typeof globalThis.armPopoverClickGuard === 'function') {
        globalThis.armPopoverClickGuard(event);
      }
    };
    doc.addEventListener('pointerdown', dismissPermissionOutside, true);
    doc.addEventListener('click', dismissPermissionOutside, true);
  }

  function renderSession(task, {permissionsSnapshot = null, antigravityUsesCli = false} = {}) {
    bindEvents();
    if (!task) {
      hide();
      return;
    }
    const endpoint = resolveSessionEndpoint(task, {antigravityUsesCli});
    const readonly = isReadonlyEndpoint(endpoint, permissionsSnapshot) || task.permission_tier === 'host';
    const tier = task.permission_tier
      || permissionsSnapshot?.endpoints?.[endpoint]?.tier
      || permissionsSnapshot?.tiers?.[endpoint]
      || (readonly ? 'host' : null);

    if (!tier) {
      hide();
      return;
    }

    const scope = deviceScope();
    const key = JSON.stringify([scope, task.session_id, endpoint]);
    const sessionChanged = currentContext?.key !== key;
    if (sessionChanged) {
      panelOpen = false;
      readonlyNoteOpen = false;
      turboConfirmPending = false;
      errorText = '';
    }

    const pending = readonly ? null : pendingTier({key});
    const serverOverride = task.permission_override || null;
    currentContext = {
      mode: 'session',
      sessionId: task.session_id,
      key,
      scope,
      endpoint,
      tier: readonly ? 'host' : (pending?.tier || tier),
      override: readonly ? null : (pending ? pending.override : serverOverride),
      serverTier: tier,
      serverOverride,
      readonly,
      permissionsSnapshot,
    };

    applyPillAppearance(currentContext);
    if (panelOpen) renderPanel();
  }

  function getDraftHint(draft, {permissionsSnapshot = null, antigravityUsesCli = false} = {}) {
    if (!draft) return '';
    const endpoint = resolveDraftEndpoint(draft.host, {antigravityUsesCli});
    const readonly = isReadonlyEndpoint(endpoint, permissionsSnapshot);
    const epName = endpointDisplayName(endpoint, permissionsSnapshot, t);
    if (readonly) {
      return t('permissions.draftNoteHost', {endpoint: epName}, `新建「${epName}」会话将沿用宿主设置：该端由桌面应用或 IDE 自身控制权限`);
    }
    const tier = permissionsSnapshot?.endpoints?.[endpoint]?.tier || permissionsSnapshot?.tiers?.[endpoint] || null;
    if (!tier) return '';
    const tierText = tierLabel(tier, t);
    const desc = tierDescription(tier, permissionsSnapshot, t);
    return t(
      'permissions.draftNoteConfigurable',
      {endpoint: epName, tier: tierText, desc},
      `新建「${epName}」会话将使用端默认权限档位「${tierText}」：${desc}`,
    );
  }

  function renderDraft(draft, {permissionsSnapshot = null, antigravityUsesCli = false} = {}) {
    bindEvents();
    if (!draft) {
      hide();
      return '';
    }
    const endpoint = resolveDraftEndpoint(draft.host, {antigravityUsesCli});
    const readonly = isReadonlyEndpoint(endpoint, permissionsSnapshot);
    const tier = readonly
      ? 'host'
      : (permissionsSnapshot?.endpoints?.[endpoint]?.tier || permissionsSnapshot?.tiers?.[endpoint] || null);

    const changed = currentContext?.mode !== 'draft' || currentContext?.endpoint !== endpoint;
    if (changed) {
      panelOpen = false;
      readonlyNoteOpen = false;
      turboConfirmPending = false;
      errorText = '';
    }

    currentContext = {
      mode: 'draft',
      sessionId: null,
      endpoint,
      tier,
      override: null,
      readonly: true,
      permissionsSnapshot,
    };

    applyPillAppearance(currentContext);
    const panel = byId('permission-panel');
    if (panel) panel.hidden = true;
    return getDraftHint(draft, {permissionsSnapshot, antigravityUsesCli});
  }

  return {
    bindEvents,
    renderSession,
    renderDraft,
    getDraftHint,
    hide,
    closePanel,
    isPanelOpen,
    hasTurboConfirmed,
    markTurboConfirmed,
  };
}
