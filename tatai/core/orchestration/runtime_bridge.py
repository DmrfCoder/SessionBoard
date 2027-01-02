"""Production boundary: translate legacy execution into structured kernel contracts."""
from __future__ import annotations
from contextlib import closing, suppress
from functools import wraps
import inspect, json, tempfile, threading, time, uuid
from pathlib import Path
from tatai import paths
from . import context_store, control_mcp, cow_worktree, dag_executor, delegation_runtime, desktop_auth, policy, state_machine
from .contracts import (ControlIntent, DeliveryState, NodeStatus, RecoveryAction,
                        RunRecord, RunStatus, SideEffectClass, StepReceipt, TaskNode, ReviewPolicyTier)
from .store import OrchestrationStore
_local = threading.local()
_lock = threading.RLock()
def _db_path(data_dir=None): return Path(data_dir or paths.DATA_DIR) / 'orchestration.sqlite3'
def _store(data_dir=None): return OrchestrationStore(_db_path(data_dir))
def _latest_run(store, root_sid):
    row = store._db.execute('SELECT run_id FROM orch_runs WHERE root_session_id=? ORDER BY created_at DESC LIMIT 1', (root_sid,)).fetchone()
    return store.get_run(row[0]) if row else None
def _cancel_stale_runs(store, root_sid, keep_run_id, reason):
    rows = store._db.execute("SELECT run_id FROM orch_runs WHERE root_session_id=? AND status IN ('planning', 'running')", (root_sid,)).fetchall()
    cancelled = []
    for row in rows:
        if (run_id := row[0]) == keep_run_id:
            continue
        meta = dict(store.get_run(run_id).meta)
        meta.update({'superseded_by': keep_run_id} if keep_run_id else {'superseded_reason': reason})
        store.update_run(run_id, status=RunStatus.CANCELED, meta=meta)
        for node in store.list_nodes(run_id):
            if node.status in (NodeStatus.RUNNING, NodeStatus.PENDING):
                store.update_node(node.node_id, status=NodeStatus.CANCELED)
        cancelled.append(run_id)
    return cancelled
def cancel_stale_runs(root_sid, *, keep_run_id=None, reason='superseded', data_dir=None):
    if not _db_path(data_dir).exists():
        return []
    with _lock, closing(_store(data_dir)) as store, store.transaction():
        return _cancel_stale_runs(store, root_sid, keep_run_id, reason)
def begin_step_control_session(root_sid, role_id, *, is_coordinator, node_id=None,
                               board_url=None, token_file=None, run_id=None, conversation_ids=None, allow_submit_result=False):
    with _lock, closing(_store()) as store:
        run = store.get_run(run_id) if run_id else _latest_run(store, root_sid)
        if run is None:
            run = store.create_run(RunRecord(run_id or uuid.uuid4().hex, root_sid, coordinator_role=role_id if is_coordinator else ''))
        if is_coordinator and run.coordinator_role != role_id:
            store.update_run(run.run_id, coordinator_role=role_id)
        if not is_coordinator and node_id is None:
            node_id = uuid.uuid4().hex
            store.add_nodes(run.run_id, [TaskNode(node_id, role_id=role_id)])
        token = store.issue_step_token(run.run_id, node_id=node_id, role_id=role_id, is_coordinator=is_coordinator, ttl_seconds=14400, allow_submit_result=allow_submit_result)
    conv_ids = [c for c in (([root_sid] if is_coordinator else []) + list(conversation_ids or ()))
                if is_coordinator or (isinstance(c, str) and c.strip() != root_sid)]
    desktop_auth.register_active_conversation(conv_ids, token, is_coordinator=is_coordinator, role_id=role_id, run_id=run.run_id, ttl_seconds=14400, allow_submit_result=allow_submit_result)
    return {'TOWER_TEAM_STEP_TOKEN': token, 'TOWER_TEAM_RUN_ID': run.run_id, 'TOWER_TEAM_NODE_ID': node_id or '',
            'TOWER_TEAM_IS_COORDINATOR': '1' if is_coordinator else '0',
            'TOWER_TEAM_ALLOW_SUBMIT_RESULT': '1' if allow_submit_result else '0',
            'TOWER_BOARD_URL': board_url or 'http://127.0.0.1:' + str(paths.PORT),
            'TOWER_BOARD_TOKEN_FILE': str(token_file or Path(paths.DATA_DIR) / 'token')}
def finish_step_control_session(step_token, run_id):
    desktop_auth.unregister_step_token(step_token)
    with closing(_store()) as store, store.transaction():
        store.revoke_step_token(step_token)
        return [ControlIntent.from_dict(e.payload) for e in store.list_events(run_id)
                if e.event_kind == 'control_intent' and e.payload.get('step_token') == step_token]
def control_tools(step_token, *, data_dir=None):
    with closing(_store(data_dir)) as store:
        context = store.validate_step_token(step_token)
        if not context: raise PermissionError('Step token missing, expired or revoked')
        return {'tools': control_mcp.tools_for_context(is_team_session=True, is_coordinator=context['is_coordinator'], allow_submit_result=bool(context.get('allow_submit_result')))}
