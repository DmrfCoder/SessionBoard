// A small CSS tokenizer and rule walker for comparing two style sheets (web/tools/verify-split.mjs).
// No dependencies.
//
// Tokens follow CSS Syntax Level 3 closely enough for comparison: comments, whitespace, strings,
// unquoted url(...), single punctuation characters and runs of everything else. Strings, comments and
// urls are atomic, so braces or semicolons inside them never count as structure.

const SPACE = /[ \t\n\r\f]/;
const PUNCT = new Set(['{', '}', ';', ':', ',', '(', ')', '[', ']']);

export function tokenize(css) {
  const tokens = [];
  let i = 0;
  const push = (type, start) => tokens.push({type, text: css.slice(start, i), start, end: i});
  while (i < css.length) {
    const c = css[i], start = i;
    if (c === '/' && css[i + 1] === '*') {
      const close = css.indexOf('*/', i + 2);
      if (close < 0) throw new Error(`unterminated comment at offset ${i}`);
      i = close + 2; push('comment', start);
    } else if (SPACE.test(c)) {
      while (i < css.length && SPACE.test(css[i])) i++;
      push('space', start);
    } else if (c === '"' || c === "'") {
      i++;
      while (i < css.length && css[i] !== c && css[i] !== '\n') i += css[i] === '\\' ? 2 : 1;
      i++; push('string', start);
    } else if (/^url\(\s*[^'"\s)]/i.test(css.slice(i, i + 64))) {
      while (i < css.length && css[i] !== ')') i += css[i] === '\\' ? 2 : 1;
      i++; push('url', start);
    } else if (PUNCT.has(c)) {
      i++; push(c === '{' || c === '}' || c === ';' ? c : 'punct', start);
    } else {
      while (i < css.length) {
        const d = css[i];
        if (SPACE.test(d) || d === '"' || d === "'" || PUNCT.has(d) || (d === '/' && css[i + 1] === '*')) break;
        i += d === '\\' ? 2 : 1;
      }
      push('other', start);
    }
  }
  return tokens;
}

const structural = t => t && (t.type === '{' || t.type === '}' || t.type === ';');

// Comments dropped; every whitespace run becomes one space, and disappears next to { } ; and at both
// ends. Whitespace in those places never changes the meaning of a style sheet; everywhere else it is
// kept, so `a b` (descendant) and `ab`, or `a:b` and `a :b`, stay different. A comment that is the only
// thing separating two words is kept as an empty comment, so `a/**/b` and `ab` stay different too.
const WORD = new Set(['other', 'string', 'url']);

export function normalize(tokens) {
  const kept = [];
  for (const [n, t] of tokens.entries()) {
    if (t.type === 'comment') {
      const before = kept[kept.length - 1], after = tokens.slice(n + 1).find(x => x.type !== 'comment');
      if (before && after && WORD.has(before.type) && WORD.has(after.type)) kept.push({...t, type: 'other', text: '/**/'});
      continue;
    }
    if (t.type === 'space') {
      if (kept.length && kept[kept.length - 1].type !== 'space') kept.push({...t, text: ' '});
      continue;
    }
    kept.push(t);
  }
  return kept.filter((t, k) => t.type !== 'space' ||
    !(k === 0 || k === kept.length - 1 || structural(kept[k - 1]) || structural(kept[k + 1])));
}

// Every rule as a flat list in source order. A rule is a prelude plus a block; the blocks of grouping
// at-rules (@media, @supports, @container, @layer, @document) hold rules and are listed as an opening
// entry, their rules, and a closing entry. Each entry: {path, text, start, end}, where path is the
// preludes from the outermost rule down and text the normalized rule (prelude and block).
const GROUPING = /^@(media|supports|container|layer|document)\b/i;

export function rules(tokens) {
  const norm = normalize(tokens);
  const out = [];
  let k = 0;
  const text = (a, b) => norm.slice(a, b).map(t => t.text).join('');
  function sequence(path, inBlock) {
    while (k < norm.length) {
      if (norm[k].type === '}') {
        if (inBlock) return;
        throw new Error(`unbalanced } at offset ${norm[k].start}`);
      }
      const first = k;
      while (k < norm.length && !structural(norm[k])) k++;
      const prelude = text(first, k);
      if (k >= norm.length || norm[k].type === '}') { // stray tokens before a closing brace or the end
        out.push({path: [...path, prelude], text: prelude, start: norm[first].start, end: norm[k - 1].end});
        continue;
      }
      if (norm[k].type === ';') { // statement at-rule such as @import, or a stray declaration
        k++;
        out.push({path: [...path, prelude], text: text(first, k), start: norm[first].start, end: norm[k - 1].end});
        continue;
      }
      k++; // past '{'
      if (GROUPING.test(prelude)) {
        out.push({path: [...path, prelude], text: prelude + '{', start: norm[first].start, end: norm[k - 1].end});
        sequence([...path, prelude], true);
        if (k >= norm.length) throw new Error(`unclosed block opened at offset ${norm[first].start}`);
        out.push({path: [...path, prelude], text: '}', start: norm[k].start, end: norm[k].end});
        k++;
      } else {
        let depth = 1;
        while (k < norm.length && depth) {
          if (norm[k].type === '{') depth++; else if (norm[k].type === '}') depth--;
          k++;
        }
        if (depth) throw new Error(`unclosed block opened at offset ${norm[first].start}`);
        out.push({path: [...path, prelude], text: text(first, k), start: norm[first].start, end: norm[k - 1].end});
      }
    }
  }
  sequence([], false);
  return out;
}

export function comments(tokens) {
  return tokens.filter(t => t.type === 'comment').map(t => ({text: t.text, start: t.start}));
}
