#!/usr/bin/env python3
"""Antigravity official Sidecar worker: bridge loopback SessionBoard jobs to `agentapi`.

Runs inside this project's immutable runtime release (supervised by
`plugins/session-board-antigravity/sidecars/app_bridge/bridge_client.py`).
Only talks to 127.0.0.1 SessionBoard using `X-Board-Token` and invokes
Antigravity's own `agentapi` CLI (`send-message` / `new-conversation`).
"""
import http.client
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import signal
import subprocess
import sys
import threading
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
DEFAULT_DATA_DIR = (
    Path.home() / _identity.DATA_DIR_PARENT / _identity.DATA_DIR_NAME
    if _identity else Path.home() / '.codex/session-board-ui'
)
DEFAULT_PORT = _identity.DEFAULT_PORT if _identity else 50544
POLL_HTTP_TIMEOUT = 25
COMPLETE_HTTP_TIMEOUT = 10
AGENTAPI_TIMEOUT = 3600
MAX_CONCURRENT_JOBS = 8
RETRY_SLEEP = 2.0
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
UUID_RE = re.compile(r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}', re.IGNORECASE)
_CONV_ID_KEYS = (
    'conversation_id',
    'conversationId',
    'new_conversation_id',
    'newConversationId',
    'cascade_id',
    'cascadeId',
    'new_cascade_id',
    'newCascadeId',
    'id',
    'session_id',
    'sessionId',
)
_NESTED_CONTAINER_KEYS = (
    'response',
    'result',
    'data',
    'conversation',
    'newConversation',
    'new_conversation',
    'event',
    'payload',
)
_EXPLICIT_TEXT_CONV_RE = re.compile(
    r'(?:conversation|cascade|session)(?:[\s_-]+id)?[\s:=]+[\'"]?'
    r'([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})',
    re.IGNORECASE,
)
_NON_CONV_PREFIX_RE = re.compile(
    r'(?:project|workspace|launch|request|root(?:_session)?|draft|job|parent)(?:[\s_-]*id)?[\s:=\\"\']{0,8}$',
    re.IGNORECASE,
)
MODEL_RE = re.compile(r'^[A-Za-z0-9._-]{1,100}$')
TITLE_RE = re.compile(r'^(?!-)[\w .@#·:：()（）\[\]【】+…,，、—–-]{1,80}$')
_TITLE_DISALLOWED_CHAR_RE = re.compile(r'[^\w .@#·:：()（）\[\]【】+…,，、—–-]')
_TITLE_TAG_RE = re.compile(r'<[^>]{1,120}>')


def sanitize_title(raw_title, *, max_len=80):
    """Normalize a board/worker title for `agentapi new-conversation --title=...`."""
    if not isinstance(raw_title, str):
        return None
    text = _TITLE_TAG_RE.sub(' ', raw_title)
    text = _TITLE_DISALLOWED_CHAR_RE.sub(' ', text)
    text = ' '.join(text.split()).lstrip('-').strip()
    if not text:
        return None
    limit = max(1, min(int(max_len or 80), 80))
    if len(text) > limit:
        text = text[: max(1, limit - 1)].rstrip() + '…'
    return text if TITLE_RE.fullmatch(text) else None
UNSUPPORTED_SEND_MODEL_FLAG_RE = re.compile(
    r'(?:\b(?:unknown|unrecognized|unsupported|unexpected|invalid)\s+(?:(?:command.line)\s+)?'
    r'(?:flag|option|argument)s?\b|\bflag provided but not defined\b)'
    r'[^\r\n]*?(?<![\w-])-{1,2}(?:as-user|model)(?![\w-])',
    re.IGNORECASE,
)


def is_unsupported_send_model_error(stdout, stderr=''):
    text = '\n'.join(value for value in (stdout, stderr) if isinstance(value, str))
    return bool(UNSUPPORTED_SEND_MODEL_FLAG_RE.search(text) or
                re.search(r'--as-user can only be used by a sidecar', text, re.IGNORECASE))


def probe_send_model_support(base_cmd, has_agentapi, *, run=subprocess.run, timeout=5.0):
    if not has_agentapi:
        return False
    try:
        proc = run([*base_cmd, 'send-message', '--help'], capture_output=True, text=True, timeout=timeout)
        output = '\n'.join(value for value in (proc.stdout, proc.stderr) if isinstance(value, str))
        return proc.returncode == 0 and all(
            re.search(r'(?<![\w-])-{1,2}' + flag + r'(?![\w-])', output)
            for flag in ('as-user', 'model'))
    except (OSError, subprocess.SubprocessError):
        return False


