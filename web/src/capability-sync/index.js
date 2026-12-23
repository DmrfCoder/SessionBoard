import {el, tr} from '../settings/dom.js';
import {REMOTE_NOTICE, SCOPES, TABS, records, renderCapabilitySync, visibleRepo} from './render.js';

const API = '/api/capability-sync';

// Wave 3 transport seam. GET status returns {config, repos, devices, inventory,
// quarantine, conflicts, dedup, history}. Repo snapshots explicitly expose
// available, and version on disk comes from files_synced, separate from
// host_reload_boundary. All writes are local, including probes and scans.
const LONG_OPERATIONS = new Set([
  'repos/probe', 'inventory/scan', 'initialize', 'sync', 'dedup', 'cli/align', 'rollback', 'uninstall',
]);

export async function requestCapabilitySync(net, route, {data, signal, timeoutMs} = {}) {
  const method = data === undefined ? 'GET' : route === 'config' ? 'PUT' : 'POST';
  const reading = method === 'GET';
  timeoutMs ??= reading ? (net.transport?.name === 'relay' ? 25000 : 15000)
    : LONG_OPERATIONS.has(route) ? 90000 : 30000;
  const controller = new AbortController();
  const signals = new Set([signal, reading ? net.settingsSignal : null].filter(Boolean));
  const abort = () => controller.abort(new DOMException('请求已取消', 'AbortError'));
  for (const source of signals) {
    if (source.aborted) abort();
    else source.addEventListener('abort', abort, {once: true});
  }
  const timer = setTimeout(() => controller.abort(new Error(reading
    ? '能力同步状态读取超时，请点击重试' : '能力同步操作超时，请刷新查看最新状态')), timeoutMs);
  let rejectAbort;
  const aborted = new Promise((_, reject) => {
    rejectAbort = () => reject(controller.signal.reason);
  });
  controller.signal.addEventListener('abort', rejectAbort, {once: true});
  const request = async () => {
    const options = {method, cache: 'no-store', signal: controller.signal};
    if (data !== undefined) {
      options.headers = {'Content-Type': 'application/json'};
      options.body = JSON.stringify(data);
    }
    const response = await net.request(`${API}/${route}`, options);
    const result = await response.json().catch(() => null);
    const diagnostic = result?.probe || result;
    if (route === 'repos/probe' && response.status < 500 && typeof diagnostic?.pull_ok === 'boolean') {
      return diagnostic;
    }
    if (!response.ok || !result || result.ok === false) {
      throw new Error(result?.message || result?.error || `能力同步请求失败（${response.status}）`);
    }
    return result;
  };
  try {
    if (controller.signal.aborted) throw controller.signal.reason;
    return await Promise.race([aborted, request()]);
  } finally {
    clearTimeout(timer);
    controller.signal.removeEventListener('abort', rejectAbort);
    for (const source of signals) source.removeEventListener('abort', abort);
  }
}

function editableConfig(config) {
  return {
    enabled: config?.enabled === true,
    auto_sync: config?.auto_sync !== false,
    cli_auto_align: config?.cli_auto_align !== false,
    global_rules_enabled: config?.global_rules_enabled !== false,
    repos: Object.fromEntries(SCOPES.map(scope => {
      const repo = config?.repos?.[scope];
      return [scope, {enabled: repo?.enabled === true, url: repo?.url || '', branch: repo?.branch || 'main'}];
    })),
  };
}

const emptySkill = () => ({scope: '', name: '', content: ''});

function initializationPreview(inventory, previewId, repos) {
  const suggestions = Object.fromEntries([...SCOPES, 'upstream_cli'].map(scope => {
    const assets = inventory.suggestions?.[scope] || [];
    return [scope, assets.map(asset => {
      if (scope === 'upstream_cli') return asset;
      const entries = (asset.entries || []).filter(entry => !entry.is_symlink && !entry.error);
      const hashes = new Set(entries.map(entry => entry.tree_hash));
      const canAssign = asset.kind === 'cli' ? Boolean(asset.recipe)
        : ['skill', 'plugin', 'rule'].includes(asset.kind) && hashes.size === 1
          && !hashes.has(undefined) && !hashes.has(null);
      const targetScope = canAssign && repos[scope].enabled && ['skill', 'plugin'].includes(asset.kind)
        ? scope : '';
      return {...asset, canAssign, targetScope};
    })];
  }));
  return {...inventory, suggestions, preview_id: previewId || inventory.preview_id};
}

