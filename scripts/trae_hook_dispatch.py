"""Record TRAE activity and deliver this board's own user follow-ups only."""
import session_hosts
import trae_native_bridge


def blocked(output):
    return isinstance(output, dict) and output.get('decision') == 'block'


def dispatch(raw, *, stop_policy=None):
    event = session_hosts.normalize_trae(raw)
    if event['hook_event_name'] == 'UserPromptSubmit':
        active = session_hosts.active(event['session_id'], event.get('turn_id'))
        if active and event.get('prompt') in (session_hosts.native_prompt(active),
                                             _relay_text(active['prompt'])):
            event['dispatch_request_id'] = active['request_id']
    block_stop = stop_policy(event) if stop_policy is not None else False
    return event, _dispatch_event(event, block_stop=block_stop)


def _relay_text(prompt):
    return ('这是用户通过会话看板提交给本 TRAE 原对话的追问，沿用本对话的模型和思考深度。\n' + prompt)


def _dispatch_event(event, *, block_stop=False):
    name = event['hook_event_name']
    if name == 'Stop' and block_stop:
        return None
    if name in {'PreToolUse', 'Stop'}:
        started = session_hosts.started(event)
        if started:
            trae_native_bridge.notify(started, 'running')
    if name == 'Stop':
        active = session_hosts.active(event['session_id'], event.get('turn_id'))
        session_hosts.finish(event)
        if active:
            trae_native_bridge.notify(active, 'completed')
            return None
    claimed = session_hosts.claim(event)
    if not claimed:
        return None
    text = _relay_text(claimed['prompt'])
    if name == 'UserPromptSubmit':
        event['dispatch_request_id'] = claimed['request_id']
    if name == 'Stop':
        return {'decision': 'block', 'reason': text}
    return {'hookSpecificOutput': {'hookEventName': name, 'additionalContext': text}}
