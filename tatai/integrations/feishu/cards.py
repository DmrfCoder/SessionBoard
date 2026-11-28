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

import re
import time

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
_ID = re.compile(r'^[A-Za-z0-9_.:\-]{1,64}$')
_ANSI_OSC = re.compile(r'\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)')
_ANSI_CSI = re.compile(r'\x1b\[[0-?]*[ -/]*[@-~]')
_BIDI = re.compile(r'[\u200e\u200f\u061c\u202a-\u202e\u2066-\u2069]')
_CONTROL = re.compile(r'[\x00-\x08\x0b-\x1f\x7f-\x9f]')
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
            'body': {'elements': clean_elements}}


def _safe_url(url):
    url = str(url or '').strip()
    return url if re.match(r'^https?://[^\s<>"]+$', url) and len(url) <= 2000 else ''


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
    summary = clip(data.get('summary'), 800)
    if summary:
        elements += [{'tag': 'hr'}, _plain(summary, 800)]
    buttons = _open_button(data.get('url'), primary=True)
    if buttons:
        elements.append(_buttons(buttons))
    return _card(_header(card_title, 'red' if failed else 'green'),
                 elements, ('出错：' if failed else '已完成：') + short_title)


# -- question (single-select 1-tap, multi-select & multi-question interactive confirm) ---------

def _render_option_guide(options):
    """Compact muted option descriptions when options provide descriptions."""
    lines = []
    for o in options:
        desc = clip(o.get('description'), 90)
        if desc:
            label = clip(o.get('label') or o.get('id'), 40)
            lines.append(f'• {label}：{desc}')
    if not lines:
        return None
    return _plain('\n'.join(lines), 600, color='grey', size='notation')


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

    if multi_mode:
        qs = [q for q in (data.get('questions') or []) if isinstance(q, dict)][:MAX_QUESTIONS]
        selected_map = data.get('selected') if isinstance(data.get('selected'), dict) else {}
        elements = [_meta('等待决策 · 选完后点击下方「确认提交」')]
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
            elements.append(_plain(q_heading, 360))

            raw_opts = [o for o in (q.get('options') or []) if isinstance(o, dict)]
            concrete = [o for o in raw_opts if not (o.get('is_other') or o.get('isOther'))][:MAX_OPTIONS]
            if len(concrete) < len(raw_opts):
                has_any_other = True
            guide = _render_option_guide(concrete)
            if guide is not None:
                elements.append(guide)

            sel_raw = selected_map.get(str(qi))
            sel_ids = set(str(x) for x in sel_raw) if isinstance(sel_raw, (list, tuple, set)) else ({str(sel_raw)} if sel_raw not in (None, '') else set())
            if concrete:
                has_any_interactive_q = True
                if not sel_ids:
                    all_answered = False
                q_buttons = []
                for opt in concrete:
                    oid = str(opt.get('id'))
                    label = clip(opt.get('label') or oid, 36)
                    chosen = oid in sel_ids
                    btn_text = ('✓ ' + label) if chosen else label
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
    elements = [_meta('等待决策'), {'tag': 'hr'}, _plain(data.get('question'), 800)]
    raw_opts = [o for o in (data.get('options') or []) if isinstance(o, dict)]
    concrete = [o for o in raw_opts if not (o.get('is_other') or o.get('isOther'))][:MAX_OPTIONS]
    guide = _render_option_guide(concrete)
    if guide is not None:
        elements.append(guide)
    if data.get('has_other') or len(concrete) < len(raw_opts):
        elements.append(_meta('如需填写自定义回答，请点击「打开会话」'))
    buttons = [_button(o.get('label') or o.get('id'), 'primary' if i == 0 else 'default',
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

    status_text = '阶段检查点待确认' if mode == 'checkpoint' else '需求复述待确认'
    elements = [_meta(status_text)]
    if summary:
        elements += [{'tag': 'hr'}, _plain(summary, 900)]
    if mode == 'checkpoint':
        buttons = [
            _button('确认继续执行', 'primary_filled', value=action_value('confirmation', request_id, 'resume_checkpoint')),
        ]
    else:
        buttons = [
            _button('确认执行', 'primary_filled', value=action_value('confirmation', request_id, 'confirm')),
            _button('取消本次需求', 'danger', value=action_value('confirmation', request_id, 'cancel')),
        ]
    buttons += _open_button(data.get('url'))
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
        elements += [_label('命令'), _plain(command, 600)]
        if detail.get('cwd'):
            elements.append(_meta('目录 ' + clip(detail.get('cwd'), 160)))
    files = [f for f in (detail.get('files') or []) if isinstance(f, dict) and f.get('path')]
    if files:
        lines = ['%s  %s' % (CHANGE_LABELS.get(f.get('change'), '改动'), clip(f.get('path'), 160))
                 for f in files[:MAX_FILES]]
        if len(files) > MAX_FILES:
            lines.append('另有 %d 个文件，见看板' % (len(files) - MAX_FILES))
        elements += [_label('文件改动（%d 个）' % len(files)), _plain('\n'.join(lines), 1600)]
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
