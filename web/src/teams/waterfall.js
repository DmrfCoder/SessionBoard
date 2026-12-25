// Read-only node-level execution waterfall & token/cache consumption view for multi-agent teams.
// Pure HTML renderer with strict escaping; zero external dependencies.

const BLACKBOARD_FIELD_ORDER = [
  ['goals', 'teams.waterfallFieldGoals', '目标'],
  ['constraints', 'teams.waterfallFieldConstraints', '约束'],
  ['contracts', 'teams.waterfallFieldContracts', '契约'],
  ['excluded_paths', 'teams.waterfallFieldExcluded', '排除路径'],
  ['open_risks', 'teams.waterfallFieldRisks', '风险'],
  ['decisions', 'teams.waterfallFieldDecisions', '决策'],
];

const DELIVERY_LABELS = {
  verified_deliverable: ['teams.waterfallDeliveryReady', '可交付'],
  preview_pending_review: ['teams.waterfallDeliveryReview', '待审查'],
  blocked_by_review: ['teams.waterfallDeliveryBlocked', '已阻塞'],
  paused_needs_human: ['teams.waterfallDeliveryPaused', '待人工介入'],
  ready_to_merge: ['teams.waterfallDeliveryReady', '待合回'],
  needs_review: ['teams.waterfallDeliveryReview', '待审查'],
  blocked: ['teams.waterfallDeliveryBlocked', '已阻塞'],
  merged: ['teams.waterfallDeliveryMerged', '已合回'],
  pending: ['teams.waterfallDeliveryPending', '进行中'],
  in_progress: ['teams.waterfallDeliveryPending', '进行中'],
};

const STATUS_LABELS = {
  completed: ['teams.waterfallStatusCompleted', '已完成'],
  done: ['teams.waterfallStatusCompleted', '已完成'],
  running: ['teams.waterfallStatusRunning', '运行中'],
  failed: ['teams.waterfallStatusFailed', '失败'],
  error: ['teams.waterfallStatusFailed', '失败'],
  canceled: ['teams.waterfallStatusCanceled', '已取消'],
  cancelled: ['teams.waterfallStatusCanceled', '已取消'],
  paused_needs_human: ['teams.waterfallStatusPaused', '待人工介入'],
  pending: ['teams.waterfallStatusPending', '等待中'],
};

const CONTROL_CHANNEL_META = {
  desktop_mcp: {
    i18nKey: 'teams.waterfallChannelDesktopMcp',
    fallback: '桌面工具',
    cls: 'team-wf-badge-channel is-channel-desktop',
  },
  cli_mcp: {
    i18nKey: 'teams.waterfallChannelCliMcp',
    fallback: '原生工具',
    cls: 'team-wf-badge-channel is-channel-cli',
  },
  legacy_tags: {
    i18nKey: 'teams.waterfallChannelLegacyTags',
    fallback: '标签回退',
    cls: 'team-wf-badge-fallback is-channel-legacy',
  },
};

const ROLE_TONE_COUNT = 6;

export function escapeHtml(value) {
  return String(value ?? '')
    .replaceAll('&', '&amp;')
    .replaceAll('<', '&lt;')
    .replaceAll('>', '&gt;')
    .replaceAll('"', '&quot;')
    .replaceAll("'", '&#39;');
}

function defaultTranslate(key, vars = {}, fallback = '') {
  const i18n = globalThis.Tatai?.i18n;
  if (i18n && typeof i18n.t === 'function') {
    const res = i18n.t(key, vars, fallback);
    if (res && res !== key) return res;
  }
  let text = fallback || key;
  if (vars && typeof vars === 'object') {
    for (const [k, v] of Object.entries(vars)) {
      text = text.replaceAll(`{${k}}`, String(v ?? ''));
    }
  }
  return text;
}

function toFiniteNumber(value, fallback = 0) {
  const n = Number(value);
  return Number.isFinite(n) ? n : fallback;
}

