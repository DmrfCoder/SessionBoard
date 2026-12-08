"""Builds the shared test vectors (tests/vectors/relay_v1.json) from fixed keys, nonces and inputs.

Every message is produced by the real state machines with injected randomness. ECDSA signatures use
RFC 6979 deterministic signing here so the file regenerates byte-for-byte; implementations whose
signatures are randomized (WebCrypto) must verify the recorded signature and then use it.
Intermediate values are recomputed independently and cross-checked against the messages.
"""

from . import crypto, envelope, mux
from .constants import (EnvelopeType, ErrorCode, HANDSHAKE_CONTEXT, InnerType, MuxType, PAIRING_CONTEXT,
                        PUBLIC_KEY_SIZE, SIGNATURE_SIZE)
from .handshake import AgentHandshake, DeviceHandshake
from .keys import FixedRandomness, Identity
from .messages import encode_alert, parse_reply
from .pairing import AgentPairing, DevicePairing, PairingOffer, parse_pairing_link
from .schedule import (Transcript, agent_id_for, derive_phase_keys, derive_traffic_keys, device_id_for,
                       finished_mac, format_verification_code, kdf, nonce_for, pairing_id_for, verification_code)
from .session import SecureSession
from .wire import b64url_encode

SEED = b'tatai-relay-v1 test vector '

MUX_NAMES = {value: name for name, value in vars(MuxType).items() if name.isupper()}
ENVELOPE_NAMES = {value: name for name, value in vars(EnvelopeType).items() if name.isupper()}


def seed_bytes(label, size):
    return crypto.sha256(SEED + label.encode('ascii'))[:size]


def seed_scalar(label):
    return int.from_bytes(crypto.sha256(SEED + label.encode('ascii')), 'big') % (crypto.P256_ORDER - 1) + 1


def _key_entry(scalar):
    public = crypto.public_key_bytes(crypto.private_key_from_scalar(scalar).public_key())
    return {'d': '%064x' % scalar, 'public': public.hex()}


def frame_fields(plaintext):
    """A JSON description of a mux frame from which any implementation can re-encode it."""
    frame = mux.parse_frame(plaintext)
    fields = {'type': MUX_NAMES[frame.type], 'stream_id': frame.stream_id}
    if frame.type == MuxType.ACCEPT:
        fields.update(agent_name=frame.agent_name, max_streams=frame.max_streams, heartbeat=frame.heartbeat,
                      agent_time_ms=frame.agent_time_ms)
    elif frame.type in (MuxType.CLOSE, MuxType.CANCEL):
        fields.update(code=frame.code)
    elif frame.type in (MuxType.PING, MuxType.PONG):
        fields.update(payload=frame.payload.hex())
    elif frame.type == MuxType.WINDOW:
        fields.update(increment=frame.increment)
    elif frame.type == MuxType.REQUEST:
        fields.update(method=frame.method, path=frame.path, headers=[list(h) for h in frame.headers],
                      body_length=frame.body_length)
    elif frame.type == MuxType.RESPONSE:
        fields.update(status=frame.status, headers=[list(h) for h in frame.headers], end_stream=frame.end_stream)
    elif frame.type == MuxType.DATA:
        fields.update(data=frame.data.hex(), end_stream=frame.end_stream)
    return fields


def _phase_intermediates(context, phase, ikm, first, reply_prefix, agent_public):
    transcript = Transcript(context)
    transcript.add(first, reply_prefix)
    th_keys = transcript.digest()
    keys = derive_phase_keys(ikm, phase, th_keys)
    transcript.add(agent_public)
    return transcript, th_keys, keys


def _keys_json(keys):
    return {'a2d_key': keys.a2d.key.hex(), 'a2d_iv': keys.a2d.iv.hex(), 'd2a_key': keys.d2a.key.hex(),
            'd2a_iv': keys.d2a.iv.hex(), 'agent_finished_key': keys.finished_agent.hex(),
            'device_finished_key': keys.finished_device.hex()}


def _check(condition, what):
    if not condition:
        raise AssertionError('test vector self-check failed: ' + what)


