// Settings Tab 1: 宿主接入 (M4-1)
// Displays all 4 hosts, detected CLI/App versions, verified ranges, install/uninstall/repair buttons,
// App Translocation warning, and Antigravity App vs Turbo CLI transport switcher.

import {createTeamAidenGeminiSection} from './aiden-gemini-card.js';
import {createConcurrencySection} from './concurrency-card.js';
import {
  createLatestSettingsLoad,
  fetchAdminHealth,
  fetchAntigravityTransport,
  getWorktrees,
  installHostHooks,
  repairHostHooks,
  setWorktreeSettings,
  uninstallHostHooks,
  updateAntigravityTransport,
} from './api.js';
import {
  HOST_DISPLAY_NAMES,
  HOST_ORDER,
  badge,
  clear,
  el,
  errorMessage,
  formatHostVersions,
  formatVerifiedRange,
  noticeBox,
  versionStatusMeta,
} from './dom.js';

const WORKTREE_SETTINGS = [
  {
    key: 'auto_merge_on_complete',
    section: 'worktree-auto-merge',
    title: 'Git Worktree 自动合回原分支',
    label: 'Worktree 自动合回默认设置',
    groupLabel: 'Git Worktree 自动合回默认设置',
    description: '新建托管 Worktree 会话的默认设置。开启后授权模型在代码改动就绪时自主决定合回时机；纯问答、Demo 预览或要求暂缓时留在隔离分支，不触发合回或部署。关闭时一律手动合回。',
  },
  {
    key: 'auto_deploy_after_merge',
    section: 'worktree-auto-deploy',
    title: '合回后默认自动部署',
    label: '合回后默认自动部署',
    description: '新建托管 Worktree 会话的默认设置。开启后授权模型在改动就绪时自主决定合回并部署；纯问答、Demo 预览或要求暂缓时留在隔离分支，不触发合回或部署。关闭时一律手动部署。可在单个会话顶栏随时切换。',
  },
  {
    key: 'auto_commit_main_after_deploy',
    section: 'worktree-auto-commit-deploy',
    title: '全量部署后自动提交主干',
    label: '全量部署后自动提交主干',
    description: '全量部署验收通过且主干无其他活跃写入会话时，自动对主干执行全量 add 与本地 commit 对齐线上并保持主干干净。若检测到疑似敏感文件、未忽略临时目录或超大文件，将阻断自动提交并提示。',
    note: '开启远端同步时自动推送，关闭时仅保留本地提交',
  },
  {
    key: 'sync_remote_before_deploy',
    section: 'worktree-sync-remote-deploy',
    title: '部署前同步并推送远端',
    label: '部署前同步并推送远端',
    description: '主干部署前自动拉取远端更新，与本地主干合并并推送到远端上游，再部署同步后的提交。部署后产生的新提交也会推送。无远端或未配置上游分支时自动跳过，部署前合并冲突或推送失败时阻断部署。',
  },
  {
    key: 'enforce_isolated_writes',
    section: 'worktree-enforce-isolated-writes',
    title: '业务改码默认强制隔离分支',
    label: '业务改码默认强制隔离分支',
    description: '在支持的 Git 仓库新建会话时，默认使用隔离分支改码，也可选择主仓只读问答。关闭后可自行勾选是否启用 Git Worktree 隔离。',
  },
];

