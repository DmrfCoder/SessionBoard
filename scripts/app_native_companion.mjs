// Codex App launches this MCP process. The board sends it requests over a
// private local socket; only this App-owned process calls the native tools pipe.
// The native pipe is undocumented and may change with Codex App releases.
import fs from 'node:fs';
import net from 'node:net';
import os from 'node:os';
import path from 'node:path';
import readline from 'node:readline';
import { randomUUID, timingSafeEqual, createHash } from 'node:crypto';

const appPipe = process.env.CODEX_APP_TOOLS_PIPE_PATH;
const dataDir = process.env.TOWER_DATA_DIR || process.env.TATAI_DATA_DIR || process.env.BOARD_DATA_DIR || path.join(os.homedir(), '.codex', 'session-board-ui');
const relaySocket = path.join(dataDir, 'native-relay-v2.sock');
const tokenFile = path.join(dataDir, 'token');
const receiptsDir = path.join(dataDir, 'native-receipts');
const disabledFile = path.join(dataDir, 'service-disabled.json');
const pending = new Map();
const targetPending = new Set();
let stopping = false;
let admissions = 0;
let shutdownRequested = false;
let appSeen = false;
const startupDeadline = Date.now() + 30000;
const efforts = new Set(['none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max', 'ultra']);

if (fs.existsSync(disabledFile)) {
  console.error('This project is uninstalled; its native companion remains disabled.');
  process.exit(0);
}
if (!appPipe) throw new Error('Codex App did not provide its native tools pipe');
fs.mkdirSync(dataDir, { recursive: true, mode: 0o700 });

function authorized(token) {
  if (typeof token !== 'string') return false;
  try {
    const expected = Buffer.from(fs.readFileSync(tokenFile, 'utf8').trim());
    const actual = Buffer.from(token);
    return expected.length === actual.length && timingSafeEqual(expected, actual);
  } catch {
    return false;
  }
}

function validate(request) {
  if (!request || !authorized(request.token)) throw new Error('Unauthorized local request');
  const { threadId, prompt, model, effort } = request;
  if (typeof threadId !== 'string' || !/^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/.test(threadId)) throw new Error('Invalid thread ID');
  if (typeof prompt !== 'string' || !prompt.trim() || prompt.length > 96000) throw new Error('Invalid prompt');
  if (model != null && (typeof model !== 'string' || !model.trim() || model.length > 100)) throw new Error('Invalid model');
  if (effort != null && !efforts.has(effort)) throw new Error('Invalid effort');
  const requestId = request.requestId;
  if (requestId != null && (typeof requestId !== 'string' || !/^[a-zA-Z0-9_-]{8,100}$/.test(requestId))) throw new Error('Invalid request ID');
  return { threadId, prompt, model, effort, requestId };
}

