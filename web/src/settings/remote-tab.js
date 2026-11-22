// Settings Tab 3: 远程访问与设备 (M4-1)
// Manages relay toggle & URL, live connection status & reconnect, pure-SVG QR pairing code with
// countdown & cancel, prominent 6-digit SAS pending pairing confirmation cards (also usable in
// relay mode by an already-paired device!), paired devices list with rename & revoke, and
// double-confirmed identity reset.

import {
  cancelRemotePairing,
  confirmPairingRequest,
  createRemotePairing,
  fetchPairingRequests,
  fetchRemoteDevices,
  fetchRemoteSettings,
  fetchRemoteStatus,
  reconnectRemote,
  rejectPairingRequest,
  renameRemoteDevice,
  resetRemoteIdentity,
  revokeRemoteDevice,
  saveRemoteSettings,
} from './api.js';
import {
  badge,
  clear,
  copyToClipboard,
  el,
  errorMessage,
  formatCountdown,
  formatTimestamp,
  noticeBox,
} from './dom.js';
import {createQrSvgElement} from './qr.js';

const RELAY_STATE_META = {
  online: {label: '已连接中继', tone: 'ok'},
  connecting: {label: '正在连接…', tone: 'info'},
  reconnecting: {label: '断线重连中…', tone: 'warn'},
  disabled: {label: '未启用', tone: 'muted'},
  stopped: {label: '已停止', tone: 'muted'},
  unavailable: {label: '依赖不可用', tone: 'error'},
  error: {label: '连接异常', tone: 'error'},
};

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
  let pairingRequests = [];
  let activeOffer = null; // {url, expiresAtMs}
  let renamingDeviceId = null;
  let renameValue = '';
  let resetConfirmStep = false;
  let loading = false;
  let busy = false;
  let feedback = null;
  let pollTimer = null;
  let tickTimer = null;

  function stopTimers() {
    if (pollTimer !== null) {
      clearIntervalFn(pollTimer);
      pollTimer = null;
    }
    if (tickTimer !== null) {
      clearIntervalFn(tickTimer);
      tickTimer = null;
    }
  }

  function startTimers() {
    stopTimers();
    pollTimer = setIntervalFn(() => {
      refreshPairingRequests().catch(() => {});
    }, 3000);
    tickTimer = setIntervalFn(() => {
      if (activeOffer) {
        const left = Math.ceil((activeOffer.expiresAtMs - Date.now()) / 1000);
        if (left <= 0) {
          activeOffer = null;
          render();
        } else {
          const timerEl = root?.querySelector?.('[data-qr-countdown]');
          if (timerEl) timerEl.textContent = `有效期剩余 ${formatCountdown(left)}`;
        }
      }
    }, 1000);
  }

  async function refreshPairingRequests() {
    const res = await fetchPairingRequests(net);
    if (res.ok) {
      const next = Array.isArray(res.data?.requests) ? res.data.requests : [];
      const changed = JSON.stringify(next) !== JSON.stringify(pairingRequests);
      pairingRequests = next;
      if (typeof onPairingCountChanged === 'function') onPairingCountChanged(pairingRequests.length);
      if (changed) render();
    }
  }

  async function load() {
    loading = true;
    render();
    try {
      if (isRelay) {
        await refreshPairingRequests();
        loading = false;
        render();
        return;
      }
      const [sRes, cfgRes, devRes, reqRes] = await Promise.all([
        fetchRemoteStatus(net),
        fetchRemoteSettings(net),
        fetchRemoteDevices(net),
        fetchPairingRequests(net),
      ]);
      if (sRes.ok) status = sRes.data;
      if (cfgRes.ok) {
        settings = cfgRes.data;
        form = {
          enabled: Boolean(settings.enabled),
          relay_url: settings.relay_url || '',
          agent_name: settings.agent_name || '',
          allow_folder_browse: settings.allow_folder_browse !== false,
          allow_global_settings: Boolean(settings.allow_global_settings),
          confirmation_timeout: Number(settings.confirmation_timeout) || 120,
        };
      }
      if (devRes.ok) devices = Array.isArray(devRes.data?.devices) ? devRes.data.devices : [];
      if (reqRes.ok) {
        pairingRequests = Array.isArray(reqRes.data?.requests) ? reqRes.data.requests : [];
        if (typeof onPairingCountChanged === 'function') onPairingCountChanged(pairingRequests.length);
      }
    } catch {
      feedback = {text: '读取远程访问状态失败', tone: 'error'};
    } finally {
      loading = false;
      render();
    }
  }

  async function saveSettings() {
    if (isRelay || !form || busy) return;
    busy = true;
    feedback = null;
    render();
    try {
      const payload = {
        enabled: Boolean(form.enabled),
        relay_url: String(form.relay_url || '').trim(),
        agent_name: String(form.agent_name || '').trim() || '我的电脑',
        allow_folder_browse: Boolean(form.allow_folder_browse),
        allow_global_settings: Boolean(form.allow_global_settings),
        confirmation_timeout: Number(form.confirmation_timeout) || 120,
      };
      const res = await saveRemoteSettings(net, payload);
      if (res.ok) {
        settings = res.data.settings || payload;
        status = res.data.status || status;
        feedback = {text: '远程访问配置已保存', tone: 'ok'};
        if (typeof onNotify === 'function') onNotify(feedback.text, 'ok');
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

  async function generatePairingQr() {
    if (isRelay || busy) return;
    busy = true;
    feedback = null;
    render();
    try {
      const res = await createRemotePairing(net);
      if (res.ok && res.data?.pairing_url) {
        const ttl = Math.max(10, Number(res.data.expires_in) || 300);
        activeOffer = {
          url: res.data.pairing_url,
          expiresAtMs: Date.now() + ttl * 1000,
        };
        feedback = {text: '已生成一次性配对二维码，请用手机扫码并核对下方 6 位校验码', tone: 'ok'};
      } else {
        feedback = {text: errorMessage(res, '生成配对二维码失败，请先确认已连接中继'), tone: 'error'};
      }
    } catch {
      feedback = {text: '生成配对二维码失败', tone: 'error'};
    } finally {
      busy = false;
      render();
    }
  }

  async function cancelPairingQr() {
    if (isRelay || busy) return;
    busy = true;
    render();
    try {
      await cancelRemotePairing(net);
      activeOffer = null;
      feedback = {text: '已取消当前配对二维码', tone: 'info'};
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
        feedback = {text: accept ? '已确认配对，该设备现可端到端加密访问塔台' : '已拒绝该配对请求', tone: accept ? 'ok' : 'info'};
        if (accept) activeOffer = null;
        await load();
        return;
      }
      feedback = {text: errorMessage(res, '处理配对请求失败'), tone: 'error'};
    } catch {
      feedback = {text: '处理配对请求失败', tone: 'error'};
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
        feedback = {text: `已撤销设备「${name || deviceId}」的访问权限`, tone: 'ok'};
        await load();
        return;
      }
      feedback = {text: errorMessage(res, '撤销设备失败'), tone: 'error'};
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
        activeOffer = null;
        feedback = {text: '已重置本机加密身份密钥，所有旧配对设备均已失效，请重新扫码配对', tone: 'warn'};
        await load();
        return;
      }
      feedback = {text: errorMessage(res, '重置本机身份密钥失败'), tone: 'error'};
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
          el(doc, 'h4', {className: 'cn-card-title', text: '待确认配对请求'}),
          badge(doc, `${pairingRequests.length} 个待处理`, pairingRequests.length ? 'warn' : 'muted'),
        ),
        el(doc, 'button', {
          type: 'button',
          className: 'cn-btn cn-btn-secondary',
          disabled: busy,
          text: '刷新请求',
          on: {click: () => refreshPairingRequests()},
        }),
      ),
    );

    if (!pairingRequests.length) {
      section.append(el(doc, 'p', {className: 'cn-muted', text: '当前没有等待确认的新设备。手机扫描二维码后，此处将弹出 6 位安全校验码。'}));
      return section;
    }

    for (const req of pairingRequests) {
      const code = String(req.verification_code || '------');
      const card = el(
        doc,
        'div',
        {className: 'cn-sas-card', dataset: {attemptId: req.attempt_id}},
        el(
          doc,
          'div',
          {className: 'cn-sas-meta'},
          el(doc, 'strong', {className: 'cn-sas-device', text: req.device_name || '新手机设备'}),
          el(doc, 'span', {className: 'cn-muted', text: `请核对手机屏幕显示的 6 位校验码完全一致后再点击允许（剩余 ${req.expires_in ?? '--'} 秒）`}),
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
            text: '允许配对',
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
      );
      section.append(card);
    }
    return section;
  }

  function renderQrSection() {
    const online = status?.state === 'online';
    const card = el(
      doc,
      'div',
      {className: 'cn-card cn-qr-section', dataset: {section: 'pairing-qr'}},
      el(
        doc,
        'div',
        {className: 'cn-card-head'},
        el(
          doc,
          'div',
          {className: 'cn-card-title-group'},
          el(doc, 'h4', {className: 'cn-card-title', text: '扫码配对手机'}),
          badge(doc, online ? '可生成二维码' : '需先连上中继', online ? 'ok' : 'muted'),
        ),
        el(
          doc,
          'div',
          {className: 'cn-btn-row'},
          el(doc, 'button', {
            type: 'button',
            className: 'cn-btn cn-btn-primary',
            disabled: busy || !online,
            text: activeOffer ? '重新生成配对二维码' : '生成手机配对二维码',
            dataset: {action: 'generate-qr'},
            on: {click: () => generatePairingQr()},
          }),
          activeOffer
            ? el(doc, 'button', {
                type: 'button',
                className: 'cn-btn cn-btn-secondary',
                disabled: busy,
                text: '取消配对',
                dataset: {action: 'cancel-qr'},
                on: {click: () => cancelPairingQr()},
              })
            : null,
        ),
      ),
      el(doc, 'p', {
        className: 'cn-muted',
        text: '二维码完全在本地浏览器离线绘制，一次性密钥不会经过任何第三方服务；手机扫码后需在本页核对 6 位校验码。',
      }),
    );

    if (activeOffer) {
      const remaining = Math.max(0, Math.ceil((activeOffer.expiresAtMs - Date.now()) / 1000));
      let qrBox;
      try {
        qrBox = el(doc, 'div', {className: 'cn-qr-frame'}, createQrSvgElement(doc, activeOffer.url, {className: 'cn-qr-svg'}));
      } catch {
        qrBox = noticeBox(doc, '配对链接较长，请使用下方「复制配对链接」发送到手机打开。', 'warn');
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
              className: 'cn-qr-countdown',
              dataset: {qrCountdown: '1'},
              text: `有效期剩余 ${formatCountdown(remaining)}`,
            }),
            el(doc, 'input', {
              type: 'text',
              className: 'cn-input cn-mono',
              value: activeOffer.url,
              readOnly: true,
              dataset: {field: 'pairing-url'},
            }),
            el(
              doc,
              'div',
              {className: 'cn-btn-row'},
              el(doc, 'button', {
                type: 'button',
                className: 'cn-btn cn-btn-secondary',
                text: '复制配对链接',
                dataset: {action: 'copy-pairing-url'},
                on: {
                  click: async () => {
                    const ok = await copyToClipboard(activeOffer.url, copyText);
                    feedback = {text: ok ? '配对链接已复制到剪贴板' : '复制失败，请手动选中复制', tone: ok ? 'ok' : 'warn'};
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
          el(doc, 'h4', {className: 'cn-card-title', text: '已配对设备'}),
          badge(doc, `${devices.length} 台`, 'neutral'),
        ),
      ),
    );

    if (!devices.length) {
      card.append(el(doc, 'p', {className: 'cn-muted', text: '暂无已配对的远程设备。'}));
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
            text: `配对时间：${formatTimestamp(dev.paired_at)} · 最近活跃：${formatTimestamp(dev.last_seen)}`,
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
                text: '撤销',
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

  function render() {
    if (!root) return;
    clear(root);
    if (feedback) root.append(noticeBox(doc, feedback.text, feedback.tone));

    if (isRelay) {
      root.append(
        noticeBox(doc, '中继开关、生成二维码、设备列表与身份重置仅限电脑端操作；您可作为已配对设备协助确认下方待处理的配对请求。', 'info'),
        renderPendingRequestsSection(),
      );
      return;
    }

    if (loading && !form) {
      root.append(el(doc, 'div', {className: 'cn-loading', text: '正在加载远程访问配置…'}));
      return;
    }

    const stMeta = RELAY_STATE_META[status?.state] || {label: status?.state || '未知', tone: 'neutral'};

    // Pending requests come FIRST when non-empty so users immediately spot the 6-digit SAS code.
    if (pairingRequests.length > 0) {
      root.append(renderPendingRequestsSection());
    }

    // Status & settings card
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
          el(doc, 'h4', {className: 'cn-card-title', text: '远程中继连接'}),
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
                on: {change: (e) => { form.enabled = Boolean(e.target.checked); render(); }},
              }),
              el(doc, 'span', {text: '启用端到端加密远程访问'}),
            ),
            el(
              doc,
              'div',
              {className: 'cn-field'},
              el(doc, 'label', {className: 'cn-field-label', text: '中继服务地址（Relay URL）'}),
              el(doc, 'input', {
                type: 'text',
                className: 'cn-input',
                value: form.relay_url,
                placeholder: '填写您的中继服务地址（支持 TLS 加密 WebSocket）',
                disabled: busy,
                dataset: {field: 'relay-url'},
                on: {input: (e) => { form.relay_url = e.target.value; }},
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
                on: {input: (e) => { form.agent_name = e.target.value; }},
              }),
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
                  on: {change: (e) => { form.allow_folder_browse = Boolean(e.target.checked); }},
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
                  on: {change: (e) => { form.allow_global_settings = Boolean(e.target.checked); }},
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
                text: busy ? '保存中…' : '保存远程设置',
                dataset: {action: 'save-remote-settings'},
                on: {click: () => saveSettings()},
              }),
            ),
          )
        : null,
    );
    root.append(cfgCard);

    root.append(renderQrSection());
    if (pairingRequests.length === 0) {
      root.append(renderPendingRequestsSection());
    }
    root.append(renderDevicesSection());

    // Danger zone: reset computer identity key
    const dangerCard = el(
      doc,
      'div',
      {className: 'cn-card cn-card-danger', dataset: {section: 'reset-identity'}},
      el(doc, 'h4', {className: 'cn-card-title', text: '重置本机加密身份密钥'}),
      el(doc, 'p', {
        className: 'cn-muted',
        text: '重置后本机将生成全新的 Ed25519 身份密钥，所有已配对手机与浏览器的会话将立即作废并需要重新扫码配对。',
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
              text: '确认重置并作废全部已配对设备',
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
      return load();
    },
    refresh() {
      return load();
    },
    destroy() {
      stopTimers();
      root = null;
    },
  };
}