def _translate(name, arguments, context):
    payload = dict(arguments)
    kind = name.removeprefix('tower_') if hasattr(name, 'removeprefix') else name[6:]
    kind = {'dispatch_tasks': 'dispatch'}.get(kind, kind)
    if kind == 'dispatch':
        nodes, ids, keys = delegation_runtime.build_dispatch_payload(arguments['tasks'])
        payload['nodes'] = nodes
        payload['task_nodes'] = ids
        payload['task_keys'] = keys
    elif kind == 'submit_result':
        status = {'ok': 'completed', 'failed': 'failed', 'blocked': 'blocked',
                  'waiting': 'running'}[arguments['status']]
        payload = {'status': status, 'receipt': StepReceipt(
            node_id=context['node_id'] or '', status=status, summary=arguments['summary'],
            verdict={'PASS': 'CLEAN', 'REVISE': 'ALERT'}.get(arguments.get('verdict'), ''),
            outputs=dict(arguments)).to_dict()}
    elif kind == 'publish_spec':
        payload = {'spec': dict(arguments)}
    return ControlIntent(kind, payload, run_id=context['run_id'], node_id=context['node_id'] or '',
                         role_id=context['role_id'], step_token=context['token'])
def _invoke_context_tool(store, name, arguments, context):
    run = store.get_run(context['run_id'])
    if not run: raise PermissionError('Run not found for step token')
    if name == 'tower_read_context':
        data = context_store.read_context(store, run.root_session_id, kind=arguments['kind'],
            handoff_id=arguments.get('handoff_id', ''), node_id=arguments.get('node_id', ''),
            run_id=arguments.get('run_id', ''), limit=int(arguments.get('limit') or 20))
        return {'ok': True, 'run_id': context['run_id'], **data}
    bb = context_store.update_blackboard(store, run.root_session_id, dict(arguments), updated_by=context['role_id'])
    store.append_event(context['run_id'], 'blackboard_updated',
        {'version': bb['version'], 'keys': sorted(arguments.keys()), 'updated_by': context['role_id']}, context['node_id'] or '')
    return {'ok': True, 'run_id': context['run_id'], 'version': bb['version'], 'blackboard': bb}
def invoke_control(step_token, name, arguments, *, data_dir=None):
    with closing(_store(data_dir)) as store:
        try:
            with store.transaction():
                context = store.validate_step_token(step_token)
                if not context: raise PermissionError('Step token missing, expired or revoked')
                task_kind = ''
                if not context['is_coordinator'] and context.get('node_id'):
                    node = store.get_node(context['node_id'])
                    task_kind = node.task_kind.value if node else ''
                valid, result = control_mcp.validate_tool_call(name, arguments,
                    is_team_session=True, is_coordinator=context['is_coordinator'], task_kind=task_kind, allow_submit_result=bool(context.get('allow_submit_result')))
                if not valid: return result
                if name == 'tower_dispatch_tasks' and any(t.get('handoff_steward') is True or t.get('escalate') is True for t in arguments.get('tasks') or ()):
                    from tatai.core import team_policy
                    run_ref = store.get_run(context['run_id'])
                    if run_ref and (admit_err := team_policy.validate_dispatch_handoff_admission(store, run_ref.root_session_id, context['run_id'], context['role_id'], arguments['tasks'], data_dir=data_dir)):
                        return admit_err
                if name in ('tower_read_context', 'tower_update_blackboard'): return _invoke_context_tool(store, name, arguments, context)
                intent = _translate(name, arguments, context)
                if intent.kind.value == 'submit_result' and intent.payload['status'] == 'running':
                    node = store.get_node(intent.node_id)
                    if not node or node.run_id != context['run_id'] or node.status not in (NodeStatus.PENDING, NodeStatus.RUNNING):
                        raise ValueError('Progress belongs to an inactive node')
                    store.update_node(node.node_id, status=NodeStatus.RUNNING, receipt=StepReceipt.from_dict(intent.payload['receipt']))
                    store.record_control_intent(context['run_id'], intent)
                    store.append_event(context['run_id'], 'intent_applied', {'intent_id': intent.intent_id, 'kind': intent.kind.value}, intent.node_id)
                    outcome = state_machine.advance_run(store, context['run_id'])
                else: outcome = state_machine.apply_control_intent(store, context['run_id'], intent)
                if intent.kind.value == 'submit_result': state_machine.advance_run(store, context['run_id'])
                elif intent.kind.value == 'publish_spec':
                    run = store.get_run(context['run_id'])
                    if run: context_store.sync_spec_to_blackboard(store, run.root_session_id, arguments, updated_by=context['role_id'])
                run = store.get_run(context['run_id'])
                states = ({'dispatch_state': 'queued_not_started', 'ready_node_ids': [n.node_id for n in outcome.ready_nodes]} if intent.kind.value == 'dispatch' else
                    {'wait_state': 'awaiting_human' if outcome.status == RunStatus.AWAITING_HUMAN else 'deferred_for_dispatch' if (run.meta.get('pending_async_wait') or {}).get('deferred') else 'awaiting_async'} if intent.kind.value == 'wait_or_confirm' else {})
                return {'ok': True, 'run_id': context['run_id'], 'intent_id': intent.intent_id, 'run_status': outcome.status.value, **states,
                        'accepted_node_ids': [n['node_id'] for n in intent.payload.get('nodes', [])],
                        'delivery_state': outcome.delivery_state.value}
        except (ValueError, KeyError, TypeError) as exc:
            return {'ok': False, 'validation_errors': [{'path': 'arguments', 'message': str(exc)}]}