export function formatWaterfallDuration(ms) {
  const totalMs = Math.max(0, Math.round(toFiniteNumber(ms, 0)));
  if (totalMs < 1000) return `${totalMs}ms`;
  const seconds = totalMs / 1000;
  if (seconds < 60) return `${seconds.toFixed(seconds >= 10 ? 1 : 2)}s`;
  const mins = Math.floor(seconds / 60);
  const remSec = Math.round(seconds % 60);
  if (mins < 60) return remSec > 0 ? `${mins}m ${String(remSec).padStart(2, '0')}s` : `${mins}m`;
  const hours = Math.floor(mins / 60);
  const remMin = mins % 60;
  return `${hours}h ${remMin}m`;
}

export function formatWaterfallTokens(count) {
  const n = Math.max(0, Math.round(toFiniteNumber(count, 0)));
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(2)}M`;
  if (n >= 1000) return `${(n / 1000).toFixed(n >= 100_000 ? 0 : 1)}k`;
  return String(n);
}

export function formatCachePct(ratio) {
  const r = Math.max(0, Math.min(1, toFiniteNumber(ratio, 0)));
  return `${Math.round(r * 100)}%`;
}

export function computeWaterfallBarLayout(span, totalDurationMs) {
  const total = Math.max(0, toFiniteNumber(totalDurationMs, 0));
  const offset = Math.max(0, toFiniteNumber(span?.offset_ms, 0));
  const duration = Math.max(0, toFiniteNumber(span?.duration_ms, 0));
  if (total <= 0) {
    return {leftPct: 0, widthPct: 2};
  }
  const rawLeft = Math.max(0, Math.min(98, (offset / total) * 100));
  const rawWidth = (duration / total) * 100;
  const widthPct = Math.max(2, Math.min(100, rawWidth));
  const leftPct = Math.max(0, Math.min(100 - widthPct, rawLeft));
  return {
    leftPct: Number(leftPct.toFixed(2)),
    widthPct: Number(widthPct.toFixed(2)),
  };
}

function normalizeStatusTone(status) {
  const s = String(status || '').trim().toLowerCase();
  if (s === 'completed' || s === 'done') return 'completed';
  if (s === 'running' || s === 'active') return 'running';
  if (s === 'failed' || s === 'error') return 'failed';
  if (s === 'canceled' || s === 'cancelled') return 'canceled';
  return 'pending';
}

function roleToneIndex(roleId) {
  const text = String(roleId || '');
  let hash = 0;
  for (let i = 0; i < text.length; i += 1) {
    hash = ((hash << 5) - hash + text.charCodeAt(i)) | 0;
  }
  return Math.abs(hash) % ROLE_TONE_COUNT;
}

function translateStatus(status, t) {
  const key = String(status || '').trim().toLowerCase();
  const entry = STATUS_LABELS[key];
  if (entry) return t(entry[0], {}, entry[1]);
  return key || t('teams.waterfallStatusPending', {}, '等待中');
}

function translateDelivery(deliveryState, t) {
  const key = String(deliveryState || '').trim().toLowerCase();
  const entry = DELIVERY_LABELS[key];
  if (entry) return t(entry[0], {}, entry[1]);
  return key || '';
}

export function formatWaterfallSummary(run, {t = defaultTranslate} = {}) {
  const safeRun = run && typeof run === 'object' ? run : {};
  const summary = safeRun.summary && typeof safeRun.summary === 'object' ? safeRun.summary : {};
  const spans = Array.isArray(safeRun.spans) ? safeRun.spans : [];

  const totalDurationMs = Math.max(
    0,
    Math.round(
      toFiniteNumber(
        safeRun.total_duration_ms,
        spans.reduce((acc, s) => Math.max(acc, toFiniteNumber(s?.offset_ms, 0) + toFiniteNumber(s?.duration_ms, 0)), 0),
      ),
    ),
  );
  const nodeCount = Math.max(0, Math.round(toFiniteNumber(summary.node_count, spans.length)));
  const parallelPeak = Math.max(0, Math.round(toFiniteNumber(summary.parallel_peak, spans.length ? 1 : 0)));
  const totalInputTokens = Math.max(0, Math.round(toFiniteNumber(summary.total_input_tokens, 0)));
  const totalCachedInputTokens = Math.max(0, Math.round(toFiniteNumber(summary.total_cached_input_tokens, 0)));
  const totalOutputTokens = Math.max(0, Math.round(toFiniteNumber(summary.total_output_tokens, 0)));
  const cacheHitRatio = summary.cache_hit_ratio !== undefined
    ? Math.max(0, Math.min(1, toFiniteNumber(summary.cache_hit_ratio, 0)))
    : (totalInputTokens > 0 ? Math.min(1, totalCachedInputTokens / totalInputTokens) : 0);
  const reworkCount = Math.max(0, Math.round(toFiniteNumber(summary.rework_count, 0)));

  const totalDurationText = formatWaterfallDuration(totalDurationMs);
  const inputTokensText = formatWaterfallTokens(totalInputTokens);
  const outputTokensText = formatWaterfallTokens(totalOutputTokens);
  const cacheHitPctText = formatCachePct(cacheHitRatio);
  const deliveryState = String(safeRun.delivery_state || '');
  const deliveryLabel = translateDelivery(deliveryState, t);
  const status = String(safeRun.status || '');
  const statusLabel = translateStatus(status, t);

  const parts = [
    t('teams.waterfallSteps', {count: nodeCount}, `${nodeCount} 步`),
    t('teams.waterfallDuration', {value: totalDurationText}, `耗时 ${totalDurationText}`),
  ];
  if (parallelPeak > 1) {
    parts.push(t('teams.waterfallParallelPeak', {count: parallelPeak}, `并发峰值 ${parallelPeak}x`));
  }
  if (totalInputTokens > 0 || totalOutputTokens > 0) {
    parts.push(t('teams.waterfallTokens', {input: inputTokensText, output: outputTokensText}, `输入 ${inputTokensText} / 输出 ${outputTokensText}`));
    parts.push(t('teams.waterfallCacheHit', {pct: cacheHitPctText}, `缓存 ${cacheHitPctText}`));
  }
  if (reworkCount > 0) {
    parts.push(t('teams.waterfallRework', {count: reworkCount}, `返修 ${reworkCount}`));
  }
  if (deliveryLabel) {
    parts.push(deliveryLabel);
  }

  return {
    nodeCount,
    totalDurationMs,
    totalDurationText,
    parallelPeak,
    totalInputTokens,
    totalCachedInputTokens,
    totalOutputTokens,
    inputTokensText,
    outputTokensText,
    cacheHitRatio,
    cacheHitPctText,
    reworkCount,
    deliveryState,
    deliveryLabel,
    status,
    statusLabel,
    summaryLine: parts.join(' · '),
  };
}

function buildLegacyVirtualRun(legacySpans) {
  const spans = Array.isArray(legacySpans) ? legacySpans : [];
  let totalInput = 0;
  let totalCached = 0;
  let totalOutput = 0;
  let maxEnd = 0;
  for (const s of spans) {
    totalInput += Math.max(0, toFiniteNumber(s?.input_tokens, 0));
    totalCached += Math.max(0, toFiniteNumber(s?.cached_input_tokens, 0));
    totalOutput += Math.max(0, toFiniteNumber(s?.output_tokens, 0));
    const end = Math.max(0, toFiniteNumber(s?.offset_ms, 0)) + Math.max(0, toFiniteNumber(s?.duration_ms, 0));
    if (end > maxEnd) maxEnd = end;
  }
  return {
    run_id: 'legacy_ledger',
    status: 'completed',
    delivery_state: '',
    total_duration_ms: maxEnd,
    summary: {
      node_count: spans.length,
      rework_count: 0,
      total_input_tokens: totalInput,
      total_cached_input_tokens: totalCached,
      total_output_tokens: totalOutput,
      cache_hit_ratio: totalInput > 0 ? Math.min(1, totalCached / totalInput) : 0,
      parallel_peak: spans.length > 0 ? 1 : 0,
    },
    spans,
  };
}

function renderSpanBadges(span, t) {
  const badges = [];
  const attempt = Math.round(toFiniteNumber(span?.attempt, 1));
  if (attempt > 1) {
    const label = t('teams.waterfallReworkAttempt', {attempt}, `返修 #${attempt}`);
    badges.push(`<span class="team-wf-badge is-rework" data-wf-badge="rework">${escapeHtml(label)}</span>`);
  }
  const rotationReason = String(span?.rotation_reason || '').trim();
  if (rotationReason) {
    const label = t('teams.waterfallRotation', {reason: rotationReason}, `换脑: ${rotationReason}`);
    badges.push(`<span class="team-wf-badge is-rotation" data-wf-badge="rotation">${escapeHtml(label)}</span>`);
  }
  const verdictRaw = String(span?.verdict || '').trim().toUpperCase();
  if (verdictRaw) {
    const isRevise = verdictRaw === 'ALERT' || verdictRaw === 'REVISE' || verdictRaw === 'FAIL';
    const label = isRevise
      ? t('teams.waterfallVerdictRevise', {}, '返修')
      : t('teams.waterfallVerdictPass', {}, '通过');
    badges.push(
      `<span class="team-wf-badge ${isRevise ? 'is-verdict-revise' : 'is-verdict-pass'}" data-wf-badge="verdict">${escapeHtml(label)}</span>`,
    );
  }
  const deps = Array.isArray(span?.deps) ? span.deps.map((d) => String(d || '').trim()).filter(Boolean) : [];
  if (deps.length > 0) {
    const depsText = deps.join(', ');
    const label = t('teams.waterfallDeps', {deps: depsText}, `依赖: ${depsText}`);
    badges.push(`<span class="team-wf-badge is-deps" data-wf-badge="deps">${escapeHtml(label)}</span>`);
  }
  const channelKey = String(span?.control_channel || '').trim().toLowerCase();
  const channelMeta = CONTROL_CHANNEL_META[channelKey];
  if (channelMeta) {
    const label = t(channelMeta.i18nKey, {}, channelMeta.fallback);
    badges.push(
      `<span class="team-wf-badge ${channelMeta.cls}" data-wf-badge="control-channel" data-control-channel="${escapeHtml(channelKey)}">${escapeHtml(label)}</span>`,
    );
  }
  return badges.join('');
}

