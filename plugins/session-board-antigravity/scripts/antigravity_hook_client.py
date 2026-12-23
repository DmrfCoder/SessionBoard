"""Stable Antigravity Hook client: run this installation's current runtime only.

Antigravity expects strict ProtoJSON on stdout for every Hook exit. Every error,
timeout, or host signal emits the safe pass-through JSON (`{"decision":"allow"}`
for PreToolUse/Stop, `{}` otherwise) and exits 0 so the original host session
proceeds normally without interruption.
"""
import http.client
import json
import os
from pathlib import Path
import signal
import socket
import stat
import subprocess
import sys
import time

DATA = Path.home() / '.codex/session-board-ui'
DATA_DIR_ENV = 'BOARD_DATA_DIR'
_INITIAL_DATA = DATA
DEFAULT_PORT = 50544
MAX_INPUT = 2 * 1024 * 1024
MAX_WAIT = 61 * 60
POLL_INTERVAL = 1.0
UNREACHABLE_GRACE = 60
BOARD_QUESTION_UNREACHABLE_GRACE = 15 * 60
REREGISTER_EVENTS = {'PreToolUse'}
AUTH_REJECTIONS = ('HTTP 401', 'HTTP 403')
BOARD_TRANSCRIPT_MARKERS = (
    b'<session-board-request>', b'<session-board-followup>',
    b'<session-board-interaction>', b'<tower-team-context>',
    '【看板追问】'.encode(), '【看板新会话】'.encode(),
)
LONG_EVENTS = {'PreToolUse'}
DECISION_EVENTS = {'Stop', 'PreToolUse'}
LONG_TIMEOUT = 62 * 60
SHORT_TIMEOUT = 10
ENTRY_POST_TIMEOUT = 8.0
BLOCKING_POST_TIMEOUT = 5.0
DEFAULT_POST_TIMEOUT = 4.0
ENTRY_TIMEOUT_EVENTS = {'PreInvocation', 'UserPromptSubmit'}
PARENT_CHECK_INTERVAL = 0.2


def _data_dir():
    if DATA != _INITIAL_DATA:
        return Path(DATA)
    env_dir = os.environ.get(DATA_DIR_ENV)
    return Path(env_dir) if env_dir else DATA


def _board_port():
    raw_port = os.environ.get('BOARD_PORT')
    if raw_port:
        try:
            port = int(raw_port)
            if 1 <= port <= 65535:
                return port
        except ValueError:
            pass
    return DEFAULT_PORT


def arg_event(argv):
    for index, item in enumerate(argv):
        if item == '--event' and index + 1 < len(argv):
            return argv[index + 1]
    return None


def default_bytes(event_name):
    return b'{"decision":"allow"}' if event_name in DECISION_EVENTS else b'{}'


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


def budget(event_name, raw):
    if event_name == 'PreToolUse':
        try:
            parsed = json.loads(raw)
            if _is_blocking_question_hook(event_name, parsed):
                return LONG_TIMEOUT
        except ValueError:
            pass
        return SHORT_TIMEOUT
    return SHORT_TIMEOUT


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
        return _post(path, payload, token, timeout=timeout), token
    except Exception as exc:
        if not str(exc).endswith(AUTH_REJECTIONS):
            raise
        fresh = _read_token(data_dir)
        if (not fresh or fresh == token or os.getppid() != parent
                or (data_dir / 'service-disabled.json').is_file()):
            raise
        return _post(path, payload, fresh, timeout=timeout), fresh


def _enrich_runner_identity(payload):
    """Only inherit this host's identity; retain explicit Hook input unchanged."""
    # The installer rewrites the data directory variable for each brand.
    brand = DATA_DIR_ENV.removesuffix('_DATA_DIR')
    current_prefix = 'SESSION_BOARD_' if brand == 'BOARD' else brand + '_'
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


