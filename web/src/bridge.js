// Entry of the module bundle (web/build.mjs bundles it with esbuild into one IIFE that runs before the
// legacy scripts). It sets up the global bridge object `Tatai`, the only way the legacy scripts and the
// ES modules under web/src reach each other (web/README.md, "旧代码与新模块的边界"):
//
//   Tatai.net        the transport facade (web/src/net/transport.js): request, upload, canStream, events,
//                    image, plus use() to switch transports and the current `transport`.
//   Tatai.i18n       UI copy dictionary and `t(key, vars)` helper (web/src/i18n/zh-CN.js).
//   Tatai.approvals  unified approval ticket cards & composer permission tier UI (web/src/approvals/).
//   Tatai.settings   six-tab local console settings modal (web/src/settings/).
//   Tatai.health     four-host & channel health panel + one-click repair (web/src/health/).
//   Tatai.onboarding first-run six-step onboarding wizard (web/src/onboarding/).
import {createApprovals} from './approvals/index.js';
import {createCapabilities} from './capabilities.js';
import {createHealth} from './health/index.js';
import {createI18n} from './i18n/index.js';
import {createNet, createDirectTransport, pageBase, boardPath, ImageCache, createIdbImageStore} from './net/index.js';
import {createOnboarding} from './onboarding/index.js';
import {createSettings} from './settings/index.js';
import {createTabBadge} from './tab-badge.js';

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
const net = createNet(createDirectTransport({base, fetch: directFetch, images: directImages}));
if (directImages && typeof globalThis.addEventListener === 'function') {
  globalThis.addEventListener('pagehide', event => { if (!event.persisted) directImages.dispose(); });
}
const i18n = createI18n();
const approvals = createApprovals({net, i18n, capabilities});
const settings = createSettings({net, i18n, isRelay: false});
const health = createHealth({net, i18n, isRelay: false, capabilities});
const onboarding = createOnboarding({net, i18n, isRelay: false});
const tabBadge = createTabBadge({document: globalThis.document});
tabBadge.mount();

globalThis.Tatai = {
  capabilities,
  net,
  i18n,
  approvals,
  settings,
  health,
  onboarding,
  tabBadge,
};
