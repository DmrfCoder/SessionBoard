"""The board's change signal: a cheap stamp per session and one shared poller that wakes event streams.

board_signature reads the Claude and Antigravity wait queues and the
Antigravity transport state directly; the host adapter interface (M1-4) will
let each host contribute its part instead.
"""
import hashlib
import json
from pathlib import Path
import time

import antigravity_sessions
import claude_sessions
import cli_continuations
import followup_outbox

from tatai.core.approvals.store import ApprovalStore
from tatai.core.hook_spool import replay_pending_spool
from tatai.core.permissions import PermissionSettings
from tatai.hosts.antigravity.state import antigravity_sidecar, antigravity_waits, get_antigravity_transport_mode
from tatai.hosts.claude.state import claude_waits


def _raw_host_stamp(board, task, *, continuations=None):
    session_id = task.get('session_id')
    provider = task.get('provider', 'codex')
    paths = []
    if provider == 'claude':
        p = claude_sessions.known_transcript(task.get('native_session_id'),
                                             getattr(board, 'claude_transcripts', {}).get(session_id))
        if p is not None:
            paths.append(p)
    elif provider == 'antigravity':
        p = antigravity_sessions.known_transcript(task.get('native_session_id'),
                                                  getattr(board, 'antigravity_transcripts', {}).get(session_id))
        if p is not None:
            paths.append(p)
    elif provider == 'codex':
        p = getattr(board, 'rollout_paths', {}).get(session_id)
        if p is not None:
            paths.append(p)
    if session_id:
        cont = continuations.get(session_id) if continuations is not None else cli_continuations.get(session_id)
    else:
        cont = None
    if cont:
        seen_cli = set()
        for seg in cont.get('cli_chain') or []:
            cid = seg.get('cli_id')
            if not cid or cid in seen_cli:
                continue
            seen_cli.add(cid)
            csid = seg.get('child_session_id')
            cp = None
            if provider == 'claude':
                cp = claude_sessions.find_transcript(cid, getattr(board, 'claude_transcripts', {}).get(csid))
            elif provider == 'antigravity':
                cp = antigravity_sessions.find_transcript(cid, getattr(board, 'antigravity_transcripts', {}).get(csid))
            elif provider == 'codex':
                cp = getattr(board, 'rollout_paths', {}).get(cid)
            if cp is not None:
                paths.append(cp)
    sizes = []
    for path in paths:
        try:
            sizes.append(str(Path(path).stat().st_size))
        except OSError:
            continue
    return '+'.join(sizes) if sizes else 't%s' % task.get('last_activity_at', task.get('updated_at', 0))


def content_stamp(board, task, *, continuations=None, outbox_stamps=None, team_flags=None):
    """Cheap marker of a session's conversation, including any bound CLI continuation files."""
    session_id = task.get('session_id')
    from tatai.core import teams
    if team_flags is not None:
        team_ids, history_ids, single_targets = team_flags
        is_team = bool(session_id and session_id in team_ids)
        has_history = bool(session_id and session_id in history_ids)
        target = single_targets.get(session_id) if session_id else None
    else:
        is_team = bool(session_id and teams.is_team_session(session_id))
        has_history = None
        target = None
    if is_team:
        tstamp = teams.ledger_stamp(session_id)
        tinfo = teams.get_team_session(session_id)
        wsid = (tinfo['state'] if tinfo else {}).get('active_worker_sid')
        wpart = ''
        if task.get('provider') == 'antigravity' and wsid != session_id:
            wpart = ':' + _raw_host_stamp(board, task, continuations=continuations)
        if wsid:
            wtask = task if wsid == session_id else getattr(board, 'sessions', {}).get(wsid)
            if isinstance(wtask, dict):
                wpart += ':' + _raw_host_stamp(board, wtask, continuations=continuations)
        outbox_part = (
            followup_outbox.format_session_stamp(outbox_stamps.get(session_id))
            if outbox_stamps is not None else followup_outbox.session_stamp(session_id)
        )
        return f"{tstamp}:{task.get('status', '')}{wpart}" + (f':o{outbox_part}' if outbox_part else '')
    if team_flags is None:
        target = teams.resolve_single_model_target(session_id) if session_id else None
    native_task = (getattr(board, 'sessions', {}).get(target) or {}) if target and target != session_id else task
    marker = _raw_host_stamp(board, native_task, continuations=continuations) if native_task else ''
    if session_id and (has_history if has_history is not None else teams.has_team_history(session_id)):
        marker = f'{teams.ledger_stamp(session_id)}:{marker}'
    base = '%s:%s' % (marker, native_task.get('status', ''))
    if session_id:
        outbox_sid = target or session_id
        outbox_part = (
            followup_outbox.format_session_stamp(outbox_stamps.get(outbox_sid))
            if outbox_stamps is not None else followup_outbox.session_stamp(outbox_sid)
        )
    else:
        outbox_part = ''
    return f'{base}:o{outbox_part}' if outbox_part else base


