"""Worktree HTTP endpoints and session admission shared by the host launchers."""
from collections.abc import Mapping
from contextlib import contextmanager, nullcontext
from functools import lru_cache
import logging
import json
import math
import os
from pathlib import Path
import re
import shutil
import sqlite3
import threading
import time
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
import uuid

import project_groups
import session_hosts

from scripts import claude_launch
from tatai import paths
from tatai.core import schedule_store, teams, turn_triggers, worktree, worktree_guard, worktree_integrator, worktree_queue
from tatai.core.followup_state import queued_followups_list, session_busy
from tatai.core.uploads import draft_images
from tatai.hosts.antigravity.state import antigravity_launches, antigravity_sidecar, antigravity_waits, get_antigravity_transport_mode
from tatai.hosts.claude.state import claude_waits
from tatai.storage.stores import WorktreeStore, get_all_session_prefs, get_session_prefs, update_session_prefs

_LOG = logging.getLogger(__name__)
_RECOVERY_NEGATIVE = {}
_RECOVERY_LOCK = threading.Lock()
_RECOVERY_NEGATIVE_TTL = 30
_PREFERENCES = {'wait_main': 'wait_main', 'use_worktree': 'worktree', 'direct_main': 'direct'}
_LIVE_CHECKOUT = {'creating', 'active', 'ready_to_merge', 'merged', 'abandoned'}
_FOLLOWUP_RUNNING = {'starting', 'running', 'waiting_relay', 'waiting_session'}
_FAILED_TURNS = {'failed', 'stopped', 'cancelled', 'canceled', 'interrupted'}
MAX_AUTO_MERGE_BUSY_RETRIES = 5
MAX_CONFLICT_RESOLVE_ATTEMPTS = 1
_INTEGRATION_LEASE_TTL = 120.0
_MAX_INTEGRATION_RECOVERIES = 1
_GATE_BLOCKERS = {'gate_timeout', 'gate_rejected', 'turn_paused'}
_TURN_BLOCK_MESSAGES = {
    'gate_timeout': '终验门禁超时或暂不可用，自动合回已暂停',
    'gate_rejected': '本轮终验未通过，自动合回已暂停',
    'turn_paused': '本轮会话已暂停，自动合回已暂停',
    'turn_failed': '本轮会话未正常完成，自动合回已暂停',
}
_GC_INTERVAL = 300
_DIRTY_PROBE_INTERVAL = 5
_DEPLOY_PENDING_TIMEOUT = 120
_DEFAULT_AUTO_MERGE = object()
_DEFAULT_AUTO_DEPLOY = object()
_SETTING_KEYS = {'auto_merge_on_complete', 'auto_commit_main_after_deploy', 'enforce_isolated_writes',
                 'sync_remote_before_deploy', 'auto_deploy_after_merge'}
_SESSION_SETTING_KEYS = {'auto_merge_on_complete', 'auto_deploy_after_merge'}
_MAIN_READONLY_HOSTS = {'codex', 'claude', 'antigravity'}
_CONFLICT_BASELINE_FIELDS = (
    'last_activity_at', 'updated_at', 'completed_at', 'prompt_at', 'app_unread',
    'last_turn_tokens', 'last_turn_duration_ms', 'last_turn_usage',
)


class WorktreeRequestError(ValueError):
    def __init__(self, message, status=400, **fields):
        super().__init__(message)
        self.status = status
        self.body = {'ok': False, 'error': message, **fields}


def worktree_store(board):
    store = vars(board).get('worktree_store') if hasattr(board, '__dict__') else None
    return store if isinstance(store, WorktreeStore) else WorktreeStore(paths.DATA_DIR)


def main_readonly_root(board, *session_ids):
    data_dir = worktree_store(board).data_dir
    for sid in dict.fromkeys(sid for sid in session_ids if isinstance(sid, str) and sid):
        prefs = get_session_prefs(data_dir, 'worktree', sid)
        if prefs.get('main_readonly') is True:
            return prefs['repo_root']
    return None


def _bind_main_readonly(board, sid, root):
    update_session_prefs(worktree_store(board).data_dir, 'worktree', sid,
                         lambda prefs: {**prefs, 'main_readonly': True, 'repo_root': root})


def main_readonly_prompt(prompt):
    return worktree_guard.MAIN_READONLY_REASON + '。\n\n' + prompt


def check_main_readonly_guard(board, tool_name, tool_input, *session_ids):
    root = main_readonly_root(board, *session_ids)
    if root:
        verdict = worktree_guard.evaluate_main_readonly_guard(tool_name, tool_input, repo_root=root)
        if not verdict['allow']:
            return verdict
    return None


def public_waiter(row):
    if not row:
        return None
    public = {key: value for key, value in row.items() if key != 'payload'}
    if sid := row['payload'].get('bound_session_id'):
        public['launched_session_id'] = sid
    request = row['payload'].get('request', {})
    for key in ('worktree_auto_merge', 'worktree_auto_deploy'):
        if isinstance(request.get(key), bool):
            public[key] = request[key]
    return public


def _deploy_entry(handoff, sid):
    return {
        **{key: handoff.get(key) for key in ('target_branch', 'request_at', 'at', 'state', 'message', 'post_deploy_commit')},
        'session_id': sid, 'launch_id': handoff.get('launch_id') or handoff.get('failed_launch_id'),
        'merged_commit': handoff.get('merged_commit') or handoff.get('deployed_commit'),
        'started_at': handoff.get('started_at') or handoff.get('request_at') or handoff.get('at'),
    }


def _deploy_entries(record):
    meta = record['meta']
    entries = {entry['session_id']: dict(entry) for entry in meta.get('deploy_session_ids', ())
               if isinstance(entry, dict) and entry.get('session_id')}
    handoff = meta.get('deploy_handoff') or {}
    if (sid := handoff.get('deploy_session_id')) and not handoff.get('integrator_session_id'):
        prior = entries.get(sid, {})
        entries[sid] = {**prior, **{key: value for key, value in _deploy_entry(handoff, sid).items()
                                  if value is not None}}
    return entries


def _session_setting_enabled(key, board, record, *, store=None, default=None):
    if not record or not record.get('managed_by_tower'):
        return False
    enabled = (record.get('meta') or {}).get(key)
    if isinstance(enabled, bool):
        return enabled
    if default is None:
        store = store or (worktree_store(board) if board is not None else None)
        default = store.get_settings()[key] if store is not None else True
    return default is True


def _auto_merge_enabled(board, record, *, store=None, default=None):
    return _session_setting_enabled('auto_merge_on_complete', board, record, store=store, default=default)


def _auto_deploy_enabled(board, record, *, store=None, default=None):
    return _session_setting_enabled('auto_deploy_after_merge', board, record, store=store, default=default)


_ACTIVE_DEPLOY_CALLBACK_STATES = {'armed', 'pending', 'dispatching'}
_ACTIVE_INTEGRATION_STATES = {'queued', 'pending', 'merging', 'resolving_conflict', 'conflict_returning'}


def _delivery_turn_phase(board, sid, *, ignore_dispatching=False):
    task, followup, _, dispatching = _auto_merge_turn_inputs(board, sid)
    return _classify_auto_merge_turn(
        board, sid, inputs=(task, followup, False, False if ignore_dispatching else dispatching),
    )[0]


def worktree_delivery_busy(board, sid, *, record=None, candidate_watch_job=None, ignore_dispatching=False) -> str | None:
    """Read-only ownership boundary for a managed Worktree delivery transaction."""
    record = record if record is not None else bound_worktree(board, sid, include_inactive=True)
    if (not record or not record.get('managed_by_tower') or record.get('host') == 'trae'
            or _record_sid(record) != sid):
        return None
    store = worktree_store(board)
    meta = record.get('meta') or {}
    record_id = record['session_id']
    active = {'queued', 'merging', 'resolving_conflict', 'conflict_returning'}
    with board.lock:
        in_flight = record_id in _auto_merge_turns(board)[0]
    conflict = store.get_integration_job(meta['integration_conflict_job']) if meta.get('integration_conflict_job') else None
    latest = store.get_latest_integration_job(record_id)
    auto = meta.get('auto_merge') or {}
    if (in_flight or (conflict or {}).get('state') in active
            or (latest or {}).get('state') in active or not latest and auto.get('state') in active):
        return 'merge_active'
    phase = None
    if latest and latest.get('state') == 'pending':
        phase = _delivery_turn_phase(board, sid, ignore_dispatching=ignore_dispatching)
        if phase == 'completed':
            return 'merge_active'
    terminal = {'canceled', 'failed', 'dismissed', 'superseded', 'reported'}
    rejection = meta.get('pending_handoff_rejection') or {}
    if (rejection.get('request_id') and max(meta.get('last_human_turn_at') or 0,
            meta.get('post_deploy_continue_reset_at') or 0) <=
            (rejection.get('staged_at') or rejection.get('turn_at') or 0)):
        return 'callback_pending'
    pending = meta.get('pending_post_deploy_continuation') or {}
    if pending.get('batch_id'):
        callback = worktree_integrator.resolve_deploy_callback(record, batch_id=pending['batch_id']) or {}
        if (callback.get('state') not in terminal
                and not (pending.get('mode') != 'report' and callback.get('state') == 'dispatched')
                and callback.get('batch_state') != 'deferred_waiting'):
            return 'callback_pending'
    callback = _projected_deploy_callback(record) or {}
    if (callback.get('batch_id') and callback.get('state') in _ACTIVE_DEPLOY_CALLBACK_STATES
            and callback.get('batch_state') != 'deferred_waiting'):
        return 'deploy_active'
    handoff = meta.get('deploy_handoff') or {}
    if (not handoff.get('integrator_session_id') and handoff.get('state') in {'queued', 'started'}
            and handoff.get('batch_state') != 'deferred_waiting'
            and (handoff.get('deferred_install') or {}).get('status') != 'waiting'
            and not worktree_integrator._is_implicit_source(handoff)
            and handoff.get('continuation_state') not in terminal):
        return 'deploy_active'
    if (record.get('status') not in worktree.AUTO_MERGE_STATUSES or meta.get('auto_merge_armed') is not True
            or meta.get('auto_merge_internal') or not _auto_merge_enabled(board, record, store=store)):
        return None
    if (phase or _delivery_turn_phase(board, sid, ignore_dispatching=ignore_dispatching)) != 'completed':
        return None
    job = store.get_integration_job_by_turn(record_id, _integration_turn_key(record))
    if job and job.get('state') != 'pending':
        return None
    arm_at = meta.get('auto_merge_armed_at') or 0
    deferred = _effective_deferred_deploy(meta)
    requested = bool(deferred.get('requested') and not deferred.get('merged_commit')
                     and deferred.get('turn_at') == arm_at and not meta.get('deploy_declined'))
    if requested and deferred.get('source') == 'agent_handoff':
        return 'handoff_pending'
    decision = _read_agent_delivery_decision(board, sid, record)
    if decision['action'] in {'merge', 'deploy'}:
        return 'handoff_pending'
    if requested and deferred.get('source') in {'user_prompt', 'guard_blocked', 'manual_merge_deploy'}:
        if candidate_watch_job:
            watch_at = schedule_store._watch_armed_at(candidate_watch_job) if candidate_watch_job.get('created_at') is not None else 0
            if watch_at >= arm_at:
                return None
        has_pending = getattr(schedule_store, 'has_pending_watch_callback', None)
        if callable(has_pending) and has_pending(sid, armed_after=arm_at):
            return None
        return 'handoff_pending'
    return None


def worktree_followup_queue_busy(board, sid, *, record=None, ignore_dispatching=True) -> bool:
    return worktree_delivery_busy(
        board, sid, record=record, ignore_dispatching=ignore_dispatching,
    ) in {'handoff_pending', 'merge_active', 'callback_pending'}


def notify_scheduler_if_delivery_idle(board, sid) -> bool:
    """Notify only after callers have released delivery metadata/write locks."""
    busy = worktree_delivery_busy(board, sid)
    with board.lock:
        queued = bool(queued_followups_list(board, sid))
    if queued and busy not in {'handoff_pending', 'merge_active', 'callback_pending'}:
        from tatai.core.dispatch import dispatch_ready_cli_followups

        threading.Thread(target=dispatch_ready_cli_followups, args=(board,),
                         name=f'worktree-followup-{sid[:8]}', daemon=True).start()
    if busy:
        return False
    notify = getattr(board, 'notify_scheduler_session_idle', None)
    if callable(notify):
        notify(sid)
    return True


def has_active_deploy_callback(board, sid, *, record=None):
    if record is None:
        record = bound_worktree(board, sid, include_inactive=True)
    if not record or _record_sid(record) != sid:
        return False
    callback = _projected_deploy_callback(record)
    return bool(callback and callback['state'] in _ACTIVE_DEPLOY_CALLBACK_STATES)


def deploy_callback_stop_notice(board, sid):
    try:
        record = bound_worktree(board, sid, include_inactive=True)
        if record and has_active_deploy_callback(board, sid, record=record):
            seq = _projected_deploy_callback(record)['batch_seq']
            batch = f'第 {seq} 批主干部署' if seq is not None else '本次主干部署'
            return (f'{batch}的自动回调仍有效，回执将在部署结束后送达。'
                    '如需取消，请使用部署状态条上的「取消自动回调」。')
    except (OSError, sqlite3.Error):
        _LOG.warning('Unable to read deployment callback for %s', sid, exc_info=True)
    return ''


def _deferred_handoff_waiting(board, record, deferred):
    meta = record['meta']
    if (record.get('status') not in worktree.AUTO_MERGE_STATUSES or not deferred.get('requested')
            or _declined_deploy_request(deferred)
            or worktree_integrator._is_implicit_source({'request': deferred})
            or meta.get('auto_merge_internal') or not _auto_merge_enabled(board, record)):
        return False
    if (meta.get('deploy_declined') and (deferred.get('handoff_turn_at') or deferred.get('turn_at'))
            == meta.get('auto_merge_armed_at')):
        return False
    auto = meta.get('auto_merge') or {}
    armed = meta.get('auto_merge_armed') is True
    if armed and auto.get('at') is not None and auto['at'] < (meta.get('auto_merge_armed_at') or 0):
        return True  # A prior turn's result does not settle a newly armed request.
    state = auto.get('state')
    return state in {'queued', 'pending', 'merging', 'resolving_conflict', 'conflict_returning'} or (
        armed and state not in {'blocked', 'failed', 'skipped', 'dismissed'}
    ) or (state in {'merged', 'no_changes'} and bool(deferred.get('merged_commit')))


def _declined_deploy_request(request):
    return (request.get('source') == 'user_prompt'
            and worktree_guard.worktree_deploy_declined(request.get('deploy_summary') or ''))


def _effective_deferred_deploy(meta):
    request = meta.get('deferred_deploy') or {}
    if request.get('requested') and _declined_deploy_request(request):
        return {**request, 'requested': False}
    return request


def _projected_deploy_callback(record):
    meta = record.get('meta')
    if not meta:
        return None
    request = meta.get('deferred_deploy') or {}
    effective = _effective_deferred_deploy(meta)
    if effective != request:
        record = {**record, 'meta': {**meta, 'deferred_deploy': effective}}
    return worktree_integrator.resolve_deploy_callback(record)


def handoff_completion_suppressed(board, session_id, *, record=None, records=None):
    """Delay completion of the handoff turn while its deployment callback is active."""
    if record is None:
        if records is None:
            record = bound_worktree(board, session_id, include_inactive=True)
        elif isinstance(records, dict):
            record = records.get(session_id)
        else:
            record = next((row for row in records if _record_sid(row) == session_id), None)
    if (not record or not record.get('managed_by_tower') or record.get('host') == 'trae'
            or _record_sid(record) != session_id):
        return False
    meta = record['meta']
    handoff = meta.get('deploy_handoff') or {}
    deferred = _effective_deferred_deploy(meta)
    last_human = meta.get('last_human_turn_at') or 0
    reset_at = meta.get('post_deploy_continue_reset_at') or 0
    newest_human = max(reset_at, last_human)
    pending_rej = meta.get('pending_handoff_rejection') or {}
    if (pending_rej.get('request_id')
            and newest_human <= (pending_rej.get('staged_at') or pending_rej.get('turn_at') or 0)):
        return True
    callback = _projected_deploy_callback(record)
    pending = meta.get('pending_post_deploy_continuation') or {}
    if pending.get('batch_id'):
        pending_callback = worktree_integrator.resolve_deploy_callback(record, batch_id=pending['batch_id'])
        terminal_states = {'canceled', 'failed', 'dismissed', 'superseded', 'reported'}
        pending_watermark = max(
            pending.get('staged_at') or pending.get('turn_at') or pending.get('at') or 0,
            pending.get('handoff_turn_at') or 0,
            pending.get('handoff_recorded_at') or 0,
            (pending_callback or {}).get('handoff_turn_at') or 0,
            (pending_callback or {}).get('handoff_recorded_at') or 0,
            (handoff.get('request') or {}).get('handoff_recorded_at') or 0,
            (handoff.get('request') or {}).get('handoff_turn_at') or 0,
            (handoff.get('request') or {}).get('turn_at') or 0,
        )
        if (newest_human <= pending_watermark
                and (pending_callback or {}).get('state') not in terminal_states
                and (not handoff or handoff.get('batch_id') != pending['batch_id'] or (
                    handoff.get('continuation_state') not in terminal_states
                    and handoff.get('state') != 'dismissed'
                    and not handoff.get('dismissed')
                    and (handoff.get('deferred_install') or {}).get('status') != 'waiting'
                    and not worktree_integrator._is_implicit_source(handoff)))):
            return True
    if callback:
        if (callback['state'] not in _ACTIVE_DEPLOY_CALLBACK_STATES or callback['batch_state'] == 'deferred_waiting'
                or newest_human > max(callback['handoff_turn_at'] or 0,
                                      callback.get('handoff_recorded_at') or 0)):
            return False
        if callback['batch_id']:
            return True
        return _deferred_handoff_waiting(board, record, deferred)

    # Direct-child deployments and reports written before integrator linkage.
    pending = meta.get('pending_post_deploy_continuation') or {}
    reset_at = meta.get('post_deploy_continue_reset_at') or 0
    request = handoff.get('request') or {}
    handoff_at = worktree_integrator._handoff_request_at(handoff)
    deferred_at = deferred.get('at') or deferred.get('turn_at') or 0
    if handoff and handoff_at >= deferred_at:
        turn_at = request.get('handoff_turn_at') or request.get('turn_at') or handoff_at
        if (max(reset_at, last_human) > max(turn_at, request.get('handoff_recorded_at') or 0)
                or worktree_integrator._is_implicit_source(handoff)
                or handoff.get('integrator_session_id') or handoff.get('state') == 'dismissed'
                or (handoff.get('deferred_install') or {}).get('status') == 'waiting'
                or handoff.get('continuation_state') in {'failed', 'dismissed', 'superseded', 'canceled', 'reported'}):
            return False
        if pending.get('batch_id') and pending.get('batch_id') == handoff.get('batch_id'):
            return True
        if handoff.get('state') == 'started' and handoff.get('deploy_session_id'):
            return _deploy_status(board, handoff, None) == 'running'
        if handoff.get('state') in {'queued', 'started'}:
            return True
        if handoff.get('state') in {'blocked', 'failed', 'settled', 'completed'}:
            return False
    turn_at = deferred.get('handoff_turn_at') or deferred.get('turn_at') or deferred_at
    return (max(reset_at, last_human) <= max(turn_at, deferred.get('handoff_recorded_at') or 0)
            and _deferred_handoff_waiting(board, record, deferred))


def awaiting_post_deploy_report(board, session_id, *, record=None, records=None):
    return handoff_completion_suppressed(board, session_id, record=record, records=records)


def cancel_post_deploy_report_wait(board, sid):
    """Compatibility entry point for explicit owner cancellation."""
    sid = deploy_parent_for_session(board, sid) or sid
    try:
        worktree_integrator.cancel_deploy_callback(board, sid)
    except WorktreeRequestError as exc:
        if exc.status != 409:
            raise
        return False
    return True


def is_post_deploy_report_followup(followup):
    return (followup.get('internal_worktree_task') == 'post_deploy_report'
            or (str(followup.get('client_request_id') or '').startswith('worktree_post_deploy_')
                and '<tower-post-deploy-report' in (followup.get('original_prompt') or '')))


def finish_post_deploy_report(board, sid, request_id, *, completed, canceled=False):
    """Close a claimed report even when the host finishes before dispatch returns."""
    record = bound_worktree(board, sid, include_inactive=True)
    if not record or _record_sid(record) != sid:
        return
    meta = record['meta']
    pending = meta.get('pending_post_deploy_continuation') or {}
    handoff = meta.get('deploy_handoff') or {}
    if handoff.get('integrator_session_id') or pending.get('batch_id') in (meta.get('deploy_callbacks') or {}):
        worktree_integrator.finish_deploy_callback_report(board, record['session_id'], sid, request_id,
                                                        completed=completed, canceled=canceled)
        return
    if (pending.get('mode') != 'report' or pending.get('request_id') != request_id
            or pending.get('batch_id') != handoff.get('batch_id')):
        return
    next_state = 'reported' if completed else ('canceled' if canceled else 'failed')
    _update_worktree_meta_if_current(worktree_store(board), record, {
        'pending_post_deploy_continuation': None,
        'deploy_handoff': {**handoff, 'continuation_state': next_state},
    }, check=('pending_post_deploy_continuation',))
    notify_scheduler_if_delivery_idle(board, sid)


def deployment_records(board, *, records=None):
    if records is None:
        records = worktree_store(board).list_worktrees()
    return {_record_sid(row): row for row in records if row['managed_by_tower'] and _has_deployment_activity(row)}


def _has_deployment_activity(record):
    meta = record['meta']
    return bool(meta.get('deploy_session_ids') or meta.get('deploy_handoff') or meta.get('deploy_terminal_notice')
                or meta.get('deploy_handoff_warning') or _projected_deploy_callback(record)
                or meta.get('pending_post_deploy_continuation') or meta.get('pending_handoff_rejection')
                or _effective_deferred_deploy(meta).get('requested')
                or (meta.get('auto_merge') or {}).get('state') in _ACTIVE_INTEGRATION_STATES)


def completion_notification_records(board, *, records=None) -> dict:
    """Index all completion-blocking Worktree activity in one caller-owned snapshot."""
    if records is None:
        records = worktree_store(board).list_worktrees()
    if isinstance(records, dict):
        records = records.values()
    return {_record_sid(row): row for row in records if row.get('managed_by_tower') and (
        _has_deployment_activity(row) or row['meta'].get('conflict_activity_guard')
        or _has_conflict_activity(row['meta']) or row['meta'].get('auto_merge_armed') is True
        or row.get('status') in worktree.AUTO_MERGE_STATUSES
    )}


def session_completion_suppression_state(board, sid, task, *, record=None, records=None, allow_prepare=False) -> "str | None":
    """Single authority for running handoffs and silent internal conflict repairs."""
    if record is None:
        if records is not None:
            record = (records.get(sid) if isinstance(records, dict) else
                      next((row for row in records if _record_sid(row) == sid), None))
        if record is None and records is None:
            record = bound_worktree(board, sid, include_inactive=True)
    if (not record or not record.get('managed_by_tower') or record.get('host') == 'trae'
            or _record_sid(record) != sid or task.get('last_error')):
        return None
    guard = _session_conflict_guard(task, record)
    if guard:
        if guard.get('alert_unread'):
            return None
        if guard.get('active'):
            return 'running'
        return 'running' if handoff_completion_suppressed(board, sid, record=record) else 'silent_conflict'
    meta = record['meta']
    if (meta.get('integration_conflict_job')
            or (meta.get('auto_merge') or {}).get('state') in {'resolving_conflict', 'conflict_returning'}):
        return 'running'
    if handoff_completion_suppressed(board, sid, record=record):
        return 'running'
    if (allow_prepare and record.get('status') in worktree.AUTO_MERGE_STATUSES
            and _auto_merge_enabled(board, record) and prepare_post_deploy_report_wait(board, sid)):
        return 'running'
    return None


def conflict_records(board, *, records=None):
    if records is None:
        records = worktree_store(board).list_worktrees()
    return {_record_sid(row): row for row in records if row['managed_by_tower'] and (
        row['meta'].get('conflict_activity_guard')
        or _has_conflict_activity(row['meta'])
    )}


def _has_conflict_activity(meta):
    auto = meta.get('auto_merge') or {}
    return bool(meta.get('integration_conflict_job') or auto.get('attempt')
                or str(auto.get('request_id') or '').startswith('worktree_conflict_'))


def conflict_activity_signature(record):
    meta = (record or {}).get('meta') or {}
    guard = meta.get('conflict_activity_guard') or {}
    return (guard.get('active'), guard.get('alert_unread'), guard.get('settled_at') or guard.get('started_at'))


def _session_conflict_guard(task, record):
    meta = (record or {}).get('meta') or {}
    guard = meta.get('conflict_activity_guard')
    if not guard or task.get('session_id') != _record_sid(record):
        return None
    auto = meta.get('auto_merge') or {}
    if auto.get('job_id') and auto['job_id'] != guard.get('job_id'):
        return None
    if not guard.get('active') and auto.get('state') != 'conflict_returning':
        # Host watchers may publish the end of the old turn late. Only a
        # later turn's start, rather than a completion write, expires it.
        started = max(task.get('prompt_at') or 0, task.get('turn_started_at') or 0)
        if started > (guard.get('settled_at') or guard['started_at']) + 2:
            return None
    return guard


def apply_conflict_activity_guard(board, task, record=None):
    """Return the session view used for business activity and unread counts."""
    if record is None:
        record = conflict_records(board).get(task.get('session_id'))
    guard = _session_conflict_guard(task, record)
    view = dict(task, worktree_conflict_running=bool(
        guard.get('active') if guard else
        ((record or {}).get('meta') or {}).get('integration_conflict_job')
        and task.get('session_id') == _record_sid(record)
    ))
    if guard:
        view.update(guard['baseline'])
        view['_conflict_business_activity'] = True
        view['_conflict_alert_unread'] = bool(guard.get('alert_unread'))
        view['_conflict_alert_at'] = (
            guard.get('settled_at') or guard.get('started_at') or 0
        ) if guard.get('alert_unread') else 0
    return view


def session_has_active_watch(task, *, active_watch_sids=None) -> bool:
    if active_watch_sids is not None:
        return task.get('session_id') in active_watch_sids
    return any(watch.get('status') == 'active' for watch in (task.get('async_watches') or ()))


def session_background_executing(task, *, active_watch=False, active_watch_sids=None) -> bool:
    if active_watch or session_has_active_watch(task, active_watch_sids=active_watch_sids):
        return True
    team = task.get('team') or {}
    error = task.get('last_error')
    if error and not (
        (team.get('final_gate_state') or {}).get('status') == 'accepted'
        and str(error).startswith('终验门禁熔断，待人工裁决。')
    ):
        return False
    if (task.get('handoff_report_pending') is True
            or task.get('worktree_deploy_running') is True
            or task.get('worktree_conflict_running') is True):
        return True
    if task.get('is_draft_creating') or task.get('status') in ('running', 'launching') or team.get('status') == 'running':
        return False
    callback = task.get('deploy_callback') or (task.get('worktree') or {}).get('deploy_callback') or {}
    return (
        callback.get('state') == 'pending'
        or (callback.get('state') == 'armed'
            and callback.get('batch_state') in {'merging', 'queued', 'started', 'deferred_waiting'})
    )


def _latest_positive_timestamp(timestamps):
    return max((value for value in timestamps if type(value) in (int, float) and 0 < value < math.inf),
               default=None)


BACKGROUND_SILENT_HANDOFF_TRIGGERS = frozenset({
    'async_watch', 'schedule', 'schedule_new', 'post_deploy_continue', 'gate_rework', 'async_review_fix',
})


def is_background_turn_trigger(trigger=None, *, request_id=None, followup=None, task=None,
                               session_id=None, data_dir=None) -> bool:
    followup = followup or {}
    task = task or {}
    kind = trigger.get('kind') if isinstance(trigger, dict) else trigger
    kinds = (kind, followup.get('system_trigger_kind'), task.get('_active_background_turn_kind'))
    if (any(isinstance(value, str) and value in BACKGROUND_SILENT_HANDOFF_TRIGGERS for value in kinds)
            or followup.get('input_kind') == 'scheduled'
            or followup.get('intent_source') == 'schedule' or followup.get('_schedule_admission')):
        return True
    request_id = request_id or followup.get('client_request_id')
    if not isinstance(request_id, str) or not request_id:
        return False  # Older triggers for the session cannot identify this turn.
    if request_id.startswith(('schedule_', 'worktree_post_deploy_')):
        return True
    if session_id:
        from tatai.core import turn_triggers

        recorded = turn_triggers.load_session_triggers(session_id, [request_id], data_dir=data_dir)
        return is_background_turn_trigger(recorded.get(request_id))
    return False


def settle_background_periodic_watch(board, session_id, *, request_id=None, final_text=None,
                                     has_error=False, needs_human=False):
    """Settle the exact scheduled turn before any host computes delivery/unread state.

    Missing/late transcripts fail visible and are retried by the next observation.
    The cached verdict is scoped to the request, never to the lifetime of a watch.
    """
    from tatai.core import schedule_engine, turn_triggers

    with board.lock:
        followup = dict(getattr(board, 'followups', {}).get(session_id) or {})
        task = dict(getattr(board, 'sessions', {}).get(session_id) or {})
    request_id = request_id or followup.get('client_request_id') or task.get('_periodic_watch_request_id')
    if not request_id:
        return {}
    has_error = bool(has_error or task.get('last_error') or task.get('stop_requested'))
    needs_human = bool(needs_human or _business_session_needs_human(task, task.get('team'))
                       or task.get('_conflict_alert_unread') or task.get('_deploy_terminal_notice_unread'))
    # Stable receipts must short-circuit before SQLite/transcript reads, including failures.
    cached = task.get('_periodic_watch_verdict') or {}
    if cached.get('request_id') == request_id:
        if cached.get('is_periodic') is False:
            return {}
        if cached.get('is_periodic') is True:
            needs_upgrade = ((has_error and not cached.get('settled_has_error')) or
                             (needs_human and not cached.get('settled_needs_human')))
            explicit_report = False
            if final_text is not None and cached.get('quiet_noop') is True:
                parsed = turn_triggers.parse_watch_control_tags(final_text)
                explicit_report = (not parsed['still_waiting'] or parsed['done'] or
                                   bool(re.search(r'<tower-(?:worktree|merge-to-main|deploy|checkpoint|question|confirm)\b',
                                                  final_text, re.I)))
            if not needs_upgrade and not explicit_report:
                return cached
    trigger = turn_triggers.load_session_triggers(
        session_id, [request_id], data_dir=getattr(board, 'data_dir', None)).get(request_id) or {}
    if trigger.get('kind') != 'async_watch' or trigger.get('watch_trigger') != 'periodic_check':
        if followup.get('system_trigger_kind') != 'async_watch':
            with board.lock:
                current = board.sessions.get(session_id)
                active_request = (board.followups.get(session_id) or {}).get('client_request_id')
                if current is not None and (not active_request or active_request == request_id):
                    current['_periodic_watch_verdict'] = dict(request_id=request_id, is_periodic=False)
        return {}
    started = _latest_positive_timestamp((followup.get('submitted_at'), task.get('turn_started_at'),
                                          task.get('prompt_at')))
    snapshot = task.get('_periodic_watch_snapshot') or {}
    if snapshot.get('request_id') != request_id:
        snapshot = dict(request_id=request_id, started_at=started,
                        last_activity_at=task.get('_bg_prev_activity_at', task.get('last_activity_at')),
                        app_unread=task.get('_bg_prev_app_unread', task.get('app_unread', False)))
    with board.lock:
        current = board.sessions.get(session_id)
        active_request = (board.followups.get(session_id) or {}).get('client_request_id')
        if active_request and active_request != request_id:
            return {}
        if current is not None:
            current['_periodic_watch_snapshot'] = snapshot
            current['_periodic_watch_request_id'] = request_id
            current['_periodic_watch_pending_started_at'] = started
    if final_text is None:
        try:
            from tatai.core.transcripts import read_raw_host_transcript
            messages = read_raw_host_transcript(board, session_id).get('messages') or []
            baseline = followup.get('baseline_count')
            if isinstance(baseline, int):
                messages = messages[baseline:]
            else:
                from tatai.core.turn_metrics import parse_timestamp_seconds
                messages = [m for m in messages if m.get('request_id') == request_id or (
                    started and (ts := parse_timestamp_seconds(m.get('timestamp'))) is not None and ts >= started)]
            replies = [m for m in messages if m.get('role') == 'assistant' and m.get('text')]
            final_text = next((m['text'] for m in reversed(replies) if m.get('phase') == 'final_answer'), None)
            if final_text is None:
                final_text = next((m['text'] for m in reversed(replies) if m.get('is_final') or
                                   m.get('final') or m.get('channel') == 'final'), None)
            if final_text is None and replies:
                final_text = replies[-1]['text']
            needs_human = bool(needs_human or turn_triggers._watch_turn_unsafe(messages))
        except Exception:
            _LOG.warning('Unable to read periodic watch completion for %s', session_id, exc_info=True)
            return {}
    settle = getattr(schedule_engine, 'settle_periodic_watch_turn', None)
    if not callable(settle) or final_text is None:
        return {}
    try:
        verdict = settle(board, session_id, request_id, final_text,
                         has_error=has_error, needs_human=needs_human)
    except Exception:
        _LOG.exception('Unable to settle periodic watch completion for %s', session_id)
        return {}
    if verdict.get('is_periodic'):
        verdict = dict(verdict, request_id=request_id, started_at=started,
                       settled_has_error=bool(has_error), settled_needs_human=bool(needs_human))
        if not verdict.get('quiet_noop') and started:
            verdict['new_watch_created'] = bool(schedule_store.has_active_watch(session_id, created_after=started))
        with board.lock:
            current = board.sessions.get(session_id)
            active_request = (board.followups.get(session_id) or {}).get('client_request_id')
            if current is not None and (not active_request or active_request == request_id):
                current['_periodic_watch_request_id'] = request_id
                current['_periodic_watch_verdict'] = verdict
                current.pop('_periodic_watch_pending_started_at', None)
                if verdict.get('quiet_noop') and current.get('status') == 'completed':
                    current['last_activity_at'] = snapshot.get('last_activity_at')
                    seen = getattr(board, 'read_markers', {}).get(session_id, 0)
                    current['app_unread'] = bool(snapshot.get('app_unread') and
                                                (snapshot.get('last_activity_at') or 0) > seen)
    return verdict


