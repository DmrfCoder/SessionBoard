'use strict';
const fs = require('node:fs');
const path = require('node:path');
const crypto = require('node:crypto');
const net = require('node:net');
const contract = require('./contract.json');
const digest = value => crypto.createHash('sha256').update(value).digest('hex');
const PROTOCOL = 1;
const same = (a, b) => typeof a === 'string' && typeof b === 'string' &&
  Buffer.byteLength(a) === Buffer.byteLength(b) &&
  crypto.timingSafeEqual(Buffer.from(a), Buffer.from(b));

function atomic(file, value) {
  const tmp = file+'.'+crypto.randomUUID()+'.tmp';
  const fd = fs.openSync(tmp, 'wx', 0o600);
  try { fs.writeFileSync(fd, JSON.stringify(value)); fs.fsyncSync(fd); }
  finally { fs.closeSync(fd); }
  fs.renameSync(tmp, file);
  const dir = fs.openSync(path.dirname(file), 'r');
  try { fs.fsyncSync(dir); } finally { fs.closeSync(dir); }
}

function createRelay({workspace, data, socketPath, commands, appRoot, verifiedContract = contract}) {
  const folder = path.join(data, 'trae-native-receipts', digest(workspace).slice(0,16));
  fs.mkdirSync(folder, {recursive:true, mode:0o700});
  const inFlight = new Set();
  const disabled = () => fs.existsSync(path.join(data,'service-disabled.json'));
  let supported = false;
  let reason = 'Native command contract has not been checked';
  function guard() {
    const root = path.join(appRoot, 'node_modules/@byted-icube/ai-modules-chat/dist');
    const versionChanged = 'TRAE native command version changed; revalidation required';
    for (const [file, sha] of Object.entries(verifiedContract.files)) {
      let content;
      try {
        content = fs.readFileSync(path.join(root,file));
      } catch (error) {
        if (error.code !== 'ENOENT') throw error;
        throw Error(versionChanged, {cause: error});
      }
      if (digest(content) !== sha) {
        throw Error(versionChanged);
      }
    }
  }
  async function readiness() {
    try {
      guard();
      const available = await commands.getCommands();
      for (const name of [contract.sendCommand,contract.selectionCommand,contract.idleCommand]) {
        if (!available.includes(name)) throw Error('Native command unavailable: '+name);
      }
      supported = true; reason = null;
    } catch (error) { supported = false; reason = error.message; }
    return supported;
  }
  function validate(msg) {
    const token = fs.readFileSync(path.join(data,'token'),'utf8').trim();
    if (msg.protocol !== PROTOCOL || !same(msg.token, token) || msg.workspace !== workspace) {
      throw Error('Unauthorized native channel request');
    }
    if (!['health','receipt','send','shutdown'].includes(msg.method)) throw Error('Unsupported method');
    if (msg.method === 'health' || msg.method === 'shutdown') return;
    if (!/^[A-Za-z0-9_-]{8,100}$/.test(msg.requestId || '') ||
        !/^[0-9a-f]{24}$/.test(msg.nativeSessionId || '') ||
        !/^[0-9a-f]{32}$/.test(msg.nonce || '') ||
        typeof msg.prompt !== 'string' || msg.prompt.length > 132000 ||
        !msg.prompt.startsWith('<session-board-trae-native request="'+msg.requestId+'" nonce="'+msg.nonce+'">\n') ||
        !msg.prompt.endsWith('\n</session-board-trae-native>')) throw Error('Invalid original-session request');
  }
  function binding(msg) {
    return {requestId:msg.requestId, nativeSessionId:msg.nativeSessionId, nonce:msg.nonce,
            promptSha256:digest(msg.prompt), workspace};
  }
  function read(msg) {
    const file = path.join(folder,msg.requestId+'.json');
    if (!fs.existsSync(file)) return null;
    const saved = JSON.parse(fs.readFileSync(file,'utf8'));
    for (const [key,value] of Object.entries(binding(msg))) {
      if (saved[key] !== value) throw Error('Request ID was bound to another target or prompt');
    }
    return saved;
  }
  function save(msg, fields) {
    const result = {...binding(msg), ...fields, updatedAt:Date.now()};
    atomic(path.join(folder,msg.requestId+'.json'),result);
    return result;
  }
  async function selection(msg) {
    const connectionId = crypto.randomUUID();
    const result = await commands.executeCommand(contract.selectionCommand,
      {threadId:msg.nativeSessionId, connectionId, deadline:Date.now()+10000});
    const value = result?.data;
    if (result?.code !== 0 || value?.threadId !== msg.nativeSessionId ||
        value?.connectionId !== connectionId || !value.models ||
        typeof value.models !== 'object' || Array.isArray(value.models) ||
        !(value.agentId === null || typeof value.agentId === 'string' && value.agentId.length > 0)) {
      throw Error('Original session V2 selection could not be verified');
    }
    return value;
  }
  async function handle(msg) {
    validate(msg);
    if (msg.method === 'shutdown') {
      if (inFlight.size) return {ok:false,pending_requests:inFlight.size,data_dir:data,
                                error:'Native requests are pending; this relay was not stopped'};
      setImmediate(() => close());
      return {ok:true,shutdown:true,pending_requests:0,data_dir:data};
    }
    if (msg.method === 'health') {
      if (disabled()) return {ready:false,disabled:true,pending_requests:inFlight.size,data_dir:data,
                              error:'This project is uninstalled'};
      await readiness();
      let targetVerified = false;
      let targetSelection;
      if (supported && /^[0-9a-f]{24}$/.test(msg.nativeSessionId || '')) {
        try { targetSelection = await selection(msg); targetVerified = true; }
        catch (error) { reason = error.message; }
      }
      return {ready:supported && targetVerified, error:reason, workspace, transport:'native_command',
              targetVerified,targetSelection,originalSessionOnly:true,pending_requests:inFlight.size,data_dir:data,disabled:false};
    }
    const prior = read(msg);
    if (msg.method === 'receipt') {
      return prior || {state:'unknown', error:'Receipt missing; delivery may have begun'};
    }
    if (prior && prior.notSent !== true) return prior;
    if (disabled()) return {notSent:true,disabled:true,error:'This project is uninstalled; no request was sent'};
    if (inFlight.has(msg.nativeSessionId)) return {notSent:true, state:'waiting', error:'Target session is busy'};
    if (!await readiness()) return {notSent:true, offline:true, error:reason};
    const idle = await commands.executeCommand(contract.idleCommand);
    if (idle?.idle !== true) return {notSent:true, state:'waiting', error:'TRAE window is busy'};
    let before;
    try { before = await selection(msg); }
    catch (error) { return {notSent:true, offline:true, error:error.message}; }
    // Recheck after asynchronous preparation; native V2 also enforces session state.
    if ((await commands.executeCommand(contract.idleCommand))?.idle !== true) {
      return {notSent:true, state:'waiting', error:'TRAE window became busy'};
    }
    inFlight.add(msg.nativeSessionId);
    let receipt;
    try { receipt = save(msg,{state:'invoking',notSent:false,selectionBefore:before}); }
    catch (error) { inFlight.delete(msg.nativeSessionId); throw error; }
    // Durably reserve BEFORE executeCommand. Loss of this process cannot cause a resend.
    Promise.resolve().then(() => commands.executeCommand(contract.sendCommand,
      [msg.prompt], {sessionId:msg.nativeSessionId})).then(async result => {
        if (result?.sessionId !== msg.nativeSessionId || !result.requestMessageId || !result.responseMessageId) {
          throw Error('Native result did not match the original conversation');
        }
        const after = await selection(msg);
        save(msg,{state:'responded',notSent:false,selectionBefore:before,selectionAfter:after,
                  selectionPreserved:before.agentId === after.agentId &&
                    JSON.stringify(before.models) === JSON.stringify(after.models),
                  nativeResult:result});
      }).catch(error => {
        // These exact V2 errors occur before sendMessage. Every other error is ambiguous.
        const notSent = ['[send.internal/v2] Target session is busy',
                         '[send.internal/v2] A send is already pending for this session',
                         '[send.internal/v2] Target session was not found'].includes(error.message);
        save(msg,{state:notSent?'waiting':'uncertain',notSent,error:error.message,selectionBefore:before});
      }).finally(() => inFlight.delete(msg.nativeSessionId)).catch(() => {});
    return receipt;
  }
  const server = net.createServer(client => {
    let input = '';
    client.setEncoding('utf8');
    client.setTimeout(15000, () => client.destroy());
    client.on('error', () => {});
    client.on('data', chunk => {
      input += chunk.toString('utf8');
      if (Buffer.byteLength(input) > 2*1024*1024) return client.destroy();
      const end = input.indexOf('\n');
      if (end < 0) return;
      client.removeAllListeners('data');
      Promise.resolve().then(() => handle(JSON.parse(input.slice(0,end))))
        .then(result => client.end(JSON.stringify({protocol:PROTOCOL,...result})+'\n'))
        .catch(error => client.end(JSON.stringify({protocol:PROTOCOL,state:'uncertain',error:error.message})+'\n'));
    });
  });
  // Never unlink another live window's socket.
  function start() {
    return new Promise((resolve,reject) => {
      if (disabled()) return reject(Error('This project is uninstalled; native relay remains disabled'));
      server.once('error', reject);
      server.listen(socketPath, () => { fs.chmodSync(socketPath,0o600); resolve(); });
    });
  }
  const lifecycle = setInterval(() => {
    if (disabled() && inFlight.size === 0) void close();
  }, 1000);
  lifecycle.unref();
  function close() {
    clearInterval(lifecycle);
    return new Promise(resolve => server.close(() => resolve()));
  }
  return {handle,start,close,readiness};
}
module.exports = {createRelay,atomic,digest};
