"""Stable Claude Hook client: run this installation's current runtime only.

Every error exits 0 so the host proceeds normally. The official async re-wake
mode relays exit 2 only for a marked board follow-up; its listener can live for
one day without holding the host. Other holding events keep their existing
budgets. If the host stops this Hook or exits, terminate its runtime child so
the listener cannot claim later work.
"""
import http.client
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

DATA = Path.home() / '.codex/session-board-ui'
LONG_TIMEOUT = 62 * 60
SHORT_TIMEOUT = 10
REWAKE_TIMEOUT = 86405
REWAKE_EVENTS = {'Stop', 'StopFailure', 'SessionStart'}
BOARD_MARKER = '【看板追问】'
PARENT_CHECK_INTERVAL = 0.2


def budget(raw, rewake=False):
    try:
        event = json.loads(raw)
    except ValueError:
        return SHORT_TIMEOUT
    name = event.get('hook_event_name') if isinstance(event, dict) else None
    if rewake and name in REWAKE_EVENTS:
        return REWAKE_TIMEOUT
    if name == 'PreToolUse' and event.get('tool_name') == 'AskUserQuestion':
        return LONG_TIMEOUT
    return SHORT_TIMEOUT


def post(path, payload, token, timeout):
    # The installer rewrites BOARD_DATA_DIR, so derive the matching BOARD_PORT
    # name from that same literal (Tower and legacy round-trip identically).
    client = http.client.HTTPConnection('127.0.0.1', int(os.environ.get('BOARD_DATA_DIR'.replace('DATA_DIR', 'PORT'), '50544')), timeout=timeout)
    try:
        client.request('POST', path, body=json.dumps(payload, ensure_ascii=False).encode(),
                       headers={'Content-Type': 'application/json', 'X-Board-Token': token})
        response = client.getresponse()
        raw = response.read(2 * 1024 * 1024 + 1)
        if response.status != 200:
            return response.status, {}
        value = json.loads(raw)
        if not isinstance(value, dict):
            raise ValueError('invalid board Hook response')
        return response.status, value
    finally:
        client.close()


def emit(output):
    if output:
        sys.stdout.write(json.dumps(output, ensure_ascii=False) + '\n')


def _enrich_runner_identity(payload):
    """Only inherit this host's identity; retain explicit Hook input unchanged."""
    current_prefix = 'BOARD_DATA_DIR'.removesuffix('DATA_DIR')
    if current_prefix == 'BOARD_':
        current_prefix = 'SESSION_BOARD_'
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


def wait_for(ticket, token, parent, payload, data):
    deadline = time.monotonic() + 61 * 60
    last_ok = time.monotonic()
    while time.monotonic() < deadline:
        if os.getppid() != parent:
            return None
        try:
            request = {'ticket': ticket}
            if payload.get('hook_event_name') in {'PreToolUse', 'PermissionRequest'}:
                request['replay'] = True
            status, value = post('/internal/claude-hooks/wait', request, token,
                                 min(5, max(0.01, deadline - time.monotonic())))
            if status != 200:
                raise RuntimeError('board answered HTTP ' + str(status))
            last_ok = time.monotonic()
            if value.get('lost'):
                if not request.get('replay'):
                    return None
                status, value = post('/internal/claude-hooks', payload, token, 5)
                if status != 200:
                    raise RuntimeError('board answered HTTP ' + str(status))
                if isinstance(value.get('output'), dict):
                    return value['output']
                wait = value.get('wait')
                if not isinstance(wait, dict) or not isinstance(wait.get('ticket'), str):
                    return None
                ticket = wait['ticket']
            elif value.get('done'):
                return value.get('output')
            elif isinstance(value.get('ticket'), str):
                ticket = value['ticket']
        except Exception:
            if time.monotonic() - last_ok > 60:
                return None
            try:
                token = (data / 'token').read_text().strip() or token
            except (OSError, UnicodeError):
                pass
        time.sleep(min(1, max(0, deadline - time.monotonic())))
    return None


def main():
    parent = os.getppid()
    rewake = '--rewake' in sys.argv[1:]
    child = None

    def stop(signum, _frame):
        if child and child.poll() is None:
            child.kill()
        sys.exit(0)

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGHUP, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        data = Path(os.environ.get('BOARD_DATA_DIR') or DATA)
        if os.environ.get('TOWER_IGNORE_SESSION') == '1' or os.environ.get('SESSION_BOARD_IGNORE') == '1':
            return 0
        if (data / 'service-disabled.json').is_file():
            return 0
        raw = sys.stdin.buffer.read()
        if os.getppid() != parent:
            return 0
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            return 0
        question = payload.get('hook_event_name') == 'PreToolUse' and payload.get('tool_name') == 'AskUserQuestion'
        if not rewake and not question:
            _enrich_runner_identity(payload)
            registered = False
            try:
                token = (data / 'token').read_text().strip()
                if token:
                    timeout = 8 if payload.get('hook_event_name') in {'UserPromptSubmit', 'PreInvocation'} else 5
                    status, value = post('/internal/claude-hooks', payload, token, timeout)
                    if status == 200:
                        # Registration succeeded: never fall back and register it twice.
                        registered = True
                        output = value.get('output')
                        wait = value.get('wait')
                        if output is None and isinstance(wait, dict) and isinstance(wait.get('ticket'), str):
                            output = wait_for(wait['ticket'], token, parent, payload, data)
                        if os.getppid() == parent:
                            emit(output)
                        return 0
                    if status in {400, 403}:
                        print('SessionBoard observation unavailable: HTTP ' + str(status), file=sys.stderr)
                        return 0
            except Exception:
                if registered:
                    return 0
        location = json.loads((data / 'runtime-location.json').read_text())
        root = Path(location['root']).resolve()
        if (data / 'runtime/releases').resolve() not in root.parents:
            raise ValueError('invalid independent board runtime')
        env = dict(os.environ)
        env.update(BOARD_DATA_DIR=str(data))
        command = [sys.executable, '-B', str(root / 'scripts/claude_hook.py')]
        if rewake:
            command.append('--rewake')
        child = subprocess.Popen(command,
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
        deadline = time.monotonic() + budget(raw, rewake=rewake)
        pending_input = raw
        while True:
            remaining = deadline - time.monotonic()
            if os.getppid() != parent or remaining <= 0:
                child.kill()
                child.communicate()
                return 0
            try:
                stdout, stderr = child.communicate(pending_input, timeout=min(PARENT_CHECK_INTERVAL, remaining))
                break
            except subprocess.TimeoutExpired:
                pending_input = None
        if os.getppid() != parent:
            return 0
        if rewake:
            if child.returncode == 2 and not stdout and stderr.startswith(BOARD_MARKER.encode()):
                sys.stderr.buffer.write(stderr)
                sys.stderr.buffer.flush()
                return 2
            return 0
        if child.returncode == 0 and stdout.strip():
            output = json.loads(stdout)
            if isinstance(output, dict):
                sys.stdout.buffer.write(stdout)
        if stderr:
            sys.stderr.buffer.write(stderr[-2000:])
    except Exception as exc:
        if not rewake:
            print('SessionBoard observation unavailable: ' + type(exc).__name__, file=sys.stderr)
    return 0


if __name__ == '__main__':
    sys.exit(main())
