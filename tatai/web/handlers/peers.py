"""Local-only HTTP handlers for managing and proxying bound multi-computer peers.

Security boundary:
- Every ``/api/peers*`` route requires ``principal.is_local == True`` (local browser cookie or local tool).
  Remote devices and share guests always receive 403 (and ``/api/peers*`` is NOT in the remote whitelist),
  preventing multi-hop proxy chaining.
- Inner proxied paths must begin with ``/api/`` and pass ``tatai.remote.routes.safe_path``, and are never
  allowed to target ``/api/peers`` recursively.
"""

import json
import socket
from urllib.parse import urlsplit
from urllib.parse import parse_qs

from tatai.core import nodes as cross_nodes, schedule_store, teams
from tatai.core.board import board_archived
from tatai.core.uploads import UPLOADED_SERVABLE_PATH_RE, is_video_id
from tatai.remote.constants import MAX_REQUEST_BODY, REQUEST_HEADERS
from tatai.core.board import VIEWER_ID_RE
from tatai.remote.peer_hub import PeerError
from tatai.remote.routes import PANEL_RPC_RE, safe_path
from tatai.remote.settings import DEFAULT_RELAY_URL
from tatai.web.handlers import worktree
from tatai.web.handlers.sessions import load_ui_preferences
from tatai.web.limits import MAX_PROMPT_BODY

_SAFE_RESPONSE_HEADERS = frozenset({
    'content-type',
    'cache-control',
    'etag',
    'content-disposition',
    'vary',
    'x-tower-mirror',
})


