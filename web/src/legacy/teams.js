// Multi-Agent Team Mode frontend integration:
// 1) Catalog loading & sync (`/api/teams/catalog`)
// 2) Draft inline Team Preset & per-task Role Customizer
// 3) Mid-conversation Single -> Team Session upgrade & live Roster Editor modal
// 4) Unified Timeline rendering (role header badges, handoff cards, checkpoint cards, changed-file chips)
// 5) Composer `@role` quick mention bar & autocomplete

let teamCatalog = {presets: [], roles: [], host_hints: {}};
let teamCatalogLoaded = false;

const TEAM_ICON_SVG = '<svg viewBox="0 0 16 16" aria-hidden="true"><rect width="16" height="16" rx="4" fill="#2563eb"/><circle cx="5.3" cy="6" r="1.7" fill="#fff"/><circle cx="10.7" cy="6" r="1.7" fill="#93c5fd"/><path d="M2.7 12.2c0-1.6 1.2-2.6 2.7-2.6s2.7 1 2.7 2.6" fill="none" stroke="#fff" stroke-width="1.5" stroke-linecap="round"/><path d="M8.3 12.2c.1-1.4 1.1-2.3 2.4-2.3 1.3 0 2.3.9 2.4 2.3" fill="none" stroke="#93c5fd" stroke-width="1.4" stroke-linecap="round"/></svg>';

function cloneTeamData(obj) {
  return JSON.parse(JSON.stringify(obj));
}

async function loadTeamCatalog(force = false) {
  if (teamCatalogLoaded && !force && teamCatalog.presets.length) return teamCatalog;
  const myEpoch = typeof currentComputerEpoch === 'function' ? currentComputerEpoch() : '';
  const stale = () => typeof isCurrentComputerEpoch === 'function' && !isCurrentComputerEpoch(myEpoch);
  try {
    const res = await fetch('/api/teams/catalog', {cache: 'no-store'});
    if (!res.ok || stale()) return teamCatalog;
    const data = await readJson(res);
    if (stale()) return teamCatalog;
    teamCatalog = {
      presets: Array.isArray(data.presets) ? data.presets : [],
      roles: Array.isArray(data.roles) ? data.roles : [],
      host_hints: data.host_hints || {},
    };
    teamCatalogLoaded = true;
    if (typeof draft !== 'undefined' && draft && draft.host === 'team') {
      ensureDraftTeamConfig(draft);
      if (typeof renderDraftIntro === 'function') renderDraftIntro();
      if (typeof renderDraftComposer === 'function') renderDraftComposer();
    }
    if (typeof selected !== 'undefined' && selected && typeof showTask === 'function') {
      renderTeamMentionBar(tasks.find((x) => x.session_id === selected));
    }
  } catch (e) {}
  return teamCatalog;
}

if (typeof addEventListener === 'function') {
  addEventListener('tatai:teams-updated', () => { loadTeamCatalog(true); });
}

function defaultFallbackTeamConfig() {
  return {
    id: 'fast-dev',
    name: '日常快研组 · Carbon 编码 + GPT 审查',
    mode: 'pipeline',
    coordinator_role: 'coder',
    max_hops: 6,
    max_revisions: 2,
    roles: [
      {
        id: 'coder',
        mention: 'coder',
        name: '编码工程师',
        color: '#2563eb',
        host: 'antigravity',
        harness: 'auto',
        model: 'gemini-4-carbon-high',
        effort: 'high',
        permission_mode: 'write',
        can_delegate: true,
        review_gate: false,
        pause_after: false,
        prompt: '依据需求完成高质量源码编写与本地测试自检；若收到审查打回意见则逐项修复。',
      },
      {
        id: 'code-reviewer',
        mention: 'code-reviewer',
        name: '代码审查官',
        color: '#7c3aed',
        host: 'codex',
        harness: 'cli',
        model: '',
        effort: 'high',
        permission_mode: 'read_only',
        can_delegate: false,
        review_gate: true,
        pause_after: false,
        prompt: '独立审查工作区真实代码改动，排查逻辑漏洞与回归风险，不直接修改业务源码。',
      },
    ],
  };
}

function ensureDraftTeamConfig(d) {
  if (!d) return null;
  if (!d.team) {
    const first = teamCatalog.presets[0] || defaultFallbackTeamConfig();
    d.team = cloneTeamData(first);
  }
  return d.team;
}

function teamUsesClaude(teamCfg) {
  return Array.isArray(teamCfg?.roles) && teamCfg.roles.some((r) => r.host === 'claude');
}

const TEAM_AGY_FAMILIES = [
  {id: '', label: '默认模型', efforts: ['medium', 'high', 'xhigh']},
  {id: 'gemini-4-neon', label: 'Gemini 4 Neon', efforts: ['medium', 'high', 'xhigh'], defaultEffort: 'high'},
  {id: 'gemini-4-carbon', label: 'Gemini 4 Carbon', efforts: ['medium', 'high'], defaultEffort: 'high'},
  {id: 'gemini-4-argon', label: 'Gemini 4 Argon', efforts: ['high'], defaultEffort: 'high'},
  {id: 'gemini-4-hydrogen', label: 'Gemini 4 Hydrogen', efforts: ['xhigh'], defaultEffort: 'xhigh'},
  {id: 'gemini-3.8-flash', label: 'Gemini 3.8 Flash', efforts: ['high'], defaultEffort: 'high'},
];

function splitTeamAgyModelEffort(modelId, fallbackEffort = '') {
  const raw = String(modelId || '').trim();
  if (!raw) return {base: '', effort: fallbackEffort || ''};
  for (const fam of TEAM_AGY_FAMILIES) {
    if (!fam.id) continue;
    if (raw === fam.id) return {base: fam.id, effort: fallbackEffort || fam.defaultEffort || ''};
    for (const e of fam.efforts) {
      if (raw === `${fam.id}-${e}`) return {base: fam.id, effort: e};
    }
  }
  return {base: raw, effort: fallbackEffort || ''};
}

function composeTeamAgyModelId(base, effort) {
  const cleanBase = String(base || '').trim();
  if (!cleanBase) return '';
  const fam = TEAM_AGY_FAMILIES.find((f) => f.id === cleanBase);
  if (!fam) return cleanBase;
  const eff = fam.efforts.includes(effort) ? effort : (fam.defaultEffort || fam.efforts[0] || '');
  return eff ? `${cleanBase}-${eff}` : cleanBase;
}

function roleModelOptionsForHost(host) {
  if (host === 'claude') return [['', '默认模型'], ['fable', 'Fable'], ['opus', 'Opus'], ['sonnet', 'Sonnet'], ['haiku', 'Haiku']];
  if (host === 'antigravity') return TEAM_AGY_FAMILIES.map((f) => [f.id, f.label]);
  const cat = typeof modelCatalog !== 'undefined' && Array.isArray(modelCatalog) ? modelCatalog : [];
  return [['', '默认模型'], ...cat.map((m) => [m.id, m.label || m.id])];
}

function roleEffortOptionsForHost(host, modelId = '') {
  const labels = {
    minimal: '极低',
    low: '低',
    medium: '中',
    high: '高',
    xhigh: '超高',
    max: '最高',
  };
  if (host === 'antigravity') {
    const split = splitTeamAgyModelEffort(modelId);
    const fam = TEAM_AGY_FAMILIES.find((f) => f.id === split.base);
    const allowed = fam ? fam.efforts : ['medium', 'high', 'xhigh'];
    return split.base
      ? allowed.map((e) => [e, labels[e] || e])
      : [['', '默认思考'], ...allowed.map((e) => [e, labels[e] || e])];
  }
  if (host === 'claude') {
    return [['', '默认思考'], ['low', '低'], ['medium', '中'], ['high', '高'], ['max', '最高']];
  }
  const cat = typeof modelCatalog !== 'undefined' && Array.isArray(modelCatalog) ? modelCatalog : [];
  let efforts = [];
  if (modelId) {
    const found = cat.find((m) => m.id === modelId);
    if (found && Array.isArray(found.efforts) && found.efforts.length) efforts = found.efforts;
  }
  if (!efforts.length) {
    const seen = new Set();
    for (const m of cat) {
      for (const e of (Array.isArray(m.efforts) ? m.efforts : [])) seen.add(e);
    }
    efforts = seen.size ? [...seen] : ['low', 'medium', 'high', 'xhigh'];
  }
  return [['', '默认思考'], ...efforts.map((e) => [e, labels[e] || e])];
}

