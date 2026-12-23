// The relay transport (web/src/net/relay.js), the connection manager (web/src/remote/connection.js) and the
// pairing flow (web/src/remote/pairing.js), end to end: the browser side runs here over fake WebSockets to a
// byte-forwarding fake relay, the computer side is the real Python agent core (tatai/remote) driven by the
// small program AGENT below (stdin/stdout JSON lines, like tests/relay_interop_agent.py, with a fake local
// service). Nothing touches the network or the real board.
// Needs a Python with `cryptography` (TATAI_TEST_PYTHON, else .venv/bin/python); skipped without one.

import test from 'node:test';
import assert from 'node:assert/strict';
import { spawn, spawnSync } from 'node:child_process';
import { existsSync } from 'node:fs';
import path from 'node:path';
import { createInterface } from 'node:readline';
import { fileURLToPath } from 'node:url';
import { gzipSync } from 'node:zlib';
import * as R from '../web/src/relay/index.js';
import { createRelayTransport, requestParts } from '../web/src/net/relay.js';
import { CLOSED, CONNECTING, OPEN, createNet } from '../web/src/net/transport.js';
import { RelayConnection } from '../web/src/remote/connection.js';
import { PairingFlow } from '../web/src/remote/pairing.js';
import { openLink } from '../web/src/remote/link.js';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const { ErrorCode, EnvelopeType } = R;
const SID = '01a13323-1f19-7ec2-af68-1fe2ce0cd6ae';
const PNG = Uint8Array.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a, 1, 2, 3, 4]);
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

async function until(predicate, what = 'condition', timeout = 15000) {
  const deadline = Date.now() + timeout;
  while (!(await predicate())) {
    if (Date.now() > deadline) throw new Error(`timed out waiting for ${what}`);
    await sleep(5);
  }
}

// ----- the computer: Python agent core + a fake local service --------------------------------------------

const AGENT = String.raw`
import base64, gzip, hashlib, json, sys, time
sys.path.insert(0, sys.argv[1])
config = json.loads(sys.argv[2])
from tatai.remote import crypto_available
if not crypto_available():
    print(json.dumps({'op': 'unavailable'}), flush=True); sys.exit(0)
from tatai.remote.agent import (AgentConnector, ConnectionEnded, MemoryDeviceRegistry, PairingCompleted,
    PairingConfirmationEnded, PairingConfirmationRequested, RemoteRequest, RemoteRequestData, RemoteStreamCancelled,
    SessionOpened)
from tatai.remote.constants import ErrorCode, SUPPORTED_VERSIONS
from tatai.remote.keys import Identity

connector = AgentConnector(Identity.generate(), MemoryDeviceRegistry(), 'relay.test', 'Test Mac',
                           versions=config.get('versions', SUPPORTED_VERSIONS),
                           confirmation_timeout=config.get('confirmation_timeout', 120))
bodies, streams, sse, held, seen = {}, {}, [], {}, []
hold_acks = [False]
summary_revision = 1

def emit(**m):
    sys.stdout.write(json.dumps(m, ensure_ascii=False) + '\n'); sys.stdout.flush()

def flush():
    for raw in connector.data_to_send():
        emit(op='env', data=base64.b64encode(raw).decode('ascii'))

def answer(c, s, status, payload, ctype='application/json'):
    body = payload if isinstance(payload, bytes) else json.dumps(payload).encode('utf-8')
    connector.respond(c, s, status, [('content-type', ctype), ('cache-control', 'no-store')])
    connector.send_body(c, s, body, end_stream=True)

def handle(events):
    for e in events:
        if isinstance(e, PairingConfirmationRequested):
            emit(op='event', type='confirm_request', attempt_id=e.attempt_id, name=e.device_name,
                 device_id=e.device_id.hex(), code=e.verification_code, display=e.display_code)
        elif isinstance(e, PairingConfirmationEnded):
            emit(op='event', type='confirm_ended', attempt_id=e.attempt_id, code=e.code)
        elif isinstance(e, PairingCompleted):
            emit(op='event', type='paired', device_id=e.device.device_id.hex(), name=e.device.name)
        elif isinstance(e, SessionOpened):
            emit(op='event', type='session', conn_id=e.conn_id)
        elif isinstance(e, RemoteRequest):
            key = (e.conn_id, e.stream_id)
            streams[key] = e
            seen.append({'method': e.method, 'path': e.path, 'headers': [list(h) for h in e.headers]})
            emit(op='event', type='request', method=e.method, path=e.path, headers=[list(h) for h in e.headers], stream_id=e.stream_id)
            if e.path == '/api/events':
                connector.respond(e.conn_id, e.stream_id, 200, [('content-type', 'text/event-stream; charset=utf-8')])
                connector.send_body(e.conn_id, e.stream_id, b'retry: 40\ndata: 0\n\n')
                sse.append(key)
            elif e.path == '/api/events-broken':
                answer(e.conn_id, e.stream_id, 502, {'error': 'no stream'})
            elif e.path == '/api/slow':
                pass
            elif e.path == '/api/slow-body':
                connector.respond(e.conn_id, e.stream_id, 200, [('content-type', 'application/json')])
            elif e.path == '/api/summary':
                headers = dict(e.headers)
                etag = '"summary-%d"' % summary_revision
                if headers.get('if-none-match') == etag:
                    connector.respond(e.conn_id, e.stream_id, 304, [('etag', etag), ('cache-control', 'no-store')], end_stream=True)
                else:
                    body = json.dumps({'revision': summary_revision}).encode('utf-8')
                    response_headers = [('etag', etag), ('content-type', 'application/json')]
                    if headers.get('accept-encoding') == 'gzip':
                        body = gzip.compress(body)
                        response_headers.append(('content-encoding', 'gzip'))
                    response_headers.append(('content-length', str(len(body))))
                    connector.respond(e.conn_id, e.stream_id, 200, response_headers)
                    connector.send_body(e.conn_id, e.stream_id, body, end_stream=True)
            elif e.path.startswith('/api/host-icons/codex.png'):
                answer(e.conn_id, e.stream_id, 200, bytes([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a, 1, 2, 3, 4]), 'image/png')
            elif e.path.startswith('/api/host-icons/'):
                answer(e.conn_id, e.stream_id, 404, {'error': 'no icon'})
            elif e.path == '/internal/claude-hooks':
                answer(e.conn_id, e.stream_id, 403, {'error': 'not allowed remotely'})
            elif e.body_length == 0:
                answer(e.conn_id, e.stream_id, 200, {'path': e.path, 'method': e.method, 'headers': [list(h) for h in e.headers]})
            else:
                bodies[key] = bytearray()
        elif isinstance(e, RemoteRequestData):
            key = (e.conn_id, e.stream_id)
            if key not in bodies:
                continue
            bodies[key] += e.data
            if hold_acks[0]:
                held[key] = held.get(key, 0) + len(e.data)
            else:
                connector.ack(e.conn_id, e.stream_id, len(e.data))
            if e.end_stream:
                body = bytes(bodies.pop(key)); r = streams.pop(key)
                answer(e.conn_id, e.stream_id, 201, {'bytes': len(body), 'sha256': hashlib.sha256(body).hexdigest(),
                       'headers': [list(h) for h in r.headers]})
        elif isinstance(e, RemoteStreamCancelled):
            key = (e.conn_id, e.stream_id)
            if key in sse: sse.remove(key)
            emit(op='event', type='cancelled', stream_id=e.stream_id, code=e.code)
        elif isinstance(e, ConnectionEnded):
            sse[:] = [k for k in sse if k[0] != e.conn_id]
            emit(op='event', type='ended', conn_id=e.conn_id, code=e.code, by_peer=e.by_peer)

emit(op='ready', agent_id=connector.agent_id.hex())
for line in sys.stdin:
    m = json.loads(line)
    now = time.monotonic()
    if m['op'] == 'env':
        handle(connector.receive(base64.b64decode(m['data']), now))
    elif m['cmd'] == 'link_open':
        connector.link_opened()
    elif m['cmd'] == 'link_closed':
        handle(connector.link_closed())
    elif m['cmd'] == 'pair':
        emit(op='event', type='pairing', url=connector.create_pairing(now).url('https://relay.test'))
    elif m['cmd'] == 'sse':
        for c, s in sse:
            connector.send_body(c, s, m['data'].encode('utf-8'))
    elif m['cmd'] == 'sse_end':
        for c, s in sse:
            connector.send_body(c, s, b'', end_stream=True)
        sse[:] = []
    elif m['cmd'] == 'advance_summary':
        summary_revision += 1
    elif m['cmd'] == 'hold_acks':
        hold_acks[0] = m['on']
        if not m['on']:
            for (c, s), n in held.items():
                connector.ack(c, s, n)
            held.clear()
        emit(op='event', type='holding', on=m['on'])
    elif m['cmd'] == 'confirm':
        emit(op='event', type='confirmed', ok=connector.confirm_pairing(m['attempt_id'], now))
        handle(connector.tick(now))
    elif m['cmd'] == 'reject':
        emit(op='event', type='rejected', ok=connector.reject_pairing(m['attempt_id']))
    elif m['cmd'] == 'expire':
        handle(connector.tick(now + m['seconds']))
        emit(op='event', type='expired')
    elif m['cmd'] == 'rekey':
        for conn in list(connector._conns.values()):
            if conn.phase == 'session':
                connector._end(conn, ErrorCode.REKEY, by_peer=False)
        emit(op='event', type='rekeyed')
    elif m['cmd'] == 'revoke':
        emit(op='event', type='revoked', removed=connector.revoke_device(bytes.fromhex(m['device_id'])))
    elif m['cmd'] == 'revoke_all':
        for d in list(connector.registry.list()):
            connector.revoke_device(d.device_id)
        emit(op='event', type='revoked_all')
    elif m['cmd'] == 'seen':
        emit(op='event', type='seen', requests=seen[-m.get('last', 50):])
    elif m['cmd'] == 'quit':
        break
    flush()
`;

