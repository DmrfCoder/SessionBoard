"""Background work for Codex sessions: following the rollout files of open App tasks, the App's task
names and project labels, settling restored running tasks against the App, and resending board
follow-ups that provably never reached the App's relay."""
from dataclasses import dataclass
from datetime import date, datetime
import heapq
import json
import os
from pathlib import Path
import threading
import time
from typing import Optional

from app_native_bridge import AppNativeBridge, NativeUnavailable, native_session_idle, relay_health
from app_server_bridge import query_app_server
import cli_continuations
import followup_outbox
import project_groups

from tatai import paths
from tatai.core import schedule_store, teams
from tatai.core.ids import SESSION_ID_RE
from tatai.core.observed import persist_observed
from tatai.core.prompts import clean_automatic_title
from tatai.hosts.codex.app import app_unread_ids, codex_task
from tatai.hosts.codex.transcript import (
    _find_codex_rollout, is_subagent_meta, message_text, rollout_time, rollout_title, update_codex_context_stats,
)
from tatai.hosts.origins import apply_session_origin


_FULL_ROLLOUT_SWEEP_INTERVAL = 120.0
_RECENT_DATE_DAYS = 7
_RECENT_SESSION_SECONDS = 1800.0
MAX_METADATA_BATCH = 64
_WORKER_RECOVERY_MAX_LINES = 40
_WORKER_RECOVERY_MAX_BYTES = 512 * 1024


class _SessionChanges:
    """Keep an independent set of changed session IDs for each background loop."""

    def __init__(self):
        self.sessions = None
        self.unsubscribe = None
        self.dirty = set()
        self.lock = threading.Lock()

    def mark(self, sid, _kind):
        with self.lock:
            self.dirty.add(sid)

    def take(self, sessions, *, full=False):
        if self.sessions is not sessions:
            if self.unsubscribe is not None:
                self.unsubscribe()
            self.sessions = sessions
            observe = getattr(sessions, 'add_observer', None)
            self.unsubscribe = observe(self.mark) if callable(observe) else None
            full = True
        with self.lock:
            dirty, self.dirty = self.dirty, set()
        if full or self.unsubscribe is None:
            return list(sessions)
        return dirty


def _activity_at(row):
    return max((value for key in ('last_activity_at', 'updated_at')
                if isinstance(value := row.get(key), (int, float))), default=0.0)


def _background_activity_replay(task, when):
    if task.get('_active_background_turn_kind'):
        return True
    from tatai.web.handlers import worktree

    return (task.get('status') == 'completed'
            and when <= (task.get('completed_at') or task.get('updated_at') or 0)
            and worktree.is_background_turn_trigger(task.get('last_turn_trigger_kind')))


def _session_active(row):
    return row.get('status') in {'running', 'launching'} or bool(row.get('status_pending'))


def _indexed_sessions(sessions, provider=None):
    active_ids = getattr(sessions, 'active_session_ids', None)
    return active_ids(provider, include_pending=True) if callable(active_ids) else ()


def _is_stale_date_dir(root_dir, dir_path, cutoff_ord):
    """True when `dir_path` is a `YYYY/MM/DD` (or `YYYY/MM`) folder strictly older than `cutoff_ord`."""
    try:
        rel = Path(dir_path).relative_to(root_dir).parts
    except ValueError:
        return False
    if len(rel) == 3 and all(p.isdigit() for p in rel):
        try:
            return date(int(rel[0]), int(rel[1]), int(rel[2])).toordinal() < cutoff_ord
        except ValueError:
            return False
    if len(rel) == 2 and all(p.isdigit() for p in rel):
        try:
            year, month = int(rel[0]), int(rel[1])
            next_month = date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)
            return (next_month.toordinal() - 1) < cutoff_ord
        except ValueError:
            return False
    return False


