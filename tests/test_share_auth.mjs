// Single-session sharing protocol & JS<->Python E2EE interop tests.
// Run: node --test tests/test_share_auth.mjs

import test from 'node:test';
import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { existsSync, rmSync } from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import * as R from '../web/src/relay/index.js';
import { extractUrlSlug, relayBasePath } from '../web/src/remote/link.js';
import { ShareRelayConnection } from '../web/src/remote/share-connection.js';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const { ErrorCode, InnerType, b64urlEncode, b64urlDecode } = R;

function findCryptoPython() {
  const candidates = [
    process.env.TATAI_TEST_PYTHON,
    path.join(ROOT, 'macos/.build/python-runtime/bin/python3'),
    path.join(ROOT, '.venv/bin/python'),
    'python3',
  ].filter(Boolean);
  for (const py of candidates) {
    if (py !== 'python3' && !existsSync(py)) continue;
    const probe = spawnSync(py, ['-c', 'import cryptography'], { stdio: 'ignore' });
    if (probe.status === 0) return py;
  }
  return null;
}

test('share URL parsing and base path helpers', () => {
  const agentId = R.randomBytes(32);
  const secret = R.randomBytes(16);
  const url = `https://jofun.net/tower/share#${R.formatShareFragment(agentId, secret)}`;
  const parsed = R.parseShareLink(url);
  assert.equal(parsed.version, 1);
  assert.deepEqual(parsed.agentId, agentId);
  assert.deepEqual(parsed.secret, secret);

  assert.throws(() => R.parseShareLink('https://jofun.net/tower/share'));
  assert.throws(() => R.parseShareLink('#v=1&a=bad&s=bad'));

  assert.equal(relayBasePath('/tower/share'), '/tower');
  assert.equal(relayBasePath('/share'), '');
  assert.equal(extractUrlSlug('/tower/share', '/tower'), null);
  assert.equal(extractUrlSlug('/share', ''), null);
  assert.ok(R.RESERVED_SLUGS.includes('share'));
});

