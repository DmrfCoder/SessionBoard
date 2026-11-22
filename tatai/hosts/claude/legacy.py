"""Retired Claude delivery paths, kept until a cleanup task deletes them (docs/status/host-matrix.md G14).

The running board no longer calls any of these: they belong to the earlier
design that queued board follow-ups for the Claude Stop hook, reopened idle
Claude App sessions and handed unreachable ones to a new terminal session.
Their tests still pin the behaviour. See docs/design/backend-split-plan.md,
appendix A.
"""
import os
from pathlib import Path
import re
import time
import uuid

import claude_app_wake
import claude_followups as claude_queue
import claude_launch
import claude_sessions
import session_hosts

from tatai import paths
from tatai.core.prompts import editable_prompt
from tatai.hosts.claude.state import claude_prefs, claude_waits

CLAUDE_UNSUPPORTED = {
    'followup': 'Claude 会话暂不支持从看板追问，请在 Claude App 中继续',
    'interrupt': '请在 Claude App 中点"停止"终止当前任务',
    'questions': '请在 Claude App 中回答提问',
    'approval': '请在 Claude App 中处理审批',
    'upload': 'Claude 会话暂不支持从看板上传图片',
}


def claude_app_wakes(board):
    wakes = getattr(board, 'claude_app_wakes', None)
    if wakes is None:
        wakes = board.claude_app_wakes = {}
    return wakes


def wake_claude_app_sessions(board, now=None, opener=None):
    """Reopen idle Claude App sessions that have a queued board follow-up and no receiver."""
    if not claude_app_wake.available():
        return []
    now = time.time() if now is None else now
    opener = opener or claude_app_wake.open_session
    requests = claude_queue.queued_requests()
    due = []
    with board.lock:
        waits, wakes = claude_waits(board), claude_app_wakes(board)
        live = {request['request_id'] for request in requests}
        for request_id in [key for key in wakes if key not in live]:
            wakes.pop(request_id)
        for request in requests:
            sid = request['session_id']
            task = board.sessions.get(sid)
            receiver = bool(waits.pending(sid, 'rewake') or waits.pending(sid, 'standby'))
            attempt = wakes.get(request['request_id'])
            if sid not in board.excluded_sessions and claude_app_wake.due(task, request, receiver=receiver, now=now, attempt=attempt):
                wakes[request['request_id']] = {'count': (attempt or {}).get('count', 0) + 1, 'at': now}
                due.append((sid, task['desktop_local_id']))
    opened = []
    for sid, local_id in due:
        try:
            if opener(local_id):
                opened.append(sid)
        except Exception as exc:
            with (paths.DATA_DIR / 'companion.log').open('a') as output:
                output.write(f'{time.time():.0f} claude app wake: {type(exc).__name__}: {exc}\n')
    return opened


def claude_handoffs(board):
    """request_id -> {'target', 'error', 'at'} for follow-ups handed (or failed to hand) to a new session."""
    handoffs = getattr(board, 'claude_handoffs', None)
    if handoffs is None:
        handoffs = board.claude_handoffs = {}
    return handoffs


BOARD_IMAGE_PATH = re.compile(r'"path":\s*"([^"]+)"')


def handoff_prompt(task, prompt):
    """The queued follow-up, introduced as coming from a session that can no longer receive it."""
    native = task.get('native_session_id') or ''
    transcript = claude_sessions.find_transcript(native) if native else None
    lines = [f'【转自失效的原会话】看板上的原 Claude 会话「{task.get("title") or native[:8]}」（{native}）已收不到追问，'
             '这条追问转到这个新会话处理。原会话的上下文不在这里。']
    if transcript:
        lines.append(f'需要原会话的上下文时，可以读取它的记录文件：{transcript}')
    return '\n'.join(lines) + '\n\n' + prompt


def hand_off_stale_claude_followups(board, now=None, launcher=None):
    """Answer queued follow-ups of unreachable Claude sessions in a new session in the same folder.

    The original session is never continued or resumed: a brand-new interactive
    Claude Code session (the same kind the board's "new task" starts) gets the
    message, and the original keeps its transcript untouched.
    """
    now = time.time() if now is None else now
    launcher = launcher or claude_launch.launch
    wakeable = claude_app_wake.available()
    candidates = []
    with board.lock:
        waits, wakes, handoffs = claude_waits(board), claude_app_wakes(board), claude_handoffs(board)
        for request in claude_queue.queued_requests():
            sid = request['session_id']
            task = board.sessions.get(sid)
            receiver = bool(waits.pending(sid, 'rewake') or waits.pending(sid, 'standby'))
            if (sid in board.excluded_sessions or request['request_id'] in handoffs
                    or not claude_app_wake.handoff_due(task, request, receiver=receiver, now=now,
                                                       attempt=wakes.get(request['request_id']), wakeable=wakeable)):
                continue
            handoffs[request['request_id']] = {'target': None, 'error': None, 'at': now}
            candidates.append((sid, dict(task), request))
    moved = []
    for sid, task, request in candidates:
        request_id = request['request_id']
        try:
            folder = claude_launch.real_path(task.get('cwd') or '')
            if not folder:
                raise RuntimeError('原会话的项目文件夹已不存在')
            if not claude_launch.is_trusted(folder):
                raise RuntimeError('Claude 还没有信任原会话的项目文件夹')
            native = str(uuid.uuid4())
            target = session_hosts.canonical('claude', native)
            if not claude_queue.move(sid, target):
                with board.lock:
                    claude_handoffs(board).pop(request_id, None)  # delivered or canceled meanwhile
                continue
            images = [path for path in BOARD_IMAGE_PATH.findall(request['prompt'])
                      if path.startswith(str(paths.UPLOADS_DIR) + '/') and os.path.isfile(path)]
            title = editable_prompt(request['prompt']).strip().splitlines()[0][:70] if editable_prompt(request['prompt']).strip() else '查看图片'
            try:
                upload_dirs = [paths.UPLOADS_DIR / target] + sorted({str(Path(path).parent) for path in images})
                launcher(folder, handoff_prompt(task, request['prompt']), native=native, readable=images,
                         upload_dirs=upload_dirs,
                         title='续：' + title, log_dir=paths.DATA_DIR / 'claude-launch', usage_path=paths.CLAUDE_USAGE_PATH)
            except Exception:
                claude_queue.unmove(request_id)
                raise
            claude_prefs(board).update(target, {'away': True})
            notice = '原会话已收不到追问，这条追问已转到同一项目下的新会话处理。'
            with board.lock:
                claude_handoffs(board)[request_id] = {'target': target, 'error': None, 'at': now}
                state = board.followups.get(sid)
                if state is not None and state.get('client_request_id') == request_id:
                    state.update(status='moved', moved_to=target, notice=notice, updated_at=time.time())
            moved.append((sid, target))
        except Exception as exc:
            with board.lock:
                claude_handoffs(board)[request_id] = {'target': None, 'error': str(exc)[:300], 'at': now}
            with (paths.DATA_DIR / 'companion.log').open('a') as output:
                output.write(f'{time.time():.0f} claude handoff {sid}: {type(exc).__name__}: {exc}\n')
    return moved
