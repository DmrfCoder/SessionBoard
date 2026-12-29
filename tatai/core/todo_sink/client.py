"""Bounded HTTP transport for the PersonalAI Todo sink."""
from __future__ import annotations

from dataclasses import dataclass, field
from http.client import HTTPException
import json
from math import isnan
from time import monotonic
from unicodedata import category
from urllib import error, request
from urllib.parse import urlsplit

# These Tower handlers apply the remaining deadline to each socket read/write.
from tatai.core.archive_bridge import _DeadlineHTTPHandler, _DeadlineHTTPSHandler


MAX_EVENTS = 50
MAX_BYTES = 256 * 1024
NODES = frozenset({'mac', 'devbox'})
COUNTERS = ('accepted', 'upserted', 'closed', 'facts_saved', 'ignored_stale', 'rejected_unsafe')
OUTCOMES = frozenset({'upserted', 'closed', 'fact_saved', 'ignored_stale', 'rejected_unsafe'})


def outcome_matches_event_type(event_type, outcome):
    return (event_type in ('upsert', 'close', 'fact') and
            (outcome in ('ignored_stale', 'rejected_unsafe') or
             outcome == {'upsert': 'upserted', 'close': 'closed', 'fact': 'fact_saved'}[event_type]))


def encode_json(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode('utf-8')


def encode_batch(source_node, events):
    return encode_json({'schema_version': 1, 'source_node': source_node, 'events': events})


class RedirectBlockedError(Exception):
    pass


class NoRedirectHandler(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if fp is not None:
            fp.close()
        raise RedirectBlockedError(code)


@dataclass(frozen=True)
class TodoSinkDeliveryResult:
    ok: bool = False
    retryable: bool = False
    error: str = ''
    http_status: int | None = None
    accepted: int = 0
    upserted: int = 0
    closed: int = 0
    facts_saved: int = 0
    ignored_stale: int = 0
    rejected_unsafe: int = 0
    results: list[dict] = field(default_factory=list)

    @property
    def results_by_id(self):
        return {item['event_id']: item for item in self.results}


def _endpoint_scheme(endpoint):
    if not isinstance(endpoint, str) or any(
        char.isspace() or category(char) == 'Cc' or char in '\\#' for char in endpoint
    ):
        return None
    try:
        parsed = urlsplit(endpoint)
        if (parsed.scheme in ('http', 'https') and parsed.hostname
                and parsed.username is None and parsed.password is None
                and '%' not in parsed.netloc and parsed.port != 0):
            return parsed.scheme
    except ValueError:
        pass
    return None


def _parse_response(raw, events):
    if len(raw) > MAX_BYTES:
        raise ValueError
    response = json.loads(raw)
    if not isinstance(response, dict) or response.get('ok') is not True:
        raise ValueError
    data = response.get('data')
    if not isinstance(data, dict):
        raise ValueError
    counters = {name: data.get(name) for name in COUNTERS}
    if 'facts_saved' not in data and not any(event.get('event_type') == 'fact' for event in events):
        counters['facts_saved'] = 0
    if any(type(count) is not int or count < 0 for count in counters.values()):
        raise ValueError

    expected = {event['event_id']: event for event in events}
    results = data.get('results')
    if not isinstance(results, list) or len(results) != len(events):
        raise ValueError
    matched = []
    for item in results:
        if not isinstance(item, dict):
            raise ValueError
        event_id = item.get('event_id')
        key = item.get('canonical_key')
        outcome = item.get('outcome')
        if (not isinstance(event_id, str) or not event_id or not isinstance(key, str) or not key
                or not isinstance(outcome, str) or outcome not in OUTCOMES):
            raise ValueError
        event = expected.pop(event_id, None)
        if (event is None or event['canonical_key'] != key
                or not outcome_matches_event_type(event.get('event_type'), outcome)):
            raise ValueError
        matched.append({'event_id': event_id, 'canonical_key': key, 'outcome': outcome})
    return TodoSinkDeliveryResult(ok=True, http_status=200, results=matched, **counters)


def post_tower_events(endpoint, token, source_node, events, *, timeout=4.5, max_bytes=MAX_BYTES):
    """Send one batch. Return only local error text, never server bodies or exception text."""
    def failure(message, *, retryable=False, status=None):
        if isinstance(token, str) and token:
            message = message.replace(token, '[REDACTED]')
        return TodoSinkDeliveryResult(retryable=retryable, error=message, http_status=status)

    scheme = _endpoint_scheme(endpoint)
    if scheme is None:
        return failure('Invalid Todo sink URL')
    if (not isinstance(token, str) or not token.strip()
            or any(category(char) == 'Cc' or ord(char) > 255 for char in token)):
        return failure('Invalid ingest token', retryable=True)
    if (not isinstance(source_node, str) or source_node not in NODES
            or not isinstance(events, (list, tuple)) or not 1 <= len(events) <= MAX_EVENTS
            or not all(isinstance(item, dict) for item in events)):
        return failure('Invalid Todo event batch')

    try:
        timeout = float(timeout)
        if isnan(timeout):
            return failure('Invalid Todo sink timeout')
        timeout = min(max(timeout, 0.1), 5.0)
        body = encode_batch(source_node, events)
        if len(body) > min(max_bytes, MAX_BYTES):
            return failure('Todo event batch exceeds byte limit')
        req = request.Request(endpoint, data=body, method='POST', headers={
            'X-Focus-Ingest-Token': token,
            'Content-Type': 'application/json',
        })
    except (TypeError, ValueError, OverflowError, RecursionError):
        return failure('Invalid Todo event request')

    deadline = monotonic() + timeout
    handler = _DeadlineHTTPSHandler(deadline) if scheme == 'https' else _DeadlineHTTPHandler(deadline)
    opener = request.build_opener(request.ProxyHandler({}), NoRedirectHandler(), handler)
    try:
        with opener.open(req, timeout=timeout) as response:
            if response.status != 200:
                return failure('Expected HTTP 200 from Todo sink', status=response.status)
            raw = response.read(MAX_BYTES + 1)
            if len(raw) <= MAX_BYTES and response.length:
                return failure('Incomplete Todo sink response', retryable=True, status=200)
    except RedirectBlockedError as exc:
        return failure('Todo sink redirect blocked', retryable=True, status=exc.args[0])
    except error.HTTPError as exc:
        exc.close()
        status = exc.code
        if 300 <= status < 400:
            return failure('Todo sink redirect blocked', retryable=True, status=status)
        return failure(f'Todo sink HTTP {status}', status=status,
                       retryable=status in (401, 403, 429) or 500 <= status < 600)
    except (OSError, HTTPException):
        return failure('Todo sink network request failed', retryable=True)
    except (ValueError, TypeError):
        return failure('Invalid Todo sink request or response')

    try:
        return _parse_response(raw, events)
    except (KeyError, TypeError, ValueError, RecursionError):
        return failure('Invalid Todo sink response format', status=200)


MAX_CHECKPOINTS = 50
CHECKPOINT_SUCCESS_OUTCOMES = frozenset({
    'saved', 'upserted', 'stored', 'accepted', 'ok', 'restricted_saved', 'saved_restricted',
})
CHECKPOINT_STALE_OUTCOMES = frozenset({'ignored_stale', 'stale'})
CHECKPOINT_REJECTED_OUTCOMES = frozenset({'rejected_unsafe', 'rejected_integrity', 'rejected_invalid'})
CHECKPOINT_OUTCOMES = (CHECKPOINT_SUCCESS_OUTCOMES | CHECKPOINT_STALE_OUTCOMES
                       | CHECKPOINT_REJECTED_OUTCOMES)


def encode_checkpoint_batch(source_node, checkpoints):
    return encode_json({'schema_version': 1, 'source_node': source_node, 'checkpoints': checkpoints})


@dataclass(frozen=True)
class CheckpointDeliveryResult:
    ok: bool = False
    retryable: bool = False
    error: str = ''
    http_status: int | None = None
    accepted: int = 0
    saved: int = 0
    ignored_stale: int = 0
    rejected: int = 0
    results: list[dict] = field(default_factory=list)

    @property
    def results_by_key(self):
        return {(item['node'], item['session_id']): item for item in self.results}


def _parse_checkpoint_response(raw, source_node, checkpoints):
    if len(raw) > MAX_BYTES:
        raise ValueError
    response = json.loads(raw)
    if not isinstance(response, dict) or response.get('ok') is not True:
        raise ValueError
    data = response.get('data')
    if not isinstance(data, dict):
        raise ValueError
    results = data.get('results')
    if not isinstance(results, list) or len(results) != len(checkpoints):
        raise ValueError
    expected = {item['session_id']: item for item in checkpoints}
    matched = []
    counts = dict.fromkeys(('accepted', 'saved', 'ignored_stale', 'rejected'), 0)
    for item in results:
        if not isinstance(item, dict):
            raise ValueError
        session_id = item.get('session_id')
        if not isinstance(session_id, str):
            raise ValueError
        sent = expected.pop(session_id, None)
        outcome = item.get('outcome') or item.get('status')
        if (sent is None or item.get('node', source_node) != source_node
                or ('checkpoint_version' in item and
                    (type(item['checkpoint_version']) is not int or
                     item['checkpoint_version'] != sent['checkpoint_version']))
                or not isinstance(outcome, str) or outcome not in CHECKPOINT_OUTCOMES):
            raise ValueError
        matched.append({'node': source_node, 'session_id': session_id,
                        'checkpoint_version': sent['checkpoint_version'], 'outcome': outcome})
        if outcome in CHECKPOINT_SUCCESS_OUTCOMES:
            counts['saved'] += 1
            counts['accepted'] += 1
        elif outcome in CHECKPOINT_STALE_OUTCOMES:
            counts['ignored_stale'] += 1
        else:
            counts['rejected'] += 1
    return CheckpointDeliveryResult(ok=True, http_status=200, results=matched, **counts)


def post_tower_checkpoints(endpoint, token, source_node, checkpoints, *, timeout=4.5,
                           max_bytes=MAX_BYTES) -> CheckpointDeliveryResult:
    """Independent checkpoint transport; never expose remote bodies or credentials."""
    def failure(message, *, retryable=False, status=None):
        if isinstance(token, str) and token:
            message = message.replace(token, '[REDACTED]')
        return CheckpointDeliveryResult(retryable=retryable, error=message, http_status=status)

    scheme = _endpoint_scheme(endpoint)
    if scheme is None:
        return failure('Invalid checkpoint sink URL')
    if (not isinstance(token, str) or not token.strip()
            or any(category(char) == 'Cc' or ord(char) > 255 for char in token)):
        return failure('Invalid ingest token', retryable=True)
    if (not isinstance(source_node, str) or source_node not in NODES
            or not isinstance(checkpoints, (list, tuple))
            or not 1 <= len(checkpoints) <= MAX_CHECKPOINTS
            or not all(isinstance(item, dict) and item.get('node') == source_node
                       and isinstance(item.get('session_id'), str) and item['session_id']
                       and type(item.get('checkpoint_version')) is int
                       and item['checkpoint_version'] >= 1 for item in checkpoints)
            or len({item['session_id'] for item in checkpoints}) != len(checkpoints)):
        return failure('Invalid checkpoint batch')
    try:
        timeout = float(timeout)
        if isnan(timeout):
            return failure('Invalid checkpoint sink timeout')
        timeout = min(max(timeout, 0.1), 5.0)
        body = encode_checkpoint_batch(source_node, checkpoints)
        if len(body) > min(max_bytes, MAX_BYTES):
            return failure('Checkpoint batch exceeds byte limit')
        req = request.Request(endpoint, data=body, method='POST', headers={
            'X-Focus-Ingest-Token': token, 'Content-Type': 'application/json',
        })
    except (TypeError, ValueError, OverflowError, RecursionError):
        return failure('Invalid checkpoint request')
    deadline = monotonic() + timeout
    handler = _DeadlineHTTPSHandler(deadline) if scheme == 'https' else _DeadlineHTTPHandler(deadline)
    opener = request.build_opener(request.ProxyHandler({}), NoRedirectHandler(), handler)
    try:
        with opener.open(req, timeout=timeout) as response:
            if response.status != 200:
                status = response.status
                return failure('Expected HTTP 200 from checkpoint sink', status=status,
                               retryable=status in (401, 403, 429) or 300 <= status < 400
                               or 500 <= status < 600)
            raw = response.read(MAX_BYTES + 1)
            if len(raw) <= MAX_BYTES and response.length:
                return failure('Incomplete checkpoint sink response', retryable=True, status=200)
    except RedirectBlockedError as exc:
        return failure('Checkpoint sink redirect blocked', retryable=True, status=exc.args[0])
    except error.HTTPError as exc:
        status = exc.code
        exc.close()
        if 300 <= status < 400:
            return failure('Checkpoint sink redirect blocked', retryable=True, status=status)
        return failure(f'Checkpoint sink HTTP {status}', status=status,
                       retryable=status in (401, 403, 429) or 500 <= status < 600)
    except (OSError, HTTPException):
        return failure('Checkpoint sink network request failed', retryable=True)
    except (ValueError, TypeError):
        return failure('Invalid checkpoint request or response')
    try:
        return _parse_checkpoint_response(raw, source_node, checkpoints)
    except (KeyError, TypeError, ValueError, RecursionError):
        return failure('Invalid checkpoint sink response format', status=200)
