// Approval card stream renderer and interactive controller.
// Strict CSP compliant: constructs DOM nodes via createElement + textContent + CSS classes only
// (no innerHTML, no inline style attributes, no inline event attributes).

import {
  COMMAND_FOLD_CHARS,
  COMMAND_FOLD_LINES,
  classifyDiffLines,
  countLines,
  endpointDisplayName,
  filterAllowedActions,
  isExternalTicket,
  externalOptionMeta,
  formatCountdown,
  formatRawDetail,
  isBusinessTicket,
  resolveBusinessOptions,
  isRemoteCappedPending,
  isRestartCancelled,
  isTerminalState,
  outcomeKeyForTicket,
  safeHttpUrl,
  viaBadgeLabel,
} from './constants.js';

const ACTION_STYLE_CLASS = {
  approve: 'is-primary',
  reject: 'is-danger-outline',
  allow_once: 'is-primary',
  allow_session: 'is-secondary',
  deny: 'is-danger-outline',
  deny_with_message: 'is-danger-outline',
  deny_and_stop: 'is-danger',
};

function makeEl(doc, tag, className = '', text = '') {
  const el = doc.createElement(tag);
  if (className) el.className = className;
  if (text !== '' && text !== null && text !== undefined) el.textContent = String(text);
  return el;
}

function ticketTimeSec(ticket) {
  const raw = Number(ticket?.decided_by?.at || ticket?.updated_at || ticket?.created_at || 0);
  if (!Number.isFinite(raw) || raw <= 0) return 0;
  return raw > 1e11 ? raw / 1000 : raw;
}

function formatDecisionTime(timestamp) {
  const num = Number(timestamp);
  if (!Number.isFinite(num) || num <= 0) return '';
  try {
    return new Intl.DateTimeFormat('zh-CN', {hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false}).format(new Date(num * 1000));
  } catch {
    return '';
  }
}

