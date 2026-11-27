// Settings Tab 4: 通知与集成（飞书）(M4-1)
// Supports two modes:
//   1. `shared` (Default): Zero-credential official Tower Feishu bot — users bind their desktop
//      sessions in one step via a 6-digit binding code or Feishu email / open_id confirmation card.
//   2. `custom` (Advanced): Enterprise self-built Feishu bot with local App ID / write-only App Secret.

import {
  bindFeishuTarget,
  fetchFeishuSettings,
  fetchFeishuStatus,
  reconnectFeishu,
  requestFeishuBindCode,
  saveFeishuSettings,
  sendFeishuTestCard,
  testFeishuToken,
  unbindFeishu,
} from './api.js';
import {
  ENDPOINT_DISPLAY_NAMES,
  ENDPOINT_ORDER,
  badge,
  clear,
  copyToClipboard,
  el,
  errorMessage,
  noticeBox,
} from './dom.js';

const CATEGORY_META = [
  {id: 'completion', label: '任务完成通知', hint: '会话回复完成后发送结果摘要与直达链接'},
  {id: 'approval', label: '权限审批卡片', hint: '在飞书内直接点击批准或拒绝待审批命令'},
  {id: 'question', label: '模型提问卡片', hint: '在飞书内直接点选或回复模型的问题'},
  {id: 'error', label: '异常与中断告警', hint: '会话出错、超时或钩子失败时立即提醒'},
];

const CONN_STATE_META = {
  connected: {label: '长连接已建立', tone: 'ok'},
  connecting: {label: '正在建立长连接…', tone: 'info'},
  reconnecting: {label: '长连接重连中…', tone: 'warn'},
  failed: {label: '长连接失败', tone: 'error'},
  idle: {label: '未连接', tone: 'muted'},
  stopped: {label: '已停止', tone: 'muted'},
};

const DEFAULT_GUIDE_STEPS = [
  {step: 1, title: '创建企业自建应用并开启机器人能力', detail: '在飞书开放平台创建企业自建应用，并在「添加应用能力」中添加「机器人」。'},
  {step: 2, title: '开通发消息权限', detail: '在「权限管理」开通 im:message:send_as_bot（或 im:message）。'},
  {step: 3, title: '填写 App ID / App Secret 并验证凭据', detail: '在下方填入凭证并点击「验证凭据并连接」。'},
  {step: 4, title: '启用长连接并配置卡片回调', detail: '长连接建立后，前往飞书后台「事件与回调 → 回调配置」选「使用长连接接收回调」保存，并添加 card.action.trigger（新版）。'},
  {step: 5, title: '发布应用版本', detail: '在「版本管理与发布」创建版本，确保可用范围包含你自己或目标群成员。'},
  {step: 6, title: '设置通知接收者与操作授权', detail: '填写 open_id / 邮箱 / 群聊 chat_id；群聊请同时配置允许操作的 open_id 名单。'},
  {step: 7, title: '发送测试卡片并验证按钮回传', detail: '点击「发送测试卡片」，在飞书内点击卡片按钮确认原地更新。'},
];

function formatSixDigitCode(code) {
  const clean = String(code || '').replace(/\s+/g, '');
  if (clean.length === 6) return `${clean.slice(0, 3)} ${clean.slice(3)}`;
  return clean;
}

