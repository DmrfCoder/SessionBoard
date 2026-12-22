import assert from 'node:assert/strict';
import test from 'node:test';
import vm from 'node:vm';
import { createRequire } from 'node:module';

import { StreamLimiter } from '../web/src/net/streams.js';
import { inferRelayPriority } from '../web/src/net/relay.js';
import { ImageCache } from '../web/src/net/images.js';

const require = createRequire(import.meta.url);
const { legacy } = require('./harness/frontend.cjs');

test('StreamLimiter orders high > normal > low and caps low-priority bulk concurrency', async () => {
  const limiter = new StreamLimiter(8); // lowLimit = 2
  const low1 = await limiter.acquire(null, 'low');
  const low2 = await limiter.acquire(null, 'low');
  assert.equal(limiter.active, 2);

  // 3rd low-priority request must queue even though 6 slots remain for high/normal!
  let low3Acquired = false;
  const low3Promise = limiter.acquire(null, 'low').then((rel) => { low3Acquired = true; return rel; });
  await Promise.resolve();
  assert.equal(low3Acquired, false);
  assert.equal(limiter.waiting, 1);

  // High and normal requests still start immediately without waiting on bulk streams.
  const high1 = await limiter.acquire(null, 'high');
  const norm1 = await limiter.acquire(null, 'normal');
  assert.equal(limiter.active, 4);

  // Fill remaining slots and verify high jumps ahead of normal when a slot frees.
  const fillers = await Promise.all(Array.from({ length: 4 }, () => limiter.acquire(null, 'normal')));
  assert.equal(limiter.active, 8);
  const order = [];
  const normQueued = limiter.acquire(null, 'normal').then((rel) => { order.push('normal'); return rel; });
  const highQueued = limiter.acquire(null, 'high').then((rel) => { order.push('high'); return rel; });

  fillers[0]();
  const relHigh = await highQueued;
  fillers[1]();
  const relNorm = await normQueued;
  assert.deepEqual(order, ['high', 'normal']);

  // Releasing a low-priority slot unblocks the waiting 3rd low-priority stream.
  low1();
  const relLow3 = await low3Promise;
  assert.equal(low3Acquired, true);

  for (const rel of [low2, relLow3, high1, norm1, relHigh, relNorm, ...fillers.slice(2)]) rel();
  assert.equal(limiter.active, 0);
  assert.equal(limiter.waiting, 0);
});

test('inferRelayPriority classifies control/list/writes high and images/file-raw low', () => {
  const sid = '00000000-0000-0000-0000-000000000001';
  assert.equal(inferRelayPriority('GET', '/api/sessions?include_archived=0'), 'high');
  assert.equal(inferRelayPriority('GET', '/api/summary'), 'high');
  assert.equal(inferRelayPriority('GET', `/api/sessions/${sid}/messages`), 'high');
  assert.equal(inferRelayPriority('POST', `/api/sessions/${sid}/followup`), 'high');
  assert.equal(inferRelayPriority('GET', `/api/sessions/${sid}/images/0/0`), 'low');
  assert.equal(inferRelayPriority('GET', `/api/sessions/${sid}/uploads/abc.png`), 'low');
  assert.equal(inferRelayPriority('GET', `/api/sessions/${sid}/file-raw?path=a.png`), 'low');
  assert.equal(inferRelayPriority('GET', '/api/models'), 'normal');
});

test('ImageCache enforces maxConcurrentFetches and exposes synchronous peek()', async () => {
  let inFlight = 0;
  let peakInFlight = 0;
  const resolvers = [];
  let seq = 0;
  const urlApi = {
    createObjectURL: () => `blob:img-${++seq}`,
    revokeObjectURL: () => {},
  };
  const cache = new ImageCache({
    maxConcurrentFetches: 2,
    URL: urlApi,
    observe: false,
    document: null,
    fetchImage: (path) => {
      inFlight++;
      peakInFlight = Math.max(peakInFlight, inFlight);
      return new Promise((resolve) => {
        resolvers.push(() => {
          resolve({
            ok: true,
            status: 200,
            blob: async () => {
              inFlight--;
              return new Blob([path], { type: 'image/png' });
            },
          });
        });
      });
    },
  });

  const paths = Array.from({ length: 6 }, (_, i) => `/api/sessions/00000000-0000-0000-0000-000000000001/images/0/${i}`);
  const promises = paths.map((p) => cache.get(p));
  await new Promise((r) => setImmediate(r));
  assert.equal(peakInFlight, 2);
  assert.equal(inFlight, 2);
  assert.equal(cache.peek(paths[0]), null);

  while (resolvers.length || inFlight > 0) {
    const next = resolvers.shift();
    if (next) next();
    await new Promise((r) => setImmediate(r));
  }
  const urls = await Promise.all(promises);
  assert.equal(peakInFlight, 2);
  assert.equal(cache.peek(paths[0]), urls[0]);
  cache.dispose();
});

