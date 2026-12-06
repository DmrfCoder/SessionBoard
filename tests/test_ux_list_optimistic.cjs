'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const legacyDir = path.join(__dirname, '../web/src/legacy');
const source = ['task-row', 'task-list', 'conversation', 'navigation', 'computer-switch', 'refresh']
  .map(name => fs.readFileSync(path.join(legacyDir, name + '.js'), 'utf8')).join('\n');

function deferred() {
  let resolve, reject;
  const promise = new Promise((yes, no) => { resolve = yes; reject = no; });
  return {promise, resolve, reject};
}

function response(status = 200, data = {}) {
  return {ok: status < 400, status, json: async () => data, text: async () => JSON.stringify(data)};
}

const original = {
  session_id: 'same-session', title: '原标题', auto_title: '原标题', custom_title: null,
  status: 'completed', pinned: false, unread: true,
};

function board() {
  const requests = [], toasts = [], rendered = [], persisted = new Map();
  const aborts = [], elements = new Map();
  let active = 'local';
  let time = 100000;
  let polled = {...original};
  let nextPoll;
  const noop = () => {};
  function element(id) {
    if (!elements.has(id)) {
      elements.set(id, {
        value: '', setAttribute: noop, replaceChildren: noop,
        classList: {add: noop, remove: noop, toggle: noop, contains: () => true},
      });
    }
    return elements.get(id);
  }
  const requestFor = computer => (url, init) => {
    const result = deferred();
    requests.push({computer, url, payload: JSON.parse(init.body), ...result});
    return result.promise;
  };
  const transport = {request: async () => response(200, {sessions: [{...polled}]})};
  const ctx = vm.createContext({
    tasks: [{...original}], selected: original.session_id, draft: null,
    serverMessages: [], messageNodes: new Map(), shownStamp: null,
    lastMessagesAt: 0, syncFailed: false, antigravityStatus: null,
    readingIds: new Set(), confirmationBySession: new Map(), optimisticBySession: new Map(),
    messagesAbort: null, pollTimer: null, kickTimer: null, lastSelectedRunning: null,
    listSignature: '', listScrollFrame: 0, selectionGeneration: 0,
    list: element('list'), messages: element('messages'), modelCatalog: [],
    conversationScroller: {reset: noop},
    promptDrafts: {save: noop, load: () => ''},
    localStorage: {getItem: () => null},
    finalOnlyKey: 'final-only:',
    matchMedia: () => ({matches: true}),
    boardSnapshotCache: {save: (scope, data) => persisted.set(scope, data.tasks)},
    computerCacheScope: id => id === 'local' ? '' : 'pc:' + id + ':',
    fetch: (...args) => requestFor(active)(...args), fetchBoardJson: async () => {
      const wait = nextPoll;
      nextPoll = null;
      const sessions = [{...polled}];
      if (wait) await wait.promise;
      return {sessions};
    },
    Tatai: {
      net: {get transport() { return {request: requestFor(active)}; }},
      computers: {activeId: () => active, transportFor: () => transport},
      toast: {show: (message, tone) => toasts.push({message, tone})},
    },
    Date: class extends Date { static now() { return time; } },
    readJson: async reply => reply.json(),
    uiText: (_key, fallback, params) => fallback.replace('{error}', params?.error ?? ''),
    setTimeout: () => 1, clearTimeout: noop, cancelAnimationFrame: noop, $: element,
    abortFollowupFetch: () => aborts.push('followup'),
    abortConfirmationFetch: () => aborts.push('confirmation'),
    recordRender: (task, notice) => rendered.push({task: {...task}, notice}),
    showTask: noop, showSync: noop, refreshQuestions: noop, refreshFollowup: noop,
    refreshMessages: noop, prefetchConversations: noop, connectEvents: noop, schedulePoll: noop,
    loadModels: noop, loadUsageLimits: noop, loadClaudeUsage: noop, loadAntigravityUsage: noop,
    renderQuestions: noop, refreshConfirmation: noop, schedulePromptResize: noop, clearPendingPhotos: noop,
  });
  vm.runInContext(source + `
    renderList=()=>recordRender(tasks.find(task=>task.session_id===selected),listNotice);
    showCachedConversation=()=>{};
    let finalOnly, pendingRead, interruptNotice, shownRevision, renderedCount, lastWasProcess,
      followup, quote, questionGroups, questionSignature, questionConnected, chosenModel,
      chosenEffort, settingsSignature, staleSince, fullReload;
    storedTask=(id)=>computerSnapshots.get(id)?.tasks[0];
    storedRunningCount=(id)=>computerSnapshots.get(id)?.runningCount;
    seedComputer=(id, task)=>computerSnapshots.set(id,{tasks:[{...task}],syncedAt:Date.now(),modelCatalog:[{}]});
    syncComputer=async id=>{
      bgSyncEntries.set(id,{modelsLoaded:true});
      await syncBackgroundComputer(id);
      bgSyncEntries.delete(id);
    };
    failedDraft=(scope,id)=>failedSessionTitleDrafts.get(scope+id)?.value;
  `, ctx);
  ctx.seedComputer('local', original);
  ctx.seedComputer('peer', original);
  return {
    ctx, requests, aborts, rendered, persisted, toasts,
    current: () => ctx.tasks[0],
    expire: () => { time += 6000; },
    delayNextPoll: () => { nextPoll = deferred(); return nextPoll; },
    poll(task = original) { polled = task; return ctx.refreshOnce(); },
    switchTo(id) {
      const prevId = active;
      active = id;
      ctx.handleComputerSwitched({prevId, id});
    },
  };
}

