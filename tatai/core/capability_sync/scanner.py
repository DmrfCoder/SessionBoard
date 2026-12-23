"""Read-only inventory and publication checks for Capability Sync."""

from collections import OrderedDict
from contextlib import closing, contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
from threading import Lock
from unicodedata import east_asian_width

from .models import HOST_SKILL_DIRS, SCOPES, capability_sync_root
from .plugins_cli_rules import _NATIVE_MANIFESTS, _PLUGIN_DIRS, _PROTECTED, _directory, _plugin_hosts


_IGNORED_NAMES = frozenset({'.git', '__pycache__', '.DS_Store', 'node_modules'})
_MAX_FILE_BYTES = 10 * 1024 * 1024
_TEXT_PROBE_BYTES = 8192
_MAX_FRONTMATTER_BYTES = 64 * 1024
_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_DESCRIPTION_CACHE = OrderedDict()
_DESCRIPTION_LOCK = Lock()
_CLI_DESCRIPTIONS = {
    'git': '管理代码版本和分支，记录与同步变更。',
    'gh': '在命令行管理 GitHub 仓库、议题和拉取请求。',
    'brew': '在 macOS 上安装和更新开发工具。',
    'node': '运行 JavaScript 程序和构建脚本。',
    'npm': '安装 JavaScript 依赖并运行项目脚本。',
    'python3': '运行 Python 程序和自动化脚本。',
    'codex': '在命令行使用 Codex 阅读代码、修改项目和运行测试。',
    'claude': '在命令行使用 Claude Code 协助开发。',
    'agy': '从命令行启动 Antigravity 编程任务。',
    'bytedcli': '在命令行访问字节内部研发工具和服务。',
    'bits-cli': '在命令行管理 Bits 研发任务与流水线。',
    'lark-cli': '在命令行操作飞书文档、消息和日历等服务。',
    'uggt': '访问增长团队的移动端分析与验证平台。',
    'inf-cli': '在命令行访问内部基础设施服务。',
    'slardar-app-cli': '查询应用监控指标和异常信息。',
}
_CLI_MANAGER_DESCRIPTIONS = {
    'brew': '通过 Homebrew 管理的命令行工具。',
    'npm_global': '通过 npm 全局安装的命令行工具。',
    'bytedcli_dep': '由 bytedcli 管理的内部命令行工具。',
    'bundled_script': '随能力包同步的命令行脚本。',
}

