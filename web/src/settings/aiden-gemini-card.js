import {createLatestSettingsLoad, fetchTeamAidenGemini, updateTeamAidenGemini} from './api.js';
import {el, badge, noticeBox, errorMessage} from './dom.js';

const LOCAL = '本地 Antigravity（默认）';
const GATEWAY = 'Aiden 网关（gemini-4-neon）';
const UPDATE_EVENT = 'tatai:team-aiden-gemini-updated';
const SWITCH_ERROR = '切换编队 Gemini 路由失败，请稍后重试';
const states = new WeakMap();

export function createTeamAidenGeminiSection({net, doc, onNotify, onChange}) {
  // Tabs have separate request wrappers but share the selected computer's transport.
  const key = net.transport || net;
  if (!states.has(key)) {
    states.set(key, {status: null, pending: false, settledUntil: 0, revision: 0, error: '', listeners: new Set()});
  }
  const state = states.get(key);
  const latestLoad = createLatestSettingsLoad();
  const element = el(doc, 'div');
  element.hidden = true;

  function publish() {
    for (const listener of state.listeners) listener();
  }

  async function refresh() {
    if (state.pending || Date.now() < state.settledUntil) return;
    const {signal, isCurrent} = latestLoad.start();
    const revision = state.revision;
    try {
      const res = await fetchTeamAidenGemini(net, {signal});
      if (!isCurrent() || revision !== state.revision) return;
      if (!res.ok && res.status !== 404) return;
      const next = res.ok && typeof res.data?.enabled === 'boolean' ? res.data : null;
      const previous = state.status;
      state.status = next;
      if (next?.enabled !== previous?.enabled || next?.available !== previous?.available || next?.reason !== previous?.reason) {
        publish();
      }
    } catch {
      // Keep the last known state on a failed background read.
    }
  }

  async function select(enabled) {
    const previous = state.status;
    if (!previous || state.pending || enabled === previous.enabled || (enabled && previous.available === false)) return;
    state.revision++;
    state.pending = true;
    state.error = '';
    state.status = {...previous, enabled};
    publish();
    let saved = false;
    try {
      const res = await updateTeamAidenGemini(net, enabled);
      if (!res.ok || res.data?.ok === false) {
        throw new Error(res.status === 403
          ? '当前设备无权修改全局设置，请在主机端修改或授权'
          : errorMessage(res, SWITCH_ERROR));
      }
      state.status = {...previous, enabled, ...res.data};
      state.settledUntil = Date.now() + 5000;
      saved = true;
    } catch (error) {
      state.status = previous;
      state.error = error.message || SWITCH_ERROR;
    } finally {
      state.pending = false;
      publish();
    }
    if (saved) {
      const view = doc.defaultView || globalThis;
      if (typeof view.CustomEvent === 'function') {
        view.dispatchEvent?.(new view.CustomEvent(UPDATE_EVENT, {detail: state.status}));
      }
      onNotify?.(`编队 Gemini 路由已切换为 ${enabled ? GATEWAY : LOCAL}`, 'ok');
    } else {
      onNotify?.(state.error, 'error');
    }
  }

  function renderCard() {
    if (!state.status) return null;
    const {enabled, available, reason} = state.status;
    const unavailable = available === false;
    const active = enabled && !unavailable;
    const title = '编队 Gemini 路由（Aiden 网关）';
    const button = (value, label) => el(doc, 'button', {
      type: 'button',
      className: `cn-seg-btn${enabled === value ? ' active' : ''}`,
      disabled: state.pending || (value && unavailable),
      attrs: {'aria-pressed': enabled === value},
      dataset: {aidenGemini: value ? 'on' : 'off'},
      text: state.pending && enabled === value ? '切换中…' : label,
      on: {click: () => select(value)},
    });
    return el(doc, 'div', {className: 'cn-card', dataset: {section: 'team-aiden-gemini'}},
      el(doc, 'div', {className: 'cn-card-head'},
        el(doc, 'div', {className: 'cn-card-title-group'},
          el(doc, 'h4', {className: 'cn-card-title', text: title}),
          badge(doc, unavailable ? '本机未配置 Aiden' : active ? 'Aiden 网关 · gemini-4-neon' : LOCAL,
            unavailable ? 'muted' : active ? 'ok' : 'info'),
        ),
      ),
      el(doc, 'p', {
        className: 'cn-muted',
        text: '开启后，编队内所有 Gemini 角色（包括主控、规划审查和只读调研）在运行时优先使用本机 Aiden 网关的 gemini-4-neon。角色模板保持原配置。Aiden 不可用或 24 小时额度不足时自动回退到本地 Antigravity。',
      }),
      el(doc, 'div', {
        className: 'cn-segmented',
        attrs: {role: 'group', 'aria-label': title, 'aria-busy': state.pending},
      }, button(false, LOCAL), button(true, GATEWAY)),
      unavailable ? noticeBox(doc, reason || '本机 Aiden 网关当前不可用。', 'warn') : null,
      state.error ? el(doc, 'div', {attrs: {role: 'alert'}}, noticeBox(doc, state.error, 'error')) : null,
    );
  }

  function paint() {
    const card = renderCard();
    element.replaceChildren(...(card ? [card] : []));
    element.hidden = !card;
    onChange?.(state.status);
  }

  return {
    element,
    mount() {
      state.listeners.add(paint);
      paint();
      return refresh();
    },
    refresh,
    destroy() {
      latestLoad.cancel();
      state.listeners.delete(paint);
    },
  };
}
