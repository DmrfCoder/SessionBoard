// Multi-Agent Team Mode frontend integration:
// 1) Catalog loading & sync (`/api/teams/catalog`)
// 2) Draft inline Team Preset & per-task Role Customizer
// 3) Mid-conversation Single -> Team Session upgrade & live Roster Editor modal
// 4) Unified Timeline rendering (role header badges, handoff cards, checkpoint cards, changed-file chips)
// 5) Composer `@role` quick mention bar & autocomplete

function delegationParseUiText(key) {
  const fallback = key === 'redelegate' ? '重新派发' : '已拦截：主控派单指令解析异常，未能启动执行角色';
  return typeof Tatai !== 'undefined' && Tatai.i18n?.t
    ? Tatai.i18n.t(`teams.${key}`, {}, fallback) : fallback;
}

const teamCatalogByComputer = new Map();
let teamCatalogComputerId = '';
let teamCatalog = {presets: [], roles: [], host_hints: {}};
let teamCatalogLoaded = false;
let teamCatalogRequest = null;
const COMPANY_CHANNEL_PAUSE_TITLE = '公司渠道暂不可用 · 已暂停等待恢复';

function companyPauseTitle(cp) {
  return (typeof cp?.pause_title === 'string' && cp.pause_title.trim()) || COMPANY_CHANNEL_PAUSE_TITLE;
}

function companyPauseResumeHint(cp) {
  return (typeof cp?.resume_hint === 'string' && cp.resume_hint.trim()) || '渠道恢复后可点击上方「重试继续」。';
}

const TEAM_ICON_SVG = '<svg viewBox="0 0 16 16" aria-hidden="true"><rect width="16" height="16" rx="4" fill="#2563eb"/><circle cx="5.3" cy="6" r="1.7" fill="#fff"/><circle cx="10.7" cy="6" r="1.7" fill="#93c5fd"/><path d="M2.7 12.2c0-1.6 1.2-2.6 2.7-2.6s2.7 1 2.7 2.6" fill="none" stroke="#fff" stroke-width="1.5" stroke-linecap="round"/><path d="M8.3 12.2c.1-1.4 1.1-2.3 2.4-2.3 1.3 0 2.3.9 2.4 2.3" fill="none" stroke="#93c5fd" stroke-width="1.4" stroke-linecap="round"/></svg>';

function cloneTeamData(obj) {
  return JSON.parse(JSON.stringify(obj));
}

function replaceTeamConfigInPlace(target, source) {
  if (!target || typeof target !== 'object') return target;
  const cloned = cloneTeamData(source);
  for (const key of Object.keys(target)) delete target[key];
  Object.assign(target, cloned);
  return target;
}

function activeTeamCatalogComputerId() {
  return (typeof currentActiveComputerId === 'function' ? currentActiveComputerId() : '') || 'local';
}

function teamPresetPreferenceGuest() {
  return (typeof isShareGuest === 'function' && isShareGuest())
    || (typeof Tatai !== 'undefined' && !!Tatai.shareGuest?.active);
}

const pendingTeamPresetPreferences = new Map();

function getLastNewSessionTeamPresetId(scope = activeTeamCatalogComputerId()) {
  try { return globalThis.localStorage?.getItem('tower-last-team-preset:' + scope) || ''; }
  catch { return ''; }
}

function rememberLastTeamPresetId(presetId, {persistRemote = true} = {}) {
  if (teamPresetPreferenceGuest() || typeof presetId !== 'string' || !presetId.trim()) return;
  const scope = activeTeamCatalogComputerId();
  try { globalThis.localStorage?.setItem('tower-last-team-preset:' + scope, presetId); } catch {}
  if (!persistRemote) return;
  const request = {};
  pendingTeamPresetPreferences.set(scope, request);
  try {
    Promise.resolve(fetch('/api/ui-preferences', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({last_team_preset_id: presetId}),
    })).catch(() => {}).finally(() => {
      if (pendingTeamPresetPreferences.get(scope) === request) pendingTeamPresetPreferences.delete(scope);
    });
  } catch { if (pendingTeamPresetPreferences.get(scope) === request) pendingTeamPresetPreferences.delete(scope); }
}

function resolveDefaultDraftTeamPreset(presets, preferredId = '') {
  return presets.find(p => p.id === (preferredId || getLastNewSessionTeamPresetId()))
    || presets[0] || defaultFallbackTeamConfig();
}

function syncLastTeamPresetPreference(uiPrefs, compId = activeTeamCatalogComputerId()) {
  if (teamPresetPreferenceGuest() || !uiPrefs || !Object.hasOwn(uiPrefs, 'last_team_preset_id')
    || pendingTeamPresetPreferences.has(compId)) return;
  const id = typeof uiPrefs.last_team_preset_id === 'string' ? uiPrefs.last_team_preset_id : '';
  try {
    const key = 'tower-last-team-preset:' + compId;
    if (id) globalThis.localStorage?.setItem(key, id);
    else globalThis.localStorage?.removeItem(key);
  } catch {}
  if (compId !== activeTeamCatalogComputerId() || typeof draft === 'undefined' || !draft
    || draft.host !== 'team' || draft.teamCustomized || draft.sending || draft.creatingItem) return;
  if (typeof $ === 'function' && $('prompt')?.value?.trim()) return;
  const preset = resolveDefaultDraftTeamPreset(teamCatalog.presets, id);
  if (JSON.stringify(draft.team) === JSON.stringify(preset)) return;
  draft.team = cloneTeamData(preset);
  if (typeof renderDraftIntro === 'function') renderDraftIntro();
  if (typeof renderDraftComposer === 'function') renderDraftComposer();
}

const sessionTeamDetailCache = new Map();
const SESSION_TEAM_DETAIL_LIMIT = 32;
const SESSION_TEAM_DETAIL_FIELDS = [
  'acceptance_items', 'goal_ledger', 'final_gate', 'research_route', 'channel_policy',
  'max_hops', 'max_revisions', 'max_role_cycles', 'stage_budget_minutes',
  'stage_budget_uncached_tokens', 'auto_resume_on_restart',
];
const SESSION_TEAM_ROLE_FIELDS = ['id', 'mention', 'name', 'color', 'host', 'model', 'level', 'enabled', 'optional', 'manual_only'];
const SESSION_TEAM_GATE_FIELDS = ['status', 'round', 'max_rejections', 'accepted_at', 'stagnation_stop_loss'];
let sessionTeamDetailRequest = null;
let pendingSessionTeamModal = null;

function sessionTeamDetailKey(sid) {
  return JSON.stringify([activeTeamCatalogComputerId(), sid]);
}

function teamDetailViewIsCurrent(view) {
  return view.computer === activeTeamCatalogComputerId() && view.selected === selected &&
    (typeof selectionGeneration === 'undefined' || selectionGeneration === view.selectionGeneration) &&
    (typeof draft === 'undefined' || !draft) &&
    (typeof isCurrentComputerEpoch !== 'function' || isCurrentComputerEpoch(view.epoch));
}

function sessionTeamDetailView() {
  return {
    computer: activeTeamCatalogComputerId(), selected,
    selectionGeneration: typeof selectionGeneration === 'undefined' ? null : selectionGeneration,
    epoch: typeof currentComputerEpoch === 'function' ? currentComputerEpoch() : '',
  };
}

function abortSessionTeamDetailFetch() {
  const request = sessionTeamDetailRequest;
  sessionTeamDetailRequest = null;
  request?.controller?.abort();
}

function touchSessionTeamDetail(key, detail) {
  sessionTeamDetailCache.delete(key);
  sessionTeamDetailCache.set(key, detail);
  if (sessionTeamDetailCache.size > SESSION_TEAM_DETAIL_LIMIT) {
    sessionTeamDetailCache.delete(sessionTeamDetailCache.keys().next().value);
  }
}

function sessionTeamStateSignature(team) {
  if (!team?.enabled) return '';
  return JSON.stringify([
    team.preset_id, team.name, team.mode, team.coordinator_role, team.entry_role,
    team.sticky_role_id, team.sticky_role_mention, team.default_role,
    team.status, team.phase_label, team.active_role_id, team.active_role_name, team.active_role_host,
    team.active_harness, team.active_task_brief, team.active_worker_sid, team.active_roles || [],
    Boolean(team.active_probe), team.active_probe?.ticks, team.active_probe?.label,
    team.stage_index, team.total_stages, team.checkpoint, team.last_error, team.revision_count,
    team.hop_count, team.budget_hop_count, team.final_gate_state?.status, team.final_gate_state?.round,
    (team.roles || []).map(role => SESSION_TEAM_ROLE_FIELDS.map(field => role[field])),
  ]);
}

function teamDetailListFields(value, fields) {
  return Object.fromEntries(fields.filter(field => Object.hasOwn(value, field)).map(field => [field, value[field]]));
}

function mergeSessionTeamDetail(task, detail) {
  const team = task.team;
  const full = detail.team;
  if (team?.enabled && team.slim !== undefined && full?.enabled && !full.slim) {
    const roles = Array.isArray(team.roles) ? team.roles : [];
    const fullRoles = new Map((full.roles || []).map(role => [role.id, role]));
    const rosterMatches = roles.length === (team.role_count ?? roles.length) &&
      roles.length === fullRoles.size &&
      roles.every(role => typeof fullRoles.get(role.id)?.prompt === 'string');
    const merged = {...team};
    for (const field of SESSION_TEAM_DETAIL_FIELDS) {
      if (Object.hasOwn(full, field)) merged[field] = full[field];
      else if (field === 'channel_policy') delete merged[field];
    }
    merged.roles = roles.map(role => {
      const saved = fullRoles.get(role.id);
      if (!saved) return role;
      const mergedRole = {...saved, ...teamDetailListFields(role, SESSION_TEAM_ROLE_FIELDS)};
      if (!Object.hasOwn(role, 'manual_only') || !role.manual_only) delete mergedRole.manual_only;
      return mergedRole;
    });
    const gate = team.final_gate_state;
    const fullGate = full.final_gate_state;
    if (gate && fullGate && gate.status === fullGate.status && gate.round === fullGate.round) {
      merged.final_gate_state = {...fullGate, ...teamDetailListFields(gate, SESSION_TEAM_GATE_FIELDS)};
    }
    merged.slim = !rosterMatches || detail.stamp.content !== (task.content_stamp ?? null) ||
      sessionTeamStateSignature(team) !== sessionTeamStateSignature(full);
    task.team = merged;
  } else if (!team?.enabled && task.has_team_resume_config && detail.team_resume_config && !task.team_resume_config) {
    task.team_resume_config = detail.team_resume_config;
  }
}

function hydrateTasksWithTeamDetails(taskList) {
  for (const task of taskList) {
    if (!task?.team?.slim && !(task?.has_team_resume_config && !task.team_resume_config)) continue;
    const key = sessionTeamDetailKey(task.session_id);
    const detail = sessionTeamDetailCache.get(key);
    if (!detail) continue;
    touchSessionTeamDetail(key, detail);
    mergeSessionTeamDetail(task, detail);
  }
}

function refreshSessionTeamDetail(sid, {force = false} = {}) {
  const task = tasks.find(item => item.session_id === sid);
  if (!task || (typeof isShareGuest === 'function' && isShareGuest())) return Promise.resolve(null);
  const key = sessionTeamDetailKey(sid);
  const view = sessionTeamDetailView();
  if (!teamDetailViewIsCurrent(view)) return Promise.resolve(null);
  const pending = sessionTeamDetailRequest;
  if (pending?.key === key && teamDetailViewIsCurrent(pending.view)) {
    if (!force || pending.force) return pending.promise;
    // A modal may need a request started after the list read that triggered background hydration.
  }
  abortSessionTeamDetailFetch();
  const controller = typeof AbortController === 'function' ? new AbortController() : null;
  const request = {key, view, force, controller};
  sessionTeamDetailRequest = request;
  const stale = () => sessionTeamDetailRequest !== request || controller?.signal.aborted ||
    !teamDetailViewIsCurrent(view);

  const load = async () => {
    const timer = controller ? setTimeout(() => controller.abort(), 20000) : null;
    try {
      let baseline = task;
      for (let attempt = 0; !stale(); attempt++) {
        const requestedTeam = baseline.team;
        const stamp = {content: baseline.content_stamp ?? null};
        const cached = sessionTeamDetailCache.get(key);
        const etag = cached?.stamp.etag;
        const response = await fetch('/api/sessions/' + encodeURIComponent(sid) + '/team', {
          cache: 'no-store', signal: controller?.signal,
          ...(etag && {headers: {'If-None-Match': etag}}),
        });
        if (stale()) return null;
        let detail;
        if (response.status === 304 && cached && etag) {
          detail = {...cached, stamp: {...stamp, etag}, fetchedAt: Date.now()};
        } else {
          // Older boards and gateways may not expose the endpoint.
          if (!response.ok) return null;
          const data = await readJson(response);
          if (stale() || !data?.ok || data.session_id !== sid) return null;
          detail = {
            team: data.team ?? null,
            team_resume_config: data.team_resume_config ?? null,
            has_team_resume_config: !!data.has_team_resume_config,
            stamp: {...stamp, etag: response.headers?.get('etag') || null},
            fetchedAt: Date.now(),
          };
        }
        const index = tasks.findIndex(item => item.session_id === sid);
        if (index < 0) return null;
        const latest = tasks[index];
        const listChangedInFlight = latest.team !== requestedTeam || (latest.content_stamp ?? null) !== stamp.content;
        touchSessionTeamDetail(key, detail);
        if (listChangedInFlight) {
          mergeSessionTeamDetail(latest, detail);
        } else if (detail.team?.enabled && !detail.team.slim) {
          const team = {...detail.team, slim: false};
          if (pendingTeamGateRulings.has(teamGateRulingKey(sid, view.epoch))) {
            const [confirmed] = teamGateSnapshotTasks([latest]);
            [tasks[index]] = applyPendingTeamGateRulings([{...confirmed, team}], view.epoch);
          } else {
            latest.team = team;
          }
        } else if (!detail.team?.enabled && detail.team_resume_config) {
          latest.team_resume_config = detail.team_resume_config;
          latest.has_team_resume_config = true;
        } else {
          mergeSessionTeamDetail(latest, detail);
        }
        // A forced read for the editor can retry once if a newer list arrived in flight.
        const retry = force && attempt === 0 && listChangedInFlight && needsSessionTeamDetail(latest);
        if (selected === sid && typeof showTask === 'function') showTask();
        if (!retry) return detail;
        baseline = latest;
      }
      return null;
    } catch {
      return null;
    } finally {
      if (timer !== null) clearTimeout(timer);
      if (sessionTeamDetailRequest === request) sessionTeamDetailRequest = null;
    }
  };
  request.promise = load();
  return request.promise;
}

function needsSessionTeamDetail(task) {
  return task?.team?.enabled ? !!task.team.slim : !!(task?.has_team_resume_config && !task.team_resume_config);
}

function ensureSessionTeamDetail(sid, {force = false} = {}) {
  const task = tasks.find(item => item.session_id === sid);
  if (task && !force) {
    hydrateTasksWithTeamDetails([task]);
    if (!needsSessionTeamDetail(task)) return Promise.resolve(sessionTeamDetailCache.get(sessionTeamDetailKey(sid)) || null);
  }
  return refreshSessionTeamDetail(sid, {force});
}

function cacheSessionTeamMutation(sid, data) {
  if (!data || !Object.hasOwn(data, 'team')) return;
  const key = sessionTeamDetailKey(sid);
  if (sessionTeamDetailRequest?.key === key) abortSessionTeamDetailFetch();
  const task = tasks.find(item => item.session_id === sid);
  const detail = {
    team: data.team,
    team_resume_config: data.team_resume_config ?? null,
    has_team_resume_config: data.has_team_resume_config ?? !data.team,
    stamp: {content: task?.content_stamp ?? null, etag: null},
    fetchedAt: Date.now(),
  };
  touchSessionTeamDetail(key, detail);
  return detail;
}

function applySessionTeamConfigMutation(sid, data) {
  const detail = cacheSessionTeamMutation(sid, data);
  const task = tasks.find(item => item.session_id === sid);
  if (!task || !detail) return;
  task.team = detail.team;
  task.has_team_resume_config = detail.has_team_resume_config;
  if (detail.team_resume_config) task.team_resume_config = detail.team_resume_config;
  else delete task.team_resume_config;
  if (selected === sid && typeof showTask === 'function') showTask();
}

function resetTeamCatalogForActiveComputer() {
  const compId = activeTeamCatalogComputerId();
  if (activeTeamModal && typeof isCurrentComputerEpoch === 'function' && !isCurrentComputerEpoch(activeTeamModal.epoch)) {
    closeSessionTeamModal();
  }
  if (typeof closeStaleShareModal === 'function') closeStaleShareModal();
  teamCatalogRequest?.abort?.();
  teamCatalogRequest = null;
  teamCatalogComputerId = compId;
  teamCatalogLoaded = false;
  const cached = teamCatalogByComputer.get(compId);
  teamCatalog = cached ? cloneTeamData(cached) : {presets: [], roles: [], host_hints: {}};
}

async function loadTeamCatalog(force = false) {
  const compId = activeTeamCatalogComputerId();
  if (teamCatalogComputerId !== compId) {
    resetTeamCatalogForActiveComputer();
    force = true;
  }
  if (teamCatalogLoaded && !force && teamCatalog.presets.length) return teamCatalog;
  const myEpoch = typeof currentComputerEpoch === 'function' ? currentComputerEpoch() : '';
  teamCatalogRequest?.abort?.();
  const request = typeof AbortController === 'function' ? new AbortController() : {};
  teamCatalogRequest = request;
  const timer = setTimeout(() => request.abort?.(), 15000);
  const stale = () => teamCatalogRequest !== request || request.signal?.aborted || (typeof isCurrentComputerEpoch === 'function' && !isCurrentComputerEpoch(myEpoch))
    || activeTeamCatalogComputerId() !== compId;
  try {
    const res = await fetch('/api/teams/catalog', {cache: 'no-store', signal: request.signal});
    if (!res.ok || stale()) return teamCatalog;
    const data = await readJson(res);
    if (stale()) return teamCatalog;
    teamCatalog = {
      presets: Array.isArray(data.presets) ? data.presets : [],
      roles: Array.isArray(data.roles) ? data.roles : [],
      host_hints: data.host_hints || {},
    };
    teamCatalogComputerId = compId;
    teamCatalogLoaded = true;
    teamCatalogByComputer.delete(compId);
    teamCatalogByComputer.set(compId, cloneTeamData(teamCatalog));
    while (teamCatalogByComputer.size > 8) {
      teamCatalogByComputer.delete(teamCatalogByComputer.keys().next().value);
    }
    activeTeamModal?.refreshCatalog?.();
    if (typeof draft !== 'undefined' && draft && draft.host === 'team') {
      if (!draft.team || (!draft.teamCustomized && !draft.sending && !draft.creatingItem
        && !(typeof $ === 'function' && $('prompt')?.value?.trim()))) {
        draft.team = cloneTeamData(resolveDefaultDraftTeamPreset(teamCatalog.presets));
      }
      ensureDraftTeamConfig(draft);
      if (typeof renderDraftIntro === 'function') renderDraftIntro();
      if (typeof renderDraftComposer === 'function') renderDraftComposer();
    }
    if (typeof selected !== 'undefined' && selected && typeof showTask === 'function') {
      renderTeamMentionBar(tasks.find((x) => x.session_id === selected));
    }
  } catch {}
  finally {
    clearTimeout(timer);
    if (teamCatalogRequest === request) teamCatalogRequest = null;
  }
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
    max_role_cycles: 3,
    stage_budget_minutes: 90,
    stage_budget_uncached_tokens: 10_000_000,
    auto_resume_on_restart: true,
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
        session_policy: 'auto',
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
        session_policy: 'auto',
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
    const first = resolveDefaultDraftTeamPreset(teamCatalog.presets);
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

const TEAM_EFFORT_LABELS = {minimal: '极简', low: '低', medium: '中', high: '高', xhigh: '超高', max: '极高'};
const TEAM_SESSION_POLICY_OPTIONS = [
  ['auto', '自动分层（推荐）', '自动分层（推荐：只读冷启，执行同轮复用/跨轮高水位重置）'],
  ['reuse', '持续复用原会话', '持续复用原会话'],
  ['fresh', '每次派单新开会话', '每次派单新开会话'],
];

function normalizeTeamSessionPolicy(value) {
  const v = String(value || '').trim().toLowerCase();
  return v === 'reuse' || v === 'fresh' ? v : 'auto';
}

function roleEffortOptionsForHost(host, modelId = '') {
  const labels = TEAM_EFFORT_LABELS;
  if (host === 'antigravity') {
    const split = splitTeamAgyModelEffort(modelId);
    const fam = TEAM_AGY_FAMILIES.find((f) => f.id === split.base);
    const allowed = fam ? fam.efforts : ['medium', 'high', 'xhigh'];
    return split.base
      ? allowed.map((e) => [e, labels[e] || e])
      : [['', '默认思考'], ...allowed.map((e) => [e, labels[e] || e])];
  }
  if (host === 'claude') {
    return [['', '默认思考'], ['low', '低'], ['medium', '中'], ['high', '高'], ['max', TEAM_EFFORT_LABELS.max]];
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

function buildCompactTeamEditor(teamCfg, onUpdate, {showGate = false, collapsible = false, expanded = true, onToggleExpanded = null, onSelectPreset = null} = {}) {
  const wrap = document.createElement('div');
  wrap.className = 'draft-team-box' + (collapsible && !expanded ? ' is-collapsed' : '');

  // Top preset pills + open settings shortcut
  const top = document.createElement('div');
  top.className = 'draft-team-top';
  const pills = document.createElement('div');
  pills.className = 'draft-team-presets';
  function refreshPresets() {
    pills.replaceChildren();
    const presets = teamCatalog.presets.length ? teamCatalog.presets : [defaultFallbackTeamConfig()];
    for (const p of presets) {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'tm-preset-pill' + (teamCfg.id === p.id ? ' is-active' : '');
      btn.textContent = p.name;
      btn.title = p.description || p.name;
      btn.addEventListener('click', () => {
        replaceTeamConfigInPlace(teamCfg, p);
        onSelectPreset?.(p.id, p);
        onUpdate();
      });
      pills.append(btn);
    }
  }
  refreshPresets();
  wrap.refreshPresets = refreshPresets;
  const manageBtn = document.createElement('button');
  manageBtn.type = 'button';
  manageBtn.className = 'subtle-button';
  manageBtn.textContent = '管理全局编队模板…';
  manageBtn.addEventListener('click', () => {
    if (typeof Tatai !== 'undefined' && Tatai.settings?.open) Tatai.settings.open('teams');
  });
  const actions = document.createElement('div');
  actions.className = 'draft-team-top-actions';
  if (collapsible) {
    const toggle = document.createElement('button');
    toggle.type = 'button';
    toggle.className = 'subtle-button draft-team-details-toggle';
    toggle.setAttribute('aria-expanded', String(Boolean(expanded)));
    toggle.textContent = expanded ? '收起详情' : '展开详情';
    toggle.addEventListener('click', () => onToggleExpanded?.(!expanded));
    actions.append(toggle);
  }
  actions.append(manageBtn);
  top.append(pills, actions);
  wrap.append(top);
  if (collapsible && !expanded) return wrap;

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

  // Per-session limits (role cycle circuit-breaker + total hops)
  const limitsRow = document.createElement('div');
  limitsRow.className = 'draft-team-limits-row';
  const cycleWrap = document.createElement('label');
  cycleWrap.className = 'draft-team-limit-item';
  cycleWrap.title = '同一角色或返修闭环连续无实质进展达到上限后自动暂停；产生新改动、审查通过或切入新阶段自动清零；填 0 表示不限';
  const cycleLbl = document.createElement('span');
  cycleLbl.textContent = '连续无进展熔断';
  const cycleIn = document.createElement('input');
  cycleIn.type = 'number';
  cycleIn.className = 'draft-team-limit-input';
  cycleIn.min = '0';
  cycleIn.max = '20';
  cycleIn.value = String(teamCfg.max_role_cycles ?? 3);
  cycleIn.addEventListener('input', () => {
    const v = Number(cycleIn.value.trim() || NaN);
    teamCfg.max_role_cycles = Number.isFinite(v) ? Math.max(0, Math.min(20, Math.round(v))) : 3;
  });
  const cycleHint = document.createElement('span');
  cycleHint.className = 'draft-team-limit-hint';
  cycleHint.textContent = '轮（0=不限）';
  cycleWrap.append(cycleLbl, cycleIn, cycleHint);

  const hopsWrap = document.createElement('label');
  hopsWrap.className = 'draft-team-limit-item';
  hopsWrap.title = '有实际产出的推进波次不扣减该预算；仅失败、空写或返修波次计入（1–40 波），触顶后可一键追加';
  const hopsLbl = document.createElement('span');
  hopsLbl.textContent = '非产出波次预算';
  const hopsIn = document.createElement('input');
  hopsIn.type = 'number';
  hopsIn.className = 'draft-team-limit-input';
  hopsIn.min = '1';
  hopsIn.max = '40';
  hopsIn.value = String(teamCfg.max_hops ?? 20);
  hopsIn.addEventListener('input', () => {
    const v = Number(hopsIn.value.trim() || NaN);
    teamCfg.max_hops = Number.isFinite(v) ? Math.max(1, Math.min(40, Math.round(v))) : 20;
  });
  const hopsHint = document.createElement('span');
  hopsHint.className = 'draft-team-limit-hint';
  hopsHint.textContent = '波';
  hopsWrap.append(hopsLbl, hopsIn, hopsHint);

  const autoResumeWrap = document.createElement('label');
  autoResumeWrap.className = 'draft-team-limit-item tm-check';
  autoResumeWrap.title = 'Tower 服务重启时自动从中断断点续跑，并优先接回在途桌面端子会话结果（防死循环熔断上限 2 次）';
  const autoResumeCb = document.createElement('input');
  autoResumeCb.type = 'checkbox';
  autoResumeCb.checked = teamCfg.auto_resume_on_restart !== false;
  autoResumeCb.addEventListener('change', () => {
    teamCfg.auto_resume_on_restart = autoResumeCb.checked;
  });
  const autoResumeLbl = document.createElement('span');
  autoResumeLbl.textContent = '重启自动恢复';
  autoResumeWrap.append(autoResumeCb, autoResumeLbl);

  const stageLimits = [
    ['stage_budget_minutes', '阶段时长提醒', 1440, 1, 90, 1, '分钟（仅提醒不暂停，0=关闭）'],
    ['stage_budget_uncached_tokens', '阶段非缓存输入硬停上限', 100, 0.5, 10_000_000, 1_000_000, 'M（兜底暂停，0=不限）'],
  ].map(([field, label, max, step, fallback, scale, hint]) => {
    const item = document.createElement('label');
    item.className = 'draft-team-limit-item';
    const lbl = document.createElement('span');
    lbl.textContent = label;
    const input = document.createElement('input');
    input.type = 'number';
    input.className = 'draft-team-limit-input';
    input.dataset.teamField = field;
    input.min = '0';
    input.max = String(max);
    input.step = String(step);
    input.value = String((teamCfg[field] ?? fallback) / scale);
    input.addEventListener('input', () => {
      const v = Number(input.value.trim() || NaN);
      teamCfg[field] = Number.isFinite(v) ? Math.max(0, Math.min(max * scale, Math.round(v * scale))) : fallback;
    });
    const suffix = document.createElement('span');
    suffix.className = 'draft-team-limit-hint';
    suffix.textContent = hint;
    item.append(lbl, input, suffix);
    return item;
  });
  limitsRow.append(cycleWrap, hopsWrap, ...stageLimits, autoResumeWrap);
  wrap.append(limitsRow);
  if (showGate && teamCfg.mode === 'dynamic' && typeof Tatai !== 'undefined' && Tatai.teamGate) {
    wrap.append(Tatai.teamGate.renderEditor(document, teamCfg));
  }
  const editingDraft = typeof draft !== 'undefined' && draft?.team === teamCfg;
  if ((showGate || editingDraft) && teamCfg.mode === 'dynamic' && typeof Tatai !== 'undefined' && Tatai.teamResearchRoute) {
    wrap.append(Tatai.teamResearchRoute.renderEditor(document, teamCfg, () => {
      // Keep in-progress input in place and prevent catalog refresh from replacing the edited draft.
      if (editingDraft && draft?.team === teamCfg) draft.teamCustomized = true;
    }));
  }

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
      appendTeamLevelBadge(lbl, optRole.level);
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
    const mentionLabel = document.createElement('span');
    mentionLabel.className = 'draft-role-mention';
    mentionLabel.textContent = teamCfg.mode === 'pipeline' ? `${idx + 1}. @${role.mention}` : `@${role.mention}`;
    step.append(enableCb, mentionLabel);
    appendTeamLevelBadge(step, role.level);

    const nameIn = document.createElement('input');
    nameIn.type = 'text';
    nameIn.className = 'draft-role-input';
    nameIn.value = role.name || '';
    nameIn.placeholder = '角色名称';
    nameIn.title = role.prompt || '角色名称';
    nameIn.addEventListener('input', () => { role.name = nameIn.value; });

    const hostSel = document.createElement('select');
    hostSel.className = 'draft-role-select draft-role-host';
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
    harSel.className = 'draft-role-select draft-role-channel';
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
    modSel.className = 'draft-role-select draft-role-model';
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
      effSel.className = 'draft-role-select draft-role-effort';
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

    role.session_policy = normalizeTeamSessionPolicy(role.session_policy);
    const policyWrap = document.createElement('label');
    policyWrap.className = 'draft-role-policy';
    policyWrap.title = '会话上下文策略：控制该角色派单时何时复用或重置隔离会话';
    const policyLbl = document.createElement('span');
    policyLbl.className = 'draft-role-policy-label';
    policyLbl.textContent = '上下文策略';
    const policySel = document.createElement('select');
    policySel.className = 'draft-role-select draft-role-policy-select';
    policySel.name = 'session_policy';
    policySel.dataset.roleField = 'session_policy';
    policySel.setAttribute('aria-label', '会话上下文策略');
    for (const [pv, pl, pTitle] of TEAM_SESSION_POLICY_OPTIONS) {
      const o = new Option(pl, pv);
      o.selected = role.session_policy === pv;
      if (pTitle) o.title = pTitle;
      policySel.append(o);
    }
    policySel.addEventListener('change', () => {
      role.session_policy = normalizeTeamSessionPolicy(policySel.value);
    });
    policyWrap.append(policyLbl, policySel);

    if (effSel) row.append(step, nameIn, hostSel, harSel, modSel, effSel, delBtn, policyWrap);
    else row.append(step, nameIn, hostSel, harSel, modSel, delBtn, policyWrap);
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
        session_policy: 'auto',
        can_delegate: false,
        review_gate: false,
        pause_after: false,
        prompt: '',
      });
    } else {
      const picked = cloneTeamData(lib[Number(val)]);
      picked.session_policy = normalizeTeamSessionPolicy(picked.session_policy);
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
  pendingSessionTeamModal = null;
  if (activeTeamModal) {
    activeTeamModal.remove();
    activeTeamModal = null;
  }
}

async function openSessionTeamModal(sessionId) {
  const myEpoch = typeof currentComputerEpoch === 'function' ? currentComputerEpoch() : '';
  if (activeTeamModal?.sessionId === sessionId && activeTeamModal?.epoch === myEpoch) {
    const pending = activeTeamModal.pendingSubmission;
    if (pending) {
      await pending;
      if (typeof isCurrentComputerEpoch === 'function' && !isCurrentComputerEpoch(myEpoch)) return;
      return openSessionTeamModal(sessionId);
    }
    return activeTeamModal.catalogRefresh;
  }
  let task = Array.isArray(tasks) ? tasks.find((x) => x.session_id === sessionId) : null;
  if (!task) return;
  if (pendingSessionTeamModal?.sid === sessionId && teamDetailViewIsCurrent(pendingSessionTeamModal.view)) return;
  closeSessionTeamModal();
  if (teamCatalogComputerId !== activeTeamCatalogComputerId()) resetTeamCatalogForActiveComputer();
  if (needsSessionTeamDetail(task)) {
    const pending = {sid: sessionId, view: sessionTeamDetailView()};
    pendingSessionTeamModal = pending;
    try {
      await ensureSessionTeamDetail(sessionId, {force: true});
      if (pendingSessionTeamModal !== pending || !teamDetailViewIsCurrent(pending.view)) return;
      task = tasks.find(item => item.session_id === sessionId);
      if (!task) return;
      if (needsSessionTeamDetail(task)) {
        const message = task.team?.enabled
          ? '无法加载完整的编队配置，请刷新会话后重试。'
          : '无法加载上次的编队配置，请刷新会话后重试。';
        const toast = globalThis.Tatai?.toast;
        if (toast?.show) toast.show(message, 'error');
        else if (typeof showListNotice === 'function') showListNotice(message);
        return;
      }
    } finally {
      if (pendingSessionTeamModal === pending) pendingSessionTeamModal = null;
    }
  }

  const isAlreadyTeam = !!task.team?.enabled;
  let workingCfg = isAlreadyTeam
    ? cloneTeamData({
      id: task.team.preset_id || 'session-team',
      name: task.team.name || '当前协同编队',
      mode: task.team.mode || 'pipeline',
      coordinator_role: task.team.coordinator_role || '',
      entry_role: task.team.entry_role || '',
      max_hops: task.team.max_hops || 6,
      max_revisions: task.team.max_revisions ?? 2,
      max_role_cycles: task.team.max_role_cycles ?? 3,
      stage_budget_minutes: task.team.stage_budget_minutes ?? 90,
      stage_budget_uncached_tokens: task.team.stage_budget_uncached_tokens ?? 10_000_000,
      auto_resume_on_restart: task.team.auto_resume_on_restart !== false,
      final_gate: task.team.final_gate || (typeof Tatai !== 'undefined' ? Tatai.teamGate?.defaults() : undefined),
      research_route: task.team.research_route || (typeof Tatai !== 'undefined' ? Tatai.teamResearchRoute?.defaults() : undefined),
      ...(task.team.channel_policy ? {channel_policy: task.team.channel_policy} : {}),
      roles: task.team.roles || [],
    })
    : cloneTeamData(task.team_resume_config || teamCatalog.presets[0] || defaultFallbackTeamConfig());

  let bindRoleId = workingCfg.roles.find((r) => r.host === task.provider)?.id || workingCfg.roles[0]?.id || '';
  let immediatePrompt = '';
  let errText = '';
  let submitting = false;
  let edited = false;
  let editor;

  const backdrop = document.createElement('div');
  backdrop.className = 'team-modal-backdrop';
  backdrop.sessionId = sessionId;
  backdrop.epoch = myEpoch;
  const sameComputer = () => typeof isCurrentComputerEpoch !== 'function' || isCurrentComputerEpoch(myEpoch);
  const current = () => activeTeamModal === backdrop && sameComputer();
  backdrop.addEventListener('input', () => { edited = true; });
  backdrop.addEventListener('change', () => { edited = true; });
  function trackSubmission(run) {
    return () => {
      if (!current() || submitting) return;
      const request = run().finally(() => { backdrop.pendingSubmission = null; });
      backdrop.pendingSubmission = request;
      return request;
    };
  }
  backdrop.addEventListener('click', (e) => { if (e.target === backdrop) closeSessionTeamModal(); });
  activeTeamModal = backdrop;

  const renderModal = () => {
    const scrollTop = backdrop.firstElementChild?.scrollTop || 0;
    const dialog = document.createElement('div');
    dialog.className = 'team-modal-dialog';
    dialog.setAttribute('role', 'dialog');
    dialog.setAttribute('aria-modal', 'true');

    const head = document.createElement('div');
    head.className = 'team-modal-head';
    const h3 = document.createElement('h3');
    h3.textContent = isAlreadyTeam ? '调整当前多 Agent 协同编队' : '开启多 Agent 协作';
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
      : task.team_resume_config
        ? '单模型期间的消息将并入协作历史，继续使用上次的编队配置。'
        : '当前会话的历史记录将随新编队继续使用。';
    dialog.append(head, sub);

    editor = buildCompactTeamEditor(workingCfg, () => {
      edited = true;
      if (!workingCfg.roles.some((r) => r.id === bindRoleId)) bindRoleId = workingCfg.roles[0]?.id || '';
      renderModal();
    }, {showGate: true});
    dialog.append(editor);

    if (!isAlreadyTeam && !task.team_resume_config) {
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
    }

    if (!isAlreadyTeam) {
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

    if (errText) {
      const errNode = document.createElement('div');
      errNode.className = 'modal-error';
      errNode.textContent = errText;
      dialog.append(errNode);
    }

    const actions = document.createElement('div');
    actions.className = 'team-modal-actions';
    if (isAlreadyTeam && task.team.status !== 'running') {
      const exitB = document.createElement('button');
      exitB.type = 'button';
      exitB.className = 'subtle-button team-modal-exit' + (submitting ? ' is-action-busy' : '');
      exitB.disabled = submitting;
      exitB.textContent = '退出多 Agent 模式';
      exitB.addEventListener('click', trackSubmission(async () => {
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
          if (!sameComputer()) return;
          applySessionTeamConfigMutation(sessionId, data);
          if (current()) closeSessionTeamModal();
          if (selected === sessionId) fullReload = true;
          if (typeof refresh === 'function') void refresh({silent: true});
          if (typeof showNotice === 'function') showNotice('已退出多 Agent 模式，恢复为单模型会话');
        } catch (err) {
          errText = err?.message || '退出失败';
          submitting = false;
          globalThis.Tatai?.toast?.show?.(errText, 'error');
          if (current()) renderModal();
        }
      }));
      actions.append(exitB);
    }
    const cancelB = document.createElement('button');
    cancelB.type = 'button';
    cancelB.className = 'subtle-button';
    cancelB.textContent = '取消';
    cancelB.addEventListener('click', closeSessionTeamModal);

    const submitB = document.createElement('button');
    submitB.type = 'button';
    submitB.className = 'send' + (submitting ? ' is-action-busy' : '');
    submitB.disabled = submitting;
    submitB.textContent = submitting ? '正在保存…' : (isAlreadyTeam ? '保存编队变更' : '立即开启多 Agent 协作');
    submitB.addEventListener('click', trackSubmission(async () => {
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
            prompt: isAlreadyTeam ? '' : immediatePrompt.trim(),
          }),
        });
        const data = await readJson(res);
        if (!res.ok) throw Error(data.error || '操作失败');
        if (!sameComputer()) return;
        applySessionTeamConfigMutation(sessionId, data);
        if (current()) closeSessionTeamModal();
        if (selected === sessionId) {
          shownRevision = -1;
          fullReload = true;
        }
        if (typeof refresh === 'function') void refresh({silent: true});
      } catch (err) {
        errText = err.message;
        submitting = false;
        globalThis.Tatai?.toast?.show?.(errText, 'error');
        if (current()) renderModal();
      }
    }));
    actions.append(cancelB, submitB);
    dialog.append(actions);

    backdrop.replaceChildren(dialog);
    dialog.scrollTop = scrollTop;
  };

  renderModal();
  document.body.append(backdrop);
  backdrop.refreshCatalog = () => {
    if (!current() || submitting) return;
    const fresh = teamCatalog.presets.find(item => item.id === workingCfg.id) || teamCatalog.presets[0];
    const focused = backdrop.contains?.(document.activeElement);
    if (fresh && !isAlreadyTeam && !task.team_resume_config && !edited && !focused) {
      workingCfg = cloneTeamData(fresh);
      bindRoleId = workingCfg.roles.find(r => r.host === task.provider)?.id || workingCfg.roles[0]?.id || '';
      renderModal();
    } else {
      editor.refreshPresets();
    }
  };
  backdrop.catalogRefresh = loadTeamCatalog(true);
  return backdrop.catalogRefresh;
}

