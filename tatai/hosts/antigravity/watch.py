"""Antigravity background session sync: discover human conversations, reconcile running/idle
state and return session IDs whose queued follow-ups are ready to dispatch.

This module stays strictly inside the host layer (backend-split-plan.md 3.1, C1):
it never imports cross-host dispatchers such as `tatai.core.dispatch`; instead
`tatai.core.watchers` calls it and launches `dispatch_ready_cli_followups` when
`dispatch_queued` is non-empty.
"""
from itertools import islice
from pathlib import Path
import threading
import time

import antigravity_sessions
import cli_continuations
from confirmation_gate import finish_board_restatement, pending_board_request
import observed_sessions
import session_hosts

from tatai.core import hook_protocol, schedule_store
from tatai.core.followup_state import pending_cli_followups
from tatai.core.observed import persist_observed
from tatai.hosts.antigravity.app import (
    _bind_antigravity_app_launch,
    hide_background_conversation,
    is_archive_auth_blocked,
    prune_phantom_antigravity_launches,
    schedule_hide_background_conversation,
)
from tatai.hosts.antigravity.state import (
    _latest_antigravity_assistant_text,
    active_antigravity_desktop_takeover,
    antigravity_launches,
    antigravity_sidecar,
    antigravity_stops,
    antigravity_waits,
)
from tatai.hosts.origins import apply_session_origin


COMPLETION_GRACE_SECONDS = 20
MID_TURN_IDLE_GRACE_SECONDS = 8.0
SIDECAR_UNREPLIED_STALL_SECONDS = 600.0
SIDECAR_UNREPLIED_IDLE_POLLS = 3
_DIRECT_ARCHIVE_THRESHOLD = 3
BACKFILL_ARCHIVE_INTERVAL = 0.05
BACKFILL_RETRY_INTERVAL = 60.0
_BACKFILL_MAX_PENDING = 256
_BACKFILL_MAX_RETRIES = 5
_COMPLETION_EVENTS = frozenset({
    'Stop', 'team_turn_done', 'browser_followup', 'host_idle_verified', 'board_stopped', 'stopped_by_board',
})


def _worktree_deploy_inputs(board, snapshot, worktree_integrator):
    from tatai.core import events

    cached = vars(board).get('_agy_worktree_deploy_inputs')
    if cached is None or cached[0] is not snapshot:
        rows = snapshot['repo_integrators']
        deployments, _ = events._worktree_record_maps(board, snapshot)
        cached = (snapshot, worktree_integrator.settled_deploy_children(board, rows=rows),
                  worktree_integrator.hidden_session_ids(board, rows=rows), deployments)
        board._agy_worktree_deploy_inputs = cached
    return cached[1:]


def _is_native_active_on_board(board, native_id):
    """True when `native_id` currently has an active turn, launch, hook, or question on `board`."""
    if not isinstance(native_id, str) or not native_id:
        return False
    norm = native_id.strip().lower()
    if not norm:
        return False
    try:
        from tatai.core import final_gate
        if final_gate.is_app_gate_conversation(norm):
            return True
    except Exception:
        pass
    sid = session_hosts.canonical('antigravity', norm)
    with board.lock:
        sessions = getattr(board, 'sessions', None) or {}
        followups = getattr(board, 'followups', None) or {}
        waits = antigravity_waits(board)
        for cand_sid in (sid, f'antigravity:{norm}', norm):
            row = sessions.get(cand_sid)
            if isinstance(row, dict):
                if row.get('status_pending') or row.get('desktop_awaiting_question'):
                    return True
                if row.get('status') in {'running', 'launching'} and row.get('worker_status') != 'completed':
                    return True
            fstate = followups.get(cand_sid)
            if isinstance(fstate, dict) and fstate.get('status') in {'starting', 'running', 'waiting_relay'}:
                return True
            if waits.pending(cand_sid, 'question') or waits.pending(cand_sid, 'permission'):
                return True
            if active_antigravity_desktop_takeover(board, cand_sid):
                return True
        for info in antigravity_launches(board).values():
            if not isinstance(info, dict):
                continue
            if info.get('session_id') and info.get('bound_authoritative'):
                continue
            l_nid = str(info.get('native_session_id') or '').strip().lower()
            l_sid = str(info.get('session_id') or '')
            if l_nid == norm or l_sid in {sid, f'antigravity:{norm}', norm}:
                return True
    return False


def _archive_backfill_state(board):
    state = getattr(board, '_agy_archive_backfill', None)
    if not isinstance(state, dict):
        state = {
            'lock': threading.Lock(),
            'queue': [],
            'queued': set(),
            'worker': None,
            'retry': {},
            'retry_counts': {},
            'last_retry_at': time.monotonic(),
        }
        board._agy_archive_backfill = state
    else:
        state.setdefault('retry_counts', {})
    return state


def _run_archive_backfill(board, state):
    while True:
        with state['lock']:
            if not state['queue']:
                state['worker'] = None
                return
            native_id, gemini_home, force = state['queue'].pop(0)
        if _is_native_active_on_board(board, native_id):
            with state['lock']:
                state['queued'].discard(native_id)
                if native_id not in state['retry'] and len(state['retry']) >= _BACKFILL_MAX_PENDING:
                    evicted = next(iter(state['retry']))
                    state['retry'].pop(evicted, None)
                    state['retry_counts'].pop(evicted, None)
                state['retry'][native_id] = (gemini_home, force)
                state['last_retry_at'] = time.monotonic()
                has_more = bool(state['queue'])
            if has_more and BACKFILL_ARCHIVE_INTERVAL > 0:
                time.sleep(BACKFILL_ARCHIVE_INTERVAL)
            continue
        ok = False
        try:
            ok = bool(hide_background_conversation(native_id, gemini_home=gemini_home, force=force))
        except Exception:
            ok = False
        auth_blocked = (not ok) and is_archive_auth_blocked(gemini_home=gemini_home)
        with state['lock']:
            state['queued'].discard(native_id)
            if ok:
                state['retry'].pop(native_id, None)
                state['retry_counts'].pop(native_id, None)
            else:
                if auth_blocked:
                    if native_id not in state['retry'] and len(state['retry']) >= _BACKFILL_MAX_PENDING:
                        evicted = next(iter(state['retry']))
                        state['retry'].pop(evicted, None)
                        state['retry_counts'].pop(evicted, None)
                    state['retry'][native_id] = (gemini_home, force)
                    state['last_retry_at'] = time.monotonic()
                    while state['queue']:
                        rem_id, rem_ghome, rem_force = state['queue'].pop(0)
                        state['queued'].discard(rem_id)
                        if rem_id not in state['retry'] and len(state['retry']) >= _BACKFILL_MAX_PENDING:
                            evicted = next(iter(state['retry']))
                            state['retry'].pop(evicted, None)
                            state['retry_counts'].pop(evicted, None)
                        state['retry'][rem_id] = (rem_ghome, rem_force)
                    state['worker'] = None
                    return
                attempts = int(state['retry_counts'].get(native_id) or 0) + 1
                if attempts >= _BACKFILL_MAX_RETRIES:
                    state['retry'].pop(native_id, None)
                    state['retry_counts'].pop(native_id, None)
                else:
                    if native_id not in state['retry'] and len(state['retry']) >= _BACKFILL_MAX_PENDING:
                        evicted = next(iter(state['retry']))
                        state['retry'].pop(evicted, None)
                        state['retry_counts'].pop(evicted, None)
                    state['retry'][native_id] = (gemini_home, force)
                    state['retry_counts'][native_id] = attempts
                    state['last_retry_at'] = time.monotonic()
            has_more = bool(state['queue'])
        if has_more and BACKFILL_ARCHIVE_INTERVAL > 0:
            time.sleep(BACKFILL_ARCHIVE_INTERVAL)


