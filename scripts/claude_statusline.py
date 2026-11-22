"""Status line command that records Claude plan usage for the board.

Claude Code hands its status line the account's plan usage (five-hour and seven-day
windows with reset times) on every refresh. The Claude desktop App only samples that
usage now and then, so the board's Claude quota went stale for hours; this records
the fresher numbers for the board. The Claude integration adds it to the user's
Claude settings when no status line is configured there (the user agreed to this on
2026-11-19), and board-launched sessions get it through --settings. It prints
nothing, so the status line stays empty, reads no credential and fetches nothing.
"""
import json
import os
from pathlib import Path
import sys
import time

DATA_DIR = Path(os.environ.get('SESSION_BOARD_DATA_DIR') or Path.home() / '.codex' / 'session-board-ui')
USAGE_PATH = DATA_DIR / 'claude-plan-usage.json'
WINDOWS = (('five_hour', 300), ('seven_day', 10080))
REFRESH_SECONDS = 30


def _number(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _epoch(value):
    number = _number(value)
    if number is not None:
        return number / 1000 if number > 1e12 else number
    if isinstance(value, str) and value.strip():
        from datetime import datetime
        try:
            return datetime.fromisoformat(value.strip().replace('Z', '+00:00')).timestamp()
        except ValueError:
            return None
    return None


def windows(payload):
    limits = payload.get('rate_limits') if isinstance(payload, dict) else None
    if not isinstance(limits, dict):
        return []
    found = []
    for key, minutes in WINDOWS:
        item = limits.get(key)
        used = _number(item.get('used_percentage')) if isinstance(item, dict) else None
        if used is None:
            continue
        window = {'windowDurationMins': minutes, 'remainingPercent': max(0, min(100, 100 - used))}
        resets_at = _epoch(item.get('resets_at'))
        if resets_at is not None:
            window['resetsAt'] = resets_at
        found.append(window)
    return found


def record(payload, path=USAGE_PATH, now=None):
    """Save the windows when they changed or the last sample is getting old."""
    found = windows(payload)
    if not found:
        return False
    now = time.time() if now is None else now
    try:
        previous = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        previous = {}
    if (isinstance(previous, dict) and previous.get('windows') == found
            and now - (_number(previous.get('sampledAt')) or 0) < REFRESH_SECONDS):
        return False
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.with_name(f'.{path.name}.{os.getpid()}.tmp')
    temporary.write_text(json.dumps({'windows': found, 'sampledAt': now}), encoding='utf-8')
    os.replace(temporary, path)
    return True


INSTALLED_SCRIPT = 'claude-statusline.py'
MARKER = 'claude-statusline.json'


def _user_settings(home=None):
    return (Path(home) if home else Path.home()) / '.claude' / 'settings.json'


def _atomic_write(path, text, mode=0o600):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.with_name(f'.{path.name}.{os.getpid()}.tmp')
    temporary.write_text(text, encoding='utf-8')
    os.chmod(temporary, mode)
    os.replace(temporary, path)


def status_line_command(data):
    import shlex
    data = Path(data)
    python = '/usr/bin/python3' if os.access('/usr/bin/python3', os.X_OK) else sys.executable
    return ' '.join(shlex.quote(str(part)) for part in
                    (python, '-B', data / INSTALLED_SCRIPT, data / 'claude-plan-usage.json'))


def install_user_status_line(data, home=None):
    """Add the recording status line to ~/.claude/settings.json when none is configured.

    The script is copied to the data folder so the setting survives runtime upgrades;
    a marker remembers the exact command so uninstall removes only what was added.
    A status line the user configured is never replaced.
    """
    data = Path(data)
    settings_path = _user_settings(home)
    command = status_line_command(data)
    try:
        settings = json.loads(settings_path.read_text(encoding='utf-8')) if settings_path.exists() else {}
    except (OSError, ValueError):
        return {'installed': False, 'reason': 'settings.json is not readable JSON; left untouched'}
    if not isinstance(settings, dict):
        return {'installed': False, 'reason': 'settings.json is not an object; left untouched'}
    current = settings.get('statusLine')
    ours = isinstance(current, dict) and current.get('command') == command
    if current and not ours:
        return {'installed': False, 'reason': 'a status line is already configured; left as is'}
    _atomic_write(data / INSTALLED_SCRIPT, Path(__file__).read_text(encoding='utf-8'))
    if not ours:
        settings['statusLine'] = {'type': 'command', 'command': command, 'padding': 0}
        mode = settings_path.stat().st_mode & 0o777 if settings_path.exists() else 0o600
        _atomic_write(settings_path, json.dumps(settings, ensure_ascii=False, indent=2) + '\n', mode)
    _atomic_write(data / MARKER, json.dumps({'command': command, 'settings': str(settings_path),
                                             'installed_at': time.time()}))
    return {'installed': True, 'command': command, 'already': ours}


def remove_user_status_line(data, home=None):
    """Remove the status line only while it is exactly the one this project added."""
    data = Path(data)
    try:
        marker = json.loads((data / MARKER).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {'removed': False}
    settings_path = _user_settings(home)
    removed = False
    try:
        settings = json.loads(settings_path.read_text(encoding='utf-8'))
        current = settings.get('statusLine') if isinstance(settings, dict) else None
        if isinstance(current, dict) and current.get('command') == marker.get('command'):
            del settings['statusLine']
            mode = settings_path.stat().st_mode & 0o777
            _atomic_write(settings_path, json.dumps(settings, ensure_ascii=False, indent=2) + '\n', mode)
            removed = True
    except (OSError, ValueError):
        pass
    try:
        (data / MARKER).unlink()
    except OSError:
        pass
    return {'removed': removed}


def install_main(argv):
    """`claude_statusline.py install|remove [data_dir]` for the lifecycle and manual use."""
    data = Path(argv[1]) if len(argv) > 1 else DATA_DIR
    action = install_user_status_line if argv[0] == 'install' else remove_user_status_line
    print(json.dumps(action(data), ensure_ascii=False))
    return 0


def main():
    try:
        path = Path(sys.argv[1]) if len(sys.argv) > 1 else USAGE_PATH
        record(json.loads(sys.stdin.read() or '{}'), path)
    except Exception:
        pass  # A status line must never break the session.
    return 0


if __name__ == '__main__':
    if len(sys.argv) > 1 and sys.argv[1] in ('install', 'remove'):  # the status line passes a path
        sys.exit(install_main(sys.argv[1:]))
    sys.exit(main())
