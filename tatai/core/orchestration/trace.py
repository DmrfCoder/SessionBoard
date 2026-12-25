"""Read-only node-level waterfall trace builder for orchestration runs."""
from __future__ import annotations

from typing import Any, Dict, List, Tuple

from . import context_store


_MAX_RUNS_CAP = 100
_SUMMARY_PREVIEW_LIMIT = 240
_HANDOFF_LIST_LIMIT = 50


def _to_float(value: Any, default: float = 0.0) -> float:
    if isinstance(value, bool) or value is None:
        return default
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    return parsed if parsed == parsed else default


def _to_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool) or value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _clip_summary(text: Any) -> str:
    raw = str(text or "").strip()
    if not raw:
        return ""
    if len(raw) <= _SUMMARY_PREVIEW_LIMIT:
        return raw
    return raw[: _SUMMARY_PREVIEW_LIMIT - 3] + "..."


def _cache_ratio(cached_tokens: int, input_tokens: int) -> float:
    if input_tokens <= 0 or cached_tokens <= 0:
        return 0.0
    total = input_tokens + cached_tokens if cached_tokens > input_tokens else input_tokens
    return round(cached_tokens / total, 4)


def _extract_telemetry(node) -> Dict[str, Any]:
    tele: Dict[str, Any] = {}
    if node.receipt is not None and isinstance(node.receipt.outputs, dict):
        raw_tele = node.receipt.outputs.get("_telemetry")
        if isinstance(raw_tele, dict):
            tele = raw_tele

    started_at = _to_float(node.started_at, 0.0)
    if started_at <= 0.0:
        started_at = _to_float(tele.get("started_at"), 0.0)

    finished_at = _to_float(node.finished_at, 0.0)
    if finished_at <= 0.0:
        finished_at = _to_float(tele.get("finished_at"), 0.0)

    duration_ms = max(0, _to_int(node.duration_ms, 0))
    if duration_ms <= 0:
        duration_ms = max(0, _to_int(tele.get("duration_ms"), 0))

    if duration_ms <= 0 and started_at > 0.0 and finished_at >= started_at:
        duration_ms = int(round((finished_at - started_at) * 1000.0))
    elif finished_at <= 0.0 and started_at > 0.0 and duration_ms > 0:
        finished_at = started_at + (duration_ms / 1000.0)
    elif started_at <= 0.0 and finished_at > 0.0 and duration_ms > 0:
        started_at = max(0.0, finished_at - (duration_ms / 1000.0))

    input_tokens = max(0, _to_int(node.input_tokens, 0))
    if input_tokens <= 0:
        input_tokens = max(0, _to_int(tele.get("input_tokens"), 0))

    cached_input_tokens = max(0, _to_int(node.cached_input_tokens, 0))
    if cached_input_tokens <= 0:
        cached_input_tokens = max(0, _to_int(tele.get("cached_input_tokens"), 0))

    if cached_input_tokens > input_tokens:
        input_tokens += cached_input_tokens

    output_tokens = max(0, _to_int(node.output_tokens, 0))
    if output_tokens <= 0:
        output_tokens = max(0, _to_int(tele.get("output_tokens"), 0))

    model = str(node.model or "") or str(tele.get("model") or "")
    host = str(node.host or "") or str(tele.get("host") or "")
    attempt = max(1, _to_int(node.attempt, 1))
    if attempt <= 1 and tele.get("attempt") is not None:
        attempt = max(1, _to_int(tele.get("attempt"), 1))
    rotation_reason = str(node.rotation_reason or "") or str(tele.get("rotation_reason") or "")
    handoff_id = str(node.handoff_id or "") or str(tele.get("handoff_id") or "")
    control_channel = str(getattr(node, "control_channel", "") or "") or str(tele.get("control_channel") or "")

    return {
        "started_at": started_at,
        "finished_at": finished_at,
        "duration_ms": duration_ms,
        "input_tokens": input_tokens,
        "cached_input_tokens": cached_input_tokens,
        "output_tokens": output_tokens,
        "model": model,
        "host": host,
        "attempt": attempt,
        "rotation_reason": rotation_reason,
        "handoff_id": handoff_id,
        "control_channel": control_channel,
    }


