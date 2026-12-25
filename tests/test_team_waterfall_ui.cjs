'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {test} = require('node:test');

const ROOT = path.resolve(__dirname, '..');

async function loadWaterfall() {
  return import('../web/src/teams/waterfall.js');
}

function makeSampleTrace() {
  return {
    root_session_id: 'sess_demo_1',
    source: 'orchestration',
    runs: [
      {
        run_id: 'run_latest',
        status: 'completed',
        delivery_state: 'ready_to_merge',
        total_duration_ms: 10000,
        summary: {
          node_count: 3,
          rework_count: 1,
          total_input_tokens: 10000,
          total_cached_input_tokens: 6500,
          total_output_tokens: 2400,
          cache_hit_ratio: 0.65,
          parallel_peak: 2,
        },
        spans: [
          {
            node_id: 'n_code_a',
            role_id: '2-1',
            task_kind: 'code',
            status: 'completed',
            deps: [],
            offset_ms: 0,
            duration_ms: 4000,
            input_tokens: 4000,
            cached_input_tokens: 2000,
            output_tokens: 900,
            cache_hit_ratio: 0.5,
            model: 'gpt-6.1-sol',
            host: 'codex',
            attempt: 1,
            rotation_reason: 'new_task_turn',
            verdict: '',
            summary: 'Implemented kernel slice A',
          },
          {
            node_id: 'n_code_b',
            role_id: '1-2',
            task_kind: 'code',
            status: 'completed',
            deps: [],
            offset_ms: 500,
            duration_ms: 50,
            input_tokens: 2000,
            cached_input_tokens: 1500,
            output_tokens: 500,
            cache_hit_ratio: 0.75,
            model: 'gemini-4-neon-medium',
            host: 'antigravity',
            attempt: 2,
            rotation_reason: '',
            verdict: '',
            summary: 'Quick patch after retry',
          },
          {
            node_id: 'n_review',
            role_id: '2-2',
            task_kind: 'review',
            status: 'completed',
            deps: ['n_code_a', 'n_code_b'],
            offset_ms: 4000,
            duration_ms: 6000,
            input_tokens: 4000,
            cached_input_tokens: 3000,
            output_tokens: 1000,
            cache_hit_ratio: 0.75,
            model: 'gemini-4-neon-high',
            host: 'antigravity',
            attempt: 1,
            rotation_reason: '',
            verdict: 'CLEAN',
            summary: 'All checks clean',
          },
        ],
      },
      {
        run_id: 'run_older',
        status: 'failed',
        delivery_state: 'blocked',
        total_duration_ms: 5000,
        summary: {
          node_count: 1,
          rework_count: 0,
          total_input_tokens: 1000,
          total_cached_input_tokens: 0,
          total_output_tokens: 200,
          cache_hit_ratio: 0,
          parallel_peak: 1,
        },
        spans: [
          {
            node_id: 'n_old',
            role_id: '2-1',
            task_kind: 'code',
            status: 'failed',
            deps: [],
            offset_ms: 0,
            duration_ms: 5000,
            input_tokens: 1000,
            cached_input_tokens: 0,
            output_tokens: 200,
            cache_hit_ratio: 0,
            attempt: 1,
            verdict: 'ALERT',
            summary: 'Old run failed',
          },
        ],
      },
    ],
    legacy_spans: [],
    blackboard: {
      version: 3,
      updated_by: '3-1',
      updated_at: 1735000000,
      fields: {
        goals: ['Deliver P1-1 waterfall view'],
        constraints: ['No external chart libraries'],
        contracts: [],
        excluded_paths: ['assets/dashboard.html'],
        open_risks: [],
        decisions: ['Use pure HTML/CSS renderer'],
      },
    },
    handoffs: [
      {
        handoff_id: 'ho_001',
        run_id: 'run_latest',
        from_role: '2-1',
        to_role: '2-2',
        summary: 'Ready for review with 48 passing tests',
        created_at: 1735000100,
      },
    ],
  };
}

