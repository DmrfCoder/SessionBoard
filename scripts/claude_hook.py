#!/usr/bin/env python3
"""Claude Code Hook entry inside this project's runtime release.

Posts the host's Hook payload to the loopback board and relays the board's Hook
output. Normal wait tickets hold the host while polling. Official async
re-wake listeners instead emit a marked board reason with exit 2 to wake the
original host session. Re-wake failures produce no output and exit 0.
"""
import http.client
import json
import os
from pathlib import Path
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
MAX_WAIT = 61 * 60          # standby is capped at 60 minutes by the board
MAX_REWAKE_WAIT = 24 * 60 * 60
ENTRY_POST_TIMEOUT = 8.0
BLOCKING_POST_TIMEOUT = 5.0
ENTRY_TIMEOUT_EVENTS = {'UserPromptSubmit', 'PreInvocation'}
REWAKE_EVENTS = {'Stop', 'StopFailure', 'SessionStart'}


def one_shot_run():
    """`claude -p` and Agent SDK scripts (entrypoint sdk-*) wait for async hooks
    before exiting, so an idle listener would keep them alive for up to a day."""
    return os.environ.get('CLAUDE_CODE_ENTRYPOINT', '').startswith('sdk-')
BOARD_MARKER = '【看板追问】'
POLL_INTERVAL = 1.0
UNREACHABLE_GRACE = 60      # ride out a board restart before letting the host decide alone
REWAKE_UNREACHABLE_GRACE = 180  # an idle listener holds nothing; ride out a board restart


def post(path, payload, token, timeout=5):
    client = http.client.HTTPConnection('127.0.0.1', int(os.environ.get(_ENV_PORT, _DEFAULT_PORT)), timeout=timeout)
    try:
        client.request('POST', path, body=json.dumps(payload, ensure_ascii=False).encode(),
                       headers={'Content-Type': 'application/json', 'X-Board-Token': token})
        response = client.getresponse()
        value = json.loads(response.read(MAX_INPUT + 1))
        if response.status != 200:
            raise RuntimeError('board answered HTTP ' + str(response.status))
        return value
    finally:
        client.close()


REREGISTER_EVENTS = {'PreToolUse', 'PermissionRequest'}


def wait_for(ticket, token, parent, mode=None, native_id=None, payload=None):
    """Poll one ticket. Returns the Hook output or None (host proceeds normally).

    A question or approval whose ticket a board restart lost is registered again
    from the original Hook payload, so it reappears on the board and the wait goes on.
    """
    deadline = time.monotonic() + (MAX_REWAKE_WAIT if mode == 'rewake' else MAX_WAIT)
    last_ok = time.monotonic()
    grace = REWAKE_UNREACHABLE_GRACE if mode == 'rewake' else UNREACHABLE_GRACE
    while time.monotonic() < deadline:
        if os.getppid() != parent:
            return None  # our Hook client was stopped: never claim anything afterwards
        try:
            request = {'ticket': ticket}
            if isinstance(payload, dict) and payload.get('hook_event_name') in REREGISTER_EVENTS:
                request['replay'] = True  # this wait can register its question again if the board lost it
            if mode == 'rewake' and isinstance(native_id, str):
                request['rearm'] = native_id  # lets a restarted board renew a lost listener
            value = post('/internal/claude-hooks/wait', request, token)
            last_ok = time.monotonic()
        except Exception:
            if time.monotonic() - last_ok > grace:
                return None
            # A restarted board replaces its local token before accepting polls.
            try:
                token = (DATA_DIR / 'token').read_text().strip() or token
            except (OSError, UnicodeError):
                pass  # the token may not be ready while the board is starting
            time.sleep(POLL_INTERVAL)
            continue
        if value.get('lost') and isinstance(payload, dict) and payload.get('hook_event_name') in REREGISTER_EVENTS:
            try:
                again = post('/internal/claude-hooks', payload, token)
            except Exception:
                time.sleep(POLL_INTERVAL)
                continue
            if isinstance(again.get('output'), dict):
                return again['output']
            wait = again.get('wait')
            if not (isinstance(wait, dict) and isinstance(wait.get('ticket'), str)):
                return None
            ticket = wait['ticket']
            time.sleep(POLL_INTERVAL)
            continue
        if value.get('lost'):
            return None
        if not value.get('done') and isinstance(value.get('ticket'), str):
            ticket = value['ticket']
        if value.get('done'):
            return value.get('output') if isinstance(value.get('output'), dict) else None
        time.sleep(POLL_INTERVAL)
    return None