function nativeRequest(method, params, timeout = 20000) {
  return new Promise(resolve => {
    const payload = Buffer.from(JSON.stringify({jsonrpc: '2.0', id: 1, method, params}));
    const header = Buffer.alloc(4); header.writeUInt32LE(payload.length);
    const socket = net.createConnection(appPipe);
    let response = Buffer.alloc(0), sent = false, finished = false;
    const done = result => {
      if (finished) return;
      finished = true; clearTimeout(timer); resolve(result);
    };
    const timer = setTimeout(() => {
      done({ok: false, sent, error: 'Codex App response timed out; delivery is uncertain'});
      socket.destroy();
    }, timeout);
    socket.on('connect', () => { sent = true; socket.write(Buffer.concat([header, payload])); });
    socket.on('data', chunk => {
      response = Buffer.concat([response, chunk]);
      if (response.length < 4) return;
      const size = response.readUInt32LE(0);
      if (size > 8 * 1024 * 1024) {
        done({ok: false, sent, error: 'Codex App response is too large'}); socket.destroy(); return;
      }
      if (response.length < size + 4) return;
      try {
        const reply = JSON.parse(response.subarray(4, size + 4).toString('utf8'));
        if (reply.error) {
          const rejected = reply.error.code === -32602;
          done({ok: false, sent: rejected ? false : sent, rejected,
                error: String(reply.error.message).slice(0, 1000)});
        } else done({ok: true, result: reply.result});
      } catch (error) { done({ok: false, sent, error: String(error)}); }
      socket.end();
    });
    socket.on('error', error => done({ok: false, sent, unavailable: !sent, error: error.message}));
    socket.on('close', () => done({ok: false, sent, error: 'Codex App closed the native pipe without a response'}));
  });
}
async function dispatch({ threadId, prompt, model, effort }) {
  const args = {threadId, prompt};
  if (model) args.model = model;
  if (effort) args.thinking = effort;
  const reply = await nativeRequest('tools/call', {
    arguments: args, callerSource: 'codex',
    ...(process.env.CODEX_APP_TOOLS_CALLER_HOST_ID ? {hostId: process.env.CODEX_APP_TOOLS_CALLER_HOST_ID} : {}),
    callId: `board-followup-${randomUUID()}`, namespace: 'codex_app', threadId,
    tool: 'send_message_to_thread', turnId: `board-followup-turn-${randomUUID()}`,
  });
  if (!reply.ok) return reply;
  if (reply.result?.success !== true) {
    const detail = reply.result?.contentItems?.find(item => item.type === 'inputText')?.text ?? 'Codex App rejected the follow-up';
    // A tool-level failure may follow successful submission. Only an explicit
    // parser rejection above proves the original turn was never dispatched.
    return {ok: false, sent: true, rejected: false, error: String(detail).slice(0, 1000)};
  }
  return {ok: true, threadId};
}

async function threadState(threadId) {
  if (typeof threadId !== 'string' || !/^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/.test(threadId))
    return {ok: false, sent: false, error: 'Invalid thread ID'};
  const reply = await nativeRequest('tools/call', {
    arguments: {threadId, turnLimit: 1, includeOutputs: false}, callerSource: 'codex',
    ...(process.env.CODEX_APP_TOOLS_CALLER_HOST_ID ? {hostId: process.env.CODEX_APP_TOOLS_CALLER_HOST_ID} : {}),
    callId: `native-state-${randomUUID()}`, namespace: 'codex_app', threadId,
    tool: 'read_thread', turnId: `native-state-turn-${randomUUID()}`,
  }, 7000);
  if (!reply.ok || reply.result?.success !== true)
    return {ok: false, sent: false, unavailable: true, error: 'Original conversation state could not be verified'};
  try {
    const text = reply.result.contentItems.find(item => item.type === 'inputText')?.text;
    const state = JSON.parse(text);
    if (state.thread?.id !== threadId || state.thread?.kind !== 'codex') throw Error('Wrong original conversation');
    const status = state.thread.status?.type;
    const turns = Array.isArray(state.turns) ? state.turns : [];
    const busy = status === 'active' || turns.some(turn => turn.status === 'inProgress');
    const idleVerified = !busy && (status === 'idle' || status === 'notLoaded' || turns.some(turn => ['completed','interrupted','failed'].includes(turn.status)));
    if (!busy && !idleVerified) throw Error('Original conversation status is unknown');
    return {ok: true, busy, threadId, status, native_peer_verified: true};
  } catch {
    return {ok: false, sent: false, unavailable: true, error: 'Original conversation status is unknown'};
  }
}

