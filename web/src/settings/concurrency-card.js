import {createLatestSettingsLoad, fetchConcurrencySettings, updateConcurrencySettings} from './api.js';
import {el, badge, noticeBox, errorMessage} from './dom.js';

const CODEX_PRESETS = [8, 12, 16, 24];
const AGY_PRESETS = [6, 8, 12, 16];
const MODE_LABELS = {
  expanded: '空闲全速',
  recovering: '平滑恢复中',
  steady: '平稳运行',
  throttled_load: 'CPU高负载缩容',
  throttled_pressure: '资源承压缩容',
  throttled_critical: '高负载保护',
  backoff_429: '上游限流退避',
  fixed: '固定上限',
};

export function createConcurrencySection({net, doc, onNotify}) {
  const latestLoad = createLatestSettingsLoad();
  const element = el(doc, 'div');
  element.hidden = true;
  let state = null;
  let draftCodex = 12;
  let draftAgy = 12;
  let saving = false;
  let error = '';

  async function refresh() {
    if (saving) return;
    const {signal, isCurrent} = latestLoad.start();
    try {
      const res = await fetchConcurrencySettings(net, {signal});
      if (!isCurrent() || !res.ok || res.data?.ok === false) return;
      state = res.data;
      draftCodex = Number(state.max_codex_bridges) || 12;
      draftAgy = Number(state.max_antigravity_turns) || 12;
      error = '';
      paint();
    } catch {
      // Keep last known snapshot on background failure.
    }
  }

  async function save(patch) {
    if (saving || !state) return;
    saving = true;
    error = '';
    paint();
    try {
      const res = await updateConcurrencySettings(net, patch);
      if (!res.ok || res.data?.ok === false) {
        throw new Error(res.status === 403
          ? '当前设备无权修改全局并发设置，请在主机端修改或授权'
          : errorMessage(res, '保存并发设置失败，请稍后重试'));
      }
      state = res.data;
      draftCodex = Number(state.max_codex_bridges) || draftCodex;
      draftAgy = Number(state.max_antigravity_turns) || draftAgy;
      onNotify?.(
        `并发上限已更新：Codex ${state.max_codex_bridges}（生效 ${state.effective_codex_total}）· Antigravity ${state.max_antigravity_turns}（生效 ${state.effective_antigravity_total}）`,
        'ok',
      );
    } catch (err) {
      error = err.message || '保存并发设置失败';
      onNotify?.(error, 'error');
    } finally {
      saving = false;
      paint();
    }
  }

  function renderLimitRow({label, field, currentVal, getDraft, setDraft, minLimit, maxLimit, presets, locked}) {
    const input = el(doc, 'input', {
      type: 'number',
      className: 'cn-input',
      attrs: {
        min: String(minLimit),
        max: String(maxLimit),
        step: '1',
        value: String(getDraft()),
        'aria-label': `${label} 最大并发上限`,
      },
      disabled: saving || locked,
      on: {
        input: (ev) => {
          const val = Number(ev.target.value);
          if (Number.isFinite(val)) setDraft(val);
        },
        keydown: (ev) => {
          if (ev.key === 'Enter') {
            save({[field]: Math.max(minLimit, Math.min(maxLimit, Math.round(getDraft())))});
          }
        },
      },
    });
    input.style.width = '72px';

    const presetButtons = presets.filter((val) => val >= minLimit && val <= maxLimit).map((val) => el(doc, 'button', {
      type: 'button',
      className: `cn-btn cn-btn-secondary${Number(currentVal) === val ? ' active' : ''}`,
      disabled: saving || locked,
      text: String(val),
      on: {click: () => { setDraft(val); save({[field]: val}); }},
    }));

    const row = el(doc, 'div', {className: 'cn-row'});
    row.style.display = 'flex';
    row.style.flexWrap = 'wrap';
    row.style.alignItems = 'center';
    row.style.gap = '8px';
    row.style.marginTop = '10px';
    row.append(
      el(doc, 'span', {className: 'cn-muted', text: `${label} 上限（${minLimit}–${maxLimit}）：`}),
      input,
      el(doc, 'button', {
        type: 'button',
        className: 'cn-btn cn-btn-primary',
        disabled: saving || locked,
        text: saving ? '保存中…' : '应用',
        on: {click: () => save({[field]: Math.max(minLimit, Math.min(maxLimit, Math.round(getDraft())))})},
      }),
      ...presetButtons,
    );
    return row;
  }

  function renderCard() {
    if (!state) return null;
    const minLimit = Number(state.min_limit) || 2;
    const maxLimit = Number(state.max_limit) || 32;
    const dynamic = state.dynamic_enabled !== false;
    const res = state.resource || {};
    const modeLabel = MODE_LABELS[res.mode] || (dynamic ? '动态调控' : '固定上限');
    const pressureText = res.mem_pressure === 'critical' ? '危急' : res.mem_pressure === 'warn' ? '偏高' : '正常';
    const memAvailable = typeof res.mem_available_gb === 'number'
      ? `可用 ${res.mem_available_gb} GB${typeof res.mem_total_gb === 'number' ? ` / ${res.mem_total_gb} GB` : ''}`
      : '';
    const memText = typeof res.mem_free_pct === 'number'
      ? `内存空闲率 ${res.mem_free_pct}%（${memAvailable ? `${memAvailable} · ` : ''}压力${pressureText}）`
      : typeof res.mem_available_gb === 'number'
        ? `可用内存 ${res.mem_available_gb} GB${typeof res.mem_total_gb === 'number' ? ` / ${res.mem_total_gb} GB` : ''}（压力${pressureText}）`
        : `内存压力${pressureText}`;
    const cpuDetails = [
      typeof res.cpu_idle_pct === 'number' ? `空闲 ${res.cpu_idle_pct}%` : '',
      `${res.cpu_count ?? '-'} 核`,
      `负载 ${res.load_1m ?? '-'}`,
    ].filter(Boolean).join(' · ');
    const cpuText = typeof res.cpu_busy_pct === 'number'
      ? `CPU 使用率 ${res.cpu_busy_pct}%（${cpuDetails}）`
      : `CPU 负载 ${res.load_1m ?? '-'} / ${res.cpu_count ?? '-'} 核`;
    const codexStatus = `Codex ${state.active_codex}/${state.effective_codex_total}${state.queued_codex ? `（排队 ${state.queued_codex}）` : ''}`;
    const agyStatus = `Antigravity ${state.active_antigravity ?? 0}/${state.effective_antigravity_total ?? state.max_antigravity_turns ?? 12}${state.queued_antigravity ? `（排队 ${state.queued_antigravity}）` : ''}`;
    const badgeTone = res.mode === 'throttled_critical' ? 'error'
      : (res.mode === 'throttled_load' || res.mode === 'throttled_pressure' || res.mode === 'backoff_429') ? 'warn'
        : 'ok';

    const modeBtn = (enabled, label) => el(doc, 'button', {
      type: 'button',
      className: `cn-seg-btn${dynamic === enabled ? ' active' : ''}`,
      disabled: saving || (Boolean(state.env_override) && Boolean(state.env_override_antigravity)),
      attrs: {'aria-pressed': dynamic === enabled},
      text: label,
      on: {click: () => { if (dynamic !== enabled) save({dynamic_enabled: enabled}); }},
    });

    const codexRow = renderLimitRow({
      label: 'Codex',
      field: 'max_codex_bridges',
      currentVal: state.max_codex_bridges,
      getDraft: () => draftCodex,
      setDraft: (v) => { draftCodex = v; },
      minLimit,
      maxLimit,
      presets: CODEX_PRESETS,
      locked: Boolean(state.env_override),
    });

    const agyRow = renderLimitRow({
      label: 'Antigravity',
      field: 'max_antigravity_turns',
      currentVal: state.max_antigravity_turns,
      getDraft: () => draftAgy,
      setDraft: (v) => { draftAgy = v; },
      minLimit,
      maxLimit: Number(state.max_limit_antigravity) || 24,
      presets: AGY_PRESETS,
      locked: Boolean(state.env_override_antigravity),
    });

    const poolText = Object.entries(state.provider_pools || {}).filter(([key, pool]) =>
      ['aiden', 'ark', 'official'].includes(key) && (pool.rate_limited || Number(pool.active_total ?? pool.active ?? 0) > 0))
      .map(([key, pool]) => {
        const active = Number(pool.active_total ?? pool.active ?? 0);
        const limit = pool.limit_total ?? pool.effective_limit ?? pool.limit ?? maxLimit;
        return `${{aiden: 'Aiden', ark: 'Ark', official: '官方'}[key]} ${active}/${limit}${pool.rate_limited ? '（限流退避）' : ''}`;
      }).join(' · ');
    const throttleText = dynamic && state.effective_codex_total < state.max_codex_bridges && res.throttle_reason
      ? `缩容原因：${res.throttle_reason}；Codex 生效总上限 ${state.effective_codex_total}，后台上限 ${state.effective_codex_worker ?? '-'}（配置总上限 ${state.max_codex_bridges}）。`
      : '';
    const envWarnings = [];
    if (state.env_override) envWarnings.push(`Codex 已由环境变量锁定为 ${state.env_override}`);
    if (state.env_override_antigravity) envWarnings.push(`Antigravity 已由环境变量锁定为 ${state.env_override_antigravity}`);

    return el(doc, 'div', {className: 'cn-card', dataset: {section: 'codex-concurrency'}},
      el(doc, 'div', {className: 'cn-card-head'},
        el(doc, 'div', {className: 'cn-card-title-group'},
          el(doc, 'h4', {className: 'cn-card-title', text: '动态并发调控（Codex / Antigravity）'}),
          badge(doc, `${modeLabel} · ${codexStatus} · ${agyStatus}`, badgeTone),
        ),
      ),
      el(doc, 'p', {
        className: 'cn-muted',
        text: '根据本机真实 CPU 使用率、系统内存余量与上游限流情况动态伸缩实际并发，不强杀在途任务；槽位满时只要前面任务仍在正常推进即自动持续排队，前台对话与主控按容量自动预留专用槽位，上游通道独立限流退避。',
      }),
      el(doc, 'p', {className: 'cn-muted', text: `${cpuText} · ${memText}${poolText ? ` · ${poolText}` : ''}`}),
      throttleText ? noticeBox(doc, throttleText, 'warn') : null,
      el(doc, 'div', {
        className: 'cn-segmented',
        attrs: {role: 'group', 'aria-label': '并发调控模式'},
      }, modeBtn(true, '按本机资源动态调控（推荐）'), modeBtn(false, '固定上限')),
      codexRow,
      agyRow,
      envWarnings.length ? noticeBox(doc, `${envWarnings.join('；')}，对应界面设置暂不生效。`, 'warn') : null,
      error ? el(doc, 'div', {attrs: {role: 'alert'}}, noticeBox(doc, error, 'error')) : null,
    );
  }

  function paint() {
    const card = renderCard();
    element.replaceChildren(...(card ? [card] : []));
    element.hidden = !card;
  }

  return {
    element,
    mount() { return refresh(); },
    refresh,
    destroy() { latestLoad.cancel(); },
  };
}
