"""Relay protocol v1 core (tatai/remote): vectors, pairing, handshake, records, multiplexing, and JS interop.

Skipped as a whole when the optional dependency `cryptography` is missing (system python3);
run with the repository virtualenv: .venv/bin/python -m unittest tests.test_relay_protocol
"""
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tatai.remote import crypto_available  # noqa: E402
from tatai.remote.constants import SUPPORTED_VERSIONS  # noqa: E402
from tatai.remote.routes import check_request, check_share_request  # noqa: E402

CRYPTO = crypto_available()
requires_crypto = unittest.skipUnless(CRYPTO, 'cryptography 未安装：跳过中继协议测试（用 .venv/bin/python 运行）')

if CRYPTO:
    from tatai.remote import crypto, envelope, handshake as handshake_module, mux, pairing as pairing_module
    from tatai.remote import session as session_module
    from tatai.remote.agent import (AgentConnector, ConnectionEnded, DeviceRecord, LinkFailed, MemoryDeviceRegistry,
                                    PairingCompleted, PairingConfirmationEnded, PairingConfirmationRequested,
                                    RelayReady, RemoteRequest, RemoteStreamCancelled, SessionOpened)
    from tatai.remote.constants import (CONNECTION_WINDOW, EnvelopeType, ErrorCode, InnerType, MAX_DATA_CHUNK,
                                        MAX_ENVELOPE_SIZE, MAX_INNER_MESSAGE_SIZE, MAX_REQUEST_BODY, MuxType,
                                        STREAM_WINDOW)
    from tatai.remote.errors import RelayProtocolError
    from tatai.remote.handshake import AgentHandshake, DeviceHandshake
    from tatai.remote.keys import Identity, SystemRandomness
    from tatai.remote.messages import parse_alert
    from tatai.remote.pairing import DevicePairing, PairingLink, parse_pairing_link
    from tatai.remote.schedule import (agent_id_for, device_id_for, DirectionKeys, format_verification_code, nonce_for,
                                       TrafficKeys, verification_code)
    from tatai.remote.session import (Accepted, DataReceived, RecordLayer, ResponseReceived, SecureSession,
                                      SessionClosed, StreamCancelled)
    from tatai.remote.testvectors import build_vectors, frame_fields

VECTORS = ROOT / 'tests' / 'vectors' / 'relay_v1.json'
HOST = 'relay.example.cn'
ORIGIN = 'https://relay.example.cn'
SID = '01a13323-1f19-7ec2-af68-1fe2ce0cd6ae'
T0 = 1000.0


class MediaProtocolConstantsTest(unittest.TestCase):
    def test_media_limits_preserve_version_and_header_contract(self):
        from tatai.remote import constants as c
        self.assertEqual(c.MAX_REQUEST_BODY, 64 * 1024 * 1024)
        self.assertEqual(c.MAX_RESPONSE_BODY, 64 * 1024 * 1024)
        self.assertEqual(c.SUPPORTED_VERSIONS, (3, 2, 1))
        self.assertEqual(c.REQUEST_HEADERS_V1, ('accept', 'content-type', 'last-event-id'))
        self.assertEqual(c.REQUEST_HEADERS_V2, c.REQUEST_HEADERS_V1 + ('accept-encoding', 'if-none-match'))
        self.assertEqual(c.RESPONSE_HEADERS_V1, ('cache-control', 'content-length', 'content-type', 'retry-after'))
        self.assertEqual(c.RESPONSE_HEADERS_V2, c.RESPONSE_HEADERS_V1 + ('content-encoding', 'etag'))


class FakeRelay:
    """Forwards bytes between in-process device objects and an AgentConnector, like the real relay would."""

    def __init__(self, connector, now=T0):
        self.connector = connector
        self.next_conn = 1
        connector.link_opened()
        nonce = bytes(range(32))
        connector.receive(envelope.encode_challenge(nonce), now)
        auth = envelope.parse_envelope(connector.data_to_send()[0])
        agent_id = envelope.verify_relay_auth(HOST, nonce, auth.agent_public, auth.signature)
        self.ready_events = connector.receive(envelope.encode_agent_ready(agent_id, 8, 5, MAX_ENVELOPE_SIZE, 0), now)

    def open(self, now=T0):
        conn_id = self.next_conn
        self.next_conn += 1
        self.connector.receive(envelope.encode_conn(EnvelopeType.CONN_OPEN, conn_id), now)
        return conn_id

    def drain(self):
        """Return ({conn_id: [inner payloads]}, [control envelopes]) the agent wants delivered."""
        data, control = {}, []
        for raw in self.connector.data_to_send():
            message = envelope.parse_envelope(raw)
            if message.type == EnvelopeType.DATA:
                data.setdefault(message.conn_id, []).append(message.payload)
            else:
                control.append(message)
        return data, control

    def send(self, conn_id, payload, now=T0):
        events = self.connector.receive(envelope.encode_data(conn_id, payload), now)
        data, control = self.drain()
        return events, data.get(conn_id, []), control


def make_connector(**kwargs):
    return AgentConnector(Identity.generate(), MemoryDeviceRegistry(), HOST, 'MacBook Pro', **kwargs)


def start_pairing(relay, link, now=T0, name='测试手机'):
    """Run a device up to PAIR_AUTH; returns (flow, device identity, conn_id, agent events, replies, control)."""
    device = Identity.generate()
    flow = DevicePairing(link, device, name, SystemRandomness())
    conn_id = relay.open(now)
    _, replies, _ = relay.send(conn_id, flow.start(), now)
    events, replies, control = relay.send(conn_id, flow.receive_reply(replies[0]), now)
    return flow, device, conn_id, events, replies, control


def requested(events):
    found = [event for event in events if isinstance(event, PairingConfirmationRequested)]
    assert len(found) == 1, events
    return found[0]


def pair(relay, now=T0, name='测试手机', link=None):
    """Pair a fresh device, confirming on the computer when asked; returns (device identity, agent key, conn_id)."""
    connector = relay.connector
    if link is None:
        link = parse_pairing_link(connector.create_pairing(now).url(ORIGIN))
    flow, device, conn_id, events, replies, _ = start_pairing(relay, link, now, name)
    if replies[0][1] == InnerType.PAIR_WAIT:
        flow.receive_wait(replies[0])
        assert connector.confirm_pairing(requested(events).attempt_id, now)
        replies = relay.drain()[0][conn_id]
    result = flow.receive_done(replies[0])
    assert result.status == ErrorCode.OK
    return device, result.agent_public, conn_id


def connect(relay, device, agent_public, now=T0, conn_id=None, versions=SUPPORTED_VERSIONS):
    """Handshake; returns (conn_id, device session, events from the agent)."""
    conn_id = conn_id or relay.open(now)
    flow = DeviceHandshake(agent_id_for(agent_public), agent_public, device, SystemRandomness(), versions=versions)
    _, replies, _ = relay.send(conn_id, flow.start(), now)
    events, replies, control = relay.send(conn_id, flow.receive_reply(replies[0]), now)
    session = SecureSession('device', flow.result.keys, flow.result.version, now)
    session.handshake_events = events
    session.control = control
    for record in replies:
        session.accept_events = session.receive(record, now)
    return conn_id, session


def pump(relay, conn_id, session, now=T0):
    """Deliver the device's queued records to the agent; return the agent events."""
    events = []
    for record in session.data_to_send():
        events += relay.connector.receive(envelope.encode_data(conn_id, record), now)
    return events


def deliver_to_device(relay, conn_id, session, now=T0):
    data, control = relay.drain()
    events = []
    for record in data.get(conn_id, []):
        events += session.receive(record, now)
    return events, control


def session_pair(now=T0, **options):
    """A directly connected agent/device session pair (no connector), already accepted."""
    agent_key, device_key = Identity.generate(), Identity.generate()
    agent_hs = AgentHandshake(agent_key, SystemRandomness())
    device_hs = DeviceHandshake(agent_id_for(agent_key.public_raw), agent_key.public_raw, device_key,
                                SystemRandomness())
    reply = agent_hs.receive_hello(device_hs.start())
    result = agent_hs.receive_auth(device_hs.receive_reply(reply))
    agent = SecureSession('agent', result.keys, result.version, now, **options)
    device = SecureSession('device', device_hs.result.keys, device_hs.result.version, now, **options)
    agent.accept('MacBook Pro', now * 1000)
    for record in agent.data_to_send():
        device.receive(record, now)
    return agent, device


def transfer(sender, receiver, now=T0):
    events = []
    for record in sender.data_to_send():
        events += receiver.receive(record, now)
    return events


def alert_code(payload):
    assert payload[1] == InnerType.ALERT
    return parse_alert(payload)


