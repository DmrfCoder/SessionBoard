"""Non-interactive streaming CLI runner for Claude (`claude -p`) and Antigravity (`agy -p`).

Runs both board-created sessions ("+ 新建") and board follow-ups on existing
Desktop App / CLI sessions without detached `screen` sessions.

For Claude, supports both the legacy Turbo argv path (for backwards compatibility)
and the streaming stdio control protocol (`--input-format stream-json` +
`--permission-prompt-tool stdio`, decisions.md D7 / approvals.md 11.1), handling
`can_use_tool` approvals, `AskUserQuestion` question cards, `control_cancel_request`,
and clean `interrupt` control requests.
"""
import copy
import json
import os
from pathlib import Path
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid

_REPO_ROOT = str(Path(__file__).resolve().parents[1])
if _REPO_ROOT not in sys.path:
    sys.path.insert(1, _REPO_ROOT)

import antigravity_launch
import antigravity_statusline
import claude_followups
import claude_launch
import claude_statusline
from observed_sessions import clean_model_name

from tatai.core.approvals import model as amodel, policy as apolicy, rules as arules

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

CLAUDE_TIER_PERMISSION_MODES = {
    apolicy.ASK: 'default',
    apolicy.AUTO_EDIT: 'acceptEdits',
    apolicy.TURBO: 'bypassPermissions',
}
CLAUDE_READ_ONLY_TOOLS = frozenset({'Bash', 'Edit', 'Write', 'MultiEdit', 'NotebookEdit'})
CLAUDE_FILE_MUTATING_TOOLS = frozenset({'Edit', 'Write', 'MultiEdit', 'NotebookEdit'})
# Non-mutating tools a read-only team reviewer/researcher may still use (reading, searching, loading skills).
CLAUDE_READ_ONLY_SHELL_ALLOWED_TOOLS = frozenset({
    'Read', 'Grep', 'Glob', 'LS', 'WebFetch', 'WebSearch', 'TodoWrite', 'Skill', 'ToolSearch',
})
READ_ONLY_SHELL_DENIED = '当前为只读角色：禁止修改文件；Bash 仅放行只读查询命令（git diff/status/log/show、ls、cat、rg、grep、find 等）与测试命令，请改用只读方式核对。'
COORDINATOR_DELEGATE_ONLY_DENIED = '架构总控角色严禁亲自修改源码、提交代码或执行写入/远程运维命令；请使用 <tower-delegate> 将编码、设计与取证任务派发给下级执行角色（如 @2-1 / @1-2 / @designer / @ops）。'

_RO_PLAIN_COMMANDS = frozenset({
    'ls', 'cat', 'head', 'tail', 'wc', 'grep', 'egrep', 'fgrep', 'rg', 'pwd', 'echo', 'printf', 'stat', 'file',
    'du', 'df', 'tree', 'which', 'type', 'uniq', 'cut', 'tr', 'nl', 'diff', 'cmp', 'jq', 'basename', 'dirname',
    'realpath', 'readlink', 'date', 'true', 'false', 'test', '[', 'column', 'shasum', 'md5', 'sha256sum',
    'strings', 'xxd', 'od', 'cd',
})
_RO_FIND_BANNED = frozenset({'-delete', '-exec', '-execdir', '-ok', '-okdir', '-fprint', '-fprint0', '-fprintf', '-fls'})
_RO_GIT_SUBCOMMANDS = frozenset({
    'status', 'diff', 'log', 'show', 'blame', 'grep', 'ls-files', 'ls-tree', 'rev-parse', 'describe', 'shortlog',
    'cat-file', 'merge-base', 'rev-list', 'whatchanged', 'name-rev', 'count-objects', 'branch', 'tag', 'stash',
    'worktree', 'remote', 'config', 'reflog',
})
_RO_GIT_BANNED_ARGS = ('--output', '--ext-diff', '--exec', '--upload-pack')
_RO_ALLOWED_REDIRECTS = ('2>&1', '1>&2', '>/dev/null', '2>/dev/null', '&>/dev/null', '1>/dev/null')
_RO_SED_RANGE = re.compile(r'^(?:\d+|\$)(?:,(?:\d+|\$))?p$')
_RO_TEST_TARGET = re.compile(r'^(?:test|check|lint|typecheck|verify)[\w:.-]*$')


def _read_only_git(args):
    while args and args[0] in ('-C', '--no-pager', '-P', '--no-optional-locks'):
        args = args[2:] if args[0] == '-C' else args[1:]
    if not args or args[0] not in _RO_GIT_SUBCOMMANDS:
        return False
    sub, rest = args[0], args[1:]
    if any(a.startswith(_RO_GIT_BANNED_ARGS) for a in rest):
        return False
    flags_only = all(a.startswith('-') for a in rest)
    if sub == 'branch':
        mutating = {'-d', '-D', '--delete', '-m', '-M', '--move', '-c', '-C', '--copy', '-f', '--force', '-u',
                    '--unset-upstream', '--edit-description'}
        return flags_only and not any(a in mutating or a.startswith('--set-upstream') for a in rest)
    if sub == 'tag':
        return not rest or rest[0] in ('-l', '--list')
    if sub in ('stash', 'worktree'):
        return bool(rest) and (rest[0] == 'list' or (sub == 'stash' and rest[0] == 'show'))
    if sub == 'remote':
        return not rest or rest in (['-v'], ['--verbose'])
    if sub == 'config':
        return bool(rest) and rest[0] in ('--get', '--get-all', '--get-regexp', '--list', '-l')
    if sub == 'reflog':
        return not rest or rest[0] == 'show' or rest[0].startswith('-')
    return True


