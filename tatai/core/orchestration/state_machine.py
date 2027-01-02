"""One-step state transitions and evidence-first recovery, independent of executors."""
from __future__ import annotations

from .contracts import (AdvanceOutcome, ControlIntent, ControlIntentKind, DeliveryState,
                        NodeStatus, RecoveryAction, RecoveryDecision, ReviewPolicyTier,
                        RunStatus, SideEffectClass, StepReceipt, TaskKind, TaskNode)


_TERMINAL = {NodeStatus.COMPLETED, NodeStatus.FAILED, NodeStatus.BLOCKED, NodeStatus.CANCELED}
_SETTLED_OUTCOME_STATUS = {"failed": RunStatus.FAILED, "stopped": RunStatus.CANCELED,
                           "awaiting_async": RunStatus.AWAITING_ASYNC,
                           "paused_checkpoint": RunStatus.PAUSED}
_MACHINE_ASYNC_WAIT_KINDS = frozenset({"async_watch", "probe"})
_ACTIVE_NODE_STATUSES = frozenset({NodeStatus.PENDING, NodeStatus.RUNNING, NodeStatus.INTEGRATING})


def _require_run(store, run_id):
    run = store.get_run(run_id)
    if run is None:
        raise KeyError(run_id)
    return run


def _outcome(store, run_id, **kwargs):
    run = _require_run(store, run_id)
    return AdvanceOutcome(run_id, status=run.status, delivery_state=run.delivery_state, **kwargs)


def apply_control_intent(store, run_id, intent) -> AdvanceOutcome:
    if isinstance(intent, dict):
        intent = ControlIntent.from_dict(intent)
    if intent.run_id and intent.run_id != run_id:
        raise ValueError("intent belongs to another run")
    with store.transaction():
        _require_run(store, run_id)
        if any(e.event_kind == "intent_applied" and e.payload["intent_id"] == intent.intent_id
               for e in store.list_events(run_id)):
            return _outcome(store, run_id, applied=False, reason="already applied")
        payload = intent.payload
        if intent.kind == ControlIntentKind.DISPATCH:
            _dispatch(store, run_id, payload)
        elif intent.kind == ControlIntentKind.SUBMIT_RESULT:
            _submit(store, run_id, intent)
        elif intent.kind == ControlIntentKind.WAIT_OR_CONFIRM:
            _wait_or_confirm(store, run_id, intent)
        elif intent.kind == ControlIntentKind.CANCEL_OR_REPLAN:
            _cancel(store, run_id, payload)
        elif intent.kind == ControlIntentKind.PUBLISH_SPEC:
            spec = payload.get("spec", payload)
            if not isinstance(spec, dict):
                raise ValueError("spec must be an object")
            store.update_run(run_id, spec=spec)
        else:
            raise ValueError("unsupported intent")
        store.record_control_intent(run_id, intent)
        event = store.append_event(run_id, "intent_applied", {"intent_id": intent.intent_id,
                                   "kind": intent.kind.value}, intent.node_id or None)
        return _outcome(store, run_id, ready_nodes=select_ready_nodes(store, run_id), events=[event])


def _wait_or_confirm(store, run_id, intent):
    run = _require_run(store, run_id)
    meta = dict(run.meta)
    kind = str(intent.payload.get("kind") or "").strip().lower()
    if kind not in _MACHINE_ASYNC_WAIT_KINDS:
        meta.pop("pending_async_wait", None)
        store.update_run(run_id, status=RunStatus.AWAITING_HUMAN,
                         delivery_state=DeliveryState.PAUSED_NEEDS_HUMAN, meta=meta)
        return
    if run.delivery_state in {DeliveryState.PAUSED_NEEDS_HUMAN, DeliveryState.BLOCKED_BY_REVIEW}:
        raise ValueError("async wait blocked by unresolved safety gate")
    has_local_work = any(n.node_id != intent.node_id and n.status in _ACTIVE_NODE_STATUSES
                         for n in store.list_nodes(run_id))
    meta["pending_async_wait"] = dict(kind=kind, deferred=has_local_work,
        summary=str(intent.payload.get("summary") or ""), watch_id=str(intent.payload.get("watch_id") or ""))
    delivery = (DeliveryState.PREVIEW_PENDING_REVIEW if run.delivery_state == DeliveryState.PREVIEW_PENDING_REVIEW
                else DeliveryState.IN_PROGRESS)
    store.update_run(run_id, status=RunStatus.RUNNING if has_local_work else RunStatus.AWAITING_ASYNC,
                     delivery_state=delivery, meta=meta)


