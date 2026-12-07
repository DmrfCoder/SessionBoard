(() => {
  'use strict';

  const root = document.documentElement;
  const readMeta = (name) => document.querySelector(`meta[name="${name}"]`)?.content;
  const skinName = readMeta('tower-local-skin') || 'peach-cat';
  if (root.dataset.localSkin === skinName) return;

  const storageKey = `tower.localSkin.${skinName}.enabled`;
  let enabled = true;
  try {
    enabled = (localStorage.getItem(storageKey) ?? '1') === '1';
  } catch {
    // The skin also works when the browser blocks storage.
  }
  if (new URLSearchParams(location.search).getAll('skin').includes('classic')) {
    enabled = false;
  }

  const applyTheme = () => {
    root.dataset.localTheme = enabled ? 'doodle-pink' : 'classic';
  };
  applyTheme();
  root.dataset.localSkin = skinName;

  const routePath = readMeta('tower-local-skin-route');
  if (/^\/skin\/[a-z0-9][a-z0-9_-]{0,39}$/.test(routePath)) {
    for (const method of ['replaceState', 'pushState']) {
      const original = history[method];
      history[method] = function (...args) {
        const url = args[2];
        if (url === '/' || (typeof url === 'string' && url.startsWith('/?'))) {
          args[2] = routePath + url.slice(1);
        } else if (typeof url === 'string' && url.startsWith('/tasks/')) {
          args[2] = routePath + url;
        }
        return Reflect.apply(original, this, args);
      };
    }
  }

  const ears = `
    <path d="M22 26L19 7L35 17ZM61 17L77 7L74 26Z" fill="#F5C078" stroke="#3B2338" stroke-width="2.5" stroke-linejoin="round"/>
    <path d="M24 22L23 13L31 18ZM65 18L73 13L72 22Z" fill="#FFB3C6"/>`;
  const face = `
    ${ears}
    <path d="M18 46C18 24 29 14 48 14S78 24 78 46Z" fill="#FFF8EE" stroke="#3B2338" stroke-width="2.5" stroke-linejoin="round"/>
    <path d="M24 26C31 16 65 16 72 26C63 23 33 23 24 26Z" fill="#F6C886"/>
    <path d="M43 16.5V22M48 15.5V22.5M53 16.5V22" stroke="#D98E43" stroke-width="2.2" stroke-linecap="round"/>
    <g fill="#52C7A4" stroke="#3B2338" stroke-width="2">
      <circle cx="35" cy="31" r="4.8"/><circle cx="61" cy="31" r="4.8"/>
    </g>
    <g fill="#FFFFFF"><circle cx="33.5" cy="29.4" r="1.7"/><circle cx="59.5" cy="29.4" r="1.7"/></g>
    <g fill="#FFA6C1" opacity=".85">
      <ellipse cx="26.5" cy="36.5" rx="4.2" ry="2.2"/><ellipse cx="69.5" cy="36.5" rx="4.2" ry="2.2"/>
    </g>
    <polygon points="45.8,33.5 50.2,33.5 48,36.2" fill="#FF7EA8"/>
    <path d="M42.5 38.2C44 40.5 47 40.2 48 37.8C49 40.2 52 40.5 53.5 38.2" fill="none" stroke="#3B2338" stroke-width="2" stroke-linecap="round"/>`;
  const peeking = `
    <div class="peach-cat-sticker peach-cat-peeking-wrap" aria-hidden="true">
      <svg class="peach-cat-sticker peach-cat-peeking" aria-hidden="true" viewBox="0 0 96 60">
        ${face}
        <g fill="#FFF8EE" stroke="#3B2338" stroke-width="2.5">
          <ellipse cx="24" cy="48" rx="9" ry="6.5"/><ellipse cx="72" cy="48" rx="9" ry="6.5"/>
        </g>
        <path d="M21 48V51M24 48.5V51.5M27 48V51M69 48V51M72 48.5V51.5M75 48V51" stroke="#3B2338" stroke-width="1.6" stroke-linecap="round"/>
        <path d="M66 13L72 9L71 16Z" fill="#FF90B0" stroke="#3B2338" stroke-width="1.8" stroke-linejoin="round"/>
        <circle cx="66" cy="13.5" r="2.2" fill="#FFF2AD" stroke="#3B2338" stroke-width="1.6"/>
      </svg>
      <span class="peach-cat-speech">喵～今天也要写无 Bug 的代码！</span>
    </div>`;
  const sleeping = `
    <svg class="peach-cat-sticker peach-cat-sleeping" aria-hidden="true" viewBox="0 0 88 52">
      <path d="M70 39C79 39 84 31 80 25C77 21 71 24 72 30" fill="#F5C078" stroke="#3B2338" stroke-width="2.4" stroke-linecap="round"/>
      <ellipse cx="45" cy="36" rx="28" ry="14" fill="#FFF8EE" stroke="#3B2338" stroke-width="2.4"/>
      <path d="M27 27C36 20 58 21 67 30C61 33 39 33 27 27Z" fill="#F6C886"/>
      <path d="M40 24L42 29M47 23L48 29M54 25L53 30" fill="none" stroke="#D98E43" stroke-width="2" stroke-linecap="round"/>
      <circle cx="24" cy="33" r="13.5" fill="#FFF8EE" stroke="#3B2338" stroke-width="2.4"/>
      <path d="M13 24L11 12L21 19ZM27 19L35 12L35 24Z" fill="#F5C078" stroke="#3B2338" stroke-width="2.3" stroke-linejoin="round"/>
      <path d="M14 21L13.5 16L18 19.5ZM29.5 19.5L33 16L33 21.5Z" fill="#FFB3C6"/>
      <path d="M21 22.5V25.5M24 22V25.5M27 22.5V25.5" stroke="#D98E43" stroke-width="1.8" stroke-linecap="round"/>
      <path d="M16.5 32.5C18 34.5 20.5 34.5 21.5 32.5M26.5 32.5C28 34.5 30.5 34.5 31.5 32.5" fill="none" stroke="#3B2338" stroke-width="2" stroke-linecap="round"/>
      <g fill="#FFB0C7" opacity=".85">
        <ellipse cx="15" cy="36" rx="2.6" ry="1.5"/><ellipse cx="33" cy="36" rx="2.6" ry="1.5"/>
      </g>
      <polygon points="22.8,35 25.2,35 24,36.8" fill="#FF7CA3"/>
      <text x="2" y="13" fill="#DF5E85" font-size="9" font-weight="900">zZ</text>
    </svg>`;

  const start = () => {
    const brand = document.querySelector('.brand-row');
    const anchor = brand?.querySelector('#open-settings') || brand?.querySelector('#new-task');
    if (anchor && !document.getElementById('tower-skin-toggle')) {
      const button = document.createElement('button');
      button.type = 'button';
      button.id = 'tower-skin-toggle';
      button.className = 'sidebar-icon-btn tower-skin-toggle sidebar-settings-btn';
      button.setAttribute('aria-label', '蜜桃金点猫皮肤');
      const updateButton = () => {
        button.textContent = enabled ? '🐱' : '🧊';
        button.setAttribute('aria-pressed', String(enabled));
        button.title = enabled
          ? '当前：蜜桃金点猫皮肤（点击切回经典原版）'
          : '当前：经典原版（点击切换蜜桃金点猫皮肤）';
      };
      button.addEventListener('click', () => {
        enabled = !enabled;
        applyTheme();
        updateButton();
        try {
          localStorage.setItem(storageKey, enabled ? '1' : '0');
        } catch {
          // Keep the current page in sync even without storage.
        }
      });
      updateButton();
      anchor.before(button);
    }

    document.getElementById('composer-card')?.insertAdjacentHTML('beforeend', peeking);
    document.querySelector('.sidebar-footer')?.insertAdjacentHTML('beforeend', sleeping);

    const list = document.getElementById('list');
    if (!list) return;

    const template = document.createElement('template');
    template.innerHTML = `
      <svg class="peach-cat-sticker peach-cat-selected-badge" aria-hidden="true" viewBox="17 4 62 48">
        ${face}
      </svg>`;
    const badge = template.content.firstElementChild;
    let frame = null;
    const syncBadge = () => {
      frame = null;
      const selected = list.querySelector('.task.selected');
      if (selected) {
        if (badge.parentNode !== selected) selected.append(badge);
      } else {
        badge.remove();
      }
    };
    const observer = new MutationObserver((records) => {
      // Moving the badge generates child-list records of its own.
      const changed = records.some((record) => record.type === 'attributes'
        ? record.target !== badge
        : [...record.addedNodes, ...record.removedNodes].some((node) => node !== badge));
      if (changed && frame === null) frame = requestAnimationFrame(syncBadge);
    });
    const observeList = () => {
      observer.observe(list, {
        childList: true, subtree: true, attributes: true, attributeFilter: ['class'],
      });
      syncBadge();
    };
    observeList();
    window.addEventListener('pagehide', () => {
      observer.disconnect();
      if (frame !== null) cancelAnimationFrame(frame);
      frame = null;
    });
    window.addEventListener('pageshow', (event) => {
      if (event.persisted) observeList();
    });
  };

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', start, { once: true });
  } else {
    start();
  }
})();
