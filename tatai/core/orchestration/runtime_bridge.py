"""Production boundary: translate legacy execution into structured kernel contracts."""
from __future__ import annotations

from contextlib import closing
from functools import wraps
import inspect
import json
import os
from pathlib import Path
import tempfile
import threading
import uuid

from tatai import paths
from . import control_mcp, cow_worktree, policy, state_machine
from .contracts import (ControlIntent, DeliveryState, NodeStatus, RecoveryAction,
                        ReviewPolicyTier, RunRecord, RunStatus, SideEffectClass,
                        StepReceipt, TaskNode)
from .store import OrchestrationStore

_local = threading.local()
_lock = threading.RLock()


def _store(data_dir=None):
    return OrchestrationStore(Path(data_dir or paths.DATA_DIR) / 'orchestration.sqlite3')


def _latest_run(store, root_sid):
    # The legacy root keeps its current run handle; avoid another truth table.
    rows = store._db.execute('SELECT run_id FROM orch_runs WHERE root_session_id=? '
                             'ORDER BY created_at DESC LIMIT 1', (root_sid,)).fetchone()
    return store.get_run(rows[0]) if rows else None


def begin_step_control_session(root_sid, role_id, *, is_coordinator, node_id=None,
                               board_url=None, token_file=None, run_id=None):
    with _lock, closing(_store()) as store:
        run = store.get_run(run_id) if run_id else _latest_run(store, root_sid)
        if run is None:
            run = store.create_run(RunRecord(run_id or uuid.uuid4().hex, root_sid,
                                             coordinator_role=role_id if is_coordinator else ''))
        if is_coordinator and run.coordinator_role != role_id:
            store.update_run(run.run_id, coordinator_role=role_id)
        if not is_coordinator and node_id is None:
            node_id = uuid.uuid4().hex
            store.add_nodes(run.run_id, [TaskNode(node_id, role_id=role_id)])
        token = store.issue_step_token(run.run_id, node_id=node_id, role_id=role_id,
                                       is_coordinator=is_coordinator, ttl_seconds=14400)
    return {'TOWER_TEAM_STEP_TOKEN': token, 'TOWER_TEAM_RUN_ID': run.run_id,
            'TOWER_TEAM_NODE_ID': node_id or '',
            'TOWER_TEAM_IS_COORDINATOR': '1' if is_coordinator else '0',
            'TOWER_BOARD_URL': board_url or 'http://127.0.0.1:' + str(paths.PORT),
            'TOWER_BOARD_TOKEN_FILE': str(token_file or Path(paths.DATA_DIR) / 'token')}


def finish_step_control_session(step_token, run_id):
    with closing(_store()) as store:
        with store.transaction():
            store.revoke_step_token(step_token)
            return [ControlIntent.from_dict(e.payload) for e in store.list_events(run_id)
                    if e.event_kind == 'control_intent' and e.payload.get('step_token') == step_token]


def control_tools(step_token, *, data_dir=None):
    with closing(_store(data_dir)) as store:
        context = store.validate_step_token(step_token)
        if not context:
            raise PermissionError('Step token missing, expired or revoked')
        return {'tools': control_mcp.tools_for_context(is_team_session=True,
                           is_coordinator=context['is_coordinator'])}


def _translate(name, arguments, context):
    payload = dict(arguments)
    kind = name.removeprefix('tower_') if hasattr(name, 'removeprefix') else name[6:]
    kind = {'dispatch_tasks': 'dispatch'}.get(kind, kind)
    if kind == 'dispatch':
        tasks = arguments['tasks']
        ids = {t.get('id', str(i)): uuid.uuid4().hex for i, t in enumerate(tasks)}
        nodes = []
        for i, task in enumerate(tasks):
            node_id = ids[task.get('id', str(i))]
            deps = [ids.get(d, d) for d in task.get('depends_on', [])]
            nodes.append(TaskNode(node_id, deps=deps, task_kind=task['task_kind'],
                role_id=task.get('target_role', ''), scope=task.get('scope_paths', []),
                side_effect_class=task['side_effect_class'],
                idempotency_key=task.get('idempotency_key', '')).to_dict())
        payload['nodes'] = nodes
        payload['task_nodes'] = ids
    elif kind == 'submit_result':
        status = {'ok': 'completed', 'failed': 'failed', 'blocked': 'failed',
                  'waiting': 'running'}[arguments['status']]
        payload = {'status': status, 'receipt': StepReceipt(
            node_id=context['node_id'] or '', status=status, summary=arguments['summary'],
            verdict={'PASS': 'CLEAN', 'REVISE': 'ALERT'}.get(arguments.get('verdict'), ''),
            outputs=dict(arguments)).to_dict()}
    elif kind == 'publish_spec':
        payload = {'spec': dict(arguments)}
    return ControlIntent(kind, payload, run_id=context['run_id'], node_id=context['node_id'] or '',
                         role_id=context['role_id'], step_token=context['token'])