@requires_crypto
class VectorTest(unittest.TestCase):
    """The committed vectors are reproduced byte for byte and verify independently of the generator."""

    @classmethod
    def setUpClass(cls):
        cls.vectors = json.loads(VECTORS.read_text(encoding='utf-8'))

    def test_vectors_regenerate_byte_for_byte(self):
        self.assertEqual(build_vectors(), self.vectors)

    def test_identifiers_and_link(self):
        v = self.vectors
        agent_public = bytes.fromhex(v['keys']['agent_identity']['public'])
        self.assertEqual(agent_id_for(agent_public).hex(), v['ids']['agent_id'])
        link = parse_pairing_link(v['ids']['pairing_url'])
        self.assertEqual(link.agent_id.hex(), v['ids']['agent_id'])
        self.assertEqual(link.secret.hex(), v['inputs']['pairing_secret'])
        self.assertFalse(v['ids']['pairing_url'].split('#')[0].endswith(v['inputs']['pairing_secret']))

    def test_recorded_signatures_verify(self):
        v = self.vectors
        agent_public = bytes.fromhex(v['keys']['agent_identity']['public'])
        device_public = bytes.fromhex(v['keys']['device_identity']['public'])
        for phase, prefix in (('pairing', 'pair'), ('handshake', 'hs')):
            data = v[phase]
            self.assertTrue(crypto.ecdsa_verify(agent_public, bytes.fromhex(data['agent_signature']),
                                                b'tatai-relay-v1 ' + prefix.encode() + b' agent-sig\x00'
                                                + bytes.fromhex(data['th_agent_sig'])))
            self.assertTrue(crypto.ecdsa_verify(device_public, bytes.fromhex(data['device_signature']),
                                                b'tatai-relay-v1 ' + prefix.encode() + b' device-sig\x00'
                                                + bytes.fromhex(data['th_device_sig'])))
        auth = envelope.parse_envelope(bytes.fromhex(next(e for e in v['envelopes'] if e['type'] == 'AGENT_AUTH')['encoded']))
        self.assertEqual(envelope.verify_relay_auth(v['inputs']['relay_host'], bytes.fromhex(v['inputs']['relay_nonce']),
                                                    auth.agent_public, auth.signature).hex(), v['ids']['agent_id'])

    def test_records_open_with_vector_traffic_keys(self):
        traffic = self.vectors['handshake']['traffic']
        keys = TrafficKeys(DirectionKeys(bytes.fromhex(traffic['a2d_key']), bytes.fromhex(traffic['a2d_iv'])),
                           DirectionKeys(bytes.fromhex(traffic['d2a_key']), bytes.fromhex(traffic['d2a_iv'])))
        device_side, agent_side = RecordLayer('device', keys, 1), RecordLayer('agent', keys, 1)
        for entry in self.vectors['records']:
            layer = device_side if entry['direction'] == 'a2d' else agent_side
            plaintext = layer.open(bytes.fromhex(entry['record']))
            self.assertEqual(plaintext.hex(), entry['plaintext'])
            self.assertEqual(frame_fields(plaintext), entry['frame'])

    def test_frames_and_envelopes_reencode(self):
        for entry in self.vectors['frames']:
            self.assertEqual(frame_fields(bytes.fromhex(entry['encoded'])), entry['frame'])
        for entry in self.vectors['envelopes']:
            raw = bytes.fromhex(entry['encoded'])
            self.assertEqual(envelope.parse_envelope(raw).type, getattr(EnvelopeType, entry['type']))


@requires_crypto
class PairingTest(unittest.TestCase):
    def setUp(self):
        self.relay = FakeRelay(make_connector())

    def test_pairing_registers_device_and_burns_the_secret(self):
        connector = self.relay.connector
        offer = connector.create_pairing(T0)
        url = offer.url(ORIGIN)
        self.assertTrue(url.startswith(ORIGIN + '/pair#v=1&a='))
        link = parse_pairing_link(url)
        device, agent_public, _ = pair(self.relay, link=link)
        self.assertEqual(agent_public, connector.identity.public_raw)
        self.assertEqual(connector.registry.count(), 1)
        self.assertEqual(connector.registry.list()[0].name, '测试手机')
        # Single use: a second device scanning the same QR code is refused.
        flow = DevicePairing(link, Identity.generate(), '另一台', SystemRandomness())
        _, replies, control = self.relay.send(self.relay.open(), flow.start())
        self.assertEqual(alert_code(replies[0]), ErrorCode.PAIRING_INVALID)
        self.assertEqual(control[0].type, EnvelopeType.CONN_CLOSE)

    def test_wrong_pairing_secret_is_refused(self):
        link = parse_pairing_link(self.relay.connector.create_pairing(T0).url(ORIGIN))
        wrong = PairingLink(1, link.agent_id, bytes(16))
        flow = DevicePairing(wrong, Identity.generate(), '手机', SystemRandomness())
        _, replies, _ = self.relay.send(self.relay.open(), flow.start())
        self.assertEqual(alert_code(replies[0]), ErrorCode.PAIRING_INVALID)
        pair(self.relay, link=link)   # the genuine holder can still pair

    def test_attacker_who_sees_pairing_id_cannot_pair(self):
        """The relay sees pairing_id; without the secret it can neither read the reply nor finish."""
        offer = self.relay.connector.create_pairing(T0)
        guess = DevicePairing(PairingLink(1, offer.agent_id, b'\x01' * 16), Identity.generate(), '攻击者',
                              SystemRandomness())
        hello = bytearray(guess.start())
        pairing_id_offset = 3 + hello[2] + 32   # header, version list, agent_id, then pairing_id
        hello[pairing_id_offset:pairing_id_offset + 16] = offer.pairing_id
        conn_id = self.relay.open()
        _, replies, _ = self.relay.send(conn_id, bytes(hello))
        self.assertEqual(replies[0][1], InnerType.PAIR_REPLY)
        with self.assertRaises(RelayProtocolError) as caught:
            guess.receive_reply(replies[0])
        self.assertEqual(caught.exception.code, ErrorCode.PAIRING_FAILED)
        _, replies, _ = self.relay.send(conn_id, bytes([replies[0][0], InnerType.PAIR_AUTH]) + b'\x00' * 200)
        self.assertEqual(alert_code(replies[0]), ErrorCode.PAIRING_FAILED)
        self.assertEqual(offer.failures, 1)

    def test_repeated_failures_invalidate_the_offer(self):
        offer = self.relay.connector.create_pairing(T0)
        link = parse_pairing_link(offer.url(ORIGIN))
        for _ in range(3):
            flow = DevicePairing(link, Identity.generate(), '手机', SystemRandomness())
            conn_id = self.relay.open()
            self.relay.send(conn_id, flow.start())
            self.relay.send(conn_id, bytes([1, InnerType.PAIR_AUTH]) + b'\x00' * 200)
        flow = DevicePairing(link, Identity.generate(), '手机', SystemRandomness())
        _, replies, _ = self.relay.send(self.relay.open(), flow.start())
        self.assertEqual(alert_code(replies[0]), ErrorCode.PAIRING_INVALID)

    def test_abandoned_attempts_free_their_slots(self):
        """Attempts that end any way (relay drop, timeout) must not use up the offer's concurrency slots."""
        offer = self.relay.connector.create_pairing(T0)
        link = parse_pairing_link(offer.url(ORIGIN))
        for _ in range(4):
            conn_id = self.relay.open()
            self.relay.send(conn_id, DevicePairing(link, Identity.generate(), '手机', SystemRandomness()).start())
            self.relay.connector.receive(envelope.encode_conn(EnvelopeType.CONN_CLOSED, conn_id, ErrorCode.OK), T0)
        self.relay.send(self.relay.open(), DevicePairing(link, Identity.generate(), '手机', SystemRandomness()).start())
        self.relay.connector.tick(T0 + 25)
        self.relay.drain()
        self.assertEqual((offer.attempts, offer.failures), (0, 0))
        pair(self.relay, now=T0 + 30, link=link)

    def test_expired_offer_is_refused(self):
        link = parse_pairing_link(self.relay.connector.create_pairing(T0).url(ORIGIN))
        flow = DevicePairing(link, Identity.generate(), '手机', SystemRandomness())
        later = T0 + 600
        _, replies, _ = self.relay.send(self.relay.open(later), flow.start(), later)
        self.assertEqual(alert_code(replies[0]), ErrorCode.PAIRING_INVALID)

    def test_offer_expiring_mid_pairing_is_refused(self):
        link = parse_pairing_link(self.relay.connector.create_pairing(T0).url(ORIGIN))
        flow = DevicePairing(link, Identity.generate(), '手机', SystemRandomness())
        conn_id = self.relay.open(T0 + 590)
        _, replies, _ = self.relay.send(conn_id, flow.start(), T0 + 590)
        _, replies, _ = self.relay.send(conn_id, flow.receive_reply(replies[0]), T0 + 601)
        # The device already proved the secret, so the refusal is an encrypted, authenticated PAIR_DONE.
        self.assertEqual(flow.receive_done(replies[0]).status, ErrorCode.PAIRING_INVALID)
        self.assertEqual(self.relay.connector.registry.count(), 0)

    def test_new_offer_replaces_the_old_one(self):
        old = parse_pairing_link(self.relay.connector.create_pairing(T0).url(ORIGIN))
        self.relay.connector.create_pairing(T0)
        flow = DevicePairing(old, Identity.generate(), '手机', SystemRandomness())
        _, replies, _ = self.relay.send(self.relay.open(), flow.start())
        self.assertEqual(alert_code(replies[0]), ErrorCode.PAIRING_INVALID)

    def test_device_limit(self):
        relay = FakeRelay(make_connector(max_devices=1))
        pair(relay)
        link = parse_pairing_link(relay.connector.create_pairing(T0).url(ORIGIN))
        flow = DevicePairing(link, Identity.generate(), '第二台', SystemRandomness())
        _, replies, _ = relay.send(relay.open(), flow.start())
        self.assertEqual(alert_code(replies[0]), ErrorCode.DEVICE_LIMIT)

    def test_device_rejects_a_key_that_does_not_match_the_qr_code(self):
        """A substituted agent key (e.g. a relay that learned the secret) fails the agent_id check."""
        victim = self.relay.connector
        offer = victim.create_pairing(T0)
        link = parse_pairing_link(offer.url(ORIGIN))
        impostor = Identity.generate()
        flow = DevicePairing(link, Identity.generate(), '手机', SystemRandomness())
        hello = flow.start()
        attacker = pairing_module.AgentPairing(impostor, offer, SystemRandomness())
        with patch.object(pairing_module, 'agent_id_for', return_value=offer.agent_id):
            reply = attacker.receive_hello(hello)
        with self.assertRaises(RelayProtocolError) as caught:
            flow.receive_reply(reply)
        self.assertEqual(caught.exception.code, ErrorCode.PAIRING_FAILED)

    def test_pairing_link_parsing_is_strict(self):
        good = self.relay.connector.create_pairing(T0).fragment()
        self.assertEqual(parse_pairing_link('https://x/pair#' + good + '&future=1').version, 1)
        for bad in ('v=1&a=AAAA&s=BBBB', good + '&v=1', good.replace('v=1', 'v=x'), 'a=b',
                    good[:-1] + ('A' if good[-1] != 'A' else 'B') + '=='):
            with self.assertRaises(ValueError):
                parse_pairing_link(bad)
        with self.assertRaises(RelayProtocolError):
            DevicePairing(PairingLink(2, bytes(32), bytes(16)), Identity.generate(), '手机', SystemRandomness())
        with self.assertRaises(ValueError):
            DevicePairing(PairingLink(1, bytes(32), bytes(16)), Identity.generate(), 'bad\nname', SystemRandomness())


