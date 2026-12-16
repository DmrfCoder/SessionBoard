'use strict';
const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const net = require('node:net');
const {createRelay,digest} = require('../scripts/trae_native_extension/relay.cjs');
const contract = require('../scripts/trae_native_extension/contract.json');

function fixture(t) {
  const data = fs.mkdtempSync(path.join(os.tmpdir(),'trae-relay-test-'));
  t.after(() => fs.rmSync(data,{recursive:true,force:true}));
  fs.writeFileSync(path.join(data,'token'),'test-token');
  const appRoot = path.join(data,'app');
  const root = path.join(appRoot,'node_modules/@byted-icube/ai-modules-chat/dist');
  fs.mkdirSync(root,{recursive:true});
  fs.writeFileSync(path.join(root,'fixture.mjs'),'verified native fixture');
  const verifiedContract = {files:{'fixture.mjs':digest('verified native fixture')}};
  const calls = [];
  let idle = true, resolveSend, rejectSend;
  const commands = {
    getCommands:async () => [contract.sendCommand,contract.selectionCommand,contract.idleCommand],
    executeCommand:async (name,...args) => {
      calls.push({name,args});
      if (name === contract.idleCommand) return {idle};
      if (name === contract.selectionCommand) return {code:0,data:{
        threadId:args[0].threadId,connectionId:args[0].connectionId,agentId:'original-agent',
        models:{agentFunction:{model:'original-model',thinking:'high'}}}};
      return new Promise((resolve,reject) => {resolveSend=resolve; rejectSend=reject;});
    }
  };
  const workspace = data, socketPath = path.join(data,'relay.sock');
  const relay = createRelay({workspace,data,socketPath,commands,appRoot,verifiedContract});
  const msg = {protocol:1,token:'test-token',workspace,method:'send',requestId:'request-123456',
    nativeSessionId:'0123456789abcdef01234567',nonce:'a'.repeat(32)};
  msg.prompt = '<session-board-trae-native request="'+msg.requestId+'" nonce="'+msg.nonce+'">\n技术请求\n</session-board-trae-native>';
  return {data,root,relay,msg,calls,setIdle:value => {idle=value;},
    finish:() => resolveSend({sessionId:msg.nativeSessionId,requestMessageId:'user-id',responseMessageId:'answer-id'}),
    fail:error => rejectSend(error),commands,socketPath};
}
const next = () => new Promise(resolve => setImmediate(resolve));

test('real socket authenticates and routes only explicit original session once', async t => {
  const f = fixture(t); await f.relay.start(); t.after(() => f.relay.close());
  const rpc = msg => new Promise((resolve,reject) => {
    const client = net.connect(f.socketPath);
    let text = '';
    client.on('error',reject);
    client.on('connect',() => client.write(JSON.stringify(msg)+'\n'));
    client.on('data',chunk => {text+=chunk;});
    client.on('end',() => resolve(JSON.parse(text)));
  });
  const unauthorized = await rpc({...f.msg,token:'wrong'});
  assert.equal(unauthorized.state,'uncertain'); assert.equal(f.calls.length,0);
  const result = await rpc(f.msg); assert.equal(result.state,'invoking');
  const repeated = await rpc(f.msg); assert.equal(repeated.state,'invoking');
  await next();
  const sends = f.calls.filter(c => c.name === contract.sendCommand);
  assert.equal(sends.length,1);
  assert.deepEqual(sends[0].args,[[f.msg.prompt],{sessionId:f.msg.nativeSessionId}]);
  await assert.rejects(f.relay.handle({...f.msg,nativeSessionId:'f'.repeat(24)}),/another target/);
  f.finish(); await next(); await next();
  const completed = await f.relay.handle({...f.msg,method:'receipt'});
  assert.equal(completed.state,'responded'); assert.equal(completed.selectionPreserved,true);
});

