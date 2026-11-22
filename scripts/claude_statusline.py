"""Status line command and safe PTY sampler that record Claude plan usage for the board.

Claude Code hands its status line the account's plan usage (five-hour and seven-day
windows with reset times) on every refresh. The Claude desktop App only samples that
usage now and then and omits reset times, and non-interactive `claude -p` never renders
a status bar; this module records both statusLine payloads and zero-token `/usage` PTY
samples (running `claude --safe-mode --ax-screen-reader` in a trusted directory) into
`~/.codex/session-board-ui/claude-plan-usage.json`.

Keep top-level imports strictly within the Python standard library so the standalone copy
installed into the board data directory runs directly as a Claude Code `statusLine` script.
"""
from datetime import datetime, time as dtime, timedelta
import fcntl
import json
import os
from pathlib import Path
import pty
import re
import select
import shlex
import shutil
import struct
import subprocess
import sys
import termios
import threading
import time
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

DATA_DIR = Path(os.environ.get('SESSION_BOARD_DATA_DIR') or Path.home() / '.codex' / 'session-board-ui')
USAGE_PATH = DATA_DIR / 'claude-plan-usage.json'
WINDOWS = (('five_hour', 300), ('seven_day', 10080))
REFRESH_SECONDS = 30
AUTO_PROBE_INTERVAL = 300
FORCE_PROBE_COOLDOWN = 8

_probe_lock = threading.Lock()
_probe_state = {'last_at': 0.0, 'running': False, 'auth_required': False, 'cli_missing': False}

_MONTHS = {
    'jan': 1, 'january': 1,
    'feb': 2, 'february': 2,
    'mar': 3, 'march': 3,
    'apr': 4, 'april': 4,
    'may': 5,
    'jun': 6, 'june': 6,
    'jul': 7, 'july': 7,
    'aug': 8, 'august': 8,
    'sep': 9, 'sept': 9, 'september': 9,
    'oct': 10, 'october': 10,
    'nov': 11, 'november': 11,
    'dec': 12, 'december': 12,
}
_TZ_PAREN_RE = re.compile(r'\(\s*([A-Za-z0-9_./+-]+)\s*\)')
_RESET_PREFIX_RE = re.compile(r'^\s*resets?(?:\s+at|\s*:)?\s*', re.IGNORECASE)
_RELATIVE_UNIT_RE = re.compile(
    r'(\d+)\s*(d(?:ays?)?|h(?:ours?|rs?)?|m(?:in(?:ute)?s?)?|s(?:ec(?:ond)?s?)?)\b',
    re.IGNORECASE,
)
_MONTH_DAY_RE = re.compile(
    r'^(?P<month>[A-Za-z]+)\.?\s+(?P<day>\d{1,2})(?:,?\s+(?P<year>\d{4}))?'
    r'(?:(?:\s+at|\s*,|\s+)\s*(?P<time>\d{1,2}(?::\d{2})?\s*(?:am|pm)?))?\s*$',
    re.IGNORECASE,
)
_TIME_ONLY_RE = re.compile(r'^(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?\s*(?P<ampm>am|pm)?$', re.IGNORECASE)
_PERCENT_RE = re.compile(r'(\d+(?:\.\d+)?)\s*%\s*(used|left|remaining)\b', re.IGNORECASE)
_CURRENT_SESSION_RE = re.compile(r'^current\s+session\b', re.IGNORECASE)
_CURRENT_WEEK_ALL_RE = re.compile(r'^current\s+week(?:\s*\(\s*all\s+models\s*\))?\s*$', re.IGNORECASE)
_CURRENT_WEEK_MODEL_RE = re.compile(r'^current\s+week\s*\(\s*([^)]+?)\s*\)\s*$', re.IGNORECASE)
_SECTION_STOP_RE = re.compile(
    r'^(?:extra\s+usage\b|usage\s+credits\b|what\'s\s+contributing\b|esc\s+to\b|press\s+esc\b'
    r'|refreshing\s+usage\b|settings\b|status\b|manage\s+|learn\s+more\b)',
    re.IGNORECASE,
)


