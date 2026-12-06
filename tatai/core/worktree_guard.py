"""Validate isolated tool paths and defer production deployment to the main checkout."""

import json
import os
import re
import shlex
import sys

WORKTREE_CONTEXT_MARKER = '<tower-worktree-context>'

_DIRECTORY_KEYS = {'cwd', 'workingdirectory', 'workdir'}
_PATH_KEYS = _DIRECTORY_KEYS | {
    'path', 'paths', 'absolutepath', 'absolutepaths', 'filepath', 'filepaths',
    'file', 'files', 'filename', 'targetfile', 'targetfiles', 'targetpath', 'directorypath', 'searchpath',
    'searchpaths', 'searchdirectory', 'targetdirectory', 'directory', 'directories',
    'dir', 'folder', 'folderpath', 'rootpath', 'sourcepath', 'destinationpath',
    'sourcefile', 'destinationfile', 'oldpath', 'newpath', 'frompath', 'topath',
}
_FILE_TOOLS = {
    'read', 'write', 'edit', 'multiedit', 'readfile', 'writefile', 'viewfile',
    'editfile', 'viewfileoutline', 'viewcodeitem', 'writetofile', 'replacefilecontent',
    'multireplacefilecontent', 'deletefile', 'movefile', 'grep', 'grepsearch', 'glob',
    'findbyname', 'findfiles', 'listdir', 'listdirectory', 'applypatch',
}
_SHELL_TOOLS = {
    'runcommand', 'bash', 'shell', 'exec', 'execcommand', 'executecommand',
    'shellcommand', 'terminal', 'terminalcommand', 'runterminalcommand', 'runshellcommand', 'functionsexeccommand',
}
_TERMINAL_INPUT_TOOLS = {'sendcommandinput', 'writestdin'}
_COMMAND_KEYS = {'commandline', 'command', 'cmd'}
_SHELL_TOKEN = re.compile(
    r"""(?P<word>(?:'[^']*'|"(?:\\.|[^"\\])*"|\\[^\n]|[^\s'"\\;&|<>(){}])+)"""
    r"""|(?P<separator>&&|\|\||[;|\n])|(?P<redirect>[<>]&[0-9]+|>{1,2}|<)(?![<>])"""
    r"""|(?P<space>[ \t\r]+)|(?P<unsupported>.)""",
    re.VERBOSE | re.DOTALL,
)
_DEPLOY_TOKEN = re.compile(
    r'(?P<redirection>[0-9]*(?:<<<|<<-?|>>?|<)(?:&[0-9]+)?)|' + _SHELL_TOKEN.pattern,
    _SHELL_TOKEN.flags,
)
_SHELL_WORD_BOUNDARY = frozenset(' \t\r\n;&|<>(){}')
_BACKTICK_TOKEN = re.compile(r'\\.|(?P<end>\x60)', re.DOTALL)
_EMBEDDED_PATH = re.compile(
    r"""(?P<quote>['"])(?P<quoted>/(?:[^\r\n])*?)(?P=quote)"""
    r"""|(?:^|[\s=:,('"])(?P<bare>/[^\s,'");|&<>\]}]+)"""
)
_SHELL_CONTROL = {
    '!', '.', 'source', 'eval', 'pushd', 'popd', 'if', 'then', 'elif', 'else',
    'fi', 'for', 'while', 'until', 'do', 'done', 'case', 'esac', 'function',
    'export', 'alias', 'unalias', 'unset', 'set', 'setopt', 'unsetopt', 'trap', 'chdir',
    'declare', 'typeset', 'local', 'readonly', 'read', 'hash', 'enable', 'time',
}
_SHELLS = {'sh', 'bash', 'zsh', 'dash', 'ksh'}
_DEPLOY_MAKE_TARGETS = {'macos-install', 'install-app', 'deploy', 'publish', 'release'}
_DEPLOY_SCRIPT = re.compile(r'.*(?:deploy|publish|release).*\.sh$')
_PRODUCTION_REMOTE = re.compile(r'(?:[^/@:]+@)?(?:47\.113\.223\.247|(?:[\w-]+\.)*jofun\.net)\.?[:/]', re.I)
_TOWER_LAUNCHD = re.compile(r'(?:^|/)(?:net\.jofun\.tower(?:\.[\w-]+)*|tower)(?:$|/)', re.I)
_TOWER_APP = '/applications/tower.app'
_MAKE_OPTIONS_WITH_VALUE = {
    '-C', '-f', '-I', '-o', '-W', '-E', '--directory', '--file', '--makefile',
    '--include-dir', '--old-file', '--assume-old', '--what-if', '--new-file', '--assume-new',
    '--eval',
}
_TRANSFER_SHORT_OPTIONS_WITH_VALUE = {
    'rsync': 'BefMT', 'scp': 'cDFiJloPSX', 'cp': 'S', 'mv': 'S', 'ditto': 'U',
}
_TRANSFER_LONG_OPTIONS_WITH_VALUE = {
    'rsync': {
        '--address', '--backup-dir', '--block-size', '--bwlimit', '--checksum-choice', '--checksum-seed',
        '--chmod', '--compare-dest', '--compress-choice', '--compress-level', '--contimeout', '--copy-as',
        '--copy-dest', '--debug', '--exclude', '--exclude-from', '--files-from', '--filter', '--groupmap',
        '--iconv', '--include', '--include-from', '--info', '--link-dest', '--log-file', '--log-file-format',
        '--max-alloc', '--max-delete', '--max-size', '--min-size', '--modify-window', '--only-write-batch',
        '--out-format', '--partial-dir', '--password-file', '--port', '--protocol', '--read-batch',
        '--remote-option', '--rsh', '--rsync-path', '--skip-compress', '--sockopts', '--stop-after',
        '--stop-at', '--suffix', '--temp-dir', '--timeout', '--usermap', '--write-batch',
    },
    'cp': {'--suffix'},
    'mv': {'--suffix'},
    'ditto': {'--arch', '--bom', '--lang', '--outBom', '--zlibCompressionLevel',
              '--keepBinariesList', '--keepBinariesPattern'},
}
_SHELL_ASSIGNMENT = re.compile(r'^([A-Za-z_][A-Za-z0-9_]*)=')
_UNSAFE_SHELL_ENVIRONMENT = {
    'CDPATH', 'PWD', 'OLDPWD', 'PATH', 'HOME', 'ENV', 'BASH_ENV', 'ZDOTDIR',
    'GIT_DIR', 'GIT_WORK_TREE', 'GIT_COMMON_DIR', 'GIT_INDEX_FILE', 'GIT_NAMESPACE',
    'GIT_OBJECT_DIRECTORY', 'GIT_ALTERNATE_OBJECT_DIRECTORIES',
    'SHELLOPTS', 'BASHOPTS', 'IFS',
}