function _showCheckpointFeedback(card, message) {
  if (!card || !message) return;
  let fb = card.querySelector('.team-checkpoint-feedback');
  if (!fb) {
    fb = document.createElement('div');
    fb.className = 'team-checkpoint-feedback';
    card.append(fb);
  }
  fb.textContent = message;
}

const pendingTeamActions = new Map();
const originalTeamActionTasks = new WeakMap();
const TEAM_ACTION_SETTLE_MS = 5000;

function teamActionKey(id, epoch = typeof currentComputerEpoch === 'function' ? currentComputerEpoch() : '') {
  return JSON.stringify([epoch, id]);
}

function matchesTeamAction(task, attempt) {
  return task.team?.status === attempt.previous.team.status
    && task.team?.checkpoint?.checkpoint_id === attempt.previous.team.checkpoint?.checkpoint_id
    && (!attempt.previous.prompt_at || (Number(task.prompt_at) || 0) <= Number(attempt.previous.prompt_at));
}

function overlayTeamAction(task, action = '') {
  if (action === 'dismiss_checkpoint') {
    return {
      ...task,
      status: task.status === 'running' ? 'completed' : task.status,
      last_error: '',
      team: {...task.team, status: 'completed', checkpoint: null, last_error: ''},
    };
  }
  return {
    ...task,
    status: 'running',
    last_error: '',
    team: {...task.team, status: 'running', checkpoint: null, last_error: ''},
  };
}

function applyPendingTeamActions(list, epoch) {
  const now = Date.now();
  for (const [key, attempt] of pendingTeamActions) {
    if (attempt.until && now >= attempt.until) pendingTeamActions.delete(key);
  }
  return list.map(task => {
    const attempt = task && pendingTeamActions.get(teamActionKey(task.session_id, epoch));
    if (!attempt?.previous) return task;
    if (!matchesTeamAction(task, attempt)) return task;
    attempt.previous = task;
    attempt.displayed = overlayTeamAction(task, attempt.action);
    originalTeamActionTasks.set(attempt.displayed, task);
    return attempt.displayed;
  });
}

async function runTeamAction(sessionId, body, {btn = null, card = null, label, fallback} = {}) {
  if (!sessionId) return;
  const epoch = typeof currentComputerEpoch === 'function' ? currentComputerEpoch() : '';
  const key = teamActionKey(sessionId, epoch);
  const sameComputer = () => typeof isCurrentComputerEpoch !== 'function' || isCurrentComputerEpoch(epoch);
  const generation = typeof selectionGeneration === 'number' ? selectionGeneration : null;
  const sameView = () => sameComputer() && (typeof selected === 'undefined' || selected === sessionId)
    && (generation === null || generation === selectionGeneration);
  const findIndex = () => Array.isArray(tasks) ? tasks.findIndex(task => task.session_id === sessionId) : -1;
  const index = findIndex();
  const task = index >= 0 ? tasks[index] : null;
  const locked = pendingTeamActions.get(key);
  if (locked && (!locked.until || (Date.now() < locked.until &&
    (task === locked.displayed || (task && locked.previous && matchesTeamAction(task, locked)))))) return;
  const attempt = {previous: task?.team ? task : null, displayed: null, until: 0, action: body?.action || ''};
  pendingTeamActions.set(key, attempt);

  const actionButtons = Array.from(card?.querySelectorAll?.('.team-checkpoint-actions button') || []);
  if (btn && !actionButtons.includes(btn)) actionButtons.push(btn);
  const previousButtons = actionButtons.map(button => ({button, disabled: button.disabled, text: button.textContent}));
  for (const button of actionButtons) button.disabled = true;
  if (btn) {
    btn.textContent = label;
    btn.classList?.add('is-action-busy');
  }
  function restoreButtons() {
    for (const {button, disabled, text} of previousButtons) {
      button.disabled = disabled;
      button.textContent = text;
    }
    btn?.classList?.remove('is-action-busy');
  }
  card?.querySelector?.('.team-checkpoint-feedback')?.remove();
  if (attempt.previous) {
    attempt.displayed = overlayTeamAction(task, attempt.action);
    originalTeamActionTasks.set(attempt.displayed, task);
    tasks[index] = attempt.displayed;
  }
  card?.classList?.add('is-optimistic-pending');
  const clearedTerminalFollowup = (body?.action === 'retry' || body?.action === 'continue_checkpoint')
    && sameView() && typeof followup !== 'undefined' && followup && ['failed', 'canceled'].includes(followup.status);
  const previousFollowup = clearedTerminalFollowup ? followup : undefined;
  if (clearedTerminalFollowup) followup = null;
  if (sameView()) {
    if (card && typeof showTask === 'function') showTask();
    else if (attempt.displayed && typeof $ === 'function' && $('team-flow-bar')) renderTeamFlowBar(attempt.displayed);
  }
  if (typeof renderList === 'function') renderList();
  const controller = typeof AbortController === 'function' ? new AbortController() : null;
  const timer = controller ? setTimeout(() => controller.abort(), 20000) : null;
  try {
    const response = await fetch('/api/sessions/' + encodeURIComponent(sessionId) + '/team', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(body),
      signal: controller?.signal,
    });
    const data = await readJson(response);
    if (!response.ok) throw new Error(data.error || fallback);
    if (!sameComputer()) {
      pendingTeamActions.delete(key);
      return;
    }
    cacheSessionTeamMutation(sessionId, data);
    attempt.until = Date.now() + TEAM_ACTION_SETTLE_MS;
    const at = findIndex();
    if (at >= 0 && tasks[at] === attempt.displayed && data.team?.status && data.team.status !== 'running') {
      tasks[at] = {...attempt.previous, team: data.team};
      pendingTeamActions.delete(key);
      restoreButtons();
    } else if (body?.action === 'dismiss_checkpoint' && !data.team) {
      restoreButtons();
    }
    if (sameView()) {
      if (typeof showTask === 'function') showTask();
      if (card && typeof renderConversation === 'function') renderConversation();
    }
    if (typeof refresh === 'function') void refresh({silent: true});
  } catch (error) {
    pendingTeamActions.delete(key);
    const at = sameComputer() ? findIndex() : -1;
    if (at >= 0 && tasks[at] === attempt.displayed) tasks[at] = attempt.previous;
    restoreButtons();
    const message = controller?.signal?.aborted ? '请求超时，请刷新会话状态后重试' : error?.message || fallback;
    const toast = globalThis.Tatai?.toast;
    toast?.show?.(message, 'error');
    if (!toast?.show && !sameView() && typeof showListNotice === 'function') showListNotice(message);
    if (sameView()) {
      if (clearedTerminalFollowup && followup === null) followup = previousFollowup;
      _showCheckpointFeedback(card, message);
      if (!toast?.show && !card?.isConnected && typeof followup !== 'undefined') followup = {...(followup || {}), notice: message};
      if (typeof showTask === 'function') showTask();
    }
    if (sameComputer() && typeof renderList === 'function') renderList();
  } finally {
    if (timer !== null) clearTimeout(timer);
    card?.classList?.remove('is-optimistic-pending');
  }
}

async function continueTeamCheckpoint(sessionId, note = '', harnessOverride = '', ui = null) {
  const task = Array.isArray(tasks) ? tasks.find(item => item.session_id === sessionId) : null;
  const checkpoint = task?.team?.checkpoint;
  const body = {action: 'continue_checkpoint', note};
  if (harnessOverride) body.harness_override = harnessOverride;
  if (ui?.bypassStageBudget === true) body.bypass_stage_budget = true;
  if (checkpoint?.checkpoint_id) body.checkpoint_id = checkpoint.checkpoint_id;
  const checkingDesktop = checkpoint?.kind === 'harness_unavailable' && harnessOverride !== 'cli';
  return runTeamAction(sessionId, body, {
    ...ui,
    label: ui?.bypassStageBudget === true ? '本轮免拦继续中…' : checkingDesktop ? '检测桌面端连接中…' : '继续执行中…',
    fallback: '继续执行失败',
  });
}

async function dismissDesignCheckpoint(sessionId, checkpointId = '', opts = null) {
  const task = Array.isArray(tasks) ? tasks.find(item => item.session_id === sessionId) : null;
  const cpId = checkpointId || task?.team?.checkpoint?.checkpoint_id || '';
  const body = {action: 'dismiss_checkpoint'};
  if (cpId) body.checkpoint_id = cpId;
  return runTeamAction(sessionId, body, {
    ...opts,
    label: '正在结束本轮…',
    fallback: '结束本轮失败',
  });
}

async function retryTeamSession(sessionId, triggerBtn) {
  return runTeamAction(sessionId, {action: 'retry'}, {
    btn: triggerBtn,
    label: '重试中…',
    fallback: '重试多模型协同失败',
  });
}

// ----- Timeline Rendering for Team Events & Role Replies ----------------------------------------------------

function decodeGitChangedPath(path) {
  const text = path.startsWith('"') && path.endsWith('"') ? path.slice(1, -1) : path;
  const escapes = {a: '\x07', b: '\b', f: '\f', n: '\n', r: '\r', t: '\t', v: '\v', '\\': '\\', '"': '"'};
  let decodedUtf8 = false;
  try {
    const decoded = text.replace(/(?:\\[0-3][0-7]{2})+|\\[abfnrtv\\"]/g, (escape) => {
      if (escape.length === 2) return escapes[escape[1]];
      const bytes = escape.replace(/\\([0-3][0-7]{2})/g, (_, octal) =>
        '%' + parseInt(octal, 8).toString(16).padStart(2, '0'));
      const run = decodeURIComponent(bytes);
      if (/[^\x00-\x7f]/.test(run)) decodedUtf8 = true;
      return run;
    });
    // New records are literal paths, so only interpret escapes with evidence of Git's UTF-8 quoting.
    return decodedUtf8 && !decoded.includes('\0') ? decoded : path;
  } catch {
    return path;
  }
}

function renderChangedFilesBar(files, sessionId) {
  if (!Array.isArray(files) || !files.length) return null;
  const bar = document.createElement('details');
  bar.className = 'team-files-bar';
  const summary = document.createElement('summary');
  summary.className = 'team-files-summary';
  summary.textContent = '工作区变更 · ' + files.length + ' 个文件';
  const list = document.createElement('div');
  list.className = 'team-files-list';
  const limit = 24;
  for (const rawFile of files.slice(0, limit)) {
    const file = String(rawFile);
    const suffix = ' (已删除/还原)';
    const removed = file.endsWith(suffix);
    const cleanPath = decodeGitChangedPath(removed ? file.slice(0, -suffix.length) : file);
    const chip = document.createElement('button');
    chip.type = 'button';
    chip.className = 'team-file-chip';
    chip.textContent = cleanPath + (removed ? suffix : '');
    chip.disabled = removed;
    chip.addEventListener('click', () => {
      const task = Array.isArray(tasks) ? tasks.find((x) => x.session_id === sessionId) : null;
      if (typeof openFilePreview === 'function' && task?.cwd && !removed) {
        openFilePreview(sessionId, cleanPath, task.cwd);
      }
    });
    list.append(chip);
  }
  if (files.length > limit) {
    const more = document.createElement('span');
    more.textContent = '另有 ' + (files.length - limit) + ' 个文件';
    list.append(more);
  }
  bar.append(summary, list);
  return bar;
}

function appendTeamEffortBadge(head, meta) {
  if (!meta.effort_override) return;
  const requested = TEAM_EFFORT_LABELS[meta.effort_override] || meta.effort_override;
  const effective = TEAM_EFFORT_LABELS[meta.effective_effort] || meta.effective_effort || '默认';
  const badge = document.createElement('span');
  badge.className = 'msg-team-effort-tag';
  badge.textContent = `本单深度：${effective}`;
  if (requested !== effective) badge.title = `请求 ${requested}，实际使用 ${effective}`;
  head.append(badge);
}

function appendTeamAidenFallbackBadge(head, meta) {
  if (!head || !meta) return;
  const reason = typeof meta.aiden_unavailable_reason === 'string' ? meta.aiden_unavailable_reason.trim() : '';
  const fromModel = typeof meta.aiden_fallback_from === 'string' ? meta.aiden_fallback_from.trim() : '';
  if (!reason && !fromModel) return;
  const tag = document.createElement('span');
  tag.className = 'msg-team-model-tag is-aiden-fallback';
  tag.dataset.teamTag = 'aiden-fallback';
  tag.textContent = '退回官方';
  const tipParts = [
    fromModel
      ? `原轻快模型 ${fromModel} 不可用，已自动退回官方模型${meta.model ? `（${meta.model}）` : ''}`
      : 'Aiden 轻快通道不可用，已自动退回官方模型',
    reason ? `原因：${reason}` : '',
  ].filter(Boolean);
  tag.title = tipParts.join(' · ');
  head.append(tag);
}

function appendTeamEffortAdjustBadges(head, meta) {
  if (!head || !meta) return;
  const clampedFrom = typeof meta.effort_clamped_from === 'string' ? meta.effort_clamped_from.trim() : '';
  if (clampedFrom) {
    const currentRaw = String(meta.effective_effort || meta.effort || meta.effort_override || '').trim();
    const fromLabel = TEAM_EFFORT_LABELS[clampedFrom] || clampedFrom;
    const toLabel = TEAM_EFFORT_LABELS[currentRaw] || currentRaw || '当前档';
    const reason = typeof meta.effort_clamp_reason === 'string' ? meta.effort_clamp_reason.trim() : '';
    const tag = document.createElement('span');
    tag.className = 'msg-team-model-tag is-effort-clamped';
    tag.dataset.teamTag = 'effort-clamped';
    tag.textContent = '智能调档';
    tag.title = [
      `已透明将思考深度从「${fromLabel}」调至「${toLabel}」`,
      reason ? `原因：${reason}` : '',
    ].filter(Boolean).join(' · ');
    head.append(tag);
  }
  if (meta.rework_effort_escalated === true) {
    const currentRaw = String(meta.effective_effort || meta.effort || meta.effort_override || '').trim();
    const toLabel = TEAM_EFFORT_LABELS[currentRaw] || currentRaw;
    const tag = document.createElement('span');
    tag.className = 'msg-team-effort-tag is-rework-escalated';
    tag.dataset.teamTag = 'rework-escalated';
    tag.textContent = '返工升档';
    tag.title = toLabel
      ? `返工步骤已自动提升思考深度至「${toLabel}」`
      : '返工步骤已自动提升思考深度';
    head.append(tag);
  }
}

const TEAM_VERIFY_LABELS = {
  none: {
    label: '免测',
    title: '本单验证档位：免测（仅静态核对）',
    cls: 'is-none',
  },
  targeted: {
    label: '局部快测',
    title: '本单验证档位：精准局部快测（仅跑受影响模块单测，避免返修中途跑全量）',
    cls: 'is-targeted',
  },
  full: {
    label: '全量回归',
    title: '本单验证档位：全量回归验证',
    cls: 'is-full',
  },
};

function appendTeamVerifyBadge(head, meta) {
  const tier = String(meta?.verify_mode || meta?.verify_tier || '').trim().toLowerCase();
  const spec = TEAM_VERIFY_LABELS[tier];
  if (!spec) return;
  const badge = document.createElement('span');
  badge.className = `msg-team-verify-tag ${spec.cls}`;
  badge.textContent = spec.label;
  badge.title = spec.title;
  head.append(badge);
}

const TEAM_ROTATION_REASON_TITLES = {
  delegate_fresh: '派单指定新会话：主控通过 fresh="true" 要求在全新上下文会话中执行',
  role_fresh_policy: '只读角色冷启动：按角色上下文策略每次派单使用全新独立会话',
  new_turn_high_context: '跨阶段高水位自动重置：检测到上一会话上下文占比较高，已自动开启全新会话',
  intra_turn_high_context: '同轮超高水位自动重置：检测到当前子会话上下文已达高水位安全线（≥65%），已自动开启全新隔离会话并衔接账本进展',
};

function appendTeamRotatedBadge(head, meta) {
  if (!meta || (!meta.session_rotated && !meta.force_fresh)) return;
  const badge = document.createElement('span');
  badge.className = 'msg-team-rotated-tag';
  badge.textContent = '新会话';
  const reason = String(meta.rotation_reason || (meta.force_fresh ? 'delegate_fresh' : '')).trim();
  badge.title = TEAM_ROTATION_REASON_TITLES[reason] || '本次执行已在全新隔离会话中运行';
  head.append(badge);
}

function appendTeamParallelBadge(head, meta) {
  const size = Number(meta?.parallel_size);
  if (!Number.isFinite(size) || size <= 1) return;
  const count = Math.round(size);
  const badge = document.createElement('span');
  badge.className = 'msg-team-parallel-tag';
  badge.textContent = `并行 ×${count}`;
  badge.title = meta.parallel_batch_id
    ? `同批共 ${count} 个角色并行协同执行（批次 ${meta.parallel_batch_id}）`
    : `同批共 ${count} 个角色并行协同执行`;
  head.append(badge);
}

function normalizeScopePaths(rawPaths) {
  if (!Array.isArray(rawPaths)) return [];
  return rawPaths.map((p) => String(p || '').trim()).filter(Boolean);
}

function formatScopePathsHint(paths) {
  const clean = normalizeScopePaths(paths);
  return clean.length ? `负责范围：${clean.join(', ')}` : '';
}

/** Append optional parallel slice label badge with scope_paths tooltip on handoff / role-reply headers. */
function appendTeamSliceBadge(head, meta) {
  if (!head || !meta) return;
  const sliceLabel = String(meta.slice_label || '').trim();
  if (!sliceLabel) return;
  const sliceTag = document.createElement('span');
  sliceTag.className = 'msg-team-slice-tag';
  sliceTag.textContent = sliceLabel;
  const scopeHint = formatScopePathsHint(meta.scope_paths);
  sliceTag.title = [`并行子需求切片：${sliceLabel}`, scopeHint].filter(Boolean).join(' · ');
  head.append(sliceTag);
}

const GATE_VERDICT_VARIANTS = {
  PASS: ['pass', '终验通过'],
  REJECT: ['reject', '自动复核未通过 · 已退回补充'],
  FUSE_WARNING: ['fuse', '自动复核未通过 · 附提醒'],
  ACCEPTED: ['accepted', '已人工采纳当前结果'],
  ERROR: ['error', '自动复核暂不可用'],
};

const GATE_ISSUE_TAGS = {
  needs_execution: ['缺少实测', 'is-exec'],
  needs_report_fix: ['说明待补充', 'is-report'],
  needs_user_waiver: ['待你确认', 'is-waiver'],
  unmet_criterion: ['缺少实测', 'is-exec'],
  hidden_failure: ['说明待补充', 'is-report'],
  scope_shrinkage: ['缺少实测', 'is-exec'],
};

const GATE_ADVISORY_TAGS = {
  needs_report_fix: ['口径提示', 'is-report'],
  hidden_failure: ['口径提示', 'is-report'],
  needs_user_waiver: ['待你确认', 'is-waiver'],
};

const GATE_NEXT_DEFAULTS = {
  reject: '系统已自动退回主控按上述缺口补充，无需你手动操作。',
  fuse: '已达自动复核打回上限，当前回复已直接展示。如仍有未处理项，可直接追问。',
  advisory: '本次回复已直接放行交付，以上为非阻塞透明提醒，供你参考或按需确认。',
};

/** Strip mechanical internal receipt boilerplate and jargon tokens for display without mutating stored data. */
function formatGateSummaryForUser(text) {
  const raw = String(text ?? '').trim();
  if (!raw) return '';
  const stripped = raw
    .replace(/(?:执行与验证角色的)?原始回执共\s*\d+\s*条[，,]\s*省略\s*\d+\s*条[。.;；]?\s*/g, '')
    .trim();
  const base = stripped || raw;
  return base
    .replace(/仍为\s*failed/gi, '仍未通过')
    .replace(/草稿/g, '本次回复');
}

