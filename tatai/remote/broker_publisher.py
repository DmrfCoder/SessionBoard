"""One source worker publishes opaque state once, irrespective of the fanout size.

Only this endpoint owns plaintext and keys. Relay calls are serialized onto its existing
connector thread; no extra relay connection, event stream, or HTTP socket is opened.
"""
from dataclasses import dataclass, field
import json
import hashlib
import logging
import os
import threading
import time
from collections import OrderedDict

from . import broker_crypto as bc
from .agent import (BrokerReady, BrokerDemandChanged, BrokerPullRequested, SessionOpened,
                    ShareSessionOpened, ConnectionEnded, LinkFailed)
from .constants import BrokerKind as K, BrokerScope, BrokerStatus
from .share_store import ShareScope
from .storage import (StorageError, ensure_private_directory, read_private_file, relay_directory,
                      write_private_file)
from .wire import b64url_encode, b64url_decode

LOG = logging.getLogger(__name__)


@dataclass(frozen=True, repr=False)
class ChannelKey:
    key_epoch: int
    channel_key: bytes


class BrokerKeyStore:
    """Crash-safe keys; rotation is durable before a new grant can leave the source."""
    def __init__(self, data_dir):
        self.path = os.path.join(relay_directory(data_dir), 'broker-keys.json')
        self._lock = threading.RLock()
        ensure_private_directory(os.path.dirname(self.path))
        raw = read_private_file(self.path)
        self._keys = {}
        if raw is not None:
            try:
                obj = json.loads(raw)
                if obj['format'] != 1 or not isinstance(obj['channels'], dict):
                    raise ValueError()
                for name, item in obj['channels'].items():
                    epoch = item['epoch']
                    if (name != 'owner' and not name.startswith('share:') or type(epoch) is not int
                            or not 1 <= epoch < 1 << 64):
                        raise ValueError()
                    self._keys[name] = ChannelKey(epoch, b64url_decode(item['key'], 32))
            except (ValueError, KeyError, TypeError):
                raise StorageError('中继数据密钥文件无效', self.path) from None

    def _write(self, keys):
        data = {'format': 1, 'channels': {name: {'epoch': value.key_epoch,
                 'key': b64url_encode(value.channel_key)} for name, value in keys.items()}}
        write_private_file(self.path, json.dumps(data, sort_keys=True).encode())
        self._keys = keys

    def get(self, name='owner'):
        with self._lock:
            value = self._keys.get(name)
            if value is None:
                value = ChannelKey(1, os.urandom(32))
                self._write(dict(self._keys, **{name: value}))
            return value

    def rotate(self, name='owner'):
        with self._lock:
            old = self.get(name)
            value = ChannelKey(old.key_epoch + 1, os.urandom(32))
            if value.key_epoch >= 1 << 64:
                raise ValueError('broker epoch exhausted')
            self._write(dict(self._keys, **{name: value}))
            return value


@dataclass
class _Topic:
    name: str
    id: bytes
    seq: int = 0
    snapshot: object = None
    stamp: object = None
    payload_hash: object = None
    deltas: int = 0
    oversized: bool = False


@dataclass
class _Channel:
    id: bytes
    key_name: str
    key: ChannelKey
    scope: object = None
    device_id: object = None
    topics: dict = field(default_factory=dict)
    subscribers: int = 0
    demanded: set = field(default_factory=set)
    hot: set = field(default_factory=set)


