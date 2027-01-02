"""The board's change signal: a cheap stamp per session and one shared poller that wakes event streams.

board_signature reads the Claude and Antigravity wait queues and the
Antigravity transport state directly; the host adapter interface (M1-4) will
let each host contribute its part instead.
"""
from contextlib import contextmanager, nullcontext
from copy import copy
import hashlib
import heapq
import os
import sqlite3
from threading import Event, Lock, Thread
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
from tatai.hosts.claude.state import backfill_claude_effort, claude_waits
from tatai.storage import db, db_path, wal_keeper

_TRANSCRIPT_CONTRACT_VERSION = 2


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
        return _stamp_digest((_TRANSCRIPT_CONTRACT_VERSION, root, segments))
    return 't' + _stamp_digest((_TRANSCRIPT_CONTRACT_VERSION,
                              task.get('last_activity_at', task.get('updated_at', 0))))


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
    return _stamp_digest((_TRANSCRIPT_CONTRACT_VERSION, root, segments, task_fields,
                          transcript_metrics_version(task)))


def _outbox_stamp(session_id, outbox_stamps, include_outbox):
    if not session_id or not include_outbox:
        return ''
    if outbox_stamps is not None:
        return followup_outbox.format_session_stamp(outbox_stamps.get(session_id))
    return followup_outbox.session_stamp(session_id)


def _session_content_stamp(board, task, *, include_outbox, continuations, outbox_stamps, team_flags,
                           team_stamp_meta=None, team_ledger_stamps=None, _probe=None):
    """Cheap marker of a session's conversation, including any bound CLI continuation files."""
    session_id = task.get('session_id')
    sessions = vars(board).get('sessions', {})
    lock = vars(board).get('lock') or nullcontext()
    from tatai.core import teams

    def host_stamp(row):
        return (_probe(row) if _probe is not None
                else _raw_host_stamp(board, row, continuations=continuations))

    if team_flags is not None:
        team_ids, history_ids, single_targets = team_flags
        is_team = bool(session_id and session_id in team_ids)
        has_history = bool(session_id and session_id in history_ids)
        target = single_targets.get(session_id) if session_id else None
    else:
        is_team = bool(session_id and teams.is_team_session(session_id))
        has_history = bool(session_id and not is_team and teams.has_team_history(session_id))
        target = teams.resolve_single_model_target(session_id) if session_id and not is_team else None
    if is_team or has_history:
        ledger = (teams.ledger_stamp(session_id) if team_ledger_stamps is None else
                  team_ledger_stamps.get(session_id, getattr(teams, 'EMPTY_LEDGER_STAMP', teams._EMPTY_LEDGER_STAMP)))
    if is_team:
        meta = (teams.session_stamp_meta(session_id) if team_stamp_meta is None else team_stamp_meta.get(session_id))
        format_fields = meta if meta is not None else (True, None, None, None, None, 'lead')
        wsid = format_fields[2]
        wpart = ''
        if task.get('provider') == 'antigravity' and wsid != session_id:
            wpart = ':' + host_stamp(task)
        if wsid:
            if wsid == session_id:
                wtask = task
            else:
                with lock:
                    raw_wtask = sessions.get(wsid)
                    wtask = dict(raw_wtask) if isinstance(raw_wtask, dict) else raw_wtask
            if isinstance(wtask, dict):
                wpart += ':' + host_stamp(wtask)
        outbox_part = _outbox_stamp(session_id, outbox_stamps, include_outbox)
        format_stamp = _stamp_digest((_TRANSCRIPT_CONTRACT_VERSION, format_fields))
        return f"{ledger}:{format_stamp}:{task.get('status', '')}{wpart}" + (f':o{outbox_part}' if outbox_part else '')
    if target and target != session_id:
        with lock:
            raw_native = sessions.get(target)
            native_task = dict(raw_native) if isinstance(raw_native, dict) else {}
    else:
        native_task = task
    marker = host_stamp(native_task) if native_task else ''
    if has_history:
        marker = f'v{_TRANSCRIPT_CONTRACT_VERSION}:{ledger}:{marker}'
        if target and target != session_id:
            with lock:
                raw_root = sessions.get(session_id)
                root_task = dict(raw_root) if isinstance(raw_root, dict) else task
            if root_task.get('provider') == 'antigravity' and not root_task.get('is_team_root'):
                marker += ':' + host_stamp(root_task)
    base = '%s:%s' % (marker, native_task.get('status', ''))
    outbox_part = _outbox_stamp(target or session_id, outbox_stamps, include_outbox)
    return f'{base}:o{outbox_part}' if outbox_part else base


def _integrator_history(info):
    return (_stamp_digest((info['batches'], info['events'])),
            tuple(batch['run_session_id'] for batch in info['batches'] if batch['run_session_id']))


