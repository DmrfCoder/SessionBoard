"""Tower Todo event wire format and size limits."""

import hashlib
import json
import re
import time
import unicodedata
from urllib.parse import quote, urlsplit
from uuid import uuid4

from .config import validate_http_url

SCHEMA_VERSION = 1
VALID_NODES = frozenset({'mac', 'devbox'})
VALID_EVENT_TYPES = frozenset({'upsert', 'close'})
VALID_TIERS = frozenset({'action_now', 'watching'})
UPSERT_TRIGGER_REASONS = frozenset({
    'waiting_confirmation', 'deploy_blocked', 'deploy_in_progress', 'async_watch', 'session_followup',
})
CLOSE_TRIGGER_REASONS = frozenset({
    'user_replied', 'deploy_settled', 'watch_completed', 'session_archived',
    'user_abandoned', 'superseded', 'l4_or_excluded',
})
TRIGGER_REASONS = UPSERT_TRIGGER_REASONS | CLOSE_TRIGGER_REASONS
MAX_BATCH_EVENTS = 50
MAX_REQUEST_BYTES = 256 * 1024
MAX_TITLE_LEN = 150
MAX_SUMMARY_LEN = 400
MAX_NEXT_ACTION_LEN = 300
MAX_WATCH_CONDITION_LEN = 300
MAX_CLOSE_REASON_LEN = 200

_TEXT_LIMITS = {
    'title': MAX_TITLE_LEN, 'summary': MAX_SUMMARY_LEN, 'project_name': None,
    'next_action': MAX_NEXT_ACTION_LEN, 'watch_condition': MAX_WATCH_CONDITION_LEN,
    'close_reason': MAX_CLOSE_REASON_LEN,
}
_REQUIRED = frozenset({
    'event_id', 'event_seq', 'event_type', 'node', 'session_id', 'canonical_key',
    'title', 'summary', 'trigger_reason', 'source_url', 'project_name', 'occurred_at',
    'is_l4', 'is_self_meta',
})
_OPTIONAL = frozenset({'topic_id', 'entity_anchors', 'mr_urls'})
_UPSERT_FIELDS = frozenset({'tier', 'next_action', 'watch_condition'})
_REDACTED_FIELDS = {'title': 'Excluded session', 'summary': '', 'project_name': 'excluded'}
_REDACTED_CLOSE_REASON = 'Session excluded from Todo sync'
_UUID = re.compile(r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}', re.I)
_ANCHOR_ID = r'[a-z0-9][a-z0-9._-]*'
_ANCHOR = re.compile(rf'(?<![\w.-])(libra|mr|meego|topic):({_ANCHOR_ID})', re.I | re.ASCII)
_URL = re.compile(r"""https?://[^\s<>"'`\[\]{}，。；！？、）】》]+""", re.I)
_CODEBASE_HOSTS = frozenset({'code.byted.org', 'codebase.byted.org', 'codebase.bytedance.net'})
_MR_PATH = re.compile(r'/(?:[^/]+/){2,}merge_requests/[0-9]+/?')
_TRANSIENT_FIELDS = frozenset({'event_id', 'event_seq', 'occurred_at'})


def canonical_key_for(node, session_id):
    return f'tower:{node}:{session_id}'


def build_source_url(ui_base_url, session_id, *, sanitized=False):
    if not validate_http_url(ui_base_url) or '?' in ui_base_url or '#' in ui_base_url:
        raise ValueError('invalid UI base URL')
    base = ui_base_url.rstrip('/')
    if sanitized:
        return f'{base}/'
    if not _identifier(session_id):
        raise ValueError('invalid session ID')
    if _UUID.fullmatch(session_id):
        return f'{base}/tasks/{session_id}'
    return f'{base}/?session={quote(session_id, safe="")}'


def extract_entity_anchors(*texts, topic_id=None):
    anchors = []
    for text in texts:
        if isinstance(text, str):
            for prefix, entity_id in _ANCHOR.findall(text):
                anchors.append(f'{prefix.lower()}:{entity_id.rstrip(".")}')
    if isinstance(topic_id, str) and re.fullmatch(_ANCHOR_ID, topic_id, re.I | re.ASCII):
        anchors.append(f'topic:{topic_id}')
    return list(dict.fromkeys(anchors))


def _is_mr_url(url):
    if not validate_http_url(url):
        return False
    parts = urlsplit(url)
    return parts.hostname in _CODEBASE_HOSTS and bool(_MR_PATH.fullmatch(parts.path))