_PEM = re.compile(r'-----BEGIN (?:[A-Z0-9][A-Z0-9 -]* )?PRIVATE KEY(?: BLOCK)?-----', re.IGNORECASE)
_STRONG_CREDENTIAL = re.compile(
    r'''(?ix)
    (?:\b[a-z][a-z0-9+.-]*://[^/\s:@]+:[^/\s@]+@)
    |(?:\b(?:gh[pousr]_[a-z0-9]{20,}|github_pat_[a-z0-9_]{20,}
          |xox[baprs]-[a-z0-9-]{10,}|(?:AKIA|ASIA)[A-Z0-9]{16}|sk-[a-z0-9_-]{20,})
          (?![a-z0-9_-]))
    |(?:\beyJ[a-z0-9_-]{8,}\.[a-z0-9_-]{8,}\.[a-z0-9_-]{8,})
    '''
)
_KV_CREDENTIAL = re.compile(
    r'''(?ix)
    (?<![\w.-])(?P<key>(?:[a-z0-9_-]*[_-])?
      (?:token|password|passwd|secret|api[_-]?key|access[_-]?key|private[_-]?key
        |cookie|set-cookie|authorization|client[_-]?secret|session[_-]?(?:id|key)
        |accessToken|refreshToken|authToken|apiToken|clientSecret|privateKey))
      ["']?[ \t]*(?::|=(?!=|>))[ \t]*
    '''
)
_RESOURCE_TOKEN = re.compile(
    r'(?:^|[_-])(?:spreadsheet|sheet|docx?|wiki|minute|file|folder|node|obj|bitable|base|page|'
    r'cursor|continuation|cancel|cancellation|design|color|font|spacing|style|product)[_-]?token$'
)
_TOKEN_MODIFIER = re.compile(r'(?<![\w-])([a-z]+)[ \t]+$', re.IGNORECASE)
_PLACEHOLDER_PREFIX = re.compile(r'^(?:example|sample|placeholder|dummy|mock|fake|demo|test)[_-]')
_PLACEHOLDER_WORDS = frozenset('''
    none null nil true false undefined string str int integer number float bool boolean object array
    dict list any unknown optional required empty default auto enabled disabled ok yes no on off
    changed unchanged missing invalid expired pending ready error redacted masked hidden omitted unset
    bearer basic token jwt credentials secret password passwd cookie authorization api_key apikey
    app_secret client_secret access_token refresh_token auth_token tenant_access_token user_access_token
    session_id example sample placeholder dummy mock fake test demo
'''.split())
_CODE_WORDS = _PLACEHOLDER_WORDS | frozenset('''
    await typeof new function async yield return not lambda void this self cls super import from
    try if else or and in is as case match switch const let var never bytes text json header query
'''.split())
_CODE_SUFFIXES = frozenset('''
    .py .js .ts .jsx .tsx .mjs .cjs .go .rs .java .kt .swift .rb .php .c .cpp .cs
'''.split())
_QUOTED_VALUE = re.compile(r"""(["'])(?P<value>(?:\\.|(?!\1)[^\\])*)\1""")
_BARE_VALUE = re.compile(r"""[^\s"'#$,;()\[\]{}]+""")
_IDENTIFIER = re.compile(r'[A-Za-z_][A-Za-z0-9_]*')
_CODE_SUFFIX = re.compile(r'^\s*(?:[()\[\]]|=>|->|::|\.|\+|\||&&|\?\?|[?]|===?|!=|\b(?:or|and)\b)')
_AUTH_SCHEME = re.compile(r'(?:Bearer|Basic)(?:\s+|$)', re.IGNORECASE)
_STRING_PREFIX = re.compile(r"""(?:fr|rf|br|rb|[fbru])(?=["'])""", re.IGNORECASE)
_COOKIE_PAIR = re.compile(r'(?:^|;)\s*([A-Za-z0-9_.-]+)\s*=\s*([^;]*)')
_COOKIE_ATTRIBUTES = frozenset({'domain', 'path', 'expires', 'max-age', 'samesite', 'priority'})
_LOCAL_PATH = re.compile(r'/Users/[^/\s"\'<>]+/')
_INTERNAL_DOMAIN = re.compile(
    r'(?<![\w-])(?:byted\.org|bytedance\.(?:net|com|cloud)|byteintl\.(?:net|com)'
    r'|byteoversea\.(?:net|com)|ibytedapm\.com)(?![\w-]|\.[\w-])',
    re.IGNORECASE,
)
_INTERNAL_NAME = re.compile(
    r'(?<![\w-])(?:bytedcli|inf-cli|bits-cli|dora-cloud-device|slardar-app-cli'
    r'|uggt(?:-reverse-platform)?|growthgt|pushsdk|push_android(?:_l3)?|bytedance-settings)'
    r'(?![\w-])',
    re.IGNORECASE,
)
_SCOPE_KEY = r'''(?:tower_sync_scope|"tower_sync_scope"|'tower_sync_scope')[ \t]*:'''
_FRONTMATTER_SCOPE = re.compile(
    _SCOPE_KEY + r'''[ \t]*(?:"(company|personal)"|'(company|personal)'|(company|personal))'''
    r'(?:[ \t]+#.*)?[ \t]*'
)
_CREDENTIAL_FILENAMES = frozenset({
    '.netrc', '.git-credentials', '.envrc', 'cookies', 'cookies.txt', 'cookies.json',
    'id_rsa', 'id_dsa', 'id_ecdsa', 'id_ed25519',
})
_UPSTREAM_SKILLS = {
    'bytedcli': 'bytedcli',
    'slardar-app': 'slardar-app-cli',
    'bytedance-push-query': 'bytedcli',
    'bytedance-settings': 'bytedcli',
}
_COMPANY_CLIS = ('bytedcli', 'inf-cli', 'bits-cli', 'dora-cloud-device', 'slardar-app-cli', 'uggt')
_COMMON_CLIS = (
    *_COMPANY_CLIS, 'lark-cli', 'git', 'gh', 'brew', 'node', 'npm', 'pnpm',
    'uv', 'python3', 'codex', 'claude', 'agy', 'trae',
)
_RULE_PATHS = {
    'agents': ('.agents/AGENTS.md',),
    'codex': ('.codex/AGENTS.md', '.codex/AGENTS.override.md'),
    'claude': ('.claude/CLAUDE.md',),
    'antigravity': ('.gemini/GEMINI.md', '.gemini/config/GEMINI.md'),
    'trae': ('.trae/rules/user_rules.md', '.trae/rules.md'),
    'cursor': ('.cursor/rules', '.cursor/.cursorrules'),
}


@contextmanager
def _open_regular(path: Path, directory: int):
    fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ValueError('unsupported_file_type')
        yield stream, info


def _walk_directory(path: Path, directory: int):
    for name in sorted(os.listdir(directory)):
        if name in _IGNORED_NAMES or name.endswith('.pyc'):
            continue
        yield from _walk_entry(path / name, directory)


def _walk_entry(path: Path, parent: int):
    info = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
    yield path, parent, info
    if stat.S_ISDIR(info.st_mode):
        directory = os.open(path.name, _DIRECTORY_FLAGS, dir_fd=parent)
        try:
            yield from _walk_directory(path, directory)
        finally:
            os.close(directory)