def build_worktree_prompt_context(worktree_path, repo_root, branch_name=''):
    branch = f'（分支 {branch_name}）' if branch_name else ''
    return (
        f'{WORKTREE_CONTEXT_MARKER}\n'
        f'本会话在 Tower Git Worktree 隔离目录 {worktree_path}{branch} 中执行。\n'
        f'禁止直接读取、写入、检索或修改主仓目录 {repo_root}。\n'
        f'所有文件读写、编辑和检索均须使用 {worktree_path} 内的绝对路径。'
        f'执行终端命令时，将工作目录设为 {worktree_path}，或先切换到该目录。\n'
        '严禁在隔离区内直接覆盖安装本机应用或同步发布线上生产环境。'
        '如需部署，请先完成开发、单测与提交收口，待系统合回主干后再基于主干目录执行部署。\n'
        '</tower-worktree-context>'
    )


def inject_worktree_prompt_context(prompt, *, worktree_path, repo_root, branch_name=''):
    before_close, close, _ = prompt.partition('</tower-worktree-context>')
    if close and WORKTREE_CONTEXT_MARKER in before_close:
        return prompt
    context = build_worktree_prompt_context(worktree_path, repo_root, branch_name)
    return f'{context}\n\n{prompt}' if prompt else context


def _decision(category, reason='', mapped_path=''):
    return {'allow': not reason, 'reason': reason, 'mapped_path': mapped_path, 'category': category}


