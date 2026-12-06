"""Start a brand-new interactive Claude Code session for a board "new task".

The session is an ordinary interactive Claude Code CLI session running in a
detached `screen`, so it keeps running when the board restarts and the user
can attach to it with `screen -r`. It is never a continuation of an existing
session: later board follow-ups reach it only through the official Hooks,
exactly like a Claude App session.
"""
import ctypes
import json
import os
import re
from pathlib import Path
import shlex
import shutil
import struct
import subprocess
import sys
import threading
import uuid

CLAUDE_CONFIG = Path.home() / '.claude.json'
CLAUDE_RUNTIME_SESSIONS = CLAUDE_CONFIG.parent / '.claude' / 'sessions'
SCREEN = '/usr/bin/screen'
TEMPORARY_ROOTS = ('/tmp/', '/private/tmp/', '/var/folders/', '/private/var/folders/')
MAX_PROMPT = 34000  # a new session's first message, including image notes
MODELS = ('fable', 'opus', 'sonnet', 'haiku')  # Claude Code aliases for the latest model of each family
EFFORTS = ('low', 'medium', 'high', 'xhigh', 'max')
ATTACHMENT_ALLOWANCE = 4000  # the board's image attachment note for up to four images
_TRUST_CONFIG_LOCK = threading.Lock()

# macOS `getattrlist(ATTR_CMN_FULLPATH)` resolves canonical on-disk letter case using a metadata-only
# syscall without `open(path, O_RDONLY)`, which would otherwise trigger macOS TCC prompts and hang
# background services indefinitely on ~/Documents, ~/Downloads, or ~/Desktop.
_DARWIN_ATTRLIST_FULLPATH = struct.pack('=HHIIIII', 5, 0, 0x08000000, 0, 0, 0, 0)
_DARWIN_GETATTRLIST = None
_DARWIN_GETATTRLIST_LOADED = False


def _darwin_getattrlist():
    global _DARWIN_GETATTRLIST, _DARWIN_GETATTRLIST_LOADED
    if not _DARWIN_GETATTRLIST_LOADED:
        _DARWIN_GETATTRLIST_LOADED = True
        if sys.platform == 'darwin':
            try:
                _DARWIN_GETATTRLIST = ctypes.CDLL('/usr/lib/libSystem.B.dylib').getattrlist
            except (OSError, AttributeError):
                _DARWIN_GETATTRLIST = None
    return _DARWIN_GETATTRLIST


def real_path(path):
    """The folder's path with its on-disk letter case (macOS paths are case-insensitive).

    Claude Code keys folder trust by the real path, so a folder recorded as
    `growthgt` but named `growthGt` on disk would ask for trust again.
    """
    if not path:
        return None
    try:
        if not os.path.exists(path):
            return None
        resolved = os.path.realpath(path)
    except (OSError, TypeError, ValueError):
        return None
    getattrlist_fn = _darwin_getattrlist()
    if getattrlist_fn is not None:
        try:
            buf = ctypes.create_string_buffer(4096)
            rc = getattrlist_fn(os.fsencode(resolved), _DARWIN_ATTRLIST_FULLPATH, buf, ctypes.sizeof(buf), 0)
            if rc == 0:
                _total, ref_off, ref_len = struct.unpack_from('=IiI', buf.raw, 0)
                start = 4 + ref_off
                if 0 <= start and ref_len > 0 and start + ref_len <= len(buf.raw):
                    raw = buf.raw[start:start + ref_len].split(b'\0', 1)[0]
                    if raw:
                        return os.fsdecode(raw)
        except (OSError, struct.error, ValueError):
            pass
    return resolved


def is_managed_worktree_path(path, data_dir=None):
    """Whether a path is inside Tower's managed worktree directory."""
    if not path:
        return False
    if data_dir is None:
        from tatai import paths
        data_dir = paths.DATA_DIR
    try:
        root = Path(data_dir) / 'worktrees'
        root = real_path(root) or os.path.realpath(root)
        candidate = real_path(path) or os.path.realpath(path)
        return candidate != root and os.path.commonpath((root, candidate)) == root
    except (OSError, TypeError, ValueError):
        return False