def _collect_rollout_candidates(board, offsets, active_turns, state):
    """Discover rollout files modified since `board.observed_since` without stat-ing thousands of stale files every 2s."""
    sessions_dir = paths.SESSIONS_DIR
    now_mono = time.monotonic()
    now = time.time()
    last_full = state.get('last_full_scan_at')
    full_sweep = last_full is None or now_mono - last_full >= _FULL_ROLLOUT_SWEEP_INTERVAL
    watched_dirs = state.setdefault('watched_dirs', {})
    cutoff_ts = now - _RECENT_DATE_DAYS * 86400.0
    try:
        cutoff_ord = datetime.fromtimestamp(cutoff_ts).date().toordinal()
    except (OSError, OverflowError, ValueError):
        cutoff_ord = 0

    if 'session_changes' not in state:
        state['session_changes'] = _SessionChanges()
    changes = state['session_changes']
    hot_sids = state.setdefault('hot_sids', set())
    active_work = False
    cold_paths = {}
    with board.lock:
        sessions = getattr(board, 'sessions', None)
        if sessions is None:
            # Older callers may provide rollout paths without any session metadata.
            tracked = dict(board.rollout_paths)
        else:
            indexed = _indexed_sessions(sessions, 'codex')
            dirty = changes.take(sessions, full=full_sweep)
            tracked = {}
            for sid in set(dirty) | hot_sids | set(indexed):
                row = sessions.get(sid)
                activity = _activity_at(row) if row is not None else 0
                active = row is not None and _session_active(row)
                codex_row = row is not None and row.get('provider') in {None, 'codex'}
                path = board.rollout_paths.get(sid) if codex_row else None
                if codex_row and (active or activity <= 0 or activity >= now - _RECENT_SESSION_SECONDS):
                    active_work |= active
                    hot_sids.add(sid)
                    if path:
                        tracked[sid] = path
                else:
                    hot_sids.discard(sid)
                    if full_sweep and path:
                        cold_paths[str(path)] = sid
            for sid in active_turns:
                if (sid not in sessions and sid not in getattr(board, 'excluded_sessions', ())
                        and (path := board.rollout_paths.get(sid))):
                    tracked[sid] = path

    candidates = []
    seen_paths = set()
    # Native continuation files and incomplete new rollouts can have no board row.
    recent_paths = state.setdefault('recent_paths', {})

    def consider(path_obj, st, sid):
        pstr = str(path_obj)
        seen_paths.add(pstr)
        if st.st_mtime >= now - _RECENT_SESSION_SECONDS:
            with board.lock:
                sessions = getattr(board, 'sessions', None)
                if (sessions is not None and (sid not in sessions or sid in hot_sids)
                        and sid not in getattr(board, 'excluded_sessions', ())):
                    recent_paths[pstr] = (sid, st.st_mtime)
        if st.st_mtime >= board.observed_since and st.st_size != offsets.get(path_obj, 0):
            candidates.append((st.st_mtime_ns, pstr, path_obj, st, sid))

    root = str(sessions_dir)
    if full_sweep:
        watched_dirs.clear()
    stack = {root} if full_sweep else set(watched_dirs) | {root}
    # Enumerate changed directories to discover new files. Existing files can
    # grow without changing the directory mtime, so probe the hot paths below.
    while stack:
        cur = stack.pop()
        try:
            stamp = os.stat(cur).st_mtime_ns
            prev_stamp, prev_files = watched_dirs.get(cur, (None, set()))
            if not full_sweep and prev_stamp == stamp:
                continue
            files = set()
            with os.scandir(cur) as entries:
                for entry in entries:
                    try:
                        if entry.name in prev_files:
                            files.add(entry.name)
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            files.add(entry.name)
                            if entry.path not in watched_dirs:
                                stack.add(entry.path)
                            continue
                        match = SESSION_ID_RE.search(entry.name)
                        if not match:
                            continue
                        files.add(entry.name)
                        consider(Path(entry.path), entry.stat(follow_symlinks=False), match.group(1))
                    except OSError:
                        files.discard(entry.name)
            if not cutoff_ord or not _is_stale_date_dir(sessions_dir, cur, cutoff_ord):
                watched_dirs[cur] = (stamp, files)
        except OSError:
            watched_dirs.pop(cur, None)

    with board.lock:
        excluded = getattr(board, 'excluded_sessions', ())
        sessions = getattr(board, 'sessions', ())
        for pstr, (sid, modified) in list(recent_paths.items()):
            if (sid in excluded or sid in sessions and (sid not in hot_sids or sid in tracked)
                    or modified < now - _RECENT_SESSION_SECONDS):
                recent_paths.pop(pstr, None)
    hot_paths = {str(path): sid for sid, path in tracked.items() if path}
    hot_paths.update((pstr, sid) for pstr, (sid, _) in recent_paths.items())
    for pstr, sid in (cold_paths | hot_paths).items():
        if pstr in seen_paths:
            continue
        path_obj = Path(pstr)
        try:
            st = path_obj.stat()
        except OSError:
            recent_paths.pop(pstr, None)
            continue
        consider(path_obj, st, sid)

    if full_sweep:
        state['last_full_scan_at'] = now_mono
    state['active'] = bool(active_work or hot_paths or candidates)
    return candidates


def _rollout_contains_user_message(lines):
    for raw in lines:
        try:
            record = json.loads(raw)
        except (UnicodeDecodeError, json.JSONDecodeError):
            continue
        payload = record.get('payload') if isinstance(record, dict) else None
        if not isinstance(payload, dict):
            continue
        if record.get('type') == 'event_msg' and payload.get('type') == 'user_message':
            return True
        if (record.get('type') == 'response_item' and payload.get('type') == 'message'
                and payload.get('role') == 'user' and isinstance(payload.get('content'), list)
                and message_text(payload)):
            return True
    return False


