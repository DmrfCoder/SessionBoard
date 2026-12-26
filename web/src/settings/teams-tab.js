// Settings Tab: Multi-Agent Team Presets & Generic Role Library (`teams-tab.js`).
// Strict CSP compliant: zero innerHTML, zero inline style attributes.
// Silent diff-guarded refresh: never flickers or clobbers unsaved edits during SSE pushes.

import {fetchTeamsCatalog, saveTeamsCatalog} from './api.js';
import {clear, el, noticeBox} from './dom.js';
import {defaultFinalGate, renderFinalGateEditor} from './final-gate.js';
import {defaultResearchRoute, renderResearchRouteEditor} from './research-route.js';
import {createTeamsEffectivenessView} from './teams-effectiveness.js';

const COLOR_OPTIONS = [
  ['#2563eb', '皇家蓝'],
  ['#1e3a8a', '深靛蓝'],
  ['#0284c7', '天蓝'],
  ['#16a34a', '草绿'],
  ['#059669', '翡翠绿'],
  ['#7c3aed', '深紫罗兰'],
  ['#d97757', '琥珀橙'],
  ['#0f766e', '青石绿'],
  ['#db2777', '玫瑰红'],
  ['#d97706', '暖金黄'],
  ['#dc2626', '珊瑚红'],
  ['#ea580c', '烈焰橙'],
];

const HOST_OPTIONS = [
  ['codex', 'ChatGPT / Codex'],
  ['claude', 'Claude'],
  ['antigravity', 'Antigravity'],
];

const HARNESS_OPTIONS = [
  ['auto', '自动默认通道'],
  ['app', '桌面原生 Harness（含 Computer Use / 原会话）'],
  ['cli', '轻量极速 CLI'],
];

const PERM_OPTIONS = [
  ['write', '全权读写与执行（执笔角色）'],
  ['read_only', '只读核查（不改业务文件）'],
  ['standard', '标准审批执行'],
];

const TEAM_LEVEL_OPTIONS = [
  ['', '不指定职级'],
  ['3-1', '3-1 高级架构师'],
  ['2-2', '2-2 方向骨干'],
  ['2-1', '2-1 独立研发'],
  ['1-2', '1-2 校招执行'],
];

const SESSION_POLICY_OPTIONS = [
  ['auto', '自动分层（推荐：只读冷启，执行同轮复用/跨轮高水位重置）'],
  ['reuse', '持续复用原会话'],
  ['fresh', '每次派单新开会话'],
];

function normalizeSessionPolicy(value) {
  const v = String(value || '').trim().toLowerCase();
  return v === 'reuse' || v === 'fresh' ? v : 'auto';
}

function findEnabledRole(roles, value) {
  const key = String(value || '').trim().replace(/^@+/, '');
  if (!key) return undefined;
  const enabled = roles.filter((r) => r && r.enabled !== false);
  return enabled.find((r) => r.mention === key) || enabled.find((r) => r.id === key);
}

function normalizeTeamDefaults(list, {isPresetList = false} = {}) {
  if (!Array.isArray(list)) return [];
  for (const entry of list) {
    const roles = isPresetList ? entry?.roles : [entry];
    if (!Array.isArray(roles)) continue;
    if (isPresetList) {
      const entryRole = findEnabledRole(roles, entry.entry_role);
      const coordinator = findEnabledRole(roles, entry.coordinator_role);
      entry.entry_role = entryRole && entryRole !== coordinator ? entryRole.mention : '';
    }
    for (const role of roles) {
      if (!role || typeof role !== 'object') continue;
      role.session_policy = normalizeSessionPolicy(role.session_policy);
      role.level = TEAM_LEVEL_OPTIONS.some(([value]) => value === role.level) ? role.level : '';
    }
  }
  return list;
}

const EFFORT_OPTIONS = [
  ['', '自动'],
  ['low', '低'],
  ['medium', '中'],
  ['high', '高'],
  ['xhigh', '超高'],
  ['max', '极高'],
];

const AGY_MODEL_FAMILIES = [
  {id: '', label: '默认模型', efforts: ['medium', 'high', 'xhigh']},
  {id: 'gemini-4-neon', label: 'Gemini 4 Neon', efforts: ['medium', 'high', 'xhigh'], defaultEffort: 'high'},
  {id: 'gemini-4-carbon', label: 'Gemini 4 Carbon', efforts: ['medium', 'high'], defaultEffort: 'high'},
  {id: 'gemini-4-argon', label: 'Gemini 4 Argon', efforts: ['high'], defaultEffort: 'high'},
  {id: 'gemini-4-hydrogen', label: 'Gemini 4 Hydrogen', efforts: ['xhigh'], defaultEffort: 'xhigh'},
  {id: 'gemini-3.8-flash', label: 'Gemini 3.8 Flash', efforts: ['high'], defaultEffort: 'high'},
];

const EFFORT_LABEL_MAP = {
  '': '默认思考',
  minimal: '极简',
  low: '低',
  medium: '中',
  high: '高',
  xhigh: '超高',
  max: '极高',
};

function splitAgyModelEffort(modelId, fallbackEffort = '') {
  const raw = String(modelId || '').trim();
  if (!raw) return {base: '', effort: fallbackEffort || ''};
  for (const fam of AGY_MODEL_FAMILIES) {
    if (!fam.id) continue;
    if (raw === fam.id) return {base: fam.id, effort: fallbackEffort || fam.defaultEffort || ''};
    for (const e of fam.efforts) {
      if (raw === `${fam.id}-${e}`) return {base: fam.id, effort: e};
    }
  }
  return {base: raw, effort: fallbackEffort || ''};
}

function composeAgyModelId(base, effort) {
  const cleanBase = String(base || '').trim();
  if (!cleanBase) return '';
  const fam = AGY_MODEL_FAMILIES.find((f) => f.id === cleanBase);
  if (!fam) return cleanBase;
  const eff = fam.efforts.includes(effort) ? effort : (fam.defaultEffort || fam.efforts[0] || '');
  return eff ? `${cleanBase}-${eff}` : cleanBase;
}

