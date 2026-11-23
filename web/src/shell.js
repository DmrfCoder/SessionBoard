// Entry of the relay web shell's module bundle (web/build.mjs --shell). The shell is the same board page,
// served by the relay's domain, reaching the computer only through the end-to-end encrypted relay
// transport. This file runs before the legacy scripts (like bridge.js does in the local page) and:
//
// - sets up the global bridge `Tatai` with Tatai.net on the relay transport (the legacy scripts start
//   making requests at once; they wait until the connection is up), plus Tatai.relay = {mode, connection};
// - on /pair#v=1&a=...&s=...: reads the fragment and erases it from the address bar at once, then runs the
//   pairing page (remote/pages.js) and, once paired, enters the board in place;
// - elsewhere: picks the paired computer to show (remote/records.js) and connects, or explains that this
//   browser must be paired first; shows the relay status (remote/status-bar.js); when the computer has
//   removed this device or the key is gone, clears the record and explains how to pair again.
//
// Whether a page uses this bundle or bridge.js is decided at build time: the local service's page
// (assets/dashboard.html) never contains this code, so it can only ever talk to its own server directly.

import { createApprovals } from './approvals/index.js';
import { createCapabilities } from './capabilities.js';
import { createHealth } from './health/index.js';
import { createI18n } from './i18n/index.js';
import { createNet } from './net/transport.js';
import { createRelayTransport } from './net/relay.js';
import { cryptoAvailable } from './relay/crypto.js';
import { COPY } from './remote/copy.js';
import { RelayConnection } from './remote/connection.js';
import { overlay } from './remote/dom.js';
import { openLink, relayEndpoint } from './remote/link.js';
import { messagePage, needPairingPage, pairingPage } from './remote/pages.js';
import { PairingFlow, defaultDeviceName, parsePairingFragment } from './remote/pairing.js';
import { chooseActive, forgetActive, listRecords, rememberActive } from './remote/records.js';
import { mountStatusBar } from './remote/status-bar.js';
import { ShellKeyStore } from './remote/store.js';
import { createSettings } from './settings/index.js';

const win = globalThis;
const doc = win.document;
const loc = win.location;

const endpoint = relayEndpoint(loc);
const keys = new ShellKeyStore();
const connection = new RelayConnection({url: endpoint, store: keys});
const transport = createRelayTransport({connection, document: doc});

const capabilities = createCapabilities({isRelay: true});
const net = createNet(transport);
net.isRelay = true;
const i18n = createI18n();
const approvals = createApprovals({net, i18n, capabilities, document: doc});
const settings = createSettings({net, i18n, isRelay: true, document: doc});
const health = createHealth({net, i18n, isRelay: true, capabilities, document: doc});

win.Tatai = {
  capabilities,
  net,
  shell: {mode: 'relay', strictCsp: true},
  relay: {mode: 'relay', connection},
  i18n,
  approvals,
  settings,
  health,
};

// The pairing secret must not stay in the address bar, history or synced bookmarks (specification 5.1).
const pairing = loc.pathname === '/pair';
const fragment = pairing ? loc.hash : '';
if (pairing && loc.hash) win.history.replaceState(win.history.state, '', '/pair');

win.addEventListener('online', () => connection.nudge());
doc.addEventListener('visibilitychange', () => { if (doc.visibilityState === 'visible') connection.nudge(); });
win.addEventListener('pagehide', (event) => { if (!event.persisted) { approvals.dispose(); transport.dispose(); } });

const reload = () => loc.replace('/');

function showFavicon() {
  let shown = false;
  connection.subscribe((status) => {
    if (shown || status.state !== 'connected') return;
    shown = true;
    const link = doc.createElement('link');
    link.rel = 'icon';
    link.type = 'image/png';
    win.Tatai.net.image('/api/host-icons/claude.png', (url) => { link.href = url; doc.head.append(link); });
  });
}