def record_handoff_pack(root_sid, *, data_dir=None, **kwargs):
    with _lock, closing(_store(data_dir)) as store:
        return context_store.write_handoff_pack(store, root_sid, artifacts_root=Path(data_dir or paths.DATA_DIR) / 'orchestration_artifacts', **kwargs)
def clear_blackboard_contract(root_sid, *, data_dir=None):
    if not _db_path(data_dir).exists(): return None
    with _lock, closing(_store(data_dir)) as store: return context_store.clear_blackboard_contract(store, root_sid)
def get_blackboard_context(root_sid, *, data_dir=None, min_spec_updated_at=0.0, run_id=''):
    empty = {'published_spec_run_id': '', 'published_spec_from_current_run': False}
    if not _db_path(data_dir).exists():
        return {'version': 0, 'text': '', 'blackboard': None, 'published_spec': None, **empty}
    with closing(_store(data_dir)) as store:
        bb = context_store.get_blackboard(store, root_sid)
        res = {}
        if run_id:
            with suppress(KeyError):
                res = context_store.read_published_spec(store, root_sid, run_id=run_id)
        current = bool(res.get('spec'))
        if not current:
            res = context_store.read_published_spec(store, root_sid, active_only=True, min_updated_at=min_spec_updated_at)
    return {'version': int(bb.get('version') or 0), 'text': context_store.format_blackboard_prompt(bb),
            'blackboard': bb, 'published_spec': res.get('spec') or None,
            'published_spec_run_id': run_id if current else res.get('run_id') or '',
            'published_spec_from_current_run': current}
_extract_node_telemetry = delegation_runtime.extract_node_telemetry
def current_control_env(): return dict(getattr(_local, 'env', {}))
def call_with_control(function, *args, **kwargs):
    env = current_control_env()
    params = inspect.signature(function).parameters
    if env and ('orchestration_mcp_env' in params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())):
        kwargs['orchestration_mcp_env'] = env
    return function(*args, **kwargs)
def _resolve_control_channel(intents, result, used_desktop):
    if intents: return 'desktop_mcp' if used_desktop else 'cli_mcp'
    res = result if isinstance(result, dict) else {}
    meta = res.get('reply_meta') if isinstance(res.get('reply_meta'), dict) else {}
    legacy_keys = ('delegations', 'verdict', 'step_status', 'async_handoff', 'probe_directive', 'design_confirm_requested')
    return 'legacy_tags' if (any(res.get(k) for k in legacy_keys) or meta.get('step_status') or meta.get('verdict')) else 'none'
def finish_current_step():
    env = current_control_env()
    if not env: return []
    if not hasattr(_local, 'intents'):
        token = env['TOWER_TEAM_STEP_TOKEN']
        _local.used_desktop_mcp = desktop_auth.used_desktop_mcp(token)
        _local.intents = finish_step_control_session(token, env['TOWER_TEAM_RUN_ID'])
    return _local.intents
def _step_conversation_ids(board, sid, role, bound, team_info, *, is_coordinator=False):
    sessions = getattr(board, 'sessions', None) or {}
    root_native = (sessions.get(sid) or {}).get('native_session_id') if isinstance(sid, str) and isinstance(sessions.get(sid), dict) else None
    worker = ((team_info or {}).get('workers') or {}).get(role.get('id'))
    ids = ([sid, root_native] if is_coordinator else []) + [bound.get('worker_session_id'),
        role.get('worker_session_id'), role.get('native_session_id')]
    if isinstance(worker, dict):
        ids.extend((worker.get('worker_session_id'), worker.get('native_session_id')))
    ids.extend(t['native_session_id'] for k in list(ids)
               if isinstance(k, str) and isinstance((t := sessions.get(k)), dict) and t.get('native_session_id'))
    excluded = set() if is_coordinator else {x.strip() for x in (sid, root_native) if isinstance(x, str) and x.strip()}
    return [x for x in ids if isinstance(x, str) and x.strip() and x.strip() not in excluded]