function renderSpanRow(span, totalDurationMs, t) {
  const roleLabel = String(span?.role_name || span?.role_id || '-');
  const taskKind = String(span?.task_kind || '').trim();
  const statusTone = normalizeStatusTone(span?.status);
  const statusLabel = translateStatus(span?.status, t);
  const layout = computeWaterfallBarLayout(span, totalDurationMs);
  const durationText = formatWaterfallDuration(span?.duration_ms);
  const inTok = Math.max(0, Math.round(toFiniteNumber(span?.input_tokens, 0)));
  const outTok = Math.max(0, Math.round(toFiniteNumber(span?.output_tokens, 0)));
  const cachePct = formatCachePct(span?.cache_hit_ratio);
  const toneIdx = roleToneIndex(span?.role_id || roleLabel);

  const tipParts = [
    roleLabel,
    taskKind,
    statusLabel,
    `+${formatWaterfallDuration(span?.offset_ms)} / ${durationText}`,
    span?.model || span?.host || '',
    inTok > 0 || outTok > 0 ? `in ${inTok} / out ${outTok} (cache ${cachePct})` : '',
    span?.summary || '',
  ].filter(Boolean);
  const titleAttr = escapeHtml(tipParts.join(' · '));

  const badgesHtml = renderSpanBadges(span, t);
  const tokensHtml = (inTok > 0 || outTok > 0)
    ? `<span class="team-wf-metric-cache">${escapeHtml(t('teams.waterfallCacheHit', {pct: cachePct}, `缓存 ${cachePct}`))}</span>`
      + `<span class="team-wf-metric-tokens">↑${escapeHtml(formatWaterfallTokens(inTok))} ↓${escapeHtml(formatWaterfallTokens(outTok))}</span>`
    : '';

  return `<div class="team-wf-row is-${statusTone}" data-node-id="${escapeHtml(span?.node_id || '')}" data-status="${statusTone}">`
    + '<div class="team-wf-row-meta">'
    + `<span class="team-wf-role">${escapeHtml(roleLabel)}</span>`
    + (taskKind ? `<span class="team-wf-kind">${escapeHtml(taskKind)}</span>` : '')
    + `<span class="team-wf-status is-${statusTone}">${escapeHtml(statusLabel)}</span>`
    + (badgesHtml ? `<span class="team-wf-badges">${badgesHtml}</span>` : '')
    + '</div>'
    + `<div class="team-wf-track" title="${titleAttr}">`
    + `<div class="team-wf-bar is-${statusTone} tone-${toneIdx}" data-left="${layout.leftPct}" data-width="${layout.widthPct}"></div>`
    + '</div>'
    + '<div class="team-wf-row-metrics">'
    + `<span class="team-wf-metric-dur">${escapeHtml(durationText)}</span>`
    + tokensHtml
    + '</div>'
    + '</div>';
}