def _read_only_test_command(argv):
    head = argv[0]
    rest = argv[1:]
    if head == 'make':
        targets = [a for a in rest if not a.startswith('-') and '=' not in a]
        return bool(targets) and all(_RO_TEST_TARGET.match(t) for t in targets)
    if head in ('pytest', 'vitest', 'jest'):
        return True
    if head in ('python', 'python3') and len(rest) >= 2 and rest[0] == '-m':
        return rest[1] in ('pytest', 'unittest')
    if head in ('npm', 'pnpm', 'yarn') and rest:
        if rest[0] == 'test':
            return True
        return rest[0] == 'run' and len(rest) >= 2 and bool(_RO_TEST_TARGET.match(rest[1]))
    if head == 'npx' and rest:
        return rest[0] in ('vitest', 'jest') or (rest[0] == 'tsc' and '--noEmit' in rest)
    if head == 'node':
        return bool(rest) and rest[0] == '--test'
    if head in ('go', 'cargo', 'swift'):
        return bool(rest) and rest[0] == 'test'
    if head in ('./gradlew', 'gradle'):
        tasks = [a for a in rest if not a.startswith('-')]
        return bool(tasks) and all(_RO_TEST_TARGET.match(t.rsplit(':', 1)[-1]) for t in tasks)
    return False


_READONLY_SCHEDULE_OPTIONS = {
    'list': {'--session-id', '--status', '--job-kind', '--root-run-id'},
    'get': {'--limit'},
    'runs': {'--limit'},
    'preview': {'--at', '--in', '--cron', '--every', '--timezone', '--count', '--json'},
}
_SCHEDULE_PYTHON = re.compile(r'(?:/(?:bin|usr/bin|usr/local/bin|opt/homebrew/bin)/)?python3(?:\.\d+)?')


# Shlex gives us argv but drops quoting. A schedule command must also be free
# of shell expansions that could change its path, subcommand or options.
_SCHEDULE_LITERAL_SEGMENT = re.compile(
    r"""(?:[ A-Za-z0-9_./:@%+=,~\t-]|'[^'\n]*'|"(?:[^"\\$`\n]|\\["\\])*")+"""
)


def _schedule_script_path(raw, cwd):
    """Resolve only Tower's runtime scripts or the three installed plugin packages."""
    from tatai import identity

    if any(char in raw for char in '$`*?[]{}') or raw.startswith('-'):
        return None
    try:
        path = Path(raw).expanduser()
        if not path.is_absolute():
            if not cwd:
                return None
            path = Path(cwd) / path
        resolved = path.resolve(strict=True)
        root = Path(_REPO_ROOT).resolve()
        plugins = (identity.CODEX_PLUGIN, identity.CLAUDE_PLUGIN, identity.ANTIGRAVITY_PLUGIN)
        script_dirs = {root / 'scripts', *(root / 'plugins' / plugin / 'scripts' for plugin in plugins)}
        home = Path.home().resolve()
        script_dirs.add(home / '.gemini/config/plugins' / identity.ANTIGRAVITY_PLUGIN / 'scripts')
        caches = {
            home / '.codex/plugins/cache' / identity.CODEX_MARKETPLACE / identity.CODEX_PLUGIN,
            home / '.claude/plugins/cache' / identity.CLAUDE_MARKETPLACE / identity.CLAUDE_PLUGIN,
        }
        if resolved.parent in script_dirs or (
            resolved.parent.name == 'scripts' and resolved.parents[2] in caches
            and re.fullmatch(r'v?[0-9][A-Za-z0-9._-]*', resolved.parents[1].name)
        ):
            return resolved if path.name == resolved.name and resolved.is_file() else None
    except (OSError, ValueError, RuntimeError, IndexError):
        pass
    return None


def is_read_only_schedule_argv(argv, *, cwd=None):
    """Admit literal query arguments to Tower, without running either script to validate it."""
    if not argv:
        return False
    executable, *args = argv
    runner = None
    if executable == '/bin/sh' and args and Path(args[0]).name == 'run-python.sh':
        runner = _schedule_script_path(args.pop(0), cwd)
        if runner is None:
            return False
    elif not _SCHEDULE_PYTHON.fullmatch(executable):
        return False
    if args[:1] == ['-B']:
        args.pop(0)
    if len(args) < 2 or Path(args[0]).name != 'tower_schedule.py':
        return False
    script = _schedule_script_path(args[0], cwd)
    if script is None or (runner is not None and runner.parent != script.parent):
        return False

    subcommand, *options = args[1:]
    if subcommand not in _READONLY_SCHEDULE_OPTIONS:
        return False
    if any(any(char in part for char in '$`<>\x00\n\r') for part in options):
        return False
    value_options = _READONLY_SCHEDULE_OPTIONS[subcommand] | {'--format'}
    positional = []
    i = 0
    while i < len(options):
        option, equals, value = options[i].partition('=')
        i += 1
        if option in value_options:
            if not equals:
                if i == len(options) or options[i].startswith('-'):
                    return False
                i += 1
            elif not value:
                return False
        elif subcommand == 'get' and option == '--include-script' and not equals:
            continue
        elif re.fullmatch(r'sched_[0-9a-f]{12}', options[i - 1]):
            positional.append(options[i - 1])
        else:
            return False
    return len(positional) in {'list': (0,), 'get': (1,), 'runs': (0, 1), 'preview': (0,)}[subcommand]