def _enqueue_archive_backfill(board, items, *, gemini_home=None):
    state = _archive_backfill_state(board)
    with state['lock']:
        for native_id, force in items:
            if not native_id or native_id in state['queued']:
                continue
            state['queued'].add(native_id)
            state['queue'].append((native_id, gemini_home, force))
        if not state['queue']:
            return
        worker = state['worker']
        if worker is not None and worker.is_alive():
            return
        worker = threading.Thread(
            target=_run_archive_backfill,
            args=(board, state),
            name='agy-archive-backfill',
            daemon=True,
        )
        state['worker'] = worker
    try:
        worker.start()
    except RuntimeError:
        with state['lock']:
            if state['worker'] is worker:
                state['worker'] = None


def _dispatch_archive_candidates(board, candidates, *, gemini_home=None):
    merged = {}
    for native_id, force in candidates:
        if not native_id:
            continue
        merged[native_id] = bool(merged.get(native_id) or force)
    if not merged:
        return
    items = list(merged.items())
    if len(items) <= _DIRECT_ARCHIVE_THRESHOLD:
        for native_id, force in items:
            schedule_hide_background_conversation(native_id, gemini_home=gemini_home, force=force)
        return
    _enqueue_archive_backfill(board, items, gemini_home=gemini_home)


def _maybe_retry_archive_backfill(board):
    state = getattr(board, '_agy_archive_backfill', None)
    if not isinstance(state, dict):
        return
    now = time.monotonic()
    to_retry = []
    with state['lock']:
        if not state['retry'] or state['queue']:
            return
        worker = state['worker']
        if worker is not None and worker.is_alive():
            return
        if now - state['last_retry_at'] < BACKFILL_RETRY_INTERVAL:
            return
        retry_homes = {g_home for _, (g_home, _force) in state['retry'].items()}
        if retry_homes and all(is_archive_auth_blocked(gemini_home=gh) for gh in retry_homes):
            state['last_retry_at'] = now
            return
        state['last_retry_at'] = now
        for native_id, (g_home, force) in list(state['retry'].items()):
            if native_id in state['queued']:
                continue
            state['queued'].add(native_id)
            state['queue'].append((native_id, g_home, force))
            to_retry.append(native_id)
        if not to_retry:
            return
        worker = threading.Thread(
            target=_run_archive_backfill,
            args=(board, state),
            name='agy-archive-backfill',
            daemon=True,
        )
        state['worker'] = worker
    try:
        worker.start()
    except RuntimeError:
        with state['lock']:
            if state['worker'] is worker:
                state['worker'] = None


def _should_archive_completed_deploy(
    board, sid, item, current, fstate, waits, precomputed_pq,
    settled_deploy_sids, all_integrator_children,
):
    if item.get('archived') or item.get('running'):
        return False
    if not isinstance(current, dict) or current.get('is_team_root'):
        return False
    is_integrator_settled = sid in settled_deploy_sids
    is_legacy_deploy = bool(current.get('worktree_deploy_source')) and sid not in all_integrator_children
    if not (is_integrator_settled or is_legacy_deploy):
        return False
    if current.get('status') != 'completed' or current.get('status_pending'):
        return False
    if isinstance(fstate, dict) and fstate.get('status') in {'starting', 'running', 'waiting_relay'}:
        return False
    if is_legacy_deploy and (
        current.get('error') or current.get('error_detail')
        or (isinstance(fstate, dict) and fstate.get('error'))
    ):
        return False
    if (current.get('desktop_awaiting_question')
            or precomputed_pq.get(sid)
            or waits.pending(sid, 'question')
            or waits.pending(sid, 'permission')
            or active_antigravity_desktop_takeover(board, sid)):
        return False
    return True


def _idle_streaks(board):
    streaks = getattr(board, '_agy_idle_streaks', None)
    if not isinstance(streaks, dict):
        streaks = {}
        board._agy_idle_streaks = streaks
    return streaks


def _sync_subagent_fields(target, item):
    """Sync subagent_activity_at and active_subagents onto an observed session dict.

    Advances `last_activity_at` ONLY while `target['status'] == 'running'` so completed
    sessions never disturb read/unread markers. Returns True if any field changed.
    """
    changed = False
    sub_act = item.get('subagent_activity_at') or 0.0
    if sub_act > (target.get('subagent_activity_at') or 0.0):
        target['subagent_activity_at'] = sub_act
        changed = True
    if target.get('status') == 'running':
        effective_sub = target.get('subagent_activity_at') or 0.0
        if (not target.get('_active_background_turn_kind')
                and effective_sub > (target.get('last_activity_at') or 0.0)):
            target['last_activity_at'] = effective_sub
            changed = True
        incoming = [dict(s) for s in (item.get('active_subagents') or []) if isinstance(s, dict)]
        existing_by_id = {
            s.get('id'): s for s in (target.get('active_subagents') or [])
            if isinstance(s, dict) and s.get('id')
        }
        now_ts = time.time()
        merged = []
        for sub in incoming:
            prev = existing_by_id.get(sub.get('id'))
            if (prev is not None
                    and float(prev.get('updated_at') or 0) > float(sub.get('updated_at') or 0) + 0.5
                    and (now_ts - float(prev.get('updated_at') or 0)) <= 15.0):
                merged.append(dict(prev))
            else:
                merged.append(sub)
        merged.sort(key=lambda s: (float(s.get('updated_at') or 0.0), s.get('name') or ''), reverse=True)
        merged = merged[:6]
        if merged:
            if target.get('active_subagents') != merged:
                target['active_subagents'] = merged
                changed = True
        elif 'active_subagents' in target:
            target.pop('active_subagents', None)
            changed = True
    else:
        if 'active_subagents' in target:
            target.pop('active_subagents', None)
            changed = True
    return changed


def _notify_events(board):
    events = getattr(board, 'events', None)
    if events is not None:
        with events:
            board.event_seq = getattr(board, 'event_seq', 0) + 1
            events.notify_all()


