"""Background work for Codex sessions: following the rollout files of open App tasks, the App's task
names and project labels, settling restored running tasks against the App, and resending board
follow-ups that provably never reached the App's relay."""
from datetime import date, datetime
import json
import os
from pathlib import Path
import time

from app_native_bridge import AppNativeBridge, NativeUnavailable, native_session_idle, relay_health
from app_server_bridge import query_app_server
import cli_continuations
import followup_outbox
import project_groups

from tatai import paths
from tatai.core.ids import SESSION_ID_RE
from tatai.core.observed import persist_observed
from tatai.core.prompts import clean_automatic_title
from tatai.hosts.codex.app import app_unread_ids, codex_task
from tatai.hosts.codex.transcript import _find_codex_rollout, is_subagent_meta, rollout_time, rollout_title, update_codex_context_stats
from tatai.hosts.origins import apply_session_origin


_FULL_ROLLOUT_SWEEP_INTERVAL = 30.0
_RECENT_DATE_DAYS = 7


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
    last_full = float(state.get('last_full_scan_at') or 0.0)
    full_sweep = last_full == 0.0 or (now_mono - last_full) >= _FULL_ROLLOUT_SWEEP_INTERVAL
    dir_mtimes = state.setdefault('dir_mtimes', {})
    cutoff_ts = min(time.time(), float(board.observed_since or time.time())) - _RECENT_DATE_DAYS * 86400.0
    try:
        cutoff_ord = datetime.fromtimestamp(cutoff_ts).date().toordinal()
    except (OSError, OverflowError, ValueError):
        cutoff_ord = 0

    candidates = []
    seen_paths = set()

    def consider(path_obj, st, sid):
        pstr = str(path_obj)
        if pstr in seen_paths:
            return
        seen_paths.add(pstr)
        offset = offsets.get(path_obj, 0)
        if st.st_mtime < board.observed_since or st.st_size == offset:
            return
        candidates.append((st.st_mtime_ns, pstr, path_obj, st, sid))

    # Fast scan via os.scandir: skip unchanged historical YYYY/MM(/DD) folders between full sweeps.
    stack = [str(sessions_dir)]
    while stack:
        cur = stack.pop()
        try:
            cur_mtime = os.stat(cur).st_mtime_ns
        except OSError:
            dir_mtimes.pop(cur, None)
            continue
        dir_changed = dir_mtimes.get(cur) != cur_mtime
        if not full_sweep and not dir_changed and cutoff_ord > 0 and _is_stale_date_dir(sessions_dir, cur, cutoff_ord):
            continue
        dir_mtimes[cur] = cur_mtime
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            sub = entry.path
                            if not full_sweep and cutoff_ord > 0 and _is_stale_date_dir(sessions_dir, sub, cutoff_ord):
                                try:
                                    sub_mtime = entry.stat(follow_symlinks=False).st_mtime_ns
                                except OSError:
                                    continue
                                if dir_mtimes.get(sub) == sub_mtime:
                                    continue
                            stack.append(sub)
                        else:
                            match = SESSION_ID_RE.search(entry.name)
                            if not match:
                                continue
                            st = entry.stat(follow_symlinks=False)
                            consider(Path(entry.path), st, match.group(1))
                    except OSError:
                        continue
        except OSError:
            continue

    if full_sweep:
        state['last_full_scan_at'] = now_mono
    else:
        # Always stat known tracked/active rollout paths even if they live in an older date folder.
        with board.lock:
            tracked = list(board.rollout_paths.items())
        for sid, p in tracked:
            if not p or str(p) in seen_paths:
                continue
            path_obj = Path(p)
            try:
                st = path_obj.stat()
            except OSError:
                continue
            consider(path_obj, st, sid)

    return candidates


