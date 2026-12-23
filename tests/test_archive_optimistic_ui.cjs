'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const scripts = path.join(__dirname, '../web/src/legacy');
const source = ['task-list.js', 'refresh.js']
  .map(name => fs.readFileSync(path.join(scripts, name), 'utf8')).join('\n');

function createBoard(archived = [false, false, false], {relay = false} = {}) {
  const rows = archived.map((status, index) => ({
    session_id: String(index + 1), project_name: index < 2 ? 'project' : 'other',
    board_archived: status, content_stamp: 'same', status: 'completed',
  }));
  const requests = [];
  const renders = [];
  const detail = [];
  const elements = new Map();
  const request = (url, options) => new Promise((resolve, reject) => {
    requests.push({url, payload: JSON.parse(options.body), resolve, reject});
  });
  let snapshot = rows;
  const sandbox = {
    tasks: rows.map(row => ({...row})),
    selected: '1',
    lastMessagesAt: Date.now(),
    shownStamp: 'same',
    serverMessages: [],
    syncFailed: false,
    draft: null,
    antigravityStatus: null,
    messageNodes: new Map(),
    renderConversation() {},
    refreshMessages() {},
    refreshFollowup() {},
    refreshQuestions() {},
    showSync() {},
    prefetchConversations() {},
    setTimeout: () => 1,
    clearTimeout() {},
    listSignature: 'cached',
    uiText: (_key, fallback, params) => fallback.replace('{error}', params?.error || ''),
    $: id => {
      if (!elements.has(id)) elements.set(id, {});
      return elements.get(id);
    },
    fetchBoardJson: async url => {
      assert.match(url, /^\/api\/sessions(?:\?|$)/);
      return {sessions: snapshot.map(row => ({...row}))};
    },
    fetch: relay ? () => assert.fail('Expected the relay transport') : request,
    Tatai: relay ? {net: {transport: {request}}} : undefined,
    showTask() { detail.push(sandbox.tasks.find(row => row.session_id === sandbox.selected)?.board_archived); },
    recordRender(visible, notice) {
      renders.push({visible: Array.from(visible, row => row.session_id),
        archived: sandbox.tasks.filter(row => row.board_archived).length, notice});
    },
  };
  vm.createContext(sandbox);
  vm.runInContext(source + `
    renderList=()=>recordRender(visibleTasks(),listNotice);
    globalThis.showArchive=()=>{statusFilter='archived';renderList()};
    globalThis.overrideCount=()=>pendingArchiveOverrides.size;
  `, sandbox);
  return {
    sandbox, requests, renders, detail,
    poll: async (next = rows) => {
      snapshot = next;
      await sandbox.refreshOnce();
      assert.equal(elements.get('connection').className, 'connection');
    },
    assertVisible(visible, count) {
      const last = renders.at(-1);
      assert.deepEqual(last.visible, visible);
      assert.equal(last.archived, count);
    },
  };
}

test('archive immediately removes the selected row and masks stale list polling through acknowledgement', async () => {
  const board = createBoard();
  const {sandbox, requests, detail} = board;
  const button = {};
  const action = sandbox.setArchived('1', true, button);
  board.assertVisible(['2', '3'], 1);
  assert.equal(detail.at(-1), true);
  assert.equal(button.disabled, true);
  assert.deepEqual(requests[0].payload, {archived: true});
  await board.poll();
  board.assertVisible(['2', '3'], 1);
  requests[0].resolve({ok: true});
  await action;
  await board.poll();
  board.assertVisible(['2', '3'], 1);
  await board.poll(sandbox.tasks);
  assert.equal(sandbox.overrideCount(), 0);
  assert.equal(button.disabled, false);
});

test('a failed single archive rolls back the newest polled row and selected detail', async () => {
  const board = createBoard();
  const {sandbox, requests, renders, detail} = board;
  const action = sandbox.setArchived('1', true, {});
  await board.poll();
  requests[0].reject(new Error('连接中断'));
  await action;
  board.assertVisible(['1', '2', '3'], 0);
  assert.equal(detail.at(-1), false);
  assert.match(renders.at(-1).notice, /归档失败.*连接中断/);
  assert.equal(sandbox.overrideCount(), 0);
});

test('project archive and restore immediately update the list, with per-session rollback through relay', async () => {
  const board = createBoard([false, false, false], {relay: true});
  const {sandbox, requests, renders} = board;
  const archive = sandbox.setProjectArchived(sandbox.tasks.slice(0, 2), true, {});
  board.assertVisible(['3'], 2);
  await board.poll();
  board.assertVisible(['3'], 2);
  requests[0].resolve({ok: true});
  requests[1].resolve({ok: true});
  await archive;
  const oldArchiveRows = sandbox.tasks.map(task => ({...task}));
  sandbox.showArchive();
  board.assertVisible(['1', '2'], 2);

  const restore = sandbox.setProjectArchived(sandbox.tasks.slice(0, 2), false, {});
  board.assertVisible([], 0);
  await board.poll(oldArchiveRows);
  board.assertVisible([], 0);
  requests[3].resolve({ok: false, status: 403});
  await new Promise(resolve => setImmediate(resolve));
  board.assertVisible(['2'], 1);
  requests[2].resolve({ok: true});
  await restore;
  board.assertVisible(['2'], 1);
  assert.match(renders.at(-1).notice, /恢复失败.*网关/);
  await board.poll(oldArchiveRows);
  board.assertVisible(['2'], 1);
});

test('rapid reversal orders the remote writes and rolls back to the last confirmed state', async () => {
  const board = createBoard();
  const {sandbox, requests} = board;
  const archive = sandbox.setArchived('1', true, {});
  const restore = sandbox.setArchived('1', false, {});
  board.assertVisible(['1', '2', '3'], 0);
  assert.equal(requests.length, 1);
  requests[0].resolve({ok: true});
  await archive;
  assert.deepEqual(requests[1].payload, {archived: false});
  requests[1].resolve({ok: false, status: 500});
  await restore;
  board.assertVisible(['2', '3'], 1);
});