def controlled_step(function):
    @wraps(function)
    def execute(*args, **kwargs):
        bound = inspect.signature(function).bind(*args, **kwargs).arguments
        from tatai.core import teams
        board, sid, cfg, role = (bound[k] for k in ('board', 'root_sid', 'team_cfg', 'role'))
        enabled = not callable(bound.get('worker_executor')) or cfg.get('orchestration_control_enabled')
        if not enabled:
            return function(*args, **kwargs)
        coordinator = bool(not teams.is_manual_only_role(role) and cfg.get('mode') != 'pipeline' and
            (bound.get('dynamic_controller') or bound.get('allow_delegation')) and
            (role['id'] in (teams.coordinator_role_id(cfg), teams.entry_role_id(cfg))
             or bound.get('dynamic_controller') and role.get('can_delegate')))
        run_id = sid + ':' + str(bound.get('root_req_id') or 'current')
        node_id = role.get('_orch_node_id') or uuid.uuid4().hex
        task_kind = role.get('action_mode') or ('review' if role.get('review_gate') else 'research')
        if task_kind not in ('research', 'plan', 'code', 'ops', 'review', 'integrate'):
            task_kind = 'plan'
        team_info = teams.get_team_session(sid) or {}
        is_steward = bool(bound.get('dynamic_controller') and cfg.get('mode') != 'pipeline' and
            teams.is_execution_steward_role(cfg, team_info.get('state'), role['id']))
        if is_steward: coordinator = True
        turn_seq = bound.get('turn_start_seq') or team_info.get('state', {}).get('turn_start_seq', 0)
        started_at = time.time()
        with _lock, closing(_store()) as store:
            run_id, node_id = store.prepare_step_node(sid, run_id,
                explicit_run_id=str(role.get('_orch_run_id') or '').strip(), requested_node_id=node_id,
                role_id=role['id'], coordinator=coordinator, turn_seq=turn_seq,
                parent_node_id=str(role.get('_orch_parent_node_id') or '').strip() or None,
                task_kind=task_kind, scope=bound.get('scope_paths') or (),
                side_effect_class=classify_checkpoint_side_effect({}, role),
                idempotency_key=role.get('idempotency_key') or node_id,
                session_mode=str(bound.get('session_mode') or role.get('_orch_session_mode') or 'auto'),
                cancel_stale_fn=lambda st, root, run: _cancel_stale_runs(st, root, run, 'superseded'),
                started_at=started_at, model=str(role.get('model') or ''),
                host=str(role.get('host') or ''), handoff_id=str(role.get('_orch_handoff_id') or ''))
            run = store.get_run(run_id)
            if 'turn_lifecycle_managed' not in run.meta:
                store.update_run(run_id, meta=dict(run.meta, turn_lifecycle_managed=True, turn_settled=False))
        previous = dict(_local.__dict__)
        _local.__dict__.clear()
        conv_ids = _step_conversation_ids(board, sid, role, bound, team_info, is_coordinator=coordinator)
        _local.env = begin_step_control_session(sid, role['id'], is_coordinator=coordinator, node_id=node_id, run_id=run_id, conversation_ids=conv_ids, allow_submit_result=is_steward)
        if getattr(board, 'token', None):
            _local.env['TOWER_BOARD_TOKEN'] = str(board.token)
        try:
            result = function(*args, **kwargs)
            finished_at = time.time()
            telemetry = _extract_node_telemetry(result, role, started_at, finished_at)
            intents = finish_current_step()
            telemetry['control_channel'] = _resolve_control_channel(intents, result, getattr(_local, 'used_desktop_mcp', False))
            with closing(_store()) as store:
                node = store.get_node(node_id)
                if node.status == NodeStatus.RUNNING:
                    meta = result.get('reply_meta') or {}
                    raw_st = meta.get('step_status') or ('failed' if meta.get('worker_error') or not result.get('clean_reply') else 'ok')
                    status = {'failed': NodeStatus.FAILED, 'blocked': NodeStatus.BLOCKED, 'waiting': NodeStatus.RUNNING}.get(raw_st, NodeStatus.COMPLETED)
                    if coordinator and raw_st == 'waiting': status = NodeStatus.COMPLETED
                    if node.receipt is not None and (node.receipt.verdict or node.receipt.outputs):
                        node.receipt.status = status
                        store.update_node(node_id, status=status, receipt=node.receipt, **telemetry)
                    else:
                        raw_v = result.get('verdict')
                        verdict = {'PASS': 'CLEAN', 'REVISE': 'ALERT'}.get(raw_v, raw_v if raw_v in ('CLEAN', 'ALERT') else '')
                        receipt = StepReceipt(node_id=node_id, status=status, summary=result.get('clean_reply', ''), verdict=verdict)
                        store.update_node(node_id, status=status, receipt=receipt, **telemetry)
                else:
                    store.update_node(node_id, **telemetry)
                if result.get('changed_files') and task_kind != 'review':
                    run = store.get_run(run_id)
                    meta = dict(run.meta)
                    meta.pop('async_review_verdict', None)
                    meta.pop('async_review_bypassed', None)
                    store.update_run(run_id, meta=meta)
                from tatai.core import team_policy
                original = (teams.get_team_session(sid) or {}).get('state', {}).get('last_user_prompt') or ''
                tier = policy.classify_review_tier(result.get('changed_files', []),
                    explicit_review=team_policy.user_explicitly_requested_code_review(original),
                    auto_merge_or_deploy_planned=bool(cfg.get('auto_merge_or_deploy_planned')))
                # High-sensitivity/cross-module changes auto-pass unless a review job is active or alerted.
                review = (teams.get_team_session(sid) or {}).get('state', {}).get('async_review_state') or {}
                active_review = review.get('status') in ('running', 'queued', 'pending') and (
                    not review.get('turn_seq') or review['turn_seq'] == turn_seq)
                if tier in ('async_gated_merge', 'sync_blocking'):
                    tier = 'async_gated_merge' if active_review else 'fast_path_exempt'
                state_machine.advance_run(store, run_id, review_tier=tier)
                delivery_state = store.get_run(run_id).delivery_state.value
            result['orchestration_run_id'] = run_id
            result['orchestration_node_id'] = node_id
            result['reply_meta']['delivery_state'] = delivery_state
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
    roles, auto_roles = teams.active_roles(cfg), teams.delegatable_roles(cfg)
    out = dict(delegations=[], dag_nodes=[], has_dependencies=False, delegation_diagnostics=[],
               cancel_tasks=[], spec_text='', design_confirm_requested=False, design_confirm_summary='',
               step_status=None, step_progress='', verdict=None, verdict_reason='', async_handoff=None, probe_directive=None)
    canceled, wait_payloads = set(), []
    for intent in intents:
        kind, payload = intent.kind.value, intent.payload
        if kind == 'dispatch':
            with closing(_store()) as store:
                ready = {n.node_id for n in state_machine.select_ready_nodes(store, intent.run_id)}
            referenced = {dep for task in payload['tasks'] for dep in task.get('depends_on', [])}
            for i, task in enumerate(payload['tasks']):
                tid = (payload.get('task_keys') or [t.get('id', str(j)) for j, t in enumerate(payload['tasks'])])[i]
                nid = payload['task_nodes'][tid]
                deps = [payload['task_nodes'].get(d, d) for d in task.get('depends_on', [])]
                smode = task.get('session_mode') or 'auto'
                out['has_dependencies'] = out['has_dependencies'] or bool(deps)
                target = next((r for r in roles if task.get('target_role') in
                               (r['id'], r.get('mention'), '@' + r.get('mention', ''), r.get('name'), '@' + r.get('name', ''))), None)
                if task.get('escalate') is True and not str(task.get('target_role') or '').strip():
                    target = next((r for r in roles if r['id'] == teams.coordinator_role_id(cfg)), None)
                if task.get('handoff_steward') is True and str(task.get('target_role') or '').strip().lower() in ('', 'auto', 'steward'):
                    target = teams.resolve_execution_steward_role(cfg, teams.coordinator_role_id(cfg)) or dict(id='__auto_steward__', mention='steward', name='执行领班')
                if teams.is_manual_only_role(target):
                    out['delegation_diagnostics'].append({'reason': f'角色 @{target["mention"]} 仅限用户手动 @ 触发，禁止自动派单'})
                    canceled.add(nid)
                    canceled.update(cancel_dispatch_nodes(intent.run_id, [nid], reason='manual_only'))
                    continue
                target = target or next((r for r in auto_roles if r.get('action_mode') == task['task_kind']), None)
                if target is None:
                    out['delegation_diagnostics'].append({'reason': 'No capable role for structured task'})
                    canceled.add(nid)
                    canceled.update(cancel_dispatch_nodes(intent.run_id, [nid], reason='no_capable_role'))
                    continue
                target = dict(target, _orch_node_id=nid, _orch_run_id=intent.run_id, action_mode=task['task_kind'],
                              side_effect_class=task['side_effect_class'], _orch_session_mode=smode,
                              _orch_dependency_graph=bool(deps or tid in referenced))
                pmeta = {'task_id': tid, 'slice': tid, 'scope': task.get('scope_paths', []),
                         **({'verify_commands': task['verify_commands']} if task.get('verify_commands') else {}),
                         **({'depends_on': deps} if deps else {}),
                         **({'session_mode': smode} if smode != 'auto' else {})}
                rmeta = {'action_mode': task['task_kind'], **({'depends_on': deps} if deps else {}),
                         **({'session_mode': smode} if smode != 'auto' else {})}
                rmeta.update({k: task[k] for k in ('effort_reason', 'confirm_design', 'escalation_reason', 'handoff_steward', 'escalate') if k in task})
                level = teams.normalize_role_level(task.get('level'))
                if level:
                    rmeta['level'] = level
                item = (target, task['brief'], task.get('fallback_cli', False),
                        teams.normalize_delegate_effort(task.get('effort')), smode == 'fresh',
                        task.get('verify_mode'), pmeta, rmeta)
                out['dag_nodes'].append({'node_id': nid, 'task_id': tid, 'depends_on': deps,
                    'session_mode': smode, 'task': dict(task), 'delegation': item, 'ready': nid in ready})
                if nid in ready:
                    out['delegations'].append(item)
        elif kind == 'submit_result':
            receipt = payload['receipt']
            output = receipt['outputs']
            out.update(step_status=output['status'], step_progress=output.get('progress', ''),
                       verdict=output.get('verdict'), verdict_reason=output['summary'],
                       structured_verifications=delegation_runtime.extract_structured_verifications(output),
                       structured_step_status=output['status'])
            if output.get('return_to_coordinator') is True: out['steward_return_to_coordinator'] = True
        elif kind == 'publish_spec':
            out['spec_text'] = json.dumps(payload['spec'], ensure_ascii=False)
        elif kind == 'cancel_or_replan':
            with closing(_store()) as store:
                out['cancel_tasks'] = [store.get_node(n).role_id for n in payload['node_ids']
                                       if store.get_node(n)]
        elif kind == 'wait_or_confirm':
            wait_payloads.append(payload)
    out = delegation_runtime.prune_canceled_projection(out, canceled)
    out.update(state_machine.resolve_wait_projection(wait_payloads, has_ready_delegations=bool(out['delegations'])))
    if out['design_confirm_requested']:
        paused_ids = [n['node_id'] for n in out['dag_nodes']] or [d[0].get('_orch_node_id') for d in out['delegations'] if d[0].get('_orch_node_id')]
        if paused_ids and intents: cancel_dispatch_nodes(intents[0].run_id, paused_ids, reason='design_confirm_paused')
        out['delegations'], out['dag_nodes'], out['has_dependencies'] = [], [], False
    return out