def periodic_watch_view(job, *, task=None, followup=None, session_id=None, data_dir=None):
    """Shared safe projection for the session bar and schedule API."""
    is_periodic = getattr(schedule_store, 'is_periodic_watch', None)
    periodic = is_periodic(job) if callable(is_periodic) else (
        job.get('job_kind') == 'async_watch' and job.get('target_kind') == 'session_followup'
        and job.get('schedule_kind') == 'interval')
    if not periodic:
        return {}
    meta = job.get('watch_meta') or {}
    task, followup = task or {}, followup or {}
    request_id = followup.get('client_request_id')
    team = task.get('team') or {}
    running = followup.get('status') in _FOLLOWUP_RUNNING or team.get('status') == 'running'
    trigger = followup.get('system_trigger') or {}
    if not trigger and running and request_id and session_id:
        from tatai.core import turn_triggers
        trigger = turn_triggers.load_session_triggers(session_id, [request_id], data_dir=data_dir).get(request_id) or {}
    active_check = (trigger.get('kind') == 'async_watch' and trigger.get('watch_trigger') == 'periodic_check'
                    and trigger.get('job_id') == job.get('job_id'))
    return dict(mode='periodic', check_count=meta.get('check_count', 0),
                last_check_at=meta.get('last_check_at'),
                last_check_excerpt=str(meta.get('last_check_excerpt') or '')[:240],
                backoff_intervals=list(meta.get('backoff_intervals') or []),
                recent_checks=[{key: check.get(key) for key in ('at', 'summary', 'outcome', 'request_id')}
                               for check in (meta.get('recent_checks') or [])[-10:] if isinstance(check, dict)],
                checking_now=bool(running and ((request_id and request_id == meta.get('last_check_request_id'))
                                               or active_check or (team.get('turn_id') and
                                               team['turn_id'] == meta.get('last_check_request_id')))))


def watch_handoff_suppressed(task, *, watch_armed_at=None, active_watch=False, team=None,
                             turn_started_at=None) -> bool:
    """Suppress delivery when an active watch belongs to the completed turn."""
    verdict = task.get('_periodic_watch_verdict') or {}
    current_start = _latest_positive_timestamp((turn_started_at, task.get('turn_started_at'), task.get('prompt_at')))
    if ('_periodic_watch_pending_started_at' in task and
            (not current_start or not task.get('_periodic_watch_pending_started_at') or
             current_start <= task['_periodic_watch_pending_started_at'])):
        return False  # No explicit settled quiet receipt: never hide the turn.
    if (verdict.get('request_id') == task.get('_periodic_watch_request_id') and verdict.get('is_periodic')
            and (not current_start or not verdict.get('started_at') or current_start <= verdict['started_at'])):
        if verdict.get('quiet_noop') is True:
            return True
        # A visible periodic report must not inherit its old timer's handoff timestamp.
        turn_start = _latest_positive_timestamp((turn_started_at, task.get('turn_started_at'), task.get('prompt_at')))
        return bool(verdict.get('new_watch_created') or (turn_start and any(w.get('status') == 'active' and
            (w.get('created_at') or 0) >= turn_start for w in task.get('async_watches') or ())))
    if watch_armed_at is None and not active_watch and not session_has_active_watch(task):
        return False
    if team is None:
        team = task.get('team')
    if isinstance(team, dict) and team.get('enabled') is not False:
        outcome = team.get('last_turn_outcome')
        if outcome == 'awaiting_async':
            return True
        if outcome in ('completed', 'paused_checkpoint', 'fuse_warning', 'failed', 'stopped'):
            return False
    if watch_armed_at is None:
        watch_armed_at = _latest_positive_timestamp(
            watch.get(key)
            for watch in (task.get('async_watches') or ()) if watch.get('status') == 'active'
            for key in ('created_at', 'handoff_at')
        )
    turn_start = _latest_positive_timestamp((turn_started_at, task.get('turn_started_at'), task.get('prompt_at')))
    return watch_armed_at is None or turn_start is None or watch_armed_at >= turn_start


def _business_session_needs_human(task, team):
    if team is None:
        team = task.get('team')
    team = team if isinstance(team, dict) else {}
    return bool(
        task.get('needs_input') or task.get('desktop_awaiting_question') or task.get('needs_approval')
        or int(task.get('pending_approvals') or 0) > 0 or task.get('awaiting') or task.get('last_error')
        or teams.checkpoint_requires_human(team.get('checkpoint')) or (team.get('final_gate_state') or {}).get('status') == 'fuse_warning'
    )


def silent_background_watch_handoff(task, *, is_background_turn=False, watch_armed_at=None, active_watch=False,
                                    team=None, turn_started_at=None, has_error=False, needs_human=None) -> bool:
    return bool(
        is_background_turn and not has_error and not task.get('stop_requested')
        and task.get('status') not in {'failed', 'stopped'}
        and not (task.get('_conflict_alert_unread') or task.get('_deploy_terminal_notice_unread'))
        and not (needs_human or _business_session_needs_human(task, team))
        and watch_handoff_suppressed(task, watch_armed_at=watch_armed_at, active_watch=active_watch,
                                    team=team, turn_started_at=turn_started_at)
    )


def business_session_unread(task, seen_at, *, status=None, active_watch=False, watch_armed_at=None,
                            team=None, needs_human=None) -> bool:
    if task.get('_conflict_alert_unread') or task.get('_deploy_terminal_notice_unread'):
        return True
    waiting_non_terminal = (
        task.get('handoff_report_pending') or task.get('worktree_deploy_running')
    )
    if waiting_non_terminal:
        if needs_human is None:
            needs_human = _business_session_needs_human(task, team)
        if not needs_human:
            return False
    return bool(
        (task.get('_conflict_business_activity') or (status or task.get('status')) == 'completed')
        and task.get('app_unread')
        and (task.get('last_activity_at') or task.get('updated_at') or 0) > seen_at
    )


def business_session_unread_activity_at(task):
    return max(task.get('last_activity_at') or task.get('updated_at') or 0,
               task.get('_conflict_alert_at') or 0)


def business_session_unread_viewed(task, viewed_at, *, unread=None):
    if unread is None:
        unread = task.get('unread')
    activity_at = business_session_unread_activity_at(task)
    return bool(unread and activity_at > 0 and viewed_at >= activity_at)


def viewed_target_activity_at(board, sid, *, task=None):
    """Return the current unread activity on a projection without clearing it."""
    if task is None:
        from tatai.web.routes import project_session_viewed_target

        target = project_session_viewed_target(board, sid)
        return None if target is None else target['activity_at']
    view = dict(task)
    tpub = None
    if not view.get('is_repo_integrator'):
        team_info = teams.get_team_session(sid, copy_result=False)
        tpub = teams.serialize_team_session(team_info, slim=True)
        if tpub:
            view['team'] = tpub
            if tpub.get('status') != 'running' and view.get('status') == 'running':
                view['status'] = 'completed'
            if teams.checkpoint_requires_human(tpub.get('checkpoint')):
                view['needs_input'] = True
        record = bound_worktree(board, sid, include_inactive=True)
        if record and record['managed_by_tower'] and _record_sid(record) == sid:
            view = apply_conflict_activity_guard(board, view, record)
            if _has_deployment_activity(record):
                project_deploy_activity(board, view, record)
    with board.lock:
        seen_at = board.read_markers.get(sid, 0)
    return business_session_unread_activity_at(view) if business_session_unread(view, seen_at, team=tpub) else 0


def mark_conflict_guard_read(board, sid, *, task=None):
    """Clear both persistent unread sources and return the business read timestamp."""
    record = conflict_records(board).get(sid)
    if task is None:
        with board.lock:
            task = dict(board.sessions.get(sid) or {})
    guard = _session_conflict_guard(task, record)
    if guard is None:
        return None
    baseline = guard['baseline']
    if baseline.get('app_unread') or guard.get('alert_unread'):
        _update_worktree_meta_if_current(worktree_store(board), record, {
            'conflict_activity_guard': {**guard, 'alert_unread': False,
                                        'baseline': {**baseline, 'app_unread': False}},
        }, check=('conflict_activity_guard', 'auto_merge'))
    return baseline.get('last_activity_at') or baseline.get('updated_at') or 0


def observe_conflict_guard_user_prompt(board, sid, text, when):
    """Release the guard on a native user-message event carrying the new prompt."""
    from tatai.core.transcripts import is_worktree_conflict_trigger

    if not text or is_worktree_conflict_trigger({'role': 'user', 'text': text}):
        return
    record = conflict_records(board).get(sid)
    guard = record['meta'].get('conflict_activity_guard') if record else None
    if guard and not guard.get('active') and when > (guard.get('settled_at') or guard['started_at']):
        _update_worktree_meta_if_current(worktree_store(board), record, {'conflict_activity_guard': None},
                                       check=('conflict_activity_guard',))


def _record_deploy_human_turn(store, record, when):
    meta = record['meta']
    floor_ts = max(meta.get('last_human_turn_at') or 0, meta.get('auto_merge_armed_at') or 0,
                   (meta.get('deferred_deploy') or {}).get('handoff_recorded_at') or 0)
    if when > floor_ts:
        return _update_worktree_meta_if_current(
            store, record, {'last_human_turn_at': when, 'deploy_handoff_warning': None,
                            'pending_handoff_rejection': None, 'orchestration_delivery_blocker': None},
            check=('last_human_turn_at', 'auto_merge_armed_at', 'deferred_deploy'),
        )
    return None


def is_tower_dispatched_or_system_prompt(text) -> bool:
    """Recognize dispatch markers, not the status block also used by human prompts."""
    from tatai.core.transcripts import is_worktree_conflict_trigger
    from tatai.core import hook_protocol

    if not text:
        return False
    return bool(
        is_worktree_conflict_trigger({'role': 'user', 'text': text})
        or hook_protocol.extract_leading_request_id(text)
        or ('<session-board-request>' in text and '</session-board-request>' in text)
        or '<tower-post-deploy-report' in text
        or 'Tower 发布终态回执已送达。' in text
        or ('上线未执行。\n' in text and '不要等待部署回执。' in text)
        or '【Tower 内部任务】' in text
    )


def observe_deploy_user_prompt(board, sid, text, when):
    """Capture native human prompts without letting internal dispatches reset handoffs."""
    if not text or is_tower_dispatched_or_system_prompt(text):
        return
    with board.lock:
        task = board.sessions.get(sid) or {}
        followup = (getattr(board, 'followups', {}) or {}).get(sid) or {}
        if task.get('is_team_worker') or followup.get('status') in _FOLLOWUP_RUNNING | {'needs_approval'}:
            return
    try:
        record = bound_worktree(board, sid, include_inactive=True)
        if record and record.get('managed_by_tower') and _record_sid(record) == sid:
            _record_deploy_human_turn(worktree_store(board), record, when)
    except (OSError, sqlite3.Error):
        _LOG.warning('Unable to record native Worktree prompt for %s', sid, exc_info=True)


def _update_worktree_meta_if_current(store, record, updates, *, check):
    """Apply a change derived from an earlier read only while its inputs still match."""
    with store._write() as conn:
        current = store._decode(conn.execute(
            'SELECT * FROM session_worktrees WHERE session_id=?', (record['session_id'],),
        ).fetchone())
        if (not current or not current['managed_by_tower']
                or any(current['meta'].get(key) != record['meta'].get(key) for key in check)):
            return None
        fields = store._encode({'meta': {**current['meta'], **updates}}, store._WORKTREE_FIELDS)
        return store._update_in_tx(conn, 'session_worktrees', record['session_id'], fields, None)


def _deployment_launches(board):
    owns_lock = getattr(board.lock, '_is_owned', None)
    if owns_lock is not None and owns_lock():
        return _deployment_launches_locked(board)
    with board.lock:
        return _deployment_launches_locked(board)


def _deployment_launches_locked(board):
    return {launch_id: dict(info) for launch_id, info in (vars(board).get('antigravity_launches') or {}).items()
            if info.get('worktree_deploy_source')}


def _restore_antigravity_deploy_launch(board, record, launch_id):
    request_id = 'launch_' + launch_id.replace('-', '')
    with board.lock:
        antigravity_launches(board).setdefault(launch_id, {
            'worktree_deploy_source': record['session_id'], 'worktree_recovered': True,
            'launch_req_id': request_id, 'transport': 'app_sidecar', 'cwd': record['repo_root'],
            'title': '【Tower 主干部署】' + (record['meta'].get('title') or ''),
        })
    antigravity_sidecar(board).register_launch_request(request_id, launch_id)


def _record_children(board, record):
    entries = _deploy_entries(record)
    handoff = record['meta'].get('deploy_handoff') or {}
    for launch_id, info in _deployment_launches(board).items():
        if info['worktree_deploy_source'] == record['session_id']:
            sid = info.get('session_id') or info.get('worktree_finalized_sid')
            if sid and sid not in entries:
                entries[sid] = _deploy_entry(handoff, sid) if handoff.get('launch_id') == launch_id else {
                    'session_id': sid, 'launch_id': launch_id, 'started_at': info.get('created_at'),
                }
    return [entry for sid, entry in entries.items() if sid != _record_sid(record)]


def hidden_deploy_session_ids(board, *, records=None, integrator_children=None, launches=None):
    if records is None:
        records = deployment_records(board)
    hidden = (worktree_integrator.hidden_session_ids(board) if integrator_children is None
              else set(integrator_children))
    for parent_sid, record in records.items():
        hidden.update(sid for sid in _deploy_entries(record) if sid != parent_sid)
        handoff = record['meta'].get('deploy_handoff') or {}
        for key in ('launch_id', 'failed_launch_id'):
            if handoff.get(key):
                hidden.add(handoff[key])
    launches = _deployment_launches(board) if launches is None else launches
    for launch_id, info in launches.items():
        hidden.add(launch_id)
        hidden.update(sid for sid in (info.get('session_id'), info.get('worktree_finalized_sid')) if sid)
    return hidden


def deploy_children_for_parent(board, parent_sid):
    if integrator := worktree_integrator.integrator_row(board, parent_sid):
        return worktree_integrator.deployment_children(integrator)
    record = deployment_records(board).get(parent_sid)
    return _record_children(board, record) if record else []


def deploy_parent_for_session(board, deploy_sid, *, records=None):
    if not deploy_sid:
        return None
    if parent := worktree_integrator.integrator_parent(board, deploy_sid):
        return parent
    launches = _deployment_launches(board)
    if records is None:
        records = deployment_records(board)
    for parent_sid, record in records.items():
        handoff = record['meta'].get('deploy_handoff') or {}
        if parent_sid != deploy_sid and (
            deploy_sid in (handoff.get('launch_id'), handoff.get('failed_launch_id'))
            or deploy_sid in _deploy_entries(record)
            or any(info['worktree_deploy_source'] == record['session_id'] and deploy_sid in (
                launch_id, info.get('session_id'), info.get('worktree_finalized_sid'),
            ) for launch_id, info in launches.items())
        ):
            return parent_sid
    return None


def deployment_turn_active(board, sid):
    if _inactive_main_team(sid):
        return False
    if _has_pending_cli_restart_resume(board, sid):
        return True
    with board.lock:
        followups = vars(board).get('followups', {})
        if (followups.get(sid) or {}).get('status') in _FOLLOWUP_RUNNING | {'needs_approval'}:
            return True
    if teams.is_team_session(sid):
        return ((teams.get_team_session(sid, allow_migration=False) or {}).get('state') or {}).get('status') == 'running'
    target = teams.resolve_single_model_target(sid)
    with board.lock:
        followups = vars(board).get('followups', {})
        task = board.sessions.get(sid) or {}
        if target and target != sid:
            task = board.sessions.get(target) or task
            if (followups.get(target) or {}).get('status') in _FOLLOWUP_RUNNING | {'needs_approval'}:
                return True
        return task.get('status') in {'running', 'starting'} or bool(task.get('status_pending'))


def _active_deploy_child(board, children):
    for entry in reversed(children):
        sid = entry['session_id']
        if deployment_turn_active(board, sid):
            return sid
    return None


def active_deploy_child(board, parent_sid):
    return _active_deploy_child(board, deploy_children_for_parent(board, parent_sid))


def _deploy_status(board, handoff, active_sid):
    state = handoff.get('state')
    if handoff.get('integrator_session_id'):
        return {'started': 'running', 'settled': 'completed'}.get(state, state)
    if state == 'queued':
        return 'running' if handoff.get('launch_id') or active_sid else 'queued'
    if active_sid:
        return 'running'
    if state == 'started':
        if board is None:
            return 'running'
        sid = handoff.get('deploy_session_id')
        with board.lock:
            missing = sid and sid not in board.sessions
        if missing and time.time() - (handoff.get('at') or 0) < _DEPLOY_PENDING_TIMEOUT:
            return 'running'
        return _deploy_turn_state(board, sid) if sid else 'blocked'
    return 'completed' if state == 'settled' else state


def public_worktree(record, *, default_auto_merge=_DEFAULT_AUTO_MERGE, default_auto_deploy=_DEFAULT_AUTO_DEPLOY,
                    board=None, deploy_state=None, store=None, snapshot=None, integration_index=None, slim=False):
    if record is None:
        return None
    store = store or (worktree_store(board) if board is not None else None)
    if default_auto_merge is _DEFAULT_AUTO_MERGE or default_auto_deploy is _DEFAULT_AUTO_DEPLOY:
        settings = snapshot['settings'] if snapshot is not None else store.get_settings() if store else {}
        if default_auto_merge is _DEFAULT_AUTO_MERGE:
            default_auto_merge = settings.get('auto_merge_on_complete', True)
        if default_auto_deploy is _DEFAULT_AUTO_DEPLOY:
            default_auto_deploy = settings.get('auto_deploy_after_merge', True)
    meta = record.get('meta') or {}
    handoff = meta.get('deploy_handoff')
    if deploy_state is None:
        if board is None:
            deploy_state = _deploy_status(None, handoff or {}, None)
        elif handoff or meta.get('deploy_session_ids'):
            deploy_state = _deploy_status(board, handoff or {}, _active_deploy_child(board, _record_children(board, record)))
    if handoff and handoff.get('state') == 'settled' and not handoff.get('integrator_session_id'):
        handoff = {**handoff, 'state': 'started'}
    auto = meta.get('auto_merge')
    if slim:
        legacy_handoff = (auto or {}).get('deploy_handoff')
        handoff = handoff or legacy_handoff
        if handoff:
            handoff = {key: value for key, value in handoff.items() if key != 'final_answer_summary'}
            if not handoff.get('post_deploy_commit') and (legacy_handoff or {}).get('post_deploy_commit'):
                handoff['post_deploy_commit'] = legacy_handoff['post_deploy_commit']
        if auto and 'deploy_handoff' in auto:
            auto = {key: value for key, value in auto.items() if key != 'deploy_handoff'}
        public_meta = {key: meta[key] for key in (
            'default_target_branch', 'merged_target', 'merged_head', 'merged_commit', 'merged_at',
            'bound_session_id', 'auto_merge_on_complete', 'auto_deploy_after_merge', 'title',
        ) if key in meta}
        # Older deploys can have child history with no current handoff. The UI only checks whether it exists.
        if meta.get('deploy_session_ids'):
            entry = meta['deploy_session_ids'][0]
            public_meta['deploy_session_ids'] = [{'session_id': entry.get('session_id')} if isinstance(entry, dict) else entry]
    else:
        public_meta = {key: value for key, value in meta.items()
                       if key not in {'deferred_deploy_context', 'pending_post_deploy_continuation',
                                      'pending_post_deploy_continuations', 'pending_handoff_rejection'}}
    deferred = _effective_deferred_deploy(meta) if meta.get('deferred_deploy') else meta.get('deferred_deploy')
    if 'deferred_deploy' in public_meta:
        public_meta['deferred_deploy'] = deferred
    if not slim and auto and handoff and handoff.get('merged_commit') == meta.get('merged_commit'):
        auto = {**auto, 'deploy_handoff': handoff}
    if snapshot is not None or integration_index is not None:
        integration = _integration_status(store, record, snapshot=snapshot, integration_index=integration_index)
    else:
        integration = _integration_status(store, record) if store else {}
    callback = _projected_deploy_callback(record)
    callback_active = bool(callback and callback['state'] in _ACTIVE_DEPLOY_CALLBACK_STATES)
    auto_state = (auto or {}).get('state') if isinstance(auto, dict) else None
    latest_job_state = ((integration.get('latest_integration_job') or {}).get('state')
                        if isinstance(integration, dict) else None)
    merge_running = (
        auto_state in _ACTIVE_INTEGRATION_STATES
        or latest_job_state in _ACTIVE_INTEGRATION_STATES
    )
    deploy_running = deploy_state in {'queued', 'running'}
    integration_busy = bool(merge_running or deploy_running or callback_active)
    return {**record, **integration, 'meta': public_meta,
            'auto_merge_on_complete': _auto_merge_enabled(board, record, default=default_auto_merge),
            'auto_deploy_after_merge': _auto_deploy_enabled(board, record, default=default_auto_deploy),
            'auto_merge': auto,
            'deferred_deploy': deferred, 'deploy_handoff': handoff,
            'deploy_handoff_warning': meta.get('deploy_handoff_warning'),
            'orchestration_delivery_blocker': meta.get('orchestration_delivery_blocker'),
            'deploy_callback': callback,
            'deploy_terminal_notice': meta.get('deploy_terminal_notice'),
            'deploy_running': deploy_running, 'deploy_completed': deploy_state == 'completed',
            'merge_running': merge_running, 'callback_active': callback_active,
            'integration_busy': integration_busy, 'integration_settled': not integration_busy,
            'gc': meta.get('gc')}


def worktree_integration_state(board, sid, *, record=None):
    """Return authoritative integration/merge/deploy/callback settlement state for a session."""
    if record is None:
        record = bound_worktree(board, sid, include_inactive=True)
    if not record or not record.get('managed_by_tower'):
        return {
            'has_worktree': False,
            'merge_running': False, 'deploy_running': False, 'deploy_completed': False,
            'callback_active': False, 'callback_state': None, 'deploy_state': None,
            'handoff_waiting': False, 'integration_busy': False, 'integration_blocked': False,
            'integration_settled': True, 'last_updated_at': 0.0,
        }
    meta = record.get('meta') or {}
    handoff = meta.get('deploy_handoff') or {}
    auto = meta.get('auto_merge') or {}
    store = worktree_store(board)
    integration = _integration_status(store, record) if store else {}
    latest_job = integration.get('latest_integration_job') or {}
    deploy_state = (
        _deploy_status(board, handoff, _active_deploy_child(board, _record_children(board, record)))
        if handoff or meta.get('deploy_session_ids') else None
    )
    callback = _projected_deploy_callback(record)
    callback_state = callback['state'] if callback else None
    callback_active = bool(callback and callback_state in _ACTIVE_DEPLOY_CALLBACK_STATES)
    merge_running = (
        auto.get('state') in _ACTIVE_INTEGRATION_STATES
        or latest_job.get('state') in _ACTIVE_INTEGRATION_STATES
    )
    deploy_running = deploy_state in {'queued', 'running'}
    handoff_waiting = handoff_completion_suppressed(board, sid, record=record)
    integration_busy = bool(merge_running or deploy_running or callback_active or handoff_waiting)
    last_human = meta.get('last_human_turn_at') or 0
    merge_blocked = auto.get('state') == 'blocked' and (auto.get('at') or 0) >= last_human
    deploy_blocked = (
        (deploy_state == 'blocked' and not (callback and callback_state in {'dispatched', 'reported', 'superseded'}))
        or callback_state == 'failed'
    )
    timestamps = [
        record.get('updated_at') or 0,
        auto.get('at') or 0,
        handoff.get('at') or 0,
        handoff.get('completed_at') or 0,
        latest_job.get('updated_at') or 0,
    ]
    return {
        'has_worktree': True,
        'merge_running': merge_running,
        'deploy_running': deploy_running,
        'deploy_completed': deploy_state == 'completed',
        'callback_active': callback_active,
        'callback_state': callback_state,
        'deploy_state': deploy_state,
        'handoff_waiting': handoff_waiting,
        'integration_busy': integration_busy,
        'integration_blocked': bool(not integration_busy and (merge_blocked or deploy_blocked)),
        'integration_settled': not integration_busy,
        'last_updated_at': max(float(ts) for ts in timestamps if isinstance(ts, (int, float))),
    }


def _peer(task):
    return {key: task[key] for key in ('session_id', 'title', 'status', 'provider', 'cwd') if key in task}


@lru_cache(maxsize=1024)
def _external_record(cwd, stamp, data_dir):
    return worktree.inspect_external_worktree(cwd, data_dir=data_dir)


def _external_checkout(cwd, data_dir, *, folder_cache=None):
    if not cwd:
        return None
    visited = []
    def finish(kind, record=None):
        if folder_cache is not None:
            for key in visited:
                folder_cache[key] = (kind, record)
        return record
    try:
        for folder in (Path(cwd), *Path(cwd).parents):
            key = str(folder)
            cached = folder_cache.get(key) if folder_cache is not None else None
            if cached is not None:
                if cached[0] != 'none':
                    return finish(cached[0], cached[1])
                visited.append(key)
                continue
            marker = folder / '.git'
            if marker.is_dir():
                visited.append(key)
                return finish('dir')
            if marker.is_file():
                gitdir = marker.read_text(errors='replace').strip().removeprefix('gitdir:').strip()
                head = folder / gitdir / 'HEAD'
                info = head.stat()
                record = _external_record(str(folder), (info.st_mtime_ns, info.st_ino), data_dir)
                visited.append(key)
                return finish('worktree', record)
            if folder_cache is not None:
                folder_cache[key] = ('none', None)
            visited.append(key)
    except (OSError, ValueError, worktree.WorktreeError):
        return finish('error')
    return finish('none')


def _bound_records(store, *, records=None):
    if records is None:
        records = store.list_worktrees()
    by_id = {record['session_id']: record for record in records}
    by_path = {record['worktree_path']: record for record in records if record['status'] in _LIVE_CHECKOUT}
    for record in records:
        bound = record['meta'].get('bound_session_id')
        if bound:
            by_id[bound] = record
    return by_id, by_path


def _checkout_for(task, by_id, by_path, data_dir, *, external=True, external_cache=None, folder_cache=None):
    cwd = task.get('cwd')
    record = by_id.get(task.get('session_id')) or by_path.get(cwd)
    if record is None and external:
        if external_cache is not None and cwd in external_cache:
            return external_cache[cwd]
        result = _external_checkout(cwd, data_dir, folder_cache=folder_cache)
        if external_cache is not None:
            external_cache[cwd] = result
        return result
    return record


def is_operator_worktree_exempt(board, *session_ids, launch_id=None, native_id=None, role_id=None):
    """Resolve the worker's own identity, never the shared coordinator's active role."""
    def explicit_role(value):
        return isinstance(value, str) and bool(value.strip())

    def role_from(value, *, followup=False):
        if not isinstance(value, Mapping):
            return None
        rid = value.get('team_role_id')
        if explicit_role(rid):
            return rid
        meta = value.get('team_meta' if followup else 'team_role_spec')
        return meta.get('role_id' if followup else 'id') if isinstance(meta, Mapping) else None

    if explicit_role(role_id):
        return teams.is_operator_role_id(role_id)
    lock = getattr(board, 'lock', None)
    if launch_id and board is not None:
        with lock if lock is not None else nullcontext():
            rid = role_from(antigravity_launches(board).get(launch_id))
            if explicit_role(rid):
                return teams.is_operator_role_id(rid)
    candidates = []
    for sid in (native_id, *session_ids):
        if not isinstance(sid, str) or not sid:
            continue
        ids = [sid]
        if session_hosts.ANTIGRAVITY_ID.fullmatch(sid):
            ids.append(session_hosts.canonical('antigravity', sid))
        for cid in ids:
            if cid not in candidates:
                candidates.append(cid)
    if board is not None:
        with lock if lock is not None else nullcontext():
            sessions = getattr(board, 'sessions', None) or {}
            followups = getattr(board, 'followups', None) or {}
            for cid in candidates:
                task = sessions.get(cid) or {}
                rid = task.get('team_role_id') if isinstance(task, Mapping) else None
                if not explicit_role(rid):
                    rid = role_from(followups.get(cid), followup=True)
                if explicit_role(rid):
                    return teams.is_operator_role_id(rid)
    for cid in candidates:
        origin = teams.resolve_worker_session_origin(cid)
        if not origin and board is not None:
            data_dir = getattr(worktree_store(board), 'data_dir', None)
            if data_dir is not None:
                origin = teams.resolve_worker_session_origin(cid, data_dir=data_dir)
        if origin:
            return teams.is_operator_role_id(origin.get('role_id'))
    return False


