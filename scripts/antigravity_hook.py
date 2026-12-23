#!/usr/bin/env python3
"""Antigravity Hook entry inside this project's runtime release.

Posts the host's camelCase Hook payload to the loopback board and relays the
board's ProtoJSON Hook output. Wait tickets (standby, command approval, remote
question answer) hold the Hook process only while polling and immediately yield
when the parent host cancels or exits.
"""
import http.client
import json
import os
from pathlib import Path
import socket
import stat
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(1, str(ROOT))

try:
    from tatai import identity as _identity
except ImportError:
    _identity = None

_ENV_DATA_DIR = _identity.ENV_DATA_DIR if _identity else 'BOARD_DATA_DIR'
_ENV_PORT = _identity.ENV_PORT if _identity else 'BOARD_PORT'
_DEFAULT_PORT = str(_identity.DEFAULT_PORT) if _identity else '50544'
_DEFAULT_DATA_DIR = (
    Path.home() / _identity.DATA_DIR_PARENT / _identity.DATA_DIR_NAME
    if _identity else Path.home() / '.codex/session-board-ui'
)

DATA_DIR = Path(os.environ.get(_ENV_DATA_DIR) or _DEFAULT_DATA_DIR)
MAX_INPUT = 2 * 1024 * 1024
MAX_WAIT = 61 * 60
POLL_INTERVAL = 1.0
UNREACHABLE_GRACE = 60
BOARD_QUESTION_UNREACHABLE_GRACE = 15 * 60
INITIAL_QUESTION_RETRY_GRACE = 20
BOARD_QUESTION_INITIAL_RETRY_GRACE = 15 * 60
BOARD_ENSURE_INTERVAL = 5.0
ENTRY_POST_TIMEOUT = 8.0
BLOCKING_POST_TIMEOUT = 5.0
DEFAULT_POST_TIMEOUT = 4.0
ENTRY_TIMEOUT_EVENTS = {'PreInvocation', 'UserPromptSubmit'}
DECISION_EVENTS = {'Stop', 'PreToolUse'}
REREGISTER_EVENTS = {'PreToolUse'}
AUTH_REJECTIONS = ('HTTP 401', 'HTTP 403')
BOARD_TRANSCRIPT_MARKERS = (
    b'<session-board-request>', b'<session-board-followup>',
    b'<session-board-interaction>', b'<tower-team-context>',
    '【看板追问】'.encode(), '【看板新会话】'.encode(),
)


def _is_blocking_question_hook(event_name, payload):
    if event_name != 'PreToolUse' or not isinstance(payload, dict):
        return False
    tool_call = payload.get('toolCall')
    tool_name = (
        (tool_call.get('name') if isinstance(tool_call, dict) else None)
        or payload.get('tool_name')
        or ''
    )
    return tool_name == 'ask_question'


def _open_nonblocking(path, flags):
    return os.open(path, flags | os.O_NONBLOCK)


def _is_board_session_payload(payload):
    if not isinstance(payload, dict):
        return False
    if any(payload.get(key) for key in ('cliRunner', 'launchId', 'rootSessionId')):
        return True
    transcript = payload.get('transcriptPath')
    if not isinstance(transcript, str) or not transcript:
        return False
    try:
        # A hook payload can carry a stale path or refer to a non-regular file.
        with open(transcript, 'rb', opener=_open_nonblocking) as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode):
                return False
            head = stream.read(64 * 1024)
            if any(marker in head for marker in BOARD_TRANSCRIPT_MARKERS):
                return True
            if info.st_size <= len(head):
                return False
            stream.seek(max(0, info.st_size - 256 * 1024))
            tail = stream.read(256 * 1024)
            return any(marker in tail for marker in BOARD_TRANSCRIPT_MARKERS)
    except (OSError, ValueError):
        return False


def _read_token(data_dir):
    try:
        return (data_dir / 'token').read_text().strip()
    except (OSError, UnicodeError):
        return ''