def poll_rollouts_once(board, offsets=None, active_turns=None, stats_by_session=None):
    """Run one incremental rollout scan pass across `paths.SESSIONS_DIR`."""
    from tatai.core.board import remove_session_row
    state = getattr(board, '_codex_watch_state', None)
    if not isinstance(state, dict):
        state = {'offsets': {}, 'active_turns': {}, 'stats_by_session': {}}
        setattr(board, '_codex_watch_state', state)
    if offsets is None:
        offsets = state['offsets']
    if active_turns is None:
        active_turns = state['active_turns']
    if stats_by_session is None:
        stats_by_session = state['stats_by_session']

    candidates = _collect_rollout_candidates(board, offsets, active_turns, state)

    # Process older rollout files before newer ones so CLI continuations override earlier files.
    candidates.sort(key=lambda item: (item[0], item[1]))
    changed = False
    worker_visibility_changed = False

    for (_, _, path, stat, session_id) in candidates:
        try:
            offset = offsets.get(path, 0)
            if stat.st_size < offset:
                offset = 0
            with path.open('rb') as stream:
                stream.seek(offset)
                data = stream.read()
            last_newline = data.rfind(b'\n')
            if last_newline < 0:
                continue
            lines = data[:last_newline + 1].splitlines()
            offsets[path] = offset + last_newline + 1
        except OSError:
            continue
        changed = True
        root_for_codex = cli_continuations.root_for_child(session_id, 'codex')
        from tatai.core import teams
        stats = stats_by_session.setdefault(session_id, {})
        team_root = None
        if not root_for_codex:
            team_root = teams.root_for_worker_session(session_id)
            if not team_root and not teams.has_team_history(session_id):
                checked = getattr(board, '_checked_team_worker_recovery', None)
                if checked is None:
                    checked = set()
                    setattr(board, '_checked_team_worker_recovery', checked)
                if session_id not in checked:
                    line_count = (stats.get('worker_recovery_lines', 0) if offset else 0) + len(lines)
                    window_complete = (
                        line_count >= _WORKER_RECOVERY_MAX_LINES
                        or offsets[path] >= _WORKER_RECOVERY_MAX_BYTES
                        or _rollout_contains_user_message(lines)
                    )
                    # A fresh rollout can contain only startup events and injected context.
                    if window_complete or any(b'<tower-archive-policy>' in line for line in lines):
                        team_root = teams.recover_worker_from_transcript_file(
                            session_id, 'codex', path, native_session_id=session_id,
                            max_lines=_WORKER_RECOVERY_MAX_LINES, max_bytes=_WORKER_RECOVERY_MAX_BYTES,
                        )
                    if team_root or window_complete:
                        checked.add(session_id)
                        stats.pop('worker_recovery_lines', None)
                    else:
                        stats['worker_recovery_lines'] = line_count
        is_team_worker = bool(team_root and team_root != session_id)
        latest_activity = None
        with board.lock:
            board.rollout_paths[session_id] = path
            if root_for_codex:
                remove_session_row(board.sessions, session_id, reason='merged_cli_child', source='codex.watch.watch_rollouts')
            elif is_team_worker and session_id in board.sessions:
                task = board.sessions[session_id]
                if not task.get('is_team_worker'):
                    task['is_team_worker'] = True
                    worker_visibility_changed = True
            elif not is_team_worker and session_id in board.sessions and board.sessions[session_id].get('is_team_worker'):
                from tatai.core import worktree_integrator

                if worktree_integrator.integrator_parent(board, session_id):
                    board.sessions[session_id].pop('is_team_worker', None)
                    worker_visibility_changed = True
        for raw in lines:
            try:
                record = json.loads(raw)
            except (UnicodeDecodeError, json.JSONDecodeError):
                continue
            when = rollout_time(record.get('timestamp'))
            if when is None:
                continue
            kind = record.get('type')
            payload = record.get('payload') or {}
            if kind == 'session_meta' and isinstance(payload, dict):
                if is_subagent_meta(payload):
                    with board.lock:
                        board.excluded_sessions.add(session_id)
                        remove_session_row(board.sessions, session_id, reason='codex_subagent_meta', source='codex.watch.watch_rollouts', excluded=True)
                        board.followups.pop(session_id, None)
                    continue
                if isinstance(payload.get('cwd'), str):
                    stats['cwd'] = payload['cwd']
                if isinstance(payload.get('originator'), str) and payload['originator'].strip():
                    stats['originator'] = payload['originator'].strip()
                if isinstance(payload.get('source'), str) and payload['source'].strip():
                    stats['source'] = payload['source'].strip()
            if session_id in board.excluded_sessions:
                continue
            if kind == 'compacted':
                update_codex_context_stats(stats, record, when)
            elif not isinstance(payload, dict):
                continue
            elif kind == 'turn_context':
                for key in ('model', 'effort'):
                    if isinstance(payload.get(key), str):
                        stats[key] = payload[key]
                update_codex_context_stats(stats, record, when)
            elif kind == 'event_msg':
                event = payload.get('type')
                if event == 'task_started':
                    stats['turn_baseline_tokens'] = stats.get('total_tokens', 0)
                    stats['turn_baseline_usage'] = dict(stats.get('total_usage') or {})
                    stats['turn_started_at'] = when
                    stats.pop('current_turn_tokens', None)
                    stats.pop('current_turn_usage', None)
                    stats.pop('turn_first_call_usage', None)
                elif event == 'token_count':
                    update_codex_context_stats(stats, record, when)
                    usage = (payload.get('info') or {}).get('total_token_usage') or {}
                    total = usage.get('total_tokens')
                    if isinstance(total, int) and total >= 0:
                        stats['total_tokens'] = total
                        stats['total_usage'] = dict(usage)
                        if 'turn_baseline_tokens' in stats:
                            from tatai.core.turn_metrics import subtract_usage
                            stats['current_turn_tokens'] = max(0, total - stats['turn_baseline_tokens'])
                            delta_u = subtract_usage(usage, stats.get('turn_baseline_usage'), codex_style=True)
                            if delta_u is not None:
                                if stats.get('turn_first_call_usage') is None and sum(
                                    delta_u.get(key, 0) for key in ('input_tokens', 'cache_read_tokens', 'cache_write_tokens')
                                ) > 0:
                                    stats['turn_first_call_usage'] = {
                                        'first_call_input_tokens': delta_u['input_tokens'],
                                        'first_call_cache_read_tokens': delta_u['cache_read_tokens'],
                                    }
                                    if delta_u['cache_write_tokens'] > 0:
                                        stats['turn_first_call_usage']['first_call_cache_write_tokens'] = delta_u['cache_write_tokens']
                                delta_u.update(stats.get('turn_first_call_usage') or {})
                                stats['current_turn_usage'] = delta_u
                elif event in {'task_complete', 'turn_aborted'}:
                    duration = payload.get('duration_ms')
                    if not isinstance(duration, (int, float)) and 'turn_started_at' in stats:
                        duration = max(0, round((when - stats['turn_started_at']) * 1000))
                    if isinstance(duration, (int, float)) and duration >= 0:
                        stats['last_turn_duration_ms'] = round(duration)
                    stats['last_turn_tokens'] = stats.get('current_turn_tokens')
                    if 'current_turn_usage' in stats:
                        stats['last_turn_usage'] = stats['current_turn_usage']
                    raw_err = payload.get('error')
                    err_text = None
                    if isinstance(raw_err, dict):
                        for ek in ('message', 'detail', 'reason', 'codex_error_info'):
                            ev = raw_err.get(ek)
                            if isinstance(ev, str) and ev.strip():
                                err_text = ev.strip()[:300]
                                break
                    elif isinstance(raw_err, str) and raw_err.strip():
                        err_text = raw_err.strip()[:300]
                    if err_text:
                        stats['last_error'] = err_text
                    elif event == 'task_complete':
                        stats['last_error'] = None
                    stats.pop('turn_first_call_usage', None)
                    stats.pop('turn_baseline_tokens', None)
                    stats.pop('turn_baseline_usage', None)
                    stats.pop('turn_started_at', None)
                    stats.pop('current_turn_tokens', None)
                    stats.pop('current_turn_usage', None)
            if when < board.observed_since:
                continue
            latest_activity = max(latest_activity or 0, when)
            if kind == 'event_msg':
                event = payload.get('type')
                turn_id = payload.get('turn_id')
                if event == 'task_started':
                    active_turns[session_id] = turn_id
                elif event in {'task_complete', 'turn_aborted'} and (not turn_id or active_turns.get(session_id) == turn_id):
                    active_turns.pop(session_id, None)
                if not root_for_codex and event in {'task_started', 'task_complete', 'turn_aborted'}:
                    board.record_rollout_event(session_id, event, when, turn_id)
            elif (not root_for_codex and kind == 'response_item'
                  and payload.get('type') == 'message' and payload.get('role') == 'user'):
                if session_id in active_turns:
                    board.record_rollout_event(
                        session_id, 'user_message', when, active_turns[session_id], rollout_title(payload),
                        raw_prompt=message_text(payload))
        with board.lock:
            target_sid = root_for_codex or session_id
            task = board.sessions.get(target_sid)
            if task:
                if is_team_worker and not root_for_codex and not task.get('is_team_worker'):
                    task['is_team_worker'] = True
                    worker_visibility_changed = True
                for key in (
                    'cwd', 'model', 'effort', 'total_tokens', 'last_turn_tokens',
                    'last_turn_usage', 'last_turn_duration_ms',
                    'context_tokens', 'context_limit', 'compaction_count', 'last_compaction_at',
                ):
                    if key in stats and (key != 'cwd' or not task.get('cwd')):
                        value = stats[key]
                        if key == 'compaction_count':
                            value = max(int(task.get(key) or 0), int(value or 0))
                        task[key] = value
                if 'last_error' in stats:
                    if stats['last_error']:
                        task['last_error'] = stats['last_error']
                    else:
                        task.pop('last_error', None)
                if task.get('status') == 'running':
                    if 'turn_started_at' in stats:
                        task['turn_started_at'] = stats['turn_started_at']
                    if isinstance(stats.get('current_turn_tokens'), int):
                        task['current_turn_tokens'] = stats['current_turn_tokens']
                    if isinstance(stats.get('current_turn_usage'), dict):
                        task['current_turn_usage'] = dict(stats['current_turn_usage'])
                else:
                    task.pop('current_turn_tokens', None)
                    task.pop('current_turn_usage', None)
                if not root_for_codex and ('originator' in stats or 'source' in stats):
                    apply_session_origin(task, originator=stats.get('originator'), source=stats.get('source'))
                if latest_activity is not None and not _background_activity_replay(task, latest_activity):
                    task['last_activity_at'] = max(task.get('last_activity_at') or 0, latest_activity)
    sync_codex_app_unread(board)
    if changed:
        persist_observed(board)
    if worker_visibility_changed:
        bump = getattr(board, 'bump_event_seq', None)
        if callable(bump):
            bump()
    return state['active']