// A connect-only probe never invokes an App tool or creates a conversation turn.
function probeSocket(address, timeout = 500) {
  return new Promise(resolve => {
    let settled = false;
    const socket = net.createConnection(address);
    const finish = (ready, code) => {
      if (settled) return;
      settled = true; clearTimeout(timer); socket.destroy(); resolve({ ready, code });
    };
    const timer = setTimeout(() => finish(false, 'TIMEOUT'), timeout);
    socket.on('connect', () => finish(true, null));
    socket.on('error', error => finish(false, error.code));
  });
}
async function health() {
  const app = await probeSocket(appPipe);
  // A listening pipe is insufficient: the App may reject an unauthorised
  // peer. tools/list is read-only and proves this App-owned MCP can use it.
  const verified = app.ready ? await nativeRequest('tools/list', {threadStartKind: 'all'}, 1500) : null;
  const peerVerified = verified?.ok === true && Array.isArray(verified.result?.tools);
  return {ok: true, protocol: 2, status: fs.existsSync(disabledFile) ? 'disabled' : stopping || !peerVerified ? 'reconnecting' : ownedInode != null ? 'ready' : 'standby',
    app_connected: peerVerified, app_socket_connected: app.ready, native_peer_verified: peerVerified,
    instance: 'session-board-ui', relay_owner: ownedInode != null, pid: process.pid, data_dir: path.resolve(dataDir),
    disabled: fs.existsSync(disabledFile), pending_requests: admissions};
}
function saveReceipt(file, record) {
  const temp = file + '.' + randomUUID();
  const fd = fs.openSync(temp, 'wx', 0o600);
  try { fs.writeFileSync(fd, JSON.stringify(record)); fs.fsyncSync(fd); } finally { fs.closeSync(fd); }
  fs.renameSync(temp, file);
  const dir = fs.openSync(receiptsDir, 'r');
  try { fs.fsyncSync(dir); } finally { fs.closeSync(dir); }
}
function priorReceipt(key, hash, file) {
  if (pending.has(key)) {
    const prior = pending.get(key);
    if (prior.hash !== hash) return { ok: false, sent: false, rejected: true, error: 'Request ID reused with different input' };
    return prior.promise;
  }
  if (fs.existsSync(file)) {
    const prior = JSON.parse(fs.readFileSync(file, 'utf8'));
    if (prior.hash !== hash) return { ok: false, sent: false, rejected: true, error: 'Request ID reused with different input' };
    if (prior.result.sent !== false) return { ...prior.result, duplicate: true };
  }
  return null;
}
async function dispatchOnce(request) {
  const { requestId, ...payload } = request;
  const hash = createHash('sha256').update(JSON.stringify(payload)).digest('hex');
  const file = requestId ? path.join(receiptsDir, requestId + '.json') : null;
  if (file) {
    fs.mkdirSync(receiptsDir, { recursive: true, mode: 0o700 });
    const prior = priorReceipt(requestId, hash, file);
    if (prior) return prior;
  }
  if (fs.existsSync(disabledFile))
    return {ok: false, sent: false, unavailable: true, disabled: true, error: 'This project is uninstalled; no follow-up was sent'};
  if (stopping || shutdownRequested || !(await probeSocket(appPipe)).ready)
    return { ok: false, sent: false, unavailable: true, error: 'App connection is unavailable; waiting for reconnection' };
  // Every asynchronous host read may let another identical request dispatch.
  // Replay its receipt before applying busy admission to a different request.
  if (file) {
    const prior = priorReceipt(requestId, hash, file);
    if (prior) return prior;
  }
  if (targetPending.has(payload.threadId))
    return {ok: false, sent: false, busy: true, error: 'Original conversation has a pending native dispatch'};
  const state = await threadState(payload.threadId);
  if (file) {
    const prior = priorReceipt(requestId, hash, file);
    if (prior) return prior;
  }
  if (!state.ok) return state;
  if (state.busy) return {ok: false, sent: false, busy: true, error: 'Original conversation is busy; no follow-up was sent'};
  if (targetPending.has(payload.threadId))
    return {ok: false, sent: false, busy: true, error: 'Original conversation has a pending native dispatch'};
  if (!file) {
    targetPending.add(payload.threadId);
    try { return await dispatch(payload); } finally { targetPending.delete(payload.threadId); }
  }
  // Recheck after the asynchronous probe: a concurrent request may now own it.
  const prior = priorReceipt(requestId, hash, file);
  if (prior) return prior;
  targetPending.add(payload.threadId);
  saveReceipt(file, { hash, result: { ok: false, sent: true, error: 'Previous dispatch interrupted; delivery is uncertain; do not resend' } });
  const promise = dispatch(payload).then(result => {
    saveReceipt(file, { hash, result: { ...result, sent: result.ok ? true : result.sent }, updated_at: Date.now() });
    return result;
  }).finally(() => { pending.delete(requestId); targetPending.delete(payload.threadId); });
  pending.set(requestId, { hash, promise });
  return promise;
}