def resolve_wait_projection(wait_payloads, *, has_ready_delegations=False):
    """Compose waits with local dispatch; human confirmation always dominates."""
    if not wait_payloads:
        return {}
    for payload in wait_payloads:
        if str(payload.get("kind") or "").strip().lower() not in _MACHINE_ASYNC_WAIT_KINDS:
            summary = str(payload.get("summary") or "")
            return dict(design_confirm_requested=True, design_confirm_summary=summary,
                        step_status='waiting', step_progress=summary,
                        async_handoff=None, probe_directive=None, deferred_wait=None)
    payload = dict(wait_payloads[-1])
    if has_ready_delegations:
        return dict(deferred_wait=payload)
    summary = str(payload.get("summary") or "")
    out = dict(step_status='waiting', step_progress=summary, async_handoff=None, probe_directive=None)
    if str(payload.get("kind") or "").strip().lower() == 'probe':
        out['probe_directive'] = dict(command=payload['probe_command'], expect=payload.get('expect') or 'exit0',
            interval=int(payload.get('interval') or 30), timeout=int(payload.get('timeout') or 180),
            cmd_timeout=int(payload.get('cmd_timeout') or 20), label=str(payload.get('label') or summary or '探针等待'),
            baseline=str(payload.get('baseline') or ''))
    elif payload.get('watch_id'):
        out['async_handoff'] = dict(watch_id=payload['watch_id'], summary=summary)
    return out


def _dispatch(store, run_id, payload):
    run = _require_run(store, run_id)
    if run.delivery_state == DeliveryState.PAUSED_NEEDS_HUMAN:
        raise ValueError("dispatch blocked by unresolved safety gate")
    nodes = [TaskNode.from_dict(n) if isinstance(n, dict) else n
             for n in payload.get("nodes", [])]
    if not nodes:
        raise ValueError("dispatch requires nodes")
    for node in nodes:
        if node.status != NodeStatus.PENDING:
            raise ValueError("new nodes must be pending")
        if (node.side_effect_class == SideEffectClass.EXTERNAL_SIDE_EFFECT and
                not node.idempotency_key.strip()):
            raise ValueError("external side effect requires an idempotency key")
    store.add_nodes(run_id, nodes)
    meta = dict(run.meta)
    meta.pop("async_review_verdict", None)
    meta.pop("async_review_bypassed", None)
    meta.pop("review_findings", None)
    if isinstance(meta.get("pending_async_wait"), dict):
        meta["pending_async_wait"] = dict(meta["pending_async_wait"], deferred=True)
    store.update_run(run_id, status=RunStatus.RUNNING, delivery_state=DeliveryState.IN_PROGRESS, meta=meta)


def _submit(store, run_id, intent):
    payload = intent.payload
    receipt_data = payload.get("receipt", {})
    receipt = receipt_data if isinstance(receipt_data, StepReceipt) else StepReceipt.from_dict(receipt_data)
    node_id = intent.node_id or payload.get("node_id") or receipt.node_id
    node = store.get_node(node_id)
    if node is None or node.run_id != run_id:
        raise ValueError("result node outside run")
    if receipt.node_id and receipt.node_id != node_id:
        raise ValueError("receipt node mismatch")
    status = NodeStatus(payload.get("status", receipt.status))
    if status not in _TERMINAL | {NodeStatus.PAUSED_NEEDS_HUMAN}:
        raise ValueError("result must have a final or paused status")
    if node.status in _TERMINAL:
        raise ValueError("terminal node cannot accept another result")
    receipt.node_id, receipt.status = node_id, status
    changes = dict(status=status, receipt=receipt, error=payload.get("error", ""))
    if receipt.external_handle:
        changes["external_handle"] = receipt.external_handle
    store.update_node(node_id, **changes)
    store.append_event(run_id, "node_result", receipt.to_dict(), node_id)


def _cancel(store, run_id, payload):
    node_ids = payload.get("node_ids", [])
    for node_id in node_ids:
        node = store.get_node(node_id)
        if node is None or node.run_id != run_id:
            raise ValueError("cancel node outside run")
        if node.status not in _TERMINAL:
            store.update_node(node_id, status=NodeStatus.CANCELED)
    if payload.get("nodes"):
        _dispatch(store, run_id, payload)
    else:
        store.update_run(run_id, delivery_state=DeliveryState.IN_PROGRESS)


