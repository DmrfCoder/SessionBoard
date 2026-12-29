import {el, tr} from '../settings/dom.js';
import {ZH_CN} from '../i18n/zh-CN.js';

const API = '/api/schedules';
const STATES = ['active', 'paused', 'paused_error', 'callback_pending', 'completed'];
const TARGETS = ['session_followup', 'new_session', 'script_check'];
const KINDS = ['once', 'cron', 'interval'];
const HOSTS = ['codex', 'claude', 'antigravity'];
const CONDITIONS = ['exit_nonzero', 'stdout_regex', 'stderr_regex', 'output_regex'];
const UNITS = {seconds: 1, minutes: 60, hours: 3600};
const CRON_PRESETS = {daily: '0 9 * * *', weekdays: '0 9 * * 1-5', weekly: '0 9 * * 1', hourly: '0 * * * *'};

function wallTime(seconds, zone) {
  if (seconds == null || !Number.isFinite(seconds)) return '';
  let date = new Date(Math.floor(seconds * 1000));
  let timeZone = zone || undefined;
  // Python accepts fixed offsets, including on browsers whose Intl only accepts named zones.
  const offset = /^([+-])(\d{2}):(\d{2})(?::(\d{2}))?$/.exec(zone || '');
  if (offset) {
    const shift = Number(offset[2]) * 3600 + Number(offset[3]) * 60 + Number(offset[4] || 0);
    date = new Date(date.getTime() + shift * 1000 * (offset[1] === '+' ? 1 : -1));
    timeZone = 'UTC';
  }
  const format = timeZone => new Intl.DateTimeFormat('en-GB', {
    timeZone, year: 'numeric', month: '2-digit', day: '2-digit',
    hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23',
  });
  let formatter;
  try {
    formatter = format(timeZone);
  } catch {
    return ''; // Let the server validate a timezone the browser cannot format.
  }
  const p = Object.fromEntries(formatter.formatToParts(date).map(({type, value}) => [type, value]));
  return `${p.year}-${p.month}-${p.day}T${p.hour}:${p.minute}:${p.second}`;
}