test('busy target has no native invocation and can safely retry same request', async t => {
  const f = fixture(t); f.setIdle(false);
  assert.equal((await f.relay.handle(f.msg)).notSent,true);
  assert.equal(f.calls.filter(c => c.name === contract.sendCommand).length,0);
  f.setIdle(true); await f.relay.handle(f.msg); await next();
  f.fail(Error('[send.internal/v2] Target session is busy')); await next(); await next();
  assert.equal((await f.relay.handle({...f.msg,method:'receipt'})).notSent,true);
  await f.relay.handle(f.msg); await next(); f.finish(); await next(); await next();
  assert.equal(f.calls.filter(c => c.name === contract.sendCommand).length,2);
});

test('ambiguous execution error and extension restart never resend', async t => {
  const f = fixture(t); await f.relay.handle(f.msg); await next();
  f.fail(Error('connection lost after send')); await next(); await next();
  assert.equal((await f.relay.handle(f.msg)).state,'uncertain');
  const restarted = createRelay({workspace:f.msg.workspace,data:f.data,socketPath:f.socketPath,
    commands:f.commands,appRoot:path.join(f.data,'app'),verifiedContract:{files:{'fixture.mjs':digest('verified native fixture')}}});
  assert.equal((await restarted.handle(f.msg)).state,'uncertain');
  assert.equal(f.calls.filter(c => c.name === contract.sendCommand).length,1);
});

test('unknown native module version refuses execution', async t => {
  const f = fixture(t);
  fs.writeFileSync(path.join(f.root,'fixture.mjs'),'changed app');
  const result = await f.relay.handle(f.msg);
  assert.equal(result.notSent,true); assert.equal(result.offline,true);
  assert.equal(f.calls.length,0);
});

test('missing native chunk reports a version change and keeps the relay offline', async t => {
  const f = fixture(t);
  fs.unlinkSync(path.join(f.root,'fixture.mjs'));
  const error = 'TRAE native command version changed; revalidation required';
  const health = await f.relay.handle({...f.msg,method:'health'});
  assert.equal(health.ready,false);
  assert.equal(health.error,error);
  assert.deepEqual(await f.relay.handle(f.msg),{notSent:true,offline:true,error});
  assert.equal(f.calls.length,0);
});

test('builtin default Agent has null persisted ID and retains its original model selection', async t => {
  const f = fixture(t);
  const execute = f.commands.executeCommand;
  f.commands.executeCommand = async (name,...args) => {
    const result = await execute(name,...args);
    if (name === contract.selectionCommand) result.data.agentId = null;
    return result;
  };
  const health = await f.relay.handle({...f.msg,method:'health'});
  assert.equal(health.ready,true);
  assert.equal(health.targetSelection.agentId,null);
  const received = await f.relay.handle(f.msg);
  assert.equal(received.state,'invoking');
  await next(); f.finish(); await next(); await next();
  const receipt = await f.relay.handle({...f.msg,method:'receipt'});
  assert.equal(receipt.state,'responded');
  assert.equal(receipt.selectionPreserved,true);
  assert.equal(receipt.selectionBefore.agentId,null);
});

test('Agent editor folder changes do not suppress an explicitly authorized original workspace', async t => {
  const home = fs.mkdtempSync(path.join(os.tmpdir(),'trae-activation-test-'));
  t.after(() => fs.rmSync(home,{recursive:true,force:true}));
  const workspace = path.join(home,'original-workspace');
  const data = path.join(home,'.codex/session-board-ui');
  fs.mkdirSync(workspace); fs.mkdirSync(data,{recursive:true});
  fs.writeFileSync(path.join(data,'trae-native-workspaces.json'),JSON.stringify({workspaces:[workspace]}));
  fs.writeFileSync(path.join(data,'token'),'token');
  const Module = require('node:module');
  const originalLoad = Module._load, originalHome = os.homedir;
  const vscode = {workspace:{isTrusted:true,workspaceFolders:[{uri:{fsPath:'/different-editor-folder'}}]},
    window:{createOutputChannel:() => ({appendLine(){},dispose(){}})},commands:{},env:{appRoot:home}};
  Module._load = function (name,...args) { return name === 'vscode' ? vscode : originalLoad.call(this,name,...args); };
  os.homedir = () => home;
  const entry = require.resolve('../scripts/trae_native_extension/extension.cjs');
  delete require.cache[entry];
  const extension = require(entry);
  try {
    await extension.activate({subscriptions:[]});
    const socket = '/tmp/session-board-trae-'+process.getuid()+'-'+digest(fs.realpathSync(workspace)).slice(0,16)+'.sock';
    assert.equal(fs.lstatSync(socket).isSocket(),true);
  } finally {
    await extension.deactivate();
    Module._load = originalLoad; os.homedir = originalHome; delete require.cache[entry];
  }
});


