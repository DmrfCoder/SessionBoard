"""Read-only effectiveness comparison, feature adoption, and alert kernel."""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
import sqlite3
import tempfile
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple
from urllib.parse import quote

MIN_SAMPLE_RUNS = 3
DEFAULT_WINDOW_DAYS = 7
MAX_WINDOW_DAYS = 90
WEEKLY_SCHEDULE_NAME = "编队实效每周体检"
WEEKLY_SCHEDULE_CRON = "0 20 * * 0"

_BASELINE_SUBDIR = "orchestration_baselines"
_GOLDEN_LATEST_FILE = "golden_latest.json"
_EFFECTIVENESS_LATEST_FILE = "effectiveness_latest.json"
_CONTROL_CHANNELS = ("desktop_mcp", "cli_mcp", "legacy_tags", "none")
_FAILED_NODE_STATUSES = frozenset({"failed", "cancelled", "canceled", "timeout"})
_PASS_VERDICTS = frozenset({"PASS", "CLEAN"})
_ALERT_VERDICTS = frozenset({"ALERT", "REVISE"})
_LEGACY_RUN_GAP_SECONDS = 1800.0
_NODE_OPTIONAL_COLS = (
    ("deps_json", "'[]'"), ("task_kind", "''"), ("status", "''"), ("receipt_json", "'{}'"),
    ("session_mode", "'auto'"), ("started_at", "0.0"), ("finished_at", "0.0"), ("duration_ms", "0"),
    ("input_tokens", "0"), ("cached_input_tokens", "0"), ("output_tokens", "0"), ("attempt", "1"),
    ("rotation_reason", "''"), ("handoff_id", "''"), ("control_channel", "''"),
)
def _to_float(value: Any, default: float = 0.0) -> float:
    if isinstance(value, bool) or value is None:
        return default
    try:
        parsed = float(value)
        return parsed if math.isfinite(parsed) else default
    except (TypeError, ValueError):
        return default
def _to_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool) or value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default
def _json_obj(raw: Any, kind: type) -> Any:
    if isinstance(raw, kind):
        return raw
    if not raw or not isinstance(raw, str):
        return kind()
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, kind) else kind()
    except (TypeError, ValueError):
        return kind()
def _round_opt(value: Optional[float], digits: int = 4) -> Optional[float]:
    return round(value, digits) if (value is not None and math.isfinite(value)) else None
def _percentile(values: Sequence[float], q: float) -> Optional[int]:
    if not values:
        return None
    ordered = sorted(values)
    pos = (len(ordered) - 1) * q
    low, high = int(math.floor(pos)), int(math.ceil(pos))
    if low == high:
        return int(round(ordered[low]))
    weight = pos - low
    return int(round(ordered[low] * (1.0 - weight) + ordered[high] * weight))
def _open_readonly_db(db_path: Path) -> Optional[sqlite3.Connection]:
    if not db_path.is_file():
        return None
    try:
        conn = sqlite3.connect("file:" + quote(str(db_path.resolve()), safe="/:") + "?mode=ro", uri=True, timeout=5.0)
        conn.row_factory = sqlite3.Row
        return conn
    except sqlite3.Error:
        return None

def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    try:
        return {str(row["name"]) for row in conn.execute("PRAGMA table_info(" + table + ")").fetchall()}
    except sqlite3.Error:
        return set()

def _build_window_stats(
    source: str, run_count: int, total_nodes: int, session_count: int,
    durations: Sequence[float], avg_peak: float, parallel_ratio: float,
    first_passes: int, reworks: Sequence[int], review_pass: int, review_total: int,
    failed_nodes: int, total_in: int, total_cached: int, total_out: int,
) -> Dict[str, Any]:
    fresh_in = max(0, total_in - total_cached)
    return {
        "run_count": run_count, "node_count": total_nodes, "session_count": session_count,
        "duration_p50_ms": _percentile(durations, 0.50), "duration_p90_ms": _percentile(durations, 0.90),
        "avg_parallel_peak": _round_opt(avg_peak, 3), "parallel_run_ratio": _round_opt(parallel_ratio, 4),
        "first_pass_ratio": _round_opt(first_passes / run_count, 4),
        "avg_rework_count": _round_opt(sum(reworks) / run_count, 3),
        "review_pass_ratio": _round_opt(review_pass / review_total, 4) if review_total > 0 else None,
        "node_failure_ratio": _round_opt(failed_nodes / total_nodes, 4) if total_nodes > 0 else None,
        "input_tokens": total_in, "cached_input_tokens": total_cached,
        "fresh_input_tokens": fresh_in, "output_tokens": total_out,
        "cache_hit_ratio": _round_opt(total_cached / total_in, 4) if total_in > 0 else None,
        "avg_fresh_input_per_node": _round_opt(fresh_in / total_nodes, 1) if (total_nodes > 0 and total_in > 0) else None,
        "source": source,
    }