def watch_rollouts(board):
    """Observe new turns in already-open App tasks whose hooks predate install."""
    offsets = {}
    active_turns = {}
    stats_by_session = {}
    while True:
        active = True
        try:
            active = poll_rollouts_once(board, offsets=offsets, active_turns=active_turns, stats_by_session=stats_by_session)
        except Exception as exc:
            with (paths.DATA_DIR / 'watcher.log').open('a') as output:
                output.write(f'{time.time():.0f} {type(exc).__name__}: {exc}\n')
        time.sleep(2 if active else 6)


def sync_codex_app_unread(board, state=None):
    """Import desktop unread IDs without treating desktop views as Tower reads."""
    cache = getattr(board, '_codex_read_cache', None)
    if not isinstance(cache, dict):
        cache = {'stamp': None}
        setattr(board, '_codex_read_cache', cache)
    if state is None:
        try:
            st = paths.GLOBAL_STATE.stat()
            stamp = (st.st_mtime_ns, st.st_size)
        except OSError:
            return False
        if cache.get('stamp') == stamp:
            return False
        try:
            state = json.loads(paths.GLOBAL_STATE.read_text(encoding='utf-8'))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return False
        cache['stamp'] = stamp
    unread_ids = app_unread_ids(state)
    if unread_ids is None:
        return False
    changed = False
    from tatai.web.handlers import worktree

    def is_background(session_id, task):
        return worktree.is_background_turn_trigger(
            task.get('last_turn_trigger_kind'), task=task,
            followup=getattr(board, 'followups', {}).get(session_id),
        )

    try:
        deploy_records = worktree.deployment_records(board)
        deploy_waiting_sids = {
            dsid for dsid, record in deploy_records.items()
            if worktree.handoff_completion_suppressed(board, dsid, record=record)
        }
    except Exception:
        deploy_waiting_sids = set()
    with board.lock:
        board_unread = getattr(board.sessions, 'unread_session_ids', None)
        session_ids = (board_unread('codex') | unread_ids
                       if callable(board_unread) else tuple(board.sessions))
        has_background = any(
            codex_task(task) and is_background(sid, task)
            for sid in session_ids if (task := board.sessions.get(sid))
        )
    for session_id in session_ids:
        task = board.sessions.get(session_id) or {}
        if codex_task(task) and task.get('status') == 'completed':
            worktree.settle_background_periodic_watch(
                board, session_id, has_error=bool(task.get('last_error')),
                needs_human=bool(task.get('needs_input') or task.get('needs_approval')),
            )
    active_watch_armed = schedule_store.active_watch_armed_times() if has_background else {}
    with board.lock:
        read_markers = getattr(board, 'read_markers', None)
        for session_id in session_ids:
            task = board.sessions.get(session_id)
            if not task or not codex_task(task):
                continue
            seen_marker = read_markers.get(session_id, 0) if isinstance(read_markers, dict) else 0
            last_activity = task.get('last_activity_at') or task.get('updated_at') or 0
            still_unread = bool(task.get('app_unread')) and last_activity > seen_marker
            app_says_unread = session_id in unread_ids and last_activity > seen_marker
            next_unread = still_unread or app_says_unread
            attention_team = task.get('team') or {}
            needs_human = (task.get('last_error') or task.get('needs_input') or task.get('needs_approval')
                           or int(task.get('pending_approvals') or 0) > 0 or task.get('awaiting')
                           or teams.checkpoint_requires_human(attention_team.get('checkpoint'))
                           or (attention_team.get('final_gate_state') or {}).get('status') == 'fuse_warning'
                           or task.get('_conflict_alert_unread') or task.get('_deploy_terminal_notice_unread'))
            if not needs_human and (
                (task.get('status') == 'running' and task.get('_active_background_turn_kind'))
                or worktree.silent_background_watch_handoff(
                    task,
                    is_background_turn=is_background(session_id, task),
                    watch_armed_at=active_watch_armed.get(session_id),
                )
            ):
                continue
            if not needs_human and session_id in deploy_waiting_sids:
                next_unread = False
            if bool(task.get('app_unread')) != bool(next_unread):
                task['app_unread'] = next_unread
                changed = True
    if changed:
        persist_observed(board)
        bump = getattr(board, 'bump_event_seq', None)
        if callable(bump):
            bump()
    return changed


