"""Bounded, read-only polling for the dynamic team controller."""
from __future__ import annotations

import ast
import builtins
import codecs
import hashlib
import os
import re
import selectors
import shlex
import signal
import subprocess
import sys
import threading
import time
from urllib.parse import urlsplit

from tatai.core.worktree_guard import _main_readonly_git

PROBE_MIN_INTERVAL_SECS, PROBE_MAX_INTERVAL_SECS, PROBE_DEFAULT_INTERVAL_SECS = 5, 300, 30
PROBE_MIN_TIMEOUT_SECS, PROBE_MAX_TIMEOUT_SECS, PROBE_DEFAULT_TIMEOUT_SECS = 10, 300, 180
PROBE_MIN_CMD_TIMEOUT_SECS, PROBE_MAX_CMD_TIMEOUT_SECS, PROBE_DEFAULT_CMD_TIMEOUT_SECS = 2, 60, 20
PROBE_OUTPUT_EXCERPT_LIMIT = 1500
_INTERRUPT_POLL_SECS = 0.05
_TERMINATE_GRACE_SECS = 0.15
_EXEC_PATH = '/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin:/usr/local/bin'
_idle_event = threading.Event()

# Rebuild the shell expression from literal argv and verified operators. Shell
# expansion, command substitution, assignments and free-form shell are excluded.
_TOKEN_RE = re.compile(
    r"(?P<unsupported>\|&|&>>|>>|<<|<>|>&|<&|>\|)"
    r"|(?P<redirect>2>&1|&>|[12]?>(?![>&|]))|(?P<connector>&&|\|\|?)|(?P<space>[ \t]+)"
    r"""|(?P<word>(?:'[^']*'|"(?:\\[\s\S]|[^"\\])*"|\\[^\r\n]|[^\s'"\\;&|<>(){}])+)"""
)
_MAX_COMMAND_CHARS = 2000
_CONTROL_RE = re.compile(r'[\x00-\x08\x0b-\x1f\x7f-\x9f]')
_SIMPLE_READ_COMMANDS = {
    'basename', 'cat', 'cksum', 'cmp', 'cut', 'date', 'dirname', 'echo', 'false',
    'head', 'ls', 'printf', 'pwd', 'readlink', 'realpath', 'sort', 'stat', 'tail',
    'test', 'tr', 'true', 'wc',
}
_CURL_FLAGS = {
    '--fail', '--fail-with-body', '--silent', '--show-error', '--head',
    '--location', '--compressed', '--no-progress-meter', '--include',
}
_CURL_VALUES = {
    '-H', '--header', '-m', '--max-time', '--connect-timeout', '--retry',
    '--retry-delay', '--max-redirs', '--cacert', '-u', '--user', '-w', '--write-out',
}
_WGET_FLAGS = {'-q', '-nv', '--quiet', '--no-verbose', '--spider', '--no-cookies'}
_WGET_VALUES = {'-T', '--timeout', '-t', '--tries', '--header', '--max-redirect'}
_GIT_METADATA_QUERIES = {
    'branch', 'cat-file', 'describe', 'ls-files', 'ls-tree', 'merge-base',
    'rev-list', 'rev-parse',
}
_JQ_FLAGS = {
    '--exit-status', '--raw-output', '--compact-output', '--slurp', '--null-input',
    '--raw-input', '--sort-keys', '--monochrome-output', '--join-output',
}
_PYTHON_NODES = (
    ast.Module, ast.Expr, ast.Import, ast.alias, ast.Assign, ast.Name, ast.Load,
    ast.Store, ast.Constant, ast.Attribute, ast.Call, ast.keyword, ast.Subscript,
    ast.Slice, ast.List, ast.Tuple, ast.Dict, ast.Set, ast.If, ast.IfExp,
    ast.ListComp, ast.GeneratorExp, ast.DictComp, ast.comprehension, ast.Compare,
    ast.BoolOp, ast.UnaryOp, ast.BinOp, ast.cmpop, ast.boolop, ast.unaryop, ast.operator,
)
_PYTHON_FUNCTIONS = {
    'print', 'len', 'sum', 'any', 'all', 'sorted', 'min', 'max', 'str', 'int',
    'float', 'bool', 'list', 'dict', 'set', 'enumerate', 'zip', 'range',
}
_PYTHON_FORBIDDEN_NAMES = set(dir(builtins)) - _PYTHON_FUNCTIONS
_PYTHON_RESERVED_NAMES = _PYTHON_FUNCTIONS | {'json', 'sys'}
_PYTHON_ATTRS = {
    'stdin', 'argv', 'load', 'loads', 'dumps', 'exit', 'read', 'readline',
    'get', 'items', 'keys', 'values', 'count', 'startswith', 'endswith', 'strip',
}


