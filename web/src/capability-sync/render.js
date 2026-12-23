import {el, formatBytes, formatTimestamp, tr, HOST_DISPLAY_NAMES} from '../settings/dom.js';

export const SCOPES = ['company', 'personal'];
export const TABS = {overview: '同步总览', assets: '我的能力', setup: '仓库与设置'};
export const SCOPE_LABELS = {company: '公司工作包', personal: '个人通用包', upstream_cli: '上游托管'};
export const SWITCHES = {
  enabled: '启用能力同步', auto_sync: '全自动同步',
  cli_auto_align: 'CLI 自动对齐', global_rules_enabled: '全局规则同步',
};
export const UNAVAILABLE = '未接入 / 不可见';
export const REMOTE_NOTICE = '远程管理目标电脑 · 以下操作将直接作用于目标电脑';
export const READ_ONLY = '当前视图为只读，不能执行能力同步操作。';

const KINDS = {skill: 'Skill', plugin: '插件', cli: 'CLI', rule: '全局规则'};
const GROUPS = {skills: 'skill', plugins: 'plugin', clis: 'cli', rules: 'rule'};
const QUARANTINE_REASONS = {
  unattributed: '未标注归属仓库，请选择归公司仓或个人仓',
  divergent_sources: '多个宿主目录内容不一致，请先确认版本',
  scope_unavailable: '所属仓库尚未在本机启用',
  canonical_removed: '远端已删除该项，请确认重新纳管或忽略',
  safety_gate: '未通过同步安全门禁',
};
const FRIENDLY_REASONS = {
  branch_protected: '远端状态分支受保护，本机已同步但暂未向其他电脑同步状态',
  push_failed: '状态暂未上报至远端，本机同步不受影响',
  unmanaged_plugin: '目标电脑已有同名插件且内容不同，为防覆盖暂未自动接管',
  simultaneous_edits: '本机与远端同时修改，需确认保留版本',
  local_edit: '本机有未同步修改', cli_missing: '尚未安装', cli_outdated: '版本偏旧待升级',
  login_required: '需要在本机登录', cli_ready: '',
};
const friendlyReason = value => FRIENDLY_REASONS[value] ?? QUARANTINE_REASONS[value]
  ?? (typeof value === 'string' && /[\u3400-\u9fff]/.test(value) ? value : value ? '需要检查该能力的配置或同步状态' : '');
const BOUNDARIES = {
  session_start: '启动会话时加载', current_session: '当前会话加载',
  session_start_or_manual_reload: '启动会话或手动刷新时加载',
  unknown: '待验证', new_session: '新会话生效', reload: '刷新后生效',
  explicit_refresh: '刷新后生效', explicit_catalog_refresh: '技能列表显式刷新后更新',
  restart: '重启宿主后生效', next_turn: '下一轮生效', every_turn: '每轮重新读取',
  new_session_recommended: '建议新开会话验证', hot_reload: '自动加载',
};
const HEALTH = {
  ok: ['健康', 'ok'], healthy: ['健康', 'ok'], aligned: ['已对齐', 'ok'],
  synced: ['已同步', 'ok'], ready: ['健康', 'ok'], auth_required: ['需要登录', 'warn'], pending: ['待处理', 'warn'], outdated: ['待升级', 'warn'],
  missing: ['未安装', 'warn'], failed: ['失败', 'error'], blocked: ['已拦截', 'error'],
  error: ['异常', 'error'], unavailable: [UNAVAILABLE, 'neutral'],
};
const rows = value => Array.isArray(value) ? value : [];
export const records = value => Array.isArray(value) ? value
  : value && typeof value === 'object' ? Object.values(value) : [];
const display = value => typeof value === 'string' || typeof value === 'number' ? value : '—';
const count = value => Math.max(0, Number(Array.isArray(value) ? value.length : value) || 0);
const time = value => formatTimestamp(typeof value === 'string' && /T/.test(value) ? Date.parse(value) : value);
const meaningfulDescription = asset => {
  const normalize = value => (value || '').trim().replace(/^Use (?:this (?:skill )?)?when (?:a|the) user (?:asks|wants) to\s+/i, '').replace(/[。.!！?？…]+$/, '').toLowerCase();
  const summary = normalize(asset.summary), description = normalize(asset.description);
  return Boolean(description && (asset.summary?.endsWith('…') || (description.length > summary.length + 8 && !description.endsWith(summary))));
};
const shortVersion = value => typeof value === 'string' ? value.slice(0, 12) : '—';
export const visibleRepo = repo => repo?.available === true || (repo?.available == null && repo?.status === 'available');

