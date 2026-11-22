// What the status bar says about a RelayConnection status (connection.js). Logic only; status-bar.js draws it.
//   tone:   'ok' | 'busy' | 'warn' | 'error'   (colour)
//   line:   "经中继连接 · 电脑名 · 已连接"
//   agent:  "电脑在线" / "电脑不在线" / "电脑状态未知"
//   detail: the explanation shown in the banner when something is wrong (null when all is well)
//   retry:  whether a "retry now" button makes sense

import { COPY } from './copy.js';

export function describeStatus(status, {agentName = null, now = Date.now()} = {}) {
  const name = status.agentName || agentName || COPY.computerFallback;
  const agent = status.agentOnline === true ? COPY.agentOnline : status.agentOnline === false ? COPY.agentOffline : COPY.agentUnknown;
  let tone, detail = null;
  if (status.state === 'connected') tone = 'ok';
  else if (status.state === 'stopped') {
    tone = 'error';
    detail = COPY.reason[status.reason] ?? COPY.reason.stopped;
  } else if (status.reason) {
    tone = status.reason === 'rekey' || status.reason === 'interrupted' ? 'busy' : 'warn';
    detail = COPY.reason[status.reason] ?? COPY.reason.interrupted;
    if (status.state === 'waiting' && status.retryAt && status.reason !== 'rekey') {
      const seconds = Math.max(0, Math.round((status.retryAt - now) / 1000));
      if (seconds > 0) detail += `（${COPY.retryIn(seconds)}）`;
    }
  } else tone = 'busy';
  // The line itself says when the computer is known to be offline; "已连接" implies it is online.
  const label = status.agentOnline === false && status.state !== 'connected' ? COPY.agentOffline : COPY.state[status.state] ?? status.state;
  return {
    tone,
    line: `${COPY.via} · ${name} · ${label}`,
    agent,
    detail,
    retry: status.state === 'waiting' && status.reason !== 'rekey',
  };
}
