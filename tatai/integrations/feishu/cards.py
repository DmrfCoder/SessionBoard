"""Feishu cards (JSON 2.0) as pure functions: structured data in, card dict out.

Rules:

- Schema 2.0 (``"schema": "2.0"``, elements under ``body``): only documented properties and tags
  (``div`` + ``plain_text``, ``markdown`` for fixed labels only, ``hr``, ``column_set`` /
  ``column``, and ``button`` with ``behaviors``). ``config.update_multi`` is true.
- Card headers stay crisp and decluttered (no redundant subtitle or duplicated host/project row):
  ``[设备标识（多设备时）] - 项目名称 - 会话名称 - 模型``.
- Anything that comes from a session (titles, summaries, commands, paths, option labels, model
  names, device names) goes into ``plain_text``, so it can never become an @mention, link or
  markup.
- Callback button ``value`` holds only opaque identifiers: ``{"tt": 1, "k": kind, "id": ref,
  "c": choice}`` where ``kind`` is ``q`` (question), ``a`` (approval), or ``c`` (confirmation).
- Each card stays far below the 30 KB message limit: every text is clipped to a fixed length.
"""

from datetime import datetime
from math import inf
import re
import time
from urllib.parse import urlsplit

from tatai.core import schedule_cron

VALUE_TAG = 'tt'
VALUE_VERSION = 1
KIND_CODES = {'question': 'q', 'approval': 'a', 'confirmation': 'c'}
KIND_NAMES = {v: k for k, v in KIND_CODES.items()}

DECISIONS = ('allow_once', 'allow_session', 'deny', 'deny_with_message', 'deny_and_stop')
# deny_with_message needs free text; the card leaves it to the board (design doc, "卡片内审批").
CARD_DECISIONS = ('allow_once', 'allow_session', 'deny', 'deny_and_stop')
CONFIRMATION_CHOICES = ('confirm', 'cancel', 'resume_checkpoint')
DECISION_LABELS = {'allow_once': '批准', 'allow_session': '本会话都允许', 'deny': '拒绝',
                   'deny_with_message': '拒绝并说明', 'deny_and_stop': '拒绝并停止本轮'}
DECISION_BUTTON_TYPES = {'allow_once': 'primary_filled', 'allow_session': 'default', 'deny': 'danger',
                         'deny_and_stop': 'danger'}
DECISION_DONE = {'allow_once': '已批准（仅这一次）', 'allow_session': '已批准（本会话内不再询问）',
                 'deny': '已拒绝', 'deny_with_message': '已拒绝并附说明', 'deny_and_stop': '已拒绝并停止本轮'}
STATE_DONE = {'approved': '已批准', 'denied': '已拒绝', 'cancelled': '已取消',
              'expired': '已过期，按拒绝处理', 'superseded': '宿主已撤回这个请求'}
KIND_LABELS = {'command': '执行命令', 'file_change': '修改文件', 'network': '访问网络',
               'permission_grant': '申请权限', 'mcp': '调用 MCP 工具', 'plan': '执行计划',
               'question': '回答问题', 'other': '其他操作'}
CHANGE_LABELS = {'add': '新增', 'update': '修改', 'delete': '删除'}
VIA_LABELS = {'local': '本机看板', 'remote': '远程设备', 'feishu': '飞书'}
HOST_PREFIXES = (('claude', 'Claude'), ('codex', 'Codex'), ('antigravity', 'Antigravity'),
                 ('agy', 'Antigravity'), ('trae', 'TRAE'))

MAX_OPTIONS = 6
MAX_QUESTIONS = 5
MAX_FILES = 8
MAX_RICH_SUMMARY = 1800
MAX_CODE_BLOCK_LINES = 6
MAX_CODE_BLOCK_CHARS = 260
_ID = re.compile(r'^[A-Za-z0-9_.:\-]{1,64}$')
_ANSI_OSC = re.compile(r'\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)')
_ANSI_CSI = re.compile(r'\x1b\[[0-?]*[ -/]*[@-~]')
_BIDI = re.compile(r'[\u200e\u200f\u061c\u202a-\u202e\u2066-\u2069]')
_CONTROL = re.compile(r'[\x00-\x08\x0b-\x1f\x7f-\x9f]')
_CONTROL_KEEP_NL = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]')
_HR_LINE_RE = re.compile(r'^\s*(?:-{3,}|\*{3,}|_{3,})\s*$')
_HEADING_RE = re.compile(r'^\s{0,3}(#{1,6})\s+(.+?)\s*#*\s*$')
_QUOTE_RE = re.compile(r'^\s*>\s?(.*)$')
_UL_RE = re.compile(r'^(\s*)[-*+•]\s+(.*)$')
_OL_RE = re.compile(r'^(\s*)(\d+)[.)]\s+(.*)$')
_FENCE_RE = re.compile(r'^(\s*)```([A-Za-z0-9_+#.\-]{0,24})\s*$')
_TABLE_SEP_RE = re.compile(r'^\s*\|?(?:\s*:?-{2,}:?\s*\|)+\s*:?-{2,}:?\s*\|?\s*$')
_MD_IMAGE_RE = re.compile(r'!\[([^\]]*)\]\(([^)\n]+)\)')
_MD_LINK_RE = re.compile(r'\[([^\]\n]+)\]\(([^)\n]+)\)')
_INVALID_MODEL = re.compile(r'^(?:synthetic|unknown|none|null|undefined|n/a|default)$', re.I)
_CLAUDE_MODEL_RE = re.compile(r'^claude-([a-z]+)-(\d+)(?:-(\d+))?(?:-.*)?$', re.I)
_GEMINI_MODEL_RE = re.compile(r'^gemini-(\d+(?:\.\d+)?)(?:-([a-z0-9-]+))?$', re.I)
_GPT_MODEL_RE = re.compile(r'^gpt-(.+)$', re.I)
_EFFORT_SUFFIXES = frozenset({'low', 'medium', 'high', 'xhigh', 'max'})
_CLAUDE_ALIASES = {'opus': 'Claude Opus', 'sonnet': 'Claude Sonnet', 'haiku': 'Claude Haiku', 'fable': 'Claude Fable'}