def bound_worktree(board, *session_ids, launch_id=None, native_id=None, include_inactive=False):
    """Resolve a checkout through board, launch or hidden team worker identity."""
    ids = [sid for sid in session_ids if sid]
    if isinstance(native_id, str) and native_id:
        ids.append(native_id)
        if session_hosts.ANTIGRAVITY_ID.fullmatch(native_id):
            ids.append(session_hosts.canonical('antigravity', native_id))
    if launch_id:
        with board.lock:
            launch = antigravity_launches(board).get(launch_id) or {}
            ids.extend(sid for sid in (launch_id, launch.get('session_id'), launch.get('team_root_session_id')) if sid)
    if not ids:
        return None
    ids.extend(root for sid in tuple(ids) if (root := teams.root_for_worker_session(sid)))
    with board.lock:
        tasks = []
        for sid in ids:
            if sid in board.sessions:
                task = dict(board.sessions[sid])
                task['session_id'] = task.get('session_id') or sid
                tasks.append(task)
    store = worktree_store(board)
    try:
        by_id, by_path = _bound_records(store)
    except sqlite3.DatabaseError as exc:
        # Let ordinary file previews use their existing scope when there are no
        # managed checkouts. Launches and hook enforcement still require the store.
        if include_inactive or launch_id or native_id or (Path(store.data_dir) / 'worktrees').exists():
            raise
        _LOG.warning('Worktree bindings unavailable: %s', exc)
        return None
    if not include_inactive:
        by_id = {sid: record for sid, record in by_id.items() if record['status'] in _LIVE_CHECKOUT}
    for sid in ids:
        if record := by_id.get(sid):
            return record
    for task in tasks:
        if record := _checkout_for(task, by_id, by_path, str(store.data_dir), external=False):
            return record
    # No filesystem probing for ordinary project paths. Never run Git under board.lock.
    root = Path(os.path.abspath(os.path.expanduser(os.fspath(store.data_dir)))) / 'worktrees'
    owns_lock = getattr(board.lock, '_is_owned', None)
    if owns_lock and owns_lock():
        return None
    for task in tasks:
        cwd = task.get('cwd')
        if not isinstance(cwd, str):
            continue
        try:
            parts = Path(cwd).relative_to(root).parts
        except ValueError:
            continue
        if len(parts) < 2 or any(part.startswith('.') for part in parts[:2]):
            continue
        checkout = root.joinpath(*parts[:2])
        key = str(checkout)
        with _RECOVERY_LOCK:
            try:
                stamp = checkout.stat().st_mtime_ns
            except OSError:
                stamp = None
            cached = _RECOVERY_NEGATIVE.get(key)
            if cached and cached[1] == stamp and time.monotonic() - cached[0] < _RECOVERY_NEGATIVE_TTL:
                continue
            # Another caller may have persisted the ownership while we waited.
            current_by_id, current_by_path = _bound_records(store)
            recovered = next((current_by_id[sid] for sid in ids if sid in current_by_id), None)
            recovered = recovered or current_by_path.get(key)
            if not recovered:
                recovered = worktree.recover_managed_worktree_path(
                    store, cwd, data_dir=store.data_dir, hint_session_ids=tuple(ids))
            if not recovered:
                _RECOVERY_NEGATIVE[key] = (time.monotonic(), stamp)
                # Retain only unexpired failures, bounding a long-running board's cache.
                now = time.monotonic()
                for old_key, value in tuple(_RECOVERY_NEGATIVE.items()):
                    if now - value[0] >= _RECOVERY_NEGATIVE_TTL:
                        _RECOVERY_NEGATIVE.pop(old_key, None)
                continue
            _RECOVERY_NEGATIVE.pop(key, None)
        board.bump_event_seq()
        if ((include_inactive or recovered['status'] in _LIVE_CHECKOUT)
                and (recovered['session_id'] in ids or _record_sid(recovered) in ids
                     or recovered['worktree_path'] == key)):
            return recovered
    return None


def _log_worktree_guard_audit(sid, source, tool_name, tool_input, result, reason=''):
    audit = {
        'session_id': sid, 'guard_source': source, 'tool_name': tool_name,
        'result': result, 'deny_reason': ' '.join(str(reason).split())[:160],
        'command_preview': worktree_guard.sanitize_audit_command_preview(tool_input),
    }
    _LOG.warning('worktree_guard_audit %s', json.dumps(audit, ensure_ascii=False))


def check_worktree_deploy_guard(board, sid, tool_name, tool_input, *, launch_id=None, native_id=None,
                                related_session_ids=()):
    if is_operator_worktree_exempt(board, sid, *related_session_ids, launch_id=launch_id, native_id=native_id):
        return None
    # The Codex hook uses this shared Worktree admission check as well.
    denial = check_main_readonly_guard(board, tool_name, tool_input, sid, native_id, launch_id, *related_session_ids)
    if denial:
        _log_worktree_guard_audit(sid, 'main_readonly_guard', tool_name, tool_input,
                                  'deny', denial.get('reason') or denial.get('message', ''))
        return denial
    record = bound_worktree(board, sid, launch_id=launch_id, native_id=native_id)
    if (not record or not record['managed_by_tower'] or record['worktree_path'] == record['repo_root']
            or not Path(record['worktree_path']).is_dir()):
        return None
    verdict = worktree_guard.evaluate_worktree_deploy_command(
        tool_name, tool_input, repo_root=record['repo_root'], worktree_path=record['worktree_path'],
        branch_name=record['branch_name'], target_branch=record['meta'].get('default_target_branch') or '',
    )
    if verdict['allow']:
        if worktree_guard.is_deploy_script_syntax_check_command(
                tool_name, tool_input, repo_root=record['repo_root'], worktree_path=record['worktree_path']):
            _log_worktree_guard_audit(sid, 'worktree_deploy_guard', tool_name, tool_input, 'allow_syntax_check')
        return None
    _log_worktree_guard_audit(sid, 'worktree_deploy_guard', tool_name, tool_input, 'deny', verdict['reason'])
    source_sid = _record_sid(record)
    if sid != source_sid and teams.root_for_worker_session(sid) == source_sid:
        return verdict
    _flush_deferred_auto_merge_arms(board, source_sid)
    store = worktree_store(board)
    with _auto_merge_metadata_lock(board):
        with board.lock:
            original = (board.followups.get(source_sid) or {}).get('original_prompt')
        current = store.get_worktree(record['session_id']) or record
        meta = current['meta']
        deferred = _effective_deferred_deploy(meta)
        command = verdict['blocked_command'][:300]
        if meta.get('deploy_declined') or meta.get('auto_merge_internal') or worktree_guard.worktree_deploy_declined(original):
            return verdict
        enabled = _auto_deploy_enabled(board, current, store=store)
        explicit = deferred.get('source') == 'user_prompt' and deferred.get('requested')
        if meta.get('auto_deploy_armed') is True and not enabled and not explicit:
            return verdict
        if (not deferred.get('requested') and deferred.get('blocked_command') == command
                and not meta.get('auto_merge_armed')
                and _auto_merge_turn_state(board, source_sid, check_completed=False) != 'running'):
            return verdict
        if deferred.get('requested') and deferred.get('turn_at') == meta.get('auto_merge_armed_at'):
            intent = {**deferred, 'blocked_command': command}
            deploy_context = meta.get('deferred_deploy_context')
        else:
            intent = _deploy_intent(record, 'guard_blocked', turn_at=meta.get('auto_merge_armed_at'),
                                    handoff_request_id=meta.get('auto_merge_request_id'),
                                    blocked_command=command)
            deploy_context = None
        if enabled:
            intent['authorized_by_setting'] = True
        saved = store.update_worktree_meta(record['session_id'], {
            'deferred_deploy': intent,
            'deferred_deploy_context': original[:1200] if isinstance(original, str) and original else deploy_context,
        }, allowed_statuses=_LIVE_CHECKOUT)
    if saved:
        board.bump_event_seq()
    return verdict


def _main_deploy_state(board):
    state = vars(board).get('_worktree_main_deploy_state') if hasattr(board, '__dict__') else None
    if not isinstance(state, tuple) or len(state) != 3:
        state = board._worktree_main_deploy_state = ({}, {}, {})
    return state


def _newer_deploy_turn(board, sid, at):
    task = board.sessions.get(sid) or {}
    followup = board.followups.get(sid) or {}
    return any(isinstance(stamp, (int, float)) and stamp > at for stamp in (
        task.get('prompt_at'), task.get('turn_started_at'), followup.get('submitted_at'),
    ))


def record_main_deploy_activity(board, sid, tool_name, tool_input, *, launch_id=None, native_id=None):
    """Observe a deployment tool call without enforcing the isolation policy on main."""
    if is_operator_worktree_exempt(board, sid, launch_id=launch_id, native_id=native_id):
        return False
    if worktree_guard._normalize_key(tool_name) not in worktree_guard._SHELL_TOOLS:
        return False
    at = time.time()
    with board.lock:
        launch = antigravity_launches(board).get(launch_id, {}) if launch_id else {}
        launch_root = launch.get('team_root_session_id')
    root_sid = launch_root or teams.root_for_worker_session(sid) or teams.root_for_worker_session(native_id) or sid
    inputs = _auto_merge_turn_inputs(board, root_sid)
    cwd = inputs[0].get('cwd')
    if not cwd or _classify_auto_merge_turn(board, root_sid, inputs=inputs)[0] != 'running':
        return False
    # The guard exempts calls when both paths are equal. Use a distinct
    # comparison path for classification, preserving the actual command cwd.
    verdict = worktree_guard.evaluate_worktree_deploy_command(
        tool_name, tool_input, repo_root=os.path.join(cwd, '.git'), worktree_path=cwd,
    )
    if verdict['allow']:
        return False
    record = bound_worktree(board, sid, root_sid, launch_id=launch_id, native_id=native_id)
    if record and record['managed_by_tower']:
        return False
    repo_root, checkout = worktree._checkout_roots(cwd)
    if not repo_root or repo_root != checkout:
        return False
    decoded = worktree_guard._decode(tool_input)
    directories = list(worktree_guard._arguments(decoded, worktree_guard._DIRECTORY_KEYS))
    if len(directories) > 1 or (directories and worktree._checkout_roots(
        os.path.join(cwd, directories[0]),
    ) != (repo_root, checkout)):
        return False
    branch = worktree._branch(repo_root)
    if not branch:
        return False
    if worktree_integrator.integrator_parent(board, root_sid):
        return False
    inputs = _auto_merge_turn_inputs(board, root_sid)
    if _classify_auto_merge_turn(board, root_sid, inputs=inputs)[0] != 'running':
        return False
    with board.lock:
        if (root_sid in board.excluded_sessions or _auto_merge_turn_inputs(board, root_sid) != inputs
                or _newer_deploy_turn(board, root_sid, at) or inputs[0].get('cwd') != cwd):
            return False
        armed, _, _ = _main_deploy_state(board)
        if at >= armed.get(root_sid, {}).get('at', 0):
            armed[root_sid] = {
                'repo_root': repo_root, 'branch': branch, 'command': verdict['blocked_command'][:300], 'at': at,
            }
    return True


def observe_main_deploy_hook(board, sid, event, output, *, wait=None):
    if event['hook_event_name'] != 'PreToolUse' or wait or event.get('board_stopped'):
        return
    try:
        from tatai.core import hook_bridge

        if hook_bridge._blocked(output or {}, 'PreToolUse') or (output or {}).get('continue') is False:
            return
        record_main_deploy_activity(
            board, sid, event.get('tool_name'), event.get('tool_input'),
            launch_id=event.get('launch_id'), native_id=event.get('native_session_id') or event['session_id'],
        )
    except Exception:
        _LOG.exception('Unable to observe main deployment for %s', sid)


def _worktree_prompt_permissions(board, record, store, allow_auto_merge, allow_auto_deploy):
    merge_allowed = allow_auto_deploy if allow_auto_merge is None else allow_auto_merge
    use_auto_merge = bool(merge_allowed and _auto_merge_enabled(board, record, store=store))
    use_auto_deploy = bool(use_auto_merge and allow_auto_deploy and _auto_deploy_enabled(board, record, store=store))
    return use_auto_merge, use_auto_deploy


def _insert_worktree_deploy_prompt(prompt, record, use_auto_merge, use_auto_deploy):
    if not record or not record['managed_by_tower']:
        return prompt
    constraint = (worktree_guard.WORKTREE_AUTO_DEPLOY_CONSTRAINT if use_auto_deploy
                  else worktree_guard.WORKTREE_MERGE_ONLY_CONSTRAINT if use_auto_merge
                  else worktree_guard.WORKTREE_HOLD_ONLY_CONSTRAINT)
    previous = max((value for value in worktree_guard.WORKTREE_DEPLOY_CONSTRAINTS if value in prompt),
                   key=len, default=None)
    prompt = prompt.replace(previous, constraint, 1) if previous else constraint + '\n\n' + prompt
    if worktree_guard.WORKTREE_STATUS_MARKER in prompt:
        return prompt
    meta = record.get('meta') or {}
    handoff = meta.get('deploy_handoff') or {}
    warning = meta.get('deploy_handoff_warning') or {}
    callback = _projected_deploy_callback(record)
    lines = worktree_integrator.deployment_status_lines(handoff, callback=callback)
    lines.extend(worktree_guard.build_deploy_callback_guidance(callback))
    if warning.get('message'):
        lines.append(warning['message'])
    if block := worktree_guard.build_worktree_status_block(lines):
        prompt = prompt.replace(constraint, constraint + '\n\n' + block, 1)
    return prompt


def worktree_deploy_prompt(prompt, record, *, board=None, store=None, allow_auto_merge=None, allow_auto_deploy=True,
                            session_id=None, role_id=None):
    if is_operator_worktree_exempt(board, session_id, role_id=role_id):
        return prompt
    permissions = _worktree_prompt_permissions(board, record, store, allow_auto_merge, allow_auto_deploy)
    return _insert_worktree_deploy_prompt(prompt, record, *permissions)


@contextmanager
def worktree_gc_admission(board, sid):
    # Hold the GC lock only until this submission is visible to the collector.
    state = vars(board) if hasattr(board, '__dict__') else {}
    gc_lock = state.get('worktree_gc_lock')
    with (gc_lock if hasattr(gc_lock, '__enter__') and hasattr(gc_lock, '__exit__') else nullcontext()):
        with board.lock:
            admissions = state.get('_worktree_gc_admissions')
            if not isinstance(admissions, dict):
                admissions = board._worktree_gc_admissions = {}
            admissions[sid] = admissions.get(sid, 0) + 1
    try:
        yield
    finally:
        with board.lock:
            admissions[sid] -= 1
            if admissions[sid] == 0:
                admissions.pop(sid)


def _has_other_active_repo_work(board, store, repo_root, *, exclude_sid=None):
    """Return True if another active worktree or main-repo session exists for `repo_root`."""
    for rec in store.list_worktrees(repo_root=repo_root):
        if not rec.get('managed_by_tower'):
            continue
        if exclude_sid and rec.get('session_id') == exclude_sid:
            continue
        if rec.get('status') in {'creating', 'active', 'ready_to_merge'}:
            return True
    try:
        return bool(active_main_sessions(board, repo_root, exclude_session_id=exclude_sid))
    except Exception:
        return False


def restore_cleaned_worktree_cwd(board, sid, *, record=None, read_only=False):
    record = record or bound_worktree(board, sid, include_inactive=True)
    if (not record or not record['managed_by_tower'] or record['status'] != 'cleaned'
            or Path(record['worktree_path']).exists() or not Path(record['repo_root']).is_dir()):
        return False
    with board.lock:
        task = board.sessions.get(sid)
        if not task:
            return False
        task_title = str(task.get('title') or '').strip()
    store = worktree_store(board)
    allow_main_fallback = bool(read_only)
    if not allow_main_fallback:
        pref = store.get_repo_preference(record['repo_root'])
        if pref == 'direct_main' and not _has_other_active_repo_work(board, store, record['repo_root'], exclude_sid=sid):
            allow_main_fallback = True
    if not allow_main_fallback:
        recreated = worktree.recreate_cleaned_worktree(
            record['session_id'], store=store, title=task_title,
        )
        if not recreated.get('ok'):
            _LOG.warning(
                'Failed to recreate cleaned worktree for %s (%s): %s',
                sid, record['repo_root'], recreated.get('error'),
            )
            return False
        new_path = recreated['worktree_path']
        if recreated.get('host') == 'claude' or (recreated.get('meta') or {}).get('claude_trusted'):
            try:
                claude_launch.ensure_trusted_folder(new_path)
            except Exception:
                _LOG.warning('Unable to trust recreated Claude worktree %s', new_path, exc_info=True)
        with board.lock:
            task = board.sessions.get(sid)
            if not task:
                return False
            task['cwd'] = new_path
        board.save_created_threads()
        bump = getattr(board, 'bump_event_seq', None)
        if callable(bump):
            bump()
        return True
    updated = False
    with board.lock:
        task = board.sessions.get(sid)
        if not task:
            return False
        if task.get('cwd') == record['worktree_path']:
            task['cwd'] = record['repo_root']
            updated = True
        restored = task.get('cwd') == record['repo_root']
    if updated:
        board.save_created_threads()
    return restored


def _active_sessions(board, *, snapshot=None, readonly=None):
    from tatai.core import team_orchestrator
    active_team_runs = team_orchestrator.active_team_run_ids()
    with board.lock:
        state = vars(board)
        followups = state.get('followups') or {}
        pending_cli = state.get('pending_cli_followups') or {}
        candidates = []
        for sid, task in board.sessions.items():
            if (task.get('status') == 'waiting_main' or task.get('main_readonly') is True
                    or (task.get('worktree_wait') or {}).get('status') == 'waiting'
                    or task.get('is_team_worker')):
                continue
            followup = followups.get(sid) or {}
            queued = pending_cli.get(sid)
            has_queue = isinstance(queued, dict) or (isinstance(queued, list) and any(isinstance(item, dict) for item in queued))
            if (task.get('status') == 'running' or task.get('needs_input') or task.get('desktop_awaiting_question')
                    or followup.get('status') in _FOLLOWUP_RUNNING | {'needs_approval'}
                    or followup.get('confirmation_pending') or has_queue or sid in active_team_runs):
                candidates.append((sid, dict(task)))
        followups = {sid: dict(followups.get(sid) or {}) for sid, _ in candidates}
    if not candidates:
        return []
    if readonly is None:
        readonly = get_all_session_prefs(worktree_store(board).data_dir, 'worktree')
    integrators = (snapshot['repo_integrators'] if snapshot is not None
                   else worktree_store(board).list_repo_integrators())
    stale_deploy = worktree_integrator.inactive_deploy_children(board, rows=integrators)
    return [
        _peer(dict(task, session_id=task.get('session_id') or sid))
        for sid, task in candidates
        if (readonly.get(sid) or {}).get('main_readonly') is not True
        and (readonly.get(task.get('launch_id')) or {}).get('main_readonly') is not True
        and not teams.root_for_worker_session(sid)
        and not _inactive_main_team(sid)
        and not (sid in stale_deploy and
                 (followups.get(sid) or {}).get('status') not in _FOLLOWUP_RUNNING | {'needs_approval'})
    ]


def _inactive_main_team(sid):
    if not teams.is_team_session(sid):
        return False
    state = (teams.get_team_session(sid, allow_migration=False) or {}).get('state') or {}
    if state.get('status') in {'stopped', 'failed', 'completed'}:
        return True
    checkpoint = state.get('checkpoint')
    if isinstance(checkpoint, dict) and checkpoint.get('kind') == 'service_restart':
        until = checkpoint.get('auto_resume_until')
        return not (isinstance(until, (float, int)) and until > time.time())
    return False


def _main_sessions(active, store, *, by_id=None, by_path=None, external_cache=None, folder_cache=None):
    if by_id is None:
        by_id, by_path = _bound_records(store)
    result = {}
    for task in active:
        cwd = task.get('cwd')
        record = _checkout_for(task, by_id, by_path, str(store.data_dir),
                               external_cache=external_cache, folder_cache=folder_cache)
        if not cwd or (record and record.get('managed_by_tower')
                       and not (record.get('status') == 'cleaned' and cwd == record['repo_root'])):
            continue
        root = project_groups._git_root(os.path.realpath(cwd))
        if root:
            result.setdefault(root, []).append(task)
    return result


def active_main_sessions(board, repo_root, *, exclude_session_id=None, snapshot=None):
    store = worktree_store(board)
    by_id, by_path = _bound_records(store, records=snapshot['worktrees']) if snapshot is not None else (None, None)
    peers = _main_sessions(_active_sessions(board, snapshot=snapshot), store, by_id=by_id, by_path=by_path)
    peers = peers.get(repo_root, [])
    return [peer for peer in peers if peer['session_id'] != exclude_session_id]


def _describe_busy_merge(board, auto, peers, *, source_sid, records=None):
    busy_sessions, seen = [], set()
    for peer in peers:
        sid = peer['session_id']
        if sid == source_sid:
            continue
        parent = deploy_parent_for_session(board, sid, records=records)
        title = peer.get('title')
        if parent:
            sid = parent if parent != source_sid else None
            integrator = worktree_integrator.integrator_row(board, parent)
            title = (integrator or board.sessions.get(parent) or {}).get('title')
        title = title if isinstance(title, str) else ''
        title = ' '.join(''.join(char if char.isprintable() else ' ' for char in title).split())
        if len(title) > 96:
            title = title[:95].rstrip() + '…'
        if parent and not title:
            title = '主干部署任务'
        if sid in seen:
            continue
        busy_sessions.append({'session_id': sid, 'title': title, 'status': peer.get('status') or 'running'})
        seen.add(sid)
        if len(busy_sessions) == 3:
            break

    def suffix(sessions):
        title = sessions[0]['title'] if sessions else ''
        return f'（占用会话「{title}」）' if title else ''

    message = (auto.get('message') or '').removesuffix(suffix(auto.get('busy_sessions')))
    return {**auto, 'busy_sessions': busy_sessions, 'message': message + suffix(busy_sessions)}


def _session_deploy_usage(sid, task, *, active=False):
    usage = task.get('total_usage') or task.get('current_turn_usage' if active else 'last_turn_usage') or {}
    tokens = task.get('total_tokens')
    if tokens is None:
        tokens = usage.get('total_tokens', usage.get('tokens'))
    if tokens is None:
        tokens = task.get('current_turn_tokens' if active else 'last_turn_tokens')
    if task.get('is_team_root') and tokens is None:
        from tatai.core.team_orchestrator import _sum_token_usage_entries

        usage = _sum_token_usage_entries(
            entry['meta'].get('turn_metrics') for entry in teams.list_ledger_entries(sid)
            if entry['entry_kind'] == 'role_reply'
        ) or usage
        tokens = usage.get('tokens')
    return tokens, usage


def project_deploy_activity(board, task, record, *, children=None, child_tasks=None, include_usage=False):
    """Project deployment activity on a copy of the parent session."""
    meta = record['meta']
    handoff = meta.get('deploy_handoff') or {}
    waiting = handoff_completion_suppressed(board, task['session_id'], record=record)
    callback = _projected_deploy_callback(record)
    notice = meta.get('deploy_terminal_notice') or {}
    warning_at = (meta.get('deploy_handoff_warning') or {}).get('at') or 0
    with board.lock:
        seen = (getattr(board, 'read_markers', {}) or {}).get(task['session_id'], 0)
    if warning_at > seen:
        task['last_activity_at'] = max(task.get('last_activity_at') or task.get('updated_at') or 0, warning_at)
        task['app_unread'] = True
        task['_deploy_terminal_notice_unread'] = True
    if handoff.get('integrator_session_id') or not handoff and (callback or notice):
        task.update(handoff_report_pending=waiting, deploy_callback=callback)
        if waiting and warning_at <= seen:
            task['app_unread'] = False
        notice_state = notice.get('callback_state')
        stale_failed_notice = (
            notice_state == 'failed'
            and (meta.get('last_human_turn_at') or 0) > (notice.get('at') or 0)
        )
        if (not stale_failed_notice and notice.get('at', 0) > seen and (notice_state in {'canceled', 'failed'}
                or notice_state == 'superseded' and notice.get('batch_state') == 'blocked')):
            task['last_activity_at'] = max(task.get('last_activity_at') or task.get('updated_at') or 0, notice['at'])
            task['app_unread'] = True
            task['_deploy_terminal_notice_unread'] = True
        return _deploy_status(board, handoff, None)
    children = _record_children(board, record) if children is None else children
    active_sid = _active_deploy_child(board, children)
    state = _deploy_status(board, handoff, active_sid)
    running = waiting or state in {'queued', 'running'}
    latest_sid = handoff.get('deploy_session_id') or (children[-1]['session_id'] if not handoff and children else None)
    task.update(worktree_deploy_running=running, worktree_deploy_session_id=active_sid or latest_sid)
    parent_running = deployment_turn_active(board, task['session_id'])
    with board.lock:
        if child_tasks is None:
            child_tasks = {entry['session_id']: dict(board.sessions.get(entry['session_id']) or {}) for entry in children}
        stops = vars(board)
        stop_at = (stops.get('claude_stop_requests', {}).get(active_sid)
                   or stops.get('antigravity_stop_requests', {}).get(active_sid))
    if not parent_running and running:
        child = child_tasks.get(active_sid, {})
        task.update(status='running', turn_id=child.get('turn_id'),
                    turn_started_at=child.get('turn_started_at') or handoff.get('started_at')
                    or handoff.get('request_at') or handoff.get('at'))
        task.update(stop_requested=bool(child.get('stop_requested') or stop_at),
                    stop_stalled=bool(child.get('stop_stalled') or stop_at and time.time() - stop_at >= 8))
        for key in ('current_turn_tokens', 'current_turn_usage'):
            task.pop(key, None)
            if key in child:
                task[key] = child[key]
    elif not parent_running and state in {'completed', 'blocked'}:
        task['status'] = 'completed'

    deploy_activity = (handoff.get('at') or 0) if state in {'completed', 'blocked'} else 0
    totals = {}
    usage = {}
    for entry in children:
        sid = entry['session_id']
        child = child_tasks[sid]
        if sid != active_sid:
            finished = child.get('completed_at') or child.get('last_activity_at') or child.get('updated_at') or 0
            deploy_activity = max(deploy_activity, finished)
        if not include_usage:
            continue
        tokens, child_usage = _session_deploy_usage(sid, child, active=sid == active_sid)
        if isinstance(tokens, int) and not isinstance(tokens, bool):
            totals[sid] = tokens
        for key, value in child_usage.items():
            if key.endswith('_tokens') and isinstance(value, int) and not isinstance(value, bool):
                usage[key] = usage.get(key, 0) + value
    if totals or usage:
        parent_tokens, parent_usage = _session_deploy_usage(task['session_id'], task)
        if totals:
            task['total_tokens'] = (parent_tokens or 0) + sum(totals.values())
        if usage:
            task['total_usage'] = {**parent_usage,
                                   **{key: (parent_usage.get(key) or 0) + value for key, value in usage.items()}}
    if waiting and warning_at <= seen:
        task['app_unread'] = False
    elif deploy_activity:
        task['last_activity_at'] = max(task.get('last_activity_at') or task.get('updated_at') or 0, deploy_activity)
        if deploy_activity > seen:
            task['app_unread'] = True
    return state or ('queued' if waiting else None)


def mark_deploy_children_read(board, parent_sid):
    from tatai.core.board import _INITIAL_READ_MARKERS_FILE, _read_activity, _state_target
    from tatai.storage.stores import save_read_marker

    record = deployment_records(board).get(parent_sid)
    if not record:
        return
    children = _record_children(board, record)
    with board.lock:
        task = board.sessions.get(parent_sid)
        if task is None:
            return
        parent = dict(task)
        child_tasks = {entry['session_id']: dict(board.sessions.get(entry['session_id']) or {}) for entry in children}
    active = _active_deploy_child(board, children)
    parent = apply_conflict_activity_guard(board, parent, record)
    project_deploy_activity(board, parent, record, children=children, child_tasks=child_tasks)
    for sid, task in child_tasks.items():
        if sid != active and task.get('status') in {'completed', 'stopped', 'failed'}:
            with board.lock:
                current = board.sessions.get(sid)
                unchanged = current is not None and _read_activity(current) == _read_activity(task)
            if unchanged:
                board.mark_read(sid)
    seen = parent.get('last_activity_at') or 0
    with board.lock:
        needs_write = seen > board.read_markers.get(parent_sid, 0)
    if needs_write:
        directory, sources = _state_target('read_markers', paths.READ_MARKERS_FILE, _INITIAL_READ_MARKERS_FILE)
        persisted = save_read_marker(directory, parent_sid, seen, extra_sources=sources)
        with board.lock:
            board.read_markers[parent_sid] = max(board.read_markers.get(parent_sid, 0), persisted)


def annotate_sessions(board, sessions, *, records=None, readonly=None, snapshot=None, slim=False):
    store = worktree_store(board)
    if snapshot is None:
        settings = store.get_settings()
        integration_index = None
    else:
        settings = snapshot['settings']
        if records is None:
            records = snapshot['worktrees']
        integration_index = _build_integration_index(snapshot)
    by_id, by_path = _bound_records(store, records=records)
    waiter_rows = store.list_waiters() if snapshot is None else snapshot['waiters']
    waiters = {}
    for waiter in waiter_rows:
        waiters[waiter['payload'].get('bound_session_id') or waiter['session_id']] = public_waiter(waiter)
    active = _active_sessions(board, snapshot=snapshot, readonly=readonly)
    external_cache = {}
    folder_cache = {}
    main = _main_sessions(active, store, by_id=by_id, by_path=by_path,
                          external_cache=external_cache, folder_cache=folder_cache)
    main_warn_sids = {peer['session_id'] for group in main.values() if len(group) > 1 for peer in group}
    with board.lock:
        _, results, _ = _main_deploy_state(board)
        post_deploy = dict(results)
    for task in sessions:
        if task.get('is_repo_integrator'):
            task['worktree'] = None
            task['worktree_conflict_running'] = False
            continue
        sid = task['session_id']
        task.pop('_worktree_wait_placeholder', None)
        record = _checkout_for(task, by_id, by_path, str(store.data_dir),
                               external_cache=external_cache, folder_cache=folder_cache)
        if record and record.get('managed_by_tower') and record['status'] in _LIVE_CHECKOUT:
            task['cwd'] = record['worktree_path']
        task.update(apply_conflict_activity_guard(board, task, record or {}))
        deploy_state = None
        if (record and record.get('managed_by_tower') and _record_sid(record) == sid
                and _has_deployment_activity(record)):
            deploy_state = project_deploy_activity(board, task, record, include_usage=True)
        task.update(
            worktree=public_worktree(record, default_auto_merge=settings['auto_merge_on_complete'],
                                     default_auto_deploy=settings['auto_deploy_after_merge'],
                                     deploy_state=deploy_state, store=store, integration_index=integration_index,
                                     slim=slim),
            worktree_wait=waiters.get(sid), main_concurrency_warning=None,
        )
        if sid in post_deploy:
            task['post_deploy_commit'] = post_deploy[sid]
        cwd = task.get('cwd')
        if sid in main_warn_sids and cwd and not record:
            root = project_groups._git_root(os.path.realpath(cwd))
            group = main.get(root, ())
            if any(peer['session_id'] == sid for peer in group) and len(group) > 1:
                peers = [peer for peer in group if peer['session_id'] != sid]
                task['main_concurrency_warning'] = {'repo_root': root, 'peer_count': len(peers), 'peers': peers}


def _host_support(host, channel=None, uses_claude=False):
    if host == 'antigravity':
        mode = 'antigravity_app_guard' if (channel or get_antigravity_transport_mode()) == 'app' else 'antigravity_acp'
    elif host in {'codex', 'team', 'claude'}:
        mode = 'claude_explicit_trust' if host == 'claude' or uses_claude else 'native'
    else:
        return {'supported': False, 'mode': 'unsupported', 'reason': 'TRAE 仅支持观测在 IDE 中打开的 Worktree' if host == 'trae' else '宿主不支持隔离会话'}
    return {'supported': True, 'mode': mode, 'reason': None}


def _optional_text(payload, key):
    value = payload.get(key)
    if value is not None and (not isinstance(value, str) or not value.strip() or '\x00' in value):
        raise WorktreeRequestError(f'无效的 {key}')
    return value


def _auto_merge_setting(payload, key='auto_merge_on_complete', *, optional=False):
    value = payload.get(key)
    if not isinstance(value, bool) and not (optional and value is None):
        raise WorktreeRequestError(f'{key} 必须为布尔值')
    return value


