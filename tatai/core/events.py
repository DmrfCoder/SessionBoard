"""The board's change signal: a cheap stamp per session and one shared poller that wakes event streams.

board_signature reads the Claude and Antigravity wait queues and the
Antigravity transport state directly; the host adapter interface (M1-4) will
let each host contribute its part instead.
"""
from contextlib import nullcontext
import hashlib
import os
import sqlite3
import time
from types import SimpleNamespace

import antigravity_sessions
import claude_sessions
import cli_continuations
import followup_outbox

from tatai.core.approvals.store import ApprovalStore
from tatai.core.hook_spool import replay_pending_spool
from tatai.core.permissions import PermissionSettings
from tatai.core.transcript_cache import transcript_file_stamp, transcript_metrics_version
from tatai.hosts.antigravity.state import antigravity_sidecar, antigravity_waits, get_antigravity_transport_mode
from tatai.hosts.antigravity.state import get_team_aiden_gemini_enabled
from tatai.hosts.claude.state import claude_waits
from tatai.storage import db, db_path, wal_keeper


def _raw_host_sources(board, task, *, discover_children=False, continuations=None):
    session_id = task.get('session_id')
    provider = task.get('provider', 'codex')
    stores = vars(board)

    def file_version(sid, native_id, *, root=False):
        path = None
        if provider == 'claude':
            hint = stores.get('claude_transcripts', {}).get(sid)
            path = claude_sessions.known_transcript(native_id, hint)
            if path is None and discover_children and not root:
                path = claude_sessions.find_transcript(native_id, hint)
        elif provider == 'antigravity':
            hint = stores.get('antigravity_transcripts', {}).get(sid)
            path = antigravity_sessions.known_transcript(native_id, hint)
            if path is None and discover_children and not root:
                path = antigravity_sessions.find_transcript(native_id, hint)
        elif provider == 'codex':
            path = stores.get('rollout_paths', {}).get(sid if root else native_id)
        if path is None:
            return None
        try:
            return (os.fspath(path), transcript_file_stamp(path))
        except OSError:
            return None

    continuation = None
    if session_id:
        continuation = continuations.get(session_id) if continuations is not None else cli_continuations.get(session_id)
    chain = (continuation or {}).get('cli_chain') or []
    root = file_version(session_id, task.get('native_session_id'), root=True)
    segments = [
        (seg, file_version(seg.get('child_session_id'), seg['cli_id']))
        for seg in chain if seg.get('cli_id')
    ]
    return root, segments