def _post_with_token_refresh(path, payload, token, data_dir, timeout, parent):
    try:
        return post(path, payload, token, timeout=timeout), token
    except Exception as exc:
        if not str(exc).endswith(AUTH_REJECTIONS):
            raise
        fresh = _read_token(data_dir)
        if (not fresh or fresh == token or os.getppid() != parent
                or (data_dir / 'service-disabled.json').is_file()):
            raise
        return post(path, payload, fresh, timeout=timeout), fresh


def arg_event(argv):
    for index, item in enumerate(argv):
        if item == '--event' and index + 1 < len(argv):
            return argv[index + 1]
    return None


def resolve_event(raw, explicit):
    if explicit:
        return explicit
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict) and isinstance(parsed.get('hookEventName'), str):
            return parsed['hookEventName']
    except ValueError:
        pass
    return None


def default_output(event_name):
    return {'decision': 'allow'} if event_name in DECISION_EVENTS else {}


def _fast_post_timeout(payload):
    event_name = payload.get('hookEventName') if isinstance(payload, dict) else None
    if isinstance(event_name, str) and event_name in ENTRY_TIMEOUT_EVENTS:
        return ENTRY_POST_TIMEOUT
    return BLOCKING_POST_TIMEOUT if event_name in DECISION_EVENTS else DEFAULT_POST_TIMEOUT


def _try_fast_post(payload, data_dir=None, parent=None):
    """Attempt an authenticated loopback POST before importing service_control.

    Returns `(response_dict, token)` on HTTP 200, or `(None, None)` when disabled,
    unconfigured, or unreachable so the caller falls back to `ensure_server`.
    HTTP 400, unchanged auth rejections and ordinary timeouts are not replayed.
    """
    base_dir = DATA_DIR if data_dir is None else Path(data_dir)
    if parent is None:
        parent = os.getppid()
    if (base_dir / 'service-disabled.json').is_file():
        return None, None
    token = _read_token(base_dir)
    if not token:
        return None, None
    try:
        value, token = _post_with_token_refresh(
            '/internal/antigravity-hooks', payload, token, base_dir, _fast_post_timeout(payload), parent,
        )
    except Exception as exc:
        # The server may have accepted this POST; do not replay or spool it.
        if (isinstance(exc, (TimeoutError, socket.timeout))
                and not _is_blocking_question_hook(payload.get('hookEventName'), payload)):
            raise
        if str(exc).endswith(('HTTP 400',) + AUTH_REJECTIONS):
            raise
        return None, None
    if not isinstance(value, dict):
        return None, None
    return value, token


def post(path, payload, token, timeout=5):
    client = http.client.HTTPConnection('127.0.0.1', int(os.environ.get(_ENV_PORT, _DEFAULT_PORT)), timeout=timeout)
    try:
        client.request('POST', path, body=json.dumps(payload, ensure_ascii=False).encode(),
                       headers={'Content-Type': 'application/json', 'X-Board-Token': token})
        response = client.getresponse()
        raw_body = response.read(MAX_INPUT + 1)
        if response.status != 200:
            raise RuntimeError('board answered HTTP ' + str(response.status))
        return json.loads(raw_body)
    finally:
        client.close()


