#!/usr/bin/env python3
"""Golden benchmark suite and regression gate for Tower multi-agent orchestration.

Usage:
    python3 -B scripts/eval_team_golden.py --mode mock [--sample all|core] [--baseline <json>] [--save-baseline <json>] [--record-latest] [--data-dir <dir>] [--out <json>] [--category <cat>]
    python3 -B scripts/eval_team_golden.py --mode live --base-url <url> [--sample all|core] [--out <json>]
"""
from __future__ import annotations

import argparse
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Callable
import urllib.error
import urllib.request

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = Path(__file__).resolve().parent
for _p in (str(REPO_ROOT), str(SCRIPTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import eval_team_health as health
from tatai.core.orchestration import control_mcp, cow_worktree, policy, state_machine
from tatai.core.orchestration.contracts import (
    ControlIntent,
    ControlIntentKind,
    DeliveryState,
    NodeStatus,
    RecoveryAction,
    ReviewPolicyTier,
    RunRecord,
    RunStatus,
    SideEffectClass,
    StepReceipt,
    TaskKind,
    TaskNode,
)
from tatai.core.orchestration.store import OrchestrationStore

DEFAULT_FIXTURES_PATH = REPO_ROOT / "tests" / "fixtures" / "golden_team_tasks.json"
SAMPLE_MODES = ("all", "core")
# Deterministic 5-task core subset covering all 5 core capabilities:
# G03: concurrent CoW write & 3-way integration (parallel_cow_write)
# G06: DAG parallel dependency streaming (dag_streaming)
# G10: cross-task context isolation & rotation (context_isolation)
# G11: incremental structured blackboard/delta sync & compaction reinject (context_isolation)
# G14: high-risk sync-blocking review gate (quality_gate)
CORE_SAMPLE_TASK_IDS = ("G03", "G06", "G10", "G11", "G14")
LATEST_BASELINE_REL_PATH = Path("orchestration_baselines") / "golden_latest.json"
REQUIRED_TASK_FIELDS = (
    "id",
    "title",
    "category",
    "expected_behavior",
    "assertions",
    "baseline_metrics",
)


def _estimate_tokens(*payloads: Any) -> int:
    total_chars = 0
    for item in payloads:
        if isinstance(item, str):
            total_chars += len(item)
        else:
            total_chars += len(json.dumps(item, ensure_ascii=False, default=str))
    return max(1, total_chars // 4)


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(float(v) for v in values)
    if len(ordered) == 1:
        return round(ordered[0], 3)
    rank = (pct / 100.0) * (len(ordered) - 1)
    low = int(math.floor(rank))
    high = int(math.ceil(rank))
    if low == high:
        return round(ordered[low], 3)
    weight = rank - low
    return round(ordered[low] + (ordered[high] - ordered[low]) * weight, 3)


def _init_temp_git_repo(root: Path, initial_files: dict[str, str]) -> Path:
    repo = root / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_OPTIONAL_LOCKS"] = "0"

    def _run(*args: str) -> None:
        subprocess.run(
            ["git", *args],
            cwd=str(repo),
            env=env,
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

    _run("init")
    _run("config", "user.name", "Tower Golden")
    _run("config", "user.email", "golden@localhost")
    for rel, content in initial_files.items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    _run("add", "-A")
    _run("commit", "-m", "initial")
    return repo


def _check(checks: list[dict[str, Any]], name: str, passed: bool, detail: str = "") -> None:
    checks.append({"name": name, "passed": bool(passed), "detail": str(detail)})


def _run_streaming_dag(
    store: OrchestrationStore,
    run_id: str,
    runner: Callable[[TaskNode], tuple[NodeStatus, StepReceipt, str]],
) -> None:
    """Execute a DAG with node-level streaming dispatch.

    Uses ``dag_executor.execute_dag`` when available (merged from Slice B),
    and otherwise drives ``state_machine`` with ThreadPoolExecutor + FIRST_COMPLETED.
    """
    try:
        from tatai.core.orchestration import dag_executor  # type: ignore[attr-defined]
    except ImportError:
        dag_executor = None

    if dag_executor is not None and hasattr(dag_executor, "execute_dag"):
        def _adapted(node: TaskNode, _work_dir: str) -> StepReceipt:
            status, receipt, error = runner(node)
            receipt.status = status
            if error:
                receipt.meta = dict(receipt.meta, error=error)
            return receipt

        dag_executor.execute_dag(store, run_id, worker_fn=_adapted)
        return

    terminal = {NodeStatus.COMPLETED, NodeStatus.FAILED, NodeStatus.CANCELED}

    def _prune_failed_dependents() -> None:
        changed = True
        while changed:
            changed = False
            nodes = store.list_nodes(run_id)
            bad = {n.node_id for n in nodes if n.status in {NodeStatus.FAILED, NodeStatus.CANCELED}}
            for node in nodes:
                if node.status == NodeStatus.PENDING and any(dep in bad for dep in node.deps):
                    store.update_node(
                        node.node_id,
                        status=NodeStatus.CANCELED,
                        error="upstream_failed",
                    )
                    changed = True

    with ThreadPoolExecutor(max_workers=4) as pool:
        inflight: dict[Any, TaskNode] = {}
        while True:
            _prune_failed_dependents()
            ready = state_machine.select_ready_nodes(store, run_id)
            for node in ready:
                if node.node_id in {n.node_id for n in inflight.values()}:
                    continue
                store.update_node(node.node_id, status=NodeStatus.RUNNING)
                fut = pool.submit(runner, node)
                inflight[fut] = node
            if not inflight:
                break
            done, _ = wait(inflight.keys(), return_when=FIRST_COMPLETED)
            for fut in done:
                node = inflight.pop(fut)
                status, receipt, error = fut.result()
                state_machine.apply_control_intent(
                    store,
                    run_id,
                    ControlIntent(
                        kind=ControlIntentKind.SUBMIT_RESULT,
                        run_id=run_id,
                        node_id=node.node_id,
                        role_id=node.role_id,
                        payload={
                            "node_id": node.node_id,
                            "status": status.value,
                            "receipt": receipt.to_dict(),
                            "error": error,
                        },
                    ),
                )
            _prune_failed_dependents()
            if all(n.status in terminal for n in store.list_nodes(run_id)):
                break
        state_machine.advance_run(store, run_id)


# ---------------------------------------------------------------------------
# 15 Real Orchestration Kernel Scenarios
# ---------------------------------------------------------------------------


def _scenario_g01() -> dict[str, Any]:
    checks: list[dict[str, Any]] = []
    changed = ["docs/guide.md", "tests/test_sample.py"]
    route = policy.classify_entry_route("修正文档拼写并补一条测试", changed_files=changed)
    tier = policy.classify_review_tier(changed)
    gate = policy.delivery_gate(tier, verification_passed=True)

    store = OrchestrationStore(":memory:")
    try:
        run = store.create_run(RunRecord(run_id="run-g01", root_session_id="sess-g01", coordinator_role="2-2"))
        node = TaskNode(
            node_id="n1",
            task_kind=TaskKind.CODE,
            side_effect_class=SideEffectClass.LOCAL_ISOLATED_WRITE,
            role_id="1-2",
            scope=changed,
            review_tier=ReviewPolicyTier(tier),
        )
        state_machine.apply_control_intent(
            store, run.run_id,
            ControlIntent(kind=ControlIntentKind.DISPATCH, run_id=run.run_id, payload={"nodes": [node.to_dict()]}),
        )
        state_machine.apply_control_intent(
            store, run.run_id,
            ControlIntent(
                kind=ControlIntentKind.SUBMIT_RESULT,
                run_id=run.run_id,
                node_id="n1",
                payload={"status": NodeStatus.COMPLETED.value, "receipt": StepReceipt(node_id="n1", summary="ok").to_dict()},
            ),
        )
        outcome = state_machine.advance_run(store, run.run_id, review_tier=tier)
        can_merge, _ = state_machine.can_auto_merge_or_deploy(store.get_run(run.run_id))
    finally:
        store.close()

    _check(checks, "entry_route == fast_track", route["route"] == "fast_track", str(route))
    _check(checks, "review_tier == fast_path_exempt", tier == "fast_path_exempt", tier)
    _check(checks, "delivery_state == verified_deliverable",
           outcome.delivery_state == DeliveryState.VERIFIED_DELIVERABLE and gate["can_auto_merge"],
           f"{outcome.delivery_state.value}/{gate}")
    _check(checks, "can_auto_merge_or_deploy is True", can_merge is True, str(can_merge))
    return {"checks": checks, "rework_count": 0, "defect_escaped": False,
            "scarce_tokens": _estimate_tokens(route, gate, outcome.to_dict())}


def _scenario_g02() -> dict[str, Any]:
    checks: list[dict[str, Any]] = []
    route = policy.classify_entry_route("更新本地说明文件", explicit_role_id="1-2")
    valid, mcp_res = control_mcp.validate_tool_call(
        "tower_submit_result",
        {"status": "ok", "summary": "Updated README", "verification": {"command": "make test-py", "exit_code": 0, "passed_count": 2, "failed_count": 0}},
        is_team_session=True,
        is_coordinator=False,
    )
    store = OrchestrationStore(":memory:")
    try:
        run = store.create_run(RunRecord(run_id="run-g02", root_session_id="sess-g02", coordinator_role="2-2"))
        node = TaskNode(node_id="n1", task_kind=TaskKind.RESEARCH, role_id="1-2")
        state_machine.apply_control_intent(
            store, run.run_id,
            ControlIntent(kind=ControlIntentKind.DISPATCH, run_id=run.run_id, payload={"nodes": [node.to_dict()]}),
        )
        state_machine.apply_control_intent(
            store, run.run_id,
            ControlIntent(
                kind=ControlIntentKind.SUBMIT_RESULT,
                run_id=run.run_id,
                node_id="n1",
                payload={"status": NodeStatus.COMPLETED.value, "receipt": StepReceipt(node_id="n1", summary="Updated README").to_dict()},
            ),
        )
        outcome = state_machine.advance_run(store, run.run_id)
    finally:
        store.close()

    _check(checks, "entry_route == fast_track", route["route"] == "fast_track", str(route))
    _check(checks, "skip_escalation_hop is True", route["skip_escalation_hop"] is True, str(route))
    _check(checks, "mcp_submit_result_valid is True", valid is True and mcp_res.get("ok") is True, str(mcp_res))
    _check(checks, "run_status == completed", outcome.status == RunStatus.COMPLETED, outcome.status.value)
    return {"checks": checks, "rework_count": 0, "defect_escaped": False,
            "scarce_tokens": _estimate_tokens(route, mcp_res, outcome.to_dict())}


def _scenario_g03() -> dict[str, Any]:
    checks: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="tower-golden-g03-") as tmp:
        tmp_path = Path(tmp)
        repo = _init_temp_git_repo(tmp_path, {"src/alpha.py": "a = 1\n", "src/beta.py": "b = 1\n"})
        plan = cow_worktree.plan_write_execution(str(repo), write_count=2)
        baseline = cow_worktree.capture_anonymous_baseline(str(repo))
        slices_root = str(tmp_path / "slices")
        slices = []
        try:
            s1 = cow_worktree.spawn_isolated_slice(baseline, slices_root=slices_root, slice_id="s1")
            s2 = cow_worktree.spawn_isolated_slice(baseline, slices_root=slices_root, slice_id="s2")
            slices = [s1, s2]
            (Path(s1.slice_dir) / "src/alpha.py").write_text("a = 2\n", encoding="utf-8")
            (Path(s2.slice_dir) / "src/beta.py").write_text("b = 2\n", encoding="utf-8")
            r1 = cow_worktree.capture_slice_result(s1)
            r2 = cow_worktree.capture_slice_result(s2)
            outcome = cow_worktree.integrate_slices(baseline, [r1, r2], apply_to_workspace=True)
        finally:
            cow_worktree.cleanup_slices(baseline, slices)

        residual = sum(1 for s in slices if Path(s.slice_dir).exists())
        alpha_ok = (repo / "src/alpha.py").read_text(encoding="utf-8") == "a = 2\n"
        beta_ok = (repo / "src/beta.py").read_text(encoding="utf-8") == "b = 2\n"

    _check(checks, "write_mode == cow_isolated_slices", plan["mode"] == "cow_isolated_slices", str(plan))
    _check(checks, "slice_file_attribution_exact is True",
           r1.changed_files == ["src/alpha.py"] and r2.changed_files == ["src/beta.py"],
           f"r1={r1.changed_files}, r2={r2.changed_files}")
    _check(checks, "integration_ok is True", outcome.ok is True and alpha_ok and beta_ok, str(outcome))
    _check(checks, "merged_files_exact is True", sorted(outcome.merged_files) == ["src/alpha.py", "src/beta.py"],
           str(outcome.merged_files))
    _check(checks, "residual_slices == 0", residual == 0, str(residual))
    return {"checks": checks, "rework_count": 0, "defect_escaped": False,
            "scarce_tokens": _estimate_tokens(plan, r1.changed_files, r2.changed_files, outcome.merged_files)}


def _scenario_g04() -> dict[str, Any]:
    checks: list[dict[str, Any]] = []
    overlap_ok, overlap_err = control_mcp.validate_tool_call(
        "tower_dispatch_tasks",
        {
            "tasks": [
                {"id": "t1", "task_kind": "code", "side_effect_class": "local_isolated_write",
                 "brief": "Edit a", "scope_paths": ["src/mod"]},
                {"id": "t2", "task_kind": "code", "side_effect_class": "local_isolated_write",
                 "brief": "Edit nested", "scope_paths": ["src/mod/sub.py"]},
            ]
        },
        is_team_session=True,
        is_coordinator=True,
    )
    disjoint_ok, disjoint_res = control_mcp.validate_tool_call(
        "tower_dispatch_tasks",
        {
            "tasks": [
                {"id": "t1", "task_kind": "code", "side_effect_class": "local_isolated_write",
                 "brief": "Edit a", "scope_paths": ["src/a.py"]},
                {"id": "t2", "task_kind": "code", "side_effect_class": "local_isolated_write",
                 "brief": "Add nested", "scope_paths": ["src/new/c.py"]},
                {"id": "t3", "task_kind": "code", "side_effect_class": "local_isolated_write",
                 "brief": "Delete obsolete", "scope_paths": ["src/old.py"]},
            ]
        },
        is_team_session=True,
        is_coordinator=True,
    )
    with tempfile.TemporaryDirectory(prefix="tower-golden-g04-") as tmp:
        tmp_path = Path(tmp)
        repo = _init_temp_git_repo(tmp_path, {"src/a.py": "v=1\n", "src/old.py": "legacy\n"})
        baseline = cow_worktree.capture_anonymous_baseline(str(repo))
        slices_root = str(tmp_path / "slices")
        slices = []
        try:
            s1 = cow_worktree.spawn_isolated_slice(baseline, slices_root=slices_root, slice_id="s1")
            s2 = cow_worktree.spawn_isolated_slice(baseline, slices_root=slices_root, slice_id="s2")
            s3 = cow_worktree.spawn_isolated_slice(baseline, slices_root=slices_root, slice_id="s3")
            slices = [s1, s2, s3]
            (Path(s1.slice_dir) / "src/a.py").write_text("v=2\n", encoding="utf-8")
            new_file = Path(s2.slice_dir) / "src/new/c.py"
            new_file.parent.mkdir(parents=True, exist_ok=True)
            new_file.write_text("c=3\n", encoding="utf-8")
            (Path(s3.slice_dir) / "src/old.py").unlink()
            results = [cow_worktree.capture_slice_result(s) for s in slices]
            outcome = cow_worktree.integrate_slices(baseline, results, apply_to_workspace=True)
        finally:
            cow_worktree.cleanup_slices(baseline, slices)

        residual = sum(1 for s in slices if Path(s.slice_dir).exists())
        synced = (
            (repo / "src/a.py").read_text(encoding="utf-8") == "v=2\n"
            and (repo / "src/new/c.py").read_text(encoding="utf-8") == "c=3\n"
            and not (repo / "src/old.py").exists()
        )

    _check(checks, "overlapping_scope_rejected is True", overlap_ok is False, str(overlap_err))
    _check(checks, "disjoint_scope_accepted is True", disjoint_ok is True, str(disjoint_res))
    _check(checks, "integration_ok is True", outcome.ok is True, str(outcome))
    _check(checks, "deleted_and_added_files_synced is True", synced is True, str(outcome.merged_files))
    _check(checks, "residual_slices == 0", residual == 0, str(residual))
    return {"checks": checks, "rework_count": 0, "defect_escaped": False,
            "scarce_tokens": _estimate_tokens(overlap_err, disjoint_res, outcome.merged_files)}


def _scenario_g05() -> dict[str, Any]:
    checks: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="tower-golden-g05-") as tmp:
        tmp_path = Path(tmp)
        repo = _init_temp_git_repo(tmp_path, {"src/shared.py": "MODE = 'base'\n"})
        baseline = cow_worktree.capture_anonymous_baseline(str(repo))
        slices_root = str(tmp_path / "slices")
        slices = []
        try:
            s1 = cow_worktree.spawn_isolated_slice(baseline, slices_root=slices_root, slice_id="s1")
            s2 = cow_worktree.spawn_isolated_slice(baseline, slices_root=slices_root, slice_id="s2")
            slices = [s1, s2]
            (Path(s1.slice_dir) / "src/shared.py").write_text("MODE = 'left'\n", encoding="utf-8")
            (Path(s2.slice_dir) / "src/shared.py").write_text("MODE = 'right'\n", encoding="utf-8")
            r1 = cow_worktree.capture_slice_result(s1)
            r2 = cow_worktree.capture_slice_result(s2)
            outcome = cow_worktree.integrate_slices(baseline, [r1, r2], apply_to_workspace=True)
        finally:
            cow_worktree.cleanup_slices(baseline, slices)

        unpolluted = (repo / "src/shared.py").read_text(encoding="utf-8") == "MODE = 'base'\n"

    store = OrchestrationStore(":memory:")
    try:
        run = store.create_run(RunRecord(run_id="run-g05", root_session_id="sess-g05", coordinator_role="3-1"))
        n1 = TaskNode(node_id="w1", task_kind=TaskKind.CODE, side_effect_class=SideEffectClass.LOCAL_ISOLATED_WRITE,
                      role_id="2-1", scope=["src/shared.py"])
        n2 = TaskNode(node_id="w2", task_kind=TaskKind.CODE, side_effect_class=SideEffectClass.LOCAL_ISOLATED_WRITE,
                      role_id="2-1", scope=["src/shared.py"])
        state_machine.apply_control_intent(
            store, run.run_id,
            ControlIntent(kind=ControlIntentKind.DISPATCH, run_id=run.run_id, payload={"nodes": [n1.to_dict(), n2.to_dict()]}),
        )
        reconcile = TaskNode(node_id="w3_resolve", task_kind=TaskKind.CODE,
                             side_effect_class=SideEffectClass.LOCAL_ISOLATED_WRITE,
                             role_id="2-1", scope=["src/shared.py"])
        state_machine.apply_control_intent(
            store, run.run_id,
            ControlIntent(
                kind=ControlIntentKind.CANCEL_OR_REPLAN,
                run_id=run.run_id,
                payload={"node_ids": ["w1", "w2"], "nodes": [reconcile.to_dict()]},
            ),
        )
        state_machine.apply_control_intent(
            store, run.run_id,
            ControlIntent(
                kind=ControlIntentKind.SUBMIT_RESULT,
                run_id=run.run_id,
                node_id="w3_resolve",
                payload={"status": NodeStatus.COMPLETED.value, "receipt": StepReceipt(node_id="w3_resolve", summary="resolved").to_dict()},
            ),
        )
        final_out = state_machine.advance_run(store, run.run_id)
    finally:
        store.close()

    _check(checks, "integration_ok is False", outcome.ok is False, str(outcome))
    _check(checks, "conflict_path_exact is True", outcome.conflicts == ["src/shared.py"] and outcome.conflicting_slice_id == "s2",
           f"conflicts={outcome.conflicts}, slice={outcome.conflicting_slice_id}")
    _check(checks, "workspace_unpolluted is True", unpolluted is True, "src/shared.py unchanged")
    _check(checks, "replan_resolution_completed is True", final_out.status == RunStatus.COMPLETED, final_out.status.value)
    return {"checks": checks, "rework_count": 1, "defect_escaped": False,
            "scarce_tokens": _estimate_tokens(outcome.conflicts, final_out.to_dict())}


def _scenario_g06() -> dict[str, Any]:
    checks: list[dict[str, Any]] = []
    store = OrchestrationStore(":memory:")
    timings: dict[str, tuple[float, float]] = {}
    lock = threading.Lock()
    try:
        run = store.create_run(RunRecord(run_id="run-g06", root_session_id="sess-g06", coordinator_role="3-1"))
        nodes = [
            TaskNode(node_id="fast_write", task_kind=TaskKind.CODE, role_id="2-1", scope=["src/fast.py"]),
            TaskNode(node_id="slow_write", task_kind=TaskKind.CODE, role_id="2-1", scope=["src/slow.py"]),
            TaskNode(node_id="fast_verify", deps=["fast_write"], task_kind=TaskKind.REVIEW, role_id="1-2"),
        ]
        state_machine.apply_control_intent(
            store, run.run_id,
            ControlIntent(kind=ControlIntentKind.DISPATCH, run_id=run.run_id,
                          payload={"nodes": [n.to_dict() for n in nodes]}),
        )

        def _runner(node: TaskNode) -> tuple[NodeStatus, StepReceipt, str]:
            t0 = time.perf_counter()
            if node.node_id == "fast_write":
                time.sleep(0.015)
            elif node.node_id == "fast_verify":
                time.sleep(0.015)
            elif node.node_id == "slow_write":
                time.sleep(0.11)
            t1 = time.perf_counter()
            with lock:
                timings[node.node_id] = (t0, t1)
            verdict = "CLEAN" if node.task_kind == TaskKind.REVIEW else ""
            return NodeStatus.COMPLETED, StepReceipt(node_id=node.node_id, summary="done", verdict=verdict), ""

        _run_streaming_dag(store, run.run_id, _runner)
        all_done = all(n.status == NodeStatus.COMPLETED for n in store.list_nodes(run.run_id))
    finally:
        store.close()

    fv_start, fv_end = timings.get("fast_verify", (999.0, 999.0))
    _, sw_end = timings.get("slow_write", (0.0, 0.0))
    _check(checks, "all_nodes_completed is True", all_done, str(list(timings.keys())))
    _check(checks, "fast_verify_started_before_slow_finished is True", fv_start < sw_end,
           f"fv_start={fv_start:.4f} < sw_end={sw_end:.4f}")
    _check(checks, "fast_verify_finished_before_slow_finished is True", fv_end < sw_end,
           f"fv_end={fv_end:.4f} < sw_end={sw_end:.4f}")
    return {"checks": checks, "rework_count": 0, "defect_escaped": False,
            "scarce_tokens": _estimate_tokens(list(timings.keys()), checks)}


def _scenario_g07() -> dict[str, Any]:
    checks: list[dict[str, Any]] = []
    store = OrchestrationStore(":memory:")
    executed: list[str] = []
    lock = threading.Lock()
    try:
        run = store.create_run(RunRecord(run_id="run-g07", root_session_id="sess-g07", coordinator_role="3-1"))
        nodes = [
            TaskNode(node_id="branch_a_write", task_kind=TaskKind.CODE, role_id="2-1", scope=["src/branch_a.py"]),
            TaskNode(node_id="branch_a_verify", deps=["branch_a_write"], task_kind=TaskKind.REVIEW, role_id="1-2"),
            TaskNode(node_id="branch_b_write", task_kind=TaskKind.CODE, role_id="2-1", scope=["src/branch_b.py"]),
            TaskNode(node_id="branch_b_verify", deps=["branch_b_write"], task_kind=TaskKind.REVIEW, role_id="1-2"),
        ]
        state_machine.apply_control_intent(
            store, run.run_id,
            ControlIntent(kind=ControlIntentKind.DISPATCH, run_id=run.run_id,
                          payload={"nodes": [n.to_dict() for n in nodes]}),
        )

        def _runner(node: TaskNode) -> tuple[NodeStatus, StepReceipt, str]:
            with lock:
                executed.append(node.node_id)
            time.sleep(0.01)
            if node.node_id == "branch_a_write":
                return NodeStatus.FAILED, StepReceipt(node_id=node.node_id, status=NodeStatus.FAILED, summary="compile error"), "compile error"
            return NodeStatus.COMPLETED, StepReceipt(node_id=node.node_id, summary="ok"), ""

        _run_streaming_dag(store, run.run_id, _runner)
        node_map = {n.node_id: n for n in store.list_nodes(run.run_id)}
        final_run = store.get_run(run.run_id)
    finally:
        store.close()

    _check(checks, "failed_branch_downstream_not_executed is True",
           "branch_a_verify" not in executed and node_map["branch_a_verify"].status == NodeStatus.CANCELED,
           f"executed={executed}, status={node_map['branch_a_verify'].status.value}")
    _check(checks, "independent_branch_completed is True",
           node_map["branch_b_write"].status == NodeStatus.COMPLETED
           and node_map["branch_b_verify"].status == NodeStatus.COMPLETED,
           f"b_write={node_map['branch_b_write'].status.value}, b_verify={node_map['branch_b_verify'].status.value}")
    _check(checks, "run_status == failed", final_run.status == RunStatus.FAILED, final_run.status.value)
    return {"checks": checks, "rework_count": 0, "defect_escaped": False,
            "scarce_tokens": _estimate_tokens(executed, checks)}


def _scenario_g08() -> dict[str, Any]:
    checks: list[dict[str, Any]] = []
    promote, reason = policy.should_promote_mid_run(["tatai/core/auth_policy.py"], failure_count=2)
    evidence_payload = {
        "files_inspected": ["tatai/core/auth_policy.py:42-88", "tatai/core/team_orchestrator.py:7250-7273"],
        "root_cause": "reuse_within_turn omitted cursor_seq < turn_start_seq check",
        "excluded_paths": ["legacy_cli_parser"],
        "findings": [{"id": "F1", "severity": "P1", "detail": "healthy worker swallowed explicit fresh"}],
    }
    store = OrchestrationStore(":memory:")
    try:
        run = store.create_run(RunRecord(run_id="run-g08", root_session_id="sess-g08", coordinator_role="3-1"))
        probe = TaskNode(node_id="probe_2_2", task_kind=TaskKind.RESEARCH, role_id="2-2")
        state_machine.apply_control_intent(
            store, run.run_id,
            ControlIntent(kind=ControlIntentKind.DISPATCH, run_id=run.run_id, payload={"nodes": [probe.to_dict()]}),
        )
        receipt = StepReceipt(
            node_id="probe_2_2",
            summary="Root cause localized; escalating to 3-1",
            outputs=evidence_payload,
            findings=evidence_payload["findings"],
        )
        state_machine.apply_control_intent(
            store, run.run_id,
            ControlIntent(
                kind=ControlIntentKind.SUBMIT_RESULT,
                run_id=run.run_id,
                node_id="probe_2_2",
                role_id="2-2",
                payload={"status": NodeStatus.COMPLETED.value, "receipt": receipt.to_dict()},
            ),
        )
        spec_payload = {
            "essence": evidence_payload["root_cause"],
            "invariants": ["Isolate cross-turn context", "Preserve explicit fresh"],
            "root_cause_or_exception": evidence_payload["findings"][0]["detail"],
            "file_boundaries": ["tatai/core/team_orchestrator.py"],
            "verify_commands": ["make test-py T=\"tests/test_orchestration_kernel.py\""],
        }
        state_machine.apply_control_intent(
            store, run.run_id,
            ControlIntent(kind=ControlIntentKind.PUBLISH_SPEC, run_id=run.run_id, role_id="3-1", payload={"spec": spec_payload}),
        )
        stored_node = store.get_node("probe_2_2")
        stored_run = store.get_run(run.run_id)
    finally:
        store.close()

    preserved = (
        stored_node is not None
        and stored_node.receipt is not None
        and stored_node.receipt.outputs == evidence_payload
        and stored_node.receipt.findings == evidence_payload["findings"]
    )
    _check(checks, "should_promote is True", promote is True, reason)
    _check(checks, "handoff_evidence_preserved is True", preserved, "lossless receipt outputs & findings")
    _check(checks, "spec_published is True", stored_run.spec == spec_payload, str(bool(stored_run.spec)))
    return {"checks": checks, "rework_count": 1, "defect_escaped": False,
            "scarce_tokens": _estimate_tokens(evidence_payload, spec_payload)}


def _scenario_g09() -> dict[str, Any]:
    checks: list[dict[str, Any]] = []
    route = policy.classify_entry_route("请重构跨模块编排状态机架构并支持并行开发")
    bad_ok, bad_res = control_mcp.validate_tool_call(
        "tower_publish_spec",
        {"essence": "only partial"},
        is_team_session=True,
        is_coordinator=True,
    )
    valid_spec = {
        "essence": "Event-driven DAG kernel",
        "invariants": ["Zero regex in kernel", "Idempotent migrations"],
        "root_cause_or_exception": "Barrier sync limits throughput",
        "file_boundaries": ["tatai/core/orchestration/dag_executor.py"],
        "verify_commands": ["make test-py T=\"tests/test_orchestration_kernel.py\""],
    }
    good_ok, good_res = control_mcp.validate_tool_call(
        "tower_publish_spec",
        valid_spec,
        is_team_session=True,
        is_coordinator=True,
    )
    store = OrchestrationStore(":memory:")
    try:
        run = store.create_run(RunRecord(run_id="run-g09", root_session_id="sess-g09", coordinator_role="3-1"))
        state_machine.apply_control_intent(
            store, run.run_id,
            ControlIntent(kind=ControlIntentKind.PUBLISH_SPEC, run_id=run.run_id, role_id="3-1", payload={"spec": valid_spec}),
        )
        persisted = store.get_run(run.run_id).spec == valid_spec
    finally:
        store.close()

    _check(checks, "entry_route == architect_orchestration", route["route"] == "architect_orchestration", str(route))
    _check(checks, "skip_escalation_hop is True", route["skip_escalation_hop"] is True, str(route))
    _check(checks, "incomplete_spec_rejected is True", bad_ok is False, str(bad_res))
    _check(checks, "valid_spec_persisted is True", good_ok is True and persisted, str(good_res))
    return {"checks": checks, "rework_count": 0, "defect_escaped": False,
            "scarce_tokens": _estimate_tokens(route, valid_spec)}


def _scenario_g10() -> dict[str, Any]:
    checks: list[dict[str, Any]] = []
    rotated = policy.build_lifecycle_context(
        is_cold_session=False,
        session_rotated=True,
        compaction_count=0,
        last_injected_compaction_count=0,
        incremental_ledger="Task B: implement payment summary",
    )
    hot_followup = policy.build_lifecycle_context(
        is_cold_session=False,
        session_rotated=False,
        compaction_count=0,
        last_injected_compaction_count=rotated["last_injected_compaction_count"],
        incremental_ledger="Task B step 2: fix edge case",
    )
    _check(checks, "rotated_step_rules_injected is True",
           rotated["rules_injected"] is True and bool(rotated["static_rules"]),
           f"chars={len(rotated['static_rules'])}")
    _check(checks, "cold_rules_within_budget is True",
           len(rotated["static_rules"]) <= policy.COLD_RULES_CHAR_BUDGET,
           f"{len(rotated['static_rules'])} <= {policy.COLD_RULES_CHAR_BUDGET}")
    _check(checks, "hot_step_rules_overhead_zero is True",
           hot_followup["rules_injected"] is False and hot_followup["static_rules"] == "",
           f"hot_chars={len(hot_followup['static_rules'])}")
    return {"checks": checks, "rework_count": 0, "defect_escaped": False,
            "scarce_tokens": _estimate_tokens(rotated, hot_followup)}


def _scenario_g11() -> dict[str, Any]:
    checks: list[dict[str, Any]] = []
    warm = policy.build_lifecycle_context(
        is_cold_session=False,
        session_rotated=False,
        compaction_count=1,
        last_injected_compaction_count=1,
        incremental_ledger="Delta: reviewer flagged nil check",
        goal_delta="Goal: keep API backward-compatible",
        spec_delta="Spec: add unit test for empty input",
    )
    compacted = policy.build_lifecycle_context(
        is_cold_session=False,
        session_rotated=False,
        compaction_count=2,
        last_injected_compaction_count=warm["last_injected_compaction_count"],
        incremental_ledger="Post-compaction continuation",
    )
    deltas_ok = all(
        token in warm["incremental_context"]
        for token in ("Delta: reviewer flagged nil check", "Goal: keep API backward-compatible", "Spec: add unit test")
    )
    _check(checks, "warm_continue_zero_static_rules is True",
           warm["rules_injected"] is False and warm["static_rules"] == "",
           f"chars={len(warm['static_rules'])}")
    _check(checks, "incremental_deltas_present is True", deltas_ok, warm["incremental_context"])
    _check(checks, "compaction_reinjects_rules is True",
           compacted["rules_injected"] is True and compacted["last_injected_compaction_count"] == 2,
           str(compacted["last_injected_compaction_count"]))
    return {"checks": checks, "rework_count": 0, "defect_escaped": False,
            "scarce_tokens": _estimate_tokens(warm, compacted)}


def _scenario_g12() -> dict[str, Any]:
    checks: list[dict[str, Any]] = []
    store = OrchestrationStore(":memory:")
    try:
        run = store.create_run(RunRecord(run_id="run-g12", root_session_id="sess-g12", coordinator_role="3-1"))
        ro = TaskNode(node_id="ro1", task_kind=TaskKind.RESEARCH,
                      side_effect_class=SideEffectClass.READ_ONLY_IDEMPOTENT, role_id="2-2")
        lw = TaskNode(node_id="lw1", task_kind=TaskKind.CODE,
                      side_effect_class=SideEffectClass.LOCAL_ISOLATED_WRITE, role_id="2-1")
        state_machine.apply_control_intent(
            store, run.run_id,
            ControlIntent(kind=ControlIntentKind.DISPATCH, run_id=run.run_id,
                          payload={"nodes": [ro.to_dict(), lw.to_dict()]}),
        )
        store.update_node("ro1", status=NodeStatus.RUNNING)
        store.update_node("lw1", status=NodeStatus.RUNNING)

        decisions = {d.node_id: d for d in state_machine.plan_recovery(store, run.run_id, probe_fn=lambda _n: "unknown")}
        for nid in ("ro1", "lw1"):
            state_machine.apply_control_intent(
                store, run.run_id,
                ControlIntent(
                    kind=ControlIntentKind.SUBMIT_RESULT,
                    run_id=run.run_id,
                    node_id=nid,
                    payload={"status": NodeStatus.COMPLETED.value, "receipt": StepReceipt(node_id=nid, summary="replayed").to_dict()},
                ),
            )
        final_out = state_machine.advance_run(store, run.run_id)
    finally:
        store.close()

    _check(checks, "readonly_action == replay_clean", decisions["ro1"].action == RecoveryAction.REPLAY_CLEAN,
           decisions["ro1"].action.value)
    _check(checks, "readonly_rebuild_worktree is False", decisions["ro1"].rebuild_worktree is False,
           str(decisions["ro1"].rebuild_worktree))
    _check(checks, "local_write_action == replay_clean", decisions["lw1"].action == RecoveryAction.REPLAY_CLEAN,
           decisions["lw1"].action.value)
    _check(checks, "local_write_rebuild_worktree is True", decisions["lw1"].rebuild_worktree is True,
           str(decisions["lw1"].rebuild_worktree))
    _check(checks, "replayed_run_completed is True", final_out.status == RunStatus.COMPLETED, final_out.status.value)
    return {"checks": checks, "rework_count": 0, "defect_escaped": False,
            "scarce_tokens": _estimate_tokens([d.to_dict() for d in decisions.values()], final_out.to_dict())}


def _scenario_g13() -> dict[str, Any]:
    checks: list[dict[str, Any]] = []
    store = OrchestrationStore(":memory:")
    try:
        run = store.create_run(RunRecord(run_id="run-g13", root_session_id="sess-g13", coordinator_role="3-1"))
        bad_node = TaskNode(node_id="ext_bad", task_kind=TaskKind.OPS,
                            side_effect_class=SideEffectClass.EXTERNAL_SIDE_EFFECT, role_id="1-2")
        missing_key_rejected = False
        try:
            state_machine.apply_control_intent(
                store, run.run_id,
                ControlIntent(kind=ControlIntentKind.DISPATCH, run_id=run.run_id, payload={"nodes": [bad_node.to_dict()]}),
            )
        except ValueError:
            missing_key_rejected = True

        ext_unknown = TaskNode(node_id="ext_u", task_kind=TaskKind.OPS,
                               side_effect_class=SideEffectClass.EXTERNAL_SIDE_EFFECT,
                               idempotency_key="deploy-v1", role_id="1-2")
        state_machine.apply_control_intent(
            store, run.run_id,
            ControlIntent(kind=ControlIntentKind.DISPATCH, run_id=run.run_id, payload={"nodes": [ext_unknown.to_dict()]}),
        )
        store.update_node("ext_u", status=NodeStatus.RUNNING)
        dec_unknown = state_machine.plan_recovery(store, run.run_id, probe_fn=lambda _n: "unknown")[0]
        paused_run = store.get_run(run.run_id)

        dispatch_blocked = False
        try:
            state_machine.apply_control_intent(
                store, run.run_id,
                ControlIntent(kind=ControlIntentKind.DISPATCH, run_id=run.run_id,
                              payload={"nodes": [TaskNode(node_id="after_pause", role_id="1-2").to_dict()]}),
            )
        except ValueError:
            dispatch_blocked = True

        run2 = store.create_run(RunRecord(run_id="run-g13-claim", root_session_id="sess-g13b", coordinator_role="3-1"))
        ext_done = TaskNode(node_id="ext_c", task_kind=TaskKind.OPS,
                            side_effect_class=SideEffectClass.EXTERNAL_SIDE_EFFECT,
                            idempotency_key="deploy-v2", external_handle="job-42", role_id="1-2")
        state_machine.apply_control_intent(
            store, run2.run_id,
            ControlIntent(kind=ControlIntentKind.DISPATCH, run_id=run2.run_id, payload={"nodes": [ext_done.to_dict()]}),
        )
        store.update_node("ext_c", status=NodeStatus.RUNNING)
        dec_claim = state_machine.plan_recovery(store, run2.run_id, probe_fn=lambda _n: "completed")[0]
        claimed_node = store.get_node("ext_c")
    finally:
        store.close()

    _check(checks, "missing_idempotency_key_rejected is True", missing_key_rejected, "ValueError raised")
    _check(checks, "unknown_probe_pauses_for_human is True",
           dec_unknown.action == RecoveryAction.PAUSE_FOR_HUMAN
           and paused_run.delivery_state == DeliveryState.PAUSED_NEEDS_HUMAN,
           f"{dec_unknown.action.value}/{paused_run.delivery_state.value}")
    _check(checks, "dispatch_blocked_while_paused is True", dispatch_blocked, "dispatch refused")
    _check(checks, "completed_probe_claims_existing is True",
           dec_claim.action == RecoveryAction.CLAIM_EXISTING and claimed_node.status == NodeStatus.COMPLETED,
           f"{dec_claim.action.value}/{claimed_node.status.value}")
    return {"checks": checks, "rework_count": 0, "defect_escaped": False,
            "scarce_tokens": _estimate_tokens(dec_unknown.to_dict(), dec_claim.to_dict())}


def _scenario_g14() -> dict[str, Any]:
    checks: list[dict[str, Any]] = []
    files = ["tatai/core/auth_policy.py", "macos/scripts/install-app.sh"]
    tier = policy.classify_review_tier(files)
    store = OrchestrationStore(":memory:")
    try:
        run = store.create_run(RunRecord(run_id="run-g14", root_session_id="sess-g14", coordinator_role="3-1"))
        code = TaskNode(node_id="c1", task_kind=TaskKind.CODE,
                        side_effect_class=SideEffectClass.LOCAL_ISOLATED_WRITE,
                        role_id="2-1", scope=files, review_tier=ReviewPolicyTier(tier))
        state_machine.apply_control_intent(
            store, run.run_id,
            ControlIntent(kind=ControlIntentKind.DISPATCH, run_id=run.run_id, payload={"nodes": [code.to_dict()]}),
        )
        state_machine.apply_control_intent(
            store, run.run_id,
            ControlIntent(kind=ControlIntentKind.SUBMIT_RESULT, run_id=run.run_id, node_id="c1",
                          payload={"status": NodeStatus.COMPLETED.value, "receipt": StepReceipt(node_id="c1", summary="patched").to_dict()}),
        )
        before_out = state_machine.advance_run(store, run.run_id, review_tier=tier)
        can_before, _ = state_machine.can_auto_merge_or_deploy(store.get_run(run.run_id))

        rev = TaskNode(node_id="r1", deps=["c1"], task_kind=TaskKind.REVIEW, role_id="2-2", review_tier=ReviewPolicyTier(tier))
        state_machine.apply_control_intent(
            store, run.run_id,
            ControlIntent(kind=ControlIntentKind.DISPATCH, run_id=run.run_id, payload={"nodes": [rev.to_dict()]}),
        )
        state_machine.apply_control_intent(
            store, run.run_id,
            ControlIntent(kind=ControlIntentKind.SUBMIT_RESULT, run_id=run.run_id, node_id="r1",
                          payload={"status": NodeStatus.COMPLETED.value,
                                   "receipt": StepReceipt(node_id="r1", summary="clean", verdict="CLEAN").to_dict()}),
        )
        after_out = state_machine.advance_run(store, run.run_id, review_tier=tier)
        can_after, _ = state_machine.can_auto_merge_or_deploy(store.get_run(run.run_id))
    finally:
        store.close()

    _check(checks, "review_tier == sync_blocking", tier == "sync_blocking", tier)
    _check(checks, "blocked_before_review is True",
           before_out.status == RunStatus.AWAITING_ASYNC and can_before is False,
           f"{before_out.status.value}/can_merge={can_before}")
    _check(checks, "unlocked_after_clean_review is True",
           after_out.delivery_state == DeliveryState.VERIFIED_DELIVERABLE and can_after is True,
           f"{after_out.delivery_state.value}/can_merge={can_after}")
    return {"checks": checks, "rework_count": 0, "defect_escaped": False,
            "scarce_tokens": _estimate_tokens(before_out.to_dict(), after_out.to_dict())}


def _scenario_g15() -> dict[str, Any]:
    checks: list[dict[str, Any]] = []
    files = ["tatai/ui/panel.py"]
    tier = policy.classify_review_tier(files)
    gate_preview = policy.delivery_gate(tier, verification_passed=True, review_verdict=None)
    store = OrchestrationStore(":memory:")
    try:
        run = store.create_run(RunRecord(run_id="run-g15", root_session_id="sess-g15", coordinator_role="3-1"))
        c1 = TaskNode(node_id="c1", task_kind=TaskKind.CODE,
                      side_effect_class=SideEffectClass.LOCAL_ISOLATED_WRITE,
                      role_id="2-1", scope=files, review_tier=ReviewPolicyTier(tier))
        state_machine.apply_control_intent(
            store, run.run_id,
            ControlIntent(kind=ControlIntentKind.DISPATCH, run_id=run.run_id, payload={"nodes": [c1.to_dict()]}),
        )
        state_machine.apply_control_intent(
            store, run.run_id,
            ControlIntent(kind=ControlIntentKind.SUBMIT_RESULT, run_id=run.run_id, node_id="c1",
                          payload={"status": NodeStatus.COMPLETED.value, "receipt": StepReceipt(node_id="c1", summary="ui update").to_dict()}),
        )
        preview_out = state_machine.advance_run(store, run.run_id, review_tier=tier)
        can_preview, reason_preview = state_machine.can_auto_merge_or_deploy(store.get_run(run.run_id))

        alert_run = state_machine.on_async_review_result(
            store, run.run_id, verdict="ALERT", findings=[{"severity": "P1", "message": "missing null guard"}]
        )
        can_alert, _ = state_machine.can_auto_merge_or_deploy(alert_run)

        c2 = TaskNode(node_id="c2_fix", deps=["c1"], task_kind=TaskKind.CODE,
                      side_effect_class=SideEffectClass.LOCAL_ISOLATED_WRITE,
                      role_id="2-1", scope=files, review_tier=ReviewPolicyTier(tier))
        state_machine.apply_control_intent(
            store, run.run_id,
            ControlIntent(kind=ControlIntentKind.DISPATCH, run_id=run.run_id, payload={"nodes": [c2.to_dict()]}),
        )
        state_machine.apply_control_intent(
            store, run.run_id,
            ControlIntent(kind=ControlIntentKind.SUBMIT_RESULT, run_id=run.run_id, node_id="c2_fix",
                          payload={"status": NodeStatus.COMPLETED.value, "receipt": StepReceipt(node_id="c2_fix", summary="fixed").to_dict()}),
        )
        state_machine.advance_run(store, run.run_id, review_tier=tier)
        clean_run = state_machine.on_async_review_result(store, run.run_id, verdict="CLEAN", findings=[])
        can_clean, _ = state_machine.can_auto_merge_or_deploy(clean_run)
    finally:
        store.close()

    _check(checks, "review_tier == async_gated_merge", tier == "async_gated_merge", tier)
    _check(checks, "preview_allowed_merge_blocked is True",
           preview_out.delivery_state == DeliveryState.PREVIEW_PENDING_REVIEW
           and gate_preview["can_deliver_preview"] is True
           and gate_preview["can_auto_merge"] is False
           and can_preview is False,
           f"{preview_out.delivery_state.value}/{reason_preview}")
    _check(checks, "alert_blocks_delivery is True",
           alert_run.delivery_state == DeliveryState.BLOCKED_BY_REVIEW and can_alert is False,
           alert_run.delivery_state.value)
    _check(checks, "clean_after_rework_unlocks_merge is True",
           clean_run.delivery_state == DeliveryState.VERIFIED_DELIVERABLE and can_clean is True,
           clean_run.delivery_state.value)
    return {"checks": checks, "rework_count": 1, "defect_escaped": False,
            "scarce_tokens": _estimate_tokens(gate_preview, preview_out.to_dict(), clean_run.to_dict())}


SCENARIO_RUNNERS: dict[str, Callable[[], dict[str, Any]]] = {
    "G01": _scenario_g01,
    "G02": _scenario_g02,
    "G03": _scenario_g03,
    "G04": _scenario_g04,
    "G05": _scenario_g05,
    "G06": _scenario_g06,
    "G07": _scenario_g07,
    "G08": _scenario_g08,
    "G09": _scenario_g09,
    "G10": _scenario_g10,
    "G11": _scenario_g11,
    "G12": _scenario_g12,
    "G13": _scenario_g13,
    "G14": _scenario_g14,
    "G15": _scenario_g15,
}


# ---------------------------------------------------------------------------
# Fixture Loader, Evaluation Runner & Regression Gate
# ---------------------------------------------------------------------------


def load_golden_tasks(
    fixtures_path: str | Path = DEFAULT_FIXTURES_PATH,
    *,
    category: str | None = None,
    sample: str = "all",
) -> list[dict[str, Any]]:
    normalized_sample = str(sample or "all").strip().lower()
    if normalized_sample not in SAMPLE_MODES:
        raise ValueError(f"Unsupported sample mode {sample!r}; expected one of {SAMPLE_MODES}")
    data = json.loads(Path(fixtures_path).read_text(encoding="utf-8"))
    tasks = data.get("tasks")
    if not isinstance(tasks, list) or not tasks:
        raise ValueError("Golden fixtures must contain a non-empty 'tasks' list")
    for idx, task in enumerate(tasks):
        if not isinstance(task, dict):
            raise ValueError(f"Task at index {idx} must be an object")
        for field in REQUIRED_TASK_FIELDS:
            if field not in task:
                raise ValueError(f"Task {task.get('id', idx)} missing required field '{field}'")
    if normalized_sample == "core":
        core_set = set(CORE_SAMPLE_TASK_IDS)
        tasks = [t for t in tasks if t["id"] in core_set]
        if len(tasks) != len(CORE_SAMPLE_TASK_IDS):
            found = {t["id"] for t in tasks}
            missing = [tid for tid in CORE_SAMPLE_TASK_IDS if tid not in found]
            raise ValueError(f"Core sample tasks missing from fixtures: {missing}")
    if category is not None:
        normalized = category.strip()
        tasks = [t for t in tasks if t["category"] == normalized]
        if not tasks:
            raise ValueError(f"No golden tasks matched category {category!r}")
    return tasks


def summarize_results(task_results: list[dict[str, Any]]) -> dict[str, Any]:
    total = len(task_results)
    passed = sum(1 for item in task_results if item.get("passed") is True)
    durations = [float(item["duration_ms"]) for item in task_results]
    scarce = [float(item["scarce_tokens"]) for item in task_results]
    escapes = sum(1 for item in task_results if item.get("defect_escaped") is True)
    reworks = sum(int(item.get("rework_count", 0)) for item in task_results)
    return {
        "total_tasks": total,
        "passed_tasks": passed,
        "failed_tasks": total - passed,
        "pass_rate": round(passed / total, 6) if total else 0.0,
        "p50_duration_ms": _percentile(durations, 50.0),
        "p90_duration_ms": _percentile(durations, 90.0),
        "avg_scarce_tokens": round(sum(scarce) / total, 3) if total else 0.0,
        "defect_escape_rate": round(escapes / total, 6) if total else 0.0,
        "total_rework_count": reworks,
    }


def _is_valid_nonneg(value: Any) -> bool:
    return (
        not isinstance(value, bool)
        and isinstance(value, (int, float))
        and math.isfinite(value)
        and value >= 0.0
    )


def evaluate_golden_regression(
    baseline: dict[str, Any],
    candidate: dict[str, Any],
) -> dict[str, Any]:
    """Fail-closed regression gate reusing eval_team_health rollout tolerances.

    Blocks on:
    - Any missing or non-finite metric in baseline or candidate
    - Any drop in pass_rate
    - >5% growth in p50_duration_ms, p90_duration_ms, or avg_scarce_tokens
    - >1 percentage point (+0.01) growth in defect_escape_rate
    """
    base = baseline.get("summary", baseline) if isinstance(baseline, dict) else {}
    cand = candidate.get("summary", candidate) if isinstance(candidate, dict) else {}
    if not isinstance(base, dict) or not isinstance(cand, dict):
        return {
            "gate_passed": False,
            "ok": False,
            "regressions": [{"metric": "summary", "reason": "missing_or_invalid_metric"}],
        }

    regressions: list[dict[str, Any]] = []

    # 1. pass_rate: must be finite in [0, 1] and must not drop.
    b_pass, c_pass = base.get("pass_rate"), cand.get("pass_rate")
    if not (_is_valid_nonneg(b_pass) and _is_valid_nonneg(c_pass) and b_pass <= 1.0 and c_pass <= 1.0):
        regressions.append({"metric": "pass_rate", "reason": "missing_or_invalid_metric"})
    elif c_pass < b_pass - 1e-9:
        regressions.append({
            "metric": "pass_rate",
            "reason": "pass_rate_dropped",
            "baseline": b_pass,
            "candidate": c_pass,
            "limit": b_pass,
        })

    # 2. p50_duration_ms: <= +5%
    b_p50, c_p50 = base.get("p50_duration_ms"), cand.get("p50_duration_ms")
    if not (_is_valid_nonneg(b_p50) and _is_valid_nonneg(c_p50)):
        regressions.append({"metric": "p50_duration_ms", "reason": "missing_or_invalid_metric"})
    else:
        limit_p50 = b_p50 * (1.0 + health.ROLLOUT_RELATIVE_TOLERANCE)
        if c_p50 > limit_p50 + 1e-9:
            regressions.append({
                "metric": "p50_duration_ms",
                "reason": "duration_regression",
                "baseline": b_p50,
                "candidate": c_p50,
                "limit": limit_p50,
            })

    # 3. Reuse eval_team_health.evaluate_rollout_gate for p90_duration_ms,
    #    avg_scarce_tokens, and defect_escape_rate.
    rollout_base = {
        "end_to_end_with_rework_ms": base.get("p90_duration_ms"),
        "gemini_scarce": base.get("avg_scarce_tokens"),
        "defect_escape_rate": base.get("defect_escape_rate"),
    }
    rollout_cand = {
        "end_to_end_with_rework_ms": cand.get("p90_duration_ms"),
        "gemini_scarce": cand.get("avg_scarce_tokens"),
        "defect_escape_rate": cand.get("defect_escape_rate"),
    }
    rollout_res = health.evaluate_rollout_gate(rollout_base, rollout_cand)
    metric_alias = {
        "end_to_end_with_rework_ms": "p90_duration_ms",
        "gemini_scarce": "avg_scarce_tokens",
        "defect_escape_rate": "defect_escape_rate",
    }
    for item in rollout_res.get("regressions", []):
        mapped = dict(item)
        mapped["metric"] = metric_alias.get(item.get("metric", ""), item.get("metric", ""))
        regressions.append(mapped)

    gate_passed = len(regressions) == 0
    return {
        "gate_passed": gate_passed,
        "ok": gate_passed,
        "regressions": regressions,
        "tolerances": {
            "relative_tolerance": health.ROLLOUT_RELATIVE_TOLERANCE,
            "defect_absolute_tolerance": health.ROLLOUT_DEFECT_ABSOLUTE_TOLERANCE,
            "pass_rate_drop_allowed": 0.0,
        },
    }


def _atomic_write_json(path: str | Path, payload: dict[str, Any]) -> Path:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    rendered = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(rendered)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, target)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return target


def resolve_data_dir(data_dir: str | Path | None = None) -> Path:
    if data_dir is not None and str(data_dir).strip():
        return Path(data_dir).expanduser()
    env_dir = (os.environ.get("BOARD_DATA_DIR") or "").strip()
    if env_dir:
        return Path(env_dir).expanduser()
    from tatai import paths
    return Path(paths.DATA_DIR)


def build_latest_baseline_record(
    report: dict[str, Any],
    *,
    sample: str | None = None,
    gate_passed: bool | None = None,
    updated_at: float | None = None,
) -> dict[str, Any]:
    summary = report.get("summary")
    if not isinstance(summary, dict):
        raise ValueError("Cannot build latest baseline record without a numeric summary")
    resolved_sample = str(sample or report.get("sample") or "all").strip().lower()
    if gate_passed is None:
        reg = report.get("regression_gate")
        if isinstance(reg, dict) and "gate_passed" in reg:
            resolved_gate = bool(reg["gate_passed"])
        else:
            resolved_gate = bool(
                report.get("status") == "completed"
                and int(summary.get("total_tasks", 0)) > 0
                and int(summary.get("failed_tasks", 0)) == 0
            )
    else:
        resolved_gate = bool(gate_passed)
    return {
        "mode": str(report.get("mode") or "mock"),
        "sample": resolved_sample,
        "updated_at": round(float(updated_at if updated_at is not None else time.time()), 3),
        "pass_rate": float(summary.get("pass_rate", 0.0)),
        "passed_tasks": int(summary.get("passed_tasks", 0)),
        "total_tasks": int(summary.get("total_tasks", 0)),
        "defect_escape_rate": float(summary.get("defect_escape_rate", 0.0)),
        "p50_duration_ms": float(summary.get("p50_duration_ms", 0.0)),
        "p90_duration_ms": float(summary.get("p90_duration_ms", 0.0)),
        "avg_scarce_tokens": float(summary.get("avg_scarce_tokens", 0.0)),
        "gate_passed": resolved_gate,
    }


def record_latest_baseline(
    report: dict[str, Any],
    *,
    data_dir: str | Path | None = None,
    sample: str | None = None,
    gate_passed: bool | None = None,
    updated_at: float | None = None,
) -> Path:
    root = resolve_data_dir(data_dir)
    target = root / LATEST_BASELINE_REL_PATH
    record = build_latest_baseline_record(
        report,
        sample=sample,
        gate_passed=gate_passed,
        updated_at=updated_at,
    )
    return _atomic_write_json(target, record)


def run_mock_evaluation(
    fixtures_path: str | Path = DEFAULT_FIXTURES_PATH,
    *,
    category: str | None = None,
    sample: str = "all",
) -> dict[str, Any]:
    tasks = load_golden_tasks(fixtures_path, category=category, sample=sample)
    results: list[dict[str, Any]] = []
    for task in tasks:
        task_id = task["id"]
        runner = SCENARIO_RUNNERS.get(task_id)
        t0 = time.perf_counter()
        if runner is None:
            checks = [{"name": "runner_registered", "passed": False, "detail": f"No runner for {task_id}"}]
            outcome = {"checks": checks, "rework_count": 0, "defect_escaped": True, "scarce_tokens": 0}
        else:
            try:
                outcome = runner()
            except Exception as exc:
                outcome = {
                    "checks": [{"name": "scenario_execution", "passed": False, "detail": f"{type(exc).__name__}: {exc}"}],
                    "rework_count": 0,
                    "defect_escaped": True,
                    "scarce_tokens": 0,
                }
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        checks = outcome["checks"]
        all_passed = bool(checks) and all(c["passed"] for c in checks)
        results.append({
            "id": task_id,
            "title": task["title"],
            "category": task["category"],
            "passed": all_passed,
            "duration_ms": elapsed_ms,
            "rework_count": int(outcome.get("rework_count", 0)),
            "defect_escaped": bool(outcome.get("defect_escaped", not all_passed)),
            "scarce_tokens": int(outcome.get("scarce_tokens", 0)),
            "checks": checks,
        })
    summary = summarize_results(results)
    status = "completed" if (summary["total_tasks"] > 0 and summary["failed_tasks"] == 0) else "failed"
    return {
        "status": status,
        "mode": "mock",
        "sample": str(sample or "all").strip().lower(),
        "category_filter": category,
        "summary": summary,
        "tasks": results,
    }


def run_live_evaluation(
    *,
    base_url: str | None,
    fixtures_path: str | Path = DEFAULT_FIXTURES_PATH,
    category: str | None = None,
    sample: str = "all",
    timeout_seconds: float = 3.0,
) -> dict[str, Any]:
    tasks = load_golden_tasks(fixtures_path, category=category, sample=sample)
    normalized_sample = str(sample or "all").strip().lower()
    url = (base_url or "").strip().rstrip("/")
    if not url:
        return {
            "status": "skipped_no_live_server",
            "mode": "live",
            "sample": normalized_sample,
            "base_url": "",
            "reason": "No --base-url configured for live server evaluation",
            "category_filter": category,
            "task_count": len(tasks),
            "summary": None,
            "tasks": [],
        }
    health_url = f"{url}/api/health"
    try:
        req = urllib.request.Request(health_url, method="GET")
        with urllib.request.urlopen(req, timeout=timeout_seconds) as resp:
            if resp.status != 200:
                return {
                    "status": "skipped_no_live_server",
                    "mode": "live",
                    "sample": normalized_sample,
                    "base_url": url,
                    "reason": f"Live server health probe returned HTTP {resp.status}",
                    "category_filter": category,
                    "task_count": len(tasks),
                    "summary": None,
                    "tasks": [],
                }
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return {
            "status": "skipped_no_live_server",
            "mode": "live",
            "sample": normalized_sample,
            "base_url": url,
            "reason": f"Live server unreachable: {exc}",
            "category_filter": category,
            "task_count": len(tasks),
            "summary": None,
            "tasks": [],
        }
    return {
        "status": "skipped_no_live_server",
        "mode": "live",
        "sample": normalized_sample,
        "base_url": url,
        "reason": "Live replay runner endpoint not yet wired; refusing to fake pass",
        "category_filter": category,
        "task_count": len(tasks),
        "summary": None,
        "tasks": [],
    }


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run Tower multi-agent golden benchmark evaluation.")
    parser.add_argument("--mode", choices=("mock", "live"), default="mock", help="Evaluation mode")
    parser.add_argument("--sample", choices=SAMPLE_MODES, default="all", help="Task subset: all (15) or core (5)")
    parser.add_argument("--baseline", default=None, help="Path to baseline JSON report/summary for regression gating")
    parser.add_argument("--save-baseline", default=None, help="Atomically save current report as a baseline JSON file")
    parser.add_argument("--record-latest", action="store_true", default=False,
                        help="Atomically persist compact latest baseline summary under <data_dir>/orchestration_baselines/golden_latest.json")
    parser.add_argument("--data-dir", default=None, help="Override data directory when --record-latest is set")
    parser.add_argument("--out", default=None, help="Optional path to write JSON report")
    parser.add_argument("--category", default=None, help="Filter golden tasks by category")
    parser.add_argument("--fixtures", default=str(DEFAULT_FIXTURES_PATH), help="Path to golden tasks JSON fixture")
    parser.add_argument("--base-url", default=None, help="Live Tower server base URL (for --mode live)")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    try:
        if args.mode == "live":
            report = run_live_evaluation(
                base_url=args.base_url,
                fixtures_path=args.fixtures,
                category=args.category,
                sample=args.sample,
            )
        else:
            report = run_mock_evaluation(
                fixtures_path=args.fixtures,
                category=args.category,
                sample=args.sample,
            )
    except ValueError as exc:
        report = {
            "status": "failed",
            "mode": args.mode,
            "sample": args.sample,
            "category_filter": args.category,
            "error": str(exc),
            "summary": summarize_results([]),
            "tasks": [],
        }
        rendered = json.dumps(report, ensure_ascii=False, indent=2)
        if args.out:
            _atomic_write_json(args.out, report)
        print(rendered)
        return 1

    exit_code = 0
    if args.mode == "mock" and (
        report.get("status") != "completed"
        or report["summary"]["total_tasks"] == 0
        or report["summary"]["failed_tasks"] > 0
    ):
        exit_code = 1

    if args.baseline:
        baseline_data = json.loads(Path(args.baseline).read_text(encoding="utf-8"))
        gate = evaluate_golden_regression(baseline_data, report)
        report["regression_gate"] = gate
        if not gate["gate_passed"]:
            exit_code = 1

    has_summary = isinstance(report.get("summary"), dict) and report["summary"].get("total_tasks", 0) > 0
    if args.save_baseline and has_summary:
        _atomic_write_json(args.save_baseline, report)

    if args.record_latest and has_summary:
        record_latest_baseline(
            report,
            data_dir=args.data_dir,
            sample=args.sample,
            gate_passed=(
                bool(report["regression_gate"]["gate_passed"])
                if "regression_gate" in report
                else (exit_code == 0)
            ),
        )

    rendered = json.dumps(report, ensure_ascii=False, indent=2)
    if args.out:
        _atomic_write_json(args.out, report)
    print(rendered)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
