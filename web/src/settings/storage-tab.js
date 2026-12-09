// Settings Tab 5: 数据与存储 (M4-1)
// Displays SQLite database path, size, table counts, ephemeral dir sizes,
// dry-run preview & prune expired attachments, and double-confirmed Clear All Data (`CLEAR`).

import {createLatestSettingsLoad, clearAdminStorage, fetchAdminStorage, pruneAdminStorage} from './api.js';
import {badge, clear, el, errorMessage, formatBytes, noticeBox} from './dom.js';

const DIR_LABELS = {
  uploads: '附件上传（uploads）',
  drafts: '草稿附件（uploads/.drafts）',
  handoffs: '跨端交接包（handoffs）',
  inline_images: '内嵌图片缓存（inline-images）',
  backups: '迁移备份（backups）',
  install_reports: '插件安装报告',
  logs: '运行与服务日志',
};

const TABLE_LABELS = {
  observed_sessions: '已观测会话',
  created_threads: '看板新建会话',
  read_markers: '已读水位记录',
  archived_sessions: '归档会话记录',
  followup_requests: '追问记录',
  session_prefs: '会话偏好',
  usage_snapshots: '用量快照',
  runtime_kv: '运行期键值',
};

export function createStorageTab({net, doc, isRelay, onNotify, onDataCleared}) {
  let root = null;
  let inventory = null;
  let maxAgeDays = 30;
  let prunePreview = null;
  let clearConfirmText = '';
  let includeCredentials = false;
  let loading = false;
  let busy = null;
  const latestLoad = createLatestSettingsLoad();
  let feedback = null;

  async function load() {
    if (isRelay) {
      render();
      return;
    }
    if (!root || loading || busy) return;
    const {signal, isCurrent} = latestLoad.start();
    loading = true;
    render();
    try {
      const res = await fetchAdminStorage(net, {signal});
      if (!isCurrent()) return;
      if (res.ok) {
        inventory = res.data;
      } else {
        feedback = {text: errorMessage(res, '无法读取数据与存储信息'), tone: 'error'};
      }
    } catch (error) {
      if (isCurrent()) feedback = {text: error.message || '读取数据与存储信息失败', tone: 'error'};
    } finally {
      if (isCurrent()) {
        loading = false;
        render();
      }
    }
  }

  async function runPrune(dryRun) {
    if (isRelay || busy || loading) return;
    const days = Number(maxAgeDays);
    if (!Number.isFinite(days) || days < 0 || days > 3650) {
      feedback = {text: '保留天数需为 0 至 3650 之间的数字', tone: 'warn'};
      render();
      return;
    }
    busy = dryRun ? 'preview' : 'prune';
    feedback = null;
    render();
    try {
      const res = await pruneAdminStorage(net, {dry_run: Boolean(dryRun), max_age_days: days});
      if (res.ok) {
        prunePreview = {dry_run: Boolean(dryRun), ...(res.data.prune || {})};
        if (res.data.storage) inventory = res.data.storage;
        const files = prunePreview.removed_files || 0;
        const bytes = formatBytes(prunePreview.removed_bytes || 0);
        feedback = {
          text: dryRun
            ? `预览完成：可清理 ${files} 个过期文件，预计释放 ${bytes}`
            : `清理完成：已删除 ${files} 个过期文件，释放 ${bytes}`,
          tone: 'ok',
        };
        if (!dryRun && typeof onNotify === 'function') onNotify(feedback.text, 'ok');
      } else {
        feedback = {text: errorMessage(res, '清理过期文件失败'), tone: 'error'};
      }
    } catch (error) {
      feedback = {text: error.message || '清理过期文件请求失败', tone: 'error'};
    } finally {
      if (feedback?.tone === 'error') onNotify?.(feedback.text, 'error');
      busy = null;
      render();
    }
  }

  async function runClearAll() {
    if (isRelay || busy || loading) return;
    if (clearConfirmText.trim() !== 'CLEAR') {
      feedback = {text: '请先在下方输入框准确输入 CLEAR 以确认清除全部数据', tone: 'warn'};
      render();
      return;
    }
    busy = 'clear';
    feedback = null;
    render();
    try {
      const res = await clearAdminStorage(net, {
        confirm: 'CLEAR',
        include_credentials: Boolean(includeCredentials),
      });
      if (res.ok) {
        clearConfirmText = '';
        includeCredentials = false;
        prunePreview = null;
        if (res.data.storage) inventory = res.data.storage;
        feedback = {text: '已清除全部看板观测记录与缓存附件（本机当前连接令牌已保留）', tone: 'ok'};
        if (typeof onNotify === 'function') onNotify(feedback.text, 'ok');
        if (typeof onDataCleared === 'function') onDataCleared(res.data);
      } else {
        feedback = {text: errorMessage(res, '清除全部数据失败'), tone: 'error'};
      }
    } catch (error) {
      feedback = {text: error.message || '清除全部数据请求失败', tone: 'error'};
    } finally {
      if (feedback?.tone === 'error') onNotify?.(feedback.text, 'error');
      busy = null;
      render();
    }
  }

  function refreshButton() {
    return el(doc, 'button', {
      type: 'button',
      className: `cn-btn cn-btn-secondary${loading ? ' is-action-busy' : ''}`,
      disabled: loading || Boolean(busy),
      text: loading ? '正在刷新统计…' : '刷新统计',
      dataset: {action: 'storage-refresh'},
      on: {click: () => load()},
  });
  }

  function render() {
    if (!root) return;
    clear(root);

    if (feedback) root.append(noticeBox(doc, feedback.text, feedback.tone));

    if (isRelay) {
      root.append(noticeBox(
        doc,
        '数据库统计、附件清理与清除全部数据仅支持在电脑端本机浏览器中操作。',
        'info',
      ));
      return;
    }

    if (loading && !inventory) {
      root.append(el(doc, 'div', {className: 'cn-loading', text: '正在统计本地状态库与临时文件占用…'}));
      return;
    }

    if (!inventory) {
      root.append(refreshButton());
      return;
    }

    const dirs = inventory.directories || {};
    const counts = inventory.table_counts || {};

    // 1. Overview card
    const summaryCard = el(
      doc,
      'div',
      {className: 'cn-card', dataset: {section: 'storage-overview'}},
      el(
        doc,
        'div',
        {className: 'cn-card-head'},
        el(
          doc,
          'div',
          {className: 'cn-card-title-group'},
          el(doc, 'h4', {className: 'cn-card-title', text: '状态数据库概览'}),
          badge(doc, formatBytes(inventory.total_data_bytes || 0), 'neutral'),
        ),
        refreshButton(),
      ),
      el(
        doc,
        'div',
        {className: 'cn-kv-grid'},
        el(doc, 'div', {className: 'cn-kv-line'}, el(doc, 'span', {className: 'cn-kv-label', text: '数据库路径：'}), el(doc, 'code', {className: 'cn-mono', text: inventory.db_path || '—'})),
        el(doc, 'div', {className: 'cn-kv-line'}, el(doc, 'span', {className: 'cn-kv-label', text: '主状态库体积：'}), el(doc, 'span', {text: `${formatBytes(inventory.db_size_bytes || 0)}（Schema v${inventory.schema_version ?? 0}）`})),
        el(doc, 'div', {className: 'cn-kv-line'}, el(doc, 'span', {className: 'cn-kv-label', text: '临时文件总占用：'}), el(doc, 'span', {text: formatBytes(inventory.ephemeral_total_bytes || 0)})),
      ),
    );

    const countPills = el(doc, 'div', {className: 'cn-stat-grid'});
    for (const [key, label] of Object.entries(TABLE_LABELS)) {
      if (!(key in counts)) continue;
      countPills.append(
        el(
          doc,
          'div',
          {className: 'cn-stat-tile'},
          el(doc, 'span', {className: 'cn-muted', text: label}),
          el(doc, 'strong', {text: String(counts[key] ?? 0)}),
        ),
      );
    }
    summaryCard.append(countPills);
    root.append(summaryCard);

    // 2. Directories & prune card
    const dirRows = el(doc, 'div', {className: 'cn-list'});
    for (const [key, label] of Object.entries(DIR_LABELS)) {
      const info = dirs[key] || {files: 0, bytes: 0};
      dirRows.append(
        el(
          doc,
          'div',
          {className: 'cn-list-row'},
          el(doc, 'span', {text: label}),
          el(doc, 'span', {className: 'cn-muted cn-mono', text: `${info.files || 0} 个文件 · ${formatBytes(info.bytes || 0)}`}),
        ),
      );
    }

    const pruneCard = el(
      doc,
      'div',
      {className: 'cn-card', dataset: {section: 'storage-prune'}},
      el(doc, 'h4', {className: 'cn-card-title', text: '临时附件与过期文件清理'}),
      dirRows,
      el(
        doc,
        'div',
        {className: 'cn-inline-field'},
        el(doc, 'label', {className: 'cn-field-label', text: '清理超过指定天数的附件与交接包'}),
        el(doc, 'input', {
          type: 'number',
          className: 'cn-input cn-input-sm',
          min: 0,
          max: 3650,
          value: maxAgeDays,
          disabled: Boolean(busy),
          dataset: {field: 'prune-max-age-days'},
          on: {input: (e) => { maxAgeDays = e.target.value; }},
        }),
        el(doc, 'span', {className: 'cn-muted', text: '天'}),
      ),
      prunePreview
        ? noticeBox(
            doc,
            `${prunePreview.dry_run ? '预计可清理' : '本次已清理'} ${prunePreview.removed_files || 0} 个文件（${formatBytes(prunePreview.removed_bytes || 0)}）`,
            'info',
          )
        : null,
      el(
        doc,
        'div',
        {className: 'cn-btn-row'},
        el(doc, 'button', {
          type: 'button',
          className: `cn-btn cn-btn-secondary${busy === 'preview' ? ' is-action-busy' : ''}`,
          disabled: loading || Boolean(busy),
          text: busy === 'preview' ? '正在预览…' : '预览可清理空间',
          dataset: {action: 'storage-prune-preview'},
          on: {click: () => runPrune(true)},
        }),
        el(doc, 'button', {
          type: 'button',
          className: `cn-btn cn-btn-primary${busy === 'prune' ? ' is-action-busy' : ''}`,
          disabled: loading || Boolean(busy),
          text: busy === 'prune' ? '正在清理…' : '立即清理过期附件',
          dataset: {action: 'storage-prune-run'},
          on: {click: () => runPrune(false)},
        }),
      ),
    );
    root.append(pruneCard);

    // 3. Danger zone: Clear all data
    const clearButton = el(doc, 'button', {
      type: 'button',
      className: `cn-btn cn-btn-danger${busy === 'clear' ? ' is-action-busy' : ''}`,
      disabled: Boolean(busy) || loading || clearConfirmText.trim() !== 'CLEAR',
      text: busy === 'clear' ? '清除中…' : '清除全部数据',
      dataset: {action: 'storage-clear-all'},
      on: {click: () => runClearAll()},
    });
    const clearCard = el(
      doc,
      'div',
      {className: 'cn-card cn-card-danger', dataset: {section: 'storage-clear'}},
      el(doc, 'h4', {className: 'cn-card-title', text: '清除全部数据'}),
      el(doc, 'p', {
        className: 'cn-muted',
        text: '将清空看板状态库内的观测记录、已读状态、归档标记、追问记录、审批记录与全部缓存附件，不会删除四家宿主原生的历史对话文件。本机访问令牌默认保留以防当前页面断线。',
      }),
      el(
        doc,
        'label',
        {className: 'cn-check-row'},
        el(doc, 'input', {
          type: 'checkbox',
          checked: includeCredentials,
          disabled: Boolean(busy),
          dataset: {field: 'clear-include-credentials'},
          on: {change: (e) => { includeCredentials = Boolean(e.target.checked); }},
        }),
        el(doc, 'span', {text: '同时重置远程中继配对设备、身份密钥与飞书通知凭据'}),
      ),
      el(
        doc,
        'div',
        {className: 'cn-field'},
        el(doc, 'label', {className: 'cn-field-label', text: '请输入 CLEAR 以确认执行清除'}),
        el(doc, 'input', {
          type: 'text',
          className: 'cn-input cn-mono',
          value: clearConfirmText,
          placeholder: 'CLEAR',
          disabled: Boolean(busy),
          dataset: {field: 'clear-confirm-input'},
          on: {input: (e) => {
            clearConfirmText = e.target.value;
            clearButton.disabled = Boolean(busy) || loading || clearConfirmText.trim() !== 'CLEAR';
          }},
        }),
      ),
      el(
        doc,
        'div',
        {className: 'cn-btn-row'},
        clearButton,
      ),
    );
    root.append(clearCard);
  }

  return {
    mount(container) {
      root = container;
      render();
      return load();
    },
    refresh({background = false} = {}) {
      if (!background || !inventory) return load();
    },
    destroy() {
      latestLoad.cancel();
      root = null;
    },
  };
}
