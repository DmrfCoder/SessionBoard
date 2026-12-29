"""Tower Todo event wire format and size limits."""

import hashlib
import json
import re
import time
import unicodedata
from urllib.parse import parse_qs, quote, urlsplit
from uuid import uuid4

from .config import validate_http_url

SCHEMA_VERSION = 1
VALID_NODES = frozenset({'mac', 'devbox'})
VALID_EVENT_TYPES = frozenset({'upsert', 'close', 'fact'})
VALID_TIERS = frozenset({'action_now', 'watching'})
VALID_SESSION_STATUSES = frozenset({'running', 'waiting_confirmation', 'watching', 'completed', 'idle'})
UPSERT_TRIGGER_REASONS = frozenset({
    'waiting_confirmation', 'deploy_blocked', 'deploy_in_progress', 'async_watch', 'session_followup', 'external_watch',
})
CLOSE_TRIGGER_REASONS = frozenset({
    'user_replied', 'deploy_settled', 'watch_completed', 'session_archived',
    'user_abandoned', 'superseded', 'l4_or_excluded',
})
FACT_TRIGGER_REASONS = frozenset({'session_completed_fact', 'session_progress_fact'})
TRIGGER_REASONS = UPSERT_TRIGGER_REASONS | CLOSE_TRIGGER_REASONS | FACT_TRIGGER_REASONS
MAX_BATCH_EVENTS = 50
MAX_REQUEST_BYTES = 256 * 1024
MAX_TITLE_LEN = 150
MAX_SUMMARY_LEN = 400
MAX_NEXT_ACTION_LEN = 300
MAX_WATCH_CONDITION_LEN = 300
MAX_CLOSE_REASON_LEN = 200
MAX_ARTIFACTS = 20
MAX_ARTIFACT_LEN = 120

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
_OPTIONAL = frozenset({'topic_id', 'entity_anchors', 'mr_urls', 'settings_deploy_urls', 'uggt_urls', 'session_status'})
_UPSERT_FIELDS = frozenset({'tier', 'next_action', 'watch_condition'})
_REDACTED_FIELDS = {'title': 'Excluded session', 'summary': '', 'project_name': 'excluded'}
_REDACTED_CLOSE_REASON = 'Session excluded from Todo sync'
_UUID = re.compile(r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}', re.I)
_UGGT_ID = re.compile(r'agt_[a-zA-Z0-9]+', re.ASCII)
_BARE_UGGT_ID = re.compile(r'(?<![a-zA-Z0-9_])(agt_[a-f0-9]{16,32})(?![a-zA-Z0-9_])', re.ASCII)
_ANCHOR_ID = r'[a-z0-9][a-z0-9._-]*'
_ANCHOR = re.compile(rf'(?<![\w.-])(libra|mr|meego|topic|settings_deploy|uggt):({_ANCHOR_ID})', re.I | re.ASCII)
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
    return f'{base}/?task={quote(session_id, safe="")}'


_WATCH_ANCHOR = re.compile(r'(libra|mr|settings_deploy):[0-9]+', re.ASCII)
_WATCH_KEY = re.compile(r'tower_watch:(libra|mr|settings_deploy):[0-9]+', re.ASCII)
_SETTINGS_MARKER = re.compile(r'settings|app_settings|appsettings|app-settings|tcc', re.I)
_SETTINGS_ID = re.compile(
    r'(?:deploy(?:ment)?|publish|release|order|record|ticket|发布单)(?:[_-]?id)?'
    r'[^0-9a-zA-Z]*([0-9]+)(?![0-9])', re.I)
_CREDENTIAL = re.compile(r'token|secret|password|cookie|bearer|x-focus-ingest-token', re.I)


def watch_canonical_key_for(primary_anchor):
    if not isinstance(primary_anchor, str) or not _WATCH_ANCHOR.fullmatch(primary_anchor):
        raise ValueError('invalid watch anchor')
    return f'tower_watch:{primary_anchor}'


def is_watch_canonical_key(key):
    return isinstance(key, str) and bool(_WATCH_KEY.fullmatch(key))


def parse_watch_primary_anchor(key):
    if not is_watch_canonical_key(key):
        raise ValueError('invalid watch key')
    return key[len('tower_watch:'):]


