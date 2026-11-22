// Settings Tab 4: 通知与集成（飞书）(M4-1)
// Implements the guided Feishu direct-channel onboarding & configuration per feishu-channel.md §1.5:
// step-by-step checklist, domain + App ID + write-only App Secret, verify & connect (longconn prompt),
// recipient + allowed_operators + one-click adopt detected_open_id, test card, 4 notification switches,
// and per-endpoint / per-project filters.

import {
  fetchFeishuSettings,
  fetchFeishuStatus,
  reconnectFeishu,
  saveFeishuSettings,
  sendFeishuTestCard,
  testFeishuToken,
} from './api.js';
import {
  ENDPOINT_DISPLAY_NAMES,
  ENDPOINT_ORDER,
  badge,
  clear,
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

export function createFeishuTab({net, doc, isRelay, onNotify}) {
  let root = null;
  let status = null;
  let settings = null;
  let form = null;
  let showGuide = true;
  let loading = false;
  let busy = false;
  let feedback = null;
  let callbackHint = false;

  function initForm(cfg) {
    const rec = cfg?.recipient || null;
    const allEndpoints = Array.isArray(cfg?.available_endpoints) && cfg.available_endpoints.length
      ? cfg.available_endpoints
      : ENDPOINT_ORDER;
    const selectedEndpoints = Array.isArray(cfg?.endpoints)
      ? new Set(cfg.endpoints)
      : new Set(allEndpoints);
    form = {
      enabled: Boolean(cfg?.enabled),
      domain: cfg?.domain || 'feishu',
      app_id: cfg?.app_id || '',
      app_secret: '',
      clear_app_secret: false,
      app_secret_set: Boolean(cfg?.app_secret_set),
      recipient_type: rec?.type || 'open_id',
      recipient_id: rec?.id || '',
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
    if (isRelay) {
      render();
      return;
    }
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
        if (status.configured && status.connection_state === 'connected') {
          showGuide = false;
        }
      }
    } catch {
      feedback = {text: '读取飞书通道状态失败', tone: 'error'};
    } finally {
      loading = false;
      render();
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
      domain: form.domain || 'feishu',
      app_id: String(form.app_id || '').trim(),
      allowed_operators: ops,
      categories: {...form.categories},
      endpoints: form.filter_all_endpoints
        ? null
        : allEndpoints.filter((ep) => form.selected_endpoints.has(ep)),
      projects: projects.length ? projects : null,
    };

    if (adoptDetected) {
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

  async function handleVerifyAndConnect() {
    if (isRelay || !form || busy) return;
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

      // Persist validated credentials and enable long connection immediately.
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
    if (isRelay || !form || busy) return;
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
    }
  }

  async function handleSendTestCard() {
    if (isRelay || !form || busy) return;
    busy = true;
    feedback = null;
    render();
    try {
      const recId = String(form.recipient_id || '').trim();
      const payload = recId ? {recipient: {type: form.recipient_type || 'open_id', id: recId}} : {};
      const res = await sendFeishuTestCard(net, payload);
      if (res.ok && res.data?.ok !== false) {
        feedback = {text: '测试卡片已发送到飞书，请在飞书中点击卡片按钮验证回调回传。', tone: 'ok'};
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
    if (isRelay || busy) return;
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

  function render() {
    if (!root) return;
    clear(root);

    if (feedback) root.append(noticeBox(doc, feedback.text, feedback.tone));

    if (isRelay) {
      root.append(noticeBox(
        doc,
        '飞书机器人 App ID、App Secret 与通知过滤配置仅限本机浏览器修改，远程设备不可读取或变更飞书密钥。',
        'info',
      ));
      return;
    }

    if (loading && !form) {
      root.append(el(doc, 'div', {className: 'cn-loading', text: '正在加载飞书通知配置…'}));
      return;
    }
    if (!form) {
      root.append(el(doc, 'div', {className: 'cn-loading', text: '正在初始化飞书通知配置…'}));
      return;
    }

    const connMeta = CONN_STATE_META[status?.connection_state] || {label: status?.connection_state || '未连接', tone: 'muted'};
    root.append(renderGuideCard());

    if (callbackHint) {
      root.append(noticeBox(
        doc,
        '长连接已建立，现在请去飞书后台保存「使用长连接接收回调」并添加 card.action.trigger（新版），随后在下方发送测试卡片确认回调。',
        'ok',
      ));
    }

    // 1. Credentials & connection card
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
    root.append(credsCard);

    // 2. Recipient & operators card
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
    root.append(recipientCard);

    // 3. Categories & endpoint/project filters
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
          placeholder: '例如：Tatai 或 /Users/you/Projects/my-app',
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
      root = null;
    },
  };
}
