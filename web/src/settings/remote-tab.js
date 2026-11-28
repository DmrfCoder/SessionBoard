// Settings Tab 3: 远程访问与设备
// Manages relay toggle & URL, custom access URL slug (`https://jofun.net/tower/<slug>`),
// 6-digit access PIN (SPAKE2 one-time browser unlock with persistent device-key caching),
// permanent local SVG QR code, authorized devices list (rename & revoke), and identity reset.

import {
  confirmPairingRequest,
  fetchPairingRequests,
  fetchRemoteDevices,
  fetchRemoteSettings,
  fetchRemoteStatus,
  fetchShares,
  reconnectRemote,
  rejectPairingRequest,
  renameRemoteDevice,
  resetRemoteIdentity,
  revokeRemoteDevice,
  revokeShare,
  saveRemoteSettings,
} from './api.js';
import {
  badge,
  clear,
  copyToClipboard,
  el,
  errorMessage,
  formatTimestamp,
  noticeBox,
} from './dom.js';
import {createQrSvgElement} from './qr.js';

const DEFAULT_OFFICIAL_RELAY_URL = 'https://jofun.net/tower';
const SLUG_RE = /^[a-z0-9][a-z0-9_-]{1,31}$/;
const PIN_RE = /^[0-9]{6}$/;
const RESERVED_SLUGS = new Set([
  'assets', 'licenses', 'v1', 'pair', 'share', 'tasks', 'api', 'healthz',
  'index.html', 'sha256sums', 'files.json', 'static', 'favicon.ico',
]);

const RELAY_STATE_META = {
  online: {label: '已连接中继', tone: 'ok'},
  connecting: {label: '正在连接…', tone: 'info'},
  reconnecting: {label: '断线重连中…', tone: 'warn'},
  offline: {label: '连接断开', tone: 'warn'},
  disabled: {label: '未启用', tone: 'muted'},
  stopped: {label: '已停止', tone: 'muted'},
  unavailable: {label: '依赖不可用', tone: 'error'},
  error: {label: '连接异常', tone: 'error'},
};

function randomDigits(count) {
  const arr = new Uint32Array(count);
  if (globalThis.crypto?.getRandomValues) {
    globalThis.crypto.getRandomValues(arr);
    return Array.from(arr, (n) => String(n % 10)).join('');
  }
  return Array.from({length: count}, () => String(Math.floor(Math.random() * 10))).join('');
}

function randomSlugSuffix() {
  const alphabet = 'abcdefghjkmnpqrstuvwxyz23456789';
  const arr = new Uint32Array(5);
  if (globalThis.crypto?.getRandomValues) {
    globalThis.crypto.getRandomValues(arr);
    return 'my-' + Array.from(arr, (n) => alphabet[n % alphabet.length]).join('');
  }
  return 'my-' + Array.from({length: 5}, () => alphabet[Math.floor(Math.random() * alphabet.length)]).join('');
}