def _normalize_key(key):
    return re.sub(r'[^a-z0-9]', '', str(key).lower())


def _decode(value):
    # Some desktop versions encode each structured argument as a JSON string.
    if isinstance(value, str) and value.lstrip().startswith(('{', '[', '"')):
        try:
            return json.loads(value)
        except ValueError:
            pass
    return value


def _arguments(value, keys, matching=False):
    value = _decode(value)
    if isinstance(value, dict):
        for key, item in value.items():
            yield from _arguments(item, keys, _normalize_key(key) in keys)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _arguments(item, keys, matching)
    elif matching and isinstance(value, str) and value.strip():
        yield value


def _relative_to(path, root):
    """Get the suffix under a canonical root, including alternate case on macOS."""
    if os.path.commonpath((path, root)) == root:
        return os.path.relpath(path, root)
    if sys.platform == 'darwin':
        # Compare existing ancestors by inode so new files and case-sensitive volumes
        # are handled correctly too. realpath alone preserves the caller's letter case.
        suffix = []
        while path != os.path.dirname(path):
            try:
                if os.path.samefile(path, root):
                    return os.path.join(*reversed(suffix)) if suffix else '.'
            except OSError:
                pass
            path, part = os.path.split(path)
            suffix.append(part)
    return None


def _mapped_path(worktree, relative):
    candidate = os.path.realpath(os.path.join(worktree, relative))
    return candidate if _relative_to(candidate, worktree) is not None else worktree


def _absolute_path_violation(path, repo, worktree):
    resolved = os.path.realpath(path)
    if _relative_to(resolved, worktree) is not None:
        return ''
    relative = _relative_to(resolved, repo)
    if relative is not None:
        return _mapped_path(worktree, relative)
    # A spelling under the worktree may escape through a symbolic link or '..'.
    if _relative_to(path, worktree) is not None or path.startswith(worktree + os.sep):
        return worktree
    relative = _relative_to(path, repo)
    if relative is not None:
        return _mapped_path(worktree, relative)
    return ''


def _evaluate_file(tool, tool_input, repo, worktree):
    paths = list(_arguments(tool_input, _PATH_KEYS))
    if not paths and tool in _FILE_TOOLS:
        return _decision('file', f'请显式指定隔离目录内的绝对路径：{worktree}', worktree)
    for path in paths:
        if not os.path.isabs(path):
            mapped = _mapped_path(worktree, path)
            return _decision('file', f'相对路径可能由桌面端在主仓解析，请改用绝对路径：{mapped}', mapped)
        mapped = _absolute_path_violation(path, repo, worktree)
        if mapped:
            return _decision('file', f'该路径不在允许的工作区内，请改用 Worktree 路径：{mapped}', mapped)
    return _decision('file' if paths else 'other')


def _shell_segments(command):
    """Split a simple shell command list, preserving quoted operators as words."""
    words, redirects = [], False
    for token in _SHELL_TOKEN.finditer(command):
        raw = token.group()
        if token.lastgroup == 'space':
            continue
        if token.lastgroup == 'separator':
            if words:
                yield words, redirects, raw
                words, redirects = [], False
            elif raw != '\n':
                raise ValueError('empty shell segment')
            continue
        if token.lastgroup == 'redirect':
            redirects = True
            continue
        if token.lastgroup != 'word' or raw.startswith('#') or '\x60' in raw or '$(' in raw:
            raise ValueError('unsupported shell syntax')
        words.extend(shlex.split(raw))
    if words:
        yield words, redirects, ''