def extract_sidecar_hub_port(env=None):
    env = os.environ if env is None else env
    address = env.get('ANTIGRAVITY_LS_ADDRESS')
    if not isinstance(address, str):
        return None
    match = re.fullmatch(r'(?:https?://)?(?:[A-Za-z0-9_.-]+|\[[0-9a-fA-F:]+\]):([0-9]{1,5})', address.strip())
    if match:
        port = int(match.group(1))
        if 1 <= port <= 65535:
            return port
    return None


def resolve_agentapi(env=None):
    """Resolve `agentapi` following Antigravity 2.34's Sidecar convention."""
    env = os.environ if env is None else env
    exe = env.get('ANTIGRAVITY_AGENTAPI_EXE')
    if exe:
        has_agentapi = os.path.isfile(exe) and os.access(exe, os.X_OK)
        return [exe, 'agentapi'], has_agentapi
    found = shutil.which('agentapi', path=env.get('PATH'))
    return [found or 'agentapi'], bool(found)


def uuids_in_text(text):
    """Return a lowercase set of all UUID substrings present in `text`."""
    if not isinstance(text, str) or not text:
        return set()
    return {m.group(0).lower() for m in UUID_RE.finditer(text)}


def extract_conversation_id(stdout, stderr='', exclude_ids=()):
    """Find a canonical lowercase UUID from agentapi new-conversation stdout/stderr."""
    excluded = {str(x).lower() for x in (exclude_ids or ()) if x}

    def _from_dict(obj):
        if not isinstance(obj, dict):
            return None
        for key in _CONV_ID_KEYS:
            value = obj.get(key)
            if isinstance(value, str):
                match = UUID_RE.search(value)
                if match and match.group(0).lower() not in excluded:
                    return match.group(0).lower()
        for nested_key in _NESTED_CONTAINER_KEYS:
            found = _from_dict(obj.get(nested_key))
            if found:
                return found
        return None

    for text in (stdout, stderr):
        if not isinstance(text, str) or not text.strip():
            continue
        parsed = None
        is_json = False
        try:
            parsed = json.loads(text)
            is_json = True
        except ValueError:
            parsed = None
        if is_json:
            if isinstance(parsed, dict):
                found = _from_dict(parsed)
                if found:
                    return found
                # Structured JSON without a recognized conversation-ID field must never
                # fall through to raw regex scanning (echoed prompt/error/projectId UUIDs).
                continue
            if isinstance(parsed, str):
                match = UUID_RE.fullmatch(parsed.strip())
                if match and match.group(0).lower() not in excluded:
                    return match.group(0).lower()
            continue
        for match in _EXPLICIT_TEXT_CONV_RE.finditer(text):
            cand = match.group(1).lower()
            if cand not in excluded:
                return cand
        for match in UUID_RE.finditer(text):
            cand = match.group(0).lower()
            if cand in excluded:
                continue
            prefix = text[max(0, match.start() - 40):match.start()]
            if _NON_CONV_PREFIX_RE.search(prefix):
                continue
            return cand
    return None