test('computeWaterfallBarLayout calculates offsets, widths, and 2% minimum width', async () => {
  const {computeWaterfallBarLayout} = await loadWaterfall();

  assert.deepEqual(
    computeWaterfallBarLayout({offset_ms: 0, duration_ms: 4000}, 10000),
    {leftPct: 0, widthPct: 40},
  );
  assert.deepEqual(
    computeWaterfallBarLayout({offset_ms: 4000, duration_ms: 6000}, 10000),
    {leftPct: 40, widthPct: 60},
  );
  // Tiny duration (0.5%) must clamp to minimum 2% visible width
  assert.deepEqual(
    computeWaterfallBarLayout({offset_ms: 500, duration_ms: 50}, 10000),
    {leftPct: 5, widthPct: 2},
  );
  // Near end clamps leftPct so leftPct + widthPct <= 100
  assert.deepEqual(
    computeWaterfallBarLayout({offset_ms: 9950, duration_ms: 10}, 10000),
    {leftPct: 98, widthPct: 2},
  );
  // Zero total duration stays valid
  assert.deepEqual(
    computeWaterfallBarLayout({offset_ms: 0, duration_ms: 0}, 0),
    {leftPct: 0, widthPct: 2},
  );
});

test('formatWaterfallSummary formats duration, tokens, cache ratio, rework, and delivery state', async () => {
  const {formatWaterfallSummary} = await loadWaterfall();
  const trace = makeSampleTrace();
  const summary = formatWaterfallSummary(trace.runs[0]);

  assert.equal(summary.nodeCount, 3);
  assert.equal(summary.totalDurationText, '10.0s');
  assert.equal(summary.parallelPeak, 2);
  assert.equal(summary.inputTokensText, '10.0k');
  assert.equal(summary.outputTokensText, '2.4k');
  assert.equal(summary.cacheHitPctText, '65%');
  assert.equal(summary.reworkCount, 1);
  assert.equal(summary.deliveryLabel, '待合回');
  assert.match(summary.summaryLine, /3 步/);
  assert.match(summary.summaryLine, /并发峰值 2x/);
  assert.match(summary.summaryLine, /缓存 65%/);
  assert.match(summary.summaryLine, /返修 1/);
  assert.match(summary.summaryLine, /待合回/);
});

test('renderTeamWaterfallPanel defaults to collapsed header with summary chips', async () => {
  const {renderTeamWaterfallPanel} = await loadWaterfall();
  const html = renderTeamWaterfallPanel(makeSampleTrace(), {expanded: false});

  assert.match(html, /team-wf-panel is-collapsed/);
  assert.match(html, /aria-expanded="false"/);
  assert.match(html, /3 步/);
  assert.match(html, /10\.0s/);
  assert.match(html, /缓存 65%/);
  assert.match(html, /返修 1/);
  assert.match(html, />v3</);
  assert.doesNotMatch(html, /team-wf-timeline/);
});