def _empty_window_stats(source: str = "empty") -> Dict[str, Any]:
    return {
        "run_count": 0, "node_count": 0, "session_count": 0, "duration_p50_ms": None, "duration_p90_ms": None,
        "avg_parallel_peak": None, "parallel_run_ratio": None, "first_pass_ratio": None, "avg_rework_count": None,
        "review_pass_ratio": None, "node_failure_ratio": None, "input_tokens": 0, "cached_input_tokens": 0,
        "fresh_input_tokens": 0, "output_tokens": 0, "cache_hit_ratio": None, "avg_fresh_input_per_node": None,
        "source": source,
    }

def _compute_parallel_peak(intervals: Sequence[Tuple[int, int]]) -> int:
    events = [ev for s, d in intervals if d > 0 for ev in ((s, 1), (s + d, -1))]
    if not events:
        return 1 if intervals else 0
    events.sort(key=lambda item: (item[0], item[1]))
    active = peak = 0
    for _, delta in events:
        active += delta
        peak = max(peak, active)
    return max(1, peak)

def _extract_node_record(row: sqlite3.Row) -> Dict[str, Any]:
    receipt = _json_obj(row["receipt_json"], dict)
    outputs = receipt.get("outputs") if isinstance(receipt.get("outputs"), dict) else {}
    tele = outputs.get("_telemetry") if isinstance(outputs.get("_telemetry"), dict) else {}
    started_at = _to_float(row["started_at"], 0.0) or _to_float(tele.get("started_at"), 0.0)
    finished_at = _to_float(row["finished_at"], 0.0) or _to_float(tele.get("finished_at"), 0.0)
    duration_ms = max(0, _to_int(row["duration_ms"], 0)) or max(0, _to_int(tele.get("duration_ms"), 0))
    if duration_ms <= 0 and started_at > 0.0 and finished_at >= started_at:
        duration_ms = int(round((finished_at - started_at) * 1000.0))
    elif finished_at <= 0.0 and started_at > 0.0 and duration_ms > 0:
        finished_at = started_at + (duration_ms / 1000.0)
    elif started_at <= 0.0 and finished_at > 0.0 and duration_ms > 0:
        started_at = max(0.0, finished_at - (duration_ms / 1000.0))
    in_tok = max(0, _to_int(row["input_tokens"], 0)) or max(0, _to_int(tele.get("input_tokens"), 0))
    cached_tok = max(0, _to_int(row["cached_input_tokens"], 0)) or max(0, _to_int(tele.get("cached_input_tokens"), 0))
    out_tok = max(0, _to_int(row["output_tokens"], 0)) or max(0, _to_int(tele.get("output_tokens"), 0))
    attempt = max(1, _to_int(row["attempt"], 1))
    if attempt <= 1 and tele.get("attempt") is not None:
        attempt = max(1, _to_int(tele.get("attempt"), 1))
    channel = str(row["control_channel"] or "") or str(tele.get("control_channel") or "")
    return {
        "node_id": str(row["node_id"] or ""), "run_id": str(row["run_id"] or ""),
        "deps": [str(item) for item in _json_obj(row["deps_json"], list) if item],
        "task_kind": str(row["task_kind"] or ""), "status": str(row["status"] or ""),
        "session_mode": str(row["session_mode"] or "auto"),
        "started_at": started_at, "finished_at": finished_at, "duration_ms": duration_ms,
        "input_tokens": in_tok + cached_tok if cached_tok > in_tok else in_tok, "cached_input_tokens": cached_tok,
        "output_tokens": out_tok, "attempt": attempt,
        "rotation_reason": str(row["rotation_reason"] or "") or str(tele.get("rotation_reason") or ""),
        "handoff_id": str(row["handoff_id"] or "") or str(tele.get("handoff_id") or ""),
        "control_channel": channel if channel in _CONTROL_CHANNELS else "none",
        "verdict": str(receipt.get("verdict") or "").upper(),
    }

def _preset_session_ids(teams_conn: Optional[sqlite3.Connection], preset: Optional[str]) -> Optional[set[str]]:
    if not preset:
        return None
    if teams_conn is None or not _table_columns(teams_conn, "team_sessions"):
        return set()
    try:
        rows = teams_conn.execute("SELECT root_session_id, config_json FROM team_sessions").fetchall()
    except sqlite3.Error:
        return set()
    return {
        str(row["root_session_id"] or "") for row in rows
        if preset in {str(_json_obj(row["config_json"], dict).get(k) or "") for k in ("id", "preset_id", "name")}
    }