test('switching computers caches confirmed team status and counts while a team action is pending', () => {
  const b = board();
  const confirmed = {...original, team: {enabled: true, status: 'failed'}};
  const optimistic = {...confirmed, status: 'running', team: {...confirmed.team, status: 'running'}};
  b.ctx.tasks = [optimistic];
  b.ctx.teamGateSnapshotTasks = tasks => {
    assert.equal(tasks[0], optimistic);
    return [confirmed];
  };
  b.switchTo('peer');
  assert.equal(b.ctx.storedTask('local').status, 'completed');
  assert.equal(b.ctx.storedTask('local').team.status, 'failed');
  assert.equal(b.ctx.storedRunningCount('local'), 0);
  assert.equal(optimistic.team.status, 'running');
});

test('pin immediately changes the rendered row, deduplicates both entry points and masks stale foreground/background snapshots', async () => {
  const b = board();
  const id = original.session_id;
  const change = b.ctx.setPinned(id, true);
  assert.equal(b.current().pinned, true);
  assert.equal(b.rendered.at(-1).task.pinned, true);
  assert.ok(b.current().pinned_at > 0);
  assert.equal(await b.ctx.setPinned(id, false), false);
  assert.equal(b.requests.length, 1);
  await b.poll();
  assert.equal(b.current().pinned, true);
  assert.equal(b.persisted.get('')[0].pinned, false);

  b.switchTo('peer');
  assert.equal(b.current().pinned, false, 'a matching session ID on another computer is isolated');
  b.requests[0].resolve(response(200, {pinned_at: 123}));
  assert.equal(await change, true);
  await b.ctx.syncComputer('local');
  assert.equal(b.ctx.storedTask('local').pinned_at, 123);
  b.switchTo('local');
  assert.equal(b.current().pinned, true);

  const unpin = b.ctx.setPinned(id, false);
  assert.equal(b.current().pinned, false);
  b.requests[1].reject(Error('网络中断'));
  assert.equal(await unpin, false);
  assert.equal(b.current().pinned, true);
  await b.poll();
  assert.equal(b.current().pinned, true, 'failed reversal preserves the previous settled pin');
  assert.match(b.toasts[0].message, /取消置顶失败.*网络中断/);
  assert.equal(b.toasts[0].tone, 'error');
  const delayed = b.delayNextPoll();
  const stalePoll = b.poll();
  b.expire();
  delayed.resolve();
  await stalePoll;
  assert.equal(b.current().pinned, true, 'a poll started inside the window remains guarded after it expires');
  await b.poll();
  assert.equal(b.current().pinned, false, 'new polling takes over after the settled window');
});

test('rename updates instantly, preserves the transport for the 403 fallback and keeps failed drafts scoped', async () => {
  const b = board();
  const id = original.session_id;
  const edit = b.ctx.persistSessionCustomTitle(id, '  新标题  ');
  assert.equal(b.current().title, '新标题');
  await b.poll();
  assert.equal(b.current().title, '新标题');
  assert.equal(b.persisted.get('')[0].title, original.title);
  b.requests[0].resolve(response(200, {title: '新标题', custom_title: '新标题'}));
  assert.equal(await edit, true);
  await b.poll();
  assert.equal(b.current().title, '新标题');

  const reset = b.ctx.persistSessionCustomTitle(id, '', {draft: '恢复默认前输入的草稿'});
  assert.equal(b.current().title, original.title);
  await b.poll();
  assert.equal(b.current().custom_title, null);
  b.switchTo('peer');
  b.requests[1].resolve(response(403));
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(b.requests[2].payload, {custom_title: '', mark_read: false});
  assert.equal(b.requests[2].computer, 'local');
  b.requests[2].resolve(response(500, {error: '写入失败'}));
  assert.equal(await reset, false);
  assert.equal(b.current().title, original.title);
  assert.equal(b.ctx.failedDraft('pc:peer:', id), undefined);
  b.switchTo('local');
  assert.equal(b.current().title, '新标题');
  assert.equal(b.ctx.failedDraft('', id), '恢复默认前输入的草稿');
  assert.match(b.toasts[0].message, /重命名失败.*写入失败/);
});