def _preflight(board, cwd, host, base_ref=None, *, channel=None, uses_claude=False):
    store = worktree_store(board)
    active = _active_sessions(board)
    # The core recognises managed checkouts even when their desktop reports the
    # original directory. Supply the effective cwd for host-assigned board IDs.
    by_id, by_path = _bound_records(store)
    for session in active:
        record = _checkout_for(session, by_id, by_path, str(store.data_dir), external=False)
        if record and record['status'] in _LIVE_CHECKOUT:
            session['cwd'] = record['worktree_path']
        session['status'] = 'running'
    result = worktree.preflight_worktree(cwd, base_ref=base_ref, active_sessions=active, store=store)
    support = _host_support(host, channel, uses_claude)
    root = result.get('repo_root')
    branches = worktree._output(root, 'for-each-ref', '--format=%(refname:lstrip=2)', 'refs/heads').splitlines() if root else []
    settings = store.get_settings()
    enforce = settings['enforce_isolated_writes']
    result['default_enable_worktree'] = bool(
        support['supported'] and (result['default_enable_worktree'] or (root and enforce))
    )
    return {**result, 'ok': True, 'host_support': support, 'branches': branches,
            'enforce_isolated_writes': enforce, 'main_write_policy': 'isolated_only' if enforce else 'flexible',
            'supports_main_readonly': bool(root and host in _MAIN_READONLY_HOSTS),
            'settings': settings, 'default_auto_merge_on_complete': settings['auto_merge_on_complete'],
            'default_auto_deploy_after_merge': settings['auto_deploy_after_merge'],
            'default_auto_commit_main_after_deploy': settings['auto_commit_main_after_deploy'],
            'default_sync_remote_before_deploy': settings['sync_remote_before_deploy'],
            'quota_bytes': worktree.DEFAULT_THRESHOLDS['max_total_quota_bytes']}


def _disk_gate(preflight, confirmed):
    if (preflight.get('force_confirm_low_disk') or preflight.get('needs_disk_confirm')) and confirmed is not True:
        raise WorktreeRequestError(
            '请确认 Worktree 的磁盘占用', 409,
            code='worktree_disk_confirm_required', preflight=preflight,
        )


def _wait_session(board, waiter, status=None):
    sid = waiter['session_id']
    now = time.time()
    with board.lock:
        old = board.sessions.get(sid) or {}
        board.sessions[sid] = {
            **old, 'session_id': sid, 'title': waiter['title'],
            'provider': waiter['payload']['provider'],
            'cwd': waiter['payload']['cwd'], 'project_name': Path(waiter['repo_root']).name,
            'created_at': waiter['created_at'], 'updated_at': now, 'last_activity_at': now,
            'status': status or ('completed' if waiter['status'] in {'cancelled', 'failed'} else 'waiting_main'),
            'worktree_wait': public_waiter(waiter), 'created_by_board': True,
            'last_error': waiter.get('error_message'), '_worktree_wait_placeholder': True,
        }
        if waiter['status'] in {'cancelled', 'failed'}:
            board.sessions[sid]['completed_at'] = now


def restore_worktree_waiters(board):
    for waiter in worktree_store(board).list_waiters():
        if not waiter['payload'].get('bound_session_id'):
            if waiter['status'] in {'waiting', 'dispatching', 'failed', 'cancelled'}:
                _wait_session(board, waiter)
            elif waiter['status'] in {'dispatched', 'promoted'}:
                _wait_session(board, waiter, 'running')
                record = worktree_store(board).get_worktree(waiter['session_id'])
                if record:
                    board.sessions[waiter['session_id']]['cwd'] = record['worktree_path']


def settle_waiter(board, waiter, sid=None):
    from tatai.core.board import remove_session_row
    from tatai.web.routes import _notify_board_changed

    store = worktree_store(board)
    reservation = waiter['session_id']
    if sid:
        with _auto_merge_metadata_lock(board):
            current = store.get_waiter(reservation)
            if not current or current['payload'].get('bound_session_id') == sid:
                return False
            bound = store.update_waiter(reservation, payload={**current['payload'], 'bound_session_id': sid})
            with board.lock:
                if sid != reservation:
                    remove_session_row(board.sessions, reservation, reason='worktree_waiter_rebound', source='web.handlers.worktree.settle_waiter')
                target = board.sessions.get(sid)
                if target is not None:
                    target['worktree_wait'] = public_waiter(bound)
    else:
        shutil.rmtree(store.data_dir / 'worktree-wait-uploads' / reservation, ignore_errors=True)
        _wait_session(board, waiter)
    _notify_board_changed(board)
    return True


def rollback_worktree(board, record):
    """Release an unused checkout while retaining any changes a host already wrote."""
    store = worktree_store(board)
    if not store.get_worktree(record['session_id']):
        return
    result = worktree.remove_worktree(record, store=store)
    if not result['ok']:
        _LOG.warning('Worktree launch rollback %s: %s', record['session_id'], result.get('error'))
        return
    if record['host'] != 'claude' and record['meta'].get('claude_trusted'):
        claude_launch.revoke_trusted_folder(record['worktree_path'])
    store.delete_worktree(record['session_id'])


def _sync_worktree_manifest(record):
    if (record and record.get('managed_by_tower')
            and record.get('status') in worktree.AUTO_MERGE_STATUSES | {'creating'}):
        return worktree.write_worktree_manifest(record)
    return False


def bind_worktree(board, record, sid, *, arm=True, prompt=None):
    if not record or not sid:
        return False
    store = worktree_store(board)
    current = store.get_worktree(record['session_id'])
    if current and current['meta'].get('bound_session_id') != sid:
        bound = store.update_worktree_meta(current['session_id'], {'bound_session_id': sid},
                                          allowed_statuses=_LIVE_CHECKOUT)
        _sync_worktree_manifest(bound)
        if arm and bound and not bound['meta'].get('auto_merge') and not bound['meta'].get('auto_merge_armed'):
            arm_worktree_auto_merge(board, sid, record=bound, prompt=prompt)
        return bound is not None
    return False


def _auto_merge_turns(board):
    # Worker reservations and Git probe cooldowns live only in this process.
    state = vars(board).get('_worktree_auto_merge_turns') if hasattr(board, '__dict__') else None
    if not isinstance(state, tuple) or len(state) != 3:
        state = board._worktree_auto_merge_turns = (set(), {}, {})
    return state


def _deploy_intent(record, source, *, turn_at=None, handoff_request_id=None, **details):
    now = time.time()
    return {'requested': True, 'source': source, 'at': now, 'host': record['host'], 'turn_at': turn_at,
            'handoff_turn_at': turn_at or now, 'handoff_request_id': handoff_request_id, 'callback_canceled': False,
            **details}


def _deploy_authorized_only_by_setting(intent):
    source = intent.get('source')
    return source != 'user_prompt' and (
        source == 'auto_deploy_setting' or intent.get('authorized_by_setting') is True
    )


def _auto_merge_metadata_lock(board):
    return vars(board).setdefault('_worktree_auto_merge_metadata_lock', threading.RLock())


def arm_worktree_auto_merge(board, sid, *, record=None, prompt=None, internal=False, request_id=None,
                            continuation=False, preserve_turn_policy=False, allow_prompt_deploy_intent=True):
    queue = vars(board).get('_deferred_auto_merge_arms')
    owns_lock = getattr(board.lock, '_is_owned', None)
    after_release = getattr(board.lock, 'after_release', None)
    if queue is not None and callable(after_release) and owns_lock and owns_lock():
        # Persist as soon as admission releases board.lock, before launching the host.
        queue[sid] = {'record': record, 'prompt': prompt, 'internal': internal, 'request_id': request_id,
                      'continuation': continuation, 'preserve_turn_policy': preserve_turn_policy,
                      'allow_prompt_deploy_intent': allow_prompt_deploy_intent}
        after_release(_flush_deferred_auto_merge_arms, board, sid)
        return record
    with _auto_merge_metadata_lock(board):
        _flush_deferred_auto_merge_arms(board, sid)
        return _apply_auto_merge_arm(board, sid, record=record, prompt=prompt, internal=internal,
                                     request_id=request_id, continuation=continuation,
                                     preserve_turn_policy=preserve_turn_policy,
                                     allow_prompt_deploy_intent=allow_prompt_deploy_intent)


def _flush_deferred_auto_merge_arms(board, sid=None):
    queue = vars(board).get('_deferred_auto_merge_arms')
    if not queue:
        return
    with _auto_merge_metadata_lock(board):
        with board.lock:
            pending = [(sid, queue[sid])] if sid in queue else list(queue.items()) if sid is None else []
        for session_id, request in pending:
            try:
                _apply_auto_merge_arm(board, session_id, **request)
            finally:
                with board.lock:
                    if queue.get(session_id) is request:
                        queue.pop(session_id)


def _apply_auto_merge_arm(board, sid, *, record, prompt, internal, request_id, continuation=False,
                          preserve_turn_policy=False, allow_prompt_deploy_intent=True):
    record = record or bound_worktree(board, sid)
    if not record and not internal:
        record = conflict_records(board).get(sid)
    if not record or not record['managed_by_tower']:
        return
    intent = (worktree_guard.detect_worktree_deploy_intent(prompt)
              if allow_prompt_deploy_intent and not (internal or continuation) else {})
    with board.lock:
        is_worker = (board.sessions.get(sid) or {}).get('is_team_worker')
    if is_worker or teams.root_for_worker_session(sid):
        return
    store = worktree_store(board)
    return _arm_worktree_auto_merge(store, record, intent, prompt if allow_prompt_deploy_intent else None,
                                    internal, request_id,
                                    continuation=continuation, preserve_turn_policy=preserve_turn_policy,
                                    allow_prompt_deploy_intent=allow_prompt_deploy_intent)


def _arm_worktree_auto_merge(store, record, intent, prompt, internal, request_id, *, continuation=False,
                             preserve_turn_policy=False, allow_prompt_deploy_intent=True):
    current = store.get_worktree(record['session_id'])
    if not current:
        return
    now = time.time()
    meta = current['meta']
    pending = meta.get('pending_post_deploy_continuation') or {}
    pending_rejection = meta.get('pending_handoff_rejection') or {}
    # Team admission may still report an internal Worktree task in older callers.
    # A durable claim with the matching request promotes it to a mergeable continuation turn.
    if pending.get('mode') == 'report' and pending.get('request_id') == request_id and request_id:
        return current
    continuation = continuation or bool(
        internal and request_id and request_id in {pending.get('request_id'), pending_rejection.get('request_id')}
    )
    if continuation:
        internal = False
    elif preserve_turn_policy and not internal:
        internal = bool(meta.get('auto_merge_internal'))
    auto = meta.get('auto_merge') or {}
    latest = store.get_latest_integration_job(current['session_id'])
    deferred = _effective_deferred_deploy(meta)
    if internal and (meta.get('integration_conflict_job')
            or (latest or {}).get('state') in _ACTIVE_INTEGRATION_STATES
            or deferred.get('requested') and not deferred.get('merged_commit')):
        return current
    if request_id and request_id == meta.get('auto_merge_request_id'):
        return current
    new_human_turn = allow_prompt_deploy_intent and not (internal or continuation or preserve_turn_policy)
    updates = {}
    if new_human_turn:
        updates.update(last_human_turn_at=now, post_deploy_continue_count=0, deploy_handoff_warning=None,
                       pending_handoff_rejection=None)
        updates.update(worktree_integrator.supersede_failed_callback_on_human_turn(meta, at=now))
    if not internal and meta.get('conflict_activity_guard'):
        updates['conflict_activity_guard'] = None
    if current['status'] not in worktree.AUTO_MERGE_STATUSES:
        if updates:
            store.update_worktree_meta(current['session_id'], updates)
        return
    carry_request = None
    if not internal and latest and latest['state'] in {'queued', 'pending', 'conflict_returning'}:
        if latest.get('deploy_requested'):
            request = (latest.get('meta') or {}).get('deploy_request') or deferred
            if request.get('requested') and not request.get('merged_commit'):
                carry_request = request
        _transition_integration_job(store, current, latest, 'skipped', blocker='user_skipped',
                                    message='新回合已开始，原工单已跳过', meta={'reason': 'session_not_ready'}, armed=False)
    prev_arm_at = meta.get('auto_merge_armed_at')
    updates.update(auto_merge_armed=True, auto_merge_armed_at=now, auto_merge_internal=internal,
                   orchestration_delivery_blocker=None,
                   auto_deploy_armed=(not internal and _auto_merge_enabled(None, current, store=store)
                                      and _auto_deploy_enabled(None, current, store=store)),
                   auto_merge_request_id=request_id, integration_conflict_job=None, auto_merge_turn_key=None)
    if not latest and not internal and auto.get('state') in {'queued', 'resolving_conflict', 'merging'}:
        updates['auto_merge'] = {'state': 'skipped', 'reason': 'session_not_ready',
                                 'target_branch': auto.get('target_branch'), 'at': now}
    deferred = carry_request or _effective_deferred_deploy(meta)
    if not internal and intent.get('requested'):
        updates['deferred_deploy'] = _deploy_intent(
            record, 'user_prompt', turn_at=now, handoff_request_id=request_id, deploy_summary=intent['deploy_summary'],
            continue_after_deploy=bool(intent.get('continue_after_deploy')),
        )
        updates['deferred_deploy_context'] = prompt[:1200]
    elif (not internal and (not continuation or carry_request) and deferred.get('requested') and not deferred.get('merged_commit')
          and (carry_request or deferred.get('turn_at') == prev_arm_at
               and (prev_arm_at is not None or deferred.get('source') == 'guard_blocked'))):
        # The next clean merge can carry an unmerged deployment request.
        # Keep the original handoff identity for completion notifications.
        updates['deferred_deploy'] = {
            **deferred, 'turn_at': now, 'handoff_turn_at': deferred.get('handoff_turn_at') or deferred.get('turn_at') or prev_arm_at,
            'handoff_request_id': deferred.get('handoff_request_id') or meta.get('auto_merge_request_id'),
        }
    if continuation:
        if not (request_id or '').startswith(worktree_integrator.HANDOFF_REJECTION_PREFIX):
            updates['deploy_declined'] = False
    elif isinstance(prompt, str) and not internal:
        declined = worktree_guard.worktree_deploy_declined(prompt)
        if not preserve_turn_policy or declined or intent.get('requested'):
            updates['deploy_declined'] = declined
        current_deferred = updates.get('deferred_deploy') or deferred
        current_handoff_turn = prev_arm_at if preserve_turn_policy else now
        belongs_to_turn = (
            current_handoff_turn is not None
            and (current_deferred.get('handoff_turn_at') or current_deferred.get('turn_at')) == current_handoff_turn
        ) or (not preserve_turn_policy and current_deferred.get('turn_at') == now)
        if (declined and current_deferred.get('requested') and not current_deferred.get('merged_commit')
                and belongs_to_turn):
            updates['deferred_deploy'] = {**current_deferred, 'requested': False}
    return store.update_worktree_meta(record['session_id'], updates, allowed_statuses=worktree.AUTO_MERGE_STATUSES)


def _auto_merge_turn_inputs(board, sid):
    with board.lock:
        task = dict(board.sessions.get(sid) or {})
        followup = dict(board.followups.get(sid) or {})
        queued = bool(queued_followups_list(board, sid))
        dispatching = sid in getattr(board, '_dispatching_cli_followups', ())
    return task, followup, queued, dispatching


def _has_pending_cli_restart_resume(board, sid):
    try:
        from tatai.core.cli_restart_resume import has_pending_cli_restart_resume

        return bool(sid and has_pending_cli_restart_resume(board, sid))
    except Exception:
        return False


def _classify_auto_merge_turn(board, sid, *, inputs=None, check_delivery=True):
    """Return the turn phase; async code review is post-hoc alerting only and never blocks delivery."""
    del check_delivery
    if _has_pending_cli_restart_resume(board, sid):
        return 'running', None
    task, followup, queued, dispatching = inputs if inputs is not None else _auto_merge_turn_inputs(board, sid)
    if (not task or task.get('is_team_worker') or task.get('_worktree_wait_placeholder')
            or teams.root_for_worker_session(sid)):
        return 'waiting_input', None
    team = teams.is_team_session(sid)
    if team:
        state = (teams.get_team_session(sid, allow_migration=False) or {}).get('state') or {}
        status = state.get('status')
        outcome = state.get('last_turn_outcome')
        if status == 'running' or worktree_integrator._active_service_restart_checkpoint(state):
            return 'running', None
        if outcome == 'awaiting_async':
            return 'waiting_input', None
        is_fuse_warning = 'fuse_warning' in {status, outcome}
        team_err = state.get('last_error')
        gate_err = isinstance(team_err, str) and team_err.startswith('终验门禁')
        if (status in {'failed', 'stopped'} or outcome in {'failed', 'stopped'}
                or (team_err and not is_fuse_warning and not gate_err)):
            return 'blocked', 'turn_failed'
        if status in {'paused', 'paused_checkpoint'} or state.get('checkpoint') or outcome == 'paused_checkpoint':
            return 'blocked', 'turn_paused'
        if status not in {'completed', 'fuse_warning'} and not (
            status == 'idle' and outcome in {'completed', 'fuse_warning'}
        ):
            return 'waiting_input', None
    task_err = task.get('last_error')
    task_gate_err = isinstance(task_err, str) and task_err.startswith('终验门禁')
    if (task.get('status') in _FAILED_TURNS or followup.get('status') in _FAILED_TURNS
            or task.get('last_event') in {
                'board_stopped', 'stopped_by_board', 'interrupted', 'turn_interrupted', 'turn_aborted',
                'Interrupt', 'StopFailure', 'SessionEnd',
            } or (task_err and not task_gate_err)
            or any(task.get(key) for key in ('interrupted', 'stopped', 'stop_requested'))
            or any(followup.get(key) for key in ('error', 'stopped', 'interrupted'))):
        return 'blocked', 'turn_failed'
    if task.get('status') in {'paused', 'paused_checkpoint'}:
        return 'blocked', 'turn_paused'
    if (queued or dispatching
            or followup.get('status') in {'needs_approval', 'queued'}
            or followup.get('confirmation_stage') == 'restating'
            or any(task.get(key) for key in (
                'needs_input', 'desktop_awaiting_question', 'awaiting', 'needs_approval',
                'pending_approvals', 'pending_questions', 'confirmation_pending',
            )) or any(followup.get(key) for key in ('confirmation_pending', 'pending_questions'))):
        return 'waiting_input', None
    if (task.get('status') in {'running', 'starting'} and not task.get('status_pending')
            or followup.get('status') in _FOLLOWUP_RUNNING):
        return 'running', None
    if task.get('status') != 'completed' or task.get('status_pending'):
        return 'waiting_input', None
    try:
        if schedule_store.has_active_watch(sid):
            return 'waiting_input', None
        if not team:
            record = bound_worktree(board, sid, include_inactive=True)
            arm_at = ((record or {}).get('meta') or {}).get('auto_merge_armed_at')
            has_pending = getattr(schedule_store, 'has_pending_watch_callback', None)
            if arm_at is not None and callable(has_pending) and has_pending(sid, armed_after=arm_at):
                return 'waiting_input', None
    except (OSError, sqlite3.Error, schedule_store.ScheduleValidationError):
        _LOG.warning('Unable to verify async watches for Worktree session %s', sid, exc_info=True)
        return 'waiting_input', None
    approvals = getattr(board, 'approvals', None)
    cached_questions = getattr(getattr(board, 'questions', None), 'cache', {}).get(sid)
    bridge_questions = getattr(followup.get('bridge'), 'pending_questions', None)
    if ((approvals and approvals.pending_count(sid))
            or (cached_questions and time.monotonic() - cached_questions[0] < 2
                and cached_questions[1].get('pending'))
            or (callable(bridge_questions) and bridge_questions())
            or (task.get('provider') == 'claude' and (
                claude_waits(board).pending(sid, 'question') or claude_waits(board).pending(sid, 'permission')))
            or (task.get('provider') == 'antigravity' and (
                antigravity_waits(board).pending(sid, 'question') or antigravity_waits(board).pending(sid, 'permission')))):
        return 'waiting_input', None
    return 'completed', None


def _auto_merge_turn_state(board, sid, *, check_completed=True):
    inputs = _auto_merge_turn_inputs(board, sid)
    if not check_completed:
        task = inputs[0]
        if not teams.is_team_session(sid) and task.get('status') == 'running' and not task.get('status_pending'):
            return 'running'
    phase, _ = _classify_auto_merge_turn(board, sid, inputs=inputs)
    return None if not check_completed and phase == 'completed' else phase


def _record_sid(record):
    return record['meta'].get('bound_session_id') or record['session_id']


def _auto_merge_blocked(result, blocker, message):
    return {**result, 'state': 'blocked', 'blocker': blocker, 'blockers': [blocker],
            'message': message, 'at': time.time()}


def _integration_job_summary(jobs):
    stats = dict.fromkeys(('merged', 'deployed', 'blocked', 'skipped', 'queued'), 0)
    for job in jobs:
        if job['state'] in stats:
            stats[job['state']] += 1
    return {
        'latest_integration_job': jobs[-1] if jobs else None,
        'integration_stats': {'total': len(jobs), **stats},
    }


def _build_integration_index(snapshot):
    jobs_by_session = {}
    for job in snapshot['integration_jobs']:
        jobs_by_session.setdefault(job['worktree_session_id'], []).append(job)
    # The snapshot preserves the store's FIFO order, including ties on created_at.
    summaries = {sid: _integration_job_summary(jobs) for sid, jobs in jobs_by_session.items()}
    leases = {lease['repo_root']: lease for lease in snapshot['repo_leases']}
    return summaries, leases


def _integration_status(store, record, *, snapshot=None, integration_index=None):
    sid = record['session_id'] if record.get('managed_by_tower') else None
    if integration_index is None and snapshot is not None:
        integration_index = _build_integration_index(snapshot)
    if integration_index is None:
        jobs = store.list_integration_jobs(worktree_session_id=sid) if sid is not None else ()
        summary = _integration_job_summary(jobs)
        lease = store.get_repo_lease(record['repo_root'])
    else:
        summaries, leases = integration_index
        summary = summaries.get(sid) or _integration_job_summary(())
        lease = leases.get(record['repo_root'])
        if lease is not None and lease['expires_at'] <= time.time():
            lease = None
    return {**summary, 'repo_lease': lease}


def _integration_turn_key(record):
    meta = record['meta']
    if turn_key := meta.get('auto_merge_turn_key'):
        return turn_key
    if request_id := meta.get('auto_merge_request_id'):
        return f'request:{request_id}'
    return f"turn:{meta.get('auto_merge_armed_at') or record['created_at']}"


def _sync_integration_job(store, record, job, *, armed=None):
    if not job:
        return None
    current = store.get_worktree(record['session_id'])
    latest = store.get_latest_integration_job(record['session_id'])
    if not current or not latest or latest['job_id'] != job['job_id']:
        return job
    if (current['meta'].get('auto_merge_armed')
            and _integration_turn_key(current) != job['turn_key']
            and current['meta'].get('integration_conflict_job') != job['job_id']):
        return job
    meta = job['meta']
    auto = {
        'state': job['state'], 'blocker': job['blocker'], 'blockers': [job['blocker']] if job['blocker'] else [],
        'message': job['message'], 'job_id': job['job_id'], 'blocked_at': job['blocked_at'],
        'at': (meta.get('queue_state_at') if job['state'] == 'queued' else None) or job['updated_at'],
        'target_branch': job['target_branch'], 'head_commit': job['head_commit'], 'merged_commit': job['merged_commit'],
        'dirty_files': meta.get('dirty_files', []), 'dirty_count': meta.get('dirty_count', 0),
        'conflict_files': meta.get('conflict_files', []),
    }
    for key in ('queued_at', 'retry_count', 'max_retries', 'reason', 'merged_head', 'merge_mode_used',
                'auto_committed', 'request_id'):
        if key in meta:
            auto[key] = meta[key]
    if 'busy_sessions' in meta:
        auto['busy_sessions'] = [{k: v for k, v in peer.items() if k != 'visible'} for peer in meta['busy_sessions']]
    if job['conflict_attempts']:
        auto.update(attempt=job['conflict_attempts'], max_attempts=MAX_CONFLICT_RESOLVE_ATTEMPTS)
    updates = {'auto_merge': auto, 'auto_merge_conflict_attempts': (
        0 if job['state'] == 'merged' else job['conflict_attempts']
    )}
    if armed is not None:
        updates['auto_merge_armed'] = armed
    if job['state'] != 'conflict_returning' and current['meta'].get('integration_conflict_job') == job['job_id']:
        updates['integration_conflict_job'] = None
    guard = current['meta'].get('conflict_activity_guard') or {}
    if (guard.get('job_id') == job['job_id'] and guard.get('turn_key') == job['turn_key']
            and guard.get('request_id') == meta.get('request_id')):
        if job['state'] in {'blocked', 'merged', 'deployed', 'skipped', 'queued', 'pending'}:
            blocked = job['state'] == 'blocked'
            settled_state = 'blocked' if blocked else 'completed'
            if guard.get('active') or guard.get('settled_state') != settled_state:
                now = job['updated_at']
                updates['conflict_activity_guard'] = {
                    **guard, 'active': False, 'settled_state': settled_state, 'settled_at': now,
                    'alert_unread': blocked, 'alert_at': now if blocked else None,
                }
    store.update_worktree_meta(record['session_id'], updates)
    return job


def _notify_todo_sink(board, method_name, *args, **kwargs):
    try:
        fn = getattr(board, 'notify_todo_sink', None)
        if callable(fn):
            fn(method_name, *args, **kwargs)
    except Exception:
        pass


def _notify_integration_state(board, record, job):
    if job and job['state'] in {'blocked', 'queued', 'merging', 'deployed'}:
        sid = job.get('bound_session_id') or _record_sid(record)
        if sid:
            _notify_todo_sink(
                board, 'notify_deploy_batch_changed', record['repo_root'], None,
                state=job['state'], target_branch=job.get('target_branch'), source_session_ids=[sid],
            )


def _transition_integration_job(store, record, job, state, *, board=None, blocker=None, message=None, meta=None,
                                armed=None, blocked_at=None, **fields):
    now = time.time()
    meta = {**job['meta'], **(meta or {})}
    if state == 'queued':
        same_queue = job['state'] == state and job['blocker'] == blocker
        meta['queue_state_at'] = (meta.get('queue_state_at') or job['updated_at']) if same_queue else now
    request_id = meta.get('request_id')
    if request_id in (attempts := meta.get('conflict_requests') or {}):
        if state in {'blocked', 'merged', 'deployed', 'skipped', 'queued', 'pending'}:
            meta['conflict_requests'] = {
                **attempts, request_id: {**attempts[request_id], 'state': 'blocked' if state == 'blocked' else 'completed'},
            }
    saved = store.update_integration_job(
        job['job_id'], expected_state=job['state'], state=state, blocker=blocker, message=message,
        blocked_at=blocked_at or (now if state == 'blocked' else None),
        completed_at=now if state in {'merged', 'skipped', 'deployed'} else None,
        meta=meta, **fields,
    )
    synced = _sync_integration_job(store, record, saved, armed=armed)
    if synced and (state != job['state'] or blocker != job['blocker']):
        _notify_integration_state(board, record, synced)
    return synced


def _create_turn_integration(store, record, *, board=None, blocker=None, delivery=None):
    meta = record['meta']
    auto = meta.get('auto_merge') or {}
    previous = auto if auto.get('state') == 'queued' and not auto.get('job_id') else {}
    deferred = _effective_deferred_deploy(meta)
    deploy_request = (deferred if deferred.get('requested') and deferred.get('turn_at') == meta.get('auto_merge_armed_at')
                      else None)
    queued_at = previous.get('queued_at') or time.time()
    job_id = uuid.uuid4().hex
    job = store.create_integration_job(
        job_id, repo_root=record['repo_root'], worktree_session_id=record['session_id'],
        bound_session_id=meta.get('bound_session_id'), turn_key=_integration_turn_key(record),
        branch_name=record['branch_name'],
        target_branch=previous.get('target_branch') or meta.get('default_target_branch') or record['base_ref'],
        state='blocked' if blocker else 'queued', blocker=blocker or previous.get('blocker'),
        message=((delivery or {}).get('deploy_handoff_warning') or {}).get('message')
        or _TURN_BLOCK_MESSAGES.get(blocker) or previous.get('message') or '本轮已进入合回队列',
        blocked_at=time.time() if blocker else previous.get('blocked_at'),
        deploy_requested=bool(deploy_request), deploy_summary=(deploy_request or {}).get('deploy_summary'),
        meta={'queued_at': queued_at, 'retry_count': previous.get('retry_count', 0),
              'turn_internal': bool(meta.get('auto_merge_internal')),
              **(delivery or {}),
              **({'deploy_request': deploy_request} if deploy_request else {}),
              **({'max_retries': previous['max_retries']} if 'max_retries' in previous else {})},
    )
    synced = _sync_integration_job(store, record, job, armed=not blocker and job['state'] == 'queued')
    if synced and synced['job_id'] == job_id:
        _notify_integration_state(board, record, synced)
    return synced


def _turn_was_interrupted(task, followup):
    return bool(followup.get('stopped') or followup.get('interrupted') or task.get('stopped')
                or task.get('interrupted') or task.get('stop_requested')
                or task.get('last_event') in {'board_stopped', 'stopped_by_board', 'turn_aborted', 'turn_interrupted',
                                              'interrupted', 'Interrupt'}
                or task.get('status') in {'stopped', 'interrupted'} or followup.get('status') in {'stopped', 'interrupted'})


def _block_integration_turn(store, record, blocker, *, board=None, job=None, preserve_deploy_request=False):
    if job:
        _transition_integration_job(store, record, job, 'blocked', blocker=blocker,
                                    message=_TURN_BLOCK_MESSAGES[blocker], armed=False, board=board)
    else:
        _create_turn_integration(store, record, blocker=blocker, board=board)
    meta = record['meta']
    deferred = _effective_deferred_deploy(meta)
    if (not preserve_deploy_request and deferred.get('requested') and not deferred.get('merged_commit')
            and (deferred.get('handoff_turn_at') or deferred.get('turn_at')) == meta.get('auto_merge_armed_at')):
        store.update_worktree_meta(record['session_id'], {'deferred_deploy': {**deferred, 'requested': False}})


def _prepare_conflict_resolution(board, sid, record, store, job, *, manual=False):
    """Reserve the original session before releasing the merge worker."""
    if record['host'] == 'trae' or (not manual and _delivery_turn_phase(board, sid) != 'completed'):
        return None
    attempt = job['conflict_attempts'] + 1
    branch = job['target_branch']
    now = time.time()
    request_id = 'worktree_conflict_' + uuid.uuid4().hex
    files = job['meta'].get('conflict_files') or []
    request = {'attempt': attempt, 'target_branch': branch, 'conflict_files': files,
               'manual': manual, 'started_at': now, 'state': 'running'}
    attempts = dict(job['meta'].get('conflict_requests') or {})
    previous_request = job['meta'].get('request_id')
    if attempt > 1 and previous_request and previous_request not in attempts:
        attempts[previous_request] = {
            **request, 'attempt': attempt - 1, 'manual': False,
            'started_at': job['created_at'], 'state': 'blocked',
        }
    attempts[request_id] = request
    team_session = teams.is_team_session(sid)
    with board.lock:
        if session_busy(board, sid):
            return None
        followup = {'status': 'starting', 'client_request_id': request_id, 'updated_at': now}
        task = board.sessions.get(sid) or {}
        baseline = {field: task.get(field) for field in _CONFLICT_BASELINE_FIELDS}
        if not team_session:
            board.followups[sid] = followup
    try:
        job = _transition_integration_job(
            store, record, job, 'conflict_returning', blocker='merge_conflict', conflict_attempts=attempt,
            message=f'检测到与 {branch} 存在冲突，已退回原隔离会话解冲突并复测',
            meta={'request_id': request_id, 'repair_dispatched': False, 'conflict_requests': attempts}, armed=True,
        )
    except Exception:
        with board.lock:
            if board.followups.get(sid) is followup:
                board.followups.pop(sid)
        raise
    if not job:
        with board.lock:
            if board.followups.get(sid) is followup:
                board.followups.pop(sid)
        return None
    guard = (store.get_worktree(record['session_id'])['meta'].get('conflict_activity_guard') or {})
    if guard.get('turn_key') == job['turn_key']:
        baseline = guard['baseline']
    store.update_worktree_meta(record['session_id'], {
        'integration_conflict_job': job['job_id'], 'auto_merge_armed_at': now,
        'auto_merge_request_id': request_id, 'auto_merge_internal': True, 'auto_merge_turn_key': job['turn_key'],
        'conflict_activity_guard': {
            'active': True, 'request_id': request_id, 'job_id': job['job_id'], 'turn_key': job['turn_key'],
            'manual': manual, 'started_at': now, 'baseline': baseline, 'alert_unread': False, 'alert_at': None,
        },
    })
    file_list = '\n'.join(f'- {path!r}' for path in files) or '请通过 Git 检查冲突文件。'
    prompt = (
        f'【Tower 内部任务】解冲突并复测（第 {attempt} 次）\n'
        f'目标主干分支：{branch}\n隔离目录：{record["worktree_path"]}\n'
        f'冲突文件：\n{file_list}\n'
        f'仅在隔离目录合并最新的本地主干分支 {branch}，解决所有冲突、运行相关测试并提交。'
        '测试通过后才提交，测试失败时请修复并重跑。保留冲突双方需要的改动。严禁修改主仓或部署。'
    )
    return job, prompt, request_id