def extract_mr_urls(*texts):
    urls = []
    for text in texts:
        if isinstance(text, str):
            for match in _URL.findall(text):
                url = match.rstrip('.,;:!?)')
                if _is_mr_url(url):
                    urls.append(url)
    return list(dict.fromkeys(urls))


def _identifier(value):
    return isinstance(value, str) and bool(value.strip()) and not any(
        unicodedata.category(ch).startswith('C') for ch in value
    )


def _clean_text(value, limit):
    if not isinstance(value, str):
        raise ValueError('invalid text field')
    value = ''.join(' ' if unicodedata.category(ch).startswith('C') else ch for ch in value)
    return ' '.join(value.split())[:limit].rstrip()


def _common_event(event_type, *, node, session_id, event_seq, trigger_reason, title='',
                  summary='', project_name='', source_url=None, ui_base_url=None,
                  event_id=None, occurred_at=None, is_l4=False, is_self_meta=False,
                  topic_id=None, entity_anchors=None, mr_urls=None):
    event = {
        'event_type': event_type, 'node': node, 'session_id': session_id,
        'canonical_key': canonical_key_for(node, session_id), 'event_seq': event_seq,
        'event_id': uuid4().hex if event_id is None else event_id,
        'occurred_at': int(time.time()) if occurred_at is None else occurred_at,
        'trigger_reason': trigger_reason, 'is_l4': is_l4, 'is_self_meta': is_self_meta,
        'title': _clean_text(title, MAX_TITLE_LEN), 'summary': _clean_text(summary, MAX_SUMMARY_LEN),
        'project_name': _clean_text(project_name, None),
        'source_url': build_source_url(ui_base_url, session_id) if source_url is None else source_url,
    }
    if topic_id is not None:
        event['topic_id'] = topic_id
    for name, values in (('entity_anchors', entity_anchors), ('mr_urls', mr_urls)):
        if values is not None:
            if not isinstance(values, (list, tuple)) or not all(isinstance(v, str) for v in values):
                raise ValueError(f'invalid {name}')
            event[name] = list(dict.fromkeys(values))
    return event


def build_upsert_event(*, tier, next_action='', watch_condition='', **fields):
    event = _common_event('upsert', **fields)
    event['tier'] = tier
    if tier == 'action_now':
        event['next_action'] = _clean_text(next_action, MAX_NEXT_ACTION_LEN)
    if tier == 'watching':
        event['watch_condition'] = _clean_text(watch_condition, MAX_WATCH_CONDITION_LEN)
    return validate_event(event)


def build_close_event(*, close_reason, **fields):
    event = _common_event('close', **fields)
    event['close_reason'] = _clean_text(close_reason, MAX_CLOSE_REASON_LEN)
    return validate_event(event)


def build_sanitized_excluded_close_event(*, node, session_id, event_seq, ui_base_url,
                                         is_l4=False, is_self_meta=False, event_id=None,
                                         occurred_at=None):
    return build_close_event(
        node=node, session_id=session_id, event_seq=event_seq, event_id=event_id,
        occurred_at=occurred_at, is_l4=is_l4, is_self_meta=is_self_meta,
        trigger_reason='l4_or_excluded', close_reason=_REDACTED_CLOSE_REASON,
        source_url=build_source_url(ui_base_url, session_id, sanitized=True), **_REDACTED_FIELDS,
    )