def poll_rollouts_once(board, offsets=None, active_turns=None, stats_by_session=None):
    """Run one incremental rollout scan pass across `paths.SESSIONS_DIR`."""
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
        team_root = None
        if not root_for_codex:
            team_root = teams.root_for_worker_session(session_id)
            if not team_root and not teams.has_team_history(session_id):
                checked = getattr(board, '_checked_team_worker_recovery', None)
                if checked is None:
                    checked = set()
                    setattr(board, '_checked_team_worker_recovery', checked)
                if session_id not in checked:
                    checked.add(session_id)
                    team_root = teams.recover_worker_from_transcript_file(
                        session_id, 'codex', path, native_session_id=session_id,
                    )
        is_team_worker = bool(team_root and team_root != session_id)
        stats = stats_by_session.setdefault(session_id, {})
        latest_activity = None
        with board.lock:
            board.rollout_paths[session_id] = path
            if root_for_codex:
                board.sessions.pop(session_id, None)
            elif is_team_worker and session_id in board.sessions:
                board.sessions[session_id]['is_team_worker'] = True
            elif not is_team_worker and session_id in board.sessions and board.sessions[session_id].get('is_team_worker'):
                from tatai.core import worktree_integrator

                if worktree_integrator.integrator_parent(board, session_id):
                    board.sessions[session_id].pop('is_team_worker', None)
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
                        board.sessions.pop(session_id, None)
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
                    stats.pop('turn_baseline_tokens', None)
                    stats.pop('turn_baseline_usage', None)
                    stats.pop('turn_started_at', None)
                    stats.pop('current_turn_tokens', None)
                    stats.pop('current_turn_usage', None)
            if when < board.observed_since:
                continue
            latest_activity = max(latest_activity or 0, when)
            if root_for_codex:
                continue
            if kind == 'event_msg':
                event = payload.get('type')
                turn_id = payload.get('turn_id')
                if event == 'task_started':
                    active_turns[session_id] = turn_id
                if event in {'task_started', 'task_complete', 'turn_aborted'}:
                    board.record_rollout_event(session_id, event, when, turn_id)
            elif kind == 'response_item' and payload.get('type') == 'message' and (payload.get('role') == 'user'):
                if session_id in active_turns:
                    board.record_rollout_event(session_id, 'user_message', when, active_turns[session_id], rollout_title(payload))
        with board.lock:
            target_sid = root_for_codex or session_id
            task = board.sessions.get(target_sid)
            if task:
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
                if latest_activity is not None:
                    task['last_activity_at'] = max(task.get('last_activity_at', 0), latest_activity)
    sync_codex_app_unread(board)
    if changed:
        persist_observed(board)


def watch_rollouts(board):
    """Observe new turns in already-open App tasks whose hooks predate install."""
    offsets = {}
    active_turns = {}
    stats_by_session = {}
    while True:
        try:
            poll_rollouts_once(board, offsets=offsets, active_turns=active_turns, stats_by_session=stats_by_session)
        except Exception as exc:
            with (paths.DATA_DIR / 'watcher.log').open('a') as output:
                output.write(f'{time.time():.0f} {type(exc).__name__}: {exc}\n')
        time.sleep(2)


def sync_codex_app_unread(board, state=None):
    """Sync Codex Desktop App's persisted unread IDs into board tasks within 2 seconds."""
    cache = getattr(board, '_codex_read_cache', None)
    if not isinstance(cache, dict):
        cache = {'stamp': None, 'prev_unread': None}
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
    prev_unread = cache.get('prev_unread')
    newly_cleared = (prev_unread - unread_ids) if isinstance(prev_unread, set) else set()
    cache['prev_unread'] = set(unread_ids)
    changed = False
    markers_to_advance = []
    with board.lock:
        read_markers = getattr(board, 'read_markers', None)
        for (session_id, task) in board.sessions.items():
            if not codex_task(task):
                continue
            cleared_in_app = session_id in newly_cleared
            seen_marker = read_markers.get(session_id, 0) if isinstance(read_markers, dict) else 0
            keep_fork_unread = (
                not cleared_in_app
                and task.get('app_unread')
                and task.get('last_event') == 'browser_followup'
                and task.get('last_activity_at', 0) > seen_marker
            )
            next_unread = True if keep_fork_unread else (session_id in unread_ids)
            if bool(task.get('app_unread')) != bool(next_unread):
                task['app_unread'] = next_unread
                changed = True
            if cleared_in_app:
                seen_at = task.get('last_activity_at', task.get('updated_at', 0))
                if isinstance(seen_at, (int, float)) and seen_at > seen_marker:
                    markers_to_advance.append((session_id, seen_at))
    advance = getattr(board, 'advance_read_marker', None)
    if callable(advance):
        for (sid, seen_at) in markers_to_advance:
            if advance(sid, seen_at):
                changed = True
    elif markers_to_advance:
        with board.lock:
            rm = getattr(board, 'read_markers', None)
            if isinstance(rm, dict):
                for (sid, seen_at) in markers_to_advance:
                    rm[sid] = max(rm.get(sid, 0), float(seen_at))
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