def _run_matches_preset(run_row: sqlite3.Row, preset: Optional[str], allowed_sids: Optional[set[str]]) -> bool:
    if not preset or (allowed_sids and str(run_row["root_session_id"] or "") in allowed_sids):
        return True
    meta, spec = _json_obj(run_row["meta_json"], dict), _json_obj(run_row["spec_json"], dict)
    return preset in {
        str(meta.get("preset") or ""), str(meta.get("preset_id") or ""),
        str(meta.get("team_preset_id") or ""), str(spec.get("preset") or ""), str(spec.get("preset_id") or ""),
    }

def _query_orch_runs_and_nodes(
    conn: sqlite3.Connection, start_ts: float, end_ts: float, *,
    inclusive_end: bool, preset: Optional[str], allowed_sids: Optional[set[str]],
) -> Tuple[List[sqlite3.Row], Dict[str, List[Dict[str, Any]]]]:
    if not _table_columns(conn, "orch_runs") or not _table_columns(conn, "orch_nodes"):
        return [], {}
    op = "<=" if inclusive_end else "<"
    run_rows = conn.execute(
        "SELECT run_id, root_session_id, status, spec_json, meta_json, created_at, updated_at "
        "FROM orch_runs WHERE created_at >= ? AND created_at " + op + " ? ORDER BY created_at ASC",
        (start_ts, end_ts),
    ).fetchall()
    runs = [row for row in run_rows if _run_matches_preset(row, preset, allowed_sids)]
    if not runs:
        return [], {}
    node_cols = _table_columns(conn, "orch_nodes")
    cols_sql = ", ".join(["node_id", "run_id"] + [
        col if col in node_cols else f"{fb} AS {col}" for col, fb in _NODE_OPTIONAL_COLS
    ])
    nodes_by_run: Dict[str, List[Dict[str, Any]]] = {str(r["run_id"]): [] for r in runs}
    run_ids = list(nodes_by_run.keys())
    for idx in range(0, len(run_ids), 400):
        chunk = run_ids[idx : idx + 400]
        rows = conn.execute(
            "SELECT " + cols_sql + " FROM orch_nodes WHERE run_id IN (" + ",".join("?" for _ in chunk) + ") ORDER BY rowid ASC",
            chunk,
        ).fetchall()
        for row in rows:
            rec = _extract_node_record(row)
            nodes_by_run.setdefault(rec["run_id"], []).append(rec)
    return runs, nodes_by_run

def _is_superseded_run(run) -> bool:
    meta = _json_obj(run["meta_json"], dict)
    return str(run["status"] or "").lower() in {"canceled", "cancelled"} or any(
        key in meta for key in ("superseded_by", "superseded_reason"))