def _text_urls(text):
    return [url.rstrip('.,;:!?)') for url in _URL.findall(text)]


def _is_libra_url(url):
    if not validate_http_url(url):
        return False
    parts = urlsplit(url)
    host = (parts.hostname or '').lower()
    return (host == 'libra.bytedance.net' or
            (host == 'data.bytedance.net' and '/libra/' in parts.path))


def _settings_ids(url):
    parts = urlsplit(url)
    return _SETTINGS_ID.findall(parts.path + '?' + parts.query)


def _is_settings_deploy_url(url):
    if not validate_http_url(url) or '#' in url or '@' in url:
        return False
    parts = urlsplit(url)
    host = (parts.hostname or '').lower()
    return bool((parts.path.strip('/') or parts.query)
                and any(host.endswith('.' + domain) for domain in
                        ('bytedance.net', 'byted.org', 'bytedance.com'))
                and _SETTINGS_MARKER.search(host + parts.path)
                and _settings_ids(url) and not _is_mr_url(url) and not _is_libra_url(url))


def extract_settings_deploy_urls(*texts):
    return list(dict.fromkeys(url for text in texts if isinstance(text, str)
                             for url in _text_urls(text) if _is_settings_deploy_url(url)))


def _uggt_task_id(url):
    if not validate_http_url(url) or '#' in url or '@' in url:
        return None
    parts = urlsplit(url)
    host = (parts.hostname or '').lower()
    if host != 'uggt.bytedance.net' or parts.path.rstrip('/') != '/workbench':
        return None
    if _CREDENTIAL.search(parts.query):
        return None
    tasks = parse_qs(parts.query, keep_blank_values=True).get('task')
    if not tasks or len(tasks) != 1 or not _UGGT_ID.fullmatch(tasks[0]):
        return None
    return tasks[0]


def _is_uggt_url(url):
    return _uggt_task_id(url) is not None


def extract_uggt_urls(*texts):
    order = []
    by_id = {}
    for text in texts:
        if not isinstance(text, str):
            continue
        occurrences = []
        url_spans = []
        for match in _URL.finditer(text):
            url_spans.append((match.start(), match.end()))
            url = match.group().rstrip('.,;:!?)')
            task_id = _uggt_task_id(url)
            if task_id:
                occurrences.append((match.start(), 0, task_id, url, True))
        for match in _BARE_UGGT_ID.finditer(text):
            if any(start <= match.start() < end for start, end in url_spans):
                continue
            task_id = match.group(1)
            occurrences.append((
                match.start(),
                1,
                task_id,
                f'http://uggt.bytedance.net/workbench?task={task_id}',
                False,
            ))
        for _, _, task_id, url, is_explicit in sorted(occurrences, key=lambda item: (item[0], item[1])):
            if task_id not in by_id:
                order.append(task_id)
                by_id[task_id] = (url, is_explicit)
            elif is_explicit and not by_id[task_id][1]:
                by_id[task_id] = (url, True)
    return [by_id[task_id][0] for task_id in order]


def extract_entity_anchors(*texts, topic_id=None):
    anchors = []
    for text in texts:
        if not isinstance(text, str):
            continue
        found = []
        for m in _ANCHOR.finditer(text):
            kind = m.group(1).lower()
            value = m.group(2).rstrip('.')
            if kind == 'settings_deploy' and not value.isdigit():
                continue
            if kind == 'uggt' and not _UGGT_ID.fullmatch(value):
                continue
            found.append((m.start(), f'{kind}:{value}'))
        url_spans = []
        for match in _URL.finditer(text):
            url_spans.append((match.start(), match.end()))
            url = match.group().rstrip('.,;:!?)')
            if _is_mr_url(url):
                found.append((match.start(), 'mr:' + re.search(r'/merge_requests/([0-9]+)', url).group(1)))
            elif _is_libra_url(url):
                flight = re.search(r'/flight/([0-9]+)(?:/|$)', urlsplit(url).path)
                if flight:
                    found.append((match.start(), 'libra:' + flight.group(1)))
            elif _is_settings_deploy_url(url):
                found.extend((match.start(), 'settings_deploy:' + value) for value in _settings_ids(url))
            else:
                task_id = _uggt_task_id(url)
                if task_id:
                    found.append((match.start(), f'uggt:{task_id}'))
        for match in _BARE_UGGT_ID.finditer(text):
            if any(start <= match.start() < end for start, end in url_spans):
                continue
            found.append((match.start(), f'uggt:{match.group(1)}'))
        anchors.extend(value for _, value in sorted(found, key=lambda item: item[0]))
    if isinstance(topic_id, str) and re.fullmatch(_ANCHOR_ID, topic_id, re.I | re.ASCII):
        anchors.append(f'topic:{topic_id}')
    return list(dict.fromkeys(anchors))


