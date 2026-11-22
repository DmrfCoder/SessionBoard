// Settings Tab 1: 宿主接入 (M4-1)
// Displays all 4 hosts, detected CLI/App versions, verified ranges, install/uninstall/repair buttons,
// App Translocation warning, and Antigravity App vs Turbo CLI transport switcher.

import {
  fetchAdminHealth,
  fetchAntigravityTransport,
  installHostHooks,
  repairHostHooks,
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

export function createHostsTab({net, doc, isRelay, onNotify, onHealthChanged}) {
  let root = null;
  let health = null;
  let agyTransport = null;
  let loading = false;
  let busyHost = null;
  let busyTransport = false;
  let feedback = null;
  let traeWorkspace = '';

  function setFeedback(text, tone = 'info') {
    feedback = text ? {text, tone} : null;
    render();
  }

  async function load({probe = true, refresh = false} = {}) {
    if (isRelay) {
      loading = false;
      try {
        const trRes = await fetchAntigravityTransport(net);
        if (trRes.ok) agyTransport = trRes.data;
      } catch {
        // ignore
      }
      render();
      return;
    }
    loading = true;
    render();
    try {
      const [hRes, trRes] = await Promise.all([
        fetchAdminHealth(net, {probe, refresh}),
        fetchAntigravityTransport(net),
      ]);
      if (hRes.ok) {
        health = hRes.data;
        if (typeof onHealthChanged === 'function') onHealthChanged(health);
      } else {
        setFeedback(errorMessage(hRes, '无法获取宿主探测状态'), 'error');
      }
      if (trRes.ok) agyTransport = trRes.data;
    } catch {
      setFeedback('读取宿主接入状态失败，请稍后重试', 'error');
    } finally {
      loading = false;
      render();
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
    } catch {
      feedback = {text: '网络请求失败，无法完成宿主操作', tone: 'error'};
    } finally {
      busyHost = null;
      render();
    }
  }

  async function switchAntigravityMode(mode) {
    if (busyTransport) return;
    busyTransport = true;
    feedback = null;
    render();
    try {
      const res = await updateAntigravityTransport(net, mode);
      if (res.ok) {
        agyTransport = res.data;
        const label = mode === 'app' ? 'App 原会话直连（推荐）' : 'Turbo CLI（agy -p）';
        feedback = {text: `Antigravity 默认通道已切换为：${label}`, tone: 'ok'};
        if (typeof onNotify === 'function') onNotify(feedback.text, 'ok');
      } else {
        feedback = {text: errorMessage(res, '切换 Antigravity 通道失败'), tone: 'error'};
      }
    } catch {
      feedback = {text: '切换 Antigravity 通道失败，请稍后重试', tone: 'error'};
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
          className: `cn-seg-btn${mode === 'app' ? ' active' : ''}`,
          disabled: busyTransport,
          text: 'App 原会话直连（默认）',
          dataset: {agyMode: 'app'},
          on: {click: () => switchAntigravityMode('app')},
        }),
        el(doc, 'button', {
          type: 'button',
          className: `cn-seg-btn${mode === 'cli' ? ' active' : ''}`,
          disabled: busyTransport || !cliAvailable,
          text: cliAvailable ? 'Turbo CLI（agy -p）' : 'Turbo CLI（未检测到 agy）',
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
    if (item.version_status === 'unverified') {
      extraRows.push(noticeBox(
        doc,
        item.status_message || '未验证的版本，可能不稳定（已验证范围之外仍可继续使用，建议关注健康状态）',
        'warn',
      ));
    }
    for (const issue of item.issues || []) {
      if (issue.code === 'unverified_version' || issue.code === 'hooks_not_installed') continue;
      extraRows.push(noticeBox(doc, issue.message || issue.code, issue.severity === 'error' ? 'error' : 'warn'));
    }
    if (hostId === 'trae') {
      extraRows.push(
        el(
          doc,
          'div',
          {className: 'cn-inline-field'},
          el(doc, 'label', {className: 'cn-field-label', text: 'TRAE 桥接项目目录（可选）'}),
          el(doc, 'input', {
            type: 'text',
            className: 'cn-input',
            value: traeWorkspace,
            placeholder: '留空使用已登记目录或安装全局扩展',
            dataset: {field: 'trae-workspace'},
            on: {input: (e) => { traeWorkspace = e.target.value; }},
          }),
        ),
      );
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

  function render() {
    if (!root) return;
    clear(root);

    if (feedback) {
      root.append(noticeBox(doc, feedback.text, feedback.tone));
    }

    if (isRelay) {
      root.append(
        noticeBox(doc, '宿主插件与钩子的安装、卸载和本地探测仅支持在电脑端本机浏览器中操作。', 'info'),
        renderAntigravityCard(),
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
        disabled: loading,
        text: loading ? '探测中…' : '重新探测',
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
      root.append(el(doc, 'div', {className: 'cn-loading', text: '正在探测本机已安装的宿主与版本…'}));
      return;
    }

    for (const hostId of HOST_ORDER) {
      root.append(renderHostCard(hostId));
    }
    root.append(renderAntigravityCard());
  }

  return {
    mount(container) {
      root = container;
      render();
      return load({probe: true, refresh: false});
    },
    refresh() {
      return load({probe: true, refresh: true});
    },
    destroy() {
      root = null;
    },
  };
}