function cryptoPage(layer) {
  connection.stop('crypto');
  messagePage(layer, doc, {title: COPY.cryptoTitle, body: COPY.reason.crypto});
}

// Explain a terminal state of the connection over the board.
function explain(reason, records) {
  const layer = overlay(doc);
  const open = (record) => { rememberActive(record.agentId); reload(); };
  if (reason === 'revoked' || reason === 'keyLost') {
    needPairingPage(layer, doc, {records, onOpen: open, title: reason === 'revoked' ? COPY.removedTitle : COPY.keyLostTitle,
      lead: `${COPY.reason[reason]}。${COPY.reconnectAdvice}`});
  } else if (reason === 'unpaired') {
    needPairingPage(layer, doc, {records, onOpen: open});
  } else if (reason === 'crypto') {
    cryptoPage(layer);
  } else {
    messagePage(layer, doc, {title: COPY.reason[reason] ?? COPY.reason.stopped, body: COPY.reconnectAdvice,
      actions: [[COPY.refreshPage, reload, true]]});
  }
}

// Connect to `active` and show the board with the relay status.
function enterBoard(active, records) {
  rememberActive(active.agentId);
  mountStatusBar(doc, connection, {
    records, active,
    onSwitch: (record) => { rememberActive(record.agentId); reload(); },
    onForget: async (record) => {
      if (!win.confirm(COPY.forgetConfirm(record.agentName || COPY.computerFallback))) return;
      await keys.delete(record.agentId).catch(() => {});
      forgetActive();
      reload();
    },
  });
  showFavicon();
  let explained = false;
  connection.subscribe(async (status) => {
    if (!status.terminal || status.reason === 'stopped' || explained) return;
    explained = true;
    const rest = await listRecords(keys).catch(() => []);
    explain(status.reason, rest.filter((r) => r.agentId !== active.agentId));
  });
  connection.start(active.agentId);
}

async function board() {
  if (!cryptoAvailable()) return explain('crypto', []);
  let records;
  try {
    records = await listRecords(keys);
  } catch {
    connection.stop('storage');
    return explain('storage', []);
  }
  const active = chooseActive(records);
  if (!active) {
    connection.stop('unpaired');
    return explain('unpaired', []);
  }
  enterBoard(active, records);
}

async function pair() {
  const layer = overlay(doc);
  if (!cryptoAvailable()) return cryptoPage(layer);
  await keys.ready();
  const records = await listRecords(keys).catch(() => []);
  const parsed = parsePairingFragment(fragment);
  if (!parsed.ok) {
    const [title, body] = {
      missing: [COPY.linkMissingTitle, COPY.linkMissingBody],
      malformed: [COPY.linkMalformedTitle, COPY.linkMalformedBody],
      version: [COPY.linkVersionTitle, COPY.linkVersionBody],
    }[parsed.problem];
    const actions = parsed.problem === 'version' ? [[COPY.refreshPage, () => loc.reload(), true]] : [];
    if (records.length) actions.push([COPY.backToBoard, reload, !actions.length]);
    connection.stop('pairing');
    return messagePage(layer, doc, {title, body, actions});
  }
  const flow = new PairingFlow({
    fragment: parsed.fragment,
    store: keys,
    openLink: ({store}) => openLink({url: endpoint, store}),
  });
  let entered = false;
  pairingPage(layer, doc, flow, {
    defaultName: defaultDeviceName(win.navigator?.userAgent ?? '', {touch: (win.navigator?.maxTouchPoints ?? 0) > 1}),
    storageWarning: keys.persistent ? null : COPY.storageMissing,
    onDone: async (record) => {
      if (entered) return;
      entered = true;
      layer.close();
      win.history.replaceState(win.history.state, '', '/');
      enterBoard(record, await listRecords(keys).catch(() => [record]));
    },
  });
}

(pairing ? pair() : board()).catch(() => explain('stopped', []));
