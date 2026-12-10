// Shared by the catalog editor and the per-session team editor.
export function defaultFinalGate() {
  return {enabled: true, host: 'auto', harness: 'cli', model: '', effort: 'low', max_rejections: 1};
}

export function renderFinalGateEditor(doc, team, onChange = () => {}) {
  const config = {...defaultFinalGate(), ...team.final_gate, harness: 'cli'};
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
  function select(name, options) {
    const element = node('select', '', 'cn-input');
    for (const [value, label] of options) {
      const option = node('option', label);
      option.value = String(value);
      element.append(option);
    }
    element.value = String(config[name]);
    return element;
  }

  const wrap = node('fieldset', '', 'tm-final-gate-editor');
  wrap.append(node('legend', '结单前冷上下文终验闸机'));
  const toggle = node('label', '', 'tm-check');
  const enabled = node('input');
  enabled.type = 'checkbox';
  enabled.checked = config.enabled;
  enabled.name = 'final-gate-enabled';
  toggle.append(enabled, node('span', '启用终验门禁'));
  const host = select('host', [
    ['auto', '自动选模'], ['codex', 'Codex'], ['claude', 'Claude'], ['antigravity', 'Antigravity（暂不可用）'],
  ]);
  const model = node('input', '', 'cn-input');
  model.type = 'text';
  model.value = config.model;
  model.maxLength = 120;
  model.placeholder = '留空自动选模';
  const effort = select('effort', [['low', '低（推荐）'], ['medium', '中'], ['high', '高'], ['xhigh', '超高']]);
  const limit = select('max_rejections', [[0, '0 · 直接提示待裁决'], [1, '1'], [2, '2'], [3, '3']]);
  const grid = node('div', '', 'tm-grid-2');
  grid.append(field('审查宿主', host), field('模型', model), field('思考深度', effort), field('最多自动打回次数', limit));
  const hint = node('p', '主控结单前，以独立只读命令行核对核心需求是否漏做及终态结果是否达标。仅实质缺口触发自动返修；纯口径或人工前置提醒直接放行并附在回复下方。', 'tm-static-hint');
  const controls = {host, model, effort, max_rejections: limit};
  function syncEnabled() {
    for (const input of Object.values(controls)) input.disabled = !enabled.checked;
  }
  function save(key, value) {
    config[key] = value;
    team.final_gate = {...config};
    onChange();
  }
  for (const [key, input] of Object.entries(controls)) {
    input.name = 'final-gate-' + key;
    input.addEventListener(key === 'model' ? 'input' : 'change', () => {
      save(key, key === 'max_rejections' ? Number(input.value) : input.value);
    });
  }
  enabled.addEventListener('change', () => {
    syncEnabled();
    save('enabled', enabled.checked);
  });
  syncEnabled();
  wrap.append(toggle, grid, hint);
  return wrap;
}
