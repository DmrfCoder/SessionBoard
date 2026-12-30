"""Broker v1 contract, cache, access control and real loopback relay tests."""
import asyncio
import gzip
import hashlib
import hmac
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tatai.remote import envelope, mux
from tatai.remote import broker_crypto as bc
from tatai.remote.broker_store import BrokerStore
from tatai.remote.constants import (BrokerGrantFlags as G, BrokerKind as K, BrokerScope, BrokerStatus as S,
                                    BrokerSubFlags as F, EnvelopeType as E, ErrorCode, MAX_BROKER_CHUNK_BYTES,
                                    MAX_BROKER_OBJECT_BYTES, MAX_ENVELOPE_SIZE, MuxType)
from tatai.remote.errors import RelayProtocolError
from tatai.remote.keys import Identity
from tatai.remote.relay_server import RelayServer, _AgentSlot, _ClientConn
from tatai.remote.schedule import DirectionKeys, TrafficKeys
from tatai.remote.session import ChannelKeyReceived, SecureSession, SessionClosed

A, C, T, KEY = b'a' * 32, b'c' * 16, b't' * 16, b'k' * 32


def pub(seq=1, epoch=1, kind=K.SNAPSHOT, payload=b'cipher', channel=C, topic=T, idx=0, count=1):
    return envelope.parse_envelope(envelope.encode_broker_pub(channel, topic, seq, epoch, kind, idx, count, payload))


class BrokerEnvelopeTest(unittest.TestCase):
    def test_broker_miss_timeout_is_short(self):
        from tatai.remote.relay_server import BROKER_MISS_TIMEOUT
        self.assertEqual(BROKER_MISS_TIMEOUT, 8.0)

    def test_all_envelopes_exact_contract_and_roundtrip(self):
        head = lambda e: bytes((1, e))
        topic = head(E.BROKER_PUB) + C + T
        rows = [
            (envelope.encode_broker_cap(1, 4194304, 16777216), head(E.BROKER_CAP) + struct.pack('>III', 1, 4194304, 16777216)),
            (envelope.encode_broker_grant(7, C, G.READ), head(E.BROKER_GRANT) + struct.pack('>I', 7) + C + b'\x01'),
            (envelope.encode_broker_pub(C, T, 4, 2, K.DELTA, 0, 1, b'opaque'),
             topic + struct.pack('>QQBHH', 4, 2, 2, 0, 1) + b'opaque'),
            (envelope.encode_broker_purge(C), head(E.BROKER_PURGE) + C + bytes(16)),
            (envelope.encode_broker_demand(C, 2, (T,)), head(E.BROKER_DEMAND) + C + struct.pack('>HH', 2, 1) + T),
            (envelope.encode_broker_pull(C, T), head(E.BROKER_PULL) + C + T),
            (envelope.encode_broker_pull_err(C, T, 404), head(E.BROKER_PULL_ERR) + C + T + b'\x01\x94'),
            (envelope.encode_client_broker_sub(C, T, 3, F.SUBSCRIBE), head(E.CLIENT_BROKER_SUB) + C + T + struct.pack('>QB', 3, 1)),
            (envelope.encode_client_broker_data(C, T, 4, 2, K.SNAPSHOT, 0, 1, b'opaque'),
             head(E.CLIENT_BROKER_DATA) + C + T + struct.pack('>QQBHH', 4, 2, 1, 0, 1) + b'opaque'),
            (envelope.encode_client_broker_sync(C, T, 4, 200), head(E.CLIENT_BROKER_SYNC) + C + T + struct.pack('>QH', 4, 200)),
        ]
        for raw, expected in rows:
            with self.subTest(type=raw[1]):
                self.assertEqual(raw, expected)
                msg = envelope.parse_envelope(raw)
                self.assertEqual(msg.type, raw[1])
                if msg.payload is None:
                    with self.assertRaises(RelayProtocolError):
                        envelope.parse_envelope(raw + b'x')
                for length in range(2, len(raw) if msg.payload is None else 55):
                    with self.assertRaises(RelayProtocolError):
                        envelope.parse_envelope(raw[:length])
        self.assertEqual(envelope.parse_envelope(rows[4][0]).topic_ids, (T,))

    def test_strict_flags_kind_count_and_size(self):
        valid = bytearray(envelope.encode_broker_pub(C, T, 1, 1, 1, 0, 1, b''))
        for offset, value in ((50, 9), (54, 0), (52, 1)):
            raw = bytearray(valid)
            raw[offset] = value
            with self.assertRaises(RelayProtocolError):
                envelope.parse_envelope(raw)
        for flags in (0, 3, 8):
            with self.assertRaises(ValueError):
                envelope.encode_broker_grant(1, C, flags)
        for flags in (0, 3, 6, 8):
            with self.assertRaises(ValueError):
                envelope.encode_client_broker_sub(C, T, 0, flags)
        raw = envelope.encode_broker_pub(C, T, 1, 1, 1, 0, 1, bytes(MAX_BROKER_CHUNK_BYTES))
        self.assertLessEqual(len(raw), MAX_ENVELOPE_SIZE)
        with self.assertRaises(RelayProtocolError):
            envelope.parse_envelope(raw + b'x')
        with self.assertRaises(ValueError):
            envelope.encode_broker_purge(b'short')
        with self.assertRaises(ValueError):
            envelope.encode_broker_demand(C, 1, [T] * 513)
        with self.assertRaises(ValueError):
            envelope.encode_broker_demand(C, 1, [T, T])
        with self.assertRaises(RelayProtocolError):
            envelope.parse_envelope(bytes((1, E.BROKER_DEMAND)) + C + struct.pack('>HH', 1, 513))
        with self.assertRaises(RelayProtocolError):
            envelope.parse_envelope(bytes((1, E.CLIENT_BROKER_SUB)) + C + T + struct.pack('>QB', 0, 8))

    def test_v1_v2_wire_unchanged(self):
        self.assertEqual(envelope.encode_data(7, b'x'), b'\x01\x20\x00\x00\x00\x07x')
        headers = (('accept-encoding', 'gzip'),)
        for version in (2, 3):
            frame = mux.encode_request(1, 'GET', '/api/summary', headers, 0, version)
            self.assertEqual(mux.parse_frame(frame, version).headers, headers)
        with self.assertRaises(ValueError):
            mux.encode_request(1, 'GET', '/api/summary', headers, 0, 1)


