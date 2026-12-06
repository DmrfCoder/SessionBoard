import { detectMermaidDiagram } from './detect.js';
import { pageBase } from '../net/direct.js';

export function validateMermaidResult(result, diagram) {
  if (result?.ok !== true) {
    return { ok: false, reason: typeof result?.reason === 'string' ? result.reason : 'render' };
  }
  const { svg, width, height, diagramType } = result;
  if (typeof svg !== 'string' || !/^<svg[\s>/]/.test(svg.trimStart()) || /<(?:[\w.-]+:)?script[\s>/]/i.test(svg) ||
      !Number.isSafeInteger(width) || !Number.isSafeInteger(height) || width < 1 || height < 1) {
    return { ok: false, reason: 'invalid-svg' };
  }
  try {
    return {
      ok: true, diagramType: diagramType || diagram?.type, diagramLabel: diagram?.label || '图表', svg, width, height,
      dataUrl: 'data:image/svg+xml;charset=utf-8,' + encodeURIComponent(svg),
    };
  } catch {
    return { ok: false, reason: 'invalid-svg' };
  }
}

export function createMermaidSandboxClient({
  window: win = globalThis,
  document: doc = win.document,
  initTimeoutMs = 45000,
  timeoutMs = 12000,
} = {}) {
  const queue = [];
  let frame = null;
  let ready = false;
  let active = null;
  let timer;
  let sequence = 0;
  let disposed = false;

  function removeFrame() {
    const previous = frame;
    frame = null;
    ready = false;
    win.removeEventListener?.('message', receive);
    previous?.remove();
  }

  function finish(result, reset = false) {
    win.clearTimeout(timer);
    const job = active;
    active = null;
    if (reset) removeFrame();
    job?.resolve(result);
    next();
  }

  function failFrame() {
    finish({ ok: false, reason: 'timeout' }, true);
  }

  function send() {
    if (!ready || !active || active.sent) return;
    active.sent = true;
    timer = win.setTimeout(failFrame, timeoutMs);
    try {
      // The sandbox has an opaque origin. Incoming messages are bound to its WindowProxy.
      frame.contentWindow.postMessage({
        type: 'tower-mermaid-render', reqId: active.reqId, source: active.source, theme: 'light',
      }, '*');
    } catch {
      failFrame();
    }
  }

  function receive(event) {
    if (!frame?.contentWindow || event.source !== frame.contentWindow) return;
    const message = event.data;
    if (message?.type === 'tower-mermaid-ready') {
      if (ready) return;
      win.clearTimeout(timer);
      ready = true;
      send();
    } else if (message?.type === 'tower-mermaid-result' && active?.sent && message.reqId === active.reqId) {
      const result = validateMermaidResult(message, active.diagram);
      finish(result, result.reason === 'invalid-svg');
    }
  }

  function mountFrame(src) {
    const element = doc.createElement('iframe');
    element.className = 'mermaid-sandbox-frame';
    element.setAttribute('sandbox', 'allow-scripts');
    element.setAttribute('aria-hidden', 'true');
    element.tabIndex = -1;
    element.addEventListener('error', () => {
      if (frame === element) failFrame();
    });
    frame = element;
    win.addEventListener('message', receive);
    element.src = src;
    doc.body.append(element);
  }

  function warmup() {
    if (disposed || frame) return;
    timer = win.setTimeout(failFrame, initTimeoutMs);
    try {
      const base = pageBase(doc).trim().replace(/^\/+|\/+$/g, '');
      mountFrame(`${base ? `/${base}` : ''}/mermaid-frame.html`);
    } catch {
      failFrame();
    }
  }

  function next() {
    if (disposed || active || queue.length === 0) return;
    active = queue.shift();
    warmup();
    send();
  }

  return {
    warmup,
    render(source, diagram = detectMermaidDiagram(source)) {
      if (disposed) return Promise.resolve({ ok: false, reason: 'disposed' });
      return new Promise(resolve => {
        queue.push({ reqId: `mermaid-${++sequence}`, source, diagram, resolve });
        next();
      });
    },
    dispose() {
      disposed = true;
      const result = { ok: false, reason: 'disposed' };
      finish(result, true);
      for (const job of queue.splice(0)) job.resolve(result);
    },
  };
}
