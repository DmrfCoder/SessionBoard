// First-Run 6-Step Onboarding Wizard (`Tatai.onboarding`, M4-3).
// Auto-opens ONLY on local browser when `permissions.configured === false` AND
// `!app_prefs.onboarding_completed && !app_prefs.onboarding_dismissed`.
// Top-right 「稍后配置」 sets `onboarding_dismissed: true` so it never blocks existing users or tests.

import {
  confirmPairingRequest,
  createRemotePairing,
  fetchAdminHealth,
  fetchAppPrefs,
  fetchPairingRequests,
  fetchPermissionsSettings,
  fetchRemoteSettings,
  fetchRemoteStatus,
  installHostHooks,
  rejectPairingRequest,
  requestFeishuBindCode,
  saveAppPrefs,
  saveFeishuSettings,
  savePermissionsSettings,
  saveRemoteSettings,
  testFeishuToken,
  uninstallHostHooks,
} from '../settings/api.js';
import {
  ENDPOINT_DISPLAY_NAMES,
  ENDPOINT_HOST,
  ENDPOINT_ORDER,
  HOST_DISPLAY_NAMES,
  HOST_ENDPOINTS,
  HOST_ORDER,
  TIER_LABELS,
  badge,
  clear,
  copyToClipboard,
  el,
  errorMessage,
  formatHostVersions,
  noticeBox,
  versionStatusMeta,
} from '../settings/dom.js';
import {buildEditablePermissionsState} from '../settings/permissions-tab.js';
import {createQrSvgElement} from '../settings/qr.js';

export const DEFAULT_OFFICIAL_RELAY_URL = 'https://jofun.net/tower';

export const ONBOARDING_STEPS = [
  {id: 1, title: '欢迎与隐私说明'},
  {id: 2, title: '自动探测本机宿主'},
  {id: 3, title: '安装插件与钩子'},
  {id: 4, title: '配置权限默认值'},
  {id: 5, title: '远程与飞书接入'},
  {id: 6, title: '完成与自启设置'},
];

