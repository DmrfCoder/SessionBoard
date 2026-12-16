// Settings Tab 6: 关于与更新 (M4-1 + Signed OTA Auto-Update)
// Displays version, runtime hash, data directory, signed runtime auto-update controls,
// auto_open_at_login preference, onboarding trigger, Apache-2.0 license, and E2EE summary.

import {
  applyAdminUpdate,
  checkAdminUpdate,
  createLatestSettingsLoad,
  fetchAdminHealth,
  fetchAdminUpdate,
  fetchAppPrefs,
  saveAdminUpdateSettings,
  saveAppPrefs,
} from './api.js';
import {badge, clear, el, errorMessage, noticeBox} from './dom.js';

function updateStateBadge(update) {
  if (!update) return {text: '待检查', tone: 'neutral'};
  switch (update.state) {
    case 'up_to_date':
      return {text: '已是最新', tone: 'ok'};
    case 'checking':
      return {text: '检查中…', tone: 'info'};
    case 'downloading':
      return {text: '下载校验中…', tone: 'info'};
    case 'waiting_idle':
      return {text: '等待任务空闲后自动升级', tone: 'warn'};
    case 'ready_to_apply':
      return {text: '新版本已就绪', tone: 'info'};
    case 'restarting':
      return {text: '正在重启生效…', tone: 'ok'};
    case 'shell_upgrade_required':
      return {text: '需更新桌面安装包', tone: 'warn'};
    case 'unconfigured':
      return {text: '未配置签名公钥', tone: 'neutral'};
    case 'error':
      return {text: '检查失败', tone: 'error'};
    default:
      return {text: '待检查', tone: 'neutral'};
  }
}