test('separate relay instances keep sockets, tokens, journals and lifecycle independent on the same TRAE host', async t => {
  const f = fixture(t);
  const secondData = path.join(f.data, 'independent-board');
  fs.mkdirSync(secondData); fs.writeFileSync(path.join(secondData,'token'),'second-token');
  const secondSocket = path.join(secondData,'relay.sock');
  const other = createRelay({workspace:f.msg.workspace,data:secondData,socketPath:secondSocket,
    commands:f.commands,appRoot:path.join(f.data,'app'),verifiedContract:{files:{'fixture.mjs':digest('verified native fixture')}}});
  await f.relay.start(); await other.start();
  t.after(() => other.close());
  assert.equal(fs.lstatSync(f.socketPath).isSocket(),true);
  assert.equal(fs.lstatSync(secondSocket).isSocket(),true);
  const otherMsg = {...f.msg,token:'second-token'};
  await assert.rejects(other.handle(f.msg), /Unauthorized/);
  assert.equal((await f.relay.handle(f.msg)).state,'invoking');
  await next(); f.setIdle(false);
  // Both adapters read the same native host state, without a shared backend or lock.
  const busy=await other.handle(otherMsg);assert.equal(busy.notSent,true);
  assert.equal(f.calls.filter(c => c.name === contract.sendCommand).length,1);
  f.finish();await next();await next();f.setIdle(true);
  await f.relay.close();
  assert.equal(fs.lstatSync(secondSocket).isSocket(),true);
  const absent=await other.handle({...otherMsg,method:'receipt'});
  assert.equal(absent.state,'unknown'); // First project's same request ID is not this instance's receipt.
  assert.equal((await other.handle(otherMsg)).state,'invoking');
  await next();f.finish();await next();await next();
  assert.equal((await other.handle({...otherMsg,method:'receipt'})).state,'responded');
  assert.equal(f.calls.filter(c => c.name === contract.sendCommand).length,2);
});


test('own uninstall marker blocks revival and authenticated shutdown preserves an active original request', async t => {
  const f=fixture(t);await f.relay.start();t.after(() => f.relay.close());
  await f.relay.handle(f.msg);await next();
  const pending=await f.relay.handle({...f.msg,method:'shutdown'});
  assert.equal(pending.ok,false);assert.equal(pending.pending_requests,1);
  f.finish();await next();await next();
  fs.writeFileSync(path.join(f.data,'service-disabled.json'),'{"disabled":true}');
  const health=await f.relay.handle({...f.msg,method:'health'});
  assert.equal(health.disabled,true);assert.equal(health.data_dir,f.data);
  const disabled=await f.relay.handle({...f.msg,requestId:'new-disabled-request',prompt:f.msg.prompt.replaceAll(f.msg.requestId,'new-disabled-request')});
  assert.equal(disabled.notSent,true);assert.equal(disabled.disabled,true);
  const stopped=await f.relay.handle({...f.msg,method:'shutdown'});
  assert.equal(stopped.ok,true);assert.equal(stopped.shutdown,true);
  await next();await next();
  assert.equal(fs.existsSync(f.socketPath),false);
  const restarted=createRelay({workspace:f.msg.workspace,data:f.data,socketPath:f.socketPath,
    commands:f.commands,appRoot:path.join(f.data,'app'),verifiedContract:{files:{'fixture.mjs':digest('verified native fixture')}}});
  t.after(() => restarted.close());
  await assert.rejects(restarted.start(),/uninstalled/);
  assert.equal(fs.existsSync(f.socketPath),false);
});
