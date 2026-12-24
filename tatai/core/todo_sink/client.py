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
