#!/usr/bin/env python3
"""Read-only multi-agent team telemetry health evaluator and before/after comparator.

Reads Tower's ``teams.sqlite3`` strictly in SQLite ``mode=ro`` (Python stdlib only),
segments ledgers into user turns, and computes a 3-layer scorecard plus unit-output
normalized metrics with traffic-light grading and optional baseline comparison.
"""

from __future__ import annotations

import argparse
from datetime import datetime
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import statistics
import sys
import time
from typing import Any

DEFAULT_DB_PATH = os.path.expanduser('~/Library/Application Support/Tower/teams.sqlite3')

HIGH_TIER_ROLES = frozenset({
    '3-1', '2-2', '2-1',
    'lead', 'architect', 'coder', 'reviewer', 'code-reviewer',
})
LOW_TIER_ROLES = frozenset({
    '1-2', 'operator', 'qa', 'researcher', 'ops',
})
HIGH_EFFORT_VALUES = frozenset({'high', 'xhigh', 'max'})

REVIEW_PASS_VERDICTS = frozenset({'PASS'})
REVIEW_REVISE_VERDICTS = frozenset({'REVISE'})
GATE_REJECT_VERDICTS = frozenset({'REJECT', 'FUSE_WARNING'})

DEFECT_SIGNAL_RE = re.compile(
    r'还有\s*bug|没修好|有短板|不生效|没生效|失败了|报错了|还是不行|回退|有缺陷|漏做|漏了',
    re.IGNORECASE,
)
PURE_QUESTION_PREFIX_RE = re.compile(r'(?:是否|是不是|有没有|会不会|能否|可否|如果)')
TOWER_TAG_RE = re.compile(r'<tower-[a-z0-9-]+>.*?</tower-[a-z0-9-]+>', re.DOTALL | re.IGNORECASE)
CLAUSE_SPLIT_RE = re.compile(r'[。！？\n；;?!]+')
OPS_FAILURE_SIGNAL_RE = re.compile(
    r'^\s*(?-i:Traceback \(most recent call last\)|FAILED\b|(?:FAIL|ERROR):)'
    r'|(?:\bexit\s+code|\breturncode|退出码)\s*[:=：]?\s*[`*]*\s*-?[1-9]\d*\b',
    re.MULTILINE | re.IGNORECASE,
)

MIN_ESCALATED_SAMPLE = 15