function buildCompactTeamEditor(teamCfg, onUpdate) {
  const wrap = document.createElement('div');
  wrap.className = 'draft-team-box';

  // Top preset pills + open settings shortcut
  const top = document.createElement('div');
  top.className = 'draft-team-top';
  const pills = document.createElement('div');
  pills.className = 'draft-team-presets';
  const presets = teamCatalog.presets.length ? teamCatalog.presets : [defaultFallbackTeamConfig()];
  for (const p of presets) {
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'tm-preset-pill' + (teamCfg.id === p.id ? ' is-active' : '');
    btn.textContent = p.name;
    btn.title = p.description || p.name;
    btn.addEventListener('click', () => {
      const cloned = cloneTeamData(p);
      Object.assign(teamCfg, cloned);
      onUpdate();
    });
    pills.append(btn);
  }
  const manageBtn = document.createElement('button');
  manageBtn.type = 'button';
  manageBtn.className = 'subtle-button';
  manageBtn.textContent = '管理全局编队模板…';
  manageBtn.addEventListener('click', () => {
    if (typeof Tatai !== 'undefined' && Tatai.settings?.open) Tatai.settings.open('teams');
  });
  top.append(pills, manageBtn);
  wrap.append(top);

  // Mode selector
  const modeRow = document.createElement('div');
  modeRow.className = 'draft-team-mode-row';
  const modeLabel = document.createElement('span');
  modeLabel.textContent = '本次协作模式：';
  const modeSelect = document.createElement('select');
  modeSelect.className = 'draft-role-select';
  for (const [val, text] of [['pipeline', '固定顺序流水线（按顺序接力 + 质检打回）'], ['dynamic', '智能主控动态委派（主控按需派单）']]) {
    const opt = new Option(text, val);
    opt.selected = teamCfg.mode === val;
    modeSelect.append(opt);
  }
  modeSelect.addEventListener('change', () => {
    teamCfg.mode = modeSelect.value;
    onUpdate();
  });
  modeRow.append(modeLabel, modeSelect);
  wrap.append(modeRow);

  // Quick toggle strip for optional roles (e.g., toggleable Code Review role in 日常开发)
  const optionalRoles = teamCfg.roles.filter((r) => r.optional);
  if (optionalRoles.length) {
    const optBar = document.createElement('div');
    optBar.className = 'draft-team-optional-bar';
    for (const optRole of optionalRoles) {
      const lbl = document.createElement('label');
      lbl.className = 'tm-check';
      const cb = document.createElement('input');
      cb.type = 'checkbox';
      cb.checked = optRole.enabled !== false;
      cb.addEventListener('change', () => {
        const enabledCount = teamCfg.roles.filter((x) => x.enabled !== false).length;
        if (!cb.checked && enabledCount <= 1) {
          cb.checked = true;
          return;
        }
        optRole.enabled = cb.checked;
        onUpdate();
      });
      const detail = [optRole.model || providerName(optRole.host), optRole.effort === 'xhigh' ? '超高' : optRole.effort === 'high' ? '高' : ''].filter(Boolean).join(' · ');
      lbl.append(cb, document.createTextNode(`开启「${optRole.name}」(@${optRole.mention}${detail ? ' · ' + detail : ''})`));
      optBar.append(lbl);
    }
    wrap.append(optBar);
  }

  // Compact editable role rows
  const rolesBox = document.createElement('div');
  rolesBox.className = 'draft-team-roles';
  teamCfg.roles.forEach((role, idx) => {
    const isEnabled = role.enabled !== false;
    const row = document.createElement('div');
    row.className = 'draft-role-row' + (isEnabled ? '' : ' is-disabled');

    const step = document.createElement('label');
    step.className = 'draft-role-step';
    const enableCb = document.createElement('input');
    enableCb.type = 'checkbox';
    enableCb.checked = isEnabled;
    enableCb.title = isEnabled ? '取消勾选可临时关闭此角色' : '勾选启用此角色';
    enableCb.addEventListener('change', () => {
      const enabledCount = teamCfg.roles.filter((x) => x.enabled !== false).length;
      if (!enableCb.checked && enabledCount <= 1) {
        enableCb.checked = true;
        return;
      }
      role.enabled = enableCb.checked;
      onUpdate();
    });
    step.append(enableCb, document.createTextNode(teamCfg.mode === 'pipeline' ? `${idx + 1}. @${role.mention}` : `@${role.mention}`));

    const nameIn = document.createElement('input');
    nameIn.type = 'text';
    nameIn.className = 'draft-role-input';
    nameIn.value = role.name || '';
    nameIn.placeholder = '角色名称';
    nameIn.title = role.prompt || '角色名称';
    nameIn.addEventListener('input', () => { role.name = nameIn.value; });

    const hostSel = document.createElement('select');
    hostSel.className = 'draft-role-select';
    for (const [hv, hl] of [['codex', 'ChatGPT / Codex'], ['claude', 'Claude'], ['antigravity', 'Antigravity']]) {
      const o = new Option(hl, hv);
      o.selected = role.host === hv;
      hostSel.append(o);
    }
    hostSel.addEventListener('change', () => {
      role.host = hostSel.value;
      role.model = '';
      onUpdate();
    });

    const harSel = document.createElement('select');
    harSel.className = 'draft-role-select';
    for (const [kv, kl] of [['auto', '默认通道'], ['app', '桌面原生 (CUA)'], ['cli', '轻量 CLI']]) {
      const o = new Option(kl, kv);
      o.selected = (role.harness || 'auto') === kv;
      harSel.append(o);
    }
    harSel.title = '选择客户端 Harness 执行通道（需要 GPT Computer Use 时选“桌面原生”）';
    harSel.addEventListener('change', () => { role.harness = harSel.value; });

    const isAgy = role.host === 'antigravity';
    const agySplit = isAgy ? splitTeamAgyModelEffort(role.model || '', role.effort || '') : null;
    const modSel = document.createElement('select');
    modSel.className = 'draft-role-select';
    const opts = roleModelOptionsForHost(role.host);
    const selectedModVal = isAgy ? agySplit.base : (role.model || '');
    const hasCur = opts.some(([v]) => v === selectedModVal);
    for (const [mv, ml] of (hasCur || !selectedModVal ? opts : [...opts, [selectedModVal, selectedModVal]])) {
      const o = new Option(ml, mv);
      o.selected = selectedModVal === mv;
      modSel.append(o);
    }
    modSel.addEventListener('change', () => {
      if (isAgy) {
        const fam = TEAM_AGY_FAMILIES.find((f) => f.id === modSel.value);
        const nextEff = fam && fam.id
          ? (fam.efforts.includes(agySplit.effort) ? agySplit.effort : (fam.defaultEffort || fam.efforts[0] || ''))
          : (role.effort || '');
        role.effort = nextEff;
        role.model = composeTeamAgyModelId(modSel.value, nextEff);
        onUpdate();
        return;
      }
      role.model = modSel.value;
      if (role.host === 'codex') onUpdate();
    });

    const effOpts = roleEffortOptionsForHost(role.host, role.model || '');
    let effSel = null;
    if (effOpts) {
      row.classList.add('has-effort');
      effSel = document.createElement('select');
      effSel.className = 'draft-role-select';
      effSel.title = '选择推理思考深度';
      const selectedEffVal = isAgy ? (agySplit.effort || '') : (role.effort || '');
      const hasCurEff = effOpts.some(([v]) => v === selectedEffVal);
      for (const [ev, el] of (hasCurEff || !selectedEffVal ? effOpts : [...effOpts, [selectedEffVal, selectedEffVal]])) {
        const o = new Option(el, ev);
        o.selected = selectedEffVal === ev;
        effSel.append(o);
      }
      effSel.addEventListener('change', () => {
        role.effort = effSel.value;
        if (isAgy && agySplit.base) {
          role.model = composeTeamAgyModelId(agySplit.base, effSel.value);
        }
      });
    }

    const delBtn = document.createElement('button');
    delBtn.type = 'button';
    delBtn.className = 'draft-role-del';
    delBtn.textContent = '×';
    delBtn.title = '移除此角色';
    delBtn.disabled = teamCfg.roles.length <= 1;
    delBtn.addEventListener('click', () => {
      if (teamCfg.roles.length <= 1) return;
      teamCfg.roles.splice(idx, 1);
      onUpdate();
    });

    if (effSel) row.append(step, nameIn, hostSel, harSel, modSel, effSel, delBtn);
    else row.append(step, nameIn, hostSel, harSel, modSel, delBtn);
    rolesBox.append(row);
  });
  wrap.append(rolesBox);

  // Add temporary role button + hint
  const foot = document.createElement('div');
  foot.className = 'draft-team-foot';
  const addWrap = document.createElement('div');
  addWrap.className = 'tm-add-group';
  const addSel = document.createElement('select');
  addSel.className = 'draft-role-select';
  addSel.append(new Option('＋ 临时添加角色…', ''));
  const lib = teamCatalog.roles.length ? teamCatalog.roles : defaultFallbackTeamConfig().roles;
  lib.forEach((tpl, i) => {
    addSel.append(new Option(`${tpl.name} (@${tpl.mention} · ${tpl.host})`, String(i)));
  });
  addSel.append(new Option('＋ 自定义空白角色', '__custom__'));
  addSel.addEventListener('change', () => {
    const val = addSel.value;
    if (!val) return;
    const n = teamCfg.roles.length + 1;
    if (val === '__custom__') {
      teamCfg.roles.push({
        id: `role-${n}`,
        mention: `role-${n}`,
        name: `协作者 ${n}`,
        color: '#059669',
        host: 'codex',
        harness: 'auto',
        model: '',
        effort: 'high',
        permission_mode: 'write',
        can_delegate: false,
        review_gate: false,
        pause_after: false,
        prompt: '',
      });
    } else {
      const picked = cloneTeamData(lib[Number(val)]);
      if (teamCfg.roles.some((r) => r.mention.toLowerCase() === picked.mention.toLowerCase())) {
        picked.mention = `${picked.mention}-${n}`;
        picked.id = `${picked.id}-${n}`;
      }
      teamCfg.roles.push(picked);
    }
    onUpdate();
  });
  addWrap.append(addSel);
  const tip = document.createElement('span');
  tip.textContent = '此次调整仅作用于当前会话，不改动全局预设；发送后可在输入框用 @角色 直接点名。';
  foot.append(addWrap, tip);
  wrap.append(foot);

  return wrap;
}