class BrokerCryptoTest(unittest.TestCase):
    def test_derived_ids_and_aad_exact_bytes(self):
        self.assertEqual(bc.owner_channel_id(A), hashlib.sha256(b'tatai-broker-v1:owner:' + A).digest()[:16])
        self.assertEqual(bc.share_channel_id(A, T), hashlib.sha256(b'tatai-broker-v1:share:' + A + T).digest()[:16])
        self.assertEqual(bc.topic_id_for(KEY, '会话'), hmac.new(KEY, b'tatai-broker-v1:topic:' + '会话'.encode(), hashlib.sha256).digest()[:16])
        self.assertEqual(bc.broker_aad(A, C, T, 2, 4, K.DELTA),
                         b'tatai-broker-v1\x00' + A + C + T + struct.pack('>QQB', 2, 4, 2))
        self.assertNotEqual(bc.owner_channel_id(A), bc.share_channel_id(A, T))

    def test_raw_gzip_and_nonce_uniqueness(self):
        for body in (b'abc', b'x' * 50000, os.urandom(20000)):
            blob = bc.seal_broker_blob(KEY, A, C, T, 1, 1, 1, body)
            self.assertEqual(bc.open_broker_blob(KEY, A, C, T, 1, 1, 1, blob), body)
            again = bc.seal_broker_blob(KEY, A, C, T, 1, 1, 1, body)
            self.assertNotEqual(blob[:12], again[:12])
            chunks = bc.split_broker_chunks(blob)
            self.assertEqual(bc.reassemble_broker_chunks(chunks), blob)
            self.assertTrue(all(len(chunk) <= MAX_BROKER_CHUNK_BYTES for chunk in chunks))

    def test_every_aad_dimension_and_ciphertext_is_authenticated(self):
        blob = bc.seal_broker_blob(KEY, A, C, T, 1, 2, 1, b'private')
        args = [KEY, A, C, T, 1, 2, 1, blob]
        for i, bad in enumerate((b'z' * 32, b'z' * 32, b'z' * 16, b'z' * 16, 2, 3, 2, blob[:-1] + bytes((blob[-1] ^ 1,)))):
            altered = list(args)
            altered[i] = bad
            with self.assertRaises(RelayProtocolError):
                bc.open_broker_blob(*altered)

    def test_decompression_limit_and_invalid_flag(self):
        from tatai.remote import crypto
        for plain in (b'\x02abc', b'\x01invalid', b'\x01' + gzip.compress(b'x' * (bc.MAX_BROKER_PLAINTEXT_BYTES + 1))):
            nonce = os.urandom(12)
            blob = nonce + crypto.aes_gcm_seal(KEY, nonce, plain, bc.broker_aad(A, C, T, 1, 1, 1))
            with self.assertRaises(RelayProtocolError):
                bc.open_broker_blob(KEY, A, C, T, 1, 1, 1, blob)
        with self.assertRaises(ValueError):
            bc.split_broker_chunks(bytes(MAX_BROKER_OBJECT_BYTES + 1))
        self.assertEqual(bc.reassemble_broker_chunks(bc.split_broker_chunks(b'')), b'')