def select_ready_nodes(store, run_id):
    run = _require_run(store, run_id)
    if run.delivery_state in {DeliveryState.PAUSED_NEEDS_HUMAN, DeliveryState.BLOCKED_BY_REVIEW}:
        return []
    nodes = store.list_nodes(run_id)
    completed = {n.node_id for n in nodes if n.status == NodeStatus.COMPLETED}
    return [n for n in nodes if n.status == NodeStatus.PENDING and set(n.deps) <= completed]


def _review_passed(nodes):
    # Insertion order is the durable task-wave order. A later clean review
    # supersedes previous findings, but cannot approve a subsequent code wave.
    last_code = max((i for i, n in enumerate(nodes) if n.task_kind == TaskKind.CODE
                     and n.status != NodeStatus.CANCELED), default=-1)
    reviews = [n for n in nodes[last_code + 1:]
               if n.task_kind == TaskKind.REVIEW and n.status != NodeStatus.CANCELED]
    clean = [i for i, n in enumerate(reviews) if n.status == NodeStatus.COMPLETED
             and n.receipt is not None and n.receipt.verdict == "CLEAN"]
    return bool(clean) and all(n.status == NodeStatus.COMPLETED and n.receipt is not None
                              and n.receipt.verdict == "CLEAN" for n in reviews[clean[-1]:])


def _unresolved_failures(nodes):
    by_id = {n.node_id: n for n in nodes}
    unresolved = []
    for i, node in enumerate(nodes):
        if node.status not in {NodeStatus.FAILED, NodeStatus.BLOCKED}:
            continue
        later = nodes[i + 1:]
        if node.parent_node_id:
            parent = by_id.get(node.parent_node_id)
            if (parent and parent.status == NodeStatus.COMPLETED or any(
                    n.parent_node_id == node.parent_node_id and n.status == NodeStatus.COMPLETED
                    for n in later)):
                continue
            unresolved.append(node)
        elif not any(n.status == NodeStatus.COMPLETED and n.task_kind == node.task_kind
                     and n.role_id == node.role_id and n.scope == node.scope
                     and (node.side_effect_class != SideEffectClass.EXTERNAL_SIDE_EFFECT
                          or n.idempotency_key == node.idempotency_key) for n in later):
            unresolved.append(node)
    return unresolved


def propagate_upstream_failures(store, run_id) -> list[str]:
    canceled: list[str] = []
    with store.transaction():
        _require_run(store, run_id)
        changed = True
        while changed:
            changed = False
            nodes = store.list_nodes(run_id)
            by_id = {n.node_id: n for n in nodes}
            for node in nodes:
                if node.status != NodeStatus.PENDING:
                    continue
                failed_dep = next(
                    (dep for dep in node.deps
                     if dep in by_id and by_id[dep].status in {NodeStatus.FAILED, NodeStatus.BLOCKED, NodeStatus.CANCELED}),
                    None,
                )
                if failed_dep is None:
                    continue
                reason = ("upstream_blocked:" if by_id[failed_dep].status == NodeStatus.BLOCKED
                          else "upstream_failed:") + failed_dep
                receipt = StepReceipt(node_id=node.node_id, status=NodeStatus.CANCELED, summary=reason)
                store.update_node(node.node_id, status=NodeStatus.CANCELED, receipt=receipt, error=reason)
                store.append_event(run_id, "node_canceled",
                                   {"reason": reason, "failed_dep": failed_dep}, node.node_id)
                canceled.append(node.node_id)
                changed = True
    return canceled


