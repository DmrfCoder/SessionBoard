"""Claude state the board keeps per session: hook waits, stop requests, preferences, restored
follow-up tracking, the status shown in /health, and the effort a session ran at."""
import claude_followups as claude_queue
import claude_sessions
import cli_continuations
from confirmation_gate import pending_board_request
import observed_sessions

from tatai import paths
from tatai.core.observed import persist_observed
from tatai.core.prompts import editable_prompt


def claude_waits(board):
    waits = getattr(board, 'claude_waits', None)
    if waits is None:
        waits = board.claude_waits = claude_queue.Waits()
    return waits


def claude_stops(board):
    """Sessions whose running turn the person asked to stop: {session_id: requested_at}."""
    stops = getattr(board, 'claude_stop_requests', None)
    if stops is None:
        stops = board.claude_stop_requests = {}
    return stops


def claude_prefs(board):
    prefs = getattr(board, 'claude_prefs', None)
    if prefs is None:
        prefs = board.claude_prefs = claude_queue.Preferences(paths.DATA_DIR / 'claude-prefs.json')
    return prefs


def restore_claude_followup(board, session_id):
    """Rebuild request tracking from our durable queue while holding board.lock."""
    state = board.followups.get(session_id)
    if state is not None:
        return state
    item = claude_queue.latest_request(session_id)
    if item is None:
        return None
    pending = pending_board_request(session_id) or {}
    phase = pending.get('phase')
    status = {'queued': 'waiting_session', 'delivered': 'running', 'completed': 'completed',
              'canceled': 'canceled', 'uncertain': 'failed', 'moved': 'moved'}[item['state']]
    state = {'provider': 'claude', 'status': status, 'client_request_id': item['request_id'],
             'submitted_at': item['created_at'], 'updated_at': item['updated_at'],
             'original_prompt': editable_prompt(pending.get('prompt', item['prompt'])), 'approval': None,
             'confirmation_stage': 'restating' if phase in {'restating', 'awaiting'} else
                                   'executing' if phase == 'approved' else None,
             'confirmation_pending': phase == 'awaiting',
             'error': ('投递结果不确定：请在 Claude App 核对，系统已停止重发'
                       if item['state'] == 'uncertain' else item.get('error'))}
    if item['state'] == 'moved':
        state.update(moved_to=item.get('answer'), notice='原会话已收不到追问，这条追问已转到同一项目下的新会话处理。')
    board.followups[session_id] = state
    return state


def claude_status(board):
    child_ids = cli_continuations.all_child_ids()
    with board.lock:
        count = sum(1 for task in board.sessions.values()
                    if task.get('provider') == 'claude' and task.get('session_id') not in child_ids)
    return {'provider': 'claude', 'transport': 'cli+hooks', 'status': 'hooks_observed' if count else 'not_connected',
            'sessions': count, 'followup': True}


def backfill_claude_effort(board, limit=4):
    """Claude sessions missing a valid model or effort learn them from their transcript,
    a few per background pass, once each, so the picker can show real values instead of "默认" or synthetic."""
    if limit <= 0:
        return
    with board.lock:
        probed = vars(board).setdefault('effort_probed', set())
        sessions = board.sessions
        revision_fn = getattr(sessions, 'mutation_revision', None)
        revision = (id(sessions), revision_fn(), len(probed)) if callable(revision_fn) else None
        if revision is not None and revision == getattr(board, '_effort_scan_revision', None):
            return
        todo = []
        for sid, task in sessions.items():
            if (sid not in probed and task.get('provider') == 'claude'
                    and (not task.get('effort') or not observed_sessions.clean_model_name(task.get('model')))):
                todo.append((sid, task.get('native_session_id')))
                if len(todo) == limit:
                    break
        if not todo:
            board._effort_scan_revision = revision
            return
        transcripts = getattr(board, 'claude_transcripts', {})
        hints = {sid: transcripts.get(sid) for sid, _ in todo}
        probed.update(sid for sid, _ in todo)
    changed = False
    for sid, orig_native in todo:
        active_native = cli_continuations.active_native_id(sid, orig_native)
        path = claude_sessions.find_transcript(active_native, hints.get(sid)) if active_native else None
        stats = claude_sessions.turn_stats(path) if path else {}
        found_model = observed_sessions.clean_model_name(stats.get('model'))
        found_effort = stats.get('effort')
        if (not found_model or not found_effort) and orig_native and active_native != orig_native:
            root_path = claude_sessions.find_transcript(orig_native, hints.get(sid))
            root_stats = claude_sessions.turn_stats(root_path) if root_path else {}
            if not found_model:
                found_model = observed_sessions.clean_model_name(root_stats.get('model'))
            if not found_effort:
                found_effort = root_stats.get('effort')
        with board.lock:
            task = board.sessions.get(sid)
            if task is None:
                continue
            if not observed_sessions.clean_model_name(task.get('model')):
                if found_model:
                    if task.get('model') != found_model:
                        task['model'] = found_model
                        changed = True
                elif 'model' in task:
                    task.pop('model', None)
                    changed = True
            if found_effort and not task.get('effort'):
                task['effort'] = found_effort
                changed = True
    if changed:
        persist_observed(board)
