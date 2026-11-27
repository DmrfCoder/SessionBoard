"""Non-interactive streaming Turbo CLI runner for Claude (`claude -p`) and Antigravity (`agy -p`).

Runs both board-created sessions ("+ 新建") and board follow-ups on existing
Desktop App / CLI sessions without detached `screen` sessions or manual
permission prompts. Supports instant process-group interruption (`interrupt()`).
"""
import json
import os
from pathlib import Path
import re
import shlex
import signal
import subprocess
import sys
import threading
import time
import uuid

import antigravity_launch
import antigravity_statusline
import claude_launch
import claude_statusline
from observed_sessions import clean_model_name

UUID_RE = re.compile(r'^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$', re.IGNORECASE)
MODEL_RE = re.compile(r'^[A-Za-z0-9._-]{1,100}$')
EFFORTS = ('low', 'medium', 'high', 'xhigh', 'max')

_DISK_ERROR_PATTERNS = (
    'disk i/o error',
    'database or disk is full',
    'no space left on device',
)


def _friendly_turn_error(err):
    if not isinstance(err, str):
        return err
    text = err.strip()
    if not text or '磁盘空间不足或读写异常' in text:
        return err
    lower = text.lower()
    if any(pattern in lower for pattern in _DISK_ERROR_PATTERNS):
        return '磁盘空间不足或读写异常（' + text + '），请清理本机磁盘空间后重试'
    return err


def clean_cli_env(*, root_session_id=None, launch_id=None, data_dir=None, port=None):
    """Build a clean subprocess environment tagged as a board-managed CLI runner."""
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(('CLAUDE_CODE_', 'CLAUDE_AGENT_SDK_', 'ANTIGRAVITY_'))
        and key not in {'CLAUDECODE', 'CLAUDE_PID'}
    }
    env.setdefault('TERM', 'xterm-256color')
    env.setdefault('LANG', 'en_US.UTF-8')
    env['SESSION_BOARD_CLI_RUNNER'] = '1'
    if root_session_id:
        env['SESSION_BOARD_ROOT_SESSION'] = str(root_session_id)
    if launch_id:
        env['SESSION_BOARD_AGY_LAUNCH_ID'] = str(launch_id)
    if data_dir:
        env['BOARD_DATA_DIR'] = str(data_dir)
    if port:
        env['BOARD_PORT'] = str(port)
    return env


def validate_model_effort(provider, model, effort):
    if model is not None:
        if not isinstance(model, str) or not MODEL_RE.fullmatch(model):
            raise ValueError('不支持的模型名称')
        if provider == 'claude' and model not in claude_launch.MODELS and not model.startswith('claude-'):
            raise ValueError('不支持的 Claude 模型')
    if effort is not None:
        if effort not in EFFORTS:
            raise ValueError('不支持的思考深度')


