#!/usr/bin/env python3
"""Read-only offline historical replay and counterfactual A/B benchmark for Tower's 3-pool redesign.

Strictly opens ``teams.sqlite3`` in SQLite ``mode=ro`` URI mode, never mutates the DB,
and replays historical ``tiered-dev`` turns through production review & gate policies
(``review_guard`` and ``final_gate``) to quantify quota and latency impact.
"""

from __future__ import annotations

import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import re
import sqlite3
import statistics
import sys
import time
from typing import Any

REPO = Path(__file__).resolve().parents[1]
for _import_dir in (REPO, REPO / 'scripts'):
    if str(_import_dir) not in sys.path:
        sys.path.insert(0, str(_import_dir))

import eval_team_health  # noqa: E402
from tatai.core import final_gate, review_guard  # noqa: E402

DEFAULT_DB_PATH = eval_team_health.DEFAULT_DB_PATH

# Sensible empirical fallbacks when a dataset bucket has fewer than 3 samples.
DEFAULT_EMPIRICAL_PRIORS: dict[str, tuple[float, float]] = {
    'review_neon_medium': (35_000.0, 35.0),
    'review_neon_high': (107_000.0, 208.0),
    'review_aiden_light': (35_000.0, 35.0),
    'research_aiden_61': (60_000.0, 45.0),
    'research_gemini': (109_000.0, 172.0),
    'gate_aiden_light': (18_000.0, 20.0),
    'gate_aiden_full': (35_000.0, 35.0),
    'gate_codex_full': (55_000.0, 60.0),
    'ops_unittest_hop': (25_000.0, 30.0),
}

_UNIT_TEST_ONLY_RE = re.compile(
    r'pytest|unittest|make\s+test|npm\s+test|vitest|jest|单测|单元测试|跑测试|测试通过',
    re.IGNORECASE,
)
_HEAVY_OPS_RE = re.compile(
    r'deploy|install|打包|构建|发布|上线|真机|浏览器|e2e|端到端|重启|build[-_]release',
    re.IGNORECASE,
)

LIVE_AB_BENCHMARK_CHECKLIST: list[dict[str, Any]] = [
    {
        'id': 'A1',
        'tier': 'A',
        'title': 'Pure Q&A / Codebase Inspection',
        'scenario': 'Zero-edit codebase question answered directly by @2-2 or read-only lookup.',
        'pass_gates': [
            '0 code edits & 0 gate calls (pure_query skip)',
            'Gemini scarce uncached tokens <= 15k (or 0 if Aiden research)',
            'Turn wall time <= 1.5 min',
        ],
    },
    {
        'id': 'A2',
        'tier': 'A',
        'title': 'Docs / i18n / CSS Low-Risk Asset Edit',
        'scenario': 'Low-risk markdown, stylesheet, or locale update via @1-2.',
        'pass_gates': [
            '1-2:code routed to aiden_gw/gpt-6.1-sol',
            'Light review offloaded to aiden_abundant & A-tier verified gate skipped',
            'Gemini scarce uncached tokens == 0; wall time <= 3.0 min',
        ],
    },
    {
        'id': 'A3',
        'tier': 'A',
        'title': 'Standalone Unit-Test Addition',
        'scenario': 'Add or fix tests under tests/ without touching production runtime code.',
        'pass_gates': [
            '1-2:code & light review on aiden_abundant',
            'All added tests pass; fast-track gate skipped or light Aiden gate',
            'Gemini scarce uncached tokens == 0',
        ],
    },
    {
        'id': 'B1',
        'tier': 'B',
        'title': 'Single-Module Bugfix with In-Turn Self-Test',
        'scenario': '1-2:research + 2-1:code self-testing bugfix + 1-shard heterogeneous standard review.',
        'pass_gates': [
            'Research offloaded to aiden_abundant; 0 standalone 1-2:ops unit-test hops',
            'Standard review = 1 shard on neon-medium (100% heterogeneous)',
            'review/code uncached ratio <= 1.1; clean gate on aiden_abundant',
        ],
    },
    {
        'id': 'B2',
        'tier': 'B',
        'title': 'Single-Track Feature Endpoint + UI Wiring',
        'scenario': 'End-to-end feature change across 2-4 production files.',
        'pass_gates': [
            'No auto-sharded review explosion (<= 1 standard shard)',
            'Prod review heterogeneous rate == 100%',
            'Wall time reduced >= 30% vs pre-redesign Tier B baseline',
        ],
    },
    {
        'id': 'B3',
        'tier': 'B',
        'title': 'Review REVISE -> Rework -> Incremental Re-Review',
        'scenario': 'Coder addresses a standard review REVISE finding and passes on round 2.',
        'pass_gates': [
            'Round 2 re-review uses warm/incremental micro diff (<= 1 shard)',
            'Rework succeeds cleanly with post_review_gate_reject_rate == 0%',
            'Total review/code uncached ratio <= 1.1',
        ],
    },
    {
        'id': 'C1',
        'tier': 'C',
        'title': 'High-Risk / Sensitive Core Refactor',
        'scenario': 'Changes touching auth, final_gate, or team_orchestrator escalated to @3-1.',
        'pass_gates': [
            'Deep review (neon-high) triggered and capped at <= 2 shards',
            'Prod review heterogeneous rate == 100%',
            'Final gate safety preserved (full gate PASS, 0 regressions)',
        ],
    },
    {
        'id': 'C2',
        'tier': 'C',
        'title': 'Multi-Slice Parallel Implementation',
        'scenario': '>= 2 disjoint code slices executed concurrently under @3-1.',
        'pass_gates': [
            'Review wave capped at <= 2 shards (never 3-8 shards)',
            'review/code uncached ratio <= 1.1',
            'Gemini scarce tokens reduced >= 40% vs historical multi-shard baseline',
        ],
    },
    {
        'id': 'C3',
        'tier': 'C',
        'title': 'Full-Stack Delivery + @qa E2E Verification',
        'scenario': 'Complex delivery with @qa browser/CLI verification and full final gate.',
        'pass_gates': [
            '@qa step routed to aiden_abundant (aiden_gw/gpt-6.1-sol)',
            'Deep review <= 2 shards & 100% heterogeneous',
            'Final gate PASS with zero follow-up user defect signals',
        ],
    },
]


def _safe_div(num: float, den: float) -> float | None:
    return eval_team_health._safe_div(num, den)


def _percentile(values: list[float], pct: float) -> float | None:
    return eval_team_health._percentile(values, pct)


def _parse_since_or_until(raw: str | None) -> float | None:
    if raw is None or not str(raw).strip():
        return None
    val = eval_team_health.parse_timestamp(raw)
    if val is None:
        raise ValueError(f'Invalid timestamp: {raw}')
    return val