def probe_limits(*, interval=None, timeout=None, cmd_timeout=None):
    def clamp(value, minimum, maximum, default):
        try:
            value = int(value)
        except (TypeError, ValueError, OverflowError):
            value = default
        return max(minimum, min(maximum, value))

    return {
        'interval': clamp(interval, PROBE_MIN_INTERVAL_SECS, PROBE_MAX_INTERVAL_SECS, PROBE_DEFAULT_INTERVAL_SECS),
        'timeout': clamp(timeout, PROBE_MIN_TIMEOUT_SECS, PROBE_MAX_TIMEOUT_SECS, PROBE_DEFAULT_TIMEOUT_SECS),
        'cmd_timeout': clamp(cmd_timeout, PROBE_MIN_CMD_TIMEOUT_SECS, PROBE_MAX_CMD_TIMEOUT_SECS,
                             PROBE_DEFAULT_CMD_TIMEOUT_SECS),
    }


def _check_python(args):
    if len(args) < 2 or args[0] != '-c':
        raise ValueError('探针 Python 仅支持 -c 和只读脚本')
    try:
        tree = ast.parse(args[1])
    except SyntaxError as exc:
        raise ValueError(f'探针 python3 -c 第 {exc.lineno} 行语法错误：{exc.msg}') from None
    except (ValueError, RecursionError):
        raise ValueError('探针 python3 -c 无法解析脚本') from None
    for node in ast.walk(tree):
        if not isinstance(node, _PYTHON_NODES):
            raise ValueError(f'探针 python3 -c 不支持语法 {type(node).__name__}')
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name not in {'json', 'sys'}:
                    raise ValueError(f'探针 python3 -c 禁止导入 {alias.name[:80]}，仅允许 json 和 sys')
        if isinstance(node, ast.Name) and (
            node.id.startswith('_') or node.id in _PYTHON_FORBIDDEN_NAMES
            or isinstance(node.ctx, ast.Store) and node.id in _PYTHON_RESERVED_NAMES
        ):
            raise ValueError(f'探针 python3 -c 禁止使用或改写名称 {node.id[:80]}')
        if isinstance(node, ast.alias) and node.asname and (
            node.asname.startswith('_') or node.asname in _PYTHON_FORBIDDEN_NAMES | _PYTHON_RESERVED_NAMES
        ):
            raise ValueError(f'探针 python3 -c 禁止使用导入别名 {node.asname[:80]}')
        if isinstance(node, ast.Attribute) and (
            not isinstance(node.ctx, ast.Load) or node.attr not in _PYTHON_ATTRS
        ):
            raise ValueError(f'探针 python3 -c 禁止访问或改写属性 {node.attr[:80]}')
        if isinstance(node, ast.Call) and not (
            isinstance(node.func, ast.Attribute)
            or isinstance(node.func, ast.Name) and node.func.id in _PYTHON_FUNCTIONS
        ):
            name = node.func.id[:80] if isinstance(node.func, ast.Name) else type(node.func).__name__
            raise ValueError(f'探针 python3 -c 禁止调用 {name}')