def build_claude_command(
    cwd,
    prompt,
    *,
    mode='new',
    target_native_id=None,
    source_native_id=None,
    title=None,
    model=None,
    effort=None,
    read_only=False,
    readable=(),
    upload_dirs=(),
    usage_path=None,
    claude_bin=None,
    config_path=None,
):
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError('prompt')
    validate_model_effort('claude', model, effort)
    claude = claude_bin or claude_launch.resolve_claude()
    if not claude:
        raise RuntimeError('本机没有找到 claude 命令行')

    command = [
        claude,
        '-p',
        '--permission-mode', 'bypassPermissions',
        '--output-format', 'stream-json',
        '--verbose',
    ]
    if mode == 'new':
        if not target_native_id:
            target_native_id = str(uuid.uuid4())
        command += ['--session-id', str(target_native_id)]
        name = (title or prompt.strip().splitlines()[0] or 'Claude 任务')[:80]
        if name:
            command += ['--name', name]
    elif mode == 'fork':
        if not source_native_id or not target_native_id:
            raise ValueError('fork requires source_native_id and target_native_id')
        command += ['--resume', str(source_native_id), '--fork-session', '--session-id', str(target_native_id)]
    elif mode == 'resume':
        if not target_native_id:
            raise ValueError('resume requires target_native_id')
        command += ['--resume', str(target_native_id)]
    else:
        raise ValueError(f'unsupported claude mode: {mode}')

    if read_only:
        command += ['--disallowedTools', 'Bash,Edit,Write,NotebookEdit']
    if model:
        command += ['--model', model]
    if effort:
        command += ['--effort', effort]

    settings = {}
    if cwd:
        skipped = claude_launch.undecided_mcp_servers(cwd, config_path)
        if skipped:
            settings['disabledMcpjsonServers'] = skipped
    files = [str(Path(p)) for p in readable if p]
    if files:
        settings['permissions'] = {'allow': ['Read(/' + p + ')' for p in files if Path(p).is_absolute()]}
    exempt = []
    for folder in upload_dirs or ():
        folder = str(folder)
        if Path(folder).is_absolute():
            for spelling in (folder, os.path.realpath(folder)):
                if spelling not in exempt:
                    exempt.append(spelling)
    if exempt:
        settings.setdefault('permissions', {})['blockReadsExemptPaths'] = exempt
    if usage_path is not None and not claude_launch.has_status_line(cwd):
        script = Path(__file__).resolve().with_name('claude_statusline.py')
        settings['statusLine'] = {
            'type': 'command',
            'padding': 0,
            'command': ' '.join(shlex.quote(str(part)) for part in (sys.executable, '-B', script, usage_path)),
        }
    if settings:
        command += ['--settings', json.dumps(settings, ensure_ascii=False)]

    command += ['--', prompt.strip()]
    return command


def build_antigravity_command(
    cwd,
    prompt,
    *,
    mode='new',
    target_native_id=None,
    model=None,
    effort=None,
    extra_dirs=(),
    data_dir=None,
    agy_bin=None,
):
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError('prompt')
    validate_model_effort('antigravity', model, effort)
    agy = agy_bin or antigravity_launch.resolve_agy()
    if not agy:
        raise RuntimeError('本机没有找到 agy 命令行')

    command = [
        agy,
        '--dangerously-skip-permissions',
        '--output-format', 'stream-json',
    ]
    if mode == 'resume':
        if not target_native_id:
            raise ValueError('resume requires target_native_id')
        command += ['--conversation', str(target_native_id)]
    elif mode not in {'new', 'handoff'}:
        raise ValueError(f'unsupported antigravity mode: {mode}')

    seen_dirs = set()
    for folder in ([cwd] if cwd else []) + list(extra_dirs or ()):
        if not folder:
            continue
        folder_str = str(folder)
        if Path(folder_str).is_absolute() and folder_str not in seen_dirs:
            seen_dirs.add(folder_str)
            command += ['--add-dir', folder_str]

    if model:
        command += ['--model', model]
    if effort:
        command += ['--effort', effort]

    if data_dir is not None and not antigravity_statusline.has_custom_status_line(data_dir):
        script = Path(data_dir) / antigravity_statusline.INSTALLED_SCRIPT
        if not script.is_file():
            script = Path(__file__).resolve().with_name('antigravity_statusline.py')
        command += [
            '--settings',
            json.dumps({'statusLine': antigravity_statusline.status_line_spec(data_dir, script_path=script)}),
        ]

    command.append(f'--prompt={prompt.strip()}')
    return command


def _extract_session_uuid(record):
    for key in ('conversation_id', 'conversationId', 'session_id', 'sessionId'):
        val = record.get(key)
        if isinstance(val, str) and UUID_RE.fullmatch(val.strip()):
            return val.strip().lower()
    return None