export function createSchedules({
  net, i18n, document: doc = globalThis.document, isGuest = () => false, previewDelay = 300,
} = {}) {
  const t = (key, vars) => tr(i18n, `schedules.${key}`, vars, ZH_CN.schedules[key] ?? key);
  const node = (tag, opts, ...children) => el(doc, tag, opts, ...children);
  const btn = (key, click, tone = 'secondary', opts = {}) => node('button', {
    type: 'button', className: `cn-btn cn-btn-${tone}`, text: t(key), on: {click}, ...opts,
  });
  const group = (...children) => node('div', {className: 'schedules-actions'}, ...children);
  const muted = text => node('p', {className: 'cn-muted', text});
  const notice = (role = 'status') => node('p', {className: 'schedules-notice', attrs: {role}});
  const tag = (key, tone = key) => node('span', {className: 'schedules-tag', text: t(key), dataset: {tone}});
  function titledTime(ts, zone) {
    if (ts == null) return '—';
    const local = wallTime(ts, zone);
    if (!local) return new Date(ts * 1000).toISOString();
    const offset = Date.parse(local + 'Z') / 1000 - Math.floor(ts);
    const magnitude = Math.abs(offset);
    const pad = number => String(number).padStart(2, '0');
    const hours = pad(Math.floor(magnitude / 3600));
    const minutes = pad(Math.floor(magnitude / 60) % 60);
    const seconds = magnitude % 60 ? `:${pad(magnitude % 60)}` : '';
    return `${local.replace('T', ' ')} (UTC${offset < 0 ? '−' : '+'}${hours}:${minutes}${seconds})`;
  }
  const compactInterval = value => {
    if (value % 3600 === 0) return t('everyHours', {count: value / 3600});
    if (value % 60 === 0) return t('everyMinutes', {count: value / 60});
    return t('everySeconds', {count: value});
  };

  let hooks = {};
  let dialog, title, body, view, timezone, summaryRequest, summaryTimer, activeTransport, unsubscribe;
  let statusFilter = '', sessionFilter = '', rootRunId = '', jobKind = '', opener;
  let detailSignature = '', detailTransport, detailTimer;
  const pendingWatches = new Map();
  const guest = () => Boolean(isGuest() || hooks.isGuest?.());
  const current = v => Boolean(dialog && view === v && v.transport === net.transport && !guest());
  const canScheduleSession = task => Boolean(!guest() && task?.session_id && !task.is_draft_creating &&
    !task.is_repo_integrator && task.provider !== 'trae' && task.host !== 'trae');
  const sessionOptions = () => (hooks.sessions?.() || []).filter(canScheduleSession).map(task => [
    task.session_id, hooks.sessionTitle?.(task) || task.title || task.session_id,
  ]);

  async function request(path, {method = 'GET', data, signal} = {}) {
    const options = {method, cache: 'no-store', signal};
    if (method !== 'GET') {
      options.headers = {'Content-Type': 'application/json'};
      options.body = JSON.stringify(data ?? {});
    }
    const response = await net.request(path, options);
    const result = await response.json().catch(() => null);
    if (!response.ok || !result || result.ok === false) {
      throw new Error(result?.error || t('requestFailed', {status: response.status}));
    }
    return result;
  }

  function updateBadge(summary) {
    const button = doc.getElementById('open-schedules');
    const badge = doc.getElementById('schedules-badge');
    if (!button || !badge) return;
    const errors = (Number(summary?.paused_error) || 0) + (Number(summary?.callback_pending) || 0);
    const active = Number(summary?.active) || 0;
    const watching = Number(summary?.watching) || 0;
    const count = errors || Math.max(active, watching);
    const base = count ? t(errors ? 'badgeErrors' : 'badgeActive', {count}) : t('title');
    const label = watching ? `${base} · 守望中 ${watching}` : base;
    button.hidden = guest();
    button.title = label;
    button.setAttribute('aria-label', label);
    badge.hidden = button.hidden || count <= 0;
    badge.textContent = count > 99 ? '99+' : String(count);
    badge.dataset.tone = errors ? 'error' : watching ? 'watching' : 'neutral';
  }

  async function refreshSummary() {
    if (guest() || doc.hidden || summaryRequest) return;
    const controller = summaryRequest = new AbortController();
    try {
      const {schedules} = await request('/api/summary', {signal: controller.signal});
      if (summaryRequest === controller) updateBadge(schedules);
    } catch {
      // Older boards and temporarily disconnected peers can still render the entry.
    } finally {
      if (summaryRequest === controller) summaryRequest = null;
    }
  }

  function applySummary(summary) {
    if (!summary) return;
    summaryRequest?.abort();
    summaryRequest = null;
    updateBadge(summary);
  }

  function syncSessionButton(task) {
    const button = doc.getElementById('session-schedule-btn');
    if (!button) return;
    button.hidden = !canScheduleSession(task);
    button.title = t('sessionEntry');
    button.setAttribute('aria-label', button.title);
  }

  const watchTag = (text, tone, title) => node('span', {
    className: 'async-watch-tag', text, title, dataset: {tone},
  });

  const isPeriodicWatch = watch => watch.mode === 'periodic' ||
    (watch.job_kind === 'async_watch' && watch.target_kind === 'session_followup' && watch.schedule_kind === 'interval');
  const callbackTone = watch => watch.status !== 'callback_pending' ? '' :
    watch.pending_callback?.status === 'dead_letter' || watch.pending_callback?.wait_reason === 'checkpoint_blocked'
      ? 'error' : 'warning';
  const redeliverData = watch => ({
    ...(watch.pending_callback?.needs_confirm_unarchive ? {allow_unarchive: true} : {}),
    ...(watch.pending_callback?.needs_confirm_restore_worktree ? {allow_restore_worktree: true} : {}),
  });
  const redeliverLabel = watch => watch.pending_callback?.needs_confirm_unarchive
    ? watch.pending_callback?.needs_confirm_restore_worktree ? 'confirmBothRedeliver' : 'confirmUnarchiveRedeliver'
    : watch.pending_callback?.needs_confirm_restore_worktree ? 'confirmRestoreRedeliver' : 'redeliver';
  function callbackDetails(watch) {
    if (watch.status !== 'callback_pending') return null;
    const callback = watch.pending_callback || {};
    return node('div', {className: 'async-watch-callback', attrs: {role: callbackTone(watch) === 'error' ? 'alert' : 'status'}},
      callback.excerpt ? node('p', {className: 'async-watch-excerpt', text: callback.excerpt}) : null,
      callback.last_error ? node('p', {className: 'async-watch-error', text: callback.last_error}) : null,
      callback.wait_reason ? muted(callback.wait_reason) : null,
      muted(t('callbackAttempts', {count: callback.attempt_count ?? 0, max: callback.max_attempts ?? 5})),
      ['unconfigured', 'not_configured', 'not_ready', 'disabled', 'unavailable'].includes(callback.feishu_notify_status)
        ? muted(t('feishuUnconfigured')) : null,
    );
  }

  const limitPauseReason = watch => watch.status === 'paused' &&
    ['limit_expired', 'limit_wakeups', 'limit_stalled'].includes(watch.paused_by || watch.watch_meta?.paused_by)
    ? watch.paused_by || watch.watch_meta?.paused_by : '';
  const watchStatusTag = watch => {
    if (watch.status === 'callback_pending') return watchTag(t(callbackTone(watch) === 'error' ? 'callback_pending' : 'callbackQueued'), callbackTone(watch));
    if (watch.checking_now === true && watch.status === 'active') return node('span', {
      className: 'async-watch-tag async-watch-checking', text: t('watchChecking'),
      attrs: {role: 'status', 'aria-atomic': 'true'},
    });
    const reason = limitPauseReason(watch);
    return reason ? watchTag(t(reason), 'warning') : watchTag(
      watch.status === 'paused_error' ? t('watchProbeError') : watch.status === 'active' ? t('watchActive') : t(watch.status),
      watch.status === 'paused_error' ? 'error' : watch.status === 'active' ? 'watching' : 'paused');
  };

  function remainingWatchTime(expiresAt, now, kind) {
    const minutes = Math.ceil((expiresAt - now) / 60);
    if (minutes <= 0) return kind ? t(kind + 'Expired') : '已到超时上限';
    const hours = Math.floor(minutes / 60);
    const mins = minutes % 60;
    const time = hours ? hours + 'h' + (mins ? ' ' + mins + 'm' : '') : mins + 'm';
    return kind ? t(kind + 'Remaining', {time}) : `距超时 ${time}`;
  }

  function nextWatchCheckTime(nextRunAt, now) {
    const remaining = Math.ceil(nextRunAt - now);
    if (remaining <= 0) return '即将复查';
    if (remaining < 60) return `${remaining}s 后复查`;
    const minutes = Math.ceil(remaining / 60), hours = Math.floor(minutes / 60), mins = minutes % 60;
    return `${hours ? hours + 'h' + (mins ? ' ' + mins + 'm' : '') : mins + 'm'} 后复查`;
  }

  function watchCheckHistory(watch) {
    const checks = watch.recent_checks ?? watch.watch_meta?.recent_checks;
    if (!Array.isArray(checks) || !checks.length) return null;
    const recent = checks.slice(-10).reverse();
    return node('details', {className: 'async-watch-check-history', dataset: {watchId: watch.job_id}},
      node('summary', {text: t('watchCheckHistory', {count: recent.length})}),
      node('ol', {}, ...recent.map(check => {
        const time = Number.isFinite(check.at) ? titledTime(check.at, watch.timezone) : '';
        const outcome = ['still_waiting', 'done', 'completed', 'error', 'expired', 'visible', 'report', 'needs_human'].includes(check.outcome)
          ? t('watchOutcome_' + check.outcome) : check.outcome || t('watchOutcome_visible');
        return node('li', {},
          time ? node('time', {text: time, attrs: {datetime: new Date(check.at * 1000).toISOString()}}) : null,
          watchTag(outcome, check.outcome === 'error' ? 'error' : check.outcome === 'needs_human' ? 'warning' : undefined),
          node('span', {className: 'async-watch-check-summary', text: String(check.summary || '').slice(0, 240)}));
      })));
  }

  function periodicWatchDetails(watch, deadlines) {
    const meta = watch.watch_meta ?? watch;
    const count = watch.check_count ?? meta.check_count ?? 0;
    const at = watch.last_check_at ?? meta.last_check_at;
    const excerpt = watch.last_check_excerpt ?? meta.last_check_excerpt;
    const segments = [t('watchChecked', {count})];
    if (Number.isFinite(at)) segments.push(t('watchLatest', {time: wallTime(at, watch.timezone).slice(11, 16) || titledTime(at, watch.timezone), excerpt: String(excerpt || '—').slice(0, 240)}));
    else if (excerpt) segments.push(excerpt);
    if (watch.status === 'active' && Number.isFinite(watch.next_run_at)) {
      const next = node('span');
      deadlines.push([next, watch.next_run_at, 'periodic']);
      segments.push(next);
    }
    const limits = [];
    if (Number.isFinite(watch.expires_at)) {
      const stage = node('span');
      deadlines.push([stage, watch.expires_at, 'stage']);
      limits.push(stage);
    }
    if (Number.isFinite(watch.chain_expires_at) && watch.chain_expires_at > (watch.expires_at || 0) + 60) {
      const chain = node('span');
      deadlines.push([chain, watch.chain_expires_at, 'chain']);
      limits.push(chain);
    }
    const error = watch.last_error || (watch.status !== 'active' ? meta.paused_reason : '');
    return node('div', {className: 'async-watch-info'},
      node('p', {className: 'async-watch-progress', title: t('watchPeriodicHelp')},
        ...segments.flatMap((part, index) => index ? [' · ', part] : [part])),
      limits.length ? node('p', {className: 'async-watch-progress'},
        ...limits.flatMap((part, index) => index ? [' · ', part] : [part])) : null,
      error ? node('p', {className: 'async-watch-error', text: error}) : null,
      watchCheckHistory(watch));
  }

  function watchDetails(watch, deadlines, budget, {showCadence = false} = {}) {
    if (isPeriodicWatch(watch)) return periodicWatchDetails(watch, deadlines);
    const meta = watch.watch_meta ?? watch;
    const ids = meta.external_ids || [];
    const expiry = node('span');
    const dual = Number.isFinite(watch.chain_expires_at) && watch.chain_expires_at > (watch.expires_at || 0) + 60;
    const chainExpiry = dual ? node('span') : null;
    if (Number.isFinite(watch.expires_at)) deadlines.push([expiry, watch.expires_at, dual ? 'stage' : undefined]);
    if (dual) deadlines.push([chainExpiry, watch.chain_expires_at, 'chain']);
    let cadence = null;
    if (showCadence) {
      if (watch.interval_seconds > 0) cadence = `${compactInterval(watch.interval_seconds)}检查`;
      else if (watch.status === 'active' && Number.isFinite(watch.next_run_at)) {
        cadence = node('span');
        deadlines.push([cadence, watch.next_run_at, 'check']);
      }
    }
    const segments = [cadence, `已查 ${meta.check_count ?? 0} 次`,
      watch.max_wakeups ? `唤醒 ${budget}/${watch.max_wakeups}` : null,
      Number.isFinite(watch.expires_at) ? expiry : null, chainExpiry].filter(Boolean);
    const progress = segments.flatMap((segment, index) => index ? [' · ', segment] : [segment]);
    const extraIds = ids.length > 4 ? node('details', {className: 'async-watch-extra-ids'},
      node('summary', {text: `另有 ${ids.length - 4} 个`}),
      group(...ids.slice(4).map(id => watchTag(id))),
    ) : null;
    const excerpt = watch.status === 'paused_error'
      ? watch.last_error || meta.paused_reason || meta.last_check_excerpt
      : watch.status === 'active' && (watch.consecutive_failures || 0) > 0 && watch.last_error
        ? `探针异常（连续 ${watch.consecutive_failures} 次）：${watch.last_error}`
        : (watch.status !== 'active' && meta.paused_reason) || meta.last_check_excerpt;
    return node('div', {className: 'async-watch-info'},
      ids.length ? group(...ids.slice(0, 4).map(id => watchTag(id)), extraIds) : null,
      node('p', {className: 'async-watch-progress', title: watch.mode === 'predicate' || watch.interval_seconds > 0
        ? '满足条件后会立刻唤醒会话并结束守望；「距超时」仅表示最长等待上限'
        : '到达复查时间后自动唤醒会话；「距超时」仅表示本链路最长等待上限'}, ...progress),
      excerpt ? node('p', {className: 'async-watch-excerpt', text: excerpt}) : null,
      watchCheckHistory(watch),
    );
  }

  function tickWatchDeadlines(deadlines, now = Date.now() / 1000) {
    for (const [label, expiresAt, kind] of deadlines) {
      const remaining = Math.max(0, Math.ceil(expiresAt - now));
      const text = kind === 'periodic' ? t(remaining ? 'watchNext' : 'watchNextDue', {time:
        remaining < 60 ? `${remaining}s` : remaining < 3600 ? `${Math.ceil(remaining / 60)}m` : `${Math.ceil(remaining / 3600)}h`})
        : kind === 'check' ? nextWatchCheckTime(expiresAt, now) : remainingWatchTime(expiresAt, now, kind);
      if (label.textContent !== text) label.textContent = text;
    }
  }

  function syncSessionWatches(task, refreshSessions) {
    const container = doc.getElementById('detail-watches');
    if (!container) return;
    const watches = guest() ? [] : task?.async_watches || [];
    const signature = watches.length ? JSON.stringify([task.session_id, watches]) : '';
    if (detailSignature === signature && detailTransport === net.transport) return;
    detailSignature = signature;
    const transport = detailTransport = net.transport;
    clearInterval(detailTimer);
    container.hidden = !watches.length;
    const deadlines = [];
    const openHistories = new Set([...container.querySelectorAll('details[open]')]
      .map(detail => detail.dataset.watchId).filter(Boolean));
    container.replaceChildren(...watches.map(watch => {
      const active = watch.status === 'active';
      const errored = watch.status === 'paused_error';
      const limitPaused = Boolean(limitPauseReason(watch));
      const message = node('p', {className: 'async-watch-error', attrs: {role: 'alert'}});
      const actions = group();
      const mutationButtons = [];
      const action = (key, text, data = {}, tone = 'secondary') => btn(key, async () => {
        const existing = pendingWatches.get(watch.job_id);
        if (guest() || net.transport !== transport || !container.contains(actions) ||
          (existing && existing.transport === transport)) return;
        const pending = {transport};
        pendingWatches.set(watch.job_id, pending);
        message.textContent = '';
        for (const button of mutationButtons) button.disabled = true;
        try {
          await request(`${API}/${encodeURIComponent(watch.job_id)}/${key}`, {method: 'POST', data});
          if (net.transport === transport) {
            await refreshSessions?.();
            void refreshSummary();
            if (view?.key === 'title') await showList();
          }
        } catch (error) {
          if (container.contains(actions)) message.textContent = error.message;
        } finally {
          if (pendingWatches.get(watch.job_id) === pending) pendingWatches.delete(watch.job_id);
          for (const button of mutationButtons) button.disabled = false;
        }
      }, limitPaused && key === 'extend' ? 'primary' : tone, {text});
      mutationButtons.push(
        ...(watch.status === 'callback_pending' ? [
          action('redeliver', t(redeliverLabel(watch)), redeliverData(watch), 'primary'),
          action('transfer', t('transfer'), {new_session: true}),
        ] : [limitPaused ? action('extend', t('extendContinue')) : active ? action('run-now', t('watchRunNow')) : action('resume', t('watchResume'))]),
        ...(active || (errored && watch.can_extend !== false) ? [action('extend', t('extend'))] : []),
        action('delete', limitPaused ? t('endWatch') : t('watchDelete')),
      );
      actions.append(...mutationButtons,
        btn('chain', () => open({
          rootRunId: watch.root_run_id, jobKind: 'async_watch',
          sessionId: watch.root_run_id ? undefined : task.session_id,
        }), 'secondary', {text: t('watchChain')}),
      );
      return node('article', {className: 'detail-watch-card', dataset: {tone: callbackTone(watch) || (limitPaused ? 'warning' : errored ? 'error' : '')}},
        group(node('strong', {text: watch.name}),
          watchTag(isPeriodicWatch(watch) ? t('periodicWatch') : watch.mode === 'observe' ? '状态观测' : watch.mode === 'session' ? '会话守望' : watch.mode === 'predicate' ? '条件守望' : '定时复查'),
          watchStatusTag(watch),
          watch.stage ? watchTag(watch.stage) : null),
        watchDetails(watch, deadlines, watch.chain_wakeups ?? watch.wakeup_count ?? 0, {showCadence: true}),
        callbackDetails(watch), actions, message,
      );
    }));
    for (const history of container.querySelectorAll('.async-watch-check-history')) {
      history.open = openHistories.has(history.dataset.watchId);
    }
    tickWatchDeadlines(deadlines);
    if (deadlines.length) detailTimer = setInterval(() => tickWatchDeadlines(deadlines), 1000);
  }

  function bindBoard(nextHooks) {
    hooks = nextHooks;
    const button = doc.getElementById('open-schedules');
    if (!button) return;
    button.addEventListener('click', openFromBoard);
    updateBadge();
    if (guest()) return;
    activeTransport = net.transport;
    unsubscribe = hooks.computers?.subscribe?.(() => {
      if (activeTransport === net.transport) return;
      activeTransport = net.transport;
      close();
      syncSessionWatches(null);
      statusFilter = sessionFilter = '';
      timezone = undefined;
      summaryRequest?.abort();
      summaryRequest = null;
      updateBadge();
      void refreshSummary();
    });
    doc.addEventListener('visibilitychange', refreshSummary);
    summaryTimer = setInterval(refreshSummary, 30000);
    void refreshSummary();
  }

  function openFromBoard() {
    return open();
  }

  function stopView() {
    view?.controller.abort();
    view?.cleanup?.();
    view = null;
  }

  function open({sessionId, rootRunId: root = '', jobKind: kind = ''} = {}) {
    if (guest()) return;
    if (!dialog) {
      const root = doc.getElementById('console-modal-root') || doc.body;
      if (!root) return;
      opener = doc.activeElement;
      title = node('h2', {id: 'schedules-title', className: 'cn-modal-title', attrs: {tabindex: '-1'}});
      const closeButton = btn('close', close, 'secondary', {
        className: 'cn-icon-close', text: '×', attrs: {'aria-label': t('close')},
      });
      body = node('div', {className: 'cn-modal-body schedules-body'});
      dialog = node('dialog', {
        id: 'schedules-dialog', className: 'cn-modal schedules-dialog', attrs: {'aria-labelledby': 'schedules-title'},
        on: {
          cancel(event) { event.preventDefault(); close(); },
          click(event) { if (event.target === dialog) close(); },
        },
      }, node('div', {className: 'cn-modal-header'}, title, closeButton), body);
      root.append(dialog);
      dialog.showModal();
    }
    const previouslyScoped = rootRunId || jobKind;
    rootRunId = root;
    jobKind = kind;
    if (root || kind || sessionId || previouslyScoped) {
      statusFilter = '';
      sessionFilter = root ? '' : sessionId || '';
    }
    if (sessionId && !root && !kind) return showEditor({sessionId});
    return showList();
  }

  function close(restoreFocus = true) {
    stopView();
    if (!dialog) return;
    dialog.close();
    dialog.remove();
    dialog = title = body = null;
    if (restoreFocus && !opener?.hidden) opener?.focus?.();
    opener = null;
  }

  function destroy() {
    close(false);
    syncSessionWatches(null);
    clearInterval(summaryTimer);
    summaryRequest?.abort();
    summaryRequest = null;
    unsubscribe?.();
    doc.removeEventListener('visibilitychange', refreshSummary);
    doc.getElementById('open-schedules')?.removeEventListener('click', openFromBoard);
  }

  function startView(key, back, vars) {
    stopView();
    const v = view = {key, transport: net.transport, controller: new AbortController(), message: notice('alert')};
    v.get = path => request(path, {signal: v.controller.signal});
    title.textContent = t(key, vars);
    body.replaceChildren(...(back ? [group(btn('back', back)), v.message] : [v.message]));
    body.scrollTop = 0;
    title.focus();
    return v;
  }

  async function mutate(v, button, path, method, data, complete) {
    if (!current(v) || v.busy) return;
    v.busy = button.disabled = true;
    v.message.textContent = '';
    try {
      const result = await request(path, {method, data, signal: v.controller.signal});
      if (current(v)) await complete(result);
    } catch (error) {
      if (current(v)) v.message.textContent = error.message;
    } finally {
      v.busy = button.disabled = false;
    }
  }

  function selectInput(options, value, name, attrs) {
    const select = node('select', {name, attrs});
    fillOptions(select, options, value);
    return select;
  }

  function fillOptions(select, options, value) {
    select.replaceChildren(...options.map(([key, label]) => node('option', {value: key, text: label})));
    select.value = value ?? options[0]?.[0] ?? '';
  }

  const optionsOf = keys => keys.map(key => [key, t(key)]);
  const preserveOption = (options, value) => value && !options.some(([id]) => id === value)
    ? [...options, [value, value]] : options;

  async function showList() {
    const v = startView('title');
    const query = new URLSearchParams();
    if (rootRunId) query.set('root_run_id', rootRunId);
    if (jobKind) query.set('job_kind', jobKind);
    if (rootRunId || jobKind) {
      const session = sessionOptions().find(([id]) => id === sessionFilter)?.[1] || sessionFilter;
      body.append(node('div', {className: 'schedules-chain-filter schedules-actions'},
        node('span', {text: rootRunId ? `守望链路 · ${rootRunId}` : session ? `异步守望 · ${session}` : '异步守望'}),
        btn('clearScope', () => open(), 'secondary', {text: '查看全部'}),
      ));
    }
    const loading = muted(t('loading'));
    body.append(loading);
    try {
      const suffix = query.toString();
      const data = await v.get(suffix ? `${API}?${suffix}` : API);
      if (!current(v)) return;
      timezone = data.timezone || timezone;
      applySummary(data.summary);
      loading.remove();
      const jobs = data.jobs || [];
      if (rootRunId) jobs.sort((a, b) => a.created_at - b.created_at);
      const chainTotals = new Map();
      for (const job of jobs) {
        if (!job.root_run_id || job.job_kind !== 'async_watch') continue;
        chainTotals.set(job.root_run_id, (chainTotals.get(job.root_run_id) ?? 0) + (job.wakeup_count ?? 0));
      }
      const chainSnapshots = new Map();
      for (const task of hooks.sessions?.() || []) {
        for (const watch of task.async_watches || []) {
          if (!Number.isFinite(watch.chain_wakeups)) continue;
          const root = watch.root_run_id;
          chainSnapshots.set(root, Math.max(chainSnapshots.get(root) ?? 0, watch.chain_wakeups));
        }
      }
      const sessions = sessionOptions();
      const associatedSession = job => job.target_config?.session_id || job.created_by_session_id
        || job.target_config?.escalate_target?.target_config?.session_id;
      for (const job of jobs) {
        const id = associatedSession(job);
        if (id && !sessions.some(([key]) => key === id)) sessions.push([id, id]);
      }
      const scope = selectInput([['', t('allSessions')], ...preserveOption(sessions, sessionFilter)], sessionFilter, 'session_filter', {
        'aria-label': t('sessionFilter'),
      });
      const filters = node('div', {className: 'schedules-filters', attrs: {role: 'group', 'aria-label': t('statusFilter')}});
      const results = node('div', {className: rootRunId ? 'schedules-list schedules-chain' : 'schedules-list'});
      let countdowns = [], deadlines = [];
      const tick = () => {
        const now = Date.now() / 1000;
        tickWatchDeadlines(deadlines, now);
        for (const [label, time] of countdowns) {
          const remaining = Math.ceil(time - now);
          const amount = remaining >= 86400 ? ['daysLeft', Math.ceil(remaining / 86400)] :
            remaining >= 3600 ? ['hoursLeft', Math.ceil(remaining / 3600)] :
            remaining >= 60 ? ['minutesLeft', Math.ceil(remaining / 60)] : ['secondsLeft', remaining];
          const text = remaining <= 0 ? t('due') : t(amount[0], {count: amount[1]});
          if (label.textContent !== text) label.textContent = text;
        }
      };
      function renderResults() {
        countdowns = [];
        deadlines = [];
        for (const filter of filters.children) filter.setAttribute('aria-pressed', String(filter.value === statusFilter));
        const matching = jobs.filter(job => (!statusFilter || job.status === statusFilter) && (!sessionFilter ||
          [job.created_by_session_id, job.target_config?.session_id, job.target_config?.escalate_target?.target_config?.session_id].includes(sessionFilter)));
        results.replaceChildren(...(matching.length
          ? matching.map(job => {
            const visible = chainTotals.get(job.root_run_id) ?? job.wakeup_count ?? 0;
            const snapshot = job.chain_wakeups ?? chainSnapshots.get(job.root_run_id);
            const budget = snapshot == null ? `≥${visible}` : Math.max(visible, snapshot);
            return jobCard(v, job, countdowns, deadlines, budget);
          })
          : [muted(t(jobs.length ? 'noMatches' : 'emptyJobs'))]));
        tick();
      }
      for (const key of ['', ...STATES]) {
        filters.append(btn(key || 'all', event => {
          statusFilter = event.currentTarget.value;
          renderResults();
        }, 'secondary', {value: key}));
      }
      scope.addEventListener('change', () => { sessionFilter = scope.value; renderResults(); });
      body.append(
        group(!rootRunId && !jobKind ? btn('newJob', () => showEditor({sessionId: sessionFilter}), 'primary') : null,
          btn('refresh', showList)),
        filters, scope, results,
      );
      renderResults();
      const timer = setInterval(tick, 1000);
      v.cleanup = () => clearInterval(timer);
    } catch (error) {
      if (!current(v)) return;
      loading.remove();
      v.message.textContent = error.message;
      body.append(group(btn('refresh', showList)));
    }
  }

  function jobCard(v, job, countdowns, deadlines, budget) {
    const watch = job.job_kind === 'async_watch';
    const limitPaused = watch && Boolean(limitPauseReason(job));
    const path = `${API}/${encodeURIComponent(job.job_id)}`;
    const action = (key, after = showList, tone = 'secondary', label = key, data = {}) =>
      btn(label, event => mutate(v, event.currentTarget, `${path}/${key}`, 'POST', data, () => {
        void refreshSummary();
        return after();
      }), tone);
    const confirm = group(
      action('delete', showList, 'danger', 'confirmDelete'),
      btn('cancel', () => { confirm.hidden = true; remove.hidden = false; remove.focus(); }),
    );
    confirm.hidden = true;
    const remove = btn(limitPaused ? 'endWatch' : 'delete', () => {
      confirm.hidden = false;
      remove.hidden = true;
      confirm.firstElementChild.focus();
    });
    const countdown = node('span', {className: 'schedules-countdown'});
    if (job.status === 'active' && job.next_run_at != null) countdowns.push([countdown, job.next_run_at]);
    const schedule = job.schedule_kind === 'cron' ? `${job.cron_expr} · ${job.timezone}`
      : job.schedule_kind === 'interval' ? compactInterval(job.interval_seconds) : titledTime(job.run_at, job.timezone);
    return node('article', {className: 'schedules-card', dataset: {jobId: job.job_id, tone: callbackTone(job) || (limitPaused ? 'warning' : '')}},
      node('h3', {text: job.name}),
      group(watchTag(isPeriodicWatch(job) ? t('periodicWatch') : watch ? '异步守望' : '定时任务', watch ? 'watching' : undefined),
        limitPaused || job.status === 'callback_pending' || job.checking_now ? watchStatusTag(job) : tag(job.status), tag(job.target_kind),
        job.watch_meta?.stage ? watchTag(job.watch_meta.stage) : null,
        watch && job.root_run_id ? watchTag(
          job.root_run_id.length > 16 ? job.root_run_id.slice(0, 15) + '…' : job.root_run_id,
          undefined, job.root_run_id,
        ) : null),
      watch ? watchDetails(job, deadlines, budget) : null, callbackDetails(job),
      muted(`${t(job.schedule_kind)} · ${schedule}`),
      node('p', {className: 'schedules-next'},
        node('span', {text: t('nextAt')}), node('time', {
          text: titledTime(job.next_run_at, job.timezone),
          attrs: {datetime: job.next_run_at == null ? null : new Date(job.next_run_at * 1000).toISOString()},
        }), countdown,
      ),
      job.last_run_status ? muted(t('lastRun', {status: t(job.last_run_status), time: titledTime(job.last_run_at, job.timezone)}))
        : muted(t('noRuns')),
      job.consecutive_failures ? node('p', {
        className: 'schedules-error', text: t('failures', {count: job.consecutive_failures, limit: job.max_consecutive_failures}),
      }) : null,
      job.last_error ? node('p', {className: 'schedules-error', text: job.last_error}) : null,
      group(
        !watch || job.status === 'active' ? action('run-now', () => showRuns(job), 'secondary', watch ? 'watchRunNow' : 'runNow') : null,
        ...(job.status === 'callback_pending' ? [
          action('redeliver', showList, 'primary', redeliverLabel(job), redeliverData(job)),
          action('transfer', showList, 'secondary', 'transfer', {new_session: true}),
        ] : []),
        job.status === 'callback_pending' ? action('pause') : limitPaused ? action('extend', showList, 'primary', 'extendContinue')
          : job.status !== 'completed' ? (job.status === 'active' ? action('pause') : action('resume', showList, 'secondary', watch ? 'watchResume' : 'resume')) : null,
        watch && (job.status === 'active' || (job.status === 'paused_error' && job.can_extend !== false))
          ? action('extend') : null,
        !watch ? btn('edit', () => showEditor({jobId: job.job_id})) : null,
        watch && job.root_run_id && (limitPaused || job.root_run_id !== rootRunId)
          ? btn('chain', () => open({rootRunId: job.root_run_id, jobKind: 'async_watch'}), 'secondary', {text: t('watchChain')})
          : null,
        btn('runs', () => showRuns(job)), remove, confirm,
      ),
    );
  }

  async function showRuns(job) {
    const v = startView('runTitle', showList, {name: job.name});
    const list = node('div', {className: 'schedules-list'}, muted(t('loading')));
    let loading = false, signature = '';
    async function load() {
      if (!current(v) || loading) return;
      loading = true;
      v.message.textContent = '';
      try {
        const data = await v.get(`${API}/${job.job_id}/runs?limit=50`);
        if (!current(v)) return;
        const runs = data.runs || [];
        const nextSignature = JSON.stringify(runs);
        if (signature === nextSignature) return;
        if (signature) void refreshSummary();
        signature = nextSignature;
        const opened = new Set([...list.querySelectorAll('details[open]')].map(detail => detail.dataset.runId));
        list.replaceChildren(...(runs.length ? runs.map(run => runCard(v, run, job, opened, load)) : [muted(t('noRuns'))]));
      } catch (error) {
        if (current(v)) v.message.textContent = error.message;
      } finally {
        loading = false;
      }
    }
    body.append(group(btn('refresh', load)), list);
    const timer = setInterval(() => { if (!doc.hidden) void load(); }, 5000);
    v.cleanup = () => clearInterval(timer);
    return load();
  }

  function runCard(v, run, job, opened, reload) {
    const parts = [
      t(run.trigger_source === 'misfire' ? 'misfireSource' : run.trigger_source),
      titledTime(run.scheduled_for, job.timezone),
      run.duration_ms == null ? null : t('duration', {seconds: (run.duration_ms / 1000).toFixed(2)}),
      run.exit_code == null ? null : t('exitCode', {code: run.exit_code}),
    ];
    const details = (run.stdout_tail || run.stderr_tail) ? node('details', {
      className: 'schedules-fold', dataset: {runId: run.run_id},
    }, node('summary', {text: t('outputs')}),
    ...['stdout_tail', 'stderr_tail'].filter(key => run[key]).map(key => node('div', {},
      node('h4', {text: t(key)}), node('pre', {text: run[key]}),
    ))) : null;
    if (details) details.open = opened.has(run.run_id);
    return node('article', {className: 'schedules-card', dataset: {runId: run.run_id}},
      group(tag(run.status), muted(parts.filter(Boolean).join(' · '))),
      muted(t('receipt', {status: t(run.notify_status ? `notify_${run.notify_status}` : 'notify_pending')})),
      run.summary ? node('p', {className: 'schedules-summary', text: run.summary}) : null,
      run.error ? node('p', {className: 'schedules-error', text: run.error}) : null,
      details,
      group(
        run.status === 'running' && job.target_kind === 'script_check' ? btn('cancelRun', event => mutate(
          v, event.currentTarget, `${API}/runs/${run.run_id}/cancel`, 'POST', {}, reload,
        )) : null,
        run.target_session_id ? btn('openSession', () => {
          close(false);
          hooks.openSession?.(run.target_session_id);
        }) : null,
      ),
    );
  }

  async function showEditor({jobId, sessionId} = {}) {
    const v = startView(jobId ? 'edit' : 'newJob', showList);
    const loading = muted(t('loading'));
    body.append(loading);
    try {
      const data = jobId ? await v.get(`${API}/${jobId}?include_script=1&limit=1`) :
        timezone ? {} : await v.get(API);
      if (!current(v)) return;
      timezone = data.timezone || timezone;
      applySummary(data.summary);
      loading.remove();
      buildEditor(v, data, sessionId);
    } catch (error) {
      if (!current(v)) return;
      loading.remove();
      v.message.textContent = error.message;
      body.append(group(btn('refresh', () => showEditor({jobId, sessionId}))));
    }
  }

  function buildEditor(v, {job, next_runs: savedRuns}, sessionId) {
    const config = job?.target_config || {session_id: sessionId};
    const targets = sessionOptions();
    const form = node('form', {className: 'schedules-form'});
    const field = (key, control, label = key) => {
      control.name = key;
      return node('label', {className: 'schedules-field'},
        node('span', {text: t(label)}), control,
      );
    };
    const input = (type, value, attrs, extra) => node('input', {type, value, attrs, ...extra});
    const select = (keys, value) => selectInput(optionsOf(keys), value);
    const textarea = (value, rows, className) => node('textarea', {value, rows, className, attrs: {required: true}});
    const panel = (...children) => node('fieldset', {className: 'schedules-fields'}, ...children);
    function showPanel(element, show) {
      element.hidden = element.disabled = !show;
    }
    const trim = control => control.value.trim();
    const absolutePath = {pattern: '/.*', placeholder: '/path/to/project', spellcheck: 'false'};
    const projects = new Map();
    const lookup = path => {
      if (!projects.has(path)) {
        projects.set(path, v.get(path).catch(() => {
          projects.delete(path);
          return null;
        }));
      }
      return projects.get(path);
    };

    function sessionTarget(cfg = {}, prefix = '') {
      const available = preserveOption([['', t('chooseSession')], ...targets], cfg.session_id);
      const session = selectInput(available, cfg.session_id, null, {required: true});
      const prompt = textarea(cfg.prompt, 4);
      return {
        panel: panel(field(prefix + 'session_id', session, 'targetSession'), field(prefix + 'prompt', prompt, 'followupPrompt')),
        value: () => ({...cfg, session_id: session.value, prompt: prompt.value}),
      };
    }

    function newTarget(cfg = {}, prefix = '') {
      const host = selectInput(preserveOption(optionsOf(HOSTS), cfg.host), cfg.host || 'codex');
      const cwd = input('text', cfg.cwd, {...absolutePath, required: true});
      const project = selectInput([['', t('manualFolder')]]);
      const customTeam = '__custom_team__';
      const initialTeam = cfg.team_id || (cfg.team ? customTeam : '');
      const teamOptions = key => [['', t(key)], ...(cfg.team ? [[customTeam, t('customTeam')]] : [])];
      const team = selectInput(preserveOption(teamOptions('noTeam'), initialTeam), initialTeam);
      const prompt = textarea(cfg.prompt, 4);
      const model = input('text', cfg.model, {placeholder: t('hostDefault')});
      const effort = input('text', cfg.effort, {placeholder: t('hostDefault')});
      function loadProjects() {
        const selectedHost = host.value;
        const url = ['claude', 'antigravity'].includes(selectedHost)
          ? '/api/projects?host=' + encodeURIComponent(selectedHost)
          : '/api/projects';
        return lookup(url).then(data => {
          if (!current(v) || selectedHost !== host.value) return;
          const dirs = (data?.projects || []).filter(item => item.rootPath).map(item => [item.rootPath, item.name || item.rootPath]);
          fillOptions(project, [['', t(data ? 'manualFolder' : 'projectsUnavailable')], ...dirs],
            dirs.some(([path]) => path === cwd.value) ? cwd.value : '');
        });
      }
      function loadOptions() {
        void loadProjects();
        void lookup('/api/teams/catalog').then(data => {
          if (!current(v)) return;
          const presets = (data?.presets || []).map(item => [item.id, item.name || item.id]);
          fillOptions(team, preserveOption([...teamOptions(data ? 'noTeam' : 'teamsUnavailable'), ...presets], team.value), team.value);
        });
      }
      host.addEventListener('change', loadProjects);
      project.addEventListener('change', () => { if (project.value) cwd.value = project.value; });
      cwd.addEventListener('input', () => { project.value = [...project.options].some(opt => opt.value === cwd.value) ? cwd.value : ''; });
      return {
        panel: panel(
          field(prefix + 'host', host, 'host'), field(prefix + 'team_id', team, 'team'),
          field(prefix + 'project', project, 'project'), field(prefix + 'cwd', cwd, 'folder'),
          field(prefix + 'model', model, 'model'), field(prefix + 'effort', effort, 'effort'),
          node('div', {className: 'schedules-wide'}, field(prefix + 'launch_prompt', prompt, 'launchPrompt')),
        ),
        loadOptions,
        value: () => ({
          ...cfg, host: host.value, cwd: cwd.value, prompt: prompt.value, model: trim(model), effort: trim(effort),
          team_id: team.value === customTeam ? null : team.value || null,
          team: team.value === customTeam ? cfg.team : null,
        }),
      };
    }

    const targetKind = select(TARGETS, job?.target_kind || 'session_followup');
    const followup = sessionTarget(job?.target_kind === 'session_followup' || !job ? config : {session_id: sessionId});
    const launch = newTarget(job?.target_kind === 'new_session' ? config : undefined);
    const scriptConfig = job?.target_kind === 'script_check' ? config : {};
    const scriptType = select(['sh', 'py'], scriptConfig.script_type || 'sh');
    const script = textarea(job?.script_content, 7, 'schedules-code');
    script.spellcheck = false;
    const timeout = input('number', scriptConfig.timeout_seconds ?? 60, {required: true}, {min: 5, max: 600, step: 1});
    const condition = select(CONDITIONS, scriptConfig.condition || 'exit_nonzero');
    const pattern = input('text', scriptConfig.pattern, {required: true, spellcheck: 'false'});
    const patternField = field('pattern', pattern);
    const scriptCwd = input('text', scriptConfig.cwd, absolutePath);
    const escalation = scriptConfig.escalate_target;
    const escalate = input('checkbox', null, null, {checked: Boolean(escalation)});
    const escalateKind = select(TARGETS.slice(0, 2), escalation?.target_kind || 'session_followup');
    const escalateSession = sessionTarget(escalation?.target_kind === 'session_followup' ? escalation.target_config : {session_id: sessionId}, 'escalate_');
    const escalateLaunch = newTarget(escalation?.target_kind === 'new_session' ? escalation.target_config : undefined, 'escalate_');
    const escalatePanel = panel(field('escalate_kind', escalateKind, 'targetKind'), escalateSession.panel, escalateLaunch.panel);
    const scriptFields = panel(
      field('script_type', scriptType, 'scriptType'), field('timeout_seconds', timeout, 'timeout'),
      field('condition', condition), patternField,
      field('script_cwd', scriptCwd, 'optionalFolder'),
      node('div', {className: 'schedules-wide'}, field('script_content', script, 'script')),
      field('escalate', escalate), escalatePanel,
    );

    const kind = select(KINDS, job?.schedule_kind || 'once');
    const zone = input('text', job?.timezone || timezone || '', {placeholder: 'Asia/Shanghai', spellcheck: 'false'});
    const runAt = input('datetime-local', wallTime(job?.run_at, trim(zone)), {required: true}, {step: 1});
    let chosenInstant = job?.run_at ?? null;
    const oncePanel = panel(
      field('run_at', runAt, 'runAt'),
      group(...[5, 15, 60].map(minutes => btn(`delay${minutes}`, () => {
        const seconds = Math.floor(Date.now() / 1000) + minutes * 60;
        const value = wallTime(seconds, trim(zone));
        if (!value) {
          preview.textContent = t('invalidZone');
          return;
        }
        runAt.value = value;
        chosenInstant = seconds;
        updatePreview();
      }))),
    );
    const cron = input('text', job?.cron_expr || '', {required: true, placeholder: '0 9 * * 1-5', spellcheck: 'false'});
    const preset = selectInput([['', t('cronCustom')], ...Object.keys(CRON_PRESETS).map(key => [key, t(key)])],
      Object.keys(CRON_PRESETS).find(key => CRON_PRESETS[key] === cron.value));
    const cronPanel = panel(field('cron_expr', cron, 'cronExpr'), field('cron_preset', preset, 'cronPreset'));
    const seconds = job?.interval_seconds || 3600;
    const initialUnit = seconds % 3600 === 0 ? 'hours' : seconds % 60 === 0 ? 'minutes' : 'seconds';
    const unit = select(initialUnit === 'seconds' ? ['minutes', 'hours', 'seconds'] : ['minutes', 'hours'], initialUnit);
    const interval = input('number', seconds / UNITS[initialUnit], {required: true}, {min: 1, step: 1});
    const intervalPanel = panel(field('interval', interval), field('interval_unit', unit, 'intervalUnit'));
    const timingPanels = {once: oncePanel, cron: cronPanel, interval: intervalPanel};
    const quiet = input('checkbox', null, null, {checked: Boolean(job?.quiet_hours)});
    const quietStart = input('time', job?.quiet_hours?.start || '23:00', {required: true});
    const quietEnd = input('time', job?.quiet_hours?.end || '08:00', {required: true});
    const quietAction = select(['defer', 'silent'], job?.quiet_hours?.action || 'defer');
    const quietFields = panel(field('quiet_start', quietStart, 'quietStart'),
      field('quiet_end', quietEnd, 'quietEnd'), field('quiet_action', quietAction, 'quietAction'));
    const misfire = select(['run_once', 'run_latest', 'skip_misfire'], job?.misfire_policy === 'skip' ? 'skip_misfire' : job?.misfire_policy);
    const grace = input('number', job?.misfire_grace_seconds ?? 86400, {required: true}, {min: 0, step: 1, max: 2147483647});
    const overlap = select(['queue', 'skip_overlap', 'cancel_prev'], job?.overlap_policy === 'skip' ? 'skip_overlap' : job?.overlap_policy);
    const notify = select(['always', 'on_trigger', 'on_error', 'never'], job?.notify_policy);
    const maximum = input('number', job?.max_consecutive_failures ?? 3, {required: true}, {min: 1, step: 1, max: 2147483647});
    const advanced = node('details', {className: 'schedules-fold'}, node('summary', {text: t('advanced')}),
      panel(field('misfire_policy', misfire, 'misfire'), field('misfire_grace_seconds', grace, 'grace'),
        field('overlap_policy', overlap, 'overlap'), field('notify_policy', notify, 'notify'),
        field('max_consecutive_failures', maximum, 'maxFailures'), field('quiet_enabled', quiet, 'quiet'), quietFields),
    );
    const preview = node('div', {className: 'schedules-preview', attrs: {'aria-live': 'polite'}});
    const name = input('text', job?.name, {required: true, maxlength: 120});
    const save = btn('save', null, 'primary', {type: 'submit'});
    const policyChanged = new Set();
    for (const control of [overlap, misfire, grace, notify]) {
      control.addEventListener('input', () => policyChanged.add(control));
    }

    function syncFields({defaults = true} = {}) {
      const scriptMode = targetKind.value === 'script_check';
      const newMode = targetKind.value === 'new_session';
      showPanel(followup.panel, !scriptMode && !newMode);
      showPanel(launch.panel, newMode);
      showPanel(scriptFields, scriptMode);
      showPanel(escalatePanel, scriptMode && escalate.checked);
      showPanel(escalateSession.panel, escalateKind.value === 'session_followup');
      const newEscalation = escalateKind.value === 'new_session';
      showPanel(escalateLaunch.panel, newEscalation);
      if (newMode) launch.loadOptions();
      if (scriptMode && escalate.checked && newEscalation) escalateLaunch.loadOptions();
      const hasRegex = condition.value !== 'exit_nonzero';
      patternField.hidden = pattern.disabled = !hasRegex;
      for (const [rule, fields] of Object.entries(timingPanels)) showPanel(fields, kind.value === rule);
      showPanel(quietFields, quiet.checked);

      const once = kind.value === 'once';
      const highFrequency = kind.value === 'interval' && Number(interval.value) * UNITS[unit.value] < 3600;
      if (defaults && (!job || job.schedule_kind !== kind.value || kind.value === 'interval' &&
          highFrequency !== (job.interval_seconds < 3600))) {
        if (!policyChanged.has(misfire)) misfire.value = once ? 'run_once' : highFrequency ? 'skip_misfire' : 'run_latest';
        if (!policyChanged.has(grace)) grace.value = highFrequency ? '300' : '86400';
      }
      if (defaults && (!job || job.target_kind !== targetKind.value || (!scriptMode && overlap.value === 'cancel_prev'))) {
        if (!policyChanged.has(overlap) || (!scriptMode && overlap.value === 'cancel_prev')) {
          overlap.value = targetKind.value === 'session_followup' ? 'queue' : 'skip_overlap';
        }
      }
      if (!scriptMode && overlap.value === 'cancel_prev') overlap.value = newMode ? 'skip_overlap' : 'queue';
      overlap.options[2].disabled = !scriptMode;
      if (defaults && (!job || job.schedule_kind !== kind.value || job.target_kind !== targetKind.value) && !policyChanged.has(notify)) {
        notify.value = scriptMode && !once ? 'on_trigger' : 'always';
      }
    }

    function timing() {
      const data = {schedule_kind: kind.value, timezone: trim(zone) || null,
        quiet_hours: quiet.checked ? {start: quietStart.value, end: quietEnd.value, action: quietAction.value} : null};
      if (kind.value === 'once') data.run_at = chosenInstant ?? runAt.value;
      if (kind.value === 'cron') data.cron_expr = trim(cron).replace(/\s+/g, ' ');
      if (kind.value === 'interval') data.interval_seconds = Number(interval.value) * UNITS[unit.value];
      return data;
    }
    const initialTiming = timing();
    function showPreview(runs) {
      preview.replaceChildren(...(runs.length ? [node('ul', {}, ...runs.map(run => node('li', {},
        node('time', {text: run.local_iso.replace('T', ' ').replace(/\.\d+/, ''), attrs: {datetime: run.local_iso}}),
      )))] : [muted(t('noPreview'))]));
    }
    let previewTimer, previewRequest;
    function cancelPreview() {
      clearTimeout(previewTimer);
      previewRequest?.abort();
      previewRequest = null;
    }
    v.cleanup = cancelPreview;
    function updatePreview() {
      cancelPreview();
      const data = timing();
      if (savedRuns && JSON.stringify(data) === JSON.stringify(initialTiming)) {
        showPreview(savedRuns);
        return;
      }
      if ((data.schedule_kind === 'once' && !data.run_at) || (data.schedule_kind === 'cron' && !data.cron_expr)) {
        preview.textContent = t(data.schedule_kind === 'once' ? 'chooseTime' : 'chooseCron');
        return;
      }
      preview.textContent = t('previewLoading');
      previewTimer = setTimeout(async () => {
        const controller = previewRequest = new AbortController();
        try {
          const result = await request(`${API}/preview`, {method: 'POST', data: {...data, count: 5}, signal: controller.signal});
          if (current(v) && previewRequest === controller) showPreview(result.next_runs || []);
        } catch (error) {
          if (current(v) && previewRequest === controller) preview.textContent = error.message;
        }
      }, previewDelay);
    }

    form.append(
      field('name', name, 'name'),
      node('section', {className: 'schedules-section'}, node('h3', {text: t('execution')}),
        field('target_kind', targetKind, 'targetKind'), followup.panel, launch.panel, scriptFields),
      node('section', {className: 'schedules-section'}, node('h3', {text: t('trigger')}),
        panel(field('schedule_kind', kind, 'rule'), field('timezone', zone, 'timezone')),
        oncePanel, cronPanel, intervalPanel,
        advanced, node('div', {className: 'schedules-preview-block'}, node('h4', {text: t('preview')}), preview)),
      group(save),
    );
    for (const control of [targetKind, condition, escalate, escalateKind]) control.addEventListener('change', () => syncFields());
    for (const control of [kind, zone, runAt, cron, interval, unit, quiet, quietStart, quietEnd, quietAction, preset]) {
      control.addEventListener('input', () => {
        if (control === runAt || control === zone) chosenInstant = null;
        if (control === preset && preset.value) cron.value = CRON_PRESETS[preset.value];
        if (control === cron) preset.value = Object.keys(CRON_PRESETS).find(key => CRON_PRESETS[key] === cron.value) || '';
        if ([kind, interval, unit, quiet].includes(control)) syncFields();
        updatePreview();
      });
    }
    form.addEventListener('invalid', event => {
      // Advanced settings can be collapsed even when one of their controls is invalid.
      if (advanced.contains(event.target)) advanced.open = true;
    }, true);

    form.addEventListener('submit', event => {
      event.preventDefault();
      const data = timing();
      // A metadata-only edit must work for completed one-shot jobs and preserve exact stored dates.
      const timingChanged = Object.keys(data).some(key => JSON.stringify(data[key]) !== JSON.stringify(initialTiming[key]));
      if (job) {
        if (job.status === 'completed' && timingChanged && (data.schedule_kind !== 'once' || data.run_at !== job.run_at)) data.enabled = true;
        for (const key of Object.keys(initialTiming)) {
          if (key !== 'schedule_kind' && JSON.stringify(data[key]) === JSON.stringify(initialTiming[key])) delete data[key];
        }
      }
      Object.assign(data, {
        name: trim(name), target_kind: targetKind.value,
        misfire_policy: misfire.value.replace('_misfire', ''), misfire_grace_seconds: Number(grace.value),
        overlap_policy: overlap.value.replace('_overlap', ''), notify_policy: notify.value,
        max_consecutive_failures: Number(maximum.value),
      });
      if (targetKind.value === 'session_followup') data.target_config = followup.value();
      if (targetKind.value === 'new_session') data.target_config = launch.value();
      if (targetKind.value === 'script_check') {
        data.target_config = {
          script_type: scriptType.value, timeout_seconds: Number(timeout.value), condition: condition.value,
          pattern: pattern.disabled ? null : pattern.value, cwd: scriptCwd.value || null,
          escalate_target: escalate.checked ? {
            target_kind: escalateKind.value,
            target_config: escalateKind.value === 'session_followup' ? escalateSession.value() : escalateLaunch.value(),
          } : null,
        };
        data.script_content = script.value;
      }
      void mutate(v, save, job ? `${API}/${job.job_id}` : API, job ? 'PUT' : 'POST', data, result => {
        statusFilter = '';
        if (sessionFilter && ![result.job?.target_config?.session_id, result.job?.created_by_session_id,
          result.job?.target_config?.escalate_target?.target_config?.session_id].includes(sessionFilter)) sessionFilter = '';
        return showList();
      });
    });
    body.append(form);
    syncFields();
    updatePreview();
    name.focus();
  }

  return {bindBoard, open, close, destroy, canScheduleSession, syncSessionButton, syncSessionWatches};
}