class PeerHandlers:
    """Mixin on Handler for ``/api/peers*`` management and E2EE peer proxying."""

    def _require_local_peer_admin(self):
        if not self.current_principal().is_local:
            self.send_json(403, {'error': 'forbidden', 'message': '多电脑管理接口仅允许本机看板访问'})
            return False
        return True

    def _local_computer_info(self):
        name = ''
        slug = ''
        relay_url = DEFAULT_RELAY_URL
        agent_id = None
        try:
            cfg = self.server.relay_settings()
            if isinstance(cfg, dict):
                name = str(cfg.get('agent_name') or '').strip()
                slug = str(cfg.get('custom_slug') or '').strip()
                relay_url = str(cfg.get('relay_url') or DEFAULT_RELAY_URL).strip() or DEFAULT_RELAY_URL
        except Exception:
            pass
        try:
            st = self.server.remote_status()
            if isinstance(st, dict) and st.get('agent_id'):
                agent_id = st.get('agent_id')
        except Exception:
            pass
        if not name or name == '我的电脑':
            try:
                host = socket.gethostname().split('.')[0].strip()
                if host:
                    name = name if name and name != '我的电脑' else host
            except OSError:
                pass
        if not name:
            name = '本机电脑'

        total = running = unread = pending = attention = 0
        try:
            active_watch_armed = schedule_store.active_watch_armed_times()
        except Exception:
            active_watch_armed = {}
        try:
            deploy_records = worktree.deployment_records(self.server)
        except Exception:
            deploy_records = {}
        try:
            conflicts = worktree.conflict_records(self.server)
        except Exception:
            conflicts = {}
        try:
            team_summaries = teams.all_team_summaries()
        except Exception:
            team_summaries = {}
        try:
            with self.server.lock:
                archived = dict(getattr(self.server, 'archived_sessions', {}) or {})
                read_markers = dict(getattr(self.server, 'read_markers', {}) or {})
                items = {sid: dict(task) for sid, task in self.server.sessions.items() if isinstance(task, dict)}
        except Exception:
            items = {}
        for sid, task in items.items():
            if record := conflicts.get(sid):
                task = worktree.apply_conflict_activity_guard(self.server, task, record)
            if record := deploy_records.get(sid):
                projection = dict(task)
                try:
                    worktree.project_deploy_activity(self.server, projection, record)
                except Exception:
                    pass
                else:
                    task = projection
            if board_archived(task, archived.get(sid)):
                continue
            total += 1
            status = task.get('status')
            team = (team_summaries.get(sid) or {}).get('public') or task.get('team') or {}
            team_idle = team and team.get('status') != 'running'
            if team_idle and status == 'running':
                status = 'completed'
            needs_ruling = team_idle and (team.get('final_gate_state') or {}).get('status') == 'fuse_warning'
            needs_input = task.get('needs_input') or teams.checkpoint_requires_human(team.get('checkpoint'))
            needs_approval = task.get('needs_approval') or int(task.get('pending_approvals') or 0) > 0
            awaiting = task.get('awaiting')
            is_pend = needs_ruling or needs_approval or awaiting == 'question' or (status == 'running' and needs_input)
            needs_human = needs_ruling or needs_approval or needs_input or awaiting or task.get('last_error')
            is_unread = worktree.business_session_unread(
                task, read_markers.get(sid, 0), status=status,
                watch_armed_at=active_watch_armed.get(sid), team=team, needs_human=bool(needs_human),
            )
            if is_pend:
                pending += 1
            elif status in ('running', 'launching') or worktree.session_background_executing(
                dict(task, status=status, team=team), active_watch=sid in active_watch_armed,
            ):
                running += 1
            if is_unread:
                unread += 1
            if is_unread or is_pend or awaiting or needs_input:
                attention += 1

        return {
            'id': 'local',
            'kind': 'local',
            'name': name,
            'agentName': name,
            'alias': '',
            'slug': slug,
            'relayUrl': relay_url,
            'agentId': agent_id,
            'state': 'connected',
            'reason': None,
            'totalCount': total,
            'runningCount': running,
            'unreadCount': unread,
            'pendingCount': pending,
            'attentionCount': attention,
        }

    def handle_peers_list(self):
        if not self._require_local_peer_admin():
            return
        local_info = self._local_computer_info()
        hub = self.server.peer_hub()
        peers = hub.list_peers() if hub is not None else []
        self.send_json(200, {
            'local': local_info,
            'peers': peers,
            'default_relay_url': local_info['relayUrl'],
            'ui_preferences': load_ui_preferences(self.server),
        })

    def handle_peers_viewer(self):
        if not self._require_local_peer_admin():
            return
        try:
            payload = self.read_browser_json(2048)
        except PermissionError:
            self.send_json(403, {'error': '来源无效'})
            return
        except (OSError, ValueError, TypeError):
            self.send_json(400, {'error': '请求格式无效'})
            return
        data = payload if isinstance(payload, dict) else {}
        viewer_id, visible, closing = data.get('viewer_id'), data.get('visible'), data.get('closing', False)
        if (not isinstance(viewer_id, str) or not VIEWER_ID_RE.fullmatch(viewer_id)
                or not isinstance(visible, bool) or not isinstance(closing, bool)):
            self.send_json(400, {'error': '查看者参数无效'})
            return
        count = self.server.update_local_viewer(viewer_id, visible, closing)
        self.send_json(200, {'ok': True, 'active_viewers': count})

    def handle_peers_bind(self):
        if not self._require_local_peer_admin():
            return
        try:
            payload = self.read_browser_json(8192)
        except PermissionError:
            self.send_json(403, {'error': '来源无效'})
            return
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            self.send_json(400, {'error': '请求格式无效'})
            return
        if not isinstance(payload, dict):
            self.send_json(400, {'error': '请求体必须是 JSON 对象'})
            return
        target = payload.get('slug') or payload.get('url') or ''
        pin = payload.get('pin') or ''
        relay_url = payload.get('relay_url') or ''
        alias = payload.get('alias') or ''
        local_info = self._local_computer_info()
        hub = self.server.peer_hub()
        try:
            peer = hub.bind_with_pin(
                target,
                pin,
                relay_url=relay_url or local_info['relayUrl'],
                alias=alias,
                local_agent_id=local_info.get('agentId'),
            )
        except PeerError as exc:
            self.send_json(exc.status, {'error': str(exc), 'code': exc.code})
            return
        except Exception as exc:
            self.send_json(500, {'error': f'绑定电脑失败：{str(exc)[:200]}'})
            return
        self.send_json(200, {'ok': True, 'peer': peer, 'peers': hub.list_peers()})

    def handle_peer_rename(self, agent_id):
        if not self._require_local_peer_admin():
            return
        try:
            payload = self.read_browser_json(2048)
        except PermissionError:
            self.send_json(403, {'error': '来源无效'})
            return
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            self.send_json(400, {'error': '请求格式无效'})
            return
        alias = payload.get('alias', '') if isinstance(payload, dict) else ''
        hub = self.server.peer_hub()
        try:
            peer = hub.rename_peer(agent_id, alias)
        except PeerError as exc:
            self.send_json(exc.status, {'error': str(exc), 'code': exc.code})
            return
        self.send_json(200, {'ok': True, 'peer': peer, 'peers': hub.list_peers()})

    def handle_peer_remove(self, agent_id):
        if not self._require_local_peer_admin():
            return
        if not self.valid_write_origin():
            self.send_json(403, {'error': '来源无效'})
            return
        hub = self.server.peer_hub()
        try:
            hub.remove_peer(agent_id)
        except PeerError as exc:
            self.send_json(exc.status, {'error': str(exc), 'code': exc.code})
            return
        self.send_json(200, {'ok': True, 'peers': hub.list_peers()})

    def handle_peer_reconnect(self, agent_id):
        if not self._require_local_peer_admin():
            return
        if not self.valid_write_origin():
            self.send_json(403, {'error': '来源无效'})
            return
        hub = self.server.peer_hub()
        try:
            peer = hub.reconnect_peer(agent_id)
        except PeerError as exc:
            self.send_json(exc.status, {'error': str(exc), 'code': exc.code})
            return
        self.send_json(200, {'ok': True, 'peer': peer})

    def handle_peer_proxy(self, method, agent_id, inner_path):
        if not self._require_local_peer_admin():
            return
        if method in ('POST', 'PUT') and not self.valid_write_origin():
            self.send_json(403, {'error': '来源无效'})
            return
        if not inner_path.startswith('/api/') or inner_path.startswith('/api/peers') or not safe_path(inner_path):
            self.send_json(403, {'error': '不允许转发此路径'})
            return

        principal = self.current_principal()
        if method == 'POST' and inner_path == '/api/approvals' and not (
                principal.authenticated is True and principal.kind == 'local_tool'):
            self.send_json(403, {'error': 'forbidden'})
            return
        if method == 'POST' and inner_path.startswith('/api/approvals/') and inner_path.endswith('/sync') and not (
                principal.authenticated is True and principal.kind == 'local_tool'):
            self.send_json(403, {'error': 'forbidden'})
            return
        if method == 'POST' and inner_path.startswith('/api/approvals/') and inner_path.endswith('/decide') and not (
                principal.authenticated is True and principal.kind == 'browser'):
            self.send_json(403, {'error': 'forbidden'})
            return
        query = urlsplit(self.path).query
        target = f'{inner_path}?{query}' if query else inner_path
        hub = self.server.peer_hub()
        if not hub.has_peer(agent_id):
            self.send_json(404, {'error': '未找到该远程电脑'})
            return

        # Dedicated streaming SSE path for /api/events.
        if method == 'GET' and inner_path == '/api/events':
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream; charset=utf-8')
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Accel-Buffering', 'no')
            self.send_header('Connection', 'close')
            self.end_headers()
            self.close_connection = True

            def write_chunk(chunk):
                self.wfile.write(chunk)
                self.wfile.flush()

            try:
                hub.stream_sse(agent_id, target, write_chunk)
            except (BrokenPipeError, ConnectionResetError, OSError, PeerError):
                return
            return

        # Standard buffered HTTP proxy (JSON, uploads, images, file downloads).
        body = b''
        if method in ('POST', 'PUT'):
            try:
                length = int(self.headers.get('Content-Length', '0') or '0')
            except ValueError:
                self.send_json(400, {'error': '无效的请求体长度'})
                return
            if length < 0 or length > MAX_REQUEST_BODY:
                self.send_json(413, {'error': '请求体过大'})
                return
            if length > 0:
                body = self.rfile.read(length)

        if method == 'POST' and (
                inner_path == '/api/threads' or inner_path.endswith('/followup')):
            try:
                payload = json.loads(body)
                if not isinstance(payload, dict):
                    raise ValueError('请求体必须是 JSON 对象')
                if principal.authenticated is True and principal.kind == 'browser':
                    if 'input_origin' not in payload and 'source' not in payload:
                        payload['input_origin'] = 'board'
                else:
                    for key in ('source', 'input_kind', 'provenance_verified', 'principal', 'human_verified', 'trusted_human'):
                        payload.pop(key, None)
                    payload['input_origin'] = 'bridge_api'
                body = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode('utf-8')
            except (ValueError, UnicodeError) as exc:
                self.send_json(400, {'error': str(exc)[:200]})
                return

        broker_watch = self.headers.get('X-Tower-Broker-Watch') != '0'
        fwd_headers = []
        for hname in (*REQUEST_HEADERS, 'if-none-match'):
            val = self.headers.get(hname)
            if val:
                fwd_headers.append((hname, val))

        try:
            uploaded_media = UPLOADED_SERVABLE_PATH_RE.fullmatch(inner_path) if method == 'GET' else None
            is_video_download = uploaded_media is not None and is_video_id(uploaded_media.group(2))
            proxy_timeout = 180.0 if inner_path.endswith('/uploads') or is_video_download else 25.0
            if method == 'POST' and PANEL_RPC_RE.fullmatch(inner_path):
                proxy_timeout = 120.0
            status, resp_headers, resp_body = hub.proxy_http(
                agent_id, method, target, headers=fwd_headers, body=body, timeout=proxy_timeout,
                broker_watch=broker_watch
            )
        except PeerError as exc:
            self.send_json(exc.status, {'error': str(exc), 'code': exc.code})
            return
        except Exception as exc:
            self.send_json(502, {'error': f'转发到远程电脑失败：{str(exc)[:200]}'})
            return

        content_type = 'application/octet-stream'
        extra = {}
        cache_ctrl = 'no-store'
        for name, value in resp_headers:
            low = name.lower()
            if low == 'content-type':
                content_type = value
            elif low == 'cache-control':
                cache_ctrl = value
            elif low in _SAFE_RESPONSE_HEADERS:
                extra[low] = value
        if status == 304 and 'etag' in extra:
            self._send_not_modified(extra.pop('etag'), cache_ctrl, extra)
            return
        self.send_bytes(status, resp_body, content_type, cache=cache_ctrl, extra_headers=extra)

    def handle_node_health(self, node_alias):
        if not self._require_local_peer_admin():
            return
        query = parse_qs(urlsplit(self.path).query)
        raw_timeout = (query.get('timeout_ms') or [None])[0]
        timeout = cross_nodes.DEFAULT_HEALTH_TIMEOUT
        if raw_timeout not in (None, ''):
            try:
                timeout_ms = float(raw_timeout)
                if not (100 <= timeout_ms <= 5000):
                    raise ValueError('timeout_ms out of range')
                timeout = timeout_ms / 1000.0
            except ValueError:
                self.send_json(400, {'ok': False, 'error': 'invalid timeout_ms'})
                return
        try:
            result = cross_nodes.probe_node_health(self.server, node_alias, timeout=timeout)
        except ValueError as exc:
            self.send_json(400, {'ok': False, 'error': str(exc)})
            return
        except cross_nodes.NodeOfflineError as exc:
            self.send_json(exc.status, exc.to_payload(include_online=True))
            return
        self.send_json(200, result)

    def handle_node_messages(self, node_alias, session_id):
        if not self._require_local_peer_admin():
            return
        query = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
        try:
            status, data = cross_nodes.proxy_node_messages(
                self.server, node_alias, session_id, query_params=query,
            )
        except ValueError as exc:
            self.send_json(400, {'ok': False, 'error': str(exc)})
            return
        except cross_nodes.NodeOfflineError as exc:
            self.send_json(exc.status, exc.to_payload())
            return
        if status is None:
            from tatai.web.routes import MESSAGE_PATH_RE, get_messages
            local_match = MESSAGE_PATH_RE.fullmatch(f'/api/sessions/{session_id}/messages')
            get_messages(self, f'/api/sessions/{session_id}/messages', local_match)
            return
        self.send_json(status, data)

    def handle_node_followup(self, node_alias, session_id):
        if not self._require_local_peer_admin():
            return
        if not self.valid_write_origin():
            self.send_json(403, {'ok': False, 'error': 'origin'})
            return
        try:
            kind, _target = cross_nodes.resolve_node_target(self.server, node_alias)
        except ValueError as exc:
            self.send_json(400, {'ok': False, 'error': str(exc)})
            return
        except cross_nodes.NodeOfflineError as exc:
            self.send_json(exc.status, exc.to_payload())
            return
        if kind == 'local':
            self.handle_followup(session_id)
            return
        try:
            payload = self.read_browser_json(MAX_PROMPT_BODY)
            status, data = cross_nodes.proxy_node_followup(self.server, node_alias, session_id, payload)
        except PermissionError:
            self.send_json(403, {'ok': False, 'error': 'origin'})
            return
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            self.send_json(400, {'ok': False, 'error': str(exc)[:200] or 'invalid followup payload'})
            return
        except cross_nodes.NodeOfflineError as exc:
            self.send_json(exc.status, exc.to_payload())
            return
        self.send_json(status, data)

    def _handle_node_evidence(self, proxy, node_alias, *, local_handler, args=(), create=False, decide=False):
        if not self._require_local_peer_admin():
            return
        principal = self.current_principal()
        if (create and not (principal.authenticated is True and principal.kind == 'local_tool')) or (
                decide and not (principal.authenticated is True and principal.kind == 'browser')):
            self.send_json(403, {'error': 'forbidden'})
            return
        try:
            kwargs = {}
            if create or decide:
                payload = self.read_browser_json(32768)
                args = (*args, payload)
            elif proxy in (cross_nodes.proxy_node_approvals_list, cross_nodes.proxy_node_human_inputs):
                kwargs['query_params'] = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
            elif urlsplit(self.path).query:
                raise ValueError('unsupported query')
            status, data = proxy(self.server, node_alias, *args, **kwargs)
        except PermissionError:
            self.send_json(403, {'error': 'origin'})
            return
        except (ValueError, TypeError) as exc:
            self.send_json(400, {'error': str(exc)[:200]})
            return
        except cross_nodes.NodeOfflineError as exc:
            self.send_json(exc.status, exc.to_payload())
            return
        if status is None:
            if create or decide:
                # Delegate the already-consumed body only for this invocation.
                original = self.read_browser_json
                try:
                    self.read_browser_json = lambda limit: payload
                    local_handler()
                finally:
                    self.read_browser_json = original
            else:
                local_handler()
            return
        self.send_json(status, data)

    def handle_node_approvals_list(self, node_alias):
        self._handle_node_evidence(cross_nodes.proxy_node_approvals_list, node_alias,
                                   local_handler=self.handle_get_approvals)

    def handle_node_approval_detail(self, node_alias, ticket_id):
        self._handle_node_evidence(cross_nodes.proxy_node_approval_detail, node_alias, args=(ticket_id,),
                                   local_handler=lambda: self.handle_get_approval_detail(ticket_id))

    def handle_node_approval_create(self, node_alias):
        self._handle_node_evidence(cross_nodes.proxy_node_approval_create, node_alias, create=True,
                                   local_handler=self.handle_post_approvals)

    def handle_node_human_inputs(self, node_alias, session_id):
        self._handle_node_evidence(cross_nodes.proxy_node_human_inputs, node_alias, args=(session_id,),
                                   local_handler=lambda: self.handle_get_session_human_inputs(session_id))

    def handle_node_approval_decide(self, node_alias, ticket_id):
        self._handle_node_evidence(cross_nodes.proxy_node_approval_decide, node_alias, args=(ticket_id,), decide=True,
                                   local_handler=lambda: self.handle_post_approval_decide(ticket_id))

    def handle_node_approval_sync(self, node_alias, ticket_id):
        self._handle_node_evidence(cross_nodes.proxy_node_approval_sync, node_alias, args=(ticket_id,), create=True,
                                   local_handler=lambda: self.handle_post_approval_sync(ticket_id))
