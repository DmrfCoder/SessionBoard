"""Client-side shared Feishu channel connecting a local Tower instance to RelayFeishuHub.

Uses the desktop's own ECDSA P-256 ``AgentIdentity`` (from ``<DATA_DIR>/relay/``) to authenticate on
``wss://<relay>/v1/feishu-agent``, with zero ``App ID`` / ``App Secret`` stored on the client.
"""

from concurrent.futures import ThreadPoolExecutor
import inspect
import json
import logging
import secrets
import threading
import time

from tatai.remote import envelope
from tatai.remote.constants import EnvelopeType
from tatai.remote.link import RelayEndpoint

from ..channel import ActionReply, ChannelStatus, Delivery, NotificationChannel
from .channel import action_from_event, callback_response, render
from .errors import FeishuApiError, FeishuTransportError, FeishuUnavailable, scrub
from .longconn import websockets_available

log = logging.getLogger('tatai.integrations.feishu.relay')

PING_INTERVAL = 25.0
RPC_TIMEOUT = 12.0
CONNECT_WAIT_TIMEOUT = 6.0
MAX_WS_FRAME = 128 * 1024


class RelayFeishuChannel(NotificationChannel):
    """NotificationChannel backed by the shared Tower Feishu bot on the relay server."""

    name = 'feishu'

    def __init__(
        self,
        *,
        relay_url,
        identity,
        agent_name='我的电脑',
        board_url='',
        on_card_action=None,
        on_binding_change=None,
        on_state=None,
        allow_insecure_loopback=False,
        ssl_context=None,
        reconnect_base=3.0,
    ):
        self.endpoint = RelayEndpoint(relay_url, allow_insecure_loopback=allow_insecure_loopback)
        self.identity = identity
        self.agent_name = agent_name or '我的电脑'
        self.board_url = str(board_url or '').strip()
        self._on_card_action = on_card_action
        self._on_binding_change = on_binding_change
        self._on_state = on_state
        self._ssl_context = ssl_context
        self.reconnect_base = float(reconnect_base)

        self.state = 'idle'
        self.last_error = ''
        self.conn_id = ''
        self.connected_at = None
        self.connections = 0

        self.bot_name = 'Tower'
        self.bot_longconn_state = 'idle'
        self.bot_last_error = ''
        self.bound = False
        self.open_id = ''
        self.bound_at = None
        self.bound_device_count = None
        self.pending_code = None
        self.code_expires_at = None

        self._lock = threading.RLock()
        self._send_lock = threading.Lock()
        self._connected_event = threading.Event()
        self._stop = threading.Event()
        self._sock = None
        self._thread = None
        self._workers = None
        self._pending_rpcs = {}  # req_id -> (threading.Event, list_box)

    def start(self):
        if not websockets_available():
            raise FeishuUnavailable()
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run_loop, name='feishu-relay-link', daemon=True)
        self._thread.start()

    def stop(self, timeout=4.0):
        self._stop.set()
        self._connected_event.set()
        with self._lock:
            sock = self._sock
            self._sock = None
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass
        if self._thread and self._thread is not threading.current_thread():
            self._thread.join(timeout)
        self._fail_all_rpcs('飞书共享通道已关闭')

    def close(self):
        self.stop()

    def status(self):
        with self._lock:
            st = {
                'state': self.state,
                'last_error': self.last_error or self.bot_last_error,
                'conn_id': self.conn_id,
                'connected_at': self.connected_at,
                'connections': self.connections,
                'ping_interval': int(PING_INTERVAL),
                'bot_name': self.bot_name,
                'bot_longconn_state': self.bot_longconn_state,
                'bound': self.bound,
                'open_id': self.open_id,
                'bound_at': self.bound_at,
                'bound_device_count': self.bound_device_count,
                'pending_code': self.pending_code,
                'code_expires_at': self.code_expires_at,
            }
        return st

    def channel_status(self):
        snap = self.status()
        ok = snap['state'] == 'connected' and snap['bound']
        return ChannelStatus(available=ok, actions=ok, reason=snap['last_error'], detail=snap)

    def _set_state(self, state, error=None):
        with self._lock:
            self.state = state
            if error is not None:
                self.last_error = scrub(error, 200)
            err = self.last_error
        if state == 'connected':
            self._connected_event.set()
        else:
            self._connected_event.clear()
        if self._on_state:
            try:
                self._on_state(state, err)
            except Exception:
                pass

    def _fail_all_rpcs(self, message):
        with self._lock:
            waiters = list(self._pending_rpcs.values())
            self._pending_rpcs.clear()
        for ev, box in waiters:
            if not box:
                box.append({'ok': False, 'error': message})
            ev.set()

    def _connect_once(self):
        from websockets.sync.client import connect
        kwargs = {
            'open_timeout': 10.0,
            'ping_interval': None,
            'close_timeout': 2.0,
            'max_size': MAX_WS_FRAME,
        }
        if 'proxy' in inspect.signature(connect).parameters:
            kwargs['proxy'] = None
        if self._ssl_context is not None and self.endpoint.secure:
            kwargs['ssl'] = self._ssl_context
        sock = connect(self.endpoint.feishu_agent_url, **kwargs)
        try:
            raw_chal = sock.recv(timeout=10.0)
            if not isinstance(raw_chal, (bytes, bytearray)):
                raise FeishuTransportError('共享飞书网关未返回认证挑战')
            chal = envelope.parse_envelope(raw_chal)
            if chal.type != EnvelopeType.CHALLENGE:
                raise FeishuTransportError('共享飞书网关握手类型异常')
            auth_frame = envelope.sign_relay_auth(self.identity, self.endpoint.relay_host, chal.nonce)
            sock.send(auth_frame)

            raw_ready = sock.recv(timeout=10.0)
            if isinstance(raw_ready, (bytes, bytearray)):
                try:
                    err_env = envelope.parse_envelope(raw_ready)
                    raise FeishuTransportError(f'共享飞书网关拒绝连接（错误码 {err_env.code}）')
                except FeishuTransportError:
                    raise
                except Exception:
                    raise FeishuTransportError('共享飞书网关返回了意外二进制帧') from None
            ready = json.loads(raw_ready)
            if not isinstance(ready, dict) or ready.get('type') != 'ready':
                raise FeishuTransportError('共享飞书网关未返回就绪信息')
            return sock, ready
        except Exception:
            try:
                sock.close()
            except Exception:
                pass
            raise

    def _apply_ready_or_binding(self, payload):
        notify_payload = None
        with self._lock:
            if 'bot_name' in payload and isinstance(payload['bot_name'], str):
                self.bot_name = payload['bot_name'] or 'Tower'
            if 'longconn_state' in payload and isinstance(payload['longconn_state'], str):
                self.bot_longconn_state = payload['longconn_state']
            if 'last_error' in payload and isinstance(payload['last_error'], str):
                self.bot_last_error = payload['last_error']
            prev_bound = (self.bound, self.open_id, self.bound_device_count)
            self.bound = bool(payload.get('bound'))
            self.open_id = str(payload.get('open_id') or '') if self.bound else ''
            self.bound_at = payload.get('bound_at') if self.bound else None
            raw_count = payload.get('bound_device_count')
            if isinstance(raw_count, int) and not isinstance(raw_count, bool) and raw_count >= 0:
                self.bound_device_count = raw_count if self.bound else 0
            elif not self.bound:
                self.bound_device_count = 0
            if self.bound:
                self.pending_code = None
                self.code_expires_at = None
            elif 'pending_code' in payload:
                self.pending_code = payload.get('pending_code')
                self.code_expires_at = payload.get('code_expires_at')
            if (self.bound, self.open_id, self.bound_device_count) != prev_bound or payload.get('type') in ('ready', 'binding_updated'):
                notify_payload = {
                    'bound': self.bound,
                    'open_id': self.open_id,
                    'bound_at': self.bound_at,
                    'bound_device_count': self.bound_device_count,
                    'bot_name': self.bot_name,
                }
        if notify_payload is not None and callable(self._on_binding_change):
            try:
                self._on_binding_change(notify_payload)
            except Exception:
                log.exception('on_binding_change callback failed')

    def _run_loop(self):
        from websockets import exceptions as ws_exc
        self._workers = ThreadPoolExecutor(max_workers=4, thread_name_prefix='feishu-relay-cb')
        failures = 0
        try:
            while not self._stop.is_set():
                self._set_state('connecting' if failures == 0 and not self.connections else 'reconnecting')
                try:
                    sock, ready = self._connect_once()
                except Exception as exc:
                    failures += 1
                    self._set_state('reconnecting', exc)
                    delay = min(30.0, self.reconnect_base * (2 ** min(failures - 1, 4)))
                    self._stop.wait(delay)
                    continue

                failures = 0
                with self._lock:
                    self._sock = sock
                    self.connections += 1
                    self.connected_at = time.time()
                    self.conn_id = f'relay-{self.connections}'
                self._apply_ready_or_binding(ready)
                need_meta_sync = self.bound and (
                    (self.agent_name and ready.get('agent_name') != self.agent_name)
                    or (self.board_url and ready.get('board_url') != self.board_url)
                )
                if need_meta_sync:
                    try:
                        payload = {'type': 'update_agent_name', 'agent_name': self.agent_name}
                        if self.board_url:
                            payload['board_url'] = self.board_url
                        self._send_raw(payload)
                    except Exception:
                        pass
                self._set_state('connected', '')

                last_ping = time.monotonic()
                try:
                    while not self._stop.is_set():
                        now_m = time.monotonic()
                        if now_m - last_ping >= PING_INTERVAL:
                            self._send_raw({'type': 'ping', 'ts': int(time.time())})
                            last_ping = now_m
                        try:
                            raw = sock.recv(timeout=1.0)
                        except TimeoutError:
                            continue
                        except ws_exc.ConnectionClosed as exc:
                            raise FeishuTransportError(f'连接断开：{type(exc).__name__}') from None
                        if not isinstance(raw, str):
                            continue
                        try:
                            msg = json.loads(raw)
                        except ValueError:
                            continue
                        if not isinstance(msg, dict):
                            continue
                        mtype = msg.get('type')
                        if mtype == 'pong':
                            continue
                        if mtype == 'reply':
                            req_id = str(msg.get('req_id') or '')
                            with self._lock:
                                waiter = self._pending_rpcs.get(req_id)
                            if waiter is not None:
                                waiter[1].append(msg)
                                waiter[0].set()
                        elif mtype == 'binding_updated':
                            self._apply_ready_or_binding(msg)
                        elif mtype == 'bot_state':
                            with self._lock:
                                self.bot_longconn_state = str(msg.get('longconn_state') or 'idle')
                                self.bot_last_error = str(msg.get('last_error') or '')
                            if self._on_state:
                                try:
                                    self._on_state(self.state, self.bot_last_error)
                                except Exception:
                                    pass
                        elif mtype == 'card_action':
                            req_id = str(msg.get('req_id') or '')
                            ev_data = msg.get('event')
                            if req_id and isinstance(ev_data, dict):
                                self._workers.submit(self._dispatch_card_action, req_id, ev_data)
                except Exception as exc:
                    if not self._stop.is_set():
                        self.last_error = scrub(exc, 200)
                finally:
                    with self._lock:
                        if self._sock is sock:
                            self._sock = None
                    try:
                        sock.close()
                    except Exception:
                        pass
                    self._fail_all_rpcs('与共享飞书网关的连接已断开，请重试')
                if not self._stop.is_set():
                    self._set_state('reconnecting')
                    self._stop.wait(2.0)
        finally:
            self._set_state('stopped')
            if self._workers is not None:
                self._workers.shutdown(wait=False)
                self._workers = None

    def _dispatch_card_action(self, req_id, event):
        resp = None
        if callable(self._on_card_action):
            try:
                raw_reply = self._on_card_action(event)
                if isinstance(raw_reply, ActionReply):
                    resp = callback_response(raw_reply)
                elif isinstance(raw_reply, dict):
                    resp = raw_reply
            except Exception as exc:
                log.warning('shared feishu card action failed: %s', scrub(exc, 160))
                resp = callback_response(ActionReply('处理失败，请到看板查看', 'error'))
        try:
            self._send_raw({'type': 'card_action_reply', 'req_id': req_id, 'response': resp})
        except Exception:
            pass

    def _send_raw(self, payload):
        with self._lock:
            sock = self._sock
        if sock is None:
            raise FeishuTransportError('尚未连接至 Tower 飞书网关')
        raw = json.dumps(payload, ensure_ascii=False, separators=(',', ':'))
        with self._send_lock:
            sock.send(raw)

    def _rpc(self, payload, *, timeout=RPC_TIMEOUT):
        if self.state != 'connected' and not self._stop.is_set():
            self._connected_event.wait(timeout=CONNECT_WAIT_TIMEOUT)
        req_id = 'rpc_' + secrets.token_hex(8)
        msg = dict(payload, req_id=req_id)
        ev = threading.Event()
        box = []
        with self._lock:
            self._pending_rpcs[req_id] = (ev, box)
        try:
            self._send_raw(msg)
            if not ev.wait(timeout=timeout) or not box:
                raise FeishuTransportError('请求 Tower 飞书网关超时，请稍后重试')
            reply = box[0]
            if not reply.get('ok'):
                raise FeishuApiError(str(reply.get('error') or '飞书网关调用失败'))
            return reply
        finally:
            with self._lock:
                self._pending_rpcs.pop(req_id, None)

    # -- Binding RPCs ---------------------------------------------------------------------------

    def sync_agent_meta(self, *, agent_name=None, board_url=None):
        if agent_name is not None:
            self.agent_name = str(agent_name or '').strip() or '我的电脑'
        if board_url is not None:
            self.board_url = str(board_url or '').strip()
        if not self.bound or self.state != 'connected':
            return False
        payload = {'type': 'update_agent_name', 'agent_name': self.agent_name}
        if self.board_url:
            payload['board_url'] = self.board_url
        try:
            self._send_raw(payload)
            return True
        except Exception:
            return False

    def request_bind_code(self, agent_name=None, board_url=None):
        payload = {
            'type': 'request_bind_code',
            'agent_name': agent_name or self.agent_name,
        }
        burl = str(board_url if board_url is not None else self.board_url).strip()
        if burl:
            payload['board_url'] = burl
        reply = self._rpc(payload)
        code = str(reply.get('code') or '')
        exp = reply.get('expires_at')
        with self._lock:
            self.pending_code = code
            self.code_expires_at = exp
            if isinstance(reply.get('bot_name'), str) and reply['bot_name']:
                self.bot_name = reply['bot_name']
        return {
            'code': code,
            'expires_at': exp,
            'bot_name': self.bot_name,
        }

    def bind_by_identifier(self, id_type, target_id, agent_name=None, board_url=None):
        payload = {
            'type': 'bind_by_identifier',
            'id_type': id_type,
            'id': target_id,
            'agent_name': agent_name or self.agent_name,
        }
        burl = str(board_url if board_url is not None else self.board_url).strip()
        if burl:
            payload['board_url'] = burl
        reply = self._rpc(payload)
        return {'ok': True, 'message_id': reply.get('message_id')}

    def unbind(self):
        self._rpc({'type': 'unbind'})
        with self._lock:
            self.bound = False
            self.open_id = ''
            self.bound_at = None
            self.bound_device_count = 0
            self.pending_code = None
            self.code_expires_at = None
        return {'ok': True}

    # -- NotificationChannel implementation -----------------------------------------------------

    def deliver(self, notice, idempotency_key=None):
        if notice.kind == 'text' and not notice.data.get('as_card'):
            reply = self._rpc({
                'type': 'send_message',
                'msg_type': 'text',
                'text': notice.data.get('text') or '',
                'idempotency_key': idempotency_key,
            })
        else:
            reply = self._rpc({
                'type': 'send_message',
                'msg_type': 'interactive',
                'card': render(notice),
                'idempotency_key': idempotency_key,
            })
        return Delivery(self.name, str(reply['message_id']))

    def update(self, delivery, notice):
        if delivery.channel != self.name:
            raise ValueError('delivery belongs to channel %r' % delivery.channel)
        if notice.kind == 'text' and not notice.data.get('as_card'):
            raise ValueError('a text message cannot be updated; send a card instead')
        self._rpc({
            'type': 'update_card',
            'message_id': delivery.message_id,
            'card': render(notice),
        })
