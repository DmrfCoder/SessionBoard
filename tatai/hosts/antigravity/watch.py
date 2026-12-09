"""Antigravity background session sync: discover human conversations, reconcile running/idle
state and return session IDs whose queued follow-ups are ready to dispatch.

This module stays strictly inside the host layer (backend-split-plan.md 3.1, C1):
it never imports cross-host dispatchers such as `tatai.core.dispatch`; instead
`tatai.core.watchers` calls it and launches `dispatch_ready_cli_followups` when
`dispatch_queued` is non-empty.
"""
from pathlib import Path
import time

import antigravity_sessions
import cli_continuations
from confirmation_gate import finish_board_restatement, pending_board_request
import observed_sessions
import session_hosts

from tatai.core.followup_state import pending_cli_followups
from tatai.core.observed import persist_observed
from tatai.hosts.antigravity.app import (
    _bind_antigravity_app_launch,
    prune_phantom_antigravity_launches,
    schedule_hide_background_conversation,
)
from tatai.hosts.antigravity.state import (
    _latest_antigravity_assistant_text,
    antigravity_launches,
    antigravity_sidecar,
    antigravity_stops,
    antigravity_waits,
)
from tatai.hosts.origins import apply_session_origin


COMPLETION_GRACE_SECONDS = 20
MID_TURN_IDLE_GRACE_SECONDS = 8.0
SIDECAR_UNREPLIED_IDLE_SECONDS = 45.0
SIDECAR_UNREPLIED_IDLE_POLLS = 3
_COMPLETION_EVENTS = frozenset({
    'Stop', 'team_turn_done', 'browser_followup', 'host_idle_verified', 'board_stopped', 'stopped_by_board',
})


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
        if effective_sub > (target.get('last_activity_at') or 0.0):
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