def trusted_projects(config_path=None, data_dir=None):
    """Folders Claude Code already trusts on this Mac (no trust dialog would block a launch)."""
    try:
        config = json.loads(Path(config_path or CLAUDE_CONFIG).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return []
    projects = config.get('projects') if isinstance(config, dict) else None
    projects = projects if isinstance(projects, dict) else {}
    home_real = real_path(str(Path.home()))
    result, seen = [], set()
    for recorded, item in projects.items():
        if (not isinstance(recorded, str) or not isinstance(item, dict)
                or item.get('hasTrustDialogAccepted') is not True
                or not os.path.isabs(recorded) or not os.path.isdir(recorded)):
            continue
        path = real_path(recorded)
        trust = projects.get(path)
        if (not path or path in seen or not isinstance(trust, dict) or trust.get('hasTrustDialogAccepted') is not True
                or path.startswith(TEMPORARY_ROOTS) or (home_real and path == home_real)
                or is_managed_worktree_path(path, data_dir)):
            continue
        seen.add(path)
        result.append({'projectId': path, 'name': Path(path).name, 'rootPath': path,
                       'isGitRepository': os.path.exists(os.path.join(path, '.git'))})
    return sorted(result, key=lambda item: item['name'].lower())


def is_trusted(path, config_path=None):
    real = real_path(path)
    try:
        projects = json.loads(Path(config_path or CLAUDE_CONFIG).read_text(encoding='utf-8')).get('projects')
    except (OSError, ValueError, AttributeError):
        return False
    item = projects.get(real) if isinstance(projects, dict) and real else None
    return isinstance(item, dict) and item.get('hasTrustDialogAccepted') is True


def _replace_trust_config(target, config):
    tmp = target.with_name(f'.{target.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}')
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as out:
            json.dump(config, out, ensure_ascii=False, indent=2)
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)


def auto_trust_folder(path, config_path=None):
    """Trust a folder the board may open (inside home, or a home link into an external volume).

    Returns the trusted real path, or None for any other location (those keep failing as before).
    The board no longer asks the user to tick "trust this folder" for their own projects.
    """
    import folder_picker
    if not isinstance(path, str) or not path or folder_picker.inside_home(path) is None:
        return None
    if is_trusted(path, config_path):
        return real_path(path)
    return ensure_trusted_folder(path, config_path)


def ensure_trusted_folder(path, config_path=None):
    """Record folder trust in ~/.claude.json (folders the board opens are trusted automatically)."""
    real = real_path(path)
    if not real:
        raise ValueError('项目文件夹不存在')
    target = Path(config_path or CLAUDE_CONFIG)
    with _TRUST_CONFIG_LOCK:
        try:
            config = json.loads(target.read_text(encoding='utf-8')) if target.is_file() else {}
        except (OSError, ValueError):
            config = {}
        if not isinstance(config, dict):
            config = {}
        projects = config.get('projects')
        if not isinstance(projects, dict):
            projects = {}
            config['projects'] = projects
        entry = projects.get(real)
        if not isinstance(entry, dict):
            entry = {}
            projects[real] = entry
        if entry.get('hasTrustDialogAccepted') is not True:
            entry['hasTrustDialogAccepted'] = True
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            _replace_trust_config(target, config)
    return real


def revoke_trusted_folder(path, config_path=None):
    """Remove the folder's trust flag while preserving its other Claude settings."""
    if not path:
        return False
    target = Path(config_path or CLAUDE_CONFIG)
    with _TRUST_CONFIG_LOCK:
        try:
            # Cleanup may already have removed the worktree. Its stored key is absolute.
            real = real_path(path) or os.path.realpath(path)
            config = json.loads(target.read_text(encoding='utf-8'))
            projects = config.get('projects') if isinstance(config, dict) else None
            entry = projects.get(real) if isinstance(projects, dict) else None
            if not isinstance(entry, dict) or 'hasTrustDialogAccepted' not in entry:
                return False
            del entry['hasTrustDialogAccepted']
            if not entry:
                del projects[real]
            _replace_trust_config(target, config)
        except (OSError, TypeError, ValueError):
            return False
    return True


def needs_trust(config_path=None):
    """Folders trusted only under a differently-cased path: Claude will ask about them again."""
    try:
        projects = json.loads(Path(config_path or CLAUDE_CONFIG).read_text(encoding='utf-8')).get('projects')
    except (OSError, ValueError, AttributeError):
        return []
    projects = projects if isinstance(projects, dict) else {}
    offered = {item['rootPath'] for item in trusted_projects(config_path)}
    names = set()
    for recorded, item in projects.items():
        if (isinstance(recorded, str) and isinstance(item, dict) and item.get('hasTrustDialogAccepted') is True
                and os.path.isdir(recorded) and not recorded.startswith(TEMPORARY_ROOTS)):
            path = real_path(recorded)
            if path and path not in offered and not is_managed_worktree_path(path):
                names.add(path)
    return sorted(names)