def advance_run(store, run_id, *, review_tier=ReviewPolicyTier.FAST_PATH_EXEMPT):
    tier = ReviewPolicyTier(review_tier)
    with store.transaction():
        run = _require_run(store, run_id)
        propagate_upstream_failures(store, run_id)
        nodes = store.list_nodes(run_id)
        tiers = [ReviewPolicyTier.FAST_PATH_EXEMPT, ReviewPolicyTier.ASYNC_GATED_MERGE,
                 ReviewPolicyTier.SYNC_BLOCKING]
        if run.meta.get("async_review_bypassed") and tier == ReviewPolicyTier.FAST_PATH_EXEMPT:
            strongest = ReviewPolicyTier(run.meta.get("review_tier", tier.value))
        else:
            strongest = max([tier, ReviewPolicyTier(run.meta.get("review_tier", tier.value))] +
                            [n.review_tier for n in nodes], key=tiers.index)
        run = store.update_run(run_id, meta=dict(run.meta, review_tier=strongest.value))
        if run.delivery_state in {DeliveryState.PAUSED_NEEDS_HUMAN, DeliveryState.BLOCKED_BY_REVIEW}:
            return _outcome(store, run_id, reason="human or review gate")
        if any(n.status == NodeStatus.PAUSED_NEEDS_HUMAN for n in nodes):
            store.update_run(run_id, status=RunStatus.PAUSED,
                             delivery_state=DeliveryState.PAUSED_NEEDS_HUMAN)
            return _outcome(store, run_id, reason="paused node")
        if bool(run.meta.get("turn_settled")):
            _advance_settled(store, run_id, run, nodes, tier)
            return _outcome(store, run_id, reason="authoritative turn outcome")
        active_local = any(n.status in _ACTIVE_NODE_STATUSES for n in nodes)
        pending_wait = run.meta.get("pending_async_wait") if isinstance(run.meta.get("pending_async_wait"), dict) else None
        awaiting_async = (run.status == RunStatus.AWAITING_ASYNC or bool(pending_wait and not pending_wait.get("deferred"))) and not active_local
        delivery = (DeliveryState.PREVIEW_PENDING_REVIEW if run.delivery_state == DeliveryState.PREVIEW_PENDING_REVIEW
                    else DeliveryState.IN_PROGRESS)
        if awaiting_async and not bool(run.meta.get("turn_settled")):
            store.update_run(run_id, status=RunStatus.AWAITING_ASYNC, delivery_state=delivery)
        elif bool(run.meta.get("turn_lifecycle_managed")) and not bool(run.meta.get("turn_settled")):
            store.update_run(run_id, status=RunStatus.RUNNING, delivery_state=delivery)
        elif _unresolved_failures(nodes):
            store.update_run(run_id, status=RunStatus.FAILED, delivery_state=DeliveryState.IN_PROGRESS)
        elif nodes and all(n.status in _TERMINAL for n in nodes):
            _finish(store, run_id, run, nodes, tier)
        elif nodes:
            store.update_run(run_id, status=RunStatus.RUNNING, delivery_state=DeliveryState.IN_PROGRESS)
        else:
            store.update_run(run_id, status=RunStatus.PLANNING, delivery_state=DeliveryState.IN_PROGRESS)
        return _outcome(store, run_id, ready_nodes=select_ready_nodes(store, run_id))


def _finish(store, run_id, run, nodes, tier):
    # An already established gate cannot be bypassed by a caller's default tier.
    effective = ReviewPolicyTier(run.meta.get("review_tier", tier.value))
    meta = dict(run.meta, review_tier=effective.value)
    passed = _review_passed(nodes) or run.meta.get("async_review_verdict") == "CLEAN"
    if effective == ReviewPolicyTier.SYNC_BLOCKING and not passed:
        status, delivery = RunStatus.AWAITING_ASYNC, DeliveryState.IN_PROGRESS
    elif effective == ReviewPolicyTier.ASYNC_GATED_MERGE and not passed:
        status, delivery = RunStatus.COMPLETED, DeliveryState.PREVIEW_PENDING_REVIEW
    else:
        status, delivery = RunStatus.COMPLETED, DeliveryState.VERIFIED_DELIVERABLE
    store.update_run(run_id, status=status, delivery_state=delivery, meta=meta)


def _is_review_awaiting_async(run):
    return (run.status == RunStatus.AWAITING_ASYNC
            and run.meta.get("review_tier") == ReviewPolicyTier.SYNC_BLOCKING.value
            and not run.meta.get("pending_async_wait")
            and not (run.meta.get("turn_settled") and run.meta.get("turn_outcome") == "awaiting_async"))


def _advance_settled(store, run_id, run, nodes, tier):
    outcome = run.meta.get("turn_outcome")
    if outcome == "completed":
        if run.delivery_state == DeliveryState.PREVIEW_PENDING_REVIEW:
            store.update_run(run_id, status=RunStatus.COMPLETED)
        else:
            _finish(store, run_id, run, nodes, tier)
    elif outcome in _SETTLED_OUTCOME_STATUS:
        delivery = (DeliveryState.PREVIEW_PENDING_REVIEW if outcome == "awaiting_async"
                    and run.delivery_state == DeliveryState.PREVIEW_PENDING_REVIEW else DeliveryState.IN_PROGRESS)
        store.update_run(run_id, status=_SETTLED_OUTCOME_STATUS[outcome], delivery_state=delivery)


