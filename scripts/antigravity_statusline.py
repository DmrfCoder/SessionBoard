"""Status line command and safe PTY sampler that record Antigravity plan quota for the board.

Antigravity CLI (`agy`) pipes a JSON state object to its `statusLine` command
(`~/.gemini/antigravity-cli/settings.json` or `--settings`), including the
official `quota` map (`remaining_fraction`, `reset_time`, `reset_in_seconds`)
and optional `plan_tier`. With `stack_with_default: true` and empty stdout,
`agy`'s built-in status bar remains untouched while this script writes fresh
quota windows to `~/.codex/session-board-ui/antigravity-plan-usage.json`.
"""
from datetime import datetime
import json
import os
from pathlib import Path
import pty
import re
import select
import shlex
import shutil
import subprocess
import sys
import threading
import time
import urllib.request

DATA_DIR = Path(os.environ.get('SESSION_BOARD_DATA_DIR') or Path.home() / '.codex' / 'session-board-ui')
USAGE_PATH = DATA_DIR / 'antigravity-plan-usage.json'
INSTALLED_SCRIPT = 'antigravity-statusline.py'
MARKER = 'antigravity-statusline.json'
REFRESH_SECONDS = 30
AUTO_PROBE_INTERVAL = 600
FORCE_PROBE_COOLDOWN = 10
ANSI_RE = re.compile(rb'\x1b\[[0-9;?<>=]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)')

_probe_lock = threading.Lock()
_probe_state = {'last_at': 0.0, 'running': False, 'auth_required': False, 'cli_missing': False}


def _number(value):
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _epoch(value):
    number = _number(value)
    if number is not None:
        return number / 1000.0 if number > 1e12 else number
    if isinstance(value, str) and value.strip():
        try:
            return datetime.fromisoformat(value.strip().replace('Z', '+00:00')).timestamp()
        except ValueError:
            return None
    return None


def _bucket_remaining_percent(item):
    frac = _number(item.get('remaining_fraction'))
    if frac is not None:
        return max(0.0, min(100.0, frac * 100.0 if frac <= 1.0 else frac))
    for key in ('remaining_percent', 'remaining_percentage'):
        pct = _number(item.get(key))
        if pct is not None:
            return max(0.0, min(100.0, pct))
    used_frac = _number(item.get('used_fraction'))
    if used_frac is not None:
        return max(0.0, min(100.0, (1.0 - used_frac) * 100.0 if used_frac <= 1.0 else 100.0 - used_frac))
    used_pct = _number(item.get('used_percentage'))
    if used_pct is not None:
        return max(0.0, min(100.0, 100.0 - used_pct))
    return None


def _bucket_window_minutes(bucket_id, reset_in_seconds):
    bid = str(bucket_id or '').lower()
    if any(tok in bid for tok in ('5h', 'five_hour', 'five-hour', '5_hour', '5-hour', 'hourly', 'rolling', 'short', 'burst')):
        return 300
    if any(tok in bid for tok in ('weekly', 'week', '7d', 'seven_day', 'seven-day', '7_day', '7-day')):
        return 10080
    if any(tok in bid for tok in ('daily', '1d', '24h')):
        return 1440
    if reset_in_seconds is not None and reset_in_seconds > 0:
        if reset_in_seconds <= 6 * 3600:
            return 300
        if reset_in_seconds <= 30 * 3600:
            return 1440
    return 10080


def _is_primary_gemini_bucket(bucket_id):
    bid = str(bucket_id or '').lower()
    if 'gemini' in bid:
        return True
    return not any(other in bid for other in ('claude', 'anthropic', 'gpt', 'openai', 'third'))