def _enrich_payload(raw, explicit):
    if len(raw) > MAX_INPUT:
        return None
    try:
        payload = json.loads(raw) if raw.strip() else {}
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    if explicit:
        payload['hookEventName'] = explicit
    _enrich_runner_identity(payload)
    ls_addr = os.environ.get('ANTIGRAVITY_LS_ADDRESS') or ''
    if ':' in ls_addr and 'lsHttpPort' not in payload:
        try:
            ls_port = int(ls_addr.rsplit(':', 1)[1].strip())
            if 1 <= ls_port <= 65535:
                payload['lsHttpPort'] = ls_port
        except ValueError:
            pass
    return payload


def _post(path, payload, token, timeout=3.0):
    client = http.client.HTTPConnection('127.0.0.1', _board_port(), timeout=timeout)
    try:
        client.request(
            'POST',
            path,
            body=json.dumps(payload, ensure_ascii=False).encode(),
            headers={'Content-Type': 'application/json', 'X-Board-Token': token},
        )
        response = client.getresponse()
        raw_body = response.read(MAX_INPUT + 1)
        if response.status != 200:
            raise RuntimeError('board answered HTTP ' + str(response.status))
        return json.loads(raw_body)
    finally:
        client.close()


def _sleep_watch(seconds, parent, deadline, data_dir):
    until = min(deadline, time.monotonic() + seconds)
    while True:
        if os.getppid() != parent or (data_dir / 'service-disabled.json').is_file():
            return False
        remaining = until - time.monotonic()
        if remaining <= 0:
            return time.monotonic() < deadline
        time.sleep(min(PARENT_CHECK_INTERVAL, remaining))