# -- small pieces ------------------------------------------------------------------------------

def clip(text, limit):
    raw = str(text or '')
    raw = _ANSI_OSC.sub('', raw)
    raw = _ANSI_CSI.sub('', raw)
    raw = _BIDI.sub('', raw)
    text = _CONTROL.sub('', raw).strip()
    return text if len(text) <= limit else text[:limit - 1].rstrip() + '…'


def _plain(text, limit=600, color=None, size=None):
    node = {'tag': 'plain_text', 'content': clip(text, limit)}
    if color:
        node['text_color'] = color
    if size:
        node['text_size'] = size
    return {'tag': 'div', 'text': node}


def _label(text):
    """Our own fixed wording (never session data) as bold markdown."""
    return {'tag': 'markdown', 'content': '**%s**' % text}


def _meta(*parts):
    joined = ' · '.join(p for p in parts if p)
    return _plain(joined, 200, color='grey', size='notation') if joined else None


def _header(title, template, subtitle=None):
    header = {'title': {'tag': 'plain_text', 'content': clip(title, 120) or '塔台'}, 'template': template}
    if subtitle:
        header['subtitle'] = {'tag': 'plain_text', 'content': clip(subtitle, 120)}
    return header


def _card(header, elements, summary):
    clean_elements = [e for e in elements if e is not None]
    return {'schema': '2.0',
            'config': {'update_multi': True, 'summary': {'content': clip(summary, 60)}},
            'header': header,
            'body': {'vertical_spacing': '10px', 'elements': clean_elements}}


def _safe_url(url):
    url = str(url or '').strip()
    return url if re.match(r'^https?://[^\s<>"]+$', url) and len(url) <= 2000 else ''


def _clean_multiline(text):
    raw = str(text or '')
    raw = _ANSI_OSC.sub('', raw)
    raw = _ANSI_CSI.sub('', raw)
    raw = _BIDI.sub('', raw)
    raw = raw.replace('\r\n', '\n').replace('\r', '\n').replace('\t', '  ')
    return _CONTROL_KEEP_NL.sub('', raw).strip()


def _escape_md_angles(text):
    """Neutralize raw HTML / Feishu tags (<at id=all>, <font>, etc.) inside markdown content."""
    return str(text or '').replace('<', '&#60;').replace('>', '&#62;')


def _sanitize_inline_md(text):
    """Sanitize a single line of Markdown while preserving bold, inline code, and safe http(s) links."""
    s = _MD_IMAGE_RE.sub(lambda m: m.group(1).strip() or '（图片）', text)

    def _replace_link(match):
        label = _escape_md_angles(match.group(1).strip())
        href = _safe_url(match.group(2).strip())
        if href and label:
            return f'[{label}]({href})'
        return label

    # Protect safe markdown links before escaping angle brackets on the rest of the line.
    tokens = []

    def _stash_link(match):
        rendered = _replace_link(match)
        idx = len(tokens)
        tokens.append(rendered)
        return f'\x00L{idx}\x00'

    s = _MD_LINK_RE.sub(_stash_link, s)
    s = _escape_md_angles(s)
    for idx, rendered in enumerate(tokens):
        s = s.replace(f'\x00L{idx}\x00', rendered)
    return s


def _split_table_row(line):
    stripped = line.strip()
    if stripped.startswith('|'):
        stripped = stripped[1:]
    if stripped.endswith('|'):
        stripped = stripped[:-1]
    return [cell.strip() for cell in stripped.split('|')]


def _convert_pipe_tables(lines):
    """Convert GFM pipe tables into crisp mobile-friendly bullets."""
    out = []
    i = 0
    n = len(lines)
    while i < n:
        if (
            i + 1 < n
            and '|' in lines[i]
            and _TABLE_SEP_RE.match(lines[i + 1])
        ):
            headers = _split_table_row(lines[i])
            i += 2
            rows = []
            while i < n and '|' in lines[i] and lines[i].strip():
                rows.append(_split_table_row(lines[i]))
                i += 1
            if out and out[-1].strip():
                out.append('')
            for row in rows:
                cells = [c for c in row]
                if not any(cells):
                    continue
                first = cells[0].strip('* ')
                rest = []
                for col_idx in range(1, len(cells)):
                    val = cells[col_idx]
                    if not val:
                        continue
                    if len(cells) > 2 and col_idx < len(headers) and headers[col_idx]:
                        rest.append(f'{headers[col_idx]}：{val}')
                    else:
                        rest.append(val)
                if first and rest:
                    out.append(f'- **{first}**：' + ' · '.join(rest))
                elif first:
                    out.append(f'- {first}')
                elif rest:
                    out.append('- ' + ' · '.join(rest))
            out.append('')
            continue
        out.append(lines[i])
        i += 1
    return out


def _balance_inline_md(text):
    """Ensure a truncated markdown snippet never leaves unclosed ** or ` markers."""
    s = text.rstrip()
    if s.count('```') % 2 == 1:
        cut = s.rfind('```')
        s = s[:cut].rstrip()
    if s.count('**') % 2 == 1:
        cut = s.rfind('**')
        s = s[:cut] + s[cut + 2:]
    # Strip trailing orphan single backtick outside code fences.
    non_fence = s.replace('```', '')
    if non_fence.count('`') % 2 == 1:
        cut = s.rfind('`')
        s = s[:cut] + s[cut + 1:]
    return s.rstrip()