def content_stamp(board, task, *, include_outbox=True, continuations=None, outbox_stamps=None, team_flags=None,
                  team_stamp_meta=None, deploy_records=None, conflict_records=None, _visited=frozenset(),
                  team_ledger_stamps=None, _probe=None):
    from tatai.core import worktree_integrator
    from tatai.web.handlers import worktree

    if task.get('is_repo_integrator'):
        info = task['integrator']
        # Only the watcher supplies history tied to an immutable DB snapshot.
        # Ad-hoc callers may pass mutable views and must see in-place edits.
        history, child_ids = task.get('_integrator_history') or _integrator_history(info)
        with board.lock:
            children = [dict(board.sessions.get(sid) or {}, session_id=sid) for sid in child_ids]
        child_stamps = [
            (_session_content_stamp(board, child, include_outbox=include_outbox, continuations=continuations,
                                    outbox_stamps=outbox_stamps, team_flags=team_flags,
                                    team_stamp_meta=team_stamp_meta, team_ledger_stamps=team_ledger_stamps,
                                    _probe=_probe),
             transcript_metrics_version(child))
            for child in children
        ]
        lease = info.get('repo_lease') or {}
        holder = lease['holder_id'] if lease and lease['expires_at'] > time.time() else None
        state = {key: value for key, value in info.items() if key not in ('repo_lease', 'batches', 'events')}
        return 'i' + _stamp_digest((_TRANSCRIPT_CONTRACT_VERSION, history, state, holder, child_stamps))

    stamp = _session_content_stamp(
        board, task, include_outbox=include_outbox, continuations=continuations,
        outbox_stamps=outbox_stamps, team_flags=team_flags, team_stamp_meta=team_stamp_meta,
        team_ledger_stamps=team_ledger_stamps, _probe=_probe,
    )
    sid = task.get('session_id')
    if not sid or sid in _visited:
        return stamp
    if deploy_records is None or conflict_records is None:
        store = worktree.worktree_store(board)
        snapshot = _worktree_snapshot(board, store)
        if snapshot is None:
            records = store.list_worktrees()
            if deploy_records is None:
                deploy_records = worktree.deployment_records(board, records=records)
            if conflict_records is None:
                conflict_records = worktree.conflict_records(board, records=records)
        else:
            deployments, conflicts = _worktree_record_maps(board, snapshot)
            if deploy_records is None:
                deploy_records = deployments
            if conflict_records is None:
                conflict_records = conflicts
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
                       team_ledger_stamps=team_ledger_stamps, deploy_records=deploy_records,
                       conflict_records=conflict_records, _visited=_visited | {sid}, _probe=_probe),
         transcript_metrics_version(child), child.get('current_turn_usage'), child.get('current_turn_tokens'))
        for child in child_tasks
    ]
    meta = record['meta']
    deployment = (meta.get('auto_merge'), meta.get('deploy_handoff'), meta.get('post_deploy_commit'),
                  worktree_integrator.resolve_deploy_callback(record),
                  meta.get('last_human_turn_at'), meta.get('deploy_terminal_notice'),
                  meta.get('deploy_handoff_warning'),
                  state, children, child_stamps)
    return f'{stamp}:d{_stamp_digest((_TRANSCRIPT_CONTRACT_VERSION, deployment))}'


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

    load_lock = vars(board).setdefault('_worktree_snapshot_lock', Lock())
    with load_lock:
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


def _worktree_record_maps(board, snapshot):
    """Project persisted records once per snapshot. Callers borrow read-only maps."""
    from tatai.web.handlers import worktree

    cached = vars(board).get('_worktree_record_maps')
    if cached is not None and cached[0] is snapshot:
        return cached[1:]
    lock = vars(board).setdefault('_worktree_record_maps_lock', Lock())
    with lock:
        cached = vars(board).get('_worktree_record_maps')
        if cached is None or cached[0] is not snapshot:
            records = snapshot['worktrees']
            cached = (snapshot, worktree.deployment_records(board, records=records),
                      worktree.conflict_records(board, records=records))
            board._worktree_record_maps = cached
        return cached[1:]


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


COLD_PROBE_AGE_SECONDS = 600.0
COLD_SWEEP_INTERVAL = 120.0
_ACTIVE_FOLLOWUPS = frozenset({'starting', 'running', 'waiting_relay', 'waiting_session', 'needs_approval'})


class _SignatureCache:
    def __init__(self):
        self.signature = ''
        self.global_signature = None
        self.pending_delta = frozenset()
        self.rows = {}
        self.transcripts = {}
        self.host_stamps = {}
        self.rows_digest = 0
        self.hot = set()
        self.active = set()
        self.hot_until = {}
        self.last_sweep = None
        self.session_map = None
        self.board_revision = None
        self.maps = {}
        self.inputs = ()
        self.team_inputs = None
        self.team_active = set()
        self.team_workers = set()
        self.worktree_inputs = None
        self.deploy_inputs = None
        self.integrator_inputs = None
        self.launches = {}
        self.dependencies = {}

    def replace_row(self, sid, row_digest=None):
        previous = self.rows.get(sid)
        if previous == row_digest:
            return False
        self.rows.pop(sid, None)
        if previous is not None:
            self.rows_digest ^= previous
        if row_digest is not None:
            self.rows[sid] = row_digest
            self.rows_digest ^= row_digest
        return True