class ChannelKeyTest(unittest.TestCase):
    def sessions(self, version=3):
        direction = DirectionKeys(KEY, bytes(12))
        keys = TrafficKeys(direction, direction)
        agent, device = SecureSession('agent', keys, version, 0), SecureSession('device', keys, version, 0)
        agent.accept('Mac', 0)
        device.receive(agent.data_to_send()[0], 0)
        return agent, device

    def test_exact_wire_and_received_event(self):
        raw = mux.encode_channel_key(1, C, 9, KEY, G.READ)
        self.assertEqual(raw, b'\x06' + bytes(4) + b'\x01' + C + struct.pack('>Q', 9) + KEY + b'\x01')
        self.assertEqual(mux.parse_frame(raw, 3).key_epoch, 9)
        agent, device = self.sessions()
        agent.send_channel_key(1, C, 9, KEY, G.READ)
        event, = device.receive(agent.data_to_send()[0], 0)
        self.assertIsInstance(event, ChannelKeyReceived)
        self.assertEqual((event.scope, event.channel_id, event.key_epoch, event.channel_key, event.flags), (1, C, 9, KEY, G.READ))

    def test_channel_key_flags_are_exact_read_or_revoke(self):
        for flag in (0, 3, 7, 8, 255):
            with self.subTest(flag=flag):
                with self.assertRaises(ValueError):
                    mux.encode_channel_key(1, C, 1, KEY, flag)
                raw = mux.encode_channel_key(1, C, 1, KEY)[:-1] + bytes([flag])
                with self.assertRaises(RelayProtocolError):
                    mux.parse_frame(raw, 3)
        for flag in (G.READ, G.REVOKE):
            self.assertEqual(mux.parse_frame(mux.encode_channel_key(1, C, 1, KEY, flag), 3).flags, flag)
        self.assertEqual(mux.parse_frame(mux.encode_channel_key(1, C, 1, KEY), 3).flags, G.READ)

    def test_version_direction_and_stream_zero(self):
        raw = mux.encode_channel_key(1, C, 1, KEY)
        for version in (1, 2):
            with self.assertRaises(RelayProtocolError):
                mux.parse_frame(raw, version)
            agent, _ = self.sessions(version)
            with self.assertRaises(ValueError):
                agent.send_channel_key(1, C, 1, KEY)
        with self.assertRaises(RelayProtocolError):
            mux.parse_frame(raw[:4] + b'\x01' + raw[5:], 3)
        agent, device = self.sessions()
        with self.assertRaises(ValueError):
            device.send_channel_key(1, C, 1, KEY)
        event, = agent.receive(device._records.seal(raw), 0)
        self.assertIsInstance(event, SessionClosed)
        with self.assertRaises(RelayProtocolError):
            mux.parse_frame(raw[:5] + b'\x03' + raw[6:], 3)