def _asset_entries(root: Path):
    parent = os.open(root.parent, _DIRECTORY_FLAGS)
    try:
        yield from _walk_entry(root, parent)
    finally:
        os.close(parent)


def _link_target(path: Path, directory: int, root: Path) -> str:
    target = os.readlink(path.name, dir_fd=directory)
    destination = path.parent / target
    # Git stores the target verbatim. Absolute targets cannot move between devices.
    if path == root or os.path.isabs(target) or not Path(os.path.normpath(destination)).is_relative_to(root):
        raise ValueError('escaping_symlink')
    try:
        resolved = destination.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise ValueError('invalid_symlink') from exc
    if not resolved.is_relative_to(root):
        raise ValueError('escaping_symlink')
    if path.parent.is_relative_to(resolved) or any(
        part in _IGNORED_NAMES or part.endswith('.pyc') for part in resolved.relative_to(root).parts
    ):
        raise ValueError('invalid_symlink')
    return target


def normalize_tree_hash(root: Path) -> tuple[str, dict[str, str]]:
    """Hash relative paths and contents, preserving Git's symlink and executable bits."""
    root = root.parent.resolve() / root.name
    records = []
    for path, directory, info in _asset_entries(root):
        if stat.S_ISDIR(info.st_mode):
            continue
        if stat.S_ISLNK(info.st_mode):
            target = _link_target(path, directory, root)
            kind = 'symlink'
            digest = hashlib.sha256(os.fsencode(target)).hexdigest()
        elif stat.S_ISREG(info.st_mode):
            with _open_regular(path, directory) as (stream, opened):
                kind = 'executable' if opened.st_mode & stat.S_IXUSR else 'file'
                digest = hashlib.file_digest(stream, 'sha256').hexdigest()
        else:
            raise ValueError('unsupported_file_type')
        records.append((path.relative_to(root).as_posix(), kind, digest))
    records.sort()
    manifest = json.dumps(records, separators=(',', ':')).encode('ascii')
    return hashlib.sha256(manifest).hexdigest(), {name: digest for name, _, digest in records}


def _repository_scope(name: str, path: Path, repos_root: Path) -> str | None:
    try:
        real = path.resolve()
        repos = repos_root.parent.resolve() / repos_root.name
    except (OSError, RuntimeError):
        return None
    if not real.is_relative_to(repos):
        return None
    parts = real.relative_to(repos).parts
    if len(parts) == 3 and parts[0] in SCOPES and parts[1:] == ('skills', name):
        return parts[0]
    return None


def _baseline_scopes(name: str, baseline: dict) -> set[str]:
    keys = (name, f'skills/{name}')
    assets = baseline.get('assets', baseline)
    scopes = set()
    if isinstance(assets, dict):
        for key in keys:
            record = assets.get(key)
            scope = record.get('scope') if isinstance(record, dict) else record
            if scope in SCOPES:
                scopes.add(scope)
    for scope in SCOPES:
        repo = baseline.get(scope)
        if isinstance(repo, dict):
            entries = repo.get('assets', repo)
            if isinstance(entries, dict) and any(entries.get(key) is not None for key in keys):
                scopes.add(scope)
    return scopes


def _frontmatter_scope(source: Path) -> str | None:
    try:
        if source.is_symlink():
            return None
        document = source / 'SKILL.md' if source.is_dir() else source
        directory = os.open(document.parent, _DIRECTORY_FLAGS)
        try:
            with _open_regular(document, directory) as (stream, _):
                text = stream.read(_MAX_FRONTMATTER_BYTES).decode('utf-8-sig', errors='replace')
        finally:
            os.close(directory)
    except (OSError, ValueError):
        return None
    lines = text.splitlines()
    if not lines or lines[0].rstrip() != '---':
        return None
    declarations = []
    for line in lines[1:]:
        if line.rstrip() in ('---', '...'):
            return declarations[0] if len(declarations) == 1 else None
        if re.match(_SCOPE_KEY, line):
            match = _FRONTMATTER_SCOPE.fullmatch(line)
            declarations.append(next(value for value in match.groups() if value) if match else None)
    return None


def resolve_asset_scope(
    name: str,
    source_path: Path,
    *,
    baseline: dict,
    repos_root: Path,
    explicit_scope: str | None = None,
) -> tuple[str | None, str]:
    """Resolve established ownership before considering a declaration for a new asset."""
    if not name or Path(name).name != name or name in ('.', '..'):
        return None, 'unattributed'
    canonical = _repository_scope(name, source_path, repos_root)
    established = _baseline_scopes(name, baseline)
    if canonical:
        if not established or canonical in established:
            return canonical, 'canonical_repo'
        return None, 'unattributed'
    if len(established) == 1:
        return established.pop(), 'baseline'
    if established:
        return None, 'unattributed'
    if explicit_scope in SCOPES:
        return explicit_scope, 'explicit_scope'
    declared = _frontmatter_scope(source_path)
    if declared:
        return declared, 'frontmatter'
    return None, 'unattributed'