def _truncate_md_chunk(text, budget):
    """Cut a markdown block cleanly at a paragraph, line, or sentence boundary within budget."""
    if len(text) <= budget:
        return text, False
    if budget < 24:
        return '', True
    window = text[:budget]
    min_keep = max(20, int(budget * 0.45))
    for sep in ('\n\n', '\n', '。', '！', '？', '. ', '；', '; '):
        pos = window.rfind(sep)
        if pos >= min_keep:
            keep_sep = sep if sep in ('。', '！', '？', '；') else ''
            cut = _balance_inline_md(window[:pos] + keep_sep)
            if cut:
                return cut, True
    cut = _balance_inline_md(window)
    return (cut + '…') if cut else '', True


def markdown_elements(raw_text, limit=MAX_RICH_SUMMARY, *, more_hint=True):
    """Turn model/session Markdown into clean, safe Feishu Card JSON 2.0 elements.

    Preserves headings (normalized to H4/H5 so they never overpower the card title), bold emphasis,
    hanging-indent lists, blockquotes, concise code blocks, safe http(s) links, and native ``hr``
    section dividers while neutralizing all raw HTML / ``<at>`` tags and unsafe URLs.
    """
    cleaned = _clean_multiline(raw_text)
    if not cleaned:
        return []

    raw_lines = cleaned.split('\n')
    # First pass: split out fenced code blocks so tables/headings inside code stay untouched.
    blocks = []  # list of ('text', [lines]) or ('code', lang, [lines])
    text_buf = []
    in_code = False
    code_lang = ''
    code_lines = []
    for line in raw_lines:
        fm = _FENCE_RE.match(line)
        if fm:
            if not in_code:
                if text_buf:
                    blocks.append(('text', text_buf))
                    text_buf = []
                in_code = True
                code_lang = fm.group(2) or ''
                code_lines = []
            else:
                blocks.append(('code', code_lang, code_lines))
                in_code = False
                code_lang = ''
                code_lines = []
            continue
        if in_code:
            code_lines.append(line)
        else:
            text_buf.append(line)
    if in_code:
        blocks.append(('code', code_lang, code_lines))
    elif text_buf:
        blocks.append(('text', text_buf))

    # Second pass: build normalized markdown sections split on standalone horizontal rules.
    sections = []
    cur = []

    def _flush_section():
        nonlocal cur
        while cur and not cur[0].strip():
            cur.pop(0)
        while cur and not cur[-1].strip():
            cur.pop()
        if cur:
            text = re.sub(r'\n{3,}', '\n\n', '\n'.join(cur)).strip()
            if text:
                sections.append(text)
        cur = []

    def _ensure_blank():
        if cur and cur[-1].strip():
            cur.append('')

    for blk in blocks:
        if blk[0] == 'code':
            _, lang, clines = blk
            non_empty = [l for l in clines if l.strip()]
            joined = '\n'.join(clines).strip('\n')
            _ensure_blank()
            if len(non_empty) <= MAX_CODE_BLOCK_LINES and len(joined) <= MAX_CODE_BLOCK_CHARS and joined:
                safe_code = _escape_md_angles(joined).replace('```', 'ʼʼʼ')
                cur.append(f'```{lang}\n{safe_code}\n```')
            else:
                cur.append('> （代码片段较长已省略，完整内容见「打开会话」）')
            cur.append('')
            continue

        lines = _convert_pipe_tables(blk[1])
        prev_kind = 'blank'
        for line in lines:
            if _HR_LINE_RE.match(line):
                _flush_section()
                prev_kind = 'blank'
                continue
            if not line.strip():
                if cur and cur[-1].strip():
                    cur.append('')
                prev_kind = 'blank'
                continue

            hm = _HEADING_RE.match(line)
            if hm:
                hashes, title_body = hm.group(1), hm.group(2).strip()
                if title_body.startswith('**') and title_body.endswith('**') and len(title_body) > 4:
                    title_body = title_body[2:-2].strip()
                safe_title = _sanitize_inline_md(title_body)
                level = '####' if len(hashes) <= 3 else '#####'
                _ensure_blank()
                cur.append(f'{level} {safe_title}')
                cur.append('')
                prev_kind = 'heading'
                continue

            qm = _QUOTE_RE.match(line)
            if qm:
                if prev_kind not in ('quote', 'blank'):
                    _ensure_blank()
                cur.append('> ' + _sanitize_inline_md(qm.group(1).strip()))
                prev_kind = 'quote'
                continue

            ulm = _UL_RE.match(line)
            if ulm:
                indent = '    ' if len(ulm.group(1)) >= 2 else ''
                if prev_kind not in ('list', 'blank', 'heading'):
                    _ensure_blank()
                cur.append(f'{indent}- ' + _sanitize_inline_md(ulm.group(2).strip()))
                prev_kind = 'list'
                continue

            olm = _OL_RE.match(line)
            if olm:
                indent = '    ' if len(olm.group(1)) >= 2 else ''
                if prev_kind not in ('list', 'blank', 'heading'):
                    _ensure_blank()
                cur.append(f'{indent}{olm.group(2)}. ' + _sanitize_inline_md(olm.group(3).strip()))
                prev_kind = 'list'
                continue

            if prev_kind in ('list', 'quote'):
                _ensure_blank()
            cur.append(_sanitize_inline_md(line.strip()))
            prev_kind = 'para'

    _flush_section()
    if not sections:
        return []

    # Third pass: enforce total character budget cleanly across sections without mid-sentence chops.
    elements = []
    remaining = max(80, int(limit))
    truncated = False
    for idx, sec in enumerate(sections):
        if remaining < 32:
            truncated = True
            break
        if len(sec) <= remaining:
            if elements:
                elements.append({'tag': 'hr'})
            elements.append({'tag': 'markdown', 'content': sec})
            remaining -= len(sec) + 2
        else:
            cut, did_cut = _truncate_md_chunk(sec, remaining)
            if cut:
                if elements:
                    elements.append({'tag': 'hr'})
                elements.append({'tag': 'markdown', 'content': cut})
            truncated = truncated or did_cut or (idx < len(sections) - 1)
            break

    if truncated and more_hint:
        elements.append(_plain('内容较长，点击下方「打开会话」查看完整回复', 100, color='grey', size='notation'))
    return elements


