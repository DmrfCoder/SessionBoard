import {el, HOST_DISPLAY_NAMES} from '../settings/dom.js';

const HOSTS = ['codex', 'aiden_neon', 'claude', 'antigravity'];
const OPTIONAL_HOSTS = new Set(['aiden_neon']);
const AIDEN_NEON_MODEL = 'gemini-4-neon';
const HOST_TAB_LABELS = {...HOST_DISPLAY_NAMES, aiden_neon: 'Neon'};
const INITIAL_ROWS = 30;
const WEIGHT_HELP = '未缓存输入 × 1 + 缓存读取 × 0.1 + 缓存写入 × 1.25 + 输出 × 5。用于估算本机可统计的相对消耗。';
const metricLabels = {weighted: '额度加权', tokens: '总 Token'};
const windowLabels = {'7d': '过去 7 天', '24h': '过去 24 小时', '5h': '过去 5 小时'};
const number = new Intl.NumberFormat('zh-CN', {maximumFractionDigits: 2});
const date = new Intl.DateTimeFormat('zh-CN', {month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit', hour12: false});

function percent(share) {
  return share > 0 && share < 0.0001 ? '<0.01%' : number.format(100 * (share || 0)) + '%';
}

function modelLabel(model) {
  return model === 'unknown' ? '未标注模型' : model;
}

function breakdown(row) {
  return [
    ['输入', row.uncachedInputTokens], ['缓存读', row.cacheReadTokens],
    ['缓存写', row.cacheWriteTokens], ['输出', row.outputTokens],
  ].map(([label, count]) => label + ' ' + number.format(count || 0)).join(' · ');
}

export function createQuotaUsage({net, document: doc}) {
  let host = 'codex';
  let windowName = '7d';
  let metric = 'weighted';
  let model = 'all';
  let expanded = false;
  let dimension = 'sessions';
  const openProjects = new Set();
  let data = null;
  let models = [];
  let pending = null;
  let trigger = null;
  let navigate = null;
  let mounted = false;

  const limitBadges = {};
  const visibleHosts = {codex: true, aiden_neon: false, claude: true, antigravity: true};
  const hostButtons = {};
  const windowButtons = {};
  const metricButtons = {};
  const dimensionButtons = {};
  const get = id => doc.getElementById(id);
  const backdrop = () => get('quota-usage-backdrop');
  const isOpen = () => backdrop()?.hidden === false;
  const shareOf = row => row[metric === 'weighted' ? 'weightedShare' : 'tokenShare'];
  const group = (buttons, selected) => {
    for (const [key, button] of Object.entries(buttons)) button.setAttribute('aria-pressed', String(selected === key));
  };

  function button(text, action, opts = {}) {
    return el(doc, 'button', {className: 'quota-usage-choice', type: 'button', text, ...opts, on: {click: action}});
  }

  function mount() {
    if (mounted) return;
    for (const name of HOSTS) {
      const badge = el(doc, 'span', {className: 'quota-usage-host-value', text: limitBadges[name] || '—'});
      const tab = button(HOST_TAB_LABELS[name] || name, () => selectHost(name), {dataset: {quotaHostTab: name}});
      if (OPTIONAL_HOSTS.has(name)) tab.hidden = !visibleHosts[name];
      tab.append(badge);
      hostButtons[name] = tab;
      get('quota-usage-hosts').append(tab);
    }
    for (const [name, label] of Object.entries(windowLabels)) {
      windowButtons[name] = button(label, () => selectWindow(name), {dataset: {quotaWindow: name}});
      get('quota-usage-windows').append(windowButtons[name]);
    }
    for (const [name, label] of Object.entries(metricLabels)) {
      metricButtons[name] = button(label, () => {
        metric = name;
        render();
      }, {title: name === 'weighted' ? WEIGHT_HELP : '统计输入、缓存和输出的原始 Token 总量', dataset: {quotaMetric: name}});
      get('quota-usage-metrics').append(metricButtons[name]);
    }
    for (const [name, label] of [['sessions', '按会话'], ['projects', '按项目']]) {
      dimensionButtons[name] = button(label, () => {
        if (dimension === name) return;
        dimension = name;
        expanded = false;
        openProjects.clear();
        render();
      }, {dataset: {quotaGroup: name}});
      get('quota-usage-groups').append(dimensionButtons[name]);
    }
    get('quota-usage-close').addEventListener('click', close);
    get('quota-usage-refresh').addEventListener('click', () => load(true));
    backdrop().addEventListener('click', event => {
      if (event.target === backdrop()) close();
    });
    mounted = true;
  }

  function keydown(event) {
    if (event.key === 'Escape') {
      event.preventDefault();
      event.stopImmediatePropagation();
      close();
    }
    if (event.key === 'Tab') {
      const focusable = [...backdrop().querySelectorAll('button:not([disabled])')].filter(node => !node.closest('[hidden]'));
      const first = focusable[0], last = focusable[focusable.length - 1];
      if (event.shiftKey && doc.activeElement === first) {
        event.preventDefault();
        last?.focus();
      } else if (!event.shiftKey && (doc.activeElement === last || !backdrop().contains(doc.activeElement))) {
        event.preventDefault();
        first?.focus();
      }
    }
  }

  function close() {
    if (!isOpen()) return;
    pending?.abort();
    pending = null;
    data = null;
    models = [];
    backdrop().hidden = true;
    get('quota-usage-results').replaceChildren();
    get('quota-usage-models').replaceChildren();
    doc.removeEventListener('keydown', keydown, true);
    trigger?.focus?.();
    trigger = null;
  }

  function open(nextHost, opts = {}) {
    if (!HOSTS.includes(nextHost) || !backdrop()) return;
    if (OPTIONAL_HOSTS.has(nextHost)) setHostVisible(nextHost, true);
    mount();
    if (!isOpen()) {
      trigger = opts.trigger || doc.activeElement;
      backdrop().hidden = false;
      doc.addEventListener('keydown', keydown, true);
      get('quota-usage-close').focus();
      windowName = nextHost === 'aiden_neon' ? '24h' : '7d';
      metric = 'weighted';
      dimension = 'sessions';
    }
    navigate = opts.navigate || navigate;
    return selectHost(nextHost, true);
  }

  function selectHost(value, force = false) {
    if (host === value && !force) return;
    const prev = host;
    host = value;
    if (host === 'aiden_neon') {
      model = AIDEN_NEON_MODEL;
      if (!force && prev !== 'aiden_neon') windowName = '24h';
    } else {
      model = 'all';
    }
    models = [];
    return load();
  }

  function selectWindow(value) {
    if (windowName === value) return;
    windowName = value;
    models = [];
    return load();
  }

  function selectModel(value) {
    if (model === value) return;
    model = value;
    return load();
  }

  function updateLimit(name, text) {
    limitBadges[name] = text;
    const badge = hostButtons[name]?.lastElementChild;
    if (badge) badge.textContent = text || '—';
  }

  function setHostVisible(name, visible) {
    if (!OPTIONAL_HOSTS.has(name)) return;
    const next = Boolean(visible);
    visibleHosts[name] = next;
    if (hostButtons[name]) hostButtons[name].hidden = !next;
    if (!next && isOpen() && host === name) selectHost('codex', true);
  }

  function renderModels() {
    const target = get('quota-usage-models');
    if (host === 'aiden_neon') {
      const fixed = button('gemini-4-neon · 仅 24 小时额度（无周限额）', () => {}, {
        dataset: {quotaModel: AIDEN_NEON_MODEL}, attrs: {'aria-pressed': true},
      });
      target.replaceChildren(fixed);
      return;
    }
    const active = doc.activeElement?.dataset?.quotaModel;
    const rows = [...models].sort((a, b) => b[metric] - a[metric]);
    const choices = [{id: 'all', label: rows.length ? '全部模型 100%' : '全部模型'}];
    for (const row of rows) choices.push({id: row.id, label: row.label + ' ' + percent(shareOf(row))});
    if (!choices.some(choice => choice.id === model)) choices.push({id: model, label: modelLabel(model)});
    const nodes = choices.map(choice => button(choice.label, () => selectModel(choice.id), {
      dataset: {quotaModel: choice.id}, attrs: {'aria-pressed': choice.id === model},
    }));
    target.replaceChildren(...nodes);
    if (active) (nodes.find(node => node.dataset.quotaModel === active) || nodes[0])?.focus();
  }

  function rankRow(row, index, showProject = true) {
    const title = row.navigable && navigate
      ? el(doc, 'button', {
        className: 'quota-usage-session-link', type: 'button', text: row.title, title: '打开会话',
        dataset: {quotaSession: row.sessionId},
        on: {click: () => {
          close();
          navigate(row.sessionId, true);
        }},
      })
      : el(doc, 'span', {className: 'quota-usage-session-name', text: row.title});
    const labels = row.models.map(modelLabel);
    if (showProject && row.projectId && row.projectId !== 'unknown') labels.unshift(row.projectName);
    if (row.mergedCount > 1) labels.push('已归并 ' + number.format(row.mergedCount - 1) + ' 个子会话');
    return el(doc, 'li', {className: 'quota-usage-row'}, rankCells(row, index, title, labels));
  }

  function rankCells(row, index, title, labels, location = null) {
    const share = shareOf(row);
    if (row.lastActiveAt) labels.push(date.format(new Date(row.lastActiveAt * 1000)));
    return [
      el(doc, 'span', {className: 'quota-usage-rank', text: index + 1, attrs: {'aria-hidden': 'true'}}),
      el(doc, 'div', {className: 'quota-usage-session'}, title, location,
        el(doc, 'p', {className: 'quota-usage-session-meta', text: labels.join(' · ')}),
        el(doc, 'p', {className: 'quota-usage-session-meta', text: breakdown(row)})),
      el(doc, 'div', {className: 'quota-usage-share'},
        el(doc, 'strong', {className: 'quota-usage-percent', text: percent(share)}),
        el(doc, 'span', {className: 'quota-usage-amount', text: number.format(row[metric])}),
        el(doc, 'progress', {className: 'quota-usage-progress', attrs: {max: 1, value: share, 'aria-hidden': 'true'}})),
    ];
  }

  function projectRow(project, index) {
    const sessions = el(doc, 'ol', {className: 'quota-usage-project-sessions',
      attrs: {'aria-label': project.name + '的会话'}});
    const disclosure = el(doc, 'button', {
      className: 'quota-usage-session-link quota-usage-project-link', type: 'button',
      text: project.name, dataset: {quotaProject: project.id},
      on: {click: () => {
        if (openProjects.has(project.id)) openProjects.delete(project.id);
        else openProjects.add(project.id);
        updateDisclosure();
      }},
    });
    function updateDisclosure() {
      const open = openProjects.has(project.id);
      disclosure.setAttribute('aria-expanded', String(open));
      sessions.hidden = !open;
      sessions.replaceChildren(...(open ? data.sessions.filter(row => row.projectId === project.id)
        .sort((a, b) => b[metric] - a[metric]).map((row, index) => rankRow(row, index, false)) : []));
    }
    const home = data.projectHome;
    const path = project.path;
    const shortPath = home && (path === home || path.startsWith(home + '/')) ? '~' + path.slice(home.length) : path;
    const location = path ? el(doc, 'p', {className: 'quota-usage-session-meta', title: path, text: shortPath}) : null;
    const labels = [number.format(project.sessionCount) + ' 个会话', ...project.models.map(modelLabel)];
    updateDisclosure();
    return el(doc, 'li', {className: 'quota-usage-project'},
      el(doc, 'div', {className: 'quota-usage-row'}, rankCells(project, index, disclosure, labels, location)),
      sessions);
  }

  function status(text, retry = false) {
    const node = el(doc, 'div', {className: 'quota-usage-status', attrs: {role: 'status'}}, text);
    if (retry) node.append(button('重试', () => load(true)));
    return node;
  }

  function render() {
    if (!isOpen()) return;
    group(hostButtons, host);
    group(windowButtons, windowName);
    group(metricButtons, metric);
    group(dimensionButtons, dimension);
    for (const other of HOSTS) {
      const row = get(other + '-quota');
      if (row) row.hidden = other !== host;
    }
    renderModels();
    const results = get('quota-usage-results');
    results.setAttribute('aria-busy', String(Boolean(pending)));
    if (!data) {
      results.replaceChildren(pending ? status('正在读取本机用量…') : status('暂时无法读取用量，请重试。', true));
      return;
    }
    const total = data.totals;
    const byProject = dimension === 'projects';
    const projects = data.projects;
    const countLabel = (byProject && projects ? number.format(projects.length) + ' 个项目 · ' : '') +
      number.format(total.sessionCount) + ' 个会话';
    const summary = el(doc, 'section', {className: 'quota-usage-summary', attrs: {'aria-label': '可统计总消耗'}},
      el(doc, 'div', {className: 'quota-usage-total'},
        el(doc, 'span', {text: '可统计总消耗 · 占比分母'}),
        el(doc, 'strong', {text: number.format(total[metric])}),
        el(doc, 'span', {text: metricLabels[metric] + ' · ' + countLabel})),
      el(doc, 'div', {className: 'quota-usage-summary-copy'},
        el(doc, 'span', {text: breakdown(total)}),
        el(doc, 'span', {text: metric === 'weighted' ? '按固定权重估算 · 仅统计本机可读取的日志' : '仅统计本机可读取的日志',
          title: (data.notes || []).join('\n')})));
    if (!data.sessions.length) {
      results.replaceChildren(summary, status(windowLabels[windowName] + '没有可统计的用量。'));
      return;
    }
    if (byProject && !projects) {
      results.replaceChildren(summary, status('当前电脑的看板版本暂不支持按项目排名。'));
      return;
    }
    const label = byProject ? '项目' : '会话';
    const rows = [...(byProject ? projects : data.sessions)].sort((a, b) => b[metric] - a[metric]);
    const list = el(doc, 'ol', {className: 'quota-usage-ranking', attrs: {'aria-label': label + '消耗排名'}},
      rows.slice(0, expanded ? undefined : INITIAL_ROWS)
        .map((row, index) => byProject ? projectRow(row, index) : rankRow(row, index)));
    const more = !expanded && rows.length > INITIAL_ROWS
      ? button('展开全部 ' + number.format(rows.length) + ' 个' + label, () => {
        expanded = true;
        render();
        const firstNew = get('quota-usage-results').querySelector('.quota-usage-ranking > li:nth-child(31) button');
        (firstNew || get('quota-usage-refresh')).focus();
      })
      : null;
    results.replaceChildren(summary, list, ...(more ? [more] : []));
  }

  async function load(refresh = false) {
    pending?.abort();
    const request = new AbortController();
    pending = request;
    data = null;
    expanded = false;
    openProjects.clear();
    get('quota-usage-refresh').setAttribute('aria-busy', 'true');
    render();
    async function fetchReport(force) {
      const apiHost = host === 'aiden_neon' ? 'codex' : host;
      const apiModel = host === 'aiden_neon' ? AIDEN_NEON_MODEL : model;
      const query = new URLSearchParams({host: apiHost, window: windowName, model: apiModel, refresh: force ? '1' : '0'});
      const response = await net.request('/api/quota-usage?' + query, {signal: request.signal});
      if (!response.ok) throw new Error('quota usage request');
      const report = await response.json();
      if (!report.ok) throw new Error('quota usage response');
      return report;
    }
    try {
      let report = await fetchReport(refresh);
      if (pending !== request) return;
      if (host !== 'aiden_neon' && model !== 'all' && !report.models.some(row => row.id === model)) {
        model = 'all';
        report = await fetchReport(false);
      }
      if (pending !== request) return;
      data = report;
      models = report.models;
    } catch {
      if (pending !== request) return;
      data = null;
    } finally {
      if (pending === request) {
        pending = null;
        get('quota-usage-refresh').setAttribute('aria-busy', 'false');
        render();
      }
    }
  }

  return {open, close, isOpen, updateLimit, setHostVisible};
}