def invoke_control(step_token, name, arguments, *, data_dir=None):
    with closing(_store(data_dir)) as store:
        try:
            with store.transaction():
                context = store.validate_step_token(step_token)
                if not context:
                    raise PermissionError('Step token missing, expired or revoked')
                valid, result = control_mcp.validate_tool_call(name, arguments,
                    is_team_session=True, is_coordinator=context['is_coordinator'])
                if not valid:
                    return result
                intent = _translate(name, arguments, context)
                if intent.kind.value == 'submit_result' and intent.payload['status'] == 'running':
                    node = store.get_node(intent.node_id)
                    if not node or node.run_id != context['run_id'] or node.status not in (NodeStatus.PENDING, NodeStatus.RUNNING):
                        raise ValueError('Progress belongs to an inactive node')
                    store.update_node(node.node_id, status=NodeStatus.RUNNING,
                                      receipt=StepReceipt.from_dict(intent.payload['receipt']))
                    store.record_control_intent(context['run_id'], intent)
                    store.append_event(context['run_id'], 'intent_applied',
                        {'intent_id': intent.intent_id, 'kind': intent.kind.value}, intent.node_id)
                    outcome = state_machine.advance_run(store, context['run_id'])
                else:
                    outcome = state_machine.apply_control_intent(store, context['run_id'], intent)
                if intent.kind.value == 'submit_result':
                    state_machine.advance_run(store, context['run_id'])
                return {'ok': True, 'run_id': context['run_id'], 'intent_id': intent.intent_id,
                        'accepted_node_ids': [n['node_id'] for n in intent.payload.get('nodes', [])],
                        'delivery_state': outcome.delivery_state.value}
        except (ValueError, KeyError, TypeError) as exc:
            return {'ok': False, 'validation_errors': [{'path': 'arguments', 'message': str(exc)}]}


def current_control_env():
    return dict(getattr(_local, 'env', {}))


def call_with_control(function, *args, **kwargs):
    env = current_control_env()
    params = inspect.signature(function).parameters
    if env and ('orchestration_mcp_env' in params or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())):
        kwargs['orchestration_mcp_env'] = env
    return function(*args, **kwargs)


def finish_current_step():
    env = current_control_env()
    if not env:
        return []
    if not hasattr(_local, 'intents'):
        _local.intents = finish_step_control_session(env['TOWER_TEAM_STEP_TOKEN'], env['TOWER_TEAM_RUN_ID'])
    return _local.intents