def _read_only_uniq(args):
    options = iter(args)
    for arg in options:
        if arg == '--':
            return len(list(options)) <= 1
        if arg == '-' or not arg.startswith('-'):
            # uniq accepts an optional output file after its input file.
            return next(options, None) is None
        if arg in {'--count', '--repeated', '--unique', '--ignore-case'}:
            continue
        if arg.startswith('--'):
            option, separator, count = arg.partition('=')
            if option not in {'--skip-fields', '--skip-chars'}:
                return False
            if not separator:
                count = next(options, '')
        else:
            short = re.fullmatch(r'-(?:[cdui]+|[cdui]*[fs](?P<count>[0-9]*))', arg)
            if short is None:
                return False
            count = short['count']
            if count is None:
                continue
            if not count:
                count = next(options, '')
        if re.fullmatch(r'[0-9]+', count) is None:
            return False
    return True


def _check_http_query(program, args):
    urls = []
    has_output = False
    i = 0
    while i < len(args):
        option = args[i]
        i += 1
        if option.startswith(('http://', 'https://')):
            urls.append(option)
            continue
        key, sep, value = option.partition('=')
        if program == 'curl':
            if option in _CURL_FLAGS or re.fullmatch(r'-[fsSILi]+', option):
                continue
            accepts_value = key in _CURL_VALUES or key in {'-X', '--request', '--url'}
        else:
            if option in _WGET_FLAGS:
                continue
            accepts_value = key in _WGET_VALUES or key in {'-O', '--output-document', '--method'}
        if not accepts_value:
            if '://' in option:
                raise ValueError(f'探针 {program} 仅支持 HTTP(S) URL')
            raise ValueError(f'探针 {program} 不支持参数 {key[:80]!r}')
        if not sep:
            if i == len(args):
                raise ValueError(f'探针 {program} 参数 {key!r} 缺少值')
            value = args[i]
            i += 1
        if key in {'-X', '--request', '--method'} and value not in {'GET', 'HEAD'}:
            raise ValueError(f'探针 {program} 参数 {key!r} 仅允许 GET 或 HEAD')
        if key in {'-O', '--output-document'}:
            if value not in {'-', '/dev/null'}:
                raise ValueError(f'探针 {program} 参数 {key!r} 仅允许输出到标准输出或 /dev/null')
            has_output = True
        if key == '--url':
            urls.append(value)
        if key in {'-H', '--header'} and (value.startswith('@') or value.partition(':')[0].strip().lower() in {
            'x-http-method', 'x-http-method-override', 'x-method-override',
        }):
            raise ValueError(f'探针 {program} 参数 {key!r} 禁止从文件读取请求头或覆盖请求方法')
        if key in {'-w', '--write-out'} and ('%output{' in value.casefold() or value.startswith('@')):
            raise ValueError(f'探针 {program} 参数 {key!r} 禁止使用文件')
    try:
        valid_urls = all(urlsplit(url).scheme in {'http', 'https'} and urlsplit(url).hostname for url in urls)
    except ValueError:
        valid_urls = False
    if not urls or not valid_urls:
        raise ValueError(f'探针 {program} 需要有效的 HTTP(S) URL')
    if program == 'wget' and not has_output:
        raise ValueError('探针 wget 需要 -O - 或 -O /dev/null')


