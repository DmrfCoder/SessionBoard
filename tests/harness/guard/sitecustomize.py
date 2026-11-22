"""Test-only guard loaded into every Python process of an isolated test run.

``tests/harness/isolate.py`` puts this directory first on ``PYTHONPATH``, so the
interpreter imports it at start-up (as ``sitecustomize``) in the test runner
and in every Python child the tests spawn. It installs an audit hook that
refuses, before the operation happens, to:

- run a real host CLI or macOS control command, even by absolute path
  (fake executables that tests create inside a temporary directory still run);
- read or write anything under the real HOME except the checkout, the test
  sandbox, the system temporary directory and the interpreter's own files;
- connect to the board's fixed ports or to any non-loopback address, or to
  resolve a non-local host name;
- signal a process that this test run did not start.

Each refusal raises ``GuardBlocked`` (a ``PermissionError``) and appends one line
to the guard log; the harness fails the run whenever that log is not empty.
Outside an isolated run (no ``TATAI_TEST_GUARD_LOG``) importing it does nothing.
"""
import ipaddress
import os
import sys
import threading

# Real commands a test must never execute (matched by basename).
BLOCKED_COMMANDS = frozenset({
    'launchctl', 'screen', 'open', 'osascript', 'sips', 'defaults', 'security', 'pmset',
    'killall', 'pkill', 'caffeinate', 'say', 'afplay', 'pbcopy', 'pbpaste', 'shortcuts',
    'ssh', 'scp', 'sftp', 'kinit', 'curl', 'wget', 'nc',
    'claude', 'codex', 'agy', 'agentapi', 'antigravity', 'gemini', 'lark-cli',
    'trae', 'trae-cn', 'code', 'cursor',
    'brew', 'npm', 'npx', 'pip', 'pip3',
})
# Default ports of the production board, its gateway and its tunnel.
FIXED_PORTS = frozenset({50542, 50543, 50544})
WRAPPERS = frozenset({'env', 'nohup', 'arch', 'xcrun', 'sudo', 'exec', 'time'})
LOCAL_NAMES = frozenset({'localhost', 'localhost.', 'ip6-localhost'})

# sqlite3.connect is audited from Python 3.10; on 3.9 the throw-away HOME covers it.
PATH_READ_EVENTS = {'os.listdir': (0,), 'os.scandir': (0,), 'os.listxattr': (0,), 'os.getxattr': (0,),
                    'sqlite3.connect': (0,)}
PATH_WRITE_EVENTS = {
    'os.mkdir': (0,), 'os.remove': (0,), 'os.rmdir': (0,), 'os.rename': (0, 1), 'os.link': (1,),
    'os.symlink': (1,), 'os.chmod': (0,), 'os.chown': (0,), 'os.chflags': (0,), 'os.lchflags': (0,),
    'os.utime': (0,), 'os.truncate': (0,), 'os.setxattr': (0,), 'os.removexattr': (0,),
    'os.mkfifo': (0,), 'os.mknod': (0,), 'shutil.rmtree': (0,), 'shutil.move': (0, 1),
    'shutil.chown': (0,),
}
# Audit argument positions: (executable, argv, env, cwd).
EXEC_EVENTS = {'subprocess.Popen': (0, 1, 3, 2), 'os.exec': (0, 1, 2, None), 'os.posix_spawn': (0, 1, 2, None)}
WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND


class GuardBlocked(PermissionError):
    """An isolated test tried to reach the real system."""


def _fold(path):
    return path.casefold() if sys.platform == 'darwin' else path


def _roots(values):
    """Normalised absolute roots, with symlink-resolved twins, deduplicated."""
    roots = []
    for value in values:
        if not value:
            continue
        for item in (os.path.abspath(value), os.path.realpath(value)):
            item = _fold(os.path.normpath(item))
            if item not in roots and item != os.sep:
                roots.append(item)
    return tuple(roots)


def _under(path, roots):
    path = _fold(path)
    return any(path == root or path.startswith(root + os.sep) for root in roots)


def _as_path(value, cwd=None):
    if value is None or isinstance(value, int):
        return None
    try:
        value = os.fspath(value)
    except TypeError:
        return None
    if isinstance(value, bytes):
        value = os.fsdecode(value)
    if not value or '\0' in value:
        return None
    if not os.path.isabs(value):
        try:
            value = os.path.join(os.fsdecode(cwd) if cwd else os.getcwd(), value)
        except OSError:
            return None
    return os.path.normpath(value)


