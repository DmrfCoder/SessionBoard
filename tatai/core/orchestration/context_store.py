"""Session-scoped structured blackboard, lossless handoff packs, and on-demand context lookup."""
from __future__ import annotations

import json
import os
from pathlib import Path
import time
from typing import Any, Dict, Iterable, List
import uuid


BLACKBOARD_KEYS = (
    "goals",
    "constraints",
    "contracts",
    "excluded_paths",
    "open_risks",
    "decisions",
)

_BLACKBOARD_LABELS = {
    "goals": "目标",
    "constraints": "约束",
    "contracts": "契约",
    "excluded_paths": "已排除路径",
    "open_risks": "未决风险",
    "decisions": "已确认决策",
}


def _require_session_id(root_session_id: str) -> str:
    if not isinstance(root_session_id, str) or not root_session_id.strip():
        raise ValueError("root_session_id must be a non-empty string")
    cleaned = root_session_id.strip()
    if "/" in cleaned or "\\" in cleaned or cleaned in (".", "..") or ".." in cleaned:
        raise ValueError("invalid root_session_id")
    return cleaned


def _normalize_items(value: Any, *, field_name: str) -> List[str]:
    if isinstance(value, str):
        stripped = value.strip()
        return [stripped] if stripped else []
    if not isinstance(value, (list, tuple)):
        raise ValueError(field_name + " must be a list of strings")
    result: List[str] = []
    seen = set()
    for item in value:
        if not isinstance(item, str):
            raise ValueError(field_name + " entries must be strings")
        cleaned = item.strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            result.append(cleaned)
    return result


def _empty_payload() -> Dict[str, List[str]]:
    return {key: [] for key in BLACKBOARD_KEYS}


def _decode_payload(raw_json: str) -> Dict[str, List[str]]:
    parsed = json.loads(raw_json) if raw_json else {}
    if not isinstance(parsed, dict):
        return _empty_payload()
    payload = _empty_payload()
    for key in BLACKBOARD_KEYS:
        val = parsed.get(key)
        if isinstance(val, list):
            payload[key] = [str(item) for item in val if isinstance(item, str) and item.strip()]
    return payload


def _build_blackboard_dict(root_session_id: str, version: int, payload: Dict[str, List[str]],
                           updated_by: str, updated_at: float) -> Dict[str, Any]:
    result: Dict[str, Any] = {
        "root_session_id": root_session_id,
        "version": int(version),
        "updated_by": updated_by,
        "updated_at": float(updated_at),
    }
    for key in BLACKBOARD_KEYS:
        result[key] = list(payload.get(key, []))
    return result


def get_blackboard(store, root_session_id: str) -> Dict[str, Any]:
    sid = _require_session_id(root_session_id)
    with store._lock:
        row = store._db.execute(
            "SELECT root_session_id, version, payload_json, updated_by, updated_at "
            "FROM orch_blackboard WHERE root_session_id=?",
            (sid,),
        ).fetchone()
    if row is None:
        return _build_blackboard_dict(sid, 0, _empty_payload(), "", 0.0)
    payload = _decode_payload(row["payload_json"])
    return _build_blackboard_dict(
        sid, row["version"], payload, row["updated_by"], row["updated_at"]
    )


def update_blackboard(store, root_session_id: str, patch: Dict[str, Any], *,
                      updated_by: str = "") -> Dict[str, Any]:
    sid = _require_session_id(root_session_id)
    if not isinstance(patch, dict):
        raise ValueError("patch must be a dict")
    unknown = [key for key in patch if key not in BLACKBOARD_KEYS]
    if unknown:
        raise ValueError("unknown blackboard key: " + ", ".join(str(k) for k in unknown))
    normalized = {key: _normalize_items(val, field_name=key) for key, val in patch.items()}
    now = time.time()
    actor = str(updated_by or "")
    with store.transaction():
        row = store._db.execute(
            "SELECT version, payload_json FROM orch_blackboard WHERE root_session_id=?",
            (sid,),
        ).fetchone()
        if row is None:
            version = 1
            payload = _empty_payload()
        else:
            version = int(row["version"]) + 1
            payload = _decode_payload(row["payload_json"])
        for key, items in normalized.items():
            payload[key] = items
        encoded = json.dumps(payload, ensure_ascii=False)
        store._db.execute(
            "INSERT INTO orch_blackboard(root_session_id, version, payload_json, updated_by, updated_at) "
            "VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(root_session_id) DO UPDATE SET "
            "version=excluded.version, payload_json=excluded.payload_json, "
            "updated_by=excluded.updated_by, updated_at=excluded.updated_at",
            (sid, version, encoded, actor, now),
        )
    return _build_blackboard_dict(sid, version, payload, actor, now)


