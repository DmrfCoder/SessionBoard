"""HTTP handlers for single-session sharing: owner management (create/list/revoke) and
isolated guest session metadata (GET /api/share/session).

Permission boundary:
- ``GET /api/shares``, ``POST /api/sessions/<UUID>/shares`` and ``POST /api/shares/<share_id>/revoke``
  require an owner principal (local browser/tool OR paired ``remote_device``). ``share_guest`` is
  hard-denied (403) at both the connector forwarder and ``AuthManager``.
- ``GET /api/share/session`` is exclusively for an authenticated ``share_guest`` principal and
  returns ONLY sanitized metadata for ``principal.share_session_id`` (never ``cwd``,
  ``resume_command``, ``native_session_id`` or any other session).
"""

import json
from tatai.core import goal_ledger
import time
from urllib.parse import parse_qs, urlsplit

import session_hosts
import followup_outbox

from tatai import paths
from tatai.core.events import content_stamp
from tatai.core.outbox import list_unlanded_by_session
from tatai.core.permissions import board_approvals
from tatai.hosts.antigravity.state import antigravity_waits, get_antigravity_transport_mode
from tatai.hosts.claude.state import claude_waits
from tatai.hosts.origins import effective_session_transport, resolve_session_origin
from tatai.remote.link import RelayEndpoint
from tatai.remote.share_store import UUID_RE
from tatai.remote.storage import StorageError
from tatai.remote.wire import b64url_decode
from tatai.web.handlers.codex import _is_app_bridge
from tatai.web.handlers.sessions import load_custom_titles


_STRIPPED_GUEST_FIELDS = frozenset({
    'dispatch_source', 'cwd', 'resume_command', 'native_session_id', 'launch_id',
    'desktop_local_id', 'app_unread', 'desktop_awaiting_question',
    'board_archived', 'pinned', 'pinned_at', 'unread', 'has_cli_continuation',
    'permission_override', 'permission_tier', 'origin', 'endpoint', 'sub_origin',
})


def _share_guest_event_signature(server, share_id, session_id):
    """Single-session change marker; never encode a transcript or project the board list."""
    from tatai.core import teams

    def freeze(value):
        if isinstance(value, dict):
            return tuple((key, freeze(item)) for key, item in sorted(value.items()))
        if isinstance(value, (list, tuple)):
            return tuple(map(freeze, value))
        return value

    record = server.share_store().get_active_by_id_str(share_id)
    share = None if record is None else tuple(getattr(record, field, None) for field in (
        'session_id', 'mode', 'tool_policy', 'label', 'expires_at',
    ))
    with server.lock:
        raw = server.sessions.get(session_id)
        task = dict(raw) if raw is not None else None
        followup = server.followups.get(session_id) or {}
        followup_sig = tuple(followup.get(field) for field in (
            'status', 'updated_at', 'confirmation_pending', 'needs_input',
        ))
    if task is None:
        return share, None
    native_sid = teams.resolve_single_model_target(session_id) or session_id
    pending = board_approvals(server).pending_count(native_sid)
    outbox = followup_outbox.session_stamp(native_sid)
    task_sig = tuple(task.get(field) for field in (
        'status', 'updated_at', 'last_activity_at', 'title', 'awaiting', 'awaiting_ticket',
        'awaiting_deadline', 'needs_input', 'needs_approval', 'pending_approvals',
    ))
    # Passing empty deployment snapshots avoids scanning unrelated Worktree sessions.
    stamp = content_stamp(server, task, deploy_records={}, conflict_records={})
    team_sig = teams.session_stamp_meta(session_id)
    info = teams.get_team_session(session_id, allow_migration=False, copy_result=False)
    state = (info or {}).get('state') or {}
    public_state = tuple(freeze(state.get(field)) for field in (
        'enabled', 'status', 'active_worker_sid', 'active_role_id', 'round', 'step',
        'checkpoint', 'async_review_rev', 'needs_input', 'updated_at', 'active_roles',
    ))
    ledger = teams.ledger_stamp(session_id)
    goals = goal_ledger.list_public_ledger_summaries([session_id]).get(session_id) or {}
    goals_sig = tuple(goals.get(field) for field in ('epoch', 'ledger_version', 'distill_status'))
    return share, task_sig, followup_sig, pending, outbox, stamp, ledger, team_sig, public_state, goals_sig