def _dispatch_conflict_resolution(board, sid, record, store, prepared):
    from tatai.core.dispatch import dispatch_worktree_conflict_followup
    from tatai.core.team_orchestrator import start_team_turn

    job, prompt, request_id = prepared
    request = job['meta']['conflict_requests'][request_id]
    try:
        team_session = teams.is_team_session(sid)
        current = store.get_integration_job(job['job_id'])
        if (not current or current['state'] != 'conflict_returning'
                or current['meta'].get('request_id') != request_id):
            with board.lock:
                followup = board.followups.get(sid) or {}
                if followup.get('client_request_id') == request_id and followup.get('status') == 'starting':
                    board.followups.pop(sid, None)
            return
        if team_session:
            start_team_turn(board, sid, prompt=prompt, display_text='解冲突并复测', request_id=request_id,
                            require_idle=True, user_meta={
                                'internal_worktree_task': 'resolve_conflict', 'job_id': job['job_id'],
                                **{key: request[key] for key in ('attempt', 'target_branch', 'conflict_files', 'manual')},
                            })
        else:
            dispatch_worktree_conflict_followup(board, sid, prompt, request_id)
        saved = store.get_integration_job(job['job_id'])
        if saved and saved['state'] == 'conflict_returning' and saved['meta'].get('request_id') == request_id:
            store.update_integration_job(job['job_id'], expected_state='conflict_returning',
                                         meta={**saved['meta'], 'repair_dispatched': True})
    except Exception as exc:
        _LOG.exception('Worktree conflict resolution launch failed for %s', sid)
        with board.lock:
            followup = board.followups.get(sid) or {}
            if followup.get('client_request_id') == request_id and followup.get('status') == 'starting':
                followup.update(status='failed', error=str(exc)[:180])
        saved = store.get_integration_job(job['job_id'])
        if saved and saved['state'] == 'conflict_returning' and saved['meta'].get('request_id') == request_id:
            _transition_integration_job(
                store, record, saved, 'blocked', blocker='merge_conflict', armed=False,
                message=f'解冲突复测任务派发失败：{str(exc)[:180]}', board=board,
            )
    finally:
        board.bump_event_seq()


def _deploy_info(record, branch, commit):
    return {
        'repo_root': record['repo_root'], 'target_branch': branch, 'merged_commit': commit,
        'state': 'queued', 'at': time.time(),
        'message': '已合回主干，等待主干空闲后自动在主干目录执行部署',
    }


def _armed_deploy_handoffs(board):
    # Only this Board's successful launches can authorize a post-deployment commit.
    state = vars(board).get('_worktree_armed_deploy_handoffs') if hasattr(board, '__dict__') else None
    if not isinstance(state, dict):
        state = board._worktree_armed_deploy_handoffs = {}
    return state


def _queue_deploy_handoff(board, store, record, branch=None, commit=None, *, request_at=None,
                          integration_job_id=None, manual=False):
    current = store.get_worktree(record['session_id'])
    if not current:
        return None
    deferred = _effective_deferred_deploy(current['meta'])
    handoff = current['meta'].get('deploy_handoff') or {}
    if not deferred.get('requested') or (request_at is not None and request_at != deferred.get('at')):
        return None
    branch = branch or deferred.get('target_branch')
    commit = commit or deferred.get('merged_commit')
    if not commit or not branch:
        return None
    request_at = deferred.get('at')
    if handoff and (request_at == handoff.get('request_at') or (
        'request_at' not in handoff and (request_at or 0) <= handoff.get('at', 0)
    )):
        return None
    deferred = {**deferred, 'target_branch': branch, 'merged_commit': commit}
    if handoff.get('state') in {'queued', 'started'} or handoff.get('launch_id'):
        if deferred != current['meta']['deferred_deploy']:
            store.update_worktree_meta(record['session_id'], {'deferred_deploy': deferred})
        return None
    info = _deploy_info(current, branch, commit)
    integrator = worktree_integrator.ensure_repo_integrator(store, current['repo_root'], host=current['host'])
    info.update(request_at=request_at, request=deferred, integrator_session_id=integrator['session_id'],
                manual_delivery_override=manual)
    if integration_job_id:
        info['integration_job_id'] = integration_job_id
    if handoff.get('deployed_commit'):
        info['deployed_commit'] = handoff['deployed_commit']
    return store.update_worktree_meta(record['session_id'], {
        'deferred_deploy': deferred, 'deploy_handoff': info,
        'deploy_session_ids': list(_deploy_entries(current).values()),
    })


def _finish_deploy_handoff(board, store, record_id, launch_id, *, sid=None, error=None, arm=True):
    record = store.get_worktree(record_id)
    if not record:
        return
    with board.lock:
        submitted_at = (board.followups.get(sid) or {}).get('submitted_at')
    handoff = dict(record['meta'].get('deploy_handoff') or {})
    handoff_keys = ('deploy_handoff', 'deploy_session_ids')
    entries = _deploy_entries(record)
    if launch_id not in (handoff.get('launch_id'), handoff.get('failed_launch_id')):
        # Antigravity can report the authoritative UUID after a timeout or
        # after returning a tentative UUID. Preserve that native identity.
        info = _deployment_launches(board).get(launch_id) or {}
        if sid and sid not in entries and info.get('worktree_deploy_source') == record_id:
            previous_sid = handoff.get('deploy_session_id')
            prior = entries.get(previous_sid) or {}
            replace_current = prior.get('launch_id') == launch_id and info.get('bound_authoritative')
            if not replace_current:
                prior = next((entry for entry in entries.values() if entry.get('launch_id') == launch_id), {})
            entries[sid] = {**prior, 'session_id': sid, 'launch_id': launch_id,
                            'started_at': prior.get('started_at') or info.get('created_at') or time.time()}
            updates = {'deploy_session_ids': list(entries.values())}
            if replace_current:
                updates['deploy_handoff'] = {
                    **handoff, 'deploy_session_id': sid,
                    'deploy_submitted_at': submitted_at,
                }
            if _update_worktree_meta_if_current(store, record, updates, check=handoff_keys) and replace_current:
                with board.lock:
                    armed = _armed_deploy_handoffs(board)
                    if armed.get(record_id) == previous_sid:
                        armed[record_id] = sid
            board.bump_event_seq()
        return
    handoff.pop('launch_id', None)
    handoff.pop('failed_launch_id', None)
    handoff['at'] = time.time()
    if sid:
        handoff.update(state='started', deploy_session_id=sid, deployed_commit=handoff['merged_commit'],
                       started_at=handoff.get('started_at') or handoff['at'],
                       message='已合回主干并在主干目录自动发起部署')
        if submitted_at:
            handoff['deploy_submitted_at'] = submitted_at
        deferred = record['meta'].get('deferred_deploy') or {}
        if deferred.get('at') == handoff.get('request_at'):
            deferred = {**deferred, 'requested': False}
        entries[sid] = {**_deploy_entry(handoff, sid), 'launch_id': launch_id}
        saved = _update_worktree_meta_if_current(store, record, {
            'deploy_handoff': handoff, 'deferred_deploy': deferred,
            'deploy_session_ids': list(entries.values()),
        }, check=(*handoff_keys, 'deferred_deploy'))
        if saved and arm:
            with board.lock:
                _armed_deploy_handoffs(board)[record_id] = sid
    elif error:
        handoff.update(state='blocked', message=error, failed_launch_id=launch_id)
        _update_worktree_meta_if_current(store, record, {'deploy_handoff': handoff}, check=handoff_keys)
    else:
        return
    board.bump_event_seq()
    if error and not sid:
        notify_scheduler_if_delivery_idle(board, _record_sid(record))


def _native_codex_questions_pending(board, sid):
    with board.lock:
        task = board.sessions.get(sid) or {}
        followup = board.followups.get(sid) or {}
        desktop_codex = task.get('provider') == 'codex' and not (
            task.get('is_team_root') or followup.get('team_turn') or followup.get('bridge')
        )
    # Native Codex question inspection can perform socket I/O.
    questions = getattr(board, 'questions', None)
    return desktop_codex and questions and (questions.get(sid) or {}).get('pending')


def _latest_worktree_reply(board, sid, armed_at):
    from tatai.core.outbox import _parse_message_time_sec
    from tatai.core.transcripts import read_raw_host_transcript

    if not armed_at:
        return None, None
    if teams.is_team_session(sid):
        team = teams.get_team_session(sid, allow_migration=False) or {}
        team_cfg = team.get('config') or {}
        coordinator = teams.coordinator_role_id(team_cfg)
        entry_role = teams.entry_role_id(team_cfg)
        for entry in reversed(teams.list_ledger_entries(sid)):
            if entry['created_at'] <= armed_at or entry['entry_kind'] in {'user', 'system_trigger'}:
                break
            meta = entry['meta']
            is_coord = meta.get('is_coordinator')
            authorized_role = (
                teams.is_execution_steward_role(team_cfg, team.get('state'), entry['role_id'])
                or is_coord is True
                or (team_cfg.get('mode') == 'pipeline' and entry['role_id'] == coordinator)
                or (is_coord is None and entry['role_id'] in {coordinator, entry_role})
            )
            if entry['entry_kind'] == 'role_reply' and authorized_role and not any(
                meta.get(key) for key in ('imported_baseline', 'worker_error', 'delegated_to', 'slot_id',
                                          'parallel_batch_id', 'is_intermediate', 'is_mid_turn_reply')
            ):
                text = entry['text']
                for key in ('_worktree_merge_control', '_worktree_deploy_control'):
                    if control := meta.get(key):
                        text = f'{text.rstrip()}\n{control}'
                return text, entry['role_id']
        return None, None
    candidate = None
    for msg in reversed(read_raw_host_transcript(board, sid).get('messages') or ()):
        if msg.get('role') == 'user':
            if candidate:
                stamp, text = candidate
                if stamp == int(stamp) and stamp >= math.floor(armed_at):
                    return text, None
            break
        if (candidate is None and msg.get('role') == 'assistant'
                and msg.get('phase') in (None, '', 'final_answer') and not msg.get('tool_only')):
            stamp = _parse_message_time_sec(msg.get('timestamp'))
            if stamp and stamp >= armed_at:
                return msg.get('text'), None
            if not stamp:
                break
            candidate = stamp, msg.get('text')
    return None, None


def apply_agent_deploy_callback_cancel(board, sid, text=None):
    """Apply a control tag from the current authorized assistant reply."""
    record = bound_worktree(board, sid, include_inactive=True)
    if not record or _record_sid(record) != sid:
        return False
    meta = record['meta']
    turn_at = max(meta.get('auto_merge_armed_at') or 0, meta.get('last_human_turn_at') or 0)
    if text is None:
        if teams.is_team_session(sid) or (meta.get('auto_merge_internal')
                and (meta.get('last_human_turn_at') or 0) <= (meta.get('auto_merge_armed_at') or 0)):
            return False
        if not (meta.get('deploy_callbacks') or _projected_deploy_callback(record)):
            return False
        text, _ = _latest_worktree_reply(board, sid, turn_at)
    command = worktree_guard.parse_worktree_deploy_callback_cancel(text)
    if not command['requested']:
        return False
    with _auto_merge_metadata_lock(board):
        current = worktree_store(board).get_worktree(record['session_id'])
        if not current or any(current['meta'].get(key) != meta.get(key)
                              for key in ('auto_merge_armed_at', 'last_human_turn_at')):
            return False
        try:
            worktree_integrator.cancel_deploy_callback(
                board, sid, batch_id=command['batch_id'], batch_seq=command['batch_seq'],
                reason='model_canceled', actor='model',
            )
        except WorktreeRequestError as exc:
            if exc.status != 409:
                raise
            return False
    return True


_SKIPPED_DEPLOY_HANDOFF_WARNINGS = {
    'internal_turn': '发布交接未生效：当前回合被标记为内部或只读回合，已忽略发布交接标签',
    'deploy_declined': '发布交接未生效：本轮已声明暂不部署，已忽略发布交接标签',
    'auto_deploy_disabled': '发布交接未生效：本会话未启用自动部署，已拒绝发布交接',
    'already_deployed': '发布交接未生效：目标分支的当前提交已部署，本轮没有执行上线',
}


def _read_agent_delivery_decision(board, sid, record):
    meta = record['meta']
    try:
        text, role_id = _latest_worktree_reply(board, sid, meta.get('auto_merge_armed_at'))
    except Exception:
        _LOG.warning('Unable to read assistant delivery decision for %s', sid, exc_info=True)
        text, role_id = None, None
    decision = worktree_guard.parse_worktree_delivery_decision(text)
    action = decision['action']
    if action == 'merge' and meta.get('auto_merge_internal'):
        decision.update(action='hold', summary='', continue_after_deploy=False, rejected_reason='internal_turn',
                        warning='合回交接未生效：当前回合为内部或只读回合，已忽略合回标签')
    elif action == 'deploy' and role_id:
        decision['deploy_parsed']['role_id'] = role_id
    return decision


def _record_delivery_warning(store, record, sid, reason, warning, *, continue_requested=False, revoke_deferred=False):
    meta = record['meta']
    turn_at = meta.get('auto_merge_armed_at')
    previous = meta.get('deploy_handoff_warning') or {}
    if previous and previous.get('turn_at') == turn_at:
        return previous
    now = time.time()
    receipt = {'reason': reason, 'message': warning, 'at': now, 'turn_at': turn_at,
               'continue_requested': bool(continue_requested)}
    updates = {'deploy_handoff_warning': receipt}
    if (continue_requested and turn_at and not meta.get('auto_merge_internal')
            and not (meta.get('auto_merge_request_id') or '').startswith(worktree_integrator.HANDOFF_REJECTION_PREFIX)
            and worktree_integrator._callback_supported(record)):
        request_id = f"{worktree_integrator.HANDOFF_REJECTION_PREFIX}{record['session_id']}_{int(turn_at * 1000)}"
        updates['pending_handoff_rejection'] = {
            'request_id': request_id, 'session_id': sid, 'reason': reason, 'message': warning,
            'turn_at': turn_at, 'staged_at': now,
        }
    if revoke_deferred:
        deferred = meta.get('deferred_deploy') or {}
        handoff = meta.get('deploy_handoff') or {}
        if (deferred.get('requested') and deferred.get('turn_at') == turn_at
                and (not handoff or handoff.get('request_at') != deferred.get('at'))):
            updates['deferred_deploy'] = {**deferred, 'requested': False}
    store.update_worktree_meta(record['session_id'], updates)
    _LOG.warning('Worktree delivery handoff rejected for %s: %s', sid, reason)
    return receipt


def _read_agent_deploy_handoff(board, sid, record):
    decision = _read_agent_delivery_decision(board, sid, record)
    if decision['action'] == 'deploy':
        return decision['deploy_parsed']
    return {key: decision[key] for key in ('rejected_reason', 'warning')}


def _has_explicit_deploy_intent(deferred, turn_at):
    return bool(deferred.get('requested') and deferred.get('source') in {'user_prompt', 'manual_merge_deploy'}
                and deferred.get('turn_at') == turn_at)


def _decide_deploy_handoff(record, deferred, *, store, no_changes, target_commit, enabled, explicit, summary=None):
    """Return (reason, message) on refusal, or (None, None) on admission."""
    meta = record['meta']
    reason = None
    if meta.get('auto_merge_internal'):
        reason = 'internal_turn'
    elif meta.get('deploy_declined') or _declined_deploy_request(deferred):
        reason = 'deploy_declined'
    elif not explicit and not enabled:
        reason = 'auto_deploy_disabled'
    elif not explicit and no_changes and target_commit:
        integrator = store.get_repo_integrator(record['repo_root']) or {}
        if (target_commit == integrator.get('last_deployed_commit')
                and not worktree_integrator.app_distribution_pending(
                    integrator, target_commit, summary or (deferred or {}).get('deploy_summary'))):
            reason = 'already_deployed'
    return reason, _SKIPPED_DEPLOY_HANDOFF_WARNINGS.get(reason)


def _handoff_target_branch(store, record):
    job = store.get_integration_job_by_turn(record['session_id'], _integration_turn_key(record))
    if job:
        return job['target_branch']
    meta = record['meta']
    auto = meta.get('auto_merge') or {}
    previous_target = auto.get('target_branch') if auto.get('state') == 'queued' and not auto.get('job_id') else None
    return previous_target or meta.get('default_target_branch') or record.get('base_ref')


def is_authorized_deploy_continue_handoff(board, sid, draft_text, *, checkout=None, cwd=None) -> bool:
    """Check whether the draft can hand off to deployment and resume afterward."""
    try:
        if checkout is None:
            checkout = bound_worktree(board, sid)
        if not checkout or not checkout['managed_by_tower'] or checkout.get('host') == 'trae':
            return False
        path = Path(checkout['worktree_path']).resolve()
        if path == Path(checkout['repo_root']).resolve() or (cwd is not None and not Path(cwd).resolve().is_relative_to(path)):
            return False
        meta = checkout.get('meta') or {}
        turn_at = meta.get('auto_merge_armed_at')
        if meta.get('auto_merge_armed') is not True or not turn_at:
            return False
        decision = worktree_guard.parse_worktree_delivery_decision(draft_text)
        if (decision['action'] != 'deploy'
                or not (decision['continue_after_deploy'] is True or bool(decision.get('post_verify')))
                or decision['rejected_reason']):
            return False
        store = worktree_store(board)
        if not _auto_merge_enabled(board, checkout, store=store):
            return False
        enabled = _auto_deploy_enabled(board, checkout, store=store)
        deferred = _effective_deferred_deploy(meta)
        explicit = _has_explicit_deploy_intent(deferred, turn_at)
        inspection = None
        if enabled and not explicit:
            target = _handoff_target_branch(store, checkout)
            inspection = worktree.inspect_no_changes(checkout, target_branch=target, store=store)
            if inspection is None:
                # The fast path also returns None for unreadable Git state.
                # Confirm the checkout and refs without a merge preview.
                if (checkout.get('status') not in worktree.AUTO_MERGE_STATUSES
                        or not worktree._valid_managed_checkout(checkout, worktree._worktrees_root(None, store))
                        or worktree._operation_in_progress(str(path))):
                    return False
                root = checkout['repo_root']
                branch = worktree._local_branch(root, target or worktree._branch(root))
                if not branch or branch == checkout['branch_name']:
                    return False
                head = worktree._commit(str(path), 'HEAD')
                target_commit = worktree._commit(root, worktree._local_ref(branch))
                if not worktree.dirty_files(str(path)) and worktree._already_merged(root, branch, head, target_commit, meta):
                    inspection = {'no_changes': True, 'merged_commit': target_commit}
        reason, _ = _decide_deploy_handoff(
            checkout, deferred, store=store, no_changes=bool(inspection and inspection.get('no_changes')),
            target_commit=(inspection or {}).get('merged_commit'), enabled=enabled, explicit=explicit,
            summary=decision['summary'],
        )
        return reason is None
    except Exception:
        _LOG.warning('Unable to verify deployment continuation for %s', sid, exc_info=True)
        return False


def _record_agent_deploy_handoff(board, sid, store, record, result, *, parsed=None):
    meta = record['meta']
    if not meta.get('auto_merge_armed_at'):
        return
    if parsed is None:
        parsed = _read_agent_deploy_handoff(board, sid, record)
    summary, warning = (parsed or {}).get('summary'), (parsed or {}).get('warning')
    if not (summary or warning):
        return
    with _auto_merge_metadata_lock(board):
        record_id = record['session_id']
        current = store.get_worktree(record_id)
        if not current or current['meta'].get('auto_merge_armed_at') != meta['auto_merge_armed_at']:
            return
        current_meta = current['meta']
        deferred = _effective_deferred_deploy(current_meta)
        turn_at = meta['auto_merge_armed_at']
        merge_enabled = _auto_merge_enabled(board, current, store=store)
        enabled = merge_enabled and _auto_deploy_enabled(board, current, store=store)
        explicit = merge_enabled and _has_explicit_deploy_intent(deferred, turn_at)
        if parsed.get('rejected_reason'):
            reason = parsed['rejected_reason']
        elif summary:
            reason, warning = _decide_deploy_handoff(
                current, deferred, store=store, no_changes=result.get('reason') == 'no_changes',
                target_commit=result.get('merged_commit'), enabled=enabled, explicit=explicit,
                summary=summary,
            )
        else:
            reason = parsed['rejected_reason']
        if reason:
            return _record_delivery_warning(
                store, current, sid, reason, warning,
                continue_requested=bool(parsed.get('continue_after_deploy') or parsed.get('post_verify')),
                revoke_deferred=bool(summary),
            )
        previous = current_meta.get('deploy_handoff_warning') or {}
        if previous.get('turn_at') == turn_at:
            return previous
        keep_intent = explicit or (deferred.get('requested') and deferred.get('turn_at') == turn_at
                                   and deferred.get('source') != 'auto_deploy_setting'
                                   and (deferred.get('handoff_turn_at') or deferred.get('turn_at')) == turn_at)
        if keep_intent:
            intent = {**deferred, 'deploy_summary': summary}
        else:
            intent = _deploy_intent(record, 'agent_handoff', turn_at=turn_at,
                                    handoff_request_id=meta.get('auto_merge_request_id'), deploy_summary=summary)
        if parsed.get('post_verify_declared') or parsed.get('post_verify') or parsed.get('explicit_disabled'):
            intent.pop('post_verify_source', None)
            for key in ('post_verify', 'post_verify_auto_close', 'post_verify_declared', 'explicit_disabled'):
                if key in parsed:
                    intent[key] = parsed[key]
        if parsed.get('role_id'):
            intent['role_id'] = parsed['role_id']
        if enabled and not explicit:
            intent['authorized_by_setting'] = True
        intent['continue_after_deploy'] = bool(intent.get('continue_after_deploy') or parsed.get('continue_after_deploy'))
        intent['handoff_recorded_at'] = max(
            turn_at or 0, intent.get('handoff_recorded_at') or 0,
            current_meta.get('last_human_turn_at') or 0, time.time(),
        )
        try:
            intent = worktree_integrator.snapshot_post_deploy_verify(intent, store, current['repo_root'])
        except ValueError as exc:
            return _record_delivery_warning(store, current, sid, 'invalid_post_verify', str(exc),
                                            revoke_deferred=True)
        updates = {'deferred_deploy': intent, 'deploy_handoff_warning': None}
        if not keep_intent:
            updates['deferred_deploy_context'] = None
        store.update_worktree_meta(record_id, updates)


def _handoff_turn_context(board, sid, record):
    with board.lock:
        task = dict(board.sessions.get(sid) or {})
        followup = dict(getattr(board, 'followups', {}).get(sid) or {})
    team = teams.get_team_session(sid, allow_migration=False) if teams.is_team_session(sid) else None
    state = (team or {}).get('state') or {}
    internal = bool(
        task.get('main_readonly') or task.get('is_team_worker') or task.get('is_repo_integrator')
        or followup.get('guest_tool_policy') in {'readonly', 'owner_approval'}
        or followup.get('workflow_read_only') or followup.get('confirmation_stage') == 'restating'
        or (followup.get('internal_worktree_task')
            and followup['internal_worktree_task'] not in turn_triggers.WORKTREE_CONTINUATION_KINDS)
        or state.get('turn_read_only')
        or (state.get('active_internal_worktree_task')
            and state['active_internal_worktree_task'] not in turn_triggers.WORKTREE_CONTINUATION_KINDS)
        or str(followup.get('client_request_id') or '').startswith('worktree_conflict_')
        or (record or {}).get('meta', {}).get('auto_merge_internal')
        or main_readonly_root(board, sid)
    )
    anchor = followup.get('submitted_at') or task.get('turn_started_at') or task.get('prompt_at') or 0
    if type(anchor) not in (int, float) or not math.isfinite(anchor):
        anchor = 0
    return anchor, followup.get('client_request_id'), internal


def _reject_unbound_handoff(board, sid, store, record, anchor, request_id):
    text, _ = _latest_worktree_reply(board, sid, anchor - 0.001)
    decision = worktree_guard.parse_worktree_delivery_decision(text)
    if decision['action'] not in {'merge', 'deploy'} and not decision['rejected_reason']:
        return
    if not record or _record_sid(record) != sid:
        reason, detail = 'worktree_record_missing', '未找到可归属本会话的托管隔离目录记录'
    elif not record.get('managed_by_tower'):
        reason, detail = 'worktree_unmanaged', '当前目录不是 Tower 托管的隔离目录'
    else:
        reason, detail = 'worktree_inactive', '托管隔离目录当前已失效或不可用'
    message = '交付交接未生效：' + detail + '，未创建合回或部署任务。'
    warning = {'reason': reason, 'message': message, 'request_id': request_id, 'turn_at': anchor}
    with _auto_merge_metadata_lock(board):
        changed = False
        if record and _record_sid(record) == sid and record.get('managed_by_tower'):
            current = store.get_worktree(record['session_id'])
            if current and current['meta'].get('deploy_handoff_warning') != warning:
                store.update_worktree_meta(record['session_id'], {'deploy_handoff_warning': warning})
                changed = True
        if teams.is_team_session(sid):
            entries = teams.list_ledger_entries(sid, data_dir=store.data_dir)
            duplicate = any(entry['entry_kind'] == 'system'
                            and entry['meta'].get('kind') == 'worktree_handoff_rejected'
                            and entry['meta'].get('request_id') == request_id
                            and entry['meta'].get('turn_at') == anchor for entry in entries)
            if not duplicate:
                teams.append_ledger_entry(sid, 'system', message, data_dir=store.data_dir,
                                          meta={**warning, 'kind': 'worktree_handoff_rejected'})
                changed = True
        if changed or not teams.is_team_session(sid):
            _LOG.warning('Worktree handoff rejected for %s: %s', sid, reason)
            board.bump_event_seq()


def prepare_post_deploy_report_wait(board, sid, *, request_id=None):
    """Persist a final reply's deployment handoff before exposing turn completion."""
    record = bound_worktree(board, sid, include_inactive=True)
    store = worktree_store(board)
    turn_anchor, req_id, is_internal_turn = _handoff_turn_context(board, sid, record)
    valid = bool(record and record.get('managed_by_tower') and record['host'] != 'trae'
                 and _record_sid(record) == sid and record['status'] in worktree.AUTO_MERGE_STATUSES)
    if not valid:
        if not is_internal_turn and turn_anchor > 0:
            _reject_unbound_handoff(board, sid, store, record, turn_anchor, req_id)
        return False
    meta = record['meta']
    req_id = request_id or req_id
    if meta.get('auto_merge_armed') is not True and not is_internal_turn:
        from tatai.core import deploy_queue

        if deploy_queue.ensure_completed_turn_armed(
                board, sid, request_id=req_id, record=record, store=store, turn_anchor=turn_anchor):
            record = store.get_worktree(record['session_id'])
            meta = record['meta']
    if (meta.get('auto_merge_armed') is not True and not is_internal_turn and turn_anchor > 0
            and meta.get('recovered_from') and (meta.get('recovered_at') or 0) >= turn_anchor):
        text, _ = _latest_worktree_reply(board, sid, turn_anchor - 0.001)
        decision = worktree_guard.parse_worktree_delivery_decision(text)
        settled = (store.get_integration_job_by_turn(record['session_id'], 'request:' + req_id)
                   if req_id else store.get_integration_job_by_turn(record['session_id'], 'turn:' + str(turn_anchor - 0.001)))
        if (decision['action'] in {'merge', 'deploy'} or decision['rejected_reason']) and not settled:
            with _auto_merge_metadata_lock(board):
                armed = arm_worktree_auto_merge(board, sid, record=record, request_id=req_id,
                                               allow_prompt_deploy_intent=False)
                if armed and armed['meta'].get('auto_merge_armed') is True:
                    arm_at = min(armed['meta'].get('auto_merge_armed_at') or turn_anchor, turn_anchor - 0.001)
                    record = store.update_worktree_meta(record['session_id'], {'auto_merge_armed_at': arm_at}) or armed
                    meta = record['meta']
    if (meta.get('auto_merge_armed') is True and not meta.get('auto_merge_internal')
            and _auto_merge_enabled(board, record, store=store)):
        parsed = _read_agent_deploy_handoff(board, sid, record)
        deferred = _effective_deferred_deploy(meta)
        result = None
        if (parsed and parsed.get('summary') and _auto_deploy_enabled(board, record, store=store)
                and not _has_explicit_deploy_intent(deferred, meta.get('auto_merge_armed_at'))):
            result = worktree.inspect_no_changes(record, target_branch=_handoff_target_branch(store, record), store=store)
        _record_agent_deploy_handoff(
            board, sid, store, record, {**result, 'reason': 'no_changes'} if result else {}, parsed=parsed or {},
        )
        record = store.get_worktree(record['session_id'])
    return handoff_completion_suppressed(board, sid, record=record)


def _merge_lease_keys(lease):
    return {key: lease[key] for key in ('holder_kind', 'holder_id', 'acquired_at')}


@contextmanager
def _renewing_merge_lease(store, lease):
    root = lease['repo_root']
    keys = _merge_lease_keys(lease)
    done = threading.Event()

    def renew():
        while not done.wait(_INTEGRATION_LEASE_TTL / 3):
            try:
                if not store.renew_repo_lease(root, lease_ttl=_INTEGRATION_LEASE_TTL, **keys):
                    return
            except (OSError, sqlite3.Error):
                _LOG.exception('Unable to renew Worktree merge lease for %s', root)

    worker = threading.Thread(target=renew, name='worktree-merge-lease', daemon=True)
    try:
        worker.start()
        yield
    finally:
        done.set()
        store.release_repo_lease(root, **keys)


def _integration_result_meta(result):
    return {key: result[key] for key in (
        'reason', 'merged_head', 'merge_mode_used', 'auto_committed', 'max_retries', 'retry_count', 'conflict_files',
        'merge_changes',
    ) if key in result}