def windows(payload, now=None):
    """Extract normalized `[{windowDurationMins, remainingPercent, resetsAt?}]` from `statusLine` JSON."""
    quota = payload.get('quota') if isinstance(payload, dict) else None
    if not isinstance(quota, dict) or not quota:
        return []
    now = time.time() if now is None else now
    primary, secondary = {}, {}
    for bucket_id, item in quota.items():
        if not isinstance(item, dict) or item.get('disabled') is True:
            continue
        remaining = _bucket_remaining_percent(item)
        if remaining is None:
            continue
        reset_in = _number(item.get('reset_in_seconds'))
        resets_at = _epoch(item.get('reset_time') or item.get('resets_at'))
        if resets_at is None and reset_in is not None and reset_in > 0:
            resets_at = now + reset_in
        minutes = _bucket_window_minutes(bucket_id, reset_in)
        entry = {'windowDurationMins': minutes, 'remainingPercent': remaining}
        if resets_at is not None:
            entry['resetsAt'] = resets_at
        target = primary if _is_primary_gemini_bucket(bucket_id) else secondary
        prev = target.get(minutes)
        if prev is None or entry['remainingPercent'] < prev['remainingPercent']:
            target[minutes] = entry
    chosen = primary if primary else secondary
    return [chosen[m] for m in sorted(chosen)]


def _same_windows(left, right):
    if not isinstance(left, list) or not isinstance(right, list) or len(left) != len(right):
        return False
    for a, b in zip(left, right):
        if not isinstance(a, dict) or not isinstance(b, dict):
            return False
        if a.get('windowDurationMins') != b.get('windowDurationMins'):
            return False
        if round(float(a.get('remainingPercent', -1)), 2) != round(float(b.get('remainingPercent', -2)), 2):
            return False
        ra, rb = _number(a.get('resetsAt')), _number(b.get('resetsAt'))
        if (ra is None) != (rb is None):
            return False
        if ra is not None and abs(ra - rb) > 60:
            return False
    return True


def record(payload, path=USAGE_PATH, now=None, force=False):
    """Persist fresh Antigravity quota windows when changed or older than REFRESH_SECONDS."""
    found = windows(payload, now=now)
    if not found:
        return False
    now = time.time() if now is None else now
    tier = payload.get('plan_tier').strip()[:40] if isinstance(payload, dict) and isinstance(payload.get('plan_tier'), str) and payload.get('plan_tier').strip() else None
    path = Path(path)
    try:
        previous = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        previous = {}
    if (not force and isinstance(previous, dict) and _same_windows(previous.get('windows'), found)
            and previous.get('planTier') == tier
            and now - (_number(previous.get('sampledAt')) or 0) < REFRESH_SECONDS):
        return False
    doc = {'windows': found, 'sampledAt': now}
    if tier:
        doc['planTier'] = tier
    _atomic_write(path, json.dumps(doc, ensure_ascii=False))
    return True


def read_plan_usage(path=USAGE_PATH):
    """Read persisted Antigravity quota windows, or None if unavailable."""
    try:
        data = json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    when = _number(data.get('sampledAt'))
    if when is None:
        return None
    clean = []
    for item in data.get('windows') or []:
        if not isinstance(item, dict):
            continue
        minutes, remaining = _number(item.get('windowDurationMins')), _number(item.get('remainingPercent'))
        if minutes is None or remaining is None:
            continue
        window = {'windowDurationMins': int(minutes), 'remainingPercent': max(0.0, min(100.0, remaining))}
        resets_at = _number(item.get('resetsAt'))
        if resets_at is not None:
            window['resetsAt'] = resets_at
        clean.append(window)
    if not clean:
        return None
    result = {'windows': clean, 'sampledAt': when}
    if isinstance(data.get('planTier'), str) and data['planTier'].strip():
        result['planTier'] = data['planTier'].strip()[:40]
    return result


def _user_settings(home=None):
    return (Path(home) if home else Path.home()) / '.gemini' / 'antigravity-cli' / 'settings.json'


def _atomic_write(path, text, mode=0o600):
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.with_name(f'.{path.name}.{os.getpid()}.tmp')
    temporary.write_text(text, encoding='utf-8')
    os.chmod(temporary, mode)
    os.replace(temporary, path)


