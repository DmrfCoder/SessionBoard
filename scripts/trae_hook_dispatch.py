"""Record TRAE activity and deliver this board's own user follow-ups only."""
import session_hosts
import trae_native_bridge


def dispatch(raw):
    event = session_hosts.normalize_trae(raw)
    name = event['hook_event_name']
    if name in {'PreToolUse', 'Stop'}:
        started = session_hosts.started(event)
        if started:
            trae_native_bridge.notify(started, 'running')
    if name == 'Stop':
        active = session_hosts.active(event['session_id'], event.get('turn_id'))
        session_hosts.finish(event)
        if active:
            trae_native_bridge.notify(active, 'completed')
            return event, None
    claimed = session_hosts.claim(event)
    if not claimed:
        return event, None
    text = ('这是用户通过会话看板提交给本 TRAE 原对话的追问，沿用本对话的模型和思考深度。\n'
            + claimed['prompt'])
    if name == 'Stop':
        return event, {'decision': 'block', 'reason': text}
    return event, {'hookSpecificOutput': {'hookEventName': name, 'additionalContext': text}}
