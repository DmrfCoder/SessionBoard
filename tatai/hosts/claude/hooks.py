"""What the board answers Claude's hooks with when it ends a turn itself: a stop from the board, and a
background session's question or approval nobody handled in time."""
import time

import claude_followups as claude_queue

CLAUDE_STOP_REASON = '已在看板上停止本轮任务'


def claude_stop_output(name):
    """Official hook output that ends the turn (`continue: false`); a pending tool call is also refused."""
    output = {'continue': False, 'stopReason': CLAUDE_STOP_REASON}
    if name == 'PreToolUse':
        output.update(claude_queue.deny_tool_output(CLAUDE_STOP_REASON))
    elif name == 'PermissionRequest':
        output.update(claude_queue.permission_output('deny', CLAUDE_STOP_REASON))
        output['hookSpecificOutput']['decision']['interrupt'] = True
    return output


CLAUDE_UNANSWERED = ('用户在看板上 {minutes} 分钟内没有处理这个{what}，已自动{action}。这是看板在后台终端启动的会话，'
                     '没有人看着终端，不要再提问或重试这一步：请结束本轮，在最终回复里写明需要用户确认的事项和可选项，'
                     '用户会在看板上看到并通过追问回答。')


def claude_unanswered_output(kind):
    """A background session's question or approval nobody handled in time: refuse it and let the
    turn end with the question in the reply, instead of a terminal prompt nobody watches."""
    minutes = int(claude_queue.HEADLESS_DECISION_TIMEOUT // 60)
    if kind == 'permission':
        return claude_queue.permission_output('deny', CLAUDE_UNANSWERED.format(minutes=minutes, what='操作审批', action='拒绝'))
    return claude_queue.deny_tool_output(CLAUDE_UNANSWERED.format(minutes=minutes, what='问题', action='撤回'))


def mark_claude_stopped(task, now=None):
    """`continue: false` may end the turn without a Stop hook; show the turn as ended."""
    if task is None:
        return
    now = time.time() if now is None else now
    task.pop('turn_started_at', None)
    task.pop('active_subagents', None)
    task.update(status='completed', status_pending=False, needs_input=False,
                updated_at=now, last_activity_at=now, last_event='board_stopped')