def finalize_turn_run(root_sid, req_id, *, outcome, error='', data_dir=None):
    """Settle a managed turn using its authoritative outer lifecycle result."""
    if not _db_path(data_dir).exists(): return None
    with _lock, closing(_store(data_dir)) as store, store.transaction():
        run_id = f"{root_sid}:{req_id or 'current'}"; run = store.get_run(run_id)
        if not run: return None
        meta = dict(run.meta, turn_settled=True, turn_outcome=outcome)
        if outcome in ('completed', 'failed', 'stopped'): meta.pop('pending_async_wait', None)
        if error: meta['turn_error'] = str(error)[:500]
        run = store.update_run(run_id, meta=meta)
        if outcome in ('completed', 'failed', 'stopped'):
            sweep_reason = 'turn_failed' if outcome == 'failed' else 'turn_stopped' if outcome == 'stopped' else 'turn_settled_unexecuted'
            for node in store.list_nodes(run_id):
                if node.status in (NodeStatus.RUNNING, NodeStatus.PENDING, NodeStatus.INTEGRATING):
                    store.update_node(node.node_id, status=NodeStatus.FAILED if outcome == 'failed' else NodeStatus.CANCELED, error=node.error or sweep_reason)
                    if outcome != 'failed': store.append_event(run_id, 'node_canceled', {'reason': sweep_reason}, node.node_id)
        if outcome == 'completed':
            if run.delivery_state == DeliveryState.PREVIEW_PENDING_REVIEW: store.update_run(run_id, status=RunStatus.COMPLETED)
            elif run.delivery_state not in (DeliveryState.BLOCKED_BY_REVIEW, DeliveryState.PREVIEW_PENDING_REVIEW, DeliveryState.PAUSED_NEEDS_HUMAN):
                state_machine._finish(store, run_id, run, store.list_nodes(run_id), ReviewPolicyTier.FAST_PATH_EXEMPT)
        else:
            status = {'awaiting_async': RunStatus.AWAITING_ASYNC, 'paused_checkpoint': RunStatus.PAUSED,
                      'stopped': RunStatus.CANCELED, 'failed': RunStatus.FAILED}.get(outcome)
            if status: store.update_run(run_id, status=status, delivery_state=run.delivery_state if run.delivery_state in (DeliveryState.PAUSED_NEEDS_HUMAN, DeliveryState.BLOCKED_BY_REVIEW) else DeliveryState.IN_PROGRESS)
        return store.get_run(run_id)
