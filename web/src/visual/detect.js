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
