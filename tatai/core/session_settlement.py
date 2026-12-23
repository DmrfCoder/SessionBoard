"""Authoritative server-side settlement evaluation for Tower sessions."""

from datetime import datetime
import json
import time

from tatai.core import schedule_store, team_orchestrator, teams
from tatai.core.followup_state import has_queued_followups
from tatai.core.mid_turn import session_followup_wait_reason

_LIVE_TASK_STATUSES = frozenset({'running', 'launching', 'starting'})
_LIVE_FOLLOWUP_STATUSES = frozenset({'starting', 'running', 'waiting_relay', 'waiting_session'})
_DELIVERY_FAILED_RUNS = frozenset({'failed', 'canceled', 'missed', 'skipped'})


def _timestamp(value):
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value[:-1] + '+00:00' if value.endswith('Z') else value).timestamp()
        except (ValueError, OSError, OverflowError):
            return 0.0
    return 0.0


def _resolve_target_session(target_session_id):
    clean = str(target_session_id or '').strip()
    if not clean:
        return '', False, ''
    if teams.is_team_session(clean):
        return clean, True, clean
    owner = teams.root_for_worker_session(clean)
    if owner and teams.is_team_session(owner):
        return owner, True, owner
    single = teams.resolve_single_model_target(clean) or clean
    return clean, False, single


def _inspect_delivery(delivery_job_id):
    if not delivery_job_id:
        return None
    try:
        job = schedule_store.get_job(delivery_job_id)
    except schedule_store.ScheduleValidationError:
        return {'status': 'missing', 'pending': False, 'in_flight': False, 'failed': True,
                'reason': f'关联派单任务 {delivery_job_id} 不存在'}
    if job is None:
        return {'status': 'missing', 'pending': False, 'in_flight': False, 'failed': True,
                'reason': f'关联派单任务 {delivery_job_id} 不存在'}
    runs = schedule_store.list_runs(delivery_job_id, limit=5)
    latest = runs[0] if runs else None
    if latest is None:
        if job['status'] == 'active':
            return {'status': 'pending', 'pending': True, 'in_flight': False, 'failed': False,
                    'reason': '关联派单尚未触发投递'}
        return {'status': job['status'], 'pending': False, 'in_flight': False, 'failed': True,
                'reason': job.get('last_error') or f'关联派单处于 {job["status"]} 状态且未投递'}
    run_status = latest['status']
    if run_status == 'running':
        if not latest.get('request_id'):
            return {'status': 'pending', 'pending': True, 'in_flight': False, 'failed': False,
                    'reason': '关联派单正在等待目标会话接收'}
        return {'status': 'running', 'pending': False, 'in_flight': True, 'failed': False,
                'reason': '关联派单回合正在执行'}
    if run_status in ('succeeded', 'triggered'):
        return {'status': run_status, 'pending': False, 'in_flight': False, 'failed': False,
                'reason': '关联派单回合已结束'}
    if run_status in _DELIVERY_FAILED_RUNS:
        if any(row['status'] in ('succeeded', 'triggered') for row in runs[1:]):
            return {'status': 'succeeded', 'pending': False, 'in_flight': False, 'failed': False,
                    'reason': '关联派单已有成功回合'}
        return {'status': run_status, 'pending': False, 'in_flight': False, 'failed': True,
                'reason': latest.get('error') or latest.get('summary') or f'关联派单执行结果异常（{run_status}）'}
    return {'status': run_status, 'pending': False, 'in_flight': False, 'failed': False, 'reason': ''}


def _child_watches(session_id, *, exclude_job_id=None):
    try:
        jobs = schedule_store.list_jobs(session_id=session_id, job_kind='async_watch')
    except Exception:
        return [], []
    active, blocked = [], []
    for job in jobs:
        if job['job_id'] == exclude_job_id:
            continue
        if job.get('created_by_session_id') != session_id:
            continue
        if job['status'] == 'active':
            active.append(job['job_id'])
        elif job['status'] == 'paused_error' or schedule_store.is_watch_parked(job):
            blocked.append({'job_id': job['job_id'], 'status': job['status'],
                            'reason': (job.get('watch_meta') or {}).get('paused_reason') or job.get('last_error') or ''})
    return active, blocked


