// Shared by the catalog editor and the per-session team editor.
const modeOptions = [
  ['role', '跟随目标角色配置（不覆盖宿主与模型）'],
  ['custom', '编队显性指定只读调研通道'],
];
const hostOptions = [['antigravity', 'Antigravity'], ['codex', 'ChatGPT / Codex']];
const harnessOptions = [['auto', '自动默认通道'], ['app', '桌面原生 Harness'], ['cli', '轻量极速 CLI']];
const effortOptions = [['', '自动'], ['low', '低'], ['medium', '中（推荐）'], ['high', '高'], ['xhigh', '超高']];

export function defaultResearchRoute() {
  return {mode: 'role', host: 'antigravity', harness: 'auto', model: '', effort: 'medium'};
}

export function normalizeResearchRoute(raw) {
  const defaults = defaultResearchRoute();
  const includes = (options, value) => options.some(([key]) => key === value);
  return {
    mode: includes(modeOptions, raw?.mode) ? raw.mode : defaults.mode,
    host: typeof raw?.host === 'string' && raw.host.trim() ? raw.host : defaults.host,
    harness: includes(harnessOptions, raw?.harness) ? raw.harness : defaults.harness,
    model: typeof raw?.model === 'string' ? Array.from(raw.model).slice(0, 120).join('').trim() : defaults.model,
    effort: includes(effortOptions, raw?.effort) || raw?.effort === 'max' ? raw.effort : defaults.effort,
  };
}

export function renderResearchRouteEditor(doc, team, onChange = () => {}) {
  const config = normalizeResearchRoute(team.research_route);

  function node(tag, text = '', className = '') {
    const element = doc.createElement(tag);
    element.textContent = text;
    if (className) element.className = className;
    return element;
  }

  function field(label, control) {
    const element = node('label', '', 'tm-field');
    element.append(node('span', label, 'tm-field-label'), control);
    return element;
  }

  function select(key, options) {
    const element = node('select', '', 'cn-input');
    element.name = 'research-route-' + key;
    const entries = options.some(([value]) => value === config[key])
      ? options
      : [...options, [config[key], config[key]]];
    for (const [value, label] of entries) {
      const option = node('option', label);
      option.value = value;
      element.append(option);
    }
    element.value = config[key];
    return element;
  }

  const wrap = node('fieldset', '', 'tm-final-gate-editor');
  wrap.dataset.researchRouteEditor = '1';
  const mode = select('mode', modeOptions);
  const host = select('host', hostOptions);
  const harness = select('harness', harnessOptions);
  const model = node('input', '', 'cn-input');
  model.type = 'text';
  model.name = 'research-route-model';
  model.value = config.model;
  model.placeholder = '留空用宿主默认模型';
  model.maxLength = 120;
  const effort = select('effort', effortOptions);
  const grid = node('div', '', 'tm-grid-2');
  grid.append(field('调研宿主', host), field('执行通道', harness), field('模型', model), field('思考深度', effort));
  const hint = node('p', '显性控制 mode="research" 只读调研工单的执行宿主、模型与思考深度；选「跟随目标角色配置」时严格沿用被委派角色自身配置。若选 Antigravity 且其暂不可用，只读调研与审查将自动显性回退至本机 Codex CLI 兜底。', 'tm-static-hint');
  wrap.append(node('legend', '只读调研路由（mode="research"）'), field('路由模式', mode), grid, hint);

  const details = {host, harness, model, effort};
  function syncEnabled() {
    for (const input of Object.values(details)) input.disabled = config.mode === 'role';
  }
  for (const [key, input] of Object.entries({mode, ...details})) {
    input.addEventListener(key === 'model' ? 'input' : 'change', () => {
      config[key] = input.value;
      team.research_route = normalizeResearchRoute(config);
      syncEnabled();
      onChange();
    });
  }
  syncEnabled();
  return wrap;
}