def _resolve_directory(value, cwd, worktree):
    if not value or value.startswith('-') or any(char in value for char in '$\x60*?['):
        return ''
    if not os.path.isabs(value) and (not cwd or value.startswith('~')):
        return ''
    candidate = os.path.realpath(os.path.join(cwd, value))
    return candidate if _relative_to(candidate, worktree) is not None else ''


def _environment_probe(program, args):
    if program == 'uname':
        return all(re.fullmatch(r'-[amnrspv]+', arg) for arg in args)
    if program == 'which':
        return bool(args) and all(re.fullmatch(r'[a-zA-Z0-9_.+-]+', arg) for arg in args)
    return args == ['--version'] and bool(re.fullmatch(
        r'(?:git|node|npm|make|pytest|python(?:3(?:\.\d+)?)?)', program,
    ))


def _command_path_violation(words, cwd, repo, worktree):
    for word in words:
        if re.match(r'^-[A-Za-z].', word):
            value = word[2:].removeprefix('=')
        else:
            key, separator, operand = word.partition('=')
            value = operand if separator and '/' not in key else word
        expanded = os.path.expanduser(value)
        if os.path.isabs(expanded):
            mapped = _absolute_path_violation(expanded, repo, worktree)
            if mapped:
                return mapped
            if ':/' not in value:
                continue
        elif cwd and value and not value.startswith('-'):
            resolved = os.path.realpath(os.path.join(cwd, value))
            if _relative_to(resolved, worktree) is None:
                relative = _relative_to(resolved, repo)
                return _mapped_path(worktree, relative) if relative is not None else worktree
        # Also catch explicit path operands embedded in one shell word, e.g. a
        # Python -c string, rsync operand or option containing multiple paths.
        for match in _EMBEDDED_PATH.finditer(word):
            mapped = _absolute_path_violation(match['quoted'] or match['bare'], repo, worktree)
            if mapped:
                return mapped
    return ''


def _shell_invocation(words):
    """Extract the command after shell assignments and transparent builtins."""
    offset = 0
    while offset < len(words) and (assignment := _SHELL_ASSIGNMENT.match(words[offset])):
        name = assignment[1]
        if name in _UNSAFE_SHELL_ENVIRONMENT or name.startswith(('GIT_CONFIG', 'LD_', 'DYLD_')):
            return None
        offset += 1
    invocation = words[offset:]
    while invocation and invocation[0] in {'command', 'builtin'}:
        invocation = invocation[1:]
        if invocation[:1] == ['--']:
            invocation = invocation[1:]
    if not invocation or invocation[0].startswith('-') or _SHELL_ASSIGNMENT.match(invocation[0]):
        return None
    return invocation


def _shell_payload(args):
    """Return the command text or the script file and its arguments."""
    index = 0
    command = stdin = False
    while index < len(args):
        option = args[index]
        index += 1
        if option == '--':
            break
        if option.startswith('--'):
            if option in {'--init-file', '--rcfile', '--emulate'}:
                index += 1
            continue
        if len(option) < 2 or option[0] not in '-+':
            index -= 1
            break
        flags = option[1:]
        if option[0] == '-':
            command |= 'c' in flags
            stdin |= 's' in flags
        if 'o' in flags and index < len(args) and not args[index].startswith(('-', '+')):
            index += 1
    operands = args[index:]
    if command:
        return operands[0] if operands else '', []
    return '', [] if stdin else operands


def _shell_script(args):
    return _shell_payload(args)[0]