def _advance_review_release(store, run_id, original):
    advance_run(store, run_id)
    # Legacy non-managed, node-free review waits have no outer turn authority.
    # Only an explicitly released review wait can use this compatibility path.
    current = store.get_run(run_id)
    if (not original.meta.get("turn_settled") and not original.meta.get("turn_lifecycle_managed")
            and not store.list_nodes(run_id)
            and current.delivery_state not in {DeliveryState.PAUSED_NEEDS_HUMAN, DeliveryState.BLOCKED_BY_REVIEW}
            and (original.status in {RunStatus.COMPLETED, RunStatus.PAUSED}
                 or _is_review_awaiting_async(original))):
        store.update_run(run_id, status=RunStatus.COMPLETED, delivery_state=DeliveryState.VERIFIED_DELIVERABLE)
    return store.get_run(run_id)


def on_async_review_result(store, run_id, *, verdict, findings):
    if verdict not in {"CLEAN", "ALERT"}:
        raise ValueError("unsupported review verdict")
    if not isinstance(findings, list) or any(not isinstance(f, dict) for f in findings):
        raise ValueError("findings must be objects")
    if verdict == "CLEAN" and any(f.get("severity") in {"P0", "P1"} and not f.get("resolved") for f in findings):
        raise ValueError("clean review cannot contain severe findings")
    with store.transaction():
        run = _require_run(store, run_id)
        meta = dict(run.meta, async_review_verdict=verdict, review_findings=findings)
        meta.pop("async_review_bypassed", None)
        changes = {"meta": meta}
        release = (run.delivery_state in {DeliveryState.PREVIEW_PENDING_REVIEW, DeliveryState.BLOCKED_BY_REVIEW}
                   or _is_review_awaiting_async(run)) and run.delivery_state != DeliveryState.PAUSED_NEEDS_HUMAN
        if run.delivery_state != DeliveryState.PAUSED_NEEDS_HUMAN:
            if verdict == "ALERT":
                status = (_SETTLED_OUTCOME_STATUS[run.meta["turn_outcome"]]
                          if run.meta.get("turn_settled") and run.meta.get("turn_outcome") in {"failed", "stopped"}
                          else run.status if run.status in {RunStatus.FAILED, RunStatus.CANCELED} else RunStatus.PAUSED)
                changes.update(status=status, delivery_state=DeliveryState.BLOCKED_BY_REVIEW)
            elif release:
                changes["delivery_state"] = DeliveryState.IN_PROGRESS
                if not run.meta.get("turn_settled"):
                    changes["status"] = RunStatus.RUNNING
        store.append_event(run_id, "async_review_result", {"verdict": verdict, "findings": findings})
        result = store.update_run(run_id, **changes)
        if verdict == "CLEAN" and release:
            result = _advance_review_release(store, run_id, run)
        return result