@requires_crypto
class ConfirmationTest(unittest.TestCase):
    """Pairing completes only after the user confirms on the computer, comparing a 6-digit code."""

    def setUp(self):
        self.relay = FakeRelay(make_connector())
        self.connector = self.relay.connector
        self.offer = self.connector.create_pairing(T0)
        self.link = parse_pairing_link(self.offer.url(ORIGIN))

    def wait_for_user(self, now=T0, name='张三的 iPhone'):
        flow, device, conn_id, events, replies, control = start_pairing(self.relay, self.link, now, name)
        self.assertEqual([r[1] for r in replies], [InnerType.PAIR_WAIT])
        self.assertEqual(flow.receive_wait(replies[0]), 120)
        request = requested(events)
        return flow, device, conn_id, request, control

    def done_status(self, flow, conn_id):
        data, control = self.relay.drain()
        return flow.receive_done(data[conn_id][0]).status, [(m.type, m.code) for m in control]

    def test_confirmation_is_required_and_codes_match(self):
        flow, device, conn_id, request, control = self.wait_for_user()
        self.assertEqual((request.device_name, request.device_id), ('张三的 iPhone', device_id_for(device.public_raw)))
        self.assertEqual(request.verification_code, flow.verification_code)
        self.assertRegex(request.display_code, r'^\d{3} \d{3}$')
        self.assertEqual(request.expires_at, T0 + 120)
        self.assertEqual([(m.type, m.conn_id) for m in control], [(EnvelopeType.CONN_READY, conn_id)])
        self.assertEqual(self.connector.registry.count(), 0)   # nothing is registered before the user decides
        self.assertFalse(self.offer.consumed)
        self.assertEqual([p.attempt_id for p in self.connector.pending_pairings()], [request.attempt_id])
        self.assertTrue(self.connector.confirm_pairing(request.attempt_id, T0 + 5))
        events = self.connector.tick(T0 + 5)
        self.assertEqual([type(e) for e in events], [PairingCompleted])
        self.assertEqual(self.done_status(flow, conn_id), (ErrorCode.OK, []))
        self.assertEqual(self.connector.registry.count(), 1)
        self.assertEqual(self.connector.pending_pairings(), [])
        self.assertFalse(self.connector.confirm_pairing(request.attempt_id, T0 + 6))
        # The QR code is spent.
        late = DevicePairing(self.link, Identity.generate(), '后来者', SystemRandomness())
        _, replies, _ = self.relay.send(self.relay.open(), late.start())
        self.assertEqual(alert_code(replies[0]), ErrorCode.PAIRING_INVALID)
        # The same connection goes on to a handshake; CONN_READY is not sent a second time.
        _, session = connect(self.relay, device, self.connector.identity.public_raw, conn_id=conn_id)
        self.assertIsInstance(session.accept_events[0], Accepted)
        self.assertEqual(session.control, [])

    def test_rejection(self):
        flow, _, conn_id, request, _ = self.wait_for_user()
        self.assertTrue(self.connector.reject_pairing(request.attempt_id))
        self.assertEqual(self.done_status(flow, conn_id),
                         (ErrorCode.PAIRING_REJECTED, [(EnvelopeType.CONN_CLOSE, ErrorCode.PAIRING_REJECTED)]))
        ended = [e for e in self.connector.tick(T0) if isinstance(e, PairingConfirmationEnded)]
        self.assertEqual([(e.attempt_id, e.code) for e in ended], [(request.attempt_id, ErrorCode.PAIRING_REJECTED)])
        self.assertEqual((self.connector.registry.count(), self.offer.failures), (0, 1))
        pair(self.relay, link=self.link)   # the genuine phone can still use the same QR code

    def test_unconfirmed_request_times_out(self):
        flow, _, conn_id, request, _ = self.wait_for_user()
        self.assertEqual([e for e in self.connector.tick(T0 + 119) if isinstance(e, PairingConfirmationEnded)], [])
        ended = [e for e in self.connector.tick(T0 + 120) if isinstance(e, PairingConfirmationEnded)]
        self.assertEqual([e.code for e in ended], [ErrorCode.PAIRING_UNCONFIRMED])
        self.assertEqual(self.done_status(flow, conn_id),
                         (ErrorCode.PAIRING_UNCONFIRMED, [(EnvelopeType.CONN_CLOSE, ErrorCode.PAIRING_UNCONFIRMED)]))
        self.assertEqual((self.offer.failures, self.offer.attempts), (0, 0))
        relay = FakeRelay(make_connector(confirmation_timeout=30))
        offer = relay.connector.create_pairing(T0)
        flow, _, conn_id, events, replies, _ = start_pairing(relay, parse_pairing_link(offer.url(ORIGIN)))
        self.assertEqual(flow.receive_wait(replies[0]), 30)
        self.assertEqual(requested(events).expires_at, T0 + 30)
        for bad in (0, 3601):
            with self.assertRaises(ValueError):
                make_connector(confirmation_timeout=bad)

    def test_offer_expiring_while_waiting(self):
        """The 10-minute QR validity bounds new attempts; one already awaiting the user keeps its own deadline."""
        flow, _, conn_id, request, _ = self.wait_for_user(now=T0 + 590)
        self.assertEqual(request.expires_at, T0 + 710)
        self.connector.tick(T0 + 601)
        self.assertEqual(len(self.connector.pending_pairings()), 1)
        late = DevicePairing(self.link, Identity.generate(), '后来者', SystemRandomness())
        _, replies, _ = self.relay.send(self.relay.open(T0 + 650), late.start(), T0 + 650)
        self.assertEqual(alert_code(replies[0]), ErrorCode.PAIRING_INVALID)
        self.assertTrue(self.connector.confirm_pairing(request.attempt_id, T0 + 700))
        self.assertEqual(self.done_status(flow, conn_id)[0], ErrorCode.OK)

    def test_concurrent_attempts_confirming_one_supersedes_the_rest(self):
        first = self.wait_for_user(name='我的手机')
        second = self.wait_for_user(name='陌生设备')
        self.assertNotEqual(first[3].attempt_id, second[3].attempt_id)
        self.assertEqual([p.device_name for p in self.connector.pending_pairings()], ['我的手机', '陌生设备'])
        for flow, _, _, request, _ in (first, second):
            self.assertEqual(request.verification_code, flow.verification_code)
        self.assertTrue(self.connector.confirm_pairing(first[3].attempt_id, T0))
        events = self.connector.tick(T0)
        self.assertEqual([type(e) for e in events if not isinstance(e, ConnectionEnded)],
                         [PairingCompleted, PairingConfirmationEnded])
        self.assertEqual([e.code for e in events if isinstance(e, PairingConfirmationEnded)], [ErrorCode.PAIRING_SUPERSEDED])
        data, control = self.relay.drain()
        self.assertEqual(first[0].receive_done(data[first[2]][0]).status, ErrorCode.OK)
        self.assertEqual(second[0].receive_done(data[second[2]][0]).status, ErrorCode.PAIRING_SUPERSEDED)
        self.assertEqual([(m.conn_id, m.code) for m in control], [(second[2], ErrorCode.PAIRING_SUPERSEDED)])
        self.assertEqual(self.connector.registry.count(), 1)
        self.assertFalse(self.connector.confirm_pairing(second[3].attempt_id, T0))

    def test_new_qr_code_or_departing_device_ends_the_request(self):
        flow, _, conn_id, request, _ = self.wait_for_user()
        self.connector.create_pairing(T0 + 1)
        self.assertEqual(self.done_status(flow, conn_id)[0], ErrorCode.PAIRING_INVALID)
        self.assertEqual([e.code for e in self.connector.tick(T0 + 1) if isinstance(e, PairingConfirmationEnded)],
                         [ErrorCode.PAIRING_INVALID])
        self.offer = self.connector._offer
        self.link = parse_pairing_link(self.offer.url(ORIGIN))
        _, _, conn_id, request, _ = self.wait_for_user()
        events = self.connector.receive(envelope.encode_conn(EnvelopeType.CONN_CLOSED, conn_id, ErrorCode.OK), T0)
        self.assertEqual([type(e) for e in events], [PairingConfirmationEnded, ConnectionEnded])
        self.assertEqual((self.connector.pending_pairings(), self.offer.attempts), ([], 0))
        self.assertFalse(self.connector.confirm_pairing(request.attempt_id, T0))

    def test_device_limit_reached_while_waiting(self):
        flow, _, conn_id, request, _ = self.wait_for_user()
        for i in range(5):
            self.connector.registry.add(DeviceRecord(bytes([i]) * 32, b'', 'x', T0))
        self.assertFalse(self.connector.confirm_pairing(request.attempt_id, T0))
        self.assertEqual(self.done_status(flow, conn_id)[0], ErrorCode.DEVICE_LIMIT)

    def test_unexpected_message_while_waiting(self):
        flow, _, conn_id, request, _ = self.wait_for_user()
        _, replies, _ = self.relay.send(conn_id, bytes([1, InnerType.PAIR_AUTH]) + b'\x00' * 200)
        self.assertEqual(flow.receive_done(replies[0]).status, ErrorCode.UNEXPECTED_MESSAGE)
        self.assertEqual(self.offer.failures, 0)

    def test_confirmation_can_be_disabled_for_tests_and_headless_use(self):
        relay = FakeRelay(make_connector(require_confirmation=False))
        link = parse_pairing_link(relay.connector.create_pairing(T0).url(ORIGIN))
        flow, _, conn_id, events, replies, control = start_pairing(relay, link)
        self.assertEqual([r[1] for r in replies], [InnerType.PAIR_DONE])
        self.assertEqual(flow.receive_done(replies[0]).status, ErrorCode.OK)
        self.assertEqual([type(e) for e in events], [PairingCompleted])
        self.assertEqual((control, relay.connector.registry.count()), ([], 1))

    def test_verification_code_derivation(self):
        vectors = json.loads(VECTORS.read_text(encoding='utf-8'))['pairing']
        ikm = bytes.fromhex(vectors['ecdh_shared']) + bytes.fromhex(
            json.loads(VECTORS.read_text(encoding='utf-8'))['inputs']['pairing_secret'])
        th = bytes.fromhex(vectors['th_complete'])
        self.assertEqual(verification_code(ikm, th), vectors['verification_code']['code'])
        self.assertEqual(format_verification_code(vectors['verification_code']['code']),
                         vectors['verification_code']['display'])
        tampered = bytes([th[0] ^ 1]) + th[1:]
        other_secret = ikm[:32] + bytes(16)
        codes = {verification_code(ikm, th), verification_code(ikm, tampered), verification_code(other_secret, th)}
        self.assertEqual(len(codes), 3)   # a different transcript, or no pairing secret, gives a different code
        self.assertEqual([format_verification_code(c) for c in (0, 7, 42917, 999999)],
                         ['000 000', '000 007', '042 917', '999 999'])

    def test_agent_link_keepalive(self):
        relay = FakeRelay(make_connector())
        connector = relay.connector
        connector.tick(T0 + 29)
        self.assertEqual(connector.data_to_send(), [])
        connector.tick(T0 + 30)
        pings = [envelope.parse_envelope(m) for m in connector.data_to_send()]
        self.assertEqual([m.type for m in pings], [EnvelopeType.PING])
        connector.tick(T0 + 45)   # the ping counts as traffic from this tick on (ticks run every second in practice)
        self.assertEqual(connector.data_to_send(), [])
        connector.tick(T0 + 74)
        self.assertEqual(connector.data_to_send(), [])
        connector.tick(T0 + 75)
        self.assertEqual(len(connector.data_to_send()), 1)