def _merge_items(existing: List[str], additions: List[str]) -> List[str]:
    merged = list(existing)
    seen = set(merged)
    for item in additions:
        if item and item not in seen:
            seen.add(item)
            merged.append(item)
    return merged


def sync_spec_to_blackboard(store, root_session_id: str, spec: Dict[str, Any], *,
                            updated_by: str = "") -> Dict[str, Any]:
    """Replace declared implementation fields while preserving general session context."""
    if not isinstance(spec, dict) or not spec:
        return get_blackboard(store, root_session_id)
    current = get_blackboard(store, root_session_id)
    patch: Dict[str, List[str]] = {}
    essence = str(spec.get("essence") or "").strip()
    if essence:
        goals = _merge_items(current.get("goals", []), [essence])
        if goals != current.get("goals", []):
            patch["goals"] = goals
    contracts_add: List[str] = []
    for raw in spec.get("invariants") or ():
        if isinstance(raw, str) and raw.strip():
            contracts_add.append(raw.strip())
    for raw in spec.get("file_boundaries") or ():
        if isinstance(raw, str) and raw.strip():
            contracts_add.append("boundary: " + raw.strip())
    old_contracts = current.get("contracts", [])
    contracts = [item for item in old_contracts if not item.startswith("boundary:")] if "file_boundaries" in spec else old_contracts
    contracts = _merge_items(contracts, contracts_add)
    if contracts != old_contracts:
        patch["contracts"] = contracts
    constraints_add = [
        "verify: " + raw.strip()
        for raw in (spec.get("verify_commands") or ())
        if isinstance(raw, str) and raw.strip()
    ]
    old_constraints = current.get("constraints", [])
    constraints = [item for item in old_constraints if not item.startswith("verify:")] if "verify_commands" in spec else old_constraints
    constraints = _merge_items(constraints, constraints_add)
    if constraints != old_constraints:
        patch["constraints"] = constraints
    if not patch:
        return current
    return update_blackboard(store, root_session_id, patch, updated_by=updated_by)


def clear_blackboard_contract(store, root_session_id: str, *, updated_by: str = "") -> Dict[str, Any]:
    """Discard completed implementation fields without removing session context."""
    current = get_blackboard(store, root_session_id)
    patch = {}
    for key, prefix in (("contracts", "boundary:"), ("constraints", "verify:")):
        original = current.get(key, [])
        retained = [item for item in original if not item.startswith(prefix)]
        if retained != original:
            patch[key] = retained
    if not patch:
        return current
    return update_blackboard(store, root_session_id, patch, updated_by=updated_by)


def _read_published_spec(store, sid: str, run_id: str = "", *,
                         active_only: bool = False, min_updated_at: float = 0.0) -> Dict[str, Any]:
    if run_id:
        run = store.get_run(run_id)
        if run is None:
            raise KeyError(run_id)
        if run.root_session_id != sid:
            raise PermissionError("run belongs to another session")
        return {"kind": "spec", "run_id": run.run_id, "spec": dict(run.spec or {})}
    query = "SELECT run_id, spec_json FROM orch_runs WHERE root_session_id=? "
    parameters = [sid]
    if active_only:
        query += "AND status NOT IN ('completed', 'canceled', 'failed') "
    if min_updated_at > 0:
        query += "AND updated_at >= ? "
        parameters.append(min_updated_at)
    with store._lock:
        rows = store._db.execute(
            query + "ORDER BY updated_at DESC, created_at DESC LIMIT 20", parameters,
        ).fetchall()
    for row in rows:
        try:
            parsed = json.loads(row["spec_json"] or "{}")
        except ValueError:
            parsed = {}
        if isinstance(parsed, dict) and parsed:
            return {"kind": "spec", "run_id": row["run_id"], "spec": parsed}
    return {"kind": "spec", "run_id": "", "spec": {}}