class _PrewarmSnapshot(dict):
    """Collect hot transcript rows and the pending scope for the event watcher."""

    def __init__(self, *, collect_transcripts=True):
        super().__init__()
        self.collect_transcripts = collect_transcripts
        self.delta_sids = None


def _changed_keys(previous, current):
    if previous is current:
        return set()
    if isinstance(current, (set, frozenset)):
        return previous ^ current
    return {sid for sid in previous.keys() | current.keys()
            if previous.get(sid) != current.get(sid)}


def _team_signature_inputs(cache, teams):
    fingerprint = teams._db_fingerprint(teams._db_file())
    if cache.team_inputs is not None and cache.team_inputs[0] == fingerprint:
        return cache.team_inputs[1:]
    flags = teams.runtime_flags()
    meta = teams.all_session_stamp_meta()
    hidden = teams.all_hidden_worker_session_ids()
    ledger = {}
    # A ledger append can change the stamp without changing the visible team metadata.
    # Capture the immutable-by-replacement ledger index once per database fingerprint.
    all_stamps = getattr(teams, 'all_ledger_stamps', None)
    if callable(all_stamps):
        ledger = all_stamps()
    else:
        root = next(iter(flags[1] or flags[0]), None)
        with teams._lock:
            if root is not None:
                teams.ledger_stamp(root)
                if teams._ledger_stamp_cache['fingerprint'] == fingerprint:
                    ledger = teams._ledger_stamp_cache['stamps']
    cache.team_inputs = (fingerprint, flags, meta, hidden, ledger)
    cache.team_active = {sid for sid, state in meta.items()
                         if state[0] and state[1] in {'running', 'launching', 'stopping'}}
    cache.team_workers = {meta[sid][2] for sid in cache.team_active if meta[sid][2]}
    return cache.team_inputs[1:]


def _worktree_signature_inputs(board, cache, worktree, *, tracked):
    from tatai.core import worktree_integrator

    store = worktree.worktree_store(board)
    snapshot = _worktree_snapshot(board, store)
    if snapshot is None:
        records = store.list_worktrees()
    else:
        records = snapshot['worktrees']
    if snapshot is not None and cache.worktree_inputs is not None and cache.worktree_inputs[0] is snapshot:
        deployments, conflicts, children = cache.worktree_inputs[1:]
    else:
        if snapshot is None:
            deployments = worktree.deployment_records(board, records=records)
            conflicts = worktree.conflict_records(board, records=records)
        else:
            deployments, conflicts = _worktree_record_maps(board, snapshot)
        children = worktree_integrator.hidden_session_ids(
            board, rows=None if snapshot is None else snapshot['repo_integrators'],
        )
        cache.worktree_inputs = (snapshot, deployments, conflicts, children)
    cached_views = cache.integrator_inputs
    if snapshot is not None and cached_views is not None and cached_views[0] is snapshot and not cached_views[2]:
        integrators = cached_views[1]
    else:
        views = (
            worktree_integrator.integrator_session_views(board, snapshot=snapshot)
            if snapshot is None or snapshot['repo_integrators'] else ()
        )
        integrators = {task['session_id']: task for task in views}
        if snapshot is not None:
            old_views = cached_views[1] if cached_views is not None else {}
            for sid, task in integrators.items():
                info = task['integrator']
                old = old_views.get(sid, {})
                old_info = old.get('integrator', {})
                history = old.get('_integrator_history')
                # A pending integrator is reprojected for live queue state.
                # Its public history is derived solely from the same DB snapshot.
                if history is not None and (
                    cached_views[0] is snapshot
                    or (info['batches'] == old_info['batches'] and info['events'] == old_info['events'])
                ):
                    info.update(batches=old_info['batches'], events=old_info['events'])
                    task['_integrator_history'] = history
                else:
                    task['_integrator_history'] = _integrator_history(info)
        # Pending requests can be unblocked by Git or live activity without a DB write.
        polling = {sid for sid, task in integrators.items()
                   if task['integrator']['pending'] or task['integrator']['pending_deploy_count']}
        cache.integrator_inputs = (snapshot, integrators, polling)

    with board.lock:
        launches = worktree._deployment_launches_locked(board)
    cached_deploy = cache.deploy_inputs
    if (cached_deploy is not None and cached_deploy[0] is deployments and cached_deploy[1] == launches
            and cached_deploy[2] is integrators and cached_deploy[3] is conflicts):
        return deployments, conflicts, integrators, launches, *cached_deploy[4:]

    hidden = worktree.hidden_deploy_session_ids(
        board, records=deployments, integrator_children=children, launches=launches,
    )
    dependents = {}
    active = cache.integrator_inputs[2].copy()
    if tracked:
        for sid, record in deployments.items():
            for child in worktree._deploy_entries(record):
                if child != sid:
                    dependents.setdefault(child, set()).add(sid)
        for launch_id, launch in launches.items():
            sid = launch['worktree_deploy_source']
            for child in (launch_id, launch.get('session_id'), launch.get('worktree_finalized_sid')):
                if child and child != sid:
                    dependents.setdefault(child, set()).add(sid)
        for sid, task in integrators.items():
            for batch in task['integrator']['batches']:
                for child in (batch['run_session_id'], batch.get('launch_id')):
                    if child:
                        dependents.setdefault(child, set()).add(sid)
        active.update(sid for sid, record in deployments.items()
                      if (record['meta'].get('deploy_handoff') or {}).get('state') in {'queued', 'started'})
        active.update(sid for sid, record in conflicts.items()
                      if (record['meta'].get('conflict_activity_guard') or {}).get('active'))
        active.update(sid for sid, task in integrators.items() if task['status'] == 'running')
    cache.deploy_inputs = (deployments, launches, integrators, conflicts, hidden, dependents, active)
    return deployments, conflicts, integrators, launches, hidden, dependents, active


