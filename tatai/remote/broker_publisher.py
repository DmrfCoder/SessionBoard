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
from copy import deepcopy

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
    error_stamp: object = None
    error_until: float = 0
    error_count: int = 0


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
                 reader=None, stamp_reader=None, debounce=0.5, min_interval=5.0, max_hot_sessions=8):
        self.connector = connector
        self.server = local_server
        self.keys = BrokerKeyStore(data_dir)
        self.token = connector_token
        self._call = call or (lambda fn: fn())
        self._reader = reader
        self._stamp_reader = stamp_reader
        self.debounce = debounce
        self.min_interval = min_interval
        self._dirty_since = time.monotonic()
        self._last_flush_at = None
        self._urgent_dirty = False
        self.max_hot_sessions = max(0, min(32, max_hot_sessions))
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
            if self._dirty_since is None:
                self._dirty_since = time.monotonic()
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
        sids.update(view['session_id'] for view in self._integrator_views()
                    if full or view['session_id'] in pending)
        from tatai.core import teams
        ledger_sids = set(teams.all_ledger_stamps())
        sids.update(ledger_sids if full else ledger_sids.intersection(pending))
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
                    if isinstance(sid, str) and UUID_RE.fullmatch(sid):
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
                        self._clear_error(topic)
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
                        self._urgent_dirty = True
                        self._dirty_since = time.monotonic()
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

    def _integrator_views(self, sid=None):
        # Tiny test/fallback servers do not own a worktree store.
        if not (getattr(self.server, 'worktree_store', None) or
                callable(getattr(self.server, 'resolve_or_restore_session', None))):
            return []
        from tatai.core import worktree_integrator
        return worktree_integrator.integrator_session_views(self.server, session_id=sid)

    def _resolve_task(self, sid):
        with self.server.lock:
            task = self.server.sessions.get(sid)
            if task is not None:
                return dict(task)
        resolver = getattr(self.server, 'resolve_or_restore_session', None)
        if callable(resolver):
            task = resolver(sid)
            if task is not None:
                return task
        return next(iter(self._integrator_views(sid)), None)

    def _resolve_pull(self, pair):
        """An opaque ID can only be resolved against source-owned legal session IDs."""
        with self._condition:
            indexed = self._index.get(pair)
            channel = self._channels.get(pair[0])
        if indexed is not None or channel is None or channel.scope is not None:
            return indexed
        from tatai.core import teams
        from .share_store import UUID_RE
        with self.server.lock:
            sids = set(self.server.sessions)
        sids.update(view['session_id'] for view in self._integrator_views())
        path = getattr(self.server, 'observed_sessions_path', None)
        if path is not None:
            import observed_sessions
            sids.update(observed_sessions.read(path, restoring=True, readonly=True))
            from pathlib import Path
            from tatai import storage
            data_dir = Path(path).parent
            if storage.db_exists(data_dir):
                with storage.open_db(data_dir, readonly=True) as conn:
                    sids.update(row[0] for row in conn.execute('SELECT session_id FROM created_threads'))
        # Ledger-only historical roots need not have an observed-session row.
        sids.update(teams.all_ledger_stamps())
        for sid in sids:
            if not isinstance(sid, str) or not UUID_RE.fullmatch(sid):
                continue
            for suffix in ('messages', 'meta'):
                name = 'session:' + sid + ':' + suffix
                if bc.topic_id_for(channel.key.channel_key, name) != pair[1]:
                    continue
                if self._resolve_task(sid) is None and not teams.has_team_history(sid):
                    return None
                with self._condition:
                    # Rotation or identity replacement must not register old-key topics.
                    if self._channels.get(pair[0]) is not channel:
                        return None
                    self._register(channel, name)
                    return self._index.get(pair)
        return None

    def _stamp(self, channel, topic):
        if self._stamp_reader is not None:
            return self._stamp_reader(topic.name, channel.scope)
        from tatai.core.events import content_stamp
        from tatai.core import teams
        sid = channel.scope.session_id if channel.scope is not None else topic.name.split(':')[1]
        task = self._resolve_task(sid)
        return content_stamp(self.server, task) if task is not None else teams.ledger_stamp(sid)

    @staticmethod
    def _clear_error(topic):
        topic.error_stamp = None
        topic.error_until = 0
        topic.error_count = 0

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
            old_ws, new_ws = old.get('window_start', 0), payload.get('window_start', 0)
            if (isinstance(before, list) and isinstance(after, list)
                    and type(old_ws) is int and type(new_ws) is int and 0 <= old_ws <= new_ws):
                shift = new_ws - old_ws
                overlap = len(before) - shift
                if (0 <= shift <= len(before) and len(after) >= overlap
                        and after[:overlap] == before[shift:]):
                    body = dict({k: v for k, v in payload.items() if k != 'messages'}, delta=True,
                                base_count=len(before), base_window_start=old_ws, append=after[overlap:])
                    if shift:
                        body['trim_head'] = shift
                    return K.DELTA, body
        return K.SNAPSHOT, payload

    def _drop_baseline(self, channel, topic):
        size = self._baseline_lru.pop((channel.id, topic.id), 0)
        self._baseline_bytes -= size
        topic.snapshot = topic.stamp = topic.payload_hash = None
        topic.oversized = False
        self._clear_error(topic)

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

    def _publish(self, channel, topic, generation, force=False, prepared=None):
        from tatai.web.inprocess import ResponseTooLarge
        with self._condition:
            if generation != self._generation or not self._ready or self._stopping:
                return
        if topic.error_count and topic.error_stamp is None and time.monotonic() < topic.error_until:
            if force:
                self._pull_error((channel.id, topic.id), generation, BrokerStatus.NOT_FOUND)
            return
        stamp = None
        try:
            stamp = (self._stamp(channel, topic) if topic.name.startswith('session:') or channel.scope is not None
                     else self._change_seq)
            if (topic.error_count and topic.error_stamp == stamp
                    and time.monotonic() < topic.error_until):
                if force:
                    self._pull_error((channel.id, topic.id), generation, BrokerStatus.NOT_FOUND)
                return
        except Exception:
            self._record_error(channel, topic, generation, stamp, force)
            return
        if topic.oversized and stamp is not None and topic.stamp == stamp:
            if force:
                self._pull_error((channel.id, topic.id), generation, BrokerStatus.NOT_FOUND)
            return
        if (not force and topic.name.endswith(':messages') and stamp is not None
                and topic.payload_hash is not None and topic.stamp == stamp):
            return
        try:
            payload = self._read(channel, topic) if prepared is None else prepared
            if topic.name == 'board:sessions':
                payload = dict(payload, rev=payload['sessions_rev'])
                if (not force and isinstance(topic.snapshot, dict)
                        and payload['rev'] == topic.snapshot.get('rev') and payload == topic.snapshot):
                    with self._condition:
                        if generation == self._generation:
                            topic.stamp = stamp
                            self._clear_error(topic)
                    return ()
            prev_sessions_snapshot = topic.snapshot if topic.name == 'board:sessions' and isinstance(topic.snapshot, dict) else None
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
                        self._clear_error(topic)
                return ()
            kind, body = (K.SNAPSHOT, payload) if force else self._delta(topic, payload)
            changed_session_ids = ()
            if prev_sessions_snapshot is not None:
                prev_rows = {row['session_id']: row for row in prev_sessions_snapshot.get('sessions', ()) if isinstance(row, dict) and row.get('session_id')}
                changed_session_ids = tuple(
                    row['session_id'] for row in payload.get('sessions', ())
                    if isinstance(row, dict) and row.get('session_id') and prev_rows.get(row['session_id']) != row
                )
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
        except Exception:
            self._record_error(channel, topic, generation, stamp, force)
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
                self._clear_error(topic)
                if (channel.id, topic.id) not in self._baseline_lru:
                    topic.snapshot = None
                topic.deltas = topic.deltas + 1 if kind == K.DELTA else 0
                self._metrics['publications'] += 1
                self._metrics['delta' if kind == K.DELTA else 'snapshot'] += 1
                self._metrics['bytes'] += len(blob)
        self._call(commit)
        return changed_session_ids

    def _record_error(self, channel, topic, generation, stamp, force):
        with self._condition:
            if generation != self._generation:
                return
            topic.error_stamp = stamp
            topic.error_count += 1
            topic.error_until = time.monotonic() + min(60, 2 * 2 ** min(topic.error_count - 1, 5))
        LOG.warning('broker topic read failed; backing off: %s', topic.name, exc_info=True)
        if force:
            self._pull_error((channel.id, topic.id), generation, BrokerStatus.NOT_FOUND)

    def _drain_pulls(self, generation):
        done = set()
        while True:
            with self._condition:
                if generation != self._generation or not self._ready or self._stopping:
                    return done
                pair = next(iter(self._pulls), None)
            if pair is None:
                return done
            try:
                indexed = self._resolve_pull(pair)
                if indexed is None:
                    self._pull_error(pair, generation, BrokerStatus.FORBIDDEN)
                else:
                    self._publish(*indexed, generation, force=True)
            except Exception:
                LOG.exception('broker pull resolution failed')
                self._pull_error(pair, generation, BrokerStatus.NOT_FOUND)
            finally:
                with self._condition:
                    self._pulls.discard(pair)
                done.add(pair)

    @staticmethod
    def _is_actively_running(row):
        if row.get('needs_input') or row.get('needs_approval') or row.get('awaiting'):
            return False
        team = row.get('team') or {}
        if team.get('enabled'):
            return team.get('status') == 'running'
        return row.get('status') in {'running', 'starting', 'launching'}

    def _select_hot(self, channel, payload, previous):
        before = {r['session_id']: r for r in (previous or {}).get('sessions', ())}
        candidates = []
        changed = set()
        for row in payload.get('sessions', ()):
            sid = row['session_id']
            old = before.get(sid)
            if old != row:
                changed.add(sid)
            team = row.get('team') or {}
            human = bool(row.get('needs_input') or row.get('needs_approval') or row.get('awaiting')
                         or team.get('status') == 'paused_checkpoint'
                         or (team.get('final_gate_state') or {}).get('status') == 'fuse_warning')
            completed = bool(old and self._is_actively_running(old) and not self._is_actively_running(row))
            if (row.get('archived') or row.get('is_repo_integrator') or self._is_actively_running(row)
                    or not (human or completed or row.get('unread'))):
                continue
            candidates.append((row, human, completed))
        candidates.sort(key=lambda item: (item[1], item[2], bool(item[0].get('unread')),
                         item[0].get('last_activity_at') or item[0].get('updated_at') or 0), reverse=True)
        hot = {self._register(channel, 'session:' + row['session_id'] + ':messages')
               for row, _, _ in candidates[:self.max_hot_sessions]}
        return hot, changed

    def flush_once(self):
        """Final replies reach the cache before the list can announce completion."""
        with self._condition:
            if not self._ready or self._stopping:
                return
            generation = self._generation
        done = self._drain_pulls(generation)
        with self._condition:
            dirty, self._dirty = self._dirty, False
            self._dirty_since = None
            self._urgent_dirty = False
            all_dirty, self._all_sids_dirty = self._all_sids_dirty, False
            dirty_sids, self._dirty_sids = self._dirty_sids, set()
        if not dirty:
            return
        if not all_dirty and dirty_sids:
            try:
                from tatai.core import teams
                dirty_sids = dirty_sids | {root_sid for sid in dirty_sids
                                          if (root_sid := teams.root_for_worker_session(sid))}
            except Exception:
                pass
        self._refresh_index(all_dirty, dirty_sids)
        done.update(self._drain_pulls(generation))
        with self._condition:
            channels = [c for c in self._channels.values() if c.subscribers]
            jobs = {(c.id, tid): (c, c.topics[tid]) for c in channels
                    for tid in c.demanded if tid in c.topics
                    and (all_dirty or (c.topics[tid].payload_hash is None and not c.topics[tid].oversized)
                         or c.topics[tid].name.startswith('board:')
                         or (c.scope.session_id if c.scope is not None else
                             c.topics[tid].name.split(':')[1]) in dirty_sids)}

        def publish(channel, topic, prepared=None):
            pair = (channel.id, topic.id)
            done.update(self._drain_pulls(generation))
            if pair not in done:
                self._publish(channel, topic, generation, prepared=prepared)
                done.add(pair)
            done.update(self._drain_pulls(generation))

        # Explicitly watched messages take priority over all background work.
        for channel, topic in jobs.values():
            if topic.name.endswith(':messages'):
                publish(channel, topic)
        for channel in channels:
            if channel.scope is not None:
                continue
            tid = bc.topic_id_for(channel.key.channel_key, 'board:sessions')
            if tid not in channel.demanded:
                continue
            topic = channel.topics[tid]
            if (topic.error_count and topic.error_stamp == self._change_seq
                    and time.monotonic() < topic.error_until):
                continue
            done.update(self._drain_pulls(generation))
            try:
                payload = self._read(channel, topic)
                # Freeze before subsequent reads, which can mutate test or external readers' objects.
                payload = deepcopy(payload)
                with self._condition:
                    if generation != self._generation or not self._ready or self._stopping:
                        return
                    new_hot, changed_sids = self._select_hot(channel, payload, topic.snapshot)
                    old_hot = channel.hot
            except Exception:
                self._record_error(channel, topic, generation, self._change_seq, False)
                continue
            done.update(self._drain_pulls(generation))
            for hot_tid in sorted(new_hot):
                with self._condition:
                    if generation != self._generation:
                        return
                    hot_topic = channel.topics.get(hot_tid)
                if hot_topic is None:
                    continue
                sid = hot_topic.name.split(':')[1]
                if (((hot_topic.payload_hash is None or hot_tid not in old_hot)
                        and not hot_topic.oversized) or all_dirty
                        or sid in dirty_sids or sid in changed_sids):
                    # _publish retains the stamp-aware oversize guard, including unknown stamps.
                    publish(channel, hot_topic)
            publish(channel, topic, prepared=payload)
            with self._condition:
                if generation == self._generation and self._ready:
                    channel.hot = new_hot
            for sid in changed_sids:
                meta_tid = bc.topic_id_for(channel.key.channel_key, 'session:' + sid + ':meta')
                if meta_tid in channel.demanded and meta_tid in channel.topics:
                    jobs.setdefault((channel.id, meta_tid), (channel, channel.topics[meta_tid]))
        for channel, topic in jobs.values():
            if not topic.name.endswith(':messages') and topic.name != 'board:sessions':
                publish(channel, topic)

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
                while True:
                    if self._stopping:
                        return
                    if not self._ready:
                        self._condition.wait()
                        continue
                    if self._pulls:
                        generation = self._generation
                        pull_only = True
                        break
                    if not (self._dirty and any(c.subscribers for c in self._channels.values())):
                        self._condition.wait()
                        continue
                    now = time.monotonic()
                    if self._dirty_since is None:
                        self._dirty_since = now
                    deadline = self._dirty_since + self.debounce
                    if not self._urgent_dirty and self._last_flush_at is not None:
                        deadline = max(deadline, self._last_flush_at + self.min_interval)
                    if now < deadline:
                        self._condition.wait(deadline - now)
                        continue
                    pull_only = False
                    self._last_flush_at = now
                    break
            try:
                if pull_only:
                    self._drain_pulls(generation)
                else:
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