def _check_readonly_argv(words):
    executable, *args = words
    directory, program = os.path.split(executable)
    if directory and directory not in _EXEC_PATH.split(':'):
        raise ValueError(f'探针命令 {executable[:80]!r} 不在受信任的可执行文件目录')
    if program == 'uniq':
        if not _read_only_uniq(args):
            raise ValueError('探针 uniq 参数不受支持，仅允许白名单选项和一个输入文件')
        return
    if program == '[':
        if not args or args[-1] != ']':
            raise ValueError('探针 [ 查询必须以独立的 ] 结尾')
        return
    if program == 'pgrep':
        for arg in args:
            if arg == '--':
                break
            if arg.startswith('-') and not re.fullmatch(r'-[acfilnovx]+', arg):
                raise ValueError(f'探针 pgrep 不支持参数 {arg[:80]!r}')
        return
    if program in _SIMPLE_READ_COMMANDS:
        # sort may write an output file. Reject its output option, including combined short flags.
        if program == 'sort':
            for arg in args:
                if arg.startswith('-') and arg != '--' and not re.fullmatch(r'-[bdfghinruV]+', arg):
                    raise ValueError(f'探针 sort 不支持参数 {arg[:80]!r}')
        return
    if program == 'git':
        options = list(args)
        while options and options[0] in {'-C', '--no-pager', '-P', '--no-optional-locks'}:
            options = options[2:] if options[0] == '-C' else options[1:]
        if not options:
            raise ValueError('探针 git 缺少只读子命令')
        if options[0] not in _GIT_METADATA_QUERIES:
            raise ValueError(f'探针禁止 git {options[0][:80]}，仅允许 Git 元数据查询')
        if not _main_readonly_git(args):
            raise ValueError(f'探针 git {options[0]} 的参数超出只读白名单')
        for arg in options[1:]:
            if arg != '--' and arg.startswith('--') and '--filters'.startswith(arg.split('=', 1)[0]):
                raise ValueError(f'探针 git {options[0]} 不支持参数 {arg[:80]!r}')
        return
    if program in {'curl', 'wget'}:
        return _check_http_query(program, args)
    if re.fullmatch(r'python(?:3(?:\.\d+)?)?', program):
        return _check_python(args)
    if program == 'jq':
        for arg in args:
            if arg.startswith('-') and arg != '--' and arg not in _JQ_FLAGS and not re.fullmatch(r'-[ecrsRnSMj]+', arg):
                raise ValueError(f'探针 jq 不支持参数 {arg[:80]!r}')
        return
    if program in {'grep', 'egrep', 'fgrep', 'rg'}:
        for arg in args:
            if arg.startswith(('--pre', '--hostname-bin', '--search-zip')) or (
                arg.startswith('-') and not arg.startswith('--') and 'z' in arg[1:]
            ):
                raise ValueError(f'探针 {program} 不支持参数 {arg[:80]!r}')
        return
    raise ValueError(f'探针不支持命令 {program[:80]!r}，仅允许白名单只读查询')


def _normalize_probe_command(command):
    if not isinstance(command, str):
        raise ValueError('探针命令为空')
    command = command.replace('\r\n', '\n').strip(' \t\n')
    if not command:
        raise ValueError('探针命令为空')
    if len(command) > _MAX_COMMAND_CHARS:
        raise ValueError(f'探针命令超过 {_MAX_COMMAND_CHARS} 字符上限（实际 {len(command)} 字符）')
    if control := _CONTROL_RE.search(command):
        raise ValueError(f'探针命令含非法控制字符 U+{ord(control[0]):04X}')

    parts = []
    quote = None
    pos = 0
    while pos < len(command):
        char = command[pos]
        if char == '\\' and quote != "'":
            escaped = command[pos + 1:pos + 2]
            if not escaped:
                raise ValueError('探针命令末尾的反斜杠缺少转义字符')
            if escaped == '\n' and quote is None:
                pos += 2
                while pos < len(command) and command[pos] in ' \t':
                    pos += 1
                parts.append(' ')
            else:
                parts.append(char + escaped)
                pos += 2
            continue
        if quote != "'":
            if command.startswith('$(', pos):
                raise ValueError('探针禁止命令替换 $(...)')
            if char == '`':
                raise ValueError('探针禁止反引号命令替换 `...`')
        if char == quote:
            quote = None
        elif quote is None:
            if char in {"'", '"'}:
                quote = char
            elif char == '\n':
                raise ValueError('探针命令含引号外裸换行，请写成一行或用反斜杠续行')
        parts.append(char)
        pos += 1
    if quote:
        raise ValueError(f'探针命令的引号 {quote!r} 未闭合')
    return ''.join(parts)