def _credential_filename(name: str) -> bool:
    name = name.lower()
    return name in _CREDENTIAL_FILENAMES or name == '.env' or name.startswith('.env.') or name.endswith('.pem')


def _company_marker(text: str) -> bool:
    return bool(_INTERNAL_DOMAIN.search(text) or _INTERNAL_NAME.search(text))


def _is_placeholder(value: str, key: str) -> bool:
    lower = value.casefold()
    return (
        len(value) <= 1 or not value.isascii() or lower == key or lower in _PLACEHOLDER_WORDS
        or _PLACEHOLDER_PREFIX.match(lower) is not None
        or lower.startswith(('your_', 'replace_', 'http://', 'https://', 'ws://', 'wss://',
                             '/', './', '../', '~/'))
        or value.startswith(('$', '<', '{', '[', '%', '*'))
        or value == '...' or re.fullmatch(r'x{3,}', lower) is not None
    )


def _bare_credential(rhs: str, key: str, suffix: str, *, header=False) -> bool:
    rhs = rhs.strip()
    if not rhs or rhs.startswith(('$', '<', '{', '[', '%', '*', '(', '\x60', '#')):
        return False
    match = _BARE_VALUE.match(rhs)
    if match is None:
        return False
    value = match[0]
    if _is_placeholder(value, key):
        return False
    if header:
        return True
    if (value.isdecimal() or re.match(r'-[A-Za-z-]', value)
            or value.casefold() in _CODE_WORDS or _CODE_SUFFIX.match(rhs[match.end():])):
        return False
    if suffix in _CODE_SUFFIXES:
        if _IDENTIFIER.fullmatch(value) or re.fullmatch(r'[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+', value):
            return False
    return True


def _assignment_has_credential(key: str, rhs: str, suffix: str) -> bool:
    header_key = key.replace('_', '-')
    prefix = _STRING_PREFIX.match(rhs)
    if prefix:
        rhs = rhs[prefix.end():]
    literal = _QUOTED_VALUE.match(rhs)
    value = literal['value'] if literal else rhs
    value = value.strip()
    if header_key.endswith('authorization') or (prefix and 'f' in prefix[0].lower()):
        scheme = _AUTH_SCHEME.match(value)
        if scheme:
            return _bare_credential(value[scheme.end():], key, suffix, header=True)
    if header_key in ('cookie', 'set-cookie'):
        pairs = _COOKIE_PAIR.findall(value)
        if pairs:
            for name, cookie in pairs:
                name = name.casefold()
                if header_key == 'set-cookie' and name in _COOKIE_ATTRIBUTES:
                    continue
                quoted = _QUOTED_VALUE.match(cookie)
                if quoted and not _is_placeholder(quoted['value'].strip(), name):
                    return True
                if not quoted and _bare_credential(cookie, name, suffix, header=True):
                    return True
            return False
    if literal:
        return not _is_placeholder(value, key)
    if rhs.startswith(('"', "'")):
        return _bare_credential(rhs[1:], key, suffix)
    return _bare_credential(rhs, key, suffix)


def _has_credential_assignment(text: str, *, suffix: str) -> bool:
    for match in _KV_CREDENTIAL.finditer(text):
        key = match['key'].casefold()
        if _RESOURCE_TOKEN.search(key):
            continue
        if key == 'token':
            line_start = text.rfind('\n', 0, match.start()) + 1
            modifier = _TOKEN_MODIFIER.search(text[line_start:match.start()])
            if modifier and _RESOURCE_TOKEN.fullmatch(modifier[1].casefold() + '_token'):
                continue
        line_end = text.find('\n', match.end())
        rhs = text[match.end():line_end if line_end >= 0 else len(text)]
        if rhs.startswith('-}') and text[max(0, match.start() - 2):match.start()] == '\x24{':
            continue
        if _assignment_has_credential(key, rhs, suffix):
            return True
    return False


def _text_encoding(header: bytes) -> str | None:
    if header.startswith((b'\xff\xfe', b'\xfe\xff')):
        return 'utf-16'
    return None if b'\x00' in header else 'utf-8'


