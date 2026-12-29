"""Read-only, side-effect-free endpoints for the macOS menu bar app:
- GET /internal/service/activity (active board turns & pending follow-ups, token-authenticated)
- GET /api/summary (lightweight in-memory session counts & host connection summary)
"""
from dataclasses import dataclass
import json
import secrets
import threading

from app_server_bridge import AppServerBridge
import cli_continuations
import cli_turn_runner

from tatai import identity, paths
from tatai.core import runtime_updater, schedule_store
from tatai.core.approvals.store import ApprovalStore
from tatai.core.board import _EVENT_SESSION_MAPS, board_archived
from tatai.hosts.antigravity.acp import AcpTurnRunner
from tatai.hosts.antigravity.app import direct_bridge_available
from tatai.hosts.antigravity.state import _antigravity_sidecar_configured, get_antigravity_transport_mode
from tatai.hosts.codex import app as codex_app
from tatai.web.handlers.admin import read_app_prefs_readonly
from tatai.web.handlers.codex import _is_app_bridge
from tatai.web.handlers.sessions import can_sync_private_ui_preferences, load_ui_preferences

ACTIVE_FOLLOWUP_STATUSES = frozenset({'starting', 'running', 'sending', 'dispatching', 'needs_approval'})
PENDING_FOLLOWUP_STATUSES = frozenset({'waiting_session', 'waiting_relay'})
TERMINAL_FOLLOWUP_STATUSES = frozenset({'completed', 'failed', 'canceled', 'dismissed'})
INFLIGHT_RECEIPT_STATES = frozenset({'dispatching', 'sending'})
RUNNING_SESSION_STATUSES = frozenset({'running', 'starting'})
SUMMARY_HOSTS = ('codex', 'claude', 'antigravity', 'trae')
SUMMARY_BOARD_MAPS = (
    ('rollout_paths', 'rollout_paths'), ('archived_sessions', 'archived_map'), ('read_markers', 'read_markers'),
)


@dataclass
class _SummaryRowCache:
    session_map: dict
    memory_maps: tuple
    fingerprint: tuple
    map_revisions: tuple
    dependencies: dict
    revisions: dict
    rows: dict
    aliases: dict
    base_counts: tuple
    counts: tuple


def _authorized_internal(handler):
    if handler.headers.get('Origin') is not None:
        return False
    token = getattr(handler.server, 'token', None)
    provided = handler.headers.get('X-Board-Token')
    if not isinstance(token, str) or not token or not isinstance(provided, str):
        return False
    return secrets.compare_digest(provided, token)


def _is_turn_runner(obj):
    if obj is None:
        return False
    return isinstance(obj, (cli_turn_runner.CliTurnRunner, AcpTurnRunner, AppServerBridge))


def _runner_process_alive(runner):
    proc = getattr(runner, 'process', None)
    if proc is None:
        return False
    poll = getattr(proc, 'poll', None)
    if not callable(poll):
        return False
    try:
        return poll() is None
    except OSError:
        return False


def _count_inflight_receipts():
    receipts = paths.DATA_DIR / 'native-receipts'
    if not receipts.is_dir():
        return 0
    count = 0
    for path in receipts.glob('*.json'):
        try:
            row = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            continue
        if isinstance(row, dict) and row.get('state') in INFLIGHT_RECEIPT_STATES:
            count += 1
    return count