export function createApprovalCardsRenderer({
  doc = globalThis.document,
  i18n,
  now = () => Date.now() / 1000,
  copyText = null,
  setTimeoutFn = globalThis.setTimeout,
  clearTimeoutFn = globalThis.clearTimeout,
  onDecide = () => {},
  onFocusPrompt = null,
} = {}) {
  const t = (key, vars, fallback) => (i18n && typeof i18n.t === 'function' ? i18n.t(key, vars, fallback) : (fallback ?? key));

  const expandedTerminalIds = new Set();
  const expandedTerminalGroupSessions = new Set();
  const expandedCommandIds = new Set();
  const denyFormOpenIds = new Set();
  const denyDraftByTicket = new Map();
  const denyErrorByTicket = new Map();
  const submittingByTicket = new Map();
  const noticeByTicket = new Map();

  let lastContainer = null;
  let lastTickets = [];
  let lastOptions = {};

  function setSubmitting(ticketId, decision) {
    if (decision) submittingByTicket.set(ticketId, decision);
    else submittingByTicket.delete(ticketId);
  }

  function setNotice(ticketId, notice) {
    if (notice && notice.text) noticeByTicket.set(ticketId, notice);
    else noticeByTicket.delete(ticketId);
  }

  function markExpanded(ticketId, expanded = true) {
    if (expanded) expandedTerminalIds.add(ticketId);
    else expandedTerminalIds.delete(ticketId);
  }

  function clearDraft(ticketId) {
    denyFormOpenIds.delete(ticketId);
    denyDraftByTicket.delete(ticketId);
    denyErrorByTicket.delete(ticketId);
  }

  function rerender() {
    if (lastContainer) render(lastContainer, lastTickets, lastOptions);
  }

  async function runCopy(text) {
    if (typeof copyText === 'function') {
      try {
        return await copyText(text);
      } catch {
        return false;
      }
    }
    try {
      if (globalThis.navigator?.clipboard?.writeText) {
        await globalThis.navigator.clipboard.writeText(text);
        return true;
      }
    } catch {
      return false;
    }
    return false;
  }

  function buildRiskBanner(risk) {
    if (!risk || typeof risk !== 'object') return null;
    const reason = typeof risk.reason === 'string' ? risk.reason.trim() : '';
    const flags = Array.isArray(risk.flags) ? risk.flags.filter((f) => f !== null && f !== undefined && String(f).trim() !== '') : [];
    if (!reason && !flags.length) return null;

    const box = makeEl(doc, 'div', 'approval-risk');
    box.setAttribute('role', 'note');
    const head = makeEl(doc, 'div', 'approval-risk-head');
    head.append(makeEl(doc, 'span', 'approval-risk-badge', t('approvals.riskTitle', undefined, '风险提示')));
    if (reason) head.append(makeEl(doc, 'span', 'approval-risk-reason', reason));
    box.append(head);

    if (flags.length) {
      const list = makeEl(doc, 'div', 'approval-risk-flags');
      for (const flag of flags) {
        list.append(makeEl(doc, 'span', 'approval-risk-flag', String(flag)));
      }
      box.append(list);
    }
    return box;
  }

  function buildCommandBlock(ticketId, command) {
    const raw = String(command || '');
    if (!raw) return null;
    const wrap = makeEl(doc, 'div', 'approval-command-wrap');
    const bar = makeEl(doc, 'div', 'approval-command-bar');
    bar.append(makeEl(doc, 'span', 'approval-command-label', t('approvals.commandLabel', undefined, '命令')));

    const copyBtn = makeEl(doc, 'button', 'approval-copy-btn', t('common.copy', undefined, '复制'));
    copyBtn.type = 'button';
    copyBtn.setAttribute('aria-label', t('approvals.copyCommand', undefined, '复制命令'));
    let copyTimer = null;
    copyBtn.addEventListener('click', async () => {
      const ok = await runCopy(raw);
      copyBtn.textContent = ok ? t('common.copied', undefined, '已复制') : t('common.copyFailed', undefined, '复制失败');
      copyBtn.classList.toggle('is-copied', !!ok);
      if (copyTimer) clearTimeoutFn(copyTimer);
      copyTimer = setTimeoutFn(() => {
        copyBtn.textContent = t('common.copy', undefined, '复制');
        copyBtn.classList.remove('is-copied');
      }, 1500);
    });
    bar.append(copyBtn);
    wrap.append(bar);

    const lineCount = countLines(raw);
    const collapsible = lineCount > COMMAND_FOLD_LINES || raw.length > COMMAND_FOLD_CHARS;
    const expanded = expandedCommandIds.has(ticketId);
    const pre = makeEl(doc, 'pre', 'approval-code' + (collapsible && !expanded ? ' is-collapsed' : ''));
    const code = makeEl(doc, 'code', '', raw);
    pre.append(code);
    wrap.append(pre);

    if (collapsible) {
      const foldBtn = makeEl(
        doc,
        'button',
        'approval-fold-btn',
        expanded
          ? t('approvals.collapseCommand', undefined, '收起命令')
          : t('approvals.expandCommand', {count: lineCount}, `展开全部命令（共 ${lineCount} 行）`),
      );
      foldBtn.type = 'button';
      foldBtn.setAttribute('aria-expanded', String(expanded));
      foldBtn.addEventListener('click', () => {
        const nextOpen = !expandedCommandIds.has(ticketId);
        if (nextOpen) expandedCommandIds.add(ticketId);
        else expandedCommandIds.delete(ticketId);
        pre.classList.toggle('is-collapsed', !nextOpen);
        foldBtn.setAttribute('aria-expanded', String(nextOpen));
        foldBtn.textContent = nextOpen
          ? t('approvals.collapseCommand', undefined, '收起命令')
          : t('approvals.expandCommand', {count: lineCount}, `展开全部命令（共 ${lineCount} 行）`);
      });
      wrap.append(foldBtn);
    }

    return wrap;
  }

  function buildFilesBlock(files, truncatedCount) {
    if (!Array.isArray(files) || !files.length) return null;
    const section = makeEl(doc, 'div', 'approval-files');
    section.append(makeEl(doc, 'div', 'approval-files-head', t('approvals.filesLabel', {count: files.length}, `文件变更（${files.length}）`)));

    const list = makeEl(doc, 'div', 'approval-files-list');
    for (const file of files) {
      if (!file || typeof file !== 'object') continue;
      const item = makeEl(doc, 'div', 'approval-file-item');
      const row = makeEl(doc, 'div', 'approval-file-row');
      const change = ['add', 'update', 'delete', 'move'].includes(file.change) ? file.change : 'update';
      row.append(makeEl(doc, 'span', `approval-file-change is-${change}`, t(`approvals.fileChanges.${change}`, undefined, change)));
      const pathText = file.move_path ? `${file.path || ''} → ${file.move_path}` : String(file.path || '');
      row.append(makeEl(doc, 'code', 'approval-file-path', pathText));
      item.append(row);

      const hasDiff = typeof file.diff === 'string' && file.diff.length > 0;
      const hasOld = typeof file.old_text === 'string' && file.old_text.length > 0;
      const hasNew = typeof file.new_text === 'string' && file.new_text.length > 0;
      if (hasDiff || hasOld || hasNew) {
        const details = makeEl(doc, 'details', 'approval-file-diff');
        const summary = makeEl(
          doc,
          'summary',
          'approval-file-diff-summary',
          hasDiff ? t('approvals.viewDiff', undefined, '查看补丁详情') : t('approvals.viewFileChange', undefined, '查看变更内容'),
        );
        details.append(summary);

        if (hasDiff) {
          const pre = makeEl(doc, 'pre', 'approval-diff-pre');
          for (const line of classifyDiffLines(file.diff)) {
            pre.append(makeEl(doc, 'span', `diff-line diff-${line.type}`, line.text));
          }
          details.append(pre);
        } else {
          if (hasOld) {
            details.append(makeEl(doc, 'div', 'approval-text-label', t('approvals.oldTextLabel', undefined, '修改前')));
            const oldPre = makeEl(doc, 'pre', 'approval-code approval-old-text');
            oldPre.append(makeEl(doc, 'code', '', file.old_text));
            details.append(oldPre);
          }
          if (hasNew) {
            details.append(makeEl(doc, 'div', 'approval-text-label', t('approvals.newTextLabel', undefined, '修改后')));
            const newPre = makeEl(doc, 'pre', 'approval-code approval-new-text');
            newPre.append(makeEl(doc, 'code', '', file.new_text));
            details.append(newPre);
          }
        }
        item.append(details);
      }

      list.append(item);
    }
    section.append(list);

    const truncated = Number(truncatedCount || 0);
    if (truncated > 0) {
      section.append(makeEl(doc, 'div', 'approval-files-truncated', t('approvals.filesTruncated', {count: truncated}, `另有 ${truncated} 个文件未展开显示`)));
    }
    return section;
  }

  function buildDetailContent(ticket) {
    const frag = makeEl(doc, 'div', 'approval-detail-content');
    const detail = ticket.detail && typeof ticket.detail === 'object' ? ticket.detail : {};

    const riskEl = buildRiskBanner(ticket.risk);
    if (riskEl) frag.append(riskEl);

    if (ticket.summary) {
      frag.append(makeEl(doc, 'p', 'approval-summary', ticket.summary));
    }

    if (detail.cwd) {
      const cwdRow = makeEl(doc, 'div', 'approval-cwd');
      cwdRow.append(makeEl(doc, 'span', 'approval-cwd-label', t('approvals.cwdLabel', undefined, '工作目录')));
      cwdRow.append(makeEl(doc, 'code', 'approval-cwd-value', detail.cwd));
      frag.append(cwdRow);
    }

    if (detail.command) {
      const cmdEl = buildCommandBlock(ticket.id, detail.command);
      if (cmdEl) frag.append(cmdEl);
    }

    if (Array.isArray(detail.files) && detail.files.length) {
      const filesEl = buildFilesBlock(detail.files, detail.files_truncated);
      if (filesEl) frag.append(filesEl);
    }

    if (detail.raw !== undefined && detail.raw !== null) {
      const rawText = formatRawDetail(detail.raw);
      if (rawText) {
        const rawDetails = makeEl(doc, 'details', 'approval-raw');
        rawDetails.append(makeEl(doc, 'summary', 'approval-raw-summary', t('approvals.rawDetailSummary', undefined, '查看原始详情')));
        const rawPre = makeEl(doc, 'pre', 'approval-code approval-raw-pre');
        rawPre.append(makeEl(doc, 'code', '', rawText));
        rawDetails.append(rawPre);
        frag.append(rawDetails);
      }
    }

    return frag;
  }

  function buildMetaBadges(ticket, permissionsSnapshot) {
    const meta = makeEl(doc, 'div', 'approval-meta');
    const bound = ['action_code', 'revision', 'draft_id', 'payload_sha256'].some(key => ticket.metadata?.[key] !== undefined);
    const kind = isBusinessTicket(ticket) ? (bound ? 'business_action' : 'external') : ticket.kind || 'other';
    if (isExternalTicket(ticket)) {
      for (const value of [ticket.metadata?.platform, ticket.metadata?.short_id]) {
        if (typeof value === 'string' && value.trim()) meta.append(makeEl(doc, 'span', 'approval-endpoint', value));
      }
    }
    meta.append(makeEl(doc, 'span', `approval-kind is-kind-${kind}`, t(`approvals.kinds.${kind}`, undefined, t('approvals.kinds.other', undefined, '其他操作'))));
    if (ticket.tool) {
      meta.append(makeEl(doc, 'code', 'approval-tool', ticket.tool));
    }
    if (ticket.endpoint && ticket.endpoint !== 'unknown') {
      meta.append(makeEl(doc, 'span', 'approval-endpoint', endpointDisplayName(ticket.endpoint, permissionsSnapshot, t)));
    }
    return meta;
  }

  function buildBusinessBindingBlock(ticket) {
    const block = makeEl(doc, 'div', 'approval-business-binding');
    const fields = [
      ['action_code', 'businessActionCode', '动作编号'],
      ['revision', 'businessRevision', '版本'],
      ['draft_id', 'businessDraftId', '草稿编号'],
      ['payload_sha256', 'businessPayloadSha256', '摘要指纹'],
    ];
    for (const [field, key, fallback] of fields) {
      const value = ticket.metadata?.[field];
      if (value === undefined || value === null) continue;
      const raw = String(value);
      const row = makeEl(doc, 'div', 'approval-business-binding-row');
      row.append(makeEl(doc, 'span', 'approval-business-binding-label', t(`approvals.${key}`, undefined, fallback)));
      const compact = field === 'payload_sha256' && raw.length > 24 ? `${raw.slice(0, 12)}…${raw.slice(-12)}` : raw;
      const text = makeEl(doc, 'code', 'approval-business-binding-value', compact);
      text.title = raw;
      row.append(text);
      block.append(row);
    }
    return block;
  }

  function buildBusinessPreviewBlock(ticket) {
    const preview = ticket.metadata?.preview;
    if (!preview || typeof preview !== 'object' || Array.isArray(preview)) return null;
    const box = makeEl(doc, 'div', 'approval-business-preview');

    const actionLabel = typeof preview.action_label === 'string' ? preview.action_label.trim() : '';
    const targetText = typeof preview.target === 'string' ? preview.target.trim() : '';
    if (actionLabel || targetText) {
      const headRow = makeEl(doc, 'div', 'approval-preview-head');
      if (actionLabel) headRow.append(makeEl(doc, 'span', 'approval-preview-action-badge', actionLabel));
      if (targetText) headRow.append(makeEl(doc, 'span', 'approval-preview-target', targetText));
      box.append(headRow);
    }

    const messageText = typeof preview.message_text === 'string' ? preview.message_text : '';
    if (messageText.trim()) {
      box.append(makeEl(doc, 'blockquote', 'approval-preview-quote', messageText));
    }

    if (Array.isArray(preview.items) && preview.items.length) {
      const entries = [];
      for (const item of preview.items) {
        if (entries.length >= 10) break;
        if (!item || typeof item !== 'object') continue;
        const label = item.label === null || item.label === undefined ? '' : String(item.label).trim();
        const value = item.value === null || item.value === undefined ? '' : String(item.value).trim();
        if (!label && !value) continue;
        entries.push({label, value});
      }
      if (entries.length) {
        const table = makeEl(doc, 'div', 'approval-preview-items');
        for (const entry of entries) {
          const row = makeEl(doc, 'div', 'approval-preview-item');
          row.append(makeEl(doc, 'span', 'approval-preview-item-label', entry.label));
          row.append(makeEl(doc, 'span', 'approval-preview-item-value', entry.value));
          table.append(row);
        }
        box.append(table);
      }
    }

    const safeUrl = safeHttpUrl(preview.url);
    if (safeUrl) {
      const urlLabel = typeof preview.url_label === 'string' && preview.url_label.trim()
        ? preview.url_label.trim()
        : t('approvals.viewDetailLink', undefined, '查看详情');
      const linkRow = makeEl(doc, 'div', 'approval-preview-link-row');
      const link = makeEl(doc, 'a', 'approval-preview-link', urlLabel);
      link.href = safeUrl;
      link.setAttribute('href', safeUrl);
      link.target = '_blank';
      link.setAttribute('target', '_blank');
      link.rel = 'noopener noreferrer';
      link.setAttribute('rel', 'noopener noreferrer');
      linkRow.append(link);
      box.append(linkRow);
    }

    const riskNote = typeof preview.risk_note === 'string' ? preview.risk_note.trim() : '';
    if (riskNote) {
      const riskEl = makeEl(doc, 'div', 'approval-preview-risk', riskNote);
      riskEl.setAttribute('role', 'note');
      box.append(riskEl);
    }

    return box.children.length ? box : null;
  }

  function buildBusinessMainContent(ticket) {
    const previewEl = buildBusinessPreviewBlock(ticket);
    if (previewEl) return previewEl;
    if (ticket.summary) return makeEl(doc, 'p', 'approval-summary', ticket.summary);
    return null;
  }

  function buildBusinessTechDetails(ticket) {
    const bindingBlock = buildBusinessBindingBlock(ticket);
    if (!bindingBlock.children.length) return null;
    const rawCode = ticket.metadata?.action_code;
    const codeStr = rawCode !== undefined && rawCode !== null ? String(rawCode).trim() : '';
    const rawRev = ticket.metadata?.revision;
    const revText = rawRev !== undefined && rawRev !== null ? String(rawRev).trim() : '';
    const revStr = revText ? (/^v/i.test(revText) ? revText : `v${revText}`) : '';
    const tag = codeStr && revStr ? `#${codeStr}-${revStr}` : codeStr ? `#${codeStr}` : revStr;
    const summaryText = tag
      ? t('approvals.techDetailsSummaryTag', {tag}, `技术详情（${tag}）`)
      : t('approvals.techDetailsSummary', undefined, '技术详情');
    const details = makeEl(doc, 'details', 'approval-tech-details');
    details.open = false;
    details.append(makeEl(doc, 'summary', 'approval-tech-details-summary', summaryText));
    details.append(bindingBlock);
    return details;
  }

  function buildPendingCard(ticket, permissionsSnapshot) {
    const business = isBusinessTicket(ticket);
    const card = makeEl(doc, 'article', 'approval-card is-pending' + (business ? ' is-business' : ''));
    if (business) card.dataset.ticketKind = 'business_action';
    card.dataset.ticketId = ticket.id;
    card.dataset.state = 'pending';

    const head = makeEl(doc, 'div', 'approval-card-head');
    const headLeft = makeEl(doc, 'div', 'approval-card-head-left');
    headLeft.append(makeEl(doc, 'span', 'approval-status-pill is-pending', business ? t('approvals.businessPendingBadge', undefined, '待授权') : t('approvals.pendingBadge', undefined, '待审批')));
    headLeft.append(buildMetaBadges(ticket, permissionsSnapshot));
    head.append(headLeft);

    const countdown = formatCountdown(ticket.expires_at, now());
    if (countdown) {
      const cdEl = makeEl(
        doc,
        'span',
        'approval-countdown' + (countdown.urgent ? ' is-urgent' : '') + (countdown.expired ? ' is-expired' : ''),
        countdown.expired
          ? t('approvals.countdownExpired', undefined, '已到期，正在同步…')
          : t('approvals.countdownRemaining', {time: countdown.text}, `剩余 ${countdown.text}`),
      );
      cdEl.dataset.expiresAt = String(ticket.expires_at);
      cdEl.dataset.ticketId = ticket.id;
      head.append(cdEl);
    }
    card.append(head);

    card.append(makeEl(doc, 'h4', 'approval-title', ticket.title || ticket.tool || t('approvals.defaultTitle', undefined, '权限请求')));

    if (business) {
      const mainContent = buildBusinessMainContent(ticket);
      if (mainContent) card.append(mainContent);
    } else {
      const body = buildDetailContent(ticket);
      if (body.children.length) card.append(body);
    }

    if (isRemoteCappedPending(ticket)) {
      const capNotice = makeEl(
        doc,
        'div',
        'approval-remote-cap-notice',
        t('approvals.remoteCapDenyOnly', undefined, '当前通过远程访问，受远程权限上限保护仅允许拒绝；如需批准请在电脑端操作或调整远程上限'),
      );
      capNotice.setAttribute('role', 'note');
      card.append(capNotice);
    }

    const notice = noticeByTicket.get(ticket.id);
    if (notice && notice.text) {
      const noticeEl = makeEl(doc, 'div', `approval-card-notice is-${notice.type || 'error'}`, notice.text);
      noticeEl.setAttribute('role', 'alert');
      card.append(noticeEl);
    }

    const bound = business && ['action_code', 'revision', 'draft_id', 'payload_sha256'].some(key => ticket.metadata?.[key] !== undefined);
    const businessOptions = bound ? resolveBusinessOptions(ticket) : [];
    const actions = bound ? businessOptions.map(opt => opt.id) : filterAllowedActions(ticket.actions, ticket);
    const busyDecision = submittingByTicket.get(ticket.id) || null;
    const actionsBar = makeEl(doc, 'div', 'approval-card-actions');
    for (const action of actions) {
      const external = isExternalTicket(ticket);
      const option = externalOptionMeta(ticket, action);
      const externalClass = {'primary': 'is-primary', 'danger': 'is-danger', 'danger-outline': 'is-danger-outline', 'secondary': 'is-secondary', 'ghost': 'is-ghost'}[option.style]
        || (/confirm|approve/i.test(action) ? 'is-primary' : /cancel|reject|deny/i.test(action) ? 'is-danger-outline' : 'is-secondary');
      const btn = makeEl(
        doc,
        'button',
        `approval-btn ${external ? externalClass : ACTION_STYLE_CLASS[action] || 'is-secondary'}`,
        busyDecision === action
          ? t('approvals.submitting', undefined, '提交中…')
          : bound ? businessOptions.find(opt => opt.id === action).label : external ? option.label : t(`approvals.actions.${action}`, undefined, action),
      );
      btn.type = 'button';
      btn.dataset.decision = action;
      btn.disabled = Boolean(busyDecision);
      if (!external && action === 'deny_with_message') {
        btn.setAttribute('aria-expanded', String(denyFormOpenIds.has(ticket.id)));
        btn.addEventListener('click', () => {
          if (submittingByTicket.has(ticket.id)) return;
          if (denyFormOpenIds.has(ticket.id)) {
            denyFormOpenIds.delete(ticket.id);
            denyErrorByTicket.delete(ticket.id);
          } else {
            denyFormOpenIds.add(ticket.id);
          }
          rerender();
        });
      } else {
        btn.addEventListener('click', () => {
          if (submittingByTicket.has(ticket.id)) return;
          onDecide(ticket, action, null);
        });
      }
      actionsBar.append(btn);
    }
    card.append(actionsBar);

    if (business) {
      const techDetails = buildBusinessTechDetails(ticket);
      if (techDetails) card.append(techDetails);
    }

    if (!isExternalTicket(ticket) && actions.includes('deny_with_message') && denyFormOpenIds.has(ticket.id)) {
      const form = makeEl(doc, 'form', 'approval-deny-form');
      form.dataset.ticketId = ticket.id;

      const label = makeEl(doc, 'label', 'approval-deny-label', t('approvals.denyMessageLabel', undefined, '填写拒绝说明'));
      const textarea = makeEl(doc, 'textarea', 'approval-deny-input');
      textarea.rows = 2;
      textarea.maxLength = 2000;
      textarea.placeholder = t('approvals.denyMessagePlaceholder', undefined, '说明拒绝原因或给模型的替代指示…');
      textarea.setAttribute('aria-label', t('approvals.denyMessageLabel', undefined, '填写拒绝说明'));
      textarea.value = denyDraftByTicket.get(ticket.id) || '';
      textarea.disabled = Boolean(busyDecision);
      textarea.addEventListener('input', () => {
        denyDraftByTicket.set(ticket.id, textarea.value);
        if (textarea.value.trim() && denyErrorByTicket.has(ticket.id)) {
          denyErrorByTicket.delete(ticket.id);
          inlineErr.textContent = '';
          inlineErr.hidden = true;
        }
      });

      const inlineErr = makeEl(doc, 'div', 'approval-inline-error', denyErrorByTicket.get(ticket.id) || '');
      inlineErr.setAttribute('role', 'alert');
      inlineErr.hidden = !denyErrorByTicket.has(ticket.id);

      const formActions = makeEl(doc, 'div', 'approval-deny-actions');
      const submitBtn = makeEl(
        doc,
        'button',
        'approval-btn is-danger',
        busyDecision === 'deny_with_message'
          ? t('approvals.submitting', undefined, '提交中…')
          : t('approvals.denyMessageSubmit', undefined, '确认拒绝并发送说明'),
      );
      submitBtn.type = 'submit';
      submitBtn.dataset.action = 'submit-deny-message';
      submitBtn.disabled = Boolean(busyDecision);

      const cancelBtn = makeEl(doc, 'button', 'approval-btn is-ghost', t('common.cancel', undefined, '取消'));
      cancelBtn.type = 'button';
      cancelBtn.dataset.action = 'cancel-deny-message';
      cancelBtn.disabled = Boolean(busyDecision);
      cancelBtn.addEventListener('click', () => {
        denyFormOpenIds.delete(ticket.id);
        denyErrorByTicket.delete(ticket.id);
        rerender();
      });

      form.addEventListener('submit', (event) => {
        event.preventDefault();
        if (submittingByTicket.has(ticket.id)) return;
        const msg = String(textarea.value || '').trim();
        if (!msg) {
          const errText = t('approvals.denyMessageRequired', undefined, '请先填写拒绝说明，再提交');
          denyErrorByTicket.set(ticket.id, errText);
          inlineErr.textContent = errText;
          inlineErr.hidden = false;
          textarea.focus?.();
          return;
        }
        denyErrorByTicket.delete(ticket.id);
        onDecide(ticket, 'deny_with_message', msg);
      });

      formActions.append(submitBtn, cancelBtn);
      form.append(label, textarea, inlineErr, formActions);
      card.append(form);
    }

    return card;
  }

  function buildRestartCancelledCard(ticket, permissionsSnapshot) {
    const card = makeEl(doc, 'article', 'approval-card is-restart-cancelled');
    card.dataset.ticketId = ticket.id;
    card.dataset.state = 'cancelled';
    card.dataset.restartCancelled = 'true';

    const head = makeEl(doc, 'div', 'approval-card-head');
    const headLeft = makeEl(doc, 'div', 'approval-card-head-left');
    headLeft.append(makeEl(doc, 'span', 'approval-status-pill is-restart', t('approvals.restartBadge', undefined, '重启作废')));
    headLeft.append(buildMetaBadges(ticket, permissionsSnapshot));
    head.append(headLeft);
    card.append(head);

    card.append(makeEl(doc, 'h4', 'approval-title', ticket.title || ticket.tool || t('approvals.defaultTitle', undefined, '权限请求')));

    const alert = makeEl(
      doc,
      'div',
      'approval-restart-alert',
      t('approvals.restartCancelledAlert', undefined, '看板重启导致该次待决审批已作废，请重新发送追问发起'),
    );
    alert.setAttribute('role', 'status');
    card.append(alert);

    if (ticket.summary) {
      card.append(makeEl(doc, 'p', 'approval-summary', ticket.summary));
    }

    if (typeof onFocusPrompt === 'function') {
      const actionsBar = makeEl(doc, 'div', 'approval-card-actions');
      const focusBtn = makeEl(doc, 'button', 'approval-btn is-secondary', t('approvals.focusPromptButton', undefined, '去输入框重新发起'));
      focusBtn.type = 'button';
      focusBtn.dataset.action = 'focus-prompt';
      focusBtn.addEventListener('click', () => onFocusPrompt(ticket));
      actionsBar.append(focusBtn);
      card.append(actionsBar);
    }

    return card;
  }

  function buildTerminalCard(ticket, permissionsSnapshot) {
    const business = isBusinessTicket(ticket);
    const state = ticket.state || 'cancelled';
    const details = makeEl(doc, 'details', `approval-card is-terminal is-state-${state}${business ? ' is-business' : ''}`);
    if (business) details.dataset.ticketKind = 'business_action';
    details.dataset.ticketId = ticket.id;
    details.dataset.state = state;
    details.open = expandedTerminalIds.has(ticket.id);
    details.addEventListener('toggle', () => {
      if (details.open) expandedTerminalIds.add(ticket.id);
      else expandedTerminalIds.delete(ticket.id);
    });

    const outcomeKey = outcomeKeyForTicket(ticket);
    const baseOutcomeText = t(`approvals.outcomes.${outcomeKey}`, undefined, outcomeKey);
    const chosenLabel = ticket.state === 'decided' && ticket.decision ? externalOptionMeta(ticket, ticket.decision).label : '';
    const outcomeText = chosenLabel ? `${baseOutcomeText} · ${chosenLabel}` : baseOutcomeText;
    const viaText = ticket.decided_by ? viaBadgeLabel(ticket.decided_by, t, ticket) : '';
    const deliveryFailed = !isBusinessTicket(ticket) && typeof ticket.delivery === 'string' && ticket.delivery.startsWith('failed');

    const summary = makeEl(doc, 'summary', 'approval-terminal-summary');
    summary.append(makeEl(doc, 'span', `approval-status-pill is-${state}`, outcomeText));
    summary.append(makeEl(doc, 'span', 'approval-terminal-title', ticket.title || ticket.tool || t('approvals.defaultTitle', undefined, '权限请求')));
    if (viaText) {
      const viaEl = makeEl(doc, 'span', 'approval-via-pill', viaText);
      const actor = [ticket.decided_by?.principal, ticket.decided_by?.device_id].filter(Boolean).join(' · ');
      if (actor) { viaEl.title = `${viaText} · ${actor}`; viaEl.textContent = `${viaText} · ${actor}`; }
      summary.append(viaEl);
    }
    if (deliveryFailed) {
      summary.append(makeEl(doc, 'span', 'approval-undelivered-pill', t('approvals.undeliveredBadge', undefined, '未送达宿主')));
    }
    details.append(summary);

    const body = makeEl(doc, 'div', 'approval-terminal-body');

    const notice = noticeByTicket.get(ticket.id);
    if (notice && notice.text) {
      const noticeEl = makeEl(doc, 'div', `approval-card-notice is-${notice.type || 'info'}`, notice.text);
      noticeEl.setAttribute('role', 'status');
      body.append(noticeEl);
    }

    if (deliveryFailed && (!notice || !String(notice.text).includes(ticket.delivery))) {
      const failEl = makeEl(
        doc,
        'div',
        'approval-card-notice is-warn',
        t('approvals.undeliveredNotice', {reason: ticket.delivery}, `决定已记录，但未能送达宿主（${ticket.delivery}）`),
      );
      failEl.setAttribute('role', 'alert');
      body.append(failEl);
    }

    const resMeta = makeEl(doc, 'div', 'approval-resolution-meta');
    resMeta.append(buildMetaBadges(ticket, permissionsSnapshot));
    if (viaText) {
      const timeStr = formatDecisionTime(ticket.decided_by?.at || ticket.updated_at);
      const actor = [ticket.decided_by?.principal, ticket.decided_by?.device_id].filter(Boolean).join(' · ');
      const deviceSuffix = actor ? `（${actor}）` : '';
      const byText = t('approvals.decidedByPrefix', {via: `${viaText}${deviceSuffix}${timeStr ? ` · ${timeStr}` : ''}`}, `处理来源：${viaText}`);
      resMeta.append(makeEl(doc, 'div', 'approval-resolution-line', byText));
    }
    if (ticket.message) {
      resMeta.append(makeEl(doc, 'div', 'approval-resolution-line', t('approvals.messageLabelPrefix', {message: ticket.message}, `附带说明：${ticket.message}`)));
    }
    if (ticket.state_reason) {
      resMeta.append(makeEl(doc, 'div', 'approval-resolution-line', t('approvals.reasonLabelPrefix', {reason: ticket.state_reason}, `状态说明：${ticket.state_reason}`)));
    }
    body.append(resMeta);

    if (business) {
      const mainContent = buildBusinessMainContent(ticket);
      if (mainContent) body.append(mainContent);
      const techDetails = buildBusinessTechDetails(ticket);
      if (techDetails) body.append(techDetails);
    } else {
      const detailContent = buildDetailContent(ticket);
      if (detailContent.children.length) body.append(detailContent);
    }

    details.append(body);
    return details;
  }

  function buildTerminalProcessGroup(tickets, permissionsSnapshot, groupKey) {
    const group = makeEl(doc, 'details', 'process-details approval-process-group');
    group.dataset.terminalCount = String(tickets.length);

    let approved = 0;
    let denied = 0;
    let decided = 0;
    let other = 0;
    let allCommands = true;
    let needsAttention = false;

    for (const ticket of tickets) {
      if (ticket.state === 'approved') approved += 1;
      else if (ticket.state === 'denied') denied += 1;
      else if (ticket.state === 'decided') decided += 1;
      else other += 1;
      if (ticket.kind !== 'command' || isBusinessTicket(ticket)) allCommands = false;
      const deliveryFailed = !isBusinessTicket(ticket) && typeof ticket.delivery === 'string' && ticket.delivery.startsWith('failed');
      const hasNotice = Boolean(noticeByTicket.get(ticket.id)?.text);
      if (deliveryFailed || hasNotice || expandedTerminalIds.has(ticket.id)) {
        needsAttention = true;
      }
    }

    group.open = expandedTerminalGroupSessions.has(groupKey) || needsAttention;
    group.addEventListener('toggle', () => {
      if (group.open) expandedTerminalGroupSessions.add(groupKey);
      else expandedTerminalGroupSessions.delete(groupKey);
    });

    const summary = makeEl(doc, 'summary', 'process-summary approval-process-summary');
    const dotClass = denied > 0 ? 'is-denied' : approved + decided > 0 ? 'is-approved' : 'is-other';
    summary.append(makeEl(doc, 'span', `approval-process-dot ${dotClass}`));

    let summaryLabel = '';
    if (approved === tickets.length) {
      const noun = allCommands ? '条命令' : '条操作';
      summaryLabel = t(
        'approvals.processSummaryApproved',
        {count: tickets.length},
        `过程审批 · 已放行 ${tickets.length} ${noun}`,
      );
    } else {
      const parts = [];
      if (approved > 0) parts.push(`${approved} 条放行`);
      if (decided > 0) parts.push(`${decided} 条已处理`);
      if (denied > 0) parts.push(`${denied} 条拒绝`);
      if (other > 0) parts.push(`${other} 条已结束`);
      summaryLabel = t(
        'approvals.processSummaryMixed',
        {count: tickets.length, breakdown: parts.join(' · ')},
        `过程审批 · 共 ${tickets.length} 条（${parts.join(' · ')}）`,
      );
    }
    summary.append(makeEl(doc, 'span', 'process-summary-text', summaryLabel));
    const chev = makeEl(doc, 'span', 'process-pill-chev', '›');
    chev.setAttribute('aria-hidden', 'true');
    summary.append(chev);
    group.append(summary);

    const listEl = makeEl(doc, 'div', 'approval-process-list');
    for (const ticket of tickets) {
      listEl.append(buildTerminalCard(ticket, permissionsSnapshot));
    }
    group.append(listEl);
    return group;
  }

  function render(container, tickets, options = {}) {
    lastContainer = container;
    lastTickets = Array.isArray(tickets) ? tickets : [];
    lastOptions = options || {};
    if (!container) return;

    const list = lastTickets.filter((item) => item && typeof item === 'object' && item.id);
    if (!list.length) {
      container.hidden = true;
      container.replaceChildren();
      return;
    }

    const pending = [];
    const restartCancelled = [];
    const terminal = [];
    for (const ticket of list) {
      if (ticket.state === 'pending') pending.push(ticket);
      else if (isRestartCancelled(ticket)) restartCancelled.push(ticket);
      else if (isTerminalState(ticket.state)) terminal.push(ticket);
      else terminal.push(ticket);
    }

    const permissionsSnapshot = options.permissionsSnapshot || null;
    const groupKey = String(options.sessionId || '__default__');
    const latestUserTime = Number(options.latestUserMessageTime || 0);
    const activeTerminal = latestUserTime > 0
      ? terminal.filter((ticket) => {
          const deliveryFailed = !isBusinessTicket(ticket) && typeof ticket.delivery === 'string' && ticket.delivery.startsWith('failed');
          if (deliveryFailed || noticeByTicket.get(ticket.id)?.text) return true;
          const tSec = ticketTimeSec(ticket);
          return tSec <= 0 || tSec >= latestUserTime - 2;
        })
      : terminal;

    if (!pending.length && !restartCancelled.length && !activeTerminal.length) {
      container.hidden = true;
      container.replaceChildren();
      return;
    }

    const nodes = [];
    for (const ticket of pending) nodes.push(buildPendingCard(ticket, permissionsSnapshot));
    for (const ticket of restartCancelled) nodes.push(buildRestartCancelledCard(ticket, permissionsSnapshot));
    if (activeTerminal.length) {
      nodes.push(buildTerminalProcessGroup(activeTerminal, permissionsSnapshot, groupKey));
    }

    container.hidden = false;
    container.replaceChildren(...nodes);
  }

  // Update countdown text in place every second without disturbing DOM focus or open forms.
  function updateCountdowns(container, nowSec = now()) {
    const expiredIds = [];
    if (!container || typeof container.querySelectorAll !== 'function') return expiredIds;
    const nodes = container.querySelectorAll('.approval-countdown[data-expires-at]');
    for (const node of nodes) {
      const expiresAt = Number(node.dataset?.expiresAt || node.getAttribute?.('data-expires-at'));
      const countdown = formatCountdown(expiresAt, nowSec);
      if (!countdown) continue;
      node.textContent = countdown.expired
        ? t('approvals.countdownExpired', undefined, '已到期，正在同步…')
        : t('approvals.countdownRemaining', {time: countdown.text}, `剩余 ${countdown.text}`);
      node.classList?.toggle('is-urgent', countdown.urgent);
      node.classList?.toggle('is-expired', countdown.expired);
      if (countdown.expired) {
        const tid = node.dataset?.ticketId || node.getAttribute?.('data-ticket-id');
        if (tid) expiredIds.push(tid);
      }
    }
    return expiredIds;
  }

  return {
    render,
    updateCountdowns,
    setSubmitting,
    setNotice,
    markExpanded,
    clearDraft,
    rerender,
  };
}