class BrokerStoreTest(unittest.TestCase):
    def setUp(self):
        self.store = BrokerStore()

    def add(self, **kwargs):
        return self.store.publish(A, pub(**kwargs))

    def query(self, since=0, channel=C, topic=T):
        return self.store.query_since(A, channel, topic, since)

    def test_snapshot_tail_and_continuous_delta(self):
        self.add(seq=10)
        self.add(seq=11, kind=K.DELTA)
        self.add(seq=12, kind=K.DELTA)
        self.assertEqual([o.seq for o in self.query().objects], [10, 11, 12])
        self.assertEqual([o.seq for o in self.query(10).objects], [11, 12])
        self.assertEqual(self.query(12).status, S.UP_TO_DATE)
        self.assertEqual([o.seq for o in self.query(99).objects], [10, 11, 12])
        self.assertEqual(self.store.cached_bytes, 18)
        self.assertEqual(self.store.agent_cached_bytes(A), 18)

    def test_zero_cursor_requires_snapshot_even_for_continuous_delta(self):
        self.add(seq=1, kind=K.DELTA)
        self.assertEqual(self.query(0).status, S.NOT_FOUND)
        self.assertFalse(self.query(0).objects)

    def test_sequence_zero_snapshot_is_never_skipped(self):
        self.add(seq=0)
        self.assertEqual([obj.seq for obj in self.query(0).objects], [0])
        self.add(seq=1, kind=K.DELTA)
        self.assertEqual([obj.seq for obj in self.query(0).objects], [0, 1])

    def test_gap_and_delta_ring_miss_until_new_snapshot(self):
        self.store.max_deltas_per_topic = 2
        self.add(seq=1)
        for seq in (2, 3, 4):
            self.add(seq=seq, kind=K.DELTA)
        self.assertEqual(self.query().status, S.NOT_FOUND)
        self.assertEqual([o.seq for o in self.query(2).objects], [3, 4])
        self.add(seq=6, kind=K.DELTA)
        self.assertEqual(self.query(4).status, S.NOT_FOUND)
        self.add(seq=7)
        self.assertEqual([o.seq for o in self.query().objects], [7])
        self.assertEqual(self.store.cached_bytes, 6)

    def test_same_version_snapshot_repairs_missing_or_truncated_baseline(self):
        self.add(seq=9, kind=K.DELTA)
        self.add(seq=10, kind=K.DELTA)
        self.assertEqual(self.query().status, S.NOT_FOUND)
        self.add(seq=10, payload=b'baseline')
        self.assertEqual([o.seq for o in self.query().objects], [10])
        self.assertEqual(self.query().objects[0].payload, b'baseline')
        self.assertIsNone(self.add(seq=10, payload=b'replayed'))
        self.store.purge(A, C)
        self.add(seq=10, kind=K.DELTA)
        self.add(seq=9, payload=b'older baseline')
        self.assertEqual([o.seq for o in self.query().objects], [9, 10])
        self.assertEqual(self.query().latest_seq, 10)

    def test_out_of_order_chunks_and_duplicate_validation(self):
        self.assertIsNone(self.add(idx=1, count=2, payload=b'b'))
        self.assertEqual(self.store.cached_bytes, 1)
        self.assertIsNone(self.add(idx=1, count=2, payload=b'b'))
        obj = self.add(idx=0, count=2, payload=b'a')
        self.assertEqual(obj.payload, b'ab')
        self.assertEqual(self.store.cached_bytes, 2)
        self.assertIsNone(self.add(payload=b'replay'))
        self.add(seq=2, idx=0, count=2, payload=b'x')
        with self.assertRaises(ValueError):
            self.add(seq=2, idx=0, count=2, payload=b'y')
        self.assertEqual(self.store.cached_bytes, 2)
        self.add(seq=2, idx=0, count=2)
        with self.assertRaises(ValueError):
            self.add(seq=2, idx=1, count=3)
        self.assertEqual(self.store.cached_bytes, 2)

    def test_epoch_rotation_clears_whole_channel_and_fences_old_generation(self):
        other = b'u' * 16
        self.add(seq=10)
        self.add(seq=10, topic=other)
        self.add(seq=11, idx=0, count=2)
        self.add(seq=1, epoch=2)
        self.assertEqual(self.query(topic=other).status, S.NOT_FOUND)
        self.assertIsNone(self.add(seq=99, epoch=1, topic=other))
        self.store.purge(A, C)
        self.assertIsNone(self.add(seq=100, epoch=1))
        self.assertEqual(self.store.cached_bytes, 0)
        self.assertEqual(self.query().status, S.NOT_FOUND)

    def test_object_partial_total_agent_and_lru_bounds(self):
        self.store = BrokerStore(max_object_bytes=9, max_agent_cache_bytes=12, max_total_cache_bytes=15)
        self.add(payload=b'123456', topic=b'1' * 16)
        self.add(payload=b'123456', topic=b'2' * 16)
        self.query(topic=b'1' * 16)
        self.add(payload=b'123456', topic=b'3' * 16)
        self.assertEqual(self.query(topic=b'2' * 16).status, S.NOT_FOUND)
        self.assertEqual(self.store.cached_bytes, 12)
        other = b'b' * 32
        self.store.publish(other, pub(payload=b'123456'))
        self.assertLessEqual(self.store.cached_bytes, 15)
        self.assertEqual(self.store.cached_bytes, sum(self.store._agent_bytes.values()))
        self.add(seq=2, idx=0, count=2, payload=b'123456')
        with self.assertRaises(ValueError):
            self.add(seq=2, idx=1, count=2, payload=b'123456')
        self.assertLessEqual(self.store.agent_cached_bytes(A), 12)
        self.store.drop_agent(A)
        self.store.drop_agent(other)
        self.assertEqual(self.store.cached_bytes, 0)
        self.assertEqual(self.store.topic_count, 0)

    def test_default_four_megabyte_object_limit_and_precise_accounting(self):
        payload = b'x' * MAX_BROKER_OBJECT_BYTES
        chunks = bc.split_broker_chunks(payload)
        for idx, chunk in enumerate(chunks):
            obj = self.add(idx=idx, count=len(chunks), payload=chunk)
        self.assertEqual(obj.size, MAX_BROKER_OBJECT_BYTES)
        self.assertEqual(self.store.cached_bytes, MAX_BROKER_OBJECT_BYTES)
        self.assertEqual(obj.payload, payload)
        self.store.purge(A, C)
        self.assertEqual(self.store.cached_bytes, 0)
        extra = chunks + (b'x',)
        with self.assertRaises(ValueError):
            for idx, chunk in enumerate(extra):
                self.add(seq=2, idx=idx, count=len(extra), payload=chunk)
        self.assertEqual(self.store.cached_bytes, 0)
        self.assertFalse(self.store._partials)

    def test_partial_ttl_metadata_bounds_and_targeted_purge(self):
        self.store = BrokerStore(max_pending=2, max_topics=3)
        for seq in (1, 2, 3):
            self.add(seq=seq, count=2, payload=b'')
        self.assertEqual(len(self.store._partials), 2)
        self.store.expire_partials(float('inf'))
        self.assertEqual(self.store.cached_bytes, 0)
        self.assertEqual(len(self.store._partials), 0)
        for i in range(5):
            self.add(topic=bytes([i]) * 16)
        self.assertEqual(self.store.topic_count, 3)
        self.store.purge(A, C, bytes([4]) * 16)
        self.assertEqual(self.store.topic_count, 2)
        self.assertEqual(self.store.cached_bytes, 12)

    def test_epoch_fences_have_global_metadata_bound(self):
        self.store = BrokerStore(max_topics=2)
        for i in range(2):
            self.add(channel=bytes([i]) * 16)
            self.store.purge(A, bytes([i]) * 16)
        with self.assertRaises(ValueError):
            self.store.publish(b'b' * 32, pub())
        self.assertEqual(len(self.store._epochs), 2)
        self.store.drop_agent(A)
        self.assertIsNotNone(self.store.publish(b'b' * 32, pub()))

    def test_agent_and_share_channel_isolation(self):
        self.add()
        share = bc.share_channel_id(A, T)
        self.add(channel=share, payload=b'share')
        self.assertEqual(self.query(channel=share).objects[0].payload, b'share')
        self.assertEqual(self.store.query_since(b'b' * 32, C, T).status, S.NOT_FOUND)
        self.store.purge(A, share)
        self.assertEqual(self.query().objects[0].payload, b'cipher')