def status_line_command(data, script_path=None):
    data = Path(data)
    python = '/usr/bin/python3' if os.access('/usr/bin/python3', os.X_OK) else sys.executable
    target_script = Path(script_path) if script_path else (data / INSTALLED_SCRIPT)
    return ' '.join(shlex.quote(str(part)) for part in
                    (python, '-B', target_script, data / 'antigravity-plan-usage.json'))


def status_line_spec(data, script_path=None):
    return {
        'type': 'command',
        'command': status_line_command(data, script_path=script_path),
        'padding': 0,
        'stack_with_default': True,
    }


def has_custom_status_line(data, home=None):
    """True only when the user configured a non-board statusLine in antigravity-cli settings.json."""
    settings_path = _user_settings(home)
    try:
        settings = json.loads(settings_path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return False
    current = settings.get('statusLine') if isinstance(settings, dict) else None
    if not isinstance(current, dict) or not current.get('command'):
        return False
    return current.get('command') != status_line_command(data)


def install_user_status_line(data, home=None):
    """Configure `~/.gemini/antigravity-cli/settings.json` statusLine when none is set."""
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
        settings['statusLine'] = status_line_spec(data)
        mode = settings_path.stat().st_mode & 0o777 if settings_path.exists() else 0o600
        _atomic_write(settings_path, json.dumps(settings, ensure_ascii=False, indent=2) + '\n', mode)
    _atomic_write(data / MARKER, json.dumps({'command': command, 'settings': str(settings_path),
                                             'installed_at': time.time()}))
    return {'installed': True, 'command': command, 'already': ours}


def remove_user_status_line(data, home=None):
    """Remove `~/.gemini/antigravity-cli/settings.json` statusLine only if owned by this installation."""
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


def _pid_alive(pid):
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False


def _discover_local_hubs(home=None):
    base = (Path(home) if home else Path.home()) / '.gemini'
    candidates = []
    for app_name in ('antigravity', 'antigravity-ide', 'antigravity-cli'):
        daemon_dir = base / app_name / 'daemon'
        if not daemon_dir.is_dir():
            continue
        try:
            for item in daemon_dir.glob('hub_*.json'):
                try:
                    candidates.append((item.stat().st_mtime, item))
                except OSError:
                    continue
        except OSError:
            continue
    candidates.sort(key=lambda pair: pair[0], reverse=True)
    hubs = []
    seen = set()
    for _, path in candidates:
        try:
            info = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, ValueError, TypeError):
            continue
        if not isinstance(info, dict):
            continue
        pid = info.get('pid')
        port = info.get('httpPort')
        token = info.get('csrfToken')
        if not _pid_alive(pid):
            continue
        if not isinstance(port, int) or isinstance(port, bool) or not (1 <= port <= 65535):
            continue
        if not isinstance(token, str) or not token.strip():
            continue
        key = (port, token.strip())
        if key in seen:
            continue
        seen.add(key)
        hubs.append({'port': port, 'csrf_token': token.strip(), 'pid': pid})
    return hubs