function renderBlackboardSection(blackboard, t) {
  if (!blackboard || typeof blackboard !== 'object') return '';
  const version = Math.max(0, Math.round(toFiniteNumber(blackboard.version, 0)));
  const fields = blackboard.fields && typeof blackboard.fields === 'object' ? blackboard.fields : {};
  const populated = [];
  for (const [key, i18nKey, fallback] of BLACKBOARD_FIELD_ORDER) {
    const rawItems = Array.isArray(fields[key]) ? fields[key] : [];
    const items = rawItems.map((item) => String(item ?? '').trim()).filter(Boolean);
    if (items.length > 0) {
      populated.push({key, label: t(i18nKey, {}, fallback), items});
    }
  }
  if (version === 0 && populated.length === 0) return '';

  const updatedBy = String(blackboard.updated_by || '').trim();
  const titleText = t('teams.waterfallBlackboard', {}, '结构化白板');
  const fieldsHtml = populated.map((entry) => (
    `<div class="team-wf-bb-field" data-bb-field="${escapeHtml(entry.key)}">`
    + `<span class="team-wf-bb-key">${escapeHtml(entry.label)}</span>`
    + '<ul class="team-wf-bb-list">'
    + entry.items.map((item) => `<li>${escapeHtml(item)}</li>`).join('')
    + '</ul>'
    + '</div>'
  )).join('');

  return '<section class="team-wf-section team-wf-blackboard">'
    + '<div class="team-wf-section-head">'
    + `<span class="team-wf-section-title">${escapeHtml(titleText)}</span>`
    + `<span class="team-wf-chip">v${version}</span>`
    + (updatedBy ? `<span class="team-wf-muted">@${escapeHtml(updatedBy)}</span>` : '')
    + '</div>'
    + (fieldsHtml ? `<div class="team-wf-bb-grid">${fieldsHtml}</div>` : '')
    + '</section>';
}