def sync_async_review_state(store, run_id, *, status, verdict=None, findings=()):
    """Project review events onto the safety axis without re-deciding execution."""
    status = str(status or "").strip().lower()
    findings = list(findings)
    with store.transaction():
        run = _require_run(store, run_id)
        run = store.update_run(run_id, meta=dict(run.meta, async_review_status=status))
        if status in {"resolved", "dismissed"}:
            store.update_run(run_id, meta=dict(run.meta, review_human_resolved=True))
            return on_async_review_result(store, run_id, verdict="CLEAN", findings=[])
        if status == "alert" or (status == "clean" and verdict == "CLEAN"):
            severe = any(isinstance(f, dict) and f.get("severity") in {"P0", "P1"}
                         and not f.get("resolved") for f in findings)
            return on_async_review_result(store, run_id,
                verdict="ALERT" if status == "alert" or severe else "CLEAN", findings=findings)
        bypassed = status in {"cancelled", "canceled", "skipped", "error", "failed"} or status.startswith("skipped_")
        if bypassed:
            if (run.delivery_state in {DeliveryState.BLOCKED_BY_REVIEW, DeliveryState.PAUSED_NEEDS_HUMAN}
                    or run.meta.get("async_review_verdict") == "ALERT"):
                return run
            if run.delivery_state != DeliveryState.PREVIEW_PENDING_REVIEW and not _is_review_awaiting_async(run):
                return run
            meta = dict(run.meta, review_tier=ReviewPolicyTier.FAST_PATH_EXEMPT.value, async_review_bypassed=True)
            store.update_run(run_id, delivery_state=DeliveryState.IN_PROGRESS, meta=meta,
                             **({"status": RunStatus.RUNNING} if not run.meta.get("turn_settled") else {}))
            return _advance_review_release(store, run_id, run)
        if status in {"running", "pending", "queued"}:
            meta = dict(run.meta, review_tier=ReviewPolicyTier.ASYNC_GATED_MERGE.value)
            meta.pop("async_review_bypassed", None)
            changes = {"meta": meta}
            if (run.status not in {RunStatus.FAILED, RunStatus.CANCELED, RunStatus.PAUSED}
                    and run.delivery_state not in {DeliveryState.PAUSED_NEEDS_HUMAN, DeliveryState.BLOCKED_BY_REVIEW}
                    and (run.delivery_state == DeliveryState.VERIFIED_DELIVERABLE or _is_review_awaiting_async(run))):
                changes.update(status=RunStatus.COMPLETED, delivery_state=DeliveryState.PREVIEW_PENDING_REVIEW)
            return store.update_run(run_id, **changes)
        return run


def can_auto_merge_or_deploy(run):
    if run.delivery_state != DeliveryState.VERIFIED_DELIVERABLE:
        return False, run.delivery_state.value
    if run.status != RunStatus.COMPLETED:
        return False, run.status.value
    return True, "ok"


def plan_recovery(store, run_id, *, probe_fn):
    _require_run(store, run_id)
    decisions = []
    for node in store.list_nodes(run_id):
        if node.status not in {NodeStatus.RUNNING, NodeStatus.INTEGRATING}:
            continue
        try:
            evidence = probe_fn(node)
        except Exception:
            evidence = "unknown"
        decision = _recovery_decision(node, evidence)
        with store.transaction():
            # Probing may take time; do not overwrite a result submitted meanwhile.
            current = store.get_node(node.node_id)
            if current.status not in {NodeStatus.RUNNING, NodeStatus.INTEGRATING}:
                decisions.append(RecoveryDecision(node.node_id, RecoveryAction.NOOP, "already settled"))
                continue
            _apply_recovery(store, run_id, current, decision)
            store.append_event(run_id, "recovery_decision", decision.to_dict(), node.node_id)
        decisions.append(decision)
    return decisions


def _recovery_decision(node, evidence):
    if evidence == "completed":
        return RecoveryDecision(node.node_id, RecoveryAction.CLAIM_EXISTING, "completion confirmed")
    if node.side_effect_class == SideEffectClass.EXTERNAL_SIDE_EFFECT:
        if evidence == "not_started":
            return RecoveryDecision(node.node_id, RecoveryAction.DISPATCH_FRESH, "not started confirmed")
        return RecoveryDecision(node.node_id, RecoveryAction.PAUSE_FOR_HUMAN, "external result uncertain")
    rebuild = node.side_effect_class == SideEffectClass.LOCAL_ISOLATED_WRITE
    return RecoveryDecision(node.node_id, RecoveryAction.REPLAY_CLEAN,
                            "rebuild isolated copy" if rebuild else "safe idempotent replay", rebuild)


def _apply_recovery(store, run_id, node, decision):
    if decision.action == RecoveryAction.PAUSE_FOR_HUMAN:
        store.update_node(node.node_id, status=NodeStatus.PAUSED_NEEDS_HUMAN, error=decision.reason)
        store.update_run(run_id, status=RunStatus.PAUSED,
                         delivery_state=DeliveryState.PAUSED_NEEDS_HUMAN)
    elif decision.action == RecoveryAction.CLAIM_EXISTING:
        receipt = node.receipt or StepReceipt(node_id=node.node_id, summary="recovered completion",
                                             external_handle=node.external_handle,
                                             idempotency_key=node.idempotency_key)
        store.update_node(node.node_id, status=NodeStatus.COMPLETED, receipt=receipt, error="")
    else:
        store.update_node(node.node_id, status=NodeStatus.PENDING, receipt=None, error="")