def parse_timestamp(value: Any) -> float | None:
    """Parse unix epoch float/int or ISO-8601 string into unix epoch seconds."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        fval = float(value)
        return fval if math.isfinite(fval) else None
    text = str(value).strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        pass
    if text.endswith('Z'):
        text = text[:-1] + '+00:00'
    dt = datetime.fromisoformat(text)
    return dt.timestamp()


def format_timestamp(epoch: float | None) -> str:
    """Format unix epoch seconds as local ISO-like timestamp string."""
    if epoch is None:
        return '-'
    return datetime.fromtimestamp(epoch).strftime('%Y-%m-%d %H:%M:%S')


def _safe_json_loads(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except (TypeError, ValueError):
        return {}


def _nonneg_num(val: Any) -> float:
    if isinstance(val, bool):
        return 0.0
    if isinstance(val, (int, float)) and math.isfinite(val) and val >= 0:
        return float(val)
    return 0.0


def _percentile(values: list[float], pct: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    idx = (len(ordered) - 1) * (pct / 100.0)
    lo = math.floor(idx)
    hi = math.ceil(idx)
    if lo == hi:
        return float(ordered[int(idx)])
    return float(ordered[lo] * (hi - idx) + ordered[hi] * (idx - lo))


def _parse_int(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, int):
        return val
    if isinstance(val, float) and math.isfinite(val):
        return int(val)
    try:
        return int(str(val).strip())
    except (TypeError, ValueError):
        return None


def _safe_div(num: float, den: float) -> float | None:
    if den <= 0:
        return None
    return float(num) / float(den)


def _is_coordinator_reply(role_id: str, meta: dict[str, Any]) -> bool:
    """Determine whether a role_reply entry represents a coordinator turn rather than a worker receipt."""
    explicit = meta.get('is_coordinator')
    if explicit is not None:
        return bool(explicit)
    if meta.get('delegated_to'):
        return True
    action_mode = str(meta.get('action_mode') or '').strip().lower()
    if action_mode in ('code', 'ops', 'review', 'plan', 'research') or meta.get('slot_id'):
        return False
    rid = (role_id or '').strip().lower()
    return rid in ('3-1', '2-2', 'lead') or action_mode == 'escalate'


def _has_model_metadata(meta: dict[str, Any]) -> bool:
    """Return True if reply metadata carries a non-empty effective_model or model."""
    return bool(
        str(meta.get('effective_model') or '').strip()
        or str(meta.get('model') or '').strip()
    )


TRACKED_MODEL_BUCKETS = ('gpt-6.1-sol', 'aiu-gpt-6.1-sol', 'team-gpt-6.1', 'gpt-6.2-sol')
QUOTA_POOL_KEYS = ('gemini_scarce', 'codex_official', 'aiden_abundant', 'claude_other')

_LOW_RISK_DOC_EXTS = ('.md', '.markdown', '.txt', '.rst', '.adoc')
_LOW_RISK_STYLE_EXTS = ('.css', '.scss', '.sass', '.less')
_LOW_RISK_TEST_SUFFIXES = ('_test.py', '_test.go', '_test.rs')
_LOW_RISK_TEST_CASE_SUFFIXES = ('Test.java', 'Test.kt', 'Tests.swift')
_HIGH_RISK_PATH_RE = re.compile(
    r'(?<![a-z0-9])(?:'
    r'auth(?:entication|orization)?|oauth2?|sso|login|tokens?|jwt|permissions?|rbac|acl|polic(?:y|ies)|'
    r'security|crypto|secrets?|credentials?|sandbox|hook[-_]bridge|'
    r'pay|payments?|billing|checkout|wallets?|refunds?|invoices?|pricing|subscriptions?|orders?|'
    r'team[-_]orchestrator|final[-_]gate|guards?|state[-_]machine|migrations?|schemas?|'
    r'install[-_]app|build[-_]release|deploy(?:ment)?s?|releases?|rollbacks?|dockerfile|'
    r'docker[-_]compose|k8s|helm|terraform'
    r')(?![a-z0-9])'
)
_HIGH_RISK_DIR_RE = re.compile(r'(?:^|/)\.github/workflows(?:/|$)')
_SENSITIVE_PATH_RE = re.compile(
    r'(?:^|[/._-])(?:'
    r'auth|oauth|sso|session|token|jwt|permission|rbac|acl|security|crypto|secret|credential|password|'
    r'pay|payment|billing|checkout|wallet|refund|invoice|order|migration|schema|deploy|release|rollback|'
    r'dockerfile|k8s|helm|terraform'
    r')(?:$|[/._-])'
)


def classify_quota_pool(raw_model: Any, host: Any = None) -> str:
    """Classify an invocation into 'aiden_abundant', 'gemini_scarce', 'codex_official', or 'claude_other'."""
    model = str(raw_model or '').strip().lower()
    if model.startswith('aiden_gw/'):
        return 'aiden_abundant'
    host_norm = str(host or '').strip().lower()
    if model.startswith(('gemini-', 'neon-')) or host_norm == 'antigravity':
        return 'gemini_scarce'
    if model.startswith(('gpt-', 'o1', 'o3', 'o4', 'codex')) or host_norm == 'codex':
        return 'codex_official'
    return 'claude_other'


def _model_family(raw_model: Any, host: Any = None) -> str:
    """Normalize model string (stripping 'aiden_gw/') into 'gemini', 'gpt', 'claude', or 'other'."""
    model = str(raw_model or '').strip().lower()
    if model.startswith('aiden_gw/'):
        model = model[len('aiden_gw/'):]
    if model.startswith(('gemini', 'neon', 'carbon')):
        return 'gemini'
    if model.startswith(('gpt', 'aiu-gpt', 'team-gpt', 'o1', 'o3', 'o4', 'codex')):
        return 'gpt'
    if model.startswith(('claude', 'opus', 'sonnet', 'haiku')):
        return 'claude'
    host_norm = str(host or '').strip().lower()
    if host_norm == 'antigravity':
        return 'gemini'
    if host_norm == 'codex':
        return 'gpt'
    if host_norm == 'claude':
        return 'claude'
    return 'other'


def _is_low_risk_asset_path(path: Any) -> bool:
    """Return True only for pure non-high-risk tests, docs, style sheets, or static locale dictionaries."""
    clean = str(path or '').strip().removesuffix(' (已删除/还原)').replace('\\', '/').lstrip('./')
    if not clean or clean.endswith('/'):
        return False
    lower = clean.lower()
    parts = lower.split('/')
    basename = clean.rsplit('/', 1)[-1]
    lower_base = basename.lower()
    in_test_dir = 'tests' in parts[:-1] or '__tests__' in parts[:-1]
    if '.' not in basename and not in_test_dir:
        return False
    is_doc_or_test = (
        lower_base.endswith(_LOW_RISK_DOC_EXTS)
        or in_test_dir
        or (lower_base.startswith('test_') and lower_base.endswith('.py'))
        or lower_base.endswith(_LOW_RISK_TEST_SUFFIXES)
        or '.test.' in lower_base
        or '.spec.' in lower_base
        or basename.endswith(_LOW_RISK_TEST_CASE_SUFFIXES)
    )
    if not is_doc_or_test:
        words = re.sub(r'(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])', '_', clean).lower()
        snake = re.sub(r'([a-z0-9])([A-Z])', r'\1_\2', clean).lower()
        if _HIGH_RISK_PATH_RE.search(words) or _HIGH_RISK_DIR_RE.search(lower) or _SENSITIVE_PATH_RE.search(snake):
            return False
    if is_doc_or_test:
        return True
    if lower_base.endswith(_LOW_RISK_STYLE_EXTS):
        return True
    if lower.startswith(('i18n/', 'locales/')) or '/i18n/' in lower or '/locales/' in lower:
        return True
    return False


def _turn_primary_coder_family(replies: list[dict[str, Any]]) -> str:
    """Determine the primary coder family for heterogeneous review verification."""
    code_replies = [
        r for r in replies
        if str(r['meta'].get('action_mode') or '').strip().lower() == 'code'
    ]
    if not code_replies:
        code_replies = [
            r for r in replies
            if (r['role_id'] or '').strip() in ('2-1', '1-2', 'coder')
            and (r['meta'].get('changed_files') or [])
        ]
    if not code_replies:
        return 'gpt'
    for pref in ('2-1', 'coder', '1-2'):
        for r in code_replies:
            if (r['role_id'] or '').strip() == pref:
                meta = r['meta']
                fam = _model_family(meta.get('effective_model') or meta.get('model'), meta.get('host'))
                if fam != 'other':
                    return fam
                if pref in ('2-1', '1-2'):
                    return 'gpt'
    for r in code_replies:
        meta = r['meta']
        fam = _model_family(meta.get('effective_model') or meta.get('model'), meta.get('host'))
        if fam != 'other':
            return fam
    return 'gpt'


def _model_family_bucket(raw_model: Any) -> str:
    """Normalize provider-prefixed model names into comparison family buckets."""
    text = str(raw_model or '').strip()
    if not text:
        return 'unknown'
    lowered = text.lower()
    if lowered in ('aiden_gw/gpt-6.1-sol', 'gpt-6.1-sol'):
        return 'gpt-6.1-sol'
    if lowered in ('aiden_gw/aiu-gpt-6.1-sol', 'aiu-gpt-6.1-sol'):
        return 'aiu-gpt-6.1-sol'
    if lowered in ('aiden_gw/team-gpt-6.1', 'team-gpt-6.1'):
        return 'team-gpt-6.1'
    if lowered == 'gpt-6.2-sol':
        return 'gpt-6.2-sol'
    return text


def classify_role_tier(role_id: str | None, meta: dict[str, Any]) -> str:
    """Classify a reply into 'high' or 'low' tier by role_id first, then effort fallback."""
    rid = (role_id or '').strip().lower()
    if rid in HIGH_TIER_ROLES:
        return 'high'
    if rid in LOW_TIER_ROLES:
        return 'low'
    eff = str(meta.get('effective_effort') or meta.get('effort') or '').strip().lower()
    return 'high' if eff in HIGH_EFFORT_VALUES else 'low'


def extract_reply_metrics(meta: dict[str, Any]) -> dict[str, float]:
    """Extract duration_ms, human_wait_ms, raw_duration_ms and token breakdown from reply meta."""
    tm = meta.get('turn_metrics')
    if not isinstance(tm, dict):
        tm = {}
    duration_ms = _nonneg_num(tm.get('duration_ms'))
    human_wait_ms = _nonneg_num(tm.get('human_wait_ms'))
    raw_duration_ms = _nonneg_num(tm.get('raw_duration_ms'))
    input_tokens = _nonneg_num(tm.get('input_tokens'))
    cache_read_tokens = _nonneg_num(tm.get('cache_read_tokens'))
    cache_write_tokens = _nonneg_num(tm.get('cache_write_tokens'))
    output_tokens = _nonneg_num(tm.get('output_tokens'))
    total_tokens = _nonneg_num(tm.get('tokens') if tm.get('tokens') is not None else tm.get('total_tokens'))

    if input_tokens == 0.0 and cache_write_tokens == 0.0 and output_tokens == 0.0 and total_tokens > 0.0:
        uncached_tokens = max(0.0, total_tokens - cache_read_tokens)
    else:
        uncached_tokens = input_tokens + cache_write_tokens + output_tokens
        # Infer overlapping vs separate cache writes from the reported total,
        # never from the model name. Ties and missing totals keep legacy accounting.
        without_write = input_tokens + cache_read_tokens + output_tokens
        if (total_tokens > 0.0 and cache_write_tokens > 0.0
                and abs(total_tokens - without_write)
                < abs(total_tokens - (without_write + cache_write_tokens))):
            uncached_tokens = input_tokens + output_tokens

    metrics = {
        'duration_ms': duration_ms,
        'human_wait_ms': human_wait_ms,
        'raw_duration_ms': raw_duration_ms,
        'input_tokens': input_tokens,
        'cache_read_tokens': cache_read_tokens,
        'cache_write_tokens': cache_write_tokens,
        'output_tokens': output_tokens,
        'total_tokens': total_tokens,
        'uncached_tokens': uncached_tokens,
    }
    for key in ('first_call_input_tokens', 'first_call_cache_read_tokens'):
        if tm.get(key) is not None:
            metrics[key] = _nonneg_num(tm[key])
    return metrics


def has_defect_signal(user_text: str) -> bool:
    """Detect user defect/rework complaint while excluding pure hypothetical questions like '是否...'."""
    if not user_text:
        return False
    cleaned = TOWER_TAG_RE.sub(' ', user_text)
    for clause in CLAUSE_SPLIT_RE.split(cleaned):
        clause = clause.strip()
        if not clause:
            continue
        for match in DEFECT_SIGNAL_RE.finditer(clause):
            prefix = clause[:match.start()]
            if not PURE_QUESTION_PREFIX_RE.search(prefix):
                return True
    return False


def open_readonly_db(db_path: str) -> sqlite3.Connection:
    """Open SQLite database strictly in read-only URI mode."""
    abs_path = os.path.abspath(os.path.expanduser(db_path))
    if not os.path.exists(abs_path):
        raise FileNotFoundError(f'Database file not found: {abs_path}')
    return sqlite3.connect(f'{Path(abs_path).as_uri()}?mode=ro', uri=True)


def load_session_turns(conn: sqlite3.Connection, preset: str = 'tiered-dev') -> tuple[int, list[dict[str, Any]]]:
    """Load matching team sessions and segment team_ledger entries into user turns."""
    tables = {
        row[0]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    }
    if 'team_sessions' not in tables or 'team_ledger' not in tables:
        return 0, []

    session_rows = conn.execute(
        'SELECT root_session_id, config_json FROM team_sessions'
    ).fetchall()

    preset_filter = (preset or '').strip()
    match_all = preset_filter.lower() == 'all' or preset_filter == ''
    matched_sids: set[str] = set()
    for rsid, cfg_raw in session_rows:
        cfg = _safe_json_loads(cfg_raw)
        sid_preset = str(cfg.get('id') or cfg.get('preset_id') or cfg.get('preset') or '').strip()
        if match_all or sid_preset == preset_filter:
            matched_sids.add(rsid)

    if not matched_sids:
        return 0, []

    ledger_rows = conn.execute(
        'SELECT seq, root_session_id, entry_kind, role_id, text, meta_json, created_at '
        'FROM team_ledger ORDER BY root_session_id ASC, seq ASC'
    ).fetchall()

    turns_by_session: dict[str, list[dict[str, Any]]] = {}
    for seq, rsid, entry_kind, role_id, text, meta_raw, created_at_raw in ledger_rows:
        if rsid not in matched_sids:
            continue
        ts = parse_timestamp(created_at_raw)
        if ts is None:
            continue
        meta = _safe_json_loads(meta_raw)
        entry = {
            'seq': int(seq),
            'entry_kind': str(entry_kind or ''),
            'role_id': role_id,
            'text': text or '',
            'meta': meta,
            'created_at': ts,
        }
        if entry['entry_kind'] == 'user':
            turns_by_session.setdefault(rsid, []).append({
                'root_session_id': rsid,
                'user_seq': int(seq),
                'user_created_at': ts,
                'user_text': entry['text'],
                'user_meta': meta,
                'entries': [],
                'next_user_text': None,
            })
        else:
            sess_turns = turns_by_session.get(rsid)
            if sess_turns:
                sess_turns[-1]['entries'].append(entry)

    all_turns: list[dict[str, Any]] = []
    for sess_turns in turns_by_session.values():
        for idx, turn in enumerate(sess_turns):
            if idx + 1 < len(sess_turns):
                turn['next_user_text'] = sess_turns[idx + 1]['user_text']
            all_turns.append(turn)

    return len(matched_sids), all_turns


def _analyze_turn(turn: dict[str, Any]) -> dict[str, Any]:
    entries = turn['entries']
    replies = [e for e in entries if e['entry_kind'] == 'role_reply']
    handoffs = [e for e in entries if e['entry_kind'] == 'handoff']
    gates = [e for e in entries if e['entry_kind'] == 'gate']

    unique_files: set[str] = set()
    for e in replies:
        for path in (e['meta'].get('changed_files') or []):
            if isinstance(path, str) and path.strip():
                unique_files.add(path.strip())

    sum_duration_ms = 0.0
    sum_uncached = 0.0
    turn_human_wait_ms = 0.0
    pending_confirm_gap_ms = 0.0
    prev_ts = turn['user_created_at']
    reply_net_durations: dict[int, float] = {}

    for e in entries:
        ek = e['entry_kind']
        ts = e['created_at']
        if ek == 'user_confirmation':
            gap_ms = max(0.0, (ts - prev_ts) * 1000.0)
            pending_confirm_gap_ms += gap_ms
        elif ek == 'role_reply':
            rm = extract_reply_metrics(e['meta'])
            dur = rm['duration_ms']
            hw = rm['human_wait_ms']
            if hw > 0.0:
                turn_human_wait_ms += hw
                net_dur = dur
                pending_confirm_gap_ms = 0.0
            elif pending_confirm_gap_ms > 0.0:
                turn_human_wait_ms += pending_confirm_gap_ms
                if dur >= pending_confirm_gap_ms * 0.7:
                    net_dur = max(0.0, dur - min(dur, pending_confirm_gap_ms))
                else:
                    net_dur = dur
                pending_confirm_gap_ms = 0.0
            else:
                net_dur = dur
            reply_net_durations[id(e)] = net_dur
            sum_duration_ms += net_dur
            sum_uncached += rm['uncached_tokens']
        if ts > prev_ts:
            prev_ts = ts

    if pending_confirm_gap_ms > 0.0:
        turn_human_wait_ms += pending_confirm_gap_ms

    last_ts = max((e['created_at'] for e in entries), default=turn['user_created_at'])
    if last_ts > turn['user_created_at']:
        raw_wall_min = (last_ts - turn['user_created_at']) / 60.0
        wall_min = max(0.0, raw_wall_min - turn_human_wait_ms / 60000.0)
    else:
        raw_wall_min = (sum_duration_ms + turn_human_wait_ms) / 60000.0
        wall_min = sum_duration_ms / 60000.0

    is_escalated = (
        any(bool(h['meta'].get('escalated')) for h in handoffs)
        or any(str(r['meta'].get('action_mode') or '').lower() == 'escalate' for r in replies)
        or (len(handoffs) > 0 and any((r['role_id'] or '').strip() == '3-1' for r in replies))
    )

    is_direct_2_2 = (
        len(replies) > 0
        and len(handoffs) == 0
        and all((r['role_id'] or '').strip() == '2-2' for r in replies)
    )
    is_pure_query_misfire = is_direct_2_2 and len(unique_files) == 0 and len(gates) > 0

    has_review_pass = any(
        _is_review_reply(r['meta'])
        and str(r['meta'].get('verdict') or '').strip().upper() in REVIEW_PASS_VERDICTS
        for r in replies
    )
    has_gate_reject = any(
        str(g['meta'].get('gate_verdict') or g['meta'].get('verdict') or '').strip().upper()
        in GATE_REJECT_VERDICTS
        for g in gates
    )

    is_closed_delivery = len(replies) > 0 and (len(unique_files) > 0 or len(handoffs) > 0)
    has_followup_defect = (
        is_closed_delivery
        and turn['next_user_text'] is not None
        and has_defect_signal(turn['next_user_text'])
    )

    code_replies = [
        r for r in replies
        if str(r['meta'].get('action_mode') or '').strip().lower() == 'code'
    ]
    has_code_action = bool(code_replies)
    escalated_to_3_1 = is_escalated or any((r['role_id'] or '').strip() == '3-1' for r in replies)
    code_roles = {(r['role_id'] or '').strip() for r in code_replies if (r['role_id'] or '').strip()}
    code_slices = {
        str(r['meta'].get('slice_label') or r['meta'].get('slot_id') or '').strip()
        for r in code_replies
        if str(r['meta'].get('slice_label') or r['meta'].get('slot_id') or '').strip()
    }
    has_parallel_code_handoff = any(
        (_parse_int(h['meta'].get('parallel_size')) or 0) >= 2
        and str(h['meta'].get('action_mode') or '').strip().lower() == 'code'
        for h in handoffs
    )
    has_parallel_code_reply = any(
        (_parse_int(r['meta'].get('parallel_size')) or 0) >= 2
        for r in code_replies
    )
    parallel_code_batches = (
        len(code_roles) >= 2
        or len(code_slices) >= 2
        or has_parallel_code_handoff
        or has_parallel_code_reply
    )
    all_low_risk_files = bool(unique_files) and all(_is_low_risk_asset_path(p) for p in unique_files)
    if len(unique_files) == 0 and not has_code_action:
        turn_tier = 'A'
    elif escalated_to_3_1 or parallel_code_batches:
        turn_tier = 'C'
    elif all_low_risk_files and not escalated_to_3_1:
        turn_tier = 'A'
    else:
        turn_tier = 'B'

    return {
        'replies': replies,
        'handoffs': handoffs,
        'gates': gates,
        'unique_changed_files': unique_files,
        'wall_min': wall_min,
        'raw_wall_min': raw_wall_min,
        'human_wait_ms': turn_human_wait_ms,
        'human_wait_min': turn_human_wait_ms / 60000.0,
        'reply_net_durations': reply_net_durations,
        'sum_uncached_tokens': sum_uncached,
        'is_escalated': is_escalated,
        'is_direct_2_2': is_direct_2_2,
        'is_pure_query_misfire': is_pure_query_misfire,
        'has_review_pass': has_review_pass,
        'has_gate_reject': has_gate_reject,
        'is_closed_delivery': is_closed_delivery,
        'has_followup_defect': has_followup_defect,
        'turn_tier': turn_tier,
        'primary_coder_family': _turn_primary_coder_family(replies),
    }


def _is_review_reply(meta: dict[str, Any]) -> bool:
    action_mode = str(meta.get('action_mode') or '').strip().lower()
    verdict = str(meta.get('verdict') or '').strip().upper()
    review_tier = str(meta.get('review_tier') or '').strip().lower()
    return action_mode == 'review' or (not action_mode and bool(verdict or review_tier))


def _compute_turn_speed_stats(turn: dict[str, Any], info: dict[str, Any]) -> dict[str, Any]:
    """Compute per-turn critical-path speed metrics for speed_health and session audits."""
    entries = turn['entries']
    reply_net = info['reply_net_durations']

    coordinator_active_ms = 0.0
    triage_2_2_ms = 0.0
    review_test_ms = 0.0
    redundant_ops_retry_blocked = 0
    consecutive_unchanged_ops_retries = 0
    auto_chained_steps = 0

    parallel_wave_ratios: list[float] = []
    current_wave: list[tuple[dict[str, Any], float, str | None, float, float]] = []

    def _flush_wave() -> None:
        if len(current_wave) >= 2:
            durs_sec = [max(1.0, item[1] / 1000.0) for item in current_wave]
            parallel_wave_ratios.append(max(durs_sec) / min(durs_sec))
        current_wave.clear()

    prev_ops_failed_unchanged = False
    for entry in entries:
        ek = entry['entry_kind']
        meta = entry['meta']
        rid = (entry['role_id'] or '').strip()

        if ek == 'handoff':
            if meta.get('redundant_ops_retry_blocked'):
                redundant_ops_retry_blocked += 1
            if meta.get('auto_chained_from'):
                auto_chained_steps += 1
            if any(isinstance(p, str) and p.strip() for p in (meta.get('changed_files') or [])):
                prev_ops_failed_unchanged = False
            continue

        if ek == 'gate':
            _flush_wave()
            prev_ops_failed_unchanged = False
            gm = extract_reply_metrics(meta)
            g_dur = gm['duration_ms'] if gm['duration_ms'] > 0.0 else _nonneg_num(meta.get('duration_ms'))
            review_test_ms += g_dur
            continue

        if ek != 'role_reply':
            continue

        rm = extract_reply_metrics(meta)
        dur = reply_net.get(id(entry), rm['duration_ms'])
        action_mode = str(meta.get('action_mode') or '').strip().lower()
        is_rev = _is_review_reply(meta)
        is_coord = _is_coordinator_reply(rid, meta)

        if (rid == '3-1' and not is_rev) or (rid == '2-2' and not is_rev):
            coordinator_active_ms += dur
        if rid == '2-2' and not is_rev:
            triage_2_2_ms += dur

        if is_rev or action_mode == 'ops' or rid == 'qa':
            review_test_ms += dur

        if action_mode == 'code' and dur > 0.0:
            bid = str(meta.get('parallel_batch_id') or '').strip() or None
            end_ts = float(entry['created_at'])
            start_ts = end_ts - dur / 1000.0
            tm = meta.get('turn_metrics')
            reported_start = _nonneg_num(tm.get('started_at')) if isinstance(tm, dict) else 0.0
            if 0.0 < reported_start <= end_ts:
                start_ts = reported_start
            item = (entry, dur, bid, start_ts, end_ts)
            if not current_wave:
                current_wave.append(item)
            else:
                prev_bid = current_wave[-1][2]
                wave_bids = {step[2] for step in current_wave if step[2]}
                conflicting_batch = bool(bid and wave_bids and bid not in wave_bids)
                same_batch = bool(bid and bid in wave_bids)
                close_finish = (
                    prev_bid is None
                    and bid is None
                    and abs(end_ts - current_wave[-1][4]) <= 2.0
                )
                execution_overlap = (
                    start_ts < max(step[4] for step in current_wave) - 1.0
                    and end_ts > min(step[3] for step in current_wave) + 1.0
                )
                if not conflicting_batch and (same_batch or close_finish or execution_overlap):
                    current_wave.append(item)
                else:
                    _flush_wave()
                    current_wave.append(item)
        else:
            _flush_wave()

        has_own_files = any(isinstance(p, str) and p.strip() for p in (meta.get('changed_files') or []))
        if has_own_files:
            prev_ops_failed_unchanged = False
        if not is_coord:
            if action_mode == 'ops':
                if prev_ops_failed_unchanged and not has_own_files:
                    consecutive_unchanged_ops_retries += 1
                status = str(meta.get('step_status') or '').strip().lower()
                failure = (
                    status in {'failed', 'error'}
                    or bool(meta.get('worker_error') or meta.get('redundant_ops_retry_blocked'))
                    or (status not in {'ok', 'blocked'} and (
                        bool(meta.get('has_failure_signal'))
                        or bool(OPS_FAILURE_SIGNAL_RE.search(str(entry.get('text') or '')))
                    ))
                )
                prev_ops_failed_unchanged = not has_own_files and failure
            else:
                prev_ops_failed_unchanged = False

    _flush_wave()

    escalation_overhead_ms = 0.0
    has_escalation_overhead = False
    if info['is_escalated']:
        esc_idx: int | None = None
        for idx, entry in enumerate(entries):
            if entry['entry_kind'] == 'handoff' and bool(entry['meta'].get('escalated')):
                esc_idx = idx
                break
        if esc_idx is None:
            for idx, entry in enumerate(entries):
                if entry['entry_kind'] == 'handoff':
                    m = entry['meta']
                    to_m = str(m.get('to_mention') or m.get('to_role_id') or '').strip()
                    if str(m.get('action_mode') or '').strip().lower() == 'escalate' or to_m == '3-1':
                        esc_idx = idx
                        break

        pre_2_2_dur = 0.0
        first_3_1_dur = 0.0
        found_pre_or_post = False
        scan_before_end = esc_idx if esc_idx is not None else len(entries)
        for idx in range(scan_before_end):
            entry = entries[idx]
            if entry['entry_kind'] != 'role_reply':
                continue
            rid = (entry['role_id'] or '').strip()
            meta = entry['meta']
            if rid == '2-2' and not _is_review_reply(meta):
                rm = extract_reply_metrics(meta)
                pre_2_2_dur = reply_net.get(id(entry), rm['duration_ms'])
                found_pre_or_post = True
            elif esc_idx is None and rid == '3-1' and not _is_review_reply(meta):
                action_mode = str(meta.get('action_mode') or '').strip().lower()
                if action_mode in ('escalate', 'plan', '') or _is_coordinator_reply(rid, meta):
                    rm = extract_reply_metrics(meta)
                    first_3_1_dur = reply_net.get(id(entry), rm['duration_ms'])
                    found_pre_or_post = True
                    break

        if esc_idx is not None:
            for idx in range(esc_idx + 1, len(entries)):
                entry = entries[idx]
                if entry['entry_kind'] != 'role_reply':
                    continue
                rid = (entry['role_id'] or '').strip()
                meta = entry['meta']
                if rid == '3-1' and not _is_review_reply(meta):
                    action_mode = str(meta.get('action_mode') or '').strip().lower()
                    if action_mode in ('escalate', 'plan', '') or _is_coordinator_reply(rid, meta):
                        rm = extract_reply_metrics(meta)
                        first_3_1_dur = reply_net.get(id(entry), rm['duration_ms'])
                        found_pre_or_post = True
                        break

        escalation_overhead_ms = pre_2_2_dur + first_3_1_dur
        has_escalation_overhead = found_pre_or_post and escalation_overhead_ms > 0.0

    return {
        'coordinator_active_ms': coordinator_active_ms,
        'triage_2_2_ms': triage_2_2_ms,
        'escalation_overhead_ms': escalation_overhead_ms,
        'has_escalation_overhead': has_escalation_overhead,
        'parallel_wave_ratios': parallel_wave_ratios,
        'redundant_ops_retry_blocked_count': redundant_ops_retry_blocked,
        'consecutive_unchanged_ops_retries': consecutive_unchanged_ops_retries,
        'auto_chained_steps': auto_chained_steps,
        'review_test_ms': review_test_ms,
    }



REWORK_TRIGGERS = frozenset({'async_review_fix', 'gate_rework'})
ROLLOUT_RELATIVE_TOLERANCE = 0.05
ROLLOUT_DEFECT_ABSOLUTE_TOLERANCE = 0.01


def _is_rework_turn(turn):
    """Use explicit provenance only; never guess rework from reply prose."""
    metadata = [turn.get('user_meta', {})]
    metadata.extend(e.get('meta', {}) for e in turn['entries']
                    if e['entry_kind'] in ('handoff', 'system'))
    return any(any(isinstance(meta.get(key), str) and meta[key] in REWORK_TRIGGERS
                   for key in ('trigger', 'kind', 'source', 'auto_chained_from'))
               or any(meta.get(key) is True for key in REWORK_TRIGGERS)
               for meta in metadata)


def _hot_rule_overhead(turn):
    total = 0.0
    for entry in turn['entries']:
        meta = entry['meta']
        lifecycle = meta.get('lifecycle_context') or {}
        if not isinstance(lifecycle, dict):
            lifecycle = {}
        data = dict(meta, **lifecycle)
        # Count only explicitly observed hot, non-first, non-compacted steps.
        hot = data.get('is_hot_session') is True or data.get('is_cold_session') is False
        first = data.get('is_first_step') is True or data.get('step_index') == 0
        compacted = (data.get('context_compacted') or data.get('session_rotated')
                     or _nonneg_num(data.get('compaction_count')) >
                     _nonneg_num(data.get('last_injected_compaction_count')))
        if hot and not first and not compacted:
            chars = data.get('static_rules_chars', data.get('static_rule_head_chars'))
            total += (_nonneg_num(chars) if chars is not None
                      else len(str(data.get('static_rules') or '')))
    return total


def compute_reconstruction_metrics(turns, selected):
    """Attribute contiguous explicit fix turns to one business turn, once.

    Sum active wall durations (excluding human waits and idle time between turns).
    A root selected by the window retains its following fixes even across the
    window boundary. Unobserved hot-rule telemetry is not inferred from prose.
    """
    groups = {}
    for turn in sorted(turns, key=lambda t: (t['root_session_id'], t['user_seq'])):
        groups.setdefault(turn['root_session_id'], []).append(turn)
    chains = []
    for session in groups.values():
        for turn in session:
            if _is_rework_turn(turn) and chains and chains[-1][0]['root_session_id'] == turn['root_session_id']:
                chains[-1].append(turn)
            else:
                chains.append([turn])
    keys = {(t['root_session_id'], t['user_seq']) for t in selected}
    cards = []
    for chain in chains:
        root = chain[0]
        if (root['root_session_id'], root['user_seq']) not in keys:
            continue
        infos = [_analyze_turn(t) for t in chain]
        closed = infos[-1]['is_closed_delivery']
        terminal = [e['meta'] for e in chain[-1]['entries'] if e['entry_kind'] == 'role_reply']
        if terminal:
            delivery = terminal[-1].get('delivery_state')
            status = terminal[-1].get('status')
            if delivery is not None:
                closed = delivery == 'verified_deliverable'
            elif status in ('failed', 'blocked', 'waiting'):
                closed = False
        followup = chain[-1].get('next_user_text')
        cards.append({'root_session_id': root['root_session_id'], 'user_seq': root['user_seq'],
                      'end_to_end_with_rework_ms': sum(i['wall_min'] * 60000 for i in infos),
                      'async_review_rework_count': int(len(chain) > 1 or _is_rework_turn(root)),
                      'rework_turn_count': len(chain) - 1,
                      'closed_delivery': closed,
                      'defect_escaped': bool(closed and followup is not None and has_defect_signal(followup)),
                      'hot_step_rule_overhead_chars': sum(_hot_rule_overhead(t) for t in chain)})
    durations = [c['end_to_end_with_rework_ms'] for c in cards]
    fixes = sum(c['async_review_rework_count'] for c in cards)
    return {'turns': cards, 'business_turn_count': len(cards),
            'end_to_end_with_rework_ms': sum(durations),
            'end_to_end_with_rework_ms_median': statistics.median(durations) if durations else None,
            'end_to_end_with_rework_ms_p90': _percentile(durations, 90),
            'async_review_rework_count': fixes,
            'async_review_rework_rate': _safe_div(fixes, len(cards)),
            'defect_escape_rate': _safe_div(sum(c['defect_escaped'] for c in cards),
                                          sum(c['closed_delivery'] for c in cards)),
            'hot_step_rule_overhead_chars': sum(c['hot_step_rule_overhead_chars'] for c in cards)}


def evaluate_rollout_gate(baseline_summary, candidate_summary):
    """Fail closed on missing comparisons; allow <=5% cost/time and <=1pp defects.

    Accept either flat summaries or evaluate_window/build_report results.
    """
    def values(summary):
        summary = summary.get('current', summary)
        metrics = summary.get('reconstruction_health', summary)
        scarce = summary.get('three_pool_quota', {}).get('pools', {}).get('gemini_scarce', {})
        return {key: metrics.get(key) for key in ('end_to_end_with_rework_ms', 'defect_escape_rate')} | {
            'gemini_scarce': summary.get('gemini_scarce', scarce.get('uncached_tokens'))}
    base, candidate = values(baseline_summary), values(candidate_summary)
    regressions = []
    for key, before in base.items():
        after = candidate[key]
        if any(isinstance(v, bool) or not isinstance(v, (int, float))
               or not math.isfinite(v) or v < 0 for v in (before, after)):
            regressions.append({'metric': key, 'reason': 'missing_or_invalid_metric'})
            continue
        limit = (before + ROLLOUT_DEFECT_ABSOLUTE_TOLERANCE if key == 'defect_escape_rate'
                 else before * (1 + ROLLOUT_RELATIVE_TOLERANCE))
        if after > limit + 1e-9:
            regressions.append({'metric': key, 'baseline': before, 'candidate': after, 'limit': limit})
    return {'ok': not regressions, 'regressions': regressions}


def evaluate_window(
    turns: list[dict[str, Any]],
    start_ts: float,
    end_ts: float,
    *,
    inclusive_end: bool = True,
    total_preset_sessions: int = 0,
) -> dict[str, Any]:
    """Compute 3-layer scorecard and unit-normalized metrics for turns in [start_ts, end_ts)."""
    if inclusive_end:
        selected = [t for t in turns if start_ts <= t['user_created_at'] <= end_ts]
    else:
        selected = [t for t in turns if start_ts <= t['user_created_at'] < end_ts]

    active_sessions = {t['root_session_id'] for t in selected}

    high_dur_ms = 0.0
    low_dur_ms = 0.0
    high_uncached = 0.0
    low_uncached = 0.0

    code_1_2_calls = 0
    code_2_1_calls = 0
    ops_1_2_calls = 0
    ops_2_1_calls = 0
    ops_demoted_count = 0
    ops_low_effort_count = 0
    code_demoted_from_count = 0
    low_risk_asset_demoted_count = 0
    review_routed_from_count = 0
    coordinator_rotations_count = 0
    coordinator_idle_cache_expired_count = 0
    coordinator_intra_turn_rotations_count = 0
    ops_qa_lean_rotations_count = 0
    disjoint_code_rotations_count = 0
    review_round_ge2_revise_count = 0
    auto_review_sharded_count = 0
    missing_review_guard_count = 0
    missing_verification_guard_count = 0
    b_tier_gate_bypass_count = 0
    disclosed_blocker_pass_count = 0
    non_coord_reply_count = 0
    non_coord_with_model_count = 0

    review_pass_count = 0
    review_revise_count = 0
    review_uncached_all: list[float] = []
    first_review_uncached: list[float] = []
    warm_rereview_uncached: list[float] = []
    review_function_context_count = 0
    review_light_tier_count = 0
    review_warm_cache_expired_count = 0
    review_rereview_count = 0
    review_rereview_warm_or_light_count = 0

    rework_uncached = 0.0
    rework_duration_ms = 0.0
    total_uncached = 0.0
    total_duration_ms = 0.0

    ag_in = 0.0
    ag_cr = 0.0
    ag_cw = 0.0

    escalated_wall_mins: list[float] = []
    escalated_uncached: list[float] = []
    escalated_handoffs: list[float] = []

    total_gates = 0
    light_gates = 0
    pure_query_gate_misfires = 0

    review_pass_turns = 0
    post_review_gate_reject_turns = 0

    closed_delivery_turns = 0
    delivery_turns_with_followup = 0
    followup_defect_turns = 0

    direct_2_2_turns = 0
    total_role_replies = 0
    first_call_cold_miss_steps = 0

    wall_min_per_file_vals: list[float] = []
    uncached_per_file_vals: list[float] = []
    total_unique_changed_files = 0
    total_human_wait_ms = 0.0
    human_wait_turns = 0

    bucket_acc: dict[str, dict[str, Any]] = {
        b: {
            'code_1_2_steps': 0,
            'code_1_2_revise_steps': 0,
            'ops_1_2_steps': 0,
            'ops_1_2_durations_sec': [],
            'qa_steps': 0,
            'qa_durations_sec': [],
            'light_gate_total': 0,
            'light_gate_pass': 0,
            'light_gate_reject': 0,
            'light_gate_error': 0,
        }
        for b in TRACKED_MODEL_BUCKETS
    }
    aiden_61_rework_escalated_count = 0
    aiden_fallback_count = 0

    pool_acc: dict[str, dict[str, float | int]] = {
        p: {'steps': 0, 'uncached_tokens': 0.0, 'duration_ms': 0.0}
        for p in QUOTA_POOL_KEYS
    }
    aiden_sub_acc: dict[str, dict[str, float | int]] = {
        'aiden_gpt': {'steps': 0, 'uncached_tokens': 0.0},
        'aiden_gemini': {'steps': 0, 'uncached_tokens': 0.0},
    }
    aiden_offload_eligible_steps = 0
    aiden_offload_steps = 0
    aiden_unavailable_count = 0

    review_uncached_total = 0.0
    code_uncached_total = 0.0
    coordinator_calls = 0
    prod_review_total = 0
    prod_review_heterogeneous = 0
    review_tier_acc: dict[str, dict[str, float | int]] = {
        t: {'steps': 0, 'uncached_tokens': 0.0, 'duration_sec_sum': 0.0}
        for t in ('light', 'standard', 'deep', 'unknown')
    }
    research_pool_acc: dict[str, dict[str, float | int]] = {
        p: {'steps': 0, 'uncached_tokens': 0.0}
        for p in QUOTA_POOL_KEYS
    }
    tier_acc: dict[str, dict[str, Any]] = {
        t: {
            'turns': 0,
            'wall_mins': [],
            'uncached_list': [],
            'total_uncached': 0.0,
            'gemini_scarce_uncached': 0.0,
        }
        for t in ('A', 'B', 'C')
    }

    coordinator_active_ms = 0.0
    escalated_overheads_min: list[float] = []
    sum_escalation_overhead_min = 0.0
    sum_escalated_wall_for_overhead_min = 0.0
    parallel_wave_ratios: list[float] = []
    redundant_ops_retry_blocked_count = 0
    consecutive_unchanged_ops_retries = 0
    auto_chained_steps = 0

    for turn in selected:
        info = _analyze_turn(turn)
        sp = _compute_turn_speed_stats(turn, info)
        coordinator_active_ms += sp['coordinator_active_ms']
        if sp['has_escalation_overhead']:
            oh_min = sp['escalation_overhead_ms'] / 60000.0
            escalated_overheads_min.append(oh_min)
            sum_escalation_overhead_min += oh_min
            sum_escalated_wall_for_overhead_min += info['wall_min']
        parallel_wave_ratios.extend(sp['parallel_wave_ratios'])
        redundant_ops_retry_blocked_count += sp['redundant_ops_retry_blocked_count']
        consecutive_unchanged_ops_retries += sp['consecutive_unchanged_ops_retries']
        auto_chained_steps += sp['auto_chained_steps']

        turn_coder_family = info['primary_coder_family']
        turn_total_uncached_with_gates = 0.0
        turn_gemini_scarce_uncached = 0.0
        if info['human_wait_ms'] > 0.0:
            total_human_wait_ms += info['human_wait_ms']
            human_wait_turns += 1
        if info['is_direct_2_2']:
            direct_2_2_turns += 1
        if info['is_pure_query_misfire']:
            pure_query_gate_misfires += 1

        if info['is_escalated']:
            escalated_wall_mins.append(info['wall_min'])
            escalated_uncached.append(info['sum_uncached_tokens'])
            escalated_handoffs.append(float(len(info['handoffs'])))

        if info['has_review_pass']:
            review_pass_turns += 1
            if info['has_gate_reject']:
                post_review_gate_reject_turns += 1

        if info['is_closed_delivery']:
            closed_delivery_turns += 1
            if turn['next_user_text'] is not None:
                delivery_turns_with_followup += 1
            if info['has_followup_defect']:
                followup_defect_turns += 1

        file_cnt = len(info['unique_changed_files'])
        if file_cnt > 0:
            total_unique_changed_files += file_cnt
            wall_min_per_file_vals.append(info['wall_min'] / file_cnt)
            uncached_per_file_vals.append(info['sum_uncached_tokens'] / file_cnt)

        # Sequence scan inside turn for rework attribution + reply/gate aggregation
        in_rework = False
        pending_1_2_code_buckets: list[str] = []
        pending_sys_aiden_fallback_roles: set[str] = set()
        for entry in turn['entries']:
            ek = entry['entry_kind']
            meta = entry['meta']
            rid = (entry['role_id'] or '').strip()

            if any(
                meta.get(k)
                for k in (
                    'aiden_unavailable_reason',
                    'aiden_fallback_from',
                    'aiden_gemini_unavailable_reason',
                    'aiden_gemini_fallback_from',
                )
            ):
                aiden_unavailable_count += 1

            if ek == 'gate':
                total_gates += 1
                g_verdict = str(meta.get('gate_verdict') or meta.get('verdict') or '').strip().upper()
                if meta.get('aiden_fallback_from'):
                    aiden_fallback_count += 1
                g_tier = str(meta.get('gate_tier') or '').strip().lower()
                g_model = meta.get('effective_model') or meta.get('model')
                g_host = meta.get('host')
                g_pool = classify_quota_pool(g_model, g_host)
                g_metrics = extract_reply_metrics(meta)
                g_unc = g_metrics['uncached_tokens']
                g_dur = g_metrics['duration_ms'] if g_metrics['duration_ms'] > 0.0 else _nonneg_num(meta.get('duration_ms'))
                if g_tier != 'skip':
                    aiden_offload_eligible_steps += 1
                    if g_pool == 'aiden_abundant':
                        aiden_offload_steps += 1
                if g_model or g_host:
                    pool_acc[g_pool]['steps'] += 1
                    pool_acc[g_pool]['uncached_tokens'] += g_unc
                    pool_acc[g_pool]['duration_ms'] += g_dur
                    if g_pool == 'aiden_abundant':
                        g_fam = _model_family(g_model, g_host)
                        sub_key = 'aiden_gemini' if g_fam == 'gemini' else ('aiden_gpt' if g_fam == 'gpt' else None)
                        if sub_key:
                            aiden_sub_acc[sub_key]['steps'] += 1
                            aiden_sub_acc[sub_key]['uncached_tokens'] += g_unc
                    if g_pool == 'gemini_scarce':
                        turn_gemini_scarce_uncached += g_unc
                    turn_total_uncached_with_gates += g_unc
                if g_tier == 'light':
                    light_gates += 1
                    g_bucket = _model_family_bucket(meta.get('model') or meta.get('effective_model'))
                    if g_bucket in bucket_acc:
                        b_stat = bucket_acc[g_bucket]
                        b_stat['light_gate_total'] += 1
                        if g_verdict == 'PASS':
                            b_stat['light_gate_pass'] += 1
                        elif g_verdict in GATE_REJECT_VERDICTS:
                            b_stat['light_gate_reject'] += 1
                        elif g_verdict == 'ERROR':
                            b_stat['light_gate_error'] += 1
                if g_verdict == 'PASS' and (
                    bool(meta.get('disclosed_blocker_pass'))
                    or any(
                        isinstance(note, dict) and note.get('action_required') == 'disclosed_blocker'
                        for note in (meta.get('advisory_notes') or ())
                    )
                ):
                    disclosed_blocker_pass_count += 1
                if g_verdict == 'REJECT':
                    in_rework = True
                continue

            if ek == 'system':
                if meta.get('missing_independent_review_guard'):
                    missing_review_guard_count += 1
                if meta.get('missing_terminal_verification_guard'):
                    missing_verification_guard_count += 1
                if meta.get('kind') == 'aiden_model_fallback':
                    aiden_fallback_count += 1
                    if rid:
                        pending_sys_aiden_fallback_roles.add(rid.lower())
                continue

            if ek != 'role_reply':
                continue

            total_role_replies += 1
            is_coord = _is_coordinator_reply(rid, meta)
            if is_coord:
                coordinator_calls += 1
                if str(meta.get('final_gate_skip_reason') or '').strip() == 'fast_track_b_tier_verified':
                    b_tier_gate_bypass_count += 1
            else:
                non_coord_reply_count += 1
                if _has_model_metadata(meta):
                    non_coord_with_model_count += 1
            metrics = extract_reply_metrics(meta)
            if 'first_call_input_tokens' in metrics and 'first_call_cache_read_tokens' in metrics:
                first_input = metrics['first_call_input_tokens']
                first_read = metrics['first_call_cache_read_tokens']
                if first_input >= 100_000 and first_read / (first_input + first_read) < 0.25:
                    first_call_cold_miss_steps += 1
            dur = info['reply_net_durations'].get(id(entry), metrics['duration_ms'])
            unc = metrics['uncached_tokens']

            r_model = meta.get('effective_model') or meta.get('model')
            r_host = meta.get('host')
            r_pool = classify_quota_pool(r_model, r_host)
            pool_acc[r_pool]['steps'] += 1
            pool_acc[r_pool]['uncached_tokens'] += unc
            pool_acc[r_pool]['duration_ms'] += dur
            if r_pool == 'aiden_abundant':
                r_fam = _model_family(r_model, r_host)
                sub_key = 'aiden_gemini' if r_fam == 'gemini' else ('aiden_gpt' if r_fam == 'gpt' else None)
                if sub_key:
                    aiden_sub_acc[sub_key]['steps'] += 1
                    aiden_sub_acc[sub_key]['uncached_tokens'] += unc
            if r_pool == 'gemini_scarce':
                turn_gemini_scarce_uncached += unc
            turn_total_uncached_with_gates += unc

            total_duration_ms += dur
            total_uncached += unc

            tier = classify_role_tier(rid, meta)
            if tier == 'high':
                high_dur_ms += dur
                high_uncached += unc
            else:
                low_dur_ms += dur
                low_uncached += unc

            if in_rework:
                rework_duration_ms += dur
                rework_uncached += unc

            action_mode = str(meta.get('action_mode') or '').strip().lower()
            if action_mode == 'code':
                code_uncached_total += unc
                if rid == '1-2':
                    code_1_2_calls += 1
                elif rid == '2-1':
                    code_2_1_calls += 1
            elif action_mode == 'ops':
                if rid == '1-2':
                    ops_1_2_calls += 1
                elif rid == '2-1':
                    ops_2_1_calls += 1
            elif action_mode == 'research':
                research_pool_acc[r_pool]['steps'] += 1
                research_pool_acc[r_pool]['uncached_tokens'] += unc

            if meta.get('ops_demoted_from'):
                ops_demoted_count += 1
            if meta.get('ops_effort_optimized') == 'low':
                ops_low_effort_count += 1
            if meta.get('code_demoted_from'):
                code_demoted_from_count += 1
                if meta.get('code_demote_reason') == 'low_risk_assets':
                    low_risk_asset_demoted_count += 1
            if meta.get('review_routed_from'):
                review_routed_from_count += 1
            if meta.get('aiden_61_rework_escalated'):
                aiden_61_rework_escalated_count += 1
            if meta.get('aiden_fallback_from'):
                rid_low = rid.lower()
                if rid_low in pending_sys_aiden_fallback_roles:
                    pending_sys_aiden_fallback_roles.discard(rid_low)
                else:
                    aiden_fallback_count += 1

            m_bucket = _model_family_bucket(meta.get('effective_model') or meta.get('model'))
            if m_bucket in bucket_acc:
                b_stat = bucket_acc[m_bucket]
                if rid == '1-2' and action_mode == 'code':
                    b_stat['code_1_2_steps'] += 1
                    pending_1_2_code_buckets.append(m_bucket)
                elif rid == '1-2' and action_mode == 'ops':
                    b_stat['ops_1_2_steps'] += 1
                    b_stat['ops_1_2_durations_sec'].append(dur / 1000.0)
                if rid == 'qa':
                    b_stat['qa_steps'] += 1
                    b_stat['qa_durations_sec'].append(dur / 1000.0)

            rot_reason = str(meta.get('rotation_reason') or '').strip()
            if meta.get('session_rotated'):
                if rot_reason.startswith('coordinator_'):
                    coordinator_rotations_count += 1
                    if rot_reason == 'coordinator_idle_cache_expired':
                        coordinator_idle_cache_expired_count += 1
                    if rot_reason.startswith('coordinator_intra_turn_'):
                        coordinator_intra_turn_rotations_count += 1
                elif rot_reason == 'ops_qa_lean_context_rotate':
                    ops_qa_lean_rotations_count += 1
                elif rot_reason == 'disjoint_code_slice_fresh':
                    disjoint_code_rotations_count += 1

            verdict = str(meta.get('verdict') or '').strip().upper()
            is_review_step = _is_review_reply(meta)
            if is_review_step and verdict in REVIEW_PASS_VERDICTS:
                review_pass_count += 1
            elif is_review_step and verdict in REVIEW_REVISE_VERDICTS:
                review_revise_count += 1

            review_tier = str(meta.get('review_tier') or '').strip().lower()
            is_eligible_offload = (
                action_mode in ('research', 'ops')
                or rid == 'qa'
                or (is_review_step and review_tier == 'light')
            )
            if is_eligible_offload:
                aiden_offload_eligible_steps += 1
                if r_pool == 'aiden_abundant':
                    aiden_offload_steps += 1

            if is_review_step:
                if verdict in REVIEW_REVISE_VERDICTS and pending_1_2_code_buckets:
                    for code_b in pending_1_2_code_buckets:
                        bucket_acc[code_b]['code_1_2_revise_steps'] += 1
                pending_1_2_code_buckets.clear()
                review_uncached_all.append(unc)
                review_uncached_total += unc
                rt_bucket = review_tier if review_tier in ('light', 'standard', 'deep') else 'unknown'
                review_tier_acc[rt_bucket]['steps'] += 1
                review_tier_acc[rt_bucket]['uncached_tokens'] += unc
                review_tier_acc[rt_bucket]['duration_sec_sum'] += dur / 1000.0
                r_files = meta.get('changed_files') or list(info['unique_changed_files'])
                is_low_risk_review = (
                    review_tier == 'light'
                    or (not review_tier and bool(r_files) and all(_is_low_risk_asset_path(p) for p in r_files))
                )
                if not is_low_risk_review:
                    prod_review_total += 1
                    rev_fam = _model_family(r_model, r_host)
                    if rev_fam != 'other' and turn_coder_family != 'other' and rev_fam != turn_coder_family:
                        prod_review_heterogeneous += 1
                if meta.get('auto_sharded_review'):
                    auto_review_sharded_count += 1
                review_diff_mode = str(meta.get('review_diff_mode') or '').strip().lower()
                if review_diff_mode == 'function_context':
                    review_function_context_count += 1
                if review_tier == 'light':
                    review_light_tier_count += 1
                warm_skipped_reason = str(meta.get('review_warm_skipped_reason') or '').strip().lower()
                if warm_skipped_reason == 'cache_expired':
                    review_warm_cache_expired_count += 1
                is_warm_reuse = bool(meta.get('review_warm_reuse'))
                if is_warm_reuse:
                    warm_rereview_uncached.append(unc)
                else:
                    first_review_uncached.append(unc)
                rev_round = _parse_int(meta.get('review_round'))
                if rev_round is not None and rev_round >= 2:
                    review_rereview_count += 1
                    if is_warm_reuse or warm_skipped_reason == 'cache_expired' or review_tier == 'light':
                        review_rereview_warm_or_light_count += 1
                    if verdict in REVIEW_REVISE_VERDICTS:
                        review_round_ge2_revise_count += 1

            if str(meta.get('host') or '').strip().lower() == 'antigravity':
                ag_in += metrics['input_tokens']
                ag_cr += metrics['cache_read_tokens']
                ag_cw += metrics['cache_write_tokens']

            if not in_rework and is_review_step and verdict in REVIEW_REVISE_VERDICTS:
                in_rework = True

        t_bucket = tier_acc[info['turn_tier']]
        t_bucket['turns'] += 1
        t_bucket['wall_mins'].append(info['wall_min'])
        t_bucket['uncached_list'].append(turn_total_uncached_with_gates)
        t_bucket['total_uncached'] += turn_total_uncached_with_gates
        t_bucket['gemini_scarce_uncached'] += turn_gemini_scarce_uncached

    escalated_count = len(escalated_wall_mins)
    sample_sufficient = escalated_count >= MIN_ESCALATED_SAMPLE

    layer1 = {
        'high_tier_duration_share': _safe_div(high_dur_ms, high_dur_ms + low_dur_ms),
        'high_tier_uncached_share': _safe_div(high_uncached, high_uncached + low_uncached),
        'low_tier_code_share': _safe_div(code_1_2_calls, code_1_2_calls + code_2_1_calls),
        'high_tier_ops_share': _safe_div(ops_2_1_calls, ops_1_2_calls + ops_2_1_calls),
        'high_tier_duration_ms': high_dur_ms,
        'low_tier_duration_ms': low_dur_ms,
        'high_tier_uncached_tokens': high_uncached,
        'low_tier_uncached_tokens': low_uncached,
        'code_1_2_calls': code_1_2_calls,
        'code_2_1_calls': code_2_1_calls,
        'ops_1_2_calls': ops_1_2_calls,
        'ops_2_1_calls': ops_2_1_calls,
        'ops_demoted_count': ops_demoted_count,
        'ops_low_effort_count': ops_low_effort_count,
        'code_demoted_from_count': code_demoted_from_count,
        'low_risk_asset_demoted_count': low_risk_asset_demoted_count,
        'review_routed_from_count': review_routed_from_count,
    }

    review_total_count = len(review_uncached_all)
    layer2 = {
        'review_revise_rate': _safe_div(review_revise_count, review_pass_count + review_revise_count),
        'rework_token_share': _safe_div(rework_uncached, total_uncached),
        'rework_duration_share': _safe_div(rework_duration_ms, total_duration_ms),
        'review_avg_uncached_tokens': statistics.mean(review_uncached_all) if review_uncached_all else None,
        'first_review_avg_uncached_tokens': statistics.mean(first_review_uncached) if first_review_uncached else None,
        'warm_rereview_avg_uncached_tokens': statistics.mean(warm_rereview_uncached) if warm_rereview_uncached else None,
        'antigravity_cache_hit_rate': _safe_div(ag_cr, ag_in + ag_cr + ag_cw),
        'first_call_cold_miss_steps': first_call_cold_miss_steps,
        'escalated_median_wall_min': statistics.median(escalated_wall_mins) if escalated_wall_mins else None,
        'escalated_p90_wall_min': _percentile(escalated_wall_mins, 90.0),
        'escalated_mean_uncached_tokens': statistics.mean(escalated_uncached) if escalated_uncached else None,
        'escalated_p90_handoffs': _percentile(escalated_handoffs, 90.0),
        'light_gate_hit_rate': _safe_div(light_gates, total_gates),
        'pure_query_gate_misfires': pure_query_gate_misfires,
        'coordinator_rotations_count': coordinator_rotations_count,
        'coordinator_idle_cache_expired_count': coordinator_idle_cache_expired_count,
        'coordinator_intra_turn_rotations_count': coordinator_intra_turn_rotations_count,
        'ops_qa_lean_rotations_count': ops_qa_lean_rotations_count,
        'disjoint_code_rotations_count': disjoint_code_rotations_count,
        'review_round_ge2_revise_count': review_round_ge2_revise_count,
        'auto_review_sharded_count': auto_review_sharded_count,
        'missing_review_guard_count': missing_review_guard_count,
        'missing_verification_guard_count': missing_verification_guard_count,
        'b_tier_gate_bypass_count': b_tier_gate_bypass_count,
        'disclosed_blocker_pass_count': disclosed_blocker_pass_count,
        'receipt_model_metadata_rate': _safe_div(non_coord_with_model_count, non_coord_reply_count),
        'review_function_context_rate': _safe_div(review_function_context_count, review_total_count),
        'review_light_tier_share': _safe_div(review_light_tier_count, review_total_count),
        'review_warm_cache_expired_count': review_warm_cache_expired_count,
        'review_rereview_warm_or_light_rate': _safe_div(review_rereview_warm_or_light_count, review_rereview_count),
    }

    layer3 = {
        'post_review_gate_reject_rate': _safe_div(post_review_gate_reject_turns, review_pass_turns),
        'user_followup_defect_rate': _safe_div(followup_defect_turns, closed_delivery_turns),
        'sample_sufficient': sample_sufficient,
        'review_pass_turns': review_pass_turns,
        'post_review_gate_reject_turns': post_review_gate_reject_turns,
        'closed_delivery_turns': closed_delivery_turns,
        'delivery_turns_with_followup': delivery_turns_with_followup,
        'followup_defect_turns': followup_defect_turns,
    }

    unit_normalized = {
        'turns_with_changed_files': len(wall_min_per_file_vals),
        'total_unique_changed_files': total_unique_changed_files,
        'wall_min_per_changed_file_median': statistics.median(wall_min_per_file_vals) if wall_min_per_file_vals else None,
        'wall_min_per_changed_file_mean': statistics.mean(wall_min_per_file_vals) if wall_min_per_file_vals else None,
        'uncached_tokens_per_changed_file_median': statistics.median(uncached_per_file_vals) if uncached_per_file_vals else None,
        'uncached_tokens_per_changed_file_mean': statistics.mean(uncached_per_file_vals) if uncached_per_file_vals else None,
    }

    counts = {
        'preset_sessions': total_preset_sessions,
        'active_sessions': len(active_sessions),
        'turns': len(selected),
        'escalated_turns': escalated_count,
        'direct_2_2_turns': direct_2_2_turns,
        'closed_delivery_turns': closed_delivery_turns,
        'role_replies': total_role_replies,
        'reviews': len(review_uncached_all),
        'review_pass': review_pass_count,
        'review_revise': review_revise_count,
        'first_reviews': len(first_review_uncached),
        'warm_rereviews': len(warm_rereview_uncached),
        'gates': total_gates,
        'light_gates': light_gates,
        'changed_file_turns': len(wall_min_per_file_vals),
    }

    meta = {
        'human_wait_min': total_human_wait_ms / 60000.0,
        'human_wait_turns': human_wait_turns,
    }

    model_comparison = {
        'buckets': {
            b: {
                'code_1_2_steps': st['code_1_2_steps'],
                'code_1_2_revise_steps': st['code_1_2_revise_steps'],
                'code_1_2_revise_rate': _safe_div(st['code_1_2_revise_steps'], st['code_1_2_steps']),
                'ops_1_2_steps': st['ops_1_2_steps'],
                'ops_1_2_median_duration_sec': (
                    statistics.median(st['ops_1_2_durations_sec']) if st['ops_1_2_durations_sec'] else None
                ),
                'qa_steps': st['qa_steps'],
                'qa_median_duration_sec': (
                    statistics.median(st['qa_durations_sec']) if st['qa_durations_sec'] else None
                ),
                'light_gate_total': st['light_gate_total'],
                'light_gate_pass': st['light_gate_pass'],
                'light_gate_reject': st['light_gate_reject'],
                'light_gate_error': st['light_gate_error'],
            }
            for b, st in bucket_acc.items()
        },
        'aiden_61_rework_escalated_count': aiden_61_rework_escalated_count,
        'aiden_fallback_count': aiden_fallback_count,
    }

    total_pool_uncached = sum(float(st['uncached_tokens']) for st in pool_acc.values())
    total_pool_dur_ms = sum(float(st['duration_ms']) for st in pool_acc.values())
    three_pool_quota = {
        'pools': {
            p: {
                'steps': int(pool_acc[p]['steps']),
                'uncached_tokens': float(pool_acc[p]['uncached_tokens']),
                'uncached_share': _safe_div(float(pool_acc[p]['uncached_tokens']), total_pool_uncached),
                'duration_min': float(pool_acc[p]['duration_ms']) / 60000.0,
                'duration_share': _safe_div(float(pool_acc[p]['duration_ms']), total_pool_dur_ms),
            }
            for p in QUOTA_POOL_KEYS
        },
        'aiden_sub_pools': {
            sub_k: {
                'steps': int(aiden_sub_acc[sub_k]['steps']),
                'uncached_tokens': float(aiden_sub_acc[sub_k]['uncached_tokens']),
            }
            for sub_k in ('aiden_gpt', 'aiden_gemini')
        },
        'aiden_offload_eligible_steps': aiden_offload_eligible_steps,
        'aiden_offload_steps': aiden_offload_steps,
        'aiden_offload_rate': _safe_div(aiden_offload_steps, aiden_offload_eligible_steps),
        'aiden_unavailable_count': aiden_unavailable_count,
    }

    choreography_health = {
        'review_uncached_tokens': review_uncached_total,
        'code_uncached_tokens': code_uncached_total,
        'review_to_code_uncached_ratio': _safe_div(review_uncached_total, code_uncached_total),
        'coordinator_calls': coordinator_calls,
        'coordinator_calls_per_turn': _safe_div(coordinator_calls, len(selected)),
        'prod_review_total': prod_review_total,
        'prod_review_heterogeneous': prod_review_heterogeneous,
        'prod_review_heterogeneous_rate': _safe_div(prod_review_heterogeneous, prod_review_total),
        'review_tier_distribution': {
            rt: {
                'steps': int(st['steps']),
                'uncached_tokens': float(st['uncached_tokens']),
                'avg_uncached_tokens': _safe_div(float(st['uncached_tokens']), int(st['steps'])),
                'avg_duration_sec': _safe_div(float(st['duration_sec_sum']), int(st['steps'])),
            }
            for rt, st in review_tier_acc.items()
        },
        'research_pool_distribution': {
            p: {
                'steps': int(research_pool_acc[p]['steps']),
                'uncached_tokens': float(research_pool_acc[p]['uncached_tokens']),
            }
            for p in QUOTA_POOL_KEYS
        },
        'tier_breakdown': {
            t: {
                'turns': int(st['turns']),
                'median_wall_min': statistics.median(st['wall_mins']) if st['wall_mins'] else None,
                'p90_wall_min': _percentile(st['wall_mins'], 90.0),
                'median_uncached_tokens': (
                    statistics.median(st['uncached_list']) if st['uncached_list'] else None
                ),
                'gemini_scarce_uncached_tokens': float(st['gemini_scarce_uncached']),
                'gemini_scarce_share': _safe_div(
                    float(st['gemini_scarce_uncached']),
                    float(st['total_uncached']),
                ),
            }
            for t, st in tier_acc.items()
        },
    }

    speed_health = {
        'coordinator_active_min': coordinator_active_ms / 60000.0,
        'total_active_min': total_duration_ms / 60000.0,
        'coordinator_time_share': _safe_div(coordinator_active_ms, total_duration_ms),
        'escalated_turns_with_overhead': len(escalated_overheads_min),
        'escalation_overhead_min_median': (
            statistics.median(escalated_overheads_min) if escalated_overheads_min else None
        ),
        'escalation_overhead_share': _safe_div(
            sum_escalation_overhead_min,
            sum_escalated_wall_for_overhead_min,
        ),
        'parallel_coding_waves': len(parallel_wave_ratios),
        'straggler_ratio_median': (
            statistics.median(parallel_wave_ratios) if parallel_wave_ratios else None
        ),
        'redundant_ops_retry_blocked_count': redundant_ops_retry_blocked_count,
        'consecutive_unchanged_ops_retries': consecutive_unchanged_ops_retries,
        'auto_chained_steps': auto_chained_steps,
    }

    return {
        'counts': counts,
        'meta': meta,
        'layer1_pyramid': layer1,
        'layer2_efficiency': layer2,
        'layer3_guardrails': layer3,
        'unit_normalized': unit_normalized,
        'model_comparison': model_comparison,
        'three_pool_quota': three_pool_quota,
        'choreography_health': choreography_health,
        'speed_health': speed_health,
        'reconstruction_health': compute_reconstruction_metrics(turns, selected),
    }


# (metric_key, section, label_zh, fmt_type, direction, target, warn, target_desc)
METRIC_SPECS: list[tuple[str, str, str, str, str, float | None, float | None, str]] = [
    # Layer 1
    ('high_tier_duration_share', 'layer1_pyramid', '高阶耗时占比', 'pct', 'le', 0.55, 0.65, '<= 55%'),
    ('high_tier_uncached_share', 'layer1_pyramid', '高阶非缓存Token占比', 'pct', 'le', 0.60, 0.70, '<= 60%'),
    ('low_tier_code_share', 'layer1_pyramid', '低阶编码分流占比 (1-2:code)', 'pct', 'ge', 0.40, 0.25, '>= 40%'),
    ('high_tier_ops_share', 'layer1_pyramid', '高阶越级运维占比 (2-1:ops)', 'pct', 'le', 0.05, 0.12, '<= 5%'),
    # Layer 2
    ('review_revise_rate', 'layer2_efficiency', 'Review 打回率 (REVISE)', 'pct', 'le', 0.18, 0.25, '<= 18%'),
    ('rework_token_share', 'layer2_efficiency', '返工非缓存Token占比', 'pct', 'le', 0.30, 0.40, '<= 30%'),
    ('rework_duration_share', 'layer2_efficiency', '返工耗时占比', 'pct', 'le', 0.30, 0.40, '<= 30%'),
    ('review_avg_uncached_tokens', 'layer2_efficiency', 'Review 平均非缓存Token', 'int', 'le', 55000.0, 75000.0, '<= 55,000'),
    ('antigravity_cache_hit_rate', 'layer2_efficiency', 'Antigravity 缓存命中率', 'pct', 'ge', 0.93, 0.88, '>= 93%'),
    ('escalated_median_wall_min', 'layer2_efficiency', '升级轮中位耗时 (min)', 'min', 'le', 40.0, 55.0, '<= 40m'),
    ('escalated_p90_wall_min', 'layer2_efficiency', '升级轮 P90 耗时 (min)', 'min', 'le', 120.0, 160.0, '<= 120m'),
    ('escalated_mean_uncached_tokens', 'layer2_efficiency', '升级轮均值非缓存Token', 'int', 'le', 1100000.0, 1450000.0, '<= 1,100,000'),
    ('escalated_p90_handoffs', 'layer2_efficiency', '升级轮 P90 交接次数', 'num', 'le', 20.0, 28.0, '<= 20'),
    ('light_gate_hit_rate', 'layer2_efficiency', '轻量门禁命中率 (light gate)', 'pct', 'info', None, None, '参考观测'),
    ('pure_query_gate_misfires', 'layer2_efficiency', '纯问答误触发门禁数', 'int', 'le', 0.0, 2.0, '0'),
    ('review_function_context_rate', 'layer2_efficiency', 'Review 函数上下文占比 (function_context)', 'pct', 'info', None, None, '参考观测'),
    ('review_light_tier_share', 'layer2_efficiency', '轻量 Review 分层占比 (light tier)', 'pct', 'info', None, None, '参考观测'),
    ('review_warm_cache_expired_count', 'layer2_efficiency', 'Review 热复用缓存过期次数 (cache_expired)', 'int', 'info', None, None, '参考观测'),
    ('review_rereview_warm_or_light_rate', 'layer2_efficiency', '二轮+重审热复用/轻量占比 (round>=2)', 'pct', 'info', None, None, '参考观测'),
    # Layer 3
    ('post_review_gate_reject_rate', 'layer3_guardrails', '过审后终验打回率', 'pct', 'le_strict', 0.15, 0.22, '<= 15%'),
    ('user_followup_defect_rate', 'layer3_guardrails', '用户追问返工/缺陷信号率', 'pct', 'defect_guard', None, None, '不劣化于基线 (<= 8%)'),
]


def _grade_metric(
    key: str,
    cur_val: float | None,
    base_val: float | None,
    direction: str,
    target: float | None,
    warn: float | None,
) -> str:
    if cur_val is None:
        return '⚪'
    if direction == 'info':
        return '⚪'
    if direction == 'defect_guard':
        if base_val is not None:
            delta = cur_val - base_val
            if delta > 0.05 and cur_val > 0.05:
                return '🔴'
            if cur_val > 0.15:
                return '🔴'
            if cur_val <= 0.08 and delta <= 0.05:
                return '🟢'
            return '🟡'
        if cur_val <= 0.08:
            return '🟢'
        if cur_val <= 0.15:
            return '🟡'
        return '🔴'

    if target is None or warn is None:
        return '⚪'

    improved = False
    if base_val is not None:
        eps = max(1e-6, abs(base_val) * 0.03)
        if direction in ('le', 'le_strict'):
            improved = cur_val < base_val - eps
        elif direction == 'ge':
            improved = cur_val > base_val + eps

    if direction in ('le', 'le_strict'):
        if cur_val <= target:
            return '🟢'
        if cur_val <= warn:
            return '🟡'
        if direction == 'le' and improved:
            return '🟡'
        return '🔴'

    if direction == 'ge':
        if cur_val >= target:
            return '🟢'
        if cur_val >= warn:
            return '🟡'
        if improved:
            return '🟡'
        return '🔴'

    return '⚪'


def build_report(
    current: dict[str, Any],
    baseline: dict[str, Any] | None,
    *,
    db_path: str,
    preset: str,
    cur_start: float,
    cur_end: float,
    base_start: float | None,
    base_end: float | None,
) -> dict[str, Any]:
    """Assemble full structured comparison, traffic-light grades, and overall verdict."""
    grades: dict[str, str] = {}
    comparison: dict[str, dict[str, Any]] = {}

    for key, section, label_zh, fmt_type, direction, target, warn, target_desc in METRIC_SPECS:
        cur_val = current[section].get(key)
        base_val = baseline[section].get(key) if baseline is not None else None
        grade = _grade_metric(key, cur_val, base_val, direction, target, warn)
        grades[key] = grade

        delta = (cur_val - base_val) if (cur_val is not None and base_val is not None) else None
        pct_change = ((delta / base_val) if (delta is not None and base_val not in (None, 0)) else None)
        comparison[key] = {
            'section': section,
            'label': label_zh,
            'format': fmt_type,
            'current': cur_val,
            'baseline': base_val,
            'delta': delta,
            'pct_change': pct_change,
            'target': target_desc,
            'grade': grade,
        }

    # Unit-normalized comparisons (informational / directional)
    unit_keys = (
        ('wall_min_per_changed_file_median', '每变更文件耗时 中位数 (min)', 'min'),
        ('wall_min_per_changed_file_mean', '每变更文件耗时 均值 (min)', 'min'),
        ('uncached_tokens_per_changed_file_median', '每变更文件非缓存Token 中位数', 'int'),
        ('uncached_tokens_per_changed_file_mean', '每变更文件非缓存Token 均值', 'int'),
    )
    for key, label_zh, fmt_type in unit_keys:
        cur_val = current['unit_normalized'].get(key)
        base_val = baseline['unit_normalized'].get(key) if baseline is not None else None
        delta = (cur_val - base_val) if (cur_val is not None and base_val is not None) else None
        pct_change = ((delta / base_val) if (delta is not None and base_val not in (None, 0)) else None)
        comparison[key] = {
            'section': 'unit_normalized',
            'label': label_zh,
            'format': fmt_type,
            'current': cur_val,
            'baseline': base_val,
            'delta': delta,
            'pct_change': pct_change,
            'target': '越低越好 (归一化)',
            'grade': '⚪',
        }

    sample_sufficient = bool(current['layer3_guardrails']['sample_sufficient'])
    escalated_turns = int(current['counts']['escalated_turns'])

    l3_red = [
        k for k in ('post_review_gate_reject_rate', 'user_followup_defect_rate')
        if grades.get(k) == '🔴'
    ]
    l12_red = [
        k for k, _, _, _, _, _, _, _ in METRIC_SPECS
        if k not in ('post_review_gate_reject_rate', 'user_followup_defect_rate')
        and grades.get(k) == '🔴'
    ]
    l12_yellow = [
        k for k, _, _, _, _, _, _, _ in METRIC_SPECS
        if k not in ('post_review_gate_reject_rate', 'user_followup_defect_rate')
        and grades.get(k) == '🟡'
    ]

    notice = None
    if not sample_sufficient:
        notice = (
            f'🟡 样本积累中：当前窗口升级轮数为 {escalated_turns}（达标阈值 >= {MIN_ESCALATED_SAMPLE}），'
            '统计置信度有限，结论仅供参考。'
        )

    if l3_red:
        verdict_code = 'guardrail_alert'
        verdict_label = '🔴 质量红线告警'
        reasons = [f"质量红线触发: {', '.join(l3_red)}"]
    elif not sample_sufficient:
        verdict_code = 'insufficient_sample'
        verdict_label = '🟡 样本不足（仅供参考）'
        reasons = [f'escalated_turns={escalated_turns} < {MIN_ESCALATED_SAMPLE}']
    elif l12_red or l12_yellow:
        verdict_code = 'needs_convergence'
        verdict_label = '🔴 结构/效率待收敛' if l12_red else '🟡 结构/效率待收敛'
        reasons = []
        if l12_red:
            reasons.append(f"未达标红灯项: {', '.join(l12_red)}")
        if l12_yellow:
            reasons.append(f"预警/收敛中项: {', '.join(l12_yellow)}")
    else:
        verdict_code = 'passed'
        verdict_label = '🟢 达标通过'
        reasons = ['全部已评估结构、效率与质量指标均达标']

    return {
        'db_path': os.path.abspath(os.path.expanduser(db_path)),
        'preset': preset,
        'generated_at': time.time(),
        'windows': {
            'current': {
                'start': cur_start,
                'end': cur_end,
                'start_iso': format_timestamp(cur_start),
                'end_iso': format_timestamp(cur_end),
            },
            'baseline': (
                {
                    'start': base_start,
                    'end': base_end,
                    'start_iso': format_timestamp(base_start),
                    'end_iso': format_timestamp(base_end),
                }
                if baseline is not None and base_start is not None and base_end is not None
                else None
            ),
        },
        'current': current,
        'baseline': baseline,
        'comparison': comparison,
        'grades': grades,
        'verdict': {
            'code': verdict_code,
            'label': verdict_label,
            'sample_sufficient': sample_sufficient,
            'notice': notice,
            'reasons': reasons,
        },
    }


def _fmt_val(val: float | None, fmt_type: str) -> str:
    if val is None:
        return '-'
    if fmt_type == 'pct':
        return f'{val * 100:.1f}%'
    if fmt_type == 'min':
        return f'{val:.1f}m'
    if fmt_type == 'int':
        return f'{round(val):,}'
    return f'{val:.1f}'


def _fmt_delta(delta: float | None, fmt_type: str) -> str:
    if delta is None:
        return '-'
    sign = '+' if delta > 0 else ''
    if fmt_type == 'pct':
        return f'{sign}{delta * 100:.1f}pp'
    if fmt_type == 'min':
        return f'{sign}{delta:.1f}m'
    if fmt_type == 'int':
        return f'{sign}{round(delta):,}'
    return f'{sign}{delta:.1f}'


def render_markdown(report: dict[str, Any]) -> str:
    """Render report dict into a human-readable Chinese Markdown scorecard."""
    cur_win = report['windows']['current']
    base_win = report['windows']['baseline']
    cur_cnt = report['current']['counts']
    cur_meta = report['current'].get('meta') or {}
    cur_hw_min = float(cur_meta.get('human_wait_min') or 0.0)
    verdict = report['verdict']
    comp = report['comparison']

    lines: list[str] = [
        f"# 多 Agent 编队健康度评估报告 ({report['preset']})",
        '',
        f"- **综合结论**: {verdict['label']}",
        f"- **当前窗口**: `{cur_win['start_iso']}` ~ `{cur_win['end_iso']}` "
        f"(轮次 {cur_cnt['turns']} | 升级轮 {cur_cnt['escalated_turns']} | "
        f"2-2直答 {cur_cnt['direct_2_2_turns']} | 回复 {cur_cnt['role_replies']} | "
        f"变更轮 {cur_cnt['changed_file_turns']} | 人工等待 {cur_hw_min:.1f}m)",
    ]
    if base_win is not None and report['baseline'] is not None:
        base_cnt = report['baseline']['counts']
        base_meta = report['baseline'].get('meta') or {}
        base_hw_min = float(base_meta.get('human_wait_min') or 0.0)
        lines.append(
            f"- **对比基线**: `{base_win['start_iso']}` ~ `{base_win['end_iso']}` "
            f"(轮次 {base_cnt['turns']} | 升级轮 {base_cnt['escalated_turns']} | "
            f"变更轮 {base_cnt['changed_file_turns']} | 人工等待 {base_hw_min:.1f}m)"
        )
    else:
        lines.append('- **对比基线**: 未启用 (`--baseline-hours 0`)')

    if verdict['notice']:
        lines.append(f"- **样本提示**: {verdict['notice']}")
    if verdict['reasons']:
        lines.append(f"- **判定依据**: {'; '.join(verdict['reasons'])}")

    def _append_section(title: str, keys: list[str]) -> None:
        lines.extend([
            '',
            f'## {title}',
            '',
            '| 指标 | 当前值 | 基线值 | 变化 | 目标 | 状态 |',
            '|---|---:|---:|---:|---|:---:|',
        ])
        for k in keys:
            item = comp[k]
            fmt = item['format']
            lines.append(
                f"| {item['label']} | {_fmt_val(item['current'], fmt)} | "
                f"{_fmt_val(item['baseline'], fmt)} | {_fmt_delta(item['delta'], fmt)} | "
                f"{item['target']} | {item['grade']} |"
            )

    _append_section(
        'Layer 1 — 正金字塔结构健康度',
        ['high_tier_duration_share', 'high_tier_uncached_share', 'low_tier_code_share', 'high_tier_ops_share'],
    )
    l1 = report['current']['layer1_pyramid']
    lines.append(
        f"\n> ℹ️ 角色降阶/分流记录: 运维降阶 (`ops_demoted_from`) {l1['ops_demoted_count']} 次 | "
        f"运维低档优化 (`ops_effort_optimized=low`) {l1.get('ops_low_effort_count', 0)} 次 | "
        f"编码降阶 (`code_demoted_from`) {l1['code_demoted_from_count']} 次 | "
        f"低风险资产降阶 (`low_risk_assets`) {l1['low_risk_asset_demoted_count']} 次 | "
        f"Review 分流 (`review_routed_from`) {l1['review_routed_from_count']} 次"
    )

    _append_section(
        'Layer 2 — 效率与四支柱指标',
        [
            'review_revise_rate',
            'rework_token_share',
            'rework_duration_share',
            'review_avg_uncached_tokens',
            'antigravity_cache_hit_rate',
            'escalated_median_wall_min',
            'escalated_p90_wall_min',
            'escalated_mean_uncached_tokens',
            'escalated_p90_handoffs',
            'light_gate_hit_rate',
            'pure_query_gate_misfires',
            'review_function_context_rate',
            'review_light_tier_share',
            'review_warm_cache_expired_count',
            'review_rereview_warm_or_light_rate',
        ],
    )
    l2 = report['current']['layer2_efficiency']
    if l2['first_review_avg_uncached_tokens'] is not None or l2['warm_rereview_avg_uncached_tokens'] is not None:
        lines.append(
            f"\n> Review 拆分 (`review_warm_reuse`): 首次冷审均值 "
            f"`{_fmt_val(l2['first_review_avg_uncached_tokens'], 'int')}` "
            f"({cur_cnt['first_reviews']} 次) vs 热复用重审均值 "
            f"`{_fmt_val(l2['warm_rereview_avg_uncached_tokens'], 'int')}` "
            f"({cur_cnt['warm_rereviews']} 次)"
        )
    lines.append(
        f"\n> ℹ️ 缓存轮换与收敛记录: 协调者轮换 (`coordinator_*`) {l2['coordinator_rotations_count']} 次"
        f" (回合内 {l2['coordinator_intra_turn_rotations_count']} 次，"
        f"空闲缓存过期 (`coordinator_idle_cache_expired`) {l2.get('coordinator_idle_cache_expired_count', 0)} 次) | "
        f"运维/QA瘦身轮换 (`ops_qa_lean_context_rotate`) {l2.get('ops_qa_lean_rotations_count', 0)} 次 | "
        f"独立切片编码轮换 (`disjoint_code_slice_fresh`) {l2.get('disjoint_code_rotations_count', 0)} 次 | "
        f"第 2+ 轮 Review 仍 REVISE (`review_round>=2`) {l2['review_round_ge2_revise_count']} 次"
    )
    if l2.get('first_call_cold_miss_steps', 0) > 0:
        lines.append(f"\n> ℹ️ 首请求冷失效观测: {l2['first_call_cold_miss_steps']} 步（参考观测）")
    lines.append(
        f"\n> ℹ️ 审查治理与回执元数据: 自动分片审查 (`auto_sharded_review`) {l2['auto_review_sharded_count']} 次 | "
        f"缺独立审查拦截 (`missing_independent_review_guard`) {l2['missing_review_guard_count']} 次 | "
        f"缺终端验证拦截 (`missing_terminal_verification_guard`) {l2['missing_verification_guard_count']} 次 | "
        f"B级跨族快道跳过门禁 (`fast_track_b_tier_verified`) {l2.get('b_tier_gate_bypass_count', 0)} 次 | "
        f"已披露卡点放行 (`disclosed_blocker_pass`) {l2.get('disclosed_blocker_pass_count', 0)} 次 | "
        f"非主控回执模型覆盖率 (`effective_model`/`model`) {_fmt_val(l2['receipt_model_metadata_rate'], 'pct')}"
    )

    _append_section(
        'Layer 3 — 质量防放水红线',
        ['post_review_gate_reject_rate', 'user_followup_defect_rate'],
    )
    l3 = report['current']['layer3_guardrails']
    lines.append(
        f"\n> 样本充足度 (`sample_sufficient`): `{'是' if l3['sample_sufficient'] else '否'}` "
        f"(升级轮 {cur_cnt['escalated_turns']}/{MIN_ESCALATED_SAMPLE}；"
        f"过审后打回 {l3['post_review_gate_reject_turns']}/{l3['review_pass_turns']}；"
        f"追问缺陷 {l3['followup_defect_turns']}/{l3['closed_delivery_turns']})"
    )

    _append_section(
        '单位产出归一化（按变更文件数）',
        [
            'wall_min_per_changed_file_median',
            'wall_min_per_changed_file_mean',
            'uncached_tokens_per_changed_file_median',
            'uncached_tokens_per_changed_file_mean',
        ],
    )

    mc = report['current'].get('model_comparison') or {}
    buckets = mc.get('buckets') or {}
    has_61_activity = any(
        (buckets.get(b) or {}).get(k, 0) > 0
        for b in ('gpt-6.1-sol', 'aiu-gpt-6.1-sol', 'team-gpt-6.1')
        for k in ('code_1_2_steps', 'ops_1_2_steps', 'qa_steps', 'light_gate_total')
    )
    rework_esc = int(mc.get('aiden_61_rework_escalated_count') or 0)
    aiden_fb = int(mc.get('aiden_fallback_count') or 0)
    if has_61_activity or rework_esc > 0 or aiden_fb > 0:
        lines.extend([
            '',
            '## 模型分层对照（6.1-sol vs 6.2-sol）',
            '',
            '| 模型桶 | 1-2:code (打回率) | 1-2:ops (中位耗时) | @qa (中位耗时) | Light Gate (通过/打回/报错) |',
            '|---|---:|---:|---:|---:|',
        ])
        for b in TRACKED_MODEL_BUCKETS:
            st = buckets.get(b) or {}
            rev_rate = _fmt_val(st.get('code_1_2_revise_rate'), 'pct')
            ops_med = (
                f"{st['ops_1_2_median_duration_sec']:.1f}s"
                if st.get('ops_1_2_median_duration_sec') is not None else '-'
            )
            qa_med = (
                f"{st['qa_median_duration_sec']:.1f}s"
                if st.get('qa_median_duration_sec') is not None else '-'
            )
            lines.append(
                f"| {b} | {st.get('code_1_2_steps', 0)} ({rev_rate}) | "
                f"{st.get('ops_1_2_steps', 0)} ({ops_med}) | "
                f"{st.get('qa_steps', 0)} ({qa_med}) | "
                f"{st.get('light_gate_total', 0)} ({st.get('light_gate_pass', 0)}/"
                f"{st.get('light_gate_reject', 0)}/{st.get('light_gate_error', 0)}) |"
            )
        lines.append(
            f"\n> ℹ️ Aiden 6.1 分层策略: 返工自动升阶至 6.2 (`aiden_61_rework_escalated`) {rework_esc} 次 | "
            f"网关模型降级 (`aiden_fallback`) {aiden_fb} 次"
        )

    cur_tpq = report['current'].get('three_pool_quota')
    cur_ch = report['current'].get('choreography_health')
    base_win_data = report.get('baseline') or {}
    base_tpq = base_win_data.get('three_pool_quota') if base_win_data else None
    base_ch = base_win_data.get('choreography_health') if base_win_data else None
    if cur_tpq is not None or cur_ch is not None:
        lines.extend([
            '',
            '## 三池额度与编排健康度 (3-Pool Quota & Choreography)',
        ])
        if cur_tpq is not None:
            cur_pools = cur_tpq.get('pools') or {}
            base_pools = (base_tpq or {}).get('pools') or {}
            pool_labels = (
                ('gemini_scarce', 'Gemini 稀缺池 (`gemini_scarce`)'),
                ('codex_official', 'Codex 官方池 (`codex_official`)'),
                ('aiden_abundant', 'Aiden 充裕池 (`aiden_abundant`)'),
                ('claude_other', 'Claude / 其他 (`claude_other`)'),
            )
            lines.extend([
                '',
                '| 配额池 | 当前 Steps | 当前非缓存Token (占比) | 当前耗时 (占比) | 基线非缓存Token (占比) |',
                '|---|---:|---:|---:|---:|',
            ])
            for pkey, plabel in pool_labels:
                cp = cur_pools.get(pkey) or {}
                bp = base_pools.get(pkey) or {}
                c_tok = _fmt_val(cp.get('uncached_tokens'), 'int')
                c_share = _fmt_val(cp.get('uncached_share'), 'pct')
                c_dur = _fmt_val(cp.get('duration_min'), 'min')
                c_dshare = _fmt_val(cp.get('duration_share'), 'pct')
                if base_tpq is not None:
                    b_cell = f"{_fmt_val(bp.get('uncached_tokens'), 'int')} ({_fmt_val(bp.get('uncached_share'), 'pct')})"
                else:
                    b_cell = '-'
                lines.append(
                    f"| {plabel} | {cp.get('steps', 0)} | {c_tok} ({c_share}) | {c_dur} ({c_dshare}) | {b_cell} |"
                )
            sub = cur_tpq.get('aiden_sub_pools') or {}
            agpt = sub.get('aiden_gpt') or {}
            agem = sub.get('aiden_gemini') or {}
            offload_rate_s = _fmt_val(cur_tpq.get('aiden_offload_rate'), 'pct')
            base_offload_s = (
                f" vs 基线 {_fmt_val(base_tpq.get('aiden_offload_rate'), 'pct')}"
                if base_tpq is not None else ''
            )
            lines.append(
                f"\n> ℹ️ Aiden 子池与分流: `aiden_gpt` {agpt.get('steps', 0)} 步 "
                f"({_fmt_val(agpt.get('uncached_tokens'), 'int')}) | "
                f"`aiden_gemini` {agem.get('steps', 0)} 步 "
                f"({_fmt_val(agem.get('uncached_tokens'), 'int')}) | "
                f"可分流命中率 {cur_tpq.get('aiden_offload_steps', 0)}/"
                f"{cur_tpq.get('aiden_offload_eligible_steps', 0)} ({offload_rate_s}{base_offload_s}) | "
                f"Aiden 不可用/降级 {cur_tpq.get('aiden_unavailable_count', 0)} 次"
            )

        if cur_ch is not None:
            cur_rc = cur_ch.get('review_to_code_uncached_ratio')
            cur_rc_s = f'{cur_rc:.2f}' if cur_rc is not None else '-'
            base_rc = (base_ch or {}).get('review_to_code_uncached_ratio')
            base_rc_s = f' (基线 {base_rc:.2f})' if (base_ch is not None and base_rc is not None) else ''
            het_s = _fmt_val(cur_ch.get('prod_review_heterogeneous_rate'), 'pct')
            base_het_s = (
                f" (基线 {_fmt_val(base_ch.get('prod_review_heterogeneous_rate'), 'pct')})"
                if base_ch is not None else ''
            )
            coord_pt = cur_ch.get('coordinator_calls_per_turn')
            coord_pt_s = f'{coord_pt:.2f}' if coord_pt is not None else '-'
            lines.append(
                f"\n> ℹ️ 编排健康度: `review/code` 非缓存Token比 **{cur_rc_s}**{base_rc_s} (目标 <= 1.10) | "
                f"生产 Review 异构率 **{het_s}**{base_het_s} "
                f"({cur_ch.get('prod_review_heterogeneous', 0)}/{cur_ch.get('prod_review_total', 0)}) | "
                f"主控调用/轮 {coord_pt_s} ({cur_ch.get('coordinator_calls', 0)} 次)"
            )

            rpool = cur_ch.get('research_pool_distribution') or {}
            brpool = (base_ch or {}).get('research_pool_distribution') or {}
            res_parts = []
            for pkey, plabel in (
                ('aiden_abundant', 'Aiden'),
                ('gemini_scarce', 'Gemini'),
                ('codex_official', 'Codex'),
                ('claude_other', 'Claude'),
            ):
                rp = rpool.get(pkey) or {}
                brp = brpool.get(pkey) or {}
                b_suffix = f" / 基线{brp.get('steps', 0)}" if base_ch is not None else ''
                res_parts.append(
                    f"{plabel} {rp.get('steps', 0)}步 ({_fmt_val(rp.get('uncached_tokens'), 'int')}{b_suffix})"
                )
            lines.append(f"\n> ℹ️ Research 池分布: {' | '.join(res_parts)}")

            rtiers = cur_ch.get('review_tier_distribution') or {}
            rt_parts = []
            for rt in ('light', 'standard', 'deep', 'unknown'):
                rts = rtiers.get(rt) or {}
                avg_t = _fmt_val(rts.get('avg_uncached_tokens'), 'int')
                avg_d = f"{rts['avg_duration_sec']:.1f}s" if rts.get('avg_duration_sec') is not None else '-'
                rt_parts.append(f"`{rt}` {rts.get('steps', 0)}步 (均{avg_t} / {avg_d})")
            lines.append(f"\n> ℹ️ Review 分层分布: {' | '.join(rt_parts)}")

            cur_tb = cur_ch.get('tier_breakdown') or {}
            base_tb = (base_ch or {}).get('tier_breakdown') or {}
            lines.extend([
                '',
                '| 任务分层 (A/B/C) | 轮次 | 中位耗时 (P90) | 中位非缓存Token | Gemini 稀缺池占比 | 基线 (轮次 / 中位耗时 / Gemini占比) |',
                '|---|---:|---:|---:|---:|---:|',
            ])
            for t_key in ('A', 'B', 'C'):
                ct = cur_tb.get(t_key) or {}
                bt = base_tb.get(t_key) or {}
                c_med = _fmt_val(ct.get('median_wall_min'), 'min')
                c_p90 = _fmt_val(ct.get('p90_wall_min'), 'min')
                c_utok = _fmt_val(ct.get('median_uncached_tokens'), 'int')
                c_gshare = _fmt_val(ct.get('gemini_scarce_share'), 'pct')
                if base_ch is not None:
                    b_summary = (
                        f"{bt.get('turns', 0)} / {_fmt_val(bt.get('median_wall_min'), 'min')} / "
                        f"{_fmt_val(bt.get('gemini_scarce_share'), 'pct')}"
                    )
                else:
                    b_summary = '-'
                lines.append(
                    f"| Tier {t_key} | {ct.get('turns', 0)} | {c_med} ({c_p90}) | "
                    f"{c_utok} | {c_gshare} | {b_summary} |"
                )

    cur_sh = report['current'].get('speed_health')
    base_sh = base_win_data.get('speed_health') if base_win_data else None
    if cur_sh is not None:
        lines.extend([
            '',
            '## 关键路径耗时健康度 (Critical-Path Speed Health)',
            '',
            '| 指标 | 当前值 | 基线值 | 变化 | 目标 | 状态 |',
            '|---|---:|---:|---:|---|:---:|',
        ])

        def _fmt_ratio_x(val: float | None) -> str:
            return '-' if val is None else f'{val:.2f}x'

        def _fmt_delta_x(delta: float | None) -> str:
            if delta is None:
                return '-'
            sign = '+' if delta > 0 else ''
            return f'{sign}{delta:.2f}x'

        sh_rows = [
            ('coordinator_time_share', '主控耗时占比 (`3-1`/`2-2`非审)', 'pct', '<= 25.0%', 0.25, 0.35),
            ('escalation_overhead_min_median', '升级交接中位开销 (`2-2`+`3-1`)', 'min', '<= 3.0m', 3.0, 5.0),
            ('escalation_overhead_share', '升级交接耗时占比', 'pct', '<= 15.0%', 0.15, 0.25),
            ('straggler_ratio_median', '并行编码拖尾比中位数', 'ratio_x', '<= 2.00x', 2.0, 3.0),
            ('consecutive_unchanged_ops_retries', '连续无变更空转运维重试', 'int', '0', 0.0, 2.0),
            ('redundant_ops_retry_blocked_count', '冗余运维重试拦截', 'int', '参考观测', None, None),
            ('auto_chained_steps', '自动串联步数 / 省去主控唤醒 (`auto_chained`)', 'int', '参考观测', None, None),
        ]
        for key, label, fmt, target_desc, target, warn in sh_rows:
            c_val = cur_sh.get(key)
            b_val = base_sh.get(key) if base_sh is not None else None
            delta = (c_val - b_val) if (c_val is not None and b_val is not None) else None
            if fmt == 'ratio_x':
                c_s = _fmt_ratio_x(c_val)
                b_s = _fmt_ratio_x(b_val)
                d_s = _fmt_delta_x(delta)
            else:
                c_s = _fmt_val(c_val, fmt)
                b_s = _fmt_val(b_val, fmt)
                d_s = _fmt_delta(delta, fmt)
            grade = _grade_metric(
                key,
                float(c_val) if c_val is not None else None,
                float(b_val) if b_val is not None else None,
                'info' if target is None else 'le',
                target,
                warn,
            )
            lines.append(f'| {label} | {c_s} | {b_s} | {d_s} | {target_desc} | {grade} |')

        lines.append(
            f"\n> ℹ️ 关键路径细节: 主控活跃 {cur_sh.get('coordinator_active_min', 0.0):.1f}m / "
            f"总活跃 {cur_sh.get('total_active_min', 0.0):.1f}m | "
            f"含升级开销轮次 {cur_sh.get('escalated_turns_with_overhead', 0)} | "
            f"并行编码波次 {cur_sh.get('parallel_coding_waves', 0)} | "
            f"自动串联省去唤醒 {cur_sh.get('auto_chained_steps', 0)} 次"
        )

    reconstruction = report['current'].get('reconstruction_health')
    if reconstruction:
        lines.extend(['', '## 重构对照指标', '', '| 指标 | 当前 |', '|---|---:|'])
        for key, value in reconstruction.items():
            if key != 'turns':
                lines.append(f'| {key} | {value if value is not None else "-"} |')
    return '\n'.join(lines) + '\n'


def resolve_windows(
    *,
    window_hours: float,
    baseline_hours: float,
    now_str: str | None = None,
    current_start_str: str | None = None,
    current_end_str: str | None = None,
    baseline_start_str: str | None = None,
    baseline_end_str: str | None = None,
) -> tuple[float, float, float | None, float | None]:
    """Resolve current and optional baseline unix timestamp ranges."""
    now_ts = parse_timestamp(now_str) if now_str else time.time()
    assert now_ts is not None

    cur_end = parse_timestamp(current_end_str) if current_end_str else now_ts
    assert cur_end is not None
    cur_start = (
        parse_timestamp(current_start_str)
        if current_start_str
        else cur_end - max(0.0, float(window_hours)) * 3600.0
    )
    assert cur_start is not None

    has_explicit_base = bool(baseline_start_str or baseline_end_str)
    if float(baseline_hours) <= 0.0 and not has_explicit_base:
        return cur_start, cur_end, None, None

    base_end = parse_timestamp(baseline_end_str) if baseline_end_str else cur_start
    assert base_end is not None
    base_start = (
        parse_timestamp(baseline_start_str)
        if baseline_start_str
        else base_end - max(0.0, float(baseline_hours)) * 3600.0
    )
    assert base_start is not None
    return cur_start, cur_end, base_start, base_end


def run_evaluation(
    *,
    db_path: str = DEFAULT_DB_PATH,
    preset: str = 'tiered-dev',
    window_hours: float = 24.0,
    baseline_hours: float = 24.0,
    now_str: str | None = None,
    current_start_str: str | None = None,
    current_end_str: str | None = None,
    baseline_start_str: str | None = None,
    baseline_end_str: str | None = None,
) -> dict[str, Any]:
    """Execute read-only DB load and return full structured evaluation report."""
    cur_start, cur_end, base_start, base_end = resolve_windows(
        window_hours=window_hours,
        baseline_hours=baseline_hours,
        now_str=now_str,
        current_start_str=current_start_str,
        current_end_str=current_end_str,
        baseline_start_str=baseline_start_str,
        baseline_end_str=baseline_end_str,
    )

    conn = open_readonly_db(db_path)
    try:
        total_sessions, turns = load_session_turns(conn, preset=preset)
    finally:
        conn.close()

    current = evaluate_window(
        turns,
        cur_start,
        cur_end,
        inclusive_end=True,
        total_preset_sessions=total_sessions,
    )
    baseline = None
    if base_start is not None and base_end is not None:
        baseline = evaluate_window(
            turns,
            base_start,
            base_end,
            inclusive_end=(base_end != cur_start),
            total_preset_sessions=total_sessions,
        )

    return build_report(
        current,
        baseline,
        db_path=db_path,
        preset=preset,
        cur_start=cur_start,
        cur_end=cur_end,
        base_start=base_start,
        base_end=base_end,
    )


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description='1-click read-only multi-agent team health evaluation & comparison',
    )
    parser.add_argument('--db', default=DEFAULT_DB_PATH, help='Path to teams.sqlite3')
    parser.add_argument('--preset', default='tiered-dev', help='Preset ID filter (or "all")')
    parser.add_argument('--window-hours', type=float, default=24.0, help='Current window hours')
    parser.add_argument(
        '--baseline-hours',
        type=float,
        default=24.0,
        help='Preceding baseline window hours (0 to skip)',
    )
    parser.add_argument('--now', default=None, help='Override current reference time (ISO-8601)')
    parser.add_argument('--current-start', default=None, help='Override current window start (ISO-8601)')
    parser.add_argument('--current-end', default=None, help='Override current window end (ISO-8601)')
    parser.add_argument('--baseline-start', default=None, help='Override baseline window start (ISO-8601)')
    parser.add_argument('--baseline-end', default=None, help='Override baseline window end (ISO-8601)')
    parser.add_argument(
        '--format',
        choices=('markdown', 'json'),
        default='markdown',
        help='Output format (markdown or json)',
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    try:
        report = run_evaluation(
            db_path=args.db,
            preset=args.preset,
            window_hours=args.window_hours,
            baseline_hours=args.baseline_hours,
            now_str=args.now,
            current_start_str=args.current_start,
            current_end_str=args.current_end,
            baseline_start_str=args.baseline_start,
            baseline_end_str=args.baseline_end,
        )
    except (FileNotFoundError, sqlite3.Error, ValueError) as exc:
        print(f'Error: {exc}', file=sys.stderr)
        return 2

    if args.format == 'json':
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(render_markdown(report), end='')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
