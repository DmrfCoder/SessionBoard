"""Cross-machine node resolution, direct-node 0600 config, and controlled HTTP proxy helpers.

Supports:
- Namespaced session references: <node>:<uuid> (e.g. mac:<uuid>, devbox:<uuid>).
- Optional lightweight loopback/tunnel direct nodes in <DATA_DIR>/direct-nodes.json (mode 0600)
  so DevBox <-> Mac can communicate via SSH reverse tunnel + X-Board-Token without depending
  on an external public relay.
- Fallback to already-bound multi-computer E2EE peers in PeerHub (matched by alias, slug,
  agent_name, or agent_id).
- Deterministic peer_offline (HTTP 503) responses when a target node is unreachable/offline.
"""

from contextlib import closing
import http.client
import json
import os
from pathlib import Path
import re
import socket
import ssl
import stat
import time
from urllib.parse import urlencode, urlsplit

from tatai import paths
from tatai.remote.peer_hub import PeerError

DIRECT_NODES_FILENAME = 'direct-nodes.json'
NODE_ALIAS_RE = re.compile(r'^[a-z0-9][a-z0-9_-]{0,63}$')
UUID_RE = re.compile(r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$')
DEFAULT_HEALTH_TIMEOUT = 1.2
MAX_DIRECT_NODES_BYTES = 256 * 1024
MAX_PROXY_RESPONSE_BYTES = 8 * 1024 * 1024
CONTROLLED_FOLLOWUP_KEYS = frozenset({
    'prompt',
    'model',
    'effort',
    'client_request_id',
    'image_ids',
    'referenced_sessions',
    'quote',
    'mode',
    'confirm_before',
    'input_origin',
    'output_carrier',
})
ALLOWED_MESSAGE_QUERY_KEYS = frozenset({
    'ws', 'max_delta', 'tail_fallback', 'before', 'limit',
    'include_meta',
    'final_only',
    'tail',
    'since',
    'resolve_alias',
    'rev',
    'stamp',
    'pv',
})


class NodeOfflineError(RuntimeError):
    """Raised when a target node is unreachable, offline, or unconfigured."""

    def __init__(self, node, reason, *, latency_ms=None, status=503, error_code='peer_offline'):
        super().__init__(reason)
        self.node = node
        self.reason = str(reason or 'target node unreachable')[:240]
        self.latency_ms = latency_ms
        self.status = status
        self.error_code = error_code

    def to_payload(self, *, include_online=False):
        payload = {
            'ok': False,
            'error_code': self.error_code,
            'node': self.node,
            'reason': self.reason,
        }
        if include_online:
            payload['online'] = False
        if self.latency_ms is not None:
            payload['latency_ms'] = round(float(self.latency_ms), 2)
        return payload


def normalize_node_alias(raw):
    if not isinstance(raw, str):
        raise ValueError('invalid node alias')
    cleaned = raw.strip().lower()
    if not NODE_ALIAS_RE.fullmatch(cleaned):
        raise ValueError('invalid node alias')
    return cleaned


def parse_namespaced_session(raw):
    """Parse <uuid> or <node>:<uuid> into (node_or_none, uuid_lower)."""
    if not isinstance(raw, str):
        raise ValueError('invalid session id')
    text = raw.strip()
    if ':' in text:
        node_raw, sid_raw = text.split(':', 1)
        node = normalize_node_alias(node_raw)
        sid = sid_raw.strip().lower()
        if not UUID_RE.fullmatch(sid):
            raise ValueError('invalid session id')
        return node, sid
    sid = text.lower()
    if not UUID_RE.fullmatch(sid):
        raise ValueError('invalid session id')
    return None, sid


def local_node_aliases():
    aliases = {'local'}
    for key in ('BOARD_NODE_ALIAS', 'TOWER_NODE_ALIAS'):
        val = (os.environ.get(key) or '').strip().lower()
        if val and NODE_ALIAS_RE.fullmatch(val):
            aliases.add(val)
    return aliases


def _read_strict_0600_file(path, *, max_bytes):
    """Open a regular, non-symlink, uid-owned, 0600 file safely."""
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_CLOEXEC', 0)
    try:
        fd = os.open(str(path), flags)
    except FileNotFoundError:
        return None, None
    except OSError as exc:
        return None, f'unreadable file: {exc}'
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            return None, 'must be a regular file'
        if info.st_uid != os.getuid():
            return None, 'file owner mismatch'
        if stat.S_IMODE(info.st_mode) != 0o600:
            return None, 'file permissions must be 0600'
        if info.st_size > max_bytes:
            return None, 'file exceeds size limit'
        with os.fdopen(fd, 'rb') as handle:
            fd = -1
            return handle.read(max_bytes + 1), None
    finally:
        if fd >= 0:
            os.close(fd)


def _validate_base_url(raw):
    if not isinstance(raw, str):
        return None
    text = raw.strip().rstrip('/')
    if not text or len(text) > 256:
        return None
    parts = urlsplit(text)
    if parts.scheme not in {'http', 'https'} or not parts.hostname:
        return None
    if parts.username is not None or parts.password is not None:
        return None
    if parts.query or parts.fragment:
        return None
    try:
        port = parts.port
    except ValueError:
        return None
    if port is not None and not (1 <= port <= 65535):
        return None
    base_path = parts.path.rstrip('/')
    return {
        'url': text,
        'scheme': parts.scheme,
        'host': parts.hostname,
        'port': port or (443 if parts.scheme == 'https' else 80),
        'base_path': base_path,
    }


def _validate_token_text(raw):
    if not isinstance(raw, str):
        return None
    token = raw.strip()
    if not token or len(token) > 1024 or any(not 33 <= ord(c) <= 126 for c in token):
        return None
    return token


def load_direct_nodes(data_dir=None):
    """Load validated direct node entries from <data_dir>/direct-nodes.json (mode 0600)."""
    base = Path(data_dir) if data_dir is not None else paths.DATA_DIR
    cfg_path = base / DIRECT_NODES_FILENAME
    raw_bytes, err = _read_strict_0600_file(cfg_path, max_bytes=MAX_DIRECT_NODES_BYTES)
    if err is not None or raw_bytes is None:
        return {}
    try:
        parsed = json.loads(raw_bytes.decode('utf-8'))
    except (UnicodeError, ValueError):
        return {}

    raw_items = []
    if isinstance(parsed, dict) and isinstance(parsed.get('nodes'), list):
        raw_items = parsed['nodes']
    elif isinstance(parsed, list):
        raw_items = parsed
    elif isinstance(parsed, dict):
        for key, value in parsed.items():
            if isinstance(value, dict):
                raw_items.append({'alias': key, **value})

    nodes = {}
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        try:
            alias = normalize_node_alias(item.get('alias'))
        except ValueError:
            continue
        endpoint = _validate_base_url(item.get('base_url'))
        if endpoint is None:
            continue
        entry = {
            'alias': alias,
            'base_url': endpoint['url'],
            'endpoint': endpoint,
            'token': _validate_token_text(item.get('token')),
            'token_file': str(item.get('token_file')).strip() if isinstance(item.get('token_file'), str) and item.get('token_file').strip() else None,
        }
        timeout = item.get('timeout')
        if type(timeout) in (int, float) and 0.1 <= float(timeout) <= 30.0:
            entry['timeout'] = float(timeout)
        nodes[alias] = entry
    return nodes


def _resolve_direct_token(node_entry):
    token_file = node_entry.get('token_file')
    if token_file:
        path = Path(token_file).expanduser()
        raw, err = _read_strict_0600_file(path, max_bytes=1025)
        if err is not None or raw is None:
            return None, err or 'token_file missing'
        try:
            token = _validate_token_text(raw.decode('ascii'))
        except UnicodeError:
            return None, 'token_file invalid encoding'
        if not token:
            return None, 'token_file invalid content'
        return token, None
    token = node_entry.get('token')
    if token:
        return token, None
    return None, 'missing node token'


def _direct_http_request(node_entry, method, path, *, body=None, timeout=5.0):
    """Send an authenticated request directly to a configured loopback/tunnel node without redirects or proxies."""
    ep = node_entry['endpoint']
    token, token_err = _resolve_direct_token(node_entry)
    if not token:
        raise NodeOfflineError(node_entry['alias'], f'direct node auth unavailable: {token_err}')

    headers = {'X-Board-Token': token}
    encoded_body = None
    if body is not None:
        encoded_body = json.dumps(body, ensure_ascii=False, allow_nan=False).encode('utf-8')
        headers['Content-Type'] = 'application/json'

    target_path = (ep['base_path'] + path) if ep['base_path'] else path
    started = time.monotonic()
    try:
        if ep['scheme'] == 'https':
            ctx = ssl.create_default_context()
            conn = http.client.HTTPSConnection(ep['host'], ep['port'], timeout=timeout, context=ctx)
        else:
            conn = http.client.HTTPConnection(ep['host'], ep['port'], timeout=timeout)
        with closing(conn):
            conn.request(method, target_path, body=encoded_body, headers=headers)
            with closing(conn.getresponse()) as response:
                raw = response.read(MAX_PROXY_RESPONSE_BYTES + 1)
                latency_ms = (time.monotonic() - started) * 1000.0
                if len(raw) > MAX_PROXY_RESPONSE_BYTES:
                    raise NodeOfflineError(node_entry['alias'], 'response too large', latency_ms=latency_ms)
                return response.status, raw, latency_ms
    except NodeOfflineError:
        raise
    except (OSError, socket.timeout, TimeoutError, http.client.HTTPException, ssl.SSLError) as exc:
        latency_ms = (time.monotonic() - started) * 1000.0
        raise NodeOfflineError(node_entry['alias'], f'direct node unreachable: {exc}', latency_ms=latency_ms) from exc


def _find_peer_agent_id(server, node_alias):
    hub_fn = getattr(server, 'peer_hub', None)
    if not callable(hub_fn):
        return None, None
    hub = hub_fn()
    if hub is None:
        return None, None
    try:
        peers = hub.list_peers()
    except Exception:
        return hub, None
    target = node_alias.lower()
    for peer in peers:
        if not isinstance(peer, dict):
            continue
        candidates = (
            peer.get('alias'),
            peer.get('slug'),
            peer.get('name'),
            peer.get('agentName'),
            peer.get('id'),
        )
        for cand in candidates:
            if isinstance(cand, str) and cand.strip().lower() == target:
                return hub, peer.get('id')
    return hub, None


def resolve_node_target(server, node_alias, *, data_dir=None):
    """Resolve node_alias to ('local', None), ('direct', entry), or ('peer', (hub, agent_id))."""
    alias = normalize_node_alias(node_alias)
    if alias in local_node_aliases():
        return 'local', None
    direct = load_direct_nodes(data_dir=data_dir).get(alias)
    if direct is not None:
        return 'direct', direct
    hub, agent_id = _find_peer_agent_id(server, alias)
    if hub is not None and agent_id:
        return 'peer', (hub, agent_id)
    raise NodeOfflineError(alias, 'node not configured or offline')


def probe_node_health(server, node_alias, *, timeout=DEFAULT_HEALTH_TIMEOUT, data_dir=None):
    """Fast online probe for GET /api/nodes/<node>/health (default timeout <= 1.2s)."""
    alias = normalize_node_alias(node_alias)
    bounded_timeout = max(0.1, min(5.0, float(timeout)))
    kind, target = resolve_node_target(server, alias, data_dir=data_dir)
    if kind == 'local':
        return {
            'ok': True,
            'node': alias,
            'online': True,
            'latency_ms': 0.0,
            'transport': 'local',
        }
    if kind == 'direct':
        probe_timeout = min(bounded_timeout, target.get('timeout', bounded_timeout))
        status, raw, latency_ms = _direct_http_request(target, 'GET', '/health', timeout=probe_timeout)
        if status != 200:
            raise NodeOfflineError(alias, f'direct health returned HTTP {status}', latency_ms=latency_ms)
        try:
            data = json.loads(raw.decode('utf-8'))
        except (UnicodeError, ValueError) as exc:
            raise NodeOfflineError(alias, 'direct health returned invalid JSON', latency_ms=latency_ms) from exc
        healthy_body = isinstance(data, dict) and (
            data.get('ok') is True
            or (bool(data.get('service')) and isinstance(data.get('pid'), int) and not isinstance(data.get('pid'), bool))
        )
        if not healthy_body:
            raise NodeOfflineError(alias, 'direct health not ok', latency_ms=latency_ms)
        return {
            'ok': True,
            'node': alias,
            'online': True,
            'latency_ms': round(latency_ms, 2),
            'transport': 'direct',
        }

    hub, agent_id = target
    started = time.monotonic()
    try:
        status, _headers, _body = hub.proxy_http(agent_id, 'GET', '/api/summary', timeout=bounded_timeout)
    except PeerError as exc:
        latency_ms = (time.monotonic() - started) * 1000.0
        raise NodeOfflineError(alias, str(exc), latency_ms=latency_ms) from exc
    except Exception as exc:
        latency_ms = (time.monotonic() - started) * 1000.0
        raise NodeOfflineError(alias, f'peer probe failed: {exc}', latency_ms=latency_ms) from exc
    latency_ms = (time.monotonic() - started) * 1000.0
    if status != 200:
        raise NodeOfflineError(alias, f'peer probe returned HTTP {status}', latency_ms=latency_ms)
    return {
        'ok': True,
        'node': alias,
        'online': True,
        'latency_ms': round(latency_ms, 2),
        'transport': 'peer_relay',
    }


def _decode_json_body(node_alias, status, raw, *, latency_ms=None):
    try:
        parsed = json.loads(raw.decode('utf-8'))
    except (UnicodeError, ValueError) as exc:
        raise NodeOfflineError(node_alias, f'invalid JSON from node (HTTP {status})', latency_ms=latency_ms) from exc
    if not isinstance(parsed, dict):
        raise NodeOfflineError(node_alias, f'non-object JSON from node (HTTP {status})', latency_ms=latency_ms)
    return parsed


def sanitize_message_query(query_params):
    clean = []
    for key, values in (query_params or {}).items():
        if key not in ALLOWED_MESSAGE_QUERY_KEYS or not values:
            continue
        clean.append((key, str(values[0])))
    return urlencode(clean)


def sanitize_controlled_followup_payload(raw_payload):
    if not isinstance(raw_payload, dict):
        raise ValueError('followup payload must be a JSON object')
    filtered = {key: raw_payload[key] for key in CONTROLLED_FOLLOWUP_KEYS if key in raw_payload}
    prompt = filtered.get('prompt')
    image_ids = filtered.get('image_ids')
    has_prompt = isinstance(prompt, str) and bool(prompt.strip())
    has_images = isinstance(image_ids, list) and len(image_ids) > 0
    if not has_prompt and not has_images:
        raise ValueError('prompt or image_ids required')
    return filtered


def proxy_node_messages(server, node_alias, session_id, *, query_params=None, timeout=15.0, data_dir=None):
    """Read-only fetch of messages & metadata from a remote/direct node."""
    alias = normalize_node_alias(node_alias)
    sid = str(session_id or '').strip().lower()
    if not UUID_RE.fullmatch(sid):
        raise ValueError('invalid session id')
    qs = sanitize_message_query(query_params)
    target_path = f'/api/sessions/{sid}/messages' + (f'?{qs}' if qs else '')
    kind, target = resolve_node_target(server, alias, data_dir=data_dir)
    if kind == 'local':
        return None, None
    if kind == 'direct':
        status, raw, latency_ms = _direct_http_request(
            target, 'GET', target_path, timeout=min(float(timeout), target.get('timeout', float(timeout))),
        )
        data = _decode_json_body(alias, status, raw, latency_ms=latency_ms)
    else:
        hub, agent_id = target
        started = time.monotonic()
        try:
            status, _headers, raw = hub.proxy_http(agent_id, 'GET', target_path, timeout=float(timeout))
        except PeerError as exc:
            raise NodeOfflineError(alias, str(exc), latency_ms=(time.monotonic() - started) * 1000.0) from exc
        except Exception as exc:
            raise NodeOfflineError(alias, f'peer read failed: {exc}', latency_ms=(time.monotonic() - started) * 1000.0) from exc
        data = _decode_json_body(alias, status, raw, latency_ms=(time.monotonic() - started) * 1000.0)

    if status == 200:
        data['node'] = alias
        data['namespaced_session_id'] = f'{alias}:{sid}'
        if isinstance(data.get('session_meta'), dict):
            data['session_meta']['node'] = alias
            data['session_meta']['namespaced_session_id'] = f'{alias}:{sid}'
    return status, data


def proxy_node_followup(server, node_alias, session_id, raw_payload, *, timeout=15.0, data_dir=None):
    """Controlled cross-node follow-up dispatch (X-Board-Token / E2EE peer, no outbound business messaging)."""
    alias = normalize_node_alias(node_alias)
    sid = str(session_id or '').strip().lower()
    if not UUID_RE.fullmatch(sid):
        raise ValueError('invalid session id')
    payload = sanitize_controlled_followup_payload(raw_payload)
    payload['input_origin'] = 'bridge_api'
    target_path = f'/api/sessions/{sid}/followup'
    kind, target = resolve_node_target(server, alias, data_dir=data_dir)
    if kind == 'local':
        return None, None
    if kind == 'direct':
        status, raw, latency_ms = _direct_http_request(
            target, 'POST', target_path, body=payload,
            timeout=min(float(timeout), target.get('timeout', float(timeout))),
        )
        data = _decode_json_body(alias, status, raw, latency_ms=latency_ms)
    else:
        hub, agent_id = target
        started = time.monotonic()
        encoded = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode('utf-8')
        try:
            status, _headers, raw = hub.proxy_http(
                agent_id, 'POST', target_path,
                headers=[('content-type', 'application/json')],
                body=encoded,
                timeout=float(timeout),
            )
        except PeerError as exc:
            raise NodeOfflineError(alias, str(exc), latency_ms=(time.monotonic() - started) * 1000.0) from exc
        except Exception as exc:
            raise NodeOfflineError(alias, f'peer followup failed: {exc}', latency_ms=(time.monotonic() - started) * 1000.0) from exc
        data = _decode_json_body(alias, status, raw, latency_ms=(time.monotonic() - started) * 1000.0)

    if 200 <= status < 300:
        data['node'] = alias
        data['namespaced_session_id'] = f'{alias}:{sid}'
    return status, data


def _proxy_node_json(server, node_alias, method, target_path, *, payload=None, session_id=None,
                     timeout=15.0, data_dir=None):
    alias = normalize_node_alias(node_alias)
    kind, target = resolve_node_target(server, alias, data_dir=data_dir)
    if kind == 'local':
        return None, None
    if kind == 'direct':
        status, raw, latency = _direct_http_request(target, method, target_path, body=payload,
            timeout=min(float(timeout), target.get('timeout', float(timeout))))
    else:
        hub, agent_id = target
        started = time.monotonic()
        try:
            status, _headers, raw = hub.proxy_http(agent_id, method, target_path,
                headers=[('content-type', 'application/json')] if payload is not None else [],
                body=json.dumps(payload, ensure_ascii=False, allow_nan=False).encode('utf-8') if payload is not None else b'',
                timeout=float(timeout))
        except Exception as exc:
            raise NodeOfflineError(alias, str(exc), latency_ms=(time.monotonic() - started) * 1000) from exc
        latency = (time.monotonic() - started) * 1000
    data = _decode_json_body(alias, status, raw, latency_ms=latency)
    if 200 <= status < 300:
        data['node'] = alias
        if session_id:
            data['namespaced_session_id'] = f'{alias}:{session_id}'
    return status, data


def _controlled_query(query_params, allowed):
    pairs = []
    for key, values in (query_params or {}).items():
        if key not in allowed or not isinstance(values, (list, tuple)) or len(values) != 1:
            raise ValueError('invalid query parameter')
        pairs.append((key, values[0]))
    return urlencode(pairs)


def proxy_node_approvals_list(server, node_alias, *, query_params=None, timeout=15.0, data_dir=None):
    qs = _controlled_query(query_params, {'session_id', 'state'})
    sid = (query_params or {}).get('session_id', [None])[0]
    if sid is not None and (not isinstance(sid, str) or not UUID_RE.fullmatch(sid)):
        raise ValueError('invalid session id')
    return _proxy_node_json(server, node_alias, 'GET', '/api/approvals' + ('?' + qs if qs else ''),
                            session_id=sid, timeout=timeout, data_dir=data_dir)


def proxy_node_approval_detail(server, node_alias, ticket_id, *, timeout=15.0, data_dir=None):
    if not isinstance(ticket_id, str) or not re.fullmatch(r'apr_[0-9a-f]{32}', ticket_id):
        raise ValueError('invalid ticket id')
    status, data = _proxy_node_json(server, node_alias, 'GET', '/api/approvals/' + ticket_id,
                                   timeout=timeout, data_dir=data_dir)
    if status is not None and 200 <= status < 300 and data.get('session_id'):
        data['namespaced_session_id'] = f"{data['node']}:{data['session_id']}"
    return status, data


def proxy_node_approval_create(server, node_alias, raw_payload, *, timeout=15.0, data_dir=None):
    if not isinstance(raw_payload, dict):
        raise ValueError('payload must be a JSON object')
    payload = {k: raw_payload[k] for k in ('session_id', 'title', 'summary', 'options', 'metadata', 'expires_sec', 'turn_id')
               if k in raw_payload}
    sid = payload.get('session_id')
    if not isinstance(sid, str) or not UUID_RE.fullmatch(sid.lower()):
        raise ValueError('invalid session id')
    payload['session_id'] = sid = sid.lower()
    return _proxy_node_json(server, node_alias, 'POST', '/api/approvals', payload=payload,
                            session_id=sid, timeout=timeout, data_dir=data_dir)


def proxy_node_human_inputs(server, node_alias, session_id, *, query_params=None, timeout=15.0, data_dir=None):
    from tatai.core.human_inputs import EVENT_ID_RE
    if not isinstance(session_id, str) or not UUID_RE.fullmatch(session_id.lower()):
        raise ValueError('invalid session id')
    sid = session_id.lower()
    qs = _controlled_query(query_params, {'after_event_id', 'limit'})
    query = query_params or {}
    if query.get('after_event_id', [''])[0] and not EVENT_ID_RE.fullmatch(query['after_event_id'][0]):
        raise ValueError('invalid cursor')
    if 'limit' in query:
        value = query['limit'][0]
        if not value.isascii() or not value.isdigit() or not 1 <= int(value) <= 1000:
            raise ValueError('invalid limit')
    return _proxy_node_json(server, node_alias, 'GET', f'/api/sessions/{sid}/human-inputs' + ('?' + qs if qs else ''),
                            session_id=sid, timeout=timeout, data_dir=data_dir)


def proxy_node_approval_decide(server, node_alias, ticket_id, raw_payload, *, timeout=15.0, data_dir=None):
    if not isinstance(ticket_id, str) or not re.fullmatch(r'apr_[0-9a-f]{32}', ticket_id):
        raise ValueError('invalid ticket id')
    if not isinstance(raw_payload, dict):
        raise ValueError('invalid decision payload')
    return _proxy_node_json(server, node_alias, 'POST', '/api/approvals/' + ticket_id + '/decide',
                            payload=raw_payload, timeout=timeout, data_dir=data_dir)


def proxy_node_approval_sync(server, node_alias, ticket_id, raw_payload, *, timeout=15.0, data_dir=None):
    if not isinstance(ticket_id, str) or not re.fullmatch(r'apr_[0-9a-f]{32}', ticket_id):
        raise ValueError('invalid ticket id')
    if not isinstance(raw_payload, dict):
        raise ValueError('invalid sync payload')
    sid = raw_payload.get('session_id')
    if not isinstance(sid, str) or not UUID_RE.fullmatch(sid.lower()):
        raise ValueError('invalid session id')
    payload = dict(raw_payload)
    payload['session_id'] = sid = sid.lower()
    return _proxy_node_json(server, node_alias, 'POST', '/api/approvals/' + ticket_id + '/sync',
                            payload=payload, session_id=sid, timeout=timeout, data_dir=data_dir)
