// Locate <style> and <script> elements in a page, the way an HTML parser splits raw text elements:
// the content of <style> / <script> runs to the first matching end tag, comments are skipped.
// Only what the board page needs; no dependencies.

const RAW_TEXT = /^<(style|script)(?=[\s>/])/i;

function startTagEnd(html, from) {
  // The '>' that closes a start tag, honouring quoted attribute values.
  let quote = null;
  for (let i = from; i < html.length; i++) {
    const c = html[i];
    if (quote) { if (c === quote) quote = null; } else if (c === '"' || c === "'") quote = c; else if (c === '>') return i;
  }
  return -1;
}

// Every <style> and <script> element: {tag, kind, open, contentStart, contentEnd, close, end, attrs}.
// kind is 'style', 'external' (a script with src) or 'inline'.
export function rawTextElements(html) {
  const found = [];
  let i = 0;
  while (i < html.length) {
    const lt = html.indexOf('<', i);
    if (lt < 0) break;
    if (html.startsWith('<!--', lt)) {
      const close = html.indexOf('-->', lt + 4);
      i = close < 0 ? html.length : close + 3;
      continue;
    }
    const match = RAW_TEXT.exec(html.slice(lt, lt + 8));
    if (!match) { i = lt + 1; continue; }
    const tag = match[1].toLowerCase();
    const gt = startTagEnd(html, lt);
    if (gt < 0) throw new Error(`unterminated <${tag}> start tag at offset ${lt}`);
    const open = html.slice(lt, gt + 1);
    const endTag = new RegExp('</' + tag + '[\\s>/]', 'ig');
    endTag.lastIndex = gt + 1;
    const close = endTag.exec(html);
    if (!close) throw new Error(`<${tag}> at offset ${lt} has no end tag`);
    const closeEnd = html.indexOf('>', close.index) + 1;
    const kind = tag === 'style' ? 'style' : /\ssrc\s*=/i.test(open) ? 'external' : 'inline';
    found.push({tag, kind, open, start: lt, contentStart: gt + 1, contentEnd: close.index, end: closeEnd,
      content: html.slice(gt + 1, close.index)});
    i = closeEnd;
  }
  return found;
}

// The page with the content of every <style> and inline <script> replaced by a numbered placeholder,
// plus the elements themselves. Two pages with the same skeleton differ only inside those contents.
export function skeleton(html) {
  const elements = rawTextElements(html);
  let out = '', pos = 0, styles = 0, scripts = 0;
  for (const el of elements) {
    if (el.kind === 'external') continue;
    const label = el.kind === 'style' ? `[[style ${++styles}]]` : `[[inline script ${++scripts}]]`;
    out += html.slice(pos, el.contentStart) + label;
    pos = el.contentEnd;
  }
  return {text: out + html.slice(pos), elements};
}

// 1-based line and column of an offset.
export function lineColumn(text, offset) {
  let line = 1, last = -1;
  for (let i = text.indexOf('\n'); i >= 0 && i < offset; i = text.indexOf('\n', i + 1)) { line++; last = i; }
  return {line, column: offset - last};
}