def _probe_shell(command):
    command = _normalize_probe_command(command)
    words, redirects, rendered, stages = [], [], [], []
    pending_redirect = None
    pos = 0
    while pos < len(command):
        token = _TOKEN_RE.match(command, pos)
        if token is None:
            raise ValueError(f'探针不支持 shell 符号 {command[pos]!r}')
        pos = token.end()
        value = token.group()
        if token.lastgroup == 'space':
            continue
        if token.lastgroup == 'unsupported':
            raise ValueError(f'探针不支持 shell 运算符 {value!r}')
        if pending_redirect:
            if token.lastgroup != 'word' or shlex.split(value) != ['/dev/null']:
                raise ValueError(f'探针重定向 {pending_redirect!r} 的目标仅允许 /dev/null')
            redirects.append(pending_redirect + '/dev/null')
            pending_redirect = None
        elif token.lastgroup == 'redirect':
            if value == '2>&1':
                redirects.append(value)
            else:
                pending_redirect = value
        elif token.lastgroup == 'word':
            words.extend(shlex.split(value))
        else:
            if not words:
                raise ValueError(f'探针连接符 {value!r} 前缺少只读命令')
            rendered.extend([_render_stage(words, redirects), value])
            stages.append(words)
            words, redirects = [], []
    if pending_redirect:
        raise ValueError(f'探针重定向 {pending_redirect!r} 缺少 /dev/null')
    if not words and rendered:
        raise ValueError(f'探针连接符 {rendered[-1]!r} 后缺少只读命令')
    rendered.append(_render_stage(words, redirects))
    stages.append(words)
    return ' '.join(rendered), stages


def _render_stage(words, redirects):
    if not words:
        raise ValueError('探针缺少只读命令')
    _check_readonly_argv(words)
    executable, *args = words
    program = os.path.basename(executable)
    if program == 'curl':
        args = ['-q', '--globoff', '--proto', '=http,https', '--proto-redir', '=http,https', *args]
    elif program == 'wget':
        args = ['--no-config', '--no-cookies', '--no-hsts', *args]
    elif program == 'git':
        args = ['--no-pager', '--no-optional-locks', '-c', 'protocol.allow=never', *args]
    elif program == 'rg':
        args = ['--no-config', *args]
    elif program.startswith('python'):
        executable = sys.executable
        args = ['-I', '-S', '-B', *args]
    # POSIX sh does not implement &>. Preserve descriptor order.
    safe_redirects = ['>/dev/null 2>&1' if item == '&>/dev/null' else item for item in redirects]
    return ' '.join([shlex.join([executable, *args]), *safe_redirects])


def _guard_probe_paths(command, stages, forbidden_root, *, cwd=None):
    if not forbidden_root:
        return

    def fold(path):
        return path.casefold() if sys.platform == 'darwin' else path

    root = fold(os.path.realpath(forbidden_root))
    roots = {fold(str(forbidden_root)).rstrip('/'), root.rstrip('/')}
    paths_in_command = tuple(fold(word) for argv in stages for word in argv)
    if any(re.search(re.escape(path) + r"""(?=$|[/\s'"<>),;:&#?])""", value)
           for path in roots if path for value in (fold(command), *paths_in_command)):
        raise ValueError('探针命中 Worktree 主仓路径')

    def in_root(path):
        path = fold(path)
        return path == root or path.startswith(root.rstrip('/') + '/')

    if cwd and in_root(os.path.realpath(cwd)):
        raise ValueError('探针工作目录位于 Worktree 主仓')
    for executable, *args in stages:
        directory = cwd
        if os.path.basename(executable) == 'git':
            # Git resolves repeated -C arguments relative to the preceding -C.
            while args and args[0] in {'-C', '--no-pager', '-P', '--no-optional-locks'}:
                if args[0] == '-C' and args[1]:
                    if directory or os.path.isabs(args[1]):
                        directory = os.path.realpath(os.path.join(directory or '', args[1]))
                        if in_root(directory):
                            raise ValueError('探针命中 Worktree 主仓路径')
                args = args[2:] if args[0] == '-C' else args[1:]
        for word in args:
            for path in (word, word.partition('=')[2]):
                if path and (os.path.isabs(path) or directory and not path.startswith('-')):
                    resolved = os.path.realpath(os.path.join(directory or '', path))
                    if in_root(resolved):
                        raise ValueError('探针命中 Worktree 主仓路径')