def mark_node_boundary_violation(run_id, node_id, violations, *, data_dir=None):
    if not run_id or not node_id or not _db_path(data_dir).exists(): return None
    with _lock, closing(_store(data_dir)) as store, store.transaction():
        node = store.get_node(node_id)
        if node is None or node.run_id != run_id: return None
        violations = list(violations)
        error = 'chunk_boundary_violation: ' + ', '.join(map(str, violations))[:300]
        receipt = node.receipt or StepReceipt(node_id=node_id)
        receipt.status = NodeStatus.FAILED
        node = store.update_node(node_id, status=NodeStatus.FAILED, receipt=receipt, error=error)
        store.append_event(run_id, 'node_boundary_violation', {'violations': violations, 'error': error}, node_id)
        state_machine.advance_run(store, run_id)
        return store.get_node(node_id)
def completed_node_ids(run_id, *, data_dir=None):
    return OrchestrationStore.completed_node_ids_readonly(_db_path(data_dir), run_id)
def settle_parent_chunk_node(run_id, parent_node_id, *, status, summary='', verdict='', error='', data_dir=None):
    if not run_id or not parent_node_id or not _db_path(data_dir).exists(): return None
    with _lock, closing(_store(data_dir)) as store, store.transaction():
        parent = store.settle_chunk_parent(run_id, parent_node_id, status=status, summary=summary, verdict=verdict, error=error)
        if parent: state_machine.advance_run(store, run_id)
        return parent
