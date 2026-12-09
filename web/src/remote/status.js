// What the status bar says about a RelayConnection status (connection.js). Logic only; status-bar.js draws it.
//   tone:   'ok' | 'busy' | 'warn' | 'error'   (colour)
//   line:   "经中继连接 · 电脑名 · 已连接"
//   agent:  "电脑在线" / "电脑不在线" / "电脑状态未知"
//   detail: the explanation shown in the banner when something is wrong (null when all is well)
//   retry:  whether a "retry now" button makes sense

import { COPY } from './copy.js';

export function isRecoveryBuffered(status, now = Date.now()) {
  return !!status && status.recoveryUntil > now && !status.terminal
    && status.agentOnline !== false && status.reason !== 'offline' && status.reason !== 'quota';
}

export function connectionIndicator(status, now = Date.now()) {
  if (isRecoveryBuffered(status, now)) return 'loading';
  if (status.state === 'connected' && !status.recovering) return 'online';
  if (status.terminal || status.agentOnline === false || status.recoveryUntil
      || (status.state === 'waiting' && status.reason !== 'rekey')) return 'error';
  return null;
}

export function describeStatus(status, {agentName = null, now = Date.now()} = {}) {
  const name = status.agentName || agentName || COPY.computerFallback;
  const agent = status.agentOnline === true ? COPY.agentOnline : status.agentOnline === false ? COPY.agentOffline : COPY.agentUnknown;
  if (isRecoveryBuffered(status, now)) {
    return {tone: 'busy', line: `${COPY.via} · ${name} · ${COPY.state.recovering}`, agent, detail: null, retry: false};
  }
  let tone, detail = null;
  if (status.state === 'connected' && !status.recovering) tone = 'ok';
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
  if (connectionIndicator(status, now) === 'error') {
    tone = 'error';
    detail ??= COPY.reason.interrupted;
  }
  // The line itself says when the computer is known to be offline; "已连接" implies it is online.
  const label = status.agentOnline === false && status.state !== 'connected' ? COPY.agentOffline
    : status.recoveryUntil && tone === 'error' ? '连接中断' : COPY.state[status.state] ?? status.state;
  return {
    tone,
    line: `${COPY.via} · ${name} · ${label}`,
    agent,
    detail,
    retry: (status.state === 'waiting' && status.reason !== 'rekey')
      || (status.state === 'connecting' && Boolean(status.recoveryUntil)),
  };
}