def _inline_md_element(raw_text, limit=800, *, bold=False):
    text = clip(raw_text, limit)
    if not text:
        return None
    safe = _sanitize_inline_md(text)
    if bold:
        safe = f'**{safe}**'
    return {'tag': 'markdown', 'content': safe}


def _button(text, button_type, value=None, url=None, confirm=None):
    behaviors = []
    if url:
        behaviors.append({'type': 'open_url', 'default_url': url})
    if value is not None:
        behaviors.append({'type': 'callback', 'value': value})
    button = {'tag': 'button', 'type': button_type, 'text': {'tag': 'plain_text', 'content': clip(text, 40)},
              'behaviors': behaviors}
    if confirm:
        button['confirm'] = {'title': {'tag': 'plain_text', 'content': confirm[0]},
                             'text': {'tag': 'plain_text', 'content': confirm[1]}}
    return button


def _buttons(buttons):
    """A wrapping row of buttons (2.0 has no "action" block)."""
    return {'tag': 'column_set', 'flex_mode': 'flow', 'horizontal_spacing': 'small',
            'columns': [{'tag': 'column', 'width': 'auto', 'elements': [b]} for b in buttons]}


def _open_button(url, primary=False):
    url = _safe_url(url)
    return [_button('打开会话', 'primary' if primary else 'default', url=url)] if url else []


def host_name(data):
    if data.get('host'):
        return clip(data['host'], 40)
    endpoint = str(data.get('endpoint') or '')
    for prefix, name in HOST_PREFIXES:
        if endpoint.startswith(prefix):
            return name
    return ''


def format_model_name(model, provider=None):
    """Human-friendly concise model name for card headers (never raw synthetic placeholders)."""
    raw = clip(model, 64)
    if not raw or '<' in raw or '>' in raw or _INVALID_MODEL.match(raw):
        return ''
    low = raw.lower()
    if low in _CLAUDE_ALIASES:
        return _CLAUDE_ALIASES[low]
    cm = _CLAUDE_MODEL_RE.match(raw)
    if cm:
        fam = cm.group(1).capitalize()
        major, minor = cm.group(2), cm.group(3)
        ver = f'{major}.{minor}' if (minor and len(minor) < 3) else major
        return f'Claude {fam} {ver}'
    gm = _GEMINI_MODEL_RE.match(raw)
    if gm:
        ver = gm.group(1)
        parts = [p for p in (gm.group(2) or '').split('-') if p]
        if len(parts) > 1 and parts[-1].lower() in _EFFORT_SUFFIXES:
            parts.pop()
        fam = ' '.join(p.capitalize() for p in parts)
        return f'Gemini {ver} {fam}'.strip()
    if low == 'auto':
        return 'Auto'
    if low == 'pro':
        return 'Gemini Pro'
    if low == 'flash':
        return 'Gemini Flash'
    gptm = _GPT_MODEL_RE.match(raw)
    if gptm:
        tail = gptm.group(1)
        pieces = tail.split('-')
        if len(pieces) >= 2 and pieces[1].lower() in ('codex', 'mini', 'nano', 'turbo', 'pro'):
            return 'GPT-' + pieces[0] + ' ' + ' '.join(p.capitalize() for p in pieces[1:])
        return 'GPT-' + tail
    return clip(raw, 24)


def clean_session_title(title, project=''):
    """Strip duplicated leading `<project>` prefix from a session title."""
    text = clip(title, 100)
    proj = clip(project, 60)
    if proj and len(text) > len(proj) + 1:
        lt, lp = text.lower(), proj.lower()
        for sep in (' - ', '-', ' · ', '·', ': ', '：', '/', ' '):
            if lt.startswith(lp + sep):
                rest = text[len(proj) + len(sep):].strip()
                if rest:
                    return rest
    return text


def build_card_title(data, *, fallback_title='会话', session_title=None):
    """Build decluttered header title: ``[设备标识] - 项目名称 - 会话名称 - 模型``."""
    device = clip(data.get('device'), 18)
    project = clip(data.get('project'), 22)
    raw_title = session_title if session_title is not None else data.get('title')
    title = clip(clean_session_title(raw_title, project), 42) or fallback_title
    model = clip(format_model_name(data.get('model'), data.get('provider')) or host_name(data), 24)
    parts = [p for p in (device, project, title, model) if p]
    return ' - '.join(parts) if parts else fallback_title


def action_value(kind, ref_id, choice):
    """The opaque callback value of one button."""
    if kind not in KIND_CODES:
        raise ValueError('unknown action kind %r' % (kind,))
    for name, value in (('ref_id', ref_id), ('choice', choice)):
        if not isinstance(value, str) or not _ID.match(value):
            raise ValueError('%s must be a short identifier' % name)
    return {VALUE_TAG: VALUE_VERSION, 'k': KIND_CODES[kind], 'id': ref_id, 'c': choice}