def _safe_artifact(value):
    # Local import avoids the filters/schema dependency cycle.
    from .filters import NON_L3_PUSH_ANDROID_RE, L4_CDPROJECTS_PATH_RE
    value = value.replace('\\', '/')
    return not (NON_L3_PUSH_ANDROID_RE.search(value) or L4_CDPROJECTS_PATH_RE.search(value)
                or _CREDENTIAL.search(value)
                or re.search(r'/(?:Users|home)/', value)
                or re.search(r'(?<![\d.])(?:[0-9]{1,3}\.){3}[0-9]{1,3}(?![\d.])', value))


def extract_artifacts(*texts, max_items=MAX_ARTIFACTS):
    if type(max_items) is not int or max_items < 0:
        raise ValueError('invalid artifact limit')
    patterns = (
        r'(?<![\w.-])(?:[~/.\w-]+/)*[\w.-]+\.(?:txt|log|json|csv|md|html|xml|apk|aar|jar|zip|py|java|kt|js|ts|swift|sh|yaml|yml|gradle|toml)(?![\w.-])',
        r'(?<![\w.])v?[0-9]+\.[0-9]+\.[0-9]+(?:[-+][a-zA-Z0-9][a-zA-Z0-9._-]*)?(?![\w.])',
        r'(?<![\w/])(?:rc|dev|develop|feature|fix|bugfix|release|hotfix|p)/[\w.-]+(?:/[\w.-]+)*|(?<!\w)dev_v[\w.-]+',
        r'/(?:api|service)/[\w./-]+',
        r'`([^`\n]+)`',
        r'(?<!\w)[a-zA-Z_][a-zA-Z0-9_]*(?:\.[a-zA-Z_][a-zA-Z0-9_]*)*\(\)',
    )
    results = []
    for priority, pattern in enumerate(patterns):
        for text in texts:
            if not isinstance(text, str):
                continue
            # Remove credential-bearing tokens before basename extraction.
            text = re.sub(r'(?i)(?:token|secret|password|cookie|bearer)[\w-]*\s*[:=]\s*[^\s`]+', '', text)
            text = re.sub(r'[^\s`]*(?:token|secret|password|cookie|bearer)[^\s`]*', '', text, flags=re.I)
            for match in re.finditer(pattern, text):
                value = match.group(1) if priority == 4 else match.group()
                if priority == 4 and (len(value) < 3 or value.isdigit()
                        or not re.fullmatch(r'[a-zA-Z0-9_./-]+', value, re.ASCII)):
                    continue
                from .filters import NON_L3_PUSH_ANDROID_RE, L4_CDPROJECTS_PATH_RE
                normalized = value.replace('\\', '/')
                if NON_L3_PUSH_ANDROID_RE.search(normalized) or L4_CDPROJECTS_PATH_RE.search(normalized):
                    continue
                if priority == 0:
                    value = value.rsplit('/', 1)[-1]
                value = _clean_text(value, MAX_ARTIFACT_LEN)
                if value and _safe_artifact(value) and value not in results:
                    results.append(value)
    return results[:min(max_items, MAX_ARTIFACTS)]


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
                  topic_id=None, entity_anchors=None, mr_urls=None, settings_deploy_urls=None,
                  uggt_urls=None, session_status=None, canonical_key=None):
    event = {
        'event_type': event_type, 'node': node, 'session_id': session_id,
        'canonical_key': canonical_key_for(node, session_id) if canonical_key is None else canonical_key, 'event_seq': event_seq,
        'event_id': uuid4().hex if event_id is None else event_id,
        'occurred_at': int(time.time()) if occurred_at is None else occurred_at,
        'trigger_reason': trigger_reason, 'is_l4': is_l4, 'is_self_meta': is_self_meta,
        'title': _clean_text(title, MAX_TITLE_LEN), 'summary': _clean_text(summary, MAX_SUMMARY_LEN),
        'project_name': _clean_text(project_name, None),
        'source_url': (build_source_url(ui_base_url, session_id) if source_url is None
                       and (event_type != 'fact' or ui_base_url is not None) else source_url),
    }
    if topic_id is not None:
        event['topic_id'] = topic_id
    for name, values in (('entity_anchors', entity_anchors), ('mr_urls', mr_urls),
                         ('settings_deploy_urls', settings_deploy_urls), ('uggt_urls', uggt_urls)):
        if values is not None:
            if not isinstance(values, (list, tuple)) or not all(isinstance(v, str) for v in values):
                raise ValueError(f'invalid {name}')
            event[name] = list(dict.fromkeys(values))
    if session_status is not None:
        event['session_status'] = session_status
    if event_type == 'fact':
        if not project_name:
            event.pop('project_name')
        if source_url is None and ui_base_url is None:
            event.pop('source_url')
    return event


