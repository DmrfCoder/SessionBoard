// Settings Tab 6: 关于与更新 (M4-1)
// Displays version, runtime hash, data directory, auto_open_at_login preference,
// re-open first-run onboarding wizard button, Apache-2.0 license, and E2EE security summary.

import {fetchAdminHealth, fetchAppPrefs, saveAppPrefs} from './api.js';
import {badge, clear, el, errorMessage, noticeBox} from './dom.js';

export function createAboutTab({net, doc, isRelay, onNotify, onOpenOnboarding}) {
  let root = null;
  let runtime = null;
  let prefs = null;
  let loading = false;
  let saving = false;
  let feedback = null;

  async function load() {
    if (isRelay) {
      render();
      return;
    }
    loading = true;
    render();
    try {
      const [pRes, hRes] = await Promise.all([
        fetchAppPrefs(net),
        fetchAdminHealth(net, {probe: false}),
      ]);
      if (pRes.ok) prefs = pRes.data.app_prefs || pRes.data;
      if (hRes.ok) runtime = hRes.data.runtime || null;
    } catch {
      feedback = {text: '读取应用信息失败', tone: 'error'};
    } finally {
      loading = false;
      render();
    }
  }

  async function toggleAutoOpen(checked) {
    if (isRelay || saving) return;
    saving = true;
    feedback = null;
    render();
    try {
      const res = await saveAppPrefs(net, {auto_open_at_login: Boolean(checked)});
      if (res.ok) {
        prefs = res.data.app_prefs || {...prefs, auto_open_at_login: Boolean(checked)};
        feedback = {text: checked ? '已开启「登录时自动打开」' : '已关闭「登录时自动打开」', tone: 'ok'};
        if (typeof onNotify === 'function') onNotify(feedback.text, 'ok');
      } else {
        feedback = {text: errorMessage(res, '保存登录自启偏好失败'), tone: 'error'};
      }
    } catch {
      feedback = {text: '保存登录自启偏好失败', tone: 'error'};
    } finally {
      saving = false;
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
            el(doc, 'h4', {className: 'cn-card-title', text: '塔台（Tatai）'}),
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
      root.append(
        el(
          doc,
          'div',
          {className: 'cn-card', dataset: {section: 'about-prefs'}},
          el(doc, 'h4', {className: 'cn-card-title', text: '启动偏好与引导'}),
          el(
            doc,
            'label',
            {className: 'cn-check-row'},
            el(doc, 'input', {
              type: 'checkbox',
              checked: prefs ? Boolean(prefs.auto_open_at_login) : true,
              disabled: saving,
              dataset: {field: 'auto-open-at-login'},
              on: {change: (e) => toggleAutoOpen(e.target.checked)},
            }),
            el(doc, 'span', {text: '登录 macOS 时自动打开塔台（菜单栏常驻并拉起本地服务）'}),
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
      root = null;
    },
  };
}