def load_waived_hashes(waivers_dir: Path, *, scope: str, asset: str | None = None) -> dict[str, str]:
    """Load only regular, scope-bound records with canonical asset and file paths."""
    hashes = {}
    try:
        directory = os.open(waivers_dir, _DIRECTORY_FLAGS)
    except OSError:
        return hashes
    try:
        names = os.listdir(directory) if asset is None else [asset.replace('/', '--') + '.json']
        for name in names:
            if not name.endswith('.json') or Path(name).name != name:
                continue
            try:
                with _open_regular(Path(name), directory) as (stream, _):
                    raw = stream.read(_MAX_FILE_BYTES + 1)
                if len(raw) > _MAX_FILE_BYTES:
                    continue
                record = json.loads(raw)
            except (OSError, ValueError, RecursionError):
                continue
            if (not isinstance(record, dict) or record.get('kind') != 'heuristic_credential_waiver'
                    or record.get('scope') != scope):
                continue
            key = record.get('asset')
            if (not isinstance(key, str) or (asset is not None and key != asset)
                    or not re.fullmatch(r'(?:skills|plugins|clis|rules)/[^./\\\\][^/\\\\]*', key)
                    or name != key.replace('/', '--') + '.json'):
                continue
            files = record.get('files')
            if not isinstance(files, dict) or not all(
                (relative == '.' or all(part not in ('', '.', '..') for part in relative.split('/')))
                and '\\\\' not in relative and all(ord(char) >= 32 for char in relative)
                and isinstance(digest, str) and re.fullmatch(r'[0-9a-f]{64}', digest)
                for relative, digest in files.items()
            ):
                continue
            for relative, digest in files.items():
                path = relative if asset is not None else (key if relative == '.' else f'{key}/{relative}')
                hashes[path] = digest
    finally:
        os.close(directory)
    return hashes


def _file_findings(path: Path, directory: int, size: int, scope: str, *, waived_sha256=None):
    if size > _MAX_FILE_BYTES:
        return ['file_too_large'], [], None
    with _open_regular(path, directory) as (stream, opened):
        if opened.st_size > _MAX_FILE_BYTES:
            return ['file_too_large'], [], None
        header = stream.read(_TEXT_PROBE_BYTES)
        encoding = _text_encoding(header)
        if encoding is None:
            return [], [], None
        content = header + stream.read(_MAX_FILE_BYTES + 1 - len(header))
    if len(content) > _MAX_FILE_BYTES:
        return ['file_too_large'], [], None
    text = content.decode(encoding, errors='replace')
    blocked = []
    warnings = ['hardcoded_home_path'] if _LOCAL_PATH.search(text) else []
    hard_secret = bool(_PEM.search(text) or _STRONG_CREDENTIAL.search(text))
    heuristic_secret = not hard_secret and _has_credential_assignment(text, suffix=path.suffix.lower())
    company_ref = scope == 'personal' and _company_marker(text)
    waivable = None
    if hard_secret:
        blocked.append('credential_content')
    if heuristic_secret:
        digest = hashlib.sha256(content).hexdigest()
        if not company_ref and waived_sha256 == digest:
            warnings.append('credential_heuristic_waived')
        else:
            blocked.append('credential_content')
            if not company_ref:
                waivable = digest
    if company_ref:
        blocked.append('company_reference')
    return blocked, warnings, waivable


def run_safety_gate(
    asset_root: Path, *, scope: str, deleted_count: int = 0, total_managed: int = 0,
    waived_hashes: dict[str, str] | None = None,
) -> dict:
    """Inspect an asset before publication. Findings omit matched text and symlink targets."""
    if scope not in SCOPES:
        raise ValueError('unknown capability scope')
    blocked = []
    warnings = []
    waivable_files = {}
    waived_hashes = waived_hashes or {}
    mass_delete_blocked = deleted_count > 5 and deleted_count * 10 > total_managed * 3
    if mass_delete_blocked:
        blocked.append({'path': '.', 'reason': 'mass_delete'})
    try:
        root = asset_root.parent.resolve() / asset_root.name
        for path, directory, info in _asset_entries(root):
            relative = path.relative_to(root).as_posix()
            reasons = []
            if _credential_filename(path.name):
                reasons.append('credential_file')
            if scope == 'personal' and _company_marker(path.name):
                reasons.append('company_reference')
            if stat.S_ISLNK(info.st_mode):
                try:
                    _link_target(path, directory, root)
                except ValueError as exc:
                    reasons.append(str(exc))
            elif stat.S_ISREG(info.st_mode):
                found, notices, digest = _file_findings(
                    path, directory, info.st_size, scope,
                    waived_sha256=None if reasons else waived_hashes.get(relative),
                )
                if digest is not None and not reasons:
                    waivable_files[relative] = digest
                reasons.extend(found)
                warnings.extend({'path': relative, 'reason': reason} for reason in notices)
            elif not stat.S_ISDIR(info.st_mode):
                reasons.append('unsupported_file_type')
            blocked.extend({'path': relative, 'reason': reason} for reason in dict.fromkeys(reasons))
    except (OSError, RuntimeError, ValueError):
        blocked.append({'path': '.', 'reason': 'unreadable_asset'})
    return {
        'ok': not blocked, 'blocked': blocked, 'warnings': warnings,
        'mass_delete_blocked': mass_delete_blocked, 'waivable_files': waivable_files,
        'has_non_waivable': any(row['path'] not in waivable_files or row['reason'] != 'credential_content'
                                for row in blocked),
    }