function renderHandoffDetail(handoff, t) {
  if (!handoff || typeof handoff !== 'object') return '';
  const fromRole = String(handoff.from_role || '-');
  const toRole = String(handoff.to_role || '-');
  const summary = String(handoff.summary || '').trim();
  const facts = Array.isArray(handoff.verified_facts) ? handoff.verified_facts.map((x) => String(x ?? '').trim()).filter(Boolean) : [];
  const files = Array.isArray(handoff.changed_files) ? handoff.changed_files.map((x) => String(x ?? '').trim()).filter(Boolean) : [];

  const summaryHtml = summary
    ? `<div class="team-wf-ho-block"><span class="team-wf-ho-label">${escapeHtml(t('teams.waterfallHandoffSummary', {}, '交接摘要'))}</span><p class="team-wf-ho-text">${escapeHtml(summary)}</p></div>`
    : '';
  const factsHtml = facts.length
    ? `<div class="team-wf-ho-block"><span class="team-wf-ho-label">${escapeHtml(t('teams.waterfallHandoffFacts', {}, '验证事实'))}</span><ul class="team-wf-ho-list">${facts.map((f) => `<li>${escapeHtml(f)}</li>`).join('')}</ul></div>`
    : '';
  const filesHtml = files.length
    ? `<div class="team-wf-ho-block"><span class="team-wf-ho-label">${escapeHtml(t('teams.waterfallHandoffFiles', {}, '变更文件'))}</span><ul class="team-wf-ho-files">${files.map((f) => `<li><code>${escapeHtml(f)}</code></li>`).join('')}</ul></div>`
    : '';

  return `<div class="team-wf-handoff-detail" data-handoff-detail="${escapeHtml(handoff.handoff_id || '')}">`
    + '<div class="team-wf-ho-detail-head">'
    + `<span class="team-wf-ho-route">${escapeHtml(fromRole)} → ${escapeHtml(toRole)}</span>`
    + `<button type="button" class="team-wf-btn-link" data-wf-action="close-handoff">${escapeHtml(t('teams.waterfallHandoffHide', {}, '收起'))}</button>`
    + '</div>'
    + summaryHtml
    + factsHtml
    + filesHtml
    + '</div>';
}