def parse_action(value):
    """(kind, ref_id, choice) from a callback value, or None when it is not one of ours."""
    if not isinstance(value, dict) or value.get(VALUE_TAG) != VALUE_VERSION:
        return None
    kind, ref_id, choice = KIND_NAMES.get(value.get('k')), value.get('id'), value.get('c')
    if kind is None or not all(isinstance(v, str) and _ID.match(v) for v in (ref_id, choice)):
        return None
    if kind == 'approval' and choice not in CARD_DECISIONS:
        return None
    if kind == 'confirmation' and choice not in CONFIRMATION_CHOICES:
        return None
    if set(value) - {VALUE_TAG, 'k', 'id', 'c'}:
        return None
    return kind, ref_id, choice


def _when(timestamp):
    if not isinstance(timestamp, (int, float)) or timestamp <= 0:
        return ''
    return time.strftime('%m-%d %H:%M', time.localtime(timestamp))


# -- completion --------------------------------------------------------------------------------

def completion_card(data, superseded=False):
    """A session finished a turn.

    Header shows strictly ``[设备] - 项目 - 会话 - 模型`` (no redundant subtitle or repeated
    host/project metadata line). ``superseded`` renders the folded form once a newer card exists.
    """
    card_title = build_card_title(data, fallback_title='会话')
    short_title = clip(clean_session_title(data.get('title'), data.get('project')), 40) or '会话'
    failed = bool(data.get('failed'))
    if superseded:
        return _card(_header(card_title, 'grey'),
                     [_plain('这个会话已有新结果，见下方最新卡片。', 100, color='grey')] +
                     ([_buttons(_open_button(data.get('url')))] if _safe_url(data.get('url')) else []),
                     '已有新结果：' + short_title)
    elements = [
        _meta(
            '出错' if failed else '已完成',
            clip(data.get('duration'), 30),
            clip(data.get('tokens'), 24),
            clip(data.get('note'), 60),
        )
    ]
    body_blocks = markdown_elements(data.get('summary'), limit=MAX_RICH_SUMMARY, more_hint=bool(_safe_url(data.get('url'))))
    if body_blocks:
        elements += [{'tag': 'hr'}] + body_blocks
    buttons = _open_button(data.get('url'), primary=True)
    if buttons:
        if body_blocks:
            elements.append({'tag': 'hr'})
        elements.append(_buttons(buttons))
    return _card(_header(card_title, 'red' if failed else 'green'),
                 elements, ('出错：' if failed else '已完成：') + short_title)


def deployment_result_card(data):
    blocked = data['batch_state'] == 'blocked'
    seq = data.get('batch_seq')
    batch = f'第 {seq} 批主干部署' if seq is not None else '主干部署'
    title = batch + ('受阻' if blocked else '成功')
    elements = [_plain(data['callback_explanation'], 100), _plain(data['summary'], 360)]
    url = _safe_url(data.get('url'))
    try:
        parts = urlsplit(url)
        if parts.hostname and parts.username is None and parts.password is None:
            elements.append(_buttons(_open_button(url, primary=True)))
    except ValueError:
        pass
    return _card(_header(title, 'red' if blocked else 'green', clean_session_title(data.get('title'))),
                 elements, title)


# -- question (single-select 1-tap, multi-select & multi-question interactive confirm) ---------

_RECOMMENDED_PREFIX_RE = re.compile(r'^(?:\(\s*Recommended\s*\)|\[\s*Recommended\s*\]|（\s*推荐\s*）|\(\s*推荐\s*\))\s*', re.I)
_LONG_OPTION_THRESHOLD = 16


def _split_recommended_label(raw_label):
    text = clip(raw_label, 360)
    m = _RECOMMENDED_PREFIX_RE.match(text)
    if m:
        rest = text[m.end():].strip()
        return (rest or text), True
    return text, False


def _render_option_guide(options):
    """Render full option text in Markdown whenever any option is long or has a description.

    Returns ``(markdown_element_or_None, use_numbered_buttons)``.
    When any option label exceeds ``_LONG_OPTION_THRESHOLD`` characters (which would truncate on
    mobile Feishu buttons), every option is printed in full as a numbered list so the user can
    read 100% of every choice before tapping the corresponding numbered button below.
    """
    needs_numbered = any(len(clip(o.get('label') or o.get('id'), 360)) > _LONG_OPTION_THRESHOLD for o in options)
    lines = []
    if needs_numbered:
        for idx, o in enumerate(options):
            clean_label, is_rec = _split_recommended_label(o.get('label') or o.get('id'))
            rec_tag = '（推荐）' if is_rec else ''
            desc = clip(o.get('description'), 180)
            entry = f'{idx + 1}. **{rec_tag}{_escape_md_angles(clean_label)}**'
            if desc:
                entry += f'\n    {_escape_md_angles(desc)}'
            lines.append(entry)
    else:
        for o in options:
            desc = clip(o.get('description'), 120)
            if desc:
                label = clip(o.get('label') or o.get('id'), 40)
                lines.append(f'- **{_escape_md_angles(label)}**：{_escape_md_angles(desc)}')
    if not lines:
        return None, needs_numbered
    return {'tag': 'markdown', 'content': '\n'.join(lines)[:1800]}, needs_numbered


def _option_button_text(opt, index, numbered, *, selected=False, multi_mode=False):
    raw = opt.get('label') or opt.get('id')
    if numbered:
        _, is_rec = _split_recommended_label(raw)
        prefix = '选项' if multi_mode else '选择'
        base = f'{prefix} {index + 1}（推荐）' if is_rec else f'{prefix} {index + 1}'
    else:
        base = clip(raw, 36)
    return ('✓ ' + base) if selected else base


def _question_context_blocks(data):
    raw_ctx = _clean_multiline(data.get('context') or data.get('summary') or '')
    if not raw_ctx:
        return []
    single_q = _clean_multiline(data.get('question') or '')
    if single_q and raw_ctx == single_q:
        return []
    return markdown_elements(raw_ctx, limit=1600, more_hint=bool(_safe_url(data.get('url'))))