def build_service_activity(board):
    """Count active board turns and queued/in-flight follow-ups without side effects."""
    from tatai.web.handlers.worktree import worktree_store

    sidecar = getattr(board, 'antigravity_sidecar', None)
    sidecar_job_ids = set()
    if sidecar is not None:
        with sidecar.lock:
            sidecar_job_ids = set(sidecar.jobs.keys())

    active_cli_turns = 0
    extra_waiting_followups = 0
    counted_runner_ids = set()
    counted_session_ids = set()

    with board.lock:
        pending_cli_map = getattr(board, 'pending_cli_followups', None)
        pending_cli_sids = set(pending_cli_map.keys()) if isinstance(pending_cli_map, dict) else set()
        followups = getattr(board, 'followups', None)
        followup_items = (
            [(sid, dict(state)) for sid, state in followups.items() if isinstance(state, dict)]
            if isinstance(followups, dict) else []
        )
        launches = getattr(board, 'antigravity_launches', None)
        launch_items = (
            [dict(info) for info in launches.values() if isinstance(info, dict)]
            if isinstance(launches, dict) else []
        )

    for sid, state in followup_items:
        status = state.get('status')
        bridge = state.get('bridge')
        job_id = state.get('sidecar_job_id')
        in_sidecar_queue = bool(job_id and job_id in sidecar_job_ids)

        runner_active = False
        if _is_turn_runner(bridge) and not bool(getattr(bridge, 'completed', False)):
            if status in TERMINAL_FOLLOWUP_STATUSES:
                runner_active = _runner_process_alive(bridge)
            elif status in PENDING_FOLLOWUP_STATUSES:
                runner_active = _runner_process_alive(bridge)
            else:
                runner_active = True
        elif (bridge is not None and getattr(bridge, 'completed', None) is False
              and status not in TERMINAL_FOLLOWUP_STATUSES
              and status not in PENDING_FOLLOWUP_STATUSES):
            runner_active = True

        status_active = (status in ACTIVE_FOLLOWUP_STATUSES) and not in_sidecar_queue

        if runner_active or status_active:
            active_cli_turns += 1
            counted_session_ids.add(sid)
            if bridge is not None:
                counted_runner_ids.add(id(bridge))
        elif status in PENDING_FOLLOWUP_STATUSES and sid not in pending_cli_sids and not in_sidecar_queue:
            extra_waiting_followups += 1

    for info in launch_items:
        runner = info.get('runner')
        if (runner is not None and id(runner) not in counted_runner_ids
                and _is_turn_runner(runner) and not bool(getattr(runner, 'completed', False))):
            active_cli_turns += 1
            counted_runner_ids.add(id(runner))
            counted_session_ids.add(info.get('session_id'))

    # An active batch also holds the checkout while its host is being bound
    # and while deployment verification or the final commit is being written.
    active_batches = sum(
        not row['active_run_session_id'] or row['active_run_session_id'] not in counted_session_ids
        for row in worktree_store(board).list_repo_integrators(status='deploying')
    )

    inflight_receipts = _count_inflight_receipts()
    pending_followups = len(pending_cli_sids) + len(sidecar_job_ids) + inflight_receipts + extra_waiting_followups
    active_count = active_cli_turns + active_batches + pending_followups
    return {
        'active_cli_turns': active_cli_turns,
        'pending_followups': pending_followups,
        'active_count': active_count,
        'idle': active_count == 0,
    }


def _antigravity_plugin_enabled():
    try:
        state = json.loads((paths.DATA_DIR / 'antigravity-integration.json').read_text(encoding='utf-8'))
        return bool(isinstance(state, dict) and (state.get('enabled') or state.get('desired_enabled')))
    except (OSError, ValueError):
        return False


def _question_session_ids(waits):
    pending_ids = getattr(waits, 'pending_session_ids', None)
    return frozenset(pending_ids('question')) if callable(pending_ids) else None


def _has_hook_question(sid, waits, question_ids):
    return sid in question_ids if question_ids is not None else bool(waits and waits.pending(sid, 'question'))


def periodic_watch_fields(job, *, task=None, followup=None, session_id=None, data_dir=None):
    from tatai.web.handlers.worktree import periodic_watch_view
    return periodic_watch_view(job, task=task, followup=followup, session_id=session_id, data_dir=data_dir)


