"""Approval ticket model: vocabulary, the ticket record and the cleaning applied to host text.

A ticket is one pending permission request a host sent for a board turn
(docs/design/approval-feasibility.md 6.2, decisions.md D7). Everything a host
sends that ends up on a card (titles, commands, paths, diffs, reasons) passes
through ``clean_text`` first: ANSI and other control sequences are removed,
bidirectional overrides are dropped, and each field is cut to a fixed length.
"""
import copy
import json
import re
import time
import uuid

# -- vocabulary ------------------------------------------------------------

ENDPOINTS = ('claude_app', 'claude_cli', 'codex_app', 'codex_cli', 'antigravity_app', 'antigravity_cli', 'trae')
ENDPOINT_EXTERNAL = 'external'
CHANNEL_EXTERNAL = 'external'
KIND_EXTERNAL = 'external'
KIND_BUSINESS = 'business_action'
CHANNEL_BUSINESS = 'business_api'
CHANNELS = ('claude_stdio', 'claude_defer', 'codex_app_server', 'agy_acp', 'agy_hook', CHANNEL_BUSINESS, CHANNEL_EXTERNAL)
KINDS = ('command', 'file_change', 'network', 'permission_grant', 'mcp', 'plan', 'question', 'other', KIND_BUSINESS, KIND_EXTERNAL)

ALLOW_ONCE = 'allow_once'
ALLOW_SESSION = 'allow_session'
DENY = 'deny'
DENY_WITH_MESSAGE = 'deny_with_message'
DENY_AND_STOP = 'deny_and_stop'
DECISIONS = (ALLOW_ONCE, ALLOW_SESSION, DENY, DENY_WITH_MESSAGE, DENY_AND_STOP)
ALLOW_DECISIONS = frozenset({ALLOW_ONCE, ALLOW_SESSION})
DENY_DECISIONS = frozenset({DENY, DENY_WITH_MESSAGE, DENY_AND_STOP})

APPROVE = 'approve'
REJECT = 'reject'
BUSINESS_DECISIONS = (APPROVE, REJECT)
BUSINESS_ALLOW_DECISIONS = frozenset({APPROVE})
BUSINESS_DENY_DECISIONS = frozenset({REJECT})
DEFAULT_BUSINESS_OPTIONS = ({'id': APPROVE, 'label': '确认执行'}, {'id': REJECT, 'label': '暂不执行'})
DEFAULT_BUSINESS_EXPIRES_SEC = 86400
MIN_BUSINESS_EXPIRES_SEC = 1
MAX_BUSINESS_EXPIRES_SEC = 7 * 24 * 3600
MAX_BUSINESS_METADATA_BYTES = 8192
MAX_OPTION_LABEL_CHARS = 80
REQUIRED_BUSINESS_METADATA_KEYS = ('draft_id', 'action_code', 'revision', 'payload_sha256')

PENDING = 'pending'
APPROVED = 'approved'
DENIED = 'denied'
EXPIRED = 'expired'
CANCELLED = 'cancelled'
SUPERSEDED = 'superseded'
DECIDED = 'decided'
STATES = (DECIDED, PENDING, APPROVED, DENIED, EXPIRED, CANCELLED, SUPERSEDED)
FINAL_STATES = frozenset(STATES) - {PENDING}

VIA_LOCAL = 'local'
VIA_REMOTE = 'remote'
VIA_FEISHU = 'feishu'
VIA_SYSTEM = 'system'  # expiry and other decisions the board takes by itself
VIAS = (VIA_LOCAL, VIA_REMOTE, VIA_FEISHU, VIA_SYSTEM)

# User-visible reasons (Chinese, they are shown on the cards).
REASON_EXPIRED = '用户未在时限内处理'
REASON_RESTART = '看板重启，请重新发起'
REASON_WITHDRAWN = '宿主已撤回这次请求'
REASON_TURN_ENDED = '这一轮已结束，请求随之失效'
REASON_STOPPED = '用户在看板上停止了这一轮'
DEFAULT_DENY_MESSAGE = '用户在看板上拒绝了这次操作'

# -- cleaning --------------------------------------------------------------

LIMITS = {
    'id': 128,
    'title': 300,
    'summary': 1000,
    'tool': 120,
    'command': 4000,
    'cwd': 1000,
    'path': 1000,
    'diff': 20000,
    'raw': 20000,
    'reason': 1000,
    'reason_type': 120,
    'flag': 120,
    'message': 2000,
    'device_id': 200,
    'action': 1000,
    'principal': 200,
}
MAX_FILES = 50
MAX_ACTIONS = 50
MAX_FLAGS = 20
ELLIPSIS = '…'