def controlled_step(function):
    @wraps(function)
    def execute(*args, **kwargs):
        bound = inspect.signature(function).bind(*args, **kwargs).arguments
        from tatai.core import teams
        board, sid, cfg, role = (bound[k] for k in ('board', 'root_sid', 'team_cfg', 'role'))
        # Legacy mock executors retain their original protocol unless explicitly enabled.
        enabled = not callable(bound.get('worker_executor')) or cfg.get('orchestration_control_enabled')
        if not enabled:
            return function(*args, **kwargs)
        coordinator = bool(cfg.get('mode') != 'pipeline' and
            (bound.get('dynamic_controller') or bound.get('allow_delegation')) and
            (role['id'] in (teams.coordinator_role_id(cfg), teams.entry_role_id(cfg))
             or bound.get('dynamic_controller') and role.get('can_delegate')))
        run_id = sid + ':' + str(bound.get('root_req_id') or 'current')
        node_id = role.get('_orch_node_id') or uuid.uuid4().hex
        task_kind = role.get('action_mode') or ('review' if role.get('review_gate') else 'research')
        if task_kind not in ('research', 'plan', 'code', 'ops', 'review', 'integrate'):
            task_kind = 'plan'
        turn_seq = bound.get('turn_start_seq') or (teams.get_team_session(sid) or {}).get('state', {}).get('turn_start_seq', 0)
        with _lock, closing(_store()) as store:
            if not store.get_run(run_id):
                store.create_run(RunRecord(run_id, sid, coordinator_role=role['id'] if coordinator else '',
                    meta={'turn_seq': turn_seq}))
            if not store.get_node(node_id):
                store.add_nodes(run_id, [TaskNode(node_id, role_id=role['id'],
                    task_kind=task_kind, scope=list(bound.get('scope_paths') or []),
                    side_effect_class=classify_checkpoint_side_effect({}, role),
                    idempotency_key=role.get('idempotency_key') or node_id)])
            store.update_node(node_id, status=NodeStatus.RUNNING, role_id=role['id'],
                              task_kind=task_kind)
        previous = dict(_local.__dict__)
        _local.__dict__.clear()
        _local.env = begin_step_control_session(sid, role['id'], is_coordinator=coordinator,
                                                node_id=node_id, run_id=run_id)
        if getattr(board, 'token', None):
            _local.env['TOWER_BOARD_TOKEN'] = str(board.token)
        try:
            result = function(*args, **kwargs)
            intents = finish_current_step()
            with closing(_store()) as store:
                node = store.get_node(node_id)
                if node.status == NodeStatus.RUNNING:
                    meta = result.get('reply_meta') or {}
                    status = meta.get('step_status') or ('failed' if meta.get('worker_error')
                        or not result.get('clean_reply') else 'ok')
                    status = {'failed': NodeStatus.FAILED, 'blocked': NodeStatus.FAILED,
                              'waiting': NodeStatus.RUNNING}.get(status, NodeStatus.COMPLETED)
                    store.update_node(node_id, status=status, receipt=StepReceipt(node_id=node_id,
                        status=status, summary=result.get('clean_reply', ''),
                        verdict={'PASS': 'CLEAN', 'REVISE': 'ALERT'}.get(result.get('verdict'), '')))
                if result.get('changed_files') and task_kind != 'review':
                    run = store.get_run(run_id)
                    meta = dict(run.meta)
                    meta.pop('async_review_verdict', None)
                    store.update_run(run_id, meta=meta)
                from tatai.core import team_policy
                original = (teams.get_team_session(sid) or {}).get('state', {}).get('last_user_prompt') or ''
                tier = policy.classify_review_tier(result.get('changed_files', []),
                    explicit_review=team_policy.user_explicitly_requested_code_review(original),
                    auto_merge_or_deploy_planned=bool(cfg.get('auto_merge_or_deploy_planned')))
                # High-sensitivity / cross-module changes auto-pass without human confirmation;
                # delivery waits only when a real review job is scheduled or returned an alert.
                review = (teams.get_team_session(sid) or {}).get('state', {}).get('async_review_state') or {}
                active_review = review.get('status') in ('running', 'queued', 'pending') and (
                    not review.get('turn_seq') or review['turn_seq'] == turn_seq)
                if tier in ('async_gated_merge', 'sync_blocking'):
                    tier = 'async_gated_merge' if active_review else 'fast_path_exempt'
                state_machine.advance_run(store, run_id, review_tier=tier)
            result['orchestration_run_id'] = run_id
            with closing(_store()) as store:
                result['reply_meta']['delivery_state'] = store.get_run(run_id).delivery_state.value
            result['control_intents'] = [i.to_dict() for i in intents]
            return result
        finally:
            try:
                finish_current_step()
            finally:
                _local.__dict__.clear()
                _local.__dict__.update(previous)
    return execute


def project_control_intents(intents, cfg):
    from tatai.core import teams
    roles = teams.active_roles(cfg)
    out = dict(delegations=[], delegation_diagnostics=[], cancel_tasks=[], spec_text='',
               design_confirm_requested=False, design_confirm_summary='', step_status=None,
               step_progress='', verdict=None, verdict_reason='', async_handoff=None)
    for intent in intents:
        kind, payload = intent.kind.value, intent.payload
        if kind == 'dispatch':
            with closing(_store()) as store:
                ready = {n.node_id for n in state_machine.select_ready_nodes(store, intent.run_id)}
            for i, task in enumerate(payload['tasks']):
                nid = payload['task_nodes'][task.get('id', str(i))]
                if nid not in ready:
                    continue
                target = next((r for r in roles if task.get('target_role') in
                               (r['id'], r.get('mention'), '@' + r.get('mention', ''))), None)
                target = target or next((r for r in roles if r.get('action_mode') == task['task_kind']), None)
                if target is None:
                    out['delegation_diagnostics'].append({'reason': 'No capable role for structured task'})
                    continue
                target = dict(target, _orch_node_id=nid, action_mode=task['task_kind'],
                              side_effect_class=task['side_effect_class'])
                pmeta = {'slice': task.get('id', nid), 'scope': task.get('scope_paths', [])}
                out['delegations'].append((target, task['brief'], False, None, False,
                    task.get('verify_mode'), pmeta, {}))
        elif kind == 'submit_result':
            receipt = payload['receipt']
            output = receipt['outputs']
            out.update(step_status=output['status'], step_progress=output.get('progress', ''),
                       verdict=output.get('verdict'), verdict_reason=output['summary'])
        elif kind == 'publish_spec':
            out['spec_text'] = json.dumps(payload['spec'], ensure_ascii=False)
        elif kind == 'cancel_or_replan':
            with closing(_store()) as store:
                out['cancel_tasks'] = [store.get_node(n).role_id for n in payload['node_ids']
                                       if store.get_node(n)]
        elif kind == 'wait_or_confirm':
            out.update(step_status='waiting', step_progress=payload['summary'])
            if payload['kind'] == 'design_confirm':
                out.update(design_confirm_requested=True, design_confirm_summary=payload['summary'])
            elif payload.get('watch_id'):
                out['async_handoff'] = {'watch_id': payload['watch_id'], 'summary': payload['summary']}
    return out


