import { detectMermaidDiagram, MAX_SOURCE_LENGTH } from './detect.js';
import { createMermaidSandboxClient, validateMermaidResult } from './sandbox-client.js';

export { detectMermaidDiagram, MAX_SOURCE_LENGTH };

function supportedDiagram(source) {
  return typeof source === 'string' && source.length <= MAX_SOURCE_LENGTH ? detectMermaidDiagram(source) : null;
}

export function createMermaidRenderer(options = {}) {
  const { maxEntries: requested, renderSvg } = options;
  const maxEntries = Number.isSafeInteger(requested) && requested >= 0 ? requested : 64;
  const sandbox = renderSvg ? null : createMermaidSandboxClient(options);
  const cache = new Map();
  const inFlight = new Map();
  let disposed = false;

  function getCached(source) {
    const cached = cache.get(source);
    if (!cached) return null;
    cache.delete(source);
    cache.set(source, cached);
    return cached;
  }

  function save(source, result) {
    if (disposed) return { ok: false, reason: 'disposed' };
    if (!result.ok) return result;
    const rendered = Object.freeze(result);
    if (maxEntries) {
      cache.set(source, rendered);
      if (cache.size > maxEntries) cache.delete(cache.keys().next().value);
    }
    return rendered;
  }

  function render(source, opts) {
    const diagram = supportedDiagram(source);
    if (!diagram) return { ok: false, reason: 'unsupported' };
    if (disposed) return { ok: false, reason: 'disposed' };
    const cached = getCached(source);
    if (cached) return cached;
    if (inFlight.has(source)) return inFlight.get(source);

    try {
      const result = renderSvg ? renderSvg(source, opts) : sandbox.render(source, diagram);
      const complete = value => save(source, renderSvg ? validateMermaidResult(value, diagram) : value);
      if (typeof result?.then !== 'function') return complete(result);
      const pending = Promise.resolve(result)
        .then(complete)
        .catch(() => ({ ok: false, reason: 'render' }))
        .finally(() => inFlight.delete(source));
      inFlight.set(source, pending);
      return pending;
    } catch {
      return { ok: false, reason: 'render' };
    }
  }

  return {
    render,
    warmup: () => sandbox?.warmup(),
    isSupported: source => Boolean(supportedDiagram(source)),
    detectDiagramType: detectMermaidDiagram,
    getCached,
    clearCache() {
      cache.clear();
    },
    dispose() {
      disposed = true;
      cache.clear();
      inFlight.clear();
      sandbox?.dispose();
    },
  };
}