def validate_event(event):
    """Return the validated event or raise a value-free ValueError."""
    if not isinstance(event, dict) or not _REQUIRED <= event.keys():
        raise ValueError('missing event fields')
    node, event_type, trigger = event['node'], event['event_type'], event['trigger_reason']
    if (not _identifier(node) or node not in VALID_NODES
            or not _identifier(event_type) or event_type not in VALID_EVENT_TYPES
            or not _identifier(trigger)):
        raise ValueError('invalid event kind')
    if (not _identifier(event['event_id']) or not _identifier(event['session_id'])
            or event['canonical_key'] != canonical_key_for(node, event['session_id'])
            or type(event['event_seq']) is not int or event['event_seq'] <= 0
            or type(event['occurred_at']) is not int or event['occurred_at'] < 0):
        raise ValueError('invalid event identity or time')
    if (not validate_http_url(event['source_url'])
            or type(event['is_l4']) is not bool or type(event['is_self_meta']) is not bool):
        raise ValueError('invalid source or exclusion flags')

    allowed = _REQUIRED | _OPTIONAL
    if event_type == 'upsert':
        tier = event.get('tier')
        if not _identifier(tier) or tier not in VALID_TIERS or trigger not in UPSERT_TRIGGER_REASONS:
            raise ValueError('invalid upsert tier or trigger')
        if event['is_l4'] or event['is_self_meta']:
            raise ValueError('excluded session')
        required_detail = 'next_action' if tier == 'action_now' else 'watch_condition'
        allowed |= _UPSERT_FIELDS
    else:
        if trigger not in CLOSE_TRIGGER_REASONS:
            raise ValueError('invalid close trigger')
        required_detail = 'close_reason'
        allowed |= {required_detail}
        if trigger == 'l4_or_excluded':
            source = urlsplit(event['source_url'])
            if (_OPTIONAL & event.keys() or any(event[k] != v for k, v in _REDACTED_FIELDS.items())
                    or event.get('close_reason') != _REDACTED_CLOSE_REASON
                    or not source.path.endswith('/') or '?' in event['source_url']
                    or '#' in event['source_url']):
                raise ValueError('excluded close contains unredacted fields')
        elif event['is_l4'] or event['is_self_meta']:
            raise ValueError('excluded session requires a redacted close')
    if event.keys() - allowed or not _identifier(event.get(required_detail)):
        raise ValueError('unexpected fields or missing event detail')
    for name, limit in _TEXT_LIMITS.items():
        if name in event and (not isinstance(event[name], str) or _clean_text(event[name], limit) != event[name]):
            raise ValueError(f'invalid {name}')
    if 'topic_id' in event and not _identifier(event['topic_id']):
        raise ValueError('invalid topic ID')
    if 'entity_anchors' in event:
        anchors = event['entity_anchors']
        if not isinstance(anchors, list) or any(
            not isinstance(anchor, str) or not _ANCHOR.fullmatch(anchor)
            or anchor.split(':', 1)[0] not in ('libra', 'mr', 'meego', 'topic') for anchor in anchors
        ):
            raise ValueError('invalid entity anchors')
    if 'mr_urls' in event and (
        not isinstance(event['mr_urls'], list) or not all(_is_mr_url(url) for url in event['mr_urls'])
    ):
        raise ValueError('invalid MR URLs')
    return event


def _encode_json(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode('utf-8')


def _request(source_node, events):
    if not _identifier(source_node) or source_node not in VALID_NODES:
        raise ValueError('invalid source node')
    return {'schema_version': SCHEMA_VERSION, 'source_node': source_node, 'events': events}


def _validate_batch_event(source_node, event):
    validate_event(event)
    if event['node'] != source_node:
        raise ValueError('event node differs from source node')


def build_request_payload(source_node, events):
    events = list(events)
    payload = _request(source_node, events)
    if not 1 <= len(events) <= MAX_BATCH_EVENTS:
        raise ValueError('invalid event count')
    ids = set()
    for event in events:
        _validate_batch_event(source_node, event)
        if event['event_id'] in ids:
            raise ValueError('duplicate event ID')
        ids.add(event['event_id'])
    if len(_encode_json(payload)) > MAX_REQUEST_BYTES:
        raise ValueError('request exceeds byte limit')
    return payload


def split_event_batches(source_node, events, max_events=MAX_BATCH_EVENTS, max_bytes=MAX_REQUEST_BYTES):
    """Return event lists in input order, sized for compact UTF-8 JSON."""
    if (type(max_events) is not int or not 1 <= max_events <= MAX_BATCH_EVENTS
            or type(max_bytes) is not int or not 1 <= max_bytes <= MAX_REQUEST_BYTES):
        raise ValueError('invalid batch limits')
    overhead = len(_encode_json(_request(source_node, [])))
    size = overhead
    batches, batch = [], []
    ids = set()
    for event in events:
        _validate_batch_event(source_node, event)
        if event['event_id'] in ids:
            raise ValueError('duplicate event ID')
        ids.add(event['event_id'])
        event_bytes = len(_encode_json(event))
        if overhead + event_bytes > max_bytes:
            raise ValueError('event exceeds batch byte limit')
        if batch and (len(batch) == max_events or size + event_bytes + 1 > max_bytes):
            batches.append(batch)
            batch, size = [], overhead
        size += event_bytes + bool(batch)
        batch.append(event)
    if batch:
        batches.append(batch)
    return batches


def compute_event_fingerprint(event):
    stable = {key: event[key] for key in sorted(event.keys() - _TRANSIENT_FIELDS)}
    return hashlib.sha256(_encode_json(stable)).hexdigest()
