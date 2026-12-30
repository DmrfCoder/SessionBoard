// Health Panel & Sidebar Status Indicator Controller (`Tatai.health`, M4-2).
// Surfaces 4-host version & verification status, hook/Sidecar state, service-control.log failures,
// hook-spool pending events, Remote Relay & Feishu channel health, and one-click repair/reconnect.

import {
  createLatestSettingsLoad,
  fetchAdminHealth,
  installHostHooks,
  reconnectFeishu,
  reconnectRemote,
  repairHostHooks,
} from '../settings/api.js';
import {
  HOST_DISPLAY_NAMES,
  HOST_ORDER,
  badge,
  clear,
  el,
  errorMessage,
  formatHostVersions,
  formatTimestamp,
  formatVerifiedRange,
  noticeBox,
  versionStatusMeta,
} from '../settings/dom.js';

const FAILURE_CATEGORY_LABELS = {
  lsof_timeout: 'lsof 端口检查超时',
  ps_timeout: '进程检查超时',
  launchd: 'LaunchAgent 服务异常',
  runtime_mismatch: '运行时版本不匹配',
  starting: '服务启动竞态',
  wait_timeout: '等待服务就绪超时',
  other: '其他钩子错误',
};

const OVERALL_META = {
  ok: {label: '已就绪', tone: 'ok'},
  warn: {label: '存在警告', tone: 'warn'},
  error: {label: '需要处理', tone: 'error'},
};

const CONCURRENCY_POOL_ORDER = ['codex_bridge', 'codex_exec', 'antigravity', 'global_worker'];
const CONCURRENCY_POOL_LABELS = {
  codex_bridge: 'Codex Bridge',
  codex_exec: 'Codex Exec',
  antigravity: 'Antigravity',
  global_worker: '全局 Worker',
};

