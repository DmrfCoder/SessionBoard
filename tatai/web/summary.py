"""Read-only, side-effect-free endpoints for the macOS menu bar app:
- GET /internal/service/activity (active board turns & pending follow-ups, token-authenticated)
- GET /api/summary (lightweight in-memory session counts & host connection summary)
"""
import json
import secrets

from app_server_bridge import AppServerBridge
import cli_continuations
import cli_turn_runner

from tatai import identity, paths
from tatai.core import runtime_updater, schedule_store
from tatai.core.approvals.store import ApprovalStore
from tatai.core.board import board_archived
from tatai.hosts.antigravity.acp import AcpTurnRunner
from tatai.hosts.antigravity.app import direct_bridge_available
from tatai.hosts.antigravity.state import _antigravity_sidecar_configured, get_antigravity_transport_mode, get_team_aiden_gemini_status
from tatai.hosts.codex import app as codex_app
from tatai.web.handlers.admin import read_app_prefs_readonly
from tatai.web.handlers.codex import _is_app_bridge

ACTIVE_FOLLOWUP_STATUSES = frozenset({'starting', 'running', 'sending', 'dispatching', 'needs_approval'})
PENDING_FOLLOWUP_STATUSES = frozenset({'waiting_session', 'waiting_relay'})
TERMINAL_FOLLOWUP_STATUSES = frozenset({'completed', 'failed', 'canceled', 'dismissed'})
INFLIGHT_RECEIPT_STATES = frozenset({'dispatching', 'sending'})
RUNNING_SESSION_STATUSES = frozenset({'running', 'starting'})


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


def build_summary(board):
    """Lightweight read-only status summary for the menu bar app; no backfill or host commands."""
    child_ids = cli_continuations.all_child_ids()
    host_sessions = {'codex': 0, 'claude': 0, 'antigravity': 0, 'trae': 0}
    host_running = {'codex': 0, 'claude': 0, 'antigravity': 0, 'trae': 0}
    running_count = 0
    needs_action_count = 0
    unread_count = 0
    total_count = 0
    pending_count = 0
    active_running_count = 0
    attention_count = 0

    approvals = getattr(board, 'approvals', None)
    pending_approval_sids = (
        {t['session_id'] for t in approvals.pending() if t.get('session_id')}
        if isinstance(approvals, ApprovalStore)
        else set()
    )

    import observed_sessions
    from tatai.core import teams
    from tatai.core.events import worktree_view_inputs
    from tatai.web.handlers import worktree
    hidden_team_workers = teams.all_hidden_worker_session_ids()
    team_ids, _, _ = teams.runtime_flags()
    _, deployments, children, integrators, conflicts = worktree_view_inputs(board)
    with board.lock:
        launches = worktree._deployment_launches_locked(board)
        rollout_paths = set(getattr(board, 'rollout_paths', {}))
        read_markers = dict(getattr(board, 'read_markers', {}))
        archived_map = dict(getattr(board, 'archived_sessions', {}))
        followups = {sid: dict(state) for sid, state in getattr(board, 'followups', {}).items()
                     if isinstance(state, dict)}
        c_waits = getattr(board, 'claude_waits', None)
        a_waits = getattr(board, 'antigravity_waits', None)
        sidecar = getattr(board, 'antigravity_sidecar', None)
        booted_at = getattr(board, 'booted_at', 0)
        items = [dict(item) for item in getattr(board, 'sessions', {}).values() if isinstance(item, dict)]
    hidden_deploys = worktree.hidden_deploy_session_ids(
        board, records=deployments, integrator_children=children, launches=launches,
    )
    items.extend(integrators)
    for item in items:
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
            continue
        provider = item.get('provider') or 'codex'
        visible = (
            item.get('observed_by_board')
            or item.get('created_by_board')
            or provider == 'trae'
            or sid in rollout_paths
        )
        if not visible:
            continue

        if record := conflicts.get(sid):
            item = worktree.apply_conflict_activity_guard(board, item, record)
        if record := deployments.get(sid):
            item = dict(item)
            worktree.project_deploy_activity(board, item, record)
        status = item.get('status')
        is_running = status in RUNNING_SESSION_STATUSES
        if provider in host_sessions:
            host_sessions[provider] += 1
            if is_running:
                host_running[provider] += 1

        if board_archived(item, archived_map.get(sid)):
            continue

        total_count += 1
        if is_running:
            running_count += 1

        has_q = False
        if provider == 'claude':
            has_q = bool(c_waits and c_waits.pending(sid, 'question'))
            needs_input = bool(item.get('needs_input')) or has_q
            needs_approval = bool(item.get('needs_approval'))
        elif provider == 'antigravity':
            has_q = bool(a_waits and a_waits.pending(sid, 'question'))
            needs_input = (
                has_q
                or bool(item.get('needs_input'))
                or bool(status == 'running' and item.get('desktop_awaiting_question'))
            )
            needs_approval = bool(item.get('needs_approval'))
        elif provider == 'codex':
            fstate = followups.get(sid)
            bridge = fstate.get('bridge') if isinstance(fstate, dict) else None
            bridge_qs = bridge.pending_questions() if _is_app_bridge(bridge) else []
            needs_approval = (
                bool(item.get('needs_approval'))
                or bool(isinstance(fstate, dict) and fstate.get('status') == 'needs_approval')
            )
            has_q = bool(bridge_qs)
            needs_input = bool(item.get('needs_input')) or has_q
        else:
            needs_input = bool(item.get('needs_input'))
            needs_approval = bool(item.get('needs_approval'))

        if sid in pending_approval_sids:
            needs_approval = True
        if needs_input or needs_approval:
            needs_action_count += 1

        team = (teams.get_team_session(sid, allow_migration=False) or {}).get('state') if sid in team_ids else None
        needs_ruling = False
        if team and team.get('enabled', True):
            if team.get('status') != 'running':
                if status == 'running':
                    status = 'completed'
                needs_ruling = (team.get('final_gate_state') or {}).get('status') == 'fuse_warning'
            needs_input = needs_input or bool(team.get('checkpoint'))

        is_unread = worktree.business_session_unread(item, read_markers.get(sid, 0), status=status)
        if is_unread:
            unread_count += 1

        awaiting = item.get('awaiting')
        needs_approval = needs_approval or int(item.get('pending_approvals') or 0) > 0
        is_pending = (
            needs_ruling or needs_approval or has_q or awaiting == 'question'
            or (provider == 'antigravity' and status == 'running' and item.get('desktop_awaiting_question'))
            or (status == 'running' and needs_input)
        )
        if is_pending:
            pending_count += 1
        elif status in ('running', 'launching') or item.get('is_draft_creating'):
            active_running_count += 1
        if is_unread or is_pending or awaiting or needs_input:
            attention_count += 1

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
        schedules = {'active': 0, 'paused': 0, 'paused_error': 0, 'running': 0}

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
                'team_aiden_gemini': get_team_aiden_gemini_status(),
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
    self.send_json(200, build_summary(self.server))
