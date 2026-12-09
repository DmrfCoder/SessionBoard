import {badge, clear, el, noticeBox} from './dom.js';

const CLASSIC_PREVIEW = {
  id: 'classic',
  name: '经典原版',
  icon: '🧊',
  badge: '默认',
  description: '简洁清爽的 Tower 经典界面。',
  swatchClass: 'cn-theme-swatch-classic',
};

const ARROW_OFFSETS = {ArrowLeft: -1, ArrowUp: -1, ArrowRight: 1, ArrowDown: 1};

export function createAppearanceTab({doc, themes = null, onNotify = null} = {}) {
  let root = null;
  let cards = [];
  let unsubscribe = null;

  function render() {
    if (!root) return;
    const currentId = themes?.current?.() ?? CLASSIC_PREVIEW.id;
    const selected = cards.find(({item}) => item.id === currentId) ?? cards[0];
    for (const card of cards) {
      const {item, button, status} = card;
      const active = card === selected;
      if (button.getAttribute('aria-checked') === String(active)) continue;
      button.classList.toggle('is-active', active);
      button.setAttribute('aria-checked', String(active));
      button.setAttribute('tabindex', active && !button.disabled ? '0' : '-1');
      clear(status);
      status.append(badge(doc, active ? '使用中' : item.badge, active ? 'ok' : 'neutral'));
    }
  }

  function createCard(item, index, canSwitch) {
    const status = el(doc, 'span', {attrs: {'aria-hidden': 'true'}});
    const preview = el(doc, 'span', {
      className: ['cn-theme-preview', item.swatchClass].filter(Boolean).join(' '),
      attrs: {'aria-hidden': 'true'},
    },
      el(doc, 'span', {className: 'cn-theme-preview-bar'}),
      el(doc, 'span', {className: 'cn-theme-preview-sidebar'}),
      el(doc, 'span', {className: 'cn-theme-preview-main'}),
      el(doc, 'span', {className: 'cn-theme-preview-dots'},
        el(doc, 'span'), el(doc, 'span'), el(doc, 'span'),
      ),
    );
    const heading = el(doc, 'span', {className: 'cn-theme-head'},
      el(doc, 'span', {attrs: {'aria-hidden': 'true'}, text: item.icon}),
      el(doc, 'span', {className: 'cn-theme-name', text: item.name}),
      status,
    );
    const button = el(doc, 'button', {
      type: 'button',
      className: 'cn-theme-card',
      disabled: !canSwitch,
      attrs: {role: 'radio', 'aria-label': item.name},
      dataset: {themeId: item.id},
      on: {
        click() {
          if (!canSwitch || !root || button.getAttribute('aria-checked') === 'true') return;
          themes.set(item.id);
          render();
          onNotify?.(`已切换为「${item.name}」皮肤`, 'ok');
        },
        keydown(event) {
          const offset = ARROW_OFFSETS[event.key];
          if (!offset || !canSwitch || !root) return;
          event.preventDefault();
          const {button: nextButton} = cards[(index + offset + cards.length) % cards.length];
          nextButton.focus();
          nextButton.click();
        },
      },
    }, preview, heading, el(doc, 'span', {className: 'cn-theme-desc', text: item.description}));
    return {item, button, status};
  }

  function destroy() {
    const stop = unsubscribe;
    unsubscribe = null;
    clear(root);
    root = null;
    cards = [];
    if (typeof stop === 'function') stop();
  }

  return {
    mount(container) {
      destroy();
      root = container;
      clear(root);
      const items = themes?.list?.();
      const hasThemes = Array.isArray(items) && items.length > 0;
      const canSwitch = hasThemes && typeof themes?.set === 'function';
      cards = (hasThemes ? items : [CLASSIC_PREVIEW]).map((item, index) => createCard(item, index, canSwitch));
      root.append(
        el(doc, 'div', {className: 'cn-section-head'},
          el(doc, 'div', {},
            el(doc, 'h3', {className: 'cn-section-title', text: '外观与皮肤'}),
            el(doc, 'p', {
              className: 'cn-muted',
              text: '切换当前浏览器的界面风格，即时生效且不影响其他设备或他人默认外观；所有新功能自动同步。',
            }),
          ),
        ),
        el(doc, 'div', {className: 'cn-theme-grid', attrs: {role: 'radiogroup', 'aria-label': '选择界面皮肤'}},
          cards.map(({button}) => button),
        ),
      );
      if (!canSwitch) root.append(noticeBox(doc, '当前环境暂时只支持默认外观。'));
      root.append(
        el(doc, 'div', {className: 'cn-card'},
          el(doc, 'p', {
            className: 'cn-muted',
            text: '皮肤偏好保存在当前浏览器的 localStorage。本机与云端在各自设备上独立生效，新增皮肤会自动出现在此列表。',
          }),
        ),
      );
      render();
      unsubscribe = themes?.subscribe?.(render);
    },
    refresh: render,
    destroy,
  };
}
