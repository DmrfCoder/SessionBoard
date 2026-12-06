// The relay status in the page: a line in the sidebar under the task counts ("经中继连接 · 电脑名 · 已连接",
// with a menu to retry or switch computers), and a banner across the top while something is wrong, so it
// is visible in the conversation view on a phone too. Text from status.js / copy.js.

import { COPY } from './copy.js';
import { h } from './dom.js';
import { describeStatus } from './status.js';

export function mountStatusBar(doc, connection, {records = [], active = null, onSwitch = () => {}, onForget = () => {}, showBanner = true, timers = globalThis} = {}) {
  const summary = h(doc, 'summary', {class: 'tatai-relay-line'});
  const agent = h(doc, 'div', {class: 'tatai-relay-agent'});
  const retry = h(doc, 'button', {class: 'subtle-button', type: 'button', text: COPY.retryNow, onclick: () => connection.nudge()});
  const menu = h(doc, 'div', {class: 'tatai-relay-menu'}, agent, retry);
  const others = records.filter((r) => r.agentId !== active?.agentId);
  if (others.length) {
    menu.append(h(doc, 'div', {class: 'tatai-relay-menu-title', text: COPY.switchComputer}),
      ...others.map((r) => h(doc, 'button', {class: 'subtle-button', type: 'button', text: r.agentName || COPY.computerFallback, onclick: () => onSwitch(r)})));
  }
  if (active) {
    menu.append(h(doc, 'button', {class: 'subtle-button tatai-forget', type: 'button', text: COPY.forgetComputer, onclick: () => onForget(active)}));
  }
  const box = h(doc, 'details', {class: 'tatai-relay', id: 'tatai-relay-status'}, summary, menu);
  const banner = showBanner ? h(doc, 'div', {class: 'tatai-relay-banner', role: 'status', hidden: true}) : null;
  const anchor = doc.querySelector('.brand .counts');
  if (anchor) anchor.after(box); else doc.body.prepend(box);
  if (banner) doc.body.prepend(banner);

  let graceTimer = null;
  const render = () => {
    if (graceTimer !== null) timers.clearTimeout(graceTimer);
    const remaining = connection.status.recoveryUntil - Date.now();
    graceTimer = remaining > 0 ? timers.setTimeout(render, remaining) : null;
    const view = describeStatus(connection.status, {agentName: active?.agentName});
    summary.textContent = view.line;
    box.dataset.tone = view.tone;
    agent.textContent = view.agent;
    retry.hidden = !view.retry;
    if (banner) {
      banner.dataset.tone = view.tone;
      banner.textContent = view.detail ?? '';
      banner.hidden = !view.detail;
    }
  };
  render();
  const unsubscribe = connection.subscribe(render);
  // The retry countdown in the banner.
  const timer = showBanner
    ? timers.setInterval(() => { if (connection.status.state === 'waiting') render(); }, 1000)
    : null;
  return () => {
    unsubscribe();
    if (graceTimer !== null) timers.clearTimeout(graceTimer);
    if (timer !== null) timers.clearInterval(timer);
    box.remove();
    banner?.remove();
  };
}