def _integration_deploy_fields(board, store, record, job, result, meta, *, recovering=False):
    current = store.get_worktree(record['session_id'])
    current_meta = current['meta']
    arm_at = record['meta'].get('auto_merge_armed_at')
    deferred = _effective_deferred_deploy(current_meta)
    job_request = (job.get('meta') or {}).get('deploy_request') or deferred
    current_request = bool(deferred.get('requested')) and (
        deferred.get('turn_at') == arm_at
        or (recovering and (not job or job.get('deploy_requested')))
    )
    job_revoked = (job_request.get('at') and job_request['at'] == deferred.get('at')
                   and deferred.get('requested') is False)
    job_requested = job.get('deploy_requested') and not job_revoked
    request = deferred if current_request else job_request
    requested = bool(current_request or job_requested)
    warning = current_meta.get('deploy_handoff_warning') or {}
    warning = warning if warning.get('turn_at') == arm_at else {}
    setting_only = _deploy_authorized_only_by_setting(request) or request.get('source') == 'agent_handoff'
    # Settings can revoke the queued request before the merge finishes. Retain
    # the saved declaration so it still receives its disposition.
    revoked_agent_handoff = bool(job_revoked and setting_only and request.get('deploy_summary')
                                 and request.get('turn_at') == arm_at)
    if requested or revoked_agent_handoff:
        enabled = _auto_deploy_enabled(board, current, store=store)
        authority_record = current
        request_turn = deferred.get('turn_at') if (current_request and recovering and deferred.get('turn_at') is not None) else arm_at
        if job_requested and not current_request and job.get('conflict_attempts'):
            # Conflict repair runs internally, but settles the original job's
            # request. The repair cannot declare a new deployment.
            authority_record = {**current, 'meta': {**current_meta, 'auto_merge_internal': job['meta'].get('turn_internal')}}
            request_turn = job_request.get('turn_at')
        explicit = _has_explicit_deploy_intent(request, request_turn)
        reason, message = _decide_deploy_handoff(
            authority_record, request, store=store, no_changes=result.get('reason') == 'no_changes',
            target_commit=result.get('merged_commit'), enabled=enabled,
            # Preserve authorization on existing non-agent deployment paths.
            explicit=explicit or not setting_only,
        )
        if reason:
            requested = False
            if request.get('deploy_summary') or request.get('source') == 'agent_handoff':
                warning = _record_delivery_warning(
                    store, current, _record_sid(current), reason, message,
                    continue_requested=request.get('continue_after_deploy'), revoke_deferred=True,
                )
            elif current_request and not deferred.get('merged_commit'):
                store.update_worktree_meta(current['session_id'], {'deferred_deploy': {**deferred, 'requested': False}})
    if warning:
        meta['deploy_handoff_warning'] = warning
    if requested and current_request:
        meta.update(deploy_request=request, deploy_context=current_meta.get('deferred_deploy_context'))
    deploy_summary = (request.get('deploy_summary') or job.get('deploy_summary')) if requested else None
    return {'deploy_requested': requested, 'deploy_summary': deploy_summary}, warning.get('message')


def _recover_integration_deploy_handoff(board, store, record, receipt, *, job=None):
    """Resume a request whose integration receipt was saved before it could be queued."""
    deferred = _effective_deferred_deploy(record['meta'])
    handoff = record['meta'].get('deploy_handoff') or {}
    if (not deferred.get('requested') or not 0 < (deferred.get('at') or 0) <= receipt.get('at', 0)
            or deferred.get('at') == handoff.get('request_at')
            or (handoff and 'request_at' not in handoff and (deferred.get('at') or 0) <= handoff.get('at', 0))):
        return
    branch, commit = receipt.get('target_branch'), receipt.get('merged_commit')
    no_changes = receipt.get('reason') == 'no_changes'
    target_commit = commit
    if no_changes and branch:
        target_commit = worktree._commit(record['repo_root'], worktree._local_ref(branch), check=False) or commit
    result = {'reason': receipt.get('reason'), 'merged_commit': target_commit}
    meta = {}
    fields, warning = _integration_deploy_fields(
        board, store, record, job or {}, result, meta, recovering=True,
    )
    if fields['deploy_requested']:
        _queue_deploy_handoff(board, store, record, branch, commit, integration_job_id=job['job_id'] if job else None)
    elif job and warning:
        _transition_integration_job(
            store, record, job, job['state'], message=warning, meta=meta, armed=False, **fields,
        )


def _settle_no_changes_turn(board, store, record, job, result, delivery):
    """Settle a revalidated, completed turn while the metadata lock is held."""
    branch, head, commit = result['target_branch'], result['head_commit'], result['merged_commit']
    meta = {**_integration_result_meta(result), 'reason': 'no_changes', 'auto_committed': False,
            'dirty_files': [], 'dirty_count': 0, 'busy_sessions': [], **delivery}
    deploy_fields, warning = _integration_deploy_fields(
        board, store, record, job or {}, {**result, 'reason': 'no_changes'}, meta,
    )
    message = warning or ('目标分支当前提交已进入部署队列' if deploy_fields['deploy_requested'] else None)
    fields = {'merged_target': branch, 'merged_head': head, 'merged_commit': commit}
    if result['merge_changes']:
        fields['last_merge_changes'] = result['merge_changes']
    if not store.update_worktree_meta(record['session_id'], fields, allowed_statuses=worktree.AUTO_MERGE_STATUSES):
        return False
    if job:
        job = _transition_integration_job(
            store, record, job, 'skipped', message=message, armed=False, meta=meta,
            head_commit=head, merged_commit=commit, **deploy_fields,
        )
    else:
        job = store.create_integration_job(
            uuid.uuid4().hex, repo_root=record['repo_root'], worktree_session_id=record['session_id'],
            bound_session_id=record['meta'].get('bound_session_id'), turn_key=_integration_turn_key(record),
            branch_name=record['branch_name'], target_branch=branch, state='skipped', message=message,
            head_commit=head, merged_commit=commit, completed_at=time.time(), meta=meta, **deploy_fields,
        )
        if job['state'] != 'skipped' or job['meta'].get('reason') != 'no_changes':
            return False
        _sync_integration_job(store, record, job, armed=False)
    if not job:
        return False
    if deploy_fields['deploy_requested']:
        _queue_deploy_handoff(board, store, record, branch, commit, integration_job_id=job['job_id'])
    return True


def _settle_held_turn(store, record, job, target, decision):
    meta = {'reason': 'model_held', 'delivery_action': 'hold'}
    warning = record['meta'].get('deploy_handoff_warning') or {}
    if warning.get('turn_at') == record['meta'].get('auto_merge_armed_at') and warning:
        meta['deploy_handoff_warning'] = warning
    message = warning.get('message') if 'deploy_handoff_warning' in meta else decision['warning']
    message = message or '改动暂留隔离分支（本轮未触发合回）'
    if job:
        return bool(_transition_integration_job(
            store, record, job, 'skipped', message=message, armed=False, meta=meta,
            deploy_requested=False, deploy_summary=None,
        ))
    job = store.create_integration_job(
        uuid.uuid4().hex, repo_root=record['repo_root'], worktree_session_id=record['session_id'],
        bound_session_id=record['meta'].get('bound_session_id'), turn_key=_integration_turn_key(record),
        branch_name=record['branch_name'], target_branch=target, state='skipped', message=message,
        completed_at=time.time(), meta=meta, deploy_requested=False,
    )
    if job['state'] != 'skipped' or job['meta'].get('reason') != 'model_held':
        return False
    return bool(_sync_integration_job(store, record, job, armed=False))


def _run_auto_merge(board, sid, record, store, job, lease):
    try:
        _run_auto_merge_delivery(board, sid, record, store, job, lease)
    finally:
        notify_scheduler_if_delivery_idle(board, sid)


def _run_auto_merge_delivery(board, sid, record, store, job, lease):
    record_id = record['session_id']
    arm_at = record['meta'].get('auto_merge_armed_at')
    root, busy_peers = job['repo_root'], []
    queued_deploy = conflict = None

    def current_turn():
        current = store.get_worktree(record_id)
        with board.lock:
            pending_arm = sid in getattr(board, '_deferred_auto_merge_arms', ())
        return not pending_arm and current and current['meta'].get('auto_merge_armed_at') == arm_at

    def turn_phase():
        # A claimed delivery owns passive queue entries until it releases.
        # Running human turns, dispatch reservations and approval waits still gate it.
        task, followup, _, dispatching = _auto_merge_turn_inputs(board, sid)
        return _classify_auto_merge_turn(board, sid, inputs=(task, followup, False, dispatching))

    def ready():
        return (current_turn() and turn_phase()[0] == 'completed'
                and not _native_codex_questions_pending(board, sid)
                and store.renew_repo_lease(root, **_merge_lease_keys(lease)))

    def main_peers(repo_root):
        nonlocal busy_peers
        busy_peers = active_main_sessions(board, repo_root, exclude_session_id=sid)
        return busy_peers

    try:
        with _renewing_merge_lease(store, lease):
            if job['conflict_attempts'] and (
                worktree._operation_in_progress(record['worktree_path']) or worktree.dirty_files(record['worktree_path'])
            ):
                with _auto_merge_metadata_lock(board):
                    _transition_integration_job(
                        store, record, job, 'blocked', blocker='merge_conflict', armed=False,
                        message='解冲突复测后隔离区仍有未提交的改动，请检查测试结果与 Git 状态', board=board,
                    )
                return
            result = worktree.auto_merge_worktree(
                record, target_branch=job['target_branch'], active_main_fn=main_peers, store=store,
                ready_fn=ready, finish_lock=_auto_merge_metadata_lock(board),
                busy_retry_limit=MAX_AUTO_MERGE_BUSY_RETRIES if 'busy_sessions' in job['meta'] else None,
            )
            state = result.get('state') or 'blocked'
            blocker = result.get('blocker') or None
            message = result.get('message') or result.get('error')
            meta = _integration_result_meta(result)
            blocked_at = None
            if blocker == 'main_repo_dirty':
                dirt = worktree.dirty_file_summary(root)
                meta.update(dirty_files=dirt['files'], dirty_count=dirt['count'])
                blocked_at = job['blocked_at'] or time.time()
            elif blocker == 'main_checkout_busy':
                busy = _describe_busy_merge(board, {'message': message}, busy_peers, source_sid=sid)
                meta['busy_sessions'] = [dict(peer, visible=bool(peer['session_id'])) for peer in busy['busy_sessions']]
                message = busy['message']
            elif blocker == 'merge_conflict' and job['conflict_attempts'] >= MAX_CONFLICT_RESOLVE_ATTEMPTS:
                blocker = 'conflict_limit_reached'
                message = '本轮已自动退回一次，仍存在冲突，可手动让原会话继续处理'
            elif state == 'blocked' and blocker != 'merge_conflict':
                blocker = 'git_error'
            if blocker not in {'main_repo_dirty', 'main_checkout_busy'}:
                meta.update(dirty_files=[], dirty_count=0, busy_sessions=[])
            with _auto_merge_metadata_lock(board):
                current_lease = store.get_repo_lease(root)
                if not current_lease or _merge_lease_keys(current_lease) != _merge_lease_keys(lease):
                    return
                same_turn = current_turn()
                if same_turn and result.get('reason') == 'session_not_ready':
                    phase, cause = turn_phase()
                    if cause:
                        state, blocker, message = 'blocked', cause, _TURN_BLOCK_MESSAGES[cause]
                    elif phase in {'waiting_input', 'completed'}:
                        state, message = 'pending', '等待本轮输入或确认完成后继续合回'
                deploy_fields = {key: job[key] for key in ('deploy_requested', 'deploy_summary')}
                no_changes = result.get('reason') == 'no_changes'
                if same_turn:
                    deploy_fields, warning = _integration_deploy_fields(
                        board, store, record, job, result, meta,
                    )
                    if warning:
                        message = ' · '.join(item for item in (message, warning) if item)
                    elif no_changes and deploy_fields['deploy_requested']:
                        message = '目标分支当前提交已进入部署队列'
                job = _transition_integration_job(
                    store, record, job, state, blocker=blocker, message=message, blocked_at=blocked_at,
                    armed=state in {'queued', 'pending'}, meta=meta, board=board,
                    head_commit=result.get('head_commit') or job['head_commit'], merged_commit=result.get('merged_commit'),
                    **deploy_fields,
                )
                if state == 'merged':
                    worktree_integrator.record_merge_event(
                        board, record, result, deploy_requested=deploy_fields['deploy_requested'],
                        job_id=job['job_id'] if job else None,
                        deploy_summary=deploy_fields['deploy_summary'] if deploy_fields['deploy_requested'] else None,
                    )
                if job and same_turn and blocker == 'merge_conflict':
                    conflict = _prepare_conflict_resolution(board, sid, record, store, job)
                if job and same_turn and deploy_fields['deploy_requested'] and (state == 'merged' or no_changes):
                    queued_deploy = _queue_deploy_handoff(
                        board, store, record, result.get('target_branch'), result.get('merged_commit'),
                        integration_job_id=job['job_id'],
                    )
    except Exception:
        _LOG.exception('Automatic Worktree merge failed for %s', sid)
        with _auto_merge_metadata_lock(board):
            if job and (saved := store.get_integration_job(job['job_id'])) and saved['state'] == 'merging':
                _transition_integration_job(store, record, saved, 'blocked', blocker='git_error', armed=False,
                                            message='无法完成 Worktree 自动合回，请检查 Git 状态', board=board)
    finally:
        _release_worktree_dispatch(board, record_id)
    if job and job['meta'].get('deploy_handoff_warning'):
        worktree_integrator.flush_pending_handoff_rejections(board)
    if queued_deploy or (job and job['state'] == 'merged'):
        worktree_integrator.dispatch_deployments(board, store.list_worktrees(repo_root=root), roots={root})
    if conflict:
        from tatai.core.dispatch import wake_worktree_waiters

        wake_worktree_waiters(board)
        _dispatch_conflict_resolution(board, sid, record, store, conflict)


def _release_worktree_dispatch(board, record_id, *, notify=True):
    with board.lock:
        in_flight, _, _ = _auto_merge_turns(board)
        in_flight.discard(record_id)
    if notify:
        board.bump_event_seq()


def _pending_handoff(record):
    handoff = record['meta'].get('deploy_handoff') or {}
    return handoff if handoff.get('state') == 'queued' and handoff.get('launch_id') else None


def _commit_receipt(branch, state, message, *, blocker=None, **fields):
    return {
        'commit': None, 'flagged_files': [], 'pushed': False, **fields, 'branch': branch, 'state': state,
        'blocker': blocker, 'message': message, 'at': time.time(),
    }


def _interrupted_deploy_commit(handoff):
    # Git might already have finished when the process stopped.
    return _commit_receipt(
        handoff.get('target_branch'), 'blocked', '自动提交中断，请核对主仓 Git 状态',
        blocker='interrupted', deploy_session_id=handoff.get('deploy_session_id'),
    )


def _record_job_deployment(store, record, handoff, *, board=None):
    if job_id := handoff.get('integration_job_id'):
        job = store.get_integration_job(job_id)
        if job and job['state'] in {'merged', 'skipped'}:
            _transition_integration_job(store, record, job, 'deployed', message='本轮改动已随主干完成部署', board=board)


def _save_post_deploy_commit(board, store, job, receipt, *, deployment_blocked=False):
    root, sid, record_id = (job[key] for key in ('repo_root', 'sid', 'record_id'))
    with board.lock:
        _, results, commits = _main_deploy_state(board)
        if commits.get(root) is not job:
            return
    try:
        if record_id:
            row = store.get_worktree(record_id)
            handoff = ((row or {}).get('meta') or {}).get('deploy_handoff') or {}
            if handoff.get('state') == 'started' and handoff.get('deploy_session_id') == sid:
                updated = _update_worktree_meta_if_current(store, row, {'deploy_handoff': {
                    **handoff, 'state': 'blocked' if deployment_blocked else 'settled', 'at': receipt['at'],
                    **({'message': receipt['message']} if deployment_blocked else {}),
                    'post_deploy_commit': {**receipt, 'deploy_session_id': sid},
                }}, check=('deploy_handoff',))
                if updated:
                    if not deployment_blocked:
                        _record_job_deployment(store, updated, handoff, board=board)
                    with board.lock:
                        if _armed_deploy_handoffs(board).get(record_id) == sid:
                            _armed_deploy_handoffs(board).pop(record_id, None)
        else:
            with board.lock:
                results[sid] = receipt
    finally:
        with board.lock:
            if commits.get(root) is job:
                commits.pop(root)
    board.bump_event_seq()
    if record_id and (row := store.get_worktree(record_id)):
        notify_scheduler_if_delivery_idle(board, _record_sid(row))


def _run_post_deploy_commit(board, store, job):
    root, branch, sid = (job[key] for key in ('repo_root', 'branch', 'sid'))
    deployment_blocked = False
    try:
        pending_questions = _native_codex_questions_pending(board, sid)
        clean = _deploy_turn_state(board, sid) == 'completed' and not _newer_deploy_turn(board, sid, job['at'])
        if pending_questions or not clean:
            deployment_blocked = True
            message = '部署会话仍有待回答的问题' if pending_questions else '部署会话已变化，请重新核对验收状态'
            receipt = _commit_receipt(branch, 'blocked', message, blocker='session_not_ready')
        else:
            result = worktree.auto_commit_main_after_deploy(
                root, active_main_fn=lambda repo_root: active_main_sessions(board, repo_root),
                expected_branch=branch, store=store,
            )
            receipt = _commit_receipt(
                result.get('branch') or branch, result['state'], result['message'], blocker=result.get('blocker'),
                **{key: result[key] for key in ('commit', 'flagged_files', 'reason', 'file_count', 'pushed') if key in result},
            )
            if result['state'] == 'committed' and store.get_settings()['sync_remote_before_deploy']:
                pushed = worktree.push_main_to_remote(
                    root, expected_branch=receipt['branch'], expected_commit=receipt['commit'], store=store,
                )
                receipt = _apply_post_deploy_push(receipt, pushed)
                deployment_blocked = not pushed['ok']
    except Exception:
        _LOG.exception('Post-deployment commit failed for %s', job['sid'])
        receipt = _commit_receipt(branch, 'blocked', '部署后自动提交异常，请检查主仓 Git 状态', blocker='git_error')
    _save_post_deploy_commit(board, store, job, receipt, deployment_blocked=deployment_blocked)


def _apply_post_deploy_push(receipt, pushed):
    if pushed['state'] == 'skipped':
        return {**receipt, 'reason': pushed['reason']}
    return {**receipt, 'pushed': pushed['pushed'], 'state': receipt['state'] if pushed['ok'] else pushed['state'],
            'blocker': pushed['blocker'], 'message': pushed['message']}


def _queue_post_deploy_commit(board, store, jobs, sid, root, branch, *, record=None, handoff=None):
    receipt = _commit_receipt(branch, 'committing', '部署完成，正在自动全量提交主干…')
    job = {'repo_root': root, 'branch': branch, 'sid': sid,
           'record_id': record['session_id'] if record else None, 'at': receipt['at']}
    with board.lock:
        _, results, commits = _main_deploy_state(board)
        if root in commits:
            return False
        commits[root] = job
        if not record:
            results[sid] = receipt
    if record:
        saved = None
        try:
            saved = _update_worktree_meta_if_current(store, record, {'deploy_handoff': {
                **handoff, 'post_deploy_commit': {**receipt, 'deploy_session_id': sid},
            }}, check=('deploy_handoff',))
        finally:
            if not saved:
                with board.lock:
                    commits.pop(root, None)
        if not saved:
            return False
    jobs.append(job)
    return True


def _deploy_waiting_for_input(board, sid, task):
    """True when a deploy turn is actively waiting on a live question, approval, or running turn."""
    if task.get('status') in {'running', 'starting'}:
        return True
    followup = (getattr(board, 'followups', {}) or {}).get(sid) or {}
    if followup.get('status') == 'needs_approval':
        return True
    approvals = getattr(board, 'approvals', None)
    bridge_questions = getattr(followup.get('bridge'), 'pending_questions', None)
    return bool(
        (approvals and approvals.pending_count(sid))
        or (callable(bridge_questions) and bridge_questions())
        or (task.get('provider') == 'claude' and (
            claude_waits(board).pending(sid, 'question') or claude_waits(board).pending(sid, 'permission')))
        or (task.get('provider') == 'antigravity' and (
            antigravity_waits(board).pending(sid, 'question') or antigravity_waits(board).pending(sid, 'permission')))
    )


def _deploy_turn_state(board, sid):
    inputs = _auto_merge_turn_inputs(board, sid)
    task = inputs[0]
    state, _ = _classify_auto_merge_turn(board, sid, inputs=inputs)
    if state == 'running' or task.get('status_pending'):
        return 'running'
    if state == 'waiting_input' and _deploy_waiting_for_input(board, sid, task):
        return 'running'
    return 'completed' if state == 'completed' else 'blocked'


def _settle_started_deployment(board, store, record, *, enabled, jobs, occupied):
    handoff = record['meta'].get('deploy_handoff') or {}
    if handoff.get('state') != 'started' or handoff.get('integrator_session_id'):
        return False
    deploy_sid = handoff.get('deploy_session_id')
    record_id = record['session_id']
    armed = _armed_deploy_handoffs(board)
    deployed = False
    previous = handoff.get('post_deploy_commit') or {}
    if previous:
        if previous.get('state') == 'committing':
            _, _, commits = _main_deploy_state(board)
            job = commits.get(handoff.get('repo_root')) or {}
            if job.get('record_id') == record_id and job.get('sid') == deploy_sid:
                return False
            handoff = {**handoff, 'post_deploy_commit': _interrupted_deploy_commit(handoff)}
        state = 'settled'
    elif not deploy_sid or armed.get(record_id) != deploy_sid:
        state = 'settled'
        if handoff.get('started_at') and deploy_sid in board.sessions:
            if deployment_turn_active(board, deploy_sid):
                return False
            if _deploy_turn_state(board, deploy_sid) == 'blocked':
                state = 'blocked'
                handoff = {**handoff, 'message': '主干部署会话未通过验收，请查看当前对话中的部署结果'}
    else:
        if deploy_sid not in board.sessions and time.time() - handoff['at'] < _DEPLOY_PENDING_TIMEOUT:
            return False
        submitted = (board.followups.get(deploy_sid) or {}).get('submitted_at')
        superseded = handoff.get('deploy_submitted_at') and submitted and submitted != handoff['deploy_submitted_at']
        turn_state = 'blocked' if superseded else _deploy_turn_state(board, deploy_sid)
        if turn_state == 'running':
            return False
        if turn_state != 'completed':
            state = 'blocked'
            handoff = {**handoff, 'message': '主干部署会话未通过验收，请查看当前对话中的部署结果'}
        elif enabled:
            root, branch = handoff['repo_root'], handoff.get('target_branch')
            if root in occupied:
                return False
            queued = _queue_post_deploy_commit(
                board, store, jobs, deploy_sid, root, branch, record=record, handoff=handoff,
            )
            if queued:
                occupied.add(root)
            return queued
        else:
            state = 'settled'
            deployed = True
    updated = _update_worktree_meta_if_current(
        store, record, {'deploy_handoff': {**handoff, 'state': state, 'at': time.time()}}, check=('deploy_handoff',),
    )
    if not updated:
        return False
    if deployed:
        _record_job_deployment(store, record, handoff, board=board)
    with board.lock:
        if armed.get(record_id) == deploy_sid:
            armed.pop(record_id, None)
    notify_scheduler_if_delivery_idle(board, _record_sid(updated))
    return True


def _dispatch_main_deploy_commits(board, store, enabled, handoffs, occupied, jobs):
    with board.lock:
        armed, _, _ = _main_deploy_state(board)
        entries = list(armed.items())
    for sid, deploy in entries:
        handoff = handoffs.get(sid) or {}
        covered_by_handoff = handoff.get('state') == 'started' or deploy['at'] <= handoff.get('at', 0)
        if covered_by_handoff or _newer_deploy_turn(board, sid, deploy['at']):
            with board.lock:
                if armed.get(sid) is deploy:
                    armed.pop(sid)
            continue
        state = _deploy_turn_state(board, sid)
        if state == 'running':
            continue
        root = deploy['repo_root']
        if state == 'completed' and enabled:
            if root in occupied:
                continue
            if _queue_post_deploy_commit(board, store, jobs, sid, root, deploy['branch']):
                occupied.add(root)
        with board.lock:
            if armed.get(sid) is deploy:
                armed.pop(sid)


def _reconcile_integration_jobs(board, store):
    store.cleanup_expired_repo_leases()
    with board.lock:
        in_flight = set(_auto_merge_turns(board)[0])
    changed = False
    for job in store.list_integration_jobs(state='merging'):
        if job['worktree_session_id'] in in_flight or store.get_repo_lease(job['repo_root']):
            continue
        row = store.get_worktree(job['worktree_session_id'])
        if not row:
            continue
        recoveries = job['meta'].get('restart_recoveries', 0)
        retry = recoveries < _MAX_INTEGRATION_RECOVERIES
        _transition_integration_job(
            store, row, job, 'queued' if retry else 'blocked', blocker='restart_interrupted',
            message='自动合回因服务重启中断，已重新排队' if retry else '自动合回重复中断，请手动处理',
            meta={'restart_recoveries': recoveries + 1}, armed=retry, board=board,
        )
        if not retry:
            notify_scheduler_if_delivery_idle(board, _record_sid(row))
        changed = True
    return changed


def _observe_integration_turn(board, store, row, default_enabled, sidecar_jobs):
    with _auto_merge_metadata_lock(board):
        sid, record_id = _record_sid(row), row['session_id']
        _flush_deferred_auto_merge_arms(board, sid)
        row = store.get_worktree(record_id)
        if not row or row['status'] not in worktree.AUTO_MERGE_STATUSES:
            return False
        sid = _record_sid(row)
        meta = row['meta']
        auto = meta.get('auto_merge') or {}
        enabled = _auto_merge_enabled(board, row, default=default_enabled)
        task, followup, _, dispatching = _auto_merge_turn_inputs(board, sid)
        if is_post_deploy_report_followup(followup):
            return False
        state, blocker = _classify_auto_merge_turn(
            board, sid, inputs=(task, followup, False, dispatching), check_delivery=False,
        )
        if (state == 'running' and task.get('provider') in {'claude', 'antigravity'}
                and not task.get('is_team_worker') and not teams.is_team_session(sid)
                and followup.get('status') not in _FOLLOWUP_RUNNING | {'needs_approval'}):
            started_at = task.get('turn_started_at') or task.get('prompt_at') or 0
            if started_at > (followup.get('submitted_at') or 0):
                observed = _record_deploy_human_turn(store, row, started_at)
                if observed:
                    row, meta = observed, observed['meta']
        with board.lock:
            sidecar_job = followup.get('sidecar_job_id')
            new_sidecar_job = sidecar_job and sidecar_jobs.get(sid) != sidecar_job
            if new_sidecar_job:
                sidecar_jobs[sid] = sidecar_job
        if new_sidecar_job:
            new_sidecar_job = not followup.get('submitted_at') or followup['submitted_at'] > (
                meta.get('auto_merge_armed_at') or auto.get('at') or 0
            )
        armed = meta.get('auto_merge_armed') is True
        observed_start = followup.get('submitted_at') or task.get('turn_started_at')
        same_skipped_turn = auto.get('state') == 'skipped' and auto.get('blocker') == 'user_skipped' and (
            not observed_start or observed_start <= (auto.get('at') or 0)
        )
        guard = _session_conflict_guard(task, row)
        expired_guard = meta.get('conflict_activity_guard') and not guard
        if enabled and not guard and (not armed or expired_guard) and (
                new_sidecar_job or state == 'running' and not same_skipped_turn):
            observed_followup = new_sidecar_job or followup.get('status') in _FOLLOWUP_RUNNING
            internal = observed_followup and (
                str(followup.get('client_request_id') or '').startswith('worktree_conflict_')
                or followup.get('guest_tool_policy') in {'readonly', 'owner_approval'}
                or followup.get('confirmation_stage') == 'restating'
                or bool(followup.get('workflow_read_only'))
            )
            if observed := arm_worktree_auto_merge(
                board, sid, record=row, internal=internal,
                prompt=followup.get('original_prompt') if observed_followup else None,
                request_id=followup.get('client_request_id') if observed_followup else None,
            ):
                row, meta = observed, observed['meta']
                auto = meta.get('auto_merge') or {}
                armed = meta.get('auto_merge_armed') is True
        repair_id = meta.get('integration_conflict_job')
        job = (store.get_integration_job(repair_id) if repair_id
               else store.get_integration_job_by_turn(record_id, _integration_turn_key(row)))
        if (guard and guard.get('active') and job and guard.get('job_id') == job['job_id']
                and guard.get('request_id') == job['meta'].get('request_id')
                and job['state'] in {'blocked', 'merged', 'deployed', 'skipped', 'queued', 'pending'}):
            # Recover a transition committed just before an interruption of the board process.
            _sync_integration_job(store, row, job, armed=job['state'] in {'queued', 'pending'})
            return True
        if not enabled:
            if (armed and state == 'completed'
                    and not _native_codex_questions_pending(board, sid)):
                decision = _read_agent_delivery_decision(board, sid, row)
                if decision['action'] == 'deploy':
                    _record_agent_deploy_handoff(board, sid, store, row, {}, parsed=decision['deploy_parsed'])
                    return _settle_held_turn(store, store.get_worktree(record_id), job, row['base_ref'], decision)
            if job and job['state'] in {'pending', 'queued', 'conflict_returning'}:
                return bool(_transition_integration_job(store, row, job, 'skipped', meta={'reason': 'disabled'}, armed=False))
            if armed and state != 'running':
                return bool(store.update_worktree_meta(record_id, {'auto_merge_armed': False}))
            return False
        if job and job['state'] == 'conflict_returning' and not job['meta'].get('repair_dispatched'):
            if job['updated_at'] < (getattr(board, 'booted_at', 0) or 0):
                return bool(_transition_integration_job(
                    store, row, job, 'blocked', blocker='merge_conflict', armed=False,
                    message='解冲突派发被服务重启中断，请重试', board=board,
                ))
            return False
        if armed and blocker:
            _block_integration_turn(
                store, row, blocker, job=job, preserve_deploy_request=_turn_was_interrupted(task, followup), board=board,
            )
            return True
        if state != 'completed':
            return False
        if meta.get('orchestration_delivery_blocker'):
            row = store.update_worktree_meta(record_id, {'orchestration_delivery_blocker': None}) or row
            meta = row['meta']
        if job and job['state'] == 'conflict_returning':
            _record_agent_deploy_handoff(board, sid, store, row, {})
            return bool(_transition_integration_job(
                store, row, job, 'queued', message='本轮解冲突复测完成，已重新排队', armed=True, board=board,
            ))
        legacy_queue = auto.get('state') == 'queued' and not auto.get('job_id')
        if (job and job['state'] == 'skipped' and job['meta'].get('reason') in {'no_changes', 'model_held'}
                and (armed or legacy_queue)):
            # The service may have stopped after saving the receipt but before syncing it to the turn.
            _sync_integration_job(store, row, job, armed=False)
            if job['deploy_requested'] and job['meta'].get('reason') == 'no_changes':
                _recover_integration_deploy_handoff(board, store, row, {
                    **job, 'at': job['updated_at'], 'reason': 'no_changes',
                }, job=job)
            return True
        if (job and job['state'] != 'pending') or (not job and not (armed or legacy_queue)):
            return False
        previous_target = auto.get('target_branch') if legacy_queue else None
        target = job['target_branch'] if job else previous_target or meta.get('default_target_branch') or row['base_ref']
        turn_key = _integration_turn_key(row)
        arm_at = meta.get('auto_merge_armed_at')

    if _native_codex_questions_pending(board, sid):
        return False
    decision = _read_agent_delivery_decision(board, sid, row)
    result = worktree.inspect_no_changes(row, target_branch=target, store=store)

    with _auto_merge_metadata_lock(board):
        current = store.get_worktree(record_id)
        if (not current or not current['managed_by_tower'] or current['status'] not in worktree.AUTO_MERGE_STATUSES
                or _record_sid(current) != sid or _integration_turn_key(current) != turn_key):
            return False
        current_meta = current['meta']
        if any(current_meta.get(key) != meta.get(key) for key in (
            'auto_merge_armed', 'auto_merge', 'default_target_branch', 'integration_conflict_job',
            'auto_merge_internal', 'deploy_declined',
        )):
            return False
        enabled = _auto_merge_enabled(board, current, store=store)
        task2, followup2, queued2, dispatching2 = _auto_merge_turn_inputs(board, sid)
        with board.lock:
            pending_arm = sid in getattr(board, '_deferred_auto_merge_arms', ())
        if (pending_arm or enabled is not True or current_meta.get('auto_merge_armed_at') != arm_at
                or _classify_auto_merge_turn(board, sid, inputs=(task2, followup2, False, dispatching2))[0] != 'completed'):
            return False
        current_job = (store.get_integration_job(repair_id) if repair_id
                       else store.get_integration_job_by_turn(record_id, turn_key))
        if current_job != job or _native_codex_questions_pending(board, sid):
            return False
        action = decision['action']
        deferred = _effective_deferred_deploy(current_meta)
        source = deferred.get('source')
        explicit_deferred = (deferred.get('requested') and deferred.get('turn_at') == arm_at
                             and source in {'user_prompt', 'guard_blocked', 'manual_merge_deploy'})
        if action == 'deploy':
            rejection = _record_agent_deploy_handoff(
                board, sid, store, current, {**result, 'reason': 'no_changes'} if result else {},
                parsed=decision['deploy_parsed'],
            )
            current = store.get_worktree(record_id)
            deferred = _effective_deferred_deploy(current['meta'])
            if rejection:
                action = 'hold' if rejection['reason'] in {'internal_turn', 'deploy_declined'} else 'merge'
                explicit_deferred = False
        job_request = (current_job or {}).get('meta', {}).get('deploy_request') or deferred
        job_authorized = current_job and (current_job['meta'].get('merge_authorized')
                                          or (current_job['deploy_requested'] and not _declined_deploy_request(job_request))
                                          or current_job['conflict_attempts'])
        carried_agent_handoff = bool(
            deferred.get('requested') and not deferred.get('merged_commit') and deferred.get('turn_at') == arm_at
            and source == 'agent_handoff' and not current_meta.get('deploy_declined')
            and _auto_deploy_enabled(board, current, store=store)
            and (deferred.get('handoff_turn_at') or deferred.get('turn_at')) != arm_at
        )
        authorized_to_merge = action in {'merge', 'deploy'} or explicit_deferred or carried_agent_handoff or job_authorized
        owns_delivery = bool(
            authorized_to_merge or current_job or decision['action'] in {'merge', 'deploy'}
            or (deferred.get('requested') and not deferred.get('merged_commit')
                and deferred.get('turn_at') == arm_at and not current_meta.get('deploy_declined'))
        )
        if queued2 and not owns_delivery:
            return False

        if decision['warning']:
            _record_delivery_warning(store, current, sid, decision['rejected_reason'], decision['warning'])
        # A receipt from a previous turn cannot turn a new model decision into a deployment.
        handoff_turn = deferred.get('handoff_turn_at') or deferred.get('turn_at')
        if action == 'merge':
            keep_deferred = explicit_deferred and (
                source == 'manual_merge_deploy' or (source == 'user_prompt' and handoff_turn == arm_at)
            )
        elif action == 'deploy':
            keep_deferred = explicit_deferred or (handoff_turn == arm_at)
        else:
            keep_deferred = explicit_deferred or carried_agent_handoff or job_authorized
        if deferred.get('requested') and not deferred.get('merged_commit') and not keep_deferred:
            current = store.update_worktree_meta(record_id, {'deferred_deploy': {**deferred, 'requested': False}})
        if action == 'merge' and current_job and current_job['deploy_requested']:
            request = current_job['meta'].get('deploy_request') or deferred
            if request.get('source') != 'manual_merge_deploy' and not keep_deferred:
                current_job = store.update_integration_job(
                    current_job['job_id'], expected_state=current_job['state'], deploy_requested=False,
                    deploy_summary=None,
                )
        delivery = {'delivery_action': action, 'merge_authorized': bool(authorized_to_merge)}
        if result:
            return _settle_no_changes_turn(board, store, current, current_job, result, delivery)
        if not authorized_to_merge:
            return _settle_held_turn(store, current, current_job, target, decision)
        if current_job:
            deploy_fields, warning = _integration_deploy_fields(board, store, current, current_job, {}, delivery)
            return bool(_transition_integration_job(
                store, current, current_job, 'queued', board=board, armed=True, meta=delivery, message=warning, **deploy_fields,
            ))
        if warning := current['meta'].get('deploy_handoff_warning'):
            if warning.get('turn_at') == arm_at:
                delivery['deploy_handoff_warning'] = warning
        return bool(_create_turn_integration(store, current, delivery=delivery, board=board))