def cancel_dispatch_nodes(run_id, node_ids, *, reason='', data_dir=None):
    if not run_id or not node_ids or not _db_path(data_dir).exists():
        return []
    with _lock, closing(_store(data_dir)) as store, store.transaction():
        if not store.get_run(run_id):
            return []
        pending = {n.node_id: n for n in store.list_nodes(run_id) if n.status == NodeStatus.PENDING}
        canceled = set(node_ids) & pending.keys()
        while additions := {nid for nid, n in pending.items() if set(n.deps) & canceled} - canceled:
            canceled.update(additions)
        for nid in pending.keys() & canceled:
            store.update_node(nid, status=NodeStatus.CANCELED, error=reason)
            store.append_event(run_id, 'node_canceled', {'reason': reason}, nid)
        state_machine.advance_run(store, run_id)
        return [nid for nid in pending if nid in canceled]
def _ensure_dag_nodes(store, run_id, nodes_spec):
    if not store.get_run(run_id):
        store.create_run(RunRecord(run_id, run_id.split(':', 1)[0]))
    existing = {n.node_id for n in store.list_nodes(run_id)}
    to_add = [spec if isinstance(spec, TaskNode) else TaskNode(
        spec['node_id'], deps=list(spec.get('deps') or spec.get('depends_on') or ()),
        task_kind=spec.get('task_kind', 'code'), role_id=spec.get('role_id', ''),
        scope=list(spec.get('scope') or spec.get('scope_paths') or ()),
        side_effect_class=spec.get('side_effect_class', SideEffectClass.READ_ONLY_IDEMPOTENT),
        idempotency_key=spec.get('idempotency_key', ''), session_mode=spec.get('session_mode') or 'auto')
        for spec in (nodes_spec or ()) if (spec.node_id if isinstance(spec, TaskNode) else spec['node_id']) not in existing]
    if to_add:
        store.add_nodes(run_id, to_add)
def execute_structured_dag(run_id, nodes_spec, executor_fn, *, workspace_cwd='',
                           enable_cow_parallel_write=True, max_workers=4, cancel_event=None, data_dir=None):
    nodes_spec = list(nodes_spec or ())
    with closing(_store(data_dir)) as store:
        _ensure_dag_nodes(store, run_id, nodes_spec)
        res = dag_executor.execute_dag(store, run_id, executor_fn, workspace_cwd=workspace_cwd,
            enable_cow_parallel_write=enable_cow_parallel_write, max_workers=max_workers, cancel_event=cancel_event,
            target_node_ids=[spec.node_id if isinstance(spec, TaskNode) else spec['node_id'] for spec in nodes_spec])
        return {'ok': not res.failed_node_ids and not res.blocked_node_ids and (res.integration is None or res.integration.ok), 'run_id': run_id,
                'completed_node_ids': list(res.completed_node_ids), 'failed_node_ids': list(res.failed_node_ids),
                'blocked_node_ids': list(res.blocked_node_ids), 'canceled_node_ids': list(res.canceled_node_ids), 'results': dict(res.results), 'integration': res.integration, 'slice_changed_files': dict(res.slice_changed_files)}
def prepare_parallel_write_slices(cwd, batch, *, root_session_id='', slices_root=None):
    plan = cow_worktree.plan_write_execution(cwd, len(batch))
    plan.update(slices=[], baseline=None, cwds=[cwd] * len(batch))
    if plan['mode'] != 'cow_isolated_slices':
        return plan
    root = slices_root or tempfile.mkdtemp(prefix='tower-parallel-'); plan.update(slices_root=root, owned_root=slices_root is None)
    try:
        baseline = cow_worktree.capture_anonymous_baseline(cwd)
        plan['baseline'] = baseline
        plan['slices'] = [cow_worktree.spawn_isolated_slice(baseline, slices_root=root, slice_id=f'slice-{i}',
                          shared_readonly_dirs=('node_modules', '.venv')) for i in range(len(batch))]
        plan['cwds'] = [s.slice_dir for s in plan['slices']]
        return plan
    except BaseException:
        finalize_parallel_write_slices(plan, apply=False)
        raise
def finalize_parallel_write_slices(plan, *, apply=True, apply_indices=None):
    baseline = plan.get('baseline')
    if not baseline:
        return {'ok': True, 'merged_files': [], 'conflicts': [], 'slice_changed_files': [], 'applied_indices': []}
    try:
        slices = plan['slices']
        selected = ([i for i in (range(len(slices)) if apply_indices is None else apply_indices)
                     if 0 <= i < len(slices)] if apply else [])
        results = [cow_worktree.capture_slice_result(slices[i]) for i in selected]
        outcome = cow_worktree.integrate_slices(baseline, results, apply_to_workspace=bool(selected))
        changed = [[] for _ in slices] if apply else []
        for i, result in zip(selected, results): changed[i] = list(result.changed_files)
        return dict(ok=outcome.ok, merged_files=outcome.merged_files, conflicts=outcome.conflicts,
                    conflicting_slice_id=outcome.conflicting_slice_id, slice_changed_files=changed,
                    applied_indices=selected if outcome.ok else [])
    finally:
        cow_worktree.cleanup_slices(baseline, plan['slices'])
        if plan.get('owned_root'):
            with suppress(OSError):
                Path(plan['slices_root']).rmdir()