def _upstream_cli(name: str) -> str | None:
    if name.startswith('inf-'):
        return 'inf-cli'
    if name.startswith('lark-'):
        return 'lark-cli'
    return _UPSTREAM_SKILLS.get(name)


def _children(directory: Path, home: Path) -> list[Path]:
    try:
        if not directory.resolve().is_relative_to(home):
            return []
        return sorted(directory.iterdir())
    except (FileNotFoundError, NotADirectoryError, RuntimeError):
        return []


def _hash_inventory_entry(entry: dict, hash_cache: dict | None) -> None:
    physical_id = entry.get('physical_id')
    if physical_id is None:
        return
    result = hash_cache.get(physical_id) if hash_cache is not None else None
    if result is None:
        try:
            tree_hash, _ = normalize_tree_hash(Path(entry['physical_path']))
            result = {'tree_hash': tree_hash}
        except ValueError as exc:
            result = {'error': str(exc)}
        except (OSError, RuntimeError):
            result = {'error': 'unreadable_asset'}
        if hash_cache is not None:
            hash_cache[physical_id] = result
    entry.update(result)


def _inventory_entry(path: Path, host: str, kind: str, home: Path, repos: Path, *,
                     include_hash=True, hash_cache=None) -> dict:
    entry = {'name': path.name, 'host': host, 'path': str(path), 'kind': kind}
    try:
        entry['is_symlink'] = path.is_symlink()
        if entry['is_symlink']:
            entry['link_target'] = os.readlink(path)
        real = path.resolve(strict=True)
        entry['physical_path'] = str(real)
        entry['scope'] = _repository_scope(path.name, real, repos) if kind == 'skill' else None
        if not real.is_relative_to(home) and not entry['scope']:
            entry['error'] = 'external_target'
            return entry
        info = real.stat()
        entry['physical_id'] = (info.st_dev, info.st_ino)
    except ValueError as exc:
        entry['error'] = str(exc)
    except (OSError, RuntimeError):
        entry['error'] = 'unreadable_asset'
    if include_hash:
        _hash_inventory_entry(entry, hash_cache)
    return entry


def _plugin_paths(home: Path, host: str):
    for path in _children(home / _PLUGIN_DIRS[host], home):
        if path.name.startswith('.') or path.name.casefold() in _PROTECTED:
            continue
        try:
            manifest = (path / _NATIVE_MANIFESTS[host]).resolve(strict=True)
            if manifest.is_relative_to(home) and manifest.is_file():
                yield path
        except (OSError, RuntimeError):
            continue


def _skill_groups(skills_by_name: dict[str, list[dict]], *, include_hashes=True) -> list[dict]:
    duplicates = []
    for name, entries in skills_by_name.items():
        copies = {item['physical_id']: item for item in entries if 'physical_id' in item}
        if len(copies) < 2 or len({item['host'] for item in entries}) < 2:
            continue
        hashes = [item.get('tree_hash') for item in copies.values()]
        duplicates.append({
            'name': name, 'entries': entries, 'physical_count': len(copies),
            'identical': (None not in hashes and len(set(hashes)) == 1) if include_hashes else None,
        })
    return duplicates


def _has_company_reference(asset_root: Path) -> bool:
    try:
        with closing(_asset_entries(asset_root)) as entries:
            for path, directory, info in entries:
                if _company_marker(path.name):
                    return True
                if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_FILE_BYTES:
                    continue
                with _open_regular(path, directory) as (stream, opened):
                    if opened.st_size > _MAX_FILE_BYTES:
                        continue
                    header = stream.read(_TEXT_PROBE_BYTES)
                    encoding = _text_encoding(header)
                    if encoding is None:
                        continue
                    content = header + stream.read(_MAX_FILE_BYTES + 1 - len(header))
                if len(content) <= _MAX_FILE_BYTES and _company_marker(content.decode(encoding, errors='replace')):
                    return True
    except (OSError, RuntimeError, ValueError):
        pass
    return False


def _suggestion(entries: list[dict]) -> tuple[str, str]:
    first = entries[0]
    if first.get('upstream_cli'):
        return 'upstream_cli', 'upstream_cli'
    if any(item.get('scope') == 'company' for item in entries):
        return 'company', 'canonical_repo'
    if first['name'] in _COMPANY_CLIS or _upstream_cli(first['name']) or _company_marker(first['name']):
        return 'company', 'company_reference'
    physical_paths = {item['physical_path'] for item in entries if 'tree_hash' in item}
    for path in sorted(physical_paths):
        if first['kind'] == 'skill' and _frontmatter_scope(Path(path)) == 'company':
            return 'company', 'frontmatter'
        if _has_company_reference(Path(path)):
            return 'company', 'company_reference'
    return 'personal', 'initial_review'


