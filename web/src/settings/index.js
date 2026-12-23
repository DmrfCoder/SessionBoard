// Settings Modal Controller (`Tatai.settings`, M4-1).
// Works identically in local mode (`isRelay: false`) and encrypted relay web shell (`isRelay: true`)
// with graceful degradation banner and full support for permitted remote actions.

import {createCapabilitySyncTab} from './capability-sync-tab.js';
import {createAboutTab} from './about-tab.js';
import {createAppearanceTab} from './appearance-tab.js';
import {clear, el, noticeBox} from './dom.js';
import {createFeishuTab} from './feishu-tab.js';
import {createHostsTab} from './hosts-tab.js';
import {createPermissionsTab} from './permissions-tab.js';
import {createQuickLinksTab} from './quick-links-tab.js';
import {createRemoteTab} from './remote-tab.js';
import {createStorageTab} from './storage-tab.js';
import {createTeamsTab} from './teams-tab.js';

export const SETTINGS_TABS = [
  {id: 'hosts', label: '宿主接入', localOnly: false},
  {id: 'teams', label: '多 Agent 编队', localOnly: false},
  {id: 'permissions', label: '权限默认值', localOnly: false},
  {id: 'appearance', label: '外观与皮肤', localOnly: false},
  {id: 'quick-links', label: '快捷入口', localOnly: false},
  {id: 'remote', label: '远程访问与设备', localOnly: false},
  {id: 'feishu', label: '通知与集成', localOnly: false},
  {id: 'capability-sync', label: '能力同步', localOnly: false},
  {id: 'storage', label: '数据与存储', localOnly: true},
  {id: 'about', label: '关于与更新', localOnly: false},
];

