"""Best-effort fail-open HTTP bridge to the local LarkAI Problem Archive backend.

Zero external dependencies (Python stdlib only). All requests are strictly loopback-only,
short-timeout (`0.8s`), authenticated via `~/.codex/session-board/token` (`X-Board-Token`),
and guaranteed fail-open so orchestration never fails or stalls if LarkAI is absent.
"""
import json
import os
from pathlib import Path
from urllib import error as urllib_error
from urllib import request as urllib_request
from urllib.parse import urlsplit

DEFAULT_BACKEND_URL = 'http://127.0.0.1:50541'
DEFAULT_TIMEOUT = 0.8
_TRUTHY = frozenset({'1', 'true', 'yes', 'on'})
_LOOPBACK_HOSTS = frozenset({'127.0.0.1', 'localhost', '::1'})
_RUNBOOK_NOTE_LIMIT = 768
_RUNBOOK_TOTAL_LIMIT = 4096


def _is_disabled():
    return str(os.environ.get('LARKAI_BRIDGE_DISABLED') or '').strip().lower() in _TRUTHY


def _backend_url():
    raw = str(os.environ.get('LARKAI_BACKEND_URL') or '').strip().rstrip('/')
    return raw or DEFAULT_BACKEND_URL


def _data_dir():
    raw = str(os.environ.get('LARKAI_DATA_DIR') or '').strip()
    if raw:
        return Path(raw).expanduser()
    return Path.home() / '.codex' / 'session-board'


def _read_token():
    """Read local LarkAI backend auth token; return None if unavailable."""
    try:
        token = (_data_dir() / 'token').read_text(encoding='utf-8').strip()
    except (OSError, UnicodeError, ValueError):
        return None
    return token or None


class _NoRedirect(urllib_request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Never forward a local token or payload to a redirect destination.
        return None


def _post_json(path, payload, timeout=DEFAULT_TIMEOUT, *, disabled=None):
    """POST JSON to local LarkAI backend with strict fail-open semantics."""
    if disabled is None:
        disabled = _is_disabled()
    if disabled:
        return None
    token = _read_token()
    if not token:
        return None
    base = _backend_url()
    try:
        parsed = urlsplit(base)
    except ValueError:
        return None
    if parsed.scheme not in {'http', 'https'} or not parsed.netloc:
        return None
    if (parsed.hostname or '').lower() not in _LOOPBACK_HOSTS:
        return None
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        return None
    if not isinstance(payload, dict):
        return None

    route = path if str(path).startswith('/') else '/' + str(path)
    url = base + route
    try:
        body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
        req = urllib_request.Request(
            url,
            data=body,
            method='POST',
            headers={
                'Content-Type': 'application/json',
                'X-Board-Token': token,
                'Host': parsed.netloc,
            },
        )
        opener = urllib_request.build_opener(urllib_request.ProxyHandler({}), _NoRedirect())
        eff_timeout = max(0.05, float(timeout))
        with opener.open(req, timeout=eff_timeout) as resp:
            raw = resp.read(1024 * 1024 + 1)
        if not raw or len(raw) > 1024 * 1024:
            return None
        data = json.loads(raw.decode('utf-8'))
        return data if isinstance(data, dict) else None
    except urllib_error.HTTPError as exc:
        exc.close()
        return None
    except (urllib_error.URLError, OSError, TimeoutError, ValueError, TypeError):
        return None
    except Exception:
        return None


def notify_worker_delegation(
    worker_session_id,
    *,
    root_session_id,
    role_spec,
    archive_mode,
    host='',
    model='',
    harness='auto',
    team_mode='dynamic',
    workspace='',
    timeout=DEFAULT_TIMEOUT,
):
    """Register an orchestrated worker session's delegation & archive policy with LarkAI."""
    wsid = str(worker_session_id or '').strip()
    rsid = str(root_session_id or '').strip()
    if not wsid or not rsid:
        return None
    role = role_spec if isinstance(role_spec, dict) else {}
    payload = {
        'v': 1,
        'session_id': wsid,
        'worker_session_id': wsid,
        'root_session_id': rsid,
        'role_id': str(role.get('id') or ''),
        'role_mention': str(role.get('mention') or ''),
        'role_name': str(role.get('name') or ''),
        'archive_mode': str(archive_mode or 'read_only'),
        'host': str(host or role.get('host') or ''),
        'model': str(model or role.get('model') or ''),
        'harness': str(harness or role.get('harness') or 'auto'),
        'team_mode': str(team_mode or 'dynamic'),
        'workspace': str(workspace or ''),
    }
    return _post_json('/api/sessions/delegation', payload, timeout=timeout)


def _bounded_runbook_notes(notes):
    if not isinstance(notes, (list, tuple)):
        return []
    kept = {}
    remaining = _RUNBOOK_TOTAL_LIMIT
    for note in notes:
        if not isinstance(note, str):
            continue
        note = note.replace('\r\n', '\n').strip()
        if not note:
            continue
        if len(note) > _RUNBOOK_NOTE_LIMIT:
            note = note[:_RUNBOOK_NOTE_LIMIT - 1].rstrip() + '…'
        if note in kept:
            continue
        if remaining < 2:
            break
        if len(note) > remaining:
            note = note[:remaining - 1].rstrip() + '…'
        if note not in kept:
            kept[note] = None
            remaining -= len(note)
    return list(kept)


def notify_turn_runbook_notes(
    root_session_id,
    *,
    turn_id,
    notes,
    worker_session_id='',
    workspace='',
    timeout=DEFAULT_TIMEOUT,
):
    """Forward this turn's reusable operational notes to the local archive bridge."""
    rsid = str(root_session_id or '').strip()
    clean_notes = _bounded_runbook_notes(notes)
    if not rsid or not clean_notes:
        return None
    payload = {
        'v': 1,
        'root_session_id': rsid,
        'worker_session_id': str(worker_session_id or '').strip(),
        'turn_id': str(turn_id or ''),
        'notes': clean_notes,
        'workspace': str(workspace or ''),
    }
    return _post_json('/api/sessions/runbook-notes', payload, timeout=timeout)


def notify_pipeline_summary(
    root_session_id,
    *,
    turn_id,
    prompt,
    answer,
    workspace='',
    timeout=DEFAULT_TIMEOUT,
    runbook_notes=None,
):
    """Submit a single consolidated pipeline turn summary for single-writer archive update."""
    rsid = str(root_session_id or '').strip()
    clean_answer = str(answer or '').strip()
    if not rsid or not clean_answer:
        return None
    payload = {
        'v': 1,
        'root_session_id': rsid,
        'turn_id': str(turn_id or ''),
        'prompt': str(prompt or '')[:20000],
        'answer': clean_answer[:60000],
        'workspace': str(workspace or ''),
    }
    notes = _bounded_runbook_notes(runbook_notes)
    if notes:
        payload['runbook_notes'] = notes
    return _post_json('/api/sessions/delegation-summary', payload, timeout=timeout)