def _is_active(task, followup, sid, outbox_stamps):
    return bool(task.get('status') in {'running', 'launching'} or task.get('status_pending')
                or sid in outbox_stamps or followup.get('confirmation_pending')
                or followup.get('status') in _ACTIVE_FOLLOWUPS)


@contextmanager
def _cold_signature_sweep(board, cache):
    """Keep the last complete signature readable while probing the full snapshot."""
    cache.rows = cache.rows.copy()
    cache.transcripts = cache.transcripts.copy()
    cache.host_stamps = {}
    cache.hot = cache.hot.copy()
    cache.active = cache.active.copy()
    board._signature_sweeping = True
    lock = board._event_signature_lock
    lock.release()
    try:
        yield cache
    finally:
        lock.acquire()
        board._signature_sweeping = False


def _copy_signature_transcripts(cache, snapshot, *, tracked):
    if isinstance(snapshot, _PrewarmSnapshot):
        if snapshot.collect_transcripts:
            if tracked:
                snapshot.update((sid, cache.transcripts[sid]) for sid in cache.hot if sid in cache.transcripts)
            else:
                snapshot.update(cache.transcripts)
    elif snapshot is not None:
        snapshot.update(cache.transcripts)


def _board_signature_rows(board, cache, *, tracked, changed_rows):
    from tatai.core import teams
    from tatai.core.board import _EVENT_SESSION_MAPS, _EventSessionMap, board_archived
    from tatai.core.followup_state import single_model_task_view
    from tatai.core.session_search import is_visible_session
    from tatai.core.worktree_integrator import integrator_runtime_fields
    from tatai.web.handlers import worktree

    tick = time.monotonic()
    if tracked and cache.last_sweep is not None and tick - cache.last_sweep >= COLD_SWEEP_INTERVAL:
        cache = copy(cache)
        cache.maps = cache.maps.copy()
        cache.hot_until = cache.hot_until.copy()

    if tracked:
        continuations, continuation_ids, native_roots = cli_continuations._load_snapshot()
        team_flags, team_stamp_meta, hidden_workers, ledger = _team_signature_inputs(cache, teams)
        team_ledger_stamps = ledger if callable(getattr(teams, 'all_ledger_stamps', None)) else None
    else:
        continuations = cli_continuations.all_continuations()
        continuation_ids = cli_continuations.all_child_ids()
        team_flags = teams.runtime_flags()
        team_stamp_meta = teams.all_session_stamp_meta()
        hidden_workers = teams.all_hidden_worker_session_ids()
        native_roots, ledger = {}, {}
        all_stamps = getattr(teams, 'all_ledger_stamps', None)
        team_ledger_stamps = all_stamps() if callable(all_stamps) else None
    outbox_stamps = followup_outbox.unlanded_stamps()
    deployments, conflicts, integrators, launches, hidden_deploys, deploy_dependencies, active_deploys = (
        _worktree_signature_inputs(board, cache, worktree, tracked=tracked)
    )
    now = time.time()
    team_ids, history_ids, single_targets = team_flags
    inputs = (
        continuations, continuation_ids, outbox_stamps, team_ids, history_ids, single_targets,
        team_stamp_meta, hidden_workers, ledger, deployments, conflicts, integrators, hidden_deploys,
        deploy_dependencies,
    )
    changed = set()
    if cache.inputs:
        for previous, current in zip(cache.inputs, inputs):
            changed.update(_changed_keys(previous, current))
        old_launches = cache.launches
        for launch_id in _changed_keys(old_launches, launches):
            for entry in (old_launches.get(launch_id), launches.get(launch_id)):
                if entry:
                    changed.add(entry['worktree_deploy_source'])
    cache.launches = launches
    if not cache.inputs or cache.inputs[5] is not single_targets or cache.inputs[6] is not team_stamp_meta:
        dependencies = {}
        for sid, worker in single_targets.items():
            dependencies.setdefault(worker, set()).add(sid)
        for sid, meta in team_stamp_meta.items():
            if meta[2]:
                dependencies.setdefault(meta[2], set()).add(sid)
        cache.dependencies = dependencies
    active_special = cache.team_active | active_deploys
    special = active_special | cache.team_workers | outbox_stamps.keys()
    with board.lock:
        session_map = board.sessions
        clear_host_stamps = not tracked or cache.session_map is not session_map
        full = (clear_host_stamps or cache.last_sweep is None
                or tick - cache.last_sweep >= COLD_SWEEP_INTERVAL)
        maps = {name: vars(board).get(name, {}) for name in _EVENT_SESSION_MAPS}
        # Late initialization or replacement of an auxiliary map must invalidate its previous keys.
        dispatch_dependencies = {}
        for dispatched_sid, entry in maps['session_dispatch_sources'].items():
            if isinstance(entry, dict) and entry.get('source_session_id'):
                dispatch_dependencies.setdefault(entry['source_session_id'], set()).add(dispatched_sid)
        for name, current in maps.items():
            if current is None:
                maps[name] = current = {}
            previous = cache.maps.get(name)
            if tracked and isinstance(current, _EventSessionMap):
                if previous is not current and previous is not None:
                    full = clear_host_stamps = True
                    changed.update(_changed_keys(previous, current))
                cache.maps[name] = current
            elif tracked:
                snapshot = dict(current)
                if isinstance(previous, _EventSessionMap):
                    full = clear_host_stamps = True
                    changed.update(_changed_keys(previous, snapshot))
                elif previous is not None:
                    changed.update(_changed_keys(previous, snapshot))
                cache.maps[name] = snapshot
        if tracked:
            dirty, touched, full_dirty, version = board._take_event_changes()
            if cache.board_revision != version:
                changed.update(dirty)
                cache.hot_until.update((sid, tick + COLD_PROBE_AGE_SECONDS) for sid in touched)
            full |= full_dirty
            clear_host_stamps |= full_dirty
            cache.board_revision = version
        hot_ids = {sid for sid, expires in cache.hot_until.items() if expires > tick}
        cache.hot_until = {sid: cache.hot_until[sid] for sid in hot_ids}
        refresh_host_ids = changed | cache.hot | cache.active | special | hot_ids
        if full:
            candidates = set(session_map) | cache.rows.keys() | integrators.keys()
            # Flush mutations made through a legacy reference to an assigned session dict.
            tasks = {sid: dict(task) for sid, task in session_map.items()}
            tasks.update((sid, dict(task)) for sid, task in integrators.items())
        else:
            candidates = set(refresh_host_ids)
            # A changed worker or CLI segment can invalidate a different, visible root row.
            sources = list(candidates)
            while sources:
                sid = sources.pop()
                parents = (set(cache.dependencies.get(sid, ())) | set(deploy_dependencies.get(sid, ()))
                           | dispatch_dependencies.get(sid, set()))
                cli_root = continuation_ids.get(sid) or native_roots.get((None, sid))
                if cli_root:
                    parents.add(cli_root)
                missing = parents - candidates
                candidates.update(missing)
                sources.extend(missing)
            tasks = {}
            for sid in candidates:
                task = integrators.get(sid) or session_map.get(sid)
                if task is not None:
                    tasks[sid] = dict(task)
        per_session = {}
        rollout_ids = set()
        target_tasks = {}
        for sid in tasks:
            if tracked and sid in integrators:
                tasks[sid].update(integrator_runtime_fields(board, tasks[sid]))
            followup = maps['followups'].get(sid)
            if sid in maps['rollout_paths']:
                rollout_ids.add(sid)
            per_session[sid] = (
                dict(followup) if isinstance(followup, dict) else {},
                maps['read_markers'].get(sid, 0), maps['viewed_markers'].get(sid, 0),
                maps['archived_sessions'].get(sid),
                maps['custom_titles'].get(sid), maps['session_topics'].get(sid),
                maps['session_dispatch_sources'].get(sid),
                maps['claude_stop_requests'].get(sid),
                maps['antigravity_stop_requests'].get(sid),
            )
            target_sid = single_targets.get(sid)
            if target_sid and target_sid not in tasks and target_sid not in target_tasks:
                target = session_map.get(target_sid)
                if target is not None:
                    target_tasks[target_sid] = dict(target)

    off_lock = full and tracked and cache.last_sweep is not None and not clear_host_stamps
    if full and not off_lock:
        cache.host_stamps = {}
    sweep = _cold_signature_sweep(board, cache) if off_lock else nullcontext(cache)
    with sweep as cache:
        visibility = SimpleNamespace(rollout_paths=rollout_ids)
        session_view = SimpleNamespace(sessions={**tasks, **target_tasks})
        probed = set()

        def probe(task):
            sid = task.get('session_id')
            if sid not in probed and (
                sid not in cache.host_stamps or sid in refresh_host_ids
                or _is_active(task, per_session[sid][0] if sid in per_session else {}, sid, outbox_stamps)
            ):
                cache.host_stamps[sid] = _raw_host_stamp(board, task, continuations=continuations)
                probed.add(sid)
            return cache.host_stamps[sid]

        for sid in candidates:
            cache.hot.discard(sid)
            cache.active.discard(sid)
            task = tasks.get(sid)
            if task is None:
                if cache.replace_row(sid) and len(changed_rows) <= 32:
                    changed_rows.add(sid)
                cache.transcripts.pop(sid, None)
                cache.hot_until.pop(sid, None)
                cache.host_stamps.pop(sid, None)
                continue
            followup, seen_at, viewed_at, archived_at, title, topic, dispatch_source, claude_stop, antigravity_stop = per_session[sid]
            conflict = conflicts.get(sid)
            activity = worktree.apply_conflict_activity_guard(board, task, conflict) if conflict else task
            active = _is_active(task, followup, sid, outbox_stamps) or sid in active_special
            if active:
                cache.active.add(sid)
            timestamp = max((value for key in ('last_activity_at', 'updated_at')
                             if isinstance(value := task.get(key), (int, float))), default=0)
            archived = board_archived(task, archived_at)
            if active or sid in hot_ids or (not archived and (timestamp <= 0 or now - timestamp <= COLD_PROBE_AGE_SECONDS)):
                cache.hot.add(sid)
            visible = bool(task.get('session_id') and is_visible_session(
                visibility, task, continuation_ids, hidden_workers, hidden_deploys,
            ))
            stamp = None
            if visible or sid in hidden_deploys or active:
                stamp = content_stamp(
                    board, task, continuations=continuations, outbox_stamps=outbox_stamps, team_flags=team_flags,
                    team_stamp_meta=team_stamp_meta, deploy_records=deployments, conflict_records=conflicts,
                    team_ledger_stamps=team_ledger_stamps, _probe=probe if tracked else None,
                )
            row = (
                sid, task.get('status'), task.get('provider'), task.get('endpoint'), task.get('title'),
                activity.get('last_activity_at'),
                task.get('subagent_activity_at'), task.get('active_subagents'), bool(activity.get('app_unread')),
                seen_at, viewed_at, archived_at, title, topic, dispatch_source, followup.get('status'), followup.get('stopped'), followup.get('error'),
                bool(followup.get('awaiting_question')),
                followup.get('client_request_id'), followup.get('dismissed'), task.get('turn_id'),
                task.get('stop_requested'), claude_stop, antigravity_stop,
                transcript_metrics_version(task) if sid in hidden_deploys else None,
                task.get('total_tokens') if sid in hidden_deploys else None,
                worktree.conflict_activity_signature(conflict), visible, bool(task.get('status_pending')),
                bool(task.get('desktop_awaiting_question')), bool(task.get('needs_input')),
                bool(task.get('awaiting_question')), task.get('awaiting'), bool(task.get('needs_approval')),
                task.get('pending_approvals'),
                task.get('updated_at'), task.get('model'), task.get('effort'), stamp,
                ((maps['custom_titles'].get(dispatch_source.get('source_session_id')),
                  (session_map.get(dispatch_source.get('source_session_id')) or {}).get('title'),
                  dispatch_source.get('source_session_id') in session_map,
                  maps['archived_sessions'].get(dispatch_source.get('source_session_id')))
                 if isinstance(dispatch_source, dict) else None),
            )
            row_digest = int.from_bytes(hashlib.sha1(_signature_bytes(row)).digest(), 'big')
            if cache.replace_row(sid, row_digest) and len(changed_rows) <= 32:
                changed_rows.add(sid)
            if visible:
                _, view = single_model_task_view(session_view, task, single_targets=single_targets)
                if conflict:
                    view = worktree.apply_conflict_activity_guard(board, view, conflict)
                if record := deployments.get(sid):
                    worktree.project_deploy_activity(board, view, record)
                cache.transcripts[sid] = (
                    view.get('status'), stamp, view.get('last_activity_at') or view.get('updated_at') or 0,
                    board_archived(view, archived_at),
                )
            else:
                cache.transcripts.pop(sid, None)
        if full:
            cache.last_sweep = time.monotonic()
        cache.session_map = session_map
        cache.inputs = inputs

    precise = not clear_host_stamps
    if tracked and precise:
        if len(dirty) > 32:
            precise = False
        else:
            changed_rows.update(dirty)
    return cache, outbox_stamps, (dirty, touched) if off_lock else None, precise


