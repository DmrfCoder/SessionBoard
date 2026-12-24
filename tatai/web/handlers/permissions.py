"""HTTP handlers for seven-endpoint permission settings and unified approval tickets.

Endpoints:
- ``GET /api/permissions``: current tiers, configured flag, remote cap, TTLs, and per-endpoint capabilities.
- ``PUT /api/permissions``: update global permission settings (local principal only by default; 403 for remote unless enabled).
- ``PUT /api/sessions/<uuid>/permission``: set or clear (`tier: null`) a session's temporary tier override (403 if remote exceeds remote_cap).
- ``GET /api/approvals``: list tickets (`?session_id=&state=`), each annotated with `actions` for the calling principal.
- ``GET /api/approvals/<ticket_id>``: full snapshot of one ticket including in-memory `detail` and `actions`.
- ``POST /api/approvals/<ticket_id>/decide``: decide a pending ticket with principal audit and strict HTTP status mapping.
"""
import json
import math
import unicodedata
from urllib.parse import parse_qs, urlsplit

from tatai.core.approvals import model, store as approval_store
from tatai.core.permissions import (
    _UNSET,
    _bump_board_events,
    board_approvals,
    board_permissions,
    effective_endpoint,
)

_ALLOWED_UPDATE_KEYS = frozenset({
    'tiers',
    'remote_cap',
    'ttl_by_endpoint',
    'configured',
    'allow_remote_settings',
})

_DECIDE_HTTP_STATUS = {
    approval_store.OK: 200,
    approval_store.ALREADY_DECIDED: 409,
    approval_store.EXPIRED_CODE: 409,
    approval_store.CLOSED: 409,
    approval_store.FORBIDDEN: 403,
    approval_store.NOT_OFFERED: 400,
    approval_store.INVALID: 400,
    approval_store.MESSAGE_REQUIRED: 400,
    approval_store.NOT_FOUND: 404,
}

_DECIDE_MESSAGES = {
    approval_store.OK: '已提交审批决定',
    approval_store.ALREADY_DECIDED: '该审批请求已被处理，请刷新看板',
    approval_store.EXPIRED_CODE: '该审批请求已过期',
    approval_store.CLOSED: '该审批请求已失效或已被宿主撤回',
    approval_store.FORBIDDEN: '当前来源受远程权限上限限制，不能执行该操作',
    approval_store.NOT_OFFERED: '该审批请求不支持所选操作',
    approval_store.INVALID: '无效的审批决定',
    approval_store.MESSAGE_REQUIRED: '拒绝并附说明时必须填写说明内容',
    approval_store.NOT_FOUND: '审批票据不存在',
}