def execute_job(job, base_cmd, has_agentapi, *, run=subprocess.run, timeout=AGENTAPI_TIMEOUT):
    """Execute one Sidecar job (`send_message` or `new_conversation`) via `agentapi`."""
    job_id = job.get('job_id')
    kind = job.get('kind')
    if not has_agentapi:
        return {
            'job_id': job_id,
            'ok': False,
            'returncode': 127,
            'stdout': '',
            'stderr': 'agentapi command is not available in Sidecar environment',
            'conversation_id': None,
        }
    sends_model = False
    if kind == 'send_message':
        native_id = str(job.get('native_session_id') or '')
        prompt = str(job.get('prompt') or '')
        safe_prompt = (' ' + prompt) if prompt.startswith('-') else prompt
        cmd = [*base_cmd, 'send-message']
        model = job.get('model')
        sends_model = isinstance(model, str) and bool(MODEL_RE.fullmatch(model))
        if sends_model:
            cmd.extend(['--as-user', f'--model={model}'])
        cmd.extend([native_id, safe_prompt])
    elif kind == 'new_conversation':
        prompt = str(job.get('prompt') or '')
        model = job.get('model')
        cmd = [*base_cmd, 'new-conversation']
        if isinstance(model, str):
            cleaned_model = model.strip()
            if cleaned_model and MODEL_RE.fullmatch(cleaned_model):
                cmd.append(f'--model={cleaned_model}')
        title = job.get('title')
        if isinstance(title, str) and TITLE_RE.fullmatch(title.strip()):
            cmd.append(f'--title={title.strip()}')
        cmd += ['--', prompt]
    else:
        return {
            'job_id': job_id,
            'ok': False,
            'returncode': 2,
            'stdout': '',
            'stderr': f'unsupported Sidecar job kind: {kind}',
            'conversation_id': None,
        }
    options = {}
    if project_id := job.get('project_id'):
        options['env'] = {**os.environ, 'ANTIGRAVITY_PROJECT_ID': project_id}
    try:
        proc = run(cmd, capture_output=True, text=True, timeout=timeout, **options)
        rc = int(proc.returncode)
        stdout = proc.stdout or ''
        stderr = proc.stderr or ''
    except subprocess.TimeoutExpired as exc:
        rc = 124
        stdout = exc.stdout.decode('utf-8', 'replace') if isinstance(exc.stdout, bytes) else (exc.stdout or '')
        stderr = (exc.stderr.decode('utf-8', 'replace') if isinstance(exc.stderr, bytes) else (exc.stderr or '')) or 'agentapi timed out'
    except OSError as exc:
        rc = 127
        stdout = ''
        stderr = str(exc)
    unsupported_send_model = bool(rc and sends_model and is_unsupported_send_model_error(stdout, stderr))
    if unsupported_send_model:
        stderr = (
            '当前 Antigravity 桌面端不支持在续写时指定模型。请升级 Antigravity 桌面端，'
            '或省略派单中的 effort 覆盖后重试，也可改用命令行通道。\n' + stderr
        )
    conv_id = None
    if kind == 'new_conversation' and rc == 0:
        exclude = uuids_in_text(job.get('prompt'))
        for key in ('launch_id', 'session_id', 'native_session_id', 'root_session_id', 'project_id'):
            exclude.update(uuids_in_text(job.get(key)))
        extra_excludes = job.get('exclude_ids')
        if isinstance(extra_excludes, (list, tuple, set, frozenset)):
            for item in extra_excludes:
                exclude.update(uuids_in_text(item))
        conv_id = extract_conversation_id(stdout, stderr, exclude_ids=exclude)
    return {
        'job_id': job_id,
        'ok': rc == 0,
        **({'unsupported_send_model': True} if unsupported_send_model else {}),
        'returncode': rc,
        'stdout': stdout[:4000],
        'stderr': stderr[:4000],
        'conversation_id': conv_id,
    }


def log_error(data_dir, job, result):
    """Append concise JSONL diagnostics to `DATA/antigravity-sidecar.log` on failure."""
    try:
        data_dir = Path(data_dir)
        data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        entry = {
            'time': round(time.time(), 3),
            'job_id': job.get('job_id'),
            'kind': job.get('kind'),
            'native_session_id': job.get('native_session_id'),
            'returncode': result.get('returncode'),
            'stderr': (result.get('stderr') or '')[:500],
            'stdout': (result.get('stdout') or '')[:500],
        }
        fd = os.open(
            str(data_dir / 'antigravity-sidecar.log'),
            os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW,
            0o600,
        )
        with os.fdopen(fd, 'w', encoding='utf-8') as out:
            out.write(json.dumps(entry, ensure_ascii=False) + '\n')
    except OSError:
        pass


def read_token(data_dir):
    try:
        return (Path(data_dir) / 'token').read_text(encoding='utf-8').strip()
    except (OSError, UnicodeError):
        return ''


def post_board(port, path, payload, token, *, timeout=POLL_HTTP_TIMEOUT):
    conn = http.client.HTTPConnection('127.0.0.1', int(port), timeout=timeout)
    try:
        conn.request(
            'POST',
            path,
            body=json.dumps(payload, ensure_ascii=False).encode('utf-8'),
            headers={'Content-Type': 'application/json', 'X-Board-Token': token},
        )
        resp = conn.getresponse()
        raw = resp.read(MAX_RESPONSE_BYTES + 1)
        data = json.loads(raw) if raw.strip() else {}
        return resp.status, data
    finally:
        conn.close()


def _default_ensure_server(root, data_dir, timeout=2):
    from service_control import ensure_server
    return ensure_server(root=root, data_dir=data_dir, timeout=timeout)