function renderHandoffsSection(handoffs, {activeHandoff, handoffLoadingId, handoffError}, t) {
  const list = Array.isArray(handoffs) ? handoffs : [];
  if (list.length === 0 && !activeHandoff) return '';

  const activeId = String(activeHandoff?.handoff_id || '');
  const itemsHtml = list.map((item) => {
    const hid = String(item?.handoff_id || '');
    const isActive = Boolean(activeId && hid && activeId === hid);
    const isLoading = Boolean(handoffLoadingId && hid && handoffLoadingId === hid);
    const route = `${String(item?.from_role || '-')} → ${String(item?.to_role || '-')}`;
    const btnLabel = isLoading
      ? t('teams.waterfallHandoffLoading', {}, '正在加载交接包…')
      : isActive
        ? t('teams.waterfallHandoffHide', {}, '收起')
        : t('teams.waterfallHandoffView', {}, '查看详情');
    const action = isActive ? 'close-handoff' : 'load-handoff';
    return `<div class="team-wf-handoff-item${isActive ? ' is-active' : ''}" data-handoff-id="${escapeHtml(hid)}">`
      + `<span class="team-wf-ho-route">${escapeHtml(route)}</span>`
      + `<span class="team-wf-ho-preview">${escapeHtml(item?.summary || '')}</span>`
      + `<button type="button" class="team-wf-btn-link" data-wf-action="${action}" data-handoff-id="${escapeHtml(hid)}"${isLoading ? ' disabled' : ''}>${escapeHtml(btnLabel)}</button>`
      + '</div>';
  }).join('');

  const errHtml = handoffError
    ? `<div class="team-wf-error">${escapeHtml(handoffError)}</div>`
    : '';

  return '<section class="team-wf-section team-wf-handoffs">'
    + '<div class="team-wf-section-head">'
    + `<span class="team-wf-section-title">${escapeHtml(t('teams.waterfallHandoffs', {}, '交接包'))}</span>`
    + `<span class="team-wf-chip">${list.length}</span>`
    + '</div>'
    + `<div class="team-wf-handoff-list">${itemsHtml}</div>`
    + errHtml
    + (activeHandoff ? renderHandoffDetail(activeHandoff, t) : '')
    + '</section>';
}