def _payload_from_user_status(body, now=None):
    user_status = body.get('userStatus') if isinstance(body, dict) else None
    if not isinstance(user_status, dict):
        return None
    plan_tier = None
    user_tier = user_status.get('userTier')
    if isinstance(user_tier, dict) and isinstance(user_tier.get('name'), str) and user_tier['name'].strip():
        plan_tier = user_tier['name'].strip()
    if not plan_tier:
        plan_status = user_status.get('planStatus')
        plan_info = plan_status.get('planInfo') if isinstance(plan_status, dict) else None
        if isinstance(plan_info, dict) and isinstance(plan_info.get('planName'), str) and plan_info['planName'].strip():
            plan_tier = plan_info['planName'].strip()
    cascade = user_status.get('cascadeModelConfigData')
    configs = cascade.get('clientModelConfigs') if isinstance(cascade, dict) else None
    if not isinstance(configs, list):
        return None
    now = time.time() if now is None else now
    quota = {}
    for idx, cfg in enumerate(configs):
        if not isinstance(cfg, dict):
            continue
        qinfo = cfg.get('quotaInfo')
        if not isinstance(qinfo, dict):
            continue
        remaining_fraction = _number(qinfo.get('remainingFraction'))
        if remaining_fraction is None:
            continue
        label = cfg.get('label') if isinstance(cfg.get('label'), str) and cfg['label'].strip() else None
        if not label:
            moa = cfg.get('modelOrAlias')
            if isinstance(moa, dict):
                raw_id = moa.get('model') or moa.get('alias')
                if isinstance(raw_id, str) and raw_id.strip():
                    label = raw_id.strip()
        key = label or f'model-{idx}'
        if key in quota:
            key = f'{key}#{idx}'
        entry = {'remaining_fraction': remaining_fraction}
        reset_time = qinfo.get('resetTime')
        if isinstance(reset_time, str) and reset_time.strip():
            entry['reset_time'] = reset_time.strip()
            reset_epoch = _epoch(reset_time)
            if reset_epoch is not None and reset_epoch > now:
                entry['reset_in_seconds'] = reset_epoch - now
        quota[key] = entry
    if not quota:
        return None
    payload = {'quota': quota}
    if plan_tier:
        payload['plan_tier'] = plan_tier
    return payload


def sample_from_local_hub(usage_file, *, home=None, timeout=2.5, urlopen=None, now=None, force=False):
    """Query Antigravity desktop Language Server Hub `GetUserStatus` for live plan quota."""
    if home is None and urlopen is None and os.environ.get('TATAI_TEST_GUARD_LOG'):
        return False
    hubs = _discover_local_hubs(home=home)
    if not hubs:
        return False
    opener = urlopen or urllib.request.urlopen
    for hub in hubs:
        url = f"http://127.0.0.1:{hub['port']}/exa.language_server_pb.LanguageServerService/GetUserStatus"
        req = urllib.request.Request(
            url,
            data=b'{}',
            headers={
                'Content-Type': 'application/json',
                'Connect-Protocol-Version': '1',
                'x-codeium-csrf-token': hub['csrf_token'],
                'x-antigravity-csrf-token': hub['csrf_token'],
            },
            method='POST',
        )
        try:
            with opener(req, timeout=timeout) as resp:
                raw = resp.read()
            body = json.loads(raw.decode('utf-8'))
        except Exception:
            continue
        payload = _payload_from_user_status(body, now=now)
        if not payload:
            continue
        found = windows(payload, now=now)
        if not found:
            continue
        record(payload, usage_file, now=now, force=force)
        return True
    return False


