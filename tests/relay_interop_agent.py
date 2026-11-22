"""Python agent for the JS <-> Python interop test (driven by tests/test_relay_protocol.mjs over stdio).

Each line on stdin/stdout is one JSON object:
  in : {"op": "env", "data": <base64 envelope from the relay>} | {"op": "cmd", "cmd": ...}
  out: {"op": "env", "data": <base64 envelope for the relay>} | {"op": "event", "type": ...}
Pairing needs confirmation, as in production: a "confirm_request" event (name, code) is answered by the test
with a "confirm" or "reject" command, standing in for the user at the computer.
A tiny fake "local service" answers forwarded requests; nothing touches the network or the real board.
"""
import base64
import hashlib
import json
from pathlib import Path
import re
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tatai.remote import crypto_available  # noqa: E402

UUID = '[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}'
ALLOWED = [('GET', re.compile('/api/sessions')), ('GET', re.compile('/api/events')),
           ('POST', re.compile('/api/sessions/%s/followup' % UUID)),
           ('POST', re.compile('/api/drafts/%s/uploads' % UUID))]


def emit(**message):
    sys.stdout.write(json.dumps(message, ensure_ascii=False) + '\n')
    sys.stdout.flush()


def main():
    if not crypto_available():
        emit(op='unavailable')
        return 0
    from tatai.remote.agent import (AgentConnector, ConnectionEnded, MemoryDeviceRegistry, PairingCompleted,
                                    PairingConfirmationEnded, PairingConfirmationRequested, RemoteRequest,
                                    RemoteRequestData, RemoteStreamCancelled, SessionOpened)
    from tatai.remote.keys import Identity

    connector = AgentConnector(Identity.generate(), MemoryDeviceRegistry(), 'relay.test', 'Interop Mac')
    bodies = {}
    streams = {}
    sse = []

    def flush():
        for raw in connector.data_to_send():
            emit(op='env', data=base64.b64encode(raw).decode('ascii'))

    def answer(conn_id, stream_id, status, payload, content_type='application/json'):
        connector.respond(conn_id, stream_id, status, [('content-type', content_type)])
        connector.send_body(conn_id, stream_id, json.dumps(payload).encode('utf-8'), end_stream=True)

    def handle(events):
        for event in events:
            if isinstance(event, PairingConfirmationRequested):
                emit(op='event', type='confirm_request', attempt_id=event.attempt_id, name=event.device_name,
                     device_id=event.device_id.hex(), code=event.verification_code, display=event.display_code,
                     timeout=round(event.expires_at - time.monotonic()))
            elif isinstance(event, PairingConfirmationEnded):
                emit(op='event', type='confirm_ended', attempt_id=event.attempt_id, code=event.code)
            elif isinstance(event, PairingCompleted):
                emit(op='event', type='paired', device_id=event.device.device_id.hex(), name=event.device.name)
            elif isinstance(event, SessionOpened):
                emit(op='event', type='session', conn_id=event.conn_id, device_id=event.device_id.hex())
            elif isinstance(event, RemoteRequest):
                key = (event.conn_id, event.stream_id)
                streams[key] = event
                if not any(event.method == m and p.fullmatch(event.path) for m, p in ALLOWED):
                    answer(event.conn_id, event.stream_id, 403, {'error': 'not allowed remotely'})
                elif event.path == '/api/events':
                    connector.respond(event.conn_id, event.stream_id, 200,
                                      [('cache-control', 'no-store'), ('content-type', 'text/event-stream; charset=utf-8')])
                    connector.send_body(event.conn_id, event.stream_id, b'retry: 3000\ndata: 0\n\n')
                    sse.append(key)
                elif event.body_length == 0:
                    answer(event.conn_id, event.stream_id, 200, {'path': event.path, 'device': event.device_id.hex()})
                else:
                    bodies[key] = bytearray()
            elif isinstance(event, RemoteRequestData):
                key = (event.conn_id, event.stream_id)
                bodies[key] += event.data
                connector.ack(event.conn_id, event.stream_id, len(event.data))   # "forwarded" to the local service
                if event.end_stream:
                    body = bytes(bodies.pop(key))
                    request = streams.pop(key)
                    answer(event.conn_id, event.stream_id, 201 if request.path.endswith('/uploads') else 200,
                           {'bytes': len(body), 'sha256': hashlib.sha256(body).hexdigest(),
                            'content_type': dict(request.headers).get('content-type'),
                            'device': request.device_id.hex(), 'path': request.path})
            elif isinstance(event, RemoteStreamCancelled):
                key = (event.conn_id, event.stream_id)
                if key in sse:
                    sse.remove(key)
                emit(op='event', type='cancelled', stream_id=event.stream_id, code=event.code)
            elif isinstance(event, ConnectionEnded):
                sse[:] = [key for key in sse if key[0] != event.conn_id]
                emit(op='event', type='ended', conn_id=event.conn_id, code=event.code, by_peer=event.by_peer)

    emit(op='ready', agent_id=connector.agent_id.hex())
    for line in sys.stdin:
        message = json.loads(line)
        now = time.monotonic()
        if message['op'] == 'env':
            handle(connector.receive(base64.b64decode(message['data']), now))
        elif message['cmd'] == 'link_open':
            connector.link_opened()
        elif message['cmd'] == 'pair':
            emit(op='event', type='pairing', url=connector.create_pairing(now).url('https://relay.test'))
        elif message['cmd'] == 'sse':
            for conn_id, stream_id in sse:
                connector.send_body(conn_id, stream_id, ('data: %s\n\n' % message['data']).encode('utf-8'))
        elif message['cmd'] == 'confirm':
            emit(op='event', type='confirmed', ok=connector.confirm_pairing(message['attempt_id'], now))
            handle(connector.tick(now))
        elif message['cmd'] == 'reject':
            emit(op='event', type='rejected', ok=connector.reject_pairing(message['attempt_id']))
            handle(connector.tick(now))
        elif message['cmd'] == 'revoke':
            emit(op='event', type='revoked', removed=connector.revoke_device(bytes.fromhex(message['device_id'])))
        elif message['cmd'] == 'quit':
            break
        flush()
    return 0


if __name__ == '__main__':
    sys.exit(main())