class PermissionHandlers:
    """Permission settings and approval ticket HTTP handlers mixed into Handler."""

    def _principal_decided_by(self):
        principal = self.current_principal()
        local_device_id = None
        try:
            status = self.server.remote_status()
            if isinstance(status, dict):
                local_device_id = status.get('agent_id') or None
        except Exception:
            pass
        if principal.authenticated and principal.kind == 'remote_device':
            return {'via': 'remote', 'principal': f'remote_device:{principal.device_id}',
                    'device_id': principal.device_id}
        if principal.authenticated and principal.kind in {'browser', 'local_tool'}:
            return {'via': 'local', 'principal': 'local_browser' if principal.kind == 'browser' else 'local_tool',
                    'device_id': local_device_id}
        if principal.kind == 'legacy' and principal.is_local:
            return {'via': 'local', 'principal': 'local_browser', 'device_id': local_device_id}
        return {'via': 'remote', 'principal': None, 'device_id': None}

    def handle_post_approval_create(self):
        principal = self.current_principal()
        if not principal.authenticated:
            self.send_json(401, {'error': 'authentication_required'})
            return
        if principal.kind not in {'local_tool', 'browser', 'remote_device'}:
            self.send_json(403, {'error': 'forbidden'})
            return
        try:
            payload = self.read_browser_json(64 * 1024)
            if not isinstance(payload, dict):
                raise ValueError('请求体必须为 JSON 对象')
            session_id = payload.get('session_id')
            if (not isinstance(session_id, str) or not session_id or len(session_id) > model.LIMITS['id']
                    or any(c.isspace() or unicodedata.category(c).startswith('C') for c in session_id)):
                raise ValueError('session_id 必须为非空合法字符串')
            for key in ('title', 'summary'):
                if key in payload and not isinstance(payload[key], str):
                    raise ValueError(key + ' 必须为字符串')
            metadata = payload.get('metadata', {})
            if not isinstance(metadata, dict):
                raise ValueError('metadata 必须为 JSON 对象')
            json.dumps(metadata, allow_nan=False)
            ttl = payload.get('expires_sec')
            if 'expires_sec' in payload and (isinstance(ttl, bool) or not isinstance(ttl, (int, float))
                    or not math.isfinite(ttl) or not 0 < ttl <= 7 * 86400):
                raise ValueError('expires_sec 必须为七天以内的正数')
            if 'options' in payload and payload['options'] is None:
                raise ValueError('options 必须为非空列表')
            options = model.clean_external_options(payload.get('options'))
            store = board_approvals(self.server)
            ticket = store.open(session_id=session_id, title=payload.get('title', ''),
                                summary=payload.get('summary', ''), options=options, metadata=metadata,
                                ttl=ttl, channel=model.CHANNEL_EXTERNAL, endpoint=model.ENDPOINT_EXTERNAL,
                                kind=model.KIND_EXTERNAL, resumable=True)
        except PermissionError:
            self.send_json(403, {'error': 'origin', 'message': '请求来源不被允许'})
            return
        except (ValueError, TypeError, OverflowError) as exc:
            self.send_json(400, {'error': 'invalid_request', 'message': str(exc)[:200]})
            return
        _bump_board_events(self.server)
        ticket['actions'] = store.options_for(ticket['id'], self._principal_decided_by())
        self.send_json(201, {'ok': True, 'ticket_id': ticket['id'], 'ticket': ticket})

    def handle_get_permissions(self):
        perms = board_permissions(self.server)
        snapshot = perms.snapshot(board=self.server)
        snapshot['local'] = self.from_local_browser()
        self.send_json(200, snapshot)

    def handle_put_permissions(self):
        try:
            payload = self.read_browser_json(16384)
            if not isinstance(payload, dict) or not payload:
                raise ValueError('请求体必须为非空 JSON 对象')
        except PermissionError:
            self.send_json(403, {'error': 'origin', 'message': '请求来源不被允许'})
            return
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            self.send_json(400, {'error': 'invalid_request', 'message': str(exc)[:200]})
            return

        perms = board_permissions(self.server)
        is_local = self.from_local_browser()
        allow_remote = perms.allow_remote_settings or bool(getattr(self.server, 'allow_remote_settings', False))
        if not is_local and not allow_remote:
            self.send_json(403, {
                'error': 'forbidden',
                'message': '远程设备默认不能修改全局权限设置，请在本机浏览器中操作',
            })
            return
        if not is_local and ('allow_remote_settings' in payload or 'remote_cap' in payload):
            self.send_json(403, {
                'error': 'forbidden',
                'message': '远程设备不能修改远程权限上限或远程全局设置开关',
            })
            return

        unknown = [k for k in payload if k not in _ALLOWED_UPDATE_KEYS]
        if unknown:
            self.send_json(400, {
                'error': 'invalid_permissions',
                'message': f'不支持的配置字段：{", ".join(sorted(unknown))}',
            })
            return

        try:
            snapshot = perms.update(
                tiers=payload['tiers'] if 'tiers' in payload else _UNSET,
                remote_cap=payload['remote_cap'] if 'remote_cap' in payload else _UNSET,
                ttl_by_endpoint=payload['ttl_by_endpoint'] if 'ttl_by_endpoint' in payload else _UNSET,
                configured=payload['configured'] if 'configured' in payload else _UNSET,
                allow_remote_settings=(
                    payload['allow_remote_settings'] if 'allow_remote_settings' in payload else _UNSET
                ),
            )
        except ValueError as exc:
            self.send_json(400, {'error': 'invalid_permissions', 'message': str(exc)[:300]})
            return
        except OSError as exc:
            self.send_json(503, {'error': 'persist_failed', 'message': f'保存权限配置失败：{str(exc)[:200]}'})
            return

        _bump_board_events(self.server)
        self.send_json(200, {'ok': True, **snapshot, 'local': is_local})

    def handle_put_session_permission(self, session_id):
        try:
            payload = self.read_browser_json(1024)
            if not isinstance(payload, dict) or 'tier' not in payload:
                raise ValueError('请提供 tier 字段（传 null 清除临时覆盖）')
        except PermissionError:
            self.send_json(403, {'error': 'origin', 'message': '请求来源不被允许'})
            return
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            self.send_json(400, {'error': 'invalid_request', 'message': str(exc)[:200]})
            return

        with self.server.lock:
            known = session_id in self.server.sessions
        if not known:
            self.send_json(404, {'error': 'not_found', 'message': '任务未被看板收录'})
            return

        endpoint = effective_endpoint(self.server, session_id)
        perms = board_permissions(self.server)
        try:
            result = perms.set_session_override(
                session_id,
                endpoint,
                payload['tier'],
                is_local=self.from_local_browser(),
            )
        except PermissionError as exc:
            self.send_json(403, {'error': 'remote_cap_exceeded', 'message': str(exc)[:300]})
            return
        except ValueError as exc:
            self.send_json(400, {'error': 'invalid_tier', 'message': str(exc)[:300]})
            return
        except OSError as exc:
            self.send_json(503, {'error': 'persist_failed', 'message': f'保存会话权限失败：{str(exc)[:200]}'})
            return

        _bump_board_events(self.server)
        self.send_json(200, {'ok': True, **result})

    def handle_get_approvals(self):
        query = parse_qs(urlsplit(self.path).query)
        session_id = (query.get('session_id') or [None])[0] or None
        raw_states = query.get('state') or []
        states = []
        for item in raw_states:
            for part in item.split(','):
                part = part.strip()
                if part:
                    states.append(part)
        state_filter = states if states else None
        store = board_approvals(self.server)
        decided_by = self._principal_decided_by()
        tickets = store.list(session_id=session_id, state=state_filter)
        if session_id:
            from tatai.core import teams, worktree_integrator
            from tatai.web.routes import _integrator_row_for_questions, _question_sids_for_session

            integrator = _integrator_row_for_questions(self, session_id)
            if integrator is None:
                tinfo = teams.get_team_session(session_id) if teams.is_team_session(session_id) else None
                if tinfo:
                    workers = {w.get('worker_session_id') for w in tinfo['workers'].values()}
                else:
                    workers = {teams.resolve_single_model_target(session_id)}
            elif active_sid := worktree_integrator.active_run_session_id(integrator):
                workers = [active_sid, *_question_sids_for_session(active_sid)]
            else:
                workers = ()
            for wsid in dict.fromkeys(workers):
                if not wsid or wsid == session_id:
                    continue
                tickets.extend(dict(wt, session_id=session_id, worker_session_id=wsid)
                               for wt in store.list(session_id=wsid, state=state_filter))
        for ticket in tickets:
            ticket['actions'] = store.options_for(ticket['id'], decided_by)
        self.send_json(200, {'approvals': tickets, 'count': len(tickets)})

    def handle_get_approval_detail(self, ticket_id):
        store = board_approvals(self.server)
        ticket = store.get(ticket_id)
        if ticket is None:
            self.send_json(404, {'error': 'not_found', 'message': '审批票据不存在'})
            return
        ticket['actions'] = store.options_for(ticket_id, self._principal_decided_by())
        self.send_json(200, ticket)

    def handle_post_approval_decide(self, ticket_id):
        principal = self.current_principal()
        if not principal.authenticated and not (principal.kind == 'legacy' and principal.is_local):
            self.send_json(401, {'error': 'authentication_required'})
            return
        if principal.kind not in {'local_tool', 'browser', 'remote_device', 'legacy'}:
            self.send_json(403, {'error': 'forbidden'})
            return
        try:
            payload = self.read_browser_json(8192)
            if not isinstance(payload, dict):
                raise ValueError('请求体必须为 JSON 对象')
            decision = payload.get('decision')
            message = payload.get('message')
            if message is not None and not isinstance(message, str):
                raise ValueError('message 必须为字符串')
        except PermissionError:
            self.send_json(403, {'error': 'origin', 'message': '请求来源不是看板页面，请重新打开看板后再试'})
            return
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            self.send_json(400, {'error': 'invalid_request', 'message': str(exc)[:200]})
            return

        store = board_approvals(self.server)
        decided_by = self._principal_decided_by()
        result = store.decide(ticket_id, decision, decided_by=decided_by, message=message)
        status = _DECIDE_HTTP_STATUS.get(result.code, 400)
        ticket = dict(result.ticket) if isinstance(result.ticket, dict) else None
        if ticket is not None:
            if ticket.get('channel') == model.CHANNEL_EXTERNAL and (result.ok or result.code == approval_store.EXPIRED_CODE):
                _bump_board_events(self.server)
            ticket['actions'] = store.options_for(ticket_id, decided_by)
        if result.ok:
            self.send_json(status, {
                'ok': True,
                'code': result.code,
                'delivered': result.delivered,
                'ticket': ticket,
            })
        else:
            self.send_json(status, {
                'ok': False,
                'code': result.code,
                'error': result.code,
                'message': _DECIDE_MESSAGES.get(result.code, '无法处理该审批决定'),
                'ticket': ticket,
            })