export function renderTeamWaterfallPanel(traceData, options = {}) {
  const {
    expanded = false,
    selectedRunId = '',
    activeHandoff = null,
    handoffLoadingId = '',
    handoffError = '',
    loading = false,
    error = '',
    t = defaultTranslate,
  } = options || {};

  const data = traceData && typeof traceData === 'object' ? traceData : {};
  const runs = Array.isArray(data.runs) ? data.runs : [];
  const legacySpans = Array.isArray(data.legacy_spans) ? data.legacy_spans : [];
  const blackboard = data.blackboard && typeof data.blackboard === 'object' ? data.blackboard : null;
  const handoffs = Array.isArray(data.handoffs) ? data.handoffs : [];

  const isLegacyMode = runs.length === 0 && legacySpans.length > 0;
  const activeRun = runs.length > 0
    ? (runs.find((r) => String(r?.run_id || '') === String(selectedRunId || '')) || runs[0])
    : (isLegacyMode ? buildLegacyVirtualRun(legacySpans) : null);

  const metrics = activeRun ? formatWaterfallSummary(activeRun, {t}) : null;
  const bbVersion = Math.max(0, Math.round(toFiniteNumber(blackboard?.version, 0)));

  const headerChips = [];
  if (metrics && metrics.nodeCount > 0) {
    headerChips.push(`<span class="team-wf-chip">${escapeHtml(t('teams.waterfallSteps', {count: metrics.nodeCount}, `${metrics.nodeCount} 步`))}</span>`);
    headerChips.push(`<span class="team-wf-chip is-duration">${escapeHtml(metrics.totalDurationText)}</span>`);
    if (metrics.totalInputTokens > 0) {
      headerChips.push(`<span class="team-wf-chip is-cache">${escapeHtml(t('teams.waterfallCacheHit', {pct: metrics.cacheHitPctText}, `缓存 ${metrics.cacheHitPctText}`))}</span>`);
    }
    if (metrics.reworkCount > 0) {
      headerChips.push(`<span class="team-wf-chip is-rework">${escapeHtml(t('teams.waterfallRework', {count: metrics.reworkCount}, `返修 ${metrics.reworkCount}`))}</span>`);
    }
  }
  if (bbVersion > 0) {
    headerChips.push(`<span class="team-wf-chip is-bb">v${bbVersion}</span>`);
  }

  const toggleLabel = expanded
    ? t('teams.waterfallCollapse', {}, '收起瀑布')
    : t('teams.waterfallExpand', {}, '展开瀑布');

  let bodyHtml = '';
  if (expanded) {
    if (loading && !activeRun) {
      bodyHtml = `<div class="team-wf-state team-wf-loading">${escapeHtml(t('teams.waterfallLoading', {}, '正在加载执行瀑布…'))}</div>`;
    } else if (error && !activeRun) {
      bodyHtml = `<div class="team-wf-state team-wf-error">${escapeHtml(error)}</div>`;
    } else if (!activeRun) {
      bodyHtml = `<div class="team-wf-state team-wf-empty">${escapeHtml(t('teams.waterfallEmpty', {}, '暂无节点执行瀑布记录'))}</div>`;
    } else {
      const switcherHtml = runs.length > 1
        ? '<div class="team-wf-run-switcher" role="tablist">'
          + runs.map((run, idx) => {
            const rid = String(run?.run_id || '');
            const isSelected = rid === String(activeRun.run_id || '');
            const label = t('teams.waterfallRunLabel', {index: runs.length - idx}, `轮次 #${runs.length - idx}`);
            const dur = formatWaterfallDuration(run?.total_duration_ms);
            return `<button type="button" class="team-wf-run-btn${isSelected ? ' is-selected' : ''}" data-wf-action="select-run" data-run-id="${escapeHtml(rid)}" aria-pressed="${isSelected ? 'true' : 'false'}">${escapeHtml(label)} · ${escapeHtml(dur)}</button>`;
          }).join('')
          + '</div>'
        : '';

      const legacyBannerHtml = isLegacyMode
        ? `<div class="team-wf-legacy-banner" data-wf-source="legacy_ledger">${escapeHtml(t('teams.waterfallLegacyBanner', {}, '历史流水线视图（来自旧版台账）'))}</div>`
        : '';

      const summaryBarHtml = `<div class="team-wf-summary-strip">${escapeHtml(metrics.summaryLine)}</div>`;
      const errorStripHtml = error ? `<div class="team-wf-error">${escapeHtml(error)}</div>` : '';
      const spans = Array.isArray(activeRun.spans) ? activeRun.spans : [];
      const rowsHtml = spans.map((span) => renderSpanRow(span, metrics.totalDurationMs, t)).join('');

      const bbHtml = renderBlackboardSection(blackboard, t);
      const hoHtml = renderHandoffsSection(handoffs, {activeHandoff, handoffLoadingId, handoffError}, t);

      bodyHtml = '<div class="team-wf-body">'
        + switcherHtml
        + legacyBannerHtml
        + errorStripHtml
        + summaryBarHtml
        + `<div class="team-wf-timeline">${rowsHtml}</div>`
        + (bbHtml || hoHtml ? `<div class="team-wf-footer">${bbHtml}${hoHtml}</div>` : '')
        + '</div>';
    }
  }

  return `<section class="team-wf-panel${expanded ? ' is-expanded' : ' is-collapsed'}" data-wf-source="${isLegacyMode ? 'legacy_ledger' : 'orchestration'}">`
    + '<div class="team-wf-head">'
    + `<button type="button" class="team-wf-toggle" data-wf-action="toggle" aria-expanded="${expanded ? 'true' : 'false'}">`
    + `<span class="team-wf-caret" aria-hidden="true">${expanded ? '▾' : '▸'}</span>`
    + `<span class="team-wf-title">${escapeHtml(t('teams.waterfallTitle', {}, '执行瀑布与消耗'))}</span>`
    + '</button>'
    + `<div class="team-wf-head-chips">${headerChips.join('')}</div>`
    + '<div class="team-wf-head-actions">'
    + (expanded ? `<button type="button" class="team-wf-refresh" data-wf-action="refresh"${loading ? ' disabled' : ''}>${escapeHtml(t('teams.waterfallRefresh', {}, '刷新'))}</button>` : '')
    + `<button type="button" class="team-wf-toggle-text" data-wf-action="toggle" aria-expanded="${expanded ? 'true' : 'false'}">${escapeHtml(toggleLabel)}</button>`
    + '</div>'
    + '</div>'
    + bodyHtml
    + '</section>';
}

export function mountTeamWaterfallPanel(container, traceData, options = {}) {
  if (!container) return '';
  const html = renderTeamWaterfallPanel(traceData, options);
  if (typeof globalThis.DOMParser === 'function' && typeof container.replaceChildren === 'function') {
    const parsed = new globalThis.DOMParser().parseFromString(html, 'text/html');
    const nodes = Array.from(parsed.body?.childNodes || []);
    container.replaceChildren(...nodes);
    if (typeof container.querySelectorAll === 'function') {
      for (const bar of container.querySelectorAll('.team-wf-bar[data-left][data-width]')) {
        const left = bar.dataset?.left ?? bar.getAttribute?.('data-left');
        const width = bar.dataset?.width ?? bar.getAttribute?.('data-width');
        if (left !== undefined && left !== null && left !== '') {
          bar.style.left = `${left}%`;
        }
        if (width !== undefined && width !== null && width !== '') {
          bar.style.width = `${width}%`;
        }
      }
    }
  }
  return html;
}