def build_upsert_event(*, tier, next_action='', watch_condition='', primary_anchor=None, **fields):
    if fields.get('trigger_reason') == 'external_watch' and fields.get('canonical_key') is None and primary_anchor is not None:
        fields['canonical_key'] = watch_canonical_key_for(primary_anchor)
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
                                         occurred_at=None, canonical_key=None):
    return build_close_event(
        node=node, session_id=session_id, event_seq=event_seq, event_id=event_id,
        occurred_at=occurred_at, is_l4=is_l4, is_self_meta=is_self_meta,
        trigger_reason='l4_or_excluded', close_reason=_REDACTED_CLOSE_REASON, canonical_key=canonical_key,
        source_url=build_source_url(ui_base_url, session_id, sanitized=True), **_REDACTED_FIELDS,
    )


def build_fact_event(*, artifacts=None, trigger_reason='session_completed_fact', **fields):
    event = _common_event('fact', trigger_reason=trigger_reason, **fields)
    if artifacts is not None:
        if not isinstance(artifacts, (list, tuple)) or not all(isinstance(v, str) for v in artifacts):
            raise ValueError('invalid artifacts')
        cleaned = [_clean_text(v, MAX_ARTIFACT_LEN) for v in artifacts]
        cleaned = [v for v in cleaned if v and _safe_artifact(v)]
        if cleaned:
            event['artifacts'] = list(dict.fromkeys(cleaned))[:MAX_ARTIFACTS]
    return validate_event(event)