class FakeWS:
    def __init__(self):
        self.sent = []
        self.close_code = None

    async def send(self, raw):
        self.sent.append(envelope.parse_envelope(raw))

    async def close(self, code):
        self.close_code = code


class BrokerRelayTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.server = RelayServer(listen_port=0, relay_hosts=('localhost',))
        self.slot = _AgentSlot(A, FakeWS())
        self.slot.broker_enabled = True
        self.server.agents[A] = self.slot
        self.clients = []
        self.addAsyncCleanup(self.cleanup)

    async def cleanup(self):
        self.server._clear_broker_slot(self.slot)
        await asyncio.sleep(0)

    def client(self, channel=C):
        i = len(self.clients) + 1
        conn = _ClientConn(i, FakeWS(), 'test', lambda _: None, started=0, agent_short_id='test')
        if channel:
            conn.granted_channels.add(channel)
        conn.ready = True
        self.slot.conns[i] = conn
        self.clients.append(conn)
        return conn

    def drain(self, conn):
        out = []
        while not conn.queue.empty():
            _, raw = conn.queue.get_nowait()
            out.append(envelope.parse_envelope(raw))
        return out

    async def sub(self, conn, since=0, flags=F.SUBSCRIBE, channel=C, topic=T):
        msg = envelope.parse_envelope(envelope.encode_client_broker_sub(channel, topic, since, flags))
        await self.server._handle_broker_sub(self.slot, conn, msg)

    async def publish(self, **kwargs):
        await self.server._handle_broker_agent(self.slot, pub(**kwargs))

    async def test_five_clients_singleflight_then_cached_reconnect_no_pull(self):
        clients = [self.client() for _ in range(5)]
        for client in clients:
            await self.sub(client)
        pulls = [m for m in self.slot.ws.sent if m.type == E.BROKER_PULL]
        self.assertEqual(len(pulls), 1)
        await self.publish()
        for client in clients:
            rows = self.drain(client)
            self.assertEqual([m.type for m in rows], [E.CLIENT_BROKER_DATA, E.CLIENT_BROKER_SYNC])
            self.assertEqual(rows[0].payload, b'cipher')
            self.assertEqual(rows[1].status, 200)
        self.assertFalse(self.slot.broker_pending)
        again = self.client()
        await self.sub(again, flags=F.FETCH_ONCE)
        self.assertEqual(len([m for m in self.slot.ws.sent if m.type == E.BROKER_PULL]), 1)
        self.assertEqual(self.drain(again)[-1].status, 200)
        await self.sub(again, since=1, flags=F.FETCH_ONCE)
        self.assertEqual(self.drain(again)[-1].status, 0)

    async def test_forbidden_share_cannot_read_or_create_demand(self):
        share = b's' * 16
        conn = self.client(channel=share)
        await self.publish()
        await self.sub(conn)
        self.assertEqual(self.drain(conn)[-1].status, 403)
        self.assertFalse(self.slot.broker_pending)
        self.assertFalse(self.slot.ws.sent)
        self.assertFalse(conn.broker_subscriptions)
        await self.publish(channel=share)
        await self.sub(conn, channel=share)
        self.assertEqual(self.drain(conn)[0].payload, b'cipher')

    async def test_demand_dedup_and_last_unsubscribe_sleep(self):
        conn = self.client()
        await self.publish()
        await self.sub(conn)
        count = len(self.slot.ws.sent)
        await self.sub(conn, since=1)
        self.assertEqual(len(self.slot.ws.sent), count)
        await self.sub(conn, flags=F.UNSUBSCRIBE)
        demand = self.slot.ws.sent[-1]
        self.assertEqual((demand.type, demand.subscriber_count, demand.topic_ids), (E.BROKER_DEMAND, 0, ()))

    async def test_timeout_and_agent_pull_error(self):
        conn = self.client()
        with patch('tatai.remote.relay_server.BROKER_MISS_TIMEOUT', 0.01):
            await self.sub(conn, flags=F.FETCH_ONCE)
            await asyncio.wait_for(conn.queue.get(), 1)
        self.assertFalse(self.slot.broker_pending)
        # Explicit failure finishes exactly the current flight.
        await self.sub(conn, flags=F.FETCH_ONCE)
        err = envelope.parse_envelope(envelope.encode_broker_pull_err(C, T, 404))
        await self.server._handle_broker_agent(self.slot, err)
        self.assertEqual(self.drain(conn)[-1].status, 404)
        self.assertFalse(self.slot.broker_pending)
        self.assertEqual(self.slot.ws.sent[-1].subscriber_count, 0)

    async def test_revoke_disconnects_removes_waiter_and_stops_demand(self):
        conn = self.client()
        await self.sub(conn)
        msg = envelope.parse_envelope(envelope.encode_broker_grant(conn.conn_id, C, G.REVOKE))
        await self.server._handle_broker_agent(self.slot, msg)
        await asyncio.sleep(0)
        self.assertTrue(conn.closed)
        self.assertNotIn(conn.conn_id, self.slot.conns)
        self.assertFalse(conn.granted_channels)
        self.assertFalse(self.slot.broker_pending)
        self.assertEqual(conn.ws.close_code, 4000 + ErrorCode.REVOKED)
        self.assertEqual([m for m in self.slot.ws.sent if m.type == E.BROKER_DEMAND][-1].subscriber_count, 0)

    async def test_slow_client_does_not_block_healthy_fanout(self):
        slow, fast = self.client(), self.client()
        slow.queue = asyncio.Queue(maxsize=1)
        await self.sub(slow)
        await self.sub(fast)
        slow.queue.put_nowait(('DATA', b'full'))
        await self.publish()
        await asyncio.sleep(0)
        self.assertTrue(slow.closed)
        self.assertFalse(fast.closed)
        self.assertEqual([m.type for m in self.drain(fast)], [E.CLIENT_BROKER_DATA, E.CLIENT_BROKER_SYNC])
        self.assertNotIn(slow.conn_id, self.slot.conns)

    async def test_delta_only_zero_cursor_keeps_singleflight_until_snapshot(self):
        conn = self.client()
        await self.publish(seq=1, kind=K.DELTA)
        await self.sub(conn)
        self.assertEqual(len([m for m in self.slot.ws.sent if m.type == E.BROKER_PULL]), 1)
        self.assertFalse(self.drain(conn))
        await self.publish(seq=2, kind=K.DELTA)
        self.assertFalse(self.drain(conn))
        self.assertIn((C, T), self.slot.broker_pending)
        await self.publish(seq=2)
        rows = self.drain(conn)
        self.assertEqual(rows[0].kind, K.SNAPSHOT)
        self.assertFalse(self.slot.broker_pending)

    async def test_slow_queue_racing_client_finally_notifies_source_exactly_once(self):
        conn = self.client()
        conn.queue = asyncio.Queue(maxsize=1)
        conn.queue.put_nowait(('DATA', b'full'))
        self.assertFalse(self.server._broker_queue(self.slot, conn, b'new'))
        self.assertTrue(conn.failing)
        self.assertFalse(conn.closed)
        self.assertFalse(self.server._broker_queue(self.slot, conn, b'newer'))
        active = self.slot.conns.pop(conn.conn_id, None) is conn and not conn.closed
        conn.closed = True
        conn.mark_ready_or_closed()
        await self.server._broker_remove_client(self.slot, conn)
        if active:
            await self.slot.send(envelope.encode_conn(E.CONN_CLOSED, conn.conn_id, ErrorCode.SHUTDOWN))
        await asyncio.sleep(0)
        self.assertEqual(len([m for m in self.slot.ws.sent if m.type == E.CONN_CLOSED]), 1)
        self.assertNotIn(conn.conn_id, self.slot.conns)

    async def test_chunks_purge_rotation_and_deltas(self):
        conn = self.client()
        await self.sub(conn)
        await self.publish(idx=0, count=2, payload=b'a')
        self.assertFalse(self.drain(conn))
        await self.publish(idx=1, count=2, payload=b'b')
        rows = self.drain(conn)
        self.assertEqual([m.chunk_idx for m in rows[:-1]], [0, 1])
        await self.publish(seq=2, kind=K.DELTA)
        self.assertEqual(self.drain(conn)[0].kind, K.DELTA)
        await self.server._handle_broker_agent(self.slot, envelope.parse_envelope(envelope.encode_broker_purge(C)))
        await self.publish(seq=1, epoch=2)
        rows = self.drain(conn)
        self.assertEqual((rows[0].seq, rows[0].key_epoch), (1, 2))
        await self.publish(seq=99, epoch=1)
        self.assertFalse(self.drain(conn))

    async def test_singleflight_gap_is_healed_by_same_version_snapshot(self):
        conn = self.client()
        await self.publish(seq=10, kind=K.DELTA)
        await self.sub(conn)
        self.assertIn((C, T), self.slot.broker_pending)
        await self.publish(seq=10)
        rows = self.drain(conn)
        self.assertEqual((rows[0].seq, rows[0].kind, rows[-1].status), (10, K.SNAPSHOT, 200))
        self.assertFalse(self.slot.broker_pending)

    async def test_zero_demand_after_fetch_and_waiter_unsubscribe(self):
        conn = self.client()
        await self.sub(conn, flags=F.FETCH_ONCE)
        await self.sub(conn, flags=F.UNSUBSCRIBE)
        self.assertFalse(self.slot.broker_pending)
        self.assertEqual(self.slot.ws.sent[-1].subscriber_count, 0)
        await self.sub(conn, flags=F.FETCH_ONCE)
        await self.publish()
        self.assertEqual(self.drain(conn)[-1].status, 200)
        self.assertEqual(self.slot.ws.sent[-1].subscriber_count, 0)

    async def test_rotation_on_another_topic_resets_all_channel_cursors(self):
        conn = self.client()
        await self.publish(seq=99)
        await self.sub(conn)
        self.drain(conn)
        await self.publish(seq=1, epoch=2, topic=b'u' * 16)
        self.assertEqual(conn.broker_subscriptions[(C, T)], 0)
        await self.publish(seq=1, epoch=2)
        self.assertEqual(self.drain(conn)[0].seq, 1)

    async def test_client_removal_cancels_flights_and_legacy_is_forbidden(self):
        conn = self.client()
        await self.sub(conn)
        await self.server._broker_remove_client(self.slot, conn)
        self.assertFalse(self.slot.broker_pending)
        self.assertFalse(self.slot.broker_demands)
        self.slot.broker_enabled = False
        await self.sub(conn)
        self.assertEqual(self.drain(conn)[-1].status, 403)

    async def test_health_is_ciphertext_only(self):
        await self.publish(payload=b'opaque')
        response = self.server._http_request(None, SimpleNamespace(path='/healthz'))
        health = json.loads(response.body)
        self.assertTrue(health['broker_v1'])
        self.assertEqual((health['broker_cached_bytes'], health['broker_topics']), (6, 1))
        self.assertNotIn('opaque', response.body.decode())

    async def test_timeout_status_is_503(self):
        conn = self.client()
        with patch('tatai.remote.relay_server.BROKER_MISS_TIMEOUT', 0.001):
            await self.sub(conn, flags=F.FETCH_ONCE)
            _, raw = await asyncio.wait_for(conn.queue.get(), 1)
        self.assertEqual(envelope.parse_envelope(raw).status, 503)