def command_names(executable, args):
    """Basenames of the program a process event would run, looking through wrappers."""
    words = []
    if isinstance(args, (str, bytes)):
        words = os.fsdecode(args).split()
    elif isinstance(args, (list, tuple)):
        words = [os.fsdecode(a) if isinstance(a, (str, bytes, os.PathLike)) else '' for a in args]
    names = []
    if executable:
        names.append(executable)
    if words:
        names.append(words[0])
        if len(words) > 2 and words[1] == '-c' and os.path.basename(words[0]) in {'sh', 'bash', 'zsh', 'dash'}:
            names.extend(words[2].split()[:1])
        index = 0
        while index < len(words) and os.path.basename(words[index]) in WRAPPERS:
            index += 1
            while index < len(words) and (words[index].startswith('-') or '=' in words[index]):
                index += 1
            if index < len(words):
                names.append(words[index])
    return [os.fsdecode(n) for n in names if n]


def address_problem(address):
    """Why a socket address is off limits, or None when it stays local and isolated."""
    if isinstance(address, (str, bytes)):
        return None  # AF_UNIX path; checked as a file path by the caller
    if not isinstance(address, tuple) or len(address) < 2:
        return None
    host, port = address[0], address[1]
    if isinstance(host, bytes):
        host = host.decode('ascii', 'replace')
    if not isinstance(host, str):
        return None
    problem = host_problem(host)
    if problem:
        return problem
    if isinstance(port, int) and port in FIXED_PORTS:
        return 'fixed board port %d' % port
    return None


def host_problem(host):
    if host is None:
        return None
    if isinstance(host, bytes):
        host = host.decode('ascii', 'replace')
    host = str(host).strip().lower()
    if host == '<broadcast>':
        return 'broadcast address'
    if not host or host in LOCAL_NAMES:
        return None
    try:
        ip = ipaddress.ip_address(host.split('%', 1)[0])
    except ValueError:
        return 'host name lookup %r' % host
    if ip.is_loopback or ip.is_unspecified:
        return None
    return 'non-loopback address %s' % host