def _spool_observation(payload):
    try:
        if str(ROOT) not in sys.path:
            sys.path.insert(1, str(ROOT))
        from tatai.core.hook_spool import try_spool_event
        return try_spool_event(DATA_DIR, '/internal/claude-hooks', payload)
    except Exception:
        return None


def _enrich_runner_identity(payload):
    """Only inherit this host's identity; retain explicit Hook input unchanged."""
    current_name = getattr(_identity, 'ENV_CLI_PROVIDER', None) or getattr(_identity, 'ENV_CLI_RUNNER', 'SESSION_BOARD_CLI_RUNNER')
    current_prefix = current_name.rsplit('CLI_', 1)[0]
    prefixes = tuple(dict.fromkeys((current_prefix, 'TOWER_', 'TATAI_', 'SESSION_BOARD_')))
    selected = next((prefix for prefix in prefixes
                     if os.environ.get(prefix + 'CLI_RUNNER') == '1'
                     or os.environ.get(prefix + 'ROOT_SESSION')), None)
    if selected is None:
        return
    raw_provider = os.environ.get(selected + 'CLI_PROVIDER')
    if not raw_provider:
        raw_provider = next((os.environ.get(prefix + 'CLI_PROVIDER') for prefix in prefixes
                             if os.environ.get(prefix + 'CLI_PROVIDER')), '')
    provider = (raw_provider or '').strip().lower()
    root_session = os.environ.get(selected + 'ROOT_SESSION')
    if provider and provider != 'claude':
        return
    if not provider and root_session and os.environ.get('CODEX_THREAD_ID') == root_session:
        return
    fields = [('cliRunner', os.environ.get(selected + 'CLI_RUNNER') == '1'),
              ('rootSessionId', root_session)]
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
    if os.environ.get('TOWER_IGNORE_SESSION') == '1' or os.environ.get('SESSION_BOARD_IGNORE') == '1':
        return 0
    parent = os.getppid()
    rewake = '--rewake' in sys.argv[1:]
    raw = sys.stdin.buffer.read(MAX_INPUT + 1)
    payload = None
    posted = False
    try:
        if len(raw) > MAX_INPUT:
            raise ValueError('Hook input too large')
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            raise ValueError('Hook input must be an object')
        _enrich_runner_identity(payload)
        if rewake:
            if (payload.get('hook_event_name') not in REWAKE_EVENTS or payload.get('agent_id') is not None
                    or one_shot_run()):
                return 0
            payload['board_async_rewake'] = True
        from service_control import ensure_server
        if not ensure_server(root=ROOT, data_dir=DATA_DIR, timeout=1):
            if not rewake:
                _spool_observation(payload)
            return 0
        token = (DATA_DIR / 'token').read_text().strip()
        event_name = payload.get('hook_event_name')
        timeout = BLOCKING_POST_TIMEOUT
        if isinstance(event_name, str) and event_name in ENTRY_TIMEOUT_EVENTS:
            timeout = ENTRY_POST_TIMEOUT
        value = post('/internal/claude-hooks', payload, token, timeout=timeout)
        posted = True
        output = value.get('output') if isinstance(value.get('output'), dict) else None
        wait = value.get('wait')
        if output is None and isinstance(wait, dict) and isinstance(wait.get('ticket'), str):
            if not rewake or wait.get('kind') == 'rewake':
                output = wait_for(wait['ticket'], token, parent, mode='rewake' if rewake else None,
                                  native_id=payload.get('session_id'), payload=None if rewake else payload)
        if output is not None and os.getppid() == parent:
            if rewake:
                reason = output.get('reason')
                if (set(output) == {'decision', 'reason'} and output.get('decision') == 'block'
                        and isinstance(reason, str) and reason.startswith(BOARD_MARKER)):
                    sys.stderr.write(reason)
                    sys.stderr.flush()
                    return 2
                return 0
            sys.stdout.write(json.dumps(output, ensure_ascii=False))
            sys.stdout.flush()
    except Exception as exc:
        if (
            not rewake
            and not posted
            and isinstance(payload, dict)
            and not str(exc).endswith(('HTTP 400', 'HTTP 403'))
        ):
            _spool_observation(payload)
        if not rewake:
            print(f'SessionBoard observation unavailable: {type(exc).__name__}', file=sys.stderr)
    return 0


if __name__ == '__main__':
    sys.exit(main())