def _is_interactive_multi(data):
    qs = data.get('questions')
    if not isinstance(qs, list) or not qs:
        return False
    return len(qs) > 1 or bool(qs[0].get('multi'))


def question_card(data):
    """The session waits for a structured model decision / question answer.

    Supports BOTH:
    - Single-question single-select: direct 1-tap option buttons (``c=<option_id>``).
    - Multi-select or multi-question: per-question toggle/select buttons (``c=q<qi>_o<oi>``) with
      live checkmark highlight + ``确认提交`` button (``c=submit``).
    """
    request_id = data.get('request_id')
    card_title = build_card_title(data, fallback_title='会话')
    short_title = clip(clean_session_title(data.get('title'), data.get('project')), 40) or '会话'
    state = data.get('state') or 'pending'
    multi_mode = _is_interactive_multi(data)

    if state != 'pending':
        elements = []
        if multi_mode:
            qs = data.get('questions') or []
            q_lines = ['%d. %s' % (i + 1, clip(q.get('question'), 160)) for i, q in enumerate(qs[:MAX_QUESTIONS])]
            if q_lines:
                elements.append(_plain('\n'.join(q_lines), 600))
        else:
            q_text = clip(data.get('question'), 800)
            if q_text:
                elements.append(_plain(q_text, 800))
        if state == 'answered':
            done = '已回答：「%s」' % clip(data.get('answer'), 200)
            via = VIA_LABELS.get(data.get('answered_via'))
            done += '（来自%s）' % via if via else ''
        else:
            done = {'cancelled': '问题已取消', 'expired': '已过期，没有回答'}.get(state, '已处理')
        elements += [{'tag': 'hr'}, _plain(done, 260, color='grey')]
        buttons = _open_button(data.get('url'))
        if buttons:
            elements.append(_buttons(buttons))
        return _card(_header(card_title, 'grey'), elements, '已处理：' + short_title)

    ctx_blocks = _question_context_blocks(data)

    if multi_mode:
        qs = [q for q in (data.get('questions') or []) if isinstance(q, dict)][:MAX_QUESTIONS]
        selected_map = data.get('selected') if isinstance(data.get('selected'), dict) else {}
        elements = [_meta('等待决策 · 选完后点击下方「确认提交」')]
        if ctx_blocks:
            elements.append({'tag': 'hr'})
            elements.extend(ctx_blocks)
        all_answered = True
        has_any_other = False
        has_any_interactive_q = False

        for qi, q in enumerate(qs):
            is_multi = bool(q.get('multi'))
            raw_q = clip(q.get('question'), 300)
            if is_multi and '可多选' not in raw_q:
                raw_q = raw_q + '（可多选）'
            q_heading = f'{qi + 1}. {raw_q}' if len(qs) > 1 else raw_q
            elements.append({'tag': 'hr'})
            elements.append(_inline_md_element(q_heading, 360, bold=True))

            raw_opts = [o for o in (q.get('options') or []) if isinstance(o, dict)]
            concrete = [o for o in raw_opts if not (o.get('is_other') or o.get('isOther'))][:MAX_OPTIONS]
            if len(concrete) < len(raw_opts):
                has_any_other = True
            guide, numbered = _render_option_guide(concrete)
            if guide is not None:
                elements.append(guide)

            sel_raw = selected_map.get(str(qi))
            sel_ids = set(str(x) for x in sel_raw) if isinstance(sel_raw, (list, tuple, set)) else ({str(sel_raw)} if sel_raw not in (None, '') else set())
            if concrete:
                has_any_interactive_q = True
                if not sel_ids:
                    all_answered = False
                q_buttons = []
                for oi, opt in enumerate(concrete):
                    oid = str(opt.get('id'))
                    chosen = oid in sel_ids
                    btn_text = _option_button_text(opt, oi, numbered, selected=chosen, multi_mode=True)
                    q_buttons.append(_button(
                        btn_text,
                        'primary_filled' if chosen else 'default',
                        value=action_value('question', request_id, f'q{qi}_o{oid}'),
                    ))
                elements.append(_buttons(q_buttons))
            else:
                all_answered = False
                elements.append(_meta('此项需自由输入，请点击下方「打开会话」作答'))

        total_qs = len(data.get('questions') or [])
        if total_qs > MAX_QUESTIONS:
            elements.append(_meta('另有 %d 个问题，请打开看板完成' % (total_qs - MAX_QUESTIONS)))
        elif has_any_other:
            elements.append(_meta('如需填写自定义回答，请点击「打开会话」'))

        action_btns = []
        if has_any_interactive_q and total_qs <= MAX_QUESTIONS:
            action_btns.append(_button(
                '确认提交',
                'primary_filled' if all_answered else 'primary',
                value=action_value('question', request_id, 'submit'),
            ))
        action_btns += _open_button(data.get('url'))
        if action_btns:
            elements.append({'tag': 'hr'})
            elements.append(_buttons(action_btns))
        return _card(_header(card_title, 'orange'), elements, '待决策：' + short_title)

    # Single-question single-select (instant 1-tap selection & confirmation)
    elements = [_meta('等待决策')]
    if ctx_blocks:
        elements.append({'tag': 'hr'})
        elements.extend(ctx_blocks)
    elements.append({'tag': 'hr'})
    elements.append(_label('需要你回答'))
    q_blocks = markdown_elements(data.get('question'), limit=900, more_hint=False)
    if q_blocks:
        elements.extend(q_blocks)
    else:
        elements.append(_plain(data.get('question'), 800))
    raw_opts = [o for o in (data.get('options') or []) if isinstance(o, dict)]
    concrete = [o for o in raw_opts if not (o.get('is_other') or o.get('isOther'))][:MAX_OPTIONS]
    guide, numbered = _render_option_guide(concrete)
    if guide is not None:
        elements.append(guide)
    if data.get('has_other') or len(concrete) < len(raw_opts):
        elements.append(_meta('如需填写自定义回答，请点击「打开会话」'))
    buttons = [_button(_option_button_text(o, i, numbered, multi_mode=False), 'primary' if i == 0 else 'default',
                       value=action_value('question', request_id, str(o.get('id'))))
               for i, o in enumerate(concrete)]
    buttons += _open_button(data.get('url'))
    if buttons:
        elements.append(_buttons(buttons))
    return _card(_header(card_title, 'orange'), elements, '等你回答：' + short_title)