export function createSettings({
  net,
  i18n = null,
  isRelay = false,
  isRemote = null,
  activeComputerName = null,
  document: doc = globalThis.document,
  setIntervalFn = globalThis.setInterval,
  clearIntervalFn = globalThis.clearInterval,
  copyText = null,
  onNotify = null,
  onPermissionsSaved = null,
  onHealthChanged = null,
  onPairingCountChanged = null,
  onDataCleared = null,
  onOpenOnboarding = null,
  themes = null,
  capabilitySync = null,
  isGuest = () => false,
} = {}) {
  const remoteNow = () => (typeof isRemote === 'function' ? Boolean(isRemote()) : Boolean(isRelay));
  let modalEl = null;
  let bodyEl = null;
  let navButtons = new Map();
  let activeTabId = remoteNow() ? 'permissions' : 'hosts';
  let activeController = null;
  let tabRequests = null;
  let isOpen = false;
  let keydownHandler = null;
  let lastAutoRefreshAt = 0;

  const hooks = {
    onNotify,
    onPermissionsSaved,
    onHealthChanged,
    onPairingCountChanged,
    onDataCleared,
    onOpenOnboarding,
  };

  function getHostRoot() {
    if (!doc) return null;
    return (typeof doc.getElementById === 'function' && doc.getElementById('console-modal-root'))
      || doc.body
      || doc.documentElement;
  }

  const availableTabs = () => SETTINGS_TABS.filter(tab =>
    (tab.id !== 'capability-sync' || (capabilitySync && !isGuest()))
    && (tab.id !== 'quick-links' || !isGuest()));

  function makeTabController(tabId, signal) {
    const transport = net?.transport;
    const sameComputer = () => net?.transport === transport;
    const common = {
      net: {
        transport,
        settingsSignal: signal,
        request(path, init = {}) {
          if (!sameComputer()) throw new DOMException('已切换电脑', 'AbortError');
          return net.request(path, {
            signal: !init.method || init.method === 'GET' ? signal : undefined,
            ...init,
          });
        },
      },
      i18n,
      doc,
      isRelay: remoteNow(),
      onNotify: (...args) => hooks.onNotify?.(...args),
    };
    switch (tabId) {
      case 'hosts':
        return createHostsTab({...common, onHealthChanged: (h) => { if (!signal.aborted && sameComputer()) hooks.onHealthChanged?.(h); }});
      case 'teams':
        return createTeamsTab(common);
      case 'permissions':
        return createPermissionsTab({...common, onPermissionsSaved: (s) => { if (sameComputer()) hooks.onPermissionsSaved?.(s); }});
      case 'appearance':
        return createAppearanceTab({doc, themes, onNotify: common.onNotify});
      case 'quick-links':
        return createQuickLinksTab({...common, onSaved: prefs => {
          if (sameComputer() && !isGuest()) hooks.onQuickLinksSaved?.(prefs);
        }});
      case 'remote':
        return createRemoteTab({
          ...common,
          setIntervalFn,
          clearIntervalFn,
          copyText,
          onPairingCountChanged: (n) => { if (!signal.aborted && sameComputer()) hooks.onPairingCountChanged?.(n); },
        });
      case 'feishu':
        return createFeishuTab({
          ...common,
          setIntervalFn,
          clearIntervalFn,
          copyText,
        });
      case 'capability-sync':
        return createCapabilitySyncTab({...common, isGuest, isRemote: remoteNow, capabilitySync: {
          refresh: () => capabilitySync.refresh(),
          open: tab => {
            close();
            return capabilitySync.open(tab);
          },
        }});
      case 'storage':
        return createStorageTab({...common, onDataCleared: (d) => { if (sameComputer()) hooks.onDataCleared?.(d); }});
      case 'about':
        return createAboutTab({
          ...common,
          onOpenOnboarding: () => {
            close();
            hooks.onOpenOnboarding?.();
          },
        });
      default:
        return createHostsTab(common);
    }
  }

  function switchTab(tabId) {
    const valid = availableTabs().some((t) => t.id === tabId) ? tabId : (remoteNow() ? 'permissions' : 'hosts');
    activeTabId = valid;
    for (const [id, btn] of navButtons.entries()) {
      if (id === activeTabId) btn.classList.add('active');
      else btn.classList.remove('active');
      btn.setAttribute('aria-selected', id === activeTabId ? 'true' : 'false');
    }
    tabRequests?.abort();
    if (activeController && typeof activeController.destroy === 'function') {
      activeController.destroy();
    }
    tabRequests = new AbortController();
    activeController = makeTabController(activeTabId, tabRequests.signal);
    if (bodyEl) {
      clear(bodyEl);
      const panel = el(doc, 'div', {className: 'cn-tab-panel', dataset: {tabPanel: activeTabId}});
      bodyEl.append(panel);
      return activeController.mount(panel);
    }
    return Promise.resolve();
  }

  function buildModal() {
    navButtons = new Map();
    const nav = el(doc, 'div', {className: 'cn-tabs', attrs: {role: 'tablist'}});
    for (const tab of availableTabs()) {
      const btn = el(doc, 'button', {
        type: 'button',
        className: `cn-tab-btn${tab.id === activeTabId ? ' active' : ''}`,
        text: tab.label,
        dataset: {settingsTab: tab.id},
        attrs: {role: 'tab', 'aria-selected': tab.id === activeTabId ? 'true' : 'false'},
        on: {click: () => { switchTab(tab.id); }},
      });
      navButtons.set(tab.id, btn);
      nav.append(btn);
    }

    bodyEl = el(doc, 'div', {className: 'cn-modal-body'});

    const isRemoteMode = remoteNow();
    const remoteTargetName = typeof activeComputerName === 'function' ? activeComputerName() : '';
    const header = el(
      doc,
      'div',
      {className: 'cn-modal-header'},
      el(
        doc,
        'div',
        {className: 'cn-modal-title-row'},
        el(doc, 'h2', {className: 'cn-modal-title', text: '设置'}),
        isRemoteMode ? el(doc, 'span', {className: 'cn-badge cn-badge-info', text: remoteTargetName ? `远程连接 · ${remoteTargetName}` : '远程连接模式'}) : null,
      ),
      el(doc, 'button', {
        type: 'button',
        className: 'cn-icon-close',
        text: '×',
        attrs: {'aria-label': '关闭设置'},
        dataset: {action: 'close-settings'},
        on: {click: () => close()},
      }),
    );

    const remoteBanner = isRemoteMode
      ? noticeBox(
          doc,
          '当前为远程连接，宿主插件与数据清理请在电脑端设置；多 Agent 编队、飞书通知、能力同步与会话权限可直接在此配置。',
          'info',
        )
      : null;

    const dialog = el(
      doc,
      'div',
      {className: 'cn-modal cn-settings-modal', attrs: {role: 'dialog', 'aria-modal': 'true', 'aria-label': '设置'}},
      header,
      remoteBanner,
      el(doc, 'div', {className: 'cn-settings-shell'}, nav, bodyEl),
    );

    const backdrop = el(
      doc,
      'div',
      {
        className: 'cn-modal-backdrop',
        id: 'settings-modal-backdrop',
        dataset: {modal: 'settings'},
        on: {
          click: (e) => {
            if (e.target === backdrop) close();
          },
        },
      },
      dialog,
    );
    return backdrop;
  }

  function open(tabId = null) {
    const host = getHostRoot();
    if (!host) return Promise.resolve();
    if (!isOpen) {
      if (tabId && availableTabs().some((t) => t.id === tabId)) {
        activeTabId = tabId;
      } else if (remoteNow() && !tabId) {
        activeTabId = 'permissions';
      } else if (!remoteNow() && !tabId) {
        activeTabId = 'hosts';
      }
      modalEl = buildModal();
      host.append(modalEl);
      isOpen = true;
      keydownHandler = (e) => {
        if (e.key === 'Escape') close();
      };
      doc.addEventListener?.('keydown', keydownHandler);
      return switchTab(activeTabId);
    }
    if (tabId && tabId !== activeTabId) {
      return switchTab(tabId);
    }
    return activeController?.refresh ? activeController.refresh() : Promise.resolve();
  }

  function close() {
    if (!isOpen) return;
    isOpen = false;
    tabRequests?.abort();
    if (activeController && typeof activeController.destroy === 'function') {
      activeController.destroy();
    }
    activeController = null;
    tabRequests = null;
    if (keydownHandler) {
      doc.removeEventListener?.('keydown', keydownHandler);
      keydownHandler = null;
    }
    if (modalEl && typeof modalEl.remove === 'function') modalEl.remove();
    modalEl = null;
    bodyEl = null;
    navButtons = new Map();
  }

  function bindHooks(nextHooks = {}) {
    Object.assign(hooks, nextHooks);
  }

  return {
    open,
    close,
    switchTab,
    bindHooks,
    isOpen: () => isOpen,
    activeTab: () => activeTabId,
    refreshActive() {
      if (!isOpen || !activeController?.refresh) return Promise.resolve();
      if (activeTabId === 'permissions' || activeTabId === 'appearance' || activeTabId === 'feishu') return Promise.resolve();
      const now = Date.now();
      if (now - lastAutoRefreshAt < 2500) return Promise.resolve();
      lastAutoRefreshAt = now;
      return activeController.refresh({background: true});
    },
  };
}

export {encodeQrMatrix, qrSvgPath, createQrSvgElement} from './qr.js';
export {buildEditablePermissionsState} from './permissions-tab.js';