function relayWebOrigin(relayUrl) {
  const raw = String(relayUrl || DEFAULT_OFFICIAL_RELAY_URL).trim() || DEFAULT_OFFICIAL_RELAY_URL;
  return raw
    .replace(/^wss:\/\//i, 'https://')
    .replace(/^ws:\/\//i, 'http://')
    .replace(/\/v1\/agent\/?$/i, '')
    .replace(/\/+$/, '');
}

function buildAccessUrl(relayUrl, slug) {
  const cleanSlug = String(slug || '').trim().toLowerCase();
  if (!cleanSlug) return '';
  return `${relayWebOrigin(relayUrl)}/${cleanSlug}`;
}

export function createRemoteTab({
  net,
  doc,
  isRelay,
  onNotify,
  onPairingCountChanged,
  setIntervalFn = globalThis.setInterval,
  clearIntervalFn = globalThis.clearInterval,
  copyText = null,
}) {
  let root = null;
  let status = null;
  let settings = null;
  let form = null;
  let devices = [];
  let shares = [];
  let pairingRequests = [];
  let renamingDeviceId = null;
  let renameValue = '';
  let resetConfirmStep = false;
  let showPin = false;
  let showCustomRelay = false;
  let loading = false;
  let refreshing = false;
  let busy = false;
  let feedback = null;
  let pollTimer = null;
  let formEditSeq = 0;
  let pendingSilentRender = false;

  function buildFormFromSettings(cfg) {
    const relayUrl = cfg?.relay_url || DEFAULT_OFFICIAL_RELAY_URL;
    return {
      enabled: Boolean(cfg?.enabled),
      relay_url: relayUrl,
      custom_slug: cfg?.custom_slug || '',
      access_pin: cfg?.access_pin || '',
      agent_name: cfg?.agent_name || '',
      allow_folder_browse: cfg?.allow_folder_browse !== false,
      allow_global_settings: Boolean(cfg?.allow_global_settings),
      confirmation_timeout: Number(cfg?.confirmation_timeout) || 120,
    };
  }

  function isFormDirty() {
    if (!form || !settings) return false;
    const saved = buildFormFromSettings(settings);
    return (
      form.enabled !== saved.enabled
      || form.relay_url !== saved.relay_url
      || form.custom_slug !== saved.custom_slug
      || form.access_pin !== saved.access_pin
      || form.agent_name !== saved.agent_name
      || form.allow_folder_browse !== saved.allow_folder_browse
      || form.allow_global_settings !== saved.allow_global_settings
      || form.confirmation_timeout !== saved.confirmation_timeout
    );
  }

  function hasActiveFocus() {
    if (!root || !doc?.activeElement) return false;
    const active = doc.activeElement;
    const tag = String(active.tagName || '').toUpperCase();
    if (!['INPUT', 'TEXTAREA', 'SELECT'].includes(tag)) return false;
    return typeof root.contains === 'function' ? root.contains(active) : false;
  }

  function statusKey(s) {
    return `${s?.enabled ?? ''}:${s?.state ?? ''}:${s?.slug_status ?? ''}:${s?.slug_error ?? ''}:${s?.access_url ?? ''}:${s?.message ?? ''}:${s?.sessions ?? ''}:${s?.devices ?? ''}`;
  }

  function renderOrDefer(silent) {
    if (!silent) {
      render();
      return;
    }
    if (hasActiveFocus() || renamingDeviceId !== null) {
      pendingSilentRender = true;
      return;
    }
    render();
  }

  function stopTimers() {
    if (pollTimer !== null) {
      clearIntervalFn(pollTimer);
      pollTimer = null;
    }
  }

  function startTimers() {
    stopTimers();
    pollTimer = setIntervalFn(() => {
      if (isRelay) {
        return refreshPairingRequests().catch(() => {});
      }
      return refreshLiveStatus().catch(() => {});
    }, 4000);
  }

  async function refreshShares({shouldRender = true} = {}) {
    const res = await fetchShares(net);
    if (!root) return false;
    if (res.ok) {
      const next = Array.isArray(res.data?.shares) ? res.data.shares : [];
      if (JSON.stringify(next) !== JSON.stringify(shares)) {
        shares = next;
        if (shouldRender) renderOrDefer(true);
        return true;
      }
    }
    return false;
  }

  async function handleRevokeShare(shareId, label) {
    if (busy) return;
    busy = true;
    feedback = null;
    render();
    try {
      const res = await revokeShare(net, shareId);
      if (res.ok) {
        shares = shares.filter((s) => s.share_id !== shareId);
        feedback = {text: `已撤销分享链接「${label || '未命名分享'}」，在线访客已立即断开`, tone: 'ok'};
        onNotify?.('已撤销会话分享', 'ok');
      } else {
        feedback = {text: errorMessage(res.data, '撤销分享失败'), tone: 'error'};
      }
    } catch {
      feedback = {text: '撤销分享失败', tone: 'error'};
    } finally {
      busy = false;
      render();
    }
  }

  async function refreshLiveStatus() {
    if (isRelay || busy || loading || refreshing) return;
    refreshing = true;
    try {
      const [sRes, devRes, shRes] = await Promise.all([
        fetchRemoteStatus(net),
        fetchRemoteDevices(net),
        fetchShares(net),
      ]);
      if (!root) return;
      let changed = false;
      if (sRes.ok) {
        const prevKey = statusKey(status);
        const nextKey = statusKey(sRes.data);
        status = sRes.data;
        if (prevKey !== nextKey) changed = true;
      }
      if (devRes.ok) {
        const nextDevs = Array.isArray(devRes.data?.devices) ? devRes.data.devices : [];
        if (JSON.stringify(nextDevs) !== JSON.stringify(devices)) {
          devices = nextDevs;
          changed = true;
        }
      }
      if (shRes.ok) {
        const nextShares = Array.isArray(shRes.data?.shares) ? shRes.data.shares : [];
        if (JSON.stringify(nextShares) !== JSON.stringify(shares)) {
          shares = nextShares;
          changed = true;
        }
      }
      if (changed || pendingSilentRender) renderOrDefer(true);
    } finally {
      refreshing = false;
    }
  }

  async function refreshPairingRequests({shouldRender = true} = {}) {
    const res = await fetchPairingRequests(net);
    if (!root) return false;
    if (res.ok) {
      const next = Array.isArray(res.data?.requests) ? res.data.requests : [];
      const changed = JSON.stringify(next) !== JSON.stringify(pairingRequests);
      pairingRequests = next;
      if (typeof onPairingCountChanged === 'function') onPairingCountChanged(pairingRequests.length);
      if (changed && shouldRender) renderOrDefer(true);
      return changed;
    }
    return false;
  }

  async function load({silent = false, preserveForm = true} = {}) {
    if (silent && (loading || refreshing || busy)) return;
    const dirtyBefore = isFormDirty();
    const editSeqBefore = formEditSeq;
    if (silent) {
      refreshing = true;
    } else {
      loading = true;
      if (!form) render();
    }
    let changed = false;
    try {
      if (isRelay) {
        const [reqChanged, shChanged] = await Promise.all([
          refreshPairingRequests({shouldRender: false}),
          refreshShares({shouldRender: false}),
        ]);
        if (!root) return;
        changed = Boolean(reqChanged || shChanged);
        return;
      }
      const [sRes, cfgRes, devRes, reqRes, shRes] = await Promise.all([
        fetchRemoteStatus(net),
        fetchRemoteSettings(net),
        fetchRemoteDevices(net),
        fetchPairingRequests(net),
        fetchShares(net),
      ]);
      if (!root) return;
      if (sRes.ok) {
        if (statusKey(status) !== statusKey(sRes.data)) changed = true;
        status = sRes.data;
      }
      if (cfgRes.ok) {
        const prevSettingsSig = JSON.stringify(settings);
        const nextSettingsSig = JSON.stringify(cfgRes.data);
        settings = cfgRes.data;
        const nextForm = buildFormFromSettings(settings);
        if (nextForm.relay_url !== DEFAULT_OFFICIAL_RELAY_URL) showCustomRelay = true;
        const keepForm = preserveForm && Boolean(form) && (
          dirtyBefore || isFormDirty() || formEditSeq !== editSeqBefore || hasActiveFocus()
        );
        if (!form || !keepForm) {
          if (!form || JSON.stringify(form) !== JSON.stringify(nextForm)) changed = true;
          form = nextForm;
        }
        if (prevSettingsSig !== nextSettingsSig) changed = true;
      }
      if (devRes.ok) {
        const nextDevs = Array.isArray(devRes.data?.devices) ? devRes.data.devices : [];
        if (JSON.stringify(nextDevs) !== JSON.stringify(devices)) {
          devices = nextDevs;
          changed = true;
        }
      }
      if (shRes.ok) {
        const nextShares = Array.isArray(shRes.data?.shares) ? shRes.data.shares : [];
        if (JSON.stringify(nextShares) !== JSON.stringify(shares)) {
          shares = nextShares;
          changed = true;
        }
      }
      if (reqRes.ok) {
        const nextReqs = Array.isArray(reqRes.data?.requests) ? reqRes.data.requests : [];
        if (JSON.stringify(nextReqs) !== JSON.stringify(pairingRequests)) {
          pairingRequests = nextReqs;
          changed = true;
        }
        if (typeof onPairingCountChanged === 'function') onPairingCountChanged(pairingRequests.length);
      }
    } catch {
      if (!silent) {
        feedback = {text: '读取远程访问状态失败', tone: 'error'};
        changed = true;
      }
    } finally {
      if (silent) {
        refreshing = false;
      } else {
        loading = false;
      }
      if (root) {
        if (!silent) {
          renderOrDefer(false);
        } else if (changed || pendingSilentRender) {
          renderOrDefer(true);
        }
      }
    }
  }

  async function saveSettings() {
    if (isRelay || !form || busy) return;
    const cleanSlug = String(form.custom_slug || '').trim().toLowerCase();
    const cleanPin = String(form.access_pin || '').trim();
    if (form.enabled) {
      if (!cleanSlug || !SLUG_RE.test(cleanSlug)) {
        feedback = {text: '请填写有效的专属路径后缀（2–32 位小写字母、数字、连字符或下划线，以字母或数字开头）', tone: 'warn'};
        render();
        return;
      }
      if (RESERVED_SLUGS.has(cleanSlug)) {
        feedback = {text: `「${cleanSlug}」为系统保留词，请换一个专属后缀`, tone: 'warn'};
        render();
        return;
      }
      if (!PIN_RE.test(cleanPin)) {
        feedback = {text: '请设置完整的 6 位纯数字访问密码', tone: 'warn'};
        render();
        return;
      }
    } else {
      if (cleanSlug && (!SLUG_RE.test(cleanSlug) || RESERVED_SLUGS.has(cleanSlug))) {
        feedback = {text: '专属路径后缀格式无效或使用了系统保留词', tone: 'warn'};
        render();
        return;
      }
      if (cleanPin && !PIN_RE.test(cleanPin)) {
        feedback = {text: '访问密码必须是 6 位纯数字', tone: 'warn'};
        render();
        return;
      }
    }

    busy = true;
    feedback = null;
    render();
    try {
      const payload = {
        enabled: Boolean(form.enabled),
        relay_url: String(form.relay_url || '').trim() || DEFAULT_OFFICIAL_RELAY_URL,
        custom_slug: cleanSlug,
        access_pin: cleanPin,
        agent_name: String(form.agent_name || '').trim() || '我的电脑',
        allow_folder_browse: Boolean(form.allow_folder_browse),
        allow_global_settings: Boolean(form.allow_global_settings),
        confirmation_timeout: Number(form.confirmation_timeout) || 120,
      };
      const res = await saveRemoteSettings(net, payload);
      if (res.ok) {
        const nextSettings = res.data.settings || payload;
        settings = {
          ...payload,
          ...nextSettings,
          custom_slug: nextSettings.custom_slug ?? cleanSlug,
          access_pin: nextSettings.access_pin ?? cleanPin,
        };
        form = buildFormFromSettings(settings);
        if (form.relay_url !== DEFAULT_OFFICIAL_RELAY_URL) showCustomRelay = true;
        status = res.data.status || status;
        const devRes = await fetchRemoteDevices(net);
        if (devRes.ok) devices = Array.isArray(devRes.data?.devices) ? devRes.data.devices : [];
        feedback = {
          text: settings.enabled && form.custom_slug
            ? `配置已保存！专属链接已就绪：${buildAccessUrl(settings.relay_url, form.custom_slug)}`
            : '远程访问配置已保存',
          tone: 'ok',
        };
        if (typeof onNotify === 'function') onNotify('远程访问配置已保存', 'ok');
      } else {
        feedback = {text: errorMessage(res, '保存远程访问配置失败'), tone: 'error'};
      }
    } catch {
      feedback = {text: '保存远程访问配置失败', tone: 'error'};
    } finally {
      busy = false;
      render();
    }
  }

  async function doReconnect() {
    if (isRelay || busy) return;
    busy = true;
    feedback = null;
    render();
    try {
      const res = await reconnectRemote(net);
      if (res.ok) {
        status = res.data.status || status;
        feedback = {text: '已触发重新连接中继服务', tone: 'ok'};
      } else {
        feedback = {text: errorMessage(res, '重连中继失败'), tone: 'error'};
      }
    } catch {
      feedback = {text: '重连中继失败', tone: 'error'};
    } finally {
      busy = false;
      render();
    }
  }

  async function handlePairingDecision(attemptId, accept) {
    if (busy) return;
    busy = true;
    feedback = null;
    render();
    try {
      const res = accept
        ? await confirmPairingRequest(net, attemptId)
        : await rejectPairingRequest(net, attemptId);
      if (res.ok) {
        feedback = {text: accept ? '已允许该设备访问' : '已拒绝该请求', tone: accept ? 'ok' : 'info'};
        await load();
        return;
      }
      feedback = {text: errorMessage(res, '处理请求失败'), tone: 'error'};
    } catch {
      feedback = {text: '处理请求失败', tone: 'error'};
    } finally {
      busy = false;
      render();
    }
  }

  async function submitRename(deviceId) {
    if (isRelay || busy) return;
    const trimmed = renameValue.trim();
    if (!trimmed) {
      feedback = {text: '设备名称不能为空', tone: 'warn'};
      render();
      return;
    }
    busy = true;
    render();
    try {
      const res = await renameRemoteDevice(net, deviceId, trimmed);
      if (res.ok) {
        renamingDeviceId = null;
        renameValue = '';
        feedback = {text: '设备名称已更新', tone: 'ok'};
        await load();
        return;
      }
      feedback = {text: errorMessage(res, '重命名设备失败'), tone: 'error'};
    } finally {
      busy = false;
      render();
    }
  }

  async function handleRevoke(deviceId, name) {
    if (isRelay || busy) return;
    busy = true;
    feedback = null;
    render();
    try {
      const res = await revokeRemoteDevice(net, deviceId);
      if (res.ok) {
        feedback = {text: `已移除设备「${name || deviceId}」的免密缓存权限`, tone: 'ok'};
        await load();
        return;
      }
      feedback = {text: errorMessage(res, '移除设备失败'), tone: 'error'};
    } finally {
      busy = false;
      render();
    }
  }

  async function handleResetIdentity() {
    if (isRelay || busy) return;
    busy = true;
    feedback = null;
    render();
    try {
      const res = await resetRemoteIdentity(net);
      if (res.ok) {
        resetConfirmStep = false;
        feedback = {text: '已重置本机加密身份密钥，所有旧授权设备的免密缓存均已失效', tone: 'warn'};
        await load();
        return;
      }
      feedback = {text: errorMessage(res, '重置身份密钥失败'), tone: 'error'};
    } catch {
      feedback = {text: '重置身份密钥失败', tone: 'error'};
    } finally {
      busy = false;
      render();
    }
  }

  function renderPendingRequestsSection() {
    const section = el(
      doc,
      'div',
      {className: `cn-card cn-pairing-requests${pairingRequests.length ? ' cn-card-highlight' : ''}`, dataset: {section: 'pairing-requests'}},
      el(
        doc,
        'div',
        {className: 'cn-card-head'},
        el(
          doc,
          'div',
          {className: 'cn-card-title-group'},
          el(doc, 'h4', {className: 'cn-card-title', text: '待确认访问请求'}),
          badge(doc, `${pairingRequests.length} 个待处理`, pairingRequests.length ? 'warn' : 'muted'),
        ),
      ),
    );
    for (const req of pairingRequests) {
      const code = String(req.verification_code || '------');
      section.append(
        el(
          doc,
          'div',
          {className: 'cn-sas-card', dataset: {attemptId: req.attempt_id}},
          el(
            doc,
            'div',
            {className: 'cn-sas-meta'},
            el(doc, 'strong', {className: 'cn-sas-device', text: req.device_name || '新设备'}),
          ),
          el(doc, 'div', {className: 'cn-sas-code', dataset: {sasCode: code}, text: code}),
          el(
            doc,
            'div',
            {className: 'cn-btn-row'},
            el(doc, 'button', {
              type: 'button',
              className: 'cn-btn cn-btn-primary',
              disabled: busy,
              text: '允许',
              dataset: {pairingAction: 'confirm', attemptId: req.attempt_id},
              on: {click: () => handlePairingDecision(req.attempt_id, true)},
            }),
            el(doc, 'button', {
              type: 'button',
              className: 'cn-btn cn-btn-danger-ghost',
              disabled: busy,
              text: '拒绝',
              dataset: {pairingAction: 'reject', attemptId: req.attempt_id},
              on: {click: () => handlePairingDecision(req.attempt_id, false)},
            }),
          ),
        ),
      );
    }
    return section;
  }

  function renderAccessEntrySection() {
    const savedSlug = settings?.custom_slug || '';
    const activeUrl = status?.access_url || buildAccessUrl(settings?.relay_url || form?.relay_url, savedSlug);
    const online = status?.state === 'online';
    const slugTaken = status?.slug_status === 'taken';
    const ready = Boolean(settings?.enabled && savedSlug && settings?.access_pin && online && !slugTaken);

    let badgeEl;
    if (slugTaken) badgeEl = badge(doc, '后缀已被占用', 'error');
    else if (ready) badgeEl = badge(doc, '专属链接已生效', 'ok');
    else if (settings?.enabled && savedSlug && settings?.access_pin) badgeEl = badge(doc, '等待连上中继…', 'info');
    else badgeEl = badge(doc, '保存上方专属后缀与 6 位密码后生效', 'muted');

    const card = el(
      doc,
      'div',
      {className: 'cn-card cn-qr-section', dataset: {section: 'remote-access-link'}},
      el(
        doc,
        'div',
        {className: 'cn-card-head'},
        el(
          doc,
          'div',
          {className: 'cn-card-title-group'},
          el(doc, 'h4', {className: 'cn-card-title', text: '专属远程控制入口（任意设备通用）'}),
          badgeEl,
        ),
      ),
      slugTaken && status?.slug_error ? noticeBox(doc, status.slug_error, 'error') : null,
      el(doc, 'p', {
        className: 'cn-muted',
        text: '手机、平板或其他电脑打开此固定链接（或直接扫码），首次输入你设置的 6 位数字密码即可进入，无需回到这台电脑点确认；验证一次后远端浏览器会自动持久缓存，后续打开直接免密秒进。',
      }),
    );

    if (activeUrl && savedSlug) {
      let qrBox;
      try {
        qrBox = el(doc, 'div', {className: 'cn-qr-frame'}, createQrSvgElement(doc, activeUrl, {className: 'cn-qr-svg'}));
      } catch {
        qrBox = null;
      }
      card.append(
        el(
          doc,
          'div',
          {className: 'cn-qr-body'},
          qrBox,
          el(
            doc,
            'div',
            {className: 'cn-qr-info'},
            el(doc, 'div', {
              className: 'cn-muted',
              text: '固定专属控制链接（长期有效，可收藏书签或发到任意设备）',
            }),
            el(doc, 'input', {
              type: 'text',
              className: 'cn-input cn-mono',
              value: activeUrl,
              readOnly: true,
              dataset: {field: 'access-url'},
            }),
            el(
              doc,
              'div',
              {className: 'cn-btn-row'},
              el(doc, 'button', {
                type: 'button',
                className: 'cn-btn cn-btn-primary',
                text: '复制专属链接',
                dataset: {action: 'copy-access-url'},
                on: {
                  click: async () => {
                    const ok = await copyToClipboard(activeUrl, copyText);
                    feedback = {text: ok ? '专属访问链接已复制到剪贴板' : '复制失败，请手动选中复制', tone: ok ? 'ok' : 'warn'};
                    render();
                  },
                },
              }),
            ),
          ),
        ),
      );
    }

    return card;
  }

  function renderDevicesSection() {
    const card = el(
      doc,
      'div',
      {className: 'cn-card', dataset: {section: 'paired-devices'}},
      el(
        doc,
        'div',
        {className: 'cn-card-head'},
        el(
          doc,
          'div',
          {className: 'cn-card-title-group'},
          el(doc, 'h4', {className: 'cn-card-title', text: '已授权免密设备'}),
          badge(doc, `${devices.length} 台`, 'neutral'),
        ),
      ),
    );

    if (!devices.length) {
      card.append(el(doc, 'p', {className: 'cn-muted', text: '暂无已缓存的远程浏览器。远端设备首次输入 6 位密码通过验证后将显示在此处。'}));
      return card;
    }

    const list = el(doc, 'div', {className: 'cn-list'});
    for (const dev of devices) {
      const isRenaming = renamingDeviceId === dev.device_id;
      const row = el(
        doc,
        'div',
        {className: 'cn-list-row', dataset: {deviceId: dev.device_id}},
        el(
          doc,
          'div',
          {className: 'cn-list-main'},
          isRenaming
            ? el(
                doc,
                'div',
                {className: 'cn-btn-row'},
                el(doc, 'input', {
                  type: 'text',
                  className: 'cn-input',
                  value: renameValue,
                  dataset: {field: 'rename-device'},
                  on: {input: (e) => { renameValue = e.target.value; }},
                }),
                el(doc, 'button', {
                  type: 'button',
                  className: 'cn-btn cn-btn-primary',
                  disabled: busy,
                  text: '保存名称',
                  dataset: {deviceAction: 'save-rename', deviceId: dev.device_id},
                  on: {click: () => submitRename(dev.device_id)},
                }),
                el(doc, 'button', {
                  type: 'button',
                  className: 'cn-btn cn-btn-secondary',
                  text: '取消',
                  on: {click: () => { renamingDeviceId = null; render(); }},
                }),
              )
            : el(
                doc,
                'div',
                {className: 'cn-card-title-group'},
                el(doc, 'strong', {text: dev.name || '未命名设备'}),
                badge(doc, dev.online ? '在线' : '离线', dev.online ? 'ok' : 'muted'),
              ),
          el(doc, 'div', {
            className: 'cn-muted cn-meta-line',
            text: `首次验证：${formatTimestamp(dev.paired_at)} · 最近活跃：${formatTimestamp(dev.last_seen)}`,
          }),
        ),
        !isRenaming
          ? el(
              doc,
              'div',
              {className: 'cn-btn-row'},
              el(doc, 'button', {
                type: 'button',
                className: 'cn-btn cn-btn-secondary',
                disabled: busy,
                text: '重命名',
                dataset: {deviceAction: 'rename', deviceId: dev.device_id},
                on: {
                  click: () => {
                    renamingDeviceId = dev.device_id;
                    renameValue = dev.name || '';
                    render();
                  },
                },
              }),
              el(doc, 'button', {
                type: 'button',
                className: 'cn-btn cn-btn-danger-ghost',
                disabled: busy,
                text: '移除授权',
                dataset: {deviceAction: 'revoke', deviceId: dev.device_id},
                on: {click: () => handleRevoke(dev.device_id, dev.name)},
              }),
            )
          : null,
      );
      list.append(row);
    }
    card.append(list);
    return card;
  }

  function renderSharesSection() {
    const card = el(doc, 'div', {className: 'cn-card', dataset: {section: 'session-shares'}});
    card.append(
      el(
        doc,
        'div',
        {className: 'cn-card-head'},
        el(doc, 'h4', {className: 'cn-card-title', text: `已分享的会话链接（${shares.length}）`}),
      ),
      el(doc, 'p', {
        className: 'cn-muted',
        text: '可在任意会话右上角点击「分享」生成单会话端到端加密链接；撤销后会立即断开正在访问该链接的访客。',
      }),
    );
    if (!shares.length) {
      card.append(el(doc, 'div', {className: 'cn-empty', text: '当前没有生效中的会话分享链接。'}));
      return card;
    }
    const list = el(doc, 'div', {className: 'cn-device-list'});
    for (const item of shares) {
      const polLabel = item.mode === 'view'
        ? '仅查看'
        : item.tool_policy === 'trusted'
          ? '可对话 · 完全信任'
          : item.tool_policy === 'owner_approval'
            ? '可对话 · 需机主审批'
            : '可对话 · 仅纯问答';
      const expText = item.expires_at ? `到期：${formatTimestamp(item.expires_at)}` : '永久有效';
      const titleText = item.label ? `${item.label} · ${item.session_title || item.session_id.slice(0, 8)}` : (item.session_title || item.session_id.slice(0, 8));
      const row = el(
        doc,
        'div',
        {className: 'cn-device-row', dataset: {shareId: item.share_id}},
        el(
          doc,
          'div',
          {className: 'cn-device-main'},
          el(
            doc,
            'div',
            {className: 'cn-device-name-row'},
            el(doc, 'strong', {text: titleText}),
            badge(doc, polLabel, item.mode === 'chat' ? 'info' : 'muted'),
            item.has_passcode ? badge(doc, '需口令', 'warn') : null,
            item.online_guests > 0 ? badge(doc, `${item.online_guests} 人在线`, 'ok') : null,
          ),
          el(doc, 'div', {
            className: 'cn-muted',
            text: `${expText} · 已访问 ${item.access_count || 0} 次`,
          }),
        ),
        el(
          doc,
          'div',
          {className: 'cn-btn-row'},
          item.url
            ? el(doc, 'button', {
                type: 'button',
                className: 'cn-btn cn-btn-secondary',
                disabled: busy,
                text: '复制链接',
                on: {
                  click: async () => {
                    const ok = copyText ? await copyText(item.url) : await copyToClipboard(item.url);
                    feedback = {text: ok ? '已复制分享链接' : '复制失败', tone: ok ? 'ok' : 'warn'};
                    render();
                  },
                },
              })
            : null,
          el(doc, 'button', {
            type: 'button',
            className: 'cn-btn cn-btn-danger-ghost',
            disabled: busy,
            text: '撤销',
            dataset: {shareAction: 'revoke', shareId: item.share_id},
            on: {click: () => handleRevokeShare(item.share_id, item.label || item.session_title)},
          }),
        ),
      );
      list.append(row);
    }
    card.append(list);
    return card;
  }

  function render() {
    if (!root) return;
    pendingSilentRender = false;
    clear(root);
    if (feedback) root.append(noticeBox(doc, feedback.text, feedback.tone));

    if (isRelay) {
      root.append(
        noticeBox(doc, '当前为远程连接模式；专属链接、6 位访问密码、已授权设备管理与身份重置仅限电脑本机操作；会话分享链接可直接在此查看或撤销。', 'info'),
      );
      if (pairingRequests.length > 0) root.append(renderPendingRequestsSection());
      root.append(renderSharesSection());
      return;
    }

    if (loading && !form) {
      root.append(el(doc, 'div', {className: 'cn-loading', text: '正在加载远程访问配置…'}));
      return;
    }

    const stMeta = RELAY_STATE_META[status?.state] || {label: status?.state || '未知', tone: 'neutral'};
    const originPrefix = `${relayWebOrigin(form?.relay_url)}/`;
    const formatSlugLabel = (slug) => `自定义专属链接后缀（完整地址：${originPrefix}${slug || '<你的后缀>'}）`;
    const slugLabel = form ? el(doc, 'label', {className: 'cn-field-label', text: formatSlugLabel(form.custom_slug)}) : null;

    if (pairingRequests.length > 0) {
      root.append(renderPendingRequestsSection());
    }

    const cfgCard = el(
      doc,
      'div',
      {className: 'cn-card', dataset: {section: 'remote-settings'}},
      el(
        doc,
        'div',
        {className: 'cn-card-head'},
        el(
          doc,
          'div',
          {className: 'cn-card-title-group'},
          el(doc, 'h4', {className: 'cn-card-title', text: '远程访问与专属密码设置'}),
          badge(doc, stMeta.label, stMeta.tone),
        ),
        el(
          doc,
          'div',
          {className: 'cn-btn-row'},
          el(doc, 'button', {
            type: 'button',
            className: 'cn-btn cn-btn-secondary',
            disabled: busy || !settings?.enabled,
            text: '重新连接',
            dataset: {action: 'reconnect-remote'},
            on: {click: () => doReconnect()},
          }),
        ),
      ),
      status?.message ? noticeBox(doc, status.message, status.state === 'error' ? 'error' : 'info') : null,
      form
        ? el(
            doc,
            'div',
            {className: 'cn-form-grid'},
            el(
              doc,
              'label',
              {className: 'cn-check-row'},
              el(doc, 'input', {
                type: 'checkbox',
                checked: form.enabled,
                disabled: busy,
                dataset: {field: 'remote-enabled'},
                on: {
                  change: (e) => {
                    formEditSeq += 1;
                    form.enabled = Boolean(e.target.checked);
                    if (form.enabled && !form.custom_slug) form.custom_slug = randomSlugSuffix();
                    render();
                  },
                },
              }),
              el(doc, 'span', {text: '启用远程控制访问（端到端加密传输）'}),
            ),
            el(
              doc,
              'div',
              {className: 'cn-field'},
              el(
                doc,
                'div',
                {className: 'cn-card-head'},
                slugLabel,
                el(doc, 'button', {
                  type: 'button',
                  className: 'cn-btn cn-btn-secondary',
                  disabled: busy,
                  text: '随机生成后缀',
                  dataset: {action: 'random-slug'},
                  on: {
                    click: () => {
                      formEditSeq += 1;
                      form.custom_slug = randomSlugSuffix();
                      render();
                    },
                  },
                }),
              ),
              el(doc, 'input', {
                type: 'text',
                className: 'cn-input cn-mono',
                value: form.custom_slug,
                placeholder: '例如：xue 或 my-mac（2–32 位字母/数字/连字符）',
                disabled: busy,
                dataset: {field: 'custom-slug'},
                on: {
                  input: (e) => {
                    formEditSeq += 1;
                    form.custom_slug = String(e.target.value || '').toLowerCase().replace(/[^a-z0-9_-]/g, '').slice(0, 32);
                    if (e.target.value !== form.custom_slug) e.target.value = form.custom_slug;
                    if (slugLabel) slugLabel.textContent = formatSlugLabel(form.custom_slug);
                  },
                },
              }),
            ),
            el(
              doc,
              'div',
              {className: 'cn-field'},
              el(
                doc,
                'div',
                {className: 'cn-card-head'},
                el(doc, 'label', {className: 'cn-field-label', text: '6 位数字访问密码（修改密码后旧浏览器的免密缓存会自动失效）'}),
                el(
                  doc,
                  'div',
                  {className: 'cn-btn-row'},
                  el(doc, 'button', {
                    type: 'button',
                    className: 'cn-btn cn-btn-secondary',
                    disabled: busy,
                    text: showPin ? '隐藏密码' : '显示密码',
                    dataset: {action: 'toggle-pin-visibility'},
                    on: {click: () => { showPin = !showPin; render(); }},
                  }),
                  el(doc, 'button', {
                    type: 'button',
                    className: 'cn-btn cn-btn-secondary',
                    disabled: busy,
                    text: '随机 6 位密码',
                    dataset: {action: 'random-pin'},
                    on: {
                      click: () => {
                        formEditSeq += 1;
                        form.access_pin = randomDigits(6);
                        showPin = true;
                        render();
                      },
                    },
                  }),
                ),
              ),
              el(doc, 'input', {
                type: showPin ? 'text' : 'password',
                inputMode: 'numeric',
                maxLength: 6,
                className: 'cn-input cn-mono',
                value: form.access_pin,
                placeholder: '输入 6 位纯数字密码（如 168888）',
                disabled: busy,
                dataset: {field: 'access-pin'},
                on: {
                  input: (e) => {
                    formEditSeq += 1;
                    const clean = String(e.target.value || '').replace(/\D+/g, '').slice(0, 6);
                    form.access_pin = clean;
                    if (e.target.value !== clean) e.target.value = clean;
                  },
                },
              }),
            ),
            el(
              doc,
              'div',
              {className: 'cn-field'},
              el(doc, 'label', {className: 'cn-field-label', text: '本机显示名称'}),
              el(doc, 'input', {
                type: 'text',
                className: 'cn-input',
                value: form.agent_name,
                placeholder: '例如：MacBook Pro',
                disabled: busy,
                dataset: {field: 'agent-name'},
                on: {input: (e) => { formEditSeq += 1; form.agent_name = e.target.value; }},
              }),
            ),
            el(
              doc,
              'div',
              {className: 'cn-field'},
              el(
                doc,
                'div',
                {className: 'cn-card-head'},
                el(doc, 'label', {className: 'cn-field-label', text: '中继服务地址'}),
                el(
                  doc,
                  'div',
                  {className: 'cn-btn-row'},
                  form.relay_url === DEFAULT_OFFICIAL_RELAY_URL ? badge(doc, '官方默认', 'info') : null,
                  el(doc, 'button', {
                    type: 'button',
                    className: 'cn-btn cn-btn-secondary',
                    disabled: busy,
                    text: showCustomRelay ? '收起中继地址' : '自定义自建中继',
                    on: {click: () => { showCustomRelay = !showCustomRelay; render(); }},
                  }),
                ),
              ),
              showCustomRelay
                ? el(
                    doc,
                    'div',
                    {className: 'cn-btn-row'},
                    el(doc, 'input', {
                      type: 'text',
                      className: 'cn-input cn-mono cn-field-grow',
                      value: form.relay_url,
                      placeholder: DEFAULT_OFFICIAL_RELAY_URL,
                      disabled: busy,
                      dataset: {field: 'relay-url'},
                      on: {input: (e) => { formEditSeq += 1; form.relay_url = e.target.value; }},
                    }),
                    form.relay_url !== DEFAULT_OFFICIAL_RELAY_URL
                      ? el(doc, 'button', {
                          type: 'button',
                          className: 'cn-btn cn-btn-secondary',
                          disabled: busy,
                          text: '恢复官方默认',
                          on: {
                            click: () => {
                              formEditSeq += 1;
                              form.relay_url = DEFAULT_OFFICIAL_RELAY_URL;
                              render();
                            },
                          },
                        })
                      : null,
                  )
                : null,
            ),
            el(
              doc,
              'div',
              {className: 'cn-field'},
              el(
                doc,
                'label',
                {className: 'cn-check-row'},
                el(doc, 'input', {
                  type: 'checkbox',
                  checked: form.allow_folder_browse,
                  disabled: busy,
                  dataset: {field: 'allow-folder-browse'},
                  on: {change: (e) => { formEditSeq += 1; form.allow_folder_browse = Boolean(e.target.checked); }},
                }),
                el(doc, 'span', {text: '允许远程设备浏览目录树以新建会话'}),
              ),
              el(
                doc,
                'label',
                {className: 'cn-check-row'},
                el(doc, 'input', {
                  type: 'checkbox',
                  checked: form.allow_global_settings,
                  disabled: busy,
                  dataset: {field: 'allow-global-settings'},
                  on: {change: (e) => { formEditSeq += 1; form.allow_global_settings = Boolean(e.target.checked); }},
                }),
                el(doc, 'span', {text: '允许远程设备修改全局权限默认值'}),
              ),
            ),
            el(
              doc,
              'div',
              {className: 'cn-footer-actions'},
              el(doc, 'button', {
                type: 'button',
                className: 'cn-btn cn-btn-primary',
                disabled: busy,
                text: busy ? '保存中…' : '保存并启用专属链接',
                dataset: {action: 'save-remote-settings'},
                on: {click: () => saveSettings()},
              }),
            ),
          )
        : null,
    );
    root.append(cfgCard);

    root.append(renderAccessEntrySection());
    root.append(renderDevicesSection());
    root.append(renderSharesSection());

    const dangerCard = el(
      doc,
      'div',
      {className: 'cn-card cn-card-danger', dataset: {section: 'reset-identity'}},
      el(doc, 'h4', {className: 'cn-card-title', text: '重置本机加密身份密钥'}),
      el(doc, 'p', {
        className: 'cn-muted',
        text: '重置后本机将生成全新的身份密钥，所有已缓存免密访问的远程浏览器将立即失效，需重新输入 6 位密码。',
      }),
      resetConfirmStep
        ? el(
            doc,
            'div',
            {className: 'cn-btn-row'},
            el(doc, 'button', {
              type: 'button',
              className: 'cn-btn cn-btn-danger',
              disabled: busy,
              text: '确认重置并清空全部设备授权',
              dataset: {action: 'confirm-reset-identity'},
              on: {click: () => handleResetIdentity()},
            }),
            el(doc, 'button', {
              type: 'button',
              className: 'cn-btn cn-btn-secondary',
              disabled: busy,
              text: '取消',
              on: {click: () => { resetConfirmStep = false; render(); }},
            }),
          )
        : el(doc, 'button', {
            type: 'button',
            className: 'cn-btn cn-btn-danger-ghost',
            disabled: busy,
            text: '重置本机身份密钥…',
            dataset: {action: 'ask-reset-identity'},
            on: {click: () => { resetConfirmStep = true; render(); }},
          }),
    );
    root.append(dangerCard);
  }

  return {
    mount(container) {
      root = container;
      render();
      startTimers();
      return load({silent: false, preserveForm: false});
    },
    refresh() {
      return load({silent: true, preserveForm: true});
    },
    destroy() {
      stopTimers();
      pendingSilentRender = false;
      root = null;
    },
  };
}
