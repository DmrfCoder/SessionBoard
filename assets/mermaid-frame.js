(() => {
  'use strict';

  const mermaid = window.mermaid;
  if (!mermaid || window.parent === window) return;

  const fontFamily = '-apple-system, BlinkMacSystemFont, "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", "Segoe UI", sans-serif';
  const svgNamespace = 'http://www.w3.org/2000/svg';
  const post = (message) => window.parent.postMessage(message, '*');

  mermaid.initialize({
    startOnLoad: false,
    securityLevel: 'strict',
    suppressErrorRendering: true,
    htmlLabels: false,
    theme: 'base',
    fontFamily,
    fontSize: 14,
    secure: [...mermaid.mermaidAPI.defaultConfig.secure, 'htmlLabels', 'flowchart', 'arrowMarkerAbsolute', 'themeCSS'],
    // The scratch stylesheet stays in the frame. themeCSS travels with the exported SVG.
    themeCSS: `
      .edgeLabel rect, .edgeLabel .label rect, .edgeLabel .labelBkg, .labelBkg {
        background-color: #ffffff !important;
        fill: #ffffff !important;
        fill-opacity: 1 !important;
        opacity: 1 !important;
      }
      .edgeLabel rect, .edgeLabel .label rect {
        stroke: #ffffff !important;
        stroke-width: 6px !important;
        stroke-opacity: 1 !important;
        stroke-linejoin: round;
      }
      .edgeLabel .labelBkg, .labelBkg {
        padding: 2px 3px;
      }
    `,
    themeVariables: {
      fontFamily,
      fontSize: '14px',
      primaryColor: '#ffffff',
      primaryBorderColor: '#94a3b8',
      primaryTextColor: '#0f172a',
      textColor: '#0f172a',
      lineColor: '#64748b',
      clusterBkg: '#f8fafc',
      clusterBorder: '#cbd5e1',
      edgeLabelBackground: '#ffffff',
    },
    flowchart: {
      htmlLabels: false,
      useMaxWidth: false,
      curve: 'basis',
      nodeSpacing: 52,
      rankSpacing: 60,
      padding: 14,
      subGraphTitleMargin: {top: 8, bottom: 10},
    },
    sequence: {useMaxWidth: false, wrap: true, messageMargin: 40, boxMargin: 10},
  });

  function exportSvg(svg) {
    const root = new DOMParser().parseFromString(svg, 'image/svg+xml').documentElement;
    if (root.localName !== 'svg' || root.namespaceURI !== svgNamespace || root.getElementsByTagNameNS('*', 'script').length) {
      throw new Error('Invalid Mermaid SVG');
    }

    const viewBox = root.getAttribute('viewBox')?.trim().split(/[\s,]+/).map(Number);
    if (viewBox?.length !== 4 || !viewBox.every(Number.isFinite)) {
      throw new Error('Invalid Mermaid viewBox');
    }
    const width = Math.max(1, Math.ceil(viewBox[2]));
    const height = Math.max(1, Math.ceil(viewBox[3]));

    root.setAttribute('xmlns', svgNamespace);
    root.setAttribute('width', width);
    root.setAttribute('height', height);
    root.style.removeProperty('max-width');
    if (!root.style.length) root.removeAttribute('style');
    return {svg: new XMLSerializer().serializeToString(root), width, height};
  }

  function fail(reqId, reason, err) {
    post({type: 'tower-mermaid-result', reqId, ok: false, reason, error: String(err?.message || err).slice(0, 200)});
  }

  let sequence = 0;
  async function render({reqId, source}) {
    try {
      await mermaid.parse(source);
    } catch (err) {
      fail(reqId, 'syntax', err);
      return;
    }

    const id = `tower-mermaid-${++sequence}`;
    const scratch = document.createElement('div');
    scratch.className = 'mermaid-scratch';
    document.body.append(scratch);
    try {
      const {svg, diagramType} = await mermaid.render(id, source, scratch);
      post({type: 'tower-mermaid-result', reqId, ok: true, ...exportSvg(svg), diagramType});
    } catch (err) {
      fail(reqId, 'runtime', err);
    } finally {
      scratch.remove();
    }
  }

  let queue = Promise.resolve();
  window.addEventListener('message', (event) => {
    const data = event.data;
    if (event.source !== window.parent || data?.type !== 'tower-mermaid-render' || typeof data.source !== 'string') return;
    if (typeof data.reqId !== 'string' && !Number.isSafeInteger(data.reqId)) return;
    queue = queue.then(() => render(data), () => render(data));
  });

  const ready = () => post({type: 'tower-mermaid-ready', version: '1', mode: 'frame'});
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', ready, {once: true});
  } else {
    ready();
  }
})();
