"""Validate the paths exposed by Antigravity desktop tool calls."""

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
    'shellcommand', 'terminal', 'terminalcommand', 'runterminalcommand', 'runshellcommand',
}
_TERMINAL_INPUT_TOOLS = {'sendcommandinput', 'writestdin'}
_COMMAND_KEYS = {'commandline', 'command', 'cmd'}
_SHELL_TOKEN = re.compile(
    r"""(?P<word>(?:'[^']*'|"(?:\\.|[^"\\])*"|\\[^\n]|[^\s'"\\;&|<>(){}])+)"""
    r"""|(?P<separator>&&|\|\||[;|\n])|(?P<redirect>[<>]&[0-9]+|>{1,2}|<)(?![<>])"""
    r"""|(?P<space>[ \t\r]+)|(?P<unsupported>.)""",
    re.VERBOSE | re.DOTALL,
)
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


def _shell_script(args):
    for option, script in zip(args, args[1:]):
        if not re.fullmatch(r'-[ceflnuvxC]+', option):
            break
        if 'c' in option:
            return script
    return ''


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


def evaluate_antigravity_tool_call(tool_name, tool_input, *, repo_root, worktree_path):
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
            return _evaluate_command(tool_input, repo, worktree)
        return _evaluate_file(tool, tool_input, repo, worktree)
    except (OSError, TypeError, ValueError):
        return _decision(category, '无法确认本次调用的 Worktree 隔离路径。')