# CSI (ESC [ ... final), OSC (ESC ] ... BEL or ESC \), other two-byte escapes, and C1 CSI.
_ANSI = re.compile(r'\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?|\x1b[@-Z\\-_]|\x9b[0-?]*[ -/]*[@-~]')
# C0/C1 controls except tab and newline, DEL, and bidirectional embeddings/overrides/isolates.
_CONTROLS = re.compile('[\x00-\x08\x0b-\x1f\x7f-\x9f‪-‮⁦-⁩‎‏؜]')


def clean_text(value, limit, *, multiline=True):
    """Text safe to show on a card: no escape sequences or controls, at most `limit` characters.

    Non-strings become '' (None) or their JSON/str form. A cut value ends with '…'
    so the card shows that something was left out.
    """
    if value is None:
        return ''
    if not isinstance(value, str):
        try:
            value = json.dumps(value, ensure_ascii=False, sort_keys=True)
        except (TypeError, ValueError):
            value = str(value)
    value = value.replace('\r\n', '\n').replace('\r', '\n')
    value = _ANSI.sub('', value)
    value = _CONTROLS.sub('', value)
    if not multiline:
        value = ' '.join(value.split())
    if len(value) > limit:
        value = value[:max(0, limit - 1)] + ELLIPSIS
    return value


def clean_line(value, limit):
    return clean_text(value, limit, multiline=False)


def clean_raw(value, limit=LIMITS['raw']):
    """The host's original input for "查看详情": compact JSON, cleaned and cut."""
    if value is None:
        return ''
    if isinstance(value, str):
        return clean_text(value, limit)
    try:
        text = json.dumps(value, ensure_ascii=False, sort_keys=True, indent=1)
    except (TypeError, ValueError):
        text = str(value)
    return clean_text(text, limit)


FILE_CHANGES = ('add', 'update', 'delete', 'move')


def clean_detail(detail):
    """Normalize `detail` to {command, cwd, actions, files, raw}; unknown keys are dropped."""
    detail = detail if isinstance(detail, dict) else {}
    out = {
        'command': clean_text(detail.get('command'), LIMITS['command']),
        'cwd': clean_line(detail.get('cwd'), LIMITS['cwd']),
        'actions': [],
        'files': [],
        'raw': clean_raw(detail.get('raw')),
    }
    actions = detail.get('actions')
    if isinstance(actions, list):
        for action in actions[:MAX_ACTIONS]:
            if isinstance(action, dict):
                out['actions'].append({
                    'type': clean_line(action.get('type'), LIMITS['flag']),
                    'command': clean_text(action.get('command'), LIMITS['action']),
                    'path': clean_line(action.get('path'), LIMITS['path']),
                })
            else:
                out['actions'].append({'type': 'unknown', 'command': clean_text(action, LIMITS['action']), 'path': ''})
    files = detail.get('files')
    if isinstance(files, list):
        for item in files[:MAX_FILES]:
            if not isinstance(item, dict):
                continue
            change = item.get('change')
            entry = {
                'path': clean_line(item.get('path'), LIMITS['path']),
                'change': change if change in FILE_CHANGES else 'update',
            }
            for key in ('diff', 'new_text', 'old_text'):
                if item.get(key) is not None:
                    entry[key] = clean_text(item.get(key), LIMITS['diff'])
            if item.get('move_path'):
                entry['move_path'] = clean_line(item.get('move_path'), LIMITS['path'])
            out['files'].append(entry)
        if len(files) > MAX_FILES:
            out['files_truncated'] = len(files) - MAX_FILES
    return out


def clean_risk(risk):
    risk = risk if isinstance(risk, dict) else {}
    flags = risk.get('flags') if isinstance(risk.get('flags'), list) else []
    return {
        'reason': clean_text(risk.get('reason'), LIMITS['reason']),
        'reason_type': clean_line(risk.get('reason_type'), LIMITS['reason_type']),
        'flags': [clean_line(f, LIMITS['flag']) for f in flags[:MAX_FLAGS] if f is not None],
    }


def clean_decided_by(decided_by, now):
    decided_by = decided_by if isinstance(decided_by, dict) else {}
    via = decided_by.get('via')
    return {
        'via': via if via in VIAS else VIA_LOCAL,
        'device_id': clean_line(decided_by.get('device_id'), LIMITS['device_id']) or None,
        'principal': clean_line(decided_by.get('principal'), LIMITS['principal']) or None,
        'at': float(decided_by.get('at') or now),
    }


