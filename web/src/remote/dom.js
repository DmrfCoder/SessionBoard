// Tiny DOM helpers for the shell's own screens. Text goes in as text nodes and attributes through
// setAttribute; nothing uses innerHTML, inline style or inline event handlers (the shell's CSP forbids them).

export function h(doc, tag, attrs = {}, ...children) {
  const el = doc.createElement(tag);
  for (const [name, value] of Object.entries(attrs)) {
    if (value === null || value === undefined || value === false) continue;
    if (name === 'class') el.className = value;
    else if (name === 'text') el.textContent = value;
    else if (name.startsWith('on') && typeof value === 'function') el.addEventListener(name.slice(2), value);
    else if (name === 'value') el.value = value;
    else el.setAttribute(name, value === true ? '' : String(value));
  }
  for (const child of children.flat()) {
    if (child === null || child === undefined || child === false) continue;
    el.append(typeof child === 'string' ? doc.createTextNode(child) : child);
  }
  return el;
}

// A full-screen layer above the board (the board keeps running underneath, hidden).
export function overlay(doc) {
  let root = doc.getElementById('tatai-overlay');
  if (!root) {
    root = h(doc, 'div', {id: 'tatai-overlay', class: 'tatai-overlay', role: 'dialog', 'aria-modal': 'true', 'aria-live': 'polite'});
    doc.body.append(root);
  }
  doc.body.classList.add('tatai-overlay-open');
  return {
    root,
    show(...children) { root.replaceChildren(h(doc, 'div', {class: 'modal tatai-card'}, ...children)); },
    close() {
      root.remove();
      doc.body.classList.remove('tatai-overlay-open');
    },
  };
}
