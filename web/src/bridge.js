// Entry of the module bundle (web/build.mjs bundles it with esbuild into one IIFE that runs before the
// legacy scripts). It sets up the global bridge object `Tatai`, the only way the legacy scripts and the
// ES modules under web/src reach each other (web/README.md, "旧代码与新模块的边界"):
//
//   Tatai.net        the transport facade (web/src/net/transport.js): request, upload, canStream, events,
//                    image, plus use() to switch transports and the current `transport`.
//   Tatai.computers  local multi-computer hub facade (talks only to local `/api/peers*` via DirectTransport).
//   Tatai.i18n       UI copy dictionary and `t(key, vars)` helper (web/src/i18n/zh-CN.js).
//   Tatai.approvals  unified approval ticket cards & composer permission tier UI (web/src/approvals/).
//   Tatai.settings   console settings modal (web/src/settings/).
//   Tatai.themes     appearance preferences and theme switching (web/src/themes/).
//   Tatai.health     four-host & channel health panel + one-click repair (web/src/health/).
//   Tatai.onboarding first-run six-step onboarding wizard (web/src/onboarding/).
import {createToast} from './toast.js';
import {createApprovals} from './approvals/index.js';
import {createCapabilities} from './capabilities.js';
import {createLocalComputerManager} from './computers/local-manager.js';
import {mountComputerSwitcher} from './computers/switcher.js';
import {createHealth} from './health/index.js';
import {createI18n, ZH_CN} from './i18n/index.js';
import {EN_US} from './i18n/en-US.js';
import { createMermaidRenderer } from './mermaid/index.js';
import { createVisualRenderer } from './visual/index.js';
import {createNet, createDirectTransport, pageBase, boardPath, ImageCache, createIdbImageStore} from './net/index.js';
import {createQuotaUsage} from './quota-usage/index.js';
import {createOnboarding} from './onboarding/index.js';
import {createSettings} from './settings/index.js';
import {createQuickLinks} from './quick-links.js';
import {createExtensionPanels} from './extension-panels/index.js';
import {createCapabilitySync} from './capability-sync/index.js';
import {createSchedules} from './schedules/index.js';
import {defaultFinalGate, renderFinalGateEditor} from './settings/final-gate.js';
import {defaultResearchRoute, normalizeResearchRoute, renderResearchRouteEditor} from './settings/research-route.js';
import * as teamWaterfall from './teams/waterfall.js';
import {createTabBadge} from './tab-badge.js';
import {createThemeManager} from './themes/index.js';

const doc = globalThis.document;
const themes = createThemeManager({document: doc, window: globalThis});
const capabilities = createCapabilities({isRelay: false});
const base = pageBase();
const canCacheImages = typeof globalThis.indexedDB === 'object' && globalThis.indexedDB !== null
  && typeof globalThis.indexedDB.open === 'function'
  && typeof globalThis.URL?.createObjectURL === 'function'
  && typeof globalThis.Blob === 'function';
const directFetch = globalThis.fetch.bind(globalThis);
const directImages = canCacheImages ? new ImageCache({
  fetchImage: path => directFetch(boardPath(base, path), {headers: {Accept: 'image/*'}}),
  store: createIdbImageStore(),
}) : null;
const localTransport = createDirectTransport({base, fetch: directFetch, images: directImages});
const net = createNet(localTransport);
const sessionStore = (() => {
  try { return globalThis.sessionStorage; } catch { return null; }
})();
const computers = createLocalComputerManager({
  base,
  directFetch,
  localTransport,
  net,
  capabilities,
  canCacheImages,
  storage: sessionStore,
});

const i18n = createI18n({locales: {'zh-CN': ZH_CN, 'en-US': EN_US}});
const approvals = createApprovals({net, i18n, capabilities});
const toast = createToast({document: doc});
const isGuest = () => Boolean(globalThis.Tatai?.shareGuest?.active);
const quickLinks = createQuickLinks({document: doc, isGuest});
const capabilitySync = createCapabilitySync({net, i18n, document: doc, isGuest,
  isRemote: () => computers.isActiveRemote(), onNotify: toast.show});
const extensionPanels = createExtensionPanels({net, i18n, themes, document: doc, window: globalThis,
  isGuest, basePath: base, onNotify: toast.show, copyText: text => globalThis.copyText?.(text)});
const settings = createSettings({
  capabilitySync,
  isGuest,
  onNotify: toast.show,
  net,
  i18n,
  isRelay: false,
  isRemote: () => computers.isActiveRemote(),
  activeComputerName: () => computers.active()?.name || '',
  themes,
});
const health = createHealth({
  onNotify: toast.show,
  net,
  i18n,
  isRelay: false,
  isRemote: () => computers.isActiveRemote(),
  capabilities,
});
const schedules = createSchedules({net, i18n, document: doc});
const onboarding = createOnboarding({net, i18n, isRelay: false, onNotify: toast.show});
const tabBadge = createTabBadge({document: doc, window: globalThis});
tabBadge.mount();
const mermaid = createMermaidRenderer({window: globalThis, document: doc});
const visual = createVisualRenderer({window: globalThis, document: doc, basePath: base});

const switcher = mountComputerSwitcher({
  manager: computers,
  doc,
  win: globalThis,
  onOpenLocalRemoteSettings: async () => {
    if (computers.isActiveRemote()) await computers.switchTo('local');
    settings.open('remote');
  },
});
if (switcher) {
  computers.selectComputer = switcher.selectComputer;
  computers.start();
}

if (typeof globalThis.addEventListener === 'function') {
  globalThis.addEventListener('pagehide', event => {
    if (!event.persisted) {
      switcher?.dispose?.();
      computers.dispose();
      directImages?.dispose();
      mermaid.dispose();
      visual.dispose();
      settings.close();
      themes.dispose();
      health.destroy();
      schedules.destroy();
      extensionPanels.destroy();
      capabilitySync.destroy();
      onboarding.close();
      toast.dispose();
    }
  });
}

globalThis.Tatai = {
  capabilities,
  toast,
  net,
  computers,
  switcher,
  i18n,
  mermaid,
  visual,
  approvals,
  settings,
  themes,
  teamGate: {defaults: defaultFinalGate, renderEditor: renderFinalGateEditor},
  teamResearchRoute: {defaults: defaultResearchRoute, normalize: normalizeResearchRoute, renderEditor: renderResearchRouteEditor},
  teamWaterfall,
  health,
  extensionPanels,
  schedules,
  capabilitySync,
  quickLinks,
  quotaUsage: createQuotaUsage({net, document: doc}),
  onboarding,
  tabBadge,
};