def read_published_spec(store, root_session_id: str, run_id: str = "", *,
                        active_only: bool = False, min_updated_at: float = 0.0) -> Dict[str, Any]:
    """Read the published spec using the same session isolation as context lookup."""
    return _read_published_spec(store, _require_session_id(root_session_id), str(run_id or ""),
                                active_only=active_only, min_updated_at=min_updated_at)


def extract_blackboard_contract(blackboard: Dict[str, Any] | None) -> Dict[str, List[str]]:
    contract: Dict[str, List[str]] = {"file_boundaries": [], "verify_commands": []}
    if not isinstance(blackboard, dict):
        return contract
    for source, prefix, target in (("contracts", "boundary:", "file_boundaries"),
                                    ("constraints", "verify:", "verify_commands")):
        items = blackboard.get(source)
        if not isinstance(items, (list, tuple)):
            continue
        for item in items:
            if isinstance(item, str) and item.strip().startswith(prefix):
                value = item.strip()[len(prefix):].strip()
                if value and value not in contract[target]:
                    contract[target].append(value)
    return contract


def format_blackboard_prompt(blackboard: Dict[str, Any]) -> str:
    if not isinstance(blackboard, dict):
        return ""
    lines: List[str] = []
    for key in BLACKBOARD_KEYS:
        items = blackboard.get(key)
        if not isinstance(items, (list, tuple)):
            continue
        cleaned = [str(item).strip() for item in items if isinstance(item, str) and item.strip()]
        if cleaned:
            lines.append("- " + _BLACKBOARD_LABELS[key] + ": " + "；".join(cleaned))
    if not lines:
        return ""
    version = blackboard.get("version", 0)
    header = ("[共享白板 v" + str(version) + "]") if isinstance(version, int) and version > 0 else "[共享白板]"
    return header + "\n" + "\n".join(lines)


def _compact_summary(brief: str, raw_reply: str) -> str:
    source = (brief or "").strip() or (raw_reply or "").strip()
    if not source:
        return ""
    first_line = source.splitlines()[0].strip()
    if len(first_line) <= 240:
        return first_line
    return first_line[:237] + "..."


def _atomic_write_json(target_path: Path, payload: Dict[str, Any]) -> None:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_name = ".tmp-" + target_path.name + "-" + uuid.uuid4().hex[:8]
    tmp_path = target_path.parent / tmp_name
    encoded = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
    fd = os.open(str(tmp_path), os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(encoded)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(str(tmp_path), 0o600)
        os.replace(str(tmp_path), str(target_path))
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def write_handoff_pack(
    store,
    root_session_id: str,
    *,
    artifacts_root,
    run_id: str = "",
    from_role: str = "",
    to_role: str = "",
    brief: str = "",
    raw_reply: str = "",
    spec_text: str = "",
    changed_files: Iterable[str] = (),
    verified_facts: Iterable[str] = (),
    excluded_paths: Iterable[str] = (),
    open_questions: Iterable[str] = (),
    from_worker_session_id: str = "",
    ledger_seq: int = 0,
) -> Dict[str, Any]:
    sid = _require_session_id(root_session_id)
    if not artifacts_root:
        raise ValueError("artifacts_root is required")
    handoff_id = "ho_" + uuid.uuid4().hex[:16]
    created_at = time.time()
    changed_list = _normalize_items(list(changed_files or ()), field_name="changed_files")
    facts_list = _normalize_items(list(verified_facts or ()), field_name="verified_facts")
    excluded_list = _normalize_items(list(excluded_paths or ()), field_name="excluded_paths")
    questions_list = _normalize_items(list(open_questions or ()), field_name="open_questions")
    summary = _compact_summary(str(brief or ""), str(raw_reply or ""))
    target_path = Path(os.fspath(artifacts_root)).resolve() / sid / "handoffs" / (handoff_id + ".json")
    pack = {
        "handoff_id": handoff_id,
        "root_session_id": sid,
        "run_id": str(run_id or ""),
        "from_role": str(from_role or ""),
        "to_role": str(to_role or ""),
        "from_worker_session_id": str(from_worker_session_id or ""),
        "ledger_seq": int(ledger_seq or 0),
        "brief": str(brief or ""),
        "raw_reply": str(raw_reply or ""),
        "spec_text": str(spec_text or ""),
        "changed_files": changed_list,
        "verified_facts": facts_list,
        "excluded_paths": excluded_list,
        "open_questions": questions_list,
        "summary": summary,
        "created_at": created_at,
    }
    _atomic_write_json(target_path, pack)
    with store.transaction():
        store._db.execute(
            "INSERT INTO orch_handoffs(handoff_id, root_session_id, run_id, from_role, to_role, "
            "artifact_path, summary, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                handoff_id,
                sid,
                str(run_id or ""),
                str(from_role or ""),
                str(to_role or ""),
                str(target_path),
                summary,
                created_at,
            ),
        )
    return {
        "handoff_id": handoff_id,
        "artifact_path": str(target_path),
        "summary": summary,
        "changed_files": changed_list,
    }