def _display_project_name(cwd, project, project_names):
    project_name = project.get('name') if isinstance(project, dict) else None
    if project_name or not cwd:
        return project_name or '本地任务'
    if cwd in project_names:
        return project_names[cwd]
    # Resolve linked worktrees and symlinks to the main checkout, preserving the session cwd.
    canonical_names = {}
    for root, name in (project_names or {}).items():
        canonical = project_groups.project_root(root)
        if canonical:
            canonical_names.setdefault(canonical, name)
    project_root = project_groups.project_root(cwd, tuple(canonical_names))
    return canonical_names.get(project_root) or project_names.get(project_root) or Path(project_root).name or '本地任务'


@dataclass
class _MetadataWatermark:
    last_activity_at: float
    has_title: bool
    has_cwd: bool
    active: bool = False
    checked_at: Optional[float] = None
    failures: int = 0
    retry_at: float = 0.0

    def failed(self, now_mono):
        self.failures += 1
        self.retry_at = now_mono + min(600, 20 * 2 ** min(self.failures - 1, 5))


def _load_metadata_projects(cache):
    unchanged = (False, ())
    try:
        st = paths.GLOBAL_STATE.stat()
        stamp = (st.st_mtime_ns, st.st_size)
    except OSError:
        return unchanged
    if cache.get('stamp') == stamp:
        return unchanged
    try:
        state = json.loads(paths.GLOBAL_STATE.read_text(encoding='utf-8'))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return unchanged
    if not isinstance(state, dict):
        return unchanged
    projects = state.get('local-projects') or {}
    assignments = state.get('thread-project-assignments') or {}
    if not isinstance(projects, dict) or not isinstance(assignments, dict):
        return unchanged
    previous_projects, previous_assignments = cache['projects'], cache['assignments']
    project_names = cache['project_names']
    changed_sids = set()
    if projects != previous_projects:
        project_names = {
            root: project['name']
            for project in projects.values()
            if isinstance(project, dict) and project.get('name')
            for root in project.get('rootPaths') or ()
            if isinstance(root, str)
        }
        changed_projects = {pid for pid in previous_projects.keys() | projects.keys()
                            if previous_projects.get(pid) != projects.get(pid)}
        changed_sids.update(sid for sid, assignment in assignments.items()
                            if isinstance(assignment, dict) and assignment.get('projectId') in changed_projects)
    if assignments != previous_assignments:
        changed_sids.update(sid for sid in previous_assignments.keys() | assignments.keys()
                            if previous_assignments.get(sid) != assignments.get(sid))
    roots_changed = project_names != cache['project_names']
    unread_key = 'electron-thread-read-state-v1'
    unread_state = {unread_key: state[unread_key]} if unread_key in state else {}
    cache.update(stamp=stamp, unread_state=unread_state, projects=projects,
                 assignments=assignments, project_names=project_names)
    return roots_changed, changed_sids