def validate_readonly_probe_command(command, *, forbidden_root='', cwd=None) -> tuple[bool, str]:
    try:
        _, stages = _probe_shell(command)
        _guard_probe_paths(command, stages, forbidden_root, cwd=cwd)
    except ValueError as exc:
        return False, str(exc)
    return True, ''


class _ProbeOutput:
    """Keep a bounded excerpt and compare the full whitespace-normalized output."""
    def __init__(self):
        self.decoder = codecs.getincrementaldecoder('utf-8')(errors='replace')
        self.excerpt = ''
        self.digest = hashlib.sha256()
        self.nonempty = False
        self.pending_space = False

    def add(self, chunk, *, final=False):
        value = self.decoder.decode(chunk, final=final)
        self.excerpt += value[:max(0, PROBE_OUTPUT_EXCERPT_LIMIT - len(self.excerpt))]
        if not value:
            return
        words = value.split()
        if words:
            if self.nonempty and (self.pending_space or value[0].isspace()):
                self.digest.update(b' ')
            self.digest.update(' '.join(words).encode())
            self.nonempty = True
        self.pending_space = value[-1].isspace()


def _signal_process_group(process, sig):
    try:
        os.killpg(process.pid, sig)
    except (ProcessLookupError, PermissionError):
        # macOS can report EPERM for a group containing only zombies.
        if process.poll() is None:
            try:
                os.kill(process.pid, sig)
            except (ProcessLookupError, PermissionError):
                pass


def _stop_process_group(process):
    _signal_process_group(process, signal.SIGTERM)
    try:
        process.wait(timeout=_TERMINATE_GRACE_SECS)
    except subprocess.TimeoutExpired:
        pass
    _signal_process_group(process, signal.SIGKILL)
    process.wait()


def _run_command(command, *, cwd, timeout, should_interrupt):
    env = dict(os.environ, PATH=_EXEC_PATH, GIT_OPTIONAL_LOCKS='0', GIT_NO_LAZY_FETCH='1',
               GIT_TERMINAL_PROMPT='0')
    env.pop('ENV', None)
    env.pop('BASH_ENV', None)
    outputs = {'stdout': _ProbeOutput(), 'stderr': _ProbeOutput()}
    deadline = time.monotonic() + timeout
    timed_out = False
    with subprocess.Popen(['/bin/sh', '-c', command], cwd=cwd or None, env=env, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True) as process:
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(process.stdout, selectors.EVENT_READ, outputs['stdout'])
                selector.register(process.stderr, selectors.EVENT_READ, outputs['stderr'])
                while selector.get_map() or process.poll() is None:
                    remaining = deadline - time.monotonic()
                    if should_interrupt() or remaining <= 0:
                        timed_out = remaining <= 0
                        break
                    for key, _ in selector.select(min(remaining, _INTERRUPT_POLL_SECS)):
                        chunk = os.read(key.fd, 65536)
                        if chunk:
                            key.data.add(chunk)
                        else:
                            selector.unregister(key.fileobj)
        finally:
            # Cancel descendants even if the shell already exited.
            _stop_process_group(process)
    for output in outputs.values():
        output.add(b'', final=True)
    stdout = outputs['stdout']
    return {
        'returncode': process.returncode, 'command_timed_out': timed_out,
        'stdout': stdout.excerpt, 'stderr': outputs['stderr'].excerpt,
        'fingerprint': stdout.digest.digest(), 'nonempty': stdout.nonempty,
    }