const BUILTIN_MODEL_HINTS = {
  codex: [
    ['', '默认模型'],
  ],
  claude: [
    ['', '默认模型'],
    ['fable', 'Fable'],
    ['opus', 'Opus'],
    ['sonnet', 'Sonnet'],
    ['haiku', 'Haiku'],
  ],
  antigravity: AGY_MODEL_FAMILIES.map((f) => [f.id, f.label]),
};

function deepClone(obj) {
  return JSON.parse(JSON.stringify(obj));
}

function makeBlankRole(index = 1) {
  return {
    id: `custom-${Date.now().toString(36)}-${index}`,
    mention: `agent-${index}`,
    name: `自定义角色 ${index}`,
    color: '#2563eb',
    host: 'codex',
    harness: 'auto',
    model: '',
    effort: 'high',
    level: '',
    permission_mode: 'write',
    session_policy: 'auto',
    can_delegate: false,
    review_gate: false,
    pause_after: false,
    prompt: '请描述该角色的核心职责、输入契约与期望产出…',
  };
}

function makeSelect(doc, options, currentVal, onChange, className = 'cn-select', extraOpts = null) {
  const sel = el(doc, 'select', {
    className,
    ...(extraOpts || {}),
    on: {change: () => onChange(sel.value)},
  });
  const hasCurrent = options.some(([val]) => val === (currentVal || ''));
  const merged = hasCurrent || !currentVal ? options : [...options, [currentVal, currentVal]];
  for (const [val, label] of merged) {
    const opt = el(doc, 'option', {value: val}, label);
    if (val === (currentVal || '')) opt.selected = true;
    sel.append(opt);
  }
  return sel;
}