// ----- Session Upgrade & Mid-Conversation Roster Modal ------------------------------------------------------

let activeTeamModal = null;

function closeSessionTeamModal() {
  if (activeTeamModal) {
    activeTeamModal.remove();
    activeTeamModal = null;
  }
}

async function openSessionTeamModal(sessionId) {
  await loadTeamCatalog();
  const task = Array.isArray(tasks) ? tasks.find((x) => x.session_id === sessionId) : null;
  if (!task) return;
  closeSessionTeamModal();

  const isAlreadyTeam = !!task.team?.enabled;
  const workingCfg = isAlreadyTeam
    ? cloneTeamData({
      id: task.team.preset_id || 'session-team',
      name: task.team.name || '当前协同编队',
      mode: task.team.mode || 'pipeline',
      coordinator_role: task.team.coordinator_role || '',
      max_hops: task.team.max_hops || 6,
      max_revisions: task.team.max_revisions ?? 2,
      roles: task.team.roles || [],
    })
    : cloneTeamData(teamCatalog.presets[0] || defaultFallbackTeamConfig());

  let bindRoleId = workingCfg.roles.find((r) => r.host === task.provider)?.id || workingCfg.roles[0]?.id || '';
  let trustFolder = false;
  let immediatePrompt = '';
  let errText = '';
  let submitting = false;

  const backdrop = document.createElement('div');
  backdrop.className = 'team-modal-backdrop';
  backdrop.addEventListener('click', (e) => { if (e.target === backdrop) closeSessionTeamModal(); });
  activeTeamModal = backdrop;

  const renderModal = () => {
    const dialog = document.createElement('div');
    dialog.className = 'team-modal-dialog';
    dialog.setAttribute('role', 'dialog');
    dialog.setAttribute('aria-modal', 'true');

    const head = document.createElement('div');
    head.className = 'team-modal-head';
    const h3 = document.createElement('h3');
    h3.textContent = isAlreadyTeam ? '调整当前多 Agent 协同编队' : '开启多 Agent 协作（无感升级当前会话）';
    const closeBtn = document.createElement('button');
    closeBtn.type = 'button';
    closeBtn.className = 'subtle-button';
    closeBtn.textContent = '✕';
    closeBtn.addEventListener('click', closeSessionTeamModal);
    head.append(h3, closeBtn);

    const sub = document.createElement('p');
    sub.className = 'team-modal-sub';
    sub.textContent = isAlreadyTeam
      ? '随时拉入新角色、调整角色的模型/通道或切换协作模式，所有成员自动共享当前会话上下文账本。'
      : '当前单模型会话的历史记录将自动导入中央共享账本，左侧会话列表保持同一条不分裂，新角色立即无缝接手。';
    dialog.append(head, sub);

    dialog.append(buildCompactTeamEditor(workingCfg, () => {
      if (!workingCfg.roles.some((r) => r.id === bindRoleId)) bindRoleId = workingCfg.roles[0]?.id || '';
      renderModal();
    }));

    if (!isAlreadyTeam) {
      const bindWrap = document.createElement('label');
      bindWrap.className = 'tm-field';
      const bindLabel = document.createElement('span');
      bindLabel.className = 'tm-field-label';
      bindLabel.textContent = `将当前已有对话（${providerName(task.provider)}）纳管为哪个角色的原生子会话：`;
      const bindSel = document.createElement('select');
      bindSel.className = 'draft-role-select';
      for (const r of workingCfg.roles) {
        const o = new Option(`${r.name} (@${r.mention} · ${r.host})`, r.id);
        o.selected = r.id === bindRoleId;
        bindSel.append(o);
      }
      bindSel.addEventListener('change', () => { bindRoleId = bindSel.value; });
      bindWrap.append(bindLabel, bindSel);
      dialog.append(bindWrap);

      const promptWrap = document.createElement('label');
      promptWrap.className = 'tm-field';
      const pLabel = document.createElement('span');
      pLabel.className = 'tm-field-label';
      pLabel.textContent = '开启后立即执行的指令（选填，例如：@code-reviewer 帮我审查刚才改完的代码）：';
      const pIn = document.createElement('input');
      pIn.type = 'text';
      pIn.className = 'draft-role-input';
      pIn.value = immediatePrompt;
      pIn.placeholder = '留空则仅开启协同模式，稍后在下方输入框自由发言…';
      pIn.addEventListener('input', () => { immediatePrompt = pIn.value; });
      promptWrap.append(pLabel, pIn);
      dialog.append(promptWrap);
    }

    if (teamUsesClaude(workingCfg)) {
      const trustLbl = document.createElement('label');
      trustLbl.className = 'tm-check';
      const cb = document.createElement('input');
      cb.type = 'checkbox';
      cb.checked = trustFolder;
      cb.addEventListener('change', () => { trustFolder = cb.checked; });
      trustLbl.append(cb, document.createTextNode('若项目目录尚未被 Claude 信任，允许信任此工作区以便 Claude 角色执行'));
      dialog.append(trustLbl);
    }

    if (errText) {
      const errNode = document.createElement('div');
      errNode.className = 'modal-error';
      errNode.textContent = errText;
      dialog.append(errNode);
    }

    const actions = document.createElement('div');
    actions.className = 'team-modal-actions';
    if (isAlreadyTeam && !task?.is_team_root) {
      const exitB = document.createElement('button');
      exitB.type = 'button';
      exitB.className = 'subtle-button';
      exitB.disabled = submitting;
      exitB.textContent = '退出多 Agent 模式';
      exitB.style.marginRight = 'auto';
      exitB.addEventListener('click', async () => {
        submitting = true;
        errText = '';
        renderModal();
        try {
          const res = await fetch('/api/sessions/' + sessionId + '/team', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({action: 'disable'}),
          });
          const data = await readJson(res);
          if (!res.ok) throw new Error(data.error || '退出多 Agent 模式失败');
          closeSessionTeamModal();
          await refresh({silent: true});
          if (selected === sessionId) await openTask(sessionId, true);
          if (typeof showNotice === 'function') showNotice('已退出多 Agent 模式，恢复为单模型会话');
        } catch (err) {
          errText = err?.message || '退出失败';
          submitting = false;
          renderModal();
        }
      });
      actions.append(exitB);
    }
    const cancelB = document.createElement('button');
    cancelB.type = 'button';
    cancelB.className = 'subtle-button';
    cancelB.textContent = '取消';
    cancelB.addEventListener('click', closeSessionTeamModal);

    const submitB = document.createElement('button');
    submitB.type = 'button';
    submitB.className = 'send';
    submitB.disabled = submitting;
    submitB.textContent = submitting ? '正在保存…' : (isAlreadyTeam ? '保存编队变更' : '立即开启多 Agent 协作');
    submitB.addEventListener('click', async () => {
      submitting = true;
      errText = '';
      renderModal();
      try {
        const res = await fetch('/api/sessions/' + sessionId + '/team', {
          method: 'POST',
          headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({
            action: isAlreadyTeam ? 'update' : 'enable',
            team: workingCfg,
            bind_role_id: bindRoleId,
            trustFolder,
            prompt: isAlreadyTeam ? '' : immediatePrompt.trim(),
          }),
        });
        const data = await readJson(res);
        if (!res.ok) throw Error(data.error || '操作失败');
        closeSessionTeamModal();
        shownRevision = -1;
        fullReload = true;
        if (typeof refresh === 'function') await refresh();
      } catch (err) {
        errText = err.message;
        submitting = false;
        renderModal();
      }
    });
    actions.append(cancelB, submitB);
    dialog.append(actions);

    backdrop.replaceChildren(dialog);
  };

  renderModal();
  document.body.append(backdrop);
}