def build_vectors():
    scalars = {name: seed_scalar(name) for name in (
        'agent identity', 'device identity', 'pairing device ephemeral', 'pairing agent ephemeral',
        'handshake device ephemeral', 'handshake agent ephemeral')}
    inputs = {
        'pairing_secret': seed_bytes('pairing secret', 16),
        'pairing_device_nonce': seed_bytes('pairing device nonce', 32),
        'pairing_agent_nonce': seed_bytes('pairing agent nonce', 32),
        'handshake_device_nonce': seed_bytes('handshake device nonce', 32),
        'handshake_agent_nonce': seed_bytes('handshake agent nonce', 32),
        'relay_nonce': seed_bytes('relay nonce', 32),
    }
    device_name = '张三的 iPhone · Safari'
    agent_name = 'MacBook Pro'
    relay_host = 'relay.example.cn'
    relay_origin = 'https://relay.example.cn'
    now = 1800000000
    agent_time_ms = 1800000000000

    agent = Identity.from_scalar(scalars['agent identity'], deterministic=True)
    device = Identity.from_scalar(scalars['device identity'], deterministic=True)
    agent_id = agent_id_for(agent.public_raw)
    device_id = device_id_for(device.public_raw)

    # ----- pairing -----
    offer = PairingOffer(agent_id, inputs['pairing_secret'], now)
    pairing_url = offer.url(relay_origin)
    link = parse_pairing_link(pairing_url)
    device_pairing = DevicePairing(link, device, device_name, FixedRandomness(
        [inputs['pairing_device_nonce']], [scalars['pairing device ephemeral']]), versions=(1,))
    agent_pairing = AgentPairing(agent, offer, FixedRandomness(
        [inputs['pairing_agent_nonce']], [scalars['pairing agent ephemeral']]), versions=(1,))
    pair_hello = device_pairing.start()
    pair_reply = agent_pairing.receive_hello(pair_hello)
    pair_auth = device_pairing.receive_reply(pair_reply)
    paired = agent_pairing.receive_auth(pair_auth)
    pair_wait = agent_pairing.wait(120)
    _check(device_pairing.receive_wait(pair_wait) == 120, 'confirmation timeout')
    pair_done = agent_pairing.done(ErrorCode.OK, agent_name)
    result = device_pairing.receive_done(pair_done)
    _check(paired.device_id == device_id and paired.name == device_name, 'paired device')
    _check(paired.verification_code == device_pairing.verification_code, 'both sides derive the same code')
    _check(result.agent_public == agent.public_raw and result.agent_name == agent_name, 'pairing result')

    reply = parse_reply(pair_reply, InnerType.PAIR_REPLY)
    pair_shared = crypto.ecdh(crypto.private_key_from_scalar(scalars['pairing device ephemeral']), reply.ephemeral)
    transcript, th_keys, keys = _phase_intermediates(PAIRING_CONTEXT, 'pair', pair_shared + inputs['pairing_secret'],
                                                     pair_hello, reply.prefix, agent.public_raw)
    plaintext = crypto.aes_gcm_open(keys.a2d.key, nonce_for(keys.a2d.iv, 0), reply.ciphertext, reply.prefix, 0)
    agent_sig = plaintext[PUBLIC_KEY_SIZE:PUBLIC_KEY_SIZE + SIGNATURE_SIZE]
    th_agent_sig = transcript.digest()
    transcript.add(agent_sig)
    th_agent_finished = transcript.digest()
    agent_fin = finished_mac(keys.finished_agent, th_agent_finished)
    _check(plaintext[PUBLIC_KEY_SIZE + SIGNATURE_SIZE:] == agent_fin, 'pairing agent finished')
    auth_plain = crypto.aes_gcm_open(keys.d2a.key, nonce_for(keys.d2a.iv, 0), pair_auth[2:], pair_auth[:2], 0)
    name_bytes = device_name.encode('utf-8')
    device_sig = auth_plain[PUBLIC_KEY_SIZE + 1 + len(name_bytes):-32]
    transcript.add(agent_fin, device.public_raw, name_bytes)
    th_device_sig = transcript.digest()
    transcript.add(device_sig)
    th_device_finished = transcript.digest()
    device_fin = finished_mac(keys.finished_device, th_device_finished)
    _check(auth_plain[-32:] == device_fin, 'pairing device finished')
    transcript.add(device_fin)
    th_complete = transcript.digest()
    pair_ikm = pair_shared + inputs['pairing_secret']
    code_bytes = kdf(pair_ikm, 'pair verification code', th_complete, 8)
    code = verification_code(pair_ikm, th_complete)
    _check(code == paired.verification_code == int.from_bytes(code_bytes, 'big') % 10 ** 6, 'verification code')
    pairing = {
        'ecdh_shared': pair_shared.hex(), 'th_keys': th_keys.hex(), 'keys': _keys_json(keys),
        'th_agent_sig': th_agent_sig.hex(), 'agent_signature': agent_sig.hex(),
        'th_agent_finished': th_agent_finished.hex(), 'agent_finished': agent_fin.hex(),
        'th_device_sig': th_device_sig.hex(), 'device_signature': device_sig.hex(),
        'th_device_finished': th_device_finished.hex(), 'device_finished': device_fin.hex(),
        'th_complete': th_complete.hex(),
        'verification_code': {'kdf_output': code_bytes.hex(), 'code': code, 'display': format_verification_code(code)},
        'confirmation_timeout': 120,
        'messages': {'pair_hello': pair_hello.hex(), 'pair_reply': pair_reply.hex(), 'pair_auth': pair_auth.hex(),
                     'pair_wait': pair_wait.hex(), 'pair_done': pair_done.hex()},
    }

    # ----- handshake -----
    device_hs = DeviceHandshake(agent_id, agent.public_raw, device, FixedRandomness(
        [inputs['handshake_device_nonce']], [scalars['handshake device ephemeral']]), versions=(1,))
    agent_hs = AgentHandshake(agent, FixedRandomness(
        [inputs['handshake_agent_nonce']], [scalars['handshake agent ephemeral']]), versions=(1,))
    hello = device_hs.start()
    hello_reply = agent_hs.receive_hello(hello)
    auth = device_hs.receive_reply(hello_reply)
    agent_result = agent_hs.receive_auth(auth)
    _check(agent_result.device_id == device_id, 'handshake device id')

    reply = parse_reply(hello_reply, InnerType.HELLO_REPLY)
    hs_shared = crypto.ecdh(crypto.private_key_from_scalar(scalars['handshake device ephemeral']), reply.ephemeral)
    transcript, th_keys, keys = _phase_intermediates(HANDSHAKE_CONTEXT, 'hs', hs_shared, hello, reply.prefix,
                                                     agent.public_raw)
    plaintext = crypto.aes_gcm_open(keys.a2d.key, nonce_for(keys.a2d.iv, 0), reply.ciphertext, reply.prefix, 0)
    agent_sig = plaintext[:SIGNATURE_SIZE]
    th_agent_sig = transcript.digest()
    transcript.add(agent_sig)
    th_agent_finished = transcript.digest()
    agent_fin = finished_mac(keys.finished_agent, th_agent_finished)
    _check(plaintext[SIGNATURE_SIZE:] == agent_fin, 'handshake agent finished')
    auth_plain = crypto.aes_gcm_open(keys.d2a.key, nonce_for(keys.d2a.iv, 0), auth[2:], auth[:2], 0)
    device_sig = auth_plain[PUBLIC_KEY_SIZE:PUBLIC_KEY_SIZE + SIGNATURE_SIZE]
    transcript.add(agent_fin, device.public_raw)
    th_device_sig = transcript.digest()
    transcript.add(device_sig)
    th_device_finished = transcript.digest()
    device_fin = finished_mac(keys.finished_device, th_device_finished)
    _check(auth_plain[-32:] == device_fin, 'handshake device finished')
    transcript.add(device_fin)
    th_final = transcript.digest()
    traffic = derive_traffic_keys(hs_shared, th_final)
    _check(traffic.a2d.key == agent_result.keys.a2d.key and traffic.d2a.iv == device_hs.result.keys.d2a.iv,
           'traffic keys')
    handshake = {
        'ecdh_shared': hs_shared.hex(), 'th_keys': th_keys.hex(), 'keys': _keys_json(keys),
        'th_agent_sig': th_agent_sig.hex(), 'agent_signature': agent_sig.hex(),
        'th_agent_finished': th_agent_finished.hex(), 'agent_finished': agent_fin.hex(),
        'th_device_sig': th_device_sig.hex(), 'device_signature': device_sig.hex(),
        'th_device_finished': th_device_finished.hex(), 'device_finished': device_fin.hex(),
        'th_final': th_final.hex(),
        'traffic': {'a2d_key': traffic.a2d.key.hex(), 'a2d_iv': traffic.a2d.iv.hex(),
                    'd2a_key': traffic.d2a.key.hex(), 'd2a_iv': traffic.d2a.iv.hex()},
        'messages': {'hello': hello.hex(), 'hello_reply': hello_reply.hex(), 'auth': auth.hex()},
    }

    # ----- records: a short scripted session -----
    agent_session = SecureSession('agent', agent_result.keys, agent_result.version, now)
    device_session = SecureSession('device', device_hs.result.keys, device_hs.result.version, now)
    records = []

    def deliver(sender, receiver, direction):
        for record in sender.data_to_send():
            seq = int.from_bytes(record[2:10], 'big')
            plaintext = receiver._records.open(record)
            receiver._records.recv_seq -= 1     # let the receiver's own path process it again
            events = receiver.receive(record, now)
            _check(not any(type(event).__name__ == 'SessionClosed' and not event.by_peer for event in events),
                   'scripted session stays open')
            records.append({'direction': direction, 'seq': seq, 'frame': frame_fields(plaintext),
                            'plaintext': plaintext.hex(), 'record': record.hex()})

    followup = '{"prompt":"继续，并补充测试"}'.encode('utf-8')
    agent_session.accept(agent_name, agent_time_ms)
    deliver(agent_session, device_session, 'a2d')
    stream = device_session.open_request('POST', '/api/sessions/01a13323-1f19-7ec2-af68-1fe2ce0cd6ae/followup',
                                         [('accept', 'application/json'), ('content-type', 'application/json')],
                                         len(followup))
    device_session.send_data(stream, followup)
    deliver(device_session, agent_session, 'd2a')
    agent_session.send_response(stream, 200, [('content-type', 'application/json; charset=utf-8')])
    agent_session.send_data(stream, b'{"ok":true}', end_stream=True)
    deliver(agent_session, device_session, 'a2d')
    events = device_session.open_request('GET', '/api/events', [('accept', 'text/event-stream')])
    deliver(device_session, agent_session, 'd2a')
    agent_session.send_response(events, 200, [('cache-control', 'no-store'),
                                              ('content-type', 'text/event-stream; charset=utf-8')])
    agent_session.send_data(events, b'retry: 3000\ndata: 1800000000.7\n\n')
    deliver(agent_session, device_session, 'a2d')
    device_session.cancel(events)
    device_session.ping()
    deliver(device_session, agent_session, 'd2a')
    deliver(agent_session, device_session, 'a2d')
    agent_session.close(ErrorCode.SHUTDOWN)
    deliver(agent_session, device_session, 'a2d')

    frames = [{'frame': frame_fields(encoded), 'encoded': encoded.hex()} for encoded in (
        mux.encode_window(0, 524288), mux.encode_window(3, 131072),
        mux.encode_response(5, 404, [], True), mux.encode_data(5, b'', True),
        mux.encode_request(6, 'PUT', '/api/sessions/01a13323-1f19-7ec2-af68-1fe2ce0cd6ae/confirmation',
                           [('content-type', 'application/json')], 16),
        mux.encode_cancel(7, ErrorCode.REFUSED_STREAM))]

    # ----- relay envelopes -----
    agent_auth = envelope.sign_relay_auth(agent, relay_host, inputs['relay_nonce'])
    relay_message = envelope.relay_auth_message(relay_host, inputs['relay_nonce'], agent_id)
    parsed_auth = envelope.parse_envelope(agent_auth)
    _check(envelope.verify_relay_auth(relay_host, inputs['relay_nonce'], parsed_auth.agent_public,
                                      parsed_auth.signature) == agent_id, 'relay auth')
    envelopes = []
    for name, fields, encoded in (
            ('CHALLENGE', {'nonce': inputs['relay_nonce'].hex()}, envelope.encode_challenge(inputs['relay_nonce'])),
            ('AGENT_AUTH', {'agent_public': agent.public_raw.hex(), 'signature': parsed_auth.signature.hex()},
             agent_auth),
            ('AGENT_READY', {'agent_id': agent_id.hex(), 'max_clients': 8, 'max_devices': 5, 'max_envelope': 16512,
                             'daily_quota_mib': 1024}, envelope.encode_agent_ready(agent_id, 8, 5, 16512, 1024)),
            ('CONN_OPEN', {'conn_id': 7}, envelope.encode_conn(EnvelopeType.CONN_OPEN, 7)),
            ('CONN_READY', {'conn_id': 7}, envelope.encode_conn(EnvelopeType.CONN_READY, 7)),
            ('CONN_CLOSE', {'conn_id': 7, 'code': ErrorCode.REVOKED},
             envelope.encode_conn(EnvelopeType.CONN_CLOSE, 7, ErrorCode.REVOKED)),
            ('CONN_CLOSED', {'conn_id': 7, 'code': ErrorCode.OK},
             envelope.encode_conn(EnvelopeType.CONN_CLOSED, 7, ErrorCode.OK)),
            ('DATA', {'conn_id': 7, 'payload': hello.hex()}, envelope.encode_data(7, hello)),
            ('CLIENT_OPEN', {'agent_id': agent_id.hex()}, envelope.encode_client_open(agent_id)),
            ('CLIENT_OPENED', {}, envelope.encode_client_opened()),
            ('CLIENT_DATA', {'payload': hello.hex()}, envelope.encode_client_data(hello)),
            ('PING', {'payload': '0000000000000001'}, envelope.encode_ping(EnvelopeType.PING, bytes.fromhex('0000000000000001'))),
            ('PONG', {'payload': '0000000000000001'}, envelope.encode_ping(EnvelopeType.PONG, bytes.fromhex('0000000000000001'))),
            ('ERROR', {'code': ErrorCode.AGENT_OFFLINE}, envelope.encode_error(ErrorCode.AGENT_OFFLINE))):
        envelopes.append({'type': name, 'fields': fields, 'encoded': encoded.hex()})

    return {
        'protocol': 'tatai-relay',
        'version': 1,
        'generator': 'python3 tests/vectors/regenerate_relay_v1.py',
        'notes': ('Hex unless noted. ECDSA signatures are RFC 6979 deterministic here; WebCrypto signatures are '
                  'randomized, so verify each recorded signature over the reproduced message, then use it.'),
        'keys': {
            'agent_identity': _key_entry(scalars['agent identity']),
            'device_identity': _key_entry(scalars['device identity']),
            'pairing_device_ephemeral': _key_entry(scalars['pairing device ephemeral']),
            'pairing_agent_ephemeral': _key_entry(scalars['pairing agent ephemeral']),
            'handshake_device_ephemeral': _key_entry(scalars['handshake device ephemeral']),
            'handshake_agent_ephemeral': _key_entry(scalars['handshake agent ephemeral']),
        },
        'inputs': dict({name: value.hex() for name, value in inputs.items()}, device_name=device_name,
                       agent_name=agent_name, relay_host=relay_host, relay_origin=relay_origin, now=now,
                       agent_time_ms=agent_time_ms),
        'ids': {'agent_id': agent_id.hex(), 'agent_id_b64url': b64url_encode(agent_id), 'device_id': device_id.hex(),
                'pairing_id': pairing_id_for(inputs['pairing_secret']).hex(), 'pairing_url': pairing_url},
        'pairing': pairing,
        'handshake': handshake,
        'records': records,
        'frames': frames,
        'relay_auth': {'message': relay_message.hex(), 'signature': parsed_auth.signature.hex()},
        'envelopes': envelopes,
        'alerts': [{'code': alert, 'encoded': encode_alert(alert).hex()}
                   for alert in (ErrorCode.PAIRING_INVALID, ErrorCode.UNSUPPORTED_VERSION)],
        'verification_code_formatting': [{'code': value, 'display': format_verification_code(value)}
                                         for value in (0, 7, 42917, 123456, 999999)],
    }