export function createHealth({
  net,
  i18n = null,
  isRelay = false,
  isRemote = null,
  capabilities = null,
  document: doc = globalThis.document,
  onNotify = null,
  onOpenSettings = null,
  onSummaryChange = null,
} = {}) {
  const remoteNow = () => (typeof isRemote === 'function' ? Boolean(isRemote()) : Boolean(isRelay));
  let modalEl = null;
  let bodyEl = null;
  let health = null;
  let isOpen = false;
  let loading = false;
  let busyAction = null;
  let feedback = null;
  let keydownHandler = null;
  const latestLoad = createLatestSettingsLoad();

  const hooks = {onNotify, onOpenSettings, onSummaryChange};

  function getHostRoot() {
    if (!doc) return null;
    return (typeof doc.getElementById === 'function' && doc.getElementById('console-modal-root'))
      || doc.body
      || doc.documentElement;
  }

  function applySummary(data) {
    if (!data || typeof data !== 'object') return;
    health = data;
    if (typeof hooks.onSummaryChange === 'function') {
      hooks.onSummaryChange({
        overall_status: data.overall_status || 'ok',
        issue_count: Number(data.issue_count) || 0,
        spool_pending: Number(data.spool_pending) || 0,
      });
    }
  }

  async function refreshSummary() {
    if (loading) return health;
    const {signal, isCurrent} = latestLoad.start();
    const transport = net.transport;
    if (remoteNow()) {
      const remoteSummary = {
        overall_status: 'ok',
        issue_count: 0,
        spool_pending: 0,
        remote: true,
      };
      if (typeof hooks.onSummaryChange === 'function') {
        hooks.onSummaryChange(remoteSummary);
      }
      return remoteSummary;
    }
    if (capabilities && capabilities.get().console === false) return null;
    try {
      const res = await fetchAdminHealth(net, {probe: false, refresh: false, signal});
      if (!isCurrent() || transport !== net.transport || remoteNow()) return null;
      if (res.ok) {
        capabilities?.set({console: true, pin: true});
        applySummary(res.data);
        return res.data;
      }
      if (res.status === 404 || res.status === 405 || res.status === 501) {
        capabilities?.set({console: false});
      }
    } catch {
      // silent background check
    }
    return null;
  }

  async function load({probe = true, refresh = false} = {}) {
    const {signal, isCurrent} = latestLoad.start();
    const transport = net.transport;
    const applies = () => isCurrent() && transport === net.transport && !remoteNow();
    if (remoteNow()) {
      loading = false;
      renderBody();
      return null;
    }
    loading = true;
    if (feedback?.tone === 'error') feedback = null;
    renderBody();
    try {
      const res = await fetchAdminHealth(net, {probe, refresh, signal});
      if (!applies()) return null;
      if (res.ok) {
        applySummary(res.data);
      } else {
        feedback = {text: errorMessage(res, '获取健康状态失败'), tone: 'error'};
      }
    } catch (error) {
      if (applies()) feedback = {text: error.message || '获取健康状态失败，请检查本地服务连接', tone: 'error'};
    } finally {
      if (isCurrent()) {
        loading = false;
        renderBody();
      }
    }
    return health;
  }

  async function runRepairHost(hostId, action = 'repair') {
    if (remoteNow() || busyAction) return;
    const transport = net.transport;
    busyAction = `${hostId}:${action}`;
    feedback = null;
    renderBody();
    try {
      const res = action === 'install'
        ? await installHostHooks(net, hostId, {})
        : await repairHostHooks(net, hostId, {});
      if (res.ok) {
        const label = HOST_DISPLAY_NAMES[hostId] || hostId;
        feedback = {text: `${label} ${action === 'install' ? '插件已安装' : '钩子与插件已重装修复'}`, tone: 'ok'};
        hooks.onNotify?.(feedback.text, 'ok');
        if (isOpen && transport === net.transport) void load({probe: true, refresh: true});
        return;
      }
      feedback = {text: errorMessage(res, '修复宿主插件失败'), tone: res.status === 409 ? 'warn' : 'error'};
    } catch (error) {
      feedback = {text: error.message || '修复请求发送失败', tone: 'error'};
    } finally {
      if (feedback?.tone === 'error' || feedback?.tone === 'warn') hooks.onNotify?.(feedback.text, 'error');
      busyAction = null;
      renderBody();
    }
  }

  async function runReconnect(target) {
    if (remoteNow() || busyAction) return;
    const transport = net.transport;
    busyAction = `reconnect:${target}`;
    feedback = null;
    renderBody();
    try {
      const res = target === 'remote' ? await reconnectRemote(net) : await reconnectFeishu(net);
      if (res.ok) {
        feedback = {text: target === 'remote' ? '已触发远程中继重新连接' : '已触发飞书长连接重新连接', tone: 'ok'};
        hooks.onNotify?.(feedback.text, 'ok');
        if (isOpen && transport === net.transport) void load({probe: false, refresh: false});
        return;
      }
      feedback = {text: errorMessage(res, '重新连接失败'), tone: 'error'};
    } catch (error) {
      feedback = {text: error.message || '重新连接请求失败', tone: 'error'};
    } finally {
      if (feedback?.tone === 'error' || feedback?.tone === 'warn') hooks.onNotify?.(feedback.text, 'error');
      busyAction = null;
      renderBody();
    }
  }

  function renderHostRow(hostId) {
    const item = health?.hosts?.[hostId];
    if (!item) return null;
    const vMeta = versionStatusMeta(item.version_status);
    const configured = Boolean(item.hooks?.configured);
    const translocated = health?.allow_hook_registration === false;
    const range = formatVerifiedRange(item);
    const isBusy = Boolean(busyAction && busyAction.startsWith(`${hostId}:`));

    const extraBadges = [];
    if (hostId === 'antigravity' && configured) {
      const mode = item.hooks?.transport_mode || 'app';
      extraBadges.push(badge(doc, mode === 'app' ? 'App 直连' : 'Turbo CLI', 'info'));
      if (mode === 'app') {
        extraBadges.push(badge(
          doc,
          item.hooks?.sidecar_connected ? 'Sidecar 在线' : 'Sidecar 未连接',
          item.hooks?.sidecar_connected ? 'ok' : 'warn',
        ));
      }
    }

    const actions = [];
    if (item.installed && !configured) {
      actions.push(el(doc, 'button', {
        type: 'button',
        className: 'cn-btn cn-btn-primary',
        disabled: Boolean(busyAction) || translocated,
        text: isBusy ? '安装中…' : '一键安装插件',
        dataset: {healthRepairHost: hostId, repairMode: 'install'},
        on: {click: () => runRepairHost(hostId, 'install')},
      }));
    } else if (configured || item.can_repair) {
      actions.push(el(doc, 'button', {
        type: 'button',
        className: 'cn-btn cn-btn-secondary',
        disabled: Boolean(busyAction) || translocated,
        text: isBusy ? '修复中…' : '一键修复 / 重装钩子',
        dataset: {healthRepairHost: hostId, repairMode: 'repair'},
        on: {click: () => runRepairHost(hostId, 'repair')},
      }));
    }

    const alerts = [];
    if (configured && item.version_status === 'unverified') {
      alerts.push(noticeBox(
        doc,
        item.status_message || '当前版本未经验证，如遇异常可关注更新',
        'info',
      ));
    }
    for (const issue of item.issues || []) {
      if (issue.code === 'unverified_version') continue;
      if (!configured && issue.code === 'hooks_not_installed') continue;
      alerts.push(noticeBox(
        doc,
        issue.message || issue.code,
        issue.severity === 'error' ? 'error' : issue.severity === 'warn' ? 'warn' : 'info',
      ));
    }

    const vBadge = configured ? badge(doc, vMeta.label, vMeta.tone) : null;

    return el(
      doc,
      'div',
      {className: `cn-card cn-health-row cn-health-${item.health_level || 'ok'}`, dataset: {healthHost: hostId}},
      el(
        doc,
        'div',
        {className: 'cn-card-head'},
        el(
          doc,
          'div',
          {className: 'cn-card-title-group'},
          el(doc, 'h4', {className: 'cn-card-title', text: item.display_name || HOST_DISPLAY_NAMES[hostId] || hostId}),
          vBadge,
          badge(doc, configured ? '已启用' : item.installed ? '未启用（按需安装）' : '未检测到', configured ? 'ok' : 'muted'),
          ...extraBadges,
        ),
        el(doc, 'div', {className: 'cn-btn-row'}, ...actions),
      ),
      el(
        doc,
        'div',
        {className: 'cn-kv-line'},
        el(doc, 'span', {className: 'cn-kv-label', text: '版本信息：'}),
        el(doc, 'span', {className: 'cn-kv-value', text: formatHostVersions(item)}),
        range ? el(doc, 'span', {className: 'cn-kv-hint', text: `（已验证范围：${range}）`}) : null,
      ),
      ...alerts,
    );
  }

  function renderAidenGatewayCard() {
    const aiden = health?.aiden_gateway && typeof health.aiden_gateway === 'object'
      ? health.aiden_gateway
      : {};
    const configured = Boolean(aiden.configured);
    const online = Boolean(aiden.online);
    const availableModels = Array.isArray(aiden.available_models) ? aiden.available_models : [];
    const cooldownEntries = aiden.cooldowns && typeof aiden.cooldowns === 'object'
      ? Object.entries(aiden.cooldowns)
      : [];
    const aiden61Ready = Boolean(aiden.aiden_61_ready);
    const lastError = typeof aiden.last_ensure_error === 'string' ? aiden.last_ensure_error.trim() : '';
    const offline = configured && (!online || (!aiden61Ready && availableModels.length === 0));

    let statusLabel = '未配置';
    let statusTone = 'muted';
    if (configured) {
      if (offline) {
        statusLabel = '已离线';
        statusTone = 'warn';
      } else if (aiden61Ready) {
        statusLabel = '在线';
        statusTone = 'ok';
      } else {
        statusLabel = '部分受限';
        statusTone = 'warn';
      }
    }

    const card = el(
      doc,
      'div',
      {
        className: offline ? 'cn-card cn-card-highlight' : 'cn-card',
        dataset: {healthChannel: 'aiden_gateway'},
      },
      el(
        doc,
        'div',
        {className: 'cn-card-head'},
        el(
          doc,
          'div',
          {className: 'cn-card-title-group'},
          el(doc, 'h4', {className: 'cn-card-title', text: 'Aiden 轻快网关'}),
          badge(doc, statusLabel, statusTone),
        ),
      ),
    );

    if (!configured) {
      card.append(el(doc, 'p', {className: 'cn-muted', text: '未配置 Aiden 本地网关（默认使用官方模型通道）。'}));
      return card;
    }

    card.append(
      el(
        doc,
        'div',
        {className: 'cn-kv-line'},
        el(doc, 'span', {className: 'cn-kv-label', text: '模型状态：'}),
        el(doc, 'span', {
          className: 'cn-kv-value',
          text: `可用模型 ${availableModels.length} 个 · 冷却中 ${cooldownEntries.length} 个`,
        }),
        aiden.base_url ? el(doc, 'span', {className: 'cn-kv-hint', text: `（${aiden.base_url}）`}) : null,
      ),
    );

    if (cooldownEntries.length) {
      const pills = el(doc, 'div', {className: 'cn-pill-row'});
      for (const [modelName, info] of cooldownEntries.slice(0, 4)) {
        const secs = Number(info?.remaining_secs);
        const label = Number.isFinite(secs) && secs > 0 ? `${modelName} (${Math.ceil(secs)}s)` : modelName;
        pills.append(badge(doc, label, 'warn'));
      }
      card.append(pills);
    }

    if (offline) {
      const msg = lastError
        ? `轻快通道已离线，编排轻任务已退回官方模型（${lastError}）`
        : '轻快通道已离线，编排轻任务已退回官方模型';
      card.append(noticeBox(doc, msg, 'warn'));
    } else if (lastError && !aiden61Ready) {
      card.append(noticeBox(doc, lastError, 'warn'));
    }

    return card;
  }

  function renderConcurrencySection() {
    const pools = health?.concurrency;
    if (!pools || typeof pools !== 'object') return null;
    const poolKeys = [
      ...CONCURRENCY_POOL_ORDER.filter((k) => pools[k] && typeof pools[k] === 'object'),
      ...Object.keys(pools).filter((k) => !CONCURRENCY_POOL_ORDER.includes(k) && pools[k] && typeof pools[k] === 'object'),
    ];
    if (!poolKeys.length) return null;

    let totalActive = 0;
    let totalQueued = 0;
    let totalTimeouts = 0;
    for (const key of poolKeys) {
      const st = pools[key];
      totalActive += Number(st.active_total) || 0;
      totalQueued += Number(st.queued) || 0;
      totalTimeouts += Number(st.total_timeouts) || 0;
    }

    const headBadges = [
      badge(doc, `活跃 ${totalActive}`, totalActive > 0 ? 'info' : 'muted'),
      badge(doc, `排队 ${totalQueued}`, totalQueued > 0 ? 'warn' : 'muted'),
    ];
    if (totalTimeouts > 0) {
      headBadges.push(badge(doc, `超时 ${totalTimeouts}`, 'warn'));
    }

    const grid = el(doc, 'div', {className: 'cn-kv-grid'});
    for (const key of poolKeys) {
      const st = pools[key];
      const activeTotal = Number(st.active_total) || 0;
      const limitTotal = Number(st.limit_total) || 0;
      const queued = Number(st.queued) || 0;
      const acquired = Number(st.total_acquired) || 0;
      const maxWaitMs = Number(st.max_wait_ms) || 0;
      const timeouts = Number(st.total_timeouts) || 0;
      const hintParts = [];
      if (typeof st.limit_worker === 'number' && st.limit_worker < limitTotal) {
        hintParts.push(`后台 ${Number(st.active_worker) || 0}/${st.limit_worker}`);
      }
      if (acquired > 0) hintParts.push(`累计 ${acquired} 次`);
      if (maxWaitMs > 0) hintParts.push(`峰值等待 ${Math.round(maxWaitMs)}ms`);
      if (timeouts > 0) hintParts.push(`超时 ${timeouts} 次`);
      grid.append(
        el(
          doc,
          'div',
          {className: 'cn-kv-line', dataset: {concurrencyPool: key}},
          el(doc, 'span', {className: 'cn-kv-label', text: `${CONCURRENCY_POOL_LABELS[key] || key}：`}),
          badge(doc, `活跃 ${activeTotal}/${limitTotal}`, activeTotal > 0 ? 'info' : 'muted'),
          badge(doc, `排队 ${queued}`, queued > 0 ? 'warn' : 'muted'),
          hintParts.length ? el(doc, 'span', {className: 'cn-kv-hint', text: hintParts.join(' · ')}) : null,
        ),
      );
    }

    return el(
      doc,
      'div',
      {className: 'cn-card', dataset: {section: 'concurrency-lanes'}},
      el(
        doc,
        'div',
        {className: 'cn-card-head'},
        el(
          doc,
          'div',
          {className: 'cn-card-title-group'},
          el(doc, 'h4', {className: 'cn-card-title', text: '并发槽位概览'}),
          ...headBadges,
        ),
      ),
      grid,
    );
  }

  function renderChannelsSection() {
    const remote = health?.remote || {};
    const feishu = health?.feishu || {};
    const remoteOnline = remote.state === 'online';
    const remoteTone = !remote.enabled ? 'muted' : remoteOnline ? 'ok' : remote.state === 'error' ? 'error' : 'warn';
    const remoteLabel = !remote.enabled ? '未启用' : remoteOnline ? '在线' : (remote.state || '未连接');

    const feishuState = feishu.connection_state || 'idle';
    const feishuTone = !feishu.enabled ? 'muted' : feishuState === 'connected' ? 'ok' : feishuState === 'failed' ? 'error' : 'warn';
    const feishuLabel = !feishu.enabled ? '未启用' : feishuState === 'connected' ? '长连接在线' : feishuState;

    return el(
      doc,
      'div',
      {className: 'cn-channel-grid'},
      el(
        doc,
        'div',
        {className: 'cn-card', dataset: {healthChannel: 'remote'}},
        el(
          doc,
          'div',
          {className: 'cn-card-head'},
          el(
            doc,
            'div',
            {className: 'cn-card-title-group'},
            el(doc, 'h4', {className: 'cn-card-title', text: '远程中继通道'}),
            badge(doc, remoteLabel, remoteTone),
          ),
          el(
            doc,
            'div',
            {className: 'cn-btn-row'},
            remote.enabled
              ? el(doc, 'button', {
                  type: 'button',
                  className: 'cn-btn cn-btn-secondary',
                  disabled: Boolean(busyAction),
                  text: busyAction === 'reconnect:remote' ? '重连中…' : '重新连接',
                  dataset: {healthReconnect: 'remote'},
                  on: {click: () => runReconnect('remote')},
                })
              : null,
            typeof hooks.onOpenSettings === 'function'
              ? el(doc, 'button', {
                  type: 'button',
                  className: 'cn-btn cn-btn-secondary',
                  text: '去配置',
                  on: {click: () => { close(); hooks.onOpenSettings('remote'); }},
                })
              : null,
          ),
        ),
        remote.message ? el(doc, 'p', {className: 'cn-muted', text: remote.message}) : null,
      ),
      el(
        doc,
        'div',
        {className: 'cn-card', dataset: {healthChannel: 'feishu'}},
        el(
          doc,
          'div',
          {className: 'cn-card-head'},
          el(
            doc,
            'div',
            {className: 'cn-card-title-group'},
            el(doc, 'h4', {className: 'cn-card-title', text: '飞书直接通知'}),
            badge(doc, feishuLabel, feishuTone),
          ),
          el(
            doc,
            'div',
            {className: 'cn-btn-row'},
            feishu.enabled
              ? el(doc, 'button', {
                  type: 'button',
                  className: 'cn-btn cn-btn-secondary',
                  disabled: Boolean(busyAction),
                  text: busyAction === 'reconnect:feishu' ? '重连中…' : '重新连接',
                  dataset: {healthReconnect: 'feishu'},
                  on: {click: () => runReconnect('feishu')},
                })
              : null,
            typeof hooks.onOpenSettings === 'function'
              ? el(doc, 'button', {
                  type: 'button',
                  className: 'cn-btn cn-btn-secondary',
                  text: '去配置',
                  on: {click: () => { close(); hooks.onOpenSettings('feishu'); }},
                })
              : null,
          ),
        ),
        feishu.last_error
          ? noticeBox(doc, feishu.last_error, 'error')
          : feishu.reason
            ? el(doc, 'p', {className: 'cn-muted', text: feishu.reason})
            : null,
      ),
      renderAidenGatewayCard(),
    );
  }

  function renderHookDiagnostics() {
    const hf = health?.hook_failures || {total: 0, recent_24h: 0, categories: {}, recent: []};
    const spool = Number(health?.spool_pending) || 0;
    const catEntries = Object.entries(hf.categories || {});

    const card = el(
      doc,
      'div',
      {className: 'cn-card', dataset: {section: 'hook-diagnostics'}},
      el(
        doc,
        'div',
        {className: 'cn-card-head'},
        el(
          doc,
          'div',
          {className: 'cn-card-title-group'},
          el(doc, 'h4', {className: 'cn-card-title', text: '钩子日志与本地事件暂存'}),
          badge(doc, `24h 失败 ${hf.recent_24h || 0} 次`, (hf.recent_24h || 0) > 0 ? 'warn' : 'ok'),
          badge(doc, `待重放事件 ${spool} 条`, spool > 0 ? 'warn' : 'muted'),
        ),
      ),
    );

    if (catEntries.length) {
      const pills = el(doc, 'div', {className: 'cn-pill-row'});
      for (const [cat, count] of catEntries) {
        pills.append(badge(doc, `${FAILURE_CATEGORY_LABELS[cat] || cat} ×${count}`, 'warn'));
      }
      card.append(pills);
    }

    if (Array.isArray(hf.recent) && hf.recent.length) {
      const list = el(doc, 'div', {className: 'cn-log-list'});
      for (const entry of hf.recent.slice(0, 6)) {
        list.append(
          el(
            doc,
            'div',
            {className: 'cn-log-row'},
            el(doc, 'span', {className: 'cn-mono cn-muted', text: formatTimestamp(entry.time)}),
            badge(doc, FAILURE_CATEGORY_LABELS[entry.category] || entry.category || 'error', 'warn'),
            el(doc, 'span', {className: 'cn-log-msg', text: entry.error || entry.action || '未知错误'}),
          ),
        );
      }
      card.append(list);
    } else {
      card.append(el(doc, 'p', {className: 'cn-muted', text: '近期未记录到钩子连接失败。'}));
    }

    return card;
  }

  function renderBody() {
    if (!bodyEl) return;
    clear(bodyEl);

    if (feedback) bodyEl.append(noticeBox(doc, feedback.text, feedback.tone));

    if (remoteNow()) {
      bodyEl.append(noticeBox(
        doc,
        '当前为远程连接模式：宿主探测、本地钩子修复与服务日志诊断仅在电脑端本机浏览器中可用。',
        'info',
      ));
      return;
    }

    if (loading && !health) {
      bodyEl.append(el(doc, 'div', {className: 'cn-skeleton', attrs: {role: 'status', 'aria-busy': 'true'}},
        el(doc, 'span', {className: 'cn-muted', text: '正在执行宿主、通道与钩子健康检查…'}),
        ...[1, 2, 3].map(() => el(doc, 'span', {className: 'cn-skeleton-line', attrs: {'aria-hidden': 'true'}})),
      ));
      return;
    }

    if (!health) {
      bodyEl.append(el(doc, 'button', {
        type: 'button',
        className: 'cn-btn cn-btn-secondary',
        text: '重新检测',
        dataset: {action: 'health-refresh'},
        on: {click: () => load({probe: true, refresh: true})},
      }));
      return;
    }

    const overall = OVERALL_META[health.overall_status] || OVERALL_META.ok;
    bodyEl.append(
      el(
        doc,
        'div',
        {className: 'cn-section-head'},
        el(
          doc,
          'div',
          {className: 'cn-card-title-group'},
          badge(doc, overall.label, overall.tone),
          el(doc, 'span', {
            className: 'cn-muted',
            text: `共发现 ${health.issue_count || 0} 项待关注问题 · 检查时间 ${formatTimestamp(health.checked_at)}`,
          }),
        ),
        el(doc, 'button', {
          type: 'button',
          className: 'cn-btn cn-btn-secondary',
          disabled: Boolean(busyAction),
          attrs: {'aria-busy': String(loading)},
          text: loading ? '正在检测，点击重新开始' : '重新检测（实时探测）',
          dataset: {action: 'health-refresh'},
          on: {click: () => load({probe: true, refresh: true})},
        }),
      ),
    );

    if (health.allow_hook_registration === false) {
      bodyEl.append(noticeBox(
        doc,
        health.app_location?.warning || '请先将应用移入“应用程序”文件夹后再安装宿主插件',
        'error',
      ));
    }

    for (const hostId of HOST_ORDER) {
      const row = renderHostRow(hostId);
      if (row) bodyEl.append(row);
    }

    bodyEl.append(renderChannelsSection());
    const concurrencyCard = renderConcurrencySection();
    if (concurrencyCard) bodyEl.append(concurrencyCard);
    bodyEl.append(renderHookDiagnostics());
  }

  function buildModal() {
    bodyEl = el(doc, 'div', {className: 'cn-modal-body cn-health-body'});
    const dialog = el(
      doc,
      'div',
      {className: 'cn-modal cn-health-modal', attrs: {role: 'dialog', 'aria-modal': 'true', 'aria-label': '健康状态'}},
      el(
        doc,
        'div',
        {className: 'cn-modal-header'},
        el(doc, 'h2', {className: 'cn-modal-title', text: '健康状态与一键修复'}),
        el(doc, 'button', {
          type: 'button',
          className: 'cn-icon-close',
          text: '×',
          attrs: {'aria-label': '关闭健康状态'},
          dataset: {action: 'close-health'},
          on: {click: () => close()},
        }),
      ),
      bodyEl,
    );

    const backdrop = el(
      doc,
      'div',
      {
        className: 'cn-modal-backdrop',
        id: 'health-modal-backdrop',
        dataset: {modal: 'health'},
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

  function open({probe = true, refresh = true} = {}) {
    const host = getHostRoot();
    if (!host) return Promise.resolve(null);
    if (!isOpen) {
      modalEl = buildModal();
      host.append(modalEl);
      isOpen = true;
      keydownHandler = (e) => {
        if (e.key === 'Escape') close();
      };
      doc.addEventListener?.('keydown', keydownHandler);
    }
    return load({probe, refresh});
  }

  function close() {
    latestLoad.cancel();
    loading = false;
    if (!isOpen) return;
    isOpen = false;
    if (keydownHandler) {
      doc.removeEventListener?.('keydown', keydownHandler);
      keydownHandler = null;
    }
    if (modalEl && typeof modalEl.remove === 'function') modalEl.remove();
    modalEl = null;
    bodyEl = null;
  }

  function bindHooks(nextHooks = {}) {
    Object.assign(hooks, nextHooks);
  }

  return {
    open,
    close,
    destroy: close,
    load,
    refreshSummary,
    bindHooks,
    isOpen: () => isOpen,
    lastSnapshot: () => health,
  };
}