# -- confirmation (requirement restatement gate & team human checkpoint) -----------------------

def confirmation_card(data):
    """Interactive confirmation card for requirement restatement or team checkpoint pause."""
    request_id = data.get('request_id')
    mode = data.get('mode') or 'restatement'
    is_design_confirm = (mode == 'checkpoint' and data.get('checkpoint_kind') == 'design_confirm')
    card_title = build_card_title(data, fallback_title='会话')
    short_title = clip(clean_session_title(data.get('title'), data.get('project')), 40) or '会话'
    state = data.get('state') or 'pending'
    summary = clip(data.get('summary'), 900)

    if state != 'pending':
        via = VIA_LABELS.get(data.get('decided_via'))
        via_tail = ('（来自%s）' % via) if via else ''
        if state == 'confirmed':
            done = ('已确认继续执行' if mode == 'checkpoint' else '已确认并开始执行') + via_tail
            template = 'green'
        elif state == 'cancelled':
            done = '已取消本次需求' + via_tail
            template = 'grey'
        else:
            done = '确认请求已失效或已在别处处理'
            template = 'grey'
        elements = []
        if summary:
            elements.append(_plain(summary, 500))
            elements.append({'tag': 'hr'})
        elements.append(_plain(done, 160, color='grey'))
        buttons = _open_button(data.get('url'))
        if buttons:
            elements.append(_buttons(buttons))
        return _card(_header(card_title, template), elements, done + '：' + short_title)

    status_text = (
        '方案待确认' if is_design_confirm
        else ('阶段检查点待确认' if mode == 'checkpoint' else '需求复述待确认')
    )
    elements = [_meta(status_text)]
    body_blocks = markdown_elements(data.get('summary'), limit=1400, more_hint=bool(_safe_url(data.get('url'))))
    if body_blocks:
        elements += [{'tag': 'hr'}] + body_blocks
    if mode == 'checkpoint':
        buttons = [
            _button(
                '确认方案并开始编码' if is_design_confirm else '确认继续执行',
                'primary_filled',
                value=action_value('confirmation', request_id, 'resume_checkpoint'),
            ),
        ]
    else:
        buttons = [
            _button('确认执行', 'primary_filled', value=action_value('confirmation', request_id, 'confirm')),
            _button('取消本次需求', 'danger', value=action_value('confirmation', request_id, 'cancel')),
        ]
    buttons += _open_button(data.get('url'))
    if body_blocks:
        elements.append({'tag': 'hr'})
    elements.append(_buttons(buttons))
    return _card(_header(card_title, 'blue'), elements, status_text + '：' + short_title)


# -- approval ----------------------------------------------------------------------------------

def _approval_details(ticket):
    detail = ticket.get('detail') if isinstance(ticket.get('detail'), dict) else {}
    elements = []
    command = detail.get('command')
    if isinstance(command, (list, tuple)):
        command = ' '.join(str(c) for c in command)
    if command:
        safe_cmd = _escape_md_angles(clip(command, 600)).replace('```', 'ʼʼʼ')
        elements += [_label('命令'), {'tag': 'markdown', 'content': f'```bash\n{safe_cmd}\n```'}]
        if detail.get('cwd'):
            elements.append(_meta('目录 ' + clip(detail.get('cwd'), 160)))
    files = [f for f in (detail.get('files') or []) if isinstance(f, dict) and f.get('path')]
    if files:
        lines = ['- %s  %s' % (CHANGE_LABELS.get(f.get('change'), '改动'), _escape_md_angles(clip(f.get('path'), 160)))
                 for f in files[:MAX_FILES]]
        if len(files) > MAX_FILES:
            lines.append('- 另有 %d 个文件，见看板' % (len(files) - MAX_FILES))
        elements += [_label('文件改动（%d 个）' % len(files)), {'tag': 'markdown', 'content': '\n'.join(lines)[:1800]}]
    risk = ticket.get('risk') if isinstance(ticket.get('risk'), dict) else {}
    if risk.get('reason'):
        elements += [_label('风险提示'), _plain(risk.get('reason'), 300, color='orange')]
    return elements


