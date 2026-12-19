"""Tests for the production Tower Relay Server (tatai.remote.relay_server)."""

import asyncio
import json
import shutil
import tempfile
import threading
import unittest
from urllib.request import ProxyHandler, build_opener

from tatai.remote import crypto_available
from tatai.remote import envelope
from tatai.remote.constants import EnvelopeType, ErrorCode
from tatai.remote.handshake import DeviceHandshake
from tatai.remote.keys import Identity, SystemRandomness
from tatai.remote.link import websockets_available
from tatai.remote.relay_server import RelayServer
from tatai.remote.schedule import agent_id_for
from tatai.remote.service import RelayConfig, RelayService
from tatai.remote.session import SecureSession
from tatai.remote.spake2 import DevicePinUnlock
from tatai.remote.wire import b64url_encode

DEPS = crypto_available() and websockets_available()
requires_deps = unittest.skipUnless(DEPS, 'cryptography or websockets unavailable')

if DEPS:
    from tests.test_relay_connector import Device, DeviceError, LocalService, fast_policy, free_port, wait_for


class _RunningRelay:
    def __init__(self, *, relay_hosts=None):
        self.port = free_port()
        self.host = f'127.0.0.1:{self.port}'
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()
        self.server = RelayServer(
            listen_host='127.0.0.1',
            listen_port=self.port,
            relay_hosts=relay_hosts or (self.host,),
        )
        asyncio.run_coroutine_threadsafe(self.server.start(), self.loop).result(10)

    def stop(self):
        try:
            asyncio.run_coroutine_threadsafe(self.server.stop(), self.loop).result(10)
        finally:
            self.loop.call_soon_threadsafe(self.loop.stop)
            self.thread.join(5)
            if not self.thread.is_alive():
                self.loop.close()


