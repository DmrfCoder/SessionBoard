// Entry of the relay web shell's module bundle (web/build.mjs --shell). The shell is the same board page,
// served by the relay's domain, reaching the computer only through the end-to-end encrypted relay
// transport. This file runs before the legacy scripts (like bridge.js does in the local page) and:
//
// - sets up the global bridge `Tatai` with Tatai.net on the relay transport;
// - on /<slug> (e.g. https://jofun.net/tower/xue): checks IndexedDB for a cached device key for <slug>; if
//   found, connects immediately with zero prompt; otherwise shows the 6-digit PIN unlock screen once, stores
//   the issued non-extractable device key in IndexedDB, and enters the board;
// - on /: connects to the remembered computer if already unlocked, otherwise shows the slug + 6-digit PIN
//   unlock screen;
// - keeps /pair#v=1&a=...&s=... compatible for direct link/QR tests.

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
import { extractUrlSlug, findBoardBaseMeta, openLink, readShellBase, relayBasePath, relayEndpoint } from './remote/link.js';
import { messagePage, pairingPage, pinUnlockPage } from './remote/pages.js';
import { PairingFlow, defaultDeviceName, parsePairingFragment } from './remote/pairing.js';
import { pinErrorMessage, unlockDeviceWithPin } from './remote/pin-unlock.js';
import { chooseActive, forgetActive, listRecords, recordProblem, rememberActive } from './remote/records.js';
import { mountStatusBar } from './remote/status-bar.js';
import { ShellKeyStore } from './remote/store.js';
import { createSettings } from './settings/index.js';
import { createTabBadge } from './tab-badge.js';

const win = globalThis;
const doc = win.document;
const loc = win.location;

const explicitBase = readShellBase(doc, loc.pathname || '');
const shellBase = explicitBase || relayBasePath(loc.pathname || '');
const urlSlug = extractUrlSlug(loc.pathname || '', explicitBase);
// When accessed via /<slug> without <meta name="board-base-path">, shellBase is '' (not '/<slug>').
const relayBase = explicitBase || (urlSlug ? '' : shellBase);

if (urlSlug) {
  const meta = findBoardBaseMeta(doc);
  if (meta?.setAttribute) meta.setAttribute('content', `${relayBase}/${urlSlug}`);
}

const endpoint = relayEndpoint(loc, relayBase);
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
const tabBadge = createTabBadge({document: doc, basePath: relayBase});

win.Tatai = {
  capabilities,
  net,
  shell: {mode: 'relay', strictCsp: true},
  relay: {mode: 'relay', connection},
  i18n,
  approvals,
  settings,
  health,
  tabBadge,
};

const pairing = loc.pathname === '/pair' || loc.pathname === `${relayBase}/pair`;
const fragment = pairing ? loc.hash : '';
if (pairing && loc.hash) win.history.replaceState(win.history.state, '', `${relayBase}/pair`);

win.addEventListener('online', () => connection.nudge());
doc.addEventListener('visibilitychange', () => { if (doc.visibilityState === 'visible') connection.nudge(); });
win.addEventListener('pagehide', (event) => { if (!event.persisted) { approvals.dispose(); transport.dispose(); } });

const targetUrlFor = (slug) => (slug ? `${relayBase}/${slug}/` : `${relayBase}/`);
const reload = (slug = urlSlug) => loc.replace(targetUrlFor(slug));

tabBadge.mount();

function cryptoPage(layer) {
  connection.stop('crypto');
  messagePage(layer, doc, {title: COPY.cryptoTitle, body: COPY.reason.crypto});
}

function showPinUnlock(layer, records, {initialSlug = '', lead = null} = {}) {
  const defaultName = defaultDeviceName(win.navigator?.userAgent ?? '', {touch: (win.navigator?.maxTouchPoints ?? 0) > 1});
  const open = (record) => {
    rememberActive(record.agentId);
    reload(record.slug || '');
  };
  pinUnlockPage(layer, doc, {
    initialSlug,
    defaultName,
    lead,
    records,
    onOpen: open,
    storageWarning: keys.persistent ? null : COPY.storageMissing,
    onSubmit: async ({slug, pin, deviceName}) => {
      try {
        const record = await unlockDeviceWithPin({
          slug,
          pin,
          deviceName,
          shellBase: relayBase,
          store: keys,
          openLink: ({store}) => openLink({url: endpoint, store}),
        });
        rememberActive(record.agentId);
        reload(record.slug || '');
      } catch (err) {
        if (!err?.userMessage) {
          const wrapped = new Error(pinErrorMessage(err));
          wrapped.userMessage = wrapped.message;
          throw wrapped;
        }
        throw err;
      }
    },
  });
}

// Explain a terminal state of the connection over the board.
function explain(reason, records, fallbackSlug = '') {
  const layer = overlay(doc);
  if (reason === 'revoked' || reason === 'keyLost') {
    showPinUnlock(layer, records, {initialSlug: urlSlug || fallbackSlug, lead: COPY.pin.reauthLead});
  } else if (reason === 'unpaired') {
    showPinUnlock(layer, records, {initialSlug: urlSlug || fallbackSlug});
  } else if (reason === 'crypto') {
    cryptoPage(layer);
  } else {
    messagePage(layer, doc, {title: COPY.reason[reason] ?? COPY.reason.stopped, body: COPY.reconnectAdvice,
      actions: [[COPY.refreshPage, () => reload(urlSlug || fallbackSlug), true]]});
  }
}

// Connect to `active` and show the board with the relay status.
function enterBoard(active, records) {
  rememberActive(active.agentId);
  if (active.slug && !urlSlug && (loc.pathname === '/' || loc.pathname === `${relayBase}/`)) {
    win.history.replaceState(win.history.state, '', targetUrlFor(active.slug));
  }
  mountStatusBar(doc, connection, {
    records, active,
    onSwitch: (record) => { rememberActive(record.agentId); reload(record.slug || ''); },
    onForget: async (record) => {
      if (!win.confirm(COPY.forgetConfirm(record.agentName || COPY.computerFallback))) return;
      await keys.delete(record.agentId).catch(() => {});
      forgetActive();
      reload(record.slug || '');
    },
  });
  let explained = false;
  connection.subscribe(async (status) => {
    if (!status.terminal || status.reason === 'stopped' || explained) return;
    explained = true;
    const rest = await listRecords(keys).catch(() => []);
    explain(status.reason, rest.filter((r) => r.agentId !== active.agentId), active.slug || '');
  });
  connection.start(active.agentId);
}

async function board() {
  if (!cryptoAvailable()) return explain('crypto', []);
  let records;
  try {
    await keys.ready();
    records = await listRecords(keys);
  } catch {
    connection.stop('storage');
    return explain('storage', []);
  }
  if (urlSlug) {
    const matched = records.find((r) => r.slug === urlSlug && !recordProblem(r));
    if (matched) {
      return enterBoard(matched, records);
    }
    connection.stop('unpaired');
    return explain('unpaired', records, urlSlug);
  }
  const active = chooseActive(records);
  if (!active || recordProblem(active)) {
    connection.stop('unpaired');
    return explain('unpaired', records);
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
    if (records.length) actions.push([COPY.backToBoard, () => reload(''), !actions.length]);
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
      win.history.replaceState(win.history.state, '', `${relayBase}/`);
      enterBoard(record, await listRecords(keys).catch(() => [record]));
    },
  });
}

(pairing ? pair() : board()).catch(() => explain('stopped', []));
