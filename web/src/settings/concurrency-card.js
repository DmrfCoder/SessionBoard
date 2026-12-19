import {createLatestSettingsLoad, fetchConcurrencySettings, updateConcurrencySettings} from './api.js';
import {el, badge, noticeBox, errorMessage} from './dom.js';

const PRESETS = [6, 8, 12, 16];
const MODE_LABELS = {
  expanded: '空闲全速',
  recovering: '平滑恢复中',
  steady: '平稳运行',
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
  let draftLimit = 12;
  let saving = false;
  let error = '';

  async function refresh() {
    if (saving) return;
    const {signal, isCurrent} = latestLoad.start();
    try {
      const res = await fetchConcurrencySettings(net, {signal});
      if (!isCurrent() || !res.ok || res.data?.ok === false) return;
      state = res.data;
      draftLimit = Number(state.max_codex_bridges) || 12;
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
      draftLimit = Number(state.max_codex_bridges) || draftLimit;
      onNotify?.(`Codex 并发上限已更新为 ${state.max_codex_bridges}（当前生效 ${state.effective_codex_total}）`, 'ok');
    } catch (err) {
      error = err.message || '保存并发设置失败';
      onNotify?.(error, 'error');
    } finally {
      saving = false;
      paint();
    }
  }

  function renderCard() {
    if (!state) return null;
    const minLimit = Number(state.min_limit) || 2;
    const maxLimit = Number(state.max_limit) || 24;
    const dynamic = state.dynamic_enabled !== false;
    const res = state.resource || {};
    const modeLabel = MODE_LABELS[res.mode] || (dynamic ? '动态调控' : '固定上限');
    const pressureText = res.mem_pressure === 'critical' ? '危急' : res.mem_pressure === 'warn' ? '偏高' : '正常';
    const memText = typeof res.mem_available_gb === 'number'
      ? `可用内存 ${res.mem_available_gb} GB${typeof res.mem_total_gb === 'number' ? ` / ${res.mem_total_gb} GB` : ''}（压力${pressureText}）`
      : `内存压力${pressureText}`;
    const cpuText = `CPU 负载 ${res.load_1m ?? '-'} / ${res.cpu_count ?? '-'} 核`;
    const activeText = `当前生效上限 ${state.effective_codex_total}（活跃 ${state.active_codex}${state.queued_codex ? ` · 排队 ${state.queued_codex}` : ''}）`;
    const badgeTone = res.mode === 'throttled_critical' ? 'error'
      : (res.mode === 'throttled_pressure' || res.mode === 'backoff_429') ? 'warn'
        : 'ok';

    const modeBtn = (enabled, label) => el(doc, 'button', {
      type: 'button',
      className: `cn-seg-btn${dynamic === enabled ? ' active' : ''}`,
      disabled: saving || Boolean(state.env_override),
      attrs: {'aria-pressed': dynamic === enabled},
      text: label,
      on: {click: () => { if (dynamic !== enabled) save({dynamic_enabled: enabled}); }},
    });

    const limitInput = el(doc, 'input', {
      type: 'number',
      className: 'cn-input',
      attrs: {
        min: String(minLimit),
        max: String(maxLimit),
        step: '1',
        value: String(draftLimit),
        'aria-label': 'Codex 最大并发上限',
      },
      disabled: saving || Boolean(state.env_override),
      on: {
        input: (ev) => {
          const val = Number(ev.target.value);
          if (Number.isFinite(val)) draftLimit = val;
        },
        keydown: (ev) => {
          if (ev.key === 'Enter') save({max_codex_bridges: Math.max(minLimit, Math.min(maxLimit, Math.round(draftLimit)))});
        },
      },
    });
    limitInput.style.width = '76px';

    const presetButtons = PRESETS.map((val) => el(doc, 'button', {
      type: 'button',
      className: `cn-btn cn-btn-secondary${Number(state.max_codex_bridges) === val ? ' active' : ''}`,
      disabled: saving || Boolean(state.env_override),
      text: String(val),
      on: {click: () => { draftLimit = val; save({max_codex_bridges: val}); }},
    }));

    const controlsRow = el(doc, 'div', {className: 'cn-row'});
    controlsRow.style.display = 'flex';
    controlsRow.style.flexWrap = 'wrap';
    controlsRow.style.alignItems = 'center';
    controlsRow.style.gap = '8px';
    controlsRow.style.marginTop = '10px';
    controlsRow.append(
      el(doc, 'span', {className: 'cn-muted', text: `上限（${minLimit}–${maxLimit}）：`}),
      limitInput,
      el(doc, 'button', {
        type: 'button',
        className: 'cn-btn cn-btn-primary',
        disabled: saving || Boolean(state.env_override),
        text: saving ? '保存中…' : '应用',
        on: {click: () => save({max_codex_bridges: Math.max(minLimit, Math.min(maxLimit, Math.round(draftLimit)))})},
      }),
      ...presetButtons,
    );

    return el(doc, 'div', {className: 'cn-card', dataset: {section: 'codex-concurrency'}},
      el(doc, 'div', {className: 'cn-card-head'},
        el(doc, 'div', {className: 'cn-card-title-group'},
          el(doc, 'h4', {className: 'cn-card-title', text: 'Codex 动态并发调控'}),
          badge(doc, `${modeLabel} · ${activeText}`, badgeTone),
        ),
      ),
      el(doc, 'p', {
        className: 'cn-muted',
        text: '根据本机 CPU 负载、内存压力与上游限流情况动态伸缩实际并发，不强杀在途任务；槽位满时只要前面任务仍在正常推进即自动持续排队，前台对话始终保留 2 个专用槽位。',
      }),
      el(doc, 'p', {className: 'cn-muted', text: `${cpuText} · ${memText}`}),
      el(doc, 'div', {
        className: 'cn-segmented',
        attrs: {role: 'group', 'aria-label': 'Codex 并发模式'},
      }, modeBtn(true, '按本机资源动态调控（推荐）'), modeBtn(false, '固定上限')),
      controlsRow,
      state.env_override
        ? noticeBox(doc, `当前已通过环境变量强制锁定并发上限为 ${state.env_override}，界面设置暂不生效。`, 'warn')
        : null,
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