def _compute_parallel_peak(spans: List[Dict[str, Any]]) -> int:
    if not spans:
        return 0
    events: List[Tuple[int, int]] = []
    for span in spans:
        start_ms = span["offset_ms"]
        dur_ms = span["duration_ms"]
        if dur_ms > 0:
            events.append((start_ms, 1))
            events.append((start_ms + dur_ms, -1))
    if not events:
        return 1
    # Process end (-1) before start (+1) at the same timestamp so back-to-back spans do not overlap.
    events.sort(key=lambda item: (item[0], item[1]))
    active = 0
    peak = 0
    for _, delta in events:
        active += delta
        if active > peak:
            peak = active
    return max(1, peak)


def _build_run_trace(run, nodes) -> Dict[str, Any]:
    prepared = []
    for idx, node in enumerate(nodes):
        tele = _extract_telemetry(node)
        created = _to_float(node.created_at, 0.0)
        sort_start = tele["started_at"] if tele["started_at"] > 0.0 else created
        prepared.append((sort_start, created, idx, node, tele))

    prepared.sort(key=lambda item: (item[0], item[1], item[2]))

    timed_starts = [item[4]["started_at"] for item in prepared if item[4]["started_at"] > 0.0]
    timed_ends = [item[4]["finished_at"] for item in prepared if item[4]["finished_at"] > 0.0]
    run_created = _to_float(run.created_at, 0.0)
    run_updated = _to_float(run.updated_at, 0.0)
    run_start = min(timed_starts) if timed_starts else run_created

    spans: List[Dict[str, Any]] = []
    attempt_reworks = 0
    alert_verdicts = 0
    total_input = 0
    total_cached = 0
    total_output = 0
    control_channels = {"desktop_mcp": 0, "cli_mcp": 0, "legacy_tags": 0, "none": 0}

    for _, _, _, node, tele in prepared:
        started_at = tele["started_at"]
        finished_at = tele["finished_at"]
        duration_ms = tele["duration_ms"]
        offset_ms = max(0, int(round((started_at - run_start) * 1000.0))) if (started_at > 0.0 and run_start > 0.0) else 0
        in_tok = tele["input_tokens"]
        cached_tok = tele["cached_input_tokens"]
        out_tok = tele["output_tokens"]
        verdict = str(node.receipt.verdict or "") if node.receipt is not None else ""
        summary_src = (node.receipt.summary if node.receipt is not None and node.receipt.summary else node.error)
        channel = tele["control_channel"]

        total_input += in_tok
        total_cached += cached_tok
        total_output += out_tok
        attempt_reworks += max(0, tele["attempt"] - 1)
        if verdict.upper() in ("ALERT", "REVISE"):
            alert_verdicts += 1
        control_channels[channel if channel in control_channels else "none"] += 1

        spans.append({
            "node_id": node.node_id,
            "role_id": node.role_id,
            "task_kind": node.task_kind.value,
            "status": node.status.value,
            "side_effect_class": node.side_effect_class.value,
            "session_mode": node.session_mode,
            "deps": list(node.deps),
            "started_at": started_at,
            "finished_at": finished_at,
            "offset_ms": offset_ms,
            "duration_ms": duration_ms,
            "input_tokens": in_tok,
            "cached_input_tokens": cached_tok,
            "output_tokens": out_tok,
            "cache_hit_ratio": _cache_ratio(cached_tok, in_tok),
            "model": tele["model"],
            "host": tele["host"],
            "attempt": tele["attempt"],
            "rotation_reason": tele["rotation_reason"],
            "handoff_id": tele["handoff_id"],
            "control_channel": channel,
            "verdict": verdict,
            "summary": _clip_summary(summary_src),
        })

    if timed_starts and timed_ends and max(timed_ends) >= run_start:
        total_duration_ms = int(round((max(timed_ends) - run_start) * 1000.0))
    elif spans and any(s["duration_ms"] > 0 for s in spans):
        total_duration_ms = max(s["offset_ms"] + s["duration_ms"] for s in spans)
    elif run_updated > run_created > 0.0:
        total_duration_ms = int(round((run_updated - run_created) * 1000.0))
    else:
        total_duration_ms = 0

    summary = {
        "node_count": len(spans),
        "rework_count": max(attempt_reworks, alert_verdicts),
        "total_input_tokens": total_input,
        "total_cached_input_tokens": total_cached,
        "total_output_tokens": total_output,
        "cache_hit_ratio": _cache_ratio(total_cached, total_input),
        "parallel_peak": _compute_parallel_peak(spans),
        "control_channels": control_channels,
    }

    return {
        "run_id": run.run_id,
        "status": run.status.value,
        "delivery_state": run.delivery_state.value,
        "coordinator_role": run.coordinator_role,
        "created_at": run_created,
        "updated_at": run_updated,
        "total_duration_ms": total_duration_ms,
        "summary": summary,
        "spans": spans,
    }