def _resolve_cli(cli=None):
    if cli and os.access(cli, os.X_OK):
        return str(cli)
    found = shutil.which('agy')
    if found and os.access(found, os.X_OK):
        return found
    for candidate in (Path.home() / '.local/bin/agy', Path('/usr/local/bin/agy')):
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def sample_now(data=DATA_DIR, *, cli=None, home=None, timeout=6.0, force=False):
    """Briefly open an empty `agy` TUI with `--settings` so its `statusLine` flushes fresh quota.

    Spends zero tokens and creates no conversation (`conversation_id` stays empty).
    Detects unauthenticated CLI in <1s and exits immediately without hanging.
    """
    data = Path(data)
    usage_file = data / 'antigravity-plan-usage.json'
    now = time.time()
    cooldown = FORCE_PROBE_COOLDOWN if force else AUTO_PROBE_INTERVAL
    with _probe_lock:
        if _probe_state['running'] or (now - _probe_state['last_at'] < cooldown):
            return probe_Snapshot(usage_file)
        _probe_state['running'] = True
        _probe_state['last_at'] = now
    try:
        if sample_from_local_hub(usage_file, home=home, timeout=min(float(timeout), 2.5), force=force):
            with _probe_lock:
                _probe_state.update(running=False, cli_missing=False, auth_required=False)
            return probe_Snapshot(usage_file)
        agy = _resolve_cli(cli)
        if not agy:
            with _probe_lock:
                _probe_state.update(running=False, cli_missing=True, auth_required=False)
            return probe_Snapshot(usage_file)
        script = data / INSTALLED_SCRIPT
        if not script.is_file():
            script = Path(__file__).resolve()
        inline_settings = json.dumps({'statusLine': status_line_spec(data, script_path=script)})
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(('ANTIGRAVITY_', 'CLAUDE_', 'SESSION_BOARD_AGY_'))}
        if home:
            env['HOME'] = str(home)
        env.update(TERM='xterm-256color', COLUMNS='100', LINES='24')
        master, slave = pty.openpty()
        proc = None
        output = bytearray()
        auth_needed = False
        started = time.time()
        try:
            proc = subprocess.Popen(
                [agy, '--settings', inline_settings],
                stdin=slave, stdout=slave, stderr=slave,
                cwd=str(Path(home) if home else Path.home()),
                env=env, close_fds=True,
            )
            os.close(slave)
            slave = None
            deadline = started + timeout
            while time.time() < deadline:
                ready, _, _ = select.select([master], [], [], 0.12)
                if ready:
                    try:
                        chunk = os.read(master, 4096)
                    except OSError:
                        chunk = b''
                    if chunk:
                        output.extend(chunk[-16384:])
                        plain = ANSI_RE.sub(b' ', bytes(output)).lower()
                        if (b'not signed in' in plain or b'select login method' in plain
                                or b'authentication required' in plain or b'please sign in' in plain):
                            auth_needed = True
                            break
                current = read_plan_usage(usage_file)
                if current and current['sampledAt'] >= started - 0.5:
                    try:
                        os.write(master, b'\x04\x04')
                    except OSError:
                        pass
                    break
                if proc.poll() is not None:
                    break
        finally:
            if slave is not None:
                try:
                    os.close(slave)
                except OSError:
                    pass
            if proc is not None and proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=1.0)
            try:
                os.close(master)
            except OSError:
                pass
        latest = read_plan_usage(usage_file)
        fresh = bool(latest and latest['sampledAt'] >= started - 0.5)
        with _probe_lock:
            _probe_state['cli_missing'] = False
            if fresh:
                _probe_state['auth_required'] = False
            elif auth_needed:
                _probe_state['auth_required'] = True
    finally:
        with _probe_lock:
            _probe_state['running'] = False
    return probe_Snapshot(usage_file)


def probe_Snapshot(usage_file):
    usage = read_plan_usage(usage_file)
    with _probe_lock:
        state = dict(_probe_state)
    result = usage or {'windows': [], 'sampledAt': None}
    if state['auth_required'] and not (usage and time.time() - usage['sampledAt'] < 300):
        result['authRequired'] = True
    if state['cli_missing'] and not usage:
        result['cliMissing'] = True
    if state['running']:
        result['sampling'] = True
    return result


def trigger_background_sample(data=DATA_DIR, *, cli=None, home=None):
    """Kick off a non-blocking background sample if due."""
    now = time.time()
    with _probe_lock:
        if _probe_state['running'] or (now - _probe_state['last_at'] < AUTO_PROBE_INTERVAL):
            return False
    threading.Thread(
        target=sample_now,
        kwargs={'data': data, 'cli': cli, 'home': home, 'force': False},
        daemon=True,
    ).start()
    return True


def install_main(argv):
    data = Path(argv[1]) if len(argv) > 1 else DATA_DIR
    action = install_user_status_line if argv[0] == 'install' else remove_user_status_line
    print(json.dumps(action(data), ensure_ascii=False))
    return 0


def main():
    try:
        path = Path(sys.argv[1]) if len(sys.argv) > 1 else USAGE_PATH
        record(json.loads(sys.stdin.read() or '{}'), path)
    except Exception:
        pass  # A status line must never break the CLI session.
    return 0


if __name__ == '__main__':
    if len(sys.argv) > 1 and sys.argv[1] in ('install', 'remove'):
        sys.exit(install_main(sys.argv[1:]))
    sys.exit(main())