def clean_options(options):
    """Known decisions in canonical order, without duplicates."""
    wanted = set(options or ())
    return [d for d in DECISIONS if d in wanted]


def is_business_ticket(ticket):
    if isinstance(ticket, dict):
        return ticket.get('kind') in (KIND_BUSINESS, KIND_EXTERNAL) or ticket.get('channel') in (CHANNEL_BUSINESS, CHANNEL_EXTERNAL)
    return getattr(ticket, 'kind', None) in (KIND_BUSINESS, KIND_EXTERNAL) or getattr(ticket, 'channel', None) in (CHANNEL_BUSINESS, CHANNEL_EXTERNAL)


def option_ids(options):
    return [o.get('id') if isinstance(o, dict) else o for o in (options or ())]


def clean_business_options(options):
    if options is None:
        return copy.deepcopy(list(DEFAULT_BUSINESS_OPTIONS))
    if not isinstance(options, (list, tuple)) or not options:
        raise ValueError('business options must be a nonempty list')
    result, seen = [], set()
    for raw in options:
        if isinstance(raw, str):
            option = {'id': raw, 'label': raw}
        elif isinstance(raw, dict):
            oid = next((raw[k] for k in ('id', 'value', 'decision', 'action', 'key') if raw.get(k)), None)
            label = next((raw[k] for k in ('label', 'title', 'text', 'name') if k in raw), oid)
            option = dict(raw, id=oid, label=label)
        else:
            raise ValueError('invalid business option')
        oid, label = option.get('id'), option.get('label')
        if not isinstance(oid, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}', oid) or oid in DECISIONS:
            raise ValueError('invalid business decision')
        if oid in seen:
            raise ValueError('duplicate business option')
        if not isinstance(label, str):
            raise ValueError('invalid business option label')
        label = clean_line(label, len(label) + 1).strip()
        if not label or len(label) > MAX_OPTION_LABEL_CHARS:
            raise ValueError('invalid business option label')
        seen.add(oid)
        entry = {'id': oid, 'label': label}
        for key in ('style', 'description'):
            if key in option:
                entry[key] = clean_text(option[key], LIMITS['summary'])
        result.append(entry)
    return result


def _validate_l1_binding_fields(metadata):
    for key, limit in (('draft_id', 128), ('action_code', 128)):
        value = metadata.get(key)
        if not isinstance(value, str) or not value.strip() or len(value) > limit or not value.isprintable():
            raise ValueError('invalid ' + key)
    revision = metadata.get('revision')
    if not ((type(revision) is int and revision >= 0) or
            (isinstance(revision, str) and revision.strip() and len(revision) <= 64 and revision.isprintable())):
        raise ValueError('invalid revision')
    digest = metadata.get('payload_sha256')
    if not isinstance(digest, str) or not digest or len(digest) > 128 or not digest.isprintable() or any(c.isspace() for c in digest):
        raise ValueError('invalid payload_sha256')



def validate_business_metadata(metadata, *, require_l1_binding=False):
    if not isinstance(metadata, dict):
        raise ValueError('metadata must be an object')
    bound = require_l1_binding or any(k in metadata for k in REQUIRED_BUSINESS_METADATA_KEYS)
    if bound:
        _validate_l1_binding_fields(metadata)

    def check(value, depth):
        if depth > 6:
            raise ValueError('metadata nesting exceeds 6')
        if isinstance(value, dict):
            for key, child in value.items():
                if not isinstance(key, str):
                    raise ValueError('metadata keys must be strings')
                check(child, depth + 1)
        elif isinstance(value, list):
            for child in value:
                check(child, depth + 1)
        elif value is not None and type(value) not in (str, int, float, bool):
            raise ValueError('metadata must contain JSON values')

    check(metadata, 0)
    try:
        payload = json.dumps(metadata, ensure_ascii=False, allow_nan=False, separators=(',', ':')).encode('utf-8')
    except (TypeError, ValueError, UnicodeError, RecursionError) as exc:
        raise ValueError('invalid metadata JSON') from exc
    if len(payload) > MAX_BUSINESS_METADATA_BYTES:
        raise ValueError('metadata exceeds 8192 bytes')
    return copy.deepcopy(metadata)