def _command_anchored(segments, cwd, repo, worktree, *, depth=0):
    if not segments or depth > 8:
        return False, ''
    initial_cwd = cwd
    # Corrections for explicit main-repo paths take precedence over missing anchors.
    for words, _, _ in segments:
        mapped = _command_path_violation(words, '', repo, worktree)
        if mapped:
            return False, mapped
    previous = ''
    for words, redirects, following in segments:
        invocation = _shell_invocation(words)
        if invocation is None:
            return False, ''
        program, *args = invocation
        executable = os.path.basename(program)
        if program in _SHELL_CONTROL or executable in {'env', 'exec'}:
            return False, ''
        if cwd and (mapped := _command_path_violation(words, cwd, repo, worktree)):
            return False, mapped
        is_cd = program == 'cd'
        git_cwd = ''
        git_options = args
        while executable == 'git' and git_options and git_options[0].startswith('-C'):
            option, *git_options = git_options
            value = option[2:]
            if not value and git_options:
                value, *git_options = git_options
            git_cwd = _resolve_directory(value, git_cwd or cwd, worktree)
            if not git_cwd:
                return False, ''
        if git_cwd and git_cwd != cwd and (mapped := _command_path_violation(words, git_cwd, repo, worktree)):
            return False, mapped
        if is_cd:
            value = args[0] if len(args) == 1 else ''
            # Only absolute and dot-relative destinations bypass an inherited CDPATH.
            explicit = os.path.isabs(value) or value in {'.', '..'} or value.startswith(('./', '../'))
            destination = _resolve_directory(value, cwd, worktree) if explicit else ''
            if not destination or redirects:
                return False, ''
            # Only the successful side of && can rely on a newly executed cd.
            if following == '&&' and previous != '|':
                cwd = destination
            elif following in {';', '\n', '||'} and destination != cwd:
                cwd = ''
        elif not cwd and not (git_cwd and not redirects):
            if redirects or not _environment_probe(program, args):
                return False, ''
        if executable in _SHELLS:
            nested = list(_shell_segments(_shell_script(args)))
            anchored, mapped = _command_anchored(nested, cwd, repo, worktree, depth=depth + 1)
            if not anchored:
                return False, mapped
        if following in {';', '\n', '||'} and cwd != initial_cwd:
            cwd = ''
        previous = following
    return True, ''


def _evaluate_command(tool_input, repo, worktree):
    commands = list(_arguments(tool_input, _COMMAND_KEYS))
    if len(commands) != 1:
        return _decision('command', f'请提供一条可校验的终端命令，并将工作目录设为 {worktree}', worktree)
    command = commands[0]
    directories = list(_arguments(tool_input, _DIRECTORY_KEYS))
    cwd = _resolve_directory(directories[0], '', worktree) if len(directories) == 1 else ''
    try:
        segments = list(_shell_segments(command))
        anchored, mapped = _command_anchored(segments, cwd, repo, worktree)
    except ValueError:
        anchored, mapped = False, ''
        segments = []
    if segments and anchored:
        return _decision('command')
    if mapped:
        return _decision('command', f'命令引用了隔离区外的工作路径，请改用 Worktree 路径：{mapped}', mapped)
    quoted = '"' + re.sub(r'([\\$"\x60])', r'\\\1', worktree) + '"'
    retry = f'cd {quoted} && {command}'
    return _decision('command', f'请将命令拆为可校验的步骤，在隔离目录内执行。可用以下写法重试：\n{retry}', worktree)


def _command_substitution_end(command, start, *, backtick, depth):
    if backtick:
        return next((token.start() for token in _BACKTICK_TOKEN.finditer(command, start)
                     if token.lastgroup == 'end'), None)
    parens = 1
    cursor = start
    while cursor < len(command):
        token = _DEPLOY_TOKEN.match(command, cursor)
        cursor = token.end()
        if token.group() == '(':
            parens += 1
        elif token.group() == ')':
            parens -= 1
            if not parens:
                return token.start()
        elif token.lastgroup == 'word':
            if token.group().startswith('#'):
                cursor = command.find('\n', token.start())
                if cursor == -1:
                    break
            else:
                cursor, _, _ = _deploy_word(command, token.start(), depth=depth)
    return None