def board_signature(board):
    """Everything a watching browser should react to at once: conversations, states, waits."""
    from tatai.core import teams
    continuations = cli_continuations.all_continuations()
    outbox_stamps = followup_outbox.unlanded_stamps()
    team_flags = teams.runtime_flags()
    with board.lock:
        custom_titles = getattr(board, 'custom_titles', None) or {}
        read_markers = getattr(board, 'read_markers', None) or {}
        archived_sessions = getattr(board, 'archived_sessions', None) or {}
        rows = sorted([
            sid,
            task.get('status'),
            task.get('endpoint'),
            task.get('last_activity_at'),
            task.get('subagent_activity_at'),
            task.get('active_subagents'),
            bool(task.get('app_unread')),
            read_markers.get(sid, 0),
            archived_sessions.get(sid),
            custom_titles.get(sid),
            content_stamp(
                board,
                task,
                continuations=continuations,
                outbox_stamps=outbox_stamps,
                team_flags=team_flags,
            ),
            (getattr(board, 'followups', {}).get(sid) or {}).get('status'),
            (getattr(board, 'followups', {}).get(sid) or {}).get('stopped'),
            (getattr(board, 'followups', {}).get(sid) or {}).get('error'),
            (getattr(board, 'followups', {}).get(sid) or {}).get('client_request_id'),
            (getattr(board, 'followups', {}).get(sid) or {}).get('dismissed'),
        ] for (sid, task) in board.sessions.items())
    waits = [claude_waits(board).signature(), antigravity_waits(board).signature()]
    outbox_sig = (
        '|'.join(
            f'{sid}={cnt}:{upd:.6f}:{dig}'
            for sid, (cnt, upd, dig) in sorted(outbox_stamps.items())
        )
        if outbox_stamps else ''
    )
    agy_sig = [get_antigravity_transport_mode(), antigravity_sidecar(board).is_connected()]
    approvals = getattr(board, 'approvals', None)
    approvals_sig = getattr(approvals, '_seq', 0) if isinstance(approvals, ApprovalStore) else 0
    perms = getattr(board, 'permissions', None)
    perms_sig = getattr(perms, 'revision', 0) if isinstance(perms, PermissionSettings) else 0
    ui_prefs = getattr(board, 'ui_preferences', None)
    ui_prefs_sig = int(ui_prefs.get('computer_order_updated_at') or 0) if isinstance(ui_prefs, dict) else 0
    return hashlib.sha1(json.dumps([rows, waits, outbox_sig, agy_sig, approvals_sig, perms_sig, ui_prefs_sig], default=str).encode('utf-8')).hexdigest()[:16]


EVENT_INTERVAL = 0.5
SPOOL_REPLAY_INTERVAL = 2.0


def watch_board_events(board, interval=EVENT_INTERVAL, rounds=None):
    """One shared poller bumps board.event_seq when anything visible changes; streams only wait on it."""
    last = None
    last_spool = 0.0
    while rounds is None or rounds > 0:
        now_mono = time.monotonic()
        if last_spool == 0.0 or (now_mono - last_spool) >= SPOOL_REPLAY_INTERVAL:
            last_spool = now_mono
            try:
                replay_pending_spool(board)
            except Exception:
                pass
        try:
            signature = board_signature(board)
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