def _extract_text_and_model(record):
    text = None
    model = clean_model_name(record.get('model')) or clean_model_name(record.get('modelName'))

    kind = record.get('type')
    if kind == 'assistant' and isinstance(record.get('message'), dict):
        msg = record['message']
        msg_model = clean_model_name(msg.get('model'))
        if msg_model:
            model = msg_model
        parts = msg.get('content')
        if isinstance(parts, list):
            chunks = [p.get('text', '').strip() for p in parts
                      if isinstance(p, dict) and p.get('type') == 'text' and isinstance(p.get('text'), str) and p['text'].strip()]
            if chunks:
                text = '\n\n'.join(chunks)
    elif kind == 'result':
        res = record.get('result')
        if isinstance(res, str) and res.strip():
            text = res.strip()
    else:
        for key in ('content', 'text', 'response'):
            val = record.get(key)
            if isinstance(val, str) and val.strip():
                text = val.strip()
                break
    return text, model


def _extract_error(record):
    if record.get('is_error') is True:
        res = record.get('result') or record.get('error')
        if isinstance(res, str) and res.strip():
            return res.strip()
        return 'CLI 执行返回错误'
    if record.get('type') == 'error':
        err = record.get('error') or record.get('message')
        if isinstance(err, dict):
            err = err.get('message') or json.dumps(err, ensure_ascii=False)
        if isinstance(err, str) and err.strip():
            return err.strip()
    return None