async function continueTeamCheckpoint(sessionId, note = '', harnessOverride = '') {
  if (!sessionId) return;
  try {
    const body = {action: 'continue_checkpoint', note};
    if (harnessOverride) body.harness_override = harnessOverride;
    const res = await fetch('/api/sessions/' + sessionId + '/team', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(body),
    });
    const data = await readJson(res);
    if (!res.ok) throw Error(data.error || '继续执行失败');
    if (typeof refresh === 'function') await refresh();
  } catch (err) {
    followup = {...(followup || {}), notice: '继续下一阶段失败：' + err.message};
    if (typeof showTask === 'function') showTask();
  }
}

async function retryTeamSession(sessionId) {
  if (!sessionId) return;
  try {
    const res = await fetch('/api/sessions/' + sessionId + '/team', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({action: 'retry'}),
    });
    const data = await readJson(res);
    if (!res.ok) throw Error(data.error || '重试多模型协同失败');
    if (typeof refresh === 'function') await refresh();
  } catch (err) {
    followup = {...(followup || {}), notice: '重试多模型协同失败：' + err.message};
    if (typeof showTask === 'function') showTask();
  }
}

// ----- Timeline Rendering for Team Events & Role Replies ----------------------------------------------------

function renderChangedFilesBar(files, sessionId) {
  if (!Array.isArray(files) || !files.length) return null;
  const bar = document.createElement('div');
  bar.className = 'team-files-bar';
  bar.append(document.createTextNode('工作区变更：'));
  for (const rawFile of files.slice(0, 12)) {
    const cleanPath = String(rawFile).replace(/\s*\(已删除\/还原\)$/, '');
    const chip = document.createElement('button');
    chip.type = 'button';
    chip.className = 'team-file-chip';
    chip.textContent = rawFile;
    chip.addEventListener('click', () => {
      const task = Array.isArray(tasks) ? tasks.find((x) => x.session_id === sessionId) : null;
      if (typeof openFilePreview === 'function' && task?.cwd && !String(rawFile).includes('已删除')) {
        openFilePreview(sessionId, cleanPath, task.cwd);
      }
    });
    bar.append(chip);
  }
  return bar;
}

