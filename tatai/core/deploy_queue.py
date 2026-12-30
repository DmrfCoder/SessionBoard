"""First-principles serial deploy queue: one exclusive lock per repo, intent-first enqueue, zero silent drops.

Core invariants:
1. The sole purpose of a deploy session/runner is preventing concurrent writes/deploys to the same repository.
2. Async code review is strictly post-hoc alerting and never blocks merge or deploy enqueue/dispatch.
3. Explicit deploy/merge directives are always durably enqueued (intent-first), even if prior pauses cleared arming.
4. A single failed batch or conflicted branch immediately releases the repo lock and never blocks subsequent sessions.
5. Restart recovery re-queues pre-execution queued batches and settles confirmed install receipts instead of losing them.
"""
from __future__ import annotations

import time


_ACTIVE_HANDOFF_STATES = {'queued', 'started'}
_TERMINAL_QUEUE_MAP = {
    'queued': 'queued',
    'pending': 'queued',
    'merging': 'running',
    'started': 'running',
    'settled': 'done',
    'deployed': 'done',
    'blocked': 'failed',
    'failed': 'failed',
}


def has_active_handoff_launch(records, *, active_batch_id=None) -> bool:
    """Return True only when a record has a genuinely active deploy handoff launch."""
    for record in records or ():
        handoff = (record.get('meta') or {}).get('deploy_handoff') or {}
        if not handoff.get('launch_id'):
            continue
        if handoff.get('state') not in _ACTIVE_HANDOFF_STATES:
            continue
        batch_id = handoff.get('batch_id')
        if active_batch_id is not None and batch_id and batch_id != active_batch_id:
            continue
        return True
    return False


def reconcile_restarted_batch_decision(
    batch,
    *,
    receipt=None,
    script_alive=False,
    install_alive=False,
    can_reattach=False,
) -> str:
    """Choose deterministic restart action for an active deploy batch without in-memory runtime."""
    if can_reattach:
        return 'reattach'
    if (
        isinstance(receipt, dict)
        and receipt.get('status') == 'ok'
        and not script_alive
        and not install_alive
        and not batch.get('run_session_id')
    ):
        return 'settle_ok'
    if (
        batch.get('state') == 'queued'
        and not batch.get('started_at')
        and not batch.get('run_session_id')
        and not batch.get('deploy_script_pid')
    ):
        return 'requeue'
    return 'fail_release'


def requeue_interrupted_queued_batch(store, root, batch_id) -> bool:
    """Release a pre-execution queued batch interrupted by restart so FIFO dispatch replays it cleanly."""
    from tatai.core import worktree_integrator as integrator

    now = time.time()
    with store._write() as conn:
        row = integrator._read_integrator(store, conn, root)
        batch = integrator._active_batch(row) if row else None
        if (
            not batch
            or batch['batch_id'] != batch_id
            or batch.get('state') != 'queued'
            or batch.get('started_at')
            or batch.get('run_session_id')
            or batch.get('deploy_script_pid')
        ):
            return False
        batches = [
            {**item, 'state': 'superseded', 'completed_at': now, 'message': '服务重启时该批次尚未开始执行，已自动重新排队'}
            if item.get('batch_id') == batch_id else item
            for item in integrator._batches(row)
        ]
        meta = {**row['meta'], 'batches': batches}
        integrator._save_integrator(
            store, conn, row, meta=meta, status='idle', active_batch_id=None, active_run_session_id=None,
        )
        conn.execute(
            """DELETE FROM worktree_repo_leases WHERE repo_root=? AND holder_kind='deploy'
               AND holder_id=? AND acquired_at=?""",
            (root, batch_id, batch['lease_acquired_at']),
        )
        for source in batch.get('sources') or ():
            record_id = source.get('record_id')
            if not record_id:
                continue
            wt_raw = conn.execute(
                'SELECT * FROM session_worktrees WHERE session_id=?', (record_id,),
            ).fetchone()
            if not wt_raw:
                continue
            wt_rec = store._decode(wt_raw)
            wt_meta = dict(wt_rec.get('meta') or {})
            handoff = wt_meta.get('deploy_handoff') or {}
            if handoff.get('batch_id') == batch_id or handoff.get('launch_id') == batch.get('launch_id'):
                cleaned = {**handoff, 'state': 'queued', 'batch_id': None, 'batch_seq': None, 'launch_id': None}
                wt_meta = {**wt_meta, 'deploy_handoff': cleaned}
                store._update_in_tx(
                    conn, 'session_worktrees', record_id, store._encode({'meta': wt_meta}, store._WORKTREE_FIELDS), None,
                )
    return True