def read_handoff_pack(store, root_session_id: str, handoff_id: str) -> Dict[str, Any]:
    sid = _require_session_id(root_session_id)
    if not isinstance(handoff_id, str) or not handoff_id.strip():
        raise ValueError("handoff_id must be a non-empty string")
    with store._lock:
        row = store._db.execute(
            "SELECT handoff_id, root_session_id, artifact_path FROM orch_handoffs WHERE handoff_id=?",
            (handoff_id.strip(),),
        ).fetchone()
    if row is None:
        raise KeyError(handoff_id)
    if row["root_session_id"] != sid:
        raise PermissionError("handoff belongs to another session")
    artifact_path = Path(row["artifact_path"])
    if not artifact_path.is_file():
        raise FileNotFoundError(str(artifact_path))
    data = json.loads(artifact_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("root_session_id") != sid:
        raise PermissionError("handoff artifact session mismatch")
    return data


def _read_handoff_list(store, sid: str, run_id: str, limit: int) -> Dict[str, Any]:
    with store._lock:
        if run_id:
            rows = store._db.execute(
                "SELECT handoff_id, root_session_id, run_id, from_role, to_role, "
                "artifact_path, summary, created_at FROM orch_handoffs "
                "WHERE root_session_id=? AND run_id=? ORDER BY created_at DESC LIMIT ?",
                (sid, run_id, limit),
            ).fetchall()
        else:
            rows = store._db.execute(
                "SELECT handoff_id, root_session_id, run_id, from_role, to_role, "
                "artifact_path, summary, created_at FROM orch_handoffs "
                "WHERE root_session_id=? ORDER BY created_at DESC LIMIT ?",
                (sid, limit),
            ).fetchall()
    return {"kind": "handoff_list", "handoffs": [dict(row) for row in rows]}


def _read_node_receipt(store, sid: str, node_id: str, run_id: str, limit: int) -> Dict[str, Any]:
    if node_id:
        node = store.get_node(node_id)
        if node is None:
            raise KeyError(node_id)
        run = store.get_run(node.run_id)
        if run is None or run.root_session_id != sid:
            raise PermissionError("node belongs to another session")
        if run_id and node.run_id != run_id:
            raise PermissionError("node belongs to another run")
        return {
            "kind": "node_receipt",
            "node": node.to_dict(),
            "receipt": node.receipt.to_dict() if node.receipt else None,
        }
    if run_id:
        run = store.get_run(run_id)
        if run is None:
            raise KeyError(run_id)
        if run.root_session_id != sid:
            raise PermissionError("run belongs to another session")
        nodes = store.list_nodes(run_id)[:limit]
        return {
            "kind": "node_receipt",
            "run_id": run_id,
            "nodes": [item.to_dict() for item in nodes],
        }
    raise ValueError("node_id or run_id is required for node_receipt")


def read_context(
    store,
    root_session_id: str,
    *,
    kind: str,
    handoff_id: str = "",
    node_id: str = "",
    run_id: str = "",
    limit: int = 20,
) -> Dict[str, Any]:
    sid = _require_session_id(root_session_id)
    if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
        raise ValueError("limit must be a positive integer")
    capped = min(limit, 200)
    if kind == "blackboard":
        return {"kind": "blackboard", "blackboard": get_blackboard(store, sid)}
    if kind == "spec":
        return _read_published_spec(store, sid, str(run_id or ""))
    if kind == "handoff":
        return {"kind": "handoff", "handoff": read_handoff_pack(store, sid, handoff_id)}
    if kind == "handoff_list":
        return _read_handoff_list(store, sid, str(run_id or ""), capped)
    if kind == "node_receipt":
        return _read_node_receipt(store, sid, str(node_id or ""), str(run_id or ""), capped)
    raise ValueError("unsupported context kind: " + str(kind))