def validate_event(event):
    """Return the validated event or raise a value-free ValueError."""
    if not isinstance(event, dict):
        raise ValueError('missing event fields')
    required = _REQUIRED - {'project_name', 'source_url'} if event.get('event_type') == 'fact' else _REQUIRED
    if not required <= event.keys():
        raise ValueError('missing event fields')
    node, event_type, trigger = event['node'], event['event_type'], event['trigger_reason']
    if (not _identifier(node) or node not in VALID_NODES
            or not _identifier(event_type) or event_type not in VALID_EVENT_TYPES
            or not _identifier(trigger)):
        raise ValueError('invalid event kind')
    key = event['canonical_key']
    session_key = canonical_key_for(node, event['session_id'])
    if (not _identifier(event['event_id']) or not _identifier(event['session_id'])
            or not _identifier(key)
            or type(event['event_seq']) is not int or event['event_seq'] <= 0
            or type(event['occurred_at']) is not int or event['occurred_at'] < 0):
        raise ValueError('invalid event identity or time')
    if (('source_url' in event and not validate_http_url(event['source_url']))
            or type(event['is_l4']) is not bool or type(event['is_self_meta']) is not bool):
        raise ValueError('invalid source or exclusion flags')
    if event['is_l4'] and not (event_type == 'close' and trigger == 'l4_or_excluded'):
        raise ValueError('excluded session requires a redacted close')
    for name in ('entity_anchors', 'mr_urls', 'settings_deploy_urls', 'uggt_urls'):
        if name in event and (not isinstance(event[name], list)
                              or not all(isinstance(v, str) for v in event[name])):
            raise ValueError('invalid optional list')
    allowed = _REQUIRED | _OPTIONAL
    required_detail = None
    if event_type == 'upsert':
        tier = event.get('tier')
        if not _identifier(tier) or tier not in VALID_TIERS or trigger not in UPSERT_TRIGGER_REASONS:
            raise ValueError('invalid upsert tier or trigger')
        if event['is_self_meta']:
            raise ValueError('excluded session')
        required_detail = 'next_action' if tier == 'action_now' else 'watch_condition'
        allowed |= _UPSERT_FIELDS
        if trigger == 'external_watch':
            if not is_watch_canonical_key(key):
                raise ValueError('invalid external watch')
            primary = parse_watch_primary_anchor(key)
            anchors = event.get('entity_anchors')
            if not isinstance(anchors, list) or primary not in anchors:
                raise ValueError('missing watch anchor')
            kind, value = primary.split(':')
            if kind != 'libra' and tier != 'watching':
                raise ValueError('invalid external watch tier')
            if ((tier == 'action_now' and 'watch_condition' in event)
                    or (tier == 'watching' and 'next_action' in event)):
                raise ValueError('unexpected external watch detail')
            if kind == 'mr' and not any(
                    _is_mr_url(url) and re.search(r'/merge_requests/([0-9]+)', urlsplit(url).path).group(1) == value
                    for url in event.get('mr_urls', []) if isinstance(url, str)):
                raise ValueError('missing matching MR URL')
            if kind == 'settings_deploy' and not any(
                    _is_settings_deploy_url(url) and value in _settings_ids(url)
                    for url in event.get('settings_deploy_urls', []) if isinstance(url, str)):
                raise ValueError('missing matching Settings URL')
        elif key != session_key:
            raise ValueError('invalid session key')
    elif event_type == 'close':
        if trigger not in CLOSE_TRIGGER_REASONS or not (key == session_key or is_watch_canonical_key(key)):
            raise ValueError('invalid close trigger or key')
        required_detail = 'close_reason'
        allowed |= {required_detail}
        if trigger == 'l4_or_excluded':
            source = urlsplit(event['source_url'])
            if ((_OPTIONAL | {'artifacts'}) & event.keys() or any(event[k] != v for k, v in _REDACTED_FIELDS.items())
                    or event.get('close_reason') != _REDACTED_CLOSE_REASON
                    or not source.path.endswith('/') or '?' in event['source_url']
                    or '#' in event['source_url'] or '/tasks/' in source.path):
                raise ValueError('excluded close contains unredacted fields')
        elif event['is_self_meta']:
            raise ValueError('excluded session requires a redacted close')
    else:
        allowed |= {'artifacts'}
        if (trigger not in FACT_TRIGGER_REASONS or key != session_key
                or event['is_self_meta'] is not False
                or not _identifier(event['title']) or not _identifier(event['summary'])):
            raise ValueError('invalid fact')
        if 'project_name' in event and not _identifier(event['project_name']):
            raise ValueError('invalid project name')
        if 'artifacts' in event:
            artifacts = event['artifacts']
            if (not isinstance(artifacts, list) or len(artifacts) > MAX_ARTIFACTS or any(
                    not isinstance(v, str) or not v or _clean_text(v, MAX_ARTIFACT_LEN) != v
                    or not _safe_artifact(v) for v in artifacts)):
                raise ValueError('invalid artifacts')
    if event.keys() - allowed or (required_detail and not _identifier(event.get(required_detail))):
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
            or anchor.split(':', 1)[0] not in ('libra', 'mr', 'meego', 'topic', 'settings_deploy', 'uggt')
            or (anchor.startswith('settings_deploy:') and not _WATCH_ANCHOR.fullmatch(anchor))
            or (anchor.startswith('uggt:') and not _UGGT_ID.fullmatch(anchor.split(':', 1)[1]))
            for anchor in anchors
        ):
            raise ValueError('invalid entity anchors')
    for name, validator in (('mr_urls', _is_mr_url), ('settings_deploy_urls', _is_settings_deploy_url),
                            ('uggt_urls', _is_uggt_url)):
        if name in event and (not isinstance(event[name], list) or not all(validator(url) for url in event[name])):
            raise ValueError('invalid URLs')
    if 'session_status' in event and (
        not isinstance(event['session_status'], str)
        or event['session_status'] not in VALID_SESSION_STATUSES
    ):
        raise ValueError('invalid session status')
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