def _compact_handoff(entry: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "handoff_id": str(entry.get("handoff_id") or ""),
        "run_id": str(entry.get("run_id") or ""),
        "from_role": str(entry.get("from_role") or ""),
        "to_role": str(entry.get("to_role") or ""),
        "summary": _clip_summary(entry.get("summary") or ""),
        "created_at": _to_float(entry.get("created_at"), 0.0),
    }


def build_session_trace(store, root_session_id: str, *, max_runs: int = 10) -> Dict[str, Any]:
    sid = context_store._require_session_id(root_session_id)
    if not isinstance(max_runs, int) or isinstance(max_runs, bool) or max_runs < 1:
        raise ValueError("max_runs must be a positive integer")
    limit = min(max_runs, _MAX_RUNS_CAP)

    with store._lock:
        rows = store._db.execute(
            "SELECT run_id FROM orch_runs WHERE root_session_id=? ORDER BY created_at DESC LIMIT ?",
            (sid, limit),
        ).fetchall()

    runs: List[Dict[str, Any]] = []
    for row in rows:
        run = store.get_run(row["run_id"])
        if run is None:
            continue
        nodes = store.list_nodes(run.run_id)
        runs.append(_build_run_trace(run, nodes))

    raw_bb = context_store.get_blackboard(store, sid)
    blackboard = {
        "version": int(raw_bb.get("version") or 0),
        "updated_by": str(raw_bb.get("updated_by") or ""),
        "updated_at": _to_float(raw_bb.get("updated_at"), 0.0),
        "fields": {key: list(raw_bb.get(key, [])) for key in context_store.BLACKBOARD_KEYS},
    }

    handoff_res = context_store.read_context(
        store, sid, kind="handoff_list", limit=_HANDOFF_LIST_LIMIT
    )
    handoffs = [_compact_handoff(item) for item in (handoff_res.get("handoffs") or [])]

    return {
        "root_session_id": sid,
        "runs": runs,
        "blackboard": blackboard,
        "handoffs": handoffs,
    }


def get_session_handoff(store, root_session_id: str, handoff_id: str) -> Dict[str, Any]:
    pack = context_store.read_handoff_pack(store, root_session_id, handoff_id)
    return {
        "handoff_id": str(pack.get("handoff_id") or ""),
        "root_session_id": str(pack.get("root_session_id") or ""),
        "run_id": str(pack.get("run_id") or ""),
        "from_role": str(pack.get("from_role") or ""),
        "to_role": str(pack.get("to_role") or ""),
        "ledger_seq": _to_int(pack.get("ledger_seq"), 0),
        "brief": str(pack.get("brief") or ""),
        "summary": str(pack.get("summary") or ""),
        "changed_files": list(pack.get("changed_files") or []),
        "verified_facts": list(pack.get("verified_facts") or []),
        "excluded_paths": list(pack.get("excluded_paths") or []),
        "open_questions": list(pack.get("open_questions") or []),
        "created_at": _to_float(pack.get("created_at"), 0.0),
    }