export function createAboutTab({net, doc, isRelay, onNotify, onOpenOnboarding}) {
  let root = null;
  let runtime = null;
  let prefs = null;
  let updateStatus = null;
  let loading = false;
  let saving = false;
  let updateBusy = false;
  let feedback = null;
  let prefsSettledUntil = 0;
  const latestLoad = createLatestSettingsLoad();

  async function load() {
    if (isRelay) {
      render();
      return;
    }
    if (!root || loading || saving) return;
    const {signal, isCurrent} = latestLoad.start();
    loading = true;
    render();
    try {
      const [pRes, hRes, uRes] = await Promise.all([
        fetchAppPrefs(net, {signal}),
        fetchAdminHealth(net, {probe: false, signal}),
        fetchAdminUpdate(net, {signal}).catch(() => ({ok: false, status: 0, data: {}})),
      ]);
      if (!isCurrent()) return;
      if (pRes.ok && Date.now() >= prefsSettledUntil) prefs = pRes.data.app_prefs || pRes.data;
      if (hRes.ok) runtime = hRes.data.runtime || null;
      if (uRes && uRes.ok && uRes.data && typeof uRes.data === 'object') updateStatus = uRes.data;
    } catch (error) {
      if (isCurrent()) feedback = {text: error.message || '读取应用信息失败', tone: 'error'};
    } finally {
      if (isCurrent()) {
        loading = false;
        render();
      }
    }
  }

  async function toggleAutoUpdate(checked) {
    if (isRelay || updateBusy) return;
    const previous = updateStatus;
    updateStatus = {...(updateStatus || {}), auto_update_enabled: Boolean(checked)};
    updateBusy = true;
    feedback = null;
    render();
    try {
      const res = await saveAdminUpdateSettings(net, {auto_update_enabled: Boolean(checked)});
      if (!res.ok) throw new Error(errorMessage(res, '保存自动更新设置失败'));
      updateStatus = res.data;
      feedback = {
        text: checked ? '已开启「空闲时自动静默升级」' : '已切换为手动触发重启升级（仍可随时检查更新）',
        tone: 'ok',
      };
    } catch (error) {
      updateStatus = previous;
      feedback = {text: error.message || '保存自动更新设置失败', tone: 'error'};
    } finally {
      updateBusy = false;
      if (feedback) onNotify?.(feedback.text, feedback.tone);
      render();
    }
  }

  async function runCheckUpdate() {
    if (isRelay || updateBusy) return;
    updateBusy = true;
    feedback = null;
    render();
    try {
      const res = await checkAdminUpdate(net);
      if (!res.ok) throw new Error(errorMessage(res, '检查更新失败'));
      updateStatus = res.data;
      if (res.data.state === 'up_to_date') {
        feedback = {text: '当前已是最新版本', tone: 'ok'};
      } else if (res.data.state === 'restarting') {
        feedback = {text: `已切换到 v${res.data.latest_version || ''}，后台服务正在自动重启生效…`, tone: 'ok'};
      } else if (res.data.state === 'shell_upgrade_required') {
        feedback = {text: `发现新版本 v${res.data.latest_version || ''}，需要下载新版安装包覆盖安装`, tone: 'warn'};
      } else if (res.data.state === 'waiting_idle') {
        feedback = {text: res.data.busy_reason || '新版本已下载校验完成，将在空闲时自动切换升级', tone: 'info'};
      } else if (res.data.state === 'ready_to_apply') {
        feedback = {text: `新版本 v${res.data.latest_version || ''} 已下载并验证通过，可随时点击「立即重启升级」`, tone: 'info'};
      } else if (res.data.error) {
        feedback = {text: res.data.error, tone: 'error'};
      }
    } catch (error) {
      feedback = {text: error.message || '检查更新失败', tone: 'error'};
    } finally {
      updateBusy = false;
      if (feedback) onNotify?.(feedback.text, feedback.tone);
      render();
    }
  }

  async function runApplyUpdate() {
    if (isRelay || updateBusy) return;
    updateBusy = true;
    feedback = null;
    render();
    try {
      const res = await applyAdminUpdate(net, {force: false});
      if (res.status === 409) {
        updateStatus = res.data || updateStatus;
        feedback = {text: errorMessage(res, '当前仍有运行中的会话任务，待空闲后将自动升级'), tone: 'warn'};
      } else if (!res.ok) {
        throw new Error(errorMessage(res, '触发重启升级失败'));
      } else {
        updateStatus = res.data;
        feedback = {text: '正在切换到新版本并重启后台服务，数秒后自动恢复连接…', tone: 'ok'};
      }
    } catch (error) {
      feedback = {text: error.message || '触发重启升级失败', tone: 'error'};
    } finally {
      updateBusy = false;
      if (feedback) onNotify?.(feedback.text, feedback.tone);
      render();
    }
  }

  async function toggleAutoOpen(checked) {
    if (isRelay || saving) return;
    latestLoad.cancel();
    loading = false;
    const previous = prefs;
    prefs = {...previous, auto_open_at_login: Boolean(checked)};
    saving = true;
    feedback = null;
    render();
    try {
      const res = await saveAppPrefs(net, {auto_open_at_login: Boolean(checked)});
      if (!res.ok) throw new Error(errorMessage(res, '保存登录自启偏好失败'));
      prefs = res.data.app_prefs || prefs;
      prefsSettledUntil = Date.now() + 5000;
      feedback = {text: checked ? '已开启「登录时自动打开」' : '已关闭「登录时自动打开」', tone: 'ok'};
    } catch (error) {
      prefs = previous;
      feedback = {text: error.message || '保存登录自启偏好失败', tone: 'error'};
    } finally {
      saving = false;
      onNotify?.(feedback.text, feedback.tone);
      render();
    }
  }

  function render() {
    if (!root) return;
    clear(root);

    if (feedback) root.append(noticeBox(doc, feedback.text, feedback.tone));

    if (loading && !runtime && !isRelay) {
      root.append(el(doc, 'div', {className: 'cn-loading', text: '正在加载应用与版本信息…'}));
      return;
    }

    const version = runtime?.version || '1.0';
    const hash = runtime?.content_hash ? runtime.content_hash.slice(0, 12) : '—';
    const license = runtime?.license || 'Apache-2.0';

    root.append(
      el(
        doc,
        'div',
        {className: 'cn-card', dataset: {section: 'about-runtime'}},
        el(
          doc,
          'div',
          {className: 'cn-card-head'},
          el(
            doc,
            'div',
            {className: 'cn-card-title-group'},
            el(doc, 'h4', {className: 'cn-card-title', text: 'Tower'}),
            badge(doc, `v${version}`, 'info'),
            badge(doc, license, 'neutral'),
          ),
        ),
        el(
          doc,
          'div',
          {className: 'cn-kv-grid'},
          el(doc, 'div', {className: 'cn-kv-line'}, el(doc, 'span', {className: 'cn-kv-label', text: '连接模式：'}), el(doc, 'span', {text: isRelay ? '端到端加密远程访问' : '本机直连（127.0.0.1）'})),
          !isRelay
            ? el(doc, 'div', {className: 'cn-kv-line'}, el(doc, 'span', {className: 'cn-kv-label', text: '运行时哈希：'}), el(doc, 'code', {className: 'cn-mono', text: hash}))
            : null,
          !isRelay && runtime?.data_dir
            ? el(doc, 'div', {className: 'cn-kv-line'}, el(doc, 'span', {className: 'cn-kv-label', text: '本地数据目录：'}), el(doc, 'code', {className: 'cn-mono', text: runtime.data_dir}))
            : null,
        ),
      ),
    );

    if (!isRelay) {
      const uBadge = updateStateBadge(updateStatus);
      const autoUpdateOn = updateStatus ? Boolean(updateStatus.auto_update_enabled) : true;
      const dmgHref = updateStatus?.dmg_url && /^https:\/\//i.test(updateStatus.dmg_url) ? updateStatus.dmg_url : '';
      root.append(
        el(
          doc,
          'div',
          {className: 'cn-card', dataset: {section: 'about-update'}},
          el(
            doc,
            'div',
            {className: 'cn-card-head'},
            el(
              doc,
              'div',
              {className: 'cn-card-title-group'},
              el(doc, 'h4', {className: 'cn-card-title', text: '自动更新（stable）'}),
              badge(doc, uBadge.text, uBadge.tone),
              updateStatus?.latest_version
                ? badge(doc, `最新 v${updateStatus.latest_version}`, 'neutral')
                : null,
            ),
          ),
          el(
            doc,
            'label',
            {className: 'cn-check-row', attrs: {'aria-busy': String(updateBusy)}},
            el(doc, 'input', {
              type: 'checkbox',
              checked: autoUpdateOn,
              disabled: updateBusy,
              dataset: {field: 'auto-update-enabled'},
              on: {change: (e) => toggleAutoUpdate(e.target.checked)},
            }),
            el(doc, 'span', {text: '后台静默下载新版本，并在无在途会话任务时自动切换重启'}),
          ),
          el(doc, 'p', {
            className: 'cn-muted',
            text: '运行时更新包均经 Ed25519 数字签名与 SHA-256 双重校验；仅当没有多 Agent 编队或进行中会话时自动重启生效，启动异常自动回滚上一版本。',
          }),
          updateStatus?.busy_reason
            ? noticeBox(doc, updateStatus.busy_reason, 'info')
            : null,
          updateStatus?.error && updateStatus.state === 'error'
            ? noticeBox(doc, updateStatus.error, 'error')
            : null,
          updateStatus?.latest_notes
            ? el(doc, 'p', {className: 'cn-muted', text: `更新说明：${updateStatus.latest_notes}`})
            : null,
          updateStatus?.shell_upgrade_required
            ? noticeBox(
                doc,
                `当前桌面壳版本（${updateStatus.shell_version || '未知'}）低于新版本要求（v${updateStatus.min_shell_version || ''}），请下载最新安装包覆盖安装。`,
                'warn',
              )
            : null,
          el(
            doc,
            'div',
            {className: 'cn-btn-row'},
            el(doc, 'button', {
              type: 'button',
              className: 'cn-btn cn-btn-secondary',
              text: updateBusy ? '处理中…' : '立即检查更新',
              disabled: updateBusy,
              dataset: {action: 'check-runtime-update'},
              on: {click: () => runCheckUpdate()},
            }),
            updateStatus?.ready_to_apply
              ? el(doc, 'button', {
                  type: 'button',
                  className: 'cn-btn cn-btn-primary',
                  text: '立即重启升级',
                  disabled: updateBusy,
                  dataset: {action: 'apply-runtime-update'},
                  on: {click: () => runApplyUpdate()},
                })
              : null,
            updateStatus?.shell_upgrade_required && dmgHref
              ? el(doc, 'a', {
                  className: 'cn-btn cn-btn-primary',
                  text: '下载最新安装包',
                  attrs: {href: dmgHref, target: '_blank', rel: 'noopener noreferrer'},
                  dataset: {action: 'download-shell-installer'},
                })
              : null,
          ),
        ),
      );
      root.append(
        el(
          doc,
          'div',
          {className: 'cn-card', dataset: {section: 'about-prefs'}},
          el(doc, 'h4', {className: 'cn-card-title', text: '启动偏好与引导'}),
          el(
            doc,
            'label',
            {className: 'cn-check-row', attrs: {'aria-busy': String(saving)}},
            el(doc, 'input', {
              type: 'checkbox',
              checked: prefs ? Boolean(prefs.auto_open_at_login) : true,
              disabled: saving,
              dataset: {field: 'auto-open-at-login'},
              on: {change: (e) => toggleAutoOpen(e.target.checked)},
            }),
            el(doc, 'span', {text: '登录 macOS 时自动打开 Tower（菜单栏常驻并拉起本地服务）'}),
            saving ? el(doc, 'span', {className: 'cn-muted is-action-busy', text: '保存中…'}) : null,
          ),
          el(doc, 'p', {className: 'cn-muted', text: '开启后可在系统登录时自动恢复宿主观测与飞书/远程连接；也可随时在菜单栏或此处关闭。'}),
          typeof onOpenOnboarding === 'function'
            ? el(
                doc,
                'div',
                {className: 'cn-btn-row'},
                el(doc, 'button', {
                  type: 'button',
                  className: 'cn-btn cn-btn-secondary',
                  text: '重新运行首次引导',
                  dataset: {action: 'reopen-onboarding'},
                  on: {click: () => onOpenOnboarding()},
                }),
              )
            : null,
        ),
      );
    }

    root.append(
      el(
        doc,
        'div',
        {className: 'cn-card', dataset: {section: 'about-security'}},
        el(doc, 'h4', {className: 'cn-card-title', text: '开源协议与端到端加密安全说明'}),
        el(doc, 'p', {
          className: 'cn-muted',
          text: '本软件基于 Apache-2.0 许可证开源发布。全部会话状态、附件与凭据默认只保存在您的本机电脑上，不会上传明文对话内容。',
        }),
        el(doc, 'p', {
          className: 'cn-muted',
          text: '启用远程访问后，手机与电脑通过 X25519 + Ed25519 + AES-256-GCM 双向验证建立端到端加密通道（配对时核对 6 位 SAS 校验码），中继服务器仅转发密文，无法读取任何代码、提示词、审批命令或附件。',
        }),
      ),
    );
  }

  return {
    mount(container) {
      root = container;
      render();
      return load();
    },
    refresh() {
      return load();
    },
    destroy() {
      latestLoad.cancel();
      root = null;
    },
  };
}