class BrokerLiveRelayTest(unittest.IsolatedAsyncioTestCase):
    async def test_real_socket_capability_grant_cached_read_and_old_agent(self):
        from websockets.asyncio.client import connect
        server = RelayServer(listen_port=0, relay_hosts=('localhost',))
        await server.start()
        self.addAsyncCleanup(server.stop)
        base = 'ws://127.0.0.1:%d/v1/' % server.bound_port
        identity = Identity.generate()
        async with connect(base + 'agent', additional_headers={'X-Tower-Broker': '1'}) as agent:
            challenge = envelope.parse_envelope(await agent.recv())
            await agent.send(envelope.sign_relay_auth(identity, 'localhost', challenge.nonce))
            ready = envelope.parse_envelope(await agent.recv())
            cap = envelope.parse_envelope(await agent.recv())
            self.assertEqual(cap.type, E.BROKER_CAP)
            self.assertEqual(cap.max_object_bytes, MAX_BROKER_OBJECT_BYTES)
            await agent.send(envelope.encode_broker_pub(C, T, 1, 1, 1, 0, 1, b'opaque'))
            async with connect(base + 'client') as client:
                await client.send(envelope.encode_client_open(ready.agent_id))
                opened = envelope.parse_envelope(await agent.recv())
                self.assertEqual(opened.type, E.CONN_OPEN)
                self.assertEqual(envelope.parse_envelope(await client.recv()).type, E.CLIENT_OPENED)
                await client.send(envelope.encode_client_broker_sub(C, T, 0, F.FETCH_ONCE))
                self.assertEqual(envelope.parse_envelope(await client.recv()).status, 403)
                await agent.send(envelope.encode_conn(E.CONN_READY, opened.conn_id))
                await agent.send(envelope.encode_broker_grant(opened.conn_id, C))
                # PING/PONG through the same websocket is an ordering barrier for the grant.
                await agent.send(envelope.encode_ping(E.PING, bytes(8)))
                self.assertEqual(envelope.parse_envelope(await agent.recv()).type, E.PONG)
                await client.send(envelope.encode_client_broker_sub(C, T, 0, F.FETCH_ONCE))
                data = envelope.parse_envelope(await client.recv())
                sync = envelope.parse_envelope(await client.recv())
                self.assertEqual((data.payload, sync.status), (b'opaque', 200))
                self.assertEqual(server.broker_store.cached_bytes, 6)
        # A fresh old agent gets AGENT_READY only, and PING remains the next reply (no CAP).
        old_identity = Identity.generate()
        async with connect(base + 'agent') as agent:
            challenge = envelope.parse_envelope(await agent.recv())
            await agent.send(envelope.sign_relay_auth(old_identity, 'localhost', challenge.nonce))
            self.assertEqual(envelope.parse_envelope(await agent.recv()).type, E.AGENT_READY)
            await agent.send(envelope.encode_ping(E.PING, bytes(8)))
            self.assertEqual(envelope.parse_envelope(await agent.recv()).type, E.PONG)


class RelayDependencyTest(unittest.TestCase):
    def test_relay_import_does_not_load_cryptography(self):
        code = "import sys; import tatai.remote.relay_server; assert not any(n == 'cryptography' or n.startswith('cryptography.') for n in sys.modules)"
        subprocess.run([sys.executable, '-B', '-c', code], check=True)


if __name__ == '__main__':
    unittest.main()
