// Settings Tab 2: 权限默认值 (M4-1)
// Seven-endpoint permission tier matrix, batch quick-set buttons, Turbo risk notice,
// remote_cap, per-endpoint TTL, and allow_remote_settings.
// When `configured === false`, defaults strictly to `recommended_tiers` and NEVER preselects `turbo`.

import {fetchPermissionsSettings, savePermissionsSettings} from './api.js';
import {
  ENDPOINT_DISPLAY_NAMES,
  ENDPOINT_ORDER,
  TIER_LABELS,
  badge,
  clear,
  el,
  errorMessage,
  noticeBox,
} from './dom.js';

export function buildEditablePermissionsState(snapshot) {
  const configured = Boolean(snapshot?.configured);
  const recommended = snapshot?.recommended_tiers || {};
  const rawTiers = snapshot?.tiers || {};
  const endpoints = snapshot?.endpoints || {};
  const tiers = {};
  const ttlMinutes = {};

  for (const ep of ENDPOINT_ORDER) {
    const info = endpoints[ep] || {};
    const allowed = Array.isArray(info.allowed_tiers) ? info.allowed_tiers : [];
    const readonly = Boolean(info.readonly || (allowed.length === 1 && allowed[0] === 'host'));
    if (readonly) {
      tiers[ep] = 'host';
    } else if (configured && rawTiers[ep] && allowed.includes(rawTiers[ep])) {
      tiers[ep] = rawTiers[ep];
    } else {
      // Never preselect turbo before explicit user choice!
      let candidate = recommended[ep] || info.default_tier || 'ask';
      if (candidate === 'turbo') candidate = allowed.includes('ask') ? 'ask' : (allowed[0] || 'host');
      if (allowed.length && !allowed.includes(candidate)) candidate = allowed[0];
      tiers[ep] = candidate;
    }
    const rawTtl = snapshot?.ttl_by_endpoint?.[ep];
    ttlMinutes[ep] = Number.isFinite(Number(rawTtl)) && Number(rawTtl) > 0
      ? Math.round(Number(rawTtl) / 60)
      : '';
  }

  return {
    configured,
    tiers,
    remote_cap: snapshot?.remote_cap ?? null,
    ttlMinutes,
    allow_remote_settings: Boolean(snapshot?.allow_remote_settings),
  };
}