test('JS GuestShareAuth <-> Python AgentShareAuth full E2EE handshake + passcode interop', async (t) => {
  const py = findCryptoPython();
  if (!py) {
    t.skip('No Python with cryptography available');
    return;
  }

  // Step 1: Python creates an agent identity + share record and returns url + agent_id + share_secret.
  const script = `
import json, sys, tempfile
sys.path.insert(0, ${JSON.stringify(ROOT)})
from tatai.remote.keys import Identity, SystemRandomness
from tatai.remote.schedule import agent_id_for
from tatai.remote.share_store import ShareStore
from tatai.remote.share_auth import AgentShareAuth
from tatai.remote.wire import b64url_encode, b64url_decode

mode = sys.argv[1]
if mode == 'step1':
    identity = Identity.generate()
    tmp = tempfile.mkdtemp()
    store = ShareStore(tmp).load()
    rec = store.create('11111111-2222-4333-8444-555555555555', mode='chat', tool_policy='readonly', passcode='k8899')
    url = rec.url('https://jofun.net/tower', agent_id_for(identity.public_raw))
    print(json.dumps({
        'url': url,
        'tmp': tmp,
        'share_id': rec.share_id_str,
        'priv_pem': identity.to_pkcs8_pem().decode('ascii'),
    }))
elif mode == 'handshake':
    req = json.loads(sys.stdin.read())
    identity = Identity.from_pkcs8_pem(req['priv_pem'].encode('ascii'))
    store = ShareStore(req['tmp']).load()
    rec = store.get_by_id_str(req['share_id'])
    flow = AgentShareAuth(identity, rec, SystemRandomness())
    reply = flow.receive_hello(bytes.fromhex(req['hello_hex']))
    out = {'reply_hex': reply.hex()}
    if req.get('auth_hex'):
        res = flow.receive_auth(bytes.fromhex(req['auth_hex']))
        out['passcode'] = res.passcode
        out['nickname'] = res.nickname
        out['a2d_key'] = res.keys.a2d.key.hex()
        out['d2a_key'] = res.keys.d2a.key.hex()
    print(json.dumps(out))
`;

  const step1 = spawnSync(py, ['-c', script, 'step1'], { encoding: 'utf8' });
  assert.equal(step1.status, 0, step1.stderr);
  const info = JSON.parse(step1.stdout);
  t.after(() => rmSync(info.tmp, { recursive: true, force: true }));
  const link = R.parseShareLink(info.url);

  // Interactive child process for one stateful Python AgentShareAuth exchange:
  const interopScript = `
import json, sys
sys.path.insert(0, ${JSON.stringify(ROOT)})
from tatai.remote.keys import Identity, SystemRandomness
from tatai.remote.share_store import ShareStore
from tatai.remote.share_auth import AgentShareAuth

cfg = json.loads(sys.stdin.readline())
identity = Identity.from_pkcs8_pem(cfg['priv_pem'].encode('ascii'))
store = ShareStore(cfg['tmp']).load()
rec = store.get_by_id_str(cfg['share_id'])
flow = AgentShareAuth(identity, rec, SystemRandomness())
reply = flow.receive_hello(bytes.fromhex(cfg['hello_hex']))
sys.stdout.write(json.dumps({'reply_hex': reply.hex()}) + '\\n')
sys.stdout.flush()
line2 = sys.stdin.readline()
if line2.strip():
    msg2 = json.loads(line2)
    res = flow.receive_auth(bytes.fromhex(msg2['auth_hex']))
    sys.stdout.write(json.dumps({
        'passcode': res.passcode,
        'nickname': res.nickname,
        'a2d_key': res.keys.a2d.key.hex(),
        'a2d_iv': res.keys.a2d.iv.hex(),
        'd2a_key': res.keys.d2a.key.hex(),
        'd2a_iv': res.keys.d2a.iv.hex(),
    }) + '\\n')
    sys.stdout.flush()
`;

  // 1) Missing passcode triggers SharePasscodeRequired after verifying Python's signature!
  const guestNoPass = new R.GuestShareAuth(link, R.systemRandomness, { passcode: '', nickname: '访客1' });
  const hello1 = await guestNoPass.start();
  const r1 = spawnSync(py, ['-c', interopScript], {
    input: JSON.stringify({ ...info, hello_hex: R.toHex(hello1) }) + '\n\n',
    encoding: 'utf8',
  });
  assert.equal(r1.status, 0, r1.stderr);
  const { reply_hex: reply1Hex } = JSON.parse(r1.stdout.trim());
  await assert.rejects(
    () => guestNoPass.receiveReply(R.fromHex(reply1Hex)),
    (err) => err instanceof R.SharePasscodeRequired && err.code === ErrorCode.SHARE_PASSCODE_REQUIRED && err.canChat === true,
  );

  // 2) Full 3-message handshake with passcode + Chinese nickname derives identical traffic keys!
  const { spawn } = await import('node:child_process');
  const child = spawn(py, ['-c', interopScript], { stdio: ['pipe', 'pipe', 'pipe'] });
  const lines = [];
  let wake = null;
  let buf = '';
  child.stdout.setEncoding('utf8');
  child.stdout.on('data', (chunk) => {
    buf += chunk;
    for (;;) {
      const idx = buf.indexOf('\n');
      if (idx < 0) break;
      lines.push(buf.slice(0, idx));
      buf = buf.slice(idx + 1);
      wake?.();
      wake = null;
    }
  });
  const nextLine = async () => {
    while (!lines.length) await new Promise((res) => { wake = res; });
    return JSON.parse(lines.shift());
  };

  const guestOk = new R.GuestShareAuth(link, R.systemRandomness, { passcode: 'k8899', nickname: '前端小明' });
  const hello2 = await guestOk.start();
  child.stdin.write(JSON.stringify({ ...info, hello_hex: R.toHex(hello2) }) + '\n');
  const { reply_hex: reply2Hex } = await nextLine();
  const auth2 = await guestOk.receiveReply(R.fromHex(reply2Hex));
  child.stdin.write(JSON.stringify({ auth_hex: R.toHex(auth2) }) + '\n');
  child.stdin.end();
  const agentOut = await nextLine();

  assert.equal(agentOut.passcode, 'k8899');
  assert.equal(agentOut.nickname, '前端小明');
  assert.equal(R.toHex(guestOk.result.keys.a2d.key), agentOut.a2d_key);
  assert.equal(R.toHex(guestOk.result.keys.a2d.iv), agentOut.a2d_iv);
  assert.equal(R.toHex(guestOk.result.keys.d2a.key), agentOut.d2a_key);
  assert.equal(R.toHex(guestOk.result.keys.d2a.iv), agentOut.d2a_iv);
});

test('ShareRelayConnection terminal and offline state transitions', async () => {
  const link = R.parseShareLink(
    `https://jofun.net/tower/share#${R.formatShareFragment(R.randomBytes(32), R.randomBytes(16))}`,
  );
  const events = [];
  class FakeWS {
    constructor() {
      queueMicrotask(() => this.onopen?.());
    }
    send() {}
    close() {}
  }
  let nextOutcome = 'passcode';
  const conn = new ShareRelayConnection({
    url: 'wss://relay.test/v1/client',
    link,
    WebSocket: FakeWS,
    cryptoAvailable: () => true,
    makeClient: () => {
      const c = {
        phase: 'idle',
        onclose: null,
        receive() {},
        linkClosed() {},
        async tick() {},
        async connectShare() {
          if (nextOutcome === 'passcode') {
            throw new R.SharePasscodeRequired({ canChat: true });
          }
          if (nextOutcome === 'offline') {
            c.phase = 'closed';
            c.onclose?.(ErrorCode.AGENT_OFFLINE, { authenticated: false });
            throw new Error('offline');
          }
          return { agentName: 'MacBook', maxStreams: 32, canChat: true };
        },
        async close(code) {
          c.phase = 'closed';
          c.onclose?.(code, { authenticated: false });
        },
      };
      return c;
    },
  });
  conn.subscribe((st) => events.push({ state: st.state, reason: st.reason, canChat: st.canChat }));
  conn.start();
  await new Promise((r) => setTimeout(r, 25));
  assert.equal(conn.status.state, 'stopped');
  assert.equal(conn.status.reason, 'passcodeRequired');
  assert.equal(conn.canChatHint, true);

  nextOutcome = 'ok';
  conn.reconnectWith({ passcode: '1234', nickname: '测试' });
  await new Promise((r) => setTimeout(r, 25));
  assert.equal(conn.status.state, 'connected');
  assert.equal(conn.status.agentName, 'MacBook');
  conn.stop();
});