@requires_crypto
class HandshakeTest(unittest.TestCase):
    def setUp(self):
        self.relay = FakeRelay(make_connector())
        self.device, self.agent_public, _ = pair(self.relay)

    def test_handshake_opens_a_session_bound_to_the_device(self):
        conn_id, session = connect(self.relay, self.device, self.agent_public)
        self.assertEqual(session.version, 3)
        opened = [e for e in session.handshake_events if isinstance(e, SessionOpened)]
        self.assertEqual(len(opened), 1)
        self.assertEqual(opened[0].device_id, crypto.sha256(b'tatai-relay-v1 device-id\x00' + self.device.public_raw))
        self.assertEqual([m.type for m in session.control], [EnvelopeType.CONN_READY])
        self.assertIsInstance(session.accept_events[0], Accepted)
        self.assertEqual(session.accept_events[0].agent_name, 'MacBook Pro')
        self.assertEqual(self.relay.connector.device_of(conn_id), opened[0].device_id)

    def test_explicit_v2_and_v1_still_negotiate(self):
        for offered, expected in (((2, 1), 2), ((1,), 1)):
            with self.subTest(version=expected):
                _, session = connect(self.relay, self.device, self.agent_public, versions=offered)
                self.assertEqual(session.version, expected)
                self.assertIsInstance(session.accept_events[0], Accepted)

    def test_unknown_device_gets_an_authenticated_rejection(self):
        conn_id, session = connect(self.relay, Identity.generate(), self.agent_public)
        self.assertEqual(session.accept_events[0].code, ErrorCode.DEVICE_NOT_RECOGNIZED)
        self.assertTrue(session.accept_events[0].by_peer)
        self.assertEqual([(m.type, m.code) for m in session.control],
                         [(EnvelopeType.CONN_CLOSE, ErrorCode.DEVICE_NOT_RECOGNIZED)])

    def test_revocation_disconnects_at_once_and_blocks_new_handshakes(self):
        conn_id, session = connect(self.relay, self.device, self.agent_public)
        device_id = self.relay.connector.device_of(conn_id)
        self.assertTrue(self.relay.connector.revoke_device(device_id))
        events, control = deliver_to_device(self.relay, conn_id, session)
        self.assertEqual([(type(e), e.code, e.by_peer) for e in events], [(SessionClosed, ErrorCode.REVOKED, True)])
        self.assertEqual([(m.type, m.conn_id, m.code) for m in control],
                         [(EnvelopeType.CONN_CLOSE, conn_id, ErrorCode.REVOKED)])
        _, again = connect(self.relay, self.device, self.agent_public)
        self.assertEqual(again.accept_events[0].code, ErrorCode.DEVICE_NOT_RECOGNIZED)

    def _hello_flow(self, versions=(1,)):
        return DeviceHandshake(agent_id_for(self.agent_public), self.agent_public, self.device, SystemRandomness(),
                               versions)

    def test_tampered_hello_breaks_the_transcript(self):
        flow = self._hello_flow()
        hello = bytearray(flow.start())
        hello[-1] ^= 1   # the relay changes the device nonce
        _, replies, _ = self.relay.send(self.relay.open(), bytes(hello))
        with self.assertRaises(RelayProtocolError) as caught:
            flow.receive_reply(replies[0])
        self.assertEqual(caught.exception.code, ErrorCode.HANDSHAKE_FAILED)

    def test_tampered_reply_prefix_breaks_the_transcript(self):
        flow = self._hello_flow()
        _, replies, _ = self.relay.send(self.relay.open(), flow.start())
        reply = bytearray(replies[0])
        reply[3 + reply[2] + 65] ^= 1   # first byte of the agent nonce after the version list and key
        with self.assertRaises(RelayProtocolError) as caught:
            flow.receive_reply(bytes(reply))
        self.assertEqual(caught.exception.code, ErrorCode.HANDSHAKE_FAILED)

    def test_tampered_auth_is_rejected_by_the_agent(self):
        flow = self._hello_flow()
        conn_id = self.relay.open()
        _, replies, _ = self.relay.send(conn_id, flow.start())
        auth = bytearray(flow.receive_reply(replies[0]))
        auth[10] ^= 1
        _, replies, control = self.relay.send(conn_id, bytes(auth))
        self.assertEqual(alert_code(replies[0]), ErrorCode.HANDSHAKE_FAILED)
        self.assertEqual(control[0].code, ErrorCode.HANDSHAKE_FAILED)

    def test_stripping_an_offered_version_is_detected(self):
        """Downgrade: the relay removes the device's preferred version from HELLO."""
        flow = self._hello_flow(versions=(4, 1))
        hello = flow.start()
        self.assertEqual(hello[2:5], bytes([2, 4, 1]))
        stripped = hello[:2] + bytes([1, 1]) + hello[5:]
        _, replies, _ = self.relay.send(self.relay.open(), stripped)
        self.assertEqual(replies[0][0], 1)
        with self.assertRaises(RelayProtocolError) as caught:
            flow.receive_reply(replies[0])
        self.assertEqual(caught.exception.code, ErrorCode.HANDSHAKE_FAILED)

    def test_agent_must_choose_the_highest_common_version(self):
        flow = self._hello_flow(versions=(3, 1))
        agent = AgentHandshake(self.relay.connector.identity, SystemRandomness(), versions=(3, 1))
        with patch.object(handshake_module, 'select_version', lambda offered, supported: 1):
            reply = agent.receive_hello(flow.start())
        with self.assertRaises(RelayProtocolError) as caught:
            flow.receive_reply(reply)
        self.assertEqual(caught.exception.code, ErrorCode.UNSUPPORTED_VERSION)

    def test_no_common_version(self):
        flow = self._hello_flow(versions=(99,))
        _, replies, _ = self.relay.send(self.relay.open(), flow.start())
        self.assertEqual(alert_code(replies[0]), ErrorCode.UNSUPPORTED_VERSION)

    def test_headers_follow_the_negotiated_version(self):
        request = (('accept-encoding', 'gzip'), ('if-none-match', '"tag"'))
        response = (('content-encoding', 'gzip'), ('etag', '"tag"'))
        conn_id, session = connect(self.relay, self.device, self.agent_public)
        stream_id = session.open_request('GET', '/api/sessions', request)
        event, = pump(self.relay, conn_id, session)
        self.assertIsInstance(event, RemoteRequest)
        self.assertEqual((event.version, event.headers), (3, request))
        self.relay.connector.respond(conn_id, stream_id, 200, response, end_stream=True)
        events, _ = deliver_to_device(self.relay, conn_id, session)
        self.assertEqual(events[0].headers, response)

        conn_id, old_session = connect(self.relay, self.device, self.agent_public, versions=(1,))
        self.assertEqual(old_session.version, 1)
        with self.assertRaises(ValueError):
            old_session.open_request('GET', '/api/sessions', request)
        stream_id = old_session.open_request('GET', '/api/sessions')
        event, = pump(self.relay, conn_id, old_session)
        self.assertEqual((event.version, event.headers), (1, ()))
        with self.assertRaises(ValueError):
            self.relay.connector.respond(conn_id, stream_id, 200, response, end_stream=True)

        for frame in (mux.encode_request(1, 'GET', '/api/sessions', request, 0, version=2),
                      mux.encode_response(1, 200, response, True, version=2)):
            with self.assertRaises(RelayProtocolError):
                mux.parse_frame(frame)

    def test_hello_for_another_agent(self):
        other = Identity.generate()
        flow = DeviceHandshake(agent_id_for(other.public_raw), other.public_raw, self.device, SystemRandomness())
        _, replies, _ = self.relay.send(self.relay.open(), flow.start())
        self.assertEqual(alert_code(replies[0]), ErrorCode.HANDSHAKE_FAILED)

    def test_invalid_ephemeral_point(self):
        flow = self._hello_flow()
        hello = bytearray(flow.start())
        hello[4 + 32 + 64] ^= 1   # last byte of the device ephemeral key: off the curve
        _, replies, _ = self.relay.send(self.relay.open(), bytes(hello))
        self.assertEqual(alert_code(replies[0]), ErrorCode.BAD_KEY)
        with self.assertRaises(RelayProtocolError) as caught:
            crypto.parse_public_key(b'\x02' + self.agent_public[1:33])
        self.assertEqual(caught.exception.code, ErrorCode.BAD_KEY)

    def test_messages_out_of_order(self):
        _, replies, _ = self.relay.send(self.relay.open(), bytes([1, InnerType.AUTH]) + b'\x00' * 177)
        self.assertEqual(alert_code(replies[0]), ErrorCode.UNEXPECTED_MESSAGE)
        conn_id, session = connect(self.relay, self.device, self.agent_public)
        _, replies, control = self.relay.send(conn_id, self._hello_flow().start())
        self.assertEqual(replies[0][1], InnerType.RECORD)   # inside a session the refusal is an encrypted CLOSE
        self.assertEqual(session.receive(replies[0], T0)[0].code, ErrorCode.UNEXPECTED_MESSAGE)
        self.assertEqual((control[0].type, control[0].code), (EnvelopeType.CONN_CLOSE, ErrorCode.UNEXPECTED_MESSAGE))

    def test_oversized_inner_message(self):
        _, replies, _ = self.relay.send(self.relay.open(), bytes([1, InnerType.HELLO]) + b'\x00' * MAX_INNER_MESSAGE_SIZE)
        self.assertEqual(alert_code(replies[0]), ErrorCode.MESSAGE_TOO_LARGE)

    def test_handshake_timeout(self):
        conn_id = self.relay.open()
        self.relay.send(conn_id, self._hello_flow().start())
        events = self.relay.connector.tick(T0 + 21)
        data, control = self.relay.drain()
        self.assertEqual(alert_code(data[conn_id][0]), ErrorCode.TIMEOUT)
        self.assertEqual((control[0].type, control[0].code), (EnvelopeType.CONN_CLOSE, ErrorCode.TIMEOUT))
        self.assertIsInstance(events[0], ConnectionEnded)