export function createOnboarding({
  net,
  i18n = null,
  isRelay = false,
  document: doc = globalThis.document,
  copyText = null,
  onComplete = null,
  onOpenNewTask = null,
  onPermissionsSaved = null,
  onNotify = null,
} = {}) {
  let modalEl = null;
  let bodyEl = null;
  let stepBarEl = null;
  let stepCounterEl = null;
  let isOpen = false;
  let step = 1;
  let busy = false;
  let feedback = null;

  // Step state
  let health = null;
  let selectedHosts = new Set();
  let selectedEndpoints = new Set();
  let savedEnabledEndpoints = null;
  let hostResults = {};
  let permsSnapshot = null;
  let permsDraft = null;
  let remoteUrl = DEFAULT_OFFICIAL_RELAY_URL;
  let showCustomRelayInput = false;
  let remoteSlug = '';
  let remotePin = '';
  let remoteAccessUrl = '';
  let remoteStatus = null;
  let pairingRequests = [];
  let feishuDomain = 'feishu';
  let feishuMode = 'shared';
  let feishuBindCode = '';
  let feishuAppId = '';
  let feishuAppSecret = '';
  let feishuVerified = false;
  let autoOpenAtLogin = true;

  const hooks = {onComplete, onOpenNewTask, onPermissionsSaved, onNotify};

  function getHostRoot() {
    if (!doc) return null;
    return (typeof doc.getElementById === 'function' && doc.getElementById('console-modal-root'))
      || doc.body
      || doc.documentElement;
  }

  async function maybeAutoOpen() {
    if (isRelay || isOpen) return false;
    try {
      const [prefRes, permRes] = await Promise.all([
        fetchAppPrefs(net),
        fetchPermissionsSettings(net),
      ]);
      if (!prefRes.ok || !permRes.ok) return false;
      const prefs = prefRes.data.app_prefs || prefRes.data || {};
      const perms = permRes.data || {};
      if (prefs.onboarding_completed || prefs.onboarding_dismissed) return false;
      if (perms.configured) return false;
      autoOpenAtLogin = prefs.auto_open_at_login !== false;
      permsSnapshot = perms;
      permsDraft = buildEditablePermissionsState(perms);
      await open({startStep: 1});
      return true;
    } catch {
      return false;
    }
  }

  function endpointDetectionInfo(hostInfo, ep) {
    const endpointsMap = hostInfo?.detection?.endpoints;
    if (endpointsMap && Object.prototype.hasOwnProperty.call(endpointsMap, ep) && endpointsMap[ep]) {
      const det = endpointsMap[ep];
      return {
        installed: Boolean(det.installed),
        version: det.version || null,
      };
    }
    const det = hostInfo?.detection || {};
    if (ep.endsWith('_app')) {
      const ver = det.app_version || det.app?.version || null;
      return {installed: Boolean(ver || det.app?.installed), version: ver};
    }
    if (ep.endsWith('_cli')) {
      const ver = det.cli_version || det.cli?.version || null;
      return {installed: Boolean(ver || det.cli?.installed), version: ver};
    }
    return {
      installed: Boolean(hostInfo?.installed),
      version: det.app_version || det.cli_version || det.version || null,
    };
  }

  function defaultEndpointsForHost(hostId, hostInfo) {
    const eps = HOST_ENDPOINTS[hostId] || [];
    const detected = eps.filter((ep) => endpointDetectionInfo(hostInfo, ep).installed);
    return detected.length ? detected : eps;
  }

  function initSelectionsFromHealth(healthData) {
    selectedHosts = new Set();
    selectedEndpoints = new Set();
    const savedSet = Array.isArray(savedEnabledEndpoints) ? new Set(savedEnabledEndpoints) : null;
    for (const h of HOST_ORDER) {
      const info = healthData?.hosts?.[h];
      const configured = Boolean(info?.hooks?.configured);
      const shouldSelect = !configured && Boolean(info?.installed);
      if (shouldSelect) selectedHosts.add(h);
      if (configured || shouldSelect) {
        const hostEps = HOST_ENDPOINTS[h] || [];
        const chosen = savedSet
          ? hostEps.filter((ep) => savedSet.has(ep))
          : defaultEndpointsForHost(h, info);
        for (const ep of (chosen.length ? chosen : defaultEndpointsForHost(h, info))) {
          selectedEndpoints.add(ep);
        }
      }
    }
  }

  async function persistSelectedEndpoints() {
    try {
      const list = ENDPOINT_ORDER.filter((ep) => selectedEndpoints.has(ep));
      savedEnabledEndpoints = list;
      await saveAppPrefs(net, {enabled_endpoints: list});
    } catch {
      // non-fatal
    }
  }

  function visibleEndpointsForStep4() {
    if (!health) return ENDPOINT_ORDER;
    return ENDPOINT_ORDER.filter((ep) => selectedEndpoints.has(ep));
  }

  async function loadStepData(targetStep, {nextFeedback = null} = {}) {
    feedback = nextFeedback;
    if (targetStep === 2 || targetStep === 3) {
      if (!health) {
        busy = true;
        render();
        try {
          const [res, prefRes] = await Promise.all([
            fetchAdminHealth(net, {probe: true, refresh: true}),
            fetchAppPrefs(net).catch(() => ({ok: false})),
          ]);
          if (prefRes?.ok) {
            const prefs = prefRes.data?.app_prefs || prefRes.data || {};
            if (Array.isArray(prefs.enabled_endpoints)) {
              savedEnabledEndpoints = prefs.enabled_endpoints;
            }
          }
          if (res.ok) {
            health = res.data;
            initSelectionsFromHealth(health);
          } else {
            feedback = {text: errorMessage(res, '探测宿主失败'), tone: 'error'};
          }
        } finally {
          busy = false;
        }
      }
    } else if (targetStep === 4) {
      if (!permsSnapshot) {
        busy = true;
        render();
        try {
          const res = await fetchPermissionsSettings(net);
          if (res.ok) {
            permsSnapshot = res.data;
            permsDraft = buildEditablePermissionsState(permsSnapshot);
          } else {
            feedback = {text: errorMessage(res, '读取权限配置失败'), tone: 'error'};
          }
        } finally {
          busy = false;
        }
      }
    } else if (targetStep === 5) {
      try {
        const [cfgRes, stRes, reqRes] = await Promise.all([
          fetchRemoteSettings(net),
          fetchRemoteStatus(net),
          fetchPairingRequests(net),
        ]);
        if (cfgRes.ok) {
          remoteUrl = cfgRes.data?.relay_url || DEFAULT_OFFICIAL_RELAY_URL;
          remoteSlug = cfgRes.data?.custom_slug || remoteSlug;
          remotePin = cfgRes.data?.access_pin || remotePin;
          if (remoteUrl && remoteUrl !== DEFAULT_OFFICIAL_RELAY_URL) showCustomRelayInput = true;
          if (cfgRes.data?.enabled && remoteSlug) {
            const base = remoteUrl.replace(/^wss:\/\//i, 'https://').replace(/^ws:\/\//i, 'http://').replace(/\/+$/, '');
            remoteAccessUrl = `${base}/${remoteSlug}`;
          }
        }
        if (stRes.ok) remoteStatus = stRes.data;
        if (reqRes.ok) pairingRequests = Array.isArray(reqRes.data?.requests) ? reqRes.data.requests : [];
      } catch {
        // optional step
      }
    } else if (targetStep === 6) {
      try {
        const prefRes = await fetchAppPrefs(net);
        if (prefRes.ok) {
          const prefs = prefRes.data.app_prefs || prefRes.data || {};
          autoOpenAtLogin = prefs.auto_open_at_login !== false;
        }
      } catch {
        // keep default true
      }
    }
    render();
  }

  function goToStep(nextStep, opts = {}) {
    step = Math.max(1, Math.min(6, nextStep));
    render();
    return loadStepData(step, opts);
  }

  async function dismissLater() {
    if (busy) return;
    busy = true;
    try {
      await saveAppPrefs(net, {onboarding_dismissed: true});
    } catch {
      // still allow closing so user is never stuck
    } finally {
      busy = false;
      close();
    }
  }

  async function installSelectedHosts() {
    if (busy) return;
    const targets = HOST_ORDER.filter((h) => selectedHosts.has(h) && !health?.hosts?.[h]?.hooks?.configured);
    if (!targets.length) {
      await persistSelectedEndpoints();
      await goToStep(4);
      return;
    }
    busy = true;
    feedback = null;
    render();
    let advanceFeedback = null;
    try {
      let okCount = 0;
      for (const h of targets) {
        const res = await installHostHooks(net, h, {});
        if (res.ok) {
          okCount += 1;
          hostResults[h] = {ok: true, message: '安装成功'};
        } else {
          hostResults[h] = {ok: false, message: errorMessage(res, '安装失败')};
        }
      }
      await persistSelectedEndpoints();
      const hRes = await fetchAdminHealth(net, {probe: true, refresh: true});
      if (hRes.ok) health = hRes.data;
      if (okCount === targets.length) {
        advanceFeedback = {
          text: `已完成 ${okCount} 个宿主的插件与钩子安装，请确认以下权限默认档位。`,
          tone: 'ok',
        };
      } else {
        feedback = {
          text: `完成 ${okCount}/${targets.length} 个宿主安装，请查看下方失败说明后重试，或点击「跳过安装，先配权限 →」。`,
          tone: 'warn',
        };
      }
    } finally {
      busy = false;
      if (advanceFeedback) {
        await goToStep(4, {nextFeedback: advanceFeedback});
      } else {
        render();
      }
    }
  }

  async function uninstallSingleHost(hostId) {
    if (busy) return;
    busy = true;
    feedback = null;
    render();
    try {
      const res = await uninstallHostHooks(net, hostId, {});
      if (res.ok) {
        hostResults[hostId] = {ok: true, message: '已卸载'};
        selectedHosts.delete(hostId);
        for (const ep of HOST_ENDPOINTS[hostId] || []) selectedEndpoints.delete(ep);
        const hRes = await fetchAdminHealth(net, {probe: true, refresh: true});
        if (hRes.ok) health = hRes.data;
      } else {
        hostResults[hostId] = {ok: false, message: errorMessage(res, '卸载失败')};
      }
    } finally {
      busy = false;
      render();
    }
  }

  async function savePermissionsAndNext() {
    if (busy || !permsDraft) return;
    busy = true;
    feedback = null;
    render();
    try {
      const res = await savePermissionsSettings(net, {
        tiers: {...permsDraft.tiers},
        configured: true,
      });
      if (res.ok) {
        permsSnapshot = res.data;
        permsDraft = buildEditablePermissionsState(permsSnapshot);
        hooks.onPermissionsSaved?.(permsSnapshot);
        busy = false;
        await goToStep(5);
        return;
      }
      feedback = {text: errorMessage(res, '保存权限档位失败'), tone: 'error'};
    } finally {
      busy = false;
      render();
    }
  }

  async function setupRemoteQuickQr() {
    if (busy) return;
    const cleanSlug = String(remoteSlug || '').trim().toLowerCase();
    const cleanPin = String(remotePin || '').trim();
    if (!/^[a-z0-9][a-z0-9_-]{1,31}$/.test(cleanSlug)) {
      feedback = {text: '请填写有效的专属链接后缀（2–32 位字母、数字、连字符或下划线）', tone: 'warn'};
      render();
      return;
    }
    if (!/^[0-9]{6}$/.test(cleanPin)) {
      feedback = {text: '请填写 6 位纯数字访问密码', tone: 'warn'};
      render();
      return;
    }
    busy = true;
    feedback = null;
    render();
    try {
      const targetUrl = (remoteUrl || '').trim() || DEFAULT_OFFICIAL_RELAY_URL;
      remoteUrl = targetUrl;
      const cfgRes = await saveRemoteSettings(net, {
        enabled: true,
        relay_url: targetUrl,
        custom_slug: cleanSlug,
        access_pin: cleanPin,
      });
      if (!cfgRes.ok) {
        feedback = {text: errorMessage(cfgRes, '保存远程访问配置失败'), tone: 'error'};
        return;
      }
      remoteStatus = cfgRes.data.status || remoteStatus;
      const base = targetUrl.replace(/^wss:\/\//i, 'https://').replace(/^ws:\/\//i, 'http://').replace(/\/+$/, '');
      remoteAccessUrl = cfgRes.data?.status?.access_url || `${base}/${cleanSlug}`;
      feedback = {text: `远程访问已启用！在任意设备打开 ${remoteAccessUrl} 首次输入 6 位密码即可访问`, tone: 'ok'};
    } finally {
      busy = false;
      render();
    }
  }

  async function requestOnboardFeishuCode() {
    if (busy) return;
    busy = true;
    feedback = null;
    render();
    try {
      const res = await requestFeishuBindCode(net);
      if (res.ok && res.data?.code) {
        feishuBindCode = String(res.data.code);
        const botName = res.data.bot_name || 'Tower';
        feedback = {text: `已生成 6 位绑定码！请在飞书搜索打开「${botName}」机器人，发送这 6 位数字即可完成绑定。`, tone: 'ok'};
      } else {
        feedback = {text: errorMessage(res, '生成飞书绑定码失败'), tone: 'error'};
      }
    } finally {
      busy = false;
      render();
    }
  }

  async function verifyFeishuQuick() {
    if (busy) return;
    busy = true;
    feedback = null;
    render();
    try {
      const payload = {domain: feishuDomain, app_id: feishuAppId.trim()};
      if (feishuAppSecret.trim()) payload.app_secret = feishuAppSecret.trim();
      const testRes = await testFeishuToken(net, payload);
      if (!testRes.ok || testRes.data?.ok === false) {
        feedback = {text: errorMessage(testRes, '飞书凭据校验失败'), tone: 'error'};
        return;
      }
      const saveRes = await saveFeishuSettings(net, {
        enabled: true,
        mode: 'custom',
        domain: feishuDomain,
        app_id: feishuAppId.trim(),
        ...(feishuAppSecret.trim() ? {app_secret: feishuAppSecret.trim()} : {}),
      });
      if (saveRes.ok) {
        feishuVerified = true;
        feishuAppSecret = '';
        feedback = {text: '飞书凭据已验证并建立长连接！请稍后在飞书后台保存「使用长连接接收回调」并在设置页填写接收者。', tone: 'ok'};
      } else {
        feedback = {text: errorMessage(saveRes, '保存飞书配置失败'), tone: 'warn'};
      }
    } finally {
      busy = false;
      render();
    }
  }

  async function finishOnboarding({openNewTaskAfter = false} = {}) {
    if (busy) return;
    busy = true;
    feedback = null;
    render();
    try {
      const enabledList = ENDPOINT_ORDER.filter((ep) => selectedEndpoints.has(ep));
      const res = await saveAppPrefs(net, {
        auto_open_at_login: Boolean(autoOpenAtLogin),
        onboarding_completed: true,
        onboarding_dismissed: false,
        enabled_endpoints: enabledList,
      });
      if (!res.ok) {
        feedback = {text: errorMessage(res, '保存引导完成状态失败'), tone: 'error'};
        return;
      }
      hooks.onNotify?.('首次配置已完成，欢迎使用 Tower！', 'ok');
      close();
      hooks.onComplete?.(res.data);
      if (openNewTaskAfter) hooks.onOpenNewTask?.();
    } finally {
      busy = false;
      if (isOpen) render();
    }
  }

  function renderStep1() {
    return el(
      doc,
      'div',
      {className: 'cn-onboard-step', dataset: {step: '1'}},
      el(doc, 'h3', {className: 'cn-section-title', text: '欢迎使用 Tower'}),
      el(doc, 'p', {
        className: 'cn-muted',
        text: '在一个本机看板内统一观测与续写 Codex、Claude、Antigravity 与 TRAE 四家 AI 编码助手的会话，并支持按端分级审批、端到端加密手机远程访问与飞书卡片通知。',
      }),
      el(
        doc,
        'div',
        {className: 'cn-card'},
        el(doc, 'h4', {className: 'cn-card-title', text: '隐私与本机边界说明'}),
        el(
          doc,
          'ul',
          {className: 'cn-bullet-list'},
          el(doc, 'li', {text: '读取范围透明：仅读取本机已安装宿主的会话目录（~/.codex、~/.claude、~/.gemini、TRAE 会话记录），以及 Tower 自有应用数据目录。'}),
          el(doc, 'li', {text: '零明文上传：默认纯本机运行，不上传任何代码、对话或提示词；即使启用远程中继，所有流量也经端到端加密，中继无法读取明文。'}),
          el(doc, 'li', {text: '关于 macOS 文件夹权限弹窗：当您选择在「文稿 / 桌面 / 下载」目录中浏览文件或新建会话时，macOS 会按系统隐私策略请求授权，这是正常现象，您也可以随时在系统设置中收回。'}),
        ),
      ),
      el(
        doc,
        'div',
        {className: 'cn-onboard-footer'},
        el(doc, 'button', {
          type: 'button',
          className: 'cn-btn cn-btn-primary',
          text: '开始探测本机宿主 →',
          dataset: {onboardAction: 'next'},
          on: {click: () => goToStep(2)},
        }),
      ),
    );
  }

  function renderStep2() {
    const list = el(doc, 'div', {className: 'cn-list'});
    for (const h of HOST_ORDER) {
      const info = health?.hosts?.[h];
      const vMeta = versionStatusMeta(info?.version_status || 'missing');
      list.append(
        el(
          doc,
          'div',
          {className: 'cn-card', dataset: {onboardHostDetect: h}},
          el(
            doc,
            'div',
            {className: 'cn-card-head'},
            el(
              doc,
              'div',
              {className: 'cn-card-title-group'},
              el(doc, 'strong', {text: info?.display_name || HOST_DISPLAY_NAMES[h] || h}),
              badge(doc, info?.installed ? '已发现' : '未安装', info?.installed ? 'ok' : 'muted'),
              info?.version_status === 'unverified' ? badge(doc, '未验证版本', 'warn') : null,
              info?.hooks?.configured ? badge(doc, '已接入', 'info') : null,
            ),
            el(doc, 'span', {className: 'cn-muted', text: formatHostVersions(info)}),
          ),
          info?.version_status === 'unverified'
            ? el(doc, 'p', {className: 'cn-warn-text', text: info.status_message || '该版本尚未经过验证，可能存在兼容差异，仍可继续接入。'})
            : null,
        ),
      );
    }

    return el(
      doc,
      'div',
      {className: 'cn-onboard-step', dataset: {step: '2'}},
      el(doc, 'h3', {className: 'cn-section-title', text: '第 2 步：自动探测四家宿主与版本'}),
      el(doc, 'p', {className: 'cn-muted', text: '以下为本机实时探测到的 AI 编码助手与版本状态：'}),
      busy && !health ? el(doc, 'div', {className: 'cn-loading', text: '正在探测本机宿主…'}) : list,
      el(
        doc,
        'div',
        {className: 'cn-onboard-footer'},
        el(doc, 'button', {
          type: 'button',
          className: 'cn-btn cn-btn-secondary',
          text: '← 上一步',
          on: {click: () => goToStep(1)},
        }),
        el(doc, 'button', {
          type: 'button',
          className: 'cn-btn cn-btn-primary',
          disabled: busy,
          text: '下一步：选择要接入的宿主 →',
          dataset: {onboardAction: 'next'},
          on: {click: () => goToStep(3)},
        }),
      ),
    );
  }

  function renderStep3() {
    const translocated = health?.allow_hook_registration === false;
    const pendingTargets = HOST_ORDER.filter((h) => selectedHosts.has(h) && !health?.hosts?.[h]?.hooks?.configured);
    const rows = el(doc, 'div', {className: 'cn-list'});
    for (const h of HOST_ORDER) {
      const info = health?.hosts?.[h] || {host: h, display_name: HOST_DISPLAY_NAMES[h], installed: false, hooks: {}};
      const configured = Boolean(info.hooks?.configured);
      const checked = configured || selectedHosts.has(h);
      const resNote = hostResults[h];
      const hostEndpoints = HOST_ENDPOINTS[h] || [];

      const subRow = hostEndpoints.length > 1
        ? el(
            doc,
            'div',
            {className: 'cn-endpoint-subrow'},
            ...hostEndpoints.map((ep) => {
              const epInfo = endpointDetectionInfo(info, ep);
              const epLabel = ENDPOINT_DISPLAY_NAMES[ep] || ep;
              const verText = epInfo.installed ? (epInfo.version ? `已装 ${epInfo.version}` : '已装') : '未装';
              return el(
                doc,
                'label',
                {className: 'cn-pill-check'},
                el(doc, 'input', {
                  type: 'checkbox',
                  checked: selectedEndpoints.has(ep),
                  disabled: busy || translocated,
                  dataset: {onboardEndpointCheck: ep},
                  on: {
                    change: (e) => {
                      if (e.target.checked) {
                        selectedEndpoints.add(ep);
                        if (!configured) selectedHosts.add(h);
                      } else {
                        selectedEndpoints.delete(ep);
                        const anyLeft = hostEndpoints.some((item) => selectedEndpoints.has(item));
                        if (!anyLeft && !configured) selectedHosts.delete(h);
                      }
                      render();
                    },
                  },
                }),
                el(doc, 'span', {text: epLabel}),
                el(doc, 'span', {className: 'cn-endpoint-ver', text: verText}),
              );
            }),
          )
        : null;

      const traeHint = h === 'trae' && info.installed
        ? el(doc, 'div', {className: 'cn-field-hint', text: '一键配置全局用户级观测钩子，对所有 TRAE 项目生效（无需填写路径）。'})
        : null;

      rows.append(
        el(
          doc,
          'div',
          {className: 'cn-card', dataset: {onboardHostInstall: h}},
          el(
            doc,
            'div',
            {className: 'cn-card-head'},
            el(
              doc,
              'label',
              {className: 'cn-check-row'},
              el(doc, 'input', {
                type: 'checkbox',
                checked,
                disabled: busy || configured || translocated,
                dataset: {onboardHostCheck: h},
                on: {
                  change: (e) => {
                    if (e.target.checked) {
                      selectedHosts.add(h);
                      for (const ep of defaultEndpointsForHost(h, info)) selectedEndpoints.add(ep);
                    } else {
                      selectedHosts.delete(h);
                      for (const ep of hostEndpoints) selectedEndpoints.delete(ep);
                    }
                    render();
                  },
                },
              }),
              el(doc, 'strong', {text: info.display_name || HOST_DISPLAY_NAMES[h] || h}),
              badge(doc, configured ? '已安装' : info.installed ? '推荐接入' : '本机未检测到', configured ? 'ok' : info.installed ? 'info' : 'muted'),
            ),
            configured
              ? el(doc, 'button', {
                  type: 'button',
                  className: 'cn-btn cn-btn-danger-ghost',
                  disabled: busy,
                  text: '单独卸载',
                  dataset: {onboardHostUninstall: h},
                  on: {click: () => uninstallSingleHost(h)},
                })
              : null,
          ),
          subRow,
          traeHint,
          resNote ? el(doc, 'div', {className: resNote.ok ? 'cn-ok-text' : 'cn-error-text', text: resNote.message}) : null,
        ),
      );
    }

    return el(
      doc,
      'div',
      {className: 'cn-onboard-step', dataset: {step: '3'}},
      el(doc, 'h3', {className: 'cn-section-title', text: '第 3 步：选择端并安装插件与观测钩子'}),
      el(doc, 'p', {className: 'cn-muted', text: '勾选要接入的宿主与 App / CLI 子端；Codex 与 Claude 的插件在底层与对应 CLI 共用目录，下方可控制看板启用哪些端。点击主按钮会自动完成安装并进入下一步。'}),
      translocated
        ? noticeBox(doc, health.app_location?.warning || '请先将应用移入“应用程序”文件夹后再安装宿主插件', 'error')
        : null,
      rows,
      el(
        doc,
        'div',
        {className: 'cn-onboard-footer'},
        el(doc, 'button', {
          type: 'button',
          className: 'cn-btn cn-btn-secondary',
          disabled: busy,
          text: '← 上一步',
          on: {click: () => goToStep(2)},
        }),
        el(
          doc,
          'div',
          {className: 'cn-btn-row'},
          pendingTargets.length > 0
            ? el(doc, 'button', {
                type: 'button',
                className: 'cn-btn cn-btn-secondary',
                disabled: busy,
                text: '跳过安装，先配权限 →',
                dataset: {onboardAction: 'skip-install'},
                on: {click: async () => { await persistSelectedEndpoints(); await goToStep(4); }},
              })
            : null,
          el(doc, 'button', {
            type: 'button',
            className: 'cn-btn cn-btn-primary',
            disabled: busy || (pendingTargets.length > 0 && translocated),
            text: busy ? '安装中…' : pendingTargets.length > 0 ? '安装所选宿主并继续 →' : '下一步：权限档位 →',
            dataset: {onboardAction: 'install-selected'},
            on: {click: () => installSelectedHosts()},
          }),
        ),
      ),
    );
  }

  function renderStep4() {
    if (!permsSnapshot || !permsDraft) {
      return el(doc, 'div', {className: 'cn-loading', text: '正在加载端权限配置…'});
    }
    const visibleEndpoints = visibleEndpointsForStep4();
    const hasTurbo = visibleEndpoints.some((ep) => permsDraft.tiers[ep] === 'turbo');

    const tbody = el(doc, 'tbody');
    for (const ep of visibleEndpoints) {
      const info = permsSnapshot.endpoints?.[ep];
      if (!info) continue;
      const allowed = Array.isArray(info.allowed_tiers) ? info.allowed_tiers : ['host'];
      const readonly = Boolean(info.readonly);
      let control;
      if (readonly) {
        control = badge(doc, TIER_LABELS.host, 'muted');
      } else {
        const sel = el(doc, 'select', {
          className: 'cn-select',
          disabled: busy,
          dataset: {onboardEndpointTier: ep},
          on: {
            change: (e) => {
              permsDraft.tiers[ep] = e.target.value;
              render();
            },
          },
        });
        for (const tid of allowed) {
          const opt = el(doc, 'option', {value: tid, text: TIER_LABELS[tid] || tid});
          if (tid === permsDraft.tiers[ep]) opt.selected = true;
          sel.append(opt);
        }
        sel.value = permsDraft.tiers[ep];
        control = sel;
      }
      tbody.append(
        el(
          doc,
          'tr',
          {},
          el(doc, 'td', {className: 'cn-cell-strong', text: info.display_name || ENDPOINT_DISPLAY_NAMES[ep] || ep}),
          el(doc, 'td', {}, control),
          el(doc, 'td', {className: 'cn-muted', text: info.notes || '支持按次审批'}),
        ),
      );
    }

    return el(
      doc,
      'div',
      {className: 'cn-onboard-step', dataset: {step: '4'}},
      el(doc, 'h3', {className: 'cn-section-title', text: '第 4 步：按已选端配置权限档位'}),
      el(doc, 'p', {
        className: 'cn-muted',
        text: '仅显示您在上一步勾选或已接入的端（未选或未安装的宿主暂不打扰，后续随时可在「设置 → 权限默认值」调整）。默认采用安全推荐值（每次询问 / 沿用宿主设置），绝不会预选「完全免授权」。',
      }),
      visibleEndpoints.length
        ? el(
            doc,
            'div',
            {className: 'cn-btn-row'},
            el(doc, 'button', {
              type: 'button',
              className: 'cn-btn cn-btn-secondary',
              disabled: busy,
              text: '全部设为每次询问',
              dataset: {onboardBatchTier: 'ask'},
              on: {
                click: () => {
                  for (const ep of visibleEndpoints) {
                    const info = permsSnapshot.endpoints?.[ep];
                    if (!info?.readonly && info?.allowed_tiers?.includes('ask')) permsDraft.tiers[ep] = 'ask';
                  }
                  render();
                },
              },
            }),
            el(doc, 'button', {
              type: 'button',
              className: 'cn-btn cn-btn-secondary',
              disabled: busy,
              text: '全部设为自动放行编辑',
              dataset: {onboardBatchTier: 'auto_edit'},
              on: {
                click: () => {
                  for (const ep of visibleEndpoints) {
                    const info = permsSnapshot.endpoints?.[ep];
                    if (!info?.readonly && info?.allowed_tiers?.includes('auto_edit')) permsDraft.tiers[ep] = 'auto_edit';
                  }
                  render();
                },
              },
            }),
          )
        : null,
      hasTurbo
        ? noticeBox(doc, '风险提示：您已为部分端选择了「完全免授权（Turbo）」，执行文件改动与命令将不再弹窗确认，请确认工作区安全。', 'warn')
        : null,
      visibleEndpoints.length
        ? el(
            doc,
            'div',
            {className: 'cn-table-wrap'},
            el(
              doc,
              'table',
              {className: 'cn-table'},
              el(doc, 'thead', {}, el(doc, 'tr', {}, el(doc, 'th', {text: '宿主端'}), el(doc, 'th', {text: '默认档位'}), el(doc, 'th', {text: '说明'}))),
              tbody,
            ),
          )
        : noticeBox(doc, '您暂未选择任何要接入的宿主端；可直接保存安全默认值并继续，或返回第 3 步勾选宿主。', 'info'),
      el(
        doc,
        'div',
        {className: 'cn-onboard-footer'},
        el(doc, 'button', {
          type: 'button',
          className: 'cn-btn cn-btn-secondary',
          disabled: busy,
          text: '← 上一步',
          on: {click: () => goToStep(3)},
        }),
        el(doc, 'button', {
          type: 'button',
          className: 'cn-btn cn-btn-primary',
          disabled: busy,
          text: busy ? '保存中…' : '保存权限并继续 →',
          dataset: {onboardAction: 'save-permissions'},
          on: {click: () => savePermissionsAndNext()},
        }),
      ),
    );
  }

  function renderStep5() {
    let qrNode = null;
    if (remoteAccessUrl) {
      try {
        qrNode = el(
          doc,
          'div',
          {className: 'cn-qr-body'},
          el(doc, 'div', {className: 'cn-qr-frame'}, createQrSvgElement(doc, remoteAccessUrl, {className: 'cn-qr-svg'})),
          el(
            doc,
            'div',
            {className: 'cn-qr-info'},
            el(doc, 'input', {type: 'text', className: 'cn-input cn-mono', value: remoteAccessUrl, readOnly: true}),
            el(doc, 'button', {
              type: 'button',
              className: 'cn-btn cn-btn-secondary',
              text: '复制专属链接',
              on: {
                click: async () => {
                  const ok = await copyToClipboard(remoteAccessUrl, copyText);
                  feedback = {text: ok ? '已复制专属访问链接' : '复制失败', tone: ok ? 'ok' : 'warn'};
                  render();
                },
              },
            }),
          ),
        );
      } catch {
        qrNode = null;
      }
    }

    const basePreview = `${(remoteUrl || DEFAULT_OFFICIAL_RELAY_URL).replace(/^wss:\/\//i, 'https://').replace(/^ws:\/\//i, 'http://').replace(/\/+$/, '')}/`;

    return el(
      doc,
      'div',
      {className: 'cn-onboard-step', dataset: {step: '5'}},
      el(doc, 'h3', {className: 'cn-section-title', text: '第 5 步：远程专属链接与飞书通知（可选）'}),
      el(doc, 'p', {className: 'cn-muted', text: '这两项均可跳过，之后随时可在「设置」面板中配置。'}),
      el(
        doc,
        'div',
        {className: 'cn-card'},
        el(
          doc,
          'div',
          {className: 'cn-card-head'},
          el(
            doc,
            'div',
            {className: 'cn-card-title-group'},
            el(doc, 'h4', {className: 'cn-card-title', text: '专属远程链接 + 6 位密码（端到端加密）'}),
            badge(doc, (!showCustomRelayInput && remoteUrl === DEFAULT_OFFICIAL_RELAY_URL) ? '官方托管中继' : '自定义中继', 'info'),
          ),
          el(doc, 'button', {
            type: 'button',
            className: 'cn-btn cn-btn-secondary',
            disabled: busy,
            text: showCustomRelayInput ? '收起自建地址' : '自定义自建地址',
            dataset: {onboardAction: 'toggle-custom-relay'},
            on: {
              click: () => {
                showCustomRelayInput = !showCustomRelayInput;
                if (!showCustomRelayInput && !remoteUrl.trim()) remoteUrl = DEFAULT_OFFICIAL_RELAY_URL;
                render();
              },
            },
          }),
        ),
        el(doc, 'p', {
          className: 'cn-muted',
          text: '自定义一个好记的专属后缀与 6 位数字密码；任何手机或电脑打开该链接首次输一次密码即可进入，之后自动持久记住免密直连。',
        }),
        showCustomRelayInput
          ? el(
              doc,
              'div',
              {className: 'cn-inline-field'},
              el(doc, 'input', {
                type: 'text',
                className: 'cn-input cn-mono cn-field-grow',
                value: remoteUrl,
                placeholder: DEFAULT_OFFICIAL_RELAY_URL,
                disabled: busy,
                dataset: {field: 'onboard-relay-url'},
                on: {input: (e) => { remoteUrl = e.target.value; }},
              }),
              remoteUrl !== DEFAULT_OFFICIAL_RELAY_URL
                ? el(doc, 'button', {
                    type: 'button',
                    className: 'cn-btn cn-btn-secondary',
                    disabled: busy,
                    text: '恢复官方默认',
                    on: {
                      click: () => {
                        remoteUrl = DEFAULT_OFFICIAL_RELAY_URL;
                        render();
                      },
                    },
                  })
                : null,
            )
          : null,
        el(
          doc,
          'div',
          {className: 'cn-field-row'},
          el(doc, 'input', {
            type: 'text',
            className: 'cn-input cn-mono',
            value: remoteSlug,
            placeholder: `专属后缀（如 xue，即 ${basePreview}xue）`,
            disabled: busy,
            dataset: {field: 'onboard-custom-slug'},
            on: {
              input: (e) => {
                remoteSlug = String(e.target.value || '').toLowerCase().replace(/[^a-z0-9_-]/g, '').slice(0, 32);
                if (e.target.value !== remoteSlug) e.target.value = remoteSlug;
              },
            },
          }),
          el(doc, 'input', {
            type: 'text',
            inputMode: 'numeric',
            maxLength: 6,
            className: 'cn-input cn-mono',
            value: remotePin,
            placeholder: '6 位数字密码（如 168888）',
            disabled: busy,
            dataset: {field: 'onboard-access-pin'},
            on: {
              input: (e) => {
                remotePin = String(e.target.value || '').replace(/\D+/g, '').slice(0, 6);
                if (e.target.value !== remotePin) e.target.value = remotePin;
              },
            },
          }),
        ),
        el(
          doc,
          'div',
          {className: 'cn-btn-row'},
          el(doc, 'button', {
            type: 'button',
            className: 'cn-btn cn-btn-primary',
            disabled: busy,
            text: busy ? '启用中…' : '一键启用专属远程链接',
            dataset: {onboardAction: 'generate-qr'},
            on: {click: () => setupRemoteQuickQr()},
          }),
        ),
        qrNode,
      ),
      el(
        doc,
        'div',
        {className: 'cn-card'},
        el(
          doc,
          'div',
          {className: 'cn-card-head'},
          el(
            doc,
            'div',
            {className: 'cn-card-title-group'},
            el(doc, 'h4', {className: 'cn-card-title', text: '飞书卡片通知（可选 · 免配密钥）'}),
            feishuVerified ? badge(doc, '凭据已验证', 'ok') : badge(doc, feishuMode === 'shared' ? '官方 Tower 机器人' : '企业自建机器人', 'info'),
          ),
          el(doc, 'button', {
            type: 'button',
            className: 'cn-btn cn-btn-secondary',
            disabled: busy,
            text: feishuMode === 'shared' ? '使用自建机器人 App ID' : '切回官方 Tower 机器人',
            dataset: {onboardAction: 'toggle-feishu-mode'},
            on: {
              click: () => {
                feishuMode = feishuMode === 'shared' ? 'custom' : 'shared';
                render();
              },
            },
          }),
        ),
        feishuMode === 'shared'
          ? el(
              doc,
              'div',
              {className: 'cn-form-grid'},
              el(doc, 'p', {
                className: 'cn-muted',
                text: '点击生成 6 位绑定码，在飞书搜索打开「Tower」机器人并发送该 6 位数字即可自动绑定。',
              }),
              el(
                doc,
                'div',
                {className: 'cn-btn-row'},
                el(doc, 'button', {
                  type: 'button',
                  className: 'cn-btn cn-btn-primary',
                  disabled: busy,
                  text: busy ? '生成中…' : feishuBindCode ? '重新生成 6 位绑定码' : '生成 6 位绑定码',
                  dataset: {onboardAction: 'request-feishu-code'},
                  on: {click: () => requestOnboardFeishuCode()},
                }),
              ),
              feishuBindCode
                ? el(doc, 'div', {
                    className: 'cn-bind-code',
                    text: feishuBindCode.length === 6 ? `${feishuBindCode.slice(0, 3)} ${feishuBindCode.slice(3)}` : feishuBindCode,
                  })
                : null,
            )
          : el(
              doc,
              'div',
              {className: 'cn-field-row'},
              el(doc, 'input', {
                type: 'text',
                className: 'cn-input cn-mono',
                value: feishuAppId,
                placeholder: 'App ID (cli_xxx)',
                disabled: busy,
                dataset: {field: 'onboard-feishu-app-id'},
                on: {input: (e) => { feishuAppId = e.target.value; }},
              }),
              el(doc, 'input', {
                type: 'password',
                className: 'cn-input cn-mono',
                value: feishuAppSecret,
                placeholder: 'App Secret',
                disabled: busy,
                dataset: {field: 'onboard-feishu-secret'},
                on: {input: (e) => { feishuAppSecret = e.target.value; }},
              }),
              el(doc, 'button', {
                type: 'button',
                className: 'cn-btn cn-btn-secondary',
                disabled: busy || !feishuAppId.trim(),
                text: '验证并连接',
                dataset: {onboardAction: 'verify-feishu'},
                on: {click: () => verifyFeishuQuick()},
              }),
            ),
      ),
      el(
        doc,
        'div',
        {className: 'cn-onboard-footer'},
        el(doc, 'button', {
          type: 'button',
          className: 'cn-btn cn-btn-secondary',
          disabled: busy,
          text: '← 上一步',
          on: {click: () => goToStep(4)},
        }),
        el(doc, 'button', {
          type: 'button',
          className: 'cn-btn cn-btn-primary',
          disabled: busy,
          text: '跳过或下一步 →',
          dataset: {onboardAction: 'next'},
          on: {click: () => goToStep(6)},
        }),
      ),
    );
  }

  function renderStep6() {
    const installedMissing = health?.hosts
      ? HOST_ORDER.filter((h) => health.hosts[h]?.installed && !health.hosts[h]?.hooks?.configured)
      : [];
    const summaryCard = health?.hosts
      ? el(
          doc,
          'div',
          {className: 'cn-card'},
          el(doc, 'h4', {className: 'cn-card-title', text: '宿主插件与钩子接入状态'}),
          el(
            doc,
            'div',
            {className: 'cn-summary-pills'},
            ...HOST_ORDER.map((h) => {
              const info = health.hosts[h];
              const ok = Boolean(info?.hooks?.configured);
              const name = info?.display_name || HOST_DISPLAY_NAMES[h] || h;
              return badge(
                doc,
                `${name}: ${ok ? '已接入' : info?.installed ? '未安装' : '未检测到'}`,
                ok ? 'ok' : 'muted',
              );
            }),
          ),
          installedMissing.length
            ? noticeBox(
                doc,
                `本次未安装的本机宿主：${installedMissing.map((h) => HOST_DISPLAY_NAMES[h] || h).join('、')}。后续如需使用，可随时在设置中一键开启。`,
                'info',
                [
                  el(doc, 'button', {
                    type: 'button',
                    className: 'cn-btn cn-btn-secondary',
                    disabled: busy,
                    text: '返回第 3 步调整',
                    dataset: {onboardAction: 'back-to-install'},
                    on: {click: () => goToStep(3)},
                  }),
                ],
              )
            : null,
        )
      : null;

    return el(
      doc,
      'div',
      {className: 'cn-onboard-step', dataset: {step: '6'}},
      el(doc, 'h3', {className: 'cn-section-title', text: '第 6 步：登录自启与完成'}),
      summaryCard,
      el(
        doc,
        'div',
        {className: 'cn-card'},
        el(
          doc,
          'label',
          {className: 'cn-check-row'},
          el(doc, 'input', {
            type: 'checkbox',
            checked: Boolean(autoOpenAtLogin),
            disabled: busy,
            dataset: {field: 'onboard-auto-open'},
            on: {change: (e) => { autoOpenAtLogin = Boolean(e.target.checked); }},
          }),
          el(doc, 'strong', {text: '登录 macOS 时自动打开 Tower（推荐）'}),
        ),
        el(doc, 'p', {
          className: 'cn-muted',
          text: '开机登录后自动在菜单栏常驻并保持本地服务运行，确保手机远程访问与飞书审批卡片随时可达；您可随时在「设置 → 关于与更新」或菜单栏中关闭。',
        }),
      ),
      el(
        doc,
        'div',
        {className: 'cn-onboard-footer'},
        el(doc, 'button', {
          type: 'button',
          className: 'cn-btn cn-btn-secondary',
          disabled: busy,
          text: '← 上一步',
          on: {click: () => goToStep(5)},
        }),
        el(
          doc,
          'div',
          {className: 'cn-btn-row'},
          el(doc, 'button', {
            type: 'button',
            className: 'cn-btn cn-btn-secondary',
            disabled: busy,
            text: '完成并新建第一个会话',
            dataset: {onboardAction: 'finish-new-task'},
            on: {click: () => finishOnboarding({openNewTaskAfter: true})},
          }),
          el(doc, 'button', {
            type: 'button',
            className: 'cn-btn cn-btn-primary',
            disabled: busy,
            text: busy ? '保存中…' : '完成并进入看板',
            dataset: {onboardAction: 'finish'},
            on: {click: () => finishOnboarding({openNewTaskAfter: false})},
          }),
        ),
      ),
    );
  }

  function render() {
    if (!bodyEl || !stepBarEl) return;
    if (stepCounterEl) stepCounterEl.textContent = `第 ${step} / 6 步`;
    clear(stepBarEl);
    for (const s of ONBOARDING_STEPS) {
      const cls = `cn-wizard-step${s.id === step ? ' active' : s.id < step ? ' done' : ''}`;
      stepBarEl.append(
        el(
          doc,
          'button',
          {
            type: 'button',
            className: cls,
            disabled: busy,
            dataset: {wizardStep: s.id},
            on: {click: () => goToStep(s.id)},
          },
          el(doc, 'span', {className: 'cn-wizard-num', text: String(s.id)}),
          el(doc, 'span', {className: 'cn-wizard-label', text: s.title}),
        ),
      );
    }

    clear(bodyEl);
    if (feedback) bodyEl.append(noticeBox(doc, feedback.text, feedback.tone));
    if (step === 1) bodyEl.append(renderStep1());
    else if (step === 2) bodyEl.append(renderStep2());
    else if (step === 3) bodyEl.append(renderStep3());
    else if (step === 4) bodyEl.append(renderStep4());
    else if (step === 5) bodyEl.append(renderStep5());
    else bodyEl.append(renderStep6());
  }

  function buildModal() {
    stepBarEl = el(doc, 'div', {className: 'cn-wizard-bar'});
    bodyEl = el(doc, 'div', {className: 'cn-modal-body cn-onboard-body'});
    stepCounterEl = badge(doc, `第 ${step} / 6 步`, 'info');

    const dialog = el(
      doc,
      'div',
      {className: 'cn-modal cn-onboard-modal', attrs: {role: 'dialog', 'aria-modal': 'true', 'aria-label': '首次使用引导'}},
      el(
        doc,
        'div',
        {className: 'cn-modal-header'},
        el(
          doc,
          'div',
          {className: 'cn-modal-title-row'},
          el(doc, 'h2', {className: 'cn-modal-title', text: 'Tower 初次配置引导'}),
          stepCounterEl,
        ),
        el(doc, 'button', {
          type: 'button',
          className: 'cn-btn cn-btn-secondary',
          text: '稍后配置',
          dataset: {onboardAction: 'dismiss-later'},
          on: {click: () => dismissLater()},
        }),
      ),
      stepBarEl,
      bodyEl,
    );

    return el(
      doc,
      'div',
      {className: 'cn-modal-backdrop', id: 'onboarding-modal-backdrop', dataset: {modal: 'onboarding'}},
      dialog,
    );
  }

  async function open({startStep = 1} = {}) {
    if (isRelay) return false;
    const host = getHostRoot();
    if (!host) return false;
    step = Math.max(1, Math.min(6, startStep));
    feedback = null;
    if (!isOpen) {
      modalEl = buildModal();
      host.append(modalEl);
      isOpen = true;
    }
    await loadStepData(step);
    return true;
  }

  function close() {
    if (!isOpen) return;
    isOpen = false;
    if (modalEl && typeof modalEl.remove === 'function') modalEl.remove();
    modalEl = null;
    bodyEl = null;
    stepBarEl = null;
    stepCounterEl = null;
  }

  function bindHooks(nextHooks = {}) {
    Object.assign(hooks, nextHooks);
  }

  return {
    open,
    close,
    goToStep,
    dismissLater,
    maybeAutoOpen,
    bindHooks,
    isOpen: () => isOpen,
    currentStep: () => step,
  };
}