def validate_business_binding(ticket_metadata, *, expected_metadata=None):
    validate_business_metadata(ticket_metadata, require_l1_binding=any(k in (expected_metadata or {}) for k in REQUIRED_BUSINESS_METADATA_KEYS))
    if expected_metadata is not None:
        if not isinstance(expected_metadata, dict):
            raise ValueError('expected_metadata must be an object')
        for key in REQUIRED_BUSINESS_METADATA_KEYS:
            if key in expected_metadata:
                actual, expected = ticket_metadata.get(key), expected_metadata[key]
                if type(actual) is not type(expected) or actual != expected:
                    raise ValueError('business binding mismatch: ' + key)


# -- the ticket ------------------------------------------------------------

def new_ticket_id():
    return 'apr_' + uuid.uuid4().hex


class Ticket:
    """One pending host request. Mutated only by ApprovalStore under its lock."""

    # Fields written to disk (detail, host_ref and remember stay in memory).
    META_FIELDS = (
        'id', 'session_id', 'turn_id', 'endpoint', 'channel', 'kind', 'tool', 'title', 'summary',
        'options', 'created_at', 'expires_at', 'resumable', 'state', 'state_reason', 'decision',
        'message', 'decided_by', 'updated_at', 'delivery', 'risk', 'metadata',
    )

    def __init__(self, *, session_id, turn_id, endpoint, channel, kind, tool='', title='', summary='',
                 detail=None, risk=None, options=None, host_ref=None, remember=None, resumable=False,
                 created_at=None, expires_at=None, ticket_id=None, metadata=None):
        now = time.time() if created_at is None else float(created_at)
        self.id = ticket_id or new_ticket_id()
        self.session_id = clean_line(session_id, LIMITS['id'])
        self.turn_id = clean_line(turn_id, LIMITS['id']) or None
        self.endpoint = endpoint if endpoint in ENDPOINTS or endpoint == ENDPOINT_EXTERNAL else 'unknown'
        self.channel = channel if channel in CHANNELS else 'unknown'
        self.kind = kind if kind in KINDS else 'other'
        if self.is_business:
            self.kind, self.channel = KIND_BUSINESS, CHANNEL_BUSINESS
        self.tool = clean_line(tool, LIMITS['tool'])
        self.detail = clean_detail(detail)
        self.title = clean_line(title, LIMITS['title']) or self._fallback_title()
        self.summary = clean_text(summary, LIMITS['summary'])
        self.risk = clean_risk(risk)
        self.options = clean_business_options(options) if self.is_business else clean_options(options)
        self.metadata = validate_business_metadata(metadata or {}) if self.is_business else {}
        # Opaque to the core: whatever the runner needs to answer the host (JSON-RPC id, option ids...).
        self.host_ref = copy.deepcopy(host_ref) if isinstance(host_ref, dict) else {}
        # Normalized session rules this request would add on `allow_session` (see rules.py).
        self.remember = copy.deepcopy(remember) if isinstance(remember, list) else []
        self.resumable = True if self.is_business else bool(resumable)
        if self.is_business:
            self.remember = []
            self.host_ref = {}
        self.created_at = now
        self.expires_at = float(expires_at) if expires_at is not None else None
        self.state = PENDING
        self.state_reason = ''
        self.decision = None
        self.message = ''
        self.decided_by = None
        self.updated_at = now
        # Whether the answer reached the host: None (not answered yet), 'sent', 'failed: ...', 'none' (no host).
        self.delivery = None

    def _fallback_title(self):
        if self.detail.get('command'):
            return clean_line(self.detail['command'], LIMITS['title'])
        if self.detail.get('files'):
            return clean_line(self.detail['files'][0]['path'], LIMITS['title'])
        return self.tool or '权限请求'

    @property
    def is_business(self):
        return is_business_ticket(self)

    @property
    def is_external(self):
        return self.is_business

    @property
    def pending(self):
        return self.state == PENDING

    def to_dict(self, *, include_host_ref=False, include_detail=True):
        """A deep-copied snapshot. `host_ref` is internal (protocol ids) and left out by default."""
        out = {name: copy.deepcopy(getattr(self, name)) for name in self.META_FIELDS}
        if include_detail:
            out['detail'] = copy.deepcopy(self.detail)
            out['remember'] = copy.deepcopy(self.remember)
        if include_host_ref:
            out['host_ref'] = copy.deepcopy(self.host_ref)
        return out

    def meta(self):
        """What is persisted: metadata only."""
        return self.to_dict(include_detail=False)

clean_external_options = clean_business_options
