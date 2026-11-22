"""Feishu cards (JSON 2.0) as pure functions: structured data in, card dict out.

Rules:

- Schema 2.0 (``"schema": "2.0"``, elements under ``body``): the structure the current docs build
  on. 2.0 rejects unknown properties, so only documented ones are used: ``div`` + ``plain_text``,
  ``markdown`` (only for our own fixed labels), ``hr``, ``column_set`` / ``column`` and ``button``
  with ``behaviors`` (``callback`` / ``open_url``). ``config.update_multi`` is true, as 2.0 and
  card updates require.
- Anything that comes from a session (titles, summaries, commands, paths, option labels) goes
  into ``plain_text``, so it can never become an @mention, a link or markup.
- A callback button's ``value`` holds only opaque identifiers: ``{"tt": 1, "k": kind, "id": ref,
  "c": choice}`` where ``kind`` is ``q`` (question) or ``a`` (approval). The board resolves what
  that means from its own state (:func:`parse_action`).
- Each card stays far below the 30 KB message limit: every text is cut to a fixed length.
"""

import re
import time

VALUE_TAG = 'tt'
VALUE_VERSION = 1
KIND_CODES = {'question': 'q', 'approval': 'a'}
KIND_NAMES = {v: k for k, v in KIND_CODES.items()}

DECISIONS = ('allow_once', 'allow_session', 'deny', 'deny_with_message', 'deny_and_stop')
# deny_with_message needs free text; the card leaves it to the board (design doc, "卡片内审批").
CARD_DECISIONS = ('allow_once', 'allow_session', 'deny', 'deny_and_stop')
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
MAX_FILES = 8
_ID = re.compile(r'^[A-Za-z0-9_.:\-]{1,64}$')
_ANSI_OSC = re.compile(r'\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)')
_ANSI_CSI = re.compile(r'\x1b\[[0-?]*[ -/]*[@-~]')
_BIDI = re.compile(r'[\u200e\u200f\u061c\u202a-\u202e\u2066-\u2069]')
_CONTROL = re.compile(r'[\x00-\x08\x0b-\x1f\x7f-\x9f]')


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
    return _plain(' · '.join(p for p in parts if p), 200, color='grey', size='notation')


def _header(title, template, subtitle=None):
    header = {'title': {'tag': 'plain_text', 'content': clip(title, 120) or '塔台'}, 'template': template}
    if subtitle:
        header['subtitle'] = {'tag': 'plain_text', 'content': clip(subtitle, 120)}
    return header


def _card(header, elements, summary):
    return {'schema': '2.0',
            'config': {'update_multi': True, 'summary': {'content': clip(summary, 60)}},
            'header': header,
            'body': {'elements': elements}}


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

    ``data``: ``title``, ``host`` (or ``endpoint``), ``project``, ``summary``, ``url``, optional
    ``failed`` (bool), ``duration`` and ``note`` (short texts). ``superseded`` renders the folded
    form shown once a newer card for the same session exists.
    """
    host, project = host_name(data), clip(data.get('project'), 60)
    title = clip(data.get('title'), 100) or '会话'
    failed = bool(data.get('failed'))
    if superseded:
        return _card(_header(title, 'grey', ' · '.join(p for p in (host, project) if p)),
                     [_plain('这个会话已有新结果，见下方最新卡片。', 100, color='grey')] +
                     ([_buttons(_open_button(data.get('url')))] if _safe_url(data.get('url')) else []),
                     '已有新结果：' + title)
    elements = [_meta(host, project, '出错' if failed else '已完成', clip(data.get('duration'), 30))]
    summary = clip(data.get('summary'), 800)
    if summary:
        elements += [{'tag': 'hr'}, _label('结果摘要'), _plain(summary, 800)]
    if data.get('note'):
        elements.append(_meta(clip(data.get('note'), 100)))
    buttons = _open_button(data.get('url'), primary=True)
    if buttons:
        elements.append(_buttons(buttons))
    return _card(_header(title, 'red' if failed else 'green', '%s%s' % (host, ' · ' + project if project else '')),
                 elements, ('出错：' if failed else '已完成：') + title)


# -- question ----------------------------------------------------------------------------------

def question_card(data):
    """The session waits for an answer.

    ``data``: ``request_id``, ``question``, ``options`` (``[{"id", "label"}]``, at most six shown),
    ``title``, ``host`` / ``endpoint``, ``project``, ``url``. Handled form: ``state`` other than
    ``pending`` (``answered`` / ``cancelled`` / ``expired``) with ``answer`` (the chosen label) and
    ``answered_via``.
    """
    request_id = data.get('request_id')
    host, project = host_name(data), clip(data.get('project'), 60)
    title = clip(data.get('title'), 100) or '会话'
    state = data.get('state') or 'pending'
    elements = [_meta(host, project), {'tag': 'hr'}, _label('需要你回答'), _plain(data.get('question'), 800)]
    if state != 'pending':
        if state == 'answered':
            done = '已回答：「%s」' % clip(data.get('answer'), 60)
            via = VIA_LABELS.get(data.get('answered_via'))
            done += '（来自%s）' % via if via else ''
        else:
            done = {'cancelled': '问题已取消', 'expired': '已过期，没有回答'}.get(state, '已处理')
        elements += [{'tag': 'hr'}, _plain(done, 120, color='grey')]
        buttons = _open_button(data.get('url'))
        if buttons:
            elements.append(_buttons(buttons))
        return _card(_header(title, 'grey', '已处理'), elements, '已处理：' + title)
    options = [o for o in (data.get('options') or []) if isinstance(o, dict)][:MAX_OPTIONS]
    buttons = [_button(o.get('label') or o.get('id'), 'primary' if i == 0 else 'default',
                       value=action_value('question', request_id, str(o.get('id'))))
               for i, o in enumerate(options)]
    buttons += _open_button(data.get('url'))
    if buttons:
        elements.append(_buttons(buttons))
    return _card(_header(title, 'orange', '等你回答' + (' · ' + host if host else '')), elements,
                 '等你回答：' + title)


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


def approval_card(ticket, url=None, host=None):
    """An approval ticket (approval-feasibility.md 6.2): title, summary, command / file gist,
    and one button per decision in ``ticket["options"]`` that a card can carry. Tickets whose
    ``state`` is not ``pending`` render their handled form (no buttons)."""
    ticket = dict(ticket or {})
    if host:
        ticket['host'] = host
    host_text = host_name(ticket)
    kind = KIND_LABELS.get(ticket.get('kind'), '其他操作')
    title = clip(ticket.get('title'), 120) or kind
    state = ticket.get('state') or 'pending'
    elements = [_meta(host_text, kind, clip(ticket.get('tool'), 40))]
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
        return _card(_header('审批 · ' + title, template, done), elements, done + '：' + title)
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
    return _card(_header('审批 · ' + title, 'orange', '等你审批' + (' · ' + host_text if host_text else '')),
                 elements, '等你审批：' + title)


def text_card(text, title='塔台'):
    return _card(_header(title, 'blue'), [_plain(text, 2000)], text)
