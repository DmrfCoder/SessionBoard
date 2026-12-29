"""Run only this project's Hook; observation failures never block the host."""
import http.client
import json
import os
from pathlib import Path
import subprocess
import sys

DATA = Path.home() / '.codex/session-board-ui'
SHORT_TIMEOUT = 10


def diagnostic(message):
    print('SessionBoard observation unavailable: ' + message, file=sys.stderr)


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
    if provider and provider != 'codex':
        return
    fields = [('cli_runner', os.environ.get(selected + 'CLI_RUNNER') == '1'),
              ('root_session_id', root_session)]
    inherited = False
    for key, value in fields:
        if key not in payload and value:
            payload[key] = value
            inherited = True
    if inherited:
        payload['cli_runner_env'] = True
        payload['hook_ppid'] = os.getppid()
        if provider:
            payload.setdefault('cli_provider', provider)


def main():
    if os.environ.get('TOWER_IGNORE_SESSION') == '1' or os.environ.get('SESSION_BOARD_IGNORE') == '1':
        return 0
    try:
        data = Path(os.environ.get('BOARD_DATA_DIR') or DATA)
        if (data / 'service-disabled.json').is_file():
            return 0
        raw = sys.stdin.buffer.read()
        payload = json.loads(raw)
        events = {'UserPromptSubmit', 'PreInvocation', 'SessionStart', 'PreToolUse', 'Stop', 'Interrupt'}
        if not isinstance(payload, dict) or payload.get('hook_event_name') not in events:
            return 0
        source = payload.get('source')
        if (payload.get('thread_source') == 'subagent' or isinstance(source, dict) and 'subagent' in source
                or payload.get('ephemeral') is True
                or 'transcript_path' in payload and not payload.get('transcript_path')):
            return 0
        _enrich_runner_identity(payload)
        registered = False
        try:
            token = (data / 'token').read_text().strip()
            if token:
                event = payload.get('hook_event_name')
                timeout = 8 if event in {'UserPromptSubmit', 'PreInvocation'} else 5 if event in {'PreToolUse', 'Stop'} else 4
                status, value = post('/internal/board-hooks', payload, token, timeout)
                if status == 200:
                    registered = True
                    emit(value.get('output'))
                    return 0
                if status in {400, 403}:
                    diagnostic('board answered HTTP ' + str(status))
                    return 0
        except Exception:
            if registered:
                return 0
            pass  # Offline runtime retains startup and spool handling.
        location = json.loads((data / 'runtime-location.json').read_text())
        root = Path(location['root']).resolve()
        if (data / 'runtime/releases').resolve() not in root.parents:
            raise ValueError('invalid independent board runtime')
        env = dict(os.environ)
        for name in ('CONTEXT_DATA_DIR', 'NATIVE_RELAY_DATA_DIR', 'CODEX_SESSION_BOARD_DATA'):
            env.pop(name, None)
        env.update(BOARD_DATA_DIR=str(data), PLUGIN_DATA=str(data))
        result = subprocess.run([sys.executable, '-B', str(root / 'scripts/hook.py')],
            input=raw, capture_output=True, env=env, timeout=SHORT_TIMEOUT)
        if result.stderr:
            sys.stderr.buffer.write(result.stderr)
        if result.returncode:
            diagnostic('hook exited with status ' + str(result.returncode))
            return 0
        if result.stdout.strip():
            output = json.loads(result.stdout)
            if not isinstance(output, dict):
                raise ValueError('invalid board Hook response')
            # A valid guard belongs to this board's own preview turn. Preserve
            # its complete response; never synthesize host or workflow denials.
            sys.stdout.buffer.write(result.stdout)
    except Exception as exc:
        diagnostic(type(exc).__name__ + ': ' + str(exc)[:200])
    return 0


if __name__ == '__main__':
    sys.exit(main())