def _collect_active_and_unread_natives_locked(board, active_native_ids, unread_native_ids):
    """Collect active native IDs. Plain session maps may supply bounded annotation hints."""
    def add_sid(sid, target):
        row = board.sessions.get(sid)
        if isinstance(row, dict):
            nid = row.get('native_session_id')
            if isinstance(nid, str) and nid:
                target.add(nid.lower())
                return
        if isinstance(sid, str) and sid.startswith('antigravity:'):
            tail = sid.split(':', 1)[1]
            if tail:
                target.add(tail.lower())

    active_fn = getattr(board, 'active_session_ids', None)
    if callable(active_fn):
        try:
            active_sids = active_fn(provider='antigravity', include_pending=True)
        except TypeError:
            active_sids = active_fn(provider='antigravity')
            pending_fn = getattr(board, 'pending_session_ids', None)
            if callable(pending_fn):
                for sid in pending_fn(provider='antigravity') or ():
                    add_sid(sid, active_native_ids)
    else:
        active_sids = (sid for sid, row in board.sessions.items() if isinstance(row, dict)
                       and row.get('provider') == 'antigravity'
                       and (row.get('status') in {'running', 'launching'} or row.get('status_pending')))
    for sid in active_sids or ():
        add_sid(sid, active_native_ids)

    for sid, state in (getattr(board, 'followups', None) or {}).items():
        if not isinstance(state, dict) or state.get('status') not in {'starting', 'running', 'waiting_relay'}:
            continue
        row = board.sessions.get(sid)
        if (isinstance(row, dict) and row.get('provider') == 'antigravity') or (
            row is None and isinstance(sid, str) and sid.startswith('antigravity:')
        ):
            add_sid(sid, active_native_ids)

    if not callable(getattr(board.sessions, 'unread_session_ids', None)):
        # Older callers have no tracked session map. Keep their small priority hint;
        # the discovery index's annotation rotation handles all remaining files.
        unread_fn = getattr(board, 'unread_session_ids', None)
        markers = getattr(board, 'read_markers', None) or {}
        if callable(unread_fn):
            unread_sids = islice(unread_fn(provider='antigravity') or (), antigravity_sessions._UNREAD_ANN_SHARD_SIZE)
        else:
            unread_sids = (sid for sid, row in board.sessions.items() if isinstance(row, dict)
                           and row.get('provider') == 'antigravity')
        for sid in unread_sids:
            row = board.sessions.get(sid)
            if not isinstance(row, dict):
                continue
            activity = row.get('last_activity_at') or row.get('updated_at') or 0
            unread = row.get('app_unread')
            if unread is None:
                unread = row.get('unread')
            if row.get('_conflict_alert_unread') or (unread is True and activity > (markers.get(sid, 0) or 0)):
                add_sid(sid, unread_native_ids)
                if len(unread_native_ids) >= antigravity_sessions._UNREAD_ANN_SHARD_SIZE // 2:
                    break

    for info in antigravity_launches(board).values():
        if not isinstance(info, dict):
            continue
        nid = info.get('native_session_id')
        if isinstance(nid, str) and nid:
            active_native_ids.add(nid.lower())
        lsid = info.get('session_id')
        if isinstance(lsid, str) and lsid:
            add_sid(lsid, active_native_ids)
    for sid in antigravity_stops(board):
        add_sid(sid, active_native_ids)


def finish_background_activity(task, *, silent, seen_at=0):
    for field, snapshot in (('last_activity_at', '_bg_prev_activity_at'), ('app_unread', '_bg_prev_app_unread')):
        if snapshot in task:
            previous = task.pop(snapshot)
            if silent:
                if previous is None:
                    task.pop(field, None)
                elif field == 'app_unread' and seen_at and seen_at >= (task.get('last_activity_at') or 0):
                    task[field] = False
                else:
                    task[field] = previous
    task.pop('_active_background_turn_kind', None)


