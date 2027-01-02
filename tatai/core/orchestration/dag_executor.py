"""Fine-grained event-driven DAG executor with CoW parallel-write isolation."""
from __future__ import annotations

import concurrent.futures
from dataclasses import dataclass, field
import inspect
from pathlib import Path
import sys
import tempfile
import time
from typing import Any, Callable, Iterable, Optional

from . import cow_worktree, state_machine
from .contracts import (
    DeliveryState,
    NodeStatus,
    RunStatus,
    SideEffectClass,
    StepReceipt,
    TaskNode,
)

_TERMINAL = {NodeStatus.COMPLETED, NodeStatus.FAILED, NodeStatus.BLOCKED, NodeStatus.CANCELED}
_TELEMETRY_KEYS = (
    "started_at",
    "finished_at",
    "duration_ms",
    "input_tokens",
    "cached_input_tokens",
    "output_tokens",
    "model",
    "host",
    "attempt",
    "rotation_reason",
    "handoff_id",
)
_STATUS_MAP = {
    "ok": NodeStatus.COMPLETED,
    "completed": NodeStatus.COMPLETED,
    "failed": NodeStatus.FAILED,
    "blocked": NodeStatus.BLOCKED,
    "canceled": NodeStatus.CANCELED,
    "cancelled": NodeStatus.CANCELED,
    "paused_needs_human": NodeStatus.PAUSED_NEEDS_HUMAN,
}
_VERDICT_MAP = {"PASS": "CLEAN", "REVISE": "ALERT"}


@dataclass
class DagExecutionResult:
    run_status: RunStatus
    delivery_state: DeliveryState
    node_results: dict[str, Any] = field(default_factory=dict)
    completed_node_ids: list[str] = field(default_factory=list)
    failed_node_ids: list[str] = field(default_factory=list)
    blocked_node_ids: list[str] = field(default_factory=list)
    canceled_node_ids: list[str] = field(default_factory=list)
    merged_files: list[str] = field(default_factory=list)
    conflicts: list[str] = field(default_factory=list)
    conflicting_slice_id: str = ""
    slice_changed_files: dict[str, list[str]] = field(default_factory=dict)
    timeline: list[dict[str, Any]] = field(default_factory=list)
    integration: Optional[cow_worktree.IntegrationOutcome] = None

    @property
    def results(self) -> dict[str, Any]:
        return self.node_results


@dataclass
class _CowContext:
    baseline: Optional[cow_worktree.BaselineSnapshot] = None
    slices_root: str = ""
    owned_root: bool = False
    write_order: list[str] = field(default_factory=list)
    write_slices: dict[str, cow_worktree.IsolatedSlice] = field(default_factory=dict)
    slice_results: dict[str, cow_worktree.SliceResult] = field(default_factory=dict)
    slice_changed_files: dict[str, list[str]] = field(default_factory=dict)
    merged: bool = False
    integration: Optional[cow_worktree.IntegrationOutcome] = None
    pending_layers: list[list[str]] = field(default_factory=list)
    managed_ids: set[str] = field(default_factory=set)
    retired: list[tuple[cow_worktree.BaselineSnapshot, list[cow_worktree.IsolatedSlice]]] = field(default_factory=list)
    merged_files: list[str] = field(default_factory=list)
    serial_layer: bool = False