def sync_antigravity_sessions(board, gemini_home=None):
    """Discover existing and active Antigravity human conversations and sync summary metadata.

    Returns `(changed, dispatch_queued)` where `dispatch_queued` is the list of
    session IDs that just settled to idle while having a queued board follow-up.
    """
    sessions, subagent_natives = antigravity_sessions.discover_sessions(gemini_home=gemini_home)
    for bg_native in antigravity_sessions.drain_unarchived_background_ids():
        schedule_hide_background_conversation(bg_native, gemini_home=gemini_home)
    changed = False
    now = time.time()
    for sub_native in subagent_natives:
        sub_sid = session_hosts.canonical('antigravity', sub_native)
        with board.lock:
            if sub_sid not in board.excluded_sessions:
                board.excluded_sessions.add(sub_sid)
            if board.sessions.pop(sub_sid, None) is not None:
                board.followups.pop(sub_sid, None)
                changed = True

    from tatai.core import teams
    child_ids = cli_continuations.all_child_ids()
    sidecar = antigravity_sidecar(board)
    with board.lock:
        has_pending_app_launches = any(
            isinstance(info, dict)
            and info.get('transport') == 'app_sidecar'
            and (not info.get('session_id') or not info.get('bound_authoritative'))
            for info in antigravity_launches(board).values()
        )
    discovered_native_ids = {
        str(item.get('native_session_id') or '').lower()
        for item in sessions
        if item.get('native_session_id')
    }
    sidecar_idle_completions = []
    dispatch_queued = []
    view_markers = []
    for item in sessions:
        native_id = item['native_session_id']
        cwd = item.get('cwd')
        view_at = item.get('last_view_at')
        sid = session_hosts.register('antigravity', native_id, cwd)
        if has_pending_app_launches and item.get('transcript_path'):
            with board.lock:
                cur_for_launch = board.sessions.get(sid)
                needs_launch_match = cur_for_launch is None or not cur_for_launch.get('launch_id')
            if needs_launch_match:
                req_id = antigravity_sessions.first_board_request_id(item['transcript_path'])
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
                            if not item.get('archived'):
                                schedule_hide_background_conversation(native_id, gemini_home=gemini_home, force=True)
        root_sid = cli_continuations.root_for_child(sid, 'antigravity') if sid in child_ids else None
        team_root = teams.root_for_worker_session(sid)
        if not team_root and not teams.has_team_history(sid) and item.get('transcript_path'):
            checked = getattr(board, '_checked_team_worker_recovery', None)
            if checked is None:
                checked = set()
                setattr(board, '_checked_team_worker_recovery', checked)
            if sid not in checked:
                checked.add(sid)
                team_root = teams.recover_worker_from_transcript_file(
                    sid, 'antigravity', item['transcript_path'], native_session_id=native_id,
                )
        is_team_worker = bool(team_root and team_root != sid)
        if is_team_worker and not item.get('archived'):
            schedule_hide_background_conversation(native_id, gemini_home=gemini_home, force=True)
        with board.lock:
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
                from tatai.core import worktree_integrator

                if existing_row.get('worktree_deploy_source') or worktree_integrator.integrator_parent(board, sid):
                    existing_row.pop('is_team_worker', None)
                    changed = True
            if observed_sessions.is_ignored_background_session(
                existing_row,
                title=item.get('title'),
                extra_titles=(item.get('summary_title'),),
            ):
                board.excluded_sessions.add(sid)
                if board.sessions.pop(sid, None) is not None:
                    board.followups.pop(sid, None)
                    changed = True
                schedule_hide_background_conversation(native_id)
                continue
            read_markers = getattr(board, 'read_markers', None)
            activity_at = item.get('activity_at', item.get('updated_at'))
            if item.get('transcript_path'):
                board.antigravity_transcripts[sid] = Path(item['transcript_path'])
            if root_sid:
                if board.sessions.pop(sid, None) is not None:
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
                    if activity_at and activity_at > root_task.get('last_activity_at', 0):
                        root_task['last_activity_at'] = activity_at
                        root_task['updated_at'] = max(root_task.get('updated_at', 0), item['updated_at'])
                        changed = True
                    if root_task.get('status') == 'running' and _sync_subagent_fields(root_task, item):
                        changed = True
                    if isinstance(view_at, (int, float)) and view_at > (read_markers.get(root_sid, 0) if isinstance(read_markers, dict) else 0):
                        view_markers.append((root_sid, view_at))
                continue
            waits = antigravity_waits(board)
            active_hook = bool(waits.pending(sid, 'question'))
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
                    if antigravity_sessions.pending_desktop_question(item['transcript_path']):
                        row['desktop_awaiting_question'] = True
                apply_session_origin(row, transcript_path=item.get('transcript_path'), app_dir=item.get('app_dir'))
                _sync_subagent_fields(row, item)
                board.sessions[sid] = row
                if isinstance(view_at, (int, float)) and view_at > (read_markers.get(sid, 0) if isinstance(read_markers, dict) else 0):
                    view_markers.append((sid, view_at))
                changed = True
                continue
            if isinstance(view_at, (int, float)) and view_at > (read_markers.get(sid, 0) if isinstance(read_markers, dict) else 0):
                view_markers.append((sid, view_at))
            if apply_session_origin(current, transcript_path=item.get('transcript_path'), app_dir=item.get('app_dir')):
                changed = True
            summary_title = item.get('summary_title')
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
                can_resume = active_cli_bridge or has_newer_turn or (
                    not recent_stop and (
                        (activity_at or 0) > completed_at + 2.0
                        or not antigravity_sessions._transcript_tail_is_final_answer(
                            item.get('transcript_path') or board.antigravity_transcripts.get(sid)
                        )
                    )
                )
            if item.get('prompt_at') and item['prompt_at'] > current.get('prompt_at', 0):
                current['prompt_at'] = item['prompt_at']
                changed = True
            if activity_at and activity_at > current.get('last_activity_at', 0):
                current['last_activity_at'] = activity_at
                current['updated_at'] = max(current.get('updated_at', 0), item['updated_at'])
                changed = True
            streaks = _idle_streaks(board)
            idle_verified = bool(
                item.get('idle')
                and not item.get('status_unknown')
                and not item.get('running')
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
                started = current.pop('turn_started_at', None)
                if isinstance(item.get('last_turn_duration_ms'), int):
                    current['last_turn_duration_ms'] = item['last_turn_duration_ms']
                elif isinstance(started, (int, float)):
                    current['last_turn_duration_ms'] = max(0, round((now - started) * 1000))
                current.pop('current_turn_tokens', None)
                current.pop('current_turn_usage', None)
                current.update(status='completed', status_pending=False, last_event='host_idle_verified',
                               updated_at=now, completed_at=now)
                antigravity_stops(board).pop(sid, None)
                streaks.pop(sid, None)
                changed = True
                if sid in pending_cli_followups(board):
                    dispatch_queued.append(sid)
            elif can_resume:
                current.pop('completed_at', None)
                current.update(status='running', status_pending=False)
                if not current.get('turn_started_at'):
                    current['turn_started_at'] = item.get('turn_started_at') or item.get('prompt_at') or now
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
                    if not can_converge:
                        if not sidecar_running:
                            streaks.pop(sid, None)
                            can_converge = (now - float(current.get('updated_at') or 0) > 5)
                        else:
                            submitted_at = float(fstate.get('submitted_at') or fstate.get('updated_at') or 0.0)
                            last_touch = max(
                                float(current.get('updated_at') or 0.0),
                                float(fstate.get('updated_at') or 0.0),
                                submitted_at,
                            )
                            tail_awaiting = bool(item.get('tail_awaiting_reply'))
                            tail_final = bool(item.get('tail_is_final_answer'))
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
                                and (tail_awaiting or is_team_sidecar)
                            )
                            if not needs_unreplied_guard:
                                streaks.pop(sid, None)
                                elapsed_base = max(
                                    float(current.get('updated_at') or 0.0),
                                    float(fstate.get('updated_at') or 0.0),
                                )
                                can_converge = (now - elapsed_base > 8)
                            else:
                                activity_val = float(activity_at or 0.0)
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
                                    and (now - last_touch) > SIDECAR_UNREPLIED_IDLE_SECONDS
                                )
                    if can_converge:
                        streaks.pop(sid, None)
                        from tatai.core import team_orchestrator
                        if team_orchestrator.is_team_run_active(sid):
                            current.update(worker_status='completed', updated_at=now, last_activity_at=now)
                            antigravity_stops(board).pop(sid, None)
                            changed = True
                            if sidecar_running:
                                sidecar_idle_completions.append((sid, native_id, item.get('transcript_path'), fstate.get('confirmation_stage')))
                        else:
                            started = current.pop('turn_started_at', None)
                            if isinstance(item.get('last_turn_duration_ms'), int):
                                current['last_turn_duration_ms'] = item['last_turn_duration_ms']
                            elif isinstance(started, (int, float)):
                                current['last_turn_duration_ms'] = max(0, round((now - started) * 1000))
                            current.pop('current_turn_tokens', None)
                            current.pop('current_turn_usage', None)
                            current.pop('desktop_awaiting_question', None)
                            current.update(status='completed', status_pending=False, app_unread=True, last_event='host_idle_verified',
                                           updated_at=now, completed_at=now)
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
                    changed = True
                if isinstance(item.get('last_turn_tokens'), int) and current.get('current_turn_tokens') != item['last_turn_tokens']:
                    current['current_turn_tokens'] = item['last_turn_tokens']
                    changed = True
                if isinstance(item.get('last_turn_usage'), dict) and current.get('current_turn_usage') != item['last_turn_usage']:
                    current['current_turn_usage'] = dict(item['last_turn_usage'])
                    changed = True
                if not active_hook and not active_cli_bridge and item.get('transcript_path'):
                    pq = antigravity_sessions.pending_desktop_question(item['transcript_path'])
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
                elif active_cli_bridge and current.get('desktop_awaiting_question'):
                    current.pop('desktop_awaiting_question', None)
                    changed = True
            else:
                streaks.pop(sid, None)
                current.pop('current_turn_tokens', None)
                current.pop('current_turn_usage', None)
                answered_step = current.get('answered_desktop_question_step')
                if answered_step is not None and item.get('transcript_path'):
                    pq = antigravity_sessions.pending_desktop_question(item['transcript_path'])
                    if not pq or pq.get('step_index') != answered_step:
                        current.pop('answered_desktop_question_step', None)
                elif answered_step is not None:
                    current.pop('answered_desktop_question_step', None)
                if 'desktop_awaiting_question' in current:
                    current.pop('desktop_awaiting_question', None)
                    changed = True
            if _sync_subagent_fields(current, item):
                changed = True
    with board.lock:
        phantom_sids = prune_phantom_antigravity_launches(
            board.sessions,
            has_transcript=lambda nid: (
                (isinstance(nid, str) and nid.lower() in discovered_native_ids)
                or antigravity_sessions.find_transcript(nid, gemini_home=gemini_home) is not None
            ),
        )
        if phantom_sids:
            mark_deleted = getattr(board, 'mark_observed_deleted', None)
            for psid in phantom_sids:
                board.sessions.pop(psid, None)
                board.followups.pop(psid, None)
            if callable(mark_deleted):
                mark_deleted(*phantom_sids)
            changed = True
    if view_markers:
        advance = getattr(board, 'advance_read_marker', None)
        if callable(advance):
            for target_sid, view_at in view_markers:
                if advance(target_sid, view_at):
                    changed = True
        else:
            with board.lock:
                rm = getattr(board, 'read_markers', None)
                if isinstance(rm, dict):
                    for target_sid, view_at in view_markers:
                        if view_at > rm.get(target_sid, 0):
                            rm[target_sid] = float(view_at)
                            changed = True
    for sid, native_id, tpath, stage in sidecar_idle_completions:
        if stage == 'restating' and (pending_board_request(sid) or {}).get('phase') == 'restating':
            restatement = _latest_antigravity_assistant_text(board, sid, native_id=native_id, transcript_hint=tpath)
            awaiting = finish_board_restatement(sid, summary=restatement if isinstance(restatement, str) else '')
            board.update_followup(sid, status='completed', confirmation_pending=awaiting)
        else:
            board.update_followup(sid, status='completed')
    if changed:
        persist_observed(board)
        _notify_events(board)
    return changed, dispatch_queued