def _deploy_word(command, start, *, depth=0):
    """Preserve shell quoting while extracting executable substitutions in a word."""
    quote = ''
    cursor = chunk_start = start
    literal, expansions = [], []
    while cursor < len(command):
        char = command[cursor]
        if not quote and char in _SHELL_WORD_BOUNDARY:
            break
        if char == '\\' and quote != "'":
            # shlex leaves these escapes intact inside double quotes. The outer
            # shell drops them before passing the word to a nested shell.
            if quote == '"' and command[cursor + 1:cursor + 2] in {'$', '\x60'}:
                literal.append(command[chunk_start:cursor])
                chunk_start = cursor + 1
            cursor += min(2, len(command) - cursor)
            continue
        if char in {'"', "'"} and (not quote or char == quote):
            quote = '' if quote else char
        elif quote != "'" and depth < 16 and (char == '\x60' or command.startswith('$(', cursor)):
            backtick = char == '\x60'
            body_start = cursor + (1 if backtick else 2)
            end = _command_substitution_end(command, body_start, backtick=backtick, depth=depth + 1)
            if end is not None:
                body = command[body_start:end]
                if backtick:
                    body = re.sub(r'\\([$\x60\\])', r'\1', body)
                expansions.append(body)
                literal.extend((command[chunk_start:cursor], '__shell_expansion__'))
                cursor = chunk_start = end + 1
                continue
        cursor += 1
    literal.append(command[chunk_start:cursor])
    return cursor, ''.join(literal), expansions


def _deploy_segments(command):
    """Extract literal command segments, including commands inside shell groups."""
    words, raw_words, writes, heredocs, expansions = [], [], [], [], []
    redirection = ''
    command = command.replace('\\\n', '')
    cursor = 0
    while cursor < len(command):
        token = _DEPLOY_TOKEN.match(command, cursor)
        cursor = token.end()
        raw = token.group()
        if raw == '\n':
            for delimiter, strip_tabs in heredocs:
                prefix = r'\t*' if strip_tabs else ''
                ending = re.compile(r'^' + prefix + re.escape(delimiter) + r'\r?$', re.MULTILINE)
                match = ending.search(command, cursor)
                cursor = match.end() if match else len(command)
            heredocs = []
        if token.lastgroup == 'space':
            continue
        if token.lastgroup == 'word' and raw.startswith('#'):
            newline = command.find('\n', token.start())
            cursor = len(command) if newline == -1 else newline
            continue
        if token.lastgroup == 'separator' or raw in {'(', ')', '{', '}', '&'}:
            if words or writes or expansions or raw in {'(', ')'}:
                yield words, writes, expansions, ' '.join(raw_words), raw
                words, raw_words, writes, expansions = [], [], [], []
            redirection = ''
        elif token.lastgroup == 'redirection':
            redirection = raw.lstrip('0123456789') if '&' not in raw else ''
            raw_words.append(raw)
        elif token.lastgroup == 'word':
            cursor, literal, nested = _deploy_word(command, token.start())
            raw = command[token.start():cursor]
            if redirection in {'<<', '<<-'}:
                literal = raw  # A heredoc delimiter is quoted but never expanded.
            else:
                expansions.extend(nested)
            try:
                parts = shlex.split(literal, comments=False)
            except ValueError:
                parts = []
            if redirection:
                if redirection.startswith('>'):
                    writes.extend(parts)
                elif redirection in {'<<', '<<-'}:
                    heredocs.extend((part, redirection == '<<-') for part in parts)
                redirection = ''
            else:
                words.extend(parts)
            raw_words.append(raw)
    if words or writes or expansions:
        yield words, writes, expansions, ' '.join(raw_words), ''