def ensure_completed_turn_armed(board, sid, *, request_id=None, record=None, store=None, turn_anchor=None) -> bool:
    """Recover only the current authorized turn's explicit delivery intent."""
    from tatai.core import worktree
    from tatai.web.handlers import worktree as handlers

    store = store or handlers.worktree_store(board)
    record = record or handlers.bound_worktree(board, sid)
    if (not record or not record.get('managed_by_tower')
            or record.get('status') not in worktree.AUTO_MERGE_STATUSES
            or handlers._record_sid(record) != sid
            or not handlers._auto_merge_enabled(board, record, store=store)):
        return False
    meta = record.get('meta') or {}
    ctx_anchor, ctx_req_id, is_internal_turn = handlers._handoff_turn_context(board, sid, record)
    with board.lock:
        followup = dict((getattr(board, 'followups', {}) or {}).get(sid) or {})
    if (is_internal_turn or meta.get('integration_conflict_job')
            or handlers.is_post_deploy_report_followup(followup)):
        return False
    if meta.get('auto_merge_armed') is True and not meta.get('auto_merge_internal'):
        return False
    effective_anchor = turn_anchor if turn_anchor is not None else ctx_anchor
    # Recovery authorization belongs only to the turn restored by that recovery.
    if meta.get('recovered_from') and (meta.get('recovered_at') or 0) < effective_anchor:
        return False
    turn_req = request_id or ctx_req_id
    probe_armed_at = effective_anchor - 0.001 if effective_anchor > 0 else (meta.get('auto_merge_armed_at') or 1.0)
    next_turn_key = f'request:{turn_req}' if turn_req else f'turn:{probe_armed_at}'
    existing_job = store.get_integration_job_by_turn(record['session_id'], next_turn_key)
    if existing_job and existing_job['state'] != 'pending':
        return False
    if not turn_req:
        latest_job = store.get_latest_integration_job(record['session_id'])
        if (latest_job and latest_job['state'] != 'pending'
                and effective_anchor <= (latest_job.get('created_at') or 0)):
            return False
    probe_record = {**record, 'meta': {**meta, 'auto_merge_armed_at': probe_armed_at, 'auto_merge_internal': False}}
    decision = handlers._read_agent_delivery_decision(board, sid, probe_record)
    if decision.get('action') not in {'deploy', 'merge'}:
        return False
    with handlers._auto_merge_metadata_lock(board):
        store.update_worktree_meta(record['session_id'], {
            'auto_merge_armed': True, 'auto_merge_armed_at': probe_armed_at,
            'auto_merge_internal': False, 'auto_merge_turn_key': None,
            'auto_merge_request_id': turn_req,
            'auto_deploy_armed': bool(decision['action'] == 'deploy'
                                      and handlers._auto_deploy_enabled(board, record, store=store)),
            'orchestration_delivery_blocker': None,
        })
    return True


def project_serial_queue_status(store, root) -> dict:
    """Return a simplified 4-state (queued/running/done/failed) view for a repo's serial deploy queue."""
    integrator_row = store.get_repo_integrator(root) or {}
    batches = (integrator_row.get('meta') or {}).get('batches') or []
    active_id = integrator_row.get('active_batch_id')
    active_batch = next((b for b in reversed(batches) if b.get('batch_id') == active_id), None) if active_id else None
    queued_jobs = store.list_integration_jobs(repo_root=root, state='queued')
    merged_deploy = store.list_integration_jobs(repo_root=root, state='merged', deploy_requested=True)
    queued_items = [
        {'job_id': j['job_id'], 'session_id': j['bound_session_id'], 'branch_name': j['branch_name'],
         'deploy_requested': bool(j['deploy_requested']), 'state': 'queued'}
        for j in [*queued_jobs, *[j for j in merged_deploy if (j.get('meta') or {}).get('state') not in {'blocked', 'dismissed'}]]
    ]
    recent = [
        {'batch_id': b.get('batch_id'), 'batch_seq': b.get('batch_seq'),
         'state': _TERMINAL_QUEUE_MAP.get(b.get('state'), 'failed'),
         'target_commit': b.get('target_commit'), 'message': b.get('message')}
        for b in batches[-5:]
    ]
    return {
        'repo_root': root,
        'lock_held': bool(store.get_repo_lease(root)),
        'running': ({
            'batch_id': active_batch['batch_id'],
            'batch_seq': active_batch.get('batch_seq'),
            'state': 'running',
            'target_commit': active_batch.get('target_commit'),
            'source_count': len(active_batch.get('sources') or ()),
        } if active_batch else None),
        'queued': queued_items,
        'recent': recent,
    }