def _ordered_signature_value(value):
    if isinstance(value, dict):
        return {key: _ordered_signature_value(value[key]) for key in sorted(value, key=repr)}
    if isinstance(value, list):
        return [_ordered_signature_value(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_ordered_signature_value(item) for item in value)
    if value is None or isinstance(value, (str, int, float)):
        return value
    return str(value)


def _signature_bytes(value):
    return repr(_ordered_signature_value(value)).encode('utf-8', errors='backslashreplace')


def _stamp_digest(value):
    return hashlib.sha1(_signature_bytes(value)).hexdigest()[:16]


def _raw_host_stamp(board, task, *, continuations=None):
    root, segments = _raw_host_sources(board, task, discover_children=True, continuations=continuations)
    if root is not None or segments:
        return _stamp_digest((root, segments))
    return 't%s' % task.get('last_activity_at', task.get('updated_at', 0))


def raw_transcript_cache_stamp(board, task):
    """Return a cache key only when every native source has an observable version."""
    if task.get('status') not in {'completed', 'idle', 'paused', 'failed', 'stopped'}:
        return None
    root, segments = _raw_host_sources(board, task)
    if root is None or any(version is None for _, version in segments):
        return None
    task_fields = tuple(task.get(field) for field in (
        'provider', 'status', 'native_session_id', 'cwd', 'created_by_board', 'desktop_local_id', 'endpoint',
    ))
    return _stamp_digest((root, segments, task_fields, transcript_metrics_version(task)))


def _outbox_stamp(session_id, outbox_stamps, include_outbox):
    if not session_id or not include_outbox:
        return ''
    if outbox_stamps is not None:
        return followup_outbox.format_session_stamp(outbox_stamps.get(session_id))
    return followup_outbox.session_stamp(session_id)


def _session_content_stamp(board, task, *, include_outbox, continuations, outbox_stamps, team_flags,
                           team_stamp_meta=None):
    """Cheap marker of a session's conversation, including any bound CLI continuation files."""
    session_id = task.get('session_id')
    sessions = vars(board).get('sessions', {})
    lock = vars(board).get('lock') or nullcontext()
    from tatai.core import teams
    if team_flags is not None:
        team_ids, history_ids, single_targets = team_flags
        is_team = bool(session_id and session_id in team_ids)
        has_history = bool(session_id and session_id in history_ids)
        target = single_targets.get(session_id) if session_id else None
    else:
        is_team = bool(session_id and teams.is_team_session(session_id))
        has_history = bool(session_id and not is_team and teams.has_team_history(session_id))
        target = teams.resolve_single_model_target(session_id) if session_id and not is_team else None
    if is_team:
        tstamp = teams.ledger_stamp(session_id)
        meta = (teams.session_stamp_meta(session_id) if team_stamp_meta is None else team_stamp_meta.get(session_id))
        format_fields = meta if meta is not None else (True, None, None, None, None, 'lead')
        wsid = format_fields[2]
        wpart = ''
        if task.get('provider') == 'antigravity' and wsid != session_id:
            wpart = ':' + _raw_host_stamp(board, task, continuations=continuations)
        if wsid:
            if wsid == session_id:
                wtask = task
            else:
                with lock:
                    raw_wtask = sessions.get(wsid)
                    wtask = dict(raw_wtask) if isinstance(raw_wtask, dict) else raw_wtask
            if isinstance(wtask, dict):
                wpart += ':' + _raw_host_stamp(board, wtask, continuations=continuations)
        outbox_part = _outbox_stamp(session_id, outbox_stamps, include_outbox)
        format_stamp = _stamp_digest(format_fields)
        return f"{tstamp}:{format_stamp}:{task.get('status', '')}{wpart}" + (f':o{outbox_part}' if outbox_part else '')
    if target and target != session_id:
        with lock:
            raw_native = sessions.get(target)
            native_task = dict(raw_native) if isinstance(raw_native, dict) else {}
    else:
        native_task = task
    marker = _raw_host_stamp(board, native_task, continuations=continuations) if native_task else ''
    if has_history:
        marker = f'{teams.ledger_stamp(session_id)}:{marker}'
        if target and target != session_id:
            with lock:
                raw_root = sessions.get(session_id)
                root_task = dict(raw_root) if isinstance(raw_root, dict) else task
            if root_task.get('provider') == 'antigravity' and not root_task.get('is_team_root'):
                marker += ':' + _raw_host_stamp(board, root_task, continuations=continuations)
    base = '%s:%s' % (marker, native_task.get('status', ''))
    outbox_part = _outbox_stamp(target or session_id, outbox_stamps, include_outbox)
    return f'{base}:o{outbox_part}' if outbox_part else base


def content_stamp(board, task, *, include_outbox=True, continuations=None, outbox_stamps=None, team_flags=None,
                  team_stamp_meta=None, deploy_records=None, conflict_records=None, _visited=frozenset()):
    from tatai.web.handlers import worktree

    if task.get('is_repo_integrator'):
        info = task['integrator']
        with board.lock:
            children = [dict(board.sessions.get(sid) or {}, session_id=sid) for batch in info['batches']
                        if (sid := batch['run_session_id'])]
        child_stamps = [
            (_session_content_stamp(board, child, include_outbox=include_outbox, continuations=continuations,
                                    outbox_stamps=outbox_stamps, team_flags=team_flags,
                                    team_stamp_meta=team_stamp_meta),
             transcript_metrics_version(child))
            for child in children
        ]
        lease = info.get('repo_lease') or {}
        holder = lease['holder_id'] if lease and lease['expires_at'] > time.time() else None
        state = {key: value for key, value in info.items() if key != 'repo_lease'}
        return 'i' + _stamp_digest((state, holder, child_stamps))

    stamp = _session_content_stamp(
        board, task, include_outbox=include_outbox, continuations=continuations,
        outbox_stamps=outbox_stamps, team_flags=team_flags, team_stamp_meta=team_stamp_meta,
    )
    sid = task.get('session_id')
    if not sid or sid in _visited:
        return stamp
    if deploy_records is None or conflict_records is None:
        records = worktree.worktree_store(board).list_worktrees()
        if deploy_records is None:
            deploy_records = worktree.deployment_records(board, records=records)
        if conflict_records is None:
            conflict_records = worktree.conflict_records(board, records=records)
    if conflict := conflict_records.get(sid):
        meta = conflict['meta']
        auto = meta.get('auto_merge') or {}
        signature = (worktree.conflict_activity_signature(conflict), auto.get('request_id'),
                     auto.get('job_id'), auto.get('state'), auto.get('attempt'))
        stamp = f'{stamp}:c{_stamp_digest(signature)}'
    record = deploy_records.get(sid)
    if not record:
        return stamp
    children = worktree._record_children(board, record)
    with board.lock:
        child_tasks = [dict(board.sessions.get(entry['session_id']) or {}, session_id=entry['session_id'])
                       for entry in children if entry['session_id'] not in _visited]
    state = worktree._deploy_status(
        board, record['meta'].get('deploy_handoff') or {}, worktree._active_deploy_child(board, children),
    )
    child_stamps = [
        (content_stamp(board, child, include_outbox=include_outbox, continuations=continuations,
                       outbox_stamps=outbox_stamps, team_flags=team_flags, team_stamp_meta=team_stamp_meta,
                       deploy_records=deploy_records,
                       conflict_records=conflict_records, _visited=_visited | {sid}),
         transcript_metrics_version(child), child.get('current_turn_usage'), child.get('current_turn_tokens'))
        for child in child_tasks
    ]
    meta = record['meta']
    deployment = (meta.get('auto_merge'), meta.get('deploy_handoff'), meta.get('post_deploy_commit'),
                  state, children, child_stamps)
    return f'{stamp}:d{_stamp_digest(deployment)}'


def _worktree_snapshot(board, store):
    """Reuse the persisted snapshot while its generation and leases are current."""
    read_snapshot = getattr(store, 'read_snapshot', None)
    if not callable(read_snapshot):
        return None
    path = db_path(store.data_dir)
    effective_signature = getattr(db, 'effective_worktree_db_signature', None)

    def fingerprint():
        signature = (effective_signature(store.data_dir) if effective_signature
                     else wal_keeper.db_and_wal_signature(path))
        return path, store.write_revision(), signature

    key = fingerprint()
    cached = vars(board).get('_worktree_snapshot_cache')
    if cached is not None and cached[0] == key and time.time() < cached[2]:
        return cached[1]

    snapshot = read_snapshot()
    expires_at = min((lease['expires_at'] for lease in snapshot['repo_leases']), default=float('inf'))
    now = time.time()
    if expires_at <= now:
        # A lease may expire while SQLite is acquiring the read snapshot.
        snapshot = {**snapshot, 'repo_leases': [lease for lease in snapshot['repo_leases']
                                              if lease['expires_at'] > now]}
        expires_at = min((lease['expires_at'] for lease in snapshot['repo_leases']), default=float('inf'))
    if fingerprint() == key:
        board._worktree_snapshot_cache = (key, snapshot, expires_at)
    return snapshot


def worktree_view_snapshot(board, *, session_id=None):
    """Return Worktree views together with the read-only snapshot used to build them."""
    from tatai.core import worktree_integrator
    from tatai.web.handlers import worktree

    store = worktree.worktree_store(board)
    snapshot = _worktree_snapshot(board, store)
    records = store.list_worktrees() if snapshot is None else snapshot['worktrees']
    rows = None if snapshot is None else snapshot['repo_integrators']
    return (
        records,
        worktree.deployment_records(board, records=records),
        worktree_integrator.hidden_session_ids(board, rows=rows),
        worktree_integrator.integrator_session_views(board, session_id=session_id, snapshot=snapshot),
        worktree.conflict_records(board, records=records),
        snapshot,
    )


def worktree_view_inputs(board, *, session_id=None):
    """Return cached Worktree views for read-only consumers."""
    return worktree_view_snapshot(board, session_id=session_id)[:5]


def board_signature(board, *, transcript_snapshot=None):
    """Everything a watching browser should react to at once: conversations, states, waits."""
    from tatai.core import teams
    from tatai.core.session_search import is_visible_session
    from tatai.web.handlers import worktree
    continuations = cli_continuations.all_continuations()
    outbox_stamps = followup_outbox.unlanded_stamps()
    team_flags = teams.runtime_flags()
    team_stamp_meta = teams.all_session_stamp_meta()
    continuation_ids = cli_continuations.all_child_ids()
    hidden_workers = teams.all_hidden_worker_session_ids()
    _, deployments, integrator_children, integrators, conflicts = worktree_view_inputs(board)
    with board.lock:
        launches = worktree._deployment_launches_locked(board)
        custom_titles = dict(getattr(board, 'custom_titles', None) or {})
        read_markers = dict(getattr(board, 'read_markers', None) or {})
        archived_sessions = dict(getattr(board, 'archived_sessions', None) or {})
        followups = {sid: dict(state) for sid, state in (getattr(board, 'followups', None) or {}).items()
                     if isinstance(state, dict)}
        claude_stops = dict(getattr(board, 'claude_stop_requests', None) or {})
        antigravity_stops = dict(getattr(board, 'antigravity_stop_requests', None) or {})
        tasks = {sid: dict(task) for sid, task in board.sessions.items()}
        visibility = SimpleNamespace(rollout_paths=dict(getattr(board, 'rollout_paths', None) or {}))
    hidden_deploys = worktree.hidden_deploy_session_ids(
        board, records=deployments, integrator_children=integrator_children, launches=launches,
    )
    tasks.update((task['session_id'], task) for task in integrators)
    activity_views = {
        sid: worktree.apply_conflict_activity_guard(board, tasks[sid], record)
        for sid, record in conflicts.items() if sid in tasks
    }
    rows = [[
            sid,
            task.get('status'),
            task.get('endpoint'),
            activity_views.get(sid, task).get('last_activity_at'),
            task.get('subagent_activity_at'),
            task.get('active_subagents'),
            bool(activity_views.get(sid, task).get('app_unread')),
            read_markers.get(sid, 0),
            archived_sessions.get(sid),
            custom_titles.get(sid),
            followups.get(sid, {}).get('status'),
            followups.get(sid, {}).get('stopped'),
            followups.get(sid, {}).get('error'),
            followups.get(sid, {}).get('client_request_id'),
            followups.get(sid, {}).get('dismissed'),
            task.get('turn_id'),
            task.get('stop_requested'),
            claude_stops.get(sid),
            antigravity_stops.get(sid),
            transcript_metrics_version(task) if sid in hidden_deploys else None,
            task.get('total_tokens') if sid in hidden_deploys else None,
            worktree.conflict_activity_signature(conflicts.get(sid)),
        ] for sid, task in sorted(tasks.items())]
    if transcript_snapshot is not None:
        from tatai.core.board import board_archived
        from tatai.core.followup_state import single_model_task_view
        session_view = SimpleNamespace(sessions=tasks)
    for row in rows:
        sid = row[0]
        task = tasks[sid]
        visible = bool(task.get('session_id') and is_visible_session(
            visibility, task, continuation_ids, hidden_workers, hidden_deploys,
        ))
        pending = bool(task.get('status_pending'))
        followup = followups.get(sid, {})
        active = (task.get('status') in {'running', 'launching'} or pending or sid in outbox_stamps
                  or followup.get('confirmation_pending') or followup.get('status') in {
                      'starting', 'running', 'waiting_relay', 'waiting_session', 'needs_approval',
                  })
        stamp = None
        if visible or sid in hidden_deploys or active:
            stamp = content_stamp(
                board, task, continuations=continuations, outbox_stamps=outbox_stamps, team_flags=team_flags,
                team_stamp_meta=team_stamp_meta, deploy_records=deployments, conflict_records=conflicts,
            )
        row.extend((visible, pending, task.get('updated_at') if stamp is None else stamp))
        if transcript_snapshot is not None and visible:
            _, view = single_model_task_view(session_view, task, single_targets=team_flags[2])
            if record := conflicts.get(sid):
                view = worktree.apply_conflict_activity_guard(board, view, record)
            if record := deployments.get(sid):
                worktree.project_deploy_activity(board, view, record)
            transcript_snapshot[sid] = (
                view.get('status'), stamp, view.get('last_activity_at') or view.get('updated_at') or 0,
                board_archived(view, row[8]),
            )
    waits = [claude_waits(board).signature(), antigravity_waits(board).signature()]
    outbox_sig = (
        '|'.join(
            f'{sid}={cnt}:{upd:.6f}:{dig}'
            for sid, (cnt, upd, dig) in sorted(outbox_stamps.items())
        )
        if outbox_stamps else ''
    )
    agy_sig = [get_antigravity_transport_mode(), antigravity_sidecar(board).is_connected(), get_team_aiden_gemini_enabled()]
    approvals = getattr(board, 'approvals', None)
    approvals_sig = getattr(approvals, '_seq', 0) if isinstance(approvals, ApprovalStore) else 0
    perms = getattr(board, 'permissions', None)
    perms_sig = getattr(perms, 'revision', 0) if isinstance(perms, PermissionSettings) else 0
    ui_prefs = getattr(board, 'ui_preferences', None)
    ui_prefs_sig = int(ui_prefs.get('computer_order_updated_at') or 0) if isinstance(ui_prefs, dict) else 0
    digest = hashlib.sha1()
    # Repr quotes strings and escapes embedded newlines. Each update therefore
    # represents one complete row, with distinct delimiters for container types.
    for row in rows:
        digest.update(_signature_bytes(row))
        digest.update(b'\n')
    trailer = (waits, outbox_sig, agy_sig, approvals_sig, perms_sig, ui_prefs_sig)
    digest.update(_signature_bytes(trailer))
    return digest.hexdigest()[:16]


EVENT_INTERVAL = 0.5
SPOOL_REPLAY_INTERVAL = 2.0


def detect_prewarm_candidates(previous, current, initial_limit=6):
    """Choose newly completed or changed visible conversations, most recent first."""
    candidates = sorted(
        (sid for sid, state in current.items() if state[0] == 'completed' and not state[3]
         and (previous is None or previous.get(sid, ())[:2] != state[:2])),
        key=lambda sid: current[sid][2], reverse=True,
    )
    return candidates[:initial_limit] if previous is None else candidates


def watch_board_events(board, interval=EVENT_INTERVAL, rounds=None):
    """One shared poller bumps board.event_seq when anything visible changes; streams only wait on it."""
    last = None
    last_spool = 0.0
    last_wal_check = None
    previous = None
    prewarm = rounds is None or vars(board).get('enable_transcript_prewarm', False)
    if prewarm:
        from tatai.core.transcripts import queue_transcript_prewarm
    while rounds is None or rounds > 0:
        now_mono = time.monotonic()
        if last_spool == 0.0 or (now_mono - last_spool) >= SPOOL_REPLAY_INTERVAL:
            last_spool = now_mono
            try:
                replay_pending_spool(board)
            except Exception:
                pass
        for method in ('flush_deferred_unarchives', 'flush_deferred_created_thread_settlements'):
            flush = getattr(board, method, None)
            if flush is not None:
                try:
                    flush()
                except (sqlite3.Error, OSError):
                    pass
        if last_wal_check is None or now_mono - last_wal_check >= SPOOL_REPLAY_INTERVAL:
            last_wal_check = now_mono
            store = getattr(board, 'worktree_store', None)
            if store is not None:
                try:
                    wal_keeper.maybe_truncate_wal(db_path(store.data_dir))
                except Exception:
                    pass
        try:
            snapshot = {} if prewarm else None
            signature = board_signature(board, transcript_snapshot=snapshot)
            if prewarm:
                for sid in detect_prewarm_candidates(previous, snapshot):
                    queue_transcript_prewarm(board, sid)
                previous = snapshot
        except Exception:
            signature = last
        if signature != last:
            with board.events:
                board.event_seq += 1
                board.events.notify_all()
            last = signature
        if rounds is not None:
            rounds -= 1
            if rounds == 0:
                break
        time.sleep(interval)