function renderGateIssueRow(issue, {advisory = false} = {}) {
  const item = issue && typeof issue === 'object' ? issue : {reason: issue};
  const actionKey = String(item.action_required || '').trim();
  const categoryKey = String(item.category || '').trim();
  const tagSpec = advisory
    ? (GATE_ADVISORY_TAGS[actionKey] || GATE_ADVISORY_TAGS[categoryKey] || ['补充提醒', 'is-report'])
    : (GATE_ISSUE_TAGS[actionKey] || GATE_ISSUE_TAGS[categoryKey]);
  const itemText = String(item.item_text || '').trim();
  const reasonText = formatGateSummaryForUser(item.reason);
  if ((!advisory ? !tagSpec : (!actionKey && !categoryKey)) && !itemText && !reasonText) return null;

  const row = document.createElement('li');
  row.className = 'team-gate-issue';
  if (tagSpec) {
    const tag = document.createElement('span');
    tag.className = `team-gate-issue-tag ${tagSpec[1]}`;
    tag.textContent = tagSpec[0];
    row.append(tag);
  }
  const body = document.createElement('div');
  body.className = 'team-gate-issue-body';
  if (itemText) {
    const itemEl = document.createElement('strong');
    itemEl.className = 'team-gate-issue-item';
    itemEl.textContent = `「${itemText}」`;
    body.append(itemEl);
  }
  if (reasonText) {
    const reasonEl = document.createElement('span');
    reasonEl.className = 'team-gate-issue-reason';
    reasonEl.textContent = reasonText;
    body.append(reasonEl);
  }
  row.append(body);
  return row;
}

function stripGateGoalEnvelopes(text) {
  return String(text ?? '')
    .replace(/<tower-async-watch-(status|paused)\b[^>]*>[\s\S]*?<\/tower-async-watch-\1\s*>/gi, ' ')
    .replace(/<tower-async-watch-(?:status|paused)\b[\s\S]*$/gi, ' ')
    .replace(/\s+/g, ' ').trim();
}

function renderGateCard(tm) {
  const [status, label] = GATE_VERDICT_VARIANTS[tm.gate_verdict] || GATE_VERDICT_VARIANTS.ERROR;
  const advisoryNotes = Array.isArray(tm.advisory_notes) ? tm.advisory_notes : [];
  const hasAdvisoryNotes = status === 'pass' && advisoryNotes.length > 0;
  const card = document.createElement('section');
  card.className = 'team-gate-card is-' + status + (hasAdvisoryNotes ? ' has-notes' : '');

  const head = document.createElement('strong');
  head.className = 'team-gate-title';
  head.textContent = hasAdvisoryNotes ? '复核通过 · 附透明提醒' : label;
  card.append(head);

  const round = status === 'reject' ? `第 ${tm.round || 1}/${tm.max_rejections ?? 2} 次`
    : status === 'accepted' && tm.round ? `第 ${tm.round} 轮` : '';
  const info = [
    round,
    tm.model,
    TEAM_EFFORT_LABELS[tm.effort],
    '自动复核',
    tm.same_family_fallback ? '同宿主复核' : '',
  ].filter(Boolean);
  const details = document.createElement('span');
  details.className = 'team-gate-meta';
  details.textContent = info.join(' · ');
  card.append(details);

  const isUnmetGate = status === 'reject' || status === 'fuse';
  const goalText = typeof tm.target_goal_snippet === 'string' ? stripGateGoalEnvelopes(tm.target_goal_snippet) : '';
  if (isUnmetGate && goalText) {
    const goal = document.createElement('div');
    goal.className = 'team-gate-goal';
    goal.textContent = '对照本轮目标：' + goalText;
    card.append(goal);
  }

  const summary = status === 'error'
    ? String(tm.error || '').trim()
    : formatGateSummaryForUser(tm.summary);
  if (summary) {
    const detail = document.createElement('div');
    detail.className = 'team-gate-summary';
    detail.textContent = summary;
    card.append(detail);
  }

  if (isUnmetGate && Array.isArray(tm.hard_issues) && tm.hard_issues.length) {
    const list = document.createElement('ul');
    list.className = 'team-gate-issues';
    for (const issue of tm.hard_issues) {
      const row = renderGateIssueRow(issue);
      if (row) list.append(row);
    }
    if (list.children.length) card.append(list);
  }

  if (isUnmetGate) {
    const nextHint = status === 'fuse' ? GATE_NEXT_DEFAULTS.fuse
      : String(tm.next_step_hint || '').trim() || GATE_NEXT_DEFAULTS.reject;
    const nextEl = document.createElement('div');
    nextEl.className = 'team-gate-next';
    nextEl.textContent = nextHint;
    card.append(nextEl);
  }

  if (hasAdvisoryNotes) {
    const list = document.createElement('ul');
    list.className = 'team-gate-issues is-advisory';
    for (const note of advisoryNotes) {
      const row = renderGateIssueRow(note, {advisory: true});
      if (row) list.append(row);
    }
    if (list.children.length) card.append(list);
    const nextEl = document.createElement('div');
    nextEl.className = 'team-gate-next';
    nextEl.textContent = GATE_NEXT_DEFAULTS.advisory;
    card.append(nextEl);
  }

  return card;
}

function asyncReviewStatusLabel(status) {
  if (status === 'fix_dispatched') return '已派发修复';
  if (status === 'dismissed') return '已忽略';
  return status && status !== 'open' ? '已处理' : '';
}

function renderAsyncReviewAlertCard(item, tm, sessionId) {
  const status = String(tm?.status || 'open').trim() || 'open';
  const isResolved = status !== 'open';
  const alertId = tm?.alert_id ? String(tm.alert_id) : '';
  const card = document.createElement('section');
  card.className = 'team-async-review-card' + (isResolved ? ' is-resolved' : '');
  if (alertId) {
    card.dataset.alertId = alertId;
    card.setAttribute('data-alert-id', alertId);
  }

  const head = document.createElement('div');
  head.className = 'team-async-review-head';
  const title = document.createElement('strong');
  title.className = 'team-async-review-title';
  title.textContent = '后台异构代码审查发现高危问题';
  head.append(title);

  const metaText = [
    tm?.reviewer_model || tm?.reviewer_host || '',
    Array.isArray(tm?.checked_files) && tm.checked_files.length
      ? `${tm.checked_files.length} 个文件`
      : '',
  ].filter(Boolean).join(' · ');
  if (metaText) {
    const meta = document.createElement('span');
    meta.className = 'team-async-review-meta';
    meta.textContent = metaText;
    head.append(meta);
  }

  let statusBadge = null;
  const applyResolvedBadge = (nextStatus) => {
    const label = asyncReviewStatusLabel(nextStatus);
    if (!label) return;
    if (!statusBadge) {
      statusBadge = document.createElement('span');
      head.append(statusBadge);
    }
    statusBadge.className = 'team-async-review-status is-' + nextStatus;
    statusBadge.textContent = label;
  };
  if (isResolved) applyResolvedBadge(status);
  card.append(head);

  const summaryText = String(tm?.summary || item?.text || '').trim();
  if (summaryText) {
    const summaryEl = document.createElement('div');
    summaryEl.className = 'team-async-review-summary';
    summaryEl.textContent = summaryText;
    card.append(summaryEl);
  }

  const findings = Array.isArray(tm?.findings) ? tm.findings : [];
  if (findings.length) {
    const list = document.createElement('ul');
    list.className = 'team-async-review-findings';
    for (const finding of findings) {
      if (!finding || typeof finding !== 'object') continue;
      const li = document.createElement('li');
      li.className = 'team-async-review-finding';
      const rowHead = document.createElement('div');
      rowHead.className = 'team-async-review-finding-head';

      const rawSev = String(finding.severity || 'P1').trim().toUpperCase();
      const sevLabel = rawSev === 'P0' ? 'P0' : rawSev === 'P1' ? 'P1' : rawSev;
      const sev = document.createElement('span');
      sev.className = 'team-async-review-sev ' + (sevLabel === 'P0' ? 'is-p0' : 'is-p1');
      sev.textContent = sevLabel;
      rowHead.append(sev);

      const filePath = String(finding.file || '').trim();
      if (filePath) {
        const fileEl = document.createElement('code');
        fileEl.className = 'team-async-review-file';
        fileEl.textContent = filePath;
        rowHead.append(fileEl);
      }
      li.append(rowHead);

      const fTitle = String(finding.title || '').trim();
      const fReason = String(finding.reason || '').trim();
      const reasonText = fTitle && fReason && fTitle !== fReason
        ? `${fTitle}：${fReason}`
        : (fTitle || fReason);
      if (reasonText) {
        const reasonEl = document.createElement('div');
        reasonEl.className = 'team-async-review-reason';
        reasonEl.textContent = reasonText;
        li.append(reasonEl);
      }

      const impactText = String(finding.impact || '').trim();
      if (impactText) {
        const impactEl = document.createElement('div');
        impactEl.className = 'team-async-review-impact';
        impactEl.textContent = `影响：${impactText}`;
        li.append(impactEl);
      }
      list.append(li);
    }
    if (list.children.length) card.append(list);
  }

  if (!isResolved && alertId) {
    const actions = document.createElement('div');
    actions.className = 'team-async-review-actions';
    const fixBtn = document.createElement('button');
    fixBtn.type = 'button';
    fixBtn.className = 'team-async-review-btn is-primary';
    fixBtn.textContent = '一键让编队修复';
    const dismissBtn = document.createElement('button');
    dismissBtn.type = 'button';
    dismissBtn.className = 'team-async-review-btn is-dismiss';
    dismissBtn.textContent = '忽略';
    actions.append(fixBtn, dismissBtn);

    const errorEl = document.createElement('div');
    errorEl.className = 'team-async-review-error';
    errorEl.setAttribute('role', 'alert');
    errorEl.hidden = true;

    let submitting = false;
    const submitAlertAction = async (actionName, nextStatus, fallbackError) => {
      if (submitting || !sessionId) return;
      submitting = true;
      fixBtn.disabled = true;
      dismissBtn.disabled = true;
      errorEl.textContent = '';
      errorEl.hidden = true;
      try {
        const response = await fetch(`/api/sessions/${encodeURIComponent(sessionId)}/team`, {
          method: 'POST',
          headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({action: actionName, alert_id: alertId}),
        });
        const data = typeof readJson === 'function' ? await readJson(response) : {};
        if (!response.ok || data?.ok === false) {
          throw new Error(data?.error || fallbackError);
        }
        if (typeof cacheSessionTeamMutation === 'function') {
          cacheSessionTeamMutation(sessionId, data);
        }
        if (data?.team && Array.isArray(tasks)) {
          const task = tasks.find((t) => t.session_id === sessionId);
          if (task) {
            task.team = data.team;
            if (data.team.status === 'running') task.status = 'running';
          }
        }
        card.classList.add('is-resolved');
        actions.hidden = true;
        actions.remove();
        applyResolvedBadge(nextStatus);
        if (typeof showTask === 'function') showTask();
        if (typeof refreshMessages === 'function') refreshMessages();
        if (typeof refresh === 'function') void refresh({silent: true});
      } catch (err) {
        submitting = false;
        fixBtn.disabled = false;
        dismissBtn.disabled = false;
        errorEl.textContent = err?.message || fallbackError;
        errorEl.hidden = false;
      }
    };

    fixBtn.addEventListener('click', () => submitAlertAction('async_review_fix', 'fix_dispatched', '派发修复失败，请重试'));
    dismissBtn.addEventListener('click', () => submitAlertAction('async_review_dismiss', 'dismissed', '忽略告警失败，请重试'));
    card.append(actions, errorEl);
  }

  return card;
}

const TEAM_ROLE_LEVELS = new Set(['1-2', '2-1', '2-2', '3-1']);
const TEAM_ESCALATE_LABEL = '升级总控';
const TEAM_ACTION_LABELS = {
  plan: '方案规划',
  review: '代码审查',
  research: '只读调研',
  ops: '部署回测',
  code: '核心实现',
};

function teamRoleLevel(meta) {
  return meta?.effective_level || meta?.role_level || meta?.level || '';
}

function isTeamEscalation(meta) {
  return !!meta?.escalated || meta?.action_mode === 'escalate' || meta?.phase_label === TEAM_ESCALATE_LABEL;
}

function teamActionLabel(meta, level = teamRoleLevel(meta)) {
  if (isTeamEscalation(meta)) return TEAM_ESCALATE_LABEL;
  const phase = String(meta?.phase_label || '').trim();
  if (phase) return phase;
  const action = meta?.action_mode;
  if (action === 'code' && level === '1-2') return '轻量修改';
  return Object.hasOwn(TEAM_ACTION_LABELS, action) ? TEAM_ACTION_LABELS[action] : '';
}

function appendTeamLevelBadge(container, level) {
  if (!TEAM_ROLE_LEVELS.has(level)) return;
  const badge = document.createElement('span');
  badge.className = 'team-level-badge';
  badge.dataset.level = level;
  badge.textContent = level;
  container.append(badge);
}

function appendTeamActionBadge(container, label) {
  if (!label) return;
  const badge = document.createElement('span');
  badge.className = 'team-action-badge' + (label === TEAM_ESCALATE_LABEL ? ' team-escalate-badge' : '');
  badge.textContent = label;
  container.append(badge);
}

function formatTeamHopLimitRatio(cp) {
  const limit = Number(cp?.hop_limit);
  if (!Number.isFinite(limit) || limit <= 0) return '';
  const rawCount = cp?.hop_count;
  const count = rawCount !== null && rawCount !== undefined && rawCount !== '' && Number.isFinite(Number(rawCount))
    ? Number(rawCount)
    : limit;
  return `${count}/${limit} 波`;
}

function teamHopTotalWithExemptProgress(cp) {
  const total = Number(cp.total_hop_count);
  const count = Number(cp.hop_count);
  if (cp.hop_limit_kind === 'safety_cap' || cp.hop_limit_kind === 'stage_budget' || cp.hop_count == null || cp.hop_count === '') return 0;
  return Number.isFinite(total) && Number.isFinite(count) && total > count ? total : 0;
}

function formatTeamStageBudgetSummary(cp) {
  if (!cp) return '';
  const parts = [];
  const secs = Number(cp.stage_exec_secs);
  if (Number.isFinite(secs) && secs > 0) {
    parts.push(secs < 30 ? '已执行 <1 分钟' : `已执行 ${Math.round(secs / 60)} 分钟`);
  }
  const tokens = Number(cp.stage_uncached_tokens);
  if (Number.isFinite(tokens) && tokens > 0) {
    parts.push(tokens < 10_000 ? '非缓存输入 <0.01M' : `非缓存输入 ${(tokens / 1_000_000).toFixed(2)}M`);
  }
  const total = Number(cp.total_hop_count);
  if (Number.isFinite(total) && total > 0) {
    parts.push(`累计 ${total} 波`);
  }
  return parts.join('，');
}

const DESIGN_CONFIRM_REASON_LABELS = {
  premise_flip: '前提变更',
  cross_boundary_contract: '跨端契约变更',
  architecture_choice: '架构选型',
  plan_promised: '先确认方案',
  plan_only: '方案确认',
  uncommitted_escalation: '升级前确认',
  explicit_confirm_design: '方案确认',
};

function designConfirmReasonLabel(reason) {
  return Object.hasOwn(DESIGN_CONFIRM_REASON_LABELS, reason)
    ? DESIGN_CONFIRM_REASON_LABELS[reason]
    : '方案确认';
}

function normalizeTeamMention(raw, fallback = '3-1') {
  const cleaned = String(raw || '').trim().replace(/^@/, '');
  return cleaned || fallback;
}