export function createPermissionsTab({net, doc, isRelay, onNotify, onPermissionsSaved}) {
  let root = null;
  let snapshot = null;
  let draft = null;
  let loading = false;
  let saving = false;
  let feedback = null;

  function canEdit() {
    if (!snapshot) return false;
    if (!isRelay || snapshot.local) return true;
    return Boolean(snapshot.allow_remote_settings);
  }

  async function load() {
    loading = true;
    render();
    try {
      const res = await fetchPermissionsSettings(net);
      if (res.ok) {
        snapshot = res.data;
        draft = buildEditablePermissionsState(snapshot);
      } else {
        feedback = {text: errorMessage(res, '无法读取权限配置'), tone: 'error'};
      }
    } catch {
      feedback = {text: '读取权限配置失败，请稍后重试', tone: 'error'};
    } finally {
      loading = false;
      render();
    }
  }

  function applyBatchTier(targetTier) {
    if (!draft || !snapshot || !canEdit()) return;
    for (const ep of ENDPOINT_ORDER) {
      const info = snapshot.endpoints?.[ep];
      const allowed = info?.allowed_tiers || [];
      if (info?.readonly) continue;
      if (allowed.includes(targetTier)) {
        draft.tiers[ep] = targetTier;
      }
    }
    render();
  }

  async function save() {
    if (!draft || !snapshot || saving || !canEdit()) return;
    saving = true;
    feedback = null;
    render();
    try {
      const ttlByEndpoint = {};
      for (const ep of ENDPOINT_ORDER) {
        const info = snapshot.endpoints?.[ep];
        if (info?.readonly) continue;
        const rawVal = String(draft.ttlMinutes[ep] ?? '').trim();
        if (!rawVal) {
          ttlByEndpoint[ep] = null;
        } else {
          const mins = Number(rawVal);
          if (!Number.isFinite(mins) || mins <= 0 || mins > 7 * 24 * 60) {
            feedback = {text: `${info?.display_name || ep} 的等待超时需为 1 至 10080 分钟之间的数字`, tone: 'error'};
            saving = false;
            render();
            return;
          }
          ttlByEndpoint[ep] = Math.round(mins * 60);
        }
      }

      const payload = {
        tiers: {...draft.tiers},
        remote_cap: draft.remote_cap || null,
        ttl_by_endpoint: ttlByEndpoint,
        configured: true,
      };
      if (!isRelay || snapshot.local) {
        payload.allow_remote_settings = Boolean(draft.allow_remote_settings);
      }

      const res = await savePermissionsSettings(net, payload);
      if (res.ok) {
        snapshot = res.data;
        draft = buildEditablePermissionsState(snapshot);
        feedback = {text: '权限默认值已保存并立即生效', tone: 'ok'};
        if (typeof onNotify === 'function') onNotify(feedback.text, 'ok');
        if (typeof onPermissionsSaved === 'function') onPermissionsSaved(snapshot);
      } else {
        feedback = {text: errorMessage(res, '保存权限默认值失败'), tone: 'error'};
      }
    } catch {
      feedback = {text: '网络请求失败，未能保存权限设置', tone: 'error'};
    } finally {
      saving = false;
      render();
    }
  }

  function render() {
    if (!root) return;
    clear(root);

    if (feedback) root.append(noticeBox(doc, feedback.text, feedback.tone));

    if (loading && !snapshot) {
      root.append(el(doc, 'div', {className: 'cn-loading', text: '正在加载七端权限配置…'}));
      return;
    }
    if (!snapshot || !draft) {
      root.append(noticeBox(doc, '未能加载权限配置，请点击刷新重试。', 'error'));
      return;
    }

    const editable = canEdit();
    const hasTurboSelected = Object.values(draft.tiers).includes('turbo');

    root.append(
      el(
        doc,
        'div',
        {className: 'cn-section-head'},
        el(
          doc,
          'div',
          {},
          el(doc, 'h3', {className: 'cn-section-title', text: '七端权限默认值'}),
          el(doc, 'p', {
            className: 'cn-muted',
            text: '为不同宿主的桌面端与命令行分别设定默认权限档位；每个会话也可在输入框上方单独临时覆盖。',
          }),
        ),
        editable
          ? el(
              doc,
              'div',
              {className: 'cn-btn-row'},
              el(doc, 'button', {
                type: 'button',
                className: 'cn-btn cn-btn-secondary',
                text: '全部设为每次询问',
                dataset: {batchTier: 'ask'},
                on: {click: () => applyBatchTier('ask')},
              }),
              el(doc, 'button', {
                type: 'button',
                className: 'cn-btn cn-btn-secondary',
                text: '全部设为自动放行编辑',
                dataset: {batchTier: 'auto_edit'},
                on: {click: () => applyBatchTier('auto_edit')},
              }),
            )
          : null,
      ),
    );

    if (!snapshot.configured) {
      root.append(noticeBox(
        doc,
        '尚未保存过权限默认值：下方已按安全推荐预填为「每次询问 / 沿用宿主设置」，不会预选「完全免授权」。确认后请点击保存。',
        'info',
      ));
    }

    if (isRelay && !editable) {
      root.append(noticeBox(
        doc,
        '当前为远程连接且未开启「允许远程修改全局权限设置」，下方仅作只读展示；如需修改请前往电脑端开启该开关或直接在电脑端保存。',
        'warn',
      ));
    }

    if (hasTurboSelected) {
      root.append(noticeBox(
        doc,
        '风险提示：已为部分端选择「完全免授权（Turbo）」，模型将自动执行文件改动与终端命令而不弹窗确认，请仅对信任的工作区使用。',
        'warn',
      ));
    }

    const table = el(
      doc,
      'table',
      {className: 'cn-table cn-perm-table'},
      el(
        doc,
        'thead',
        {},
        el(
          doc,
          'tr',
          {},
          el(doc, 'th', {text: '宿主端'}),
          el(doc, 'th', {text: '默认权限档位'}),
          el(doc, 'th', {text: '审批超时（分钟）'}),
          el(doc, 'th', {text: '能力说明'}),
        ),
      ),
    );

    const tbody = el(doc, 'tbody');
    const defaultMins = Math.round((Number(snapshot.default_ttl) || 600) / 60);

    for (const ep of ENDPOINT_ORDER) {
      const info = snapshot.endpoints?.[ep];
      if (!info) continue;
      const allowed = Array.isArray(info.allowed_tiers) ? info.allowed_tiers : ['host'];
      const readonly = Boolean(info.readonly);
      const selected = draft.tiers[ep];

      let tierControl;
      if (readonly) {
        tierControl = badge(doc, TIER_LABELS.host, 'muted');
      } else {
        const select = el(doc, 'select', {
          className: 'cn-select',
          disabled: !editable || saving,
          dataset: {endpointTier: ep},
          on: {
            change: (e) => {
              draft.tiers[ep] = e.target.value;
              render();
            },
          },
        });
        for (const tierId of allowed) {
          const opt = el(doc, 'option', {
            value: tierId,
            text: TIER_LABELS[tierId] || tierId,
          });
          if (tierId === selected) opt.selected = true;
          select.append(opt);
        }
        select.value = selected;
        tierControl = select;
      }

      const ttlControl = readonly
        ? el(doc, 'span', {className: 'cn-muted', text: '宿主管理'})
        : el(doc, 'input', {
            type: 'number',
            className: 'cn-input cn-input-sm',
            min: 1,
            max: 10080,
            value: draft.ttlMinutes[ep],
            placeholder: `默认 ${defaultMins}`,
            disabled: !editable || saving,
            dataset: {endpointTtl: ep},
            on: {input: (e) => { draft.ttlMinutes[ep] = e.target.value; }},
          });

      tbody.append(
        el(
          doc,
          'tr',
          {dataset: {endpointRow: ep}},
          el(doc, 'td', {className: 'cn-cell-strong', text: info.display_name || ENDPOINT_DISPLAY_NAMES[ep] || ep}),
          el(doc, 'td', {}, tierControl),
          el(doc, 'td', {}, ttlControl),
          el(doc, 'td', {className: 'cn-muted cn-cell-note', text: info.notes || '支持在看板逐项审批'}),
        ),
      );
    }
    table.append(tbody);
    root.append(el(doc, 'div', {className: 'cn-table-wrap'}, table));

    // Remote cap & allow_remote_settings
    const capSelect = el(doc, 'select', {
      className: 'cn-select',
      disabled: !editable || saving,
      dataset: {field: 'remote-cap'},
      on: {
        change: (e) => {
          draft.remote_cap = e.target.value || null;
        },
      },
    });
    const capOptions = Array.isArray(snapshot.remote_cap_options) && snapshot.remote_cap_options.length
      ? snapshot.remote_cap_options
      : [
          {id: null, label: '不限制'},
          {id: 'deny_only', label: '仅允许拒绝'},
          {id: 'ask', label: '最高「每次询问」'},
          {id: 'auto_edit', label: '最高「自动放行编辑」'},
          {id: 'turbo', label: '最高「完全免授权」'},
        ];
    for (const item of capOptions) {
      const val = item.id ?? '';
      const opt = el(doc, 'option', {value: val, text: item.label});
      if ((draft.remote_cap ?? '') === val) opt.selected = true;
      capSelect.append(opt);
    }
    capSelect.value = draft.remote_cap ?? '';

    const remoteSwitch = el(doc, 'input', {
      type: 'checkbox',
      checked: Boolean(draft.allow_remote_settings),
      disabled: isRelay || saving,
      dataset: {field: 'allow-remote-settings'},
      on: {change: (e) => { draft.allow_remote_settings = Boolean(e.target.checked); }},
    });

    root.append(
      el(
        doc,
        'div',
        {className: 'cn-card cn-form-grid'},
        el(
          doc,
          'div',
          {className: 'cn-field'},
          el(doc, 'label', {className: 'cn-field-label', text: '远程设备审批上限（remote_cap）'}),
          capSelect,
          el(doc, 'span', {className: 'cn-field-hint', text: '限制手机等远程设备能批准的最高权限档位，也可设为「仅允许拒绝」。'}),
        ),
        el(
          doc,
          'div',
          {className: 'cn-field'},
          el(
            doc,
            'label',
            {className: 'cn-check-row'},
            remoteSwitch,
            el(doc, 'span', {text: '允许已配对的远程设备修改全局权限设置'}),
          ),
          el(doc, 'span', {className: 'cn-field-hint', text: '默认关闭；该开关仅允许在本机浏览器中变更。'}),
        ),
      ),
    );

    if (editable) {
      root.append(
        el(
          doc,
          'div',
          {className: 'cn-footer-actions'},
          el(doc, 'button', {
            type: 'button',
            className: 'cn-btn cn-btn-primary',
            disabled: saving,
            text: saving ? '保存中…' : '保存权限设置',
            dataset: {action: 'save-permissions'},
            on: {click: () => save()},
          }),
        ),
      );
    }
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