def _scan_skills(home: Path, repos: Path, *, include_hashes=True,
                 hash_cache=None) -> tuple[list[dict], dict[str, list[dict]]]:
    skills = []
    skills_by_name = {}
    for host, relative in HOST_SKILL_DIRS.items():
        for path in _children(home / relative, home):
            if path.name.startswith('.') or not (path.is_dir() or path.is_symlink()):
                continue
            entry = _inventory_entry(path, host, 'skill', home, repos,
                                     include_hash=include_hashes, hash_cache=hash_cache)
            entry['upstream_cli'] = _upstream_cli(path.name)
            skills.append(entry)
            skills_by_name.setdefault(path.name, []).append(entry)
    return skills, skills_by_name


def scan_duplicate_skills(home: Path, *, data_dir: Path | None = None,
                          include_hashes=True) -> list[dict]:
    """Find cross-host physical duplicates and optionally compare their contents."""
    _, skills_by_name = _scan_skills(home.resolve(), capability_sync_root(data_dir) / 'repos',
                                     include_hashes=False)
    groups = _skill_groups(skills_by_name, include_hashes=False)
    if include_hashes:
        hash_cache = {}
        for group in groups:
            for entry in group['entries']:
                _hash_inventory_entry(entry, hash_cache)
            hashes = {entry.get('tree_hash') for entry in group['entries'] if 'physical_id' in entry}
            group['identical'] = None not in hashes and len(hashes) == 1
    return groups


def _description_bytes(path: Path) -> bytes:
    with _directory(path.parent) as directory, _open_regular(path, directory) as (stream, info):
        key = (path, info.st_mtime_ns, info.st_size)
        with _DESCRIPTION_LOCK:
            cached = _DESCRIPTION_CACHE.get(key)
            if cached is not None:
                _DESCRIPTION_CACHE.move_to_end(key)
                return cached
        content = stream.read(_TEXT_PROBE_BYTES)
    with _DESCRIPTION_LOCK:
        _DESCRIPTION_CACHE[key] = content
        if len(_DESCRIPTION_CACHE) > 512:
            _DESCRIPTION_CACHE.popitem(last=False)
    return content


def _description_manifest(path: Path) -> dict:
    try:
        result = json.loads(_description_bytes(path))
    except (OSError, ValueError, RecursionError):
        return {}
    return result if isinstance(result, dict) else {}


def _skill_display_fields(text: str) -> dict:
    lines = text.splitlines()
    fields = {}
    if lines and lines[0].strip() == '---':
        end = next((i for i, line in enumerate(lines[1:], 1) if line.rstrip() in ('---', '...')), None)
        if end is None:
            return fields
        for index, line in enumerate(lines[1:end], 1):
            match = re.fullmatch(r'(description|summary|title):\s*(.*)', line)
            if not match:
                continue
            key, value = match.groups()
            value = value.strip()
            continuation = []
            for tail in lines[index + 1:end]:
                if tail and not tail[0].isspace():
                    break
                continuation.append(tail.strip())
            parts = continuation if re.fullmatch(r'[|>][+-]?', value) else [value, *continuation]
            value = ' '.join(parts).strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                if value.startswith('"'):
                    try:
                        value = json.loads(value)
                    except ValueError:
                        value = value[1:-1]
                else:
                    value = value[1:-1].replace("''", "'")
            if value:
                fields.setdefault(key, value)
        lines = lines[end + 1:]
    if 'description' in fields:
        return fields
    fenced = False
    paragraph = []
    for line in lines:
        line = line.strip()
        if line.startswith(('\x60\x60\x60', '~~~')):
            fenced = not fenced
        if fenced or not line or re.match(r'^(?:[#>]|[*+-]\s|[0-9]+[.)]\s|\x60\x60\x60|~~~)', line):
            if paragraph:
                break
            continue
        paragraph.append(line)
    fields['description'] = ' '.join(paragraph)
    return fields


def _plain_description(value) -> str:
    if not isinstance(value, str):
        return ''
    value = re.sub(r'!?\[([^\]]*)\]\([^)]+\)', r'\1', value)
    value = re.sub(r'</?[A-Za-z][^>]*>', '', value)
    value = re.sub(r'(?<!\w)(?:\*\*?|__?)|\x60+|(?:\*\*?|__?)(?!\w)', '', value)
    return ' '.join(value.split())


def _description_limit(value: str, maximum: int) -> str:
    width = 0
    ellipsis_end = 0
    word_end = 0
    for index, char in enumerate(value):
        if char in ' ，、；,;' and maximum // 2 <= width < maximum:
            word_end = index
        width += 2 if east_asian_width(char) in ('W', 'F') else 1
        if width < maximum:
            ellipsis_end = index + 1
        if width > maximum:
            return value[:word_end or ellipsis_end].rstrip() + '…'
    return value