export function createFeishuTab({
  net,
  doc,
  isRelay,
  setIntervalFn = globalThis.setInterval,
  clearIntervalFn = globalThis.clearInterval,
  copyText = null,
  onNotify,
}) {
  let root = null;
  let status = null;
  let settings = null;
  let form = null;
  let showGuide = true;
  let loading = false;
  let busy = false;
  let feedback = null;
  let callbackHint = false;
  let bindCode = '';
  let waitingBindConfirm = false;
  let pollTimer = null;

  function stopBindPolling() {
    if (pollTimer !== null && typeof clearIntervalFn === 'function') {
      clearIntervalFn(pollTimer);
    }
    pollTimer = null;
  }

  function syncBindPolling() {
    const shouldPoll = Boolean(
      root
      && form?.mode === 'shared'
      && !status?.shared_bound
      && (bindCode || status?.pending_bind_code || waitingBindConfirm),
    );
    if (!shouldPoll) {
      stopBindPolling();
      return;
    }
    if (pollTimer !== null || typeof setIntervalFn !== 'function') return;
    pollTimer = setIntervalFn(async () => {
      if (!root || busy) return;
      try {
        const stRes = await fetchFeishuStatus(net);
        if (!stRes.ok) return;
        const wasBound = Boolean(status?.shared_bound);
        status = stRes.data;
        if (!wasBound && status?.shared_bound) {
          bindCode = '';
          waitingBindConfirm = false;
          if (form) form.enabled = true;
          stopBindPolling();
          feedback = {text: `已成功绑定飞书账号（${status.shared_open_id || '本人'}），会话通知与审批卡片已就绪！`, tone: 'ok'};
          if (typeof onNotify === 'function') onNotify('已成功绑定官方 Tower 飞书机器人', 'ok');
          render();
        }
      } catch {
        // ignore transient poll errors
      }
    }, 2500);
  }

  function initForm(cfg) {
    const rec = cfg?.recipient || null;
    const allEndpoints = Array.isArray(cfg?.available_endpoints) && cfg.available_endpoints.length
      ? cfg.available_endpoints
      : ENDPOINT_ORDER;
    const selectedEndpoints = Array.isArray(cfg?.endpoints)
      ? new Set(cfg.endpoints)
      : new Set(allEndpoints);
    const inferredMode = cfg?.mode === 'custom' || cfg?.mode === 'shared'
      ? cfg.mode
      : (cfg?.app_id ? 'custom' : 'shared');
    form = {
      enabled: Boolean(cfg?.enabled),
      mode: inferredMode,
      domain: cfg?.domain || 'feishu',
      app_id: cfg?.app_id || '',
      app_secret: '',
      clear_app_secret: false,
      app_secret_set: Boolean(cfg?.app_secret_set),
      recipient_type: rec?.type || 'open_id',
      recipient_id: rec?.id || '',
      shared_target_type: form?.shared_target_type || 'email',
      shared_target_id: form?.shared_target_id || '',
      allowed_operators_text: Array.isArray(cfg?.allowed_operators) ? cfg.allowed_operators.join('\n') : '',
      categories: {
        completion: cfg?.categories?.completion !== false,
        approval: cfg?.categories?.approval !== false,
        question: cfg?.categories?.question !== false,
        error: cfg?.categories?.error !== false,
      },
      filter_all_endpoints: !Array.isArray(cfg?.endpoints),
      selected_endpoints: selectedEndpoints,
      projects_text: Array.isArray(cfg?.projects) ? cfg.projects.join('\n') : '',
    };
  }

  async function load() {
    loading = true;
    render();
    try {
      const [cfgRes, stRes] = await Promise.all([
        fetchFeishuSettings(net),
        fetchFeishuStatus(net),
      ]);
      if (cfgRes.ok) {
        settings = cfgRes.data;
        initForm(settings);
      } else {
        feedback = {text: errorMessage(cfgRes, '无法读取飞书配置'), tone: 'error'};
      }
      if (stRes.ok) {
        status = stRes.data;
        if (status.pending_bind_code && !status.shared_bound) {
          bindCode = status.pending_bind_code;
        }
        if (status.configured && status.connection_state === 'connected') {
          showGuide = false;
        }
      }
    } catch {
      feedback = {text: '读取飞书通道状态失败', tone: 'error'};
    } finally {
      loading = false;
      render();
      syncBindPolling();
    }
  }

  function buildSavePayload({forceEnable = false, adoptDetected = false} = {}) {
    const recId = String(form.recipient_id || '').trim();
    const ops = String(form.allowed_operators_text || '')
      .split(/[\n,]+/)
      .map((s) => s.trim())
      .filter(Boolean);
    const projects = String(form.projects_text || '')
      .split(/\n+/)
      .map((s) => s.trim())
      .filter(Boolean);
    const allEndpoints = Array.isArray(settings?.available_endpoints) && settings.available_endpoints.length
      ? settings.available_endpoints
      : ENDPOINT_ORDER;

    const payload = {
      enabled: forceEnable ? true : Boolean(form.enabled),
      mode: form.mode || 'shared',
      domain: form.domain || 'feishu',
      app_id: String(form.app_id || '').trim(),
      allowed_operators: ops,
      categories: {...form.categories},
      endpoints: form.filter_all_endpoints
        ? null
        : allEndpoints.filter((ep) => form.selected_endpoints.has(ep)),
      projects: projects.length ? projects : null,
    };

    if (form.mode === 'shared') {
      if (status?.shared_bound && status?.shared_open_id) {
        payload.recipient = {type: 'open_id', id: status.shared_open_id};
      }
    } else if (adoptDetected) {
      payload.adopt_detected_open_id = true;
    } else if (recId) {
      payload.recipient = {type: form.recipient_type || 'open_id', id: recId};
    } else {
      payload.recipient = null;
    }

    const secret = String(form.app_secret || '').trim();
    if (form.clear_app_secret) {
      payload.clear_app_secret = true;
    } else if (secret) {
      payload.app_secret = secret;
    }
    return payload;
  }

  async function handleRequestBindCode() {
    if (!form || busy) return;
    busy = true;
    feedback = null;
    render();
    try {
      const res = await requestFeishuBindCode(net);
      if (res.ok && res.data?.code) {
        bindCode = String(res.data.code);
        status = res.data.status || status;
        form.enabled = true;
        form.mode = 'shared';
        const botName = res.data.bot_name || status?.shared_bot_name || 'Tower';
        feedback = {
          text: `已生成 6 位绑定码！请在飞书搜索打开「${botName}」机器人，直接发送下方 6 位数字即可自动绑定。`,
          tone: 'ok',
        };
      } else {
        feedback = {text: errorMessage(res, '生成绑定码失败，请确认网络畅通后重试'), tone: 'error'};
      }
    } catch {
      feedback = {text: '请求飞书绑定码失败', tone: 'error'};
    } finally {
      busy = false;
      render();
      syncBindPolling();
    }
  }

  async function handleSendBindTarget() {
    if (!form || busy) return;
    const targetId = String(form.shared_target_id || '').trim();
    if (!targetId) {
      feedback = {text: '请先填写你的飞书邮箱或个人 open_id', tone: 'warn'};
      render();
      return;
    }
    busy = true;
    feedback = null;
    render();
    try {
      const res = await bindFeishuTarget(net, {
        type: form.shared_target_type || 'email',
        id: targetId,
      });
      if (res.ok && res.data?.ok !== false) {
        waitingBindConfirm = true;
        status = res.data.status || status;
        form.enabled = true;
        form.mode = 'shared';
        feedback = {
          text: '绑定确认卡已发送到你的飞书！请在飞书里点击卡片上的「确认绑定此电脑」完成绑定。',
          tone: 'ok',
        };
      } else {
        feedback = {text: errorMessage(res, '发送绑定确认卡失败'), tone: 'error'};
      }
    } catch {
      feedback = {text: '发送绑定确认卡请求失败', tone: 'error'};
    } finally {
      busy = false;
      render();
      syncBindPolling();
    }
  }

  async function handleSharedUnbind() {
    if (!form || busy) return;
    busy = true;
    feedback = null;
    render();
    try {
      const res = await unbindFeishu(net);
      if (res.ok) {
        bindCode = '';
        waitingBindConfirm = false;
        status = res.data.status || status;
        stopBindPolling();
        feedback = {text: '已解除当前电脑的飞书账号绑定', tone: 'info'};
        if (typeof onNotify === 'function') onNotify('已解除飞书账号绑定', 'info');
      } else {
        feedback = {text: errorMessage(res, '解除飞书绑定失败'), tone: 'error'};
      }
    } catch {
      feedback = {text: '解除飞书绑定请求失败', tone: 'error'};
    } finally {
      busy = false;
      render();
    }
  }

  async function handleVerifyAndConnect() {
    if (!form || busy) return;
    busy = true;
    feedback = null;
    callbackHint = false;
    render();
    try {
      const secret = String(form.app_secret || '').trim();
      const testPayload = {
        domain: form.domain || 'feishu',
        app_id: String(form.app_id || '').trim(),
      };
      if (secret) testPayload.app_secret = secret;

      const testRes = await testFeishuToken(net, testPayload);
      if (!testRes.ok || testRes.data?.ok === false) {
        feedback = {text: errorMessage(testRes, '飞书凭据校验失败，请检查 App ID 与 App Secret'), tone: 'error'};
        return;
      }

      form.mode = 'custom';
      const savePayload = buildSavePayload({forceEnable: true});
      const saveRes = await saveFeishuSettings(net, savePayload);
      if (saveRes.ok) {
        settings = saveRes.data.settings || settings;
        status = saveRes.data.status || status;
        initForm(settings);
        callbackHint = true;
        feedback = {
          text: '凭据验证通过！长连接已建立，现在请去飞书后台保存「使用长连接接收回调」并添加 card.action.trigger。',
          tone: 'ok',
        };
        if (typeof onNotify === 'function') onNotify('飞书凭据已验证并建立长连接', 'ok');
      } else {
        feedback = {text: errorMessage(saveRes, '凭据验证通过，但启用长连接时保存失败'), tone: 'warn'};
      }
    } catch {
      feedback = {text: '验证飞书凭据请求失败', tone: 'error'};
    } finally {
      busy = false;
      render();
    }
  }

  async function handleSave({adoptDetected = false} = {}) {
    if (!form || busy) return;
    busy = true;
    feedback = null;
    render();
    try {
      const payload = buildSavePayload({adoptDetected});
      const res = await saveFeishuSettings(net, payload);
      if (res.ok) {
        settings = res.data.settings || settings;
        status = res.data.status || status;
        initForm(settings);
        feedback = {
          text: adoptDetected ? '已采用捕获的飞书 open_id 并加入允许操作名单' : '飞书通知设置已保存',
          tone: 'ok',
        };
        if (typeof onNotify === 'function') onNotify(feedback.text, 'ok');
      } else {
        feedback = {text: errorMessage(res, '保存飞书配置失败'), tone: 'error'};
      }
    } catch {
      feedback = {text: '保存飞书配置失败', tone: 'error'};
    } finally {
      busy = false;
      render();
      syncBindPolling();
    }
  }

  async function handleSendTestCard() {
    if (!form || busy) return;
    busy = true;
    feedback = null;
    render();
    try {
      let payload = {};
      if (form.mode === 'custom') {
        const recId = String(form.recipient_id || '').trim();
        payload = recId ? {recipient: {type: form.recipient_type || 'open_id', id: recId}} : {};
      }
      const res = await sendFeishuTestCard(net, payload);
      if (res.ok && res.data?.ok !== false) {
        feedback = {text: '测试卡片已发送到你的飞书，请在飞书中点击卡片按钮验证双向回传。', tone: 'ok'};
        const stRes = await fetchFeishuStatus(net);
        if (stRes.ok) status = stRes.data;
      } else {
        feedback = {text: errorMessage(res, '发送测试卡片失败'), tone: 'error'};
      }
    } catch {
      feedback = {text: '发送测试卡片请求失败', tone: 'error'};
    } finally {
      busy = false;
      render();
    }
  }

  async function handleReconnect() {
    if (busy) return;
    busy = true;
    feedback = null;
    render();
    try {
      const res = await reconnectFeishu(net);
      if (res.ok) {
        status = res.data.status || status;
        feedback = {text: '已触发飞书长连接重连', tone: 'ok'};
      } else {
        feedback = {text: errorMessage(res, '飞书重连失败'), tone: 'error'};
      }
    } catch {
      feedback = {text: '飞书重连请求失败', tone: 'error'};
    } finally {
      busy = false;
      render();
    }
  }

  function renderModeSwitch() {
    return el(
      doc,
      'div',
      {className: 'cn-card', dataset: {section: 'feishu-mode'}},
      el(
        doc,
        'div',
        {className: 'cn-card-head'},
        el(
          doc,
          'div',
          {className: 'cn-card-title-group'},
          el(doc, 'h4', {className: 'cn-card-title', text: '飞书接入方式'}),
          badge(doc, form.mode === 'shared' ? '零配置绑定' : '自建应用', 'info'),
        ),
        el(
          doc,
          'div',
          {className: 'cn-segmented'},
          el(doc, 'button', {
            type: 'button',
            className: `cn-seg-btn${form.mode === 'shared' ? ' active' : ''}`,
            disabled: busy,
            text: '官方 Tower 机器人（推荐）',
            dataset: {feishuMode: 'shared'},
            on: {
              click: () => {
                form.mode = 'shared';
                feedback = null;
                render();
                syncBindPolling();
              },
            },
          }),
          el(doc, 'button', {
            type: 'button',
            className: `cn-seg-btn${form.mode === 'custom' ? ' active' : ''}`,
            disabled: busy,
            text: '高级：企业自建机器人',
            dataset: {feishuMode: 'custom'},
            on: {
              click: () => {
                form.mode = 'custom';
                stopBindPolling();
                feedback = null;
                render();
              },
            },
          }),
        ),
      ),
      el(doc, 'p', {
        className: 'cn-muted',
        text: form.mode === 'shared'
          ? '无需创建飞书应用或配置任何密钥：直接通过 6 位绑定码或飞书邮箱，把本机的会话完成通知与权限审批卡片绑定到你的飞书账号。'
          : '适用于其他外部企业租户：使用你所在企业自建的飞书机器人 App ID 与 App Secret 直连推送。',
      }),
    );
  }

  function renderSharedBindCard(connMeta) {
    const botName = status?.shared_bot_name || 'Tower';
    const isBound = Boolean(status?.shared_bound);
    const activeCode = !isBound ? (bindCode || status?.pending_bind_code || '') : '';
    const formattedCode = formatSixDigitCode(activeCode);

    const targetSelect = el(
      doc,
      'select',
      {
        className: 'cn-select',
        disabled: busy,
        dataset: {field: 'feishu-shared-target-type'},
        on: {change: (e) => { form.shared_target_type = e.target.value; render(); }},
      },
      el(doc, 'option', {value: 'email', text: '飞书邮箱'}),
      el(doc, 'option', {value: 'open_id', text: '个人 open_id'}),
    );
    targetSelect.value = form.shared_target_type || 'email';

    return el(
      doc,
      'div',
      {className: 'cn-card', dataset: {section: 'feishu-shared-bind'}},
      el(
        doc,
        'div',
        {className: 'cn-card-head'},
        el(
          doc,
          'div',
          {className: 'cn-card-title-group'},
          el(doc, 'h4', {className: 'cn-card-title', text: `绑定 ${botName} 飞书机器人`}),
          isBound
            ? badge(doc, `已绑定 · ${status.shared_open_id || '本人'}`, 'ok')
            : badge(doc, '尚未绑定', 'muted'),
          form.enabled ? badge(doc, connMeta.label, connMeta.tone) : null,
        ),
        el(
          doc,
          'div',
          {className: 'cn-btn-row'},
          isBound
            ? el(doc, 'button', {
                type: 'button',
                className: 'cn-btn cn-btn-secondary',
                disabled: busy,
                text: '发送测试卡片',
                dataset: {action: 'feishu-test-card'},
                on: {click: () => handleSendTestCard()},
              })
            : null,
          isBound
            ? el(doc, 'button', {
                type: 'button',
                className: 'cn-btn cn-btn-danger-ghost',
                disabled: busy,
                text: '解除绑定',
                dataset: {action: 'feishu-unbind'},
                on: {click: () => handleSharedUnbind()},
              })
            : null,
          form.enabled
            ? el(doc, 'button', {
                type: 'button',
                className: 'cn-btn cn-btn-secondary',
                disabled: busy,
                text: '重连通道',
                dataset: {action: 'reconnect-feishu'},
                on: {click: () => handleReconnect()},
              })
            : null,
        ),
      ),
      status?.last_error ? noticeBox(doc, status.last_error, 'error') : null,
      el(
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
            dataset: {field: 'feishu-enabled'},
            on: {change: (e) => { form.enabled = Boolean(e.target.checked); render(); }},
          }),
          el(doc, 'span', {text: '启用飞书通知与卡片双向操作（生成绑定码或发送确认卡时自动开启）'}),
        ),
        el(
          doc,
          'div',
          {className: 'cn-bind-code-box'},
          el(
            doc,
            'div',
            {className: 'cn-card-head'},
            el(
              doc,
              'div',
              {className: 'cn-sas-meta'},
              el(doc, 'strong', {text: isBound ? '重新绑定其他飞书账号（6 位绑定码）' : '方式一：飞书发送 6 位绑定码（最快）'}),
              el(doc, 'span', {
                className: 'cn-muted',
                text: `点击生成绑定码后，在飞书搜索打开「${botName}」机器人，直接把 6 位数字发给它即可完成绑定。`,
              }),
            ),
            el(doc, 'button', {
              type: 'button',
              className: 'cn-btn cn-btn-primary',
              disabled: busy,
              text: busy ? '生成中…' : activeCode ? '重新生成绑定码' : '生成 6 位绑定码',
              dataset: {action: 'feishu-bind-code'},
              on: {click: () => handleRequestBindCode()},
            }),
          ),
          activeCode
            ? el(
                doc,
                'div',
                {className: 'cn-form-grid'},
                el(doc, 'div', {
                  className: 'cn-bind-code',
                  dataset: {bindCode: activeCode},
                  text: formattedCode,
                }),
                el(
                  doc,
                  'div',
                  {className: 'cn-btn-row'},
                  el(doc, 'button', {
                    type: 'button',
                    className: 'cn-btn cn-btn-secondary',
                    text: '复制 6 位绑定码',
                    dataset: {action: 'copy-feishu-bind-code'},
                    on: {
                      click: async () => {
                        const ok = await copyToClipboard(activeCode, copyText);
                        feedback = {
                          text: ok ? `已复制绑定码 ${activeCode}，请前往飞书发送给「${botName}」机器人` : '复制失败，请手动输入上方 6 位数字',
                          tone: ok ? 'ok' : 'warn',
                        };
                        render();
                      },
                    },
                  }),
                  el(doc, 'span', {className: 'cn-muted', text: '有效期 10 分钟 · 飞书发送后本页自动变为已绑定'}),
                ),
              )
            : null,
        ),
        el(
          doc,
          'div',
          {className: 'cn-field'},
          el(doc, 'label', {className: 'cn-field-label', text: '方式二：填写飞书邮箱或个人 open_id 收确认卡一键绑定'}),
          el(
            doc,
            'div',
            {className: 'cn-field-row'},
            targetSelect,
            el(doc, 'input', {
              type: 'text',
              className: 'cn-input cn-mono cn-field-grow',
              value: form.shared_target_id,
              placeholder: form.shared_target_type === 'open_id' ? 'ou_xxxxxxxxxxxxxxxx' : 'name@company.com',
              disabled: busy,
              dataset: {field: 'feishu-shared-target-id'},
              on: {input: (e) => { form.shared_target_id = e.target.value; }},
            }),
            el(doc, 'button', {
              type: 'button',
              className: 'cn-btn cn-btn-secondary',
              disabled: busy,
              text: '发送绑定确认卡',
              dataset: {action: 'feishu-bind-target'},
              on: {click: () => handleSendBindTarget()},
            }),
          ),
        ),
      ),
    );
  }

  function renderGuideCard() {
    const steps = Array.isArray(status?.setup_steps) && status.setup_steps.length
      ? status.setup_steps
      : DEFAULT_GUIDE_STEPS;
    const consoleUrl = status?.console_url || (form?.domain === 'lark' ? 'https://open.larksuite.com/app' : 'https://open.feishu.cn/app');

    const card = el(
      doc,
      'div',
      {className: 'cn-card cn-guide-card', dataset: {section: 'feishu-guide'}},
      el(
        doc,
        'div',
        {className: 'cn-card-head'},
        el(
          doc,
          'div',
          {className: 'cn-card-title-group'},
          el(doc, 'h4', {className: 'cn-card-title', text: '飞书应用接入分步引导'}),
          el(doc, 'a', {
            className: 'cn-link',
            href: consoleUrl,
            target: '_blank',
            rel: 'noopener noreferrer',
            text: '打开开放平台控制台 ↗',
          }),
        ),
        el(doc, 'button', {
          type: 'button',
          className: 'cn-btn cn-btn-secondary',
          text: showGuide ? '收起引导' : '展开引导',
          on: {click: () => { showGuide = !showGuide; render(); }},
        }),
      ),
    );

    if (showGuide) {
      const list = el(doc, 'ol', {className: 'cn-step-list'});
      for (const s of steps) {
        list.append(
          el(
            doc,
            'li',
            {className: `cn-step-item${s.done ? ' done' : ''}`},
            el(
              doc,
              'div',
              {className: 'cn-step-title-row'},
              el(doc, 'strong', {text: `${s.step}. ${s.title}`}),
              s.done ? badge(doc, '已完成', 'ok') : null,
            ),
            el(doc, 'div', {className: 'cn-muted', text: s.detail || ''}),
          ),
        );
      }
      card.append(list);
    }
    return card;
  }

  function renderCustomCards(connMeta) {
    const nodes = [renderGuideCard()];

    if (callbackHint) {
      nodes.push(noticeBox(
        doc,
        '长连接已建立，现在请去飞书后台保存「使用长连接接收回调」并添加 card.action.trigger（新版），随后在下方发送测试卡片确认回调。',
        'ok',
      ));
    }

    const domainSelect = el(
      doc,
      'select',
      {
        className: 'cn-select',
        disabled: busy,
        dataset: {field: 'feishu-domain'},
        on: {change: (e) => { form.domain = e.target.value; render(); }},
      },
      el(doc, 'option', {value: 'feishu', text: '飞书（中国大陆 open.feishu.cn）'}),
      el(doc, 'option', {value: 'lark', text: 'Lark（国际版 open.larksuite.com）'}),
    );
    domainSelect.value = form.domain;

    const credsCard = el(
      doc,
      'div',
      {className: 'cn-card', dataset: {section: 'feishu-credentials'}},
      el(
        doc,
        'div',
        {className: 'cn-card-head'},
        el(
          doc,
          'div',
          {className: 'cn-card-title-group'},
          el(doc, 'h4', {className: 'cn-card-title', text: '应用凭据与长连接'}),
          badge(doc, form.enabled ? '已启用' : '未启用', form.enabled ? 'ok' : 'muted'),
          badge(doc, connMeta.label, connMeta.tone),
          form.app_secret_set ? badge(doc, 'Secret 已设置', 'ok') : badge(doc, 'Secret 未设置', 'muted'),
        ),
        el(
          doc,
          'div',
          {className: 'cn-btn-row'},
          el(doc, 'button', {
            type: 'button',
            className: 'cn-btn cn-btn-secondary',
            disabled: busy || !form.enabled,
            text: '重连长连接',
            dataset: {action: 'reconnect-feishu'},
            on: {click: () => handleReconnect()},
          }),
        ),
      ),
      status?.last_error ? noticeBox(doc, status.last_error, 'error') : null,
      el(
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
            dataset: {field: 'feishu-enabled'},
            on: {change: (e) => { form.enabled = Boolean(e.target.checked); render(); }},
          }),
          el(doc, 'span', {text: '启用飞书直接通知与卡片双向操作'}),
        ),
        el(
          doc,
          'div',
          {className: 'cn-field'},
          el(doc, 'label', {className: 'cn-field-label', text: '开放平台域名'}),
          domainSelect,
        ),
        el(
          doc,
          'div',
          {className: 'cn-field'},
          el(doc, 'label', {className: 'cn-field-label', text: 'App ID'}),
          el(doc, 'input', {
            type: 'text',
            className: 'cn-input cn-mono',
            value: form.app_id,
            placeholder: 'cli_xxxxxxxxxxxxxxxx',
            disabled: busy,
            dataset: {field: 'feishu-app-id'},
            on: {input: (e) => { form.app_id = e.target.value; }},
          }),
        ),
        el(
          doc,
          'div',
          {className: 'cn-field'},
          el(doc, 'label', {
            className: 'cn-field-label',
            text: form.app_secret_set ? 'App Secret（已安全存储，仅在需要更换时填写）' : 'App Secret（只写存储，绝不回显）',
          }),
          el(doc, 'input', {
            type: 'password',
            className: 'cn-input cn-mono',
            value: form.app_secret,
            placeholder: form.app_secret_set ? '已设置 · 留空保持不变' : '粘贴应用 App Secret',
            disabled: busy || form.clear_app_secret,
            dataset: {field: 'feishu-app-secret'},
            on: {input: (e) => { form.app_secret = e.target.value; }},
          }),
          form.app_secret_set
            ? el(
                doc,
                'label',
                {className: 'cn-check-row'},
                el(doc, 'input', {
                  type: 'checkbox',
                  checked: form.clear_app_secret,
                  disabled: busy,
                  dataset: {field: 'feishu-clear-secret'},
                  on: {change: (e) => { form.clear_app_secret = Boolean(e.target.checked); render(); }},
                }),
                el(doc, 'span', {text: '保存时清除已存储的 App Secret'}),
              )
            : null,
        ),
        el(
          doc,
          'div',
          {className: 'cn-btn-row'},
          el(doc, 'button', {
            type: 'button',
            className: 'cn-btn cn-btn-primary',
            disabled: busy,
            text: busy ? '验证中…' : '验证凭据并连接',
            dataset: {action: 'feishu-test-token'},
            on: {click: () => handleVerifyAndConnect()},
          }),
        ),
      ),
    );
    nodes.push(credsCard);

    const recTypeSelect = el(
      doc,
      'select',
      {
        className: 'cn-select',
        disabled: busy,
        dataset: {field: 'feishu-recipient-type'},
        on: {change: (e) => { form.recipient_type = e.target.value; render(); }},
      },
      el(doc, 'option', {value: 'open_id', text: '个人 open_id（推荐，ou_ 开头）'}),
      el(doc, 'option', {value: 'email', text: '企业邮箱（发确认卡自动捕获 open_id）'}),
      el(doc, 'option', {value: 'chat_id', text: '群聊 chat_id（oc_ 开头）'}),
    );
    recTypeSelect.value = form.recipient_type;

    const recipientCard = el(
      doc,
      'div',
      {className: 'cn-card', dataset: {section: 'feishu-recipient'}},
      el(
        doc,
        'div',
        {className: 'cn-card-head'},
        el(doc, 'h4', {className: 'cn-card-title', text: '接收者与操作授权'}),
        el(doc, 'button', {
          type: 'button',
          className: 'cn-btn cn-btn-secondary',
          disabled: busy,
          text: '发送测试卡片',
          dataset: {action: 'feishu-test-card'},
          on: {click: () => handleSendTestCard()},
        }),
      ),
      status?.detected_open_id
        ? noticeBox(
            doc,
            `已从测试卡片回调中捕获到你的 open_id：${status.detected_open_id}`,
            'ok',
            [
              el(doc, 'button', {
                type: 'button',
                className: 'cn-btn cn-btn-primary',
                disabled: busy,
                text: '一键采用此 open_id',
                dataset: {action: 'adopt-detected-open-id'},
                on: {click: () => handleSave({adoptDetected: true})},
              }),
            ],
          )
        : null,
      el(
        doc,
        'div',
        {className: 'cn-form-grid'},
        el(
          doc,
          'div',
          {className: 'cn-field-row'},
          el(
            doc,
            'div',
            {className: 'cn-field'},
            el(doc, 'label', {className: 'cn-field-label', text: '接收者类型'}),
            recTypeSelect,
          ),
          el(
            doc,
            'div',
            {className: 'cn-field cn-field-grow'},
            el(doc, 'label', {className: 'cn-field-label', text: '接收者标识'}),
            el(doc, 'input', {
              type: 'text',
              className: 'cn-input cn-mono',
              value: form.recipient_id,
              placeholder: form.recipient_type === 'email' ? 'name@company.com' : form.recipient_type === 'chat_id' ? 'oc_xxxxxxxxxxxxxxxx' : 'ou_xxxxxxxxxxxxxxxx',
              disabled: busy,
              dataset: {field: 'feishu-recipient-id'},
              on: {input: (e) => { form.recipient_id = e.target.value; }},
            }),
          ),
        ),
        el(
          doc,
          'div',
          {className: 'cn-field'},
          el(doc, 'label', {className: 'cn-field-label', text: '允许操作审批/答题卡片的成员 open_id（每行一个）'}),
          el(doc, 'textarea', {
            className: 'cn-textarea cn-mono',
            rows: 3,
            value: form.allowed_operators_text,
            placeholder: 'ou_xxxxxxxxxxxxxxxx（发往群聊时必填；发往个人 open_id 留空默认仅本人可操作）',
            disabled: busy,
            dataset: {field: 'feishu-allowed-operators'},
            on: {input: (e) => { form.allowed_operators_text = e.target.value; }},
          }),
        ),
      ),
    );
    nodes.push(recipientCard);
    return nodes;
  }

  function render() {
    if (!root) return;
    clear(root);

    if (feedback) root.append(noticeBox(doc, feedback.text, feedback.tone));

    if (loading && !form) {
      root.append(el(doc, 'div', {className: 'cn-loading', text: '正在加载飞书通知配置…'}));
      return;
    }
    if (!form) {
      root.append(el(doc, 'div', {className: 'cn-loading', text: '正在初始化飞书通知配置…'}));
      return;
    }

    const connMeta = CONN_STATE_META[status?.connection_state] || {label: status?.connection_state || '未连接', tone: 'muted'};
    root.append(renderModeSwitch());

    if (form.mode === 'shared') {
      root.append(renderSharedBindCard(connMeta));
    } else {
      for (const node of renderCustomCards(connMeta)) {
        root.append(node);
      }
    }

    // Categories & endpoint/project filters (shared across both modes)
    const catList = el(doc, 'div', {className: 'cn-check-grid'});
    for (const cat of CATEGORY_META) {
      catList.append(
        el(
          doc,
          'label',
          {className: 'cn-check-card'},
          el(doc, 'input', {
            type: 'checkbox',
            checked: Boolean(form.categories[cat.id]),
            disabled: busy,
            dataset: {feishuCategory: cat.id},
            on: {change: (e) => { form.categories[cat.id] = Boolean(e.target.checked); }},
          }),
          el(
            doc,
            'div',
            {},
            el(doc, 'strong', {text: cat.label}),
            el(doc, 'div', {className: 'cn-muted', text: cat.hint}),
          ),
        ),
      );
    }

    const allEndpoints = Array.isArray(settings?.available_endpoints) && settings.available_endpoints.length
      ? settings.available_endpoints
      : ENDPOINT_ORDER;

    const epPills = el(doc, 'div', {className: 'cn-pill-checks'});
    if (!form.filter_all_endpoints) {
      for (const ep of allEndpoints) {
        epPills.append(
          el(
            doc,
            'label',
            {className: 'cn-pill-check'},
            el(doc, 'input', {
              type: 'checkbox',
              checked: form.selected_endpoints.has(ep),
              disabled: busy,
              dataset: {feishuEndpoint: ep},
              on: {
                change: (e) => {
                  if (e.target.checked) form.selected_endpoints.add(ep);
                  else form.selected_endpoints.delete(ep);
                },
              },
            }),
            el(doc, 'span', {text: ENDPOINT_DISPLAY_NAMES[ep] || ep}),
          ),
        );
      }
    }

    const filterCard = el(
      doc,
      'div',
      {className: 'cn-card', dataset: {section: 'feishu-filters'}},
      el(doc, 'h4', {className: 'cn-card-title', text: '通知事件与过滤规则'}),
      catList,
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
            checked: form.filter_all_endpoints,
            disabled: busy,
            dataset: {field: 'feishu-all-endpoints'},
            on: {change: (e) => { form.filter_all_endpoints = Boolean(e.target.checked); render(); }},
          }),
          el(doc, 'span', {text: '通知全部七个宿主端（取消勾选可按端筛选）'}),
        ),
        !form.filter_all_endpoints ? epPills : null,
      ),
      el(
        doc,
        'div',
        {className: 'cn-field'},
        el(doc, 'label', {className: 'cn-field-label', text: '按项目过滤（每行一个项目名或目录路径，留空表示全部项目）'}),
        el(doc, 'textarea', {
          className: 'cn-textarea cn-mono',
          rows: 2,
          value: form.projects_text,
          placeholder: '例如：Tower 或 /Users/you/Projects/my-app',
          disabled: busy,
          dataset: {field: 'feishu-projects'},
          on: {input: (e) => { form.projects_text = e.target.value; }},
        }),
      ),
      el(
        doc,
        'div',
        {className: 'cn-footer-actions'},
        el(doc, 'button', {
          type: 'button',
          className: 'cn-btn cn-btn-primary',
          disabled: busy,
          text: busy ? '保存中…' : '保存飞书配置',
          dataset: {action: 'save-feishu-settings'},
          on: {click: () => handleSave()},
        }),
      ),
    );
    root.append(filterCard);
  }

  return {
    mount(container) {
      root = container;
      render();
      return load();
    },
    refresh() {
      return load();
    },
    destroy() {
      stopBindPolling();
      root = null;
    },
  };
}