def _aggregate_orch_window(
    runs: Sequence[sqlite3.Row], nodes_by_run: Dict[str, List[Dict[str, Any]]],
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    empty_aux = {
        "multi_node_run_count": 0, "dag_run_count": 0, "handoff_run_ids": set(),
        "session_ids": set(), "control_channel_counts": {k: 0 for k in _CONTROL_CHANNELS},
        "task_isolation_rotation_count": 0, "intra_turn_reuse_count": 0,
    }
    runs = [run for run in runs if not _is_superseded_run(run)]
    if not runs:
        return _empty_window_stats("empty"), empty_aux

    durations: List[float] = []
    peaks: List[int] = []
    rework_counts: List[int] = []
    first_passes = parallel_runs = multi_node_runs = dag_runs = 0
    total_nodes = failed_nodes = review_total = review_pass = 0
    total_in = total_cached = total_out = rotation_count = reuse_count = 0
    session_ids: set[str] = set()
    handoff_run_ids: set[str] = set()
    channel_counts = {key: 0 for key in _CONTROL_CHANNELS}

    for run in runs:
        run_id, sid = str(run["run_id"]), str(run["root_session_id"] or "")
        if sid:
            session_ids.add(sid)
        nodes = nodes_by_run.get(run_id, [])
        total_nodes += len(nodes)
        multi_node_runs += int(len(nodes) >= 2)
        dag_runs += int(any(n["deps"] for n in nodes))

        timed_starts = [n["started_at"] for n in nodes if n["started_at"] > 0.0]
        timed_ends = [n["finished_at"] for n in nodes if n["finished_at"] > 0.0]
        run_created, run_updated = _to_float(run["created_at"], 0.0), _to_float(run["updated_at"], 0.0)
        run_start = min(timed_starts) if timed_starts else run_created

        intervals: List[Tuple[int, int]] = []
        attempt_reworks = alert_verdicts = 0
        for node in nodes:
            off_ms = max(0, int(round((node["started_at"] - run_start) * 1000.0))) if (node["started_at"] > 0.0 and run_start > 0.0) else 0
            intervals.append((off_ms, node["duration_ms"]))
            total_in += node["input_tokens"]
            total_cached += node["cached_input_tokens"]
            total_out += node["output_tokens"]
            attempt_reworks += max(0, node["attempt"] - 1)
            verdict = node["verdict"]
            alert_verdicts += int(verdict in _ALERT_VERDICTS)
            if node["task_kind"] == "review" or verdict in (_PASS_VERDICTS | _ALERT_VERDICTS):
                review_total += 1
                review_pass += int(verdict in _PASS_VERDICTS)
            failed_nodes += int(node["status"] in _FAILED_NODE_STATUSES)
            if node["handoff_id"]:
                handoff_run_ids.add(run_id)
            channel_counts[node["control_channel"]] += 1
            if node["rotation_reason"] or node["session_mode"] == "fresh":
                rotation_count += 1
            elif node["session_mode"] in ("continue", "reuse") or (node["attempt"] > 1 and not node["rotation_reason"]):
                reuse_count += 1

        if timed_starts and timed_ends and max(timed_ends) >= run_start:
            run_dur = int(round((max(timed_ends) - run_start) * 1000.0))
        elif intervals and any(dur > 0 for _, dur in intervals):
            run_dur = max(off + dur for off, dur in intervals)
        elif run_updated > run_created > 0.0:
            run_dur = int(round((run_updated - run_created) * 1000.0))
        else:
            run_dur = 0
        if run_dur > 0:
            durations.append(float(run_dur))
        peak = _compute_parallel_peak(intervals) if intervals else 1
        peaks.append(peak)
        parallel_runs += int(peak >= 2)
        rework = max(attempt_reworks, alert_verdicts)
        rework_counts.append(rework)
        first_passes += int(str(run["status"] or "") == "completed" and rework == 0)

    run_count = len(runs)
    stats = _build_window_stats(
        "orchestration", run_count, total_nodes, len(session_ids), durations,
        sum(peaks) / run_count, parallel_runs / run_count, first_passes, rework_counts,
        review_pass, review_total, failed_nodes, total_in, total_cached, total_out,
    )
    aux = {
        "multi_node_run_count": multi_node_runs, "dag_run_count": dag_runs,
        "handoff_run_ids": handoff_run_ids, "session_ids": session_ids,
        "control_channel_counts": channel_counts,
        "task_isolation_rotation_count": rotation_count, "intra_turn_reuse_count": reuse_count,
    }
    return stats, aux

def _extract_ledger_tokens(meta: Dict[str, Any]) -> Tuple[int, int, int]:
    tm = meta.get("turn_metrics") if isinstance(meta.get("turn_metrics"), dict) else {}
    usage = next((value for value in (tm.get("usage"), tm, meta.get("usage"), meta.get("token_usage"))
                  if isinstance(value, dict) and any(k in value for k in ("input_tokens", "prompt_tokens", "cached_input_tokens", "cache_read_tokens"))), {})
    def token(*keys):
        return next((max(0, _to_int(source.get(key), 0)) for source in (meta, usage)
                     for key in keys if source.get(key) is not None), 0)
    in_tok = token("input_tokens", "prompt_tokens")
    cached_tok = token("cached_input_tokens", "cache_read_input_tokens", "cache_read_tokens")
    out_tok = token("output_tokens", "completion_tokens")
    total_in = in_tok + cached_tok if "cache_read_tokens" in usage or "cache_read_tokens" in meta or cached_tok > in_tok else in_tok
    return total_in, cached_tok, out_tok

def _aggregate_legacy_ledger(
    teams_conn: Optional[sqlite3.Connection], start_ts: float, end_ts: float, *, allowed_sids: Optional[set[str]],
) -> Dict[str, Any]:
    if teams_conn is None or not _table_columns(teams_conn, "team_ledger"):
        return _empty_window_stats("empty")
    try:
        rows = teams_conn.execute(
            "SELECT seq, root_session_id, entry_kind, meta_json, created_at FROM team_ledger "
            "WHERE entry_kind IN ('user', 'role_reply') AND created_at >= ? AND created_at < ? "
            "ORDER BY root_session_id ASC, created_at ASC, seq ASC",
            (start_ts, end_ts),
        ).fetchall()
    except sqlite3.Error:
        return _empty_window_stats("empty")

    filtered = [r for r in rows if allowed_sids is None or str(r["root_session_id"] or "") in allowed_sids]
    if not filtered:
        return _empty_window_stats("empty")

    groups: Dict[str, List[Tuple[float, Dict[str, Any]]]] = {}
    last_by_sid: Dict[str, Tuple[float, str]] = {}
    user_sids = {str(r["root_session_id"] or "") for r in filtered if r["entry_kind"] == "user"}
    turns = {}
    for row in filtered:
        sid, created, meta = str(row["root_session_id"] or ""), _to_float(row["created_at"], 0.0), _json_obj(row["meta_json"], dict)
        explicit = str(meta.get("run_id") or meta.get("request_id") or meta.get("turn_id") or "").strip()
        if row["entry_kind"] == "user":
            turns[sid] = f"{sid}::user-{row['seq']}"
            continue
        if sid in user_sids:
            gkey = turns.get(sid, f"{sid}::before-first-user")
        elif explicit:
            gkey = f"{sid}::{explicit}"
        else:
            prev = last_by_sid.get(sid)
            gkey = prev[1] if (prev is not None and (created - prev[0]) <= _LEGACY_RUN_GAP_SECONDS) else f"{sid}::seq-{row['seq']}"
            last_by_sid[sid] = (created, gkey)
        groups.setdefault(gkey, []).append((created, meta))
    if not groups:
        return _empty_window_stats("empty")
    durations: List[float] = []
    reworks: List[int] = []
    first_passes = total_nodes = failed_nodes = review_total = review_pass = 0
    total_in = total_cached = total_out = 0
    session_ids = {str(r["root_session_id"] or "") for r in filtered if str(r["root_session_id"] or "")}

    for items in groups.values():
        total_nodes += len(items)
        run_dur = run_rework = 0
        run_failed = False
        timestamps = [ts for ts, _ in items if ts > 0.0]
        for _, meta in items:
            tm = meta.get("turn_metrics") if isinstance(meta.get("turn_metrics"), dict) else {}
            run_dur += max(0, _to_int(tm.get("duration_ms"), 0) or _to_int(meta.get("duration_ms"), 0) or _to_int(meta.get("elapsed_ms"), 0) or _to_int(meta.get("latency_ms"), 0))
            in_tok, cached_tok, out_tok = _extract_ledger_tokens(meta)
            total_in += in_tok
            total_cached += cached_tok
            total_out += out_tok
            attempt = max(1, _to_int(meta.get("attempt"), 1))
            verdict = str(meta.get("verdict") or meta.get("review_verdict") or "").upper()
            run_rework += 1 if verdict in _ALERT_VERDICTS else max(0, attempt - 1)
            if meta.get("review_gate") or meta.get("action_mode") == "review" or verdict in (_PASS_VERDICTS | _ALERT_VERDICTS):
                review_total += 1
                review_pass += int(verdict in _PASS_VERDICTS)
            if str(meta.get("step_status") or "").lower() in _FAILED_NODE_STATUSES or meta.get("error"):
                failed_nodes += 1
                run_failed = True
        if run_dur <= 0 and len(timestamps) >= 2 and max(timestamps) > min(timestamps):
            run_dur = int(round((max(timestamps) - min(timestamps)) * 1000.0))
        if run_dur > 0:
            durations.append(float(run_dur))
        reworks.append(run_rework)
        first_passes += int(not run_failed and run_rework == 0)

    return _build_window_stats(
        "legacy_ledger", len(groups), total_nodes, len(session_ids), durations,
        1.0, 0.0, first_passes, reworks, review_pass, review_total,
        failed_nodes, total_in, total_cached, total_out,
    )

def _compute_deltas(baseline: Dict[str, Any], current: Dict[str, Any]) -> Dict[str, Optional[float]]:
    def _pct(cur_val: Any, base_val: Any) -> Optional[float]:
        if cur_val is None or base_val is None or float(base_val) <= 0.0:
            return None
        return _round_opt((float(cur_val) - float(base_val)) / float(base_val), 4)

    def _diff(cur_val: Any, base_val: Any, digits: int = 4) -> Optional[float]:
        return _round_opt(float(cur_val) - float(base_val), digits) if (cur_val is not None and base_val is not None) else None

    return {
        "duration_p50_ms_pct": _pct(current.get("duration_p50_ms"), baseline.get("duration_p50_ms")),
        "cache_hit_ratio_pp": _diff(current.get("cache_hit_ratio"), baseline.get("cache_hit_ratio"), 4),
        "avg_fresh_input_per_node_pct": _pct(current.get("avg_fresh_input_per_node"), baseline.get("avg_fresh_input_per_node")),
        "first_pass_ratio_pp": _diff(current.get("first_pass_ratio"), baseline.get("first_pass_ratio"), 4),
        "avg_rework_count_delta": _diff(current.get("avg_rework_count"), baseline.get("avg_rework_count"), 3),
        "avg_parallel_peak_delta": _diff(current.get("avg_parallel_peak"), baseline.get("avg_parallel_peak"), 3),
    }

def _compute_feature_adoption(
    orch_conn: Optional[sqlite3.Connection], current_runs: Sequence[sqlite3.Row], aux: Dict[str, Any],
) -> Dict[str, Any]:
    counts = dict(aux.get("control_channel_counts") or {key: 0 for key in _CONTROL_CHANNELS})
    ctrl_total = counts["desktop_mcp"] + counts["cli_mcp"] + counts["legacy_tags"]
    session_ids: set[str] = set(aux.get("session_ids") or set())
    bb_versions: List[int] = []
    if orch_conn is not None and session_ids and _table_columns(orch_conn, "orch_blackboard"):
        sid_list = sorted(session_ids)
        try:
            rows = orch_conn.execute(
                "SELECT version FROM orch_blackboard WHERE root_session_id IN (" + ",".join("?" for _ in sid_list) + ")",
                sid_list,
            ).fetchall()
            bb_versions = [max(1, _to_int(r["version"], 1)) for r in rows]
        except sqlite3.Error:
            bb_versions = []

    handoff_runs: set[str] = set(aux.get("handoff_run_ids") or set())
    run_ids = [str(r["run_id"]) for r in current_runs]
    if orch_conn is not None and run_ids and _table_columns(orch_conn, "orch_handoffs"):
        try:
            rows = orch_conn.execute(
                "SELECT DISTINCT run_id FROM orch_handoffs WHERE run_id IN (" + ",".join("?" for _ in run_ids) + ")",
                run_ids,
            ).fetchall()
            handoff_runs.update(str(r["run_id"]) for r in rows if r["run_id"])
        except sqlite3.Error:
            pass

    run_count = len(current_runs)
    return {
        "native_control_ratio": _round_opt((counts["desktop_mcp"] + counts["cli_mcp"]) / ctrl_total, 4) if ctrl_total > 0 else None,
        "legacy_tag_fallback_ratio": _round_opt(counts["legacy_tags"] / ctrl_total, 4) if ctrl_total > 0 else None,
        "control_channel_counts": counts,
        "blackboard_session_ratio": _round_opt(len(bb_versions) / len(session_ids), 4) if session_ids else None,
        "avg_blackboard_version": _round_opt(sum(bb_versions) / len(bb_versions), 2) if bb_versions else 0.0,
        "handoff_coverage_ratio": _round_opt(len(handoff_runs) / run_count, 4) if run_count > 0 else None,
        "dag_dependency_run_ratio": _round_opt(aux.get("dag_run_count", 0) / run_count, 4) if run_count > 0 else None,
        "task_isolation_rotation_count": int(aux.get("task_isolation_rotation_count", 0)),
        "intra_turn_reuse_count": int(aux.get("intra_turn_reuse_count", 0)),
    }

def _alert(severity: str, code: str, title: str, detail: str, suggestion: str) -> Dict[str, str]:
    return {"severity": severity, "code": code, "title": title, "detail": detail, "suggestion": suggestion}

def _evaluate_alerts(
    current: Dict[str, Any], deltas: Dict[str, Optional[float]], adoption: Dict[str, Any], multi_node_run_count: int,
) -> Tuple[bool, str, List[Dict[str, str]]]:
    if current["run_count"] < MIN_SAMPLE_RUNS:
        return False, "insufficient_sample", []
    alerts: List[Dict[str, str]] = []
    counts = adoption.get("control_channel_counts") or {}
    ctrl_total = sum(_to_int(counts.get(k), 0) for k in ("desktop_mcp", "cli_mcp", "legacy_tags"))
    fb = adoption.get("legacy_tag_fallback_ratio")
    if ctrl_total >= 3 and fb is not None and fb >= 0.4:
        alerts.append(_alert(
            "red" if fb >= 0.7 else "yellow", "legacy_tag_fallback_high", "控制协议回退比例偏高",
            f"本期控制调用中旧标签回退占比达 {int(round(fb * 100))}%，未充分走原生结构化控制工具。",
            "检查桌面客户端插件是否已刷新到最新版本，并确认编排控制工具在主控会话正常暴露。",
        ))
    if current["session_count"] >= 3 and adoption.get("blackboard_session_ratio") == 0.0:
        alerts.append(_alert(
            "yellow", "blackboard_unused", "会话白板尚未启用",
            f"本期已有 {current['session_count']} 个活跃协同会话，但无一写入结构化白板。",
            "检查主控提示词与白板工具写入路径，避免子角色继续依赖长流水账上下文。",
        ))
    if multi_node_run_count >= 3 and adoption.get("dag_dependency_run_ratio") == 0.0:
        alerts.append(_alert(
            "yellow", "dag_unused", "DAG 依赖调度未触发",
            f"本期有 {multi_node_run_count} 次多节点运行，但均未声明节点前后依赖，可能退化为整批等待。",
            "在可拆分的上下游任务中显式声明依赖关系，释放就绪即触发的并发提速。",
        ))
    cache_pp = deltas.get("cache_hit_ratio_pp")
    if cache_pp is not None and cache_pp <= -0.15:
        alerts.append(_alert(
            "yellow", "cache_hit_drop", "缓存命中率明显下滑",
            f"本期缓存命中率较上期下降 {abs(cache_pp) * 100:.1f} 个百分点。",
            "核查同任务返修是否发生非预期换脑，或静态提示词前缀是否频繁变动。",
        ))
    avg_rw, rw_delta = current.get("avg_rework_count"), deltas.get("avg_rework_count_delta")
    if (avg_rw is not None and avg_rw >= 1.5) or (rw_delta is not None and rw_delta >= 0.5):
        detail = f"本期平均返修次数为 {avg_rw:.2f}" + (f"（较上期变化 {rw_delta:+.2f}）" if rw_delta is not None else "") + "。"
        alerts.append(_alert(
            "red" if (avg_rw is not None and avg_rw >= 1.5) else "yellow", "rework_spike", "任务返修率偏高", detail,
            "复盘近期交接包内容与换脑边界，确认子角色交接信息是否完整清晰。",
        ))
    fresh_pct = deltas.get("avg_fresh_input_per_node_pct")
    if fresh_pct is not None and fresh_pct >= 0.35:
        alerts.append(_alert(
            "yellow", "fresh_token_spike", "单步新增输入消耗显著上升",
            f"本期单节点新增输入 Token 较上期增长 {fresh_pct * 100:.1f}%。",
            "检查白板增量同步与上下文隔离策略，避免重复注入大段历史正文。",
        ))
    grade = "red" if any(a["severity"] == "red" for a in alerts) else ("yellow" if alerts else "green")
    return True, grade, alerts

def load_golden_baseline(data_dir: os.PathLike[str] | str) -> Dict[str, Any]:
    path = Path(data_dir) / _BASELINE_SUBDIR / _GOLDEN_LATEST_FILE
    try:
        raw = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None
    except (OSError, ValueError):
        raw = None
    return {"available": True, **raw} if isinstance(raw, dict) else {"available": False}

def build_effectiveness_report(
    data_dir: os.PathLike[str] | str, *, window_days: int = DEFAULT_WINDOW_DAYS,
    split_at: Optional[float] = None, preset: Optional[str] = None, now: Optional[float] = None,
) -> Dict[str, Any]:
    if isinstance(window_days, bool) or not isinstance(window_days, int) or not (1 <= window_days <= MAX_WINDOW_DAYS):
        raise ValueError(f"window_days must be an integer between 1 and {MAX_WINDOW_DAYS}")
    now_ts = _to_float(now, time.time()) if now is not None else time.time()
    win_sec = float(window_days) * 86400.0
    if split_at is not None:
        split_ts = _to_float(split_at, -1.0)
        if split_ts <= 0.0:
            raise ValueError("split_at must be a positive unix timestamp")
        base_start, base_end, cur_start = split_ts - win_sec, split_ts, split_ts
        cur_end = min(now_ts, split_ts + win_sec) if split_ts <= now_ts else (split_ts + win_sec)
    else:
        split_ts = now_ts - win_sec
        base_start, base_end, cur_start, cur_end = now_ts - 2.0 * win_sec, split_ts, split_ts, now_ts
    clean_preset, base_dir = (str(preset).strip() if preset else None), Path(data_dir)
    orch_conn = _open_readonly_db(base_dir / "orchestration.sqlite3")
    teams_conn = _open_readonly_db(base_dir / "teams.sqlite3")
    try:
        allowed_sids = _preset_session_ids(teams_conn, clean_preset)
        if orch_conn is not None:
            b_runs, b_nodes = _query_orch_runs_and_nodes(orch_conn, base_start, base_end, inclusive_end=False, preset=clean_preset, allowed_sids=allowed_sids)
            cur_runs, c_nodes = _query_orch_runs_and_nodes(orch_conn, cur_start, cur_end, inclusive_end=True, preset=clean_preset, allowed_sids=allowed_sids)
            cur_runs = [run for run in cur_runs if not _is_superseded_run(run)]
            baseline, _ = _aggregate_orch_window(b_runs, b_nodes)
            current, cur_aux = _aggregate_orch_window(cur_runs, c_nodes)
        else:
            cur_runs, baseline = [], _empty_window_stats("empty")
            current, cur_aux = _aggregate_orch_window([], {})
        if baseline["run_count"] == 0:
            baseline = _aggregate_legacy_ledger(teams_conn, base_start, base_end, allowed_sids=allowed_sids)
        deltas = _compute_deltas(baseline, current)
        adoption = _compute_feature_adoption(orch_conn, cur_runs, cur_aux)
        sample_ready, overall_grade, alerts = _evaluate_alerts(current, deltas, adoption, int(cur_aux.get("multi_node_run_count", 0)))
    finally:
        for conn in (orch_conn, teams_conn):
            if conn is not None:
                conn.close()
    return {
        "ok": True, "generated_at": now_ts, "window_days": window_days, "split_at": split_ts,
        "overall_grade": overall_grade, "sample_ready": sample_ready, "min_sample_runs": MIN_SAMPLE_RUNS,
        "baseline": baseline, "current": current, "deltas": deltas,
        "feature_adoption": adoption, "alerts": alerts, "golden_baseline": load_golden_baseline(base_dir),
    }

def save_snapshot(report: Dict[str, Any], *, data_dir: os.PathLike[str] | str) -> str:
    out_dir = Path(data_dir) / _BASELINE_SUBDIR
    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / _EFFECTIVENESS_LATEST_FILE
    fd, tmp_name = tempfile.mkstemp(prefix=".effectiveness_", suffix=".tmp", dir=str(out_dir))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, target)
    except BaseException:
        try: os.unlink(tmp_name)
        except OSError: pass
        raise
    return str(target)