def run_worker(
    *,
    data_dir=None,
    port=None,
    env=None,
    stop_event=None,
    run=subprocess.run,
    ensure_fn=_default_ensure_server,
    poll_timeout=POLL_HTTP_TIMEOUT,
    retry_sleep=RETRY_SLEEP,
    poll_wait_seconds=None,
    max_concurrent=MAX_CONCURRENT_JOBS,
):
    """Long-poll loopback SessionBoard and execute Antigravity `agentapi` jobs concurrently."""
    env = os.environ if env is None else env
    data = Path(data_dir or env.get(_ENV_DATA_DIR) or DEFAULT_DATA_DIR)
    port = int(port if port is not None else env.get(_ENV_PORT, str(DEFAULT_PORT)))
    stop = stop_event or threading.Event()
    worker_id = f'agy-sidecar-{os.getpid()}-{secrets.token_hex(4)}'
    sem = threading.BoundedSemaphore(max(1, int(max_concurrent)))

    support_cache = {}
    support_lock = threading.Lock()

    def _sleep(seconds):
        stop.wait(timeout=seconds)

    def _run_and_report(job, base_cmd, has_agentapi, initial_token):
        try:
            with sem:
                result = execute_job(job, base_cmd, has_agentapi, run=run)
            if result.get('unsupported_send_model'):
                with support_lock:
                    support_cache[tuple(base_cmd)] = False
            if not result['ok']:
                log_error(data, job, result)
            for attempt in range(2):
                cur_token = initial_token if attempt == 0 else read_token(data)
                if not cur_token:
                    break
                try:
                    c_status, _ = post_board(
                        port,
                        '/internal/antigravity-sidecar/complete',
                        result,
                        cur_token,
                        timeout=COMPLETE_HTTP_TIMEOUT,
                    )
                    if c_status == 200 or c_status != 403:
                        break
                except (OSError, http.client.HTTPException, ValueError):
                    break
        except Exception as exc:
            log_error(data, job, {'returncode': 1, 'stderr': f'worker exception: {exc}', 'stdout': ''})

    while not stop.is_set():
        if (data / 'service-disabled.json').is_file():
            _sleep(retry_sleep)
            continue
        token = read_token(data)
        if not token:
            try:
                ensure_fn(root=ROOT, data_dir=data, timeout=2)
            except Exception:
                pass
            _sleep(retry_sleep)
            continue

        base_cmd, has_agentapi = resolve_agentapi(env)
        with support_lock:
            key = tuple(base_cmd)
            if key not in support_cache:
                support_cache[key] = probe_send_model_support(base_cmd, has_agentapi, run=run)
            supports_send_model = support_cache[key]
        poll_body = {
            'worker_id': worker_id,
            'pid': os.getpid(),
            'has_agentapi': has_agentapi,
            'supports_send_model': supports_send_model,
        }
        hub_port = extract_sidecar_hub_port(env)
        if hub_port is not None:
            poll_body['hub_port'] = hub_port
        if poll_wait_seconds is not None:
            poll_body['wait_seconds'] = poll_wait_seconds
        try:
            status, body = post_board(port, '/internal/antigravity-sidecar/poll', poll_body, token, timeout=poll_timeout)
        except (ConnectionRefusedError, OSError, http.client.HTTPException):
            if stop.is_set():
                break
            try:
                ensure_fn(root=ROOT, data_dir=data, timeout=2)
            except Exception:
                pass
            _sleep(retry_sleep)
            continue
        except ValueError:
            _sleep(retry_sleep)
            continue

        if status == 403:
            _sleep(min(retry_sleep, 0.5))
            continue
        if status != 200 or not isinstance(body, dict):
            _sleep(retry_sleep)
            continue

        job = body.get('job')
        if not isinstance(job, dict) or not job.get('job_id'):
            continue

        threading.Thread(
            target=_run_and_report,
            args=(job, base_cmd, has_agentapi, token),
            daemon=True,
            name=f"agy-job-{str(job['job_id'])[:12]}",
        ).start()


def main():
    stop_event = threading.Event()

    def _on_signal(_signum, _frame):
        stop_event.set()
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)
    signal.signal(signal.SIGHUP, _on_signal)
    try:
        run_worker(stop_event=stop_event)
    except SystemExit:
        return 0
    return 0


if __name__ == '__main__':
    sys.exit(main())