def _apply_display_project(sid, task, cache):
    assignment = cache['assignments'].get(sid)
    project = cache['projects'].get(assignment.get('projectId')) if isinstance(assignment, dict) else None
    display = _display_project_name(task.get('cwd'), project, cache['project_names'])
    if task.get('project_name') == display:
        return False
    task['project_name'] = display
    return True


def refresh_display_metadata_once(board, *, now=None):
    """Refresh one bounded batch. Return whether to keep polling frequently."""
    from tatai.core.board import remove_session_row
    now = time.time() if now is None else now
    now_mono = time.monotonic()
    cache = getattr(board, '_codex_metadata_cache', None)
    if cache is None:
        cache = dict(changes=_SessionChanges(), eligible=set(), deferred=set(), transient={},
                     unread_state={}, projects={}, assignments={}, project_names={})
        board._codex_metadata_cache = cache
        board._codex_metadata_watermarks = {}
    watermarks = board._codex_metadata_watermarks
    eligible, transient = cache['eligible'], cache['transient']
    stamp = cache.get('stamp')
    project_roots_changed, changed_assignments = _load_metadata_projects(cache)
    state_changed = cache.get('stamp') != stamp
    changed = False
    active_work = False
    candidates = []
    needs_unread_sync = False
    with board.lock:
        sessions = board.sessions
        active_ids = _indexed_sessions(sessions, 'codex')
        dirty = cache['changes'].take(sessions)
        for sid in dict.fromkeys((*dirty, *eligible, *active_ids)):
            task = sessions.get(sid)
            if not task or not codex_task(task):
                eligible.discard(sid)
                watermarks.pop(sid, None)
                transient.pop(sid, None)
                continue
            created = task.get('created_at')
            if not isinstance(created, (int, float)):
                created = 0.0
            if not task.get('observed_by_board') and not task.get('created_by_board') and sid not in board.rollout_paths:
                transient.setdefault(sid, created)
            else:
                transient.pop(sid, None)
            last_activity = task.get('last_activity_at')
            if not isinstance(last_activity, (int, float)):
                last_activity = 0.0
            activity = _activity_at(task) or created
            has_title, has_cwd = bool(task.get('title')), bool(task.get('cwd'))
            wm = watermarks.get(sid)
            if wm is None:
                wm = watermarks[sid] = _MetadataWatermark(last_activity, has_title, has_cwd)
            active = _session_active(task)
            active_work |= active
            became_active = active and not wm.active
            wm.active = active
            recent = activity > 0 and activity >= now - _RECENT_SESSION_SECONDS
            advanced = last_activity > wm.last_activity_at
            missing = (not has_title or not has_cwd) and (
                wm.checked_at is None or (wm.has_title and not has_title) or (wm.has_cwd and not has_cwd)
            )
            if not (active or recent or advanced or missing):
                eligible.discard(sid)
                continue
            eligible.add(sid)
            interval = 20 if active else 60
            if now_mono >= wm.retry_at and (
                wm.checked_at is None or advanced or missing or became_active
                or now_mono - wm.checked_at >= interval
            ):
                candidates.append((activity, sid, task, last_activity))

        for sid in (sessions if project_roots_changed else changed_assignments):
            task = sessions.get(sid)
            if task and codex_task(task) and (task.get('cwd') or sid in changed_assignments):
                changed |= _apply_display_project(sid, task, cache)

        # A local read marker can advance without rewriting Codex's state.
        unread_ids = getattr(sessions, 'unread_session_ids', None)
        if not state_changed and callable(unread_ids):
            markers = getattr(board, 'read_markers', {})
            for sid in unread_ids('codex'):
                task = sessions.get(sid)
                if task and task.get('last_event') == 'browser_followup' and markers.get(sid, 0) >= (task.get('last_activity_at') or 0):
                    needs_unread_sync = True
                    break

    if (state_changed or needs_unread_sync or candidates) and cache['unread_state']:
        sync_codex_app_unread(board, state=cache['unread_state'])

    # Drain due rows skipped by the previous batch before repeating requests for busy rows.
    deferred = cache['deferred']
    batch = heapq.nlargest(MAX_METADATA_BATCH, candidates, key=lambda item: (item[1] in deferred, item[0]))
    batch.sort(key=lambda item: item[0], reverse=True)
    cache['deferred'] = {row[1] for row in candidates} - {row[1] for row in batch}
    stale = {}
    if batch:
        try:
            results = query_app_server([('thread/read', {'threadId': sid, 'includeTurns': False})
                                        for _, sid, _, _ in batch])
        except Exception:
            failed_at = time.monotonic()
            for _, sid, _, _ in batch:
                watermarks[sid].failed(failed_at)
            if changed:
                persist_observed(board)
            raise
        checked_at = time.monotonic()
        with board.lock:
            for index, (_, sid, task, last_activity) in enumerate(batch):
                if board.sessions is not sessions or sessions.get(sid) is not task or not codex_task(task):
                    continue
                wm = watermarks[sid]
                result = results[index] if index < len(results) else None
                thread = result.get('thread') if isinstance(result, dict) else None
                if not isinstance(thread, dict):
                    wm.failed(checked_at)
                    err = result.get('error') if isinstance(result, dict) else None
                    if (isinstance(err, str) and ('not loaded' in err.lower() or 'not found' in err.lower())
                            and not task.get('created_by_board') and sid not in board.rollout_paths):
                        stale[sid] = task
                    continue
                if thread.get('ephemeral') is True:
                    board.excluded_sessions.add(sid)
                    remove_session_row(sessions, sid, reason='codex_ephemeral_thread', source='codex.watch.refresh_display_metadata_once', excluded=True)
                    board.followups.pop(sid, None)
                    changed = True
                    continue
                name = clean_automatic_title(thread.get('name'))
                if name and name != task.get('title'):
                    task['title'] = name
                    changed = True
                cwd = thread.get('cwd')
                if isinstance(cwd, str) and cwd and cwd != task.get('cwd'):
                    task['cwd'] = cwd
                    changed = True
                changed |= _apply_display_project(sid, task, cache)
                updated = thread.get('updatedAt')
                if isinstance(updated, (int, float)):
                    current_activity = task.get('last_activity_at')
                    if ((not isinstance(current_activity, (int, float)) or updated > current_activity)
                            and not _background_activity_replay(task, updated)):
                        task['last_activity_at'] = updated
                        changed = True
                    last_activity = max(last_activity, updated)
                watermarks[sid] = _MetadataWatermark(
                    last_activity, bool(task.get('title')), bool(task.get('cwd')),
                    _session_active(task), checked_at,
                )

    prune = stale.keys() | {sid for sid, created in transient.items() if created < now - 180}
    for sid in prune:
        if _find_codex_rollout(board, sid) is not None:
            transient.pop(sid, None)
            continue
        with board.lock:
            task = board.sessions.get(sid)
            if (not task or not codex_task(task) or task.get('created_by_board')
                    or sid in board.rollout_paths):
                continue
            is_stale = (stale.get(sid) is task)
            if is_stale:
                board.excluded_sessions.add(sid)
            elif task.get('observed_by_board') or (task.get('created_at') or 0) >= now - 180:
                continue
            remove_session_row(sessions, sid, reason='codex_stale_missing_rollout' if is_stale else 'codex_transient_expired', source='codex.watch.refresh_display_metadata_once', excluded=is_stale)
            board.followups.pop(sid, None)
            transient.pop(sid, None)
            changed = True
    if changed:
        persist_observed(board)
    return bool(batch or active_work)


