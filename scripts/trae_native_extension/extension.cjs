'use strict';
const vscode = require('vscode');
const fs = require('node:fs');
const path = require('node:path');
const os = require('node:os');
const net = require('node:net');
const {createRelay,digest} = require('./relay.cjs');
const relays = [];
async function activate(context) {
  const output = vscode.window.createOutputChannel('Session Board Original Session');
  context.subscriptions.push(output);
  const data = path.join(os.homedir(),'.codex/session-board-ui');
  const config = path.join(data,'trae-native-workspaces.json');
  if (fs.existsSync(path.join(data,'service-disabled.json')) || !fs.existsSync(config) || !vscode.workspace.isTrusted) {
    output.appendLine('No workspace authorization, or workspace is untrusted');
    return;
  }
  const approved = JSON.parse(fs.readFileSync(config,'utf8')).workspaces;
  if (!Array.isArray(approved)) return;
  // TRAE Agent windows switch folders across conversations. Their editor's
  // current folder is not the owning conversation's cwd. Listen only for the
  // explicit installer authorization; every send still verifies the native ID.
  for (const authorizedPath of approved) {
    if (typeof authorizedPath !== 'string' || !fs.existsSync(authorizedPath)) continue;
    const workspace = fs.realpathSync(authorizedPath);
    const socketPath = '/tmp/session-board-trae-'+process.getuid()+'-'+digest(workspace).slice(0,16)+'.sock';
    if (fs.existsSync(socketPath)) {
      const live = await new Promise(resolve => {
        const client = net.connect(socketPath);
        client.once('connect', () => { client.destroy(); resolve(true); });
        client.once('error', error => {
          client.destroy();
          resolve(error.code !== 'ECONNREFUSED' && error.code !== 'ENOENT');
        });
      });
      if (live) { output.appendLine('Another TRAE window owns '+workspace); continue; }
      const stat = fs.lstatSync(socketPath);
      if (!stat.isSocket() || stat.uid !== process.getuid()) continue;
      fs.unlinkSync(socketPath);
    }
    const relay = createRelay({workspace,data,socketPath,commands:vscode.commands,appRoot:vscode.env.appRoot});
    try {
      await relay.start(); relays.push(relay);
      output.appendLine('Original-session channel listening for '+workspace);
    } catch (error) { output.appendLine(error.message); }
  }
}
async function deactivate() { for (const relay of relays) await relay.close(); }
module.exports = {activate,deactivate};