def _scale_step_cost(
    obs_tok: float,
    obs_dur_ms: float,
    src_prior_tok: float,
    src_prior_dur_ms: float,
    dst_tok: float,
    dst_dur_ms: float,
) -> tuple[float, float]:
    """Scale counterfactual step cost cleanly across both production and small-fixture scales."""
    if obs_tok <= 0.0:
        proj_tok = 0.0
    elif obs_tok >= dst_tok:
        proj_tok = float(dst_tok)
    else:
        ratio = min(1.0, float(dst_tok) / max(1.0, float(src_prior_tok)))
        proj_tok = float(obs_tok) * ratio

    if obs_dur_ms <= 0.0:
        proj_dur = 0.0
    elif obs_dur_ms >= dst_dur_ms:
        proj_dur = float(dst_dur_ms)
    else:
        dur_ratio = min(1.0, float(dst_dur_ms) / max(1.0, float(src_prior_dur_ms)))
        proj_dur = float(obs_dur_ms) * dur_ratio

    return proj_tok, proj_dur


def calibrate_empirical_priors(turns: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Compute empirical per-tier / per-model medians from dataset turns with fallbacks."""
    tok_samples: dict[str, list[float]] = {k: [] for k in DEFAULT_EMPIRICAL_PRIORS}
    dur_samples: dict[str, list[float]] = {k: [] for k in DEFAULT_EMPIRICAL_PRIORS}

    for turn in turns:
        for entry in turn['entries']:
            ek = entry['entry_kind']
            meta = entry['meta']
            rid = (entry['role_id'] or '').strip()
            if ek == 'role_reply':
                rm = eval_team_health.extract_reply_metrics(meta)
                tok = rm['uncached_tokens']
                dur_sec = rm['duration_ms'] / 1000.0
                model = str(meta.get('effective_model') or meta.get('model') or '').strip().lower()
                host = str(meta.get('host') or '').strip().lower()
                pool = eval_team_health.classify_quota_pool(model, host)
                action = str(meta.get('action_mode') or '').strip().lower()
                verdict = str(meta.get('verdict') or '').strip().upper()
                rt = str(meta.get('review_tier') or '').strip().lower()
                is_rev = action == 'review' or verdict in ('PASS', 'REVISE')
                bucket: str | None = None
                if is_rev:
                    if pool == 'aiden_abundant':
                        bucket = 'review_aiden_light'
                    elif 'neon-high' in model or (rt == 'deep' and pool == 'gemini_scarce' and 'neon-medium' not in model):
                        bucket = 'review_neon_high'
                    elif 'neon-medium' in model or (rt == 'standard' and pool == 'gemini_scarce'):
                        bucket = 'review_neon_medium'
                elif action == 'research':
                    if pool == 'aiden_abundant':
                        bucket = 'research_aiden_61'
                    elif pool == 'gemini_scarce':
                        bucket = 'research_gemini'
                elif rid == '1-2' and action == 'ops':
                    bucket = 'ops_unittest_hop'
                if bucket:
                    if tok > 0:
                        tok_samples[bucket].append(tok)
                    if dur_sec > 0:
                        dur_samples[bucket].append(dur_sec)
            elif ek == 'gate':
                rm = eval_team_health.extract_reply_metrics(meta)
                tok = rm['uncached_tokens']
                dur_ms = rm['duration_ms'] if rm['duration_ms'] > 0 else eval_team_health._nonneg_num(meta.get('duration_ms'))
                dur_sec = dur_ms / 1000.0
                model = str(meta.get('effective_model') or meta.get('model') or '').strip().lower()
                host = str(meta.get('host') or '').strip().lower()
                pool = eval_team_health.classify_quota_pool(model, host)
                g_tier = str(meta.get('gate_tier') or '').strip().lower()
                g_bucket: str | None = None
                if pool == 'aiden_abundant':
                    g_bucket = 'gate_aiden_light' if g_tier == 'light' else 'gate_aiden_full'
                elif pool == 'codex_official' and g_tier == 'full':
                    g_bucket = 'gate_codex_full'
                if g_bucket:
                    if tok > 0:
                        tok_samples[g_bucket].append(tok)
                    if dur_sec > 0:
                        dur_samples[g_bucket].append(dur_sec)

    calibrated: dict[str, dict[str, Any]] = {}
    for key, (def_tok, def_sec) in DEFAULT_EMPIRICAL_PRIORS.items():
        ts = tok_samples[key]
        ds = dur_samples[key]
        use_emp_tok = len(ts) >= 3
        use_emp_dur = len(ds) >= 3
        calibrated[key] = {
            'uncached_tokens': float(statistics.median(ts)) if use_emp_tok else float(def_tok),
            'duration_sec': float(statistics.median(ds)) if use_emp_dur else float(def_sec),
            'token_samples': len(ts),
            'duration_samples': len(ds),
            'source': 'empirical' if (use_emp_tok or use_emp_dur) else 'fallback',
        }
    return calibrated


def _empty_accumulator() -> dict[str, Any]:
    return {
        'pools': {
            p: {'steps': 0, 'uncached_tokens': 0.0, 'duration_ms': 0.0}
            for p in eval_team_health.QUOTA_POOL_KEYS
        },
        'review_shards': 0,
        'auto_sharded_review_steps': 0,
        'review_uncached_tokens': 0.0,
        'code_uncached_tokens': 0.0,
        'prod_review_total': 0,
        'prod_review_heterogeneous': 0,
        'research_by_pool': {
            p: {'steps': 0, 'uncached_tokens': 0.0}
            for p in eval_team_health.QUOTA_POOL_KEYS
        },
        'gate_by_tier_pool': {},
        'tier_wall_mins': {'A': [], 'B': [], 'C': []},
        'offloaded_research_steps': 0,
        'merged_review_waves': 0,
        'eliminated_ops_hops': 0,
        'skipped_gates': 0,
        'offloaded_gates': 0,
    }


def _finalize_summary(acc: dict[str, Any], *, is_projected: bool = False) -> dict[str, Any]:
    total_tok = sum(float(p['uncached_tokens']) for p in acc['pools'].values())
    total_dur_ms = sum(float(p['duration_ms']) for p in acc['pools'].values())
    pools_out = {
        p: {
            'steps': int(st['steps']),
            'uncached_tokens': float(st['uncached_tokens']),
            'uncached_share': _safe_div(float(st['uncached_tokens']), total_tok),
            'duration_min': float(st['duration_ms']) / 60000.0,
            'duration_share': _safe_div(float(st['duration_ms']), total_dur_ms),
        }
        for p, st in acc['pools'].items()
    }
    tier_wall = {
        t: {
            'turns': len(vals),
            'median_wall_min': statistics.median(vals) if vals else None,
            'p90_wall_min': _percentile(vals, 90.0),
            'mean_wall_min': statistics.mean(vals) if vals else None,
        }
        for t, vals in acc['tier_wall_mins'].items()
    }
    out = {
        'pools': pools_out,
        'total_uncached_tokens': total_tok,
        'review_shards': int(acc['review_shards']),
        'auto_sharded_review_steps': int(acc['auto_sharded_review_steps']),
        'review_uncached_tokens': float(acc['review_uncached_tokens']),
        'code_uncached_tokens': float(acc['code_uncached_tokens']),
        'review_to_code_uncached_ratio': _safe_div(
            float(acc['review_uncached_tokens']),
            float(acc['code_uncached_tokens']),
        ),
        'prod_review_total': int(acc['prod_review_total']),
        'prod_review_heterogeneous': int(acc['prod_review_heterogeneous']),
        'prod_review_heterogeneous_rate': _safe_div(
            int(acc['prod_review_heterogeneous']),
            int(acc['prod_review_total']),
        ),
        'research_by_pool': {
            p: {
                'steps': int(st['steps']),
                'uncached_tokens': float(st['uncached_tokens']),
            }
            for p, st in acc['research_by_pool'].items()
        },
        'gate_by_tier_pool': dict(sorted(acc['gate_by_tier_pool'].items())),
        'tier_wall_time': tier_wall,
    }
    if is_projected:
        out.update({
            'offloaded_research_steps': int(acc['offloaded_research_steps']),
            'merged_review_waves': int(acc['merged_review_waves']),
            'eliminated_ops_hops': int(acc['eliminated_ops_hops']),
            'skipped_gates': int(acc['skipped_gates']),
            'offloaded_gates': int(acc['offloaded_gates']),
        })
    return out


def _record_pool_step(acc: dict[str, Any], pool: str, tok: float, dur_ms: float) -> None:
    acc['pools'][pool]['steps'] += 1
    acc['pools'][pool]['uncached_tokens'] += float(tok)
    acc['pools'][pool]['duration_ms'] += float(dur_ms)


def _is_unittest_only_ops_hop(entry: dict[str, Any]) -> bool:
    meta = entry['meta']
    text = ' '.join(
        str(x or '') for x in (entry.get('text'), meta.get('phase_label'), meta.get('brief'))
    ).strip()
    if _HEAVY_OPS_RE.search(text):
        return False
    if not text:
        return True
    return bool(_UNIT_TEST_ONLY_RE.search(text))


def _segment_review_waves(entries: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """Group consecutive review replies within a turn into waves."""
    waves: list[list[dict[str, Any]]] = []
    current_wave: list[dict[str, Any]] = []
    current_round: int | None = None

    for entry in entries:
        ek = entry['entry_kind']
        meta = entry['meta']
        if ek == 'role_reply':
            action = str(meta.get('action_mode') or '').strip().lower()
            verdict = str(meta.get('verdict') or '').strip().upper()
            is_rev = action == 'review' or verdict in ('PASS', 'REVISE')
            if is_rev:
                rev_round = eval_team_health._parse_int(meta.get('review_round'))
                if current_wave and rev_round is not None and current_round is not None and rev_round != current_round:
                    waves.append(current_wave)
                    current_wave = []
                current_wave.append(entry)
                if rev_round is not None:
                    current_round = rev_round
                continue
            if eval_team_health._is_coordinator_reply((entry['role_id'] or '').strip(), meta):
                continue
        if ek in ('handoff', 'system', 'user_confirmation'):
            continue
        if current_wave:
            waves.append(current_wave)
            current_wave = []
            current_round = None

    if current_wave:
        waves.append(current_wave)
    return waves


def _replay_turn(
    turn: dict[str, Any],
    *,
    cal: dict[str, dict[str, Any]],
    base_acc: dict[str, Any],
    proj_acc: dict[str, Any],
) -> None:
    info = eval_team_health._analyze_turn(turn)
    turn_tier = info['turn_tier']
    coder_family = info['primary_coder_family']
    entries = turn['entries']

    waves = _segment_review_waves(entries)
    wave_by_first_id: dict[int, list[dict[str, Any]]] = {}
    review_entry_ids: set[int] = set()
    for wave in waves:
        wave_by_first_id[id(wave[0])] = wave
        for item in wave:
            review_entry_ids.add(id(item))

    # Pre-scan turn evidence for real final_gate.explain_gate_mode()
    executed_roles: list[str] = []
    has_code_action = False
    has_ops_action = False
    has_passing_verification = False
    has_failure_signal = bool(info['has_gate_reject'])
    max_changed_lines = 0
    for entry in entries:
        ek = entry['entry_kind']
        meta = entry['meta']
        rid = (entry['role_id'] or '').strip()
        if ek == 'role_reply':
            if not eval_team_health._is_coordinator_reply(rid, meta) and rid and rid not in executed_roles:
                executed_roles.append(rid)
            action = str(meta.get('action_mode') or '').strip().lower()
            verdict = str(meta.get('verdict') or '').strip().upper()
            if action == 'code':
                has_code_action = True
            if action == 'ops':
                has_ops_action = True
                if not meta.get('worker_error'):
                    has_passing_verification = True
            if meta.get('worker_error') or verdict == 'REVISE':
                has_failure_signal = True
            cl = eval_team_health._parse_int(meta.get('changed_lines'))
            if cl is not None and cl > max_changed_lines:
                max_changed_lines = cl
    # Clear failure flag if review ultimately passed after a rework round and no gate rejected
    if info['has_review_pass'] and not info['has_gate_reject']:
        last_rev_verdicts = [
            str(e['meta'].get('verdict') or '').strip().upper()
            for e in entries
            if e['entry_kind'] == 'role_reply' and str(e['meta'].get('verdict') or '').strip().upper() in ('PASS', 'REVISE')
        ]
        if last_rev_verdicts and last_rev_verdicts[-1] == 'PASS':
            has_failure_signal = any(
                e['entry_kind'] == 'role_reply' and bool(e['meta'].get('worker_error'))
                for e in entries
            )

    changed_files_list = sorted(info['unique_changed_files'])
    if not has_passing_verification and changed_files_list and final_gate._is_pure_doc_changes(changed_files_list):
        has_passing_verification = True
    if not has_passing_verification and turn_tier == 'A' and info['has_review_pass']:
        has_passing_verification = True

    inferred_changed_lines = (
        max_changed_lines
        if max_changed_lines > 0
        else (10 if turn_tier == 'A' and len(changed_files_list) <= 2 else len(changed_files_list) * 40)
    )
    gate_turn_ctx = {
        'turn_read_only': len(changed_files_list) == 0 and not has_code_action and not has_ops_action,
        'pure_query': len(changed_files_list) == 0 and not has_code_action and not has_ops_action and len(info['handoffs']) == 0,
        'executed_roles': executed_roles,
        'changed_files': changed_files_list,
        'changed_file_count': len(changed_files_list),
        'changed_lines': inferred_changed_lines,
        'has_independent_review': bool(info['has_review_pass']),
        'has_passing_verification': has_passing_verification,
        'has_failure_signal': has_failure_signal,
        'previous_rejection': bool(info['has_gate_reject']),
        'acceptance_items': [],
    }
    gate_cfg = {'final_gate': {'enabled': True}}

    saved_wall_ms = 0.0
    prev_non_coord: tuple[str, str] | None = None

    for entry in entries:
        ek = entry['entry_kind']
        meta = entry['meta']
        rid = (entry['role_id'] or '').strip()

        if ek == 'gate':
            g_verdict = str(meta.get('gate_verdict') or meta.get('verdict') or '').strip().upper()
            g_tier = str(meta.get('gate_tier') or 'full').strip().lower() or 'full'
            g_model = meta.get('effective_model') or meta.get('model')
            g_host = meta.get('host')
            g_pool = eval_team_health.classify_quota_pool(g_model, g_host)
            gm = eval_team_health.extract_reply_metrics(meta)
            g_tok = gm['uncached_tokens']
            g_dur_ms = gm['duration_ms'] if gm['duration_ms'] > 0 else eval_team_health._nonneg_num(meta.get('duration_ms'))

            b_key = f'{g_tier}:{g_pool}'
            base_acc['gate_by_tier_pool'][b_key] = base_acc['gate_by_tier_pool'].get(b_key, 0) + 1
            if g_model or g_host:
                _record_pool_step(base_acc, g_pool, g_tok, g_dur_ms)

            explained_tier, _ = final_gate.explain_gate_mode(gate_cfg, gate_turn_ctx)
            all_low_risk_or_empty = (not changed_files_list) or all(
                eval_team_health._is_low_risk_asset_path(p) for p in changed_files_list
            )
            skip_a_tier = (
                turn_tier == 'A'
                and all_low_risk_or_empty
                and not has_failure_signal
                and (has_passing_verification or len(changed_files_list) == 0)
            )
            if explained_tier == 'skip' or skip_a_tier:
                proj_acc['skipped_gates'] += 1
                proj_acc['gate_by_tier_pool']['skip:none'] = proj_acc['gate_by_tier_pool'].get('skip:none', 0) + 1
                saved_wall_ms += g_dur_ms
            elif not has_failure_signal and g_verdict != 'REJECT':
                proj_tier = explained_tier if explained_tier in ('light', 'full') else g_tier
                proj_pool = 'aiden_abundant'
                if g_pool != 'aiden_abundant':
                    proj_acc['offloaded_gates'] += 1
                p_key = f'{proj_tier}:{proj_pool}'
                proj_acc['gate_by_tier_pool'][p_key] = proj_acc['gate_by_tier_pool'].get(p_key, 0) + 1
                cal_key = 'gate_aiden_light' if proj_tier == 'light' else 'gate_aiden_full'
                src_key = 'gate_codex_full'
                p_tok, p_dur = _scale_step_cost(
                    g_tok,
                    g_dur_ms,
                    cal[src_key]['uncached_tokens'],
                    cal[src_key]['duration_sec'] * 1000.0,
                    cal[cal_key]['uncached_tokens'],
                    cal[cal_key]['duration_sec'] * 1000.0,
                )
                _record_pool_step(proj_acc, proj_pool, p_tok, p_dur)
                saved_wall_ms += max(0.0, g_dur_ms - p_dur)
            else:
                proj_pool = 'codex_official'
                p_key = f'full:{proj_pool}'
                proj_acc['gate_by_tier_pool'][p_key] = proj_acc['gate_by_tier_pool'].get(p_key, 0) + 1
                _record_pool_step(proj_acc, proj_pool, g_tok, g_dur_ms)
            continue

        if ek != 'role_reply':
            continue

        if id(entry) in review_entry_ids:
            wave = wave_by_first_id.get(id(entry))
            if wave is None:
                continue  # Already processed when its wave's first shard was visited

            wave_durs: list[float] = []
            wave_toks: list[float] = []
            wave_files_set: list[str] = []
            wave_round = 1
            wave_lines = 0
            for shard in wave:
                sm = shard['meta']
                rm = eval_team_health.extract_reply_metrics(sm)
                s_dur = info['reply_net_durations'].get(id(shard), rm['duration_ms'])
                s_tok = rm['uncached_tokens']
                s_model = sm.get('effective_model') or sm.get('model')
                s_host = sm.get('host')
                s_pool = eval_team_health.classify_quota_pool(s_model, s_host)
                s_rt = str(sm.get('review_tier') or '').strip().lower()
                s_files = list(sm.get('changed_files') or [])
                for fpath in s_files:
                    if isinstance(fpath, str) and fpath.strip() and fpath.strip() not in wave_files_set:
                        wave_files_set.append(fpath.strip())
                r_round = eval_team_health._parse_int(sm.get('review_round'))
                if r_round is not None and r_round > wave_round:
                    wave_round = r_round
                r_lines = eval_team_health._parse_int(sm.get('changed_lines'))
                if r_lines is not None and r_lines > wave_lines:
                    wave_lines = r_lines

                wave_durs.append(s_dur)
                wave_toks.append(s_tok)
                base_acc['review_shards'] += 1
                if sm.get('auto_sharded_review'):
                    base_acc['auto_sharded_review_steps'] += 1
                base_acc['review_uncached_tokens'] += s_tok
                _record_pool_step(base_acc, s_pool, s_tok, s_dur)

                chk_files = s_files or changed_files_list
                is_low_risk = (
                    s_rt == 'light'
                    or (not s_rt and bool(chk_files) and all(eval_team_health._is_low_risk_asset_path(p) for p in chk_files))
                )
                if not is_low_risk:
                    base_acc['prod_review_total'] += 1
                    rev_fam = eval_team_health._model_family(s_model, s_host)
                    if rev_fam != 'other' and coder_family != 'other' and rev_fam != coder_family:
                        base_acc['prod_review_heterogeneous'] += 1

            eff_wave_files = wave_files_set or changed_files_list
            tier_res = review_guard.classify_review_tier(
                eff_wave_files,
                brief=turn.get('user_text') or '',
                file_count=len(eff_wave_files),
                changed_lines=wave_lines,
                review_round=wave_round,
                is_low_risk_path_fn=eval_team_health._is_low_risk_asset_path,
            )
            proj_rt = tier_res['tier']
            proj_reasons = tier_res.get('reasons') or []
            max_shards = 2 if proj_rt == 'deep' else 1
            planned = review_guard.plan_review_shards_by_diff_budget(
                None,
                eff_wave_files,
                max_shards=max_shards,
                separate_low_risk=True,
                is_low_risk_path_fn=eval_team_health._is_low_risk_asset_path,
            )
            proj_shard_count = min(2, max(1, len(planned))) if proj_rt == 'deep' else 1
            if len(wave) > proj_shard_count:
                proj_acc['merged_review_waves'] += 1

            avg_obs_tok = statistics.mean(wave_toks) if wave_toks else 0.0
            avg_obs_dur = statistics.mean(wave_durs) if wave_durs else 0.0
            is_pure_low_risk_light = (proj_rt == 'light' and 'low_risk_assets' in proj_reasons)

            if is_pure_low_risk_light:
                proj_pool = 'aiden_abundant'
                dst_key = 'review_aiden_light'
                is_prod_rev = False
            elif proj_rt == 'deep':
                proj_pool = 'codex_official' if coder_family == 'gemini' else 'gemini_scarce'
                dst_key = 'review_neon_high'
                is_prod_rev = True
            else:
                proj_pool = 'codex_official' if coder_family == 'gemini' else 'gemini_scarce'
                dst_key = 'review_neon_medium'
                is_prod_rev = True

            src_key = 'review_neon_high'
            p_shard_tok, p_shard_dur = _scale_step_cost(
                avg_obs_tok,
                avg_obs_dur,
                cal[src_key]['uncached_tokens'],
                cal[src_key]['duration_sec'] * 1000.0,
                cal[dst_key]['uncached_tokens'],
                cal[dst_key]['duration_sec'] * 1000.0,
            )

            proj_shard_durs: list[float] = []
            for _ in range(proj_shard_count):
                proj_acc['review_shards'] += 1
                proj_acc['review_uncached_tokens'] += p_shard_tok
                _record_pool_step(proj_acc, proj_pool, p_shard_tok, p_shard_dur)
                proj_shard_durs.append(p_shard_dur)
                if is_prod_rev:
                    proj_acc['prod_review_total'] += 1
                    # Projected routing explicitly picks heterogeneous pool vs coder_family
                    proj_acc['prod_review_heterogeneous'] += 1

            batch_ids = {s['meta'].get('parallel_batch_id') for s in wave if s['meta'].get('parallel_batch_id')}
            was_parallel = len(wave) > 1 and (len(batch_ids) == 1 or any(s['meta'].get('auto_sharded_review') for s in wave))
            obs_wave_wall = max(wave_durs, default=0.0) if was_parallel else sum(wave_durs)
            proj_wave_wall = max(proj_shard_durs, default=0.0) if (proj_shard_count > 1 and was_parallel) else sum(proj_shard_durs)
            saved_wall_ms += max(0.0, obs_wave_wall - proj_wave_wall)
            prev_non_coord = (rid, 'review')
            continue

        # Non-review role_reply
        rm = eval_team_health.extract_reply_metrics(meta)
        dur_ms = info['reply_net_durations'].get(id(entry), rm['duration_ms'])
        tok = rm['uncached_tokens']
        model = meta.get('effective_model') or meta.get('model')
        host = meta.get('host')
        pool = eval_team_health.classify_quota_pool(model, host)
        action = str(meta.get('action_mode') or '').strip().lower()
        is_coord = eval_team_health._is_coordinator_reply(rid, meta)

        _record_pool_step(base_acc, pool, tok, dur_ms)
        if action == 'code':
            base_acc['code_uncached_tokens'] += tok
        elif action == 'research':
            base_acc['research_by_pool'][pool]['steps'] += 1
            base_acc['research_by_pool'][pool]['uncached_tokens'] += tok

        # Counterfactual projection for non-review role_reply
        if action == 'research' and pool == 'gemini_scarce':
            proj_acc['offloaded_research_steps'] += 1
            p_tok, p_dur = _scale_step_cost(
                tok,
                dur_ms,
                cal['research_gemini']['uncached_tokens'],
                cal['research_gemini']['duration_sec'] * 1000.0,
                cal['research_aiden_61']['uncached_tokens'],
                cal['research_aiden_61']['duration_sec'] * 1000.0,
            )
            _record_pool_step(proj_acc, 'aiden_abundant', p_tok, p_dur)
            proj_acc['research_by_pool']['aiden_abundant']['steps'] += 1
            proj_acc['research_by_pool']['aiden_abundant']['uncached_tokens'] += p_tok
            saved_wall_ms += max(0.0, dur_ms - p_dur)
        elif (
            turn_tier == 'B'
            and rid == '1-2'
            and action == 'ops'
            and prev_non_coord == ('2-1', 'code')
            and _is_unittest_only_ops_hop(entry)
        ):
            proj_acc['eliminated_ops_hops'] += 1
            saved_wall_ms += dur_ms
        else:
            _record_pool_step(proj_acc, pool, tok, dur_ms)
            if action == 'code':
                proj_acc['code_uncached_tokens'] += tok
            elif action == 'research':
                proj_acc['research_by_pool'][pool]['steps'] += 1
                proj_acc['research_by_pool'][pool]['uncached_tokens'] += tok

        if not is_coord:
            prev_non_coord = (rid, action)

    obs_wall_min = float(info['wall_min'])
    proj_wall_min = max(0.0, obs_wall_min - (saved_wall_ms / 60000.0))
    base_acc['tier_wall_mins'][turn_tier].append(obs_wall_min)
    proj_acc['tier_wall_mins'][turn_tier].append(proj_wall_min)


def run_benchmark(
    *,
    db_path: str = DEFAULT_DB_PATH,
    preset: str = 'tiered-dev',
    hours: float = 24.0,
    since_str: str | None = None,
    until_str: str | None = None,
) -> dict[str, Any]:
    """Execute read-only DB load and replay historical turns through the redesign policy."""
    end_ts = _parse_since_or_until(until_str)
    if end_ts is None:
        end_ts = time.time()
    start_ts = _parse_since_or_until(since_str)
    if start_ts is None:
        start_ts = end_ts - max(0.0, float(hours)) * 3600.0

    conn = eval_team_health.open_readonly_db(db_path)
    try:
        total_sessions, all_turns = eval_team_health.load_session_turns(conn, preset=preset)
    finally:
        conn.close()

    selected = [t for t in all_turns if start_ts <= t['user_created_at'] <= end_ts]
    active_sessions = {t['root_session_id'] for t in selected}

    # Calibrate empirical priors from the loaded dataset (preferring selected window if sufficient)
    cal = calibrate_empirical_priors(selected if len(selected) >= 3 else all_turns)

    base_acc = _empty_accumulator()
    proj_acc = _empty_accumulator()
    for turn in selected:
        _replay_turn(turn, cal=cal, base_acc=base_acc, proj_acc=proj_acc)

    baseline = _finalize_summary(base_acc, is_projected=False)
    projected = _finalize_summary(proj_acc, is_projected=True)

    gem_before = baseline['pools']['gemini_scarce']['uncached_tokens']
    gem_after = projected['pools']['gemini_scarce']['uncached_tokens']
    gem_saved = gem_before - gem_after
    gem_reduction_rate = _safe_div(gem_saved, gem_before)

    codex_before = baseline['pools']['codex_official']['uncached_tokens']
    codex_after = projected['pools']['codex_official']['uncached_tokens']
    codex_change_rate = _safe_div(codex_after - codex_before, codex_before)

    aiden_before = baseline['pools']['aiden_abundant']['uncached_tokens']
    aiden_after = projected['pools']['aiden_abundant']['uncached_tokens']
    aiden_share_after = projected['pools']['aiden_abundant']['uncached_share']

    shards_before = baseline['review_shards']
    shards_after = projected['review_shards']
    shards_reduction_rate = _safe_div(shards_before - shards_after, shards_before)

    tier_wall_reduction: dict[str, dict[str, float | None]] = {}
    for t_key in ('A', 'B', 'C'):
        b_med = baseline['tier_wall_time'][t_key]['median_wall_min']
        p_med = projected['tier_wall_time'][t_key]['median_wall_min']
        red_rate = (
            _safe_div(b_med - p_med, b_med)
            if (b_med is not None and p_med is not None)
            else None
        )
        tier_wall_reduction[t_key] = {
            'before_median_min': b_med,
            'after_median_min': p_med,
            'reduction_rate': red_rate,
        }

    delta = {
        'gemini_scarce_uncached_before': gem_before,
        'gemini_scarce_uncached_after': gem_after,
        'gemini_scarce_uncached_saved': gem_saved,
        'gemini_scarce_reduction_rate': gem_reduction_rate,
        'codex_official_uncached_before': codex_before,
        'codex_official_uncached_after': codex_after,
        'codex_official_change_rate': codex_change_rate,
        'aiden_abundant_uncached_before': aiden_before,
        'aiden_abundant_uncached_after': aiden_after,
        'aiden_abundant_absorption_share': aiden_share_after,
        'review_shards_before': shards_before,
        'review_shards_after': shards_after,
        'review_shards_reduction_rate': shards_reduction_rate,
        'review_to_code_ratio_before': baseline['review_to_code_uncached_ratio'],
        'review_to_code_ratio_after': projected['review_to_code_uncached_ratio'],
        'prod_review_heterogeneous_rate_before': baseline['prod_review_heterogeneous_rate'],
        'prod_review_heterogeneous_rate_after': projected['prod_review_heterogeneous_rate'],
        'tier_wall_reduction': tier_wall_reduction,
    }

    return {
        'db_path': os.path.abspath(os.path.expanduser(db_path)),
        'preset': preset,
        'generated_at': time.time(),
        'window': {
            'start': start_ts,
            'end': end_ts,
            'start_iso': eval_team_health.format_timestamp(start_ts),
            'end_iso': eval_team_health.format_timestamp(end_ts),
            'hours': (end_ts - start_ts) / 3600.0,
        },
        'counts': {
            'preset_sessions': total_sessions,
            'active_sessions': len(active_sessions),
            'turns': len(selected),
            'tier_turns': {
                t_key: baseline['tier_wall_time'][t_key]['turns']
                for t_key in ('A', 'B', 'C')
            },
        },
        'calibration': cal,
        'baseline': baseline,
        'projected': projected,
        'delta': delta,
        'live_ab_checklist': LIVE_AB_BENCHMARK_CHECKLIST,
    }


def _fmt_int(val: float | None) -> str:
    return '-' if val is None else f'{round(val):,}'


def _fmt_pct(val: float | None) -> str:
    return '-' if val is None else f'{val * 100:.1f}%'


def _fmt_min(val: float | None) -> str:
    return '-' if val is None else f'{val:.1f}m'


def _fmt_ratio(val: float | None) -> str:
    return '-' if val is None else f'{val:.2f}'


def render_markdown(report: dict[str, Any]) -> str:
    """Render offline replay report and live A/B checklist into Markdown."""
    win = report['window']
    cnt = report['counts']
    base = report['baseline']
    proj = report['projected']
    delta = report['delta']
    tt = cnt['tier_turns']

    lines: list[str] = [
        f"# 多 Agent 编队三池重塑离线回放基准报告 ({report['preset']})",
        '',
        f"- **回放窗口**: `{win['start_iso']}` ~ `{win['end_iso']}` "
        f"(轮次 {cnt['turns']} | 会话 {cnt['active_sessions']}/{cnt['preset_sessions']} | "
        f"Tier A/B/C = {tt['A']}/{tt['B']}/{tt['C']})",
        f"- **Gemini 稀缺池消减**: `{_fmt_int(delta['gemini_scarce_uncached_before'])}` -> "
        f"`{_fmt_int(delta['gemini_scarce_uncached_after'])}` "
        f"(节省 **{_fmt_int(delta['gemini_scarce_uncached_saved'])}**, "
        f"**{_fmt_pct(delta['gemini_scarce_reduction_rate'])}**)",
        f"- **Codex 官方池变化**: `{_fmt_int(delta['codex_official_uncached_before'])}` -> "
        f"`{_fmt_int(delta['codex_official_uncached_after'])}` "
        f"({_fmt_pct(delta['codex_official_change_rate'])})",
        f"- **Aiden 充裕池承接**: `{_fmt_int(delta['aiden_abundant_uncached_before'])}` -> "
        f"`{_fmt_int(delta['aiden_abundant_uncached_after'])}` "
        f"(全量占比 **{_fmt_pct(delta['aiden_abundant_absorption_share'])}**)",
        f"- **Review 治理**: 分片数 `{delta['review_shards_before']}` -> `{delta['review_shards_after']}` "
        f"(消减 {_fmt_pct(delta['review_shards_reduction_rate'])}) | "
        f"`review/code` 比 `{_fmt_ratio(delta['review_to_code_ratio_before'])}` -> "
        f"`{_fmt_ratio(delta['review_to_code_ratio_after'])}` | "
        f"生产异构覆盖率 `{_fmt_pct(delta['prod_review_heterogeneous_rate_before'])}` -> "
        f"**{_fmt_pct(delta['prod_review_heterogeneous_rate_after'])}**",
        '',
        '## 三池配额对比 (Baseline vs Projected)',
        '',
        '| 配额池 | 基线非缓存Token (占比) | 重塑后非缓存Token (占比) | 基线 Steps | 重塑后 Steps |',
        '|---|---:|---:|---:|---:|',
    ]

    for pkey, plabel in (
        ('gemini_scarce', 'Gemini 稀缺池 (`gemini_scarce`)'),
        ('codex_official', 'Codex 官方池 (`codex_official`)'),
        ('aiden_abundant', 'Aiden 充裕池 (`aiden_abundant`)'),
        ('claude_other', 'Claude / 其他 (`claude_other`)'),
    ):
        bp = base['pools'][pkey]
        pp = proj['pools'][pkey]
        lines.append(
            f"| {plabel} | {_fmt_int(bp['uncached_tokens'])} ({_fmt_pct(bp['uncached_share'])}) | "
            f"{_fmt_int(pp['uncached_tokens'])} ({_fmt_pct(pp['uncached_share'])}) | "
            f"{bp['steps']} | {pp['steps']} |"
        )

    lines.extend([
        '',
        f"> ℹ️ 策略触发统计: Research 迁移至 Aiden `{proj['offloaded_research_steps']}` 步 | "
        f"Review 分片合并 `{proj['merged_review_waves']}` 波 | "
        f"消除 B-tier 独立单测跳 `{proj['eliminated_ops_hops']}` 步 | "
        f"门禁跳过 `{proj['skipped_gates']}` 次 / 迁移至 Aiden `{proj['offloaded_gates']}` 次",
        '',
        '## A / B / C 分层预计耗时改善',
        '',
        '| 分层 | 轮次 | 基线中位耗时 | 重塑后中位耗时 | 耗时降幅 |',
        '|---|---:|---:|---:|---:|',
    ])
    for t_key in ('A', 'B', 'C'):
        tw = delta['tier_wall_reduction'][t_key]
        lines.append(
            f"| Tier {t_key} | {tt[t_key]} | {_fmt_min(tw['before_median_min'])} | "
            f"{_fmt_min(tw['after_median_min'])} | {_fmt_pct(tw['reduction_rate'])} |"
        )

    lines.extend([
        '',
        '## 9-Task Live A/B Benchmark Checklist',
        '',
        '| ID | Tier | 任务 | 通过门槛 (Pass/Fail Gates) |',
        '|---|:---:|---|---|',
    ])
    for task in report['live_ab_checklist']:
        gates_str = '; '.join(task['pass_gates'])
        lines.append(f"| {task['id']} | {task['tier']} | {task['title']} | {gates_str} |")

    return '\n'.join(lines) + '\n'


def audit_team_session(
    conn: sqlite3.Connection,
    team_sid: str,
    *,
    single_wall_min: float | None = None,
) -> dict[str, Any]:
    """Load a single team session read-only and compute a critical-path & 3-pool A/B autopsy."""
    sid = str(team_sid or '').strip()
    if not sid:
        raise ValueError('team_sid must be non-empty')
    if single_wall_min is not None and float(single_wall_min) < 0.0:
        raise ValueError('single_wall_min must be non-negative')

    tables = {
        row[0]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    }
    if 'team_sessions' not in tables or 'team_ledger' not in tables:
        raise ValueError('Missing team_sessions or team_ledger table')

    sess_row = conn.execute(
        'SELECT config_json FROM team_sessions WHERE root_session_id = ?',
        (sid,),
    ).fetchone()
    ledger_rows = conn.execute(
        'SELECT seq, entry_kind, role_id, text, meta_json, created_at '
        'FROM team_ledger WHERE root_session_id = ? ORDER BY seq ASC',
        (sid,),
    ).fetchall()

    if sess_row is None and not ledger_rows:
        raise ValueError(f'Team session not found: {sid}')

    cfg = eval_team_health._safe_json_loads(sess_row[0]) if sess_row else {}
    preset_id = str(cfg.get('id') or cfg.get('preset_id') or cfg.get('preset') or '').strip() or 'unknown'

    session_turns: list[dict[str, Any]] = []
    last_gate_meta: dict[str, Any] | None = None
    for seq, entry_kind, role_id, text, meta_raw, created_at_raw in ledger_rows:
        ts = eval_team_health.parse_timestamp(created_at_raw)
        if ts is None:
            continue
        meta = eval_team_health._safe_json_loads(meta_raw)
        ek = str(entry_kind or '')
        entry = {
            'seq': int(seq),
            'entry_kind': ek,
            'role_id': role_id,
            'text': text or '',
            'meta': meta,
            'created_at': ts,
        }
        if ek == 'gate':
            last_gate_meta = meta
        if ek == 'user':
            session_turns.append({
                'root_session_id': sid,
                'user_seq': int(seq),
                'user_created_at': ts,
                'user_text': entry['text'],
                'entries': [],
                'next_user_text': None,
            })
        else:
            if not session_turns:
                session_turns.append({
                    'root_session_id': sid,
                    'user_seq': int(seq),
                    'user_created_at': ts,
                    'user_text': '',
                    'entries': [],
                    'next_user_text': None,
                })
            session_turns[-1]['entries'].append(entry)

    for idx in range(len(session_turns) - 1):
        session_turns[idx]['next_user_text'] = session_turns[idx + 1]['user_text']

    if session_turns:
        min_ts = min(t['user_created_at'] for t in session_turns)
        max_ts = max(t['user_created_at'] for t in session_turns)
        win_eval = eval_team_health.evaluate_window(
            session_turns,
            min_ts - 1.0,
            max_ts + 1.0,
            inclusive_end=True,
            total_preset_sessions=1,
        )
    else:
        win_eval = eval_team_health.evaluate_window([], 0.0, 1.0, inclusive_end=True, total_preset_sessions=1)

    team_wall_min = 0.0
    human_wait_min = 0.0
    triage_ms = 0.0
    escalation_overhead_ms = 0.0
    review_test_ms = 0.0
    for turn in session_turns:
        info = eval_team_health._analyze_turn(turn)
        sp = eval_team_health._compute_turn_speed_stats(turn, info)
        team_wall_min += float(info['wall_min'])
        human_wait_min += float(info['human_wait_min'])
        triage_ms += float(sp['triage_2_2_ms'])
        escalation_overhead_ms += float(sp['escalation_overhead_ms'])
        review_test_ms += float(sp['review_test_ms'])

    single_val = float(single_wall_min) if single_wall_min is not None else None
    delta_min = (team_wall_min - single_val) if single_val is not None else None
    delta_pct = _safe_div(delta_min, single_val) if (delta_min is not None and single_val is not None) else None
    ab_verdict = ('PASS' if team_wall_min <= single_val else 'FAIL') if single_val is not None else None

    tpq = win_eval['three_pool_quota']
    ch = win_eval['choreography_health']
    sh = win_eval['speed_health']
    total_uncached_tokens = sum(float(p['uncached_tokens']) for p in tpq['pools'].values())

    gate_meta = last_gate_meta or {}
    final_gate_tier = str(gate_meta.get('gate_tier') or '').strip() or None
    tier_reason = str(gate_meta.get('tier_reason') or '').strip() or None
    gate_model = str(gate_meta.get('effective_model') or gate_meta.get('model') or '').strip() or None
    gate_verdict = str(gate_meta.get('gate_verdict') or gate_meta.get('verdict') or '').strip().upper() or None

    return {
        'team_sid': sid,
        'preset': preset_id,
        'turns': len(session_turns),
        'team_wall_min': team_wall_min,
        'human_wait_min': human_wait_min,
        'single_wall_min': single_val,
        'delta_min': delta_min,
        'delta_pct': delta_pct,
        'ab_verdict': ab_verdict,
        'three_pool_quota': {
            'pools': tpq['pools'],
            'total_uncached_tokens': total_uncached_tokens,
        },
        'review_uncached_tokens': ch['review_uncached_tokens'],
        'code_uncached_tokens': ch['code_uncached_tokens'],
        'review_to_code_uncached_ratio': ch['review_to_code_uncached_ratio'],
        'prod_review_total': ch['prod_review_total'],
        'prod_review_heterogeneous': ch['prod_review_heterogeneous'],
        'prod_review_heterogeneous_rate': ch['prod_review_heterogeneous_rate'],
        'critical_path': {
            'triage_min': triage_ms / 60000.0,
            'escalation_overhead_min': escalation_overhead_ms / 60000.0,
            'coding_straggler_ratio': sh['straggler_ratio_median'],
            'parallel_coding_waves': sh['parallel_coding_waves'],
            'review_test_min': review_test_ms / 60000.0,
            'consecutive_unchanged_ops_retries': sh['consecutive_unchanged_ops_retries'],
            'redundant_ops_retry_blocked_count': sh['redundant_ops_retry_blocked_count'],
            'auto_chained_steps': sh['auto_chained_steps'],
            'final_gate_tier': final_gate_tier,
            'tier_reason': tier_reason,
            'model': gate_model,
            'final_gate_verdict': gate_verdict,
        },
        'speed_health': sh,
    }


def render_session_audit_markdown(audit: dict[str, Any]) -> str:
    """Render single-session A/B autopsy into crisp Markdown."""
    cp = audit['critical_path']
    pools = audit['three_pool_quota']['pools']
    verdict = audit.get('ab_verdict')
    if verdict is not None and audit.get('single_wall_min') is not None:
        delta = audit.get('delta_min') or 0.0
        sign = '+' if delta > 0 else ''
        ab_line = (
            f"**{verdict}** (`team={audit['team_wall_min']:.2f}m` vs "
            f"`single={audit['single_wall_min']:.2f}m`, delta `{sign}{delta:.2f}m`)"
        )
    else:
        ab_line = f"`team={audit['team_wall_min']:.2f}m` (未指定 `--single-wall-min`)"

    strag_s = (
        f"{cp['coding_straggler_ratio']:.2f}x"
        if cp.get('coding_straggler_ratio') is not None
        else '-'
    )
    lines: list[str] = [
        f"# Live Single-vs-Team A/B 会话解剖 ({audit['team_sid']})",
        '',
        f"- **Preset**: `{audit['preset']}` | **轮次**: {audit['turns']} | **人工等待**: `{audit['human_wait_min']:.2f}m`",
        f"- **A/B 耗时对决**: {ab_line}",
        f"- **编排效率**: `review/code` 非缓存比 `{_fmt_ratio(audit['review_to_code_uncached_ratio'])}` | "
        f"生产异构 Review 率 `{_fmt_pct(audit['prod_review_heterogeneous_rate'])}` "
        f"({audit['prod_review_heterogeneous']}/{audit['prod_review_total']})",
        '',
        '## 三池 Token 拆解 (3-Pool Breakdown)',
        '',
        '| 配额池 | Steps | 非缓存 Token (占比) | 活跃耗时 |',
        '|---|---:|---:|---:|',
    ]
    for pkey, plabel in (
        ('gemini_scarce', 'Gemini 稀缺池 (`gemini_scarce`)'),
        ('codex_official', 'Codex 官方池 (`codex_official`)'),
        ('aiden_abundant', 'Aiden 充裕池 (`aiden_abundant`)'),
        ('claude_other', 'Claude / 其他 (`claude_other`)'),
    ):
        ps = pools.get(pkey) or {}
        lines.append(
            f"| {plabel} | {ps.get('steps', 0)} | "
            f"{_fmt_int(ps.get('uncached_tokens'))} ({_fmt_pct(ps.get('uncached_share'))}) | "
            f"{_fmt_min(ps.get('duration_min'))} |"
        )

    lines.extend([
        '',
        '## 关键路径拆解 (Critical-Path Breakdown)',
        '',
        '| 维度 | 数值 |',
        '|---|---:|',
        f"| `triage_min` (`2-2` 非审协调) | {cp['triage_min']:.2f}m |",
        f"| `escalation_overhead_min` (`2-2`+`3-1`) | {cp['escalation_overhead_min']:.2f}m |",
        f"| `coding_straggler_ratio` (波次={cp['parallel_coding_waves']}) | {strag_s} |",
        f"| `review_test_min` (Review + Ops/QA + Gate) | {cp['review_test_min']:.2f}m |",
        f"| `consecutive_unchanged_ops_retries` | {cp['consecutive_unchanged_ops_retries']} |",
        f"| `redundant_ops_retry_blocked_count` | {cp['redundant_ops_retry_blocked_count']} |",
        f"| `auto_chained_steps` (省去主控唤醒) | {cp.get('auto_chained_steps', 0)} |",
        f"| `final_gate_tier` / `tier_reason` / `model` | `{cp['final_gate_tier'] or '-'}` / `{cp['tier_reason'] or '-'}` / `{cp['model'] or '-'}` |",
    ])
    return '\n'.join(lines) + '\n'


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description='Read-only offline historical replay & A/B benchmark for Tower 3-pool team redesign',
    )
    parser.add_argument('--db', default=DEFAULT_DB_PATH, help='Path to teams.sqlite3')
    parser.add_argument('--preset', default='tiered-dev', help='Preset ID filter (default: tiered-dev)')
    parser.add_argument('--since', default=None, help='Window start (ISO-8601 or unix epoch)')
    parser.add_argument('--until', '--now', dest='until', default=None, help='Window end (ISO-8601 or unix epoch)')
    parser.add_argument('--hours', type=float, default=24.0, help='Lookback hours when --since is omitted')
    parser.add_argument('--audit-session', default=None, help='Audit a specific root_session_id read-only')
    parser.add_argument(
        '--single-wall-min',
        type=float,
        default=None,
        help='Single-agent baseline wall time in minutes for PASS/FAIL A/B comparison with --audit-session',
    )
    parser.add_argument('--json-out', default=None, help='Optional output file path for JSON report')
    parser.add_argument('--md-out', default=None, help='Optional output file path for Markdown report')
    parser.add_argument(
        '--format',
        choices=('markdown', 'json'),
        default='markdown',
        help='Stdout output format (markdown or json)',
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    try:
        if args.audit_session:
            conn = eval_team_health.open_readonly_db(args.db)
            try:
                report = audit_team_session(
                    conn,
                    args.audit_session,
                    single_wall_min=args.single_wall_min,
                )
            finally:
                conn.close()
            md_text = render_session_audit_markdown(report)
        else:
            report = run_benchmark(
                db_path=args.db,
                preset=args.preset,
                hours=args.hours,
                since_str=args.since,
                until_str=args.until,
            )
            md_text = render_markdown(report)
    except (FileNotFoundError, sqlite3.Error, ValueError) as exc:
        print(f'Error: {exc}', file=sys.stderr)
        return 2

    json_text = json.dumps(report, ensure_ascii=False, indent=2) + '\n'

    if args.json_out:
        out_p = Path(os.path.expanduser(args.json_out))
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(json_text, encoding='utf-8')
    if args.md_out:
        out_p = Path(os.path.expanduser(args.md_out))
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(md_text, encoding='utf-8')

    if args.format == 'json':
        print(json_text, end='')
    else:
        print(md_text, end='')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