function scopeVisible(state, scope) {
  return !SCOPES.includes(scope) || visibleRepo(state.repos?.[scope]);
}

function renderView({document: doc, i18n, readonly, busy, action}) {
  const t = (key, fallback) => tr(i18n, `capabilitySync.${key}`, undefined, fallback);
  const node = (tag, opts, ...children) => el(doc, tag, opts, ...children);
  const p = (text, className = 'cap-sync-muted') => node('p', {text, className});
  const actions = (...children) => node('div', {className: 'cap-sync-actions'}, ...children);
  const card = (title, ...children) => node('section', {className: 'cap-sync-card'},
    node('h3', {text: title}), ...children);
  const button = (text, click, {write = true, disabled = false, ...opts} = {}) => node('button', {
    type: 'button', className: 'cn-btn cn-btn-secondary', text,
    disabled: disabled || (write && (readonly || busy)), on: {click}, ...opts,
  });
  const command = (text, path, data, options) => button(text, () => action(path, data), options);
  const pill = (text, tone = 'neutral', opts = {}) => node('span', {
    ...opts,
    className: 'cap-sync-pill', dataset: {tone}, text,
  });
  const health = value => {
    const [label, tone] = Object.hasOwn(HEALTH, value) ? HEALTH[value] : [value ? '待检查' : '待体检', 'neutral'];
    return pill(label, tone);
  };
  const list = (items, empty, renderItem) => items.length
    ? node('ul', {className: 'cap-sync-list'}, ...items.map(renderItem))
    : p(empty);
  const item = (name, detail, ...controls) => node('li', {className: 'cap-sync-item'},
    node('div', {}, node('strong', {text: name}), detail), ...controls);
  const field = (label, control, labelClass) => node('label', {className: 'cap-sync-field'},
    node('span', {text: label, className: labelClass}), control);
  const fieldOpts = {disabled: readonly || busy, className: 'cn-input'};
  const check = (label, value, change) => node('label', {className: 'cap-sync-check'},
    node('input', {type: 'checkbox', checked: value === true, disabled: readonly || busy,
      on: {change: event => change(event.target.checked)}}), node('span', {text: label}));
  const select = (options, value, change) => {
    const control = node('select', {...fieldOpts, on: {change: event => change(event.target.value)}},
      ...options.map(([key, label, disabled]) => node('option', {value: key, text: label, disabled})));
    control.value = value;
    return control;
  };
  return {t, node, p, actions, card, button, command, pill, health, list, item, field, fieldOpts, check, select};
}

export function renderCapabilitySync(tab, state, ui) {
  const view = renderView(ui);
  if (tab === 'assets') return renderAssets(state, ui, view);
  if (tab === 'setup') return renderSetup(state, ui, view);
  return renderOverview(state, ui, view);
}

function boundaryLines(matrix) {
  return Object.entries(matrix || {}).flatMap(([host, info]) => {
    const boundaries = typeof info === 'string' || info?.boundary ? [['skill', info]] : Object.entries(info || {});
    return boundaries.map(([kind, value]) => {
      if (kind === 'skill_symlink_dedup' || !value || (!value.boundary && typeof value !== 'string')) return '';
      const boundary = value.boundary || value;
      const label = Object.hasOwn(BOUNDARIES, boundary) ? BOUNDARIES[boundary] : boundary;
      const hostName = Object.hasOwn(HOST_DISPLAY_NAMES, host) ? HOST_DISPLAY_NAMES[host] : host;
      const kindName = kind === 'global_rules' ? KINDS.rule : Object.hasOwn(KINDS, kind) ? KINDS[kind] : kind;
      return `${hostName} ${kindName} · ${label}`;
    }).filter(Boolean);
  });
}