def _shell_program(words):
    """Strip common wrappers while retaining the command's own arguments."""
    index = 0
    while index < len(words):
        word = words[index]
        if (_SHELL_ASSIGNMENT.match(word) or word in {'!', 'if', 'then', 'elif', 'else',
                                                     'do', 'time', '--'}):
            index += 1
            continue
        if os.path.basename(word) not in {'command', 'builtin', 'exec', 'env', 'sudo', 'nohup'}:
            return os.path.basename(word), words[index + 1:]
        index += 1
        while index < len(words) and words[index].startswith('-'):
            if words[index] in {'-v', '-V'} and word == 'command':
                return '', []  # command lookup only
            index += 2 if words[index] in {'-u', '-g', '-C', '--user', '--group', '--chdir', '--unset'} else 1
    return '', []


def _deployment_script(script, args, cwd):
    name = os.path.basename(script)
    if name == 'build-release-dmg.sh':
        for index, arg in enumerate(args):
            option, equals, output = arg.partition('=')
            if option != '--output-dir':
                continue
            if not equals and index + 1 < len(args):
                output = args[index + 1]
            if output and (_tower_app_path(output, cwd) or _applications_directory(output, cwd)):
                return True
        return False
    return name == 'install-app.sh' or bool(_DEPLOY_SCRIPT.fullmatch(name))


def _make_deployment(args):
    for index, arg in enumerate(args):
        if arg in _DEPLOY_MAKE_TARGETS:
            previous = args[index - 1] if index else ''
            if previous not in _MAKE_OPTIONS_WITH_VALUE:
                return True
    return False


def _tower_app_path(path, cwd):
    normalized = os.path.normpath(os.path.join(cwd, path)).lower()
    return normalized == _TOWER_APP or normalized.startswith(_TOWER_APP + '/')


def _applications_directory(path, cwd):
    return os.path.normpath(os.path.join(cwd, path)).lower() == '/applications'


def _production_destination(value):
    remote = value.removeprefix('scp://').removeprefix('rsync://')
    if _PRODUCTION_REMOTE.match(remote):
        return True
    path = os.path.normpath(remote.split(':', 1)[-1].lstrip(':'))
    return path == '/srv/tower' or path.startswith('/srv/tower/')


def _transfer_operands(program, args):
    """Skip flags and their values while retaining source and destination operands."""
    operands = []
    options = True
    short_values = _TRANSFER_SHORT_OPTIONS_WITH_VALUE.get(program, '')
    long_values = _TRANSFER_LONG_OPTIONS_WITH_VALUE.get(program, ())
    arguments = iter(args)
    for arg in arguments:
        if not options or not arg.startswith('-') or arg == '-':
            operands.append(arg)
        elif arg == '--':
            options = False
        elif arg.startswith('--'):
            if arg in long_values:
                next(arguments, None)
        else:
            for index, flag in enumerate(arg[1:], start=1):
                if flag in short_values:
                    if index == len(arg) - 1:
                        next(arguments, None)
                    break
    return operands


def _is_deployment(program, args, cwd):
    if _deployment_script(program, args, cwd):
        return True
    if program in _SHELLS or program in {'.', 'source'}:
        if program in _SHELLS:
            _, operands = _shell_payload(args)
        else:
            operands = args[1:] if args[:1] == ['--'] else args
        return bool(operands and _deployment_script(operands[0], operands[1:], cwd))
    if program in {'make', 'gmake'}:
        return _make_deployment(args)
    if program == 'launchctl':
        return bool(args and args[0] in {'kickstart', 'stop', 'start', 'bootout', 'bootstrap',
                                        'unload', 'load', 'remove', 'kill', 'disable'}
                    and any(_TOWER_LAUNCHD.search(arg) for arg in args[1:]))
    if not args or program not in {'rm', 'cp', 'mv', 'ditto', 'rsync', 'scp'}:
        return False
    if program == 'rm':
        return any(_tower_app_path(arg, cwd) for arg in args)
    operands = _transfer_operands(program, args)
    if not operands:
        return False
    *sources, destination = operands
    if program in {'rsync', 'scp'} and _production_destination(destination):
        return True
    if _tower_app_path(destination, cwd):
        return True
    if program == 'mv' and any(_tower_app_path(arg, cwd) for arg in sources):
        return True
    return (_applications_directory(destination, cwd)
            and any(os.path.basename(arg.rstrip('/')).lower() == 'tower.app' for arg in sources))