def refresh_display_metadata(board):
    """Use Codex's saved task names and local project labels for the sidebar."""
    while True:
        active = True
        try:
            active = refresh_display_metadata_once(board)
        except Exception as exc:
            with (paths.DATA_DIR / 'metadata.log').open('a') as output:
                output.write(f'{time.time():.0f} {type(exc).__name__}: {exc}\n')
        time.sleep(20 if active else 60)


TRAE_STALE_IDLE_SECONDS = 1800.0


def _trae_app_running():
    """Return True if a TRAE desktop app main process is running on macOS; None if undetermined."""
    import subprocess
    try:
        res = subprocess.run(
            ['pgrep', '-f', '/Applications/Trae[^/]*.app/Contents/MacOS/'],
            capture_output=True,
            text=True,
            timeout=2.0,
        )
        return res.returncode == 0
    except OSError:
        return None


def reconcile_observed_status(board):
    """A restored running record remains running until its original host is read."""
    with board.lock:
        sessions = board.sessions
        pending_ids = getattr(sessions, 'pending_session_ids', None)
        active_ids = getattr(sessions, 'active_session_ids', None)
        pending = [
            (sid, row.get('turn_id'), row.get('updated_at'))
            for sid in (pending_ids('codex') if callable(pending_ids) else sessions)
            if (row := sessions.get(sid)) and row.get('status') == 'running'
            and row.get('status_pending') and codex_task(row)
        ]
        running_trae = [
            (sid, row.get('updated_at'), _activity_at(row))
            for sid in (active_ids('trae') if callable(active_ids) else sessions)
            if (row := sessions.get(sid)) and row.get('status') == 'running' and row.get('provider') == 'trae'
        ]
    changed = False
    for sid, turn, updated in pending:
        try:
            native_session_idle(sid)
        except NativeUnavailable:
            continue
        with board.lock:
            current = board.sessions.get(sid)
            if (not current or not current.get('status_pending') or current.get('status') != 'running'
                    or current.get('turn_id') != turn or current.get('updated_at') != updated):
                continue
            current.update(status='completed', status_pending=False, last_event='host_idle_verified', updated_at=time.time())
            changed = True
    if running_trae:
        now = time.time()
        closed_trae_sids = set()
        try:
            import session_hosts
            for row in session_hosts.observed_sessions(include_prompt=False, provider='trae'):
                if row.get('provider') == 'trae' and row.get('open') == 0:
                    closed_trae_sids.add(row['session_id'])
        except Exception:
            session_hosts = None
        stale_trae_sids = {
            sid for sid, _, last_act in running_trae
            if sid not in closed_trae_sids and last_act > 0 and (now - last_act) >= TRAE_STALE_IDLE_SECONDS
        }
        remaining_trae = [sid for sid, _, _ in running_trae if sid not in closed_trae_sids and sid not in stale_trae_sids]
        trae_exited = (_trae_app_running() is False) if remaining_trae else False
        if closed_trae_sids or stale_trae_sids or trae_exited:
            changed_trae = False
            sids_to_close_db = []
            with board.lock:
                for sid, updated, _ in running_trae:
                    current = board.sessions.get(sid)
                    if not current or current.get('status') != 'running' or current.get('updated_at') != updated:
                        continue
                    if sid in closed_trae_sids:
                        current.update(status='completed', status_pending=False, last_event='host_turn_closed', updated_at=now)
                        changed_trae = True
                    elif sid in stale_trae_sids:
                        current.update(status='completed', status_pending=False, last_event='host_idle_timeout', updated_at=now)
                        changed_trae = True
                        sids_to_close_db.append(sid)
                    elif trae_exited:
                        current.update(status='completed', status_pending=False, last_event='host_exited', updated_at=now)
                        changed_trae = True
                        sids_to_close_db.append(sid)
            if sids_to_close_db and session_hosts is not None:
                for sid in sids_to_close_db:
                    try:
                        session_hosts.close_open_turns(sid)
                    except Exception:
                        pass
            if changed_trae:
                board.bump_event_seq()
                changed = True
    if changed:
        persist_observed(board)
    return bool(pending or running_trae)


