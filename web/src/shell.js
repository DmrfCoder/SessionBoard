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
import { parseShareLink } from './relay/share_auth.js';
import { COPY } from './remote/copy.js';
import { RelayConnection } from './remote/connection.js';
import { h, overlay } from './remote/dom.js';
import { extractUrlSlug, findBoardBaseMeta, openLink, readShellBase, relayBasePath, relayEndpoint } from './remote/link.js';
import { messagePage, pairingPage, pinUnlockPage, sharePasscodePage } from './remote/pages.js';
import { PairingFlow, defaultDeviceName, parsePairingFragment } from './remote/pairing.js';
import { pinErrorMessage, unlockDeviceWithPin } from './remote/pin-unlock.js';
import { chooseActive, forgetActive, listRecords, recordProblem, rememberActive } from './remote/records.js';
import { ShareRelayConnection } from './remote/share-connection.js';
import { mountStatusBar } from './remote/status-bar.js';
import { ShellKeyStore } from './remote/store.js';
import { createSettings } from './settings/index.js';
import { createTabBadge } from './tab-badge.js';

const win = globalThis;
const doc = win.document;
const loc = win.location;

const explicitBase = readShellBase(doc, loc.pathname || '');
const shellBase = explicitBase || relayBasePath(loc.pathname || '');
const isShareRoute = loc.pathname === '/share' || (explicitBase ? loc.pathname === `${explicitBase}/share` : loc.pathname.endsWith('/share'));
const urlSlug = isShareRoute ? null : extractUrlSlug(loc.pathname || '', explicitBase);
// When accessed via /<slug> without <meta name="board-base-path">, shellBase is '' (not '/<slug>').
const relayBase = explicitBase || (urlSlug ? '' : shellBase);

if (urlSlug) {
  const meta = findBoardBaseMeta(doc);
  if (meta?.setAttribute) meta.setAttribute('content', `${relayBase}/${urlSlug}`);
}

const endpoint = relayEndpoint(loc, relayBase);
const keys = new ShellKeyStore();
const shareFragment = isShareRoute ? (loc.hash || '') : '';
let parsedShareLink = null;
let shareParseError = null;
if (isShareRoute) {
  try {
    parsedShareLink = parseShareLink(shareFragment);
  } catch (err) {
    shareParseError = err;
  }
}

const SHARE_NICK_STORAGE_KEY = 'tatai.share.nickname';
function readSavedShareNickname() {
  try {
    return (win.sessionStorage?.getItem(SHARE_NICK_STORAGE_KEY) || win.localStorage?.getItem(SHARE_NICK_STORAGE_KEY) || '').trim().slice(0, 32);
  } catch {
    return '';
  }
}
function saveShareNickname(name) {
  const cleaned = String(name || '').trim().slice(0, 32);
  try { win.sessionStorage?.setItem(SHARE_NICK_STORAGE_KEY, cleaned); } catch {}
  try { win.localStorage?.setItem(SHARE_NICK_STORAGE_KEY, cleaned); } catch {}
  return cleaned;
}

const connection = isShareRoute
  ? new ShareRelayConnection({
      url: endpoint,
      link: parsedShareLink,
      nickname: readSavedShareNickname(),
    })
  : new RelayConnection({url: endpoint, store: keys});
const transport = createRelayTransport({connection, document: doc});

const capabilities = createCapabilities({isRelay: true});
const net = createNet(transport);
net.isRelay = true;
const i18n = createI18n();
const approvals = createApprovals({net, i18n, capabilities, document: doc});
const settings = createSettings({net, i18n, isRelay: true, document: doc});
const health = createHealth({net, i18n, isRelay: true, capabilities, document: doc});
const tabBadge = createTabBadge({document: doc, basePath: relayBase});

const shareGuestState = isShareRoute
  ? {
      active: true,
      connection,
      share: null,
      nickname: readSavedShareNickname(),
      onShareChange: null,
      updateShare(info) {
        this.share = info || null;
        if (info?.guest_name && !this.nickname && info.guest_name !== '访客') {
          this.nickname = info.guest_name;
        }
        this.onShareChange?.(this.share);
      },
      changeNickname(nextName) {
        const cleaned = saveShareNickname(nextName);
        this.nickname = cleaned;
        connection.reconnectWith({nickname: cleaned});
      },
    }
  : null;

if (isShareRoute) {
  doc.documentElement?.classList?.add('tatai-share-guest');
  doc.body?.classList?.add('tatai-share-guest');
}