def board_signature(board, *, transcript_snapshot=None):
    """Return the conversation and board change signal without rehashing unchanged cold rows."""
    lock = vars(board).get('_event_signature_lock')
    tracked = lock is not None and callable(getattr(board.sessions, '_event_observer', None))
    with lock if tracked else nullcontext():
        cache = vars(board).get('_signature_cache') if tracked else None
        if cache is None:
            cache = _SignatureCache()
            if tracked:
                board._signature_cache = cache
        if tracked and getattr(board, '_signature_sweeping', False):
            _copy_signature_transcripts(cache, transcript_snapshot, tracked=tracked)
            return cache.signature
        try:
            waits = [claude_waits(board).signature(), antigravity_waits(board).signature()]
            agy_sig = (get_antigravity_transport_mode(), antigravity_sidecar(board).is_connected())
            approvals = getattr(board, 'approvals', None)
            approvals_sig = getattr(approvals, '_seq', 0) if isinstance(approvals, ApprovalStore) else 0
            perms = getattr(board, 'permissions', None)
            perms_sig = getattr(perms, 'revision', 0) if isinstance(perms, PermissionSettings) else 0
            ui_prefs = getattr(board, 'ui_preferences', None)
            ui_prefs_sig = int(ui_prefs.get('computer_order_updated_at') or 0) if isinstance(ui_prefs, dict) else 0
            previous = cache
            changed_rows = set()
            cache, outbox_stamps, consumed, precise = _board_signature_rows(
                board, cache, tracked=tracked, changed_rows=changed_rows,
            )
            if consumed is not None:
                # Hooks keep recording changes during the scan. Apply pending hot
                # rows before publishing the sweep if the snapshot is still valid.
                with board._event_dirty_lock:
                    invalidated = board._event_full_dirty or board.sessions is not cache.session_map
                    refresh = (board._event_dirty_sids or board._event_hot_sids
                               or board._event_revision != cache.board_revision)
                    if invalidated:
                        board._event_full_dirty = True
                        board._event_dirty_sids.update(consumed[0])
                        board._event_hot_sids.update(consumed[1])
                if invalidated:
                    board.event_wake.set()
                    _copy_signature_transcripts(previous, transcript_snapshot, tracked=tracked)
                    return previous.signature
                if refresh:
                    cache, outbox_stamps, _, refresh_precise = _board_signature_rows(
                        board, cache, tracked=tracked, changed_rows=changed_rows,
                    )
                    precise &= refresh_precise
        except Exception:
            if tracked:
                board.mark_event_dirty()
            raise
        outbox_sig = tuple(sorted(outbox_stamps.items()))
        # Each digest includes its session ID. XOR permits replacing one row in constant
        # time while keeping the aggregate independent of insertion and discovery order.
        global_signature = (waits, outbox_sig, agy_sig, approvals_sig, perms_sig, ui_prefs_sig)
        trailer = (len(cache.rows), *global_signature)
        signature = hashlib.sha1(
            cache.rows_digest.to_bytes(20, 'big') + _signature_bytes(trailer),
        ).hexdigest()[:16]
        if tracked:
            # HTTP callers can advance the signature cache between watcher passes.
            # Keep their changes until the watcher consumes the accumulated scope.
            if signature != cache.signature:
                if (precise and changed_rows and cache.pending_delta is not None
                        and global_signature == cache.global_signature):
                    delta = cache.pending_delta | changed_rows
                    cache.pending_delta = delta if len(delta) <= 32 else None
                else:
                    cache.pending_delta = None
            cache.global_signature = global_signature
            board._signature_cache = cache
            if isinstance(transcript_snapshot, _PrewarmSnapshot):
                transcript_snapshot.delta_sids = cache.pending_delta
                cache.pending_delta = frozenset()
        cache.signature = signature
        _copy_signature_transcripts(cache, transcript_snapshot, tracked=tracked)
        return cache.signature