test('renderTeamWaterfallPanel renders expanded timeline, badges, run switcher, blackboard, and handoff detail', async () => {
  const {renderTeamWaterfallPanel} = await loadWaterfall();
  const trace = makeSampleTrace();
  const activeHandoff = {
    handoff_id: 'ho_001',
    from_role: '2-1',
    to_role: '2-2',
    summary: 'Complete DAG execution layer',
    verified_facts: ['48 unit tests passed', '0 architecture guard violations'],
    changed_files: ['tatai/core/orchestration/dag_executor.py'],
  };
  const html = renderTeamWaterfallPanel(trace, {
    expanded: true,
    selectedRunId: 'run_latest',
    activeHandoff,
  });

  // Multi-run switcher
  assert.match(html, /team-wf-run-switcher/);
  assert.match(html, /data-run-id="run_latest"/);
  assert.match(html, /data-run-id="run_older"/);

  // Timeline bar proportions use data-* attributes with zero inline style= (strict CSP)
  assert.doesNotMatch(html, /\bstyle=/i);
  assert.match(html, /data-left="0" data-width="40"/);
  assert.match(html, /data-left="5" data-width="2"/);
  assert.match(html, /data-left="40" data-width="60"/);

  // Badges: rework, rotation, verdict, deps
  assert.match(html, /data-wf-badge="rotation"[^>]*>换脑: new_task_turn</);
  assert.match(html, /data-wf-badge="rework"[^>]*>返修 #2</);
  assert.match(html, /data-wf-badge="verdict"[^>]*>通过</);
  assert.match(html, /data-wf-badge="deps"[^>]*>依赖: n_code_a, n_code_b</);

  // Blackboard preview
  assert.match(html, /team-wf-blackboard/);
  assert.match(html, /Deliver P1-1 waterfall view/);
  assert.match(html, /assets\/dashboard\.html/);

  // Handoff list + expanded detail
  assert.match(html, /data-handoff-id="ho_001"/);
  assert.match(html, /team-wf-handoff-detail/);
  assert.match(html, /48 unit tests passed/);
  assert.match(html, /tatai\/core\/orchestration\/dag_executor\.py/);

  // Switching to older run renders ALERT verdict and failed bar
  const olderHtml = renderTeamWaterfallPanel(trace, {
    expanded: true,
    selectedRunId: 'run_older',
  });
  assert.match(olderHtml, /data-node-id="n_old"/);
  assert.match(olderHtml, /data-wf-badge="verdict"[^>]*>返修</);
  assert.match(olderHtml, /team-wf-bar is-failed/);
});

test('renderTeamWaterfallPanel strictly escapes XSS payloads across all dynamic fields', async () => {
  const {renderTeamWaterfallPanel} = await loadWaterfall();
  const xss = '<img src=x onerror="alert(1)"><script>evil()</script>';
  const maliciousTrace = {
    runs: [
      {
        run_id: xss,
        status: 'completed',
        delivery_state: xss,
        total_duration_ms: 1000,
        summary: {node_count: 1, total_input_tokens: 100, total_cached_input_tokens: 50, total_output_tokens: 20},
        spans: [
          {
            node_id: xss,
            role_id: xss,
            task_kind: xss,
            status: 'completed',
            deps: [xss],
            offset_ms: 0,
            duration_ms: 1000,
            input_tokens: 100,
            cached_input_tokens: 50,
            output_tokens: 20,
            cache_hit_ratio: 0.5,
            attempt: 2,
            rotation_reason: xss,
            verdict: 'CLEAN',
            summary: xss,
          },
        ],
      },
    ],
    legacy_spans: [],
    blackboard: {
      version: 1,
      updated_by: xss,
      fields: {goals: [xss]},
    },
    handoffs: [
      {handoff_id: xss, from_role: xss, to_role: xss, summary: xss},
    ],
  };

  const html = renderTeamWaterfallPanel(maliciousTrace, {
    expanded: true,
    activeHandoff: {
      handoff_id: xss,
      from_role: xss,
      to_role: xss,
      summary: xss,
      verified_facts: [xss],
      changed_files: [xss],
    },
    error: xss,
    handoffError: xss,
  });

  assert.doesNotMatch(html, /<script>/i);
  assert.doesNotMatch(html, /<img\s/i);
  assert.match(html, /&lt;img src=x onerror=&quot;alert\(1\)&quot;&gt;&lt;script&gt;evil\(\)&lt;\/script&gt;/);
});

test('renderTeamWaterfallPanel supports legacy_spans fallback and empty/loading/error states', async () => {
  const {renderTeamWaterfallPanel} = await loadWaterfall();

  const legacyTrace = {
    runs: [],
    legacy_spans: [
      {
        node_id: 'ledger_1',
        role_id: '2-1',
        role_name: '独立研发',
        task_kind: '研发实现',
        status: 'completed',
        offset_ms: 0,
        duration_ms: 3200,
        input_tokens: 2000,
        cached_input_tokens: 800,
        output_tokens: 400,
        cache_hit_ratio: 0.4,
        source: 'legacy_ledger',
      },
    ],
    blackboard: {version: 0, fields: {}},
    handoffs: [],
  };
  const legacyHtml = renderTeamWaterfallPanel(legacyTrace, {expanded: true});
  assert.match(legacyHtml, /data-wf-source="legacy_ledger"/);
  assert.match(legacyHtml, /历史流水线视图/);
  assert.match(legacyHtml, /独立研发/);
  assert.match(legacyHtml, /3\.20s/);
  assert.match(legacyHtml, /缓存 40%/);

  const emptyHtml = renderTeamWaterfallPanel({runs: [], legacy_spans: []}, {expanded: true});
  assert.match(emptyHtml, /team-wf-empty/);
  assert.match(emptyHtml, /暂无节点执行瀑布记录/);

  const loadingHtml = renderTeamWaterfallPanel(null, {expanded: true, loading: true});
  assert.match(loadingHtml, /team-wf-loading/);

  const errorHtml = renderTeamWaterfallPanel(null, {expanded: true, error: 'HTTP 500'});
  assert.match(errorHtml, /team-wf-error/);
  assert.match(errorHtml, /HTTP 500/);
});

test('zh-CN and en-US i18n dictionaries define all teams.waterfall* keys in parity', async () => {
  const {ZH_CN} = await import('../web/src/i18n/zh-CN.js');
  const {EN_US} = await import('../web/src/i18n/en-US.js');

  const zhKeys = Object.keys(ZH_CN.teams).filter((k) => k.startsWith('waterfall')).sort();
  const enKeys = Object.keys(EN_US.teams).filter((k) => k.startsWith('waterfall')).sort();

  assert.ok(zhKeys.length >= 25, 'expected at least 25 waterfall i18n keys');
  assert.deepEqual(enKeys, zhKeys);
  for (const key of zhKeys) {
    assert.equal(typeof ZH_CN.teams[key], 'string');
    assert.ok(ZH_CN.teams[key].length > 0, `empty zh-CN teams.${key}`);
    assert.equal(typeof EN_US.teams[key], 'string');
    assert.ok(EN_US.teams[key].length > 0, `empty en-US teams.${key}`);
  }
});

test('formatWaterfallSummary maps all backend delivery_state enums without leaking raw underscore names', async () => {
  const {formatWaterfallSummary, renderTeamWaterfallPanel} = await loadWaterfall();
  const cases = [
    ['verified_deliverable', '可交付'],
    ['preview_pending_review', '待审查'],
    ['blocked_by_review', '已阻塞'],
    ['paused_needs_human', '待人工介入'],
    ['ready_to_merge', '待合回'],
    ['needs_review', '待审查'],
    ['blocked', '已阻塞'],
    ['merged', '已合回'],
    ['pending', '进行中'],
    ['in_progress', '进行中'],
  ];

  for (const [state, expectedLabel] of cases) {
    const run = {
      run_id: `run_${state}`,
      status: 'completed',
      delivery_state: state,
      total_duration_ms: 1000,
      summary: {node_count: 1, total_input_tokens: 100, total_cached_input_tokens: 0, total_output_tokens: 20},
      spans: [
        {
          node_id: 'n1',
          role_id: '2-1',
          task_kind: 'code',
          status: state === 'paused_needs_human' ? 'paused_needs_human' : 'completed',
          offset_ms: 0,
          duration_ms: 1000,
        },
      ],
    };
    const summary = formatWaterfallSummary(run);
    assert.equal(summary.deliveryLabel, expectedLabel, `delivery_state=${state}`);
    assert.ok(!summary.deliveryLabel.includes('_'), `deliveryLabel must not expose raw enum: ${summary.deliveryLabel}`);

    const html = renderTeamWaterfallPanel({runs: [run], legacy_spans: []}, {expanded: true});
    assert.match(html, new RegExp(expectedLabel));
    assert.doesNotMatch(html, new RegExp(`>${state}<`));
  }
});

test('bridge.js and shell.js both import teams/waterfall.js and mount Tatai.teamWaterfall', () => {
  const bridgeSrc = fs.readFileSync(path.join(ROOT, 'web/src/bridge.js'), 'utf8');
  const shellSrc = fs.readFileSync(path.join(ROOT, 'web/src/shell.js'), 'utf8');

  for (const [name, src] of [['bridge.js', bridgeSrc], ['shell.js', shellSrc]]) {
    assert.match(src, /import \* as teamWaterfall from '\.\/teams\/waterfall\.js';/, `${name} must import ./teams/waterfall.js`);
    assert.match(src, /\bteamWaterfall,/, `${name} must mount teamWaterfall on Tatai`);
  }
});

test('renderTeamWaterfallPanel renders control_channel badges, suppresses none/empty, and stays XSS-safe', async () => {
  const {renderTeamWaterfallPanel} = await loadWaterfall();
  const {ZH_CN} = await import('../web/src/i18n/zh-CN.js');
  const {EN_US} = await import('../web/src/i18n/en-US.js');

  assert.equal(ZH_CN.teams.waterfallChannelDesktopMcp, '桌面工具');
  assert.equal(ZH_CN.teams.waterfallChannelCliMcp, '原生工具');
  assert.equal(ZH_CN.teams.waterfallChannelLegacyTags, '标签回退');
  assert.equal(EN_US.teams.waterfallChannelDesktopMcp, 'Desktop Tool');
  assert.equal(EN_US.teams.waterfallChannelCliMcp, 'Native Tool');
  assert.equal(EN_US.teams.waterfallChannelLegacyTags, 'Tag Fallback');

  const xss = '<img src=x onerror="alert(1)"><script>evil()</script>';
  const trace = {
    runs: [
      {
        run_id: 'run_channels',
        status: 'completed',
        delivery_state: 'verified_deliverable',
        total_duration_ms: 4000,
        summary: {node_count: 6, total_input_tokens: 600, total_cached_input_tokens: 300, total_output_tokens: 120},
        spans: [
          {node_id: 'n_desktop', role_id: '3-1', task_kind: 'plan', status: 'completed', offset_ms: 0, duration_ms: 1000, control_channel: 'desktop_mcp'},
          {node_id: 'n_cli', role_id: '2-1', task_kind: 'code', status: 'completed', offset_ms: 1000, duration_ms: 1000, control_channel: 'cli_mcp'},
          {node_id: 'n_legacy', role_id: '1-2', task_kind: 'code', status: 'completed', offset_ms: 2000, duration_ms: 1000, control_channel: 'legacy_tags'},
          {node_id: 'n_none', role_id: '2-2', task_kind: 'review', status: 'completed', offset_ms: 3000, duration_ms: 500, control_channel: 'none'},
          {node_id: 'n_empty', role_id: '2-2', task_kind: 'review', status: 'completed', offset_ms: 3500, duration_ms: 250, control_channel: ''},
          {node_id: 'n_xss', role_id: '2-2', task_kind: 'review', status: 'completed', offset_ms: 3750, duration_ms: 250, control_channel: xss},
        ],
      },
    ],
    legacy_spans: [],
    blackboard: {version: 0, fields: {}},
    handoffs: [],
  };

  const htmlZh = renderTeamWaterfallPanel(trace, {expanded: true});
  assert.match(htmlZh, /class="team-wf-badge team-wf-badge-channel is-channel-desktop" data-wf-badge="control-channel" data-control-channel="desktop_mcp">桌面工具</);
  assert.match(htmlZh, /class="team-wf-badge team-wf-badge-channel is-channel-cli" data-wf-badge="control-channel" data-control-channel="cli_mcp">原生工具</);
  assert.match(htmlZh, /class="team-wf-badge team-wf-badge-fallback is-channel-legacy" data-wf-badge="control-channel" data-control-channel="legacy_tags">标签回退</);

  const channelMatches = htmlZh.match(/data-wf-badge="control-channel"/g) || [];
  assert.equal(channelMatches.length, 3, 'none/empty/unknown control_channel must not render noisy badges');
  assert.doesNotMatch(htmlZh, /<script>/i);
  assert.doesNotMatch(htmlZh, /<img\s/i);

  const enT = (key, _vars, fallback) => {
    const subKey = key.startsWith('teams.') ? key.slice('teams.'.length) : key;
    return EN_US.teams[subKey] || fallback || key;
  };
  const htmlEn = renderTeamWaterfallPanel(trace, {expanded: true, t: enT});
  assert.match(htmlEn, /data-control-channel="desktop_mcp">Desktop Tool</);
  assert.match(htmlEn, /data-control-channel="cli_mcp">Native Tool</);
  assert.match(htmlEn, /data-control-channel="legacy_tags">Tag Fallback</);
});

test('mountTeamWaterfallPanel applies bar left/width via CSSOM without inline style attributes', async () => {
  const {mountTeamWaterfallPanel} = await loadWaterfall();
  const prevDOMParser = globalThis.DOMParser;

  const parseBars = (html) => {
    const bars = [];
    const re = /class="[^"]*\bteam-wf-bar\b[^"]*"[^>]*data-left="([^"]+)"[^>]*data-width="([^"]+)"/g;
    let m;
    while ((m = re.exec(html))) {
      bars.push({
        dataset: {left: m[1], width: m[2]},
        style: {},
        getAttribute(name) {
          if (name === 'data-left') return m[1];
          if (name === 'data-width') return m[2];
          return null;
        },
      });
    }
    return bars;
  };

  let mountedNodes = [];
  let parsedBars = [];
  globalThis.DOMParser = class MockDOMParser {
    parseFromString(markup) {
      parsedBars = parseBars(markup);
      return {body: {childNodes: [{markup}]}};
    }
  };

  try {
    const container = {
      replaceChildren(...nodes) {
        mountedNodes = nodes;
      },
      querySelectorAll(selector) {
        assert.equal(selector, '.team-wf-bar[data-left][data-width]');
        return parsedBars;
      },
    };

    const html = mountTeamWaterfallPanel(container, makeSampleTrace(), {
      expanded: true,
      selectedRunId: 'run_latest',
    });

    assert.doesNotMatch(html, /\bstyle=/i);
    assert.equal(mountedNodes.length, 1);
    assert.equal(parsedBars.length, 3);
    assert.deepEqual(
      parsedBars.map((b) => ({left: b.style.left, width: b.style.width})),
      [
        {left: '0%', width: '40%'},
        {left: '5%', width: '2%'},
        {left: '40%', width: '60%'},
      ],
    );
  } finally {
    if (prevDOMParser === undefined) {
      delete globalThis.DOMParser;
    } else {
      globalThis.DOMParser = prevDOMParser;
    }
  }
});