export function createCapabilitySync({
  net, i18n, document: doc = globalThis.document, isGuest = () => false,
  isRemote = () => false, onNotify,
} = {}) {
  const node = (tag, opts, ...children) => el(doc, tag, opts, ...children);
  const t = (key, fallback) => tr(i18n, `capabilitySync.${key}`, undefined, fallback);
  let button, badge, opener, dialog, body, nav, feedbackNode, confirmSlot, reloadButton;
  let tab = 'overview', selectedDevice = null, destroyed = false, dialogOpen = false;
  let status, configDraft, configDirty = false, skill = emptySkill(), preview, probes = {}, feedback, confirmation;
  let context, load, mutation, unsubscribeSwitch;
  let filters = {query: '', scope: '', kind: ''}, showCreate = false;
  let expanded = new Set();
  const allowed = () => !destroyed && !isGuest();
  const belongs = origin => allowed() && origin === context &&
    origin?.transport === net.transport && origin?.remote === Boolean(isRemote());

  function updateBoard() {
    if (!button) return;
    const total = records(status?.quarantine).length + records(status?.conflicts)
      .filter(item => SCOPES.includes(item.scope) && visibleRepo(status?.repos?.[item.scope])).length;
    button.hidden = !allowed() || (status?.config?.enabled !== true && total === 0);
    if (badge) {
      badge.hidden = !allowed() || total <= 0;
      badge.textContent = total > 99 ? '99+' : String(total);
    }
  }

  function close() {
    if (dialogOpen) {
      dialogOpen = false;
      dialog.close();
      if (allowed() && !opener?.hidden) opener?.focus();
    }
    confirmation = null;
  }

  function clearContext() {
    load?.abort();
    mutation?.abort();
    load = mutation = null;
    status = configDraft = preview = feedback = confirmation = null;
    configDirty = false;
    probes = {};
    skill = emptySkill();
    selectedDevice = null;
    filters = {query: '', scope: '', kind: ''};
    showCreate = false;
    expanded = new Set();
    context = null;
  }

  function currentContext() {
    if (!allowed()) {
      clearContext();
      close();
      dialog?.remove();
      dialog = null;
      updateBoard();
      return null;
    }
    if (!belongs(context)) {
      clearContext();
      context = {transport: net.transport, remote: Boolean(isRemote())};
    }
    return context;
  }

  function render() {
    updateBoard();
    if (!dialogOpen || !belongs(context)) return;
    const origin = context;
    const activeTab = tab;
    reloadButton.disabled = Boolean(load || mutation);
    const tabs = Object.entries(TABS).map(([key, label]) => node('button', {
      type: 'button', className: 'cn-btn cn-btn-secondary', text: t(key, label),
      dataset: {tab: key}, attrs: {'aria-pressed': activeTab === key},
      on: {click: () => {
        if (!belongs(origin)) return refresh();
        tab = key;
        confirmation = null;
        render();
        nav.children[Object.keys(TABS).indexOf(key)]?.focus();
      }},
    }));
    nav.replaceChildren(...tabs);
    feedbackNode.textContent = feedback?.text || '';
    feedbackNode.dataset.tone = feedback?.tone || '';
    confirmSlot.replaceChildren();
    if (confirmation) {
      const pending = confirmation;
      confirmSlot.append(node('div', {className: 'cap-sync-confirm', attrs: {role: 'group', 'aria-label': '确认操作'}},
        node('p', {text: pending.message}),
        node('button', {type: 'button', className: 'cn-btn cn-btn-secondary', text: '取消',
          on: {click: () => { confirmation = null; render(); }}}),
        node('button', {type: 'button', className: 'cn-btn cn-btn-danger', text: '确认执行',
          disabled: Boolean(mutation), on: {click: () => {
            if (confirmation !== pending) return;
            confirmation = null;
            return act(origin, pending.route, pending.data);
          }}})));
      confirmSlot.firstElementChild?.children[1]?.focus();
    }
    const view = status ? renderCapabilitySync(tab, status, {
      document: doc, i18n, readonly: false, busy: Boolean(mutation || load),
      configDraft: configDraft || editableConfig(status.config), skill, preview, probes, selectedDevice,
      filters, showCreate, expanded,
      filter(key, value) {
        if (!belongs(origin)) return;
        filters = {...filters, [key]: value};
        const input = doc.activeElement;
        const position = input?.selectionStart;
        render();
        if (key === 'query') {
          const search = body.querySelector?.('.cap-sync-search');
          search?.focus();
          if (typeof position === 'number') search?.setSelectionRange?.(position, position);
        }
      },
      clearFilters() { if (belongs(origin)) { filters = {query: '', scope: '', kind: ''}; render(); } },
      toggleCreate() { if (belongs(origin)) { showCreate = !showCreate; render(); } },
      toggleDescription(key) {
        if (!belongs(origin)) return;
        if (expanded.has(key)) expanded.delete(key); else expanded.add(key);
        render();
      },
      viewScope(scope) { if (belongs(origin)) { tab = 'assets'; filters.scope = scope; render(); } },
      updateConfig(redraw = false) {
        configDirty = true;
        if (redraw && preview) render();
      },
      selectDevice(id) {
        selectedDevice = id === selectedDevice ? null : id;
        render();
        const focusTarget = body.querySelector?.(selectedDevice ? '.cap-sync-drawer button' : '.cap-sync-device[aria-expanded="false"]');
        focusTarget?.focus();
      },
      feedback(text) { feedback = {tone: 'error', text}; render(); },
      action: (route, data) => act(origin, route, data),
      confirm(message, route, data) {
        if (!belongs(origin) || mutation || load) return;
        confirmation = {message, route, data};
        render();
      },
    }) : node('p', {className: 'cap-sync-muted', text: load ? '正在加载同步状态…' : '暂无同步状态'});
    if (origin.remote) {
      body.replaceChildren(node('p', {className: 'cap-sync-readonly', text: t('remoteNotice', REMOTE_NOTICE)}), view);
    } else {
      body.replaceChildren(view);
    }
  }

  async function refresh({background = false} = {}) {
    if (background && (load || mutation)) return;
    const origin = currentContext();
    if (!origin || mutation) return;
    load?.abort();
    const controller = load = new AbortController();
    if (feedback?.readError) feedback = null;
    render();
    try {
      const [result, details] = await Promise.all([
        requestCapabilitySync(net, 'status', {signal: controller.signal}),
        dialogOpen ? requestCapabilitySync(net, 'assets', {signal: controller.signal}).catch(() => null) : null,
      ]);
      if (!belongs(origin) || load !== controller) return;
      status = result.status || result;
      const assets = details?.assets || details;
      if (assets?.inventory) status = {...status, inventory: assets.inventory};
      if (assets?.quarantine) status = {...status, quarantine: assets.quarantine};
      if (!configDirty) configDraft = editableConfig(status.config);
      return status;
    } catch (error) {
      if (belongs(origin) && load === controller) {
        feedback = {tone: 'error', text: error.message, readError: true};
      }
    } finally {
      if (load === controller) {
        load = null;
        if (!allowed()) currentContext();
        render();
      }
    }
  }

  async function act(origin, route, data) {
    if (!belongs(origin) || mutation || load) return;
    if (route === 'config') {
      const invalid = SCOPES.some(scope => {
        const repo = data.repos[scope];
        return repo.enabled && (!repo.url.trim() || !repo.branch.trim());
      });
      if (invalid) {
        feedback = {tone: 'error', text: '请为已启用的仓库填写 Git URL 和同步分支。'};
        render();
        return;
      }
    }
    const controller = mutation = new AbortController();
    feedback = {tone: 'neutral', text: '正在处理…'};
    render();
    let reload = false;
    try {
      const result = await requestCapabilitySync(net, route, {data, signal: controller.signal});
      if (!belongs(origin) || mutation !== controller) return;
      if (route === 'repos/probe') {
        probes[data.scope] = result;
        feedback = null;
      } else if (route === 'inventory/scan') {
        preview = initializationPreview(result.inventory || result.preview || result,
          result.preview_id, configDraft.repos);
        feedback = {tone: 'ok', text: '扫描完成，请核对分仓预览。'};
      } else {
        if (route === 'config' || route === 'uninstall') {
          configDirty = false;
          if (result.config) configDraft = editableConfig(result.config);
        }
        if (route === 'initialize') preview = null;
        if (route === 'skills/create') { skill = emptySkill(); showCreate = false; }
        const message = result.deferred === 'device_busy' ? '设备正在忙，已完成体检，安装或升级留待空闲时执行。'
          : route === 'sync' ? '已触发同步' : '操作成功';
        feedback = {tone: 'ok', text: result.message || message};
        onNotify?.(feedback.text, 'ok');
        reload = true;
      }
    } catch (error) {
      if (belongs(origin) && mutation === controller) {
        feedback = {tone: 'error', text: error.message};
        onNotify?.(feedback.text, 'error');
      }
    } finally {
      if (mutation === controller) {
        mutation = null;
        if (!allowed()) currentContext();
        render();
      }
    }
    if (reload && belongs(origin)) await refresh();
  }

  function buildDialog() {
    const title = node('h2', {id: 'cap-sync-title', className: 'cn-modal-title', text: t('title', '能力同步')});
    reloadButton = node('button', {type: 'button', className: 'cn-btn cn-btn-secondary',
      text: '刷新', on: {click: refresh}});
    nav = node('nav', {className: 'cap-sync-tabs', attrs: {'aria-label': '能力同步页面'}});
    feedbackNode = node('p', {className: 'cap-sync-feedback', attrs: {role: 'status'}});
    confirmSlot = node('div');
    body = node('div', {className: 'cn-modal-body cap-sync-body'});
    dialog = node('dialog', {id: 'capability-sync-dialog', className: 'cn-modal cap-sync-dialog',
      attrs: {'aria-labelledby': title.id}, on: {cancel: event => { event.preventDefault(); close(); }}},
      node('header', {className: 'cn-modal-header'}, title,
        node('div', {className: 'cap-sync-actions'}, reloadButton,
          node('button', {type: 'button', className: 'cn-btn cn-btn-secondary', text: '关闭', on: {click: close}}))),
      nav, feedbackNode, confirmSlot, body);
    (doc.getElementById('console-modal-root') || doc.body).append(dialog);
  }

  async function open(tabId = 'overview') {
    if (!currentContext()) return;
    if (Object.hasOwn(TABS, tabId)) tab = tabId;
    if (!dialog) buildDialog();
    if (!dialogOpen) {
      opener = doc.activeElement || button;
      dialogOpen = true;
      dialog.showModal();
    }
    render();
    return refresh();
  }

  const openBoard = () => open();
  function bindBoard(binding = {}) {
    button?.removeEventListener('click', openBoard);
    unsubscribeSwitch?.();
    unsubscribeSwitch = binding.computers?.subscribeSwitch?.(() => {
      clearContext();
      updateBoard();
      const origin = currentContext();
      queueMicrotask(() => {
        if (belongs(origin)) void refresh();
      });
    });
    ({button, badge} = binding);
    if (button) {
      button.setAttribute('aria-haspopup', 'dialog');
      button.setAttribute('aria-controls', 'capability-sync-dialog');
      button.addEventListener('click', openBoard);
    }
    updateBoard();
    return refresh();
  }

  return {bindBoard, open, close, refresh, refreshBadge() {
    if (!dialogOpen && !load) return refresh();
  }, destroy() {
    close();
    destroyed = true;
    unsubscribeSwitch?.();
    updateBoard();
    clearContext();
    button?.removeEventListener('click', openBoard);
    dialog?.remove();
    button = badge = dialog = null;
  }};
}