def cached_host_stamp_probe(board, *, continuations=None):
    """Snapshot the event watcher's native stamps for one list projection."""
    lock = vars(board).get('_event_signature_lock')
    if lock is None:
        return None
    with lock:
        cache = vars(board).get('_signature_cache')
        needs_warmup = getattr(cache, 'last_sweep', None) is None
    if needs_warmup:
        board_signature(board)
    with lock:
        cache = vars(board).get('_signature_cache')
        if getattr(cache, 'last_sweep', None) is None:
            return None
        stamps = dict(cache.host_stamps)
        hot = frozenset(cache.hot | cache.active)
        hot_until = dict(cache.hot_until)
    tick = time.monotonic()

    def probe(task, *, cached_only=False):
        sid = task.get('session_id')
        if (sid in stamps and sid not in hot and hot_until.get(sid, 0) <= tick
                and task.get('status') not in {'running', 'launching'} and not task.get('status_pending')):
            return stamps[sid]
        return None if cached_only else _raw_host_stamp(board, task, continuations=continuations)

    return probe


EVENT_INTERVAL = 0.5
IDLE_EVENT_INTERVAL = 2.0
DISCONNECTED_EVENT_INTERVAL = 5.0
EVENT_DEBOUNCE_SECONDS = 0.2
SPOOL_REPLAY_INTERVAL = 2.0