def run_probe_wait(command, *, cwd, interval=None, timeout=None, cmd_timeout=None, expect='exit0',
                   label='', baseline=None, forbidden_root='', stop_event=None, wakeup_event=None,
                   has_interrupt=None, on_tick=None, command_runner=None) -> dict:
    """Poll until a condition matches, the deadline expires, or the controller wakes."""
    limits = probe_limits(interval=interval, timeout=timeout, cmd_timeout=cmd_timeout)
    config = {'label': label, 'expect': expect, **limits, 'started_at': time.time()}
    started = time.monotonic()
    deadline = started + limits['timeout']
    sample = {'returncode': None, 'stdout': '', 'stderr': '', 'command_timed_out': False}
    first = latest = None
    baseline_key = (0, hashlib.sha256(' '.join(baseline.split()).encode()).digest()) if baseline is not None else None
    ticks = 0

    def snapshot():
        return dict(config, ticks=ticks, elapsed_secs=round(time.monotonic() - started, 3))

    def finish(status, **extra):
        return dict(snapshot(), **sample, status=status,
                    observed_change=first is not None and first != latest, **extra)

    def interruption():
        if stop_event is not None and stop_event.is_set():
            return 'stopped'
        if (has_interrupt is not None and has_interrupt()) or (wakeup_event is not None and wakeup_event.is_set()):
            return 'interrupted'
        return None

    try:
        shell, stages = _probe_shell(command)
        _guard_probe_paths(command, stages, forbidden_root, cwd=cwd)
    except ValueError as exc:
        return finish('rejected', reason=str(exc))
    if expect not in {'exit0', 'nonempty', 'change'}:
        return finish('rejected', reason='不支持的探针唤醒条件')
    runner = command_runner or _run_command
    while True:
        if status := interruption():
            return finish(status)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return finish('timeout')
        try:
            data = runner(command if command_runner else shell, cwd=cwd,
                          timeout=min(remaining, limits['cmd_timeout']), should_interrupt=interruption)
        except subprocess.TimeoutExpired:
            data = {'returncode': None, 'command_timed_out': True}
        except OSError as exc:
            return finish('rejected', reason=str(exc))
        if status := interruption():
            return finish(status)
        if not isinstance(data, dict):
            data = {'returncode': data.returncode, 'stdout': data.stdout, 'stderr': data.stderr}
        stdout, stderr = data.get('stdout') or '', data.get('stderr') or ''
        if isinstance(stdout, bytes):
            stdout = stdout.decode('utf-8', errors='replace')
        if isinstance(stderr, bytes):
            stderr = stderr.decode('utf-8', errors='replace')
        sample = {
            'returncode': data.get('returncode'), 'stdout': stdout[:PROBE_OUTPUT_EXCERPT_LIMIT],
            'stderr': stderr[:PROBE_OUTPUT_EXCERPT_LIMIT], 'command_timed_out': bool(data.get('command_timed_out')),
        }
        ticks += 1
        nonempty = data.get('nonempty', bool(stdout.strip()))
        if not sample['command_timed_out']:
            latest = (sample['returncode'], data.get('fingerprint') or
                      hashlib.sha256(' '.join(stdout.split()).encode()).digest())
            if first is None:
                first = latest
            if baseline_key is None:
                baseline_key = first
        if on_tick is not None:
            on_tick(snapshot())
        if status := interruption():
            return finish(status)
        if not sample['command_timed_out']:
            if expect == 'change' and latest != baseline_key:
                return finish('changed')
            if expect in {'exit0', 'nonempty'} and sample['returncode'] == 0 and (expect == 'exit0' or nonempty):
                return finish('matched')

        next_tick = min(deadline, time.monotonic() + limits['interval'])
        while (remaining := next_tick - time.monotonic()) > 0:
            if status := interruption():
                return finish(status)
            event = wakeup_event if wakeup_event is not None else stop_event
            if event is None:
                # A callback without an Event is polled with the same cancellation bound.
                event = _idle_event
            event.wait(min(remaining, _INTERRUPT_POLL_SECS))