const server = net.createServer(client => {
  let data = Buffer.alloc(0);
  let handled = false;
  client.on('error', () => {});
  client.setTimeout(25000, () => client.destroy());
  client.on('data', async chunk => {
    if (handled) return;
    data = Buffer.concat([data, chunk]);
    if (data.length > 384 * 1024) {
      handled = true;
      client.end('{"ok":false,"sent":false,"error":"Request is too large"}\n');
      return;
    }
    const end = data.indexOf(10);
    if (end < 0) return;
    handled = true;
    let result;
    let requestedShutdown = false;
    try {
      const request = JSON.parse(data.subarray(0, end).toString('utf8'));
      if (!authorized(request.token)) throw new Error('Unauthorized local request');
      if (request.op === 'health') result = await health();
      else if (request.op === 'thread_state') result = await threadState(request.threadId);
      else if (request.op === 'shutdown') {
        if (admissions || pending.size || targetPending.size)
          result = {ok: false, protocol: 2, pending_requests: admissions || pending.size || targetPending.size,
                    error: 'Native requests are pending; this companion was not stopped'};
        else {
          result = {ok: true, protocol: 2, shutdown: true, pending_requests: 0,
                    data_dir: path.resolve(dataDir), pid: process.pid};
          shutdownRequested = true;
          requestedShutdown = true;
        }
      }
      else {
        const validated = validate(request);
        admissions += 1;
        try { result = await dispatchOnce(validated); }
        catch (error) { result = { ok: false, sent: true, error: 'Receipt could not be verified; do not resend: ' + error.message }; }
        finally { admissions -= 1; }
      }
    } catch (error) {
      result = { ok: false, sent: false, error: String(error.message || error) };
    }
    client.end(JSON.stringify(result) + '\n', () => { if (requestedShutdown) void shutdown(); });
  });
});

async function socketIsOccupied() {
  if (!fs.existsSync(relaySocket)) return false;
  const inode = fs.statSync(relaySocket).ino;
  if (!fs.statSync(relaySocket).isSocket()) throw new Error('Relay path is occupied by a non-socket file');
  const probe = await probeSocket(relaySocket);
  // A timeout is not proof that an owner is dead. Never unlink a live owner.
  if (probe.ready || !['ENOENT', 'ECONNREFUSED'].includes(probe.code)) return true;
  try { if (fs.statSync(relaySocket).ino === inode) fs.unlinkSync(relaySocket); } catch (error) { if (error.code !== 'ENOENT') throw error; }
  return false;
}

