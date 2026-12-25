// Settings Subview: Multi-Agent Team Effectiveness Checkup (`teams-effectiveness.js`).
// Strict CSP compliant: zero innerHTML, zero inline style attributes.
// Works identically in local mode and encrypted remote relay mode via `requestJson`.

import {
  createLatestSettingsLoad,
  createScheduleJob,
  fetchTeamsEffectiveness,
  pauseScheduleJob,
  resumeScheduleJob,
  runScheduleJobNow,
} from './api.js';
import {clear, el, errorMessage, formatTimestamp, noticeBox} from './dom.js';

export const WINDOW_DAY_OPTIONS = [7, 14, 30];

export const GRADE_META = {
  green: {label: '运行健康', tone: 'green'},
  yellow: {label: '需关注', tone: 'yellow'},
  red: {label: '存在劣化告警', tone: 'red'},
  insufficient_sample: {label: '样本积累中', tone: 'muted'},
};

export function getGradeMeta(grade) {
  const key = String(grade || '').trim().toLowerCase();
  return GRADE_META[key] || GRADE_META.insufficient_sample;
}

function toFiniteNum(val) {
  if (val === null || val === undefined || val === '' || typeof val === 'boolean') return null;
  const n = Number(val);
  return Number.isFinite(n) ? n : null;
}

export function formatDurationMs(ms) {
  const n = toFiniteNum(ms);
  if (n === null || n < 0) return '—';
  if (n < 1000) return `${Math.round(n)} ms`;
  if (n < 60_000) return `${(n / 1000).toFixed(n >= 10_000 ? 1 : 2)} s`;
  const mins = Math.floor(n / 60_000);
  const secs = Math.round((n % 60_000) / 1000);
  return secs > 0 ? `${mins}m ${secs}s` : `${mins}m`;
}

export function formatPercent(ratio, digits = 1) {
  const n = toFiniteNum(ratio);
  if (n === null) return '—';
  return `${(n * 100).toFixed(digits)}%`;
}

