"""Bounded ciphertext-only state cache, with LRU eviction and ordered delta replay.

No content key, crypto dependency, plaintext name or I/O is permitted here.
All mutations run on the relay's single event loop.
"""
from collections import OrderedDict, deque
from dataclasses import dataclass, field
import time

from .constants import BrokerKind, BrokerStatus, MAX_BROKER_CHUNK_BYTES, MAX_BROKER_OBJECT_BYTES


@dataclass(frozen=True)
class BrokerObject:
    channel_id: bytes
    topic_id: bytes
    seq: int
    key_epoch: int
    kind: int
    chunks: tuple

    @property
    def payload(self):
        return b''.join(self.chunks)

    @property
    def size(self):
        return sum(map(len, self.chunks))


@dataclass(frozen=True)
class BrokerQuery:
    status: int
    latest_seq: int = 0
    objects: tuple = ()


@dataclass
class _Topic:
    epoch: int
    latest_seq: int = 0
    snapshot: object = None
    deltas: deque = field(default_factory=deque)

    @property
    def size(self):
        return (self.snapshot.size if self.snapshot else 0) + sum(obj.size for obj in self.deltas)


@dataclass
class _Partial:
    count: int
    started: float
    chunks: dict = field(default_factory=dict)

    @property
    def size(self):
        return sum(map(len, self.chunks.values()))