let ownedInode = null;
const STANDBY_MAX_PROBE_FAILURES = 3;
let standbyProbeFailures = 0;
let stdinClosed = false;
async function claimRelaySocket() {
  // MCP servers may be started for several tasks. One serves the board while
  // the others stay ready to take over if that task's process closes.
  while (!stopping) {
    try {
      if (!fs.existsSync(appPipe)) {
        if (!appSeen && Date.now() < startupDeadline) { await new Promise(resolve => setTimeout(resolve, 250)); continue; }
        await shutdown(); return;
      }
      if (!(await socketIsOccupied())) {
        if (!(await probeSocket(appPipe)).ready) {
          if (!appSeen && Date.now() < startupDeadline) { await new Promise(resolve => setTimeout(resolve, 250)); continue; }
          await shutdown(); return;
        }
        appSeen = true;
        standbyProbeFailures = 0;
        await new Promise((resolve, reject) => {
          server.once('error', reject);
          server.listen(relaySocket, () => {
            server.removeListener('error', reject);
            resolve();
          });
        });
        fs.chmodSync(relaySocket, 0o600);
        ownedInode = fs.statSync(relaySocket).ino;
        console.error(`Codex board relay ready: ${relaySocket}`);
        return;
      }
      if (!appSeen && (await probeSocket(appPipe)).ready) {
        appSeen = true;
        standbyProbeFailures = 0;
      }
    } catch (error) {
      console.error(`Codex board relay waiting: ${error.message}`);
    }
    await new Promise(resolve => setTimeout(resolve, 2000));
  }
}
function releaseOwnedSocket() {
  try { if (ownedInode != null && fs.statSync(relaySocket).ino === ownedInode) fs.unlinkSync(relaySocket); } catch {}
  ownedInode = null;
}
async function shutdown() {
  if (stopping) return;
  stopping = true;
  releaseOwnedSocket();
  server.close();
  await Promise.allSettled([...pending.values()].map(entry => entry.promise));
  process.exit(0);
}
process.on('SIGTERM', shutdown);
process.on('SIGINT', shutdown);
process.on('SIGHUP', shutdown);
let monitorBusy = false;
setInterval(async () => {
  if (monitorBusy || stopping) return;
  if (stdinClosed || process.stdin.destroyed || process.stdin.readableEnded) {
    await shutdown();
    return;
  }
  monitorBusy = true;
  try {
    if (!fs.existsSync(appPipe)) {
      if (appSeen || Date.now() >= startupDeadline) await shutdown();
      return;
    }
    const probe = await probeSocket(appPipe);
    if (probe.ready) {
      appSeen = true;
      standbyProbeFailures = 0;
      return;
    }
    if (!appSeen && Date.now() < startupDeadline) return;
    if (ownedInode != null) {
      await shutdown();
      return;
    }
    standbyProbeFailures += 1;
    if (standbyProbeFailures >= STANDBY_MAX_PROBE_FAILURES) {
      await shutdown();
    }
  } finally {
    monitorBusy = false;
  }
}, 1000).unref();
void claimRelaySocket();
process.on('exit', () => {
  try {
    if (ownedInode != null && fs.statSync(relaySocket).ino === ownedInode) fs.unlinkSync(relaySocket);
  } catch {}
});

// Minimal MCP server so Codex App owns this process for its lifetime.
const onStdinClosed = () => {
  stdinClosed = true;
  void shutdown();
};
const input = readline.createInterface({ input: process.stdin });
input.on('close', onStdinClosed);
process.stdin.on('end', onStdinClosed);
process.stdin.on('close', onStdinClosed);
process.stdin.on('error', onStdinClosed);
input.on('line', async line => {
  let request;
  try { request = JSON.parse(line); } catch { return; }
  if (request.id == null) return;
  let result;
  if (request.method === 'initialize') {
    result = {
      protocolVersion: request.params?.protocolVersion || '2025-06-18',
      capabilities: { tools: {} },
      serverInfo: { name: 'session-board-ui-relay', version: '1.0.0' },
    };
  } else if (request.method === 'tools/list') {
    result = { tools: [{
      name: 'relay_status', description: 'Check this independent Session Board native connection.',
      inputSchema: { type: 'object', properties: {} },
    }] };
  } else if (request.method === 'tools/call' && request.params?.name === 'relay_status') {
    result = { content: [{ type: 'text', text: JSON.stringify(await health()) }] };
  } else if (request.method === 'ping') {
    result = {};
  } else {
    process.stdout.write(JSON.stringify({ jsonrpc: '2.0', id: request.id, error: { code: -32601, message: 'Unknown method' } }) + '\n');
    return;
  }
  process.stdout.write(JSON.stringify({ jsonrpc: '2.0', id: request.id, result }) + '\n');
});