@requires_crypto
class SessionTest(unittest.TestCase):
    def test_request_with_body_and_response(self):
        agent, device = session_pair()
        body = '{"prompt":"你好"}'.encode()
        stream = device.open_request('POST', '/api/sessions/%s/followup' % SID, [('content-type', 'application/json')],
                                     len(body))
        device.send_data(stream, body)
        events = transfer(device, agent)
        self.assertEqual(events[0].path, '/api/sessions/%s/followup' % SID)
        self.assertEqual((events[1].data, events[1].end_stream), (body, True))
        agent.send_response(stream, 201, [('content-type', 'application/json')])
        agent.send_data(stream, b'{}', end_stream=True)
        events = transfer(agent, device)
        self.assertIsInstance(events[0], ResponseReceived)
        self.assertEqual((events[0].status, events[1].data, events[1].end_stream), (201, b'{}', True))
        self.assertEqual(agent._streams, {})
        self.assertEqual(device._streams, {})

    def test_tampered_record_closes_the_session(self):
        agent, device = session_pair()
        device.ping()
        record = bytearray(device.data_to_send()[0])
        record[-1] ^= 1
        events = agent.receive(bytes(record), T0)
        self.assertEqual([(type(e), e.code) for e in events], [(SessionClosed, ErrorCode.DECRYPT_FAILED)])
        self.assertEqual(agent.state, 'closed')
        closing = transfer(agent, device)
        self.assertEqual((closing[0].code, closing[0].by_peer), (ErrorCode.DECRYPT_FAILED, True))

    def test_replayed_record_is_rejected(self):
        agent, device = session_pair()
        device.ping()
        record = device.data_to_send()[0]
        self.assertEqual(agent.receive(record, T0), [])
        events = agent.receive(record, T0)
        self.assertEqual(events[0].code, ErrorCode.REPLAY_OR_REORDER)

    def test_reordered_records_are_rejected(self):
        agent, device = session_pair()
        device.ping()
        device.ping()
        first, second = device.data_to_send()
        events = agent.receive(second, T0)
        self.assertEqual(events[0].code, ErrorCode.REPLAY_OR_REORDER)

    def test_record_reflected_to_its_sender_is_rejected(self):
        agent, device = session_pair()
        agent.ping()
        record = agent.data_to_send()[0]
        self.assertEqual(record[2:10], struct.pack('>Q', 1))
        device.ping()
        transfer(device, agent)
        events = agent.receive(record, T0)   # same sequence number, but each direction has its own key
        self.assertEqual(events[0].code, ErrorCode.DECRYPT_FAILED)

    def test_oversized_record(self):
        agent, device = session_pair()
        layer = device._records
        frame = mux.encode_data(1, b'x' * 16384, False)
        header = bytes([1, InnerType.RECORD]) + struct.pack('>Q', layer.send_seq)
        record = header + crypto.aes_gcm_seal(layer._send.key, nonce_for(layer._send.iv, layer.send_seq), frame, header)
        self.assertEqual(agent.receive(record, T0)[0].code, ErrorCode.MESSAGE_TOO_LARGE)
        with self.assertRaises(ValueError):
            layer.seal(frame)
        with self.assertRaises(RelayProtocolError) as caught:
            envelope.parse_envelope(envelope.encode_data(1, b'x' * (MAX_ENVELOPE_SIZE - 5)))
        self.assertEqual(caught.exception.code, ErrorCode.MESSAGE_TOO_LARGE)

    def test_request_body_over_the_limit_is_refused(self):
        agent, device = session_pair()
        with self.assertRaises(ValueError):
            device.open_request('POST', '/api/threads', [], MAX_REQUEST_BODY + 1)
        stream = device.open_request('POST', '/api/threads', [], 10)
        device._control_queue[-1] = mux.encode_request(stream, 'POST', '/api/threads', [], MAX_REQUEST_BODY + 1)
        self.assertEqual(transfer(device, agent), [])   # never reaches the application
        events = transfer(agent, device)
        self.assertEqual([(type(e), e.code, e.by_peer) for e in events],
                         [(StreamCancelled, ErrorCode.MESSAGE_TOO_LARGE, True)])

    def test_eight_megabyte_upload_respects_flow_control(self):
        agent, device = session_pair()
        body = os.urandom(8 * 1024 * 1024)
        stream = device.open_request('POST', '/api/drafts/%s/uploads' % SID, [('content-type', 'image/png')], len(body))
        device.send_data(stream, body)
        received = bytearray()
        rounds = 0
        while len(received) < len(body):
            rounds += 1
            in_flight = 0
            for record in device.data_to_send():
                for event in agent.receive(record, T0):
                    if isinstance(event, DataReceived):
                        in_flight += len(event.data)
                        received += event.data
                        agent.ack(event.stream_id, len(event.data))   # forwarded to the local service
            self.assertLessEqual(in_flight, STREAM_WINDOW)
            self.assertEqual(transfer(agent, device), [])   # window updates only
            self.assertLess(rounds, 400)
        self.assertEqual(bytes(received), body)
        self.assertGreater(rounds, 10)

    def test_flow_control_violation(self):
        agent, device = session_pair()
        stream = device.open_request('POST', '/api/threads', [('content-type', 'application/json')], 600000)
        transfer(device, agent)
        events = []
        for _ in range(STREAM_WINDOW // MAX_DATA_CHUNK + 1):
            record = device._records.seal(mux.encode_data(stream, b'x' * MAX_DATA_CHUNK, False))
            events.extend(agent.receive(record, T0))
        self.assertEqual(events[-1].code, ErrorCode.FLOW_CONTROL_ERROR)

    def test_control_frames_precede_paced_data_with_consecutive_sequences(self):
        agent, device = session_pair()
        bulk, fast, cancelled = [device.open_request('GET', '/api/sessions') for _ in range(3)]
        upload = device.open_request('POST', '/api/threads', body_length=STREAM_WINDOW)
        device.send_data(upload, b'u' * (STREAM_WINDOW // 2))
        transfer(device, agent)

        body = b'abcdef' * MAX_DATA_CHUNK
        agent.send_response(bulk, 200)
        agent.send_data(bulk, body, end_stream=True)
        agent.ping()
        device.ping()
        transfer(device, agent)
        agent.ack(upload, STREAM_WINDOW // 2)
        agent.cancel(cancelled)
        agent.send_response(fast, 204, end_stream=True)

        with patch.object(mux, 'parse_frame', wraps=mux.parse_frame) as parse:
            controls = agent.data_to_send(max_data_frames=0)
            for record in controls:
                device.receive(record, T0)
            self.assertEqual([call.args[0][0] for call in parse.call_args_list], [
                MuxType.RESPONSE, MuxType.PING, MuxType.PONG, MuxType.WINDOW, MuxType.CANCEL, MuxType.RESPONSE,
            ])
        self.assertTrue(agent.has_pending_frames())
        delivered = []
        sequences = [int.from_bytes(record[2:10], 'big') for record in controls]
        while agent.has_pending_frames():
            records = agent.data_to_send(max_data_frames=2)
            self.assertEqual(len(records), 2)
            for record in records:
                sequences.append(int.from_bytes(record[2:10], 'big'))
                delivered.extend(device.receive(record, T0))
        self.assertEqual(sequences, list(range(1, len(sequences) + 1)))
        self.assertEqual(b''.join(event.data for event in delivered), body)
        self.assertTrue(delivered[-1].end_stream)
        self.assertEqual(agent.pending_bytes(), 0)

    def test_local_and_peer_cancel_refund_only_unsealed_connection_credit(self):
        for by_peer in (False, True):
            with self.subTest(by_peer=by_peer):
                agent, device = session_pair()
                streams = [device.open_request('GET', '/api/sessions')
                           for _ in range(CONNECTION_WINDOW // STREAM_WINDOW + 1)]
                transfer(device, agent)
                for stream in streams:
                    agent.send_response(stream, 200)
                    excess = MAX_DATA_CHUNK if by_peer and stream == streams[0] else 0
                    agent.send_data(stream, b'x' * (STREAM_WINDOW + excess), end_stream=True)
                for record in agent.data_to_send(max_data_frames=1):
                    device.receive(record, T0)
                self.assertEqual(agent.pending_bytes(streams[0]), STREAM_WINDOW if by_peer else STREAM_WINDOW - MAX_DATA_CHUNK)
                if by_peer:
                    device.cancel(streams[0])
                    event, = transfer(device, agent)
                    self.assertIsInstance(event, StreamCancelled)
                else:
                    agent.cancel(streams[0])

                self.assertEqual(agent.pending_bytes(streams[0]), 0)
                events = transfer(agent, device)
                if not by_peer:
                    self.assertIsInstance(events[0], StreamCancelled)
                data = [event for event in events if isinstance(event, DataReceived)]
                self.assertFalse(any(event.stream_id == streams[0] for event in data))
                self.assertEqual(sum(len(event.data) for event in data), CONNECTION_WINDOW - MAX_DATA_CHUNK)
                self.assertEqual(sum(len(event.data) for event in data if event.stream_id == streams[-1]),
                                 STREAM_WINDOW - MAX_DATA_CHUNK)
                self.assertEqual(agent.pending_bytes(streams[-1]), MAX_DATA_CHUNK)
                self.assertEqual(agent._conn_send_window, 0)
                self.assertFalse(agent.has_pending_frames())

    def test_close_and_rekey_discard_pending_controls_and_data(self):
        for explicit_close in (False, True):
            with self.subTest(explicit_close=explicit_close):
                agent, device = session_pair(max_records=4)
                stream = device.open_request('POST', '/api/threads', body_length=100)
                device.send_data(stream, b'x' * 100)
                for _ in range(4):
                    device.ping()
                if explicit_close:
                    device.close()
                events = []
                for record in device.data_to_send(max_data_frames=1):
                    events.extend(agent.receive(record, T0))
                self.assertEqual(events[-1].code, ErrorCode.SHUTDOWN if explicit_close else ErrorCode.REKEY)
                self.assertFalse(any(isinstance(event, DataReceived) for event in events))
                self.assertFalse(device.has_pending_frames())
                self.assertEqual(device.pending_bytes(), 0)

    def test_connection_window_is_shared_across_streams(self):
        agent, device = session_pair()
        streams = [device.open_request('POST', '/api/threads', [], 300000) for _ in range(5)]
        for stream in streams:
            device.send_data(stream, b'y' * 300000)
        delivered = sum(len(e.data) for e in transfer(device, agent) if isinstance(e, DataReceived))
        self.assertEqual(delivered, CONNECTION_WINDOW)

    def test_stream_limit(self):
        agent, device = session_pair(max_streams=2)
        self.assertEqual(device.max_streams, 2)   # learned from ACCEPT
        for _ in range(2):
            device.open_request('GET', '/api/events', [('accept', 'text/event-stream')])
        with self.assertRaises(ValueError):
            device.open_request('GET', '/api/sessions')
        device.max_streams = 32   # a misbehaving device ignores the limit; the agent enforces it
        device.open_request('GET', '/api/sessions')
        requests = transfer(device, agent)
        self.assertEqual(len(requests), 2)
        events = transfer(agent, device)
        self.assertEqual([(type(e), e.stream_id, e.code) for e in events],
                         [(StreamCancelled, 3, ErrorCode.REFUSED_STREAM)])

    def test_event_stream_cancel(self):
        agent, device = session_pair()
        stream = device.open_request('GET', '/api/events', [('accept', 'text/event-stream')])
        transfer(device, agent)
        agent.send_response(stream, 200, [('content-type', 'text/event-stream; charset=utf-8')])
        for i in range(3):
            agent.send_data(stream, b'data: %d\n\n' % i)
        events = transfer(agent, device)
        self.assertEqual([e.data for e in events if isinstance(e, DataReceived)], [b'data: 0\n\n', b'data: 1\n\n',
                                                                                  b'data: 2\n\n'])
        device.cancel(stream)
        events = transfer(device, agent)
        self.assertEqual([(type(e), e.code, e.by_peer) for e in events], [(StreamCancelled, ErrorCode.CANCELLED, True)])
        with self.assertRaises(ValueError):
            agent.send_data(stream, b'late')

    def test_response_body_limit_for_non_streams(self):
        agent, device = session_pair()
        stream = device.open_request('GET', '/api/sessions/%s/messages' % SID)
        transfer(device, agent)
        agent.send_response(stream, 200, [('content-type', 'application/json')])
        with patch.object(session_module, 'MAX_RESPONSE_BODY', 1000):
            agent.send_data(stream, b'z' * 1001)
            events = transfer(agent, device)
        self.assertEqual((type(events[-1]), events[-1].code), (StreamCancelled, ErrorCode.MESSAGE_TOO_LARGE))

    def test_record_limit_forces_rekey(self):
        agent, device = session_pair(max_records=4)
        for _ in range(5):
            device.ping()
        records = device.data_to_send()
        self.assertEqual(len(records), 4)
        self.assertEqual(device.state, 'closed')
        events = []
        for record in records:
            events += agent.receive(record, T0)
        self.assertEqual([(type(e), e.code, e.by_peer) for e in events], [(SessionClosed, ErrorCode.REKEY, True)])
        keys = TrafficKeys(DirectionKeys(os.urandom(32), os.urandom(12)), DirectionKeys(os.urandom(32), os.urandom(12)))
        sender, receiver = RecordLayer('device', keys, 1, max_records=10), RecordLayer('agent', keys, 1, max_records=4)
        sender.send_seq = receiver.recv_seq = 4
        with self.assertRaises(RelayProtocolError) as caught:
            receiver.open(sender.seal(mux.encode_ping(bytes(8))))
        self.assertEqual(caught.exception.code, ErrorCode.REPLAY_OR_REORDER)
        exhausted = RecordLayer('device', keys, 1, max_records=4)
        exhausted.send_seq = 4
        with self.assertRaises(RelayProtocolError) as caught:
            exhausted.seal(mux.encode_ping(bytes(8)))
        self.assertEqual(caught.exception.code, ErrorCode.REKEY)

    def test_heartbeat_and_idle_timeout(self):
        agent, device = session_pair()
        self.assertEqual(device.tick(T0 + 5), [])
        self.assertEqual(device.data_to_send(), [])
        device.tick(T0 + 21)
        pings = device.data_to_send()
        self.assertEqual(len(pings), 1)
        for record in pings:
            agent.receive(record, T0 + 21)
        pongs = transfer(agent, device, T0 + 21)
        self.assertEqual(type(pongs[0]).__name__, 'PongReceived')
        events = agent.tick(T0 + 21 + 60)
        self.assertEqual(events[0].code, ErrorCode.TIMEOUT)

    def test_agent_closes_old_sessions_for_rekey(self):
        agent, device = session_pair(max_session_seconds=100)
        self.assertEqual(agent.tick(T0 + 50), [])
        device.ping()
        transfer(device, agent, T0 + 50)   # keeps the session from idling out
        transfer(agent, device, T0 + 50)
        events = agent.tick(T0 + 100)
        self.assertEqual(events[0].code, ErrorCode.REKEY)

    def test_header_and_path_rules(self):
        with self.assertRaises(ValueError):
            mux.encode_request(1, 'GET', '/api/sessions', [('cookie', 'a=b')], 0)
        with self.assertRaises(ValueError):
            mux.encode_request(1, 'DELETE', '/api/sessions', [], 0)
        with self.assertRaises(ValueError):
            mux.encode_request(1, 'GET', 'api/sessions', [], 0)
        with self.assertRaises(ValueError):
            mux.encode_response(1, 200, [('set-cookie', 'x')], True)
        forged = bytearray(mux.encode_request(1, 'GET', '/api/sessions', [('accept', 'x')], 0))
        forged[-9:-3] = b'cookie'   # rename the header on the wire
        with self.assertRaises(RelayProtocolError):
            mux.parse_frame(bytes(forged))
        with self.assertRaises(RelayProtocolError):
            mux.parse_frame(mux.encode_data(1, b'', True)[:5] + b'\x02')


@requires_crypto
class RelayLinkTest(unittest.TestCase):
    def test_relay_auth_binds_host_nonce_and_key(self):
        identity = Identity.generate()
        nonce = os.urandom(32)
        auth = envelope.parse_envelope(envelope.sign_relay_auth(identity, 'Relay.Example.cn', nonce))
        self.assertEqual(envelope.verify_relay_auth('relay.example.cn', nonce, auth.agent_public, auth.signature),
                         agent_id_for(identity.public_raw))
        for host, challenge, key in (('evil.example.cn', nonce, auth.agent_public),
                                     ('relay.example.cn', os.urandom(32), auth.agent_public),
                                     ('relay.example.cn', nonce, Identity.generate().public_raw),
                                     ('relay.example.cn', nonce, b'\x04' + bytes(64))):
            with self.assertRaises(RelayProtocolError) as caught:
                envelope.verify_relay_auth(host, challenge, key, auth.signature)
            self.assertEqual(caught.exception.code, ErrorCode.AGENT_AUTH_FAILED)

    def test_link_state_machine(self):
        connector = make_connector()
        relay = FakeRelay(connector)
        self.assertIsInstance(relay.ready_events[0], RelayReady)
        self.assertEqual(connector.link_state, 'ready')
        events = connector.receive(envelope.encode_error(ErrorCode.REPLACED), T0)
        self.assertEqual([(type(e), e.code) for e in events], [(LinkFailed, ErrorCode.REPLACED)])
        connector.link_opened()
        events = connector.receive(envelope.encode_conn(EnvelopeType.CONN_OPEN, 1), T0)
        self.assertEqual(events[0].code, ErrorCode.UNEXPECTED_MESSAGE)
        connector.link_opened()
        connector.receive(envelope.encode_challenge(bytes(32)), T0)
        connector.data_to_send()
        events = connector.receive(envelope.encode_agent_ready(bytes(32), 8, 5, MAX_ENVELOPE_SIZE, 0), T0)
        self.assertEqual(events[0].code, ErrorCode.AGENT_AUTH_FAILED)
        connector.link_opened()
        connector.receive(envelope.encode_ping(EnvelopeType.PING, b'12345678'), T0)
        self.assertEqual(connector.data_to_send(), [envelope.encode_ping(EnvelopeType.PONG, b'12345678')])

    def test_relay_reported_close_ends_the_session(self):
        relay = FakeRelay(make_connector())
        device, agent_public, _ = pair(relay)
        conn_id, _ = connect(relay, device, agent_public)
        events = relay.connector.receive(envelope.encode_conn(EnvelopeType.CONN_CLOSED, conn_id, ErrorCode.OK), T0)
        self.assertEqual([(type(e), e.by_peer) for e in events], [(ConnectionEnded, True)])
        self.assertIsNone(relay.connector.device_of(conn_id))
        self.assertEqual(relay.connector.receive(envelope.encode_data(conn_id, b'\x01\x20'), T0), [])

    def test_device_initiated_close_is_by_peer_and_sends_no_conn_close(self):
        """The device's encrypted CLOSE ends the connection; the device closes its own link, so the agent sends
        no CONN_CLOSE, and the relay's CONN_CLOSED that follows is ignored."""
        relay = FakeRelay(make_connector())
        device, agent_public, _ = pair(relay)
        conn_id, session = connect(relay, device, agent_public)
        session.close(ErrorCode.SHUTDOWN)
        events = pump(relay, conn_id, session)
        self.assertEqual([(type(e), e.code, e.by_peer) for e in events],
                         [(ConnectionEnded, ErrorCode.SHUTDOWN, True)])
        self.assertEqual(relay.drain(), ({}, []))
        self.assertIsNone(relay.connector.device_of(conn_id))
        self.assertEqual(relay.connector.receive(envelope.encode_conn(EnvelopeType.CONN_CLOSED, conn_id,
                                                                      ErrorCode.SHUTDOWN), T0), [])
        # A session the agent itself ends (here: the device stopped talking) still tells the relay.
        conn_id, session = connect(relay, device, agent_public)
        relay.drain()
        events = [e for e in relay.connector.tick(T0 + 61) if e.conn_id == conn_id]
        self.assertEqual([(type(e), e.code, e.by_peer) for e in events], [(ConnectionEnded, ErrorCode.TIMEOUT, False)])
        data, control = relay.drain()
        self.assertEqual([(m.type, m.code) for m in control if m.conn_id == conn_id],
                         [(EnvelopeType.CONN_CLOSE, ErrorCode.TIMEOUT)])
        self.assertEqual([(type(e), e.code) for e in session.receive(data[conn_id][-1], T0 + 61)],
                         [(SessionClosed, ErrorCode.TIMEOUT)])

    def test_relay_pings_are_answered_in_every_phase(self):
        """The relay pings a quiet link (spec 9.4); the agent answers PONG whatever its connections are doing."""
        relay = FakeRelay(make_connector())
        connector = relay.connector
        offer = connector.create_pairing(T0)
        _, _, conn_id, events, _, _ = start_pairing(relay, parse_pairing_link(offer.url(ORIGIN)))
        requested(events)
        for n in range(3):
            payload = struct.pack('>Q', n)
            self.assertEqual(connector.receive(envelope.encode_ping(EnvelopeType.PING, payload), T0 + 30 * n), [])
            self.assertEqual(connector.data_to_send(), [envelope.encode_ping(EnvelopeType.PONG, payload)])
        self.assertEqual(len(connector.pending_pairings()), 1)   # still awaiting the user
        self.assertEqual(connector.receive(envelope.encode_ping(EnvelopeType.PONG, b'\x00' * 8), T0), [])

    def test_connector_forwards_requests_with_the_device_identity(self):
        relay = FakeRelay(make_connector())
        device, agent_public, _ = pair(relay)
        conn_id, session = connect(relay, device, agent_public)
        stream = session.open_request('GET', '/api/events', [('accept', 'text/event-stream')])
        events = pump(relay, conn_id, session)
        self.assertEqual(type(events[0]), RemoteRequest)
        self.assertEqual(events[0].device_id, relay.connector.device_of(conn_id))
        relay.connector.respond(conn_id, stream, 200, [('content-type', 'text/event-stream')])
        relay.connector.send_body(conn_id, stream, b'data: 1\n\n')
        events, _ = deliver_to_device(relay, conn_id, session)
        self.assertEqual(events[1].data, b'data: 1\n\n')
        session.cancel(stream)
        events = pump(relay, conn_id, session)
        self.assertEqual(type(events[0]), RemoteStreamCancelled)
        self.assertFalse(relay.connector.respond(99, 1, 200))

    def test_connector_forwards_watch_extension_only_as_owner_json(self):
        relay = FakeRelay(make_connector())
        device, agent_public, _ = pair(relay)
        conn_id, session = connect(relay, device, agent_public)
        path = '/api/schedules/sched_0123456789ab/extend'
        headers = [('content-type', 'application/json')]
        body = b'{"extend_seconds":14400}'
        stream = session.open_request('POST', path, headers, len(body))
        session.send_data(stream, body)
        request, data = pump(relay, conn_id, session)
        self.assertIsInstance(request, RemoteRequest)
        self.assertEqual((request.method, request.path, request.device_id),
                         ('POST', path, relay.connector.device_of(conn_id)))
        self.assertEqual((data.data, data.end_stream), (body, True))
        self.assertEqual(check_request('POST', path, [], len(body), {}).status, 415)
        self.assertEqual(check_request('POST', path, headers, 4097, {}).status, 413)
        for mode in ('read', 'chat'):
            scope = SimpleNamespace(session_id=SID, mode=mode)
            self.assertFalse(check_share_request('POST', path, headers, len(body), scope).allowed)


@requires_crypto
class DependencyTest(unittest.TestCase):
    def test_package_imports_without_cryptography(self):
        code = ('import sys; sys.modules["cryptography"] = None; sys.path.insert(0, %r)\n'
                'import tatai.remote, tatai.remote.agent, tatai.remote.testvectors\n'
                'assert not tatai.remote.crypto_available()\n'
                'try:\n    tatai.remote.require_crypto()\nexcept tatai.remote.CryptoUnavailable as exc:\n'
                '    print("unavailable", "cryptography" in str(exc))\n') % str(ROOT)
        output = subprocess.run([sys.executable, '-c', code], capture_output=True, text=True, timeout=30)
        self.assertEqual(output.returncode, 0, output.stderr)
        self.assertEqual(output.stdout.strip(), 'unavailable True')

    def test_envelope_needs_only_the_small_modules(self):
        """The relay vendors envelope.py and its relative-import closure; keep that closure small (no crypto, no
        schedule), and keep the package import from loading crypto.py."""
        import ast

        def imports(name):
            tree = ast.parse((ROOT / 'tatai' / 'remote' / name).read_text(encoding='utf-8'))
            found = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and node.level == 1:
                    found.update([node.module.split('.')[0] + '.py'] if node.module
                                 else [alias.name + '.py' for alias in node.names])
            return found

        seen, pending = set(), ['__init__.py', 'envelope.py']
        while pending:
            name = pending.pop()
            if name not in seen:
                seen.add(name)
                pending.extend(imports(name) - seen)
        self.assertEqual(sorted(seen), ['__init__.py', 'backend.py', 'constants.py', 'envelope.py', 'errors.py',
                                        'ids.py', 'sig.py', 'wire.py'])
        code = ('import sys; sys.path.insert(0, %r)\n'
                'import tatai.remote, tatai.remote.envelope\n'
                'print(sorted(m for m in sys.modules if m.startswith("tatai.remote.")))\n') % str(ROOT)
        output = subprocess.run([sys.executable, '-c', code], capture_output=True, text=True, timeout=30)
        self.assertEqual(output.returncode, 0, output.stderr)
        self.assertEqual(output.stdout.strip(), str(['tatai.remote.%s' % n for n in
                                                     ('backend', 'constants', 'envelope', 'errors', 'ids', 'sig',
                                                      'wire')]))
        # Existing callers keep their names: crypto and schedule re-export what moved.
        from tatai.remote import backend, ids, schedule, sig
        self.assertIs(crypto.parse_public_key, sig.parse_public_key)
        self.assertIs(crypto.ecdsa_verify, sig.ecdsa_verify)
        self.assertEqual(crypto.P256_ORDER, sig.P256_ORDER)
        self.assertIs(crypto.available, backend.available)
        self.assertIs(schedule.agent_id_for, ids.agent_id_for)
        self.assertIs(schedule.device_id_for, ids.device_id_for)


NODE = shutil.which('node')


@requires_crypto
@unittest.skipUnless(NODE, 'node 未安装：跳过 JS 端与互通测试')
class JavaScriptInteropTest(unittest.TestCase):
    def test_javascript_suite_and_python_interop(self):
        """Runs tests/test_relay_protocol.mjs: JS vectors, JS unit tests, and JS device <-> Python agent."""
        env = {key: value for key, value in os.environ.items()}
        env['TATAI_TEST_PYTHON'] = sys.executable
        output = subprocess.run([NODE, '--test', '--test-reporter=tap', str(ROOT / 'tests' / 'test_relay_protocol.mjs')],
                                capture_output=True, text=True, timeout=300, env=env, cwd=str(ROOT))
        self.assertEqual(output.returncode, 0, output.stdout[-4000:] + output.stderr[-4000:])
        self.assertIn('# fail 0', output.stdout)
        self.assertIn('# skipped 0', output.stdout, 'the interop test must not be skipped here')


if __name__ == '__main__':
    unittest.main()