def wait_for(ticket, token, parent, payload=None):
    """Poll one ticket. Returns the Hook output dict or None (host proceeds normally)."""
    deadline = time.monotonic() + MAX_WAIT
    last_ok = time.monotonic()
    event_name = payload.get('hookEventName') if isinstance(payload, dict) else None
    board_question = _is_blocking_question_hook(event_name, payload) and _is_board_session_payload(payload)
    grace = BOARD_QUESTION_UNREACHABLE_GRACE if board_question else UNREACHABLE_GRACE
    disabled = DATA_DIR / 'service-disabled.json'
    request = {'ticket': ticket}
    if event_name in REREGISTER_EVENTS:
        request['replay'] = True
    while time.monotonic() < min(deadline, last_ok + grace):
        if os.getppid() != parent or disabled.is_file():
            return None
        timeout = min(5.0, max(0.01, deadline - time.monotonic()))
        try:
            value, token = _post_with_token_refresh(
                '/internal/antigravity-hooks/wait', request, token, DATA_DIR, timeout, parent,
            )
            if value.get('lost'):
                if event_name not in REREGISTER_EVENTS:
                    return None
                if os.getppid() != parent or disabled.is_file() or time.monotonic() >= deadline:
                    return None
                again, token = _post_with_token_refresh(
                    '/internal/antigravity-hooks', payload, token, DATA_DIR,
                    min(5.0, max(0.01, deadline - time.monotonic())), parent,
                )
                if isinstance(again.get('output'), dict):
                    return again['output']
                wait = again.get('wait')
                if isinstance(wait, dict) and isinstance(wait.get('ticket'), str) and wait['ticket']:
                    request['ticket'] = wait['ticket']
                    last_ok = time.monotonic()
                elif not board_question:
                    return None
                # A lost ticket is still unavailable until registration succeeds.
            else:
                last_ok = time.monotonic()
                if value.get('done'):
                    return value.get('output') if isinstance(value.get('output'), dict) else None
                if isinstance(value.get('ticket'), str):
                    request['ticket'] = value['ticket']
        except Exception as exc:
            if str(exc).endswith(AUTH_REJECTIONS):
                return None
            token = _read_token(DATA_DIR) or token
        time.sleep(POLL_INTERVAL)
    return None


def _spool_observation(payload):
    try:
        if str(ROOT) not in sys.path:
            sys.path.insert(1, str(ROOT))
        from tatai.core.hook_spool import try_spool_event
        return try_spool_event(DATA_DIR, '/internal/antigravity-hooks', payload)
    except Exception:
        return None


def _resolve_response(value, token, parent, payload):
    output = value.get('output') if isinstance(value.get('output'), dict) else None
    wait = value.get('wait')
    if output is None and isinstance(wait, dict) and isinstance(wait.get('ticket'), str):
        output = wait_for(wait['ticket'], token, parent, payload=payload)
    return output


def _enrich_runner_identity(payload):
    """Only inherit this host's identity; retain explicit Hook input unchanged."""
    current_name = getattr(_identity, 'ENV_CLI_PROVIDER', None) or getattr(_identity, 'ENV_CLI_RUNNER', 'SESSION_BOARD_CLI_RUNNER')
    current_prefix = current_name.rsplit('CLI_', 1)[0]
    prefixes = tuple(dict.fromkeys((current_prefix, 'TOWER_', 'TATAI_', 'SESSION_BOARD_')))
    selected = next((prefix for prefix in prefixes
                     if os.environ.get(prefix + 'CLI_RUNNER') == '1'
                     or os.environ.get(prefix + 'ROOT_SESSION') or os.environ.get(prefix + 'AGY_LAUNCH_ID')), None)
    if selected is None:
        return
    raw_provider = os.environ.get(selected + 'CLI_PROVIDER')
    if not raw_provider:
        raw_provider = next((os.environ.get(prefix + 'CLI_PROVIDER') for prefix in prefixes
                             if os.environ.get(prefix + 'CLI_PROVIDER')), '')
    provider = (raw_provider or '').strip().lower()
    root_session = os.environ.get(selected + 'ROOT_SESSION')
    if provider and provider != 'antigravity':
        return
    if not provider and root_session and os.environ.get('CODEX_THREAD_ID') == root_session:
        return
    fields = [('cliRunner', os.environ.get(selected + 'CLI_RUNNER') == '1'),
              ('rootSessionId', root_session)]
    fields.append(('launchId', os.environ.get(selected + 'AGY_LAUNCH_ID')))
    inherited = False
    for key, value in fields:
        if key not in payload and value:
            payload[key] = value
            inherited = True
    if inherited:
        payload['cliRunnerEnv'] = True
        payload['hookPpid'] = os.getppid()
        if provider:
            payload.setdefault('cliProvider', provider)