def _invoke_executor(fn: Callable[..., Any], node: TaskNode, work_dir: str) -> Any:
    try:
        params = list(inspect.signature(fn).parameters.values())
    except (TypeError, ValueError):
        return fn(node, cwd=work_dir)
    names = {p.name for p in params}
    has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params)
    positional = [
        p for p in params
        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    if "cwd" in names:
        return fn(node, cwd=work_dir)
    if "work_dir" in names:
        return fn(node, work_dir=work_dir)
    if has_var_kw:
        return fn(node, cwd=work_dir)
    if len(positional) >= 2:
        return fn(node, work_dir)
    return fn(node)


def _setup_cow_context(
    store,
    run_id: str,
    workspace_cwd: str,
    enable_cow_parallel_write: bool,
    slices_root: Optional[str],
    target_set: Optional[set[str]] = None,
) -> _CowContext:
    ctx = _CowContext()
    if not enable_cow_parallel_write or not workspace_cwd:
        return ctx
    nodes = store.list_nodes(run_id)
    by_id = {n.node_id: n for n in nodes}
    ctx.managed_ids = {
        n.node_id for n in nodes
        if n.side_effect_class == SideEffectClass.LOCAL_ISOLATED_WRITE and n.status not in _TERMINAL
        and (target_set is None or n.node_id in target_set)
    }
    remaining = set(ctx.managed_ids)
    while remaining:
        layer = [n.node_id for n in nodes if n.node_id in remaining
                 and not _write_ancestors(n.node_id, by_id, remaining)]
        if not layer:
            raise ValueError("Cyclic write dependencies")
        ctx.pending_layers.append(layer)
        remaining.difference_update(layer)
    ctx.owned_root = slices_root is None
    ctx.slices_root = slices_root or ""
    return ctx


def _start_write_layer(store, ctx: _CowContext, workspace_cwd: str) -> None:
    if ctx.baseline is not None:
        ctx.retired.append((ctx.baseline, list(ctx.write_slices.values())))
    ctx.baseline = None
    ctx.write_slices = {}
    ctx.slice_results = {}
    ctx.merged = False
    ctx.serial_layer = False
    ctx.write_order = ctx.pending_layers.pop(0)
    writers = [nid for nid in ctx.write_order if store.get_node(nid).status not in _TERMINAL]
    if not writers:
        return
    for nid in writers:
        store.update_node(nid, work_dir=workspace_cwd, base_tree_sha="")
    if len(writers) < 2:
        return
    plan = cow_worktree.plan_write_execution(workspace_cwd, len(writers))
    if plan.get("mode") != "cow_isolated_slices":
        ctx.serial_layer = True
        return
    if not ctx.slices_root:
        ctx.slices_root = tempfile.mkdtemp(prefix="tower-dag-cow-")
    ctx.baseline = cow_worktree.capture_anonymous_baseline(workspace_cwd)
    for idx, nid in enumerate(writers):
        isolated = cow_worktree.spawn_isolated_slice(
            ctx.baseline, slices_root=ctx.slices_root,
            slice_id="slice-" + str(len(ctx.retired)) + "-" + str(idx),
            shared_readonly_dirs=("node_modules", ".venv"),
        )
        ctx.write_slices[nid] = isolated
        store.update_node(nid, work_dir=isolated.slice_dir, base_tree_sha=ctx.baseline.baseline_tree)


def _cleanup_cow_context(ctx: _CowContext) -> None:
    batches = ctx.retired + ([(ctx.baseline, list(ctx.write_slices.values()))]
                             if ctx.baseline is not None else [])
    for baseline, slices in batches:
        cow_worktree.cleanup_slices(baseline, slices)
    if ctx.owned_root and ctx.slices_root:
        try:
            Path(ctx.slices_root).rmdir()
        except OSError:
            pass


def _write_ancestors(node_id: str, by_id: dict[str, TaskNode], write_ids: set[str]) -> set[str]:
    visited: set[str] = set()
    found: set[str] = set()
    stack = list(by_id[node_id].deps) if node_id in by_id else []
    while stack:
        dep = stack.pop()
        if dep in visited:
            continue
        visited.add(dep)
        if dep in write_ids:
            found.add(dep)
        elif dep in by_id:
            stack.extend(by_id[dep].deps)
    return found


def _resolve_node_cwd(
    node: TaskNode,
    by_id: dict[str, TaskNode],
    ctx: _CowContext,
    workspace_cwd: str,
) -> tuple[bool, str]:
    """Return (can_launch_now, cwd) for a ready node."""
    if node.node_id in ctx.managed_ids:
        if node.node_id not in ctx.write_order:
            return False, workspace_cwd
        if ctx.serial_layer and any(by_id[nid].status == NodeStatus.RUNNING
                                    for nid in ctx.write_order):
            return False, workspace_cwd
        return True, node.work_dir or workspace_cwd
    if ctx.baseline is None:
        return True, node.work_dir or workspace_cwd
    if node.node_id in ctx.write_slices:
        return True, ctx.write_slices[node.node_id].slice_dir
    ancestors = _write_ancestors(node.node_id, by_id, set(ctx.write_slices))
    if not ancestors:
        return True, node.work_dir or workspace_cwd
    if ctx.merged:
        if ctx.integration is not None and not ctx.integration.ok:
            return False, workspace_cwd
        return True, workspace_cwd
    if len(ancestors) == 1 and node.side_effect_class == SideEffectClass.READ_ONLY_IDEMPOTENT:
        only_writer = next(iter(ancestors))
        return True, ctx.write_slices[only_writer].slice_dir
    return False, workspace_cwd


def _parse_output(node_id: str, out: Any) -> tuple[NodeStatus, Optional[StepReceipt], str, dict[str, Any]]:
    if isinstance(out, StepReceipt):
        status = out.status
        error = str(out.meta.get("error") or (out.summary if status == NodeStatus.FAILED else ""))
        return status, out, error, {}
    if isinstance(out, dict):
        raw_status = out.get("status", "completed")
        if isinstance(raw_status, NodeStatus):
            status = raw_status
        else:
            status = _STATUS_MAP.get(str(raw_status or "completed").lower(), NodeStatus.COMPLETED)
        summary = str(out.get("summary") or "")
        raw_verdict = str(out.get("verdict") or "")
        verdict = _VERDICT_MAP.get(raw_verdict, raw_verdict)
        error = str(out.get("error") or (summary if status == NodeStatus.FAILED else ""))
        explicit = out.get("receipt")
        if isinstance(explicit, dict):
            explicit = StepReceipt.from_dict(explicit)
        elif not isinstance(explicit, StepReceipt):
            outputs = out.get("outputs") if isinstance(out.get("outputs"), dict) else {}
            findings = out.get("findings") if isinstance(out.get("findings"), list) else []
            explicit = StepReceipt(
                node_id=node_id,
                status=status,
                summary=summary,
                verdict=verdict,
                outputs=dict(outputs),
                findings=list(findings),
            )
        telem = dict(out.get("telemetry") or {})
        for key in _TELEMETRY_KEYS:
            if key not in telem and key in out:
                telem[key] = out[key]
        return status, explicit, error, telem
    summary = "" if out is None else str(out)
    receipt = StepReceipt(node_id=node_id, status=NodeStatus.COMPLETED, summary=summary)
    return NodeStatus.COMPLETED, receipt, "", {}


def _merge_missing_telemetry(existing: TaskNode, telem: dict[str, Any], t0: float, t1: float) -> dict[str, Any]:
    defaults: dict[str, Any] = {
        "started_at": float(telem.get("started_at") or t0),
        "finished_at": float(telem.get("finished_at") or t1),
        "duration_ms": (
            int(telem["duration_ms"])
            if isinstance(telem.get("duration_ms"), int) and telem["duration_ms"] >= 0
            else max(0, int(round((t1 - t0) * 1000)))
        ),
        "input_tokens": int(telem.get("input_tokens") or 0),
        "cached_input_tokens": int(telem.get("cached_input_tokens") or 0),
        "output_tokens": int(telem.get("output_tokens") or 0),
        "model": str(telem.get("model") or ""),
        "host": str(telem.get("host") or ""),
        "attempt": int(telem.get("attempt") or 1),
        "rotation_reason": str(telem.get("rotation_reason") or ""),
        "handoff_id": str(telem.get("handoff_id") or ""),
    }
    updates: dict[str, Any] = {}
    for key, val in defaults.items():
        cur = getattr(existing, key)
        if key == "attempt":
            if cur <= 1 and val > 1:
                updates[key] = val
        elif isinstance(cur, (int, float)):
            if cur == 0 and val != 0:
                updates[key] = val
        elif not cur and val:
            updates[key] = val
    return updates


def _settle_node(store, node_id: str, out: Any, t0: float, t1: float) -> NodeStatus:
    status, receipt, error, telem = _parse_output(node_id, out)
    with store.transaction():
        existing = store.get_node(node_id)
        if existing is None:
            return status
        telem_updates = _merge_missing_telemetry(existing, telem, t0, t1)
        if any(n.parent_node_id == node_id for n in store.list_nodes(existing.run_id)):
            telem_updates = {key: value for key, value in telem_updates.items()
                             if key in ('started_at', 'finished_at')}
        if existing.receipt is not None:
            final_status = existing.status if existing.status in _TERMINAL else status
            if existing.status == NodeStatus.COMPLETED and status in (NodeStatus.FAILED, NodeStatus.BLOCKED, NodeStatus.CANCELED):
                final_status = status
            if final_status != existing.status or existing.status not in _TERMINAL:
                telem_updates["status"] = final_status
                if error and not existing.error:
                    telem_updates["error"] = error
            merged_receipt = existing.receipt
            merged_receipt.status = final_status
            if receipt is not None:
                merged_receipt.outputs = dict(receipt.outputs, **merged_receipt.outputs)
            telem_updates["receipt"] = merged_receipt
            if telem_updates:
                store.update_node(node_id, **telem_updates)
            return final_status
        if receipt is not None:
            receipt.node_id = node_id
            receipt.status = status
        store.update_node(
            node_id,
            status=status,
            receipt=receipt,
            error=error,
            **telem_updates,
        )
        return status


def _cancel_pending_nodes(store, run_id: str, reason: str, canceled_ids: list[str],
                          only_ids: Optional[set[str]] = None) -> None:
    with store.transaction():
        for node in store.list_nodes(run_id):
            if node.status != NodeStatus.PENDING:
                continue
            if only_ids is not None and node.node_id not in only_ids:
                continue
            receipt = StepReceipt(node_id=node.node_id, status=NodeStatus.CANCELED, summary=reason)
            store.update_node(node.node_id, status=NodeStatus.CANCELED, receipt=receipt, error=reason)
            store.append_event(run_id, "node_canceled", {"reason": reason}, node.node_id)
            if node.node_id not in canceled_ids:
                canceled_ids.append(node.node_id)


def _cancel_superseded_pending(store, run_id: str, target_set: set[str]) -> None:
    """Settle abandoned waves atomically, preserving pending dependency ancestors."""
    with store.transaction():
        by_id = {n.node_id: n for n in store.list_nodes(run_id)}
        pending = {nid: n for nid, n in by_id.items() if n.status == NodeStatus.PENDING}
        keep_pending = set(target_set)
        stack = list(target_set)
        while stack:
            node = by_id.get(stack.pop())
            if node is not None:
                additions = (set(node.deps) & pending.keys()) - keep_pending
                keep_pending.update(additions)
                stack.extend(additions)
        _cancel_pending_nodes(store, run_id, "superseded_by_new_wave", [],
                              only_ids=pending.keys() - keep_pending)


def _record_upstream_cancellations(store, run_id, canceled_ids, target_set):
    canceled = state_machine.propagate_upstream_failures(store, run_id)
    _append_unique(canceled_ids, [nid for nid in canceled if target_set is None or nid in target_set])


def _maybe_integrate_slices(store, run_id: str, ctx: _CowContext, canceled_ids: list[str],
                            target_set: Optional[set[str]] = None) -> None:
    if not ctx.write_order or ctx.merged:
        return
    nodes = store.list_nodes(run_id)
    by_id = {n.node_id: n for n in nodes}
    if any(by_id[nid].status not in _TERMINAL for nid in ctx.write_order if nid in by_id):
        return
    if ctx.baseline is None:
        ctx.merged = True
        return
    if any(by_id[nid].status == NodeStatus.COMPLETED and nid not in ctx.slice_results
           for nid in ctx.write_slices):
        return  # A worker may publish its receipt before its future is drained.
    ordered = [ctx.slice_results[nid] for nid in ctx.write_order if nid in ctx.slice_results]
    ctx.integration = cow_worktree.integrate_slices(ctx.baseline, ordered, apply_to_workspace=True)
    ctx.merged = True
    if ctx.integration.ok:
        _append_unique(ctx.merged_files, ctx.integration.merged_files)
    if not ctx.integration.ok:
        write_set = set(ctx.write_slices)
        blocked = {
            n.node_id for n in nodes
            if n.status == NodeStatus.PENDING and _write_ancestors(n.node_id, by_id, write_set)
            and (target_set is None or n.node_id in target_set)
        }
        if blocked:
            _cancel_pending_nodes(store, run_id, "merge_conflict", canceled_ids, only_ids=blocked)


def _advance_write_layers(store, run_id, ctx, workspace_cwd, canceled_ids, target_set):
    _maybe_integrate_slices(store, run_id, ctx, canceled_ids, target_set)
    if ctx.integration is not None and not ctx.integration.ok:
        return
    # Canceled layers can be skipped without creating snapshots or launching workers.
    while ctx.pending_layers and (not ctx.write_order or ctx.merged):
        _start_write_layer(store, ctx, workspace_cwd)
        _maybe_integrate_slices(store, run_id, ctx, canceled_ids, target_set)


def _append_unique(target: list[str], items: list[str]) -> None:
    seen = set(target)
    for item in items:
        if item not in seen:
            target.append(item)
            seen.add(item)


def _is_interpreter_shutdown_error(exc: BaseException) -> bool:
    msg = str(exc).lower()
    return isinstance(exc, RuntimeError) and (
        "interpreter shutdown" in msg
        or "cannot schedule new futures" in msg
        or "cannot create new thread" in msg
        or "can't start new thread" in msg
    )


def execute_dag(
    store, run_id: str,
    executor_fn: Optional[Callable[..., Any]] = None,
    *,
    worker_fn: Optional[Callable[..., Any]] = None,
    workspace_cwd: str = "",
    enable_cow_parallel_write: bool = True,
    max_workers: int = 4, cancel_event=None,
    slices_root: Optional[str] = None,
    target_node_ids: Optional[Iterable[str]] = None,
) -> DagExecutionResult:
    fn = executor_fn if executor_fn is not None else worker_fn
    if not callable(fn):
        raise TypeError("execute_dag requires a callable executor_fn")
    target_set = None if target_node_ids is None else set(target_node_ids)
    if target_set is not None:
        _cancel_superseded_pending(store, run_id, target_set)
    completed_ids, failed_ids, blocked_ids = [], [], []
    canceled_ids: list[str] = []
    node_results: dict[str, Any] = {}
    timeline: list[dict[str, Any]] = []
    inflight: dict[concurrent.futures.Future, tuple[str, float, str]] = {}
    cancel_triggered = False
    ctx = _setup_cow_context(store, run_id, workspace_cwd, enable_cow_parallel_write, slices_root, target_set)
    try:
        if sys.is_finalizing():
            raise RuntimeError("cannot schedule new futures after interpreter shutdown")
        pool = concurrent.futures.ThreadPoolExecutor(max_workers=max(1, int(max_workers or 4)))
        wait_on_exit = True
        try:
            while True:
                _record_upstream_cancellations(store, run_id, canceled_ids, target_set)
                if cancel_event is not None and cancel_event.is_set():
                    cancel_triggered = True
                    _cancel_pending_nodes(store, run_id, "canceled", canceled_ids, only_ids=target_set)
                if not cancel_triggered:
                    _advance_write_layers(store, run_id, ctx, workspace_cwd, canceled_ids, target_set)
                    nodes = store.list_nodes(run_id)
                    by_id = {n.node_id: n for n in nodes}
                    running_ids = {nid for nid, _, _ in inflight.values()}
                    for ready in state_machine.select_ready_nodes(store, run_id):
                        if ready.node_id in running_ids or set(ready.deps) & running_ids or (target_set is not None and ready.node_id not in target_set):
                            continue
                        can_launch, node_cwd = _resolve_node_cwd(ready, by_id, ctx, workspace_cwd)
                        if not can_launch:
                            continue
                        if sys.is_finalizing():
                            wait_on_exit = False
                            raise RuntimeError("cannot schedule new futures after interpreter shutdown")
                        t0 = time.time()
                        store.update_node(ready.node_id, status=NodeStatus.RUNNING, started_at=t0)
                        try:
                            fut = pool.submit(_invoke_executor, fn, ready, node_cwd)
                        except RuntimeError as exc:
                            if _is_interpreter_shutdown_error(exc):
                                wait_on_exit = False
                            raise
                        inflight[fut] = (ready.node_id, t0, node_cwd)
                        running_ids.add(ready.node_id)
                        by_id[ready.node_id].status = NodeStatus.RUNNING
                if not inflight:
                    break
                done, _ = concurrent.futures.wait(
                    list(inflight.keys()), return_when=concurrent.futures.FIRST_COMPLETED
                )
                for fut in done:
                    nid, t0, node_cwd = inflight.pop(fut)
                    t1 = time.time()
                    try:
                        out = fut.result()
                    except Exception as exc:
                        if _is_interpreter_shutdown_error(exc) or sys.is_finalizing():
                            wait_on_exit = False
                            raise
                        out = {"status": "failed", "summary": str(exc), "error": str(exc)}
                    node_results[nid] = out
                    final_status = _settle_node(store, nid, out, t0, t1)
                    timeline.append({
                        "node_id": nid,
                        "started_at": t0,
                        "finished_at": t1,
                        "duration_ms": max(0, int(round((t1 - t0) * 1000))),
                        "status": final_status.value,
                        "cwd": node_cwd,
                    })
                    if final_status == NodeStatus.COMPLETED:
                        completed_ids.append(nid)
                        if nid in ctx.write_slices:
                            sr = cow_worktree.capture_slice_result(ctx.write_slices[nid])
                            ctx.slice_results[nid] = sr
                            ctx.slice_changed_files[nid] = list(sr.changed_files)
                    elif final_status == NodeStatus.CANCELED:
                        _append_unique(canceled_ids, [nid])
                    elif final_status == NodeStatus.BLOCKED:
                        blocked_ids.append(nid)
                    else:
                        failed_ids.append(nid)
                _record_upstream_cancellations(store, run_id, canceled_ids, target_set)
                state_machine.advance_run(store, run_id)
        finally:
            pool.shutdown(wait=wait_on_exit)
        if not cancel_triggered:
            _maybe_integrate_slices(store, run_id, ctx, canceled_ids, target_set)
        state_machine.advance_run(store, run_id)
        final_run = store.get_run(run_id)
    finally:
        _cleanup_cow_context(ctx)
    integration = ctx.integration
    return DagExecutionResult(
        run_status=final_run.status, delivery_state=final_run.delivery_state, node_results=node_results,
        completed_node_ids=completed_ids, failed_node_ids=failed_ids,
        blocked_node_ids=blocked_ids,
        canceled_node_ids=canceled_ids,
        merged_files=list(ctx.merged_files),
        conflicts=list(integration.conflicts) if integration and not integration.ok else [],
        conflicting_slice_id=integration.conflicting_slice_id if integration else "",
        slice_changed_files=dict(ctx.slice_changed_files),
        timeline=timeline,
        integration=integration,
    )
