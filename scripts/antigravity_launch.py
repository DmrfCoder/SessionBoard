"""Start a brand-new interactive Antigravity CLI (`agy`) session for a board "new task".

The session runs in a detached `screen` (`sb-agy-<launchId[:8]>`), never
resuming or modifying an existing conversation. It carries
`SESSION_BOARD_AGY_LAUNCH_ID` so its `SessionStart` / `PreInvocation` Hook
binds the newly generated `conversationId` back to the board draft immediately.
"""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import uuid

import antigravity_statusline
from claude_launch import startup_screen

SCREEN = '/usr/bin/screen'
MAX_PROMPT = 34000
ATTACHMENT_ALLOWANCE = 4000
MODEL_RE = re.compile(r'^[A-Za-z0-9._-]{1,100}$')
EFFORTS = ('low', 'medium', 'high', 'xhigh', 'max')


def resolve_agy():
    found = shutil.which('agy')
    if found and os.access(found, os.X_OK):
        return found
    for candidate in (Path.home() / '.local/bin/agy', Path('/usr/local/bin/agy')):
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def screen_name(launch_id):
    return 'sb-agy-' + str(launch_id)[:8]


def clean_environment(launch_id):
    """Fresh terminal environment carrying only the board's launch correlation ID."""
    env = {key: value for key, value in os.environ.items()
           if not key.startswith(('ANTIGRAVITY_', 'CLAUDE_')) and key not in {'CLAUDECODE', 'CLAUDE_PID'}}
    env.setdefault('TERM', 'xterm-256color')
    env.setdefault('LANG', 'en_US.UTF-8')
    env['SESSION_BOARD_AGY_LAUNCH_ID'] = launch_id
    return env


def board_launched(launch_id, log_dir):
    return isinstance(launch_id, str) and bool(launch_id) and (Path(log_dir) / (launch_id + '.screenrc')).is_file()


def launch(cwd, prompt, *, launch_id=None, run=subprocess.run, agy=None, log_dir=None,
           model=None, effort=None, extra_dirs=(), skip_permissions=True, data_dir=None):
    """Start an interactive `agy` CLI session in detached screen and return `launch_id`."""
    if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > MAX_PROMPT + ATTACHMENT_ALLOWANCE:
        raise ValueError('prompt')
    agy = agy or resolve_agy()
    if not agy:
        raise RuntimeError('本机没有找到 agy 命令行')
    if not os.access(SCREEN, os.X_OK):
        raise RuntimeError('本机没有 screen，无法在后台启动 Antigravity 会话')
    launch_id = str(uuid.UUID(launch_id)) if launch_id else str(uuid.uuid4())
    command = [SCREEN]
    if log_dir is not None:
        log_dir = Path(log_dir)
        log_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        rc = log_dir / (launch_id + '.screenrc')
        rc.write_text(f'logfile {log_dir / (launch_id + ".log")}\nlogfile flush 1\n', encoding='utf-8')
        command += ['-c', str(rc), '-L']
    command += ['-dmS', screen_name(launch_id), agy]
    if skip_permissions:
        command.append('--dangerously-skip-permissions')
    if cwd:
        command += ['--add-dir', str(cwd)]
    for folder in extra_dirs:
        folder = str(folder)
        if not Path(folder).is_absolute():
            raise ValueError('extra_dirs')
        command += ['--add-dir', folder]
    if model is not None:
        if not isinstance(model, str) or not MODEL_RE.fullmatch(model):
            raise ValueError('model')
        command += ['--model', model]
    if effort is not None:
        if effort not in EFFORTS:
            raise ValueError('effort')
        command += ['--effort', effort]
    if data_dir is not None and not antigravity_statusline.has_custom_status_line(data_dir):
        script = Path(data_dir) / antigravity_statusline.INSTALLED_SCRIPT
        if not script.is_file():
            script = Path(__file__).resolve().with_name('antigravity_statusline.py')
        command += ['--settings', json.dumps({'statusLine': antigravity_statusline.status_line_spec(data_dir, script_path=script)})]
    command += ['-i', prompt.strip()]
    result = run(command, cwd=cwd, env=clean_environment(launch_id), capture_output=True, text=True, timeout=20)
    if result.returncode:
        raise RuntimeError('启动 Antigravity 会话失败：' + (result.stderr or result.stdout or '').strip()[:300])
    return launch_id


def launch_terminal(launch_id, log_dir):
    return startup_screen(launch_id, log_dir)
