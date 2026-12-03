"""Local machine API for dispatching workflow turns through the board."""
import hashlib
import ipaddress
import threading
from urllib.parse import parse_qs, urlsplit

import cli_continuations
import followup_outbox
import session_hosts

from tatai.core import team_orchestrator, teams
from tatai.core.followup_state import session_busy
from tatai.web.limits import MAX_PROMPT_CHARS, MAX_WORKFLOW_PROMPT_CHARS

# The outbox is durable. Serialize admission until the normal send path records
# the request, so concurrent submissions cannot both start a turn.
_trigger_lock = threading.Lock()


def followup_busy(board, sid):
    return teams.is_team_session(sid) or session_busy(board, teams.resolve_single_model_target(sid) or sid)


def _status(board, requested_sid):
    with board.lock:
        sid = requested_sid
        task = board.sessions.get(sid)
        if task is None:
            matches = [
                key for key, row in board.sessions.items()
                if row.get('native_session_id') == requested_sid
            ]
            if len(matches) == 1:
                sid = matches[0]
                task = board.sessions[sid]
        provider = (task or {}).get('provider') or session_hosts.owner(sid)['provider']
        root_sid = cli_continuations.root_for_child(sid, provider) or sid
        root_sid = teams.root_for_worker_session(root_sid) or root_sid
        team = teams.get_team_session(root_sid) if teams.is_team_session(root_sid) else None
        target_sid = teams.resolve_single_model_target(sid)
        if target_sid and target_sid != sid:
            sid = target_sid
            task = board.sessions.get(sid)
        if team and root_sid != sid:
            config = (team or {}).get('config') or {}
            coord = config.get('coordinator_role')
            coordinator_worker = config.get('mode') == 'dynamic' and any(
                coord in {role['id'], role['mention']}
                and team['workers'].get(role['id'], {}).get('worker_session_id') == sid
                for role in config.get('roles', [])
            )
            if not coordinator_worker:
                sid = root_sid
                task = board.sessions.get(sid)
        if task is None:
            return {'exists': False, 'session_id': sid}
        team_status = team['state'].get('status') if team else None
        return {
            'exists': True,
            'session_id': sid,
            'provider': task.get('provider') or session_hosts.owner(sid)['provider'],
            'native_session_id': task.get('native_session_id') or sid,
            'cwd': task.get('cwd'),
            'status': task.get('status'),
            'busy': session_busy(board, sid) or (root_sid != sid and session_busy(board, root_sid))
                    or team_status == 'running',
            'team_enabled': team is not None,
            'team_status': team_status,
            **({'team_root_session_id': root_sid} if team else {}),
        }


def _authorized(handler):
    try:
        loopback = ipaddress.ip_address(handler.client_address[0]).is_loopback
    except (ValueError, IndexError, TypeError):
        loopback = False
    if loopback and handler.valid_local_tool():
        return True
    handler.send_json(403, {'ok': False, 'error': '本机工作流接口需要 X-Board-Token'})
    return False


def session_status(handler, path, match):
    if not _authorized(handler):
        return
    query = parse_qs(urlsplit(handler.path).query)
    sid = query.get('session_id', [''])[0].strip()
    if not sid:
        handler.send_json(400, {'ok': False, 'error': '缺少 session_id'})
        return
    request_id = query.get('request_id', [''])[0].strip()
    with handler.server.lock:
        result = _status(handler.server, sid)
        if request_id and result['exists']:
            delivery_id = _delivery_id(request_id)
            target = result.get('team_root_session_id', result['session_id'])
            receipt = followup_outbox.request_status(target, delivery_id)
            current = handler.server.followups.get(target) or {}
            if (current.get('client_request_id') == delivery_id
                    and (receipt or {}).get('status') not in {'failed', 'canceled'}):
                status = 'canceled' if current.get('stopped') else current.get('status')
                receipt = dict(receipt or {}, status=status)
            result['request'] = dict(receipt, client_request_id=delivery_id) if receipt else None
    handler.send_json(200, result)


def _delivery_id(request_id):
    return 'workflow_' + hashlib.sha256(request_id.encode()).hexdigest()


def _string(payload, name, *, default='', limit, required=False):
    value = payload.get(name, default)
    if not isinstance(value, str) or len(value) > limit or (required and not value.strip()):
        raise ValueError(f'无效的 {name}')
    return value.strip()


def trigger(handler, path, match):
    if not _authorized(handler):
        return
    try:
        payload = handler.read_plugin_json()
        requested_sid = _string(payload, 'session_id', limit=200, required=True)
        request_id = _string(payload, 'request_id', limit=200, required=True)
        prompt = _string(payload, 'prompt', limit=MAX_WORKFLOW_PROMPT_CHARS, required=True)
        display = _string(payload, 'display_text', limit=MAX_PROMPT_CHARS) or prompt
        source = _string(payload, 'source', default='larkai_workflow', limit=200)
        node_key = _string(payload, 'node_key', limit=200)
        stage_mode = _string(payload, 'stage_mode', default='write', limit=16)
        if stage_mode not in {'readonly', 'write'}:
            raise ValueError('stage_mode 必须为 readonly 或 write')
    except (TypeError, ValueError) as exc:
        handler.send_json(400, {'ok': False, 'error': str(exc)})
        return

    # Keep workflow keys distinct from browser-generated follow-up IDs and
    # compatible with every host's native request envelope.
    delivery_id = _delivery_id(request_id)
    board = handler.server
    with _trigger_lock:
        status = _status(board, requested_sid)
        sid = status['session_id']
        root_sid = status.get('team_root_session_id', sid)
        accepted_sid = followup_outbox.request_session(delivery_id)
        if not accepted_sid:
            with board.lock:
                accepted_sid = next(
                    (key.rsplit(':', 1)[0] for key in board.followup_requests
                     if key.endswith(':' + delivery_id)), None,
                )
        if accepted_sid:
            if accepted_sid != root_sid:
                handler.send_json(409, {'ok': False, 'error': 'request_id 已用于其他会话'})
            else:
                handler.send_json(200, {
                    'ok': True, 'deduplicated': True, 'request_id': request_id,
                    'session_id': sid, 'client_request_id': delivery_id,
                })
            return
        if not status['exists']:
            handler.send_json(404, {'ok': False, 'error': '会话不存在'})
            return
        if status['busy']:
            send_busy(handler)
            return

        if status['team_enabled']:
            try:
                team_orchestrator.start_team_turn(
                    board, root_sid, prompt=prompt, request_id=delivery_id,
                    display_text=display,
                    user_meta={'source': source, 'node_key': node_key,
                               'stage_mode': stage_mode, 'request_id': request_id},
                    turn_read_only=stage_mode == 'readonly', require_idle=True,
                    workflow_actor_sid=sid if sid != root_sid else None,
                )
            except team_orchestrator.TeamBusyError:
                send_busy(handler)
                return
            except (RuntimeError, OSError) as exc:
                handler.send_json(503, {'ok': False, 'error': str(exc)[:400]})
                return
            handler.send_json(202, {
                'ok': True, 'deduplicated': False, 'request_id': request_id,
                'session_id': sid, 'client_request_id': delivery_id, 'team': True,
            })
        else:
            handler.handle_followup(sid, workflow={
                'provider': status['provider'], 'prompt': prompt, 'display_text': display,
                'client_request_id': delivery_id, 'read_only': stage_mode == 'readonly',
            })


def send_busy(handler):
    handler.send_json(409, {'ok': False, 'busy': True, 'error': '请等待当前会话执行完毕'})