def _functional_summary(description: str) -> str:
    description = re.sub(r'^\[Official\]\s*(?:（[^）]*）|\([^)]*\))?[\s。.!！？:：-]*',
                         '', description, flags=re.IGNORECASE)
    sentences = re.split(r'(?<=[。！？!?])\s*|(?<=\.)\s+|\s*(?:适用场景|触发词)[：:]'
                         r'|\s+(?:Use when|Triggers?:)\s*', description, flags=re.IGNORECASE)
    for sentence in sentences:
        sentence = sentence.strip()
        if sentence and not re.match(
            r'^(?:强制工作流|非可选指导|Mandatory workflow\b|Non-optional guidance\b)'
            r'|^(?:请注意|注意|Note|Important|Read this first)[。.!！？:：]*$',
            sentence, flags=re.IGNORECASE,
        ):
            return sentence
    return description


def describe_capability(kind: str, path: Path | None, *, name=None) -> dict:
    """Read display text from bounded local manifests without following symlinks."""
    name = name or (path.stem if path is not None else '')
    title = ''
    summary = ''
    description = ''
    if kind == 'skill' and path is not None:
        try:
            fields = _skill_display_fields(_description_bytes(path / 'SKILL.md').decode('utf-8-sig', 'replace'))
            title = _plain_description(fields.get('title'))
            summary = _plain_description(fields.get('summary'))
            description = fields.get('description', '')
        except (OSError, ValueError):
            pass
    elif kind == 'plugin' and path is not None:
        for relative in ('plugin.json', '.claude-plugin/plugin.json', '.codex-plugin/plugin.json'):
            manifest = _description_manifest(path / relative)
            title = title or _plain_description(manifest.get('displayName') or manifest.get('title'))
            description = description or _plain_description(manifest.get('description'))
            if title and description:
                break
    elif kind == 'cli':
        recipe = _description_manifest(path) if path is not None else {}
        description = _plain_description(recipe.get('description')) or _CLI_DESCRIPTIONS.get(name, '')
        manager = recipe.get('manager')
        if not description:
            description = _CLI_MANAGER_DESCRIPTIONS.get(manager if isinstance(manager, str) else '',
                                                        '由能力包管理的自定义命令行工具。')
    elif kind == 'rule':
        description = '同步写入各 AI 宿主的通用全局协作规则。'
    description = _plain_description(description)
    summary = summary or _functional_summary(description)
    cleaned = re.sub(r'^Use this (?:skill )?when (?:a|the) user (?:asks|wants) to\s+',
                     '', summary, flags=re.IGNORECASE)
    if cleaned != summary:
        summary = cleaned[:1].upper() + cleaned[1:]
    metadata = {'summary': _description_limit(summary, 200),
                'description': _description_limit(description, 1200)}
    if title and title != name:
        metadata['title'] = _description_limit(title, 110)
    return metadata


def describe_plugin_hosts(path: Path) -> list[str]:
    try:
        return list(_plugin_hosts(path, read_manifest=_description_bytes))
    except (OSError, ValueError, RecursionError):
        return []


def scan_local_inventory(home: Path, *, data_dir: Path | None = None) -> dict:
    """Read local capabilities and group first-run suggestions for manual review."""
    home = home.resolve()
    repos = capability_sync_root(data_dir) / 'repos'
    hash_cache = {}
    skills, skills_by_name = _scan_skills(home, repos, hash_cache=hash_cache)
    plugins = [
        _inventory_entry(path, host, 'plugin', home, repos, hash_cache=hash_cache)
        for host in _PLUGIN_DIRS
        for path in _plugin_paths(home, host)
    ]
    rules = [
        _inventory_entry(home / relative, host, 'rule', home, repos, hash_cache=hash_cache)
        for host, names in _RULE_PATHS.items()
        for relative in names
        if (home / relative).is_file()
    ]
    cli_paths = os.pathsep.join(str(path) for path in (
        home / '.local/bin', home / 'bin', home / '.npm-global/bin', *os.get_exec_path(),
    ))
    clis = []
    for name in _COMMON_CLIS:
        executable = shutil.which(name, path=cli_paths)
        if executable:
            clis.append({'name': name, 'path': executable, 'kind': 'cli'})
    suggestions = {column: [] for column in ('upstream_cli', *SCOPES)}
    for group in (*skills_by_name.values(), *([item] for item in plugins + rules + clis)):
        column, reason = _suggestion(group)
        first = group[0]
        kind, name = first['kind'], first['name']
        physical = next((Path(item['physical_path']) for item in group
                         if not item.get('error') and item.get('physical_path')), None)
        suggestions[column].append({
            'name': name, 'kind': kind, 'entries': group, 'reason': reason,
            **describe_capability(kind, physical, name=name),
        })
    return {
        'skills': skills, 'plugins': plugins, 'rules': rules, 'clis': clis,
        'duplicate_groups': _skill_groups(skills_by_name), 'suggestions': suggestions,
    }