test('relay refresh defaults to include_archived=0, merges since_rev deltas, and loads archived on demand', async () => {
  const requests = [];
  const elements = new Map();
  const $ = (id) => {
    if (!elements.has(id)) elements.set(id, { textContent: '', className: '', title: '', classList: { toggle() {} } });
    return elements.get(id);
  };
  const active1 = { session_id: 's1', title: 'Active 1', provider: 'codex', status: 'running', content_stamp: 'c1', updated_at: 100, board_archived: false };
  const active2 = { session_id: 's2', title: 'Active 2', provider: 'claude', status: 'completed', content_stamp: 'c2', updated_at: 90, board_archived: false };
  const archived1 = { session_id: 's3', title: 'Archived 1', provider: 'codex', status: 'completed', content_stamp: 'c3', updated_at: 50, board_archived: true };

  let nextReply = null;
  const sandbox = {
    Map, Set, Array, Object, Date, Number, Boolean, String, Math, Promise, JSON,
    encodeURIComponent,
    setTimeout, clearTimeout,
    document: { visibilityState: 'visible' },
    matchMedia: () => ({ matches: false }),
    tasks: [],
    selected: null,
    draft: null,
    statusFilter: 'all',
    showArchived: false,
    initialTasksLoaded: false,
    tasksHydratedFromCache: false,
    refreshBusy: null,
    refreshAgain: false,
    serverMessages: [],
    messageNodes: new Map(),
    antigravityStatus: null,
    shownStamp: null,
    syncFailed: false,
    lastMessagesAt: 0,
    Tatai: { net: { transport: { name: 'relay' } } },
    $,
    uiText: (_k, fb) => fb,
    activeComputerScope: () => 'pc:mac:',
    currentComputerEpoch: () => 'ep1',
    isCurrentComputerEpoch: (ep) => ep === 'ep1',
    renderList() {},
    showTask() {},
    showSync() {},
    renderConversation() {},
    prefetchConversations() {},
    refreshMessages() {},
    refreshFollowup() {},
    refreshQuestions() {},
    selectedProvider: () => 'codex',
    pathSelection: () => null,
    fetchBoardJson: async (path, opts) => {
      requests.push({ path, priority: opts?.priority });
      return nextReply(path);
    },
  };
  vm.createContext(sandbox);
  vm.runInContext(legacy('refresh.js'), sandbox);

  // 1. Cold open on relay requests include_archived=0 with high priority.
  nextReply = () => ({
    booted_at: 1,
    include_archived: false,
    archived_count: 1,
    archived_by_host: { codex: 1 },
    sessions_rev: 'r1',
    sessions: [active1, active2],
  });
  await sandbox.refreshOnce();
  assert.equal(requests[0].path, '/api/sessions?include_archived=0');
  assert.equal(requests[0].priority, 'high');
  assert.deepEqual(Array.from(sandbox.tasks, (t) => t.session_id), ['s1', 's2']);
  assert.equal(elements.get('total').textContent, 3); // 2 active + 1 excluded archived
  assert.equal(sandbox.serverExcludedArchivedCount('all'), 1);
  assert.equal(sandbox.serverExcludedArchivedCount('codex'), 1);
  assert.equal(sandbox.serverExcludedArchivedCount('claude'), 0);

  // 2. Next refresh sends since_rev=r1 and applies delta upsert + remove cleanly.
  nextReply = () => ({
    booted_at: 1,
    delta: true,
    base_rev: 'r1',
    sessions_rev: 'r2',
    include_archived: false,
    archived_count: 2,
    archived_by_host: { codex: 1, claude: 1 },
    upserted: [{ ...active1, title: 'Active 1 Updated', content_stamp: 'c1b' }],
    removed: ['s2'],
  });
  await sandbox.refreshOnce();
  assert.equal(requests[1].path, '/api/sessions?include_archived=0&since_rev=r1');
  assert.deepEqual(Array.from(sandbox.tasks, (t) => [t.session_id, t.title]), [['s1', 'Active 1 Updated']]);
  assert.equal(elements.get('total').textContent, 3); // 1 active + 2 excluded archived

  // 3. Switching to archived view requests include_archived=1 and merges archived rows.
  sandbox.statusFilter = 'archived';
  sandbox.showArchived = true;
  nextReply = () => ({
    booted_at: 1,
    include_archived: true,
    archived_count: 1,
    archived_by_host: { codex: 1 },
    sessions_rev: 'r3',
    sessions: [active1, archived1],
  });
  await sandbox.refreshOnce();
  assert.equal(requests[2].path, '/api/sessions?include_archived=1&since_rev=r2');
  assert.deepEqual(Array.from(sandbox.tasks, (t) => t.session_id), ['s1', 's3']);
  assert.equal(sandbox.serverExcludedArchivedCount('all'), 0);
});