def _blocked_deployment(command, cwd, *, depth=0):
    if depth > 8:
        return ''
    subshells = []
    for words, writes, expansions, original, following in _deploy_segments(command):
        program, args = _shell_program(words)
        if _is_deployment(program, args, cwd) or any(_tower_app_path(path, cwd) for path in writes):
            return original
        if program in _SHELLS and (script := _shell_script(args)):
            expansions.append(script)
        for expansion in expansions:
            if blocked := _blocked_deployment(expansion, cwd, depth=depth + 1):
                return blocked
        if program == 'cd' and len(args) == 1 and not args[0].startswith(('-', '~')):
            if following not in {'|', '&', '||'}:
                cwd = os.path.normpath(os.path.join(cwd, args[0]))
        if following == '(':
            subshells.append(cwd)
        elif following == ')' and subshells:
            cwd = subshells.pop()
    return ''


def evaluate_worktree_deploy_command(tool_name, tool_input, *, repo_root, worktree_path,
                                     branch_name='', target_branch='') -> dict:
    """Check production actions for a tool call bound to a managed Worktree."""
    result = {'allow': True, 'reason': '', 'blocked_command': '', 'category': 'deploy'}
    if (_normalize_key(tool_name) not in _SHELL_TOOLS or not repo_root or not worktree_path
            or os.path.realpath(repo_root) == os.path.realpath(worktree_path)):
        return result
    decoded = _decode(tool_input)
    commands = [decoded] if isinstance(decoded, str) else _arguments(decoded, _COMMAND_KEYS)
    directories = list(_arguments(decoded, _DIRECTORY_KEYS))
    cwd = os.path.join(worktree_path, directories[0]) if len(directories) == 1 else worktree_path
    for command in commands:
        if blocked := _blocked_deployment(command, cwd):
            return {
                'allow': False, 'blocked_command': blocked, 'category': 'deploy',
                'reason': '当前处于 Git Worktree 隔离副本，禁止直接从隔离区覆盖安装或部署上线（避免冲掉主干并行改动）。'
                          '请先完成隔离区修改、测试与提交并收口，系统将自动合回主干分支 '
                          f'`{target_branch or "原分支"}`，再基于合并后的主干目录 `{repo_root}` 执行部署。',
            }
    return result


def evaluate_antigravity_tool_call(tool_name, tool_input, *, repo_root, worktree_path,
                                   branch_name='', target_branch=''):
    tool = _normalize_key(tool_name)
    category = 'command' if tool in (_SHELL_TOOLS | _TERMINAL_INPUT_TOOLS) else 'file'
    try:
        if not os.path.isabs(repo_root) or not os.path.isabs(worktree_path):
            raise ValueError('expected absolute paths')
        repo, worktree = (os.path.realpath(path) for path in (repo_root, worktree_path))
        if _relative_to(repo, worktree) is not None:
            raise ValueError('invalid isolation roots')
        if tool in _TERMINAL_INPUT_TOOLS:
            return _decision('command', f'无法核验已有终端的当前目录，请在 {worktree} 中发起新命令。', worktree)
        if category == 'command':
            verdict = _evaluate_command(tool_input, repo, worktree)
            if verdict['allow']:
                deploy = evaluate_worktree_deploy_command(
                    tool_name, tool_input, repo_root=repo, worktree_path=worktree,
                    branch_name=branch_name, target_branch=target_branch,
                )
                if not deploy['allow']:
                    return deploy
            return verdict
        return _evaluate_file(tool, tool_input, repo, worktree)
    except (OSError, TypeError, ValueError):
        return _decision(category, '无法确认本次调用的 Worktree 隔离路径。')