def _claim_integration_merges(board, store, main, deploy_records, occupied, jobs):
    in_flight, _, dirty_probes = _auto_merge_turns(board)
    dirty_roots = set()
    changed = False
    for job in store.list_integration_jobs(state='queued'):
        root, record_id = job['repo_root'], job['worktree_session_id']
        if root in occupied or root in dirty_roots or store.get_repo_lease(root):
            continue
        row = store.get_worktree(record_id)
        if not row:
            continue
        sid = _record_sid(row)
        if row['status'] not in worktree.AUTO_MERGE_STATUSES:
            changed |= bool(_transition_integration_job(
                store, row, job, 'skipped', message='隔离目录已不可用，本轮合回已跳过', armed=False,
            ))
            notify_scheduler_if_delivery_idle(board, sid)
            continue
        # The queued merge already owns delivery; passive follow-ups wait for release.
        task, followup, _, dispatching = _auto_merge_turn_inputs(board, sid)
        if _classify_auto_merge_turn(board, sid, inputs=(task, followup, False, dispatching))[0] != 'completed':
            # Its original session is not ready. Keep the job off the FIFO head.
            changed |= bool(_transition_integration_job(store, row, job, 'pending', armed=True))
            continue
        peers = [peer for peer in main.get(root, ()) if peer['session_id'] != sid]
        if peers:
            busy = _describe_busy_merge(board, {
                'message': job['message'] if job['blocker'] == 'main_checkout_busy' else
                f'主目录有会话正在运行，等待合回 {job["target_branch"]}',
                'busy_sessions': job['meta'].get('busy_sessions'),
            }, peers, source_sid=sid, records=deploy_records)
            sessions = [dict(peer, visible=bool(peer['session_id'])) for peer in busy['busy_sessions']]
            if job['blocker'] != 'main_checkout_busy' or sessions != job['meta'].get('busy_sessions'):
                changed |= bool(_transition_integration_job(
                    store, row, job, 'queued', blocker='main_checkout_busy', message=busy['message'],
                    blocked_at=job['blocked_at'], meta={'busy_sessions': sessions}, armed=True, board=board,
                ))
            continue
        if job['blocker'] == 'main_repo_dirty':
            now = time.monotonic()
            if dirty_probes.get(root, 0) > now:
                dirty_roots.add(root)
                continue
            dirty_probes[root] = now + _DIRTY_PROBE_INTERVAL
            try:
                dirt = worktree.dirty_file_summary(root)
                if dirt['count'] or worktree._operation_in_progress(root):
                    dirty_roots.add(root)
                    if (dirt['files'], dirt['count']) != (job['meta'].get('dirty_files'), job['meta'].get('dirty_count')):
                        changed |= bool(_transition_integration_job(
                            store, row, job, 'queued', blocker='main_repo_dirty', message=job['message'],
                            blocked_at=job['blocked_at'], meta={'dirty_files': dirt['files'], 'dirty_count': dirt['count']},
                            armed=True, board=board,
                        ))
                    continue
            except (OSError, worktree.WorktreeError):
                # Let the worker settle the Git failure as an explicit blocked job.
                pass
        claimed = store.claim_next_integration_job(root, lease_ttl=_INTEGRATION_LEASE_TTL)
        if not claimed:
            continue
        lease = store.get_repo_lease(root)
        if not lease or lease['holder_id'] != claimed['job_id']:
            continue
        if claimed['job_id'] != job['job_id']:
            row = store.get_worktree(claimed['worktree_session_id'])
            sid, record_id = _record_sid(row), row['session_id']
        _sync_integration_job(store, row, claimed)
        _notify_integration_state(board, row, claimed)
        with board.lock:
            in_flight.add(record_id)
        occupied.add(root)
        # Claim clears the blocker and its timestamp. The worker preserves the
        # original dirty timestamp if Git observes the same blockage again.
        claimed['blocked_at'] = job['blocked_at'] if claimed['job_id'] == job['job_id'] else None
        jobs.append((sid, row, claimed, lease))
        changed = True
    return changed


def dispatch_ready_worktree_auto_merges(board):
    with board.lock:
        dispatch_lock = vars(board).setdefault('_worktree_dispatch_lock', threading.Lock())
    if not dispatch_lock.acquire(blocking=False):
        return
    try:
        _dispatch_worktree_auto_merges(board)
    finally:
        dispatch_lock.release()


def _dispatch_worktree_auto_merges(board):
    _flush_deferred_auto_merge_arms(board)
    store = worktree_store(board)
    worktree_integrator.reconcile_deployments(board)
    jobs, commit_jobs = [], []
    changed = _reconcile_integration_jobs(board, store)
    records = [record for record in store.list_worktrees() if record['managed_by_tower']]
    with board.lock:
        _, _, commits = _main_deploy_state(board)
        in_flight, sidecar_jobs, _ = _auto_merge_turns(board)
        active_record_ids = set(in_flight)
        occupied = set(commits)
    settings = store.get_settings()
    default_enabled = settings['auto_merge_on_complete']
    commit_enabled = settings['auto_commit_main_after_deploy']
    occupied.update(lease['repo_root'] for lease in store.list_repo_leases())
    occupied.update(row['repo_root'] for row in records if row['session_id'] in active_record_ids)
    main = _main_sessions(_active_sessions(board), store) if records else {}
    deploy_records = deployment_records(board, records=records) if main else {}
    handoffs = {}
    for row in records:
        handoff = row['meta'].get('deploy_handoff') or {}
        if deploy_sid := handoff.get('deploy_session_id'):
            handoffs[deploy_sid] = handoff
        if _settle_started_deployment(board, store, row, enabled=commit_enabled, jobs=commit_jobs,
                                      occupied=occupied):
            changed = True
        # Let the merge worker link its handoff to the integration job before recovery can queue it.
        if row['session_id'] not in active_record_ids and handoff.get('state') not in {'queued', 'started'}:
            if queued := _queue_deploy_handoff(board, store, row):
                row.update(queued)
                changed = True
        if pending := _pending_handoff(row):
            if time.time() - pending['at'] >= _DEPLOY_PENDING_TIMEOUT:
                _finish_deploy_handoff(
                    board, store, row['session_id'], pending['launch_id'],
                    error='部署宿主迟迟未返回会话 ID，请确认是否已发起部署',
                )
            else:
                occupied.add(row['repo_root'])
    _dispatch_main_deploy_commits(board, store, commit_enabled, handoffs, occupied, commit_jobs)
    observed = False
    observed_sids = set()
    for row in records:
        if row['status'] in worktree.AUTO_MERGE_STATUSES and row['session_id'] not in active_record_ids:
            if _observe_integration_turn(board, store, row, default_enabled, sidecar_jobs):
                observed = True
                observed_sids.add(_record_sid(row))
    if observed:
        worktree_integrator.flush_pending_handoff_rejections(board)
        records = [record for record in store.list_worktrees() if record['managed_by_tower']]
        changed = True
    changed |= _claim_integration_merges(board, store, main, deploy_records, occupied, jobs)
    if commit_jobs or changed:
        board.bump_event_seq()
    for job in commit_jobs:
        worker = threading.Thread(target=_run_post_deploy_commit, args=(board, store, job),
                                  name=f'worktree-post-deploy-{job["sid"][:8]}', daemon=True)
        try:
            worker.start()
        except RuntimeError:
            _LOG.exception('Cannot start post-deployment commit for %s', job['sid'])
            _save_post_deploy_commit(board, store, job, _commit_receipt(
                job['branch'], 'blocked', '无法启动部署后自动提交', blocker='git_error',
            ))
    for row in records:
        if row['meta'].get('orchestration_delivery_blocker'):
            store.update_worktree_meta(row['session_id'], {'orchestration_delivery_blocker': None})
    worktree_integrator.dispatch_deployments(board, records, occupied | set(main))
    for observed_sid in observed_sids:
        notify_scheduler_if_delivery_idle(board, observed_sid)
    for sid, row, job, lease in jobs:
        record_id = row['session_id']
        worker = threading.Thread(target=_run_auto_merge, args=(board, sid, row, store, job, lease),
                                  name=f'worktree-auto-merge-{record_id[:8]}', daemon=True)
        try:
            worker.start()
        except RuntimeError:
            store.release_repo_lease(lease['repo_root'], **_merge_lease_keys(lease))
            _transition_integration_job(store, row, job, 'blocked', blocker='git_error', armed=False,
                                        message='无法启动自动合回，请手动合回', board=board)
            _release_worktree_dispatch(board, record_id)
            notify_scheduler_if_delivery_idle(board, sid)
            _LOG.exception('Cannot start Worktree background dispatch')


def worktree_main_dispatch_peers(board, repo_root):
    peers = active_main_sessions(board, repo_root)
    if peers:
        return peers
    store = worktree_store(board)
    _, _, commits = _main_deploy_state(board)
    if job := commits.get(repo_root):
        return [{'session_id': job['sid'], 'title': '部署后自动提交主干', 'status': 'running'}]
    if lease := store.get_repo_lease(repo_root):
        title = '集成与发布' if lease['holder_kind'] == 'deploy' else 'Worktree 合回'
        return [{'session_id': lease['owner_session_id'], 'title': title, 'status': 'running'}]
    in_flight, _, _ = _auto_merge_turns(board)
    enabled = store.get_settings()['auto_merge_on_complete']
    return [
        {'session_id': _record_sid(row), 'title': 'Worktree 自动合回或主干部署', 'status': 'running'}
        for row in store.list_worktrees(repo_root=repo_root)
        if row['session_id'] in in_flight or _pending_handoff(row) or (
            row['managed_by_tower'] and row['status'] in worktree.AUTO_MERGE_STATUSES
            and (row['meta'].get('auto_merge') or {}).get('state') == 'queued'
            and (row['meta'].get('auto_merge') or {}).get('blocker') != 'main_repo_dirty'
            and _auto_merge_enabled(board, row, default=enabled)
            and _auto_merge_turn_state(board, _record_sid(row)) == 'completed'
        )
    ]


def reconcile_worktree_dispatch(board, merging):
    import followup_outbox

    # Restore CLI checkpoints before treating a persisted conflict turn as lost.
    try:
        from tatai.core.cli_restart_resume import reconcile_interrupted_cli_turns
    except ImportError:
        pass
    else:
        try:
            reconcile_interrupted_cli_turns(board)
        except (OSError, sqlite3.Error):
            _LOG.warning('Unable to restore CLI checkpoints before Worktree recovery', exc_info=True)
    store = worktree_store(board)
    now = time.time()
    for row in store.list_worktrees():
        pending = row['meta'].get('pending_post_deploy_continuation') or {}
        if pending.get('mode') == 'report' and pending.get('claimed'):
            worktree_integrator.requeue_interrupted_deploy_report(board, row)
    worktree_integrator.reconcile_deployments(board, restarting=True)
    _reconcile_integration_jobs(board, store)
    for row in store.list_worktrees():
        if not row['managed_by_tower']:
            continue
        record_id = row['session_id']
        sid = _record_sid(row)
        auto = row['meta'].get('auto_merge') or {}
        restart_resuming = _has_pending_cli_restart_resume(board, sid)
        if not restart_resuming and teams.is_team_session(sid):
            state = (teams.get_team_session(sid, allow_migration=False) or {}).get('state') or {}
            restart_resuming = worktree_integrator._active_service_restart_checkpoint(state)
        if (record_id in merging and row['status'] in worktree.AUTO_MERGE_STATUSES
                and not store.get_integration_job_by_turn(record_id, _integration_turn_key(row))):
            queued = dict(merging[record_id])
            blocker = queued.get('blocker') or 'main_checkout_busy'
            if blocker == 'main_checkout_busy':
                queued['max_retries'] = MAX_AUTO_MERGE_BUSY_RETRIES
            store.update_worktree_meta(record_id, {'auto_merge_armed': True, 'auto_merge': {
                **queued, 'state': 'queued', 'blocker': blocker, 'blockers': [blocker],
                'conflict_files': [], 'queued_at': queued.get('queued_at') or now,
                'retry_count': queued.get('retry_count', 0),
                'at': now, 'message': '自动合回因服务重启中断，已重新排队',
            }})
        elif row['meta'].get('auto_merge_armed') and not restart_resuming:
            task = board.sessions.get(_record_sid(row)) or {}
            completed_at = task.get('completed_at') or task.get('updated_at')
            armed_at = row['meta'].get('auto_merge_armed_at')
            request_id = row['meta'].get('auto_merge_request_id')
            receipt = followup_outbox.request_status(_record_sid(row), request_id) if request_id else None
            failed = (receipt or {}).get('status') in _FAILED_TURNS
            stale = (task.get('status') == 'completed' and not task.get('status_pending')
                     and completed_at and armed_at and completed_at < armed_at)
            if failed or stale and not store.get_integration_job_by_turn(record_id, _integration_turn_key(row)):
                repair_id = row['meta'].get('integration_conflict_job')
                job = store.get_integration_job(repair_id) if repair_id else None
                _block_integration_turn(
                    store, row, 'turn_failed', job=job, preserve_deploy_request=_turn_was_interrupted(task, receipt or {}), board=board,
                )
                row = store.get_worktree(record_id)
                auto = row['meta'].get('auto_merge') or {}
        if repair_id := row['meta'].get('integration_conflict_job'):
            job = store.get_integration_job(repair_id)
            task = board.sessions.get(sid) or {}
            completed_at = task.get('completed_at') or task.get('updated_at') or 0
            armed_at = row['meta'].get('auto_merge_armed_at') or 0
            if job and job['state'] == 'conflict_returning':
                if restart_resuming and not job['meta'].get('repair_dispatched'):
                    # A restart checkpoint proves the repair was admitted before its dispatch receipt was saved.
                    store.update_integration_job(job['job_id'], expected_state='conflict_returning',
                                                 meta={**job['meta'], 'repair_dispatched': True})
                elif (not restart_resuming and not session_busy(board, sid)
                      and (not job['meta'].get('repair_dispatched') or completed_at < armed_at)):
                    _transition_integration_job(
                        store, row, job, 'blocked', blocker='restart_interrupted', armed=False,
                        message='服务重启中断了解冲突复测，请检查隔离区 Git 状态', board=board,
                    )
        if auto.get('state') == 'resolving_conflict' and not restart_resuming:
            task = board.sessions.get(sid)
            if task and not task.get('status_pending') and not session_busy(board, sid):
                store.update_worktree_meta(record_id, {'auto_merge': _auto_merge_blocked(
                    auto, 'merge_conflict', '服务重启中断了自动解冲突复测，请手动处理',
                ), 'auto_merge_armed': False})
        if pending := _pending_handoff(row):
            launch_id = pending['launch_id']
            bound_sid = next((sid for sid, task in board.sessions.items()
                              if (sid in (pending.get('deploy_session_id'), launch_id)
                                  or task.get('launch_id') == launch_id)), None)
            if bound_sid:
                _finish_deploy_handoff(board, store, record_id, launch_id, sid=bound_sid, arm=False)
                row = store.get_worktree(record_id)
            elif row['host'] != 'antigravity':
                _finish_deploy_handoff(board, store, record_id, launch_id,
                                       error='服务重启时部署会话尚未确认，请核验部署状态')
            else:
                _restore_antigravity_deploy_launch(board, row, launch_id)
        handoff = row['meta'].get('deploy_handoff') or {}
        if handoff.get('state') == 'started' and not handoff.get('integrator_session_id'):
            previous = handoff.get('post_deploy_commit') or {}
            if (handoff.get('started_at') and not previous
                    and deployment_turn_active(board, handoff.get('deploy_session_id'))):
                continue
            if previous.get('state') == 'committing':
                handoff = {**handoff, 'post_deploy_commit': _interrupted_deploy_commit(handoff)}
            store.update_worktree_meta(record_id, {'deploy_handoff': {**handoff, 'state': 'settled', 'at': now}})
            _armed_deploy_handoffs(board).pop(record_id, None)
        # A merge receipt is durable before the handoff is created.
        if auto.get('state') == 'merged' or (auto.get('state') == 'skipped' and auto.get('reason') == 'no_changes'):
            job = store.get_integration_job(auto['job_id']) if auto.get('job_id') else None
            _recover_integration_deploy_handoff(board, store, row, auto, job=job)


def dispatch_idle_worktree_gc(board, *, force=False, idle_seconds=None):
    if not force and time.monotonic() - getattr(board, '_worktree_last_gc_at', float('-inf')) < _GC_INTERVAL:
        return None
    with getattr(board, 'worktree_gc_lock', None) or nullcontext():
        now = time.monotonic()
        if not force and now - getattr(board, '_worktree_last_gc_at', float('-inf')) < _GC_INTERVAL:
            return None
        board._worktree_last_gc_at = now
        store = worktree_store(board)
        waiters = store.list_waiters(status=('waiting', 'dispatching', 'promoted'))
        records = store.list_worktrees()
        with board.lock:
            in_flight, _, _ = _auto_merge_turns(board)
            _, _, commits = _main_deploy_state(board)
            active = set(in_flight) | set(getattr(board, '_dispatching_cli_followups', ()))
            active.update(job['sid'] for job in commits.values())
            active.update(getattr(board, '_worktree_gc_admissions', ()))
            active.update(info['worktree_reservation_id'] for info in antigravity_launches(board).values()
                          if info.get('worktree_reservation_id') and not info.get('session_id'))
            active.update(sid for sid in board.sessions if session_busy(board, sid)
                          or board.sessions[sid].get('status_pending'))
            active.update(row['session_id'] for row in waiters)
            active_cwds = {board.sessions[sid].get('cwd') for sid in active if sid in board.sessions}
        for row in records:
            if (row['worktree_path'] in active_cwds or _record_sid(row) in active
                    or row['meta'].get('auto_merge_armed')
                    or (row['meta'].get('auto_merge') or {}).get('state') in {'queued', 'merging', 'resolving_conflict'}
                    or (row['meta'].get('deploy_handoff') or {}).get('state') == 'queued'
                    or (row['meta'].get('deploy_handoff') or {}).get('deploy_session_id') in active):
                active.add(row['session_id'])
        result = worktree.gc_idle_worktrees(
            store, active_session_ids=active, data_dir=store.data_dir,
            idle_seconds=worktree.DEFAULT_IDLE_CLEANUP_SECONDS if idle_seconds is None else idle_seconds,
        )
    if result['cleaned']:
        board.bump_event_seq()
    return result


def finish_antigravity_launch(board, launch_id, sid=None, error=None):
    """Finish a launch whose host UUID can arrive after the create response."""
    from tatai.web.routes import _notify_board_changed

    if not launch_id or not (sid or error):
        return False
    with board.lock:
        info = antigravity_launches(board).get(launch_id) or {}
        reservation = info.get('worktree_reservation_id')
        deploy_source = info.get('worktree_deploy_source')
        if (sid and info.get('worktree_finalized_sid') == sid) or (not sid and info.get('worktree_launch_error')):
            return False
    if sid and (root := main_readonly_root(board, launch_id)):
        _bind_main_readonly(board, sid, root)
        with board.lock:
            if task := board.sessions.get(sid):
                task['main_readonly'] = True
            info['worktree_finalized_sid'] = sid
    if deploy_source:
        if not worktree_integrator.bind_launch(
            board, launch_id, sid=sid, error=error, authoritative=info.get('bound_authoritative', False),
        ):
            _finish_deploy_handoff(board, worktree_store(board), deploy_source, launch_id, sid=sid,
                                   error=error, arm=not info.get('worktree_recovered'))
        with board.lock:
            info.update(worktree_finalized_sid=sid, worktree_launch_error=error)
        return False
    if not reservation:
        return False
    store = worktree_store(board)
    record = store.get_worktree(reservation)
    waiter = store.get_waiter(reservation)
    if sid:
        changed = bind_worktree(board, record, sid, arm=not info.get('worktree_recovered'))
        notified = settle_waiter(board, waiter, sid) if waiter else False
        with board.lock:
            info['worktree_finalized_sid'] = sid
        if changed and not notified:
            _notify_board_changed(board)
            notified = True
        return notified
    elif not info.get('session_id') and not (waiter and waiter['payload'].get('bound_session_id')):
        try:
            if record:
                rollback_worktree(board, record)
        finally:
            if waiter:
                failed = store.update_waiter(reservation, status='failed', error_message=error)
                if failed:
                    settle_waiter(board, failed)
        with board.lock:
            info['worktree_launch_error'] = error
    return False


def recover_antigravity_launch(board, request_id):
    # The request marker can outlive the in-memory Sidecar registration on restart.
    if not request_id or not request_id.startswith('launch_') or len(request_id) != 39:
        return None
    try:
        launch_id = str(uuid.UUID(hex=request_id[7:]))
    except ValueError:
        return None
    store = worktree_store(board)
    record = store.get_worktree(launch_id)
    waiter = store.get_waiter(launch_id)
    valid_record = record and record['host'] == 'antigravity' and record['channel'] == 'app'
    valid_waiter = waiter and waiter['host'] == 'antigravity' and waiter['status'] in {'dispatching', 'dispatched', 'promoted'}
    if not (valid_record or valid_waiter):
        if root := main_readonly_root(board, launch_id):
            with board.lock:
                antigravity_launches(board).setdefault(launch_id, {
                    'cwd': root, 'session_id': None, 'launch_req_id': request_id,
                    'transport': 'app_sidecar', 'main_readonly': True,
                })
            return launch_id
        if worktree_integrator.recover_antigravity_launch(board, launch_id):
            return launch_id
        for row in deployment_records(board).values():
            handoff = row['meta'].get('deploy_handoff') or {}
            if row['host'] == 'antigravity' and launch_id in (handoff.get('launch_id'), handoff.get('failed_launch_id')):
                _restore_antigravity_deploy_launch(board, row, launch_id)
                return launch_id
        return None
    if valid_record and record['status'] not in _LIVE_CHECKOUT:
        # Keep the direct record available to PreToolUse even if the checkout disappeared.
        return launch_id
    launch = {
        'worktree_reservation_id': launch_id, 'launch_req_id': request_id, 'transport': 'app_sidecar',
        'worktree_recovered': True,
        'session_id': (record or {}).get('meta', {}).get('bound_session_id') or
                      (waiter or {}).get('payload', {}).get('bound_session_id'),
        'cwd': record['worktree_path'] if valid_record else waiter['payload']['cwd'],
        'title': waiter['title'] if waiter else record['meta'].get('title'),
    }
    with board.lock:
        antigravity_launches(board).setdefault(launch_id, launch)
    return launch_id


def reconcile_pending_antigravity_launches(board):
    with board.lock:
        pending = [
            (launch_id, info.get('session_id'), info.get('runner'))
            for launch_id, info in antigravity_launches(board).items()
            if (info.get('worktree_reservation_id') or info.get('worktree_deploy_source'))
            and not info.get('worktree_launch_error')
            and (info.get('session_id') is None or info.get('session_id') != info.get('worktree_finalized_sid'))
        ]
    for launch_id, sid, runner in pending:
        if sid:
            finish_antigravity_launch(board, launch_id, sid=sid)
        elif runner and runner.completed and not runner.native_session_id:
            finish_antigravity_launch(
                board, launch_id, error=runner.stream_error or 'Antigravity 未返回会话 ID',
            )


