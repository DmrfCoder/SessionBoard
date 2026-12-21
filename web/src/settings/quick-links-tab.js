import {requestJson} from './api.js';
import {clear, el} from './dom.js';
import {MAX_QUICK_LINKS, quickLinkLabel, quickLinkUrl} from '../quick-links.js';

export function createQuickLinksTab({net, doc, onSaved}) {
  let root;
  let draft = [];
  let ready = false;
  let busy = false;
  let status = '正在加载…';
  const alive = () => root && !net.settingsSignal?.aborted;
  const button = (text, click, {disabled = busy, primary = false, label} = {}) => el(doc, 'button', {
    type: 'button', text, disabled, className: `cn-btn cn-btn-${primary ? 'primary' : 'secondary'}`,
    attrs: {'aria-label': label}, on: {click},
  });

  async function load() {
    ready = false;
    status = '正在加载…';
    render();
    try {
      const res = await requestJson(net, '/api/ui-preferences');
      if (!alive()) return;
      if (!res.ok || !Array.isArray(res.data?.quick_links)) {
        status = '无法读取快捷入口。';
      } else {
        draft = res.data.quick_links.map(link => ({...link}));
        ready = true;
        status = '';
      }
    } catch {
      status = '无法读取快捷入口。';
    }
    if (alive()) render();
  }

  async function save() {
    if (draft.length > MAX_QUICK_LINKS) {
      status = `最多保存 ${MAX_QUICK_LINKS} 条快捷入口。`;
      render();
      return;
    }
    const links = draft.map(link => ({
      ...(link.id ? {id: link.id} : {}),
      label: quickLinkLabel(link.label),
      url: quickLinkUrl(link.url),
    }));
    const invalid = links.findIndex(link => !link.label || !link.url);
    if (invalid !== -1) {
      status = `请检查第 ${invalid + 1} 条入口。名称须为 1–32 个字符，网址须为有效的 HTTP 或 HTTPS 地址，且不含空白。`;
      render();
      root.querySelectorAll('.quick-links-edit-row')[invalid]
        ?.querySelector(links[invalid].label ? 'input[type=url]' : 'input[type=text]')?.focus();
      return;
    }
    busy = true;
    status = '正在保存…';
    render();
    try {
      const res = await requestJson(net, '/api/ui-preferences', {method: 'POST', body: {quick_links: links}});
      if (!alive()) return;
      if (res.ok && Array.isArray(res.data?.quick_links)) {
        draft = res.data.quick_links.map(link => ({...link}));
        onSaved?.(res.data);
        status = '已保存';
      } else {
        status = res.status === 403 ? '当前身份无权修改快捷入口。' : '保存失败，请重试。';
      }
    } catch {
      status = '保存失败，请重试。';
    } finally {
      busy = false;
      if (alive()) render();
    }
  }

  function move(index, offset) {
    const next = index + offset;
    [draft[index], draft[next]] = [draft[next], draft[index]];
    render();
    root.querySelectorAll('.quick-links-edit-row')[next]?.querySelector('input')?.focus();
  }

  function field(row, key, title, index) {
    const type = key === 'url' ? 'url' : 'text';
    return el(doc, 'label', {className: 'cn-field'},
      el(doc, 'span', {className: 'cn-field-label', text: title}),
      el(doc, 'input', {
        className: 'cn-input', type, value: row[key], disabled: busy,
        attrs: {spellcheck: 'false', 'aria-label': `第 ${index + 1} 条入口${title}`},
        on: {input: event => {
          row[key] = event.target.value;
          status = '';
          root.querySelector('[role="status"]').textContent = '';
        }},
      }));
  }

  function render() {
    clear(root);
    const feedback = el(doc, 'p', {className: 'quick-links-feedback', text: status, attrs: {role: 'status'}});
    if (!ready) {
      root.append(feedback);
      if (status !== '正在加载…') root.append(button('重试', load));
      return;
    }
    const rows = draft.map((row, index) => el(doc, 'div', {className: 'quick-links-edit-row'},
      field(row, 'label', '名称', index), field(row, 'url', '网址', index),
      el(doc, 'div', {className: 'cn-btn-row quick-links-row-actions'},
        button('↑', () => move(index, -1), {disabled: busy || index === 0, label: `上移第 ${index + 1} 条入口`}),
        button('↓', () => move(index, 1), {disabled: busy || index === draft.length - 1, label: `下移第 ${index + 1} 条入口`}),
        button('删除', () => { draft.splice(index, 1); render(); }, {label: `删除第 ${index + 1} 条入口`}))));
    const add = button('添加入口', () => {
      draft.push({label: '', url: ''});
      render();
      root.querySelector('.quick-links-edit-row:last-child input')?.focus();
    }, {disabled: busy || draft.length >= MAX_QUICK_LINKS});
    root.append(el(doc, 'div', {className: 'quick-links-edit-list'}, ...rows),
      el(doc, 'div', {className: 'cn-btn-row'}, add, button('保存', save, {primary: true})),
      feedback);
  }

  return {
    mount(panel) { root = panel; return load(); },
    destroy() { root = null; },
  };
}