function renderTeamEventCard(item, sessionId) {
  const tm = item.team_meta || {};
  if (tm.kind === 'plan') {
    const card = document.createElement('section');
    card.className = 'team-plan-card';
    const head = document.createElement('div');
    head.className = 'team-plan-head';
    head.textContent = '本轮多模型协同分工计划';
    card.append(head);
    const stages = Array.isArray(tm.stages) ? tm.stages : [];
    if (stages.length) {
      const list = document.createElement('div');
      list.className = 'team-plan-stages';
      stages.forEach((st, i) => {
        const row = document.createElement('div');
        row.className = 'team-plan-stage';
        const badge = document.createElement('span');
        badge.className = 'tm-step-num';
        badge.textContent = `第 ${i + 1} 棒`;
        row.append(badge);
        if (st.host) row.append(hostIcon(st.host));
        const title = document.createElement('strong');
        title.textContent = `${st.role_name || st.mention || '成员'} (@${st.mention || st.role_id || ''})`;
        row.append(title);
        if (st.phase_label) {
          const ph = document.createElement('span');
          ph.className = 'msg-team-model-tag';
          ph.textContent = st.phase_label;
          row.append(ph);
        }
        if (st.mandate) {
          const m = document.createElement('div');
          m.className = 'team-plan-mandate';
          m.textContent = st.mandate;
          row.append(m);
        }
        list.append(row);
      });
      card.append(list);
    } else if (item.text) {
      const desc = document.createElement('div');
      desc.className = 'team-handoff-desc';
      desc.textContent = item.text;
      card.append(desc);
    }
    return card;
  }

  if (tm.kind === 'checkpoint') {
    const cpKind = tm.checkpoint_kind || (tm.blocked_role_mention ? 'harness_unavailable' : 'stage_confirm');
    const isHarnessPause = cpKind === 'harness_unavailable';
    const isConvergencePause = cpKind === 'convergence_guard';
    const card = document.createElement('section');
    card.className = 'team-checkpoint-card' + ((isHarnessPause || isConvergencePause) ? ' is-warning' : '');
    const textWrap = document.createElement('div');
    textWrap.className = 'team-checkpoint-body';
    if (isHarnessPause) {
      const title = document.createElement('div');
      title.className = 'team-checkpoint-title';
      title.textContent = `桌面原生通道未连接 · @${tm.blocked_role_mention || '成员'}`;
      const detail = document.createElement('div');
      detail.textContent = item.text || tm.reason || '当前角色要求的桌面原生通道暂不可用，请连接桌面端后重试。';
      textWrap.append(title, detail);
    } else if (isConvergencePause) {
      const title = document.createElement('div');
      title.className = 'team-checkpoint-title';
      title.textContent = `多轮未收敛 · 自动熔断保护（@${tm.next_role_mention || '成员'}）`;
      const detail = document.createElement('div');
      detail.textContent = item.text || tm.reason || '同一角色连续多轮仍未收敛，已自动暂停等待你的决策。';
      textWrap.append(title, detail);
    } else {
      textWrap.textContent = item.text || `阶段「${tm.completed_role_name || ''}」已完成，等待确认进入下一阶段`;
    }
    const act = document.createElement('div');
    act.className = 'team-checkpoint-actions';
    const task = Array.isArray(tasks) ? tasks.find((x) => x.session_id === sessionId) : null;
    const activeCp = task?.team?.checkpoint;
    const isCurrentPause = task?.team?.status === 'paused_checkpoint'
      && (!tm.checkpoint_id || !activeCp?.checkpoint_id || tm.checkpoint_id === activeCp.checkpoint_id);
    if (isCurrentPause) {
      if (isHarnessPause) {
        const retryAppBtn = document.createElement('button');
        retryAppBtn.type = 'button';
        retryAppBtn.className = 'send';
        retryAppBtn.textContent = '已打开桌面端，重试继续';
        retryAppBtn.addEventListener('click', () => continueTeamCheckpoint(sessionId, '', ''));
        act.append(retryAppBtn);
        if (tm.can_fallback_cli) {
          const cliBtn = document.createElement('button');
          cliBtn.type = 'button';
          cliBtn.className = 'subtle-button';
          cliBtn.textContent = '本轮改用命令行通道继续';
          cliBtn.addEventListener('click', () => continueTeamCheckpoint(sessionId, '', 'cli'));
          act.append(cliBtn);
        }
      } else if (isConvergencePause) {
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'send';
        btn.textContent = `继续执行下一轮（@${tm.next_role_mention || '成员'}）`;
        btn.addEventListener('click', () => continueTeamCheckpoint(sessionId));
        act.append(btn);
      } else {
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'send';
        btn.textContent = `确认并交由 @${tm.next_role_mention || '下一角色'} 继续`;
        btn.addEventListener('click', () => continueTeamCheckpoint(sessionId));
        act.append(btn);
      }
    }
    card.append(textWrap, act);
    return card;
  }

  // Handoff card
  const card = document.createElement('section');
  card.className = 'team-handoff-card' + (tm.verdict === 'REVISE' ? ' is-revise' : '');
  const head = document.createElement('div');
  head.className = 'team-handoff-head';
  if (tm.from_host) head.append(hostIcon(tm.from_host));
  const fromSpan = document.createElement('span');
  fromSpan.textContent = `${tm.from_role || tm.from_mention || '上游'} (@${tm.from_mention || ''})`;
  const arrow = document.createElement('span');
  arrow.className = 'team-handoff-arrow';
  arrow.textContent = tm.verdict === 'REVISE' ? '↺ 打回返修 →' : '──▶ 交接给';
  head.append(fromSpan, arrow);
  if (tm.to_host) head.append(hostIcon(tm.to_host));
  const toSpan = document.createElement('span');
  toSpan.textContent = `${tm.to_role || tm.to_mention || '下游'} (@${tm.to_mention || ''})`;
  head.append(toSpan);
  if (tm.verdict) {
    const v = document.createElement('span');
    v.className = 'msg-verdict-badge ' + (tm.verdict === 'REVISE' ? 'is-revise' : 'is-pass');
    v.textContent = tm.verdict === 'REVISE' ? '需返修' : '评审通过';
    head.append(v);
  }
  const desc = document.createElement('div');
  desc.className = 'team-handoff-desc';
  desc.textContent = item.text || '';
  card.append(head, desc);
  const fbar = renderChangedFilesBar(tm.changed_files, sessionId);
  if (fbar) card.append(fbar);
  return card;
}

function decorateTeamAssistantHead(head, label, item, process) {
  const tm = item.team_meta;
  if (!tm) return false;
  label.className = 'host-label';
  const pill = document.createElement('span');
  pill.className = 'msg-team-role-pill';
  if (tm.color) pill.dataset.tone = tm.color;
  pill.append(
    hostIcon(tm.host || 'codex'),
    document.createTextNode(`${tm.role_name || tm.mention || '协作者'} @${tm.mention || tm.role_id || ''}` + (process ? ' · 过程记录' : '')),
  );
  label.replaceChildren(pill);

  const effHarness = tm.actual_harness || tm.harness;
  const hostModelText = [
    providerName(tm.host || 'codex'),
    effHarness === 'app' ? '桌面原生' : effHarness === 'cli' ? 'CLI' : '',
    tm.phase_label || '',
    tm.model || '',
  ].filter(Boolean).join(' · ');
  if (hostModelText) {
    const mtag = document.createElement('span');
    mtag.className = 'msg-team-model-tag';
    mtag.textContent = hostModelText;
    head.append(mtag);
  }
  if (tm.verdict && !process) {
    const v = document.createElement('span');
    v.className = 'msg-verdict-badge ' + (tm.verdict === 'REVISE' ? 'is-revise' : 'is-pass');
    v.textContent = tm.verdict === 'REVISE' ? '打回返修' : '通过';
    head.append(v);
  }
  return true;
}

// ----- Composer @Role Quick Mention Bar & Inline `@` Autocomplete Popover -----------------------------------

let teamMentionPopoverState = {open: false, items: [], selectedIndex: 0, range: null};

function activeTeamRolesForComposer() {
  if (typeof draft !== 'undefined' && draft && (!selected || !tasks?.some?.((x) => x.session_id === selected))) {
    if (draft.host === 'team' && Array.isArray(draft.team?.roles) && draft.team.roles.length) {
      return draft.team.roles.filter((r) => r.enabled !== false);
    }
    return [];
  }
  const task = typeof selected !== 'undefined' && selected && Array.isArray(tasks)
    ? tasks.find((x) => x.session_id === selected)
    : null;
  if (task?.team?.enabled && Array.isArray(task.team.roles) && task.team.roles.length) {
    return task.team.roles.filter((r) => r.enabled !== false);
  }
  return [];
}