export function createHostsTab({net, doc, isRelay, onNotify, onHealthChanged}) {
  const aidenGemini = createTeamAidenGeminiSection({net, doc, onNotify});
  const concurrencySection = createConcurrencySection({net, doc, onNotify});
  let root = null;
  let health = null;
  let agyTransport = null;
  let loading = false;
  let busyHost = null;
  let busyTransport = false;
  let transportSettledUntil = 0;
  const latestLoad = createLatestSettingsLoad();
  const latestWorktrees = createLatestSettingsLoad();
  const worktreeSettledUntil = new Map();
  let worktreeSettings = null;
  let worktreePending = false;
  let worktreeSavingKey = null;
  let worktreeFeedback = null;
  let feedback = null;
  let traeWorkspace = '';

  function setFeedback(text, tone = 'info') {
    feedback = text ? {text, tone} : null;
    render();
  }

  async function loadWorktreeSettings() {
    if (!root || worktreePending) return;
    const {signal, isCurrent} = latestWorktrees.start();
    worktreePending = true;
    worktreeFeedback = null;
    render();
    const key = WORKTREE_SETTINGS[0].key;
    const fallback = '无法读取全局 Worktree 设置，请刷新后重试';
    try {
      const res = await getWorktrees(net, {signal});
      if (!isCurrent()) return;
      if (!res.ok || res.data.ok === false) {
        worktreeFeedback = {key, text: errorMessage(res, fallback)};
        return;
      }
      worktreeSettings = Object.fromEntries(WORKTREE_SETTINGS.map(({key}) => [
        key, Date.now() < (worktreeSettledUntil.get(key) || 0)
          ? worktreeSettings[key] : res.data.settings?.[key] !== false,
      ]));
    } catch (error) {
      if (isCurrent()) worktreeFeedback = {key, text: error.message || fallback};
    } finally {
      if (isCurrent()) {
        worktreePending = false;
        render();
      }
    }
  }

  async function saveWorktreeSetting({key, label}, enabled) {
    if (worktreePending || !worktreeSettings || worktreeSettings[key] === enabled) return;
    const previous = worktreeSettings;
    worktreePending = true;
    worktreeSavingKey = key;
    worktreeSettings = {...previous, [key]: enabled};
    worktreeFeedback = null;
    render();
    const fallback = `保存${label}失败，请重试`;
    try {
      const res = await setWorktreeSettings(net, {[key]: enabled});
      if (res.ok && res.data.ok !== false && typeof res.data.settings?.[key] === 'boolean') {
        worktreeSettings = {...worktreeSettings, ...res.data.settings};
        worktreeSettledUntil.set(key, Date.now() + 5000);
        onNotify?.(`已${worktreeSettings[key] ? '开启' : '关闭'} ${label}`, 'ok');
      } else {
        const text = res.status === 403
          ? '当前设备无权修改全局 Worktree 设置，请在主机端修改或授权。'
          : errorMessage(res, fallback);
        throw new Error(text);
      }
    } catch (error) {
      worktreeSettings = previous;
      worktreeFeedback = {key, text: error.message || fallback};
      onNotify?.(worktreeFeedback.text, 'error');
    } finally {
      worktreeSavingKey = null;
      worktreePending = false;
      render();
    }
  }

  function renderWorktreeCard(setting) {
    const {key, section, title, groupLabel = title, description, note} = setting;
    const value = worktreeSettings?.[key];
    const feedback = worktreeFeedback?.key === key && noticeBox(doc, worktreeFeedback.text, 'error');
    if (feedback) feedback.setAttribute('role', 'alert');
    return el(
      doc,
      'div',
      {className: 'cn-card', dataset: {section}},
      el(doc, 'div', {className: 'cn-card-head'},
        el(doc, 'div', {className: 'cn-card-title-group'},
          el(doc, 'h4', {className: 'cn-card-title', text: title}),
          value === undefined ? null : badge(doc, value ? '默认开启' : '默认关闭', value ? 'ok' : 'muted'),
          note ? badge(doc, note, 'info') : null,
        ),
      ),
      el(doc, 'p', {
        className: 'cn-muted',
        text: description,
      }),
      el(doc, 'div', {
        className: 'cn-segmented worktree-default-controls',
        attrs: {role: 'group', 'aria-label': groupLabel, 'aria-busy': worktreePending},
      }, ...[true, false].map(enabled => el(doc, 'button', {
        type: 'button',
        className: `cn-seg-btn${value === enabled ? ' active' : ''}${worktreeSavingKey === key && value === enabled ? ' is-action-busy' : ''}`,
        text: worktreeSavingKey === key && value === enabled ? '保存中…' : enabled ? '开启（默认）' : '关闭',
        attrs: {'aria-pressed': value === enabled},
        disabled: worktreePending || value === undefined,
        on: {click: () => saveWorktreeSetting(setting, enabled)},
      }))),
      feedback || null,
    );
  }

  async function load({probe = true, refresh = false, background = false} = {}) {
    if (!root || (background && loading)) return;
    const {signal, isCurrent} = latestLoad.start();
    loading = true;
    if (!background && feedback?.tone === 'error') feedback = null;
    render();
    try {
      const [hRes, trRes] = await Promise.all([
        isRelay ? null : fetchAdminHealth(net, {probe, refresh, signal}),
        fetchAntigravityTransport(net, {signal}),
      ]);
      if (!isCurrent()) return;
      if (hRes?.ok) {
        health = hRes.data;
        onHealthChanged?.(health);
      } else if (hRes) {
        setFeedback(errorMessage(hRes, '无法获取宿主探测状态'), 'error');
      }
      if (trRes.ok && !busyTransport && Date.now() >= transportSettledUntil) agyTransport = trRes.data;
    } catch (error) {
      if (isCurrent()) setFeedback(error.message || '读取宿主接入状态失败，请稍后重试', 'error');
    } finally {
      if (isCurrent()) {
        loading = false;
        render();
      }
    }
  }

  async function runHostAction(hostId, action) {
    if (isRelay || busyHost) return;
    busyHost = `${hostId}:${action}`;
    feedback = null;
    render();
    try {
      const payload = {};
      if (hostId === 'trae' && action !== 'uninstall' && traeWorkspace.trim()) {
        payload.workspace = traeWorkspace.trim();
      }
      const res = action === 'install'
        ? await installHostHooks(net, hostId, payload)
        : action === 'uninstall'
          ? await uninstallHostHooks(net, hostId, payload)
          : await repairHostHooks(net, hostId, payload);
      if (res.ok) {
        const verb = action === 'install' ? '安装完成' : action === 'uninstall' ? '已卸载' : '已修复并重装';
        const msg = `${HOST_DISPLAY_NAMES[hostId] || hostId} 插件/钩子${verb}`;
        feedback = {text: msg, tone: 'ok'};
        if (typeof onNotify === 'function') onNotify(msg, 'ok');
        await load({probe: true, refresh: true});
        return;
      }
      const msg = errorMessage(res, `${HOST_DISPLAY_NAMES[hostId] || hostId} 操作失败`);
      feedback = {text: msg, tone: res.status === 409 ? 'warn' : 'error'};
      if (typeof onNotify === 'function') onNotify(msg, 'error');
    } catch (error) {
      feedback = {text: error.message || '网络请求失败，无法完成宿主操作', tone: 'error'};
      onNotify?.(feedback.text, 'error');
    } finally {
      busyHost = null;
      render();
    }
  }

  async function switchAntigravityMode(mode) {
    if (busyTransport) return;
    const previous = agyTransport;
    busyTransport = true;
    agyTransport = {...agyTransport, mode};
    feedback = null;
    render();
    try {
      const res = await updateAntigravityTransport(net, mode);
      if (!res.ok) throw new Error(errorMessage(res, '切换 Antigravity 通道失败'));
      agyTransport = {...agyTransport, ...res.data};
      transportSettledUntil = Date.now() + 5000;
      const label = mode === 'app' ? 'App 原会话直连（推荐）' : 'Turbo CLI（agy -p）';
      feedback = {text: `Antigravity 默认通道已切换为：${label}`, tone: 'ok'};
      onNotify?.(feedback.text, 'ok');
    } catch (error) {
      agyTransport = previous;
      feedback = {text: error.message || '切换 Antigravity 通道失败，请稍后重试', tone: 'error'};
      onNotify?.(feedback.text, 'error');
    } finally {
      busyTransport = false;
      render();
    }
  }

  function renderAntigravityCard() {
    const mode = agyTransport?.mode || health?.hosts?.antigravity?.hooks?.transport_mode || 'app';
    const sidecarOnline = Boolean(
      agyTransport?.sidecar_connected
      ?? health?.hosts?.antigravity?.hooks?.sidecar_connected,
    );
    const cliAvailable = agyTransport?.cli_available !== false;
    return el(
      doc,
      'div',
      {className: 'cn-card cn-agy-transport-card', dataset: {section: 'antigravity-transport'}},
      el(
        doc,
        'div',
        {className: 'cn-card-head'},
        el(
          doc,
          'div',
          {className: 'cn-card-title-group'},
          el(doc, 'h4', {className: 'cn-card-title', text: 'Antigravity 执行通道'}),
          badge(doc, mode === 'app' ? 'App 直连' : 'Turbo CLI', mode === 'app' ? 'ok' : 'info'),
          mode === 'app' ? badge(doc, sidecarOnline ? 'Sidecar 已连接' : 'Sidecar 未连接', sidecarOnline ? 'ok' : 'warn') : null,
        ),
      ),
      el(doc, 'p', {
        className: 'cn-muted',
        text: '默认使用桌面端 App 原会话直连（沿用桌面端账号与额度）；如需命令行独立续写，可一键切换至 Turbo CLI（agy -p）。',
      }),
      el(
        doc,
        'div',
        {className: 'cn-segmented'},
        el(doc, 'button', {
          type: 'button',
          className: `cn-seg-btn${mode === 'app' ? ' active' : ''}${busyTransport && mode === 'app' ? ' is-action-busy' : ''}`,
          disabled: busyTransport,
          text: busyTransport && mode === 'app' ? '切换中…' : 'App 原会话直连（默认）',
          attrs: {'aria-pressed': mode === 'app'},
          dataset: {agyMode: 'app'},
          on: {click: () => switchAntigravityMode('app')},
        }),
        el(doc, 'button', {
          type: 'button',
          className: `cn-seg-btn${mode === 'cli' ? ' active' : ''}${busyTransport && mode === 'cli' ? ' is-action-busy' : ''}`,
          disabled: busyTransport || !cliAvailable,
          text: busyTransport && mode === 'cli' ? '切换中…' : cliAvailable ? 'Turbo CLI（agy -p）' : 'Turbo CLI（未检测到 agy）',
          attrs: {'aria-pressed': mode === 'cli'},
          dataset: {agyMode: 'cli'},
          on: {click: () => switchAntigravityMode('cli')},
        }),
      ),
    );
  }

  function renderHostCard(hostId) {
    const item = health?.hosts?.[hostId] || {
      host: hostId,
      display_name: HOST_DISPLAY_NAMES[hostId] || hostId,
      installed: false,
      version_status: 'missing',
      hooks: {configured: false},
      issues: [],
    };
    const vMeta = versionStatusMeta(item.version_status);
    const configured = Boolean(item.hooks?.configured);
    const translocated = health?.allow_hook_registration === false;
    const isBusy = Boolean(busyHost && busyHost.startsWith(`${hostId}:`));
    const range = formatVerifiedRange(item);

    const actions = [];
    if (!configured) {
      actions.push(el(doc, 'button', {
        type: 'button',
        className: 'cn-btn cn-btn-primary',
        disabled: Boolean(busyHost) || translocated,
        text: isBusy ? '安装中…' : '安装插件/钩子',
        dataset: {hostAction: 'install', host: hostId},
        on: {click: () => runHostAction(hostId, 'install')},
      }));
    } else {
      actions.push(el(doc, 'button', {
        type: 'button',
        className: 'cn-btn cn-btn-secondary',
        disabled: Boolean(busyHost) || translocated,
        text: isBusy && busyHost.endsWith(':repair') ? '重装中…' : '修复 / 重装',
        dataset: {hostAction: 'repair', host: hostId},
        on: {click: () => runHostAction(hostId, 'repair')},
      }));
      actions.push(el(doc, 'button', {
        type: 'button',
        className: 'cn-btn cn-btn-danger-ghost',
        disabled: Boolean(busyHost),
        text: isBusy && busyHost.endsWith(':uninstall') ? '卸载中…' : '卸载',
        dataset: {hostAction: 'uninstall', host: hostId},
        on: {click: () => runHostAction(hostId, 'uninstall')},
      }));
    }

    const extraRows = [];
    if (configured && item.version_status === 'unverified') {
      extraRows.push(noticeBox(
        doc,
        item.status_message || '当前版本未经验证（已验证范围之外仍可继续使用）',
        'info',
      ));
    }
    for (const issue of item.issues || []) {
      if (issue.code === 'unverified_version' || issue.code === 'hooks_not_installed') continue;
      extraRows.push(noticeBox(
        doc,
        issue.message || issue.code,
        issue.severity === 'error' ? 'error' : issue.severity === 'warn' ? 'warn' : 'info',
      ));
    }
    if (hostId === 'trae' && item.installed) {
      extraRows.push(el(doc, 'div', {
        className: 'cn-field-hint',
        text: '一键安装全局用户级观测钩子，自动覆盖本机所有 TRAE 项目。',
      }));
    }

    return el(
      doc,
      'div',
      {className: 'cn-card cn-host-card', dataset: {hostCard: hostId}},
      el(
        doc,
        'div',
        {className: 'cn-card-head'},
        el(
          doc,
          'div',
          {className: 'cn-card-title-group'},
          el(doc, 'h4', {className: 'cn-card-title', text: item.display_name || HOST_DISPLAY_NAMES[hostId] || hostId}),
          badge(doc, vMeta.label, vMeta.tone),
          badge(doc, configured ? '插件已安装' : '未接入', configured ? 'ok' : 'muted'),
        ),
        el(doc, 'div', {className: 'cn-btn-row'}, ...actions),
      ),
      el(
        doc,
        'div',
        {className: 'cn-kv-line'},
        el(doc, 'span', {className: 'cn-kv-label', text: '探测版本：'}),
        el(doc, 'span', {className: 'cn-kv-value', text: formatHostVersions(item)}),
        range ? el(doc, 'span', {className: 'cn-kv-hint', text: `（已验证区间：${range}）`}) : null,
      ),
      ...extraRows,
    );
  }

  function loadingSkeleton(text) {
    return el(doc, 'div', {className: 'cn-skeleton', attrs: {role: 'status', 'aria-busy': 'true'}},
      el(doc, 'span', {className: 'cn-muted', text}),
      ...[1, 2, 3].map(() => el(doc, 'span', {className: 'cn-skeleton-line', attrs: {'aria-hidden': 'true'}})),
    );
  }

  function render() {
    if (!root) return;
    clear(root);
    const worktreeCards = WORKTREE_SETTINGS.map(renderWorktreeCard);

    if (feedback) {
      root.append(noticeBox(doc, feedback.text, feedback.tone));
    }

    if (isRelay) {
      root.append(
        noticeBox(doc, '宿主插件与钩子的安装、卸载和本地探测仅支持在电脑端本机浏览器中操作。', 'info'),
        loading && !agyTransport ? loadingSkeleton('正在读取 Antigravity 默认通道…') : renderAntigravityCard(),
        aidenGemini.element,
        ...worktreeCards,
      );
      return;
    }

    const header = el(
      doc,
      'div',
      {className: 'cn-section-head'},
      el(
        doc,
        'div',
        {},
        el(doc, 'h3', {className: 'cn-section-title', text: '宿主接入与插件管理'}),
        el(doc, 'p', {className: 'cn-muted', text: '按需安装或卸载四家宿主的观测钩子与扩展，卸载默认保留用户数据。'}),
      ),
      el(doc, 'button', {
        type: 'button',
        className: 'cn-btn cn-btn-secondary',
        attrs: {'aria-busy': String(loading)},
        text: loading ? '正在探测，点击重新开始' : '重新探测',
        dataset: {action: 'reprobe-hosts'},
        on: {click: () => load({probe: true, refresh: true})},
      }),
    );
    root.append(header);

    if (health && health.allow_hook_registration === false) {
      root.append(noticeBox(
        doc,
        health.app_location?.warning || '请先将应用移入“应用程序”文件夹后再安装宿主插件',
        'error',
      ));
    }

    if (loading && !health) {
      root.append(loadingSkeleton('正在探测本机已安装的宿主与版本…'), ...worktreeCards);
      return;
    }

    for (const hostId of HOST_ORDER) {
      root.append(renderHostCard(hostId));
    }
    root.append(renderAntigravityCard(), aidenGemini.element, concurrencySection.element, ...worktreeCards);
  }

  return {
    mount(container) {
      root = container;
      return Promise.all([loadWorktreeSettings(), load({probe: true, refresh: false}), aidenGemini.mount(), concurrencySection.mount()]);
    },
    refresh({background = false} = {}) {
      return Promise.all([loadWorktreeSettings(), load({probe: !background, refresh: !background, background}), aidenGemini.refresh(), concurrencySection.refresh()]);
    },
    destroy() {
      aidenGemini.destroy();
      concurrencySection.destroy();
      latestLoad.cancel();
      latestWorktrees.cancel();
      root = null;
    },
  };
}