def pending_control_delegations(cfg):
    env = current_control_env()
    if not env:
        return []
    with closing(_store()) as store:
        events = [ControlIntent.from_dict(e.payload) for e in store.list_events(env['TOWER_TEAM_RUN_ID'])
                  if e.event_kind == 'control_intent' and e.payload.get('kind') == 'dispatch']
    return project_control_intents(events, cfg)['delegations']


def prepare_parallel_write_slices(cwd, batch, *, root_session_id='', slices_root=None):
    plan = cow_worktree.plan_write_execution(cwd, len(batch))
    plan.update(slices=[], baseline=None, cwds=[cwd] * len(batch))
    if plan['mode'] != 'cow_isolated_slices':
        return plan
    root = slices_root or tempfile.mkdtemp(prefix='tower-parallel-')
    plan.update(slices_root=root, owned_root=slices_root is None)
    try:
        baseline = cow_worktree.capture_anonymous_baseline(cwd)
        plan['baseline'] = baseline
        for i in range(len(batch)):
            plan['slices'].append(cow_worktree.spawn_isolated_slice(baseline, slices_root=root,
                slice_id='slice-' + str(i), shared_readonly_dirs=('node_modules', '.venv')))
        plan['cwds'] = [s.slice_dir for s in plan['slices']]
        return plan
    except BaseException:
        finalize_parallel_write_slices(plan, apply=False)
        raise


def finalize_parallel_write_slices(plan, *, apply=True):
    baseline = plan.get('baseline')
    if not baseline:
        return {'ok': True, 'merged_files': [], 'conflicts': [], 'slice_changed_files': []}
    try:
        results = [cow_worktree.capture_slice_result(s) for s in plan['slices']] if apply else []
        outcome = cow_worktree.integrate_slices(baseline, results, apply_to_workspace=apply)
        return dict(ok=outcome.ok, merged_files=outcome.merged_files,
                    conflicts=outcome.conflicts, conflicting_slice_id=outcome.conflicting_slice_id,
                    slice_changed_files=[list(r.changed_files) for r in results])
    finally:
        cow_worktree.cleanup_slices(baseline, plan['slices'])
        if plan.get('owned_root'):
            try:
                Path(plan['slices_root']).rmdir()
            except OSError:
                pass  # Never recursively delete unrelated contents in the parent.


def classify_checkpoint_side_effect(checkpoint, role_spec):
    explicit = checkpoint.get('side_effect_class') or role_spec.get('side_effect_class')
    if explicit == SideEffectClass.EXTERNAL_SIDE_EFFECT.value:
        return SideEffectClass.EXTERNAL_SIDE_EFFECT
    roles = checkpoint.get('active_roles') or []
    if any(classify_checkpoint_side_effect({}, r) == SideEffectClass.EXTERNAL_SIDE_EFFECT for r in roles):
        return SideEffectClass.EXTERNAL_SIDE_EFFECT
    if explicit:
        return SideEffectClass(explicit)
    if (checkpoint.get('kind') in ('deploy', 'install', 'external_write', 'remote_change')
            or role_spec.get('action_mode') == 'ops' or role_spec.get('task_kind') == 'ops'):
        return SideEffectClass.EXTERNAL_SIDE_EFFECT
    return (SideEffectClass.LOCAL_ISOLATED_WRITE if role_spec.get('permission_mode') == 'write'
            else SideEffectClass.READ_ONLY_IDEMPOTENT)