class BrokerPublisher:
    def __init__(self, connector, local_server, data_dir, connector_token, *, call=None,
                 reader=None, stamp_reader=None, debounce=0.6, max_hot_sessions=8):
        self.connector = connector
        self.server = local_server
        self.keys = BrokerKeyStore(data_dir)
        self.token = connector_token
        self._call = call or (lambda fn: fn())
        self._reader = reader
        self._stamp_reader = stamp_reader
        self.debounce = debounce
        self.max_hot_sessions = min(12, max_hot_sessions)
        self._condition = threading.Condition(threading.RLock())
        self._channels = {}
        self._index = {}               # (channel_id, topic_id) -> (_Channel, _Topic)
        self._pulls = set()             # one queued/in-flight job per opaque topic
        self._dirty = True
        self._change_seq = 0
        self._ready = False
        self._generation = 0
        self._dirty_sids = set()
        self._all_sids_dirty = True
        self._baseline_lru = OrderedDict()
        self._baseline_bytes = 0
        self._stopping = False
        self._thread = None
        self._metrics = {'publications': 0, 'snapshot': 0, 'delta': 0, 'reads': 0, 'pulls': 0,
                         'pull_errors': 0, 'rotations': 0, 'bytes': 0}

    def start(self):
        with self._condition:
            if self._thread is not None:
                return
            self.server.register_event_listener(self.board_changed)
            self._stopping = False
            self._thread = threading.Thread(target=self._run, name='tower-broker-publisher', daemon=True)
            self._thread.start()

    def stop(self):
        self.server.unregister_event_listener(self.board_changed)
        with self._condition:
            self._stopping = True
            self._ready = False
            self._generation += 1
            self._condition.notify_all()
            thread, self._thread = self._thread, None
        if thread is not None and thread is not threading.current_thread():
            thread.join(3)

    def board_changed(self, seq=None, changed_sids=None):
        # Board listeners historically pass only a set; also accept (seq, changed_sids).
        if changed_sids is None and seq is not None and not isinstance(seq, int):
            changed_sids = seq
        with self._condition:
            self._dirty = True
            self._change_seq += 1
            if changed_sids is None:
                self._all_sids_dirty = True
            else:
                self._dirty_sids.update(changed_sids)
            self._condition.notify_all()

    def _register(self, channel, name):
        topic_id = bc.topic_id_for(channel.key.channel_key, name)
        if topic_id not in channel.topics:
            topic = _Topic(name, topic_id)
            channel.topics[topic_id] = topic
            self._index[channel.id, topic_id] = (channel, topic)
        return topic_id

    def _refresh_index(self, full=None, pending=None):
        if full is None:
            with self._condition:
                full, self._all_sids_dirty = self._all_sids_dirty, False
                pending, self._dirty_sids = self._dirty_sids, set()
        if not full and not pending:
            return
        from .share_store import UUID_RE
        with self.server.lock:
            sids = (set(self.server.sessions) if full else
                    {sid for sid in pending if sid in self.server.sessions})
        with self._condition:
            for channel in self._channels.values():
                if channel.scope is not None:
                    continue
                if full:
                    stale = [(tid, topic) for tid, topic in channel.topics.items()
                             if topic.name.startswith('session:') and topic.name.split(':')[1] not in sids]
                else:
                    stale = []
                    for sid in pending - sids:
                        for suffix in ('messages', 'meta'):
                            tid = bc.topic_id_for(channel.key.channel_key, 'session:' + sid + ':' + suffix)
                            if tid in channel.topics:
                                stale.append((tid, channel.topics[tid]))
                for topic_id, topic in stale:
                    self._drop_baseline(channel, topic)
                    self._index.pop((channel.id, topic_id), None)
                    channel.topics.pop(topic_id)
                    channel.hot.discard(topic_id)
                for sid in sids:
                    if UUID_RE.fullmatch(sid):
                        for suffix in ('messages', 'meta'):
                            self._register(channel, 'session:' + sid + ':' + suffix)

    def _channel(self, scope=None, device_id=None):
        cid = (bc.owner_channel_id(self.connector.agent_id) if scope is None else
               bc.share_channel_id(self.connector.agent_id, scope.share_id))
        channel = self._channels.get(cid)
        if channel is None:
            name = 'owner' if scope is None else 'share:' + scope.share_id_str
            # All guests of one share consume the same sanitized, non-personalized view.
            if scope is not None:
                scope = ShareScope(scope.share_id, scope.session_id, scope.mode, scope.tool_policy,
                                   '访客', scope.expires_at)
            channel = _Channel(cid, name, self.keys.rotate(name), scope=scope, device_id=device_id)
            self._channels[cid] = channel
            for topic in (('board:summary', 'board:sessions', 'board:approvals') if scope is None else
                          ('share:session', 'share:messages', 'share:meta')):
                self._register(channel, topic)
        if device_id is not None:
            channel.device_id = device_id
        return channel

    def _grant(self, conn_id, channel):
        if self.connector.grant_broker_channel(conn_id, channel.id):
            self.connector.send_channel_key(conn_id, BrokerScope.OWNER if channel.scope is None else BrokerScope.SHARE,
                                            channel.id, channel.key.key_epoch, channel.key.channel_key)

    def on_event(self, event):
        refresh = False
        with self._condition:
            if isinstance(event, BrokerReady):
                self._ready = event.enabled
                self._generation += 1
                self._pulls.clear()
                self._baseline_lru.clear()
                self._baseline_bytes = 0
                for channel in self._channels.values():
                    channel.subscribers = 0
                    channel.demanded.clear()
                    channel.hot.clear()
                    for topic in channel.topics.values():
                        topic.snapshot = topic.stamp = topic.payload_hash = None
                        topic.oversized = False
                        topic.seq = topic.deltas = 0
                self._all_sids_dirty = True
                self._dirty = True
                if event.enabled:
                    # A relay redial empties its cache. Advance epochs before resetting sequences so
                    # existing mirrors cannot mistake a fresh baseline for an old/stale publication.
                    for channel in list(self._channels.values()):
                        self._rotate(channel.key_name)
                    for cid in self.connector.active_owner_conn_ids():
                        conn = self.connector._conns[cid]
                        channel = self._channel(device_id=conn.device_id)
                        self._grant(cid, channel)
                    for cid in self.connector.active_share_conn_ids():
                        self._grant(cid, self._channel(self.connector._conns[cid].share_scope))
                    refresh = True
            elif isinstance(event, (SessionOpened, ShareSessionOpened)):
                if not self._ready or event.version < 3:
                    return
                channel = (self._channel(device_id=event.device_id) if isinstance(event, SessionOpened)
                           else self._channel(event.share_scope))
                self._grant(event.conn_id, channel)
                refresh = True
            elif isinstance(event, BrokerDemandChanged):
                channel = self._channels.get(event.channel_id)
                if channel is not None:
                    demanded = set(event.topic_ids) if event.subscriber_count else set()
                    if demanded - channel.demanded or (event.subscriber_count and not channel.subscribers):
                        self._dirty = True
                        self._all_sids_dirty = True
                    channel.subscribers = event.subscriber_count
                    channel.demanded = demanded
                    if not event.subscriber_count:
                        channel.hot.clear()
                        self._pulls = {pair for pair in self._pulls if pair[0] != channel.id}
            elif isinstance(event, BrokerPullRequested):
                key = (event.channel_id, event.topic_id)
                if key not in self._pulls and len(self._pulls) < 4096:
                    self._pulls.add(key)
                    self._metrics['pulls'] += 1
            elif isinstance(event, LinkFailed):
                self._ready = False
                self._generation += 1
                self._pulls.clear()
            elif isinstance(event, ConnectionEnded) and self.connector.link_state != 'ready':
                self._ready = False
                self._generation += 1
                self._pulls.clear()
            self._condition.notify_all()
        if refresh:
            self.board_changed()

    def replace_connector(self, connector):
        """Identity reset fences every queued old-source completion, then rebuilds channels lazily."""
        with self._condition:
            self._ready = False
            self._generation += 1
            self.connector = connector
            self._channels.clear()
            self._index.clear()
            self._pulls.clear()
            self._baseline_lru.clear()
            self._baseline_bytes = 0
            self._all_sids_dirty = self._dirty = True
            self._condition.notify_all()

    def rotate_owner(self):
        return self._rotate('owner')

    def rotate_share(self, share_id):
        from .share_store import decode_share_id
        return self._rotate('share:' + b64url_encode(decode_share_id(share_id)), revoked=True)

    def _rotate(self, name, revoked=False):
        # Called on the connector thread after its revoked connection(s) have been removed.
        with self._condition:
            try:
                key = self.keys.rotate(name)
            except Exception:
                # A revoked device must never see newly published content under the old key.
                self._ready = False
                self._generation += 1
                self._condition.notify_all()
                raise
            self._generation += 1
            self._metrics['rotations'] += 1
            for channel in list(self._channels.values()):
                if channel.key_name != name:
                    continue
                self.connector.send_broker_purge(channel.id)
                for topic_id, topic in channel.topics.items():
                    self._drop_baseline(channel, topic)
                    self._index.pop((channel.id, topic_id), None)
                names = [topic.name for topic in channel.topics.values()]
                channel.key = key
                channel.topics.clear()
                channel.demanded.clear()
                channel.hot.clear()
                channel.subscribers = 0
                self._pulls = {pair for pair in self._pulls if pair[0] != channel.id}
                if revoked:
                    self._channels.pop(channel.id)
                    continue
                for topic in names:
                    self._register(channel, topic)
                conn_ids = (self.connector.active_owner_conn_ids() if channel.scope is None else
                            self.connector.active_share_conn_ids(channel.scope.share_id))
                for cid in conn_ids:
                    self._grant(cid, channel)
            self._dirty = True
            self._condition.notify_all()
            return key.key_epoch

    def _read(self, channel, topic):
        with self._condition:
            self._metrics['reads'] += 1
        if self._reader is not None:
            return self._reader(topic.name, channel.scope)
        from tatai.web.routes import broker_topic_snapshot
        return broker_topic_snapshot(self.server, topic.name, self.token,
                                     device_id=channel.device_id, share_scope=channel.scope)

    def _stamp(self, channel, topic):
        if self._stamp_reader is not None:
            return self._stamp_reader(topic.name, channel.scope)
        from tatai.core.events import content_stamp
        sid = channel.scope.session_id if channel.scope is not None else topic.name.split(':')[1]
        with self.server.lock:
            task = self.server.sessions.get(sid)
            task = dict(task) if task is not None else None
        return content_stamp(self.server, task) if task is not None else None

    @staticmethod
    def _delta(topic, payload):
        old = topic.snapshot
        if not isinstance(old, dict) or topic.deltas >= 63:
            return K.SNAPSHOT, payload
        if topic.name == 'board:sessions':
            before = {row['session_id']: row for row in old.get('sessions', ())}
            after = {row['session_id']: row for row in payload.get('sessions', ())}
            upserts = [row for sid, row in after.items() if before.get(sid) != row]
            removed = [sid for sid in before if sid not in after]
            if len(upserts) + len(removed) > max(len(before), len(after)) / 2:
                return K.SNAPSHOT, payload
            meta = {k: v for k, v in payload.items() if k != 'sessions'}
            return K.DELTA, dict(meta, delta=True, base_rev=old['rev'], upserts=upserts, removed=removed,
                                 order=list(after))
        if topic.name.endswith(':messages'):
            before, after = old.get('messages'), payload.get('messages')
            if (isinstance(before, list) and isinstance(after, list) and len(after) >= len(before)
                    and after[:len(before)] == before):
                return K.DELTA, dict({k: v for k, v in payload.items() if k != 'messages'}, delta=True,
                                     base_count=len(before), append=after[len(before):])
        return K.SNAPSHOT, payload

    def _drop_baseline(self, channel, topic):
        size = self._baseline_lru.pop((channel.id, topic.id), 0)
        self._baseline_bytes -= size
        topic.snapshot = topic.stamp = topic.payload_hash = None
        topic.oversized = False

    def _retain_baseline(self, channel, topic, size):
        pair = (channel.id, topic.id)
        self._baseline_bytes -= self._baseline_lru.pop(pair, 0)
        self._baseline_lru[pair] = size
        self._baseline_bytes += size
        while self._baseline_bytes > 16 * 1024 * 1024 and self._baseline_lru:
            old, size = self._baseline_lru.popitem(last=False)
            self._baseline_bytes -= size
            indexed = self._index.get(old)
            if indexed is not None:
                indexed[1].snapshot = None

    def _publish(self, channel, topic, generation, force=False):
        from tatai.web.inprocess import ResponseTooLarge
        stamp = self._stamp(channel, topic) if topic.name.endswith(':messages') else self._change_seq
        if topic.oversized and stamp is not None and topic.stamp == stamp:
            if force:
                self._pull_error((channel.id, topic.id), generation, BrokerStatus.NOT_FOUND)
            return
        if (not force and topic.name.endswith(':messages') and stamp is not None
                and topic.payload_hash is not None and topic.stamp == stamp):
            return
        try:
            payload = self._read(channel, topic)
            if topic.name == 'board:sessions':
                payload = dict(payload, rev=payload['sessions_rev'])
            encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False,
                                 separators=(',', ':')).encode()
            # External readers may return mutable board objects. Built-in reads already own JSON.
            if self._reader is not None:
                payload = json.loads(encoded)
            payload_hash = hashlib.sha256(encoded).digest()
            if not force and payload_hash == topic.payload_hash:
                with self._condition:
                    if generation == self._generation:
                        topic.stamp = stamp
                        topic.oversized = False
                return
            kind, body = (K.SNAPSHOT, payload) if force else self._delta(topic, payload)
            seq = topic.seq + 1
            body_bytes = encoded if kind == K.SNAPSHOT else json.dumps(
                body, ensure_ascii=False, separators=(',', ':')).encode()
            blob = bc.seal_broker_blob(channel.key.channel_key, self.connector.agent_id, channel.id, topic.id,
                                       channel.key.key_epoch, seq, kind, body_bytes)
        except (ResponseTooLarge, bc.BrokerBlobTooLarge):
            with self._condition:
                if generation != self._generation:
                    return
                topic.stamp, topic.oversized = stamp, True
            LOG.warning('broker topic exceeds size budget: %s', topic.name)
            if force:
                self._pull_error((channel.id, topic.id), generation, BrokerStatus.NOT_FOUND)
            return

        def commit():
            with self._condition:
                if not self._ready or generation != self._generation or self._stopping:
                    return
                if force and (channel.id, topic.id) not in self._pulls:
                    return
                if not force and not channel.subscribers:
                    return
                if not self.connector.send_broker_pub(channel.id, topic.id, seq, channel.key.key_epoch, kind, blob):
                    return
                self._retain_baseline(channel, topic, len(encoded))
                topic.seq, topic.snapshot, topic.stamp = seq, payload, stamp
                topic.payload_hash = payload_hash
                topic.oversized = False
                if (channel.id, topic.id) not in self._baseline_lru:
                    topic.snapshot = None
                topic.deltas = topic.deltas + 1 if kind == K.DELTA else 0
                self._metrics['publications'] += 1
                self._metrics['delta' if kind == K.DELTA else 'snapshot'] += 1
                self._metrics['bytes'] += len(blob)
                if topic.name == 'board:sessions':
                    rows = payload.get('sessions', [])
                    hot = sorted(rows, key=lambda row: (bool(row.get('needs_input') or row.get('needs_approval')),
                                 row.get('status') in {'running', 'starting'}, bool(row.get('unread')),
                                 row.get('last_activity_at') or row.get('updated_at') or 0), reverse=True)
                    channel.hot = {self._register(channel, 'session:' + row['session_id'] + ':messages')
                                   for row in hot[:self.max_hot_sessions]}
        self._call(commit)

    def flush_once(self):
        """One bounded, debounced batch; also useful for deterministic isolated tests."""
        with self._condition:
            if not self._ready or self._stopping:
                return
            generation = self._generation
            dirty, self._dirty = self._dirty, False
            all_dirty, self._all_sids_dirty = self._all_sids_dirty, False
            dirty_sids, self._dirty_sids = self._dirty_sids, set()
            pulls = tuple(self._pulls)
        if dirty:
            self._refresh_index(all_dirty, dirty_sids)
        with self._condition:
            jobs = {(channel.id, topic_id): (channel, channel.topics[topic_id])
                    for channel in self._channels.values() if dirty and channel.subscribers
                    for topic_id in (channel.demanded | channel.hot) if topic_id in channel.topics
                    and (all_dirty or (channel.topics[topic_id].payload_hash is None
                                      and not channel.topics[topic_id].oversized)
                         or channel.topics[topic_id].name.startswith('board:')
                         or (channel.scope.session_id if channel.scope is not None else
                             channel.topics[topic_id].name.split(':')[1]) in dirty_sids)}
            for pair in pulls:
                if pair in self._index:
                    jobs[pair] = self._index[pair]
        for pair, (channel, topic) in jobs.items():
            try:
                self._publish(channel, topic, generation, force=pair in pulls)
            except Exception:
                LOG.exception('broker topic read failed')
                if pair in pulls:
                    self._pull_error(pair, generation, BrokerStatus.NOT_FOUND)
            finally:
                with self._condition:
                    self._pulls.discard(pair)
        for pair in pulls:
            if pair not in jobs:
                self._pull_error(pair, generation, BrokerStatus.FORBIDDEN)
                with self._condition:
                    self._pulls.discard(pair)
        # Baselines for the small hot set discovered by this batch are sent in the same cycle.
        with self._condition:
            warm = [(c, c.topics[t]) for c in self._channels.values() if dirty and c.subscribers for t in c.hot
                    if c.topics[t].payload_hash is None and not c.topics[t].oversized and (c.id, t) not in jobs]
        for channel, topic in warm:
            try:
                self._publish(channel, topic, generation)
            except Exception:
                LOG.exception('broker warm read failed')

    def _pull_error(self, pair, generation, code):
        def send():
            with self._condition:
                if self._ready and generation == self._generation:
                    self.connector.send_broker_pull_err(*pair, code)
                    self._metrics['pull_errors'] += 1
        self._call(send)

    def _run(self):
        while True:
            with self._condition:
                while not self._stopping and (not self._ready or not (self._pulls or (self._dirty and any(
                        c.subscribers for c in self._channels.values())))):
                    self._condition.wait()
                if self._stopping:
                    return
                deadline = time.monotonic() + self.debounce
                while not self._stopping and not self._pulls and time.monotonic() < deadline:
                    self._condition.wait(max(0, deadline - time.monotonic()))
                if self._stopping:
                    return
            try:
                self.flush_once()
            except Exception:
                LOG.exception('broker publisher batch failed')

    def metrics(self):
        with self._condition:
            return dict(self._metrics, ready=self._ready,
                        sleeping=not any(c.subscribers for c in self._channels.values()),
                        demanded_topics=sum(len(c.demanded) for c in self._channels.values()),
                        hot_sessions=sum(len(c.hot) for c in self._channels.values()),
                        pending_pulls=len(self._pulls), baseline_bytes=self._baseline_bytes)