def is_read_only_shell_command(command, *, cwd=None):
    """Conservative allowlist for Bash under a read-only team role: queries and test runners only.

    Rejects command substitution, heredocs, background jobs, env-prefixed commands, file redirects and any
    program outside the allowlist. Test runners execute project code, so they are allowed as an explicit
    trade-off (reviewers need them) rather than treated as provably side-effect free.
    """
    if not isinstance(command, str) or not command.strip():
        return False
    text = command
    if any(token in text for token in ('`', '$(', '<(', '>(', '<<')):
        return False
    for allowed in _RO_ALLOWED_REDIRECTS:
        text = text.replace(allowed, ' ')
    if '>' in text:
        return False
    if re.search(r'(?<![&|])&(?![&|])', text):
        return False
    segments = re.split(r'\|\||&&|[;|\n]', text)
    for segment in segments:
        segment = segment.strip()
        if not segment:
            continue
        try:
            argv = shlex.split(segment)
        except ValueError:
            return False
        if not argv:
            continue
        if re.match(r'^[A-Za-z_][A-Za-z0-9_]*=', argv[0]):
            return False
        head = argv[0]
        if head == 'git':
            if not _read_only_git(argv[1:]):
                return False
        elif head == 'find':
            if any(a in _RO_FIND_BANNED for a in argv[1:]):
                return False
        elif head == 'sed':
            args = argv[1:]
            if '-n' not in args or any(a.startswith(('-i', '--in-place')) for a in args):
                return False
            positional = [a for a in args if not a.startswith('-')]
            # Only `sed -n 'A,Bp' file...`: the first positional argument is the script, a pure line range.
            if not positional or not _RO_SED_RANGE.match(positional[0]):
                return False
        elif head == 'sort':
            if any(a == '-o' or a.startswith('--output') for a in argv[1:]):
                return False
        elif head in _RO_PLAIN_COMMANDS:
            pass
        elif is_read_only_schedule_argv(argv, cwd=(cwd or os.getcwd()) if len(segments) == 1 else None):
            if '<' in command or '>' in command or not _SCHEDULE_LITERAL_SEGMENT.fullmatch(segment):
                return False
        elif not _read_only_test_command(argv):
            return False
    return True
CLAUDE_TOOL_KINDS = {
    'Bash': 'command',
    'Edit': 'file_change',
    'Write': 'file_change',
    'MultiEdit': 'file_change',
    'NotebookEdit': 'file_change',
    'WebFetch': 'network',
    'WebSearch': 'network',
    'ExitPlanMode': 'plan',
}
STOPPED_ERROR = '这条追问已在看板上停止，没有执行完'
DENY_STOPPED_ERROR = '已在看板上拒绝这次操作并停止这一轮'
CLAUDE_PROCESS_GONE_REASON = 'Claude 进程已退出，请重新发起'


from tatai import identity as _identity

def clean_cli_env(*, provider=None, root_session_id=None, launch_id=None, data_dir=None, port=None,
                  source_session_id=None, team_root_session_id=None, team_role_id=None, team_role_mention=None):
    """Build a clean subprocess environment tagged as a board-managed CLI runner."""
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(('CLAUDE_CODE_', 'CLAUDE_AGENT_SDK_', 'ANTIGRAVITY_'))
        and key not in {'CLAUDECODE', 'CLAUDE_PID'}
        and key not in _identity.RUNNER_IDENTITY_ENV_KEYS
        and (key != 'CODEX_THREAD_ID' or provider == 'codex')
    }
    env.setdefault('TERM', 'xterm-256color')
    env.setdefault('LANG', 'en_US.UTF-8')
    env[_identity.ENV_DISPATCH_SCRIPT] = str(Path(__file__).resolve().with_name('tower_dispatch.py'))
    env[_identity.ENV_CLI_RUNNER] = '1'
    if provider:
        env[_identity.ENV_CLI_PROVIDER] = str(provider)
    if root_session_id:
        env[_identity.ENV_ROOT_SESSION] = str(root_session_id)
    context = _identity.runner_dispatch_identity()
    team_root_session_id = team_root_session_id or context.get('team_root_session_id')
    team_role_id = team_role_id or context.get('team_role_id')
    team_role_mention = team_role_mention or context.get('team_role_mention')
    effective_source = team_root_session_id or source_session_id or root_session_id
    if effective_source:
        env[_identity.ENV_SOURCE_SESSION] = str(effective_source)
    for key, value in ((_identity.ENV_TEAM_ROOT_SESSION, team_root_session_id),
                       (_identity.ENV_TEAM_ROLE_ID, team_role_id),
                       (_identity.ENV_TEAM_ROLE_MENTION, team_role_mention)):
        if value:
            env[key] = str(value)
    if launch_id:
        env[_identity.ENV_AGY_LAUNCH_ID] = str(launch_id)
    if data_dir:
        env[_identity.ENV_DATA_DIR] = str(data_dir)
    if port:
        env[_identity.ENV_PORT] = str(port)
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