class BrokerStore:
    def __init__(self, max_object_bytes=MAX_BROKER_OBJECT_BYTES, max_agent_cache_bytes=16 * 1024 * 1024,
                 max_total_cache_bytes=256 * 1024 * 1024, max_deltas_per_topic=128,
                 max_topics=8192, max_pending=128, partial_ttl=10.0):
        if min(max_object_bytes, max_agent_cache_bytes, max_total_cache_bytes,
               max_deltas_per_topic, max_topics, max_pending) < 1:
            raise ValueError('broker limits must be positive')
        self.max_object_bytes = min(max_object_bytes, MAX_BROKER_OBJECT_BYTES)
        self.max_agent_cache_bytes = max_agent_cache_bytes
        self.max_total_cache_bytes = max_total_cache_bytes
        self.max_deltas_per_topic = max_deltas_per_topic
        self.max_topics = max_topics
        self.max_pending = max_pending
        self.partial_ttl = partial_ttl
        self._topics = OrderedDict()
        self._partials = OrderedDict()
        self._epochs = {}
        self.cached_bytes = 0
        self._agent_bytes = {}

    @property
    def topic_count(self):
        return len(self._topics)

    def agent_cached_bytes(self, agent_id):
        return self._agent_bytes.get(agent_id, 0)

    def _account(self, agent_id, delta):
        self.cached_bytes += delta
        size = self._agent_bytes.get(agent_id, 0) + delta
        if size:
            self._agent_bytes[agent_id] = size
        else:
            self._agent_bytes.pop(agent_id, None)

    def _drop_topic(self, key):
        self._account(key[0], -self._topics.pop(key).size)

    def _drop_partial(self, key):
        self._account(key[0], -self._partials.pop(key).size)

    def expire_partials(self, now=None):
        now = time.monotonic() if now is None else now
        for key, partial in list(self._partials.items()):
            if now - partial.started >= self.partial_ttl:
                self._drop_partial(key)

    def _bound(self, agent_id):
        while len(self._partials) > self.max_pending:
            self._drop_partial(next(iter(self._partials)))
        while len(self._topics) > self.max_topics:
            self._drop_topic(next(iter(self._topics)))
        while (self.cached_bytes > self.max_total_cache_bytes
               or self.agent_cached_bytes(agent_id) > self.max_agent_cache_bytes):
            only_agent = self.agent_cached_bytes(agent_id) > self.max_agent_cache_bytes
            topic = next((k for k in self._topics if not only_agent or k[0] == agent_id), None)
            partial = next((k for k in self._partials if not only_agent or k[0] == agent_id), None)
            if topic is not None:
                self._drop_topic(topic)
            elif partial is not None:
                self._drop_partial(partial)
            else:
                break

    def purge(self, agent_id, channel_id, topic_id=bytes(16)):
        for key in list(self._topics):
            if key[:2] == (agent_id, channel_id) and (topic_id == bytes(16) or key[2] == topic_id):
                self._drop_topic(key)
        for key in list(self._partials):
            if key[:2] == (agent_id, channel_id) and (topic_id == bytes(16) or key[2] == topic_id):
                self._drop_partial(key)
        # Retain epoch fences across purges so old generation chunks cannot repopulate a channel.

    def drop_agent(self, agent_id):
        channels = {k[1] for k in self._epochs if k[0] == agent_id}
        for channel in channels:
            self.purge(agent_id, channel)
            self._epochs.pop((agent_id, channel), None)

    def put_chunk(self, agent_id, channel_id, topic_id, seq, key_epoch, kind, chunk_idx, chunk_cnt, payload):
        agent_id, channel_id, topic_id, payload = map(bytes, (agent_id, channel_id, topic_id, payload))
        if len(agent_id) != 32 or len(channel_id) != 16 or len(topic_id) != 16:
            raise ValueError('broker identifier size')
        if (kind not in (BrokerKind.SNAPSHOT, BrokerKind.DELTA, BrokerKind.CACHE_OBJ)
                or not 0 <= seq < 1 << 64 or not 0 <= key_epoch < 1 << 64
                or not 1 <= chunk_cnt <= 65535 or not 0 <= chunk_idx < chunk_cnt
                or len(payload) > MAX_BROKER_CHUNK_BYTES):
            raise ValueError('invalid broker publication')
        self.expire_partials()
        channel = (agent_id, channel_id)
        epoch = self._epochs.get(channel)
        if epoch is not None and key_epoch < epoch:
            return None
        if epoch is None:
            if len(self._epochs) >= self.max_topics:
                raise ValueError('too many broker channels')
            self._epochs[channel] = key_epoch
        elif key_epoch > epoch:
            self.purge(agent_id, channel_id)
            self._epochs[channel] = key_epoch
        topic_key = channel + (topic_id,)
        topic = self._topics.get(topic_key)
        if topic and seq <= topic.latest_seq:
            # A pull can repair a truncated/gapped delta log with a snapshot of the SAME version.
            # Older baselines are also useful when their retained tail still reaches the newest sequence.
            repair = (kind == BrokerKind.SNAPSHOT and
                      (topic.snapshot is None or seq > topic.snapshot.seq))
            if not repair:
                return None
        key = topic_key + (key_epoch, seq, kind)
        partial = self._partials.get(key)
        if partial is None:
            partial = _Partial(chunk_cnt, time.monotonic())
            self._partials[key] = partial
        elif partial.count != chunk_cnt:
            self._drop_partial(key)
            raise ValueError('broker chunk count changed')
        old = partial.chunks.get(chunk_idx)
        if old is not None:
            if old != payload:
                self._drop_partial(key)
                raise ValueError('conflicting broker duplicate chunk')
            return None
        # Sparse chunks have an independent metadata cap; zero-sized malicious chunks cannot grow unbounded.
        if sum(len(p.chunks) for p in self._partials.values()) >= 16384:
            self._drop_partial(key)
            raise ValueError('too many pending broker chunks')
        partial.chunks[chunk_idx] = payload
        self._account(agent_id, len(payload))
        if partial.size > self.max_object_bytes:
            self._drop_partial(key)
            raise ValueError('broker object too large')
        if len(partial.chunks) < chunk_cnt:
            self._bound(agent_id)
            return None
        obj = BrokerObject(channel_id, topic_id, seq, key_epoch, kind,
                           tuple(partial.chunks[i] for i in range(chunk_cnt)))
        self._drop_partial(key)
        topic = self._topics.get(topic_key)
        if topic is None:
            topic = _Topic(key_epoch)
            self._topics[topic_key] = topic
        old_size = topic.size
        if kind in (BrokerKind.SNAPSHOT, BrokerKind.CACHE_OBJ):
            topic.snapshot = obj
            topic.deltas = deque(delta for delta in topic.deltas if delta.seq > seq)
        else:
            topic.deltas.append(obj)
            while len(topic.deltas) > self.max_deltas_per_topic:
                topic.deltas.popleft()
        topic.latest_seq = max(topic.latest_seq, seq)
        self._account(agent_id, topic.size - old_size)
        self._topics.move_to_end(topic_key)
        # Discard superseded partials once a newer complete version is accepted.
        for stale in list(self._partials):
            if stale[:3] == topic_key and stale[4] <= seq:
                self._drop_partial(stale)
        self._bound(agent_id)
        return obj

    def publish(self, agent_id, message):
        return self.put_chunk(agent_id, message.channel_id, message.topic_id, message.seq, message.key_epoch,
                              message.kind, message.chunk_idx, message.chunk_cnt, message.payload)

    @staticmethod
    def _continuous(objects, since, latest):
        expected = since + 1
        for obj in objects:
            if obj.seq != expected:
                return False
            expected += 1
        return expected == latest + 1

    def query_since(self, agent_id, channel_id, topic_id, since_seq=0):
        key = (agent_id, channel_id, topic_id)
        topic = self._topics.get(key)
        if topic is None:
            return BrokerQuery(BrokerStatus.NOT_FOUND)
        self._topics.move_to_end(key)
        latest = topic.latest_seq
        if since_seq > 0 and since_seq == latest:
            return BrokerQuery(BrokerStatus.UP_TO_DATE, latest)
        # A cursor ahead of the relay cannot be called current: source restart/rotation needs a baseline.
        deltas = tuple(obj for obj in topic.deltas if obj.seq > since_seq)
        if 0 < since_seq < latest and self._continuous(deltas, since_seq, latest):
            return BrokerQuery(BrokerStatus.SENT, latest, deltas)
        snapshot = topic.snapshot
        if snapshot:
            tail = tuple(obj for obj in topic.deltas if obj.seq > snapshot.seq)
            if self._continuous(tail, snapshot.seq, latest):
                return BrokerQuery(BrokerStatus.SENT, latest, (snapshot,) + tail)
        return BrokerQuery(BrokerStatus.NOT_FOUND, latest)
