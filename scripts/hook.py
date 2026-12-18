#!/usr/bin/env python3
"""Report this project's host Hooks to its independent local service."""
import json
import os
from pathlib import Path
import sys
from urllib import error as urllib_error, request

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(1, str(ROOT))

try:
    from tatai import identity as _identity
except ImportError:
    _identity = None

_ENV_DATA_DIR = _identity.ENV_DATA_DIR if _identity else 'BOARD_DATA_DIR'
_ENV_PORT = _identity.ENV_PORT if _identity else 'BOARD_PORT'
_ENV_CLI_RUNNER = _identity.ENV_CLI_RUNNER if _identity else 'SESSION_BOARD_CLI_RUNNER'
_ENV_ROOT_SESSION = _identity.ENV_ROOT_SESSION if _identity else 'SESSION_BOARD_ROOT_SESSION'
_DEFAULT_PORT = str(_identity.DEFAULT_PORT) if _identity else '50544'
_DEFAULT_DATA_DIR = (
    Path.home() / _identity.DATA_DIR_PARENT / _identity.DATA_DIR_NAME
    if _identity else Path.home() / '.codex/session-board-ui'
)

DATA_DIR = Path(os.environ.get(_ENV_DATA_DIR) or _DEFAULT_DATA_DIR)
BASE = 'http://127.0.0.1:' + os.environ.get(_ENV_PORT, _DEFAULT_PORT)
ENTRY_POST_TIMEOUT = 8.0
BLOCKING_POST_TIMEOUT = 5.0
DEFAULT_POST_TIMEOUT = 4.0
ENTRY_TIMEOUT_EVENTS = {'UserPromptSubmit', 'PreInvocation'}
EVENTS = ENTRY_TIMEOUT_EVENTS | {'SessionStart', 'PreToolUse', 'Stop', 'Interrupt'}


def _spool_observation(event):
    try:
        if str(ROOT) not in sys.path:
            sys.path.insert(1, str(ROOT))
        from tatai.core.hook_spool import try_spool_event
        return try_spool_event(DATA_DIR, '/internal/board-hooks', event)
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
        return
    event = None
    posted = False
    try:
        event = json.load(sys.stdin)
        if not isinstance(event, dict) or event.get('hook_event_name') not in EVENTS:
            return
        # Passive monitoring must not intercept child agents or ephemeral headless jobs.
        source = event.get('source')
        if event.get('thread_source') == 'subagent' or isinstance(source, dict) and 'subagent' in source:
            return
        if event.get('ephemeral') is True or ('transcript_path' in event and not event.get('transcript_path')):
            return
        _enrich_runner_identity(event)
        from service_control import ensure_server
        if not ensure_server(root=ROOT, data_dir=DATA_DIR, timeout=1):
            _spool_observation(event)
            return
        token = (DATA_DIR / 'token').read_text().strip()
        req = request.Request(BASE + '/internal/board-hooks',
            data=json.dumps(event, ensure_ascii=False).encode(),
            headers={'Content-Type': 'application/json', 'X-Board-Token': token}, method='POST')
        event_name = event.get('hook_event_name')
        timeout = (ENTRY_POST_TIMEOUT if event_name in ENTRY_TIMEOUT_EVENTS else
                   BLOCKING_POST_TIMEOUT if event_name in {'PreToolUse', 'Stop'} else DEFAULT_POST_TIMEOUT)
        with request.urlopen(req, timeout=timeout) as response:
            result = json.load(response)
            posted = True
        if result.get('output'):
            print(json.dumps(result['output'], ensure_ascii=False))
    except Exception as exc:
        if (
            not posted
            and isinstance(event, dict)
            and not (isinstance(exc, urllib_error.HTTPError) and exc.code in {400, 403})
        ):
            _spool_observation(event)
        # A missing board is never a prerequisite for the original conversation.
        print(f'SessionBoard observation unavailable: {type(exc).__name__}', file=sys.stderr)


if __name__ == '__main__':
    main()