def detect_prewarm_candidates(previous, current, initial_limit=6, *, max_per_tick=None, now=None):
    """Choose newly completed or changed visible conversations, most recent first."""
    candidates = (
        sid for sid, state in current.items() if state[0] == 'completed' and not state[3]
        and (now is None or state[2] > 0 and now - state[2] <= COLD_PROBE_AGE_SECONDS)
        and (previous is None or previous.get(sid, ())[:2] != state[:2])
    )
    limit = initial_limit if previous is None and max_per_tick is None else max_per_tick
    return (sorted(candidates, key=lambda sid: current[sid][2], reverse=True) if limit is None else
            heapq.nlargest(limit, candidates, key=lambda sid: current[sid][2]))


class _ClaudeEffortBackfill:
    """Run one bounded batch off the watcher thread, and skip stable empty scans."""

    def __init__(self):
        self.in_flight = Event()
        self.checked_sessions = None
        self.checked_revision = None

    def start(self, board):
        if self.in_flight.is_set():
            return
        sessions = board.sessions
        revision_fn = getattr(sessions, 'mutation_revision', None)
        revision = revision_fn() if callable(revision_fn) else None
        if revision is not None and sessions is self.checked_sessions and revision == self.checked_revision:
            return

        def run():
            try:
                before = len(getattr(board, 'effort_probed', ()))
                backfill_claude_effort(board, limit=4)
                if len(getattr(board, 'effort_probed', ())) - before < 4:
                    self.checked_sessions = sessions
                    self.checked_revision = revision
            except Exception:
                pass
            finally:
                self.in_flight.clear()

        self.in_flight.set()
        try:
            Thread(target=run, name='tatai-claude-effort-backfill', daemon=True).start()
        except RuntimeError:
            self.in_flight.clear()


