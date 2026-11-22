// Entry of the module bundle (web/build.mjs bundles it with esbuild into one IIFE that runs before the
// legacy scripts). It sets up the global bridge object `Tatai`, the only way the legacy scripts and the
// ES modules under web/src reach each other (web/README.md, "旧代码与新模块的边界"):
//
//   Tatai.net        the transport facade (web/src/net/transport.js): request, upload, canStream, events,
//                    image, plus use() to switch transports and the current `transport`.
//   Tatai.i18n       UI copy dictionary and `t(key, vars)` helper (web/src/i18n/zh-CN.js).
//   Tatai.approvals  unified approval ticket cards & composer permission tier UI (web/src/approvals/).
//
// Modules added later hang their own namespace here, e.g. Tatai.settings.
import {createApprovals} from './approvals/index.js';
import {createI18n} from './i18n/index.js';
import {createNet, createDirectTransport, pageBase} from './net/index.js';

const net = createNet(createDirectTransport({base: pageBase()}));
const i18n = createI18n();
const approvals = createApprovals({net, i18n});

globalThis.Tatai = {
  net,
  i18n,
  approvals,
};