const CLEAN_ENV = Object.fromEntries(Object.entries(process.env).filter(([name]) => ![
  'SESSION_BOARD_CLI_RUNNER', 'SESSION_BOARD_ROOT_SESSION', 'BOARD_DATA_DIR', 'BOARD_PORT', 'PLUGIN_DATA',
  'CLAUDECODE', 'CLAUDE_CODE_ENTRYPOINT', 'CLAUDE_EFFORT'].includes(name)));

function findPython() {
  for (const candidate of [process.env.TATAI_TEST_PYTHON, path.join(ROOT, '.venv/bin/python')].filter(Boolean)) {
    if (existsSync(candidate) && spawnSync(candidate, ['-c', 'import cryptography'], { env: CLEAN_ENV }).status === 0) return candidate;
  }
  return null;
}
const PYTHON = findPython();
const NO_PYTHON = PYTHON ? false : 'no Python with cryptography (set TATAI_TEST_PYTHON or create .venv)';

class Agent {
  constructor(config = {}) {
    this.proc = spawn(PYTHON, ['-u', '-c', AGENT, ROOT, JSON.stringify(config)], { cwd: ROOT, env: CLEAN_ENV, stdio: ['pipe', 'pipe', 'pipe'] });
    this.messages = [];
    this.waiters = [];
    this.stderr = '';
    this.onEnvelope = null;
    this.proc.stderr.on('data', (chunk) => { this.stderr += chunk; });
    createInterface({ input: this.proc.stdout }).on('line', (line) => this.#push(JSON.parse(line)));
  }

  #push(message) {
    if (message.op === 'env') return this.onEnvelope?.(new Uint8Array(Buffer.from(message.data, 'base64')));
    const index = this.waiters.findIndex((w) => w.match(message));
    if (index >= 0) this.waiters.splice(index, 1)[0].resolve(message);
    else this.messages.push(message);
  }

  next(match, timeout = 20000) {
    const index = this.messages.findIndex(match);
    if (index >= 0) return Promise.resolve(this.messages.splice(index, 1)[0]);
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => reject(new Error(`timed out waiting for the agent\n${this.stderr}`)), timeout);
      this.waiters.push({ match, resolve: (m) => { clearTimeout(timer); resolve(m); } });
    });
  }

  event(type, extra = () => true) { return this.next((m) => m.op === 'event' && m.type === type && extra(m)); }
  drop(type) { this.messages = this.messages.filter((m) => !(m.op === 'event' && m.type === type)); }
  send(message) { this.proc.stdin.write(`${JSON.stringify(message)}\n`); }
  sendEnvelope(bytes) { this.send({ op: 'env', data: Buffer.from(bytes).toString('base64') }); }
  cmd(cmd, extra = {}) { this.send({ op: 'cmd', cmd, ...extra }); }

  async stop() {
    this.cmd('quit');
    this.proc.stdin.end();
    await new Promise((resolve) => this.proc.once('exit', resolve));
  }
}

// ----- the relay: parses envelopes only, like the real one; WebSockets are in-memory fakes ---------------

class FakeRelay {
  #auth = null;

  constructor(agent, { maxDevices = 5 } = {}) {
    this.agent = agent;
    this.maxDevices = maxDevices;
    this.clients = new Map();
    this.nextConn = 1;
    this.agentOnline = false;
    this.unreachable = false;
    this.sockets = [];
    agent.onEnvelope = (bytes) => this.#fromAgent(bytes);
  }