function isLegacyDesignProposal(text) {
  return /[\r\n]/.test(text)
    || /^(?:#{1,6}(?:[ \t]|$)|([-*_])(?:[ \t]*\1){2,}$|(?:[-+*>]|\d+[.)])[ \t]|`{3,}|~{3,})/.test(text)
    || /`+[^`]+`+|\*\*[^*]+\*\*|__[^_]+__|\|[^|]+\||<br\s*\/?>/i.test(text);
}

function dedupeDesignConfirmProposal(proposalText, precedingReplyText) {
  const normalize = (text) => String(text ?? '').replace(/\r\n?/g, '\n').trim();
  const proposal = normalize(proposalText);
  const reply = normalize(precedingReplyText);
  if (proposal && reply) {
    if (reply.includes(proposal)) return {text: '', hadPrecedingOverlap: true};
    const prefix = proposal.endsWith('…') ? proposal.slice(0, -1).trimEnd() : '';
    if (prefix && reply.length > prefix.length && reply.startsWith(prefix)) {
      // The ledger caps the proposal at 7999 code points before adding the ellipsis.
      const ledgerPrefix = normalize(Array.from(String(precedingReplyText).trim()).slice(0, 7999).join(''));
      const prefixLength = Array.from(prefix).length;
      if (prefix === ledgerPrefix || prefixLength === 7999) {
        return {text: '', hadPrecedingOverlap: true};
      }
    }
    if (proposal.startsWith(reply)) {
      const suffix = proposal.slice(reply.length);
      const tail = suffix.trim();
      if (/^[ \t]*\n/.test(suffix) && /^###[ \t]+方案与施工契约[ \t]*(?:\n|$)/.test(tail)) {
        return {text: tail, hadPrecedingOverlap: true};
      }
    }
  }
  return {text: proposal, hadPrecedingOverlap: false};
}

function isDesignConfirmStatusTemplate(text) {
  return /已完成只读方案规划[，,]?\s*等待(?:你)?确认后派发编码波次/.test(String(text || '').trim());
}

function renderDesignConfirmPlain(item, tm, activeCp, isCurrentPause, sessionId, renderContext) {
  const container = document.createElement('div');
  container.className = 'team-design-plain' + (isCurrentPause ? ' is-active' : '');
  const cpMatched = isCurrentPause && activeCp?.kind === 'design_confirm'
    && (!tm.checkpoint_id || !activeCp.checkpoint_id || tm.checkpoint_id === activeCp.checkpoint_id);
  const designProposal = typeof tm.design_proposal === 'string'
    ? tm.design_proposal
    : (cpMatched && typeof activeCp.design_proposal === 'string' ? activeCp.design_proposal : '');
  const wavePreview = Array.isArray(tm.pending_wave_preview)
    ? tm.pending_wave_preview
    : (cpMatched && Array.isArray(activeCp.pending_wave_preview) ? activeCp.pending_wave_preview : []);
  const summaryText = String(item?.text || tm.reason || '').trim();
  const effectiveProposal = designProposal.trim() || (isLegacyDesignProposal(summaryText) ? summaryText : '');
  const precedingReplyText = renderContext?.precedingReplyText;
  const {text: proposalText, hadPrecedingOverlap} = dedupeDesignConfirmProposal(effectiveProposal, precedingReplyText);
  const {text: summary} = dedupeDesignConfirmProposal(summaryText, precedingReplyText);
  const fallbackSummary = !proposalText && summary && (isCurrentPause || !isDesignConfirmStatusTemplate(summary))
    ? summary
    : '';

  if (!isCurrentPause && (hadPrecedingOverlap || (!proposalText && !fallbackSummary))) {
    container.hidden = true;
    return container;
  }

  if (proposalText) {
    const bodyEl = document.createElement('div');
    bodyEl.className = 'team-design-body markdown';
    if (typeof renderMarkdown === 'function') {
      renderMarkdown(bodyEl, proposalText, item?.inline_images || [], {sessionId});
    } else {
      bodyEl.textContent = proposalText;
    }
    container.append(bodyEl);
  } else if (fallbackSummary) {
    const summaryEl = document.createElement('div');
    summaryEl.className = 'team-design-summary';
    if (typeof renderMarkdown === 'function') {
      summaryEl.classList.add('markdown');
      renderMarkdown(summaryEl, fallbackSummary, item?.inline_images || [], {sessionId});
    } else {
      summaryEl.textContent = fallbackSummary;
    }
    container.append(summaryEl);
  }

  if (!isCurrentPause) {
    return container;
  }

  const cpId = tm.checkpoint_id || activeCp?.checkpoint_id || '';
  const bar = document.createElement('div');
  bar.className = 'team-design-action-bar';

  const row = document.createElement('div');
  row.className = 'team-design-action-row';

  const label = document.createElement('span');
  label.className = 'team-design-action-label';
  label.textContent = wavePreview.length > 0
    ? `待确认后开始执行（${wavePreview.length} 项）`
    : '待你确认后开始执行';

  const act = document.createElement('div');
  act.className = 'team-checkpoint-actions team-design-actions';

  const confirmBtn = document.createElement('button');
  confirmBtn.type = 'button';
  confirmBtn.className = 'send';
  confirmBtn.dataset.action = 'confirm-design';
  confirmBtn.textContent = '确认开始';
  confirmBtn.addEventListener('click', () => continueTeamCheckpoint(sessionId, '', '', {btn: confirmBtn, card: container}));

  const dismissBtn = document.createElement('button');
  dismissBtn.type = 'button';
  dismissBtn.className = 'subtle-button team-design-dismiss-btn';
  dismissBtn.dataset.action = 'dismiss-design';
  dismissBtn.textContent = '暂不执行';
  dismissBtn.addEventListener('click', () => dismissDesignCheckpoint(sessionId, cpId, {btn: dismissBtn, card: container}));

  act.append(confirmBtn, dismissBtn);
  row.append(label, act);
  bar.append(row);

  const hint = document.createElement('div');
  hint.className = 'team-design-hint';
  hint.textContent = '或直接在下方输入修改意见';
  bar.append(hint);

  if (wavePreview.length > 0) {
    const details = document.createElement('details');
    details.className = 'team-design-wave-preview';
    details.open = false;
    const waveSummary = document.createElement('summary');
    waveSummary.className = 'team-design-wave-summary';
    waveSummary.textContent = `查看待执行任务（${wavePreview.length} 项）`;
    const list = document.createElement('ul');
    list.className = 'team-design-wave-list';
    for (const rowItem of wavePreview) {
      if (!rowItem || typeof rowItem !== 'object') continue;
      const li = document.createElement('li');
      li.className = 'team-design-wave-row';
      const rowHead = document.createElement('div');
      rowHead.className = 'team-design-wave-row-head';
      const roleEl = document.createElement('strong');
      roleEl.className = 'team-design-wave-role';
      const rawMention = rowItem.mention || rowItem.role_id || '';
      const mentionText = rawMention ? `@${normalizeTeamMention(rawMention, rawMention)}` : '';
      roleEl.textContent = [mentionText, rowItem.role_name || ''].filter(Boolean).join(' · ') || '编码成员';
      rowHead.append(roleEl);
      const formattedScope = rowItem.scope ? String(rowItem.scope).replace(/,(?=\S)/g, ', ') : '';
      const scopeLabel = [rowItem.slice, formattedScope].filter(Boolean).join(' · ');
      if (scopeLabel) {
        const scopeTag = document.createElement('span');
        scopeTag.className = 'team-design-wave-scope';
        scopeTag.textContent = scopeLabel;
        rowHead.append(scopeTag);
      }
      li.append(rowHead);
      if (rowItem.brief) {
        const briefEl = document.createElement('div');
        briefEl.className = 'team-design-wave-brief';
        briefEl.textContent = String(rowItem.brief);
        li.append(briefEl);
      }
      list.append(li);
    }
    details.append(waveSummary, list);
    bar.append(details);
  }

  container.append(bar);
  return container;
}

function renderTeamEventCard(item, sessionId, renderContext = null) {
  const tm = item.team_meta || {};
  if (tm.kind === 'mode_divider' || tm.kind === 'stage_duration_notice') {
    const divider = document.createElement('div');
    divider.className = tm.kind === 'stage_duration_notice'
      ? 'team-mode-divider team-duration-notice'
      : 'team-mode-divider';
    if (tm.kind === 'stage_duration_notice') divider.dataset.noticeKind = 'stage_duration_notice';
    const label = document.createElement('span');
    label.textContent = item.text;
    divider.append(label);
    return divider;
  }
  if (tm.kind === 'company_channel_fallback' || tm.kind === 'payload_overflow_fresh_retry' || tm.kind === 'compliance_sanitize_retry') {
    const row = document.createElement('div');
    row.className = 'team-mode-divider';
    row.dataset.noticeKind = tm.kind;
    const label = document.createElement('strong');
    label.textContent = tm.kind === 'company_channel_fallback' ? '公司渠道自动降级'
      : tm.kind === 'compliance_sanitize_retry' ? '合规清理 · 换新重试' : '请求超限 · 同渠道换新重试';
    const summary = document.createElement('span');
    const reset = Number(tm.reset_at);
    const resetDate = new Date(reset < 1e12 ? reset * 1000 : reset);
    const recovery = reset > 0 && Number.isFinite(resetDate.getTime()) ? ` · 预计回切 ${resetDate.toLocaleString()}` : '';
    summary.textContent = tm.kind === 'company_channel_fallback'
      ? ` ${tm.from_model || '主通道'} → ${tm.to_model || '备用通道'}${recovery}${item.text ? ` · ${item.text}` : ''}`
      : ` ${item.text || tm.reason || (tm.kind === 'compliance_sanitize_retry'
        ? '已由一方合规模型清理敏感引用并换新线程继续' : '使用干净新线程继续本步')}`;
    row.append(label, summary);
    return row;
  }
  if (tm.kind === 'gate') {
    return renderGateCard(tm);
  }
  if (tm.kind === 'async_review_alert') {
    return renderAsyncReviewAlertCard(item, tm, sessionId);
  }
  const roster = typeof tasks !== 'undefined' && Array.isArray(tasks)
    ? tasks.find((task) => task.session_id === sessionId)?.team?.roles
    : null;
  const findRole = (id, mention) => roster?.find?.((role) => (id && role.id === id) || (mention && role.mention === mention));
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
        const level = teamRoleLevel(st) || findRole(st.role_id, st.mention)?.level;
        appendTeamLevelBadge(row, level);
        appendTeamActionBadge(row, teamActionLabel(st, level));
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

  if (tm.kind === 'checkpoint' || tm.kind === 'design_confirm' || tm.kind === 'recovery_human_verify') {
    const task = Array.isArray(tasks) ? tasks.find((x) => x.session_id === sessionId) : null;
    const activeCp = task?.team?.checkpoint;
    const matchingCpKind = (!tm.checkpoint_id || tm.checkpoint_id === activeCp?.checkpoint_id) ? activeCp?.kind : '';
    const cpKind = tm.kind === 'design_confirm'
      ? 'design_confirm'
      : (tm.checkpoint_kind || matchingCpKind || (tm.blocked_role_mention ? 'harness_unavailable' : 'stage_confirm'));
    const isParseError = cpKind === 'delegation_parse_error';
    const isDesignConfirm = cpKind === 'design_confirm';
    const isGateBlockedPause = cpKind === 'deterministic_gate_pause' || cpKind === 'orchestration_review_required';
    const isHarnessPause = cpKind === 'harness_unavailable';
    const isCompanyPause = cpKind === 'company_channel';
    const isServiceRestart = cpKind === 'service_restart';
    const isRecoveryHumanVerify = tm.kind === 'recovery_human_verify' || cpKind === 'recovery_human_verify';
    const isConvergencePause = cpKind === 'convergence_guard';
    const isHopLimitPause = cpKind === 'hop_limit_guard';
    const isCurrentPause = task?.team?.status === 'paused_checkpoint'
      && (!tm.checkpoint_id || !activeCp?.checkpoint_id || tm.checkpoint_id === activeCp.checkpoint_id);
    if (isDesignConfirm) {
      return renderDesignConfirmPlain(item, tm, activeCp, isCurrentPause, sessionId, renderContext);
    }
    const card = document.createElement('section');
    if (isServiceRestart && (!isCurrentPause || activeCp?.kind !== cpKind)) {
      // Keep a DOM node for the conversation cache without rendering a historical recovery card.
      card.hidden = true;
      return card;
    }
    card.className = 'team-checkpoint-card'
      + ((isGateBlockedPause || isParseError || isHarnessPause || isCompanyPause || isServiceRestart || isRecoveryHumanVerify || isConvergencePause || isHopLimitPause) ? ' is-warning' : '');
    const textWrap = document.createElement('div');
    textWrap.className = 'team-checkpoint-body';
    if (isGateBlockedPause) {
      const mention = normalizeTeamMention(tm.blocked_role_mention || tm.next_role_mention || activeCp?.blocked_role_mention || activeCp?.next_role_mention || '3-1');
      const title = document.createElement('div');
      title.className = 'team-checkpoint-title';
      title.textContent = `交付门禁受阻（@${mention}）`;
      const detail = document.createElement('div');
      detail.textContent = tm.reason || activeCp?.reason || '需补齐审查或修复阻塞项';
      textWrap.append(title, detail);
      const blockers = tm.blocker_items || (isCurrentPause ? activeCp?.blocker_items : null);
      if (Array.isArray(blockers) && blockers.length) {
        const list = document.createElement('ul');
        for (const blocker of blockers) {
          const row = document.createElement('li');
          row.textContent = typeof blocker === 'string' ? blocker : (blocker?.reason || blocker?.message || blocker?.path || JSON.stringify(blocker));
          list.append(row);
        }
        textWrap.append(list);
      }
    } else if (isParseError) {
      const title = document.createElement('div');
      title.className = 'team-checkpoint-title';
      title.textContent = delegationParseUiText('delegationParseError');
      const detail = document.createElement('div');
      detail.textContent = tm.reason || activeCp?.reason || item.text || '';
      textWrap.append(title, detail);
    } else if (isRecoveryHumanVerify) {
      const title = document.createElement('div');
      title.className = 'team-checkpoint-title';
      title.textContent = '外部操作结果待核验';
      const detail = document.createElement('div');
      detail.textContent = item.text || tm.reason || '服务重启时检测到显式外部操作结果不明，请核对当前状态后继续。';
      textWrap.append(title, detail);
    } else if (isServiceRestart) {
      const title = document.createElement('div');
      title.className = 'team-checkpoint-title';
      title.textContent = `服务重启自动恢复中${tm.next_role_mention ? ` · @${tm.next_role_mention}` : ''}`;
      const detail = document.createElement('div');
      detail.textContent = item.text || tm.reason || 'Tower 服务已重启，正在等待宿主通道就绪并自动从断点续跑…';
      textWrap.append(title, detail);
    } else if (isHarnessPause || isCompanyPause) {
      const title = document.createElement('div');
      title.className = 'team-checkpoint-title';
      title.textContent = isCompanyPause ? companyPauseTitle(tm)
        : `桌面原生通道未连接 · @${tm.blocked_role_mention || '成员'}`;
      const detail = document.createElement('div');
      detail.textContent = isCompanyPause ? [tm.reason, companyPauseResumeHint(tm)].filter(Boolean).join(' ')
        : (item.text || tm.reason || '当前角色要求的桌面原生通道暂不可用，请连接桌面端后重试。');
      textWrap.append(title, detail);
    } else if (isConvergencePause) {
      const title = document.createElement('div');
      title.className = 'team-checkpoint-title';
      const stallCount = Number(tm.stall_count);
      const isReworkLoop = tm.stall_kind === 'rework_loop';
      const isExternalWaitStall = tm.stall_kind === 'external_wait_stall';
      let pauseTitle;
      if (isExternalWaitStall) {
        pauseTitle = stallCount > 0
          ? `外部依赖连续 ${stallCount} 轮无变化 · 已暂停`
          : '外部依赖无变化 · 自动止损暂停';
      } else {
        const stallLabel = isReworkLoop ? '返修未收敛' : '无进展';
        const stallFallback = isReworkLoop ? '返修闭环未收敛' : '连续无进展';
        pauseTitle = stallCount > 0
          ? `连续 ${stallCount} 轮${stallLabel} · 已暂停`
          : `${stallFallback} · 自动止损暂停`;
      }
      title.textContent = `${pauseTitle}（@${tm.next_role_mention || '成员'}）`;
      const detail = document.createElement('div');
      detail.textContent = item.text || tm.reason || (isExternalWaitStall
        ? '外部依赖连续多轮无进度变化，已自动暂停。'
        : isReworkLoop
          ? '返修闭环连续多轮未收敛，已自动暂停。'
          : '当前环节连续多轮未产生实质新进展，为避免空转消耗额度已自动暂停。');
      textWrap.append(title, detail);
      const matchingActiveCp = isCurrentPause && activeCp?.kind === cpKind && Boolean(tm.checkpoint_id) && tm.checkpoint_id === activeCp.checkpoint_id
        ? activeCp : null;
      const coordinatorSummary = typeof tm.coordinator_summary === 'string'
        ? tm.coordinator_summary : matchingActiveCp?.coordinator_summary;
      const pendingActionSummary = typeof tm.pending_action_summary === 'string'
        ? tm.pending_action_summary : matchingActiveCp?.pending_action_summary;
      if (typeof coordinatorSummary === 'string' && coordinatorSummary.trim()) {
        const context = document.createElement('div');
        context.className = 'team-checkpoint-context';
        const label = document.createElement('div');
        label.className = 'team-checkpoint-context-title';
        label.textContent = '主控当前说明';
        const body = document.createElement('div');
        body.className = 'team-checkpoint-context-body';
        body.textContent = coordinatorSummary;
        context.append(label, body);
        textWrap.append(context);
      }
      const activeTrace = matchingActiveCp?.stall_trace;
      const trace = Array.isArray(tm.stall_trace) ? tm.stall_trace : activeTrace;
      if (Array.isArray(trace)) {
        const outcomes = new Map([
          ['fail', '失败/阻塞'], ['pass', '已通过'], ['partial', '部分推进'], ['repeat', '重复空转'],
          ['waiting', '等待推进'], ['wait_stall', '外部无变化'],
        ]);
        const list = document.createElement('ul');
        list.className = 'team-checkpoint-trace-list';
        for (const entry of trace.slice(-5)) {
          if (!Number.isInteger(entry?.round) || entry.round < 1 || !outcomes.has(entry.outcome)
            || typeof entry.summary !== 'string' || !entry.summary.trim()) continue;
          const row = document.createElement('li');
          row.className = 'team-checkpoint-trace-row';
          const round = document.createElement('span');
          round.textContent = `第 ${entry.round} 轮`;
          const status = document.createElement('span');
          status.className = `team-checkpoint-trace-status is-${entry.outcome}`;
          status.textContent = outcomes.get(entry.outcome);
          const summary = document.createElement('span');
          summary.className = 'team-checkpoint-trace-summary';
          summary.textContent = entry.summary;
          row.append(round, status, summary);
          list.append(row);
        }
        if (list.children.length) {
          const section = document.createElement('div');
          section.className = 'team-checkpoint-trace';
          const label = document.createElement('div');
          label.className = 'team-checkpoint-trace-title';
          label.textContent = '最近执行轨迹';
          section.append(label, list);
          textWrap.append(section);
        }
      }
      if (typeof pendingActionSummary === 'string' && pendingActionSummary.trim()) {
        const nextAction = document.createElement('div');
        nextAction.className = 'team-checkpoint-next-action';
        nextAction.textContent = `点击下方按钮将继续执行：${pendingActionSummary}`;
        textWrap.append(nextAction);
      }
    } else if (isHopLimitPause) {
      const ratio = formatTeamHopLimitRatio(tm);
      const isSafetyCap = tm.hop_limit_kind === 'safety_cap';
      const isStageBudget = tm.hop_limit_kind === 'stage_budget';
      const stageSummary = isStageBudget ? formatTeamStageBudgetSummary(tm) : '';
      const totalHops = teamHopTotalWithExemptProgress(tm);
      const counts = [ratio, totalHops ? `累计 ${totalHops} 波` : ''].filter(Boolean).join('，');
      const mention = tm.next_role_mention || '成员';
      const title = document.createElement('div');
      title.className = 'team-checkpoint-title';
      title.textContent = isSafetyCap
        ? `累计执行已达安全上限${ratio ? `（${ratio}）· ` : ' · '}确认是否继续（@${mention}）`
        : isStageBudget
          ? `阶段非缓存输入已达兜底上限${stageSummary ? `（${stageSummary}）· ` : ' · '}确认是否继续（@${mention}）`
          : `非产出波次预算已达上限${counts ? `（${counts}）· ` : ' · '}确认是否追加（@${mention}）`;
      const detail = document.createElement('div');
      detail.textContent = item.text || tm.reason || (isSafetyCap
        ? '本轮累计执行已达安全上限，已保留待派发任务等待你确认追加执行窗口。'
        : isStageBudget
          ? '本阶段累计非缓存 Token 已达高额兜底上限，已保留待派发任务等待你确认是否继续。'
          : '本轮非产出波次预算已达上限，已保留待派发任务等待你确认追加。');
      textWrap.append(title, detail);
    } else {
      textWrap.textContent = item.text || `阶段「${tm.completed_role_name || ''}」已完成，等待确认进入下一阶段`;
    }
    const act = document.createElement('div');
    act.className = 'team-checkpoint-actions';
    if (isCurrentPause) {
      if (isGateBlockedPause) {
        const mention = normalizeTeamMention(tm.blocked_role_mention || tm.next_role_mention || activeCp?.blocked_role_mention || activeCp?.next_role_mention || '3-1');
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'send';
        btn.textContent = `让 @${mention} 按卡点修复并重试`;
        btn.addEventListener('click', () => continueTeamCheckpoint(sessionId, '请按交付门禁卡点修复、补齐审查并重试。', '', {btn, card}));
        act.append(btn);
      } else if (isParseError) {
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'send';
        btn.textContent = delegationParseUiText('redelegate');
        btn.addEventListener('click', () => continueTeamCheckpoint(sessionId, '', '', {btn, card}));
        act.append(btn);
      } else if (isRecoveryHumanVerify) {
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'send';
        btn.textContent = tm.next_role_mention
          ? `已核验，交由 @${tm.next_role_mention} 继续`
          : '已核验，继续执行';
        btn.addEventListener('click', () => continueTeamCheckpoint(sessionId, '', '', {btn, card}));
        act.append(btn);
      } else if (isServiceRestart) {
        const remaining = Number(activeCp?.auto_resume_until) * 1000 - Date.now();
        if (remaining > 0) {
          const hint = document.createElement('div');
          hint.className = 'team-checkpoint-auto-resume';
          hint.textContent = '宿主通道就绪后将自动从断点续跑并优先接回在途子会话，也可手动立即恢复。';
          textWrap.append(hint);
          setTimeout(() => { hint.hidden = true; }, remaining);
        }
        const resumeBtn = document.createElement('button');
        resumeBtn.type = 'button';
        resumeBtn.className = 'send';
        resumeBtn.textContent = '立即恢复继续';
        resumeBtn.addEventListener('click', () => continueTeamCheckpoint(sessionId, '', '', {btn: resumeBtn, card}));
        act.append(resumeBtn);
      } else if (isHarnessPause || isCompanyPause) {
        const remaining = Number(activeCp?.auto_resume_until) * 1000 - Date.now();
        if (isHarnessPause && remaining > 0) {
          const hint = document.createElement('div');
          hint.className = 'team-checkpoint-auto-resume';
          hint.textContent = '正在检测桌面端连接。暂停后 30 分钟内恢复连接会自动继续，也可手动重试。';
          textWrap.append(hint);
          setTimeout(() => { hint.hidden = true; }, remaining);
        }
        const retryAppBtn = document.createElement('button');
        retryAppBtn.type = 'button';
        retryAppBtn.className = 'send';
        retryAppBtn.textContent = isCompanyPause ? '重试继续' : '已打开桌面端，重试继续';
        retryAppBtn.addEventListener('click', () => continueTeamCheckpoint(sessionId, '', '', {btn: retryAppBtn, card}));
        act.append(retryAppBtn);
        if (isHarnessPause && tm.can_fallback_cli) {
          const cliBtn = document.createElement('button');
          cliBtn.type = 'button';
          cliBtn.className = 'subtle-button';
          cliBtn.textContent = '本轮改用命令行通道继续';
          cliBtn.addEventListener('click', () => continueTeamCheckpoint(sessionId, '', 'cli', {btn: cliBtn, card}));
          act.append(cliBtn);
        }
      } else if (isConvergencePause) {
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'send';
        btn.textContent = `继续执行下一轮（@${tm.next_role_mention || '成员'}）`;
        btn.addEventListener('click', () => continueTeamCheckpoint(sessionId, '', '', {btn, card}));
        act.append(btn);
      } else if (isHopLimitPause) {
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'send';
        btn.textContent = `放行继续执行（@${tm.next_role_mention || '成员'}）`;
        btn.addEventListener('click', () => continueTeamCheckpoint(sessionId, '', '', {btn, card}));
        act.append(btn);
        if (tm.hop_limit_kind === 'stage_budget') {
          const bypassBtn = document.createElement('button');
          bypassBtn.type = 'button';
          bypassBtn.className = 'subtle-button';
          bypassBtn.dataset.action = 'bypass-stage-budget';
          bypassBtn.textContent = '本轮不再拦截';
          bypassBtn.addEventListener('click', () => continueTeamCheckpoint(sessionId, '', '', {btn: bypassBtn, card, bypassStageBudget: true}));
          act.append(bypassBtn);
        }
      } else {
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'send';
        btn.textContent = `确认并交由 @${tm.next_role_mention || '下一角色'} 继续`;
        btn.addEventListener('click', () => continueTeamCheckpoint(sessionId, '', '', {btn, card}));
        act.append(btn);
      }
    }
    card.append(textWrap, act);
    return card;
  }

  // Handoff card (compact 1-line collapsible bar when it has brief/files)
  const handoffText = String(item.text || '').trim();
  const fbar = renderChangedFilesBar(tm.changed_files, sessionId);
  const expandable = !!(handoffText || fbar);
  const card = document.createElement(expandable ? 'details' : 'section');
  card.className = 'team-handoff-card' + (tm.verdict === 'REVISE' ? ' is-revise' : '') + (expandable ? '' : ' is-compact');
  if (isTeamEscalation(tm)) card.className += ' is-escalate';
  if (expandable) {
    const hKey = sessionId ? `${sessionId}:thandoff:${item.timestamp || ''}:${tm.from_mention || ''}:${tm.to_mention || ''}:${handoffText.slice(0, 24)}` : '';
    if (hKey && typeof readFoldExpanded === 'function') {
      card.open = readFoldExpanded(hKey) === true;
      card.dataset.foldKey = hKey;
      card.addEventListener('toggle', () => {
        if (typeof writeFoldExpanded === 'function') writeFoldExpanded(hKey, card.open);
      });
    } else {
      card.open = false;
    }
  }
  const head = document.createElement(expandable ? 'summary' : 'div');
  head.className = 'team-handoff-head';
  const from = document.createElement('span');
  from.className = 'team-handoff-party';
  if (tm.from_host) from.append(hostIcon(tm.from_host));
  const fromSpan = document.createElement('span');
  fromSpan.textContent = `${tm.from_role || tm.from_mention || '上游'} (@${tm.from_mention || ''})`;
  from.append(fromSpan);
  const fromLevel = tm.from_effective_level || tm.from_role_level || tm.from_level
    || findRole(tm.from_role_id, tm.from_mention)?.level;
  appendTeamLevelBadge(from, fromLevel);
  const arrow = document.createElement('span');
  arrow.className = 'team-handoff-arrow';
  arrow.textContent = tm.verdict === 'REVISE' ? '↺ 打回返修 →' : '──▶ 交接给';
  const to = document.createElement('span');
  to.className = 'team-handoff-party';
  if (tm.to_host) to.append(hostIcon(tm.to_host));
  const toSpan = document.createElement('span');
  toSpan.textContent = `${tm.to_role || tm.to_mention || '下游'} (@${tm.to_mention || ''})`;
  to.append(toSpan);
  const toLevel = tm.to_level || teamRoleLevel(tm) || findRole(tm.to_role_id, tm.to_mention)?.level;
  appendTeamLevelBadge(to, toLevel);
  head.append(from, arrow, to);
  appendTeamActionBadge(head, teamActionLabel(tm, toLevel));
  appendTeamEffortBadge(head, tm);
  appendTeamVerifyBadge(head, tm);
  appendTeamParallelBadge(head, tm);
  appendTeamSliceBadge(head, tm);
  appendTeamRotatedBadge(head, tm);
  if (tm.verdict) {
    const v = document.createElement('span');
    v.className = 'msg-verdict-badge ' + (tm.verdict === 'REVISE' ? 'is-revise' : 'is-pass');
    v.textContent = tm.verdict === 'REVISE' ? '需返修' : '评审通过';
    head.append(v);
  }
  if (expandable) {
    const previewText = summarizeTeamStepSnippet(handoffText, 72);
    if (previewText) {
      const prev = document.createElement('span');
      prev.className = 'team-handoff-preview';
      prev.textContent = previewText;
      head.append(prev);
    }
    const chev = document.createElement('span');
    chev.className = 'team-step-chev';
    chev.setAttribute('aria-hidden', 'true');
    chev.textContent = '▸';
    head.append(chev);
    card.append(head);
    if (handoffText) {
      const desc = document.createElement('div');
      desc.className = 'team-handoff-desc';
      desc.textContent = handoffText;
      card.append(desc);
    }
    if (fbar) card.append(fbar);
  } else {
    card.append(head);
  }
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
  appendTeamLevelBadge(head, teamRoleLevel(tm));
  appendTeamActionBadge(head, teamActionLabel(tm));

  const effHarness = tm.actual_harness || tm.harness;
  const hostModelText = [
    providerName(tm.host || 'codex'),
    effHarness === 'app' ? '桌面原生' : effHarness === 'cli' ? 'CLI' : '',
    tm.harness_notice || '',
    tm.model || '',
  ].filter(Boolean).join(' · ');
  if (hostModelText) {
    const mtag = document.createElement('span');
    mtag.className = 'msg-team-model-tag';
    mtag.textContent = hostModelText;
    head.append(mtag);
  }
  appendTeamAidenFallbackBadge(head, tm);
  appendTeamEffortBadge(head, tm);
  appendTeamEffortAdjustBadges(head, tm);
  appendTeamVerifyBadge(head, tm);
  appendTeamSliceBadge(head, tm);
  appendTeamRotatedBadge(head, tm);
  if (tm.verdict && !process) {
    const v = document.createElement('span');
    v.className = 'msg-verdict-badge ' + (tm.verdict === 'REVISE' ? 'is-revise' : 'is-pass');
    v.textContent = tm.verdict === 'REVISE' ? '打回返修' : '通过';
    head.append(v);
  }
  return true;
}

function summarizeTeamStepSnippet(text, maxLen = 88) {
  if (typeof text !== 'string' || !text.trim()) return '';
  for (const rawLine of text.split(/\r?\n/)) {
    const trimmed = rawLine.trim();
    if (!trimmed || /^```/.test(trimmed) || /^[-*_]{3,}$/.test(trimmed)) continue;
    const clean = trimmed
      .replace(/^#{1,6}\s+/, '')
      .replace(/^>\s*/, '')
      .replace(/^[-*•]\s+/, '')
      .replace(/\*\*([^*]+)\*\*/g, '$1')
      .replace(/`([^`]+)`/g, '$1')
      .replace(/\s+/g, ' ')
      .trim();
    if (clean) {
      return clean.length > maxLen ? `${clean.slice(0, maxLen - 1)}…` : clean;
    }
  }
  return '';
}

function decorateTeamStepSummary(summary, item) {
  const tm = item?.team_meta;
  if (!tm || !summary) return false;
  const chev = document.createElement('span');
  chev.className = 'team-step-chev';
  chev.setAttribute('aria-hidden', 'true');
  chev.textContent = '▸';
  summary.append(chev);

  const pill = document.createElement('span');
  pill.className = 'msg-team-role-pill';
  if (tm.color) pill.dataset.tone = tm.color;
  pill.append(
    hostIcon(tm.host || 'codex'),
    document.createTextNode(`${tm.role_name || tm.mention || '协作者'} @${tm.mention || tm.role_id || ''}`),
  );
  summary.append(pill);
  appendTeamLevelBadge(summary, teamRoleLevel(tm));
  appendTeamActionBadge(summary, teamActionLabel(tm));

  if (Array.isArray(tm.delegated_to) && tm.delegated_to.length) {
    const targets = [...new Set(tm.delegated_to.map((m) => String(m || '').trim().replace(/^@/, '')).filter(Boolean))];
    if (targets.length) {
      const delTag = document.createElement('span');
      delTag.className = 'team-step-delegate-tag';
      delTag.textContent = `派单 → ${targets.map((m) => `@${m}`).join(' · ')}`;
      summary.append(delTag);
    }
  }

  appendTeamEffortBadge(summary, tm);
  appendTeamVerifyBadge(summary, tm);
  appendTeamSliceBadge(summary, tm);
  appendTeamRotatedBadge(summary, tm);
  if (tm.verdict) {
    const v = document.createElement('span');
    v.className = 'msg-verdict-badge ' + (tm.verdict === 'REVISE' ? 'is-revise' : 'is-pass');
    v.textContent = tm.verdict === 'REVISE' ? '打回返修' : '通过';
    summary.append(v);
  }

  const effHarness = tm.actual_harness || tm.harness;
  const hostModelText = [
    providerName(tm.host || 'codex'),
    effHarness === 'app' ? '桌面原生' : effHarness === 'cli' ? 'CLI' : '',
    tm.model || '',
  ].filter(Boolean).join(' · ');
  if (hostModelText) {
    const mtag = document.createElement('span');
    mtag.className = 'msg-team-model-tag';
    mtag.textContent = hostModelText;
    mtag.title = hostModelText;
    summary.append(mtag);
  }

  if (item.turn_metrics && typeof turnMetricsBadgeNode === 'function') {
    const mBadge = turnMetricsBadgeNode(item.turn_metrics);
    if (mBadge) summary.append(mBadge);
  }

  if (Array.isArray(tm.changed_files) && tm.changed_files.length) {
    const ftag = document.createElement('span');
    ftag.className = 'team-step-files-tag';
    ftag.textContent = `${tm.changed_files.length} 个文件`;
    summary.append(ftag);
  }

  const snippet = summarizeTeamStepSnippet(item.text || '');
  if (snippet) {
    const prev = document.createElement('span');
    prev.className = 'team-step-preview';
    prev.textContent = snippet;
    summary.append(prev);
  }

  if (item.timestamp && typeof dateTime !== 'undefined' && typeof dateTime?.format === 'function') {
    const time = formatMessageTime(item.timestamp);
    if (time) {
      const when = document.createElement('span');
      when.className = 'team-step-time';
      when.textContent = time;
      summary.append(when);
    }
  }
  return true;
}

// Handoff card helper inside renderTeamEventCard


let teamMentionPopoverState = null;
let teamMentionPopoverElements = null;

function teamRoleMention(r) {
  return String(r?.mention || r?.id || r?.role_id || '').trim();
}

/** Format a concise, unambiguous label for a parallel slot pill or active flow node. */
function formatParallelSlotLabel(slot) {
  const roleName = String(slot?.role_name || '').trim();
  const mention = String(slot?.mention || '').trim();
  const sliceLabel = String(slot?.slice_label || '').trim();
  const idx = Number(slot?.instance_index);
  const baseName = roleName || (mention ? `@${mention}` : '');
  if (sliceLabel) {
    return baseName ? `${baseName} · ${sliceLabel}` : sliceLabel;
  }
  if (Number.isFinite(idx) && idx > 0) {
    return baseName ? `${baseName} #${Math.round(idx)}` : `#${Math.round(idx)}`;
  }
  return mention && roleName && mention !== roleName
    ? `${roleName} @${mention}`
    : (mention ? `@${mention}` : roleName);
}

/** Return true when two or more active parallel slots share the same role_id. */
function hasDuplicateTeamRoles(slots) {
  const seen = new Set();
  for (const slot of slots || []) {
    const rid = String(slot?.role_id || '').trim();
    if (!rid) continue;
    if (seen.has(rid)) return true;
    seen.add(rid);
  }
  return false;
}

function activeParallelTeamRoles(team) {
  if (!team || !Array.isArray(team.active_roles)) return [];
  const roleById = new Map((Array.isArray(team.roles) ? team.roles : []).map((r) => [r.id, r]));
  const out = [];
  const seen = new Set();
  for (const slot of team.active_roles) {
    if (!slot || typeof slot !== 'object') continue;
    const rid = String(slot.role_id || slot.id || '').trim();
    const rawIdx = Number(slot.instance_index);
    const instanceIndex = Number.isFinite(rawIdx) && rawIdx > 0 ? Math.round(rawIdx) : 0;
    const slotKey = String(slot.slot_id || '').trim() || (instanceIndex ? `${rid}#${instanceIndex}` : rid);
    if (!rid || rid === '__final_gate__' || seen.has(slotKey)) continue;
    seen.add(slotKey);
    const fallback = roleById.get(rid);
    const mention = slot.mention || teamRoleMention(fallback) || rid;
    const level = teamRoleLevel(slot) || fallback?.level || '';
    out.push({
      role_id: rid,
      slot_id: slotKey,
      instance_index: instanceIndex,
      slice_label: String(slot.slice_label || '').trim(),
      scope_paths: normalizeScopePaths(slot.scope_paths),
      role_name: slot.role_name || slot.name || fallback?.name || mention || rid,
      mention,
      color: slot.color || fallback?.color || '',
      level,
      phase_label: teamActionLabel(slot, level),
      host: slot.host || fallback?.host || 'codex',
      model: String(slot.model || fallback?.model || '').trim(),
      harness: slot.harness || fallback?.harness || '',
      worker_sid: slot.worker_sid || '',
      brief: String(slot.brief || '').trim(),
    });
  }
  return out;
}

function activeTeamRolesForComposer() {
  if (typeof draft !== 'undefined' && draft && (!selected || !tasks?.some?.((x) => x.session_id === selected))) {
    if (draft.host === 'team' && Array.isArray(draft.team?.roles) && draft.team.roles.length) {
      return draft.team.roles.filter((r) => teamRoleMention(r) && r.enabled !== false);
    }
    return [];
  }
  const task = typeof selected !== 'undefined' && selected && Array.isArray(tasks)
    ? tasks.find((x) => x.session_id === selected)
    : null;
  if (task?.team?.enabled && Array.isArray(task.team.roles) && task.team.roles.length) {
    return task.team.roles.filter((r) => teamRoleMention(r) && r.enabled !== false);
  }
  return [];
}