test('read works independently on two computers, rolls back with an error and holds an empty stamp only through the settled window', async () => {
  const b = board();
  const id = original.session_id;
  const localRead = b.ctx.markRead(id);
  assert.equal(b.current().unread, false);
  await b.poll();
  assert.equal(b.current().unread, false);
  assert.equal(b.persisted.get('')[0].unread, true);
  b.switchTo('peer');
  assert.equal(b.current().unread, true);
  const remoteRead = b.ctx.markRead(id);
  assert.deepEqual(b.requests.map(request => request.computer), ['local', 'peer']);
  b.requests[0].resolve(response());
  assert.equal(await localRead, true);
  b.requests[1].resolve(response(500));
  assert.equal(await remoteRead, false);
  assert.equal(b.current().unread, true);
  assert.match(b.toasts[0].message, /标为已读失败/);

  b.switchTo('local');
  assert.equal(b.current().unread, false);
  await b.poll();
  assert.equal(b.current().unread, false);
  await b.poll({...original, content_stamp: 'new-turn'});
  assert.equal(b.current().unread, true, 'new content is never suppressed by a write for an empty stamp');
});

test('bulk read retains its busy state and reports only the failed count', async () => {
  const b = board();
  b.ctx.tasks.push({...original, session_id: 'second-session'});
  const button = {};
  const markAll = b.ctx.markAllVisibleRead(b.ctx.tasks, button);
  assert.equal(button.disabled, true);
  assert.match(button.textContent, /正在标为已读/);
  assert.ok(b.ctx.tasks.every(task => !task.unread));
  await b.ctx.markAllVisibleRead(b.ctx.tasks, button);
  assert.equal(b.requests.length, 2);
  b.requests[0].resolve(response());
  b.requests[1].resolve(response(500));
  await markAll;
  assert.equal(button.disabled, false);
  assert.deepEqual(b.ctx.tasks.map(task => task.unread), [false, true]);
  assert.equal(b.toasts.length, 1);
  assert.match(b.toasts[0].message, /1 条会话标为已读失败/);
});

test('selection and computer switching abort both outstanding detail fetches', () => {
  const b = board();
  b.ctx.select(original.session_id);
  assert.deepEqual(b.aborts, ['followup', 'confirmation']);
  b.aborts.length = 0;
  b.switchTo('peer');
  assert.deepEqual(b.aborts, ['followup', 'confirmation', 'followup', 'confirmation']);
});

test('remote computer rename and reconnect react synchronously and reject duplicate writes', async () => {
  const {createLocalComputerManager} = await import('../web/src/computers/local-manager.js');
  const peer = {id: 'office', alias: '办公室', agentName: 'Mac', name: '办公室', state: 'offline'};
  const requests = [];
  let initialized = false;
  const manager = createLocalComputerManager({
    net: {use() {}},
    directFetch(url, init) {
      if (!initialized && url === '/api/peers') {
        initialized = true;
        return Promise.resolve(response(200, {peers: [peer]}));
      }
      const result = deferred();
      requests.push({url, init, ...result});
      return result.promise;
    },
  });
  await manager.refreshPeers();
  const current = () => manager.list().find(item => item.id === peer.id);
  const stalePoll = manager.refreshPeers();
  const rename = manager.rename(peer.id, '新备注');
  assert.equal(current().name, '新备注');
  assert.equal(await manager.rename(peer.id, '重复'), false);
  requests[1].resolve(response(200, {peer: {...peer, alias: '新备注', name: '新备注'}}));
  await rename;
  requests[0].resolve(response(200, {peers: [peer]}));
  await stalePoll;
  assert.equal(current().name, '新备注', 'a ready response from the old poll cannot restore the old alias');

  const retry = manager.reconnect(peer.id);
  assert.equal(current().state, 'connecting');
  assert.equal(await manager.reconnect(peer.id), false);
  assert.equal(requests.filter(item => item.url.endsWith('/reconnect')).length, 1);
  requests[2].resolve(response(500, {error: '连接失败'}));
  await assert.rejects(retry, /连接失败/);
  assert.equal(current().state, 'offline');

  const badRename = manager.rename(peer.id, '');
  assert.equal(current().name, 'Mac');
  requests[3].resolve(response(403, {error: '不能改名'}));
  await assert.rejects(badRename, /不能改名/);
  assert.equal(current().name, '新备注');

  const remove = manager.remove(peer.id);
  assert.equal(await manager.remove(peer.id), false);
  assert.ok(current(), 'the device stays visible until removal is confirmed');
  requests[4].resolve(response(500, {error: '解绑未完成'}));
  await assert.rejects(remove, /解绑未完成/);
  assert.ok(current(), 'a failed removal retains the device and can be retried');
  manager.dispose();
});