def needs_external_recovery(root_sid, checkpoint, role_spec):
    if classify_checkpoint_side_effect(checkpoint, role_spec) == SideEffectClass.EXTERNAL_SIDE_EFFECT:
        return True
    db = Path(paths.DATA_DIR) / 'orchestration.sqlite3'
    if not db.exists():
        return False
    with closing(_store()) as store:
        run = _latest_run(store, root_sid)
        return bool(run and any(n.side_effect_class == SideEffectClass.EXTERNAL_SIDE_EFFECT
            and n.status in (NodeStatus.RUNNING, NodeStatus.INTEGRATING) for n in store.list_nodes(run.run_id)))


def evaluate_restart_recovery(root_sid, checkpoint, role_spec, *, probe_fn=None, data_dir=None):
    with closing(_store(data_dir)) as store:
        run = _latest_run(store, root_sid)
        if run is None:
            run = store.create_run(RunRecord(uuid.uuid4().hex, root_sid))
        running = [n for n in store.list_nodes(run.run_id)
                   if n.status in (NodeStatus.RUNNING, NodeStatus.INTEGRATING)]
        effect = classify_checkpoint_side_effect(checkpoint, role_spec)
        matching = any(n.side_effect_class == effect and (effect != SideEffectClass.EXTERNAL_SIDE_EFFECT
            or ((not checkpoint.get('external_handle') or n.external_handle == checkpoint['external_handle'])
                and (not checkpoint.get('idempotency_key') or n.idempotency_key == checkpoint['idempotency_key'])))
                       for n in running)
        if not running or (effect == SideEffectClass.EXTERNAL_SIDE_EFFECT and not matching):
            node = TaskNode(uuid.uuid4().hex, role_id=role_spec.get('id', ''), status=NodeStatus.RUNNING,
                side_effect_class=classify_checkpoint_side_effect(checkpoint, role_spec),
                idempotency_key=checkpoint.get('idempotency_key', ''),
                external_handle=checkpoint.get('external_handle', ''))
            store.add_nodes(run.run_id, [node])
        decisions = state_machine.plan_recovery(store, run.run_id, probe_fn=probe_fn or (lambda _: 'unknown'))
        paused = any(d.action == RecoveryAction.PAUSE_FOR_HUMAN for d in decisions)
        return {'safe_to_resume': not paused, 'reason': '外部操作结果不明，必须先人工核验真实回执' if paused else '',
                'decisions': [d.to_dict() for d in decisions]}


def _review_bypassed(status):
    return status in ('cancelled', 'canceled', 'skipped', 'error', 'failed') or str(status or '').startswith('skipped_')


def sync_async_review_result(root_sid, state, *, data_dir=None, run_id=None):
    db = Path(data_dir or paths.DATA_DIR) / 'orchestration.sqlite3'
    if not db.exists():
        return
    status = state.get('status')
    with closing(_store(data_dir)) as store:
        with store.transaction():
            run = store.get_run(run_id) if run_id else _latest_run(store, root_sid)
            if not run or (state.get('turn_seq') and run.meta.get('turn_seq') != state.get('turn_seq')):
                return
            human_resolved = status in ('resolved', 'dismissed')
            if human_resolved or _review_bypassed(status):
                meta = dict(run.meta, async_review_status=status)
                if human_resolved:
                    meta.update(async_review_verdict='CLEAN', review_findings=[], review_human_resolved=True)
                else:
                    meta.pop('async_review_verdict', None)
                    meta['review_tier'] = 'fast_path_exempt'
                changes = {'meta': meta}
                if run.delivery_state in (DeliveryState.BLOCKED_BY_REVIEW, DeliveryState.PREVIEW_PENDING_REVIEW):
                    changes.update(delivery_state=DeliveryState.IN_PROGRESS, status=RunStatus.RUNNING)
                elif run.status == RunStatus.AWAITING_ASYNC:
                    changes.update(status=RunStatus.RUNNING)
                store.update_run(run.run_id, **changes)
                state_machine.advance_run(store, run.run_id)
                nodes = store.list_nodes(run.run_id)
                if not nodes and run.status in (RunStatus.COMPLETED, RunStatus.PAUSED, RunStatus.AWAITING_ASYNC):
                    store.update_run(run.run_id, status=RunStatus.COMPLETED,
                                     delivery_state=DeliveryState.VERIFIED_DELIVERABLE)
                return
            verdict = 'CLEAN' if status == 'clean' and state.get('verdict') == 'CLEAN' else (
                'ALERT' if status == 'alert' else None)
            findings = state.get('findings') or []
            if verdict == 'CLEAN' and any(f.get('severity') in ('P0', 'P1') and not f.get('resolved') for f in findings):
                verdict = 'ALERT'
            if verdict and (run.meta.get('async_review_verdict') != verdict
                            or run.meta.get('review_findings') != findings):
                state_machine.on_async_review_result(store, run.run_id, verdict=verdict,
                                                       findings=[] if verdict == 'CLEAN' else findings)
                if verdict == 'CLEAN':
                    state_machine.advance_run(store, run.run_id)
            elif status in ('running', 'pending', 'queued'):
                meta = dict(run.meta, async_review_status=status, review_tier='async_gated_merge')
                changes = {'meta': meta}
                if run.delivery_state == DeliveryState.VERIFIED_DELIVERABLE or run.status == RunStatus.AWAITING_ASYNC:
                    changes.update(status=RunStatus.COMPLETED, delivery_state=DeliveryState.PREVIEW_PENDING_REVIEW)
                store.update_run(run.run_id, **changes)