def claude_settings_allow_rules(session_rules, session_id, *, endpoint=None, cwd=None):
    """Translate exact per-session Bash rules into `--settings` `permissions.allow` entries."""
    if session_rules is None or not session_id:
        return []
    cwd_real = arules.resolve_path(cwd) if cwd else None
    out = []
    for rule in session_rules.list(session_id):
        if endpoint and rule.get('endpoint') and rule['endpoint'] != endpoint:
            continue
        if rule.get('type') == 'command' and rule.get('tool') == 'Bash':
            if cwd_real and rule.get('cwd') and rule['cwd'] != cwd_real:
                continue
            cmd = rule.get('command')
            if isinstance(cmd, str) and cmd.strip():
                entry = f'Bash({cmd.strip()})'
                if entry not in out:
                    out.append(entry)
    return out


CLAUDE_SUBAGENT_TOOLS = ['Agent', 'Task']


def _is_orchestration_mcp_tool(tool_name):
    """Match tools exposed by Tower's per-step tower_orchestration MCP server."""
    return isinstance(tool_name, str) and tool_name.startswith('mcp__tower_orchestration__')


class _MCPCommand(list):
    """Command carrying owned temporary resources to the runner."""
    mcp_config_path = None


def _attach_orchestration_mcp(command, environ):
    if not environ or getattr(command, "mcp_config_path", None):
        return command
    script = str(Path(__file__).resolve().with_name('tower_orchestration_mcp.py'))
    config = {'mcpServers': {'tower_orchestration': {
        'command': sys.executable, 'args': ['-B', script],
        'env': {str(k): str(v) for k, v in environ.items()}}}}
    fd, path = tempfile.mkstemp(prefix='tower-orchestration-', suffix='.json')
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, 'w') as stream:
            json.dump(config, stream)
        result = _MCPCommand(command)
        result.extend(['--mcp-config', path])
        result.mcp_config_path = path
        return result
    except BaseException:
        if os.path.exists(path):
            os.unlink(path)
        raise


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
    permission_tier=None,
    stdio_control=None,
    allowed_rules=(),
    workflow_read_only=False,
    read_only_shell=False,
    deny_subagents=False,
    orchestration_mcp_env=None,
):
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError('prompt')
    validate_model_effort('claude', model, effort)
    if permission_tier is None:
        perm_mode = 'bypassPermissions'
    elif permission_tier in CLAUDE_TIER_PERMISSION_MODES:
        perm_mode = CLAUDE_TIER_PERMISSION_MODES[permission_tier]
    else:
        raise ValueError(f'不支持的 Claude 权限档位：{permission_tier}')
    if stdio_control is None:
        use_stdio = permission_tier in (apolicy.ASK, apolicy.AUTO_EDIT)
    else:
        use_stdio = bool(stdio_control)

    claude = claude_bin or claude_launch.resolve_claude()
    if not claude:
        raise RuntimeError('本机没有找到 claude 命令行')

    command = [
        claude,
        '-p',
        '--permission-mode', perm_mode,
    ]
    if use_stdio:
        command += [
            '--input-format', 'stream-json',
            '--output-format', 'stream-json',
            '--verbose',
            '--permission-prompt-tool', 'stdio',
        ]
    else:
        command += [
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

    denied = []
    if read_only:
        # With stdio permission control, Bash stays available and each call is vetted by the runner
        # (workflow policy, or the read-only shell allowlist for team roles); otherwise Bash is removed outright.
        shell_vetted = (workflow_read_only or read_only_shell) and use_stdio
        denied += ['Edit', 'Write', 'MultiEdit', 'NotebookEdit'] if shell_vetted else ['Bash', 'Edit', 'Write', 'NotebookEdit']
    if deny_subagents:
        # A team role hands work to other roles with <tower-delegate>; Claude's own sub-agents would run
        # outside the team's levels, research route, quota fallback and ledger.
        denied += CLAUDE_SUBAGENT_TOOLS
    if denied:
        command += ['--disallowedTools', ','.join(denied)]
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
    allow_list = ['Read(/' + p + ')' for p in files if Path(p).is_absolute()]
    for rule in allowed_rules or ():
        if isinstance(rule, str) and rule.strip() and rule.strip() not in allow_list:
            allow_list.append(rule.strip())
    if allow_list:
        settings['permissions'] = {'allow': allow_list}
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

    command = _attach_orchestration_mcp(command, orchestration_mcp_env)
    if not use_stdio:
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


def _claude_tool_kind(tool_name):
    if tool_name in CLAUDE_TOOL_KINDS:
        return CLAUDE_TOOL_KINDS[tool_name]
    if isinstance(tool_name, str) and tool_name.startswith('mcp__'):
        return 'mcp'
    return 'other'


def _claude_files_from_input(tool_name, tool_input, cwd=None):
    files = []
    if not isinstance(tool_input, dict):
        return files
    if tool_name == 'Write':
        fpath = tool_input.get('file_path')
        if isinstance(fpath, str) and fpath:
            resolved = arules.resolve_path(fpath, cwd)
            exists = bool(resolved and os.path.exists(resolved))
            files.append({
                'path': fpath,
                'change': 'update' if exists else 'add',
                'new_text': tool_input.get('content'),
            })
    elif tool_name == 'Edit':
        fpath = tool_input.get('file_path')
        if isinstance(fpath, str) and fpath:
            files.append({
                'path': fpath,
                'change': 'update',
                'old_text': tool_input.get('old_string'),
                'new_text': tool_input.get('new_string'),
            })
    elif tool_name == 'MultiEdit':
        fpath = tool_input.get('file_path')
        if isinstance(fpath, str) and fpath:
            edits = tool_input.get('edits') if isinstance(tool_input.get('edits'), list) else []
            old_parts = [e.get('old_string', '') for e in edits if isinstance(e, dict)]
            new_parts = [e.get('new_string', '') for e in edits if isinstance(e, dict)]
            entry = {'path': fpath, 'change': 'update'}
            if old_parts:
                entry['old_text'] = '\n---\n'.join(str(x) for x in old_parts)
            if new_parts:
                entry['new_text'] = '\n---\n'.join(str(x) for x in new_parts)
            files.append(entry)
    elif tool_name == 'NotebookEdit':
        fpath = tool_input.get('notebook_path')
        if isinstance(fpath, str) and fpath:
            files.append({
                'path': fpath,
                'change': 'update',
                'new_text': tool_input.get('new_source'),
            })
    return files


def _rewrite_suggestions_for_session(suggestions):
    """Force every Claude permission suggestion's destination to `session` (never localSettings)."""
    out = []
    for item in suggestions or ():
        if isinstance(item, dict):
            copied = copy.deepcopy(item)
            copied['destination'] = 'session'
            out.append(copied)
    return out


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
        on_spawn=None,
        popen=None,
        prompt=None,
        permission_tier=None,
        stdio_control=False,
        approval_store=None,
        endpoint=None,
        question_waits=None,
        workspace_roots=(),
        ticket_ttl=None,
        cancel_grace=2.5,
        read_only_tool_denial=None,
        read_only_shell=False,
        read_only_shell_denied_message=None,
        orchestration_mcp_env=None,
    ):
        self.provider = provider
        self.root_session_id = root_session_id
        self.cwd = cwd
        command = _attach_orchestration_mcp(command, orchestration_mcp_env)
        self._mcp_config_path = getattr(command, "mcp_config_path", None)
        self._has_orchestration_mcp = bool(self._mcp_config_path or orchestration_mcp_env)
        self.command = list(command)
        self.env = env
        self.native_session_id = target_native_id
        self.clean_prompt = clean_prompt
        self.read_only = bool(read_only)
        self.read_only_tool_denial = read_only_tool_denial
        self.read_only_shell = bool(read_only_shell)
        self.read_only_shell_denied_message = read_only_shell_denied_message or READ_ONLY_SHELL_DENIED
        self.active_turn_id = turn_id or f'{provider}-{uuid.uuid4().hex[:12]}'
        self.data_dir = Path(data_dir) if data_dir else None
        self.on_change = on_change or (lambda *a, **k: None)
        self.on_session_id = on_session_id
        self.on_complete = on_complete
        # Called with the CLI pid so a restarted Tower can find a turn that outlived it.
        self.on_spawn = on_spawn
        self._popen = popen or subprocess.Popen

        self.prompt = prompt.strip() if isinstance(prompt, str) and prompt.strip() else None
        self.permission_tier = permission_tier
        self.stdio_control = bool(stdio_control)
        self.approval_store = approval_store
        self.endpoint = endpoint or ('claude_cli' if provider == 'claude' else 'antigravity_cli')
        self.question_waits = question_waits
        self.workspace_roots = tuple(workspace_roots or ())
        self.ticket_ttl = ticket_ttl
        self.cancel_grace = float(cancel_grace)

        self.process = None
        self.completed = False
        self.stop_requested = threading.Event()
        self.session_ready = threading.Event()
        if self.native_session_id:
            self.session_ready.set()
        self.latest_text = ''
        self.detected_model = None
        self.stream_error = None
        self.denied_and_stopped = False
        self.tickets = []
        self.auto_approvals = []

        self._lock = threading.Lock()
        self._stdin_lock = threading.Lock()
        self._stdin_closed = False
        self._open_approvals = {}   # request_id -> {'ticket_id', 'input', 'suggestions'}
        self._open_questions = {}   # request_id -> {'ticket_id', 'cancel'}
        self._finished = threading.Event()
        self._result_received = False

    def _notify_session_id(self, native_id):
        with self._lock:
            if self.native_session_id is not None and self.native_session_id != native_id:
                return False
            changed = self.native_session_id != native_id
            self.native_session_id = native_id
        if changed and self.on_session_id is not None:
            try:
                self.on_session_id(native_id, self)
            except Exception:
                pass
        self.session_ready.set()
        return True

    def bind_external_native_id(self, native_id):
        """Allow SessionStart Hook correlation to bind `native_session_id` immediately."""
        if isinstance(native_id, str) and UUID_RE.fullmatch(native_id):
            return self._notify_session_id(native_id.lower())
        return False

    # -- stdio control helpers ---------------------------------------------

    def _write_stdin(self, message):
        data = json.dumps(message, ensure_ascii=False) + '\n'
        with self._stdin_lock:
            proc = self.process
            if self._stdin_closed or proc is None or proc.stdin is None:
                return False
            try:
                proc.stdin.write(data)
                proc.stdin.flush()
                return True
            except (OSError, ValueError):
                return False

    def _close_stdin(self):
        with self._stdin_lock:
            self._stdin_closed = True
            proc = self.process
            if proc is not None and proc.stdin is not None:
                try:
                    proc.stdin.close()
                except (OSError, ValueError):
                    pass

    def _send_control_response(self, request_id, response_body):
        ok = self._write_stdin({
            'type': 'control_response',
            'response': {
                'subtype': 'success',
                'request_id': request_id,
                'response': response_body,
            },
        })
        if not ok:
            raise RuntimeError('写入 Claude 控制管道失败')

    def _send_interrupt_control(self):
        return self._write_stdin({
            'type': 'control_request',
            'request_id': 'int_' + uuid.uuid4().hex[:12],
            'request': {'subtype': 'interrupt'},
        })

    def _supersede_open_approvals(self, reason, *, state=amodel.SUPERSEDED):
        with self._lock:
            open_map, self._open_approvals = self._open_approvals, {}
        if self.approval_store is None:
            return
        for item in open_map.values():
            tid = item.get('ticket_id')
            if tid:
                if state == amodel.CANCELLED:
                    self.approval_store.cancel(tid, reason)
                else:
                    self.approval_store.supersede(tid, reason)

    def _cancel_open_questions(self):
        with self._lock:
            q_map, self._open_questions = self._open_questions, {}
        for item in q_map.values():
            item['cancel'].set()
            if self.question_waits is not None and item.get('ticket_id'):
                self.question_waits.close(item['ticket_id'])

    def _handle_control_cancel(self, record):
        rid = record.get('request_id')
        if not isinstance(rid, str):
            return
        with self._lock:
            approval_item = self._open_approvals.pop(rid, None)
            question_item = self._open_questions.pop(rid, None)
        if approval_item is not None and approval_item.get('ticket_id') and self.approval_store is not None:
            self.approval_store.supersede(approval_item['ticket_id'], amodel.REASON_WITHDRAWN)
        if question_item is not None:
            question_item['cancel'].set()
            if self.question_waits is not None and question_item.get('ticket_id'):
                self.question_waits.close(question_item['ticket_id'])

    def _wait_claude_question(self, request_id, ticket_id, tool_input, cancel_event):
        answered = False
        try:
            while not cancel_event.is_set() and not self.stop_requested.is_set() and not self.completed:
                polled = self.question_waits.poll(ticket_id)
                if polled is None:
                    break
                if polled['result'] is not None:
                    answers = polled['result']
                    self.question_waits.close(ticket_id)
                    updated = dict(tool_input)
                    updated['answers'] = answers
                    try:
                        self._send_control_response(request_id, {'behavior': 'allow', 'updatedInput': updated})
                    except RuntimeError:
                        pass
                    answered = True
                    break
                if time.time() > polled['deadline']:
                    self.question_waits.close(ticket_id)
                    try:
                        self._send_control_response(
                            request_id,
                            {'behavior': 'deny', 'message': '看板问题等待超时，请直接说明假设并继续'},
                        )
                    except RuntimeError:
                        pass
                    answered = True
                    break
                cancel_event.wait(timeout=0.1)
            if not answered:
                self.question_waits.close(ticket_id)
                if not cancel_event.is_set():
                    reason = amodel.REASON_STOPPED if self.stop_requested.is_set() else '看板问题等待已取消'
                    try:
                        self._send_control_response(request_id, {'behavior': 'deny', 'message': reason})
                    except RuntimeError:
                        pass
        finally:
            with self._lock:
                self._open_questions.pop(request_id, None)
            if self.root_session_id and not self.completed:
                try:
                    self.on_change(self.root_session_id, status='running', turn_id=self.active_turn_id, awaiting_question=False)
                except Exception:
                    pass

    def _handle_can_use_tool(self, request_id, req):
        tool_name = req.get('tool_name') if isinstance(req.get('tool_name'), str) else ''
        tool_input = req.get('input') if isinstance(req.get('input'), dict) else {}
        tool_use_id = req.get('tool_use_id')

        if self.stop_requested.is_set():
            try:
                self._send_control_response(request_id, {'behavior': 'deny', 'message': amodel.REASON_STOPPED})
            except RuntimeError:
                pass
            return

        if self._has_orchestration_mcp and _is_orchestration_mcp_tool(tool_name):
            try:
                self._send_control_response(request_id, {'behavior': 'allow', 'updatedInput': tool_input})
                self.auto_approvals.append({'request_id': request_id, 'tool_use_id': tool_use_id, 'cause': 'orchestration_mcp'})
            except RuntimeError:
                pass
            return

        if self.read_only and self.read_only_tool_denial and tool_name != 'AskUserQuestion':
            try:
                denial = self.read_only_tool_denial(self.root_session_id, self.native_session_id, tool_name, tool_input)
            except Exception:
                denial = '只读工作流工具策略暂不可用'
            try:
                decision = {'behavior': 'deny', 'message': denial} if denial else {
                    'behavior': 'allow', 'updatedInput': tool_input,
                }
                self._send_control_response(request_id, decision)
            except RuntimeError:
                pass
            return

        if self.read_only and self.read_only_shell and tool_name != 'AskUserQuestion':
            command = tool_input.get('command') if isinstance(tool_input.get('command'), str) else ''
            allowed = (
                tool_name in CLAUDE_READ_ONLY_SHELL_ALLOWED_TOOLS
                or (tool_name == 'Bash' and is_read_only_shell_command(command, cwd=self.cwd))
            )
            try:
                self._send_control_response(
                    request_id,
                    {'behavior': 'allow', 'updatedInput': tool_input} if allowed
                    else {'behavior': 'deny', 'message': self.read_only_shell_denied_message},
                )
            except RuntimeError:
                pass
            return

        if self.read_only and tool_name in CLAUDE_READ_ONLY_TOOLS:
            try:
                self._send_control_response(
                    request_id,
                    {'behavior': 'deny', 'message': '这是看板发起的需求复述轮次；本轮只复述并等待网页确认，不调用工具。'},
                )
            except RuntimeError:
                pass
            return

        if tool_name == 'AskUserQuestion':
            questions = tool_input.get('questions')
            if (
                isinstance(questions, list)
                and questions
                and self.question_waits is not None
                and self.root_session_id
            ):
                ticket = self.question_waits.open(
                    self.root_session_id,
                    'question',
                    claude_followups.HEADLESS_DECISION_TIMEOUT,
                    {'questions': questions, 'tool_input': tool_input},
                )
                cancel_event = threading.Event()
                with self._lock:
                    self._open_questions[request_id] = {'ticket_id': ticket['id'], 'cancel': cancel_event}
                self.on_change(
                    self.root_session_id,
                    status='running',
                    turn_id=self.active_turn_id,
                    awaiting_question=True,
                )
                threading.Thread(
                    target=self._wait_claude_question,
                    args=(request_id, ticket['id'], tool_input, cancel_event),
                    daemon=True,
                    name='claude-stdio-question',
                ).start()
            else:
                try:
                    self._send_control_response(
                        request_id,
                        {'behavior': 'deny', 'message': '当前无法展示问题卡，请直接说明假设并继续'},
                    )
                except RuntimeError:
                    pass
            return

        if self.read_only:
            try:
                self._send_control_response(
                    request_id,
                    {'behavior': 'deny', 'message': '当前为只读问答模式，禁止修改文件、执行命令或调用变更工具，请直接基于现有上下文回复。'},
                )
            except RuntimeError:
                pass
            return

        kind = _claude_tool_kind(tool_name)
        command = tool_input.get('command') if isinstance(tool_input.get('command'), str) else None
        files = _claude_files_from_input(tool_name, tool_input, cwd=self.cwd)
        if kind == 'command' and command:
            title = command
        elif files:
            title = files[0]['path']
        else:
            title = tool_input.get('url') or req.get('title') or req.get('display_name') or tool_name or '权限请求'
        summary = req.get('description') or tool_input.get('description') or ''
        blocked_path = req.get('blocked_path')
        risk = {
            'reason': req.get('decision_reason') or '',
            'reason_type': req.get('decision_reason_type') or '',
            'flags': [str(blocked_path)] if blocked_path else [],
        }
        detail = {
            'command': command,
            'cwd': self.cwd or '',
            'actions': [],
            'files': files,
            'raw': tool_input,
        }
        session_key = self.root_session_id or self.native_session_id or 'claude'
        draft = {
            'session_id': session_key,
            'turn_id': self.active_turn_id,
            'endpoint': self.endpoint,
            'kind': kind,
            'tool': tool_name,
            'title': title,
            'summary': summary,
            'detail': detail,
        }

        if self.approval_store is None:
            if self.permission_tier == apolicy.TURBO:
                try:
                    self._send_control_response(request_id, {'behavior': 'allow', 'updatedInput': tool_input})
                except RuntimeError:
                    pass
            else:
                try:
                    self._send_control_response(request_id, {'behavior': 'deny', 'message': '看板审批服务未就绪'})
                except RuntimeError:
                    pass
            return

        auto = self.approval_store.auto_resolve(draft, tier=self.permission_tier)
        if auto is not None:
            try:
                self._send_control_response(request_id, {'behavior': 'allow', 'updatedInput': tool_input})
                self.auto_approvals.append({'request_id': request_id, 'tool_use_id': tool_use_id, 'cause': auto['cause']})
            except RuntimeError:
                pass
            return

        suggestions = req.get('permission_suggestions') if isinstance(req.get('permission_suggestions'), list) else []
        roots = list(self.workspace_roots) or ([self.cwd] if self.cwd else [])
        if suggestions:
            remember = arules.rules_from_claude_suggestions(suggestions, cwd=self.cwd, roots=roots)
        else:
            remember = arules.rule_for_request(draft)

        host_ref = {
            'request_id': request_id,
            'tool_use_id': tool_use_id,
            'input': tool_input,
        }
        with self._lock:
            self._open_approvals[request_id] = {
                'ticket_id': None,
                'input': tool_input,
                'suggestions': suggestions,
            }
        ticket = self.approval_store.open(
            session_id=session_key,
            turn_id=self.active_turn_id,
            endpoint=self.endpoint,
            channel='claude_stdio',
            kind=kind,
            tool=tool_name,
            title=title,
            summary=summary,
            detail=detail,
            risk=risk,
            options=amodel.DECISIONS,
            host_ref=host_ref,
            remember=remember,
            resumable=False,
            ttl=self.ticket_ttl,
            on_decide=lambda res, rid=request_id: self._answer_claude_approval(rid, res),
        )
        with self._lock:
            still_open = request_id in self._open_approvals
            if still_open:
                self._open_approvals[request_id]['ticket_id'] = ticket['id']
            self.tickets.append(ticket['id'])
        if not still_open:
            self.approval_store.supersede(ticket['id'], amodel.REASON_STOPPED)
            return
        if self.root_session_id:
            self.on_change(
                self.root_session_id,
                status='running',
                turn_id=self.active_turn_id,
                pending_approval=ticket['id'],
            )

    def _answer_claude_approval(self, request_id, resolution):
        with self._lock:
            item = self._open_approvals.pop(request_id, None)
        if item is None:
            raise RuntimeError('权限请求已失效')
        decision = resolution.decision
        orig_input = item.get('input') if isinstance(item.get('input'), dict) else {}
        if decision == amodel.DENY_AND_STOP:
            self.denied_and_stopped = True
            self.stop_requested.set()
            self._supersede_open_approvals(amodel.REASON_STOPPED)
            self._cancel_open_questions()
            if not self._send_interrupt_control():
                raise RuntimeError('发送 Claude 中断控制请求失败')
            threading.Thread(target=self._wait_or_kill_after_interrupt, daemon=True, name='claude-deny-stop').start()
            return
        if decision == amodel.ALLOW_ONCE:
            body = {'behavior': 'allow', 'updatedInput': orig_input}
        elif decision == amodel.ALLOW_SESSION:
            body = {'behavior': 'allow', 'updatedInput': orig_input}
            rewritten = _rewrite_suggestions_for_session(item.get('suggestions'))
            if rewritten:
                body['updatedPermissions'] = rewritten
        else:  # deny / deny_with_message / expiry
            body = {'behavior': 'deny', 'message': resolution.message or amodel.DEFAULT_DENY_MESSAGE}
        self._send_control_response(request_id, body)

    def _wait_or_kill_after_interrupt(self):
        if not self._finished.wait(self.cancel_grace):
            self._terminate_process_group()

    def _stop_stdio(self):
        self._supersede_open_approvals(amodel.REASON_STOPPED)
        self._cancel_open_questions()
        if not self._stdin_closed and self._send_interrupt_control():
            if self._finished.wait(self.cancel_grace):
                return
        self._terminate_process_group()

    # -- process management ------------------------------------------------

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
        """Stop the CLI subprocess cleanly via stdio interrupt control or process-group signal."""
        if self.completed:
            return False
        self.stop_requested.set()
        if self.stdio_control:
            threading.Thread(target=self._stop_stdio, daemon=True, name='cli-runner-stop').start()
        else:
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
                stdin=subprocess.PIPE if self.stdio_control else subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding='utf-8',
                errors='replace',
                bufsize=1,
                start_new_session=True,
            )
            if self.on_spawn is not None:
                try:
                    self.on_spawn(self.process.pid)
                except Exception:
                    pass
            if self.stop_requested.is_set():
                if self.stdio_control:
                    self._close_stdin()
                self._terminate_process_group()
            elif self.stdio_control and self.prompt:
                self._write_stdin({
                    'type': 'user',
                    'message': {'role': 'user', 'content': self.prompt},
                })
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

                    if self.stdio_control:
                        rtype = record.get('type')
                        if rtype == 'control_request':
                            rid = record.get('request_id')
                            req = record.get('request') if isinstance(record.get('request'), dict) else {}
                            if isinstance(rid, str) and req.get('subtype') == 'can_use_tool':
                                self._handle_can_use_tool(rid, req)
                            continue
                        if rtype == 'control_cancel_request':
                            self._handle_control_cancel(record)
                            continue
                        if rtype == 'control_response':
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
                    if self.stdio_control and record.get('type') == 'result':
                        self._result_received = True
                        self._close_stdin()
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
            self._finished.set()

            if self.stop_requested.is_set():
                self._supersede_open_approvals(amodel.REASON_STOPPED)
                self._cancel_open_questions()
                self.completed = True
                if self.root_session_id:
                    self.on_change(
                        self.root_session_id,
                        status='failed',
                        stopped=True,
                        error=DENY_STOPPED_ERROR if self.denied_and_stopped else STOPPED_ERROR,
                    )
                return

            if rc == 0 and not self.stream_error:
                self._supersede_open_approvals(amodel.REASON_TURN_ENDED)
                self._cancel_open_questions()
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
                self._supersede_open_approvals(CLAUDE_PROCESS_GONE_REASON, state=amodel.CANCELLED)
                self._cancel_open_questions()
                self.completed = True
                stderr_tail = ''.join(stderr_chunks).strip()[-600:]
                reason = self.stream_error or stderr_tail or f'{self.provider} CLI 异常退出（code {rc}）'
                if self.root_session_id:
                    self.on_change(self.root_session_id, status='failed', error=_friendly_turn_error(reason)[:800])
        except Exception as exc:
            self._supersede_open_approvals(CLAUDE_PROCESS_GONE_REASON, state=amodel.CANCELLED)
            self._cancel_open_questions()
            self.completed = True
            self.session_ready.set()
            self._finished.set()
            if self.root_session_id:
                try:
                    self.on_change(self.root_session_id, status='failed', error=_friendly_turn_error(str(exc))[:800])
                except Exception:
                    pass
        finally:
            self._finished.set()
            self.session_ready.set()
            if self.stdio_control:
                self._close_stdin()
            if self.process is not None:
                if self.process.poll() is None:
                    self._terminate_process_group()
                for stream in (self.process.stdout, self.process.stderr):
                    if stream is not None:
                        try:
                            stream.close()
                        except OSError:
                            pass
            if self._mcp_config_path:
                try:
                    os.unlink(self._mcp_config_path)
                except FileNotFoundError:
                    pass

    def start(self):
        threading.Thread(
            target=self.run,
            daemon=True,
            name=f'cli-{self.provider}-{(self.root_session_id or "new")[:8]}',
        ).start()
        return self


_ORIG_CLI_TURN_RUNNER = CliTurnRunner
_ORIG_BUILD_ANTIGRAVITY_COMMAND = build_antigravity_command
