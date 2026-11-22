"""Background watchers that span hosts. For now only the Antigravity session sync: it starts the
cross-host dispatch when a session with a queued follow-up goes idle (plan section 3.2, C1), so it
cannot live in tatai.hosts.antigravity until the host adapter interface (M1-4) splits it."""
from pathlib import Path
import threading
import time

import antigravity_sessions
import cli_continuations
from confirmation_gate import pending_board_request
import session_hosts

from tatai import paths
from tatai.core.dispatch import dispatch_ready_cli_followups, mark_awaiting_confirmation
from tatai.core.followup_state import pending_cli_followups
from tatai.core.observed import persist_observed
from tatai.hosts.antigravity.state import _latest_antigravity_assistant_text, antigravity_stops, antigravity_waits


def sync_antigravity_sessions(board, gemini_home=None):
    """Discover existing and active Antigravity human conversations and sync summary metadata."""
    sessions, subagent_natives = antigravity_sessions.discover_sessions(gemini_home=gemini_home)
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

    child_ids = cli_continuations.all_child_ids()
    sidecar_idle_completions = []
    dispatch_queued = False
    for item in sessions:
        native_id = item['native_session_id']
        cwd = item.get('cwd')
        sid = session_hosts.register('antigravity', native_id, cwd)
        root_sid = cli_continuations.root_for_child(sid, 'antigravity') if sid in child_ids else None
        with board.lock:
            if sid in board.excluded_sessions:
                continue
            if item.get('transcript_path'):
                board.antigravity_transcripts[sid] = Path(item['transcript_path'])
            if root_sid:
                if board.sessions.pop(sid, None) is not None:
                    board.followups.pop(sid, None)
                    changed = True
                root_task = board.sessions.get(root_sid)
                if root_task:
                    if isinstance(item.get('last_turn_tokens'), int) and root_task.get('last_turn_tokens') != item['last_turn_tokens']:
                        root_task['last_turn_tokens'] = item['last_turn_tokens']
                        changed = True
                    if item.get('updated_at') and item['updated_at'] > root_task.get('last_activity_at', 0):
                        root_task['last_activity_at'] = item['updated_at']
                        root_task['updated_at'] = max(root_task.get('updated_at', 0), item['updated_at'])
                        changed = True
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
                    'last_activity_at': updated_at,
                    'status': 'running' if (item.get('running') or active_hook or active_bridge or sidecar_running) else 'completed',
                    'status_pending': False,
                    'observed_by_board': True,
                    'app_unread': False,
                }
                if item.get('prompt_at'):
                    row['prompt_at'] = item['prompt_at']
                if isinstance(item.get('last_turn_tokens'), int):
                    row['last_turn_tokens'] = item['last_turn_tokens']
                board.sessions[sid] = row
                changed = True
                continue
            summary_title = item.get('summary_title')
            if summary_title and current.get('title') != summary_title:
                current['title'] = summary_title
                changed = True
            if cwd and current.get('cwd') != cwd:
                current['cwd'] = cwd
                current['project_name'] = Path(cwd).name
                changed = True
            if isinstance(item.get('last_turn_tokens'), int) and current.get('last_turn_tokens') != item['last_turn_tokens']:
                current['last_turn_tokens'] = item['last_turn_tokens']
                changed = True
            if item.get('prompt_at') and item['prompt_at'] > current.get('prompt_at', 0):
                current['prompt_at'] = item['prompt_at']
                changed = True
            if item.get('updated_at') and item['updated_at'] > current.get('last_activity_at', 0):
                current['last_activity_at'] = item['updated_at']
                current['updated_at'] = max(current.get('updated_at', 0), item['updated_at'])
                changed = True
            recent_stop = current.get('last_event') == 'Stop' and (now - (current.get('updated_at') or 0)) < 5
            if current.get('status_pending') and item.get('idle') and not active_hook and not active_bridge and not sidecar_running:
                current.update(status='completed', status_pending=False, last_event='host_idle_verified')
                antigravity_stops(board).pop(sid, None)
                changed = True
            elif current.get('status') == 'completed' and (item.get('running') or active_cli_bridge) and not recent_stop:
                current.update(status='running', status_pending=False)
                changed = True
            elif (current.get('status') == 'running' and item.get('idle') and not active_hook
                  and not active_bridge and now - max(current.get('updated_at', 0), fstate.get('updated_at', 0) if sidecar_running else 0) > (8 if sidecar_running else 5)):
                current.update(status='completed', status_pending=False, app_unread=True)
                antigravity_stops(board).pop(sid, None)
                changed = True
                if sidecar_running:
                    sidecar_idle_completions.append((sid, native_id, item.get('transcript_path'), fstate.get('confirmation_stage')))
                if sid in pending_cli_followups(board):
                    dispatch_queued = True
    for sid, native_id, tpath, stage in sidecar_idle_completions:
        if stage == 'restating' and (pending_board_request(sid) or {}).get('phase') == 'restating':
            restatement = _latest_antigravity_assistant_text(board, sid, native_id=native_id, transcript_hint=tpath)
            awaiting = mark_awaiting_confirmation(sid, restatement)
            board.update_followup(sid, status='completed', confirmation_pending=awaiting)
        else:
            board.update_followup(sid, status='completed')
    if dispatch_queued:
        threading.Thread(target=dispatch_ready_cli_followups, args=(board,), daemon=True).start()
    if changed:
        persist_observed(board)
    return changed


def refresh_antigravity_metadata(board):
    while True:
        try:
            sync_antigravity_sessions(board)
        except Exception as exc:
            with (paths.DATA_DIR / 'metadata.log').open('a') as output:
                output.write(f'{time.time():.0f} antigravity: {type(exc).__name__}: {exc}\n')
        time.sleep(5)