def main():
    parent = os.getppid()
    explicit = arg_event(sys.argv[1:])
    event_name = explicit
    if os.environ.get('TOWER_IGNORE_SESSION') == '1' or os.environ.get('SESSION_BOARD_IGNORE') == '1':
        if os.getppid() == parent:
            sys.stdout.write(json.dumps(default_output(event_name), ensure_ascii=False))
            sys.stdout.flush()
        return 0
    raw = sys.stdin.buffer.read(MAX_INPUT + 1)
    event_name = resolve_event(raw, explicit)
    if (DATA_DIR / 'service-disabled.json').is_file():
        if os.getppid() == parent:
            sys.stdout.write(json.dumps(default_output(event_name), ensure_ascii=False))
            sys.stdout.flush()
        return 0
    output = None
    payload = None
    posted = False
    try:
        if len(raw) > MAX_INPUT:
            raise ValueError('Hook input too large')
        payload = json.loads(raw) if raw.strip() else {}
        if not isinstance(payload, dict):
            raise ValueError('Hook input must be an object')
        if explicit:
            payload['hookEventName'] = explicit
        event_name = payload.get('hookEventName') or explicit
        payload['hookParentPid'] = parent
        _enrich_runner_identity(payload)
        ls_addr = os.environ.get('ANTIGRAVITY_LS_ADDRESS') or ''
        if ':' in ls_addr and 'lsHttpPort' not in payload:
            try:
                ls_port = int(ls_addr.rsplit(':', 1)[1].strip())
                if 1 <= ls_port <= 65535:
                    payload['lsHttpPort'] = ls_port
            except ValueError:
                pass
        if os.getppid() != parent:
            return 0
        fast_value, fast_token = _try_fast_post(payload, data_dir=DATA_DIR, parent=parent)
        if fast_value is not None:
            posted = True
            output = _resolve_response(fast_value, fast_token, parent, payload)
        else:
            from service_control import ensure_server
            question = _is_blocking_question_hook(event_name, payload)
            board_question = question and _is_board_session_payload(payload)
            grace = BOARD_QUESTION_INITIAL_RETRY_GRACE if board_question else INITIAL_QUESTION_RETRY_GRACE
            retry_deadline = time.monotonic() + grace if question else 0.0
            next_ensure = 0.0
            while True:
                if os.getppid() != parent:
                    return 0
                if (DATA_DIR / 'service-disabled.json').is_file():
                    break
                if question and time.monotonic() >= retry_deadline:
                    _spool_observation(payload)
                    break
                try:
                    ready = False
                    if not board_question or time.monotonic() >= next_ensure:
                        next_ensure = time.monotonic() + BOARD_ENSURE_INTERVAL
                        ready = ensure_server(root=ROOT, data_dir=DATA_DIR, timeout=1)
                    if os.getppid() != parent:
                        return 0
                    if (DATA_DIR / 'service-disabled.json').is_file():
                        break
                    if ready or board_question:
                        token = _read_token(DATA_DIR)
                        if token:
                            value, token = _post_with_token_refresh(
                                '/internal/antigravity-hooks', payload, token, DATA_DIR,
                                _fast_post_timeout(payload), parent,
                            )
                            if isinstance(value, dict):
                                posted = True
                                output = _resolve_response(value, token, parent, payload)
                                break
                except Exception as exc:
                    if (posted or time.monotonic() >= retry_deadline
                            or str(exc).endswith(('HTTP 400',) + AUTH_REJECTIONS)):
                        raise
                remaining = retry_deadline - time.monotonic()
                if remaining <= 0:
                    _spool_observation(payload)
                    break
                time.sleep(min(0.5, remaining))
    except Exception as exc:
        if (
            not posted
            and isinstance(payload, dict)
            and not (isinstance(exc, (TimeoutError, socket.timeout))
                     and not _is_blocking_question_hook(event_name, payload))
            and not str(exc).endswith(('HTTP 400',) + AUTH_REJECTIONS)
        ):
            _spool_observation(payload)
        print(f'SessionBoard Antigravity observation unavailable: {type(exc).__name__}', file=sys.stderr)
    if os.getppid() == parent:
        final = output if isinstance(output, dict) else default_output(event_name)
        sys.stdout.write(json.dumps(final, ensure_ascii=False))
        sys.stdout.flush()
    return 0


if __name__ == '__main__':
    sys.exit(main())