function renderOverview(state, ui, v) {
  const {node, p, card, command, pill, button, list, item} = v;
  const packs = SCOPES.map(scope => {
    const repo = state.repos?.[scope];
    if (!visibleRepo(repo)) {
      const canSync = state.config?.enabled && state.config.repos?.[scope]?.enabled;
      return node('section', {className: 'cap-sync-card'},
        node('div', {className: 'cap-sync-pack-heading'}, node('h3', {text: SCOPE_LABELS[scope]}), pill(UNAVAILABLE)),
        canSync ? command('立即同步', 'sync', {scope}) : null);
    }
    const numbers = [['skills', 'Skill'], ['plugins', '插件'], ['clis', 'CLI']].map(([kind, label]) => {
      const total = repo[`${kind}_count`] ?? rows(state.inventory?.[kind]).filter(asset => asset.scope === scope).length;
      return total ? `${total} 个 ${label}` : '';
    }).filter(Boolean).join(' · ') || '暂无能力';
    const problem = count(repo.blocked) || repo.last_error;
    return node('section', {className: 'cap-sync-card'},
      node('div', {className: 'cap-sync-pack-heading'}, node('h3', {text: SCOPE_LABELS[scope]}),
        pill(problem ? '有异常' : repo.files_synced ? '已同步' : '待同步', problem ? 'error' : repo.files_synced ? 'ok' : 'warn')),
      p(numbers, 'cap-sync-pack-count'), p(`${state.config?.auto_sync ? '全自动同步' : '手动同步'} · 上次同步 ${time(repo.synced_at)}`),
      count(repo.pending_publish) ? pill(`待发布 ${count(repo.pending_publish)}`, 'warn') : null,
      count(repo.blocked) ? pill(`门禁拦截 ${count(repo.blocked)}`, 'error') : null,
      repo.status_publish_error ? p(friendlyReason(repo.status_publish_error), 'cap-sync-status-notice') : null,
      v.actions(command('立即同步', 'sync', {scope}, {disabled: state.config?.enabled === false}),
        button('查看能力', () => ui.viewScope(scope), {write: false})));

  });
  const visibleScopes = SCOPES.filter(scope => scopeVisible(state, scope));
  const devices = visibleScopes.length ? rows(state.devices).filter(device => (
    visibleScopes.some(scope => visibleRepo(device.repos?.[scope]))
  )) : [];
  const selected = devices.find(device => device.device_id === ui.selectedDevice);
  const headers = ['电脑', '公司工作包', '个人通用包', 'Skill 与插件', 'CLI 工具', '最近同步'];
  const assetRows = (data, fields = Object.keys(GROUPS)) => fields.flatMap(field => rows(data?.[field])
    .filter(asset => scopeVisible(state, asset.scope))
    .map(asset => ({...asset, kind: GROUPS[field]})));
  const healthSummary = (assets, empty) => {
    if (!assets.length) return p(empty);
    const healthy = assets.filter(asset => Object.hasOwn(HEALTH, asset.status) && HEALTH[asset.status][1] === 'ok').length;
    const errors = assets.filter(asset => Object.hasOwn(HEALTH, asset.status) && HEALTH[asset.status][1] === 'error').length;
    return pill(healthy === assets.length ? `全部正常（${assets.length} 项）` : `${healthy}/${assets.length}${errors ? ` · ${errors} 项异常` : ''}`,
      errors ? 'error' : healthy === assets.length ? 'ok' : 'warn');
  };
  const cell = content => node('td', {}, content);
  const reports = device => visibleScopes.map(scope => device.repos?.[scope]).filter(visibleRepo);
  const deviceAssets = (device, fields) => {
    const direct = assetRows(device, fields);
    if (direct.length) return direct;
    return reports(device).flatMap(repo => assetRows(repo, fields));
  };
  const deviceBoundaries = device => [...new Set([
    ...boundaryLines(device.host_reload_boundary),
    ...reports(device).flatMap(repo => boundaryLines(repo.host_reload_boundary)),
  ])];
  const hubSummary = device => {
    const assets = deviceAssets(device, ['skills', 'plugins']);
    if (assets.length) return healthSummary(assets, '待上报');
    const snapshots = reports(device);
    const skills = snapshots.reduce((total, repo) => total + count(repo.skills_count), 0);
    const plugins = snapshots.reduce((total, repo) => total + count(repo.plugins_count), 0);
    const projection = snapshots.every(repo => repo.projection_ok === true);
    return skills || plugins ? pill(`${skills} Skill · ${plugins} 插件`, projection ? 'ok' : 'warn') : p('待上报');
  };
  const cliSummary = device => {
    const assets = deviceAssets(device, ['clis']);
    if (assets.length) return healthSummary(assets, '待体检');
    const statuses = {};
    for (const repo of reports(device)) {
      for (const [key, value] of Object.entries(repo.cli_health || {})) {
        if (Object.hasOwn(HEALTH, key)) statuses[key] = (statuses[key] || 0) + count(value);
      }
    }
    const pills = Object.entries(statuses).map(([key, total]) => pill(`${HEALTH[key][0]} ${total}`, HEALTH[key][1]));
    return pills.length ? pills : p('待体检');
  };
  const matrix = devices.length ? node('div', {className: 'cap-sync-table-wrap', attrs: {tabindex: '0', 'aria-label': '各电脑同步状态'}},
    node('table', {className: 'cap-sync-table', attrs: {'aria-label': '各电脑同步状态'}},
      node('thead', {}, node('tr', {}, ...headers.map(text => node('th', {text, attrs: {scope: 'col'}})))),
      node('tbody', {}, ...devices.map(device => node('tr', {dataset: {selected: selected === device}},
        node('th', {attrs: {scope: 'row'}},
          button(display(device.device_name || device.name || device.device_id), () => ui.selectDevice(device.device_id),
            {write: false, className: 'cap-sync-device', attrs: {'aria-expanded': selected === device}}),
          device.device_id && device.device_id === state.device_id ? p('本机') : null),
        ...SCOPES.map(scope => {
          const repo = device.repos?.[scope];
          const visible = scopeVisible(state, scope) && visibleRepo(repo);
          return cell(node('div', {className: 'cap-sync-status-cell'}, pill(visible ? repo.files_synced ? '已同步' : '待同步' : UNAVAILABLE,
            visible ? repo.files_synced ? 'ok' : 'warn' : 'neutral',
            visible && repo.files_synced ? {attrs: {title: shortVersion(repo.files_synced)}} : {}),
            visible && repo.status_publish_error ? p(friendlyReason(repo.status_publish_error), 'cap-sync-status-notice') : null));
        }),
        cell(hubSummary(device)),
        cell(cliSummary(device)),
        cell(time(device.heartbeat_at || device.last_seen_at || device.timestamp)),
      ))))) : p('暂无可见电脑的同步状态');
  const drawer = selected ? node('aside', {className: 'cap-sync-drawer', attrs: {'aria-label': '单机详情'}},
    node('div', {className: 'cap-sync-actions'},
      node('h3', {text: `${display(selected.device_name || selected.name || selected.device_id)} · 单机详情`}),
      button('关闭详情', () => ui.selectDevice(null), {write: false})),
    p(`架构：${display(selected.arch || selected.architecture || reports(selected)[0]?.arch)}`),
    node('details', {className: 'cap-sync-tech-details'}, node('summary', {text: '各 AI 工具生效时机'}),
      ...deviceBoundaries(selected).map(line => p(line))),
    reports(selected).some(repo => repo.details_truncated) ? p('该电脑仅上报了部分资产明细。') : null,
    list(deviceAssets(selected).sort((a, b) => Number(b.status === 'error') - Number(a.status === 'error')), '该电脑尚未上报逐项状态', asset => item(`${KINDS[asset.kind]} · ${display(asset.name)}`,
      node('div', {className: 'cap-sync-item-meta'},
        ...[Object.values(state.inventory || {}).flatMap(records).find(row => row.name === asset.name && row.scope === asset.scope)?.summary,
          friendlyReason(asset.reason || asset.error)].filter(Boolean).map(text => p(text))), v.health(asset.status))),
  ) : null;
  return node('div', {className: 'cap-sync-view'}, node('div', {className: 'cap-sync-packs'}, ...packs),
    card('各电脑同步状态', matrix, drawer),
    node('details', {className: 'cap-sync-tech-details'}, node('summary', {text: '技术详情（同步版本号与各 AI 工具生效时机）'}),
      ...visibleScopes.map(scope => p(`${SCOPE_LABELS[scope]} · ${shortVersion(state.repos[scope].version)}`)),
      ...boundaryLines(state.host_reload_boundary).map(line => p(line))));
}