class Guard:
    def __init__(self, log, protected, allowed, temporary, root_pid):
        self.log = log
        self.protected = _roots(protected)
        self.allowed = _roots(allowed)
        self.temporary = _roots(temporary)
        self.root_pid = root_pid
        self.local = threading.local()
        # Children this process started (see track_spawns). A child that is exiting but not yet
        # reaped has no readable parent pid, so its ancestry cannot be walked any more.
        self.spawned = set()

    # -- decisions -----------------------------------------------------
    def forbidden_path(self, path):
        return path is not None and _under(path, self.protected) and not _under(path, self.allowed)

    def blocked_program(self, executable, args, env=None, cwd=None):
        for name in command_names(executable, args):
            if os.path.basename(name) not in BLOCKED_COMMANDS:
                continue
            location = self._locate(name, env, cwd)
            # A missing program fails on its own; fakes and the harness stubs
            # live in temporary directories and may run.
            if location is not None and not _under(location, self.temporary):
                return name
        return None

    def _locate(self, name, env, cwd):
        if os.sep in name:
            path = _as_path(name, cwd)
            return path if path and os.path.exists(path) else None
        import shutil
        path = env.get('PATH') if isinstance(env, dict) else None
        found = shutil.which(name, path=path if path is not None else os.environ.get('PATH'))
        return _as_path(found) if found else None

    def foreign_signal(self, pid, sig, group=False):
        if not sig:
            return None  # existence probe
        if not group and pid == -1:
            return 'signal %s to every process' % sig
        if group or pid <= 0:
            pgid = abs(pid) if pid else os.getpgrp()
            members = group_members(pgid)
            if members is None:
                return 'signal %s to process group %s (process table unavailable)' % (sig, pgid)
            outsiders = [p for p in members if not self.descends(p)]
            if outsiders:
                return 'signal %s to process group %s (includes foreign %s)' % (sig, pgid, outsiders[:5])
            return None
        if self.descends(pid) or not _exists(pid):
            return None
        return 'signal %s to foreign process %s' % (sig, pid)

    def descends(self, pid):
        """True for processes of this run: below the harness or below this process.

        A process whose parent cannot be read (on macOS: exiting, not yet reaped) counts only if
        this process started it. The recorded pids are consulted only then, so a pid reused by a
        foreign process after our child was reaped is still judged by its real ancestry."""
        seen, own = set(), os.getpid()
        while pid not in seen and pid > 1:
            if pid in (self.root_pid, own):
                return True
            seen.add(pid)
            info = process_info(pid)
            if info is None:
                return pid in self.spawned
            pid = info[0]
        return False

    def note_spawn(self, pid):
        if isinstance(pid, int) and pid > 0:
            self.spawned.add(pid)

    def track_spawns(self):
        """Record the pid of every child this process starts, at the moment it starts it."""
        import subprocess
        guard = self

        execute_child = subprocess.Popen._execute_child

        def _execute_child(popen, *args, **kwargs):
            try:
                return execute_child(popen, *args, **kwargs)
            finally:
                guard.note_spawn(getattr(popen, 'pid', None))

        subprocess.Popen._execute_child = _execute_child

        def returning_pid(original, pick):
            def spawn(*args, **kwargs):
                result = original(*args, **kwargs)
                guard.note_spawn(pick(result))
                return result
            return spawn

        for name, pick in (('fork', lambda r: r), ('forkpty', lambda r: r[0]),
                           ('posix_spawn', lambda r: r), ('posix_spawnp', lambda r: r)):
            original = getattr(os, name, None)
            if original is not None:
                setattr(os, name, returning_pid(original, pick))

    # -- audit hook ----------------------------------------------------
    def __call__(self, event, args):
        if event not in WATCHED or getattr(self.local, 'busy', False):
            return
        self.local.busy = True
        try:
            problem = self.inspect(event, args)
        finally:
            self.local.busy = False
        if problem:
            self.refuse(event, problem)

    def inspect(self, event, args):
        if event == 'open':
            path = _as_path(args[0])
            if self.forbidden_path(path):
                mode, flags = args[1], args[2] if len(args) > 2 else 0
                writing = (any(c in mode for c in 'wax+') if isinstance(mode, str)
                           else bool((flags or 0) & WRITE_FLAGS))
                return '%s real HOME path %s' % ('write' if writing else 'read', path)
        elif event in PATH_READ_EVENTS or event in PATH_WRITE_EVENTS:
            for index in PATH_READ_EVENTS.get(event) or PATH_WRITE_EVENTS[event]:
                path = _as_path(args[index]) if len(args) > index else None
                if self.forbidden_path(path):
                    return '%s on real HOME path %s' % (event, path)
        elif event in EXEC_EVENTS:
            positions = [args[i] if i is not None and i < len(args) else None for i in EXEC_EVENTS[event]]
            executable, argv, env, cwd = positions
            name = self.blocked_program(executable, argv, env, cwd)
            if name:
                return 'real command %s %s' % (name, _brief(argv))
        elif event == 'os.system':
            name = self.blocked_program(None, args[0])
            if name:
                return 'real command %s via os.system' % name
        elif event in ('socket.connect', 'socket.sendto', 'socket.bind'):
            address = args[1]
            if isinstance(address, (str, bytes)):
                path = _as_path(address)
                return 'unix socket on real HOME path %s' % path if self.forbidden_path(path) else None
            problem = address_problem(address)
            if event == 'socket.bind' and problem and not problem.startswith('fixed'):
                return None  # binding a local test listener is fine
            return '%s to %s (%s)' % (event, address[:2], problem) if problem else None
        elif event in ('socket.getaddrinfo', 'socket.gethostbyname', 'socket.gethostbyname_ex',
                       'socket.gethostbyaddr'):
            problem = host_problem(args[0])
            if problem and args[0] != _hostname():
                return '%s (%s)' % (event, problem)
        elif event == 'os.kill':
            return self.foreign_signal(args[0], args[1])
        elif event == 'os.killpg':
            return self.foreign_signal(args[0], args[1], group=True)
        return None

    def refuse(self, event, problem):
        line = '[python %s] %s | pid=%d | %s\n' % (event, problem, os.getpid(), _where())
        self.local.busy = True
        try:
            with open(self.log, 'a', encoding='utf-8') as handle:
                handle.write(line)
            os.write(2, ('tatai test guard: blocked ' + problem + '\n').encode('utf-8', 'replace'))
        except OSError:
            pass
        finally:
            self.local.busy = False
        raise GuardBlocked(1, 'tatai test guard blocked ' + problem + '; mock it in the test')


def _exists(pid):
    try:
        os.kill(pid, 0)  # audited as a harmless probe
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


_LIBPROC = []


def _libproc():
    """libproc through ctypes; /bin/ps is setuid and unavailable inside sandboxes."""
    if not _LIBPROC:
        import ctypes

        class BsdInfo(ctypes.Structure):  # struct proc_bsdinfo, <sys/proc_info.h>
            _fields_ = [('flags', ctypes.c_uint32), ('status', ctypes.c_uint32), ('xstatus', ctypes.c_uint32),
                        ('pid', ctypes.c_uint32), ('ppid', ctypes.c_uint32), ('ids', ctypes.c_uint32 * 7),
                        ('comm', ctypes.c_char * 16), ('name', ctypes.c_char * 32), ('nfiles', ctypes.c_uint32),
                        ('pgid', ctypes.c_uint32), ('pjobc', ctypes.c_uint32), ('tdev', ctypes.c_uint32),
                        ('tpgid', ctypes.c_uint32), ('nice', ctypes.c_int32), ('start', ctypes.c_uint64 * 2)]
        try:
            lib = ctypes.CDLL('/usr/lib/libSystem.B.dylib', use_errno=True)
            lib.proc_pidinfo, lib.proc_listpids  # noqa: B018 - both must exist
        except (OSError, AttributeError):
            lib = None
        _LIBPROC.append((lib, BsdInfo, ctypes))
    return _LIBPROC[0]


