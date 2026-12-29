"""Production Tower Relay Server implementing Relay Protocol v1 (section 9).

Zero-plaintext forwarding daemon: inspects only outer binary envelopes, verifies self-certifying
agent challenge signatures bound to ``relay_hosts``, routes opaque encrypted frames between one
agent link and up to ``max_clients`` browser/device links, and enforces timeouts, backpressure,
and replacement cooldowns.
"""

import argparse
import asyncio
from collections import defaultdict, deque
import json
import logging
import os
from pathlib import Path
import signal
import sys
import time
from urllib.parse import urlsplit

from . import envelope
from .constants import (
    DEFAULT_MAX_CLIENTS,
    EnvelopeType,
    ErrorCode,
    MAX_ENVELOPE_SIZE,
    MAX_INNER_MESSAGE_SIZE,
    PING_SIZE,
    BrokerGrantFlags, BrokerKind, BrokerStatus, BrokerSubFlags, MAX_BROKER_DEMAND_TOPICS,
)
from .errors import RelayProtocolError
from .broker_store import BrokerQuery, BrokerStore

LOG = logging.getLogger('tower.relay')

AGENT_AUTH_TIMEOUT = 10.0
CLIENT_OPEN_TIMEOUT = 5.0
CLIENT_READY_TIMEOUT = 30.0
IDLE_PING_SECONDS = 30.0
IDLE_TIMEOUT_SECONDS = 90.0
FLUSH_CLOSE_TIMEOUT = 2.0

MAX_AGENT_DIALS_PER_IP_MIN = 10
MAX_CLIENT_OPENS_PER_IP_MIN = 30
MAX_UNREADY_PER_AGENT = 4
MAX_UNREADY_PER_IP = 8
MAX_REPLACEMENTS_PER_MIN = 6
REPLACEMENT_COOLDOWN_SECONDS = 60.0
CLIENT_SEND_QUEUE_MAX = 512
BROKER_MISS_TIMEOUT = 10.0


def _load_websockets():
    from websockets.asyncio.server import serve
    from websockets.datastructures import Headers
    from websockets.exceptions import ConnectionClosed
    from websockets.http11 import Response
    return serve, Headers, ConnectionClosed, Response


class _SlidingCounter:
    """Bounded per-key sliding-window event counter."""

    def __init__(self, window_seconds=60.0):
        self.window = float(window_seconds)
        self._events = defaultdict(deque)

    def allow(self, key, limit, now=None):
        now = time.monotonic() if now is None else now
        cutoff = now - self.window
        q = self._events[key]
        while q and q[0] <= cutoff:
            q.popleft()
        if len(q) >= limit:
            return False
        q.append(now)
        if len(self._events) > 4096:
            stale = [k for k, dq in self._events.items() if not dq or dq[-1] <= cutoff]
            for k in stale:
                self._events.pop(k, None)
        return True


class _ClientConn:
    def __init__(self, conn_id, ws, ip, release_ip_unready, *, started, agent_short_id):
        self.conn_id = conn_id
        self.started = started
        self.agent_short_id = agent_short_id
        self.ws = ws
        self.ip = ip
        self.ready = False
        self._unready_released = False
        self._release_ip_unready = release_ip_unready
        self.last_recv = time.monotonic()
        self.last_ping = 0.0
        self.queue = asyncio.Queue(maxsize=CLIENT_SEND_QUEUE_MAX)
        self.closed = False
        self.failing = False
        self.flushing = False
        self.granted_channels = set()
        self.broker_subscriptions = {}
        self.unready_task = None
        self.writer_task = None

    def log(self, event, source, code, ws_code, *, level=logging.INFO):
        LOG.log(level, 'relay client %s: agent_short_id=%s conn_id=%d source=%s code=%d ws_code=%d '
                'duration_ms=%d queue_len=%d', event, self.agent_short_id, self.conn_id, source, code,
                ws_code, int((time.monotonic() - self.started) * 1000), self.queue.qsize())

    def mark_ready_or_closed(self):
        if not self._unready_released:
            self._unready_released = True
            self._release_ip_unready(self.ip)
        self.ready = True
        if self.unready_task is not None:
            self.unready_task.cancel()
            self.unready_task = None


class _AgentSlot:
    def __init__(self, agent_id, ws):
        self.agent_id = agent_id
        self.ws = ws
        self.slug = None
        self.conns = {}
        self.next_conn = 1
        self.last_recv = time.monotonic()
        self.last_ping = 0.0
        self.send_lock = asyncio.Lock()
        self.broker_enabled = False
        self.broker_demands = {}
        self.broker_pending = {}
        self.broker_epochs = {}

    def unready_count(self):
        return sum(1 for c in self.conns.values() if not c.ready)

    async def send(self, frame):
        async with self.send_lock:
            await self.ws.send(frame)


SLUG_STALE_SECONDS = 90 * 86400.0