def render_chinese_summary(report: Dict[str, Any], *, only_alert: bool = False) -> str:
    grade = str(report.get("overall_grade") or "insufficient_sample")
    if only_alert and grade not in ("yellow", "red"):
        return ""
    pct = lambda v: "-" if v is None else f"{v * 100:.1f}%"
    labels = {
        "green": "绿灯（健康）", "yellow": "黄灯（存在关注项）",
        "red": "红灯（存在明显劣化或回退）", "insufficient_sample": "样本不足（暂不评级）",
    }
    cur, base, adopt = report.get("current") or {}, report.get("baseline") or {}, report.get("feature_adoption") or {}
    lines = [
        f"编队实效体检：{labels.get(grade, grade)}（近 {report.get('window_days', DEFAULT_WINDOW_DAYS)} 天）",
        f"样本量：本期 {cur.get('run_count', 0)} 次运行 / {cur.get('node_count', 0)} 节点；上期 {base.get('run_count', 0)} 次运行（来源：{base.get('source', 'empty')}）",
        f"核心表现：P50 耗时 {cur.get('duration_p50_ms') or '-'} ms，一次通过率 {pct(cur.get('first_pass_ratio'))}，缓存命中率 {pct(cur.get('cache_hit_ratio'))}，平均返修 {cur.get('avg_rework_count') if cur.get('avg_rework_count') is not None else '-'}",
        f"新能力命中：原生工具 {pct(adopt.get('native_control_ratio'))}，白板覆盖 {pct(adopt.get('blackboard_session_ratio'))}，DAG 依赖 {pct(adopt.get('dag_dependency_run_ratio'))}",
    ]
    alerts = report.get("alerts") or []
    if alerts:
        lines.append("预警明细：")
        for item in alerts:
            tag = "红灯" if item.get("severity") == "red" else "黄灯"
            lines.append(f"- [{tag}] {item.get('title', '')}：{item.get('detail', '')} 建议：{item.get('suggestion', '')}")
    return "\n".join(lines)