class CliTurnRunner:
    """Manage one non-interactive `claude -p` or `agy -p` turn in a background thread."""

    def __init__(
        self,
        provider,
        *,
        root_session_id,
        cwd,
        command,
        env=None,
        target_native_id=None,
        clean_prompt='',
        read_only=False,
        turn_id=None,
        data_dir=None,
        on_change=None,
        on_session_id=None,
        on_complete=None,
        popen=None,
    ):
        self.provider = provider
        self.root_session_id = root_session_id
        self.cwd = cwd
        self.command = list(command)
        self.env = env
        self.native_session_id = target_native_id
        self.clean_prompt = clean_prompt
        self.read_only = bool(read_only)
        self.active_turn_id = turn_id or f'{provider}-{uuid.uuid4().hex[:12]}'
        self.data_dir = Path(data_dir) if data_dir else None
        self.on_change = on_change or (lambda *a, **k: None)
        self.on_session_id = on_session_id
        self.on_complete = on_complete
        self._popen = popen or subprocess.Popen

        self.process = None
        self.completed = False
        self.stop_requested = threading.Event()
        self.session_ready = threading.Event()
        if self.native_session_id:
            self.session_ready.set()
        self.latest_text = ''
        self.detected_model = None
        self.stream_error = None
        self._lock = threading.Lock()

    def _notify_session_id(self, native_id):
        with self._lock:
            if self.native_session_id is not None and self.native_session_id != native_id:
                return False
            changed = self.native_session_id != native_id
            self.native_session_id = native_id
        self.session_ready.set()
        if changed and self.on_session_id is not None:
            try:
                self.on_session_id(native_id, self)
            except Exception:
                pass
        return True

    def bind_external_native_id(self, native_id):
        """Allow SessionStart Hook correlation to bind `native_session_id` immediately."""
        if isinstance(native_id, str) and UUID_RE.fullmatch(native_id):
            return self._notify_session_id(native_id.lower())
        return False

    def _terminate_process_group(self):
        proc = self.process
        if proc is None or proc.poll() is not None:
            return
        pid = getattr(proc, 'pid', None)
        for sig, wait_s in ((signal.SIGINT, 0.6), (signal.SIGTERM, 1.2), (signal.SIGKILL, 0.5)):
            if proc.poll() is not None:
                return
            try:
                if isinstance(pid, int) and pid > 0:
                    os.killpg(pid, sig)
                else:
                    proc.terminate() if sig != signal.SIGKILL else proc.kill()
            except ProcessLookupError:
                return
            except OSError:
                try:
                    proc.terminate() if sig != signal.SIGKILL else proc.kill()
                except OSError:
                    return
            deadline = time.monotonic() + wait_s
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    return
                time.sleep(0.05)

    def interrupt(self):
        """Immediately stop the CLI subprocess group."""
        if self.completed:
            return False
        self.stop_requested.set()
        threading.Thread(target=self._terminate_process_group, daemon=True, name='cli-runner-stop').start()
        return True

    def run(self):
        stderr_chunks = []

        def _drain_stderr(stream):
            try:
                while True:
                    chunk = stream.readline()
                    if not chunk:
                        break
                    stderr_chunks.append(chunk)
                    if len(stderr_chunks) > 80:
                        stderr_chunks.pop(0)
            except Exception:
                pass

        try:
            run_cwd = self.cwd if (self.cwd and os.path.isdir(self.cwd)) else None
            self.process = self._popen(
                self.command,
                cwd=run_cwd,
                env=self.env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding='utf-8',
                errors='replace',
                bufsize=1,
                start_new_session=True,
            )
            if self.stop_requested.is_set():
                self._terminate_process_group()
            if self.root_session_id:
                self.on_change(self.root_session_id, status='running', error=None, turn_id=self.active_turn_id)

            err_thread = threading.Thread(target=_drain_stderr, args=(self.process.stderr,), daemon=True)
            err_thread.start()

            last_ping = 0.0
            if self.process.stdout is not None:
                for raw_line in self.process.stdout:
                    line = raw_line.strip()
                    if not line:
                        continue
                    try:
                        record = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(record, dict):
                        continue
                    found_uuid = _extract_session_uuid(record)
                    if found_uuid:
                        self._notify_session_id(found_uuid)
                    if (self.provider == 'claude' and self.data_dir is not None
                            and isinstance(record.get('rate_limits'), dict)):
                        try:
                            claude_statusline.record(record, self.data_dir / 'claude-plan-usage.json')
                        except Exception:
                            pass
                    text, model = _extract_text_and_model(record)
                    if model:
                        self.detected_model = model
                    if text:
                        self.latest_text = text[-8000:]
                    err = _extract_error(record)
                    if err:
                        self.stream_error = err[:800]
                    now = time.monotonic()
                    if self.root_session_id and now - last_ping >= 0.4:
                        last_ping = now
                        self.on_change(
                            self.root_session_id,
                            status='running',
                            turn_id=self.active_turn_id,
                            model=self.detected_model,
                        )

            err_thread.join(timeout=1.5)
            rc = self.process.wait(timeout=5)

            if self.stop_requested.is_set():
                self.completed = True
                if self.root_session_id:
                    self.on_change(
                        self.root_session_id,
                        status='failed',
                        stopped=True,
                        error='这条追问已在看板上停止，没有执行完',
                    )
                return

            if rc == 0 and not self.stream_error:
                self.completed = True
                if self.on_complete is not None:
                    try:
                        self.on_complete(self)
                    except Exception:
                        pass
                if self.root_session_id:
                    self.on_change(
                        self.root_session_id,
                        status='completed',
                        error=None,
                        model=self.detected_model,
                    )
                if self.provider == 'antigravity' and self.data_dir is not None:
                    try:
                        antigravity_statusline.trigger_background_sample(self.data_dir)
                    except Exception:
                        pass
                elif self.provider == 'claude' and self.data_dir is not None:
                    try:
                        claude_statusline.trigger_background_sample(self.data_dir, min_age=15)
                    except Exception:
                        pass
            else:
                self.completed = True
                stderr_tail = ''.join(stderr_chunks).strip()[-600:]
                reason = self.stream_error or stderr_tail or f'{self.provider} CLI 异常退出（code {rc}）'
                if self.root_session_id:
                    self.on_change(self.root_session_id, status='failed', error=_friendly_turn_error(reason)[:800])
        except Exception as exc:
            self.completed = True
            self.session_ready.set()
            if self.root_session_id:
                try:
                    self.on_change(self.root_session_id, status='failed', error=_friendly_turn_error(str(exc))[:800])
                except Exception:
                    pass
        finally:
            self.session_ready.set()
            if self.process is not None:
                if self.process.poll() is None:
                    self._terminate_process_group()
                for stream in (self.process.stdout, self.process.stderr):
                    if stream is not None:
                        try:
                            stream.close()
                        except OSError:
                            pass

    def start(self):
        threading.Thread(
            target=self.run,
            daemon=True,
            name=f'cli-{self.provider}-{(self.root_session_id or "new")[:8]}',
        ).start()
        return self