def watch_board_events(board, interval=EVENT_INTERVAL, rounds=None):
    """One event-driven watcher for browser streams, with a timeout for native file changes."""
    last = None
    last_spool = None
    last_wal_check = None
    backfill = _ClaudeEffortBackfill() if rounds is None else None
    last_backfill = time.monotonic() if backfill is not None else None
    previous = None
    wake = vars(board).get('event_wake')
    tracked = wake is not None
    if wake is None:
        wake = Event()
    stop = vars(board).get('_event_stop') or Event()
    recently_woken = False
    last_wake = None
    prewarm = rounds is None or vars(board).get('enable_transcript_prewarm', False)
    if prewarm:
        from tatai.core.transcripts import queue_transcript_prewarm
    while not stop.is_set() and (rounds is None or rounds > 0):
        # Clear before reading the dirty set. A change during the pass wakes the next
        # iteration, and changes received just before clear are already in the set.
        wake.clear()
        now_mono = time.monotonic()
        if last_spool is None or (now_mono - last_spool) >= SPOOL_REPLAY_INTERVAL:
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
        if backfill is not None and now_mono - last_backfill >= 30.0:
            last_backfill = now_mono
            try:
                backfill.start(board)
            except Exception:
                pass
        snapshot = _PrewarmSnapshot(collect_transcripts=prewarm)
        try:
            signature = board_signature(board, transcript_snapshot=snapshot)
        except Exception:
            signature = last
        if signature != last:
            bump = getattr(board, 'bump_event_seq', None)
            if callable(bump):
                bump(sids=snapshot.delta_sids if last is not None else None, wake_watcher=False)
            else:
                with board.events:
                    board.event_seq += 1
                    board.events.notify_all()
            last = signature
        if prewarm:
            try:
                # Keep deferred/failed candidates dirty; only successful queueing
                # acknowledges their stamp. Bound the initial cold-start cohort.
                candidates = detect_prewarm_candidates(
                    previous, snapshot, now=time.time() if tracked else None,
                )
                deferred = set(candidates)
                for sid in candidates[:3]:
                    if queue_transcript_prewarm(board, sid) is not False:
                        deferred.discard(sid)
                updated = dict(snapshot)
                for sid in deferred:
                    if previous is not None and sid in previous:
                        updated[sid] = previous[sid]
                    else:
                        updated.pop(sid, None)
                previous = updated
            except Exception:
                pass
        if rounds is not None:
            rounds -= 1
            if rounds == 0:
                break
        cache = vars(board).get('_signature_cache')
        timeout = interval
        if tracked and rounds is None and not recently_woken and not (cache and cache.active):
            with board.events:
                has_streams = bool(getattr(board.events, 'waiting', 0))
            timeout = IDLE_EVENT_INTERVAL if has_streams else DISCONNECTED_EVENT_INTERVAL
        recently_woken = wake.wait(timeout)
        if recently_woken and interval > 0:
            # Merge bursts while keeping the first wake after a quiet period immediate.
            now_mono = time.monotonic()
            if last_wake is not None:
                remaining = EVENT_DEBOUNCE_SECONDS - (now_mono - last_wake)
                if remaining > 0:
                    stop.wait(remaining)
            last_wake = time.monotonic()
