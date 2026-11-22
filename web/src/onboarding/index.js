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
  saveAppPrefs,
  saveFeishuSettings,
  savePermissionsSettings,
  saveRemoteSettings,
  testFeishuToken,
  uninstallHostHooks,
} from '../settings/api.js';
import {
  ENDPOINT_DISPLAY_NAMES,
  ENDPOINT_ORDER,
  HOST_DISPLAY_NAMES,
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
  let hostResults = {};
  let permsSnapshot = null;
  let permsDraft = null;
  let remoteUrl = '';
  let remoteStatus = null;
  let pairingUrl = '';
  let pairingRequests = [];
  let feishuDomain = 'feishu';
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

  async function loadStepData(targetStep) {
    feedback = null;
    if (targetStep === 2 || targetStep === 3) {
      if (!health) {
        busy = true;
        render();
        try {
          const res = await fetchAdminHealth(net, {probe: true, refresh: true});
          if (res.ok) {
            health = res.data;
            selectedHosts = new Set();
            for (const h of HOST_ORDER) {
              const info = health.hosts?.[h];
              if (info?.installed && !info?.hooks?.configured) {
                selectedHosts.add(h);
              }
            }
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
        if (cfgRes.ok && cfgRes.data?.relay_url) remoteUrl = cfgRes.data.relay_url;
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

  function goToStep(nextStep) {
    step = Math.max(1, Math.min(6, nextStep));
    render();
    return loadStepData(step);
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
    const targets = HOST_ORDER.filter((h) => selectedHosts.has(h));
    if (!targets.length) {
      feedback = {text: '请至少勾选一个要接入的宿主，或直接点击「下一步」稍后再装', tone: 'info'};
      render();
      return;
    }
    busy = true;
    feedback = null;
    render();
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
      const hRes = await fetchAdminHealth(net, {probe: true, refresh: true});
      if (hRes.ok) health = hRes.data;
      feedback = {
        text: okCount === targets.length
          ? `已完成 ${okCount} 个宿主的插件与钩子安装`
          : `完成 ${okCount}/${targets.length} 个宿主安装，请查看下方失败说明`,
        tone: okCount === targets.length ? 'ok' : 'warn',
      };
    } finally {
      busy = false;
      render();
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
    busy = true;
    feedback = null;
    render();
    try {
      const trimmed = remoteUrl.trim();
      if (trimmed) {
        const cfgRes = await saveRemoteSettings(net, {enabled: true, relay_url: trimmed});
        if (!cfgRes.ok) {
          feedback = {text: errorMessage(cfgRes, '启用远程中继失败'), tone: 'error'};
          return;
        }
        remoteStatus = cfgRes.data.status || remoteStatus;
      }
      const pairRes = await createRemotePairing(net);
      if (pairRes.ok && pairRes.data?.pairing_url) {
        pairingUrl = pairRes.data.pairing_url;
        feedback = {text: '已生成手机配对二维码，扫码后点击下方「刷新配对请求」核对 6 位校验码', tone: 'ok'};
      } else {
        feedback = {text: errorMessage(pairRes, '中继尚未就绪，可先跳过此步稍后在「设置 → 远程访问与设备」完成配对'), tone: 'warn'};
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
      const res = await saveAppPrefs(net, {
        auto_open_at_login: Boolean(autoOpenAtLogin),
        onboarding_completed: true,
        onboarding_dismissed: false,
      });
      if (!res.ok) {
        feedback = {text: errorMessage(res, '保存引导完成状态失败'), tone: 'error'};
        return;
      }
      hooks.onNotify?.('首次配置已完成，欢迎使用塔台！', 'ok');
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
      el(doc, 'h3', {className: 'cn-section-title', text: '欢迎使用塔台（Tatai）'}),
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
          el(doc, 'li', {text: '读取范围透明：仅读取本机已安装宿主的会话目录（~/.codex、~/.claude、~/.gemini、TRAE 工作区记录），以及塔台自有数据目录 ~/.codex/session-board-ui。'}),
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
    const rows = el(doc, 'div', {className: 'cn-list'});
    for (const h of HOST_ORDER) {
      const info = health?.hosts?.[h] || {host: h, display_name: HOST_DISPLAY_NAMES[h], installed: false, hooks: {}};
      const configured = Boolean(info.hooks?.configured);
      const resNote = hostResults[h];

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
                checked: configured || selectedHosts.has(h),
                disabled: busy || configured || translocated,
                dataset: {onboardHostCheck: h},
                on: {
                  change: (e) => {
                    if (e.target.checked) selectedHosts.add(h);
                    else selectedHosts.delete(h);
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
          resNote ? el(doc, 'div', {className: resNote.ok ? 'cn-ok-text' : 'cn-error-text', text: resNote.message}) : null,
        ),
      );
    }

    return el(
      doc,
      'div',
      {className: 'cn-onboard-step', dataset: {step: '3'}},
      el(doc, 'h3', {className: 'cn-section-title', text: '第 3 步：一键安装插件与观测钩子'}),
      el(doc, 'p', {className: 'cn-muted', text: '每一项插件均仅由塔台管理，随时可单独卸载且不破坏宿主原有配置。'}),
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
          el(doc, 'button', {
            type: 'button',
            className: 'cn-btn cn-btn-primary',
            disabled: busy || translocated,
            text: busy ? '安装中…' : '一键安装所选宿主',
            dataset: {onboardAction: 'install-selected'},
            on: {click: () => installSelectedHosts()},
          }),
          el(doc, 'button', {
            type: 'button',
            className: 'cn-btn cn-btn-secondary',
            disabled: busy,
            text: '下一步：权限档位 →',
            dataset: {onboardAction: 'next'},
            on: {click: () => goToStep(4)},
          }),
        ),
      ),
    );
  }

  function renderStep4() {
    if (!permsSnapshot || !permsDraft) {
      return el(doc, 'div', {className: 'cn-loading', text: '正在加载七端权限配置…'});
    }
    const hasTurbo = Object.values(permsDraft.tiers).includes('turbo');

    const tbody = el(doc, 'tbody');
    for (const ep of ENDPOINT_ORDER) {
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
      el(doc, 'h3', {className: 'cn-section-title', text: '第 4 步：按端选择权限档位'}),
      el(doc, 'p', {
        className: 'cn-muted',
        text: '默认采用安全推荐值（每次询问 / 沿用宿主设置），绝不会预选「完全免授权」。您可按需单独调整。',
      }),
      el(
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
              for (const ep of ENDPOINT_ORDER) {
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
              for (const ep of ENDPOINT_ORDER) {
                const info = permsSnapshot.endpoints?.[ep];
                if (!info?.readonly && info?.allowed_tiers?.includes('auto_edit')) permsDraft.tiers[ep] = 'auto_edit';
              }
              render();
            },
          },
        }),
      ),
      hasTurbo
        ? noticeBox(doc, '风险提示：您已为部分端选择了「完全免授权（Turbo）」，执行文件改动与命令将不再弹窗确认，请确认工作区安全。', 'warn')
        : null,
      el(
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
    if (pairingUrl) {
      try {
        qrNode = el(
          doc,
          'div',
          {className: 'cn-qr-body'},
          el(doc, 'div', {className: 'cn-qr-frame'}, createQrSvgElement(doc, pairingUrl, {className: 'cn-qr-svg'})),
          el(
            doc,
            'div',
            {className: 'cn-qr-info'},
            el(doc, 'input', {type: 'text', className: 'cn-input cn-mono', value: pairingUrl, readOnly: true}),
            el(doc, 'button', {
              type: 'button',
              className: 'cn-btn cn-btn-secondary',
              text: '复制配对链接',
              on: {
                click: async () => {
                  const ok = await copyToClipboard(pairingUrl, copyText);
                  feedback = {text: ok ? '已复制配对链接' : '复制失败', tone: ok ? 'ok' : 'warn'};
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

    const reqNodes = pairingRequests.map((req) => el(
      doc,
      'div',
      {className: 'cn-sas-card'},
      el(doc, 'strong', {text: `${req.device_name || '新设备'} · 校验码 ${req.verification_code || '------'}`}),
      el(
        doc,
        'div',
        {className: 'cn-btn-row'},
        el(doc, 'button', {
          type: 'button',
          className: 'cn-btn cn-btn-primary',
          disabled: busy,
          text: '允许配对',
          on: {
            click: async () => {
              await confirmPairingRequest(net, req.attempt_id);
              const r = await fetchPairingRequests(net);
              if (r.ok) pairingRequests = r.data?.requests || [];
              render();
            },
          },
        }),
        el(doc, 'button', {
          type: 'button',
          className: 'cn-btn cn-btn-danger-ghost',
          disabled: busy,
          text: '拒绝',
          on: {
            click: async () => {
              await rejectPairingRequest(net, req.attempt_id);
              const r = await fetchPairingRequests(net);
              if (r.ok) pairingRequests = r.data?.requests || [];
              render();
            },
          },
        }),
      ),
    ));

    return el(
      doc,
      'div',
      {className: 'cn-onboard-step', dataset: {step: '5'}},
      el(doc, 'h3', {className: 'cn-section-title', text: '第 5 步：手机扫码配对与飞书通知（可选）'}),
      el(doc, 'p', {className: 'cn-muted', text: '这两项均可跳过，之后随时可在「设置」面板中开启。'}),
      el(
        doc,
        'div',
        {className: 'cn-card'},
        el(doc, 'h4', {className: 'cn-card-title', text: '手机远程配对（端到端加密）'}),
        el(
          doc,
          'div',
          {className: 'cn-inline-field'},
          el(doc, 'input', {
            type: 'text',
            className: 'cn-input',
            value: remoteUrl,
            placeholder: '填写中继服务地址（留空跳过）',
            disabled: busy,
            dataset: {field: 'onboard-relay-url'},
            on: {input: (e) => { remoteUrl = e.target.value; }},
          }),
          el(doc, 'button', {
            type: 'button',
            className: 'cn-btn cn-btn-secondary',
            disabled: busy,
            text: '连接并生成二维码',
            dataset: {onboardAction: 'generate-qr'},
            on: {click: () => setupRemoteQuickQr()},
          }),
        ),
        qrNode,
        ...reqNodes,
      ),
      el(
        doc,
        'div',
        {className: 'cn-card'},
        el(
          doc,
          'div',
          {className: 'cn-card-head'},
          el(doc, 'h4', {className: 'cn-card-title', text: '飞书卡片通知（可选）'}),
          feishuVerified ? badge(doc, '凭据已验证', 'ok') : null,
        ),
        el(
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
    return el(
      doc,
      'div',
      {className: 'cn-onboard-step', dataset: {step: '6'}},
      el(doc, 'h3', {className: 'cn-section-title', text: '第 6 步：登录自启与完成'}),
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
          el(doc, 'strong', {text: '登录 macOS 时自动打开塔台（推荐）'}),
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
          el(doc, 'h2', {className: 'cn-modal-title', text: '塔台初次配置引导'}),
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