def build_recommended_schedule_spec(runtime_root: os.PathLike[str] | str, *, data_dir: Optional[os.PathLike[str] | str] = None) -> Dict[str, Any]:
    fallback_root = str(Path(runtime_root).resolve())
    default_data_dir = str(Path(data_dir).expanduser().resolve()) if data_dir is not None else ""
    script = (
        "import json, os, pathlib, sys\n"
        f"FALLBACK_ROOT, DEFAULT_DATA_DIR = {fallback_root!r}, {default_data_dir!r}\n"
        "raw_dir = (os.environ.get('BOARD_DATA_DIR') or '').strip() or DEFAULT_DATA_DIR\n"
        "data_dir = pathlib.Path(raw_dir).expanduser() if raw_dir else None\n"
        "runtime_root, loc = FALLBACK_ROOT, (data_dir / 'runtime-location.json' if data_dir else None)\n"
        "if loc and loc.is_file():\n"
        "    try:\n"
        "        cand = json.loads(loc.read_text(encoding='utf-8')).get('root')\n"
        "        if isinstance(cand, str) and pathlib.Path(cand).is_dir():\n"
        "            runtime_root = cand\n"
        "    except Exception:\n"
        "        pass\n"
        "if runtime_root and runtime_root not in sys.path:\n"
        "    sys.path.insert(0, runtime_root)\n"
        "from tatai import paths\nfrom tatai.core.orchestration import effectiveness\n"
        "data_dir = data_dir or pathlib.Path(paths.DATA_DIR)\n"
        "report = effectiveness.build_effectiveness_report(data_dir=data_dir)\n"
        "grade = report.get('overall_grade')\n"
        "if grade in ('yellow', 'red'):\n"
        "    print(effectiveness.render_chinese_summary(report))\n"
        "    raise SystemExit(2)\n"
        "print(f\"编队实效体检正常：grade={grade} runs={(report.get('current') or {}).get('run_count', 0)}\")\n"
        "raise SystemExit(0)\n"
    )
    return {
        "name": WEEKLY_SCHEDULE_NAME, "enabled": True, "schedule_kind": "cron",
        "cron_expr": WEEKLY_SCHEDULE_CRON, "target_kind": "script_check",
        "target_config": {"script_type": "python", "condition": "exit_nonzero", "timeout_seconds": 60},
        "script_content": script, "notify_policy": "on_trigger",
    }