win.Tatai = {
  capabilities,
  net,
  shell: {mode: isShareRoute ? 'share' : 'relay', strictCsp: true},
  relay: {mode: isShareRoute ? 'share' : 'relay', connection},
  shareGuest: shareGuestState,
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

function sharePolicyLabel(share) {
  if (!share) return '';
  if (share.mode === 'view') return COPY.share.modeView;
  const pol = share.tool_policy === 'trusted'
    ? COPY.share.policyTrusted
    : share.tool_policy === 'owner_approval'
      ? COPY.share.policyApproval
      : COPY.share.policyReadonly;
  return `${COPY.share.modeChat} · ${pol}`;
}

function mountShareTopBar() {
  const hostEl = h(doc, 'span', {class: 'tatai-share-host', text: COPY.share.connecting});
  const modePill = h(doc, 'span', {class: 'tatai-share-pill', hidden: true});
  const statusEl = h(doc, 'span', {class: 'tatai-share-status', text: COPY.share.connecting});
  const retryBtn = h(doc, 'button', {
    class: 'subtle-button tatai-share-retry',
    type: 'button',
    text: COPY.retryNow,
    hidden: true,
    onclick: () => connection.nudge(),
  });
  const nickBtn = h(doc, 'button', {
    class: 'subtle-button tatai-share-nick',
    type: 'button',
    hidden: true,
    title: '修改我在共享对话中显示的昵称',
    onclick: () => {
      const current = shareGuestState.nickname || shareGuestState.share?.guest_name || '';
      const next = win.prompt?.(COPY.share.nicknamePrompt, current === '访客' ? '' : current);
      if (next !== null && next !== undefined) {
        shareGuestState.changeNickname(next);
      }
    },
  });
  const bar = h(
    doc,
    'div',
    {class: 'tatai-share-bar', id: 'tatai-share-bar', role: 'banner'},
    h(
      doc,
      'div',
      {class: 'tatai-share-bar-left'},
      h(doc, 'span', {class: 'tatai-share-brand', text: COPY.share.barTitle}),
      hostEl,
      modePill,
    ),
    h(
      doc,
      'div',
      {class: 'tatai-share-bar-right'},
      nickBtn,
      statusEl,
      retryBtn,
    ),
  );
  const banner = h(doc, 'div', {class: 'tatai-relay-banner', id: 'tatai-share-banner', role: 'status', hidden: true});
  doc.body.prepend(bar);
  bar.after(banner);

  const renderBar = () => {
    const st = connection.status;
    const share = shareGuestState.share;
    const agentName = share?.agent_name || st.agentName;
    hostEl.textContent = agentName ? COPY.share.fromHost(agentName) : COPY.share.connecting;
    if (share) {
      modePill.textContent = sharePolicyLabel(share);
      modePill.dataset.mode = share.mode;
      modePill.hidden = false;
      const canChat = share.mode === 'chat';
      nickBtn.hidden = !canChat;
      if (canChat) {
        const displayNick = share.guest_name || shareGuestState.nickname || COPY.share.guestFallback;
        nickBtn.textContent = `访客：${displayNick} ✎`;
      }
    }
    if (st.state === 'connected') {
      statusEl.textContent = COPY.share.encryptedOnline;
      statusEl.dataset.tone = 'ok';
      retryBtn.hidden = true;
      banner.hidden = true;
    } else if (st.state === 'waiting') {
      const isOffline = st.reason === 'offline';
      statusEl.textContent = isOffline ? COPY.agentOffline : COPY.state.waiting;
      statusEl.dataset.tone = 'warn';
      retryBtn.hidden = false;
      banner.dataset.tone = 'warn';
      banner.textContent = isOffline ? COPY.share.offlineBanner : COPY.share.reconnectingBanner;
      banner.hidden = false;
    } else if (st.state === 'connecting' || st.state === 'idle') {
      statusEl.textContent = COPY.share.connecting;
      statusEl.dataset.tone = 'info';
      retryBtn.hidden = true;
      banner.hidden = true;
    } else {
      statusEl.textContent = COPY.state.stopped;
      statusEl.dataset.tone = 'error';
      retryBtn.hidden = true;
      banner.hidden = true;
    }
  };
  shareGuestState.onShareChange = renderBar;
  connection.subscribe(renderBar);
  renderBar();
}

function enterShareGuest() {
  const layer = overlay(doc);
  if (!cryptoAvailable()) return cryptoPage(layer);
  if (!parsedShareLink || shareParseError) {
    connection.stop('shareInvalid');
    return messagePage(layer, doc, {title: COPY.share.malformedTitle, body: COPY.share.malformedBody});
  }
  mountShareTopBar();
  let lastSession = 0;
  connection.subscribe((status) => {
    if (status.state === 'connected') {
      layer.close();
      if (status.session !== lastSession) {
        lastSession = status.session;
        if (typeof win.refresh === 'function') win.refresh();
      }
      return;
    }
    if (!status.terminal) return;
    if (status.reason === 'passcodeRequired' || status.reason === 'passcodeInvalid' || status.reason === 'passcodeLocked') {
      const errText = status.reason === 'passcodeInvalid'
        ? COPY.share.errors.passcodeInvalid
        : status.reason === 'passcodeLocked'
          ? COPY.share.errors.passcodeLocked
          : '';
      sharePasscodePage(layer, doc, {
        initialNickname: shareGuestState.nickname,
        canChat: Boolean(status.canChat || connection.canChatHint),
        errorText: errText,
        onSubmit: ({passcode, nickname}) => {
          shareGuestState.nickname = saveShareNickname(nickname);
          connection.reconnectWith({passcode, nickname: shareGuestState.nickname});
        },
      });
    } else if (status.reason === 'revoked') {
      messagePage(layer, doc, {title: COPY.share.revokedTitle, body: COPY.share.revokedBody});
    } else if (status.reason === 'shareExpired') {
      messagePage(layer, doc, {title: COPY.share.expiredTitle, body: COPY.share.expiredBody});
    } else if (status.reason === 'shareInvalid') {
      messagePage(layer, doc, {title: COPY.share.invalidTitle, body: COPY.share.invalidBody});
    } else if (status.reason === 'crypto') {
      cryptoPage(layer);
    }
  });
  connection.start();
}

(isShareRoute ? Promise.resolve().then(enterShareGuest) : (pairing ? pair() : board())).catch(() => explain('stopped', []));