def settle_review_schedule(root_sid, result):
    """Close the preview only against a real current-turn async job, never a promise."""
    from tatai.core import teams
    run_id = result.get('orchestration_run_id')
    if not run_id:
        return
    with closing(_store()) as store:
        run = store.get_run(run_id)
        if not run:
            return
    review = (teams.get_team_session(root_sid) or {}).get('state', {}).get('async_review_state') or {}
    if not review or (review.get('turn_seq') and review['turn_seq'] != run.meta.get('turn_seq')):
        review = {'status': 'skipped_not_scheduled'}
    sync_async_review_result(root_sid, review, run_id=run_id)


def closing_delivery_gate(result):
    run_id = result.get('orchestration_run_id')
    if not run_id:
        return True, ''
    with closing(_store()) as store:
        run = store.get_run(run_id)
        if not run:
            return False, '无法确认编排状态'
        if run.delivery_state in (DeliveryState.BLOCKED_BY_REVIEW, DeliveryState.PAUSED_NEEDS_HUMAN):
            return False, '存在待核验或审查阻塞，尚不可交付'
        return True, ''


def check_auto_merge_delivery_gate(root_session_id, *, data_dir=None):
    from tatai.core import teams
    try:
        info = teams.get_team_session(root_session_id, data_dir=data_dir) or {}
        state = info.get('state') or {}
        review = state.get('async_review_state') or {}
        current_turn_seq = state.get('turn_start_seq') or 0
        if review and review.get('turn_seq') and current_turn_seq and review['turn_seq'] != current_turn_seq:
            # Stale async_review_state from an earlier turn must not block the current turn;
            # unresolved P0/P1 alerts remain enforced via ledger entries below.
            review = {}
        if review and review.get('status') not in ('clean', 'resolved', 'dismissed') and not _review_bypassed(review.get('status')):
            return False, '异步审查未通过，禁止自动合回或部署'
        if review.get('status') not in ('resolved', 'dismissed') and any(f.get('severity') in ('P0', 'P1') and not f.get('resolved')
               for f in review.get('findings', []) if isinstance(f, dict)):
            return False, '存在未解决的 P0/P1 审查告警'
        if info:
            alerts = teams.list_ledger_entries(root_session_id, data_dir=data_dir)
            if any((e.get('meta') or {}).get('kind') == 'async_review_alert'
                   and (e.get('meta') or {}).get('status', 'open') not in ('resolved', 'dismissed')
                   and ((e.get('meta') or {}).get('severity') in ('P0', 'P1') or any(
                       f.get('severity') in ('P0', 'P1') for f in (e.get('meta') or {}).get('findings', [])
                       if isinstance(f, dict))) for e in alerts):
                return False, '存在未解决的 P0/P1 审查告警'
        db = Path(data_dir or paths.DATA_DIR) / 'orchestration.sqlite3'
        if not db.exists():
            return True, 'ok'
        sync_async_review_result(root_session_id, review, data_dir=data_dir)
        with closing(_store(data_dir)) as store:
            run = _latest_run(store, root_session_id)
            return state_machine.can_auto_merge_or_deploy(run) if run else (True, 'ok')
    except Exception:
        return False, '无法确认编排交付闸门状态，禁止自动合回或部署'