class RelayServer:
    """Asyncio Relay Protocol v1 server."""

    def __init__(
        self,
        *,
        listen_host='127.0.0.1',
        listen_port=50560,
        relay_hosts=('jofun.net',),
        max_clients=DEFAULT_MAX_CLIENTS,
        max_devices=10,
        daily_quota_mib=0,
        state_file='',
        feishu_hub=None,
    ):
        if not relay_hosts:
            raise ValueError('at least one relay_host is required')
        self.listen_host = listen_host
        self.listen_port = int(listen_port)
        self.relay_hosts = tuple(envelope.normalize_relay_host(h) for h in relay_hosts)
        self.max_clients = int(max_clients)
        self.max_devices = int(max_devices)
        self.daily_quota_mib = int(daily_quota_mib)
        self.state_file = Path(state_file) if state_file else None
        self.feishu_hub = feishu_hub

        self.agents = {}
        self.broker_store = BrokerStore()
        self._slug_owners = {}
        self._load_state()
        if self.feishu_hub is not None and hasattr(self.feishu_hub, 'set_board_url_resolver'):
            self.feishu_hub.set_board_url_resolver(
                self.board_url_for_agent,
                board_base_url=self.public_board_base_url(),
            )
        self._agent_ip_rate = _SlidingCounter(60.0)
        self._client_ip_rate = _SlidingCounter(60.0)
        self._ip_unready = defaultdict(int)
        self._replace_times = defaultdict(deque)
        self._replace_cooldown_until = {}
        self._ws_server = None
        self._stopping = False
        self._serve, self._Headers, self._ConnectionClosed, self._Response = _load_websockets()

    @property
    def bound_port(self):
        if self._ws_server and self._ws_server.sockets:
            return self._ws_server.sockets[0].getsockname()[1]
        return self.listen_port

    async def start(self):
        self._stopping = False
        self._ws_server = await self._serve(
            self._ws_handler,
            self.listen_host,
            self.listen_port,
            process_request=self._http_request,
            compression=None,
            max_size=128 * 1024,
            ping_interval=None,
        )
        if self.feishu_hub is not None:
            self.feishu_hub.start(asyncio.get_running_loop())
        LOG.info(
            'Tower relay listening on %s:%d for hosts=%s',
            self.listen_host,
            self.bound_port,
            ','.join(self.relay_hosts),
        )
        return self

    async def stop(self):
        if self._stopping:
            return
        self._stopping = True
        if self._ws_server is not None:
            self._ws_server.close()
        slots = list(self.agents.values())
        self.agents.clear()
        tasks = []
        for slot in slots:
            self._clear_broker_slot(slot)
            self.broker_store.drop_agent(slot.agent_id)
            for conn in list(slot.conns.values()):
                conn.mark_ready_or_closed()
                tasks.append(self._send_error_and_close(conn.ws, ErrorCode.SHUTDOWN))
            slot.conns.clear()
            tasks.append(self._send_error_and_close(slot.ws, ErrorCode.SHUTDOWN))
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if self.feishu_hub is not None:
            await self.feishu_hub.stop()
        if self._ws_server is not None:
            await self._ws_server.wait_closed()

    def _load_state(self):
        if not self.state_file or not self.state_file.is_file():
            return
        try:
            doc = json.loads(self.state_file.read_text(encoding='utf-8'))
            slugs = doc.get('slugs', {}) if isinstance(doc, dict) else {}
            for raw_slug, item in slugs.items():
                slug = envelope.normalize_slug(raw_slug)
                aid = bytes.fromhex(item['agent_id'])
                if len(aid) == 32:
                    self._slug_owners[slug] = {
                        'agent_id': aid,
                        'updated_at': float(item.get('updated_at') or 0.0),
                    }
        except Exception:
            LOG.warning('failed to read slug state file; starting fresh')

    def _save_state(self):
        if not self.state_file:
            return
        try:
            self.state_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.state_file.with_suffix('.tmp')
            payload = {
                'slugs': {
                    slug: {
                        'agent_id': info['agent_id'].hex(),
                        'updated_at': info['updated_at'],
                    }
                    for slug, info in self._slug_owners.items()
                }
            }
            tmp.write_text(json.dumps(payload, indent=2) + '\n', encoding='utf-8')
            os.replace(tmp, self.state_file)
        except Exception:
            LOG.warning('failed to persist slug state file')

    def public_board_base_url(self):
        host = self.relay_hosts[0]
        bare = host.rsplit(':', 1)[0].strip('[]') if ':' in host and not host.endswith(']') else host.strip('[]')
        scheme = 'http' if bare in ('127.0.0.1', 'localhost', '::1') else 'https'
        return f'{scheme}://{host}/tower'

    def slug_for_agent(self, agent_id_hex):
        target = str(agent_id_hex or '').strip().lower()
        if not target:
            return ''
        for slug, info in self._slug_owners.items():
            aid = info.get('agent_id')
            if isinstance(aid, (bytes, bytearray)) and aid.hex() == target:
                return slug
        return ''

    def board_url_for_agent(self, agent_id_hex):
        slug = self.slug_for_agent(agent_id_hex)
        if not slug:
            return ''
        return f'{self.public_board_base_url()}/{slug}/'

    def _register_agent_slug(self, slot, slug):
        now_wall = time.time()
        existing = self._slug_owners.get(slug)
        if existing is not None and existing['agent_id'] != slot.agent_id:
            owner_online = existing['agent_id'] in self.agents
            fresh = (now_wall - existing['updated_at']) < SLUG_STALE_SECONDS
            if owner_online or fresh:
                return ErrorCode.SLUG_TAKEN
        changed = False
        for old_slug, info in list(self._slug_owners.items()):
            if info['agent_id'] == slot.agent_id and old_slug != slug:
                self._slug_owners.pop(old_slug, None)
                changed = True
        if existing is None or existing['agent_id'] != slot.agent_id:
            changed = True
        self._slug_owners[slug] = {'agent_id': slot.agent_id, 'updated_at': now_wall}
        slot.slug = slug
        if changed:
            self._save_state()
            if self.feishu_hub is not None and hasattr(self.feishu_hub, 'on_agent_slug_updated'):
                try:
                    self.feishu_hub.on_agent_slug_updated(slot.agent_id.hex(), slug)
                except Exception:
                    pass
        return ErrorCode.OK

    def _http_request(self, connection, request):
        path = urlsplit(request.path).path
        if path in ('/healthz', '/tower/healthz'):
            health_doc = {
                'ok': True,
                'agents_online': len(self.agents),
                'broker_v1': True,
                'broker_cached_bytes': self.broker_store.cached_bytes,
                'broker_topics': self.broker_store.topic_count,
            }
            if self.feishu_hub is not None:
                health_doc['feishu_bot'] = self.feishu_hub.public_health()
            payload = json.dumps(health_doc).encode('utf-8')
            headers = self._Headers([
                ('Content-Type', 'application/json; charset=utf-8'),
                ('Cache-Control', 'no-store'),
            ])
            return self._Response(200, 'OK', headers, payload)
        if path in (
            '/v1/agent', '/v1/client', '/v1/feishu-agent',
            '/tower/v1/agent', '/tower/v1/client', '/tower/v1/feishu-agent',
        ):
            return None
        headers = self._Headers([
            ('Content-Type', 'text/plain; charset=utf-8'),
            ('Cache-Control', 'no-store'),
        ])
        return self._Response(404, 'Not Found', headers, b'not found\n')

    def _peer_ip(self, ws):
        addr = getattr(ws, 'remote_address', None)
        ip = addr[0] if isinstance(addr, tuple) and addr else 'unknown'
        if ip in ('127.0.0.1', '::1', '::ffff:127.0.0.1'):
            forwarded = ws.request.headers.get('X-Real-IP', '').strip()
            if forwarded:
                return forwarded
        return ip

    def _inc_ip_unready(self, ip):
        self._ip_unready[ip] += 1

    def _dec_ip_unready(self, ip):
        cur = self._ip_unready.get(ip, 0)
        if cur <= 1:
            self._ip_unready.pop(ip, None)
        else:
            self._ip_unready[ip] = cur - 1

    async def _send_error_and_close(self, ws, code):
        try:
            await ws.send(envelope.encode_error(code))
        except Exception:
            pass
        try:
            await ws.close(4000 + int(code))
        except Exception:
            pass

    def _verify_agent_auth(self, nonce, agent_public, signature):
        for host in self.relay_hosts:
            try:
                return envelope.verify_relay_auth(host, nonce, agent_public, signature)
            except RelayProtocolError:
                continue
        raise RelayProtocolError(ErrorCode.AGENT_AUTH_FAILED, 'relay challenge signature invalid')

    def _check_replacement_allowed(self, agent_id, now):
        until = self._replace_cooldown_until.get(agent_id, 0.0)
        if now < until:
            return False
        dq = self._replace_times[agent_id]
        cutoff = now - 60.0
        while dq and dq[0] <= cutoff:
            dq.popleft()
        if len(dq) >= MAX_REPLACEMENTS_PER_MIN:
            self._replace_cooldown_until[agent_id] = now + REPLACEMENT_COOLDOWN_SECONDS
            return False
        dq.append(now)
        return True

    async def _ws_handler(self, ws):
        path = urlsplit(ws.request.path).path
        if path in ('/v1/agent', '/tower/v1/agent'):
            await self._handle_agent(ws)
        elif path in ('/v1/client', '/tower/v1/client'):
            await self._handle_client(ws)
        elif path in ('/v1/feishu-agent', '/tower/v1/feishu-agent'):
            await self._handle_feishu_agent(ws)
        else:
            await self._send_error_and_close(ws, ErrorCode.PROTOCOL_ERROR)

    async def _handle_feishu_agent(self, ws):
        if self.feishu_hub is None:
            await self._send_error_and_close(ws, ErrorCode.UNSUPPORTED_VERSION)
            return
        ip = self._peer_ip(ws)
        if not self._agent_ip_rate.allow(ip, MAX_AGENT_DIALS_PER_IP_MIN * 2):
            await self._send_error_and_close(ws, ErrorCode.RATE_LIMITED)
            return
        nonce = os.urandom(32)
        try:
            await ws.send(envelope.encode_challenge(nonce))
            msg = await self._recv_binary_envelope(ws, timeout=AGENT_AUTH_TIMEOUT)
            if msg.type != EnvelopeType.AGENT_AUTH:
                raise RelayProtocolError(ErrorCode.UNEXPECTED_MESSAGE, 'expected AGENT_AUTH')
            agent_id = self._verify_agent_auth(nonce, msg.agent_public, msg.signature)
        except self._ConnectionClosed:
            return
        except RelayProtocolError as exc:
            await self._send_error_and_close(ws, exc.code)
            return
        try:
            await self.feishu_hub.handle_agent_ws(ws, agent_id)
        except self._ConnectionClosed:
            return

    async def _recv_binary_envelope(self, ws, timeout=None):
        try:
            if timeout is not None:
                raw = await asyncio.wait_for(ws.recv(), timeout=timeout)
            else:
                raw = await ws.recv()
        except asyncio.TimeoutError:
            raise RelayProtocolError(ErrorCode.TIMEOUT, 'timed out') from None
        if isinstance(raw, str):
            raise RelayProtocolError(ErrorCode.PROTOCOL_ERROR, 'text frame not allowed')
        return envelope.parse_envelope(raw)

    async def _handle_agent(self, ws):
        ip = self._peer_ip(ws)
        if not self._agent_ip_rate.allow(ip, MAX_AGENT_DIALS_PER_IP_MIN):
            await self._send_error_and_close(ws, ErrorCode.RATE_LIMITED)
            return

        nonce = os.urandom(32)
        try:
            await ws.send(envelope.encode_challenge(nonce))
            msg = await self._recv_binary_envelope(ws, timeout=AGENT_AUTH_TIMEOUT)
            if msg.type != EnvelopeType.AGENT_AUTH:
                raise RelayProtocolError(ErrorCode.UNEXPECTED_MESSAGE, 'expected AGENT_AUTH')
            agent_id = self._verify_agent_auth(nonce, msg.agent_public, msg.signature)
        except self._ConnectionClosed:
            return
        except RelayProtocolError as exc:
            await self._send_error_and_close(ws, exc.code)
            return

        now = time.monotonic()
        old = self.agents.get(agent_id)
        if old is not None:
            if not self._check_replacement_allowed(agent_id, now):
                await self._send_error_and_close(ws, ErrorCode.RATE_LIMITED)
                return
        elif now < self._replace_cooldown_until.get(agent_id, 0.0):
            await self._send_error_and_close(ws, ErrorCode.RATE_LIMITED)
            return

        slot = _AgentSlot(agent_id, ws)
        slot.broker_enabled = ws.request.headers.get('X-Tower-Broker', '') == '1'
        # The source establishes a fresh baseline after replacement/reconnect.
        self.broker_store.drop_agent(agent_id)
        self.agents[agent_id] = slot
        short_id = agent_id.hex()[:8]

        if old is not None:
            LOG.info('agent %s replaced previous connection', short_id)
            asyncio.create_task(self._drop_replaced_slot(old))
        else:
            LOG.info('agent %s online', short_id)

        try:
            await slot.send(
                envelope.encode_agent_ready(
                    agent_id,
                    self.max_clients,
                    self.max_devices,
                    MAX_ENVELOPE_SIZE,
                    self.daily_quota_mib,
                )
            )
            if slot.broker_enabled:
                await slot.send(envelope.encode_broker_cap(1, self.broker_store.max_object_bytes,
                                                          self.broker_store.max_agent_cache_bytes))
        except self._ConnectionClosed:
            if self.agents.get(agent_id) is slot:
                self.agents.pop(agent_id, None)
                self.broker_store.drop_agent(agent_id)
            self._clear_broker_slot(slot)
            return

        watchdog = asyncio.create_task(self._agent_watchdog(slot))
        try:
            while True:
                msg = await self._recv_binary_envelope(ws)
                slot.last_recv = time.monotonic()
                if msg.type == EnvelopeType.PING:
                    await slot.send(envelope.encode_ping(EnvelopeType.PONG, msg.payload))
                elif msg.type == EnvelopeType.PONG:
                    continue
                elif msg.type in (EnvelopeType.BROKER_GRANT, EnvelopeType.BROKER_PUB,
                                  EnvelopeType.BROKER_PURGE, EnvelopeType.BROKER_PULL_ERR):
                    if not slot.broker_enabled or self.agents.get(agent_id) is not slot:
                        raise RelayProtocolError(ErrorCode.UNEXPECTED_MESSAGE, 'broker not enabled')
                    await self._handle_broker_agent(slot, msg)
                elif msg.type == EnvelopeType.AGENT_SLUG:
                    ack_code = self._register_agent_slug(slot, msg.slug)
                    await slot.send(envelope.encode_agent_slug_ack(ack_code, msg.slug))
                elif msg.type == EnvelopeType.CONN_READY:
                    conn = slot.conns.get(msg.conn_id)
                    if conn is not None:
                        conn.mark_ready_or_closed()
                elif msg.type == EnvelopeType.DATA:
                    conn = slot.conns.get(msg.conn_id)
                    if conn is None or conn.closed:
                        continue
                    if len(msg.payload) > MAX_INNER_MESSAGE_SIZE:
                        await self._fail_client_from_relay(slot, conn, ErrorCode.MESSAGE_TOO_LARGE)
                        continue
                    try:
                        conn.queue.put_nowait(('DATA', envelope.encode_client_data(msg.payload)))
                    except asyncio.QueueFull:
                        conn.log('queue_full', 'relay', ErrorCode.FLOW_CONTROL_ERROR,
                                 4000 + ErrorCode.FLOW_CONTROL_ERROR, level=logging.WARNING)
                        await self._fail_client_from_relay(slot, conn, ErrorCode.FLOW_CONTROL_ERROR)
                elif msg.type == EnvelopeType.CONN_CLOSE:
                    conn = slot.conns.pop(msg.conn_id, None)
                    if conn is not None and not conn.closed:
                        conn.closed = True
                        conn.flushing = True
                        conn.mark_ready_or_closed()
                        await self._broker_remove_client(slot, conn)
                        asyncio.create_task(self._flush_and_close_client(conn, 4000 + int(msg.code)))
                else:
                    raise RelayProtocolError(ErrorCode.UNEXPECTED_MESSAGE, 'unexpected agent envelope')
        except self._ConnectionClosed:
            pass
        except RelayProtocolError as exc:
            await self._send_error_and_close(ws, exc.code)
        finally:
            watchdog.cancel()
            self._clear_broker_slot(slot)
            if self.agents.get(agent_id) is slot:
                self.broker_store.drop_agent(agent_id)
                self.agents.pop(agent_id, None)
                LOG.info('agent %s offline', short_id)
                for conn in list(slot.conns.values()):
                    conn.log('closed', 'agent', ErrorCode.AGENT_OFFLINE, 4000 + ErrorCode.AGENT_OFFLINE)
                    conn.closed = True
                    conn.mark_ready_or_closed()
                    asyncio.create_task(self._send_error_and_close(conn.ws, ErrorCode.AGENT_OFFLINE))
                slot.conns.clear()

    async def _drop_replaced_slot(self, old):
        self._clear_broker_slot(old)
        conns = list(old.conns.values())
        old.conns.clear()
        tasks = [self._send_error_and_close(old.ws, ErrorCode.REPLACED)]
        for conn in conns:
            conn.log('closed', 'agent', ErrorCode.REPLACED, 4000 + ErrorCode.REPLACED)
            conn.closed = True
            conn.mark_ready_or_closed()
            tasks.append(self._send_error_and_close(conn.ws, ErrorCode.REPLACED))
        await asyncio.gather(*tasks, return_exceptions=True)

    async def _flush_and_close_client(self, conn, ws_close_code):
        try:
            await asyncio.wait_for(conn.queue.put(('CLOSE', ws_close_code)), timeout=FLUSH_CLOSE_TIMEOUT)
            if conn.writer_task is not None:
                await asyncio.wait_for(conn.writer_task, timeout=FLUSH_CLOSE_TIMEOUT)
        except Exception:
            if conn.writer_task is not None:
                conn.writer_task.cancel()
            try:
                await conn.ws.close(ws_close_code)
            except Exception:
                pass
        finally:
            conn.log('closed', 'agent', ws_close_code - 4000, ws_close_code)

    async def _fail_client_from_relay(self, slot, conn, error_code):
        if slot.conns.pop(conn.conn_id, None) is not conn:
            return
        conn.closed = True
        conn.mark_ready_or_closed()
        await self._broker_remove_client(slot, conn)
        conn.log('closed', 'relay', error_code, 4000 + error_code, level=logging.WARNING)
        asyncio.create_task(self._send_error_and_close(conn.ws, error_code))
        try:
            await slot.send(envelope.encode_conn(EnvelopeType.CONN_CLOSED, conn.conn_id, error_code))
        except Exception:
            pass

    async def _agent_watchdog(self, slot):
        try:
            while True:
                await asyncio.sleep(5.0)
                now = time.monotonic()
                idle = now - slot.last_recv
                if idle >= IDLE_TIMEOUT_SECONDS:
                    await self._send_error_and_close(slot.ws, ErrorCode.TIMEOUT)
                    return
                if idle >= IDLE_PING_SECONDS and (now - slot.last_ping) >= IDLE_PING_SECONDS:
                    slot.last_ping = now
                    try:
                        await slot.send(envelope.encode_ping(EnvelopeType.PING, os.urandom(PING_SIZE)))
                    except Exception:
                        return
        except asyncio.CancelledError:
            return

    async def _handle_client(self, ws):
        started = time.monotonic()
        agent_short_id = '-'

        async def reject(code):
            LOG.warning('relay client rejected: agent_short_id=%s conn_id=0 source=relay code=%d ws_code=%d '
                        'duration_ms=%d queue_len=0', agent_short_id, code, 4000 + code,
                        int((time.monotonic() - started) * 1000))
            await self._send_error_and_close(ws, code)

        ip = self._peer_ip(ws)
        if not self._client_ip_rate.allow(ip, MAX_CLIENT_OPENS_PER_IP_MIN):
            await reject(ErrorCode.RATE_LIMITED)
            return

        try:
            opened = await self._recv_binary_envelope(ws, timeout=CLIENT_OPEN_TIMEOUT)
            if opened.type not in (EnvelopeType.CLIENT_OPEN, EnvelopeType.CLIENT_OPEN_SLUG):
                raise RelayProtocolError(ErrorCode.UNEXPECTED_MESSAGE, 'expected CLIENT_OPEN')
        except self._ConnectionClosed:
            LOG.info('relay client closed: agent_short_id=- conn_id=0 source=client code=%d ws_code=%d '
                     'duration_ms=%d queue_len=0', ErrorCode.SHUTDOWN, ws.close_code or 1006,
                     int((time.monotonic() - started) * 1000))
            return
        except RelayProtocolError as exc:
            await reject(exc.code)
            return

        if opened.type == EnvelopeType.CLIENT_OPEN_SLUG:
            entry = self._slug_owners.get(opened.slug)
            if entry is None:
                await reject(ErrorCode.SLUG_NOT_FOUND)
                return
            target_agent_id = entry['agent_id']
            opened_by_slug = True
        else:
            target_agent_id = opened.agent_id
            opened_by_slug = False

        agent_short_id = target_agent_id.hex()[:8]
        slot = self.agents.get(target_agent_id)
        if slot is None:
            await reject(ErrorCode.AGENT_OFFLINE)
            return
        if self._ip_unready.get(ip, 0) >= MAX_UNREADY_PER_IP:
            await reject(ErrorCode.RATE_LIMITED)
            return
        if len(slot.conns) >= self.max_clients or slot.unready_count() >= MAX_UNREADY_PER_AGENT:
            await reject(ErrorCode.TOO_MANY_CLIENTS)
            return
        if slot.next_conn > 0xFFFFFFFF:
            await reject(ErrorCode.TOO_MANY_CLIENTS)
            return

        conn_id = slot.next_conn
        slot.next_conn += 1
        self._inc_ip_unready(ip)
        conn = _ClientConn(conn_id, ws, ip, self._dec_ip_unready, started=started, agent_short_id=agent_short_id)
        slot.conns[conn_id] = conn

        try:
            await slot.send(envelope.encode_conn(EnvelopeType.CONN_OPEN, conn_id))
            if opened_by_slug:
                await ws.send(envelope.encode_client_slug_opened(slot.agent_id))
            else:
                await ws.send(envelope.encode_client_opened())
        except Exception:
            if slot.conns.pop(conn_id, None) is conn and not conn.closed:
                conn.log('closed', 'relay', ErrorCode.SHUTDOWN, ws.close_code or 1006)
            conn.closed = True
            conn.mark_ready_or_closed()
            return

        conn.log('opened', 'client', ErrorCode.OK, 0)
        conn.writer_task = asyncio.create_task(self._client_writer(conn))
        conn.unready_task = asyncio.create_task(self._client_unready_timer(slot, conn))
        watchdog = asyncio.create_task(self._client_watchdog(slot, conn))
        close_source = 'client'

        try:
            while True:
                msg = await self._recv_binary_envelope(ws)
                conn.last_recv = time.monotonic()
                if msg.type == EnvelopeType.PING:
                    try:
                        conn.queue.put_nowait(('DATA', envelope.encode_ping(EnvelopeType.PONG, msg.payload)))
                    except asyncio.QueueFull:
                        conn.log('queue_full', 'relay', ErrorCode.FLOW_CONTROL_ERROR,
                                 4000 + ErrorCode.FLOW_CONTROL_ERROR, level=logging.WARNING)
                        await self._fail_client_from_relay(slot, conn, ErrorCode.FLOW_CONTROL_ERROR)
                        return
                elif msg.type == EnvelopeType.PONG:
                    continue
                elif msg.type == EnvelopeType.CLIENT_BROKER_SUB:
                    await self._handle_broker_sub(slot, conn, msg)
                elif msg.type == EnvelopeType.CLIENT_DATA:
                    if len(msg.payload) > MAX_INNER_MESSAGE_SIZE:
                        await self._fail_client_from_relay(slot, conn, ErrorCode.MESSAGE_TOO_LARGE)
                        return
                    if slot.conns.get(conn_id) is conn and not conn.closed:
                        try:
                            await slot.send(envelope.encode_data(conn_id, msg.payload))
                        except self._ConnectionClosed:
                            close_source = 'agent'
                            return
                else:
                    raise RelayProtocolError(ErrorCode.UNEXPECTED_MESSAGE, 'unexpected client envelope')
        except self._ConnectionClosed:
            pass
        except RelayProtocolError as exc:
            await self._fail_client_from_relay(slot, conn, exc.code)
        finally:
            watchdog.cancel()
            was_active = slot.conns.pop(conn_id, None) is conn and not conn.closed
            conn.closed = True
            conn.mark_ready_or_closed()
            await self._broker_remove_client(slot, conn)
            if conn.writer_task is not None and not conn.flushing:
                conn.writer_task.cancel()
            if was_active:
                raw_code = ws.close_code or 1006
                code = (
                    ErrorCode.OK
                    if raw_code == 1000
                    else (raw_code - 4000 if 4000 <= raw_code <= 4999 else ErrorCode.SHUTDOWN)
                )
                if close_source == 'agent':
                    code = ErrorCode.AGENT_OFFLINE
                conn.log('closed', close_source, code, raw_code)
                if self.agents.get(slot.agent_id) is slot:
                    try:
                        await slot.send(envelope.encode_conn(EnvelopeType.CONN_CLOSED, conn_id, code))
                    except Exception:
                        pass

    @staticmethod
    def _clear_broker_slot(slot):
        for pending in slot.broker_pending.values():
            pending['task'].cancel()
        slot.broker_pending.clear()
        slot.broker_demands.clear()

    def _broker_queue(self, slot, conn, raw):
        if conn.closed or conn.failing or slot.conns.get(conn.conn_id) is not conn:
            return False
        try:
            conn.queue.put_nowait(('DATA', raw))
            return True
        except asyncio.QueueFull:
            # Mark synchronously so a large fanout schedules only one failure task per slow peer.
            conn.failing = True
            asyncio.create_task(self._fail_client_from_relay(slot, conn, ErrorCode.FLOW_CONTROL_ERROR))
            return False

    def _broker_sync(self, slot, conn, key, latest, status):
        return self._broker_queue(slot, conn, envelope.encode_client_broker_sync(*key, latest, status))

    def _broker_send_query(self, slot, conn, key, query):
        if key[0] not in conn.granted_channels:
            return False
        for obj in query.objects:
            for idx, payload in enumerate(obj.chunks):
                raw = envelope.encode_client_broker_data(obj.channel_id, obj.topic_id, obj.seq, obj.key_epoch,
                                                         obj.kind, idx, len(obj.chunks), payload)
                if not self._broker_queue(slot, conn, raw):
                    return False
        return self._broker_sync(slot, conn, key, query.latest_seq, query.status)

    async def _broker_demand(self, slot, channel_id):
        if not slot.broker_enabled or self.agents.get(slot.agent_id) is not slot:
            return
        peers, topics = set(), set()
        for conn in slot.conns.values():
            if conn.closed or channel_id not in conn.granted_channels:
                continue
            selected = {topic for channel, topic in conn.broker_subscriptions if channel == channel_id}
            if selected:
                peers.add(conn.conn_id)
                topics.update(selected)
        for (channel, topic), pending in slot.broker_pending.items():
            if channel == channel_id and pending['waiters']:
                peers.update(pending['waiters'])
                topics.add(topic)
        signature = (len(peers), tuple(sorted(topics)))
        old = slot.broker_demands.get(channel_id)
        if old == signature or (old is None and signature == (0, ())):
            return
        if signature == (0, ()):
            slot.broker_demands.pop(channel_id, None)
        else:
            slot.broker_demands[channel_id] = signature
        await slot.send(envelope.encode_broker_demand(channel_id, *signature))

    async def _broker_remove_client(self, slot, conn):
        channels = {key[0] for key in conn.broker_subscriptions}
        conn.broker_subscriptions.clear()
        conn.granted_channels.clear()
        for key, pending in list(slot.broker_pending.items()):
            if pending['waiters'].pop(conn.conn_id, None) is not None:
                channels.add(key[0])
            if not pending['waiters']:
                pending['task'].cancel()
                slot.broker_pending.pop(key, None)
        for channel in channels:
            try:
                await self._broker_demand(slot, channel)
            except Exception:
                pass

    async def _broker_finish_pending(self, slot, key, status):
        pending = slot.broker_pending.pop(key, None)
        if not pending:
            return
        if pending['task'] is not asyncio.current_task():
            pending['task'].cancel()
        for conn_id in pending['waiters']:
            conn = slot.conns.get(conn_id)
            if conn and key[0] in conn.granted_channels:
                self._broker_sync(slot, conn, key, 0, status)
        await self._broker_demand(slot, key[0])

    async def _broker_miss_timer(self, slot, key):
        try:
            await asyncio.sleep(BROKER_MISS_TIMEOUT)
            await self._broker_finish_pending(slot, key, BrokerStatus.MISS_TIMEOUT)
        except asyncio.CancelledError:
            pass

    async def _handle_broker_sub(self, slot, conn, msg):
        key = (msg.channel_id, msg.topic_id)
        if (not slot.broker_enabled or msg.channel_id not in conn.granted_channels
                or self.agents.get(slot.agent_id) is not slot or conn.closed):
            self._broker_sync(slot, conn, key, 0, BrokerStatus.FORBIDDEN)
            return
        if msg.flags == BrokerSubFlags.UNSUBSCRIBE:
            conn.broker_subscriptions.pop(key, None)
            pending = slot.broker_pending.get(key)
            if pending:
                pending['waiters'].pop(conn.conn_id, None)
                if not pending['waiters']:
                    pending['task'].cancel()
                    slot.broker_pending.pop(key, None)
            await self._broker_demand(slot, key[0])
            return
        # Limit both persistent and one-shot demand metadata, not only ciphertext bytes.
        topics = {topic for channel, topic in slot.broker_pending if channel == key[0]}
        for peer in slot.conns.values():
            topics.update(topic for channel, topic in peer.broker_subscriptions if channel == key[0])
        if ((len(topics) >= MAX_BROKER_DEMAND_TOPICS and key[1] not in topics)
                or (len(conn.broker_subscriptions) >= MAX_BROKER_DEMAND_TOPICS
                    and key not in conn.broker_subscriptions)
                or (len(slot.broker_pending) >= 4096 and key not in slot.broker_pending)):
            self._broker_sync(slot, conn, key, 0, BrokerStatus.MISS_TIMEOUT)
            return
        if msg.flags & BrokerSubFlags.SUBSCRIBE:
            conn.broker_subscriptions[key] = msg.since_seq
        query = self.broker_store.query_since(slot.agent_id, *key, msg.since_seq)
        if query.status != BrokerStatus.NOT_FOUND:
            self._broker_send_query(slot, conn, key, query)
            if key in conn.broker_subscriptions:
                conn.broker_subscriptions[key] = query.latest_seq
            await self._broker_demand(slot, key[0])
            return
        pending = slot.broker_pending.get(key)
        first = pending is None
        if first:
            pending = {'waiters': {}, 'task': asyncio.create_task(self._broker_miss_timer(slot, key))}
            slot.broker_pending[key] = pending
        pending['waiters'][conn.conn_id] = msg.since_seq
        await self._broker_demand(slot, key[0])
        if first and slot.broker_pending.get(key) is pending:
            await slot.send(envelope.encode_broker_pull(*key))

    async def _handle_broker_agent(self, slot, msg):
        key = (msg.channel_id, msg.topic_id)
        if msg.type == EnvelopeType.BROKER_GRANT:
            conn = slot.conns.get(msg.conn_id)
            if not conn or conn.closed:
                return
            if msg.flags == BrokerGrantFlags.REVOKE:
                await self._fail_client_from_relay(slot, conn, ErrorCode.REVOKED)
            else:
                if len(conn.granted_channels) >= MAX_BROKER_DEMAND_TOPICS:
                    raise RelayProtocolError(ErrorCode.QUOTA_EXCEEDED, 'too many granted channels')
                conn.granted_channels.add(msg.channel_id)
            return
        if msg.type == EnvelopeType.BROKER_PURGE:
            self.broker_store.purge(slot.agent_id, *key)
            for conn in slot.conns.values():
                for selected in conn.broker_subscriptions:
                    if selected[0] == key[0] and (key[1] == bytes(16) or selected == key):
                        conn.broker_subscriptions[selected] = 0
            for selected, pending in slot.broker_pending.items():
                if selected[0] == key[0] and (key[1] == bytes(16) or selected == key):
                    pending['waiters'] = {cid: 0 for cid in pending['waiters']}
            return
        if msg.type == EnvelopeType.BROKER_PULL_ERR:
            await self._broker_finish_pending(slot, key, msg.code)
            return
        old_epoch = slot.broker_epochs.get(key[0])
        try:
            obj = self.broker_store.publish(slot.agent_id, msg)
        except ValueError as exc:
            raise RelayProtocolError(ErrorCode.PROTOCOL_ERROR, str(exc)) from None
        if old_epoch is None or msg.key_epoch > old_epoch:
            slot.broker_epochs[key[0]] = msg.key_epoch
            for conn in slot.conns.values():
                for selected in conn.broker_subscriptions:
                    if selected[0] == key[0]:
                        conn.broker_subscriptions[selected] = 0
            for selected, pending in slot.broker_pending.items():
                if selected[0] == key[0]:
                    pending['waiters'] = {cid: 0 for cid in pending['waiters']}
        if obj is None:
            return
        pending = slot.broker_pending.get(key)
        waiters = pending['waiters'] if pending else {}
        for conn in list(slot.conns.values()):
            if conn.closed or key[0] not in conn.granted_channels:
                continue
            since = waiters.get(conn.conn_id, conn.broker_subscriptions.get(key))
            if since is None:
                continue
            query = self.broker_store.query_since(slot.agent_id, *key, since)
            if query.status == BrokerStatus.NOT_FOUND:
                # An uncached large object can still serve the current flight directly.
                if obj.kind != BrokerKind.DELTA or (since > 0 and obj.seq == since + 1):
                    query = BrokerQuery(BrokerStatus.SENT, obj.seq, (obj,))
                else:
                    continue
            if self._broker_send_query(slot, conn, key, query):
                waiters.pop(conn.conn_id, None)
                if key in conn.broker_subscriptions:
                    conn.broker_subscriptions[key] = query.latest_seq
        if pending and not waiters:
            pending['task'].cancel()
            slot.broker_pending.pop(key, None)
            await self._broker_demand(slot, key[0])

    async def _client_writer(self, conn):
        try:
            while True:
                kind, payload = await conn.queue.get()
                if kind == 'DATA':
                    await conn.ws.send(payload)
                elif kind == 'CLOSE':
                    await conn.ws.close(payload)
                    return
        except (asyncio.CancelledError, Exception):
            return

    async def _client_unready_timer(self, slot, conn):
        try:
            await asyncio.sleep(CLIENT_READY_TIMEOUT)
            if not conn.ready and not conn.closed and slot.conns.get(conn.conn_id) is conn:
                await self._fail_client_from_relay(slot, conn, ErrorCode.TIMEOUT)
        except asyncio.CancelledError:
            return

    async def _client_watchdog(self, slot, conn):
        try:
            while True:
                await asyncio.sleep(5.0)
                if conn.closed:
                    return
                now = time.monotonic()
                idle = now - conn.last_recv
                if idle >= IDLE_TIMEOUT_SECONDS:
                    await self._fail_client_from_relay(slot, conn, ErrorCode.TIMEOUT)
                    return
                if idle >= IDLE_PING_SECONDS and (now - conn.last_ping) >= IDLE_PING_SECONDS:
                    conn.last_ping = now
                    try:
                        conn.queue.put_nowait(('DATA', envelope.encode_ping(EnvelopeType.PING, os.urandom(PING_SIZE))))
                    except asyncio.QueueFull:
                        conn.log('queue_full', 'relay', ErrorCode.FLOW_CONTROL_ERROR,
                                 4000 + ErrorCode.FLOW_CONTROL_ERROR, level=logging.WARNING)
                        await self._fail_client_from_relay(slot, conn, ErrorCode.FLOW_CONTROL_ERROR)
                        return
        except asyncio.CancelledError:
            return