  async startAgentLink() {
    this.agent.cmd('link_open');
    const nonce = R.randomBytes(32);
    const auth = new Promise((resolve) => { this.#auth = resolve; });
    this.agent.sendEnvelope(R.envelope.encodeChallenge(nonce));
    const message = await auth;
    this.agentId = await R.envelope.verifyRelayAuth('relay.test', nonce, message.agentPublic, message.signature);
    this.agent.sendEnvelope(R.envelope.encodeAgentReady(this.agentId, 8, this.maxDevices, R.MAX_ENVELOPE_SIZE, 0));
    this.agentOnline = true;
  }

  // The computer's link drops: every client gets ERROR(agent_offline) and is closed (specification 9.4).
  dropAgent() {
    this.agentOnline = false;
    this.agent.cmd('link_closed');
    for (const ws of [...this.clients.values()]) ws.relayClose(ErrorCode.AGENT_OFFLINE, true);
    this.clients.clear();
  }

  #fromAgent(bytes) {
    const message = R.envelope.parseEnvelope(bytes);
    const ws = this.clients.get(message.connId);
    if (message.type === EnvelopeType.AGENT_AUTH) this.#auth(message);
    else if (message.type === EnvelopeType.DATA) ws?.deliver(R.envelope.encodeClientData(message.payload));
    else if (message.type === EnvelopeType.CONN_CLOSE && ws) {
      this.clients.delete(ws.connId);
      ws.relayClose(message.code, false);
    }
  }

  fromClient(ws, bytes) {
    const message = R.envelope.parseEnvelope(bytes);
    if (message.type === EnvelopeType.CLIENT_OPEN) {
      if (!this.agentOnline || !R.constantTimeEqual(message.agentId, this.agentId)) return ws.relayClose(ErrorCode.AGENT_OFFLINE, true);
      ws.connId = this.nextConn++;
      this.clients.set(ws.connId, ws);
      this.agent.sendEnvelope(R.envelope.encodeConn(EnvelopeType.CONN_OPEN, ws.connId));
      ws.deliver(R.envelope.encodeClientOpened());
    } else if (message.type === EnvelopeType.CLIENT_DATA) {
      this.agent.sendEnvelope(R.envelope.encodeData(ws.connId, message.payload));
    } else if (message.type === EnvelopeType.PING) {
      ws.deliver(R.envelope.encodePing(EnvelopeType.PONG, message.payload));
    }
  }

  clientClosed(ws, code) {
    if (ws.connId !== null && this.clients.delete(ws.connId)) {
      const reported = code === 1000 ? 0 : code >= 4000 && code <= 4999 ? code - 4000 : 1;
      this.agent.sendEnvelope(R.envelope.encodeConn(EnvelopeType.CONN_CLOSED, ws.connId, reported));
    }
  }

  // A WebSocket class bound to this relay, as the browser's would be.
  get WebSocket() {
    const relay = this;
    return class FakeWebSocket {
      constructor(url) {
        this.url = url;
        this.connId = null;
        this.readyState = 0;
        this.binaryType = 'blob';
        relay.sockets.push(this);
        setImmediate(() => {
          if (relay.unreachable) return this.#closed(1006);
          this.readyState = 1;
          this.onopen?.({});
        });
      }

      send(bytes) {
        if (this.readyState !== 1) throw new Error('InvalidStateError');
        relay.fromClient(this, new Uint8Array(bytes));
      }

      close(code = 1000) {
        if (this.readyState >= 2) return;
        this.readyState = 2;
        relay.clientClosed(this, code);
        setImmediate(() => this.#closed(code));
      }

      deliver(bytes) {
        if (this.readyState !== 1) return;
        const copy = bytes.slice().buffer;
        setImmediate(() => { if (this.readyState === 1) this.onmessage?.({ data: copy }); });
      }

      // The relay ends this link: an ERROR envelope first when `withError`, then close code 4000 + code.
      relayClose(code, withError) {
        if (this.readyState >= 2) return;
        if (withError) this.deliver(R.envelope.encodeError(code));
        setImmediate(() => {
          if (this.readyState >= 2) return;
          this.readyState = 2;
          this.#closed(4000 + code);
        });
      }

      #closed(code) {
        this.readyState = 3;
        this.onclose?.({ code });
      }
    };
  }
}

// Pair `store` with the agent through the real pairing flow; the "user" confirms on the computer.
async function pairDevice(agent, relay, store, name = '测试手机') {
  agent.cmd('pair');
  const { url } = await agent.event('pairing');
  const flow = new PairingFlow({ fragment: url.slice(url.indexOf('#')), store, persist: async () => true,
    openLink: ({ store: s }) => openLink({ url: 'wss://relay.test/v1/client', store: s, WebSocket: relay.WebSocket }) });
  const started = flow.start(name);
  const request = await agent.event('confirm_request');
  await until(() => flow.state === 'confirm', 'the confirmation state');
  assert.equal(flow.view.display, request.display, 'the phone shows the code the computer shows');
  agent.cmd('confirm', { attempt_id: request.attempt_id });
  await started;
  assert.equal(flow.state, 'success');
  const paired = await agent.event('paired');
  return { record: flow.view.record, deviceId: paired.device_id };
}

function connectionFor(relay, store) {
  return new RelayConnection({ url: 'wss://relay.test/v1/client', store, WebSocket: relay.WebSocket, random: () => 0.5 });
}

const states = (connection) => {
  const seen = [];
  connection.subscribe((s) => seen.push(`${s.state}:${s.reason ?? ''}`));
  return seen;
};

// ----- unit: request translation ---------------------------------------------------------------------------

test('requests carry only the whitelisted headers, with fetch-like bodies and errors', () => {
  const parts = requestParts('/api/sessions/x/followup', {
    method: 'post', headers: { 'Content-Type': 'application/json', Authorization: 'secret', Cookie: 'a=b', 'X-Board-Token': 't', Accept: 'application/json' },
    body: '{"a":1}', cache: 'no-store', credentials: 'include',
  });
  assert.equal(parts.method, 'POST');
  assert.deepEqual(parts.headers, [['content-type', 'application/json'], ['accept', 'application/json']]);
  assert.deepEqual([...parts.body], [...new TextEncoder().encode('{"a":1}')]);
  assert.deepEqual(requestParts('/api/x', { method: 'POST', body: 'hi' }).headers, [['content-type', 'text/plain;charset=UTF-8']]);
  const blob = new Blob([PNG], { type: 'image/png' });
  assert.deepEqual(requestParts('/api/x', { method: 'POST', body: blob }).headers, [['content-type', 'image/png']]);
  assert.equal(requestParts('/api/x', { method: 'POST', body: blob }).body, blob, 'a Blob is streamed, not copied');
  const headers = new Headers([['Last-Event-ID', '7'], ['Origin', 'x']]);
  assert.deepEqual(requestParts('/api/events', { headers }).headers, [['last-event-id', '7']]);
  assert.deepEqual(requestParts('/api/x', {}).headers, []);
  for (const bad of ['api/x', 'https://evil.example/api', '/api/x#frag', '/api/é', '']) assert.throws(() => requestParts(bad, {}), TypeError, bad);
  assert.throws(() => requestParts('/api/x', { method: 'DELETE' }), TypeError);
  assert.throws(() => requestParts('/api/x', { method: 'GET', body: 'x' }), TypeError);
  assert.throws(() => requestParts('/api/x', { method: 'POST', body: { a: 1 } }), TypeError);
});

function stubTransport(request) {
  const client = {version: 2, request};
  const connection = {status: {maxStreams: 32}, whenConnected: async () => client};
  return createRelayTransport({connection, document: null});
}

test('gzip decoding enforces the uncompressed response size limit', async (t) => {
  const zipped = gzipSync(Buffer.alloc(R.MAX_RESPONSE_BODY + 1));
  const transport = stubTransport(async () => ({
    status: 200,
    headers: [['content-encoding', 'gzip']],
    body: [zipped],
  }));
  t.after(() => transport.dispose());
  const response = await transport.request('/api/sessions');
  await assert.rejects(response.arrayBuffer(), (err) => err instanceof TypeError
    && err.cause instanceof RangeError && /exceeds the size limit/.test(err.cause.message));
});

test('ETag cache bounds, instance isolation and ownership of returned bytes', async (t) => {
  const enc = new TextEncoder();
  const payload = enc.encode('{"latest":true}');
  const request = async ({path, headers}) => {
    const etag = '"same"';
    const cached = new Map(headers).get('if-none-match') === etag;
    const body = path.startsWith('/api/large/')
      ? enc.encode(JSON.stringify('x'.repeat(Number(path.split('/').at(-1)) - 2)))
      : payload;
    return {
      status: cached ? 304 : 200,
      headers: cached ? [['etag', etag]] : [['etag', etag], ['content-type', 'application/json']],
      body: cached ? [] : [body],
    };
  };
  const conditionals = [];
  const transport = stubTransport((parts) => {
    conditionals.push(new Map(parts.headers).has('if-none-match'));
    return request(parts);
  });
  t.after(() => transport.dispose());
  const fetchBytes = async (path) => (await transport.request(path)).arrayBuffer();
  for (let i = 0; i < 64; i++) await fetchBytes(`/api/item/${i}`);
  new Uint8Array(await fetchBytes('/api/item/0')).fill(0);
  assert.equal(conditionals.at(-1), true);
  await fetchBytes('/api/item/new');
  assert.deepEqual(await (await transport.request('/api/item/0')).json(), {latest: true});
  assert.equal(conditionals.at(-1), true);
  await fetchBytes('/api/item/1');
  assert.equal(conditionals.at(-1), false);

  for (const size of [2800000, 2800001, 2800002]) await fetchBytes(`/api/large/${size}`);
  await fetchBytes('/api/large/2800002');
  assert.equal(conditionals.at(-1), true);
  await fetchBytes('/api/large/2800000');
  assert.equal(conditionals.at(-1), false);
  await fetchBytes('/api/large/4194305');
  await fetchBytes('/api/large/4194305');
  assert.equal(conditionals.at(-1), false);

  const second = stubTransport((parts) => {
    assert.equal(new Map(parts.headers).has('if-none-match'), false);
    return request(parts);
  });
  t.after(() => second.dispose());
  await (await second.request('/api/large/2800000')).arrayBuffer();
  transport.dispose();
  await fetchBytes('/api/large/2800000');
  assert.equal(conditionals.at(-1), false);
});


test('large JSON ETags cache decompressed bodies through 4 MiB and reject larger ones', async (t) => {
  for (const [size, cached] of [[2258944, true], [4 * 1024 * 1024, true], [4 * 1024 * 1024 + 1, false]]) {
    const payload = new TextEncoder().encode(JSON.stringify('x'.repeat(size - 2)));
    const zipped = gzipSync(payload);
    assert.ok(zipped.length < 2 * 1024 * 1024, 'compressed size cannot bypass the decompressed cap');
    const validators = [];
    const transport = stubTransport(async ({headers}) => {
      const validator = new Map(headers).get('if-none-match');
      validators.push(validator);
      return validator
        ? {status: 304, headers: [['etag', '"large"']], body: []}
        : {status: 200, headers: [['etag', '"large"'], ['content-type', 'application/json'],
            ['content-encoding', 'gzip']], body: [zipped]};
    });
    t.after(() => transport.dispose());
    for (let i = 0; i < 2; i++) {
      const response = await transport.request('/api/large');
      assert.equal(response.status, 200);
      assert.deepEqual(new Uint8Array(await response.arrayBuffer()), payload);
    }
    assert.deepEqual(validators, [undefined, cached ? '"large"' : undefined]);
  }
});

function etagSessionTransport(t) {
  const requests = [];
  const listeners = new Set();
  const makeClient = (etag, version = 2) => ({
    version,
    async request({headers}) {
      const validator = new Map(headers).get('if-none-match');
      requests.push(validator);
      if (validator === etag) return {status: 304, headers: [['etag', etag]], body: []};
      return {
        status: 200,
        headers: [['etag', etag], ['content-type', 'application/json']],
        body: [new TextEncoder().encode(JSON.stringify({etag}))],
      };
    },
  });
  const connection = {
    agentId: 'same-computer',
    status: {state: 'connected', session: 1, maxStreams: 1, canChat: false, terminal: false},
    client: makeClient('"old"'),
    whenConnected: async () => connection.client,
    subscribe(listener) {
      listeners.add(listener);
      return () => listeners.delete(listener);
    },
  };
  const transport = createRelayTransport({connection, document: null});
  t.after(() => transport.dispose());
  return {
    connection, makeClient, requests, transport, listeners,
    changeStatus(changes) {
      connection.status = {...connection.status, ...changes};
      for (const listener of listeners) listener(connection.status);
    },
    async fetchSummary() { return (await transport.request('/api/summary')).json(); },
  };
}

test('ETag revalidation survives same-computer disconnect, rekey and a v2 client replacement', async (t) => {
  const f = etagSessionTransport(t);
  await f.fetchSummary();
  f.changeStatus({agentOnline: true});
  const assertRevalidated = async () => {
    const response = await f.transport.request('/api/summary');
    assert.equal(f.requests.at(-1), '"old"');
    assert.equal(response.status, 200, 'the stub returned 304 and the transport served its cached JSON');
    assert.deepEqual(await response.json(), {etag: '"old"'});
  };
  await assertRevalidated();

  f.connection.client = null;
  f.changeStatus({state: 'waiting', reason: 'interrupted', protocolVersion: 1});
  f.changeStatus({state: 'connecting'});
  f.connection.client = f.makeClient('"old"');
  f.changeStatus({state: 'connected', session: 2, protocolVersion: 2});
  await assertRevalidated();

  f.connection.client = null;
  f.changeStatus({state: 'waiting', reason: 'rekey', protocolVersion: 1});
  f.changeStatus({state: 'connecting'});
  f.connection.client = f.makeClient('"old"');
  f.changeStatus({state: 'connected', session: 3, protocolVersion: 2});
  await assertRevalidated();

  f.connection.client = f.makeClient('"old"');
  await assertRevalidated();
});

test('ETag validators clear on a v1 downgrade, terminal status, computer or permission change, and disposal', async (t) => {
  const changes = {
    'v1 downgrade': (f) => {
      f.connection.client = f.makeClient('"old"', 1);
      f.changeStatus({session: 2});
      f.connection.client = f.makeClient('"old"');
      f.changeStatus({session: 3});
    },
    'terminal status': (f) => {
      f.changeStatus({state: 'stopped', terminal: true});
      f.changeStatus({state: 'connected', terminal: false});
    },
    'computer change': (f) => {
      f.connection.agentId = 'different-computer';
      f.changeStatus({state: 'connecting'});
      f.changeStatus({state: 'connected'});
    },
    'permission change': (f) => {
      f.changeStatus({canChat: true});
      f.changeStatus({canChat: false});
    },
    'disposal': (f) => {
      f.transport.dispose();
      assert.equal(f.listeners.size, 0);
    },
  };
  for (const [name, invalidate] of Object.entries(changes)) {
    await t.test(name, async (subtest) => {
      const f = etagSessionTransport(subtest);
      await f.fetchSummary();
      await f.fetchSummary();
      assert.equal(f.requests.at(-1), '"old"');
      invalidate(f);
      await f.fetchSummary();
      assert.equal(f.requests.at(-1), undefined);
      await f.fetchSummary();
      assert.equal(f.requests.at(-1), name === 'disposal' ? undefined : '"old"');
    });
  }
});

test('late responses and queued streams from the old relay session cannot overwrite the new ETag', async (t) => {
  const f = etagSessionTransport(t);
  let finishBody;
  const pendingBody = new Promise((resolve) => { finishBody = resolve; });
  const oldClient = f.connection.client;
  await f.fetchSummary();
  oldClient.request = async ({headers}) => {
    f.requests.push(new Map(headers).get('if-none-match'));
    return {
      status: 200,
      headers: [['etag', '"late"'], ['content-type', 'application/json']],
      body: (async function* () {
        await pendingBody;
        yield new TextEncoder().encode('{"old":true}');
      })(),
    };
  };
  const oldResponse = await f.transport.request('/api/summary');
  const queued = f.fetchSummary();
  await new Promise(setImmediate);
  assert.deepEqual(f.requests, [undefined, '"old"'], 'the second old request is waiting for a stream slot');

  f.connection.client = null;
  f.changeStatus({state: 'waiting'});
  f.connection.client = f.makeClient('"new"');
  f.changeStatus({state: 'connected', session: 2});
  assert.deepEqual(await f.fetchSummary(), {etag: '"new"'});
  assert.equal(f.requests.at(-1), '"old"', 'the replacement may revalidate the retained entry');

  finishBody();
  assert.deepEqual(await oldResponse.json(), {old: true});
  await queued;
  assert.equal(f.requests.at(-1), undefined, 'the retired client cannot read the new validator');
  assert.deepEqual(await f.fetchSummary(), {etag: '"new"'});
  assert.equal(f.requests.at(-1), '"new"', 'the current cache survives both old responses');
});

test('a late 304 from the old relay session cannot replay the retained body', async (t) => {
  const f = etagSessionTransport(t);
  await f.fetchSummary();
  const oldClient = f.connection.client;
  const request = oldClient.request;
  let finishHead;
  const pendingHead = new Promise((resolve) => { finishHead = resolve; });
  oldClient.request = async (parts) => {
    const response = await request(parts);
    await pendingHead;
    return response;
  };
  const pending = f.transport.request('/api/summary');
  await new Promise(setImmediate);
  assert.equal(f.requests.at(-1), '"old"');

  f.connection.client = f.makeClient('"old"');
  f.changeStatus({session: 2});
  assert.deepEqual(await f.fetchSummary(), {etag: '"old"'});
  finishHead();
  const response = await pending;
  assert.equal(response.status, 304);
  assert.equal(await response.text(), '');
});

// ----- interop --------------------------------------------------------------------------------------------

test('a v1 agent receives neither automatic nor explicitly supplied v2 headers', { skip: NO_PYTHON, timeout: 30000 }, async (t) => {
  const agent = new Agent({ versions: [1] });
  t.after(() => agent.stop());
  assert.equal((await agent.next((m) => m.op === 'ready')).op, 'ready');
  const relay = new FakeRelay(agent);
  await relay.startAgentLink();
  const store = new R.MemoryKeyStore();
  const { record } = await pairDevice(agent, relay, store);
  const connection = connectionFor(relay, store);
  const transport = createRelayTransport({ connection, document: null });
  t.after(() => { connection.stop(); transport.dispose(); });
  connection.start(record.agentId);
  const result = await transport.request('/api/sessions', {
    headers: { Accept: 'application/json', 'Accept-Encoding': 'gzip', 'If-None-Match': '"old"' },
  });
  assert.equal(connection.status.protocolVersion, 1);
  assert.deepEqual((await result.json()).headers, [['accept', 'application/json']]);
  const automatic = await transport.request('/api/sessions');
  assert.deepEqual((await automatic.json()).headers, []);
});

test('relay transport end to end: responses, abort, uploads, event streams, images, rekey, offline, revocation', { skip: NO_PYTHON, timeout: 180000 }, async (t) => {
  const agent = new Agent();
  t.after(() => agent.stop());
  assert.equal((await agent.next((m) => m.op === 'ready' || m.op === 'unavailable')).op, 'ready');
  const relay = new FakeRelay(agent);
  await relay.startAgentLink();
  const store = new R.MemoryKeyStore();
  const { record, deviceId } = await pairDevice(agent, relay, store);
  assert.equal(record.agentName, 'Test Mac');

  const connection = connectionFor(relay, store);
  const seen = states(connection);
  const transport = createRelayTransport({ connection, document: null });
  const net = createNet(transport);
  t.after(() => { connection.stop(); transport.dispose(); });
  assert.equal(net.canStream(), true, 'events can be opened before the connection is up');
  const early = net.request('/api/sessions', { cache: 'no-store' });   // waits for the connection
  connection.start(record.agentId);
  const first = await early;
  assert.equal(connection.status.state, 'connected');
  assert.equal(connection.status.protocolVersion, 2);
  assert.deepEqual([connection.status.agentOnline, connection.status.agentName, connection.status.session], [true, 'Test Mac', 1]);
  assert.deepEqual(seen.slice(0, 2), ['connecting:', 'connected:']);

  await t.test('Response members the page uses, and the usual rest', async () => {
    assert.equal(first.ok, true);
    assert.equal(first.status, 200);
    assert.equal(first.statusText, 'OK');
    assert.equal(first.headers.get('Content-Type'), 'application/json');
    assert.equal(first.headers.get('content-type'), 'application/json');
    assert.equal(first.headers.has('Cache-Control'), true);
    assert.equal(first.headers.get('set-cookie'), null);
    assert.equal(first.bodyUsed, false);
    const data = await first.json();
    assert.deepEqual([data.path, data.method], ['/api/sessions', 'GET']);
    assert.equal(first.bodyUsed, true);
    await assert.rejects(first.text(), TypeError, 'a body is read once');
    const text = await (await net.request('/api/models')).text();
    assert.equal(JSON.parse(text).path, '/api/models');
    const denied = await net.request('/internal/claude-hooks');
    assert.deepEqual([denied.ok, denied.status, denied.statusText], [false, 403, 'Forbidden']);
    const blob = await (await net.request('/api/host-icons/codex.png')).blob();
    assert.equal(blob.type, 'image/png');
    assert.deepEqual([...new Uint8Array(await blob.arrayBuffer())], [...PNG]);
    const buffer = await (await net.request('/api/host-icons/codex.png')).arrayBuffer();
    assert.equal(buffer.byteLength, PNG.length);
    const streamed = await net.request('/api/models');
    const reader = streamed.body.getReader();
    const chunk = await reader.read();
    assert.equal(JSON.parse(new TextDecoder().decode(chunk.value)).path, '/api/models');
    assert.equal((await reader.read()).done, true);
    assert.equal(streamed.url, '/api/models');
  });

  await t.test('only whitelisted request headers reach the computer', async () => {
    const echo = await (await net.request(`/api/sessions/${SID}/followup`, {
      method: 'POST', headers: { 'Content-Type': 'application/json', 'X-Board-Token': 'secret', Authorization: 'Bearer x', Cookie: 'c=1' },
      body: JSON.stringify({ prompt: '你好' }),
    })).json();
    assert.deepEqual(echo.headers, [['content-type', 'application/json'], ['accept-encoding', 'gzip']]);
    assert.equal(echo.bytes, new TextEncoder().encode(JSON.stringify({ prompt: '你好' })).length);
  });

  await t.test('v2 gzip and ETag revalidation preserve the latest JSON and explicit 304 responses', async () => {
    const request = () => agent.event('request', (event) => event.path === '/api/summary');
    const initial = await net.request('/api/summary');
    assert.deepEqual((await request()).headers, [['accept-encoding', 'gzip']]);
    assert.equal(initial.headers.get('content-encoding'), null);
    assert.equal(initial.headers.get('content-length'), null);
    assert.deepEqual(await initial.json(), { revision: 1 });

    const unchanged = await net.request('/api/summary');
    assert.deepEqual((await request()).headers, [['accept-encoding', 'gzip'], ['if-none-match', '"summary-1"']]);
    assert.deepEqual([unchanged.status, unchanged.statusText], [200, 'OK']);
    assert.equal(unchanged.headers.get('content-type'), 'application/json');
    assert.equal(unchanged.headers.get('cache-control'), 'no-store');
    assert.deepEqual(await unchanged.json(), { revision: 1 });

    agent.cmd('advance_summary');
    const changed = await net.request('/api/summary');
    assert.deepEqual((await request()).headers, [['accept-encoding', 'gzip'], ['if-none-match', '"summary-1"']]);
    assert.equal(changed.headers.get('etag'), '"summary-2"');
    assert.deepEqual(await changed.json(), { revision: 2 });

    const explicit = await net.request('/api/summary', {
      headers: { 'If-None-Match': '"summary-2"', 'Accept-Encoding': 'identity' },
    });
    assert.deepEqual((await request()).headers, [['if-none-match', '"summary-2"'], ['accept-encoding', 'identity']]);
    assert.deepEqual([explicit.ok, explicit.status, explicit.statusText], [false, 304, 'Not Modified']);
    assert.equal(await explicit.text(), '');
  });

  await t.test('AbortSignal: before the head, during the body, and already aborted', async () => {
    const controller = new AbortController();
    const pending = net.request('/api/slow', { signal: controller.signal });
    await agent.event('request', (m) => m.path === '/api/slow');
    controller.abort();
    await assert.rejects(pending, (err) => err.name === 'AbortError');
    assert.equal((await agent.event('cancelled')).code, ErrorCode.CANCELLED);
    const during = new AbortController();
    const head = await net.request('/api/slow-body', { signal: during.signal });
    assert.equal(head.status, 200, 'the head arrived');
    const body = head.text();
    during.abort();
    await assert.rejects(body, (err) => err.name === 'AbortError');
    assert.equal((await agent.event('cancelled')).code, ErrorCode.CANCELLED);
    const done = new AbortController();
    done.abort();
    await assert.rejects(net.request('/api/sessions', { signal: done.signal }), (err) => err.name === 'AbortError');
    // fetchBoardJson's deadline: a timeout reason is passed through.
    const timed = new AbortController();
    const slow = net.request('/api/slow', { signal: timed.signal });
    await agent.event('request', (m) => m.path === '/api/slow');
    timed.abort(new DOMException('deadline', 'TimeoutError'));
    await assert.rejects(slow, (err) => err.name === 'TimeoutError');
  });

  await t.test('more concurrent requests than max_streams wait their turn; unread bodies free their stream', async () => {
    const responses = await Promise.all(Array.from({ length: 45 }, (_, i) => net.request(`/api/sessions?n=${i}`)));
    assert.ok(responses.every((r) => r.ok));
    // None of those bodies was read; a further round still gets through.
    assert.ok((await Promise.all(Array.from({ length: 40 }, () => net.request('/api/models')))).every((r) => r.status === 200));
  });

  await t.test('an 8 MiB upload is streamed in slices under flow control', async () => {
    const bytes = new Uint8Array(R.MAX_REQUEST_BODY);
    for (let i = 0; i < bytes.length; i += 65536) crypto.getRandomValues(bytes.subarray(i, i + 65536));
    let read = 0;
    class CountingBlob extends Blob {
      slice(start, end, type) { read = Math.max(read, end); return super.slice(start, end, type); }
    }
    const file = new CountingBlob([bytes], { type: 'image/png' });
    agent.cmd('hold_acks', { on: true });
    await agent.event('holding');
    const upload = net.upload(`/api/drafts/${SID}/uploads`, file, 'image/png');
    await sleep(400);
    // Without credit the computer has 256 KiB (the stream window) and the browser stops reading at the high-water mark.
    assert.ok(read > 0 && read <= 2 * 1024 * 1024, `read ${read} bytes of the file while the window was closed`);
    agent.cmd('hold_acks', { on: false });
    const response = await upload;
    assert.equal(response.status, 201);
    const stored = await response.json();
    assert.deepEqual([stored.bytes, stored.sha256, stored.headers], [
      bytes.length, R.toHex(await R.sha256(bytes)), [['content-type', 'image/png'], ['accept-encoding', 'gzip']],
    ]);
    assert.equal(read, bytes.length);
  });

  let events;
  const received = [];
  const errors = [];
  let opens = 0;
  await t.test('event stream: EventSource members, parsing, reopening after the stream ends', async () => {
    events = net.events('/api/events');
    assert.equal(events.readyState, CONNECTING);
    assert.equal(events.url, '/api/events');
    events.onopen = () => { opens++; };
    events.onmessage = (e) => received.push(e.data);
    events.onerror = () => errors.push(events.readyState);
    const named = [];
    events.addEventListener('ping', (e) => named.push(e.data));
    await until(() => received.length === 1, 'the first event');
    assert.deepEqual([events.readyState, opens, received[0]], [OPEN, 1, '0']);
    const request = await agent.event('request', (m) => m.path === '/api/events');
    assert.deepEqual(request.headers, [['accept', 'text/event-stream']]);
    agent.cmd('sse', { data: 'id: 7\ndata: one\ndata: two\n\n: comment\r\nevent: ping\r\ndata: p\r\n\r\ndata: spl' });
    agent.cmd('sse', { data: 'it\n\n' });
    await until(() => received.length === 3 && named.length === 1, 'three events');
    assert.deepEqual(received, ['0', 'one\ntwo', 'split']);
    assert.deepEqual(named, ['p'], 'named events go to addEventListener, not onmessage');
    // The board ends the stream (every 300 s): error with readyState CONNECTING, then the stream reopens by itself.
    agent.cmd('sse_end');
    await until(() => errors.length === 1, 'the error event');
    assert.equal(errors[0], CONNECTING);
    const reopened = await agent.event('request', (m) => m.path === '/api/events');
    assert.deepEqual(reopened.headers, [['accept', 'text/event-stream'], ['last-event-id', '7']]);
    await until(() => opens === 2 && received.length === 4, 'the reopened stream');
    assert.equal(events.readyState, OPEN);
  });

  await t.test('images: blob addresses, fetched once, failures look like a 404', async () => {
    const shown = {};
    const url = await net.image('/api/host-icons/codex.png', (u) => { shown.src = u; });
    assert.match(url, /^blob:/);
    assert.equal(shown.src, url);
    const again = {};
    net.image('/api/host-icons/codex.png', (u) => { again.src = u; });
    assert.equal(again.src, url, 'a cached address is applied synchronously');
    const bytes = new Uint8Array(await (await fetch(url)).arrayBuffer());
    assert.deepEqual([...bytes], [...PNG]);
    agent.drop('request');
    agent.cmd('seen', { last: 200 });
    const before = (await agent.event('seen')).requests.filter((r) => r.path.startsWith('/api/host-icons/codex')).length;
    const missing = await net.image('/api/host-icons/antigravity.png', () => {});
    assert.equal(missing, transport.images.broken());
    assert.equal((await (await fetch(missing)).arrayBuffer()).byteLength, 0, 'an empty image: <img> fires error');
    assert.equal(await net.image('https://example.com/a.png', () => {}), transport.images.broken());
    assert.equal(await net.image('data:image/png;base64,AA', () => {}), 'data:image/png;base64,AA');
    agent.cmd('seen', { last: 200 });
    const after = (await agent.event('seen')).requests;
    assert.equal(after.filter((r) => r.path.startsWith('/api/host-icons/codex')).length, before, 'not fetched again');
    assert.equal(after.some((r) => r.path.includes('example.com')), false, 'third-party images are never requested');
  });

  await t.test('rekey rebuilds the session, reopens the event stream and revalidates cached JSON', async () => {
    const session = connection.status.session;
    const errorsBefore = errors.length, opensBefore = opens;
    agent.cmd('rekey');
    await until(() => connection.status.session === session + 1, 'the new session');
    assert.ok(seen.includes('waiting:rekey'));
    await until(() => opens === opensBefore + 1 && events.readyState === OPEN, 'the event stream on the new session');
    assert.equal(errors.length, errorsBefore + 1, 'one error event for the lost stream');
    assert.equal((await net.request('/api/sessions')).status, 200);
    const summary = await net.request('/api/summary');
    const request = await agent.event('request', (event) => event.path === '/api/summary');
    assert.equal(new Map(request.headers).get('if-none-match'), '"summary-2"');
    assert.equal(summary.status, 200);
    assert.deepEqual(await summary.json(), {revision: 2});
  });

  await t.test('computer offline: fast failures, CONNECTING event stream, recovery', async () => {
    relay.dropAgent();
    await until(() => connection.status.reason === 'offline', 'the offline state');
    assert.equal(connection.status.agentOnline, false);
    assert.equal(events.readyState, CONNECTING, 'the stream keeps trying, as EventSource does on network errors');
    await assert.rejects(net.request('/api/sessions'), (err) => err instanceof TypeError && err.message === 'Failed to fetch');
    await relay.startAgentLink();
    connection.nudge();
    await until(() => connection.status.state === 'connected', 'the reconnection', 30000);
    await until(() => events.readyState === OPEN, 'the event stream back');
    assert.equal((await net.request('/api/sessions')).ok, true);
  });

  await t.test('relay unreachable', async () => {
    relay.unreachable = true;
    relay.dropAgent();
    await until(() => connection.status.state === 'waiting', 'a failure');
    connection.nudge();
    await until(() => connection.status.reason === 'unreachable' && connection.status.state === 'waiting', 'the unreachable state');
    assert.equal(connection.status.agentOnline, null, 'unknown whether the computer is online');
    await assert.rejects(net.request('/api/sessions'), TypeError);
    relay.unreachable = false;
    await relay.startAgentLink();
    connection.nudge();
    await until(() => connection.status.state === 'connected', 'the reconnection', 30000);
  });

  await t.test('revocation: authenticated close, the record is deleted, everything stops', async () => {
    await until(() => events.readyState === OPEN, 'the event stream');
    let closedErrors = 0;
    events.onerror = () => { if (events.readyState === CLOSED) closedErrors++; };
    agent.cmd('revoke', { device_id: deviceId });
    await until(() => connection.status.terminal, 'the terminal state');
    assert.deepEqual([connection.status.reason, connection.status.code], ['revoked', ErrorCode.REVOKED]);
    assert.equal(await store.get(record.agentId), null, 'the local record is gone');
    await until(() => events.readyState === CLOSED, 'the closed event stream');
    assert.equal(closedErrors, 1);
    assert.equal(net.canStream(), false);
    await assert.rejects(net.request('/api/sessions'), TypeError);
  });

  await t.test('a device the computer no longer knows gets device_not_recognized and is cleared', async () => {
    await store.put(record);
    const again = connectionFor(relay, store);
    again.start(record.agentId);
    await until(() => again.status.terminal, 'the refusal');
    assert.deepEqual([again.status.reason, again.status.code], ['revoked', ErrorCode.DEVICE_NOT_RECOGNIZED]);
    assert.equal(await store.get(record.agentId), null);
  });

  await t.test('a record whose key is gone is cleared without connecting', async () => {
    await store.put(record);
    const broken = { ...record, devicePrivateKey: null };
    const fake = { get: async () => broken, delete: async (id) => store.delete(id), put: async () => {}, list: async () => [broken] };
    const sockets = relay.sockets.length;
    const lost = new RelayConnection({ url: 'wss://relay.test/v1/client', store: fake, WebSocket: relay.WebSocket });
    lost.start(record.agentId);
    await until(() => lost.status.terminal, 'the key-lost state');
    assert.equal(lost.status.reason, 'keyLost');
    assert.equal(await store.get(record.agentId), null);
    assert.equal(relay.sockets.length, sockets, 'no connection was attempted');
    const none = new RelayConnection({ url: 'wss://relay.test/v1/client', store: new R.MemoryKeyStore(), WebSocket: relay.WebSocket });
    none.start(record.agentId);
    await until(() => none.status.terminal, 'the unpaired state');
    assert.equal(none.status.reason, 'unpaired');
  });
});

test('pairing outcomes on the phone', { skip: NO_PYTHON, timeout: 120000 }, async (t) => {
  const agent = new Agent();
  t.after(() => agent.stop());
  assert.equal((await agent.next((m) => m.op === 'ready')).op, 'ready');
  const relay = new FakeRelay(agent, { maxDevices: 2 });
  await relay.startAgentLink();
  const store = new R.MemoryKeyStore();
  const flowFor = (url) => new PairingFlow({
    fragment: url.slice(url.indexOf('#')), store, persist: async () => false,
    openLink: ({ store: s }) => openLink({ url: 'wss://relay.test/v1/client', store: s, WebSocket: relay.WebSocket }),
  });
  const offer = async () => { agent.cmd('pair'); return (await agent.event('pairing')).url; };
  const waitConfirm = async (flow) => {
    const request = await agent.event('confirm_request');
    await until(() => flow.state === 'confirm', 'the confirmation state');
    return request;
  };
  const outcome = (flow) => [flow.state, flow.view.outcome?.key, flow.view.outcome?.retry];

  await t.test('rejected on the computer, then the same QR code still works', async () => {
    const url = await offer();
    const flow = flowFor(url);
    const states = [];
    flow.subscribe((s) => states.push(s));
    const run = flow.start('甲的手机');
    const request = await waitConfirm(flow);
    assert.equal(flow.view.display, request.display);
    assert.equal(flow.view.timeoutSeconds, 120);
    assert.ok(flow.remaining() > 118 && flow.remaining() <= 120);
    agent.cmd('reject', { attempt_id: request.attempt_id });
    await run;
    assert.deepEqual(outcome(flow), ['failed', 'pairing_rejected', true]);
    assert.equal(flow.view.outcome.title, '电脑端拒绝了这次配对');
    assert.deepEqual(states, ['connecting', 'confirm', 'failed']);
    const retry = flow.start('甲的手机');
    agent.cmd('confirm', { attempt_id: (await waitConfirm(flow)).attempt_id });
    await retry;
    assert.equal(flow.state, 'success');
    assert.equal(flow.view.persisted, false);
    assert.ok(await store.get(flow.view.record.agentId));
  });

  await t.test('a used QR code is no longer valid', async () => {
    const url = await offer();
    const first = flowFor(url);
    const run = first.start('乙');
    agent.cmd('confirm', { attempt_id: (await waitConfirm(first)).attempt_id });
    await run;
    const again = flowFor(url);
    await again.start('丙');
    assert.deepEqual(outcome(again), ['failed', 'pairing_invalid', false]);
    assert.equal(again.view.outcome.title, '二维码已失效，请在电脑上刷新');
  });

  await t.test('the device limit', async () => {
    const flow = flowFor(await offer());
    await flow.start('丁');
    assert.deepEqual(outcome(flow), ['failed', 'device_limit', false]);
  });

  const freeSlots = async () => { agent.cmd('revoke_all'); await agent.event('revoked_all'); };

  await t.test('two phones on one QR code: the confirmed one wins, the other is superseded', async () => {
    await freeSlots();
    const url = await offer();
    const a = flowFor(url), b = flowFor(url);
    const runA = a.start('戊'), firstRequest = await waitConfirm(a);
    const runB = b.start('己'), secondRequest = await waitConfirm(b);
    assert.notEqual(firstRequest.attempt_id, secondRequest.attempt_id);
    assert.equal(b.view.display, secondRequest.display, 'each phone shows the code of its own attempt');
    agent.cmd('confirm', { attempt_id: firstRequest.attempt_id });
    await Promise.all([runA, runB]);
    assert.equal(a.state, 'success');
    assert.deepEqual(outcome(b), ['failed', 'pairing_superseded', false]);
  });

  await t.test('a new QR code on the computer ends the waiting request', async () => {
    await freeSlots();
    const flow = flowFor(await offer());
    const run = flow.start('庚');
    await waitConfirm(flow);
    agent.cmd('pair');
    await agent.event('pairing');
    await run;
    assert.deepEqual(outcome(flow), ['failed', 'pairing_invalid', false]);
  });

  await t.test('nobody confirms in time', async () => {
    const flow = flowFor(await offer());
    const run = flow.start('辛');
    await waitConfirm(flow);
    agent.cmd('expire', { seconds: 121 });
    await run;
    assert.deepEqual(outcome(flow), ['failed', 'pairing_unconfirmed', true]);
    assert.equal(flow.view.outcome.title, '未在电脑上确认');
  });

  await t.test('cancelled on the phone while waiting', async () => {
    const flow = flowFor(await offer());
    const run = flow.start('壬');
    const request = await waitConfirm(flow);
    flow.cancel();
    await run;
    assert.deepEqual(outcome(flow), ['failed', 'cancelled', true]);
    assert.equal((await agent.event('confirm_ended', (m) => m.attempt_id === request.attempt_id)).code, ErrorCode.CANCELLED);
  });

  await t.test('computer offline, relay unreachable', async () => {
    const url = await offer();
    relay.dropAgent();
    const offline = flowFor(url);
    await offline.start('癸');
    assert.deepEqual(outcome(offline), ['failed', 'agent_offline', true]);
    assert.equal(offline.view.outcome.title, '电脑不在线');
    relay.unreachable = true;
    const nowhere = flowFor(url);
    await nowhere.start('子');
    assert.deepEqual(outcome(nowhere), ['failed', 'unreachable', true]);
    await assert.rejects(nowhere.start('\u0007'), TypeError, 'an invalid device name is refused before connecting');
  });
});