def refresh_display_metadata(board):
    """Use Codex's saved task names and local project labels for the sidebar."""
    while True:
        try:
            changed = False
            with board.lock:
                session_ids = [sid for (sid, task) in board.sessions.items() if codex_task(task)]
            if session_ids:
                try:
                    state = json.loads(paths.GLOBAL_STATE.read_text(encoding='utf-8'))
                except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                    state = {}
                projects = state.get('local-projects') or {}
                assignments = state.get('thread-project-assignments') or {}
                project_names = {
                    root: project['name']
                    for project in projects.values()
                    if isinstance(project, dict) and project.get('name')
                    for root in project.get('rootPaths') or ()
                    if isinstance(root, str)
                }
                sync_codex_app_unread(board, state=state)
                results = query_app_server([('thread/read', {'threadId': sid, 'includeTurns': False}) for sid in session_ids])
                stale_ephemeral_candidates = []
                with board.lock:
                    for (session_id, result) in zip(session_ids, results):
                        task = board.sessions.get(session_id)
                        if not task:
                            continue
                        err_msg = result.get('error') if isinstance(result, dict) else None
                        thread = (result.get('thread') if isinstance(result, dict) else None) or {}
                        if thread.get('ephemeral') is True:
                            board.excluded_sessions.add(session_id)
                            board.sessions.pop(session_id, None)
                            board.followups.pop(session_id, None)
                            changed = True
                            continue
                        if (
                            isinstance(err_msg, str)
                            and ('not loaded' in err_msg.lower() or 'not found' in err_msg.lower())
                            and not task.get('created_by_board')
                            and session_id not in board.rollout_paths
                        ):
                            stale_ephemeral_candidates.append(session_id)
                            continue
                        thread = result.get('thread') or {}
                        name = clean_automatic_title(thread.get('name'))
                        if name and task.get('title') != name:
                            task['title'] = name
                            changed = True
                        cwd = thread.get('cwd') or task.get('cwd')
                        if isinstance(cwd, str) and task.get('cwd') != cwd:
                            task['cwd'] = cwd
                            changed = True
                        assignment = assignments.get(session_id) or {}
                        project = projects.get(assignment.get('projectId'))
                        display_project = _display_project_name(cwd, project, project_names)
                        if task.get('project_name') != display_project:
                            task['project_name'] = display_project
                            changed = True
                        updated_at = thread.get('updatedAt')
                        if isinstance(updated_at, (int, float)):
                            next_act = max(task.get('last_activity_at', 0), updated_at)
                            if task.get('last_activity_at') != next_act:
                                task['last_activity_at'] = next_act
                                changed = True
                for session_id in stale_ephemeral_candidates:
                    if _find_codex_rollout(board, session_id) is not None:
                        continue
                    with board.lock:
                        task = board.sessions.get(session_id)
                        if task and not task.get('created_by_board') and session_id not in board.rollout_paths:
                            board.excluded_sessions.add(session_id)
                            board.sessions.pop(session_id, None)
                            board.followups.pop(session_id, None)
                            changed = True
            cutoff = time.time() - 180
            with board.lock:
                transient_ids = [sid for (sid, task) in board.sessions.items() if not task.get('observed_by_board') and not task.get('created_by_board') and codex_task(task) and (task.get('created_at', 0) < cutoff) and (sid not in board.rollout_paths)]
            for session_id in transient_ids:
                if _find_codex_rollout(board, session_id) is not None:
                    continue
                with board.lock:
                    task = board.sessions.get(session_id)
                    if task and (not task.get('observed_by_board')) and (not task.get('created_by_board')) and (task.get('created_at', 0) < cutoff) and (session_id not in board.rollout_paths):
                        board.sessions.pop(session_id, None)
                        board.followups.pop(session_id, None)
                        changed = True
            if changed:
                persist_observed(board)
        except Exception as exc:
            with (paths.DATA_DIR / 'metadata.log').open('a') as output:
                output.write(f'{time.time():.0f} {type(exc).__name__}: {exc}\n')
        time.sleep(20)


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
        pending = [(sid, row.get('turn_id'), row.get('updated_at')) for sid, row in board.sessions.items()
            if row.get('status') == 'running' and row.get('status_pending') and codex_task(row)]
        running_trae = [
            (sid, row.get('updated_at'), max(float(row.get('last_activity_at') or 0), float(row.get('updated_at') or 0)))
            for sid, row in board.sessions.items()
            if row.get('status') == 'running' and row.get('provider') == 'trae'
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
            for row in session_hosts.observed_sessions(include_prompt=False):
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


def watch_observed_status(board):
    while True:
        try:
            reconcile_observed_status(board)
        except Exception as exc:
            print('SessionBoard status verification unavailable: ' + str(exc)[:200], file=__import__('sys').stderr)
        time.sleep(10)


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