def _parse_listen(spec):
    if ':' not in spec:
        raise ValueError(f'listen must be HOST:PORT, got {spec!r}')
    host, port_s = spec.rsplit(':', 1)
    host = host.strip('[]') or '127.0.0.1'
    return host, int(port_s)


def build_arg_parser():
    parser = argparse.ArgumentParser(description='Tower E2EE Relay Server (v1)')
    parser.add_argument(
        '--listen',
        default=os.environ.get('TOWER_RELAY_LISTEN') or os.environ.get('TATAI_RELAY_LISTEN') or '127.0.0.1:50560',
        help='Loopback address:port to bind (default: 127.0.0.1:50560)',
    )
    parser.add_argument(
        '--hosts',
        default=os.environ.get('TOWER_RELAY_HOSTS') or os.environ.get('TATAI_RELAY_HOSTS') or 'jofun.net',
        help='Comma-separated relay hostnames accepted in AGENT_AUTH signatures',
    )
    parser.add_argument(
        '--max-clients',
        type=int,
        default=int(os.environ.get('TOWER_RELAY_MAX_CLIENTS') or DEFAULT_MAX_CLIENTS),
    )
    parser.add_argument(
        '--max-devices',
        type=int,
        default=int(os.environ.get('TOWER_RELAY_MAX_DEVICES') or os.environ.get('TATAI_RELAY_MAX_DEVICES') or 10),
    )
    parser.add_argument(
        '--state-file',
        default=os.environ.get('TOWER_RELAY_STATE_FILE', ''),
        help='Optional JSON path persisting slug -> agent_id ownership across restarts',
    )
    parser.add_argument(
        '--feishu-bot-config',
        default=os.environ.get('TOWER_RELAY_FEISHU_CONFIG', ''),
        help='Optional 0600 JSON file with shared Feishu bot credentials (domain, app_id, app_secret)',
    )
    parser.add_argument(
        '--feishu-state-file',
        default=os.environ.get('TOWER_RELAY_FEISHU_STATE_FILE', ''),
        help='Optional JSON path persisting shared Feishu agent bindings across restarts',
    )
    parser.add_argument('--ready-file', default='', help='Optional path written with JSON once listening')
    parser.add_argument('--log-level', default=os.environ.get('TOWER_RELAY_LOG_LEVEL', 'INFO'))
    return parser


