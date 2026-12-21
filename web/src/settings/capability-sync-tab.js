import {el, tr} from './dom.js';
import {requestCapabilitySync} from '../capability-sync/index.js';
import {REMOTE_NOTICE, SCOPES, SCOPE_LABELS, UNAVAILABLE, visibleRepo} from '../capability-sync/render.js';

export function createCapabilitySyncTab({
  net, i18n, doc = globalThis.document, capabilitySync, isGuest = () => false,
  isRemote = () => false, isRelay = false, onNotify,
} = {}) {
  const node = (tag, opts, ...children) => el(doc, tag, opts, ...children);
  const t = (key, fallback) => tr(i18n, `capabilitySync.${key}`, undefined, fallback);
  const remote = () => Boolean(isRelay || isRemote());
  let root, status, pending, message, transport;
  function render() {
    if (!root) return;
    root.hidden = isGuest();
    root.replaceChildren();
    if (root.hidden) return;
    root.append(node('section', {className: 'cap-sync-card'},
      node('h3', {text: t('title', '能力同步')}),
      remote() ? node('p', {className: 'cap-sync-readonly', text: REMOTE_NOTICE}) : null,
      node('label', {className: 'cap-sync-check'},
        node('input', {type: 'checkbox', checked: status?.config?.enabled,
          disabled: Boolean(pending) || !status, on: {change: event => toggle(event.target.checked)}}),
        node('span', {text: '启用能力同步'})),
      ...SCOPES.map(scope => {
        const repo = status?.repos?.[scope];
        return node('div', {className: 'cap-sync-item'},
          node('strong', {text: SCOPE_LABELS[scope]}),
          node('span', {text: !status ? '待加载' : visibleRepo(repo)
            ? `${repo.files_synced ? '已同步' : '已接入'}${[['skills_count', 'Skill'], ['plugins_count', '插件'], ['clis_count', 'CLI']].filter(([key]) => repo[key]).map(([key, label]) => ` · ${repo[key]} ${label}`).join('')}` : UNAVAILABLE}));
      }),
      node('p', {attrs: {role: 'status'}, text: message || (pending && !status ? '正在读取同步状态…' : '')}),
      !status && !pending && message ? node('button', {type: 'button',
        className: 'cn-btn cn-btn-secondary', text: '重新加载', on: {click: () => refresh()}}) : null,
      node('button', {type: 'button', className: 'cn-btn cn-btn-secondary',
        text: '打开多机同步看板', on: {click: () => {
          if (!isGuest()) return capabilitySync.open('overview');
        }}}),
    ));
  }

  async function refresh({background = false} = {}) {
    if (background && transport === net.transport && pending) return;
    pending?.abort();
    pending = null;
    if (!root || isGuest()) {
      status = null;
      render();
      return;
    }
    if (transport !== net.transport) status = null;
    transport = net.transport;
    await run('status');
  }

  async function run(route, data) {
    const controller = pending = new AbortController();
    const origin = net.transport;
    const wasRemote = remote();
    const current = () => root && pending === controller && !isGuest() &&
      net.transport === origin && remote() === wasRemote;
    message = '';
    render();
    try {
      const result = await requestCapabilitySync(net, route, {data, signal: controller.signal});
      if (!current()) return;
      if (route === 'status') {
        status = result.status || result;
      } else {
        status = {...status, config: result.config || {...status.config, ...data}};
        message = result.message || '已保存能力同步设置';
        onNotify?.(message, 'ok');
      }
      return true;
    } catch (error) {
      if (current()) message = error.message;
    } finally {
      if (pending === controller) {
        if (!current()) status = null;
        pending = null;
        render();
      }
    }
  }

  async function toggle(enabled) {
    if (!root || isGuest() || pending || !status || transport !== net.transport) return;
    const saved = await run('config', {enabled});
    if (saved && root && transport === net.transport && !isGuest()) {
      await capabilitySync.refresh();
    }
  }

  return {
    mount(container) { root = container; return refresh(); },
    refresh,
    destroy() {
      pending?.abort();
      pending = null;
      root?.replaceChildren();
      root = status = null;
    },
  };
}