class WorktreeLaunch:
    """One host launch, optionally using a durable worktree or queue reservation."""

    def __init__(self, board, payload, *, waiter=None, deployment=None):
        self.board = board
        self.store = worktree_store(board)
        self.payload = dict(payload)
        self.waiter = waiter
        self.deployment = deployment
        self.reservation_id = (deployment[1] if deployment else waiter['session_id'] if waiter else str(uuid.uuid4()))
        self.record = None
        self.main_readonly = None
        self.response = None

    def respond(self, code, body):
        self.response = code, body

    @property
    def upload_dir(self):
        return self.store.data_dir / 'worktree-wait-uploads' / self.reservation_id

    def images(self, payload):
        if not self.waiter:
            return draft_images(payload.get('draftId'), payload.get('image_ids'))
        images = [self.upload_dir / name for name in self.waiter['payload'].get('image_names', ())]
        if any(not path.is_file() for path in images):
            raise ValueError('排队任务的图片已失效')
        return images

    def bind(self, sid, *, prompt=None):
        if self.deployment:
            worktree_integrator.bind_launch(self.board, self.deployment[1], sid=sid)
            return False
        if self.main_readonly:
            _bind_main_readonly(self.board, sid, self.main_readonly)
            with self.board.lock:
                if task := self.board.sessions.get(sid):
                    task['main_readonly'] = True
            return False
        return bind_worktree(self.board, self.record, sid, prompt=self.payload.get('prompt') if prompt is None else prompt)

    def prepare(self, cwd, host, title, *, channel=None, uses_claude=False,
                can_launch_main=True, provider=None):
        mode = 'direct' if self.deployment else self.payload.get('worktree_mode', 'auto')
        if mode == 'readonly_main':
            if host not in _MAIN_READONLY_HOSTS:
                raise WorktreeRequestError('当前宿主不支持主仓只读问答')
            if not can_launch_main:
                raise WorktreeRequestError('请先授权 Claude 信任主目录')
            root = worktree.resolve_repo_root(cwd)
            if not root:
                raise WorktreeRequestError('所选目录不属于 Git 仓库')
            self.main_readonly = root
            if host == 'antigravity':
                # The App may emit its first tool hook before the native ID is known.
                _bind_main_readonly(self.board, self.reservation_id, root)
            return root
        base_ref = _optional_text(self.payload, 'worktree_base_ref')
        preference = self.payload.get('worktree_remember_pref')
        remember_choice = preference is True
        if isinstance(preference, bool):
            preference = None
        if preference is not None and (not isinstance(preference, str) or preference not in _PREFERENCES):
            raise WorktreeRequestError('无效的 Worktree 仓库偏好')
        if mode == 'direct' and not (preference or remember_choice):
            if not can_launch_main:
                raise WorktreeRequestError('请先授权 Claude 信任主目录')
            if self.deployment:
                handoff = self.deployment[2]
                if os.path.realpath(cwd) != handoff['repo_root']:
                    raise WorktreeRequestError('部署会话解析到的目录与主仓不符', 409)
                worktree_integrator.check_launch(self.board, handoff)
                return handoff['repo_root']
            if self.waiter:
                if worktree.resolve_repo_root(cwd) != self.waiter['repo_root']:
                    raise WorktreeRequestError('排队期间项目目录已变化')
                return self.waiter['payload']['cwd']
            return cwd
        preflight = _preflight(self.board, cwd, host, base_ref, channel=channel, uses_claude=uses_claude)
        root = preflight.get('repo_root')
        if self.waiter and root != self.waiter['repo_root']:
            raise WorktreeRequestError('排队期间项目目录已变化')
        if mode == 'auto':
            remembered = _PREFERENCES.get(preflight.get('repo_preference'))
            if preflight['host_support']['supported'] and (remembered or preflight['default_enable_worktree']):
                if preflight.get('force_confirm_low_disk'):
                    _disk_gate(preflight, self.payload.get('worktree_confirm_disk'))
                mode = remembered or 'worktree'
            else:
                mode = 'direct'
        if remember_choice:
            preference = next(key for key, choice in _PREFERENCES.items() if choice == mode)
        if mode in {'direct', 'wait_main'} and not can_launch_main:
            raise WorktreeRequestError('请先授权 Claude 信任主目录')
        if mode == 'direct':
            if root and preference:
                self.store.set_repo_preference(root, preference)
            return cwd
        if not preflight['host_support']['supported']:
            raise WorktreeRequestError(preflight['host_support']['reason'])
        if not root:
            if preflight.get('unborn_head'):
                raise WorktreeRequestError('所选 Git 仓库尚无任何提交，暂不支持 Worktree 隔离')
            raise WorktreeRequestError('所选目录不属于 Git 仓库')
        if mode == 'wait_main':
            if worktree._checkout_roots(cwd)[1] != root:
                raise WorktreeRequestError('请从主仓目录发起等待主目录的任务')
            self.enqueue(cwd, root, host, title, provider or host, uses_claude, preflight, preference)
            return None
        _disk_gate(preflight, self.payload.get('worktree_confirm_disk'))
        result = worktree.create_worktree(
            root, session_id=self.reservation_id, title=title, host=host, channel=channel,
            base_ref=preflight['base_commit'], store=self.store,
            meta={'claude_trusted': uses_claude, 'title': title}, auto_merge_on_complete=(
                self.payload['worktree_auto_merge'] if self.payload.get('worktree_auto_merge') is not None
                else preflight['default_auto_merge_on_complete']
            ),
            auto_deploy_after_merge=(
                self.payload['worktree_auto_deploy'] if self.payload.get('worktree_auto_deploy') is not None
                else preflight['default_auto_deploy_after_merge']
            ),
        )
        if not result.pop('ok'):
            raise WorktreeRequestError(result['error'], 409)
        self.record = result
        requested_ref = preflight['base_ref']
        selected_branch = requested_ref.removeprefix('refs/heads/')
        meta = {**result['meta'], 'default_target_branch':
                selected_branch if selected_branch in preflight['branches'] else preflight['current_branch']}
        self.record = self.store.update_worktree(self.reservation_id, base_ref=requested_ref, meta=meta) or result
        _sync_worktree_manifest(self.record)
        if host == 'antigravity':
            # Native registration can arrive after the first reply or a Board restart.
            self.record = arm_worktree_auto_merge(
                self.board, self.reservation_id, record=self.record, prompt=self.payload.get('prompt'),
            ) or self.record
        if uses_claude:
            claude_launch.ensure_trusted_folder(result['worktree_path'])
        if preference:
            self.store.set_repo_preference(root, preference)
        return result['worktree_path']

    def enqueue(self, cwd, root, host, title, provider, uses_claude, preflight, preference):
        from tatai.web.routes import _notify_board_changed

        request = dict(self.payload)
        if request.get('worktree_auto_merge') is None:
            request['worktree_auto_merge'] = preflight['default_auto_merge_on_complete']
        if request.get('worktree_auto_deploy') is None:
            request['worktree_auto_deploy'] = preflight['default_auto_deploy_after_merge']
        if request.get('folderPath') is not None:
            request.update(folderPath=cwd, newFolder=None)
        images = self.images(request)
        try:
            if images:
                self.upload_dir.mkdir(mode=0o700, parents=True)
                for path in images:
                    shutil.copyfile(path, self.upload_dir / path.name)
            waiter = worktree_queue.enqueue_waiter(
                self.store, session_id=self.reservation_id, repo_root=root, host=host, title=title,
                payload={'request': request, 'cwd': cwd, 'uses_claude': uses_claude,
                         'provider': provider, 'image_names': [path.name for path in images]},
                waiting_for=preflight['active_main_sessions'],
            )
        except Exception:
            shutil.rmtree(self.upload_dir, ignore_errors=True)
            raise
        _wait_session(self.board, waiter)
        _notify_board_changed(self.board)
        if preference:
            self.store.set_repo_preference(root, preference)
        self.respond(202, {'ok': True, 'session_id': self.reservation_id, 'threadId': self.reservation_id,
                           'hostId': 'local' if host == 'codex' else host, 'queued': True,
                           'worktree_wait': public_waiter(waiter)})

    def run(self, handler):
        with worktree_gc_admission(self.board, self.reservation_id):
            return self._run(handler)

    def _run(self, handler):
        from tatai.web.routes import _notify_board_changed, _with_session_summary

        try:
            _auto_merge_setting(self.payload, 'worktree_auto_merge', optional=True)
            _auto_merge_setting(self.payload, 'worktree_auto_deploy', optional=True)
            if self.payload.get('worktree_mode') == 'readonly_main' and self.payload.get('host') in (None, 'codex', 'local'):
                from tatai.core.dispatch import launch_codex_main_readonly
                launch_codex_main_readonly(self)
            else:
                handler.launch_thread(self.payload, launch=self)
        except WorktreeRequestError as exc:
            self.respond(exc.status, exc.body)
        except (ValueError, worktree.WorktreeError) as exc:
            self.respond(400, {'ok': False, 'error': str(exc)[:300]})
        except Exception:
            _LOG.exception('Worktree session launch failed')
            self.respond(503, {'ok': False, 'error': '会话启动失败'})
        code, body = self.response or (503, {'ok': False, 'error': '会话启动未返回结果'})
        sid = body.get('threadId')
        if code >= 400:
            if self.record:
                try:
                    rollback_worktree(self.board, self.record)
                except (OSError, sqlite3.Error, worktree.WorktreeError):
                    _LOG.exception('Rollback failed for Worktree %s', self.reservation_id)
        elif sid:
            changed = self.bind(sid)
            notified = settle_waiter(self.board, self.waiter, sid) if self.waiter else False
            if changed and not notified:
                _notify_board_changed(self.board)
            if code in (201, 202):
                _with_session_summary(handler, body, server=self.board)
        return code, body


def _session_launcher(board):
    from tatai.web.handlers.antigravity import AntigravityHandlers
    from tatai.web.handlers.claude import ClaudeHandlers
    from tatai.web.handlers.codex import CodexHandlers
    from tatai.web.handlers.teams import TeamHandlers

    class InternalSessionLauncher(CodexHandlers, ClaudeHandlers, AntigravityHandlers, TeamHandlers):
        server = board

    return InternalSessionLauncher()


def launch_waiter(board, waiter, *, promote=None):
    request = dict(waiter['payload']['request'])
    request.pop('worktree_remember_pref', None)
    request.update(promote or {}, worktree_mode='worktree' if promote is not None else 'direct')
    launch = WorktreeLaunch(board, request, waiter=waiter)
    # The placeholder holds the claim while the host launch is pending.
    if promote is None:
        _wait_session(board, waiter, 'running')
    code, body = launch.run(_session_launcher(board))
    if code >= 400:
        return {**body, 'ok': False}
    if body.get('pending'):
        # A callback may have bound the real session while returning the response.
        current = worktree_store(board).get_waiter(waiter['session_id'])
        if current and not current['payload'].get('bound_session_id'):
            with board.lock:
                placeholder = board.sessions.get(waiter['session_id'])
                if placeholder and launch.record:
                    placeholder.update(cwd=launch.record['worktree_path'], status='running')
    return {**body, 'ok': True}


def _payload(handler, max_body=16 * 1024):
    result = handler.read_browser_json(max_body)
    if not isinstance(result, dict):
        raise WorktreeRequestError('请求内容必须为对象')
    return result


def _send(handler, action):
    try:
        code, body = action()
    except PermissionError:
        code, body = 403, {'ok': False, 'error': 'origin'}
    except WorktreeRequestError as exc:
        code, body = exc.status, exc.body
    except (ValueError, worktree.WorktreeError) as exc:
        code, body = 400, {'ok': False, 'error': str(exc)[:300]}
    except (OSError, sqlite3.Error):
        _LOG.exception('Worktree request failed')
        code, body = 503, {'ok': False, 'error': '暂时无法读取或保存 Worktree 数据'}
    handler.send_json(code, body)


def post_preflight(handler, path, match):
    def action():
        payload = _payload(handler)
        cwd = _optional_text(payload, 'cwd')
        host = _optional_text(payload, 'host') or 'codex'
        if not cwd or not Path(cwd).is_absolute() or not Path(cwd).is_dir():
            raise WorktreeRequestError('请选择有效的工作目录')
        return 200, _preflight(handler.server, cwd, host, _optional_text(payload, 'base_ref'))
    _send(handler, action)


def post_preference(handler, path, match):
    def action():
        payload = _payload(handler)
        repo = _optional_text(payload, 'repo_root')
        root = worktree.resolve_repo_root(repo) if repo and Path(repo).is_absolute() else None
        preference = payload.get('preference')
        if not root or preference is not None and (not isinstance(preference, str) or preference not in _PREFERENCES):
            raise WorktreeRequestError('无效的仓库或 Worktree 偏好')
        store = worktree_store(handler.server)
        if preference is None:
            store.delete_repo_preference(root)
        else:
            store.set_repo_preference(root, preference)
        return 200, {'ok': True, 'repo_root': root, 'preference': preference}
    _send(handler, action)


def _post_deploy_verify_repo(repo):
    root = worktree.resolve_repo_root(repo) if isinstance(repo, str) and Path(repo).is_absolute() else None
    if not root:
        raise WorktreeRequestError('请选择有效的项目仓库')
    return root


def get_post_deploy_verify(handler, path, match):
    def action():
        query = parse_qs(urlsplit(handler.path).query)
        root = _post_deploy_verify_repo((query.get('repo_root') or [None])[0])
        return 200, {'ok': True, **worktree_store(handler.server).get_repo_post_deploy_verify(root)}
    _send(handler, action)


def post_post_deploy_verify(handler, path, match):
    def action():
        from tatai.core.orchestration.delegation_runtime import normalize_project_post_deploy_verify

        payload = _payload(handler)
        root = _post_deploy_verify_repo(payload.get('repo_root'))
        if payload.keys() - {'repo_root', 'enabled', 'steps'} or not isinstance(payload.get('enabled'), bool):
            raise WorktreeRequestError('enabled 必须为布尔值，仅支持 repo_root、enabled、steps')
        steps, error = normalize_project_post_deploy_verify(payload.get('steps'))
        if error:
            raise WorktreeRequestError(error)
        store = worktree_store(handler.server)
        store.set_repo_post_deploy_verify(root, payload['enabled'], steps)
        return 200, {'ok': True, **store.get_repo_post_deploy_verify(root)}
    _send(handler, action)


def post_settings(handler, path, match):
    def action():
        board = handler.server
        updates = _payload(handler, 1024)
        if not updates or updates.keys() - _SETTING_KEYS:
            raise WorktreeRequestError('请提供至少一个有效的 Worktree 全局设置字段')
        for key in updates:
            _auto_merge_setting(updates, key)
        settings = worktree_store(board).set_settings(updates)
        board.bump_event_seq()
        return 200, {'ok': True, 'settings': settings}
    _send(handler, action)


def get_worktrees(handler, path, match):
    def action():
        store = worktree_store(handler.server)
        settings = store.get_settings()
        records = [public_worktree(record, default_auto_merge=settings['auto_merge_on_complete'],
                                   default_auto_deploy=settings['auto_deploy_after_merge'], board=handler.server,
                                   store=store)
                   for record in store.list_worktrees()]
        return 200, {'ok': True, 'worktrees': records, 'settings': settings,
                     'default_auto_deploy_after_merge': settings['auto_deploy_after_merge'],
                     'default_auto_commit_main_after_deploy': settings['auto_commit_main_after_deploy'],
                     'default_sync_remote_before_deploy': settings['sync_remote_before_deploy'],
                     'waiters': [public_waiter(row) for row in worktree_queue.list_waiters(store)],
                     'managed_total_bytes': store.managed_total_bytes(),
                     'quota_bytes': worktree.DEFAULT_THRESHOLDS['max_total_quota_bytes'],
                     'max_total_quota_bytes': worktree.DEFAULT_THRESHOLDS['max_total_quota_bytes']}
    _send(handler, action)


def _session_record(board, sid, store):
    with board.lock:
        task = dict(board.sessions.get(sid) or {})
    by_id, by_path = _bound_records(store)
    return by_id.get(sid) or (_checkout_for(task, by_id, by_path, str(store.data_dir)) if task else None)


def get_session_worktree(handler, path, match):
    sid, operation = match.groups()

    def action():
        store = worktree_store(handler.server)
        record = _session_record(handler.server, sid, store)
        if operation == 'status':
            if not record:
                integrators = worktree_integrator.integrator_session_views(handler.server, session_id=sid)
                if integrators:
                    return 200, {'ok': True, 'integrator': integrators[0]['integrator']}
            detail = None
            if record:
                if record.get('status') in {'cleaned', 'orphaned'}:
                    detail = {'status': record['status'], 'disk_bytes': 0}
                else:
                    detail = worktree.get_worktree_status(record)
                    detail['uncommitted_count'] = len(detail['uncommitted_files'])
                    detail['unmerged_count'] = len(detail['unmerged_commits'])
            waiter = store.get_waiter(sid)
            public = public_worktree(record, board=handler.server, store=store)
            integration = {key: public[key] for key in ('latest_integration_job', 'integration_stats', 'repo_lease')} if public else {
                'latest_integration_job': None, 'integration_stats': None, 'repo_lease': None,
            }
            return 200, {'ok': True, **integration, 'worktree': public, 'status_detail': detail,
                         'worktree_wait': public_waiter(waiter)}
        if not record:
            raise WorktreeRequestError('未找到该会话的 Worktree', 404)
        file_path = parse_qs(urlsplit(handler.path).query).get('file', [None])[0]
        return 200, {'ok': True, 'base_ref': record.get('base_ref'),
                     **worktree.get_worktree_diff(record, file_path=file_path)}
    _send(handler, action)


def _queue_action(board, store, sid, operation, payload):
    waiter = store.get_waiter(sid)
    if not waiter or waiter['status'] != 'waiting':
        raise WorktreeRequestError('该会话已离开排队状态', 409)
    if operation == 'wait-cancel':
        outcome = worktree_queue.cancel_waiter(store, sid)
        if outcome:
            settle_waiter(board, outcome)
    else:
        _auto_merge_setting(payload, 'worktree_auto_merge', optional=True)
        _auto_merge_setting(payload, 'worktree_auto_deploy', optional=True)
        uses_claude = waiter['payload']['uses_claude']
        base_ref = _optional_text(payload, 'base_ref') or waiter['payload']['request'].get('worktree_base_ref')
        preflight = _preflight(board, waiter['repo_root'], waiter['host'], base_ref, uses_claude=uses_claude)
        disk_confirmed = payload.get('worktree_confirm_disk')
        _disk_gate(preflight, disk_confirmed)
        launch_result = {}

        def launch(row):
            launch_result.update(launch_waiter(board, row, promote={
                'worktree_base_ref': base_ref,
                'worktree_confirm_disk': disk_confirmed,
                **{key: payload[key] for key in ('worktree_auto_merge', 'worktree_auto_deploy')
                   if payload.get(key) is not None},
            }))
            return launch_result

        outcome = worktree_queue.promote_waiter_to_worktree(store, sid, launch)
        if outcome and outcome['status'] == 'failed':
            if launch_result.get('code') == 'worktree_disk_confirm_required':
                outcome = store.update_waiter(
                    sid, expected_status='failed', status='waiting', started_at=None, error_message=None,
                ) or outcome
                _wait_session(board, outcome)
                board.bump_event_seq()
            else:
                settle_waiter(board, outcome)
            return 409, {**launch_result, 'ok': False, 'worktree_wait': public_waiter(outcome)}
        if outcome:
            outcome = store.get_waiter(sid)
            return 200, {**launch_result, 'ok': True, 'session_id': launch_result.get('threadId') or sid,
                         'worktree_wait': public_waiter(outcome)}
    if not outcome:
        raise WorktreeRequestError('该会话已离开排队状态', 409)
    return 200, {'ok': True, 'session_id': sid, 'worktree_wait': public_waiter(outcome)}


def _post_integration_action(board, store, record, operation, payload):
    sid, record_id = _record_sid(record), record['session_id']
    requested_job_id = _optional_text(payload, 'job_id')
    prepared = None
    with _auto_merge_metadata_lock(board):
        record = store.get_worktree(record_id) or record
        job = store.get_latest_integration_job(record_id)
        if not job or (requested_job_id is not None and requested_job_id != job['job_id']):
            raise WorktreeRequestError('当前合回工单已变化，请刷新会话状态', 409)
        if operation == 'skip-integration':
            if job['state'] not in {'pending', 'queued', 'blocked', 'conflict_returning'}:
                raise WorktreeRequestError('当前合回工单无法跳过', 409)
            if record['meta'].get('auto_merge_armed') and _integration_turn_key(record) != job['turn_key']:
                raise WorktreeRequestError('会话已开始新的回合，请刷新会话状态', 409)
            job = _transition_integration_job(
                store, record, job, 'skipped', blocker='user_skipped', message='已跳过本轮自动合回', armed=False,
            )
            deferred = record['meta'].get('deferred_deploy') or {}
            if deferred.get('requested') and not deferred.get('merged_commit'):
                store.update_worktree_meta(record_id, {'deferred_deploy': {**deferred, 'requested': False}})
        else:
            with board.lock:
                ready = sid in board.sessions and not session_busy(board, sid)
            if (job['state'] != 'blocked' or job['blocker'] not in {'merge_conflict', 'conflict_limit_reached'}
                    or record['status'] not in worktree.AUTO_MERGE_STATUSES or not ready):
                raise WorktreeRequestError('当前会话没有可处理的合回冲突，或仍在运行', 409)
            if not worktree._valid_managed_checkout(record, worktree._worktrees_root(store=store)):
                raise WorktreeRequestError('托管 Worktree 路径或分支与记录不符', 409)
            prepared = _prepare_conflict_resolution(board, sid, record, store, job, manual=True)
            if not prepared:
                raise WorktreeRequestError('当前会话无法派发解冲突任务', 409)
            job = prepared[0]
        if not job:
            raise WorktreeRequestError('当前合回工单已变化，请刷新会话状态', 409)
    if operation == 'skip-integration':
        _notify_todo_sink(board, 'notify_user_abandoned', sid, reason='user_abandoned')
        notify_scheduler_if_delivery_idle(board, sid)
    if prepared:
        _dispatch_conflict_resolution(board, sid, record, store, prepared)
        job = store.get_integration_job(job['job_id'])
        if job['state'] == 'blocked':
            return 409, {'ok': False, 'error': job['message'], 'latest_integration_job': job}
    else:
        from tatai.core.dispatch import wake_worktree_waiters

        wake_worktree_waiters(board)
    board.bump_event_seq()
    saved = store.get_worktree(record_id)
    return 200, {'ok': True, 'latest_integration_job': job, 'worktree': public_worktree(saved, store=store)}


def post_session_worktree(handler, path, match):
    sid, operation = match.groups()
    board = handler.server

    def action():
        if handler.current_principal().kind == 'share_guest':
            raise WorktreeRequestError('访客无权操作 Worktree', 403)
        if operation in {'merge', 'resolve-conflict', 'skip-integration', 'integrator-deploy',
                          'integrator-troubleshoot', 'integrator-dismiss-blocker', 'integrator-cancel-queue',
                          'deploy-callback'} and '?' in handler.path:
            raise WorktreeRequestError('该接口不接受查询参数')
        payload = _payload(handler, 1024 if operation == 'settings' else 16 * 1024)
        store = worktree_store(board)
        if operation == 'deploy-callback':
            action_name = _optional_text(payload, 'action')
            actions = {
                'cancel': worktree_integrator.cancel_deploy_callback,
                'restore': worktree_integrator.restore_deploy_callback,
                'replay': worktree_integrator.replay_deploy_callback,
            }
            if action_name not in actions:
                raise WorktreeRequestError('无效的部署回调操作')
            batch_id = _optional_text(payload, 'batch_id')
            batch_seq = payload.get('batch_seq')
            if batch_seq is not None and (type(batch_seq) is not int or batch_seq < 1):
                raise WorktreeRequestError('batch_seq 必须为正整数')
            callback = actions[action_name](board, sid, batch_id=batch_id, batch_seq=batch_seq)
            saved = bound_worktree(board, sid, include_inactive=True)
            return 200, {'ok': True, 'worktree': public_worktree(saved, board=board, store=store),
                         'deploy_callback': callback}
        if operation == 'integrator-deploy':
            return worktree_integrator.request_deployment(board, sid, payload)
        if operation == 'integrator-troubleshoot':
            return worktree_integrator.request_troubleshoot(board, sid, payload)
        if operation == 'integrator-dismiss-blocker':
            return worktree_integrator.dismiss_blocker(board, sid, payload)
        if operation == 'integrator-cancel-queue':
            return worktree_integrator.cancel_queue(board, sid, payload)
        if operation.startswith('wait-'):
            return _queue_action(board, store, sid, operation, payload)
        record = _session_record(board, sid, store)
        if not record or not record['managed_by_tower']:
            raise WorktreeRequestError('此操作仅适用于看板托管的 Worktree')
        if operation in {'resolve-conflict', 'skip-integration'}:
            return _post_integration_action(board, store, record, operation, payload)
        if operation == 'settings':
            with board.lock:
                task = board.sessions.get(sid) or {}
                unavailable = (task.get('provider') == 'trae' or task.get('main_readonly')
                               or task.get('is_repo_integrator'))
            if unavailable or record['host'] == 'trae' or main_readonly_root(board, sid):
                raise WorktreeRequestError('此操作仅适用于可写的托管 Worktree')
            if not payload or payload.keys() - _SESSION_SETTING_KEYS:
                raise WorktreeRequestError('请提供至少一个有效的 Worktree 会话设置字段')
            updates = {key: _auto_merge_setting(payload, key) for key in payload}
            record_id = record['session_id']
            with _auto_merge_metadata_lock(board):
                current = store.get_worktree(record_id)
                if not current or current['status'] not in _LIVE_CHECKOUT:
                    raise WorktreeRequestError('该托管 Worktree 已不可用')
                if updates.get('auto_deploy_after_merge') is False:
                    deferred = _effective_deferred_deploy(current['meta'])
                    if (deferred.get('requested') and not deferred.get('merged_commit')
                            and _deploy_authorized_only_by_setting(deferred)):
                        updates['deferred_deploy'] = {**deferred, 'requested': False}
                    job = store.get_latest_integration_job(record_id)
                    if (job and job['state'] in {'pending', 'queued', 'conflict_returning'}
                            and not job.get('merged_commit') and job['deploy_requested']
                            and _deploy_authorized_only_by_setting(job['meta'].get('deploy_request') or deferred)):
                        store.update_integration_job(job['job_id'], expected_state=job['state'], deploy_requested=False)
                saved = store.update_worktree_meta(record_id, updates, allowed_statuses=_LIVE_CHECKOUT)
                if not saved:
                    raise WorktreeRequestError('该托管 Worktree 已不可用')
            _sync_worktree_manifest(saved)
            board.bump_event_seq()
            return 200, {'ok': True, 'worktree': public_worktree(saved, board=board, store=store)}
        if operation == 'remove':
            args = {'force': payload.get('force') is True,
                    'delete_branch': payload.get('delete_branch', True) is True}
        else:
            args = {'target_branch': _optional_text(payload, 'target_branch'),
                    'mode': _optional_text(payload, 'mode') or 'auto'}
        force = operation == 'merge' and 'force' in payload and _auto_merge_setting(payload, 'force')
        stash_main = operation == 'merge' and 'stash_main' in payload and _auto_merge_setting(payload, 'stash_main')
        deploy = operation == 'merge' and 'deploy_after_merge' in payload and _auto_merge_setting(
            payload, 'deploy_after_merge',
        )
        deploy_prompt = _optional_text(payload, 'deploy_prompt') if deploy else None
        peers = active_main_sessions(board, record['repo_root']) if operation != 'remove' else []
        if operation == 'merge-preview' or peers:
            preview = worktree.preview_merge(record, **args)
            preview['has_uncommitted'] = 'worktree_dirty' in preview['blockers']
            if peers and preview['target_checked_out_in_main']:
                preview['blockers'].append('main_checkout_busy')
                preview.update(can_merge=False, active_main_sessions=peers,
                               error='请等待主目录上的会话结束后再合并')
            if operation == 'merge-preview':
                return 200, {'ok': True, **preview}
            if 'main_checkout_busy' in preview['blockers']:
                return 409, {'ok': False, **preview}
        source_sid = _record_sid(record)
        record_id = record['session_id']

        def checkout_idle():
            with board.lock:
                if session_busy(board, source_sid) or any(
                    task.get('cwd') == record['worktree_path'] and session_busy(board, task['session_id'])
                    for task in board.sessions.values()
                ):
                    return False
                inputs = _auto_merge_turn_inputs(board, source_sid)
            phase, blocker = _classify_auto_merge_turn(board, source_sid, inputs=inputs, check_delivery=False)
            if phase == 'running' or (deploy and inputs[0] and phase != 'completed'
                                      and not (force and blocker in _GATE_BLOCKERS)):
                return False
            return not (deploy or force) or not _native_codex_questions_pending(board, source_sid)

        if not checkout_idle():
            raise WorktreeRequestError('请等待会话结束后再操作 Worktree', 409, blockers=['worktree_session_running'])
        lease = job = None
        if operation == 'merge':
            with _auto_merge_metadata_lock(board):
                record = store.get_worktree(record_id) or record
                job = store.get_latest_integration_job(record_id)
                _, blocker = _classify_auto_merge_turn(board, source_sid, check_delivery=False)
                if job and job['turn_key'] == _integration_turn_key(record) and job['state'] == 'blocked':
                    blocker = job['blocker'] if job['blocker'] in _GATE_BLOCKERS else blocker
                if blocker in _GATE_BLOCKERS and not force:
                    raise WorktreeRequestError(_TURN_BLOCK_MESSAGES[blocker], 409, blockers=[blocker])
                root = record['repo_root']
                with board.lock:
                    in_flight = set(_auto_merge_turns(board)[0])
                    commit_pending = root in _main_deploy_state(board)[2]
                if commit_pending or any(
                    row['session_id'] in in_flight or _pending_handoff(row)
                    for row in store.list_worktrees(repo_root=root)
                ):
                    raise WorktreeRequestError('主仓已有合回或部署操作正在执行', 409, blockers=['main_checkout_busy'])
                lease = store.acquire_repo_lease(
                    root, holder_kind='merge', holder_id=job['job_id'] if job else uuid.uuid4().hex,
                    owner_session_id=source_sid, lease_ttl=_INTEGRATION_LEASE_TTL,
                )
                if not lease:
                    raise WorktreeRequestError('主仓已有合回正在执行', 409, blockers=['main_checkout_busy'])
                with board.lock:
                    _auto_merge_turns(board)[0].add(record_id)
        queued = None
        try:
            if operation == 'merge':
                intent = _deploy_intent(record, 'manual_merge_deploy', **(
                    {'deploy_prompt': deploy_prompt.strip()} if deploy_prompt else {}
                )) if deploy else None
                merge = worktree.stash_and_merge_worktree if stash_main else worktree.merge_worktree
                with _renewing_merge_lease(store, lease):
                    result = merge(
                        record, **args, store=store, commit_dirty=payload.get('commit_dirty') is True,
                        commit_message=_optional_text(payload, 'commit_message'),
                        cleanup_after=payload.get('cleanup_after', True) is True,
                        deferred_deploy=intent, skip_deploy=payload.get('deploy_after_merge') is False,
                        active_main_fn=lambda root: active_main_sessions(board, root),
                        ready_fn=checkout_idle,
                    )
                    if stash_main:
                        preserved = result.get('stash_preserved', False)
                        restored = result['ok'] and 'stash_preserved' in result and not preserved
                        result.setdefault('stash_restored', restored)
                        result.setdefault('stash_preserved', preserved)
                        result.setdefault('stash_ref', None)
                        result.setdefault('stash_message', result.get('stash_error') or (
                            '主仓改动已还原' if restored else '主仓改动保留在 Git stash 中' if preserved else None
                        ))
                    if result['ok']:
                        with _auto_merge_metadata_lock(board):
                            if job and job['state'] != 'deployed':
                                job = _transition_integration_job(
                                    store, record, job, 'merged', armed=False,
                                    head_commit=result.get('head_commit'), merged_commit=result['merged_commit'],
                                    message=f'已合回 {result["target_branch"]}',
                                    deploy_requested=bool(intent) or (payload.get('deploy_after_merge') is not False
                                                                       and job['deploy_requested']),
                                    meta={'bypassed_gate': force, 'dirty_files': [], 'dirty_count': 0,
                                          'busy_sessions': [], 'conflict_files': [], 'reason': None,
                                          **({'deploy_request': intent} if intent else {}),
                                          **{key: result[key] for key in ('stash_restored', 'stash_preserved',
                                                                         'stash_ref', 'stash_message',
                                                                         'merge_changes') if key in result}},
                                )
                            if not result.get('already_merged'):
                                deferred = _effective_deferred_deploy(store.get_worktree(record_id)['meta'])
                                deploy_summary = None
                                if deferred.get('requested'):
                                    deploy_summary = (deferred.get('deploy_summary') or deferred.get('deploy_prompt')
                                                      or (job or {}).get('deploy_summary'))
                                worktree_integrator.record_merge_event(
                                    board, record, result, deploy_requested=bool(deferred.get('requested')),
                                    job_id=job['job_id'] if job else None, manual=True,
                                    deploy_summary=deploy_summary,
                                )
            else:
                result = worktree.remove_worktree(record, **args, store=store)
            if operation == 'merge' and result['ok'] and (deploy or 'deploy_after_merge' not in payload):
                queued = _queue_deploy_handoff(
                    board, store, record, result.get('target_branch'), result.get('merged_commit'), manual=True,
                    request_at=intent['at'] if intent else None,
                    integration_job_id=job['job_id'] if job and job['state'] in {'merged', 'skipped'} else None,
                )
                result['record'] = store.get_worktree(record_id) or result['record']
        finally:
            if operation == 'merge':
                _release_worktree_dispatch(board, record_id, notify=False)
        if queued and deploy:
            from tatai.core.dispatch import wake_worktree_waiters

            wake_worktree_waiters(board)
        if operation == 'merge' and not result['ok']:
            result.setdefault('blockers', ['git_error'])
        if result['ok']:
            if operation == 'remove' and record['status'] not in {'merged', 'cleaned'}:
                _notify_todo_sink(board, 'notify_user_abandoned', source_sid, reason='user_abandoned')
            if (result['status'] == 'cleaned' and record['host'] != 'claude'
                    and record['meta'].get('claude_trusted')):
                try:
                    claude_launch.revoke_trusted_folder(record['worktree_path'])
                except OSError as exc:
                    result.setdefault('warnings', []).append(f'Claude 目录信任清理失败：{exc}')
            board.bump_event_seq()
        if result.get('record'):
            result['record'] = public_worktree(result['record'], board=board, store=store)
            if operation == 'merge' and result['ok']:
                result['worktree'] = result['record']
        return (200 if result['ok'] else 409), result
    _send(handler, action)


def antigravity_worktree_prompt(prompt, record, *, board=None, store=None, allow_auto_merge=None, allow_auto_deploy=True,
                            session_id=None, role_id=None):
    if is_operator_worktree_exempt(board, session_id, role_id=role_id):
        return prompt
    if not record:
        return prompt
    use_auto_merge, use_auto_deploy = _worktree_prompt_permissions(
        board, record, store, allow_auto_merge, allow_auto_deploy,
    )
    prompt = _insert_worktree_deploy_prompt(prompt, record, use_auto_merge, use_auto_deploy)
    guidance = (worktree_guard._CONTEXT_AUTO_DEPLOY_HANDOFF_GUIDANCE if use_auto_deploy
                else worktree_guard._CONTEXT_DEPLOY_HANDOFF_GUIDANCE if use_auto_merge
                else worktree_guard.HOLD_ONLY_HANDOFF_GUIDANCE)
    context, close, rest = prompt.partition('</tower-worktree-context>')
    if close and worktree_guard.WORKTREE_CONTEXT_MARKER in context:
        guides = (worktree_guard._CONTEXT_AUTO_DEPLOY_HANDOFF_GUIDANCE, worktree_guard._CONTEXT_DEPLOY_HANDOFF_GUIDANCE,
                  *worktree_guard.DEPLOY_HANDOFF_GUIDANCES)
        previous = max((value for value in guides if value in context), key=len, default=None)
        if previous:
            context = context.replace(previous, guidance, 1)
        prompt = context + close + rest
    return worktree_guard.inject_worktree_prompt_context(
        prompt, worktree_path=record['worktree_path'], repo_root=record['repo_root'],
        branch_name=record['branch_name'], auto_merge=use_auto_merge, auto_deploy=use_auto_deploy,
    )