def evaluate_session_settlement(
    board,
    target_session_id,
    *,
    delivery_job_id=None,
    wait_for_deploy=True,
    wait_for_watches=True,
    settle_seconds=0,
    now=None,
    exclude_job_id=None,
):
    """Evaluate whether `target_session_id` has settled or hit a blocker using live Tower state."""
    current_time = time.time() if now is None else float(now)
    root_sid, is_team, live_sid = _resolve_target_session(target_session_id)
    if not root_sid:
        return {
            'settled': True, 'blocked': True, 'state': 'missing',
            'reason': '目标会话 ID 无效', 'target_session_id': '',
            'session_status': None, 'busy_reasons': [], 'delivery_status': None,
            'deploy_state': None, 'callback_state': None, 'callback_active': False,
            'active_child_watches': [], 'updated_at': 0.0,
        }

    with board.lock:
        task = dict((getattr(board, 'sessions', None) or {}).get(live_sid) or {})
        if not task and live_sid != root_sid:
            task = dict((getattr(board, 'sessions', None) or {}).get(root_sid) or {})
        followup = dict((getattr(board, 'followups', None) or {}).get(live_sid) or {})
        if not followup and live_sid != root_sid:
            followup = dict((getattr(board, 'followups', None) or {}).get(root_sid) or {})
        queued = has_queued_followups(board, live_sid) or (live_sid != root_sid and has_queued_followups(board, root_sid))
        wait_reason = session_followup_wait_reason(board, live_sid, task, followup) if task else None
        if not wait_reason and live_sid != root_sid and root_sid in (getattr(board, 'sessions', None) or {}):
            root_task = board.sessions.get(root_sid) or {}
            root_followup = (getattr(board, 'followups', None) or {}).get(root_sid) or {}
            wait_reason = session_followup_wait_reason(board, root_sid, root_task, root_followup)

    team_info = teams.get_team_session(root_sid, allow_migration=False) if is_team else None
    team_state = (team_info or {}).get('state') or {}
    if not task and not team_info:
        return {
            'settled': True, 'blocked': True, 'state': 'missing',
            'reason': '目标会话不存在或已被移除', 'target_session_id': root_sid,
            'session_status': None, 'busy_reasons': [], 'delivery_status': None,
            'deploy_state': None, 'callback_state': None, 'callback_active': False,
            'active_child_watches': [], 'updated_at': 0.0,
        }

    from tatai.web.handlers import worktree as worktree_handlers
    wt = worktree_handlers.worktree_integration_state(board, root_sid)
    delivery = _inspect_delivery(delivery_job_id)
    active_watches, blocked_watches = _child_watches(root_sid, exclude_job_id=exclude_job_id)

    task_status = task.get('status') or ('running' if team_state.get('status') == 'running' else 'idle')
    team_active = bool(is_team and (team_orchestrator.is_team_run_active(root_sid) or team_state.get('status') == 'running'))
    turn_running = bool(
        task_status in _LIVE_TASK_STATUSES
        or task.get('status_pending')
        or followup.get('status') in _LIVE_FOLLOWUP_STATUSES
        or queued
        or team_active
    )

    updated_at = max(
        _timestamp(task.get('updated_at')),
        _timestamp(task.get('completed_at')),
        _timestamp(task.get('last_activity_at')),
        wt['last_updated_at'],
    )

    def make(settled, blocked, state, reason, busy_reasons=()):
        return {
            'settled': bool(settled),
            'blocked': bool(blocked),
            'state': state,
            'reason': reason,
            'target_session_id': root_sid,
            'session_status': task_status,
            'busy_reasons': list(busy_reasons),
            'delivery_status': delivery['status'] if delivery else None,
            'deploy_state': wt['deploy_state'],
            'callback_state': wt['callback_state'],
            'callback_active': wt['callback_active'],
            'active_child_watches': list(active_watches),
            'updated_at': updated_at,
        }

    if delivery and delivery['pending']:
        return make(False, False, 'delivery_pending', delivery['reason'], ['delivery_pending'])
    if delivery and delivery['failed']:
        return make(True, True, 'delivery_failed', delivery['reason'])

    if wait_reason == 'approval':
        return make(True, True, 'blocked_approval', '目标会话正在等待审批确认')
    if wait_reason == 'question':
        return make(True, True, 'blocked_question', '目标会话正在等待人工回答问题')
    if is_team and team_state.get('status') == 'paused_checkpoint':
        return make(True, True, 'blocked_checkpoint', '目标编队会话停在人工检查点等待确认')

    busy_reasons = []
    if turn_running:
        busy_reasons.append('turn_running')
    if delivery and delivery['in_flight']:
        busy_reasons.append('delivery_in_flight')
    if wait_for_deploy:
        if wt['merge_running']:
            busy_reasons.append('worktree_merge_running')
        if wt['deploy_running']:
            busy_reasons.append('worktree_deploy_running')
        if wt['callback_active']:
            busy_reasons.append('worktree_callback_active')
        elif wt['handoff_waiting']:
            busy_reasons.append('worktree_handoff_waiting')
    if wait_for_watches and active_watches:
        busy_reasons.append('child_watch_active')

    if busy_reasons:
        return make(False, False, busy_reasons[0], '目标会话仍在执行或等待收口：' + '、'.join(busy_reasons), busy_reasons)

    if wait_for_watches and blocked_watches:
        first = blocked_watches[0]
        detail = first['reason'] or f'子守望 {first["job_id"]} 已停靠或故障'
        return make(True, True, 'child_watch_paused', detail)

    if settle_seconds > 0 and updated_at > 0 and 0 <= (current_time - updated_at) < settle_seconds:
        remaining = max(1, int(settle_seconds - (current_time - updated_at)))
        return make(False, False, 'settling', f'目标会话刚空闲，等待收口静默期（剩余约 {remaining} 秒）', ['settling'])

    if task_status in {'failed', 'error'}:
        return make(True, True, 'failed', str(task.get('last_error') or '目标会话执行失败')[:300])
    if wait_for_deploy and wt['integration_blocked']:
        return make(True, True, 'deploy_blocked', '目标会话的合回或部署已阻塞，需要人工介入')
    return make(True, False, 'settled', '目标会话已空闲且合回、部署与回调均已收口')


def format_settlement_excerpt(snapshot):
    """Format a compact single-line summary for watch_meta.last_check_excerpt."""
    compact = {
        'target': snapshot.get('target_session_id'),
        'state': snapshot.get('state'),
        'settled': snapshot.get('settled'),
        'blocked': snapshot.get('blocked'),
        'session_status': snapshot.get('session_status'),
        'busy': snapshot.get('busy_reasons') or [],
        'deploy': snapshot.get('deploy_state'),
        'callback': snapshot.get('callback_state'),
        'callback_active': snapshot.get('callback_active'),
        'child_watches': len(snapshot.get('active_child_watches') or ()),
        'reason': snapshot.get('reason'),
    }
    return json.dumps(compact, ensure_ascii=False)