def _summary_counts(board):
    from tatai.core import teams, worktree_integrator
    from tatai.core.events import worktree_view_snapshot
    from tatai.web.routes import _question_sids_for_session
    from tatai.web.handlers import worktree

    child_ids = cli_continuations.all_child_ids()
    approvals = getattr(board, 'approvals', None)
    pending_approval_sids = (
        {t['session_id'] for t in approvals.pending() if t.get('session_id')}
        if isinstance(approvals, ApprovalStore)
        else set()
    )
    hidden_team_workers = teams.all_hidden_worker_session_ids()
    team_rev_fn = getattr(teams, 'team_summaries_revision', None)
    team_rev = team_rev_fn() if callable(team_rev_fn) else None
    team_summaries = teams.all_team_summaries()
    with board.lock:
        completed = [(sid, dict(task)) for sid, task in board.sessions.items()
                     if task.get('status') == 'completed' and (
                         (board.followups.get(sid) or {}).get('system_trigger_kind') == 'async_watch'
                         or '_periodic_watch_pending_started_at' in task
                         or (task.get('_periodic_watch_request_id') and task['_periodic_watch_request_id'] ==
                             (board.followups.get(sid) or {}).get('client_request_id')))]
    for sid, task in completed:
        worktree.settle_background_periodic_watch(
            board, sid, has_error=bool(task.get('last_error')),
            needs_human=bool(task.get('needs_input') or task.get('needs_approval')),
        )
    active_watch_armed = schedule_store.active_watch_armed_times()
    try:
        callback_attention_sids = {sid for sid, jobs in schedule_store.list_watches_by_session(include_paused=True).items()
                                   if any(job.get('status') == 'callback_pending' for job in jobs)}
    except Exception:
        callback_attention_sids = set()
    active_watch_armed = {sid: stamp for sid, stamp in active_watch_armed.items()
                          if sid not in callback_attention_sids}
    _, deployments, children, integrators, conflicts, _ = worktree_view_snapshot(board)
    integrator_runs = {
        item['session_id']: run_sid for item in integrators
        if (run_sid := worktree_integrator.active_run_session_id(item.get('integrator')))
    }
    if integrator_runs:
        team_ids, _, single_targets = teams.runtime_flags()
        integrator_runs = {
            sid: tuple(dict.fromkeys([run_sid, *_question_sids_for_session(
                run_sid, team_ids=team_ids, single_targets=single_targets, team_summaries=team_summaries,
            )]))
            for sid, run_sid in integrator_runs.items()
        }
    run_sids = {sid for sids in integrator_runs.values() for sid in sids}
    wt_cache = getattr(board, '_worktree_snapshot_cache', None)
    wt_gen = (wt_cache[0], wt_cache[2]) if wt_cache is not None else None

    memory_rev_fn = getattr(board, 'memory_state_revision', None)
    memory_rev = memory_rev_fn() if callable(memory_rev_fn) else None
    with board.lock:
        # Also track map replacement, since new maps have their own revision counters.
        session_map = getattr(board, 'sessions', {})
        state = vars(board)
        memory_maps = tuple(state.get(name) for name in _EVENT_SESSION_MAPS)
        launches = worktree._deployment_launches_locked(board)
        raw_followups = {sid: (row.get('status'), row.get('bridge'))
                         for sid, row in getattr(board, 'followups', {}).items() if isinstance(row, dict)}
        c_waits = getattr(board, 'claude_waits', None)
        a_waits = getattr(board, 'antigravity_waits', None)
        booted_at = getattr(board, 'booted_at', 0)
        deploy_views = {sid: dict(item) for sid in deployments if isinstance(item := session_map.get(sid), dict)}
        integrator_child_rows = {
            sid: {key: item.get(key) for key in (
                'desktop_awaiting_question', 'needs_input', 'awaiting_question', 'awaiting',
                'needs_approval', 'pending_approvals',
            )}
            for sid in run_sids if isinstance(item := session_map.get(sid), dict)
        }
    c_questions = _question_session_ids(c_waits)
    a_questions = _question_session_ids(a_waits)
    followups = {sid: (status, bool(bridge.pending_questions()) if _is_app_bridge(bridge) else False)
                 for sid, (status, bridge) in raw_followups.items()}
    hidden_deploys = worktree.hidden_deploy_session_ids(
        board, records=deployments, integrator_children=children, launches=launches,
    )
    # Deployment views can change when a launch or ticket expires without a database write.
    for sid, item in deploy_views.items():
        if record := conflicts.get(sid):
            item = worktree.apply_conflict_activity_guard(board, item, record)
            deploy_views[sid] = item
        worktree.project_deploy_activity(board, item, deployments[sid])

    fingerprint = (
        memory_rev, team_rev, team_summaries if team_rev is None else id(team_summaries),
        (wt_gen, conflicts, integrators, hidden_deploys, deploy_views, integrator_runs, integrator_child_rows),
        pending_approval_sids, (c_questions, a_questions), child_ids, hidden_team_workers, followups, booted_at,
        tuple(sorted(active_watch_armed.items())), tuple(sorted(callback_attention_sids)),
    )
    dependencies = {
        'child_ids': child_ids, 'hidden_team_workers': hidden_team_workers, 'hidden_deploys': hidden_deploys,
        'conflicts': conflicts, 'deploy_views': deploy_views, 'c_questions': c_questions, 'a_questions': a_questions,
        'followups': followups, 'pending_approval_sids': pending_approval_sids, 'team_summaries': team_summaries,
        'active_watch_armed': active_watch_armed, 'callback_attention_sids': frozenset(callback_attention_sids),
    }
    row_revision_fn = getattr(board, 'session_row_revisions', None)
    cacheable = (memory_rev is not None and callable(row_revision_fn)
                 and (c_waits is None or c_questions is not None)
                 and (a_waits is None or a_questions is not None))
    previous = getattr(board, '_summary_row_cache', None)
    if (not cacheable or previous is None or previous.session_map is not session_map
            or any(old is not current for old, current in zip(previous.memory_maps, memory_maps))):
        previous = None
    if previous is not None and previous.fingerprint[0] == memory_rev:
        revisions = previous.revisions
    else:
        revisions = row_revision_fn() if cacheable else None

    with board.lock:
        current_sessions = getattr(board, 'sessions', {})
        # The board's revision accessors acquire the lock themselves. Validate their
        # snapshot while holding it, before reading or reusing any session rows.
        current_rev = (getattr(current_sessions, '_mutation_revision', None),
                       tuple(getattr(mapping, '_revision', None) for mapping in memory_maps))
        if (current_rev != memory_rev or current_sessions is not session_map
                or any(old is not state.get(name) for name, old in zip(_EVENT_SESSION_MAPS, memory_maps))):
            previous = None
            revisions = None
        if previous is not None and previous.fingerprint == fingerprint:
            return previous.counts

        # Reuse the large read/archive snapshots when only session rows changed.
        map_revisions = tuple(getattr(state.get(source), '_revision', None) for source, _ in SUMMARY_BOARD_MAPS)
        for index, (source, target) in enumerate(SUMMARY_BOARD_MAPS):
            if previous is not None and previous.map_revisions[index] == map_revisions[index]:
                dependencies[target] = previous.dependencies[target]
            else:
                value = state.get(source, {})
                dependencies[target] = frozenset(value) if source == 'rollout_paths' else dict(value)
        if revisions is None:
            items = [dict(item) for item in current_sessions.values() if isinstance(item, dict)]
        else:
            dirty = revisions.keys() if previous is None else _summary_dirty_rows(previous, revisions, dependencies)
            changed_rows = {sid: dict(item) for sid in dirty if isinstance(item := current_sessions.get(sid), dict)}

    inputs = dict(dependencies, c_waits=c_waits, a_waits=a_waits,
                  integrator_runs=integrator_runs, integrator_child_rows=integrator_child_rows)
    if revisions is None:
        return _count_summary_rows(board, [*items, *integrators], **inputs)

    changed_contributions = {sid: _summary_row_contribution(board, item, **inputs)
                             for sid, item in changed_rows.items()}
    integrator_contributions = [_summary_row_contribution(board, item, **inputs) for item in integrators]
    rows = previous.rows if previous is not None else {}
    aliases = previous.aliases if previous is not None else {}
    base_counts = _summary_totals(previous.base_counts if previous is not None else None)
    if previous is not None:
        for sid in dirty:
            _add_summary_contribution(base_counts, rows.pop(sid, None), -1)
            aliases.pop(sid, None)
    for sid, contribution in changed_contributions.items():
        rows[sid] = contribution
        item = changed_rows[sid]
        if item.get('session_id') != sid or item.get('launch_id'):
            aliases[sid] = (item.get('session_id'), item.get('launch_id'))
        _add_summary_contribution(base_counts, contribution)
    counts = _summary_totals(base_counts)
    for contribution in integrator_contributions:
        _add_summary_contribution(counts, contribution)

    counts = tuple(counts)
    board._summary_row_cache = _SummaryRowCache(
        session_map, memory_maps, fingerprint, map_revisions, dependencies, revisions, rows, aliases,
        tuple(base_counts), counts,
    )
    return counts