def _wait_for(ticket, token, parent, data_dir, payload=None, deadline=None):
    if deadline is None:
        deadline = time.monotonic() + MAX_WAIT
    last_ok = time.monotonic()
    event_name = payload.get('hookEventName') if isinstance(payload, dict) else None
    board_question = _is_blocking_question_hook(event_name, payload) and _is_board_session_payload(payload)
    grace = BOARD_QUESTION_UNREACHABLE_GRACE if board_question else UNREACHABLE_GRACE
    disabled = data_dir / 'service-disabled.json'
    request = {'ticket': ticket}
    if event_name in REREGISTER_EVENTS:
        request['replay'] = True
    while time.monotonic() < min(deadline, last_ok + grace):
        if os.getppid() != parent or disabled.is_file():
            return None
        timeout = min(5.0, max(0.01, deadline - time.monotonic()))
        try:
            value, token = _post_with_token_refresh(
                '/internal/antigravity-hooks/wait', request, token, data_dir, timeout, parent,
            )
            if value.get('lost'):
                if event_name not in REREGISTER_EVENTS:
                    return None
                if os.getppid() != parent or disabled.is_file() or time.monotonic() >= deadline:
                    return None
                again, token = _post_with_token_refresh(
                    '/internal/antigravity-hooks', payload, token, data_dir,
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
            if str(exc).endswith(('HTTP 400',) + AUTH_REJECTIONS):
                return None
            token = _read_token(data_dir) or token
        if not _sleep_watch(POLL_INTERVAL, parent, deadline, data_dir):
            return None
    return None


def _try_fast_path(raw, explicit, event_name, parent, data_dir):
    """Try an in-process loopback POST before spawning scripts/antigravity_hook.py.

    Returns `(handled, output_bytes, diagnostic)`:
      - `handled=False`: token missing, payload skipped, or server unreachable; fall back to subprocess.
      - `handled=True`: fast-path completed (emit `output_bytes` or default pass-through).
    """
    token = _read_token(data_dir)
    if not token:
        return False, None, None
    payload = _enrich_payload(raw, explicit)
    if payload is None:
        return False, None, None
    payload['hookParentPid'] = parent
    effective_event = payload.get('hookEventName') or event_name
    if isinstance(effective_event, str) and effective_event in ENTRY_TIMEOUT_EVENTS:
        timeout = ENTRY_POST_TIMEOUT
    else:
        timeout = BLOCKING_POST_TIMEOUT if effective_event in DECISION_EVENTS else DEFAULT_POST_TIMEOUT
    try:
        value, token = _post_with_token_refresh(
            '/internal/antigravity-hooks', payload, token, data_dir, timeout, parent,
        )
    except Exception as exc:
        # Ordinary timed-out POSTs must not replay; blocking questions need the
        # runtime's retry loop to keep waiting for the user's answer.
        if (isinstance(exc, (TimeoutError, socket.timeout))
                and not _is_blocking_question_hook(effective_event, payload)) or str(exc).endswith(('HTTP 400',) + AUTH_REJECTIONS):
            return True, None, type(exc).__name__
        return False, None, None
    if not isinstance(value, dict):
        return False, None, None
    if os.getppid() != parent:
        return True, None, None
    output = value.get('output') if isinstance(value.get('output'), dict) else None
    wait = value.get('wait')
    if output is None and isinstance(wait, dict) and isinstance(wait.get('ticket'), str):
        wait_budget = LONG_TIMEOUT if effective_event == 'PreToolUse' else MAX_WAIT
        output = _wait_for(
            wait['ticket'],
            token,
            parent,
            data_dir,
            payload=payload,
            deadline=time.monotonic() + wait_budget,
        )
    if isinstance(output, dict):
        return True, json.dumps(output, ensure_ascii=False).encode(), None
    return True, None, None


def emit(data):
    sys.stdout.buffer.write(data)
    sys.stdout.buffer.flush()


def main():
    parent = os.getppid()
    explicit = arg_event(sys.argv[1:])
    event_name = explicit
    child = None
    emitted = False

    def stop(_signum, _frame):
        if child and child.poll() is None:
            child.kill()
        if not emitted:
            emit(default_bytes(event_name))
        sys.exit(0)

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGHUP, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        raw = sys.stdin.buffer.read()
        event_name = resolve_event(raw, explicit)
        data_dir = _data_dir()
        if (
            os.environ.get('TOWER_IGNORE_SESSION') == '1'
            or os.environ.get('SESSION_BOARD_IGNORE') == '1'
            or (data_dir / 'service-disabled.json').is_file()
            or os.getppid() != parent
        ):
            emit(default_bytes(event_name))
            emitted = True
            return 0
        handled, fast_output, diag = _try_fast_path(raw, explicit, event_name, parent, data_dir)
        if handled:
            if os.getppid() != parent:
                emit(default_bytes(event_name))
                emitted = True
                return 0
            emit(fast_output if fast_output is not None else default_bytes(event_name))
            emitted = True
            if diag:
                print('SessionBoard Antigravity observation unavailable: ' + diag, file=sys.stderr)
            return 0
        location = json.loads((data_dir / 'runtime-location.json').read_text())
        root = Path(location['root']).resolve()
        if (data_dir / 'runtime/releases').resolve() not in root.parents:
            raise ValueError('invalid independent board runtime')
        env = dict(os.environ)
        env[DATA_DIR_ENV] = str(data_dir)
        command = [sys.executable, '-B', str(root / 'scripts/antigravity_hook.py')]
        if event_name:
            command += ['--event', event_name]
        child = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, env=env)
        deadline = time.monotonic() + budget(event_name, raw)
        pending_input = raw
        while True:
            remaining = deadline - time.monotonic()
            if (os.getppid() != parent or remaining <= 0
                    or (data_dir / 'service-disabled.json').is_file()):
                child.kill()
                child.communicate()
                emit(default_bytes(event_name))
                emitted = True
                return 0
            try:
                stdout, stderr = child.communicate(pending_input, timeout=min(PARENT_CHECK_INTERVAL, remaining))
                break
            except subprocess.TimeoutExpired:
                pending_input = None
        if os.getppid() != parent:
            emit(default_bytes(event_name))
            emitted = True
            return 0
        if child.returncode == 0 and stdout.strip():
            output = json.loads(stdout)
            if isinstance(output, dict):
                emit(stdout.strip())
                emitted = True
        if not emitted:
            emit(default_bytes(event_name))
            emitted = True
        if stderr:
            sys.stderr.buffer.write(stderr[-2000:])
    except Exception as exc:
        if not emitted:
            emit(default_bytes(event_name))
            emitted = True
        print('SessionBoard Antigravity observation unavailable: ' + type(exc).__name__, file=sys.stderr)
    return 0


if __name__ == '__main__':
    sys.exit(main())