def classify_checkpoint_side_effect(checkpoint, role_spec):
    explicit = checkpoint.get('side_effect_class') or role_spec.get('side_effect_class')
    if explicit == SideEffectClass.EXTERNAL_SIDE_EFFECT.value:
        return SideEffectClass.EXTERNAL_SIDE_EFFECT
    roles = checkpoint.get('active_roles') or []
    if any(classify_checkpoint_side_effect({}, r) == SideEffectClass.EXTERNAL_SIDE_EFFECT for r in roles):
        return SideEffectClass.EXTERNAL_SIDE_EFFECT
    if (checkpoint.get('kind') in ('deploy', 'install', 'external_write', 'remote_change')
            or bool(checkpoint.get('external_handle') or role_spec.get('external_handle'))):
        return SideEffectClass.EXTERNAL_SIDE_EFFECT
    return (SideEffectClass.LOCAL_ISOLATED_WRITE if role_spec.get('permission_mode') == 'write'
            else SideEffectClass.READ_ONLY_IDEMPOTENT)
def needs_external_recovery(root_sid, checkpoint, role_spec):
    if classify_checkpoint_side_effect(checkpoint, role_spec) == SideEffectClass.EXTERNAL_SIDE_EFFECT:
        return True
    if not _db_path().exists():
        return False
    with closing(_store()) as store:
        run = _latest_run(store, root_sid)
        return bool(run and any(n.side_effect_class == SideEffectClass.EXTERNAL_SIDE_EFFECT
            and n.status in (NodeStatus.RUNNING, NodeStatus.INTEGRATING) for n in store.list_nodes(run.run_id)))
def clear_human_recovery_pause(root_sid, *, data_dir=None):
    """Release only the latest run's human-recovery lock after explicit continuation."""
    if not _db_path(data_dir).exists(): return
    with _lock, closing(_store(data_dir)) as store, store.transaction():
        run = _latest_run(store, root_sid)
        if not run: return
        paused = [n for n in store.list_nodes(run.run_id) if n.status == NodeStatus.PAUSED_NEEDS_HUMAN]
        if not paused and run.delivery_state != DeliveryState.PAUSED_NEEDS_HUMAN: return
        for node in paused:
            store.update_node(node.node_id, status=NodeStatus.PENDING, error='')
        changes = {'status': RunStatus.RUNNING}
        if run.delivery_state == DeliveryState.PAUSED_NEEDS_HUMAN:
            changes['delivery_state'] = DeliveryState.IN_PROGRESS
        store.update_run(run.run_id, **changes)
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
def _review_bypassed(status): return status in ('cancelled', 'canceled', 'skipped', 'error', 'failed') or str(status or '').startswith('skipped_')
def sync_async_review_result(root_sid, state, *, data_dir=None, run_id=None):
    if not _db_path(data_dir).exists(): return
    with closing(_store(data_dir)) as store, store.transaction():
        run = store.get_run(run_id) if run_id else _latest_run(store, root_sid)
        if not run or (state.get('turn_seq') and run.meta.get('turn_seq') != state.get('turn_seq')):
            return
        return state_machine.sync_async_review_state(store, run.run_id,
            status=state.get('status'), verdict=state.get('verdict'), findings=state.get('findings') or [])
def settle_review_schedule(root_sid, result):
    from tatai.core import teams
    run_id = result.get('orchestration_run_id')
    if not run_id: return
    with closing(_store()) as store: run = store.get_run(run_id)
    if not run: return
    review = (teams.get_team_session(root_sid) or {}).get('state', {}).get('async_review_state') or {}
    if not review or (review.get('turn_seq') and review['turn_seq'] != run.meta.get('turn_seq')):
        review = {'status': 'skipped_not_scheduled'}
    sync_async_review_result(root_sid, review, run_id=run_id)
def closing_delivery_gate(result):
    run_id = result.get('orchestration_run_id')
    if not run_id: return True, ''
    with closing(_store()) as store:
        run = store.get_run(run_id)
        if not run: return False, '无法确认编排状态'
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
            review = {}  # Ignore stale async_review_state; unresolved P0/P1 alerts stay enforced via ledger.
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
        if not _db_path(data_dir).exists():
            return True, 'ok'
        sync_async_review_result(root_session_id, review, data_dir=data_dir)
        with closing(_store(data_dir)) as store:
            run = _latest_run(store, root_session_id)
            return state_machine.can_auto_merge_or_deploy(run) if run else (True, 'ok')
    except Exception:
        return False, '无法确认编排交付闸门状态，禁止自动合回或部署'