function renderAssets(state, ui, v) {
  const {node, p, card, actions, button, command, list, item, health, field, fieldOpts, select} = v;
  const {dedup = {}, inventory = state, conflicts} = state;
  const quarantine = records(state.quarantine).filter(asset => scopeVisible(state, asset.scope));
  const duplicateCount = dedup.duplicate_count ?? inventory.duplicate_groups?.length;
  const create = ui.skill;
  const eligible = SCOPES.filter(scope => state.config?.repos?.[scope]?.enabled || scopeVisible(state, scope));
  const chooseScope = select([['', '选择归属仓'], ...eligible.map(scope => [scope, SCOPE_LABELS[scope]])],
    create.scope, value => { create.scope = value; });
  const input = (label, key, tag, options) => field(label, node(tag, {...fieldOpts, ...options,
    value: create[key], on: {input: event => { create[key] = event.target.value; }}}));
  const newSkill = node('form', {className: 'cap-sync-form', on: {submit: event => {
    event.preventDefault();
    if (eligible.includes(create.scope) && create.name.trim() && create.content.trim()) {
      return ui.action('skills/create', {...create, name: create.name.trim()});
    }
    ui.feedback('请选择仓库并填写名称与初始内容。');
  }}},
  field('归属仓', chooseScope), input('Skill 名称', 'name', 'input', {type: 'text'}),
  input('初始内容', 'content', 'textarea', {rows: 4}),
  actions(node('button', {type: 'submit', className: 'cn-btn cn-btn-primary', text: '创建并同步',
    disabled: ui.readonly || ui.busy || !eligible.length}), button('取消', () => ui.toggleCreate(), {write: false})));
  const localDedup = card('本地存量重复 Skill',
    p(`存量重复项 ${duplicateCount == null ? '待扫描' : count(duplicateCount)} · 已清理 ${count(dedup.cleaned_count)} 项 · 生效目录释放 ${formatBytes(dedup.released_bytes)}`),
    !ui.readonly && (dedup.backup_paths?.length || dedup.backup_path)
      ? node('details', {className: 'cap-sync-tech-details'}, node('summary', {text: '查看备份位置'}),
        ...(dedup.backup_paths?.length ? dedup.backup_paths : [dedup.backup_path]).map(path => p(path))) : null,
    ...rows(dedup.scope_collisions).map(conflict => p(`双仓同名冲突 · ${display(conflict.asset)}`)),
    rows(dedup.errors).length ? p(`清理异常 ${dedup.errors.length} 项`) : null,
    ...rows(dedup.divergent_conflicts).map(conflict => {
      const copy = `${display(conflict.name)} · ${display(conflict.host)}`;
      return p(conflict.displaced === false ? `保留差异副本 · ${copy}`
        : `已移出差异副本并收敛至唯一源 · ${copy}（原件已备份至宿主目录外）`);
    }),
    command('一键收敛清理（仅留 Tower 唯一源）', 'dedup', {}));
  const classification = card('待归类隔离区',
    list(records(quarantine), '暂无待归类 Skill', asset => item(display(asset.title || asset.name),
      node('div', {className: 'cap-sync-item-meta'},
        ...[asset.summary, friendlyReason(asset.reason)].filter(Boolean).map(text => p(text))),
      actions(...SCOPES.map((scope, index) => command(['归公司仓', '归个人仓'][index], 'quarantine/resolve',
        {name: asset.name, scope}, {disabled: !eligible.includes(scope)})),
      command('忽略', 'quarantine/resolve', {name: asset.name, action: 'ignore'})))));
  const conflictList = card('同步冲突',
    list(records(conflicts).filter(asset => scopeVisible(state, asset.scope)), '暂无同步冲突', asset => {
      const data = {asset: asset.asset || asset.id || asset.name, scope: asset.scope};
      const displaced = asset.kind === 'divergent_local_displaced';
      const keep = displaced ? '保持 Tower 唯一源' : '采用远端';
      const replace = displaced ? '用移出备份覆盖 Tower' : '保留本机覆盖远端';
      const confirm = displaced ? '用已移出宿主目录的备份覆盖 Tower 唯一源并同步到远端？' : '保留本机修改并同步到远端？';
      return item(display(asset.title || asset.name || asset.asset),
        p(displaced ? '差异副本已移出宿主目录并备份' : friendlyReason(asset.reason) || '本机与远端存在不同修改'),
        actions(command(keep, 'conflicts/resolve', {...data, strategy: 'remote'}),
          button(replace, () => ui.confirm(confirm, 'conflicts/resolve', {...data, strategy: 'local'}))));
    }));
  const assets = Object.entries(GROUPS).flatMap(([group, kind]) => rows(inventory[group]).map(asset => {
    const cliReport = state.cli_health?.[asset.scope];
    const cli = kind === 'cli' ? records(cliReport?.recipes || cliReport?.results || cliReport)
      .find(entry => entry?.name === asset.name.replace(/\.json$/, '')) : null;
    return {...asset, kind, scope: asset.upstream || asset.upstream_cli ? 'upstream_cli' : asset.scope,
      installed_version: cli?.installed_version || asset.installed_version,
      status: cli?.status || asset.status || (asset.version ? 'synced' : undefined),
      reason: cli?.message || asset.reason};
  }));
  const visible = assets.filter(asset => scopeVisible(state, asset.scope));
  const f = ui.filters || {};
  const filtered = visible.filter(asset => (!f.scope || asset.scope === f.scope) && (!f.kind || asset.kind === f.kind)
    && [asset.name, asset.title, asset.summary, asset.description].join(' ').toLowerCase().includes((f.query || '').toLowerCase()));
  const filterButtons = (key, options) => actions(...options.filter(([value]) => key !== 'kind' || !value || f.kind === value || visible.some(asset => asset.kind === value)).map(([value, label]) => button(`${label} (${visible.filter(asset => !value || asset[key] === value).length})`,
    () => ui.filter(key, value), {write: false, className: 'cap-sync-filter', attrs: {'aria-pressed': (f[key] || '') === value}})));
  const visibleConflicts = records(conflicts).filter(asset => scopeVisible(state, asset.scope));
  const dedupIssues = ['scope_collisions', 'divergent_conflicts', 'errors'].some(key => rows(dedup[key]).length);
  const healthy = duplicateCount === 0 && !records(quarantine).length && !visibleConflicts.length && !dedupIssues;
  const catalogue = node('section', {className: 'cap-sync-card'},
    node('div', {className: 'cap-sync-catalogue-heading'}, node('h3', {text: `我的能力（${visible.length}）`}), actions(button('＋ 新建 Skill', () => ui.toggleCreate(), {attrs: {'aria-expanded': Boolean(ui.showCreate)}}),
      visible.some(asset => asset.kind === 'cli') ? command('体检并对齐 CLI', 'cli/align', {apply_changes: true}) : null)),
    ui.showCreate ? newSkill : null,
    node('div', {className: 'cap-sync-filters'}, node('input', {type: 'search', className: 'cn-input cap-sync-search', value: f.query || '',
      attrs: {'aria-label': '搜索能力'}, placeholder: '搜索名称或功能', on: {input: event => ui.filter('query', event.target.value)}}),
    filterButtons('scope', [['', '全部来源'], ...SCOPES.filter(scope => scopeVisible(state, scope)).map(scope => [scope, SCOPE_LABELS[scope]]),
      ...(visible.some(asset => asset.scope === 'upstream_cli') ? [['upstream_cli', '上游托管']] : [])])),
    filterButtons('kind', [['', '全部类型'], ['skill', 'Skill'], ['plugin', '插件'], ['cli', 'CLI'], ['rule', '全局规则']]),
    filtered.length ? list(filtered, '', asset => {
      const key = `${asset.scope}/${asset.kind}/${asset.name}`;
      const expanded = ui.expanded?.has(key);
      return node('li', {className: 'cap-sync-capability'},
        node('div', {className: 'cap-sync-capability-heading'},
          node('div', {className: 'cap-sync-capability-labels'}, node('strong', {text: asset.title || asset.name}),
          asset.title && asset.title !== asset.name ? node('code', {text: asset.name}) : null,
          v.pill(KINDS[asset.kind]), v.pill({company: '公司', personal: '个人', upstream_cli: '上游托管'}[asset.scope]),
          asset.installed_version ? node('span', {className: 'cap-sync-muted', text: asset.installed_version}) : null), health(asset.status)),
        p(expanded ? asset.description : asset.summary || asset.description?.slice(0, 110) || '暂无功能说明'),
        meaningfulDescription(asset)
          ? button(expanded ? '收起' : '展开完整说明', () => ui.toggleDescription(key), {write: false, className: 'cap-sync-inline'}) : null,
        friendlyReason(asset.reason) ? p(friendlyReason(asset.reason), 'cap-sync-reason') : null);
    }) : node('div', {}, p('没有匹配的能力'), button('清除筛选', () => ui.clearFilters(), {write: false})));
  return node('div', {className: 'cap-sync-view'},
    healthy ? node('div', {className: 'cap-sync-health-bar'}, p('✓ 已收敛至唯一源（0 重复 · 0 待归类 · 0 冲突）'),
      command('重新检查重复', 'dedup', {})) : null,
    duplicateCount !== 0 || dedupIssues ? localDedup : null,
    records(quarantine).length ? classification : null, visibleConflicts.length ? conflictList : null, catalogue);

}