def _project_config(cwd, config_path=None):
    try:
        config = json.loads(Path(config_path or CLAUDE_CONFIG).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    item = (config.get('projects') or {}).get(cwd) if isinstance(config, dict) else None
    return item if isinstance(item, dict) else {}


def undecided_mcp_servers(cwd, config_path=None):
    """Project MCP servers the user has neither allowed nor rejected for this folder.

    Interactive Claude Code asks about them on start; nobody can answer in a
    background terminal, so a board-started session runs without them, exactly
    as if "Continue without using this MCP server" had been chosen.
    """
    decided = _project_config(cwd, config_path)
    if decided.get('enableAllProjectMcpServers') is True:
        return []
    known = set(decided.get('enabledMcpjsonServers') or []) | set(decided.get('disabledMcpjsonServers') or [])
    names = []
    folder = Path(cwd)
    for directory in (folder, *folder.parents):
        try:
            servers = json.loads((directory / '.mcp.json').read_text(encoding='utf-8')).get('mcpServers')
        except (OSError, ValueError, AttributeError):
            continue
        for name in servers if isinstance(servers, dict) else {}:
            if isinstance(name, str) and name not in known and name not in names:
                names.append(name)
    return names


def resolve_claude():
    found = shutil.which('claude')
    if found:
        return found
    candidate = Path.home() / '.local' / 'bin' / 'claude'
    return str(candidate) if os.access(candidate, os.X_OK) else None


def clean_environment():
    """No inherited Claude host variables: the new session must look like a terminal session."""
    env = {key: value for key, value in os.environ.items()
           if not key.startswith(('CLAUDE_CODE_', 'CLAUDE_AGENT_SDK_')) and key not in {'CLAUDECODE', 'CLAUDE_PID'}}
    env.setdefault('TERM', 'xterm-256color')
    env.setdefault('LANG', 'en_US.UTF-8')
    return env


def screen_name(native):
    return 'sb-claude-' + native[:8]


def has_status_line(cwd, home=None):
    """Whether user or project settings already configure a status line (left alone)."""
    home = Path(home) if home else Path.home()
    candidates = [home / '.claude' / 'settings.json', home / '.claude' / 'settings.local.json']
    if cwd:
        candidates += [Path(cwd) / '.claude' / 'settings.json', Path(cwd) / '.claude' / 'settings.local.json']
    for path in candidates:
        try:
            data = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and data.get('statusLine'):
            return True
    return False


def launch(cwd, prompt, *, title=None, run=subprocess.run, claude=None, log_dir=None,
           config_path=None, native=None, readable=(), model=None, effort=None, bypass_permissions=False,
           usage_path=None, upload_dirs=()):
    """Start the session and return its native session id.

    `native` lets the board pick the id first, e.g. to file a draft's images under it;
    `readable` lists files (those images) the session may read without asking. They are
    granted as Read allow rules, not `--add-dir`: Claude Code asks in the terminal whether to
    trust an added directory, and nobody watches a background terminal.
    `upload_dirs` are the board's image folders for this session. Claude Code asks in the
    terminal before a file tool reads outside the working directories, which stalls a
    background session on the first follow-up image; listing them in
    `permissions.blockReadsExemptPaths` (honoured only from --settings) lets those reads
    through that check, while the board's PreToolUse hook still decides each read.
    `usage_path`, when given, gets the plan usage Claude Code reports to its status line
    (see claude_statusline.py), unless the user or project already has a status line.
    """
    if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > MAX_PROMPT + ATTACHMENT_ALLOWANCE:
        raise ValueError('prompt')
    claude = claude or resolve_claude()
    if not claude:
        raise RuntimeError('本机没有找到 claude 命令行')
    if not os.access(SCREEN, os.X_OK):
        raise RuntimeError('本机没有 screen，无法在后台启动 Claude 会话')
    native = str(uuid.UUID(native)) if native else str(uuid.uuid4())
    name = (title or prompt.strip().splitlines()[0])[:80]
    command = [SCREEN]
    if log_dir is not None:
        # Keep the terminal's output so the board can say what a stalled start is waiting for.
        log_dir = Path(log_dir)
        log_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        rc = log_dir / (native + '.screenrc')
        rc.write_text(f'logfile {log_dir / (native + ".log")}\nlogfile flush 1\n', encoding='utf-8')
        command += ['-c', str(rc), '-L']
    command += ['-dmS', screen_name(native), claude, '--session-id', native, '--name', name]
    if bypass_permissions:
        command += ['--permission-mode', 'bypassPermissions']
    if model is not None:
        if model not in MODELS:
            raise ValueError('model')
        command += ['--model', model]
    if effort is not None:
        if effort not in EFFORTS:
            raise ValueError('effort')
        command += ['--effort', effort]
    settings = {}
    skipped = undecided_mcp_servers(cwd, config_path)
    if skipped:
        settings['disabledMcpjsonServers'] = skipped
    files = [str(Path(path)) for path in readable]
    if any(not Path(path).is_absolute() for path in files):
        raise ValueError('readable')
    if files:
        # `//` marks an absolute path in a permission rule.
        settings['permissions'] = {'allow': ['Read(/' + path + ')' for path in files]}
    exempt = []
    for folder in upload_dirs:
        folder = str(folder)
        if not Path(folder).is_absolute():
            raise ValueError('upload_dirs')
        for spelling in (folder, os.path.realpath(folder)):  # each spelling a read may use
            if spelling not in exempt:
                exempt.append(spelling)
    if exempt:
        settings.setdefault('permissions', {})['blockReadsExemptPaths'] = exempt
    if usage_path is not None and not has_status_line(cwd):
        script = Path(__file__).resolve().with_name('claude_statusline.py')
        settings['statusLine'] = {'type': 'command', 'padding': 0,
                                  'command': ' '.join(shlex.quote(str(part)) for part in
                                                      (sys.executable, '-B', script, usage_path))}
    if settings:
        command += ['--settings', json.dumps(settings)]
    command += ['--', prompt.strip()]
    result = run(command, cwd=cwd, env=clean_environment(), capture_output=True, text=True, timeout=20)
    if result.returncode:
        raise RuntimeError('启动 Claude 会话失败：' + (result.stderr or result.stdout or '').strip()[:300])
    return native


ANSI = re.compile(r'\x1b\[[0-9;?<>=]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1bP[^\x1b]*\x1b\\|\x1b[()][A-Z0-9]|\x1b[=>78]|\r')


CURSOR_RIGHT = re.compile(r'\x1b\[(\d*)C')
CURSOR_COLUMN = re.compile(r'\x1b\[\d*G')


def startup_screen(native, log_dir):
    """Readable tail of a launched session's terminal, for a start that never reached Claude."""
    try:
        with (Path(log_dir) / (native + '.log')).open('rb') as log:
            log.seek(max(0, log.seek(0, os.SEEK_END) - 20000))
            raw = log.read(20000)
    except OSError:
        return ''
    text = raw.decode('utf-8', 'replace')
    # The TUI draws gaps by moving the cursor right or jumping to a column; both read as a space.
    text = CURSOR_RIGHT.sub(lambda m: ' ' * int(m.group(1) or 1), text)
    text = CURSOR_COLUMN.sub(' ', text)
    lines = [line.strip() for line in ANSI.sub('', text).split('\n') if line.strip()]
    return '\n'.join(lines[-12:])[-1200:]


def board_launched(native, log_dir):
    """A session this board started in a background terminal nobody watches."""
    return isinstance(native, str) and bool(native) and (Path(log_dir) / (native + '.screenrc')).is_file()


def terminal_wait_kind(native, log_dir):
    """Classify Claude's own question or approval dialog at the end of a screen log.

    Only the end of the output counts: an earlier dialog that was answered long
    ago still sits further back in the log while the session works on.
    """
    compact = ''.join(startup_screen(native, log_dir).split())[-300:]
    question = compact.rfind('Entertoselect')
    approval = compact.rfind('Doyouwantto')
    outside_read = compact.rfind('Allowthisreadoutsidetheworkingdirectories?')
    if outside_read >= 0 and 'Esctocancel·Tabtoamend' in compact[outside_read:]:
        approval = max(approval, outside_read)
    if approval > question:
        return 'approval'
    if question >= 0:
        return 'question'
    return None


def live_terminal_status(native):
    """Read the owning Claude CLI's process registration, if the host exposes one."""
    for path in CLAUDE_RUNTIME_SESSIONS.glob('*.json'):
        if not path.stem.isdecimal():
            continue
        try:
            state = json.loads(path.read_text(encoding='utf-8'))
            pid = int(path.stem)
            if not isinstance(state, dict) or state.get('sessionId') != native or state.get('pid') != pid or pid <= 0:
                continue
            os.kill(pid, 0)  # check that the registered owner is still alive
        except (OSError, ValueError, OverflowError):
            continue
        status = state.get('status')
        if status == 'waiting' and state.get('waitingFor') == 'permission prompt':
            return 'approval'
        if status in ('idle', 'running', 'waiting'):
            return status
    return None


TRUST_PROMPT = 'Yes,Itrustthisfolder'


def answer_trust_prompt(native, log_dir, *, run=subprocess.run, wait=25.0, sleep=None, clock=None):
    """Choose "Yes, I trust this folder" in a launched session's own trust prompt.

    Only called after the user ticked "I trust this folder" for this launch on
    the local board. Claude Code then records the trust itself. Returns True
    once the answer was sent, False if the prompt never appeared.
    """
    import time
    sleep = sleep or time.sleep
    clock = clock or time.monotonic
    deadline = clock() + wait
    while clock() < deadline:
        if TRUST_PROMPT in startup_screen(native, log_dir).replace(' ', ''):
            sleep(0.5)  # let the menu finish drawing before answering
            result = run([SCREEN, '-S', screen_name(native), '-p', '0', '-X', 'stuff', '\033[B\015'],
                         capture_output=True, text=True, timeout=10)
            return result.returncode == 0
        sleep(0.5)
    return False