def _summary_dirty_rows(previous, revisions, dependencies):
    dirty = set()
    if revisions is not previous.revisions:
        dirty.update(previous.revisions.keys() - revisions.keys())
        dirty.update(sid for sid, revision in revisions.items() if previous.revisions.get(sid) != revision)

    affected = set()
    for name, new in dependencies.items():
        old = previous.dependencies[name]
        if old is new:
            continue
        if isinstance(new, (set, frozenset)) or new is None:
            affected.update((old or frozenset()) ^ (new or frozenset()))
        else:
            affected.update(old.keys() - new.keys())
            affected.update(sid for sid, value in new.items() if sid not in old or old[sid] != value)
    if affected:
        dirty.update(affected)
        dirty.update(sid for sid, (source_sid, launch_id) in previous.aliases.items()
                     if source_sid in affected or launch_id in affected)
    return dirty


def _summary_totals(previous=None):
    if previous is None:
        return [0] * 7 + [dict.fromkeys(SUMMARY_HOSTS, 0), dict.fromkeys(SUMMARY_HOSTS, 0)]
    return [*previous[:7], previous[7].copy(), previous[8].copy()]


def _add_summary_contribution(totals, contribution, direction=1):
    if contribution is None:
        return
    for index in range(7):
        totals[index] += direction * contribution[index]
    host, running = contribution[7:]
    if host in totals[7]:
        totals[7][host] += direction
        totals[8][host] += direction * running