async def _async_main(args):
    listen_host, listen_port = _parse_listen(args.listen)
    hosts = [h.strip() for h in args.hosts.split(',') if h.strip()]
    feishu_hub = None
    if args.feishu_bot_config:
        from .feishu_hub import RelayFeishuHub, load_feishu_bot_config
        cfg, bot_name = load_feishu_bot_config(args.feishu_bot_config)
        fstate = args.feishu_state_file
        if not fstate and args.state_file:
            fstate = str(Path(args.state_file).with_name('feishu-state.json'))
        feishu_hub = RelayFeishuHub(cfg, bot_name=bot_name, state_file=fstate)
    server = RelayServer(
        listen_host=listen_host,
        listen_port=listen_port,
        relay_hosts=hosts,
        max_clients=args.max_clients,
        max_devices=args.max_devices,
        state_file=args.state_file,
        feishu_hub=feishu_hub,
    )
    await server.start()
    if args.ready_file:
        Path(args.ready_file).write_text(
            json.dumps({'host': listen_host, 'port': server.bound_port, 'relay_hosts': list(server.relay_hosts)}),
            encoding='utf-8',
        )

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    await stop_event.wait()
    LOG.info('Shutting down Tower relay...')
    await server.stop()


def main(argv=None):
    args = build_arg_parser().parse_args(argv)
    logging.basicConfig(
        level=getattr(logging, str(args.log_level).upper(), logging.INFO),
        format='%(asctime)s %(levelname)s %(name)s: %(message)s',
    )
    try:
        asyncio.run(_async_main(args))
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == '__main__':
    sys.exit(main())