def sync_antigravity_sessions(board, gemini_home=None):
    """Discover existing and active Antigravity human conversations and sync summary metadata.

    Returns `(changed, dispatch_queued)` where `dispatch_queued` is the list of
    session IDs that just settled to idle while having a queued board follow-up.
    """
    from tatai.core.board import remove_session_row
    use_delta = (
        antigravity_sessions.discover_sessions is getattr(antigravity_sessions, '_ORIG_DISCOVER_SESSIONS', None)
        and antigravity_sessions._scan_desktop_summaries_with_health is getattr(antigravity_sessions, '_ORIG_SCAN_SUMMARIES', None)
    )
    home_key = antigravity_sessions._resolve_gemini_home_key(gemini_home)[0]
    synced_homes = getattr(board, '_agy_synced_homes', None)
    if not isinstance(synced_homes, set):
        synced_homes = set()
        setattr(board, '_agy_synced_homes', synced_homes)
    needs_hydrate = home_key not in synced_homes

    active_native_ids = set()
    unread_native_ids = set()
    has_pending_app_launches = False
    with board.lock:
        if use_delta:
            _collect_active_and_unread_natives_locked(board, active_native_ids, unread_native_ids)
        launches = antigravity_launches(board)
        has_pending_app_launches = any(
            isinstance(info, dict)
            and info.get('transport') == 'app_sidecar'
            and (not info.get('session_id') or not info.get('bound_authoritative'))
            for info in launches.values()
        )
        tracked_phantoms = getattr(board, '_agy_phantom_launch_sids', None)
        if isinstance(tracked_phantoms, set):
            for info in launches.values():
                if not isinstance(info, dict):
                    continue
                lsid = info.get('session_id')
                if isinstance(lsid, str) and lsid in board.sessions:
                    lrow = board.sessions[lsid]
                    if isinstance(lrow, dict) and lrow.get('launch_id') and not lrow.get('last_event') and not lrow.get('is_team_root'):
                        tracked_phantoms.add(lsid)

    if use_delta:
        delta = antigravity_sessions.discover_sessions_delta(
            gemini_home=gemini_home,
            active_native_ids=active_native_ids,
            unread_native_ids=unread_native_ids,
            hydrate_all=needs_hydrate,
        )
        sessions = delta.items
        subagent_natives = delta.new_subagents
        promoted_natives = delta.promoted_subagents
        is_full = delta.full
        discovered_native_ids = delta.all_native_ids
    else:
        sessions, subagent_natives = antigravity_sessions.discover_sessions(gemini_home=gemini_home)
        is_full = True
        promoted_natives = ()
        discovered_native_ids = frozenset(
            str(item.get('native_session_id') or '').lower()
            for item in sessions
            if item.get('native_session_id')
        )

    archive_candidates = [
        (bg_native, False)
        for bg_native in antigravity_sessions.drain_unarchived_background_ids()
    ]

    changed = False
    now = time.time()
    if subagent_natives or promoted_natives:
        sub_sids = [session_hosts.canonical('antigravity', native) for native in subagent_natives]
        promoted_sids = [session_hosts.canonical('antigravity', native) for native in promoted_natives]
        with board.lock:
            discovery_exclusions = vars(board).setdefault('_agy_discovery_exclusions', set())
            for sid in promoted_sids:
                if sid in discovery_exclusions:
                    discovery_exclusions.discard(sid)
                    board.excluded_sessions.discard(sid)
            for sub_sid in sub_sids:
                if sub_sid not in board.excluded_sessions:
                    board.excluded_sessions.add(sub_sid)
                    discovery_exclusions.add(sub_sid)
                if remove_session_row(board.sessions, sub_sid, reason='antigravity_subagent_watch', source='antigravity.watch.sync_antigravity_sessions', excluded=True) is not None:
                    board.followups.pop(sub_sid, None)
                    changed = True

    sidecar_idle_completions = []
    sidecar_idle_timeouts = []
    dispatch_queued = []

    if sessions:
        from tatai.core import events, teams, worktree_integrator
        settled_deploy_sids = set()
        all_integrator_children = set()
        deploy_records = None
        try:
            store = worktree_integrator._store(board)
            snapshot = events._worktree_snapshot(board, store)
            if snapshot is None:
                integrator_rows = store.list_repo_integrators()
                settled_deploy_sids = worktree_integrator.settled_deploy_children(board, rows=integrator_rows)
                all_integrator_children = worktree_integrator.hidden_session_ids(board, rows=integrator_rows)
            else:
                settled_deploy_sids, all_integrator_children, deploy_records = _worktree_deploy_inputs(
                    board, snapshot, worktree_integrator,
                )
        except Exception:
            pass
        child_ids = cli_continuations.all_child_ids()
        sidecar = antigravity_sidecar(board)
        registered = []
        for item in sessions:
            native_id = item['native_session_id']
            sid = session_hosts.register('antigravity', native_id, item.get('cwd'))
            registered.append((item, native_id, sid))

        # Snapshot per-session flags once under board.lock before performing any file I/O.
        pre_snap = {}
        inflight = hook_protocol.in_flight_question_registry(board)
        with board.lock:
            waits = antigravity_waits(board)
            for _item, _native_id, sid in registered:
                cur = board.sessions.get(sid)
                fstate = board.followups.get(sid) or {}
                pre_snap[sid] = (
                    cur is None,
                    cur.get('status') if isinstance(cur, dict) else None,
                    bool(cur.get('launch_id')) if isinstance(cur, dict) else False,
                    cur.get('answered_desktop_question_step') if isinstance(cur, dict) else None,
                    bool(waits.pending(sid, 'question')),
                    dict(fstate),
                    board.antigravity_transcripts.get(sid),
                )

        # Pre-compute all transcript I/O strictly OUTSIDE board.lock.
        precomputed_meta = {}
        precomputed_pq = {}
        precomputed_tail_final = {}
        for item, native_id, sid in registered:
            tpath = item.get('transcript_path')
            cur_is_none, cur_status, has_launch_id, answered_step, active_hook, fstate, existing_tpath = pre_snap[sid]
            archive_worker_launch = False
            if has_pending_app_launches and tpath and (cur_is_none or not has_launch_id):
                req_id = antigravity_sessions.first_board_request_id(tpath)
                matched_launch = sidecar.lookup_launch_request(req_id) if req_id else None
                if matched_launch:
                    bound = _bind_antigravity_app_launch(board, matched_launch, native_id, authoritative=True)
                    if bound:
                        changed = True
                        with board.lock:
                            launch_meta = dict(antigravity_launches(board).get(matched_launch) or {})
                        if launch_meta.get('is_team_worker'):
                            l_root = launch_meta.get('team_root_session_id')
                            if l_root and l_root != sid:
                                teams.record_worker_history(
                                    l_root,
                                    sid,
                                    role_id=launch_meta.get('team_role_id'),
                                    provider='antigravity',
                                    native_session_id=native_id,
                                )
                            archive_worker_launch = True
            root_sid = cli_continuations.root_for_child(sid, 'antigravity') if sid in child_ids else None
            team_root = teams.root_for_worker_session(sid)
            if not team_root and not teams.has_team_history(sid) and tpath:
                checked = getattr(board, '_checked_team_worker_recovery', None)
                if checked is None:
                    checked = set()
                    setattr(board, '_checked_team_worker_recovery', checked)
                if sid not in checked:
                    checked.add(sid)
                    team_root = teams.recover_worker_from_transcript_file(
                        sid, 'antigravity', tpath, native_session_id=native_id,
                    )
            is_team_worker = bool(team_root and team_root != sid)
            precomputed_meta[sid] = (root_sid, is_team_worker)

            is_sidecar_f = fstate.get('transport') == 'app_sidecar'
            sidecar_starting = is_sidecar_f and fstate.get('status') in {'starting', 'waiting_relay'}
            sidecar_running = is_sidecar_f and fstate.get('status') == 'running'
            active_cli_bridge = (not is_sidecar_f) and fstate.get('status') in {'starting', 'running'}
            active_bridge = active_cli_bridge or sidecar_starting

            if tpath:
                needs_pq = (
                    (cur_is_none and (item.get('running') or active_hook or active_bridge or sidecar_running) and not active_hook)
                    or ((cur_status == 'running' or item.get('running') or active_cli_bridge) and not active_hook and not active_cli_bridge)
                    or (answered_step is not None)
                )
                if needs_pq and inflight.get(sid) is None:
                    precomputed_pq[sid] = antigravity_sessions.pending_desktop_question(tpath)
            worker_active = bool(
                item.get('running')
                or item.get('status_unknown')
                or item.get('tail_awaiting_reply')
                or item.get('idle') is False
                or active_hook
                or active_bridge
                or sidecar_running
            )
            if (is_team_worker or archive_worker_launch) and not item.get('archived') and not worker_active:
                with board.lock:
                    current = board.sessions.get(sid) or {}
                    waits_now = antigravity_waits(board)
                    row_active = (
                        current.get('status_pending')
                        or (current.get('status') in {'running', 'launching'}
                            and current.get('worker_status') != 'completed')
                    )
                    if (not row_active
                            and not current.get('desktop_awaiting_question')
                            and not precomputed_pq.get(sid)
                            and not waits_now.pending(sid, 'question')
                            and not waits_now.pending(sid, 'permission')
                            and inflight.get(sid) is None
                            and not active_antigravity_desktop_takeover(board, sid)):
                        archive_candidates.append((native_id, True))
            if cur_status == 'completed' and (item.get('running') or active_cli_bridge) and 'tail_is_final_answer' not in item:
                tail_path = tpath or existing_tpath
                precomputed_tail_final[sid] = (
                    antigravity_sessions._transcript_tail_is_final_answer(tail_path)
                    if tail_path else False
                )

        from tatai.web.handlers import worktree
        active_watch_armed = schedule_store.active_watch_armed_times()
        try:
            if deploy_records is None:
                deploy_records = worktree.deployment_records(board)
            deploy_waiting_sids = {
                dsid for dsid, record in deploy_records.items()
                if worktree.handoff_completion_suppressed(board, dsid, record=record)
            }
        except Exception:
            deploy_waiting_sids = set()
        for item, native_id, sid in registered:
            if item.get('idle') and not (pre_snap[sid][5] or {}).get('team_turn'):
                worktree.settle_background_periodic_watch(
                    board, sid, has_error=sid in antigravity_stops(board),
                )
        with board.lock:
            tracked_phantoms = getattr(board, '_agy_phantom_launch_sids', None)
            for item, native_id, sid in registered:
                cwd = item.get('cwd')
                root_sid, is_team_worker = precomputed_meta[sid]
                if sid in board.excluded_sessions:
                    continue
                existing_row = board.sessions.get(sid)
                if is_team_worker:
                    if item.get('transcript_path'):
                        board.antigravity_transcripts[sid] = Path(item['transcript_path'])
                    if existing_row is None:
                        continue
                    if not existing_row.get('is_team_worker'):
                        existing_row['is_team_worker'] = True
                        changed = True
                elif existing_row is not None and existing_row.get('is_team_worker'):
                    if existing_row.get('worktree_deploy_source') or sid in all_integrator_children:
                        existing_row.pop('is_team_worker', None)
                        changed = True
                if observed_sessions.is_ignored_background_session(
                    existing_row,
                    title=item.get('title'),
                    extra_titles=(item.get('summary_title'),),
                ):
                    board.excluded_sessions.add(sid)
                    if remove_session_row(board.sessions, sid, reason='ignored_background_session', source='antigravity.watch.sync_antigravity_sessions', excluded=True) is not None:
                        board.followups.pop(sid, None)
                        changed = True
                    bg_active = bool(
                        item.get('running')
                        or item.get('status_unknown')
                        or item.get('tail_awaiting_reply')
                        or item.get('idle') is False
                    )
                    if not bg_active:
                        archive_candidates.append((native_id, False))
                    continue
                activity_at = item.get('activity_at', item.get('updated_at'))
                if item.get('transcript_path'):
                    board.antigravity_transcripts[sid] = Path(item['transcript_path'])
                if root_sid:
                    if remove_session_row(board.sessions, sid, reason='merged_cli_child', source='antigravity.watch.sync_antigravity_sessions') is not None:
                        board.followups.pop(sid, None)
                        changed = True
                    root_task = board.sessions.get(root_sid)
                    if root_task:
                        for key in antigravity_sessions.CONTEXT_SESSION_FIELDS:
                            if key in item and root_task.get(key) != item[key]:
                                root_task[key] = item[key]
                                changed = True
                        if isinstance(item.get('last_turn_tokens'), int) and root_task.get('last_turn_tokens') != item['last_turn_tokens']:
                            root_task['last_turn_tokens'] = item['last_turn_tokens']
                            changed = True
                        if isinstance(item.get('last_turn_usage'), dict) and root_task.get('last_turn_usage') != item['last_turn_usage']:
                            root_task['last_turn_usage'] = dict(item['last_turn_usage'])
                            changed = True
                        if isinstance(item.get('last_turn_duration_ms'), int) and root_task.get('status') != 'running' and root_task.get('last_turn_duration_ms') is None:
                            root_task['last_turn_duration_ms'] = item['last_turn_duration_ms']
                            changed = True
                        if root_task.get('status') == 'running':
                            if isinstance(item.get('last_turn_tokens'), int) and root_task.get('current_turn_tokens') != item['last_turn_tokens']:
                                root_task['current_turn_tokens'] = item['last_turn_tokens']
                                changed = True
                            if isinstance(item.get('last_turn_usage'), dict) and root_task.get('current_turn_usage') != item['last_turn_usage']:
                                root_task['current_turn_usage'] = dict(item['last_turn_usage'])
                                changed = True
                            if isinstance(item.get('turn_started_at'), (int, float)) and not root_task.get('turn_started_at'):
                                root_task['turn_started_at'] = item['turn_started_at']
                                changed = True
                        else:
                            root_task.pop('current_turn_tokens', None)
                            root_task.pop('current_turn_usage', None)
                        if (activity_at and activity_at > (root_task.get('last_activity_at') or 0)
                                and not worktree.is_background_turn_trigger(
                                    followup=board.followups.get(root_sid), task=root_task)):
                            root_task['last_activity_at'] = activity_at
                            root_task['updated_at'] = max(root_task.get('updated_at', 0), item['updated_at'])
                            changed = True
                        if root_task.get('status') == 'running' and _sync_subagent_fields(root_task, item):
                            changed = True
                    continue
                waits = antigravity_waits(board)
                question_in_flight = inflight.get(sid) is not None
                active_hook = question_in_flight or bool(waits.pending(sid, 'question'))
                fstate = board.followups.get(sid) or {}
                is_sidecar_f = fstate.get('transport') == 'app_sidecar'
                sidecar_starting = is_sidecar_f and fstate.get('status') in {'starting', 'waiting_relay'}
                sidecar_running = is_sidecar_f and fstate.get('status') == 'running'
                active_cli_bridge = (not is_sidecar_f) and fstate.get('status') in {'starting', 'running'}
                active_bridge = active_cli_bridge or sidecar_starting
                current = board.sessions.get(sid)
                if current is None:
                    created_at = item.get('created_at') or item.get('updated_at') or now
                    updated_at = item.get('updated_at') or created_at
                    row = {
                        'session_id': sid,
                        'provider': 'antigravity',
                        'native_session_id': native_id,
                        'title': item['title'],
                        'cwd': cwd,
                        'project_name': Path(cwd).name if cwd else '本地任务',
                        'created_at': created_at,
                        'updated_at': updated_at,
                        'last_activity_at': activity_at or updated_at,
                        'status': 'running' if (item.get('running') or active_hook or active_bridge or sidecar_running) else 'completed',
                        'status_pending': False,
                        'observed_by_board': True,
                        'app_unread': False,
                        **{key: item[key] for key in antigravity_sessions.CONTEXT_SESSION_FIELDS if key in item},
                    }
                    if item.get('prompt_at'):
                        row['prompt_at'] = item['prompt_at']
                    if isinstance(item.get('last_turn_tokens'), int):
                        row['last_turn_tokens'] = item['last_turn_tokens']
                    if isinstance(item.get('last_turn_usage'), dict):
                        row['last_turn_usage'] = dict(item['last_turn_usage'])
                    if isinstance(item.get('last_turn_duration_ms'), int):
                        row['last_turn_duration_ms'] = item['last_turn_duration_ms']
                    if row['status'] == 'running':
                        if isinstance(item.get('turn_started_at'), (int, float)):
                            row['turn_started_at'] = item['turn_started_at']
                        elif item.get('prompt_at'):
                            row['turn_started_at'] = item['prompt_at']
                        if isinstance(item.get('last_turn_tokens'), int):
                            row['current_turn_tokens'] = item['last_turn_tokens']
                        if isinstance(item.get('last_turn_usage'), dict):
                            row['current_turn_usage'] = dict(item['last_turn_usage'])
                    else:
                        row['completed_at'] = updated_at
                    if item.get('transcript_path') and row['status'] == 'running' and not active_hook:
                        if precomputed_pq.get(sid):
                            row['desktop_awaiting_question'] = True
                    apply_session_origin(row, transcript_path=item.get('transcript_path'), app_dir=item.get('app_dir'))
                    _sync_subagent_fields(row, item)
                    board.sessions[sid] = row
                    if isinstance(tracked_phantoms, set) and row.get('launch_id') and not row.get('last_event') and not row.get('is_team_root'):
                        tracked_phantoms.add(sid)
                    changed = True
                    continue
                if apply_session_origin(current, transcript_path=item.get('transcript_path'), app_dir=item.get('app_dir')):
                    changed = True
                summary_title = item.get('annotation_title') or item.get('summary_title')
                if not summary_title and current.get('title') == 'Antigravity 任务':
                    summary_title = item.get('title')
                if summary_title and current.get('title') != summary_title:
                    current['title'] = summary_title
                    changed = True
                if cwd and current.get('cwd') != cwd:
                    current['cwd'] = cwd
                    current['project_name'] = Path(cwd).name
                    changed = True
                for key in antigravity_sessions.CONTEXT_SESSION_FIELDS:
                    if key in item and current.get(key) != item[key]:
                        current[key] = item[key]
                        changed = True
                tokens_changed = False
                if isinstance(item.get('last_turn_tokens'), int) and current.get('last_turn_tokens') != item['last_turn_tokens']:
                    current['last_turn_tokens'] = item['last_turn_tokens']
                    tokens_changed = True
                    changed = True
                if isinstance(item.get('last_turn_usage'), dict) and current.get('last_turn_usage') != item['last_turn_usage']:
                    current['last_turn_usage'] = dict(item['last_turn_usage'])
                    changed = True
                if isinstance(item.get('last_turn_duration_ms'), int) and (
                    current.get('last_turn_duration_ms') is None
                    or (tokens_changed and current.get('status') != 'running')
                ):
                    current['last_turn_duration_ms'] = item['last_turn_duration_ms']
                    changed = True
                can_resume = False
                if current.get('status') == 'completed' and (item.get('running') or active_cli_bridge):
                    completed_at = current.get('completed_at') or current.get('updated_at') or 0
                    current.setdefault('completed_at', completed_at)
                    recent_stop = (current.get('last_event') in _COMPLETION_EVENTS
                                   and now - completed_at < COMPLETION_GRACE_SECONDS)
                    has_newer_turn = (
                        (item.get('prompt_at') or 0) > max(current.get('prompt_at') or 0, completed_at) + 0.5
                        or (item.get('turn_started_at') or 0) > completed_at + 0.5
                    )
                    tail_is_final = (
                        bool(item['tail_is_final_answer'])
                        if 'tail_is_final_answer' in item
                        else bool(precomputed_tail_final.get(sid))
                    )
                    can_resume = active_cli_bridge or has_newer_turn or (
                        not recent_stop and (
                            (activity_at or 0) > completed_at + 2.0
                            or not tail_is_final
                        )
                    )
                if item.get('prompt_at') and item['prompt_at'] > current.get('prompt_at', 0):
                    current['prompt_at'] = item['prompt_at']
                    changed = True
                is_bg = worktree.is_background_turn_trigger(
                    current.get('last_turn_trigger_kind') if current.get('status') == 'completed' and not can_resume else None,
                    followup=fstate, task=current,
                )
                if (activity_at and activity_at > (current.get('last_activity_at') or 0)
                        and not is_bg):
                    current['last_activity_at'] = activity_at
                    current['updated_at'] = max(current.get('updated_at', 0), item['updated_at'])
                    changed = True
                streaks = _idle_streaks(board)
                pending_question = precomputed_pq.get(sid)
                unanswered_question = (
                    not active_hook and pending_question
                    and pending_question['step_index'] != current.get('answered_desktop_question_step')
                    and sid not in antigravity_stops(board)
                )
                tail_awaiting = bool(item.get('tail_awaiting_reply'))
                terminal_tail = bool(
                    not tail_awaiting and (item.get('tail_is_error') or item.get('tail_is_canceled')
                                           or item.get('terminal_non_idle'))
                )
                idle_verified = bool(
                    (item.get('idle') or terminal_tail)
                    and not (item.get('summary_stale') and tail_awaiting)
                    and not item.get('status_unknown')
                    and not item.get('running')
                    and not active_antigravity_desktop_takeover(board, sid)
                    and not unanswered_question
                )
                mid_turn_sent_at = fstate.get('mid_turn_sent_at') or current.get('mid_turn_sent_at')
                mid_turn_grace = bool(
                    isinstance(mid_turn_sent_at, (int, float))
                    and now - mid_turn_sent_at < MID_TURN_IDLE_GRACE_SECONDS
                    and current.get('last_event') != 'board_stopped'
                    and sid not in antigravity_stops(board)
                )
                if mid_turn_grace:
                    idle_verified = False
                if current.get('status_pending') and idle_verified and not active_hook and not active_bridge and not sidecar_running:
                    silent = worktree.silent_background_watch_handoff(
                        current, is_background_turn=is_bg, watch_armed_at=active_watch_armed.get(sid),
                        has_error=sid in antigravity_stops(board),
                    )
                    started = current.pop('turn_started_at', None)
                    if isinstance(item.get('last_turn_duration_ms'), int):
                        current['last_turn_duration_ms'] = item['last_turn_duration_ms']
                    elif isinstance(started, (int, float)):
                        current['last_turn_duration_ms'] = max(0, round((now - started) * 1000))
                    current.pop('current_turn_tokens', None)
                    current.pop('current_turn_usage', None)
                    current.update(status='completed', status_pending=False, last_event='host_idle_verified',
                                   updated_at=now, completed_at=now)
                    if is_bg and not silent:
                        current.update(last_activity_at=now,
                                       app_unread=bool(current.get('last_error')) or sid not in deploy_waiting_sids)
                    finish_background_activity(current, silent=silent,
                                               seen_at=getattr(board, 'read_markers', {}).get(sid, 0))
                    antigravity_stops(board).pop(sid, None)
                    streaks.pop(sid, None)
                    changed = True
                    if sid in pending_cli_followups(board):
                        dispatch_queued.append(sid)
                elif can_resume:
                    current.pop('completed_at', None)
                    current.update(status='running', status_pending=False)
                    started = max(current.get('turn_started_at') or 0,
                                  item.get('turn_started_at') or item.get('prompt_at') or 0) or now
                    current['turn_started_at'] = started
                    if started > (current.get('prompt_at') or 0):
                        current['prompt_at'] = started
                    if not is_bg and (has_newer_turn or active_cli_bridge):
                        current['last_turn_trigger_kind'] = 'human'
                    streaks.pop(sid, None)
                    changed = True
                elif current.get('status') == 'running':
                    if not idle_verified or active_hook or active_bridge:
                        streaks.pop(sid, None)
                    else:
                        can_converge = (
                            sid in antigravity_stops(board)
                            or current.get('last_event') == 'background_wait'
                        )
                        unreplied_timeout = False
                        if not can_converge:
                            tail_awaiting = bool(item.get('tail_awaiting_reply'))
                            tail_final = bool(item.get('tail_is_final_answer'))
                            last_touch = max(
                                float(current.get('updated_at') or 0.0),
                                float(activity_at or 0.0),
                                float(item.get('tail_step_at') or 0.0),
                                float(item.get('subagent_activity_at') or 0.0),
                            )
                            if terminal_tail:
                                streaks.pop(sid, None)
                                can_converge = now - last_touch > (8 if sidecar_running else 5)
                            elif not sidecar_running:
                                active_hook_turn = (
                                    current.get('last_event') in {'PreInvocation', 'PreToolUse', 'PostToolUse', 'PostInvocation'}
                                    and bool(item.get('transcript_path'))
                                    and not tail_final
                                )
                                if not active_hook_turn:
                                    streaks.pop(sid, None)
                                    can_converge = (now - float(current.get('updated_at') or 0) > 5)
                                else:
                                    streak_key = current.get('turn_id') or current.get('prompt_at') or 0
                                    activity_val = last_touch
                                    prev = streaks.get(sid)
                                    if (
                                        prev is None
                                        or prev.get('key') != streak_key
                                        or activity_val > float(prev.get('activity_at') or 0.0) + 1e-6
                                    ):
                                        streak = 1
                                    else:
                                        streak = int(prev.get('count') or 0) + 1
                                    streaks[sid] = {
                                        'key': streak_key,
                                        'count': streak,
                                        'activity_at': activity_val,
                                    }
                                    can_converge = (
                                        streak >= SIDECAR_UNREPLIED_IDLE_POLLS
                                        and (now - last_touch) >= SIDECAR_UNREPLIED_STALL_SECONDS
                                    )
                                    unreplied_timeout = can_converge
                            else:
                                submitted_at = float(fstate.get('submitted_at') or fstate.get('updated_at') or 0.0)
                                last_touch = max(
                                    last_touch,
                                    float(fstate.get('updated_at') or 0.0),
                                    submitted_at,
                                )
                                last_final_at = float(item.get('last_final_answer_at') or 0.0)
                                has_post_dispatch_reply = bool(
                                    tail_final
                                    and not tail_awaiting
                                    and last_final_at > 0
                                    and last_final_at >= submitted_at - 2.0
                                )
                                is_team_sidecar = bool(
                                    is_team_worker
                                    or fstate.get('internal_team_step')
                                    or current.get('is_team_worker')
                                )
                                needs_unreplied_guard = bool(
                                    sidecar_running
                                    and not has_post_dispatch_reply
                                    and (tail_awaiting or not tail_final or is_team_sidecar)
                                )
                                if not needs_unreplied_guard:
                                    streaks.pop(sid, None)
                                    elapsed_base = max(
                                        float(current.get('updated_at') or 0.0),
                                        float(fstate.get('updated_at') or 0.0),
                                    )
                                    can_converge = (now - elapsed_base > 8)
                                else:
                                    activity_val = last_touch
                                    prev = streaks.get(sid)
                                    if (
                                        prev is None
                                        or prev.get('key') != submitted_at
                                        or activity_val > float(prev.get('activity_at') or 0.0) + 1e-6
                                    ):
                                        streak = 1
                                    else:
                                        streak = int(prev.get('count') or 0) + 1
                                    streaks[sid] = {
                                        'key': submitted_at,
                                        'count': streak,
                                        'activity_at': activity_val,
                                    }
                                    can_converge = (
                                        streak >= SIDECAR_UNREPLIED_IDLE_POLLS
                                        and (now - last_touch) >= SIDECAR_UNREPLIED_STALL_SECONDS
                                    )
                                    unreplied_timeout = can_converge
                        if can_converge:
                            streaks.pop(sid, None)
                            from tatai.core import team_orchestrator
                            if unreplied_timeout:
                                error = ('Antigravity 桌面端长时间静默且未返回最终答复，已按异常超时中断，'
                                         '请检查桌面端状态后重试')
                                if team_orchestrator.is_team_run_active(sid):
                                    current.update(worker_status='failed', last_event='host_unreplied_timeout',
                                                   last_error=error, updated_at=now, last_activity_at=now)
                                else:
                                    silent = worktree.silent_background_watch_handoff(
                                        current, is_background_turn=is_bg, watch_armed_at=active_watch_armed.get(sid),
                                        has_error=True,
                                    )
                                    current.pop('turn_started_at', None)
                                    current.pop('current_turn_tokens', None)
                                    current.pop('current_turn_usage', None)
                                    current.pop('desktop_awaiting_question', None)
                                    current.update(status='completed', status_pending=False,
                                                   last_event='host_unreplied_timeout', last_error=error,
                                                   updated_at=now, completed_at=now)
                                    if not silent:
                                        current['app_unread'] = True
                                    finish_background_activity(current, silent=silent,
                                                               seen_at=getattr(board, 'read_markers', {}).get(sid, 0))
                                antigravity_stops(board).pop(sid, None)
                                changed = True
                                if sidecar_running:
                                    sidecar_idle_timeouts.append((sid, error))
                            elif team_orchestrator.is_team_run_active(sid):
                                current.update(worker_status='completed', updated_at=now, last_activity_at=now)
                                antigravity_stops(board).pop(sid, None)
                                changed = True
                                if sidecar_running:
                                    sidecar_idle_completions.append((sid, native_id, item.get('transcript_path'), fstate.get('confirmation_stage')))
                            else:
                                waiting_non_terminal = sid in deploy_waiting_sids
                                silent = worktree.silent_background_watch_handoff(
                                    current, is_background_turn=is_bg, watch_armed_at=active_watch_armed.get(sid),
                                    has_error=sid in antigravity_stops(board),
                                )
                                started = current.pop('turn_started_at', None)
                                if isinstance(started, (int, float)) and started > (current.get('prompt_at') or 0):
                                    current['prompt_at'] = started
                                if isinstance(item.get('last_turn_duration_ms'), int):
                                    current['last_turn_duration_ms'] = item['last_turn_duration_ms']
                                elif isinstance(started, (int, float)):
                                    current['last_turn_duration_ms'] = max(0, round((now - started) * 1000))
                                current.pop('current_turn_tokens', None)
                                current.pop('current_turn_usage', None)
                                current.pop('desktop_awaiting_question', None)
                                current.update(status='completed', status_pending=False, last_event='host_idle_verified',
                                               updated_at=now, completed_at=now)
                                if not silent:
                                    current['app_unread'] = bool(current.get('last_error')) or not waiting_non_terminal
                                    if is_bg:
                                        current['last_activity_at'] = now
                                finish_background_activity(current, silent=silent,
                                                           seen_at=getattr(board, 'read_markers', {}).get(sid, 0))
                                antigravity_stops(board).pop(sid, None)
                                changed = True
                                if sidecar_running:
                                    sidecar_idle_completions.append((sid, native_id, item.get('transcript_path'), fstate.get('confirmation_stage')))
                                if sid in pending_cli_followups(board):
                                    dispatch_queued.append(sid)
                if current.get('status') == 'running':
                    if isinstance(item.get('turn_started_at'), (int, float)) and (
                        not current.get('turn_started_at') or item['turn_started_at'] > current['turn_started_at']
                    ):
                        current['turn_started_at'] = item['turn_started_at']
                        if item['turn_started_at'] > (current.get('prompt_at') or 0):
                            current['prompt_at'] = item['turn_started_at']
                        changed = True
                    if isinstance(item.get('last_turn_tokens'), int) and current.get('current_turn_tokens') != item['last_turn_tokens']:
                        current['current_turn_tokens'] = item['last_turn_tokens']
                        changed = True
                    if isinstance(item.get('last_turn_usage'), dict) and current.get('current_turn_usage') != item['last_turn_usage']:
                        current['current_turn_usage'] = dict(item['last_turn_usage'])
                        changed = True
                    if not active_hook and not active_cli_bridge and item.get('transcript_path'):
                        pq = precomputed_pq.get(sid)
                        answered_step = current.get('answered_desktop_question_step')
                        if answered_step is not None and (not pq or pq.get('step_index') != answered_step):
                            current.pop('answered_desktop_question_step', None)
                            answered_step = None
                        has_desktop_q = bool(pq and pq.get('step_index') != answered_step)
                        if bool(current.get('desktop_awaiting_question')) != has_desktop_q:
                            if has_desktop_q:
                                current['desktop_awaiting_question'] = True
                            else:
                                current.pop('desktop_awaiting_question', None)
                            changed = True
                    elif (active_hook or active_cli_bridge) and current.get('desktop_awaiting_question'):
                        current.pop('desktop_awaiting_question', None)
                        changed = True
                else:
                    streaks.pop(sid, None)
                    current.pop('current_turn_tokens', None)
                    current.pop('current_turn_usage', None)
                    answered_step = current.get('answered_desktop_question_step')
                    if answered_step is not None and item.get('transcript_path'):
                        pq = precomputed_pq.get(sid)
                        if not pq or pq.get('step_index') != answered_step:
                            current.pop('answered_desktop_question_step', None)
                    elif answered_step is not None:
                        current.pop('answered_desktop_question_step', None)
                    if 'desktop_awaiting_question' in current:
                        current.pop('desktop_awaiting_question', None)
                        changed = True
                if _sync_subagent_fields(current, item):
                    changed = True
                if isinstance(tracked_phantoms, set) and current.get('launch_id') and not current.get('last_event') and not current.get('is_team_root'):
                    tracked_phantoms.add(sid)
            waits_after = antigravity_waits(board)
            for item, native_id, sid in registered:
                if sid in board.excluded_sessions:
                    continue
                _root_sid, is_tw = precomputed_meta[sid]
                if is_tw:
                    continue
                cur_row = board.sessions.get(sid)
                fstate_after = board.followups.get(sid) or {}
                if _should_archive_completed_deploy(
                    board, sid, item, cur_row, fstate_after, waits_after, precomputed_pq,
                    settled_deploy_sids, all_integrator_children,
                ):
                    archive_candidates.append((native_id, True))

    _dispatch_archive_candidates(board, archive_candidates, gemini_home=gemini_home)
    _maybe_retry_archive_backfill(board)

    # Seed/prune phantom launches with find_transcript() strictly OUTSIDE board.lock.
    phantom_candidates = getattr(board, '_agy_phantom_launch_sids', None)
    if phantom_candidates is None or is_full:
        with board.lock:
            seeded = set()
            launch_groups = {}
            for sid, row in board.sessions.items():
                if not isinstance(row, dict) or row.get('provider') != 'antigravity' or row.get('is_team_root'):
                    continue
                lid = row.get('launch_id')
                if isinstance(lid, str) and lid:
                    lid_low = lid.lower()
                    launch_groups.setdefault(lid_low, []).append((sid, row))
                    if not row.get('last_event'):
                        seeded.add(sid)
            for group in launch_groups.values():
                if len(group) >= 2 and any(not r.get('last_event') for _, r in group):
                    for g_sid, _ in group:
                        seeded.add(g_sid)
            board._agy_phantom_launch_sids = seeded
            phantom_candidates = seeded

    if phantom_candidates:
        with board.lock:
            to_check_nids = set()
            alive_candidates = set()
            for psid in list(phantom_candidates):
                row = board.sessions.get(psid)
                if isinstance(row, dict) and row.get('provider') == 'antigravity' and row.get('launch_id'):
                    alive_candidates.add(psid)
                    nid = row.get('native_session_id')
                    if isinstance(nid, str) and nid:
                        to_check_nids.add(nid)
            phantom_candidates.intersection_update(alive_candidates)

        disk_found = {
            nid: (
                (nid.lower() in discovered_native_ids)
                or antigravity_sessions.find_transcript(nid, gemini_home=gemini_home) is not None
            )
            for nid in to_check_nids
        }

        with board.lock:
            cand_dict = {}
            for psid in phantom_candidates:
                row = board.sessions.get(psid)
                if isinstance(row, dict):
                    cand_dict[psid] = row
            for row in tuple(cand_dict.values()):
                nid = row.get('native_session_id')
                if isinstance(nid, str) and row.get('created_by_board') and not row.get('last_event'):
                    real_sid = nid.lower()  # UUID session keys are canonical lowercase.
                    real_row = board.sessions.get(real_sid)
                    if real_row is not None:
                        cand_dict[real_sid] = real_row
            phantom_sids = prune_phantom_antigravity_launches(
                cand_dict,
                has_transcript=lambda nid: disk_found.get(nid, False),
            )
            if phantom_sids:
                mark_deleted = getattr(board, 'mark_observed_deleted', None)
                for psid in phantom_sids:
                    remove_session_row(board.sessions, psid, reason='phantom_antigravity_launch_watch', source='antigravity.watch.sync_antigravity_sessions')
                    board.followups.pop(psid, None)
                    phantom_candidates.discard(psid)
                if callable(mark_deleted):
                    mark_deleted(*phantom_sids)
                changed = True
            unsettled_lids = {
                str(board.sessions[s].get('launch_id')).lower()
                for s in phantom_candidates
                if s in board.sessions and not board.sessions[s].get('last_event') and board.sessions[s].get('launch_id')
            }
            for psid in list(phantom_candidates):
                row = board.sessions.get(psid)
                if not isinstance(row, dict):
                    phantom_candidates.discard(psid)
                elif row.get('last_event') and str(row.get('launch_id') or '').lower() not in unsettled_lids:
                    phantom_candidates.discard(psid)

    for sid, error in sidecar_idle_timeouts:
        board.update_followup(sid, status='failed', error=error, error_code='antigravity_unreplied_timeout')
    for sid, native_id, tpath, stage in sidecar_idle_completions:
        if stage == 'restating' and (pending_board_request(sid) or {}).get('phase') == 'restating':
            restatement = _latest_antigravity_assistant_text(board, sid, native_id=native_id, transcript_hint=tpath)
            awaiting = finish_board_restatement(sid, summary=restatement if isinstance(restatement, str) else '')
            board.update_followup(sid, status='completed', confirmation_pending=awaiting)
        else:
            board.update_followup(sid, status='completed')
    synced_homes.add(home_key)
    if changed:
        persist_observed(board)
        _notify_events(board)
    return changed, dispatch_queued