def _count_summary_rows(board, items, **dependencies):
    totals = _summary_totals()
    for item in items:
        _add_summary_contribution(totals, _summary_row_contribution(board, item, **dependencies))
    return tuple(totals)


def _summary_row_contribution(board, item, *, child_ids, hidden_team_workers, hidden_deploys, rollout_paths,
                              conflicts, deploy_views, archived_map, c_waits, a_waits, c_questions, a_questions,
                              followups, pending_approval_sids, team_summaries, read_markers, active_watch_armed,
                              integrator_runs, integrator_child_rows, callback_attention_sids=frozenset()):
    import observed_sessions
    from tatai.core import teams
    from tatai.web.handlers import worktree

    sid = item.get('session_id')
    if (
        not sid
        or sid in child_ids
        or sid in hidden_team_workers
        or sid in hidden_deploys
        or item.get('launch_id') in hidden_deploys
        or item.get('worktree_deploy_source')
        or item.get('is_team_worker')
        or observed_sessions.is_ignored_background_session(item)
    ):
        return None
    provider = item.get('provider') or 'codex'
    visible = item.get('observed_by_board') or item.get('created_by_board') or provider == 'trae' or sid in rollout_paths
    if not visible:
        return None

    if sid in deploy_views:
        item = deploy_views[sid]
    elif record := conflicts.get(sid):
        item = worktree.apply_conflict_activity_guard(board, item, record)
    status = item.get('status')
    is_running = status in RUNNING_SESSION_STATUSES
    if board_archived(item, archived_map.get(sid)):
        # Attention is not permission to restore an archived session.
        attention = sid in callback_attention_sids
        return (0, attention, attention, 0, 0, 0, attention, provider, is_running)

    has_q = False
    needs_approval = bool(item.get('needs_approval'))
    needs_input = bool(item.get('needs_input'))
    if provider == 'claude':
        has_q = _has_hook_question(sid, c_waits, c_questions)
    elif provider == 'antigravity':
        has_q = _has_hook_question(sid, a_waits, a_questions)
        needs_input = needs_input or bool(status == 'running' and item.get('desktop_awaiting_question'))
    elif provider == 'codex':
        followup_status, has_q = followups.get(sid, (None, False))
        needs_approval = needs_approval or followup_status == 'needs_approval'
    for child_sid in integrator_runs.get(sid, ()):
        child = integrator_child_rows.get(child_sid) or {}
        child_status, bridge_question = followups.get(child_sid, (None, False))
        has_q = (has_q or bridge_question or _has_hook_question(child_sid, c_waits, c_questions)
                 or _has_hook_question(child_sid, a_waits, a_questions))
        needs_approval = (needs_approval or child_sid in pending_approval_sids or child_status == 'needs_approval'
                          or child.get('needs_approval') or bool(child.get('pending_approvals')))
        needs_input = (needs_input or child.get('needs_input') or child.get('desktop_awaiting_question')
                       or child.get('awaiting_question') or child.get('awaiting') == 'question')
    needs_input = needs_input or has_q
    needs_approval = needs_approval or sid in pending_approval_sids
    callback_attention = sid in callback_attention_sids
    needs_action = needs_input or needs_approval or callback_attention

    team = (team_summaries.get(sid) or {}).get('public') or item.get('team')
    needs_ruling = False
    if team:
        if team.get('status') != 'running':
            if status == 'running':
                status = 'completed'
            needs_ruling = (team.get('final_gate_state') or {}).get('status') == 'fuse_warning'
        needs_input = needs_input or teams.checkpoint_requires_human(team.get('checkpoint'))

    awaiting = item.get('awaiting')
    needs_approval = needs_approval or int(item.get('pending_approvals') or 0) > 0
    needs_human = callback_attention or needs_ruling or needs_approval or needs_input or awaiting or item.get('last_error')
    is_unread = worktree.business_session_unread(
        item, read_markers.get(sid, 0), status=status,
        watch_armed_at=active_watch_armed.get(sid), team=team, needs_human=bool(needs_human),
    )
    is_unread = is_unread or callback_attention
    is_pending = (
        needs_ruling or needs_approval or has_q or awaiting == 'question'
        or (provider == 'antigravity' and status == 'running' and item.get('desktop_awaiting_question'))
        or (status == 'running' and needs_input)
    )
    active = not callback_attention and not is_pending and (
        status in ('running', 'launching') or bool(item.get('is_draft_creating'))
        or worktree.session_background_executing(
            dict(item, status=status, team=team), active_watch=sid in active_watch_armed,
        )
    )
    attention = is_unread or is_pending or awaiting or needs_input
    return (is_running, bool(needs_action), is_unread, 1, bool(is_pending), bool(active), bool(attention),
            provider, is_running)