def approval_card(ticket, url=None, host=None, *, device=None, project=None, session_title=None, model=None):
    """An approval ticket: decluttered header ``[设备] - 项目 - 会话 - 模型``, command / file gist,
    and one button per decision in ``ticket["options"]`` that a card can carry."""
    ticket = dict(ticket or {})
    if host:
        ticket['host'] = host
    if device:
        ticket['device'] = device
    if project:
        ticket['project'] = project
    if model:
        ticket['model'] = model
    kind = KIND_LABELS.get(ticket.get('kind'), '其他操作')
    action_title = clip(ticket.get('title'), 120) or kind
    card_title = build_card_title(
        ticket,
        fallback_title=action_title,
        session_title=session_title or action_title,
    )
    state = ticket.get('state') or 'pending'
    elements = [_meta('待审批' if state == 'pending' else STATE_DONE.get(state, '已处理'),
                      kind, clip(ticket.get('tool'), 40))]
    if session_title and action_title and action_title != clip(session_title, 120):
        elements.append(_plain(action_title, 160))
    summary = clip(ticket.get('summary'), 600)
    if summary:
        elements.append(_plain(summary, 600))
    details = _approval_details(ticket)
    if details:
        elements += [{'tag': 'hr'}] + details
    if state != 'pending':
        decision = ticket.get('decision')
        done = DECISION_DONE.get(decision) if state in ('approved', 'denied') else None
        done = done or STATE_DONE.get(state, '已处理')
        decided = ticket.get('decided_by') if isinstance(ticket.get('decided_by'), dict) else {}
        via = VIA_LABELS.get(decided.get('via'))
        tail = ' · '.join(p for p in (('来自' + via) if via else '', _when(decided.get('at'))) if p)
        elements += [{'tag': 'hr'}, _plain(done + ('（%s）' % tail if tail else ''), 160, color='grey')]
        buttons = _open_button(url)
        if buttons:
            elements.append(_buttons(buttons))
        template = 'green' if state == 'approved' else 'grey'
        return _card(_header(card_title, template), elements, done + '：' + action_title)
    expires = _when(ticket.get('expires_at'))
    if expires:
        elements.append(_meta('%s 前未处理将按拒绝答复' % expires))
    options = [o for o in CARD_DECISIONS if o in (ticket.get('options') or ())]
    buttons = []
    for option in options:
        confirm = (('本会话都允许', '本会话内同类操作将不再询问。') if option == 'allow_session' else None)
        buttons.append(_button(DECISION_LABELS[option], DECISION_BUTTON_TYPES[option],
                               value=action_value('approval', ticket.get('id'), option), confirm=confirm))
    buttons += _open_button(url)
    if 'deny_with_message' in (ticket.get('options') or ()):
        elements.append(_meta('需要附说明再拒绝时，请到看板处理'))
    if buttons:
        elements.append(_buttons(buttons))
    return _card(_header(card_title, 'orange'), elements, '等你审批：' + action_title)


def text_card(text, title='塔台'):
    return _card(_header(title, 'blue'), [_plain(text, 2000)], text)


def _schedule_time(value, tz_name=None):
    if isinstance(value, (int, float)) and not isinstance(value, bool) and 0 < value < inf:
        try:
            zone = None
            if isinstance(tz_name, str) and tz_name.strip():
                try:
                    zone, _ = schedule_cron.resolve_timezone(tz_name)
                except ValueError:
                    pass
            if zone is None:
                zone = datetime.now().astimezone().tzinfo
            return datetime.fromtimestamp(value, tz=zone).strftime('%Y-%m-%d %H:%M:%S')
        except (ValueError, OSError, OverflowError):
            pass
    return clip(value, 80)


def schedule_card(data):
    """Bounded, plain-text schedule result shared by direct and relay channels."""
    status = str(data.get('status') or '')
    paused = bool(data.get('auto_paused')) or status == 'auto_paused'
    template = ('red' if paused or status == 'failed' else 'orange' if status == 'triggered'
                else 'green' if status == 'succeeded' else 'grey')
    title = ('⚠️ 定时任务已自动暂停' if paused else '🚨 定时任务异常' if status == 'failed'
             else '⏰ 定时任务完成' if status == 'succeeded' else '⏰ 定时任务结果')
    watch = data.get('job_kind') == 'async_watch'
    if watch:
        if data.get('watch_trigger') == 'expired':
            title = '⏰ 异步守望到期兜底' if status == 'succeeded' else '🚨 异步守望到期兜底异常'
            template = 'orange' if status == 'succeeded' else template
        else:
            title = title.replace('定时任务', '异步守望')
    name = clip(data.get('job_name') or data.get('name') or data.get('job_id'), 60)
    elements = []
    if paused:
        elements.append(_plain('连续失败已达阈值，任务已自动暂停，请到看板检查后恢复。', 100))
    mode = {'session_followup': '唤醒会话', 'new_session': '新建会话',
            'script_check': '托管脚本', 'session_watch': '会话守望'}.get(data.get('target_kind'), '未知模式')
    source = {'scheduled': '定时', 'misfire': '休眠补跑',
              'manual': '手动试跑'}.get(data.get('trigger_source'), '定时')
    elements.append(_plain('模式：%s · 来源：%s · 状态：%s' % (mode, source, clip(status, 24)), 140))
    if data.get('scheduled_for') is not None:
        elements.append(_plain('触发时间：' + _schedule_time(data['scheduled_for'], data.get('timezone')), 100))
    details = []
    if data.get('duration_ms') is not None:
        details.append('耗时：%s ms' % clip(str(data['duration_ms']), 24))
    if data.get('exit_code') is not None:
        details.append('退出码：%s' % clip(str(data['exit_code']), 16))
    if details:
        elements.append(_plain(' · '.join(details), 100))
    if watch:
        meta = data.get('watch_meta') or {}
        if meta.get('summary'):
            elements.extend([_label('外部任务摘要'), _plain(meta['summary'], 400)])
        external_ids = meta.get('external_ids') or []
        if external_ids:
            elements.extend([_label('外部任务 ID'), _plain('、'.join(external_ids), 350)])
    for key, label, limit in (('summary', '结果摘要', 600), ('error', '错误原因', 500),
                              ('stdout_tail', '标准输出尾部', 350), ('stderr_tail', '错误输出尾部', 350)):
        if data.get(key):
            elements.extend([_label(label), _plain(data[key], limit)])
    if data.get('next_run_at') is not None:
        elements.append(_plain('下次触发：' + _schedule_time(data['next_run_at'], data.get('timezone')), 100))
    url = _safe_url(data.get('url'))
    if url:
        label = '打开会话' if data.get('session_id') or data.get('target_session_id') else '打开看板'
        elements.append(_buttons([_button(label, 'primary', url=url)]))
    return _card(_header(title + ' · ' + name, template), elements, title + ' · ' + name)