function findActiveAtMention(text, cursor) {
  if (typeof text !== 'string') return null;
  const pos = typeof cursor === 'number' && cursor >= 0 ? Math.min(cursor, text.length) : text.length;
  const before = text.slice(0, pos);
  const m = /(?:^|[\s([（【「『,，。；;：:、\u4e00-\u9fff])[@＠]([\p{L}\p{N}_.-]{0,64})$/u.exec(before);
  if (!m) return null;
  const query = m[1] || '';
  return {start: pos - query.length - 1, end: pos, query};
}

function closeTeamMentionPopover() {
  if (!teamMentionPopoverState) return;
  teamMentionPopoverState = null;
  if (typeof cancelSessionRefSearch === 'function') cancelSessionRefSearch();
  if (teamMentionPopoverElements) {
    const {pop, search, list} = teamMentionPopoverElements;
    pop.hidden = true;
    search.value = '';
    list.replaceChildren();
  }
  $('session-ref-picker')?.setAttribute('aria-expanded', 'false');
}

function setComposerMentionText(input, text, cursor) {
  input.value = text;
  if (typeof input.setSelectionRange === 'function') input.setSelectionRange(cursor, cursor);
  if (typeof promptDrafts !== 'undefined' && promptDrafts?.save) {
    if (typeof selected !== 'undefined' && selected) promptDrafts.save(selected, text);
    else if (typeof draft !== 'undefined' && draft) promptDrafts.save('new:' + draft.root, text);
  }
  if (typeof syncActiveDraftState === 'function') syncActiveDraftState();
  if (typeof schedulePromptResize === 'function') schedulePromptResize();
  input.focus?.({preventScroll: true});
}

function insertTeamMentionAtCursor(role, range = null) {
  const input = $('prompt');
  const mention = teamRoleMention(role);
  if (!input || input.disabled || !mention) return;
  const val = String(input.value || '');
  const curStart = typeof input.selectionStart === 'number' ? input.selectionStart : val.length;
  const curEnd = typeof input.selectionEnd === 'number' ? input.selectionEnd : curStart;
  const start = range ? range.start : curStart;
  const end = range ? range.end : curEnd;
  const before = val.slice(0, start);
  const after = val.slice(end);
  const needLeadSpace = !range && before.length > 0 && !/[\s([（【「『,，。；;：:、]$/.test(before);
  const insertText = (needLeadSpace ? ' ' : '') + '@' + mention + ' ';
  closeTeamMentionPopover();
  setComposerMentionText(input, before + insertText + (after.startsWith(' ') ? after.slice(1) : after), before.length + insertText.length);
}

function pickTeamMentionItem(item, state) {
  if (state !== teamMentionPopoverState || !item) return;
  if (item.role) {
    insertTeamMentionAtCursor(item.role, state.range);
    return;
  }
  const input = $('prompt');
  if (!input || input.disabled || !addSessionRef(item.ref)) return;
  closeTeamMentionPopover();
  if (state.range) {
    const {start, end} = state.range;
    setComposerMentionText(input, input.value.slice(0, start) + input.value.slice(end), start);
    const task = sessionRefTaskList().find(row => row.session_id === selected);
    if (task && typeof renderClaudeComposer === 'function') renderClaudeComposer(task, $('send'));
  } else {
    input.focus?.({preventScroll: true});
  }
}

function getTeamMentionPopoverElements() {
  if (teamMentionPopoverElements) return teamMentionPopoverElements;
  const card = $('composer-card');
  if (!card) return null;
  const host = card.parentElement || card;
  const pop = document.createElement('div');
  pop.id = 'team-mention-popover';
  pop.className = 'team-mention-popover';
  pop.hidden = true;
  const search = document.createElement('input');
  search.type = 'search';
  search.className = 'team-mention-search';
  search.placeholder = '搜索角色、会话标题、项目或消息';
  search.setAttribute('aria-label', search.placeholder);
  search.addEventListener('input', () => setTeamMentionQuery(search.value, null));
  search.addEventListener('keydown', event => handleTeamMentionKeydown(event));
  const list = document.createElement('div');
  list.className = 'team-mention-options';
  list.setAttribute('role', 'listbox');
  list.setAttribute('aria-label', '选择角色或引用会话');
  pop.append(search, list);
  if (host !== card && typeof host.insertBefore === 'function') host.insertBefore(pop, card);
  else host.append(pop);
  return teamMentionPopoverElements = {pop, search, list};
}

function renderTeamMentionPopover(scrollToSelection = false) {
  const state = teamMentionPopoverState;
  const elements = state && getTeamMentionPopoverElements();
  if (!elements) return;
  const {pop, search, list} = elements;
  pop.hidden = false;
  search.hidden = !!state.range;
  const groups = [];
  let activeButton;
  const addGroup = (label, entries, offset) => {
    const group = document.createElement('div');
    group.className = 'team-mention-option-group';
    group.setAttribute('role', 'group');
    group.setAttribute('aria-label', label);
    const head = document.createElement('div');
    head.className = 'team-mention-popover-head';
    head.textContent = label;
    group.append(head);
    entries.forEach((entry, index) => {
      const btn = document.createElement('button'), active = offset + index === state.selectedIndex;
      btn.type = 'button';
      btn.tabIndex = -1;
      btn.className = 'team-mention-option' + (active ? ' is-active' : '');
      btn.setAttribute('role', 'option');
      btn.setAttribute('aria-selected', String(active));
      const main = document.createElement('span'), meta = document.createElement('span');
      main.className = 'team-mention-option-main';
      meta.className = 'team-mention-option-meta';
      if (entry.role) {
        const role = entry.role, mention = teamRoleMention(role);
        if (role.host) main.append(hostIcon(role.host));
        main.append(document.createTextNode('@' + mention + ' ' + (role.name || mention)));
        appendTeamLevelBadge(main, role.level);
        meta.textContent = [role.host ? providerName(role.host) : '', role.model].filter(Boolean).join(' · ');
      } else {
        const ref = entry.ref;
        if (ref.provider) main.append(hostIcon(ref.provider));
        const title = document.createElement('span');
        title.className = 'session-ref-title';
        title.textContent = ref.title;
        main.append(title);
        meta.textContent = ref.project_name || ref.snippet;
      }
      btn.append(main, meta);
      btn.addEventListener('mousedown', event => event.preventDefault());
      btn.addEventListener('click', () => pickTeamMentionItem(entry, state));
      group.append(btn);
      if (active) activeButton = btn;
    });
    if (!entries.length) {
      const empty = document.createElement('div');
      empty.className = 'team-mention-popover-empty';
      empty.textContent = state.query ? '当前没有匹配的会话' : '当前没有可引用的其他会话';
      group.append(empty);
    }
    groups.push(group);
  };
  if (state.roleCount) addGroup('协同角色', state.items.slice(0, state.roleCount), 0);
  if (state.canReference) addGroup('引用其他会话', state.items.slice(state.roleCount), state.roleCount);
  list.replaceChildren(...groups);
  if (scrollToSelection) activeButton?.scrollIntoView?.({block: 'nearest'});
}

function setTeamMentionQuery(query, range) {
  const canReference = typeof sessionRefsAvailable === 'function' && sessionRefsAvailable();
  const q = query.toLowerCase();
  const numericMention = /^[0-9][0-9-]*$/.test(q);
  const roles = activeTeamRolesForComposer().filter(role => {
    const mention = teamRoleMention(role);
    if (numericMention) return mention.startsWith(q);
    return [mention, role.name, role.host, role.model].some(field => String(field || '').toLowerCase().includes(q));
  }).map(role => ({role}));
  if (!roles.length && !canReference) {
    closeTeamMentionPopover();
    return;
  }
  const state = {query, range, canReference, roleCount: roles.length, items: roles, selectedIndex: 0};
  teamMentionPopoverState = state;
  if (canReference) {
    searchReferenceableSessions(query, refs => {
      if (teamMentionPopoverState !== state) return;
      const picked = state.items[state.selectedIndex];
      const previouslySelected = picked?.ref?.session_id;
      state.items = [...roles, ...refs.map(ref => ({ref}))];
      const index = previouslySelected && state.items.findIndex(item => item.ref?.session_id === previouslySelected);
      state.selectedIndex = typeof index === 'number' && index >= 0 ? index : Math.max(0, Math.min(state.selectedIndex, state.items.length - 1));
      renderTeamMentionPopover();
    });
  } else {
    renderTeamMentionPopover();
  }
}

function updateTeamMentionPopover() {
  const input = $('prompt');
  if (!input || input.disabled || (typeof isShareGuest === 'function' && isShareGuest())) {
    closeTeamMentionPopover();
    return;
  }
  const range = findActiveAtMention(input.value || '', input.selectionStart);
  if (!range) {
    closeTeamMentionPopover();
    return;
  }
  const old = teamMentionPopoverState?.range;
  if (old?.start === range.start && old?.end === range.end && old.query === range.query) return;
  setTeamMentionQuery(range.query, range);
}

function openSessionRefPicker() {
  if (typeof sessionRefsAvailable !== 'function' || !sessionRefsAvailable()) return;
  if (teamMentionPopoverState && !teamMentionPopoverState.range) {
    closeTeamMentionPopover();
    $('prompt')?.focus();
    return;
  }
  const elements = getTeamMentionPopoverElements();
  if (!elements) return;
  elements.search.value = '';
  setTeamMentionQuery('', null);
  $('session-ref-picker')?.setAttribute('aria-expanded', 'true');
  elements.search.focus();
}

function handleTeamMentionKeydown(event) {
  const state = teamMentionPopoverState;
  if (!state || event.isComposing) return false;
  if (event.key === 'Escape') {
    event.preventDefault();
    closeTeamMentionPopover();
    if (!state.range) $('prompt')?.focus();
    return true;
  }
  const count = state.items.length;
  if (!count) return false;
  if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
    event.preventDefault();
    const direction = event.key === 'ArrowDown' ? 1 : -1;
    state.selectedIndex = (state.selectedIndex + direction + count) % count;
    renderTeamMentionPopover(true);
    return true;
  }
  if ((event.key === 'Enter' || event.key === 'Tab') && !event.shiftKey) {
    event.preventDefault();
    pickTeamMentionItem(state.items[state.selectedIndex], state);
    return true;
  }
  return false;
}

if (typeof document !== 'undefined' && typeof document.addEventListener === 'function') {
  document.addEventListener('pointerdown', event => {
    if (!teamMentionPopoverState) return;
    const target = event.target;
    if (teamMentionPopoverElements?.pop.contains?.(target) || target === $('prompt') || target === $('session-ref-picker')) return;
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
    return;
  }
  bar.hidden = false;
  const dynamic = task.team.mode !== 'pipeline';
  const roles = task.team.roles.filter(r => r.enabled !== false && teamRoleMention(r));
  const matchMention = value => value ? roles.find(r => teamRoleMention(r) === normalizeTeamMention(value)) : null;
  const stickyRole = dynamic && Boolean(task.team.sticky_role_id)
    ? roles.find(r => r.id === task.team.sticky_role_id) || matchMention(task.team.sticky_role_mention)
    : null;
  const defaultRole = dynamic ? stickyRole || matchMention(task.team.default_role) ||
    matchMention(task.team.entry_role) || matchMention(task.team.coordinator_role) : null;
  const hint = document.createElement('span');
  hint.className = 'team-mention-hint';
  hint.textContent = task.team.mode === 'pipeline' ? '流水线成员（输入 @ 或点击插入）：' : '协同成员（输入 @ 或点击插入）：';
  if (stickyRole) hint.textContent = `当前默认 @${teamRoleMention(stickyRole)}（点击 @ 可切换）：`;
  bar.replaceChildren(hint);

  for (const r of task.team.roles) {
    const mention = teamRoleMention(r);
    if (!mention || r.enabled === false) continue;
    const name = r.name || mention;
    const chip = document.createElement('button');
    chip.type = 'button';
    chip.className = 'team-mention-item';
    const model = [r.host ? providerName(r.host) : '', r.model].filter(Boolean).join(' / ');
    chip.title = [name, model].filter(Boolean).join(' · ') + (r.prompt ? '\n' + r.prompt : '');
    if (r.host) chip.append(hostIcon(r.host));
    chip.append(document.createTextNode(`@${mention} ${name}`));
    appendTeamLevelBadge(chip, r.level);
    if (r.manual_only) {
      const badge = document.createElement('span');
      badge.className = 'team-mention-default-badge';
      badge.dataset.manualOnly = 'true';
      badge.textContent = '手动@';
      chip.append(badge);
      chip.title += '\n仅限用户手动 @ 触发，平时不会自动调度';
    }
    if (r === defaultRole) {
      chip.dataset.defaultTarget = 'true';
      if (stickyRole) chip.dataset.stickyTarget = 'true';
      const badge = document.createElement('span');
      badge.className = 'team-mention-default-badge';
      badge.textContent = stickyRole ? '当前默认' : '默认';
      chip.append(badge);
      chip.title += stickyRole ? '\n当前默认处理角色，点击其他 @ 角色可切换' : '\n默认处理角色';
    }
    chip.addEventListener('mousedown', (ev) => { ev.preventDefault(); });
    chip.addEventListener('click', () => {
      const input = $('prompt');
      const range = input?.selectionStart === input?.selectionEnd
        ? findActiveAtMention(input?.value, input?.selectionStart)
        : null;
      insertTeamMentionAtCursor(r, range);
    });
    bar.append(chip);
  }
}

function teamProbeWaitDisplay(probe) {
  const label = String(probe?.label || '').trim() || '等待外部任务状态变化';
  const ticks = Number(probe?.ticks);
  const checks = Number.isFinite(ticks) && ticks > 0 ? `第 ${Math.floor(ticks)} 次检查 · ` : '';
  return {
    label,
    summary: `轻量探针等待中（${checks}不消耗模型额度）：${label}`,
    headline: `轻量探针等待中 · ${label}（${checks}零 Token）`,
    subtext: `${label}（${checks}零 Token）`,
  };
}

function teamStateSummaryText(task) {
  const tm = task?.team;
  if (!tm?.enabled) return '';
  const term = (typeof selected !== 'undefined' && task?.session_id === selected && typeof followup !== 'undefined' && typeof teamFollowupTerminalState === 'function')
    ? teamFollowupTerminalState(task, followup)
    : null;
  const effectiveStatus = (tm.status === 'running' && term) ? term : tm.status;
  if (effectiveStatus === 'paused_checkpoint' && tm.checkpoint) {
    const cp = tm.checkpoint;
    if (cp.kind === 'deterministic_gate_pause' || cp.kind === 'orchestration_review_required') {
      return `交付门禁受阻：${cp.reason || '需补齐审查或修复阻塞项'}。可按卡点修复并重试。`;
    }
    if (cp.kind === 'delegation_parse_error') {
      return [delegationParseUiText('delegationParseError'), cp.reason,
        `点击「${delegationParseUiText('redelegate')}」继续。`].filter(Boolean).join(' · ');
    }
    if (cp.kind === 'design_confirm') {
      const mention = normalizeTeamMention(cp.design_coordinator_mention || cp.next_role_mention || '3-1');
      return cp.has_pending_wave
        ? `方案待确认：点击上方「确认开始」执行，或输入补充意见直达 @${mention}。`
        : `待确认：点击上方「确认开始」继续执行，或输入补充意见直达 @${mention}。`;
    }
    if (cp.kind === 'hop_limit_guard') {
      const ratio = formatTeamHopLimitRatio(cp);
      const nextTarget = cp.next_role_mention
        ? `可继续派发 @${cp.next_role_mention}`
        : (cp.next_role_name ? `可继续派发「${cp.next_role_name}」` : '可继续执行待派发任务');
      const resumeHint = `点击上方「放行继续执行」${nextTarget}，或在下方输入指令收口。`;
      if (cp.hop_limit_kind === 'safety_cap') {
        return `本轮累计已执行${ratio ? ` ${ratio}` : '至安全上限'}并已暂停，${resumeHint}`;
      }
      if (cp.hop_limit_kind === 'stage_budget') {
        const stageSummary = formatTeamStageBudgetSummary(cp);
        return `本阶段非缓存输入已达兜底上限${stageSummary ? `（${stageSummary}）` : ''}并已暂停，${resumeHint}`;
      }
      const totalHops = teamHopTotalWithExemptProgress(cp);
      const progress = totalHops ? `有效产出波次已免扣预算（累计 ${totalHops} 波），` : '';
      return `${progress}本轮非产出波次已消耗${ratio ? ` ${ratio}` : '完当前'}预算并已暂停，${resumeHint}`;
    }
    if (cp.kind === 'convergence_guard') {
      const whoLabel = cp.next_role_mention
        ? `角色 @${cp.next_role_mention} `
        : (cp.next_role_name ? `角色「${cp.next_role_name}」` : '当前角色');
      const stallCount = Number(cp.stall_count);
      const stallRounds = stallCount > 0 ? ` ${stallCount} ` : '多';
      const stallSummary = cp.stall_kind === 'external_wait_stall'
        ? `外部依赖连续${stallRounds}轮无进度变化，`
        : cp.stall_kind === 'rework_loop'
          ? `返修闭环连续${stallRounds}轮未收敛`
          : `${whoLabel}连续${stallRounds}轮未见新进展`;
      return `${stallSummary}已自动暂停，可点击上方「继续执行下一轮」放行，或在下方输入指令收口。`;
    }
    if (cp.kind === 'recovery_human_verify') {
      const action = cp.next_role_mention ? `已核验，交由 @${cp.next_role_mention} 继续` : '已核验，继续执行';
      return `检测到显式外部操作在重启时结果不明；核验后点击上方「${action}」恢复，或在下方补充说明继续。`;
    }
    if (cp.kind === 'service_restart') {
      const who = cp.next_role_name || (cp.next_role_mention ? `@${cp.next_role_mention}` : '断点环节');
      return `Tower 服务已重启，正在等待宿主通道就绪并自动从「${who}」续跑，也可点击上方「立即恢复继续」。`;
    }
    if (cp.kind === 'company_channel') {
      return `${companyPauseTitle(cp)}。${companyPauseResumeHint(cp)}`;
    }
    if (cp.kind === 'harness_unavailable' || cp.blocked_role_mention) {
      const who = cp.blocked_role_name || cp.blocked_role_mention || '当前角色';
      return `协同已暂停：「${who}」所需的桌面原生通道未连接，请在上方选择重试桌面原生或本轮改用命令行通道继续。`;
    }
    return `阶段「${cp.completed_role_name || ''}」已完成，可点击上方「确认并继续」交由 @${cp.next_role_mention || '下一角色'}，或在下方补充说明。`;
  }
  if (effectiveStatus === 'failed') {
    const errText = tm.last_error || (term === 'failed' ? followup?.error : '') || '协同编排发生异常';
    const tail = !term && task.status === 'running' ? '（底层宿主仍在收尾中，稍后可点击重试）' : '（可点击右侧「重试」重新发起本轮协同）';
    return `多模型协同异常：${errText}${tail}`;
  }
  if (effectiveStatus === 'stopped') {
    return '已停止本轮多模型协同，可点击「重试」或直接输入新指令继续。';
  }
  if (effectiveStatus === 'running' && tm.active_probe) {
    return teamProbeWaitDisplay(tm.active_probe).summary;
  }
  if (effectiveStatus === 'running' && tm.final_gate_state?.status === 'reject') {
    const gate = tm.final_gate_state;
    return `终验第 ${gate.round || 1}/${gate.max_rejections ?? 2} 次打回返修中`;
  }
  if (effectiveStatus === 'running') {
    const parallelRoles = activeParallelTeamRoles(tm);
    if (parallelRoles.length > 1) {
      const multiInstance = hasDuplicateTeamRoles(parallelRoles);
      const labels = parallelRoles.map((r) => (
        multiInstance ? formatParallelSlotLabel(r) : (r.mention ? `@${r.mention}` : r.role_name)
      )).filter(Boolean).join(' · ');
      const revPart = tm.revision_count > 0 ? `（第 ${tm.revision_count} 次返修）` : '';
      const unitLabel = multiInstance ? `${parallelRoles.length} 路并发` : `${parallelRoles.length} 个角色`;
      return `并行执行中（${unitLabel}）${revPart}：${labels}`;
    }
  }
  if (tm.phase_label && effectiveStatus === 'running') {
    return [tm.phase_label, tm.active_task_brief].filter(Boolean).join(' · ');
  }
  if (effectiveStatus === 'running') {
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
  if (task.status === 'running' && !term) {
    return '底层会话正在收尾中，完成后可继续发起多模型协同。';
  }
  if (tm.last_error) {
    return `上次协同执行异常：${tm.last_error}`;
  }
  if (tm.final_gate_state?.status === 'pass') return '本轮协同已完成 · 终验已通过';
  if (tm.final_gate_state?.status === 'accepted') return '本轮协同已完成 · 已人工采纳结果';
  if (tm.final_gate_state?.status === 'fuse_warning') return '终验门禁熔断 · 待人工裁决';
  if (tm.final_gate_state?.status === 'error') return '本轮报告已送达 · 终验门禁暂不可用';
  const label = [tm.name || '协同编队', tm.mode === 'pipeline' ? '顺序流水线' : tm.mode === 'dynamic' ? '智能主控' : ''].filter(Boolean).join(' · ');
  return `多 Agent 协同已开启（${label}）：直接发送走编队流程，可在提示词中自由指定分工顺序，或点击角色胶囊单独 @点名。`;
}

// ----- Real-Time Multi-Role Task Flow Diagram Bar -----------------------------------------------------------

let teamFlowCollapsed = true;
let teamFlowCollapsedWithoutSession;
const teamFlowCollapsedBySession = new Map();

function isCompactTeamFlowViewport() {
  if (typeof window === 'undefined') return false;
  if (typeof window.matchMedia === 'function') {
    return window.matchMedia('(max-width: 1024px)').matches
      || window.matchMedia('(max-width: 1366px) and (pointer: coarse)').matches;
  }
  return typeof window.innerWidth === 'number' && window.innerWidth > 0 && window.innerWidth <= 1024;
}

function formatFlowDuration(ms) {
  if (typeof ms !== 'number' || !Number.isFinite(ms) || ms <= 0) return '';
  const sec = Math.round(ms / 1000);
  if (sec < 60) return `${sec}s`;
  const m = Math.floor(sec / 60);
  const s = sec % 60;
  return s ? `${m}m${s}s` : `${m}m`;
}

function formatFlowMinutes(ms) {
  if (typeof ms !== 'number' || !Number.isFinite(ms) || ms <= 0) return '';
  const minutes = ms / 60000;
  return minutes < 0.05 ? '<0.1 分钟' : `${minutes.toFixed(1).replace(/\.0$/, '')} 分钟`;
}

function formatFlowTokens(tok) {
  const n = Number(tok);
  if (!Number.isFinite(n) || n <= 0) return '';
  if (typeof compactTokens === 'function') return compactTokens(n);
  if (n >= 1e6) return (n / 1e6).toFixed(1).replace(/\.0$/, '') + 'M tok';
  if (n >= 1e3) return Math.round(n / 1e3) + 'K tok';
  return `${Math.round(n)} tok`;
}

function formatFlowShare(share) {
  const pct = Math.max(0, Math.min(100, Number(share) || 0));
  if (pct >= 99.95) return '100%';
  if (pct > 0 && pct < 0.1) return '<0.1%';
  return `${pct.toFixed(1).replace(/\.0$/, '')}%`;
}

function scrollToTeamServerMessage(msgIndex, highlight = false) {
  const container = $('messages');
  if (!container || typeof msgIndex !== 'number') return;
  const key = `server-${msgIndex}`;
  const target = container.querySelector?.(`[data-scroll-key="${key}"]`)
    || [...(container.children || [])].find((el) => el?.dataset?.scrollKey === key || el?.dataset?.key === key);
  return scrollToTeamMessageElement(container, target, highlight);
}

function scrollToTeamMessageElement(container, target, highlight) {
  if (typeof target?.scrollIntoView === 'function') {
    const ancestors = [];
    for (let node = target.parentNode; node && node !== container; node = node.parentNode) {
      if (node.tagName === 'DETAILS') ancestors.push(node);
    }
    if (ancestors.some((node) => node.classList.contains('team-orchestration-group') ||
        node.classList.contains('autonomous-cycle-group')) &&
        container.classList?.contains('final-only-mode') && typeof setFinalOnly === 'function') {
      setFinalOnly(false);
    }
    const collapsible = target.tagName === 'DETAILS'
      ? target
      : target.querySelector?.('details.team-step-details, details.process-details');
    if (collapsible) ancestors.unshift(collapsible);
    for (const details of ancestors.reverse()) {
      if (details.open) continue;
      details.open = true;
      const fKey = details.dataset?.foldKey;
      if (fKey && !details.classList.contains('team-orchestration-group') &&
          typeof writeFoldExpanded === 'function') writeFoldExpanded(fKey, true);
    }
    if (highlight && target.classList) {
      container._highlightedTeamGate?.classList.remove('team-gate-highlight');
      clearTimeout(container._teamGateHighlightTimer);
      container._highlightedTeamGate = target;
      target.classList.add('team-gate-highlight');
      container._teamGateHighlightTimer = setTimeout(() => {
        target.classList.remove('team-gate-highlight');
        container._highlightedTeamGate = null;
      }, 1800);
    }
    const reducedMotion = typeof matchMedia === 'function' && matchMedia('(prefers-reduced-motion: reduce)').matches;
    if (typeof conversationScroller !== 'undefined') conversationScroller?.detach?.();
    target.scrollIntoView({behavior: reducedMotion ? 'instant' : 'smooth', block: 'center'});
    return true;
  }
  return false;
}

const pendingTeamGateRulings = new Map();
const TEAM_GATE_RULING_SETTLE_MS = 15000;
const TEAM_GATE_FUSE_ERROR = '终验门禁熔断，待人工裁决。';

function teamGateRulingKey(sid, epoch = typeof currentComputerEpoch === 'function' ? currentComputerEpoch() : '') {
  return JSON.stringify([epoch, sid]);
}

function applyTeamGateRuling(task, ruling) {
  task.team = ruling.team;
  if (String(task.last_error || '').startsWith(TEAM_GATE_FUSE_ERROR)) delete task.last_error;
  if (ruling.team.status === 'running') task.status = 'running';
}

function optimisticTeamGateRuling(team, action) {
  const optimistic = {...team, final_gate_state: action === 'accept'
    ? {...team.final_gate_state, status: 'accepted', gate_verdict: 'ACCEPTED'} : null};
  if (String(optimistic.last_error || '').startsWith(TEAM_GATE_FUSE_ERROR)) delete optimistic.last_error;
  if (action === 'rework') optimistic.status = 'running';
  return optimistic;
}

function applyPendingTeamGateRulings(list, epoch) {
  if (pendingTeamActions.size) list = applyPendingTeamActions(list, epoch);
  if (!pendingTeamGateRulings.size) return list;
  const now = Date.now();
  for (const [key, ruling] of pendingTeamGateRulings) {
    if (ruling.settled && now - ruling.at >= TEAM_GATE_RULING_SETTLE_MS) pendingTeamGateRulings.delete(key);
  }
  return list.map(task => {
    if (!task) return task;
    const key = teamGateRulingKey(task.session_id, epoch);
    const ruling = pendingTeamGateRulings.get(key);
    if (!ruling) return task;
    const gate = task.team?.final_gate_state;
    if (!task.team?.enabled || gate?.status !== 'fuse_warning' || gate.round !== ruling.round ||
        (ruling.promptAt && Number(task.prompt_at) > ruling.promptAt)) {
      pendingTeamGateRulings.delete(key);
      return task;
    }
    // Keep the latest server fields for rollback and cache writes while the POST is pending.
    if (!ruling.settled) ruling.previous = task;
    const effective = {...task};
    applyTeamGateRuling(effective, ruling.settled
      ? ruling : {...ruling, team: optimisticTeamGateRuling(task.team, ruling.action)});
    return effective;
  });
}

function teamGateSnapshotTasks(list) {
  list = list.map(task => originalTeamActionTasks.get(task) || task);
  if (!pendingTeamGateRulings.size) return list;
  return list.map(task => {
    const ruling = task && pendingTeamGateRulings.get(teamGateRulingKey(task.session_id));
    return ruling && !ruling.settled
      ? {...task, team: ruling.previous.team, status: ruling.previous.status, last_error: ruling.previous.last_error}
      : task;
  });
}

function resolvedTeamGateFromMessages(task) {
  const gate = task?.team?.final_gate_state;
  if (!task?.team?.enabled || task.session_id !== selected || gate?.status !== 'fuse_warning' ||
      typeof serverMessages === 'undefined') return null;
  let resolved = null;
  for (let i = serverMessages.length - 1; i >= 0; i--) {
    const message = serverMessages[i];
    const meta = message.team_meta;
    const kind = meta?.kind || message.kind;
    if (kind === 'mode_divider' || message.kind === 'system_trigger' ||
        (message.role === 'user' && kind !== 'user_confirmation')) break;
    if (kind !== 'gate') continue;
    const verdict = meta?.gate_verdict ?? message.gate_verdict;
    const round = meta?.round ?? message.round;
    if (!resolved) {
      if (verdict !== 'ACCEPTED' && verdict !== 'PASS') return null;
      const at = typeof parseMessageTimeMs === 'function'
        ? parseMessageTimeMs(message.timestamp || meta?.accepted_at) : 0;
      // Round numbers can repeat after a new user turn.
      if (at && task.prompt_at && at < Number(task.prompt_at) * 1000) return null;
      resolved = {verdict, round, acceptedAt: meta?.accepted_at};
      if (round != null && gate.round != null) return round >= gate.round ? resolved : null;
    } else if (verdict === 'FUSE_WARNING' &&
        (gate.round == null || round === gate.round) &&
        (resolved.round == null || round == null || resolved.round >= round)) {
      return resolved;
    } else {
      // A round-less resolution needs a preceding warning from this turn.
      return null;
    }
  }
  return null;
}

function reconcileTeamGateFromMessages(task) {
  if (typeof isShareGuest === 'function' && isShareGuest()) return false;
  const resolved = resolvedTeamGateFromMessages(task);
  if (!resolved) return false;
  const gate = task.team.final_gate_state;
  const team = {...task.team, final_gate_state: {...gate,
    round: resolved.round ?? gate.round, status: resolved.verdict.toLowerCase(), gate_verdict: resolved.verdict,
    ...(resolved.acceptedAt != null && {accepted_at: resolved.acceptedAt}),
  }};
  const ruling = {round: gate.round, promptAt: Number(task.prompt_at), action: 'accept', team, at: Date.now(), settled: true};
  pendingTeamGateRulings.set(teamGateRulingKey(task.session_id), ruling);
  applyTeamGateRuling(task, ruling);
  return true;
}

function keepBottomAfterTeamBarChange(bar, previousHidden, previousHeight) {
  if (bar && (bar.hidden !== previousHidden || (bar.offsetHeight ?? 0) !== previousHeight)
      && typeof conversationScroller !== 'undefined') conversationScroller?.keepBottomIfNear?.();
}

function renderTeamGateRulingState(sid) {
  if (typeof renderList === 'function') renderList(false, true);
  if (selected !== sid) return;
  const bar = $('team-gate-ruling-bar');
  const previousHidden = bar?.hidden ?? true;
  const previousHeight = bar?.offsetHeight ?? 0;
  showTask();
  keepBottomAfterTeamBarChange(bar || $('team-gate-ruling-bar'), previousHidden, previousHeight);
}

function renderTeamGateRulingBar(task) {
  let bar = $('team-gate-ruling-bar');
  const gate = task?.team?.final_gate_state;
  if ((typeof isShareGuest === 'function' && isShareGuest()) || !task?.team?.enabled ||
      task.team.status === 'running' || gate?.status !== 'fuse_warning' || resolvedTeamGateFromMessages(task)) {
    if (bar) bar.hidden = true;
    return;
  }
  if (!bar) {
    const card = $('composer-card');
    if (!card) return;
    const inner = card.closest?.('.composer-inner') || document.querySelector?.('.composer-inner');
    bar = document.createElement('section');
    bar.id = 'team-gate-ruling-bar';
    bar.className = 'team-gate-ruling-bar';
    bar.setAttribute('role', 'region');
    bar.setAttribute('aria-label', '终验门禁人工裁决');
    bar.hidden = true;
    if (inner?.insertBefore) inner.insertBefore(bar, card);
    else if (card.insertBefore) card.insertBefore(bar, $('form') || null);
    else card.prepend(bar);
  }

  const sid = task.session_id;
  const epoch = typeof currentComputerEpoch === 'function' ? currentComputerEpoch() : '';
  const requestKey = teamGateRulingKey(sid, epoch);
  const issues = Array.isArray(gate.hard_issues) ? gate.hard_issues : [];
  const issueCount = Math.max(issues.length, Number(gate.hard_issue_count) || 0);
  const signature = JSON.stringify([requestKey, gate.round, task.prompt_at, gate.summary, issues.slice(0, 3), issueCount, gate.stagnation_stop_loss]);
  if (!bar.hidden && bar._rulingSignature === signature) return;
  bar._rulingSignature = signature;
  bar.hidden = false;

  const element = (tag, part, text = '') => {
    const el = document.createElement(tag);
    el.className = 'team-gate-ruling-' + part;
    el.textContent = text;
    return el;
  };
  const head = element('div', 'head');
  const title = element('div', 'title');
  const badge = gate.stagnation_stop_loss ? '止损熔断' : gate.round ? `第 ${gate.round} 轮` : '';
  title.append(element('strong', 'label', '终验门禁熔断 · 待人工裁决'));
  if (badge) title.append(element('span', 'badge', badge));
  const locate = element('button', 'locate', '定位完整熔断卡 ↑');
  locate.type = 'button';
  head.append(title, locate);

  const details = element('div', 'details');
  const summary = formatGateSummaryForUser(gate.summary);
  if (summary) details.append(element('p', 'summary', summary));
  const list = element('ul', 'issues');
  for (const issue of issues.slice(0, 3)) {
    const item = formatGateSummaryForUser(issue?.item_text);
    const reason = formatGateSummaryForUser(typeof issue === 'string' ? issue : issue?.reason);
    const line = [...new Set([item, reason].filter(Boolean))].join('：');
    if (line) list.append(element('li', 'issue', line));
  }
  if (list.children.length) details.append(list);
  if (issueCount > 3) details.append(element('p', 'count', `等共 ${issueCount} 项`));

  const actions = element('div', 'actions');
  const accept = element('button', 'button is-primary', '采纳当前结果');
  const rework = element('button', 'button', '按缺口继续返修');
  accept.type = rework.type = 'button';
  accept.dataset.gateAction = 'accept';
  rework.dataset.gateAction = 'rework';
  actions.append(accept, rework);
  const error = element('div', 'error');
  error.setAttribute('role', 'alert');
  const setError = (message = '') => { error.textContent = message; error.hidden = !message; };
  setError();
  bar._setRulingError = setError;
  bar.replaceChildren(head, details, actions, error);

  locate.addEventListener('click', () => {
    const messages = $('messages');
    const cards = messages?.querySelectorAll?.('.team-gate-card.is-fuse');
    if (cards?.length && scrollToTeamMessageElement(messages, cards[cards.length - 1], true)) {
      setError();
      return;
    }
    let index = serverMessages.length - 1;
    for (; index >= 0; index--) {
      const meta = serverMessages[index]?.team_meta;
      if (meta?.gate_verdict === 'FUSE_WARNING' && (!gate.round || meta.round === gate.round)) break;
    }
    setError(index >= 0 && scrollToTeamServerMessage(index, true) ? '' : '熔断记录尚未显示，可在消息加载后重试。');
  });

  const submit = async (action) => {
    const sameComputer = () => typeof isCurrentComputerEpoch !== 'function' || isCurrentComputerEpoch(epoch);
    const findTask = () => tasks.find(item => item.session_id === sid);
    const current = findTask();
    if (!sameComputer() || selected !== sid || bar.hidden || bar._rulingSignature !== signature ||
        pendingTeamGateRulings.has(requestKey) || !current) return;
    const optimisticTeam = optimisticTeamGateRuling(current.team, action);
    const ruling = {round: gate.round, promptAt: Number(current.prompt_at), action, team: optimisticTeam,
      at: Date.now(), settled: false, previous: {...current}};
    pendingTeamGateRulings.set(requestKey, ruling);
    applyTeamGateRuling(current, ruling);
    accept.disabled = rework.disabled = true;
    renderTeamGateRulingState(sid);

    let data;
    try {
      const response = await fetch(`/api/sessions/${encodeURIComponent(sid)}/team`, {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({action: `gate_${action}`, gate_round: gate.round}),
      });
      data = await readJson(response);
      if (!response.ok || !data?.team) throw Error(data?.error || '提交裁决失败，请重试');
    } catch (err) {
      if (pendingTeamGateRulings.get(requestKey) !== ruling) return;
      pendingTeamGateRulings.delete(requestKey);
      if (!sameComputer()) return;
      const latest = findTask();
      if (latest) {
        const previous = ruling.previous;
        latest.team = previous.team;
        latest.status = previous.status;
        if (Object.hasOwn(previous, 'last_error')) latest.last_error = previous.last_error;
        else delete latest.last_error;
        // A different tab may have resolved the gate while our request was in flight.
        if (reconcileTeamGateFromMessages(latest) && typeof saveSessionListSnapshot === 'function') saveSessionListSnapshot();
        renderTeamGateRulingState(sid);
        if (selected === sid && !bar.hidden) bar._setRulingError(err.message || '提交裁决失败，请重试');
      }
      return;
    }
    if (!sameComputer()) {
      if (pendingTeamGateRulings.get(requestKey) === ruling) pendingTeamGateRulings.delete(requestKey);
      return;
    }
    cacheSessionTeamMutation(sid, data);
    if (pendingTeamGateRulings.get(requestKey) === ruling) {
      Object.assign(ruling, {settled: true, at: Date.now(), team: data.team});
      delete ruling.previous;
      const latest = findTask();
      if (latest) {
        applyTeamGateRuling(latest, ruling);
        latest.content_stamp = null;
      }
      if (typeof saveSessionListSnapshot === 'function') saveSessionListSnapshot();
      renderTeamGateRulingState(sid);
    }
    if (selected === sid && typeof refreshMessages === 'function') refreshMessages();
    if (action === 'rework') refresh();
  };
  accept.addEventListener('click', () => submit('accept'));
  rework.addEventListener('click', () => submit('rework'));
}

function teamGateFlowStatus(team, latestGate) {
  const live = team.final_gate_state;
  const recorded = latestGate?.meta;
  const recordedStatus = String(recorded?.gate_verdict || '').toLowerCase();
  const status = live?.status || (team.status === 'running' && team.active_role_id === '__final_gate__'
    ? 'running' : team.status === 'running' ? '' : recordedStatus);
  const matchesEvent = status === recordedStatus && (!live?.round || live.round === recorded?.round);
  const gate = {...(matchesEvent ? recorded : {}), ...live};
  const round = `${gate.round || 1}/${gate.max_rejections ?? 2}`;
  const labels = {
    running: '终验核对中',
    pass: Array.isArray(gate.advisory_notes) && gate.advisory_notes.length > 0 ? '终验已通过（附提醒）' : '终验已通过',
    reject: `终验打回 ${round}${team.status === 'running' ? ' 返修中' : ''}`,
    fuse_warning: '终验熔断 · 待裁决',
    accepted: '已人工采纳',
    error: '终验暂不可用',
  };
  if (!Object.hasOwn(labels, status)) return null;
  const model = [gate.model, TEAM_EFFORT_LABELS[gate.effort]].filter(Boolean).join(' ');
  const label = [labels[status], status === 'running' ? model : ''].filter(Boolean).join(' · ');
  return {
    status, label,
    subtext: [status === 'running' ? team.phase_label || '终验门禁核对中' : labels[status], model].filter(Boolean).join(' · '),
    host: gate.host || team.active_role_host || '',
    msgIndex: matchesEvent ? latestGate?.index : undefined,
  };
}

function teamFlowHandoffArrow(handoff, fallbackTitle) {
  const escalate = !!handoff?.escalate;
  return {
    type: 'arrow',
    revise: handoff?.verdict === 'REVISE',
    escalate,
    title: escalate ? [TEAM_ESCALATE_LABEL, handoff.text].filter(Boolean).join(' · ') : (handoff?.text || fallbackTitle),
  };
}

function buildTeamFlowModel(task, msgs) {
  const tm = task?.team;
  if (!tm?.enabled) return null;
  const allRoles = Array.isArray(tm.roles) ? tm.roles : [];
  const enabledRoles = allRoles.filter((r) => r.enabled !== false);
  const roleById = new Map(allRoles.map((r) => [r.id, r]));
  const list = Array.isArray(msgs) ? msgs : [];

  // Scope the flow diagram to the latest turn.
  let turnStart = 0;
  for (let i = list.length - 1; i >= 0; i--) {
    if (list[i]?.role === 'user' || list[i]?.kind === 'system_trigger') {
      turnStart = i + 1;
      break;
    }
  }
  let planStages = null;
  const executed = [];
  let pendingHandoff = null;
  let liveInfo = null;
  let latestGate = null;

  for (let i = turnStart; i < list.length; i++) {
    const m = list[i];
    const meta = m?.team_meta;
    if (!meta) continue;
    if (meta.kind === 'plan' && Array.isArray(meta.stages) && meta.stages.length) {
      planStages = meta.stages;
    } else if (meta.kind === 'handoff') {
      pendingHandoff = {
        verdict: meta.verdict || '',
        escalate: isTeamEscalation(meta),
        text: String(m.text || '').trim(),
      };
    } else if (meta.kind === 'role_reply' && !meta.imported_baseline) {
      const rawTok = m.turn_metrics?.tokens ?? m.turn_metrics?.total_tokens ?? meta.turn_metrics?.tokens ?? meta.turn_metrics?.total_tokens;
      const stepTokens = Number.isFinite(Number(rawTok)) && Number(rawTok) > 0 ? Math.round(Number(rawTok)) : 0;
      const rawDuration = Number(m.turn_metrics?.duration_ms || meta.turn_metrics?.duration_ms);
      const stepDurationMs = Number.isFinite(rawDuration) && rawDuration > 0 ? rawDuration : 0;
      const rawIdx = Number(meta.instance_index);
      const roleMeta = roleById.get(meta.role_id);
      const level = teamRoleLevel(meta) || roleMeta?.level || '';
      executed.push({
        msgIndex: i,
        role_id: meta.role_id || '',
        role_name: meta.role_name || meta.mention || '成员',
        mention: meta.mention || meta.role_id || '',
        host: meta.host || roleMeta?.host || 'codex',
        model: String(meta.model || roleMeta?.model || '').trim(),
        color: meta.color || '',
        harness: meta.actual_harness || meta.harness || '',
        level,
        phase_label: teamActionLabel(meta, level),
        slice_label: String(meta.slice_label || '').trim(),
        scope_paths: normalizeScopePaths(meta.scope_paths),
        instance_index: Number.isFinite(rawIdx) && rawIdx > 0 ? Math.round(rawIdx) : 0,
        verdict: meta.verdict || '',
        duration_ms: stepDurationMs,
        tokens: stepTokens,
        changed_files: Array.isArray(meta.changed_files) ? meta.changed_files : [],
        excerpt: String(m.text || '').replace(/\s+/g, ' ').trim().slice(0, 72),
        incomingHandoff: pendingHandoff,
      });
      pendingHandoff = null;
    } else if (meta.kind === 'gate') {
      latestGate = {meta, index: i};
    } else if (meta.kind === 'role_live') {
      const toolSummary = Array.isArray(m.tool_steps) && m.tool_steps.length
        ? m.tool_steps[m.tool_steps.length - 1]
        : null;
      const liveText = String(m.text || '').replace(/\s+/g, ' ').trim()
        || (toolSummary ? `${toolSummary.name || '工具'}${toolSummary.summary ? '：' + toolSummary.summary : ''}` : '');
      if (liveText) liveInfo = liveText.slice(0, 80);
    }
  }

  let totalTokens = executed.reduce((sum, step) => sum + (step.tokens > 0 ? step.tokens : 0), 0);
  const executedDurationMs = executed.reduce((sum, step) => sum + step.duration_ms, 0);
  let totalDurationMs = executedDurationMs;
  const roleAggMap = new Map();
  function addRoleMetrics(step, active = false) {
    const roleId = step.role_id || step.mention || step.role_name;
    const key = JSON.stringify([roleId, step.host]);
    let agg = roleAggMap.get(key);
    if (!agg) {
      const roleMeta = roleById.get(step.role_id);
      agg = {
        agg_key: key,
        role_id: roleId,
        role_name: step.role_name || roleMeta?.name || step.mention || '成员',
        mention: step.mention || roleMeta?.mention || '',
        color: String(step.color || roleMeta?.color || '').toLowerCase(),
        host: step.host,
        models: [],
        level: step.level,
        phase_label: step.phase_label,
        tokens: 0,
        hops: 0,
        duration_ms: 0,
      };
      roleAggMap.set(key, agg);
    } else if (!active && (agg.level !== step.level || agg.phase_label !== step.phase_label)) {
      // Keep the roster level when this role has mixed levels or actions on the host.
      agg.level = roleById.get(agg.role_id)?.level || '';
      agg.phase_label = '';
    }
    if (step.model && !agg.models.includes(step.model)) agg.models.push(step.model);
    if (active) agg.active = true;
    else agg.hops += 1;
    agg.tokens += step.tokens;
    agg.duration_ms += step.duration_ms;
  }
  for (const step of executed) addRoleMetrics(step);

  const activeLiveMetricsBySlot = new Map();
  if (tm.status === 'running') {
    const nowMs = Date.now();
    const liveMetrics = (
      typeof currentTurnMetrics !== 'undefined' && currentTurnMetrics && typeof currentTurnMetrics === 'object'
      && (typeof selected === 'undefined' || !selected || selected === task.session_id)
    ) ? currentTurnMetrics : null;
    const liveRoleList = Array.isArray(liveMetrics?.active_roles) ? liveMetrics.active_roles : [];
    const parallelSlotsLive = activeParallelTeamRoles(tm);
    const activeEntries = parallelSlotsLive.length > 0
      ? parallelSlotsLive
      : (tm.active_role_id && tm.active_role_id !== '__final_gate__'
        ? [{
          role_id: tm.active_role_id,
          role_name: tm.active_role_name || roleById.get(tm.active_role_id)?.name || tm.active_role_id,
          mention: roleById.get(tm.active_role_id)?.mention || tm.active_role_id,
          color: roleById.get(tm.active_role_id)?.color || '',
          host: tm.active_role_host || roleById.get(tm.active_role_id)?.host || 'codex',
          model: String(tm.active_role_model || roleById.get(tm.active_role_id)?.model || '').trim(),
          level: tm.active_role_level || teamRoleLevel(tm) || roleById.get(tm.active_role_id)?.level || '',
          phase_label: tm.phase_label || '',
          started_at: 0,
        }]
        : []);
    const isSingleActive = activeEntries.length === 1;
    for (const slot of activeEntries) {
      if (!slot?.role_id || slot.role_id === '__final_gate__') continue;
      const uniqueRole = !activeEntries.some((other) => other !== slot && other.role_id === slot.role_id);
      const match = liveRoleList.find((item) => slot.slot_id && item.slot_id === slot.slot_id)
        || (uniqueRole ? liveRoleList.find((item) => item.role_id === slot.role_id && (!slot.slot_id || !item.slot_id)) : null);
      const startedSec = Number(match?.started_at || slot.started_at || 0);
      let rawDurMs = 0;
      if (Number.isFinite(startedSec) && startedSec > 0) {
        rawDurMs = Math.max(0, nowMs - startedSec * 1000);
      } else if (Number.isFinite(Number(match?.duration_ms)) && Number(match.duration_ms) > 0) {
        rawDurMs = Number(match.duration_ms);
      } else if (isSingleActive && Number.isFinite(Number(liveMetrics?.duration_ms)) && Number(liveMetrics.duration_ms) > executedDurationMs) {
        rawDurMs = Math.max(0, Number(liveMetrics.duration_ms) - executedDurationMs);
      }
      const liveDurMs = rawDurMs >= 1000 ? Math.floor(rawDurMs / 1000) * 1000 : 0;
      const rawTok = Number(match?.tokens ?? (isSingleActive ? liveMetrics?.total_tokens : 0));
      const liveTok = Number.isFinite(rawTok) && rawTok > 0 ? Math.round(rawTok) : 0;
      const slotKey = slot.slot_id || slot.role_id;
      activeLiveMetricsBySlot.set(slotKey, {duration_ms: liveDurMs, tokens: liveTok});
      if (liveDurMs > 0 || liveTok > 0) {
        totalTokens += liveTok;
        totalDurationMs += liveDurMs;
        addRoleMetrics({...slot, tokens: liveTok, duration_ms: liveDurMs}, true);
      }
    }
  }

  const roleTokenStats = totalTokens > 0
    ? [...roleAggMap.values()]
      .filter((item) => item.tokens > 0)
      .map((item) => ({...item, share: (item.tokens / totalTokens) * 100}))
      .sort((a, b) => (b.tokens - a.tokens) || (b.hops - a.hops) || String(a.role_name).localeCompare(String(b.role_name)))
    : [];
  const roleDurationStats = totalDurationMs > 0
    ? [...roleAggMap.values()]
      .filter((item) => item.duration_ms > 0)
      .map((item) => ({...item, share: (item.duration_ms / totalDurationMs) * 100}))
      .sort((a, b) => (b.duration_ms - a.duration_ms) || (b.hops - a.hops) || String(a.role_name).localeCompare(String(b.role_name)))
    : [];
  const modelAggMap = new Map();
  for (const stat of roleAggMap.values()) {
    let agg = modelAggMap.get(stat.host);
    if (!agg) {
      agg = {host: stat.host, models: [], tokens: 0, duration_ms: 0};
      modelAggMap.set(stat.host, agg);
    }
    for (const model of stat.models) {
      if (!agg.models.includes(model)) agg.models.push(model);
    }
    agg.tokens += stat.tokens;
    agg.duration_ms += stat.duration_ms;
  }
  const modelStats = [...modelAggMap.values()];
  const modelTokenStats = modelStats.filter((item) => item.tokens > 0)
    .sort((a, b) => b.tokens - a.tokens)
    .map((item) => ({...item, share: (item.tokens / totalTokens) * 100}));
  const modelDurationStats = modelStats.filter((item) => item.duration_ms > 0)
    .sort((a, b) => b.duration_ms - a.duration_ms)
    .map((item) => ({...item, share: (item.duration_ms / totalDurationMs) * 100}));

  const nodes = [];
  const visitedIds = new Set();

  for (const step of executed) {
    if (step.role_id) visitedIds.add(step.role_id);
    if (nodes.length > 0) nodes.push(teamFlowHandoffArrow(step.incomingHandoff, '流转至下一角色'));
    const dur = formatFlowDuration(step.duration_ms);
    const tokText = step.tokens > 0 ? formatFlowTokens(step.tokens) : '';
    const stepShare = totalTokens > 0 && step.tokens > 0 ? (step.tokens / totalTokens) * 100 : 0;
    const stepDurationShare = step.duration_ms > 0 ? (step.duration_ms / totalDurationMs) * 100 : 0;
    const displayLabel = step.slice_label || step.instance_index > 0 ? formatParallelSlotLabel(step) : '';
    const subParts = [
      dur,
      tokText,
      step.changed_files.length ? `${step.changed_files.length} 个文件` : '',
    ].filter(Boolean);
    const scopeHint = formatScopePathsHint(step.scope_paths);
    const titleBits = [
      step.slice_label ? `切片：${step.slice_label}` : '',
      scopeHint,
      step.excerpt || `${step.role_name} 已完成`,
    ].filter(Boolean);
    if (step.tokens > 0) {
      titleBits.push(`本棒 ${tokText}${executed.length > 1 && stepShare > 0 ? `（占 ${formatFlowShare(stepShare)}）` : ''}`);
    }
    if (step.duration_ms > 0) {
      titleBits.push(`本棒耗时 ${formatFlowMinutes(step.duration_ms)}（占 ${formatFlowShare(stepDurationShare)}）`);
    }
    nodes.push({
      type: 'node',
      state: 'done',
      msgIndex: step.msgIndex,
      role_id: step.role_id,
      role_name: step.role_name,
      display_label: displayLabel,
      slice_label: step.slice_label,
      scope_paths: step.scope_paths,
      mention: step.mention,
      host: step.host,
      color: step.color,
      harness: step.harness,
      level: step.level,
      phase_label: step.incomingHandoff?.escalate ? TEAM_ESCALATE_LABEL : step.phase_label,
      verdict: step.verdict,
      tokens: step.tokens,
      share: stepShare,
      subtext: subParts.join(' · ') || '已完成',
      title: titleBits.join(' | '),
    });
  }

  let effectiveTeamStatus = tm.status;
  let effectiveLastError = tm.last_error;
  if (effectiveTeamStatus === 'running') {
    const term = (typeof selected !== 'undefined' && task?.session_id === selected && typeof followup !== 'undefined' && typeof teamFollowupTerminalState === 'function')
      ? teamFollowupTerminalState(task, followup)
      : null;
    if (term === 'failed') {
      effectiveTeamStatus = 'failed';
      effectiveLastError = followup?.error || tm.last_error;
    } else if (term === 'stopped') {
      effectiveTeamStatus = 'stopped';
    }
  }

  // Active running or paused node
  const activeBrief = String(tm.active_task_brief || liveInfo || '').trim();
  let activeRoleObj = null;
  let activeParallelRoles = [];
  const probeDisplay = effectiveTeamStatus === 'running' && tm.active_probe
    ? teamProbeWaitDisplay(tm.active_probe) : null;
  if (probeDisplay) {
    if (nodes.length > 0) nodes.push({type: 'arrow', title: '等待外部任务状态变化'});
    nodes.push({
      type: 'node',
      state: 'probing',
      role_name: '轻量探针等待中',
      subtext: probeDisplay.subtext,
      title: probeDisplay.headline,
    });
  } else if (effectiveTeamStatus === 'running') {
    const parallelSlots = activeParallelTeamRoles(tm);
    if (parallelSlots.length > 1) {
      activeParallelRoles = parallelSlots;
      if (nodes.length > 0) {
        nodes.push(teamFlowHandoffArrow(pendingHandoff, '正在交接并行执行'));
      }
      parallelSlots.forEach((slot, idx) => {
        if (slot.role_id) visitedIds.add(slot.role_id);
        if (idx > 0) {
          nodes.push({type: 'arrow', parallel: true, title: '并行协同执行中'});
        }
        const chan = slot.harness === 'app' ? '桌面原生' : slot.harness === 'cli' ? 'CLI' : '';
        const slotLabel = formatParallelSlotLabel(slot);
        const scopeHint = formatScopePathsHint(slot.scope_paths);
        const liveSlotMetric = activeLiveMetricsBySlot.get(slot.slot_id || slot.role_id);
        const liveMetricParts = [];
        if (liveSlotMetric?.duration_ms > 0) liveMetricParts.push(formatFlowDuration(liveSlotMetric.duration_ms));
        if (liveSlotMetric?.tokens > 0) liveMetricParts.push(formatFlowTokens(liveSlotMetric.tokens));
        const liveMetricText = liveMetricParts.join(' · ');
        nodes.push({
          type: 'node',
          state: 'active',
          parallel: true,
          slot_id: slot.slot_id,
          instance_index: slot.instance_index,
          slice_label: slot.slice_label,
          scope_paths: slot.scope_paths,
          role_id: slot.role_id,
          role_name: slot.role_name,
          display_label: slotLabel,
          mention: slot.mention,
          host: slot.host,
          color: slot.color,
          harness: slot.harness,
          level: slot.level,
          phase_label: slot.phase_label,
          subtext: [liveMetricText, slot.brief || (chan ? `${chan} · 并行中…` : '并行执行中…')].filter(Boolean).join(' · '),
          title: [slotLabel, liveMetricText, scopeHint, slot.brief || '并行执行中'].filter(Boolean).join(' · '),
        });
      });
    } else {
      activeRoleObj = roleById.get(tm.active_role_id) || (tm.active_role_name ? {
        id: tm.active_role_id || '',
        name: tm.active_role_name,
        mention: tm.active_role_id === '__final_gate__' ? '' : (tm.active_role_id || ''),
        host: tm.active_role_host || 'codex',
        color: '',
      } : null);
      if (activeRoleObj && activeRoleObj.id !== '__final_gate__') {
        if (activeRoleObj.id) visitedIds.add(activeRoleObj.id);
        if (nodes.length > 0) {
          nodes.push(teamFlowHandoffArrow(pendingHandoff, '正在交接执行'));
        }
        const chan = tm.active_harness === 'app' ? '桌面原生' : tm.active_harness === 'cli' ? 'CLI' : '';
        const slot = parallelSlots.find((entry) => entry.role_id === activeRoleObj.id);
        const level = slot?.level || tm.active_role_level || teamRoleLevel(tm) || activeRoleObj.level || '';
        const phaseLabel = pendingHandoff?.escalate ? TEAM_ESCALATE_LABEL : (slot?.phase_label || teamActionLabel(tm, level));
        const brief = slot?.brief || activeBrief;
        const phasePrefix = `${phaseLabel}：`;
        const detail = phaseLabel && brief.startsWith(phasePrefix) ? brief.slice(phasePrefix.length) : brief;
        const liveSlotMetric = activeLiveMetricsBySlot.get(slot?.slot_id || activeRoleObj.id);
        const liveMetricParts = [];
        if (liveSlotMetric?.duration_ms > 0) liveMetricParts.push(formatFlowDuration(liveSlotMetric.duration_ms));
        if (liveSlotMetric?.tokens > 0) liveMetricParts.push(formatFlowTokens(liveSlotMetric.tokens));
        const liveMetricText = liveMetricParts.join(' · ');
        const fallbackSub = detail && detail !== phaseLabel ? detail : (chan ? `${chan} · 执行中…` : '执行中…');
        nodes.push({
          type: 'node',
          state: 'active',
          role_id: activeRoleObj.id,
          role_name: activeRoleObj.name || activeRoleObj.mention,
          mention: activeRoleObj.mention || '',
          host: slot?.host || tm.active_role_host || activeRoleObj.host || 'codex',
          color: activeRoleObj.color || '',
          harness: tm.active_harness || activeRoleObj.harness || '',
          level,
          phase_label: phaseLabel,
          subtext: liveMetricText ? `${liveMetricText} · ${fallbackSub}` : fallbackSub,
          title: [liveMetricText, activeBrief || '当前正在执行'].filter(Boolean).join(' · '),
        });
      }
    }
  } else if (tm.status === 'paused_checkpoint' && tm.checkpoint) {
    const cp = tm.checkpoint;
    const isParseError = cp.kind === 'delegation_parse_error';
    const isDesignConfirm = cp.kind === 'design_confirm';
    const isHopLimitPause = cp.kind === 'hop_limit_guard';
    const isConvergencePause = cp.kind === 'convergence_guard';
    const isServiceRestart = cp.kind === 'service_restart';
    const isCompanyPause = cp.kind === 'company_channel';
    const isRecoveryHumanVerify = cp.kind === 'recovery_human_verify';
    const isGateBlockedPause = cp.kind === 'deterministic_gate_pause' || cp.kind === 'orchestration_review_required';
    const isHarnessPause = !isGateBlockedPause && (cp.kind === 'harness_unavailable'
      || (!!cp.blocked_role_mention && !isParseError && !isCompanyPause && !isDesignConfirm
        && !isHopLimitPause && !isConvergencePause && !isServiceRestart && !isRecoveryHumanVerify));
    const convergenceSubtext = cp.stall_kind === 'external_wait_stall'
      ? '外部无变化 · 已止损'
      : cp.stall_kind === 'rework_loop' ? '返修未收敛 · 已止损' : '连续无进展 · 已止损';
    const hopLimitSubtext = cp.hop_limit_kind === 'safety_cap'
      ? '安全上限触顶 · 待追加'
      : (cp.hop_limit_kind === 'stage_budget' ? '高额 Token 兜底 · 待确认' : '预算触顶 · 待追加');
    const pausedRoleId = isRecoveryHumanVerify ? (cp.next_role_id || '') : (cp.blocked_role_id || cp.next_role_id || '');
    const pausedMention = isRecoveryHumanVerify ? (cp.next_role_mention || '') : cp.blocked_role_mention || cp.next_role_mention || (isDesignConfirm ? normalizeTeamMention(cp.design_coordinator_mention || '3-1') : '');
    const pausedRole = roleById.get(pausedRoleId) || allRoles.find((r) => r.mention === pausedMention);
    const pausedLevel = teamRoleLevel(cp.routing_meta) || teamRoleLevel(cp) || teamRoleLevel(pausedRole);
    if (pausedRole?.id) visitedIds.add(pausedRole.id);
    if (nodes.length > 0) {
      nodes.push(teamFlowHandoffArrow(pendingHandoff?.escalate ? pendingHandoff : null, isDesignConfirm ? '方案待确认' : '暂停等待处理'));
    }
    nodes.push({
      type: 'node',
      state: 'paused',
      role_id: isRecoveryHumanVerify ? pausedRoleId : (pausedRole?.id || pausedRoleId),
      role_name: isRecoveryHumanVerify ? (cp.next_role_name || '外部核验') : cp.blocked_role_name || cp.next_role_name || pausedRole?.name || (isDesignConfirm ? '方案设计' : '下一角色'),
      mention: isRecoveryHumanVerify ? pausedMention : (pausedMention || pausedRole?.mention || ''),
      host: (!isRecoveryHumanVerify && cp.blocked_host) || pausedRole?.host || 'codex',
      color: pausedRole?.color || '',
      level: pausedLevel,
      phase_label: pendingHandoff?.escalate || isTeamEscalation(cp) ? TEAM_ESCALATE_LABEL
        : (teamActionLabel(cp.routing_meta, pausedLevel) || teamActionLabel(cp, pausedLevel)),
      subtext: isGateBlockedPause ? '交付门禁受阻' : isRecoveryHumanVerify ? '外部操作待核验' : isParseError ? delegationParseUiText('redelegate') : isCompanyPause ? companyPauseTitle(cp) : isDesignConfirm ? '方案待确认' : isServiceRestart ? '重启恢复中 · 自动续跑' : isHarnessPause ? '等待桌面端/切换 CLI' : isHopLimitPause ? hopLimitSubtext : isConvergencePause ? convergenceSubtext : '等待确认继续',
      title: isCompanyPause ? `${companyPauseTitle(cp)}。${companyPauseResumeHint(cp)}` : cp.reason || (isDesignConfirm ? '当前事项待确认，确认后继续执行' : '当前阶段已暂停等待确认'),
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
      level: r.level,
      phase_label: r.review_gate && i > 0 ? '验收门禁' : '',
    }))
    : null);

  if (effectivePlan?.length) {
    const startUpcoming = effectiveTeamStatus === 'running'
      ? Math.max(executed.length + 1, Number(tm.stage_index || 0))
      : effectiveTeamStatus === 'paused_checkpoint'
        ? (Number(tm.checkpoint?.next_stage_index ?? executed.length) + 1)
        : executed.length === 0 ? 0 : effectivePlan.length;
    for (let j = startUpcoming; j < effectivePlan.length; j++) {
      const st = effectivePlan[j];
      const r = roleById.get(st.role_id) || st;
      const level = teamRoleLevel(st) || r.level || '';
      if (nodes.length > 0) nodes.push({type: 'arrow', pending: true, title: '待流转'});
      nodes.push({
        type: 'node',
        state: 'pending',
        role_id: st.role_id || r.id || '',
        role_name: st.role_name || r.name || st.mention || '成员',
        mention: st.mention || r.mention || '',
        host: st.host || r.host || 'codex',
        color: st.color || r.color || '',
        level,
        phase_label: teamActionLabel(st, level),
        subtext: '待执行',
        title: `${st.role_name || r.name}（待执行）`,
      });
    }
  }

  const gate = teamGateFlowStatus(effectiveTeamStatus === tm.status ? tm : {...tm, status: effectiveTeamStatus}, latestGate);
  if (gate) {
    if (nodes.length) nodes.push({type: 'arrow', title: '结单前复核'});
    nodes.push({
      type: 'node',
      state: gate.status === 'running' ? 'active' : ['pass', 'accepted'].includes(gate.status) ? 'done' : 'paused',
      role_id: '__final_gate__',
      role_name: '终验门禁',
      display_label: gate.status === 'accepted' ? gate.label : undefined,
      gateStatus: gate.status,
      host: gate.host,
      msgIndex: gate.msgIndex,
      subtext: gate.subtext,
      title: gate.subtext,
    });
  }

  if (!effectivePlan?.length) {
    const standby = enabledRoles.filter((r) => !visitedIds.has(r.id));
    if (standby.length) {
      const findRole = (key) => enabledRoles.find((r) => r.mention === key) || enabledRoles.find((r) => r.id === key);
      const coordinator = tm.coordinator_role ? findRole(tm.coordinator_role) : null;
      const entry = tm.entry_role ? findRole(tm.entry_role) : null;
      nodes.push({type: 'divider', label: '待命'});
      for (const r of standby) {
        const mention = teamRoleMention(r);
        const name = r.name || mention || '成员';
        const routingLabel = r === coordinator ? '最高总控' : r === entry ? '一线入口' : '';
        nodes.push({
          type: 'node',
          state: 'standby',
          role_id: r.id,
          role_name: name,
          mention,
          host: r.host,
          color: r.color,
          level: r.level || '',
          phase_label: teamActionLabel(r),
          subtext: routingLabel ? [mention ? `@${mention}` : '', routingLabel].filter(Boolean).join(' · ')
            : (r.can_delegate ? '主控' : '按需委派'),
          title: `${name}${mention ? ` (@${mention})` : ''} · ${routingLabel ? `${routingLabel} · ` : ''}待命`,
        });
      }
    }
  }

  // Summary headline
  let tone = 'idle';
  let headline = `${tm.name || '多模型协同'} · 就绪`;
  if (effectiveTeamStatus === 'running') {
    tone = 'running';
    if (probeDisplay) {
      headline = probeDisplay.headline;
    } else if (gate?.status === 'reject') {
      headline = gate.label;
    } else if (activeParallelRoles.length > 1) {
      const multiInstance = hasDuplicateTeamRoles(activeParallelRoles);
      if (multiInstance) {
        const slotLabels = activeParallelRoles.map((s) => formatParallelSlotLabel(s)).filter(Boolean).join(' · ');
        headline = `并行执行中（${activeParallelRoles.length} 路并发）：${slotLabels}`;
      } else {
        const roleMentions = activeParallelRoles.map((s) => (s.mention ? `@${s.mention}` : s.role_name)).filter(Boolean).join(' · ');
        headline = `并行执行中（${activeParallelRoles.length} 个角色）：${roleMentions}`;
      }
    } else {
      const who = activeRoleObj?.mention ? `${activeRoleObj.name} (@${activeRoleObj.mention})` : (activeRoleObj?.name || '成员');
      const chan = tm.active_harness === 'app' ? '桌面原生' : tm.active_harness === 'cli' ? 'CLI' : '';
      const hostPart = [activeRoleObj?.host ? providerName(activeRoleObj.host) : '', chan].filter(Boolean).join(' · ');
      headline = tm.phase_label || `当前执行：${who}${hostPart ? `（${hostPart}）` : ''}${activeBrief ? ` — ${activeBrief}` : ''}`;
    }
  } else if (effectiveTeamStatus === 'paused_checkpoint') {
    tone = 'paused';
    const who = tm.checkpoint?.blocked_role_name || tm.checkpoint?.next_role_name || '成员';
    const cpKind = tm.checkpoint?.kind || (tm.checkpoint?.blocked_role_mention ? 'harness_unavailable' : 'stage_confirm');
    if (cpKind === 'deterministic_gate_pause' || cpKind === 'orchestration_review_required') {
      headline = `交付门禁受阻：${tm.checkpoint.reason || '需补齐审查或修复阻塞项'}`;
    } else if (cpKind === 'delegation_parse_error') {
      headline = [delegationParseUiText('delegationParseError'), tm.checkpoint.reason].filter(Boolean).join(' · ');
    } else if (cpKind === 'design_confirm') {
      const reasonLabel = tm.checkpoint?.design_gate_reason ? designConfirmReasonLabel(tm.checkpoint.design_gate_reason) : '';
      headline = reasonLabel ? `方案待确认 · ${reasonLabel}` : (tm.checkpoint?.has_pending_wave ? '方案待确认：等待确认后开始执行' : '待确认：等待确认后继续执行');
    } else if (cpKind === 'recovery_human_verify') {
      headline = '已暂停：待核验外部操作回执';
    } else if (cpKind === 'service_restart') {
      headline = `重启恢复中：等待宿主就绪后自动从「${who}」续跑`;
    } else if (cpKind === 'company_channel') {
      headline = companyPauseTitle(tm.checkpoint);
    } else if (cpKind === 'hop_limit_guard') {
      headline = tm.checkpoint.hop_limit_kind === 'safety_cap'
        ? `已暂停：本轮累计执行已达安全上限，待确认追加放行「${who}」`
        : tm.checkpoint.hop_limit_kind === 'stage_budget'
          ? `已暂停：本阶段非缓存输入已达高额兜底上限，待确认继续放行「${who}」`
          : `已暂停：本轮非产出波次预算已达上限，待确认追加放行「${who}」`;
    } else if (cpKind === 'convergence_guard') {
      if (tm.checkpoint.stall_kind === 'external_wait_stall') {
        headline = `已暂停：外部依赖无变化，已止损，等待介入或放行「${who}」`;
      } else {
        const stallLabel = tm.checkpoint.stall_kind === 'rework_loop' ? '返修未收敛' : '连续无进展';
        headline = `已暂停：「${who}」${stallLabel}已止损，等待介入或放行`;
      }
    } else {
      headline = `已暂停：等待「${who}」确认或连接桌面端`;
    }
  } else if (effectiveTeamStatus === 'failed') {
    tone = 'failed';
    headline = `协同异常：${effectiveLastError || '执行中断'}`;
  } else if (effectiveTeamStatus === 'stopped') {
    tone = 'stopped';
    headline = '已停止本轮协同';
  } else if (gate?.status === 'fuse_warning') {
    tone = 'failed';
    headline = '本轮已暂停 · 待人工裁决';
  } else if (gate?.status === 'error') {
    tone = 'paused';
    headline = '本轮报告已送达';
  } else if (gate?.status === 'accepted') {
    tone = 'done';
    headline = '本轮协同已完成';
  } else if (gate?.status === 'pass' || executed.length > 0) {
    tone = 'done';
    headline = gate?.status === 'pass' ? '本轮协同已完成' : `本轮协同已完成 · 共流转 ${executed.length} 棒`;
  }

  let progressText = '';
  if (effectiveTeamStatus === 'running' && activeParallelRoles.length > 1) {
    const multiInstance = hasDuplicateTeamRoles(activeParallelRoles);
    progressText = tm.stage_index && tm.total_stages
      ? `第 ${tm.stage_index}/${tm.total_stages} 步 · ${activeParallelRoles.length} ${multiInstance ? '路并发' : '并行'}`
      : (multiInstance ? `${activeParallelRoles.length} 路并发` : `${activeParallelRoles.length} 角色并行`);
  } else if (tm.stage_index && tm.total_stages && effectiveTeamStatus === 'running') {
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
    totalTokens,
    roleTokenStats,
    modelTokenStats,
    totalDurationMs,
    roleDurationStats,
    modelDurationStats,
    activeRoles: activeParallelRoles,
    gate,
    nodes,
  };
}

const teamFlowScrollBySession = new Map();
let lastTeamFlowRenderKey = '';
let lastTeamFlowNodesKey = '';
let lastTeamFlowSessionId = '';
let teamFlowTrackTouching = false;
let teamFlowPendingTask = null;

function rememberTeamFlowScroll(sid, scrollLeft) {
  if (!sid) return;
  const val = Number(scrollLeft);
  if (!Number.isFinite(val) || val < 0) return;
  teamFlowScrollBySession.delete(sid);
  teamFlowScrollBySession.set(sid, val);
  while (teamFlowScrollBySession.size > 60) {
    teamFlowScrollBySession.delete(teamFlowScrollBySession.keys().next().value);
  }
}

const teamWaterfallStateBySession = new Map();

function getTeamWaterfallState(sid) {
  const key = String(sid || '');
  if (!key) return null;
  let state = teamWaterfallStateBySession.get(key);
  if (!state) {
    state = {
      expanded: false,
      selectedRunId: '',
      data: null,
      loading: false,
      error: '',
      fetchedAt: 0,
      activeHandoff: null,
      handoffLoadingId: '',
      handoffError: '',
      handoffsById: new Map(),
    };
    teamWaterfallStateBySession.set(key, state);
    while (teamWaterfallStateBySession.size > 32) {
      teamWaterfallStateBySession.delete(teamWaterfallStateBySession.keys().next().value);
    }
  }
  return state;
}

async function teamWaterfallRequestJson(url) {
  const response = globalThis.Tatai?.net?.request
    ? await globalThis.Tatai.net.request(url, {method: 'GET'})
    : await fetch(url, {headers: {Accept: 'application/json'}});
  let body = null;
  if (typeof readJson === 'function') {
    body = await readJson(response);
  } else {
    const raw = typeof response?.text === 'function' ? await response.text() : '';
    if (raw) {
      try {
        body = JSON.parse(raw);
      } catch {
        body = null;
      }
    }
  }
  if (!response?.ok) {
    const errMsg = (body && typeof body.error === 'string' && body.error)
      || `HTTP ${response?.status || 0}`;
    throw new Error(errMsg);
  }
  return body;
}

function renderTeamWaterfallSlot(slot, sid) {
  if (!slot) return;
  const mounter = globalThis.Tatai?.teamWaterfall?.mountTeamWaterfallPanel;
  const isGuest = (typeof isShareGuest === 'function' && isShareGuest())
    || Boolean(globalThis.Tatai?.shareGuest?.active);
  if (!sid || isGuest || typeof mounter !== 'function') {
    slot.hidden = true;
    slot.dataset.sessionId = '';
    slot.replaceChildren();
    return;
  }
  const state = getTeamWaterfallState(sid);
  slot.hidden = false;
  slot.dataset.sessionId = sid;
  mounter(slot, state.data, {
    expanded: state.expanded,
    selectedRunId: state.selectedRunId,
    activeHandoff: state.activeHandoff,
    handoffLoadingId: state.handoffLoadingId,
    handoffError: state.handoffError,
    loading: state.loading,
    error: state.error,
  });
}

async function fetchTeamWaterfallTrace(sid, {force = false} = {}) {
  const state = getTeamWaterfallState(sid);
  if (!state || state.loading) return;
  if (!force && state.data && !state.error) return;
  state.loading = true;
  state.error = '';
  const bar = typeof $ === 'function' ? $('team-flow-bar') : null;
  if (bar?._flowWaterfall && bar._flowWaterfall.dataset?.sessionId === sid) {
    renderTeamWaterfallSlot(bar._flowWaterfall, sid);
  }
  try {
    const url = '/api/sessions/' + encodeURIComponent(sid) + '/team/trace';
    const body = await teamWaterfallRequestJson(url);
    state.data = body || {runs: [], legacy_spans: [], blackboard: null, handoffs: []};
    state.fetchedAt = Date.now();
    state.error = '';
    const runs = Array.isArray(state.data.runs) ? state.data.runs : [];
    if (state.selectedRunId && !runs.some((r) => String(r?.run_id || '') === state.selectedRunId)) {
      state.selectedRunId = '';
    }
  } catch (err) {
    const fallback = globalThis.Tatai?.i18n?.t?.('teams.waterfallLoadFailed', {}, '加载执行瀑布失败') || '加载执行瀑布失败';
    state.error = err?.message ? `${fallback} (${err.message})` : fallback;
  } finally {
    state.loading = false;
    const latestBar = typeof $ === 'function' ? $('team-flow-bar') : null;
    if (latestBar?._flowWaterfall && latestBar._flowWaterfall.dataset?.sessionId === sid) {
      renderTeamWaterfallSlot(latestBar._flowWaterfall, sid);
    }
  }
}

async function fetchTeamWaterfallHandoff(sid, handoffId) {
  const state = getTeamWaterfallState(sid);
  const hid = String(handoffId || '').trim();
  if (!state || !hid || state.handoffLoadingId === hid) return;
  const bar = typeof $ === 'function' ? $('team-flow-bar') : null;
  if (state.handoffsById.has(hid)) {
    state.activeHandoff = state.handoffsById.get(hid);
    state.handoffError = '';
    if (bar?._flowWaterfall && bar._flowWaterfall.dataset?.sessionId === sid) {
      renderTeamWaterfallSlot(bar._flowWaterfall, sid);
    }
    return;
  }
  state.handoffLoadingId = hid;
  state.handoffError = '';
  if (bar?._flowWaterfall && bar._flowWaterfall.dataset?.sessionId === sid) {
    renderTeamWaterfallSlot(bar._flowWaterfall, sid);
  }
  try {
    const url = '/api/sessions/' + encodeURIComponent(sid) + '/team/trace?handoff_id=' + encodeURIComponent(hid);
    const body = await teamWaterfallRequestJson(url);
    const handoff = body?.handoff || null;
    if (handoff) {
      state.handoffsById.set(hid, handoff);
      state.activeHandoff = handoff;
    }
  } catch (err) {
    state.handoffError = err?.message || 'load handoff failed';
  } finally {
    state.handoffLoadingId = '';
    const latestBar = typeof $ === 'function' ? $('team-flow-bar') : null;
    if (latestBar?._flowWaterfall && latestBar._flowWaterfall.dataset?.sessionId === sid) {
      renderTeamWaterfallSlot(latestBar._flowWaterfall, sid);
    }
  }
}

function handleTeamWaterfallClick(slot, event) {
  const btn = event?.target?.closest?.('[data-wf-action]');
  if (!btn || !slot) return;
  const sid = String(slot.dataset?.sessionId || lastTeamFlowSessionId || '');
  const state = getTeamWaterfallState(sid);
  if (!state) return;
  const action = btn.dataset.wfAction;
  if (action === 'toggle') {
    state.expanded = !state.expanded;
    renderTeamWaterfallSlot(slot, sid);
    if (state.expanded && (!state.data || state.error)) {
      fetchTeamWaterfallTrace(sid);
    }
    return;
  }
  if (action === 'refresh') {
    fetchTeamWaterfallTrace(sid, {force: true});
    return;
  }
  if (action === 'select-run') {
    state.selectedRunId = String(btn.dataset.runId || '');
    renderTeamWaterfallSlot(slot, sid);
    return;
  }
  if (action === 'load-handoff') {
    const hid = String(btn.dataset.handoffId || '');
    if (hid) fetchTeamWaterfallHandoff(sid, hid);
    return;
  }
  if (action === 'close-handoff') {
    state.activeHandoff = null;
    state.handoffError = '';
    renderTeamWaterfallSlot(slot, sid);
  }
}

function ensureTeamFlowSlots(bar) {
  if (bar._flowHead && bar._flowTrack && bar._flowSummary && bar._flowWaterfall) {
    return {
      head: bar._flowHead,
      track: bar._flowTrack,
      summary: bar._flowSummary,
      waterfall: bar._flowWaterfall,
    };
  }
  const head = document.createElement('div');
  head.className = 'team-flow-head';
  const track = document.createElement('div');
  track.className = 'team-flow-track';
  track.addEventListener('scroll', () => {
    const ownerSid = track.dataset?.sessionId || lastTeamFlowSessionId;
    if (ownerSid && !track.hidden) {
      rememberTeamFlowScroll(ownerSid, track.scrollLeft);
    }
  }, {passive: true});
  const endTouch = () => {
    if (!teamFlowTrackTouching) return;
    teamFlowTrackTouching = false;
    const ownerSid = track.dataset?.sessionId || lastTeamFlowSessionId;
    if (ownerSid && !track.hidden) {
      rememberTeamFlowScroll(ownerSid, track.scrollLeft);
    }
    const pending = teamFlowPendingTask;
    teamFlowPendingTask = null;
    if (pending) renderTeamFlowBar(pending);
  };
  track.addEventListener('touchstart', () => {
    teamFlowTrackTouching = true;
  }, {passive: true});
  track.addEventListener('touchend', endTouch, {passive: true});
  track.addEventListener('touchcancel', endTouch, {passive: true});

  const summary = document.createElement('div');
  summary.className = 'team-flow-token-summary';
  summary.hidden = true;

  const waterfall = document.createElement('div');
  waterfall.className = 'team-flow-waterfall';
  waterfall.hidden = true;
  waterfall.addEventListener('click', (event) => handleTeamWaterfallClick(waterfall, event));

  bar._flowHead = head;
  bar._flowTrack = track;
  bar._flowSummary = summary;
  bar._flowWaterfall = waterfall;
  bar.replaceChildren(head, track, summary, waterfall);
  return {head, track, summary, waterfall};
}

function buildTeamFlowNodesKey(nodes) {
  return JSON.stringify((nodes || []).map((n) => [
    n.type || '',
    n.state || '',
    n.slot_id || '',
    n.role_id || '',
    n.role_name || '',
    n.display_label || '',
    n.mention || '',
    n.host || '',
    n.color || '',
    n.level || '',
    n.phase_label || '',
    n.verdict || '',
    n.gateStatus || '',
    n.subtext || '',
    n.title || '',
    Array.isArray(n.scope_paths) ? n.scope_paths.join(',') : '',
    !!n.revise,
    !!n.escalate,
    !!n.parallel,
    !!n.pending,
    n.label || '',
    n.msgIndex ?? -1,
  ]));
}

function teamFlowMetricHostIcon(host, title) {
  const icon = hostIcon(host);
  icon.classList.add('team-flow-token-host-icon');
  icon.title = title;
  return icon;
}

function renderTeamFlowMetricGroup(stats, metric, tones, modelStats = []) {
  const isDuration = metric === 'duration';
  const kind = `team-flow-${metric}`;
  const label = isDuration ? '耗时' : 'Token';
  const group = document.createElement('div');
  group.className = 'team-flow-metric-group';
  const heading = document.createElement('span');
  heading.className = 'team-flow-metric-label';
  heading.textContent = label;
  const segBar = document.createElement('div');
  segBar.className = `${kind}-bar`;
  segBar.setAttribute('aria-label', isDuration ? '各角色耗时占比' : '各角色 Token 消耗占比');
  const statList = document.createElement('div');
  statList.className = `${kind}-list`;

  for (const stat of stats) {
    const tone = tones.get(stat.agg_key || stat.role_id);
    const modelName = stat.models.join(', ') || providerName(stat.host);
    const shareText = formatFlowShare(stat.share);
    const compactText = isDuration ? formatFlowMinutes(stat.duration_ms) : formatFlowTokens(stat.tokens);
    const durText = formatFlowDuration(stat.duration_ms);
    let detail = `${compactText} · ${durText}`;
    if (!isDuration) {
      const exactTokens = typeof exactTokensText === 'function' ? exactTokensText(stat.tokens) : String(stat.tokens);
      detail = [durText, `${exactTokens} tok`].filter(Boolean).join(' · ');
    }
    const tip = `${stat.role_name}${stat.mention ? ` (@${stat.mention})` : ''} · ${stat.hops} 棒 · ${detail} (${shareText}) · ${modelName}`;

    const seg = document.createElement('span');
    seg.className = `${kind}-seg`;
    seg.dataset.tone = tone;
    seg.style.width = `${Math.max(1.5, stat.share).toFixed(2)}%`;
    seg.title = tip;
    segBar.append(seg);

    const item = document.createElement('span');
    item.className = `${kind}-item`;
    item.title = tip;
    const itemDot = document.createElement('span');
    itemDot.className = 'team-flow-token-dot';
    itemDot.dataset.tone = tone;
    const itemName = document.createElement('span');
    itemName.className = 'team-flow-token-name';
    itemName.textContent = stat.role_name;
    const itemVal = document.createElement('span');
    itemVal.className = 'team-flow-token-val';
    itemVal.textContent = `${compactText} (${shareText})`;
    item.append(itemDot, teamFlowMetricHostIcon(stat.host, tip), itemName);
    appendTeamLevelBadge(item, stat.level);
    appendTeamActionBadge(item, stat.phase_label);
    item.append(itemVal);
    if (stat.hops > 1) {
      const hopsTag = document.createElement('span');
      hopsTag.className = 'team-flow-token-hops';
      hopsTag.textContent = `×${stat.hops}`;
      item.append(hopsTag);
    }
    statList.append(item);
  }

  group.append(heading, segBar, statList);
  if (modelStats.length > 0) {
    const rollup = document.createElement('div');
    rollup.className = 'team-flow-model-rollup';
    const caption = document.createElement('span');
    caption.className = 'team-flow-model-caption';
    caption.textContent = '按模型汇总';
    rollup.append(caption);
    for (const stat of modelStats) {
      const pill = document.createElement('span');
      pill.className = 'team-flow-model-pill';
      const value = document.createElement('span');
      value.className = 'team-flow-token-val';
      const compactText = isDuration ? formatFlowMinutes(stat.duration_ms) : formatFlowTokens(stat.tokens);
      value.textContent = `${compactText} (${formatFlowShare(stat.share)})`;
      pill.title = [providerName(stat.host), stat.models.join(', '), value.textContent].filter(Boolean).join(' · ');
      pill.append(teamFlowMetricHostIcon(stat.host, pill.title), value);
      rollup.append(pill);
    }
    group.append(rollup);
  }
  return group;
}

const teamAcceptanceBySession = new Map();
const TEAM_ACCEPTANCE_STATUS = {
  pending: '待实测', passed: '已达标', stale: '过期需复验', failed: '未达标', waived: '已豁免',
  active: '生效', retired: '已退役', open: '进行中', folded: '已折叠',
};
const TEAM_GOAL_KINDS = {north_star: '总目标', constraint: '红线约束', subtask: '子任务'};

function teamAcceptanceCanEdit(task) {
  const guest = (typeof isShareGuest === 'function' && isShareGuest())
    || (typeof Tatai !== 'undefined' && !!Tatai.shareGuest?.active);
  return !!task?.session_id && !guest;
}

function teamAcceptanceElement(tag, className, value = '') {
  const el = document.createElement(tag);
  el.className = className;
  el.textContent = value;
  return el;
}

function teamGoalLedger(task) {
  return task?.goal_ledger || task?.team?.goal_ledger;
}

function teamGoalView(sid) {
  const epoch = typeof currentComputerEpoch === 'function' ? currentComputerEpoch() : '';
  const computer = activeTeamCatalogComputerId();
  const generation = typeof selectionGeneration === 'number' ? selectionGeneration : null;
  const sameComputer = () => computer === activeTeamCatalogComputerId()
    && (typeof isCurrentComputerEpoch !== 'function' || isCurrentComputerEpoch(epoch));
  const currentTask = () => sameComputer() ? tasks.find((entry) => entry.session_id === sid) : null;
  return {
    key: JSON.stringify([computer, epoch, sid]),
    requestKey: JSON.stringify([computer, epoch, sid, generation]),
    currentTask,
    isSelected: () => sameComputer() && selected === sid
      && (generation === null || selectionGeneration === generation),
  };
}

function compareTeamGoalLedger(a, b) {
  return (Number(a?.epoch || 1) - Number(b?.epoch || 1))
    || (Number(a?.ledger_version || 0) - Number(b?.ledger_version || 0));
}

function updateSessionGoalLedger(task, ledger) {
  const current = teamGoalLedger(task);
  if (current && compareTeamGoalLedger(ledger, current) < 0) return false;
  if (current === ledger) return false;
  task.goal_ledger = ledger;
  return true;
}

function reloadTeamGoalCard(task, state, ledger) {
  const sid = task.session_id;
  const view = teamGoalView(sid);
  if (!view.isSelected()) return;
  const attempt = JSON.stringify([view.requestKey, ledger.epoch, ledger.ledger_version]);
  if (state.load?.key === attempt) return;
  const load = {key: attempt, pending: true, error: ''};
  state.load = load;
  void (async () => {
    try {
      const response = await fetch('/api/sessions/' + encodeURIComponent(sid) + '/goals', {cache: 'no-store'});
      const data = await readJson(response);
      if (!response.ok || !data?.goal_ledger) throw new Error(data?.error || '读取目标卡失败');
      if (!view.isSelected() || state.load !== load) return;
      const current = view.currentTask();
      const latest = teamGoalLedger(current);
      if (current && (!latest || latest.slim || compareTeamGoalLedger(data.goal_ledger, latest) > 0)
          && updateSessionGoalLedger(current, data.goal_ledger)) {
        state.fullLedger = data.goal_ledger;
        if (typeof saveSessionListSnapshot === 'function') saveSessionListSnapshot();
      }
    } catch (error) {
      load.error = error.message || '读取目标卡失败';
    } finally {
      load.pending = false;
      if (view.isSelected() && state.load === load) renderTeamAcceptanceBar(view.currentTask());
    }
  })();
}

async function submitTeamAcceptance(task, state, payload) {
  if (state.busy || !teamAcceptanceCanEdit(task)) return;
  const sid = task.session_id;
  const view = teamGoalView(sid);
  if (!view.isSelected()) return;
  const renderCurrent = () => {
    const current = view.currentTask();
    if (current && selected === sid) renderTeamFlowBar(current);
  };
  state.busy = true;
  state.error = '';
  state.resumeFocus = document.activeElement?.dataset?.acceptanceFocus || '';
  renderCurrent();
  try {
    const response = await fetch('/api/sessions/' + encodeURIComponent(sid) + '/goals', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(payload),
    });
    const data = await readJson(response);
    if (!response.ok || !data?.ok || !data.goal_ledger) throw new Error(data?.error || '更新目标卡失败');
    const current = view.currentTask();
    if (current) {
      if (updateSessionGoalLedger(current, data.goal_ledger)) state.fullLedger = data.goal_ledger;
      if (Object.hasOwn(data, 'team')) {
        cacheSessionTeamMutation(sid, data);
        current.team = data.team;
      }
      if (typeof saveSessionListSnapshot === 'function') saveSessionListSnapshot();
    }
    if (payload.action === 'add' || payload.action === 'archive_epoch') {
      state.addText = '';
      state.addRequiresHuman = false;
    }
    if (payload.item_key === state.itemForm?.key || payload.action === 'archive_epoch') state.itemForm = null;
    if (payload.action === 'archive_epoch') state.openSections.clear();
  } catch (error) {
    state.error = error.message || '更新目标卡失败';
  } finally {
    state.busy = false;
    renderCurrent();
  }
}

function teamGoalCounts(items, pending) {
  const counts = {north_star_open: 0, north_star_passed: 0, north_star_stale: 0,
    north_star_failed: 0, north_star_waived: 0, constraints_active: 0, pending_raw: pending.length};
  for (const item of items) {
    if (item.kind === 'north_star') {
      const key = 'north_star_' + (item.status === 'pending' ? 'open' : item.status);
      if (Object.hasOwn(counts, key)) counts[key]++;
    } else if (item.kind === 'constraint' && item.status === 'active') counts.constraints_active++;
  }
  return counts;
}

function renderTeamAcceptanceBar(task) {
  const sid = task?.session_id;
  const view = teamGoalView(sid);
  const key = view.key;
  const cached = teamAcceptanceBySession.get(key);
  const live = teamGoalLedger(task);
  const legacy = !live && Array.isArray(task?.team?.acceptance_items);
  const ledger = live || (legacy ? {
    items: task.team.acceptance_items.map(item => ({...item, kind: 'north_star'})),
  } : null);
  let current = ledger;
  const saved = cached?.fullLedger;
  if (live && saved) {
    const order = compareTeamGoalLedger(live, saved);
    if (order < 0) current = saved;
    else if (order === 0 && live.slim) current = {...saved, ...live, items: saved.items, pending_messages: saved.pending_messages, slim: false};
    if (current !== ledger) task.goal_ledger = current;
  }
  const items = Array.isArray(current?.items) ? current.items : [];
  const pending = Array.isArray(current?.pending_messages) ? current.pending_messages : [];
  const counts = current?.counts || teamGoalCounts(items, pending);
  const pendingCount = Number(counts.pending_raw || pending.length);
  const pendingSeq = Number(current?.last_raw_seq || 0) || Number(pending.at(-1)?.seq || pendingCount);
  const distilling = current?.distill_status === 'running';
  const distillFailed = current?.distill_status === 'failed';
  const northStars = items.filter(item => item.kind === 'north_star');
  const total = ['open', 'passed', 'stale', 'failed', 'waived']
    .reduce((sum, status) => sum + (Number(counts['north_star_' + status]) || 0), 0);
  const itemCount = total + Number(counts.constraints_active || 0) + Number(counts.subtasks_open || 0)
    + Number(counts.subtasks_folded || 0);
  let bar = $('team-acceptance-bar');
  const previousHidden = bar?.hidden ?? true;
  const previousHeight = bar?.offsetHeight ?? 0;
  if (!sid || (!task?.team?.enabled && !items.length && !itemCount && !counts.pending_raw && !distilling && !distillFailed
      && !current?.slim && !(current?.epoch > 1) && !cached?.expanded)) {
    if (bar) {
      bar.hidden = true;
      bar._acceptanceKey = '';
      bar.replaceChildren();
      keepBottomAfterTeamBarChange(bar, previousHidden, previousHeight);
    }
    return;
  }
  if (!bar) {
    const conv = $('conversation');
    if (!conv?.parentElement) return;
    bar = teamAcceptanceElement('section', 'team-acceptance-bar');
    bar.id = 'team-acceptance-bar';
    bar.setAttribute('aria-label', '会话目标卡');
    conv.parentElement.insertBefore(bar, conv);
  }
  const state = cached || {expanded: false, busy: false, error: '', addText: '', addKind: 'north_star',
    addRequiresHuman: false, itemForm: null, openSections: new Set()};
  if (live && !current.slim && Array.isArray(current.items)) state.fullLedger = current;
  teamAcceptanceBySession.delete(key);
  teamAcceptanceBySession.set(key, state);
  if (teamAcceptanceBySession.size > 60) teamAcceptanceBySession.delete(teamAcceptanceBySession.keys().next().value);

  if (current?.slim && (state.expanded || !Array.isArray(current.items))) reloadTeamGoalCard(task, state, current);
  const syncing = !!current?.slim && !!state.load?.pending;
  const loadError = current?.slim && state.load?.error;
  const ownerEditable = !legacy && teamAcceptanceCanEdit(task);
  const editable = ownerEditable && !current?.slim;
  if (state.itemForm && (!items.some(item => item.item_key === state.itemForm.key)
      || state.itemForm.epoch !== (current?.epoch || 1))) state.itemForm = null;
  const renderKey = JSON.stringify([key, ownerEditable, editable, syncing, loadError, current?.epoch, current?.distill_status,
    current?.distill_error, counts, state.expanded, state.busy, state.error, state.itemForm?.action,
    state.itemForm?.key, pendingCount, pendingSeq, state.expanded ? [items, pending] : null]);
  if (!bar.hidden && bar._acceptanceKey === renderKey) return;
  const ownerChanged = bar._acceptanceOwner !== key;
  const previousScroll = ownerChanged ? 0 : bar._acceptancePanel?.scrollTop || 0;
  const oldFocus = !ownerChanged && bar.contains?.(document.activeElement) ? document.activeElement : null;
  const focusKey = oldFocus?.dataset?.acceptanceFocus || (!state.busy ? state.resumeFocus : '') || '';
  bar._acceptanceOwner = key;
  bar._acceptanceKey = renderKey;
  bar.hidden = false;

  const fields = new Map();
  const send = (payload) => submitTeamAcceptance(task, state, payload);
  const rerender = (focus) => {
    const latest = view.currentTask();
    if (!view.isSelected() || !latest) return;
    state.resumeFocus = focus;
    renderTeamAcceptanceBar(latest);
  };
  const summary = teamAcceptanceElement('button', 'team-acceptance-toggle');
  summary.type = 'button';
  summary.dataset.acceptanceFocus = 'summary';
  summary.setAttribute('aria-expanded', String(state.expanded));
  summary.setAttribute('aria-controls', 'team-acceptance-panel');
  summary.append(teamAcceptanceElement('span', 'team-acceptance-title', '目标卡'));
  if (current?.epoch > 1) summary.append(teamAcceptanceElement('span', 'team-acceptance-count', '主题 #' + current.epoch));
  const badge = (text, tone) => summary.append(teamAcceptanceElement('span', 'team-acceptance-count is-' + tone, text));
  if (total) badge((counts.north_star_passed || 0) + '/' + total + ' 总目标达标', 'pass');
  for (const [name, label, tone] of [
    ['north_star_stale', '过期需复验', 'stale'], ['north_star_failed', '未达标', 'fail'],
    ['north_star_open', '待实测', 'pending'], ['constraints_active', '生效红线', 'pending'],
    ['pending_raw', '待入账', 'pending'],
  ]) {
    if (counts[name]) badge(counts[name] + ' ' + label, tone);
  }
  if (distilling) badge('蒸馏中…', 'pending');
  if (distillFailed) badge('蒸馏失败', 'fail');
  if (syncing || (!current && task?.team?.slim)) badge('同步中…', 'pending');
  const caret = teamAcceptanceElement('span', 'team-acceptance-caret', state.expanded ? '⌃' : '⌄');
  caret.setAttribute('aria-hidden', 'true');
  summary.append(caret);
  summary.addEventListener('click', () => {
    state.expanded = !state.expanded;
    rerender('summary');
    if (state.expanded && ownerEditable && pendingCount > 0 && !distilling && !distillFailed
        && !state.busy && state.autoDistilledSeq !== pendingSeq) {
      state.autoDistilledSeq = pendingSeq;
      return send({action: 'retry_distill'});
    }
  });
  fields.set('summary', summary);
  bar._acceptanceToggle = summary;
  bar.replaceChildren(summary);
  bar._acceptancePanel = null;
  if (!state.expanded) {
    if (focusKey || state.resumeFocus) summary.focus?.({preventScroll: true});
    state.resumeFocus = '';
    keepBottomAfterTeamBarChange(bar, previousHidden, previousHeight);
    return;
  }

  const panel = teamAcceptanceElement('div', 'team-acceptance-panel');
  panel.id = 'team-acceptance-panel';
  panel.setAttribute('aria-busy', String(state.busy || syncing));
  const rememberField = (el, focus) => {
    el.dataset.acceptanceFocus = focus;
    el.disabled = state.busy;
    fields.set(focus, el);
    return el;
  };
  const addButton = (row, label, focus, listener, type = 'button') => {
    const button = rememberField(teamAcceptanceElement('button', 'team-acceptance-action', label), focus);
    button.type = type;
    if (listener) button.addEventListener('click', listener);
    row.append(button);
    return button;
  };
  const inputField = (value, label, focus, onInput, {multiline = false} = {}) => {
    const input = rememberField(teamAcceptanceElement(multiline ? 'textarea' : 'input', 'team-acceptance-input'), focus);
    if (multiline) input.rows = 2;
    else input.type = 'text';
    input.value = value;
    input.setAttribute('aria-label', label);
    input.placeholder = label;
    input.addEventListener('input', () => onInput(input.value));
    return input;
  };
  const notice = (text, role, className = 'team-acceptance-source') => {
    const el = teamAcceptanceElement('div', className, text);
    el.setAttribute('role', role);
    panel.append(el);
    return el;
  };
  if (state.error) notice(state.error, 'alert', 'team-acceptance-error');
  if (loadError) {
    const error = notice(loadError, 'alert', 'team-acceptance-error');
    addButton(error, '重新加载', 'reload', () => {
      state.load = null;
      rerender('summary');
    });
  }
  if (state.busy || syncing) notice(state.busy ? '正在更新目标卡…' : '正在读取完整目标卡…', 'status');
  if (distillFailed) {
    const errorText = String(current.distill_error || '待入账原话已保留');
    const error = notice(errorText.length > 180 ? errorText.slice(0, 179) + '…' : errorText, 'alert', 'team-acceptance-error');
    if (ownerEditable) addButton(error, '重试蒸馏', 'retry', () => send({action: 'retry_distill'}));
  }

  if (editable) {
    const toolbar = teamAcceptanceElement('div', 'team-acceptance-toolbar');
    const form = teamAcceptanceElement('form', 'team-acceptance-form');
    const kind = rememberField(teamAcceptanceElement('select', 'team-acceptance-select'), 'add-kind');
    kind.setAttribute('aria-label', '目标条目类型');
    for (const [value, label] of Object.entries(TEAM_GOAL_KINDS)) {
      const option = teamAcceptanceElement('option', '', label);
      option.value = value;
      kind.append(option);
    }
    kind.value = state.addKind;
    const input = inputField(state.addText, '输入目标条目', 'add-input', (value) => { state.addText = value; });
    input.required = true;
    const humanToggle = teamAcceptanceElement('label', 'team-acceptance-human-toggle');
    const human = rememberField(teamAcceptanceElement('input', 'team-acceptance-human-check'), 'add-human');
    human.type = 'checkbox';
    human.checked = state.addRequiresHuman;
    human.addEventListener('change', () => { state.addRequiresHuman = human.checked; });
    humanToggle.append(human, teamAcceptanceElement('span', '', '需人工前置'));
    const syncKind = () => {
      humanToggle.hidden = state.addKind !== 'north_star';
      human.disabled = state.busy || humanToggle.hidden;
    };
    kind.addEventListener('change', () => {
      state.addKind = kind.value;
      syncKind();
    });
    syncKind();
    form.append(kind, input, humanToggle);
    addButton(form, '添加', 'add', null, 'submit');
    form.addEventListener('submit', (event) => {
      event.preventDefault();
      const text = input.value.trim();
      if (text) return send({action: 'add', kind: kind.value, text, requires_human: kind.value === 'north_star' && human.checked});
    });
    toolbar.append(form);
    addButton(toolbar, '新主题归档', 'archive', () => {
      if (window.confirm('归档当前目标卡并开启新主题？当前条目与待入账原话将留在旧主题。')) {
        return send({action: 'archive_epoch'});
      }
    });
    panel.append(toolbar);
  }

  const itemList = (rows) => {
    const list = teamAcceptanceElement('ul', 'team-acceptance-list');
    for (const item of rows) {
      const itemKey = item.item_key;
      const status = Object.hasOwn(TEAM_ACCEPTANCE_STATUS, item.status) ? item.status : 'pending';
      const row = teamAcceptanceElement('li', 'team-acceptance-item');
      const head = teamAcceptanceElement('div', 'team-acceptance-item-head');
      const text = teamAcceptanceElement('div', 'team-acceptance-text');
      text.append(teamAcceptanceElement('span', 'team-acceptance-badge is-' + status, TEAM_ACCEPTANCE_STATUS[status]));
      if (item.requires_human) text.append(teamAcceptanceElement('span', 'team-acceptance-badge is-human', '需人工前置'));
      text.append(teamAcceptanceElement('span', 'team-acceptance-source', item.source === 'user' ? '人工' : '自动'),
        teamAcceptanceElement('span', 'team-acceptance-rule', item.text));
      head.append(text);
      if (editable && itemKey) {
        const actions = teamAcceptanceElement('div', 'team-acceptance-actions');
        const openForm = (action, value) => {
          state.itemForm = {key: itemKey, action, value, epoch: current?.epoch || 1};
          rerender(action + '-input-' + itemKey);
        };
        addButton(actions, '编辑', 'edit-' + itemKey, () => openForm('edit', item.text));
        if (status !== 'waived') addButton(actions, '豁免', 'waive-' + itemKey, () => openForm('waive', ''));
        if (!['active', 'open', 'pending'].includes(status)) {
          addButton(actions, '重开', 'reopen-' + itemKey, () => send({action: 'reopen', item_key: itemKey}));
        }
        addButton(actions, '删除', 'delete-' + itemKey, () => send({action: 'delete', item_key: itemKey}));
        head.append(actions);
      }
      row.append(head);
      if (item.evidence || item.verified_tree_sha) {
        const evidence = [item.evidence, item.verified_tree_sha && '验证版本 ' + item.verified_tree_sha.slice(0, 7)]
          .filter(Boolean).join(' · ');
        row.append(teamAcceptanceElement('div', 'team-acceptance-evidence', evidence));
      }
      const edit = state.itemForm;
      if (editable && edit?.key === itemKey) {
        const field = edit.action === 'edit' ? 'text' : 'reason';
        const form = teamAcceptanceElement('form', 'team-acceptance-form team-acceptance-waiver');
        const input = inputField(edit.value, field === 'text' ? '编辑目标正文' : '豁免理由（可选）',
          edit.action + '-input-' + itemKey, (value) => { edit.value = value; }, {multiline: field === 'text'});
        input.required = field === 'text';
        form.append(input);
        addButton(form, field === 'text' ? '保存' : '确认豁免', 'confirm-' + itemKey, null, 'submit');
        addButton(form, '取消', 'cancel-' + itemKey, () => {
          state.itemForm = null;
          rerender(edit.action + '-' + itemKey);
        });
        form.addEventListener('submit', (event) => {
          event.preventDefault();
          const value = input.value.trim();
          if (field !== 'text' || value) return send({action: edit.action, item_key: itemKey, [field]: value});
        });
        row.append(form);
      }
      list.append(row);
    }
    return list;
  };
  const addDetails = (parent, name, label, content) => {
    const details = teamAcceptanceElement('details', 'team-acceptance-details');
    const toggle = teamAcceptanceElement('summary', '', label);
    toggle.dataset.acceptanceFocus = name;
    fields.set(name, toggle);
    details.open = state.openSections.has(name);
    details.addEventListener('toggle', () => {
      if (details.open) state.openSections.add(name);
      else state.openSections.delete(name);
    });
    details.append(toggle, content);
    parent.append(details);
  };
  const addGroup = (rows, activeStatus, title, name, archivedTitle) => {
    if (!rows.length) return;
    const section = teamAcceptanceElement('section', 'team-acceptance-group');
    section.append(teamAcceptanceElement('h3', 'team-acceptance-group-title', title));
    const active = activeStatus ? rows.filter(item => item.status === activeStatus) : rows;
    if (active.length) section.append(itemList(active));
    const archived = activeStatus ? rows.filter(item => item.status !== activeStatus) : [];
    if (archived.length) addDetails(section, name, archivedTitle + '（' + archived.length + '）', itemList(archived));
    panel.append(section);
  };
  addGroup(northStars, null, '北极星总目标');
  addGroup(items.filter(item => item.kind === 'constraint'), 'active', '生效红线与纠偏', 'constraints', '已退役或豁免');
  addGroup(items.filter(item => item.kind === 'subtask'), 'open', '子任务记录', 'subtasks', '已折叠或豁免');
  if (pending.length) {
    const list = teamAcceptanceElement('ul', 'team-acceptance-pending');
    for (const message of pending) {
      const row = teamAcceptanceElement('li', 'team-acceptance-pending-row');
      row.append(teamAcceptanceElement('span', 'team-acceptance-source', '#' + message.seq),
        teamAcceptanceElement('span', 'team-acceptance-rule', message.text));
      list.append(row);
    }
    const section = teamAcceptanceElement('section', 'team-acceptance-group');
    addDetails(section, 'pending-messages', '待入账原话（' + pendingCount + '）', list);
    if (ownerEditable && !distilling && !distillFailed) {
      addButton(section, '立即整理', 'distill-pending', () => send({action: 'retry_distill'}));
    }
    panel.append(section);
  }
  if (!items.length && !pending.length && !syncing && !distillFailed && !current?.slim) {
    notice('暂无目标条目', 'status');
  }
  bar.append(panel);
  bar._acceptancePanel = panel;
  panel.scrollTop = previousScroll;
  if (!state.busy && (focusKey || state.resumeFocus)) {
    const field = fields.get(state.resumeFocus || focusKey);
    (field && !field.disabled ? field : summary).focus?.({preventScroll: true});
    state.resumeFocus = '';
  }
  keepBottomAfterTeamBarChange(bar, previousHidden, previousHeight);
}

const TEAM_AIDEN_CHANNEL_LABELS = {
  aiden_codex: 'Aiden Codex (6.1)',
  aiden_gemini: 'Aiden Gemini',
};

function formatTeamAidenDegradedInfo(team) {
  const channels = Array.isArray(team?.aiden_degraded_channels)
    ? team.aiden_degraded_channels.map((c) => String(c || '').trim()).filter(Boolean)
    : [];
  if (!channels.length) return null;
  const models = Array.isArray(team?.aiden_degraded_models)
    ? team.aiden_degraded_models.map((m) => String(m || '').trim()).filter(Boolean)
    : [];
  const reason = typeof team?.aiden_degraded_reason === 'string' ? team.aiden_degraded_reason.trim() : '';
  const channelLabels = channels.map((c) => TEAM_AIDEN_CHANNEL_LABELS[c] || c);
  const tipParts = [
    `本会话以下轻快通道已降级并退回官方模型：${channelLabels.join('、')}`,
    models.length ? `受影响模型：${models.join('、')}` : '',
    reason ? `原因：${reason}` : '',
  ].filter(Boolean);
  return {
    channels,
    models,
    reason,
    label: 'Aiden 离线 · 已退回官方',
    title: tipParts.join(' · '),
  };
}

function renderTeamFlowBar(task) {
  if (!task) renderTeamGateRulingBar(null);
  renderTeamAcceptanceBar(task);
  const conv = $('conversation');
  let bar = $('team-flow-bar');
  const previousHidden = bar?.hidden ?? true;
  const previousHeight = bar?.offsetHeight ?? 0;
  const hideBar = () => {
    if (bar) {
      if (bar._flowTrack && lastTeamFlowSessionId && !bar._flowTrack.hidden) {
        rememberTeamFlowScroll(lastTeamFlowSessionId, bar._flowTrack.scrollLeft);
      }
      bar.hidden = true;
      if (bar._flowHead) {
        bar._flowHead.onclick = null;
        bar._flowHead.replaceChildren();
      }
      if (bar._flowTrack) {
        bar._flowTrack.hidden = true;
        bar._flowTrack.replaceChildren();
      }
      if (bar._flowSummary) {
        bar._flowSummary.hidden = true;
        bar._flowSummary._flowKey = '';
        bar._flowSummary.replaceChildren();
      }
      if (bar._flowWaterfall) {
        bar._flowWaterfall.hidden = true;
        bar._flowWaterfall.dataset.sessionId = '';
        bar._flowWaterfall.replaceChildren();
      }
      if (!bar._flowTrack) bar.replaceChildren();
      keepBottomAfterTeamBarChange(bar, previousHidden, previousHeight);
    }
    lastTeamFlowRenderKey = '';
    lastTeamFlowNodesKey = '';
    lastTeamFlowSessionId = '';
    teamFlowTrackTouching = false;
    teamFlowPendingTask = null;
  };
  if (!task?.team?.enabled) {
    hideBar();
    return;
  }
  if (!bar) {
    if (!conv || !conv.parentElement) return;
    bar = document.createElement('section');
    bar.id = 'team-flow-bar';
    bar.className = 'team-flow-bar';
    bar.setAttribute('aria-label', '多模型任务流转图');
    conv.parentElement.insertBefore(bar, $('team-acceptance-bar') || conv);
  }
  const model = buildTeamFlowModel(task, typeof serverMessages !== 'undefined' ? serverMessages : []);
  if (!model) {
    hideBar();
    return;
  }

  const sid = String(task.session_id || '');
  const compact = isCompactTeamFlowViewport();
  const collapsed = (sid ? teamFlowCollapsedBySession.get(sid) : teamFlowCollapsedWithoutSession) ?? true;
  teamFlowCollapsed = collapsed;
  const showTrack = !collapsed && model.nodes.length > 0;
  const nodesKey = showTrack ? buildTeamFlowNodesKey(model.nodes) : '';
  const summaryKey = !collapsed && (model.roleTokenStats.length || model.roleDurationStats.length)
    ? JSON.stringify([model.roleTokenStats, model.roleDurationStats, model.modelTokenStats, model.modelDurationStats])
    : '';
  const activeRolesKey = Array.isArray(model.activeRoles) && model.activeRoles.length > 1
    ? JSON.stringify(model.activeRoles.map((r) => [
      r.slot_id || r.role_id,
      r.role_id,
      r.instance_index || 0,
      r.slice_label || '',
      Array.isArray(r.scope_paths) ? r.scope_paths.join(',') : '',
      r.role_name,
      r.mention,
      r.color,
      r.host,
      r.level,
      r.phase_label,
      r.brief,
    ]))
    : '';
  const aidenDegraded = formatTeamAidenDegradedInfo(task.team);
  const aidenDegradedKey = aidenDegraded
    ? JSON.stringify([aidenDegraded.channels, aidenDegraded.models, aidenDegraded.reason])
    : '';
  const renderKey = JSON.stringify([
    sid,
    collapsed,
    compact,
    model.tone,
    model.headline,
    model.progressText,
    model.revisionCount,
    model.totalTokens,
    model.totalDurationMs,
    model.gate?.status,
    model.gate?.label,
    aidenDegradedKey,
    activeRolesKey,
    nodesKey,
    summaryKey,
  ]);

  if (!bar.hidden && renderKey === lastTeamFlowRenderKey) {
    teamFlowPendingTask = null;
    return;
  }
  if (teamFlowTrackTouching && sid === lastTeamFlowSessionId && !bar.hidden) {
    teamFlowPendingTask = task;
    return;
  }
  teamFlowPendingTask = null;

  const {head, track, summary, waterfall} = ensureTeamFlowSlots(bar);
  if (lastTeamFlowSessionId && !bar.hidden && !track.hidden) {
    rememberTeamFlowScroll(lastTeamFlowSessionId, track.scrollLeft);
  }

  const sessionChanged = sid !== lastTeamFlowSessionId;
  const wasHidden = bar.hidden || track.hidden;
  bar.hidden = false;
  bar.dataset.tone = model.tone;
  bar.classList.toggle('is-collapsed', collapsed);
  bar.classList.toggle('is-compact-viewport', compact);

  const left = document.createElement('div');
  left.className = 'team-flow-status' + (Array.isArray(model.activeRoles) && model.activeRoles.length > 1 ? ' is-parallel' : '');
  const dot = document.createElement('span');
  dot.className = 'team-flow-dot is-' + model.tone;
  const text = document.createElement('span');
  text.className = 'team-flow-headline';
  if (Array.isArray(model.activeRoles) && model.activeRoles.length > 1) {
    const multiInstance = hasDuplicateTeamRoles(model.activeRoles);
    const parallelCount = multiInstance ? `${model.activeRoles.length} 路并发` : `${model.activeRoles.length} 个角色`;
    text.textContent = `并行执行中（${parallelCount}）${collapsed && compact ? '' : '：'}`;
    text.title = model.headline;
    const pills = document.createElement('div');
    pills.className = 'team-flow-parallel-roles';
    for (const r of model.activeRoles) {
      const pill = document.createElement('span');
      pill.className = 'team-flow-parallel-pill';
      if (r.color) pill.dataset.tone = String(r.color).toLowerCase();
      if (r.host) pill.append(hostIcon(r.host));
      pill.append(document.createTextNode(formatParallelSlotLabel(r)));
      appendTeamLevelBadge(pill, r.level);
      appendTeamActionBadge(pill, r.phase_label);
      pill.title = [
        r.role_name,
        r.mention ? `@${r.mention}` : '',
        r.slice_label ? `切片：${r.slice_label}` : '',
        formatScopePathsHint(r.scope_paths),
        r.brief,
      ].filter(Boolean).join(' · ');
      pills.append(pill);
    }
    left.append(dot, text, pills);
  } else {
    text.textContent = model.headline;
    text.title = model.headline;
    left.append(dot, text);
  }

  const right = document.createElement('div');
  right.className = 'team-flow-meta';
  if (task.team?.status === 'paused_checkpoint' && task.team.checkpoint?.kind === 'delegation_parse_error') {
    const retry = document.createElement('button');
    retry.type = 'button';
    retry.className = 'team-flow-chip';
    retry.textContent = delegationParseUiText('redelegate');
    retry.addEventListener('click', () => continueTeamCheckpoint(sid, '', '', {btn: retry}));
    right.append(retry);
  }
  const prog = document.createElement('span');
  prog.className = 'team-flow-chip';
  prog.textContent = model.progressText;
  right.append(prog);
  if (model.gate) {
    const chip = teamAcceptanceElement('span', `team-flow-chip team-flow-gate-chip gate-${model.gate.status}`, model.gate.label);
    right.append(chip);
  }
  if (model.totalTokens > 0) {
    const tokChip = document.createElement('span');
    tokChip.className = 'team-flow-chip is-tokens';
    tokChip.textContent = `共 ${formatFlowTokens(model.totalTokens)}`;
    const exactTotal = typeof exactTokensText === 'function' ? exactTokensText(model.totalTokens) : String(model.totalTokens);
    tokChip.title = `本轮多角色合计消耗 ${exactTotal} tok`;
    right.append(tokChip);
  }
  if (model.totalDurationMs > 0) {
    const durationChip = document.createElement('span');
    durationChip.className = 'team-flow-chip is-duration';
    durationChip.textContent = `共 ${formatFlowMinutes(model.totalDurationMs)}`;
    const exactMinutes = (model.totalDurationMs / 60000).toLocaleString('zh-CN', {maximumFractionDigits: 6});
    durationChip.title = `本轮各棒累计耗时 ${exactMinutes} 分钟（${formatFlowDuration(model.totalDurationMs)}）`;
    right.append(durationChip);
  }
  if (model.revisionCount > 0) {
    const rev = document.createElement('span');
    rev.className = 'team-flow-chip is-revise';
    rev.textContent = `返修 ${model.revisionCount} 次`;
    right.append(rev);
  }
  if (aidenDegraded) {
    const degChip = document.createElement('span');
    degChip.className = 'team-flow-chip is-revise is-aiden-degraded';
    degChip.dataset.aidenDegraded = aidenDegraded.channels.join(',');
    degChip.textContent = aidenDegraded.label;
    degChip.title = aidenDegraded.title;
    right.append(degChip);
  }
  const toggleBtn = document.createElement('button');
  toggleBtn.type = 'button';
  toggleBtn.className = 'team-flow-toggle';
  toggleBtn.textContent = collapsed ? '展开编排' : '收起';
  toggleBtn.setAttribute('aria-expanded', String(!collapsed));
  const toggleFlow = () => {
    if (sid) teamFlowCollapsedBySession.set(sid, !collapsed);
    else teamFlowCollapsedWithoutSession = !collapsed;
    renderTeamFlowBar(task);
  };
  toggleBtn.addEventListener('click', (event) => {
    event?.stopPropagation?.();
    toggleFlow();
  });
  head.onclick = collapsed ? (event) => {
    if (!event.target?.closest?.('a,button,input,select,textarea,summary,label,[role="button"],[role="link"],[tabindex],[contenteditable]')) toggleFlow();
  } : null;
  right.append(toggleBtn);
  const restoreToggleFocus = document.activeElement?.classList?.contains('team-flow-toggle')
    && head.contains(document.activeElement);
  head.replaceChildren(left, right);
  if (restoreToggleFocus && !sessionChanged) toggleBtn.focus?.({preventScroll: true});

  if (!showTrack) {
    track.hidden = true;
    track.replaceChildren();
  } else {
    track.hidden = false;
    track.dataset.sessionId = sid;
    if (sessionChanged || wasHidden || nodesKey !== lastTeamFlowNodesKey) {
      const restoreScroll = sessionChanged || wasHidden
        ? Number(teamFlowScrollBySession.get(sid) || 0)
        : Number(track.scrollLeft || teamFlowScrollBySession.get(sid) || 0);
      const trackChildren = [];
      for (const item of model.nodes) {
        if (item.type === 'arrow') {
          const arr = document.createElement('span');
          arr.className = 'team-flow-arrow' + (item.escalate ? ' is-escalate' : item.revise ? ' is-revise' : item.parallel ? ' is-parallel' : item.pending ? ' is-pending' : '');
          arr.textContent = item.escalate ? `${TEAM_ESCALATE_LABEL} →` : item.revise ? '↺ 返修 →' : item.parallel ? '∥' : '→';
          arr.title = item.title || '';
          trackChildren.push(arr);
          continue;
        }
        if (item.type === 'divider') {
          const div = document.createElement('span');
          div.className = 'team-flow-divider';
          div.textContent = item.label || '待命';
          trackChildren.push(div);
          continue;
        }
        const isClickable = (item.state === 'done' || item.gateStatus) && typeof item.msgIndex === 'number';
        const nodeEl = document.createElement(isClickable ? 'button' : 'div');
        if (isClickable) nodeEl.type = 'button';
        nodeEl.className = `team-flow-node is-${item.state}`;
        if (item.phase_label === TEAM_ESCALATE_LABEL) nodeEl.className += ' is-escalate';
        if (item.gateStatus) nodeEl.className += ` team-flow-gate-node gate-${item.gateStatus}`;
        if (item.color) nodeEl.dataset.tone = item.color;
        nodeEl.title = item.title || '';
        if (isClickable) {
          nodeEl.addEventListener('click', () => scrollToTeamServerMessage(item.msgIndex, true));
        }
        const topLine = document.createElement('div');
        topLine.className = 'team-flow-node-top';
        const mark = document.createElement('span');
        mark.className = 'team-flow-node-mark';
        mark.textContent = item.gateStatus === 'fuse_warning' || item.gateStatus === 'error' ? '!' : item.state === 'done' ? '✓' : item.state === 'active' ? '●' : item.state === 'paused' ? '⏸' : '○';
        topLine.append(mark);
        if (item.host) topLine.append(hostIcon(item.host));
        const nameSpan = document.createElement('span');
        nameSpan.className = 'team-flow-node-name';
        nameSpan.textContent = item.display_label || item.role_name || item.mention;
        topLine.append(nameSpan);
        appendTeamLevelBadge(topLine, item.level);
        if (item.verdict) {
          const vb = document.createElement('span');
          vb.className = 'team-flow-verdict ' + (item.verdict === 'REVISE' ? 'is-revise' : 'is-pass');
          vb.textContent = item.verdict === 'REVISE' ? '打回' : '通过';
          topLine.append(vb);
        }
        const subLine = document.createElement('div');
        subLine.className = 'team-flow-node-sub';
        appendTeamActionBadge(subLine, item.phase_label);
        const subLabel = document.createElement('span');
        subLabel.className = 'team-flow-node-subtext';
        subLabel.textContent = item.subtext || '';
        subLine.append(subLabel);
        nodeEl.append(topLine, subLine);
        trackChildren.push(nodeEl);
      }
      track.replaceChildren(...trackChildren);
      track.scrollLeft = restoreScroll;
      if ((sessionChanged || wasHidden) && restoreScroll > 0 && typeof requestAnimationFrame === 'function') {
        const expectedSid = sid;
        requestAnimationFrame(() => {
          if (!teamFlowTrackTouching && !track.hidden && track.dataset?.sessionId === expectedSid && track.scrollLeft === 0) {
            track.scrollLeft = restoreScroll;
          }
        });
      }
    }
  }

  if (!summaryKey) {
    if (!summary.hidden) summary.replaceChildren();
    summary.hidden = true;
    summary._flowKey = '';
  } else if (summaryKey !== summary._flowKey) {
    const fallbackTones = ['#2563eb', '#059669', '#7c3aed', '#d97757', '#0f766e', '#db2777', '#d97706', '#dc2626', '#ea580c'];
    const tones = new Map();
    for (const stat of [...model.roleTokenStats, ...model.roleDurationStats]) {
      const key = stat.agg_key || stat.role_id;
      if (!tones.has(key)) tones.set(key, stat.color || fallbackTones[tones.size % fallbackTones.length]);
    }
    const groups = [];
    if (model.roleTokenStats.length) groups.push(renderTeamFlowMetricGroup(model.roleTokenStats, 'token', tones, model.modelTokenStats));
    if (model.roleDurationStats.length) groups.push(renderTeamFlowMetricGroup(model.roleDurationStats, 'duration', tones, model.modelDurationStats));
    summary.hidden = false;
    summary._flowKey = summaryKey;
    summary.replaceChildren(...groups);
  }

  renderTeamWaterfallSlot(waterfall, sid);

  lastTeamFlowSessionId = sid;
  lastTeamFlowNodesKey = showTrack ? nodesKey : '';
  lastTeamFlowRenderKey = renderKey;
  keepBottomAfterTeamBarChange(bar, previousHidden, previousHeight);
}