export function createTeamsTab({net, doc, isRelay = false, onNotify}) {
  let rootEl = null;
  let initialized = false;
  let loading = false;
  let saving = false;
  let dirty = false;
  let lastServerSig = '';
  let banner = null;
  let presets = [];
  let roleLibrary = [];
  let hostHints = {};
  let codexChannels = {profiles: [], providers: []};
  let activePresetIdx = 0;
  let activeSubtab = 'config';
  let effectivenessView = null;
  let effectivenessHost = null;

  function notifyUpdated() {
    try {
      if (typeof globalThis.dispatchEvent === 'function' && typeof globalThis.CustomEvent === 'function') {
        globalThis.dispatchEvent(new globalThis.CustomEvent('tatai:teams-updated'));
      }
    } catch {}
  }

  function hasActiveFocus() {
    if (!rootEl || !doc?.activeElement) return false;
    const active = doc.activeElement;
    const tag = String(active.tagName || '').toUpperCase();
    if (!['INPUT', 'TEXTAREA', 'SELECT'].includes(tag)) return false;
    return typeof rootEl.contains === 'function' ? rootEl.contains(active) : false;
  }

  async function load({silent = false} = {}) {
    if (silent && (!initialized || loading || saving || dirty || hasActiveFocus())) {
      return;
    }
    if (!initialized && !silent) {
      loading = true;
      render();
    }
    const res = await fetchTeamsCatalog(net);
    if (net && typeof net.request === 'function') {
      codexChannels = {profiles: [], providers: []};
      try {
        const mres = await net.request('/api/models', {method: 'GET', cache: 'no-store'});
        if (mres && mres.ok) {
          const mdata = await mres.json();
          codexChannels = {
            profiles: Array.isArray(mdata?.codex_channels?.profiles) ? mdata.codex_channels.profiles : [],
            providers: Array.isArray(mdata?.codex_channels?.providers) ? mdata.codex_channels.providers : [],
          };
          if (Array.isArray(mdata?.models) && mdata.models.length) {
            globalThis.modelCatalog = mdata.models;
          }
        }
      } catch {}
    }
    loading = false;
    if (!res.ok) {
      if (!initialized || !silent) {
        initialized = true;
        banner = {tone: 'error', text: res.data?.error || '读取多 Agent 编队失败'};
        if (activeSubtab === 'config') render();
      }
      return;
    }
    const nextSig = JSON.stringify({
      presets: res.data?.presets || [],
      roles: res.data?.roles || [],
      codex_channels: codexChannels,
    });
    if (silent && initialized && nextSig === lastServerSig) {
      return;
    }
    if (silent && (dirty || saving || hasActiveFocus())) {
      return;
    }
    lastServerSig = nextSig;
    initialized = true;
    presets = normalizeTeamDefaults(Array.isArray(res.data?.presets) ? deepClone(res.data.presets) : [], {isPresetList: true});
    roleLibrary = normalizeTeamDefaults(Array.isArray(res.data?.roles) ? deepClone(res.data.roles) : []);
    hostHints = res.data?.host_hints || {};
    if (activePresetIdx >= presets.length) activePresetIdx = Math.max(0, presets.length - 1);
    if (activeSubtab === 'config') render();
  }

  async function persistAll(successMsg = '编队配置已保存（本机与所有远程看板端同步生效）') {
    if (saving) return;
    saving = true;
    banner = null;
    render();
    const res = await saveTeamsCatalog(net, {
      presets: normalizeTeamDefaults(deepClone(presets), {isPresetList: true}),
      roles: deepClone(roleLibrary),
    });
    saving = false;
    if (!res.ok) {
      banner = {tone: 'error', text: res.data?.error || '保存失败'};
      render();
      return;
    }
    presets = normalizeTeamDefaults(Array.isArray(res.data?.presets) ? deepClone(res.data.presets) : presets, {isPresetList: true});
    roleLibrary = normalizeTeamDefaults(Array.isArray(res.data?.roles) ? deepClone(res.data.roles) : roleLibrary);
    lastServerSig = JSON.stringify({presets, roles: roleLibrary, codex_channels: codexChannels});
    dirty = false;
    if (activePresetIdx >= presets.length) activePresetIdx = Math.max(0, presets.length - 1);
    banner = {tone: 'ok', text: successMsg};
    onNotify?.(successMsg);
    notifyUpdated();
    render();
  }

  async function resetDefaults() {
    if (saving) return;
    saving = true;
    banner = null;
    render();
    const res = await saveTeamsCatalog(net, {action: 'reset_defaults'});
    saving = false;
    if (!res.ok) {
      banner = {tone: 'error', text: res.data?.error || '恢复默认预设失败'};
      render();
      return;
    }
    presets = normalizeTeamDefaults(Array.isArray(res.data?.presets) ? deepClone(res.data.presets) : [], {isPresetList: true});
    roleLibrary = normalizeTeamDefaults(Array.isArray(res.data?.roles) ? deepClone(res.data.roles) : []);
    lastServerSig = JSON.stringify({presets, roles: roleLibrary, codex_channels: codexChannels});
    dirty = false;
    activePresetIdx = 0;
    banner = {tone: 'ok', text: '已恢复出厂推荐编队与角色库'};
    notifyUpdated();
    render();
  }

  function renderHostHintBox(hostKey) {
    const h = hostHints[hostKey];
    if (!h) return null;
    return el(
      doc,
      'div',
      {className: 'tm-host-hint'},
      el(doc, 'div', {className: 'tm-host-hint-line'}, el(doc, 'strong', {}, `${h.label} 大脑长板：`), h.brain_strengths || ''),
      el(doc, 'div', {className: 'tm-host-hint-line'}, el(doc, 'strong', {}, 'Harness 手脚表现：'), h.harness_strengths || ''),
    );
  }

  function channelOptions(items) {
    return items.map((item) => {
      const id = typeof item === 'string' ? item : item?.id || item?.name;
      return id ? [id, typeof item === 'string' ? id : item.label || item.name || id] : null;
    }).filter(Boolean);
  }

  function renderChannelField(label, key, role, items, defaultLabel) {
    const input = el(doc, 'input', {
      type: 'text', className: 'cn-input', value: role[key] || '',
      placeholder: '可手填自定义名称', dataset: {roleField: key},
      on: {input: (e) => { role[key] = e.target.value.trim(); dirty = true; }},
    });
    const select = makeSelect(doc, [['', defaultLabel], ...channelOptions(items)], role[key] || '', (value) => {
      role[key] = value;
      input.value = value;
      dirty = true;
    }, 'cn-select', {dataset: {roleChannel: key}});
    input.addEventListener('input', () => {
      // Preserve a hand-entered choice in the dropdown as well.
      const value = role[key];
      if (value && !Array.from(select.children).some((option) => option.value === value)) {
        select.append(el(doc, 'option', {value}, value));
      }
      select.value = value;
    });
    return el(doc, 'label', {className: 'tm-field'},
      el(doc, 'span', {className: 'tm-field-label'}, label), select, input);
  }

  function renderChannelPolicy(team) {
    const locked = team.channel_policy?.mode === 'company_only';
    const section = el(doc, 'div', {className: 'tm-field tm-field-full', dataset: {section: 'company-channel-policy'}},
      el(doc, 'label', {}, el(doc, 'input', {
        type: 'checkbox', checked: locked, dataset: {teamField: 'company_only'},
        on: {change: (e) => {
          if (e.target.checked) {
            team.channel_policy = {...team.channel_policy, mode: 'company_only', on_unavailable: 'pause',
              allowed_profiles: [...(team.channel_policy?.allowed_profiles || [])],
              allowed_providers: [...(team.channel_policy?.allowed_providers || [])]};
          } else {
            delete team.channel_policy;
          }
          dirty = true;
          render();
        }},
      }), '公司渠道锁定'));
    if (!locked) return section;
    section.append(el(doc, 'label', {}, el(doc, 'input', {
      type: 'checkbox', checked: team.channel_policy.allow_operator_personal_app === true,
      dataset: {teamField: 'allow_operator_personal_app'}, on: {change: (e) => {
        if (e.target.checked) team.channel_policy.allow_operator_personal_app = true;
        else delete team.channel_policy.allow_operator_personal_app;
        dirty = true; render();
      }},
    }), '仅电脑操作员允许个人 Codex 桌面 App'));
    section.append(el(doc, 'p', {className: 'cn-muted'},
      '开启后，仅 @operator 可使用个人 Codex 账号的桌面操控与内置浏览器；其任务指令、屏幕截图和网页内容会经由个人账号，存在公司数据出境风险。其他角色及后台审查仍严格使用公司渠道。App 离线或个人额度耗尽时，按序降级至备用公司 CLI 通道。'));
    section.append(el(doc, 'label', {className: 'tm-field'},
      el(doc, 'span', {className: 'tm-field-label'}, '不可用时处理'),
      makeSelect(doc, [['pause', '暂停等待恢复']], 'pause', () => {
        team.channel_policy.on_unavailable = 'pause'; dirty = true;
      }, 'cn-select', {dataset: {teamField: 'on_unavailable'}})));
    for (const [key, label, items] of [
      ['allowed_profiles', '允许的 Codex 档案', codexChannels.profiles],
      ['allowed_providers', '允许的 Codex 服务商', codexChannels.providers],
    ]) {
      const input = el(doc, 'input', {type: 'text', className: 'cn-input',
        value: (team.channel_policy[key] || []).join(', '), placeholder: '逗号分隔，可手填新名称',
        dataset: {teamField: key}, on: {input: (e) => {
          team.channel_policy[key] = [...new Set(e.target.value.split(/[,，]/).map((v) => v.trim()).filter(Boolean))];
          dirty = true;
        }}});
      const field = el(doc, 'label', {className: 'tm-field'},
        el(doc, 'span', {className: 'tm-field-label'}, label), input,
        el(doc, 'span', {className: 'tm-field-label'}, '已发现候选（点击添加）：'));
      for (const [id] of channelOptions(items)) {
        field.append(el(doc, 'button', {type: 'button', className: 'cn-btn cn-btn-sm',
          dataset: {channelCandidate: key, channelName: id}, on: {click: () => {
            team.channel_policy[key] = [...new Set([...(team.channel_policy[key] || []), id])];
            input.value = team.channel_policy[key].join(', ');
            dirty = true;
          }}}, id));
      }
      section.append(field);
    }
    return section;
  }

  function renderFallbackChannels(role, isCompanyOnly) {
    if (!role.fallback_channels?.length) delete role.fallback_channels;
    const channels = role.fallback_channels || [];
    const section = el(doc, 'div', {className: 'tm-field tm-field-full', dataset: {section: 'role-fallback-channels'}},
      el(doc, 'strong', {}, isCompanyOnly ? '备用公司通道（主通道额度耗尽时按序自动降级，留空即不兜底）' : '备用通道（主通道不可用时按序自动降级，留空服务商即回退本地 Codex）'));
    if (!channels.length) section.append(el(doc, 'p', {className: 'cn-muted'}, isCompanyOnly ? '当前不兜底（主通道额度耗尽时暂停）' : '当前不兜底'));
    channels.forEach((channel, index) => {
      const row = el(doc, 'div', {className: 'tm-grid-2', dataset: {fallbackIndex: String(index)}},
        renderChannelField('备用 Codex 档案', 'codex_profile', channel, codexChannels.profiles, '默认（无档案）'),
        renderChannelField('备用服务商', 'model_provider', channel, codexChannels.providers, '默认'),
        el(doc, 'input', {type: 'text', className: 'cn-input', value: channel.model || '', placeholder: '如：gpt-6.2-sol',
          dataset: {fallbackField: 'model'}, on: {input: (e) => { channel.model = e.target.value.trim(); dirty = true; }}}),
        makeSelect(doc, [['', '沿用主档位'], ...EFFORT_OPTIONS.filter(([value]) => value && value !== 'max')], channel.effort || '',
          (value) => { channel.effort = value; dirty = true; }, 'cn-select', {dataset: {fallbackField: 'effort'}}),
        el(doc, 'button', {type: 'button', className: 'cn-btn cn-btn-secondary', dataset: {action: 'delete-fallback-channel'},
          on: {click: () => { channels.splice(index, 1); if (!channels.length) delete role.fallback_channels; dirty = true; render(); }}}, '删除备用通道'));
      section.append(row);
    });
    section.append(el(doc, 'button', {type: 'button', className: 'cn-btn cn-btn-secondary', disabled: channels.length >= 4,
      dataset: {action: 'add-fallback-channel'}, on: {click: () => {
        if (channels.length >= 4) return;
        role.fallback_channels = [...channels, {codex_profile: '', model_provider: '', model: '', effort: ''}];
        dirty = true; render();
      }}}, isCompanyOnly ? '+ 添加备用公司通道' : '+ 添加备用通道'));
    return section;
  }

  function renderRoleEditorCard(preset, role, rIdx) {
    const isEnabled = role.enabled !== false;
    const card = el(doc, 'div', {className: 'tm-role-card' + (isEnabled ? '' : ' is-disabled'), dataset: {tone: role.color || '#2563eb'}});
    const titleStrong = el(doc, 'strong', {}, role.name || role.mention);
    const mentionChip = el(doc, 'span', {className: 'tm-mention-chip'}, `@${role.mention}`);
    const levelBadge = role.level
      ? el(doc, 'span', {className: 'team-level-badge', dataset: {level: role.level}}, role.level)
      : null;
    const disabledBadge = isEnabled ? null : el(doc, 'span', {className: 'tm-disabled-chip'}, '已关闭（可选开启）');

    const head = el(
      doc,
      'div',
      {className: 'tm-role-card-head'},
      el(
        doc,
        'div',
        {className: 'tm-role-card-title'},
        el(doc, 'span', {className: 'tm-step-num'}, preset.mode === 'pipeline' ? `第 ${rIdx + 1} 棒` : `成员 ${rIdx + 1}`),
        titleStrong,
        mentionChip,
        levelBadge,
        disabledBadge,
        role.manual_only === true
          ? el(doc, 'span', {className: 'tm-disabled-chip', dataset: {roleBadge: 'manual_only'}}, '仅手动 @')
          : null,
      ),
      el(
        doc,
        'div',
        {className: 'tm-role-card-actions'},
        el(
          doc,
          'button',
          {
            type: 'button',
            className: 'cn-btn cn-btn-sm',
            disabled: rIdx === 0,
            title: '上移顺序',
            on: {
              click: () => {
                if (rIdx <= 0) return;
                const tmp = preset.roles[rIdx - 1];
                preset.roles[rIdx - 1] = preset.roles[rIdx];
                preset.roles[rIdx] = tmp;
                dirty = true;
                render();
              },
            },
          },
          '↑',
        ),
        el(
          doc,
          'button',
          {
            type: 'button',
            className: 'cn-btn cn-btn-sm',
            disabled: rIdx >= preset.roles.length - 1,
            title: '下移顺序',
            on: {
              click: () => {
                if (rIdx >= preset.roles.length - 1) return;
                const tmp = preset.roles[rIdx + 1];
                preset.roles[rIdx + 1] = preset.roles[rIdx];
                preset.roles[rIdx] = tmp;
                dirty = true;
                render();
              },
            },
          },
          '↓',
        ),
        el(
          doc,
          'button',
          {
            type: 'button',
            className: 'cn-btn cn-btn-sm',
            disabled: preset.roles.length <= 1,
            title: '移除此角色',
            on: {
              click: () => {
                if (preset.roles.length <= 1) return;
                preset.roles.splice(rIdx, 1);
                dirty = true;
                render();
              },
            },
          },
          '移除',
        ),
      ),
    );
    card.append(head);

    // Row 1: Name, @mention, Color
    const row1 = el(
      doc,
      'div',
      {className: 'tm-grid-3'},
      el(
        doc,
        'label',
        {className: 'tm-field'},
        el(doc, 'span', {className: 'tm-field-label'}, '角色名称'),
        el(doc, 'input', {
          type: 'text',
          className: 'cn-input',
          value: role.name || '',
          placeholder: '如：编码工程师 / iOS 专家',
          on: {
            input: (e) => {
              role.name = e.target.value;
              titleStrong.textContent = role.name || role.mention;
              dirty = true;
            },
          },
        }),
      ),
      el(
        doc,
        'label',
        {className: 'tm-field'},
        el(doc, 'span', {className: 'tm-field-label'}, '点名标识（@）'),
        el(doc, 'input', {
          type: 'text',
          className: 'cn-input',
          value: role.mention || '',
          placeholder: '如：coder / verifier',
          on: {
            input: (e) => {
              if (preset.entry_role && preset.entry_role === role.mention) preset.entry_role = role.id;
              role.mention = e.target.value.replace(/^@+/, '').trim();
              mentionChip.textContent = `@${role.mention}`;
              dirty = true;
            },
          },
        }),
      ),
      el(
        doc,
        'label',
        {className: 'tm-field'},
        el(doc, 'span', {className: 'tm-field-label'}, '角色色标'),
        makeSelect(doc, COLOR_OPTIONS, role.color || '#2563eb', (v) => {
          role.color = v;
          dirty = true;
          card.dataset.tone = v;
          card.setAttribute?.('data-tone', v);
        }),
      ),
    );
    card.append(row1);

    // Row 2: Host, Harness, Permission Mode
    const row2 = el(
      doc,
      'div',
      {className: 'tm-grid-3'},
      el(
        doc,
        'label',
        {className: 'tm-field'},
        el(doc, 'span', {className: 'tm-field-label'}, '绑定客户端宿主'),
        makeSelect(doc, HOST_OPTIONS, role.host || 'codex', (v) => {
          role.host = v;
          role.model = '';
          if (v !== 'codex') {
            delete role.codex_profile;
            delete role.model_provider;
            delete role.fallback_channels;
          }
          dirty = true;
          render();
        }),
      ),
      el(
        doc,
        'label',
        {className: 'tm-field'},
        el(doc, 'span', {className: 'tm-field-label'}, '执行通道（Harness）'),
        makeSelect(doc, HARNESS_OPTIONS, role.harness || 'auto', (v) => {
          role.harness = v;
          dirty = true;
        }),
      ),
      el(
        doc,
        'label',
        {className: 'tm-field'},
        el(doc, 'span', {className: 'tm-field-label'}, '工作区权限边界'),
        makeSelect(doc, PERM_OPTIONS, role.permission_mode || 'write', (v) => {
          role.permission_mode = v;
          dirty = true;
        }),
      ),
    );
    card.append(row2);
    if (role.host === 'codex') {
      card.append(el(doc, 'div', {className: 'tm-grid-2'},
        renderChannelField('Codex 档案 (Profile)', 'codex_profile', role, codexChannels.profiles, '默认（无档案）'),
        renderChannelField('服务商 (Provider)', 'model_provider', role, codexChannels.providers, '默认'),
      ));
    }

    const isCompanyOnly = preset.channel_policy?.mode === 'company_only';
    if (role.host === 'codex' && (isCompanyOnly || Boolean(role.fallback_channels?.length)
        || role.model_provider === 'aiden_gw'
        || String(role.model || '').trim().toLowerCase().startsWith('aiden_gw/'))) {
      card.append(renderFallbackChannels(role, isCompanyOnly));
    }

    const hintNode = renderHostHintBox(role.host || 'codex');
    if (hintNode) card.append(hintNode);

    // Row 3: Model (preset dropdown + custom text input) & Effort
    const modelCatalogGlobal = Array.isArray(globalThis.modelCatalog) ? globalThis.modelCatalog : [];
    const isAgy = role.host === 'antigravity';
    const agySplit = isAgy ? splitAgyModelEffort(role.model || '', role.effort || '') : null;
    const hostModels = role.host === 'codex' && modelCatalogGlobal.length
      ? [['', '默认模型'], ...modelCatalogGlobal.map((m) => [m.id, m.label || m.name || m.id])]
      : (BUILTIN_MODEL_HINTS[role.host] || [['', '默认模型']]);

    let effortOptionsForRole = EFFORT_OPTIONS;
    let currentEffortVal = role.effort || '';
    if (isAgy) {
      const fam = AGY_MODEL_FAMILIES.find((f) => f.id === agySplit.base);
      const allowed = fam ? fam.efforts : ['medium', 'high', 'xhigh'];
      effortOptionsForRole = agySplit.base
        ? allowed.map((e) => [e, EFFORT_LABEL_MAP[e] || e])
        : [['', '默认思考'], ...allowed.map((e) => [e, EFFORT_LABEL_MAP[e] || e])];
      currentEffortVal = agySplit.effort || '';
    }

    const customModelInput = el(doc, 'input', {
      type: 'text',
      className: 'cn-input',
      value: role.model || '',
      placeholder: role.host === 'codex' ? '留空则跟随所选档案默认模型' : '留空使用宿主默认模型',
      on: {
        input: (e) => {
          role.model = e.target.value.trim();
          dirty = true;
        },
      },
    });

    const row3 = el(
      doc,
      'div',
      {className: 'tm-grid-3'},
      el(
        doc,
        'label',
        {className: 'tm-field'},
        el(doc, 'span', {className: 'tm-field-label'}, '模型类型'),
        makeSelect(doc, hostModels, isAgy ? agySplit.base : (role.model || ''), (v) => {
          if (isAgy) {
            const fam = AGY_MODEL_FAMILIES.find((f) => f.id === v);
            const nextEff = fam && fam.id
              ? (fam.efforts.includes(agySplit.effort) ? agySplit.effort : (fam.defaultEffort || fam.efforts[0] || ''))
              : (role.effort || '');
            role.effort = nextEff;
            role.model = composeAgyModelId(v, nextEff);
            dirty = true;
            render();
            return;
          }
          role.model = v;
          customModelInput.value = v;
          dirty = true;
        }),
      ),
      el(
        doc,
        'label',
        {className: 'tm-field'},
        el(doc, 'span', {className: 'tm-field-label'}, '自定义模型 ID（可手填新模型）'),
        customModelInput,
      ),
      el(
        doc,
        'label',
        {className: 'tm-field'},
        el(doc, 'span', {className: 'tm-field-label'}, '思考深度'),
        makeSelect(doc, effortOptionsForRole, currentEffortVal, (v) => {
          role.effort = v;
          if (isAgy && agySplit.base) {
            role.model = composeAgyModelId(agySplit.base, v);
            customModelInput.value = role.model;
          }
          dirty = true;
        }),
      ),
    );
    card.append(row3);

    // Row 3b: Session context policy and level
    const policyRow = el(
      doc,
      'label',
      {className: 'tm-field tm-field-full'},
      el(doc, 'span', {className: 'tm-field-label'}, '会话上下文策略'),
      makeSelect(
        doc,
        SESSION_POLICY_OPTIONS,
        normalizeSessionPolicy(role.session_policy),
        (v) => {
          role.session_policy = normalizeSessionPolicy(v);
          dirty = true;
        },
        'cn-select',
        {
          name: 'session_policy',
          dataset: {roleField: 'session_policy'},
        },
      ),
    );
    const levelField = el(
      doc,
      'label',
      {className: 'tm-field'},
      el(doc, 'span', {className: 'tm-field-label'}, '能力职级'),
      makeSelect(doc, TEAM_LEVEL_OPTIONS, role.level, (v) => {
        role.level = v;
        dirty = true;
        render();
      }, 'cn-select', {name: 'level', dataset: {roleField: 'level'}}),
    );
    card.append(el(doc, 'div', {className: 'tm-grid-2'}, policyRow, levelField));

    // Row 4: Generic switches
    const switches = el(
      doc,
      'div',
      {className: 'tm-switches'},
      el(
        doc,
        'label',
        {className: 'tm-check'},
        el(doc, 'input', {
          type: 'checkbox',
          checked: role.enabled !== false,
          on: {
            change: (e) => {
              const enabledCount = preset.roles.filter((x) => x.enabled !== false).length;
              if (!e.target.checked && enabledCount <= 1) {
                e.target.checked = true;
                return;
              }
              role.enabled = e.target.checked;
              dirty = true;
              render();
            },
          },
        }),
        '启用此角色（关闭时本编队不调度该角色）',
      ),
      el(
        doc,
        'label',
        {className: 'tm-check'},
        el(doc, 'input', {
          type: 'checkbox',
          dataset: {roleField: 'manual_only'},
          checked: role.manual_only === true,
          on: {
            change: (e) => {
              if (e.target.checked) role.manual_only = true;
              else delete role.manual_only;
              dirty = true;
              render();
            },
          },
        }),
        '仅手动 @ 触发（平时不自动调度，主控与后台审查不可委派）',
      ),
      el(
        doc,
        'label',
        {className: 'tm-check'},
        el(doc, 'input', {
          type: 'checkbox',
          checked: Boolean(role.can_delegate),
          on: {
            change: (e) => {
              role.can_delegate = e.target.checked;
              dirty = true;
            },
          },
        }),
        el(doc, 'span', {}, '允许发起委派（可调度其他角色）'),
      ),
      el(
        doc,
        'label',
        {className: 'tm-check'},
        el(doc, 'input', {
          type: 'checkbox',
          checked: Boolean(role.review_gate),
          on: {
            change: (e) => {
              role.review_gate = e.target.checked;
              dirty = true;
            },
          },
        }),
        el(doc, 'span', {}, '开启质检打回门禁（不通过时自动打回上一棒返修）'),
      ),
      preset.mode === 'pipeline' && rIdx < preset.roles.length - 1
        ? el(
          doc,
          'label',
          {className: 'tm-check'},
          el(doc, 'input', {
            type: 'checkbox',
            checked: Boolean(role.pause_after),
            on: {
              change: (e) => {
                role.pause_after = e.target.checked;
                dirty = true;
              },
            },
          }),
          el(doc, 'span', {}, '本阶段完成后暂停等我确认再进入下一棒'),
        )
        : null,
    );
    card.append(switches);

    // Row 5: Prompt
    card.append(
      el(
        doc,
        'label',
        {className: 'tm-field tm-field-full'},
        el(doc, 'span', {className: 'tm-field-label'}, '职责说明与系统提示词（完全自由定义）'),
        el(doc, 'textarea', {
          className: 'cn-input tm-textarea',
          rows: 2,
          value: role.prompt || '',
          placeholder: '定义该角色的专长、边界与输出要求…',
          on: {
            input: (e) => {
              role.prompt = e.target.value;
              dirty = true;
            },
          },
        }),
      ),
    );

    return card;
  }

  function destroyEffectivenessView() {
    if (effectivenessView) {
      effectivenessView.destroy();
      effectivenessView = null;
    }
    effectivenessHost = null;
  }

  function renderSubtabs() {
    const items = [
      ['config', '编队配置'],
      ['effectiveness', '实效体检'],
    ];
    return el(
      doc,
      'div',
      {className: 'tm-subtabs', attrs: {role: 'tablist', 'aria-label': '多 Agent 编队视图切换'}},
      ...items.map(([id, label]) => el(
        doc,
        'button',
        {
          type: 'button',
          className: `tm-subtab-btn${activeSubtab === id ? ' is-active' : ''}`,
          dataset: {subtab: id},
          attrs: {role: 'tab', 'aria-selected': activeSubtab === id ? 'true' : 'false'},
          on: {
            click: () => {
              if (activeSubtab === id) return;
              activeSubtab = id;
              render();
            },
          },
        },
        label,
      )),
    );
  }

  function render() {
    if (!rootEl) return;
    destroyEffectivenessView();
    clear(rootEl);

    const header = el(
      doc,
      'div',
      {className: 'cn-section-head'},
      el(doc, 'h3', {className: 'cn-section-title'}, '多 Agent 协同编队'),
      el(
        doc,
        'p',
        {className: 'cn-section-desc'},
        '自由定义角色人设、宿主 Harness 通道与指定模型，底层零写死角色逻辑；所有客户端通过中央账本增量共享同一份上下文与工作区文件。',
      ),
    );
    rootEl.append(header);
    rootEl.append(renderSubtabs());

    if (activeSubtab === 'effectiveness') {
      effectivenessHost = el(doc, 'div', {className: 'tm-eff-host', dataset: {subtabPanel: 'effectiveness'}});
      rootEl.append(effectivenessHost);
      effectivenessView = createTeamsEffectivenessView({net, doc, isRelay, onNotify});
      effectivenessView.mount(effectivenessHost);
      return;
    }

    if (banner) {
      rootEl.append(noticeBox(doc, banner.text, banner.tone || 'info'));
    }

    if (loading && !initialized) {
      rootEl.append(el(doc, 'div', {className: 'cn-empty'}, '正在读取多 Agent 编队配置…'));
      return;
    }

    // Preset selector strip + top toolbar
    const strip = el(doc, 'div', {className: 'tm-preset-bar'});
    const pills = el(doc, 'div', {className: 'tm-preset-pills'});
    let activePillBtn = null;
    presets.forEach((p, idx) => {
      const btn = el(
        doc,
        'button',
        {
          type: 'button',
          className: `tm-preset-pill${idx === activePresetIdx ? ' is-active' : ''}`,
          dataset: {presetId: p.id || String(idx)},
          on: {
            click: () => {
              activePresetIdx = idx;
              banner = null;
              render();
            },
          },
        },
        p.name || `编队 ${idx + 1}`,
      );
      if (idx === activePresetIdx) activePillBtn = btn;
      pills.append(btn);
    });
    strip.append(pills);

    const actions = el(
      doc,
      'div',
      {className: 'tm-preset-actions'},
      el(
        doc,
        'button',
        {
          type: 'button',
          className: 'cn-btn cn-btn-sm',
          dataset: {action: 'new-team-preset'},
          on: {
            click: () => {
              const nextIdx = presets.length + 1;
              presets.push({
                id: `preset-${Date.now().toString(36)}`,
                name: `自定义编队 ${nextIdx}`,
                description: '',
                mode: 'pipeline',
                coordinator_role: 'agent-1',
                entry_role: '',
                max_hops: 6,
                max_revisions: 2,
                max_role_cycles: 3,
                stage_budget_minutes: 90,
                stage_budget_uncached_tokens: 10_000_000,
                final_gate: defaultFinalGate(),
                research_route: defaultResearchRoute(),
                roles: [makeBlankRole(1), makeBlankRole(2)],
              });
              activePresetIdx = presets.length - 1;
              dirty = true;
              render();
            },
          },
        },
        '＋ 新建编队',
      ),
      presets[activePresetIdx]
        ? el(
          doc,
          'button',
          {
            type: 'button',
            className: 'cn-btn cn-btn-sm',
            dataset: {action: 'clone-team-preset'},
            on: {
              click: () => {
                const copy = deepClone(presets[activePresetIdx]);
                copy.id = `preset-${Date.now().toString(36)}`;
                copy.name = `${copy.name}（副本）`;
                presets.push(copy);
                activePresetIdx = presets.length - 1;
                dirty = true;
                render();
              },
            },
          },
          '克隆编队',
        )
        : null,
      presets.length > 1
        ? el(
          doc,
          'button',
          {
            type: 'button',
            className: 'cn-btn cn-btn-sm',
            dataset: {action: 'delete-team-preset'},
            on: {
              click: () => {
                presets.splice(activePresetIdx, 1);
                activePresetIdx = Math.max(0, activePresetIdx - 1);
                dirty = true;
                render();
              },
            },
          },
          '删除当前',
        )
        : null,
      el(
        doc,
        'button',
        {
          type: 'button',
          className: 'cn-btn cn-btn-sm',
          disabled: saving,
          dataset: {action: 'reset-team-presets'},
          on: {click: () => resetDefaults()},
        },
        '恢复出厂推荐预设',
      ),
    );
    strip.append(actions);
    rootEl.append(strip);

    const active = presets[activePresetIdx];
    if (!active) {
      rootEl.append(el(doc, 'div', {className: 'cn-empty'}, '暂无编队，请点击上方「＋ 新建编队」或「恢复出厂推荐预设」。'));
      return;
    }

    // Active Preset metadata card
    const enabledRoles = active.roles.filter((r) => r.enabled !== false);
    const roleOptions = enabledRoles.map((r) => [r.mention, `${r.name} (@${r.mention})${r.level ? ` 【${r.level}】` : ''}`]);
    const coordinator = findEnabledRole(enabledRoles, active.coordinator_role)
      || enabledRoles.find((r) => r.can_delegate) || enabledRoles[0];
    const entryRole = findEnabledRole(enabledRoles, active.entry_role);
    const metaCard = el(
      doc,
      'div',
      {className: 'cn-card tm-meta-card'},
      el(
        doc,
        'div',
        {className: 'tm-grid-2'},
        el(
          doc,
          'label',
          {className: 'tm-field'},
          el(doc, 'span', {className: 'tm-field-label'}, '编队名称'),
          el(doc, 'input', {
            type: 'text',
            className: 'cn-input',
            value: active.name || '',
            on: {
              input: (e) => {
                active.name = e.target.value;
                if (activePillBtn) activePillBtn.textContent = active.name || `编队 ${activePresetIdx + 1}`;
                dirty = true;
              },
            },
          }),
        ),
        el(
          doc,
          'label',
          {className: 'tm-field'},
          el(doc, 'span', {className: 'tm-field-label'}, '协作流转模式'),
          makeSelect(
            doc,
            [
              ['pipeline', '固定顺序流水线（按角色顺序接力 + 支持打回返修与人工卡点）'],
              ['dynamic', '智能主控动态委派（主控按需点名呼叫其他角色协同）'],
            ],
            active.mode || 'pipeline',
            (v) => {
              active.mode = v;
              dirty = true;
              render();
            },
          ),
        ),
      ),
      el(
        doc,
        'label',
        {className: 'tm-field tm-field-full'},
        el(doc, 'span', {className: 'tm-field-label'}, '适用场景备注（选填）'),
        el(doc, 'input', {
          type: 'text',
          className: 'cn-input',
          value: active.description || '',
          placeholder: '简要描述这套编队适合什么任务…',
          on: {
            input: (e) => {
              active.description = e.target.value;
              dirty = true;
            },
          },
        }),
      ),
      active.mode === 'dynamic' ? el(
        doc,
        'div',
        {className: 'tm-grid-2'},
        el(
          doc,
          'label',
          {className: 'tm-field'},
          el(doc, 'span', {className: 'tm-field-label'}, '最高总控角色'),
          makeSelect(doc, roleOptions, coordinator?.mention || '', (v) => {
            active.coordinator_role = v;
            dirty = true;
          }, 'cn-select', {dataset: {teamField: 'coordinator_role'}}),
        ),
        el(
          doc,
          'label',
          {className: 'tm-field'},
          el(doc, 'span', {className: 'tm-field-label'}, '默认首接入口'),
          makeSelect(doc, [['', '同最高总控'], ...roleOptions], entryRole?.mention || '', (v) => {
            active.entry_role = v;
            dirty = true;
          }, 'cn-select', {dataset: {teamField: 'entry_role'}}),
        ),
      ) : el(
        doc,
        'div',
        {className: 'tm-field'},
        el(doc, 'span', {className: 'tm-field-label'}, '流水线说明'),
        el(doc, 'div', {className: 'tm-static-hint'}, '按下方第 1 棒 → 第 N 棒依次执行；对话中仍可随时用 @角色 单独追问'),
      ),
      el(
        doc,
        'div',
        {className: 'tm-grid-3'},
        el(
          doc,
          'label',
          {className: 'tm-field', title: '有实际产出的推进波次不计入该预算；仅失败、空写或返修波次扣减，1–40 波'},
          el(doc, 'span', {className: 'tm-field-label'}, '非产出波次预算（有效产出免扣）'),
          el(doc, 'input', {
            type: 'number',
            className: 'cn-input',
            min: 1,
            max: 40,
            value: active.max_hops ?? 20,
            on: {
              input: (e) => {
                const v = Number(e.target.value.trim() || NaN);
                active.max_hops = Number.isFinite(v) ? Math.max(1, Math.min(40, Math.round(v))) : 20;
                dirty = true;
              },
            },
          }),
        ),
        el(
          doc,
          'label',
          {className: 'tm-field'},
          el(doc, 'span', {className: 'tm-field-label'}, '连续无进展熔断上限（0=不限）'),
          el(doc, 'input', {
            type: 'number',
            className: 'cn-input',
            min: 0,
            max: 20,
            value: active.max_role_cycles ?? 3,
            on: {
              input: (e) => {
                const v = Number(e.target.value.trim() || NaN);
                active.max_role_cycles = Number.isFinite(v) ? Math.max(0, Math.min(20, Math.round(v))) : 3;
                dirty = true;
              },
            },
          }),
        ),
        el(
          doc,
          'label',
          {className: 'tm-field'},
          el(doc, 'span', {className: 'tm-field-label'}, '评审打回最大自动返修轮数'),
          el(doc, 'input', {
            type: 'number',
            className: 'cn-input',
            min: 0,
            max: 5,
            value: active.max_revisions ?? 2,
            on: {
              input: (e) => {
                active.max_revisions = Number(e.target.value) ?? 2;
                dirty = true;
              },
            },
          }),
        ),
      ),
    );
    metaCard.append(el(doc, 'div', {className: 'tm-grid-3'},
      ...[
        ['stage_budget_minutes', '阶段时长提醒（分钟，仅提醒不暂停，0=关闭）', 1440, 1, 90, 1],
        ['stage_budget_uncached_tokens', '阶段非缓存输入硬停上限（M，0=不限）', 100, 0.5, 10_000_000, 1_000_000],
      ].map(([field, label, max, step, fallback, scale]) => el(doc, 'label', {className: 'tm-field'},
        el(doc, 'span', {className: 'tm-field-label'}, label),
        el(doc, 'input', {
          type: 'number', className: 'cn-input', dataset: {teamField: field},
          min: 0, max, step, value: (active[field] ?? fallback) / scale,
          on: {input: (e) => {
            const v = Number(e.target.value.trim() || NaN);
            active[field] = Number.isFinite(v) ? Math.max(0, Math.min(max * scale, Math.round(v * scale))) : fallback;
            dirty = true;
          }},
        }),
      )),
    ));
    if (active.mode === 'dynamic') {
      metaCard.append(renderFinalGateEditor(doc, active, () => { dirty = true; }));
      metaCard.append(renderResearchRouteEditor(doc, active, () => { dirty = true; }));
    }
    metaCard.append(renderChannelPolicy(active));
    rootEl.append(metaCard);

    // Role list section
    const rolesWrap = el(doc, 'div', {className: 'tm-roles-list'});
    active.roles.forEach((role, rIdx) => {
      rolesWrap.append(renderRoleEditorCard(active, role, rIdx));
    });
    rootEl.append(rolesWrap);

    // Add role footer + Save button
    const addRoleBar = el(doc, 'div', {className: 'tm-footer-bar'});
    const addLeft = el(doc, 'div', {className: 'tm-add-group'});
    if (roleLibrary.length) {
      const libSelect = el(doc, 'select', {
        className: 'cn-select tm-lib-select',
        on: {
          change: () => {
            const picked = roleLibrary[Number(libSelect.value)];
            if (!picked) return;
            const cloned = deepClone(picked);
            cloned.session_policy = normalizeSessionPolicy(cloned.session_policy);
            const existingMentions = new Set(active.roles.map((r) => r.mention.toLowerCase()));
            if (existingMentions.has(cloned.mention.toLowerCase())) {
              cloned.mention = `${cloned.mention}-${active.roles.length + 1}`;
              cloned.id = `${cloned.id}-${active.roles.length + 1}`;
            }
            active.roles.push(cloned);
            dirty = true;
            render();
          },
        },
      });
      libSelect.append(el(doc, 'option', {value: ''}, '＋ 从角色原型库快速添加…'));
      roleLibrary.forEach((tpl, idx) => {
        libSelect.append(el(doc, 'option', {value: String(idx)}, `${tpl.name} (@${tpl.mention} · ${tpl.host})${tpl.level ? ` 【${tpl.level}】` : ''}`));
      });
      addLeft.append(libSelect);
    }
    addLeft.append(
      el(
        doc,
        'button',
        {
          type: 'button',
          className: 'cn-btn',
          dataset: {action: 'add-blank-role'},
          on: {
            click: () => {
              active.roles.push(makeBlankRole(active.roles.length + 1));
              dirty = true;
              render();
            },
          },
        },
        '＋ 新建空白自定义角色',
      ),
    );

    const saveBtn = el(
      doc,
      'button',
      {
        type: 'button',
        className: 'cn-btn cn-btn-primary',
        disabled: saving,
        dataset: {action: 'save-teams-catalog'},
        on: {click: () => persistAll()},
      },
      saving ? '正在保存…' : (dirty ? '保存全部编队配置 *' : '保存全部编队配置'),
    );
    addRoleBar.append(addLeft, saveBtn);
    rootEl.append(addRoleBar);
  }

  return {
    mount(container) {
      rootEl = container;
      initialized = false;
      dirty = false;
      activeSubtab = 'config';
      destroyEffectivenessView();
      return Promise.all([load({silent: false})]);
    },
    refresh() {
      if (activeSubtab === 'effectiveness' && effectivenessView) {
        return Promise.all([effectivenessView.refresh({silent: true})]);
      }
      return Promise.all([load({silent: true})]);
    },
    destroy() {
      destroyEffectivenessView();
      rootEl = null;
    },
  };
}
