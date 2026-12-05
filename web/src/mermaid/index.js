import { MAX_SOURCE_LENGTH, isMermaidFlowchart, parseMermaidFlowchart } from './parser.js';
import { layoutFlowchart } from './layout.js';
import { renderFlowchartSvg } from './svg.js';

export { isMermaidFlowchart, parseMermaidFlowchart, layoutFlowchart };

export function renderMermaidToSvg(source) {
  try {
    const ast = parseMermaidFlowchart(source);
    if (!ast.ok) return ast;
    const layout = layoutFlowchart(ast);
    const svg = renderFlowchartSvg(layout);
    return {
      ok: true,
      diagramType: 'flowchart',
      direction: ast.direction,
      svg,
      dataUrl: 'data:image/svg+xml;charset=utf-8,' + encodeURIComponent(svg),
      width: layout.width,
      height: layout.height,
      nodeCount: layout.nodes.length,
      edgeCount: layout.edges.length,
    };
  } catch {
    return { ok: false, reason: 'syntax' };
  }
}

export function createMermaidRenderer(options = {}) {
  const requested = options?.maxEntries;
  const maxEntries = Number.isSafeInteger(requested) && requested >= 0 ? requested : 64;
  const cache = new Map();
  return {
    render(source) {
      if (!maxEntries || typeof source !== 'string' || source.length > MAX_SOURCE_LENGTH) {
        return renderMermaidToSvg(source);
      }
      let result = cache.get(source);
      if (result) cache.delete(source);
      else result = Object.freeze(renderMermaidToSvg(source));
      cache.set(source, result);
      if (cache.size > maxEntries) cache.delete(cache.keys().next().value);
      return result;
    },
    isSupported: isMermaidFlowchart,
    clearCache() {
      cache.clear();
    },
  };
}