def process_info(pid):
    """(parent pid, process group) of a live process, or None."""
    if sys.platform == 'darwin':
        lib, BsdInfo, ctypes = _libproc()
        if lib is not None:
            info = BsdInfo()
            size = lib.proc_pidinfo(pid, 3, 0, ctypes.byref(info), ctypes.sizeof(info))  # PROC_PIDTBSDINFO
            return (info.ppid, info.pgid) if size == ctypes.sizeof(info) else None
    elif os.path.isdir('/proc'):
        try:
            with open('/proc/%d/stat' % pid, 'rb') as handle:
                fields = handle.read().rsplit(b')', 1)[1].split()
            return int(fields[1]), int(fields[2])
        except (OSError, IndexError, ValueError):
            return None
    table = _ps_table()
    return None if table is None else table.get(pid)


def group_members(pgid):
    """PIDs in a process group, or None when they cannot be listed."""
    if sys.platform == 'darwin':
        lib, _, ctypes = _libproc()
        if lib is not None:
            buffer = (ctypes.c_int * 4096)()
            used = lib.proc_listpids(2, pgid, buffer, ctypes.sizeof(buffer))  # PROC_PGRP_ONLY
            if used < 0:
                return None
            return [p for p in buffer[:used // ctypes.sizeof(ctypes.c_int)] if p > 0]
    elif os.path.isdir('/proc'):
        members = []
        for name in os.listdir('/proc'):
            info = process_info(int(name)) if name.isdigit() else None
            if info and info[1] == pgid:
                members.append(int(name))
        return members
    table = _ps_table()
    return None if table is None else [p for p, (_, g) in table.items() if g == pgid]


def _ps_table():
    import subprocess
    try:
        out = subprocess.run(['/bin/ps', '-A', '-o', 'pid=,ppid=,pgid='], capture_output=True,
                             text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    table = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 3 and all(p.isdigit() for p in parts):
            table[int(parts[0])] = (int(parts[1]), int(parts[2]))
    return table


WATCHED = frozenset({'open', 'os.system', 'socket.connect', 'socket.sendto', 'socket.bind',
                     'socket.getaddrinfo', 'socket.gethostbyname', 'socket.gethostbyname_ex',
                     'socket.gethostbyaddr', 'os.kill', 'os.killpg'}
                    | set(PATH_READ_EVENTS) | set(PATH_WRITE_EVENTS) | set(EXEC_EVENTS))


def _hostname():
    import socket
    try:
        return socket.gethostname()
    except OSError:
        return None


def _brief(argv):
    text = ' '.join(os.fsdecode(a) for a in argv) if isinstance(argv, (list, tuple)) else str(argv)
    text = text.replace('\n', ' ')
    return text if len(text) <= 160 else text[:157] + '...'


def _where():
    """Innermost frames that belong to the checkout, to name the offending test."""
    repo = os.environ.get('TATAI_TEST_REPO', '')
    frames, frame = [], sys._getframe(2)
    while frame is not None and len(frames) < 4:
        name = frame.f_code.co_filename
        if repo and name.startswith(repo) and '/tests/harness/' not in name:
            frames.append('%s:%d %s' % (os.path.relpath(name, repo), frame.f_lineno, frame.f_code.co_name))
        frame = frame.f_back
    return ' <- '.join(frames) or 'outside the checkout'


def from_environment(environ=os.environ):
    """Build the guard an isolated run configured, or None outside one."""
    log = environ.get('TATAI_TEST_GUARD_LOG')
    if not log:
        return None
    split = lambda name: [p for p in environ.get(name, '').split(os.pathsep) if p]
    # The interpreter's own files, including Apple's per-user bytecode cache.
    interpreter = [sys.prefix, sys.base_prefix, sys.exec_prefix, getattr(sys, 'pycache_prefix', None),
                   os.path.dirname(os.path.dirname(os.path.realpath(sys.executable)))]
    allowed = split('TATAI_TEST_ALLOW') + [p for p in interpreter if p]
    return Guard(log, split('TATAI_TEST_REAL_HOME'), allowed, split('TATAI_TEST_TEMP'),
                 int(environ.get('TATAI_TEST_ROOT_PID') or 0))


def install():
    guard = from_environment()
    if guard is not None:
        sys.addaudithook(guard)
        guard.track_spawns()
    return guard


if __name__ == 'sitecustomize':
    install()