export function formatTokenCount(count) {
  const n = toFiniteNum(count);
  if (n === null || n < 0) return '—';
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(2)}M`;
  if (n >= 10_000) return `${(n / 1_000).toFixed(1)}k`;
  if (n >= 1_000) return `${(n / 1_000).toFixed(2)}k`;
  return String(Math.round(n));
}

export function formatNumber(val, digits = 1) {
  const n = toFiniteNum(val);
  if (n === null) return '—';
  return Number.isInteger(n) ? String(n) : n.toFixed(digits);
}

export function formatDeltaPct(ratio, {lowerIsBetter = false} = {}) {
  const n = toFiniteNum(ratio);
  if (n === null) return {text: '—', tone: 'neutral'};
  const value = n * 100;
  const rounded = Math.abs(value) < 0.05 ? 0 : value;
  if (rounded === 0) return {text: '0.0%', tone: 'neutral'};
  const sign = rounded > 0 ? '+' : '';
  const text = `${sign}${rounded.toFixed(1)}%`;
  const improved = lowerIsBetter ? rounded < 0 : rounded > 0;
  return {text, tone: improved ? 'good' : 'bad'};
}

export function formatDeltaPp(ratioDiff, {lowerIsBetter = false} = {}) {
  const n = toFiniteNum(ratioDiff);
  if (n === null) return {text: '—', tone: 'neutral'};
  const pp = n * 100;
  const rounded = Math.abs(pp) < 0.05 ? 0 : pp;
  if (rounded === 0) return {text: '0.0 pp', tone: 'neutral'};
  const sign = rounded > 0 ? '+' : '';
  const text = `${sign}${rounded.toFixed(1)} pp`;
  const improved = lowerIsBetter ? rounded < 0 : rounded > 0;
  return {text, tone: improved ? 'good' : 'bad'};
}

export function formatDeltaNum(delta, {lowerIsBetter = false, digits = 2} = {}) {
  const n = toFiniteNum(delta);
  if (n === null) return {text: '—', tone: 'neutral'};
  const eps = 0.5 * (10 ** (-digits));
  const rounded = Math.abs(n) < eps ? 0 : n;
  if (rounded === 0) return {text: (0).toFixed(digits), tone: 'neutral'};
  const sign = rounded > 0 ? '+' : '';
  const text = `${sign}${rounded.toFixed(digits)}`;
  const improved = lowerIsBetter ? rounded < 0 : rounded > 0;
  return {text, tone: improved ? 'good' : 'bad'};
}

function renderDeltaChip(doc, deltaInfo) {
  if (!deltaInfo || deltaInfo.text === '—') return null;
  return el(
    doc,
    'span',
    {className: `tm-eff-delta is-${deltaInfo.tone || 'neutral'}`},
    deltaInfo.text,
  );
}

function renderMetricRow(doc, label, valueText, deltaInfo = null, subText = '') {
  const valueWrap = el(
    doc,
    'div',
    {className: 'tm-eff-metric-val-wrap'},
    el(doc, 'span', {className: 'tm-eff-metric-val'}, valueText),
    renderDeltaChip(doc, deltaInfo),
  );
  return el(
    doc,
    'div',
    {className: 'tm-eff-metric-row'},
    el(
      doc,
      'div',
      {className: 'tm-eff-metric-label-col'},
      el(doc, 'span', {className: 'tm-eff-metric-label'}, label),
      subText ? el(doc, 'span', {className: 'tm-eff-metric-sub'}, subText) : null,
    ),
    valueWrap,
  );
}

function renderCoreCards(doc, data) {
  const cur = data?.current || {};
  const base = data?.baseline || {};
  const deltas = data?.deltas || {};
  const adoption = data?.feature_adoption || {};

  // Card 1: 速度与并发
  const p50Ms = toFiniteNum(cur.duration_p50_ms);
  const baseP50Ms = toFiniteNum(base.duration_p50_ms);
  const p50PctVal = toFiniteNum(deltas.duration_p50_ms_pct);
  const p50Delta = p50PctVal !== null ? formatDeltaPct(p50PctVal, {lowerIsBetter: true}) : null;
  const avgPeak = toFiniteNum(cur.avg_parallel_peak);
  const avgPeakDeltaVal = toFiniteNum(deltas.avg_parallel_peak_delta);
  const avgPeakDelta = avgPeakDeltaVal !== null ? formatDeltaNum(avgPeakDeltaVal, {lowerIsBetter: false, digits: 2}) : null;
  const parallelRatio = toFiniteNum(cur.parallel_run_ratio);

  const speedCard = el(
    doc,
    'section',
    {className: 'cn-card tm-eff-card', dataset: {effCard: 'speed'}},
    el(doc, 'h4', {className: 'tm-eff-card-title'}, '速度与并发'),
    renderMetricRow(doc, '轮次 P50 耗时', formatDurationMs(p50Ms), p50Delta, baseP50Ms !== null ? `上期 ${formatDurationMs(baseP50Ms)}` : ''),
    renderMetricRow(doc, '平均并发峰值', avgPeak !== null ? `${formatNumber(avgPeak, 2)} 路` : '—', avgPeakDelta),
    renderMetricRow(doc, '并行任务占比', formatPercent(parallelRatio)),
  );

  // Card 2: 质量与返修
  const firstPass = toFiniteNum(cur.first_pass_ratio);
  const firstPassPpVal = toFiniteNum(deltas.first_pass_ratio_pp);
  const firstPassDelta = firstPassPpVal !== null ? formatDeltaPp(firstPassPpVal, {lowerIsBetter: false}) : null;
  const avgRework = toFiniteNum(cur.avg_rework_count);
  const reworkDeltaVal = toFiniteNum(deltas.avg_rework_count_delta);
  const reworkDelta = reworkDeltaVal !== null ? formatDeltaNum(reworkDeltaVal, {lowerIsBetter: true, digits: 2}) : null;
  const reviewPass = toFiniteNum(cur.review_pass_ratio);
  const nodeFail = toFiniteNum(cur.node_failure_ratio);

  const qualityCard = el(
    doc,
    'section',
    {className: 'cn-card tm-eff-card', dataset: {effCard: 'quality'}},
    el(doc, 'h4', {className: 'tm-eff-card-title'}, '质量与返修'),
    renderMetricRow(doc, '一次通过率', formatPercent(firstPass), firstPassDelta),
    renderMetricRow(doc, '平均返修次数', avgRework !== null ? `${formatNumber(avgRework, 2)} 次/轮` : '—', reworkDelta),
    renderMetricRow(doc, '审查通过率', formatPercent(reviewPass)),
    renderMetricRow(doc, '节点失败率', formatPercent(nodeFail)),
  );

  // Card 3: 缓存与新增消耗
  const cacheHit = toFiniteNum(cur.cache_hit_ratio);
  const cachePpVal = toFiniteNum(deltas.cache_hit_ratio_pp);
  const cacheDelta = cachePpVal !== null ? formatDeltaPp(cachePpVal, {lowerIsBetter: false}) : null;
  const freshInputPerNode = toFiniteNum(cur.avg_fresh_input_per_node);
  const freshInputPctVal = toFiniteNum(deltas.avg_fresh_input_per_node_pct);
  const freshInputDelta = freshInputPctVal !== null ? formatDeltaPct(freshInputPctVal, {lowerIsBetter: true}) : null;
  const totalOutput = toFiniteNum(cur.output_tokens);

  const tokenCard = el(
    doc,
    'section',
    {className: 'cn-card tm-eff-card', dataset: {effCard: 'tokens'}},
    el(doc, 'h4', {className: 'tm-eff-card-title'}, '缓存与新增消耗'),
    renderMetricRow(doc, '有效缓存命中率', formatPercent(cacheHit), cacheDelta),
    renderMetricRow(doc, '单步新增输入 Token', formatTokenCount(freshInputPerNode), freshInputDelta, '未命中缓存的真实消耗'),
    renderMetricRow(doc, '总输出 Token', formatTokenCount(totalOutput)),
  );

  // Card 4: 新能力真实命中率
  const nativeRatio = toFiniteNum(adoption.native_control_ratio);
  const fallbackRatio = toFiniteNum(adoption.legacy_tag_fallback_ratio);
  const bbRatio = toFiniteNum(adoption.blackboard_session_ratio);
  const bbAvgVer = toFiniteNum(adoption.avg_blackboard_version);
  const handoffRatio = toFiniteNum(adoption.handoff_coverage_ratio);
  const dagRatio = toFiniteNum(adoption.dag_dependency_run_ratio);
  const rotations = toFiniteNum(adoption.task_isolation_rotation_count);
  const reuses = toFiniteNum(adoption.intra_turn_reuse_count);

  const nativeSummary = nativeRatio !== null || fallbackRatio !== null
    ? `${formatPercent(nativeRatio)} / 回退 ${formatPercent(fallbackRatio)}`
    : '—';
  const bbSummary = bbRatio !== null
    ? `${formatPercent(bbRatio)}${bbAvgVer !== null ? ` · 均 v${formatNumber(bbAvgVer, 1)}` : ''}`
    : '—';
  const rotReuseSummary = rotations !== null || reuses !== null
    ? `换脑 ${rotations ?? 0} 次 / 复用 ${reuses ?? 0} 次`
    : '—';

  const adoptionCard = el(
    doc,
    'section',
    {className: 'cn-card tm-eff-card', dataset: {effCard: 'adoption'}},
    el(doc, 'h4', {className: 'tm-eff-card-title'}, '新能力真实命中率'),
    renderMetricRow(doc, '原生控制工具 / 标签回退', nativeSummary),
    renderMetricRow(doc, '白板活跃会话率', bbSummary),
    renderMetricRow(doc, '交接包覆盖率', formatPercent(handoffRatio)),
    renderMetricRow(doc, 'DAG 依赖触发率', formatPercent(dagRatio)),
    renderMetricRow(doc, '跨任务换脑 / 同轮复用', rotReuseSummary),
  );

  return el(doc, 'div', {className: 'tm-eff-grid'}, speedCard, qualityCard, tokenCard, adoptionCard);
}

function normalizeAlertSeverity(alert) {
  const sev = String(alert?.severity || alert?.level || 'yellow').trim().toLowerCase();
  if (sev === 'red' || sev === 'critical' || sev === 'error' || sev === 'high') {
    return {tone: 'red', label: '告警'};
  }
  return {tone: 'yellow', label: '关注'};
}

function renderAlertsSection(doc, data) {
  const alerts = Array.isArray(data?.alerts) ? data.alerts : [];
  const sampleReady = Boolean(data?.sample_ready);
  const minRuns = toFiniteNum(data?.min_sample_runs) ?? 3;
  const currentRuns = toFiniteNum(data?.current?.run_count) ?? 0;

  const section = el(doc, 'section', {className: 'tm-eff-alerts-section', dataset: {effSection: 'alerts'}});

  if (alerts.length > 0) {
    section.append(el(doc, 'h4', {className: 'tm-eff-section-title'}, `静默回退与风险预警（${alerts.length}）`));
    const list = el(doc, 'div', {className: 'tm-eff-alert-list'});
    for (const item of alerts) {
      const sev = normalizeAlertSeverity(item);
      const title = String(item?.title || item?.code || '运行指标异常');
      const detail = String(item?.detail || item?.message || '');
      const suggestion = String(item?.suggestion || item?.recommendation || '');
      list.append(
        el(
          doc,
          'div',
          {className: `tm-eff-alert-item is-${sev.tone}`, dataset: {alertSeverity: sev.tone}},
          el(
            doc,
            'div',
            {className: 'tm-eff-alert-head'},
            el(doc, 'span', {className: `tm-eff-alert-sev is-${sev.tone}`}, sev.label),
            el(doc, 'strong', {className: 'tm-eff-alert-title'}, title),
          ),
          detail ? el(doc, 'p', {className: 'tm-eff-alert-detail'}, detail) : null,
          suggestion ? el(doc, 'p', {className: 'tm-eff-alert-suggestion'}, `建议：${suggestion}`) : null,
        ),
      );
    }
    section.append(list);
    return section;
  }

  if (sampleReady) {
    section.append(
      noticeBox(doc, '本周期未检测到明显劣化或静默回退，编排新能力与核心指标运行正常。', 'ok'),
    );
    return section;
  }

  section.append(
    noticeBox(
      doc,
      `当前样本量不足（本期已采集 ${currentRuns} 轮，达标门槛 ${minRuns} 轮），暂不给出绿灯结论；继续正常使用多 Agent 编队后将自动启用前后对照与异常检测。`,
      'info',
    ),
  );
  return section;
}

function renderGoldenBaselineCard(doc, golden) {
  const card = el(doc, 'section', {className: 'cn-card tm-eff-card', dataset: {effCard: 'golden'}});
  card.append(el(doc, 'h4', {className: 'tm-eff-card-title'}, '黄金基准基线'));
  const hasRecord = Boolean(
    golden
    && typeof golden === 'object'
    && (golden.available !== false)
    && (golden.updated_at || golden.pass_rate !== undefined || golden.total_tasks),
  );
  if (!hasRecord) {
    card.append(
      el(
        doc,
        'p',
        {className: 'tm-eff-muted'},
        '尚未记录黄金基准基线。运行实机或离线黄金评测并传入 --record-latest 后，此处将自动展示最新通过率、缺陷逃逸率与耗时基线。',
      ),
    );
    return card;
  }

  const modeLabel = golden.mode === 'live' ? '实机模型评测' : (golden.mode === 'mock' ? '离线模拟评测' : String(golden.mode || '未知模式'));
  const sampleLabel = golden.sample ? `（${golden.sample}）` : '';
  const passed = toFiniteNum(golden.passed_tasks);
  const total = toFiniteNum(golden.total_tasks);
  const passText = toFiniteNum(golden.pass_rate) !== null
    ? `${formatPercent(golden.pass_rate)}${passed !== null && total !== null ? ` (${passed}/${total})` : ''}`
    : (passed !== null && total !== null ? `${passed}/${total}` : '—');

  card.append(
    renderMetricRow(doc, '评测模式', `${modeLabel}${sampleLabel}`),
    renderMetricRow(doc, '任务通过率', passText),
    renderMetricRow(doc, '缺陷逃逸率', formatPercent(golden.defect_escape_rate)),
    renderMetricRow(doc, 'P50 耗时', formatDurationMs(golden.p50_duration_ms)),
    renderMetricRow(doc, '更新时间', formatTimestamp(golden.updated_at)),
  );
  return card;
}

function renderScheduleCard(doc, schedule, {busy, onEnable, onPause, onResume, onRunNow}) {
  const card = el(doc, 'section', {className: 'cn-card tm-eff-card', dataset: {effCard: 'schedule'}});
  card.append(el(doc, 'h4', {className: 'tm-eff-card-title'}, '每周自动实效体检'));

  const s = schedule && typeof schedule === 'object' ? schedule : {};
  const jobId = String(s.job_id || '').trim();
  const exists = Boolean(jobId);
  const status = String(s.status || '').trim().toLowerCase();
  const hasRecommended = Boolean(
    s.recommended_schedule
    && typeof s.recommended_schedule === 'object'
    && Object.keys(s.recommended_schedule).length > 0,
  );

  if (!exists) {
    card.append(
      el(
        doc,
        'p',
        {className: 'tm-eff-muted'},
        hasRecommended
          ? '尚未开启每周定时实效体检。开启后将按周期静默检查真实运行数据，全绿不打扰，出现劣化或静默回退时自动提醒。'
          : '暂未获取到巡检配置，请先刷新页面获取巡检配置后再开启每周定时实效体检。',
      ),
      el(
        doc,
        'div',
        {className: 'tm-eff-card-actions'},
        el(
          doc,
          'button',
          {
            type: 'button',
            className: 'cn-btn cn-btn-primary cn-btn-sm',
            disabled: busy || !hasRecommended,
            dataset: {action: 'eff-schedule-enable'},
            on: {click: () => onEnable(s.recommended_schedule)},
          },
          busy ? '处理中…' : '开启每周体检',
        ),
      ),
    );
    return card;
  }

  const statusLabel = status === 'active'
    ? '运行中（已开启）'
    : (status === 'paused' ? '已暂停' : (status === 'paused_error' ? '异常暂停' : (status || '已注册')));

  card.append(
    renderMetricRow(doc, '任务状态', statusLabel),
    renderMetricRow(doc, '下次执行', formatTimestamp(s.next_run_at)),
    renderMetricRow(doc, '上次执行', s.last_run_at ? `${formatTimestamp(s.last_run_at)}${s.last_status ? ` · ${s.last_status}` : ''}` : '尚未执行'),
  );

  const actions = el(doc, 'div', {className: 'tm-eff-card-actions'});
  if (status === 'active') {
    actions.append(
      el(
        doc,
        'button',
        {
          type: 'button',
          className: 'cn-btn cn-btn-sm',
          disabled: busy,
          dataset: {action: 'eff-schedule-pause'},
          on: {click: () => onPause(jobId)},
        },
        '暂停体检',
      ),
    );
  } else {
    actions.append(
      el(
        doc,
        'button',
        {
          type: 'button',
          className: 'cn-btn cn-btn-primary cn-btn-sm',
          disabled: busy,
          dataset: {action: 'eff-schedule-resume'},
          on: {click: () => onResume(jobId)},
        },
        '恢复体检',
      ),
    );
  }
  actions.append(
    el(
      doc,
      'button',
      {
        type: 'button',
        className: 'cn-btn cn-btn-sm',
        disabled: busy,
        dataset: {action: 'eff-schedule-run-now'},
        on: {click: () => onRunNow(jobId)},
      },
      '立即体检',
    ),
  );
  card.append(actions);
  return card;
}

export function createTeamsEffectivenessView({net, doc, isRelay = false, onNotify = null}) {
  let rootEl = null;
  let destroyed = false;
  let loading = false;
  let scheduleBusy = false;
  let windowDays = 7;
  let data = null;
  let errorText = '';
  let banner = null;
  const loader = createLatestSettingsLoad();

  async function refresh({silent = false} = {}) {
    if (destroyed || !rootEl) return;
    const req = loader.start();
    if (!silent) {
      loading = true;
      errorText = '';
      render();
    }
    try {
      const res = await fetchTeamsEffectiveness(net, {windowDays}, {signal: req.signal});
      if (destroyed || !req.isCurrent()) return;
      loading = false;
      if (!res.ok) {
        errorText = errorMessage(res, '读取多 Agent 实效体检数据失败');
        render();
        return;
      }
      data = res.data || {};
      errorText = '';
      render();
    } catch (err) {
      if (destroyed || !req.isCurrent() || err?.name === 'AbortError') return;
      loading = false;
      errorText = err?.message || '读取多 Agent 实效体检数据失败';
      render();
    }
  }

  async function handleScheduleAction(fn, okText, failFallback) {
    if (scheduleBusy || destroyed) return;
    scheduleBusy = true;
    banner = null;
    render();
    try {
      const res = await fn();
      if (destroyed) return;
      scheduleBusy = false;
      if (!res.ok) {
        banner = {tone: 'error', text: errorMessage(res, failFallback)};
        render();
        return;
      }
      banner = {tone: 'ok', text: okText};
      onNotify?.(okText);
      await refresh({silent: true});
    } catch (err) {
      if (destroyed) return;
      scheduleBusy = false;
      banner = {tone: 'error', text: err?.message || failFallback};
      render();
    }
  }

  function handleEnableSchedule(recommended) {
    if (!recommended || typeof recommended !== 'object' || Object.keys(recommended).length === 0) {
      banner = {tone: 'error', text: '请先刷新页面获取巡检配置'};
      render();
      return Promise.resolve();
    }
    return handleScheduleAction(
      () => createScheduleJob(net, recommended),
      '已开启每周自动实效体检',
      '开启每周体检失败',
    );
  }

  function handlePauseSchedule(jobId) {
    return handleScheduleAction(
      () => pauseScheduleJob(net, jobId),
      '已暂停每周自动实效体检',
      '暂停每周体检失败',
    );
  }

  function handleResumeSchedule(jobId) {
    return handleScheduleAction(
      () => resumeScheduleJob(net, jobId),
      '已恢复每周自动实效体检',
      '恢复每周体检失败',
    );
  }

  function handleRunScheduleNow(jobId) {
    return handleScheduleAction(
      () => runScheduleJobNow(net, jobId),
      '已触发立即执行实效体检',
      '触发立即体检失败',
    );
  }

  function render() {
    if (!rootEl || destroyed) return;
    clear(rootEl);

    const wrap = el(doc, 'div', {className: 'tm-eff-root', dataset: {relay: isRelay ? '1' : '0'}});

    // Top status & control bar
    const gradeMeta = getGradeMeta(data?.overall_grade);
    const curRuns = toFiniteNum(data?.current?.run_count);
    const curNodes = toFiniteNum(data?.current?.node_count);
    const baseRuns = toFiniteNum(data?.baseline?.run_count);
    const sampleText = data
      ? `本期 ${curRuns ?? 0} 轮 / ${curNodes ?? 0} 步 · 上期 ${baseRuns ?? 0} 轮`
      : '等待加载运行数据…';

    const windowBtns = WINDOW_DAY_OPTIONS.map((days) => el(
      doc,
      'button',
      {
        type: 'button',
        className: `tm-eff-win-btn${windowDays === days ? ' is-active' : ''}`,
        disabled: loading,
        dataset: {windowDays: String(days)},
        attrs: {'aria-pressed': windowDays === days ? 'true' : 'false'},
        on: {
          click: () => {
            if (windowDays === days) return;
            windowDays = days;
            banner = null;
            refresh({silent: false});
          },
        },
      },
      `近 ${days} 天`,
    ));

    const toolbar = el(
      doc,
      'div',
      {className: 'tm-eff-toolbar'},
      el(
        doc,
        'div',
        {className: 'tm-eff-status-group'},
        el(
          doc,
          'span',
          {
            className: `tm-eff-grade-badge is-${gradeMeta.tone}`,
            dataset: {grade: String(data?.overall_grade || 'insufficient_sample')},
          },
          gradeMeta.label,
        ),
        el(doc, 'span', {className: 'tm-eff-sample-meta'}, sampleText),
      ),
      el(
        doc,
        'div',
        {className: 'tm-eff-controls'},
        el(doc, 'div', {className: 'tm-eff-win-group'}, ...windowBtns),
        el(
          doc,
          'button',
          {
            type: 'button',
            className: 'cn-btn cn-btn-sm',
            disabled: loading,
            dataset: {action: 'eff-refresh'},
            on: {click: () => refresh({silent: false})},
          },
          loading ? '刷新中…' : '刷新',
        ),
      ),
    );
    wrap.append(toolbar);

    if (banner) {
      wrap.append(noticeBox(doc, banner.text, banner.tone || 'info'));
    }

    if (loading && !data) {
      wrap.append(el(doc, 'div', {className: 'cn-empty'}, '正在汇总多 Agent 编队真实运行实效数据…'));
      rootEl.append(wrap);
      return;
    }

    if (errorText && !data) {
      wrap.append(noticeBox(doc, errorText, 'error'));
      rootEl.append(wrap);
      return;
    }

    if (errorText) {
      wrap.append(noticeBox(doc, errorText, 'error'));
    }

    wrap.append(renderCoreCards(doc, data));
    wrap.append(renderAlertsSection(doc, data));

    const bottomGrid = el(
      doc,
      'div',
      {className: 'tm-eff-bottom-grid'},
      renderGoldenBaselineCard(doc, data?.golden_baseline),
      renderScheduleCard(doc, data?.schedule_status, {
        busy: scheduleBusy,
        onEnable: handleEnableSchedule,
        onPause: handlePauseSchedule,
        onResume: handleResumeSchedule,
        onRunNow: handleRunScheduleNow,
      }),
    );
    wrap.append(bottomGrid);

    rootEl.append(wrap);
  }

  return {
    mount(container) {
      destroyed = false;
      rootEl = container;
      render();
      return refresh({silent: false});
    },
    refresh,
    destroy() {
      destroyed = true;
      loader.cancel();
      rootEl = null;
    },
    getState() {
      return {windowDays, loading, scheduleBusy, data, errorText};
    },
  };
}
