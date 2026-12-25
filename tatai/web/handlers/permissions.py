"""HTTP handlers for seven-endpoint permission settings and unified approval tickets.

Endpoints:
- ``GET /api/permissions``: current tiers, configured flag, remote cap, TTLs, and per-endpoint capabilities.
- ``PUT /api/permissions``: update global permission settings (local principal only by default; 403 for remote unless enabled).
- ``PUT /api/sessions/<uuid>/permission``: set or clear (`tier: null`) a session's temporary tier override (403 if remote exceeds remote_cap).
- ``GET /api/approvals``: list tickets (`?session_id=&state=`), each annotated with `actions` for the calling principal.
- ``GET /api/approvals/<ticket_id>``: full snapshot of one ticket including in-memory `detail` and `actions`.
- ``POST /api/approvals/<ticket_id>/decide``: decide a pending ticket with principal audit and strict HTTP status mapping.
- ``POST /api/approvals/<ticket_id>/sync``: synchronize an external terminal decision for a bound business ticket.
"""
import json
import math
from urllib.parse import parse_qs, urlsplit

from tatai.core import human_inputs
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
    approval_store.SESSION_MISMATCH: 403,
    approval_store.BINDING_MISMATCH: 409,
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
    approval_store.SESSION_MISMATCH: '票据不属于该会话',
    approval_store.BINDING_MISMATCH: '动作绑定信息不匹配',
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
        return {
            'via': 'local' if principal.is_local else 'remote',
            'device_id': principal.device_id,
            'principal': 'local_browser' if principal.kind == 'browser' else f'{principal.kind}:{principal.device_id or "local"}',
        }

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

    def handle_post_approvals(self):
        principal = self.current_principal()
        if principal.authenticated is not True:
            self.send_json(401, {'error': 'unauthenticated'})
            return
        if principal.kind not in {'local_tool', 'remote_device'}:
            self.send_json(403, {'error': 'forbidden'})
            return
        try:
            payload = self.read_browser_json(32768)
            if not isinstance(payload, dict):
                raise ValueError('请求体必须为 JSON 对象')
            sid = payload.get('session_id')
            if not isinstance(sid, str) or not human_inputs.UUID_RE.fullmatch(sid.lower()):
                raise ValueError('session_id 必须为 UUID')
            sid = sid.lower()
            title, summary = payload.get('title'), payload.get('summary', '')
            if not isinstance(title, str) or not model.clean_line(title, model.LIMITS['title']).strip():
                raise ValueError('title 必须为非空字符串')
            if not isinstance(summary, str):
                raise ValueError('summary 必须为字符串')
            turn_id = payload.get('turn_id')
            if turn_id is not None and not isinstance(turn_id, str):
                raise ValueError('turn_id 必须为字符串')
            options = model.clean_business_options(payload.get('options'))
            metadata = model.validate_business_metadata(payload.get('metadata'))
            expiry = payload.get('expires_sec', model.DEFAULT_BUSINESS_EXPIRES_SEC)
            if (isinstance(expiry, bool) or not isinstance(expiry, (int, float)) or
                    not 0 < expiry <= model.MAX_BUSINESS_EXPIRES_SEC):
                raise ValueError('expires_sec 超出范围')
        except PermissionError:
            self.send_json(403, {'error': 'origin'})
            return
        except (ValueError, TypeError) as exc:
            self.send_json(400, {'error': 'invalid_request', 'message': str(exc)[:200]})
            return
        from tatai.core import teams
        hidden_workers = teams.all_hidden_worker_session_ids()
        with self.server.lock:
            task = self.server.sessions.get(sid)
            forbidden = (sid in getattr(self.server, 'excluded_sessions', ()) or sid in hidden_workers
                         or bool((task or {}).get('is_team_worker')))
        if forbidden:
            self.send_json(403, {'error': 'forbidden'})
            return
        if task is None:
            self.send_json(404, {'error': 'not_found'})
            return
        store = board_approvals(self.server)
        ticket = store.open_business(session_id=sid, title=title, summary=summary, options=options,
                                     metadata=metadata, expires_sec=expiry, turn_id=turn_id)
        _bump_board_events(self.server)
        ticket['actions'] = store.options_for(ticket['id'], self._principal_decided_by())
        self.send_json(201, {'ok': True, 'ticket_id': ticket['id'], 'ticket': ticket})

    def handle_get_session_human_inputs(self, session_id):
        principal = self.current_principal()
        if principal.authenticated is not True:
            self.send_json(401, {'error': 'unauthenticated'})
            return
        if principal.kind == 'share_guest':
            self.send_json(403, {'error': 'forbidden'})
            return
        try:
            if not isinstance(session_id, str) or not human_inputs.UUID_RE.fullmatch(session_id.lower()):
                raise ValueError('session_id 必须为 UUID')
            query = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
            if any(k not in {'after_event_id', 'limit'} or len(v) != 1 for k, v in query.items()):
                raise ValueError('无效查询参数')
            cursor = query.get('after_event_id', [None])[0] or None
            if cursor is not None and not human_inputs.EVENT_ID_RE.fullmatch(cursor):
                raise ValueError('无效 after_event_id')
            raw_limit = query.get('limit', ['200'])[0]
            if not raw_limit.isascii() or not raw_limit.isdigit() or not 1 <= int(raw_limit) <= 1000:
                raise ValueError('无效 limit')
            ledger = human_inputs.board_human_inputs(self.server)
            events = ledger.list_events(session_id, after_event_id=cursor, limit=int(raw_limit)) if ledger else []
        except (ValueError, TypeError) as exc:
            self.send_json(400, {'error': 'invalid_request', 'message': str(exc)[:200]})
            return
        self.send_json(200, {'ok': True, 'session_id': session_id, 'events': events})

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
        store = board_approvals(self.server)
        existing = store.get(ticket_id)
        if existing is not None and model.is_business_ticket(existing):
            principal = self.current_principal()
            if principal.authenticated is not True:
                self.send_json(401, {'ok': False, 'code': 'unauthenticated', 'error': 'unauthenticated',
                                     'message': '业务授权决定需要已鉴权的看板身份'})
                return
            if principal.kind not in {'browser', 'remote_device'}:
                self.send_json(403, {'ok': False, 'code': 'forbidden', 'error': 'forbidden',
                                     'message': '业务授权仅允许已鉴权的看板浏览器或配对客户端提交'})
                return
        try:
            payload = self.read_browser_json(8192)
            if not isinstance(payload, dict):
                raise ValueError('请求体必须为 JSON 对象')
            session_id = payload.get('session_id')
            if isinstance(session_id, str):
                session_id = session_id.lower()
            if 'session_id' in payload and not isinstance(session_id, str):
                raise ValueError('session_id 必须为字符串')
            expected_metadata = payload.get('metadata')
            if 'metadata' in payload and not isinstance(expected_metadata, dict):
                raise ValueError('metadata 必须为字典')
            expected_metadata = dict(expected_metadata or {})
            for key in model.REQUIRED_BUSINESS_METADATA_KEYS:
                if key in payload:
                    if key in expected_metadata and (type(payload[key]) is not type(expected_metadata[key]) or payload[key] != expected_metadata[key]):
                        raise ValueError('动作绑定字段冲突')
                    expected_metadata[key] = payload[key]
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

        decided_by = self._principal_decided_by()
        result = store.decide(ticket_id, decision, decided_by=decided_by, message=message,
                              expected_session_id=session_id, expected_metadata=expected_metadata or None)
        status = _DECIDE_HTTP_STATUS.get(result.code, 400)
        ticket = dict(result.ticket) if isinstance(result.ticket, dict) else None
        if ticket is not None:
            ticket['actions'] = store.options_for(ticket_id, decided_by)
        if result.ok or result.code == approval_store.EXPIRED_CODE:
            _bump_board_events(self.server)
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

    def handle_post_approval_sync(self, ticket_id):
        principal = self.current_principal()
        if principal.authenticated is not True:
            self.send_json(401, {
                'ok': False,
                'code': 'unauthenticated',
                'error': 'unauthenticated',
                'message': '业务票据外部终态同步需要已鉴权身份',
            })
            return
        if principal.kind not in {'local_tool', 'remote_device'}:
            self.send_json(403, {
                'ok': False,
                'code': 'forbidden',
                'error': 'forbidden',
                'message': '业务票据外部终态同步仅允许已鉴权的本机工具或配对设备调用',
            })
            return
        try:
            payload = self.read_browser_json(8192)
            if not isinstance(payload, dict):
                raise ValueError('请求体必须为 JSON 对象')
            session_id = payload.get('session_id')
            if not isinstance(session_id, str) or not session_id.strip():
                raise ValueError('session_id 为必填字符串')
            session_id = session_id.strip().lower()
            raw_metadata = payload.get('metadata')
            if not isinstance(raw_metadata, dict):
                raise ValueError('metadata 必须为包含完整绑定四元组的 JSON 对象')
            expected_metadata = dict(raw_metadata)
            for key in model.REQUIRED_BUSINESS_METADATA_KEYS:
                if key in payload:
                    if key in expected_metadata and (
                        type(payload[key]) is not type(expected_metadata[key])
                        or payload[key] != expected_metadata[key]
                    ):
                        raise ValueError('动作绑定字段冲突')
                    expected_metadata[key] = payload[key]
                if key not in expected_metadata:
                    raise ValueError(f'缺少必填业务绑定字段：{key}')
            decision = payload.get('decision')
            if not isinstance(decision, str) or decision not in (model.APPROVE, model.REJECT, 'cancel'):
                raise ValueError('decision 必须为 approve、reject 或 cancel')
            reason = payload.get('reason', '')
            if reason is None:
                reason = ''
            if not isinstance(reason, str):
                raise ValueError('reason 必须为字符串')
            raw_decided_by = payload.get('decided_by')
            if raw_decided_by is not None and not isinstance(raw_decided_by, dict):
                raise ValueError('decided_by 必须为 JSON 对象')
            raw_decided_by = dict(raw_decided_by or {})
            base_by = self._principal_decided_by()
            via = payload.get('via')
            if via is not None and 'via' in raw_decided_by and raw_decided_by['via'] != via:
                raise ValueError('via 字段冲突')
            if via is None:
                via = raw_decided_by.get('via', base_by['via'])
            if not isinstance(via, str) or via not in model.VIAS:
                raise ValueError('via 必须为 feishu、system、local 或 remote')
            actor_principal = payload.get('principal')
            if actor_principal is not None and not isinstance(actor_principal, str):
                raise ValueError('principal 必须为字符串')
            if actor_principal is None:
                nested_principal = raw_decided_by.get('principal')
                if nested_principal is not None and not isinstance(nested_principal, str):
                    raise ValueError('decided_by.principal 必须为字符串')
                actor_principal = nested_principal
            actor_device = payload.get('device_id')
            if actor_device is not None and not isinstance(actor_device, str):
                raise ValueError('device_id 必须为字符串')
            if actor_device is None:
                nested_device = raw_decided_by.get('device_id')
                if nested_device is not None and not isinstance(nested_device, str):
                    raise ValueError('decided_by.device_id 必须为字符串')
                actor_device = nested_device
            decided_by = {
                'via': via,
                'principal': (actor_principal.strip() if isinstance(actor_principal, str) and actor_principal.strip()
                              else base_by['principal']),
                'device_id': (actor_device.strip() if isinstance(actor_device, str) and actor_device.strip()
                              else base_by['device_id']),
            }
            if 'at' in raw_decided_by and raw_decided_by['at'] is not None:
                at_val = raw_decided_by['at']
                if isinstance(at_val, bool) or not isinstance(at_val, (int, float)) or not math.isfinite(at_val) or at_val <= 0:
                    raise ValueError('decided_by.at 必须为正数时间戳')
                decided_by['at'] = float(at_val)
        except PermissionError:
            self.send_json(403, {'error': 'origin', 'message': '请求来源不被允许'})
            return
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            self.send_json(400, {'error': 'invalid_request', 'message': str(exc)[:200]})
            return

        store = board_approvals(self.server)
        result = store.sync_business_decision(
            ticket_id,
            decision,
            decided_by=decided_by,
            expected_session_id=session_id,
            expected_metadata=expected_metadata,
            reason=reason,
        )
        status = _DECIDE_HTTP_STATUS.get(result.code, 400)
        ticket = dict(result.ticket) if isinstance(result.ticket, dict) else None
        if ticket is not None:
            ticket['actions'] = store.options_for(ticket_id, self._principal_decided_by())
        if result.ok or result.code == approval_store.EXPIRED_CODE:
            _bump_board_events(self.server)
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
                'message': _DECIDE_MESSAGES.get(result.code, '无法同步该审批决定'),
                'ticket': ticket,
            })

    handle_post_approval_create = handle_post_approvals
    handle_get_human_inputs = handle_get_session_human_inputs
