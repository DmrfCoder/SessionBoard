const DOCUMENT_START = /^<(?:html(?=[\t\n\f\r />])|!doctype[\t\n\f\r ]+html(?=[\t\n\f\r >]))/i;
const VISUAL_TAGS = new Set(['style', 'svg', 'canvas', 'script']);
const RAW_TEXT_TAGS = new Set(['title', 'textarea', 'xmp', 'iframe', 'noembed', 'noframes', 'noscript']);
const SPACE = /[\t\n\f\r ]/;
const TAG_END = /[\t\n\f\r />]/;

function readAttributes(source, end) {
  let hasStyle = false;
  while (end < source.length) {
    const char = source[end];
    if (char === '>') return { hasStyle, end: end + 1 };
    if (SPACE.test(char) || char === '/' || char === '=') {
      end++;
      continue;
    }
    const attrStart = end++;
    while (end < source.length && !TAG_END.test(source[end]) && source[end] !== '=') end++;
    const attrEnd = end;
    while (end < source.length && SPACE.test(source[end])) end++;
    if (source[end] !== '=') continue;
    hasStyle ||= source.slice(attrStart, attrEnd).toLowerCase() === 'style';
    end++;
    while (end < source.length && SPACE.test(source[end])) end++;
    const quote = source[end];
    if (quote === '"' || quote === "'") {
      end = source.indexOf(quote, end + 1);
      if (end < 0) return null;
      end++;
    } else {
      while (end < source.length && !SPACE.test(source[end]) && source[end] !== '>') end++;
    }
  }
  return null;
}

function readTag(source, start) {
  let end = start;
  while (end < source.length && !TAG_END.test(source[end])) end++;
  const attrs = readAttributes(source, end);
  return attrs && { name: source.slice(start, end).toLowerCase(), ...attrs };
}

function hasVisualMarkup(source) {
  let rawText = '';
  let cursor = 0;
  while ((cursor = source.indexOf('<', cursor)) !== -1) {
    const start = ++cursor;
    if (rawText) {
      if (source[start] === '/' && source.slice(start + 1, start + 1 + rawText.length).toLowerCase() === rawText &&
          TAG_END.test(source[start + 1 + rawText.length] || '')) {
        const closing = readTag(source, start + 1);
        if (!closing) return false;
        rawText = '';
        cursor = closing.end;
      }
      continue;
    }
    if (source.startsWith('!--', start)) {
      const end = source.indexOf('-->', start + 3);
      if (end < 0) return false;
      cursor = end + 3;
      continue;
    }
    if (source[start] === '!' || source[start] === '?') {
      const declaration = readAttributes(source, start + 1);
      if (!declaration) return false;
      cursor = declaration.end;
      continue;
    }
    const isClosing = source[start] === '/';
    const nameStart = start + Number(isClosing);
    if (!/[a-z]/i.test(source[nameStart] || '')) continue;
    const tag = readTag(source, nameStart);
    if (!tag) return false;
    cursor = tag.end;
    if (isClosing) continue;
    if (VISUAL_TAGS.has(tag.name) || tag.hasStyle) return true;
    if (tag.name === 'plaintext') return false;
    if (RAW_TEXT_TAGS.has(tag.name)) rawText = tag.name;
  }
  return false;
}

export function classifyVisualCodeBlock(lang, rawCode) {
  if (typeof rawCode !== 'string' || !rawCode.trim()) return null;
  const language = String(lang || '').trim().toLowerCase();
  if (language === 'html-visual') return 'html';
  if (language === 'svg') return 'svg';
  const source = rawCode.trimStart();
  return language === 'html' && DOCUMENT_START.test(source) && hasVisualMarkup(source) ? 'html' : null;
}

const FENCE_OPEN_RE = /^ {0,3}(`{3,}|~{3,})([^\r\n]*)$/;
const FENCE_CLOSE_RE = /^ {0,3}(`{3,}|~{3,})[ \t]*$/;

function findVisualCloseEnd(body, lang) {
  let cursor = 0;
  let svgDepth = 0;
  while ((cursor = body.indexOf('<', cursor)) !== -1) {
    const start = ++cursor;
    if (body.startsWith('!--', start)) {
      const end = body.indexOf('-->', start + 3);
      if (end < 0) return -1;
      cursor = end + 3;
      continue;
    }
    if (body[start] === '!' || body[start] === '?') {
      const decl = readAttributes(body, start + 1);
      if (!decl) return -1;
      cursor = decl.end;
      continue;
    }
    const isClosing = body[start] === '/';
    const nameStart = start + Number(isClosing);
    if (!/[a-z]/i.test(body[nameStart] || '')) continue;
    const tag = readTag(body, nameStart);
    if (!tag) return -1;
    cursor = tag.end;
    if (lang === 'svg') {
      if (tag.name === 'svg') {
        if (isClosing) {
          if (svgDepth > 0 && --svgDepth === 0) return tag.end;
        } else {
          const selfClosing = /\/\s*>$/.test(body.slice(start, tag.end));
          if (!selfClosing) svgDepth++;
          else if (svgDepth === 0) return tag.end;
        }
      }
    } else if (isClosing && tag.name === 'html') {
      return tag.end;
    }
  }
  return -1;
}

export function closeUnclosedVisualFences(source) {
  if (typeof source !== 'string' || (!source.includes('```') && !source.includes('~~~'))) return source;
  let openFence = null;
  let pos = 0;
  while (pos < source.length) {
    let lineEnd = source.indexOf('\n', pos);
    const nextPos = lineEnd === -1 ? source.length : lineEnd + 1;
    if (lineEnd === -1) lineEnd = source.length;
    const line = source[lineEnd - 1] === '\r' ? source.slice(pos, lineEnd - 1) : source.slice(pos, lineEnd);
    if (!openFence) {
      const match = FENCE_OPEN_RE.exec(line);
      if (match) {
        const marker = match[1];
        const info = match[2];
        if (marker[0] !== '`' || !info.includes('`')) {
          const lang = info.trim().split(/\s+/)[0].toLowerCase();
          openFence = { char: marker[0], len: marker.length, lang, contentStart: nextPos };
        }
      }
    } else {
      const close = FENCE_CLOSE_RE.exec(line);
      if (close && close[1][0] === openFence.char && close[1].length >= openFence.len) {
        openFence = null;
      }
    }
    pos = nextPos;
  }
  if (!openFence || (openFence.lang !== 'svg' && openFence.lang !== 'html-visual' && openFence.lang !== 'html')) {
    return source;
  }
  const body = source.slice(openFence.contentStart);
  const closeEnd = findVisualCloseEnd(body, openFence.lang);
  if (closeEnd <= 0 || !/\S/.test(body.slice(closeEnd))) return source;
  const insertAt = openFence.contentStart + closeEnd;
  const fence = openFence.char.repeat(openFence.len);
  return source.slice(0, insertAt) + '\n' + fence + '\n' + source.slice(insertAt);
}