@requires_deps
class RelayServerTest(unittest.TestCase):
    def setUp(self):
        self.relay = _RunningRelay()
        self.local = LocalService()
        self.data_dir = tempfile.mkdtemp(prefix='tower-relay-srv-')
        self.addCleanup(shutil.rmtree, self.data_dir, True)
        self.services = []
        self.devices = []

    def tearDown(self):
        for dev in self.devices:
            dev.close()
        for svc in self.services:
            svc.stop()
        self.local.stop()
        self.relay.stop()

    def _start_service(self, relay_url=None, *, custom_slug='', access_pin=''):
        cfg = RelayConfig(
            data_dir=self.data_dir,
            enabled=True,
            relay_url=relay_url or f'http://{self.relay.host}/tower',
            local_port=self.local.port,
            connector_token='connector-token-0123456789abcdef',
            allow_insecure_loopback=True,
            reconnect=fast_policy(),
            agent_name='Tower Test Mac',
            custom_slug=custom_slug,
            access_pin=access_pin,
        )
        svc = RelayService(cfg)
        self.services.append(svc)
        svc.start()
        return svc

    def test_subpath_pairing_session_healthz_and_revocation(self):
        svc = self._start_service(f'http://{self.relay.host}/tower')
        wait_for(lambda: svc.status()['state'] == 'online', message='agent never came online')

        opener = build_opener(ProxyHandler({}))
        with opener.open(f'http://{self.relay.host}/healthz', timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            health = json.loads(resp.read().decode('utf-8'))
            self.assertEqual(health, {'ok': True, 'agents_online': 1})

        offer = svc.create_pairing_link()
        offer_url = offer['url'] if isinstance(offer, dict) else offer
        self.assertTrue(offer_url.startswith(f'http://{self.relay.host}/tower/pair#v=1&'))

        agent_pub = svc._connector.identity.public_raw
        agent_id = agent_id_for(agent_pub)

        pair_dev = Device(f'ws://{self.relay.host}/tower/v1/client', agent_id)
        self.devices.append(pair_dev)
        codes = []

        def confirm_on_agent(code):
            codes.append(code)
            reqs = wait_for(lambda: svc.pending_pairings(), message='pending pairing missing')
            self.assertEqual(len(reqs), 1)
            self.assertEqual(int(reqs[0]['verification_code'].replace(' ', '')), code)
            svc.confirm_pairing(reqs[0]['attempt_id'])

        identity, result = pair_dev.pair(offer_url, 'iPhone Test', confirm_on_agent)
        self.assertEqual(len(codes), 1)
        pair_dev.close()

        sess_dev = Device(f'ws://{self.relay.host}/tower/v1/client', agent_id)
        self.devices.append(sess_dev)
        accepted = sess_dev.handshake(identity, result.agent_public)
        self.assertEqual(accepted.agent_name, 'Tower Test Mac')

        sid = sess_dev.open('GET', '/api/sessions', [('accept', 'application/json')])
        status, _, body = sess_dev.response(sid)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body.decode('utf-8'))['seen'], '/api/sessions')

        # Authentic revocation must flush encrypted CLOSE(REVOKED) before closing WS with 4034.
        dev_id_b64 = svc.list_devices()[0]['device_id']
        with self.assertLogs('tower.relay', 'INFO') as logged:
            self.assertTrue(svc.revoke_device(dev_id_b64))
            self.assertEqual(sess_dev.closed_code(timeout=5), ErrorCode.REVOKED)
            wait_for(lambda: any('source=agent' in record.getMessage() for record in logged.records))
        lines = '\n'.join(logged.output)
        self.assertIn(f'agent_short_id={agent_id.hex()[:8]} conn_id=2 source=agent code=34 ws_code=4034', lines)
        self.assertIn('duration_ms=', lines)
        self.assertIn('queue_len=', lines)
        self.assertNotIn(agent_id.hex(), lines)
        self.assertNotIn('/tower/v1/client', lines)

    def test_wrong_relay_host_signature_rejected(self):
        other = _RunningRelay(relay_hosts=('expected.example.com',))
        self.addCleanup(other.stop)
        svc = self._start_service(f'http://{other.host}/tower')
        wait_for(
            lambda: (svc.status().get('last_error') or {}).get('reason') == 'agent_auth_failed',
            message='expected auth failure',
        )

    def test_custom_slug_and_pin_unlock_plus_lockout(self):
        from websockets.sync.client import connect as sync_connect
        import time

        svc = self._start_service(f'http://{self.relay.host}/tower', custom_slug='xue-mac', access_pin='654321')
        wait_for(lambda: svc.status().get('slug_status') == 'ok', message='slug never registered')
        self.assertEqual(svc.status()['access_url'], f'http://{self.relay.host}/tower/xue-mac')

        # 1. Unlock with valid 6-digit PIN via CLIENT_OPEN_SLUG + SPAKE2 (no manual confirmation on Mac!)
        ws = sync_connect(f'ws://{self.relay.host}/tower/v1/client', proxy=None, ping_interval=None)
        self.addCleanup(ws.close)
        ws.send(envelope.encode_client_open_slug('xue-mac'))
        opened = envelope.parse_envelope(ws.recv(5))
        self.assertEqual(opened.type, EnvelopeType.CLIENT_SLUG_OPENED)

        dev_identity = Identity.generate()
        pin_flow = DevicePinUnlock('xue-mac', '654321', dev_identity, 'Home Chrome', SystemRandomness())
        ws.send(envelope.encode_client_data(pin_flow.start()))
        reply_env = envelope.parse_envelope(ws.recv(5))
        ws.send(envelope.encode_client_data(pin_flow.receive_reply(reply_env.payload)))
        done_env = envelope.parse_envelope(ws.recv(5))
        unlocked = pin_flow.receive_done(done_env.payload)
        self.assertEqual(unlocked.status, ErrorCode.OK)
        self.assertEqual(unlocked.agent_name, 'Tower Test Mac')
        ws.close()

        # 2. Subsequent visit uses cached device key directly with zero PIN!
        sess_dev = Device(f'ws://{self.relay.host}/tower/v1/client', unlocked.agent_id)
        self.devices.append(sess_dev)
        accepted = sess_dev.handshake(dev_identity, unlocked.agent_public)
        self.assertEqual(accepted.agent_name, 'Tower Test Mac')
        sid = sess_dev.open('GET', '/api/sessions', [('accept', 'application/json')])
        st, _, body = sess_dev.response(sid)
        self.assertEqual(st, 200)

        # 3. 5 wrong PIN tries trigger 60s brute-force lockout, while already-cached sess_dev stays connected!
        for _ in range(5):
            w_ws = sync_connect(f'ws://{self.relay.host}/tower/v1/client', proxy=None, ping_interval=None)
            w_ws.send(envelope.encode_client_open_slug('xue-mac'))
            envelope.parse_envelope(w_ws.recv(5))
            bad = DevicePinUnlock('xue-mac', '000000', Identity.generate(), 'Bad', SystemRandomness())
            w_ws.send(envelope.encode_client_data(bad.start()))
            envelope.parse_envelope(w_ws.recv(5))
            w_ws.close()
            time.sleep(0.03)

        # 6th attempt gets immediate ALERT(PIN_LOCKED)
        lock_ws = sync_connect(f'ws://{self.relay.host}/tower/v1/client', proxy=None, ping_interval=None)
        self.addCleanup(lock_ws.close)
        lock_ws.send(envelope.encode_client_open_slug('xue-mac'))
        envelope.parse_envelope(lock_ws.recv(5))
        sixth = DevicePinUnlock('xue-mac', '654321', Identity.generate(), 'Legit', SystemRandomness())
        lock_ws.send(envelope.encode_client_data(sixth.start()))
        alert_env = envelope.parse_envelope(lock_ws.recv(5))
        self.assertEqual(alert_env.payload[1], 0x7F)
        self.assertEqual(int.from_bytes(alert_env.payload[2:4], 'big'), ErrorCode.PIN_LOCKED)

        # Cached device session STILL works uninterrupted during PIN lockout!
        sid2 = sess_dev.open('GET', '/api/models', [('accept', 'application/json')])
        st2, _, _ = sess_dev.response(sid2)
        self.assertEqual(st2, 200)


if __name__ == '__main__':
    unittest.main()