def watch_observed_status(board):
    while True:
        active = True
        try:
            active = reconcile_observed_status(board)
        except Exception as exc:
            print('SessionBoard status verification unavailable: ' + str(exc)[:200], file=__import__('sys').stderr)
        time.sleep(10 if active else 20)


def retry_waiting_followups(board):
    """Retry only proven-unsent board requests against their original idle host."""
    with board.lock:
        pending = [(sid, state, state.get('bridge')) for sid, state in board.followups.items()
            if state.get('status') in {'waiting_relay', 'waiting_session'}
            and state.get('not_sent') is True and isinstance(state.get('bridge'), AppNativeBridge)]
    if not pending:
        return
    health = relay_health()
    if health.get('status') != 'ready' or health.get('app_connected') is not True:
        return
    for sid, state, bridge in pending:
        if not bridge.request_id or bridge.request_id != state.get('client_request_id'):
            continue
        try:
            native_session_idle(sid)
        except NativeUnavailable:
            continue
        with board.lock:
            current = board.followups.get(sid)
            if (current is not state or current.get('status') not in {'waiting_relay', 'waiting_session'}
                    or current.get('not_sent') is not True):
                continue
            current.update(status='starting', not_sent=False, error=None, updated_at=time.time())
            retry_req_id = current.get('client_request_id')
        if retry_req_id:
            followup_outbox.sync_from_followup(sid, retry_req_id, status='starting')
        try:
            bridge.start()
        except Exception as exc:
            board.update_followup(sid, status='waiting_relay', not_sent=True, error=str(exc)[:500])