def _number(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _clean_percent(value):
    clamped = max(0.0, min(100.0, float(value)))
    rounded = round(clamped, 2)
    return int(rounded) if rounded.is_integer() else rounded


def _epoch(value):
    number = _number(value)
    if number is not None:
        return number / 1000 if number > 1e12 else number
    if isinstance(value, str) and value.strip():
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
    path = Path(path)
    try:
        previous = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        previous = {}
    if (isinstance(previous, dict) and previous.get('windows') == found
            and now - (_number(previous.get('sampledAt')) or 0) < REFRESH_SECONDS):
        return False
    _atomic_write(path, json.dumps({'windows': found, 'sampledAt': now}, ensure_ascii=False))
    return True


def record_sampled_windows(found_windows, path=USAGE_PATH, *, extra_models=None, now=None):
    """Atomically save windows (and optional model-specific weekly quotas) to claude-plan-usage.json."""
    if not isinstance(found_windows, list) or not found_windows:
        return False
    now = time.time() if now is None else float(now)
    doc = {'windows': found_windows, 'sampledAt': now}
    if extra_models:
        doc['extraModels'] = list(extra_models)
    _atomic_write(Path(path), json.dumps(doc, ensure_ascii=False))
    return True


def render_vt_screen(raw_bytes, rows=80, cols=160):
    """Render PTY output through a 2D VT100/ANSI virtual screen buffer so Ink diff redraws resolve cleanly."""
    if isinstance(raw_bytes, (bytes, bytearray)):
        text = bytes(raw_bytes).decode('utf-8', 'replace')
    elif isinstance(raw_bytes, str):
        text = raw_bytes
    else:
        return ''
    rows = max(1, int(rows))
    cols = max(1, int(cols))
    screen = [[' '] * cols for _ in range(rows)]
    r, c = 0, 0
    saved_pos = (0, 0)

    def scroll_up():
        screen.pop(0)
        screen.append([' '] * cols)

    def parse_params(raw_params):
        if not raw_params:
            return []
        out = []
        for part in raw_params.split(';'):
            if part.isdigit():
                out.append(int(part))
            else:
                out.append(None)
        return out

    def p_val(params, idx, default, zero_as_default=True):
        if idx >= len(params) or params[idx] is None:
            return default
        if zero_as_default and params[idx] == 0:
            return default
        return params[idx]

    n = len(text)
    i = 0
    while i < n:
        ch = text[i]
        if ch == '\x1b':
            if i + 1 >= n:
                break
            nxt = text[i + 1]
            if nxt == '[':
                # CSI: ESC [ [private] [params] [intermediates] final
                j = i + 2
                private = ''
                while j < n and text[j] in '?><=':
                    private += text[j]
                    j += 1
                param_start = j
                while j < n and (text[j].isdigit() or text[j] == ';'):
                    j += 1
                raw_params = text[param_start:j]
                while j < n and 0x20 <= ord(text[j]) <= 0x2F:
                    j += 1
                if j >= n:
                    break
                final = text[j]
                i = j + 1
                if private:
                    continue
                params = parse_params(raw_params)
                if final == 'A':
                    r = max(0, r - p_val(params, 0, 1))
                elif final == 'B':
                    r = min(rows - 1, r + p_val(params, 0, 1))
                elif final == 'C':
                    c = min(cols - 1, c + p_val(params, 0, 1))
                elif final == 'D':
                    c = max(0, c - p_val(params, 0, 1))
                elif final == 'E':
                    r = min(rows - 1, r + p_val(params, 0, 1))
                    c = 0
                elif final == 'F':
                    r = max(0, r - p_val(params, 0, 1))
                    c = 0
                elif final == 'G':
                    c = max(0, min(cols - 1, p_val(params, 0, 1) - 1))
                elif final in ('H', 'f'):
                    row = p_val(params, 0, 1)
                    col = p_val(params, 1, 1)
                    r = max(0, min(rows - 1, row - 1))
                    c = max(0, min(cols - 1, col - 1))
                elif final == 'K':
                    mode = p_val(params, 0, 0, zero_as_default=False)
                    if mode == 0:
                        for x in range(c, cols):
                            screen[r][x] = ' '
                    elif mode == 1:
                        for x in range(0, min(cols, c + 1)):
                            screen[r][x] = ' '
                    elif mode == 2:
                        screen[r] = [' '] * cols
                elif final == 'J':
                    mode = p_val(params, 0, 0, zero_as_default=False)
                    if mode == 0:
                        for x in range(c, cols):
                            screen[r][x] = ' '
                        for y in range(r + 1, rows):
                            screen[y] = [' '] * cols
                    elif mode == 1:
                        for y in range(0, r):
                            screen[y] = [' '] * cols
                        for x in range(0, min(cols, c + 1)):
                            screen[r][x] = ' '
                    elif mode in (2, 3):
                        screen = [[' '] * cols for _ in range(rows)]
                elif final == 'L':
                    cnt = min(rows - r, p_val(params, 0, 1))
                    for _ in range(cnt):
                        screen.insert(r, [' '] * cols)
                        screen.pop()
                elif final == 'M':
                    cnt = min(rows - r, p_val(params, 0, 1))
                    for _ in range(cnt):
                        screen.pop(r)
                        screen.append([' '] * cols)
                elif final == 'P':
                    cnt = min(cols - c, p_val(params, 0, 1))
                    screen[r][c:] = screen[r][c + cnt:] + [' '] * cnt
                elif final == '@':
                    cnt = min(cols - c, p_val(params, 0, 1))
                    screen[r][c:] = ([' '] * cnt + screen[r][c:])[:cols - c]
                elif final == 's':
                    saved_pos = (r, c)
                elif final == 'u':
                    r, c = saved_pos
                continue
            if nxt == ']':
                # OSC: terminated by BEL (\x07) or ST (\x1b\\)
                j = i + 2
                while j < n:
                    if text[j] == '\x07':
                        j += 1
                        break
                    if text[j] == '\x1b' and j + 1 < n and text[j + 1] == '\\':
                        j += 2
                        break
                    j += 1
                i = j
                continue
            if nxt in 'PX^_':
                # DCS / SOS / PM / APC: terminated by ST (\x1b\\)
                j = i + 2
                while j < n:
                    if text[j] == '\x1b' and j + 1 < n and text[j + 1] == '\\':
                        j += 2
                        break
                    j += 1
                i = j
                continue
            if nxt == '7':
                saved_pos = (r, c)
                i += 2
                continue
            if nxt == '8':
                r, c = saved_pos
                i += 2
                continue
            if nxt in '()*+':
                i = min(n, i + 3)
                continue
            i += 2
            continue
        if ch == '\r':
            c = 0
        elif ch == '\n':
            r += 1
            c = 0
            if r >= rows:
                scroll_up()
                r = rows - 1
        elif ch == '\b':
            c = max(0, c - 1)
        elif ch == '\t':
            c = min(cols - 1, ((c // 8) + 1) * 8)
        elif ord(ch) >= 0x20 and ch != '\x7f':
            if c >= cols:
                c = 0
                r += 1
                if r >= rows:
                    scroll_up()
                    r = rows - 1
            screen[r][c] = ch
            c += 1
        i += 1

    lines = [''.join(row).rstrip() for row in screen]
    while lines and not lines[-1]:
        lines.pop()
    return '\n'.join(lines)


def _parse_clock_time(text):
    m = _TIME_ONLY_RE.fullmatch(text.strip())
    if not m:
        return None
    hour = int(m.group('hour'))
    minute = int(m.group('minute') or 0)
    ampm = (m.group('ampm') or '').lower()
    if minute < 0 or minute > 59:
        return None
    if ampm:
        if hour < 1 or hour > 12:
            return None
        if ampm == 'am':
            hour = 0 if hour == 12 else hour
        else:
            hour = 12 if hour == 12 else hour + 12
    else:
        if m.group('minute') is None or hour < 0 or hour > 23:
            return None
    return hour, minute


def parse_reset_time(reset_text, *, now=None):
    """Parse Claude `/usage` reset strings into UTC epoch seconds, or None."""
    if not isinstance(reset_text, str) or not reset_text.strip():
        return None
    now_ts = time.time() if now is None else float(now)
    local_tz = datetime.now().astimezone().tzinfo
    tz = local_tz
    tz_match = _TZ_PAREN_RE.search(reset_text)
    text = reset_text
    if tz_match:
        tz_name = tz_match.group(1)
        try:
            tz = ZoneInfo(tz_name)
        except (ZoneInfoNotFoundError, ValueError, KeyError):
            tz = local_tz
        text = (text[:tz_match.start()] + ' ' + text[tz_match.end():]).strip()

    text = _RESET_PREFIX_RE.sub('', text).strip().rstrip('.')
    if not text:
        return None

    # Relative fallback: "in 2h 15m", "in 45m", "in 3d 4h"
    if text.lower().startswith('in '):
        rest = text[3:].strip()
        matches = list(_RELATIVE_UNIT_RE.finditer(rest))
        if matches:
            leftover = _RELATIVE_UNIT_RE.sub('', rest)
            leftover = re.sub(r'[\s,]+|\band\b', '', leftover, flags=re.IGNORECASE)
            if not leftover:
                total = 0
                for match in matches:
                    amount = int(match.group(1))
                    unit = match.group(2)[0].lower()
                    if unit == 'd':
                        total += amount * 86400
                    elif unit == 'h':
                        total += amount * 3600
                    elif unit == 'm':
                        total += amount * 60
                    elif unit == 's':
                        total += amount
                if total > 0:
                    return float(now_ts + total)
        return None

    now_dt = datetime.fromtimestamp(now_ts, tz=tz)

    # Month + day (+ optional year + optional time): "Nov 23 at 4pm", "Nov 23, 3:59 PM", "Nov 23"
    md = _MONTH_DAY_RE.fullmatch(text)
    if md:
        month = _MONTHS.get(md.group('month').lower())
        day = int(md.group('day'))
        if not month or day < 1 or day > 31:
            return None
        time_str = md.group('time')
        if time_str:
            parsed_time = _parse_clock_time(time_str)
            if parsed_time is None:
                return None
            hour, minute = parsed_time
        else:
            hour, minute = 0, 0
        explicit_year = int(md.group('year')) if md.group('year') else None
        year = explicit_year or now_dt.year
        candidate = None
        for offset in (0, 1, 2, 3, 4):
            try:
                candidate = datetime(year + offset, month, day, hour, minute, tzinfo=tz)
                break
            except ValueError:
                if explicit_year is not None:
                    return None
        if candidate is None:
            return None
        if explicit_year is None and candidate.timestamp() < now_ts - 30 * 86400:
            for offset in (1, 2, 3, 4):
                try:
                    candidate = datetime(candidate.year + offset, month, day, hour, minute, tzinfo=tz)
                    break
                except ValueError:
                    continue
        return float(candidate.timestamp())

    # Time only: "4:40am", "3:59 pm", "4pm", "16:40", "12am", "12:30pm"
    parsed_time = _parse_clock_time(text)
    if parsed_time is not None:
        hour, minute = parsed_time
        target_date = now_dt.date()
        candidate = datetime.combine(target_date, dtime(hour, minute), tzinfo=tz)
        if candidate.timestamp() <= now_ts - 60:
            candidate = datetime.combine(target_date + timedelta(days=1), dtime(hour, minute), tzinfo=tz)
        return float(candidate.timestamp())

    return None


def parse_usage_screen(screen_text, *, now=None):
    """Extract `(windows, extra_models)` from rendered Claude `/usage` screen text."""
    if not isinstance(screen_text, str) or not screen_text.strip():
        return [], []
    now_ts = time.time() if now is None else float(now)
    windows_by_min = {}
    extra_by_model = {}
    extra_order = []
    current = None  # ('window', mins) or ('extra', model_name)

    for raw_line in screen_text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if _CURRENT_SESSION_RE.match(line):
            current = ('window', 300)
            continue
        if _CURRENT_WEEK_ALL_RE.match(line):
            current = ('window', 10080)
            continue
        model_match = _CURRENT_WEEK_MODEL_RE.match(line)
        if model_match:
            model_name = model_match.group(1).strip()
            if model_name.lower() == 'all models':
                current = ('window', 10080)
            else:
                current = ('extra', model_name[:80])
            continue
        if _SECTION_STOP_RE.match(line):
            current = None
            continue
        if current is None:
            continue

        pct_match = _PERCENT_RE.search(line)
        if pct_match:
            val = float(pct_match.group(1))
            kind = pct_match.group(2).lower()
            remaining = _clean_percent(100.0 - val if kind == 'used' else val)
            sec_kind, sec_key = current
            if sec_kind == 'window':
                entry = windows_by_min.setdefault(sec_key, {'windowDurationMins': sec_key})
                if 'remainingPercent' not in entry:
                    entry['remainingPercent'] = remaining
            else:
                if sec_key not in extra_by_model:
                    extra_order.append(sec_key)
                entry = extra_by_model.setdefault(sec_key, {'model': sec_key})
                if 'remainingPercent' not in entry:
                    entry['remainingPercent'] = remaining
            continue

        reset_idx = line.lower().find('resets')
        if reset_idx >= 0:
            ts = parse_reset_time(line[reset_idx:], now=now_ts)
            if ts is not None:
                sec_kind, sec_key = current
                if sec_kind == 'window':
                    entry = windows_by_min.setdefault(sec_key, {'windowDurationMins': sec_key})
                    if 'resetsAt' not in entry:
                        entry['resetsAt'] = ts
                else:
                    if sec_key not in extra_by_model:
                        extra_order.append(sec_key)
                    entry = extra_by_model.setdefault(sec_key, {'model': sec_key})
                    if 'resetsAt' not in entry:
                        entry['resetsAt'] = ts

    found_windows = [
        windows_by_min[m] for m in sorted(windows_by_min)
        if 'remainingPercent' in windows_by_min[m]
    ]
    extra_models = [
        extra_by_model[m] for m in extra_order
        if 'remainingPercent' in extra_by_model[m]
    ]
    return found_windows, extra_models


def _resolve_cli(cli=None):
    if cli is not None:
        return str(cli) if os.access(cli, os.X_OK) else None
    try:
        import claude_launch
        found = claude_launch.resolve_claude()
        if found:
            return found
    except Exception:
        pass
    found = shutil.which('claude')
    if found and os.access(found, os.X_OK):
        return found
    candidate = Path.home() / '.local' / 'bin' / 'claude'
    return str(candidate) if candidate.is_file() and os.access(candidate, os.X_OK) else None


def _pick_trusted_cwd(cwd=None, home=None):
    if cwd and os.path.isdir(cwd):
        return str(cwd)
    try:
        import claude_launch
        config_path = Path(home) / '.claude.json' if home else None
        for project in claude_launch.trusted_projects(config_path):
            root = project.get('rootPath')
            if root and os.path.isdir(root):
                return str(root)
    except Exception:
        pass
    fallback = Path(home) if home else Path.home()
    return str(fallback) if fallback.is_dir() else str(Path.home())


def probe_snapshot(board_usage_path=USAGE_PATH, app_usage_path=None):
    """Merge the freshest Claude usage (board statusLine/PTY sample vs Desktop App) with probe state."""
    usage = None
    try:
        import claude_sessions
        usage = claude_sessions.latest_plan_usage(board_usage_path, app_usage_path)
    except Exception:
        try:
            raw = json.loads(Path(board_usage_path).read_text(encoding='utf-8'))
            if isinstance(raw, dict) and isinstance(raw.get('windows'), list) and raw['windows']:
                usage = raw
        except (OSError, ValueError, TypeError):
            usage = None
    with _probe_lock:
        state = dict(_probe_state)
    result = dict(usage) if usage else {'windows': [], 'sampledAt': None}
    if state['auth_required'] and not (usage and time.time() - usage['sampledAt'] < AUTO_PROBE_INTERVAL):
        result['authRequired'] = True
    if state['cli_missing'] and not usage:
        result['cliMissing'] = True
    if state['running']:
        result['sampling'] = True
    return result


def sample_now(data=DATA_DIR, *, cli=None, home=None, cwd=None, timeout=7.5, force=False, min_age=None, _claimed=False):
    """Open `claude --safe-mode --ax-screen-reader` in a PTY and run `/usage` to capture live quota.

    Spends zero tokens, creates zero session `.jsonl` files, and loads zero hooks/plugins.
    Exits immediately on trust/login prompts and cleanly terminates the PTY child.
    """
    data = Path(data)
    usage_file = data / 'claude-plan-usage.json'
    app_usage_path = (
        Path(home) / 'Library' / 'Application Support' / 'Claude' / 'plan-usage-history.json'
        if home is not None else None
    )
    now = time.time()
    if not _claimed:
        if force:
            cooldown = FORCE_PROBE_COOLDOWN
        elif min_age is not None:
            cooldown = float(min_age)
        else:
            cooldown = AUTO_PROBE_INTERVAL
        with _probe_lock:
            if _probe_state['running'] or (now - _probe_state['last_at'] < cooldown):
                return probe_snapshot(usage_file, app_usage_path=app_usage_path)
            _probe_state['running'] = True
            _probe_state['last_at'] = now
    try:
        claude_bin = _resolve_cli(cli)
        if not claude_bin:
            with _probe_lock:
                _probe_state.update(cli_missing=True, auth_required=False)
            return probe_snapshot(usage_file, app_usage_path=app_usage_path)

        run_cwd = _pick_trusted_cwd(cwd=cwd, home=home)
        env = {
            k: v for k, v in os.environ.items()
            if k not in {'CLAUDECODE', 'CLAUDE_PID'}
            and not k.startswith(('CLAUDE_CODE_', 'CLAUDE_AGENT_SDK_', 'SESSION_BOARD_'))
        }
        if home:
            env['HOME'] = str(home)
        env.update(TERM='xterm-256color', COLUMNS='140', LINES='50')
        env.setdefault('LANG', 'en_US.UTF-8')

        master, slave = pty.openpty()
        try:
            fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack('HHHH', 50, 140, 0, 0))
        except Exception:
            pass

        proc = None
        raw_output = bytearray()
        sent_usage = False
        usage_sent_at = 0.0
        saw_refreshing = False
        auth_needed = False
        found_windows = []
        extra_models = []
        started = time.time()
        try:
            proc = subprocess.Popen(
                [claude_bin, '--safe-mode', '--ax-screen-reader'],
                stdin=slave, stdout=slave, stderr=slave,
                cwd=run_cwd, env=env, close_fds=True,
            )
            os.close(slave)
            slave = None
            deadline = started + timeout
            eof = False
            while time.time() < deadline:
                ready, _, _ = select.select([master], [], [], 0.08)
                if ready:
                    try:
                        chunk = os.read(master, 8192)
                    except OSError:
                        chunk = b''
                        eof = True
                    if chunk:
                        if len(raw_output) < 524288:
                            raw_output.extend(chunk)
                    else:
                        eof = True
                screen = render_vt_screen(raw_output, rows=80, cols=160)
                lower = screen.lower()

                if 'quick safety check' in lower or 'trust this folder' in lower:
                    break
                if ('not logged in' in lower or '/login' in lower
                        or 'please log in' in lower or 'select login method' in lower):
                    auth_needed = True
                    break

                if not sent_usage:
                    if 'auto mode' in lower or 'try "' in lower or (time.time() - started >= 1.4):
                        try:
                            os.write(master, b'/usage\r')
                        except OSError:
                            break
                        sent_usage = True
                        usage_sent_at = time.time()
                else:
                    if 'refreshing usage' in lower or b'refreshing usage' in bytes(raw_output).lower():
                        saw_refreshing = True
                    parsed_w, parsed_e = parse_usage_screen(screen, now=time.time())
                    if parsed_w:
                        found_windows, extra_models = parsed_w, parsed_e
                        refreshed = saw_refreshing and 'refreshing usage' not in lower
                        settled = (time.time() - usage_sent_at) >= 2.2
                        if refreshed or settled:
                            if refreshed:
                                # Drain any trailing bytes of the same Ink diff redraw frame.
                                drain_end = min(deadline, time.time() + 0.08)
                                while time.time() < drain_end:
                                    r2, _, _ = select.select([master], [], [], max(0.01, drain_end - time.time()))
                                    if not r2:
                                        break
                                    try:
                                        more = os.read(master, 8192)
                                    except OSError:
                                        break
                                    if not more:
                                        break
                                    if len(raw_output) < 524288:
                                        raw_output.extend(more)
                                screen = render_vt_screen(raw_output, rows=80, cols=160)
                                parsed_w, parsed_e = parse_usage_screen(screen, now=time.time())
                                if parsed_w:
                                    found_windows, extra_models = parsed_w, parsed_e
                            break

                if eof or proc.poll() is not None:
                    while True:
                        r2, _, _ = select.select([master], [], [], 0.02)
                        if not r2:
                            break
                        try:
                            more = os.read(master, 8192)
                        except OSError:
                            break
                        if not more:
                            break
                        if len(raw_output) < 524288:
                            raw_output.extend(more)
                    screen = render_vt_screen(raw_output, rows=80, cols=160)
                    lower = screen.lower()
                    if ('not logged in' in lower or '/login' in lower
                            or 'please log in' in lower or 'select login method' in lower):
                        auth_needed = True
                    elif sent_usage:
                        parsed_w, parsed_e = parse_usage_screen(screen, now=time.time())
                        if parsed_w:
                            found_windows, extra_models = parsed_w, parsed_e
                    break
        finally:
            if slave is not None:
                try:
                    os.close(slave)
                except OSError:
                    pass
            if proc is not None and proc.poll() is None:
                try:
                    os.write(master, b'\x1b\x03')
                except OSError:
                    pass
                proc.terminate()
                try:
                    proc.wait(timeout=0.35)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=1.0)
            try:
                os.close(master)
            except OSError:
                pass

        if found_windows:
            record_sampled_windows(found_windows, usage_file, extra_models=extra_models, now=time.time())
            with _probe_lock:
                _probe_state['cli_missing'] = False
                _probe_state['auth_required'] = False
        else:
            with _probe_lock:
                _probe_state['cli_missing'] = False
                if auth_needed:
                    _probe_state['auth_required'] = True
    finally:
        with _probe_lock:
            _probe_state['running'] = False
    return probe_snapshot(usage_file, app_usage_path=app_usage_path)


def trigger_background_sample(data=DATA_DIR, *, min_age=None, cli=None, home=None, cwd=None):
    """Kick off a non-blocking background `/usage` sample if not running and outside cooldown."""
    now = time.time()
    cooldown = AUTO_PROBE_INTERVAL if min_age is None else float(min_age)
    with _probe_lock:
        if _probe_state['running'] or (now - _probe_state['last_at'] < cooldown):
            return False
        _probe_state['running'] = True
        _probe_state['last_at'] = now
    try:
        threading.Thread(
            target=sample_now,
            kwargs={'data': data, 'cli': cli, 'home': home, 'cwd': cwd, 'force': False, '_claimed': True},
            daemon=True,
            name='claude-usage-sampler',
        ).start()
    except Exception:
        with _probe_lock:
            _probe_state['running'] = False
        return False
    return True


INSTALLED_SCRIPT = 'claude-statusline.py'
MARKER = 'claude-statusline.json'


def _user_settings(home=None):
    return (Path(home) if home else Path.home()) / '.claude' / 'settings.json'


def _atomic_write(path, text, mode=0o600):
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.with_name(f'.{path.name}.{os.getpid()}.{threading.get_ident()}.tmp')
    temporary.write_text(text, encoding='utf-8')
    os.chmod(temporary, mode)
    os.replace(temporary, path)


def status_line_command(data):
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
