"""Unified session goal-card routes for single and multi-agent sessions."""
import json

from tatai.core import goal_ledger, teams
from tatai.web.limits import MAX_PROMPT_BODY


def _session_context(handler, sid):
    with handler.server.lock:
        task = handler.server.sessions.get(sid)
        task = dict(task) if task is not None else None
    info = teams.get_team_session(sid)
    ledger = goal_ledger.get_session_ledger(sid)
    exists = (task is not None or info is not None or teams.has_team_history(sid)
              or bool(ledger['items'] or ledger['pending_messages'] or ledger['last_raw_seq']))
    return exists, task or {}, info or {}


def get_session_goals(handler, path, match):
    sid = match.group(1)
    if not _session_context(handler, sid)[0]:
        handler.send_json(404, {'error': '会话不存在'})
        return
    handler.send_json(200, {'ok': True, 'session_id': sid,
                           'goal_ledger': goal_ledger.serialize_public_ledger(sid)})


def post_session_goals(handler, path, match):
    sid = match.group(1)
    if handler.current_principal().kind == 'share_guest':
        handler.send_json(403, {'error': '访客无权修改会话目标'})
        return
    try:
        payload = handler.read_browser_json(MAX_PROMPT_BODY)
        if not isinstance(payload, dict):
            raise ValueError('请求必须是 JSON 对象')
        exists, task, info = _session_context(handler, sid)
        if not exists:
            handler.send_json(404, {'error': '会话不存在'})
            return
        action = payload.get('action')
        if action not in {'add', 'edit', 'waive', 'reopen', 'delete', 'archive_epoch', 'retry_distill'}:
            raise ValueError('无效动作')
        kwargs = {}
        if action in {'add', 'edit'}:
            text = payload.get('text')
            if not isinstance(text, str) or not text.strip():
                raise ValueError('请输入目标文本')
            if 'requires_human' in payload:
                if not isinstance(payload['requires_human'], bool):
                    raise ValueError('requires_human 必须为布尔值')
                kwargs['requires_human'] = payload['requires_human']
            kind = payload.get('kind', 'north_star' if action == 'add' else None)
            if ('kind' in payload or action == 'add') and kind not in {'north_star', 'constraint', 'subtask'}:
                raise ValueError('无效目标类型')
        if action in {'edit', 'waive', 'reopen', 'delete'}:
            key = payload.get('item_key')
            if not isinstance(key, str) or not key.strip():
                raise ValueError('缺少条目标识')
        changed = True
        if action == 'add':
            goal_ledger.add_item(sid, kind, text, **kwargs)
        elif action == 'edit':
            edit = getattr(goal_ledger, 'edit_item', None)
            changed = edit(sid, key, text, kind=kind, **kwargs) if callable(edit) else None
        elif action == 'waive':
            reason = payload.get('reason', '')
            if not isinstance(reason, str):
                raise ValueError('无效豁免原因')
            changed = goal_ledger.waive_item(sid, key, reason)
        elif action == 'reopen':
            changed = goal_ledger.reopen_item(sid, key)
        elif action == 'delete':
            changed = goal_ledger.delete_item(sid, key)
        elif action == 'archive_epoch':
            goal_ledger.archive_epoch(sid)
        else:
            goal_ledger.schedule_distill(sid, team_cfg=info.get('config'), cwd=task.get('cwd'), debounce=0.0)
        if not changed:
            handler.send_json(404, {'error': '目标条目不存在'})
            return
    except PermissionError:
        handler.send_json(403, {'error': 'origin'})
        return
    except (ValueError, TypeError, json.JSONDecodeError) as exc:
        handler.send_json(400, {'error': str(exc)[:200]})
        return
    handler.server.bump_event_seq()
    handler.send_json(200, {'ok': True, 'session_id': sid,
                           'goal_ledger': goal_ledger.serialize_public_ledger(sid),
                           'team': teams.public_session_info(sid)})