function renderSetup(state, ui, v) {
  const {node, p, card, actions, list, item, button, command, pill, field, fieldOpts, check, select} = v;
  const {configDraft: config} = ui;
  const explanations = {enabled: '让这台电脑管理与同步能力包', auto_sync: '修改后自动同步到其他已接入电脑', cli_auto_align: '检查并对齐所需命令行工具', global_rules_enabled: '同步 AI 工具的全局规则；关闭时保留本地规则'};
  const switches = Object.entries(SWITCHES).map(([key, label]) => node('div', {}, check(label, config[key],
    value => { config[key] = value; ui.updateConfig(); }), p(explanations[key])));
  const probeResult = result => result ? node('div', {className: 'cap-sync-probe', attrs: {role: 'status'}},
    actions(...Object.entries({pull_ok: '拉取', push_ok: '推送', status_read_ok: '状态分支读取',
      status_write_ok: '状态分支写入'}).map(([key, label]) => {
      const value = result[key];
      const dryRun = value === true && result.write_verified !== true && ['push_ok', 'status_write_ok'].includes(key);
      return pill(`${label} · ${dryRun ? '试推通过' : value === true ? '通过' : value === false ? '未通过' : '未检测'}`,
        dryRun ? 'warn' : value === true ? 'ok' : value === false ? 'error' : 'neutral');
    })),
    result.write_verified === false && (result.push_ok || result.status_write_ok)
      ? p('试推不会写分支，服务器收取规则仍需实际同步确认。') : null,
    result.branch_protected ? p(`同步分支受保护${result.suggested_sync_branch ? `，建议使用 ${result.suggested_sync_branch}` : ''}`) : null,
    result.error ? p(result.error) : null) : null;
  const repos = SCOPES.map(scope => {
    const repo = config.repos[scope];
    if (ui.readonly) return card(SCOPE_LABELS[scope], p(scopeVisible(state, scope) ? '已接入' : UNAVAILABLE));
    const textField = (label, key) => field(label, node('input', {...fieldOpts, type: 'text',
      value: repo[key], on: {input: event => { repo[key] = event.target.value; ui.updateConfig(); }}}));
    return card(SCOPE_LABELS[scope], check('订阅此仓库', repo.enabled, value => { repo.enabled = value; ui.updateConfig(true); }),
      repo.url.trim() ? p(`已接入 · 同步分支 ${repo.branch}`) : p('尚未配置仓库'),
      node('details', {className: 'cap-sync-tech-details', attrs: {open: !repo.url.trim() || ui.probes[scope] ? '' : undefined}},
        node('summary', {text: '修改仓库地址或检测权限'}),
      textField('Git 仓库 URL', 'url'), textField('同步分支', 'branch'),
      button('检测仓库权限', () => repo.url.trim() && repo.branch.trim()
        ? ui.action('repos/probe', {scope, url: repo.url.trim(), branch: repo.branch.trim()})
        : ui.feedback('请填写 Git 仓库 URL 和同步分支。')),
      probeResult(ui.probes[scope])));
  });
  const preview = ui.preview;
  const canAssignTo = (asset, scope) => asset.canAssign && config.repos[scope]?.enabled;
  const initialize = () => ui.action('initialize', {
    preview_id: preview.preview_id,
    repos: config.repos,
    assignments: SCOPES.flatMap(scope => rows(preview.suggestions?.[scope]))
      .filter(asset => canAssignTo(asset, asset.targetScope)).map(asset => ({
        scope: asset.targetScope, name: asset.name, kind: asset.kind,
        ...(asset.recipe ? {recipe: asset.recipe} : {}),
      })),
  });
  const previewItem = (asset, scope) => {
    const name = display(asset.name);
    if (scope === 'upstream_cli') return item(name, node('div', {className: 'cap-sync-item-meta'}, p(asset.summary || '由上游工具对齐')));
    const options = [...SCOPES.map(target => [target, SCOPE_LABELS[target], !canAssignTo(asset, target)]),
      ['', '暂不纳入']];
    const selected = canAssignTo(asset, asset.targetScope) ? asset.targetScope : '';
    const managed = asset.reason === 'canonical_repo' || rows(asset.entries).some(entry => entry.scope);
    const detail = managed ? p('已纳入该仓库')
      : asset.canAssign ? null : p(asset.kind === 'cli' ? '等待 CLI 配方' : '需先确认本地版本');
    return item(name, node('div', {className: 'cap-sync-item-meta'},
      asset.summary ? p(asset.summary) : null, detail), field(`${name} 的目标仓库`, select(options, selected, value => {
      if (!value || canAssignTo(asset, value)) asset.targetScope = value;
    }), 'sr-only'));
  };
  const wizard = card('扫描当前电脑能力并初始化分仓',
    command('扫描并预览分仓', 'inventory/scan', {}),
    preview ? node('div', {className: 'cap-sync-view'},
      node('details', {},
        node('summary', {text: `检测到 ${rows(preview.duplicate_groups).length} 组重复 Skill`}),
        list(rows(preview.duplicate_groups), '暂无重复 Skill', group => item(display(group.name),
          p(`${count(group.physical_count)} 份 · ${group.identical ? '内容相同' : '存在差异'}`)))),

      node('div', {className: 'cap-sync-suggestions'}, ...['company', 'personal', 'upstream_cli'].map(scope =>
        node('section', {className: 'cap-sync-group'}, node('h4', {text: SCOPE_LABELS[scope]}),
          list(rows(preview.suggestions?.[scope]), '暂无建议', asset => previewItem(asset, scope))))),
      button('初始化并自动去重清理', initialize,
        {disabled: !SCOPES.some(scope => config.repos[scope].enabled && config.repos[scope].url.trim())}),
    ) : null);
  const history = SCOPES.map(scope => node('section', {className: 'cap-sync-group'},
    node('h4', {text: SCOPE_LABELS[scope]}),
    !scopeVisible(state, scope) ? p(UNAVAILABLE) : list(rows(state.history?.[scope]), '暂无版本历史',
      version => item(`${shortVersion(version.commit)} · ${display(version.subject)}`, p(time(version.timestamp)),
        button('安全回滚到此版本', () => ui.confirm(`回滚到 ${shortVersion(version.commit)}？`, 'rollback',
          {scope, commit_sha: version.commit}))))));
  return node('div', {className: 'cap-sync-view'}, card('同步设置', ...switches),
    node('div', {className: 'cap-sync-packs'}, ...repos),
    actions(button('保存设置', () => ui.action('config', config), {className: 'cn-btn cn-btn-primary'})),
    node('details', {className: 'cap-sync-tech-details', attrs: {open: preview || !SCOPES.some(scope => scopeVisible(state, scope) && state.repos?.[scope]?.files_synced) ? '' : undefined}},
      node('summary', {text: '重新扫描本机能力与分仓'}), wizard), node('details', {className: 'cap-sync-tech-details'}, node('summary', {text: '版本历史'}), ...history),
    node('details', {className: 'cap-sync-tech-details'}, node('summary', {text: '安全卸载'}), button('停用并清理由 Tower 管理的快捷入口', () => ui.confirm(
      '停用能力同步并移除由 Tower 管理的快捷入口？', 'uninstall', {confirmed: true}))));
}