function findActiveAtMention(text, cursor) {
  if (typeof text !== 'string') return null;
  const pos = typeof cursor === 'number' && cursor >= 0 ? Math.min(cursor, text.length) : text.length;
  const before = text.slice(0, pos);
  const m = /(?:^|[\s([（【「『,，。；;：:、])[@＠]([a-zA-Z0-9_\u4e00-\u9fff-]{0,32})$/.exec(before);
  if (!m) return null;
  const query = m[1] || '';
  return {start: pos - query.length - 1, end: pos, query};
}

function closeTeamMentionPopover() {
  teamMentionPopoverState = {open: false, items: [], selectedIndex: 0, range: null};
  const pop = $('team-mention-popover');
  if (pop) {
    pop.hidden = true;
    pop.replaceChildren();
  }
}

function insertTeamMentionAtCursor(role, range = null) {
  const input = $('prompt');
  if (!input || input.disabled || !role) return;
  const val = String(input.value || '');
  const curStart = typeof input.selectionStart === 'number' ? input.selectionStart : val.length;
  const curEnd = typeof input.selectionEnd === 'number' ? input.selectionEnd : curStart;
  const start = range ? range.start : curStart;
  const end = range ? range.end : curEnd;
  const before = val.slice(0, start);
  const after = val.slice(end);
  const needLeadSpace = !range && before.length > 0 && !/[\s([（【「『,，。；;：:、]$/.test(before);
  const insertText = (needLeadSpace ? ' ' : '') + `@${role.mention} `;
  const nextVal = before + insertText + (after.startsWith(' ') ? after.slice(1) : after);
  const nextPos = before.length + insertText.length;
  input.value = nextVal;
  if (typeof input.setSelectionRange === 'function') {
    try { input.setSelectionRange(nextPos, nextPos); } catch (e) {}
  }
  closeTeamMentionPopover();
  if (typeof promptDrafts !== 'undefined' && promptDrafts?.save) {
    if (typeof selected !== 'undefined' && selected) promptDrafts.save(selected, nextVal);
    else if (typeof draft !== 'undefined' && draft) promptDrafts.save('new:' + draft.root, nextVal);
  }
  if (typeof schedulePromptResize === 'function') schedulePromptResize();
  if (typeof input.focus === 'function') input.focus();
}

function renderTeamMentionPopover() {
  const card = $('composer-card');
  if (!card) return;
  const hostContainer = card.parentElement || card;
  let pop = $('team-mention-popover');
  if (!pop) {
    pop = document.createElement('div');
    pop.id = 'team-mention-popover';
    pop.className = 'team-mention-popover';
    pop.setAttribute('role', 'listbox');
    pop.hidden = true;
    if (hostContainer !== card && typeof hostContainer.insertBefore === 'function') {
      hostContainer.insertBefore(pop, card);
    } else {
      hostContainer.append(pop);
    }
  }
  const {open, items, selectedIndex, range} = teamMentionPopoverState;
  if (!open || !items.length) {
    pop.hidden = true;
    pop.replaceChildren();
    return;
  }
  pop.hidden = false;
  const head = document.createElement('div');
  head.className = 'team-mention-popover-head';
  head.textContent = '选择协同角色（↑↓ 切换，回车插入）';
  const nodes = [head];
  items.forEach((r, idx) => {
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'team-mention-option' + (idx === selectedIndex ? ' is-active' : '');
    btn.setAttribute('role', 'option');
    btn.setAttribute('aria-selected', idx === selectedIndex ? 'true' : 'false');
    const main = document.createElement('span');
    main.className = 'team-mention-option-main';
    main.append(hostIcon(r.host), document.createTextNode(`@${r.mention} ${r.name}`));
    const meta = document.createElement('span');
    meta.className = 'team-mention-option-meta';
    meta.textContent = [providerName(r.host), r.model || ''].filter(Boolean).join(' · ');
    btn.append(main, meta);
    btn.addEventListener('mousedown', (ev) => { ev.preventDefault(); });
    btn.addEventListener('click', () => insertTeamMentionAtCursor(r, range));
    nodes.push(btn);
  });
  pop.replaceChildren(...nodes);
}

function updateTeamMentionPopover() {
  const input = $('prompt');
  if (!input || input.disabled) {
    closeTeamMentionPopover();
    return;
  }
  const roles = activeTeamRolesForComposer();
  if (!roles.length) {
    closeTeamMentionPopover();
    return;
  }
  const range = findActiveAtMention(input.value || '', input.selectionStart);
  if (!range) {
    closeTeamMentionPopover();
    return;
  }
  const q = range.query.toLowerCase();
  const matched = q
    ? roles.filter((r) => [r.mention, r.name, r.host, r.model].some((f) => String(f || '').toLowerCase().includes(q)))
    : roles.slice();
  if (!matched.length) {
    closeTeamMentionPopover();
    return;
  }
  const prevIdx = teamMentionPopoverState.open ? teamMentionPopoverState.selectedIndex : 0;
  teamMentionPopoverState = {
    open: true,
    items: matched,
    selectedIndex: Math.max(0, Math.min(prevIdx, matched.length - 1)),
    range,
  };
  renderTeamMentionPopover();
}

function handleTeamMentionKeydown(event) {
  if (!teamMentionPopoverState.open || !teamMentionPopoverState.items.length) return false;
  const count = teamMentionPopoverState.items.length;
  if (event.key === 'ArrowDown') {
    event.preventDefault();
    teamMentionPopoverState.selectedIndex = (teamMentionPopoverState.selectedIndex + 1) % count;
    renderTeamMentionPopover();
    return true;
  }
  if (event.key === 'ArrowUp') {
    event.preventDefault();
    teamMentionPopoverState.selectedIndex = (teamMentionPopoverState.selectedIndex - 1 + count) % count;
    renderTeamMentionPopover();
    return true;
  }
  if ((event.key === 'Enter' || event.key === 'Tab') && !event.shiftKey && !event.isComposing) {
    event.preventDefault();
    const picked = teamMentionPopoverState.items[teamMentionPopoverState.selectedIndex] || teamMentionPopoverState.items[0];
    insertTeamMentionAtCursor(picked, teamMentionPopoverState.range);
    return true;
  }
  if (event.key === 'Escape') {
    event.preventDefault();
    closeTeamMentionPopover();
    return true;
  }
  return false;
}

if (typeof document !== 'undefined' && typeof document.addEventListener === 'function') {
  document.addEventListener('pointerdown', (ev) => {
    if (!teamMentionPopoverState.open) return;
    const pop = $('team-mention-popover');
    const input = $('prompt');
    const target = ev.target;
    if ((pop && pop.contains?.(target)) || (input && target === input)) return;
    closeTeamMentionPopover();
  });
}

function renderTeamMentionBar(task) {
  let bar = $('team-mention-menu');
  const card = $('composer-card');
  if (!card) return;
  if (!bar) {
    bar = document.createElement('div');
    bar.id = 'team-mention-menu';
    bar.className = 'team-mention-menu';
    bar.hidden = true;
    card.insertBefore(bar, $('form'));
  }
  if (!task?.team?.enabled || !Array.isArray(task.team.roles) || !task.team.roles.length) {
    bar.hidden = true;
    bar.replaceChildren();
    closeTeamMentionPopover();
    return;
  }
  bar.hidden = false;
  const hint = document.createElement('span');
  hint.className = 'team-mention-hint';
  hint.textContent = task.team.mode === 'pipeline' ? '流水线成员（输入 @ 或点击插入）：' : '协同成员（输入 @ 或点击插入）：';
  bar.replaceChildren(hint);

  for (const r of task.team.roles.filter((x) => x.enabled !== false)) {
    const chip = document.createElement('button');
    chip.type = 'button';
    chip.className = 'team-mention-item';
    chip.title = `${r.name} · ${providerName(r.host)}${r.model ? ' / ' + r.model : ''}\n${r.prompt || ''}`;
    chip.append(hostIcon(r.host), document.createTextNode(`@${r.mention} ${r.name}`));
    chip.addEventListener('mousedown', (ev) => { ev.preventDefault(); });
    chip.addEventListener('click', () => insertTeamMentionAtCursor(r));
    bar.append(chip);
  }
}

function teamStateSummaryText(task) {
  const tm = task?.team;
  if (!tm?.enabled) return '';
  if (tm.status === 'paused_checkpoint' && tm.checkpoint) {
    if (tm.checkpoint.kind === 'harness_unavailable' || tm.checkpoint.blocked_role_mention) {
      const who = tm.checkpoint.blocked_role_name || tm.checkpoint.blocked_role_mention || '当前角色';
      return `协同已暂停：「${who}」所需的桌面原生通道未连接，请在上方选择重试桌面原生或本轮改用命令行通道继续。`;
    }
    return `阶段「${tm.checkpoint.completed_role_name || ''}」已完成，可点击上方「确认并继续」交由 @${tm.checkpoint.next_role_mention || '下一角色'}，或在下方补充说明。`;
  }
  if (tm.status === 'failed') {
    const errText = tm.last_error || '协同编排发生异常';
    const tail = task.status === 'running' ? '（底层宿主仍在收尾中，稍后可点击重试）' : '（可点击右侧「重试」重新发起本轮协同）';
    return `多模型协同异常：${errText}${tail}`;
  }
  if (tm.status === 'stopped') {
    return '已停止本轮多模型协同，可点击「重试」或直接输入新指令继续。';
  }
  if (tm.status === 'running') {
    const stepPart = tm.stage_index && tm.total_stages ? `（第 ${tm.stage_index}/${tm.total_stages} 步）` : '';
    const revPart = tm.revision_count > 0 ? ` · 第 ${tm.revision_count} 次返修` : '';
    const matchedRole = (Array.isArray(tm.roles) ? tm.roles : []).find((r) => r.id === tm.active_role_id);
    const roleName = tm.active_role_name || matchedRole?.name || '';
    const hostKey = tm.active_role_host || matchedRole?.host || '';
    const chan = tm.active_harness === 'app' ? ' · 桌面原生' : tm.active_harness === 'cli' ? ' · CLI' : '';
    if (roleName && hostKey) {
      return `正在执行协同任务${stepPart}${revPart}：当前由「${roleName}」（${providerName(hostKey)}${chan}）处理中…`;
    }
    return `正在协调多模型任务${stepPart}${revPart}…`;
  }
  if (task.status === 'running') {
    return '底层会话正在收尾中，完成后可继续发起多模型协同。';
  }
  if (tm.last_error) {
    return `上次协同执行异常：${tm.last_error}`;
  }
  return `多 Agent 协同已开启（${tm.name} · ${tm.mode === 'pipeline' ? '顺序流水线' : '智能主控'}）：直接发送走编队流程，可在提示词中自由指定分工顺序，或点击角色胶囊单独 @点名。`;
}

// ----- Real-Time Multi-Role Task Flow Diagram Bar -----------------------------------------------------------

let teamFlowCollapsed = false;

function formatFlowDuration(ms) {
  if (typeof ms !== 'number' || !Number.isFinite(ms) || ms <= 0) return '';
  const sec = Math.round(ms / 1000);
  if (sec < 60) return `${sec}s`;
  const m = Math.floor(sec / 60);
  const s = sec % 60;
  return s ? `${m}m${s}s` : `${m}m`;
}

function scrollToTeamServerMessage(msgIndex) {
  const container = $('messages');
  if (!container || typeof msgIndex !== 'number') return;
  const target = container.querySelector?.(`[data-key="server-${msgIndex}"]`)
    || [...(container.children || [])].find((el) => el?.dataset?.key === `server-${msgIndex}`);
  if (target && typeof target.scrollIntoView === 'function') {
    target.scrollIntoView({behavior: 'smooth', block: 'center'});
  }
}

function buildTeamFlowModel(task, msgs) {
  const tm = task?.team;
  if (!tm?.enabled) return null;
  const allRoles = Array.isArray(tm.roles) ? tm.roles : [];
  const enabledRoles = allRoles.filter((r) => r.enabled !== false);
  const roleById = new Map(allRoles.map((r) => [r.id, r]));
  const list = Array.isArray(msgs) ? msgs : [];

  // Scope flow diagram to the latest turn (from the last user message onward)
  let lastUserIdx = -1;
  for (let i = list.length - 1; i >= 0; i--) {
    if (list[i]?.role === 'user') {
      lastUserIdx = i;
      break;
    }
  }
  const turnStart = lastUserIdx >= 0 ? lastUserIdx + 1 : 0;
  let planStages = null;
  const executed = [];
  let pendingHandoff = null;
  let liveInfo = null;

  for (let i = turnStart; i < list.length; i++) {
    const m = list[i];
    const meta = m?.team_meta;
    if (!meta) continue;
    if (meta.kind === 'plan' && Array.isArray(meta.stages) && meta.stages.length) {
      planStages = meta.stages;
    } else if (meta.kind === 'handoff') {
      pendingHandoff = {
        verdict: meta.verdict || '',
        text: String(m.text || '').trim(),
      };
    } else if (meta.kind === 'role_reply' && !meta.imported_baseline) {
      executed.push({
        msgIndex: i,
        role_id: meta.role_id || '',
        role_name: meta.role_name || meta.mention || '成员',
        mention: meta.mention || meta.role_id || '',
        host: meta.host || 'codex',
        color: meta.color || '',
        harness: meta.actual_harness || meta.harness || '',
        phase_label: meta.phase_label || '',
        verdict: meta.verdict || '',
        duration_ms: m.turn_metrics?.duration_ms || meta.turn_metrics?.duration_ms || 0,
        changed_files: Array.isArray(meta.changed_files) ? meta.changed_files : [],
        excerpt: String(m.text || '').replace(/\s+/g, ' ').trim().slice(0, 72),
        incomingHandoff: pendingHandoff,
      });
      pendingHandoff = null;
    } else if (meta.kind === 'role_live') {
      const toolSummary = Array.isArray(m.tool_steps) && m.tool_steps.length
        ? m.tool_steps[m.tool_steps.length - 1]
        : null;
      const liveText = String(m.text || '').replace(/\s+/g, ' ').trim()
        || (toolSummary ? `${toolSummary.name || '工具'}${toolSummary.summary ? '：' + toolSummary.summary : ''}` : '');
      if (liveText) liveInfo = liveText.slice(0, 80);
    }
  }

  const nodes = [];
  const visitedIds = new Set();

  for (const step of executed) {
    if (step.role_id) visitedIds.add(step.role_id);
    if (nodes.length > 0) {
      nodes.push({
        type: 'arrow',
        revise: step.incomingHandoff?.verdict === 'REVISE',
        title: step.incomingHandoff?.text || '流转至下一角色',
      });
    }
    const dur = formatFlowDuration(step.duration_ms);
    const subParts = [step.phase_label, dur, step.changed_files.length ? `${step.changed_files.length} 个文件` : ''].filter(Boolean);
    nodes.push({
      type: 'node',
      state: 'done',
      msgIndex: step.msgIndex,
      role_id: step.role_id,
      role_name: step.role_name,
      mention: step.mention,
      host: step.host,
      color: step.color,
      harness: step.harness,
      verdict: step.verdict,
      subtext: subParts.join(' · ') || '已完成',
      title: step.excerpt || `${step.role_name} 已完成`,
    });
  }

  // Active running or paused node
  let activeBrief = String(tm.active_task_brief || liveInfo || '').trim();
  let activeRoleObj = null;
  if (tm.status === 'running') {
    activeRoleObj = roleById.get(tm.active_role_id) || (tm.active_role_name ? {
      id: tm.active_role_id || '',
      name: tm.active_role_name,
      mention: tm.active_role_id || '',
      host: tm.active_role_host || 'codex',
      color: '',
    } : null);
    if (activeRoleObj) {
      if (activeRoleObj.id) visitedIds.add(activeRoleObj.id);
      if (nodes.length > 0) {
        nodes.push({
          type: 'arrow',
          revise: pendingHandoff?.verdict === 'REVISE',
          title: pendingHandoff?.text || '正在交接执行',
        });
      }
      const chan = tm.active_harness === 'app' ? '桌面原生' : tm.active_harness === 'cli' ? 'CLI' : '';
      nodes.push({
        type: 'node',
        state: 'active',
        role_id: activeRoleObj.id,
        role_name: activeRoleObj.name || activeRoleObj.mention,
        mention: activeRoleObj.mention || activeRoleObj.id,
        host: activeRoleObj.host || 'codex',
        color: activeRoleObj.color || '',
        harness: tm.active_harness || activeRoleObj.harness || '',
        subtext: activeBrief || (chan ? `${chan} · 执行中…` : '执行中…'),
        title: activeBrief || '当前正在执行',
      });
    }
  } else if (tm.status === 'paused_checkpoint' && tm.checkpoint) {
    const cp = tm.checkpoint;
    const isHarnessPause = cp.kind === 'harness_unavailable' || !!cp.blocked_role_mention;
    const pausedRoleId = cp.blocked_role_id || '';
    const pausedRole = roleById.get(pausedRoleId) || allRoles.find((r) => r.mention === (cp.blocked_role_mention || cp.next_role_mention));
    if (pausedRole?.id) visitedIds.add(pausedRole.id);
    if (nodes.length > 0) {
      nodes.push({type: 'arrow', revise: false, title: '暂停等待处理'});
    }
    nodes.push({
      type: 'node',
      state: 'paused',
      role_id: pausedRole?.id || pausedRoleId,
      role_name: cp.blocked_role_name || cp.next_role_name || pausedRole?.name || '下一角色',
      mention: cp.blocked_role_mention || cp.next_role_mention || pausedRole?.mention || '',
      host: cp.blocked_host || pausedRole?.host || 'codex',
      color: pausedRole?.color || '',
      subtext: isHarnessPause ? '等待桌面端/切换 CLI' : '等待确认继续',
      title: cp.reason || '当前阶段已暂停等待确认',
    });
  }

  // Upcoming planned stages (pipeline / custom plan) OR standby roles (dynamic mode)
  const effectivePlan = planStages || (tm.mode === 'pipeline'
    ? enabledRoles.map((r, i) => ({
      role_id: r.id,
      role_name: r.name,
      mention: r.mention,
      host: r.host,
      color: r.color,
      phase_label: r.review_gate && i > 0 ? '验收门禁' : '',
    }))
    : null);

  if (effectivePlan && effectivePlan.length) {
    const startUpcoming = tm.status === 'running'
      ? Math.max(executed.length + 1, Number(tm.stage_index || 0))
      : tm.status === 'paused_checkpoint'
        ? (Number(tm.checkpoint?.next_stage_index ?? executed.length) + 1)
        : executed.length === 0 ? 0 : effectivePlan.length;
    for (let j = startUpcoming; j < effectivePlan.length; j++) {
      const st = effectivePlan[j];
      const r = roleById.get(st.role_id) || st;
      if (nodes.length > 0) nodes.push({type: 'arrow', pending: true, title: '待流转'});
      nodes.push({
        type: 'node',
        state: 'pending',
        role_id: st.role_id || r.id || '',
        role_name: st.role_name || r.name || st.mention || '成员',
        mention: st.mention || r.mention || '',
        host: st.host || r.host || 'codex',
        color: st.color || r.color || '',
        subtext: st.phase_label || '待执行',
        title: `${st.role_name || r.name}（待执行）`,
      });
    }
  } else {
    const standby = enabledRoles.filter((r) => !visitedIds.has(r.id));
    if (standby.length) {
      nodes.push({type: 'divider', label: '待命'});
      for (const r of standby) {
        nodes.push({
          type: 'node',
          state: 'standby',
          role_id: r.id,
          role_name: r.name,
          mention: r.mention,
          host: r.host,
          color: r.color,
          subtext: r.can_delegate ? '主控' : '按需委派',
          title: `${r.name} (@${r.mention}) · 待命`,
        });
      }
    }
  }

  // Summary headline
  let tone = 'idle';
  let headline = `${tm.name || '多模型协同'} · 就绪`;
  if (tm.status === 'running') {
    tone = 'running';
    const who = activeRoleObj ? `${activeRoleObj.name} (@${activeRoleObj.mention})` : '成员';
    const chan = tm.active_harness === 'app' ? '桌面原生' : tm.active_harness === 'cli' ? 'CLI' : '';
    const hostPart = [activeRoleObj?.host ? providerName(activeRoleObj.host) : '', chan].filter(Boolean).join(' · ');
    headline = `当前执行：${who}${hostPart ? `（${hostPart}）` : ''}${activeBrief ? ` — ${activeBrief}` : ''}`;
  } else if (tm.status === 'paused_checkpoint') {
    tone = 'paused';
    const who = tm.checkpoint?.blocked_role_name || tm.checkpoint?.next_role_name || '成员';
    headline = `已暂停：等待「${who}」确认或连接桌面端`;
  } else if (tm.status === 'failed') {
    tone = 'failed';
    headline = `协同异常：${tm.last_error || '执行中断'}`;
  } else if (tm.status === 'stopped') {
    tone = 'stopped';
    headline = '已停止本轮协同';
  } else if (executed.length > 0) {
    tone = 'done';
    headline = `本轮协同已完成 · 共流转 ${executed.length} 棒`;
  }

  let progressText = '';
  if (tm.stage_index && tm.total_stages && tm.status === 'running') {
    progressText = `第 ${tm.stage_index}/${tm.total_stages} 步`;
  } else if (executed.length > 0) {
    progressText = `已流转 ${executed.length} 棒`;
  } else {
    progressText = `${enabledRoles.length} 位成员就绪`;
  }

  return {
    tone,
    headline,
    progressText,
    revisionCount: Number(tm.revision_count || 0),
    nodes,
  };
}

function renderTeamFlowBar(task) {
  const conv = $('conversation');
  let bar = $('team-flow-bar');
  if (!task?.team?.enabled) {
    if (bar) {
      bar.hidden = true;
      bar.replaceChildren();
    }
    return;
  }
  if (!bar) {
    if (!conv || !conv.parentElement) return;
    bar = document.createElement('section');
    bar.id = 'team-flow-bar';
    bar.className = 'team-flow-bar';
    bar.setAttribute('aria-label', '多模型任务流转图');
    conv.parentElement.insertBefore(bar, conv);
  }
  const model = buildTeamFlowModel(task, typeof serverMessages !== 'undefined' ? serverMessages : []);
  if (!model) {
    bar.hidden = true;
    bar.replaceChildren();
    return;
  }
  bar.hidden = false;
  bar.dataset.tone = model.tone;

  const head = document.createElement('div');
  head.className = 'team-flow-head';

  const left = document.createElement('div');
  left.className = 'team-flow-status';
  const dot = document.createElement('span');
  dot.className = 'team-flow-dot is-' + model.tone;
  const text = document.createElement('span');
  text.className = 'team-flow-headline';
  text.textContent = model.headline;
  text.title = model.headline;
  left.append(dot, text);

  const right = document.createElement('div');
  right.className = 'team-flow-meta';
  const prog = document.createElement('span');
  prog.className = 'team-flow-chip';
  prog.textContent = model.progressText;
  right.append(prog);
  if (model.revisionCount > 0) {
    const rev = document.createElement('span');
    rev.className = 'team-flow-chip is-revise';
    rev.textContent = `返修 ${model.revisionCount} 次`;
    right.append(rev);
  }
  const toggleBtn = document.createElement('button');
  toggleBtn.type = 'button';
  toggleBtn.className = 'team-flow-toggle';
  toggleBtn.textContent = teamFlowCollapsed ? '展开流转图' : '收起';
  toggleBtn.addEventListener('click', () => {
    teamFlowCollapsed = !teamFlowCollapsed;
    renderTeamFlowBar(task);
  });
  right.append(toggleBtn);
  head.append(left, right);

  const children = [head];
  if (!teamFlowCollapsed && model.nodes.length) {
    const track = document.createElement('div');
    track.className = 'team-flow-track';
    for (const item of model.nodes) {
      if (item.type === 'arrow') {
        const arr = document.createElement('span');
        arr.className = 'team-flow-arrow' + (item.revise ? ' is-revise' : item.pending ? ' is-pending' : '');
        arr.textContent = item.revise ? '↺ 返修 →' : '→';
        arr.title = item.title || '';
        track.append(arr);
        continue;
      }
      if (item.type === 'divider') {
        const div = document.createElement('span');
        div.className = 'team-flow-divider';
        div.textContent = item.label || '待命';
        track.append(div);
        continue;
      }
      const isClickable = item.state === 'done' && typeof item.msgIndex === 'number';
      const nodeEl = document.createElement(isClickable ? 'button' : 'div');
      if (isClickable) nodeEl.type = 'button';
      nodeEl.className = `team-flow-node is-${item.state}`;
      if (item.color) nodeEl.dataset.tone = item.color;
      nodeEl.title = item.title || '';
      if (isClickable) {
        nodeEl.addEventListener('click', () => scrollToTeamServerMessage(item.msgIndex));
      }
      const topLine = document.createElement('div');
      topLine.className = 'team-flow-node-top';
      const mark = document.createElement('span');
      mark.className = 'team-flow-node-mark';
      mark.textContent = item.state === 'done' ? '✓' : item.state === 'active' ? '●' : item.state === 'paused' ? '⏸' : '○';
      topLine.append(mark);
      if (item.host) topLine.append(hostIcon(item.host));
      const nameSpan = document.createElement('span');
      nameSpan.className = 'team-flow-node-name';
      nameSpan.textContent = item.role_name || item.mention;
      topLine.append(nameSpan);
      if (item.verdict) {
        const vb = document.createElement('span');
        vb.className = 'team-flow-verdict ' + (item.verdict === 'REVISE' ? 'is-revise' : 'is-pass');
        vb.textContent = item.verdict === 'REVISE' ? '打回' : '通过';
        topLine.append(vb);
      }
      const subLine = document.createElement('div');
      subLine.className = 'team-flow-node-sub';
      subLine.textContent = item.subtext || '';
      nodeEl.append(topLine, subLine);
      track.append(nodeEl);
    }
    children.push(track);
  }
  bar.replaceChildren(...children);
}