class ShareHandlers:
    """Mixin on Handler implementing owner share management and the guest single-session endpoint."""

    def _require_share_owner(self):
        principal = self.current_principal()
        if principal.kind == 'share_guest':
            self.send_json(403, {'error': 'forbidden', 'message': '访客无权管理分享链接'})
            return False
        if principal.is_local or (principal.authenticated and principal.kind == 'remote_device'):
            return True
        self.send_json(403, {'error': 'forbidden', 'message': '仅机主可管理会话分享'})
        return False

    def _share_link_context(self):
        """Return ``(pair_origin, agent_id_bytes, relay_enabled, relay_online, agent_name)``."""
        service = self.server.relay_service()
        if service is not None and service.running:
            snap = service.status()
            agent_id_str = snap.get('agent_id')
            agent_id = b64url_decode(agent_id_str, 32) if agent_id_str else None
            pair_origin = service._endpoint.pair_origin if getattr(service, '_endpoint', None) else None
            return (
                pair_origin,
                agent_id,
                True,
                snap.get('state') == 'online',
                service.config.agent_name or '我的电脑',
            )
        try:
            settings = self.server.relay_settings()
        except (StorageError, ValueError):
            return (None, None, False, False, '我的电脑')
        enabled = bool(settings.get('enabled'))
        pair_origin = None
        if settings.get('relay_url'):
            try:
                pair_origin = RelayEndpoint(
                    settings['relay_url'],
                    self.server._allow_insecure_loopback(),
                ).pair_origin
            except ValueError:
                pair_origin = None
        return (pair_origin, None, enabled, False, settings.get('agent_name') or '我的电脑')

    def _online_guests_by_share(self):
        service = self.server.relay_service()
        if service is not None and service.running:
            try:
                return service.online_guests_by_share()
            except Exception:
                return {}
        return {}

    def _session_titles_map(self):
        titles = {}
        custom = load_custom_titles(self.server)
        with self.server.lock:
            for sid, item in self.server.sessions.items():
                titles[sid] = custom.get(sid) or item.get('title') or '未命名任务'
        return titles

    def handle_list_shares(self):
        if not self._require_share_owner():
            return
        query = parse_qs(urlsplit(self.path).query)
        session_id = (query.get('session_id') or [None])[0]
        if session_id is not None and not UUID_RE.fullmatch(session_id):
            self.send_json(400, {'error': '无效的 session_id'})
            return
        include_inactive = (query.get('include_inactive') or ['0'])[0] in {'1', 'true', 'yes'}
        try:
            store = self.server.share_store()
        except StorageError as exc:
            self.send_json(503, {'error': str(exc)})
            return
        pair_origin, agent_id, relay_enabled, relay_online, _ = self._share_link_context()
        online_map = self._online_guests_by_share()
        titles = self._session_titles_map()
        now = time.time()
        records = store.list(session_id=session_id, include_inactive=include_inactive, now=now)
        items = [
            rec.public_dict(
                pair_origin=pair_origin,
                agent_id=agent_id,
                now=now,
                online_guests=online_map.get(rec.share_id_str, 0),
                session_title=titles.get(rec.session_id),
            )
            for rec in records
        ]
        self.send_json(200, {
            'shares': items,
            'relay_enabled': relay_enabled,
            'relay_online': relay_online,
            'pair_origin': pair_origin,
        })

    def handle_create_share(self, session_id):
        if not self._require_share_owner():
            return
        try:
            payload = self.read_browser_json(4096)
            if not isinstance(payload, dict):
                raise ValueError('请求体必须是 JSON 对象')
        except PermissionError:
            self.send_json(403, {'error': '来源无效'})
            return
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            self.send_json(400, {'error': str(exc)[:200]})
            return
        with self.server.lock:
            task = self.server.sessions.get(session_id)
            provider = (task or {}).get('provider')
        if task is None:
            self.send_json(404, {'error': '任务未被看板收录'})
            return
        pair_origin, agent_id, relay_enabled, relay_online, _ = self._share_link_context()
        if not relay_enabled or not pair_origin or not agent_id:
            self.send_json(503, {
                'error': '请先在「设置 → 远程访问与设备」开启远程访问，再生成会话分享链接',
                'code': 'relay_required',
            })
            return
        mode = payload.get('mode', 'chat')
        tool_policy = payload.get('tool_policy', 'readonly')
        if mode == 'chat' and provider == 'trae' and tool_policy != 'trusted':
            self.send_json(400, {'error': 'TRAE 会话暂不支持访客只读或审批受限模式，请选择「仅查看」或「完全信任」'})
            return
        from tatai.core import teams
        if mode == 'chat' and teams.is_team_session(session_id) and tool_policy != 'trusted':
            self.send_json(400, {'error': '多 Agent 协同会话暂仅支持「仅查看」或「完全信任」模式分享'})
            return
        expires_in = payload.get('expires_in', '24h')
        passcode = payload.get('passcode', '')
        label = payload.get('label', '')
        try:
            store = self.server.share_store()
            record = store.create(
                session_id,
                mode=mode,
                tool_policy=tool_policy,
                expires_in=expires_in,
                passcode=passcode,
                label=label,
            )
        except ValueError as exc:
            self.send_json(400, {'error': str(exc)[:240]})
            return
        except StorageError as exc:
            self.send_json(503, {'error': str(exc)[:240]})
            return
        self.server.bump_event_seq()
        titles = self._session_titles_map()
        info = record.public_dict(
            pair_origin=pair_origin,
            agent_id=agent_id,
            online_guests=0,
            session_title=titles.get(session_id),
        )
        self.send_json(201, {
            'ok': True,
            'share': info,
            'relay_online': relay_online,
        })

    def handle_revoke_share(self, share_id):
        if not self._require_share_owner():
            return
        try:
            self._read_optional_remote_json(1024)
        except PermissionError:
            self.send_json(403, {'error': '来源无效'})
            return
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            self.send_json(400, {'error': str(exc)[:200]})
            return
        service = self.server.relay_service()
        try:
            if service is not None and service.running:
                revoked = service.revoke_share(share_id)
            else:
                revoked = self.server.share_store().revoke_by_id_str(share_id)
        except ValueError as exc:
            self.send_json(400, {'error': str(exc)[:200]})
            return
        except StorageError as exc:
            self.send_json(503, {'error': str(exc)[:240]})
            return
        except RuntimeError:
            revoked = self.server.share_store().revoke_by_id_str(share_id)
        if not revoked:
            self.send_json(404, {'error': '未找到该分享链接或已被撤销'})
            return
        self.server.bump_event_seq()
        self.send_json(200, {'ok': True, 'share_id': share_id, 'revoked': True})

    def handle_guest_share_session(self):
        from tatai.core.followup_state import single_model_task_view
        principal = self.current_principal()
        if principal.kind != 'share_guest' or not principal.share_session_id:
            self.send_json(403, {'error': 'forbidden', 'message': '此接口仅面向已认证的会话访客'})
            return
        sid = principal.share_session_id
        record = self.server.share_store().get_active_by_id_str(principal.share_id)
        if record is None:
            self.send_json(403, {'error': 'share_invalid', 'message': '该分享链接已失效或已被撤销'})
            return
        from tatai.core import teams
        native_sid = teams.resolve_single_model_target(sid) or sid
        approvals = board_approvals(self.server)
        pending_count = sum(1 for t in approvals.pending_host() if t.get('session_id') == native_sid)
        pending_outbox = list_unlanded_by_session().get(native_sid)
        custom_titles = load_custom_titles(self.server)
        agy_mode = get_antigravity_transport_mode()
        with self.server.lock:
            raw_task = self.server.sessions.get(sid)
            if raw_task is None:
                self.send_json(404, {'error': '该会话已不存在'})
                return
            _, task = single_model_task_view(self.server, raw_task)
            task.setdefault('provider', 'codex')
            if custom_titles.get(sid):
                task['title'] = custom_titles[sid]
            tpath_hint = (
                getattr(self.server, 'antigravity_transcripts', {}).get(native_sid) if task['provider'] == 'antigravity'
                else getattr(self.server, 'claude_transcripts', {}).get(native_sid) if task['provider'] == 'claude'
                else None
            )
            rpath_hint = getattr(self.server, 'rollout_paths', {}).get(native_sid) if task['provider'] == 'codex' else None
            origin_info = resolve_session_origin(task, transcript_path=tpath_hint, rollout_path=rpath_hint)
            task['effective_transport'] = effective_session_transport(
                task, antigravity_mode=agy_mode, transcript_path=tpath_hint, rollout_path=rpath_hint
            )
            task['content_stamp'] = content_stamp(self.server, task)
            task['pending_approvals'] = pending_count
            if pending_outbox:
                task['pending_outbox'] = pending_outbox
            if task['provider'] == 'claude':
                qs = claude_waits(self.server).pending(native_sid, 'question')
                task['needs_approval'] = False
                if qs:
                    task.update(awaiting='question', awaiting_ticket=qs[0]['id'],
                                awaiting_deadline=qs[0]['deadline'], needs_input=True)
            elif task['provider'] == 'antigravity':
                qs = antigravity_waits(self.server).pending(native_sid, 'question')
                task['needs_approval'] = False
                if qs:
                    task.update(awaiting='question', awaiting_ticket=qs[0]['id'],
                                awaiting_deadline=qs[0]['deadline'], needs_input=True)
            elif task['provider'] == 'codex':
                state = self.server.followups.get(native_sid)
                bridge = state.get('bridge') if state else None
                bridge_qs = bridge.pending_questions() if _is_app_bridge(bridge) else []
                task['needs_approval'] = bool(state and state.get('status') == 'needs_approval')
                if bridge_qs:
                    task.update(awaiting='question', awaiting_ticket=bridge_qs[0]['id'], needs_input=True)
            if pending_count > 0:
                task['needs_approval'] = True
            if teams.is_team_session(sid):
                tpub = teams.public_session_info(sid)
                if tpub:
                    task['team'] = tpub
            for secret_key in _STRIPPED_GUEST_FIELDS:
                task.pop(secret_key, None)
        public_goals = goal_ledger.serialize_public_ledger(sid)
        _, _, _, _, agent_name = self._share_link_context()
        self.send_json(200, {
            'booted_at': self.server.booted_at,
            'session': dict(task, goal_ledger=public_goals),
            'goal_ledger': public_goals,
            'share': {
                'share_id': record.share_id_str,
                'mode': record.mode,
                'tool_policy': record.tool_policy,
                'label': record.label,
                'expires_at': record.expires_at,
                'guest_name': principal.share_guest_name or '访客',
                'agent_name': agent_name,
            },
        })