def build_summary(board):
    """Read session counts and current service status for the menu bar app."""
    lock = vars(board).setdefault('_summary_count_lock', threading.Lock())
    with lock:
        (running_count, needs_action_count, unread_count, total_count, pending_count,
         active_running_count, attention_count, host_sessions, host_running) = _summary_counts(board)
    sidecar = getattr(board, 'antigravity_sidecar', None)
    booted_at = getattr(board, 'booted_at', 0)
    events_cond = getattr(board, 'events', None)
    if events_cond is not None:
        with events_cond:
            event_seq = getattr(board, 'event_seq', 0)
    else:
        event_seq = getattr(board, 'event_seq', 0)

    codex_relay = bool(codex_app.relay_connected())
    agy_mode = get_antigravity_transport_mode()
    agy_plugin_enabled = _antigravity_plugin_enabled()
    agy_direct_ready = direct_bridge_available()
    agy_sidecar_connected = bool(agy_direct_ready or (sidecar.is_connected() if sidecar is not None else False))
    agy_sidecar_configured = bool(agy_direct_ready or _antigravity_sidecar_configured())
    remote_fn = getattr(board, 'remote_summary', None)
    remote_info = remote_fn() if callable(remote_fn) else {
        'enabled': False,
        'state': 'disabled',
        'reason': None,
        'message': None,
        'devices': 0,
        'sessions': 0,
        'pending_pairings': 0,
        'online_since': None,
    }
    feishu_fn = getattr(board, 'feishu_summary', None)
    feishu_info = feishu_fn() if callable(feishu_fn) else {
        'enabled': False,
        'configured': False,
        'state': 'disabled',
        'available': False,
        'actions': False,
        'last_error': '',
    }
    try:
        schedules = schedule_store.summary_counts()
    except Exception:
        schedules = {'active': 0, 'paused': 0, 'paused_error': 0, 'callback_pending': 0, 'running': 0}

    return {
        'running_count': running_count,
        'needs_action_count': needs_action_count,
        'unread_count': unread_count,
        'total_count': total_count,
        'pending_count': pending_count,
        'active_running_count': active_running_count,
        'attention_count': attention_count,
        'hosts': {
            'codex': {
                'status': 'connected' if codex_relay else ('hooks_observed' if host_sessions['codex'] else 'not_connected'),
                'relay_connected': codex_relay,
                'sessions': host_sessions['codex'],
                'running': host_running['codex'],
            },
            'claude': {
                'status': 'hooks_observed' if host_sessions['claude'] else 'not_connected',
                'sessions': host_sessions['claude'],
                'running': host_running['claude'],
            },
            'antigravity': {
                'status': 'hooks_observed' if host_sessions['antigravity'] else ('plugin_enabled' if agy_plugin_enabled else 'not_connected'),
                'transport_mode': agy_mode,
                'plugin_enabled': agy_plugin_enabled,
                'sidecar_connected': agy_sidecar_connected,
                'sidecar_configured': agy_sidecar_configured,
                'sidecar_title': identity.ANTIGRAVITY_SIDECAR_TITLE,
                'sessions': host_sessions['antigravity'],
                'running': host_running['antigravity'],
            },
            'trae': {
                'status': 'hooks_observed' if host_sessions['trae'] else 'not_connected',
                'sessions': host_sessions['trae'],
                'running': host_running['trae'],
            },
        },
        'remote': remote_info,
        'feishu': feishu_info,
        'schedules': schedules,
        'update': runtime_updater.board_runtime_updater(board).summary_block(),
        'app_prefs': read_app_prefs_readonly(paths.DATA_DIR),
        'booted_at': booted_at,
        'event_seq': event_seq,
    }


def get_service_activity(self, path, match):
    if not _authorized_internal(self):
        self.send_json(403, {'error': 'local plugin authentication required'})
        return
    self.send_json(200, build_service_activity(self.server))


def post_internal_update_check(self, path, match):
    if not _authorized_internal(self):
        self.send_json(403, {'error': 'local plugin authentication required'})
        return
    result = runtime_updater.board_runtime_updater(self.server).check_now(auto_apply_if_idle=True)
    self.send_json(200, result)


def get_summary(self, path, match):
    payload = build_summary(self.server)
    if can_sync_private_ui_preferences(self):
        payload['ui_preferences'] = load_ui_preferences(
            self.server, include_known_computers=False, include_quick_links=True)
    self.send_json(200, payload)
